#!/usr/bin/env python3
"""KIWI-PROJ-02: project memory stays in its project.

Disposable PostgreSQL, real scope resolution and real event ledger; the
extraction model, the embedding endpoint and upstream providers are fakes.
Never uses the ambient DATABASE_URL. No lifespan, no external network.

Every assertion has a stable ID, a baseline expectation (``expected_stage_a``:
what the assertion does on the code before this ticket) and tags that name the
production behaviour it observes. A failing assertion does not stop later ones.
The knife book (kiwi_proj_02_knives.py) reads the JSON report written to
``KIWI_PJ2_REPORT``.

Contract under test:

* Extraction material follows the scope a ledger row was written with. Global
  extraction reads known-global rows only; a project reads its own rows only.
  Rows of unknown scope feed nothing while the ledger gate is on.
* A live project extracts on its own cadence into its own shelf.
* No switch turns the material filter off: neither the rollback switch for
  project extraction nor the ledger gate lets a known project row reach the
  global pool.
* The same holds for every other path that could carry a project fragment into
  the global pool: the manual digest, the calendar day page, backup restore,
  the public recent-memory listing and the comparison pool of global extraction.
* Search keeps the same scopes with and without vectors: the public search tool
  is global, a project search is that project's, and scope, category and minimum
  importance all narrow the query itself, never a page that was already cut.
* A regenerated turn is written where the conversation is now when that is a
  project, question and answer together; a turn never goes back to global.
"""
import argparse
import ast
import asyncio
import contextlib
import importlib
import io
import json
import logging
import os
from pathlib import Path
import re
import sys
import uuid
import zipfile
from contextlib import ExitStack, redirect_stdout, redirect_stderr
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'scripts'))
import httpx
import test_kiwi_safety_sync as dbtest

BASE = 'd7ba11e'
MODEL = 'pj2-model'
SCOPE_KEYS = ('scope_known', 'ledger_project_id', 'context_mode', 'context_project_id', 'event_code')
TRIGGER = '记住'
MISSING = object()
FAILURE = object()
PRODUCTION_FILES = ('main.py', 'database.py', 'daily_digest.py', 'dream.py', 'tool_drawer.py',
                    'mcp_server.py', 'memory_extractor.py', 'embedding_jobs.py', 'config.py')
# What an assertion observes. The knife book builds its allowed sets from these.
TAG_DICTIONARY = (
    'global-material',   # what global extraction hands to the extraction model
    'project-extract',   # a live project turn reaches extraction at all
    'project-material',  # what project extraction hands to the extraction model
    'project-save',      # where a project extraction stores its result
    'cadence',           # per-scope counters and trigger words
    'manual',            # POST /admin/extract-now
    'gate-off',          # memory_event_ledger_write_enabled = false
    'rollback',          # project_memory_extract_enabled
    'listing',           # GET /debug/memories scope parameters
    'mcp-recent',        # public MCP get_recent
    'mcp-search',        # the public MCP search tool asks for the global scope
    'project-search',    # a search inside one project filters in SQL, not after a capped fetch
    'vector-scope',      # with vectors on, every search still keeps its scope
    'narrow-search',     # category and minimum importance narrow the search in SQL as well
    'digest',            # manual daily digest and calendar day page
    'backup',            # /sync/export and /sync/import-backup
    'contrast',          # existing-memory comparison pool given to the model
    'reader',            # database.snapshot_recent_conversation contract
    'static',            # source scans
    'http',              # the real /v1/chat/completions entry
    'regenerate',        # which scope a regenerated turn is written with
    'control',           # must hold before and after; never a promise of this ticket
)
ROWS = []
app = database = config = drawer = digest = mcp_server = None
_SERIAL = iter(range(1, 10 ** 6))


def equal(group, path, name, actual, expected, stage='PASS', tags=()):
    ident = f'{group}/{path}/{name}'
    if any(r['id'] == ident for r in ROWS):
        raise RuntimeError('duplicate assertion ID: ' + ident)
    if not tags or not set(tags) <= set(TAG_DICTIONARY):
        raise RuntimeError('assertion needs tags from the dictionary: ' + ident)
    try:
        assert actual == expected, f'actual={actual!r}; expected={expected!r}'
    except AssertionError as exc:
        status, reason = 'FAIL', str(exc)
    else:
        status, reason = 'PASS', 'assertion reached'
    ROWS.append(dict(id=ident, arm=f'{group}/{path}', group=group, path=path, check=name,
                     status=status, expected_stage_a=stage, reason=reason, tags=sorted(tags),
                     failure_kind='AssertionError' if status == 'FAIL' else None))


async def sql(query, *args):
    pool = await database.get_pool()
    async with pool.acquire() as conn:
        return await conn.fetch(query, *args)


async def reset():
    await dbtest._truncate('conversations', 'chat_messages', 'chat_conversations', 'chat_projects',
                           'memories', 'gateway_config', 'session_source_rev',
                           'memory_extraction_state', 'session_tombstones', 'turn_tombstones',
                           'message_tombstones', 'calendar_pages')


async def project(pid, *conversations):
    await sql('INSERT INTO chat_projects (id, name) VALUES ($1, $2) ON CONFLICT DO NOTHING', pid, 'fixture ' + pid)
    for conv in conversations:
        await sql('INSERT INTO chat_conversations (id, title, project_id) VALUES ($1, $2, $3)', conv, 'fixture', pid)


async def memory_rows():
    return [(r['content'], r['project_id'], r['memory_type'])
            for r in await sql("SELECT content, project_id, COALESCE(memory_type, 'fragment') AS memory_type "
                               'FROM memories ORDER BY id')]


async def ledger(session):
    return [(r['scope_known'], r['project_id'])
            for r in await sql('SELECT scope_known, project_id FROM conversations WHERE session_id = $1 ORDER BY id', session)]


class Extractor:
    """Stands in for the extraction model and records what it was given."""

    def __init__(self):
        self.calls, self.script = [], []

    async def __call__(self, messages, existing_memories=None, categories=None, **_):
        self.calls.append(dict(material=[m['content'] for m in messages],
                               existing=list(existing_memories or [])))
        if self.script and self.script.pop(0) is FAILURE:
            return {'ok': False, 'reason': 'timeout'}
        n = next(_SERIAL)
        return [{'content': f'pj2 extracted fact number {n} {uuid.uuid4().hex}', 'importance': 5,
                 'title': f'pj2 extracted title {n}'}]

    def material(self, index=-1):
        return self.calls[index]['material'] if self.calls else []

    def seen(self, marker, index=-1):
        return any(marker in text for text in self.material(index))


@contextlib.asynccontextmanager
async def world(*, interval=2, gate=True, rollback=None, clean=True):
    """One isolated scenario: fresh rows, fresh counters, fake extractor and embedding."""
    if clean:
        await reset()
    values = dict(memory_enabled='true', extract_interval=str(interval),
                  memory_event_ledger_write_enabled=str(gate).lower(), reminder_tools_enabled='false',
                  tool_drawer_enabled='true', mcp_mode='off', web_search_mode='off',
                  prompt_cache_enabled='false', reasoning_effort='off', session_identity_v2_enabled='false')
    if rollback is not None:
        values['project_memory_extract_enabled'] = str(rollback).lower()
    for key, value in values.items():
        await dbtest._upsert_config(key, value)
    extractor = Extractor()
    logs = io.StringIO()
    with ExitStack() as stack:
        stack.enter_context(redirect_stdout(logs)); stack.enter_context(redirect_stderr(logs))
        for logger in (logging.getLogger(), logging.getLogger('httpx')):
            handler = logging.StreamHandler(logs); logger.addHandler(handler)
            stack.callback(logger.removeHandler, handler)
        for obj, name, value in [(app, 'extract_memories', extractor),
                                 (app, 'get_embedding', dbtest._none_embedding),
                                 (database, 'get_embedding', dbtest._none_embedding),
                                 (app, '_conversation_counter', 0),
                                 (app, '_counter_lock', asyncio.Lock())]:
            stack.enter_context(patch.object(obj, name, value))
        if hasattr(app, '_project_conversation_counters'):
            stack.enter_context(patch.object(app, '_project_conversation_counters', {}))
        extractor.logs = logs
        yield extractor


async def turn(session, text, *, project=MISSING, regenerate=False, key=MISSING, reply=None):
    """One finished chat turn, entered where the HTTP path enters: a frozen scope snapshot."""
    present = project is not MISSING
    payload = project if present else None
    values = await database.resolve_scope_snapshot(
        session, client_gave_conv_id=True, project_id_present=present, payload_project_id=payload)
    scope = dict(zip(SCOPE_KEYS, values))
    return await app.process_memories_background(
        session, text, reply or 'pj2-reply to ' + text, MODEL, project_id=scope['context_project_id'],
        is_regenerate=regenerate, scope=scope, extract_enabled=True,
        turn_key='pj2-' + uuid.uuid4().hex if key is MISSING else key, client_gave_conv_id=True,
        project_id_present=present, payload_project_id=payload)


def action(result):
    return result.get('action') if isinstance(result, dict) else repr(result)


def asgi():
    return REAL_CLIENT(transport=httpx.ASGITransport(app=app.app), base_url='http://localhost')


async def api(method, path, **kw):
    async with asgi() as client:
        response = await client.request(method, path, **kw)
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, response.content


