# Kiwi-Mem 安全模型与凭据边界

本章记录 KIWI-SEC-01a 的公版行为（2026-09-07 P3 补丁更新）。Kiwi-Mem 默认没有认证，环境变量回落和默认上游地址仍然保留。

## 部署边界

所有能访问服务的人都能访问管理、同步和模型接口。请只面向可信使用者，或用反向代理认证、Cloudflare Access、IP 白名单保护**整个服务**。只挡住管理页面的 HTML 不足以保护管理 API。

能修改供应商地址的人仍能让服务把已有钥匙用于他配置的地址。凭据脱敏和出站地址校验不能替代访问控制。数据库、环境变量和原始数据库备份中的钥匙仍是明文。限制 `.env` 和数据库备份的读取权限，不要把它们提交进仓库。

## 密钥响应与修改

供应商列表、新建、更新共用固定十字段响应：`id`、`name`、`api_base_url`、`api_format`、`enabled`、`created_at`、`updated_at`、`has_credential`、`api_key_last4`、`api_key_preview`。没有 `api_key`。凭据长度至少 12 字符时才显示末四位；较短凭据只显示已配置。`api_key_preview` 是弃用中的兼容别名，仅返回固定遮罩加尾号或配置状态。

`search_api_key` 是 schema 的 `secret` 类型。内部配置读取保留真实值；HTTP 配置读取的 `value` 为空，同时返回 `has_value`、`last4` 和实际生效的 `source`。搜索专用配置接口保留引擎、结果数及布尔兼容别名 `api_key_set`，移除旧的前缀预览 `api_key`。

两个配置 PUT 对 secret 的缺字段、空串、全空白均保持现值，不写库；null 和非字符串返回 400。非空字符串原样存储。通用配置 PUT 的空输入行为因此发生调整，非 secret 项保持原行为。搜索专用 PUT 的 max_results 要求 JSON 整数 1–20（数字字符串会被拒绝），engine 必须是支持的引擎标识或空字符串。

显式 `PUT /admin/config/search_api_key`、`{"clear":true}` 删除数据库覆盖行；若环境变量已有搜索钥匙，删除后它会重新生效。面板按钮明确标为“清除数据库密钥”，不是撤销环境变量中的凭据。不能同时提交 clear 和 value。

供应商新建拒绝非字符串 api_key（含 null，返回 400），字符串仍 strip；供应商更新仍将全空白视为不修改。面板只显示服务端的安全元数据，成功后清空密钥输入；晚到的保存响应不能清掉随后编辑的内容。

## ZIP 导出与旧备份恢复

`GET /sync/export` 在扁平 `config.json` 中保留 secret 键，但值为空。独立 `backup_meta.json` 的格式为 `{"format_version":2,"secrets_configured":["search_api_key"]}`，只记录已配置状态，不记录尾号。

恢复端是 `POST /sync/import-backup`。无 metadata 的旧包仍可导入，包括旧包显式保存的非空密钥。新包的空 secret 不覆盖已有 DB 值，也不新增空行遮住 env。非法或未知 metadata 版本在任何恢复写入前拒绝。旧导入器忽略新增文件，仍可读取新包中的其余数据。

回执 `secrets_requiring_input` 只列出备份标记已配置、但恢复后的目标仍无有效值的 secret 键。供应商表本来就不在此 ZIP 内。KIWI-BACKUP-01 起包里新增 `manifest.json`、`memory_categories.json`、`system_prompt.json`，`backup_meta.json` 的格式与上述规则不变；清单里的 `config_database_keys` 只列键名，不含任何值。人设正文随包导出，它和对话、记忆一样属于用户内容，不属于 schema 标记的 secret。完整格式与恢复规则见 [备份与恢复](backup-and-restore.md)。本机制只排除 schema 标记的秘密配置，不识别用户自行贴进对话、提示词或其它正文的密钥；原始 SQL 备份仍需要严格保护。

## 出站与失败响应

凭据只用于已配置、通过校验的 HTTP/HTTPS 地址。拒绝 userinfo、协议相对 URL、非法端口、查询串、片段及控制字符（含 DEL）；保留合法路径前缀和显式端口。拒绝带 query/fragment 的配置是兼容变化，应改为不带这些部分的 API base URL。

通用余额地址只对解析后的 path 操作：剥掉 /chat/completions 后缀，末段恰为 v1 才去掉；v1beta、v10 等段保留，scheme/host/port 始终从已验证 origin 构造。原生供应商以精确 hostname 判断。两个 OpenRouter 额度端点从已验证的供应商 origin 构造；代理地址不会因为路径中含 openrouter 而收到原生分流。带凭据的相关请求不跟随重定向。通用额度接口的 404 可表示“不支持额度查询”，其它失败给稳定错误。余额聚合接口逐供应商隔离失败：仍返回 HTTP 200，失败条目只保留供应商身份和 error_code，继续查询其余供应商；env 回落同样返回条目错误。读取供应商列表等端点级内部故障仍返回 500。

