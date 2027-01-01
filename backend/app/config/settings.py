"""分层配置：内置默认 < config.toml < WCA_* 环境变量 < 命令行参数（ADR-07）。

密钥只走环境变量或密钥文件；配置文件与命令行里出现密钥一律拒绝启动。
配置解析或校验失败必须抛 ConfigError，由调用方让启动失败，不猜默认值。
"""

from __future__ import annotations

import json
import os
import stat
import tomllib
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

ENV_PREFIX = "WCA_"
CONFIG_PATH_ENV = f"{ENV_PREFIX}CONFIG"
DEFAULT_SECRET_FILE = Path("/run/secrets/provider_api_key")

# 密钥项：只能来自环境变量或密钥文件
SECRET_PATHS = frozenset({"provider.api_key", "auth.token"})
_SECRET_ENV_NAMES = {
    "provider.api_key": f"{ENV_PREFIX}PROVIDER_API_KEY",
    "auth.token": f"{ENV_PREFIX}AUTH_TOKEN",
}


class ConfigError(RuntimeError):
    """配置不可用；调用方必须让启动失败。"""


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ServerConfig(_Section):
    host: str = "0.0.0.0"
    port: int = 8000
    cors_origins: list[str] = Field(default_factory=list)


class AuthConfig(_Section):
    token: str = ""


class WorkspaceConfig(_Section):
    allowed_roots: list[str] = Field(default_factory=lambda: ["/workspace"])


class StoreConfig(_Section):
    events_db: str = "/data/events.db"
    audit_db: str = "/data/audit.db"
    busy_timeout_ms: int = 5000
    # F-41：备份目录；留空表示事件库同级 backups/（生产即 /data/backups）
    backup_dir: str = ""
    backup_keep: int = 7
    backup_interval_s: int = 86400
    max_db_bytes: int = 2 * 1024 * 1024 * 1024
    max_events: int = 5_000_000


class LogConfig(_Section):
    level: str = "INFO"
    format: str = "json"
    dir: str = "/data/logs"
    # F-41：app.log 按大小轮转，避免日志无限增长
    max_bytes: int = 10 * 1024 * 1024
    backup_count: int = 3


class EngineConfig(_Section):
    max_steps_per_turn: int = 50
    max_tokens_per_turn: int = 400000


class BudgetConfig(_Section):
    session_usd: float = 5.0
    warn_ratio: float = 0.8


class ProviderConfig(_Section):
    # openai = 真实实现（F-60）；fake = 假 provider，仅用于无模型时验证引擎与 SSE
    kind: str = "openai"
    # 空串表示"未配置"；由使用方（provider）报错，不在这里猜默认值
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    fallback_model: str = ""
    # 摘要 / 压缩使用的便宜模型；空串表示与主模型相同（F-34）
    summary_model: str = ""
    timeout_s: int = 120
    max_retries: int = 3
    temperature: float = 0.0
    # 单次模型响应允许生成的最大 token 数；与整轮累计预算 max_tokens_per_turn 分开
    max_output_tokens: int = 4096
    # F-37：每 1M token 的美元单价；默认 0 表示不计价（只统计 token）
    price_input_usd_per_1m: float = 0.0
    price_output_usd_per_1m: float = 0.0
    # 缺省（None）按输入单价计；显式配置 0 表示缓存命中的输入免费
    price_cached_input_usd_per_1m: float | None = None


class ToolsConfig(_Section):
    max_output_bytes: int = 32768
    read_default_lines: int = 200
    bash_timeout_s: int = 120


class TrimConfig(_Section):
    head_lines: int = 200
    tail_lines: int = 50
    keep_recent_steps: int = 5


class DedupConfig(_Section):
    enabled: bool = True


class LoopDetectConfig(_Section):
    threshold: int = 3
    # 连续多少步命中循环提醒后强制中止本轮；0 表示只提醒不中止
    stop_after: int = 3


class SummarizeConfig(_Section):
    threshold_ratio: float = 0.75
    keep_recent_steps: int = 3
    # 模型上下文窗口（token）；阈值 = threshold_ratio × window_tokens（04-engine-context.md 3.3）
    window_tokens: int = 32768


