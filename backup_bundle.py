"""
备份包（面板「备份与恢复」的 ZIP）—— 格式、整包检查、逐条检查、回执

本模块只有纯函数：不碰数据库、不发请求。写库在 database.py，流程在
main.py 的 /sync/export 与 /sync/import-backup。

理念（KIWI-BACKUP-01）：
  1. 导出再恢复，回来的和原来一样。包里有的每一条记忆，状态原样回来。
  2. 包里的东西不靠「号码」认亲。号码（自增 ID）只在产生它的那个库里有意义，
     换一个库同一个号码可能是另一样东西；所以记忆靠 uid、分类靠名字、
     对话绑定的模型靠「供应商名 + 模型 ID」。
  3. 先整包检查，再动手。包本身坏了（不是合法 JSON、清单对不上）就整包拒绝，
     一个字都不写；包是好的但个别条目坏了，就跳过那一条并在回执里点名。
     没有任何一条会被悄悄丢掉。
  4. 恢复不外呼。向量由用户看过费用后在「向量对齐」里自己重建。

格式是「只加不改」的：旧包里有的六个文件一个不动，新内容放在新文件里，
`manifest.json` 说明这个包里有什么。没有 manifest 的就是旧包，照旧能恢复。
"""

import re
from datetime import datetime, timedelta, timezone

MANIFEST_VERSION = 1

# 清单里可以出现的数据文件（顺序即导出顺序）。backup_meta.json 是密钥元数据，
# 由 security.validate_backup_meta 单独把关；manifest.json 是清单自己。
DATA_MEMBERS = (
    "conversations.json",
    "projects.json",
    "memories.json",
    "memory_categories.json",
    "system_prompt.json",
    "config.json",
    "settings.json",
)
KNOWN_MEMBERS = ("manifest.json",) + DATA_MEMBERS

_LIST_MEMBERS = ("conversations.json", "projects.json", "memories.json", "memory_categories.json")
_DICT_MEMBERS = ("config.json", "settings.json")

# 回执里最多点名多少条被跳过的条目；超出的只计数。
REJECTED_DETAILS_LIMIT = 100

UID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_TZ_LOCAL = timezone(timedelta(hours=8))  # 无时区的时间按东八区解释，与 database._parse_time 一致

# 被跳过的原因 → 给人看的一句话。回执里 code 给程序判断，error 给人读。
REJECT_MESSAGES = {
    "invalid_item": "这一条不是一个对象",
    "missing_id": "这一条没有 ID",
    "duplicate_id": "同一个 ID 在包里出现了不止一次，全部跳过",
    "invalid_messages": "这段对话的消息不是一个列表",
    "invalid_message_item": "这段对话里有一条消息不是对象",
    "duplicate_message_id": "这段对话里有两条消息用了同一个 ID",
    "invalid_content": "记忆正文缺失、为空或不是文字",
    "invalid_project_id": "记忆的项目归属写坏了；不会被改放进全局记忆",
    "invalid_uid": "记忆的身份号（uid）格式不对",
    "duplicate_uid": "同一个身份号（uid）在包里出现了不止一次，全部跳过",
    "invalid_name": "分类没有名字",
    "invalid_id": "分类的编号不是整数",
    "write_failed": "写入数据库时失败，这一条没有恢复；可以把同一个包再恢复一次",
    "unknown_key": "这个版本不认识这个配置项",
    "invalid_value": "配置值不符合这个配置项的类型",
}


def reject_message(code: str) -> str:
    """原因代号 → 给人看的一句话。回执是给人读的，不能只把代号再写一遍。"""
    if code in REJECT_MESSAGES:
        return REJECT_MESSAGES[code]
    if code.startswith("invalid_"):
        # invalid_<键名>：记忆的某一项状态（日期、标记、数字）写法不对。
        return f"这一条的 {code[len('invalid_'):]} 写法不对（类型或格式不符），整条没有恢复"
    return "这一条没有恢复"


class PackageRejected(Exception):
    """整包拒绝：包本身有问题，任何内容都不应写入。code 只进日志，不含包内文字。"""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def member_count(name: str, value) -> int:
    """清单里登记的条数：人设文件算 1，其余是列表长度或对象的键数。"""
    return 1 if name == "system_prompt.json" else len(value)


def build_manifest(members: dict, *, app_version: str, exported_at: str, config_database_keys: list) -> dict:
    """导出时写的清单。

    config_database_keys：导出时确实存在数据库里的配置项。config.json 里装的是
    所有配置项「此刻生效的值」（含默认值和环境变量给的值），恢复时只把这张名单
    里的写回去——否则源库的默认值会被钉死在目标库里，以后升级改默认值也不再生效。
    """
    return {
        "manifest_version": MANIFEST_VERSION,
        "exported_at": exported_at,
        "app_version": app_version,
        "contents": {name: member_count(name, members[name]) for name in DATA_MEMBERS if name in members},
        "config_database_keys": sorted(config_database_keys),
    }