async def http_turn(text, **payload):
    """A non-stream chat request through the real entry, with a fake provider behind it."""
    body = dict(model=MODEL, messages=[{'role': 'user', 'content': text}], stream=False,
                turn_key='pj2-' + uuid.uuid4().hex)
    body.update(payload)
    tasks = []

    def spawn(coro):
        job = asyncio.create_task(coro); tasks.append(job)
        return job

    def upstream(_request):
        return httpx.Response(200, json={'id': 'pj2-upstream', 'choices': [{'index': 0, 'message': {
            'role': 'assistant', 'content': 'pj2-http-reply'}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 1, 'completion_tokens': 1}})

    def outbound(*args, **kw):
        return REAL_CLIENT(*args, transport=httpx.MockTransport(upstream), **kw)

    provider = dict(id=7, provider_id=7, name='fixture', provider_name='fixture',
                    api_base_url='https://relay.example/v1', api_key='pj2-fake-key',
                    api_format='openai', enabled=True)
    with ExitStack() as stack:
        for name, value in {'resolve_provider_for_model': provider, 'get_active_system_prompt': 'PJ2_PERSONA',
                            'build_system_prompt_with_memories': ('PJ2_PERSONA', {})}.items():
            stack.enter_context(patch.object(app, name, AsyncMock(return_value=value)))
        for obj, name, value in [(app, '_spawn_background_task', spawn),
                                 (drawer, 'init_drawer', AsyncMock()),
                                 (drawer, 'route_tools', AsyncMock(return_value=([], {}))),
                                 (drawer, 'build_full_fallback_tools', Mock(return_value=([], {}))),
                                 (app, 'get_tools_for_servers', AsyncMock(return_value=([], {})))]:
            stack.enter_context(patch.object(obj, name, value))
        stack.enter_context(patch.object(httpx, 'AsyncClient', outbound))
        async with asgi() as client:
            response = await client.post('/v1/chat/completions', json=body)
        done = 0
        while done < len(tasks):
            batch = tasks[done:]; done = len(tasks)
            await asyncio.gather(*batch)
    return response.status_code, [job.result() for job in tasks]


def scoped_snapshot(limit, scope):
    """Call the reader with the new keyword; an old reader answers 'unsupported', not a crash."""
    async def call():
        try:
            return await database.snapshot_recent_conversation(limit=limit, ledger_scope=scope)
        except TypeError:
            return 'unsupported'
    return call()


def contents(snapshot):
    return snapshot if snapshot == 'unsupported' else [row['content'] for row in snapshot['rows']]


# ---------------------------------------------------------------------------
# Static detectors. Kept as plain functions of source text so that synthetic
# samples can prove they bite (a detector cannot be tested on a clean tree alone).
# ---------------------------------------------------------------------------
_UPDATE_SET = re.compile(r'UPDATE\s+memories\b.*?\bSET\b(?P<set>.*?)(?:\bWHERE\b|\bRETURNING\b|\Z)', re.I | re.S)
_SET_FRAGMENT = re.compile(r'\s*,?\s*(?:m\.)?project_id\s*=(?!=)', re.I)
_PROJECT_ASSIGN = re.compile(r'\b(?:m\.)?project_id\s*=(?!=)', re.I)


def find_memory_project_rewrites(source):
    """Line numbers of statements that would move an existing memory to another scope."""
    hits = set()
    for owner in ast.walk(ast.parse(source)):
        if not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)):
            continue
        body = [n for n in ast.walk(owner) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
        if isinstance(owner, ast.Module):
            nested = {id(c) for f in ast.walk(owner) if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
                      for c in ast.walk(f)}
            body = [n for n in body if id(n) not in nested]
        updates = [n for n in body if re.search(r'UPDATE\s+memories\b', n.value, re.I)]
        for node in updates:
            for match in _UPDATE_SET.finditer(node.value):
                if _PROJECT_ASSIGN.search(match.group('set')):
                    hits.add(node.lineno)
        if updates:
            # SET lists assembled from fragments: sets.append("project_id = $3")
            hits.update(n.lineno for n in body if _SET_FRAGMENT.match(n.value)
                        and not re.search(r'UPDATE\s+memories\b', n.value, re.I))
    return sorted(hits)


REWRITE_SAMPLES = [
    ('await conn.execute("UPDATE memories SET project_id = $1 WHERE id = $2", p, i)', True),
    ('await conn.execute("UPDATE memories SET title = $1, project_id = NULL WHERE id = $2", t, i)', True),
    ('await conn.execute("""\n    UPDATE memories m\n    SET m.project_id = $1\n    WHERE m.id = $2""", p, i)', True),
    ('async def f():\n    sets = []\n    sets.append("project_id = $3")\n'
     '    sql = f"UPDATE memories SET {\', \'.join(sets)} WHERE id = $1"', True),
    ('await conn.execute("UPDATE memories SET is_permanent = $1 WHERE id = $2 AND project_id = $3", a, b, c)', False),
    ('await conn.execute("UPDATE memories SET title = $1 WHERE project_id IS NULL", t)', False),
    ('await conn.execute("INSERT INTO memories (content, project_id) VALUES ($1, $2)", c, p)', False),
    ('async def f():\n    conditions = []\n    conditions.append(f"project_id = ${n}")\n'
     '    sql = "SELECT COUNT(*) FROM memories WHERE " + " AND ".join(conditions)', False),
    ('await conn.execute("UPDATE chat_conversations SET project_id = $1 WHERE id = $2", p, i)', False),
]


def unscoped_material_calls(source):
    """Production calls that read extraction material without naming a ledger scope."""
    readers = {'snapshot_recent_conversation', 'get_recent_conversation',
               '_snapshot_extraction_material', '_extract_and_save_batch'}
    hits = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, 'attr', None)
            if name in readers and not any(k.arg == 'ledger_scope' for k in node.keywords):
                hits.append((name, node.lineno))
    return hits


CALL_SAMPLES = [
    ('x = await snapshot_recent_conversation(limit=4)', 1),
    ('x = await snapshot_recent_conversation(limit=4, ledger_scope=("global", None))', 0),
    ('x = await database.get_recent_conversation(4)', 1),
    ('x = await _extract_and_save_batch(session_id=s, limit=4, ledger_scope=scope)', 0),
    ('x = await _snapshot_extraction_material(s, limit=4)', 1),
    ('x = await get_recent_messages(s, limit=4)', 0),
]


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------
async def t00_fixture():
    # interval=5: four turns stay below every cadence, so this arm only checks the ledger fixture.
    async with world(interval=5) as ex:
        await project('pj2-a', 'conv-a')
        await turn('conv-a', 'fixture project turn')
        await turn('tp-a', 'fixture third-party project turn', project='pj2-a')
        await turn('conv-g', 'fixture global turn')
        await turn('tp-q', 'fixture unverified turn', project='pj2-missing')
        equal('T-00', 'ledger', 'metadata_project_rows', await ledger('conv-a'), [(True, 'pj2-a')] * 2, tags=['control'])
        equal('T-00', 'ledger', 'payload_project_rows', await ledger('tp-a'), [(True, 'pj2-a')] * 2, tags=['control'])
        equal('T-00', 'ledger', 'global_rows', await ledger('conv-g'), [(True, None)] * 2, tags=['control'])
        equal('T-00', 'ledger', 'unverified_rows_unknown', await ledger('tp-q'), [(False, None)] * 2, tags=['control'])
        equal('T-00', 'ledger', 'no_extraction_below_interval', len(ex.calls), 0, tags=['control'])


async def t01_global_material():
    for path in ('metadata', 'payload'):
        async with world() as ex:
            await project('pj2-a', 'conv-a')
            if path == 'metadata':
                await turn('conv-a', 'PJ2-PROJECT-ONLY secret plan')
            else:
                await turn('tp-a', 'PJ2-PROJECT-ONLY secret plan', project='pj2-a')
            result = await turn('conv-g', TRIGGER + ' PJ2-GLOBAL-FACT kiwi')
            equal('T-01', path, 'global_turn_extracts', (action(result), len(ex.calls)), ('extract', 1), tags=['control'])
            equal('T-01', path, 'global_material_has_global_turn', ex.seen('PJ2-GLOBAL-FACT'), True, tags=['control'])
            equal('T-01', path, 'global_material_excludes_project_rows', ex.seen('PJ2-PROJECT-ONLY'), False,
                  'FAIL', tags=['global-material'])
            equal('T-01', path, 'saved_rows_are_global', [pid for _c, pid, _t in await memory_rows()], [None],
                  tags=['control'])
    # Interval-driven extraction (no trigger word): the window is the last N global turns.
    async with world(interval=2) as ex:
        await project('pj2-a', 'conv-a')
        await turn('conv-g', 'PJ2-GLOBAL-1')
        for n in range(3):
            await turn('conv-a', f'PJ2-PROJECT-ONLY-{n}')
        result = await turn('conv-g', 'PJ2-GLOBAL-2')
        equal('T-01', 'interval', 'global_window_is_global_turns',
              (action(result), ex.seen('PJ2-GLOBAL-1'), ex.seen('PJ2-GLOBAL-2'), ex.seen('PJ2-PROJECT-ONLY')),
              ('extract', True, True, False), 'FAIL', tags=['global-material'])


async def t02_project_extracts():
    for path in ('metadata', 'payload'):
        async with world() as ex:
            await project('pj2-a', 'conv-a')
            await turn('conv-g', 'PJ2-GLOBAL-ONLY chatter')
            if path == 'metadata':
                result = await turn('conv-a', TRIGGER + ' PJ2-PROJECT-FACT')
            else:
                result = await turn('tp-a', TRIGGER + ' PJ2-PROJECT-FACT', project='pj2-a')
            equal('T-02', path, 'project_turn_extracts', (action(result), len(ex.calls)), ('extract', 1),
                  'FAIL', tags=['project-extract'])
            equal('T-02', path, 'material_only_project_rows',
                  (ex.seen('PJ2-PROJECT-FACT'), ex.seen('PJ2-GLOBAL-ONLY')), (True, False),
                  'FAIL', tags=['project-extract', 'project-material'])
            equal('T-02', path, 'saved_with_project_id', [pid for _c, pid, _t in await memory_rows()], ['pj2-a'],
                  'FAIL', tags=['project-extract', 'project-save'])
            equal('T-02', path, 'no_global_memory_created',
                  [c for c, pid, _t in await memory_rows() if pid is None], [], tags=['control'])
            equal('T-02', path, 'result_reports_saved_one', result.get('saved') if isinstance(result, dict) else None, 1,
                  'FAIL', tags=['project-extract', 'project-save'])


async def t03_two_projects():
    async with world(interval=2) as ex:
        await project('pj2-a', 'conv-a'); await project('pj2-b', 'conv-b')
        await turn('conv-a', 'PJ2-A-1'); await turn('conv-b', 'PJ2-B-1'); await turn('conv-g', 'PJ2-G-1')
        ra = await turn('conv-a', 'PJ2-A-2')
        a_call = len(ex.calls) - 1
        rb = await turn('conv-b', 'PJ2-B-2')
        equal('T-03', 'a', 'extracts_on_its_own_second_turn', (action(ra), a_call), ('extract', 0),
              'FAIL', tags=['project-extract', 'cadence'])
        equal('T-03', 'a', 'material_is_a_only',
              sorted(m for m in ('PJ2-A-1', 'PJ2-A-2', 'PJ2-B-1', 'PJ2-G-1') if ex.calls and ex.seen(m, 0)),
              ['PJ2-A-1', 'PJ2-A-2'], 'FAIL', tags=['project-extract', 'project-material'])
        equal('T-03', 'b', 'material_is_b_only',
              (action(rb), sorted(m for m in ('PJ2-A-1', 'PJ2-A-2', 'PJ2-B-1', 'PJ2-B-2', 'PJ2-G-1')
                                  if len(ex.calls) > 1 and ex.seen(m, 1))),
              ('extract', ['PJ2-B-1', 'PJ2-B-2']), 'FAIL', tags=['project-extract', 'project-material'])
        equal('T-03', 'both', 'each_saved_in_its_project', sorted(str(pid) for _c, pid, _t in await memory_rows()),
              ['pj2-a', 'pj2-b'], 'FAIL', tags=['project-extract', 'project-save'])


async def t04_quarantine_and_unknown():
    reads = []
    real_snapshot = database.snapshot_recent_conversation

    async def counted(*args, **kw):
        reads.append(kw)
        return await real_snapshot(*args, **kw)

    async with world() as ex:
        with patch.object(app, 'snapshot_recent_conversation', counted):
            result = await turn('tp-q', TRIGGER + ' PJ2-UNVERIFIED', project='pj2-missing')
        equal('T-04', 'unverified', 'skips_without_reading_material', (result, len(ex.calls), len(reads)),
              ({'action': 'skip_unverified'}, 0, 0), tags=['control'])
        result = await turn('conv-g', TRIGGER + ' PJ2-GLOBAL-FACT')
        equal('T-04', 'unverified', 'unknown_rows_not_in_global_material',
              (action(result), ex.seen('PJ2-GLOBAL-FACT'), ex.seen('PJ2-UNVERIFIED')), ('extract', True, False),
              'FAIL', tags=['global-material'])
    async with world() as ex:
        await project('pj2-gone', 'conv-gone')
        await turn('conv-gone', 'PJ2-DELETED-PROJECT talk')
        await sql("DELETE FROM chat_projects WHERE id = 'pj2-gone'")
        result = await turn('conv-gone', TRIGGER + ' PJ2-AFTER-DELETE')
        equal('T-04', 'deleted', 'conversation_of_deleted_project_skips', (result, len(ex.calls)),
              ({'action': 'skip_unverified'}, 0), tags=['control'])
        await turn('conv-g', TRIGGER + ' PJ2-GLOBAL-FACT')
        equal('T-04', 'deleted', 'rows_of_deleted_project_not_in_global_material',
              (ex.seen('PJ2-GLOBAL-FACT'), ex.seen('PJ2-DELETED-PROJECT'), ex.seen('PJ2-AFTER-DELETE')),
              (True, False, False), 'FAIL', tags=['global-material'])


