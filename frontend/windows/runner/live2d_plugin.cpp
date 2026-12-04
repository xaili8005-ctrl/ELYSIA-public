// Live2D 原生桥接插件实现（阶段 L1：原生渲染 MVP）。
//
// 渲染路径：Cubism SDK → D3D11 离屏渲染目标 → DXGI 共享纹理
//          → Flutter GpuSurfaceTexture → Dart Texture widget。
// 参考：SDK Samples/D3D11（LAppModel / CubismUserModelExtend 加载与绘制流程）。
#include "live2d_plugin.h"

#include <d3d11.h>
#include <dxgi.h>
#include <wincodec.h>

#include <atomic>
#include <chrono>
#include <cstdarg>
#include <cstdio>
#include <cstdlib>
#include <map>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#include <CubismFramework.hpp>
#include <CubismModelSettingJson.hpp>
#include <CubismDefaultParameterId.hpp>
#include <ICubismAllocator.hpp>
#include <Id/CubismIdManager.hpp>
#include <Math/CubismMatrix44.hpp>
#include <Model/CubismUserModel.hpp>
#include <Motion/CubismBreathUpdater.hpp>
#include <Motion/CubismExpressionUpdater.hpp>
#include <Motion/CubismEyeBlinkUpdater.hpp>
#include <Motion/CubismMotion.hpp>
#include <Motion/CubismPhysicsUpdater.hpp>
#include <Motion/CubismPoseUpdater.hpp>
#include <Physics/CubismPhysics.hpp>
#include <Rendering/D3D11/CubismRenderer_D3D11.hpp>
#include <Type/csmMap.hpp>
#include <Type/csmString.hpp>
#include <Type/csmVector.hpp>
#include <Utils/CubismString.hpp>

namespace elysia {
namespace {

namespace Csm = Live2D::Cubism::Framework;
using Csm::csmByte;
using Csm::csmChar;
using Csm::csmSizeInt;
using Csm::csmString;

constexpr char kChannelName[] = "elysia/live2d";
constexpr int kRenderFps = 30;

// ---------------------------------------------------------------------------
// 基础工具
// ---------------------------------------------------------------------------

std::string Utf8FromWide(const std::wstring& wide) {
  if (wide.empty()) return "";
  int size = WideCharToMultiByte(CP_UTF8, 0, wide.c_str(), -1, nullptr, 0,
                                 nullptr, nullptr);
  std::string out(size - 1, '\0');
  WideCharToMultiByte(CP_UTF8, 0, wide.c_str(), -1, out.data(), size, nullptr,
                      nullptr);
  return out;
}

// exe 所在目录；Flutter assets 与 FrameworkShaders 均以此为基准。
const std::string& ExeDir() {
  static std::string dir = [] {
    wchar_t path[MAX_PATH] = {0};
    GetModuleFileNameW(nullptr, path, MAX_PATH);
    std::wstring full(path);
    return Utf8FromWide(full.substr(0, full.find_last_of(L"\\/") + 1));
  }();
  return dir;
}

std::string ResolvePath(const std::string& path) {
  if (path.size() > 1 && (path[1] == ':' || path[0] == '/')) return path;
  return ExeDir() + path;
}

void Log(const char* fmt, ...) {
  char buffer[1024];
  va_list args;
  va_start(args, fmt);
  vsnprintf(buffer, sizeof(buffer), fmt, args);
  va_end(args);
  OutputDebugStringA(("[Live2D] " + std::string(buffer) + "\n").c_str());
  // 同步写文件，便于无调试器环境诊断启动期问题。
  if (const char* temp = getenv("TEMP")) {
    if (FILE* fp = fopen((std::string(temp) + "\\elysia_live2d_native.log").c_str(), "a")) {
      fprintf(fp, "[Live2D] %s\n", buffer);
      fclose(fp);
    }
  }
}

// 供 CubismFramework 使用的文件加载（着色器等相对路径资源）。
// 签名为 R5 的 csmLoadFileFunction：(const std::string, csmSizeInt*)。
csmByte* LoadFileAsBytes(const std::string filePath, csmSizeInt* outSize) {
  std::string full = ResolvePath(filePath);
  FILE* fp = fopen(full.c_str(), "rb");
  if (!fp) {
    Log("file not found: %s", full.c_str());
    return nullptr;
  }
  fseek(fp, 0, SEEK_END);
  long size = ftell(fp);
  fseek(fp, 0, SEEK_SET);
  csmByte* buffer = static_cast<csmByte*>(malloc(size));
  fread(buffer, 1, size, fp);
  fclose(fp);
  *outSize = static_cast<csmSizeInt>(size);
  return buffer;
}

void ReleaseBytes(csmByte* buffer) { free(buffer); }

class CubismAllocator : public Csm::ICubismAllocator {
 public:
  void* Allocate(const Csm::csmSizeType size) override { return malloc(size); }
  void Deallocate(void* memory) override { free(memory); }
  void* AllocateAligned(const Csm::csmSizeType size,
                        const Csm::csmUint32 alignment) override {
    return _aligned_malloc(size, alignment);
  }
  void DeallocateAligned(void* alignedMemory) override {
    _aligned_free(alignedMemory);
  }
};

// ---------------------------------------------------------------------------
// 模型实例：加载、参数更新、离屏渲染、纹理注册
// ---------------------------------------------------------------------------

class Live2DInstance : public Csm::CubismUserModel {
 public:
  Live2DInstance() = default;
  ~Live2DInstance() override { Shutdown(); }

