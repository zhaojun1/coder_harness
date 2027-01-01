# 项目框架图与模块设计说明：先看全图，再逐个问"为什么这么搭"

> **定位**：给第一次接触本项目的人看的架构入门文档。先给一张能指认所有模块的全景图，再按图逐个讲每个模块**做什么**、**为什么这么设计**、**这样设计好在哪**、**为什么不选另一种方案**。
> **读法**：先看第 1 节的框架图，再看第 2 节的一轮对话时序，然后按第 3 节顺着图逐个模块读。想查正式契约，转 [architecture.md](architecture.md)；想按代码走一遍具体调用，直接看 `backend/app/engine/loop.py` 与 `backend/app/server/app.py`。
> **说明**：文中所有模块与机制均对应仓库内真实代码；具体验证命令见根目录 `README.md`。

---

## 1. 整个项目的框架图

这张图把项目拆成五层：**接入层 → 编排层 → 能力层 → 安全与执行边界 → 基础层**，加上左边的浏览器、右边的外部系统，以及旁边独立运行的评测工具。箭头表示"谁调用谁 / 数据往哪流"，不是文件里 import 的全部细节。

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

### 怎么读这张图（三句话）

1. **一条主线**：浏览器发消息 → `server` 落事件并启动 `engine` → `engine` 让 `context` 组提示词、让 `provider` 问模型 → 模型要工具时，`safety` 先把关、`tools` 再执行、`sandbox` 才真正碰文件和命令 → 结果回到 `engine`，继续下一轮，直到任务结束。
2. **一个事实源**：`store` 里的事件日志是唯一权威；前端页面只是把事件"投影"出来。`server` 的 SSE 接口负责把新事件推给浏览器，断线后按 `Last-Event-ID` 补发。
3. **两条不能跨的线**：工具层只能通过 `ExecutionWorld` 碰文件与进程（不能自己 `open()` 或 `subprocess`）；审批与权限判断只属于 `safety`，工具内部不做权限判断。

---

## 2. 执行流程：顺着图看一遍一轮对话

框架图是静态的"地图"，下面这张时序图是动态的"走法"。后续讲每个模块时，都可以对号入座。

```mermaid
sequenceDiagram
  autonumber
  actor U as 用户
  participant F as 前端 projection
  participant S as server
  participant E as engine
  participant C as context
  participant P as provider
  participant SF as safety
  participant T as tools
  participant SB as sandbox
  participant ST as store

  U->>S: POST /api/sessions/{id}/messages
  S->>ST: append(user/message, turn/started)
  S-->>F: 202 返回 turn_id（立即响应）
  S->>E: run_turn(session_id, turn_id)
  loop 步骤循环（有工具调用就继续）
    E->>ST: 读事件历史
    E->>C: 组装提示词 + 规则裁剪
    C-->>E: messages
    E->>P: 请求模型（流式）
    P-->>E: assistant/text_delta → assistant/message
    E->>ST: 落事件（SSE 推给前端）
    opt 模型请求调用工具
      E->>SF: classify_command（bash）/ 路径校验
      alt 高危且需审批
        SF-->>E: 挂起等待用户决定
        U->>S: POST approvals/{id}
        S->>SF: 写审批状态（服务端权威）
      end
      E->>T: registry.dispatch()
      T->>SB: ExecutionWorld.run / read / write
      SB-->>T: ExecResult
      T-->>E: ToolOutput(ok=True/False, text)
      E->>ST: 落 tool/call_* 与工具输出全文
    end
  end
  E->>ST: 落 turn/finished 与 budget/updated
  ST-->>F: SSE 推送事件
  F->>F: 纯函数投影，重建界面
```

注意两个容易看错的地方：

- **模型发出工具调用 ≠ 工具已经执行**。`provider` 只是把模型"我想调 `bash`"的意图交给 `engine`；`engine` 先过 `safety`，再经 `tools` 分发，真正执行发生在 `sandbox`。
- **HTTP 返回 202 不等于这一轮做完了**。`send_message` 落完 `user/message` 就立刻返回 `turn_id`（`backend/app/server/app.py:419`），后台任务通过 SSE 事件一条条把进度送出来。

---

## 3. 按框架图逐个模块讲设计思想

每个模块统一用四段：**做什么** → **为什么这么设计** → **好处** → **为什么不用其他方案**。引用路径都是当前工作区里的真实文件。