async def t05_cadence():
    skip = lambda n, interval=3: {'action': 'skip', 'counter': n, 'interval': interval}
    async with world(interval=3) as ex:
        await project('pj2-a', 'conv-a'); await project('pj2-b', 'conv-b')
        # Interleaved on purpose: a project turn sits between the two global turns, so a
        # project turn that pushed the global count would show up in the second global result.
        g, a = [await turn('conv-g', 'PJ2-G-1')], [await turn('conv-a', 'PJ2-A-1')]
        a.append(await turn('conv-a', 'PJ2-A-2'))
        g.append(await turn('conv-g', 'PJ2-G-2'))
        b1 = await turn('conv-b', 'PJ2-B-1')
        equal('T-05', 'separate', 'five_mixed_turns_no_extraction', len(ex.calls), 0, tags=['control'])
        equal('T-05', 'separate', 'global_counts_only_global_turns', g, [skip(1), skip(2)], tags=['control'])
        equal('T-05', 'separate', 'project_counts_only_its_own_turns', (a, b1), ([skip(1), skip(2)], skip(1)),
              'FAIL', tags=['project-extract', 'cadence'])
        g3 = await turn('conv-g', 'PJ2-G-3')
        equal('T-05', 'separate', 'global_third_turn_extracts', (action(g3), len(ex.calls)), ('extract', 1),
              tags=['control'])
        a3 = await turn('conv-a', 'PJ2-A-3')
        equal('T-05', 'separate', 'project_third_turn_extracts', (action(a3), len(ex.calls)), ('extract', 2),
              'FAIL', tags=['project-extract', 'cadence'])
        a4, b2, g4 = await turn('conv-a', 'PJ2-A-4'), await turn('conv-b', 'PJ2-B-2'), await turn('conv-g', 'PJ2-G-4')
        equal('T-05', 'separate', 'each_counter_resets_alone', (a4, b2, g4), (skip(1), skip(2), skip(1)),
              'FAIL', tags=['project-extract', 'cadence'])
    async with world(interval=3) as ex:
        await project('pj2-a', 'conv-a')
        await turn('conv-g', 'PJ2-G-1')
        forced = await turn('conv-a', TRIGGER + ' PJ2-A-FORCED')
        after = (await turn('conv-a', 'PJ2-A-2'), await turn('conv-g', 'PJ2-G-2'))
        equal('T-05', 'trigger', 'trigger_word_extracts_in_its_project_only',
              (action(forced), len(ex.calls), ex.seen('PJ2-A-FORCED'), ex.seen('PJ2-G-1')),
              ('extract', 1, True, False), 'FAIL', tags=['project-extract', 'cadence', 'project-material'])
        equal('T-05', 'trigger', 'trigger_keeps_counters', after, (skip(2), skip(2)),
              'FAIL', tags=['project-extract', 'cadence'])
    async with world(interval=2) as ex:
        await project('pj2-a', 'conv-a')
        first = await turn('conv-a', 'PJ2-A-1')
        again = await turn('conv-a', 'PJ2-A-1 regenerated', regenerate=True)
        equal('T-05', 'regenerate', 'regenerate_does_not_advance_project', (first, again, len(ex.calls)),
              (skip(1, 2), skip(1, 2), 0), 'FAIL', tags=['project-extract', 'cadence'])
    async with world(interval=2) as ex:
        await project('pj2-a', 'conv-a')
        ex.script = [FAILURE]
        await turn('conv-g', 'PJ2-G-1')
        await turn('conv-a', 'PJ2-A-1')
        failed = await turn('conv-a', 'PJ2-A-2')
        g2 = None
        ex.script = [FAILURE]
        g2 = await turn('conv-g', 'PJ2-G-2')
        retry = await turn('conv-a', 'PJ2-A-3')
        equal('T-05', 'failure', 'project_failure_reported',
              (action(failed), failed.get('reason') if isinstance(failed, dict) else None), ('extract_failed', 'timeout'),
              'FAIL', tags=['project-extract', 'cadence'])
        equal('T-05', 'failure', 'global_failure_reported', action(g2), 'extract_failed', tags=['control'])
        equal('T-05', 'failure', 'failed_project_retries_on_next_turn',
              (action(retry), [pid for _c, pid, _t in await memory_rows()]), ('extract', ['pj2-a']),
              'FAIL', tags=['project-extract', 'cadence', 'project-save'])
    async with world(interval=2) as ex:
        await project('pj2-a', 'conv-a'); await project('pj2-b', 'conv-b')
        ex.script = [FAILURE]
        await turn('conv-a', 'PJ2-A-1'); await turn('conv-a', 'PJ2-A-2')
        b1 = await turn('conv-b', 'PJ2-B-1')
        g1 = await turn('conv-g', 'PJ2-G-1')
        equal('T-05', 'failure', 'failure_restores_only_that_scope', (b1, g1), (skip(1, 2), skip(1, 2)),
              'FAIL', tags=['project-extract', 'cadence'])


async def t06_moving_conversations():
    async with world(interval=2) as ex:
        await project('pj2-a', 'conv-move')
        await turn('conv-move', 'PJ2-IN-PROJECT-1'); await turn('conv-move', 'PJ2-IN-PROJECT-2')
        before = await sql('SELECT id, content, project_id FROM memories ORDER BY id')
        await sql("UPDATE chat_conversations SET project_id = NULL WHERE id = 'conv-move'")
        result = await turn('conv-move', TRIGGER + ' PJ2-AFTER-MOVE-OUT')
        after = await sql("SELECT id, content, project_id FROM memories WHERE project_id = 'pj2-a' ORDER BY id")
        equal('T-06', 'moved-out', 'later_turn_is_global', (action(result), (await ledger('conv-move'))[-1]),
              ('extract', (True, None)), tags=['control'])
        equal('T-06', 'moved-out', 'global_material_excludes_project_period',
              (ex.seen('PJ2-AFTER-MOVE-OUT'), ex.seen('PJ2-IN-PROJECT')), (True, False),
              'FAIL', tags=['global-material'])
        equal('T-06', 'moved-out', 'project_memories_stay_put',
              (len(before), [tuple(r) for r in before] == [tuple(r) for r in after]), (1, True),
              'FAIL', tags=['project-extract', 'project-save'])
        equal('T-06', 'moved-out', 'new_memory_is_global',
              [pid for _c, pid, _t in await memory_rows()][len(before):], [None], tags=['control'])
    async with world(interval=2) as ex:
        await project('pj2-a')
        await turn('tp-move', 'PJ2-IN-PROJECT-1', project='pj2-a'); await turn('tp-move', 'PJ2-IN-PROJECT-2', project='pj2-a')
        result = await turn('tp-move', TRIGGER + ' PJ2-AFTER-MOVE-OUT')
        equal('T-06', 'client-stops-sending-project', 'global_material_excludes_project_period',
              (action(result), ex.seen('PJ2-AFTER-MOVE-OUT'), ex.seen('PJ2-IN-PROJECT')), ('extract', True, False),
              'FAIL', tags=['global-material'])
    async with world(interval=5) as ex:
        await project('pj2-a')
        await sql("INSERT INTO chat_conversations (id, title) VALUES ('conv-in', 'fixture')")
        await turn('conv-in', 'PJ2-WHEN-GLOBAL')
        await sql("UPDATE chat_conversations SET project_id = 'pj2-a' WHERE id = 'conv-in'")
        result = await turn('conv-in', TRIGGER + ' PJ2-AFTER-MOVE-IN')
        equal('T-06', 'moved-in', 'project_material_excludes_global_period',
              (action(result), ex.seen('PJ2-AFTER-MOVE-IN'), ex.seen('PJ2-WHEN-GLOBAL')), ('extract', True, False),
              'FAIL', tags=['project-extract', 'project-material'])


async def t07_manual_extraction():
    async def seed(ex):
        await project('pj2-a', 'conv-a'); await project('pj2-b', 'conv-b')
        await turn('conv-g', 'PJ2-G-TALK'); await turn('conv-a', 'PJ2-A-TALK'); await turn('conv-b', 'PJ2-B-TALK')
        ex.calls.clear()

    async with world(interval=5) as ex:
        await seed(ex)
        status, body = await api('POST', '/admin/extract-now')
        equal('T-07', 'global', 'reads_global_material_only',
              (status, len(ex.calls), ex.seen('PJ2-G-TALK'), ex.seen('PJ2-A-TALK'), ex.seen('PJ2-B-TALK')),
              (200, 1, True, False, False), 'FAIL', tags=['manual', 'global-material'])
        equal('T-07', 'global', 'saves_global', [pid for _c, pid, _t in await memory_rows()], [None],
              tags=['control'])
    async with world(interval=5) as ex:
        await seed(ex)
        status, body = await api('POST', '/admin/extract-now', json={'project_id': 'pj2-a'})
        equal('T-07', 'project', 'reads_that_project_only',
              (status, len(ex.calls), ex.seen('PJ2-A-TALK'), ex.seen('PJ2-G-TALK'), ex.seen('PJ2-B-TALK')),
              (200, 1, True, False, False), 'FAIL', tags=['manual', 'project-material'])
        equal('T-07', 'project', 'saves_in_that_project', [pid for _c, pid, _t in await memory_rows()], ['pj2-a'],
              tags=['control'])
    for path, value in (('missing', 'pj2-missing'), ('number', 7), ('blank', '   '), ('too-long', 'p' * 129),
                        ('list', ['pj2-a']), ('nul', 'pj2\x00a')):
        async with world(interval=5) as ex:
            await seed(ex)
            status, body = await api('POST', '/admin/extract-now', json={'project_id': value})
            equal('T-07', 'bad:' + path, 'rejected_before_any_extraction',
                  (status, body.get('code') if isinstance(body, dict) else None, len(ex.calls), await memory_rows()),
                  (400, 'invalid_project_id', 0, []), 'FAIL', tags=['manual'])
    for path, payload in (('null', {'project_id': None}), ('empty-string', {'project_id': ''}), ('empty-body', {})):
        async with world(interval=5) as ex:
            await seed(ex)
            status, body = await api('POST', '/admin/extract-now', json=payload)
            equal('T-07', 'absent:' + path, 'means_global',
                  (status, len(ex.calls), ex.seen('PJ2-G-TALK'), ex.seen('PJ2-A-TALK'),
                   [pid for _c, pid, _t in await memory_rows()]),
                  (200, 1, True, False, [None]), 'FAIL', tags=['manual', 'global-material'])
    for path, raw in (('list', b'["pj2-a"]'), ('string', b'"pj2-a"'), ('number', b'7'), ('null', b'null')):
        async with world(interval=5) as ex:
            await seed(ex)
            status, body = await api('POST', '/admin/extract-now', content=raw,
                                     headers={'content-type': 'application/json'})
            equal('T-07', 'body:' + path, 'not_an_object_is_rejected_before_any_extraction',
                  (status, body.get('error_code') if isinstance(body, dict) else None, len(ex.calls),
                   await memory_rows()), (400, 'invalid_request', 0, []), 'FAIL', tags=['manual'])
    async with world(interval=5) as ex:
        await seed(ex)
        await sql("DELETE FROM chat_projects WHERE id = 'pj2-a'")
        status, body = await api('POST', '/admin/extract-now', json={'project_id': 'pj2-a'})
        equal('T-07', 'deleted-project', 'rejected', (status, body.get('code') if isinstance(body, dict) else None,
                                                     len(ex.calls)), (400, 'invalid_project_id', 0),
              'FAIL', tags=['manual'])


async def t08_gate_off():
    async with world(interval=5) as ex:
        await project('pj2-a', 'conv-a')
        await turn('conv-a', 'PJ2-KNOWN-PROJECT-ROW')          # written while the gate is on
        await dbtest._upsert_config('memory_event_ledger_write_enabled', 'false')
        await turn('conv-old', 'PJ2-LEGACY-ROW')               # legacy row, scope unknown
        result = await turn('conv-a', TRIGGER + ' PJ2-PROJECT-WHILE-GATE-OFF')
        equal('T-08', 'project', 'project_turn_skips_while_gate_off',
              (result, len(ex.calls)), ({'action': 'skip_project', 'project_id': 'pj2-a'}, 0), tags=['control'])
        equal('T-08', 'project', 'legacy_rows_have_no_scope', (await ledger('conv-a'))[-1], (False, None),
              tags=['control'])
        result = await turn('conv-g', TRIGGER + ' PJ2-GLOBAL-WHILE-GATE-OFF')
        equal('T-08', 'global', 'still_extracts_from_unattributed_rows',
              (action(result), ex.seen('PJ2-GLOBAL-WHILE-GATE-OFF'), ex.seen('PJ2-LEGACY-ROW')),
              ('extract', True, True), tags=['control', 'gate-off'])
        equal('T-08', 'global', 'known_project_rows_never_reach_global',
              ex.seen('PJ2-KNOWN-PROJECT-ROW'), False, 'FAIL', tags=['gate-off', 'global-material'])
        # The documented limit (docs/UPGRADING.md): a turn written while the gate is off carries no scope,
        # so global extraction cannot tell a project turn from a global one and reads it.
        equal('T-08', 'global', 'documented_limit_project_turn_written_gate_off_is_read',
              ex.seen('PJ2-PROJECT-WHILE-GATE-OFF'), True, tags=['control', 'gate-off'])
        status, body = await api('POST', '/admin/extract-now')
        equal('T-08', 'manual', 'known_project_rows_never_reach_global',
              (status, ex.seen('PJ2-LEGACY-ROW'), ex.seen('PJ2-KNOWN-PROJECT-ROW')), (200, True, False),
              'FAIL', tags=['gate-off', 'manual', 'global-material'])