  // modelDir：Flutter asset 相对路径（如 assets/live2d/custom）。
  // modelScale：模型在纹理中的渲染缩放（1.0 = 填满，>1 放大，<1 缩小）。
  bool Load(ID3D11Device* device, ID3D11DeviceContext* context,
            const std::string& modelDir, const std::string& modelFile,
            int width, int height, float modelScale, std::string* error) {
    device_ = device;
    context_ = context;
    width_ = width;
    height_ = height;
    modelScale_ = modelScale;
    homeDir_ = "data/flutter_assets/" + modelDir + "/";

    csmSizeInt size = 0;
    std::string settingPath = homeDir_ + modelFile;
    csmByte* buffer = LoadFileAsBytes(settingPath.c_str(), &size);
    if (!buffer) {
      *error = "model3.json 读取失败: " + ResolvePath(settingPath);
      return false;
    }
    setting_ = new Csm::CubismModelSettingJson(buffer, size);
    ReleaseBytes(buffer);

    SetupModel();
    if (_model == nullptr) {
      *error = "moc3 模型加载失败";
      return false;
    }
    Log("model loaded: %s", modelFile.c_str());

    CreateRenderer(width, height);
    Log("renderer created");
    if (!SetupTextures(error)) return false;
    Log("textures bound: %d", static_cast<int>(textureViews_.size()));
    if (!CreateSharedTarget(error)) return false;
    Log("shared target created %dx%d", width, height);

    StartRandomMotion("Idle");
    return true;
  }

  // 注册外部纹理并启动渲染线程。
  bool RegisterTexture(flutter::TextureRegistrar* registrar) {
    registrar_ = registrar;
    texture_ = std::make_unique<flutter::TextureVariant>(
        flutter::GpuSurfaceTexture(
            kFlutterDesktopGpuSurfaceTypeDxgiSharedHandle,
            [this](size_t, size_t) -> const FlutterDesktopGpuSurfaceDescriptor* {
              return &descriptor_;
            }));
    textureId_ = registrar->RegisterTexture(texture_.get());
    Log("texture registered id=%lld", static_cast<long long>(textureId_));
    running_ = true;
    renderThread_ = std::thread([this] { RenderLoop(); });
    return textureId_ >= 0;
  }

  int64_t textureId() const { return textureId_; }

  // ---- L2：表情 / 动作 / 参数控制（由 MethodChannel 从平台线程调用）----

  // 切换表情：按 model3.json 中声明的表情名查找；找不到则忽略。
  void SetExpression(const std::string& expressionId) {
    std::lock_guard<std::mutex> lock(stateMutex_);
    Csm::ACubismMotion* motion = expressions_[expressionId.c_str()];
    if (motion) {
      _expressionManager->StartMotion(motion, false);
      Log("expression: %s", expressionId.c_str());
    } else {
      Log("expression not found: %s", expressionId.c_str());
    }
  }

  // 播放动作：index < 0 时在 group 内随机选一个。
  void StartMotion(const std::string& group, int index) {
    std::lock_guard<std::mutex> lock(stateMutex_);
    const Csm::csmInt32 count = setting_->GetMotionCount(group.c_str());
    if (count == 0) {
      Log("motion group empty: %s", group.c_str());
      return;
    }
    Csm::csmInt32 no = (index < 0) ? (rand() % count)
                                   : std::min(static_cast<Csm::csmInt32>(index), count - 1);
    csmString name = Csm::Utils::CubismString::GetFormatedString("%s_%d", group.c_str(), no);
    Csm::ACubismMotion* motion = motions_[name.GetRawString()];
    if (motion) {
      // 优先级 2：可打断待机（优先级 1）并被更高优先级动作替换。
      _motionManager->StartMotionPriority(motion, false, 2);
      Log("motion: %s_%d", group.c_str(), no);
    }
  }

  // 设置单个参数（持久覆盖，直到再次设置或通过空值清除）。
  void SetParameter(const std::string& paramId, float value) {
    std::lock_guard<std::mutex> lock(stateMutex_);
    paramOverrides_[paramId] = value;
    Log("set param %s = %.3f", paramId.c_str(), value);
  }

