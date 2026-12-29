#!/usr/bin/env python3
"""KIWI-BACKUP-01: AST mutations with an explicit must-fail set M and a tagged allowed set A.

Every knife removes one piece of the ticket (a column, a check, a lookup by
name, a dry-run gate, a savepoint) from a git-archive copy of HEAD and re-runs
scripts/test_kiwi_backup_01.py. A knife is RED only when

    M  <=  assertions that failed  <=  M | A

M is written out by assertion ID. A is M plus every assertion carrying one of
the knife's tags; no prefix matching widens M. Anchors are located on any tree,
so on the base tree (before the implementation) every knife reports
ANCHOR_LOST, which is evidence and never RED. Mutations run only after a green
preflight. The active checkout is never modified. Requires the same loopback
disposable PostgreSQL configuration as the guard.

The runner is the one of kiwi_proj_02_knives.py; its AST helpers are imported
from there so both books locate anchors the same way.
"""
import argparse
import ast
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from kiwi_proj_02_knives import (  # noqa: E402
    AnchorLost, one, function, lexical_nodes, text, calls, literal_edit, replace,
)

ROOT = Path(__file__).resolve().parents[1]
BASE = '6d516f0'
GUARD = 'scripts/test_kiwi_backup_01.py'
GROUPS = {f'T-{i:02d}' for i in range(14)}
TAG_DICTIONARY = {'format', 'state', 'identity', 'category', 'binding', 'persona', 'config', 'entries',
                  'preflight', 'preview', 'embedding', 'legacy', 'rerun', 'schema', 'receipt', 'control'}
MUTATED = ('main.py', 'database.py', 'backup_bundle.py')
TRACKED = [*MUTATED, 'config.py', GUARD, 'scripts/kiwi_backup_01_knives.py', 'scripts/kiwi_proj_02_knives.py',
           'scripts/test_kiwi_safety_sync.py', '.github/workflows/ci.yml']

STATE_ROWS = ('plain', 'locked', 'recalled', 'dream-deleted', 'digested', 'digest', 'expired', 'softened',
              'categorised', 'project')


def state(*rows):
    return [f'T-02/state:{row}/row_is_identical' for row in rows]


def rejected(*names):
    return [f'T-09/{name}/rejected_and_nothing_written' for name in names]


def skipped(*names):
    return [f'T-08/memory:{name}/skipped_and_named' for name in names]


def spec(file, scope, locator, how, must, tags=(), allowed=()):
    return dict(file=file, scope=scope, locator=locator, how=how, M=list(must), explicit_A=list(allowed),
                A_tags=list(tags))


