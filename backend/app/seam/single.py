"""单人默认 seam 实现：所有值来自现有配置，行为与接入 seam 前完全一致。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from app.config import AppConfig
from app.seam.base import (
    CREDENTIAL_AUTH_TOKEN,
    CREDENTIAL_PROVIDER_API_KEY,
    LOCAL_PRINCIPAL,
    AuditExporter,
    Isolation,
    Principal,
    Quota,
)
from app.store.audit import AuditEvent, AuditStore
from app.store.base import Session


class SingleUserIsolation:
    def __init__(self, allowed_roots: Sequence[str]) -> None:
        self._allowed_roots = tuple(allowed_roots)

    def resolve_principal(self, headers: Mapping[str, str]) -> Principal:
        return LOCAL_PRINCIPAL

    def allowed_roots(self, principal: Principal) -> Sequence[str]:
        return self._allowed_roots

    def can_access(self, principal: Principal, session: Session) -> bool:
        return True


class ConfigCredentials:
    def __init__(self, config: AppConfig) -> None:
        self._config = config

    def resolve(self, name: str, principal: Principal | None = None) -> str:
        if name == CREDENTIAL_PROVIDER_API_KEY:
            return self._config.provider.api_key
        if name == CREDENTIAL_AUTH_TOKEN:
            return self._config.auth.token
        raise KeyError(name)


class ConfigQuota:
    def __init__(self, config: AppConfig) -> None:
        self._config = config

    def quota(self, session: Session) -> Quota:
        return Quota(
            session_usd=self._config.budget.session_usd,
            warn_ratio=self._config.budget.warn_ratio,
            max_steps_per_turn=self._config.engine.max_steps_per_turn,
            max_tokens_per_turn=self._config.engine.max_tokens_per_turn,
        )

    def max_sessions(self, principal: Principal) -> int | None:
        return None


class StoreAuditExporter:
    def __init__(self, audit: AuditStore) -> None:
        self._audit = audit

    def export(
        self,
        principal: Principal,
        *,
        session_id: str | None = None,
        category: str | None = None,
        from_ts: str | None = None,
        to_ts: str | None = None,
    ) -> list[AuditEvent]:
        items = self._audit.list(session_id=session_id, category=category)
        if from_ts is not None:
            items = [item for item in items if item.ts >= from_ts]
        if to_ts is not None:
            items = [item for item in items if item.ts <= to_ts]
        return items


class SingleUserSeam:
    def __init__(self, config: AppConfig, audit: AuditStore) -> None:
        self.isolation: Isolation = SingleUserIsolation(
            config.workspace.allowed_roots
        )
        self.credentials = ConfigCredentials(config)
        self.audit_export: AuditExporter = StoreAuditExporter(audit)
        self.quota = ConfigQuota(config)