  // 清除参数覆盖。
  void ClearParameter(const std::string& paramId) {
    std::lock_guard<std::mutex> lock(stateMutex_);
    paramOverrides_.erase(paramId);
    Log("clear param %s", paramId.c_str());
  }

  void Shutdown() {
    if (running_) {
      running_ = false;
      if (renderThread_.joinable()) renderThread_.join();
    }
    DeleteRenderer();
    for (auto* srv : textureViews_) {
      if (srv) srv->Release();
    }
    textureViews_.clear();
    if (rtv_) {
      rtv_->Release();
      rtv_ = nullptr;
    }
    if (sharedTexture_) {
      sharedTexture_->Release();
      sharedTexture_ = nullptr;
    }
    for (auto it = motions_.Begin(); it != motions_.End(); ++it) {
      Csm::ACubismMotion::Delete(it->Second);
    }
    motions_.Clear();
    for (auto it = expressions_.Begin(); it != expressions_.End(); ++it) {
      Csm::ACubismMotion::Delete(it->Second);
    }
    expressions_.Clear();
    delete setting_;
    setting_ = nullptr;
  }

 private:
  void SetupModel() {
    _updating = true;
    _initialized = false;

    // moc3
    {
      csmSizeInt size = 0;
      std::string path = homeDir_ + setting_->GetModelFileName();
      csmByte* buffer = LoadFileAsBytes(path.c_str(), &size);
      if (buffer) {
        LoadModel(buffer, size);
        ReleaseBytes(buffer);
      }
    }
    // 物理
    if (strcmp(setting_->GetPhysicsFileName(), "") != 0) {
      csmSizeInt size = 0;
      std::string path = homeDir_ + setting_->GetPhysicsFileName();
      csmByte* buffer = LoadFileAsBytes(path.c_str(), &size);
      if (buffer) {
        LoadPhysics(buffer, size);
        if (_physics) {
          _updateScheduler.AddUpdatableList(CSM_NEW Csm::CubismPhysicsUpdater(*_physics));
        }
        ReleaseBytes(buffer);
      }
    }
    // 姿势（部件显隐）
    if (strcmp(setting_->GetPoseFileName(), "") != 0) {
      csmSizeInt size = 0;
      std::string path = homeDir_ + setting_->GetPoseFileName();
      csmByte* buffer = LoadFileAsBytes(path.c_str(), &size);
      if (buffer) {
        LoadPose(buffer, size);
        if (_pose) {
          _updateScheduler.AddUpdatableList(CSM_NEW Csm::CubismPoseUpdater(*_pose));
        }
        ReleaseBytes(buffer);
      }
    }
    // 自动眨眼
    if (setting_->GetEyeBlinkParameterCount() > 0) {
      _eyeBlink = Csm::CubismEyeBlink::Create(setting_);
      _updateScheduler.AddUpdatableList(
          CSM_NEW Csm::CubismEyeBlinkUpdater(motionUpdated_, *_eyeBlink));
    }
    // 呼吸
    {
      using namespace Csm::DefaultParameterId;
      _breath = Csm::CubismBreath::Create();
      Csm::csmVector<Csm::CubismBreath::BreathParameterData> params;
      auto* ids = Csm::CubismFramework::GetIdManager();
      params.PushBack(Csm::CubismBreath::BreathParameterData(
          ids->GetId(ParamAngleX), 0.0f, 15.0f, 6.5345f, 0.5f));
      params.PushBack(Csm::CubismBreath::BreathParameterData(
          ids->GetId(ParamAngleY), 0.0f, 8.0f, 3.5345f, 0.5f));
      params.PushBack(Csm::CubismBreath::BreathParameterData(
          ids->GetId(ParamAngleZ), 0.0f, 10.0f, 5.5345f, 0.5f));
      params.PushBack(Csm::CubismBreath::BreathParameterData(
          ids->GetId(ParamBodyAngleX), 0.0f, 4.0f, 15.5345f, 0.5f));
      params.PushBack(Csm::CubismBreath::BreathParameterData(
          ids->GetId(ParamBreath), 0.5f, 0.5f, 3.2345f, 0.5f));
      _breath->SetParameters(params);
      _updateScheduler.AddUpdatableList(CSM_NEW Csm::CubismBreathUpdater(*_breath));
    }
    // 用户数据
    if (strcmp(setting_->GetUserDataFile(), "") != 0) {
      csmSizeInt size = 0;
      std::string path = homeDir_ + setting_->GetUserDataFile();
      csmByte* buffer = LoadFileAsBytes(path.c_str(), &size);
      if (buffer) {
        LoadUserData(buffer, size);
        ReleaseBytes(buffer);
      }
    }
    for (Csm::csmInt32 i = 0; i < setting_->GetEyeBlinkParameterCount(); ++i) {
      eyeBlinkIds_.PushBack(setting_->GetEyeBlinkParameterId(i));
    }
    for (Csm::csmInt32 i = 0; i < setting_->GetLipSyncParameterCount(); ++i) {
      lipSyncIds_.PushBack(setting_->GetLipSyncParameterId(i));
    }

    _updateScheduler.SortUpdatableList();

    Csm::csmMap<csmString, Csm::csmFloat32> layout;
    setting_->GetLayoutMap(layout);
    _modelMatrix->SetupFromLayout(layout);
    _model->SaveParameters();

    // 预加载全部动作组（Idle / TapBody 等），供 setMotion 按组名取用。
    for (Csm::csmInt32 g = 0; g < setting_->GetMotionGroupCount(); ++g) {
      PreloadMotionGroup(setting_->GetMotionGroupName(g));
    }
    _motionManager->StopAllMotions();

    // 加载表情（若 model3.json 声明了 Expressions）。
    if (setting_->GetExpressionCount() > 0) {
      for (Csm::csmInt32 i = 0; i < setting_->GetExpressionCount(); ++i) {
        csmString name = setting_->GetExpressionName(i);
        std::string path = homeDir_ + setting_->GetExpressionFileName(i);
        csmSizeInt size = 0;
        csmByte* buffer = LoadFileAsBytes(path.c_str(), &size);
        if (!buffer) continue;
        Csm::ACubismMotion* motion = LoadExpression(buffer, size, name.GetRawString());
        ReleaseBytes(buffer);
        if (motion) {
          if (expressions_[name] != nullptr) {
            Csm::ACubismMotion::Delete(expressions_[name]);
          }
          expressions_[name] = motion;
        }
      }
      _updateScheduler.AddUpdatableList(
          CSM_NEW Csm::CubismExpressionUpdater(*_expressionManager));
      Log("expressions loaded: %d",
          static_cast<int>(expressions_.GetSize()));
    }

    _updating = false;
    _initialized = true;
  }

