"""FastAPI 应用（F-01 会话、F-02 发消息、F-03 SSE、F-49 健康检查）。

server 不含业务判断：只做路由、校验、序列化；状态一律以事件日志为准
（architecture.md 第 2 节）。
"""

from __future__ import annotations

import asyncio
import hmac
import json
import time
from collections.abc import AsyncIterator
from typing import Any

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from app.checkpoint import (
    CheckpointConflict,
    CheckpointError,
    CheckpointManager,
    CheckpointNotFound,
)
from app.config import AppConfig, load_config
from app.context.skills import SkillLibrary
from app.engine.loop import Engine, TurnInProgress
from app.observability.cost import summarize_costs
from app.observability.logging import (
    configure_logging,
    get_logger,
    log,
    log_context,
    new_trace_id,
)
from app.provider.base import Provider
from app.provider.factory import build_provider
from app.safety import (
    ApprovalAlreadyDecided,
    ApprovalExpired,
    ApprovalManager,
    ApprovalNotFound,
    ApprovalValidationError,
    PathDenied,
    check_workdir_allowed,
)
from app.sandbox import ModeSwitchError, SandboxManager
from app.sandbox.health import sandbox_available
from app.seam import (
    CREDENTIAL_AUTH_TOKEN,
    CREDENTIAL_PROVIDER_API_KEY,
    build_seam,
    current_principal,
    reset_current_principal,
    set_current_principal,
)
from app.server.files import FileBrowseError, build_tree, read_content
from app.server.terminal import TerminalHub
from app.store.audit import AuditStore, SqliteAuditStore
from app.store.base import EventSeqGapError, EventStore, Session, now_iso
from app.store.maintenance import run_maintenance
from app.store.sqlite import SqliteSessionStore
from app.tools import build_default_registry

DEFAULT_SANDBOX_MODE = "container"
# SSE 心跳：每 15s 一条注释帧（03-api.md 6.2）
HEARTBEAT_S = 15.0
# 断线续传补发的每页条数
BACKFILL_PAGE = 200


class ApiError(Exception):
    """HTTP 错误：只有"请求本身处理不了"才用它（03-api.md 第 1 节）。"""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}


class CreateSessionRequest(BaseModel):
    workdir: str
    title: str = ""


class UpdateSessionRequest(BaseModel):
    title: str | None = None
    status: str | None = None


class SendMessageRequest(BaseModel):
    content: str
    attachments: list[Any] = Field(default_factory=list)


class SandboxModeRequest(BaseModel):
    mode: str
    confirm: bool = False
    reason: str = ""


class ApprovalDecisionRequest(BaseModel):
    decision: str
    scope: str | None = None
    note: str | None = None


class ReviewRequest(BaseModel):
    decision: str


def _error_body(code: str, message: str, details: dict[str, Any]) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "details": details}}