# how = (kind, ...):
#   ('lit', fragments, old, new)      one string constant containing every fragment; rewrite one piece of it
#   ('node', type, source, new)       the one node of that type whose source is exactly `source`
#   ('if', test, call, new)           the test of the one If/IfExp with that test (and, if given, that call in its body)
#   ('with', context, call, new)      the context expression of the one `async with` wrapping that call
#   ('handler', new)                  the Return inside the function's only except handler
#   ('before', statement, prefix)     put `prefix; ` in front of the one statement with that source
#   ('column', name)                  drop one column from _BACKUP_MEMORY_COLUMNS
CASES = {
    # ---- schema: a stable identity for every memory ---------------------------------------
    '01': spec('database.py', 'init_tables', 'uid unique index statement removed',
               ('lit', ['CREATE UNIQUE INDEX', 'uq_memories_uid'], 'CREATE UNIQUE INDEX IF NOT EXISTS uq_memories_uid ON memories (uid)', 'SELECT 1'),
               ['T-13/unique/two_rows_cannot_share_a_uid'], ['schema']),
    '02': spec('database.py', 'init_tables', 'uid backfill of existing rows removed',
               ('lit', ['UPDATE memories SET uid'], 'UPDATE memories SET uid = gen_random_uuid()::text WHERE uid IS NULL', 'SELECT 1'),
               ['T-13/upgrade/existing_rows_each_get_a_distinct_uid', 'T-13/upgrade/a_second_start_keeps_them'], ['schema']),
    '03': spec('database.py', 'init_tables', 'uid column default removed; new rows have no identity',
               ('lit', ['ALTER COLUMN uid SET DEFAULT'], 'ALTER TABLE memories ALTER COLUMN uid SET DEFAULT gen_random_uuid()::text', 'SELECT 1'),
               ['T-13/default/every_new_memory_gets_its_own_uid', 'T-02/identity/uids_are_present',
                'T-04/memory/edited_memory_goes_back_and_stays_one_row'],
               ['schema', 'identity', 'receipt', 'preview', 'embedding', 'rerun', 'format', 'state']),
    # ---- database.py: one memory back in place ----------------------------------------------
    '04': spec('database.py', 'restore_memory_from_backup', 'uid ignored; every entry treated as an old one',
               ('node', 'Assign', "uid = fields.get('uid')", 'uid = None'),
               ['T-02/identity/uid_survives', 'T-04/memory/edited_memory_goes_back_and_stays_one_row',
                'T-11/uid/uid_is_honoured_without_a_manifest'],
               ['identity', 'receipt', 'preview', 'embedding', 'rerun']),
    '05': spec('database.py', 'restore_memory_from_backup', 'equality check dropped; every named row rewritten',
               ('node', 'UnaryOp', 'not _same_backup_value(column, row[column], value)', 'True'),
               ['T-03/twice/receipt_says_nothing_changed', 'T-04/embedding/vector_of_unchanged_text_is_kept'],
               ['identity', 'receipt', 'preview', 'embedding', 'rerun']),
    '06': spec('database.py', 'restore_memory_from_backup', 'vector kept although the text went back',
               ('if', "'content' in changed or 'title' in changed", None, 'False'),
               ['T-04/embedding/vector_of_rewritten_text_is_cleared'], ['embedding']),
    '07': spec('database.py', 'restore_memory_from_backup', 'old-package twin check dropped; a second restore doubles',
               ('if', 'twin', None, 'False'),
               ['T-11/twice/identical_memories_are_not_added_again'], ['legacy', 'identity']),
    '08': spec('database.py', 'restore_memory_from_backup', 'twin check ignores the project scope',
               ('lit', ['IS NOT DISTINCT FROM $1', 'COALESCE(title'], 'project_id IS NOT DISTINCT FROM $1 ', '($1::text IS NULL OR TRUE) '),
               ['T-11/twin/same_words_in_another_scope_or_title_are_not_duplicates'], ['legacy', 'identity']),
    '09': spec('database.py', '<module>', 'memory_type not restored', ('column', 'memory_type'),
               state('dream-deleted', 'digested', 'digest') + ['T-02/state/hidden_memories_stay_hidden',
                'T-11/no-metadata/type_and_date_in_the_old_package_are_used',
                'T-11/no-metadata/deleted_memory_does_not_come_back_to_life'],
               ['state', 'identity', 'embedding', 'rerun', 'receipt', 'preview']),
    '10': spec('database.py', '<module>', 'created_at not restored', ('column', 'created_at'),
               state(*STATE_ROWS) + ['T-11/no-metadata/type_and_date_in_the_old_package_are_used'],
               ['state', 'identity', 'rerun', 'receipt', 'preview']),
    '11': spec('database.py', '<module>', 'is_permanent not restored', ('column', 'is_permanent'),
               state('locked', 'recalled'), ['state', 'identity', 'rerun', 'receipt', 'preview']),
    '12': spec('database.py', '<module>', 'valid_until not restored', ('column', 'valid_until'),
               state('expired') + ['T-02/state/hidden_memories_stay_hidden'],
               ['state', 'identity', 'embedding', 'rerun', 'receipt', 'preview']),
    '13': spec('database.py', '<module>', 'access_query_hashes not restored', ('column', 'access_query_hashes'),
               state('recalled'), ['state', 'identity', 'rerun', 'receipt', 'preview']),
    '14': spec('database.py', '<module>', 'resolution not restored', ('column', 'resolution'),
               state('softened'), ['state', 'identity', 'rerun', 'receipt', 'preview']),
    '15': spec('database.py', 'restore_memory_from_backup', 'restore calls the embedding endpoint again',
               ('before', "values.setdefault('title', '')", "await get_embedding(values['content'])"),
               ['T-02/embedding/restore_never_calls_the_embedding_endpoint',
                'T-10/empty/preview_never_calls_the_embedding_endpoint'], ['embedding']),
    # ---- database.py: categories by name ----------------------------------------------------
    '16': spec('database.py', 'restore_category_from_backup', 'category never found by name',
               ('lit', ['FROM memory_categories WHERE name = $1'], 'WHERE name = $1 FOR UPDATE', 'WHERE name = $1 AND FALSE FOR UPDATE'),
               ['T-05/same-name/existing_category_is_reused', 'T-05/same-name/receipt_counts_the_category_as_updated'],
               ['category', 'identity', 'receipt', 'state', 'rerun', 'preview']),
    '17': spec('database.py', 'restore_category_from_backup', 'backup does not win on colour, icon, order',
               ('if', 'not changed', None, 'True'),
               ['T-05/same-name/existing_category_is_reused', 'T-05/same-name/receipt_counts_the_category_as_updated'],
               ['category']),
    '18': spec('database.py', 'count_memories_awaiting_embedding', 'nothing reported as waiting for a vector',
               ('node', 'JoinedStr', "f'SELECT COUNT(*) FROM memories WHERE embedding IS NULL AND {MEMORY_ELIGIBLE}'",
                "'SELECT COUNT(*) FROM memories WHERE FALSE'"),
               ['T-02/embedding/receipt_counts_memories_without_a_vector'], ['embedding']),
    # ---- database.py: the model binding by name ---------------------------------------------
    '19': spec('database.py', 'resolve_backup_model_binding', 'two providers of one name: the first one is bound',
               ('node', 'Compare', 'len(rows) == 1', 'len(rows) >= 1'),
               ['T-06/ambiguous/two_providers_of_one_name_bind_nothing'], ['binding']),
    '20': spec('database.py', 'resolve_backup_model_binding', 'old package: number kept although the model differs',
               ('if', "model_id is not None and model_id == (conv.get('model') or '')", None, 'model_id is not None'),
               ['T-06/legacy-mismatch/number_dropped_when_the_model_name_differs'], ['binding']),
    '21': spec('database.py', 'resolve_backup_model_binding', 'old package: number kept although it does not exist',
               ('if', "model_id is not None and model_id == (conv.get('model') or '')", None, 'True'),
               ['T-06/legacy-mismatch/number_dropped_when_the_model_name_differs',
                'T-06/legacy-absent/conversation_restored_without_the_binding'], ['binding']),
    '22': spec('database.py', 'resolve_backup_model_binding', 'name in the package ignored; the number is used',
               ('if', "'provider_model' in conv", None, 'False'),
               ['T-06/same-name/bound_to_the_model_of_the_same_name',
                'T-06/ambiguous/two_providers_of_one_name_bind_nothing'], ['binding']),
    # ---- database.py: what a restore would do ------------------------------------------------
    '23': spec('database.py', 'plan_backup_conversation', 'a revived conversation reported as new',
               ('node', 'Return', "return ('revived', 0, filtered)", "return ('created', 0, filtered)"),
               ['T-04/receipt/overwritten_conversations_and_dropped_messages'], ['receipt', 'preview']),
    '24': spec('database.py', 'plan_backup_conversation', 'messages that would be lost not counted',
               ('node', 'Assign', "dropped = sum((1 for row in rows if row['id'] not in named))", 'dropped = 0'),
               ['T-04/receipt/overwritten_conversations_and_dropped_messages'], ['receipt', 'preview']),
    '25': spec('database.py', 'plan_backup_conversation', 'a rewritten conversation reported as unchanged',
               ('node', 'IfExp', "'unchanged' if same else 'overwritten'", "'unchanged'"),
               ['T-04/receipt/overwritten_conversations_and_dropped_messages'], ['receipt', 'preview']),
    '26': spec('database.py', 'plan_backup_project', 'an identical project reported as overwritten',
               ('node', 'IfExp', "'unchanged' if _backup_json_form(dict(current)) == proj else 'overwritten'", "'overwritten'"),
               ['T-03/twice/receipt_says_nothing_changed'], ['receipt']),
    # ---- main.py: what the package carries ----------------------------------------------------
    '27': spec('main.py', 'api_sync_export', 'uid not exported',
               ('lit', ['FROM memories ORDER BY created_at DESC'], 'SELECT id, uid, content', 'SELECT id, content'),
               ['T-01/memories/every_state_key_exported', 'T-02/identity/uid_survives',
                'T-04/memory/edited_memory_goes_back_and_stays_one_row'],
               ['identity', 'receipt', 'preview', 'embedding', 'rerun', 'format']),
    '28': spec('main.py', 'api_sync_export', 'state columns not exported',
               ('lit', ['FROM memories ORDER BY created_at DESC'],
                'last_accessed, valid_from, valid_until, softened_at, dream_processed_at, is_permanent, lock_source, emotional_weight, access_count, access_query_hashes, resolution, ', ''),
               ['T-01/memories/every_state_key_exported', 'T-01/memories/recall_hashes_exported_as_a_list']
               + state('plain', 'locked', 'recalled', 'dream-deleted', 'expired', 'softened', 'project'),
               ['state', 'format', 'identity', 'rerun', 'receipt', 'preview', 'embedding']),
    '29': spec('main.py', 'api_sync_export', 'manifest not written; the package looks like an old one',
               ('node', 'Call', "zf.writestr('manifest.json', json.dumps(manifest, ensure_ascii=False, indent=2))", 'None'),
               ['T-01/manifest/present_with_version_one', 'T-01/manifest/contents_count_every_data_member',
                'T-01/manifest/lists_keys_stored_in_the_database',
                'T-02/config/defaults_are_not_frozen_into_the_database',
                'T-02/config/a_cleared_key_comes_back_cleared', 'T-02/receipt/detailed_counts'],
               ['format', 'config', 'preview']),
    '30': spec('main.py', 'api_sync_export', 'every configuration key listed as stored in the database',
               ('node', 'Compare', "item['source'] == 'database'", 'True'),
               ['T-01/manifest/lists_keys_stored_in_the_database',
                'T-02/config/defaults_are_not_frozen_into_the_database'], ['config', 'format', 'preview']),
    '31': spec('main.py', 'api_sync_export', 'saved persona not exported',
               ('if', 'saved_prompt and saved_prompt.strip()', None, 'False'),
               ['T-01/persona/saved_persona_exported', 'T-02/persona/persona_comes_back'],
               ['persona', 'format']),
    '32': spec('main.py', 'api_sync_export', 'model binding exported without its name',
               ('node', 'Call', "extras['provider_models'].get(conv.get('provider_model_id'))", 'None'),
               ['T-01/binding/conversation_names_its_model', 'T-06/same-name/bound_to_the_model_of_the_same_name'],
               ['binding', 'format', 'receipt']),
    '33': spec('database.py', 'get_backup_export_extras', 'categories not exported',
               ('node', 'ListComp', '[dict(row) for row in categories]', '[]'),
               ['T-01/categories/exported_by_name', 'T-02/category/categories_restored_by_name',
                'T-02/state:categorised/row_is_identical', 'T-05/collision/memory_follows_the_name_not_the_number'],
               ['category', 'format', 'receipt', 'identity', 'rerun', 'preview']),
    # ---- backup_bundle.py: the package checked as a whole --------------------------------------
    '34': spec('backup_bundle.py', 'check_package', 'a list member may be anything',
               ('if', 'name in decoded and (not isinstance(decoded[name], list))', None, 'False'),
               rejected('memories-not-a-list', 'projects-not-a-list', 'conversations-not-a-list',
                        'categories-not-a-list') + ['T-10/broken-package/preview_rejects_it_too'], ['preflight']),
    '35': spec('backup_bundle.py', 'check_package', 'an object member may be anything',
               ('if', 'name in decoded and (not isinstance(decoded[name], dict))', None, 'False'),
               rejected('config-not-an-object', 'settings-not-an-object'), ['preflight']),
    '36': spec('backup_bundle.py', 'check_package', 'persona member not checked',
               ('if', "not isinstance(holder, dict) or not isinstance(holder.get('content'), str)", None, 'False'),
               rejected('persona-not-an-object', 'persona-content-not-text'), ['preflight']),
    '37': spec('backup_bundle.py', 'check_package', 'a manifest that is not an object accepted',
               ('if', 'not isinstance(manifest, dict)', None, 'False'),
               rejected('manifest-not-an-object'), ['preflight']),
    '38': spec('backup_bundle.py', 'check_package', 'a boolean accepted as the manifest version',
               ('if', 'not _is_int(version)', None, 'False'),
               rejected('manifest-version-bool'), ['preflight']),
    '39': spec('backup_bundle.py', 'check_package', 'a newer manifest version accepted',
               ('if', 'version != MANIFEST_VERSION', None, 'False'),
               rejected('manifest-newer'), ['preflight']),
    '40': spec('backup_bundle.py', 'check_package', 'manifest counts not compared with the members',
               ('if', 'member_count(name, decoded[name]) != count', None, 'False'),
               rejected('manifest-count-short'), ['preflight']),
    '41': spec('backup_bundle.py', 'check_package', 'a member the manifest lists may be missing or unknown',
               ('if', 'name not in decoded', None, 'False'),
               rejected('manifest-missing-member', 'manifest-unknown-member'), ['preflight']),
    '42': spec('backup_bundle.py', 'check_package', 'a data member the manifest does not list accepted',
               ('if', 'name in decoded and name not in contents', None, 'False'),
               rejected('member-not-in-manifest'), ['preflight']),
    '43': spec('backup_bundle.py', 'check_package', 'the list of stored configuration keys not checked',
               ('if', 'not isinstance(config_keys, list) or any((not isinstance(key, str) for key in config_keys))', None, 'False'),
               rejected('manifest-keys-not-a-list'), ['preflight']),
    # ---- backup_bundle.py: one entry at a time ---------------------------------------------------
    '44': spec('backup_bundle.py', 'normalize_memory', 'a memory without text accepted',
               ('if', 'not isinstance(content, str) or not content.strip()', None, 'False'),
               skipped('no-content', 'null-content', 'number-content', 'blank-content'), ['entries']),
    '45': spec('backup_bundle.py', 'normalize_memory', 'a blank memory accepted',
               ('if', 'not isinstance(content, str) or not content.strip()', None, 'not isinstance(content, str)'),
               skipped('blank-content'), ['entries']),
    '46': spec('backup_bundle.py', 'normalize_memory', 'a malformed state value ignored instead of refused',
               ('handler', 'continue'),
               skipped('importance', 'bool-importance', 'title', 'date', 'flag', 'hashes'), ['entries']),
    '47': spec('backup_bundle.py', 'normalize_memory', 'a malformed uid accepted',
               ('if', 'uid is not None and (not isinstance(uid, str) or not UID_PATTERN.match(uid))', None, 'False'),
               skipped('uid'), ['entries']),
    '48': spec('backup_bundle.py', 'RestoreReceipt.skip', 'the list of skipped entries is not capped',
               ('if', 'len(self.details) >= REJECTED_DETAILS_LIMIT', None, 'False'),
               ['T-08/cap/details_capped_and_flagged'], ['entries']),
    # ---- main.py: the restore route ----------------------------------------------------------------
    '49': spec('main.py', 'api_sync_import_backup', 'a uid that appears twice is restored',
               ('if', "not code and fields['uid'] in repeated", None, 'False'),
               skipped('twin-a', 'twin-b'), ['entries']),
    '50': spec('main.py', 'api_sync_import_backup', 'malformed projects not screened before writing',
               ('if', 'code', "'projects'", 'False'),
               ['T-08/projects/bad_projects_named', 'T-08/projects/receipt_counts',
                'T-08/projects/good_projects_before_and_after_a_bad_one'], ['entries', 'preview']),
    '51': spec('main.py', 'api_sync_import_backup', 'malformed conversations not screened before writing',
               ('if', 'code', "'conversations'", 'False'),
               ['T-08/conversations/bad_conversations_named', 'T-08/conversations/receipt_counts'],
               ['entries']),
    '52': spec('main.py', 'api_sync_import_backup', 'memories written without a savepoint each',
               ('with', 'conn.transaction()', 'restore_memory_from_backup', 'asyncio.Lock()'),
               ['T-12/failure/failed_memory_is_named_and_the_rest_are_written'], ['rerun']),
    '53': spec('main.py', 'api_sync_import_backup', 'categories of the package looked up by number in the target',
               ('node', 'Assign', 'category = category_ids.get(category)', 'category = category'),
               ['T-05/collision/memory_follows_the_name_not_the_number',
                'T-05/dangling/number_absent_from_the_package_is_never_looked_up_in_the_target'],
               ['category', 'rerun', 'identity', 'receipt', 'state', 'preview']),
    '54': spec('main.py', 'api_sync_import_backup', 'old package: a category number that does not exist is used',
               ('node', 'UnaryOp', 'not await backup_category_exists(conn, category)', 'False'),
               ['T-05/legacy-missing/memory_is_kept_without_a_category',
                'T-05/legacy-missing/receipt_notes_the_lost_category'], ['category']),
    '55': spec('main.py', 'api_sync_import_backup', 'a lost category is not reported',
               ('if', 'category is None', None, 'False'),
               ['T-05/legacy-missing/receipt_notes_the_lost_category',
                'T-05/dangling/number_absent_from_the_package_is_never_looked_up_in_the_target'], ['category']),
    '56': spec('main.py', 'api_sync_import_backup', 'an unbound model is not reported',
               ('if', 'unbound', None, 'False'),
               ['T-02/binding/unbinding_is_reported', 'T-06/ambiguous/two_providers_of_one_name_bind_nothing'],
               ['binding', 'preview']),
    '57': spec('main.py', 'api_sync_import_backup', 'preview writes projects',
               ('if', 'not dry_run', 'sync_upsert_project', 'True'),
               ['T-10/empty/preview_writes_nothing', 'T-10/bad-entries/preview_names_what_would_be_skipped'],
               ['preview', 'receipt']),
    '58': spec('main.py', 'api_sync_import_backup', 'preview writes conversations',
               ('if', 'not dry_run', 'restore_conversation_from_backup', 'True'),
               ['T-10/empty/preview_writes_nothing'], ['preview', 'receipt']),
    '59': spec('main.py', 'api_sync_import_backup', 'preview commits memories and categories',
               ('if', 'dry_run', 'rollback', 'False'),
               ['T-10/empty/preview_writes_nothing'], ['preview', 'receipt']),
    '60': spec('main.py', 'api_sync_import_backup', 'preview writes configuration',
               ('if', 'not dry_run', 'set_config', 'True'),
               ['T-10/empty/preview_writes_nothing'], ['preview']),
    '61': spec('main.py', 'api_sync_import_backup', 'preview writes the persona',
               ('if', "prompt_state in ('restored', 'overwritten') and (not dry_run)", None,
                "prompt_state in ('restored', 'overwritten')"),
               ['T-07/different/preview_of_a_replacement_changes_nothing', 'T-10/empty/preview_writes_nothing'],
               ['preview', 'persona']),
    '62': spec('main.py', 'api_sync_import_backup', 'a preview answers as if it had restored',
               ('node', 'IfExp', "'preview' if dry_run else 'ok'", "'ok'"),
               ['T-10/empty/preview_answers_preview'], ['preview']),
    '63': spec('main.py', 'api_sync_import_backup', 'a different persona in the target is replaced without being asked',
               ('if', 'overwrite_system_prompt', None, 'True'),
               ['T-07/different/existing_persona_is_kept', 'T-07/different/receipt_says_it_was_kept'], ['persona']),
    '64': spec('main.py', 'api_sync_import_backup', 'a blank persona in the target counts as a persona',
               ('if', "not (current_prompt or '').strip()", None, 'current_prompt is None'),
               ['T-07/blank-target/blank_counts_as_empty'], ['persona']),
    '65': spec('main.py', 'api_sync_import_backup', 'keys the manifest does not list are written',
               ('if', 'key not in listed_keys', None, 'False'),
               ['T-07/config/unlisted_keys_not_written', 'T-02/config/defaults_are_not_frozen_into_the_database'],
               ['config', 'preview']),
    '66': spec('main.py', 'api_sync_import_backup', 'an empty secret overwrites a stored one',
               ('if', "value == '' and key in CONFIG_SCHEMA and (CONFIG_SCHEMA[key][3] == 'secret')", None, 'False'),
               ['T-07/config/empty_secret_never_overwrites_a_key', 'T-02/config/secret_is_asked_for_not_restored'],
               ['config', 'preview']),
    '67': spec('main.py', 'api_sync_import_backup', 'old package: empty values are written',
               ('if', 'not val', None, 'False'),
               ['T-07/legacy-config/old_package_writes_every_non_empty_value'], ['config', 'legacy']),
    '68': spec('main.py', 'api_sync_import_backup', 'a refused configuration value is not reported',
               ('if', 'not config_value_acceptable(key, value)', None, 'False'),
               ['T-07/config/receipt_counts'], ['config']),
    '69': spec('main.py', 'api_sync_import_backup', 'configuration that is already the same is reported as written',
               ('if', 'stored_config.get(key) != value', None, 'True'),
               ['T-03/twice/configuration_reported_unchanged'], ['config', 'preview']),
    # ---- second pass: assertions no knife above reaches ------------------------------------------
    '70': spec('backup_bundle.py', 'normalize_memory', 'an entry that is not an object is not screened',
               ('if', 'not isinstance(entry, dict)', None, 'False'),
               skipped('text'), ['entries', 'receipt']),
    '71': spec('backup_bundle.py', 'normalize_memory', 'a category number that is not a number accepted',
               ('if', 'category is not None and (not _is_int(category))', None, 'False'),
               skipped('category'), ['entries']),
    '72': spec('main.py', 'api_sync_import_backup', 'a memory refused for its project is not named in the receipt',
               ('node', 'Expr', "receipt.skip('memories', index, 'invalid_project_id')", 'pass'),
               skipped('scope'), ['entries']),
    '73': spec('main.py', 'api_sync_import_backup', 'the model number in the package is written as it is',
               ('node', 'Assign', "conv['provider_model_id'] = bound_model_id",
                "conv.setdefault('provider_model_id', bound_model_id)"),
               ['T-02/binding/bound_conversation_is_not_lost', 'T-06/collision/never_bound_to_another_model'],
               ['binding', 'receipt', 'preview', 'rerun']),
    '74': spec('main.py', 'api_sync_import_backup', 'the persona is never brought back into an empty target',
               ('node', 'Assign', "prompt_state = 'restored'", "prompt_state = 'kept_existing'"),
               ['T-07/empty-target/restored', 'T-09/good/well_formed_package_is_written'], ['persona', 'preflight']),
    '75': spec('main.py', 'api_sync_import_backup', 'the same persona is reported as a different one',
               ('if', 'current_prompt == incoming_prompt', None, 'False'),
               ['T-07/same/unchanged'], ['persona']),
    '76': spec('backup_bundle.py', 'RestoreReceipt.__init__', 'a package without a persona is not reported as such',
               ('node', 'Constant', "'absent'", "'unchanged'"),
               ['T-07/absent/package_without_persona_changes_nothing'], ['persona', 'receipt', 'legacy']),
    '77': spec('main.py', 'api_sync_import_backup', 'a new package is restored under the old configuration rule',
               ('if', 'listed_keys is None', None, 'True'),
               ['T-07/config/listed_keys_written_including_a_cleared_one', 'T-07/config/unlisted_keys_not_written'],
               ['config', 'preview']),
    '78': spec('backup_bundle.py', 'check_package', 'the manifest counts need not be there',
               ('if', 'not isinstance(contents, dict) or any((not isinstance(name, str) or not _is_int(count) '
                      'or count < 0 for name, count in contents.items()))', None, 'False'),
               ['T-09/manifest-contents-missing/rejected_and_nothing_written'], ['preflight']),
    '79': spec('backup_bundle.py', 'check_package', 'an old package is described as a new one',
               ('node', 'IfExp', "'manifest' if manifest is not None else 'legacy'", "'manifest'"),
               ['T-11/no-metadata/receipt_calls_it_legacy'], ['legacy', 'receipt']),
    '80': spec('main.py', 'api_sync_import_backup', 'an unreadable member is an internal error, not a refused package',
               ('node', 'Tuple', '(json.JSONDecodeError, UnicodeDecodeError)', '(KeyError,)'),
               [f'T-09/{kind}-{member}/rejected_and_nothing_written' for kind in ('bad-json', 'non-utf8')
                for member in ('late-member', 'manifest', 'categories', 'persona')], ['preflight']),
    '81': spec('backup_bundle.py', 'RestoreReceipt.skip', 'a skipped entry is reported by its code alone',
               ('node', 'Call', 'reject_message(code)', 'code'),
               ['T-08/memories/every_skipped_entry_says_why_in_words'], ['entries']),
}