  void PreloadMotionGroup(const csmChar* group) {
    const Csm::csmInt32 count = setting_->GetMotionCount(group);
    for (Csm::csmInt32 i = 0; i < count; ++i) {
      csmString name = Csm::Utils::CubismString::GetFormatedString("%s_%d", group, i);
      std::string path = homeDir_ + setting_->GetMotionFileName(group, i);
      csmSizeInt size = 0;
      csmByte* buffer = LoadFileAsBytes(path.c_str(), &size);
      if (!buffer) continue;
      auto* motion = static_cast<Csm::CubismMotion*>(
          LoadMotion(buffer, size, name.GetRawString(), nullptr, nullptr,
                     setting_, group, i));
      if (motion) {
        motion->SetEffectIds(eyeBlinkIds_, lipSyncIds_);
        if (motions_[name] != nullptr) {
          Csm::ACubismMotion::Delete(motions_[name]);
        }
        motions_[name] = motion;
      }
      ReleaseBytes(buffer);
    }
  }

  void StartRandomMotion(const csmChar* group) {
    if (setting_->GetMotionCount(group) == 0) return;
    Csm::csmInt32 no = rand() % setting_->GetMotionCount(group);
    csmString name = Csm::Utils::CubismString::GetFormatedString("%s_%d", group, no);
    Csm::ACubismMotion* motion = motions_[name.GetRawString()];
    if (motion) {
      _motionManager->StartMotionPriority(motion, false, 1);
    }
  }

