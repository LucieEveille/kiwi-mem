#!/usr/bin/env python3
"""KIWI-BACKUP-01: an exported backup comes back as it was.

Disposable PostgreSQL, the real application and the real /sync/export and
/sync/import-backup routes. The embedding endpoint is a counting fake. Never
uses the ambient DATABASE_URL. No lifespan, no external network.

Every assertion has a stable ID, a baseline expectation (``expected_stage_a``:
what the assertion does on the code before this ticket) and tags that name the
production behaviour it observes. A failing assertion does not stop later ones.
The knife book (kiwi_backup_01_knives.py) reads the JSON report written to
``KIWI_BK1_REPORT``.

Contract under test:

* A memory comes back with every piece of state it had: type, dates, lock,
  emotional weight, recall counters, validity window, softening, category and
  project. Memories that were hidden stay hidden.
* Restoring is idempotent. A memory is recognised by its ``uid``; an old
  package without one is recognised by scope, title and content. The backup
  wins over the row it names and leaves every other row alone.
* References travel by name, never by a serial number: a category by its name,
  a conversation's model binding by provider name and model ID.
* The package is checked as a whole before anything is written. A malformed
  entry is skipped and named in the receipt; nothing is silently dropped and
  no restore stops half way.
* ``dry_run`` reports what a restore would do and writes nothing.
* The saved persona travels in the package; an existing, different persona in
  the target is kept unless the caller asks to replace it.
* Restore never calls the embedding endpoint; the receipt says how many
  memories still need a vector.
* Every older package still restores.
"""
import argparse
import asyncio
import contextlib
import importlib
import io
import json
import logging
import os
from pathlib import Path
import sys
import zipfile
from contextlib import ExitStack, redirect_stdout, redirect_stderr
from datetime import datetime, timezone, timedelta
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'scripts'))
import httpx
import test_kiwi_safety_sync as dbtest

BASE = '022cc31'
SECRET = 'BK1-SECRET-SENTINEL-0123456789'
PROVIDER_KEY = 'BK1-PROVIDER-KEY-SENTINEL-abcdef'
BODY = 'BK1-BODY-SENTINEL'
# What an assertion observes. The knife book builds its allowed sets from these.
TAG_DICTIONARY = (
    'format',        # what /sync/export writes into the package
    'state',         # a memory's state columns survive the round trip
    'identity',      # uid, idempotence, backup-wins
    'category',      # categories travel by name
    'binding',       # a conversation's provider model binding travels by name
    'persona',       # the saved system prompt
    'config',        # which configuration keys are written
    'entries',       # malformed entries are skipped and named
    'preflight',     # whole-package rejection before any write
    'preview',       # dry_run
    'embedding',     # restore does not call the embedding endpoint
    'legacy',        # packages made before this ticket
    'rerun',         # a failed restore can be repeated safely
    'schema',        # the uid column
    'receipt',       # the shape of the answer
    'control',       # must hold before and after; never a promise of this ticket
)
TABLES = ('conversations', 'chat_messages', 'chat_conversations', 'chat_projects', 'memories',
          'memory_categories', 'gateway_config', 'provider_models', 'providers', 'session_source_rev',
          'memory_extraction_state', 'session_tombstones', 'turn_tombstones', 'message_tombstones')
T0 = datetime(2026, 9, 1, 8, 0, 0, tzinfo=timezone.utc)
ROWS = []
app = database = config = None
EMBED_CALLS = []


def equal(group, path, name, actual, expected, stage='PASS', tags=()):
    ident = f'{group}/{path}/{name}'
    if any(r['id'] == ident for r in ROWS):
        raise RuntimeError('duplicate assertion ID: ' + ident)
    if not tags or not set(tags) <= set(TAG_DICTIONARY):
        raise RuntimeError('assertion needs tags from the dictionary: ' + ident)
    if 'control' in tags and stage != 'PASS':
        raise RuntimeError('a control holds before and after this ticket: ' + ident)
    try:
        assert actual == expected, f'actual={actual!r}; expected={expected!r}'
    except AssertionError as exc:
        status, reason = 'FAIL', str(exc)[:600]
    else:
        status, reason = 'PASS', 'assertion reached'
    ROWS.append(dict(id=ident, arm=f'{group}/{path}', group=group, path=path, check=name,
                     status=status, expected_stage_a=stage, reason=reason, tags=sorted(tags),
                     failure_kind='AssertionError' if status == 'FAIL' else None))


async def sql(query, *args):
    pool = await database.get_pool()
    async with pool.acquire() as conn:
        return await conn.fetch(query, *args)


async def val(query, *args):
    rows = await sql(query, *args)
    return rows[0][0] if rows else None


async def fake_embedding(*args, **kwargs):
    EMBED_CALLS.append(1)
    return None


async def fake_embedding_batch(texts, *args, **kwargs):
    EMBED_CALLS.append(len(texts))
    return [None] * len(texts)


@contextlib.asynccontextmanager
async def world(clean=True):
    """One isolated scenario: empty tables, memory system on, counting embedding fake."""
    if clean:
        await sql('TRUNCATE ' + ', '.join(TABLES) + ' RESTART IDENTITY CASCADE')
        await dbtest._upsert_config('memory_enabled', 'true')
    logs = io.StringIO()
    with ExitStack() as stack:
        stack.enter_context(redirect_stdout(logs)); stack.enter_context(redirect_stderr(logs))
        for logger in (logging.getLogger(), logging.getLogger('httpx')):
            handler = logging.StreamHandler(logs); logger.addHandler(handler)
            stack.callback(logger.removeHandler, handler)
        for obj, name, value in [(database, 'get_embedding', fake_embedding),
                                 (database, 'get_embeddings_batch', fake_embedding_batch)]:
            stack.enter_context(patch.object(obj, name, value))
        if hasattr(app, 'get_embedding'):
            stack.enter_context(patch.object(app, 'get_embedding', fake_embedding))
        yield logs


async def wipe():
    """Empty the target the way a fresh instance is empty; keeps the memory system on."""
    await sql('TRUNCATE ' + ', '.join(TABLES) + ' RESTART IDENTITY CASCADE')
    await dbtest._upsert_config('memory_enabled', 'true')


def asgi():
    return REAL_CLIENT(transport=httpx.ASGITransport(app=app.app), base_url='http://localhost')


async def export_package():
    async with asgi() as client:
        response = await client.get('/sync/export')
    members = {}
    with zipfile.ZipFile(io.BytesIO(response.content)) as pack:
        for name in pack.namelist():
            members[name] = json.loads(pack.read(name))
    return response.content, members