def find_if(nodes, test, call):
    def has_call(node):
        if call is None:
            return True
        for inner in ast.walk(ast.Module(body=node.body, type_ignores=[])):
            if isinstance(inner, ast.Call):
                func = inner.func
                name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ''
                if name == call or any(isinstance(a, ast.Constant) and repr(a.value) == call for a in inner.args[:1]):
                    return True
        return False
    return one(n for n in nodes if (isinstance(n, ast.If) and text(n.test) == test and has_call(n))
               or (call is None and isinstance(n, ast.IfExp) and text(n.test) == test))


def blob(path):
    """The blob of a tracked file at HEAD; None on a tree where it does not exist yet (stage A)."""
    try:
        return git('rev-parse', 'HEAD:' + path)
    except subprocess.CalledProcessError:
        return None


def mutate(number, source):
    rule = CASES[number]
    how = rule['how']
    tree = ast.parse(source)
    fn = None if rule['scope'] == '<module>' else function(tree, rule['scope']) if '.' not in rule['scope'] else None
    if '.' in rule['scope']:
        owner, method = rule['scope'].split('.')
        cls = one(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == owner)
        fn = one(n for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == method)
    nodes = list(ast.walk(tree)) if fn is None else list(lexical_nodes(fn))
    kind = how[0]
    if kind == 'lit':
        node = one(n for n in nodes if isinstance(n, ast.Constant) and isinstance(n.value, str)
                   and all(fragment in n.value for fragment in how[1]))
        edit = literal_edit(node, how[2], how[3])
    elif kind == 'node':
        edit = (one(n for n in nodes if type(n).__name__ == how[1] and text(n) == how[2]), how[3])
    elif kind == 'if':
        edit = (find_if(nodes, how[1], how[2]).test, how[3])
    elif kind == 'with':
        block = one(n for n in nodes if isinstance(n, ast.AsyncWith) and len(n.items) == 1
                    and text(n.items[0].context_expr) == how[1]
                    and calls(ast.walk(ast.Module(body=n.body, type_ignores=[])), how[2]))
        edit = (block.items[0].context_expr, how[3])
    elif kind == 'handler':
        handler = one(n for n in nodes if isinstance(n, ast.ExceptHandler))
        edit = (one(n for n in handler.body if isinstance(n, ast.Return)), how[1])
    elif kind == 'before':
        node = one(n for n in nodes if isinstance(n, ast.Expr) and text(n) == how[1])
        edit = (node, how[2] + '; ' + ast.get_source_segment(source, node))
    elif kind == 'column':
        columns = one(n for n in tree.body if isinstance(n, ast.Assign) and len(n.targets) == 1
                      and isinstance(n.targets[0], ast.Name) and n.targets[0].id == '_BACKUP_MEMORY_COLUMNS')
        # Naming "content" twice is harmless; the column simply stops travelling.
        edit = (one(e for e in columns.value.elts if isinstance(e, ast.Constant) and e.value == how[1]), "'content'")
    else:
        raise ValueError('no mutation kind ' + kind)
    source = replace(source, *edit)
    ast.parse(source)
    return source, 1


