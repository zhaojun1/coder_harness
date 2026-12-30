# 架构设计

> 本文描述模块依赖方向、职责边界、关键时序、部署拓扑与技术决策记录（ADR）。字段级契约以源码为准。

## 1. 分层与依赖方向

依赖必须单向，越层依赖与反向依赖一律禁止。

| 层 | 模块 | 允许依赖 | 禁止依赖 |
|---|---|---|---|
| 接入 | `server` | `engine`、`store`、`config`、`observability`、`safety`（仅工作区校验）、`seam`（隔离 / 凭证 / 审计导出 / 配额） | 工具实现细节、沙箱内部结构 |
| 编排 | `engine` | `context`、`provider`、`tools`（仅注册表接口）、`safety`、`store`、`sandbox`（仅 `SandboxManager` 与 `ExecutionWorld` 接口）、`seam`（仅 `QuotaPolicy` 接口） | `server`、前端 |
| 能力 | `tools` | `sandbox`（仅 `ExecutionWorld` 接口）、`safety`（仅路径校验接口）、`context`（仅裁剪接口） | `engine` 内部状态、`server` |
| 能力 | `context` | `config`、`store`（只读历史） | 工具实现、`server` |
| 能力 | `provider` | `config` | `engine`、`tools` |
| 边界 | `safety`、`sandbox` | `config`、`store`（审计写入） | `engine`、`tools`、`server` |
| 能力 | `checkpoint` | `config`、`store`（检查点元数据）、`sandbox`（仅 `ExecutionWorld`） | `server`、工具实现 |
| 基础 | `store`、`config`、`observability` | 无（最底层） | 任何上层 |
| 留缝 | `seam` | `config`、`store`（只读审计与 `Session` 类型） | `engine`、`tools`、`server` |

三条硬规则：

1. 工具层**只**通过 `ExecutionWorld` 触达文件系统与进程；直接 `open()` / `subprocess` 一律禁止。
2. `safety` 不可被工具绕过：路径校验、命令分级、审批是网关职责，工具不得自带权限判断。
3. `server` 不含业务判断，只做路由、校验、序列化、SSE 推送；状态一律以事件日志为准。

`store` 内部拆成 `base`（共享类型 + `EventStore` 接口）、`memory`、`sqlite`，上层只依赖 `base`。`seam` 拆成协议 `app/seam/base.py`（`Isolation` / `CredentialProvider` / `AuditExporter` / `QuotaPolicy` / `Seam`）与单人默认实现 `app/seam/single.py`；替换实现即可接入多用户隔离，不改引擎与工具层。

## 2. 模块边界

| 模块 | 职责 | 对外暴露 | 明确不做 |
|---|---|---|---|
| `server` | 路由、参数校验、序列化、SSE 推送、健康检查 | HTTP / SSE 端点 | 业务判断、把内存状态当事实源 |
| `engine` | 轮次 / 步骤主循环、事件发射、中断、审批挂起与唤醒、检查点触发 | `run_turn()`、事件流 | 工具实现、提示词内容、模型请求细节 |
| `context` | 系统提示词组装、规则裁剪、摘要、skills 渐进加载、预算闸门、错误恢复提醒 | `compose()`、`trim()`、`summarize()` | 工具调用、模型请求 |
| `provider` | 模型请求、流式分片、超时 / 重试 / 退避、路由降级 | `complete()` / `stream()` | 业务重试策略、上下文裁剪 |
| `tools` | 工具实现、注册表、参数校验、输出截断、重复读取去重 | `Tool` 协议、`ToolContext` / `ToolOutput` | 审批、权限判断、命令黑白名单 |
| `safety` | 路径沙箱、只读保护名单、命令分级、审批状态机、密钥、脱敏、审计 | `check_path()`、`classify()`、`request_approval()`、`redact()` | 执行命令、读写文件 |
| `sandbox` | 执行世界：`container`（默认）与 `host`（信任模式）两个实现 | `ExecutionWorld` 协议 | 权限判断、审批 |
| `store` | SQLite 事件 / 审计 / 审批 / 检查点 / 成本读写、迁移与备份 | `EventStore` 接口 | 业务判断 |
| `observability` | 结构化日志、trace id、span、成本累计 | 日志 / span / 成本接口 | 业务判断 |
| `eval` | 任务集、验收命令执行、指标汇总、trace 回放 | 评测 CLI | 引擎内部状态修改 |
| `config` | 分层配置解析、密钥读取 | 配置对象 | 业务默认值硬编码 |
| `seam` | 推广留缝接口：隔离 / 凭证 / 审计导出 / 配额；单人默认实现读配置 | `Seam` 协议、`build_seam()` / `register_seam()` | 多用户账号体系与权限界面 |
| `checkpoint` | git 检查点创建、Diff 计算、回滚 | 检查点接口 | 权限判断 |

## 3. 关键时序

### 3.1 一轮对话（turn）

1. `server` 收到消息 → 校验 → 落 `user/message` 事件（分配 `seq`）→ 立即返回 `turn_id`。
2. `engine` 启动轮次 → 落 `turn/started`。
3. 进入步骤循环：
   1. `context.compose()` 组装提示词（稳定前缀 + 动态后缀）。
   2. `provider` 请求模型；流式分片落 `assistant/text_delta`，完成落 `assistant/message`。
   3. 若模型未请求工具 → 步骤结束，回到轮次收尾。
   4. 若有工具调用 → 逐个处理：`safety` 校验路径与命令分级 → 需要审批则挂起（见 3.2）→ 落 `tool/call_requested` → 执行 → 落 `tool/call_started` / `tool/call_finished` 或 `tool/call_blocked`。
   5. 工具输出经 `context.trim()` 裁剪后进入下一步上下文。
   6. 写操作后触发检查点（见 3.4）。
