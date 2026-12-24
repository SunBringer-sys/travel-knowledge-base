# -*- coding: utf-8 -*-
"""配置加载（模块 8 · 基础设施层）。

配置来源与优先级（模块 8 SPEC §4.4 / §5.7）：
    环境变量  >  `.env`  >  `config/config.yaml`  >  代码内置默认值

命名约定：
  - 配置项使用点分名（如 `llm.api_key`、`qa.question_max_length`）；
  - `config/config.yaml` 用嵌套 YAML 表示（`llm: {api_key: ...}`），也兼容点分键；
  - 环境变量 / `.env` 用大写加下划线：`llm.api_key` → `LLM_API_KEY`、
    `mongodb.uri` → `MONGODB_URI`、`qa.rate_limit_per_minute` → `QA_RATE_LIMIT_PER_MINUTE`。

安全约束：密钥（llm.api_key、minio.access_key、minio.secret_key 等）只从环境变量 /
`.env` 读取，本模块不打印任何配置值到日志或异常消息中（只打印键名）。
"""
import copy
import os
from typing import Any, Mapping, Optional

try:
    import yaml  # PyYAML
except Exception:  # pragma: no cover - 运行环境缺 yaml 时的兜底
    yaml = None


class ConfigError(Exception):
    """配置错误：缺少必填项或配置格式非法（消息只含键名，不含密钥值）。"""


# 配置项默认值总表（与模块 8 SPEC §4.4 配置项总表一致）
DEFAULTS = {
    # ---- 存储 ----
    "sqlite.path": "data/app.db",
    "mongodb.uri": "mongodb://192.168.10.150:27017",
    "mongodb.db": "travel_kb",
    "mongodb.collection_traces": "traces",
    "mongodb.collection_qa_records": "qa_records",
    "milvus.uri": "http://192.168.10.150:19530",
    "milvus.collection": "travel_kb_chunks",
    "milvus.dense_dim": 1024,
    # ---- 知识图谱支路（Neo4j，默认关闭；关闭时不导入 neo4j 驱动、不产生任何图库调用） ----
    "graph.enabled": False,
    "graph.uri": "bolt://192.168.10.150:7687",
    "graph.user": "neo4j",
    "graph.password": "",
    "graph.database": "neo4j",
    "graph.timeout_seconds": 5,
    "minio.endpoint": "192.168.10.150:9000",
    "minio.bucket": "travel-kb",
    "minio.access_key": "",
    "minio.secret_key": "",
    # ---- 资料与分块 ----
    "material.allow_pdf": False,
    "material.max_file_size_mb": 10,
    "chunk.target_tokens": "300~600",
    "chunk.overlap_ratio": 0.12,
    # ---- 嵌入 / 重排 / 大模型 ----
    "embedding.provider": "local",
    "embedding.model_name": "BAAI/bge-m3",
    "embedding.model_version": "1.0",
    "embedding.batch_size": 16,
    "embedding.max_concurrency": 2,
    "rerank.enabled": False,
    "rerank.model_name": "BAAI/bge-reranker-base",
    "rerank.timeout": 10,
    "llm.provider": "openai_compatible",
    "llm.model": "",
    "llm.api_base": "",
    "llm.api_key": "",
    "llm.timeout": 60,
    "llm.max_retries": 2,
    "llm.max_concurrency": 5,
    # ---- 查询链 ----
    "rewrite.enabled": False,
    "retrieval.k_per_lane": 20,
    "retrieval.top_n": 5,
    "retrieval.token_budget": 4000,
    "retrieval.rrf_k": 60,
    "abstain.threshold": 0.25,
    "abstain.score_source": "dense_max",
    "qa.question_max_length": 1000,
    "qa.rate_limit_per_minute": 5,
    "query.timeout_ms": 8000,
    "query.first_token_timeout_ms": 3000,
    "cache.enabled": True,
    "cache.capacity": 512,
    # ---- 管理端登录（管理端登录 + 两级角色 + 租户隔离扩展；用户端问答仍匿名） ----
    "auth.cookie_name": "tk_session",          # 会话 Cookie 名（HttpOnly + SameSite=Lax）
    "auth.session_ttl_seconds": 604800,        # 会话有效期（秒，默认 7 天）
    "auth.cookie_secure": False,               # 是否要求 HTTPS Cookie（本地 HTTP 默认 False）
    # ---- Worker ----
    "worker.poll_interval_sec": 2,
    "worker.concurrency": 1,
    "worker.orphan_timeout_sec": 300,
    # ---- 服务与日志 ----
    "server.host": "127.0.0.1",
    "server.port": 8000,
    "logging.path": "data/logs/app.log",
    "logging.level": "INFO",
    "logging.keep_days": 7,
    # ---- 评测（模块 9 T10） ----
    "eval.judge_model": "",
    "eval.top_k_list": [5, 20],
    "eval.judge_temperature": 0,
    "eval.concurrency": 1,
    "eval.sample_ratio": 1.0,
}