  // WIC 解码 PNG → RGBA 纹理 → ShaderResourceView。
  ID3D11ShaderResourceView* LoadPngTexture(const std::string& path) {
    HRESULT coinit = CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    IWICImagingFactory* factory = nullptr;
    HRESULT hr = CoCreateInstance(CLSID_WICImagingFactory, nullptr,
                                  CLSCTX_INPROC_SERVER, IID_PPV_ARGS(&factory));
    ID3D11ShaderResourceView* srv = nullptr;
    IWICBitmapDecoder* decoder = nullptr;
    IWICBitmapFrameDecode* frame = nullptr;
    IWICFormatConverter* converter = nullptr;
    ID3D11Texture2D* texture = nullptr;
    do {
      if (FAILED(hr)) break;
      // 窄字符→宽字符按字节展开，仅适用于 ASCII 路径；模型目录为 ASCII，可接受。
      const std::string fullPath = ResolvePath(path);
      std::wstring wpath(fullPath.begin(), fullPath.end());
      hr = factory->CreateDecoderFromFilename(
          wpath.c_str(), nullptr, GENERIC_READ, WICDecodeMetadataCacheOnLoad,
          &decoder);
      if (FAILED(hr)) break;
      hr = decoder->GetFrame(0, &frame);
      if (FAILED(hr)) break;
      hr = factory->CreateFormatConverter(&converter);
      if (FAILED(hr)) break;
      hr = converter->Initialize(frame, GUID_WICPixelFormat32bppRGBA,
                                 WICBitmapDitherTypeNone, nullptr, 0.0,
                                 WICBitmapPaletteTypeCustom);
      if (FAILED(hr)) break;
      UINT w = 0, h = 0;
      frame->GetSize(&w, &h);
      std::vector<BYTE> pixels(w * h * 4);
      hr = converter->CopyPixels(nullptr, w * 4, w * h * 4, pixels.data());
      if (FAILED(hr)) break;

      D3D11_TEXTURE2D_DESC desc = {};
      desc.Width = w;
      desc.Height = h;
      desc.MipLevels = 1;
      desc.ArraySize = 1;
      desc.Format = DXGI_FORMAT_R8G8B8A8_UNORM;
      desc.SampleDesc.Count = 1;
      desc.Usage = D3D11_USAGE_DEFAULT;
      desc.BindFlags = D3D11_BIND_SHADER_RESOURCE;
      D3D11_SUBRESOURCE_DATA data = {};
      data.pSysMem = pixels.data();
      data.SysMemPitch = w * 4;
      hr = device_->CreateTexture2D(&desc, &data, &texture);
      if (FAILED(hr)) break;
      hr = device_->CreateShaderResourceView(texture, nullptr, &srv);
    } while (false);
    if (texture) texture->Release();
    if (converter) converter->Release();
    if (frame) frame->Release();
    if (decoder) decoder->Release();
    if (factory) factory->Release();
    if (SUCCEEDED(coinit)) CoUninitialize();
    return srv;
  }

  bool SetupTextures(std::string* error) {
    for (Csm::csmInt32 i = 0; i < setting_->GetTextureCount(); ++i) {
      if (strcmp(setting_->GetTextureFileName(i), "") == 0) continue;
      std::string path = homeDir_ + setting_->GetTextureFileName(i);
      ID3D11ShaderResourceView* srv = LoadPngTexture(path);
      if (!srv) {
        *error = "纹理加载失败: " + ResolvePath(path);
        return false;
      }
      GetRenderer<Csm::Rendering::CubismRenderer_D3D11>()->BindTexture(i, srv);
      textureViews_.push_back(srv);
    }
    GetRenderer<Csm::Rendering::CubismRenderer_D3D11>()->IsPremultipliedAlpha(false);
    return true;
  }

  // 创建带 DXGI 共享句柄的离屏渲染目标。
  bool CreateSharedTarget(std::string* error) {
    D3D11_TEXTURE2D_DESC desc = {};
    desc.Width = width_;
    desc.Height = height_;
    desc.MipLevels = 1;
    desc.ArraySize = 1;
    desc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
    desc.SampleDesc.Count = 1;
    desc.Usage = D3D11_USAGE_DEFAULT;
    desc.BindFlags = D3D11_BIND_RENDER_TARGET | D3D11_BIND_SHADER_RESOURCE;
    desc.MiscFlags = D3D11_RESOURCE_MISC_SHARED;
    HRESULT hr = device_->CreateTexture2D(&desc, nullptr, &sharedTexture_);
    if (FAILED(hr)) {
      *error = "共享纹理创建失败";
      return false;
    }
    hr = device_->CreateRenderTargetView(sharedTexture_, nullptr, &rtv_);
    if (FAILED(hr)) {
      *error = "渲染目标视图创建失败";
      return false;
    }
    IDXGIResource* resource = nullptr;
    hr = sharedTexture_->QueryInterface(IID_PPV_ARGS(&resource));
    if (FAILED(hr)) {
      *error = "DXGI 资源获取失败";
      return false;
    }
    hr = resource->GetSharedHandle(&sharedHandle_);
    resource->Release();
    if (FAILED(hr)) {
      *error = "共享句柄获取失败";
      return false;
    }
    descriptor_.struct_size = sizeof(FlutterDesktopGpuSurfaceDescriptor);
    descriptor_.handle = sharedHandle_;
    descriptor_.width = width_;
    descriptor_.height = height_;
    descriptor_.visible_width = width_;
    descriptor_.visible_height = height_;
    descriptor_.format = kFlutterDesktopPixelFormatBGRA8888;
    descriptor_.release_callback = nullptr;
    descriptor_.release_context = nullptr;
    return true;
  }

  void UpdateModel(float deltaSeconds) {
    std::lock_guard<std::mutex> lock(stateMutex_);
    userTimeSeconds_ += deltaSeconds;
    motionUpdated_ = false;

    _model->LoadParameters();

    if (_motionManager->IsFinished()) {
      StartRandomMotion("Idle");
    } else {
      motionUpdated_ = _motionManager->UpdateMotion(_model, deltaSeconds);
    }
    _model->SaveParameters();

    _updateScheduler.OnLateUpdate(_model, deltaSeconds);

    // 口型同步参数最后写入：在表情/物理/呼吸/眨眼等所有 updater 之后，
    // 确保说话时嘴型不被表情或动作覆盖（参考 Live2D 口型同步最佳实践）。
    if (!paramOverrides_.empty()) {
      auto* idm = Csm::CubismFramework::GetIdManager();
      for (const auto& kv : paramOverrides_) {
        Csm::CubismIdHandle id = idm->GetId(kv.first.c_str());
        if (id) _model->SetParameterValue(id, kv.second);
      }
    }

    _model->Update();
  }