async def t09_rollback_switch():
    async with world(rollback=False) as ex:
        await project('pj2-a', 'conv-a')
        result = await turn('conv-a', TRIGGER + ' PJ2-PROJECT-FACT')
        equal('T-09', 'off', 'project_turn_skips', (result, len(ex.calls), await memory_rows()),
              ({'action': 'skip_project', 'project_id': 'pj2-a'}, 0, []), tags=['control', 'rollback'])
        result = await turn('conv-g', TRIGGER + ' PJ2-GLOBAL-FACT')
        equal('T-09', 'off', 'global_material_filter_is_not_switchable',
              (action(result), ex.seen('PJ2-GLOBAL-FACT'), ex.seen('PJ2-PROJECT-FACT')), ('extract', True, False),
              'FAIL', tags=['rollback', 'global-material'])
    async with world(rollback=True) as ex:
        await project('pj2-a', 'conv-a')
        result = await turn('conv-a', TRIGGER + ' PJ2-PROJECT-FACT')
        equal('T-09', 'on', 'project_turn_extracts', (action(result), len(ex.calls)), ('extract', 1),
              'FAIL', tags=['project-extract', 'rollback'])
    schema = getattr(config, 'CONFIG_SCHEMA', {})
    entry = schema.get('project_memory_extract_enabled')
    equal('T-09', 'schema', 'default_on_and_boolean', (entry[1], entry[3]) if entry else None, ('true', 'bool'),
          'FAIL', tags=['rollback'])
    equal('T-09', 'schema', 'not_synced_to_clients',
          'project_memory_extract_enabled' in getattr(config, 'SYNC_SETTING_KEYS', ()), False, tags=['control'])
    panel = (ROOT / 'admin-panel/js/config-schema.js').read_text(encoding='utf-8')
    rollback_page = re.search(r"title:'兼容与回退'[^\n]*", panel)
    equal('T-09', 'schema', 'panel_lists_the_switch',
          (len(re.findall(r'^\s*project_memory_extract_enabled:\s*\{[^\n]*def:\'true\'', panel, re.M)),
           bool(rollback_page) and "'project_memory_extract_enabled'" in rollback_page.group(0)), (1, True),
          'FAIL', tags=['rollback'])


async def t10_listing():
    async with world(interval=9) as ex:
        await project('pj2-a'); await project('pj2-b')
        ids = {name: await dbtest._seed_memory(f'PJ2 listed {name} pineapple', title=name, project_id=pid)
               for name, pid in (('g1', None), ('g2', None), ('a1', 'pj2-a'), ('a2', 'pj2-a'), ('b1', 'pj2-b'))}
        names = {v: k for k, v in ids.items()}

        async def listed(**params):
            status, body = await api('GET', '/debug/memories', params=params)
            rows = body.get('memories') if isinstance(body, dict) else None
            if status != 200 or rows is None:
                return status, body.get('code') or body.get('error_code') if isinstance(body, dict) else None
            return sorted(names[m['id']] for m in rows), body.get('total_memories')

        equal('T-10', 'default', 'every_scope_as_before', await listed(), (['a1', 'a2', 'b1', 'g1', 'g2'], 5),
              tags=['control'])
        status, body = await api('GET', '/debug/memories')
        equal('T-10', 'default', 'rows_carry_project_id',
              sorted((names[m['id']], m.get('project_id', 'absent')) for m in body['memories']),
              [('a1', 'pj2-a'), ('a2', 'pj2-a'), ('b1', 'pj2-b'), ('g1', None), ('g2', None)],
              'FAIL', tags=['listing'])
        equal('T-10', 'scope=global', 'global_rows_and_count', await listed(scope='global'), (['g1', 'g2'], 2),
              'FAIL', tags=['listing'])
        equal('T-10', 'scope=all', 'every_scope', await listed(scope='all'), (['a1', 'a2', 'b1', 'g1', 'g2'], 5),
              tags=['control'])
        equal('T-10', 'project_id', 'that_project_rows_and_count', await listed(project_id='pj2-a'), (['a1', 'a2'], 2),
              'FAIL', tags=['listing'])
        equal('T-10', 'project_id', 'other_project', await listed(project_id='pj2-b'), (['b1'], 1),
              'FAIL', tags=['listing'])
        equal('T-10', 'scope=all', 'with_project_id_is_that_project', await listed(scope='all', project_id='pj2-a'),
              (['a1', 'a2'], 2), 'FAIL', tags=['listing'])
        equal('T-10', 'conflict', 'global_scope_with_project_id_rejected',
              await listed(scope='global', project_id='pj2-a'), (400, 'invalid_request'), 'FAIL', tags=['listing'])
        equal('T-10', 'conflict', 'unknown_scope_rejected', await listed(scope='everything'), (400, 'invalid_request'),
              'FAIL', tags=['listing'])
        equal('T-10', 'search', 'default_search_is_global', (await listed(q='pineapple'))[0], ['g1', 'g2'],
              tags=['control'])
        equal('T-10', 'search', 'project_search_is_that_project', (await listed(q='pineapple', project_id='pj2-a'))[0],
              ['a1', 'a2'], 'FAIL', tags=['listing'])
        equal('T-10', 'search', 'global_search', (await listed(q='pineapple', scope='global'))[0], ['g1', 'g2'],
              tags=['control'])

        # Values no integer column can hold: the answer is the one a row-by-row comparison would give.
        for route, name, params, expected, stage in (
                ('search', 'min_importance_above_integer_range_finds_nothing',
                 dict(q='pineapple', min_importance=10 ** 11), [], 'PASS'),
                ('search', 'min_importance_far_above_integer_range_finds_nothing',
                 dict(q='pineapple', min_importance=10 ** 30), [], 'PASS'),
                ('search', 'min_importance_below_integer_range_filters_nothing',
                 dict(q='pineapple', min_importance=-10 ** 11), ['g1', 'g2'], 'PASS'),
                ('search', 'category_above_integer_range_finds_nothing',
                 dict(q='pineapple', category_id=10 ** 11), [], 'FAIL'),
                ('search', 'category_below_integer_range_finds_nothing',
                 dict(q='pineapple', category_id=-10 ** 11), [], 'FAIL'),
                ('project-search', 'min_importance_above_integer_range_finds_nothing',
                 dict(q='pineapple', project_id='pj2-a', min_importance=10 ** 11), [], 'PASS'),
                ('list', 'category_above_integer_range_finds_nothing', dict(category_id=10 ** 11), [], 'FAIL'),
                ('list', 'min_importance_above_integer_range_finds_nothing', dict(min_importance=10 ** 11), [],
                 'PASS')):
            # The list filters importance row by row in Python and never sent it to the database: a control.
            equal('T-10', 'out-of-range:' + route, name, (await listed(**params))[0], expected, stage,
                  tags=['control'] if route == 'list' and 'importance' in name else ['listing', 'narrow-search'])
        for path, params in (('list', dict(project_id='pj2\x00a')), ('search', dict(q='pineapple', project_id='pj2\x00a'))):
            equal('T-10', 'nul', path + '_project_id_with_nul_rejected', await listed(**params),
                  (400, 'invalid_request'), 'FAIL', tags=['listing'])

        def gateway(*args, **kw):
            kw.pop('transport', None)
            return REAL_CLIENT(*args, transport=httpx.ASGITransport(app=app.app), **kw)

        with patch.object(httpx, 'AsyncClient', gateway):
            text = await mcp_server.get_recent(limit=20)
        equal('T-10', 'mcp', 'public_recent_lists_global_only',
              sorted(n for n in ids if f'PJ2 listed {n} pineapple' in text), ['g1', 'g2'],
              'FAIL', tags=['mcp-recent'])
        equal('T-10', 'mcp', 'public_recent_total_is_global', '共 2 条' in text, True, 'FAIL', tags=['mcp-recent'])


async def t11_digest_and_day_page():
    day = '2026-11-11'
    noon = datetime(2026, 11, 11, 12, 0, tzinfo=timezone(timedelta(hours=8)))
    sent = []

    def model(request):
        sent.append(request.content.decode('utf-8'))
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(
            [{'title': 'pj2 digest', 'content': 'pj2 digest body', 'importance': 5, 'category': ''}])}}]})

    def outbound(*args, **kw):
        return REAL_CLIENT(*args, transport=httpx.MockTransport(model), **kw)

    async def types():
        return {r['content']: (r['memory_type'], r['project_id'])
                for r in await sql("SELECT content, COALESCE(memory_type, 'fragment') AS memory_type, project_id FROM memories")}

    async with world(interval=9):
        await project('pj2-a')
        for n in range(3):
            await dbtest._seed_memory(f'PJ2-DAY-GLOBAL-{n}', title=f'g{n}', created_at=noon)
        for n in range(2):
            await dbtest._seed_memory(f'PJ2-DAY-PROJECT-{n}', title=f'p{n}', project_id='pj2-a', created_at=noon)
        with patch.object(httpx, 'AsyncClient', outbound):
            sent.clear()
            await digest._render_day_page(day, [{'role': 'user', 'content': 'pj2 chat line', 'time': None}])
            page_prompt = '\n'.join(sent)
            sent.clear()
            await digest.run_daily_digest(day)
            digest_prompt = '\n'.join(sent)
        after = await types()
        equal('T-11', 'day-page', 'outline_has_global_fragments', 'PJ2-DAY-GLOBAL-0' in page_prompt, True,
              tags=['control'])
        equal('T-11', 'day-page', 'outline_excludes_project_fragments', 'PJ2-DAY-PROJECT' in page_prompt, False,
              'FAIL', tags=['digest'])
        equal('T-11', 'digest', 'model_sees_global_fragments', 'PJ2-DAY-GLOBAL-0' in digest_prompt, True,
              tags=['control'])
        equal('T-11', 'digest', 'model_never_sees_project_fragments', 'PJ2-DAY-PROJECT' in digest_prompt, False,
              'FAIL', tags=['digest'])
        equal('T-11', 'digest', 'global_fragments_digested',
              sorted({after[f'PJ2-DAY-GLOBAL-{n}'][0] for n in range(3)}), ['digested'], tags=['control'])
        equal('T-11', 'digest', 'project_fragments_untouched',
              [after[f'PJ2-DAY-PROJECT-{n}'] for n in range(2)], [('fragment', 'pj2-a')] * 2,
              'FAIL', tags=['digest'])
    async with world(interval=9):
        await project('pj2-a')
        await dbtest._seed_memory('PJ2-FEW-GLOBAL', created_at=noon)
        await dbtest._seed_memory('PJ2-FEW-PROJECT', project_id='pj2-a', created_at=noon)
        with patch.object(httpx, 'AsyncClient', outbound):
            await digest.run_daily_digest(day)
        after = await types()
        equal('T-11', 'few', 'lone_global_fragment_promoted', after['PJ2-FEW-GLOBAL'], ('daily_digest', None),
              tags=['control'])
        equal('T-11', 'few', 'project_fragment_untouched', after['PJ2-FEW-PROJECT'], ('fragment', 'pj2-a'),
              'FAIL', tags=['digest'])