# 必须配置的键（启动校验用）
REQUIRED_BASE_KEYS = ("sqlite.path", "mongodb.uri", "milvus.uri", "minio.endpoint", "minio.access_key", "minio.secret_key")
# 启用生成（llm）时还必须配置的键
REQUIRED_LLM_KEYS = ("llm.model", "llm.api_key")

# 密钥类配置项：任何日志/报错都不能打印其值
SECRET_KEYS = ("llm.api_key", "minio.access_key", "minio.secret_key", "mongodb.uri", "graph.password")

# 环境变量名别名表：个别配置项按课件约定的变量名读取（不写 NEO4J_URI / NEO4J_USERNAME）
ENV_ALIASES = {
    "graph.uri": "NEO4J_URL",
    "graph.user": "NEO4J_USER",
    "graph.password": "NEO4J_PASSWORD",
    "graph.database": "NEO4J_DATABASE",
    "graph.timeout_seconds": "NEO4J_TIMEOUT_SECONDS",
}

# 布尔配置项的取值识别
_TRUE_VALUES = ("1", "true", "yes", "on", "是")
_FALSE_VALUES = ("0", "false", "no", "off", "否", "")


def env_name(key: str) -> str:
    """把点分配置键转为环境变量名：`llm.api_key` → `LLM_API_KEY`。"""
    return key.upper().replace(".", "_")


def _coerce(key: str, value: Any) -> Any:
    """把字符串/环境变量值转换为与默认值同类型的值。"""
    default = DEFAULTS.get(key)
    if isinstance(value, str):
        text = value.strip()
        if isinstance(default, bool):
            low = text.lower()
            if low in _TRUE_VALUES:
                return True
            if low in _FALSE_VALUES:
                return False
            return bool(text)
        if isinstance(default, int) and not isinstance(default, bool):
            try:
                return int(text)
            except ValueError:
                return value
        if isinstance(default, float):
            try:
                return float(text)
            except ValueError:
                return value
        if isinstance(default, list):
            # 列表通过 JSON 或逗号分隔传入：如 "[5, 20]" 或 "5,20"
            import json

            try:
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    return parsed
            except Exception:
                pass
            return [item.strip() for item in text.split(",") if item.strip() != ""]
    return value


def _flatten(data: Mapping[str, Any], prefix: str = "") -> dict:
    """把嵌套 YAML 字典拍平为点分键（数组与标量保持原样）。"""
    result = {}
    for k, v in data.items():
        full = "%s.%s" % (prefix, k) if prefix else str(k)
        if isinstance(v, Mapping):
            result.update(_flatten(v, full))
        else:
            result[full] = v
    return result


def _read_yaml(path: str) -> dict:
    """读取 YAML 配置文件并拍平为点分键；文件不存在或 yaml 不可用时返回空字典。"""
    if not path or not os.path.isfile(path):
        return {}
    if yaml is None:
        raise ConfigError("缺少 PyYAML 依赖，无法读取配置文件：%s" % path)
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, Mapping):
        raise ConfigError("配置文件格式非法（顶层应为映射）：%s" % path)
    return _flatten(data)


def _read_dotenv(path: Optional[str]) -> dict:
    """读取 `.env` 文件为字典；文件不存在返回空字典。不修改 os.environ。"""
    if not path or not os.path.isfile(path):
        return {}
    try:
        from dotenv import dotenv_values

        values = dotenv_values(path)
        return {str(k): v for k, v in values.items() if v is not None}
    except Exception:
        # 运行环境缺 python-dotenv 时的简易解析兜底：KEY=VALUE
        result = {}
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                result[k.strip()] = v.strip().strip('"').strip("'")
        return result


