# ELYSIA · Flutter + Python 发布候选

本候选包含 Flutter（Windows、Android、Web）和 Python 后端源代码。前端使用通用占位图；不含私有对话、记忆数据库、真实凭据、日志、内部文档、角色素材、Live2D 模型或 SDK。

1. 使用独立 Python 虚拟环境并安装 `requirements.txt`。
2. 参考 `.env.example` 配置本地 `.env`，切勿提交本地凭据。启动：`python main.py`。
3. 进入 `frontend/`，按 [Flutter 说明](frontend/README.md) 启动客户端。

候选分支保留原提交作为父提交；公开版本必须从审核后的文件初始化独立历史，不能直接把原仓库设为公开。