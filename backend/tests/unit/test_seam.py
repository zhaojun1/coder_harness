"""F-54 留缝接口：单人默认实现读配置、未知 seam.kind 拒绝启动、可注册替换。"""

from __future__ import annotations

import json

import pytest

from app.config import ConfigError, load_config
from app.seam import (
    CREDENTIAL_AUTH_TOKEN,
    CREDENTIAL_PROVIDER_API_KEY,
    LOCAL_PRINCIPAL,
    build_seam,
    register_seam,
)
from app.store.audit import NullAuditStore
from app.store.memory import SessionStore

pytestmark = pytest.mark.unit


def test_single_user_seam_reads_config():
    cfg = load_config(
        environ={
            "WCA_WORKSPACE_ALLOWED_ROOTS": json.dumps(["/workspace"]),
            "WCA_BUDGET_SESSION_USD": "3.5",
            "WCA_ENGINE_MAX_STEPS_PER_TURN": "7",
            "WCA_PROVIDER_API_KEY": "sk-test",
            "WCA_AUTH_TOKEN": "tok-test",
        },
        secret_file=None,
    )
    seam = build_seam(cfg, audit=NullAuditStore())
    assert seam.isolation.resolve_principal({}) == LOCAL_PRINCIPAL
    assert list(seam.isolation.allowed_roots(LOCAL_PRINCIPAL)) == ["/workspace"]

    store = SessionStore()
    session = store.create(workdir="/workspace")
    assert seam.isolation.can_access(LOCAL_PRINCIPAL, session) is True
    assert seam.credentials.resolve(CREDENTIAL_PROVIDER_API_KEY) == "sk-test"
    assert seam.credentials.resolve(CREDENTIAL_AUTH_TOKEN) == "tok-test"

    quota = seam.quota.quota(session)
    assert quota.session_usd == 3.5
    assert quota.max_steps_per_turn == 7
    assert seam.quota.max_sessions(LOCAL_PRINCIPAL) is None
    assert seam.audit_export.export(LOCAL_PRINCIPAL, session_id=session.id) == []


def test_unknown_seam_kind_rejected():
    cfg = load_config(environ={"WCA_SEAM_KIND": "nope"}, secret_file=None)
    with pytest.raises(ConfigError):
        build_seam(cfg, audit=NullAuditStore())


def test_register_seam_replaces_implementation():
    cfg = load_config(
        environ={"WCA_SEAM_KIND": "unit-stub"}, secret_file=None
    )
    sentinel = object()
    register_seam("unit-stub", lambda cfg, audit: sentinel)
    assert build_seam(cfg, audit=NullAuditStore()) is sentinel