class Settings:
    """只读配置对象：提供 get/get_int/get_float/get_bool/get_list 与启动校验。"""

    def __init__(self, values: Optional[dict] = None):
        """初始化：以 DEFAULTS 为底，叠加外部传入的值（已按优先级合并）。"""
        self._values = copy.deepcopy(DEFAULTS)
        if values:
            for k, v in values.items():
                self._values[k] = v

    def get(self, key: str, default: Any = None) -> Any:
        """读取配置项；`eval.judge_model` 为空时回退到 `llm.model`（SPEC §4.4）。"""
        if key == "eval.judge_model":
            val = self._values.get(key)
            if val in (None, ""):
                return self._values.get("llm.model", default)
            return val
        if key in self._values:
            return self._values[key]
        return DEFAULTS.get(key, default)

    def get_int(self, key: str, default: Optional[int] = None) -> int:
        """读取整数配置项。"""
        val = self.get(key, default)
        try:
            return int(val)
        except (TypeError, ValueError):
            return int(default) if default is not None else 0

    def get_float(self, key: str, default: Optional[float] = None) -> float:
        """读取浮点配置项。"""
        val = self.get(key, default)
        try:
            return float(val)
        except (TypeError, ValueError):
            return float(default) if default is not None else 0.0

    def get_bool(self, key: str, default: Optional[bool] = None) -> bool:
        """读取布尔配置项（兼容 true/false、1/0、yes/no 等写法）。"""
        val = self.get(key, default)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in _TRUE_VALUES
        return bool(val)

    def get_list(self, key: str, default: Optional[list] = None) -> list:
        """读取列表配置项（值可能来自 YAML 列表或逗号分隔字符串）。"""
        val = self.get(key, default)
        if isinstance(val, list):
            return val
        if isinstance(val, str):
            return [item.strip() for item in val.split(",") if item.strip() != ""]
        return list(default or [])

    def as_dict(self, mask_secrets: bool = True) -> dict:
        """返回配置字典副本；默认把密钥类配置项值替换为 "***"（用于日志/报告）。"""
        result = {}
        for k, v in self._values.items():
            if mask_secrets and k in SECRET_KEYS and v not in ("", None):
                result[k] = "***"
            else:
                result[k] = copy.deepcopy(v)
        return result

    def validate(self, require_llm: bool = True) -> None:
        """启动校验：缺必填项抛出 ConfigError（消息只列键名，绝不打印密钥值）。"""
        missing = []
        for key in REQUIRED_BASE_KEYS:
            if str(self.get(key) or "").strip() == "":
                missing.append(key)
        if require_llm:
            for key in REQUIRED_LLM_KEYS:
                if str(self.get(key) or "").strip() == "":
                    missing.append(key)
        if missing:
            raise ConfigError("缺少必填配置项：%s（请通过环境变量或 .env 设置，如 %s）" % (
                ", ".join(missing), ", ".join(env_name(k) for k in missing)))


def load_settings(
    config_path: Optional[str] = None,
    env_path: Optional[str] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> Settings:
    """按优先级加载配置：环境变量 > `.env` > `config/config.yaml` > 默认值。

    参数：
        config_path: YAML 配置文件路径；None 时默认使用项目根目录下 `config/config.yaml`
        env_path: `.env` 文件路径；None 时默认使用项目根目录下 `.env`
        environ: 环境变量映射；None 时使用 os.environ（单测可传入字典）
    返回：
        Settings 只读配置对象
    """
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    yaml_path = config_path if config_path is not None else os.path.join(root, "config", "config.yaml")
    dotenv_path = env_path if env_path is not None else os.path.join(root, ".env")
    env = os.environ if environ is None else environ

    values = {}
    # 1) 最低优先级：默认值（由 Settings 初始化自动带入）
    # 2) config.yaml
    for k, v in _read_yaml(yaml_path).items():
        if k in DEFAULTS:
            values[k] = _coerce(k, v)
    # 3) .env（按大写环境变量名匹配已知配置键；graph.* 使用 ENV_ALIASES 中的 NEO4J_* 变量名）
    dotenv_map = _read_dotenv(dotenv_path)
    for key in DEFAULTS:
        name = ENV_ALIASES.get(key) or env_name(key)
        if name in dotenv_map and dotenv_map[name] not in (None, ""):
            values[key] = _coerce(key, dotenv_map[name])
    # 4) 最高优先级：进程环境变量
    for key in DEFAULTS:
        name = ENV_ALIASES.get(key) or env_name(key)
        if name in env and env[name] not in (None, ""):
            values[key] = _coerce(key, env[name])
    return Settings(values)


# 模块级当前配置实例与访问入口（供 infra/组件按需取用；单测可覆盖）
_current_settings: Optional[Settings] = None


def set_settings(settings: Optional[Settings]) -> None:
    """设置模块级当前配置实例（依赖注入入口；传 None 表示清除）。"""
    global _current_settings
    _current_settings = settings


def get_settings() -> Settings:
    """获取模块级当前配置实例；未设置时按默认路径与当前环境变量加载一次。"""
    global _current_settings
    if _current_settings is None:
        _current_settings = load_settings()
    return _current_settings


__all__ = [
    "ConfigError",
    "DEFAULTS",
    "ENV_ALIASES",
    "REQUIRED_BASE_KEYS",
    "REQUIRED_LLM_KEYS",
    "SECRET_KEYS",
    "Settings",
    "env_name",
    "load_settings",
    "set_settings",
    "get_settings",
]