### 3.1 前端 `frontend/src/`：事件的投影，不是第二个大脑

**做什么**：`WorkbenchPage.tsx` 组织工作区界面；`ChatStream.tsx`、`ToolCard.tsx`、`ApprovalModal.tsx`、`DiffPanel.tsx`、`TerminalView.tsx` 等展示对话、工具卡片、审批弹窗、逐轮 Diff 与只读终端；`api/client.ts` 连 HTTP 和 SSE；`projection.ts` 用纯函数把事件序列算成界面状态。

**为什么这么设计**：把"页面长什么样"变成 `f(事件列表)`。因为用户会刷新页面、网络会断、审批弹窗在重连后还得在，只要事件日志还在，按同样的顺序投影就能得到同样的界面（`frontend/src/projection.ts:4-7` 的注释明确写了这一条，对应 ADR-01）。SSE 帧带 `id: <seq>`，重连时浏览器自动带 `Last-Event-ID`，服务端先订阅再补发、按 `seq` 去重（`backend/app/server/app.py:481-540`）。

**好处**：刷新页面不丢状态；断线重连不重不漏；排查问题时只需看事件日志，不用猜前端内存里发生过什么。

**为什么不用其他方案**：
- *不用"前端自己维护状态 + 后端给一份快照"*：快照和增量推送一旦对不齐，刷新后界面会和真实执行结果不一致；本项目把"事实源只有一份"当成硬约束。
- *不用轮询 HTTP 拉事件*：模型流式输出、工具实时日志需要低延迟，轮询会有延迟和浪费。
- *不做完整代码编辑器 / LSP*：工作区里改代码由 Agent 完成，前端只做只读文件浏览（`FileTree` / `FileViewer`）和 Diff 审阅，避免为了"看着像 IDE"把复杂度堆到前端。

---

### 3.2 `server`：薄接入层，也是唯一的装配根

**做什么**：`backend/app/server/app.py` 的 `create_app()` 是启动装配点：创建 SQLite 事件库与审计库、运行启动期维护、加载 skills、构造 `SandboxManager`、`ToolRegistry`、`Engine`、`TerminalHub` 和 seam，然后挂上 HTTP 路由与中间件。路由只做参数校验、会话鉴权、序列化与 SSE 推送，例如 `POST /api/sessions/{id}/messages`（419 行）、`GET /api/sessions/{id}/stream`（481 行）、`POST /api/sessions/{id}/approvals/{approval_id}`（711 行）、`GET /api/sessions/{id}/diff`（746 行）。

**为什么这么设计**：`server` 被明确要求"不含业务判断"（`docs/architecture.md` 第 1、2 节）。所有业务状态由 `engine` 推进并落 `store`，`server` 只把请求翻译成对引擎/仓储的调用。同时把依赖装配集中在 `create_app()` 一个地方，测试时可以直接注入 `provider` / `store` / `audit_store` 替换成假实现。

**好处**：业务循环可以脱离 HTTP 单独测试；换前端或加新接口不用改引擎；依赖方向清楚，不会出现"引擎反过来调用路由"的环。

**为什么不用其他方案**：
- *不用把业务逻辑写进路由*：路由里一旦有"这个命令要不要审批""这一步要不要裁剪"的判断，同样的规则就会在 SSE、中断、评测 CLI 里各写一遍，迟早不一致。
- *不用 DI 框架自动扫描注入*：当前是单人自用的小后端，显式在 `create_app()` 里构造十来个对象，比引入容器框架更直观，出错也更容易定位；要换实现时改这一处即可。

---

### 3.3 `engine`：整个系统的指挥中心

**做什么**：`backend/app/engine/loop.py` 的 `Engine` 管一轮对话的完整生命周期：`begin_turn()` 同步落 `user/message` 与 `turn/started`（155 行）；`run_turn()` 启动后台任务；`_run_steps()` 跑"组提示词 → 请求模型 → 过安全网关 → 分发工具 → 处理工具结果"的循环（284 行）；`interrupt()` 取消进行中的轮次（178 行）；此外还负责审批挂起与唤醒（`_approval_gate`，1428 行）、预算闸门（`_cost_gate`，1640 行）、摘要与压缩触发、span 树与事件发射（`_emit`，1865 行）。

