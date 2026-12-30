# 安全设计

> 本文说明执行边界、风险分级与审计机制。安全判断集中在 `safety`，工具层不做权限判断。

## 1. 执行世界 seam

`sandbox` 提供统一的 `ExecutionWorld` 协议（`run` / `read` / `write`），有两个实现：

| 运行时 | 说明 |
|---|---|
| `container`（默认） | Docker 沙箱容器 `wca-sandbox`：非 root（UID 1000）、工作区按宿主原路径绑定挂载、默认无网络、预装标准开发工具链 |
| `host`（信任模式） | 直接在宿主机执行，默认禁用；需服务端开关 `sandbox.allow_host_mode=true`，前端二次确认并填写理由，模式常驻显示，服务重启后存量 host 会话降级为 container |

后端容器通过只读 Docker socket 管理沙箱容器；后端不执行用户命令，沙箱不接触密钥。容器配置包括 `--network none`、`--cpus 2`、`--memory 2g`、`--pids-limit 256`、`--cap-drop ALL`、单次 exec 默认 120s 上限 600s；命令以独立进程组启动，超时或取消时杀整个进程组。

## 2. 十一道防线

| # | 防线 | 实现要点 |
|---|---|---|
| 1 | 容器沙箱 | 挂载范围、网络隔离、资源配额、非 root |
| 2 | 路径沙箱 | 根目录 `realpath` 校验 + 从 root fd 出发逐段 `O_NOFOLLOW` 打开，防 TOCTOU 与软链逃逸 |
| 3 | 只读保护名单 | 保护密钥、`.git`、配置等敏感路径，约束文件工具与检索工具 |
| 4 | 输出截断与去重 | 限制工具输出体积，降低上下文投毒与窗口膨胀 |
| 5 | 命令分级 | 拆链后按最终危害判定；纯只读链放行，高危动作强制审批 |
| 6 | 审批状态机 | 服务端权威，挂起步骤、超时按拒绝、中断即过期，拒绝理由回传模型 |
| 7 | 密钥管理 | 只走环境变量或权限 600 的密钥文件，禁止写入配置与命令行 |
| 8 | 脱敏与外发审计 | 工具输出、模型消息、日志兜底脱敏；每次模型外发记审计 |
| 9 | 审计 append-only | 独立 `audit.db`，数据库触发器守护不可篡改，只读导出 |
| 10 | 检查点与回滚 | 写操作前拍 git 快照，逐轮 Diff 审阅，拒绝即回滚 |
| 11 | 信任模式准入 | 服务端开关 + 二次确认 + 常驻标记 |

## 3. 路径沙箱与保护名单

- 每次读 / 写 / 改（含 `cwd`）先解析绝对路径，再校验根目录 `realpath` 与写权限；实际打开时从 root fd 出发逐段 `O_NOFOLLOW`，避免校验与打开之间的符号链接替换。
- 拒绝原因码：`PATH_OUTSIDE_WORKDIR`、`PATH_PROTECTED`、`PATH_NOT_FOUND`、`PATH_NOT_ALLOWED`。每条拒绝规则都有对应测试。
- 保护名单覆盖 `.git/**`、`**/.env*`、`**/*.pem`、`**/*.key`、`**/id_rsa*`、`**/*.p12`、`node_modules/**`、`.venv/**`、大二进制与容器内系统目录；拒绝优先于允许，默认值不放宽。

## 4. 命令分级与审批

- `safety.classify_command()` 将命令拆链后逐段评估：全段只读、路径都在工作区内、管道下游为安全过滤器 → `readonly`；命中删除 / 写路径 / 越界 `cd` / 内联执行 / 管道接 shell 等 → `high_risk`；其余写工作区 → `workspace_write`。
- 高危清单覆盖递归删除、git 历史覆盖、磁盘与权限变更、网络执行、提权、读取密钥、系统包安装、内联脚本等；解析失败按高危处理。
- 审批状态机（服务端权威）：

```
pending ──approve──> approved ──> done
   ├──reject──────> rejected（理由回给模型）
   └──timeout─────> expired（按拒绝处理）
```

- 授权范围 `once` / `session` / `pattern`（同一高危原因，需二次确认），默认超时 300s；等待期间中断轮次会将审批置 `expired` 并落审计。
- 拒绝理由作为 `ToolOutput(ok=False, text=理由)` 返回模型，让其改方案；审批状态变化双写 `events` 与 `audit_events`。

## 5. 密钥与脱敏

- `WCA_PROVIDER_API_KEY`、`WCA_AUTH_TOKEN` 只接受环境变量或权限 600 的密钥文件，写入 `config.toml` 或命令行会拒绝启动；启动日志与审计只记键名，不记值；沙箱内不注入模型密钥。
- `redact_text()` 识别私钥块、JWT、`sk-` / `ghp_` / `AKIA` 前缀、密码字段、身份证号、通过 Luhn 校验的银行卡号，替换为 `[REDACTED:*]` 并分类计数；银行卡号做 Luhn 校验以避免误伤长数字串。
- 脱敏发生在工具输出落库前、模型外发前，以及日志格式化兜底。每次模型外发记 `audit_events(category=outbound)`，含 `redacted_count` 与缓存命中信息，不记录请求体原文。

## 6. 审计与可观测

- 独立 `audit.db` 的 `audit_events` 表由触发器守护 append-only，记录 `block`、`policy`、`mode`、`secret`、`outbound`、`approval`、`rollback` 等类别；`events` 表同步发 `audit/recorded` 摘要供前端时间线展示。
- 审计通过 `seam` 的 `AuditExporter` 只读导出，便于未来按身份隔离。

## 7. 部署边界

- `auth.token` 默认为空（面向内网自用）；**暴露到公网必须设置 `WCA_AUTH_TOKEN`**，非空时对 `/api/*`（除 `/api/health`）要求 Bearer token。
- `workspace.allowed_roots` 应按需收窄，不要把后端仓库或数据目录挂进沙箱。
- Docker socket 只读挂载是主要暴露面；生产环境应配合 `no-new-privileges`、只读根文件系统等容器加固选项。
