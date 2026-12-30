"""推广留缝接口（F-54，决策 D3）：隔离 / 凭证 / 审计导出 / 配额。

本阶段只提供协议与单人默认实现（`single.py`）；引擎与工具层不依赖具体实现，
接入点只在 server 构造期。多用户实现：实现这里的协议并用 `register_seam`
注册自己的 `seam.kind`，不需要改引擎与工具层。
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Mapping, Protocol, Sequence

from app.store.audit import AuditEvent
from app.store.base import Session

CREDENTIAL_PROVIDER_API_KEY = "provider.api_key"
CREDENTIAL_AUTH_TOKEN = "auth.token"


@dataclass(frozen=True)
class Principal:
    """请求身份。单人模式下固定为 local；多用户实现按请求头解析真实用户。"""

    id: str = "local"
    name: str = "local"


LOCAL_PRINCIPAL = Principal()


@dataclass(frozen=True)
class Quota:
    """单个会话的配额（来自 `QuotaPolicy`，不再直接读配置）。"""

    session_usd: float
    warn_ratio: float
    max_steps_per_turn: int
    max_tokens_per_turn: int


class Isolation(Protocol):
    """用户与工作区隔离。"""

    def resolve_principal(self, headers: Mapping[str, str]) -> Principal: ...

    def allowed_roots(self, principal: Principal) -> Sequence[str]: ...

    def can_access(self, principal: Principal, session: Session) -> bool: ...


class CredentialProvider(Protocol):
    """凭证托管：按名称解析密钥 / 令牌，不把值落到日志或事件。"""

    def resolve(self, name: str, principal: Principal | None = None) -> str: ...


class AuditExporter(Protocol):
    """审计导出：返回调用方可见的审计事件。"""

    def export(
        self,
        principal: Principal,
        *,
        session_id: str | None = None,
        category: str | None = None,
        from_ts: str | None = None,
        to_ts: str | None = None,
    ) -> list[AuditEvent]: ...


class QuotaPolicy(Protocol):
    """配额策略：会话数上限与单会话预算 / 步数 / token 上限。"""

    def quota(self, session: Session) -> Quota: ...

    def max_sessions(self, principal: Principal) -> int | None: ...


class Seam(Protocol):
    isolation: Isolation
    credentials: CredentialProvider
    audit_export: AuditExporter
    quota: QuotaPolicy


_current_principal: ContextVar[Principal] = ContextVar(
    "wca_principal", default=LOCAL_PRINCIPAL
)


def current_principal() -> Principal:
    return _current_principal.get()


def set_current_principal(principal: Principal) -> Token[Principal]:
    return _current_principal.set(principal)


def reset_current_principal(token: Token[Principal]) -> None:
    _current_principal.reset(token)