**为什么这么设计**：Agent 的本质是"模型提意图、程序控流程"的循环，所以把循环、停止条件、异常和重试策略收在一个模块里。模型只负责"下一步做什么"，**决定权与执行权都在 `engine`**。工具错误被约定为 `ToolOutput(ok=False, text=原因)` 返回给模型，而不是抛异常炸掉整轮（ADR-03），于是模型能读到"权限不足/参数不对"并自己改方案。模型输出被 `max_tokens` 截断或返回空响应时，引擎落 `turn/failed`（`PROVIDER_OUTPUT_TRUNCATED` / `PROVIDER_EMPTY_RESPONSE`），不把"没说完"当成正常结束；连续 `loop_detect.stop_after` 步命中重复调用提醒时，引擎主动中止并落 `turn/failed(LOOP_DETECTED)`，避免无限重复搜索。

**好处**：所有终止条件（无工具调用、步数上限、token/费用上限、用户中断、不可恢复错误）在一个地方收口；事件在哪里发射一目了然；中断和审批这类"中途暂停"有统一的状态管理。

**为什么不用其他方案**：
- *不用现成 Agent 框架（如 LangChain / AutoGen）*：本项目的核心难点是安全网关、事件事实源、审批挂起、Git 检查点和可回放评测，这些都需要自己精确控制；套框架反而要在框架抽象里打洞，且引入额外依赖与许可证审查成本。
- *不用"工具抛异常 + 全局 catch"*：异常会打断循环，模型拿不到可阅读的失败原因，也无法自我纠正；工具返回错误文本更符合"让模型读懂并改方案"的目标。
- *不并行执行工具*（ADR-08）：并行主要对只读工具有意义，先把串行正确性、审批顺序和事件顺序做扎实；只读工具可按需并行。

---

### 3.4 `context`：管好模型每次能看到的内容

**做什么**：`prompt.py` 组装系统提示词，分成跨步骤不变的稳定前缀 `build_stable_prefix()`（102 行）和随状态变化的动态后缀 `build_dynamic_suffix()`（117 行）；`messages.py` 的 `build_messages()` 从事件历史重建发给模型的消息（33 行）；`trim.py` 的 `apply_rule_trim()` 做单条截断、重复只读查询去重（`read_file`/`grep`/`glob`，同参数同结果回指首次步骤）、旧结果占位（保留截断摘录，避免模型完全看不到旧结论）、失败收敛与死循环提醒（同一工具+参数在最近窗口内重复达到阈值即提醒，不要求相邻，92 行）；`summarize.py` 生成固定六段摘要并做自洽自检；`skills.py` 从目录加载技能，只把索引放进前缀，正文由 `read_skill` 按需取。

**为什么这么设计**：模型的上下文窗口有限、而且每轮把全部历史重发一遍既贵又慢，更糟的是工具输出动辄几万字节。所以按"先便宜规则、后昂贵模型"的顺序分层处理：先规则裁剪（零成本、可预测），再在超过阈值时调用模型摘要（阈值取裁剪估算与上一次请求真实 `input_tokens` 的较大值，避免估算偏低导致迟迟不触发），并且摘要结果落成 `context/summarized` 事件，刷新或重启后按最后一条有效摘要重建上下文（ADR-11）。稳定前缀则为了命中模型服务的 prompt cache。

**好处**：上下文不会无限膨胀；缓存命中可观测（`assistant/message.usage.cached_tokens`）；即使摘要失败，两次自检不过就保留原上下文并落 `error/raised(SUMMARY_FAILED)`，不会把错误摘要当成事实继续跑。

**为什么不用其他方案**：
- *不用"一上来就让 LLM 摘要全部历史"*：贵、慢、且摘要本身可能丢信息或产生幻觉；先做规则裁剪能把大多数重复读取和大段输出直接处理掉。
- *不用每轮重拼整段系统提示词*：提示词开头一旦变化，prompt cache 就会失效，成本和延迟都上去；所以把工具清单、skills 索引等稳定内容放前缀，把预算余量、todo、提醒放后缀。
- *不用向量数据库做 RAG*：项目里没有 embedding、向量索引或召回排序，代码检索靠 `glob`/`grep` 这类确定性工具；把"用了 RAG"写进架构图会是虚构能力。

---

### 3.5 `provider`：把模型差异挡在引擎之外