def backup_zip(memories, projects=()):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as pack:
        pack.writestr('projects.json', json.dumps(list(projects)))
        pack.writestr('memories.json', json.dumps(memories))
    return buf.getvalue()


async def restore(blob):
    async with asgi() as client:
        response = await client.post('/sync/import-backup', files={'file': ('backup.zip', blob, 'application/zip')})
    return response.status_code


async def t12_backup():
    async with world(interval=9):
        await project('pj2-a')
        await dbtest._seed_memory('PJ2-BACKUP-GLOBAL', title='bg')
        await dbtest._seed_memory('PJ2-BACKUP-PROJECT', title='bp', project_id='pj2-a')
        async with asgi() as client:
            response = await client.get('/sync/export')
        with zipfile.ZipFile(io.BytesIO(response.content)) as pack:
            exported = {m['content']: m.get('project_id', 'absent') for m in json.loads(pack.read('memories.json'))}
        equal('T-12', 'export', 'memories_carry_project_id', exported,
              {'PJ2-BACKUP-GLOBAL': None, 'PJ2-BACKUP-PROJECT': 'pj2-a'}, 'FAIL', tags=['backup'])
        await dbtest._truncate('memories')
        status = await restore(response.content)
        equal('T-12', 'roundtrip', 'project_fragment_comes_back_in_its_project',
              (status, sorted((c, pid) for c, pid, _t in await memory_rows())),
              (200, [('PJ2-BACKUP-GLOBAL', None), ('PJ2-BACKUP-PROJECT', 'pj2-a')]), 'FAIL', tags=['backup'])
    async with world(interval=9):
        status = await restore(backup_zip([{'content': 'PJ2-OLD-BACKUP', 'importance': 5, 'title': 'old'}]))
        equal('T-12', 'old-backup', 'no_project_key_restores_as_global',
              (status, [(c, pid) for c, pid, _t in await memory_rows()]), (200, [('PJ2-OLD-BACKUP', None)]),
              tags=['control'])
        await dbtest._truncate('memories')
        status = await restore(backup_zip([{'content': 'PJ2-NULL-BACKUP', 'project_id': None},
                                           {'content': 'PJ2-EMPTY-BACKUP', 'project_id': ''}]))
        equal('T-12', 'old-backup', 'null_or_empty_project_restores_as_global',
              (status, sorted((c, pid) for c, pid, _t in await memory_rows())),
              (200, [('PJ2-EMPTY-BACKUP', None), ('PJ2-NULL-BACKUP', None)]), tags=['control'])
    async with world(interval=9):
        status = await restore(backup_zip([{'content': 'PJ2-ORPHAN', 'project_id': 'pj2-not-in-target'}]))
        rows = await memory_rows()
        equal('T-12', 'project-absent', 'never_becomes_global',
              (status, [c for c, pid, _t in rows if pid is None]), (200, []), 'FAIL', tags=['backup'])
        equal('T-12', 'project-absent', 'keeps_its_project', [(c, pid) for c, pid, _t in rows],
              [('PJ2-ORPHAN', 'pj2-not-in-target')], 'FAIL', tags=['backup'])
        status, body = await api('GET', '/debug/memories', params={'q': 'PJ2-ORPHAN'})
        equal('T-12', 'project-absent', 'not_visible_to_global_search',
              [m['content'] for m in body.get('memories', [])] if isinstance(body, dict) else body, [],
              'FAIL', tags=['backup'])
    async with world(interval=9):
        # Rows the database refuses today: what is pinned is that none of them turns up as global.
        status = await restore(backup_zip([{'content': 'PJ2-NO-CATEGORY', 'project_id': 'pj2-a', 'category_id': 987654},
                                           {'content': 'PJ2-NUL', 'project_id': 'a\x00b'}, 7, None,
                                           {'content': 'PJ2-GOOD', 'project_id': 'pj2-a'}]))
        rows = await memory_rows()
        equal('T-12', 'unstorable', 'never_becomes_global_and_never_stops_the_rest',
              (status, [c for c, pid, _t in rows if pid is None], ('PJ2-GOOD', 'pj2-a', 'fragment') in rows),
              (200, [], True), 'FAIL', tags=['backup'])
    for path, value in (('number', 7), ('list', ['pj2-a']), ('object', {'id': 'pj2-a'}), ('true', True),
                        ('blank', '   '), ('too-long', 'p' * 129)):
        async with world(interval=9):
            status = await restore(backup_zip([{'content': 'PJ2-BAD-SCOPE', 'project_id': value},
                                               {'content': 'PJ2-GOOD', 'project_id': None}]))
            equal('T-12', 'bad:' + path, 'malformed_scope_is_skipped_not_made_global',
                  (status, sorted((c, pid) for c, pid, _t in await memory_rows())), (200, [('PJ2-GOOD', None)]),
                  'FAIL', tags=['backup'])


async def t13_contrast_pool():
    async with world() as ex:
        await project('pj2-a', 'conv-a'); await project('pj2-b', 'conv-b')
        await dbtest._seed_memory('PJ2-EXISTING-GLOBAL quince', title='eg')
        await dbtest._seed_memory('PJ2-EXISTING-A quince', title='ea', project_id='pj2-a')
        await dbtest._seed_memory('PJ2-EXISTING-B quince', title='eb', project_id='pj2-b')
        await dbtest._seed_memory('PJ2-RECENT-ONLY persimmon', title='ro')   # no search hit: only the recent list brings it
        await turn('conv-g', TRIGGER + ' quince')
        pool = ex.calls[-1]['existing'] if ex.calls else None
        equal('T-13', 'global', 'recent_global_memories_are_offered', any('PJ2-RECENT-ONLY' in c for c in pool or []), True,
              tags=['control'])
        equal('T-13', 'global', 'pool_has_global_memories', bool(pool) and any('PJ2-EXISTING-GLOBAL' in c for c in pool),
              True, tags=['control'])
        equal('T-13', 'global', 'pool_excludes_project_memories',
              sorted(m for m in ('PJ2-EXISTING-A', 'PJ2-EXISTING-B') if any(m in c for c in pool or [])), [],
              'FAIL', tags=['contrast'])
        ex.calls.clear()
        await turn('conv-a', TRIGGER + ' quince')
        pool = ex.calls[-1]['existing'] if ex.calls else None
        equal('T-13', 'project', 'pool_is_global_plus_own_project',
              sorted(m for m in ('PJ2-EXISTING-GLOBAL', 'PJ2-EXISTING-A', 'PJ2-EXISTING-B')
                     if any(m in c for c in pool or [])), ['PJ2-EXISTING-A', 'PJ2-EXISTING-GLOBAL'],
              'FAIL', tags=['project-extract', 'contrast'])
        ex.calls.clear()
        await api('POST', '/admin/extract-now', json={'project_id': 'pj2-a'})
        pool = ex.calls[-1]['existing'] if ex.calls else []
        equal('T-13', 'manual-project', 'pool_is_global_plus_own_project',
              sorted(m for m in ('PJ2-EXISTING-GLOBAL', 'PJ2-EXISTING-A', 'PJ2-EXISTING-B')
                     if any(m in c for c in pool)), ['PJ2-EXISTING-A', 'PJ2-EXISTING-GLOBAL'],
              tags=['contrast', 'manual'])
        ex.calls.clear()
        await api('POST', '/admin/extract-now')
        pool = ex.calls[-1]['existing'] if ex.calls else []
        equal('T-13', 'manual-global', 'pool_has_global_memories',
              all(any(m in c for c in pool) for m in ('PJ2-EXISTING-GLOBAL', 'PJ2-RECENT-ONLY')), True, tags=['control'])
        equal('T-13', 'manual-global', 'pool_excludes_project_memories',
              (len(ex.calls), sorted(m for m in ('PJ2-EXISTING-A', 'PJ2-EXISTING-B') if any(m in c for c in pool))),
              (1, []), 'FAIL', tags=['contrast', 'manual'])


async def t14_static():
    equal('T-14', 'rewrite-detector', 'samples', [bool(find_memory_project_rewrites(s)) for s, _ in REWRITE_SAMPLES],
          [want for _, want in REWRITE_SAMPLES], tags=['static', 'control'])
    equal('T-14', 'rewrite-detector', 'no_statement_moves_a_memory_between_scopes',
          {f: find_memory_project_rewrites((ROOT / f).read_text(encoding='utf-8')) for f in PRODUCTION_FILES},
          {f: [] for f in PRODUCTION_FILES}, tags=['static', 'control'])
    equal('T-14', 'call-detector', 'samples', [len(unscoped_material_calls(s)) for s, _ in CALL_SAMPLES],
          [want for _, want in CALL_SAMPLES], tags=['static', 'control'])
    equal('T-14', 'call-detector', 'every_material_read_names_its_scope',
          unscoped_material_calls((ROOT / 'main.py').read_text(encoding='utf-8')), [], 'FAIL', tags=['static'])
    reads = [name for name, _line in unscoped_material_calls((ROOT / 'main.py').read_text(encoding='utf-8'))]
    source = (ROOT / 'main.py').read_text(encoding='utf-8')
    scoped = sum(1 for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Call)
                 and getattr(node.func, 'id', None) == 'snapshot_recent_conversation'
                 and any(k.arg == 'ledger_scope' for k in node.keywords))
    equal('T-14', 'call-detector', 'both_material_reads_present_and_scoped', (scoped, reads.count('snapshot_recent_conversation')),
          (2, 0), 'FAIL', tags=['static'])


async def t15_reader_contract():
    async with world(interval=99):
        await project('pj2-a', 'conv-a'); await project('pj2-b', 'conv-b')
        await turn('conv-g', 'PJ2-R-G1'); await turn('conv-a', 'PJ2-R-A1'); await turn('conv-b', 'PJ2-R-B1')
        await turn('tp-q', 'PJ2-R-UNKNOWN', project='pj2-missing')
        await turn('conv-a', 'PJ2-R-A2'); await turn('conv-a', 'PJ2-R-A3')
        users = lambda snap: snap if snap == 'unsupported' else [c for c in contents(snap) if not c.startswith('pj2-reply')]
        legacy = await database.snapshot_recent_conversation(limit=50)
        equal('T-15', 'legacy', 'old_signature_reads_everything', users(legacy),
              ['PJ2-R-G1', 'PJ2-R-A1', 'PJ2-R-B1', 'PJ2-R-UNKNOWN', 'PJ2-R-A2', 'PJ2-R-A3'], tags=['control'])
        equal('T-15', 'global', 'known_global_rows_only', users(await scoped_snapshot(50, ('global', None))),
              ['PJ2-R-G1'], 'FAIL', tags=['reader'])
        equal('T-15', 'project', 'own_rows_only', users(await scoped_snapshot(50, ('live_project', 'pj2-a'))),
              ['PJ2-R-A1', 'PJ2-R-A2', 'PJ2-R-A3'], 'FAIL', tags=['reader'])
        equal('T-15', 'project', 'other_project', users(await scoped_snapshot(50, ('live_project', 'pj2-b'))),
              ['PJ2-R-B1'], 'FAIL', tags=['reader'])
        equal('T-15', 'unattributed', 'everything_but_known_project_rows',
              users(await scoped_snapshot(50, ('global_or_unknown', None))), ['PJ2-R-G1', 'PJ2-R-UNKNOWN'],
              'FAIL', tags=['reader'])
        equal('T-15', 'limit', 'limit_counts_rows_of_the_scope', users(await scoped_snapshot(2, ('global', None))),
              ['PJ2-R-G1'], 'FAIL', tags=['reader'])
        equal('T-15', 'limit', 'project_limit_takes_newest', users(await scoped_snapshot(2, ('live_project', 'pj2-a'))),
              ['PJ2-R-A3'], 'FAIL', tags=['reader'])
        snap = await scoped_snapshot(50, ('live_project', 'pj2-a'))
        equal('T-15', 'sources', 'snapshot_names_only_sessions_it_read',
              snap if snap == 'unsupported' else sorted(snap['sources']), ['conv-a'], 'FAIL', tags=['reader'])
        rejected = []
        for bad in (('project', 'pj2-a'), ('live_project', None), ('live_project', ''), ('global', 'pj2-a'),
                    'global', ('quarantined_project', None), ('global_or_unknown', 'pj2-a'), ['global', None]):
            try:
                await database.snapshot_recent_conversation(limit=5, ledger_scope=bad)
                rejected.append('accepted')
            except ValueError:
                rejected.append('ValueError')
            except TypeError:
                rejected.append('unsupported')
        equal('T-15', 'invalid', 'malformed_scope_raises', rejected, ['ValueError'] * 8, 'FAIL', tags=['reader'])
        # A deletion between reading and saving still aborts a scoped batch (W2-04 contract kept).
        snap = await scoped_snapshot(50, ('live_project', 'pj2-b'))
        outcome = 'unsupported'
        if snap != 'unsupported':
            await database.sync_delete_conversation('conv-b')
            pool = await database.get_pool()
            async with pool.acquire() as conn:
                async with conn.transaction():
                    outcome, _ = await database.save_if_sources_unchanged(conn, snap, AsyncMock(return_value='saved'))
        equal('T-15', 'deletion', 'scoped_snapshot_detects_deleted_source', outcome, 'changed', 'FAIL', tags=['reader'])