class SkillsConfig(_Section):
    max_loaded: int = 5
    max_tokens: int = 4000
    # 技能目录（*.md）；不存在等价于没有技能
    dir: str = "/data/skills"


class ContextConfig(_Section):
    trim: TrimConfig = Field(default_factory=TrimConfig)
    dedup: DedupConfig = Field(default_factory=DedupConfig)
    loop_detect: LoopDetectConfig = Field(default_factory=LoopDetectConfig)
    summarize: SummarizeConfig = Field(default_factory=SummarizeConfig)
    skills: SkillsConfig = Field(default_factory=SkillsConfig)


class SandboxConfig(_Section):
    runtime: str = "docker"
    # H2：信任模式的服务端总开关，默认禁用。即便 API 请求带 confirm=true，
    # 服务端未显式开启时也拒绝切到 host，避免内网任意客户端降级隔离。
    allow_host_mode: bool = False
    image: str = "wca-sandbox:latest"
    network: str = "none"
    net_allowlist: list[str] = Field(default_factory=list)
    cpus: float = 2.0
    memory: str = "2g"
    pids_limit: int = 256
    idle_ttl_s: int = 1800
    uid: int = 1000


class RedactConfig(_Section):
    enabled: bool = True


class SafetyConfig(_Section):
    max_file_bytes: int = 5242880
    # 默认名单随 F-15 / F-16 落地，这里先留空
    protect_globs: list[str] = Field(default_factory=list)
    high_risk_patterns: list[str] = Field(default_factory=list)
    approval_timeout_s: int = 300
    redact: RedactConfig = Field(default_factory=RedactConfig)


class SeamConfig(_Section):
    # F-54：single = 单人默认实现；多用户实现用 register_seam 注册自己的 kind
    kind: str = "single"


class AppConfig(_Section):
    server: ServerConfig = Field(default_factory=ServerConfig)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    workspace: WorkspaceConfig = Field(default_factory=WorkspaceConfig)
    store: StoreConfig = Field(default_factory=StoreConfig)
    log: LogConfig = Field(default_factory=LogConfig)
    engine: EngineConfig = Field(default_factory=EngineConfig)
    budget: BudgetConfig = Field(default_factory=BudgetConfig)
    provider: ProviderConfig = Field(default_factory=ProviderConfig)
    tools: ToolsConfig = Field(default_factory=ToolsConfig)
    context: ContextConfig = Field(default_factory=ContextConfig)
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)
    safety: SafetyConfig = Field(default_factory=SafetyConfig)
    seam: SeamConfig = Field(default_factory=SeamConfig)


def _leaf_paths(model_cls: type[BaseModel], prefix: str = "") -> dict[str, Any]:
    """{点分路径: 注解}，用于环境变量与命令行的键名映射。"""
    paths: dict[str, Any] = {}
    for name, field in model_cls.model_fields.items():
        path = f"{prefix}{name}"
        annotation = field.annotation
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            paths.update(_leaf_paths(annotation, f"{path}."))
        else:
            paths[path] = annotation
    return paths


_KNOWN_PATHS = _leaf_paths(AppConfig)
_ENV_TO_PATH = {
    f"{ENV_PREFIX}{path.replace('.', '_').upper()}": path for path in _KNOWN_PATHS
}


def _coerce(raw: str) -> Any:
    """环境变量 / 命令行只有字符串；能按 JSON 解析就解析，否则原样当字符串。"""
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def _set_path(target: dict[str, Any], path: str, value: Any) -> None:
    node = target
    parts = path.split(".")
    for part in parts[:-1]:
        node = node.setdefault(part, {})
    node[parts[-1]] = value


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _find_secret_paths(data: dict[str, Any], prefix: str = "") -> list[str]:
    hits: list[str] = []
    for key, value in data.items():
        path = f"{prefix}{key}"
        if path in SECRET_PATHS:
            hits.append(path)
        elif isinstance(value, dict):
            hits.extend(_find_secret_paths(value, f"{path}."))
    return hits