本票收口供应商、配置、搜索测试、嵌入、ZIP 导入导出，以及日历/整理/画像和 Dream 中关联的 HTTP 错误出口。HTTP 失败给稳定 `error` / `error_code`，不返回异常原文或上游错误正文。日志只记受控事件与错误分类。输入校验维持 400，资源不存在 404，内部失败 500，上游失败 502。

SSE 已建流后用错误帧结束，`[DONE]` 恰一次；错误不作为助手正文保存。两分支（OpenAI 直连与 Anthropic 适配）遇到上游 HTTP 200 返回三种非 SSE 原文（JSON 错误、HTML、缓冲式成功 JSON）时，以 parse_failed 错误帧结束且不透传原文。OpenAI 在事件循环与尾块检查首行；Anthropic 适配器累计上游字节，收尾时若有字节但未成功解析任何 data 行，抛出 UpstreamFailure("parse_failed")，由最外层 safe_sse 映射为错误帧与唯一的 [DONE]。不依据 Content-Type 判定，保留正常流中的 data/event/id/retry 和注释行；空体保持既有结束行为，相关观察见 KNOWN_ISSUES。带 error:null 的正常帧继续通过，非空 error 或 type:error 才表示失败。SSE 上游 HTTP 错误体不读取、不缓冲。内部 embedding 失败依旧返回 None，批量返回等长 None 列表；聊天搜索仍可降级为空结果，搜索测试通过严格模式区分真正失败。Dream 新失败记录使用稳定码，历史 error 状态记录在公开读取时隐藏旧异常叙事，数据库原记录不被改写。

## 本票之后

尚未完成全仓错误清扫：`main.py` 附录分类中的其余 49 处异常出口、`daily_digest.py` 的 6 处内部错误字典及其它未列入的 MCP/工具错误通道属于后续 KIWI-ERR-01。调用闭包中已在本票 HTTP 边界拦住的错误，不等于其所有内部调用者都已修复。

MCP 的 Host/Origin 配置与精确挂载由后续 BUILD-01/SEC-01b 交付，本票不宣称它们已经启用。向量身份、重新对齐和面板重建按钮属于 EMB-01。无认证、env 回落和默认地址属于公版设计选择，始终需要上述部署边界。

## EMB-01 探针诊断例外 / Probe diagnostic exception

只有 `/admin/embedding-probe` 返回受控上游摘要。它返回固定体检字段，HTTP 200 不代表测试通过，须读 `ok`。`provider_name/model_id/endpoint_host/upstream_message/upstream_request_id` 全部经过凭据与危险模式检查；完整原文先脱敏，再压空白和截断至 2000 字。无短钥匙豁免，命中字段为 null 并设置 hidden。HTTP 错误、日志和其它端点继续使用 SEC-01a 稳定错误合同，不透传上游整包。原文及 URL 编码之外的编码（如 base64）不在脱敏识别保证内。诊断不持久化，不扩展认证能力，仍需既有网络边界。

Only the embedding probe returns bounded redacted upstream diagnostics. Check `ok`, not HTTP 200. All five controlled string fields pass full-length credential/pattern checks before truncation; short keys are included. Exact and URL-encoded forms are covered, arbitrary encodings are not. Other endpoints retain stable error contracts. This exception adds neither persistence nor authentication. See [embedding identity](embedding-versioning.md).

### ERR-01：错误出口与日志边界

普通HTTP、SSE和内部结果是三类合同。ERR-01收齐枚举的50个普通HTTP异常出口及输入解码错误；SSE继续沿既有stable payload合同。内部失败结果在枚举路径加入error_code，成功结果保持；三个周/月/周期无效模型格式结果保持旧字典。

HTTP按来源返回400/404/500/502，两键值为同一白名单码；safe_log只记录代码内定义的event和规范码。后台结果日志经public_model_summary同时检查键和值：status枚举、YYYY-MM-DD字符串、排除bool的整数计数、规范error_code，其余丢弃。禁止按白名单键放任原文值进入日志。

AST守卫检测@app路由except内的str(exception)与直接插值f-string；仅豁免chat_completions/ValueError/当前return包含字面量param=reasoning_effort三元组。动态X1测试继续约束嵌套形状、档位提示和零客户端值回显。检测器本身有六个合成样本，K-11仅变异检测器即可击杀。

空体与坏体分开：四个可选体入口保留空/空白body，其余无法解码输入返回400；reset保留原确认错误及通用失败出口。W2五处、记忆未启用200、探针200等保留合同见UPGRADING。

httpx INFO摘要过滤保持；httpcore.http11的receive_response_headers.complete DEBUG记录仅替换HTTP/1.x响应元组中的原因短语，保留协议、状态和headers。过滤器分别挂httpx/httpcore/httpcore.http11/httpcore.http2；HTTP/2记录不改写。证据限已验httpcore 1.0.9形状和本机HTTP/1.1 TCP，不能外推全部1.x版本、所有日志字段或HTTP/2真实链路。Headers并未因本票获得脱敏承诺。

SEC-01a守卫在每次asyncSetUp开始即捕获root INFO日志，safe()连同响应文本检查，tearDown finally恢复。此扩展与ERR-01动态四面哨兵共同验证，不替代认证或生产验真。