async def t15_retry_and_batch():
    """A batch that is computed twice, or that touches older memories, keeps the scope it started with."""
    for path in ('automatic', 'manual'):
        async with world(interval=9) as ex:
            await project('pj2-a', 'conv-a')
            await turn('conv-drop', 'PJ2-DROPPED'); await turn('conv-g', 'PJ2-GLOBAL-KEPT')
            await turn('conv-a', 'PJ2-PROJECT-ONLY')
            real = ex.__call__

            async def dropping(*args, **kw):
                found = await real(*args, **kw)
                if len(ex.calls) == 1:           # a source disappears while the model is thinking
                    await database.sync_delete_conversation('conv-drop')
                return found

            with patch.object(app, 'extract_memories', dropping):
                if path == 'automatic':
                    await turn('conv-g', TRIGGER + ' PJ2-GLOBAL-NOW')
                else:
                    await api('POST', '/admin/extract-now')
            equal('T-15', 'retry:' + path, 'second_reading_keeps_the_scope',
                  (len(ex.calls), ex.seen('PJ2-GLOBAL-KEPT'), ex.seen('PJ2-DROPPED'), ex.seen('PJ2-PROJECT-ONLY')),
                  (2, True, False, False), 'FAIL', tags=['global-material', 'manual', 'gate-off', 'reader'])

    def fixed(content, title):
        return AsyncMock(return_value=[{'content': content, 'importance': 5, 'title': title}])

    async with world() as ex:
        await project('pj2-a', 'conv-a')
        await dbtest._seed_memory('每天早上都喝两杯咖啡', title='早上喝什么')
        await dbtest._seed_memory('每天早上都喝两杯咖啡', title='早上喝什么', project_id='pj2-a')
        with patch.object(app, 'extract_memories', fixed('每天早上跑步以后喝热茶', '早上喝什么')):
            await turn('conv-a', TRIGGER)
        equal('T-15', 'supersede', 'a_project_fact_replaces_its_own_project_only',
              [(r['project_id'], r['live']) for r in await sql(
                  'SELECT project_id, valid_until IS NULL AS live FROM memories ORDER BY id')],
              [(None, True), ('pj2-a', False), ('pj2-a', True)], 'FAIL', tags=['project-extract', 'project-save'])
    async with world() as ex:
        await project('pj2-a', 'conv-a')
        with patch.object(app, 'extract_memories', fixed('pj2 same fact twice', 'same')):
            await turn('conv-a', TRIGGER); await turn('conv-a', TRIGGER)
        equal('T-15', 'duplicate', 'a_project_does_not_store_its_own_fact_twice', await memory_rows(),
              [('pj2 same fact twice', 'pj2-a', 'fragment')], 'FAIL', tags=['project-extract', 'project-save'])


async def t16_http_entry():
    async with world() as ex:
        await project('pj2-a', 'conv-http-a')
        status_p, results_p = await http_turn('PJ2-HTTP-PROJECT-ONLY', conversation_id='conv-http-a', project_id='pj2-a')
        status_g, results_g = await http_turn(TRIGGER + ' PJ2-HTTP-GLOBAL', conversation_id='conv-http-g')
        equal('T-16', 'global', 'entry_reaches_background_work',
              (status_p, status_g, len(results_p), len(results_g), action(results_g[0]) if results_g else None),
              (200, 200, 1, 1, 'extract'), tags=['control', 'http'])
        equal('T-16', 'global', 'material_excludes_project_rows',
              (ex.seen('PJ2-HTTP-GLOBAL'), ex.seen('PJ2-HTTP-PROJECT-ONLY')), (True, False),
              'FAIL', tags=['http', 'global-material'])
    async with world() as ex:
        try:
            status, results = await http_turn('PJ2-HTTP-NUL', conversation_id='conv-http-nul', project_id='pj2\x00a')
        except Exception as exc:                 # the request must be answered, not crash
            status, results = type(exc).__name__, []
        equal('T-16', 'bad-project', 'nul_in_project_id_is_rejected_at_the_door',
              (status, len(results), await ledger('conv-http-nul')), (400, 0, []), 'FAIL', tags=['http'])
    for path, payload in (('metadata', dict(conversation_id='conv-http-a')),
                          ('payload', dict(conversation_id='tp-http', project_id='pj2-a'))):
        async with world() as ex:
            await project('pj2-a', 'conv-http-a')
            await http_turn('PJ2-HTTP-GLOBAL-ONLY', conversation_id='conv-http-g')
            status, results = await http_turn(TRIGGER + ' PJ2-HTTP-PROJECT', **payload)
            equal('T-16', 'project:' + path, 'extracts_into_project',
                  (status, action(results[0]) if results else None, ex.seen('PJ2-HTTP-PROJECT'),
                   ex.seen('PJ2-HTTP-GLOBAL-ONLY'), [pid for _c, pid, _t in await memory_rows()]),
                  (200, 'extract', True, False, ['pj2-a']), 'FAIL',
                  tags=['http', 'project-extract', 'project-material', 'project-save'])