def check_package(decoded: dict) -> dict:
    """整包检查。decoded = {文件名: 已解析的 JSON}，只含包里实际出现的已知文件。

    通过则返回整理好的包；任何一处不对就抛 PackageRejected，调用方此时还没有
    写过任何东西。
    """
    for name in _LIST_MEMBERS:
        if name in decoded and not isinstance(decoded[name], list):
            raise PackageRejected("member_not_a_list")
    for name in _DICT_MEMBERS:
        if name in decoded and not isinstance(decoded[name], dict):
            raise PackageRejected("member_not_an_object")
    persona = None
    if "system_prompt.json" in decoded:
        holder = decoded["system_prompt.json"]
        if not isinstance(holder, dict) or not isinstance(holder.get("content"), str):
            raise PackageRejected("invalid_system_prompt")
        persona = holder["content"]

    manifest = decoded.get("manifest.json")
    config_keys = None
    if "manifest.json" in decoded:
        if not isinstance(manifest, dict):
            raise PackageRejected("manifest_not_an_object")
        version = manifest.get("manifest_version")
        if not _is_int(version):
            raise PackageRejected("manifest_version_invalid")
        if version != MANIFEST_VERSION:
            # 比这个版本新的包里可能有这个版本不认识的数据；装作认识会把它们悄悄丢掉。
            raise PackageRejected("manifest_version_unsupported")
        contents = manifest.get("contents")
        if not isinstance(contents, dict) or any(
            not isinstance(name, str) or not _is_int(count) or count < 0 for name, count in contents.items()
        ):
            raise PackageRejected("manifest_contents_invalid")
        for name, count in contents.items():
            if name not in decoded:
                # 清单列了、包里却没有：要么文件丢了，要么是这个版本不认识的数据文件。
                # 两种都不能当没看见——少恢复一类数据而不说，正是这张票要消灭的事。
                raise PackageRejected("manifest_missing_member" if name in DATA_MEMBERS
                                      else "manifest_unknown_member")
            if member_count(name, decoded[name]) != count:
                raise PackageRejected("manifest_count_mismatch")
        for name in DATA_MEMBERS:
            if name in decoded and name not in contents:
                raise PackageRejected("member_not_in_manifest")
        config_keys = manifest.get("config_database_keys")
        if not isinstance(config_keys, list) or any(not isinstance(key, str) for key in config_keys):
            raise PackageRejected("manifest_config_keys_invalid")
        config_keys = set(config_keys)

    def text_or_none(value):
        return value if isinstance(value, str) else None

    return {
        "format": "manifest" if manifest is not None else "legacy",
        "manifest_version": manifest.get("manifest_version") if manifest else None,
        "exported_at": text_or_none(manifest.get("exported_at")) if manifest else None,
        "app_version": text_or_none(manifest.get("app_version")) if manifest else None,
        "projects": decoded.get("projects.json", []),
        "conversations": decoded.get("conversations.json", []),
        "memories": decoded.get("memories.json", []),
        # None = 包里没有分类表（旧包）；[] = 有分类表，只是空的。两者含义不同。
        "categories": decoded.get("memory_categories.json"),
        "settings": decoded.get("settings.json", {}),
        "config": decoded.get("config.json", {}),
        "system_prompt": persona if persona and persona.strip() else None,
        # None = 旧包，沿用「非空就写」；集合 = 只写名单里的。
        "config_database_keys": config_keys,
    }


def _parse_instant(value):
    """ISO 时间字符串 → 带时区的 datetime；解析不了就抛 ValueError（不猜成「现在」）。"""
    if not isinstance(value, str):
        raise ValueError("not a string")
    parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=_TZ_LOCAL)


def _text(value, limit=None):
    if not isinstance(value, str) or (limit is not None and len(value) > limit):
        raise ValueError("not text")
    return value


def _integer(value):
    if not _is_int(value) or not -2147483648 <= value <= 2147483647:
        raise ValueError("not an integer")
    return value


def _count(value):
    if _integer(value) < 0:
        raise ValueError("negative")
    return value


def _flag(value):
    if not isinstance(value, bool):
        raise ValueError("not a boolean")
    return value


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("not a number")
    return float(value)


def _hashes(value):
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError("not a list of text")
    return list(value)


def _memory_type(value):
    if not _text(value, 64).strip():
        raise ValueError("blank")
    return value


# 记忆的状态列：键 → (解析函数, 键存在但值为 null 时写什么)。
# 第二项为 _KEEP_NULL 表示 null 就是这一列的合法取值（原样写 NULL）。
_KEEP_NULL = object()
MEMORY_STATE_FIELDS = {
    "title": (_text, ""),
    "importance": (_integer, 5),
    "memory_type": (_memory_type, "fragment"),
    "source": (_text, "backup_import"),
    "source_session": (_text, ""),
    "created_at": (_parse_instant, None),       # null = 交给数据库的默认值（现在）
    "last_accessed": (_parse_instant, None),
    "valid_from": (_parse_instant, None),
    "valid_until": (_parse_instant, _KEEP_NULL),
    "softened_at": (_parse_instant, _KEEP_NULL),
    "dream_processed_at": (_parse_instant, _KEEP_NULL),
    "is_permanent": (_flag, False),
    "lock_source": (_text, _KEEP_NULL),
    "emotional_weight": (_integer, 0),
    "access_count": (_count, 0),
    "access_query_hashes": (_hashes, []),
    "resolution": (_number, 1.0),
}