**做什么**：`base.py` 定义 `Provider` / `StreamingProvider` 协议与 `ProviderResponse`、`ToolCall`、`Usage`；`openai.py` 实现 OpenAI 兼容接口；`fake.py` 提供脚本化假模型用于测试；`retry.py` 做超时、指数退避与错误码分类；`routing.py` 的 `RoutingProvider` 在主模型重试耗尽后切到 `fallback_model`，摘要/压缩走 `summary_model`，且只在一片未产出时才降级流式，避免文本重复追加。

**为什么这么设计**：引擎只依赖窄协议，不关心底层是本地 Ollama 还是云端 OpenAI 兼容服务。流式统一走 `stream_of()`：支持流式的 provider 直接产出分片，只有 `complete()` 的 provider 用 `CompleteOnlyStream` 降级，引擎依然按 `assistant/text_delta` → `assistant/message` 的顺序发事件。

**好处**：换模型改配置不改代码；测试用 `ScriptedProvider` 就能精确控制"第几次请求返回什么工具调用"，从而验证控制流；降级只在"模型暂不可用"类错误（`PROVIDER_TIMEOUT` 等，`routing.py:26-33`）触发，鉴权失败、上下文超长这类换模型也没用的错误不会白重试。

**为什么不用其他方案**：
- *不用 SDK 强绑定某一家厂商*：模型接口按 OpenAI 兼容协议设计，可直接切换 Ollama 或云端服务，覆盖面更广、依赖更少。
- *不用在引擎里写重试*：重试和降级属于"和模型通信"的细节，放 provider 内部可以让引擎保持干净；业务级的停止条件（预算、步数）仍在引擎里控制。

---

### 3.6 `tools`：能力注册表，而不是权限网关

**做什么**：`base.py` 定义 `Tool` 协议、`ToolDefinition`、`ToolContext`、`ToolOutput` 和 `ReadTracker`（记录"先读后改"）；`registry.py` 的 `ToolRegistry.register()` / `dispatch()` 做工具注册、参数默认值与 JSON Schema 子集校验；`__init__.py` 的 `build_default_registry()` 注册 10 个工具：`read_file`、`write_file`、`edit_file`、`glob`、`grep`、`bash`、`todo_write`、`compact`、`read_skill`、`subagent`。输出按 `truncate_text()` 做 head + tail 截断并写明省略字节数。

**为什么这么设计**：新增工具只需实现 `Tool` 协议并注册到 `ToolRegistry`，引擎与提示词生成都从注册表拿定义，不用改主循环。工具只拿一个 `ToolContext`，里面包含 `world: ExecutionWorld`、路径根、读追踪器和几个由引擎注入的回调（`output_callback`、`compact_callback`、`subagent_callback`），**工具自己不做审批或权限判断**（`tools/base.py`、`docs/architecture.md` 第 1 节）。

**好处**：扩展能力与引擎解耦；所有工具共享同一套参数校验、输出截断和错误返回格式；"先读后改"靠 `ReadTracker` 跨工具调用生效；截断时告诉模型"省略了多少字节"，避免模型误以为看到了全文。

**为什么不用其他方案**：
- *不用工具内部写 `if sandbox_mode == "container"`*：那样每个工具都要知道容器和宿主机的路径映射，切换执行世界就得改全部工具。现在路径转换集中在 `ToolContext.world_path()`（`tools/base.py:82-87`），对应 ADR-04。
- *不用工具自带黑白名单*：审批、命令分级、路径沙箱是 `safety` 的职责；如果散落在各工具里，新增一个工具就可能漏掉检查，等于把安全网关绕过去。
- *不加过窄的"贴心小工具"*：工具太窄会成为强模型的天花板，所以保留 `bash` 这类通用能力，用安全网关而不是阉割工具来控风险。

---

### 3.7 `safety`：所有危险动作必经的网关

**做什么**：`paths.py` 做路径沙箱、保护名单与逐段 `O_NOFOLLOW` 安全读写；`commands.py` 的 `classify_command()` 拆命令链后逐段判定最终危害（只读链可豁免，高危动作强制审批）；`approvals.py` 的 `ApprovalManager` 管审批状态机（创建、等待、决定、超时按拒绝、一次性授权）；`redact.py` 的 `redact_text()` 在送模型前和写日志时过滤密钥、令牌、身份证等敏感信息。