def pack(members):
    """Build a package from parsed members; a bytes value is written as it is."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as archive:
        for name, value in members.items():
            archive.writestr(name, value if isinstance(value, (bytes, str)) else json.dumps(value, ensure_ascii=False))
    return buf.getvalue()


def manifest_for(members, **override):
    """A manifest that matches the members, the way the exporter writes it."""
    counted = ('conversations.json', 'projects.json', 'memories.json', 'memory_categories.json',
               'config.json', 'settings.json')
    contents = {name: len(members[name]) for name in counted if name in members}
    if 'system_prompt.json' in members:
        contents['system_prompt.json'] = 1
    manifest = dict(manifest_version=1, exported_at=T0.isoformat(), app_version='fixture',
                    contents=contents, config_database_keys=[])
    manifest.update(override)
    return manifest


async def restore(blob, **params):
    async with asgi() as client:
        response = await client.post('/sync/import-backup', params=params,
                                     files={'file': ('backup.zip', blob, 'application/zip')})
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, {}


def dig(body, *path, default=None):
    for key in path:
        if not isinstance(body, dict) or key not in body:
            return default
        body = body[key]
    return body


def rejected(body, kind):
    """(index or id, code) of every skipped entry of one kind, in receipt order."""
    rows = dig(body, 'rejected_details', default=[])
    return [(r.get('index', r.get('id')), r.get('code')) for r in rows
            if isinstance(r, dict) and r.get('type') == kind] if isinstance(rows, list) else []


STATE_COLUMNS = ('content', 'title', 'importance', 'memory_type', 'source', 'source_session', 'project_id',
                 'created_at', 'last_accessed', 'is_permanent', 'lock_source', 'emotional_weight',
                 'access_count', 'access_query_hashes', 'valid_from', 'valid_until', 'softened_at',
                 'resolution', 'dream_processed_at')


async def memory_states(*columns):
    """{title: {column: value}} for the given columns plus the category name; uid read schema-agnostically."""
    rows = await sql("""SELECT to_jsonb(m.*) AS j, c.name AS category FROM memories m
                        LEFT JOIN memory_categories c ON c.id = m.category_id ORDER BY m.id""")
    out = {}
    for row in rows:
        data = json.loads(row['j'])
        picked = {k: data.get(k) for k in (columns or STATE_COLUMNS)}
        picked['category'] = row['category']
        out.setdefault(data['title'], []).append(picked)
    return out


async def one_state(title, *columns):
    found = (await memory_states(*columns)).get(title, [])
    return found[0] if len(found) == 1 else ('rows', len(found))


async def counts(*tables):
    return {t: await val(f'SELECT COUNT(*) FROM {t}') for t in (tables or TABLES)}


async def visible_titles():
    async with asgi() as client:
        response = await client.get('/debug/memories', params={'limit': 200})
    body = response.json()
    return sorted(m.get('title') for m in body.get('memories', [])) if isinstance(body, dict) else body


async def seed_memory(title, **cols):
    base = dict(content=f'{title} {BODY}', title=title, importance=7, source='user_explicit',
                source_session='manual', created_at=T0, last_accessed=T0 + timedelta(days=3), valid_from=T0)
    base.update(cols)
    names = list(base)
    marks = ', '.join(f'${i + 1}' + ('::jsonb' if n == 'access_query_hashes' else '') for i, n in enumerate(names))
    return await val(f"INSERT INTO memories ({', '.join(names)}) VALUES ({marks}) RETURNING id", *base.values())


async def seed_category(name, **cols):
    return await val('INSERT INTO memory_categories (name, color, icon, sort_order) VALUES ($1, $2, $3, $4) RETURNING id',
                     name, cols.get('color', '#112233'), cols.get('icon', 'K'), cols.get('sort_order', 4))


async def seed_provider(name, model_id, key=PROVIDER_KEY):
    pid = await val('INSERT INTO providers (name, api_base_url, api_key) VALUES ($1, $2, $3) RETURNING id',
                    name, 'https://relay.example/v1', key)
    return await val('INSERT INTO provider_models (provider_id, model_id, display_name) VALUES ($1, $2, $2) RETURNING id',
                     pid, model_id)


async def seed_conversation(cid, *, title='bk1 conversation', model='', provider_model_id=None, project_id=None,
                            messages=(('m1', 'user', 'hello'),)):
    await sql("""INSERT INTO chat_conversations (id, title, model, provider_model_id, project_id, created_at, updated_at)
                 VALUES ($1, $2, $3, $4, $5, $6, $6)""", cid, title, model, provider_model_id, project_id, T0)
    for index, (mid, role, text) in enumerate(messages):
        await sql("""INSERT INTO chat_messages (id, conversation_id, role, content, time, sort_order)
                     VALUES ($1, $2, $3, $4, $5, $6)""", f'{cid}-{mid}', cid, role, text, T0 + timedelta(minutes=index), index)


async def conversation(cid):
    row = await sql("""SELECT c.title, c.model, pm.model_id AS bound,
                              (SELECT array_agg(m.content ORDER BY m.sort_order) FROM chat_messages m
                               WHERE m.conversation_id = c.id) AS messages
                       FROM chat_conversations c LEFT JOIN provider_models pm ON pm.id = c.provider_model_id
                       WHERE c.id = $1""", cid)
    return (row[0]['title'], row[0]['model'], row[0]['bound'], list(row[0]['messages'] or [])) if row else None


async def seed_everything():
    """The full fixture used by the round-trip groups. Returns the category IDs."""
    cat_a = await seed_category('BK1-cat-a', color='#aa0000', icon='A', sort_order=3)
    await seed_category('BK1-cat-b')
    await seed_memory('BK1-plain')
    await seed_memory('BK1-locked', is_permanent=True, lock_source='manual')
    await seed_memory('BK1-recalled', is_permanent=True, lock_source='auto', access_count=9,
                      access_query_hashes='["h1", "h2", "h3"]', last_accessed=T0 + timedelta(days=40))
    await seed_memory('BK1-dream-deleted', memory_type='dream_deleted', dream_processed_at=T0 + timedelta(days=20))
    await seed_memory('BK1-digested', memory_type='digested')
    await seed_memory('BK1-digest', memory_type='daily_digest', source='ai_digest')
    await seed_memory('BK1-expired', valid_until=T0 + timedelta(days=10), emotional_weight=8)
    await seed_memory('BK1-softened', resolution=0.4, softened_at=T0 + timedelta(days=30))
    await seed_memory('BK1-categorised', category_id=cat_a)
    await seed_memory('BK1-project', project_id='bk1-proj', source='ai_extracted', source_session='bk1-conv-p')
    await sql("INSERT INTO chat_projects (id, name, instructions, created_at, updated_at) VALUES ('bk1-proj', 'BK1 project', 'BK1 instructions', $1, $1)", T0)
    bound = await seed_provider('BK1-provider', 'bk1/model-x')
    await seed_conversation('bk1-conv-bound', title='BK1 bound', model='bk1/model-x', provider_model_id=bound,
                            messages=(('m1', 'user', 'bound hello'), ('m2', 'assistant', 'bound reply')))
    await seed_conversation('bk1-conv-plain', title='BK1 plain')
    await seed_conversation('bk1-conv-p', title='BK1 in project', project_id='bk1-proj')
    async with asgi() as client:
        await client.put('/admin/system-prompt', json={'content': 'BK1-PERSONA you are a kiwi'})
        await client.put('/admin/config/max_inject', json={'value': '23'})
        await client.put('/admin/config/user_profile', json={'value': 'BK1 profile'})
        await client.put('/admin/config/prompt_memory_extract', json={'value': ''})
        await client.put('/admin/config/search_api_key', json={'value': SECRET})
        await client.put('/sync/settings', json={'user_nickname': 'BK1 nick'})
    return cat_a


LEGACY_KEYS = {'id', 'content', 'importance', 'title', 'memory_type', 'source', 'category_id', 'created_at', 'project_id'}
STATE_KEYS = {'uid', 'source_session', 'last_accessed', 'is_permanent', 'lock_source', 'emotional_weight',
              'access_count', 'access_query_hashes', 'valid_from', 'valid_until', 'softened_at', 'resolution',
              'dream_processed_at'}


async def t00_fixture():
    async with world():
        EMBED_CALLS.clear()
        await database.save_memory('BK1 control memory', title='BK1-control')
        equal('T-00', 'fixture', 'embedding_fake_is_reached_by_ordinary_saves', len(EMBED_CALLS) >= 1, True,
              tags=['control', 'embedding'])
        equal('T-00', 'fixture', 'application_identity', app.app.title, 'Kiwi-Mem', tags=['control'])
        status, body = await restore(pack({'memories.json': [{'content': 'BK1 minimal', 'title': 'BK1-minimal'}]}))
        equal('T-00', 'fixture', 'minimal_package_restores', (status, sorted(await memory_states('content'))),
              (200, ['BK1-control', 'BK1-minimal']), tags=['control'])


async def t01_export_format():
    async with world():
        await seed_everything()
        blob, members = await export_package()
        manifest = members.get('manifest.json', {})
        equal('T-01', 'manifest', 'present_with_version_one', manifest.get('manifest_version'), 1, 'FAIL', tags=['format'])
        counted = {name: (1 if name == 'system_prompt.json' else len(members[name])) for name in members
                   if name not in ('manifest.json', 'backup_meta.json')}
        equal('T-01', 'manifest', 'contents_count_every_data_member', manifest.get('contents'), counted, 'FAIL',
              tags=['format'])
        equal('T-01', 'manifest', 'lists_keys_stored_in_the_database', manifest.get('config_database_keys'),
              sorted(['max_inject', 'memory_enabled', 'prompt_memory_extract', 'search_api_key', 'user_nickname',
                      'user_profile']), 'FAIL', tags=['format', 'config'])
        equal('T-01', 'legacy', 'six_members_still_present',
              {'conversations.json', 'projects.json', 'memories.json', 'backup_meta.json', 'config.json',
               'settings.json'} <= set(members), True, tags=['control', 'format'])
        equal('T-01', 'legacy', 'secret_metadata_untouched', members.get('backup_meta.json'),
              {'format_version': 2, 'secrets_configured': ['search_api_key']}, tags=['control', 'format'])
        memory_keys = set(members['memories.json'][0])
        equal('T-01', 'memories', 'nine_legacy_keys_kept', LEGACY_KEYS <= memory_keys, True, tags=['control', 'format'])
        equal('T-01', 'memories', 'every_state_key_exported', sorted(STATE_KEYS - memory_keys), [], 'FAIL',
              tags=['format', 'state'])
        recalled = next(m for m in members['memories.json'] if m['title'] == 'BK1-recalled')
        equal('T-01', 'memories', 'recall_hashes_exported_as_a_list', recalled.get('access_query_hashes'),
              ['h1', 'h2', 'h3'], 'FAIL', tags=['format', 'state'])
        equal('T-01', 'categories', 'exported_by_name',
              sorted((c.get('name'), c.get('color'), c.get('icon'), c.get('sort_order'))
                     for c in members.get('memory_categories.json', [])),
              [('BK1-cat-a', '#aa0000', 'A', 3), ('BK1-cat-b', '#112233', 'K', 4)], 'FAIL', tags=['format', 'category'])
        equal('T-01', 'persona', 'saved_persona_exported', members.get('system_prompt.json'),
              {'content': 'BK1-PERSONA you are a kiwi'}, 'FAIL', tags=['format', 'persona'])
        refs = {c['id']: c.get('provider_model', 'absent') for c in members['conversations.json']}
        equal('T-01', 'binding', 'conversation_names_its_model', refs,
              {'bk1-conv-bound': {'provider_name': 'BK1-provider', 'model_id': 'bk1/model-x'},
               'bk1-conv-plain': None, 'bk1-conv-p': None}, 'FAIL', tags=['format', 'binding'])
        raw = blob.decode('latin-1')
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            raw = ''.join(archive.read(n).decode('utf-8') for n in archive.namelist())
        equal('T-01', 'secrets', 'no_secret_value_in_any_member', (SECRET in raw, PROVIDER_KEY in raw), (False, False),
              tags=['control', 'format'])
    async with world():
        await seed_memory('BK1-plain')
        _blob, members = await export_package()
        equal('T-01', 'persona', 'no_member_without_a_saved_persona',
              ('system_prompt.json' in members,
               'system_prompt.json' in members.get('manifest.json', {}).get('contents', {})), (False, False),
              tags=['control', 'persona'])


async def t02_round_trip():
    async with world():
        await seed_everything()
        before = await memory_states()
        uids = {t: s[0].get('uid') for t, s in (await memory_states('uid')).items()}
        visible = await visible_titles()
        chats = {c: await conversation(c) for c in ('bk1-conv-bound', 'bk1-conv-plain', 'bk1-conv-p')}
        blob, _members = await export_package()
        await wipe()
        EMBED_CALLS.clear()
        status, body = await restore(blob)
        after = await memory_states()
        equal('T-02', 'empty', 'restore_answers_ok', (status, body.get('status')), (200, 'ok'), tags=['control'])
        for title, stage in (('BK1-plain', 'FAIL'), ('BK1-locked', 'FAIL'), ('BK1-recalled', 'FAIL'),
                             ('BK1-dream-deleted', 'FAIL'), ('BK1-digested', 'FAIL'), ('BK1-digest', 'FAIL'),
                             ('BK1-expired', 'FAIL'), ('BK1-softened', 'FAIL'), ('BK1-categorised', 'FAIL'),
                             ('BK1-project', 'FAIL')):
            equal('T-02', 'state:' + title[4:], 'row_is_identical', after.get(title), before[title], stage,
                  tags=['state'] + (['category'] if title == 'BK1-categorised' else []))
        equal('T-02', 'state', 'body_title_importance_source_survive',
              {t: (s[0]['content'], s[0]['importance'], s[0]['source']) for t, s in after.items() if t != 'BK1-categorised'},
              {t: (s[0]['content'], s[0]['importance'], s[0]['source']) for t, s in before.items() if t != 'BK1-categorised'},
              tags=['control', 'state'])
        equal('T-02', 'state', 'project_memory_keeps_its_project', dig(after, 'BK1-project', default=[{}])[0].get('project_id'),
              'bk1-proj', tags=['control', 'state'])
        equal('T-02', 'state', 'hidden_memories_stay_hidden', await visible_titles(), visible, 'FAIL', tags=['state'])
        equal('T-02', 'identity', 'uid_survives', {t: s[0].get('uid') for t, s in (await memory_states('uid')).items()},
              uids, 'FAIL', tags=['identity'])
        equal('T-02', 'identity', 'uids_are_present', all(isinstance(u, str) and len(u) >= 8 for u in uids.values()), True,
              'FAIL', tags=['identity', 'schema'])
        equal('T-02', 'category', 'categories_restored_by_name',
              [(r['name'], r['color'], r['icon'], r['sort_order']) for r in
               await sql('SELECT name, color, icon, sort_order FROM memory_categories ORDER BY name')],
              [('BK1-cat-a', '#aa0000', 'A', 3), ('BK1-cat-b', '#112233', 'K', 4)], 'FAIL', tags=['category'])
        equal('T-02', 'binding', 'bound_conversation_is_not_lost', await conversation('bk1-conv-bound'),
              ('BK1 bound', 'bk1/model-x', None, ['bound hello', 'bound reply']), 'FAIL', tags=['binding'])
        equal('T-02', 'binding', 'unbinding_is_reported', dig(body, 'notes', 'conversations_model_unbound'), 1, 'FAIL',
              tags=['binding', 'receipt'])
        equal('T-02', 'chat', 'other_conversations_identical',
              {c: await conversation(c) for c in ('bk1-conv-plain', 'bk1-conv-p')},
              {c: chats[c] for c in ('bk1-conv-plain', 'bk1-conv-p')}, tags=['control'])
        equal('T-02', 'chat', 'project_identical',
              [tuple(r) for r in await sql('SELECT id, name, instructions FROM chat_projects')],
              [('bk1-proj', 'BK1 project', 'BK1 instructions')], tags=['control'])
        equal('T-02', 'persona', 'persona_comes_back',
              (await val("SELECT value FROM gateway_config WHERE key = 'system_prompt'"), dig(body, 'counts', 'system_prompt')),
              ('BK1-PERSONA you are a kiwi', 'restored'), 'FAIL', tags=['persona'])
        stored = {r['key']: r['value'] for r in await sql("SELECT key, value FROM gateway_config WHERE key <> 'system_prompt'")}
        equal('T-02', 'config', 'keys_the_user_set_come_back',
              (stored.get('max_inject'), stored.get('user_profile'), stored.get('user_nickname')),
              ('23', 'BK1 profile', 'BK1 nick'), tags=['control', 'config'])
        equal('T-02', 'config', 'defaults_are_not_frozen_into_the_database', sorted(stored),
              ['max_inject', 'memory_enabled', 'prompt_memory_extract', 'user_nickname', 'user_profile'], 'FAIL',
              tags=['config'])
        equal('T-02', 'config', 'a_cleared_key_comes_back_cleared', stored.get('prompt_memory_extract', 'absent'), '',
              'FAIL', tags=['config'])
        equal('T-02', 'config', 'secret_is_asked_for_not_restored',
              (stored.get('search_api_key', 'absent'), body.get('secrets_requiring_input')), ('absent', ['search_api_key']),
              tags=['control', 'config'])
        equal('T-02', 'embedding', 'restore_never_calls_the_embedding_endpoint', len(EMBED_CALLS), 0, 'FAIL',
              tags=['embedding'])
        # Seven of the ten are searchable (not deleted, digested or expired) and none has a vector yet.
        equal('T-02', 'embedding', 'receipt_counts_memories_without_a_vector',
              (dig(body, 'notes', 'memories_awaiting_embedding'), body.get('embedding_rebuild_suggested')), (7, True),
              'FAIL', tags=['embedding', 'receipt'])
        equal('T-02', 'receipt', 'legacy_counters_keep_their_meaning',
              (body.get('conversations'), body.get('messages'), body.get('projects'), body.get('memories'),
               body.get('failed_conversations')), (3, 4, 1, 10, 0), 'FAIL', tags=['receipt', 'binding'])
        equal('T-02', 'receipt', 'detailed_counts',
              (dig(body, 'counts', 'memories'), dig(body, 'counts', 'categories'), dig(body, 'package', 'format')),
              ({'created': 10, 'updated': 0, 'unchanged': 0, 'duplicate': 0, 'rejected': 0, 'failed': 0},
               {'created': 2, 'updated': 0, 'unchanged': 0, 'rejected': 0}, 'manifest'), 'FAIL', tags=['receipt'])


async def t03_idempotent():
    async with world():
        await seed_everything()
        blob, _members = await export_package()
        await wipe()
        await restore(blob)
        once = (await counts('memories', 'memory_categories', 'chat_conversations', 'chat_messages', 'chat_projects'),
                await memory_states())
        status, body = await restore(blob)
        twice = (await counts('memories', 'memory_categories', 'chat_conversations', 'chat_messages', 'chat_projects'),
                 await memory_states())
        equal('T-03', 'twice', 'nothing_is_duplicated', twice[0], once[0], 'FAIL', tags=['identity'])
        equal('T-03', 'twice', 'every_memory_unchanged', twice[1], once[1], 'FAIL', tags=['identity'])
        equal('T-03', 'twice', 'chat_tables_do_not_grow',
              {k: twice[0][k] for k in ('chat_conversations', 'chat_messages', 'chat_projects')},
              {'chat_conversations': 3, 'chat_messages': 4, 'chat_projects': 1}, 'FAIL', tags=['binding'])
        equal('T-03', 'twice', 'receipt_says_nothing_changed',
              (status, dig(body, 'counts', 'memories'), dig(body, 'counts', 'categories', 'unchanged'),
               dig(body, 'counts', 'conversations', 'unchanged'), dig(body, 'counts', 'projects', 'unchanged')),
              (200, {'created': 0, 'updated': 0, 'unchanged': 10, 'duplicate': 0, 'rejected': 0, 'failed': 0}, 2, 3, 1),
              'FAIL', tags=['identity', 'receipt'])
        equal('T-03', 'twice', 'configuration_reported_unchanged', dig(body, 'counts', 'config'),
              {'written': 0, 'unchanged': 5, 'rejected': 0}, 'FAIL', tags=['config', 'receipt'])
    async with world():
        # The restore on the same database the package came from: same rows, recognised by uid.
        await seed_everything()
        blob, _members = await export_package()
        before = await memory_states()
        # The self-check the upgrade notes tell an operator to run: preview a fresh export against its own database.
        status, preview = await restore(blob, dry_run='true')
        equal('T-03', 'same-database', 'preview_of_a_fresh_export_has_nothing_to_do',
              (status, dig(preview, 'status'), dig(preview, 'counts', 'memories'), dig(preview, 'rejected_details'),
               dig(preview, 'counts', 'conversations', 'unchanged'), dig(preview, 'counts', 'config', 'written')),
              (200, 'preview', {'created': 0, 'updated': 0, 'unchanged': 10, 'duplicate': 0, 'rejected': 0, 'failed': 0},
               [], 3, 0), 'FAIL', tags=['identity', 'preview', 'receipt'])
        status, body = await restore(blob)
        equal('T-03', 'same-database', 'no_second_copy', (status, await val('SELECT COUNT(*) FROM memories'),
                                                         await memory_states()), (200, 10, before), 'FAIL',
              tags=['identity'])


async def t04_backup_wins():
    async with world():
        await seed_everything()
        await sql("""UPDATE memories SET embedding = '[0.5, 0.5]', embedding_profile = 'p', embedding_model = 'm',
                     embedding_dim = 2, embedding_source_hash = 'h' WHERE title IN ('BK1-plain', 'BK1-locked')""")
        blob, _members = await export_package()
        before = await memory_states()
        # What happened after the backup was taken.
        await sql("UPDATE memories SET content = 'BK1 edited after the backup' WHERE title = 'BK1-plain'")
        await sql("UPDATE memories SET is_permanent = FALSE, lock_source = NULL WHERE title = 'BK1-locked'")
        await sql("UPDATE memories SET memory_type = 'fragment' WHERE title = 'BK1-dream-deleted'")
        await sql("DELETE FROM memories WHERE title = 'BK1-softened'")
        await seed_memory('BK1-newer', content='BK1 written after the backup')
        await sql("UPDATE chat_conversations SET title = 'BK1 retitled' WHERE id = 'bk1-conv-plain'")
        await sql("""INSERT INTO chat_messages (id, conversation_id, role, content, time, sort_order)
                     VALUES ('bk1-conv-plain-new', 'bk1-conv-plain', 'user', 'said after the backup', $1, 9)""", T0)
        async with asgi() as client:
            await client.delete('/sync/conversations/bk1-conv-p')
        status, preview = await restore(blob, dry_run='true')
        status, body = await restore(blob)
        after = await memory_states()
        equal('T-04', 'memory', 'edited_memory_goes_back_and_stays_one_row', after.get('BK1-plain'), before['BK1-plain'],
              'FAIL', tags=['identity'])
        equal('T-04', 'memory', 'changed_state_goes_back',
              (after.get('BK1-locked'), after.get('BK1-dream-deleted')), (before['BK1-locked'], before['BK1-dream-deleted']),
              'FAIL', tags=['identity', 'state'])
        equal('T-04', 'memory', 'deleted_memory_comes_back', after.get('BK1-softened'), before['BK1-softened'], 'FAIL',
              tags=['identity', 'state'])
        equal('T-04', 'memory', 'row_not_in_the_backup_is_left_alone',
              [s['content'] for s in after.get('BK1-newer', [])], ['BK1 written after the backup'],
              tags=['control', 'identity'])
        equal('T-04', 'memory', 'total_is_backup_plus_newer', await val('SELECT COUNT(*) FROM memories'), 11, 'FAIL',
              tags=['identity'])
        vectors = {}
        for row in await sql("SELECT title, embedding, embedding_source_hash FROM memories "
                             "WHERE title IN ('BK1-plain', 'BK1-locked') ORDER BY id"):
            vectors.setdefault(row['title'], []).append((row['embedding'], row['embedding_source_hash']))
        equal('T-04', 'embedding', 'vector_of_rewritten_text_is_cleared', vectors.get('BK1-plain'), [(None, None)],
              'FAIL', tags=['embedding', 'identity'])
        equal('T-04', 'embedding', 'vector_of_unchanged_text_is_kept', vectors.get('BK1-locked'), [('[0.5, 0.5]', 'h')],
              'FAIL', tags=['embedding', 'identity'])
        equal('T-04', 'chat', 'conversation_goes_back_to_the_backup', await conversation('bk1-conv-plain'),
              ('BK1 plain', '', None, ['hello']), tags=['control'])
        equal('T-04', 'chat', 'deleted_conversation_comes_back', await conversation('bk1-conv-p'),
              ('BK1 in project', '', None, ['hello']), tags=['control'])
        wanted = {'created': 1, 'updated': 3, 'unchanged': 6, 'duplicate': 0, 'rejected': 0, 'failed': 0}
        equal('T-04', 'receipt', 'counts_say_what_was_overwritten',
              (status, dig(body, 'counts', 'memories')), (200, wanted), 'FAIL', tags=['receipt', 'identity'])
        equal('T-04', 'receipt', 'overwritten_conversations_and_dropped_messages',
              (dig(body, 'counts', 'conversations', 'overwritten'), dig(body, 'counts', 'conversations', 'messages_dropped'),
               dig(body, 'counts', 'conversations', 'revived'), dig(body, 'counts', 'conversations', 'unchanged')),
              (1, 1, 1, 1), 'FAIL', tags=['receipt'])
        equal('T-04', 'preview', 'preview_told_the_same_numbers',
              (dig(preview, 'counts', 'memories'), dig(preview, 'counts', 'conversations')),
              (wanted, dig(body, 'counts', 'conversations', default='absent')), 'FAIL', tags=['preview'])


async def t05_categories():
    async with world():
        # The number 1 means a different category in the target.
        await seed_memory('BK1-categorised', category_id=await seed_category('BK1-cat-a'))
        blob, _members = await export_package()
        await wipe()
        other = await seed_category('BK1-someone-else')
        status, body = await restore(blob)
        equal('T-05', 'collision', 'memory_follows_the_name_not_the_number',
              (status, other, dig(await one_state('BK1-categorised', 'title'), 'category')), (200, 1, 'BK1-cat-a'), 'FAIL',
              tags=['category'])
    async with world():
        await seed_category('BK1-filler')
        await seed_memory('BK1-categorised', category_id=await seed_category('BK1-cat-a', color='#aa0000'))
        blob, _members = await export_package()
        await wipe()
        await seed_category('BK1-cat-a', color='#000000')
        status, body = await restore(blob)
        equal('T-05', 'same-name', 'existing_category_is_reused',
              (status, dig(await one_state('BK1-categorised', 'title'), 'category'),
               [(r['name'], r['color']) for r in await sql('SELECT name, color FROM memory_categories ORDER BY name')]),
              (200, 'BK1-cat-a', [('BK1-cat-a', '#aa0000'), ('BK1-filler', '#112233')]), 'FAIL', tags=['category'])
        equal('T-05', 'same-name', 'receipt_counts_the_category_as_updated',
              dig(body, 'counts', 'categories'), {'created': 1, 'updated': 1, 'unchanged': 0, 'rejected': 0}, 'FAIL',
              tags=['category', 'receipt'])
    old = [{'content': 'BK1 old categorised', 'title': 'BK1-old-cat', 'category_id': 7},
           {'content': 'BK1 old plain', 'title': 'BK1-old-plain'}]
    async with world():
        status, body = await restore(pack({'memories.json': old}))
        equal('T-05', 'legacy-missing', 'memory_is_kept_without_a_category',
              (status, {t: s[0]['category'] for t, s in (await memory_states('title')).items()}),
              (200, {'BK1-old-cat': None, 'BK1-old-plain': None}), 'FAIL', tags=['category', 'legacy'])
        equal('T-05', 'legacy-missing', 'receipt_notes_the_lost_category',
              dig(body, 'notes', 'memories_without_category'), 1, 'FAIL', tags=['category', 'receipt'])
    async with world():
        for index in range(7):
            await seed_category(f'BK1-cat-{index}')
        status, body = await restore(pack({'memories.json': old}))
        equal('T-05', 'legacy-present', 'old_package_keeps_using_the_number',
              (status, dig(await one_state('BK1-old-cat', 'title'), 'category'),
               dig(body, 'notes', 'memories_without_category', default=0)), (200, 'BK1-cat-6', 0),
              tags=['control', 'category', 'legacy'])
    async with world():
        members = {'memories.json': [{'content': 'BK1 dangling', 'title': 'BK1-dangling', 'category_id': 5,
                                      'uid': 'bk1-uid-dangling'}],
                   'memory_categories.json': [{'id': 2, 'name': 'BK1-cat-two'}]}
        members['manifest.json'] = manifest_for(members)
        for index in range(5):
            await seed_category(f'BK1-target-{index}')
        status, body = await restore(pack(members))
        equal('T-05', 'dangling', 'number_absent_from_the_package_is_never_looked_up_in_the_target',
              (status, dig(await one_state('BK1-dangling', 'title'), 'category'),
               dig(body, 'notes', 'memories_without_category')), (200, None, 1), 'FAIL', tags=['category'])
    async with world():
        members = {'memories.json': [{'content': 'BK1 kept', 'title': 'BK1-kept', 'category_id': 2, 'uid': 'bk1-uid-kept'}],
                   'memory_categories.json': [{'id': 2, 'name': 'BK1-good'}, 'text', {'id': 3}, {'id': 4, 'name': '  '},
                                              {'id': True, 'name': 'BK1-bool'}]}
        members['manifest.json'] = manifest_for(members)
        status, body = await restore(pack(members))
        equal('T-05', 'bad-category', 'malformed_categories_are_named',
              (status, rejected(body, 'category'),
               [r['name'] for r in await sql('SELECT name FROM memory_categories ORDER BY name')],
               dig(await one_state('BK1-kept', 'title'), 'category')),
              (200, [(1, 'invalid_item'), (2, 'invalid_name'), (3, 'invalid_name'), (4, 'invalid_id')], ['BK1-good'],
               'BK1-good'), 'FAIL', tags=['category', 'entries'])


async def t06_model_binding():
    async with world():
        bound = await seed_provider('BK1-provider', 'bk1/model-x')
        await seed_conversation('bk1-conv-bound', model='bk1/model-x', provider_model_id=bound)
        blob, _members = await export_package()
        await wipe()
        await seed_provider('BK1-other-provider', 'bk1/other-model')
        status, body = await restore(blob)
        equal('T-06', 'collision', 'never_bound_to_another_model',
              (status, await conversation('bk1-conv-bound')), (200, ('bk1 conversation', 'bk1/model-x', None, ['hello'])),
              'FAIL', tags=['binding'])
    async with world():
        bound = await seed_provider('BK1-provider', 'bk1/model-x')
        await seed_conversation('bk1-conv-bound', model='bk1/model-x', provider_model_id=bound)
        blob, _members = await export_package()
        await wipe()
        await seed_provider('BK1-filler-provider', 'bk1/filler')
        await seed_provider('BK1-provider', 'bk1/model-x')
        status, body = await restore(blob)
        equal('T-06', 'same-name', 'bound_to_the_model_of_the_same_name',
              (status, await conversation('bk1-conv-bound'),
               await val("SELECT provider_model_id FROM chat_conversations WHERE id = 'bk1-conv-bound'"),
               dig(body, 'notes', 'conversations_model_unbound')),
              (200, ('bk1 conversation', 'bk1/model-x', 'bk1/model-x', ['hello']), 2, 0), 'FAIL', tags=['binding'])
    async with world():
        bound = await seed_provider('BK1-provider', 'bk1/model-x')
        await seed_conversation('bk1-conv-bound', model='bk1/model-x', provider_model_id=bound)
        blob, _members = await export_package()
        await wipe()
        await seed_provider('BK1-provider', 'bk1/model-x')
        await seed_provider('BK1-provider', 'bk1/model-x')
        status, body = await restore(blob)
        equal('T-06', 'ambiguous', 'two_providers_of_one_name_bind_nothing',
              (status, await conversation('bk1-conv-bound'), dig(body, 'notes', 'conversations_model_unbound')),
              (200, ('bk1 conversation', 'bk1/model-x', None, ['hello']), 1), 'FAIL', tags=['binding'])
    old = {'conversations.json': [{'id': 'bk1-old', 'title': 'BK1 old', 'model': 'bk1/model-x', 'provider_model_id': 1,
                                   'messages': [{'id': 'bk1-old-m1', 'role': 'user', 'content': 'old hello'}]}]}
    async with world():
        await seed_provider('BK1-provider', 'bk1/model-x')
        status, body = await restore(pack(old))
        equal('T-06', 'legacy-match', 'number_kept_when_the_model_name_agrees',
              (status, await conversation('bk1-old')), (200, ('BK1 old', 'bk1/model-x', 'bk1/model-x', ['old hello'])),
              tags=['control', 'binding', 'legacy'])
    async with world():
        await seed_provider('BK1-provider', 'bk1/another')
        status, body = await restore(pack(old))
        equal('T-06', 'legacy-mismatch', 'number_dropped_when_the_model_name_differs',
              (status, await conversation('bk1-old')), (200, ('BK1 old', 'bk1/model-x', None, ['old hello'])), 'FAIL',
              tags=['binding', 'legacy'])
    async with world():
        status, body = await restore(pack(old))
        equal('T-06', 'legacy-absent', 'conversation_restored_without_the_binding',
              (status, await conversation('bk1-old'), body.get('failed_conversations'), body.get('conversations')),
              (200, ('BK1 old', 'bk1/model-x', None, ['old hello']), 0, 1), 'FAIL', tags=['binding', 'legacy'])


async def t07_persona_and_config():
    package = {'memories.json': [], 'system_prompt.json': {'content': 'BK1 persona from the backup'}}
    package['manifest.json'] = manifest_for(package)
    blob = pack(package)

    async def persona():
        return await val("SELECT value FROM gateway_config WHERE key = 'system_prompt'")

    async with world():
        status, body = await restore(blob)
        equal('T-07', 'empty-target', 'restored', (status, await persona(), dig(body, 'counts', 'system_prompt')),
              (200, 'BK1 persona from the backup', 'restored'), 'FAIL', tags=['persona'])
        status, body = await restore(blob)
        equal('T-07', 'same', 'unchanged', (await persona(), dig(body, 'counts', 'system_prompt')),
              ('BK1 persona from the backup', 'unchanged'), 'FAIL', tags=['persona'])
    async with world():
        await database.set_system_prompt_in_db('')
        status, body = await restore(blob)
        equal('T-07', 'blank-target', 'blank_counts_as_empty', (await persona(), dig(body, 'counts', 'system_prompt')),
              ('BK1 persona from the backup', 'restored'), 'FAIL', tags=['persona'])
    async with world():
        await database.set_system_prompt_in_db('BK1 persona of the target')
        status, body = await restore(blob)
        equal('T-07', 'different', 'existing_persona_is_kept', await persona(), 'BK1 persona of the target',
              tags=['control', 'persona'])
        equal('T-07', 'different', 'receipt_says_it_was_kept', dig(body, 'counts', 'system_prompt'), 'kept_existing',
              'FAIL', tags=['persona', 'receipt'])
        status, body = await restore(blob, overwrite_system_prompt='true', dry_run='true')
        equal('T-07', 'different', 'preview_of_a_replacement_changes_nothing',
              (await persona(), dig(body, 'counts', 'system_prompt')), ('BK1 persona of the target', 'overwritten'),
              'FAIL', tags=['persona', 'preview'])
        status, body = await restore(blob, overwrite_system_prompt='true')
        equal('T-07', 'different', 'replaced_only_on_request', (await persona(), dig(body, 'counts', 'system_prompt')),
              ('BK1 persona from the backup', 'overwritten'), 'FAIL', tags=['persona'])
    async with world():
        status, body = await restore(pack({'memories.json': []}))
        equal('T-07', 'absent', 'package_without_persona_changes_nothing',
              (status, await persona(), dig(body, 'counts', 'system_prompt')), (200, None, 'absent'), 'FAIL',
              tags=['persona', 'receipt'])
    # Configuration of a package that carries a manifest: only what its manifest lists.
    members = {'config.json': {'max_inject': '23', 'user_profile': '', 'extract_interval': '9', 'search_api_key': '',
                               'semantic_threshold': 'not-a-number'},
               'settings.json': {'user_nickname': 'BK1 nick', 'theme_preference': 'dark'}}
    members['manifest.json'] = manifest_for(
        members, config_database_keys=['max_inject', 'user_profile', 'user_nickname', 'search_api_key',
                                       'semantic_threshold'])
    async with world():
        await dbtest._upsert_config('user_profile', 'BK1 profile of the target')
        await dbtest._upsert_config('search_api_key', SECRET)
        await dbtest._upsert_config('extract_interval', '4')
        status, body = await restore(pack(members))
        stored = {r['key']: r['value'] for r in await sql('SELECT key, value FROM gateway_config')}
        equal('T-07', 'config', 'listed_keys_written_including_a_cleared_one',
              (status, stored.get('max_inject'), stored.get('user_profile'), stored.get('user_nickname')),
              (200, '23', '', 'BK1 nick'), 'FAIL', tags=['config'])
        equal('T-07', 'config', 'unlisted_keys_not_written',
              (stored.get('extract_interval'), stored.get('theme_preference', 'absent')), ('4', 'absent'), 'FAIL',
              tags=['config'])
        equal('T-07', 'config', 'empty_secret_never_overwrites_a_key', stored.get('search_api_key'), SECRET,
              tags=['control', 'config'])
        equal('T-07', 'config', 'receipt_counts', dig(body, 'counts', 'config'),
              {'written': 3, 'unchanged': 0, 'rejected': 1}, 'FAIL', tags=['config', 'receipt'])
    async with world():
        legacy = {'config.json': {'max_inject': '23', 'user_profile': '', 'extract_interval': '9'},
                  'settings.json': {'user_nickname': 'BK1 nick'}}
        await dbtest._upsert_config('user_profile', 'BK1 profile of the target')
        status, body = await restore(pack(legacy))
        stored = {r['key']: r['value'] for r in await sql('SELECT key, value FROM gateway_config')}
        equal('T-07', 'legacy-config', 'old_package_writes_every_non_empty_value',
              (status, stored.get('max_inject'), stored.get('extract_interval'), stored.get('user_profile'),
               stored.get('user_nickname'), body.get('config'), body.get('settings')),
              (200, '23', '9', 'BK1 profile of the target', 'BK1 nick', 2, 1), tags=['control', 'config', 'legacy'])


BAD_MEMORIES = [
    ('good-first', {'title': 'BK1-good-first', 'content': 'BK1 good first'}, None),
    ('text', 'BK1 a string, not an object', 'invalid_item'),
    ('no-content', {'title': 'BK1-no-content'}, 'invalid_content'),
    ('null-content', {'title': 'BK1-null-content', 'content': None}, 'invalid_content'),
    ('number-content', {'title': 'BK1-number-content', 'content': 123}, 'invalid_content'),
    ('blank-content', {'title': 'BK1-blank-content', 'content': '   '}, 'invalid_content'),
    ('importance', {'title': 'BK1-importance', 'content': 'BK1 importance', 'importance': 'high'}, 'invalid_importance'),
    ('bool-importance', {'title': 'BK1-bool', 'content': 'BK1 bool', 'importance': True}, 'invalid_importance'),
    ('title', {'title': ['x'], 'content': 'BK1 title'}, 'invalid_title'),
    ('date', {'title': 'BK1-date', 'content': 'BK1 date', 'created_at': 'yesterday'}, 'invalid_created_at'),
    ('flag', {'title': 'BK1-flag', 'content': 'BK1 flag', 'is_permanent': 'yes'}, 'invalid_is_permanent'),
    ('hashes', {'title': 'BK1-hashes', 'content': 'BK1 hashes', 'access_query_hashes': 'h1'}, 'invalid_access_query_hashes'),
    ('category', {'title': 'BK1-category', 'content': 'BK1 category', 'category_id': 'seven'}, 'invalid_category_id'),
    ('uid', {'title': 'BK1-uid', 'content': 'BK1 uid', 'uid': 'has spaces'}, 'invalid_uid'),
    ('scope', {'title': 'BK1-scope', 'content': 'BK1 scope', 'project_id': 5}, 'invalid_project_id'),
    ('twin-a', {'title': 'BK1-twin-a', 'content': 'BK1 twin a', 'uid': 'bk1-uid-twin'}, 'duplicate_uid'),
    ('twin-b', {'title': 'BK1-twin-b', 'content': 'BK1 twin b', 'uid': 'bk1-uid-twin'}, 'duplicate_uid'),
    ('good-last', {'title': 'BK1-good-last', 'content': 'BK1 good last', 'importance': 9}, None),
]


async def t08_bad_entries():
    async with world() as logs:
        status, body = await restore(pack({'memories.json': [entry for _n, entry, _c in BAD_MEMORIES]}))
        equal('T-08', 'memories', 'good_entries_restored', (status, sorted(await memory_states('title'))),
              (200, ['BK1-good-first', 'BK1-good-last']), 'FAIL', tags=['entries'])
        equal('T-08', 'memories', 'legacy_counter_counts_what_was_written', body.get('memories'), 2, 'FAIL',
              tags=['entries', 'receipt'])
        named = dict(rejected(body, 'memory'))
        for index, (name, _entry, code) in enumerate(BAD_MEMORIES):
            if code:
                equal('T-08', 'memory:' + name, 'skipped_and_named', named.get(index), code, 'FAIL',
                      tags=['entries', 'receipt'])
        # The receipt is read by people: every skipped entry carries a sentence, never just its code again.
        sentences = [(d.get('code'), d.get('error')) for d in body.get('rejected_details') or []]
        equal('T-08', 'memories', 'every_skipped_entry_says_why_in_words',
              (len(sentences), [code for code, error in sentences
                                if not isinstance(error, str) or not error.strip() or error == code]),
              (sum(1 for _n, _e, code in BAD_MEMORIES if code), []), 'FAIL', tags=['entries', 'receipt'])
        equal('T-08', 'memories', 'only_bad_entries_are_named', sorted(named),
              [i for i, (_n, _e, code) in enumerate(BAD_MEMORIES) if code], 'FAIL', tags=['entries', 'receipt'])
        equal('T-08', 'memories', 'bad_scope_never_becomes_global',
              [t for t, s in (await memory_states('project_id')).items() if t == 'BK1-scope'], [],
              tags=['control', 'entries'])
        equal('T-08', 'memories', 'receipt_counts_rejections', dig(body, 'counts', 'memories', 'rejected'), 16, 'FAIL',
              tags=['entries', 'receipt'])
        equal('T-08', 'memories', 'log_keeps_the_scope_event_and_no_body',
              ('event=backup_memory_skipped reason=invalid_project_id increment=1' in logs.getvalue(),
               'BK1 good first' in logs.getvalue(), 'BK1-importance' in logs.getvalue()), (True, False, False),
              tags=['control', 'entries'])
    projects = [{'id': 'bk1-p1', 'name': 'BK1 good project'}, 'BK1 text', {'name': 'BK1 no id'},
                {'id': 'bk1-twin', 'name': 'a'}, {'id': 'bk1-twin', 'name': 'b'}, {'id': 'bk1-p2', 'name': 'BK1 later project'}]
    async with world():
        status, body = await restore(pack({'projects.json': projects, 'memories.json': [{'content': 'BK1 after projects'}]}))
        equal('T-08', 'projects', 'restore_does_not_crash', status, 200, 'FAIL', tags=['entries'])
        equal('T-08', 'projects', 'good_projects_before_and_after_a_bad_one',
              [r['id'] for r in await sql('SELECT id FROM chat_projects ORDER BY id')], ['bk1-p1', 'bk1-p2'], 'FAIL',
              tags=['entries'])
        equal('T-08', 'projects', 'later_members_still_restored', await val('SELECT COUNT(*) FROM memories'), 1, 'FAIL',
              tags=['entries'])
        equal('T-08', 'projects', 'bad_projects_named', rejected(body, 'project'),
              [(1, 'invalid_item'), (2, 'missing_id'), (3, 'duplicate_id'), (4, 'duplicate_id')], 'FAIL',
              tags=['entries', 'receipt'])
        equal('T-08', 'projects', 'receipt_counts', (body.get('projects'), dig(body, 'counts', 'projects')),
              (2, {'created': 2, 'overwritten': 0, 'unchanged': 0, 'rejected': 4, 'failed': 0}), 'FAIL',
              tags=['entries', 'receipt'])
    # Message IDs are unique across the whole table, so each conversation brings its own.
    conversations = [{'id': 'bk1-c1', 'title': 'BK1 good', 'messages': [{'id': 'bk1-c1-m1', 'role': 'user', 'content': 'hi'}]},
                     'BK1 text', {'title': 'BK1 no id', 'messages': [{'id': 'bk1-c2-m1', 'role': 'user', 'content': 'hi'}]},
                     {'id': 'bk1-c3', 'messages': [{'id': 'dup', 'role': 'user', 'content': 'a'},
                                                   {'id': 'dup', 'role': 'user', 'content': 'b'}]},
                     {'id': 'bk1-c4', 'messages': 'not a list'}, {'id': 'bk1-c5', 'messages': ['not an object']},
                     {'id': 'bk1-c6', 'title': 'BK1 later', 'messages': [{'id': 'bk1-c6-m1', 'role': 'user', 'content': 'hi'}]}]
    async with world():
        status, body = await restore(pack({'conversations.json': conversations,
                                           'memories.json': [{'content': 'BK1 after conversations'}]}))
        equal('T-08', 'conversations', 'restore_does_not_crash', status, 200, 'FAIL', tags=['entries'])
        equal('T-08', 'conversations', 'good_conversations_before_and_after_a_bad_one',
              [r['id'] for r in await sql('SELECT id FROM chat_conversations ORDER BY id')], ['bk1-c1', 'bk1-c6'], 'FAIL',
              tags=['entries'])
        equal('T-08', 'conversations', 'later_members_still_restored', await val('SELECT COUNT(*) FROM memories'), 1,
              'FAIL', tags=['entries'])
        equal('T-08', 'conversations', 'bad_conversations_named', rejected(body, 'conversation'),
              [(1, 'invalid_item'), (2, 'missing_id'), (3, 'duplicate_message_id'), (4, 'invalid_messages'),
               (5, 'invalid_message_item')], 'FAIL', tags=['entries', 'receipt'])
        equal('T-08', 'conversations', 'receipt_counts',
              (body.get('conversations'), body.get('messages'), body.get('failed_conversations'),
               dig(body, 'counts', 'conversations', 'rejected')), (2, 2, 0, 5), 'FAIL', tags=['entries', 'receipt'])
    async with world():
        many = [{'title': f'BK1-bad-{i}'} for i in range(130)] + [{'content': 'BK1 lone good', 'title': 'BK1-lone'}]
        status, body = await restore(pack({'memories.json': many}))
        equal('T-08', 'cap', 'details_capped_and_flagged',
              (status, len(dig(body, 'rejected_details', default=[])), body.get('rejected_details_truncated'),
               dig(body, 'counts', 'memories', 'rejected'), body.get('memories')), (200, 100, True, 130, 1), 'FAIL',
              tags=['entries', 'receipt'])


async def t09_whole_package():
    good = {'projects.json': [{'id': 'bk1-p1', 'name': 'BK1 project'}],
            'conversations.json': [{'id': 'bk1-c1', 'messages': [{'id': 'm1', 'role': 'user', 'content': 'hi'}]}],
            'memories.json': [{'content': 'BK1 memory', 'title': 'BK1-memory', 'uid': 'bk1-uid-memory'}],
            'memory_categories.json': [{'id': 1, 'name': 'BK1-cat'}],
            'system_prompt.json': {'content': 'BK1 persona'},
            'config.json': {'max_inject': '23'}, 'settings.json': {'user_nickname': 'BK1 nick'}}
    listed = ['max_inject', 'user_nickname']

    def variant(**change):
        members = {k: v for k, v in dict(good, **change).items() if v is not None}
        if 'manifest.json' not in change:
            members['manifest.json'] = manifest_for(members, config_database_keys=listed)
        return members

    watched = ('chat_projects', 'chat_conversations', 'chat_messages', 'memories', 'memory_categories')

    async def attempt(members):
        async with world():
            status, _body = await restore(pack(members))
            written = await counts(*watched)
            written['config'] = await val("SELECT COUNT(*) FROM gateway_config WHERE key <> 'memory_enabled'")
            return status, sum(written.values())

    # The positive control beside every "nothing written" below: this fixture does write, eight rows.
    equal('T-09', 'good', 'well_formed_package_is_written', await attempt(variant()), (200, 8), 'FAIL',
          tags=['preflight', 'category', 'persona'])
    manifest = manifest_for(dict(good), config_database_keys=listed)
    cases = [
        ('bad-json-first-member', variant(**{'projects.json': b'{not json'}), 'PASS'),
        ('bad-json-late-member', variant(**{'memories.json': b'{not json'}), 'FAIL'),
        ('non-utf8-late-member', variant(**{'settings.json': b'\xff'}), 'FAIL'),
        ('bad-json-manifest', variant(**{'manifest.json': b'{not json'}), 'FAIL'),
        ('non-utf8-manifest', variant(**{'manifest.json': b'\xff'}), 'FAIL'),
        ('bad-json-categories', variant(**{'memory_categories.json': b'[not json'}), 'FAIL'),
        ('non-utf8-categories', variant(**{'memory_categories.json': b'\xff'}), 'FAIL'),
        ('bad-json-persona', variant(**{'system_prompt.json': b'{not json'}), 'FAIL'),
        ('non-utf8-persona', variant(**{'system_prompt.json': b'\xff'}), 'FAIL'),
        ('memories-not-a-list', variant(**{'memories.json': {'oops': 1}}), 'FAIL'),
        ('projects-not-a-list', variant(**{'projects.json': {'id': 'x'}}), 'FAIL'),
        ('conversations-not-a-list', variant(**{'conversations.json': {'id': 'bk1-c1'}}), 'FAIL'),
        ('categories-not-a-list', variant(**{'memory_categories.json': {'id': 1}}), 'FAIL'),
        ('config-not-an-object', variant(**{'config.json': ['max_inject']}), 'FAIL'),
        ('settings-not-an-object', variant(**{'settings.json': ['user_nickname']}), 'FAIL'),
        ('persona-not-an-object', variant(**{'system_prompt.json': ['BK1 persona']}), 'FAIL'),
        ('persona-content-not-text', variant(**{'system_prompt.json': {'content': 5}}), 'FAIL'),
        ('manifest-not-an-object', variant(**{'manifest.json': ['x']}), 'FAIL'),
        ('manifest-newer', variant(**{'manifest.json': dict(manifest, manifest_version=2)}), 'FAIL'),
        ('manifest-version-bool', variant(**{'manifest.json': dict(manifest, manifest_version=True)}), 'FAIL'),
        ('manifest-count-short', variant(**{'manifest.json': dict(manifest, contents=dict(manifest['contents'], **{'memories.json': 2}))}), 'FAIL'),
        ('manifest-unknown-member', variant(**{'manifest.json': dict(manifest, contents=dict(manifest['contents'], **{'calendar_pages.json': 0}))}), 'FAIL'),
        ('manifest-missing-member', variant(**{'memory_categories.json': None, 'manifest.json': manifest}), 'FAIL'),
        ('member-not-in-manifest', variant(**{'manifest.json': dict(manifest, contents={k: v for k, v in manifest['contents'].items() if k != 'memory_categories.json'})}), 'FAIL'),
        ('manifest-keys-not-a-list', variant(**{'manifest.json': dict(manifest, config_database_keys='max_inject')}), 'FAIL'),
        ('manifest-contents-missing', variant(**{'manifest.json': {'manifest_version': 1}}), 'FAIL'),
        ('secret-metadata-newer', dict(variant(), **{'backup_meta.json': {'format_version': 3, 'secrets_configured': []}}), 'PASS'),
    ]
    for name, members, stage in cases:
        equal('T-09', name, 'rejected_and_nothing_written', await attempt(members), (400, 0), stage,
              tags=['preflight'] + (['control'] if stage == 'PASS' else []))
    async with world():
        status, _body = await restore(b'not a zip')
        equal('T-09', 'not-a-zip', 'rejected', status, 400, tags=['control', 'preflight'])
    equal('T-09', 'unrelated-member', 'ignored', await attempt(dict(variant(), **{'readme.txt': 'hello'})), (200, 8),
          'FAIL', tags=['preflight'])


async def t10_preview():
    async with world():
        await seed_everything()
        blob, _members = await export_package()
        await wipe()
        before = (await counts(), await val("SELECT value FROM gateway_config WHERE key = 'system_prompt'"))
        EMBED_CALLS.clear()
        status, preview = await restore(blob, dry_run='true')
        after = (await counts(), await val("SELECT value FROM gateway_config WHERE key = 'system_prompt'"))
        equal('T-10', 'empty', 'preview_answers_preview', (status, preview.get('status'), preview.get('dry_run')),
              (200, 'preview', True), 'FAIL', tags=['preview'])
        equal('T-10', 'empty', 'preview_writes_nothing', after, before, 'FAIL', tags=['preview'])
        status, body = await restore(blob)
        # The old code ignores dry_run and restores twice, so its legacy counters happen to agree.
        for key, stage in (('counts', 'FAIL'), ('notes', 'FAIL'), ('rejected_details', 'FAIL'), ('package', 'FAIL'),
                           ('embedding_rebuild_suggested', 'FAIL'), ('conversations', 'PASS'), ('messages', 'PASS'),
                           ('projects', 'PASS'), ('memories', 'PASS'), ('settings', 'PASS'), ('config', 'PASS'),
                           ('failed_conversations', 'PASS'), ('secrets_requiring_input', 'PASS')):
            equal('T-10', 'empty', 'preview_equals_apply:' + key, preview.get(key, 'absent'),
                  body.get(key, 'absent-in-apply'), stage, tags=['preview'])
        equal('T-10', 'empty', 'apply_answers_ok_and_wrote', (body.get('status'), body.get('dry_run'),
                                                              await val('SELECT COUNT(*) FROM memories')),
              ('ok', False, 10), 'FAIL', tags=['preview'])
        equal('T-10', 'empty', 'preview_never_calls_the_embedding_endpoint', len(EMBED_CALLS), 0, 'FAIL',
              tags=['preview', 'embedding'])
    async with world():
        bad = {'memories.json': [{'content': 'BK1 fine', 'title': 'BK1-fine'}, {'title': 'BK1-broken'}],
               'projects.json': [{'id': 'bk1-p1', 'name': 'BK1 project'}, 'text']}
        status, preview = await restore(pack(bad), dry_run='true')
        equal('T-10', 'bad-entries', 'preview_names_what_would_be_skipped',
              (status, rejected(preview, 'memory'), rejected(preview, 'project'),
               await counts('memories', 'chat_projects')),
              (200, [(1, 'invalid_content')], [(1, 'invalid_item')], {'memories': 0, 'chat_projects': 0}), 'FAIL',
              tags=['preview', 'entries'])
    async with world():
        status, _body = await restore(pack({'memories.json': {'oops': 1}}), dry_run='true')
        equal('T-10', 'broken-package', 'preview_rejects_it_too', status, 400, 'FAIL', tags=['preview', 'preflight'])
    async with world():
        for flag, stage in (('false', 'PASS'), ('0', 'PASS')):
            status, body = await restore(pack({'memories.json': [{'content': 'BK1 ' + flag, 'title': 'BK1-' + flag}]}),
                                         dry_run=flag)
            equal('T-10', 'flag:' + flag, 'explicit_false_applies', (status, body.get('status')), (200, 'ok'), stage,
                  tags=['control', 'preview'])
        equal('T-10', 'flag', 'both_were_written', await val('SELECT COUNT(*) FROM memories'), 2,
              tags=['control', 'preview'])


async def t11_legacy_packages():
    old = [{'id': 4, 'content': 'BK1 old fragment', 'importance': 6, 'title': 'BK1-old-fragment',
            'memory_type': 'fragment', 'source': 'user_explicit', 'category_id': None,
            'created_at': '2026-03-01T10:00:00+00:00'},
           {'id': 5, 'content': 'BK1 old deleted', 'importance': 6, 'title': 'BK1-old-deleted',
            'memory_type': 'dream_deleted', 'source': 'ai_extracted', 'category_id': None,
            'created_at': '2026-03-02T10:00:00+00:00'}]
    async with world():
        legacy = {'memories.json': old, 'config.json': {'search_api_key': SECRET, 'max_inject': '23'},
                  'settings.json': {'user_nickname': 'BK1 nick'},
                  'projects.json': [{'id': 'bk1-p1', 'name': 'BK1 project'}],
                  'conversations.json': [{'id': 'bk1-c1', 'messages': [{'id': 'm1', 'role': 'user', 'content': 'hi'}]}]}
        status, body = await restore(pack(legacy))
        equal('T-11', 'no-metadata', 'oldest_package_restores_with_its_secret',
              (status, body.get('memories'), body.get('projects'), body.get('conversations'),
               await val("SELECT value FROM gateway_config WHERE key = 'search_api_key'")), (200, 2, 1, 1, SECRET),
              tags=['control', 'legacy'])
        equal('T-11', 'no-metadata', 'receipt_calls_it_legacy', dig(body, 'package', 'format'), 'legacy', 'FAIL',
              tags=['legacy', 'receipt'])
        states = await memory_states('memory_type', 'created_at', 'source')
        equal('T-11', 'no-metadata', 'type_and_date_in_the_old_package_are_used',
              {t: (s[0]['memory_type'], s[0]['created_at'][:10], s[0]['source']) for t, s in states.items()},
              {'BK1-old-fragment': ('fragment', '2026-03-01', 'user_explicit'),
               'BK1-old-deleted': ('dream_deleted', '2026-03-02', 'ai_extracted')}, 'FAIL', tags=['legacy', 'state'])
        equal('T-11', 'no-metadata', 'deleted_memory_does_not_come_back_to_life', await visible_titles(),
              ['BK1-old-fragment'], 'FAIL', tags=['legacy', 'state'])
        status, body = await restore(pack(legacy))
        equal('T-11', 'twice', 'identical_memories_are_not_added_again',
              (status, await val('SELECT COUNT(*) FROM memories'), dig(body, 'counts', 'memories', 'duplicate'),
               body.get('memories')), (200, 2, 2, 0), 'FAIL', tags=['legacy', 'identity'])
    async with world():
        await restore(pack({'memories.json': [{'content': 'BK1 same words', 'title': 'BK1-same'}]}))
        status, body = await restore(pack({'memories.json': [
            {'content': 'BK1 same words', 'title': 'BK1-same', 'project_id': 'bk1-proj'},
            {'content': 'BK1 same words', 'title': 'BK1-other-title'}]}))
        equal('T-11', 'twin', 'same_words_in_another_scope_or_title_are_not_duplicates',
              (status, sorted((r['title'], r['project_id'] or '') for r in await sql('SELECT title, project_id FROM memories'))),
              (200, [('BK1-other-title', ''), ('BK1-same', ''), ('BK1-same', 'bk1-proj')]),
              tags=['control', 'legacy', 'identity'])
    async with world():
        with_meta = {'memories.json': old, 'backup_meta.json': {'format_version': 2, 'secrets_configured': []}}
        status, body = await restore(pack(with_meta))
        equal('T-11', 'with-metadata', 'package_with_secret_metadata_restores', (status, body.get('memories')), (200, 2),
              tags=['control', 'legacy'])
    async with world():
        status, body = await restore(pack({'memories.json': [{'content': 'BK1 no scope'},
                                                             {'content': 'BK1 null scope', 'project_id': None},
                                                             {'content': 'BK1 kept scope', 'project_id': 'bk1-absent'}]}))
        equal('T-11', 'scope', 'scope_rules_unchanged',
              (status, sorted((r['content'], r['project_id']) for r in await sql('SELECT content, project_id FROM memories'))),
              (200, [('BK1 kept scope', 'bk1-absent'), ('BK1 no scope', None), ('BK1 null scope', None)]),
              tags=['control', 'legacy'])
    async with world():
        status, body = await restore(pack({'memories.json': [{'content': 'BK1 uid in an old package', 'title': 'BK1-u',
                                                             'uid': 'bk1-uid-legacy'}]}))
        status, body = await restore(pack({'memories.json': [{'content': 'BK1 rewritten', 'title': 'BK1-u',
                                                             'uid': 'bk1-uid-legacy'}]}))
        equal('T-11', 'uid', 'uid_is_honoured_without_a_manifest',
              (status, [(r['content'],) for r in await sql('SELECT content FROM memories')],
               dig(body, 'counts', 'memories', 'updated')), (200, [('BK1 rewritten',)], 1), 'FAIL',
              tags=['legacy', 'identity'])


async def t12_safe_rerun():
    async with world():
        await seed_everything()
        blob, _members = await export_package()
        await wipe()
        await restore(blob)
        clean = (await counts('memories', 'memory_categories', 'chat_conversations', 'chat_messages', 'chat_projects'),
                 await memory_states(), {c: await conversation(c) for c in ('bk1-conv-bound', 'bk1-conv-plain', 'bk1-conv-p')})
        await wipe()
        await dbtest._install_fail_trigger('chat_messages', 'bk1_fail_message', 'conversation_id', 'bk1-conv-plain',
                                           'BK1 injected conversation failure')
        await dbtest._install_fail_trigger('memories', 'bk1_fail_memory', 'title', 'BK1-softened',
                                           'BK1 injected memory failure')
        try:
            status, body = await restore(blob)
        finally:
            await dbtest._drop_fail_trigger('chat_messages', 'bk1_fail_message')
            await dbtest._drop_fail_trigger('memories', 'bk1_fail_memory')
        equal('T-12', 'failure', 'restore_reports_instead_of_crashing',
              (status, body.get('failed_conversations'), await conversation('bk1-conv-plain')), (200, 1, None),
              'FAIL', tags=['rerun', 'binding'])
        equal('T-12', 'failure', 'failed_memory_is_named_and_the_rest_are_written',
              (await val('SELECT COUNT(*) FROM memories'), dig(body, 'counts', 'memories', 'failed'),
               [code for _i, code in rejected(body, 'memory')]), (9, 1, ['write_failed']), 'FAIL',
              tags=['rerun', 'receipt'])
        status, body = await restore(blob)
        again = (await counts('memories', 'memory_categories', 'chat_conversations', 'chat_messages', 'chat_projects'),
                 await memory_states(), {c: await conversation(c) for c in ('bk1-conv-bound', 'bk1-conv-plain', 'bk1-conv-p')})
        equal('T-12', 'rerun', 'second_run_ends_where_a_clean_run_ends', (status, again), (200, clean), 'FAIL',
              tags=['rerun', 'identity'])
        equal('T-12', 'rerun', 'second_run_only_adds_what_was_missing',
              (dig(body, 'counts', 'memories', 'created'), dig(body, 'counts', 'memories', 'unchanged'),
               dig(body, 'counts', 'conversations', 'created')), (1, 9, 1), 'FAIL', tags=['rerun', 'receipt'])


async def t13_schema():
    async with world():
        await database.save_memory('BK1 saved by the application', title='BK1-app')
        await seed_memory('BK1-sql-a')
        await seed_memory('BK1-sql-b')
        uids = [s[0].get('uid') for s in (await memory_states('uid')).values()]
        equal('T-13', 'default', 'every_new_memory_gets_its_own_uid',
              (all(isinstance(u, str) and len(u) >= 8 for u in uids), len(set(uids))), (True, 3), 'FAIL',
              tags=['schema', 'identity'])
        duplicate = 'no error'
        try:
            await sql("UPDATE memories SET uid = (SELECT uid FROM memories WHERE title = 'BK1-sql-a') WHERE title = 'BK1-sql-b'")
        except Exception as exc:
            duplicate = type(exc).__name__
        equal('T-13', 'unique', 'two_rows_cannot_share_a_uid', duplicate, 'UniqueViolationError', 'FAIL',
              tags=['schema', 'identity'])
    async with world():
        # A database from before this ticket: rows exist, the column does not.
        await sql('DROP INDEX IF EXISTS uq_memories_uid')
        await sql('ALTER TABLE memories DROP COLUMN IF EXISTS uid')
        for index in range(3):
            await seed_memory(f'BK1-before-{index}')
        await database.init_tables()
        uids = [s[0].get('uid') for s in (await memory_states('uid')).values()]
        equal('T-13', 'upgrade', 'existing_rows_each_get_a_distinct_uid',
              (all(isinstance(u, str) and len(u) >= 8 for u in uids), len(set(uids))), (True, 3), 'FAIL',
              tags=['schema'])
        first = sorted(str(u) for u in uids)
        await database.init_tables()
        equal('T-13', 'upgrade', 'a_second_start_keeps_them',
              sorted(str(s[0].get('uid')) for s in (await memory_states('uid')).values()) if all(uids) else 'no uid',
              first, 'FAIL', tags=['schema'])


async def cases():
    for scenario in (t00_fixture, t01_export_format, t02_round_trip, t03_idempotent, t04_backup_wins, t05_categories,
                     t06_model_binding, t07_persona_and_config, t08_bad_entries, t09_whole_package, t10_preview,
                     t11_legacy_packages, t12_safe_rerun, t13_schema):
        await scenario()


async def run():
    global app, database, config, REAL_CLIENT
    REAL_CLIENT = httpx.AsyncClient
    admin = dbtest._validated_admin_dsn(); name = ''
    try:
        name, dsn = await dbtest._create_disposable_database(admin)
        os.environ.update(DATABASE_URL=dsn, API_KEY='', MEMORY_API_KEY='', MEMORY_ENABLED='false',
                          API_BASE_URL='http://127.0.0.1:9/mock', MEMORY_API_BASE_URL='http://127.0.0.1:9/mock')
        database = importlib.import_module('database'); config = importlib.import_module('config')
        app = importlib.import_module('main')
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
    counts_ = {s: sum(r['status'] == s for r in ROWS) for s in ('PASS', 'FAIL', 'ERROR')}
    arms = {}
    for r in ROWS:
        old = arms.setdefault(r['arm'], dict(id=r['arm'], status='PASS'))
        if r['status'] == 'ERROR' or r['status'] == 'FAIL' and old['status'] != 'ERROR':
            old['status'] = r['status']
    arm_counts = {s: sum(r['status'] == s for r in arms.values()) for s in counts_}
    stage_a = sorted(r['id'] for r in ROWS if r['expected_stage_a'] == 'FAIL')
    failed = sorted(r['id'] for r in ROWS if r['status'] == 'FAIL')
    report = dict(ticket='KIWI-BACKUP-01', base=BASE, counts=arm_counts, assertion_counts=counts_,
                  arms=list(arms.values()), assertions=ROWS, tag_dictionary=list(TAG_DICTIONARY),
                  expected_stage_a_fail=stage_a, matches_stage_a=failed == stage_a and not counts_['ERROR'],
                  disposable_database_removed=bool(name),
                  evidence='real PostgreSQL, real application, real export and restore routes; '
                           'counting fake embedding endpoint; no lifespan')
    for r in ROWS:
        print('ASSERT ' + json.dumps(r, ensure_ascii=True, sort_keys=True))
    print('SUMMARY ' + json.dumps(arm_counts, sort_keys=True))
    print('assertion_counts ' + json.dumps(counts_, sort_keys=True))
    print('matches_stage_a ' + json.dumps(report['matches_stage_a']))
    target = os.environ.get('KIWI_BK1_REPORT')
    if target:
        Path(target).write_text(json.dumps(report, ensure_ascii=True, indent=2) + '\n', encoding='utf-8')
    return 2 if counts_['ERROR'] else 1 if counts_['FAIL'] else 0


if __name__ == '__main__':
    argparse.ArgumentParser(description=__doc__).parse_args()
    raise SystemExit(asyncio.run(run()))
