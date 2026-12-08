"""全局配置。

对应说明书：
- 第 30、31 节：云端模型、模型接口层；
- 第 32、33 节：本地持久化、数据隔离；
- 第 36 节：config/ 目录建议。

本模块只从环境变量与 .env 读取配置，不硬编码任何密钥。
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
EMOTION_HALF_LIFE_SECONDS = 6 * 3600
PROMPT_MEMORY_MAX_CHARS = 10000
PROMPT_MEMORY_ITEM_MAX_CHARS = 2000


def _parse_dotenv_value(raw_value: str) -> tuple[str, bool]:
    value = raw_value.strip()
    if not value:
        return "", False
    if value[0] not in {"'", '"'}:
        comment = re.search(r"(?:^|\s)#", value)
        if comment:
            value = value[: comment.start()].rstrip()
        return value, True

    quote = value[0]
    escaped = False
    closing = -1
    for index in range(1, len(value)):
        character = value[index]
        if character == quote and not escaped:
            closing = index
            break
        if character == "\\" and not escaped:
            escaped = True
        else:
            escaped = False
    if closing < 0:
        raise ValueError(".env 引号值未闭合")
    trailing = value[closing + 1 :].strip()
    if trailing and not trailing.startswith("#"):
        raise ValueError(".env 引号值后存在多余内容")

    inner = value[1:closing]
    if quote == "'":
        return re.sub(r"\\([\\'])", r"\1", inner), False

    escapes = {
        "n": "\n",
        "r": "\r",
        "t": "\t",
        "a": "\a",
        "b": "\b",
        "f": "\f",
        "v": "\v",
        "\\": "\\",
        '"': '"',
    }
    decoded: list[str] = []
    index = 0
    while index < len(inner):
        if inner[index] == "\\" and index + 1 < len(inner):
            following = inner[index + 1]
            decoded.append(escapes.get(following, "\\" + following))
            index += 2
            continue
        decoded.append(inner[index])
        index += 1
    return "".join(decoded), True


def load_dotenv(path: Path | None = None, *, keys: set[str] | None = None) -> None:
    """极简 .env 读取器，避免引入额外依赖。

    已存在的环境变量优先，不会被 .env 覆盖。
    """
    env_path = path or (BASE_DIR / ".env")
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, value = line.split("=", 1)
        key = key.strip()
        if not key or key in os.environ or (keys is not None and key not in keys):
            continue
        parsed, expand = _parse_dotenv_value(value)
        if expand:
            parsed = re.sub(
                r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}",
                lambda match: os.getenv(match.group(1), ""),
                parsed,
            )
        os.environ[key] = parsed


def http_listener_config(env_path: Path | None = None) -> tuple[str, int]:
    load_dotenv(env_path)
    host = (os.getenv("DH_HTTP_HOST", "127.0.0.1") or "127.0.0.1").strip()
    port = int(os.getenv("DH_HTTP_PORT", "8765"))
    if not 1 <= port <= 65535:
        raise ValueError("DH_HTTP_PORT 必须在 1 至 65535 之间")
    return host, port


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


@dataclass(slots=True)
class Settings:
    """运行配置。所有敏感项均来自环境变量。"""

    subject_id: str = "elysia"
    subject_name: str = "爱莉希雅"

    base_dir: Path = BASE_DIR
    data_dir: Path = BASE_DIR / "data"
    logs_dir: Path = BASE_DIR / "logs"
    db_path: Path = BASE_DIR / "data" / "deepseekharness.db"

    # 模型配置：DeepSeek 官方 API 方向，但通过统一适配器隔离。
    model_provider: str = "deepseek"
    model_name: str = "deepseek-flash"
    model_api_key: str = ""
    model_base_url: str = "https://api.deepseek.com/v1"
    model_proxy_url: str = ""
    model_proxy_fallback_direct: bool = True
    model_timeout: float = 30.0
    model_max_retries: int = 2
    web_search_enabled: bool = True
    allow_mock_fallback: bool = True
    structured_language_enabled: bool = False
    context_filter_enabled: bool = False
    context_filter_max_items: int = 4
    context_filter_max_chars: int = 6000
    prompt_memory_max_chars: int = PROMPT_MEMORY_MAX_CHARS
    prompt_memory_item_max_chars: int = PROMPT_MEMORY_ITEM_MAX_CHARS
    profile_chat_enabled: bool = False
    profile_translation_enabled: bool = False
    profile_proofreading_enabled: bool = False
    profile_file_qa_enabled: bool = False
    profile_ocr_enabled: bool = False
    difficulty_audit_enabled: bool = False

    # 夜间自我更新：需求单、补丁边界与独立审查
    self_update_daily_request_max: int = 3
    self_update_max_files: int = 5
    self_update_max_net_lines: int = 300
    self_update_reviewer_provider: str = "deepseek"
    self_update_reviewer_model: str = "deepseek-v4-pro"
    self_update_reviewer_api_key_env: str = "DEEPSEEK_REVIEWER_API_KEY"
    self_update_reviewer_api_key: str = ""
    self_update_reviewer_base_url: str = "https://api.deepseek.com/v1"
    self_update_reviewer_proxy_url: str = ""
    self_update_reviewer_proxy_fallback_direct: bool = False
    self_update_reviewer_timeout: float = 60.0
    self_update_reviewer_max_retries: int = 1
    self_update_test_timeout: float = 300.0
    self_update_startup_timeout: float = 60.0
    self_update_nightly_time: str = "03:00"
    self_update_total_timeout: float = 1800.0
    self_update_backup_keep: int = 10
    self_update_health_timeout: float = 60.0
    self_update_restart_timeout: float = 60.0
    self_update_smoke_timeout: float = 90.0
    self_update_auto_apply: bool = False

    # HTTP 服务与发布控制
    http_host: str = "127.0.0.1"
    http_port: int = 8765
    api_token: str = ""
    shutdown_token: str = ""

    # 向量嵌入配置：DeepSeek 无 embeddings 端点，远程嵌入走
    # OpenAI 兼容协议（如 SiliconFlow bge-m3）；无 Key 时本地降级。
    embedding_api_key: str = ""
    embedding_base_url: str = "https://api.siliconflow.cn/v1"
    embedding_model: str = "BAAI/bge-m3"
    embedding_dim: int = 256
    embedding_timeout: float = 20.0

    # 加密与黑匣
    key_dir: Path = BASE_DIR / "data" / ".keys"
    blackbox_encrypt: bool = True

    # MFRS 初始参数（说明书 8.3：工程初值，需测试校准）
    memory_half_life_days: float = 30.0
    memory_stability_multiplier: float = 1.0

    # Reserved defaults for the staged memory rollout.
    memory_m02_v2_readonly: bool = False
    memory_m02_shadow_conversations: tuple[str, ...] = ()
    memory_canary_funnel_enabled: bool = False
    memory_canary_hash_key: str = field(default="", repr=False)
    memory_scene_isolation_enabled: bool = False
    memory_async_distill_enabled: bool = False
    memory_archive_sync_enabled: bool = False

    # 睡眠与梦境
    dream_enabled: bool = True
    default_sleep_minutes: int = 90
    dream_echo_half_life_hours: float = 18.0
    sleep_auto_dry_run: bool = False
    sleep_min_idle_seconds: int = 1800
    sleep_min_interval_hours: float = 6.0
    sleep_daily_max: int = 2
    sleep_window: str = ""

    # 交互
    proactive_enabled: bool = False
    ask_subject_consent: bool = False
    proactive_interval_seconds: int = 0
    # 主动发言用她自己的话（人设 + 情绪 + 近况由模型措辞，可选择沉默）；关闭或模型不可用时用固定模板
    proactive_voice_enabled: bool = True
    # 主动交流权限闸（手册 8.3）
    proactive_daily_max: int = 5
    proactive_min_interval_seconds: int = 3600
    proactive_window: str = "09:00-22:00"
    proactive_kinds: tuple[str, ...] = (
        "daily", "task_reminder", "learning_share",
        "emotion", "progress", "will",
    )

    # 摄像头视觉感知
    vision_enabled: bool = True
    vision_backend: str = "local_vlm_hybrid"  # local_vlm_hybrid | cloud_direct | local_vlm_only
    vision_camera_index: int = 0
    vision_ollama_base_url: str = "http://127.0.0.1:11434"
    vision_ollama_model: str = "qwen2.5vl:3b"
    vision_ollama_keep_alive: str = "2m"
    vision_ollama_timeout: float = 120.0
    vision_max_side: int = 768
    vision_jpeg_quality: int = 78
    vision_warmup_frames: int = 8
    vision_watch_interval_seconds: float = 4.0
    vision_watch_cooldown_seconds: float = 180.0
    vision_watch_max_minutes: int = 30
    vision_watch_dhash_threshold: int = 6
    vision_watch_mse_threshold: float = 180.0

    # 心跳（常驻调度循环）：让主体在无人对话时也按节拍运转
    heartbeat_enabled: bool = False
    autonomous_scheduler_enabled: bool = False
    heartbeat_tick_seconds: int = 30
    # 记忆自动衰减间隔（秒）；0 = 不自动衰减（衰减会让短时记忆被自然清理，建议先备份再开）
    heartbeat_decay_interval_seconds: int = 0
    heartbeat_emotion_decay_interval_seconds: int = 1800
    emotion_half_life_seconds: int = EMOTION_HALF_LIFE_SECONDS
    # 自主研究间隔（秒）；0 = 关闭。只会研究你用 /research-topic 加入候选的公开主题，
    # 睡眠/压力/每日预算/并发上限等闸仍在 research_cycle 内生效
    heartbeat_research_interval_seconds: int = 0
    # 自主睡眠评估与梦境回声衰减间隔（秒）；0 = 关闭
    heartbeat_sleep_interval_seconds: int = 0
    heartbeat_dream_echo_interval_seconds: int = 0

    # QQ 群显式学习材料：总开关与每群策略双重默认关闭
    qq_group_learning_enabled: bool = False
    qq_group_ingest_token: str = ""
    qq_group_review_token: str = ""
    qq_group_id_key: str = ""
    qq_group_worker_poll_seconds: int = 2
    qq_group_max_pending_per_group: int = 20
    qq_group_input_ttl_seconds: int = 86400
    qq_group_draft_ttl_seconds: int = 604800
    qq_group_task_ttl_seconds: int = 900
    qq_group_tombstone_ttl_seconds: int = 7776000
    memory_fusion_enabled: bool = False
    qq_group_memory_id_key: str = field(default="", repr=False)
    qq_owner_person_key: str = ""
    public_safe_auto_activate: bool = False

    # 运行
    offline: bool = False
    log_level: str = "INFO"
    environment: str = "dev"

    extra: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_env(cls) -> "Settings":
        listener_host, listener_port = http_listener_config()
        memory_id_key = (os.getenv("DH_QQ_GROUP_MEMORY_ID_KEY", "").strip()
                         or os.getenv("ELYSIA_QQ_GROUP_MEMORY_ID_KEY", "").strip())
        owner_person_key = os.getenv("DH_QQ_OWNER_PERSON_KEY", "").strip()
        owner_raw_id = os.getenv("DH_QQ_OWNER_RAW_ID", "").strip()
        if not owner_person_key and owner_raw_id and len(memory_id_key) >= 16:
            from memory.group_memory import GroupMemoryError, derive_person_key

            try:
                owner_person_key = derive_person_key(owner_raw_id, memory_id_key)
            except GroupMemoryError:
                pass  # Invalid identity leaves owner-only paths closed.
        data_dir = Path(os.getenv("DH_DATA_DIR", str(BASE_DIR / "data"))).expanduser()
        logs_dir = Path(os.getenv("DH_LOGS_DIR", str(BASE_DIR / "logs"))).expanduser()
        db_path = Path(
            os.getenv("DH_DB_PATH", str(data_dir / "deepseekharness.db"))
        ).expanduser()
        reviewer_key_env = (
            os.getenv(
                "DH_SELF_UPDATE_REVIEWER_API_KEY_ENV",
                "DEEPSEEK_REVIEWER_API_KEY",
            ).strip()
            or "DEEPSEEK_REVIEWER_API_KEY"
        )
        return cls(
            subject_id=os.getenv("DH_SUBJECT_ID", "elysia"),
            subject_name=os.getenv("DH_SUBJECT_NAME", "爱莉希雅"),
            data_dir=data_dir,
            logs_dir=logs_dir,
            db_path=db_path,
            model_provider=os.getenv("DH_MODEL_PROVIDER", "deepseek"),
            model_name=os.getenv("DH_MODEL_NAME", "deepseek-flash"),
            model_api_key=os.getenv("DEEPSEEK_API_KEY", ""),
            model_base_url=os.getenv(
                "DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1"
            ),
            model_proxy_url=os.getenv("DH_MODEL_PROXY_URL", "").strip(),
            model_proxy_fallback_direct=_env_bool("DH_MODEL_PROXY_FALLBACK_DIRECT", True),
            model_timeout=_env_float("DH_MODEL_TIMEOUT", 30.0),
            model_max_retries=_env_int("DH_MODEL_MAX_RETRIES", 2),
            web_search_enabled=_env_bool("DH_WEB_SEARCH_ENABLED", True),
            structured_language_enabled=_env_bool("DH_STRUCTURED_LANGUAGE_ENABLED", False),
            context_filter_enabled=_env_bool("DH_CONTEXT_FILTER_ENABLED", False),
            context_filter_max_items=_env_int("DH_CONTEXT_FILTER_MAX_ITEMS", 4),
            context_filter_max_chars=_env_int("DH_CONTEXT_FILTER_MAX_CHARS", 6000),
            prompt_memory_max_chars=_env_int("DH_PROMPT_MEMORY_MAX_CHARS", PROMPT_MEMORY_MAX_CHARS),
            prompt_memory_item_max_chars=_env_int("DH_PROMPT_MEMORY_ITEM_MAX_CHARS", PROMPT_MEMORY_ITEM_MAX_CHARS),
            profile_chat_enabled=_env_bool("DH_PROFILE_CHAT_ENABLED", False),
            profile_translation_enabled=_env_bool("DH_PROFILE_TRANSLATION_ENABLED", False),
            profile_proofreading_enabled=_env_bool("DH_PROFILE_PROOFREADING_ENABLED", False),
            profile_file_qa_enabled=_env_bool("DH_PROFILE_FILE_QA_ENABLED", False),
            profile_ocr_enabled=_env_bool("DH_PROFILE_OCR_ENABLED", False),
            difficulty_audit_enabled=_env_bool("DH_DIFFICULTY_AUDIT_ENABLED", False),
            allow_mock_fallback=_env_bool("DH_ALLOW_MOCK_FALLBACK", True),
            self_update_daily_request_max=_env_int("DH_SELF_UPDATE_DAILY_REQUEST_MAX", 3),
            self_update_max_files=_env_int("DH_SELF_UPDATE_MAX_FILES", 5),
            self_update_max_net_lines=_env_int("DH_SELF_UPDATE_MAX_NET_LINES", 300),
            self_update_reviewer_provider=os.getenv(
                "DH_SELF_UPDATE_REVIEWER_PROVIDER", "deepseek"
            ).strip().lower(),
            self_update_reviewer_model=os.getenv(
                "DH_SELF_UPDATE_REVIEWER_MODEL", "deepseek-v4-pro"
            ).strip(),
            self_update_reviewer_api_key_env=reviewer_key_env,
            self_update_reviewer_api_key=os.getenv(reviewer_key_env, "").strip(),
            self_update_reviewer_base_url=os.getenv(
                "DH_SELF_UPDATE_REVIEWER_BASE_URL", "https://api.deepseek.com/v1"
            ).strip(),
            self_update_reviewer_proxy_url=os.getenv(
                "DH_SELF_UPDATE_REVIEWER_PROXY_URL", ""
            ).strip(),
            self_update_reviewer_proxy_fallback_direct=_env_bool(
                "DH_SELF_UPDATE_REVIEWER_PROXY_FALLBACK_DIRECT", False
            ),
            self_update_reviewer_timeout=_env_float(
                "DH_SELF_UPDATE_REVIEWER_TIMEOUT", 60.0
            ),
            self_update_reviewer_max_retries=_env_int(
                "DH_SELF_UPDATE_REVIEWER_MAX_RETRIES", 1
            ),
            self_update_test_timeout=_env_float(
                "DH_SELF_UPDATE_TEST_TIMEOUT_SECONDS", 300.0
            ),
            self_update_startup_timeout=_env_float(
                "DH_SELF_UPDATE_STARTUP_TIMEOUT_SECONDS", 60.0
            ),
            self_update_nightly_time=os.getenv(
                "DH_SELF_UPDATE_NIGHTLY_TIME", "03:00"
            ).strip(),
            self_update_total_timeout=_env_float(
                "DH_SELF_UPDATE_TOTAL_TIMEOUT_SECONDS", 1800.0
            ),
            self_update_backup_keep=_env_int(
                "DH_SELF_UPDATE_BACKUP_KEEP", 10
            ),
            self_update_health_timeout=_env_float(
                "DH_SELF_UPDATE_HEALTH_TIMEOUT_SECONDS", 60.0
            ),
            self_update_restart_timeout=_env_float(
                "DH_SELF_UPDATE_RESTART_TIMEOUT_SECONDS", 60.0
            ),
            self_update_smoke_timeout=_env_float(
                "DH_SELF_UPDATE_SMOKE_TIMEOUT_SECONDS", 90.0
            ),
            self_update_auto_apply=_env_bool("DH_SELF_UPDATE_AUTO_APPLY", False),
            http_host=listener_host,
            http_port=listener_port,
            api_token=os.getenv("DH_API_TOKEN", ""),
            shutdown_token=os.getenv("DH_SHUTDOWN_TOKEN", ""),
            embedding_api_key=os.getenv("EMBEDDING_API_KEY", ""),
            embedding_base_url=os.getenv(
                "EMBEDDING_BASE_URL", "https://api.siliconflow.cn/v1"
            ),
            embedding_model=os.getenv("EMBEDDING_MODEL", "BAAI/bge-m3"),
            embedding_dim=_env_int("EMBEDDING_DIM", 256),
            embedding_timeout=_env_float("EMBEDDING_TIMEOUT", 20.0),
            key_dir=Path(
                os.getenv("DH_KEY_DIR", str(data_dir / ".keys"))
            ).expanduser(),
            blackbox_encrypt=_env_bool("DH_BLACKBOX_ENCRYPT", True),
            memory_half_life_days=_env_float("DH_MFRS_H0_DAYS", 30.0),
            memory_stability_multiplier=_env_float("DH_MFRS_STABILITY_M", 1.0),
            dream_enabled=_env_bool("DH_DREAM_ENABLED", True),
            default_sleep_minutes=_env_int("DH_DEFAULT_SLEEP_MINUTES", 90),
            dream_echo_half_life_hours=_env_float(
                "DH_DREAM_ECHO_HALF_LIFE_HOURS", 18.0
            ),
            sleep_auto_dry_run=_env_bool("DH_SLEEP_AUTO_DRY_RUN", False),
            sleep_min_idle_seconds=_env_int("DH_SLEEP_MIN_IDLE_SECONDS", 1800),
            sleep_min_interval_hours=_env_float("DH_SLEEP_MIN_INTERVAL_HOURS", 6.0),
            sleep_daily_max=_env_int("DH_SLEEP_DAILY_MAX", 2),
            sleep_window=os.getenv("DH_SLEEP_WINDOW", "").strip(),
            proactive_enabled=_env_bool("DH_PROACTIVE_ENABLED", False),
            ask_subject_consent=_env_bool("DH_ASK_SUBJECT_CONSENT", False),
            proactive_interval_seconds=_env_int("DH_PROACTIVE_INTERVAL_SECONDS", 0),
            proactive_voice_enabled=_env_bool("DH_PROACTIVE_VOICE_ENABLED", True),
            proactive_daily_max=_env_int("DH_PROACTIVE_DAILY_MAX", 5),
            proactive_min_interval_seconds=_env_int(
                "DH_PROACTIVE_MIN_INTERVAL_SECONDS", 3600
            ),
            proactive_window=os.getenv("DH_PROACTIVE_WINDOW", "09:00-22:00"),
            proactive_kinds=tuple(
                k.strip()
                for k in os.getenv(
                    "DH_PROACTIVE_KINDS",
                    "daily,task_reminder,learning_share,emotion,progress,will",
                ).split(",")
                if k.strip()
            ),
            heartbeat_enabled=_env_bool("DH_HEARTBEAT_ENABLED", False),
            autonomous_scheduler_enabled=_env_bool("DH_AUTONOMOUS_SCHEDULER_ENABLED", False),
            heartbeat_tick_seconds=_env_int("DH_HEARTBEAT_TICK_SECONDS", 30),
            heartbeat_decay_interval_seconds=_env_int(
                "DH_HEARTBEAT_DECAY_INTERVAL_SECONDS", 0
            ),
            heartbeat_emotion_decay_interval_seconds=_env_int(
                "DH_HEARTBEAT_EMOTION_DECAY_INTERVAL_SECONDS", 1800
            ),
            emotion_half_life_seconds=_env_int("DH_EMOTION_HALF_LIFE_SECONDS", EMOTION_HALF_LIFE_SECONDS),
            heartbeat_research_interval_seconds=_env_int(
                "DH_HEARTBEAT_RESEARCH_INTERVAL_SECONDS", 0
            ),
            heartbeat_sleep_interval_seconds=_env_int(
                "DH_HEARTBEAT_SLEEP_INTERVAL_SECONDS", 0
            ),
            heartbeat_dream_echo_interval_seconds=_env_int(
                "DH_HEARTBEAT_DREAM_ECHO_INTERVAL_SECONDS", 0
            ),
            qq_group_learning_enabled=_env_bool("DH_QQ_GROUP_LEARNING_ENABLED", False),
            qq_group_ingest_token=os.getenv("DH_QQ_GROUP_LEARNING_INGEST_TOKEN", ""),
            qq_group_review_token=os.getenv("DH_QQ_GROUP_LEARNING_REVIEW_TOKEN", ""),
            qq_group_id_key=os.getenv("DH_QQ_GROUP_LEARNING_ID_KEY", ""),
            memory_fusion_enabled=_env_bool("DH_MEMORY_FUSION_ENABLED", False),
            memory_scene_isolation_enabled=_env_bool("DH_MEMORY_SCENE_ISOLATION_ENABLED", False),
            memory_m02_v2_readonly=_env_bool("DH_MEMORY_M02_V2_READONLY", False),
            memory_canary_funnel_enabled=_env_bool("DH_MEMORY_CANARY_FUNNEL_ENABLED", False),
            memory_canary_hash_key=os.getenv("DH_MEMORY_CANARY_HASH_KEY", ""),
            memory_m02_shadow_conversations=tuple(
                value.strip() for value in os.getenv("DH_MEMORY_M02_SHADOW_CONVERSATIONS", "").split(",")
                if value.strip()
            ),
            qq_group_memory_id_key=memory_id_key,
            qq_owner_person_key=owner_person_key,
            public_safe_auto_activate=_env_bool("DH_PUBLIC_SAFE_AUTO_ACTIVATE", False),
            qq_group_worker_poll_seconds=_env_int(
                "DH_QQ_GROUP_LEARNING_WORKER_POLL_SECONDS", 2
            ),
            qq_group_max_pending_per_group=_env_int(
                "DH_QQ_GROUP_LEARNING_MAX_PENDING_PER_GROUP", 20
            ),
            qq_group_input_ttl_seconds=_env_int(
                "DH_QQ_GROUP_LEARNING_INPUT_TTL_SECONDS", 86400
            ),
            qq_group_draft_ttl_seconds=_env_int(
                "DH_QQ_GROUP_LEARNING_DRAFT_TTL_SECONDS", 604800
            ),
            qq_group_task_ttl_seconds=_env_int(
                "DH_QQ_GROUP_LEARNING_TASK_TTL_SECONDS", 900
            ),
            qq_group_tombstone_ttl_seconds=_env_int(
                "DH_QQ_GROUP_LEARNING_TOMBSTONE_TTL_SECONDS", 7776000
            ),
            offline=_env_bool("DH_OFFLINE", False),
            vision_enabled=_env_bool("DH_VISION_ENABLED", True),
            vision_backend=os.getenv("DH_VISION_BACKEND", "local_vlm_hybrid").strip().lower() or "local_vlm_hybrid",
            vision_camera_index=_env_int("DH_VISION_CAMERA_INDEX", 0),
            vision_ollama_base_url=os.getenv("DH_VISION_OLLAMA_BASE_URL", "http://127.0.0.1:11434").strip(),
            vision_ollama_model=os.getenv("DH_VISION_OLLAMA_MODEL", "qwen2.5vl:3b").strip(),
            vision_ollama_keep_alive=os.getenv("DH_VISION_OLLAMA_KEEP_ALIVE", "2m").strip(),
            vision_ollama_timeout=_env_float("DH_VISION_OLLAMA_TIMEOUT", 120.0),
            vision_max_side=_env_int("DH_VISION_MAX_SIDE", 768),
            vision_jpeg_quality=_env_int("DH_VISION_JPEG_QUALITY", 78),
            vision_warmup_frames=_env_int("DH_VISION_WARMUP_FRAMES", 8),
            vision_watch_interval_seconds=_env_float("DH_VISION_WATCH_INTERVAL_SECONDS", 4.0),
            vision_watch_cooldown_seconds=_env_float("DH_VISION_WATCH_COOLDOWN_SECONDS", 180.0),
            vision_watch_max_minutes=_env_int("DH_VISION_WATCH_MAX_MINUTES", 30),
            vision_watch_dhash_threshold=_env_int("DH_VISION_WATCH_DHASH_THRESHOLD", 6),
            vision_watch_mse_threshold=_env_float("DH_VISION_WATCH_MSE_THRESHOLD", 180.0),
            log_level=os.getenv("DH_LOG_LEVEL", "INFO"),
            environment=os.getenv("DH_ENV", "dev"),
        )

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.key_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    @property
    def mock_mode(self) -> bool:
        """没有密钥或显式离线时使用 mock 模型，保证流程可跑通。"""
        return self.offline or not self.model_api_key.strip()


def load_settings() -> Settings:
    settings = Settings.from_env()
    settings.ensure_dirs()
    return settings
