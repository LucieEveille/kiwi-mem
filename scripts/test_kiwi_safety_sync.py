#!/usr/bin/env python3
"""Permanent S1-S6 safety regression suite for kiwi-mem.

This script intentionally uses a disposable PostgreSQL database.  It refuses
ambient/production-looking database hosts, sets DATABASE_URL before importing
application modules, never starts the FastAPI lifespan, and replaces every
model/embedding/HTTP boundary used by the tests with deterministic fakes.

Run with:

    KIWI_TEST_DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:5432/postgres \
      python scripts/test_kiwi_safety_sync.py
"""

from __future__ import annotations

import asyncio
import ast
import hashlib
import inspect
import io
import json
import os
import re
import subprocess
import sys
import uuid
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime as StdDateTime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable
from unittest.mock import patch
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import httpx


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ALLOWED_TEST_HOSTS = {"127.0.0.1", "localhost", "::1"}
DATABASE_PREFIX = "kiwi_safety_"
SYNC_KEYS = (
    "user_avatar",
    "user_nickname",
    "assistant_avatar",
    "assistant_settings",
    "custom_skills",
    "quick_phrases",
    "mcp_switches",
    "theme_preference",
    "reasoning_effort",
)

database: Any = None
config: Any = None
app_module: Any = None
memory_extractor: Any = None
PASSED: list[str] = []


# 变异刀专用的静默通道。红点被更早的同通道守卫抢走时，刀本用它临时让开那一条，
# 好证明目标守卫自己也能咬住——**不改测试文件**，只靠环境变量。
# 只有显式带 tag 的断言可以被让开；任何一次静默都会在收尾处大声记账，
# 静默过的运行永远不会打印那行「全绿」总数，不可能被误当成干净结果。
_MUTED_TAGS = {tag.strip() for tag in os.environ.get("KIWI_KNIFE_MUTE", "").split(",") if tag.strip()}
_MUTES_USED: list[str] = []


def require(condition: Any, message: str, *, tag: str = None) -> None:
    if condition:
        return
    if tag and tag in _MUTED_TAGS:
        _MUTES_USED.append(tag)
        print(f"  MUTED {tag} (KIWI_KNIFE_MUTE) — this run is NOT a clean pass")
        return
    raise AssertionError(message)


def begin(name: str) -> None:
    """Announce the guard that is about to run.

    The knife book decides RED by the last BEGIN printed before the failing assertion, so
    this line is what tells "the mutation was caught by its own guard" apart from "something
    else fell over first".  It is printed before the guard's fixtures, not after them: a
    fixture that dies still belongs to the guard that asked for it.
    """
    print(f"BEGIN {name}")


def passed(name: str) -> None:
    PASSED.append(name)
    print(f"  PASS {name}")


def _validated_admin_dsn() -> str:
    dsn = os.environ.get("KIWI_TEST_DATABASE_URL", "").strip()
    if not dsn:
        raise RuntimeError(
            "KIWI_TEST_DATABASE_URL is required; the safety suite never falls back "
            "to DATABASE_URL or a developer .env file"
        )
    parsed = urlsplit(dsn)
    require(parsed.scheme in {"postgres", "postgresql"}, "test DSN must be PostgreSQL")
    require(parsed.hostname in ALLOWED_TEST_HOSTS, "test PostgreSQL host must be loopback")
    require(bool(parsed.path.strip("/")), "test DSN must name a maintenance database")
    return dsn


def _dsn_for_database(admin_dsn: str, database_name: str) -> str:
    parsed = urlsplit(admin_dsn)
    return urlunsplit((parsed.scheme, parsed.netloc, f"/{database_name}", parsed.query, ""))


async def _create_disposable_database(admin_dsn: str) -> tuple[str, str]:
    database_name = f"{DATABASE_PREFIX}{uuid.uuid4().hex}"
    require(re.fullmatch(r"kiwi_safety_[0-9a-f]{32}", database_name), "unsafe test DB name")
    conn = await asyncpg.connect(admin_dsn)
    try:
        await conn.execute(f'CREATE DATABASE "{database_name}"')
    finally:
        await conn.close()
    return database_name, _dsn_for_database(admin_dsn, database_name)


async def _drop_disposable_database(admin_dsn: str, database_name: str) -> None:
    require(re.fullmatch(r"kiwi_safety_[0-9a-f]{32}", database_name), "refusing unsafe DROP")
    conn = await asyncpg.connect(admin_dsn)
    try:
        await conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = $1 AND pid <> pg_backend_pid()",
            database_name,
        )
        await conn.execute(f'DROP DATABASE IF EXISTS "{database_name}"')
    finally:
        await conn.close()


async def _pool_fetchval(sql: str, *args: Any) -> Any:
    pool = await database.get_pool()
    async with pool.acquire() as conn:
        return await conn.fetchval(sql, *args)


async def _pool_fetchrow(sql: str, *args: Any) -> Any:
    pool = await database.get_pool()
    async with pool.acquire() as conn:
        return await conn.fetchrow(sql, *args)


async def _pool_fetch(sql: str, *args: Any) -> Any:
    pool = await database.get_pool()
    async with pool.acquire() as conn:
        return await conn.fetch(sql, *args)


async def _pool_execute(sql: str, *args: Any) -> str:
    pool = await database.get_pool()
    async with pool.acquire() as conn:
        return await conn.execute(sql, *args)


async def _truncate(*tables: str) -> None:
    allowed = {
        "gateway_config",
        "memories",
        "chat_messages",
        "chat_conversations",
        "chat_projects",
        "compression_summaries",
        "project_file_chunks",
        "calendar_pages",
        "comments",
        "dream_logs",
        "mem_scenes",
        "conversations",
        "memory_extraction_state",
        "session_tombstones",
        "turn_tombstones",
        "message_tombstones",
        "session_source_rev",
    }
    require(bool(tables) and set(tables) <= allowed, "unsafe TRUNCATE table")
    await _pool_execute(f"TRUNCATE TABLE {', '.join(tables)} RESTART IDENTITY CASCADE")


async def _upsert_config(key: str, value: str) -> None:
    await _pool_execute(
        """
        INSERT INTO gateway_config (key, value, label, updated_at)
        VALUES ($1, $2, 'safety-test', NOW())
        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
        """,
        key,
        value,
    )


async def _config_row(key: str) -> Any:
    return await _pool_fetchval("SELECT value FROM gateway_config WHERE key = $1", key)


async def _seed_memory(
    content: str,
    *,
    locked: bool = False,
    title: str = "",
    project_id: str | None = None,
    memory_type: str = "fragment",
    source: str = "safety_test",
    created_at: Any = None,
    dream_processed: bool = False,
    valid_until: Any = None,
) -> int:
    created_at = created_at or StdDateTime.now(database.TZ_CST)
    dream_processed_at = created_at if dream_processed else None
    return await _pool_fetchval(
        """
        INSERT INTO memories (
            content, title, importance, is_permanent, source, project_id,
            memory_type, created_at, dream_processed_at, valid_until
        )
        VALUES ($1, $2, 5, $3, $4, $5, $6, $7, $8, $9)
        RETURNING id
        """,
        content,
        title,
        locked,
        source,
        project_id,
        memory_type,
        created_at,
        dream_processed_at,
        valid_until,
    )


async def _seed_dream(
    *,
    status: str = "running",
    deleted: bool = False,
    started_at: Any = None,
    narrative: str = "dream-original",
    processed: int = 7,
) -> int:
    started_at = started_at or StdDateTime.now(database.TZ_CST)
    return await _pool_fetchval(
        """
        INSERT INTO dream_logs (
            started_at, status, trigger_type, model_used, memories_processed,
            dream_narrative, deleted
        ) VALUES ($1, $2, 'manual', 'safety-model', $3, $4, $5)
        RETURNING id
        """,
        started_at,
        status,
        processed,
        narrative,
        deleted,
    )


async def _seed_scene(dream_id: int, *, status: str = "active", title: str = "scene") -> int:
    return await _pool_fetchval(
        """
        INSERT INTO mem_scenes (
            title, narrative, atomic_facts, foresight, related_memory_ids,
            embedding, status, created_by_dream_id
        ) VALUES ($1, 'scene-narrative', '[]'::jsonb, '[]'::jsonb, '[]'::jsonb,
                  '[1.0, 0.0]'::jsonb, $2, $3)
        RETURNING id
        """,
        title,
        status,
        dream_id,
    )


async def test_s1(client: httpx.AsyncClient) -> None:
    begin("T-S1-1")
    print("\nS1 /sync/settings whitelist")
    require(tuple(config.SYNC_SETTING_KEYS) == SYNC_KEYS, "SYNC_SETTING_KEYS/order drifted")
    require(all(key in config.CONFIG_SCHEMA for key in SYNC_KEYS), "sync key outside schema")
    passed("T-S1-1 exact ordered nine-key contract")
    begin("T-S1-2")

    await _truncate("gateway_config", "chat_conversations", "chat_projects", "compression_summaries")
    dangerous_before = {
        "search_api_key": "SAFE-SEARCH-SENTINEL",
        "prompt_title_summary": "SAFE-PROMPT-SENTINEL",
        "memory_enabled": "true",
        "default_chat_model": "SAFE-MODEL-SENTINEL",
    }
    for key, value in dangerous_before.items():
        await _upsert_config(key, value)

    seen_set_config: list[str] = []
    real_set_config = config.set_config

    async def spying_set_config(key: str, value: str) -> bool:
        seen_set_config.append(key)
        return await real_set_config(key, value)

    attack = {
        "user_nickname": "安全昵称",
        "search_api_key": "ATTACK-SEARCH",
        "prompt_title_summary": "ATTACK-PROMPT",
        "memory_enabled": "false",
        "default_chat_model": "ATTACK-MODEL",
    }
    with patch.object(app_module, "set_config", spying_set_config):
        response = await client.put("/sync/settings", json=attack)
    require(response.status_code == 200, f"mixed settings PUT failed: {response.text}")
    body = response.json()
    require(body["updated"] == ["user_nickname"], f"wrong updated set: {body}")
    require(body["rejected"] == list(dangerous_before), f"wrong rejected set: {body}")
    require(seen_set_config == ["user_nickname"], f"dangerous key reached set_config: {seen_set_config}")
    passed("T-S1-2 mixed PUT rejects before set_config")
    begin("T-S1-3")

    require(await _config_row("user_nickname") == "安全昵称", "allowed setting did not persist")
    for key, value in dangerous_before.items():
        require(await _config_row(key) == value, f"dangerous DB value changed: {key}")
    passed("T-S1-3 real PostgreSQL values remain protected")
    begin("T-S1-4")

    response = await client.get("/sync/settings")
    require(response.status_code == 200, response.text)
    require(tuple(response.json().keys()) == SYNC_KEYS, "GET settings keys/order drifted")
    passed("T-S1-4 GET exact key set and order")
    begin("T-S1-5")

    response = await client.get("/sync/export")
    require(response.status_code == 200, response.text)
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        settings_json = json.loads(archive.read("settings.json"))
        config_json = json.loads(archive.read("config.json"))
        backup_meta = json.loads(archive.read("backup_meta.json"))
    require(tuple(settings_json.keys()) == SYNC_KEYS, "settings.json contract drifted")
    # KIWI-SEC-01a explicitly reverses only the legacy secret-export contract.
    require(config_json["search_api_key"] == "", "backup exported secret config")
    require(backup_meta == {"format_version": 2, "secrets_configured": ["search_api_key"]}, "backup secret metadata drifted")
    passed("T-S1-5 export keeps nine-key settings and excludes secret values")
    begin("T-S1-6")

    for key in SYNC_KEYS:
        await _upsert_config(key, f"sync-{key}")
    response = await client.request("DELETE", "/sync/reset", json={"confirm": "RESET_ALL_DATA"})
    require(response.status_code == 200 and response.json()["status"] == "ok", response.text)
    remaining_sync = await _pool_fetchval(
        "SELECT COUNT(*) FROM gateway_config WHERE key = ANY($1::text[])", list(SYNC_KEYS)
    )
    require(remaining_sync == 0, "reset did not remove exactly the sync settings")
    for key, value in dangerous_before.items():
        require(await _config_row(key) == value, f"reset removed management config: {key}")
    passed("T-S1-6 reset removes sync settings only")
    begin("T-S1-7")

    consumers = (
        app_module.api_sync_get_settings,
        app_module.api_sync_put_settings,
        app_module.api_sync_export,
        app_module.api_sync_reset,
    )
    for consumer in consumers:
        source = inspect.getsource(consumer)
        require("SYNC_SETTING_KEYS" in source, f"{consumer.__name__} bypasses shared constant")
        require("sync_keys =" not in source, f"{consumer.__name__} has a local key copy")
    passed("T-S1-7 all four consumers use the single constant")
    begin("T-S1-8")

    readme_zh = (ROOT / "README.md").read_text(encoding="utf-8")
    readme_en = (ROOT / "README_EN.md").read_text(encoding="utf-8")
    for endpoint in ("/admin", "/sync/export", "/sync/import-backup"):
        require(endpoint in readme_zh and endpoint in readme_en, f"README warning misses {endpoint}")
    require("整个" in readme_zh and "entire service" in readme_en, "whole-service warning missing")
    require("没有内建鉴权" in readme_zh, "Chinese README must disclose missing built-in auth")
    require("not authenticated" in readme_en, "README must not claim built-in authentication")
    passed("T-S1-8 bilingual deployment warning")


async def test_s2() -> None:
    begin("T-S2-1")
    print("\nS2 log redaction")
    await _truncate("memories", "gateway_config")
    content_secret = "内容密钥-ASCII-SECRET-9988-🧪-尾巴"
    title_secret = "标题密钥-TITLE-SECRET-7766-🌙"

    async def vector_embedding(_text: str):
        return database.EmbeddingResult([0.1, 0.2, 0.3], 'fixture', 'f'*64, 3, None)

    output = io.StringIO()
    with patch.object(database, "get_embedding", vector_embedding), redirect_stdout(output):
        memory_id = await database.save_memory(
            content_secret,
            title=title_secret,
            emotional_weight=4,
            project_id="project-safety",
        )
    log = output.getvalue()
    require(str(memory_id) in log and str(len(content_secret)) in log and "3维" in log, "allowed metadata missing")
    for forbidden in (content_secret, title_secret, content_secret[:10], title_secret[:10]):
        require(forbidden not in log, f"memory log leaked content: {forbidden}")
    passed("T-S2-1 memory title/content sentinels absent")
    begin("T-S2-2")
    passed("T-S2-2 vector metadata remains useful")
    begin("T-S2-3")

    async def no_embedding(_text: str) -> None:
        return None

    output = io.StringIO()
    with patch.object(database, "get_embedding", no_embedding), redirect_stdout(output):
        await database.save_memory("NO-VECTOR-CONTENT-SECRET", title="NO-VECTOR-TITLE-SECRET")
    require("无向量" in output.getvalue(), "no-vector metadata missing")
    require("NO-VECTOR-CONTENT" not in output.getvalue(), "no-vector path leaked content")

    extraction_secret = "EXTRACT-RAW-SECRET-556677-中文🧪"
    extracted = [
        {
            "content": extraction_secret,
            "importance": 7,
            "emotional_weight": 2,
            "category": "",
        }
    ]

    async def fake_resolve(_model: str) -> tuple[str, str, str]:
        return "http://127.0.0.1:9/mock-memory", "mock-key", "openai"

    class FakeResponse:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {
                "choices": [
                    {"message": {"content": json.dumps(extracted, ensure_ascii=False)}}
                ]
            }

    class FakeAsyncClient:
        calls = 0

        def __init__(self, *args: Any, **kwargs: Any):
            pass

        async def __aenter__(self) -> "FakeAsyncClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, *args: Any, **kwargs: Any) -> FakeResponse:
            type(self).calls += 1
            return FakeResponse()

    output = io.StringIO()
    with (
        patch.object(database, "resolve_model_endpoint", fake_resolve),
        patch.object(memory_extractor.httpx, "AsyncClient", FakeAsyncClient),
        redirect_stdout(output),
    ):
        result = await memory_extractor.extract_memories(
            [{"role": "user", "content": "test input"}], model_override="mock-model"
        )
    require(FakeAsyncClient.calls == 1, "mock HTTP boundary was not exercised exactly once")
    require(result and result[0]["content"] == extraction_secret, "extractor behavior changed")
    require(extraction_secret not in output.getvalue(), "raw extraction response leaked")
    require(str(len(json.dumps(extracted, ensure_ascii=False))) in output.getvalue(), "length metadata missing")
    passed("T-S2-3 extractor HTTP mocked and raw response redacted")
    begin("T-S2-4")

    key_secret = "sk-VERY-LONG-SECRET-1234567890"
    prompt_secret = "PROMPT-PRIVATE-SENTINEL-" + ("x" * 100)
    output = io.StringIO()
    with redirect_stdout(output):
        await config.set_config("search_api_key", key_secret)
        await config.set_config("prompt_title_summary", prompt_secret)
    safe_log = output.getvalue()
    require(key_secret not in safe_log and prompt_secret not in safe_log, "set_config leaked a secret")
    require(safe_log.splitlines()[0] == "⚙️  配置更新: search_api_key = 已设置", "secret log must contain only state")
    require(all(key_secret[i:i+5] not in safe_log for i in range(len(key_secret)-4)), "secret fragment in log")
    require(str(len(prompt_secret)) in safe_log, "prompt redaction lost allowed length")
    passed("T-S2-4 existing set_config redaction remains active")
    begin("T-S2-5")

    db_source = inspect.getsource(database.save_memory)
    extractor_source = inspect.getsource(memory_extractor.extract_memories)
    require("content[:50]" not in db_source and "text[:200]" not in extractor_source, "old log slice remains")
    passed("T-S2-5 old content slices absent from source")


async def test_s3() -> None:
    begin("T-S3-1")
    print("\nS3 CST calendar anchor")
    await _truncate("calendar_pages")

    tz_calls: list[Any] = []
    utc_instant = StdDateTime(2026, 7, 16, 16, 30, tzinfo=timezone.utc)

    class FixedDateTime(StdDateTime):
        @classmethod
        def now(cls, tz: Any = None) -> StdDateTime:
            tz_calls.append(tz)
            return utc_instant.astimezone(tz) if tz is not None else utc_instant.replace(tzinfo=None)

    await _pool_execute(
        """
        INSERT INTO calendar_pages (date, type, digest, summary)
        VALUES ('2026-07-15', 'day', 'old', 'old'),
               ('2026-07-16', 'day', 'current', 'current')
        """
    )
    with patch.object(database, "datetime", FixedDateTime):
        result = await database.get_calendar_for_injection(lookback_days=1)
    require(tz_calls == [database.TZ_CST], f"calendar anchor did not request TZ_CST: {tz_calls}")
    require(utc_instant.date() == date(2026, 7, 16), "test UTC fixture drifted")
    require(utc_instant.astimezone(database.TZ_CST).date() == date(2026, 7, 17), "test CST fixture drifted")
    returned_dates = {item["date"] for item in result}
    require(date(2026, 7, 16) in returned_dates, "CST previous day was omitted")
    require(date(2026, 7, 15) not in returned_dates, "UTC-yesterday anchor leaked an extra day")
    passed("T-S3-1 UTC 16:30 maps to CST next natural day")
    begin("T-S3-2")

    await _pool_execute(
        """
        INSERT INTO calendar_pages (date, type, digest, summary)
        VALUES ('2025-01-01', 'year', 'year', 'year'),
               ('2025-07-16', 'day', 'year-source', 'year-source'),
               ('2026-07-01', 'quarter', 'quarter', 'quarter'),
               ('2026-07-01', 'month', 'month', 'month')
        """
    )
    tz_calls.clear()
    with patch.object(database, "datetime", FixedDateTime):
        hierarchical = await database.get_calendar_for_injection(lookback_days=800)
    require(tz_calls == [database.TZ_CST], f"hierarchy path did not request TZ_CST: {tz_calls}")
    require(any(item.get("label") == "2025年总结" for item in hierarchical), "date_cls hierarchy path broke")
    source = inspect.getsource(database.get_calendar_for_injection)
    require("datetime.now(TZ_CST).date()" in source, "CST anchor missing")
    require("date_cls.today()" not in source, "local container date anchor remains")
    require("date as date_cls" in source, "hierarchical date constructor import missing")
    passed("T-S3-2 source guard plus year/quarter/month regression")
    begin("T-S3-3")

    needle_date = ".".join(("date", "today")) + "("
    needle_datetime = ".".join(("datetime", "today")) + "("
    offenders: list[str] = []
    for path in ROOT.rglob("*.py"):
        if path.resolve() == Path(__file__).resolve():
            continue
        text = path.read_text(encoding="utf-8")
        if needle_date in text or needle_datetime in text:
            offenders.append(str(path.relative_to(ROOT)))
    require(not offenders, f"today() natural-date calls remain: {offenders}")
    passed("T-S3-3 repository natural-date scan")


async def test_s4(client: httpx.AsyncClient) -> None:
    begin("T-S4-1")
    print("\nS4 guarded memory deletion")
    await _truncate("memories")
    await _upsert_config("memory_enabled", "true")

    unlocked = await _seed_memory("single-unlocked")
    response = await client.delete(f"/debug/memories/{unlocked}")
    require(response.status_code == 200 and response.json()["status"] == "deleted", response.text)
    require(await _pool_fetchval("SELECT COUNT(*) FROM memories WHERE id=$1", unlocked) == 0, "unlocked row remains")

    locked = await _seed_memory("single-locked", locked=True)
    response = await client.delete(f"/debug/memories/{locked}")
    require(response.status_code == 403, response.text)
    require(await _pool_fetchval("SELECT is_permanent FROM memories WHERE id=$1", locked) is True, "locked row changed")
    response = await client.delete(f"/debug/memories/{locked}?force=true")
    require(response.status_code == 200 and response.json()["status"] == "deleted", response.text)
    response = await client.delete("/debug/memories/99999999")
    require(response.status_code == 404, response.text)
    passed("T-S4-1 single-delete behavior matrix")
    begin("T-S4-2")

    unlocked = await _seed_memory("batch-unlocked")
    locked = await _seed_memory("batch-locked", locked=True)
    missing = 99999998
    response = await client.post(
        "/debug/memories/batch-delete",
        json={"ids": [unlocked, locked, missing, unlocked, locked]},
    )
    body = response.json()
    require(response.status_code == 200, response.text)
    require(body["deleted"] == 1, body)
    require(body["rejected"] == [locked] and body["not_found"] == [missing], body)
    require(await _pool_fetchval("SELECT COUNT(*) FROM memories WHERE id=$1", locked) == 1, "locked batch row deleted")
    passed("T-S4-2 mixed batch, dedupe, rejected and not_found")
    begin("T-S4-3")

    force_variants = [False, "true", "false", 1, 0, None]
    for variant in force_variants:
        response = await client.post(
            "/debug/memories/batch-delete", json={"ids": [locked], "force": variant}
        )
        require(response.json()["rejected"] == [locked], f"force variant penetrated: {variant!r}")
    response = await client.post("/debug/memories/batch-delete", json={"ids": [locked]})
    require(response.json()["rejected"] == [locked], "missing force penetrated")
    require(await _pool_fetchval("SELECT COUNT(*) FROM memories WHERE id=$1", locked) == 1, "locked row changed")
    response = await client.post(
        "/debug/memories/batch-delete", json={"ids": [locked], "force": True}
    )
    require(response.json()["deleted"] == 1 and response.json()["rejected"] == [], response.text)
    passed("T-S4-3 JSON force requires identity true")
    begin("T-S4-4")

    await _truncate("memories")
    await _seed_memory("clear-a")
    await _seed_memory("clear-b", locked=True)
    invalid_bodies = [
        {},
        {"force": True},
        {"confirm": "DELETE_ALL_MEMORIES"},
        {"force": "true", "confirm": "DELETE_ALL_MEMORIES"},
        {"force": False, "confirm": "DELETE_ALL_MEMORIES"},
        {"force": 1, "confirm": "DELETE_ALL_MEMORIES"},
        {"force": 0, "confirm": "DELETE_ALL_MEMORIES"},
        {"force": True, "confirm": "delete_all_memories"},
        {"force": None, "confirm": "DELETE_ALL_MEMORIES"},
    ]
    for body in invalid_bodies:
        response = await client.request("DELETE", "/debug/memories", json=body)
        require(response.status_code == 400, f"invalid clear gate passed: {body!r}")
        require(await _pool_fetchval("SELECT COUNT(*) FROM memories") == 2, "invalid clear changed DB")
    response = await client.request(
        "DELETE",
        "/debug/memories",
        content=b"not-json",
        headers={"content-type": "application/json"},
    )
    require(response.status_code == 400 and await _pool_fetchval("SELECT COUNT(*) FROM memories") == 2, "malformed JSON passed")
    passed("T-S4-4 clear double-gate negative matrix")
    begin("T-S4-5")

    response = await client.request(
        "DELETE",
        "/debug/memories",
        json={"force": True, "confirm": "DELETE_ALL_MEMORIES"},
    )
    require(response.status_code == 200 and response.json()["deleted_count"] == 2, response.text)
    require(await _pool_fetchval("SELECT COUNT(*) FROM memories") == 0, "clear did not delete all")
    response = await client.request(
        "DELETE",
        "/debug/memories",
        json={"force": True, "confirm": "DELETE_ALL_MEMORIES"},
    )
    require(response.status_code == 200 and response.json()["deleted_count"] == 0, response.text)
    passed("T-S4-5 guarded clear returns actual row count including empty DB")
    begin("T-S4-6")

    admin_source = (ROOT / "admin-panel/js/pages/memories.js").read_text(encoding="utf-8")
    require("/debug/memories/${id}" in admin_source, "admin single-delete URL missing")
    require("/debug/memories/${id}?force" not in admin_source, "admin silently forces locked delete")
    require("force=true" not in admin_source, "admin panel acquired an automatic force path")
    passed("T-S4-6 admin panel does not auto-force")


async def test_s5(client: httpx.AsyncClient) -> None:
    begin("T-S5-1")
    print("\nS5 DELETE 0 truthfulness")
    truth_table = {
        "DELETE 0": False,
        "DELETE 1": True,
        "UPDATE 0": False,
        "UPDATE 1": True,
        "INSERT 0 0": False,
        "INSERT 0 1": True,
        None: False,
        "": False,
        "DELETE nope": False,
        "DELETE": False,
        "DELETE -1": False,
    }
    for status, expected in truth_table.items():
        require(database._rowcount_nonzero(status) is expected, f"rowcount mismatch: {status!r}")
    passed("T-S5-1 strict command-tag truth table")
    begin("T-S5-2")

    await _truncate("chat_conversations", "compression_summaries")
    # W2-04 起对话删除还回报清掉的原始副本计数；"deleted" 仍然只说目录行有没有被删掉。
    response = await client.delete("/sync/conversations/missing-conv")
    require(response.status_code == 200 and response.json()["deleted"] is False, response.text)
    await _pool_execute("INSERT INTO chat_conversations (id, title) VALUES ('conv-live', 'live')")
    await _pool_execute(
        "INSERT INTO compression_summaries (conversation_id, summary) VALUES ('conv-live', 'summary')"
    )
    response = await client.delete("/sync/conversations/conv-live")
    require(response.json()["deleted"] is True, response.text)
    require(await _pool_fetchval("SELECT COUNT(*) FROM compression_summaries WHERE conversation_id='conv-live'") == 0, "summary cleanup regressed")

    await _truncate("chat_projects", "project_file_chunks")
    response = await client.delete("/sync/projects/missing-project")
    require(response.status_code == 200 and response.json() == {"deleted": False}, response.text)
    await _pool_execute("INSERT INTO chat_projects (id, name) VALUES ('project-live', 'live')")
    await _pool_execute(
        """
        INSERT INTO project_file_chunks (project_id, file_id, content)
        VALUES ('project-live', 'file-1', 'chunk')
        """
    )
    response = await client.delete("/sync/projects/project-live")
    require(response.json() == {"deleted": True}, response.text)
    require(await _pool_fetchval("SELECT COUNT(*) FROM project_file_chunks WHERE project_id='project-live'") == 0, "file chunks cleanup regressed")

    await _truncate("calendar_pages", "comments")
    response = await client.delete("/admin/calendar/2026-07-17?type=day")
    require(response.status_code == 200 and response.json() == {"status": "not_found"}, response.text)
    page_id = await _pool_fetchval(
        "INSERT INTO calendar_pages (date, type) VALUES ('2026-07-17', 'day') RETURNING id"
    )
    await _pool_execute(
        "INSERT INTO comments (target_type, target_id, content) VALUES ('calendar_page', $1, 'comment')",
        page_id,
    )
    response = await client.delete("/admin/calendar/2026-07-17?type=day")
    require(response.json() == {"status": "ok"}, response.text)
    require(await _pool_fetchval("SELECT COUNT(*) FROM comments WHERE target_id=$1", page_id) == 0, "calendar comments cleanup regressed")
    passed("T-S5-2 three real route paths report missing/existing truthfully")
    begin("T-S5-4")
    passed("T-S5-4 summary, file-chunk and comment cleanup preserved")
    begin("T-S5-3")

    sources = (
        inspect.getsource(database.sync_delete_conversation),
        inspect.getsource(database.sync_delete_project),
        inspect.getsource(database.delete_calendar_page),
    )
    require(all("_rowcount_nonzero" in source for source in sources), "a real caller bypasses helper")
    db_text = (ROOT / "database.py").read_text(encoding="utf-8")
    require('"DELETE" in result' not in db_text and "'DELETE' in result" not in db_text, "bare DELETE substring remains")
    passed("T-S5-3 all three callers use the fail-closed helper")


async def test_s6(client: httpx.AsyncClient) -> None:
    begin("T-S6-1")
    print("\nS6 Dream soft-delete/source chain")
    column = await _pool_fetchrow(
        """
        SELECT is_nullable, column_default
        FROM information_schema.columns
        WHERE table_schema='public' AND table_name='dream_logs' AND column_name='deleted'
        """
    )
    require(column and column["is_nullable"] == "NO", "dream deleted column is nullable/missing")
    require("false" in str(column["column_default"]).lower(), "dream deleted default drifted")
    default_dream = await _pool_fetchval(
        "INSERT INTO dream_logs (status, trigger_type) VALUES ('running', 'default-check') RETURNING id"
    )
    require(
        await _pool_fetchval("SELECT deleted FROM dream_logs WHERE id=$1", default_dream) is False,
        "omitting dream_logs.deleted did not use FALSE",
    )
    passed("T-S6-1 init_tables is idempotent and deleted column is safe")
    begin("T-S6-2")

    await _truncate("dream_logs", "mem_scenes")
    dream_id = await _seed_dream(status="completed", narrative="keep-narrative", processed=11)
    scene_id = await _seed_scene(dream_id, title="keep-scene")
    dream_before = dict(await _pool_fetchrow("SELECT * FROM dream_logs WHERE id=$1", dream_id))
    scene_before = dict(await _pool_fetchrow("SELECT * FROM mem_scenes WHERE id=$1", scene_id))
    response = await client.delete(f"/admin/dream/{dream_id}")
    require(response.status_code == 200 and response.json() == {"status": "ok", "deleted": dream_id}, response.text)
    dream = dict(await _pool_fetchrow("SELECT * FROM dream_logs WHERE id=$1", dream_id))
    scene = dict(await _pool_fetchrow("SELECT * FROM mem_scenes WHERE id=$1", scene_id))
    require(dream and dream["deleted"] is True, "dream row was hard-deleted/not marked")
    require(scene and scene["status"] == "deleted" and scene["created_by_dream_id"] == dream_id, "scene source chain broke")
    for key, old_value in dream_before.items():
        if key != "deleted":
            require(dream[key] == old_value, f"soft-delete rewrote dream_logs.{key}")
    for key, old_value in scene_before.items():
        if key != "status":
            require(scene[key] == old_value, f"soft-delete rewrote mem_scenes.{key}")
    passed("T-S6-2 log and scene survive with soft-delete state")
    begin("T-S6-3")

    missing_dream = 987654
    orphan_id = await _seed_scene(missing_dream, title="orphan-scene")
    before = dict(await _pool_fetchrow("SELECT * FROM mem_scenes WHERE id=$1", orphan_id))
    response = await client.delete(f"/admin/dream/{missing_dream}")
    require(response.status_code == 200 and "error" in response.json(), response.text)
    after = dict(await _pool_fetchrow("SELECT * FROM mem_scenes WHERE id=$1", orphan_id))
    require(before == after, "missing dream mutated its orphan scene")
    passed("T-S6-3 missing Dream leaves same-ID orphan scene untouched")
    begin("T-S6-4")

    repeat_dream_before = dict(await _pool_fetchrow("SELECT * FROM dream_logs WHERE id=$1", dream_id))
    repeat_scene_before = dict(await _pool_fetchrow("SELECT * FROM mem_scenes WHERE id=$1", scene_id))
    response = await client.delete(f"/admin/dream/{dream_id}")
    require(response.status_code == 200 and "error" in response.json(), "repeat delete reported success")
    repeat_dream_after = dict(await _pool_fetchrow("SELECT * FROM dream_logs WHERE id=$1", dream_id))
    repeat_scene_after = dict(await _pool_fetchrow("SELECT * FROM mem_scenes WHERE id=$1", scene_id))
    require(repeat_dream_after == repeat_dream_before, "repeat delete changed Dream row")
    require(repeat_scene_after == repeat_scene_before, "repeat delete changed scene row")
    passed("T-S6-4 repeat delete is idempotent and truthful")
    begin("T-S6-5")

    rollback_dream = await _seed_dream(narrative="rollback-dream")
    rollback_scene = await _seed_scene(rollback_dream, title="rollback-scene")
    await _pool_execute(
        """
        CREATE OR REPLACE FUNCTION kiwi_safety_fail_scene_update()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.status = 'deleted' THEN
                RAISE EXCEPTION 'kiwi safety injected scene failure';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    await _pool_execute(
        """
        CREATE TRIGGER kiwi_safety_fail_scene_update
        BEFORE UPDATE ON mem_scenes
        FOR EACH ROW EXECUTE FUNCTION kiwi_safety_fail_scene_update()
        """
    )
    try:
        response = await client.delete(f"/admin/dream/{rollback_dream}")
        require(response.status_code == 500 and response.json() == {"error": "internal_error", "error_code": "internal_error"}, "injected failure did not use the ERR-01 stable internal error")
        require(await _pool_fetchval("SELECT deleted FROM dream_logs WHERE id=$1", rollback_dream) is False, "dream update did not roll back")
        require(await _pool_fetchval("SELECT status FROM mem_scenes WHERE id=$1", rollback_scene) == "active", "scene update did not roll back")
    finally:
        await _pool_execute("DROP TRIGGER IF EXISTS kiwi_safety_fail_scene_update ON mem_scenes")
        await _pool_execute("DROP FUNCTION IF EXISTS kiwi_safety_fail_scene_update()")
    passed("T-S6-5 scene failure rolls back the whole transaction")
    begin("T-S6-6")

    await _truncate("dream_logs", "mem_scenes")
    now = StdDateTime.now(database.TZ_CST)
    active_running = await _seed_dream(status="running", started_at=now - timedelta(minutes=30))
    await _seed_dream(status="running", deleted=True, started_at=now - timedelta(minutes=10))
    active_stale = await _seed_dream(status="running", started_at=now - timedelta(hours=5))
    deleted_stale = await _seed_dream(status="running", deleted=True, started_at=now - timedelta(hours=6))
    active_completed = await _seed_dream(status="completed", started_at=now - timedelta(hours=2))
    deleted_completed = await _seed_dream(status="completed", deleted=True, started_at=now - timedelta(hours=1))
    deleted_stale_before = dict(
        await _pool_fetchrow(
            """
            SELECT status, finished_at, dream_narrative, memories_processed,
                   memories_deleted, memories_merged, scenes_created, scenes_updated,
                   foresights_generated
            FROM dream_logs WHERE id=$1
            """,
            deleted_stale,
        )
    )
    status = await database.get_dream_status()
    require(status["current"] and status["current"]["id"] == active_running, "deleted running Dream became current")
    require(status["last_completed"] and status["last_completed"]["id"] == active_completed, "deleted completed Dream became last")
    require(await _pool_fetchval("SELECT status FROM dream_logs WHERE id=$1", active_stale) == "error", "active stale Dream not maintained")
    deleted_stale_after = dict(
        await _pool_fetchrow(
            """
            SELECT status, finished_at, dream_narrative, memories_processed,
                   memories_deleted, memories_merged, scenes_created, scenes_updated,
                   foresights_generated
            FROM dream_logs WHERE id=$1
            """,
            deleted_stale,
        )
    )
    require(deleted_stale_after == deleted_stale_before, "deleted stale Dream lifecycle snapshot changed")
    history_ids = {row["id"] for row in await database.get_dream_history(limit=20)}
    require(deleted_completed not in history_ids and deleted_stale not in history_ids, "deleted Dream appears in history")
    require(active_running in history_ids and active_completed in history_ids, "active Dream disappeared")
    passed("T-S6-6 status, timeout maintenance and history exclude deleted rows")
    begin("T-S6-7")

    active_scene = await _seed_scene(active_running, title="active-visible")
    deleted_scene = await _seed_scene(active_running, status="deleted", title="deleted-hidden")
    active_ids = {row["id"] for row in await database.get_active_scenes()}
    for scene_id in (active_scene, deleted_scene):
        row = await _pool_fetchrow("SELECT * FROM mem_scenes WHERE id=$1", scene_id)
        await _pool_execute("UPDATE mem_scenes SET embedding_profile=$2,embedding_model='fixture',embedding_dim=2,embedding_source_hash=$3 WHERE id=$1", scene_id, 'f'*64, database.embedding_source_hash(database.build_scene_embedding_text(row['title'],row['atomic_facts'])))
    query = database.EmbeddingResult([1.0,0.0], 'fixture', 'f'*64, 2, None)
    search_ids = {row["id"] for row in await database.search_scenes(query, limit=10, min_sim=0.0)}
    require(active_scene in active_ids and deleted_scene not in active_ids, "active scene query leaks deleted scene")
    require(active_scene in search_ids and deleted_scene not in search_ids, "scene search leaks deleted scene")
    passed("T-S6-7 soft-deleted scenes are absent from active/search paths")
    begin("T-S6-8")

    late_dream = await _seed_dream(status="running", narrative="before-late", processed=3)
    await _seed_scene(late_dream, title="late-scene")
    advisory_key = 730017
    controller = await asyncpg.connect(database.DATABASE_URL)

    async def wait_for_blocked_query(fragment: str, *, event: str | None = None) -> None:
        deadline = asyncio.get_running_loop().time() + 8
        while asyncio.get_running_loop().time() < deadline:
            row = await controller.fetchrow(
                """
                SELECT wait_event_type, wait_event
                FROM pg_stat_activity
                WHERE datname = current_database()
                  AND pid <> pg_backend_pid()
                  AND state = 'active'
                  AND query ILIKE $1
                ORDER BY query_start DESC
                LIMIT 1
                """,
                f"%{fragment}%",
            )
            if row and (event is None or str(row["wait_event"]).lower() == event.lower()):
                return
            await asyncio.sleep(0.02)
        raise AssertionError(f"timed out waiting for blocked query: {fragment} / {event}")

    await _pool_execute(
        f"""
        CREATE OR REPLACE FUNCTION kiwi_safety_pause_scene_update()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_advisory_xact_lock({advisory_key});
            RETURN NEW;
        END;
        $$
        """
    )
    await _pool_execute(
        """
        CREATE TRIGGER kiwi_safety_pause_scene_update
        BEFORE UPDATE ON mem_scenes
        FOR EACH ROW EXECUTE FUNCTION kiwi_safety_pause_scene_update()
        """
    )
    delete_task: asyncio.Task[Any] | None = None
    update_task: asyncio.Task[Any] | None = None
    lock_held = False
    try:
        await controller.execute("SELECT pg_advisory_lock($1)", advisory_key)
        lock_held = True
        delete_task = asyncio.create_task(client.delete(f"/admin/dream/{late_dream}"))
        # The route has already UPDATEd dream_logs (holding its row lock) and is
        # now paused in the scene trigger before transaction commit.
        await wait_for_blocked_query("UPDATE mem_scenes", event="advisory")
        update_task = asyncio.create_task(
            database.update_dream_log(
                late_dream,
                status="completed",
                dream_narrative="late-write-must-not-land",
                memories_processed=999,
            )
        )
        # Prove the late writer is genuinely waiting on the row/transaction lock,
        # rather than merely being scheduled after a completed delete.
        await wait_for_blocked_query("UPDATE dream_logs SET status")
        require(not update_task.done(), "late update did not block behind soft-delete")
        await controller.execute("SELECT pg_advisory_unlock($1)", advisory_key)
        lock_held = False
        response = await delete_task
        await update_task
        require(response.json().get("status") == "ok", response.text)
    finally:
        if lock_held:
            await controller.execute("SELECT pg_advisory_unlock($1)", advisory_key)
        if delete_task is not None and not delete_task.done():
            await delete_task
        if update_task is not None and not update_task.done():
            await update_task
        await controller.close()
        await _pool_execute("DROP TRIGGER IF EXISTS kiwi_safety_pause_scene_update ON mem_scenes")
        await _pool_execute("DROP FUNCTION IF EXISTS kiwi_safety_pause_scene_update()")
    late_row = await _pool_fetchrow(
        "SELECT deleted, status, dream_narrative, memories_processed FROM dream_logs WHERE id=$1",
        late_dream,
    )
    require(late_row["deleted"] is True and late_row["status"] == "running", "late lifecycle update landed")
    require(late_row["dream_narrative"] == "before-late" and late_row["memories_processed"] == 3, "late payload landed")
    control_dream = await _seed_dream(status="running", narrative="control", processed=1)
    await database.update_dream_log(control_dream, status="completed", dream_narrative="control-updated")
    require(await _pool_fetchval("SELECT status FROM dream_logs WHERE id=$1", control_dream) == "completed", "active Dream update regressed")
    passed("T-S6-8 row-lock interleaving blocks late lifecycle writes; active control updates")


async def test_w1_06() -> None:
    begin("T-W1-06-1")
    print("\nW1-06 calendar page/comment delete atomicity")
    await _truncate("calendar_pages", "comments")

    target_id = await _pool_fetchval(
        "INSERT INTO calendar_pages (date, type) VALUES ('2026-07-18', 'day') RETURNING id"
    )
    target_comment = await _pool_fetchval(
        """
        INSERT INTO comments (target_type, target_id, content)
        VALUES ('calendar_page', $1, 'target') RETURNING id
        """,
        target_id,
    )
    await _pool_execute(
        """
        INSERT INTO comments (target_type, target_id, parent_id, content)
        VALUES ('calendar_page', $1, $2, 'reply')
        """,
        target_id,
        target_comment,
    )

    await _pool_execute(
        """
        CREATE OR REPLACE FUNCTION w1_06_fail_calendar_delete()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'forced W1-06 page delete failure';
        END;
        $$
        """
    )
    await _pool_execute(
        """
        CREATE TRIGGER w1_06_fail_calendar_delete_trigger
        BEFORE DELETE ON calendar_pages
        FOR EACH ROW WHEN (OLD.date = DATE '2026-07-18')
        EXECUTE FUNCTION w1_06_fail_calendar_delete()
        """
    )
    try:
        try:
            await database.delete_calendar_page("2026-07-18", "day")
        except asyncpg.PostgresError:
            pass
        else:
            raise AssertionError("forced page delete failure did not escape")
        require(
            await _pool_fetchval("SELECT COUNT(*) FROM calendar_pages WHERE id=$1", target_id) == 1,
            "failed deletion removed the calendar page",
        )
        require(
            await _pool_fetchval(
                "SELECT COUNT(*) FROM comments WHERE target_type='calendar_page' AND target_id=$1",
                target_id,
            ) == 2,
            "failed deletion did not restore calendar comments",
        )
    finally:
        await _pool_execute("DROP TRIGGER IF EXISTS w1_06_fail_calendar_delete_trigger ON calendar_pages")
        await _pool_execute("DROP FUNCTION IF EXISTS w1_06_fail_calendar_delete()")
    passed("T-W1-06-1 injected second-step failure preserves page and comments")
    begin("T-W1-06-2")

    keep_page_id = await _pool_fetchval(
        "INSERT INTO calendar_pages (date, type) VALUES ('2026-07-19', 'day') RETURNING id"
    )
    keep_comment_id = await _pool_fetchval(
        """
        INSERT INTO comments (target_type, target_id, content)
        VALUES ('calendar_page', $1, 'keep-page') RETURNING id
        """,
        keep_page_id,
    )
    other_target_id = await _pool_fetchval(
        """
        INSERT INTO comments (target_type, target_id, content)
        VALUES ('memory', $1, 'keep-type') RETURNING id
        """,
        target_id,
    )

    require(await database.delete_calendar_page("2026-07-18", "day"), "existing page was not deleted")
    require(
        await _pool_fetchval("SELECT COUNT(*) FROM calendar_pages WHERE id=$1", target_id) == 0,
        "target page survived successful delete",
    )
    require(
        await _pool_fetchval(
            "SELECT COUNT(*) FROM comments WHERE target_type='calendar_page' AND target_id=$1",
            target_id,
        ) == 0,
        "target comments/replies survived successful delete",
    )
    passed("T-W1-06-2 successful delete removes page and its comment tree")
    begin("T-W1-06-3")

    require(
        await _pool_fetchval("SELECT COUNT(*) FROM comments WHERE id=$1", keep_comment_id) == 1,
        "another page's comment was deleted",
    )
    require(
        await _pool_fetchval("SELECT COUNT(*) FROM comments WHERE id=$1", other_target_id) == 1,
        "another target type with the same numeric id was deleted",
    )
    passed("T-W1-06-3 unrelated comments remain untouched")
    begin("T-W1-06-4")

    require(
        not await database.delete_calendar_page("2026-07-18", "day"),
        "repeated delete did not report not_found",
    )
    passed("T-W1-06-4 repeated delete is idempotent")


async def test_w1_08() -> None:
    begin("T-W1-08-1")
    print("\nW1-08 calendar period identity and legacy isolation")
    import importlib

    periods = importlib.import_module("calendar_periods")
    today = StdDateTime.now(database.TZ_CST).date()
    current_monday = today - timedelta(days=today.weekday())
    previous_week_end = current_monday - timedelta(days=1)
    previous_week_start = previous_week_end - timedelta(days=6)
    previous_month_end = today.replace(day=1) - timedelta(days=1)
    previous_month_start = previous_month_end.replace(day=1)

    await _truncate("calendar_pages", "comments")
    invalid_factories = (
        lambda: database.save_calendar_page(today.replace(day=1).isoformat(), "month", []),
        lambda: database.save_calendar_page((previous_week_start + timedelta(days=1)).isoformat(), "week", []),
        lambda: database.save_calendar_page(previous_week_start.isoformat(), "fortnight", []),
        lambda: database.update_calendar_page_user_edit(today.replace(day=1).isoformat(), "month", diary="bad"),
    )
    for make_awaitable in invalid_factories:
        try:
            await make_awaitable()
        except periods.CalendarPeriodValidationError:
            pass
        else:
            raise AssertionError("invalid/incomplete calendar identity crossed the DB write boundary")
    require(
        await _pool_fetchval("SELECT COUNT(*) FROM calendar_pages") == 0,
        "rejected calendar identities left rows behind",
    )
    passed("T-W1-08-1 DB writes reject unknown, misanchored, and incomplete periods")
    begin("T-W1-08-2")

    await database.save_calendar_page(today.isoformat(), "day", [])
    await database.save_calendar_page(previous_week_start.isoformat(), "week", [])
    await database.update_calendar_page_user_edit(
        previous_month_start.isoformat(), "month", diary="valid manual summary"
    )
    require(
        await _pool_fetchval("SELECT COUNT(*) FROM calendar_pages") == 3,
        "valid day/completed summaries did not remain writable",
    )
    passed("T-W1-08-2 valid day and completed canonical periods remain writable")
    begin("T-W1-08-3")

    await _truncate("calendar_pages", "comments")
    bad_week_date = previous_week_start - timedelta(days=13)  # Tuesday, safely older than seven days.
    bad_month_date = previous_month_start + timedelta(days=1)
    bad_week_id = await _pool_fetchval(
        "INSERT INTO calendar_pages (date, type, digest) VALUES ($1, 'week', 'BAD_WEEK') RETURNING id",
        bad_week_date,
    )
    bad_month_id = await _pool_fetchval(
        "INSERT INTO calendar_pages (date, type, digest) VALUES ($1, 'month', 'BAD_MONTH') RETURNING id",
        bad_month_date,
    )
    bad_type_id = await _pool_fetchval(
        "INSERT INTO calendar_pages (date, type, digest) VALUES ($1, 'fortnight', 'BAD_TYPE') RETURNING id",
        previous_month_start,
    )
    premature_created_at = StdDateTime(
        previous_week_end.year, previous_week_end.month, previous_week_end.day,
        12, 0, tzinfo=database.TZ_CST,
    )
    premature_week_id = await _pool_fetchval(
        """
        INSERT INTO calendar_pages (date, type, digest, created_at, updated_at)
        VALUES ($1, 'week', 'PREMATURE_WEEK', $2, $2) RETURNING id
        """,
        previous_week_start,
        premature_created_at,
    )
    source_dates = {bad_week_date, bad_month_date, previous_week_start}
    for index, source_date in enumerate(sorted(source_dates), start=1):
        await _pool_execute(
            """
            INSERT INTO calendar_pages (date, type, digest)
            VALUES ($1, 'day', $2)
            ON CONFLICT (date, type) DO UPDATE SET digest=EXCLUDED.digest
            """,
            source_date,
            f"GOOD_DAY_{index}",
        )

    count_before = await _pool_fetchval("SELECT COUNT(*) FROM calendar_pages")
    audited = await database.get_invalid_calendar_period_pages()
    count_after = await _pool_fetchval("SELECT COUNT(*) FROM calendar_pages")
    require(count_before == count_after, "legacy period audit mutated stored pages")
    audited_ids = {row["id"] for row in audited}
    require(
        {bad_week_id, bad_month_id, bad_type_id, premature_week_id} <= audited_ids,
        f"legacy audit missed invalid identities: {audited_ids}",
    )
    passed("T-W1-08-3 read-only audit diagnoses legacy invalid pages without mutation")
    begin("T-W1-08-4")

    injected = await database.get_calendar_for_injection(lookback_days=400)
    require(
        not any(row["type"] in {"week", "month", "fortnight"} for row in injected),
        "invalid legacy summaries entered injection or claimed coverage",
    )
    # What this guard is about is coverage: an invalid period summary must not swallow the
    # days underneath it.  Judge that on the days that came out, not on digest strings —
    # the v6.1 three-tier injection deliberately blanks `digest` for days 4-7 back so the
    # injection side falls back to `summary`, and on any Monday (CST) previous_week_start
    # IS exactly seven days back, which used to turn this guard red once a week.
    injected_days = {row["date"] for row in injected if row["type"] == "day"}
    require(
        set(source_dates) <= injected_days,
        f"invalid summaries hid their source days: {sorted(injected_days)}",
    )
    concise = {row["date"] for row in injected
               if row["type"] == "day" and not row.get("digest")}
    require(
        all((today - day).days <= 7 for day in concise),
        f"a day outside the concise window lost its digest: {sorted(concise)}",
    )
    passed("T-W1-08-4 invalid legacy summaries cannot inject or claim day coverage")
    begin("T-W1-08-5")

    for source_date in source_dates:
        require(
            await _pool_fetchval(
                "SELECT COUNT(*) FROM calendar_pages WHERE date=$1 AND type='day'", source_date
            ) == 1,
            "legacy isolation moved or deleted a source day",
        )
    passed("T-W1-08-5 legacy isolation preserves original rows for explicit rebuild")
    begin("T-W1-08-6")

    await database.save_calendar_page(
        previous_week_start.isoformat(), "week", [], digest="REBUILT_WEEK"
    )
    rebuilt = await _pool_fetchrow(
        "SELECT created_at, digest FROM calendar_pages WHERE id=$1", premature_week_id
    )
    require(
        rebuilt["created_at"].astimezone(database.TZ_CST).date() > previous_week_end
        and rebuilt["digest"] == "REBUILT_WEEK",
        "explicit regeneration did not refresh the quarantined authorship epoch",
    )
    audited_after_rebuild = await database.get_invalid_calendar_period_pages()
    require(
        premature_week_id not in {row["id"] for row in audited_after_rebuild},
        "explicit canonical rebuild did not restore period eligibility",
    )
    passed("T-W1-08-6 explicit regeneration releases premature-page quarantine")


async def test_w1_01() -> None:
    begin("T-W1-01-1")
    print("\nW1-01 project isolation and Dream permanent-memory protection")
    import importlib

    daily_digest = importlib.import_module("daily_digest")
    issues: list[str] = []

    # Dream 的输入池只能看见全局、未锁定的普通碎片。项目碎片与永久记忆都必须留在原位。
    await _truncate("memories", "calendar_pages")
    global_normal = await _seed_memory("dream-global-normal")
    project_a = await _seed_memory("dream-project-a", project_id="project-a")
    project_b = await _seed_memory("dream-project-b", project_id="project-b")
    global_locked = await _seed_memory("dream-global-locked", locked=True)
    candidate_ids = {row["id"] for row in await database.get_unprocessed_memories()}
    expected_candidates = {global_normal}
    if candidate_ids != expected_candidates:
        issues.append(
            "Dream candidates escaped scope/lock guard: "
            f"expected {sorted(expected_candidates)}, got {sorted(candidate_ids)}; "
            f"project ids={[project_a, project_b]}, locked id={global_locked}"
        )

    # 主清理候选：只能删除有日页面兜底的全局普通碎片。
    await _truncate("memories", "calendar_pages")
    old_at = StdDateTime.now(database.TZ_CST) - timedelta(days=40)
    await _pool_execute(
        "INSERT INTO calendar_pages (date, type, diary) VALUES ($1, 'day', 'safety-day')",
        old_at.date(),
    )
    cleanup_global = await _seed_memory(
        "cleanup-global", created_at=old_at, dream_processed=True
    )
    cleanup_project_a = await _seed_memory(
        "cleanup-project-a", project_id="project-a", created_at=old_at, dream_processed=True
    )
    cleanup_project_b = await _seed_memory(
        "cleanup-project-b", project_id="project-b", created_at=old_at, dream_processed=True
    )
    cleanup_locked = await _seed_memory(
        "cleanup-locked", locked=True, created_at=old_at, dream_processed=True
    )
    await daily_digest.cleanup_expired_fragments()
    remaining_cleanup = {
        row["id"] for row in await _pool_fetch("SELECT id FROM memories ORDER BY id")
    }
    expected_cleanup = {cleanup_project_a, cleanup_project_b, cleanup_locked}
    if remaining_cleanup != expected_cleanup or cleanup_global in remaining_cleanup:
        issues.append(
            "expired-fragment cleanup crossed project/lock boundary: "
            f"expected remaining {sorted(expected_cleanup)}, got {sorted(remaining_cleanup)}"
        )

    # dream_merge 的最小保留数只按全局 merge 计算；项目 merge 不能放大可删除额度。
    await _truncate("memories", "calendar_pages")
    await _upsert_config("merge_retention_days", "0")
    await _upsert_config("merge_min_keep", "2")
    global_merges = {
        await _seed_memory(
            f"merge-global-{index}",
            source="dream_merge",
            memory_type="daily_digest",
            created_at=old_at,
            dream_processed=True,
        )
        for index in range(3)
    }
    project_merges = {
        await _seed_memory(
            f"merge-project-{index}",
            project_id="project-a" if index % 2 == 0 else "project-b",
            source="dream_merge",
            memory_type="daily_digest",
            created_at=old_at,
            dream_processed=True,
        )
        for index in range(4)
    }
    await daily_digest.cleanup_expired_fragments()
    remaining_global_merges = {
        row["id"]
        for row in await _pool_fetch(
            "SELECT id FROM memories WHERE source='dream_merge' AND project_id IS NULL"
        )
    }
    remaining_project_merges = {
        row["id"]
        for row in await _pool_fetch(
            "SELECT id FROM memories WHERE source='dream_merge' AND project_id IS NOT NULL"
        )
    }
    if len(remaining_global_merges) != 2 or remaining_project_merges != project_merges:
        issues.append(
            "dream_merge retention counted or deleted project rows: "
            f"global before={sorted(global_merges)}, global after={sorted(remaining_global_merges)}, "
            f"project before={sorted(project_merges)}, project after={sorted(remaining_project_merges)}"
        )

    # 两条 30 天硬删路径都只能触碰全局普通行；项目行和永久行必须保留。
    await _truncate("memories", "calendar_pages")
    deleted_global = await _seed_memory(
        "deleted-global", memory_type="dream_deleted", created_at=old_at
    )
    deleted_project = await _seed_memory(
        "deleted-project", project_id="project-a", memory_type="dream_deleted", created_at=old_at
    )
    deleted_locked = await _seed_memory(
        "deleted-locked", locked=True, memory_type="dream_deleted", created_at=old_at
    )
    expired_at = StdDateTime.now(database.TZ_CST) - timedelta(days=31)
    invalid_global = await _seed_memory(
        "invalid-global", created_at=old_at, valid_until=expired_at
    )
    invalid_project = await _seed_memory(
        "invalid-project", project_id="project-b", created_at=old_at, valid_until=expired_at
    )
    invalid_locked = await _seed_memory(
        "invalid-locked", locked=True, created_at=old_at, valid_until=expired_at
    )
    await daily_digest.cleanup_expired_fragments()
    remaining_hard_delete = {
        row["id"] for row in await _pool_fetch("SELECT id FROM memories ORDER BY id")
    }
    expected_hard_delete = {
        deleted_project,
        deleted_locked,
        invalid_project,
        invalid_locked,
    }
    if remaining_hard_delete != expected_hard_delete:
        issues.append(
            "30-day hard delete crossed project/lock boundary: "
            f"expected remaining {sorted(expected_hard_delete)}, got {sorted(remaining_hard_delete)}; "
            f"allowed deletions={[deleted_global, invalid_global]}"
        )

    require(not issues, " | ".join(issues))
    passed("T-W1-01-1 Dream candidates are global and non-permanent")
    begin("T-W1-01-2")
    passed("T-W1-01-2 expired-fragment cleanup preserves projects and locks")
    begin("T-W1-01-3")
    passed("T-W1-01-3 dream_merge retention counts only global rows")
    begin("T-W1-01-4")
    passed("T-W1-01-4 hard-delete paths preserve projects and locks")


async def test_w2_01(client: httpx.AsyncClient) -> None:
    """W2-01 G1 granular-sync, ownership, gate, and observability guards."""
    begin("T-W2-01-1")
    expected_routes = {
        ("/sync/conversations", "POST"),
        ("/sync/conversations/{conv_id}", "PATCH"),
        ("/sync/conversations/{conv_id}/messages/{msg_id}", "PUT"),
        ("/sync/conversations/{conv_id}/messages/{msg_id}", "DELETE"),
        ("/sync/projects", "POST"),
        ("/sync/projects/{proj_id}", "PATCH"),
    }
    actual_routes = {
        (route.path, method)
        for route in app_module.app.routes
        for method in (getattr(route, "methods", None) or set())
    }
    missing = sorted(expected_routes - actual_routes)
    require(not missing, f"W2-01 granular routes missing: {missing}")
    require(
        config.CONFIG_SCHEMA.get("sync_legacy_write_enabled", (None, None))[1] == "true",
        "sync_legacy_write_enabled must exist and default to true",
    )

    await _truncate("chat_messages", "chat_conversations", "chat_projects")
    prefix = "w201-"
    proj_a, proj_b = f"{prefix}pa", f"{prefix}pb"
    conv_a, conv_b = f"{prefix}ca", f"{prefix}cb"

    # Create-only project endpoints use server timestamps and never overwrite on replay.
    response = await client.post(
        "/sync/projects",
        json={"id": proj_a, "name": "Project A", "icon": "A", "createdAt": "2000-01-01T00:00:00Z"},
    )
    require(response.status_code == 200, f"project POST failed: {response.status_code} {response.text}")
    response = await client.post("/sync/projects", json={"id": proj_a, "name": "overwritten"})
    require(response.status_code == 409, "duplicate project POST must return 409")
    project_row = await _pool_fetchrow(
        "SELECT name, icon, created_at FROM chat_projects WHERE id = $1", proj_a
    )
    require(project_row["name"] == "Project A" and project_row["icon"] == "A", "project replay overwrote data")
    require(project_row["created_at"].year >= 2026, "project POST trusted client createdAt")
    passed("T-W2-01-1 project POST is create-only and server-timed")
    begin("T-W2-01-2")

    response = await client.patch(f"/sync/projects/{proj_a}", json={"icon": "PATCHED"})
    require(response.status_code == 200, "project PATCH failed")
    response = await client.patch(f"/sync/projects/{proj_a}", json={"unknown": "x"})
    require(response.status_code == 400, "empty/unknown project PATCH must return 400")
    response = await client.patch(f"/sync/projects/{prefix}missing", json={"name": "x"})
    require(response.status_code == 404, "missing project PATCH must return 404")
    project_row = await _pool_fetchrow("SELECT name, icon FROM chat_projects WHERE id = $1", proj_a)
    require(project_row["name"] == "Project A" and project_row["icon"] == "PATCHED", "project PATCH was not partial")
    passed("T-W2-01-2 project PATCH is partial and never creates")
    begin("T-W2-01-3")

    await client.post("/sync/projects", json={"id": proj_b, "name": "Project B"})
    response = await client.post(
        "/sync/conversations",
        json={
            "id": conv_a,
            "title": "Conversation A",
            "projectId": proj_a,
            "createdAt": "2000-01-01T00:00:00Z",
            "messages": [{"id": f"{prefix}ignored", "content": "must-not-insert"}],
        },
    )
    require(response.status_code == 200 and response.json().get("warning") == "messages ignored", "conversation POST contract failed")
    response = await client.post("/sync/conversations", json={"id": conv_a, "title": "overwritten"})
    require(response.status_code == 409, "duplicate conversation POST must return 409")
    conv_row = await _pool_fetchrow(
        "SELECT title, project_id, created_at FROM chat_conversations WHERE id = $1", conv_a
    )
    require(conv_row["title"] == "Conversation A" and conv_row["project_id"] == proj_a, "conversation replay overwrote data")
    require(conv_row["created_at"].year >= 2026, "conversation POST trusted client createdAt")
    require(await _pool_fetchval("SELECT COUNT(*) FROM chat_messages WHERE conversation_id = $1", conv_a) == 0, "POST inserted messages")
    passed("T-W2-01-3 conversation POST is metadata-only, create-only, and server-timed")
    begin("T-W2-01-4")

    response = await client.patch(f"/sync/conversations/{conv_a}", json={"pinned": True})
    require(response.status_code == 200, "conversation PATCH failed")
    response = await client.patch(f"/sync/conversations/{conv_a}", json={"messages": []})
    require(response.status_code == 400, "messages-only conversation PATCH must return 400")
    response = await client.patch(f"/sync/conversations/{prefix}missing", json={"title": "x"})
    require(response.status_code == 404, "missing conversation PATCH must return 404")
    conv_row = await _pool_fetchrow("SELECT title, pinned FROM chat_conversations WHERE id = $1", conv_a)
    require(conv_row["title"] == "Conversation A" and conv_row["pinned"] is True, "conversation PATCH was not partial")
    passed("T-W2-01-4 conversation PATCH is partial and never creates")
    begin("T-W2-01-5")

    msg_id = f"{prefix}message"
    message_url = f"/sync/conversations/{conv_a}/messages/{msg_id}"
    response = await client.put(message_url, json={"id": "body-id-ignored", "role": "user", "content": "v1", "sortOrder": 7})
    require(response.status_code == 200, "single-message insert failed")
    before_touch = await _pool_fetchval("SELECT updated_at FROM chat_conversations WHERE id = $1", conv_a)
    await asyncio.sleep(0.01)
    response = await client.put(message_url, json={"role": "assistant", "content": "v2"})
    require(response.status_code == 200, "same-ID message replay failed")
    message_row = await _pool_fetchrow(
        "SELECT id, conversation_id, role, content, sort_order FROM chat_messages WHERE id = $1", msg_id
    )
    after_touch = await _pool_fetchval("SELECT updated_at FROM chat_conversations WHERE id = $1", conv_a)
    require(message_row["id"] == msg_id and message_row["conversation_id"] == conv_a, "URL IDs were not authoritative")
    require(message_row["role"] == "assistant" and message_row["content"] == "v2", "message replay did not update snapshot")
    require(message_row["sort_order"] == 7 and after_touch > before_touch, "sort order/timestamp replay contract failed")
    require(await _pool_fetchval("SELECT COUNT(*) FROM chat_messages WHERE id = $1", msg_id) == 1, "message replay created duplicates")
    passed("T-W2-01-5 same message ID replay is idempotent and URL-authoritative")
    begin("T-W2-01-6")

    await client.post("/sync/conversations", json={"id": conv_b, "title": "Conversation B", "projectId": proj_b})
    original = dict(await _pool_fetchrow("SELECT * FROM chat_messages WHERE id = $1", msg_id))
    response = await client.put(
        f"/sync/conversations/{conv_b}/messages/{msg_id}",
        json={"role": "assistant", "content": "forged-cross-project"},
    )
    require(response.status_code == 409, "cross-project/cross-conversation message forgery must return 409")
    require(dict(await _pool_fetchrow("SELECT * FROM chat_messages WHERE id = $1", msg_id)) == original, "409 changed original message")
    passed("T-W2-01-6 cross-conversation and cross-project message forgery is rejected")
    begin("T-W2-01-7")

    concurrent_id = f"{prefix}concurrent"
    responses = await asyncio.gather(
        client.put(f"/sync/conversations/{conv_a}/messages/{concurrent_id}", json={"content": "from-a"}),
        client.put(f"/sync/conversations/{conv_b}/messages/{concurrent_id}", json={"content": "from-b"}),
    )
    require(sorted(r.status_code for r in responses) == [200, 409], "concurrent cross-owner writes must yield one 200 and one 409")
    winner = conv_a if responses[0].status_code == 200 else conv_b
    require(await _pool_fetchval("SELECT conversation_id FROM chat_messages WHERE id = $1", concurrent_id) == winner, "concurrent winner ownership changed")
    passed("T-W2-01-7 concurrent same-ID cross-owner writes have exactly one winner")
    begin("T-W2-01-8")

    # W2-04 起单消息删除还回报镜像清账本的结果；"deleted" 仍然只说这条消息有没有被删掉。
    response = await client.delete(f"/sync/conversations/{conv_b}/messages/{msg_id}")
    require(response.status_code == 200 and response.json()["deleted"] is False, "wrong-owner delete was not rejected")
    response = await client.delete(message_url)
    require(response.status_code == 200 and response.json()["deleted"] is True, "correct-owner delete failed")
    response = await client.delete(message_url)
    require(response.status_code == 200 and response.json()["deleted"] is False, "repeat delete was not idempotent")
    passed("T-W2-01-8 single-message delete is owner-scoped and idempotent")
    begin("T-W2-01-9")

    atomic_conv, atomic_msg = f"{prefix}atomic-conv", f"{prefix}atomic-msg"
    await client.post("/sync/conversations", json={"id": atomic_conv, "title": "atomic"})
    await _pool_execute(
        """
        CREATE OR REPLACE FUNCTION w201_fail_parent_touch() RETURNS trigger AS $fn$
        BEGIN
            IF NEW.id = 'w201-atomic-conv' THEN RAISE EXCEPTION 'W2-01 injected parent-touch failure'; END IF;
            RETURN NEW;
        END; $fn$ LANGUAGE plpgsql
        """
    )
    await _pool_execute(
        "CREATE TRIGGER w201_fail_parent_touch_trg BEFORE UPDATE ON chat_conversations "
        "FOR EACH ROW EXECUTE FUNCTION w201_fail_parent_touch()"
    )
    try:
        response = await client.put(
            f"/sync/conversations/{atomic_conv}/messages/{atomic_msg}", json={"content": "must-roll-back"}
        )
        require(response.status_code == 500, "injected transaction failure must surface as 500")
        require(
            not await _pool_fetchval("SELECT EXISTS(SELECT 1 FROM chat_messages WHERE id = $1)", atomic_msg),
            "message half-state survived parent-touch failure",
        )
    finally:
        await _pool_execute("DROP TRIGGER IF EXISTS w201_fail_parent_touch_trg ON chat_conversations")
        await _pool_execute("DROP FUNCTION IF EXISTS w201_fail_parent_touch()")
    passed("T-W2-01-9 message write and parent timestamp are one transaction")
    begin("T-W2-01-10")

    legacy_conv, legacy_proj = f"{prefix}legacy-conv", f"{prefix}legacy-proj"
    sentinel = "W2_01_PAYLOAD_MUST_STAY_PRIVATE"
    gate_key = "sync_legacy_write_enabled"
    gate_had_row = await _pool_fetchval("SELECT EXISTS(SELECT 1 FROM gateway_config WHERE key = $1)", gate_key)
    gate_previous = await _config_row(gate_key)
    try:
        require(await config.get_config_bool(gate_key, True) is True, "legacy gate is not open by default")
        capture = io.StringIO()
        with redirect_stdout(capture):
            response_conv_open = await client.put(
                f"/sync/conversations/{legacy_conv}",
                json={"title": sentinel, "messages": [{"id": f"{prefix}legacy-msg", "content": sentinel}]},
            )
            response_proj_open = await client.put(
                f"/sync/projects/{legacy_proj}", json={"name": sentinel, "description": sentinel}
            )
        require(response_conv_open.status_code == 200 and response_proj_open.status_code == 200, "default-open legacy PUT failed")
        require(await _pool_fetchval("SELECT content FROM chat_messages WHERE id = $1", f"{prefix}legacy-msg") == sentinel, "old conversation payload broke")
        passed("T-W2-01-10 default-open legacy PUTs preserve old-client payloads")
        begin("T-W2-01-11")

        await _upsert_config(gate_key, "false")
        blocked_capture = io.StringIO()
        with redirect_stdout(blocked_capture):
            response_conv_closed = await client.put(f"/sync/conversations/{legacy_conv}", json={"title": sentinel})
            response_proj_closed = await client.put(f"/sync/projects/{legacy_proj}", json={"name": sentinel})
        require(response_conv_closed.status_code == 410 and response_proj_closed.status_code == 410, "closed gate did not retire both legacy PUTs")
        import_response = await client.post("/sync/import", json={"conversations": [], "projects": []})
        require(import_response.status_code == 200 and import_response.json().get("status") == "ok", "/sync/import was incorrectly gated")
        fresh_response = await client.post("/sync/projects", json={"id": f"{prefix}gate-fresh", "name": "fresh"})
        require(fresh_response.status_code == 200, "new granular endpoint was incorrectly gated")
        passed("T-W2-01-11 closed gate affects only two legacy PUTs; import stays W2-02")
        begin("T-W2-01-12")

        events = capture.getvalue() + blocked_capture.getvalue()
        expected_events = {
            "event=sync_legacy_write endpoint=conversation_put outcome=allowed increment=1",
            "event=sync_legacy_write endpoint=project_put outcome=allowed increment=1",
            "event=sync_legacy_write endpoint=conversation_put outcome=blocked increment=1",
            "event=sync_legacy_write endpoint=project_put outcome=blocked increment=1",
        }
        actual_events = {line.strip() for line in events.splitlines() if line.startswith("event=sync_legacy_write ")}
        require(actual_events == expected_events, f"legacy counter events mismatch: {sorted(actual_events)}")
        require(sentinel not in events and legacy_conv not in events and legacy_proj not in events, "legacy observability leaked payload or entity IDs")
        passed("T-W2-01-12 legacy structured count events contain no payload or entity IDs")
    finally:
        if gate_had_row:
            await _upsert_config(gate_key, gate_previous)
        else:
            await _pool_execute("DELETE FROM gateway_config WHERE key = $1", gate_key)

    malformed = await client.post("/sync/conversations", content=b"[1,2,3]", headers={"content-type": "application/json"})
    require(malformed.status_code == 400, "new JSON-object endpoint accepted an array body")


# ---------------------------------------------------------------------------
# W2-02 | G1.1 message identity fields and atomic import
# ---------------------------------------------------------------------------

_MESSAGE_CONTENT_COLUMNS = (
    "role", "content", "time", "model", "streaming", "error",
    "token_info", "thinking", "status_events", "tool_events",
    "memory_result", "memory_event", "handoff_info", "web_search_results",
    "versions", "version_index", "images", "attachments", "usage", "summary",
    "dream_event", "turn_key",
)


async def _install_fail_trigger(table: str, name: str, column: str, match: str, message: str) -> None:
    """Raise a server-side exception for one specific row, to prove transaction edges."""
    await _pool_execute(
        f"""
        CREATE OR REPLACE FUNCTION {name}() RETURNS trigger AS $fn$
        BEGIN
            IF NEW.{column} = '{match}' THEN RAISE EXCEPTION '{message}'; END IF;
            RETURN NEW;
        END; $fn$ LANGUAGE plpgsql
        """
    )
    await _pool_execute(f"DROP TRIGGER IF EXISTS {name}_trg ON {table}")
    await _pool_execute(
        f"CREATE TRIGGER {name}_trg BEFORE INSERT OR UPDATE ON {table} "
        f"FOR EACH ROW EXECUTE FUNCTION {name}()"
    )


async def _drop_fail_trigger(table: str, name: str) -> None:
    await _pool_execute(f"DROP TRIGGER IF EXISTS {name}_trg ON {table}")
    await _pool_execute(f"DROP FUNCTION IF EXISTS {name}()")


async def test_w2_02(client: httpx.AsyncClient) -> None:
    """W2-02 G1.1 message identity fields, atomic import, and receipt guards."""
    begin("T-W2-02-1")
    prefix = "w202-"

    # ---- schema: additive, nullable, no default, no index -------------------
    schema_rows = {
        row["column_name"]: row
        for row in await _pool_fetch(
            """
            SELECT column_name, data_type, is_nullable, column_default
            FROM information_schema.columns
            WHERE table_name = 'chat_messages' AND column_name = ANY($1::text[])
            """,
            ["dream_event", "turn_key"],
        )
    }
    missing_cols = sorted({"dream_event", "turn_key"} - set(schema_rows))
    require(not missing_cols, f"W2-02 chat_messages columns missing: {missing_cols}")
    require(schema_rows["dream_event"]["data_type"] == "jsonb", "dream_event must be jsonb")
    require(schema_rows["turn_key"]["data_type"] == "text", "turn_key must be text")
    for col in ("dream_event", "turn_key"):
        require(schema_rows[col]["is_nullable"] == "YES", f"{col} must be nullable")
        require(schema_rows[col]["column_default"] is None, f"{col} must have no default")
    indexed = await _pool_fetchval(
        """
        SELECT COUNT(*) FROM pg_indexes
        WHERE tablename = 'chat_messages'
          AND (indexdef LIKE '%dream_event%' OR indexdef LIKE '%turn_key%')
        """
    )
    require(indexed == 0, "W2-02 columns must not be indexed in this ticket")
    passed("T-W2-02-1 dream_event/turn_key are nullable, default-free, unindexed")
    begin("T-W2-02-2")

    # init_tables() already ran twice in run_suite; re-running here proves the new
    # migration block is still idempotent after the columns exist.
    await database.init_tables()
    recheck = await _pool_fetchval(
        """
        SELECT COUNT(*) FROM information_schema.columns
        WHERE table_name = 'chat_messages' AND column_name = ANY($1::text[])
        """,
        ["dream_event", "turn_key"],
    )
    require(recheck == 2, "repeat init_tables() disturbed the W2-02 columns")
    passed("T-W2-02-2 repeat init_tables() is idempotent for the new columns")
    begin("T-W2-02-3")

    # ---- legacy database upgrade path --------------------------------------
    await _truncate("chat_messages", "chat_conversations", "chat_projects")
    legacy_conv, legacy_msg = f"{prefix}old-conv", f"{prefix}old-msg"
    await _pool_execute("ALTER TABLE chat_messages DROP COLUMN IF EXISTS dream_event")
    await _pool_execute("ALTER TABLE chat_messages DROP COLUMN IF EXISTS turn_key")
    await _pool_execute(
        "INSERT INTO chat_conversations (id, title) VALUES ($1, $2)", legacy_conv, "legacy"
    )
    await _pool_execute(
        "INSERT INTO chat_messages (id, conversation_id, role, content) VALUES ($1, $2, $3, $4)",
        legacy_msg, legacy_conv, "user", "legacy-body",
    )
    await database.init_tables()
    upgraded = await _pool_fetchrow(
        "SELECT content, dream_event, turn_key FROM chat_messages WHERE id = $1", legacy_msg
    )
    require(upgraded is not None, "legacy row vanished during migration")
    require(upgraded["content"] == "legacy-body", "migration damaged existing message content")
    require(upgraded["dream_event"] is None and upgraded["turn_key"] is None,
            "existing rows must backfill to NULL, never to a synthesized value")
    passed("T-W2-02-3 old databases upgrade in place with NULL backfill")
    begin("T-W2-02-4")

    # ---- field assembly: both channels, both key styles ---------------------
    await _truncate("chat_messages", "chat_conversations", "chat_projects")
    imp_conv, imp_msg_camel, imp_msg_snake = f"{prefix}imp-c", f"{prefix}imp-m1", f"{prefix}imp-m2"
    response = await client.post(
        "/sync/import",
        json={
            "conversations": [{
                "id": imp_conv, "title": "import",
                "messages": [
                    {"id": imp_msg_camel, "role": "user", "content": "a",
                     "dreamEvent": {"stage": "camel"}, "turnKey": "tk-camel"},
                    {"id": imp_msg_snake, "role": "assistant", "content": "b",
                     "dream_event": {"stage": "snake"}, "turn_key": "tk-snake"},
                ],
            }],
            "projects": [],
        },
    )
    require(response.status_code == 200, f"import failed: {response.status_code} {response.text}")
    camel_row = await _pool_fetchrow(
        "SELECT dream_event, turn_key FROM chat_messages WHERE id = $1", imp_msg_camel
    )
    snake_row = await _pool_fetchrow(
        "SELECT dream_event, turn_key FROM chat_messages WHERE id = $1", imp_msg_snake
    )
    require(json.loads(camel_row["dream_event"])["stage"] == "camel" and camel_row["turn_key"] == "tk-camel",
            "import dropped camelCase dreamEvent/turnKey")
    require(json.loads(snake_row["dream_event"])["stage"] == "snake" and snake_row["turn_key"] == "tk-snake",
            "import dropped snake_case dream_event/turn_key")
    passed("T-W2-02-4 import writes the new fields in both key styles")
    begin("T-W2-02-5")

    gran_conv, gran_msg = f"{prefix}gran-c", f"{prefix}gran-m"
    await client.post("/sync/conversations", json={"id": gran_conv, "title": "granular"})
    response = await client.put(
        f"/sync/conversations/{gran_conv}/messages/{gran_msg}",
        json={"role": "user", "content": "a", "dreamEvent": {"stage": "camel"}, "turnKey": "tk-camel"},
    )
    require(response.status_code == 200, "granular upsert with new fields failed")
    gran_row = await _pool_fetchrow(
        "SELECT dream_event, turn_key FROM chat_messages WHERE id = $1", gran_msg
    )
    require(json.loads(gran_row["dream_event"])["stage"] == "camel" and gran_row["turn_key"] == "tk-camel",
            "granular upsert dropped the new fields")
    passed("T-W2-02-5 granular upsert writes the new fields")
    begin("T-W2-02-6")

    # Same payload through both channels must land byte-identical on every content column.
    both_conv, both_msg = f"{prefix}both-c", f"{prefix}both-m"
    shared_payload = {
        "role": "assistant", "content": "shared-body", "model": "m-1",
        "thinking": "t", "summary": "s", "versionIndex": 3,
        "tokenInfo": {"in": 1}, "statusEvents": [{"e": 1}], "toolEvents": [{"t": 1}],
        "memoryResult": {"m": 1}, "memoryEvent": {"me": 1}, "handoffInfo": {"h": 1},
        "webSearchResults": [{"w": 1}], "versions": [{"v": 1}], "images": [{"i": 1}],
        "attachments": [{"a": 1}], "usage": {"u": 1},
        "dreamEvent": {"d": 1}, "turnKey": "tk-shared", "error": True,
        "time": "2026-05-05T05:05:05Z",
    }
    await client.post("/sync/import", json={
        "conversations": [{"id": both_conv, "title": "both",
                           "messages": [dict(shared_payload, id=both_msg)]}],
        "projects": [],
    })
    import_cols = await _pool_fetchrow(
        f"SELECT {', '.join(_MESSAGE_CONTENT_COLUMNS)} FROM chat_messages WHERE id = $1", both_msg
    )
    await _pool_execute("DELETE FROM chat_messages WHERE id = $1", both_msg)
    response = await client.put(
        f"/sync/conversations/{both_conv}/messages/{both_msg}", json=dict(shared_payload)
    )
    require(response.status_code == 200, "granular upsert of the shared payload failed")
    granular_cols = await _pool_fetchrow(
        f"SELECT {', '.join(_MESSAGE_CONTENT_COLUMNS)} FROM chat_messages WHERE id = $1", both_msg
    )
    divergent = [c for c in _MESSAGE_CONTENT_COLUMNS if import_cols[c] != granular_cols[c]]
    require(not divergent, f"import and granular channels diverged on: {divergent}")
    passed("T-W2-02-6 both write channels assemble all 22 content columns identically")
    begin("T-W2-02-7")

    # ---- old-client compatibility: missing fields fall back to NULL ---------
    await client.put(
        f"/sync/conversations/{gran_conv}/messages/{gran_msg}",
        json={"role": "user", "content": "refilled", "dreamEvent": {"x": 1}, "turnKey": "tk-x"},
    )
    response = await client.put(
        f"/sync/conversations/{gran_conv}/messages/{gran_msg}",
        json={"role": "user", "content": "old-client"},
    )
    require(response.status_code == 200, "old-client payload without the new fields was rejected")
    stale = await _pool_fetchrow(
        "SELECT dream_event, turn_key, content FROM chat_messages WHERE id = $1", gran_msg
    )
    require(stale["content"] == "old-client", "full-snapshot semantics broke for content")
    require(stale["dream_event"] is None and stale["turn_key"] is None,
            "old payload must clear the new fields, not retain stale values")
    old_import_conv, old_import_msg = f"{prefix}oldimp-c", f"{prefix}oldimp-m"
    await client.post("/sync/import", json={
        "conversations": [{"id": old_import_conv, "title": "old",
                           "messages": [{"id": old_import_msg, "role": "user", "content": "x"}]}],
        "projects": [],
    })
    old_row = await _pool_fetchrow(
        "SELECT dream_event, turn_key FROM chat_messages WHERE id = $1", old_import_msg
    )
    require(old_row["dream_event"] is None and old_row["turn_key"] is None,
            "old import payload must write NULL for the new fields")
    passed("T-W2-02-7 payloads lacking the new fields write NULL on both channels")
    begin("T-W2-02-8")

    # ---- import atomicity: no shell conversations ---------------------------
    await _truncate("chat_messages", "chat_conversations", "chat_projects")
    fail_conv, ok_conv = f"{prefix}fail-c", f"{prefix}ok-c"
    await _install_fail_trigger(
        "chat_messages", "w202_fail_msg", "conversation_id", fail_conv,
        "W2-02 injected message failure",
    )
    try:
        response = await client.post("/sync/import", json={
            "conversations": [
                {"id": fail_conv, "title": "doomed",
                 "messages": [{"id": f"{prefix}fail-m", "role": "user", "content": "x"}]},
                {"id": ok_conv, "title": "healthy",
                 "messages": [{"id": f"{prefix}ok-m", "role": "user", "content": "y"}]},
            ],
            "projects": [],
        })
        require(response.status_code == 200, "import must stay 200 for per-entity failures")
        body = response.json()
        require(
            not await _pool_fetchval("SELECT EXISTS(SELECT 1 FROM chat_conversations WHERE id = $1)", fail_conv),
            "metadata survived a failed message write: half-imported shell conversation",
        )
        require(body["counts"]["conversations"]["failed"] == 1, "failed conversation was not counted as failed")
        require([d["code"] for d in body["error_details"]] == ["write_failed"],
                f"message-write failure code must be write_failed: {[d.get('code') for d in body['error_details']]}")
        require(fail_conv not in body["imported_conversation_ids"], "failed conversation entered the success IDs")
        require(
            await _pool_fetchval("SELECT EXISTS(SELECT 1 FROM chat_messages WHERE conversation_id = $1)", ok_conv),
            "a sibling failure blocked a healthy conversation",
        )
        require(ok_conv in body["imported_conversation_ids"], "healthy conversation missing from success IDs")
        passed("T-W2-02-8 message failure rolls back its conversation and spares siblings")
        begin("T-W2-02-9")
    finally:
        await _drop_fail_trigger("chat_messages", "w202_fail_msg")

    # Update path: metadata must not be overwritten when the message write fails.
    await _truncate("chat_messages", "chat_conversations", "chat_projects")
    upd_conv, upd_msg = f"{prefix}upd-c", f"{prefix}upd-m"
    await client.post("/sync/import", json={
        "conversations": [{"id": upd_conv, "title": "original-title", "model": "original-model",
                           "messages": [{"id": upd_msg, "role": "user", "content": "original-body"}]}],
        "projects": [],
    })
    await _install_fail_trigger(
        "chat_messages", "w202_fail_upd", "conversation_id", upd_conv,
        "W2-02 injected update failure",
    )
    try:
        await client.post("/sync/import", json={
            "conversations": [{"id": upd_conv, "title": "NEW-title", "model": "NEW-model",
                               "messages": [{"id": f"{prefix}upd-m2", "role": "user", "content": "NEW-body"}]}],
            "projects": [],
        })
        meta = await _pool_fetchrow("SELECT title, model FROM chat_conversations WHERE id = $1", upd_conv)
        require(meta["title"] == "original-title" and meta["model"] == "original-model",
                "conversation metadata was overwritten while its messages rolled back")
        body_row = await _pool_fetchrow("SELECT content FROM chat_messages WHERE id = $1", upd_msg)
        require(body_row is not None and body_row["content"] == "original-body",
                "original messages were lost to a failed update")
        passed("T-W2-02-9 failed update leaves metadata and messages on the same old version")
        begin("T-W2-02-10")
    finally:
        await _drop_fail_trigger("chat_messages", "w202_fail_upd")

    # ---- per-entity isolation: project / metadata / message failures --------
    await _truncate("chat_messages", "chat_conversations", "chat_projects")
    bad_proj, good_proj = f"{prefix}bad-p", f"{prefix}good-p"
    await _install_fail_trigger("chat_projects", "w202_fail_proj", "id", bad_proj,
                                "W2-02 injected project failure")
    try:
        response = await client.post("/sync/import", json={
            "conversations": [{"id": f"{prefix}iso-c", "title": "iso", "messages": []}],
            "projects": [{"id": bad_proj, "name": "doomed"}, {"id": good_proj, "name": "healthy"}],
        })
        body = response.json()
        require(not await _pool_fetchval("SELECT EXISTS(SELECT 1 FROM chat_projects WHERE id = $1)", bad_proj),
                "failed project left a half state")
        require(await _pool_fetchval("SELECT EXISTS(SELECT 1 FROM chat_projects WHERE id = $1)", good_proj),
                "a failed project blocked a healthy sibling project")
        require(await _pool_fetchval("SELECT EXISTS(SELECT 1 FROM chat_conversations WHERE id = $1)", f"{prefix}iso-c"),
                "a failed project blocked conversation import")
        require(body["counts"]["projects"] == {"success": 1, "rejected": 0, "failed": 1},
                f"project counts wrong: {body['counts']['projects']}")
        require([d["code"] for d in body["error_details"]] == ["write_failed"],
                f"project failure code must be write_failed: {[d.get('code') for d in body['error_details']]}")
        require(body["imported_project_ids"] == [good_proj], "project success IDs include a failed entity")
        passed("T-W2-02-10 project write failure is isolated to that project")
        begin("T-W2-02-11")
    finally:
        await _drop_fail_trigger("chat_projects", "w202_fail_proj")

    await _truncate("chat_messages", "chat_conversations", "chat_projects")
    meta_fail_conv = f"{prefix}metafail-c"
    await _install_fail_trigger("chat_conversations", "w202_fail_meta", "id", meta_fail_conv,
                                "W2-02 injected metadata failure")
    try:
        response = await client.post("/sync/import", json={
            "conversations": [
                {"id": meta_fail_conv, "title": "doomed",
                 "messages": [{"id": f"{prefix}metafail-m", "role": "user", "content": "x"}]},
                {"id": f"{prefix}metaok-c", "title": "healthy", "messages": []},
            ],
            "projects": [{"id": f"{prefix}metaok-p", "name": "healthy"}],
        })
        body = response.json()
        require(not await _pool_fetchval("SELECT EXISTS(SELECT 1 FROM chat_conversations WHERE id = $1)", meta_fail_conv),
                "failed metadata write left a conversation row")
        require(not await _pool_fetchval("SELECT EXISTS(SELECT 1 FROM chat_messages WHERE conversation_id = $1)", meta_fail_conv),
                "messages survived a failed metadata write")
        require(await _pool_fetchval("SELECT EXISTS(SELECT 1 FROM chat_conversations WHERE id = $1)", f"{prefix}metaok-c"),
                "a failed conversation blocked a healthy sibling")
        require(await _pool_fetchval("SELECT EXISTS(SELECT 1 FROM chat_projects WHERE id = $1)", f"{prefix}metaok-p"),
                "a failed conversation blocked project import")
        require(body["counts"]["conversations"]["failed"] == 1, "metadata failure was not counted")
        require([d["code"] for d in body["error_details"]] == ["write_failed"],
                f"metadata failure code must be write_failed: {[d.get('code') for d in body['error_details']]}")
        passed("T-W2-02-11 metadata write failure is isolated and leaves no messages")
        begin("T-W2-02-12")
    finally:
        await _drop_fail_trigger("chat_conversations", "w202_fail_meta")

    # ---- structured receipt and reconciliation ------------------------------
    await _truncate("chat_messages", "chat_conversations", "chat_projects")
    response = await client.post("/sync/import", json={
        "conversations": [
            {"id": f"{prefix}r1", "title": "r1", "messages": [
                {"id": f"{prefix}r1m1", "role": "user", "content": "a"},
                {"id": f"{prefix}r1m2", "role": "assistant", "content": "b"},
            ]},
            {"id": f"{prefix}r2", "title": "r2", "messages": []},
            {"title": "no id at all", "messages": []},
        ],
        "projects": [{"id": f"{prefix}rp1", "name": "p1"}],
    })
    require(response.status_code == 200, "receipt import failed")
    body = response.json()
    for legacy_key in ("conversations", "messages", "projects", "errors",
                       "imported_conversation_ids", "imported_project_ids", "error_details"):
        require(legacy_key in body, f"receipt dropped the legacy key {legacy_key}")
    require(body["conversations"] == body["counts"]["conversations"]["success"],
            "legacy conversation count != counts.conversations.success")
    require(body["projects"] == body["counts"]["projects"]["success"],
            "legacy project count != counts.projects.success")
    require(body["messages"] == body["counts"]["messages"]["success"],
            "legacy message count != counts.messages.success")
    require(body["conversations"] == len(body["imported_conversation_ids"]),
            "conversation success count != committed ID array length")
    require(body["projects"] == len(body["imported_project_ids"]),
            "project success count != committed ID array length")
    require(body["counts"]["conversations"]["rejected"] == 1, "id-less conversation was not rejected")
    require(len(body["rejected_details"]) == 1 and body["rejected_details"][0]["code"] == "missing_id",
            f"rejected_details wrong: {body.get('rejected_details')}")
    require(body["messages"] == 2, "message success count did not match committed rows")
    passed("T-W2-02-12 receipt keeps legacy keys and reconciles against committed rows")
    begin("T-W2-02-13")

    # ---- input precheck: top-level 400, per-entity rejected -----------------
    for bad_body in ([1, 2, 3], {"conversations": "nope"}, {"projects": {"a": 1}}):
        response = await client.post("/sync/import", json=bad_body)
        require(response.status_code == 400,
                f"malformed top-level import body was not 400: {bad_body!r} -> {response.status_code}")
    passed("T-W2-02-13 malformed top-level import bodies return 400")
    begin("T-W2-02-14")

    await _truncate("chat_messages", "chat_conversations", "chat_projects")
    dup_conv, dup_proj = f"{prefix}dup-c", f"{prefix}dup-p"
    fine_conv, fine_proj = f"{prefix}fine-c", f"{prefix}fine-p"
    response = await client.post("/sync/import", json={
        "conversations": [
            "not-a-dict",
            {"title": "missing id"},
            {"id": dup_conv, "title": "first", "messages": []},
            {"id": dup_conv, "title": "second", "messages": []},
            {"id": f"{prefix}badmsgs", "title": "bad messages", "messages": "nope"},
            {"id": f"{prefix}badmsgitem", "title": "bad message item", "messages": ["x"]},
            {"id": fine_conv, "title": "healthy", "messages": []},
        ],
        "projects": [
            "not-a-dict",
            {"name": "missing id"},
            {"id": dup_proj, "name": "p-first"},
            {"id": dup_proj, "name": "p-second"},
            {"id": fine_proj, "name": "healthy"},
        ],
    })
    require(response.status_code == 200, "per-entity rejects must not fail the whole batch")
    body = response.json()
    codes = [d["code"] for d in body["rejected_details"]]
    for expected in ("invalid_item", "missing_id", "duplicate_id", "invalid_messages", "invalid_message_item"):
        require(expected in codes, f"reject code {expected} missing from {codes}")
    # 重复实体 ID：每一份副本都必须自己进 rejected，先到者不得静默胜出
    conv_dups = [d for d in body["rejected_details"]
                 if d["type"] == "conversation" and d["code"] == "duplicate_id"]
    proj_dups = [d for d in body["rejected_details"]
                 if d["type"] == "project" and d["code"] == "duplicate_id"]
    require(len(conv_dups) == 2, f"both duplicate conversation copies must be rejected, got {len(conv_dups)}")
    require(len(proj_dups) == 2, f"both duplicate project copies must be rejected, got {len(proj_dups)}")
    require(body["counts"]["conversations"]["rejected"] == 6,
            f"conversation rejected count wrong: {body['counts']['conversations']}")
    require(body["counts"]["projects"]["rejected"] == 4,
            f"project rejected count wrong: {body['counts']['projects']}")
    require(body["counts"]["conversations"]["success"] == 1, "the one valid conversation did not import")
    require(body["counts"]["projects"]["success"] == 1, "the one valid project did not import")
    require(body["imported_conversation_ids"] == [fine_conv],
            f"conversation success IDs wrong: {body['imported_conversation_ids']}")
    require(body["imported_project_ids"] == [fine_proj],
            f"project success IDs wrong: {body['imported_project_ids']}")
    require(not await _pool_fetchval("SELECT EXISTS(SELECT 1 FROM chat_conversations WHERE id = $1)", dup_conv),
            "a duplicated conversation id reached the database")
    require(not await _pool_fetchval("SELECT EXISTS(SELECT 1 FROM chat_projects WHERE id = $1)", dup_proj),
            "a duplicated project id reached the database")
    require(not await _pool_fetchval("SELECT EXISTS(SELECT 1 FROM chat_conversations WHERE id = '')"),
            "an id-less conversation was silently written with an empty id")
    require(body["counts"]["conversations"]["failed"] == 0 and body["counts"]["projects"]["failed"] == 0,
            "rejects must not be counted as failures")
    passed("T-W2-02-14 duplicate entity IDs reject every copy and never reach the database")
    begin("T-W2-02-15")

    # ---- message semantics: absent / empty / shorter array ------------------
    await _truncate("chat_messages", "chat_conversations", "chat_projects")
    sem_conv = f"{prefix}sem-c"
    await client.post("/sync/import", json={
        "conversations": [{"id": sem_conv, "title": "v1", "messages": [
            {"id": f"{prefix}sem-m1", "role": "user", "content": "1"},
            {"id": f"{prefix}sem-m2", "role": "assistant", "content": "2"},
            {"id": f"{prefix}sem-m3", "role": "user", "content": "3"},
        ]}],
        "projects": [],
    })
    require(await _pool_fetchval("SELECT COUNT(*) FROM chat_messages WHERE conversation_id = $1", sem_conv) == 3,
            "seed import did not write three messages")

    response = await client.post("/sync/import", json={
        "conversations": [{"id": sem_conv, "title": "v2-metadata-only"}], "projects": [],
    })
    require(response.status_code == 200, "metadata-only import failed")
    require(await _pool_fetchval("SELECT COUNT(*) FROM chat_messages WHERE conversation_id = $1", sem_conv) == 3,
            "absent messages key must preserve existing messages")
    require(await _pool_fetchval("SELECT title FROM chat_conversations WHERE id = $1", sem_conv) == "v2-metadata-only",
            "metadata-only import did not update metadata")
    require(response.json()["counts"]["messages"]["success"] == 0,
            "metadata-only import must not claim message writes")

    await client.post("/sync/import", json={
        "conversations": [{"id": sem_conv, "title": "v3", "messages": [
            {"id": f"{prefix}sem-m1", "role": "user", "content": "1-kept"},
        ]}],
        "projects": [],
    })
    remaining = await _pool_fetch(
        "SELECT id FROM chat_messages WHERE conversation_id = $1 ORDER BY id", sem_conv
    )
    require([r["id"] for r in remaining] == [f"{prefix}sem-m1"],
            "a shorter array must replace the set and delete the difference")

    response = await client.post("/sync/import", json={
        "conversations": [{"id": sem_conv, "title": "v4", "messages": []}], "projects": [],
    })
    require(response.status_code == 200, "explicit empty-array import failed")
    require(await _pool_fetchval("SELECT COUNT(*) FROM chat_messages WHERE conversation_id = $1", sem_conv) == 0,
            "explicit empty array must clear the conversation")
    passed("T-W2-02-15 absent / empty / shorter message arrays have distinct semantics")
    begin("T-W2-02-16")

    # ---- error safety: no sentinel leaks anywhere ---------------------------
    await _truncate("chat_messages", "chat_conversations", "chat_projects")
    sentinel = f"W2_02_SECRET_{uuid.uuid4().hex}"
    leak_conv = f"{prefix}leak-c"
    await _install_fail_trigger("chat_messages", "w202_leak", "conversation_id", leak_conv, sentinel)
    try:
        capture = io.StringIO()
        with redirect_stdout(capture):
            response = await client.post("/sync/import", json={
                "conversations": [{"id": leak_conv, "title": "leaky",
                                   "messages": [{"id": f"{prefix}leak-m", "role": "user", "content": "x"}]}],
                "projects": [],
            })
        raw = response.text
        body = response.json()
        require(sentinel not in raw, "database error text leaked into the import HTTP response")
        require(all(sentinel not in str(e) for e in body["errors"]), "sentinel leaked into errors[]")
        require(all(sentinel not in str(d.get("error", "")) for d in body["error_details"]),
                "sentinel leaked into error_details[].error")
        require(sentinel not in capture.getvalue(), "sentinel leaked into structured logs")
        require(body["error_details"] and body["error_details"][0].get("code"),
                "error_details must carry a controlled code")
        require(body["error_details"][0]["id"] == leak_conv,
                "error_details must still name the entity for reconciliation")
        passed("T-W2-02-16 database error text never reaches responses or logs")
        begin("T-W2-02-17")
    finally:
        await _drop_fail_trigger("chat_messages", "w202_leak")

    # ---- frozen rule: no 'delete latest assistant message' inference --------
    # Scope note: this guard covers the chat_messages sync channel only.  The
    # conversations event-ledger helper delete_latest_assistant_message() is a
    # known W2-07 debt and is deliberately out of this guard's reach.
    source = (ROOT / "database.py").read_text(encoding="utf-8")
    # 只在 Python 字符串定界符（"）处收尾，SQL 里的单引号常量照收——否则带常量的语句
    # 只能被看到前半截，ORDER BY / LIMIT 躲在常量后面就查不出来了。
    deletes = re.findall(r"DELETE FROM chat_messages[^\"]*", source)
    require(deletes, "expected at least one chat_messages delete statement to audit")
    for statement in deletes:
        flat = " ".join(statement.split())
        require("WHERE" in flat, f"unconditional chat_messages delete: {flat}")
        require("ORDER BY" not in flat and "LIMIT" not in flat,
                f"chat_messages delete infers rows by ordering: {flat}")
        require("role" not in flat.lower(),
                f"chat_messages delete branches on role: {flat}")
    passed("T-W2-02-17 chat_messages deletes stay deterministic, never role/order inferred")
    begin("T-W2-02-18")

    # ---- per-column landing against an independent expectation table -------
    # Channel-vs-channel comparison (T-W2-02-6) cannot catch a shift that both
    # channels share, because they assemble through the same function.  These
    # expectations are written by hand here and never derived from production code.
    await _truncate("chat_messages", "chat_conversations", "chat_projects")
    col_conv, col_msg = f"{prefix}col-c", f"{prefix}col-m"
    await client.post("/sync/conversations", json={"id": col_conv, "title": "columns"})
    response = await client.put(f"/sync/conversations/{col_conv}/messages/{col_msg}", json={
        "role": "assistant", "content": "col-content", "time": "2026-03-04T05:06:07Z",
        "model": "col-model", "error": True, "thinking": "col-thinking",
        "summary": "col-summary", "versionIndex": 7, "sortOrder": 41,
        "tokenInfo": {"col": "token_info"}, "statusEvents": [{"col": "status_events"}],
        "toolEvents": [{"col": "tool_events"}], "memoryResult": {"col": "memory_result"},
        "memoryEvent": {"col": "memory_event"}, "handoffInfo": {"col": "handoff_info"},
        "webSearchResults": [{"col": "web_search_results"}], "versions": [{"col": "versions"}],
        "images": [{"col": "images"}], "attachments": [{"col": "attachments"}],
        "usage": {"col": "usage"}, "dreamEvent": {"col": "dream_event"}, "turnKey": "col-turn-key",
    })
    require(response.status_code == 200, f"per-column upsert failed: {response.status_code} {response.text}")
    row = await _pool_fetchrow(
        f"SELECT {', '.join(_MESSAGE_CONTENT_COLUMNS)}, sort_order FROM chat_messages WHERE id = $1",
        col_msg,
    )
    for col, want in {
        "role": "assistant", "content": "col-content", "model": "col-model",
        "streaming": False, "error": True, "thinking": "col-thinking",
        "version_index": 7, "summary": "col-summary", "turn_key": "col-turn-key",
        "sort_order": 41,
    }.items():
        require(row[col] == want, f"column {col} landed as {row[col]!r}, expected {want!r}")
    for col in ("token_info", "status_events", "tool_events", "memory_result", "memory_event",
                "handoff_info", "web_search_results", "versions", "images", "attachments",
                "usage", "dream_event"):
        want = [{"col": col}] if col in {
            "status_events", "tool_events", "web_search_results", "versions", "images", "attachments"
        } else {"col": col}
        require(json.loads(row[col]) == want, f"column {col} landed as {row[col]!r}, expected {want!r}")
    require((row["time"].year, row["time"].month, row["time"].day) == (2026, 3, 4),
            f"time column landed as {row['time']!r}")

    # Update the two new fields while omitting sortOrder: they must change, it must survive.
    response = await client.put(f"/sync/conversations/{col_conv}/messages/{col_msg}", json={
        "role": "assistant", "content": "col-content-2",
        "dreamEvent": {"col": "dream_event_2"}, "turnKey": "col-turn-key-2",
    })
    require(response.status_code == 200, "second per-column upsert failed")
    row = await _pool_fetchrow(
        "SELECT dream_event, turn_key, sort_order, content FROM chat_messages WHERE id = $1", col_msg
    )
    require(json.loads(row["dream_event"]) == {"col": "dream_event_2"}, "dream_event did not update")
    require(row["turn_key"] == "col-turn-key-2", "turn_key did not update")
    require(row["content"] == "col-content-2", "content did not update")
    require(row["sort_order"] == 41,
            f"sort_order must survive an update that omits sortOrder, got {row['sort_order']!r}")
    passed("T-W2-02-18 every content column lands on its own independently expected value")
    begin("T-W2-02-19")

    # ---- duplicate explicit message IDs are input errors, not write failures ----
    await _truncate("chat_messages", "chat_conversations", "chat_projects")
    dupmsg_conv, idless_conv = f"{prefix}dupmsg-c", f"{prefix}idless-c"
    response = await client.post("/sync/import", json={
        "conversations": [
            {"id": dupmsg_conv, "title": "dup messages", "messages": [
                {"id": f"{prefix}dm1", "role": "user", "content": "a"},
                {"id": f"{prefix}dm1", "role": "assistant", "content": "b"},
            ]},
            {"id": idless_conv, "title": "id-less messages", "messages": [
                {"role": "user", "content": "no explicit id"},
                {"role": "assistant", "content": "also no explicit id"},
            ]},
        ],
        "projects": [],
    })
    require(response.status_code == 200, "duplicate message id must not fail the whole batch")
    body = response.json()
    dup_msg_rejects = [d for d in body["rejected_details"] if d["code"] == "duplicate_message_id"]
    require(len(dup_msg_rejects) == 1 and dup_msg_rejects[0]["id"] == dupmsg_conv,
            f"duplicate_message_id reject missing: {body['rejected_details']}")
    require(body["counts"]["conversations"]["rejected"] == 1, "duplicate message id was not counted as rejected")
    require(body["counts"]["conversations"]["failed"] == 0,
            "an input-level duplicate message id must not be counted as a write failure")
    require(not await _pool_fetchval("SELECT EXISTS(SELECT 1 FROM chat_conversations WHERE id = $1)", dupmsg_conv),
            "rejected conversation metadata reached the database")
    require(not await _pool_fetchval("SELECT EXISTS(SELECT 1 FROM chat_messages WHERE conversation_id = $1)", dupmsg_conv),
            "rejected conversation messages reached the database")
    # Messages without an explicit id keep synthesizing distinct ids and must still commit.
    require(await _pool_fetchval("SELECT COUNT(*) FROM chat_messages WHERE conversation_id = $1", idless_conv) == 2,
            "id-less messages must not be treated as duplicates")
    require(body["counts"]["conversations"]["success"] == 1, "healthy sibling conversation did not commit")
    passed("T-W2-02-19 duplicate explicit message IDs reject the conversation before any write")
    begin("T-W2-02-20")

    # ---- whole-request crash path leaks nothing --------------------------------
    crash_sentinel = f"W2_02_CRASH_{uuid.uuid4().hex}"

    async def _crashing_import(*args, **kwargs):
        raise RuntimeError(crash_sentinel)

    out_capture, err_capture = io.StringIO(), io.StringIO()
    with patch.object(app_module, "sync_import_all", _crashing_import):
        with redirect_stdout(out_capture), redirect_stderr(err_capture):
            response = await client.post("/sync/import", json={"conversations": [], "projects": []})
    require(response.status_code == 500, f"top-level crash must return 500, got {response.status_code}")
    require(crash_sentinel not in response.text, "top-level exception text leaked into the HTTP response")
    require(response.json() == {"error": "导入失败"},
            f"top-level 500 must use the fixed safe message, got {response.text}")
    require(crash_sentinel not in out_capture.getvalue(), "top-level exception text leaked into stdout")
    require(crash_sentinel not in err_capture.getvalue(), "top-level exception text leaked into stderr")
    passed("T-W2-02-20 whole-request crash returns a fixed safe message and leaks nothing")
    begin("T-W2-02-21")

    # ---- cleaned ids must equal the actual primary keys ------------------------
    await _truncate("chat_messages", "chat_conversations", "chat_projects")
    padded_proj, padded_conv = f"{prefix}pad-p", f"{prefix}pad-c"
    response = await client.post("/sync/import", json={
        "conversations": [{"id": f"  {padded_conv}  ", "title": "padded", "messages": []}],
        "projects": [{"id": f"  {padded_proj}  ", "name": "padded"}],
    })
    require(response.status_code == 200, "whitespace-padded ids failed to import")
    body = response.json()
    require(body["imported_project_ids"] == [padded_proj],
            f"project receipt must report the cleaned id: {body['imported_project_ids']}")
    require(body["imported_conversation_ids"] == [padded_conv],
            f"conversation receipt must report the cleaned id: {body['imported_conversation_ids']}")
    for table, cleaned in (("chat_projects", padded_proj), ("chat_conversations", padded_conv)):
        require(await _pool_fetchval(f"SELECT EXISTS(SELECT 1 FROM {table} WHERE id = $1)", cleaned),
                f"{table}: the cleaned id is not the actual primary key")
        require(not await _pool_fetchval(f"SELECT EXISTS(SELECT 1 FROM {table} WHERE id = $1)", f"  {cleaned}  "),
                f"{table}: the raw padded id reached the database as a separate primary key")
    passed("T-W2-02-21 receipt ids and database primary keys agree after whitespace cleanup")
    begin("T-W2-02-22")

    # ---- observability events carry codes, never entity IDs -------------------
    # Scope: ordinary logs only.  The HTTP receipt deliberately keeps entity IDs so
    # callers can reconcile (see T-W2-02-12), so nothing here asserts on the response.
    # T-W2-02-16 guards database exception text and T-W2-02-20 guards whole-request
    # crash text; this guard is about the IDs themselves and does not replace either.
    await _truncate("chat_messages", "chat_conversations", "chat_projects")
    reject_id = f"W2_02_REJECT_ID_{uuid.uuid4().hex}"
    failure_id = f"W2_02_FAILURE_ID_{uuid.uuid4().hex}"
    # The injected exception text is a fixed safe sentinel: never put the entity ID
    # into the database error itself, or a leak could not be attributed to logging.
    trigger_text = "W2_02_OBSERVABILITY_TRIGGER_FAILURE"

    reject_out, reject_err = io.StringIO(), io.StringIO()
    with redirect_stdout(reject_out), redirect_stderr(reject_err):
        response = await client.post("/sync/import", json={
            "conversations": [{"id": reject_id, "title": "rejected", "messages": "not-an-array"}],
            "projects": [],
        })
    require(response.status_code == 200, "reject-path import must stay 200")
    reject_logs = reject_out.getvalue() + reject_err.getvalue()

    await _install_fail_trigger("chat_messages", "w202_obs", "conversation_id", failure_id, trigger_text)
    try:
        failure_out, failure_err = io.StringIO(), io.StringIO()
        with redirect_stdout(failure_out), redirect_stderr(failure_err):
            response = await client.post("/sync/import", json={
                "conversations": [{"id": failure_id, "title": "doomed", "messages": [
                    {"id": f"{prefix}obs-m", "role": "user", "content": "x"},
                ]}],
                "projects": [],
            })
        require(response.status_code == 200, "failure-path import must stay 200")
        failure_logs = failure_out.getvalue() + failure_err.getvalue()
    finally:
        await _drop_fail_trigger("chat_messages", "w202_obs")

    require(reject_id not in reject_logs, "reject observability leaked the entity ID into ordinary logs")
    require(failure_id not in failure_logs, "failure observability leaked the entity ID into ordinary logs")
    reject_events = [line.strip() for line in reject_logs.splitlines()
                     if line.startswith("event=sync_import_reject ")]
    failure_events = [line.strip() for line in failure_logs.splitlines()
                      if line.startswith("event=sync_import_failure ")]
    require(reject_events, f"no sync_import_reject event was emitted: {reject_logs!r}")
    require(failure_events, f"no sync_import_failure event was emitted: {failure_logs!r}")
    for event in reject_events + failure_events:
        for field in ("entity=", "code=", "increment="):
            require(field in event, f"observability event lost the controlled field {field}: {event!r}")
    # The rejected entity must also stay out of the database entirely.
    require(not await _pool_fetchval("SELECT EXISTS(SELECT 1 FROM chat_conversations WHERE id = $1)", reject_id),
            "rejected conversation reached the database")
    require(not await _pool_fetchval("SELECT EXISTS(SELECT 1 FROM chat_conversations WHERE id = $1)", failure_id),
            "failed conversation left a half state")
    passed("T-W2-02-22 reject and failure observability keep codes and drop entity IDs")


# ---------------------------------------------------------------------------
# W2-03 | M1 ledger schema, authoritative scope, and dark writes
# ---------------------------------------------------------------------------

_LEDGER_NEW_COLUMNS = {
    "project_id": "text",
    "scope_known": "boolean",
    "usage": "jsonb",
    "turn_id": "bigint",
    "turn_key": "text",
}


async def _ledger_rows(session_id: str) -> list:
    return await _pool_fetch(
        "SELECT id, role, content, model, project_id, scope_known, usage, turn_id, turn_key "
        "FROM conversations WHERE session_id = $1 ORDER BY id",
        session_id,
    )


async def _await_ledger(session_id: str, expected: int, timeout: float = 5.0) -> list:
    """等后台落账 task 跑完。

    暗写被 _spawn_background_task 提成独立任务（断连也要跑完），HTTP 响应返回时
    它通常还没落库，所以这里轮询而不是直接断言。
    """
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    rows = await _ledger_rows(session_id)
    while len(rows) < expected and loop.time() < deadline:
        await asyncio.sleep(0.05)
        rows = await _ledger_rows(session_id)
    return rows


async def _settle_background(seconds: float = 0.4) -> None:
    """给后台任务一个真实的落库窗口，再断言「什么都没写」。"""
    await asyncio.sleep(seconds)


async def _set_ledger_gate(enabled: bool) -> None:
    await _upsert_config("memory_event_ledger_write_enabled", "true" if enabled else "false")


async def _set_identity_gate(enabled: bool) -> None:
    await _upsert_config("session_identity_v2_enabled", "true" if enabled else "false")


async def test_w2_03_schema_and_atomic() -> None:
    """T-W2-03-1..10: schema, migration, atomic turn writes, regenerate."""
    begin("T-W2-03-1")
    # ---- 1. five columns + extraction state table --------------------------
    rows = {
        r["column_name"]: r
        for r in await _pool_fetch(
            "SELECT column_name, data_type, is_nullable, column_default "
            "FROM information_schema.columns WHERE table_name = 'conversations'"
        )
    }
    missing = sorted(set(_LEDGER_NEW_COLUMNS) - set(rows))
    require(not missing, f"W2-03 conversations columns missing: {missing}")
    for col, want_type in _LEDGER_NEW_COLUMNS.items():
        require(rows[col]["data_type"] == want_type,
                f"{col} must be {want_type}, got {rows[col]['data_type']}")
    require(rows["scope_known"]["is_nullable"] == "NO", "scope_known must be NOT NULL")
    require("false" in (rows["scope_known"]["column_default"] or "").lower(),
            f"scope_known must default FALSE, got {rows['scope_known']['column_default']!r}")
    for col in ("project_id", "usage", "turn_id", "turn_key"):
        require(rows[col]["is_nullable"] == "YES", f"{col} must be nullable")
        require(rows[col]["column_default"] is None, f"{col} must have no default")
    state_cols = {
        r["column_name"]
        for r in await _pool_fetch(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'memory_extraction_state'"
        )
    }
    require({"session_id", "last_extracted_message_id", "claimed_until", "updated_at", "claim_token"}
            <= state_cols, f"memory_extraction_state columns missing: {sorted(state_cols)}")
    passed("T-W2-03-1 ledger gains five columns and memory_extraction_state exists")
    begin("T-W2-03-2")

    # ---- 2/3. idempotent migration, untouched legacy rows -------------------
    await _truncate("conversations")
    legacy_id = await _pool_fetchval(
        "INSERT INTO conversations (session_id, role, content, model) "
        "VALUES ('w203-legacy', 'user', 'legacy-body', 'm') RETURNING id"
    )
    await database.init_tables()
    await database.init_tables()
    recheck = await _pool_fetchval(
        "SELECT COUNT(*) FROM information_schema.columns WHERE table_name = 'conversations' "
        "AND column_name = ANY($1::text[])",
        list(_LEDGER_NEW_COLUMNS),
    )
    require(recheck == 5, "repeat init_tables() disturbed the W2-03 columns")
    passed("T-W2-03-2 repeat init_tables() is idempotent for the ledger columns")
    begin("T-W2-03-3")

    legacy = await _pool_fetchrow(
        "SELECT content, project_id, scope_known, usage, turn_id, turn_key "
        "FROM conversations WHERE id = $1", legacy_id
    )
    require(legacy["content"] == "legacy-body", "migration damaged an existing ledger row")
    require(legacy["scope_known"] is False, "legacy rows must stay scope_known = FALSE")
    for col in ("project_id", "usage", "turn_id", "turn_key"):
        require(legacy[col] is None, f"legacy row must keep {col} NULL, got {legacy[col]!r}")
    passed("T-W2-03-3 legacy ledger rows stay blank and unclaimed")
    begin("T-W2-03-4")

    # ---- 4. atomic normal turn ---------------------------------------------
    await _truncate("conversations", "chat_conversations", "chat_projects")
    sid = "w203-atomic"
    result = await database.append_turn_events_atomic(
        sid, "u-body", "a-body", "m-1",
        usage={"prompt_tokens": 10, "completion_tokens": 4,
               "prompt_tokens_details": {"cached_tokens": 3}},
        turn_key="tk-1",
    )
    require(result.get("ok") is True, f"atomic append failed: {result!r}")
    rows = await _ledger_rows(sid)
    require(len(rows) == 2, f"atomic turn must write exactly two rows, got {len(rows)}")
    user_row, asst_row = rows
    require((user_row["role"], asst_row["role"]) == ("user", "assistant"),
            f"row order wrong: {[r['role'] for r in rows]}")
    require(user_row["turn_id"] == user_row["id"],
            f"user turn_id must anchor to its own id: {user_row['turn_id']} != {user_row['id']}")
    require(asst_row["turn_id"] == user_row["id"],
            "assistant must share the user's turn_id")
    require(user_row["turn_key"] == "tk-1" and asst_row["turn_key"] == "tk-1",
            "both rows must carry the same turn_key")
    require(user_row["usage"] is None, "usage belongs on the assistant row only")
    require(json.loads(asst_row["usage"]) == {"prompt": 10, "completion": 4, "cached": 3},
            f"usage was not normalized: {asst_row['usage']!r}")
    passed("T-W2-03-4 an atomic turn writes both rows with shared identity and normalized usage")
    begin("T-W2-03-5")

    # ---- 5. transaction rollback + safe failure event -----------------------
    await _truncate("conversations")
    fail_sid = "w203-rollback"
    await _pool_execute(
        """
        CREATE OR REPLACE FUNCTION w203_fail_assistant() RETURNS trigger AS $fn$
        BEGIN
            IF NEW.role = 'assistant' AND NEW.session_id = 'w203-rollback'
            THEN RAISE EXCEPTION 'W2_03_INJECTED_LEDGER_FAILURE'; END IF;
            RETURN NEW;
        END; $fn$ LANGUAGE plpgsql
        """
    )
    await _pool_execute("DROP TRIGGER IF EXISTS w203_fail_assistant_trg ON conversations")
    await _pool_execute(
        "CREATE TRIGGER w203_fail_assistant_trg BEFORE INSERT ON conversations "
        "FOR EACH ROW EXECUTE FUNCTION w203_fail_assistant()"
    )
    try:
        capture = io.StringIO()
        with redirect_stdout(capture):
            result = await database.append_turn_events_atomic(fail_sid, "u", "a", "m")
        require(result.get("ok") is False, "a failed atomic append must report ok=False")
        require(not await _ledger_rows(fail_sid),
                "half-written turn survived: the user row was not rolled back")
        events = [ln.strip() for ln in capture.getvalue().splitlines()
                  if ln.startswith("event=ledger_write_failed ")]
        require(events, f"no ledger_write_failed event: {capture.getvalue()!r}")
        require(all("code=write_failed" in e for e in events),
                f"ledger_write_failed must use the stable code: {events}")
        require(all("exception_type=" in e for e in events),
                f"ledger_write_failed must name the exception type: {events}")
        require(all("W2_03_INJECTED_LEDGER_FAILURE" not in e for e in events),
                "ledger_write_failed leaked the exception body")
        require(all(fail_sid not in e for e in events),
                "ledger_write_failed leaked the session id")
        passed("T-W2-03-5 a failed turn rolls back entirely and emits a safe coded event")
        begin("T-W2-03-6")
    finally:
        await _pool_execute("DROP TRIGGER IF EXISTS w203_fail_assistant_trg ON conversations")
        await _pool_execute("DROP FUNCTION IF EXISTS w203_fail_assistant()")

    # ---- 6/7. gate exclusivity ---------------------------------------------
    await _truncate("conversations")
    gate_key = "memory_event_ledger_write_enabled"
    gate_had_row = await _pool_fetchval("SELECT EXISTS(SELECT 1 FROM gateway_config WHERE key = $1)", gate_key)
    gate_previous = await _config_row(gate_key)
    try:
        require(config.CONFIG_SCHEMA.get(gate_key, (None, None))[1] == "true",
                "memory_event_ledger_write_enabled must exist and default to true")
        await _set_ledger_gate(True)
        open_sid = "w203-gate-open"
        await database.append_turn_events_atomic(open_sid, "u", "a", "m", turn_key="tk")
        rows = await _ledger_rows(open_sid)
        require(len(rows) == 2, f"gate-open path must write exactly 2 rows, got {len(rows)} (double write?)")
        passed("T-W2-03-6 the open gate writes one atomic pair, never a doubled turn")
        begin("T-W2-03-7")

        source = (ROOT / "database.py").read_text(encoding="utf-8")
        legacy_sql = re.search(r"async def save_message\(.*?\n\n", source, re.S)
        require(legacy_sql, "save_message not found for the static legacy-SQL guard")
        body = legacy_sql.group(0)
        for forbidden in ("project_id", "scope_known", "usage", "turn_id", "turn_key"):
            require(forbidden not in body,
                    f"save_message must stay byte-compatible; it now mentions {forbidden}")
        passed("T-W2-03-7 the closed-gate path keeps save_message free of the new columns")
        begin("T-W2-03-8")
    finally:
        if gate_had_row:
            await _upsert_config(gate_key, gate_previous)
        else:
            await _pool_execute("DELETE FROM gateway_config WHERE key = $1", gate_key)

    # ---- 8/9/10. regenerate ------------------------------------------------
    await _truncate("conversations")
    regen_sid = "w203-regen"
    await database.append_turn_events_atomic(regen_sid, "u1", "a1", "m", turn_key="k1")
    before = await _ledger_rows(regen_sid)
    target_turn = before[0]["id"]
    result = await database.append_turn_events_atomic(
        regen_sid, "u1", "a1-regenerated", "m", turn_key=None, is_regenerate=True
    )
    require(result.get("ok") is True, f"regenerate failed: {result!r}")
    rows = await _ledger_rows(regen_sid)
    require(len(rows) == 2, f"regenerate must replace, not append: {len(rows)} rows")
    require(rows[0]["id"] == before[0]["id"], "regenerate must not touch the user row")
    require(rows[1]["content"] == "a1-regenerated", "regenerate did not replace the assistant body")
    require(rows[1]["turn_id"] == target_turn, "regenerated assistant lost its turn anchor")
    # A keyless regenerate must not blank the turn's key: the user row still says k1,
    # so an assistant carrying NULL would split the turn's identity in half.
    require(rows[1]["turn_key"] == "k1",
            f"replacement assistant must inherit the user's turn_key, got {rows[1]['turn_key']!r}")

    # A turn's question and answer always share one scope — otherwise one turn ends up
    # "question global, answer in project", and scope-based consumers tear it apart.
    # Which scope a regenerate writes (KIWI-PROJ-02): if the conversation was moved into a
    # project after the turn (or its metadata only synced afterwards), the whole turn is
    # written into that project. The new answer was produced there, with that project's
    # material; inheriting "global" would hand it to the next global extraction.
    await _truncate("conversations", "chat_conversations", "chat_projects")
    moved_sid = "w203-moved"
    await _pool_execute("INSERT INTO chat_projects (id, name) VALUES ('w203-moved-p', 'moved')")
    await _pool_execute(
        "INSERT INTO chat_conversations (id, title, project_id) VALUES ($1, 'c', NULL)", moved_sid
    )
    await database.append_turn_events_atomic(
        moved_sid, "u", "a", "m", client_gave_conv_id=True, turn_key="mk"
    )
    original = await _ledger_rows(moved_sid)
    await _pool_execute(
        "UPDATE chat_conversations SET project_id = 'w203-moved-p' WHERE id = $1", moved_sid
    )
    await database.append_turn_events_atomic(
        moved_sid, "u", "a-after-move", "m", client_gave_conv_id=True, is_regenerate=True
    )
    after = await _ledger_rows(moved_sid)
    require(len(after) == 2, f"regenerate after a move must still leave one turn: {len(after)} rows")
    require((after[0]["scope_known"], after[0]["project_id"])
            == (after[1]["scope_known"], after[1]["project_id"]),
            f"regenerate split the turn's scope: user={(after[0]['scope_known'], after[0]['project_id'])} "
            f"assistant={(after[1]['scope_known'], after[1]['project_id'])}")
    require((original[0]["scope_known"], original[0]["project_id"]) == (True, None)
            and (after[1]["scope_known"], after[1]["project_id"]) == (True, "w203-moved-p"),
            "a turn regenerated after its conversation entered a project must be written into that project: "
            f"before={(original[0]['scope_known'], original[0]['project_id'])} "
            f"after={(after[1]['scope_known'], after[1]['project_id'])}")
    require(after[0]["id"] == original[0]["id"] and after[0]["content"] == "u",
            "regenerate after a move must keep the user row itself")
    require(after[1]["turn_key"] == "mk", "replacement assistant lost the original turn_key")
    # The other way round nothing moves: a turn asked inside a project keeps that project
    # after the conversation has left it, so a regenerate never turns project words global.
    await _pool_execute("UPDATE chat_conversations SET project_id = NULL WHERE id = $1", moved_sid)
    await database.append_turn_events_atomic(
        moved_sid, "u", "a-after-leaving", "m", client_gave_conv_id=True, is_regenerate=True
    )
    left = await _ledger_rows(moved_sid)
    require([(r["scope_known"], r["project_id"]) for r in left] == [(True, "w203-moved-p")] * 2,
            "regenerate after leaving a project re-judged the turn as global: "
            f"{[(r['scope_known'], r['project_id']) for r in left]}")
    passed("T-W2-03-8 keyless regenerate replaces within the turn and inherits its whole identity")
    begin("T-W2-03-9")

    # historical key -> abandon, unknown key -> abandon; the old assistant survives both
    await _truncate("conversations")
    await database.append_turn_events_atomic(regen_sid, "u1", "a1", "m", turn_key="k1")
    await database.append_turn_events_atomic(regen_sid, "u2", "a2", "m", turn_key="k2")
    for bad_key, label in (("k1", "historical"), ("k-nope", "unknown")):
        capture = io.StringIO()
        with redirect_stdout(capture):
            result = await database.append_turn_events_atomic(
                regen_sid, "u2", "should-not-land", "m", turn_key=bad_key, is_regenerate=True
            )
        require(result.get("ok") is False,
                f"{label} turn_key regenerate must be abandoned, got {result!r}")
        rows = await _ledger_rows(regen_sid)
        require(len(rows) == 4, f"{label} key regenerate changed the ledger: {len(rows)} rows")
        require(rows[-1]["content"] == "a2",
                f"{label} key regenerate destroyed the newest assistant")
        require(any(ln.startswith("event=regen_target_invalid ") for ln in capture.getvalue().splitlines()),
                f"{label} key abandon did not emit regen_target_invalid: {capture.getvalue()!r}")
    passed("T-W2-03-9 regenerate abandons on historical or unknown turn_key and keeps the old reply")
    begin("T-W2-03-10")

    # Mixed era (gate on -> off -> on): the dangerous shape is a gate-off row written
    # AFTER a proper turn.  Ordering by time alone would then pick the NULL row, so the
    # legacy row must be the *newest* one here — a legacy row placed before the turn
    # would be selected correctly even by a broken OR-merged candidate set.
    await _truncate("conversations")
    mix_sid = "w203-mixed"
    await database.append_turn_events_atomic(mix_sid, "new-u", "new-a", "m", turn_key="mk")
    await _pool_execute(
        "INSERT INTO conversations (session_id, role, content, model, created_at) "
        "VALUES ($1, 'assistant', 'gate-off-a', 'm', NOW() + INTERVAL '1 minute')", mix_sid
    )
    await database.append_turn_events_atomic(
        mix_sid, "new-u", "new-a-regen", "m", is_regenerate=True
    )
    rows = await _ledger_rows(mix_sid)
    require("gate-off-a" in [r["content"] for r in rows],
            "mixed-era regenerate deleted the gate-off row: the candidate branches were OR-merged")
    require([r["content"] for r in rows if r["turn_id"] is not None] == ["new-u", "new-a-regen"],
            f"mixed-era regenerate did not replace within its own turn: {[r['content'] for r in rows]}")
    require("new-a" not in [r["content"] for r in rows],
            "mixed-era regenerate left the superseded reply of its own turn behind")
    passed("T-W2-03-10 mixed-era regenerate stays inside its own turn branch")


async def test_w2_03_scope_and_order() -> None:
    """T-W2-03-12, 16(pure), 17, 18, 19: scope authority, usage shape, observability, read order."""
    begin("T-W2-03-12")
    # ---- 12. authority table, row by row -----------------------------------
    await _truncate("conversations", "chat_conversations", "chat_projects")
    await _pool_execute("INSERT INTO chat_projects (id, name) VALUES ('w203-p-live', 'live')")
    await _pool_execute(
        "INSERT INTO chat_conversations (id, title, project_id) VALUES "
        "('w203-c-live','c','w203-p-live'), ('w203-c-dead','c','w203-p-gone'), ('w203-c-null','c',NULL)"
    )

    async def scope_of(sid, **kwargs):
        capture = io.StringIO()
        with redirect_stdout(capture):
            await database.append_turn_events_atomic(sid, "u", "a", "m", **kwargs)
        row = (await _ledger_rows(sid))[0]
        codes = {ln.split()[0].split("=", 1)[1]
                 for ln in capture.getvalue().splitlines() if ln.startswith("event=scope_")}
        return row["scope_known"], row["project_id"], codes

    # row 1: metadata wins even when payload disagrees
    known, pid, codes = await scope_of("w203-c-live", client_gave_conv_id=True,
                                       project_id_present=True, payload_project_id="w203-p-other")
    require((known, pid) == (True, "w203-p-live"),
            f"row 1: metadata must win, got {(known, pid)}")
    require("scope_mismatch" in codes, f"row 1 must emit scope_mismatch, got {codes}")
    # row 2: project deleted -> keep the historical attribution, never global
    known, pid, codes = await scope_of("w203-c-dead", client_gave_conv_id=True)
    require((known, pid) == (True, "w203-p-gone"),
            f"row 2: deleted project keeps TRUE + original id, got {(known, pid)}")
    require("scope_project_missing" in codes, f"row 2 must emit scope_project_missing, got {codes}")
    # row 3: metadata says global
    known, pid, _ = await scope_of("w203-c-null", client_gave_conv_id=True)
    require((known, pid) == (True, None), f"row 3: metadata NULL means global, got {(known, pid)}")
    # row 4/5: without metadata, a valid project or explicit null is still
    # authoritative regardless of who supplied the conversation id.
    known, pid, _ = await scope_of("w203-gen-null", client_gave_conv_id=False,
                                   project_id_present=True, payload_project_id=None)
    require((known, pid) == (True, None), f"row 4: explicit null is trusted, got {(known, pid)}")
    known, pid, codes = await scope_of("w203-gen-proj", client_gave_conv_id=False,
                                       project_id_present=True, payload_project_id="w203-p-live")
    require((known, pid) == (True, "w203-p-live"), f"row 5: payload trusted, got {(known, pid)}")
    require("scope_payload_trusted" in codes, f"row 5 must emit scope_payload_trusted, got {codes}")
    known, pid, codes = await scope_of("w203-c-valid", client_gave_conv_id=True,
                                       project_id_present=True, payload_project_id="w203-p-live")
    require((known, pid) == (True, "w203-p-live"),
            f"row 4 client session: verified payload must be trusted, got {(known, pid)}",
            tag="W2-05-SCOPE-LEGACY")
    require("scope_payload_trusted" in codes,
            f"row 4 client session must emit scope_payload_trusted, got {codes}",
            tag="W2-05-SCOPE-LEGACY")
    known, pid, _ = await scope_of("w203-c-null-payload", client_gave_conv_id=True,
                                   project_id_present=True, payload_project_id=None)
    require((known, pid) == (True, None),
            f"row 5 client session: explicit null must be global, got {(known, pid)}",
            tag="W2-05-SCOPE-LEGACY")
    # row 6: absent project key defaults to known global.
    known, pid, codes = await scope_of("w203-c-absent", client_gave_conv_id=True)
    require((known, pid) == (True, None),
            f"row 6: absent key must default to known global, got {(known, pid)}",
            tag="W2-05-SCOPE-LEGACY")
    require("scope_default_global" in codes,
            f"row 6 must emit scope_default_global, got {codes}",
            tag="W2-05-SCOPE-LEGACY")
    # row 7: a syntactically valid but missing project stays unknown.
    known, pid, codes = await scope_of("w203-c-missing", client_gave_conv_id=True,
                                       project_id_present=True, payload_project_id="w203-p-gone")
    require((known, pid) == (False, None),
            f"row 7: unverified project must stay FALSE+NULL, got {(known, pid)}")
    require("scope_unverified" in codes, f"row 7 must emit scope_unverified, got {codes}")
    # generated sessions follow the same absent-key default.
    known, pid, _ = await scope_of("w203-gen-absent", client_gave_conv_id=False)
    require((known, pid) == (True, None),
            f"row 6 generated session: absent key must be global, got {(known, pid)}",
            tag="W2-05-SCOPE-LEGACY")
    # row 8 is an internal-only defensive fallback; the public entry rejects it.
    known, pid, codes = await scope_of("w203-gen-blank", client_gave_conv_id=False,
                                       project_id_present=True, payload_project_id="")
    require((known, pid) == (False, None), f"row 8: blank payload stays unknown, got {(known, pid)}")
    require("scope_unverified" in codes, f"row 8 must emit scope_unverified, got {codes}")
    passed("T-W2-03-12 the scope authority table holds row by row against a real database")
    begin("T-W2-03-17")

    # ---- 16 (pure half). usage normalization shapes ------------------------
    normalize = app_module._normalize_usage_for_storage
    # OpenAI: prompt_tokens already includes the cached part — adding it again double counts.
    require(normalize({"prompt_tokens": 7, "completion_tokens": 2,
                       "prompt_tokens_details": {"cached_tokens": 5}})
            == {"prompt": 7, "completion": 2, "cached": 5},
            "OpenAI prompt_tokens already counts cached tokens; it must not be added twice")
    # Anthropic: input_tokens EXCLUDES cache creation and cache read, so the real total
    # input is input + creation + read (Anthropic's own billing definition).  Three
    # distinct values so a dropped term cannot coincidentally produce the right sum.
    require(normalize({"input_tokens": 9, "output_tokens": 3,
                       "cache_creation_input_tokens": 40, "cache_read_input_tokens": 100})
            == {"prompt": 149, "completion": 3, "cached": 100},
            "Anthropic prompt must add cache creation and cache read to input_tokens")
    require(normalize({"input_tokens": 9, "output_tokens": 3, "cache_read_input_tokens": 1})
            == {"prompt": 10, "completion": 3, "cached": 1},
            "Anthropic read-only cache still belongs in the prompt total")
    require(normalize({"input_tokens": 9, "output_tokens": 3})
            == {"prompt": 9, "completion": 3, "cached": 0},
            "Anthropic without cache must stay unchanged")
    require(normalize({"prompt": 149, "completion": 3, "cached": 100})
            == {"prompt": 149, "completion": 3, "cached": 100},
            "already-normalized usage must pass through unchanged (streams re-normalize on write)")
    # Multi-round aggregation adds field by field.
    acc = app_module._accumulate_usage(None, normalize(
        {"input_tokens": 9, "output_tokens": 3, "cache_creation_input_tokens": 40,
         "cache_read_input_tokens": 100}))
    acc = app_module._accumulate_usage(acc, normalize(
        {"input_tokens": 1, "output_tokens": 2, "cache_read_input_tokens": 7}))
    require(acc == {"prompt": 157, "completion": 5, "cached": 107},
            f"multi-round usage aggregation is wrong: {acc}")
    for empty in (None, "", [], {}, 0):
        require(normalize(empty) is None, f"non-dict usage must normalize to None: {empty!r}")
    # Counted once, together with the streaming half, as T-W2-03-16.

    # ---- 17. observability sentinels ---------------------------------------
    await _truncate("conversations", "chat_conversations", "chat_projects")
    obs_sid = f"W2_03_OBS_SID_{uuid.uuid4().hex}"
    obs_pid = f"W2_03_OBS_PID_{uuid.uuid4().hex}"
    await _pool_execute("INSERT INTO chat_projects (id, name) VALUES ($1, 'obs')", obs_pid)
    await _pool_execute(
        "INSERT INTO chat_conversations (id, title, project_id) VALUES ($1, 'obs', $2)", obs_sid, obs_pid
    )
    out_cap, err_cap = io.StringIO(), io.StringIO()
    with redirect_stdout(out_cap), redirect_stderr(err_cap):
        await database.append_turn_events_atomic(
            obs_sid, "u", "a", "m", client_gave_conv_id=True,
            project_id_present=True, payload_project_id="w203-p-other",
        )
    logs = out_cap.getvalue() + err_cap.getvalue()
    require(obs_sid not in logs, "observability leaked the session id")
    require(obs_pid not in logs, "observability leaked the project id")
    events = [ln.strip() for ln in logs.splitlines() if ln.startswith("event=scope_mismatch ")]
    require(events, f"scope_mismatch event missing: {logs!r}")
    require(all("increment=" in e for e in events), f"scope event lost increment: {events}")
    passed("T-W2-03-17 scope observability keeps counters and drops session/project IDs")
    begin("T-W2-03-18")

    # ---- 18. turn_key must never be joined across tables --------------------
    db_source = (ROOT / "database.py").read_text(encoding="utf-8")
    # Scan code only: the prohibition itself is spelled out in comments, and a
    # comment saying "never JOIN on turn_key" must not read as a JOIN on turn_key.
    code_only = "\n".join(ln for ln in db_source.splitlines() if not ln.strip().startswith("#"))
    joined = re.findall(r"JOIN[^;]{0,200}turn_key|turn_key[^;]{0,200}JOIN", code_only, re.I)
    require(not joined, f"turn_key appears in a JOIN: {joined[:1]}")
    require(db_source.count("同名不同义") >= 2,
            "both turn_key columns must carry the same-name-different-meaning warning")
    passed("T-W2-03-18 the two turn_key columns stay unjoined and both warn in place")
    begin("T-W2-03-19")

    # ---- 19. deterministic read order on tied timestamps --------------------
    await _truncate("conversations")
    tie_sid = "w203-tie"
    # Identical timestamps on purpose: PG's NOW() is constant inside one transaction,
    # so an atomic turn writes both rows with the exact same created_at.
    tied = StdDateTime(2026, 5, 5, 5, 5, 5, tzinfo=timezone.utc)
    await _pool_execute(
        "INSERT INTO conversations (session_id, role, content, model, created_at) VALUES "
        "($1,'user','u-first','m',$2), "
        "($1,'assistant','a-second','m',$2), "
        "($1,'assistant','a-third','m',$2)",
        tie_sid, tied,
    )
    recent = await database.get_recent_messages(tie_sid, limit=10)
    require([r["content"] for r in recent] == ["u-first", "a-second", "a-third"],
            f"get_recent_messages is unstable on tied timestamps: {[r['content'] for r in recent]}")
    # A behavioural check alone is not enough here: on a small table PG's sequential
    # scan happens to return insertion (= id) order, so a missing tiebreak can pass by
    # luck.  Pin the tiebreak in the SQL of every ledger reader as well.
    reader_source = (ROOT / "database.py").read_text(encoding="utf-8")
    # 表别名可有可无（W2-04 起 get_recent_conversation 要 JOIN 版本表，列必须带前缀），
    # 但两级排序键一个都不能少。
    order_by = re.compile(r"ORDER BY (?:\w+\.)?created_at DESC, (?:\w+\.)?id DESC")
    for reader in ("get_recent_messages", "get_recent_conversation",
                   "_delete_latest_assistant_message_tx"):
        body = re.search(rf"async def {reader}\(.*?(?=\nasync def )", reader_source, re.S)
        require(body, f"{reader} not found for the read-order guard")
        require(order_by.search(body.group(0)),
                f"{reader} orders by time without an id tiebreak; tied rows sort arbitrarily")
    # 公开入口只准委托给那条受审的 SQL，不许自己另写一份。
    wrapper = re.search(r"async def delete_latest_assistant_message\(.*?(?=\nasync def )",
                        reader_source, re.S)
    require(wrapper and "_delete_latest_assistant_message_tx(" in wrapper.group(0)
            and "DELETE" not in wrapper.group(0),
            "delete_latest_assistant_message grew a second, unguarded delete path")
    await database.delete_latest_assistant_message(tie_sid)
    left = [r["content"] for r in await _ledger_rows(tie_sid)]
    require(left == ["u-first", "a-second"],
            f"delete_latest_assistant_message removed the wrong tied row: {left}")
    passed("T-W2-03-19 ledger readers break timestamp ties by id, deterministically")


async def test_w2_03_entry_and_panel(client: httpx.AsyncClient) -> None:
    """T-W2-03-11, 23, 24, 25: request-entry validation, project turns, panel wiring, CORS."""
    begin("T-W2-03-11")
    # ---- 11. turn_key entry validation -------------------------------------
    # Rejections happen while parsing the body, before any upstream call, so no
    # model boundary is exercised here.
    for bad, label in ((["x"], "list"), ({"a": 1}, "dict"), (7, "int"),
                       ("", "empty"), ("   ", "blank"), ("k" * 201, "201 chars")):
        response = await client.post("/v1/chat/completions", json={
            "model": "mock-model", "stream": False, "turn_key": bad,
            "messages": [{"role": "user", "content": "hi"}],
        })
        require(response.status_code == 400,
                f"explicit invalid turn_key ({label}) must be 400, got {response.status_code}")
    passed("T-W2-03-11 explicitly invalid turn_key is rejected at the request entry")
    begin("T-W2-03-23")

    # ---- 23. project turns keep their scope; what they produce stays in the project ----
    # KIWI-PROJ-02 reversed this arm: 1.x skipped extraction for project turns, 2.0
    # extracts them into the project.  The invariant that survives is the second half
    # of the old arm -- nothing a project turn produces may land in the global pool.
    # This must go through process_memories_background with memory ON and a trigger
    # word present, so the turn genuinely reaches extraction.
    await _truncate("conversations", "chat_conversations", "chat_projects", "memories")
    await _pool_execute("INSERT INTO chat_projects (id, name) VALUES ('w203-proj', 'p')")
    await _pool_execute(
        "INSERT INTO chat_conversations (id, title, project_id) VALUES ('w203-proj-c','c','w203-proj')"
    )
    mem_key = "memory_enabled"
    mem_had = await _pool_fetchval("SELECT EXISTS(SELECT 1 FROM gateway_config WHERE key = $1)", mem_key)
    mem_prev = await _config_row(mem_key)
    try:
        await _upsert_config(mem_key, "true")
        trigger_word = next(w for w in app_module.MEMORY_TRIGGER_WORDS if w)
        project_material = []

        async def project_extract(messages, *args, **kwargs):
            project_material.append([m["content"] for m in messages])
            return [{"content": "W203 project fact: kiwi is the favourite fruit",
                     "importance": 5, "title": "W203 project fact"}]

        with (
            patch.object(app_module, "extract_memories", project_extract),
            patch.object(database, "get_embedding", _none_embedding),
        ):
            result = await app_module.process_memories_background(
                "w203-proj-c", f"{trigger_word}我最喜欢奇异果", "好，我记住了", "m",
                project_id="w203-proj", extract_enabled=True,
                client_gave_conv_id=True, turn_key="pk",
            )
        require(isinstance(result, dict) and result.get("action") == "extract"
                and len(project_material) == 1,
                f"a project turn must be extracted inside its project, got {result!r}")
        rows = await _ledger_rows("w203-proj-c")
        require(len(rows) == 2, f"project turn must still land two ledger rows, got {len(rows)}")
        require(all(r["scope_known"] is True and r["project_id"] == "w203-proj" for r in rows),
                f"project turn lost its scope: {[(r['scope_known'], r['project_id']) for r in rows]}")
        saved_scopes = [r["project_id"] for r in await _pool_fetch(
            "SELECT project_id FROM memories ORDER BY id")]
        require(saved_scopes == ["w203-proj"],
                f"project extraction must save into the project only, got {saved_scopes!r}")
        require(await _pool_fetchval(
            "SELECT COUNT(*) FROM memories WHERE project_id IS NULL") == 0,
                "a project turn leaked fragments into the global memory pool")
        require(not await _pool_fetchval(
            "SELECT EXISTS(SELECT 1 FROM conversations WHERE session_id = 'w203-proj-c' "
            "AND scope_known = TRUE AND project_id IS NULL)"),
            "a project turn must never satisfy the global scope condition")
    finally:
        if mem_had:
            await _upsert_config(mem_key, mem_prev)
        else:
            await _pool_execute("DELETE FROM gateway_config WHERE key = $1", mem_key)
    passed("T-W2-03-23 project turns record their scope and extract into their own project only")
    begin("T-W2-03-24")

    # ---- 24. both gates are registered on both sides and settable ----------
    schema_js = (ROOT / "admin-panel" / "js" / "config-schema.js").read_text(encoding="utf-8")
    for key in ("memory_event_ledger_write_enabled", "session_identity_v2_enabled"):
        require(key in config.CONFIG_SCHEMA, f"{key} is missing from the backend registry")
        require(re.search(rf"\b{key}\s*:", schema_js),
                f"{key} is missing from config-schema.js CONFIG_META (the panel would not show it)")
        # Split at the *first* CONFIG_PAGES (its definition); the name also appears
        # later where the table is consumed, and splitting on that would drop the groups.
        require(re.search(rf"['\"]{key}['\"]", schema_js.split("CONFIG_PAGES", 1)[-1]),
                f"{key} is registered but never placed in a CONFIG_PAGES group")
    gate_key = "memory_event_ledger_write_enabled"
    had_row = await _pool_fetchval("SELECT EXISTS(SELECT 1 FROM gateway_config WHERE key = $1)", gate_key)
    previous = await _config_row(gate_key)
    try:
        response = await client.put(f"/admin/config/{gate_key}", json={"value": "false"})
        require(response.status_code == 200, f"PUT /admin/config failed: {response.status_code}")
        require(await config.get_config_bool(gate_key, True) is False,
                "PUT /admin/config did not actually change the gate")
        response = await client.put(f"/admin/config/{gate_key}", json={"value": "true"})
        require(await config.get_config_bool(gate_key, False) is True, "gate could not be turned back on")
    finally:
        if had_row:
            await _upsert_config(gate_key, previous)
        else:
            await _pool_execute("DELETE FROM gateway_config WHERE key = $1", gate_key)
    passed("T-W2-03-24 both gates are dual-registered and settable through the admin endpoint")
    begin("T-W2-03-25")

    # ---- 25. CORS actually exposes the session header ----------------------
    # Use an origin the deployment actually allows: CORS headers are only emitted
    # for allowed origins, so a foreign origin would fail this guard for the wrong reason.
    allowed_origin = (os.environ.get("CORS_ORIGINS", "http://localhost:5173").split(",")[0]).strip()
    response = await client.get("/", headers={"Origin": allowed_origin})
    exposed = response.headers.get("access-control-expose-headers", "")
    require("X-Kiwi-Session-Id" in exposed,
            f"CORS does not expose X-Kiwi-Session-Id (browsers could not read it): {exposed!r}")
    passed("T-W2-03-25 a real cross-origin response exposes X-Kiwi-Session-Id")


def _fake_upstream(*, sse_events=None, json_body=None, status_code=200, captured=None):
    """Fake httpx.AsyncClient serving one canned upstream reply (streaming or not).

    Only the surface main.py actually uses is implemented: async context manager,
    .post() for the buffered path and .stream() for the streaming path.  Pass `captured`
    to collect every request body the gateway sends: "this key never leaves the gateway"
    can only be judged on what actually went out on the wire.
    """
    class _Resp:
        def __init__(self):
            self.status_code = status_code
            self.headers = {"content-type": "text/event-stream"}

        def json(self):
            return json_body or {"choices": [{"message": {"content": "a-body"}}], "model": "mock-model"}

        @property
        def text(self):
            return json.dumps(self.json(), ensure_ascii=False)

        async def aiter_bytes(self, chunk_size=None):
            for event in (sse_events or []):
                yield event if isinstance(event, bytes) else event.encode("utf-8")

        async def aread(self):
            return b""

    class _StreamCtx:
        async def __aenter__(self):
            return _Resp()

        async def __aexit__(self, *args):
            return None

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        def stream(self, *args, **kwargs):
            if captured is not None:
                captured.append(kwargs.get("json"))
            return _StreamCtx()

        async def post(self, *args, **kwargs):
            if captured is not None:
                captured.append(kwargs.get("json"))
            return _Resp()

    return _Client


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


_DELTA = _sse({"choices": [{"delta": {"content": "hello"}, "finish_reason": None}], "model": "mock-model"})
_USAGE_TAIL = _sse({"choices": [], "usage": {"prompt_tokens": 11, "completion_tokens": 5,
                                             "prompt_tokens_details": {"cached_tokens": 2}}})


async def _chat(client, body, *, sse_events=None, json_body=None, status_code=200,
                captured=None, on_provider=None):
    """POST /v1/chat/completions against a canned upstream; returns the response."""
    async def fake_provider(_model, provider_model_id=None):
        if on_provider is not None:
            outcome = on_provider()
            if inspect.isawaitable(outcome):
                await outcome
        return {
            "model_id": "mock-model",
            "api_key": "mock-key",
            "api_format": "openai",
            "api_base_url": "http://127.0.0.1:9/mock-chat",
            "provider_name": "mock-provider",
        }

    with (
        patch.object(app_module.httpx, "AsyncClient",
                     _fake_upstream(sse_events=sse_events, json_body=json_body,
                                    status_code=status_code, captured=captured)),
        patch.object(app_module, "resolve_provider_for_model", fake_provider),
    ):
        return await client.post("/v1/chat/completions", json=body)


async def test_w2_03_chat_paths(client: httpx.AsyncClient) -> None:
    """T-W2-03-13, 14, 15, 16b, 20, 21, 22: identity v2, ev_session, usage, layering."""
    begin("T-W2-03-20")
    mem_key = "memory_enabled"
    mem_had = await _pool_fetchval("SELECT EXISTS(SELECT 1 FROM gateway_config WHERE key = $1)", mem_key)
    mem_prev = await _config_row(mem_key)
    id_key = "session_identity_v2_enabled"
    id_had = await _pool_fetchval("SELECT EXISTS(SELECT 1 FROM gateway_config WHERE key = $1)", id_key)
    id_prev = await _config_row(id_key)
    try:
        # Memory off for the whole block: proves the layering contract and keeps the
        # embedding/extraction boundaries out of these guards entirely.
        await _upsert_config(mem_key, "false")

        # ---- 20. memory off still records events, never extracts ------------
        # memories is cleared too: earlier guards seed it, and "zero extraction"
        # must be measured against an empty table, not against their leftovers.
        await _truncate("conversations", "memories")
        await _set_identity_gate(False)
        response = await _chat(client, {
            "model": "mock-model", "stream": False, "conversation_id": "w203-layer-a",
            "messages": [{"role": "user", "content": "hi"}],
        }, json_body={"choices": [{"message": {"content": "a-body"}}], "model": "mock-model"})
        require(response.status_code == 200, f"buffered chat failed: {response.status_code} {response.text[:200]}")
        rows = await _await_ledger("w203-layer-a", 2)
        require(len(rows) == 2, f"memory-off chat must still write 2 ledger rows, got {len(rows)}")
        require(await _pool_fetchval("SELECT COUNT(*) FROM memories") == 0,
                "memory-off chat must not extract any memory")
        passed("T-W2-03-20 with memory off the ledger still records the turn and nothing is extracted")
        begin("T-W2-03-21")

        # ---- 21. internal requests write nothing ----------------------------
        await _truncate("conversations")
        response = await _chat(client, {
            "model": "mock-model", "stream": False, "conversation_id": "w203-internal",
            "skip_system_prompt": True,
            "messages": [{"role": "user", "content": "summarize"}],
        }, json_body={"choices": [{"message": {"content": "title"}}], "model": "mock-model"})
        require(response.status_code == 200, "internal request failed")
        await _settle_background()
        require(not await _ledger_rows("w203-internal"),
                "an internal request (skip_system_prompt) must not touch the ledger")
        passed("T-W2-03-21 internal requests write neither events nor memories")
        begin("T-W2-03-13")

        # ---- 13/22. session identity v2 -------------------------------------
        await _truncate("conversations")
        await _set_identity_gate(True)
        seen = []
        for _ in range(2):
            response = await _chat(client, {
                "model": "mock-model", "stream": False,
                "messages": [{"role": "user", "content": "same opening line"}],
            }, json_body={"choices": [{"message": {"content": "a"}}], "model": "mock-model"})
            require(response.status_code == 200, "identity-v2 chat failed")
            sid = response.headers.get("x-kiwi-session-id")
            require(sid, "server-generated session must be returned in X-Kiwi-Session-Id")
            seen.append(sid)
        require(seen[0] != seen[1],
                f"identical opening lines must not collapse into one session: {seen}")
        require(all(s.startswith("auto-r-") and len(s) == len("auto-r-") + 32 for s in seen),
                f"identity v2 must be auto-r- plus a full uuid4 hex: {seen}")
        response = await _chat(client, {
            "model": "mock-model", "stream": False, "conversation_id": "w203-own-id",
            "messages": [{"role": "user", "content": "hi"}],
        }, json_body={"choices": [{"message": {"content": "a"}}], "model": "mock-model"})
        require("x-kiwi-session-id" not in response.headers,
                "a client-supplied conversation_id must never be echoed back")
        passed("T-W2-03-13 identity v2 gives distinct full-uuid sessions and never echoes client IDs")
        begin("T-W2-03-22")

        await _set_identity_gate(False)
        # Let the previous block's background writes land before truncating, or
        # their late rows reappear inside this guard's window.
        await _settle_background()
        await _truncate("conversations")
        for _ in range(2):
            await _chat(client, {
                "model": "mock-model", "stream": False,
                "messages": [{"role": "user", "content": "same opening line"}],
            }, json_body={"choices": [{"message": {"content": "a"}}], "model": "mock-model"})
        await _settle_background()
        legacy_sessions = {r["session_id"] for r in await _pool_fetch(
            "SELECT DISTINCT session_id FROM conversations")}
        require(len(legacy_sessions) == 1 and next(iter(legacy_sessions)).startswith("auto-"),
                f"gate-off must fall back to the md5 session exactly: {legacy_sessions}")
        require(not next(iter(legacy_sessions)).startswith("auto-r-"),
                "gate-off must not use the v2 prefix")
        passed("T-W2-03-22 with identity v2 off the legacy md5 session is restored byte for byte")
        begin("T-W2-03-14")

        # ---- 14/15. ev_session contract on streams --------------------------
        await _set_identity_gate(True)
        await _truncate("conversations")
        response = await _chat(client, {
            "model": "mock-model", "stream": True,
            "messages": [{"role": "user", "content": "stream me"}],
        }, sse_events=[_DELTA, _USAGE_TAIL, "data: [DONE]\n\n"])
        require(response.status_code == 200, "streaming chat failed")
        require(response.headers.get("x-kiwi-session-id"), "stream response lost X-Kiwi-Session-Id")
        events = [e for e in response.text.split("\n\n") if e.strip()]
        ev_indexes = [i for i, e in enumerate(events) if '"ev_session"' in e]
        require(len(ev_indexes) == 1, f"ev_session must appear exactly once per stream: {ev_indexes}")
        require(ev_indexes[0] == 0, f"ev_session must precede every other stream event: {events[:2]}")
        require(events[-1].strip() == "data: [DONE]", f"[DONE] must stay last: {events[-1]!r}")
        payload = json.loads(events[0].split("data: ", 1)[1])
        require(payload["ev_session"]["generated"] is True and payload["ev_session"]["id"],
                f"ev_session payload malformed: {payload}")
        passed("T-W2-03-14 ev_session is emitted once, first, and the header travels with the stream")
        begin("T-W2-03-15")

        response = await _chat(client, {
            "model": "mock-model", "stream": True,
            "messages": [{"role": "user", "content": "upstream will fail"}],
        }, sse_events=[], status_code=502)
        require(response.headers.get("x-kiwi-session-id"),
                "an upstream failure must still carry the retry identity (headers cannot be recalled)")
        require('"ev_session"' in response.text,
                "ev_session must still be present when the upstream fails")
        bad = await client.post("/v1/chat/completions", json={
            "model": "mock-model", "stream": True, "turn_key": "",
            "messages": [{"role": "user", "content": "rejected before identity"}],
        })
        require(bad.status_code == 400, "entry validation must still reject before identity")
        require("x-kiwi-session-id" not in bad.headers,
                "a request rejected before identity generation must not carry a session header")
        passed("T-W2-03-15 identity survives upstream failure but is absent on pre-identity 4xx")
        begin("T-W2-03-16")

        # ---- 16b. usage aggregation across the stream -----------------------
        await _truncate("conversations")
        response = await _chat(client, {
            "model": "mock-model", "stream": True, "conversation_id": "w203-usage",
            "messages": [{"role": "user", "content": "count me"}],
        }, sse_events=[_DELTA, _USAGE_TAIL, "data: [DONE]\n\n"],
           json_body={"choices": [{"message": {"content": "a-body"}}], "model": "mock-model",
                      "usage": {"prompt_tokens": 11, "completion_tokens": 5,
                                "prompt_tokens_details": {"cached_tokens": 2}}})
        require(response.status_code == 200, "usage stream failed")
        rows = await _await_ledger("w203-usage", 2)
        require(len(rows) == 2, f"usage stream must land a full turn: {len(rows)} rows")
        require(json.loads(rows[1]["usage"]) == {"prompt": 11, "completion": 5, "cached": 2},
                f"streamed usage was not captured/normalized: {rows[1]['usage']!r}")

        await _truncate("conversations")
        response = await _chat(client, {
            "model": "mock-model", "stream": True, "conversation_id": "w203-nousage",
            "messages": [{"role": "user", "content": "no usage block"}],
        }, sse_events=[_DELTA, "data: [DONE]\n\n"])
        rows = await _await_ledger("w203-nousage", 2)
        require(rows and rows[1]["usage"] is None,
                f"a stream without a usage block must store NULL: {rows[1]['usage'] if rows else 'no rows'!r}")

        # End to end with an Anthropic-shaped usage block.  The tool loop normalizes the
        # raw upstream usage *before* from_anthropic_response(), so this is the shape that
        # actually reaches the ledger there — a dropped cache term shows up as a low prompt.
        await _truncate("conversations")
        await _chat(client, {
            "model": "mock-model", "stream": True, "conversation_id": "w203-anthropic-usage",
            "messages": [{"role": "user", "content": "cached prompt"}],
        }, sse_events=[_DELTA, "data: [DONE]\n\n"],
           json_body={"choices": [{"message": {"content": "a-body"}}], "model": "mock-model",
                      "usage": {"input_tokens": 9, "output_tokens": 3,
                                "cache_creation_input_tokens": 40, "cache_read_input_tokens": 100}})
        rows = await _await_ledger("w203-anthropic-usage", 2)
        require(json.loads(rows[1]["usage"]) == {"prompt": 149, "completion": 3, "cached": 100},
                f"Anthropic cache tokens were lost end to end: {rows[1]['usage']!r}")
        passed("T-W2-03-16 usage is normalized for both vendors and captured/NULL across streams")
    finally:
        for key, had, prev in ((mem_key, mem_had, mem_prev), (id_key, id_had, id_prev)):
            if had:
                await _upsert_config(key, prev)
            else:
                await _pool_execute("DELETE FROM gateway_config WHERE key = $1", key)


# ---------------------------------------------------------------------------
# W2-04 | session deletion and privacy semantics
# ---------------------------------------------------------------------------

_W204_TOMBSTONE_TABLES = ("session_tombstones", "turn_tombstones", "message_tombstones")


async def _none_embedding(*args, **kwargs):
    """Extraction guards must not reach a real embedding endpoint."""
    return None


async def _reset_all(client: httpx.AsyncClient):
    """httpx 的 delete() 不收 json=，全局重置只能走 request()。"""
    return await client.request("DELETE", "/sync/reset", json={"confirm": "RESET_ALL_DATA"})


async def _w204_reset_tables() -> None:
    await _truncate(
        "conversations", "chat_messages", "chat_conversations", "chat_projects",
        "compression_summaries", "memory_extraction_state",
        "session_tombstones", "turn_tombstones", "message_tombstones", "session_source_rev",
    )


async def _source_rev(session_id: str) -> int:
    value = await _pool_fetchval(
        "SELECT rev FROM session_source_rev WHERE session_id = $1", session_id
    )
    return 0 if value is None else value


async def _has_session_tombstone(session_id: str) -> bool:
    return bool(await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM session_tombstones WHERE session_id = $1)", session_id
    ))


async def _seed_conversation(sid: str, *, messages=(), events=(), summaries=0,
                             extraction_state=False, project_id=None) -> None:
    """Seed one conversation across every original-copy table W2-04 must purge.

    An `events` entry is (role, content, turn_key) or (role, content, turn_key, source id).
    Three fields means "written before this version linked ledger rows to messages" — such a
    row cannot say which sentence it came from, and the v3.2 ruling sweeps those on any
    delete in the session.  Give the fourth field wherever a guard needs to watch one row
    survive while its neighbour dies.
    """
    await _pool_execute(
        "INSERT INTO chat_conversations (id, title, project_id) VALUES ($1, $2, $3) "
        "ON CONFLICT (id) DO NOTHING",
        sid, f"title-{sid}", project_id,
    )
    for mid, role, content, turn_key in messages:
        await _pool_execute(
            "INSERT INTO chat_messages (id, conversation_id, role, content, turn_key) "
            "VALUES ($1, $2, $3, $4, $5)",
            mid, sid, role, content, turn_key,
        )
    for event in events:
        role, content, turn_key = event[0], event[1], event[2]
        source_message_id = event[3] if len(event) > 3 else None
        await _pool_execute(
            "INSERT INTO conversations "
            "(session_id, role, content, model, turn_key, scope_known, source_message_id) "
            "VALUES ($1, $2, $3, 'm', $4, TRUE, $5)",
            sid, role, content, turn_key, source_message_id,
        )
    for index in range(summaries):
        await _pool_execute(
            "INSERT INTO compression_summaries (conversation_id, summary, msg_count) "
            "VALUES ($1, $2, $3)",
            sid, f"summary-{sid}-{index}", 1,
        )
    if extraction_state:
        await _pool_execute(
            "INSERT INTO memory_extraction_state (session_id, last_extracted_message_id) "
            "VALUES ($1, 0) ON CONFLICT (session_id) DO NOTHING",
            sid,
        )


async def _original_copy_counts(sid: str) -> dict:
    return {
        "conversation": await _pool_fetchval(
            "SELECT COUNT(*) FROM chat_conversations WHERE id = $1", sid),
        "messages": await _pool_fetchval(
            "SELECT COUNT(*) FROM chat_messages WHERE conversation_id = $1", sid),
        "events": await _pool_fetchval(
            "SELECT COUNT(*) FROM conversations WHERE session_id = $1", sid),
        "summaries": await _pool_fetchval(
            "SELECT COUNT(*) FROM compression_summaries WHERE conversation_id = $1", sid),
        "extraction_state": await _pool_fetchval(
            "SELECT COUNT(*) FROM memory_extraction_state WHERE session_id = $1", sid),
    }


async def test_w2_04_schema_and_conversation_delete(client: httpx.AsyncClient) -> None:
    """T-W2-04-1..6: tombstone/rev/epoch schema and whole-conversation deletion."""
    begin("T-W2-04-1")
    # ---- 1. schema ---------------------------------------------------------
    expected_columns = {
        "session_tombstones": {"session_id", "deleted_at"},
        "turn_tombstones": {"session_id", "turn_key", "deleted_at"},
        "message_tombstones": {"session_id", "message_id", "deleted_at"},
        "session_source_rev": {"session_id", "rev", "updated_at"},
        "deletion_epoch": {"id", "reset_generation"},
    }
    for table, columns in expected_columns.items():
        actual = {
            r["column_name"]
            for r in await _pool_fetch(
                "SELECT column_name FROM information_schema.columns WHERE table_name = $1", table
            )
        }
        require(actual, f"W2-04 table {table} is missing entirely")
        require(columns <= actual, f"{table} columns missing: {sorted(columns - actual)}")

    async def primary_key(table):
        return {
            r["column_name"]
            for r in await _pool_fetch(
                "SELECT a.attname AS column_name FROM pg_index i "
                "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey) "
                "WHERE i.indrelid = $1::regclass AND i.indisprimary", table
            )
        }

    require(await primary_key("session_tombstones") == {"session_id"},
            "session_tombstones must key on session_id alone")
    require(await primary_key("turn_tombstones") == {"session_id", "turn_key"},
            "turn_tombstones must key on (session_id, turn_key) so keys never collide across sessions")
    require(await primary_key("message_tombstones") == {"session_id", "message_id"},
            "message_tombstones must key on (session_id, message_id)")
    require(await primary_key("session_source_rev") == {"session_id"},
            "session_source_rev must key on session_id")
    require(await _pool_fetchval("SELECT COUNT(*) FROM deletion_epoch") == 1,
            "deletion_epoch must hold exactly one seeded row")
    require(await _pool_fetchval("SELECT id FROM deletion_epoch") == 1,
            "the deletion_epoch singleton must use id = 1")
    epoch_before = await _pool_fetchval("SELECT reset_generation FROM deletion_epoch")
    await database.init_tables()
    await database.init_tables()
    require(await _pool_fetchval("SELECT COUNT(*) FROM deletion_epoch") == 1,
            "repeat init_tables() duplicated the deletion_epoch singleton")
    require(await _pool_fetchval("SELECT reset_generation FROM deletion_epoch") == epoch_before,
            "repeat init_tables() must not disturb the reset generation")
    passed("T-W2-04-1 tombstone, source-rev and epoch tables exist and re-migrate idempotently")
    begin("T-W2-04-2")

    # ---- 2. deleting a conversation purges all five original copies --------
    await _w204_reset_tables()
    conv_a = "w204-a"
    await _seed_conversation(
        conv_a,
        messages=[("w204-a-m1", "user", "u1", "k1"), ("w204-a-m2", "assistant", "a1", "k1")],
        events=[("user", "u1", "k1"), ("assistant", "a1", "k1"),
                ("user", "u2", "k2"), ("assistant", "a2", "k2")],
        summaries=1, extraction_state=True,
    )
    response = await client.delete(f"/sync/conversations/{conv_a}")
    require(response.status_code == 200, f"conversation delete failed: {response.status_code}")
    require(response.json() == {"deleted": True,
                                "purged": {"events": 4, "summaries": 1, "extraction_state": 1,
                                           "handoff_dividers": 0}},
            f"delete response shape drifted (nesting?): {response.text}")
    counts = await _original_copy_counts(conv_a)
    require(all(v == 0 for v in counts.values()),
            f"original copies survived the delete: {counts}")
    require(await _has_session_tombstone(conv_a), "deleting a conversation must leave a session tombstone")
    require(await _source_rev(conv_a) == 1, "deleting a conversation must bump its source rev")
    passed("T-W2-04-2 deleting a conversation purges all five original copies and stamps it")
    begin("T-W2-04-3")

    # ---- 3. neighbours are untouched ---------------------------------------
    await _w204_reset_tables()
    conv_b = "w204-b"
    await _seed_conversation(
        conv_b,
        messages=[("w204-b-m1", "user", "u", "bk1")],
        events=[("user", "u", "bk1")], summaries=1, extraction_state=True,
    )
    await _seed_conversation("w204-b-victim", messages=[("w204-b-v1", "user", "u", "vk")],
                             events=[("user", "u", "vk")])
    await client.delete("/sync/conversations/w204-b-victim")
    counts = await _original_copy_counts(conv_b)
    require(counts == {"conversation": 1, "messages": 1, "events": 1,
                       "summaries": 1, "extraction_state": 1},
            f"a neighbouring conversation was damaged: {counts}")
    require(not await _has_session_tombstone(conv_b), "a neighbour must not be stamped")
    require(await _source_rev(conv_b) == 0, "a neighbour's source rev must not move")
    passed("T-W2-04-3 deleting one conversation leaves its neighbours completely alone")
    begin("T-W2-04-4")

    # ---- 4. the whole delete is one transaction ----------------------------
    await _w204_reset_tables()
    conv_r = "w204-rollback"
    await _seed_conversation(
        conv_r,
        messages=[("w204-r-m1", "user", "u", "rk")],
        events=[("user", "u", "rk")], summaries=1, extraction_state=True,
    )
    await _pool_execute(
        """
        CREATE OR REPLACE FUNCTION w204_fail_state_delete() RETURNS trigger AS $fn$
        BEGIN
            RAISE EXCEPTION 'W2_04_INJECTED_DELETE_FAILURE';
        END; $fn$ LANGUAGE plpgsql
        """
    )
    await _pool_execute("DROP TRIGGER IF EXISTS w204_fail_state_delete_trg ON memory_extraction_state")
    await _pool_execute(
        "CREATE TRIGGER w204_fail_state_delete_trg BEFORE DELETE ON memory_extraction_state "
        "FOR EACH ROW EXECUTE FUNCTION w204_fail_state_delete()"
    )
    try:
        capture, err_capture = io.StringIO(), io.StringIO()
        with redirect_stdout(capture), redirect_stderr(err_capture):
            response = await client.delete(f"/sync/conversations/{conv_r}")
        require(response.status_code == 500, f"injected delete failure must be 500, got {response.status_code}")
        require(response.json() == {"error": "删除失败"},
                f"delete crash must use the fixed safe message: {response.text}")
        logs = capture.getvalue() + err_capture.getvalue()
        require("W2_04_INJECTED_DELETE_FAILURE" not in (response.text + logs),
                "the injected exception body leaked out of the delete path")
        counts = await _original_copy_counts(conv_r)
        require(counts == {"conversation": 1, "messages": 1, "events": 1,
                           "summaries": 1, "extraction_state": 1},
                f"a failed delete left partial damage: {counts}")
        require(not await _has_session_tombstone(conv_r),
                "a rolled-back delete must not leave a tombstone behind")
        require(await _source_rev(conv_r) == 0, "a rolled-back delete must not bump the source rev")
        passed("T-W2-04-4 a failed delete rolls back stamp, rev and every table together")
        begin("T-W2-04-5")
    finally:
        await _pool_execute("DROP TRIGGER IF EXISTS w204_fail_state_delete_trg ON memory_extraction_state")
        await _pool_execute("DROP FUNCTION IF EXISTS w204_fail_state_delete()")

    # ---- 5. derived products are explicitly preserved ----------------------
    await _w204_reset_tables()
    await _truncate("memories", "calendar_pages", "mem_scenes", "dream_logs")
    conv_k = "w204-keep"
    await _seed_conversation(conv_k, messages=[("w204-k-m1", "user", "u", "kk")],
                             events=[("user", "u", "kk")])
    await _pool_execute(
        "INSERT INTO memories (content, importance, source_session) VALUES ($1, 5, $2)",
        "w204-keep-fragment", conv_k,
    )
    await _pool_execute(
        "INSERT INTO calendar_pages (date, type, diary) VALUES ('2026-08-15', 'day', 'w204-keep-page')"
    )
    await _pool_execute(
        "INSERT INTO mem_scenes (title, narrative) VALUES ('w204-keep-scene', 'n')"
    )
    await _pool_execute("INSERT INTO dream_logs (status) VALUES ('completed')")
    before = {t: await _pool_fetchval(f"SELECT COUNT(*) FROM {t}")
              for t in ("memories", "calendar_pages", "mem_scenes", "dream_logs")}
    await client.delete(f"/sync/conversations/{conv_k}")
    after = {t: await _pool_fetchval(f"SELECT COUNT(*) FROM {t}")
             for t in ("memories", "calendar_pages", "mem_scenes", "dream_logs")}
    require(before == after, f"derived products must survive a conversation delete: {before} -> {after}")
    require(await _pool_fetchval(
        "SELECT content FROM memories WHERE source_session = $1", conv_k) == "w204-keep-fragment",
        "a memory fragment lost its content when its source conversation was deleted")
    passed("T-W2-04-5 memories, calendar pages, scenes and dreams all survive the delete")
    begin("T-W2-04-6")

    # ---- 6. privacy wins even when the directory row is already gone -------
    await _w204_reset_tables()
    conv_o = "w204-orphan"
    await _pool_execute(
        "INSERT INTO conversations (session_id, role, content, model, turn_key, scope_known) "
        "VALUES ($1, 'user', 'orphan-body', 'm', 'ok1', TRUE)", conv_o,
    )
    await _pool_execute(
        "INSERT INTO memory_extraction_state (session_id, last_extracted_message_id) VALUES ($1, 0)",
        conv_o,
    )
    response = await client.delete(f"/sync/conversations/{conv_o}")
    require(response.status_code == 200, "orphan delete failed")
    body = response.json()
    require(body["deleted"] is False,
            f"a missing directory row must report deleted=false, got {body}")
    require(body["purged"]["events"] == 1 and body["purged"]["extraction_state"] == 1,
            f"orphan ledger rows must still be purged: {body}")
    counts = await _original_copy_counts(conv_o)
    require(counts["events"] == 0 and counts["extraction_state"] == 0,
            f"orphan original copies survived: {counts}")
    require(await _has_session_tombstone(conv_o),
            "the stamp keys on session_id, not on the directory row existing")
    passed("T-W2-04-6 a missing directory row never blocks purging the remaining copies")


async def _seed_divider(sid: str, mid: str, *, summary: str, handoff: bool = False) -> None:
    """Auto-compression dividers carry a summary and no handoff_info; handoff ones do."""
    await _pool_execute(
        "INSERT INTO chat_messages (id, conversation_id, role, content, summary, handoff_info) "
        "VALUES ($1, $2, 'divider', '', $3, $4)",
        mid, sid, summary, json.dumps({"from": "x"}) if handoff else None,
    )


async def test_w2_04_message_delete_and_ledger(client: httpx.AsyncClient) -> None:
    """T-W2-04-7..9: message mirroring, tombstoned writes, interleaved race."""
    begin("T-W2-04-7")
    # ---- 7. message-level mirroring, stamps, compression purge, fallback ----
    await _w204_reset_tables()
    conv_c, conv_d = "w204-c", "w204-d"
    await _seed_conversation(
        conv_c,
        messages=[("w204-c-u1", "user", "u1", "k1"), ("w204-c-a1", "assistant", "a1", "k1"),
                  ("w204-c-u2", "user", "u2", "k2"), ("w204-c-a2", "assistant", "a2", "k2")],
        # Linked rows: this guard watches one row die while its turn-mates live, and only a
        # row that can name its own message is allowed to survive a delete in its session.
        events=[("user", "u1", "k1", "w204-c-u1"), ("assistant", "a1", "k1", "w204-c-a1"),
                ("user", "u2", "k2", "w204-c-u2"), ("assistant", "a2", "k2", "w204-c-a2")],
        summaries=2,
    )
    await _seed_divider(conv_c, "w204-c-d1", summary="auto-1")
    await _seed_divider(conv_c, "w204-c-d2", summary="auto-2")
    await _seed_divider(conv_c, "w204-c-h1", summary="handoff-sum", handoff=True)
    # A different conversation reusing the same turn_key must stay untouched.  (Message ids
    # are globally unique by schema, so cross-session collision is only possible on turn_key.)
    await _seed_conversation(conv_d, messages=[("w204-d-a1", "assistant", "d-a1", "k1")],
                             events=[("assistant", "d-a1", "k1", "w204-d-a1")])

    # ① delete the k1 assistant: mirror one ledger row, stamp the message, keep the turn alive
    response = await client.delete(f"/sync/conversations/{conv_c}/messages/w204-c-a1")
    require(response.status_code == 200, f"message delete failed: {response.status_code}")
    body = response.json()
    require(body["deleted"] is True and body["ledger_mode"] == "turn",
            f"a keyed message delete must mirror through the turn branch: {body}")
    require(body["purged"] == {"compression_summaries": 2, "compression_dividers": 2,
                               "handoff_dividers": 0},
            f"compression copies were not purged exactly: {body}",
            tag="T-W2-04-7-purge-receipt")
    require(body["source_rev"] == 1, f"message delete must bump and report the rev: {body}")
    k1_roles = [r["role"] for r in await _pool_fetch(
        "SELECT role FROM conversations WHERE session_id = $1 AND turn_key = 'k1'", conv_c)]
    require(k1_roles == ["user"], f"the k1 ledger should keep only its user row, got {k1_roles}")
    require(not await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM turn_tombstones WHERE session_id = $1 AND turn_key = 'k1')", conv_c),
        "deleting one assistant must not stamp the whole turn — it can still be regenerated")
    require(await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM message_tombstones WHERE session_id = $1 AND message_id = $2)",
        conv_c, "w204-c-a1"), "a deleted message must be stamped so old devices cannot restore it")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM compression_summaries WHERE conversation_id = $1", conv_c) == 0,
        "internal compression summaries must be purged with the message")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM chat_messages WHERE conversation_id = $1 AND role = 'divider' "
        "AND summary IS NOT NULL AND handoff_info IS NULL", conv_c) == 0,
        "auto-compression dividers must be purged with the message",
        tag="T-W2-04-7-divider-count")
    require(await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM chat_messages WHERE id = 'w204-c-h1')"),
        "handoff dividers are not compression copies and must survive")
    # the stamped id can never be pushed back, but a new id in the same turn still works
    response = await client.put(f"/sync/conversations/{conv_c}/messages/w204-c-a1",
                                json={"role": "assistant", "content": "resurrect", "turnKey": "k1"})
    require(response.status_code == 410 and response.json().get("code") == "message_deleted",
            f"a stamped message id must be refused with 410/message_deleted: {response.status_code} {response.text}")
    response = await client.put(f"/sync/conversations/{conv_c}/messages/w204-c-a1b",
                                json={"role": "assistant", "content": "regenerated", "turnKey": "k1"})
    require(response.status_code == 200,
            f"regenerating the same turn under a fresh message id must succeed: {response.text}")

    # ② empty the turn completely: the regenerated reply keeps it alive until it goes too
    response = await client.delete(f"/sync/conversations/{conv_c}/messages/w204-c-u1")
    require(response.status_code == 200, "second message delete failed")
    require(not await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM turn_tombstones WHERE session_id = $1 AND turn_key = 'k1')", conv_c),
        "a turn that still holds the regenerated reply must not be stamped yet")
    response = await client.delete(f"/sync/conversations/{conv_c}/messages/w204-c-a1b")
    require(response.status_code == 200, "third message delete failed")
    require(await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM turn_tombstones WHERE session_id = $1 AND turn_key = 'k1')", conv_c),
        "emptying a turn must stamp it so the old turn can never be re-landed")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = $1 AND turn_key = 'k1'", conv_c) == 0,
        "an emptied turn must leave no ledger rows")
    # ③ the other turn is untouched
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = $1 AND turn_key = 'k2'", conv_c) == 2,
        "deleting turn k1 damaged turn k2")
    # ④ the same key/id in another conversation is untouched
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = $1", conv_d) == 1,
        "stamps and mirrors must be scoped per session")
    require(await _pool_fetchval("SELECT EXISTS(SELECT 1 FROM chat_messages WHERE id = 'w204-d-a1' "
                                 "AND conversation_id = $1)", conv_d),
            "another conversation's same-turn_key message was deleted")
    require(not await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM turn_tombstones WHERE session_id = $1)", conv_d),
        "stamping turn k1 in one conversation stamped the same key in another")

    # ⑤ fallback branch: NULL turn_key means we cannot locate the turn -> purge the session ledger
    conv_e = "w204-e"
    await _seed_conversation(
        conv_e,
        messages=[("w204-e-m1", "user", "u1", None), ("w204-e-m2", "assistant", "a1", None),
                  ("w204-e-m3", "user", "u2", None)],
        events=[("user", "u1", None), ("assistant", "a1", None), ("user", "u2", None),
                ("assistant", "a2", None), ("user", "u3", None), ("assistant", "a3", None)],
        summaries=1,
    )
    await _seed_divider(conv_e, "w204-e-d1", summary="auto-e")
    await _seed_divider(conv_e, "w204-e-h1", summary="handoff-e", handoff=True)
    response = await client.delete(f"/sync/conversations/{conv_e}/messages/w204-e-m2")
    require(response.status_code == 200, "fallback message delete failed")
    body = response.json()
    require(body["ledger_mode"] == "session_fallback",
            f"a keyless message delete must report the fallback branch: {body}")
    require(body["ledger_events_deleted"] == 6,
            f"the fallback must purge the whole session ledger: {body}")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = $1", conv_e) == 0,
        "privacy first: an unlocatable turn purges the session's ledger entirely")
    surviving = sorted(r["id"] for r in await _pool_fetch(
        "SELECT id FROM chat_messages WHERE conversation_id = $1 ORDER BY id", conv_e))
    require(surviving == ["w204-e-h1", "w204-e-m1", "w204-e-m3"],
            f"the fallback must keep the surviving originals and the handoff divider: {surviving}")
    require(not await _has_session_tombstone(conv_e),
            "the fallback must NOT stamp the session — the conversation is still alive")
    require(await _source_rev(conv_e) == 1, "the fallback must still bump the source rev")
    # the conversation keeps working afterwards
    result = await database.append_turn_events_atomic(conv_e, "u-new", "a-new", "m", turn_key="ek-new")
    require(result.get("ok") is True,
            f"a conversation that took the fallback must keep accepting new turns: {result}")
    passed("T-W2-04-7 message deletes mirror, stamp, purge compression copies, and degrade safely")
    begin("T-W2-04-8")

    # ---- 8. writes stop at every stamp and at an old generation -------------
    await _w204_reset_tables()
    stamped = "w204-stamped"
    await _seed_conversation(stamped)
    await client.delete(f"/sync/conversations/{stamped}")
    result = await database.append_turn_events_atomic(stamped, "u", "a", "m", turn_key="sk")
    require(result.get("path") == "tombstoned" and result.get("reason") == "session",
            f"a stamped session must refuse new ledger writes: {result}")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = $1", stamped) == 0,
        "a refused write must leave zero rows")

    turn_sid = "w204-turnstamp"
    await _seed_conversation(turn_sid,
                             messages=[("w204-t-u1", "user", "u", "tk1")],
                             events=[("user", "u", "tk1")])
    await client.delete(f"/sync/conversations/{turn_sid}/messages/w204-t-u1")
    result = await database.append_turn_events_atomic(
        turn_sid, "u", "a-regen", "m", turn_key="tk1", is_regenerate=True)
    require(result.get("path") == "tombstoned" and result.get("reason") == "turn",
            f"a stamped turn must refuse regeneration: {result}")
    result = await database.append_turn_events_atomic(turn_sid, "u", "a", "m", turn_key="tk2")
    require(result.get("ok") is True, f"an unstamped turn must still land: {result}")

    generation = await _pool_fetchval("SELECT reset_generation FROM deletion_epoch")
    result = await database.append_turn_events_atomic(
        "w204-gen", "u", "a", "m", turn_key="gk", reset_generation=generation - 1)
    require(result.get("path") == "tombstoned" and result.get("reason") == "reset",
            f"a write carrying a stale generation must be refused: {result}")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = 'w204-gen'") == 0,
        "a stale-generation write must leave zero rows")

    # The closed-gate legacy path is a second way into the same ledger, and privacy does not
    # care which door a row came through: it must stop at exactly the same stamps.  Both of
    # its rows also have to be one transaction — two independent writes let a delete land in
    # between and leave half a turn behind.
    legacy_sid = "w204-legacy-stamped"
    await _seed_conversation(legacy_sid)
    await client.delete(f"/sync/conversations/{legacy_sid}")
    result = await database.append_legacy_turn_if_not_deleted(legacy_sid, "u", "a", "m")
    require(result.get("path") == "tombstoned" and result.get("reason") == "session",
            f"the closed-gate legacy path ignored the session stamp: {result}")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = $1", legacy_sid) == 0,
        "a refused legacy write still left ledger rows")
    generation = await _pool_fetchval("SELECT reset_generation FROM deletion_epoch")
    result = await database.append_legacy_turn_if_not_deleted(
        "w204-legacy-gen", "u", "a", "m", reset_generation=generation - 1)
    require(result.get("path") == "tombstoned" and result.get("reason") == "reset",
            f"the closed-gate legacy path ignored a stale generation: {result}")
    live_sid = "w204-legacy-live"
    await _seed_conversation(live_sid)
    result = await database.append_legacy_turn_if_not_deleted(live_sid, "u", "a", "m")
    require(result.get("ok") is True, f"an unstamped legacy write must land: {result}")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = $1", live_sid) == 2,
        "the legacy path must write both rows")
    legacy_source = re.search(
        r"async def append_legacy_turn_if_not_deleted\(.*?(?=\nasync def |\ndef )",
        (ROOT / "database.py").read_text(encoding="utf-8"), re.S)
    require(legacy_source and legacy_source.group(0).count("conn.transaction()") == 1
            and "save_message(" not in legacy_source.group(0),
            "the legacy pair must land in one transaction, not two independent save_message calls")
    main_source = (ROOT / "main.py").read_text(encoding="utf-8")
    require("append_legacy_turn_if_not_deleted(" in main_source
            and "await save_message(session_id," not in main_source,
            "the closed-gate branch still calls save_message directly, bypassing the stamps")
    passed("T-W2-04-8 session stamps, turn stamps and stale generations all stop the write")
    begin("T-W2-04-9")

    # ---- 9. interleaved delete vs in-flight write: one deterministic outcome
    await _w204_reset_tables()
    race_sid = "w204-race"
    await _seed_conversation(race_sid)
    reached_write = asyncio.Event()
    release_write = asyncio.Event()
    original_status = database._tombstone_status_tx

    async def _paused_status(conn, session_id, *args, **kwargs):
        # Runs inside the real production transaction, after the real stamp lookup,
        # while the real session lock is still held.
        outcome = await original_status(conn, session_id, *args, **kwargs)
        if session_id == race_sid:
            reached_write.set()
            await release_write.wait()
        return outcome

    with patch.object(database, "_tombstone_status_tx", _paused_status):
        writer = asyncio.create_task(
            database.append_turn_events_atomic(race_sid, "u", "a", "m", turn_key="rk"))
        deleter = None
        try:
            await asyncio.wait_for(reached_write.wait(), timeout=15)
            deleter = asyncio.create_task(database.sync_delete_conversation(race_sid))
            await asyncio.sleep(0.6)
            require(not deleter.done(),
                    "the delete did not wait for the in-flight write: the session lock is missing")
            blocked = await _pool_fetchval(
                "SELECT COUNT(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'")
            require(blocked >= 1,
                    "expected the deleting connection to be parked on an advisory lock")
        finally:
            # 无论断言过没过，都要放行被暂停的写入：它正握着一条连接和一个未结事务，
            # 不放行的话失败会变成挂起，报不出红点（收工时连接池也关不掉）。
            release_write.set()
            await asyncio.wait_for(writer, timeout=20)
            if deleter is not None:
                await asyncio.wait_for(deleter, timeout=20)
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = $1", race_sid) == 0,
        "the interleaved race left ledger rows behind: delete must win the final state")
    require(await _has_session_tombstone(race_sid),
            "the interleaved race lost the session tombstone")
    passed("T-W2-04-9 an interleaved delete and ledger write serialize to one clean final state")


def _backup_zip(conversations: list, projects=()) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("conversations.json", json.dumps(conversations, ensure_ascii=False))
        zf.writestr("projects.json", json.dumps(list(projects), ensure_ascii=False))
    return buf.getvalue()


async def test_w2_04_no_resurrection(client: httpx.AsyncClient) -> None:
    """T-W2-04-10..11: no ordinary sync may resurrect; only backup restore lifts a stamp."""
    begin("T-W2-04-10")
    # ---- 10. every ordinary write channel refuses a deleted conversation ----
    await _w204_reset_tables()
    dead = "w204-dead"
    await _seed_conversation(dead, messages=[("w204-dead-m1", "user", "u", "dk")],
                             events=[("user", "u", "dk")])
    await client.delete(f"/sync/conversations/{dead}")

    response = await client.post("/sync/conversations", json={"id": dead, "title": "back?"})
    require(response.status_code == 410 and response.json().get("code") == "deleted",
            f"conversation POST resurrected a deleted id: {response.status_code} {response.text}")
    response = await client.put(f"/sync/conversations/{dead}", json={"title": "back?"})
    require(response.status_code == 410 and response.json().get("code") == "deleted",
            f"legacy PUT resurrected a deleted id: {response.status_code}")
    response = await client.put(f"/sync/conversations/{dead}/messages/w204-dead-m9",
                                json={"role": "user", "content": "back?"})
    require(response.status_code == 410 and response.json().get("code") == "deleted",
            f"single-message PUT resurrected a deleted conversation: {response.status_code}")
    response = await client.put(f"/sync/conversations/{dead}",
                                json={"title": "back?", "messages": [
                                    {"id": "w204-dead-m8", "role": "user", "content": "x"}]})
    require(response.status_code == 410, "legacy full replace resurrected a deleted conversation")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM chat_conversations WHERE id = $1", dead) == 0,
        "a refused write still created the conversation")

    alive = "w204-alive"
    response = await client.post("/sync/import", json={
        "conversations": [
            {"id": dead, "title": "back?", "messages": []},
            {"id": alive, "title": "healthy", "messages": [
                {"id": "w204-alive-m1", "role": "user", "content": "hi"}]},
        ],
        "projects": [],
    })
    require(response.status_code == 200, "import must stay 200 for per-entity rejects")
    body = response.json()
    dead_rejects = [d for d in body["rejected_details"]
                    if d["id"] == dead and d["code"] == "deleted"]
    require(dead_rejects, f"import must reject a deleted conversation with code=deleted: {body['rejected_details']}")
    require(alive in body["imported_conversation_ids"],
            "a deleted sibling must not block healthy entities in the same batch")

    # a stamped message id inside a still-alive conversation
    live = "w204-live"
    await _seed_conversation(live, messages=[("w204-live-m1", "user", "u1", "lk1"),
                                             ("w204-live-m2", "assistant", "a1", "lk1")],
                             events=[("user", "u1", "lk1"), ("assistant", "a1", "lk1")])
    await client.delete(f"/sync/conversations/{live}/messages/w204-live-m2")
    response = await client.put(f"/sync/conversations/{live}/messages/w204-live-m2",
                                json={"role": "assistant", "content": "back?", "turnKey": "lk1"})
    require(response.status_code == 410 and response.json().get("code") == "message_deleted",
            f"a stamped message id must be refused: {response.status_code} {response.text}")
    require(await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM chat_conversations WHERE id = $1)", live),
        "a message-level 410 must never take down the whole conversation")
    # full replace / import must filter that id but keep the rest
    response = await client.put(f"/sync/conversations/{live}", json={
        "title": "still here", "messages": [
            {"id": "w204-live-m1", "role": "user", "content": "u1"},
            {"id": "w204-live-m2", "role": "assistant", "content": "back?"},
            {"id": "w204-live-m3", "role": "user", "content": "u2"},
        ]})
    require(response.status_code == 200,
            f"a stamped message must not fail the whole replace: {response.status_code} {response.text}")
    require(response.json().get("skipped_deleted_messages") == ["w204-live-m2"],
            f"the replace must name the message ids it refused to restore: {response.text}",
            tag="T-W2-04-10-replace-names")
    ids = sorted(r["id"] for r in await _pool_fetch(
        "SELECT id FROM chat_messages WHERE conversation_id = $1", live))
    require(ids == ["w204-live-m1", "w204-live-m3"],
            f"the stamped message came back through the replace channel: {ids}",
            tag="T-W2-04-10-replace-state")

    # ---- the one and only place a stamp is lifted: explicit backup restore --
    backup = _backup_zip([
        {"id": dead, "title": "restored", "messages": [
            {"id": "w204-dead-m1", "role": "user", "content": "restored-body"}]},
        {"id": live, "title": "restored-live", "messages": [
            {"id": "w204-live-m2", "role": "assistant", "content": "restored-a1"}]},
    ])
    response = await client.post("/sync/import-backup",
                                 files={"file": ("backup.zip", backup, "application/zip")})
    require(response.status_code == 200, f"backup restore failed: {response.status_code} {response.text}")
    require(not await _has_session_tombstone(dead),
            "an explicit backup restore must lift the session stamp")
    require(not await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM message_tombstones WHERE session_id = $1)", live),
        "an explicit backup restore must lift the message stamps of the restored conversation")
    require(await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM chat_messages WHERE id = 'w204-dead-m1')"),
        "the restored conversation's messages are missing")
    result = await database.append_turn_events_atomic(dead, "u", "a", "m", turn_key="dk-new")
    require(result.get("ok") is True,
            f"a restored conversation must accept new ledger writes again: {result}")

    # restore must be atomic per conversation: a mid-way failure keeps the old stamp and data
    atomic = "w204-restore-atomic"
    await _seed_conversation(atomic, messages=[("w204-ra-m1", "user", "old-body", "rk")],
                             events=[("user", "old-body", "rk")])
    await client.delete(f"/sync/conversations/{atomic}")
    await _pool_execute(
        """
        CREATE OR REPLACE FUNCTION w204_fail_restore_msg() RETURNS trigger AS $fn$
        BEGIN
            IF NEW.conversation_id = 'w204-restore-atomic'
            THEN RAISE EXCEPTION 'W2_04_INJECTED_RESTORE_FAILURE'; END IF;
            RETURN NEW;
        END; $fn$ LANGUAGE plpgsql
        """
    )
    await _pool_execute("DROP TRIGGER IF EXISTS w204_fail_restore_msg_trg ON chat_messages")
    await _pool_execute(
        "CREATE TRIGGER w204_fail_restore_msg_trg BEFORE INSERT ON chat_messages "
        "FOR EACH ROW EXECUTE FUNCTION w204_fail_restore_msg()"
    )
    try:
        capture = io.StringIO()
        with redirect_stdout(capture), redirect_stderr(io.StringIO()):
            await client.post("/sync/import-backup", files={"file": (
                "backup.zip",
                _backup_zip([{"id": atomic, "title": "half", "messages": [
                    {"id": "w204-ra-m2", "role": "user", "content": "new-body"}]}]),
                "application/zip")})
        require(await _has_session_tombstone(atomic),
                "a failed restore must leave the stamp in place: unstamping is not a separate commit")
        require(await _pool_fetchval(
            "SELECT COUNT(*) FROM chat_conversations WHERE id = $1", atomic) == 0,
            "a failed restore must not leave half-restored metadata behind")
        passed("T-W2-04-10 no ordinary channel resurrects; only an explicit backup restore does, atomically")
        begin("T-W2-04-11")
    finally:
        await _pool_execute("DROP TRIGGER IF EXISTS w204_fail_restore_msg_trg ON chat_messages")
        await _pool_execute("DROP FUNCTION IF EXISTS w204_fail_restore_msg()")

    # ---- 11. reset stamps the union of all four original-copy tables --------
    await _w204_reset_tables()
    await _truncate("memories", "calendar_pages")
    await _seed_conversation("w204-f", messages=[("w204-f-m1", "user", "u", "fk")])
    await _pool_execute(
        "INSERT INTO conversations (session_id, role, content, model, scope_known) "
        "VALUES ('w204-g', 'user', 'g-body', 'm', TRUE)")
    await _pool_execute(
        "INSERT INTO memory_extraction_state (session_id, last_extracted_message_id) "
        "VALUES ('w204-h', 0)")
    await _pool_execute(
        "INSERT INTO compression_summaries (conversation_id, summary, msg_count) "
        "VALUES ('w204-i', 'orphan-summary', 1)")
    for index in range(3):
        await _pool_execute(
            "INSERT INTO memories (content, importance) VALUES ($1, 5)", f"w204-keep-mem-{index}")
    await _pool_execute(
        "INSERT INTO calendar_pages (date, type, diary) VALUES ('2026-08-14', 'day', 'keep-page')")
    await _upsert_config("memory_enabled", "true")
    epoch_before = await _pool_fetchval("SELECT reset_generation FROM deletion_epoch")

    response = await _reset_all(client)
    require(response.status_code == 200, f"reset failed: {response.status_code} {response.text}")
    body = response.json()
    require("purged_events" in body and "purged_extraction_state" in body,
            f"reset must report what it purged: {body}")
    for table, column, value in (("chat_conversations", "id", "w204-f"),
                                 ("conversations", "session_id", "w204-g"),
                                 ("memory_extraction_state", "session_id", "w204-h"),
                                 ("compression_summaries", "conversation_id", "w204-i")):
        require(await _pool_fetchval(
            f"SELECT COUNT(*) FROM {table} WHERE {column} = $1", value) == 0,
            f"reset left rows behind in {table}")
    for sid in ("w204-f", "w204-g", "w204-h", "w204-i"):
        require(await _has_session_tombstone(sid),
                f"reset must stamp {sid}: the union of all four tables, not just one")
        require(await _source_rev(sid) == 1, f"reset must bump the source rev of {sid}")
    require(await _pool_fetchval("SELECT reset_generation FROM deletion_epoch") == epoch_before + 1,
            "reset must advance the deletion epoch so in-flight requests are refused")
    require(await _pool_fetchval("SELECT COUNT(*) FROM memories") == 3,
            "reset must keep memories")
    require(await _pool_fetchval("SELECT COUNT(*) FROM calendar_pages") == 1,
            "reset must keep calendar pages")
    require(await _config_row("memory_enabled") == "true",
            "reset must keep gateway configuration")
    passed("T-W2-04-11 reset stamps the union of every original-copy table and advances the epoch")


def _single_statement_snapshot(source: str, func_name: str) -> str:
    """Return the body of func_name, for asserting it reads body+rev in ONE statement."""
    match = re.search(rf"async def {func_name}\(.*?(?=\nasync def |\ndef )", source, re.S)
    require(match, f"{func_name} not found for the snapshot guard")
    return match.group(0)


async def test_w2_04_background_snapshots(client: httpx.AsyncClient) -> None:
    """T-W2-04-12..14: extraction and day-page snapshot/recompute contracts."""
    begin("T-W2-04-12")
    db_source = (ROOT / "database.py").read_text(encoding="utf-8")

    # ---- 12/13 part one: body and rev must come from ONE statement ---------
    # A two-query design ("read messages, then read revs") has a window where a
    # delete lands between them, producing the one forbidden combination:
    # stale body + fresh rev, which then passes the save-time comparison.
    for func in ("get_recent_conversation", "get_chat_messages_for_date"):
        body = _single_statement_snapshot(db_source, func)
        require("session_source_rev" in body and "deletion_epoch" in body,
                f"{func} must return source_rev and reset_generation itself, not via a second query")
        statements = re.findall(r"(?:fetch|fetchrow|fetchval)\s*\(", body)
        require(len(statements) == 1,
                f"{func} must read body+rev+generation in a single statement, found {len(statements)} reads")
    passed("T-W2-04-12 material readers take body, source rev and generation in one snapshot")
    begin("T-W2-04-13")

    # ---- 12 part two: save compares under the same locks -------------------
    await _w204_reset_tables()
    await _truncate("memories")
    src_a, src_b = "w204-src-a", "w204-src-b"
    for sid in (src_a, src_b):
        await _seed_conversation(sid, events=[("user", f"body-{sid}", f"{sid}-k")])

    snapshot = await database.snapshot_recent_conversation(limit=20)
    require(snapshot["sources"], "the extraction snapshot must record its source sessions")
    require(set(snapshot["sources"]) >= {src_a, src_b},
            f"snapshot must cover every source session it read: {snapshot['sources']}")

    async def _save_one(conn):
        await database._insert_memory_tx(conn, content="w204-should-not-land", importance=5,
                                         source_session=src_a)
        return "saved"

    await client.delete(f"/sync/conversations/{src_a}")
    pool = await database.get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            status, _ = await database.save_if_sources_unchanged(conn, snapshot, _save_one)
    require(status == "changed",
            f"a save must be refused once one of its sources changed, got {status}")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM memories WHERE content = 'w204-should-not-land'") == 0,
        "a refused save still wrote memories")

    # an unchanged snapshot still saves
    fresh = await database.snapshot_recent_conversation(limit=20)
    async with pool.acquire() as conn:
        async with conn.transaction():
            status, _ = await database.save_if_sources_unchanged(
                conn, fresh,
                lambda c: database._insert_memory_tx(c, content="w204-should-land",
                                                     importance=5, source_session=src_b))
    require(status == "saved", f"an unchanged snapshot must save, got {status}")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM memories WHERE content = 'w204-should-land'") == 1,
        "an unchanged snapshot failed to save")

    # a reset also invalidates an in-flight snapshot
    stale = await database.snapshot_recent_conversation(limit=20)
    await _reset_all(client)
    async with pool.acquire() as conn:
        async with conn.transaction():
            status, _ = await database.save_if_sources_unchanged(conn, stale, _save_one)
    require(status == "changed", f"a reset must invalidate every in-flight snapshot, got {status}")

    # Comparing revisions is only safe if the save actually waits for a delete that is
    # already in flight.  Without the shared session lock the save can read the revision
    # *before* the delete commits, match its snapshot, and save material the delete is
    # about to erase — the comparison passes and the leak happens anyway.
    await _w204_reset_tables()
    await _truncate("memories")
    lock_sid = "w204-lock-race"
    await _seed_conversation(lock_sid, events=[("user", "lock-body", "lk")])
    locked_snapshot = await database.snapshot_recent_conversation(limit=20)
    reached_delete = asyncio.Event()
    release_delete = asyncio.Event()
    original_stamp = database._stamp_session_tx

    async def _paused_stamp(conn, session_id):
        # Runs inside the real delete transaction, while it holds the exclusive session lock.
        await original_stamp(conn, session_id)
        if session_id == lock_sid:
            reached_delete.set()
            await release_delete.wait()

    async def _save_under_lock():
        async with pool.acquire() as conn:
            async with conn.transaction():
                return await database.save_if_sources_unchanged(
                    conn, locked_snapshot,
                    lambda c: database._insert_memory_tx(
                        c, content="w204-lockrace-mem", importance=5, source_session=lock_sid),
                )

    save_status = None
    with patch.object(database, "_stamp_session_tx", _paused_stamp):
        deleter = asyncio.create_task(database.sync_delete_conversation(lock_sid))
        saver = None
        try:
            await asyncio.wait_for(reached_delete.wait(), timeout=15)
            saver = asyncio.create_task(_save_under_lock())
            await asyncio.sleep(0.6)
            require(not saver.done(),
                    "the save did not wait for the in-flight delete: the shared session lock is missing")
        finally:
            release_delete.set()
            await asyncio.wait_for(deleter, timeout=20)
            if saver is not None:
                save_status, _ = await asyncio.wait_for(saver, timeout=20)
    require(save_status == "changed",
            f"a save released after the delete committed must see the new revision, got {save_status}")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM memories WHERE content = 'w204-lockrace-mem'") == 0,
        "the save landed material from a conversation the user had just deleted")
    passed("T-W2-04-13 saves are refused when any source session changed or a reset intervened")
    begin("T-W2-04-14")

    # ---- 14. calendar three-state double check (W2-06a hook) ---------------
    await _w204_reset_tables()
    await _truncate("calendar_pages")
    day = "2026-08-13"
    day_obj = date.fromisoformat(day)
    conv_x, conv_y = "w204-cal-x", "w204-cal-y"
    for sid, body in ((conv_x, "cal-body-x"), (conv_y, "cal-body-y")):
        await _seed_conversation(sid)
        await _pool_execute(
            "INSERT INTO chat_messages (id, conversation_id, role, content, time, turn_key) "
            "VALUES ($1, $2, 'user', $3, $4, $5)",
            f"{sid}-m1", sid, body, day_obj, f"{sid}-k",
        )
        await _pool_execute(
            "INSERT INTO conversations (session_id, role, content, model, turn_key, scope_known, created_at) "
            "VALUES ($1, 'user', $2, 'm', $3, TRUE, $4)",
            sid, body, f"{sid}-k", day_obj,
        )

    async def _material_agreement(date_str):
        """chat_messages readers and the ledger must agree on 'is there material'."""
        rows = await database.get_chat_messages_for_date(date_str)
        ledger = await _pool_fetchval(
            f"SELECT COUNT(*) FROM conversations WHERE created_at::date = $1 "
            f"AND {database.CONVERSATIONS_GLOBAL_SCOPE}", date.fromisoformat(date_str))
        return bool(rows), bool(ledger)

    chat_has, ledger_has = await _material_agreement(day)
    require(chat_has and ledger_has,
            f"seeded day must have material on both sides: chat={chat_has} ledger={ledger_has}")
    # delete one of two conversations: material remains on both sides
    await client.delete(f"/sync/conversations/{conv_x}")
    chat_has, ledger_has = await _material_agreement(day)
    require(chat_has == ledger_has == True,
            f"after deleting one of two, both sides must still see material: {chat_has} {ledger_has}")
    # delete the last one: both sides go empty together
    await client.delete(f"/sync/conversations/{conv_y}")
    chat_has, ledger_has = await _material_agreement(day)
    require(chat_has == ledger_has == False,
            f"after deleting the last conversation both sides must be empty: {chat_has} {ledger_has}")
    passed("T-W2-04-14 chat-message and ledger material views stay in agreement across deletes")


async def test_w2_04_privacy_and_contracts(client: httpx.AsyncClient) -> None:
    """T-W2-04-15..17: observability sentinels, structural contracts, legacy guard counts."""
    begin("T-W2-04-15")
    # ---- 15. no identifier or exception body escapes any delete path -------
    await _w204_reset_tables()
    secret_sid = f"W204_SID_{uuid.uuid4().hex}"
    secret_key = f"W204_TURNKEY_{uuid.uuid4().hex}"
    secret_title = f"W204_TITLE_{uuid.uuid4().hex}"
    await _pool_execute(
        "INSERT INTO chat_conversations (id, title) VALUES ($1, $2)", secret_sid, secret_title)
    await _pool_execute(
        "INSERT INTO chat_messages (id, conversation_id, role, content, turn_key) "
        "VALUES ('w204-sec-m1', $1, 'user', 'body', $2)", secret_sid, secret_key)
    await _pool_execute(
        "INSERT INTO conversations (session_id, role, content, model, turn_key, scope_known) "
        "VALUES ($1, 'user', 'body', 'm', $2, TRUE)", secret_sid, secret_key)

    secrets = (secret_sid, secret_key, secret_title)
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        r_msg = await client.delete(f"/sync/conversations/{secret_sid}/messages/w204-sec-m1")
        r_write = await database.append_turn_events_atomic(
            secret_sid, "u", "a", "m", turn_key=secret_key, reset_generation=-1)
        r_conv = await client.delete(f"/sync/conversations/{secret_sid}")
        r_410 = await client.post("/sync/conversations", json={"id": secret_sid, "title": "x"})
        r_reset = await _reset_all(client)
    logs = out.getvalue() + err.getvalue()
    require(r_write.get("path") == "tombstoned", f"stale-generation write should be refused: {r_write}")
    for label, text in (("message delete", r_msg.text), ("conversation delete", r_conv.text),
                        ("410 response", r_410.text), ("reset", r_reset.text), ("logs", logs)):
        for secret in secrets:
            require(secret not in text,
                    f"{label} leaked an identifier read from the database ({secret[:12]}…)")
    events = [ln.strip() for ln in logs.splitlines() if ln.startswith("event=")]
    require(events, f"the delete paths must still emit structured events: {logs[:200]!r}")
    for event in events:
        for secret in secrets:
            require(secret not in event, f"a structured event carried an identifier: {event}")

    # the one sanctioned exception: /sync/import echoes back the ids the caller just submitted
    submitted = f"w204-echo-{uuid.uuid4().hex[:8]}"
    response = await client.post("/sync/import", json={
        "conversations": ["not-a-dict", {"id": submitted, "title": "t", "messages": []}],
        "projects": [],
    })
    require(submitted in response.text,
            "the import receipt must echo submitted ids so callers can reconcile")
    passed("T-W2-04-15 delete paths leak no identifiers, bodies or exception text")
    begin("T-W2-04-16")

    # ---- 16. structural contracts -----------------------------------------
    db_source = (ROOT / "database.py").read_text(encoding="utf-8")
    main_source = (ROOT / "main.py").read_text(encoding="utf-8")

    # every ledger DELETE is scoped by session_id（只在 Python 定界符 " 处收尾，
    # SQL 里的单引号常量照收，否则带常量的语句只能被看到前半截）
    for statement in re.findall(r"DELETE FROM conversations[^\"]*", db_source):
        flat = " ".join(statement.split())
        require("session_id" in flat, f"a ledger DELETE is not scoped by session_id: {flat}")

    # the global-scope predicate is referenced, never hand-written
    hand_written = re.findall(r"scope_known = TRUE AND project_id IS NULL", db_source)
    require(len(hand_written) == 1,
            f"CONVERSATIONS_GLOBAL_SCOPE must be referenced, not re-typed ({len(hand_written)} copies)")

    # advisory locks only ever appear inside an explicit transaction helper
    for helper in ("_lock_global_shared", "_lock_global_exclusive",
                   "_lock_session", "_lock_sessions_shared"):
        require(helper in db_source, f"lock helper {helper} is missing")
    lock_calls = re.findall(r"pg_advisory_xact_lock\w*", db_source)
    require(lock_calls, "no advisory locks found at all")
    lock_sites = re.findall(r"async def (_lock_\w+)\(", db_source)
    require(len(lock_calls) <= len(lock_sites) + 1,
            f"advisory locks are being hand-rolled outside the lock helpers: {lock_calls}")

    # restore is the single place a stamp is lifted
    unstamp = re.findall(r"DELETE FROM (?:session|turn|message)_tombstones", db_source)
    require(unstamp, "nothing ever lifts a stamp — backup restore cannot work")
    restore_body = _single_statement_snapshot.__doc__ and re.search(
        r"async def _restore_conversation_tx\(.*?(?=\nasync def |\ndef )", db_source, re.S)
    require(restore_body, "_restore_conversation_tx must exist as the only un-stamping path")
    for statement in unstamp:
        require(statement in restore_body.group(0),
                f"a stamp is lifted outside _restore_conversation_tx: {statement}")

    # conn-aware transaction primitives never grab a second connection or call outward
    for primitive in re.findall(r"async def (_\w+_tx)\(", db_source):
        body = re.search(rf"async def {primitive}\(.*?(?=\nasync def |\ndef )", db_source, re.S)
        if not body:
            continue
        text = body.group(0)
        require("pool.acquire" not in text and "get_pool()" not in text,
                f"{primitive} takes its own connection — it must reuse the caller's transaction")
        for outward in ("get_embedding", "extract_memories", "web_search", "httpx"):
            require(outward not in text,
                    f"{primitive} makes an outward call ({outward}) while holding locks")

    require('{"error": "删除失败"}' in main_source or '"删除失败"' in main_source,
            "the delete routes must use a fixed safe crash message")
    passed("T-W2-04-16 locks, scoped deletes, single un-stamp path and lock-free primitives all hold")
    begin("T-W2-04-17")

    # ---- 17. the 107 inherited guards are untouched -------------------------
    inherited = {"T-S": 34, "T-W1-01-": 4, "T-W1-06-": 4, "T-W1-08-": 6,
                 "T-W2-01-": 12, "T-W2-02-": 22, "T-W2-03-": 25}
    for prefix, expected in inherited.items():
        actual = len([name for name in PASSED if name.startswith(prefix)])
        require(actual == expected,
                f"inherited guard count for {prefix} changed: {actual} != {expected}")
    require(sum(inherited.values()) == 107, "the inherited baseline must stay at 107")
    passed("T-W2-04-17 all 107 inherited guards still ran and still pass unchanged")


async def test_w2_04_concurrency_and_compression(client: httpx.AsyncClient) -> None:
    """T-W2-04-18..20: per-session locking granularity, batch atomicity, compression rev."""
    begin("T-W2-04-18")
    # ---- 18. different sessions never serialize against each other ---------
    await _w204_reset_tables()
    sid_a, sid_b = "w204-par-a", "w204-par-b"
    await _seed_conversation(sid_a)
    await _seed_conversation(sid_b)
    reached_a = asyncio.Event()
    release_a = asyncio.Event()
    original_status = database._tombstone_status_tx

    async def _hold_a(conn, session_id, *args, **kwargs):
        outcome = await original_status(conn, session_id, *args, **kwargs)
        if session_id == sid_a:
            reached_a.set()
            await release_a.wait()
        return outcome

    with patch.object(database, "_tombstone_status_tx", _hold_a):
        writer_a = asyncio.create_task(
            database.append_turn_events_atomic(sid_a, "u", "a", "m", turn_key="pk"))
        result_b, over_locked = None, False
        try:
            await asyncio.wait_for(reached_a.wait(), timeout=15)
            try:
                # B must finish while A still holds its own session lock.  If ordinary writes
                # took the GLOBAL exclusive lock, or shared one session key, this would hang.
                result_b = await asyncio.wait_for(
                    database.append_turn_events_atomic(sid_b, "u", "a", "m", turn_key="pk"),
                    timeout=8,
                )
            except asyncio.TimeoutError:
                over_locked = True
        finally:
            # 同 T-9：先放行 A，再断言。A 还握着连接和未结事务时抛断言会变成挂起。
            release_a.set()
            await asyncio.wait_for(writer_a, timeout=15)
        require(not over_locked, "session B blocked behind session A: ordinary writes are over-locking")
        require(result_b.get("ok") is True, f"session B failed while A was held: {result_b}")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = $1", sid_b) == 2,
        "session B's turn did not land")
    passed("T-W2-04-18 ordinary writes lock per session, so unrelated sessions never queue")
    begin("T-W2-04-19")

    # ---- 19. memory batches are atomic and take no outward calls under lock -
    await _w204_reset_tables()
    await _truncate("memories")
    batch_sid = "w204-batch"
    await _seed_conversation(batch_sid, events=[("user", "batch-body", "bk")])
    snapshot = await database.snapshot_recent_conversation(limit=20)
    await _pool_execute(
        """
        CREATE OR REPLACE FUNCTION w204_fail_second_memory() RETURNS trigger AS $fn$
        BEGIN
            IF NEW.content = 'w204-batch-second'
            THEN RAISE EXCEPTION 'W2_04_INJECTED_BATCH_FAILURE'; END IF;
            RETURN NEW;
        END; $fn$ LANGUAGE plpgsql
        """
    )
    await _pool_execute("DROP TRIGGER IF EXISTS w204_fail_second_memory_trg ON memories")
    await _pool_execute(
        "CREATE TRIGGER w204_fail_second_memory_trg BEFORE INSERT ON memories "
        "FOR EACH ROW EXECUTE FUNCTION w204_fail_second_memory()"
    )
    outward_calls = []

    async def _forbidden_outward(*args, **kwargs):
        outward_calls.append("outward")
        raise AssertionError("an outward call was made while holding the save locks")

    async def _save_batch(conn):
        await database._insert_memory_tx(conn, content="w204-batch-first", importance=5,
                                         source_session=batch_sid)
        await database._insert_memory_tx(conn, content="w204-batch-second", importance=5,
                                         source_session=batch_sid)
        return "saved"

    pool = await database.get_pool()
    try:
        with patch.object(database, "get_embedding", _forbidden_outward):
            failed = False
            try:
                async with pool.acquire() as conn:
                    async with conn.transaction():
                        await database.save_if_sources_unchanged(conn, snapshot, _save_batch)
            except Exception as exc:
                failed = True
                require("W2_04_INJECTED_BATCH_FAILURE" in str(exc),
                        f"the batch failed for an unexpected reason: {exc}")
        require(failed, "the injected batch failure did not propagate")
        require(not outward_calls, "an embedding call happened inside the locked save")
        require(await _pool_fetchval(
            "SELECT COUNT(*) FROM memories WHERE content LIKE 'w204-batch-%'") == 0,
            "the first memory of a failed batch survived: the batch is not atomic")
        passed("T-W2-04-19 memory batches commit all-or-nothing with no outward calls under lock")
        begin("T-W2-04-20")
    finally:
        await _pool_execute("DROP TRIGGER IF EXISTS w204_fail_second_memory_trg ON memories")
        await _pool_execute("DROP FUNCTION IF EXISTS w204_fail_second_memory()")

    # ---- 20. compression summaries follow the source revision --------------
    await _w204_reset_tables()
    comp_sid = "w204-comp"
    await _seed_conversation(
        comp_sid,
        messages=[("w204-comp-u1", "user", "u1", "ck1"),
                  ("w204-comp-a1", "assistant", "a1", "ck1"),
                  ("w204-comp-u2", "user", "u2", "ck2")],
        events=[("user", "u1", "ck1"), ("assistant", "a1", "ck1")],
        summaries=1,
    )
    await _seed_divider(comp_sid, "w204-comp-d1", summary="auto-comp")
    await _seed_divider(comp_sid, "w204-comp-h1", summary="handoff-comp", handoff=True)

    conv = await client.get(f"/sync/conversations/{comp_sid}")
    require(conv.status_code == 200, "reading the conversation failed")
    rev_before = conv.json().get("source_rev")
    require(rev_before == 0, f"a untouched conversation must report source_rev 0, got {rev_before}")

    response = await client.delete(f"/sync/conversations/{comp_sid}/messages/w204-comp-a1")
    rev_after = response.json()["source_rev"]
    require(rev_after == rev_before + 1, f"the delete must advance the rev: {rev_before} -> {rev_after}")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM compression_summaries WHERE conversation_id = $1", comp_sid) == 0,
        "the delete must clear the internal compression summaries")
    require(await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM chat_messages WHERE id = 'w204-comp-h1')"),
        "the handoff divider must survive")

    # a summary computed from the pre-delete material is refused
    response = await client.post("/admin/compression-summary", json={
        "conversation_id": comp_sid, "summary": "stale-summary",
        "msg_count": 2, "expected_source_rev": rev_before,
    })
    require(response.status_code == 409 and response.json() == {
        "error": "对话素材已变化", "code": "sources_changed"},
        f"a stale compression summary must be refused with 409: {response.status_code} {response.text}")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM compression_summaries WHERE conversation_id = $1", comp_sid) == 0,
        "a refused summary still wrote a row")

    # an auto-compression divider carrying the stale rev is refused the same way
    response = await client.put(f"/sync/conversations/{comp_sid}/messages/w204-comp-d9", json={
        "role": "divider", "content": "", "summary": "stale-divider",
        "summarySourceRev": rev_before,
    })
    require(response.status_code == 409 and response.json().get("code") == "sources_changed",
            f"a stale auto divider must be refused: {response.status_code} {response.text}")
    response = await client.put(f"/sync/conversations/{comp_sid}/messages/w204-comp-d8", json={
        "role": "divider", "content": "", "summary": "no-rev-divider",
    })
    require(response.status_code == 409,
            f"an auto divider without a source rev must be refused: {response.status_code}")
    # True == 1 in Python: a bool must never be accepted as a revision number.
    response = await client.put(f"/sync/conversations/{comp_sid}/messages/w204-comp-d6", json={
        "role": "divider", "content": "", "summary": "bool-rev", "summarySourceRev": True})
    require(response.status_code == 409,
            f"a boolean source rev must be refused, not silently read as 1: {response.status_code}")
    response = await client.put(f"/sync/conversations/{comp_sid}", json={"title": "t", "messages": [
        {"id": "w204-comp-d5", "role": "divider", "content": "", "summary": "bool-rev",
         "summarySourceRev": True}]})
    require("w204-comp-d5" in (response.json().get("skipped_stale_summaries") or []),
            f"the batch channel must refuse a boolean rev too: {response.text}")

    # recomputing against the current rev works
    response = await client.post("/admin/compression-summary", json={
        "conversation_id": comp_sid, "summary": "fresh-summary",
        "msg_count": 1, "expected_source_rev": rev_after,
    })
    require(response.status_code == 200,
            f"a summary at the current rev must be accepted: {response.status_code} {response.text}")

    # once the conversation itself is gone, both channels are 410
    await client.delete(f"/sync/conversations/{comp_sid}")
    response = await client.post("/admin/compression-summary", json={
        "conversation_id": comp_sid, "summary": "after-delete",
        "msg_count": 1, "expected_source_rev": rev_after + 1,
    })
    require(response.status_code == 410, f"summaries for a deleted conversation must be 410: {response.status_code}")
    response = await client.put(f"/sync/conversations/{comp_sid}/messages/w204-comp-d7", json={
        "role": "divider", "content": "", "summary": "after-delete", "summarySourceRev": rev_after + 1,
    })
    require(response.status_code == 410, f"dividers for a deleted conversation must be 410: {response.status_code}")
    passed("T-W2-04-20 compression copies are purged, version-gated, and dead after deletion")


async def test_w2_04_consistent_reads(client: httpx.AsyncClient) -> None:
    """T-W2-04-21, 26: reads that feed Chat and handoff must come from one snapshot."""
    begin("T-W2-04-21")
    # ---- 21. sync_get_conversation: never "pre-delete body + post-delete rev" ----
    # That one combination is the dangerous one: Chat compresses the stale body, stamps it
    # with the fresh rev, and the server's 409 check waves the result through.
    await _w204_reset_tables()
    snap_sid = "w204-readsnap"
    await _seed_conversation(
        snap_sid,
        messages=[("w204-rs-u1", "user", "body-u1", "rk1"),
                  ("w204-rs-a1", "assistant", "body-a1", "rk1")],
        events=[("user", "body-u1", "rk1"), ("assistant", "body-a1", "rk1")],
    )
    original_rev_tx = database._source_rev_tx
    fired = []

    async def _delete_before_rev(conn, session_id):
        # Runs inside the real read, after the messages are already in hand.
        if session_id == snap_sid and not fired:
            fired.append(True)
            await database.sync_delete_message(snap_sid, "w204-rs-a1")
        return await original_rev_tx(conn, session_id)

    with patch.object(database, "_source_rev_tx", _delete_before_rev):
        result = await database.sync_get_conversation(snap_sid)
    require(fired, "the read-order hook never fired; _source_rev_tx is not the rev seam")
    require(result is not None, "the conversation vanished from a read that should be a snapshot")
    body_ids = sorted(m["id"] for m in result["messages"])
    stale_body = "w204-rs-a1" in body_ids
    fresh_rev = result["source_rev"] >= 1
    require(not (stale_body and fresh_rev),
            f"read returned pre-delete body with post-delete rev: ids={body_ids} rev={result['source_rev']}")

    # a stamped session reads as absent even while its directory row lingers
    ghost = "w204-read-ghost"
    await _pool_execute(
        "INSERT INTO chat_conversations (id, title) VALUES ($1, 'ghost')", ghost)
    await _pool_execute(
        "INSERT INTO session_tombstones (session_id) VALUES ($1)", ghost)
    require(await database.sync_get_conversation(ghost) is None,
            "a stamped conversation must read as absent, not hand its body back out")
    passed("T-W2-04-21 conversation reads take body and revision from one snapshot")
    begin("T-W2-04-26")

    # ---- 26. handoff never carries a deleted conversation's summary forward ----
    await _w204_reset_tables()
    hand_sid = "w204-handoff-src"
    await _seed_conversation(
        hand_sid,
        messages=[("w204-h-u1", "user", "h-u1", "hk1"),
                  ("w204-h-a1", "assistant", "h-a1", "hk1"),
                  ("w204-h-u2", "user", "h-u2", "hk2"),
                  ("w204-h-a2", "assistant", "h-a2", "hk2")],
        summaries=1,
    )
    original_msgs_tx = database._handoff_messages_tx
    hand_fired = []

    async def _delete_before_messages(conn, conv_id):
        # Runs inside the real read, after the compression summary is already in hand.
        if conv_id == hand_sid and not hand_fired:
            hand_fired.append(True)
            await database.sync_delete_conversation(hand_sid)
        return await original_msgs_tx(conn, conv_id)

    with patch.object(database, "_handoff_messages_tx", _delete_before_messages):
        data = await database.get_handoff_data(hand_sid, tail_count=6)
    require(hand_fired, "the handoff hook never fired; _handoff_messages_tx is not the seam")
    if data is not None:
        require(not (data["comp_summary"] and not data["all_messages"]),
                "handoff returned a deleted conversation's summary with no messages behind it")
        require(not (data["comp_summary"] or data["divider_summary"]) or data["all_messages"],
                "handoff carried a summary whose source messages are gone")

    # an already-stamped source hands back nothing at all
    require(await database.get_handoff_data(hand_sid, tail_count=6) is None,
            "a deleted conversation must never be a handoff source")
    passed("T-W2-04-26 handoff reads one snapshot and refuses a deleted source")


async def test_w2_04_turn_stamps_and_late_writes(client: httpx.AsyncClient) -> None:
    """T-W2-04-22..24, 28: turn stamps, delete-before-put, divider copies, non-chat roles."""
    begin("T-W2-04-22")
    # ---- 22. an emptied turn is closed to every write channel --------------
    await _w204_reset_tables()
    tsid = "w204-turnstamp-all"
    await _seed_conversation(
        tsid,
        messages=[("w204-ts-u1", "user", "u1", "tk1"), ("w204-ts-a1", "assistant", "a1", "tk1"),
                  ("w204-ts-u2", "user", "u2", "tk2")],
        events=[("user", "u1", "tk1"), ("assistant", "a1", "tk1"), ("user", "u2", "tk2")],
    )
    await client.delete(f"/sync/conversations/{tsid}/messages/w204-ts-u1")
    await client.delete(f"/sync/conversations/{tsid}/messages/w204-ts-a1")
    require(await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM turn_tombstones WHERE session_id = $1 AND turn_key = 'tk1')", tsid),
        "emptying the turn must stamp it before this guard can mean anything")

    # a brand-new message id reusing the dead turn key is refused
    response = await client.put(f"/sync/conversations/{tsid}/messages/w204-ts-a1-new",
                                json={"role": "assistant", "content": "back?", "turnKey": "tk1"})
    require(response.status_code == 410 and response.json().get("code") == "turn_deleted",
            f"a new id on a stamped turn must be 410/turn_deleted: {response.status_code} {response.text}")
    require(not await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM chat_messages WHERE id = 'w204-ts-a1-new')"),
        "a refused turn write still landed")

    # full replace drops only the dead turn's rows and names them
    response = await client.put(f"/sync/conversations/{tsid}", json={"title": "t", "messages": [
        {"id": "w204-ts-a1-x", "role": "assistant", "content": "dead turn", "turnKey": "tk1"},
        {"id": "w204-ts-u2", "role": "user", "content": "u2", "turnKey": "tk2"},
    ]})
    require(response.status_code == 200, f"full replace must stay 200: {response.text}")
    require("w204-ts-a1-x" in (response.json().get("skipped_deleted_messages") or []),
            f"the replace must name the rows it dropped for a dead turn: {response.text}")
    surviving = sorted(r["id"] for r in await _pool_fetch(
        "SELECT id FROM chat_messages WHERE conversation_id = $1", tsid))
    require(surviving == ["w204-ts-u2"],
            f"the dead turn came back through a full replace: {surviving}")

    # import drops the same rows, keeps the rest, and reports a distinct code
    response = await client.post("/sync/import", json={"projects": [], "conversations": [
        {"id": tsid, "title": "t", "messages": [
            {"id": "w204-ts-a1-y", "role": "assistant", "content": "dead turn", "turnKey": "tk1"},
            {"id": "w204-ts-u2", "role": "user", "content": "u2", "turnKey": "tk2"},
        ]}]})
    require(response.status_code == 200, "import must stay 200 for per-row drops")
    body = response.json()
    turn_rejects = [d for d in body["rejected_details"] if d.get("code") == "turn_deleted"]
    require(turn_rejects and "w204-ts-a1-y" in turn_rejects[0].get("message_ids", []),
            f"import must name the rows it dropped for a dead turn: {body['rejected_details']}")
    require(not await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM chat_messages WHERE id = 'w204-ts-a1-y')"),
        "import resurrected a stamped turn")

    # the closed-gate legacy path knows about turn stamps too
    result = await database.append_legacy_turn_if_not_deleted(tsid, "u", "a", "m", turn_key="tk1")
    require(result.get("path") == "tombstoned" and result.get("reason") == "turn",
            f"the legacy path ignored a turn stamp: {result}")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = $1 AND turn_key = 'tk1'", tsid) == 0,
        "a refused legacy write left ledger rows on a dead turn")
    main_source = (ROOT / "main.py").read_text(encoding="utf-8")
    legacy_call = re.search(r"append_legacy_turn_if_not_deleted\((?:[^)]|\n)*?\)", main_source, re.S)
    require(legacy_call and "turn_key" in legacy_call.group(0),
            "main.py calls the legacy path without turn_key, so turn stamps cannot be seen there")
    passed("T-W2-04-22 an emptied turn is closed to single PUT, full replace, import and legacy")
    begin("T-W2-04-23")

    # ---- 23. DELETE that arrives before the PUT still closes the id -------
    await _w204_reset_tables()
    race_sid = "w204-delete-first"
    await _seed_conversation(race_sid, messages=[("w204-df-keep", "user", "keep", "dk")])
    response = await client.delete(f"/sync/conversations/{race_sid}/messages/w204-df-inflight")
    require(response.status_code == 200, "deleting an unknown id must not error")
    body = response.json()
    require(body["deleted"] is False,
            f"deleting an id the server never saw still reports deleted=false: {body}")
    require(await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM message_tombstones WHERE session_id = $1 AND message_id = $2)",
        race_sid, "w204-df-inflight"),
        "a delete that lost the race to its own PUT must still close the id forever")
    response = await client.put(f"/sync/conversations/{race_sid}/messages/w204-df-inflight",
                                json={"role": "user", "content": "the message that was in flight"})
    require(response.status_code == 410 and response.json().get("code") == "message_deleted",
            f"the in-flight PUT must be refused: {response.status_code} {response.text}")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM chat_messages WHERE conversation_id = $1", race_sid) == 1,
        "the in-flight PUT landed anyway")
    passed("T-W2-04-23 a delete arriving before its own message still closes that id")
    begin("T-W2-04-24")

    # ---- 24. compression copies cannot be re-seeded by an old device ------
    await _w204_reset_tables()
    dsid = "w204-divider-stamp"
    await _seed_conversation(
        dsid,
        messages=[("w204-dv-u1", "user", "u1", "dk1"), ("w204-dv-a1", "assistant", "a1", "dk1")],
        events=[("user", "u1", "dk1"), ("assistant", "a1", "dk1")],
        summaries=1,
    )
    await _seed_divider(dsid, "w204-dv-auto", summary="auto-summary")
    await _seed_divider(dsid, "w204-dv-auto2", summary="auto-summary-2")
    await _seed_divider(dsid, "w204-dv-hand", summary="handoff-summary", handoff=True)
    response = await client.delete(f"/sync/conversations/{dsid}/messages/w204-dv-a1")
    rev_now = response.json()["source_rev"]
    require(response.json()["purged"]["compression_dividers"] == 2,
            f"every auto divider must be counted, not just the first: {response.json()}")
    for divider_id in ("w204-dv-auto", "w204-dv-auto2"):
        require(await _pool_fetchval(
            "SELECT EXISTS(SELECT 1 FROM message_tombstones WHERE session_id = $1 AND message_id = $2)",
            dsid, divider_id),
            f"every purged auto divider must be stamped, {divider_id} was not")
    require(not await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM message_tombstones WHERE session_id = $1 AND message_id = $2)",
        dsid, "w204-dv-hand"),
        "handoff dividers are not compression copies and must not be stamped")

    # all three channels refuse the old divider id
    response = await client.put(f"/sync/conversations/{dsid}/messages/w204-dv-auto", json={
        "role": "divider", "content": "", "summary": "auto-summary", "summarySourceRev": rev_now})
    require(response.status_code == 410 and response.json().get("code") == "message_deleted",
            f"the purged divider came back through a single PUT: {response.status_code}")
    response = await client.put(f"/sync/conversations/{dsid}", json={"title": "t", "messages": [
        {"id": "w204-dv-auto", "role": "divider", "content": "", "summary": "auto-summary",
         "summarySourceRev": rev_now}]})
    require("w204-dv-auto" in (response.json().get("skipped_deleted_messages") or []),
            f"the purged divider came back through a full replace: {response.text}",
            tag="T-W2-04-24-replace")
    response = await client.post("/sync/import", json={"projects": [], "conversations": [
        {"id": dsid, "title": "t", "messages": [
            {"id": "w204-dv-auto", "role": "divider", "content": "", "summary": "auto-summary",
             "summarySourceRev": rev_now}]}]})
    require(not await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM chat_messages WHERE id = 'w204-dv-auto')"),
        "the purged divider came back through import", tag="T-W2-04-24-import")

    # a stale-rev auto divider under a fresh id is dropped and named
    response = await client.put(f"/sync/conversations/{dsid}", json={"title": "t", "messages": [
        {"id": "w204-dv-stale", "role": "divider", "content": "", "summary": "stale",
         "summarySourceRev": rev_now - 1},
        {"id": "w204-dv-norev", "role": "divider", "content": "", "summary": "no rev"},
        {"id": "w204-dv-fresh", "role": "divider", "content": "", "summary": "fresh",
         "summarySourceRev": rev_now},
    ]})
    stale_named = response.json().get("skipped_stale_summaries") or []
    require(sorted(stale_named) == ["w204-dv-norev", "w204-dv-stale"],
            f"the replace must drop and name stale/rev-less auto dividers: {response.text}")
    require(await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM chat_messages WHERE id = 'w204-dv-fresh')"),
        "an auto divider carrying the current rev must still be accepted")
    response = await client.post("/sync/import", json={"projects": [], "conversations": [
        {"id": dsid, "title": "t", "messages": [
            {"id": "w204-dv-imp-stale", "role": "divider", "content": "", "summary": "stale",
             "summarySourceRev": rev_now - 1}]}]})
    stale_rejects = [d for d in response.json()["rejected_details"]
                     if d.get("code") == "sources_changed"]
    require(stale_rejects and "w204-dv-imp-stale" in stale_rejects[0].get("message_ids", []),
            f"import must name stale auto dividers: {response.json()['rejected_details']}")
    passed("T-W2-04-24 purged and stale compression copies cannot be re-seeded by any channel")
    begin("T-W2-04-28")

    # ---- 28. deleting a divider must not wipe the whole ledger ------------
    await _w204_reset_tables()
    nsid = "w204-divider-role"
    await _seed_conversation(
        nsid,
        messages=[("w204-nr-u1", "user", "u1", "nk1"), ("w204-nr-a1", "assistant", "a1", "nk1"),
                  ("w204-nr-u2", "user", "u2", "nk2"), ("w204-nr-a2", "assistant", "a2", "nk2")],
        events=[("user", "u1", "nk1"), ("assistant", "a1", "nk1"),
                ("user", "u2", "nk2"), ("assistant", "a2", "nk2")],
        summaries=1,
    )
    await _seed_divider(nsid, "w204-nr-auto", summary="auto")
    await _seed_divider(nsid, "w204-nr-hand", summary="handoff", handoff=True)
    for divider_id in ("w204-nr-auto", "w204-nr-hand"):
        before = await _pool_fetchval(
            "SELECT COUNT(*) FROM conversations WHERE session_id = $1", nsid)
        rev_before = await _source_rev(nsid)
        response = await client.delete(f"/sync/conversations/{nsid}/messages/{divider_id}")
        require(response.status_code == 200, f"deleting {divider_id} failed")
        body = response.json()
        require(body["ledger_mode"] == "not_applicable",
                f"a divider delete must not touch the ledger at all: {body}")
        require(body["ledger_events_deleted"] == 0, f"a divider delete purged ledger rows: {body}")
        require(await _pool_fetchval(
            "SELECT COUNT(*) FROM conversations WHERE session_id = $1", nsid) == before == 4,
            "deleting a divider wiped the conversation's ledger")
        require(not await _pool_fetchval(
            "SELECT EXISTS(SELECT 1 FROM turn_tombstones WHERE session_id = $1)", nsid),
            "deleting a divider stamped a turn that is still alive")
        require(await _source_rev(nsid) == rev_before + 1,
                "a divider delete must still advance the source rev")
        require(await _pool_fetchval(
            "SELECT EXISTS(SELECT 1 FROM message_tombstones WHERE session_id = $1 AND message_id = $2)",
            nsid, divider_id), "a deleted divider id must still be stamped")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM compression_summaries WHERE conversation_id = $1", nsid) == 0,
        "a divider delete must still clear the internal compression summaries")
    passed("T-W2-04-28 deleting a divider stamps and purges copies but never wipes the ledger")


async def test_w2_04_receipts_and_contracts(client: httpx.AsyncClient) -> None:
    """T-W2-04-27, 29, 30, 33, 34: restore three-state, fixed texts, import receipts, contracts."""
    begin("T-W2-04-27")
    # ---- 27. backup restore honours the three-state messages contract -----
    await _w204_reset_tables()
    empty_sid, keep_sid = "w204-restore-empty", "w204-restore-keep"
    for sid in (empty_sid, keep_sid):
        await _seed_conversation(sid, messages=[(f"{sid}-m1", "user", "old body", "rk")])
    response = await client.post("/sync/import-backup", files={"file": (
        "backup.zip", _backup_zip([
            {"id": empty_sid, "title": "emptied", "messages": []},
            {"id": keep_sid, "title": "metadata only"},
        ]), "application/zip")})
    require(response.status_code == 200, f"backup restore failed: {response.text}")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM chat_messages WHERE conversation_id = $1", empty_sid) == 0,
        "an explicit empty array is an authoritative empty snapshot: the old body must go")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM chat_messages WHERE conversation_id = $1", keep_sid) == 1,
        "a missing messages key means metadata-only: existing messages must survive")
    passed("T-W2-04-27 backup restore keeps the absent / empty / present three-state contract")
    begin("T-W2-04-29")

    # ---- 29. fixed crash texts and no message body in any observable ------
    await _w204_reset_tables()
    secret_body = f"W204_BODY_{uuid.uuid4().hex}"
    leak_sid = "w204-body-leak"
    await _seed_conversation(leak_sid, messages=[("w204-bl-m1", "user", secret_body, "bk")],
                             events=[("user", secret_body, "bk")], summaries=1)
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        r_msg = await client.delete(f"/sync/conversations/{leak_sid}/messages/w204-bl-m1")
        r_write = await database.append_turn_events_atomic(
            leak_sid, secret_body, secret_body, "m", turn_key="bk", reset_generation=-1)
        r_conv = await client.delete(f"/sync/conversations/{leak_sid}")
        r_410 = await client.post("/sync/conversations", json={"id": leak_sid, "title": secret_body})
        r_409 = await client.post("/admin/compression-summary", json={
            "conversation_id": leak_sid, "summary": secret_body, "expected_source_rev": 0})
        r_reset = await _reset_all(client)
    logs = out.getvalue() + err.getvalue()
    require(r_write.get("path") == "tombstoned", f"stale-generation write should be refused: {r_write}")
    for label, text in (("message delete", r_msg.text), ("conversation delete", r_conv.text),
                        ("410", r_410.text), ("409", r_409.text), ("reset", r_reset.text),
                        ("logs", logs)):
        require(secret_body not in text, f"{label} leaked a message body")

    # the reset crash face uses its own fixed text
    await _pool_execute(
        """
        CREATE OR REPLACE FUNCTION w204_fail_reset() RETURNS trigger AS $fn$
        BEGIN RAISE EXCEPTION 'W2_04_INJECTED_RESET_FAILURE'; END; $fn$ LANGUAGE plpgsql
        """
    )
    await _pool_execute("DROP TRIGGER IF EXISTS w204_fail_reset_trg ON chat_projects")
    await _seed_conversation("w204-reset-victim")
    await _pool_execute("INSERT INTO chat_projects (id, name) VALUES ('w204-reset-p', 'p')")
    await _pool_execute(
        "CREATE TRIGGER w204_fail_reset_trg BEFORE DELETE ON chat_projects "
        "FOR EACH ROW EXECUTE FUNCTION w204_fail_reset()")
    try:
        capture, err_capture = io.StringIO(), io.StringIO()
        with redirect_stdout(capture), redirect_stderr(err_capture):
            response = await _reset_all(client)
        require(response.status_code == 500, f"injected reset failure must be 500: {response.status_code}")
        require(response.json() == {"error": "重置失败"},
                f"reset crash must use its own fixed message: {response.text}")
        crash_logs = capture.getvalue() + err_capture.getvalue()
        require("W2_04_INJECTED_RESET_FAILURE" not in (response.text + crash_logs),
                "the injected reset exception leaked out")
        require(await _pool_fetchval(
            "SELECT COUNT(*) FROM chat_conversations WHERE id = 'w204-reset-victim'") == 1,
            "a failed reset must roll back entirely")
    finally:
        await _pool_execute("DROP TRIGGER IF EXISTS w204_fail_reset_trg ON chat_projects")
        await _pool_execute("DROP FUNCTION IF EXISTS w204_fail_reset()")
    passed("T-W2-04-29 crash faces are fixed per route and no message body ever escapes")
    begin("T-W2-04-30")

    # ---- 30. import against a live conversation holding a stamped id ------
    await _w204_reset_tables()
    live = "w204-import-live"
    await _seed_conversation(live, messages=[("w204-il-m1", "user", "m1", "ik1"),
                                             ("w204-il-m2", "assistant", "m2", "ik1"),
                                             ("w204-il-m3", "user", "m3", "ik2")],
                             events=[("user", "m1", "ik1"), ("assistant", "m2", "ik1")])
    await client.delete(f"/sync/conversations/{live}/messages/w204-il-m2")
    response = await client.post("/sync/import", json={"projects": [], "conversations": [
        {"id": live, "title": "live", "messages": [
            {"id": "w204-il-m1", "role": "user", "content": "m1", "turnKey": "ik1"},
            {"id": "w204-il-m2", "role": "assistant", "content": "m2", "turnKey": "ik1"},
            {"id": "w204-il-m3", "role": "user", "content": "m3", "turnKey": "ik2"},
        ]}]})
    require(response.status_code == 200, f"import must stay 200: {response.text}")
    body = response.json()
    surviving = sorted(r["id"] for r in await _pool_fetch(
        "SELECT id FROM chat_messages WHERE conversation_id = $1", live))
    require(surviving == ["w204-il-m1", "w204-il-m3"],
            f"import re-seeded a stamped message id: {surviving}")
    require(body["counts"]["messages"]["success"] == 2,
            f"import must count only the rows it actually wrote: {body['counts']}")
    named = [d for d in body["rejected_details"]
             if d.get("type") == "message" and d.get("code") == "message_deleted"]
    require(named and named[0]["id"] == live and named[0].get("message_ids") == ["w204-il-m2"],
            f"import must name the stamped id it dropped: {body['rejected_details']}")
    require(live in body["imported_conversation_ids"],
            "a live conversation must still import even when one of its ids is stamped")
    passed("T-W2-04-30 import drops stamped ids by name and still imports the live conversation")
    begin("T-W2-04-33")

    # ---- 33. un-stamping lives in exactly one function (AST, not regex) ---
    db_source = (ROOT / "database.py").read_text(encoding="utf-8")
    tree = ast.parse(db_source)
    unstamp_marks = ("DELETE FROM session_tombstones", "DELETE FROM turn_tombstones",
                     "DELETE FROM message_tombstones")
    owners = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for inner in ast.walk(node):
            if isinstance(inner, ast.Constant) and isinstance(inner.value, str):
                for mark in unstamp_marks:
                    if mark in inner.value:
                        owners.setdefault(mark, set()).add(node.name)
    require(set(owners) == set(unstamp_marks),
            f"not every stamp table has an un-stamp path: {sorted(owners)}")
    for mark, names in owners.items():
        # A nested helper would show up under its parent too; the innermost owner is what counts.
        require(names <= {"_restore_conversation_tx"},
                f"'{mark}' is reachable outside _restore_conversation_tx: {sorted(names)}")
    passed("T-W2-04-33 un-stamping exists in exactly one function, proven by AST not regex")
    begin("T-W2-04-34")

    # ---- 34. a blank summary does not make a divider a compression copy ---
    await _w204_reset_tables()
    bsid = "w204-blank-divider"
    await _seed_conversation(bsid, messages=[("w204-bd-u1", "user", "u1", "bk1"),
                                             ("w204-bd-a1", "assistant", "a1", "bk1")],
                             events=[("user", "u1", "bk1"), ("assistant", "a1", "bk1")])
    await _pool_execute(
        "INSERT INTO chat_messages (id, conversation_id, role, content, summary) "
        "VALUES ('w204-bd-blank', $1, 'divider', '', '   ')", bsid)
    await client.delete(f"/sync/conversations/{bsid}/messages/w204-bd-a1")
    require(await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM chat_messages WHERE id = 'w204-bd-blank')"),
        "a divider whose summary is only whitespace is not a compression copy and must survive")
    response = await client.put(f"/sync/conversations/{bsid}/messages/w204-bd-blank2", json={
        "role": "divider", "content": "", "summary": "   "})
    require(response.status_code == 200,
            f"a blank-summary divider must not be forced to carry a source rev: {response.text}")
    passed("T-W2-04-34 the auto-divider test agrees between the delete SQL and the write guard")


async def test_w2_04_real_entrypoints(client: httpx.AsyncClient) -> None:
    """T-W2-04-25, 31, 32: no version-less extraction, legacy locking, real recompute paths."""
    begin("T-W2-04-25")
    # ---- 25. extraction without persisted material is abandoned ----------
    await _w204_reset_tables()
    await _truncate("memories")
    out = io.StringIO()
    with redirect_stdout(out), redirect_stderr(io.StringIO()):
        result = await app_module._extract_and_save_batch(
            session_id="w204-nomaterial", limit=20, existing_contents=[], cat_names=[],
            emotion_level="normal", project_id=None, model_override=None, prompt_override=None,
        )
    require(result[0] == "abandoned",
            f"an extraction with no persisted material must be abandoned, got {result[0]}")
    require("no_persisted_material" in out.getvalue(),
            f"the abandoned extraction must say why: {out.getvalue()[:200]!r}")
    require(await _pool_fetchval("SELECT COUNT(*) FROM memories") == 0,
            "an extraction with no persisted material still wrote memories")
    main_source = (ROOT / "main.py").read_text(encoding="utf-8")
    require("is_session_deleted" not in main_source or "no_persisted_material" in main_source,
            "the degraded in-memory extraction branch must be gone, not patched")
    passed("T-W2-04-25 extraction never runs on material that has no versioned source")
    begin("T-W2-04-31")

    # ---- 31. the legacy path serializes against a concurrent delete ------
    await _w204_reset_tables()
    lsid = "w204-legacy-race"
    await _seed_conversation(lsid)
    reached = asyncio.Event()
    release = asyncio.Event()
    original_status = database._tombstone_status_tx

    async def _paused(conn, session_id, *args, **kwargs):
        outcome = await original_status(conn, session_id, *args, **kwargs)
        if session_id == lsid:
            reached.set()
            await release.wait()
        return outcome

    with patch.object(database, "_tombstone_status_tx", _paused):
        writer = asyncio.create_task(
            database.append_legacy_turn_if_not_deleted(lsid, "u", "a", "m"))
        deleter = None
        try:
            await asyncio.wait_for(reached.wait(), timeout=15)
            deleter = asyncio.create_task(database.sync_delete_conversation(lsid))
            await asyncio.sleep(0.6)
            require(not deleter.done(),
                    "the delete did not wait for the in-flight legacy write: session lock missing")
        finally:
            release.set()
            await asyncio.wait_for(writer, timeout=20)
            if deleter is not None:
                await asyncio.wait_for(deleter, timeout=20)
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = $1", lsid) == 0,
        "the legacy race left ledger rows behind")
    require(await _has_session_tombstone(lsid), "the legacy race lost the session tombstone")

    # and the closed gate really routes through the guarded legacy helper
    await _w204_reset_tables()
    await _set_ledger_gate(False)
    gate_sid = "w204-legacy-gate"
    await _seed_conversation(gate_sid)
    await client.delete(f"/sync/conversations/{gate_sid}")
    seen = []
    original_legacy = database.append_legacy_turn_if_not_deleted

    async def _record_legacy(session_id, *args, **kwargs):
        seen.append(kwargs.get("turn_key"))
        return await original_legacy(session_id, *args, **kwargs)

    try:
        with patch.object(app_module, "append_legacy_turn_if_not_deleted", _record_legacy):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                outcome = await app_module.process_memories_background(
                    gate_sid, "u", "a", "m", turn_key="gk", reset_generation=None)
        require(seen, "the closed gate did not route through the guarded legacy helper")
        require(seen[0] == "gk", f"the closed gate dropped turn_key on the way: {seen}")
        require(outcome.get("action") == "skip_tombstoned",
                f"a stamped session must stop the closed-gate write: {outcome}")
        require(await _pool_fetchval(
            "SELECT COUNT(*) FROM conversations WHERE session_id = $1", gate_sid) == 0,
            "the closed gate wrote to a stamped session")
    finally:
        await _set_ledger_gate(True)
    passed("T-W2-04-31 the closed-gate legacy path locks, carries turn_key and obeys stamps")
    begin("T-W2-04-32")

    # ---- 32. recompute-once / abandon happens through the real entrypoints -
    await _w204_reset_tables()
    await _truncate("memories")
    src_one, src_two = "w204-real-a", "w204-real-b"
    for sid in (src_one, src_two):
        await _seed_conversation(sid, events=[("user", f"body-{sid}", f"{sid}-k")])
    calls = []
    original_prepare = app_module._prepare_memory_batch

    async def _delete_once(candidates, **kwargs):
        calls.append(len(calls))
        if len(calls) == 1:
            await database.sync_delete_conversation(src_one)
        return await original_prepare(candidates, **kwargs)

    async def _fake_extract(messages, **kwargs):
        return [{"content": "w204-real-memory", "importance": 5, "title": "t"}]

    async def _no_dupe(*args, **kwargs):
        return False, []

    with patch.object(app_module, "_prepare_memory_batch", _delete_once), \
         patch.object(app_module, "extract_memories", _fake_extract), \
         patch.object(app_module, "check_memory_duplicate", _no_dupe), \
         patch.object(database, "get_embedding", _none_embedding):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            result = await app_module._extract_and_save_batch(
                session_id=src_two, limit=20, existing_contents=[], cat_names=[],
                emotion_level="normal", project_id=None, model_override=None,
                prompt_override=None)
    require(len(calls) == 2, f"a changed source must trigger exactly one recompute: {len(calls)}")
    require(result[0] == "extract", f"the recompute must succeed on the remaining material: {result[0]}")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM memories WHERE content = 'w204-real-memory'") == 1,
        "the recomputed batch did not land")

    # sources that keep changing are abandoned, not forced through
    await _w204_reset_tables()
    await _truncate("memories")
    for sid in (src_one, src_two):
        await _seed_conversation(sid, events=[("user", f"body-{sid}", f"{sid}-k")])
    victims = [src_one, src_two]

    async def _delete_every_time(candidates, **kwargs):
        if victims:
            await database.sync_delete_conversation(victims.pop(0))
        return await original_prepare(candidates, **kwargs)

    with patch.object(app_module, "_prepare_memory_batch", _delete_every_time), \
         patch.object(app_module, "extract_memories", _fake_extract), \
         patch.object(app_module, "check_memory_duplicate", _no_dupe), \
         patch.object(database, "get_embedding", _none_embedding):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            result = await app_module._extract_and_save_batch(
                session_id=src_two, limit=20, existing_contents=[], cat_names=[],
                emotion_level="normal", project_id=None, model_override=None,
                prompt_override=None)
    require(result[0] == "abandoned", f"sources that keep changing must be abandoned: {result[0]}")
    require(await _pool_fetchval("SELECT COUNT(*) FROM memories") == 0,
            "an abandoned extraction still wrote memories")

    # the day page takes the same road through its real implementation
    await _w204_reset_tables()
    await _truncate("calendar_pages")
    import daily_digest
    day = "2026-08-11"
    day_obj = date.fromisoformat(day)
    cal_a, cal_b = "w204-day-a", "w204-day-b"
    for sid in (cal_a, cal_b):
        await _seed_conversation(sid)
        await _pool_execute(
            "INSERT INTO chat_messages (id, conversation_id, role, content, time) "
            "VALUES ($1, $2, 'user', 'day body', $3)", f"{sid}-m1", sid, day_obj)
    remaining = [cal_a, cal_b]

    async def _render_and_delete(date_str, messages, model_override=None):
        if remaining:
            await database.sync_delete_conversation(remaining.pop(0))
        return {"sections": [], "diary": "", "all_keywords": [], "summary": "s", "digest": "d"}, None, "m"

    with patch.object(daily_digest, "_render_day_page", _render_and_delete):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            page = await daily_digest._generate_day_page_impl(day)
    require(page.get("status") == "skipped"
            and page.get("reason") == "sources_changed_during_generation",
            f"a day page whose sources keep changing must be skipped: {page}")
    require(await _pool_fetchval("SELECT COUNT(*) FROM calendar_pages") == 0,
            "a skipped day page still wrote a page")
    passed("T-W2-04-32 recompute-once and abandon both run through the real production entrypoints")


def _accepts(func, *names) -> bool:
    """Does this production function already take these parameters?

    The rework guards must fail on *behaviour*, never on a missing seam: on the old head
    they call the same entrypoint without the new arguments, so the assertion below is
    what goes red, not a TypeError on the way in.
    """
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False
    return all(name in params for name in names)


async def _seed_handoff_divider(target: str, mid: str, *, source_id, source_rev=0) -> None:
    """A handoff divider in `target` that declares where it was carried over from."""
    info = {"version": 2, "summary": "carried over"}
    if source_id is not None:
        info["sourceId"] = source_id
        info["sourceRev"] = source_rev
    await _pool_execute(
        "INSERT INTO chat_messages (id, conversation_id, role, content, handoff_info) "
        "VALUES ($1, $2, 'divider', '', $3)",
        mid, target, json.dumps(info),
    )


async def _legacy_ledger_row(sid: str, role: str, content: str) -> None:
    """A closed-gate legacy ledger row: no turn_key, no scope, no link."""
    await _pool_execute(
        "INSERT INTO conversations (session_id, role, content, model) VALUES ($1, $2, $3, 'm')",
        sid, role, content,
    )


async def test_w2_04_mixed_generation_ledger(client: httpx.AsyncClient) -> None:
    """T-W2-04-35: a keyed delete sweeps every ledger row that cannot name its own message."""
    begin("T-W2-04-35")
    await _w204_reset_tables()
    sid = "w204-mixed"
    await _seed_conversation(
        sid,
        messages=[("w204-mx-u1", "user", "u1", "tk1"), ("w204-mx-a1", "assistant", "a1", "tk1"),
                  ("w204-mx-u2", "user", "u2", "tk2")],
        # tk1's rows are W2-03 vintage: they know their turn but not which sentence they came
        # from.  tk2's row is linked, and that is the only reason it may outlive a delete here.
        events=[("user", "u1", "tk1"), ("assistant", "a1", "tk1"),
                ("user", "u2", "tk2", "w204-mx-u2")],
    )
    # Two rows from the closed-gate era: not even a turn.
    await _legacy_ledger_row(sid, "user", "u1")
    await _legacy_ledger_row(sid, "assistant", "a1")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = $1 AND turn_key IS NULL", sid) == 2,
        "the mixed-generation fixture did not seed its key-less rows")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = $1 AND source_message_id IS NULL",
        sid) == 4,
        "the fixture must hold both vintages of unlinked row: key-less and keyed-but-unlinked")

    response = await client.delete(f"/sync/conversations/{sid}/messages/w204-mx-u1")
    require(response.status_code == 200, f"keyed delete failed: {response.text}")
    body = response.json()
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = $1 AND turn_key IS NULL", sid) == 0,
        "key-less legacy rows survived a keyed delete: they are indistinguishable, so they must go")
    # v3.2 ruling: a turn_key is not an identity.  A W2-03-era row knows which turn it belongs
    # to and still cannot say which sentence it holds, so it is exactly as unaccountable as a
    # key-less one and goes with it.
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = $1 AND turn_key = 'tk1'", sid) == 0,
        "a keyed row that cannot name its message survived: a turn_key is not an identity")
    require(body["ledger_mode"] == "turn+legacy_sweep",
            f"the receipt must own up to the legacy sweep: {body}")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = $1 AND turn_key = 'tk2'", sid) == 1,
        "the sweep took a linked row on another turn: those can account for themselves")

    response = await client.delete(f"/sync/conversations/{sid}/messages/w204-mx-a1")
    require(response.status_code == 200, "second keyed delete failed")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = $1 AND turn_key = 'tk1'", sid) == 0,
        "the emptied turn still holds ledger rows")
    require(await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM turn_tombstones WHERE session_id = $1 AND turn_key = 'tk1')", sid),
        "the emptied turn was not stamped")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = $1 AND turn_key = 'tk2'", sid) == 1,
        "turn tk2 was damaged by the tk1 delete")
    passed("T-W2-04-35 a keyed delete sweeps every ledger row that cannot name its message")


async def test_w2_04_message_identity_barrier(client: httpx.AsyncClient) -> None:
    """T-W2-04-36: a stamped message id stops the background write, per role."""
    begin("T-W2-04-36")
    await _w204_reset_tables()

    # ---- the not-present delete does the full cleanup, not just a stamp -----
    sid = "w204-notpresent"
    await _seed_conversation(sid, summaries=1)
    await _seed_divider(sid, "w204-np-auto", summary="auto")
    await _legacy_ledger_row(sid, "user", "orphan-u")
    response = await client.delete(f"/sync/conversations/{sid}/messages/u9")
    require(response.status_code == 200, f"not-present delete failed: {response.text}")
    body = response.json()
    require(body["deleted"] is False and body["ledger_mode"] == "not_present",
            f"a not-present delete must say so: {body}")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM compression_summaries WHERE conversation_id = $1", sid) == 0,
        "a not-present delete must still clear the compression summaries")
    require(not await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM chat_messages WHERE id = 'w204-np-auto')"),
        "a not-present delete must still purge the auto-compression dividers")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = $1 AND turn_key IS NULL", sid) == 0,
        "a not-present delete must sweep the key-less ledger rows it cannot address")

    # ---- the barrier is per role, keyed on the message id ------------------
    for role_under_test in ("user", "assistant"):
        await _w204_reset_tables()
        bsid = f"w204-barrier-{role_under_test}"
        await _seed_conversation(bsid)
        user_id, assistant_id = f"{bsid}-u9", f"{bsid}-a9"
        doomed = user_id if role_under_test == "user" else assistant_id
        response = await client.delete(f"/sync/conversations/{bsid}/messages/{doomed}")
        require(response.status_code == 200, "pre-emptive delete failed")
        require(await _pool_fetchval(
            "SELECT EXISTS(SELECT 1 FROM message_tombstones WHERE session_id = $1 AND message_id = $2)",
            bsid, doomed), "the pre-emptive delete did not stamp the id")

        kwargs = {"turn_key": user_id}
        if _accepts(database.append_turn_events_atomic, "user_message_id", "assistant_message_id"):
            kwargs["user_message_id"] = user_id
            kwargs["assistant_message_id"] = assistant_id
        await database.append_turn_events_atomic(bsid, "u-body", "a-body", "m", **kwargs)
        roles = sorted(r["role"] for r in await _pool_fetch(
            "SELECT role FROM conversations WHERE session_id = $1", bsid))
        survivor = "assistant" if role_under_test == "user" else "user"
        require(role_under_test not in roles,
                f"the stamped {role_under_test} message still reached the ledger: {roles}")
        require(roles == [survivor],
                f"only the un-stamped role may land, got {roles}")

        # and the closed-gate path obeys the same barrier
        legacy_kwargs = {"turn_key": user_id}
        if _accepts(database.append_legacy_turn_if_not_deleted,
                    "user_message_id", "assistant_message_id"):
            legacy_kwargs["user_message_id"] = user_id
            legacy_kwargs["assistant_message_id"] = assistant_id
        await _truncate("conversations")
        await database.append_legacy_turn_if_not_deleted(bsid, "u-body", "a-body", "m",
                                                         **legacy_kwargs)
        legacy_roles = sorted(r["role"] for r in await _pool_fetch(
            "SELECT role FROM conversations WHERE session_id = $1", bsid))
        require(role_under_test not in legacy_roles,
                f"the closed-gate path ignored the {role_under_test} stamp: {legacy_roles}")

    # ---- the link is written, and the not-present delete really uses it ----
    # Without it the delete can only fall back to the blunt key-less sweep, which cannot
    # touch a keyed row — so the background write of a message the user already deleted
    # would survive.  This is what makes the column load-bearing rather than decorative.
    await _w204_reset_tables()
    lsid = "w204-link"
    await _seed_conversation(lsid)
    kwargs = {"turn_key": "lk1"}
    if _accepts(database.append_turn_events_atomic, "user_message_id", "assistant_message_id"):
        kwargs["user_message_id"] = "w204-link-u1"
        kwargs["assistant_message_id"] = "w204-link-a1"
    await database.append_turn_events_atomic(lsid, "u-body", "a-body", "m", **kwargs)
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = $1 AND source_message_id IS NOT NULL",
        lsid) == 2,
        "both ledger rows must record which message they came from")

    response = await client.delete(f"/sync/conversations/{lsid}/messages/w204-link-a1")
    require(response.status_code == 200, f"not-present delete failed: {response.text}")
    body = response.json()
    require(body["ledger_mode"] == "not_present", f"expected the not-present branch: {body}")
    require(body["ledger_events_deleted"] == 1,
            f"the link must delete exactly the one row it points at: {body}")
    surviving = sorted(r["role"] for r in await _pool_fetch(
        "SELECT role FROM conversations WHERE session_id = $1", lsid))
    require(surviving == ["user"],
            f"the linked assistant row must go and the user row must stay, got {surviving}")

    # ---- a turn_key-only client is covered too (today's Chat) --------------
    # The message-id link is the long-term design, but it only exists once Chat sends the
    # ids.  A client that follows the W2-03 contract and sends turn_key alone would still
    # be exposed: user types, deletes at once, the PUT is still in flight, the DELETE wins
    # the race — and the background write of that very sentence stays in the ledger.
    # Chat's contract is turnKey == the user message's id, so a not-present id can only
    # ever be the key of the turn it was the user of, and that turn has just lost its
    # carrier — it is already dead.
    await _w204_reset_tables()
    bsid2 = "w204-beltless"
    await _seed_conversation(bsid2)
    await database.append_turn_events_atomic(
        bsid2, "the sentence the user deleted", "a-body", "m", turn_key="w204-belt-u1")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = $1", bsid2) == 2,
        "the turn_key-only fixture did not land")

    response = await client.delete(f"/sync/conversations/{bsid2}/messages/w204-belt-u1")
    require(response.status_code == 200, f"not-present delete failed: {response.text}")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = $1 AND turn_key = $2",
        bsid2, "w204-belt-u1") == 0,
        "a turn_key-only client's deleted sentence is still sitting in the ledger")
    require(response.json()["ledger_events_deleted"] >= 2,
            f"the receipt must own up to the rows it swept: {response.json()}")
    require(await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM turn_tombstones WHERE session_id = $1 AND turn_key = $2)",
        bsid2, "w204-belt-u1"),
        "the turn whose user carrier never existed must be stamped, or it just lands again")
    again = await database.append_turn_events_atomic(
        bsid2, "the sentence the user deleted", "a-body", "m", turn_key="w204-belt-u1")
    require(again.get("path") == "tombstoned" and again.get("reason") == "turn",
            f"the dead turn accepted another write: {again}")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = $1", bsid2) == 0,
        "the dead turn's rows came back")

    # A delete that names an assistant id must not take that turn's *future* down with it.
    # Its unlinked ledger rows do go — nothing in them can say which sentence they hold —
    # but a turn stamp is permanent, and this turn has done nothing to deserve one.
    await _w204_reset_tables()
    safe = "w204-belt-safe"
    await _seed_conversation(safe)
    await database.append_turn_events_atomic(safe, "u", "a", "m", turn_key="w204-safe-u1")
    await client.delete(f"/sync/conversations/{safe}/messages/w204-safe-a1")
    require(not await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM turn_tombstones WHERE session_id = $1)", safe),
        "an assistant id is not a turn key and must never stamp a turn")

    # ---- the client may declare the role, and then the belt stands down -----
    # The belt is a guess: "an id the server has never seen is the key of its own turn".
    # It is right for every client that follows the W2-03 contract and wrong for a third
    # party whose assistant ids happen to collide with turn keys — there it would close a
    # live turn forever.  `?role=assistant` turns the guess off.  The id below deliberately
    # IS a live turn key, so only the declaration can save it.
    await _w204_reset_tables()
    declared = "w204-belt-declared"
    await _seed_conversation(declared)
    await database.append_turn_events_atomic(declared, "u", "a", "m", turn_key="w204-decl-k1")
    response = await client.delete(
        f"/sync/conversations/{declared}/messages/w204-decl-k1?role=assistant")
    require(response.status_code == 200, f"a declared delete failed: {response.text}")
    require(not await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM turn_tombstones WHERE session_id = $1 AND turn_key = $2)",
        declared, "w204-decl-k1"),
        "a delete that declared role=assistant still closed the turn behind the belt")
    later = await database.append_turn_events_atomic(
        declared, "u2", "a2", "m", turn_key="w204-decl-k1")
    require(later.get("ok") is True,
            f"the turn the client kept open now refuses writes: {later}")
    # …and with nothing declared the belt still runs: today's Chat depends on it.
    await client.delete(f"/sync/conversations/{declared}/messages/w204-decl-k1")
    require(await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM turn_tombstones WHERE session_id = $1 AND turn_key = $2)",
        declared, "w204-decl-k1"),
        "with no role declared the belt must still close the turn it guessed at")

    # a declared turn_key is what the belt aims at — no guessing from the message id
    await _w204_reset_tables()
    aimed = "w204-belt-aimed"
    await _seed_conversation(aimed)
    await database.append_turn_events_atomic(aimed, "u", "a", "m", turn_key="w204-aim-k1")
    response = await client.delete(
        f"/sync/conversations/{aimed}/messages/w204-aim-u1?role=user&turn_key=w204-aim-k1")
    require(response.status_code == 200, f"a declared-key delete failed: {response.text}")
    require(await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM turn_tombstones WHERE session_id = $1 AND turn_key = $2)",
        aimed, "w204-aim-k1"),
        "a declared turn_key must be what the belt aims at, not the message id it guessed")

    # ---- linked row and unaccountable rows in one session: ① is no excuse to skip ③ ----
    # Finding the row that names this message proves that one row had an owner.  It proves
    # nothing about the rows that cannot name theirs, so the sweep still has to run — an
    # "either/or" cleanup leaves behind exactly the sentences nobody can account for.
    await _w204_reset_tables()
    mixed = "w204-np-mixed"
    await _seed_conversation(mixed)
    await database.append_turn_events_atomic(
        mixed, "u-body", "a-body", "m", turn_key="mx-k1",
        user_message_id="w204-np-u1", assistant_message_id="w204-np-a1")
    await _legacy_ledger_row(mixed, "user", "a closed-gate sentence")
    await _pool_execute(
        "INSERT INTO conversations (session_id, role, content, model, turn_key, scope_known) "
        "VALUES ($1, 'assistant', 'a W2-03 sentence', 'm', 'mx-k0', TRUE)", mixed)
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = $1", mixed) == 4,
        "the mixed not-present fixture did not land")

    response = await client.delete(f"/sync/conversations/{mixed}/messages/w204-np-a1")
    require(response.status_code == 200, f"not-present delete failed: {response.text}")
    body = response.json()
    require(body["ledger_mode"] == "not_present", f"expected the not-present branch: {body}")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = $1 AND source_message_id = $2",
        mixed, "w204-np-a1") == 0,
        "the row the delete could name by its link is still in the ledger")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = $1 AND source_message_id IS NULL",
        mixed) == 0,
        "a precise hit cancelled the sweep: rows that cannot name their message stayed behind")
    require(body["ledger_events_deleted"] == 3,
            f"all three leads must be counted, not just the one that hit first: {body}")
    survivors = [(r["role"], r["source_message_id"]) for r in await _pool_fetch(
        "SELECT role, source_message_id FROM conversations WHERE session_id = $1", mixed)]
    require(survivors == [("user", "w204-np-u1")],
            f"exactly the linked user row should be left standing, got {survivors}")

    # ---- a fresh assistant id in the same turn is still allowed ------------
    await _w204_reset_tables()
    rsid = "w204-barrier-regen"
    await _seed_conversation(rsid)
    await client.delete(f"/sync/conversations/{rsid}/messages/a9")
    kwargs = {"turn_key": "u9"}
    if _accepts(database.append_turn_events_atomic, "user_message_id", "assistant_message_id"):
        kwargs["user_message_id"] = "u9"
        kwargs["assistant_message_id"] = "a10"
    result = await database.append_turn_events_atomic(rsid, "u-body", "a-body", "m", **kwargs)
    require(result.get("ok") is True,
            f"a fresh assistant id in the same turn must still land: {result}")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM conversations WHERE session_id = $1", rsid) == 2,
        "regenerating under a new assistant id must write the whole turn")
    require(not await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM turn_tombstones WHERE session_id = $1)", rsid),
        "deleting one assistant id must never stamp the whole turn")
    passed("T-W2-04-36 a stamped message id stops exactly its own role's ledger write")


async def test_w2_04_entry_message_identity(client: httpx.AsyncClient) -> None:
    """T-W2-04-40: the real chat entry carries both message ids, or refuses the request."""
    begin("T-W2-04-40")
    mem_key = "memory_enabled"
    mem_had = await _pool_fetchval("SELECT EXISTS(SELECT 1 FROM gateway_config WHERE key = $1)", mem_key)
    mem_prev = await _config_row(mem_key)
    try:
        # Memory off keeps extraction and embeddings out of this guard; the ledger write
        # still happens, and the ledger is the whole point here.
        await _upsert_config(mem_key, "false")
        await _w204_reset_tables()

        # ---- a valid pair reaches the ledger through the real entrypoint ----
        # Testing append_turn_events_atomic() directly proves the ledger can store a link.
        # Only the real POST proves the ids survive request parsing, the background hop and
        # the scope machinery on the way there — which is the half that actually breaks.
        captured = []
        response = await _chat(client, {
            "model": "mock-model", "stream": False, "conversation_id": "w204-entry",
            "messages": [{"role": "user", "content": "hi"}],
            "turn_key": "w204-entry-k1",
            "userMsgId": "w204-entry-u1", "assistantMsgId": "w204-entry-a1",
        }, captured=captured)
        require(response.status_code == 200, f"the real entry refused a valid pair: {response.text}")
        await _await_ledger("w204-entry", 2)
        links = sorted((r["role"], r["source_message_id"]) for r in await _pool_fetch(
            "SELECT role, source_message_id FROM conversations WHERE session_id = $1", "w204-entry"))
        require(links == [("assistant", "w204-entry-a1"), ("user", "w204-entry-u1")],
                f"the entry must carry both message ids all the way to the ledger, got {links}")

        # ---- and they never leave the gateway ------------------------------
        require(captured, "the gateway never called the upstream at all")
        identity_keys = ("user_message_id", "userMsgId", "assistant_message_id", "assistantMsgId")
        for sent in captured:
            leaked = [key for key in identity_keys if key in (sent or {})]
            require(not leaked,
                    f"chat message identity was passed through to the provider: {leaked}")

        # ---- both absent stays compatible ----------------------------------
        await _truncate("conversations")
        response = await _chat(client, {
            "model": "mock-model", "stream": False, "conversation_id": "w204-entry-old",
            "messages": [{"role": "user", "content": "hi"}], "turn_key": "w204-entry-k2",
        })
        require(response.status_code == 200, f"an old client without ids was refused: {response.text}")
        await _await_ledger("w204-entry-old", 2)
        require(await _pool_fetchval(
            "SELECT COUNT(*) FROM conversations WHERE session_id = $1", "w204-entry-old") == 2,
            "an old client's turn must still land in the ledger")

        # ---- half a pair, or a malformed one, is refused at the door -------
        # Silently dropping the bad half would let a client believe it is on the new contract
        # while half its ledger rows can never be addressed again.
        for name, identity in (
            ("only the user id", {"userMsgId": "w204-entry-u2"}),
            ("only the assistant id", {"assistantMsgId": "w204-entry-a2"}),
            ("an explicit null", {"userMsgId": None, "assistantMsgId": "w204-entry-a2"}),
            ("a blank string", {"userMsgId": "   ", "assistantMsgId": "w204-entry-a2"}),
            ("a non-string", {"userMsgId": 7, "assistantMsgId": "w204-entry-a2"}),
            ("a boolean", {"userMsgId": True, "assistantMsgId": "w204-entry-a2"}),
            ("over 200 characters", {"userMsgId": "u" * 201, "assistantMsgId": "w204-entry-a2"}),
            ("the snake_case alias", {"user_message_id": "w204-entry-u2"}),
        ):
            await _truncate("conversations")
            sent_bodies = []
            response = await _chat(client, {
                "model": "mock-model", "stream": False, "conversation_id": "w204-entry-bad",
                "messages": [{"role": "user", "content": "hi"}], "turn_key": "w204-entry-k3",
                **identity,
            }, captured=sent_bodies)
            require(response.status_code == 400,
                    f"{name} must be refused, got {response.status_code}: {response.text}")
            require(response.json().get("code") == "invalid_message_identity",
                    f"{name} must be refused with code=invalid_message_identity: {response.text}")
            require(not sent_bodies,
                    f"{name} reached the provider before the gateway refused it")
            await _settle_background()
            require(await _pool_fetchval(
                "SELECT COUNT(*) FROM conversations WHERE session_id = $1", "w204-entry-bad") == 0,
                f"{name} was refused but still wrote to the ledger")
        passed("T-W2-04-40 the chat entry carries both message ids end to end, or refuses the turn")
    finally:
        if mem_had:
            await _upsert_config(mem_key, mem_prev)
        else:
            await _pool_execute("DELETE FROM gateway_config WHERE key = $1", mem_key)


async def test_w2_04_handoff_copies(client: httpx.AsyncClient) -> None:
    """T-W2-04-37, 38: handoff final check, late-write gate, cross-session cleanup."""
    begin("T-W2-04-37")
    # ---- 37a. the source can die during compression: check again before injecting ----
    await _w204_reset_tables()
    src = "w204-ho-src"
    await _seed_conversation(
        src,
        messages=[("w204-ho-u1", "user", "u1", "hk1"), ("w204-ho-a1", "assistant", "a1", "hk1"),
                  ("w204-ho-u2", "user", "u2", "hk2"), ("w204-ho-a2", "assistant", "a2", "hk2")],
        summaries=1,
    )
    data = await database.get_handoff_data(src, tail_count=6)
    require(data is not None, "the fixture must produce handoff data")
    require("source_rev" in data and "source_session_id" in data,
            f"handoff data must carry the version it was read at: {sorted(data)}")
    require(data["source_session_id"] == src, "handoff data must name its own source")

    await client.delete(f"/sync/conversations/{src}")
    require(not await database.handoff_source_unchanged(src, data["source_rev"]),
            "the final check must notice the source died while we were compressing")

    # ---- 37a-real. the production prompt builder must run that final check ----
    # Testing handoff_source_unchanged() on its own proves the function works, not that
    # anyone calls it.  Drive the real builder, kill the source mid-read, and require that
    # no handoff section and no ev_handoff payload come out the other side.
    await _w204_reset_tables()
    real_src = "w204-ho-real"
    await _seed_conversation(
        real_src,
        messages=[("w204-hr-u1", "user", "u1", "rk1"), ("w204-hr-a1", "assistant", "a1", "rk1"),
                  ("w204-hr-u2", "user", "u2", "rk2"), ("w204-hr-a2", "assistant", "a2", "rk2")],
    )
    original_msgs = database._handoff_messages_tx
    killed = []

    async def _kill_source_mid_read(conn, conv_id):
        rows = await original_msgs(conn, conv_id)
        if conv_id == real_src and not killed:
            killed.append(True)
            await database.sync_delete_conversation(real_src)
        return rows

    await _upsert_config("handoff_enabled", "true")
    with patch.object(database, "_handoff_messages_tx", _kill_source_mid_read):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            _prompt, meta = await app_module.build_system_prompt_with_memories(
                "hello", user_msg_count=1, conversation_id="w204-ho-new")
    require(killed, "the hook never fired; the builder did not read handoff data at all")
    require("handoff" not in meta,
            "the prompt builder injected a handoff whose source was deleted mid-flight")
    require("上一个对话衔接" not in (_prompt or ""),
            "the deleted source's summary reached the prompt text")

    # ---- 37b. a divider whose source is gone is refused by all three channels ----
    await _w204_reset_tables()
    src2, tgt = "w204-ho-src2", "w204-ho-tgt"
    await _seed_conversation(src2, messages=[("w204-ho2-m1", "user", "u1", "k1")])
    await _seed_conversation(tgt)
    live_rev = await _source_rev(src2)
    await client.delete(f"/sync/conversations/{src2}")

    divider = {"role": "divider", "content": "",
               "handoffInfo": {"version": 2, "sourceId": src2, "sourceRev": live_rev,
                               "summary": "carried over"}}
    response = await client.put(f"/sync/conversations/{tgt}/messages/w204-ho-late", json=divider)
    require(response.status_code in (409, 410),
            f"a handoff divider from a deleted source must be refused: {response.status_code} {response.text}")
    require(not await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM chat_messages WHERE id = 'w204-ho-late')"),
        "the late handoff divider landed anyway")
    response = await client.put(f"/sync/conversations/{tgt}", json={"title": "t", "messages": [
        dict(divider, id="w204-ho-late2")]})
    require(not await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM chat_messages WHERE id = 'w204-ho-late2')"),
        "the late handoff divider came back through a full replace")
    response = await client.post("/sync/import", json={"projects": [], "conversations": [
        {"id": tgt, "title": "t", "messages": [dict(divider, id="w204-ho-late3")]}]})
    require(not await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM chat_messages WHERE id = 'w204-ho-late3')"),
        "the late handoff divider came back through import")

    # a live source at the current revision still writes
    await _w204_reset_tables()
    src3, tgt3 = "w204-ho-src3", "w204-ho-tgt3"
    await _seed_conversation(src3, messages=[("w204-ho3-m1", "user", "u1", "k1")])
    await _seed_conversation(tgt3)
    ok_divider = {"role": "divider", "content": "",
                  "handoffInfo": {"version": 2, "sourceId": src3,
                                  "sourceRev": await _source_rev(src3), "summary": "ok"}}
    response = await client.put(f"/sync/conversations/{tgt3}/messages/w204-ho-ok", json=ok_divider)
    require(response.status_code == 200,
            f"a handoff divider from a live source at the current rev must land: {response.text}")
    passed("T-W2-04-37 handoff copies are re-checked after compression and gated on write")
    begin("T-W2-04-38")

    # ---- 38. deleting a source clears its handoff copies everywhere --------
    await _w204_reset_tables()
    s, t1, t2 = "w204-x-src", "w204-x-t1", "w204-x-t2"
    for sid in (s, t1, t2):
        await _seed_conversation(sid, messages=[(f"{sid}-m1", "user", "u", "k1")],
                                 events=[("user", "u", "k1")])
    await _seed_handoff_divider(t1, "w204-x-from-s", source_id=s)
    await _seed_handoff_divider(t2, "w204-x-from-other", source_id="w204-x-unrelated")
    t1_rev = await _source_rev(t1)

    response = await client.delete(f"/sync/conversations/{s}")
    require(response.status_code == 200, f"source delete failed: {response.text}")
    require(not await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM chat_messages WHERE id = 'w204-x-from-s')"),
        "deleting the source left its handoff copy alive in another conversation")
    require(await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM message_tombstones WHERE session_id = $1 AND message_id = $2)",
        t1, "w204-x-from-s"),
        "the purged handoff copy's id must be stamped in its own conversation")
    require(await _source_rev(t1) == t1_rev + 1,
            "the target conversation's rev must move so its in-flight jobs recompute")
    require(await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM chat_messages WHERE id = 'w204-x-from-other')"),
        "an unrelated conversation's handoff copy was destroyed")
    require(response.json()["purged"].get("handoff_dividers") == 1,
            f"the receipt must count the handoff copies it purged: {response.json()}")

    # a single-message delete on the source does the same
    await _w204_reset_tables()
    s2, t3 = "w204-x2-src", "w204-x2-t"
    await _seed_conversation(s2, messages=[("w204-x2-m1", "user", "u", "k1")],
                             events=[("user", "u", "k1")])
    await _seed_conversation(t3)
    await _seed_handoff_divider(t3, "w204-x2-copy", source_id=s2)
    await client.delete(f"/sync/conversations/{s2}/messages/w204-x2-m1")
    require(not await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM chat_messages WHERE id = 'w204-x2-copy')"),
        "a single-message delete on the source must clear its handoff copies too")

    # reset clears every handoff copy
    await _w204_reset_tables()
    await _seed_conversation("w204-x3-t")
    await _seed_handoff_divider("w204-x3-t", "w204-x3-copy", source_id="w204-x3-src")
    await _reset_all(client)
    require(not await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM chat_messages WHERE id = 'w204-x3-copy')"),
        "reset left a handoff copy behind")

    # the lock order itself must be ascending, not "whatever the set happened to yield".
    # Two conversations that carry each other over need {A,B} and {B,A} to resolve to the
    # same order; a plain set iterates by hash, which is stable within one process and so
    # hides the bug from any pure timing test.  Watch the order directly instead.
    await _w204_reset_tables()
    hi, lo = "w204-zz-source", "w204-aa-target"   # source sorts after target on purpose
    for sid in (hi, lo):
        await _seed_conversation(sid, messages=[(f"{sid}-m1", "user", "u", "k1")])
    await _seed_handoff_divider(lo, "w204-order-copy", source_id=hi)
    taken = []
    original_lock = database._lock_session

    async def _record(conn, session_id):
        taken.append(session_id)
        return await original_lock(conn, session_id)

    with patch.object(database, "_lock_session", _record):
        await client.delete(f"/sync/conversations/{hi}")
    require(taken, "no session lock was taken at all")
    require(taken == sorted(taken),
            f"session locks must be taken in ascending id order, got {taken}")
    # The behavioural half above only catches a missing sort when the set happens to
    # iterate the wrong way, and set order follows PYTHONHASHSEED — so on its own it is a
    # coin flip.  Pin the canonical order in the helper's source as well: that is the whole
    # reason the helper exists.
    lock_helper = re.search(
        r"async def _lock_sessions_exclusive\(.*?(?=\nasync def |\ndef )",
        (ROOT / "database.py").read_text(encoding="utf-8"), re.S)
    require(lock_helper and "sorted(" in lock_helper.group(0),
            "_lock_sessions_exclusive must impose a canonical order, not iterate a set")
    require(lo in taken and hi in taken,
            f"both the source and its handoff target must be locked, got {taken}")

    # two conversations that carried each other over: deleting both must not deadlock
    await _w204_reset_tables()
    a, b = "w204-x4-a", "w204-x4-b"
    for sid in (a, b):
        await _seed_conversation(sid, messages=[(f"{sid}-m1", "user", "u", "k1")],
                                 events=[("user", "u", "k1")])
    await _seed_handoff_divider(b, "w204-x4-a-in-b", source_id=a)
    await _seed_handoff_divider(a, "w204-x4-b-in-a", source_id=b)
    results = await asyncio.wait_for(asyncio.gather(
        client.delete(f"/sync/conversations/{a}"),
        client.delete(f"/sync/conversations/{b}"),
    ), timeout=25)
    require(all(r.status_code == 200 for r in results),
            f"mutually-referencing deletes failed: {[r.status_code for r in results]}")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM chat_messages WHERE id IN ('w204-x4-a-in-b', 'w204-x4-b-in-a')") == 0,
        "mutually-referencing handoff copies survived")

    # legacy handoff dividers with no sourceId are cleaned once by the migration
    await _w204_reset_tables()
    await _seed_conversation("w204-x5-t")
    await _seed_handoff_divider("w204-x5-t", "w204-x5-legacy", source_id=None)
    await database.init_tables()
    require(not await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM chat_messages WHERE id = 'w204-x5-legacy')"),
        "a handoff divider with no traceable source must be cleaned by the migration")
    require(await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM message_tombstones WHERE session_id = $1 AND message_id = $2)",
        "w204-x5-t", "w204-x5-legacy"),
        "the cleaned legacy handoff divider must be stamped so it cannot come back")
    await database.init_tables()
    passed("T-W2-04-38 a source's handoff copies die with it, across conversations and safely")


async def test_w2_04_restore_stamp_states(client: httpx.AsyncClient) -> None:
    """T-W2-04-39: backup restore lifts exactly the stamps the backup speaks for."""
    begin("T-W2-04-39")
    await _w204_reset_tables()
    sid = "w204-restore-stamps"
    await _seed_conversation(
        sid,
        messages=[("w204-rst-m1", "user", "u1", "rk1"), ("w204-rst-m2", "assistant", "a1", "rk1"),
                  ("w204-rst-m3", "user", "u2", "rk2")],
        events=[("user", "u1", "rk1"), ("assistant", "a1", "rk1")],
    )
    await client.delete(f"/sync/conversations/{sid}/messages/w204-rst-m2")
    require(await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM message_tombstones WHERE session_id = $1 AND message_id = $2)",
        sid, "w204-rst-m2"), "the fixture needs a stamped message id")

    # metadata-only backup: says nothing about messages, so it lifts nothing
    await client.post("/sync/import-backup", files={"file": (
        "backup.zip", _backup_zip([{"id": sid, "title": "metadata only"}]), "application/zip")})
    require(await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM message_tombstones WHERE session_id = $1 AND message_id = $2)",
        sid, "w204-rst-m2"),
        "a metadata-only backup speaks for no message and must lift no message stamp")
    response = await client.put(f"/sync/conversations/{sid}/messages/w204-rst-m2",
                                json={"role": "assistant", "content": "back?"})
    require(response.status_code == 410,
            f"the stamp survived in name only: {response.status_code} {response.text}")

    # an authoritative empty snapshot clears the messages but still speaks for none of them
    await client.post("/sync/import-backup", files={"file": (
        "backup.zip", _backup_zip([{"id": sid, "title": "emptied", "messages": []}]),
        "application/zip")})
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM chat_messages WHERE conversation_id = $1", sid) == 0,
        "an explicit empty array must clear the messages")
    require(await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM message_tombstones WHERE session_id = $1 AND message_id = $2)",
        sid, "w204-rst-m2"),
        "an empty backup speaks for no message either and must lift no stamp")

    # a backup that names m1/m3 lifts their stamps and leaves m2's alone
    await _pool_execute(
        "INSERT INTO message_tombstones (session_id, message_id) VALUES ($1, 'w204-rst-m1') "
        "ON CONFLICT DO NOTHING", sid)
    await client.post("/sync/import-backup", files={"file": (
        "backup.zip", _backup_zip([{"id": sid, "title": "partial", "messages": [
            {"id": "w204-rst-m1", "role": "user", "content": "u1", "turnKey": "rk1"},
            {"id": "w204-rst-m3", "role": "user", "content": "u2", "turnKey": "rk2"},
        ]}]), "application/zip")})
    require(not await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM message_tombstones WHERE session_id = $1 AND message_id = $2)",
        sid, "w204-rst-m1"),
        "a backup that names a message must lift that message's stamp")
    require(await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM message_tombstones WHERE session_id = $1 AND message_id = $2)",
        sid, "w204-rst-m2"),
        "a backup that never mentions a message must leave its stamp in place")
    require(sorted(r["id"] for r in await _pool_fetch(
        "SELECT id FROM chat_messages WHERE conversation_id = $1", sid)) ==
        ["w204-rst-m1", "w204-rst-m3"], "the named messages did not come back")
    passed("T-W2-04-39 backup restore lifts exactly the stamps its file speaks for")


async def test_w2_04_1_ticket_c(client: httpx.AsyncClient) -> None:
    """T-C-01..12: W2-04.1 narrow privacy and compatibility backfill."""
    begin("T-C-01")
    await _w204_reset_tables()
    sid = "tc01-delete-restore"
    await _seed_conversation(
        sid,
        messages=[("tc01-chat-m1", "user", "chat body", "tc01-chat-turn")],
        events=[("assistant", "ledger body", "tc01-ledger-turn", "tc01-ledger-m1")],
    )
    response = await client.delete(f"/sync/conversations/{sid}")
    require(response.status_code == 200, f"ticket C delete fixture failed: {response.text}")
    for mid in ("tc01-chat-m1", "tc01-ledger-m1"):
        require(await _pool_fetchval(
            "SELECT EXISTS(SELECT 1 FROM message_tombstones "
            "WHERE session_id = $1 AND message_id = $2)", sid, mid),
            f"conversation delete failed to stamp visible message id {mid}")
    for turn_key in ("tc01-chat-turn", "tc01-ledger-turn"):
        require(await _pool_fetchval(
            "SELECT EXISTS(SELECT 1 FROM turn_tombstones "
            "WHERE session_id = $1 AND turn_key = $2)", sid, turn_key),
            f"conversation delete failed to stamp visible turn key {turn_key}")
    response = await client.post("/sync/import-backup", files={"file": (
        "backup.zip", _backup_zip([{"id": sid, "title": "metadata only"}]),
        "application/zip")})
    require(response.status_code == 200 and response.json()["conversations"] == 1,
            f"metadata-only restore failed: {response.text}")
    response = await client.put(f"/sync/conversations/{sid}/messages/tc01-ledger-m1", json={
        "role": "assistant", "content": "late replay", "turnKey": "tc01-ledger-turn"})
    require(response.status_code == 410 and response.json().get("code") in {
        "message_deleted", "turn_deleted"},
        f"metadata-only restore reopened a ledger-only message: {response.status_code} {response.text}")
    require(not await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM chat_messages WHERE id = 'tc01-ledger-m1')"),
        "the refused ledger-only message still landed")
    passed("T-C-01 delete stamps chat and ledger identities before metadata-only restore")

    begin("T-C-02")
    await _w204_reset_tables()
    sid = "tc02-empty-restore"
    await _seed_conversation(
        sid,
        messages=[("tc02-m1", "user", "one", "tc02-k1"),
                  ("tc02-m2", "assistant", "two", "tc02-k1")],
        events=[("user", "one", "tc02-k1", "tc02-m1"),
                ("assistant", "two", "tc02-k1", "tc02-m2")],
    )
    await client.delete(f"/sync/conversations/{sid}")
    response = await client.post("/sync/import-backup", files={"file": (
        "backup.zip", _backup_zip([{"id": sid, "title": "empty", "messages": []}]),
        "application/zip")})
    require(response.status_code == 200, f"empty restore failed: {response.text}")
    response = await client.put(f"/sync/conversations/{sid}/messages/tc02-m1", json={
        "role": "user", "content": "single replay", "turnKey": "tc02-k1"})
    require(response.status_code == 410, "single PUT reopened an id after empty restore")
    await _upsert_config("sync_legacy_write_enabled", "true")
    response = await client.put(f"/sync/conversations/{sid}", json={
        "title": "legacy replay", "messages": [
            {"id": "tc02-m2", "role": "assistant", "content": "legacy", "turnKey": "tc02-k1"}]})
    require(response.status_code == 200 and "tc02-m2" in (
        response.json().get("skipped_deleted_messages") or []),
        f"legacy full replace did not report the stamped id: {response.text}")
    response = await client.post("/sync/import", json={"projects": [], "conversations": [{
        "id": sid, "title": "ordinary import", "messages": [
            {"id": "tc02-m1", "role": "user", "content": "import", "turnKey": "tc02-k1"}]}]})
    rejects = response.json().get("rejected_details") or []
    require(any(d.get("type") == "message" and d.get("id") == sid
                and d.get("code") in {"message_deleted", "turn_deleted"}
                and "tc02-m1" in (d.get("message_ids") or []) for d in rejects),
            f"ordinary import did not name its stamped message rejection: {rejects}")
    require(sid in (response.json().get("imported_conversation_ids") or []),
            "message rejection incorrectly rejected the whole live conversation")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM chat_messages WHERE conversation_id = $1", sid) == 0,
        "an ordinary write channel reopened content after an authoritative empty restore")
    passed("T-C-02 empty restore keeps delete stamps across every ordinary write channel")

    begin("T-C-03")
    await _w204_reset_tables()
    sid = "tc03-partial-restore"
    await _seed_conversation(
        sid,
        messages=[("tc03-m1", "user", "one", "tc03-k1"),
                  ("tc03-m2", "assistant", "two", "tc03-k1"),
                  ("tc03-m3", "user", "three", "tc03-k2")],
        events=[("user", "one", "tc03-k1", "tc03-m1"),
                ("assistant", "two", "tc03-k1", "tc03-m2"),
                ("user", "three", "tc03-k2", "tc03-m3")],
    )
    await client.delete(f"/sync/conversations/{sid}")
    response = await client.post("/sync/import-backup", files={"file": (
        "backup.zip", _backup_zip([{"id": sid, "title": "partial", "messages": [
            {"id": "tc03-m1", "role": "user", "content": "restored", "turnKey": "tc03-k1"}
        ]}]), "application/zip")})
    require(response.status_code == 200, f"partial restore failed: {response.text}")
    require(not await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM message_tombstones "
        "WHERE session_id = $1 AND message_id = 'tc03-m1')", sid),
        "partial restore did not lift the named message stamp")
    require(await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM message_tombstones "
        "WHERE session_id = $1 AND message_id = 'tc03-m2')", sid),
        "partial restore lifted an unnamed message stamp")
    require(await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM turn_tombstones "
        "WHERE session_id = $1 AND turn_key = 'tc03-k2')", sid),
        "partial restore lifted an unnamed turn stamp")
    response = await client.put(f"/sync/conversations/{sid}/messages/tc03-m2", json={
        "role": "assistant", "content": "old id", "turnKey": "tc03-k1"})
    require(response.status_code == 410 and response.json().get("code") == "message_deleted",
            f"partial restore reopened an unnamed id: {response.status_code} {response.text}")
    response = await client.put(f"/sync/conversations/{sid}/messages/tc03-new-k2", json={
        "role": "assistant", "content": "dead turn", "turnKey": "tc03-k2"})
    require(response.status_code == 410 and response.json().get("code") == "turn_deleted",
            f"partial restore reopened an unnamed turn: {response.status_code} {response.text}")
    passed("T-C-03 non-empty restore lifts only identities explicitly named by the backup")

    begin("T-C-04")
    await _w204_reset_tables()
    generation_before = await _pool_fetchval(
        "SELECT reset_generation FROM deletion_epoch WHERE id = 1")
    for index in range(3):
        current = f"tc04-reset-{index}"
        await _seed_conversation(
            current,
            messages=[(f"{current}-chat", "user", "chat", f"{current}-chat-k")],
            events=[("assistant", "ledger", f"{current}-ledger-k", f"{current}-ledger")],
        )
    response = await _reset_all(client)
    require(response.status_code == 200, f"reset fixture failed: {response.text}")
    sid = "tc04-reset-0"
    response = await client.post("/sync/import-backup", files={"file": (
        "backup.zip", _backup_zip([{"id": sid, "title": "metadata only"}]),
        "application/zip")})
    require(response.status_code == 200, f"post-reset restore failed: {response.text}")
    response = await client.put(f"/sync/conversations/{sid}/messages/{sid}-ledger", json={
        "role": "assistant", "content": "late", "turnKey": f"{sid}-ledger-k"})
    require(response.status_code == 410,
            f"reset + metadata restore reopened a ledger-only identity: {response.text}")
    response = await client.put("/sync/conversations/tc04-reset-1/messages/tc04-reset-1-chat", json={
        "role": "user", "content": "late", "turnKey": "tc04-reset-1-chat-k"})
    require(response.status_code == 410 and response.json().get("code") == "deleted",
            "an unrestored reset conversation lost its session stamp")
    late = await database.append_turn_events_atomic(
        sid, "late user", "late assistant", "m", turn_key="tc04-late-k",
        user_message_id="tc04-late-u", assistant_message_id="tc04-late-a",
        reset_generation=generation_before,
    )
    require(late == {"ok": False, "path": "tombstoned", "reason": "reset"},
            f"an old-generation ledger write survived reset: {late}")
    passed("T-C-04 reset stamps every visible identity and rejects old-generation writes")

    begin("T-C-05")
    require(hasattr(database, "_is_sourceless_handoff_divider"),
            "restore has no SQL-aligned sourceless handoff predicate")
    faces = [
        ("missing", {}),
        ("empty", {"sourceId": ""}),
        ("blank", {"sourceId": "   "}),
        ("json-object-string", json.dumps({"sourceId": ""})),
        ("array", []),
        ("scalar", "x"),
        ("bad-json-string", "{oops"),
    ]
    pool = await database.get_pool()
    async with pool.acquire() as conn:
        for label, value in faces:
            msg = {"role": "divider", "handoff_info": value}
            python_result = database._is_sourceless_handoff_divider(msg)
            sql_result = await conn.fetchval(
                "SELECT $1::jsonb IS NOT NULL AND "
                "NULLIF(BTRIM(COALESCE($1::jsonb->>'sourceId', '')), '') IS NULL",
                json.dumps(value, ensure_ascii=False),
            )
            require(python_result is True and python_result == sql_result,
                    f"Python/SQL sourceless classification diverged for {label}: "
                    f"python={python_result} sql={sql_result}")
    require(not database._is_sourceless_handoff_divider({
        "role": "divider", "handoff_info": {"sourceId": " live "}}),
        "a non-blank sourceId was classified as sourceless")
    require(not database._is_sourceless_handoff_divider({
        "role": "divider", "summary": "ordinary"}),
        "an ordinary divider without handoff_info was classified as a handoff")

    await _w204_reset_tables()
    source_id, target_id = "tc05-live-source", "tc05-restore-target"
    await _seed_conversation(source_id, messages=[("tc05-source-m", "user", "source", "tc05-source-k")])
    messages = [
        {"id": f"tc05-{label}", "role": "divider", "content": "",
         "handoffInfo": value, "summary": f"filtered-{label}"}
        for label, value in faces
    ]
    messages.extend([
        {"id": "tc05-live-handoff", "role": "divider", "content": "",
         "handoffInfo": {"version": 2, "sourceId": source_id, "sourceRev": 0},
         "summary": "live handoff"},
        {"id": "tc05-ordinary-divider", "role": "divider", "content": "",
         "summary": "ordinary divider"},
        {"id": "tc05-normal", "role": "user", "content": "normal"},
    ])
    await _pool_execute(
        "INSERT INTO message_tombstones (session_id, message_id) VALUES ($1, $2)",
        target_id, "tc05-missing")
    sentinel = f"TC05_BODY_{uuid.uuid4().hex}"
    messages[0]["content"] = sentinel
    capture = io.StringIO()
    with redirect_stdout(capture):
        response = await client.post("/sync/import-backup", files={"file": (
            "backup.zip", _backup_zip([{"id": target_id, "title": "restore", "messages": messages}]),
            "application/zip")})
    body = response.json()
    require(response.status_code == 200 and body.get("messages") == len(messages),
            f"restore changed the legacy file-count meaning of messages: {body}")
    require(body.get("filtered_sourceless_handoffs") == 7,
            f"restore did not report all seven filtered handoffs: {body}")
    actual = await _pool_fetchval(
        "SELECT COUNT(*) FROM chat_messages WHERE conversation_id = $1", target_id)
    require(actual == body["messages"] - body["filtered_sourceless_handoffs"] == 3,
            f"restore receipt does not reconcile with committed messages: actual={actual} body={body}")
    kept = {r["id"] for r in await _pool_fetch(
        "SELECT id FROM chat_messages WHERE conversation_id = $1", target_id)}
    require(kept == {"tc05-live-handoff", "tc05-ordinary-divider", "tc05-normal"},
            f"restore kept or dropped the wrong handoff faces: {sorted(kept)}")
    require(await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM message_tombstones "
        "WHERE session_id = $1 AND message_id = 'tc05-missing')", target_id),
        "filtering happened after named-id un-stamping")
    require(sentinel not in response.text and sentinel not in capture.getvalue(),
            "filtered handoff content leaked through the receipt or audit log")
    passed("T-C-05 backup restore filters seven SQL-equivalent sourceless handoff faces and reconciles counts")

    begin("T-C-06")
    restore_tx_source = inspect.getsource(database._restore_conversation_tx)
    restore_public_source = inspect.getsource(database.restore_conversation_from_backup)
    require("_drop_sourceless_handoffs" in restore_tx_source
            and "_drop_sourceless_handoffs" not in restore_public_source,
            "sourceless handoff filtering moved outside the restore transaction")
    await _w204_reset_tables()
    sid = "tc06-rollback"
    await _seed_conversation(
        sid,
        messages=[("tc06-old", "user", "old", "tc06-old-k")],
        events=[("user", "old", "tc06-old-k", "tc06-old")],
    )
    await client.delete(f"/sync/conversations/{sid}")
    await _install_fail_trigger("chat_messages", "tc06_restore_fail", "conversation_id", sid,
                                "TC06 injected restore failure")
    try:
        response = await client.post("/sync/import-backup", files={"file": (
            "backup.zip", _backup_zip([{"id": sid, "title": "doomed", "messages": [
                {"id": "tc06-filtered", "role": "divider", "content": "",
                 "handoffInfo": {}},
                {"id": "tc06-new", "role": "user", "content": "new", "turnKey": "tc06-new-k"},
            ]}]), "application/zip")})
        body = response.json()
        require(body.get("failed_conversations") == 1 and body.get("conversations") == 0,
                f"failed restore receipt was not isolated: {body}")
        require(body.get("messages") == 0 and body.get("filtered_sourceless_handoffs") == 0,
                f"failed restore claimed uncommitted message/filter counts: {body}")
        require(await _has_session_tombstone(sid),
                "failed restore committed its session un-stamp")
        require(await _pool_fetchval(
            "SELECT EXISTS(SELECT 1 FROM message_tombstones "
            "WHERE session_id = $1 AND message_id = 'tc06-old')", sid),
            "failed restore committed its message un-stamp")
        require(not await _pool_fetchval(
            "SELECT EXISTS(SELECT 1 FROM chat_conversations WHERE id = $1)", sid),
            "failed restore left a metadata shell")
        require(not await _pool_fetchval(
            "SELECT EXISTS(SELECT 1 FROM chat_messages WHERE conversation_id = $1)", sid),
            "failed restore left message rows")
    finally:
        await _drop_fail_trigger("chat_messages", "tc06_restore_fail")
    passed("T-C-06 restore filtering, un-stamping and writes roll back as one transaction")

    begin("T-C-07")
    require(hasattr(database, "_w2_04_ready"),
            "capability readiness has no process-local initialization flag")
    require("sync_delete_privacy_capability_enabled" in config.CONFIG_SCHEMA,
            "the capability gate is not registered in CONFIG_SCHEMA")
    admin_schema = (ROOT / "admin-panel/js/config-schema.js").read_text(encoding="utf-8")
    require("sync_delete_privacy_capability_enabled" in admin_schema,
            "the capability gate is missing from the admin configuration schema")
    require("sync_delete_privacy_capability_enabled" not in app_module.SYNC_SETTING_KEYS,
            "a service behavior gate leaked into client sync settings")
    with patch.dict(os.environ, {"KIWI_REVISION": "  tc07-revision  "}, clear=False):
        responses = [
            await client.get("/sync/capabilities"),
            await client.get("/sync/capabilities", headers={"Authorization": "Bearer wrong"}),
            await client.get("/sync/capabilities", headers={"Authorization": "Bearer chat-token"}),
        ]
    require(all(r.status_code == 200 for r in responses),
            f"kiwi capability probe added a private auth boundary: {[r.status_code for r in responses]}")
    payload = responses[0].json()
    require(all(r.json() == payload for r in responses),
            "authorization headers changed the public kiwi capability response")
    require({"contracts", "ready", "revision"} <= set(payload),
            f"capability response dropped a required key: {payload}")
    version = payload["contracts"].get("w2_04_delete_privacy")
    require(isinstance(version, int) and not isinstance(version, bool) and version == 1,
            f"capability contract version is not strict integer 1: {version!r}")
    require(isinstance(payload["ready"], bool) and payload["ready"] is True,
            f"initialized schema with default-on gate is not ready: {payload}")
    require(payload["revision"] == "tc07-revision" and isinstance(payload["revision"], str),
            f"revision did not use trimmed KIWI_REVISION: {payload}")

    response = await client.put(
        "/admin/config/sync_delete_privacy_capability_enabled", json={"value": "false"})
    require(response.status_code == 200 and response.json().get("status") == "updated",
            f"admin API could not close the capability gate: {response.text}")
    require((await client.get("/sync/capabilities")).json()["ready"] is False,
            "closing the capability gate did not take effect immediately")
    response = await client.put("/sync/settings", json={
        "sync_delete_privacy_capability_enabled": "true"})
    require("sync_delete_privacy_capability_enabled" in (response.json().get("rejected") or []),
            f"/sync/settings accepted a service behavior gate: {response.text}")
    require(await _config_row("sync_delete_privacy_capability_enabled") == "false",
            "/sync/settings changed the rejected capability gate")
    await _pool_execute(
        "UPDATE gateway_config SET value = 'true' "
        "WHERE key = 'sync_delete_privacy_capability_enabled'")
    require((await client.get("/sync/capabilities")).json()["ready"] is True,
            "direct table update did not reopen the capability gate immediately")

    gate_key = "sync_delete_privacy_capability_enabled"
    await _w204_reset_tables()
    require(await config.set_config(gate_key, "false"),
            "could not close the capability gate through set_config")
    try:
        gate_off = await client.get("/sync/capabilities")
        gate_payload = gate_off.json()
        require(gate_off.status_code == 200 and gate_payload.get("ready") is False,
                f"gate off did not advertise ready:false: {gate_off.status_code} {gate_off.text}")
        require(gate_payload.get("contracts", {}).get("w2_04_delete_privacy") == 1,
                f"gate off changed the fixed delete-privacy contract: {gate_payload}")

        gate_sid = "tc07-gate-off"
        await _seed_conversation(
            gate_sid,
            messages=[("tc07-m1", "user", "visible", "tc07-k1")],
            events=[("assistant", "ledger-only", "tc07-k1", "tc07-lm1")],
        )
        response = await client.delete(f"/sync/conversations/{gate_sid}")
        require(response.status_code == 200,
                f"conversation delete failed while capability gate was off: {response.text}")
        stamped_ids = {row["message_id"] for row in await _pool_fetch(
            "SELECT message_id FROM message_tombstones WHERE session_id = $1", gate_sid)}
        require({"tc07-m1", "tc07-lm1"} <= stamped_ids,
                f"gate off stopped delete stamping visible message ids: {sorted(stamped_ids)}")
        require(await _pool_fetchval(
            "SELECT EXISTS(SELECT 1 FROM turn_tombstones "
            "WHERE session_id = $1 AND turn_key = 'tc07-k1')", gate_sid),
            "gate off stopped delete stamping the visible turn key")
        late = await client.put(f"/sync/conversations/{gate_sid}/messages/tc07-m1", json={
            "role": "user", "content": "late replay", "turnKey": "tc07-k1"})
        require(late.status_code == 410,
                f"gate off let a late PUT resurrect a deleted message: "
                f"{late.status_code} {late.text}")
    finally:
        require(await config.set_config(gate_key, "true"),
                "could not restore the capability gate after the gate-off guard")

    await _pool_execute("ALTER TABLE chat_messages DROP COLUMN reminder_source_id")
    probe_payload = (await client.get("/sync/capabilities")).json()
    require(probe_payload["ready"] is False
            and probe_payload["contracts"].get("w2_04_delete_privacy") == 1,
            f"missing ticket-C schema did not fail closed with a fixed contract: {probe_payload}")
    await database.init_tables()
    require((await client.get("/sync/capabilities")).json()["ready"] is True,
            "idempotent migration did not restore capability readiness")

    database._w2_04_ready = False
    try:
        flag_payload = (await client.get("/sync/capabilities")).json()
        require(flag_payload["ready"] is False
                and flag_payload["contracts"].get("w2_04_delete_privacy") == 1,
                f"schema-only probe ignored the failed current-process init flag: {flag_payload}")
        with patch.object(app_module, "MEMORY_ENABLED", False):
            require((await client.get("/sync/capabilities")).json()["ready"] is False,
                    "MEMORY_ENABLED=false was reported ready without initialization")
    finally:
        database._w2_04_ready = True

    gate_sentinel = f"TC07_DSN_{uuid.uuid4().hex}"
    async def _gate_crash(*args, **kwargs):
        raise RuntimeError(gate_sentinel)
    with patch.object(app_module, "get_config_bool", _gate_crash):
        response = await client.get("/sync/capabilities")
    require(response.status_code == 200 and response.json()["ready"] is False,
            f"gate read failure did not fail closed: {response.status_code} {response.text}")
    require(gate_sentinel not in response.text,
            "capability error response leaked an exception or database detail")
    passed("T-C-07 capability shape, readiness, public auth layer and live admin gate are fail-closed")

    begin("T-C-08")
    await _w204_reset_tables()
    zero_sid, bumped_sid = "tc08-zero", "tc08-bumped"
    await _seed_conversation(zero_sid, messages=[("tc08-zero-m", "user", "zero", "tc08-zero-k")])
    await _seed_conversation(
        bumped_sid,
        messages=[("tc08-bump-u", "user", "u", "tc08-bump-k"),
                  ("tc08-bump-a", "assistant", "a", "tc08-bump-k")],
        events=[("user", "u", "tc08-bump-k", "tc08-bump-u"),
                ("assistant", "a", "tc08-bump-k", "tc08-bump-a")],
    )
    await client.delete(f"/sync/conversations/{bumped_sid}/messages/tc08-bump-a")
    listed = {c["id"]: c for c in await database.sync_get_conversations()}
    require(isinstance(listed[zero_sid].get("source_rev"), int)
            and listed[zero_sid]["source_rev"] == 0,
            f"a never-bumped conversation did not list integer source_rev=0: {listed[zero_sid]}")
    detail = await database.sync_get_conversation(bumped_sid)
    require(listed[bumped_sid]["source_rev"] == detail["source_rev"],
            f"list/detail source_rev disagree: list={listed[bumped_sid]} detail={detail}")
    old_updated, old_rev = listed[zero_sid]["updated_at"], listed[zero_sid]["source_rev"]
    pool = await database.get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await database._bump_source_rev_tx(conn, zero_sid)
    listed_after = {c["id"]: c for c in await database.sync_get_conversations()}
    require(listed_after[zero_sid]["updated_at"] == old_updated
            and listed_after[zero_sid]["source_rev"] == old_rev + 1,
            "a source-revision-only change was hidden by the conversation list")
    passed("T-C-08 conversation lists expose integer source_rev consistent with detail reads")

    begin("T-C-09")
    require(hasattr(database, "_search_final_check")
            and hasattr(database, "_search_initial_state_tx"),
            "search has no two-stage snapshot/final-check seam")
    search_source = inspect.getsource(database.search_chat_messages)
    require('transaction(isolation="repeatable_read", readonly=True)' in search_source,
            "search phase one is not a repeatable-read readonly snapshot")
    await _w204_reset_tables()
    doomed, healthy = "tc09-doomed", "tc09-healthy"
    for sid in (doomed, healthy):
        await _seed_conversation(
            sid,
            messages=[(f"{sid}-m", "user", f"needle body {sid}", f"{sid}-k")],
        )
        await _pool_execute("UPDATE chat_conversations SET title = $2 WHERE id = $1",
                            sid, f"needle title {sid}")
    original_final = database._search_final_check
    fired = []
    async def _delete_before_final(conn, results, initial_state):
        if not fired:
            fired.append(True)
            await database.sync_delete_conversation(doomed)
        return await original_final(conn, results, initial_state)
    with patch.object(database, "_search_final_check", _delete_before_final):
        results = await database.search_chat_messages("needle", limit=20, context_size=2)
    require(fired, "the search final-check seam was never reached")
    ids = {r["conversation_id"] for r in results["message_matches"]}
    title_ids = {r["conversation_id"] for r in results["title_matches"]}
    require(doomed not in ids and doomed not in title_ids,
            f"search returned committed-deleted content: {results}")
    require(healthy in ids and healthy in title_ids,
            f"search final check damaged an unaffected conversation: {results}")
    require(results["message_matches"][0]["matches"][0].get("context"),
            "search final check changed the result/context shape")

    await _w204_reset_tables()
    stale, control = "tc09-stale", "tc09-control"
    for sid in (stale, control):
        await _seed_conversation(
            sid,
            messages=[(f"{sid}-m", "user", f"phaseone body {sid}", f"{sid}-k")],
        )
    original_initial = database._search_initial_state_tx
    bumped = []
    async def _bump_during_phase_one(conn, session_ids):
        if not bumped:
            bumped.append(True)
            pool = await database.get_pool()
            async with pool.acquire() as other:
                async with other.transaction():
                    await database._bump_source_rev_tx(other, stale)
        return await original_initial(conn, session_ids)
    with patch.object(database, "_search_initial_state_tx", _bump_during_phase_one):
        results = await database.search_chat_messages("phaseone", limit=20, context_size=2)
    ids = {r["conversation_id"] for r in results["message_matches"]}
    require(bumped and stale not in ids and control in ids,
            f"phase-one content and initial rev were not from one snapshot: {results}")

    calls = []
    async def _fake_search(*args, **kwargs):
        calls.append((args, kwargs))
        return {"title_matches": [{"conversation_id": "tc09-route", "title": "route",
                                   "project_id": None, "date": None}],
                "message_matches": []}
    with patch.object(database, "search_chat_messages", _fake_search):
        response = await client.get("/search/messages", params={"q": "route"})
        tool_text, _ = await app_module._execute_gateway_tool(
            "gateway_search_conversations", {"query": "route"}, {"project_id": None})
    require(response.status_code == 200 and response.json()["title_matches"][0]["title"] == "route",
            "the public search route bypassed the shared database search primitive")
    require("route" in tool_text and len(calls) == 2,
            "the model search tool bypassed the shared database search primitive")
    passed("T-C-09 search uses one phase-one snapshot and filters changed sources before both callers return")

    begin("T-C-10")
    inherited = {
        "T-S": 34, "T-W1-01-": 4, "T-W1-06-": 4, "T-W1-08-": 6,
        "T-W2-01-": 12, "T-W2-02-": 22, "T-W2-03-": 25, "T-W2-04-": 40,
    }
    for prefix, expected in inherited.items():
        actual = len([name for name in PASSED if name.startswith(prefix)])
        require(actual == expected,
                f"ticket C changed inherited guard count {prefix}: {actual} != {expected}")
    require(sum(inherited.values()) == 147, "the inherited ticket-C baseline must stay at 147")
    passed("T-C-10 all 147 inherited permanent guards still ran and pass unchanged")

    begin("T-C-11")
    builder_source = inspect.getsource(app_module.build_system_prompt_with_memories)
    require('"sourceId": source["id"]' in builder_source
            and '"sourceRev": data["source_rev"]' in builder_source,
            "ev_handoff no longer carries the snapshot sourceId/sourceRev pair")
    for streamer in (app_module._stream_with_tools, app_module.stream_and_capture):
        stream_source = inspect.getsource(streamer)
        require("'ev_handoff': prompt_meta['handoff']" in stream_source,
                f"{streamer.__name__} no longer emits the frozen handoff payload")
        require("source_rev" not in stream_source,
                f"{streamer.__name__} re-reads or guesses a source revision at emission time")
    passed("T-C-11 both stream paths emit the snapshot-frozen ev_handoff source identity")

    begin("T-C-12")
    require(await _pool_fetchval(
        "SELECT EXISTS(SELECT 1 FROM information_schema.columns "
        "WHERE table_name = 'chat_messages' AND column_name = 'reminder_source_id')"),
        "chat_messages.reminder_source_id migration is missing")
    require(len(database._message_content_values({})) == 23,
            "the shared message serializer did not gain exactly one nullable field")
    await _w204_reset_tables()
    migration_sessions = [f"tc12-migration-{index}" for index in range(3)]
    for index, migration_sid in enumerate(migration_sessions):
        await _seed_conversation(
            migration_sid,
            messages=[(f"{migration_sid}-m", "user", f"legacy-{index}",
                       f"{migration_sid}-k")],
        )
    migration_before = [dict(row) for row in await _pool_fetch(
        "SELECT id, conversation_id, role, content, turn_key, sort_order "
        "FROM chat_messages WHERE conversation_id = ANY($1::text[]) ORDER BY id",
        migration_sessions,
    )]
    await _pool_execute("ALTER TABLE chat_messages DROP COLUMN reminder_source_id")
    await database.init_tables()
    await database.init_tables()
    migration_after = [dict(row) for row in await _pool_fetch(
        "SELECT id, conversation_id, role, content, turn_key, sort_order "
        "FROM chat_messages WHERE conversation_id = ANY($1::text[]) ORDER BY id",
        migration_sessions,
    )]
    require(migration_after == migration_before and len(migration_after) == 3,
            f"reminder_source_id migration rewrote legacy message rows: "
            f"before={migration_before} after={migration_after}")
    require(await _pool_fetchval(
        "SELECT COUNT(*) FROM chat_messages WHERE conversation_id = ANY($1::text[]) "
        "AND reminder_source_id IS NULL", migration_sessions) == 3,
        "legacy message rows did not receive the nullable reminder_source_id default")
    await _w204_reset_tables()
    single, legacy, imported, missing = (
        "tc12-single", "tc12-legacy", "tc12-import", "tc12-missing")
    for sid in (single, missing):
        response = await client.post("/sync/conversations", json={"id": sid, "title": sid})
        require(response.status_code == 200, f"failed to create ticket-C fixture {sid}")
    response = await client.put(f"/sync/conversations/{single}/messages/tc12-single-m", json={
        "role": "assistant", "content": "single", "reminderSourceId": "reminder-single"})
    require(response.status_code == 200, f"single reminderSourceId write failed: {response.text}")
    response = await client.put(f"/sync/conversations/{missing}/messages/tc12-missing-m", json={
        "role": "user", "content": "missing"})
    require(response.status_code == 200, f"missing-field write failed: {response.text}")
    await _upsert_config("sync_legacy_write_enabled", "true")
    response = await client.put(f"/sync/conversations/{legacy}", json={
        "title": legacy, "messages": [{"id": "tc12-legacy-m", "role": "user",
        "content": "legacy", "reminder_source_id": "reminder-legacy"}]})
    require(response.status_code == 200, f"legacy reminder_source_id write failed: {response.text}")
    response = await client.post("/sync/import", json={"projects": [], "conversations": [{
        "id": imported, "title": imported, "messages": [{"id": "tc12-import-m",
        "role": "assistant", "content": "import", "reminderSourceId": "reminder-import"}]}]})
    require(response.status_code == 200 and imported in response.json()["imported_conversation_ids"],
            f"import reminderSourceId write failed: {response.text}")
    expectations = {
        single: "reminder-single", legacy: "reminder-legacy", imported: "reminder-import",
        missing: None,
    }
    for sid, expected in expectations.items():
        detail = (await client.get(f"/sync/conversations/{sid}")).json()
        require(detail["messages"][0].get("reminder_source_id") == expected,
                f"detail lost reminder_source_id for {sid}: {detail['messages'][0]}")

    exported = await client.get("/sync/export")
    require(exported.status_code == 200 and zipfile.is_zipfile(io.BytesIO(exported.content)),
            "sync export did not produce a backup zip")
    await _w204_reset_tables()
    response = await client.post("/sync/import-backup", files={"file": (
        "ticket-c.zip", exported.content, "application/zip")})
    require(response.status_code == 200 and response.json()["failed_conversations"] == 0,
            f"backup restore failed reminder round-trip: {response.text}")
    for sid, expected in expectations.items():
        detail = (await client.get(f"/sync/conversations/{sid}")).json()
        require(detail["messages"][0].get("reminder_source_id") == expected,
                f"backup round-trip lost reminder_source_id for {sid}")

    upstream_sid = "tc12-upstream"
    response = await client.post(
        "/sync/conversations", json={"id": upstream_sid, "title": upstream_sid})
    require(response.status_code == 200,
            f"failed to create the upstream isolation fixture: {response.text}")
    response = await client.put(f"/sync/conversations/{upstream_sid}/messages/tc12-upstream-m", json={
        "role": "assistant", "content": "upstream body", "reminderSourceId": "tc12-rs"})
    require(response.status_code == 200,
            f"failed to seed the upstream isolation fixture: {response.text}")
    pool = await database.get_pool()
    async with pool.acquire() as conn:
        handoff_messages = [
            dict(row) for row in await database._handoff_messages_tx(conn, upstream_sid)
        ]
    require(handoff_messages, "the handoff reader did not return its seeded message")
    for message in handoff_messages:
        require(not {"reminder_source_id", "reminderSourceId"}.intersection(message),
                f"handoff upstream row exposed reminder source keys: {sorted(message)}")
    require("tc12-rs" not in json.dumps(handoff_messages, ensure_ascii=False, default=str),
            "handoff upstream row exposed the reminder source value")
    passed("T-C-12 reminder_source_id round-trips all sync channels and stays out of upstream messages")


class _MNResponse:
    def __init__(self, status_code: int = 200, payload: Any = None) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> Any:
        return self._payload


class _MNClient:
    response: Any = None
    responses: list[Any] | None = None
    error: BaseException | None = None
    calls: int = 0

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def __aenter__(self) -> "_MNClient":
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False

    async def post(self, *args: Any, **kwargs: Any) -> Any:
        index = self.calls
        type(self).calls += 1
        if self.error:
            raise self.error
        if self.responses is None:
            return self.response
        if index >= len(self.responses):
            raise AssertionError("extractor posted more than fixture allows")
        item = self.responses[index]
        if isinstance(item, BaseException):
            raise item
        return item


async def _mn_extractor_case(*, key: str = "key", response: Any = None,
                             responses: list[Any] | None = None,
                             error: BaseException | None = None,
                             trace: bool = False) -> Any:
    async def _resolver(_model: str) -> tuple[str, str, str]:
        return "http://memory.test/chat/completions", key, "openai"

    _MNClient.response = response
    _MNClient.responses = responses
    _MNClient.error = error
    _MNClient.calls = 0
    try:
        with patch.object(database, "resolve_model_endpoint", _resolver), patch.object(
            memory_extractor.httpx, "AsyncClient", _MNClient
        ):
            result = await memory_extractor.extract_memories([
                {"role": "user", "content": "remember this public contract"},
            ])
            calls = _MNClient.calls
            remaining = None if responses is None else max(0, len(responses) - calls)
            return (result, calls, remaining) if trace else result
    finally:
        _MNClient.response = None
        _MNClient.responses = None
        _MNClient.error = None
        _MNClient.calls = 0


# ---------------------------------------------------------------------------
# W2-05 | default-global scope and read-only ledger reconciliation
# ---------------------------------------------------------------------------

_W205_EXPLAINED = {
    "unknown_scope_excluded",
    "user_deleted_keeps_assistant_exact",
    "deletion_anchor_unverifiable",
    "assistant_without_usage",
}
_W205_UNEXPLAINED = {
    "turn_orphan",
    "turn_cross_session",
    "order_break",
    "scope_split",
    "duplicate_user_in_turn",
    "turn_key_conflict",
    "session_tombstone_survivor",
    "turn_tombstone_survivor",
    "message_tombstone_survivor",
    "user_anchor_invalid",
    "assistant_anchor_non_user",
    "role_invalid",
    "turn_key_split",
}


def _w205_reconcile():
    fn = getattr(database, "reconcile_event_ledger", None)
    require(callable(fn), "T-W2-05 reconcile_event_ledger is missing")
    return fn


def _w205_bucket_count(result: dict, group: str, name: str) -> int:
    return result[group][name]["count"]


def _w205_unexplained_total(result: dict) -> int:
    return sum(_w205_bucket_count(result, "unexplained", name) for name in _W205_UNEXPLAINED)


def _w205_scope(*, known: bool, ledger_project_id=None, mode: str,
                 context_project_id=None, event_code=None) -> dict:
    return {
        "scope_known": known,
        "ledger_project_id": ledger_project_id,
        "context_mode": mode,
        "context_project_id": context_project_id,
        "event_code": event_code,
    }


async def _w205_scope_chat(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    payload: dict,
    expected_known: bool,
    expected_project_id,
    must_contain=(),
    must_not_contain=(),
    event_code=None,
    stream: bool = False,
    on_provider=None,
) -> tuple[str, str]:
    """Run one real chat path and return its captured upstream request and stdout."""
    sent = []
    output = io.StringIO()
    body = {
        "model": "mock-model",
        "stream": stream,
        "conversation_id": session_id,
        "turn_key": f"{session_id}-turn",
        "messages": [{"role": "user", "content": "W205SENT scope probe"}],
        **payload,
    }
    kwargs = {
        "captured": sent,
        "on_provider": on_provider,
    }
    if stream:
        kwargs["sse_events"] = [_DELTA, _USAGE_TAIL, "data: [DONE]\n\n"]
    else:
        kwargs["json_body"] = {
            "choices": [{"message": {"content": "w205 response"}}],
            "model": "mock-model",
        }
    with patch.object(database, "get_embedding", _none_embedding), redirect_stdout(output):
        response = await _chat(client, body, **kwargs)
        require(response.status_code == 200,
                f"scope chat failed: {session_id} -> {response.status_code} {response.text[:200]}")
        rows = await _await_ledger(session_id, 2)
        await _settle_background()
    require(len(rows) == 2 and all(
        row["scope_known"] is expected_known
        and row["project_id"] == expected_project_id
        for row in rows
    ), f"endpoint wrote wrong scope for {session_id}: "
       f"{[(r['scope_known'], r['project_id']) for r in rows]}")
    require(bool(sent), f"scope chat never reached the captured upstream: {session_id}")
    joined = json.dumps(sent[-1], ensure_ascii=False)
    for marker in must_contain:
        require(marker in joined, f"scope chat hid required marker {marker}: {session_id}")
    for marker in must_not_contain:
        require(marker not in joined, f"scope chat leaked forbidden marker {marker}: {session_id}")
    if event_code is not None:
        require(f"event={event_code}" in output.getvalue(),
                f"scope chat lost event={event_code}: {session_id}")
    return joined, output.getvalue()


async def test_w2_05_scope_contract(client: httpx.AsyncClient) -> None:
    begin("T-W2-05-01")
    await _truncate("conversations", "chat_conversations", "chat_projects")
    await _pool_execute("INSERT INTO chat_projects (id, name) VALUES ('w205-live', 'live')")
    await _pool_execute(
        "INSERT INTO chat_conversations (id, title, project_id) VALUES "
        "('w205-meta-live','c','w205-live'), "
        "('w205-meta-dead','c','w205-gone'), ('w205-meta-global','c',NULL)"
    )
    pool = await database.get_pool()
    async with pool.acquire() as conn:
        resolve = database._resolve_scope_tx
        require(await resolve(
            conn, "w205-meta-live", client_gave_conv_id=True,
            project_id_present=False, payload_project_id=None,
        ) == (True, "w205-live", "live_project", "w205-live", None),
                "metadata project + absent payload drifted")
        require(await resolve(
            conn, "w205-meta-live", client_gave_conv_id=True,
            project_id_present=True, payload_project_id=None,
        ) == (True, "w205-live", "live_project", "w205-live", "scope_mismatch"),
                "metadata project + explicit null must stay live and report mismatch")
        require(await resolve(
            conn, "w205-meta-dead", client_gave_conv_id=True,
            project_id_present=True, payload_project_id="w205-live",
        ) == (True, "w205-gone", "quarantined_project", None,
              "scope_project_missing"),
                "deleted metadata project must preserve attribution but quarantine reads")
        require(await resolve(
            conn, "w205-meta-global", client_gave_conv_id=True,
            project_id_present=False, payload_project_id=None,
        ) == (True, None, "global", None, None),
                "metadata NULL must stay known-global")
        require(await resolve(
            conn, "w205-meta-global", client_gave_conv_id=True,
            project_id_present=True, payload_project_id="w205-live",
        ) == (True, None, "global", None, "scope_mismatch"),
                "global metadata must reject a payload project as read authority")
        for client_owned in (False, True):
            require(await resolve(
                conn, f"w205-valid-{int(client_owned)}", client_gave_conv_id=client_owned,
                project_id_present=True, payload_project_id="w205-live",
            ) == (True, "w205-live", "live_project", "w205-live",
                  "scope_payload_trusted"),
                    "a verified payload project must be trusted for either session source")
            require(await resolve(
                conn, f"w205-null-{int(client_owned)}", client_gave_conv_id=client_owned,
                project_id_present=True, payload_project_id=None,
            ) == (True, None, "global", None, None),
                    "explicit null must be known-global for either session source")
        require(await resolve(
            conn, "w205-absent", client_gave_conv_id=True,
            project_id_present=False, payload_project_id=None,
        ) == (True, None, "global", None, "scope_default_global"),
                "an absent project key must default to known-global")
        require(await resolve(
            conn, "w205-unverified", client_gave_conv_id=True,
            project_id_present=True, payload_project_id="w205-gone",
        ) == (False, None, "quarantined_project", None, "scope_unverified"),
                "a syntactically valid missing project must stay unknown")
        for invalid in ("", "   ", False, 0, 5, [], {}):
            require(await resolve(
                conn, "w205-defensive", client_gave_conv_id=False,
                project_id_present=True, payload_project_id=invalid,
            ) == (False, None, "quarantined_project", None, "scope_unverified"),
                    f"internal defensive scope row promoted invalid input: {invalid!r}")
    passed("T-W2-05-01 the eight-row five-field scope authority contract holds against PostgreSQL")

    begin("T-W2-05-02")
    await _truncate(
        "conversations", "memories", "chat_messages", "chat_conversations",
        "chat_projects", "project_file_chunks", "compression_summaries",
    )
    w205_config_keys = (
        "memory_enabled", "max_inject", "extract_interval",
        "calendar_inject_enabled", "scene_inject_enabled", "handoff_enabled",
        "tool_drawer_enabled", "memory_event_ledger_write_enabled",
    )
    w205_config_before = {
        key: await _config_row(key)
        for key in w205_config_keys
    }
    w205_counter_before = app_module._conversation_counter
    await _upsert_config("memory_enabled", "true")
    await _upsert_config("max_inject", "15")
    await _upsert_config("extract_interval", "999999")
    await _upsert_config("calendar_inject_enabled", "false")
    await _upsert_config("scene_inject_enabled", "false")
    await _upsert_config("handoff_enabled", "false")
    await _upsert_config("tool_drawer_enabled", "false")
    await _set_ledger_gate(True)
    app_module._conversation_counter = 0

    project_a = "w205-project-a"
    project_b = "w205-project-b"
    orphan_project = "w205-project-orphan"
    unknown_project = "w205-project-x"
    await _pool_execute(
        "INSERT INTO chat_projects (id, name, instructions) VALUES "
        "($1, 'A', 'W205SENT_INS_A'), ($2, 'B', 'W205SENT_INS_B'), "
        "($3, 'orphan', 'W205SENT_INS_ORPHAN')",
        project_a, project_b, orphan_project,
    )
    for content, pid in (
        ("W205SENT_MEM_G", None),
        ("W205SENT_MEM_A", project_a),
        ("W205SENT_MEM_B", project_b),
        ("W205SENT_MEM_ORPHAN", orphan_project),
        ("W205SENT_MEM_X", unknown_project),
    ):
        await _seed_memory(content, locked=True, project_id=pid)

    conversation_rows = (
        ("w205-conv-global", "W205SENT_CONV_G", None),
        ("w205-conv-a", "W205SENT_CONV_A", project_a),
        ("w205-conv-b", "W205SENT_CONV_B", project_b),
        ("w205-conv-orphan", "W205SENT_CONV_ORPHAN", orphan_project),
        ("w205-conv-x", "W205SENT_CONV_X", unknown_project),
    )
    for sid, title, pid in conversation_rows:
        await _pool_execute(
            "INSERT INTO chat_conversations (id, title, project_id) VALUES ($1, $2, $3)",
            sid, title, pid,
        )
    for index in range(4):
        await _pool_execute(
            "INSERT INTO chat_messages "
            "(id, conversation_id, role, content, sort_order) VALUES ($1,$2,$3,$4,$5)",
            f"w205-orphan-message-{index}", "w205-conv-orphan",
            "user" if index % 2 == 0 else "assistant",
            f"W205SENT_HANDOFF_ORPHAN_{index}", index,
        )
    for pid, suffix in ((orphan_project, "ORPHAN"), (unknown_project, "X")):
        await _pool_execute(
            "INSERT INTO project_file_chunks "
            "(project_id, file_id, file_name, chunk_index, content) "
            "VALUES ($1,$2,$3,0,$4)",
            pid, f"w205-file-{suffix.lower()}", f"{suffix}.txt", f"W205SENT_FILE_{suffix}",
        )
    await _pool_execute("DELETE FROM chat_projects WHERE id = $1", orphan_project)

    private_markers = (
        "W205SENT_INS_A", "W205SENT_INS_B", "W205SENT_INS_ORPHAN",
        "W205SENT_MEM_A", "W205SENT_MEM_B",
        "W205SENT_MEM_ORPHAN", "W205SENT_MEM_X", "W205SENT_CONV_ORPHAN",
        "W205SENT_CONV_X", "W205SENT_FILE_ORPHAN", "W205SENT_FILE_X",
    )

    # Arms 1/2: absent and explicit-null requests are known global and see only G.
    for label, payload in (("absent", {}), ("null", {"project_id": None})):
        await _w205_scope_chat(
            client,
            session_id=f"w205-e2e-{label}",
            payload=payload,
            expected_known=True,
            expected_project_id=None,
            must_contain=("W205SENT_MEM_G",),
            must_not_contain=private_markers,
        )

    # Metadata-bearing cases are duplicated so buffered and streaming finalizers both
    # prove that the same immutable scope reaches the prompt and ledger.
    for mode_name, stream in (("buffered", False), ("stream", True)):
        conflict_sid = f"w205-e2e-conflict-{mode_name}"
        global_sid = f"w205-e2e-global-{mode_name}"
        orphan_sid = f"w205-e2e-orphan-{mode_name}"
        for sid, pid in (
            (conflict_sid, project_a),
            (global_sid, None),
            (orphan_sid, orphan_project),
        ):
            await _pool_execute(
                "INSERT INTO chat_conversations (id, title, project_id) VALUES ($1, 'scope', $2)",
                sid, pid,
            )

        # Arm 3: metadata A wins over payload B for prompt and ledger.
        await _w205_scope_chat(
            client,
            session_id=conflict_sid,
            payload={"project_id": project_b},
            expected_known=True,
            expected_project_id=project_a,
            must_contain=("W205SENT_INS_A", "W205SENT_MEM_G", "W205SENT_MEM_A"),
            must_not_contain=("W205SENT_INS_B", "W205SENT_MEM_B"),
            event_code="scope_mismatch",
            stream=stream,
        )

        # Arm 4: global metadata rejects a payload project as read authority.
        await _w205_scope_chat(
            client,
            session_id=global_sid,
            payload={"project_id": project_b},
            expected_known=True,
            expected_project_id=None,
            must_contain=("W205SENT_MEM_G",),
            must_not_contain=(
                "W205SENT_INS_A", "W205SENT_INS_B", "W205SENT_MEM_A",
                "W205SENT_MEM_B", "W205SENT_MEM_ORPHAN", "W205SENT_MEM_X",
            ),
            event_code="scope_mismatch",
            stream=stream,
        )

        # Arm 5: missing metadata may trust a verified live payload project.
        await _w205_scope_chat(
            client,
            session_id=f"w205-e2e-trusted-{mode_name}",
            payload={"project_id": project_a},
            expected_known=True,
            expected_project_id=project_a,
            must_contain=("W205SENT_INS_A", "W205SENT_MEM_G", "W205SENT_MEM_A"),
            must_not_contain=("W205SENT_INS_B", "W205SENT_MEM_B"),
            event_code="scope_payload_trusted",
            stream=stream,
        )

    # Arms 6/7: quarantine must block every project read boundary even when orphaned
    # SQL rows remain. Keep handoff enabled so its zero-call proof is meaningful.
    await _upsert_config("handoff_enabled", "true")
    quarantine_calls = {"project": [], "file": [], "handoff": []}
    original_project = database.get_project_by_id
    original_file = database.search_file_chunks
    original_handoff = database.get_handoff_source

    async def recording_project(*args, **kwargs):
        quarantine_calls["project"].append((args, kwargs))
        return await original_project(*args, **kwargs)

    async def recording_file(*args, **kwargs):
        quarantine_calls["file"].append((args, kwargs))
        return await original_file(*args, **kwargs)

    async def recording_handoff(*args, **kwargs):
        quarantine_calls["handoff"].append((args, kwargs))
        return await original_handoff(*args, **kwargs)

    with (
        patch.object(database, "get_project_by_id", recording_project),
        patch.object(database, "search_file_chunks", recording_file),
        patch.object(database, "get_handoff_source", recording_handoff),
    ):
        for mode_name, stream in (("buffered", False), ("stream", True)):
            # Arm 6: a never-existing payload project keeps no ledger attribution.
            await _w205_scope_chat(
                client,
                session_id=f"w205-e2e-unknown-{mode_name}",
                payload={"project_id": unknown_project},
                expected_known=False,
                expected_project_id=None,
                must_contain=("W205SENT_MEM_G",),
                must_not_contain=(
                    "W205SENT_MEM_X", "W205SENT_CONV_X", "W205SENT_FILE_X",
                    "W205SENT_MEM_ORPHAN", "W205SENT_CONV_ORPHAN",
                    "W205SENT_FILE_ORPHAN",
                ),
                event_code="scope_unverified",
                stream=stream,
            )

            # Arm 7: deleted metadata retains historical attribution but reads G only.
            await _w205_scope_chat(
                client,
                session_id=f"w205-e2e-orphan-{mode_name}",
                payload={},
                expected_known=True,
                expected_project_id=orphan_project,
                must_contain=("W205SENT_MEM_G",),
                must_not_contain=(
                    "W205SENT_MEM_ORPHAN", "W205SENT_CONV_ORPHAN",
                    "W205SENT_FILE_ORPHAN", "W205SENT_INS_ORPHAN",
                ),
                event_code="scope_project_missing",
                stream=stream,
            )
    require(all(not calls for calls in quarantine_calls.values()),
            f"quarantine reached a project read boundary: {quarantine_calls!r}")
    await _upsert_config("handoff_enabled", "false")

    global_scope = _w205_scope(known=True, mode="global")
    live_a = _w205_scope(
        known=True, ledger_project_id=project_a, mode="live_project",
        context_project_id=project_a,
    )
    quarantine = _w205_scope(
        known=False, mode="quarantined_project", event_code="scope_unverified",
    )
    orphan_quarantine = _w205_scope(
        known=True, ledger_project_id=orphan_project,
        mode="quarantined_project", event_code="scope_project_missing",
    )

    # Arm 8: execute the real conversation search, not merely the hidden tool-map field.
    import tool_drawer as drawer
    for fn_name in ("route_tools", "build_tools_for_category", "build_full_fallback_tools",
                    "handle_meta_tool", "execute_drawer_tool"):
        fn = getattr(drawer, fn_name, None)
        require(callable(fn) and "scope" in inspect.signature(fn).parameters,
                f"{fn_name} does not accept the frozen request scope")
    if not drawer.CATEGORIES:
        drawer._auto_discover_mcp_tools()
    _, global_conversation_map = drawer.build_tools_for_category(
        "conversation", scope=global_scope)
    _, live_conversation_map = drawer.build_tools_for_category(
        "conversation", scope=live_a)
    require("_gateway_search_conversations" in global_conversation_map
            and "_gateway_search_conversations" in live_conversation_map,
            "drawer did not build the conversation search route for live scopes")
    global_result, _ = await app_module._execute_gateway_tool(
        "_gateway_search_conversations", {"query": "W205SENT_CONV", "limit": 20},
        global_conversation_map["_gateway_search_conversations"],
    )
    live_result, _ = await app_module._execute_gateway_tool(
        "_gateway_search_conversations", {"query": "W205SENT_CONV", "limit": 20},
        live_conversation_map["_gateway_search_conversations"],
    )
    require("W205SENT_CONV_G" in global_result
            and all(marker not in global_result for marker in (
                "W205SENT_CONV_A", "W205SENT_CONV_B", "W205SENT_CONV_ORPHAN",
                "W205SENT_CONV_X",
            )), "global conversation search escaped its NULL-only scope")
    require("W205SENT_CONV_A" in live_result and "W205SENT_CONV_G" not in live_result,
            "live-project conversation search crossed into the global layer")
    require(drawer._conversation_scope_value(orphan_quarantine) is None,
            "quarantine mapped its historical ledger project into conversation search")

    traditional_maps = []

    async def capture_traditional_tools(*args, **kwargs):
        traditional_maps.append(kwargs.get("tool_map", {}))
        yield "data: [DONE]\n\n"

    with (
        patch.object(app_module, "_stream_with_tools", capture_traditional_tools),
        patch.object(database, "get_embedding", _none_embedding),
    ):
        response = await _chat(client, {
            "model": "mock-model", "stream": True,
            "conversation_id": "w205-traditional-global-map",
            "messages": [{"role": "user", "content": "W205SENT scope probe"}],
        })
    require(response.status_code == 200 and len(traditional_maps) == 1,
            "traditional global tool route did not reach the captured tool loop")
    traditional_info = traditional_maps[0].get("_gateway_search_conversations", {})
    require(traditional_info.get("project_id") == "none"
            and traditional_info.get("scope", {}).get("context_mode") == "global",
            "traditional global conversation tool lost the NULL-only sentinel")

    # Arm 9: scope closes the initial route, category builder, full fallback,
    # previous-expanded session state, meta expansion, and executor.
    def exposed_categories(schemas):
        names = {item.get("function", {}).get("name") for item in schemas}
        return {drawer._tool_to_category.get(name) for name in names}

    initial_sid = "w205-drawer-quarantine-initial"
    drawer._sessions.pop(initial_sid, None)
    initial_schemas, _ = await drawer.route_tools(
        "请记住之前聊过的内容", initial_sid, mem_enabled=True,
        search_enabled=False, scope=quarantine, mcp_mode="off",
        reminder_tools_enabled=False,
    )
    require(not ({"memory", "conversation"} & exposed_categories(initial_schemas)),
            "quarantine initial drawer route exposed memory/conversation")
    for category in ("memory", "conversation"):
        schemas, mapping = drawer.build_tools_for_category(category, scope=quarantine)
        require(not schemas and not mapping,
                f"quarantine category builder expanded {category}")

    schemas, tool_map = drawer.build_full_fallback_tools(
        search_enabled=False,
        mem_enabled=True,
        reminder_tools_enabled=False,
        mcp_mode="off",
        scope=quarantine,
    )
    require(not ({"memory", "conversation"} & exposed_categories(schemas))
            and "_gateway_search_conversations" not in tool_map,
            "quarantine full fallback exposed memory/conversation tools")

    previous_sid = "w205-drawer-previous-expanded"
    drawer._sessions.pop(previous_sid, None)
    await drawer.route_tools(
        "请记住我们之前聊过的内容", previous_sid, mem_enabled=True,
        search_enabled=False, scope=live_a, mcp_mode="off",
        reminder_tools_enabled=False,
    )
    require({"memory", "conversation"} <= set(drawer._sessions[previous_sid]["expanded"]),
            "live drawer fixture failed to expand memory/conversation")
    after_schemas, _ = await drawer.route_tools(
        "请记住我们之前聊过的内容", previous_sid, mem_enabled=True,
        search_enabled=False, scope=quarantine, mcp_mode="off",
        reminder_tools_enabled=False,
    )
    require(not ({"memory", "conversation"} & exposed_categories(after_schemas))
            and not ({"memory", "conversation"}
                     & set(drawer._sessions[previous_sid]["expanded"])),
            "quarantine revived a previous expanded drawer category")

    meta_sid = "w205-drawer-meta-quarantine"
    drawer._sessions.pop(meta_sid, None)
    for category in ("memory", "conversation"):
        await drawer.handle_meta_tool(
            "_drawer_request_tools", {"category": category}, meta_sid,
            mcp_mode="off", scope=quarantine,
        )
    require(not ({"memory", "conversation"}
                 & set(drawer._sessions[meta_sid]["expanded"])),
            "quarantine meta-tool expanded a forbidden category")
    for tool_name in ("search_memory", "get_recent", "_gateway_search_conversations"):
        result, _ = await drawer.execute_drawer_tool(
            tool_name, {"query": "must-not-touch"}, scope=quarantine)
        require("scope_quarantined" in str(result),
                f"quarantine executor did not reject {tool_name} with the fixed code")

    # Arm 10: extraction consumes the same three-state scope and never writes on skip.
    extract_calls = []
    process_memories = getattr(app_module, "process_memories_background", None)
    require(callable(process_memories)
            and "scope" in inspect.signature(process_memories).parameters,
            "process_memories_background does not accept the frozen request scope")

    async def recording_extract(*args, **kwargs):
        extract_calls.append((args, kwargs))
        return []

    def extract_material(call):
        return " ".join(str(m.get("content", "")) for m in call[0][0])

    before_memories = await _pool_fetchval("SELECT COUNT(*) FROM memories")
    quarantine_log = io.StringIO()
    with (
        patch.object(app_module, "extract_memories", recording_extract),
        patch.object(database, "get_embedding", _none_embedding),
        redirect_stdout(quarantine_log),
    ):
        quarantine_result = await app_module.process_memories_background(
            "w205-extract-quarantine", "请记住 W205SENT", "ok", "mock-model",
            scope=quarantine, extract_enabled=True, turn_key="w205-extract-quarantine-turn",
            client_gave_conv_id=True, project_id_present=True,
            payload_project_id=unknown_project,
        )
        live_result_extract = await app_module.process_memories_background(
            "w205-extract-live", "请记住 W205SENT", "ok", "mock-model",
            scope=live_a, extract_enabled=True, turn_key="w205-extract-live-turn",
            client_gave_conv_id=True, project_id_present=True,
            payload_project_id=project_a,
        )
        global_result_extract = await app_module.process_memories_background(
            "w205-extract-global", "请记住 W205SENT", "ok", "mock-model",
            scope=global_scope, extract_enabled=True, turn_key="w205-extract-global-turn",
            client_gave_conv_id=True, project_id_present=False, payload_project_id=None,
        )
    require(quarantine_result == {"action": "skip_unverified"}
            and "reason=scope_unverified" in quarantine_log.getvalue(),
            f"quarantine extraction did not emit the frozen skip: {quarantine_result!r}")
    # KIWI-PROJ-02 reversed the live-project half of this arm: a live project turn is
    # now extracted (inside its project) instead of skipped.  Quarantine still never
    # reaches the extractor, so exactly two calls remain: live project, then global.
    require(live_result_extract.get("action") == "extract",
            f"live project extraction did not run inside the project: {live_result_extract!r}")
    require(len(extract_calls) == 2 and global_result_extract.get("action") == "extract",
            f"live and global extraction did not reach the extractor exactly once each: "
            f"{len(extract_calls)} / {global_result_extract!r}")
    require("W205SENT" in extract_material(extract_calls[0])
            and "W205SENT" in extract_material(extract_calls[1]),
            "live/global extraction did not receive its own turn as material")
    require(await _pool_fetchval("SELECT COUNT(*) FROM memories") == before_memories,
            "quarantine/live extraction inserted a memory although the extractor returned none")

    # Arm 11: metadata changing during provider resolution cannot rewrite this request.
    for mode_name, stream in (("buffered", False), ("stream", True)):
        sid = f"w205-e2e-provider-race-{mode_name}"
        await _pool_execute(
            "INSERT INTO chat_conversations (id, title, project_id) VALUES ($1, 'race', $2)",
            sid, project_a,
        )

        async def move_metadata(sid=sid):
            await _pool_execute(
                "UPDATE chat_conversations SET project_id = $1 WHERE id = $2",
                project_b, sid,
            )

        await _w205_scope_chat(
            client,
            session_id=sid,
            payload={},
            expected_known=True,
            expected_project_id=project_a,
            must_contain=("W205SENT_INS_A", "W205SENT_MEM_A"),
            must_not_contain=("W205SENT_INS_B", "W205SENT_MEM_B"),
            stream=stream,
            on_provider=move_metadata,
        )

    # Arm 12: entry-shape rejection happens before a request scope exists.
    snapshot_fn = getattr(app_module, "resolve_scope_snapshot", None)
    require(callable(snapshot_fn), "request-level scope snapshot resolver is missing")
    invalid_cases = (("", "empty"), ("   ", "blank"), (True, "bool"),
                     (0, "zero"), (5, "number"), ([], "list"), ("p" * 257, "too long"))
    for index, (bad, label) in enumerate(invalid_cases):
        calls = []

        async def counted_provider(*args, **kwargs):
            calls.append((args, kwargs))
            return None

        before = await _pool_fetchval("SELECT COUNT(*) FROM conversations")
        with (
            patch.object(app_module, "resolve_provider_for_model", counted_provider),
            patch.object(app_module, "resolve_scope_snapshot",
                         wraps=snapshot_fn) as scope_spy,
        ):
            response = await client.post("/v1/chat/completions", json={
                "model": "mock-model", "stream": False,
                "conversation_id": f"w205-e2e-invalid-{index}", "project_id": bad,
                "messages": [{"role": "user", "content": "must not run"}],
            })
        after = await _pool_fetchval("SELECT COUNT(*) FROM conversations")
        require(response.status_code == 400,
                f"invalid project_id ({label}) must be 400, got {response.status_code}")
        require(response.json() == {"error": "invalid_project_id", "code": "invalid_project_id"},
                f"invalid project_id ({label}) leaked a non-machine response: {response.text!r}")
        require(before == after and not calls and scope_spy.await_count == 0,
                f"invalid project_id ({label}) wrote the ledger, made a scope, or reached routing")

    for key, previous_value in w205_config_before.items():
        if previous_value is None:
            await _pool_execute("DELETE FROM gateway_config WHERE key = $1", key)
        else:
            await _upsert_config(key, str(previous_value))
    app_module._conversation_counter = w205_counter_before
    passed("T-W2-05-02 request scope is validated once and quarantine closes every drawer path")


async def _w205_insert_event(
    event_id: int,
    session_id: str,
    role: str,
    *,
    turn_id=None,
    turn_key=None,
    source_message_id=None,
    scope_known: bool = True,
    project_id=None,
    usage=None,
    content: str = "w205-event",
) -> None:
    usage_json = json.dumps(usage) if usage is not None else None
    await _pool_execute(
        "INSERT INTO conversations "
        "(id, session_id, role, content, model, project_id, scope_known, usage, "
        " turn_id, turn_key, source_message_id) "
        "VALUES ($1,$2,$3,$4,'m',$5,$6,$7::jsonb,$8,$9,$10)",
        event_id, session_id, role, content, project_id, scope_known, usage_json,
        turn_id, turn_key, source_message_id,
    )


async def test_w2_05_reconcile_matrix_and_happy_paths(client: httpx.AsyncClient) -> None:
    begin("T-W2-05-03")
    reconcile = _w205_reconcile()
    await _truncate("conversations", "turn_tombstones", "message_tombstones", "session_source_rev")
    specs = (
        ("user", None, None, None, False, None, None),
        ("assistant", None, None, "legacy-mid", False, None, None),
        ("user", 101, "tk-a", None, True, None, None),
        ("assistant", 201, "tk-b", None, True, None,
         {"prompt": 1, "completion": 1, "cached": 0}),
        ("user", 301, None, "mid-c", True, "matrix-project", None),
        ("assistant", 401, None, "mid-d", True, "matrix-project", None),
        ("user", None, "tk-e", "mid-e", False, None, None),
        ("assistant", None, "tk-f", None, True, None,
         {"prompt": 2, "completion": 1, "cached": 0}),
    )
    expected_matrix: dict[str, int] = {}
    expected_roles = {"user": 0, "assistant": 0, "other": 0}
    expected_scope = {"known_global": 0, "known_project": 0, "unknown": 0}
    next_id = 1000
    for spec_index, (role, turn_id, turn_key, smid, known, pid, usage) in enumerate(specs):
        for duplicate in range(2):
            await _w205_insert_event(
                next_id, f"w205-matrix-{spec_index}-{duplicate}", role,
                turn_id=turn_id, turn_key=turn_key, source_message_id=smid,
                scope_known=known, project_id=pid, usage=usage,
            )
            next_id += 1
        key = (
            f"tid={int(turn_id is not None)},tkey={int(turn_key is not None)},"
            f"smid={int(smid is not None)},known={int(known)},pid={int(pid is not None)},"
            f"usage={int(role == 'assistant' and usage is not None)}"
        )
        expected_matrix[key] = expected_matrix.get(key, 0) + 2
        expected_roles[role] += 2
        if not known:
            expected_scope["unknown"] += 2
        elif pid is None:
            expected_scope["known_global"] += 2
        else:
            expected_scope["known_project"] += 2
    result = await reconcile(sample_limit=50)
    require(result["total_rows"] == 16, f"fact matrix lost rows: {result['total_rows']}")
    require(result["matrix"] == expected_matrix,
            f"fact matrix drifted: {result['matrix']!r} != {expected_matrix!r}")
    require(result["roles"] == expected_roles, f"role totals drifted: {result['roles']!r}")
    require(result["scope"] == expected_scope, f"scope totals drifted: {result['scope']!r}")
    passed("T-W2-05-03 all six ledger facts are counted without origin inference")

    begin("T-W2-05-04")
    await _truncate(
        "conversations", "chat_messages", "chat_conversations", "chat_projects",
        "session_tombstones", "turn_tombstones", "message_tombstones", "session_source_rev",
    )
    await _pool_execute("INSERT INTO chat_projects (id, name) VALUES ('w205-happy-project', 'p')")
    await _upsert_config("memory_enabled", "false")
    await _set_ledger_gate(True)

    async def post_turn(sid, turn_key, **extra):
        body = {
            "model": "mock-model", "stream": False,
            "conversation_id": sid, "turn_key": turn_key,
            "messages": [{"role": "user", "content": f"body-{turn_key}"}],
            **extra,
        }
        response = await _chat(client, body)
        require(response.status_code == 200, f"happy-path request failed: {sid}/{turn_key}")
        return response

    await post_turn("w205-happy-single", "single-1")
    await post_turn("w205-happy-multi", "multi-1")
    await post_turn("w205-happy-multi", "multi-2")
    await post_turn("w205-happy-regen", "regen-1")
    await post_turn("w205-happy-regen", "regen-1", is_regenerate=True)
    await post_turn("w205-happy-project-session", "project-1",
                    project_id="w205-happy-project")
    # The response-header identity is the opt-in v2 contract.  Keep the product
    # default unchanged and scope the fixture to the one lifecycle case that
    # needs to observe the server-generated ID.
    await _upsert_config("session_identity_v2_enabled", "true")
    response = await _chat(client, {
        "model": "mock-model", "stream": False,
        "messages": [{"role": "user", "content": "server generated"}],
        "turn_key": "generated-1",
    })
    generated_sid = response.headers.get("x-kiwi-session-id")
    await _upsert_config("session_identity_v2_enabled", "false")
    require(response.status_code == 200 and generated_sid,
            "missing-conversation-id case did not return a generated identity")
    await _pool_execute(
        "INSERT INTO chat_conversations (id, title, project_id) VALUES "
        "('w205-happy-delete','delete',NULL)"
    )
    await post_turn("w205-happy-delete", "delete-1")
    delete_response = await client.delete("/sync/conversations/w205-happy-delete")
    require(delete_response.status_code == 200, "whole-conversation delete failed")
    for sid, expected in (("w205-happy-single", 2), ("w205-happy-multi", 4),
                          ("w205-happy-regen", 2), ("w205-happy-project-session", 2),
                          (generated_sid, 2)):
        require(len(await _await_ledger(sid, expected)) == expected,
                f"happy-path ledger count drifted for {sid}")
    require(not await _ledger_rows("w205-happy-delete"),
            "whole-conversation delete left ledger rows")
    result = await reconcile(sample_limit=50)
    require(_w205_unexplained_total(result) == 0,
            f"six accepted lifecycle shapes produced unexplained rows: {result['unexplained']!r}")
    passed("T-W2-05-04 six accepted lifecycle shapes reconcile with zero unexplained rows")


async def test_w2_05_reconcile_evidence(client: httpx.AsyncClient) -> None:
    begin("T-W2-05-05")
    reconcile = _w205_reconcile()
    await _truncate(
        "conversations", "chat_messages", "chat_conversations",
        "turn_tombstones", "message_tombstones", "session_source_rev",
    )
    usage = {"prompt": 1, "completion": 1, "cached": 0}

    exact_sid = "w205-exact"
    exact_user_mid = "w205-exact-user"
    exact_assistant_mid = "w205-exact-assistant"
    await _pool_execute(
        "INSERT INTO chat_conversations (id, title) VALUES ($1, 'exact')", exact_sid)
    await _pool_execute(
        "INSERT INTO chat_messages (id, conversation_id, role, content, turn_key, sort_order) "
        "VALUES ($1,$3,'user','u',$1,0), ($2,$3,'assistant','a',$1,1)",
        exact_user_mid, exact_assistant_mid, exact_sid,
    )
    await database.append_turn_events_atomic(
        exact_sid, "u", "a", "m", turn_key=exact_user_mid,
        user_message_id=exact_user_mid, assistant_message_id=exact_assistant_mid,
        usage=usage,
    )
    response = await client.delete(
        f"/sync/conversations/{exact_sid}/messages/{exact_user_mid}?role=user&turn_key={exact_user_mid}"
    )
    require(response.status_code == 200, "exact-evidence delete failed")
    exact_assistant_id = await _pool_fetchval(
        "SELECT id FROM conversations WHERE session_id=$1 AND role='assistant'", exact_sid)

    weak_sid = "w205-weak"
    weak_user_mid = "w205-weak-user"
    weak_assistant_mid = "w205-weak-assistant"
    await database.append_turn_events_atomic(
        weak_sid, "u", "a", "m", turn_key=None,
        user_message_id=weak_user_mid, assistant_message_id=weak_assistant_mid,
        usage=usage,
    )
    response = await client.delete(
        f"/sync/conversations/{weak_sid}/messages/{weak_user_mid}?role=user"
    )
    require(response.status_code == 200, "weak-evidence delete failed")
    weak_assistant_id = await _pool_fetchval(
        "SELECT id FROM conversations WHERE session_id=$1 AND role='assistant'", weak_sid)

    orphan_sid = "w205-unrelated-tombstone"
    orphan_result = await database.append_turn_events_atomic(
        orphan_sid, "u", "a", "m", turn_key="w205-orphan-turn",
        user_message_id="w205-orphan-user", assistant_message_id="w205-orphan-assistant",
        usage=usage,
    )
    await _pool_execute("DELETE FROM conversations WHERE id=$1", orphan_result["turn_id"])
    orphan_assistant_id = await _pool_fetchval(
        "SELECT id FROM conversations WHERE session_id=$1 AND role='assistant'", orphan_sid)
    await _pool_execute(
        "INSERT INTO turn_tombstones (session_id, turn_key) VALUES "
        "('w205-other-session','w205-orphan-turn'), ($1,'unrelated-turn')",
        orphan_sid,
    )
    await _pool_execute(
        "INSERT INTO message_tombstones (session_id, message_id) VALUES "
        "('w205-other-session','w205-orphan-user'), ($1,'unrelated-message')",
        orphan_sid,
    )

    no_usage = await database.append_turn_events_atomic(
        "w205-no-usage", "u", "a", "m", turn_key="w205-no-usage-turn", usage=None)
    no_usage_assistant_id = await _pool_fetchval(
        "SELECT id FROM conversations WHERE session_id='w205-no-usage' AND role='assistant'")
    await _w205_insert_event(
        900000, "w205-unknown-history", "user", scope_known=False,
        content="w205 historical sentinel",
    )

    result = await reconcile(sample_limit=50)
    require(_w205_bucket_count(result, "explained", "user_deleted_keeps_assistant_exact") == 1
            and exact_assistant_id in result["explained"]["user_deleted_keeps_assistant_exact"]["ids"],
            "exact message/turn tombstone evidence was not accepted")
    require(_w205_bucket_count(result, "explained", "deletion_anchor_unverifiable") == 1
            and weak_assistant_id in result["explained"]["deletion_anchor_unverifiable"]["ids"],
            "source-revision evidence was not isolated as a weak explanation")
    require(_w205_bucket_count(result, "unexplained", "turn_orphan") == 1
            and orphan_assistant_id in result["unexplained"]["turn_orphan"]["ids"],
            "an unrelated tombstone incorrectly excused an orphan")
    require(no_usage_assistant_id in result["explained"]["assistant_without_usage"]["ids"],
            "legal NULL assistant usage was not recorded as explained")
    require(900000 in result["explained"]["unknown_scope_excluded"]["ids"],
            "unknown historical scope was not explicitly excluded")
    require(no_usage.get("ok") is True, "NULL-usage fixture failed before reconciliation")
    passed("T-W2-05-05 accepted explanations require exact or explicitly weak database evidence")

    begin("T-W2-05-06")

    async def only_unexplained(expected_bucket: str, expected_id: int) -> None:
        outcome = await reconcile(sample_limit=50)
        require(_w205_bucket_count(outcome, "unexplained", expected_bucket) == 1,
                f"{expected_bucket} count drifted: {outcome['unexplained']!r}")
        require(expected_id in outcome["unexplained"][expected_bucket]["ids"],
                f"{expected_bucket} did not sample offending id {expected_id}")
        require(all(
            _w205_bucket_count(outcome, "unexplained", name) == (1 if name == expected_bucket else 0)
            for name in (
                "turn_orphan", "turn_cross_session", "order_break",
                "scope_split", "duplicate_user_in_turn", "turn_key_conflict",
            )
        ), f"{expected_bucket} overlapped another primary unexplained bucket: {outcome['unexplained']!r}")
        require(all(
            expected_id not in payload["ids"]
            for payload in outcome["explained"].values()
        ), f"{expected_bucket} offender was incorrectly admitted to an explained bucket")

    await _truncate("conversations", "turn_tombstones", "message_tombstones", "session_source_rev")
    await _w205_insert_event(1001, "w205-bad-orphan", "assistant", turn_id=9999)
    await only_unexplained("turn_orphan", 1001)

    await _truncate("conversations", "turn_tombstones", "message_tombstones", "session_source_rev")
    await _w205_insert_event(1101, "w205-cross-user", "user", turn_id=1101)
    await _w205_insert_event(1102, "w205-cross-assistant", "assistant", turn_id=1101)
    await only_unexplained("turn_cross_session", 1102)

    await _truncate("conversations", "turn_tombstones", "message_tombstones", "session_source_rev")
    await _w205_insert_event(1201, "w205-order", "assistant", turn_id=1202)
    await _w205_insert_event(1202, "w205-order", "user", turn_id=1202)
    await only_unexplained("order_break", 1201)

    await _truncate("conversations", "turn_tombstones", "message_tombstones", "session_source_rev")
    await _w205_insert_event(1301, "w205-split", "user", turn_id=1301, scope_known=True)
    await _w205_insert_event(1302, "w205-split", "assistant", turn_id=1301, scope_known=False)
    # Conflict-group buckets sample the group's minimum ledger id (§4.2), not
    # whichever member happened to differ from the first inserted row.
    await only_unexplained("scope_split", 1301)

    await _truncate("conversations", "turn_tombstones", "message_tombstones", "session_source_rev")
    await _w205_insert_event(1401, "w205-dup-user", "user", turn_id=1401)
    await _w205_insert_event(1402, "w205-dup-user", "user", turn_id=1401)
    await _w205_insert_event(1403, "w205-dup-user", "assistant", turn_id=1401,
                             usage={"prompt": 1, "completion": 1, "cached": 0})
    await only_unexplained("duplicate_user_in_turn", 1401)

    await _truncate("conversations", "turn_tombstones", "message_tombstones", "session_source_rev")
    await _w205_insert_event(1501, "w205-key-conflict", "user", turn_id=1501, turn_key="same")
    await _w205_insert_event(1502, "w205-key-conflict", "user", turn_id=1502, turn_key="same")
    await only_unexplained("turn_key_conflict", 1501)

    async def assert_structural(bucket: str, expected_id: int) -> None:
        outcome = await reconcile(sample_limit=50)
        require(_w205_bucket_count(outcome, "unexplained", bucket) > 0
                and expected_id in outcome["unexplained"][bucket]["ids"],
                f"{bucket} did not sample its offending ledger id")
        require(all(
            expected_id not in payload["ids"]
            for payload in outcome["explained"].values()
        ), f"{bucket} offender was incorrectly admitted to an explained bucket")

    await _truncate("conversations", "session_tombstones", "turn_tombstones",
                    "message_tombstones", "session_source_rev")
    await _w205_insert_event(1601, "w205-session-survivor", "user", turn_id=1601)
    await _pool_execute(
        "INSERT INTO session_tombstones (session_id) VALUES ('w205-session-survivor')")
    await assert_structural("session_tombstone_survivor", 1601)

    # Unknown-scope rows remain structural defects when a privacy tombstone exists.
    # They must never be absorbed by the otherwise-explained historical-scope bucket.
    await _truncate("conversations", "session_tombstones", "turn_tombstones",
                    "message_tombstones", "session_source_rev")
    await _w205_insert_event(
        1651, "w205-session-survivor-unknown", "user",
        turn_id=1651, scope_known=False,
    )
    await _pool_execute(
        "INSERT INTO session_tombstones (session_id) "
        "VALUES ('w205-session-survivor-unknown')")
    await assert_structural("session_tombstone_survivor", 1651)

    await _truncate("conversations", "session_tombstones", "turn_tombstones",
                    "message_tombstones", "session_source_rev")
    await _w205_insert_event(1701, "w205-turn-survivor", "user",
                             turn_id=1701, turn_key="w205-dead-turn")
    await _pool_execute(
        "INSERT INTO turn_tombstones (session_id, turn_key) "
        "VALUES ('w205-turn-survivor','w205-dead-turn')")
    await assert_structural("turn_tombstone_survivor", 1701)

    await _truncate("conversations", "session_tombstones", "turn_tombstones",
                    "message_tombstones", "session_source_rev")
    await _w205_insert_event(
        1751, "w205-turn-survivor-unknown", "user",
        turn_id=1751, turn_key="w205-dead-turn-unknown", scope_known=False,
    )
    await _pool_execute(
        "INSERT INTO turn_tombstones (session_id, turn_key) "
        "VALUES ('w205-turn-survivor-unknown','w205-dead-turn-unknown')")
    await assert_structural("turn_tombstone_survivor", 1751)

    await _truncate("conversations", "session_tombstones", "turn_tombstones",
                    "message_tombstones", "session_source_rev")
    await _w205_insert_event(1801, "w205-message-survivor", "user", turn_id=1801,
                             source_message_id="w205-dead-message")
    await _pool_execute(
        "INSERT INTO message_tombstones (session_id, message_id) "
        "VALUES ('w205-message-survivor','w205-dead-message')")
    await assert_structural("message_tombstone_survivor", 1801)

    await _truncate("conversations", "session_tombstones", "turn_tombstones",
                    "message_tombstones", "session_source_rev")
    await _w205_insert_event(
        1851, "w205-message-survivor-unknown", "user",
        turn_id=1851, source_message_id="w205-dead-message-unknown",
        scope_known=False,
    )
    await _pool_execute(
        "INSERT INTO message_tombstones (session_id, message_id) "
        "VALUES ('w205-message-survivor-unknown','w205-dead-message-unknown')")
    await assert_structural("message_tombstone_survivor", 1851)

    for event_id, anchor in ((1901, None), (1902, 999999)):
        await _truncate("conversations", "session_tombstones", "turn_tombstones",
                        "message_tombstones", "session_source_rev")
        await _w205_insert_event(event_id, f"w205-user-anchor-{event_id}", "user",
                                 turn_id=anchor)
        await assert_structural("user_anchor_invalid", event_id)

    await _truncate("conversations", "session_tombstones", "turn_tombstones",
                    "message_tombstones", "session_source_rev")
    await _w205_insert_event(2001, "w205-non-user-anchor", "system", turn_id=2001)
    await _w205_insert_event(2002, "w205-non-user-anchor", "assistant", turn_id=2001,
                             usage={"prompt": 1, "completion": 1, "cached": 0})
    await assert_structural("assistant_anchor_non_user", 2002)

    await _truncate("conversations", "session_tombstones", "turn_tombstones",
                    "message_tombstones", "session_source_rev")
    await _w205_insert_event(2101, "w205-role-invalid", "tool", turn_id=2101)
    await assert_structural("role_invalid", 2101)

    for first_key, second_key in (("left", "right"), (None, "right")):
        await _truncate("conversations", "session_tombstones", "turn_tombstones",
                        "message_tombstones", "session_source_rev")
        await _w205_insert_event(2201, "w205-key-split", "user",
                                 turn_id=2201, turn_key=first_key)
        await _w205_insert_event(2202, "w205-key-split", "assistant",
                                 turn_id=2201, turn_key=second_key,
                                 usage={"prompt": 1, "completion": 1, "cached": 0})
        await assert_structural("turn_key_split", 2201)
    passed("T-W2-05-06 all thirteen unexplained buckets detect their frozen defect shapes")


def _w205_cli(*args: str) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["DATABASE_URL"] = database.DATABASE_URL
    env["PYTHONUTF8"] = "1"
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "ledger_reconcile.py"), *args],
        cwd=ROOT,
        env=env,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=30,
        check=False,
    )


async def test_w2_05_scale_snapshot_and_privacy() -> None:
    reconcile = _w205_reconcile()
    begin("T-W2-05-07")
    await _truncate("conversations", "turn_tombstones", "message_tombstones", "session_source_rev")
    await _w205_insert_event(1, "w205-interleave-a", "user", turn_id=1, turn_key="a")
    await _w205_insert_event(2, "w205-interleave-b", "user", turn_id=2, turn_key="b")
    await _w205_insert_event(
        3, "w205-interleave-a", "assistant", turn_id=1, turn_key="a",
        usage={"prompt": 1, "completion": 1, "cached": 0},
    )
    await _w205_insert_event(
        4, "w205-interleave-b", "assistant", turn_id=2, turn_key="b",
        usage={"prompt": 1, "completion": 1, "cached": 0},
    )
    interleaved = await reconcile(sample_limit=2)
    require(_w205_unexplained_total(interleaved) == 0,
            f"globally interleaved ids were mistaken for deletion/corruption: {interleaved!r}")

    await _truncate("conversations", "turn_tombstones", "message_tombstones", "session_source_rev")
    await _pool_execute(
        "INSERT INTO conversations "
        "(id, session_id, role, content, model, scope_known) "
        "SELECT 200000 + g, 'w205-scale-' || g::text, 'user', 'scale', 'm', FALSE "
        "FROM generate_series(1, 501) AS g"
    )
    scaled = await reconcile(sample_limit=7)
    require(scaled["total_rows"] == 501,
            f"full-table count was capped by session/sample limits: {scaled['total_rows']}")
    require(_w205_bucket_count(scaled, "explained", "unknown_scope_excluded") == 501,
            "501 sessions were not all counted")
    require(len(scaled["explained"]["unknown_scope_excluded"]["ids"]) == 7,
            "sample_limit must cap ids without capping count")

    def assert_no_truncated(value):
        if isinstance(value, dict):
            require("truncated" not in value, "reconcile output grew a truncated pass flag")
            for child in value.values():
                assert_no_truncated(child)
        elif isinstance(value, list):
            for child in value:
                assert_no_truncated(child)

    assert_no_truncated(scaled)
    for invalid in (0, -1, 501):
        try:
            await reconcile(sample_limit=invalid)
        except ValueError:
            pass
        else:
            raise AssertionError(f"function accepted invalid sample_limit={invalid}")
        cli = _w205_cli("--json", "--sample-limit", str(invalid))
        require(cli.returncode == 64,
                f"CLI invalid sample_limit={invalid} must exit 64, got {cli.returncode}")
    passed("T-W2-05-07 interleaving is safe, all sessions count, and only samples are capped")

    begin("T-W2-05-08")
    await _truncate("conversations", "turn_tombstones", "message_tombstones", "session_source_rev")
    await database.append_turn_events_atomic(
        "w205-readonly", "u", "a", "m", turn_key="readonly-turn",
        usage={"prompt": 1, "completion": 1, "cached": 0},
    )
    checksum_sql = (
        "SELECT md5(COALESCE(string_agg(to_jsonb(c)::text, '' ORDER BY id), '')) "
        "FROM conversations c"
    )
    before = await _pool_fetchval(checksum_sql)
    result = await reconcile(sample_limit=50)
    after = await _pool_fetchval(checksum_sql)
    require(before == after, "read-only reconcile changed conversations")
    source = (ROOT / "database.py").read_text(encoding="utf-8")
    require(re.search(
        r"async def reconcile_event_ledger\(.*?transaction\(\s*"
        r"isolation\s*=\s*['\"]repeatable_read['\"]\s*,\s*readonly\s*=\s*True\s*\)",
        source,
        re.S,
    ), "reconcile does not open a repeatable-read read-only transaction")
    pool = await database.get_pool()
    readonly_error = None
    async with pool.acquire() as conn:
        try:
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                await conn.execute("UPDATE conversations SET model='forbidden' WHERE id=-1")
        except asyncpg.ReadOnlySQLTransactionError as exc:
            readonly_error = exc
    require(readonly_error is not None,
            "PostgreSQL did not reject an injected UPDATE in the frozen read-only mode")
    require(result["ok"] is True and _w205_unexplained_total(result) == 0,
            "clean read-only fixture did not reconcile")
    passed("T-W2-05-08 reconciliation uses one repeatable-read read-only snapshot and writes nothing")

    begin("T-W2-05-09")
    await _truncate("conversations", "turn_tombstones", "message_tombstones", "session_source_rev")
    secret_sid = "W205_SECRET_SESSION_NEVER_PRINT"
    secret_body = "绝密中文正文 postgresql://secret:pw@host/db sk-secret-never-print"
    await _w205_insert_event(
        300001, secret_sid, "user", turn_id=300001, turn_key="secret-turn",
        source_message_id="secret-user-id", content=secret_body,
    )
    await _w205_insert_event(
        300002, secret_sid, "assistant", turn_id=300001, turn_key="secret-turn",
        source_message_id="secret-assistant-id", usage=None, content=secret_body,
    )
    private_result = await reconcile(session_id=secret_sid, sample_limit=50)
    require(set(private_result) == {
        "ok", "total_rows", "roles", "scope", "matrix", "explained", "unexplained",
    }, f"top-level reconcile keys drifted: {set(private_result)}")
    require(set(private_result["roles"]) == {"user", "assistant", "other"},
            "role result keys drifted")
    require(set(private_result["scope"]) == {"known_global", "known_project", "unknown"},
            "scope result keys drifted")
    require(set(private_result["explained"]) == _W205_EXPLAINED,
            "explained bucket keys drifted")
    require(set(private_result["unexplained"]) == _W205_UNEXPLAINED,
            "unexplained bucket keys drifted")
    require(all(re.fullmatch(
        r"tid=[01],tkey=[01],smid=[01],known=[01],pid=[01],usage=[01]", key
    ) for key in private_result["matrix"]),
            f"fact matrix exposed an unfrozen key: {private_result['matrix']!r}")
    for group in ("explained", "unexplained"):
        for payload in private_result[group].values():
            require(set(payload) == {"count", "ids"}
                    and isinstance(payload["count"], int)
                    and not isinstance(payload["count"], bool)
                    and isinstance(payload["ids"], list)
                    and all(isinstance(item, int) and not isinstance(item, bool)
                            for item in payload["ids"]),
                    f"{group} bucket contains an unsafe leaf: {payload!r}")
    serialized = json.dumps(private_result, sort_keys=True, ensure_ascii=False)
    require(all(secret not in serialized for secret in (
        secret_sid, "绝密中文正文", "postgresql://", "sk-secret-never-print",
    )), "reconcile return leaked a session id, body, DSN, or API key")

    cli = _w205_cli("--json", "--session", secret_sid, "--sample-limit", "50")
    require(cli.returncode == 0, f"clean CLI run failed: rc={cli.returncode}, stderr={cli.stderr!r}")
    try:
        cli_result = json.loads(cli.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"--json stdout must be exactly one JSON object with no pool chatter: {cli.stdout!r}"
        ) from exc
    require(isinstance(cli_result, dict) and cli_result == private_result,
            "CLI JSON differs from the database function result")
    require(all(secret not in cli.stdout for secret in (
        secret_sid, "绝密中文正文", "postgresql://", "sk-secret-never-print",
    )), "CLI stdout leaked a session id, body, DSN, or API key")
    passed("T-W2-05-09 return values and exact JSON stdout contain no strings, bodies, or identifiers")

    begin("T-W2-05-10")
    db_source = (ROOT / "database.py").read_text(encoding="utf-8")
    tree = ast.parse(db_source)
    frozen_hashes = {
        "get_recent_messages": "8c73cc57ba43ede21829fcbf69f303721244cb95cbc66b01d97a58d60876e0d8",
        # KIWI-PROJ-02 reissued this fingerprint (was b6a63c4c...9ee51c): the reader gained a
        # keyword-only `ledger_scope` that it passes straight through.  Called the old way it
        # still reads every row -- scripts/test_kiwi_proj_02.py T-15 `legacy` holds that.
        "snapshot_recent_conversation": "402cf9515d6121eecee8f9c82a799ee7deb04eb039491d58629a164bfc090bb0",
    }
    actual_hashes = {
        node.name: hashlib.sha256(ast.get_source_segment(db_source, node).encode("utf-8")).hexdigest()
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in frozen_hashes
    }
    require(actual_hashes == frozen_hashes,
            f"old ledger readers changed outside W2-05: {actual_hashes!r}")
    require("W2-05 可从 chat_messages 回填" not in db_source
            and "可由 W2-05 从 chat_messages 回填" not in db_source,
            "database comments still promise the abandoned automatic backfill")
    issues = (ROOT / "KNOWN_ISSUES.md").read_text(encoding="utf-8")
    for phrase in (
        "历史账本行不回填",
        "未知归属行不进新读路径",
        "未带项目默认全局",
        "共享底座",
        "隔离态",
        "W2-05b",
    ):
        require(phrase in issues, f"KNOWN_ISSUES is missing the W2-05 contract: {phrase}")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    readme_en = (ROOT / "README_EN.md").read_text(encoding="utf-8")
    require("scripts/ledger_reconcile.py" in readme,
            "README does not document the read-only reconcile command")
    require("共享底座" in readme and "私有层" in readme and "完全隔离" not in readme,
            "Chinese README still overpromises project isolation")
    require("shared" in readme_en.lower() and "private" in readme_en.lower(),
            "English README does not describe the shared-base/private-layer contract")
    require((ROOT / "scripts" / "ledger_reconcile.py").is_file(),
            "read-only reconciliation CLI is missing")
    main_source = (ROOT / "main.py").read_text(encoding="utf-8")
    require("reconcile_event_ledger" not in main_source,
            "W2-05 accidentally exposed reconciliation through the unauthenticated HTTP app")
    main_tree = ast.parse(main_source)
    handlers = []
    for node in main_tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        assigns_ledger = any(
            isinstance(child, (ast.Assign, ast.AnnAssign))
            and any(
                isinstance(target, ast.Name) and target.id == "ledger_ctx"
                for target in (
                    child.targets if isinstance(child, ast.Assign) else [child.target]
                )
            )
            for child in ast.walk(node)
        )
        if assigns_ledger:
            handlers.append(node)
    require(len(handlers) == 1,
            f"expected one chat handler with ledger_ctx, found {[n.name for n in handlers]}")
    handler = handlers[0]
    snapshot_statements = [
        statement
        for statement in handler.body
        if any(
            isinstance(child, ast.Call)
            and isinstance(child.func, ast.Name)
            and child.func.id == "resolve_scope_snapshot"
            for child in ast.walk(statement)
        )
    ]
    require(len(snapshot_statements) == 1,
            f"chat handler must create exactly one request scope: {len(snapshot_statements)}")
    # The call is formatted across several physical lines. Retire raw payload names only
    # after the complete statement, not halfway through its own argument list.
    snapshot_end = snapshot_statements[0].end_lineno
    forbidden_names = []
    forbidden_body_reads = []
    for node in ast.walk(handler):
        if getattr(node, "lineno", 0) <= snapshot_end:
            continue
        if isinstance(node, ast.Name) and node.id in {"raw_project_id", "project_id_present"}:
            forbidden_names.append((node.id, node.lineno))
        if (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "body"
                and node.func.attr in {"get", "pop"}
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == "project_id"):
            forbidden_body_reads.append((node.func.attr, node.lineno))
    require(not forbidden_names and not forbidden_body_reads,
            f"chat handler rereads raw project scope after snapshot: "
            f"names={forbidden_names!r}, body={forbidden_body_reads!r}")

    prompt_calls = [
        node for node in ast.walk(main_tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "build_system_prompt_with_memories"
    ]
    require(prompt_calls and all(
        any(keyword.arg == "scope" for keyword in call.keywords)
        for call in prompt_calls
    ), "a build_system_prompt_with_memories call bypasses the frozen scope")

    drawer_source = (ROOT / "tool_drawer.py").read_text(encoding="utf-8")
    drawer_tree = ast.parse(drawer_source)
    frozen_drawer_functions = {
        "route_tools", "build_tools_for_category", "build_full_fallback_tools",
        "handle_meta_tool", "execute_drawer_tool",
    }
    drawer_signatures = {
        node.name: {
            arg.arg for arg in node.args.posonlyargs + node.args.args + node.args.kwonlyargs
        }
        for node in drawer_tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in frozen_drawer_functions
    }
    require(set(drawer_signatures) == frozen_drawer_functions
            and all("scope" in args for args in drawer_signatures.values()),
            f"drawer builders are missing the frozen scope parameter: {drawer_signatures!r}")
    passed("T-W2-05-10 old readers are byte-frozen and no-backfill/read-only docs are explicit")


async def test_memory_notice_contracts() -> None:
    begin("T-MN-K-01")
    failure_results = {
        "no_api_key": await _mn_extractor_case(key=""),
        "http_401": await _mn_extractor_case(response=_MNResponse(401, {})),
        "http_429": await _mn_extractor_case(response=_MNResponse(429, {})),
        "timeout": await _mn_extractor_case(
            error=httpx.TimeoutException("secret timeout body")
        ),
        "network:ConnectError": await _mn_extractor_case(
            error=httpx.ConnectError("postgresql://user:pw@host/db")
        ),
        "parse_failed": await _mn_extractor_case(response=_MNResponse(200, {
            "choices": [{"message": {"content": "not-json"}}],
        })),
    }
    for expected_reason, result in failure_results.items():
        require(result == {"ok": False, "reason": expected_reason},
                f"extractor failure reason drifted for {expected_reason}: {result!r}")
    passed("T-MN-K-01 extractor exposes six stable failure reasons")

    begin("T-MN-K-02")
    prepare_called = False
    save_called = False

    async def _snapshot(*args: Any, **kwargs: Any) -> tuple[dict[str, Any], list[dict[str, str]]]:
        return {"conversation": 1}, [{"role": "user", "content": "failed batch"}]

    async def _failed_extract(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"ok": False, "reason": "timeout"}

    async def _must_not_prepare(*args: Any, **kwargs: Any) -> Any:
        nonlocal prepare_called
        prepare_called = True
        raise AssertionError("failed extraction reached memory preparation")

    async def _must_not_save(*args: Any, **kwargs: Any) -> Any:
        nonlocal save_called
        save_called = True
        raise AssertionError("failed extraction reached source marking/save")

    with patch.object(app_module, "_snapshot_extraction_material", _snapshot), patch.object(
        app_module, "extract_memories", _failed_extract
    ), patch.object(app_module, "_prepare_memory_batch", _must_not_prepare), patch.object(
        app_module, "save_if_sources_unchanged", _must_not_save
    ):
        failed_batch = await app_module._extract_and_save_batch(
            session_id="mn-k-retry", limit=4, existing_contents=[], cat_names=[],
            emotion_level="normal", project_id=None, model_override=None,
            prompt_override=None,
        )
    require(failed_batch == ("extract_failed", [], 0, 0, "timeout"),
            f"failed batch was not propagated distinctly: {failed_batch!r}")
    require(not prepare_called and not save_called,
            "failed batch was incorrectly marked processed or prepared for save")
    process_source = inspect.getsource(app_module.process_memories_background)
    require('if action == "extract_failed":' in process_source
            and '_conversation_counter = max(_conversation_counter, extract_interval)' in process_source,
            "failed batch does not restore an immediate retry trigger")
    passed("T-MN-K-02 failed batches stay unsaved and restore the retry trigger")

    begin("T-MN-K-03")
    push = getattr(app_module, "_should_push_memory_event", None)
    cases = [
        ({"action": "skip", "saved": 0}, False),
        ({"action": "skip_tombstoned", "saved": 0}, False),
        ({"action": "skip_extract_disabled", "saved": 0}, False),
        ({"action": "skip_project", "saved": 0}, False),
        ({"action": "abandoned", "saved": 0}, False),
        ({"action": "extract", "saved": 0}, False),
        ({"action": "extract", "saved": 2}, True),
        ({"action": "extract_failed", "saved": 0}, True),
        ({"action": "extract_failed", "saved": 2}, True),
        ({"action": "error", "saved": 0}, True),
    ]
    require(callable(push) and all(push(event) is expected for event, expected in cases),
            "memory event push truth table drifted")
    source = inspect.getsource(app_module)
    require(source.count("_should_push_memory_event(mem_result)") == 2,
            "both streaming paths must call the shared push predicate exactly once")
    passed("T-MN-K-03 both streamers share the frozen memory push predicate")

    begin("T-MN-K-04")
    secret = "postgresql://user:pw@host/db secret-payload"

    async def _explode(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(secret)

    output = io.StringIO()
    with patch.object(app_module, "append_turn_events_atomic", _explode), redirect_stdout(output):
        result = await app_module.process_memories_background(
            "mn-k-error", "u", "a", "model", extract_enabled=False,
            reset_generation=0,
        )
    require(result == {
        "action": "error", "error_code": "exception:RuntimeError",
        "error": "exception:RuntimeError",
    }, f"unsafe error event shape: {result!r}")
    require(secret not in json.dumps(result, ensure_ascii=False) and secret not in output.getvalue(),
            "exception body leaked to the event or server log")
    passed("T-MN-K-04 error events and logs expose class codes only")


def _er_payload(content: Any, *, reasoning: str = "", reasoning_alt: str = "",
                refusal: Any = None, finish_reason: str = "stop",
                completion_tokens: int = 57, tool_calls: Any = None) -> dict[str, Any]:
    message: dict[str, Any] = {"content": content}
    if reasoning:
        message["reasoning_content"] = reasoning
    if reasoning_alt:
        message["reasoning"] = reasoning_alt
    if refusal is not None:
        message["refusal"] = refusal
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return {
        "choices": [{"message": message, "finish_reason": finish_reason}],
        "usage": {"completion_tokens": completion_tokens},
    }


async def _er_trace(payloads: list[Any]) -> tuple[Any, int, int | None]:
    responses = [
        item if isinstance(item, (_MNResponse, BaseException)) else _MNResponse(200, item)
        for item in payloads
    ]
    return await _mn_extractor_case(responses=responses, trace=True)


async def test_empty_response_resilience_contracts() -> None:
    import importlib

    adapter = importlib.import_module("anthropic_adapter")
    describe = getattr(adapter, "describe_background_response", None)
    read_extract = getattr(memory_extractor, "_read_extract_text", None)

    begin("T-ER-K-01")
    require(callable(describe) and callable(read_extract),
            "empty-response diagnostic/read helpers are missing")
    secret = "postgresql://user:pw@host/db 中文正文"
    expected = {
        "choices": 1,
        "content_present": True,
        "content_type": "str",
        "content_len": 0,
        "stripped_len": 0,
        "finish_reason": "stop",
        "reasoning_len": len(secret),
        "reasoning_alt_len": 0,
        "tool_calls": 2,
        "refusal_present": False,
        "completion_tokens": 57,
    }
    diagnostic = describe(_er_payload(
        "", reasoning=secret, tool_calls=[{"id": "a"}, {"id": "b"}],
    ))
    dump = json.dumps(diagnostic, ensure_ascii=True, sort_keys=True)
    require(diagnostic == expected and secret not in dump,
            f"diagnostic contract drifted: {diagnostic!r}")
    require(describe(_er_payload("", finish_reason="stop; DROP"))["finish_reason"] == "?",
            "unsafe finish_reason was not reduced to the sentinel")
    require(describe(_er_payload(None))["content_type"] == "NoneType",
            "None content type/count contract drifted")
    require(all(isinstance(describe(value), dict) for value in ({}, None, [], "unexpected")),
            "diagnostic helper raised or returned a non-dict for malformed top-level data")
    expected_shapes = [
        (None, (None, "missing")),
        ([], (None, "missing")),
        ("unexpected", (None, "missing")),
        ({}, (None, "missing")),
        ({"choices": []}, (None, "missing")),
        ({"choices": [{"message": None}]}, (None, "missing")),
        ({"choices": [{"message": {}}]}, (None, "missing")),
        (_er_payload(None), (None, "none")),
        (_er_payload("  \n"), ("", "empty")),
        (_er_payload("[]"), ("[]", "str")),
        (_er_payload({"a": 1}), (None, "unsupported")),
    ]
    require(all(read_extract(value) == expected_shape
                for value, expected_shape in expected_shapes),
            "safe extraction shape table drifted")
    passed("T-ER-K-01 diagnostics expose fixed metadata and all payload shapes are safe")

    begin("T-ER-K-02")
    valid = _er_payload(json.dumps([{"content": "remembered"}]))
    empty = _er_payload("")
    retry_cases = [
        [empty, valid],
        [None, valid],
        [[], valid],
        [{"choices": []}, valid],
        [{"choices": [{"message": None}]}, valid],
        [_er_payload(None), valid],
    ]
    retry_results = [await _er_trace(case) for case in retry_cases]
    twice = await _er_trace([empty, empty, valid])
    http_error = await _er_trace([empty, _MNResponse(429, {})])
    unsupported = [
        await _er_trace([_er_payload({"a": 1})]),
        await _er_trace([_er_payload(["x"])]),
    ]
    require(all(isinstance(result, list) and len(result) == 1 and calls == 2
                for result, calls, _remaining in retry_results),
            f"empty-like payloads did not recover in exactly two posts: {retry_results!r}")
    require(twice == ({"ok": False, "reason": "parse_failed"}, 2, 1),
            f"retry limit or permanent third-response fixture drifted: {twice!r}")
    require(http_error == ({"ok": False, "reason": "http_429"}, 2, 0),
            f"retry HTTP reason drifted: {http_error!r}")
    require(all(result == {"ok": False, "reason": "parse_failed"} and calls == 1
                for result, calls, _remaining in unsupported),
            f"unsupported content shape was retried: {unsupported!r}")
    passed("T-ER-K-02 empty responses retry once and leave the third fixture unused")

    begin("T-ER-K-03")
    nonjson = await _er_trace([_er_payload("not-json")])
    empty_fence = await _er_trace([_er_payload("```json\n```")])
    require(nonjson == ({"ok": False, "reason": "parse_failed"}, 1, 0)
            and empty_fence == ({"ok": False, "reason": "parse_failed"}, 1, 0),
            f"non-JSON response was retried: {nonjson!r} / {empty_fence!r}")
    passed("T-ER-K-03 non-JSON and empty fenced output never retry")

    begin("T-ER-K-04")
    diagnostic_prefix = "🩺 记忆提取响应诊断: "
    diagnostic_keys = {
        "choices", "content_present", "content_type", "content_len", "stripped_len",
        "finish_reason", "reasoning_len", "reasoning_alt_len", "tool_calls",
        "refusal_present", "completion_tokens",
    }
    diagnostic_word = re.compile(r"^[A-Za-z_?\-]+$")

    def diagnostics_are_canonical(output: str) -> bool:
        payloads = [
            line[len(diagnostic_prefix):]
            for line in output.splitlines()
            if line.startswith(diagnostic_prefix)
        ]
        if not payloads:
            return False
        for raw in payloads:
            try:
                diagnostic = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                return False
            if json.dumps(diagnostic, sort_keys=True, ensure_ascii=True) != raw:
                return False
            if not isinstance(diagnostic, dict) or set(diagnostic) != diagnostic_keys:
                return False
            if not all(
                isinstance(value, (int, bool))
                or (isinstance(value, str) and diagnostic_word.fullmatch(value))
                for value in diagnostic.values()
            ):
                return False
        return True

    dsn = "postgresql://user:pw@host/db"
    api_key = "sk-secret-should-never-log"
    chinese = "绝密中文正文"
    secret_text = f"{chinese} {dsn} {api_key}"
    empty_log = io.StringIO()
    with redirect_stdout(empty_log):
        empty_result = await _er_trace([
            _er_payload("", reasoning=secret_text, refusal=secret_text),
            _er_payload("", reasoning_alt=secret_text, refusal=secret_text),
        ])
    nonjson_log = io.StringIO()
    with redirect_stdout(nonjson_log):
        nonjson_result = await _er_trace([_er_payload(secret_text)])
    timeout_log = io.StringIO()
    with redirect_stdout(timeout_log):
        await _mn_extractor_case(error=httpx.TimeoutException(secret_text))
    combined = empty_log.getvalue() + nonjson_log.getvalue() + timeout_log.getvalue()
    require(empty_result == ({"ok": False, "reason": "parse_failed"}, 2, 0)
            and empty_log.getvalue().count("记忆提取响应诊断") == 2
            and empty_log.getvalue().count("当场重试 1 次") == 1,
            "empty response diagnostics/retry log contract drifted")
    require(nonjson_result == ({"ok": False, "reason": "parse_failed"}, 1, 0)
            and nonjson_log.getvalue().count("记忆提取响应诊断") == 1,
            "non-JSON diagnostic count drifted")
    require(diagnostics_are_canonical(empty_log.getvalue())
            and diagnostics_are_canonical(nonjson_log.getvalue()),
            "diagnostic lines are not canonical fixed-shape JSON")
    require("记忆提取响应诊断" not in timeout_log.getvalue(),
            "timeout unexpectedly emitted a response diagnostic")
    require(all(value not in combined for value in (dsn, api_key, chinese)),
            "diagnostic logs leaked a DSN, API key, or response body")
    passed("T-ER-K-04 both diagnostic arms are body-free and timeout stays separate")


async def test_sec_01a_config(client) -> None:
    """Real SQL tests for override removal and secret import/export semantics."""
    key = "KIWI_PG_SENTINEL_8vR6nB2qL4sT9xZ3"
    begin("T-SEC-01a-01")
    response = await client.put("/admin/config/search_api_key", json={"value": key})
    require(response.status_code == 200, "secret write failed")
    require(await _config_row("search_api_key") == key, "secret did not reach DB")
    for payload in ({}, {"value": ""}, {"value": "   "}):
        response = await client.put("/admin/config/search_api_key", json=payload)
        require(response.status_code == 200 and await _config_row("search_api_key") == key, "empty secret overwrote DB")
    passed("T-SEC-01a-01 secret blank updates preserve stored value")
    begin("T-SEC-01a-02")
    with patch.dict(os.environ, {"SEARCH_API_KEY": key}):
        response = await client.put("/admin/config/search_api_key", json={"clear": True})
        require(response.status_code == 200, "clear failed")
        require(await _config_row("search_api_key") is None, "clear must delete override row")
        require(await config.get_config("search_api_key") == key, "env fallback was shadowed")
        require(response.json()["config"]["source"] == "env", "wrong effective source")
    passed("T-SEC-01a-02 clear deletes row and reveals env")
    begin("T-SEC-01a-03")
    for value in (None, 12, [], {}):
        response = await client.put("/admin/config/search_api_key", json={"value": value})
        require(response.status_code == 400 and await _config_row("search_api_key") is None, "invalid secret became a DB value")
    passed("T-SEC-01a-03 invalid secret inputs create no row")

    begin("T-SEC-01a-04")
    provider_ids = []
    calls = []
    real_client = httpx.AsyncClient
    async def fixture_providers():
        return sorted((p for p in await database.get_all_providers() if p['id'] in provider_ids), key=lambda p: p['id'])
    def upstream(request):
        calls.append(request.url.host)
        if request.url.host == 'openrouter.ai':
            return httpx.Response(500, text=key)
        return httpx.Response(200, json={'hard_limit_usd': 3, 'total_usage': 1})
    try:
        for base in ('https://one.example/v1', 'https://openrouter.ai/api/v1', 'https://three.example/v1'):
            row = await database.create_provider('kiwi-sec-p-fixture', base, key)
            provider_ids.append(row['id'])
        with patch.object(app_module, 'get_all_providers', fixture_providers), patch.object(
            httpx, 'AsyncClient', lambda **kw: real_client(transport=httpx.MockTransport(upstream), **kw)
        ):
            response = await client.get('/admin/credits')
        require(response.status_code == 200, 'one provider failure aborted all credits')
        entries = response.json()['providers']
        require([e['provider_id'] for e in entries] == provider_ids, 'lost successful provider after failure')
        require(entries[1]['error_code'] == 'http_500', 'missing stable per-provider error')
        require('total_credits' in entries[0] and 'total_credits' in entries[2], 'successful balances missing')
        require(calls == ['one.example'] * 2 + ['openrouter.ai'] + ['three.example'] * 2, 'not all providers queried')
        require(key not in response.text, 'upstream credential leaked')
    finally:
        for provider_id in provider_ids:
            await database.delete_provider(provider_id)
    require(not await fixture_providers(), 'provider fixtures were not removed')
    passed('T-SEC-01a-04 real provider rows retain balances across one upstream failure')

    begin('T-SEC-01a-05')
    provider_ids.clear()
    calls.clear()
    bases = [('http://v1.example:8097/api','/api'), ('https://v10.example/openai','/openai'),
             ('https://v1-api.example/svc','/svc'), ('https://api.example/openai/v1beta','/openai/v1beta'),
             ('https://relay.example/v1',''), ('https://h.example:8443/v1/chat/completions','')]
    def capture_destination(request):
        calls.append(request)
        return httpx.Response(200, json={'hard_limit_usd': 3, 'total_usage': 1})
    try:
        for base, _ in bases:
            row = await database.create_provider('kiwi-sec-p2-fixture', base, key)
            provider_ids.append(row['id'])
        with patch.object(app_module, 'get_all_providers', fixture_providers), patch.object(
            httpx, 'AsyncClient', lambda **kw: real_client(transport=httpx.MockTransport(capture_destination), **kw)
        ):
            response = await client.get('/admin/credits')
        require(response.status_code == 200 and len(response.json()['providers']) == len(bases), 'credit rows missing')
        require(len(calls) == 2 * len(bases), 'wrong credit request count')
        for i, (base, prefix) in enumerate(bases):
            origin = httpx.URL(base)
            for request, suffix in zip(calls[i*2:i*2+2], ('subscription', 'usage')):
                require((request.url.scheme,request.url.host,request.url.port) == (origin.scheme,origin.host,origin.port), 'credit destination changed origin')
                require(request.url.path == prefix+'/v1/dashboard/billing/'+suffix, 'credit path segment changed')
                require(request.headers['authorization'] == 'Bearer '+key, 'wrong fixture credential')
    finally:
        for provider_id in provider_ids:
            await database.delete_provider(provider_id)
    require(not await fixture_providers(), 'P2 provider fixtures remain')
    passed('T-SEC-01a-05 stored provider URLs preserve origin and path segments')

    begin('T-SEC-01a-06')
    before = [p['id'] for p in await database.get_all_providers()]
    response = await client.post('/admin/providers', json={'name':'kiwi-sec-p2-invalid','api_base_url':'https://relay.example/v1','api_key':None})
    require(response.status_code == 400 and response.json()['error_code'] == 'invalid_request', 'null provider credential not rejected')
    require([p['id'] for p in await database.get_all_providers()] == before, 'invalid provider credential inserted row')
    passed('T-SEC-01a-06 null provider credential creates no row')


async def run_suite(test_dsn: str) -> None:
    global database, config, app_module, memory_extractor

    # Hard overwrite every captured-at-import boundary.  Do not use setdefault.
    os.environ["DATABASE_URL"] = test_dsn
    os.environ["MEMORY_ENABLED"] = "true"
    os.environ["API_KEY"] = ""
    os.environ["MEMORY_API_KEY"] = ""
    os.environ["API_BASE_URL"] = "http://127.0.0.1:9/mock-chat"
    os.environ["MEMORY_API_BASE_URL"] = "http://127.0.0.1:9/mock-memory"

    import importlib

    database = importlib.import_module("database")
    config = importlib.import_module("config")
    memory_extractor = importlib.import_module("memory_extractor")
    app_module = importlib.import_module("main")

    require(database.DATABASE_URL == test_dsn, "database module captured the wrong DATABASE_URL")
    require(app_module.app.title == "Kiwi-Mem", "FastAPI title is not Kiwi-Mem")

    # Dedicated DB makes the legacy information_schema migrations safe and lets
    # us prove the S6 ALTER is idempotent without touching any other database.
    await database.init_tables()
    await database.init_tables()

    transport = httpx.ASGITransport(app=app_module.app, raise_app_exceptions=True)
    async with httpx.AsyncClient(transport=transport, base_url="http://kiwi.test") as client:
        # ASGITransport does not enter app lifespan: no schedulers, MCP sessions,
        # embedding backfill, model calls or external HTTP are started.
        await test_s1(client)
        await test_s2()
        await test_s3()
        await test_s4(client)
        await test_s5(client)
        await test_s6(client)
        await test_w1_06()
        await test_w1_08()
        await test_w1_01()
        await test_w2_01(client)
        await test_w2_02(client)
        await test_w2_03_schema_and_atomic()
        await test_w2_03_scope_and_order()
        await test_w2_03_entry_and_panel(client)
        await test_w2_03_chat_paths(client)
        await test_w2_04_schema_and_conversation_delete(client)
        await test_w2_04_message_delete_and_ledger(client)
        await test_w2_04_no_resurrection(client)
        await test_w2_04_background_snapshots(client)
        await test_w2_04_privacy_and_contracts(client)
        await test_w2_04_concurrency_and_compression(client)
        await test_w2_04_consistent_reads(client)
        await test_w2_04_turn_stamps_and_late_writes(client)
        await test_w2_04_receipts_and_contracts(client)
        await test_w2_04_real_entrypoints(client)
        await test_w2_04_mixed_generation_ledger(client)
        await test_w2_04_message_identity_barrier(client)
        await test_w2_04_entry_message_identity(client)
        await test_w2_04_handoff_copies(client)
        await test_w2_04_restore_stamp_states(client)
        await test_w2_04_1_ticket_c(client)
        await test_w2_05_scope_contract(client)
        await test_w2_05_reconcile_matrix_and_happy_paths(client)
        await test_w2_05_reconcile_evidence(client)
        await test_w2_05_scale_snapshot_and_privacy()
        await test_memory_notice_contracts()
        await test_empty_response_resilience_contracts()
        await test_sec_01a_config(client)


async def test_prep_observation_schema() -> None:
    name = "T-PREP-01-PG-01"
    begin(name)
    pool = await database.get_pool()
    async with pool.acquire() as conn:
        # This suite already created and validated its own disposable database.
        require((await conn.fetchval("SELECT current_database()")).startswith(DATABASE_PREFIX),
                "PREP schema test requires the suite's disposable database")
        await conn.execute("DROP TABLE IF EXISTS mcp_access_observation")
    await database.init_tables()
    await database.init_tables()
    async with pool.acquire() as conn:
        exists = await conn.fetchval("SELECT to_regclass('public.mcp_access_observation')")
        require(exists is not None, "PREP observation table must be created on an old database")
        columns = await conn.fetch("""SELECT column_name FROM information_schema.columns
            WHERE table_schema='public' AND table_name='mcp_access_observation'""")
        require({row['column_name'] for row in columns} ==
                {'id', 'foreign_host_seen', 'last_seen_at'},
                "PREP observation table must store no address columns")
        rejected = False
        try:
            async with conn.transaction():
                await conn.execute("INSERT INTO mcp_access_observation (id) VALUES (2)")
        except asyncpg.CheckViolationError:
            rejected = True
        require(rejected, "PREP observation table must reject id=2")
        await conn.execute("INSERT INTO mcp_access_observation DEFAULT VALUES")
        row = await conn.fetchrow("SELECT * FROM mcp_access_observation")
        require(dict(row) == {'id': 1, 'foreign_host_seen': False, 'last_seen_at': None},
                "PREP observation row defaults must be false/null")
        await conn.execute("""INSERT INTO mcp_access_observation
            (id, foreign_host_seen, last_seen_at) VALUES (1, TRUE, now())
            ON CONFLICT (id) DO UPDATE SET foreign_host_seen=EXCLUDED.foreign_host_seen,
                last_seen_at=EXCLUDED.last_seen_at""")
        rows = await conn.fetch("SELECT * FROM mcp_access_observation")
        require(len(rows) == 1 and rows[0]['foreign_host_seen'] is True
                and rows[0]['last_seen_at'] is not None,
                "PREP observation upsert must keep exactly one timestamped row")
        await conn.execute("DELETE FROM mcp_access_observation")
    passed(name)


# W2-05b: new fixtures only. The inherited guards/fixtures above stay unchanged.
_W5B_TOOLS = ("search_memory", "save_memory", "get_recent", "lock_memory", "unlock_memory")
_W5B_RESULTS: list[dict[str, Any]] = []


def _w5b_scope(mode: str = "global", pid: str | None = None):
    return _w205_scope(known=mode != "quarantined_project", mode=mode,
                       ledger_project_id=pid, context_project_id=pid)


async def _w5b_seed():
    # Every arm owns fresh rows in the already validated disposable database.
    require((await _pool_fetchval("SELECT current_database()")).startswith(DATABASE_PREFIX),
            "W2-05b refuses non-disposable database")
    await _truncate("memories", "chat_projects", "gateway_config")
    await _upsert_config("memory_enabled", "true")
    await _upsert_config("lock_retire_enabled", "true")
    await _upsert_config("lock_retire_days", "90")
    for pid in ("w5b-a", "w5b-b"):
        await _pool_execute("INSERT INTO chat_projects (id,name) VALUES ($1,$2)", pid, pid)
    ids = {}
    for label, pid, source in (
        ("G1", None, None), ("G2", None, None), ("G3", None, "user"),
        ("G4", None, "auto"), ("A1", "w5b-a", None),
        ("A2", "w5b-a", "user"), ("B1", "w5b-b", None),
    ):
        # Independent resets must preserve ordering even on coarse Windows clocks.
        # Keep the original output-equality assertion; give fixture rows distinct times.
        created_at = StdDateTime(2026, 1, 1, 0, 0, len(ids), tzinfo=database.TZ_CST)
        ids[label] = await _seed_memory("W5BPROBE marker_" + label,
            title=label, project_id=pid, locked=source is not None, created_at=created_at)
        await _pool_execute("UPDATE memories SET lock_source=$1, "
            "last_accessed=NOW()-INTERVAL '200 days' WHERE id=$2", source, ids[label])
    # Invisible lifecycle rows exercise the same WHERE for lists and counts.
    for label, kind in (("DIGESTED", "digested"), ("DELETED", "dream_deleted")):
        await _seed_memory("W5BPROBE marker_" + label, memory_type=kind)
    await _seed_memory("W5BPROBE marker_EXPIRED",
        valid_until=StdDateTime.now(database.TZ_CST) - timedelta(days=1))
    return ids


def _w5b_seam(module: Any, name: str, keyword: str | None = None):
    fn = getattr(module, name, None)
    require(callable(fn), f"missing seam {name}; later assertions not reached")
    if keyword:
        require(keyword in inspect.signature(fn).parameters,
                f"missing seam {name}.{keyword}; later assertions not reached")
    return fn


async def _w5b_drawer(name: str, args: dict, scope: Any, *, private: bool = False):
    import tool_drawer as drawer
    if private:
        _w5b_seam(drawer, "_execute_scoped_memory_tool")
    result, extra = await drawer.execute_drawer_tool(name, args, scope=scope)
    require(isinstance(result, str) and isinstance(extra, dict), "drawer result shape drifted")
    return result


def _w5b_members(result: str, present: tuple, absent: tuple):
    for label in present:
        require("marker_" + label in result, f"missing visible sentinel {label}")
    for label in absent + ("DIGESTED", "DELETED", "EXPIRED"):
        require("marker_" + label not in result, f"leaked invisible sentinel {label}")


def _w5b_total(result: str, expected: int):
    match = re.search(r"(?:共\s*|记忆总数:\s*)(\d+)", result)
    require(match is not None and int(match[1]) == expected,
            f"visible total must be {expected}, got {match[1] if match else 'missing'}")


async def _w5b_read(tool: str, mode: str, *, total_only: bool = False):
    args = {"limit": 1 if total_only else 50}
    if tool == "search_memory":
        args["query"] = "W5BPROBE"
    scope = _w5b_scope(mode, "w5b-a" if mode == "live_project" else None)
    # Global search already filtered NULL before this ticket. Its *new* seam is red.
    result = await _w5b_drawer(tool, args, scope,
        private=tool == "search_memory" and mode == "global" and not total_only)
    if not total_only:
        _w5b_members(result, ("G1", "G2", "G3", "G4") +
            (("A1", "A2") if mode == "live_project" else ()),
            ("B1",) if mode == "live_project" else ("A1", "A2", "B1"))
    _w5b_total(result, 6 if mode == "live_project" else 4)


async def _w5b_save(mode: str, *, continuation: bool = False):
    args = {"content": "  W5B_SAVED  ", "title": "  SAVED_TITLE  ", "importance": 5}
    result = await _w5b_drawer("save_memory", args,
        _w5b_scope(mode, "w5b-a" if mode == "live_project" else None))
    row = await _pool_fetchrow("SELECT * FROM memories WHERE content='W5B_SAVED'")
    require(row is not None, "save did not persist stripped content")
    require(row["project_id"] == ("w5b-a" if mode == "live_project" else None),
            "save persisted in the wrong layer")
    require(row["title"] == "SAVED_TITLE" and row["source"] == "user_explicit"
            and row["source_session"] == "manual", "manual save fields drifted")
    if continuation:
        return
    _w5b_total(result, 7 if mode == "live_project" else 5)
    if mode == "live_project":
        recent = await _w5b_drawer("get_recent", {}, _w5b_scope())
        require("W5B_SAVED" not in recent, "global recent revealed project save")


async def _w5b_lock(case: str, ids: dict):
    import daily_digest
    if case.startswith("denied/"):
        _, label, tool = case.split("/")
        scope = _w5b_scope("live_project", "w5b-b") if label == "A2" else _w5b_scope()
        target = ids[label] if label != "missing" else 999999999
        before = await _pool_fetchrow("SELECT is_permanent,lock_source FROM memories WHERE id=$1", target)
        result = await _w5b_drawer(tool, {"memory_id": target}, scope)
        after = await _pool_fetchrow("SELECT is_permanent,lock_source FROM memories WHERE id=$1", target)
        # Check both facts before raising so a wrong reply does not hide a real write.
        row_unchanged = before == after
        reply_ok = result == f"记忆 #{target} 不在当前范围内"
        require(reply_ok and row_unchanged,
                f"invisible-ID contract: fixed_reply={reply_ok}, row_unchanged={row_unchanged}")
        return
    import tool_drawer as drawer
    _w5b_seam(drawer, "_execute_scoped_memory_tool")
    if case == "own":
        for permanent, tool in ((True, "lock_memory"), (False, "unlock_memory")):
            result = await _w5b_drawer(tool, {"memory_id": ids["B1"]},
                                     _w5b_scope("live_project", "w5b-b"))
            require(("已锁定" if permanent else "已解锁") in result, "own update not successful")
            row = await _pool_fetchrow("SELECT is_permanent,lock_source FROM memories WHERE id=$1", ids["B1"])
            require(row["is_permanent"] is permanent and row["lock_source"] ==
                    ("user" if permanent else None), "own lock source drifted")
    elif case == "global":
        for scope in (_w5b_scope("live_project", "w5b-b"), _w5b_scope()):
            await _pool_execute("UPDATE memories SET is_permanent=TRUE,lock_source='user' WHERE id=$1", ids["G3"])
            result = await _w5b_drawer("unlock_memory", {"memory_id": ids["G3"]}, scope)
            row = await _pool_fetchrow("SELECT is_permanent,lock_source FROM memories WHERE id=$1", ids["G3"])
            require("已解锁" in result and row["is_permanent"] is False and row["lock_source"] is None,
                    "global layer must be unlockable by global and live B")
    elif case == "retire":
        await _w5b_drawer("lock_memory", {"memory_id": ids["G4"]}, _w5b_scope())
        require(await _pool_fetchval("SELECT lock_source FROM memories WHERE id=$1", ids["G4"]) == "user",
                "explicit lock did not replace auto lock_source")
        outcome = await daily_digest.retire_stale_locks()
        require(outcome.get("status") == "success", "retirement did not actually execute")
        require(await _pool_fetchval("SELECT is_permanent FROM memories WHERE id=$1", ids["G4"]) is True,
                "retirement removed explicit user lock")
    elif case == "invalid":
        before = [dict(r) for r in await _pool_fetch("SELECT id,is_permanent,lock_source FROM memories ORDER BY id")]
        for value in (True, False, str(ids["G1"])):
            for tool in ("lock_memory", "unlock_memory"):
                result = await _w5b_drawer(tool, {"memory_id": value}, _w5b_scope())
                require(result == f"记忆 #{value} 不在当前范围内", "invalid ID did not use fixed reply")
        require(before == [dict(r) for r in await _pool_fetch(
            "SELECT id,is_permanent,lock_source FROM memories ORDER BY id")], "invalid IDs wrote rows")


async def _w5b_public(client: httpx.AsyncClient, ids: dict):
    fixture = json.loads((ROOT / "scripts/fixtures/kiwi_w2_05b_baseline.json").read_text(encoding="utf-8"))
    source_bytes = (ROOT / "mcp_server.py").read_bytes().replace(b"\r\n", b"\n")
    blob = hashlib.sha1(f"blob {len(source_bytes)}\0".encode() + source_bytes).hexdigest()
    require(blob == fixture["mcp_blob"], "public MCP blob changed")
    import tool_drawer as drawer
    drawer._auto_discover_mcp_tools()
    require([drawer.TOOL_SCHEMAS[n] for n in _W5B_TOOLS] == fixture["schemas"], "drawer schema differs from frozen baseline")
    tree = ast.parse(source_bytes)
    public_names = [n.name for n in tree.body if isinstance(n, ast.AsyncFunctionDef)
        and any(isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute)
                and isinstance(d.func.value, ast.Name) and d.func.value.id == "mcp_memory"
                and d.func.attr == "tool" for d in n.decorator_list)]
    require(set(public_names) == set(_W5B_TOOLS) | {"trigger_digest"} and len(public_names) == 6,
            "public MCP six-tool contract changed")
    for name, expected in fixture["handler_sha256"].items():
        source = inspect.getsource(getattr(app_module, name)).replace("\r\n", "\n")
        require(hashlib.sha256(source.encode()).hexdigest() == expected, f"handler hash changed: {name}")
    for query, expected in (({}, set(ids.values())), ({"q": "W5BPROBE"}, {ids[k] for k in ("G1","G2","G3","G4")})):
        response = await client.get("/debug/memories", params={"limit":50, **query})
        require(response.status_code == 200, "public GET failed")
        body = response.json()
        require({m["id"] for m in body["memories"]} == expected and body["total_memories"] == 7,
                "public GET baseline result/count drifted")
    for pid, expected in ((None, set(ids.values())), ("w5b-a", {ids["A1"],ids["A2"]})):
        rows = await database.get_recent_memories(limit=50, project_id=pid)
        require({r["id"] for r in rows} == expected, "legacy recent semantics changed")
        require(await database.get_memories_count(project_id=pid) == len(expected), "legacy count semantics changed")
    response = await client.post("/debug/memories", json={"content":"PUBLIC_SAVE","title":"public","importance":7})
    body = response.json()
    require(response.status_code == 200 and body["status"] == "added" and body["total"] == 11,
            "public POST baseline response drifted")
    row = await _pool_fetchrow("SELECT project_id,source,source_session,content,importance FROM memories WHERE id=$1",body["id"])
    require(dict(row) == {"project_id":None,"source":"user_explicit","source_session":"manual","content":"PUBLIC_SAVE","importance":7},
            "public POST database fields drifted")
    for value in (True, False):
        response = await client.post("/debug/memories/batch-update",json={"ids":[ids["B1"]],"is_permanent":value})
        require(response.status_code == 200 and response.json() == {"status":"updated","count":1},
                "public batch response drifted")
        row = await _pool_fetchrow("SELECT is_permanent,lock_source FROM memories WHERE id=$1",ids["B1"])
        require(dict(row) == {"is_permanent":value,"lock_source":"user" if value else None}, "public batch row drifted")


async def _w5b_parameter(kind: str, value: Any):
    import tool_drawer as drawer
    if kind in ("recent_scope", "count_scope"):
        fn = _w5b_seam(database, "get_recent_memories" if kind == "recent_scope" else "get_memories_count", "visible_scope")
        kwargs = {"visible_scope":value}
        if value == ("global", None):
            kwargs["project_id"] = "w5b-a"
        try:
            await fn(**kwargs)
        except ValueError:
            return
        require(False, "invalid/conflicting visible_scope did not raise ValueError")
    elif kind == "setter":
        fn = _w5b_seam(database, "set_memory_permanent_scoped")
        try:
            await fn([True] if value == "bool" else [1], True,
                     "global" if value == "bool" else "quarantined_project", None)
        except ValueError:
            return
        require(False, "invalid setter argument did not raise ValueError")
    elif kind == "importance":
        await _w5b_drawer("save_memory", {"content":"W5B_CLAMP", "importance":value}, _w5b_scope())
        require(await _pool_fetchval("SELECT importance FROM memories WHERE content='W5B_CLAMP'") == (1 if value == 0 else 10),
                "importance clamp drifted")
    elif kind == "blank":
        before = await _pool_fetchval("SELECT count(*) FROM memories")
        result = await _w5b_drawer("save_memory", {"content":" \t "}, _w5b_scope())
        require(result == "内容不能为空。" and await _pool_fetchval("SELECT count(*) FROM memories") == before,
                "blank save wrote a row or reply drifted")
    elif kind == "limit":
        _w5b_seam(drawer, "_execute_scoped_memory_tool")
        # Real SQL sees >50 eligible rows; assertions distinguish clamp from a small fixture.
        for i in range(55):
            await _seed_memory(f"W5BPROBE marker_EXTRA_{i}")
        for tool in ("search_memory", "get_recent"):
            args = {"limit":value, **({"query":"W5BPROBE"} if tool == "search_memory" else {})}
            result = await _w5b_drawer(tool,args,_w5b_scope())
            require(len(re.findall(r"^\d+\. ",result,re.M)) == (50 if value == 200 else 1),
                    f"{tool} did not clamp limit {value}")
    elif kind == "error":
        import logging
        from contextlib import ExitStack
        _w5b_seam(drawer, "_execute_scoped_memory_tool")
        sentinel = "W5B_EXCEPTION_PRIVATE_SENTINEL"
        async def explode(*args, **kwargs):
            raise RuntimeError(sentinel)
        target = {"search_memory":"search_memories", "save_memory":"save_memory",
                  "get_recent":"get_recent_memories", "lock_memory":"set_memory_permanent_scoped",
                  "unlock_memory":"set_memory_permanent_scoped"}[value]
        _w5b_seam(database, target)
        old = getattr(database, target)
        output, errors, log = io.StringIO(), io.StringIO(), io.StringIO()
        handler = logging.StreamHandler(log)
        logger = logging.getLogger()
        logger.addHandler(handler)
        try:
            with ExitStack() as stack:
                stack.enter_context(patch.object(database,target,explode))
                # Support either local imports or a module-level import of the same DB function.
                if getattr(drawer,target,None) is old:
                    stack.enter_context(patch.object(drawer,target,explode))
                stack.enter_context(redirect_stdout(output))
                stack.enter_context(redirect_stderr(errors))
                result = await _w5b_drawer(value,_w5b_args(value),_w5b_scope())
            require(result == f"[tool_error] {value}: execution failed", "unsafe exception result")
            captured = output.getvalue()+errors.getvalue()+log.getvalue()
            require(sentinel not in captured and sentinel not in result, "raw exception sentinel leaked")
            events = [json.loads(line) for line in output.getvalue().splitlines() if line.startswith('{')]
            require(sum(e.get("event") == "drawer_memory_tool_failed" for e in events) == 1,
                    "expected exactly one safe_log event")
        finally:
            logger.removeHandler(handler)


def _w5b_args(tool: str):
    return {"search_memory":{"query":"W5BPROBE","limit":50},
            "save_memory":{"content":"W5B_HTTP_SAVED"},"get_recent":{"limit":50},
            "lock_memory":{"memory_id":1},"unlock_memory":{"memory_id":3}}[tool]


async def test_w2_05b() -> bool:
    """Run every arm, recording first failure and unreached assertions separately.

    The report is evidence, never an expected-failure/xfail exemption. Any FAIL or
    ERROR makes the normal CI command exit 1. No production lifespan is started.
    """
    import tool_drawer as drawer
    # Build the real in-process ASGI client before counting HTTP constructions.
    real_client = httpx.AsyncClient
    transport = httpx.ASGITransport(app=app_module.app, raise_app_exceptions=True)
    async with real_client(transport=transport,base_url="http://kiwi.test") as client:
        calls: list[str] = []
        class LoopbackClient:
            def __init__(self,*args,**kwargs):
                calls.append("constructed")
            async def __aenter__(self):
                return self
            async def __aexit__(self,*args):
                return False
            async def get(self,url,**kwargs):
                from urllib.parse import urlsplit
                path = urlsplit(url).path
                require(path == "/debug/memories", "unexpected outbound GET in W2-05b")
                return await client.get(path,**kwargs)
            async def post(self,url,**kwargs):
                from urllib.parse import urlsplit
                path = urlsplit(url).path
                require(path in ("/debug/memories","/debug/memories/batch-update"),
                        "unexpected outbound POST in W2-05b")
                return await client.post(path,**kwargs)

        async def arm(group, label, category, fn):
            row = {"guard":group,"arm":label,"category":category}
            try:
                ids = await _w5b_seed()
                calls.clear()
                await fn(ids)
            except AssertionError as exc:
                reason = str(exc)
                row.update(status="FAIL",reason=reason,
                    failure_kind="missing_seam" if reason.startswith("missing seam") else "behavior",
                    remaining_assertions="not reached after first failed assertion")
            except Exception as exc:
                row.update(status="ERROR",reason=type(exc).__name__,
                           remaining_assertions="not reached after unexpected exception")
            else:
                row.update(status="PASS",reason="all arm assertions reached",remaining_assertions="none")
            _W5B_RESULTS.append(row)
            print("W2-05b ARM " + json.dumps(row,ensure_ascii=True,sort_keys=True))

        async def no_loop(ids, tool, scope):
            await _w5b_drawer(tool,_w5b_args(tool),scope)
            require(not calls,f"HTTP loopback constructed for {tool}")

        async def quarantine(ids, tool):
            result = await _w5b_drawer(tool,_w5b_args(tool),_w5b_scope("quarantined_project"))
            require("scope_quarantined" in result and not calls,"quarantine reached memory execution")

        async def none_scope(ids, tool):
            _w5b_seam(drawer,"_execute_scoped_memory_tool")
            first = await _w5b_drawer(tool,_w5b_args(tool),None)
            rows_first = [dict(r) for r in await _pool_fetch("SELECT id,content,project_id,is_permanent,lock_source FROM memories ORDER BY id")]
            await _w5b_seed()
            second = await _w5b_drawer(tool,_w5b_args(tool),_w5b_scope())
            rows_second = [dict(r) for r in await _pool_fetch("SELECT id,content,project_id,is_permanent,lock_source FROM memories ORDER BY id")]
            require(first == second and rows_first == rows_second and not calls,"None differs from global/private execution")

        with patch.object(database,"get_embedding",_none_embedding), patch.object(httpx,"AsyncClient",LoopbackClient):
            for number in range(1,8):
                group = f"T-W2-05b-{number:02d}"
                begin(group)
                start = len(_W5B_RESULTS)
                if number in (1,2):
                    mode = "global" if number == 1 else "live_project"
                    for tool in ("search_memory","get_recent"):
                        for total_only in (False,True):
                            await arm(group,f"{tool}/{'total' if total_only else 'members'}","new_contract",
                                lambda ids,t=tool,m=mode,c=total_only:_w5b_read(t,m,total_only=c))
                elif number == 3:
                    await arm(group,"global/legacy-fields","continuation",lambda ids:_w5b_save("global",continuation=True))
                    for mode in ("global","live_project"):
                        await arm(group,mode+"/save-and-total","new_contract",lambda ids,m=mode:_w5b_save(m))
                elif number == 4:
                    cases = ["own", "global", "retire", "invalid"] + [
                        f"denied/{label}/{tool}" for label in ("A2", "A1", "missing")
                        for tool in ("lock_memory", "unlock_memory")]
                    for case in cases:
                        await arm(group,case,"new_contract",lambda ids,c=case:_w5b_lock(c,ids))
                elif number == 5:
                    for tool in _W5B_TOOLS:
                        for mode in ("global","live_project"):
                            scope = _w5b_scope(mode,"w5b-a" if mode == "live_project" else None)
                            await arm(group,f"{tool}/{mode}/no-loop","new_contract",lambda ids,t=tool,s=scope:no_loop(ids,t,s))
                        await arm(group,tool+"/quarantine","continuation",lambda ids,t=tool:quarantine(ids,t))
                        await arm(group,tool+"/None","new_contract",lambda ids,t=tool:none_scope(ids,t))
                elif number == 6:
                    await arm(group,"public-and-legacy-contracts","continuation",lambda ids:_w5b_public(client,ids))
                else:
                    for kind in ("recent_scope","count_scope"):
                        for value in (("invalid",None),("quarantined_project",None),("global",None)):
                            await arm(group,f"{kind}/{value}","new_contract",lambda ids,k=kind,v=value:_w5b_parameter(k,v))
                    for value in ("bool","quarantine"):
                        await arm(group,"setter/"+value,"new_contract",lambda ids,v=value:_w5b_parameter("setter",v))
                    for value in (0,11):
                        await arm(group,f"importance/{value}","continuation",lambda ids,v=value:_w5b_parameter("importance",v))
                    await arm(group,"blank","continuation",lambda ids:_w5b_parameter("blank",None))
                    for value in (0,-1,200):
                        await arm(group,f"limit/{value}","new_contract",lambda ids,v=value:_w5b_parameter("limit",v))
                    for tool in _W5B_TOOLS:
                        await arm(group,"error/"+tool,"new_contract",lambda ids,t=tool:_w5b_parameter("error",t))
                if all(r["status"] == "PASS" for r in _W5B_RESULTS[start:]):
                    passed(group)
    counts = {s:sum(r["status"] == s for r in _W5B_RESULTS) for s in ("PASS","FAIL","ERROR")}
    print("W2-05b SUMMARY " + json.dumps(counts,sort_keys=True))
    report_path = os.environ.get("KIWI_W2_05B_REPORT")
    if report_path:
        Path(report_path).write_text(json.dumps({"counts":counts,"arms":_W5B_RESULTS},
            ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    return not counts["FAIL"] and not counts["ERROR"]


_L01_RESULTS: list[dict] = []


async def _l01_seed(source=None, *, project=False, title="acceptance-lock-01-X"):
    if project:
        await _pool_execute("INSERT INTO chat_projects (id,name) VALUES ('proj-A','acceptance-lock-01') "
                            "ON CONFLICT (id) DO NOTHING")
    mid = await _seed_memory("LOCK01-BODY-SENTINEL", locked=source is not None,
                             project_id="proj-A" if project else None, title=title)
    await _pool_execute("UPDATE memories SET lock_source=$1, "
                        "last_accessed=NOW()-INTERVAL '400 days' WHERE id=$2", source, mid)
    return mid


async def _l01_state(mid):
    return dict(await _pool_fetchrow(
        "SELECT is_permanent,lock_source,importance FROM memories WHERE id=$1", mid))


async def _l01_window(retire, x, y):
    """Only the retirement SELECT is simulated; all writes/RETURNING use PG."""
    real_pool = await database.get_pool()
    stale = await _pool_fetch("SELECT id,title FROM memories WHERE id=ANY($1::int[]) ORDER BY id", [x, y])
    calls = {"select": 0, "update": 0}

    class Connection:
        def __init__(self, conn):
            self.conn = conn

        def __getattr__(self, name):
            return getattr(self.conn, name)

        async def fetch(self, sql, *args):
            normalized = " ".join(sql.split()).lower()
            if normalized.startswith("select id, coalesce(title,") and "from memories" in normalized:
                calls["select"] += 1
                return stale
            if normalized.startswith("update memories"):
                calls["update"] += 1
            return await self.conn.fetch(sql, *args)

        async def execute(self, sql, *args):
            if " ".join(sql.split()).lower().startswith("update memories"):
                calls["update"] += 1
            return await self.conn.execute(sql, *args)

    class Acquire:
        async def __aenter__(self):
            self.context = real_pool.acquire()
            return Connection(await self.context.__aenter__())

        async def __aexit__(self, *args):
            return await self.context.__aexit__(*args)

    class Pool:
        def acquire(self):
            return Acquire()

    async def wrapped_pool():
        return Pool()

    with patch.object(database, "get_pool", wrapped_pool):
        result = await retire()
    require(calls == {"select": 1, "update": 1}, "T-LOCK-01-07 must reach one SELECT seam and one real UPDATE")
    return result


async def test_lock_01() -> bool:
    """Seven groups; every sub-arm reports assertion FAIL separately from ERROR.

    01..06 use PostgreSQL without replacing database operations. 07 simulates
    SELECT's stale result only. No expected-failure exemption or implementation.
    """
    import daily_digest
    import dream
    require((await _pool_fetchval("SELECT current_database()")).startswith(DATABASE_PREFIX),
            "LOCK-01 refuses non-disposable database")
    _L01_RESULTS.clear()
    for number in range(1, 8):
        guard = f"T-LOCK-01-{number:02d}"
        begin(guard)
        start = len(_L01_RESULTS)

        def check(label, condition, message, category="new_contract"):
            try:
                require(condition, message)
            except AssertionError as exc:
                row = dict(guard=guard, arm=label, category=category,
                           status="FAIL", reason=str(exc), failure_kind="assertion")
            else:
                row = dict(guard=guard, arm=label, category=category,
                           status="PASS", reason="assertion reached")
            _L01_RESULTS.append(row)

        try:
            await _truncate("memories", "chat_projects", "gateway_config")
            await _upsert_config("lock_retire_enabled", "true")
            await _upsert_config("lock_retire_days", "90")
            if number in (1, 2, 3, 4):
                source = {1: "user", 2: "auto", 3: None, 4: None}[number]
                mid = await _l01_seed(source, project=number == 4)
                before = await _l01_state(mid)
                result = await database.promote_memory(mid)
                expected = number in (2, 3)
                check("return", result is expected, f"promote must return {expected}; got {result!r}")
                after = await _l01_state(mid)
                if number in (1, 4):
                    check("row-unchanged", after == before, "promote changed a protected row")
                else:
                    check("promote-side-effect", after["is_permanent"] is True and after["lock_source"] == "dream",
                          "allowed global row was not promoted", "continuation")
                if number in (1, 2):
                    retired = await daily_digest.retire_stale_locks()
                    require(retired["status"] == "success", "retirement did not complete")
                    check("retire-count", retired["retired"] == (0 if number == 1 else 1),
                          "retirement count differs", "new_contract" if number == 1 else "continuation")
                    final = await _l01_state(mid)
                    check("retire-state", final == before if number == 1 else
                          final == dict(is_permanent=False, lock_source=None, importance=8),
                          "retirement state differs", "new_contract" if number == 1 else "continuation")
            elif number == 5:
                for source in ("user", "auto"):
                    mid = await _l01_seed(source)
                    stats = {"created": 0, "merged": 0, "deleted": 0}
                    before_stats = dict(stats)
                    console = io.StringIO()
                    with redirect_stdout(console):
                        result = await dream._execute_dream_action(
                            {"type": "promote", "memory_id": mid, "reason": "LOCK01-REASON-SENTINEL"}, 0, stats)
                    log = console.getvalue()
                    rejected = source == "user"
                    check(source + "/success", result.get("success") is (not rejected), "wrong Dream success")
                    check(source + "/reason", result.get("reason") == "user_locked_or_out_of_scope" if rejected
                          else "reason" not in result, "wrong Dream rejection reason")
                    check(source + "/memory-id", result.get("memory_id") == mid, "Dream lost memory_id", "continuation")
                    event = f"event=dream_promote_skipped memory_id={mid} reason=user_locked_or_out_of_scope"
                    check(source + "/log", event in log.splitlines() if rejected else
                          "event=dream_promote_skipped" not in log, "wrong Dream skip event")
                    check(source + "/privacy", "LOCK01-BODY-SENTINEL" not in log and
                          (not rejected or "LOCK01-REASON-SENTINEL" not in log), "Dream log disclosed sentinel")
                    check(source + "/stats", stats == before_stats, "promote changed Dream stats", "continuation")
            elif number == 6:
                result = await database.promote_memory(2147483647)
                check("return", result is False, f"missing ID must return False; got {result!r}")
                check("no-business-exception", True, "missing ID raised", "continuation")
            else:
                x = await _l01_seed("auto", title="acceptance-lock-01-X")
                y = await _l01_seed("user", title="acceptance-lock-01-Y")
                before = await _l01_state(y)
                console = io.StringIO()
                with redirect_stdout(console):
                    result = await _l01_window(daily_digest.retire_stale_locks, x, y)
                require(result["status"] == "success", "retirement did not complete")
                check("user-lock", await _l01_state(y) == before, "stale SELECT allowed UPDATE to clear user lock")
                check("auto-retired", await _l01_state(x) == dict(is_permanent=False, lock_source=None, importance=8),
                      "eligible auto row did not retire", "continuation")
                check("actual-count", result["retired"] == 1, "retired must count actual updated rows")
                check("actual-titles", result["titles"] == ["acceptance-lock-01-X"], "titles must contain only updated rows")
                check("actual-log", "auto lock retired 1 memories: acceptance-lock-01-X" in console.getvalue()
                      and "acceptance-lock-01-Y" not in console.getvalue(), "retirement log used stale SELECT rows")
        except AssertionError as exc:
            _L01_RESULTS.append(dict(guard=guard, arm="reached-boundary", status="FAIL",
                                    failure_kind="assertion", reason=str(exc)))
        except Exception as exc:
            _L01_RESULTS.append(dict(guard=guard, arm="execution", status="ERROR", reason=type(exc).__name__))
        finally:
            await _truncate("memories", "chat_projects", "gateway_config")
        rows = _L01_RESULTS[start:]
        for row in rows:
            print("LOCK-01 ARM " + json.dumps(row, sort_keys=True))
        if rows and all(row["status"] == "PASS" for row in rows):
            passed(guard)
    counts = {s: sum(row["status"] == s for row in _L01_RESULTS) for s in ("PASS", "FAIL", "ERROR")}
    print("LOCK-01 SUMMARY " + json.dumps(counts, sort_keys=True))
    report_path = os.environ.get("KIWI_LOCK_01_REPORT")
    if report_path:
        Path(report_path).write_text(json.dumps({"counts": counts, "arms": _L01_RESULTS},
                                    indent=2) + "\n", encoding="utf-8")
    return not counts["FAIL"] and not counts["ERROR"]


async def async_main() -> int:
    admin_dsn = _validated_admin_dsn()
    database_name = ""
    try:
        database_name, test_dsn = await _create_disposable_database(admin_dsn)
        print(f"Created disposable PostgreSQL database: {database_name}")
        await run_suite(test_dsn)
        print(f"PREP baseline complete: {len(PASSED)} existing guards passed")
        await test_prep_observation_schema()
        print(f"W2-05b inherited baseline: {len(PASSED)} existing guards passed")
        w5b_ok = await test_w2_05b()
        lock_ok = await test_lock_01()
        legacy_passed = [name for name in PASSED if name.startswith("T-S")]
        w1_01_passed = [name for name in PASSED if name.startswith("T-W1-01-")]
        w1_06_passed = [name for name in PASSED if name.startswith("T-W1-06-")]
        w1_08_passed = [name for name in PASSED if name.startswith("T-W1-08-")]
        w2_01_passed = [name for name in PASSED if name.startswith("T-W2-01-")]
        w2_02_passed = [name for name in PASSED if name.startswith("T-W2-02-")]
        w2_03_passed = [name for name in PASSED if name.startswith("T-W2-03-")]
        w2_04_passed = [name for name in PASSED if name.startswith("T-W2-04-")]
        ticket_c_passed = [name for name in PASSED if name.startswith("T-C-")]
        w2_05_passed = [name for name in PASSED if name.startswith("T-W2-05-")]
        memory_notice_passed = [name for name in PASSED if name.startswith("T-MN-K-")]
        empty_response_passed = [name for name in PASSED if name.startswith("T-ER-K-")]
        print(f"\nPASS: {len(legacy_passed)} permanent S1-S6 behavior guards")
        print(f"PASS: {len(w1_01_passed)} W1-01 isolation/permanent guards")
        print(f"PASS: {len(w1_06_passed)} W1-06 calendar-delete atomicity guards")
        print(f"PASS: {len(w1_08_passed)} W1-08 calendar-period guards")
        print(f"PASS: {len(w2_01_passed)} W2-01 granular-sync guards")
        print(f"PASS: {len(w2_02_passed)} W2-02 message-identity/atomic-import guards")
        print(f"PASS: {len(w2_03_passed)} W2-03 ledger-schema/scope/dark-write guards")
        print(f"PASS: {len(w2_04_passed)} W2-04 session-delete/privacy guards")
        print(f"PASS: {len(ticket_c_passed)} W2-04.1 ticket-C guards")
        print(f"PASS: {len(w2_05_passed)} W2-05 scope/reconciliation guards")
        print(f"PASS: {len(memory_notice_passed)} memory-notice/failure-propagation guards")
        print(f"PASS: {len(empty_response_passed)} empty-response diagnostic/resilience guards")
        if _MUTES_USED:
            print(f"MUTED: {len(_MUTES_USED)} assertion(s) let through via KIWI_KNIFE_MUTE: "
                  f"{sorted(set(_MUTES_USED))}")
            print("NOT A CLEAN RUN — mutes are for mutation-knife evidence only")
        elif w5b_ok and lock_ok:
            print(f"PASS: {len(PASSED)} total permanent behavior guards")
        else:
            print(f"FAIL: {len(PASSED)} passed permanent behavior guards; W2-05b / LOCK-01 arms reported separately")
        print("Real database path: disposable PostgreSQL verified")
        print("Real model/API path: not called; embedding/model/HTTP boundaries were mocked")
        return 0 if w5b_ok and lock_ok else 1
    finally:
        if database is not None:
            await database.close_pool()
        if database_name:
            await _drop_disposable_database(admin_dsn, database_name)
            print(f"Removed disposable PostgreSQL database: {database_name}")


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(async_main()))
    except KeyboardInterrupt:
        raise SystemExit(130)
