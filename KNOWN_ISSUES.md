# 已知问题登记（Known Issues）

本文件登记代码审计发现、但**当前批次有意未修**的项：要么是设计取舍、要么是低危技术债、
要么需要产品决策。修过的高危项见 git 历史，不在此列。

> 行号为审计时的近似位置，经多次改动后可能有偏移，以函数名为准。

---

## 一、设计取舍（不视为 bug）

- **COMPAT-02-B：任务信号依赖客户端配置。** 无法加头也无法分流的后台任务会被当普通对话落账；固定非空任务头只能用于任务专用条目。
- **会话头只稳定会话，不等于项目隔离或换窗。** 会话头也可能用于辅助任务，不能据此判断是否应落账；Open WebUI 的动态 TASK 模板还会使 MoA 合并答案旁路落账，详见客户端兼容性文档。

- **COMPAT-02-A：既有收尾与错误帧边界。** 工具循环收尾固定 `finish_reason: stop`，对外 `usage` 只计最后一轮，留待 2.0.x；错误帧的 `error` 为字符串，AI SDK 系以 schema 错误呈现，ERR-01 合同冻结，`error_code` 为判据。
- **私有帧居首时 AI SDK 响应元数据为空且不回填。** `response-metadata` 的 `id / model / created` 为空，正文与结束不受影响；`ev_session` 居首是身份合同、私有帧恰两键是本票合同，两者都不为此改（露露 2026-10-04 裁）。

- **ADAPT-01：其它 OpenAI 字段仍不透传。** `presence_penalty` / `frequency_penalty` / `seed` / `response_format` / `logit_bias` / `n` / `user` 在 Anthropic 出站与工具循环仍会丢弃，留待 ADAPT-01。OUT-01 仅处理显式输出上限与 `stop`，具体上游模型的支持范围仍须按其协议确认。
- **纯 `.env` 部署只支持 OpenAI 格式。** Anthropic 原生必须经管理面板配置供应商
  （README 已说明）。因此以下「硬编码 OpenAI / Bearer」是符合该约束的，不修：
  - `/v1/models` 的环境变量兜底分支（`main.py` `list_models`）用 `Authorization: Bearer`。
  - 切窗摘要压缩的异常兜底（`main.py` 约 3348）固定 `use_api_format="openai"`。
  - `resolve_model_endpoint` 的环境变量兜底（`database.py` 约 3691）。
- **`API_BASE_URL` 默认 OpenRouter** 是零配置默认值，刻意保留。

---

## 二、中危：待产品决策 / 需谨慎处理（暂缓）

> ✅ 工具抽屉 auto 钉选语义分叉、并发快照不完整 —— 两项已在后续小 PR 修复：
> auto 统一为纯语义路由（不读 `mcp_manual_ids`，与 `handle_meta_tool` 一致）、
> 锁内一并快照 `_category_embeddings`/`CATEGORIES`/`TOOL_SCHEMAS`/`_external_categories`，
> 并补了 `tests/test_drawer.py` 行为测试。不再列为待办。

- **矛盾检测漏「纯数字/单字事实更新」**（`database.py` `detect_contradictions`）。
  字符重叠兜底对「我女儿五岁 → 六岁」这类整句几乎相同、只改一个字的更新，会算成
  近重复（>0.85）而漏判。`tests/test_logic.py` 有 INFO 标注当前行为。
  → 根治需语义/数值感知，非字符重叠能解决，留待后续。

<a id="kiwi-lock-01"></a>

### KIWI-LOCK-01：Dream promote 与退休用户锁保护（已修复，PR #91，爹爹 2026-09-22 验收放行）

修复前的继承链条四步：

1. 用户主动锁定记忆，写入 `is_permanent=TRUE`、`lock_source='user'`。
2. `dream._execute_dream_action` 执行 `promote`，调用 `database.promote_memory`。
3. `promote_memory` 无条件将锁来源覆盖为 `lock_source='dream'`，保留 `is_permanent=TRUE`。
4. 退休任务启用且 `last_accessed` 非空、超过 `lock_retire_days` 时，`daily_digest.retire_stale_locks` 选中该行，将 `is_permanent` 改为 `FALSE`、`lock_source` 清为 `NULL`。

