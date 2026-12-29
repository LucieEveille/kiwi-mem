# Changelog

## Unreleased — 2.0.0 integration / KIWI-PROJ-02

- **修复：项目里的对话会被整理进全局记忆。** 自动提取读的是「最近 N 条对话记录」，不分这句话是在哪里说的；全局对话触发提取时，窗口里的项目对话会一起被读走，整理成全局记忆。现在提取素材跟着「这句话发生在哪」走：全局提取只读全局对话，没有开关可以把它关掉。唯一的例外：「事件账本原子写入」（`memory_event_ledger_write_enabled`，默认开）关着的期间，新对话不记归属，全局提取分不出哪句是项目里说的，会一起读。手动整理（`/admin/extract-now`）、手动每日整理（`/admin/daily-digest`、MCP `trigger_digest`）、日历日页的碎片提纲、提取时给模型看的「已有记忆」同样只取全局。
- **新增：项目内自动提取。** 项目里的对话现在也会自动整理记忆，只读本项目的对话、只存进本项目，只在本项目里可见。每个项目有自己的提取节拍。对话后来被移进或移出项目，已经存下的记忆不跟着走，移出前在项目里说的话也不会进全局。回退开关 `project_memory_extract_enabled`（默认开，面板「兼容与回退」）关掉后项目对话恢复 1.x 的「不提取」。
- **备份带归属。** `/sync/export` 的 `memories.json` 每条多一个 `project_id`，恢复时放回原项目。旧备份照旧可恢复。以前导出再恢复，项目记忆会变成全局记忆。
- **行为变化（外部 MCP 客户端）：** 公共 MCP 的 `get_recent` 与 `search_memory` 只看全局记忆（两个工具的请求都带上全局范围），不再带出项目记忆。
- **接口：** `GET /debug/memories` 新增可选参数 `scope=global|all` 与 `project_id=<ID>`，每条返回带 `project_id`；不带新参数时范围不变（列表是全部归属，搜索只搜全局）。带 `project_id` 搜索（`q=`）只在该项目内检索。`scope`、`project_id` 给了但值为空时返回 400，不当作没给。`/admin/extract-now` 的 `project_id` 不是现存项目时返回 400 `invalid_project_id`。
- **修复：带分类或最低重要度搜索会漏结果。** `GET /debug/memories` 带 `q=` 又带 `category_id` 或 `min_importance` 时，以前是先取出前几条再筛：排在前面的其它分类（或重要度不够的）记忆会把要找的挤掉，被筛掉的那几条还会被记一次召回。现在这两个条件和范围一样写进查询里，全局搜索和项目内搜索都是。
- **修复：对话移进项目后点「重新生成」，新回答被当成全局对话。** 重新生成的那一轮以前沿用它原来的归属：在全局问的话，对话移进项目后重新生成，用项目资料写出的新回答仍记成全局，下一次全局提取会把它整理成全局记忆；从一个项目移到另一个项目也一样。现在重新生成的那一轮（问题和新回答一起）记到对话现在所在的项目。对话不在项目里时沿用原来的归属，所以在项目里问过的话不会因为重新生成变成全局。
- **修复：几处写坏的参数返回 500。** `GET /debug/memories` 的 `category_id` 超出整数范围时返回空结果；`project_id` 含空字符时，`/debug/memories` 返回 400 `invalid_request`，`/admin/extract-now` 与 `/v1/chat/completions` 返回 400 `invalid_project_id`。
- **行为变化：** `POST /admin/extract-now` 的请求体不是 JSON 对象（数组、字符串、数字、`null`）时返回 400 `invalid_request`；以前会当成「没带项目」去整理全局。空请求体和 `{}` 仍然是整理全局。
- 升级前后要知道的事、怎么验证、怎么回退见 [升级说明](docs/UPGRADING.md)；机制见 [项目记忆的读写范围](docs/event-ledger-scope-and-reconciliation.md#project-memory-where-extraction-reads-and-writes-kiwi-proj-02)；限制见 [KNOWN_ISSUES](KNOWN_ISSUES.md#kiwi-proj-02)。

- **Fixed: conversations held inside a project could be extracted into global memory.** Extraction read "the latest N ledger rows" wherever they were written, so a global extraction also read project turns inside its window. Material now follows where each row was written: global extraction reads global rows only, and no switch disables that. The one exception: while the event ledger gate (`memory_event_ledger_write_enabled`, default on) is off, new turns carry no scope, so global extraction cannot tell which of them were said inside a project and reads them too. Manual extraction (`/admin/extract-now`), the manual daily digest (`/admin/daily-digest`, MCP `trigger_digest`), the fragment outline of calendar day pages and the "existing memories" shown to the extraction model are global-only as well.
- **Added: extraction inside projects.** Project conversations are now extracted too, from that project's rows only, saved into that project and visible only there. Each project has its own cadence. Moving a conversation in or out of a project does not move memories already stored, and what was said inside the project before the move never reaches global memory. The rollback switch `project_memory_extract_enabled` (default on, panel page "兼容与回退") restores the 1.x behaviour of not extracting project turns.
- **Backups keep the scope.** Each entry of `memories.json` in `/sync/export` now carries `project_id`, and restore puts it back. Older backups restore as before. Previously an export followed by a restore turned project memories into global ones.
- **Behaviour change for external MCP clients:** the public MCP `get_recent` and `search_memory` read global memories only (both requests carry the global scope).
- **API:** `GET /debug/memories` accepts optional `scope=global|all` and `project_id=<id>`, and every row carries `project_id`; without the new parameters the scope is unchanged (the list spans every scope, a search is global). A search (`q=`) with `project_id` searches that project only. A `scope` or `project_id` that is present but blank is answered with 400 instead of being read as absent. `/admin/extract-now` answers 400 `invalid_project_id` when `project_id` is not an existing project.
- **Fixed: a search narrowed by category or minimum importance could miss results.** `GET /debug/memories` with `q=` and `category_id` or `min_importance` used to filter the page after it was cut, so higher-ranked rows of other categories (or of lower importance) pushed the wanted rows out, and the rows that were dropped were still recorded as recalled. Both conditions are now part of the query, like the scope, for global and project searches alike.
- **Fixed: regenerating after a conversation was moved into a project recorded the new answer as global.** A regenerated turn used to inherit the scope it was first written with: a question asked globally, regenerated after its conversation entered a project, got an answer written with the project's material and still recorded as global, and the next global extraction turned it into a global memory. Moving between two projects had the same effect. The regenerated turn, question and new answer together, is now written into the project the conversation is in. When the conversation is not in a project the turn keeps its scope, so a turn asked inside a project never becomes global by being regenerated.
- **Fixed: a few malformed parameters were answered with 500.** `GET /debug/memories` with a `category_id` outside the integer range returns an empty page; a `project_id` containing NUL is answered with 400 `invalid_request` by `/debug/memories` and 400 `invalid_project_id` by `/admin/extract-now` and `/v1/chat/completions`.
- **Behaviour change:** `POST /admin/extract-now` answers 400 `invalid_request` when the body is not a JSON object (an array, a string, a number, `null`); it used to be read as "no project" and extracted global. An empty body and `{}` still extract global.
- See [upgrading](docs/UPGRADING.md) for what to know before and after, how to verify and how to roll back; [mechanism](docs/event-ledger-scope-and-reconciliation.md#project-memory-where-extraction-reads-and-writes-kiwi-proj-02); [limits](KNOWN_ISSUES.md#kiwi-proj-02).

## Unreleased — 2.0.0 integration / KIWI-BUILD-02

升级 mcp 1.29.1 → 1.30.0，清除五条公告（CVE-2026-59951 / CVE-2026-116685 / CVE-2026-116684 / CVE-2026-116686 / CVE-2026-115563）。连接外部 MCP 服务器（`mcp_servers`）时有两处行为变化：跳转只在登记地址的同一来源内跟随，跳到其他主机、其他端口或从 https 跳回 http 的 3xx 不再跟随；工具的 `outputSchema` 引用远程地址（`$ref` 指向网址）时，网关不再去取，调用结果需要按这段引用校验时该次调用失败。Kiwi 自身的 `/memory/mcp`、`/calendar/mcp` 行为不变。详见 docs/UPGRADING.md。

mcp is upgraded from 1.29.1 to 1.30.0, clearing five advisories. Two behaviour changes for outbound connections to external MCP servers (`mcp_servers`): redirects are followed only within the configured endpoint's origin, so a 3xx to another host, another port, or from https back to http is no longer followed; and a tool whose `outputSchema` references a remote document (`$ref` to a URL) is no longer fetched by the gateway, so a call fails whenever its result has to be validated through that reference. Kiwi's own MCP endpoints are unchanged. See the upgrade guide.

## Unreleased — 2.0.0 integration / KIWI-COMPAT-02-B

- 新增三种客户端会话头身份回退与按来源的 scope 查询短路；有效 `X-Kiwi-Task` 请求旁路人设、记忆、落账、网关工具与 Dream，保留协议控制。两个站点开关默认开启、可独立回退且不参加设置同步；配置方式与 MoA 等边界见 [客户端兼容性](docs/client-compatibility.md)。
- Added source-separated identity fallback for three client session headers and source-aware scope lookup. Valid `X-Kiwi-Task` requests bypass persona/memory, recording, gateway tools, and Dream while retaining protocol controls. Both site switches default on, can be disabled independently, and stay out of settings sync; see the compatibility guide for task-specific configuration and MoA limitations.

## Unreleased — 2.0.0 integration / KIWI-ENC-01

- 流式转发改用增量 UTF-8 解码，跨 256 字节读块边界的多字节字符不再丢失（OpenAI 普通转发与 Anthropic 适配器两处）；非法字节仍忽略。
- Streaming forwarding now uses incremental UTF-8 decoding in ordinary OpenAI forwarding and the Anthropic adapter, preserving multibyte characters split across 256-byte read boundaries; invalid bytes are still ignored.

## Unreleased — 2.0.0 integration / KIWI-COMPAT-02-A

- 五种私有事件帧统一追加空 `choices: []`，保留事件语义与顺序，使严格的 OpenAI chunk 解析器不再报错；私有帧居首时 AI SDK 系响应元数据为空的边界见 [客户端兼容性](docs/client-compatibility.md)。
- All five private event types now carry empty `choices: []`, preserving event semantics and order while avoiding strict OpenAI chunk validation errors; the AI SDK response-metadata limitation when a private event comes first is documented in [client compatibility](docs/client-compatibility.md).

## Unreleased — 2.0.0 integration / KIWI-OUT-01

- 显式输出上限与 stop 接入普通转发及工具循环的 OpenAI / Anthropic 出站；入口统一校验、移除 null，并存上限以 max_tokens 优先。OpenAI 保留来源键名；Anthropic 转为 max_tokens / stop_sequences，工具循环逐轮携带。详见 [客户端兼容性](docs/client-compatibility.md)。
- Explicit output limits and stop controls now reach ordinary forwarding and tool-loop requests in both formats, with entry validation, null removal, and max_tokens precedence. OpenAI preserves the source limit key; Anthropic uses max_tokens / stop_sequences. Limits apply per model request; upstream model support still applies.
- FUT-17：`skip_system_prompt` 只认布尔 `true`；字符串和数字不再跳过人设、落账、提取与思考控制。Only boolean `true` skips the persona, ledger recording, extraction, and reasoning controls.

## Unreleased — 2.0.0 integration / KIWI-THINK-02

- P1：零预算按关闭；异常控制无合法值可生效时保守落 off，空对象回面板；三个诊断事件只记字段名。有效合法控制仍按优先级生效，本次不新增拒绝形状。
- P1: zero budget resolves to off; invalid controls fall back to off only when no valid control applies. Empty objects use the panel; diagnostics record field names only. Existing priorities and rejection shapes are preserved.

- 客户端 reasoning_effort 新认 none（off）和 minimal（low）；支持 OpenRouter 风格 reasoning 对象与预算取档。面板、端点天花板与出站转换保持原样。
- Client reasoning_effort accepts none (off) and minimal (low); reasoning objects and budget floors are recognized at entry. Panel values, endpoint ceilings and outbound conversion remain unchanged.

## Unreleased — 2.0.0 integration / KIWI-LOCK-01

- Dream 不再改写用户手动锁定的记忆；promote 只允许全局非用户锁行。退休 UPDATE 重核永久状态与锁来源，按实际更新行统计，不回溯修改历史行。
- Dream promotion preserves user locks and only promotes eligible global rows. Retirement atomically rechecks lock state/source and reports actual updates. Historical rows are not migrated.

## Unreleased — 2.0.0 integration / W2-05b (#90)

- 聊天抽屉五个记忆工具接入私有 scope 执行器：全局只看全局，项目看全局＋本项目，保存落当前层，锁定/解锁及总数均遵循可见集合；用户锁原子写入 `lock_source='user'`，但 Dream promote 仍可能改写来源并使该锁在满足退休条件后失效，见 [KIWI-LOCK-01 继承债](KNOWN_ISSUES.md#kiwi-lock-01)。
- Chat-drawer memory tools now use the conversation scope directly, without debug HTTP loopback. Public MCP schemas/endpoints, debug handlers and quarantine remain unchanged. See [scope behavior](docs/event-ledger-scope-and-reconciliation.md#chat-drawer-memory-scope-w2-05b) and [upgrading](docs/UPGRADING.md). Pending acceptance and release.

## 1.7.0 — Unreleased (2026-09)

- 修补 FastAPI / Starlette 依赖，保留 MCP、httpx、uvicorn 基线。
- MCP 登记预告、无地址值的观察数据和只读状态口；不改变访问行为。
- 更新脚本增加配置预检、带状态续跑与有界 MCP initialize 健康探针。
- 修复升级时覆写操作员 `PORT` 的回归；统一 Python / jq / 无助手的端口取值与引号、BOM 处理，探针内部使用 `LISTEN_PORT`。
- Starlette 静态资源支持 Range（206 / 416 / `Accept-Ranges`）；属于 HTTP 行为变化，访问控制保持原样。The dependency upgrade enables static-file Range responses without introducing access controls.
- 部署配置透传与 [升级预告](docs/UPGRADING.md)。

限时风险例外：1.7.0 暂留 `mcp==1.12.4`，其三条公告 CVE-2025-66416 / CVE-2026-52869 / CVE-2026-59950 仍在。理由：升 mcp ≥ 1.23 会让 SDK 对本机 host 自动开启 Host / Origin 保护、远程 MCP 在准备版就被拒，违背“先提醒再改规则”。解除条件：KIWI-BUILD-01 合入 `release/kiwi-sync` 并随 2.0.0 发布。负责票：BUILD-01。本例外不豁免其他任何扫描结果。


## Unreleased — 2.0.0 integration / KIWI-BUILD-01

MCP 接入 Host / Origin / Content-Type 保护与不回显头值的稳定错误；IP 客户端仍需满足 Origin 规则。升级 mcp 1.29.1、httpx 0.27.2、uvicorn 0.31.1，Python 基础镜像改 ECR 源。详见 docs/UPGRADING.md。当前版本标识仍 1.7.0，最终版本与升级 gate 由 RELEASE-01 同批更新。

MCP transport access controls are enabled on the integration branch, with stable header-free errors and the updated dependency pins. See the upgrade guide before deploying 2.0.

## Unreleased — 2.0.0 integration / KIWI-SEC-01b (#84)

- 两条 MCP 精确路由前置，修复 calendar GET 被业务路由截走及 IP 尾斜杠重定向丢端口；连接 URL 保持不变。
- 行为变更：`/calendar/{date}` 非 GET 由 404 改 405；`/memory` 不再重定向；非端点路径不再经门卫或写观察记录。
- Exact MCP routes now precede business routes. Calendar GET reaches MCP, trailing-slash redirects retain the original port, and non-endpoint paths bypass observation and the guard. Date-path non-GET requests return 405 instead of 404. These changes are on the integration branch, not yet released.

## Unreleased — 2.0.0 integration / KIWI-THINK-01 (#86)

- 行为变更：网关缺省不再主动开启思考；面板思考强度开始生效；新增两条日志事件；面板下拉文案更新（档位不变）。优先级为显式 ＞ 面板 ＞ off。
- Omitted effort now uses the panel setting, including its factory default off. Kiwi no longer implicitly enables reasoning; upstream model defaults remain outside this guarantee. Explicit effort, endpoint downgrades and Anthropic budget limits are unchanged. See [reasoning effort](docs/reasoning-effort.md).

## Unreleased — KIWI-EMB-01

- Add model/route/text identity to memory, scene and file vectors; isolate incompatible vectors and validate batch indices.
- Add durable, lease-owned vector alignment with explicit cost confirmation, failure counts and interruption recovery; retire GET migration (410).
- Add a bounded, redacted embedding probe and a model-adjacent panel with automatic post-save testing, manual diagnostics and stale-response protection.
- Preserve the existing embedding statistics fields and keyword fallback. Upgrade requires explicit alignment of old unknown vectors; provider charges may apply.

### Unreleased — ERR-01

- Normalize enumerated HTTP/input and background failure results to stable error codes; preserve optional empty bodies and existing W2/calendar/probe contracts.
- Remove reasoning_effort input echoes, bound background logs and HTTP/1.1 DEBUG reason phrases; add AST, behavioral and mutation guards. See docs/UPGRADING.md for script compatibility changes.
