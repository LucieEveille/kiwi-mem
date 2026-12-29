# 1.7.0 准备版与 2.0 升级预告

本页为 2.0 预告；1.7.0 不改变任何访问行为：不启用 Host / Origin 保护，保留现有无认证与环境变量回落。静态资源随 Starlette 升级支持 Range 请求（206 / 416 / `Accept-Ranges`），属标准 HTTP 行为，非访问控制变更。框架安全修补仍可能改变恶意或畸形请求的错误处理；正常部署的访问规则保持不变。

Zeabur Auto Deploy 不经过 update.sh；长期未更新的用户可能从 1.6.2 直接跳过准备版。两类用户请在升级 2.0 前自行完成下列登记。观察数据只记录是否见过远程域名与最近时间，不存地址；未观察到访问不能证明无人使用。

## 会话头身份与后台任务 / Session headers and background tasks

2.0 新增站点开关 `session_header_identity_enabled` 与 `task_signal_enabled`，两者默认开启，均不进入客户端设置同步。前者按 body → 三种客户端会话头 → 原回退识别会话；后者只按有效 `X-Kiwi-Task` 信号旁路记忆、落账与网关工具，保留协议参数处理。遇到兼容问题，可在管理面板「兼容与回退」分别关闭，即时恢复对应的旧行为。