**为什么这么设计**：模型可能写出 `rm -rf`、读越界路径、把密钥回显到上下文，所以安全不能靠"提示词里叮嘱模型别乱来"，也不能靠每个工具自觉。做法是**把闸门放在引擎调用工具之前**：`engine._run_tool()` 在 `bash` 执行前先调 `classify_command()`，判为 `high_risk` 就 `_approval_gate()` 挂起步骤，用户批准才继续；拒绝则把理由作为 `ToolOutput(ok=False)` 回给模型（`engine/loop.py:1190-1236`）。审批状态只由服务端写，超时按拒绝处理（ADR-05）；未识别命令按"写工作区"兜底（ADR-09）。

**好处**：新增工具不增加新的绕过面；高危操作有人工确认与审计记录；敏感信息在出网前被脱敏，外发同时记 `outbound` 审计。

**为什么不用其他方案**：
- *不用"只靠路径沙箱管住 bash"*：路径检查挡不住 `bash` 里的删除、网络请求或管道拼接，所以选了"默认容器 + 命令分级审批"双保险，而不是只做路径字符串校验。
- *不用白名单放行未知命令*：白名单必然漏，模型总能用没列过的写法完成任务；现在按最终危害判断，未识别按高危兜底，纯只读链又能通过，安全和可用两头都顾到。
- *不用前端本地记审批决定*：前端状态可以改、可以丢，服务端权威 + 落库才能保证"拒绝过的命令不会被重放执行"；审计库还用数据库触发器守护 append-only（ADR-06），应用层漏一处也改不了历史。

---

### 3.8 `sandbox`：执行世界的唯一接口

**做什么**：`base.py` 定义 `ExecutionWorld` 协议，只有 `mode()`、`run()`、`read()`、`write()` 四个方法（28–44 行）；`container.py` 用 Docker 容器执行（`wca-sandbox:latest`，`/workspace` 可写、默认无网络、预装编译工具链）；`host.py` 是宿主机信任模式；`manager.py` 按会话管理执行世界与模式恢复；`stream.py` 边读输出边推回调；`health.py` 做健康检查。

**为什么这么设计**：工具层只认这一个协议，至于命令是在容器里跑还是宿主机上跑，由 `SandboxManager` 和会话的 `sandbox_mode` 决定（ADR-04）。沙箱模式是会话状态，重启后按事件库恢复；而且 `sandbox.allow_host_mode` 服务端开关默认禁用，存量 host 会话重启会降级，避免"历史会话把信任模式悄悄带回来"。

**好处**：容器与宿主机两套实现可以分别测试、按需切换，工具代码一行不改；容器默认断网、只挂工作区，把 `bash` 的破坏范围限制在可回滚的目录内；单人自用需要编译/跑测试又不想受容器限制时，才有条件地开信任模式。

**为什么不用其他方案**：
- *不用 gVisor / Firecracker 等更强隔离*：当前定位是单人内网自用，Docker 已就绪，引入新运行时会明显增加部署与调试成本；容器 + 审批 + 脱敏已经覆盖主要风险。
- *不用只保留容器模式*：单人场景下有时需要宿主工具链和效率，所以保留了可显式开启的宿主机降级；但默认必须是容器，且开关默认关闭。
- *不用"工具直接 subprocess"*：那样沙箱形同虚设，也失去取消进程组、超时、OOM 判定和实时输出回调的统一入口。

---

### 3.9 `checkpoint`：敢让 Agent 改文件的前提

**做什么**：`git.py` 做 git 对象操作（`snapshot_tree`、`commit_tree`、`update_ref`、`diff_text`、`restore_tree`，并校验不可信 `.git/config` 与软链父目录）；`diff.py` 解析 unified diff；`manager.py` 在轮次首次写操作前 `prepare_turn()` 拍快照，轮次收尾 `finish_turn()` 有实际文件改动才建独立 git ref 检查点并落 `checkpoint/created`，还提供 `diff_for_turn()`、`accept_turn()`、`reject_turn()`、`rollback_to_checkpoint()`。

**为什么这么设计**：让 Agent 真改文件，就必须能"反悔"。选 git 独立 ref 而不是新建分支或复制目录：git 本来就在工作区里，快照和 diff 是现成能力，独立 ref 不污染用户当前分支，回滚时只恢复工作区文件、不改事件日志。非 git 工作区静默跳过、不阻塞轮次；工作区有用户未提交改动时返回 `409 CHECKPOINT_CONFLICT`，避免把用户的改动一起回滚掉。

