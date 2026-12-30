"""留缝入口：按 `seam.kind` 选择实现并构造 `Seam`。

内置 `single`（单人默认）；其他实现通过 `register_seam(kind, builder)` 注册。
"""

from __future__ import annotations

from collections.abc import Callable

from app.config import AppConfig, ConfigError
from app.seam.base import (
    CREDENTIAL_AUTH_TOKEN,
    CREDENTIAL_PROVIDER_API_KEY,
    LOCAL_PRINCIPAL,
    AuditExporter,
    CredentialProvider,
    Isolation,
    Principal,
    Quota,
    QuotaPolicy,
    Seam,
    current_principal,
    reset_current_principal,
    set_current_principal,
)
from app.seam.single import (
    ConfigCredentials,
    ConfigQuota,
    SingleUserIsolation,
    SingleUserSeam,
    StoreAuditExporter,
)
from app.store.audit import AuditStore

__all__ = [
    "CREDENTIAL_AUTH_TOKEN",
    "CREDENTIAL_PROVIDER_API_KEY",
    "LOCAL_PRINCIPAL",
    "AuditExporter",
    "ConfigCredentials",
    "ConfigQuota",
    "CredentialProvider",
    "Isolation",
    "Principal",
    "Quota",
    "QuotaPolicy",
    "Seam",
    "SingleUserIsolation",
    "SingleUserSeam",
    "StoreAuditExporter",
    "build_seam",
    "current_principal",
    "register_seam",
    "reset_current_principal",
    "set_current_principal",
]

SeamBuilder = Callable[[AppConfig, AuditStore], Seam]

_SEAM_BUILDERS: dict[str, SeamBuilder] = {}


def register_seam(kind: str, builder: SeamBuilder) -> None:
    _SEAM_BUILDERS[kind] = builder


def build_seam(cfg: AppConfig, *, audit: AuditStore) -> Seam:
    builder = _SEAM_BUILDERS.get(cfg.seam.kind)
    if builder is None:
        raise ConfigError(f"未知的 seam.kind：{cfg.seam.kind}")
    return builder(cfg, audit)


def _build_single(cfg: AppConfig, audit: AuditStore) -> Seam:
    return SingleUserSeam(cfg, audit)


register_seam("single", _build_single)
