# 备份与恢复（面板 ZIP）/ Backup and restore (the panel ZIP)

KIWI-BACKUP-01 · 2.0 integration mechanism v1（2026-12-29）

这一页写的是管理面板「备份与恢复」页导出的那个 ZIP：`GET /sync/export` 与 `POST /sync/import-backup`。它和 `scripts/update.sh` 做的数据库整库备份（`pg_dump`）是两样东西，文末有对照。

## 理念

1. **导出再恢复，回来的和原来一样。** 包里有的每一条记忆，它的状态原样回来：类型、日期、永久标记、情绪浓度、被想起的次数、有效期、软化程度、分类、所属项目。被隐藏的记忆（梦境删掉的、每日整理消化掉的、过了有效期的）恢复后仍然是隐藏的，不会重新出现在对话里。
2. **不靠「号码」认亲。** 数据库的自增编号只在产生它的那个库里有意义，换一个库，同一个号码可能是另一样东西。所以记忆靠 `uid`（每条记忆一个不变的身份号），分类靠名字，对话绑定的模型靠「供应商名 + 模型 ID」。
3. **先整包检查，再动手。** 包本身坏了（某个文件不是合法 JSON、形状不对、和清单对不上）就整包拒绝，这时一个字都还没写。包是好的但个别条目坏了，就跳过那一条并在回执里点名。没有任何一条会被悄悄丢掉，也没有哪一条能让恢复停在半路。
4. **恢复两次不会多出一份；失败了再来一次永远是安全的。** 同一个包再恢复一次，已经回来的不变，没回来的补上。
5. **以备份为准，但只动包里点了名的。** 包里有、库里也有的那一条，改回备份里的样子。包里没提到的（备份之后新写的记忆）一律不碰。恢复是「把包里的带回来」，不是「把库变成包」。
6. **恢复不外呼、不花钱。** 恢复不再调用嵌入模型。回执会说还有多少条记忆等着向量；用户看过费用后在「向量对齐」里自己重建（见 [向量身份与对齐](embedding-versioning.md)）。
7. **不替用户做主。** 目标库里已经有一份不同的人设时，默认保留它，用户明确要求才换。恢复前可以先预览，看清会新增、会覆盖、会跳过各多少条。

## 包里有什么

格式是「只加不改」的。原有的六个文件一个不动，新内容放在新文件和新键里；所以旧包照旧能恢复，旧版本的程序也仍然读得了新包里那六个文件。

| 文件 | 内容 | 本票变化 |
|---|---|---|
| `manifest.json` | 清单：`manifest_version`（现为 1）、`exported_at`、`app_version`、`contents`（每个数据文件有多少条）、`config_database_keys`（导出时确实存在数据库里的配置项） | 新增 |
| `conversations.json` | 对话与消息 | 每段对话多一个 `provider_model`：`{"provider_name","model_id"}` 或 `null` |
| `projects.json` | 项目 | 不变 |
| `memories.json` | 记忆 | 每条多 `uid` 和一组状态键（见下） |
| `memory_categories.json` | 记忆分类：`id`、`name`、`color`、`icon`、`sort_order` | 新增 |
| `system_prompt.json` | 面板里保存过的人设：`{"content": "..."}`。数据库里没有保存过人设时没有这个文件 | 新增 |
| `backup_meta.json` | 密钥元数据，格式不变：`{"format_version":2,"secrets_configured":[...]}` | 不变 |
| `config.json` | 全部配置项此刻生效的值，密钥为空 | 不变 |
| `settings.json` | 同步设置 | 不变 |

`memories.json` 每条的键：`id`、`uid`、`content`、`importance`、`title`、`memory_type`、`source`、`source_session`、`category_id`、`created_at`、`last_accessed`、`valid_from`、`valid_until`、`softened_at`、`dream_processed_at`、`is_permanent`、`lock_source`、`emotional_weight`、`access_count`、`access_query_hashes`、`resolution`、`project_id`。