def _load_file_layer(path: str | Path | None) -> dict[str, Any]:
    if path is None:
        return {}
    file_path = Path(path)
    if not file_path.is_file():
        raise ConfigError(f"配置文件不存在：{file_path}")
    try:
        data = tomllib.loads(file_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"配置文件解析失败：{file_path}：{exc}") from None
    secrets = _find_secret_paths(data)
    if secrets:
        raise ConfigError(
            "密钥不得写进配置文件，只能走环境变量或密钥文件：" + "、".join(sorted(secrets))
        )
    return data


def _load_env_layer(env: dict[str, str]) -> dict[str, Any]:
    layer: dict[str, Any] = {}
    for name, raw in env.items():
        if not name.startswith(ENV_PREFIX) or name == CONFIG_PATH_ENV:
            continue
        path = _ENV_TO_PATH.get(name)
        if path is None:
            # 只报变量名，不报值，避免把误填的密钥打进日志
            raise ConfigError(f"未知环境变量：{name}")
        _set_path(layer, path, _coerce(raw))
    return layer


def _load_cli_layer(argv: list[str]) -> dict[str, Any]:
    layer: dict[str, Any] = {}
    index = 0
    while index < len(argv):
        token = argv[index]
        if not token.startswith("--"):
            raise ConfigError(f"无法识别的命令行参数：{token}")
        body = token[2:]
        if "=" in body:
            key, raw = body.split("=", 1)
            index += 1
        else:
            if index + 1 >= len(argv):
                raise ConfigError(f"命令行参数 {token} 缺值")
            key, raw = body, argv[index + 1]
            index += 2
        if key in SECRET_PATHS:
            raise ConfigError(f"密钥项 {key} 只能来自环境变量或密钥文件，不能走命令行")
        if key not in _KNOWN_PATHS:
            raise ConfigError(f"未知配置项：{key}")
        _set_path(layer, key, _coerce(raw))
    return layer


def _read_secret_file(path: Path) -> str:
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        raise ConfigError(f"密钥文件 {path} 权限过宽（{oct(mode)}），必须 600")
    return path.read_text(encoding="utf-8").strip()


def _load_secret_file_layer(
    env: dict[str, str], secret_file: str | Path | None
) -> dict[str, Any]:
    layer: dict[str, Any] = {}
    if secret_file is None:
        return layer
    path = Path(secret_file)
    if not path.is_file():
        return layer
    if env.get(_SECRET_ENV_NAMES["provider.api_key"]):
        return layer  # 环境变量优先
    _set_path(layer, "provider.api_key", _read_secret_file(path))
    return layer


def _scrub(message: str, secret_values: list[str]) -> str:
    for value in secret_values:
        if value:
            message = message.replace(value, "***")
    return message


def load_config(
    argv: list[str] | None = None,
    environ: dict[str, str] | None = None,
    config_path: str | Path | None = None,
    secret_file: str | Path | None = DEFAULT_SECRET_FILE,
) -> AppConfig:
    """按 默认 < 文件 < 环境变量 < 命令行 合并后校验；失败抛 ConfigError。"""
    env = dict(os.environ) if environ is None else dict(environ)
    args = [] if argv is None else list(argv)

    file_layer = _load_file_layer(config_path or env.get(CONFIG_PATH_ENV))
    env_layer = _load_env_layer(env)
    cli_layer = _load_cli_layer(args)
    secret_layer = _load_secret_file_layer(env, secret_file)

    merged = _deep_merge(file_layer, env_layer)
    merged = _deep_merge(merged, cli_layer)
    merged = _deep_merge(merged, secret_layer)

    secret_values = [
        str(env.get(name, "")) for name in _SECRET_ENV_NAMES.values()
    ] + [str(secret_layer.get("provider", {}).get("api_key", ""))]

    try:
        return AppConfig.model_validate(merged)
    except ValidationError as exc:
        raise ConfigError("配置校验失败：" + _scrub(str(exc), secret_values)) from None


def redacted_dict(config: AppConfig) -> dict[str, Any]:
    """给启动日志用：密钥项一律打码，其余原样。"""
    data = config.model_dump(mode="json")
    for path in SECRET_PATHS:
        node = data
        parts = path.split(".")
        for part in parts[:-1]:
            node = node[part]
        node[parts[-1]] = "***" if node[parts[-1]] else ""
    return data