升级前检查任务路由：固定非空任务头只用于任务专用条目，共用条目会让正常聊天也不落账。RikkaHub 等辅助请求可能携带原会话头，稳定身份不能自动区分任务。Open WebUI 动态 TASK 模板也覆盖 MoA 合并答案；无法加头或分流的任务仍按普通聊天落账。逐家配置与限制见 [客户端兼容性](client-compatibility.md#后台任务信号--background-task-signal)。

2.0 enables the site-level `session_header_identity_enabled` and `task_signal_enabled` switches by default; neither participates in client settings sync. Disable either independently under Compatibility and fallback to restore that behavior's previous path. Review task routing before upgrading: fixed nonempty task headers require dedicated entries, shared session headers do not identify tasks, and Open WebUI's dynamic TASK also marks MoA merged answers. Unmarked tasks without an alternative route remain ordinary recorded chats. See the client compatibility guide for configuration boundaries.

## 提前登记 MCP 访问地址

2.0 计划只接受登记的 MCP 访问地址。本机与 IP 直连无需域名登记（IP 自动放行仍须通过 BUILD-01 对抗验证）；这里的零配置只适用于不发送 Origin 的工具客户端。浏览器类客户端仍须登记 Origin，Host 登记不代替 Origin 登记，也不代替认证。

Docker Compose 部署，在宿主机 .env 添加：

```dotenv
MCP_ALLOWED_HOSTS=kiwi.example.com
MCP_ALLOWED_ORIGINS=https://kiwi.example.com
```

再运行 `docker compose up -d --build`。单独 `restart` 不会刷新容器环境变量。多个条目用逗号分隔；Host 可带端口（例如 `kiwi.example.com:8080`）或 `:*`，IPv6 用方括号；不支持 `*` 或子域通配。Origin 要包含 http/https 协议及实际端口。

Zeabur 可在环境变量中登记 `MCP_ALLOWED_HOSTS=${ZEABUR_WEB_DOMAIN}`；浏览器来源按实际 Origin 登记。原生 Python 启动不自动加载 .env，请先 `export MCP_ALLOWED_HOSTS=kiwi.example.com` 等变量，再启动程序。临时域名变化后也需更新登记。

## 更新脚本如何处理

登记采用 DNS ASCII 主机名；国际化域名请使用浏览器实际请求中的 Punycode（`xn--`）形式。更新辅助逻辑支持宿主机 Python 3 或 jq；两者都没有时预检会标记未能验证，若脚本自身需要续跑则安全退出并恢复原代码，不能宣称升级已完成。

预检发生在工作树更新、备份与容器操作之前。只有“已观察到远程访问、待部署配置无合法 Host 登记、目标 commit 带访问规则破坏性标记”同时成立才拦截：`--auto` 返回 3；手动运行默认取消，也可明确继续。改好 .env 后重新运行即可。

脚本优先读 `docker compose config --format json` 的渲染值；不可用时把 .env 当数据解析，shell 环境变量优先。登记项存在不等于正确，填错域名仍可能通过预检。状态不可达、非 JSON、未观察到远程访问或升级门无法判定时仅告警继续，这不是防止访问中断的保证。

脚本更新后会携带原 commit、目标 commit、备份与阶段状态重新执行；成功或回滚后删除 `.update-state.json`。健康检查在首页之外发有时限的 MCP initialize POST，只证明本地进程与挂载可用，不证明远程地址可达。

从 1.6.2 升 1.7.0 时仍由旧脚本运行，旧脚本不具备续跑或 MCP 探针。本票不宣称能追溯修复旧脚本。

## 更新探针端口与配置边界

更新脚本保留操作员传入的 `PORT` 环境变量（包括未设置与显式空值的区别），内部探针使用 `LISTEN_PORT`。Python、jq、无助手三条路径都按 shell `PORT` → `.env` 最后一条 `PORT` → 8080 取值；显式空值及无效端口回退 8080。支持 UTF-8 BOM、CRLF、成对单/双引号，端口须为 1～65535 的十进制整数。续跑沿用已保存的探针端口，仍保留操作员环境。

这里限定的是更新辅助解析器支持的数据格式，不是完整的 Compose dotenv 语法：行尾注释、`export PORT=...` 前缀、变量插值不在支持范围。请将端口写为独立的 `PORT=9000` 行；不会执行 `.env` 中的 shell 表达式。Compose 本身可能接受更广的语法；非法端口也可能被 Compose 拒绝，不能把探针的 8080 回退当成部署配置已验证。

Starlette 升级还使 `/admin` 静态资源支持 HTTP Range：有效范围可返回 206，越界范围可返回 416，并增加 `Accept-Ranges`。这是标准 HTTP 静态文件行为变化，未新增访问控制。

The updater preserves the operator's `PORT` environment, including unset versus explicitly empty values, and uses `LISTEN_PORT` internally. Python, jq and helper-free paths use shell `PORT`, then the last dotenv definition, then 8080; empty or invalid values fall back to 8080. UTF-8 BOM, CRLF and paired quotes are supported. Resume retains the saved probe port and the original environment. Trailing comments, an `export` prefix and interpolation are outside the helper's supported dotenv subset; use a standalone `PORT=9000` line. This is not a claim of complete Compose grammar compatibility or successful deployment validation.

After the Starlette upgrade, `/admin` static resources support Range responses (206 for valid ranges, 416 for unsatisfiable ranges) and `Accept-Ranges`. This is a standard HTTP behavior change, not a new access restriction.

## 临时隧道使用说明

Cloudflare Quick Tunnel 官方不支持 SSE，聊天流式与 MCP 不保证可用。仅作为试用方式，正式部署使用自有域名或平台域名。参见 [Quick Tunnels 文档](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/do-more-with-tunnels/trycloudflare/)。

## 1.7.0 限时风险例外

1.7.0 暂留 `mcp==1.12.4`，其三条公告 CVE-2025-66416 / CVE-2026-52869 / CVE-2026-59950 仍在。理由：升 mcp ≥ 1.23 会让 SDK 对本机 host 自动开启 Host / Origin 保护、远程 MCP 在准备版就被拒，违背“先提醒再改规则”。解除条件：KIWI-BUILD-01 合入 `release/kiwi-sync` 并随 2.0.0 发布。负责票：BUILD-01。本例外不豁免其他任何扫描结果。

## English: 2.0 notice

1.7.0 previews MCP address registration without enabling access controls. Register your deployment hostname in `MCP_ALLOWED_HOSTS`; browser clients also need `MCP_ALLOWED_ORIGINS`. Compose users must recreate containers with `docker compose up -d --build`; native Python users must export the variables. Zeabur can reference `${ZEABUR_WEB_DOMAIN}`.

The updater blocks automatic upgrades only when remote access was observed, no valid hostname is configured, and the target enables the breaking-change gate. A registered hostname may still be wrong. Missing observations or failed checks are not evidence of readiness. Zeabur auto-deploy and users skipping 1.7.0 bypass this preflight. Quick Tunnel does not support SSE. The temporary MCP security exception above remains until BUILD-01 ships with 2.0.0; no other audit findings are exempt.

## 2.0 MCP 访问控制（集成分支已启用，待发布）

MCP 只接受登记过的访问地址；未配置时先接受本机地址（含 IP 直连）。IP 零配置只适用于不带 Origin 的非浏览器客户端，以及托管在内置本机源（localhost / 127.0.0.1 / [::1]，任意端口）的浏览器页面；其他浏览器来源仍须登记 Origin。本机制不是登录认证，公版管理面和数据接口仍须用部署边界保护。

Compose 三步：
1. 在宿主机 `.env` 写 `MCP_ALLOWED_HOSTS=kiwi.example.com`（含实际端口时一起写，或 `kiwi.example.com:*`）。
2. 浏览器客户端另写 `MCP_ALLOWED_ORIGINS=https://client.example.com`，填客户端真实来源，不自动等同于服务域名。
3. 执行 `docker compose up -d --build` 重建容器，再以有界 initialize POST 验证。仅 restart 不更新容器环境。

原生 Python：先 export 两变量再启动；Zeabur 环境变量页可填 `MCP_ALLOWED_HOSTS=${ZEABUR_WEB_DOMAIN}`，实际展开效果须部署验收。多域名用逗号，临时域名变化后更新；永久 cloudflared 隧道的 `httpHostHeader` 可改变应用收到的 Host，按实收值登记。大小写及端口须与 Host 原值一致，不接受整个共享托管后缀。Quick Tunnel 不支持 SSE，仍只作为试用路径。

| HTTP | error / error_code | 处理 |
| --- | --- | --- |
| 421 | mcp_host_not_allowed | 检查 MCP_ALLOWED_HOSTS、端口、重复或畸形 Host |
| 403 | mcp_origin_not_allowed | 登记客户端实际 Origin |
| 400 | invalid_content_type | POST 使用 application/json，无前导空白 |

421/403 另有固定 hint 指向本指南；回包不含请求头值。大写 APPLICATION/JSON 虽通过安全层，仍被 SDK 协议层以 415 拒绝；不要改写它规避协议校验。请求体上限由 SDK 控制为 4 MiB。

### 状态口与观察表

`GET /admin/mcp-access-status` 固定九键：protection（本分支 enabled）、version（当前服务版本）、hosts_registered / origins_registered（合法登记项数）、hosts_invalid / origins_invalid（非法项数）、ip_literal_allowed、foreign_host_seen、foreign_host_last_seen_at。只回数量、布尔与时间，不回地址。`mcp_access_observation` 是独立单行表，存“是否见过非本机非 IP Host”与最近记录时间，观察写入有 60 秒节流；被拒请求也会观察，存储故障不改变访问裁决。

`MCP_AUTH_TOKEN` 已于 SEC-01a (#80) 删除，原变量从未参与校验，部署配置残留可删。`upgrade_gates.json` 仍为 false，由 RELEASE-01 在正式 2.0 升级时置 true；`/calendar/mcp` 自 SEC-01b (#84) 起 GET / POST / DELETE 均到达 MCP，与 `/memory/mcp` 同形；`/memory` 不再重定向。

### 2.0 思考强度

2.0 起网关缺省不再主动开启思考：客户端未提供非 null 的 `reasoning_effort` 或 `reasoning` 时按面板「思考强度」（默认 off）；依赖缺省开思考的客户端请显式传值或在面板选档。模型自身默认推理的行为不受影响。Anthropic 直连不再在你没开思考时把 temperature 改成 1。

`reasoning_effort` 接受 `none`（off）与 `minimal`（有损映射到 low）。`reasoning` 对象按 `enabled:false` → off、`effort` → 同档（含别名）、仅有 `max_tokens` → 预算下界取档解析；1–4999 按 low，最低映射预算为 5000，不保证满足较小预算。合法字符串入口优先于对象；null 视同缺席。`off` 表示网关不发思考字段，不保证模型不推理。`max_tokens:0` 按关闭；空对象、全 null 或只有未知字段按面板。对象内无法识别的 `enabled` / `max_tokens` 值被忽略，仍按优先级采用其它合法控制；没有合法控制可生效时本轮按关闭处理、不回退面板。合法 enabled:false 短路先于 effort 校验，本次不新增 400。`reasoning.exclude` 与顶层 `include_reasoning` 不纳入统一解析，各路径行为保持；详见 [reasoning contract](reasoning-effort.md)。

### English: 2.0 MCP access controls

This integration branch enables MCP transport access controls for 2.0. Configure exact Host values (case and port included, or host:*) in MCP_ALLOWED_HOSTS. Literal IP access without registration applies to non-browser clients without an Origin header, and to browser pages hosted on the built-in local origins (localhost / 127.0.0.1 / [::1], on any port); other browser origins must still be registered in MCP_ALLOWED_ORIGINS. These checks are not authentication for the public admin or data APIs.

Compose: add the Host entry to the host .env, add MCP_ALLOWED_ORIGINS for browser clients, then run `docker compose up -d --build`. Native Python users export the variables before starting. Zeabur may reference `${ZEABUR_WEB_DOMAIN}`; verify expansion after deployment. Update temporary domain entries when they change. A tunnel's httpHostHeader can rewrite the effective Host. Shared hosting suffixes are not trusted globally; Quick Tunnel does not support SSE.

Stable errors are 421 mcp_host_not_allowed, 403 mcp_origin_not_allowed and 400 invalid_content_type; no header values are returned. Uppercase APPLICATION/JSON passes security validation but receives SDK protocol HTTP 415. Requests are limited to 4 MiB by the SDK. The nine-key status endpoint reports counts, flags and a throttled observation timestamp only. MCP_AUTH_TOKEN was unused and removed in SEC-01a. The upgrade gate remains false until RELEASE-01; since SEC-01b (#84), GET / POST / DELETE on `/calendar/mcp` reach MCP just like `/memory/mcp`; `/memory` no longer redirects.

### English: 2.0 reasoning effort

Kiwi no longer enables thinking by default in 2.0. When neither a non-null `reasoning_effort` nor a non-null `reasoning` object is supplied, the gateway uses the panel setting (off by default). Clients relying on the previous implicit enablement should send an explicit effort or select a panel value. Upstream models may still reason by default. Direct Anthropic requests no longer have temperature changed to 1 due to implicit gateway enablement.

`reasoning_effort` also accepts `none` (off) and `minimal` (lossily mapped to low). A `reasoning` object supports `enabled:false`, `effort` including aliases, or a nonnegative integer `max_tokens` (zero means off; positive values use budget floors). Values below 5000 still map to low (budget 5000), so this is not an exact budget cap. A valid explicit string wins; null is absent. Off omits gateway reasoning controls and cannot guarantee that the model stops reasoning. Empty/all-null/unknown-only objects use the panel. Invalid enabled/max_tokens values are ignored while other valid controls retain their priority; with no valid control to apply, invalid controls resolve to off without panel fallback. Valid enabled:false short-circuits effort validation; this change adds no rejection shapes. `reasoning.exclude` and top-level `include_reasoning` keep their existing path-specific behavior. See [the reasoning contract](reasoning-effort.md).

### 2.0 嵌入换尺子 / Embedding identity upgrade

旧向量没有可信模型身份，升级后标记 `unknown`，不参与新身份的语义比较。请在供应商页默认嵌入模型旁「向量对齐」重新检查并确认重建；**重建会产生嵌入模型费用**。新记忆与缺向量自动回填也可能产生少量费用，旧 profile 不自动重建。任务展示成功、失败、跳过数；中断后等两分钟租约过期可继续。`GET /admin/migrate-embeddings` 已停用，返回 410。

Anthropic 格式不用于嵌入。中转站使用 `openai` 格式仍可能选到不支持嵌入的 Claude 等渠道，`api_format` 无法证明模型能力，「测试嵌入」的真实请求才是可靠判法。保存默认嵌入模型会自动发送一次短探针，另有手动测试按钮；测试可能计费。保存成功而测试失败时，设置已经保存，请依据受控诊断检查端点、Key、模型与供应商状态。

Existing vectors become `unknown` and are excluded from new-profile semantic comparisons. Explicitly rebuild beside the default embedding model; **rebuilding incurs embedding-provider charges**. Routine generation/backfill can also cost money. Old profiles are never rebuilt automatically. Interrupted jobs resume after lease expiry (two minutes). The previous GET migration endpoint returns 410. Native Anthropic format is unsuitable for this request; an OpenAI-format relay can still select an unsupported model, so use the actual probe. Default-model saves trigger a short, potentially billable test. A failed test does not undo a successful settings save. See [mechanism and limits](embedding-versioning.md).

### 2.0 聊天抽屉项目范围 / Chat-drawer scope (W2-05b)

自建前端的项目聊天：抽屉保存落本项目，全局最近记忆只列全局，锁定/解锁与数量遵循可见集合（全局；或全局＋本项目），用户锁不被自动退休；第三方客户端无项目概念时公共 MCP 接口保持原行为。Project-aware chat drawers now save into the project, restrict global recent results to global memories, and scope locks and counts to the visible collection; public MCP clients without project context retain their existing behavior. 集成分支待验收、未发布。

### 2.0 错误出口稳定形 / Stable error boundaries (ERR-01)

错误是客户端可依赖的协议。枚举的50个普通HTTP异常出口、客户端解码错误和三处输入错误统一返回 `{"error":"<code>","error_code":"<code>"}`；日志仅记受控事件与白名单码。脚本应按HTTP状态和 `error_code` 判断，停止解析异常原文。24个原HTTP 200错误端点现在按来源返回400（输入）、404（不存在）、500（内部）、502（上游）；原500出口的超时/上游错误现在为502：

- `GET /debug/memories`
- `DELETE /debug/memories/{memory_id}`
- `POST /debug/memories/batch-delete`
- `POST /debug/memories/batch-update`
- `DELETE /debug/memories`
- `GET /debug/memory-heat`
- `POST /debug/memories/{memory_id}/toggle-permanent`
- `GET /calendar/{date}`
- `GET /calendar`
- `PUT /admin/calendar/{date}`
- `DELETE /admin/calendar/{date}`
- `POST /comments`
- `GET /comments`
- `DELETE /comments/{comment_id}`
- `GET /dream/scenes`
- `DELETE /admin/dream/{dream_id}`
- `GET /admin/default-prompts`
- `POST /admin/restore-prompt/{key}`
- `GET /admin/categories`
- `POST /admin/categories`
- `PUT /admin/categories/{category_id}`
- `DELETE /admin/categories/{category_id}`
- `GET /admin/system-prompt`
- `PUT /admin/system-prompt`

客户端坏JSON或非UTF-8体/备份JSON成员现在返回400 `invalid_request`，替代原500/502/固定中文。`/debug/memories` DELETE、`/admin/extract-now`、`/dream/start`、`/dream/start-detached` 的空体及纯空白体仍按空对象；非空坏体返回400。reset需要body，解码错误400；确认码错误固定中文、其它失败“重置失败”保持。可选体的非对象JSON：clear保留原确认错误，其余按空对象；其它入口的非对象处理不在本票统一。

供应商空名称、空搜索query、非ZIP文件改400 `invalid_request`。后台任务枚举失败字典增加 `error_code`，其余字段及日页面三元组保留；使用 public_model_result 的管理接口按码返回状态，不再恒502。未知stable_error码规范为500 `internal_error`。

保留合同：X1 reasoning_effort错误仍为OpenAI兼容嵌套对象，param/合法档位保留，但字符串输入值不回显；W2导入/删除/重置失败及invalid_project_id、sources_changed五处保持；记忆未启用仍200单键；周/月/周期总结的 `model returned invalid format` 字典不变；embedding-probe诊断仍200。面板已兼容，无需改版。

**English.** The 50 enumerated ordinary HTTP exception exits, client decoding failures and three input errors now use the two-field `error`/`error_code` envelope. Update scripts to read the status and code, rather than raw exception text. The 24 routes above formerly returned error bodies with HTTP 200; status now follows input (400), missing resource (404), internal failure (500), or upstream failure (502). Previously-500 paths return 502 for upstream failures/timeouts. Unknown stable_error codes normalize to HTTP 500/internal_error.

Malformed JSON and non-UTF-8 request/backup-member bytes return 400/invalid_request. The four optional-body routes listed above preserve empty/whitespace bodies as `{}`; malformed nonempty bodies fail. Reset requires a body, while its fixed confirmation and generic failure responses remain intact. Non-object JSON is otherwise not standardized here. Empty provider names/search queries and non-ZIP uploads use the same 400 envelope. Enumerated background failure dictionaries gain error_code, preserving other fields and the day-page tuple; admin model-result endpoints map status by code.

Exceptions remain explicit: the reasoning_effort nested error shape and allowed choices (without echoing input), five W2 fixed responses, HTTP-200 memory-disabled response, three calendar `model returned invalid format` dictionaries, and HTTP-200 embedding diagnostics. No new authentication, error codes, or panel changes are introduced.

### 2.0 用户锁 / User locks

Dream 不再改写用户手动锁定的记忆；promote 只允许全局非用户锁行。退休 UPDATE 重核永久状态与锁来源，按实际更新行统计，不回溯修改历史行。

Dream promotion preserves user locks and only promotes eligible global rows. Retirement atomically rechecks lock state/source and reports actual updates. Historical rows are not migrated.

### 2.0 外部 MCP 服务器：跳转与远程 schema / External MCP servers: redirects and remote schemas (BUILD-02)

2.0 将 mcp SDK 升到 1.30.0。Kiwi 连接你在 `mcp_servers` 里登记的外部 MCP 服务器时，有两处行为和 SDK 1.29.x 及更早不同。SDK 没有恢复旧行为的开关。Kiwi 自身的 `/memory/mcp`、`/calendar/mcp` 不受影响。

**一、跳转（3xx）只在登记地址的同一来源内跟随。**

- 会跟随：目标与登记地址的协议、主机、端口都相同；或同一主机、两端都是默认端口的 http → https。并且请求方式必须保持不变：流式 HTTP（默认传输）发的是 POST，所以只跟 307 / 308，收到 301 / 302 / 303 一律不跟（旧版会把它改成 GET 跟过去，同样拿不到工具）。SSE 分两步：建流请求是 GET，各种 3xx 都可以；之后每条消息是单独的 POST，同样只跟 307 / 308。
- 不再跟随：跳到其他主机、其他端口，或从 https 跳回 http。最后一种最常见：TLS 在反向代理上终止的服务器，补或去尾斜杠的 307 常把 `Location` 写成 http。哪个写法是正式地址因服务器而异：有的不带斜杠（Kiwi 自己的端点如此，见 KNOWN_ISSUES O-6），有的带斜杠才是。请登记那个直接应答、不再跳转的地址，协议保持 https。
- 用 SSE 的服务器若整站用 301 / 302 从 http 升到 https，请直接登记 https 地址。登记 http 地址时，建流请求会跟到 https，消息 POST 却仍发往 http 并收到 301 / 302，送不到服务器（1.30.0 不跟随；SDK 1.29.x 及更早把它改成 GET 跟过去，同样不算数），表现为一直等待。新旧 SDK 都是这样，不是这次升级带来的；用 307 / 308 升级的站点不受影响。
- 表现：取工具列表时，这台服务器的工具为空，日志出现 `❌ MCP 连接失败 [登记地址]`；调用工具时，模型收到 `工具调用失败 […]` 或 `服务器连接失败`。SSE 服务器如果只有收消息的地址（POST）被跳走，流还连着，Kiwi 会一直等回复，这次对话请求随之等待。Kiwi 没有给这一步设总超时：不发心跳的服务器，等到 SDK 的 SSE 读超时（300 秒）放弃；按期发心跳的服务器（例如 SDK 自带的 SSE 服务端，每 15 秒一次），读超时不会触发，实测等到 400 秒仍未放弃。
- 排查：先看 Kiwi 日志，`❌` 那一行的上一行是 HTTP 客户端的请求记录，形如 `HTTP Request: POST <地址> "HTTP/1.1 307 …"`，状态码是 3xx 就是跳转没被跟随。再用 `curl -si -X POST <登记地址>`（流式 HTTP）或 `curl -si -N --max-time 5 <登记地址>`（SSE）看 `Location` 指向哪里。SSE 还要查消息地址：流的第一条 `event: endpoint` 的 `data` 就是它，用 `curl -si -X POST` 请求一次，应答不应是 3xx。最后把登记地址改成不再跳转的那个。

**二、工具的 `outputSchema` 引用远程地址时，调用会失败。**

外部工具如果在 `outputSchema` 里用 `"$ref": "http(s)://…"` 引用网上的文档，SDK 1.29.x 及更早会由网关去取回它；1.30.0 不再去取（CVE-2026-116686 的修复）。这样的工具仍然出现在工具列表里；调用时，只要返回的结果需要按那段远程引用来校验，就返回 `工具调用失败 […]`。结果没有用到那段引用时（例如引用写在可选字段上而结果没带这个字段，或写在数组元素上而数组为空），调用照常成功，所以同一个工具可能时好时坏。引用 schema 自己 `$defs` 的写法不受影响。需要由工具的作者把远程引用改成内联或 `$defs`。

说明：1.7.0 的 `requirements.txt` 没有钉死 mcp 版本，自行构建的 1.7.0 实际装到哪一版 SDK 取决于构建时间，上面说的「旧行为」以 SDK 1.29.x 及更早为准。

2.0 pins mcp SDK 1.30.0. Two things change when Kiwi connects to an external MCP server listed in `mcp_servers`, compared with SDK 1.29.x and earlier. The SDK offers no switch to restore the previous behaviour. Kiwi's own `/memory/mcp` and `/calendar/mcp` endpoints are unaffected.

**1. Redirects (3xx) are followed only within the configured endpoint's origin.**

- Followed: the target has the same scheme, host and port as the configured URL, or it is the http to https upgrade on the same host with default ports on both sides. The request method must also survive the redirect. Streamable HTTP (the default transport) sends POST, so only 307 and 308 are followed; a 301, 302 or 303 never is (earlier SDKs followed it as a GET, which did not yield tools either). SSE has two steps: the stream request is a GET, so any 3xx status qualifies; every message after that is a separate POST, which again follows only 307 and 308.
- No longer followed: another host, another port, or https back to http. The last one is the common case: on a server whose TLS ends at a reverse proxy, the 307 that adds or removes a trailing slash often carries an http `Location`. Which spelling is canonical depends on the server: for some it is the one without the slash (Kiwi's own endpoints, see KNOWN_ISSUES O-6), for others the one with it. Register the URL that answers directly, without redirecting, and keep it https.
- If an SSE server upgrades the whole site from http to https with a 301 or 302, register the https URL. With the http URL registered, the stream request is followed to https, but the message POSTs still go to http, receive the 301 or 302 and never reach the server (1.30.0 does not follow it; SDK 1.29.x and earlier follow it as a GET, which does not count either), so the connection waits. Both old and new SDKs behave this way; this upgrade did not introduce it, and a site that upgrades with 307 or 308 is unaffected.
- Symptoms: when listing tools, that server contributes none and the log shows `❌ MCP 连接失败 [configured URL]`; when calling a tool, the model receives `工具调用失败 […]` or `服务器连接失败`. For an SSE server where only the message endpoint (POST) redirects away, the stream stays open, so Kiwi keeps waiting for a reply and the chat request waits with it. Kiwi sets no overall timeout on this step: with a server that sends no keep-alives it gives up at the SDK's SSE read timeout (300 seconds); with a server that sends periodic keep-alives (the SDK's own SSE server does, every 15 seconds) the read timeout never fires, and in our measurement it was still waiting at 400 seconds.
- Diagnosis: read the Kiwi log first. The line just above the `❌` line is the HTTP client's request record, such as `HTTP Request: POST <URL> "HTTP/1.1 307 …"`; a 3xx status there means a redirect was not followed. Then run `curl -si -X POST <configured URL>` (streamable HTTP) or `curl -si -N --max-time 5 <configured URL>` (SSE) to see where `Location` points. For SSE also check the message endpoint: it is the `data` of the stream's first `event: endpoint`; send it one `curl -si -X POST` and make sure the answer is not a 3xx. Finally register the URL that no longer redirects.

**2. A tool whose `outputSchema` references a remote document fails when called.**

If an external tool's `outputSchema` contains `"$ref": "http(s)://…"`, SDK 1.29.x and earlier had the gateway fetch that document. 1.30.0 does not fetch it (the fix for CVE-2026-116686). The tool is still listed; a call returns `工具调用失败 […]` whenever validating its result has to go through the remote reference. When the result does not reach it (the reference sits on an optional field the result omits, or on the items of an array that comes back empty), the call succeeds as before, so the same tool can work on some calls and fail on others. A `$ref` into the schema's own `$defs` is unaffected. The tool's author has to inline the schema or move it into `$defs`.

Note: 1.7.0's `requirements.txt` did not pin the mcp version, so a self-built 1.7.0 runs whichever SDK was current at build time. "Previous behaviour" above means SDK 1.29.x and earlier.

### 2.0 项目记忆：项目对话不进全局、项目内自动提取 / Project memory (KIWI-PROJ-02)

**这一节给谁看。** 用过「项目」功能的部署、用外部 MCP 客户端读记忆的部署、用 `/sync/export` 做备份的部署。没用过项目、也不用上面两样的部署，升级后行为不变，可以跳过。

**升级后变了什么（六件事）。**

1. 全局记忆只从全局对话里提取。项目里说的话不再被整理成全局记忆。这一条没有开关。
2. 项目里的对话开始自动提取记忆，存进本项目，只在本项目里可见。会多出模型调用：每个项目每攒够 `extract_interval` 轮提取一次，和全局各算各的。
3. 公共 MCP（`/memory/mcp`）的 `get_recent` 和 `search_memory` 只看全局记忆（两个工具的请求都带上全局范围），回复里的「共 N 条」数的也是全局记忆。以前 `get_recent` 会把所有项目的记忆一起列出来。
4. `/sync/export` 导出的 `memories.json` 每条多一个 `project_id` 键（全局为 `null`）。`/sync/import-backup` 按这个键放回原项目。
5. `GET /debug/memories` 多两个可选参数：`scope=global`（只看全局）、`project_id=<项目 ID>`（只看该项目）；每条返回多一个 `project_id` 字段。不带参数时和以前一样（列表是全部归属，搜索只搜全局）。带 `project_id` 搜索（`q=`）只在该项目内检索。参数给了但值为空（`scope=`、`project_id=`）返回 400，不当作没给。
6. `GET /debug/memories` 带搜索词（`q=`）又带 `category_id` 或 `min_importance` 时，这两个条件写进查询里。以前是先取出前几条再筛，排在前面的其它分类（或重要度不够的）记忆会把要找的挤掉，结果比实际少，甚至是空的。全局搜索和项目内搜索都是这样修的；同样的请求现在可能返回比以前多的结果。

**不需要做的事。** 不需要迁移数据库，不需要改配置，不需要重建向量。没有新的环境变量。

**升级前建议做的事。**

- 如果你打算升级后从备份恢复：请在升级**之后**重新导出一份备份。升级前导出的备份里没有 `project_id`，恢复时所有记忆（包括原本属于项目的）都会成为全局记忆，这和旧版本的行为相同，新版本无法从旧备份里猜出归属。
- 如果你关着「事件账本原子写入」（`memory_event_ledger_write_enabled=false`）：项目内自动提取不会生效，见下面「限制」。

**升级后怎么验证（可以原样交给你的 AI 执行；`$KIWI` 是你的访问地址，命令都是只读的，除了标明会写入的那一条）。**

```bash
# 1. 开关已登记，默认开（没设置过时应看到 "value":"true" 与 "source":"default"）
curl -s "$KIWI/admin/config" | grep -o '"project_memory_extract_enabled"[^}]*' | head -1

# 2. 列表接口认得新参数：只看全局的条数应不大于全部条数
curl -s "$KIWI/debug/memories?limit=1" | grep -o '"total_memories":[0-9]*'
curl -s "$KIWI/debug/memories?limit=1&scope=global" | grep -o '"total_memories":[0-9]*'

# 3. 每条记忆都带 project_id 字段（全局为 null）
curl -s "$KIWI/debug/memories?limit=3" | grep -o '"project_id":[^,}]*' | head -3

# 4. 参数冲突、参数给了空值都被拒绝：三条都应返回 400
curl -s -o /dev/null -w '%{http_code}\n' "$KIWI/debug/memories?scope=global&project_id=x"
curl -s -o /dev/null -w '%{http_code}\n' "$KIWI/debug/memories?project_id="
curl -s -o /dev/null -w '%{http_code}\n' "$KIWI/debug/memories?scope="

# 5. 不存在的项目不能手动整理：应返回 400 invalid_project_id（不会读也不会写任何东西）
curl -s -X POST "$KIWI/admin/extract-now" -H 'Content-Type: application/json' \
  -d '{"project_id":"no-such-project"}'
```

要看项目内提取是否真的在跑：在某个项目里聊满 `extract_interval` 轮（或说一句带「记住」的话），然后 `curl -s "$KIWI/debug/memories?project_id=<该项目 ID>&limit=5"`，应能看到新记忆，且 `scope=global` 的列表里没有它。日志里项目轮不再出现「项目对话，跳过记忆提取」。

**怎么回退。**

- 只想让项目对话回到「不提取」（例如省模型费用）：面板「兼容与回退」页关掉「项目内自动提取记忆」，或 `project_memory_extract_enabled=false`。即时生效，不用重启。已经存进项目的记忆保留，不会被删除。
- 「项目对话不进全局」没有开关，也不应该回退。
- 退回旧版本程序：数据库没有结构变化，可以直接换回旧镜像。要知道的是，旧版本里本节修掉的几条路径会原样回来：全局提取会再次读到项目对话；手动每日整理、公共 MCP 读记忆的工具和备份恢复会把新版本存进项目的记忆当成全局的来处理。

**不要做的事。**

- 不要为了「把项目记忆也放进全局」去手工改 `memories.project_id`。归属是事实记录，改了以后这条记忆会出现在所有对话里。
- 不要把升级前的旧备份恢复到一个已经在用项目的新实例上并期待项目记忆回到项目里。
- 外部脚本如果依赖公共 MCP 的 `get_recent` 或 `search_memory` 能看到项目记忆：改用 `GET /debug/memories?project_id=<ID>`。

**限制（如实写）。**

- 不回填。升级前在项目里聊过、当时没被提取的内容不会补提取；升级前已经混进全局的项目内容不会被自动找出来或搬走，需要的话在面板记忆页手动删除。
- 从 1.x 升上来的第一次全局提取，只会读升级后新产生的全局对话。升级前最后那几轮还没攒够一次提取的对话（少于 `extract_interval` 轮）不会再被提取。
- 关着「事件账本原子写入」时，新对话不记归属：项目对话照旧不提取；全局提取会连同这些没有归属的对话一起读（无从分辨），但已经记下属于项目的旧对话仍然不会被读进全局。
- 提取节拍是进程内计数，重启后各自从零开始（全局节拍一直如此）。
- 项目里的记忆目前只增不减：没有项目内的每日整理、清理和 Dream。重复和矛盾仍会在保存时处理，其余靠面板手动删除。
- 管理面板的记忆页还不能按项目筛选，也不显示一条记忆属于哪个项目；接口已支持（见第 5 条）。仪表盘的记忆总数是全部归属之和。
- 删除项目不会删除它的记忆；这些记忆不再被任何对话读到，但仍在库里并计入总数。
- `GET /debug/memories` 搜索时带 `offset` 翻页并要求记召回（`track_recall=true`）：被翻过去的前几条也会记一次召回。这是原有行为，本次没有改；不带 `offset` 时只给返回的那几条记。
- `GET /debug/memories` 搜索时返回的 `total_memories` 不是命中条数，是记忆总数（原有行为）：按 `scope`、`project_id`、`category_id` 数，这三个都没带时是全部归属之和；搜索词和 `min_importance` 不影响这个数。

**English.**

*Who needs this section:* deployments that use projects, read memories through an external MCP client, or back up with `/sync/export`. Others see no behaviour change.

*What changes.* (1) Global memory is extracted from global conversations only; nothing said inside a project becomes a global memory, and no switch disables this. (2) Project conversations are now extracted into their own project and are visible only there; this adds model calls, one extraction per project every `extract_interval` turns, counted separately from the global cadence. (3) The public MCP `get_recent` and `search_memory` (`/memory/mcp`) read global memories only (both requests carry the global scope), and the total they report counts global memories; `get_recent` used to list every project's memories too. (4) Each entry of `memories.json` in `/sync/export` carries a `project_id` key (`null` for global) and `/sync/import-backup` restores it. (5) `GET /debug/memories` accepts optional `scope=global` and `project_id=<id>`, and every row has a `project_id` field; without parameters it behaves as before. A search (`q=`) with `project_id` searches that project only, and a parameter that is present but blank is refused with 400. (6) A search (`q=`) narrowed by `category_id` or `min_importance` now applies both inside the query; it used to filter the page after it was cut, so higher-ranked rows of other categories or of lower importance could push the wanted rows out. This holds for global and project searches, and the same request may now return more rows than before.

*Nothing to migrate:* no schema change, no configuration change, no re-embedding, no new environment variable.

*Before upgrading:* if you plan to restore from a backup afterwards, export a fresh backup **after** the upgrade. A backup taken before it has no `project_id`, so every memory in it, including those that belonged to a project, is restored as global. That is what the previous version did as well; the scope cannot be recovered from an old backup. If `memory_event_ledger_write_enabled` is off, project extraction stays off (see limits).

*Verify:* run the five read-only commands above. Expected: the switch is registered; `scope=global` never reports more memories than the unfiltered list; rows carry `project_id`; conflicting or blank parameters and an unknown project are refused with 400. To see project extraction working, chat in a project for `extract_interval` turns, then list `GET /debug/memories?project_id=<id>`: the new memory is there and absent from `scope=global`.

*Roll back:* to stop extracting project conversations (for example to save model cost), turn off `project_memory_extract_enabled` in the panel; it takes effect immediately and keeps the memories already stored. The rule that project conversations stay out of global memory has no switch. Returning to the previous image needs no database step, but the paths fixed here come back with it: global extraction reads project turns again, and the manual digest, the public MCP `get_recent` and backup restore treat the project memories stored by the new version as global.

*Do not:* edit `memories.project_id` by hand to "share" a project memory (it would then appear in every conversation); restore a pre-upgrade backup into an instance that uses projects and expect project memories to return to their projects; rely on the public MCP `get_recent` or `search_memory` to show project memories (use `GET /debug/memories?project_id=<id>`).

*Limits.* No backfill: earlier project conversations are not extracted retroactively, and project content that had already reached global memory is not detected or moved (delete it in the panel if needed). The first global extraction after upgrading from 1.x reads only global turns written after the upgrade; the last few unextracted turns from before it (fewer than `extract_interval`) are never extracted. With the ledger gate off, new turns carry no scope: project turns are not extracted, and global extraction also reads those unattributed turns, but never a turn already recorded as belonging to a project. Cadence counters live in the process and restart from zero. Project memories only accumulate: there is no per-project digest, cleanup or Dream yet. The panel's memory page cannot filter by project or show a memory's project yet, and the dashboard total counts every scope. Deleting a project does not delete its memories; they are no longer read by any conversation but remain stored and counted.

### 2.0 备份导出再恢复：回来的和原来一样 / Backup round trip (KIWI-BACKUP-01)

**这一节给谁看。** 用管理面板「备份」页或 `/sync/export`、`/sync/import-backup` 做 ZIP 备份的部署；写了脚本去读恢复接口返回值的部署。只用数据库整库备份（`pg_dump`、`scripts/update.sh` 自动做的那一份）的部署，行为不变，可以跳过。

**升级后变了什么（七件事）。**

1. 恢复回来的记忆带着原来的状态：类型、创建时间、最后被想起的时间、有效期、永久标记和它的来源、情绪浓度、被想起的次数、梦境处理标记、项目归属。以前这些大部分变成默认值，日期变成恢复当天。
2. 同一份备份恢复两次，不会多出一份。记忆有了不变的身份号 `uid`，恢复靠它认出同一条。
3. 分过类的记忆、绑定了供应商模型的对话能回来了。以前它们在恢复到另一个库时整条丢失，接口不报错。
4. 一个写坏的条目只跳过它自己，并在回执里点名；包本身坏了整包拒绝、什么都不写。以前可能恢复到一半返回 500，已经写进去的留在库里。
5. **恢复不再生成向量。** 以前每恢复一条记忆调用一次嵌入模型（要花钱，也会让恢复很慢）。现在恢复不外呼，回执告诉你还有多少条等着向量，重建由你在「向量对齐」里发起。
6. 人设随包导出。目标库没有人设时带回来；已有一份不同的，默认保留，明确要求才换。
7. 恢复可以先预览：`?dry_run=true` 不写库，返回会新增、会覆盖、会跳过各多少条。

**数据库变化（自动，不需要手动操作）。** 启动时 `memories` 表加一列 `uid`（文本，带默认值），给已有的每一条记忆补上一个，并建唯一索引 `uq_memories_uid`。只加不改，不动任何已有的列。记忆很多的库第一次启动会多花一点时间补这一列。

**不需要做的事。** 不需要改配置，没有新的环境变量，不需要重建向量（除非你做了一次恢复，见下）。

**升级前后建议做的事。**

- 升级**之后**重新导出一份备份。升级前导出的旧包照旧能恢复，但它里面没有 `uid`、没有分类表、没有那一组状态键；旧包能带回的只有包里本来就有的东西（正文、标题、重要度、类型、创建时间、项目归属）。
- 旧包里没有身份号，恢复时用「同一个归属、同一个标题、同一段正文」认重复：这样的记忆库里已经有一条，就不再添。所以同一份旧包恢复两次也不会翻倍。
- 如果你有脚本读恢复接口的返回值：以前的键都在，含义只有一处变化，`memories` 现在是这次**实际写入**（新建或改回）的条数，重复和没变的不算在内。以前它是包里通过检查的条数。

**升级后怎么验证（可以原样交给你的 AI 执行；`$KIWI` 是你的访问地址。前四条是只读的，第五条会写库，标明了）。**

```bash
# 1. 导出一份新包，看包里有没有新文件：应能看到 manifest.json 和 memory_categories.json
curl -s -o kiwi-backup.zip "$KIWI/sync/export"
unzip -l kiwi-backup.zip

# 2. 清单里的条数应和你的库对得上（manifest_version 应为 1）
unzip -p kiwi-backup.zip manifest.json

# 3. 每条记忆都带 uid：两个数字应相等
unzip -p kiwi-backup.zip memories.json | grep -o '"uid": *"[^"]*"' | wc -l
unzip -p kiwi-backup.zip memories.json | grep -o '"content":' | wc -l

# 4. 把刚导出的包对着它自己的库预览（不写任何东西）：
#    应看到 "status":"preview"；counts.memories 里 created 为 0、unchanged 等于记忆总数；
#    rejected_details 为空列表
curl -s -X POST "$KIWI/sync/import-backup?dry_run=true" -F "file=@kiwi-backup.zip"

# 5.（会写库）真的恢复：去掉 dry_run。恢复到一个新库之后，再执行一次同样的命令，
#    第二次的 counts.memories 应全部是 unchanged，库里的记忆条数不变
curl -s -X POST "$KIWI/sync/import-backup" -F "file=@kiwi-backup.zip"
```

恢复之后看回执里的三样：

- `rejected_details`：被跳过的条目，每条有 `type`（哪一类）、`index`（在包里是第几条，从 0 数；对话和项目另有 `id`）、`code`（给程序判断）、`error`（给人读的一句话）。空列表就是全部带回来了。超过 100 条时只列前 100 条，`rejected_details_truncated` 为真，`counts` 里的数字仍是完整的。
- `embedding_rebuild_suggested`：为真时，`notes.memories_awaiting_embedding` 条记忆还没有向量。到面板「向量对齐」里重建；重建之前它们关键词搜得到，语义搜索搜不到。
- `counts.system_prompt`：`restored`（带回来了）、`unchanged`（本来就一样）、`kept_existing`（目标库已有一份不同的，保留了它）、`overwritten`（按你的要求换成了备份里的）、`absent`（包里没有人设）。看到 `kept_existing` 而你确实想要备份里那一份，再恢复一次并带上 `overwrite_system_prompt=true`。

**怎么回退。**

- 退回旧版本程序：可以直接换回旧镜像。`uid` 这一列带默认值，旧程序写新记忆时数据库会自动补上，旧程序不读它。不需要、也不建议手工删掉这一列。
- 旧版本程序读得了新包里原有的那六个文件，但它按旧规则恢复：本节修掉的问题（状态丢失、恢复两次翻倍、分过类的记忆丢失）会原样回来。不要用旧程序恢复新包然后期待新行为。
- 恢复没有「撤销」。恢复之前想留后路，先做一次数据库整库备份。

**不要做的事。**

- 不要手工改 `memories.uid`，也不要在包里手工改 `uid`。它是「这是同一条记忆」的唯一凭据，改了以后恢复会把它当成另一条。
- 不要把恢复当成同步工具：它只把包里点了名的带回来，包里没提到的不删。想让目标库和源库一模一样，用数据库整库备份。
- 不要对着正在使用的库恢复一份很久以前的包而不先预览：包里有的对话会整段换回备份时的样子，备份之后在那段对话里说的话会被删掉。先 `dry_run=true`，看 `counts.conversations.overwritten` 和 `messages_dropped`。
- 不要在恢复后等向量自己出现。它不会自己出现，要到「向量对齐」里发起。

**限制（如实写）。** 这个 ZIP 里仍然没有日历页、场景、提醒、评论、梦境日志、记忆之间的关联、压缩摘要、供应商与模型、项目文件的分块；它们只在数据库整库备份里。分类的创建时间不随包走。管理面板的备份页目前只显示旧的几个计数，预览、被跳过的条目和「还没有向量」的提示要从接口返回里读，面板跟进是后续的票。完整格式和规则见 [备份与恢复](backup-and-restore.md)，其余限制见 [KNOWN_ISSUES](../KNOWN_ISSUES.md#kiwi-backup-01)。

### English: backup round trip (KIWI-BACKUP-01)

**Who needs this.** Deployments that use the panel ZIP backup (`/sync/export`, `/sync/import-backup`) or scripts that read the restore response. Database dumps are unaffected.

**What changes.** A restored memory keeps its state (type, creation and last-access times, validity window, lock and lock source, emotional weight, recall counters, Dream marker, project). A second restore of the same package adds nothing: memories carry a stable `uid`. Categorised memories and conversations bound to a provider model are no longer lost. A malformed entry is skipped and named in the receipt; a broken package is refused before anything is written. **Restore no longer creates vectors**: the receipt reports how many memories await one, and you start the rebuild from embedding alignment. The persona travels in the package and is restored into a target that has none; an existing different persona is kept unless `overwrite_system_prompt=true` is passed. `?dry_run=true` previews a restore without writing.

**Schema.** At startup `memories` gains a text column `uid` with a default, existing rows are filled, and the unique index `uq_memories_uid` is created. Additive only; nothing to run by hand.

**Do.** Export a fresh backup after upgrading: older packages still restore, but carry only what they always carried, and are de-duplicated by project, title and content. If a script reads the response, note that `memories` is now the number of rows written.

**Verify.** Run the commands above. A fresh export contains `manifest.json` and `memory_categories.json`; every memory has a `uid`; previewing the export against its own database returns `"status":"preview"` with no created memories and an empty `rejected_details`; a second real restore reports every memory as `unchanged`.

**Roll back.** The previous image runs against the upgraded database as is; leave the `uid` column in place. The previous program restores a new package under its old rules, so the defects fixed here return. There is no undo for a restore: take a database dump first.

**Do not.** Edit `uid` by hand; treat restore as a sync (it never deletes what the package does not name); restore an old package over a database in use without a preview (conversations in the package are replaced wholesale); wait for vectors to appear on their own.

**Limits.** Calendar pages, scenes, reminders, comments, dream logs, memory links, compression summaries, providers and models, and project file chunks are still not in the ZIP. Category creation times are not carried. The panel's backup page still shows only the earlier counters.