**这个包里没有的东西（如实写）：** 日历页、场景、提醒、评论、梦境日志、记忆之间的关联、压缩摘要、供应商与模型表（含它们的密钥）、项目文件的分块与向量、记忆的向量本身。要把这些也带走，用数据库整库备份（`pg_dump`，`scripts/update.sh` 每次更新前自动做的就是这一份）。把这些纳入 ZIP 是后续的票。

没有 `manifest.json` 的包就是旧包。

## 恢复时发生什么

`POST /sync/import-backup`，表单字段 `file` 是 ZIP。两个可选的查询参数：

- `dry_run=true`：只预览。走的是同一段代码，写库的地方不写，回执里的数字就是真恢复会得到的数字，`status` 为 `"preview"`。
- `overwrite_system_prompt=true`：目标库里已有一份不同的人设时，用备份里的换掉它。

不带参数的调用和以前一样直接恢复。

**顺序：**

1. **整包检查。** 以下任何一种情况返回 400 `invalid_request`，什么都不写：不是 ZIP；已知文件里有一个不是合法 UTF-8 JSON；`backup_meta.json` 不合规；该是列表的文件不是列表、该是对象的不是对象；`system_prompt.json` 不是 `{"content": 文字}`；清单不是对象、版本不是整数 1、条数和文件对不上、清单里列了不认识或包里没有的文件、包里有数据文件但清单没列、`config_database_keys` 不是字符串列表。日志只记 `event=backup_rejected reason=<原因代号>`。清单版本比 1 新的包会被拒绝：新包里可能有这个版本不认识的数据，装作认识会把它们丢掉。
2. **项目。** 每个项目一次写入。缺 ID、不是对象、同一个 ID 出现多次（全部跳过）的条目不写。
3. **对话。** 每段对话一个事务（撤销删除标记、写元数据、替换消息同生共死，这一段是 W2-04 的既有规矩，本票没有动）。条目检查与 `/sync/import` 相同。绑定的模型按名字在目标库里重新认：恰好有一个同名供应商的同名模型才绑，没有或不止一个都不绑；旧包只有编号，编号在目标库里存在并且那个模型的 ID 和对话的 `model` 一致才沿用。解绑不是失败，对话照样回来，按 `model` 文字走默认路由。
4. **分类和记忆。** 同一个事务，每条一个保存点。分类按名字：同名就是同一个分类，颜色、图标、排序以备份为准。记忆：
   - 有 `uid`，库里有同一个 `uid`：把这条记录里出现了的列改回备份里的样子；完全一样就不动。正文或标题变了才清掉这条的向量。
   - 有 `uid`，库里没有：新建，带着这个 `uid`。
   - 没有 `uid`（旧包）：库里已经有「同一个归属、同一个标题、同一段正文」的记忆就算重复、不再添；否则新建，并沿用包里的类型和创建时间。
   - 分类：包里有分类表时，先把包里的编号换成目标库里同名分类的 id；旧包没有分类表，编号在目标库里存在才沿用。认不出来的不丢记忆，只是不分类，并在回执里计数。
   - 项目归属的规矩不变（KIWI-PROJ-02）：缺键、`null`、空串是全局；1 到 128 个字符且不全是空白的字符串原样保存，不查项目在不在；其余的跳过，绝不改放进全局。
5. **配置。** 带清单的包只写 `config_database_keys` 里的项（包括被清空的项）。`config.json` 里装的是所有配置项此刻生效的值，含默认值和环境变量给的值；把它们全写进目标库，源库的默认值就会被钉死，以后升级改了默认值也不再生效。旧包沿用「非空就写」。空的密钥从不覆盖已有密钥。已经相同的不重写。
6. **人设。** 目标库没有人设或是空的：带回来（`restored`）。已有且相同：`unchanged`。已有且不同：保留（`kept_existing`），除非带了 `overwrite_system_prompt=true`（`overwritten`）。包里没有：`absent`。

**恢复到用过一阵的库会怎样。** 包里有的对话和项目，以备份为准整段换回：备份之后在这段对话里新说的话会被删掉，备份之后删掉的对话会回来。这一点和以前一样，现在回执会把数字报出来（`counts.conversations.overwritten`、`messages_dropped`、`revived`）。建议先用 `dry_run=true` 看一眼。