4. 循环退出条件：无工具调用 / 步数上限 / 预算闸门 / 中断 / 不可恢复错误。
5. 轮次收尾 → 落 `turn/finished` 或 `turn/interrupted` / `turn/failed`；成本汇总落 `budget/updated`。

### 3.2 审批挂起与唤醒

1. `safety.classify()` 判为高危 → `safety.request_approval()` 落库 `approvals(status=pending)` + 落 `approval/requested`。
2. `engine` **挂起**该步骤：不推进、不超时重试模型请求；会话状态可查询。
3. 前端经 SSE 收到 `approval/requested` → 弹审批框。
4. 用户决定 → `POST /approvals/{id}` → `safety` 写状态（仅服务端可写）+ 落 `approval/decided` + 审计事件。
5. `engine` 被唤醒：批准则执行工具；拒绝则把理由作为 `ToolOutput(ok=False, text=理由)` 回给模型，让模型改方案。
6. 超时（默认 300s）→ 状态 `expired`，**按拒绝处理**，落 `approval/expired`。
7. 服务重启后：未决审批保持 `pending`，轮次标记为可恢复（依赖事件持久化）。

### 3.3 中断

1. `POST /interrupt` → 取消该轮次任务。
2. 正在执行的工具：bash 收到取消信号 → 终止进程组 → 落 `tool/call_finished(ok=False, reason=cancelled)`。
3. 已发射的事件**不回滚**（append-only）；事件日志如实记录"做到哪一步被中断"。
4. 轮次落 `turn/interrupted`；会话状态一致，可继续发新消息。
5. 中断不自动回滚工作区改动 —— 是否回滚由用户在 Diff 审阅里决定。

### 3.4 检查点与回滚

1. 一轮内发生写操作 → 轮次结束时建检查点：git 独立 ref → 落 `checkpoint/created`。
2. Diff 审阅：`GET /diff?turn_id=` 返回该轮改动。
3. 用户"接受" → 标记该轮已确认，不做额外动作。
4. 用户"拒绝" → `POST /turns/{turn_id}/review {decision: reject}` → 回滚到该轮之前的检查点 → 落 `checkpoint/rolled_back` + 审计事件。
5. 也可手动回滚到任一检查点：`POST /checkpoints/{id}/rollback`。
6. 回滚只动工作区，不改事件日志；回滚本身也记为事件。

## 4. 部署拓扑

```
浏览器
  │  HTTP + SSE（8000 直连）
  ▼
[后端容器]  FastAPI + engine + tools + safety
  │                    │
  │ docker exec        │ SQLite（WAL）
  ▼                    ▼
[沙箱容器]          [数据卷]  events.db / audit.db / logs
  /workspace ← 工作区（rw）
  其他挂载（ro）
  网络：默认 none
```

- 后端容器通过只读挂载的 Docker socket 起沙箱容器 —— 这是本方案最大的暴露面，socket 仅用于沙箱管理。
- 沙箱容器与后端容器分离：后端不执行用户命令，沙箱不接触密钥。
- SQLite 与日志放数据卷，启动期自动迁移与备份。
- 端口默认 8000 直连；暴露到公网必须启用鉴权（见 [安全设计](security.md)）。

## 5. ADR（架构决策记录）

| 编号 | 决策 | 理由 | 被否方案 | 适用边界 |
|---|---|---|---|---|
| ADR-01 | **事件日志是唯一事实源**，前端只做投影 | 刷新可还原、断线可续传、回放可复现 | 前端自持状态 + 后端快照 | 全系统 |
| ADR-02 | **审计事件双写**：`audit_events` 表为权威，同时在 `events` 发 `audit/recorded` 摘要 | 审计要独立留存与导出，前端时间线又要能展示 | 只写审计表 / 只写事件表 | 审计链路 |
| ADR-03 | **工具错误返回 `ToolOutput(ok=False)`，不抛异常** | 让模型读懂原因并自我纠正 | 抛异常中断轮次 | 工具层 |
| ADR-04 | **执行世界只暴露 `ExecutionWorld` 一个接口** | 切换 container / host 不改工具层 | 工具内按模式写分支 | 执行层 |
| ADR-05 | **审批状态服务端权威** | 模型或插件改写审批等于没有审批 | 前端本地记决定 | 审批链路 |
| ADR-06 | **append-only 用数据库触发器守护**，不靠应用层自觉 | 应用层漏一处就破防 | 只靠约定 | 持久化层 |
| ADR-07 | **配置分层优先级**：默认 < 配置文件 < 环境变量 < 命令行 | 容器部署靠环境变量，本地开发靠配置文件 | 单一来源 | 配置层 |
| ADR-08 | **工具默认串行执行** | 并行只对只读工具有意义，先把正确性做扎实 | 一开始就并行 | 工具调度 |
| ADR-09 | **未识别命令按"写工作区"兜底，高危模式强制审批** | 白名单必然漏，兜底更安全 | 未识别即放行 | 命令分级 |
| ADR-10 | **提示词分段：稳定前缀 + 动态后缀** | 保 prompt cache 复用 | 整段每轮重拼 | 上下文组装 |
| ADR-11 | **规则裁剪先于 LLM 摘要** | 零成本、可预测；arXiv 结论支持 | 一上来就摘要 | 上下文工程 |
| ADR-12 | **不写伪代码进文档** | 文档与代码脱节比没有文档更危险 | 文档里写完整实现草稿 | 全系统 |
