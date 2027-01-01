# 网页版编码 Agent 工作台（coder_harness）

[![CI](https://github.com/zhaojun1/coder_harness/actions/workflows/ci.yml/badge.svg)](https://github.com/zhaojun1/coder_harness/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

对话式编码 Agent：网页界面 + 工具卡片 + Diff 审阅 + 内嵌终端；后端是自研 Agent Harness（主循环、工具注册表、上下文工程、审批与回滚），容器沙箱执行。

## 项目框架图

五层结构：**接入层 → 编排层 → 能力层 → 安全与执行边界 → 基础层**。箭头表示"谁调用谁 / 数据往哪流"。

```mermaid
flowchart TB
  browser["浏览器 / React + Vite<br/>WorkbenchPage · projection.ts · client.ts"]
  model["模型服务<br/>OpenAI 兼容接口（Ollama / 云端）"]
  workdir["宿主工作区<br/>git 仓库，位于 allowed_roots 内"]
  sandbox_ctr["Docker 沙箱容器<br/>wca-sandbox：/workspace 可写，默认无网络"]
  volume[("SQLite 数据卷<br/>events.db · audit.db · logs")]

  subgraph access["接入层"]
    server["server<br/>FastAPI 路由 · SSE 推送 · 装配根"]
  end

  subgraph orchestration["编排层"]
    engine["engine<br/>轮次/步骤主循环 · 事件发射 · 中断 · 预算闸门"]
  end

  subgraph capability["能力层"]
    context["context<br/>提示词 · 规则裁剪 · 摘要 · skills"]
    provider["provider<br/>模型请求 · 流式 · 重试 · 路由降级"]
    tools["tools<br/>Tool 协议 · 注册表 · 10 个工具"]
    checkpoint["checkpoint<br/>git 快照 · Diff · 回滚"]
    seam["seam<br/>隔离 / 凭证 / 审计导出 / 配额接口"]
  end

  subgraph boundary["安全与执行边界"]
    safety["safety<br/>路径沙箱 · 命令分级 · 审批 · 脱敏"]
    sandbox["sandbox<br/>ExecutionWorld（container / host）"]
  end

  subgraph foundation["基础层"]
    store["store<br/>EventStore · append-only · 迁移与备份"]
    config["config<br/>分层配置 · 密钥读取"]
    observability["observability<br/>结构化日志 · trace · 成本"]
  end

  eval["eval（独立 CLI）<br/>任务集 · 验收脚本 · 指标 · 对照"]

  browser -->|"HTTP 请求 / SSE 事件流"| server
  server -->|"begin_turn / run_turn / interrupt"| engine
  server -->|"读取事件与审批 / 写审批决定"| store
  server -->|"隔离与凭证"| seam
  server -->|"auth / Bearer（可选）"| config

  engine -->|"组装提示词 / 裁剪 / 摘要"| context
  engine -->|"请求模型"| provider
  engine -->|"分发工具调用"| tools
  engine -->|"高危命令审批 / 外发脱敏"| safety
  engine -->|"按会话取执行世界"| sandbox
  engine -->|"写事件 / 读历史"| store
  engine -->|"拍快照 / 建检查点"| checkpoint
  engine -->|"取配额上限"| seam
  engine -->|"记成本与 span"| observability

  tools -->|"read / write / run"| sandbox
  tools -->|"路径校验 · 保护名单"| safety
  tools -->|"输出截断 · 去重"| context
  provider -->|"base_url / model / key"| config
  provider -->|"HTTPS 请求"| model
  safety -->|"审批状态落库"| store
  sandbox -->|"docker exec"| sandbox_ctr
  sandbox_ctr -->|"绑定挂载"| workdir
  checkpoint -->|"git 快照 / 恢复"| workdir
  store --> volume
  observability --> volume
  eval -->|"驱动真实 Engine"| engine
  eval -->|"verify.sh 验收"| workdir
```

**一条主线**：浏览器发消息 → `server` 落事件并启动 `engine` → `engine` 让 `context` 组提示词、让 `provider` 问模型 → 模型要工具时，`safety` 先把关、`tools` 再执行、`sandbox` 才真正碰文件和命令 → 结果回到 `engine`，继续下一轮直到任务结束。**一个事实源**：`store` 里的事件日志是唯一权威，前端只是把事件投影出来。

逐模块设计思想、一轮对话时序与被否方案见 [docs/project-framework-guide.md](docs/project-framework-guide.md)；分层依赖、时序与 ADR 见 [docs/architecture.md](docs/architecture.md)；安全设计见 [docs/security.md](docs/security.md)。

### 核心设计亮点

- **事件日志单一事实源**：SQLite append-only 事件库 + 纯函数前端投影，刷新可完整还原界面，SSE 支持 `Last-Event-ID` 断线续传。
- **执行世界 seam**：工具层只依赖 `ExecutionWorld` 接口，container / host 切换不改工具代码；容器默认非 root、无网络、资源限额。
- **纵深安全网关**：逐段 `O_NOFOLLOW` 路径沙箱、命令按最终危害分级、服务端权威审批、脱敏与不可篡改审计双写。
- **可撤回的 Agent 写操作**：写前拍 git 检查点，逐轮 Diff 审阅，拒绝即回滚；刷新与重启后审阅状态仍可从事件还原。
- **上下文工程与成本控制**：稳定前缀保 prompt cache，规则裁剪先于 LLM 摘要，预算闸门与成本账本，评测框架支持单变量对照实验。

## 环境前置

以下版本已在 Linux 环境实测通过，其他版本未验证：

| 工具 | 版本 | 用途 |
|---|---|---|
| Python | 3.11.9 | 后端运行时（`requires-python >=3.11`） |
| uv | 0.13.15 | 后端依赖与虚拟环境 |
| Node | 20.20.2 | 前端构建 |
| pnpm | 12.29.0 | 前端依赖 |
| Docker | 26.1.3 | 容器沙箱（`deploy/run-backend.sh` 用到） |

TLS 中间人环境需额外设置 `NODE_EXTRA_CA_CERTS=/etc/ssl/certs/ca-certificates.crt`、`UV_SYSTEM_CERTS=1`。

## 一键安装依赖

在仓库根目录执行：

```bash
./setup.sh
```

脚本只做两件事：按 `backend/uv.lock` 装后端依赖、按 `frontend/pnpm-lock.yaml` 装前端依赖。两个 lock 文件都已提交，装出的版本锁定、可复现。等价的手动命令：

```bash
uv sync --frozen --project backend
pnpm --dir frontend install --frozen-lockfile
```

校验 lock 文件没有漂移：

```bash
cd backend && uv lock --check
pnpm --dir frontend install --frozen-lockfile
```

## 配置

优先级：内置默认 < `config.toml` < `WCA_*` 环境变量 < 命令行参数。

- 本地开发：`config.toml` 已被 `.gitignore` 排除，需自己建（TOML 层级结构见 `backend/app/config/settings.py` 的 `AppConfig`，例如 `[provider]` 下写 `base_url`、`model`）；或按 `.env.example` 的清单 `export WCA_*`。完整可选项以 `settings.py` 为准。
- 密钥（`WCA_PROVIDER_API_KEY`、`WCA_AUTH_TOKEN`）**只能**走环境变量或密钥文件 `/run/secrets/provider_api_key`，写进 `config.toml` 或命令行会拒绝启动。
- 工作区根目录由 `[workspace] allowed_roots` 指定（如 `["/workspace"]`）。建会话时填服务器上的 Linux 路径，如 `/workspace/coder_harness`；不能直接填 `Z:\` 这类盘符路径，否则报 `PATH_NOT_ALLOWED`。
- 输出与预算：`provider.max_output_tokens`（默认 4096）是单次模型响应的输出上限，也是发给模型的 `max_tokens`；`engine.max_tokens_per_turn` 是整轮累计 token 闸门，两者不要混用。

## 跑起来

`start.sh` 是前后端服务管理脚本，在仓库根目录执行；服务后台常驻，日志写到 `data/logs/`，PID 写在 `data/logs/*.pid`：

```bash
./start.sh            # 启动前后端（默认命令，首次自动装依赖，已运行则跳过）
./start.sh status     # 查看运行状态与后端健康
./start.sh stop       # 停止前后端（整进程组回收）
./start.sh restart    # 重启前后端
./start.sh logs       # 实时看日志，可跟 backend / frontend
./start.sh help       # 查看帮助
```

远程浏览器用 `http://<服务器IP>:5173` 访问。

改了沙箱工具链后重建镜像：`deploy/build-sandbox.sh`（构建上下文是仓库根目录，产物 `wca-sandbox:latest`）。

需要分开启动时，用下面的命令：

```bash
# 后端测试（分层 tests/{unit,integration,e2e}，e2e 仍是占位）
cd backend && uv run --frozen pytest -q

# 前端构建（tsc --noEmit + vite build）
pnpm --dir frontend build

# 本地起后端（配置走 WCA_* 环境变量或 WCA_CONFIG 指向的 config.toml）
cd backend && uv run --frozen python -m app.server

# 容器方式起后端（需 Docker，起完打印 /api/health）
deploy/run-backend.sh
```

## 目录

`backend/app/`（server、engine、context、provider、tools、safety、sandbox、store、seam、config 等）、`backend/tests/{unit,integration,e2e}`、`frontend/src/`、`deploy/`（镜像与启动脚本）、`docs/`。细节见 `docs/README.md`。

## 开源许可

[MIT](LICENSE) —— 可自由使用、修改、分发，需保留版权与许可声明；不提供任何担保。