def normalize_memory(entry):
    """逐条检查一条记忆。返回 (fields, code)。

    code 非空 = 这一条不能恢复，fields 为 None。
    fields 只含这条记录里**出现了的**键（已转成数据库要的类型），另有：
      · "uid"：字符串或 None（旧包没有）
      · "category_id"：仅当条目里有这个键时出现，值是包里的分类编号或 None
    项目归属（project_id）不在这里判：那条规矩在 /sync/import-backup 里原样保留。
    """
    if not isinstance(entry, dict):
        return None, "invalid_item"
    content = entry.get("content")
    if not isinstance(content, str) or not content.strip():
        return None, "invalid_content"
    fields = {"content": content}
    for key, (parse, when_null) in MEMORY_STATE_FIELDS.items():
        if key not in entry:
            continue
        raw = entry[key]
        if raw is None:
            if when_null is _KEEP_NULL:
                fields[key] = None
            elif when_null is not None:
                fields[key] = when_null
            continue
        try:
            fields[key] = parse(raw)
        except (ValueError, TypeError, OverflowError):
            return None, "invalid_" + key
    if "category_id" in entry:
        category = entry["category_id"]
        if category is not None and not _is_int(category):
            return None, "invalid_category_id"
        fields["category_id"] = category
    uid = entry.get("uid")
    if uid is not None and (not isinstance(uid, str) or not UID_PATTERN.match(uid)):
        return None, "invalid_uid"
    fields["uid"] = uid
    return fields, None


def repeated_uids(entries) -> set:
    """包里出现不止一次的 uid。和实体 ID 的规矩一样：重复的全部拒绝，不让先到的悄悄胜出。"""
    seen, repeated = set(), set()
    for entry in entries:
        uid = entry.get("uid") if isinstance(entry, dict) else None
        if isinstance(uid, str):
            (repeated if uid in seen else seen).add(uid)
    return repeated


def normalize_category(entry):
    """逐条检查一个分类。返回 (fields, code)；fields 含 name 及出现了的 id / color / icon / sort_order。"""
    if not isinstance(entry, dict):
        return None, "invalid_item"
    name = entry.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > 200:
        return None, "invalid_name"
    fields = {"name": name.strip()}
    identifier = entry.get("id")
    if identifier is not None:
        if not _is_int(identifier):
            return None, "invalid_id"
        fields["id"] = identifier
    for key in ("color", "icon"):
        if isinstance(entry.get(key), str):
            fields[key] = entry[key]
    if _is_int(entry.get("sort_order")):
        fields["sort_order"] = entry["sort_order"]
    return fields, None


class RestoreReceipt:
    """一次恢复（或预览）的账。预览与真恢复走同一份记账代码，所以数字对得上。"""

    def __init__(self):
        self.counts = {
            "memories": {"created": 0, "updated": 0, "unchanged": 0, "duplicate": 0, "rejected": 0, "failed": 0},
            "categories": {"created": 0, "updated": 0, "unchanged": 0, "rejected": 0},
            "conversations": {"created": 0, "overwritten": 0, "unchanged": 0, "revived": 0, "rejected": 0,
                              "failed": 0, "messages_dropped": 0},
            "projects": {"created": 0, "overwritten": 0, "unchanged": 0, "rejected": 0, "failed": 0},
            "config": {"written": 0, "unchanged": 0, "rejected": 0},
            "system_prompt": "absent",
        }
        self.notes = {"memories_without_category": 0, "conversations_model_unbound": 0,
                      "memories_awaiting_embedding": 0}
        self.details = []
        self.truncated = False

    def count(self, kind: str, outcome: str, amount: int = 1) -> None:
        self.counts[kind][outcome] += amount

    def skip(self, kind: str, index, code: str, *, outcome: str = "rejected", entity_id: str = "") -> None:
        """记一条没能恢复的。kind 是计数用的复数名（memories / projects / …）。

        回执里只有：哪一类、第几条、（对话与项目的）ID、原因。**不放正文和标题。**
        """
        self.counts[kind][outcome] += 1
        if len(self.details) >= REJECTED_DETAILS_LIMIT:
            self.truncated = True
            return
        detail = {"type": {"memories": "memory", "categories": "category", "conversations": "conversation",
                           "projects": "project", "config": "config"}[kind],
                  "code": code, "error": reject_message(code)}
        if index is not None:
            detail["index"] = index
        if entity_id:
            detail["id"] = entity_id
        self.details.append(detail)

    def body(self) -> dict:
        return {
            "counts": self.counts,
            "notes": self.notes,
            # 恢复不生成向量；这一项为真时，语义搜索要等用户做过一次「向量对齐」才找得到这些记忆。
            "embedding_rebuild_suggested": self.notes["memories_awaiting_embedding"] > 0,
            "rejected_details": self.details,
            "rejected_details_truncated": self.truncated,
        }