def git(*args):
    return subprocess.check_output(['git', *args], cwd=ROOT, text=True).strip()


def dirty():
    return git('status', '--porcelain', '--untracked-files=all', '--', '.',
               ':(exclude)scripts/sdk_probe/node_modules')


def run_guards(root, folder, label):
    target = folder / (label + '.json')
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1', KIWI_BK1_REPORT=str(target))
    target.unlink(missing_ok=True)
    try:
        proc = subprocess.run([sys.executable, '-B', str(root / GUARD)], cwd=root, env=env,
                              capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=900)
        (folder / (label + '.log')).write_text(proc.stdout + proc.stderr, encoding='utf-8')
        return proc.returncode, json.loads(target.read_text(encoding='utf-8')) if target.exists() else None
    except subprocess.TimeoutExpired:
        (folder / (label + '.log')).write_text('guard timed out after 900s\n', encoding='utf-8')
        return 124, None


def identities(report, key):
    return {row['id'] for row in report.get(key, [])}


def complete(report, baseline=None):
    if not report or {r.get('group') for r in report.get('assertions', [])} != GROUPS:
        return False
    for key, count_key in (('arms', 'counts'), ('assertions', 'assertion_counts')):
        rows = report.get(key, [])
        if len(identities(report, key)) != len(rows) or not rows:
            return False
        counts = {s: sum(r['status'] == s for r in rows) for s in ('PASS', 'FAIL', 'ERROR')}
        if sum(counts.values()) != len(rows) or counts != report.get(count_key) or counts['ERROR']:
            return False
        if baseline and identities(report, key) != identities(baseline, key):
            return False
    for row in report['assertions']:
        tags = row.get('tags')
        if not isinstance(tags, list) or len(tags) != len(set(tags)) or not set(tags) <= TAG_DICTIONARY:
            return False
        if row['status'] == 'FAIL' and row.get('failure_kind') != 'AssertionError':
            return False
    if baseline:
        expected = {r['id']: r['tags'] for r in baseline['assertions']}
        if any(r['tags'] != expected[r['id']] for r in report['assertions']):
            return False
    return report.get('disposable_database_removed') is True