  void RenderLoop() {
    auto previous = std::chrono::steady_clock::now();
    const auto frameDuration =
        std::chrono::milliseconds(1000 / kRenderFps);
    while (running_) {
      auto now = std::chrono::steady_clock::now();
      float delta = std::chrono::duration<float>(now - previous).count();
      previous = now;
      if (delta <= 0.0f || delta > 0.5f) delta = 1.0f / kRenderFps;

      auto* renderer = GetRenderer<Csm::Rendering::CubismRenderer_D3D11>();
      renderer->StartFrame(context_);
      UpdateModel(delta);

      context_->OMSetRenderTargets(1, &rtv_, nullptr);
      const float clear[4] = {0.0f, 0.0f, 0.0f, 0.0f};
      context_->ClearRenderTargetView(rtv_, clear);
      D3D11_VIEWPORT viewport = {0.0f, 0.0f, static_cast<float>(width_),
                                 static_cast<float>(height_), 0.0f, 1.0f};
      context_->RSSetViewports(1, &viewport);

      // 与 SDK 示例（CubismUserModelExtend::ModelOnUpdate）相同的投影逻辑。
      Csm::CubismMatrix44 projection;
      projection.LoadIdentity();
      // 模型在纹理中垂直居中偏下，上移一点让视觉重心居中。
      projection.Translate(0.0f, 0.10f);
      if (_model->GetCanvasWidth() > 1.0f && width_ < height_) {
        _modelMatrix->SetWidth(2.0f);
        projection.Scale(1.0f, static_cast<float>(width_) / height_);
      } else {
        projection.Scale(static_cast<float>(height_) / width_, 1.0f);
      }
      projection.MultiplyByMatrix(_modelMatrix);
      // 模型渲染缩放：在宽高比矫正之后统一缩放，不破坏比例。
      if (modelScale_ != 1.0f) {
        projection.Scale(modelScale_, modelScale_);
      }
      renderer->SetMvpMatrix(&projection);
      renderer->DrawModel();
      context_->Flush();
      static int frameCount = 0;
      if (++frameCount == 1) {
        Log("render frame %d", frameCount);
      }

      if (registrar_) {
        registrar_->MarkTextureFrameAvailable(textureId_);
      }
      std::this_thread::sleep_until(now + frameDuration);
    }
  }

  ID3D11Device* device_ = nullptr;
  ID3D11DeviceContext* context_ = nullptr;
  Csm::ICubismModelSetting* setting_ = nullptr;
  std::string homeDir_;
  Csm::csmMap<csmString, Csm::ACubismMotion*> motions_;
  Csm::csmMap<csmString, Csm::ACubismMotion*> expressions_;
  Csm::csmVector<Csm::CubismIdHandle> eyeBlinkIds_;
  Csm::csmVector<Csm::CubismIdHandle> lipSyncIds_;
  bool motionUpdated_ = false;
  float userTimeSeconds_ = 0.0f;

  // 外部参数覆盖（如说话嘴型），由 setParameter 设置，在 UpdateModel 中应用。
  std::map<std::string, float> paramOverrides_;
  // 保护模型状态（动作队列 / 表情 / 参数覆盖），协调平台线程与渲染线程。
  std::mutex stateMutex_;

  std::vector<ID3D11ShaderResourceView*> textureViews_;
  ID3D11Texture2D* sharedTexture_ = nullptr;
  ID3D11RenderTargetView* rtv_ = nullptr;
  HANDLE sharedHandle_ = nullptr;
  int width_ = 0;
  int height_ = 0;
  float modelScale_ = 1.0f;

  flutter::TextureRegistrar* registrar_ = nullptr;
  std::unique_ptr<flutter::TextureVariant> texture_;
  FlutterDesktopGpuSurfaceDescriptor descriptor_ = {};
  int64_t textureId_ = -1;
  std::thread renderThread_;
  std::atomic<bool> running_{false};
};

}  // namespace

// ---------------------------------------------------------------------------
// 插件状态：全局共享的 D3D11 设备 + CubismFramework 生命周期
// ---------------------------------------------------------------------------

struct Live2DPlugin::State {
  ~State() {
    instances.clear();
    if (cubismStarted) {
      Csm::CubismFramework::Dispose();
    }
    if (context) context->Release();
    if (device) device->Release();
  }