**中途失败。** 某一条写库失败只影响那一条：对话的失败整段回滚、保持原样；记忆的失败回滚到它的保存点。后面的照常恢复，失败的在回执里是 `write_failed`。把同一个包再恢复一次即可：已经回来的显示为 `unchanged`，没回来的补上。

## 回执

以前的键全部保留：`status`、`conversations`、`messages`、`projects`、`memories`、`settings`、`config`、`failed_conversations`、`filtered_sourceless_handoffs`、`secrets_requiring_input`。其中 `memories` 是这次实际写入（新建或改回）的条数。

新增：

```json
{
  "status": "ok",
  "dry_run": false,
  "package": {"format": "manifest", "manifest_version": 1, "exported_at": "…", "app_version": "…"},
  "counts": {
    "memories": {"created": 0, "updated": 0, "unchanged": 0, "duplicate": 0, "rejected": 0, "failed": 0},
    "categories": {"created": 0, "updated": 0, "unchanged": 0, "rejected": 0},
    "conversations": {"created": 0, "overwritten": 0, "unchanged": 0, "revived": 0,
                      "rejected": 0, "failed": 0, "messages_dropped": 0},
    "projects": {"created": 0, "overwritten": 0, "unchanged": 0, "rejected": 0, "failed": 0},
    "config": {"written": 0, "unchanged": 0, "rejected": 0},
    "system_prompt": "absent"
  },
  "notes": {
    "memories_without_category": 0,
    "conversations_model_unbound": 0,
    "memories_awaiting_embedding": 0
  },
  "embedding_rebuild_suggested": false,
  "rejected_details": [{"type": "memory", "index": 3, "code": "invalid_content", "error": "…"}],
  "rejected_details_truncated": false
}
```

- `package.format`：`manifest`（本票之后导出的包）或 `legacy`（旧包）。
- `rejected_details`：每个没能恢复的条目一行，最多 100 行，超出的只计数并把 `rejected_details_truncated` 置真。只有类型、第几条（`index`，从 0 数）、对话与项目的 `id`、配置项的键名、原因代号和一句说明；不放正文和标题。
- 原因代号：`invalid_item`、`missing_id`、`duplicate_id`、`invalid_messages`、`invalid_message_item`、`duplicate_message_id`、`invalid_content`、`invalid_project_id`、`invalid_uid`、`duplicate_uid`、`invalid_<键名>`（如 `invalid_created_at`）、`invalid_name`、`invalid_id`、`unknown_key`、`invalid_value`、`write_failed`。
- `notes.memories_awaiting_embedding`：恢复完成后，库里参与搜索但还没有向量的记忆条数。大于 0 时 `embedding_rebuild_suggested` 为真：这些记忆关键词搜得到，语义搜索要等做过一次「向量对齐」。包里没有记忆也没有分类时这一项不统计，为 0。
- `counts.system_prompt`：`restored` / `unchanged` / `kept_existing` / `overwritten` / `absent`。

## 给自建前端和脚本

```bash
# 导出
curl -s -o backup.zip "$KIWI/sync/export"

# 先预览（不写任何东西）
curl -s -X POST "$KIWI/sync/import-backup?dry_run=true" -F "file=@backup.zip"

# 确认后恢复
curl -s -X POST "$KIWI/sync/import-backup" -F "file=@backup.zip"

# 目标库已有不同的人设，并且确实要换成备份里的
curl -s -X POST "$KIWI/sync/import-backup?overwrite_system_prompt=true" -F "file=@backup.zip"
```

建议的界面流程：上传后先调一次 `dry_run=true`，把 `counts` 里会新增、会覆盖、会跳过的数字和 `rejected_details` 给用户看；`counts.system_prompt` 是 `kept_existing` 时问用户要不要换；用户确认后再调一次不带 `dry_run` 的。恢复完成后 `embedding_rebuild_suggested` 为真就把「去做向量对齐」放在显眼处。

## 和数据库整库备份的区别