**好处**：Diff 审阅里的"拒绝"能真正撤销该轮改动，形成"执行 → 审阅 → 接受/回滚"闭环；每次回滚本身也记为事件和审计，事后可追查。

**为什么不用其他方案**：
- *不用"每步存一份完整目录副本"*：大仓库复制成本高，且无法直接复用 git diff 展示；git 对象库天然做内容寻址和增量存储。
- *不用 `git checkout` 切分支*：会动用户所在分支和 HEAD，打断用户自己的开发节奏；独立 ref + 恢复树只改工作区文件。
- *不用"中断时自动回滚"*：中断只记录"做到哪一步"，工作区改动是否保留由用户在 Diff 审阅里决定（`docs/architecture.md` 3.3），避免误删用户想保留的部分结果。

---

### 3.10 `store`：唯一事实源与 append-only 事件库

**做什么**：`base.py` 定义 `Event`、`Session`、`Checkpoint`、`EventStore` 协议；`sqlite.py` 实现 SQLite（WAL）事件库，`migrations.py` 管理带版本号的迁移（当前含 `sessions`、`events`、`tool_outputs`、`approvals`、`checkpoints`、`cost_ledger`、`spans` 等表），`audit.py` 实现独立 `audit.db` 的审计写入与只读导出，`maintenance.py` 做启动期备份、超阈值会话归档与日志轮转，`memory.py` 是单测用的内存实现。

**为什么这么设计**：所有"发生过什么"都按 `seq` 顺序追加进 `events` 表，且用数据库触发器 `trg_events_no_update` / `trg_events_no_delete` 禁止改删（ADR-06）。工具输出全文单独放 `tool_outputs`，事件里只留摘要，避免大文本撑爆事件流；送模型时再按 `tool_call_id` 取全文。引擎、`server`、`context` 只依赖 `store.base`，不直接 import SQLite 实现。

**好处**：重启后完整恢复会话；刷新页面、断线补发、trace 回放、评测指标计算都基于同一份事件；`seq` 不连续就报 `500 EVENT_SEQ_GAP` 停止投影，不把损坏数据当正常状态展示。

**为什么不用其他方案**：
- *不用"只存最终状态的数据库表"*：最终状态回答不了"这个工具当时为什么被拦""模型改过几次方案"，而审批、审计、Diff 审阅和评测都要复盘过程。
- *不用只靠应用层保证不改历史*：漏写一处 `UPDATE` 就破防，触发器把约束下沉到数据库。
- *不用 PostgreSQL / 消息队列*：单人自用、单机部署，SQLite WAL + 数据卷足够，省掉一个要维护的服务；审计库独立成文件，保证事件归档时审计仍完整留存。

---

### 3.11 `seam`：为"以后推广"留的缝，不是现在的多用户系统

**做什么**：`base.py` 定义四类协议——`Isolation`（身份与工作区隔离）、`CredentialProvider`（凭证解析）、`AuditExporter`（审计导出）、`QuotaPolicy`（配额），以及组合协议 `Seam` 与 `ContextVar` 形式的当前身份；`single.py` 提供单人默认实现。`server.create_app()` 用 `build_seam()` 选择实现，引擎只拿 `QuotaPolicy`，工具层完全不依赖 seam。

**为什么这么设计**：目标是"当前只做单人自用，但推广时不要推倒重来"。先把最容易散落到业务代码里的四个点（谁可以访问、密钥从哪来、审计给谁看、配额按谁算）抽象成接口，默认实现从配置和本地存储读取；将来做多用户时，实现同一组协议并 `register_seam()` 注册新的 `seam.kind` 即可。

**好处**：今天不写账号体系、权限页面这样用不上的功能，明天推广也不用改引擎与工具层；凭证走同一接口还顺带解决了"鉴权 token 和 provider key 的事实源必须一致"的问题（`server/app.py:173-175`）。

**为什么不用其他方案**：
- *不用现在就做完整多租户与 RBAC*：本阶段不做多租户，提前做会因为无真实用户反馈而设计错。
- *不用把 `seam` 塞进工具层*：工作区隔离在会话创建 (`allowed_roots`) 和会话访问 (`can_access`) 处由 `server` 校验即可；工具层保持零依赖，替换 seam 时改动面最小。

---

### 3.12 `config`：分层配置，密钥单独走通道