  bool EnsureInitialized(IDXGIAdapter* adapter, std::string* error) {
    if (cubismStarted) return true;
    // 与 Flutter 引擎使用同一显卡适配器，保证 DXGI 共享纹理可跨设备打开。
    HRESULT hr = D3D11CreateDevice(
        adapter, adapter ? D3D_DRIVER_TYPE_UNKNOWN : D3D_DRIVER_TYPE_HARDWARE,
        nullptr, 0, nullptr, 0, D3D11_SDK_VERSION, &device, nullptr, &context);
    if (FAILED(hr)) {
      *error = "D3D11 设备创建失败";
      return false;
    }
    option.LogFunction = [](const csmChar* message) { Log("%s", message); };
    option.LoggingLevel = Csm::CubismFramework::Option::LogLevel_Info;
    option.LoadFileFunction = LoadFileAsBytes;
    option.ReleaseBytesFunction = ReleaseBytes;
    Csm::CubismFramework::StartUp(&allocator, &option);
    Csm::CubismFramework::Initialize();
    Csm::Rendering::CubismRenderer_D3D11::SetConstantSettings(2, device);
    cubismStarted = true;
    Log("cubism framework initialized");
    return true;
  }

  ID3D11Device* device = nullptr;
  ID3D11DeviceContext* context = nullptr;
  CubismAllocator allocator;
  Csm::CubismFramework::Option option;
  bool cubismStarted = false;
  std::map<int64_t, std::unique_ptr<Live2DInstance>> instances;
};

Live2DPlugin::Live2DPlugin(flutter::FlutterEngine* engine)
    : engine_(engine),
      pluginRegistrar_(std::make_unique<flutter::PluginRegistrarWindows>(
          engine->GetRegistrarForPlugin("elysia_live2d"))),
      state_(std::make_unique<State>()) {
  channel_ = std::make_unique<flutter::MethodChannel<flutter::EncodableValue>>(
      engine_->messenger(), kChannelName,
      &flutter::StandardMethodCodec::GetInstance());
  channel_->SetMethodCallHandler([this](const auto& call, auto result) {
    HandleMethodCall(call, std::move(result));
  });
}

Live2DPlugin::~Live2DPlugin() = default;

// RegisterWithEngine 写入、ShutdownAll 读取的单例指针（同引擎生命周期）。
Live2DPlugin* g_plugin = nullptr;

void Live2DPlugin::RegisterWithEngine(flutter::FlutterEngine* engine) {
  // 与引擎同生命周期；FlutterWindow 销毁引擎前通过 ShutdownAll 收尾。
  static Live2DPlugin* instance = new Live2DPlugin(engine);
  g_plugin = instance;
}

void Live2DPlugin::ShutdownAll() {
  // 平台线程调用（FlutterWindow::OnDestroy）。引擎即将析构，Dart 侧
  // 不会再触发 disposeModel：先注销纹理，再停止渲染线程并清空实例，
  // 防止渲染线程在引擎析构后仍调用 MarkTextureFrameAvailable。
  if (g_plugin == nullptr || g_plugin->state_ == nullptr) return;
  auto* state = g_plugin->state_.get();
  for (auto it = state->instances.begin(); it != state->instances.end(); ++it) {
    g_plugin->pluginRegistrar_->texture_registrar()->UnregisterTexture(it->first);
    it->second->Shutdown();
  }
  state->instances.clear();
}

void Live2DPlugin::HandleMethodCall(
    const flutter::MethodCall<flutter::EncodableValue>& call,
    std::unique_ptr<flutter::MethodResult<flutter::EncodableValue>> result) {
  if (call.method_name() == "loadModel") {
    const auto* args = std::get_if<flutter::EncodableMap>(call.arguments());
    if (!args) {
      result->Error("INVALID_ARGS", "缺少参数");
      return;
    }
    auto getString = [&](const char* key) -> std::string {
      auto it = args->find(flutter::EncodableValue(key));
      if (it != args->end()) {
        if (const auto* v = std::get_if<std::string>(&it->second)) return *v;
      }
      return "";
    };
    auto getInt = [&](const char* key, int fallback) -> int {
      auto it = args->find(flutter::EncodableValue(key));
      if (it != args->end()) {
        if (const auto* v = std::get_if<int32_t>(&it->second)) return *v;
      }
      return fallback;
    };
    auto getDouble = [&](const char* key, double fallback) -> double {
      auto it = args->find(flutter::EncodableValue(key));
      if (it != args->end()) {
        if (const auto* v = std::get_if<double>(&it->second)) return *v;
        if (const auto* v = std::get_if<int32_t>(&it->second))
          return static_cast<double>(*v);
      }
      return fallback;
    };
    const std::string modelDir = getString("modelDir");
    const std::string modelFile = getString("modelFile");
    const int width = getInt("width", 768);
    const int height = getInt("height", 1024);
    const float modelScale = static_cast<float>(getDouble("modelScale", 1.0));
    if (modelDir.empty() || modelFile.empty()) {
      result->Error("INVALID_ARGS", "modelDir / modelFile 不能为空");
      return;
    }

    std::string error;
    IDXGIAdapter* adapter = nullptr;
    pluginRegistrar_->GetGraphicsAdapter(&adapter);
    const bool initialized = state_->EnsureInitialized(adapter, &error);
    if (adapter) adapter->Release();
    if (!initialized) {
      result->Error("INIT_FAILED", error);
      return;
    }
    auto instance = std::make_unique<Live2DInstance>();
    if (!instance->Load(state_->device, state_->context, modelDir, modelFile,
                        width, height, modelScale, &error)) {
      result->Error("LOAD_FAILED", error);
      return;
    }
    if (!instance->RegisterTexture(pluginRegistrar_->texture_registrar())) {
      instance->Shutdown();
      result->Error("TEXTURE_REGISTRATION_FAILED", "Live2D 纹理注册失败");
      return;
    }
    const int64_t textureId = instance->textureId();
    state_->instances[textureId] = std::move(instance);
    result->Success(flutter::EncodableMap{
        {flutter::EncodableValue("textureId"),
         flutter::EncodableValue(textureId)},
        {flutter::EncodableValue("width"), flutter::EncodableValue(width)},
        {flutter::EncodableValue("height"), flutter::EncodableValue(height)},
    });
  } else if (call.method_name() == "disposeModel") {
    const auto* args = std::get_if<flutter::EncodableMap>(call.arguments());
    int64_t textureId = -1;
    if (args) {
      auto it = args->find(flutter::EncodableValue("textureId"));
      if (it != args->end()) {
        if (const auto* v = std::get_if<int64_t>(&it->second)) textureId = *v;
        if (const auto* v = std::get_if<int32_t>(&it->second)) textureId = *v;
      }
    }
    auto instance = state_->instances.find(textureId);
    if (instance != state_->instances.end()) {
      // 先注销纹理（引擎不再取帧），再停止渲染线程并释放实例。
      pluginRegistrar_->texture_registrar()->UnregisterTexture(textureId);
      instance->second->Shutdown();
      state_->instances.erase(instance);
    }
    result->Success(flutter::EncodableMap{
        {flutter::EncodableValue("success"), flutter::EncodableValue(true)}});
  } else if (call.method_name() == "setExpression" ||
             call.method_name() == "setMotion" ||
             call.method_name() == "setParameter" ||
             call.method_name() == "clearParameter") {
    const auto* args = std::get_if<flutter::EncodableMap>(call.arguments());
    if (!args) {
      result->Error("INVALID_ARGS", "缺少参数");
      return;
    }
    int64_t textureId = -1;
    auto idIt = args->find(flutter::EncodableValue("textureId"));
    if (idIt != args->end()) {
      if (const auto* v = std::get_if<int64_t>(&idIt->second)) textureId = *v;
      if (const auto* v = std::get_if<int32_t>(&idIt->second)) textureId = *v;
    }
    auto instance = state_->instances.find(textureId);
    if (instance == state_->instances.end()) {
      result->Error("NOT_FOUND", "纹理不存在");
      return;
    }
    auto getString = [&](const char* key) -> std::string {
      auto it = args->find(flutter::EncodableValue(key));
      if (it != args->end()) {
        if (const auto* v = std::get_if<std::string>(&it->second)) return *v;
      }
      return "";
    };
    auto getInt = [&](const char* key, int fallback) -> int {
      auto it = args->find(flutter::EncodableValue(key));
      if (it != args->end()) {
        if (const auto* v = std::get_if<int32_t>(&it->second)) return *v;
        if (const auto* v = std::get_if<int64_t>(&it->second)) return static_cast<int>(*v);
      }
      return fallback;
    };
    auto getDouble = [&](const char* key, double fallback) -> double {
      auto it = args->find(flutter::EncodableValue(key));
      if (it != args->end()) {
        if (const auto* v = std::get_if<double>(&it->second)) return *v;
        if (const auto* v = std::get_if<int32_t>(&it->second)) return *v;
      }
      return fallback;
    };

    if (call.method_name() == "setExpression") {
      instance->second->SetExpression(getString("expression"));
    } else if (call.method_name() == "setMotion") {
      instance->second->StartMotion(getString("group"), getInt("index", -1));
    } else if (call.method_name() == "setParameter") {
      instance->second->SetParameter(getString("id"),
                                      static_cast<float>(getDouble("value", 0.0)));
    } else if (call.method_name() == "clearParameter") {
      instance->second->ClearParameter(getString("id"));
    }
    result->Success(flutter::EncodableMap{
        {flutter::EncodableValue("success"), flutter::EncodableValue(true)}});
  } else {
    result->NotImplemented();
  }
}

}  // namespace elysia