| | 面板 ZIP | `pg_dump`（`scripts/update.sh`） |
|---|---|---|
| 装了什么 | 对话、项目、记忆、分类、保存过的人设、配置（密钥除外） | 整个数据库，包括日历、场景、提醒、供应商、向量 |
| 密钥 | 不含 | 含，文件要严格保管 |
| 恢复到已有数据的库 | 可以，按上面的规则合并 | 整库替换 |
| 跨版本 | 旧包永远能恢复到新版本 | 取决于 PostgreSQL 版本 |
| 适合 | 换一台机器、把一部分内容带到另一个实例、日常留底 | 升级前的保险、灾难恢复 |

## English

This page covers the ZIP produced by the admin panel: `GET /sync/export` and `POST /sync/import-backup`. It is not the database dump made by `scripts/update.sh`.

**Principles.** (1) An exported backup comes back as it was: every memory in the package returns with its type, dates, lock, emotional weight, recall counters, validity window, softening, category and project; memories that were hidden stay hidden. (2) Nothing is recognised by a serial number, because a serial number means something only in the database that issued it: memories travel by `uid`, categories by name, a conversation's model binding by provider name plus model ID. (3) The package is checked as a whole before anything is written; a malformed entry is skipped and named, never dropped silently, and no entry can stop a restore half way. (4) Restoring twice adds nothing, and repeating a failed restore is always safe. (5) The backup wins for the rows it names and leaves every other row alone. (6) Restore makes no outbound call; vectors are rebuilt by the user through embedding alignment. (7) A different persona already in the target is kept unless the caller asks to replace it, and a restore can be previewed first.

**Format.** Additive: the six existing members are unchanged, so older packages restore and an older version still reads those six members of a new package. New: `manifest.json` (`manifest_version` 1, `exported_at`, `app_version`, `contents` with a count per data member, `config_database_keys`), `memory_categories.json`, `system_prompt.json` (only when a persona is saved in the database). `memories.json` entries gain `uid` and the state keys listed above; `conversations.json` entries gain `provider_model` (`{"provider_name","model_id"}` or `null`). `backup_meta.json` is unchanged. A package without `manifest.json` is an old package.

**Not in the ZIP:** calendar pages, scenes, reminders, comments, dream logs, memory edges, compression summaries, the provider and model tables (and their keys), project file chunks, and the vectors themselves. Use a database dump for those.

**Restore.** `POST /sync/import-backup` with the ZIP as form field `file`. Optional query parameters: `dry_run=true` (same code, nothing written, `status` is `"preview"`, the numbers are the ones a restore will produce) and `overwrite_system_prompt=true`. Order: whole-package check (400 `invalid_request` and nothing written when a known member is not valid UTF-8 JSON, has the wrong shape, or disagrees with its manifest; a manifest version newer than 1 is refused) → projects → conversations (one transaction each, the existing W2-04 path; the model binding is re-resolved by name and dropped when there is not exactly one match) → categories and memories (one transaction, a savepoint per entry; same `uid` updates the row and clears its vector only when title or content changed, unknown `uid` inserts, an entry without `uid` is a duplicate when scope, title and content already exist) → configuration (a package with a manifest writes only `config_database_keys`, including cleared keys; an old package writes every non-empty value; an empty secret never overwrites one) → persona (`restored`, `unchanged`, `kept_existing`, `overwritten` or `absent`).

Restoring into a database that has been used since the backup replaces the conversations and projects the package names: messages written after the backup are removed and conversations deleted after it return. That was already the case; the receipt now reports it (`counts.conversations.overwritten`, `messages_dropped`, `revived`). Preview first.

**Receipt.** Every earlier key is kept (`memories` is the number of rows written). Added: `dry_run`, `package`, `counts`, `notes`, `embedding_rebuild_suggested`, `rejected_details` (at most 100 rows of type, index or id, code and a sentence; never content or titles) and `rejected_details_truncated`. `notes.memories_awaiting_embedding` counts searchable memories that have no vector after the restore; when it is above zero, semantic search does not find them until embedding alignment has run.

**Failure.** A failed write affects that entry only and is reported as `write_failed`; restore the same package again and the missing entries are added while the rest report `unchanged`.