def expand(rule, report):
    known = identities(report, 'assertions')
    mandatory = set(rule['M'])
    allowed = set(rule['explicit_A'])
    if not mandatory or not (mandatory | allowed) <= known:
        raise ValueError('contract assertion IDs absent: ' + repr(sorted((mandatory | allowed) - known)))
    for row in report['assertions']:
        if set(rule['A_tags']) & set(row['tags']):
            allowed.add(row['id'])
    return mandatory, allowed


def main(output, only=None):
    output = Path(output).resolve()
    if output.is_relative_to(ROOT):
        raise ValueError('evidence output must be outside checkout')
    output.parent.mkdir(parents=True, exist_ok=True)
    folder = output.parent / (output.stem + '-runs')
    folder.mkdir(exist_ok=True)
    ledger = dict(ticket='KIWI-BACKUP-01', base=BASE, head=git('rev-parse', 'HEAD'),
                  source_blobs={p: blob(p) for p in TRACKED}, knives=[])
    if dirty():
        ledger['status'] = 'DIRTY_CHECKOUT'
        output.write_text(json.dumps(ledger, indent=2) + '\n', encoding='utf-8')
        return 2
    archive = subprocess.check_output(['git', '-c', 'core.autocrlf=false', 'archive', 'HEAD'], cwd=ROOT)
    with tempfile.TemporaryDirectory(prefix='kiwi-bk1-knives-') as tmp:
        root = Path(tmp)
        with tarfile.open(fileobj=io.BytesIO(archive)) as pack:
            pack.extractall(root, filter='data')
        rc, baseline = run_guards(root, folder, 'preflight')
        valid = complete(baseline)
        green = rc == 0 and valid and baseline['assertion_counts']['FAIL'] == 0
        ledger['preflight'] = dict(returncode=rc, complete=valid, green=green,
                                   counts=(baseline or {}).get('counts'),
                                   assertion_counts=(baseline or {}).get('assertion_counts'))
        originals = {p: (root / p).read_text(encoding='utf-8') if (root / p).exists() else None for p in MUTATED}
        for number, rule in CASES.items():
            if only and number not in only:
                continue
            entry = dict(id='K-' + number, **{k: v for k, v in rule.items() if k != 'how'}, how=list(rule['how'][:1]),
                         returncode=None, behavioural=False, environmental=[], actual_FAIL=[])
            ledger['knives'].append(entry)
            try:
                if valid:
                    mandatory, allowed = expand(rule, baseline)
                    entry.update(M=sorted(mandatory), A=sorted(allowed))
                else:
                    entry['A'] = []
                if originals[rule['file']] is None:
                    raise AnchorLost('file does not exist on this tree')
                changed, hits = mutate(number, originals[rule['file']])
                entry['anchors'] = hits
            except AnchorLost as exc:
                entry.update(status='ANCHOR_LOST', reason=str(exc))
                continue
            except Exception as exc:
                entry.update(status='DEFINITION_ERROR', environmental=[type(exc).__name__], reason=str(exc))
                continue
            if not green:
                entry['status'] = 'PREFLIGHT_NOT_GREEN_NO_MUTATIONS'
                continue
            target = root / rule['file']
            try:
                target.write_text(changed, encoding='utf-8', newline='\n')
                code, result = run_guards(root, folder, 'K-' + number)
                equal_ids = complete(result, baseline)
                failures = {r['id'] for r in (result or {}).get('assertions', []) if r['status'] == 'FAIL'}
                errors = [r['id'] for r in (result or {}).get('assertions', []) if r['status'] == 'ERROR']
                environmental = errors or ([] if equal_ids else ['incomplete_or_changed_identity_set'])
                red = code == 1 and equal_ids and mandatory <= failures <= mandatory | allowed
                status = ('RED' if red else
                          'OVERREACH' if equal_ids and failures - (mandatory | allowed) else 'NOT_KILLED')
                entry.update(status=status, returncode=code, behavioural=red, environmental=environmental,
                             identity_sets_equal=equal_ids, actual_FAIL=sorted(failures),
                             missing_M=sorted(mandatory - failures),
                             outside_M_A=sorted(failures - (mandatory | allowed)))
            finally:
                target.write_text(originals[rule['file']], encoding='utf-8', newline='\n')
        if green:
            code, restored = run_guards(root, folder, 'restored')
            ledger['restored_returncode'] = code
            ledger['restored_identity_sets_equal'] = complete(restored, baseline)
        else:
            ledger['restored_returncode'] = None
        ledger['temporary_sources_restored'] = all(
            (root / p).read_text(encoding='utf-8') == s for p, s in originals.items() if s is not None)
    statuses = [e['status'] for e in ledger['knives']]
    passed = (green and all(s == 'RED' for s in statuses) and ledger['restored_returncode'] == 0
              and ledger['restored_identity_sets_equal'])
    ledger['status'] = ('PASS' if passed else
                        'STAGE_A_ANCHOR_LOST' if valid and rc == 1 and all(s == 'ANCHOR_LOST' for s in statuses)
                        else 'FAIL')
    ledger['counts'] = {s: statuses.count(s) for s in sorted(set(statuses))}
    ledger['checkout_clean_after'] = not bool(dirty())
    if not ledger['checkout_clean_after']:
        ledger['status'] = 'CHECKOUT_CHANGED'
        passed = False
    output.write_text(json.dumps(ledger, ensure_ascii=True, indent=2) + '\n', encoding='utf-8')
    for e in ledger['knives']:
        print(e['id'], e['status'])
    print('SUMMARY ' + json.dumps({'status': ledger['status'], 'counts': ledger['counts']}, sort_keys=True))
    return 0 if passed else 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True)
    parser.add_argument('--only', nargs='*', help='run a subset while developing; a ledger made this way is not evidence')
    args = parser.parse_args()
    raise SystemExit(main(args.output, set(args.only) if args.only else None))