**做什么**：`settings.py` 用 Pydantic 模型定义全部配置段（`AppConfig`、`ProviderConfig`、`SandboxConfig`、`BudgetConfig` 等），`load_config()` 按 **内置默认 < 配置文件 < `WCA_*` 环境变量 < 命令行参数** 的优先级合并（ADR-07）；`_find_secret_paths()` 拒绝把密钥写进 `config.toml` 或命令行，密钥只能来自环境变量或 `/run/secrets/provider_api_key` 这类密钥文件；`redacted_dict()` 输出脱敏配置视图。

**为什么这么设计**：本地开发改 `config.toml` 最方便，容器部署靠环境变量最自然，两种场景都需要。密钥和文本配置分开，是因为配置文件常被提交、复制、贴到聊天里，而密钥一旦进文件就容易泄露；`_scrub()` 还会在报错信息里抹掉密钥值。

**好处**：同一份代码在本地和容器里换配置就能跑；启动时即拒绝非法密钥来源，而不是等第一次请求时才泄密；配置结构有类型校验，写错字段名会直接报错。

**为什么不用其他方案**：
- *不用单一配置来源*：只用配置文件，容器里就得挂载或生成文件；只用环境变量，本地调参要导出一堆变量，都不顺手。
- *不用把所有值塞进代码默认*：模型地址、预算、沙箱模式需要按环境调整，编译进代码等于每次换参数都要重新构建。

---

### 3.13 `observability`：让"花了多少钱、慢在哪一步"可查

**做什么**：`logging.py` 提供结构化 JSON 日志、`trace_id` 中间件绑定与 `log_context()`；`cost.py` 的 `calculate_cost_usd()` / `summarize_costs()` 按配置单价记账，引擎每次模型响应后写 `cost_ledger`，轮次收尾落 `budget/updated`；引擎还维护 span 树落 `spans` 表，提供 `GET /api/sessions/{id}/trace` 与前端 `TracePanel`。

**为什么这么设计**：Agent 一轮可能请求模型十几次、调工具几十次，只看聊天记录无法判断"为什么慢""为什么钱花光了"。所以把成本与调用树都变成可查询数据：默认单价为 0 表示不计价，配置单价后 `assistant/message.usage.cost_usd` 填实际值，预算超限时引擎发 `budget/exceeded(action=stop)` 自动停。

**好处**：预算预警与自动停有据可依；前端 `CostPanel` / `StatusBar` 能从事件还原成本视图；结合 `trace_id` 可以把一次请求跨日志、事件和 span 串起来排查。

**为什么不用其他方案**：
- *不用外部 APM / 指标系统*：单人内网自用，SQLite + 结构化日志已够用，不引入额外服务与依赖（硬约束 8：先本地跑通，打包与环境往后放）。
- *不用只在日志里打一行 token 数*：日志不便汇总和展示，也没法驱动实时的预算闸门和成本面板。

---

### 3.14 `eval`：不靠"感觉变好了"来判断改动

**做什么**：`tasks.py` 加载任务定义，`runner.py` 在隔离工作区执行验收命令（通常是 `verify.sh` 的退出码），`agent_runner.py` 驱动真实 `Engine` 跑任务，`metrics.py` 汇总十项指标，`compare.py` 做单变量对照判定；入口脚本是 `backend/scripts/eval_run.py` 和 `eval_compare.py`，仓库里已有 8 个带 repo 快照与验收脚本的任务（`eval/tasks/`）。

**为什么这么设计**：改了提示词、裁剪策略或模型后，"我看着好像更聪明了"不能作为依据。评测独立成模块、通过 `Engine` 的真实接口驱动，并用脚本退出码做客观验收，这样**验收能区分对错**（初始任务全部 verify 失败，说明验收脚本不是摆设）。对照实验要求只变一个变量，避免把模型差异、任务差异混在一起。

**好处**：回归时能自动发现"改 A 把 B 弄坏了"；对照结果可复现、可留档；评测模块不改引擎内部状态，不污染业务代码。

**为什么不用其他方案**：
- *不用只靠单元测试*：单测能证明控制流和契约，证明不了"Agent 真的把 bug 修好了"，两者互补。
- *不用为了指标好看改任务集*：任务来自真实仓库、验收命令固定，不刷榜。
- **当前边界**：任务集目前为 8 个合成小任务，全量模型基线、对照实跑与压缩遗漏率抽检尚未完成。

---

## 4. 贯穿全图的几条硬规矩