async def t17_search_scope():
    """The search side of the same two rules: the public MCP tool is global, a project search is the project's."""
    async with world(interval=9):
        await project('pj2-a'); await project('pj2-b')
        ids = {name: await dbtest._seed_memory(f'PJ2 found {name} mango', title=name, project_id=pid)
               for name, pid in (('g1', None), ('g2', None), ('a1', 'pj2-a'), ('a2', 'pj2-a'), ('b1', 'pj2-b'))}

        def gateway(*args, **kw):
            kw.pop('transport', None)
            return REAL_CLIENT(*args, transport=httpx.ASGITransport(app=app.app), **kw)

        def shown(text):
            return sorted(n for n in ids if f'PJ2 found {n} mango' in text)

        with patch.object(httpx, 'AsyncClient', gateway):
            blank = await mcp_server.search_memory(query='', limit=20)
            worded = await mcp_server.search_memory(query='mango', limit=20)
        equal('T-17', 'mcp-search', 'blank_query_lists_global_only', shown(blank), ['g1', 'g2'],
              'FAIL', tags=['mcp-search'])
        equal('T-17', 'mcp-search', 'blank_query_total_is_global', '共 2 条' in blank, True, 'FAIL', tags=['mcp-search'])
        equal('T-17', 'mcp-search', 'worded_query_finds_global_only', shown(worded), ['g1', 'g2'], tags=['control'])
        equal('T-17', 'mcp-search', 'worded_query_total_is_global', '共 2 条' in worded, True,
              'FAIL', tags=['mcp-search'])

        async def listed(**params):
            status, body = await api('GET', '/debug/memories', params=params)
            if status != 200 or not isinstance(body, dict) or 'memories' not in body:
                return status, body.get('code') or body.get('error_code') if isinstance(body, dict) else None
            return body['memories']

        equal('T-17', 'blank-parameter', 'blank_scope_rejected', await listed(scope=''), (400, 'invalid_request'),
              'FAIL', tags=['listing'])
        equal('T-17', 'blank-parameter', 'blank_project_id_rejected', await listed(project_id=''),
              (400, 'invalid_request'), 'FAIL', tags=['listing'])
        equal('T-17', 'blank-parameter', 'blank_project_id_with_query_rejected',
              await listed(q='mango', project_id=''), (400, 'invalid_request'), 'FAIL', tags=['listing'])

    # More global hits than any fetch cap, all of them ranked above the project's two.
    async with world(interval=9):
        await project('pj2-a')
        old = datetime.now(timezone.utc) - timedelta(days=400)
        crowd = {name: await dbtest._seed_memory(f'PJ2 crowd {name} guava', project_id='pj2-a', created_at=old)
                 for name in ('ca1', 'ca2')}
        await sql("INSERT INTO memories (content, title, importance, is_permanent, source, project_id, memory_type, "
                  "created_at) SELECT 'PJ2 crowd filler ' || g || ' guava', 'guava', 9, false, 'safety_test', NULL, "
                  "'fragment', NOW() FROM generate_series(1, 230) g")
        names = {v: k for k, v in crowd.items()}
        rows = await listed(q='guava', project_id='pj2-a', limit=20, track_recall='true')
        got = sorted(names.get(m['id'], 'global') for m in rows) if isinstance(rows, list) else rows
        equal('T-17', 'crowded', 'project_hits_survive_many_global_hits', got, ['ca1', 'ca2'],
              'FAIL', tags=['project-search'])
        recalled = sorted(r['id'] for r in await sql('SELECT id FROM memories WHERE COALESCE(access_count, 0) > 0'))
        equal('T-17', 'crowded', 'recall_recorded_only_on_returned_rows', recalled,
              sorted(m['id'] for m in rows) if isinstance(rows, list) else rows, tags=['project-search'])
        await sql("UPDATE memories SET access_count = 0, access_query_hashes = '[]'::jsonb, last_accessed = NULL")
        first = await listed(q='guava', project_id='pj2-a', limit=1, track_recall='true')
        recalled = sorted(r['id'] for r in await sql('SELECT id FROM memories WHERE COALESCE(access_count, 0) > 0'))
        equal('T-17', 'crowded', 'one_row_page_records_recall_on_that_row_only',
              (len(first) if isinstance(first, list) else first, recalled),
              (1, sorted(m['id'] for m in first) if isinstance(first, list) else first), tags=['project-search'])
        pages = [await listed(q='guava', project_id='pj2-a', limit=1, offset=n) for n in (0, 1, 2)]
        equal('T-17', 'crowded', 'paging_walks_the_projects_hits',
              [[names.get(m['id'], 'global') for m in page] if isinstance(page, list) else page for page in pages][2:]
              + sorted(names.get(m['id'], 'global') for page in pages[:2] if isinstance(page, list) for m in page),
              [[], 'ca1', 'ca2'], 'FAIL', tags=['project-search'])


    # The same crowd through the vector route: no keyword matches, every row carries a current vector,
    # and the global rows are the closer ones.
    async with world(interval=9):
        await project('pj2-a')
        import embedding_versioning as ev
        probe = ev.EmbeddingResult(vector=[1.0, 0.0], model_id='pj2-model', profile='pj2-profile', dim=2,
                                   provider_id=None)

        async def embedded(_text, *_, **__):
            return probe

        near = {name: await dbtest._seed_memory(f'PJ2 vector {name} lychee', project_id='pj2-a')
                for name in ('va1', 'va2')}
        await sql("INSERT INTO memories (content, title, importance, is_permanent, source, project_id, memory_type, "
                  "created_at) SELECT 'PJ2 vector filler ' || g || ' lychee', '', 5, false, 'safety_test', NULL, "
                  "'fragment', NOW() FROM generate_series(1, 230) g")
        for row in await sql("SELECT id, COALESCE(title, '') AS title, content, project_id FROM memories"):
            vector = '[0.6, 0.8]' if row['project_id'] else '[1.0, 0.0]'
            await sql('UPDATE memories SET embedding = $1, embedding_profile = $2, embedding_model = $3, '
                      'embedding_dim = 2, embedding_source_hash = $4 WHERE id = $5', vector, probe.profile,
                      probe.model_id,
                      ev.embedding_source_hash(ev.build_memory_embedding_text(row['title'], row['content'])), row['id'])
        names = {v: k for k, v in near.items()}
        with patch.object(database, 'get_embedding', embedded):
            control = await listed(q='qqzzxx', limit=5)
            rows = await listed(q='qqzzxx', project_id='pj2-a', limit=20)
            both = await listed(q='lychee', project_id='pj2-a', limit=20)
        equal('T-17', 'vector', 'fixture_vector_route_finds_rows', len(control) if isinstance(control, list) else control,
              5, tags=['control'])
        equal('T-17', 'vector', 'project_hits_survive_many_closer_global_hits',
              sorted(names.get(m['id'], 'global') for m in rows) if isinstance(rows, list) else rows,
              ['va1', 'va2'], 'FAIL', tags=['project-search'])
        equal('T-17', 'vector', 'project_hits_survive_when_keywords_match_too',
              sorted(names.get(m['id'], 'global') for m in both) if isinstance(both, list) else both,
              ['va1', 'va2'], 'FAIL', tags=['project-search'])

    import embedding_versioning as ev
    probe = ev.EmbeddingResult(vector=[1.0, 0.0], model_id='pj2-model', profile='pj2-profile', dim=2, provider_id=None)
    aside = ev.EmbeddingResult(vector=[0.0, 1.0], model_id='pj2-model', profile='pj2-profile', dim=2, provider_id=None)

    async def embedded(text, *_, **__):
        return aside if 'kwonly' in text else probe

    async def give_vectors(vector_of):
        for row in await sql("SELECT id, COALESCE(title, '') AS title, content, project_id FROM memories"):
            vector = vector_of(row)
            if vector:
                await sql('UPDATE memories SET embedding = $1, embedding_profile = $2, embedding_model = $3, '
                          'embedding_dim = 2, embedding_source_hash = $4 WHERE id = $5', vector, probe.profile,
                          probe.model_id,
                          ev.embedding_source_hash(ev.build_memory_embedding_text(row['title'], row['content'])),
                          row['id'])

    async def recalled_ids():
        return sorted(r['id'] for r in await sql('SELECT id FROM memories WHERE COALESCE(access_count, 0) > 0'))

    async def forget_recall():
        await sql("UPDATE memories SET access_count = 0, access_query_hashes = '[]'::jsonb, last_accessed = NULL")

    # Vectors on, every scope has hits, the project has more hits than a page and one row without a vector.
    async with world(interval=9):
        await project('pj2-a'); await project('pj2-b')
        ids = {name: await dbtest._seed_memory(f'PJ2 mixed {name} papaya', title=name, project_id=pid)
               for name, pid in (('g1', None), ('g2', None), ('a1', 'pj2-a'), ('a2', 'pj2-a'), ('a3', 'pj2-a'),
                                 ('b1', 'pj2-b'))}
        await give_vectors(lambda row: None if row['title'] == 'a3' else '[1.0, 0.0]')
        names = {v: k for k, v in ids.items()}

        def shown(text):
            return sorted(n for n in ids if f'PJ2 mixed {n} papaya' in text)

        def named(rows):
            return sorted(names.get(m['id'], '?') for m in rows) if isinstance(rows, list) else rows

        async def page(query):
            await forget_recall()
            rows = await listed(q=query, project_id='pj2-a', limit=1, track_recall='true')
            return (len(rows), named(rows)[0][:1], await recalled_ids() == sorted(m['id'] for m in rows)) \
                if isinstance(rows, list) and rows else rows

        with patch.object(database, 'get_embedding', embedded), patch.object(httpx, 'AsyncClient', gateway):
            tool = [shown(await mcp_server.search_memory(query=q, limit=20)) for q in ('papaya', 'qqzzxx')]
            plain = [named(await listed(q='qqzzxx', limit=20, **kw)) for kw in ({}, {'scope': 'global'})]
            mine = named(await listed(q='papaya', project_id='pj2-a', limit=20))
            padded = [await listed(project_id=' pj2-a ', **kw) for kw in ({'q': 'papaya'}, {})]
            pages = {q: await page(q) for q in ('papaya', 'qqzzxx', 'papaya kwonly')}
            inject = [named(await database.search_memories(q, limit=50, track_recall=False, project_id='pj2-a'))
                      for q in ('papaya', 'qqzzxx')]
        equal('T-17', 'vectors-on', 'tool_search_stays_global', tool, [['g1', 'g2'], ['g1', 'g2']],
              tags=['vector-scope'])
        equal('T-17', 'vectors-on', 'listing_search_stays_global', plain, [['g1', 'g2'], ['g1', 'g2']],
              tags=['vector-scope'])
        equal('T-17', 'vectors-on', 'project_search_finds_the_row_without_a_vector', mine, ['a1', 'a2', 'a3'],
              'FAIL', tags=['project-search'])
        equal('T-17', 'vectors-on', 'padded_project_id_is_another_project', padded, [[], []],
              'FAIL', tags=['project-search', 'listing'])
        for query, route in (('papaya', 'merged'), ('qqzzxx', 'vector_only'), ('papaya kwonly', 'keyword_only')):
            equal('T-17', 'vectors-on', f'{route}_page_is_one_row_and_recall_is_that_row', pages[query],
                  (1, 'a', True), 'FAIL', tags=['project-search'])
        equal('T-17', 'vectors-on', 'search_without_project_only_is_global_plus_project', inject,
              [['a1', 'a2', 'a3', 'g1', 'g2'], ['a1', 'a2', 'g1', 'g2']], tags=['vector-scope'])

    async def crowd(word, scope, *, vector=False):
        """Forty rows of another category and a lower importance that rank above the two that are asked for."""
        await sql("INSERT INTO memories (content, title, importance, is_permanent, source, project_id, memory_type, "
                  "category_id, created_at) SELECT 'PJ2 narrow filler ' || g || ' ' || $1, $1, 7, false, "
                  "'safety_test', $2, 'fragment', $3, NOW() FROM generate_series(1, 40) g", word, scope, other)
        old = datetime.now(timezone.utc) - timedelta(days=400)
        found = {}
        for n in (1, 2):
            name = f"{'p' if scope else 'g'}{n}"
            found[name] = await dbtest._seed_memory(f'PJ2 narrow {name} {word}', project_id=scope, created_at=old)
            await sql('UPDATE memories SET category_id = $1, importance = 8 WHERE id = $2', wanted, found[name])
        return found

    async def narrowed(word, **params):
        await forget_recall()
        rows = await listed(q=word, limit=5, track_recall='true', **params)
        if not isinstance(rows, list):
            return rows, None
        return sorted(names.get(m['id'], 'other') for m in rows), await recalled_ids() == sorted(m['id'] for m in rows)

    for vectors in (False, True):
        path = 'narrow-vectors' if vectors else 'narrow'
        async with world(interval=9):
            await project('pj2-a')
            await sql("DELETE FROM memory_categories WHERE name LIKE 'pj2-%'")
            wanted, other = [r['id'] for r in await sql(
                "INSERT INTO memory_categories (name) VALUES ('pj2-wanted'), ('pj2-other') RETURNING id")]
            ids = {**await crowd('kumquat', 'pj2-a'), **await crowd('kumquat', None)}
            names = {v: k for k, v in ids.items()}
            if vectors:
                await give_vectors(lambda row: '[0.6, 0.8]' if row['id'] in names else '[1.0, 0.0]')
            got = {}
            with patch.object(database, 'get_embedding', embedded if vectors else dbtest._none_embedding):
                for word in (('qqzzxx', 'kumquat') if vectors else ('kumquat',)):
                    for scope, params in (('project', {'project_id': 'pj2-a'}), ('global', {})):
                        for kind, narrow in (('category', {'category_id': wanted}), ('importance', {'min_importance': 8})):
                            got[word, scope, kind] = await narrowed(word, **params, **narrow)
            await sql("DELETE FROM memory_categories WHERE name LIKE 'pj2-%'")
            for (word, scope, kind), (rows, recall) in got.items():
                route = {'qqzzxx': 'vector_route_', 'kumquat': 'both_routes_' if vectors else ''}[word]
                equal('T-17', path, f'{route}{scope}_{kind}_hits_survive_the_rest', rows,
                      ['p1', 'p2'] if scope == 'project' else ['g1', 'g2'], 'FAIL', tags=['narrow-search'])
                if not vectors:
                    equal('T-17', path, f'{scope}_{kind}_recall_is_the_returned_rows', recall, True,
                          'FAIL', tags=['narrow-search'])

    # Asking for "this project only" without naming a project is refused; it never falls back to global.
    async with world(interval=9):
        await dbtest._seed_memory('PJ2 direct g1 papaya', title='g1')
        outcomes = []
        for blank in (None, ''):
            try:
                rows = await database.search_memories('papaya', track_recall=False, project_id=blank, project_only=True)
                outcomes.append(sorted(m['title'] for m in rows))
            except Exception as exc:
                outcomes.append(type(exc).__name__)
        equal('T-17', 'direct', 'project_only_without_a_project_is_refused', outcomes, ['ValueError', 'ValueError'],
              'FAIL', tags=['project-search'])