def create_app(
    config: AppConfig | None = None,
    provider: Provider | None = None,
    store: EventStore | None = None,
    audit_store: AuditStore | None = None,
) -> FastAPI:
    cfg = config or load_config()
    configure_logging(
        cfg.log.level,
        cfg.log.format,
        cfg.log.dir,
        max_bytes=cfg.log.max_bytes,
        backup_count=cfg.log.backup_count,
    )
    logger = get_logger("server")

    app = FastAPI(title="wca-backend", version="0.1.0")
    # F-35：事件落 SQLite，重启后历史可恢复；库不可用直接拒绝启动，不做半迁移
    store = store or SqliteSessionStore(
        cfg.store.events_db, busy_timeout_ms=cfg.store.busy_timeout_ms
    )
    audit = audit_store or SqliteAuditStore(
        cfg.store.audit_db, busy_timeout_ms=cfg.store.busy_timeout_ms
    )
    # F-41：启动期维护（每日备份 + 超阈值归档已归档会话）；失败只记日志不阻塞启动
    try:
        app.state.maintenance = run_maintenance(cfg)
    except Exception:
        logger.exception("启动期维护失败")
        app.state.maintenance = {"backups": [], "archived_sessions": []}
    approvals = ApprovalManager(store)
    checkpoints = CheckpointManager(store, audit=audit)
    # F-54：隔离 / 凭证 / 审计导出 / 配额都走 seam；单人默认实现读配置
    seam = build_seam(cfg, audit=audit)
    app.state.seam = seam
    # F-19：密钥只在配置层（经 seam 凭证接口）读取；审计只记键名，绝不记值
    for key_name in (CREDENTIAL_PROVIDER_API_KEY, CREDENTIAL_AUTH_TOKEN):
        if seam.credentials.resolve(key_name):
            audit.record(
                session_id=None,
                category="secret",
                action="read",
                actor="system",
                target=key_name,
                decision="allow",
                detail={"key": key_name},
            )
    # H2：鉴权 token 以 seam 凭证接口为唯一事实源，与启动期审计读取同源；
    # 自定义凭证实现提供 token 而配置为空时也能生效，避免 fail-open。
    auth_token = seam.credentials.resolve(CREDENTIAL_AUTH_TOKEN)
    app.state.config = cfg
    app.state.store = store
    app.state.audit = audit
    app.state.approvals = approvals
    app.state.checkpoints = checkpoints
    # F-30：skills 只在启动时从配置目录加载，索引进稳定前缀，正文由 read_skill 按需取
    skill_library = SkillLibrary.from_dir(cfg.context.skills.dir)
    app.state.skills = skill_library
    app.state.turn_tasks: set[asyncio.Task[None]] = set()
    app.state.idempotency: dict[tuple[str, str], dict[str, Any]] = {}

    if provider is not None:
        provider_name = "injected"
    elif cfg.provider.kind in ("fake", "openai"):
        provider_name = cfg.provider.kind
    else:
        provider_name = "unimplemented"

    def sandbox_emit(event_type: str, payload: dict[str, Any]) -> None:
        session = store.get(str(payload.get("session_id", "")))
        if session is None:
            log(logger, "沙箱事件缺少有效会话，已丢弃", event_type=event_type)
            return
        if event_type == "audit/recorded":
            # F-21 双写：audit.db 为权威，同时落事件摘要供前端时间线展示
            event = audit.record(
                session_id=session.id,
                category=str(payload.get("category", "mode")),
                action="mode_switch",
                actor="user",
                target=str(payload.get("to", "")),
                decision="allow",
                detail={
                    "from": payload.get("from"),
                    "to": payload.get("to"),
                    "reason": payload.get("reason"),
                },
            )
            payload = {**payload, "audit_id": event.id}
        store.append(session, event_type, payload)

    sandbox = SandboxManager(config=cfg, emit=sandbox_emit)
    app.state.sandbox = sandbox
    # 沙箱模式是会话状态，重启后按事件库恢复；不落新事件（切换记录已在历史里）
    for existing in store.list():
        sandbox.restore_mode(existing.id, existing.sandbox_mode)

    terminal_hub = TerminalHub()
    app.state.terminal_hub = terminal_hub
    app.state.engine = Engine(
        store=store,
        registry=build_default_registry(
            skills=skill_library,
            max_loaded=cfg.context.skills.max_loaded,
            max_tokens=cfg.context.skills.max_tokens,
        ),
        sandbox=sandbox,
        provider=provider
        or build_provider(
            cfg,
            api_key=seam.credentials.resolve(CREDENTIAL_PROVIDER_API_KEY),
        ),
        config=cfg,
        approvals=approvals,
        audit=audit,
        checkpoints=checkpoints,
        skills=skill_library,
        on_terminal_output=terminal_hub.publish,
        quota=seam.quota,
    )

    @app.middleware("http")
    async def trace_id_middleware(request: Request, call_next):
        trace_id = new_trace_id()
        request.state.trace_id = trace_id
        # H2：seam 解析出 token 才要求鉴权；默认空串保持内网单人自用的现状。
        # scheme 大小写不敏感、bytes 常量时间比较（非 ASCII token 不会 500）；
        # health 放行供探针与容器编排使用。
        if auth_token and request.url.path != "/api/health":
            supplied = request.headers.get("Authorization", "")
            scheme, _, value = supplied.partition(" ")
            valid = (
                scheme.lower() == "bearer"
                and hmac.compare_digest(value.encode(), auth_token.encode())
            )
            if not valid:
                return JSONResponse(
                    status_code=401,
                    content=_error_body("UNAUTHORIZED", "缺少或无效的鉴权令牌", {}),
                    headers={"X-Trace-Id": trace_id},
                )
        # F-54：每个请求的身份由 seam 解析，后续路由经 contextvar 取用
        principal = seam.isolation.resolve_principal(request.headers)
        token = set_current_principal(principal)
        try:
            with log_context(trace_id=trace_id):
                response = await call_next(request)
        finally:
            reset_current_principal(token)
        response.headers["X-Trace-Id"] = trace_id
        return response

    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status,
            content=_error_body(exc.code, exc.message, exc.details),
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # 只回字段位置与原因，不回输入值，避免把误填的密钥回显出去
        errors = [
            {"loc": list(error["loc"]), "msg": error["msg"], "type": error["type"]}
            for error in exc.errors()
        ]
        return JSONResponse(
            status_code=400,
            content=_error_body(
                "VALIDATION_ERROR", "请求参数不合法", {"errors": errors}
            ),
        )

    @app.exception_handler(EventSeqGapError)
    async def event_seq_gap_handler(
        request: Request, exc: EventSeqGapError
    ) -> JSONResponse:
        # 数据损坏：停止投影，让前端告警而不是继续显示残缺历史（03-api.md 第 9 节）
        logger.error("事件序号不连续：%s", exc)
        return JSONResponse(
            status_code=500,
            content=_error_body("EVENT_SEQ_GAP", str(exc), {}),
        )

    @app.exception_handler(Exception)
    async def internal_error_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("未预期错误")
        return JSONResponse(
            status_code=500,
            content=_error_body(
                "INTERNAL_ERROR",
                "服务器内部错误",
                {"trace_id": getattr(request.state, "trace_id", "")},
            ),
        )

    started_at = time.monotonic()

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        sandbox_ok = await sandbox_available(cfg.sandbox.image)
        db_ok = store.healthy()
        return {
            "status": "error" if not db_ok else ("ok" if sandbox_ok else "degraded"),
            "version": app.version,
            "sandbox_mode": DEFAULT_SANDBOX_MODE,
            "db_ok": db_ok,
            "sandbox_ok": sandbox_ok,
            "uptime_s": int(time.monotonic() - started_at),
            "store": "sqlite" if isinstance(store, SqliteSessionStore) else "memory",
            "provider": provider_name,
        }

    def _session_or_404(session_id: str) -> Session:
        session = store.get(session_id)
        # 无权访问按不存在处理，不向其他用户暴露会话是否存在
        if session is None or not seam.isolation.can_access(
            current_principal(), session
        ):
            raise ApiError(404, "NOT_FOUND", f"会话不存在：{session_id}")
        return session

    @app.post("/api/sessions", status_code=201)
    async def create_session(body: CreateSessionRequest) -> dict[str, Any]:
        principal = current_principal()
        try:
            workdir = check_workdir_allowed(
                body.workdir, seam.isolation.allowed_roots(principal)
            )
        except PathDenied as exc:
            raise ApiError(403, exc.code, exc.message) from None
        if not workdir.is_dir():
            raise ApiError(
                400,
                "VALIDATION_ERROR",
                f"工作区不存在或不是目录：{body.workdir}",
                {"field": "workdir"},
            )
        max_sessions = seam.quota.max_sessions(principal)
        if max_sessions is not None:
            visible = [
                item
                for item in store.list()
                if seam.isolation.can_access(principal, item)
            ]
            if len(visible) >= max_sessions:
                raise ApiError(
                    429,
                    "QUOTA_EXCEEDED",
                    "会话数量已达配额上限",
                    {"limit": max_sessions},
                )
        session = store.create(workdir=str(workdir), title=body.title)
        return session.to_dict()

    @app.get("/api/sessions")
    async def list_sessions() -> dict[str, Any]:
        principal = current_principal()
        items = [
            session.to_dict()
            for session in store.list()
            if seam.isolation.can_access(principal, session)
        ]
        return {"items": items, "next_cursor": None}

    @app.get("/api/sessions/{session_id}")
    async def get_session(session_id: str) -> dict[str, Any]:
        return _session_or_404(session_id).to_dict()

    @app.patch("/api/sessions/{session_id}")
    async def update_session(
        session_id: str, body: UpdateSessionRequest
    ) -> dict[str, Any]:
        session = _session_or_404(session_id)
        if body.status is not None and body.status not in ("active", "archived"):
            raise ApiError(
                400,
                "VALIDATION_ERROR",
                "status 只能是 active 或 archived",
                {"field": "status"},
            )
        store.update(session, title=body.title, status=body.status)
        return session.to_dict()

    @app.delete("/api/sessions/{session_id}")
    async def delete_session(session_id: str) -> dict[str, Any]:
        session = _session_or_404(session_id)
        # 软删：事件保留，只是不再出现在列表与详情里（03-api.md 第 3 节）
        store.update(session, status="deleted")
        return session.to_dict()

    @app.post("/api/sessions/{session_id}/messages", status_code=202)
    async def send_message(
        session_id: str, body: SendMessageRequest, request: Request
    ) -> dict[str, Any]:
        _session_or_404(session_id)
        if not body.content.strip():
            raise ApiError(
                400, "VALIDATION_ERROR", "消息内容不能为空", {"field": "content"}
            )

        idempotency_key = request.headers.get("Idempotency-Key")
        if idempotency_key:
            cached = app.state.idempotency.get((session_id, idempotency_key))
            if cached is not None:
                return cached

        try:
            turn_id, user_seq = app.state.engine.begin_turn(
                session_id, body.content, body.attachments
            )
        except TurnInProgress as exc:
            raise ApiError(
                409,
                "TURN_IN_PROGRESS",
                "该会话已有进行中的轮次",
                {"turn_id": str(exc.args[0])},
            ) from None

        task = asyncio.create_task(app.state.engine.run_turn(session_id, turn_id))
        app.state.turn_tasks.add(task)
        task.add_done_callback(app.state.turn_tasks.discard)

        response = {"turn_id": turn_id, "user_seq": user_seq}
        if idempotency_key:
            app.state.idempotency[(session_id, idempotency_key)] = response
        return response

    @app.post("/api/sessions/{session_id}/interrupt")
    async def interrupt_turn(session_id: str) -> dict[str, Any]:
        _session_or_404(session_id)
        turn_id = app.state.engine.interrupt(session_id)
        if turn_id is None:
            raise ApiError(404, "NO_ACTIVE_TURN", "该会话没有进行中的轮次")
        return {"turn_id": turn_id, "interrupted": True}

    @app.get("/api/sessions/{session_id}/events")
    async def list_events(
        session_id: str,
        after_seq: int = Query(default=0, ge=0),
        limit: int = Query(default=200, ge=1, le=500),
    ) -> dict[str, Any]:
        session = _session_or_404(session_id)
        events = store.events_after(session, after_seq, limit)
        last_returned = events[-1].seq if events else after_seq
        return {
            "items": [event.to_dict() for event in events],
            "next_cursor": (
                str(last_returned) if last_returned < session.last_seq else None
            ),
            "last_seq": session.last_seq,
        }

    @app.get("/api/sessions/{session_id}/stream")
    async def stream_events(session_id: str, request: Request) -> StreamingResponse:
        session = _session_or_404(session_id)
        # 断线续传（F-04）：带 Last-Event-ID 就从它之后补发，不带只推订阅之后的新事件
        raw = request.headers.get("Last-Event-ID")
        resume_from: int | None = None
        if raw is not None:
            try:
                resume_from = int(raw)
            except ValueError:
                raise ApiError(
                    400,
                    "VALIDATION_ERROR",
                    "Last-Event-ID 必须是事件序号",
                    {"header": "Last-Event-ID"},
                ) from None
            if resume_from < 0:
                raise ApiError(
                    400,
                    "VALIDATION_ERROR",
                    "Last-Event-ID 不能为负",
                    {"header": "Last-Event-ID"},
                )
        # 先订阅再补发：补发期间新落的事件进队列，不会丢
        queue = store.subscribe(session_id)

        def frame(event: Any) -> str:
            data = json.dumps(event.to_dict(), ensure_ascii=False)
            return f"id: {event.seq}\nevent: {event.type}\ndata: {data}\n\n"

        async def event_stream() -> AsyncIterator[str]:
            sent = resume_from or 0
            try:
                if resume_from is not None:
                    while True:
                        batch = store.events_after(session, sent, BACKFILL_PAGE)
                        for event in batch:
                            yield frame(event)
                            sent = event.seq
                        if len(batch) < BACKFILL_PAGE:
                            break
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=HEARTBEAT_S)
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
                        continue
                    # 补发与实时流重叠的部分不重发（03-api.md 6.2：不重不漏）
                    if event.seq <= sent:
                        continue
                    yield frame(event)
                    sent = event.seq
            finally:
                store.unsubscribe(session_id, queue)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/sessions/{session_id}/terminal")
    async def stream_terminal(session_id: str) -> StreamingResponse:
        # F-43：只读跟随 bash 输出流；实时流不入事件库，帧结构与 6.1 一致
        _session_or_404(session_id)
        queue = terminal_hub.subscribe(session_id)

        async def event_stream() -> AsyncIterator[str]:
            try:
                while True:
                    try:
                        frame = await asyncio.wait_for(queue.get(), timeout=HEARTBEAT_S)
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
                        continue
                    data = json.dumps(frame, ensure_ascii=False)
                    yield (
                        f"id: {frame['seq']}\nevent: {frame['type']}\n"
                        f"data: {data}\n\n"
                    )
            finally:
                terminal_hub.unsubscribe(session_id, queue)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/sessions/{session_id}/sandbox-mode")
    async def get_sandbox_mode(session_id: str) -> dict[str, Any]:
        session = _session_or_404(session_id)
        return {"mode": sandbox.mode(session.id)}

    @app.post("/api/sessions/{session_id}/sandbox-mode")
    async def switch_sandbox_mode(
        session_id: str, body: SandboxModeRequest
    ) -> dict[str, Any]:
        session = _session_or_404(session_id)
        if body.mode not in ("container", "host"):
            raise ApiError(
                400,
                "VALIDATION_ERROR",
                "mode 只能是 container 或 host",
                {"field": "mode"},
            )
        # 切换会关掉当前执行世界；轮次跑一半时换世界会让工具拿到半新半旧的环境
        if session.active_turn_id is not None:
            raise ApiError(
                409,
                "TURN_IN_PROGRESS",
                "轮次进行中，不能切换沙箱模式",
                {"turn_id": session.active_turn_id},
            )
        try:
            mode = await sandbox.switch_mode(
                session.id,
                session.workdir,
                body.mode,
                confirm=body.confirm,
                reason=body.reason,
            )
        except ModeSwitchError as exc:
            raise ApiError(400, "CONFIRM_REQUIRED", str(exc)) from None
        store.update(session, sandbox_mode=mode)
        return {"mode": mode, "changed_at": now_iso()}

    def _path_api_error(exc: PathDenied) -> ApiError:
        if exc.code == "PATH_NOT_FOUND":
            return ApiError(404, "NOT_FOUND", exc.message)
        return ApiError(403, exc.code, exc.message)

    @app.get("/api/files/tree")
    async def file_tree(
        session_id: str = Query(...),
        path: str = Query(default=""),
        depth: int = Query(default=2, ge=1, le=5),
    ) -> dict[str, Any]:
        session = _session_or_404(session_id)
        try:
            return build_tree(
                session.workdir,
                path,
                depth=depth,
                extra_protect_globs=tuple(cfg.safety.protect_globs),
            )
        except PathDenied as exc:
            raise _path_api_error(exc) from None
        except FileBrowseError as exc:
            raise ApiError(
                404 if exc.code == "NOT_FOUND" else 400, exc.code, exc.message
            ) from None

    @app.get("/api/files/content")
    async def file_content(
        session_id: str = Query(...),
        path: str = Query(...),
        start_line: int | None = Query(default=None, ge=1),
        end_line: int | None = Query(default=None, ge=1),
    ) -> dict[str, Any]:
        session = _session_or_404(session_id)
        try:
            return read_content(
                session.workdir,
                path,
                start_line=start_line,
                end_line=end_line,
                max_file_bytes=cfg.safety.max_file_bytes,
                max_output_bytes=cfg.tools.max_output_bytes,
                default_lines=cfg.tools.read_default_lines,
                extra_protect_globs=tuple(cfg.safety.protect_globs),
            )
        except PathDenied as exc:
            raise _path_api_error(exc) from None
        except FileBrowseError as exc:
            raise ApiError(
                404 if exc.code == "NOT_FOUND" else 400, exc.code, exc.message
            ) from None

    @app.get("/api/sessions/{session_id}/audit")
    async def list_audit(
        session_id: str,
        from_ts: str | None = Query(default=None, alias="from"),
        to_ts: str | None = Query(default=None, alias="to"),
        category: str | None = Query(default=None),
    ) -> dict[str, Any]:
        _session_or_404(session_id)
        items = seam.audit_export.export(
            current_principal(),
            session_id=session_id,
            category=category,
            from_ts=from_ts,
            to_ts=to_ts,
        )
        return {"items": [item.to_dict() for item in items]}

    @app.get("/api/sessions/{session_id}/cost")
    async def get_cost(
        session_id: str, turn_id: str | None = Query(default=None)
    ) -> dict[str, Any]:
        session = _session_or_404(session_id)
        return summarize_costs(
            store.list_costs(session.id),
            budget_usd=seam.quota.quota(session).session_usd,
            turn_id=turn_id,
        )

    @app.get("/api/sessions/{session_id}/trace")
    async def get_trace(
        session_id: str, turn_id: str | None = Query(default=None)
    ) -> dict[str, Any]:
        session = _session_or_404(session_id)
        spans = store.list_spans(session.id, turn_id)
        return {"spans": [span.to_dict() for span in spans]}

    @app.get("/api/sessions/{session_id}/approvals")
    async def list_approvals(
        session_id: str, status: str | None = Query(default=None)
    ) -> dict[str, Any]:
        _session_or_404(session_id)
        if status not in (None, "pending", "approved", "rejected", "expired"):
            raise ApiError(
                400,
                "VALIDATION_ERROR",
                "status 只能是 pending / approved / rejected / expired",
                {"field": "status"},
            )
        items = approvals.list(session_id, status)
        return {"items": [item.to_dict() for item in items]}

    @app.post("/api/sessions/{session_id}/approvals/{approval_id}")
    async def decide_approval(
        session_id: str, approval_id: str, body: ApprovalDecisionRequest
    ) -> dict[str, Any]:
        _session_or_404(session_id)
        try:
            updated = approvals.decide(
                session_id,
                approval_id,
                decision=body.decision,
                scope=body.scope,
                note=body.note,
            )
        except ApprovalValidationError as exc:
            raise ApiError(400, "VALIDATION_ERROR", str(exc)) from None
        except ApprovalNotFound as exc:
            raise ApiError(404, "NOT_FOUND", str(exc)) from None
        except ApprovalAlreadyDecided as exc:
            raise ApiError(409, "APPROVAL_ALREADY_DECIDED", str(exc)) from None
        except ApprovalExpired as exc:
            raise ApiError(409, "APPROVAL_EXPIRED", str(exc)) from None
        return {
            "approval_id": updated.id,
            "status": updated.status,
            "scope": updated.scope,
            "decided_at": updated.decided_at,
        }

    def _checkpoint_api_error(exc: CheckpointError) -> ApiError:
        if isinstance(exc, CheckpointNotFound):
            return ApiError(404, "NOT_FOUND", str(exc))
        if isinstance(exc, CheckpointConflict):
            return ApiError(409, "CHECKPOINT_CONFLICT", str(exc))
        return ApiError(409, exc.code, str(exc))

    @app.get("/api/sessions/{session_id}/diff")
    async def get_diff(
        session_id: str, turn_id: str | None = Query(default=None)
    ) -> dict[str, Any]:
        session = _session_or_404(session_id)
        try:
            return await checkpoints.diff_for_turn(session, turn_id)
        except CheckpointError as exc:
            raise _checkpoint_api_error(exc) from None

    @app.post("/api/sessions/{session_id}/turns/{turn_id}/review")
    async def review_turn(
        session_id: str, turn_id: str, body: ReviewRequest
    ) -> dict[str, Any]:
        session = _session_or_404(session_id)
        if body.decision not in ("accept", "reject"):
            raise ApiError(
                400,
                "VALIDATION_ERROR",
                "decision 只能是 accept 或 reject",
                {"field": "decision"},
            )
        if body.decision == "accept":
            try:
                checkpoint = await checkpoints.accept_turn(session, turn_id)
            except CheckpointError as exc:
                raise _checkpoint_api_error(exc) from None
            return {
                "turn_id": turn_id,
                "reviewed": "accepted",
                "checkpoint_id": checkpoint.id,
            }
        # 轮次进行中回滚会和工作区写入打架（规划文档风险表）
        if session.active_turn_id is not None:
            raise ApiError(
                409,
                "TURN_IN_PROGRESS",
                "轮次进行中，不能回滚",
                {"turn_id": session.active_turn_id},
            )
        try:
            checkpoint, restored = await checkpoints.reject_turn(session, turn_id)
        except CheckpointError as exc:
            raise _checkpoint_api_error(exc) from None
        return {
            "turn_id": turn_id,
            "reviewed": "rejected",
            "checkpoint_id": checkpoint.id,
            "rolled_back": True,
            "restored_files": restored,
        }

    @app.get("/api/sessions/{session_id}/checkpoints")
    async def list_checkpoints(session_id: str) -> dict[str, Any]:
        session = _session_or_404(session_id)
        return {"items": [item.to_dict() for item in checkpoints.list(session.id)]}

    @app.post("/api/sessions/{session_id}/checkpoints/{checkpoint_id}/rollback")
    async def rollback_checkpoint(
        session_id: str, checkpoint_id: str
    ) -> dict[str, Any]:
        session = _session_or_404(session_id)
        if session.active_turn_id is not None:
            raise ApiError(
                409,
                "TURN_IN_PROGRESS",
                "轮次进行中，不能回滚",
                {"turn_id": session.active_turn_id},
            )
        try:
            checkpoint, restored = await checkpoints.rollback_to_checkpoint(
                session, checkpoint_id, trigger="manual"
            )
        except CheckpointError as exc:
            raise _checkpoint_api_error(exc) from None
        return {"checkpoint_id": checkpoint.id, "restored_files": restored}

    return app