影响面：用户锁会静默失效；上述退休操作不删除记忆。该链条在基线 `f70c476` 已存在，W2-05b 未改 `promote_memory`、`dream.py` 或 `daily_digest.py`；已由 **LOCK-01** 修复：promote 不改写用户锁、不改写非全局行；退休 UPDATE 原子重核永久状态与 auto/dream 来源，计数、标题与日志依据实际更新行。原有历史误改行不回溯修复。

保留边界：退休年龄沿用 SELECT 时的 `last_accessed` 快照；SELECT 后访问时间刷新仍可能被退休，UPDATE 本票只重核永久状态与锁来源。

---

## 三、低危技术债（登记备查）

> ✅ 已在「顺手清低危」批次修复（不再列为待办）：
> - Dream 软化参数改读已有配置 `auto_soften_*`（不再写死 5/15、不漏 cooldown）
> - `update_user_profile` 回退链补 `default_digest_model`
> - `/admin/credits` 环境兜底改用通用查询 `_query_generic_credits`（不再只认 OpenRouter）
> - OpenAI URL 拼接前归一化后缀（误填 `.../messages`、`.../chat/completions` 不再拼错）
> - 本地搜索解析到 0 条但页面非空时打告警日志（区分「解析失败」与「真无结果」）

### 工具 / MCP / 搜索
- **W2-05b：五个聊天抽屉记忆工具的项目 scope 债已修复（集成分支待验收、未发布）。** 私有执行器的可见集合为 global 只全局、live project 为全局＋当前项目；项目保存落当前项目，全局记忆对项目可见可锁，锁定/解锁只更新可见集合，数量按同一可见集合计数并排除已消化、已删除与已过期项。隔离态拒绝及公共 MCP / debug 合同保持。证据：`T-W2-05b-01…07`、`docs/acceptance/evidence/kiwi_w2_05b_knives.json`；机制见 [抽屉 scope](docs/event-ledger-scope-and-reconciliation.md#chat-drawer-memory-scope-w2-05b)。
- **W2-05 历史与读取合同。** 历史账本行不回填；未知归属行不进新读路径；未带项目默认全局。全局记忆、日历与 Dream 是共享底座，项目私有层单向封闭。scope 每轮只生成一份快照：metadata 与 payload 不一致时按 metadata 读取并记 `scope_mismatch`；已删或未验证项目进入隔离态，只给共享底座。新项目尚未同步完成的首轮会记 `scope_unverified`。
- 外部 MCP **不支持鉴权**：`_normalize_external_servers` 丢弃 `auth`/`headers`，client 也不透传；
  需要 Bearer 的外部 MCP 会 401、且失败被吞成「该 server 无工具」。
  → 属「加能力」而非小修（要给 transport client 透传 header），单独评估，暂留。
- 自家 MCP 靠 URL 子串 `"/memory/mcp"`/`"/calendar/mcp"` 识别（`tool_drawer.py`），改挂载路径会失效。
  → 现行挂载下有效，硬化收益有限，暂留。
- 本地搜索引擎正则匹配结果页 class（`web_search.py`），页面改版会解析到 0 条。
  → **已加告警日志**区分「解析失败」与「真无结果」；但正则本身仍随页面改版失效，根治需换解析方式。
- `record_tool_use` 在 session 被 LRU 淘汰后静默 no-op（`tool_drawer.py`）；影响极小，暂留。

### 认知后台（Dream / 整理 / 提取）
- Dream 自动触发 `should_dream` 的 `5/7/3` 阈值硬编码（`dream.py` ~784），与可配的
  `dream_drowsy_threshold`（默认 30）两套标准不一致。
  → 统一需新增配置项 + schema（属功能改动，非「顺手」），留待后续。
- 后台任务兜底默认模型名硬编码 `anthropic/claude-haiku-4`（OpenRouter 命名风格），非 OpenRouter
  供应商上该 model_id 可能 404。→ 改默认值会影响零配置开箱体验，暂留。

## KIWI-SEC-01a scope and remaining security work

- No built-in authentication, env fallback and default upstream addresses are intentional public behavior. Credentials remain plaintext in DB/env; an actor with admin access can retarget a provider using its stored key. Protect the whole service.
- This patch sanitizes the specified credential/model failure paths, not every exception in the repository. KIWI-ERR-01 handles the enumerated ordinary HTTP exits and six raw internal error dictionaries; unlisted MCP/tool failure channels remain outside this scope. User-authored text and raw database dumps are not secret-filtered.
- MCP Host/Origin setup and exact route mounting remain BUILD-01/SEC-01b work. Embedding versioning/rebuild remains EMB-01 work.
- Compatibility changes and deployment guidance: [security model](docs/security-model.md).

SEC-01a 补丁批复核记录：供应商新建空名称由 ERR-01 改为400 invalid_request；日历周期校验统一invalid_request，细分原因机器码与面板提示归2.0.x #11～#18。

SEC-01a P2：ERR-01 已处理客户端/备份成员解码错误、未知码状态不一致、非ZIP及空query固定串；no_route白名单项保留未使用。观察项暂保留：路径 U+200B 编码、Anthropic 稳定错误二次映射、256B 分块断流丢尾；依赖版本边界由 BUILD-01 处理。

SEC-01a P3 复核登记（本票不改，归2.0.x #5）：OpenAI 的 `data:[DONE]` 无空格变体可能与兜底形成两个 DONE；首行合法、次行垃圾的畸形块可能透传；`data: <html>` 等 SSE 包装的非 JSON 载荷仍可能透传，这两类不在三种裸非 SSE 体拒绝保证内。两分支上游 200 空体仍静默结束；通用账单根路径不剥 `/v1/messages` 后缀（同源但可能路径不兼容）。合法 `id:` / `retry:` / 注释块在 OpenAI 直连流中可原样透传，属协议观察，不当作泄漏修复。

## KIWI-PREP-01

1.7.0 暂留 mcp 1.12.4 的 CVE-2025-66416 / CVE-2026-52869 / CVE-2026-59950，限时例外由 BUILD-01 随 2.0.0 解除；其他扫描结果不豁免。详见 [升级预告](docs/UPGRADING.md)。

预检 fail-open：尚未观察到远程使用、状态口不可达或升级门无法解析时仅提示；登记值存在不证明正确。Zeabur Auto Deploy 和跳过准备版的用户不受预检覆盖。Quick Tunnel 官方不支持 SSE。


## KIWI-BUILD-01

- 集成分支已升 mcp 1.29.1，PREP 的三条 MCP 公告例外在本分支解除；正式用户随 2.0.0 发布取得修复，1.7.0 历史例外仍适用。
- 不内置共享托管后缀（含 zeabur.app / trycloudflare.com），需登记完整域名；Quick Tunnel 不支持 SSE。
- IP 零配置仅适用于没有 Origin 的客户端；Host 校验不等于认证，/v1、/admin、/sync 不因此增加 Host/Origin 拒绝。
- SDK 请求体上限 4 MiB。/calendar/mcp 精确路由已修（SEC-01b，560ec2b，PR #84；集成分支，未发布），本票仅验证 calendar SDK 实例。
- SEC-01a P3 观察项（归2.0.x #5）：只有空白或 : keepalive 的零事件体可能被判 parse_failed；message_start 后混入非 SSE 垃圾会被吞成 role delta + [DONE]。登记后续处理，本票不改。

## KIWI-BUILD-02

- 集成分支 mcp 由 1.29.1 升至 1.30.0，清除 CVE-2026-59951 / CVE-2026-116685 / CVE-2026-116684 / CVE-2026-116686 / CVE-2026-115563；正式用户随 2.0.0 发布取得修复。上一节「已升 mcp 1.29.1」是 BUILD-01 当时的状态。
- 外部 MCP 服务器（`mcp_servers`）的跳转只在登记地址的同一来源内跟随（同主机、两端默认端口的 http → https 亦可），且请求方式须保持不变：流式 HTTP 只跟 307 / 308；SSE 的建流请求各种 3xx 均可，其后每条消息的 POST 只跟 307 / 308。跳到其他主机、其他端口，或从 https 跳回 http（常见于 TLS 在反代终止的服务器补或去尾斜杠时，参见 O-6；哪个写法是正式地址因服务器而异）的 3xx 不再跟随：取列表时该服务器的工具为空，调用时返回 `工具调用失败` 或 `服务器连接失败`。SDK 没有恢复旧行为的开关。处理办法见 [升级预告](docs/UPGRADING.md)。
- 外部工具的 `outputSchema` 用 `$ref` 引用远程地址时，网关不再去取（CVE-2026-116686 的修复）：工具仍在列表里，调用结果需要按那段远程引用校验时返回 `工具调用失败`，结果没用到那段引用时（可选字段缺省、数组为空）照常成功，因此同一工具可能时好时坏。引用自身 `$defs` 不受影响。需由工具作者改为内联或 `$defs`。
- SSE 传输的外部服务器，收消息的地址（POST）一旦失败而流还连着，Kiwi 会一直等回复，这次对话请求随之等待，Kiwi 没有给这一步设总超时。不发心跳的服务器，等到 SDK 的 SSE 读超时（300 秒）放弃；按期发心跳的服务器（实测 SDK 自带的 SSE 服务端，每 15 秒一次），读超时不会触发，等到 400 秒仍未放弃。失败的结果不进工具缓存，下一次请求会再等一遍。这是既有行为（POST 返回 5xx 时 SDK 1.29.1 同样如此），1.30.0 的跳转规则只是多了一种触发方式（POST 被跳到其他来源）。另一种既有的触发方式：SSE 服务器整站用 301 / 302 从 http 升到 https 而登记的是 http 地址，消息 POST 仍发往 http、收到 301 / 302 而送不到（1.29.1 同样卡住）。本票未改，登记备查；修法需要 Kiwi 自己的总超时，只靠读超时不够。
- 外部 MCP 连接或调用失败时，Kiwi 自己那一行日志与返回给模型的文字多为 `unhandled errors in a TaskGroup (1 sub-exception)` 一句，单看这句分不出原因。能分出来的线索：跳转未跟随时，上一行有 HTTP 客户端的请求记录（`HTTP Request: POST <地址> "HTTP/1.1 307 …"`），SSE 的消息 POST 被跳走时 SDK 另记一条 `Error in post_writer`；远程 schema 未取时，批量调用路径返回的是 `Invalid schema for tool …: Unresolvable …`，单次调用路径仍是那一句；连接被拒时没有任何额外线索。这是既有行为，本票未改，登记备查。
- 未升 mcp 2.x：按官方迁移指南，2.x 更换了服务端入口的名称与参数位置，并改用另一套 HTTP 客户端库，需要重做 BUILD-01 的守卫，另行立项。

## KIWI-SEC-01b

- O-6：真机 307（尾斜杠 `/memory/mcp/`、`/calendar/mcp/`、`/calendar/`）的 Location scheme 为 `http`——TLS 在平台 / 反代终止、应用未信任代理头。跟随重定向的客户端可能降到 http。规避：MCP URL 不带尾斜杠。代理头信任（`X-Forwarded-Proto`）评估归 RELEASE-01。
- `/calendar/` 由 404 变 307（Starlette `redirect_slashes`，在门卫之前），不经门卫、不写观察、无安全面；`/calendar/{date}` 非 GET 由 404 变 405。行为变更已写入 CHANGELOG。
- `session_identity` 与本票无关；四本刀账本 schema 不一致（SEC-01a 用 `result` / `--run`）统一归 RELEASE-01。

## KIWI-THINK-01

- 排查 #1～#4 的网关缺省开启、面板未接线与隐式 Anthropic temperature 覆盖已修（5195c66，PR #86；集成分支，未发布）。
- `off` ＝ 网关不主动开启，**不等于强制关闭上游推理**；供应商关闭参数与模型能力归思考档位双仓专项票。`exclude` 只控制是否返回推理内容，不关闭推理。
- 面板档位仍为五档（#69 边界），`xhigh` / `max` 由客户端显式传；面板扩档留给专项票。
- `auto` 对 Anthropic 直连映射 budget 10000 ＋ temperature 1；实际预算受 `max_tokens` 钳制，额度不足时禁用 thinking，详见机制文档。
- 库中历史非法配置值的通用兜底归排查 #10（2.0.x），本票只兜 `reasoning_effort` 一键。`panel` 来源含出厂默认 off，`default` 只表示空 / 非法值兜底。

## KIWI-EMB-01（2.0 集成分支）

向量状态口扫描三表，复杂度 O(N)。格式守门能排除原生 Anthropic，无法判断 OpenAI 格式中转站背后的模型能力。探针诊断不持久化；脱敏只识别凭据原文及 URL 编码，任意编码不保证。worker 内部异常保留 running，等待两分钟租约过期后继续。换模型有每批前/后及结果身份检查，反馈仍可能延后到下一批或重新检查。重新对齐依据当前待处理行，不保证只重试上一轮失败项；新增/变更内容可能改变数量。部署回退前停止新 worker；不要让旧版继续写入同一库并期待其维护新身份。

Status scans are O(N). Native Anthropic format is excluded, but relay capability requires probing. Diagnostics are not persisted and redaction covers literal/URL-encoded credentials only. Unexpected worker failures resume after the two-minute lease expires. Model-change feedback can lag until the next batch/check. Retry re-enumerates current data. Stop new workers before rollback; old application versions do not maintain identity columns.

## KIWI-ERR-01

- 本分支枚举的错误出口已改稳定形，随2.0发布；范围和保留合同见UPGRADING。X1保留嵌套形状、去掉字符串值回显。
- 四个可选体入口空/空白body照旧，非空坏body改400；不再把3953/4166坏体当空体。有效非对象JSON除裁决指定入口外保留现状，归2.0.x。
- W2五处固定响应、记忆系统未启用200、周/月/周期model returned invalid format、embedding-probe200均保留。
- 日历错误子码/面板提示归2.0.x #11～#18；P3 SSE/路径/空体/账单观察归2.0.x #5；路径U+200B与二次映射/分块尾部观察继续登记，不纳入本票证明。
- HTTP/1.1 trace过滤只承诺已验格式中的reason字段；不承诺headers脱敏或全部httpcore版本。


## KIWI-THINK-02: retained compatibility boundaries (2.0.x)

- Nested `reasoning.exclude` is not interpreted; the object is removed by the existing outbound translator. It is not a promise to hide or suppress reasoning output.
- Top-level `include_reasoning` is not normalized: ordinary OpenAI forwarding retains it, while tool-loop reconstruction and Anthropic conversion omit it. This ticket preserves those different paths.
- `minimal` maps lossily to low. Object budgets 1–4999 map to the lowest reasoning tier (5000); the input is a tier selector, not an exact reasoning-token cap. Upstream/model defaults may still reason when the gateway is off.

- `off` 只表示网关不发送思考控制字段，上游模型 / 中转是否仍推理由其自身决定；关闭在特定中转上是否生效归 COMPAT 验收与候选 CAP-01。 Off does not guarantee upstream disablement; COMPAT acceptance and candidate CAP-01 cover that capability.

## KIWI-PROJ-02

- 「项目对话不进全局记忆」已在集成分支修复（未发布）；范围、验证与回退见 [UPGRADING](docs/UPGRADING.md)，机制见 [项目记忆的读写范围](docs/event-ledger-scope-and-reconciliation.md#project-memory-where-extraction-reads-and-writes-kiwi-proj-02)。
- 不回填：升级前已经混进全局的项目内容不自动识别、不自动搬；升级前未提取的项目对话不补提取。
- 关着「事件账本原子写入」时项目内自动提取不生效；全局提取会读到没有归属的新对话。已记下属于项目的对话在任何开关下都不进全局素材。
- 项目记忆只增不减：项目内没有每日整理、清理与 Dream（候选票）。
- 管理面板记忆页尚不能按项目筛选、不显示归属；仪表盘总数为全部归属之和。接口已支持 `scope` / `project_id`。
- 删除项目不删除其记忆（候选票，与「项目是否继承全局记忆」开关同批）。
- 日历日页按「对话现在属于哪里」读取聊天记录：一个对话被移出项目后，它在项目里的那段聊天会进入此后生成的全局日页。记忆提取不受影响（按每句话写入时的归属）。归日历归属专项票。
- 提取节拍为进程内计数，重启归零；多进程部署下各进程各自计数（全局节拍一直如此）。

- Project conversations no longer reach global memory (integration branch, unreleased). No backfill of earlier leaks or of unextracted project turns. Project extraction requires the ledger gate; with it off, global extraction also reads unattributed turns but never a turn recorded as a project's. Project memories only accumulate (no per-project digest, cleanup or Dream). The panel cannot filter memories by project yet; the dashboard total spans every scope. Deleting a project keeps its memories. Calendar day pages read chat history by a conversation's current project, so a conversation moved out of a project brings its earlier project messages into later global day pages; extraction is unaffected. Cadence counters are per process and reset on restart.

## KIWI-BACKUP-01

- 「备份导出再恢复带不回原样」已在集成分支修复（未发布）；格式、恢复规则与回执见 [备份与恢复](docs/backup-and-restore.md)，升级、验证与回退见 [UPGRADING](docs/UPGRADING.md)。
- 面板 ZIP 仍不是整库备份。包里没有：日历页、场景、提醒、评论、梦境日志、记忆之间的关联、压缩摘要、供应商与模型表、项目文件的分块与向量、记忆的向量本身。要带走这些请用数据库整库备份。把它们纳入 ZIP 是后续的票。
- 恢复不生成向量。恢复后到「向量对齐」重建之前，新带回来的记忆只能被关键词搜到。
- 包里有的对话和项目以备份为准整段换回：备份之后在那段对话里新增的消息会被删掉。恢复前可用 `dry_run=true` 看 `counts.conversations.overwritten` 与 `messages_dropped`。记忆不是这样：只改回包里点了名的那几条，其余不碰。
- 一次恢复不是一个大事务。项目、每段对话、分类与记忆、配置、人设各自提交；中途失败后把同一个包再恢复一次即可，已经回来的显示为 `unchanged`。
- 旧包（没有 `manifest.json`）能带回的只有它本来就装着的内容；没有身份号，按「同一个归属、同一个标题、同一段正文」认重复，所以两条内容完全相同的旧记忆恢复后只剩一条。
- 分类按名字认，创建时间不随包走；目标库里的同名分类会被改成备份里的颜色、图标和排序。
- 对话绑定的模型按「供应商名字 + 模型 ID」认。目标库里没有、或有不止一个同名供应商带着同名模型时不绑定，对话照样回来，回执 `notes.conversations_model_unbound` 计数。
- 目标库已有一份不同的人设时默认保留；要换成备份里的需带 `overwrite_system_prompt=true`。只有面板里保存过的人设进包，文件或环境变量里的人设不进。
- 管理面板备份页尚未跟进：仍只显示旧的几个计数，没有预览、没有被跳过条目的清单、没有「还没有向量」的提示、没有人设的选择。这些目前只在接口返回里。
- `rejected_details` 最多列 100 条，超过时 `rejected_details_truncated` 为真；`counts` 始终完整。

- The backup round trip is fixed on the integration branch (unreleased). The panel ZIP is still not a full dump: calendar pages, scenes, reminders, comments, dream logs, memory links, compression summaries, providers and models, project file chunks and the vectors themselves are not in it. Restore does not create vectors. Conversations and projects named in the package are replaced wholesale, while memories are set back one by one and unnamed rows are left alone. A restore is not one large transaction; re-running the same package is always safe. Packages without a manifest carry only what they always carried and are de-duplicated by project, title and content. Categories are matched by name and their creation time is not carried. A model binding that cannot be matched to exactly one provider model is dropped and counted. An existing different persona is kept unless overwriting is requested; only a persona saved in the panel is exported. The panel's backup page does not yet show the preview, the skipped entries, the missing-vector hint or the persona choice. `rejected_details` lists at most 100 entries.