上面的模块各自讲完了，但整套架构能不能立住，靠的是下面几条**跨模块约定**。它们对应 `docs/architecture.md` 的 ADR。

| 规矩 | 具体做法 | 好处 | 不这么做的代价 |
|---|---|---|---|
| 依赖单向 | 接入 → 编排 → 能力 → 边界 → 基础；`store` / `config` / `observability` 不依赖任何上层 | 改一个模块不会牵连全局，可分层测试 | 出现循环依赖，测试要拉起整个服务 |
| 事件日志是唯一事实源 | 状态由 `events` 追加形成；前端只做投影；SSE 按 `seq` 续传 | 刷新可还原、断线可续传、回放可复现（ADR-01） | 前端与后端各存一份状态，一断线就对不上 |
| 安全网关不可绕过 | 工具只经 `ExecutionWorld` 碰系统；审批、路径、分级全在 `safety`；审批状态服务端权威 | 新增工具不增加绕过面（ADR-04、ADR-05） | 某工具漏写检查，模型就能越权 |
| 工具错误是返回值 | `ToolOutput(ok=False, text=原因)`，不抛异常 | 模型能读懂失败原因并改方案（ADR-03） | 一轮直接崩掉，模型没有自我纠正机会 |
| 默认脱敏 + 外发审计 | 送模型前 `redact_text()`，每次外发记 `outbound` 审计；审计库独立且触发器 append-only | 减少密钥泄露，事后可查（ADR-02、ADR-06） | 密钥随代码内容发给模型且无记录 |
| 留缝不提前实现 | 多用户抽象只留 `seam` 接口与单人实现 | 单人阶段不被账号体系拖累，推广时不推倒重来 | 提前做错的多租户设计，反而要返工 |
| 每次改动可回滚 | 写操作前拍 git 快照，轮次末按实际改动建独立 ref；拒绝即回滚 | 敢让 Agent 真改文件 | 只能"看 Diff 干瞪眼"，或误回滚用户自己的改动 |

这些规矩也有**代价**：串行工具执行牺牲了一点吞吐；事件全量落库带来存储增长（因此有归档与备份维护）；审批挂起会让轮次暂停等待人；独立 git ref 要求工作区是 git 仓库，非 git 目录自动跳过检查点。理解代价，才算真正理解了设计取舍。

---

## 5. 常见误解与当前边界

- **"有 `safety` 就绝对安全"** — 不准确。命令分级和审批是降低风险，不等于形式化证明；沙箱容器的 Docker socket 仍是主要暴露面，所以 `sandbox.allow_host_mode` 默认关闭、可选 Bearer 鉴权由 seam 凭证提供时才启用。
- **"有 `subagent` 工具就是多 Agent 并行"** — 不是。它是只读隔离子循环，把最终结论回传主上下文（`tools/subagent.py`、`engine/loop.py:756`），当前并无多代理并发编排。
- **"有 `seam` 就是多用户系统"** — 不是。当前只有单人默认实现 `SingleUserSeam`；多用户隔离、凭证托管、审计导出、配额策略只是接口留缝。
- **"有 `grep`/`glob` 就是 RAG"** — 不是。项目没有向量检索、embedding 或召回排序。
- **"有 `eval` 就证明改动更好"** — 当前只有 8 个任务，且全量模型对照实跑未完成；它证明的是验收机制能区分对错，不是普遍性能领先。
- **"中断会自动恢复工作区"** — 不会。`interrupt()` 取消任务并落 `turn/interrupted`，已发射事件不回滚，工作区改动由用户在 Diff 审阅里决定如何处理。

---

## 6. 源码索引与延伸阅读

| 关注点 | 代码位置 |
|---|---|
| 装配根与 HTTP / SSE 路由 | `backend/app/server/app.py` |
| 轮次 / 步骤主循环与审批挂起 | `backend/app/engine/loop.py` |
| 执行世界接口与容器 / 宿主机实现 | `backend/app/sandbox/base.py`、`container.py`、`host.py` |
| 路径沙箱、命令分级、审批、脱敏 | `backend/app/safety/` |
| 事件库、迁移与 append-only 触发器 | `backend/app/store/` |
| 事件 → 界面纯函数投影 | `frontend/src/projection.ts` |

**延伸阅读**：[architecture.md](architecture.md)（分层依赖与 ADR）、[security.md](security.md)（安全设计）、[../README.md](../README.md)（安装与测试命令）。
