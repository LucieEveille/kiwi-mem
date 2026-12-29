#!/usr/bin/env python3
"""KIWI-PROJ-02: one hundred and one AST mutations with an explicit must-fail set M and a tagged allowed set A.

Every knife removes one piece of the ticket (a scope filter, a validation, a
counter, a column) from a git-archive copy of HEAD and re-runs
scripts/test_kiwi_proj_02.py. A knife is RED only when

    M  <=  assertions that failed  <=  M | A

M is written out by assertion ID. A is M plus every assertion carrying one of
the knife's tags; no prefix matching widens M. Anchors are located on any tree,
so on the base tree (before the implementation) every knife reports
ANCHOR_LOST, which is evidence and never RED. Mutations run only after a green
preflight. The active checkout is never modified. Requires the same loopback
disposable PostgreSQL configuration as the guard.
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

ROOT = Path(__file__).resolve().parents[1]
BASE = 'd7ba11e'
GUARD = 'scripts/test_kiwi_proj_02.py'
GROUPS = {f'T-{i:02d}' for i in range(19)}
TAG_DICTIONARY = {'global-material', 'project-extract', 'project-material', 'project-save', 'cadence',
                  'manual', 'gate-off', 'rollback', 'listing', 'mcp-recent', 'mcp-search', 'project-search',
                  'vector-scope', 'narrow-search',
                  'digest', 'backup',
                  'contrast', 'reader', 'static', 'http', 'regenerate', 'control'}
MUTATED = ('main.py', 'database.py', 'daily_digest.py', 'mcp_server.py', 'config.py',
           'admin-panel/js/config-schema.js')
TRACKED = [*MUTATED, GUARD, 'scripts/kiwi_proj_02_knives.py', 'scripts/test_kiwi_safety_sync.py',
           'scripts/fixtures/kiwi_w2_05b_baseline.json', '.github/workflows/ci.yml']


def ids(group, paths, checks):
    return [f'{group}/{path}/{check}' for path in paths for check in checks]


def spec(file, scope, locator, must, tags=(), allowed=()):
    return dict(file=file, scope=scope, locator=locator, M=list(must), explicit_A=list(allowed),
                A_tags=list(tags))


GLOBAL_CORE = (ids('T-01', ('metadata', 'payload'), ['global_material_excludes_project_rows'])
               + ['T-01/interval/global_window_is_global_turns'])
PROJECT_CORE = ids('T-02', ('metadata', 'payload'), ['material_only_project_rows'])
BAD_SCOPES = ('number', 'list', 'object', 'true', 'blank', 'too-long')
PROJECT_SEARCH_KEYWORD = ids('T-17', ['crowded'], ['project_hits_survive_many_global_hits',
                                                    'paging_walks_the_projects_hits'])
PROJECT_SEARCH_VECTOR = ids('T-17', ['vector'], ['project_hits_survive_many_closer_global_hits',
                                                 'project_hits_survive_when_keywords_match_too'])
VECTORS_ON = 'T-17/vectors-on/'
NARROW_KINDS = ('category', 'importance')


def narrow_ids(path, routes, scopes=('project', 'global'), kinds=NARROW_KINDS, recall=False):
    found = [f'T-17/{path}/{route}{scope}_{kind}_hits_survive_the_rest'
             for route in routes for scope in scopes for kind in kinds]
    if recall:
        found += [f'T-17/{path}/{scope}_{kind}_recall_is_the_returned_rows' for scope in scopes for kind in kinds]
    return found


NARROW_KEYWORD = narrow_ids('narrow', [''], recall=True)
NARROW_VECTOR = narrow_ids('narrow-vectors', ['vector_route_'])
NARROW_BOTH = narrow_ids('narrow-vectors', ['both_routes_'])
REGEN_FOLLOWS = (ids('T-18', ('moved-in:metadata', 'moved-in:payload'),
                     ['whole_turn_follows_the_conversation_into_the_project', 'global_extraction_never_reads_it',
                      'the_project_reads_it'])
                 + ['T-18/moved-in:earlier-turns/only_the_regenerated_turn_moves',
                    'T-18/moved-in:automatic/later_global_extraction_never_reads_it',
                    'T-18/moved-in:trigger/the_regenerated_turn_is_extracted_into_the_project',
                    'T-18/moved-in:http/the_real_entry_writes_the_whole_turn_into_the_project',
                    'T-18/project-to-project/whole_turn_follows_the_conversation',
                    'T-18/project-to-project/the_old_project_no_longer_reads_it',
                    'T-18/deleted-project/whole_turn_is_written_like_any_other_turn_of_that_conversation'])
OUT_OF_RANGE_CATEGORY = (ids('T-10', ['out-of-range:search'], ['category_above_integer_range_finds_nothing',
                                                               'category_below_integer_range_finds_nothing'])
                         + ['T-10/out-of-range:list/category_above_integer_range_finds_nothing'])
OUT_OF_RANGE_IMPORTANCE = (ids('T-10', ['out-of-range:search'], ['min_importance_above_integer_range_finds_nothing',
                                                                 'min_importance_far_above_integer_range_finds_nothing'])
                           + ['T-10/out-of-range:project-search/min_importance_above_integer_range_finds_nothing'])

# Assertion IDs are fixed here; tags only ever widen the allowed set.
CASES = {
    # ---- database.py: the scoped ledger reader -------------------------------------------
    '01': spec('database.py', '_ledger_scope_predicate', 'global branch Return; reads every row',
               GLOBAL_CORE + ['T-15/global/known_global_rows_only', 'T-16/global/material_excludes_project_rows'],
               ['global-material', 'reader']),
    '02': spec('database.py', '_ledger_scope_predicate', 'project branch Return; any project instead of this one',
               ['T-03/a/material_is_a_only', 'T-03/b/material_is_b_only', 'T-15/project/other_project'],
               ['project-material', 'project-extract', 'reader']),
    '03': spec('database.py', '<module>', 'CONVERSATIONS_NOT_PROJECT_SCOPE Assign; gate-off read takes project rows',
               ['T-08/global/known_project_rows_never_reach_global', 'T-08/manual/known_project_rows_never_reach_global',
                'T-15/unattributed/everything_but_known_project_rows'], ['gate-off', 'reader']),
    '04': spec('database.py', '_validate_ledger_scope', 'final Raise; malformed scopes accepted',
               ['T-15/invalid/malformed_scope_raises'], ['reader']),
    '05': spec('database.py', 'get_recent_conversation', 'where Assign under ledger_scope If; filter dropped',
               GLOBAL_CORE + PROJECT_CORE + ['T-15/global/known_global_rows_only', 'T-15/project/own_rows_only',
                                             'T-15/limit/limit_counts_rows_of_the_scope'],
               ['global-material', 'project-material', 'reader', 'gate-off']),
    '06': spec('database.py', 'get_recent_memories', 'SELECT literal; m.project_id column dropped',
               ['T-10/default/rows_carry_project_id'], ['listing']),
    # ---- main.py: which part of the ledger an extraction reads --------------------------
    '07': spec('main.py', '_extraction_ledger_scope', 'gate-on IfExp; global also reads unattributed rows',
               ['T-04/unverified/unknown_rows_not_in_global_material'], ['global-material']),
    '08': spec('main.py', '_extraction_ledger_scope', 'project Return; project extraction reads global rows',
               PROJECT_CORE + ['T-03/a/material_is_a_only', 'T-06/moved-in/project_material_excludes_global_period'],
               ['project-material', 'project-extract']),
    '09': spec('main.py', '_snapshot_extraction_material', 'snapshot Call ledger_scope keyword removed',
               GLOBAL_CORE + PROJECT_CORE + ['T-14/call-detector/every_material_read_names_its_scope'],
               ['global-material', 'project-material', 'static']),
    '10': spec('main.py', 'process_memories_background', '_extract_and_save_batch Call ledger_scope keyword removed',
               GLOBAL_CORE + PROJECT_CORE + ['T-14/call-detector/every_material_read_names_its_scope'],
               ['global-material', 'project-material', 'static']),
    # ---- main.py: project turns extract, behind two switches ----------------------------
    '11': spec('main.py', 'process_memories_background', 'skip_project If test; every project turn skips',
               ids('T-02', ('metadata', 'payload'), ['project_turn_extracts'])
               + ids('T-16', ('project:metadata', 'project:payload'), ['extracts_into_project']),
               ['project-extract']),
    '12': spec('main.py', 'process_memories_background', 'project_memory_extract_enabled Await; rollback switch ignored',
               ['T-09/off/project_turn_skips'], ['rollback']),
    '13': spec('main.py', 'process_memories_background', 'skip_project BoolOp; ledger gate no longer required',
               ['T-08/project/project_turn_skips_while_gate_off'], ['gate-off']),
    # ---- main.py: cadence ---------------------------------------------------------------
    '14': spec('main.py', 'process_memories_background', 'project counter Subscript key; all projects share one count',
               ['T-05/separate/project_counts_only_its_own_turns', 'T-05/separate/five_mixed_turns_no_extraction'],
               ['cadence', 'project-extract'], ['T-05/separate/global_third_turn_extracts']),
    '15': spec('main.py', 'process_memories_background', 'project_scope If in counter block; project turns push the global count',
               ['T-05/separate/global_counts_only_global_turns', 'T-05/separate/five_mixed_turns_no_extraction'],
               ['cadence', 'project-extract'], ['T-05/separate/global_third_turn_extracts']),
    '16': spec('main.py', 'process_memories_background', 'project failure-restore Assign removed',
               ['T-05/failure/failed_project_retries_on_next_turn'], ['cadence']),
    '17': spec('main.py', 'process_memories_background', 'is_regenerate If in project counter; regenerate counts as a turn',
               ['T-05/regenerate/regenerate_does_not_advance_project'], ['cadence']),
    # ---- main.py: contrast pool ---------------------------------------------------------
    '18': spec('main.py', 'process_memories_background', 'global get_recent_memories visible_scope keyword removed',
               ['T-13/global/pool_excludes_project_memories'], ['contrast']),
    '19': spec('main.py', 'api_extract_now', 'global get_recent_memories visible_scope keyword removed',
               ['T-13/manual-global/pool_excludes_project_memories'], ['contrast']),
    # ---- main.py: manual extraction -----------------------------------------------------
    '20': spec('main.py', 'api_extract_now', 'snapshot Call ledger_scope keyword removed',
               ['T-07/global/reads_global_material_only', 'T-07/project/reads_that_project_only',
                'T-14/call-detector/every_material_read_names_its_scope',
                'T-14/call-detector/both_material_reads_present_and_scoped'],
               ['manual', 'global-material', 'project-material', 'static']),
    '21': spec('main.py', 'api_extract_now', '_project_exists Await; unknown project accepted',
               ['T-07/bad:missing/rejected_before_any_extraction', 'T-07/deleted-project/rejected'], ['manual']),
    '22': spec('main.py', 'api_extract_now', 'isinstance Call; non-string ID no longer refused as invalid',
               ids('T-07', ('bad:number', 'bad:list'), ['rejected_before_any_extraction']), ['manual']),
    # ---- main.py: listing ---------------------------------------------------------------
    '23': spec('main.py', 'debug_memories', 'only_global Assign; scope=global ignored',
               ['T-10/scope=global/global_rows_and_count'] + ids('T-10', ['mcp'], ['public_recent_lists_global_only',
                                                                                'public_recent_total_is_global']),
               ['listing', 'mcp-recent', 'mcp-search']),
    '24': spec('main.py', 'debug_memories', 'only_project Assign; project_id ignored',
               ['T-10/project_id/that_project_rows_and_count', 'T-10/project_id/other_project',
                'T-10/search/project_search_is_that_project'], ['listing', 'project-search', 'narrow-search']),
    '25': spec('main.py', 'debug_memories', 'validation If test; conflicting or unknown scope accepted',
               ids('T-10', ['conflict'], ['global_scope_with_project_id_rejected', 'unknown_scope_rejected']), ['listing']),
    '26': spec('main.py', 'debug_memories', 'count_scope Assign; total counts every scope',
               ['T-10/scope=global/global_rows_and_count', 'T-10/project_id/that_project_rows_and_count',
                'T-10/mcp/public_recent_total_is_global'], ['listing', 'mcp-recent', 'mcp-search']),
    '27': spec('main.py', 'debug_memories', 'row dict project_id key removed',
               ['T-10/default/rows_carry_project_id'], ['listing']),
    '28': spec('mcp_server.py', 'get_recent', 'params Dict scope key removed',
               ids('T-10', ['mcp'], ['public_recent_lists_global_only', 'public_recent_total_is_global']), ['mcp-recent']),
    # ---- daily_digest.py ----------------------------------------------------------------
    '29': spec('daily_digest.py', '_run_daily_digest_impl', 'fragments SELECT literal; project filter removed',
               ['T-11/digest/model_never_sees_project_fragments', 'T-11/digest/project_fragments_untouched',
                'T-11/few/project_fragment_untouched'], ['digest']),
    '30': spec('daily_digest.py', '_render_day_page', 'fragments SELECT literal; project filter removed',
               ['T-11/day-page/outline_excludes_project_fragments'], ['digest']),
    # ---- backup -------------------------------------------------------------------------
    '31': spec('main.py', 'api_sync_export', 'memories SELECT literal; project_id column dropped',
               ['T-12/export/memories_carry_project_id', 'T-12/roundtrip/project_fragment_comes_back_in_its_project'],
               ['backup']),
    '32': spec('main.py', 'api_sync_import_backup', 'save_memory Call project_id keyword removed',
               ['T-12/roundtrip/project_fragment_comes_back_in_its_project', 'T-12/project-absent/never_becomes_global',
                'T-12/project-absent/keeps_its_project', 'T-12/project-absent/not_visible_to_global_search'],
               ['backup']),
    '33': spec('main.py', 'api_sync_import_backup', 'malformed-scope Continue; row restored as global instead',
               ids('T-12', ['bad:' + b for b in BAD_SCOPES], ['malformed_scope_is_skipped_not_made_global']), ['backup']),
    '34': spec('main.py', 'api_sync_import_backup', 'malformed-scope If test; blank or over-long scope kept as written',
               ids('T-12', ['bad:blank', 'bad:too-long'], ['malformed_scope_is_skipped_not_made_global']), ['backup']),
    # ---- rollback switch registration ---------------------------------------------------
    '35': spec('config.py', '<module>', 'CONFIG_SCHEMA project_memory_extract_enabled default literal',
               ['T-09/schema/default_on_and_boolean'] + ids('T-02', ('metadata', 'payload'), ['project_turn_extracts']),
               ['rollback', 'project-extract']),
    '36': spec('admin-panel/js/config-schema.js', '<text>', 'rollback page keys list entry removed',
               ['T-09/schema/panel_lists_the_switch'], ['rollback']),
    # ---- the other direction: a filter that takes too much away --------------------------
    # These turn the "still works" assertions red. A scope that reads nothing would satisfy
    # every isolation assertion above, so each over-filter gets a knife of its own. Their
    # allowed set includes the `control` tag: what an over-filter breaks is, by definition,
    # behaviour that held before the ticket.
    '37': spec('database.py', '_ledger_scope_predicate', 'global branch Return; global extraction reads nothing',
               ids('T-01', ('metadata', 'payload'), ['global_turn_extracts', 'global_material_has_global_turn',
                                                    'saved_rows_are_global'])
               + ['T-07/global/saves_global', 'T-06/moved-out/new_memory_is_global'],
               ['control', 'global-material', 'manual', 'cadence', 'contrast', 'http', 'rollback', 'reader']),
    '38': spec('database.py', '<module>', 'CONVERSATIONS_NOT_PROJECT_SCOPE Assign; gate-off read drops unattributed rows',
               ['T-08/global/still_extracts_from_unattributed_rows'], ['gate-off', 'reader']),
    '39': spec('main.py', 'debug_memories', 'only_global Assign; every listing becomes global-only',
               ['T-10/default/every_scope_as_before', 'T-10/scope=all/every_scope'], ['listing']),
    '40': spec('daily_digest.py', '_run_daily_digest_impl', 'fragments SELECT literal; project filter inverted',
               ['T-11/digest/model_sees_global_fragments', 'T-11/digest/global_fragments_digested',
                'T-11/few/lone_global_fragment_promoted'], ['digest']),
    '41': spec('daily_digest.py', '_render_day_page', 'fragments SELECT literal; project filter inverted',
               ['T-11/day-page/outline_has_global_fragments'], ['digest']),
    '42': spec('main.py', 'api_sync_import_backup', 'no-scope Assign; rows without a project are skipped',
               ids('T-12', ['old-backup'], ['no_project_key_restores_as_global',
                                            'null_or_empty_project_restores_as_global']), ['backup']),
    '43': spec('database.py', 'snapshot_recent_conversation', 'ledger_scope keyword; old signature silently global',
               ['T-15/legacy/old_signature_reads_everything'], ['reader']),
    '44': spec('main.py', '_commit_memory_batch', '_insert_memory_tx Call project_id keyword; project results saved as global',
               ids('T-02', ('metadata', 'payload'), ['saved_with_project_id', 'no_global_memory_created'])
               + ['T-07/project/saves_in_that_project'],
               ['project-save']),
    '45': spec('main.py', 'process_memories_background', 'quarantined_project If test; unverified projects extracted as global',
               ['T-04/unverified/skips_without_reading_material', 'T-04/deleted/conversation_of_deleted_project_skips'],
               ['global-material']),
    '46': spec('database.py', 'get_recent_conversation', 'SELECT ORDER BY; the window takes the oldest rows',
               ['T-15/limit/project_limit_takes_newest'], ['reader', 'global-material', 'project-material'],
               ['T-15/legacy/old_signature_reads_everything']),
    # ---- search: the public MCP tool is global, a project search filters in SQL ----------
    '47': spec('mcp_server.py', 'search_memory', 'params Dict scope key removed',
               ids('T-17', ['mcp-search'], ['blank_query_lists_global_only', 'blank_query_total_is_global',
                                            'worded_query_total_is_global']), ['mcp-search']),
    '48': spec('main.py', 'debug_memories', 'search_memories Call project_only keyword removed',
               ['T-10/search/project_search_is_that_project'] + PROJECT_SEARCH_KEYWORD + PROJECT_SEARCH_VECTOR,
               ['project-search', 'listing', 'narrow-search']),
    '49': spec('database.py', '_keyword_search', 'project_only If test; keyword route keeps global rows',
               ['T-10/search/project_search_is_that_project'] + PROJECT_SEARCH_KEYWORD
               + ['T-17/vector/project_hits_survive_when_keywords_match_too'],
               ['project-search', 'listing', 'narrow-search']),
    '50': spec('database.py', '_vector_search', 'project_only If test; vector route keeps global rows',
               PROJECT_SEARCH_VECTOR, ['project-search', 'narrow-search']),
    '51': spec('database.py', 'search_memories', 'awaited _keyword_search Call project_only keyword removed',
               ['T-10/search/project_search_is_that_project'] + PROJECT_SEARCH_KEYWORD,
               ['project-search', 'listing', 'narrow-search']),
    '52': spec('database.py', 'search_memories', '_vector_search Call project_only keyword removed',
               PROJECT_SEARCH_VECTOR, ['project-search', 'narrow-search']),
    '53': spec('database.py', 'search_memories', 'gathered _keyword_search Call project_only keyword removed',
               ['T-17/vector/project_hits_survive_when_keywords_match_too'], ['project-search', 'narrow-search']),
    '54': spec('main.py', 'debug_memories', 'project_id == "" Compare; a blank project_id is read as absent',
               ids('T-17', ['blank-parameter'], ['blank_project_id_rejected', 'blank_project_id_with_query_rejected']),
               ['listing']),
    '55': spec('main.py', 'debug_memories', 'allowed scope Tuple; a blank scope is read as absent',
               ['T-17/blank-parameter/blank_scope_rejected'], ['listing']),
    '56': spec('main.py', 'debug_memories', 'project search limit keyword; fetches a fixed 200 instead of the page',
               ['T-17/crowded/one_row_page_records_recall_on_that_row_only'], ['project-search']),
    '57': spec('main.py', 'debug_memories', 'project search Await; capped global-plus-project fetch filtered afterwards',
               PROJECT_SEARCH_KEYWORD + PROJECT_SEARCH_VECTOR
               + ids('T-17', ['crowded'], ['recall_recorded_only_on_returned_rows',
                                           'one_row_page_records_recall_on_that_row_only'])
               + narrow_ids('narrow', [''], scopes=['project'], recall=True)
               + narrow_ids('narrow-vectors', ['vector_route_', 'both_routes_'], scopes=['project']),
               ['project-search']),
    # ---- search with vectors on: every route keeps its scope, its page and its recall ----
    '58': spec('database.py', '_vector_search', 'global SELECT loses its scope filter; the vector route returns every scope',
               [VECTORS_ON + 'tool_search_stays_global', VECTORS_ON + 'listing_search_stays_global']
               + narrow_ids('narrow-vectors', ['vector_route_', 'both_routes_'], scopes=['global']), ['vector-scope']),
    '59': spec('database.py', 'search_memories', '_rrf_merge final_limit; the merged route returns the whole candidate pool',
               [VECTORS_ON + 'merged_page_is_one_row_and_recall_is_that_row'], ['project-search']),
    '60': spec('database.py', 'search_memories', 'vec_results Subscript; the vector-only branch returns the whole pool',
               [VECTORS_ON + 'vector_only_page_is_one_row_and_recall_is_that_row'], ['project-search']),
    '61': spec('database.py', 'search_memories', 'kw_results Subscript; the keyword-only branch returns the whole pool',
               [VECTORS_ON + 'keyword_only_page_is_one_row_and_recall_is_that_row'], ['project-search']),
    '62': spec('main.py', 'debug_memories', 'only_project Assign; the project id is trimmed before it is used',
               [VECTORS_ON + 'padded_project_id_is_another_project'], ['project-search', 'listing']),
    '63': spec('database.py', 'search_memories', 'gathered _keyword_search query; a project search with vectors skips keywords',
               [VECTORS_ON + 'project_search_finds_the_row_without_a_vector',
                VECTORS_ON + 'keyword_only_page_is_one_row_and_recall_is_that_row'], ['project-search']),
    # ---- category and minimum importance narrow the search in SQL ------------------------
    '64': spec('main.py', 'debug_memories', 'narrow Dict category_id value; the handler stops passing the category',
               narrow_ids('narrow', [''], kinds=['category'])
               + narrow_ids('narrow-vectors', ['vector_route_', 'both_routes_'], kinds=['category']), ['narrow-search']),
    '65': spec('main.py', 'debug_memories', 'narrow Dict min_importance value; the handler stops passing the importance',
               narrow_ids('narrow', [''], kinds=['importance'])
               + narrow_ids('narrow-vectors', ['vector_route_', 'both_routes_'], kinds=['importance']), ['narrow-search']),
    '66': spec('database.py', 'search_memories', 'awaited _keyword_search Call loses **narrow',
               narrow_ids('narrow', ['']), ['narrow-search']),
    '67': spec('database.py', 'search_memories', '_vector_search Call loses **narrow', NARROW_VECTOR + NARROW_BOTH,
               ['narrow-search']),
    '68': spec('database.py', 'search_memories', 'gathered _keyword_search Call loses **narrow', NARROW_BOTH,
               ['narrow-search']),
    '69': spec('database.py', '_keyword_search', 'category_id If test; the keyword route ignores the category',
               narrow_ids('narrow', [''], kinds=['category'])
               + narrow_ids('narrow-vectors', ['both_routes_'], kinds=['category']), ['narrow-search']),
    '70': spec('database.py', '_keyword_search', 'min_importance If test; the keyword route ignores the importance',
               narrow_ids('narrow', [''], kinds=['importance'])
               + narrow_ids('narrow-vectors', ['both_routes_'], kinds=['importance']), ['narrow-search']),
    '71': spec('database.py', '_vector_search', 'category_id If test; the vector route ignores the category',
               narrow_ids('narrow-vectors', ['vector_route_', 'both_routes_'], kinds=['category']), ['narrow-search']),
    '72': spec('database.py', '_vector_search', 'min_importance If test; the vector route ignores the importance',
               narrow_ids('narrow-vectors', ['vector_route_', 'both_routes_'], kinds=['importance']), ['narrow-search']),
    '73': spec('database.py', '_vector_search', 'project SELECT loses {narrow_sql}',
               narrow_ids('narrow-vectors', ['vector_route_', 'both_routes_'], scopes=['project']), ['narrow-search']),
    '74': spec('database.py', '_vector_search', 'global SELECT loses {narrow_sql}',
               narrow_ids('narrow-vectors', ['vector_route_', 'both_routes_'], scopes=['global']), ['narrow-search']),
    '75': spec('database.py', '_keyword_search', 'SELECT loses {narrow_clause}', NARROW_KEYWORD + NARROW_BOTH,
               ['narrow-search']),
    '76': spec('database.py', 'search_memories', 'project_only-without-project If test; falls back to a global search',
               ['T-17/direct/project_only_without_a_project_is_refused'], ['project-search']),
    '77': spec('main.py', 'debug_memories', 'global search Await; category and importance filtered after the page is cut',
               narrow_ids('narrow', [''], scopes=['global'], recall=True)
               + narrow_ids('narrow-vectors', ['vector_route_', 'both_routes_'], scopes=['global']), ['narrow-search']),
    '78': spec('database.py', '_vector_search', 'project_filter literal; a search that is not project-only loses the global rows',
               [VECTORS_ON + 'search_without_project_only_is_global_plus_project'], ['vector-scope']),
    # ---- database.py: where a regenerated turn is written ---------------------------------
    '79': spec('database.py', '_regen_turn_tx', 'follow If test; a regenerated turn always keeps its old scope',
               REGEN_FOLLOWS, ['regenerate']),
    '80': spec('database.py', '_regen_turn_tx', 'follow If loses "project_id is not None"; a turn follows the conversation out of its project',
               ids('T-18', ['moved-out'], ['the_turn_stays_in_its_project', 'global_extraction_never_reads_it']),
               ['regenerate']),
    '81': spec('database.py', '_regen_turn_tx', 'follow If and Assign; the answer takes whatever scope the request has',
               ids('T-18', ['moved-out'], ['the_turn_stays_in_its_project', 'global_extraction_never_reads_it'])
               + ['T-18/unverified-project/a_claim_that_cannot_be_verified_moves_nothing'], ['regenerate']),
    '82': spec('database.py', '_regen_turn_tx', 'UPDATE removed; only the answer follows and the turn is split',
               ids('T-18', ('moved-in:metadata', 'moved-in:payload'),
                   ['whole_turn_follows_the_conversation_into_the_project', 'question_and_answer_share_one_scope',
                    'global_extraction_never_reads_it', 'the_project_reads_it'])
               + ['T-18/moved-in:earlier-turns/only_the_regenerated_turn_moves',
                  'T-18/moved-in:automatic/later_global_extraction_never_reads_it',
                  'T-18/moved-in:http/the_real_entry_writes_the_whole_turn_into_the_project',
                  'T-18/project-to-project/whole_turn_follows_the_conversation',
                  'T-18/project-to-project/the_old_project_no_longer_reads_it',
                  'T-18/deleted-project/whole_turn_is_written_like_any_other_turn_of_that_conversation'],
               ['regenerate']),
    '83': spec('database.py', '_regen_turn_tx', 'follow If loses "latest_turn is not None"; an answer to a row without scope gets one',
               ['T-18/row-without-scope/a_turn_written_without_scope_keeps_none'], ['regenerate']),
    '84': spec('database.py', '_regen_turn_tx', 'turn UPDATE literal; every turn of the conversation moves',
               ['T-18/moved-in:earlier-turns/only_the_regenerated_turn_moves'], ['regenerate']),
    # ---- main.py: values the database cannot hold -----------------------------------------
    '85': spec('main.py', 'debug_memories', 'NUL BoolOp operand; a project_id with a NUL reaches the query',
               ids('T-10', ['nul'], ['list_project_id_with_nul_rejected', 'search_project_id_with_nul_rejected']),
               ['listing']),
    '86': spec('main.py', 'api_extract_now', 'NUL Compare; a project_id with a NUL reaches the lookup',
               ['T-07/bad:nul/rejected_before_any_extraction'], ['manual']),
    '87': spec('main.py', 'api_extract_now', 'non-object body Return; read as "no project" again',
               ids('T-07', ('body:list', 'body:string', 'body:number', 'body:null'),
                   ['not_an_object_is_rejected_before_any_extraction']), ['manual']),
    '88': spec('main.py', 'chat_completions', 'NUL Compare; a project_id with a NUL reaches scope resolution',
               ['T-16/bad-project/nul_in_project_id_is_rejected_at_the_door'], ['http']),
    '89': spec('main.py', 'debug_memories', 'no_such_category Assign; an out-of-range category reaches the query',
               OUT_OF_RANGE_CATEGORY, ['listing']),
    '90': spec('main.py', 'debug_memories', 'nothing_can_match Assign; an out-of-range importance reaches the query',
               OUT_OF_RANGE_IMPORTANCE, ['narrow-search']),
    '91': spec('main.py', 'debug_memories', 'below-range If test; a far too small importance reaches the query',
               ['T-10/out-of-range:search/min_importance_below_integer_range_filters_nothing'], ['narrow-search']),
    '92': spec('main.py', 'debug_memories', 'total IfExp; an out-of-range category reaches the count',
               OUT_OF_RANGE_CATEGORY, ['listing']),
    # ---- main.py: a batch read twice, and what a project batch may touch ------------------
    '93': spec('main.py', '_extract_and_save_batch', 'ledger_scope keyword value; the second reading has no scope',
               ['T-15/retry:automatic/second_reading_keeps_the_scope'], ['global-material']),
    '94': spec('main.py', 'api_extract_now', 'ledger_scope keyword value; the second reading has no scope',
               ['T-15/retry:manual/second_reading_keeps_the_scope'], ['manual']),
    '95': spec('main.py', '_prepare_memory_batch', 'project scoped_results Assign; a project fact may replace a global memory',
               ['T-15/supersede/a_project_fact_replaces_its_own_project_only'], ['project-save']),
    '96': spec('main.py', 'api_extract_now', 'project get_recent_memories project_id keyword removed',
               ['T-13/manual-project/pool_is_global_plus_own_project'], ['contrast']),
    '97': spec('main.py', 'api_sync_import_backup', 'except body; a memory that cannot be stored is stored again without its project',
               ['T-12/unstorable/never_becomes_global_and_never_stops_the_rest'], ['backup']),
    '98': spec('main.py', 'debug_memories', 'only_project Assign; scope=all drops the project id',
               ['T-10/scope=all/with_project_id_is_that_project'], ['listing']),
    '99': spec('main.py', '_prepare_memory_batch', 'check_memory_duplicate project_id keyword; a project fact is compared with global memories only',
               ['T-15/duplicate/a_project_does_not_store_its_own_fact_twice'], ['project-save']),
    '100': spec('main.py', 'api_extract_now', 'existing_memories keyword value; the model sees no existing memory',
                ['T-13/manual-project/pool_is_global_plus_own_project', 'T-13/manual-global/pool_has_global_memories'],
                ['contrast']),
    '101': spec('main.py', 'process_memories_background', 'global get_recent_memories Await; recent global memories are not offered',
                ['T-13/global/recent_global_memories_are_offered'], ['contrast']),
}


MISSING = object()


class AnchorLost(RuntimeError):
    pass


def one(nodes):
    nodes = list(nodes)
    if len(nodes) != 1:
        raise AnchorLost(f'anchor count {len(nodes)}, expected one')
    return nodes[0]


def function(tree, name):
    owner = tree
    for part in name.split('.'):
        owner = one(n for n in owner.body
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == part)
    return owner


def lexical_nodes(fn):
    """Nodes of a function body, without descending into nested functions or classes."""
    def walk(node):
        yield node
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                continue
            yield from walk(child)
    for stmt in fn.body:
        if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield from walk(stmt)


def text(node):
    return ast.unparse(node)


def name_of(call):
    func = call.func
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None


def calls(nodes, name):
    return [n for n in nodes if isinstance(n, ast.Call) and name_of(n) == name]


def keyword(call, arg):
    return one(k for k in call.keywords if k.arg == arg)


def without_keyword(call, arg):
    keyword(call, arg)
    changed = ast.Call(func=call.func, args=call.args, keywords=[k for k in call.keywords if k.arg != arg])
    return ast.unparse(changed)


def assign_to(nodes, target):
    return one(n for n in nodes if isinstance(n, ast.Assign) and len(n.targets) == 1
               and isinstance(n.targets[0], ast.Name) and n.targets[0].id == target)


def literal_with(nodes, *fragments):
    return one(n for n in nodes if isinstance(n, ast.Constant) and isinstance(n.value, str)
               and all(f in n.value for f in fragments))


def uses(node, name):
    return any(isinstance(n, ast.Name) and n.id == name for n in ast.walk(node))


def has_const(node, value):
    return any(isinstance(n, ast.Constant) and type(n.value) is type(value) and n.value == value
               for n in ast.walk(node))


def replace(source, node, expression):
    raw = source.encode('utf-8')
    lines = raw.splitlines(keepends=True)
    start = sum(map(len, lines[:node.lineno - 1])) + node.col_offset
    end = sum(map(len, lines[:node.end_lineno - 1])) + node.end_col_offset
    return (raw[:start] + expression.encode('utf-8') + raw[end:]).decode('utf-8')


def literal_edit(node, old, new):
    """Rewrite one fragment of a string constant; the fragment must be there exactly once."""
    if node.value.count(old) != 1:
        raise AnchorLost(f'literal fragment count {node.value.count(old)}, expected one')
    return node, repr(node.value.replace(old, new))


def mutate(number, source):
    rule = CASES[number]
    if rule['scope'] == '<text>':
        old, new = ",'project_memory_extract_enabled'] },", "] },"
        if source.count(old) != 1:
            raise AnchorLost(f'text anchor count {source.count(old)}, expected one')
        return source.replace(old, new), 1
    tree = ast.parse(source)
    fn = None if rule['scope'] == '<module>' else function(tree, rule['scope'])
    nodes = list(ast.walk(tree)) if fn is None else list(lexical_nodes(fn))
    edits = []
    if number == '01':
        branch = one(n for n in nodes if isinstance(n, ast.If) and text(n.test) == "mode == 'global'")
        edits.append((one(branch.body).value, "'(TRUE)'"))
    elif number == '02':
        node = one(n for n in nodes if isinstance(n, ast.Return) and isinstance(n.value, ast.JoinedStr)
                   and any(isinstance(v, ast.Constant) and 'project_id = $' in v.value for v in n.value.values))
        # The parameter stays in the statement (typed, unused) so the SQL remains valid.
        edits.append((node.value, "f'(scope_known = TRUE AND project_id IS NOT NULL AND ${len(params)}::text IS NOT NULL)'"))
    elif number == '03':
        node = one(n for n in tree.body if isinstance(n, ast.Assign) and len(n.targets) == 1
                   and isinstance(n.targets[0], ast.Name) and n.targets[0].id == 'CONVERSATIONS_NOT_PROJECT_SCOPE')
        edits.append((node.value, "'TRUE'"))
    elif number == '04':
        node = fn.body[-1]
        if not isinstance(node, ast.Raise) or len([n for n in nodes if isinstance(n, ast.Raise)]) != 2:
            raise AnchorLost('final Raise of the validator not found')
        edits.append((node, 'return'))
    elif number == '05':
        branch = one(n for n in nodes if isinstance(n, ast.If) and text(n.test) == 'ledger_scope is not None')
        node = one(n for n in branch.body if isinstance(n, ast.Assign) and text(n.targets[0]) == 'where')
        if not calls(ast.walk(node.value), '_ledger_scope_predicate'):
            raise AnchorLost('where is not built from _ledger_scope_predicate')
        edits.append((node.value, "''"))
    elif number == '06':
        node = one(n for n in nodes if isinstance(n, ast.Constant) and isinstance(n.value, str)
                   and 'FROM memories m LEFT JOIN' in n.value and 'm.project_id' in n.value)
        edits.append(literal_edit(node, ',\n                  m.project_id\n', '\n'))
    elif number == '07':
        node = one(n for n in nodes if isinstance(n, ast.IfExp) and uses(n.test, 'ledger_gate_on')
                   and has_const(n.body, 'global') and has_const(n.orelse, 'global_or_unknown'))
        edits.append((node, text(node.orelse)))
    elif number == '08':
        node = one(n for n in nodes if isinstance(n, ast.Return) and has_const(n.value, 'live_project'))
        edits.append((node.value, "('global', None)"))
    elif number == '09':
        node = one(calls(nodes, 'snapshot_recent_conversation'))
        edits.append((node, without_keyword(node, 'ledger_scope')))
    elif number == '10':
        node = one(calls(nodes, '_extract_and_save_batch'))
        edits.append((node, without_keyword(node, 'ledger_scope')))
    elif number in ('11', '12', '13'):
        branch = one(n for n in nodes if isinstance(n, ast.If)
                     and any(isinstance(s, ast.Return) and has_const(s.value, 'skip_project') for s in n.body))
        if not uses(branch.test, 'project_scope'):
            raise AnchorLost('skip_project is not conditional on project_scope')
        if number == '11':
            edits.append((branch.test, 'project_scope'))
        elif number == '12':
            node = one(n for n in ast.walk(branch.test) if isinstance(n, ast.Await)
                       and has_const(n, 'project_memory_extract_enabled'))
            edits.append((node, 'True'))
        else:
            inner = one(n for n in ast.walk(branch.test) if isinstance(n, ast.BoolOp) and isinstance(n.op, ast.And)
                        and any(isinstance(v, ast.Name) and v.id == 'ledger_gate_on' for v in n.values))
            kept = [v for v in inner.values if not (isinstance(v, ast.Name) and v.id == 'ledger_gate_on')]
            edits.append((inner, '(' + ast.unparse(ast.BoolOp(op=ast.And(), values=kept)) + ')'))
    elif number == '14':
        # Every use of project_id as the key of the per-project counter table.
        hits = []
        for node in nodes:
            if isinstance(node, ast.Subscript) and text(node.value) == '_project_conversation_counters':
                hits.append(node.slice)
            elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                  and text(node.func.value) == '_project_conversation_counters' and node.args):
                hits.append(node.args[0])
        if len(hits) < 4 or any(text(h) != 'project_id' for h in hits):
            raise AnchorLost(f'per-project counter keys: {len(hits)}')
        edits.extend((h, "'*'") for h in hits)
    elif number in ('15', '17'):
        lock = one(n for n in nodes if isinstance(n, ast.AsyncWith) and text(n.items[0].context_expr) == '_counter_lock'
                   and any(isinstance(s, ast.Assign) and text(s.targets[0]) == 'should_extract' for s in n.body))
        branch = one(n for n in lock.body if isinstance(n, ast.If) and text(n.test) == 'project_scope')
        if number == '15':
            edits.append((branch.test, 'False'))
        else:
            node = one(n for n in branch.body if isinstance(n, ast.If) and text(n.test) == 'not is_regenerate')
            edits.append((node.test, 'True'))
    elif number == '16':
        branch = one(n for n in nodes if isinstance(n, ast.If) and text(n.test) == "action == 'extract_failed'")
        node = one(n for n in ast.walk(branch) if isinstance(n, ast.Assign)
                   and text(n.targets[0]) == '_project_conversation_counters[project_id]')
        edits.append((node, 'pass'))
    elif number in ('18', '19'):
        node = one(c for c in calls(nodes, 'get_recent_memories')
                   if any(k.arg == 'visible_scope' for k in c.keywords))
        edits.append((node, without_keyword(node, 'visible_scope')))
    elif number == '20':
        node = one(calls(nodes, 'snapshot_recent_conversation'))
        edits.append((node, without_keyword(node, 'ledger_scope')))
    elif number in ('21', '22'):
        branch = one(n for n in ast.walk(fn) if isinstance(n, ast.If)
                     and any(isinstance(s, ast.Return) and has_const(s.value, 'invalid_project_id') for s in n.body))
        if number == '21':
            node = one(n for n in ast.walk(branch.test) if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not)
                       and isinstance(n.operand, ast.Await) and calls(ast.walk(n), '_project_exists'))
            edits.append((node, 'False'))
        else:
            node = one(n for n in ast.walk(branch.test) if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not)
                       and calls(ast.walk(n), 'isinstance'))
            edits.append((node, 'False'))
    elif number == '23':
        edits.append((assign_to(nodes, 'only_global').value, 'False'))
    elif number == '24':
        edits.append((assign_to(nodes, 'only_project').value, 'None'))
    elif number == '25':
        branch = one(n for n in nodes if isinstance(n, ast.If) and uses(n.test, 'scope') and uses(n.test, 'project_id')
                     and any(isinstance(s, ast.Return) and has_const(s.value, 'invalid_request') for s in n.body))
        edits.append((branch.test, 'False'))
    elif number == '26':
        edits.append((assign_to(nodes, 'count_scope').value, '{}'))
    elif number == '27':
        node = one(n for n in nodes if isinstance(n, ast.Dict)
                   and any(isinstance(k, ast.Constant) and k.value == 'resolution' for k in n.keys)
                   and any(isinstance(k, ast.Constant) and k.value == 'project_id' for k in n.keys))
        keep = [(k, v) for k, v in zip(node.keys, node.values)
                if not (isinstance(k, ast.Constant) and k.value == 'project_id')]
        edits.append((node, ast.unparse(ast.Dict(keys=[k for k, _ in keep], values=[v for _, v in keep]))))
    elif number == '28':
        node = one(n for n in nodes if isinstance(n, ast.Dict)
                   and [k.value for k in n.keys if isinstance(k, ast.Constant)] == ['limit', 'scope'])
        edits.append((node, "{'limit': limit}"))
    elif number in ('29', '30'):
        node = one(n for n in nodes if isinstance(n, ast.Constant) and isinstance(n.value, str)
                   and 'FROM memories' in n.value and "'fragment'" in n.value
                   and "::date = $1" in n.value and 'project_id IS NULL' in n.value
                   and 'ORDER BY created_at ASC' in n.value)
        edits.append(literal_edit(node, 'AND project_id IS NULL', ''))
    elif number == '31':
        node = literal_with(nodes, 'FROM memories ORDER BY created_at DESC', 'project_id')
        edits.append(literal_edit(node, ', project_id FROM', ' FROM'))
    elif number == '32':
        node = one(c for c in calls(nodes, 'save_memory') if any(k.arg == 'project_id' for k in c.keywords))
        edits.append((node, without_keyword(node, 'project_id')))
    elif number in ('33', '34'):
        branch = one(n for n in nodes if isinstance(n, ast.If) and uses(n.test, 'mem_project')
                     and any(isinstance(s, ast.Continue) for s in n.body))
        if number == '33':
            edits.append((one(s for s in branch.body if isinstance(s, ast.Continue)), 'mem_project = None'))
        else:
            # Keep the type check (the database would refuse a non-string anyway); drop blank and length.
            kept = one(v for v in branch.test.values if calls(ast.walk(v), 'isinstance'))
            if len(branch.test.values) != 3:
                raise AnchorLost('malformed-scope test is not three conditions')
            edits.append((branch.test, text(kept)))
    elif number == '35':
        schema = one(n for n in tree.body if isinstance(n, (ast.Assign, ast.AnnAssign))
                     and text(n.targets[0] if isinstance(n, ast.Assign) else n.target) == 'CONFIG_SCHEMA')
        index = one(i for i, k in enumerate(schema.value.keys)
                    if isinstance(k, ast.Constant) and k.value == 'project_memory_extract_enabled')
        default = schema.value.values[index].elts[1]
        if not (isinstance(default, ast.Constant) and default.value == 'true'):
            raise AnchorLost('default literal is not true')
        edits.append((default, "'false'"))
    elif number == '37':
        branch = one(n for n in nodes if isinstance(n, ast.If) and text(n.test) == "mode == 'global'")
        edits.append((one(branch.body).value, "'(FALSE)'"))
    elif number == '38':
        node = one(n for n in tree.body if isinstance(n, ast.Assign) and len(n.targets) == 1
                   and isinstance(n.targets[0], ast.Name) and n.targets[0].id == 'CONVERSATIONS_NOT_PROJECT_SCOPE')
        edits.append((node.value, 'CONVERSATIONS_GLOBAL_SCOPE'))
    elif number == '39':
        edits.append((assign_to(nodes, 'only_global').value, 'True'))
    elif number in ('40', '41'):
        node = one(n for n in nodes if isinstance(n, ast.Constant) and isinstance(n.value, str)
                   and 'FROM memories' in n.value and "'fragment'" in n.value
                   and "::date = $1" in n.value and 'project_id IS NULL' in n.value
                   and 'ORDER BY created_at ASC' in n.value)
        edits.append(literal_edit(node, 'AND project_id IS NULL', 'AND project_id IS NOT NULL'))
    elif number == '42':
        branch = one(n for n in nodes if isinstance(n, ast.If) and uses(n.test, 'mem_project')
                     and len(n.body) == 1 and isinstance(n.body[0], ast.Assign)
                     and text(n.body[0]) == 'mem_project = None')
        edits.append((branch.body[0], 'continue'))
    elif number == '43':
        value = keyword(one(calls(nodes, 'get_recent_conversation')), 'ledger_scope').value
        edits.append((value, "ledger_scope or ('global', None)"))
    elif number == '44':
        # The save helper predates the ticket; the knife is about project extraction, which does not.
        function(tree, '_extraction_ledger_scope')
        value = keyword(one(calls(nodes, '_insert_memory_tx')), 'project_id').value
        edits.append((value, 'None'))
    elif number == '45':
        branch = one(n for n in nodes if isinstance(n, ast.If) and has_const(n.test, 'quarantined_project')
                     and any(isinstance(s, ast.Return) and has_const(s.value, 'skip_unverified') for s in n.body))
        if not any(isinstance(n, ast.Name) and n.id == 'project_scope' for n in nodes):
            raise AnchorLost('project_scope is not in scope')
        edits.append((branch.test, 'False'))
    elif number == '46':
        node = one(n for n in nodes if isinstance(n, ast.JoinedStr)
                   and any(isinstance(v, ast.Constant) and 'ORDER BY c.created_at DESC, c.id DESC' in v.value
                           for v in n.values)
                   and any(isinstance(v, ast.FormattedValue) and text(v.value) == 'where' for v in n.values))
        changed = ast.parse(text(node), mode='eval').body
        part = one(v for v in changed.values if isinstance(v, ast.Constant)
                   and 'ORDER BY c.created_at DESC, c.id DESC' in v.value)
        part.value = part.value.replace('ORDER BY c.created_at DESC, c.id DESC', 'ORDER BY c.created_at ASC, c.id ASC')
        edits.append((node, text(changed)))
    elif number == '47':
        node = one(n for n in nodes if isinstance(n, ast.Dict)
                   and [k.value for k in n.keys if isinstance(k, ast.Constant)] == ['q', 'limit', 'track_recall', 'scope'])
        edits.append((node, "{'q': query, 'limit': limit, 'track_recall': 'true'}"))
    elif number == '48':
        call = one(c for c in calls(nodes, 'search_memories') if any(k.arg == 'project_only' for k in c.keywords))
        edits.append((call, without_keyword(call, 'project_only')))
    elif number in ('49', '50'):
        branch = one(n for n in nodes if isinstance(n, ast.If) and isinstance(n.test, ast.Name)
                     and n.test.id == 'project_only')
        edits.append((branch.test, 'False'))
    elif number in ('51', '53'):
        awaited = {id(n.value) for n in nodes if isinstance(n, ast.Await)}
        call = one(c for c in calls(nodes, '_keyword_search') if (id(c) in awaited) == (number == '51'))
        edits.append((call, without_keyword(call, 'project_only')))
    elif number == '52':
        call = one(calls(nodes, '_vector_search'))
        edits.append((call, without_keyword(call, 'project_only')))
    elif number == '54':
        node = one(n for n in nodes if isinstance(n, ast.Compare) and isinstance(n.left, ast.Name)
                   and n.left.id == 'project_id' and len(n.ops) == 1 and isinstance(n.ops[0], ast.Eq)
                   and isinstance(n.comparators[0], ast.Constant) and n.comparators[0].value == '')
        edits.append((node, 'False'))
    elif number == '55':
        node = one(n for n in nodes if isinstance(n, ast.Tuple)
                   and [getattr(e, 'value', MISSING) for e in n.elts] == [None, 'all', 'global'])
        edits.append((node, "(None, '', 'all', 'global')"))
    elif number == '56':
        call = one(c for c in calls(nodes, 'search_memories') if any(k.arg == 'project_only' for k in c.keywords))
        edits.append((keyword(call, 'limit').value, '200'))
    elif number == '57':
        node = one(n for n in nodes if isinstance(n, ast.Await) and isinstance(n.value, ast.Call)
                   and name_of(n.value) == 'search_memories'
                   and any(k.arg == 'project_only' for k in n.value.keywords))
        edits.append((node, '[m for m in await search_memories(q, limit=200, track_recall=track_recall, '
                            'project_id=only_project) if m.get("project_id") == only_project]'))
    elif number in ('58', '73', '74'):
        node = one(n for n in nodes if isinstance(n, ast.JoinedStr)
                   and any(isinstance(v, ast.FormattedValue) and text(v.value) == 'narrow_sql' for v in n.values)
                   and any(isinstance(v, ast.FormattedValue) and text(v.value) == 'project_filter'
                           for v in n.values) == (number == '73'))
        changed = ast.parse(text(node), mode='eval').body
        if number == '58':
            part = one(v for v in changed.values if isinstance(v, ast.Constant) and 'AND m.project_id IS NULL' in v.value)
            if part.value.count('AND m.project_id IS NULL AND m.embedding_profile') != 1:
                raise AnchorLost('global scope filter not found once')
            part.value = part.value.replace('AND m.project_id IS NULL AND m.embedding_profile', 'AND m.embedding_profile')
        else:
            changed.values = [v for v in changed.values
                              if not (isinstance(v, ast.FormattedValue) and text(v.value) == 'narrow_sql')]
        edits.append((node, text(changed)))
    elif number in ('59', '60', '61', '63') and not any(isinstance(n, ast.Name) and n.id == 'narrow' for n in nodes):
        # These lines predate the ticket; the knives are about the search contract this ticket writes down.
        raise AnchorLost('narrow is not in scope')
    elif number == '59':
        edits.append((keyword(one(calls(nodes, '_rrf_merge')), 'final_limit').value, 'expanded_limit'))
    elif number in ('60', '61'):
        pool = 'vec_results' if number == '60' else 'kw_results'
        node = one(n for n in nodes if isinstance(n, ast.Subscript) and isinstance(n.value, ast.Name)
                   and n.value.id == pool and text(n.slice) == ':limit')
        edits.append((node, pool))
    elif number == '62':
        edits.append((assign_to(nodes, 'only_project').value, "(project_id or '').strip() or None"))
    elif number == '63':
        awaited = {id(n.value) for n in nodes if isinstance(n, ast.Await)}
        call = one(c for c in calls(nodes, '_keyword_search') if id(c) not in awaited)
        if text(call.args[0]) != 'query':
            raise AnchorLost('first argument is not the query')
        edits.append((call.args[0], "('' if project_only else query)"))
    elif number in ('64', '65'):
        key = 'category_id' if number == '64' else 'min_importance'
        node = one(n for n in nodes if isinstance(n, ast.Dict)
                   and [k.value for k in n.keys if isinstance(k, ast.Constant)] == ['category_id', 'min_importance'])
        edits.append((node.values[[k.value for k in node.keys].index(key)], 'None'))
    elif number in ('66', '68'):
        awaited = {id(n.value) for n in nodes if isinstance(n, ast.Await)}
        call = one(c for c in calls(nodes, '_keyword_search') if (id(c) in awaited) == (number == '66'))
        edits.append((call, without_keyword(call, None)))
    elif number == '67':
        call = one(calls(nodes, '_vector_search'))
        edits.append((call, without_keyword(call, None)))
    elif number in ('69', '70', '71', '72'):
        name = 'category_id' if number in ('69', '71') else 'min_importance'
        branch = one(n for n in nodes if isinstance(n, ast.If) and text(n.test) == f'{name} is not None')
        edits.append((branch.test, 'False'))
    elif number == '75':
        node = one(n for n in nodes if isinstance(n, ast.JoinedStr)
                   and any(isinstance(v, ast.FormattedValue) and text(v.value) == 'narrow_clause' for v in n.values))
        changed = ast.parse(text(node), mode='eval').body
        changed.values = [v for v in changed.values
                          if not (isinstance(v, ast.FormattedValue) and text(v.value) == 'narrow_clause')]
        edits.append((node, text(changed)))
    elif number == '76':
        branch = one(n for n in nodes if isinstance(n, ast.If) and text(n.test) == 'project_only and (not project_id)')
        edits.append((branch.test, 'False'))
    elif number == '78':
        if not any(isinstance(n, ast.Name) and n.id == 'narrow_sql' for n in nodes):
            raise AnchorLost('narrow_sql is not in scope')
        edits.append(literal_edit(literal_with(nodes, 'm.project_id IS NULL OR m.project_id = $1'),
                                  '(m.project_id IS NULL OR m.project_id = $1)', 'm.project_id = $1'))
    elif number == '77':
        node = one(n for n in nodes if isinstance(n, ast.Await) and isinstance(n.value, ast.Call)
                   and name_of(n.value) == 'search_memories'
                   and not any(k.arg == 'project_only' for k in n.value.keywords)
                   and any(k.arg is None for k in n.value.keywords))
        edits.append((node, '[m for m in await search_memories(q, limit=limit + offset, track_recall=track_recall) '
                            'if (category_id is None or m.get("category_id") == category_id) '
                            'and (min_importance is None or m.get("importance", 0) >= min_importance)]'))
    elif number in ('95', '96', '99', '100') and not any(
            isinstance(n, ast.FunctionDef) and n.name == '_extraction_ledger_scope' for n in tree.body):
        # These lines predate the ticket; the knives are about project extraction, which does not.
        raise AnchorLost('project extraction is not in this tree')
    elif number in ('79', '80', '81', '82', '83', '84'):
        branch = one(n for n in nodes if isinstance(n, ast.If) and uses(n.test, 'turn_scope_known'))
        update = one(n for n in branch.body if isinstance(n, ast.Expr))
        if number == '79':
            edits.append((branch.test, 'False'))
        elif number == '80':
            edits.append((one(v for v in branch.test.values if text(v) == 'project_id is not None'), 'True'))
        elif number == '81':
            edits.append((branch.test, '(turn_scope_known, turn_project_id) != (scope_known, project_id)'))
            edits.append((one(n for n in branch.body if isinstance(n, ast.Assign)).value, '(scope_known, project_id)'))
        elif number == '82':
            edits.append((update, 'pass'))
        elif number == '83':
            edits.append((one(v for v in branch.test.values if text(v) == 'latest_turn is not None'), 'True'))
        else:
            edits.append(literal_edit(literal_with(nodes, 'UPDATE conversations SET scope_known', 'turn_id = $2'),
                                      'AND turn_id = $2', 'AND $2::bigint IS NOT NULL'))
    elif number == '85':
        node = one(n for n in nodes if isinstance(n, ast.BoolOp) and isinstance(n.op, ast.And)
                   and text(n) == "project_id and '\\x00' in project_id")
        edits.append((node, 'False'))
    elif number in ('86', '88'):
        name = 'project_id' if number == '86' else 'raw_project_id'
        node = one(n for n in nodes if isinstance(n, ast.Compare) and text(n) == f"'\\x00' in {name}")
        edits.append((node, 'False'))
    elif number == '87':
        branch = one(n for n in nodes if isinstance(n, ast.If) and text(n.test) == 'not isinstance(body, dict)')
        if not isinstance(one(branch.body), ast.Return):
            raise AnchorLost('a body that is not an object is not refused here')
        edits.append((one(branch.body), 'body = {}'))
    elif number == '89':
        edits.append((assign_to(nodes, 'no_such_category').value, 'False'))
    elif number == '90':
        edits.append((assign_to(nodes, 'nothing_can_match').value, 'no_such_category'))
    elif number == '91':
        branch = one(n for n in nodes if isinstance(n, ast.If)
                     and text(n.test) == 'min_importance is not None and min_importance < _INT4_MIN')
        edits.append((branch.test, 'False'))
    elif number == '92':
        value = assign_to(nodes, 'total').value
        if not isinstance(value, ast.IfExp):
            raise AnchorLost('total is not a conditional')
        edits.append((value, text(value.orelse)))
    elif number == '93':
        edits.append((keyword(one(calls(nodes, '_snapshot_extraction_material')), 'ledger_scope').value,
                      '(ledger_scope if attempt == 1 else None)'))
    elif number == '94':
        edits.append((keyword(one(calls(nodes, 'snapshot_recent_conversation')), 'ledger_scope').value,
                      '(ledger_scope if attempt == 1 else None)'))
    elif number == '95':
        node = one(n for n in nodes if isinstance(n, ast.Assign) and text(n.targets[0]) == 'scoped_results'
                   and "== project_id" in text(n.value))
        edits.append((node.value, 'similar_results'))
    elif number == '96':
        call = one(c for c in calls(nodes, 'get_recent_memories') if any(k.arg == 'project_id' for k in c.keywords))
        edits.append((call, without_keyword(call, 'project_id')))
    elif number == '97':
        block = one(n for n in nodes if isinstance(n, ast.Try) and any(
            isinstance(st, ast.Expr) and isinstance(st.value, ast.Await) and isinstance(st.value.value, ast.Call)
            and name_of(st.value.value) == 'save_memory'
            and any(k.arg == 'project_id' for k in st.value.value.keywords) for st in n.body))
        handler = one(block.handlers)
        skip = one(handler.body)
        if not isinstance(skip, ast.Pass):
            raise AnchorLost('the except body is not a bare pass')
        pad = ' ' * skip.col_offset
        edits.append((skip, "try:\n" + pad + "    await save_memory(content=mem.get('content', ''), title=mem.get('title', ''))\n"
                      + pad + "except Exception:\n" + pad + "    pass"))
    elif number == '98':
        edits.append((assign_to(nodes, 'only_project').value, "(project_id or None) if scope != 'all' else None"))
    elif number == '99':
        edits.append((keyword(one(calls(nodes, 'check_memory_duplicate')), 'project_id').value, 'None'))
    elif number == '100':
        edits.append((keyword(one(calls(nodes, 'extract_memories')), 'existing_memories').value, '[]'))
    elif number == '101':
        node = one(n for n in nodes if isinstance(n, ast.Await) and isinstance(n.value, ast.Call)
                   and name_of(n.value) == 'get_recent_memories'
                   and any(k.arg == 'visible_scope' for k in n.value.keywords))
        edits.append((node, '[]'))
    else:
        raise ValueError('no mutation for ' + number)
    for node, expression in sorted(edits, key=lambda e: (e[0].lineno, e[0].col_offset), reverse=True):
        source = replace(source, node, expression)
    if rule['file'].endswith('.py'):
        ast.parse(source)
    return source, len(edits)


def git(*args):
    return subprocess.check_output(['git', *args], cwd=ROOT, text=True).strip()


def dirty():
    return git('status', '--porcelain', '--untracked-files=all', '--', '.',
               ':(exclude)scripts/sdk_probe/node_modules')


def run_guards(root, folder, label):
    target = folder / (label + '.json')
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1', KIWI_PJ2_REPORT=str(target))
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


def main(output):
    output = Path(output).resolve()
    if output.is_relative_to(ROOT):
        raise ValueError('evidence output must be outside checkout')
    output.parent.mkdir(parents=True, exist_ok=True)
    folder = output.parent / (output.stem + '-runs')
    folder.mkdir(exist_ok=True)
    ledger = dict(ticket='KIWI-PROJ-02', base=BASE, head=git('rev-parse', 'HEAD'),
                  source_blobs={p: git('rev-parse', 'HEAD:' + p) for p in TRACKED}, knives=[])
    if dirty():
        ledger['status'] = 'DIRTY_CHECKOUT'
        output.write_text(json.dumps(ledger, indent=2) + '\n', encoding='utf-8')
        return 2
    archive = subprocess.check_output(['git', '-c', 'core.autocrlf=false', 'archive', 'HEAD'], cwd=ROOT)
    with tempfile.TemporaryDirectory(prefix='kiwi-pj2-knives-') as tmp:
        root = Path(tmp)
        with tarfile.open(fileobj=io.BytesIO(archive)) as pack:
            pack.extractall(root, filter='data')
        rc, baseline = run_guards(root, folder, 'preflight')
        valid = complete(baseline)
        green = rc == 0 and valid and baseline['assertion_counts']['FAIL'] == 0
        ledger['preflight'] = dict(returncode=rc, complete=valid, green=green,
                                   counts=(baseline or {}).get('counts'),
                                   assertion_counts=(baseline or {}).get('assertion_counts'))
        originals = {p: (root / p).read_text(encoding='utf-8') for p in MUTATED}
        for number, rule in CASES.items():
            entry = dict(id='K-' + number, **rule, returncode=None, behavioural=False, environmental=[],
                         actual_FAIL=[])
            ledger['knives'].append(entry)
            try:
                if valid:
                    mandatory, allowed = expand(rule, baseline)
                    entry.update(M=sorted(mandatory), A=sorted(allowed))
                else:
                    entry['A'] = []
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
            (root / p).read_text(encoding='utf-8') == s for p, s in originals.items())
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
    args = parser.parse_args()
    raise SystemExit(main(args.output))