async def t18_regenerate_after_move():
    """A regenerated turn is written where the conversation is now, and never becomes global again."""
    async def rows_of(session):
        return [(r['role'], r['content'], r['scope_known'], r['project_id']) for r in await sql(
            'SELECT role, content, scope_known, project_id FROM conversations WHERE session_id = $1 ORDER BY id',
            session)]

    async def split_turns():
        return (await database.reconcile_event_ledger())['unexplained']['scope_split']['count']

    def whole(question, answer, known, pid):
        return [('user', question, known, pid), ('assistant', answer, known, pid)]

    async def moved_in(path, session, question='PJ2-ASKED-IN-GLOBAL'):
        """Asked globally, then the conversation enters pj2-a, then the same turn is regenerated there."""
        await project('pj2-a')
        if path == 'metadata':
            await sql("INSERT INTO chat_conversations (id, title) VALUES ($1, 'fixture')", session)
        await turn(session, question, key='k1')
        if path != 'payload':
            await sql("UPDATE chat_conversations SET project_id = 'pj2-a' WHERE id = $1", session)
            return await turn(session, question, key='k1', regenerate=True, reply='PJ2-ANSWER-FROM-PROJECT')
        return await turn(session, question, key='k1', regenerate=True, reply='PJ2-ANSWER-FROM-PROJECT',
                          project='pj2-a')

    for path, session in (('metadata', 'conv-regen'), ('payload', 'tp-regen')):
        async with world(interval=9) as ex:
            await moved_in(path, session)
            equal('T-18', 'moved-in:' + path, 'whole_turn_follows_the_conversation_into_the_project',
                  await rows_of(session), whole('PJ2-ASKED-IN-GLOBAL', 'PJ2-ANSWER-FROM-PROJECT', True, 'pj2-a'),
                  'FAIL', tags=['regenerate'])
            equal('T-18', 'moved-in:' + path, 'question_and_answer_share_one_scope', await split_turns(), 0,
                  tags=['regenerate'])
            status, _body = await api('POST', '/admin/extract-now')
            equal('T-18', 'moved-in:' + path, 'global_extraction_never_reads_it',
                  (status, len(ex.calls), await memory_rows()), (200, 0, []),
                  'FAIL', tags=['regenerate', 'global-material', 'manual'])
            ex.calls.clear()
            await api('POST', '/admin/extract-now', json={'project_id': 'pj2-a'})
            equal('T-18', 'moved-in:' + path, 'the_project_reads_it',
                  (len(ex.calls), ex.seen('PJ2-ASKED-IN-GLOBAL'), ex.seen('PJ2-ANSWER-FROM-PROJECT'),
                   [pid for _c, pid, _t in await memory_rows()][-1:]), (1, True, True, ['pj2-a']),
                  tags=['regenerate', 'project-material', 'project-save', 'manual'])
    async with world(interval=9) as ex:
        await project('pj2-a')
        await sql("INSERT INTO chat_conversations (id, title) VALUES ('conv-two', 'fixture')")
        await turn('conv-two', 'PJ2-EARLIER-TURN', key='k0')
        await moved_in('existing', 'conv-two')
        equal('T-18', 'moved-in:earlier-turns', 'only_the_regenerated_turn_moves', await rows_of('conv-two'),
              whole('PJ2-EARLIER-TURN', 'pj2-reply to PJ2-EARLIER-TURN', True, None)
              + whole('PJ2-ASKED-IN-GLOBAL', 'PJ2-ANSWER-FROM-PROJECT', True, 'pj2-a'), 'FAIL', tags=['regenerate'])
    async with world(interval=9) as ex:
        await moved_in('metadata', 'conv-regen')
        result = await turn('conv-g', TRIGGER + ' PJ2-LATER-GLOBAL')
        equal('T-18', 'moved-in:automatic', 'later_global_extraction_never_reads_it',
              (action(result), ex.seen('PJ2-LATER-GLOBAL'), ex.seen('PJ2-ANSWER-FROM-PROJECT'),
               ex.seen('PJ2-ASKED-IN-GLOBAL')), ('extract', True, False, False),
              'FAIL', tags=['regenerate', 'global-material'])
    async with world(interval=9) as ex:
        result = await moved_in('metadata', 'conv-regen', TRIGGER + ' PJ2-ASKED-IN-GLOBAL')
        equal('T-18', 'moved-in:trigger', 'the_regenerated_turn_is_extracted_into_the_project',
              (action(result), ex.seen('PJ2-ANSWER-FROM-PROJECT'), [pid for _c, pid, _t in await memory_rows()][-1:]),
              ('extract', True, ['pj2-a']), 'FAIL', tags=['regenerate', 'project-extract', 'project-save'])
    async with world(interval=9) as ex:
        await project('pj2-a')
        await sql("INSERT INTO chat_conversations (id, title) VALUES ('conv-http-regen', 'fixture')")
        first, _ = await http_turn('PJ2-HTTP-ASKED-IN-GLOBAL', conversation_id='conv-http-regen', turn_key='hk1')
        await sql("UPDATE chat_conversations SET project_id = 'pj2-a' WHERE id = 'conv-http-regen'")
        again, _ = await http_turn('PJ2-HTTP-ASKED-IN-GLOBAL', conversation_id='conv-http-regen', turn_key='hk1',
                                   is_regenerate=True)
        equal('T-18', 'moved-in:http', 'the_real_entry_writes_the_whole_turn_into_the_project',
              (first, again, await ledger('conv-http-regen')), (200, 200, [(True, 'pj2-a'), (True, 'pj2-a')]),
              'FAIL', tags=['regenerate', 'http'])
    async with world(interval=9) as ex:
        await project('pj2-a', 'conv-ab'); await project('pj2-b')
        await turn('conv-ab', 'PJ2-ASKED-IN-A', key='k1')
        await sql("UPDATE chat_conversations SET project_id = 'pj2-b' WHERE id = 'conv-ab'")
        await turn('conv-ab', 'PJ2-ASKED-IN-A', key='k1', regenerate=True, reply='PJ2-ANSWER-FROM-B')
        equal('T-18', 'project-to-project', 'whole_turn_follows_the_conversation',
              (await rows_of('conv-ab'), await split_turns()),
              (whole('PJ2-ASKED-IN-A', 'PJ2-ANSWER-FROM-B', True, 'pj2-b'), 0), 'FAIL', tags=['regenerate'])
        status, _body = await api('POST', '/admin/extract-now', json={'project_id': 'pj2-a'})
        equal('T-18', 'project-to-project', 'the_old_project_no_longer_reads_it', (status, len(ex.calls)), (200, 0),
              'FAIL', tags=['regenerate', 'project-material', 'manual'])
    async with world(interval=9) as ex:
        await project('pj2-a', 'conv-out')
        await turn('conv-out', 'PJ2-ASKED-IN-PROJECT', key='k1')
        await sql("UPDATE chat_conversations SET project_id = NULL WHERE id = 'conv-out'")
        await turn('conv-out', 'PJ2-ASKED-IN-PROJECT', key='k1', regenerate=True, reply='PJ2-ANSWER-AFTER-LEAVING')
        equal('T-18', 'moved-out', 'the_turn_stays_in_its_project',
              (await rows_of('conv-out'), await split_turns()),
              (whole('PJ2-ASKED-IN-PROJECT', 'PJ2-ANSWER-AFTER-LEAVING', True, 'pj2-a'), 0), tags=['regenerate'])
        status, _body = await api('POST', '/admin/extract-now')
        equal('T-18', 'moved-out', 'global_extraction_never_reads_it', (status, len(ex.calls)), (200, 0),
              'FAIL', tags=['regenerate', 'global-material', 'manual'])
    async with world(interval=9) as ex:
        await project('pj2-gone')
        await sql("INSERT INTO chat_conversations (id, title) VALUES ('conv-gone', 'fixture')")
        await turn('conv-gone', 'PJ2-ASKED-IN-GLOBAL', key='k1')
        await sql("UPDATE chat_conversations SET project_id = 'pj2-gone' WHERE id = 'conv-gone'")
        await sql("DELETE FROM chat_projects WHERE id = 'pj2-gone'")
        await turn('conv-gone', 'PJ2-ASKED-IN-GLOBAL', key='k1', regenerate=True, reply='PJ2-ANSWER-IN-DELETED-PROJECT')
        equal('T-18', 'deleted-project', 'whole_turn_is_written_like_any_other_turn_of_that_conversation',
              await rows_of('conv-gone'),
              whole('PJ2-ASKED-IN-GLOBAL', 'PJ2-ANSWER-IN-DELETED-PROJECT', True, 'pj2-gone'), 'FAIL', tags=['regenerate'])
    async with world(interval=9) as ex:
        await turn('tp-unverified', 'PJ2-ASKED-IN-GLOBAL', key='k1')
        await turn('tp-unverified', 'PJ2-ASKED-IN-GLOBAL', key='k1', regenerate=True, reply='PJ2-ANSWER-UNVERIFIED',
                   project='pj2-missing')
        equal('T-18', 'unverified-project', 'a_claim_that_cannot_be_verified_moves_nothing',
              await rows_of('tp-unverified'), whole('PJ2-ASKED-IN-GLOBAL', 'PJ2-ANSWER-UNVERIFIED', True, None),
              tags=['regenerate'])
    async with world(interval=9, gate=False) as ex:
        await project('pj2-a', 'conv-old')
        await turn('conv-old', 'PJ2-WRITTEN-GATE-OFF', key=None)        # a row without scope or turn
        await dbtest._upsert_config('memory_event_ledger_write_enabled', 'true')
        await turn('conv-old', 'PJ2-WRITTEN-GATE-OFF', key=None, regenerate=True, reply='PJ2-ANSWER-GATE-ON')
        report = await database.reconcile_event_ledger()
        equal('T-18', 'row-without-scope', 'a_turn_written_without_scope_keeps_none',
              (await rows_of('conv-old'), {k: v['count'] for k, v in report['unexplained'].items() if v['count']}),
              (whole('PJ2-WRITTEN-GATE-OFF', 'PJ2-ANSWER-GATE-ON', False, None), {}), tags=['regenerate'])
    for path, where, pid in (('global', {}, None), ('project', dict(project='pj2-a'), 'pj2-a')):
        async with world(interval=9) as ex:
            await project('pj2-a')
            await turn('tp-same', 'PJ2-ASKED', key='k1', **where)
            await turn('tp-same', 'PJ2-ASKED', key='k1', regenerate=True, reply='PJ2-ANSWERED-AGAIN', **where)
            equal('T-18', 'not-moved:' + path, 'the_turn_keeps_its_scope', await rows_of('tp-same'),
                  whole('PJ2-ASKED', 'PJ2-ANSWERED-AGAIN', True, pid), tags=['control'])


async def cases():
    for scenario in (t00_fixture, t01_global_material, t02_project_extracts, t03_two_projects,
                     t04_quarantine_and_unknown, t05_cadence, t06_moving_conversations, t07_manual_extraction,
                     t08_gate_off, t09_rollback_switch, t10_listing, t11_digest_and_day_page, t12_backup,
                     t13_contrast_pool, t14_static, t15_reader_contract, t15_retry_and_batch, t16_http_entry,
                     t17_search_scope, t18_regenerate_after_move):
        await scenario()


async def run():
    global app, database, config, drawer, digest, mcp_server, REAL_CLIENT
    REAL_CLIENT = httpx.AsyncClient
    admin = dbtest._validated_admin_dsn(); name = ''
    try:
        name, dsn = await dbtest._create_disposable_database(admin)
        os.environ.update(DATABASE_URL=dsn, API_KEY='', MEMORY_API_KEY='', MEMORY_ENABLED='false',
                          API_BASE_URL='http://127.0.0.1:9/mock', MEMORY_API_BASE_URL='http://127.0.0.1:9/mock')
        database = importlib.import_module('database'); config = importlib.import_module('config')
        app = importlib.import_module('main'); drawer = importlib.import_module('tool_drawer')
        digest = importlib.import_module('daily_digest'); mcp_server = importlib.import_module('mcp_server')
        dbtest.database = database
        assert database.DATABASE_URL == dsn and app.app.title == 'Kiwi-Mem'
        await database.init_tables()
        await cases()
    except Exception as exc:
        ROWS.append(dict(id='fixture/execution', arm='fixture', group='fixture', path='', check='execution',
                         status='ERROR', expected_stage_a='PASS', tags=[], failure_kind=type(exc).__name__,
                         reason=f'{type(exc).__name__}: {exc}'))
    finally:
        if database is not None:
            await database.close_pool()
        if name:
            await dbtest._drop_disposable_database(admin, name)
    counts = {s: sum(r['status'] == s for r in ROWS) for s in ('PASS', 'FAIL', 'ERROR')}
    arms = {}
    for r in ROWS:
        old = arms.setdefault(r['arm'], dict(id=r['arm'], status='PASS'))
        if r['status'] == 'ERROR' or r['status'] == 'FAIL' and old['status'] != 'ERROR':
            old['status'] = r['status']
    arm_counts = {s: sum(r['status'] == s for r in arms.values()) for s in counts}
    stage_a = sorted(r['id'] for r in ROWS if r['expected_stage_a'] == 'FAIL')
    failed = sorted(r['id'] for r in ROWS if r['status'] == 'FAIL')
    report = dict(ticket='KIWI-PROJ-02', base=BASE, counts=arm_counts, assertion_counts=counts,
                  arms=list(arms.values()), assertions=ROWS, tag_dictionary=list(TAG_DICTIONARY),
                  expected_stage_a_fail=stage_a, matches_stage_a=failed == stage_a and not counts['ERROR'],
                  disposable_database_removed=bool(name),
                  evidence='real PostgreSQL, real scope resolution and ledger; fake extraction model, '
                           'embedding and providers; no lifespan')
    for r in ROWS:
        print('ASSERT ' + json.dumps(r, ensure_ascii=True, sort_keys=True))
    print('SUMMARY ' + json.dumps(arm_counts, sort_keys=True))
    print('assertion_counts ' + json.dumps(counts, sort_keys=True))
    print('matches_stage_a ' + json.dumps(report['matches_stage_a']))
    target = os.environ.get('KIWI_PJ2_REPORT')
    if target:
        Path(target).write_text(json.dumps(report, ensure_ascii=True, indent=2) + '\n', encoding='utf-8')
    return 2 if counts['ERROR'] else 1 if counts['FAIL'] else 0


if __name__ == '__main__':
    argparse.ArgumentParser(description=__doc__).parse_args()
    raise SystemExit(asyncio.run(run()))
