"""
数据库模块 —— 负责所有跟 PostgreSQL 打交道的事情
==============================================
包括：
- 创建表结构
- 存储对话记录
- 存储/检索记忆（RRF 混合检索：向量 + 关键词并行 → 融合排序）
- 删除/清空/更新记忆
- 记忆去重检测
- Embedding 向量生成与存储

v5.7 升级：RRF 混合检索
- 向量搜索和关键词搜索并行执行（asyncio.gather）
- Reciprocal Rank Fusion 合并两路结果
- 关键词搜索增加标题匹配（标题命中权重 1.5x）
- 召回追踪统一在合并后执行（不重复追踪）
"""

from security import validate_upstream_url, safe_log
import os
import re
import json
import math
import hashlib
import secrets
from dataclasses import replace
from embedding_versioning import (
    EmbeddingRoute, EmbeddingResult, is_usable_vector, cosine_similarity,
    embedding_endpoint_identity, embedding_profile_for_route, embedding_source_hash,
    build_memory_embedding_text, build_file_chunk_embedding_text,
    embedding_db_payload, classify_embedding_row,
)
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Optional, List

import asyncio
import asyncpg
import httpx
from embedding_jobs import (
    _init_embedding_schema, get_embedding_status, create_or_resume_rebuild_job,
    run_embedding_rebuild_job, resume_embedding_rebuilds, _cas_embedding,
    _assert_owner, _claim_embedding_job, _renew_embedding_lease, _finish_embedding_job,
    MEMORY_ELIGIBLE,
)
import jieba
import jieba.analyse

DATABASE_URL = os.getenv("DATABASE_URL", "")

# ============================================================
# Embedding 配置
# ============================================================

EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "openai/text-embedding-3-small")

# 搜索权重（向量版）
WEIGHT_SEMANTIC = float(os.getenv("WEIGHT_SEMANTIC", "0.5"))
WEIGHT_IMPORTANCE = float(os.getenv("WEIGHT_IMPORTANCE", "0.15"))
WEIGHT_RECENCY = float(os.getenv("WEIGHT_RECENCY", "0.1"))
WEIGHT_HEAT = float(os.getenv("WEIGHT_HEAT", "0.25"))

# RRF（Reciprocal Rank Fusion）参数
# k 值越大，排名靠后的结果权重衰减越慢（推荐 60，业界标准）
RRF_K = int(os.getenv("RRF_K", "60"))

# API 配置（和 main.py 共用环境变量）
API_KEY = os.getenv("API_KEY", "")
API_BASE_URL = os.getenv("API_BASE_URL", "https://openrouter.ai/api/v1/chat/completions")


def _get_embedding_url() -> str:
    """从 API_BASE_URL 推导 embedding endpoint"""
    base = API_BASE_URL.split("/chat/completions")[0].rstrip("/")
    return f"{base}/embeddings"


# ============================================================
# 连接池管理
# ============================================================

_pool: Optional[asyncpg.Pool] = None

# W2-04.1 capability readiness is process-local.  A database left over from an
# earlier successful run can have every table while this process's migration
# failed halfway through, so schema presence alone must never advertise ready.
_w2_04_ready = False


async def get_pool() -> asyncpg.Pool:
    global _pool
    if _pool is None:
        if not DATABASE_URL:
            raise RuntimeError("DATABASE_URL 未设置！")
        _pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5)
        print("✅ 数据库连接池已创建")
    return _pool


async def close_pool():
    global _pool
    if _pool:
        await _pool.close()
        _pool = None
        print("✅ 数据库连接池已关闭")


# ============================================================
# 表结构初始化
# ============================================================

async def init_tables():
    global _w2_04_ready
    _w2_04_ready = False
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS conversations (
                id              SERIAL PRIMARY KEY,
                session_id      TEXT NOT NULL,
                role            TEXT NOT NULL,
                content         TEXT NOT NULL,
                model           TEXT,
                created_at      TIMESTAMPTZ DEFAULT NOW()
            );
        """)
        
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS memories (
                id              SERIAL PRIMARY KEY,
                content         TEXT NOT NULL,
                importance      INTEGER DEFAULT 5,
                source_session  TEXT,
                created_at      TIMESTAMPTZ DEFAULT NOW(),
                last_accessed   TIMESTAMPTZ DEFAULT NOW()
            );
        """)
        
        # v3.0：添加 embedding 列（如果不存在）
        has_embedding = await conn.fetchval("""
            SELECT EXISTS (
                SELECT 1 FROM information_schema.columns 
                WHERE table_name = 'memories' AND column_name = 'embedding'
            )
        """)
        if not has_embedding:
            await conn.execute("ALTER TABLE memories ADD COLUMN embedding TEXT")
            print("✅ 已添加 embedding 列")
        
        # v3.2：添加 title 列（如果不存在）
        has_title = await conn.fetchval("""
            SELECT EXISTS (
                SELECT 1 FROM information_schema.columns 
                WHERE table_name = 'memories' AND column_name = 'title'
            )
        """)
        if not has_title:
            await conn.execute("ALTER TABLE memories ADD COLUMN title TEXT DEFAULT ''")
            print("✅ 已添加 title 列")
        
        # v3.3：添加 memory_type 列（fragment / daily_digest / digested）
        has_memory_type = await conn.fetchval("""
            SELECT EXISTS (
                SELECT 1 FROM information_schema.columns 
                WHERE table_name = 'memories' AND column_name = 'memory_type'
            )
        """)
        if not has_memory_type:
            await conn.execute("ALTER TABLE memories ADD COLUMN memory_type TEXT DEFAULT 'fragment'")
            print("✅ 已添加 memory_type 列")
        
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_conversations_session 
            ON conversations (session_id, created_at);
        """)
        
        # v3.1：动态配置表
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS gateway_config (
                key             TEXT PRIMARY KEY,
                value           TEXT NOT NULL,
                label           TEXT,
                updated_at      TIMESTAMPTZ DEFAULT NOW()
            );
        """)
        # PREP-01: observation metadata is separate from user configuration.
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS mcp_access_observation (
                id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
                foreign_host_seen BOOLEAN NOT NULL DEFAULT FALSE,
                last_seen_at TIMESTAMPTZ NULL
            );
        """)
        # v3.4：供应商管理表
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS providers (
                id              SERIAL PRIMARY KEY,
                name            TEXT NOT NULL,
                api_base_url    TEXT NOT NULL,
                api_key         TEXT DEFAULT '',
                enabled         BOOLEAN DEFAULT TRUE,
                api_format      TEXT DEFAULT 'openai',
                created_at      TIMESTAMPTZ DEFAULT NOW(),
                updated_at      TIMESTAMPTZ DEFAULT NOW()
            );
        """)

        # v3.5：供应商模型配置表
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS provider_models (
                id              SERIAL PRIMARY KEY,
                provider_id     INTEGER NOT NULL REFERENCES providers(id) ON DELETE CASCADE,
                model_id        TEXT NOT NULL,
                display_name    TEXT DEFAULT '',
                model_type      TEXT DEFAULT 'chat',
                input_modes     TEXT DEFAULT 'text',
                output_modes    TEXT DEFAULT 'text',
                capabilities    TEXT DEFAULT '',
                api_format      TEXT DEFAULT NULL,
                created_at      TIMESTAMPTZ DEFAULT NOW(),
                UNIQUE(provider_id, model_id)
            );
        """)

        # v3.7：记忆分类表
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS memory_categories (
                id              SERIAL PRIMARY KEY,
                name            TEXT NOT NULL UNIQUE,
                color           TEXT DEFAULT '#6B7280',
                icon            TEXT DEFAULT '📁',
                sort_order      INTEGER DEFAULT 0,
                created_at      TIMESTAMPTZ DEFAULT NOW()
            );
        """)

        # v3.7：记忆表添加 category_id 列（nullable）
        has_category_id = await conn.fetchval("""
            SELECT EXISTS (
                SELECT 1 FROM information_schema.columns 
                WHERE table_name = 'memories' AND column_name = 'category_id'
            )
        """)
        if not has_category_id:
            await conn.execute("ALTER TABLE memories ADD COLUMN category_id INTEGER REFERENCES memory_categories(id) ON DELETE SET NULL")
            print("✅ 已添加 category_id 列")

        # v3.9：记忆来源追踪列
        has_source = await conn.fetchval("""
            SELECT EXISTS (
                SELECT 1 FROM information_schema.columns 
                WHERE table_name = 'memories' AND column_name = 'source'
            )
        """)
        if not has_source:
            await conn.execute("ALTER TABLE memories ADD COLUMN source TEXT DEFAULT 'ai_extracted'")
            # 回填已有记忆的来源
            await conn.execute("UPDATE memories SET source = 'ai_digest' WHERE memory_type = 'daily_digest'")
            await conn.execute("UPDATE memories SET source = 'user_explicit' WHERE source_session = 'manual'")
            await conn.execute("UPDATE memories SET source = 'seed_import' WHERE source_session = 'seed-import'")
            print("✅ 已添加 source 列（并回填已有记忆）")

        # v4.1：云端同步 — 对话表
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS chat_conversations (
                id              TEXT PRIMARY KEY,
                title           TEXT DEFAULT '新对话',
                model           TEXT DEFAULT '',
                provider_model_id INTEGER REFERENCES provider_models(id) ON DELETE SET NULL,
                project_id      TEXT,
                pinned          BOOLEAN DEFAULT FALSE,
                sort_order      INTEGER DEFAULT 0,
                created_at      TIMESTAMPTZ DEFAULT NOW(),
                updated_at      TIMESTAMPTZ DEFAULT NOW()
            );
        """)

        has_conv_provider_model_id = await conn.fetchval("""
            SELECT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'chat_conversations' AND column_name = 'provider_model_id'
            )
        """)
        if not has_conv_provider_model_id:
            await conn.execute("ALTER TABLE chat_conversations ADD COLUMN provider_model_id INTEGER REFERENCES provider_models(id) ON DELETE SET NULL")
            print("✅ chat_conversations 表已添加 provider_model_id 列（精确供应商模型路由）")

        # v6.1 handoff config migration.
        # handoff_msg_count was removed from the config schema, so read it with raw SQL.
        # Idempotent: keep an existing handoff_tail_count untouched on every startup.
        old_handoff_msg_count = await conn.fetchval(
            "SELECT value FROM gateway_config WHERE key = 'handoff_msg_count'"
        )
        existing_handoff_tail_count = await conn.fetchval(
            "SELECT value FROM gateway_config WHERE key = 'handoff_tail_count'"
        )
        if old_handoff_msg_count and not existing_handoff_tail_count:
            await conn.execute("""
                INSERT INTO gateway_config (key, value, label, updated_at)
                VALUES ('handoff_tail_count', $1, '衔接结尾原文条数', NOW())
                ON CONFLICT (key) DO NOTHING
            """, old_handoff_msg_count)
            print("✅ migrated handoff_msg_count -> handoff_tail_count")

        # v4.1：云端同步 — 消息表
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS chat_messages (
                id              TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL REFERENCES chat_conversations(id) ON DELETE CASCADE,
                role            TEXT NOT NULL,
                content         TEXT DEFAULT '',
                time            TIMESTAMPTZ DEFAULT NOW(),
                model           TEXT DEFAULT '',
                streaming       BOOLEAN DEFAULT FALSE,
                error           BOOLEAN DEFAULT FALSE,
                token_info      JSONB,
                thinking        TEXT,
                status_events   JSONB,
                tool_events     JSONB,
                memory_result   JSONB,
                memory_event    JSONB,
                handoff_info    JSONB,
                web_search_results JSONB,
                versions        JSONB,
                version_index   INTEGER DEFAULT 0,
                images          JSONB,
                attachments     JSONB,
                usage           JSONB,
                summary         TEXT,
                dream_event     JSONB,
                turn_key        TEXT,
                reminder_source_id TEXT,
                sort_order      INTEGER DEFAULT 0
            );
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_chat_messages_conv
            ON chat_messages (conversation_id, sort_order);
        """)

        # v4.1：云端同步 — 项目表
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS chat_projects (
                id              TEXT PRIMARY KEY,
                name            TEXT DEFAULT '新项目',
                icon            TEXT DEFAULT '📁',
                description     TEXT DEFAULT '',
                instructions    TEXT DEFAULT '',
                files           JSONB DEFAULT '[]',
                memory          TEXT DEFAULT '',
                expanded        BOOLEAN DEFAULT FALSE,
                sort_order      INTEGER DEFAULT 0,
                created_at      TIMESTAMPTZ DEFAULT NOW(),
                updated_at      TIMESTAMPTZ DEFAULT NOW()
            );
        """)

        # v6.1：自动上下文压缩摘要（每次压缩单独存一条，为无缝换窗 v2 预留）
        # conversation_id 是前端对话 ID，后端没有对应外键表，故不加外键约束
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS compression_summaries (
                id              SERIAL PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                summary         TEXT NOT NULL,
                model           TEXT DEFAULT '',
                summary_type    TEXT DEFAULT 'auto',
                msg_count       INT DEFAULT 0,
                compressed_at   TIMESTAMPTZ DEFAULT NOW()
            );
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_comp_sum_conv
            ON compression_summaries (conversation_id);
        """)

        # v4.2：提醒系统
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS reminders (
                id              TEXT PRIMARY KEY,
                title           TEXT NOT NULL,
                notes           TEXT DEFAULT '',
                trigger_time    TIMESTAMPTZ NOT NULL,
                repeat_type     TEXT DEFAULT 'once',
                repeat_config   JSONB DEFAULT '{}',
                status          TEXT DEFAULT 'pending',
                enabled         BOOLEAN DEFAULT TRUE,
                last_fired_at   TIMESTAMPTZ,
                created_at      TIMESTAMPTZ DEFAULT NOW(),
                updated_at      TIMESTAMPTZ DEFAULT NOW()
            );
        """)

        # v5.0：日历记忆页面（记忆桥核心表）
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS calendar_pages (
                id              SERIAL PRIMARY KEY,
                date            DATE NOT NULL,
                type            TEXT NOT NULL DEFAULT 'day',
                sections        JSONB DEFAULT '[]',
                diary           TEXT DEFAULT '',
                keywords        JSONB DEFAULT '[]',
                model_used      TEXT DEFAULT '',
                created_at      TIMESTAMPTZ DEFAULT NOW(),
                updated_at      TIMESTAMPTZ DEFAULT NOW(),
                UNIQUE(date, type)
            );
        """)

        # v5.0：通用评论表（记忆桥所有内容通用）
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS comments (
                id              SERIAL PRIMARY KEY,
                target_type     TEXT NOT NULL,
                target_id       INTEGER NOT NULL,
                parent_id       INTEGER REFERENCES comments(id) ON DELETE CASCADE,
                author          TEXT NOT NULL DEFAULT 'user',
                content         TEXT NOT NULL,
                created_at      TIMESTAMPTZ DEFAULT NOW()
            );
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_comments_target
            ON comments (target_type, target_id);
        """)

        # v5.1：Dream 记忆场景表
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS mem_scenes (
                id              SERIAL PRIMARY KEY,
                title           VARCHAR(200) NOT NULL,
                narrative       TEXT NOT NULL,
                atomic_facts    JSONB DEFAULT '[]',
                foresight       JSONB DEFAULT '[]',
                embedding       JSONB DEFAULT NULL,
                related_memory_ids JSONB DEFAULT '[]',
                status          TEXT DEFAULT 'active',
                created_at      TIMESTAMPTZ DEFAULT NOW(),
                updated_at      TIMESTAMPTZ DEFAULT NOW(),
                created_by_dream_id INTEGER
            );
        """)

        # v5.1+: mem_scenes 向量列（用于后续场景检索）
        has_scene_embedding = await conn.fetchval("""
            SELECT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'mem_scenes' AND column_name = 'embedding'
            )
        """)
        if not has_scene_embedding:
            await conn.execute("ALTER TABLE mem_scenes ADD COLUMN embedding JSONB DEFAULT NULL")
            print("✅ mem_scenes 已添加 embedding 列")

        # v5.1：Dream 执行记录表
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS dream_logs (
                id              SERIAL PRIMARY KEY,
                started_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                finished_at     TIMESTAMPTZ,
                status          TEXT DEFAULT 'running',
                trigger_type    TEXT DEFAULT 'manual',
                model_used      TEXT DEFAULT '',
                memories_processed INTEGER DEFAULT 0,
                memories_deleted   INTEGER DEFAULT 0,
                memories_merged    INTEGER DEFAULT 0,
                scenes_created     INTEGER DEFAULT 0,
                scenes_updated     INTEGER DEFAULT 0,
                foresights_generated INTEGER DEFAULT 0,
                dream_narrative TEXT DEFAULT '',
                structured_result JSONB,
                interrupted_at_memory_id INTEGER
            );
        """)
        await conn.execute("""
            ALTER TABLE dream_logs
            ADD COLUMN IF NOT EXISTS deleted BOOLEAN NOT NULL DEFAULT FALSE
        """)

        # dream_logs 表扩展 — 新增列自动迁移
        for col_name, col_def in [
            ("links_created", "INTEGER DEFAULT 0"),
            ("memories_softened", "INTEGER DEFAULT 0"),
        ]:
            has_col = await conn.fetchval("""
                SELECT EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'dream_logs' AND column_name = $1
                )
            """, col_name)
            if not has_col:
                await conn.execute(f"ALTER TABLE dream_logs ADD COLUMN {col_name} {col_def}")
                print(f"✅ dream_logs 表已添加 {col_name} 列")

        # v5.1：memories 表扩展 — Dream 相关字段
        for col_name, col_def in [
            ("is_permanent", "BOOLEAN DEFAULT FALSE"),
            ("lock_source", "TEXT DEFAULT NULL"),
            ("scene_id", "INTEGER"),
            ("dream_processed_at", "TIMESTAMPTZ"),
        ]:
            has_col = await conn.fetchval("""
                SELECT EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'memories' AND column_name = $1
                )
            """, col_name)
            if not has_col:
                await conn.execute(f"ALTER TABLE memories ADD COLUMN {col_name} {col_def}")
                print(f"✅ memories 表已添加 {col_name} 列")

        # v5.2：记忆热度系统 — 召回追踪 + 情绪标记
        for col_name, col_def in [
            ("emotional_weight", "INTEGER DEFAULT 0"),
            ("access_count", "INTEGER DEFAULT 0"),
            ("access_query_hashes", "JSONB DEFAULT '[]'"),
        ]:
            has_col = await conn.fetchval("""
                SELECT EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'memories' AND column_name = $1
                )
            """, col_name)
            if not has_col:
                await conn.execute(f"ALTER TABLE memories ADD COLUMN {col_name} {col_def}")
                print(f"✅ memories 表已添加 {col_name} 列（热度系统）")

        # v5.2：chat_messages 表扩展 — 情绪标记
        has_emotion = await conn.fetchval("""
            SELECT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'chat_messages' AND column_name = 'emotion_flag'
            )
        """)
        if not has_emotion:
            await conn.execute("ALTER TABLE chat_messages ADD COLUMN emotion_flag TEXT DEFAULT 'normal'")
            print("✅ chat_messages 表已添加 emotion_flag 列")

        # v5.2.1：chat_messages 表扩展 — 记忆事件持久化
        has_memory_event = await conn.fetchval("""
            SELECT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'chat_messages' AND column_name = 'memory_event'
            )
        """)
        if not has_memory_event:
            await conn.execute("ALTER TABLE chat_messages ADD COLUMN memory_event JSONB")
            print("✅ chat_messages 表已添加 memory_event 列")

        # v6.1：chat_messages 表扩展 — 完整前端消息状态同步
        for col_name, col_def in [
            ("status_events", "JSONB"),
            ("handoff_info", "JSONB"),
            ("images", "JSONB"),
        ]:
            has_col = await conn.fetchval("""
                SELECT EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'chat_messages' AND column_name = $1
                )
            """, col_name)
            if not has_col:
                await conn.execute(f"ALTER TABLE chat_messages ADD COLUMN {col_name} {col_def}")
                print(f"✅ chat_messages 表已添加 {col_name} 列（完整消息同步）")

        # W2-02：chat_messages 表扩展 — dream_event / turn_key
        #   dream_event：消息气泡里用户可见的 Dream 过程/结果，跨设备与刷新后应保留。
        #   turn_key：前端消息快照自带的轮次稳定标识，供重放与跨设备对齐使用。
        #   两列一律可空、无默认、不建索引：旧 payload 缺字段时按兼容合同写 NULL，
        #   存量行经 ADD COLUMN 自动为 NULL，前一版本代码不感知也不会写坏。
        #   注意：本列只服务前端消息快照。若日后事件账本（W2-03）出现同名
        #   conversations.turn_key，二者同名不同义，禁止联表推断轮次归属。
        for col_name, col_def in [
            ("dream_event", "JSONB"),
            ("turn_key", "TEXT"),
            ("reminder_source_id", "TEXT"),
        ]:
            has_col = await conn.fetchval("""
                SELECT EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'chat_messages' AND column_name = $1
                )
            """, col_name)
            if not has_col:
                await conn.execute(f"ALTER TABLE chat_messages ADD COLUMN {col_name} {col_def}")
                print(f"✅ chat_messages 表已添加 {col_name} 列（消息身份同步）")

        # W2-03：事件账本 conversations 扩展 — 项目、轮次、用量三重身份。
        # 三态语义（scope_known 取代空串哨兵，与 memories.project_id IS NULL=全局 对齐）：
        #   scope_known=TRUE  + project_id NULL → 明确全局
        #   scope_known=TRUE  + project_id 非空 → 项目对话（含项目已删的历史归属行；
        #                        归属是历史事实，TRUE+非空永不进全局，安全等价且信息保留）
        #   scope_known=FALSE + project_id NULL → 归属未知（存量 + 关闸期 + 不可证），
        #                        不参与任何新循环，永不自动宣称全局
        # 存量行由 DEFAULT FALSE 永久留白，无需也不得回填。
        # turn_id = 该轮 user 事件自身 id，同轮 user 与 assistant 共享。
        # turn_key 是客户端稳定轮次键：它与 chat_messages.turn_key **同名不同义**——
        # 后者只服务前端消息快照，本列服务不可变事件账本，禁止跨表 JOIN 或互推。
        await conn.execute("ALTER TABLE conversations ADD COLUMN IF NOT EXISTS project_id TEXT DEFAULT NULL")
        await conn.execute("ALTER TABLE conversations ADD COLUMN IF NOT EXISTS scope_known BOOLEAN NOT NULL DEFAULT FALSE")
        await conn.execute("ALTER TABLE conversations ADD COLUMN IF NOT EXISTS usage JSONB DEFAULT NULL")
        await conn.execute("ALTER TABLE conversations ADD COLUMN IF NOT EXISTS turn_id BIGINT DEFAULT NULL")
        await conn.execute("ALTER TABLE conversations ADD COLUMN IF NOT EXISTS turn_key TEXT DEFAULT NULL")

        # W2-03：每会话提取游标 + 原子认领的载体。本票只建表、零读写，
        # 接线留给 W2-07（游标、租约、失败重试与历史重生成）。
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS memory_extraction_state (
                session_id                TEXT PRIMARY KEY,
                last_extracted_message_id BIGINT NOT NULL DEFAULT 0,
                claimed_until             TIMESTAMPTZ DEFAULT NULL,
                updated_at                TIMESTAMPTZ DEFAULT NOW()
            );
        """)
        await conn.execute("ALTER TABLE memory_extraction_state ADD COLUMN IF NOT EXISTS claim_token TEXT")

        # W2-04：删除即永久。三类「章」是否决记号，两张版本表用于让在途任务发现素材已变。
        #   session_tombstones —— 整段对话已删：任何普通同步通道都不得再写这个 session。
        #   turn_tombstones    —— 某一轮已被删空：该 turn_key 不得再落旧轮。
        #   message_tombstones —— 某条消息已删：旧设备不得把这个 message ID 单独 PUT 回来；
        #                         同一轮用**新** message ID 重生成不受影响。
        # 三类章都**永久保留**（无到期、本票不做 GC），因为它们回答的是「还能不能写」，
        # 一旦过期失效，一台离线很久的旧设备就能把用户删掉的正文重新种回来。
        # **全仓唯一撤章处是 _restore_conversation_tx（/sync/import-backup）**：
        # 恢复备份是用户明确的「带回来」，普通同步永远不能复活。
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS session_tombstones (
                session_id  TEXT PRIMARY KEY,
                deleted_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS turn_tombstones (
                session_id  TEXT NOT NULL,
                turn_key    TEXT NOT NULL,
                deleted_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (session_id, turn_key)
            );
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS message_tombstones (
                session_id  TEXT NOT NULL,
                message_id  TEXT NOT NULL,
                deleted_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (session_id, message_id)
            );
        """)
        # 来源版本：该会话每发生一次任何删除就 +1。后台任务读素材时快照它，
        # 保存前在同一组锁下重新比对——不等就说明素材已变，丢弃结果并重算一次。
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS session_source_rev (
                session_id  TEXT PRIMARY KEY,
                rev         BIGINT NOT NULL DEFAULT 0,
                updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
        """)
        # 删除世代：reset 每次 +1。请求开始时快照，落账时比对——兜住那些
        # 「reset 发生时还没在任何一张表里留下痕迹」的在途请求（服务端刚生成 session、仍在流式）。
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS deletion_epoch (
                id               SMALLINT PRIMARY KEY CHECK (id = 1),
                reset_generation BIGINT NOT NULL DEFAULT 0
            );
        """)
        await conn.execute(
            "INSERT INTO deletion_epoch (id) VALUES (1) ON CONFLICT (id) DO NOTHING"
        )
        # W2-04 v3：账本行与它来源的那条 Chat 消息之间的稳定关联。
        # 有了它，「这条 message 已被删」就能精确落到账本上，不必再拿 message_id 去猜
        # turn_key，也不必用整轮章去代替单条消息的身份。历史行为空，由无键 legacy 清扫兜底。
        await conn.execute(
            "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS source_message_id TEXT")
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_conversations_source_message "
            "ON conversations (session_id, source_message_id)")
        await _cleanup_sourceless_handoff_dividers(conn)

        # v5.3：时间有效期窗口（MemPalace 启发）
        for col_name, col_def in [
            ("valid_from", "TIMESTAMPTZ DEFAULT NOW()"),
            ("valid_until", "TIMESTAMPTZ"),
            ("softened_at", "TIMESTAMPTZ DEFAULT NULL"),
        ]:
            has_col = await conn.fetchval("""
                SELECT EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'memories' AND column_name = $1
                )
            """, col_name)
            if not has_col:
                await conn.execute(f"ALTER TABLE memories ADD COLUMN {col_name} {col_def}")
                print(f"✅ memories 表已添加 {col_name} 列（时间有效期）")

        # v5.4：日历页面添加 summary 字段（内容概要层级）
        has_summary = await conn.fetchval("""
            SELECT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'calendar_pages' AND column_name = 'summary'
            )
        """)
        if not has_summary:
            await conn.execute("ALTER TABLE calendar_pages ADD COLUMN summary TEXT DEFAULT ''")
            print("✅ calendar_pages 表已添加 summary 列（内容概要）")

        # v5.5：日历页面添加 digest 字段（模型注入用的中间层概要）
        has_digest = await conn.fetchval("""
            SELECT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'calendar_pages' AND column_name = 'digest'
            )
        """)
        if not has_digest:
            await conn.execute("ALTER TABLE calendar_pages ADD COLUMN digest TEXT DEFAULT ''")
            print("✅ calendar_pages 表已添加 digest 列（模型注入概要）")

        # v6.0：日历页面添加 title 字段（用户可编辑的标题）
        has_cal_title = await conn.fetchval("""
            SELECT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'calendar_pages' AND column_name = 'title'
            )
        """)
        if not has_cal_title:
            await conn.execute("ALTER TABLE calendar_pages ADD COLUMN title TEXT DEFAULT ''")
            print("✅ calendar_pages 表已添加 title 列（页面标题）")

        # v5.2：记忆关系标注表（typed edge）
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS memory_edges (
                id          SERIAL PRIMARY KEY,
                from_id     INTEGER NOT NULL,
                from_type   TEXT DEFAULT 'memory',
                to_id       INTEGER NOT NULL,
                to_type     TEXT DEFAULT 'memory',
                edge_type   TEXT NOT NULL,
                reason      TEXT DEFAULT '',
                created_at  TIMESTAMPTZ DEFAULT NOW(),
                created_by  TEXT DEFAULT 'dream'
            );
        """)

        # v5.8：记忆表添加 project_id 列（项目级记忆）
        has_mem_project_id = await conn.fetchval("""
            SELECT EXISTS (
                SELECT 1 FROM information_schema.columns 
                WHERE table_name = 'memories' AND column_name = 'project_id'
            )
        """)
        if not has_mem_project_id:
            await conn.execute("ALTER TABLE memories ADD COLUMN project_id TEXT")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_project ON memories (project_id) WHERE project_id IS NOT NULL")
            print("✅ memories 表已添加 project_id 列")

        # v5.8：项目文件块表（分块 + 向量搜索）
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS project_file_chunks (
                id              SERIAL PRIMARY KEY,
                project_id      TEXT NOT NULL,
                file_id         TEXT NOT NULL,
                file_name       TEXT DEFAULT '',
                chunk_index     INTEGER DEFAULT 0,
                content         TEXT NOT NULL,
                embedding       TEXT,
                created_at      TIMESTAMPTZ DEFAULT NOW()
            );
        """)
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_pfc_project ON project_file_chunks (project_id)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_pfc_file ON project_file_chunks (project_id, file_id)")

        # v5.9：记忆软化系统 — resolution 字段
        has_resolution = await conn.fetchval("""
            SELECT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'memories' AND column_name = 'resolution'
            )
        """)
        if not has_resolution:
            await conn.execute("ALTER TABLE memories ADD COLUMN resolution FLOAT DEFAULT 1.0")
            print("✅ memories 表已添加 resolution 列（记忆软化系统）")

        # KIWI-BACKUP-01：每条记忆一个不随库变化的身份号（uid）。
        # 自增 id 只在这一个库里有意义，换一个库同一个号码可能是另一条记忆；
        # 备份恢复靠 uid 认出「这是同一条」，所以恢复两次不会多出一份，
        # 备份之后改过的那一条会被改回去而不是再添一条。
        # 四句都可以重复执行：加列 → 设默认 → 给旧行补号（每行各不相同）→ 唯一索引。
        await conn.execute("ALTER TABLE memories ADD COLUMN IF NOT EXISTS uid TEXT")
        await conn.execute("ALTER TABLE memories ALTER COLUMN uid SET DEFAULT gen_random_uuid()::text")
        await conn.execute("UPDATE memories SET uid = gen_random_uuid()::text WHERE uid IS NULL")
        await conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_memories_uid ON memories (uid)")

        # v6.2：providers 表添加 api_format 列（openai / anthropic）
        has_api_format = await conn.fetchval("""
            SELECT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'providers' AND column_name = 'api_format'
            )
        """)
        if not has_api_format:
            await conn.execute("ALTER TABLE providers ADD COLUMN api_format TEXT DEFAULT 'openai'")
            print("✅ providers 表已添加 api_format 列（Anthropic 格式支持）")

        # v6.2b：provider_models 表添加 api_format 列（模型级别覆盖供应商默认值）
        has_model_api_format = await conn.fetchval("""
            SELECT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'provider_models' AND column_name = 'api_format'
            )
        """)
        if not has_model_api_format:
            await conn.execute("ALTER TABLE provider_models ADD COLUMN api_format TEXT DEFAULT NULL")
            print("✅ provider_models 表已添加 api_format 列（模型级覆盖）")

        await _init_embedding_schema(conn)

    _w2_04_ready = True
    print("✅ 数据库表结构已就绪（v6.2b 模型级 API 格式支持）")


def w2_04_initialized() -> bool:
    """Whether this process completed the full database initialization path."""
    return _w2_04_ready


async def probe_w2_04_schema() -> bool:
    """Read-only W2-04.1 schema probe used by the capability endpoint."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        return bool(await conn.fetchval("""
            SELECT
                to_regclass('session_tombstones') IS NOT NULL
                AND to_regclass('turn_tombstones') IS NOT NULL
                AND to_regclass('message_tombstones') IS NOT NULL
                AND to_regclass('session_source_rev') IS NOT NULL
                AND to_regclass('deletion_epoch') IS NOT NULL
                AND EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'conversations'
                      AND column_name = 'source_message_id'
                )
                AND EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'chat_messages'
                      AND column_name = 'reminder_source_id'
                )
        """))


# ============================================================
# Embedding 生成
# ============================================================

def _embedding_url(base):
    base = validate_upstream_url(base).rstrip('/')
    for suffix in ('/chat/completions', '/messages', '/completions'):
        if base.endswith(suffix):
            base = base[:-len(suffix)]
            break
    return validate_upstream_url(base + '/embeddings')


async def _resolve_embedding_route_detail():
    from config import get_config
    try:
        panel_model = await get_config('default_embedding_model')
        model = panel_model or EMBEDDING_MODEL
        provider = await resolve_provider_for_model(panel_model) if panel_model else None
    except Exception:
        safe_log('embedding_route_db_error', 'internal_error')
        return None, 'db_error'
    reason = 'no_model' if not model else 'provider_missing'
    if model and provider:
        if not provider.get('api_key'):
            reason = 'provider_no_key'
        elif (provider.get('api_format') or 'openai') != 'openai':
            reason = 'provider_format_anthropic'
        else:
            try:
                url = _embedding_url(provider.get('api_base_url') or '')
                r = EmbeddingRoute(url,provider['api_key'],model,provider['provider_id'],
                                   'openai','provider',provider.get('provider_name'),'')
                return replace(r,profile=embedding_profile_for_route(r)), 'ok'
            except (ValueError, TypeError):
                reason = 'url_invalid'
            except KeyError:
                safe_log('embedding_route_db_error','internal_error')
                return None, 'db_error'
    if model and API_BASE_URL and API_KEY:
        try:
            url = _embedding_url(API_BASE_URL)
            r = EmbeddingRoute(url,API_KEY,model,None,'openai','env',None,'')
            return replace(r,profile=embedding_profile_for_route(r)), 'ok'
        except (ValueError, TypeError):
            reason = 'url_invalid'
    elif reason == 'provider_missing' and (not API_BASE_URL or not API_KEY):
        reason = 'env_incomplete'
    return None, reason


async def _resolve_embedding_route():
    return (await _resolve_embedding_route_detail())[0]


def _embedding_result(route, vector):
    if not is_usable_vector(vector):
        return None
    return EmbeddingResult(vector,route.model_id,route.profile,len(vector),route.provider_id)


async def get_embedding(text: str) -> Optional[EmbeddingResult]:
    try:
        route = await _resolve_embedding_route()
        if route is None:
            return None
        url = validate_upstream_url(route.url)
        async with httpx.AsyncClient(follow_redirects=False, timeout=15) as client:
            resp = await client.post(url,headers={'Authorization':f'Bearer {route.api_key}', 'Content-Type':'application/json'},
                                     json={'model':route.model_id,'input':text})
        if resp.status_code == 200:
            return _embedding_result(route,resp.json()['data'][0]['embedding'])
        safe_log('embedding_failed',f'http_{resp.status_code}')
    except Exception as e:
        safe_log('embedding_failed',e)
    return None


async def get_embeddings_batch(texts: List[str]) -> List[Optional[EmbeddingResult]]:
    n = len(texts)
    if not n:
        return []
    try:
        route = await _resolve_embedding_route()
        if route is None:
            return [None] * n
        url = validate_upstream_url(route.url)
        async with httpx.AsyncClient(follow_redirects=False, timeout=30) as client:
            resp = await client.post(url,headers={'Authorization':f'Bearer {route.api_key}', 'Content-Type':'application/json'},
                                     json={'model':route.model_id,'input':texts})
        if resp.status_code != 200:
            safe_log('embedding_failed',f'http_{resp.status_code}')
            return [None] * n
        data = resp.json().get('data')
        valid = isinstance(data,list) and len(data) == n
        seen = set()
        if valid:
            for item in data:
                idx = item.get('index') if isinstance(item,dict) else None
                if type(idx) is not int or not 0 <= idx < n or idx in seen:
                    valid = False
                    break
                seen.add(idx)
        if not valid:
            safe_log('embedding_batch_index_invalid','internal_error')
            return [None] * n
        results = [None] * n
        for item in data:
            results[item['index']] = _embedding_result(route,item.get('embedding'))
        return results
    except Exception as e:
        safe_log('embedding_failed',e)
        return [None] * n


# ============================================================
# 记忆热度系统（遗忘曲线 + 召回追踪 + 情绪标记）
# ============================================================

# 热度参数默认值（config 表未配置时使用）
_HEAT_DEFAULTS = {
    "half_life_normal": 3.0,
    "half_life_important": 7.0,
    "recall_extend": 0.5,
    "threshold_high": 0.7,
    "threshold_medium": 0.3,
    "importance_line": 8,
    "emotion_line": 6,
}


async def get_heat_params() -> dict:
    """
    从 config 表加载热度参数（v5.4）
    异步调用，调用方加载一次后传给同步的 calculate_heat()
    """
    try:
        from config import get_config_float, get_config_int
        return {
            "half_life_normal": await get_config_float("heat_half_life_normal", _HEAT_DEFAULTS["half_life_normal"]),
            "half_life_important": await get_config_float("heat_half_life_important", _HEAT_DEFAULTS["half_life_important"]),
            "recall_extend": await get_config_float("heat_recall_extend", _HEAT_DEFAULTS["recall_extend"]),
            "threshold_high": await get_config_float("heat_threshold_high", _HEAT_DEFAULTS["threshold_high"]),
            "threshold_medium": await get_config_float("heat_threshold_medium", _HEAT_DEFAULTS["threshold_medium"]),
            "importance_line": await get_config_int("heat_importance_line", _HEAT_DEFAULTS["importance_line"]),
            "emotion_line": await get_config_int("heat_emotion_line", _HEAT_DEFAULTS["emotion_line"]),
        }
    except Exception:
        return dict(_HEAT_DEFAULTS)


def calculate_heat(row, params: dict = None) -> float:
    """
    计算一条记忆的当前热度（0.0 ~ 1.0）
    
    热度 = 初始温度 × 时间衰减 + 召回加成
    
    - 锁定记忆（is_permanent）热度永远 1.0
    - 初始温度由 importance + emotional_weight 决定
    - 时间衰减用半衰期模型，半衰期随 access_count 延长（艾宾浩斯）
    - 召回加成由 access_count + query_diversity 决定
    
    params: 从 get_heat_params() 加载的可配置参数，None 时用默认值
    """
    p = params or _HEAT_DEFAULTS
    # 已失效记忆热度直接归零（v5.4：与 SQL 的 valid_until > NOW() 保持一致）
    valid_until = row.get("valid_until")
    if valid_until is not None:
        try:
            vu = valid_until.replace(tzinfo=timezone.utc) if valid_until.tzinfo is None else valid_until.astimezone(timezone.utc)
            if vu <= datetime.now(timezone.utc):
                return 0.0
        except Exception:
            return 0.0
    
    # 锁定记忆不衰减
    if row.get("is_permanent"):
        return 1.0
    
    importance = row.get("importance", 5)
    emotional_weight = row.get("emotional_weight", 0) or 0
    access_count = row.get("access_count", 0) or 0
    created_at = row.get("created_at")
    
    # --- 冷启动保护 ---
    # 如果一条记忆从未被搜到过（热度系统还没有数据），
    # 不走遗忘曲线，给一个基于 importance 的稳定热度。
    # 等第一次被搜到后（access_count > 0），遗忘曲线才开始生效。
    # emotional_weight <= 2 视为低情绪，也走冷启动保护
    if access_count == 0 and emotional_weight <= 2:
        return min(1.0, 0.3 + importance / 10.0 * 0.5)  # importance=5 → 0.55, importance=8 → 0.7
    
    # --- 初始温度（0.3 ~ 1.0）---
    # importance(1-10) 和 emotional_weight(0-10) 各占一半
    imp_factor = importance / 10.0
    emo_factor = emotional_weight / 10.0
    initial_temp = 0.3 + 0.7 * max(imp_factor, emo_factor)
    initial_temp = min(1.0, initial_temp)
    
    # --- 半衰期（天）---
    # 基础半衰期：普通 vs 重要/高情绪（v5.4：可配置）
    if importance >= p["importance_line"] or emotional_weight >= p["emotion_line"]:
        base_half_life = p["half_life_important"]
    else:
        base_half_life = p["half_life_normal"]
    
    # 每次被召回，半衰期延长（被想起的事忘得更慢）
    half_life = base_half_life * (1.0 + access_count * p["recall_extend"])
    
    # --- 时间衰减 ---
    # v5.10：基准时间取"创建时间"和"上次被想起"中更近的那个
    # 这样冷记忆一旦被用户对话重新命中，时钟就从这一刻重新开始，热度瞬间回升
    # （就像很久没想起的事，突然有人提起，一下子就鲜活了）
    last_accessed = row.get("last_accessed")
    anchor = created_at  # 默认用创建时间
    if last_accessed is not None and access_count > 0:
        try:
            la = last_accessed.astimezone(timezone.utc) if last_accessed.tzinfo else last_accessed.replace(tzinfo=timezone.utc)
            ca = created_at.astimezone(timezone.utc) if created_at.tzinfo else created_at.replace(tzinfo=timezone.utc)
            anchor = max(ca, la)
        except Exception:
            pass

    if anchor:
        try:
            if anchor.tzinfo is not None:
                anchor_utc = anchor.astimezone(timezone.utc)
            else:
                anchor_utc = anchor.replace(tzinfo=timezone.utc)
            age_seconds = (datetime.now(timezone.utc) - anchor_utc).total_seconds()
            age_days = age_seconds / 86400.0
            # 指数衰减：heat = 2^(-age/half_life)
            decay = math.pow(2, -age_days / half_life)
        except Exception:
            decay = 0.5
    else:
        decay = 0.5
    
    # --- 召回加成 ---
    # query_diversity 给额外加分（跨话题都有用的记忆更热）
    query_hashes = row.get("access_query_hashes") or []
    if isinstance(query_hashes, str):
        try:
            query_hashes = json.loads(query_hashes)
        except Exception:
            query_hashes = []
    query_diversity = len(set(query_hashes))
    recall_bonus = min(0.2, access_count * 0.02 + query_diversity * 0.03)
    
    # --- 最终热度 ---
    heat = initial_temp * decay + recall_bonus
    return max(0.0, min(1.0, heat))


# ============================================================
# 对话记录操作
# ============================================================

# W2-03：全局事件的唯一判定式。TRUE+非空（项目对话，含项目已删的历史归属行）与
# FALSE+NULL（归属未知）都不满足它，因此都进不了全局循环。消费者一律引用本常量，
# 不得就地手写条件，避免各处漂移。
CONVERSATIONS_GLOBAL_SCOPE = "scope_known = TRUE AND project_id IS NULL"

# KIWI-PROJ-02：提取素材按「这句话发生在哪」读账本。一行写入时记下的归属就是它的归属，
# 对话后来被移进移出项目不改变它。三种读法，消费者一律经 `_ledger_scope_predicate`：
#   ("global", None)            → 只读归属已知的全局行（即上面的 CONVERSATIONS_GLOBAL_SCOPE）
#   ("live_project", <项目 ID>) → 只读归属已知、属于该项目的行
#   ("global_or_unknown", None) → 事件账本写入开关关着时全局提取用：新行不带归属，只能连同
#                                  归属未知的行一起读；但归属已知是项目的行仍然排除在外——
#                                  这一条不受任何开关控制。
CONVERSATIONS_NOT_PROJECT_SCOPE = "NOT (scope_known = TRUE AND project_id IS NOT NULL)"


def _validate_ledger_scope(ledger_scope) -> None:
    if not isinstance(ledger_scope, tuple) or len(ledger_scope) != 2:
        raise ValueError("invalid ledger_scope")
    mode, pid = ledger_scope
    if mode in ("global", "global_or_unknown") and pid is None:
        return
    if mode == "live_project" and isinstance(pid, str) and pid:
        return
    raise ValueError("invalid ledger_scope")


def _ledger_scope_predicate(ledger_scope, params: list) -> str:
    """把一种素材读法翻成 conversations 上的 WHERE 条件；项目 ID 一律参数化。"""
    _validate_ledger_scope(ledger_scope)
    mode, pid = ledger_scope
    if mode == "global":
        return f"({CONVERSATIONS_GLOBAL_SCOPE})"
    if mode == "global_or_unknown":
        return f"({CONVERSATIONS_NOT_PROJECT_SCOPE})"
    params.append(pid)
    return f"(scope_known = TRUE AND project_id = ${len(params)})"


class SessionDeletedError(Exception):
    """这段对话已被永久删除，普通同步通道不得复活它。"""


class MessageDeletedError(Exception):
    """这条消息已被永久删除；只结清该条 op，不牵连整段仍然活着的对话。"""


# ============================================================
# W2-04 顾问锁：全仓唯一的 key 生成处，禁止各处手拼 hashtext 串
# ============================================================
# 取锁顺序全站固定为 G → S（升序），无环即无死锁。
# **所有这些锁都是事务级的**，必须在显式 `async with conn.transaction():` 里调用：
# 事务外调用会在那条自动提交语句结束时立刻释放，等同于没有保护。

async def _lock_global_shared(conn) -> None:
    """普通写入持共享 G：彼此不排队，但 reset 的排他锁会等它们全部结束。"""
    await conn.execute("SELECT pg_advisory_xact_lock_shared(hashtext('kiwi-delete:*'))")


async def _lock_global_exclusive(conn) -> None:
    """只有 reset 持排他 G：等所有在途普通写入结束，期间新的普通写入等它。"""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext('kiwi-delete:*'))")


async def _lock_session(conn, session_id: str) -> None:
    """同一会话的删与写靠它串行；不同会话取不同 key，互不影响。"""
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext('kiwi-session:' || $1))", session_id
    )


async def _lock_sessions_shared(conn, session_ids) -> None:
    """多来源保存：排序去重后逐个取共享会话锁。

    多个保存之间互不阻塞，但只要任何一个来源正在被删（排他），保存就等它删完——
    等到之后版本比对必然命中，于是走重算路径。排序保证与其他路径同向取锁。
    """
    for sid in sorted({s for s in session_ids if s}):
        await conn.execute(
            "SELECT pg_advisory_xact_lock_shared(hashtext('kiwi-session:' || $1))", sid
        )


async def _lock_sessions_exclusive(conn, session_ids) -> None:
    """多会话排他锁：去重后按 session ID 升序逐个取。

    跨会话清理（换窗副本）会同时动源会话和若干目标会话，而两个会话完全可能互为来源。
    只要所有路径都按同一个顺序取锁，S→T / T→S 的环就不可能形成。
    """
    for session_id in sorted({s for s in session_ids if s}):
        await _lock_session(conn, session_id)


async def _sweep_unlinked_legacy_rows_tx(conn, session_id: str) -> int:
    """清掉这个会话里所有没有稳定关联（source_message_id 为空）的账本行，返回行数。

    露露裁决（v3.2）：能不能说清"这一行来自哪句话"，只看 `source_message_id` 一个字段。
    turn_key 只说得清"哪一轮"——闸门关时代的行连轮都没有，W2-03 时代的行有轮无 ID，
    两种都无法证明被删的那句话不在其中。所以这个会话只要发生一次删除，就把所有无关联
    的行一并清掉：账本是派生物；W2-05 裁决不回填，无关联行按历史档处理，见
    KNOWN_ISSUES。"多删"永远不会让
    删掉的话复活。带关联的行一行不动——它们能自证来自哪条消息。
    """
    swept = await conn.execute(
        """
        DELETE FROM conversations
        WHERE session_id = $1 AND source_message_id IS NULL
        """,
        session_id,
    )
    return _rowcount(swept)


async def _handoff_target_sessions_tx(conn, source_id: str) -> list:
    """哪些会话里还留着从 source_id 搬过来的换窗卡（取锁前先问一次）。"""
    rows = await conn.fetch(
        "SELECT DISTINCT conversation_id FROM chat_messages "
        "WHERE role = 'divider' AND handoff_info->>'sourceId' = $1",
        source_id,
    )
    return [r["conversation_id"] for r in rows]


async def _purge_handoff_copies_tx(conn, source_id: str) -> int:
    """源会话发生任何删除时，清掉别的会话里从它搬过去的换窗卡。

    露露裁决：删了旧对话，新对话就不该再从那里衔接。换窗卡是聊天上下文的副本，
    源正文被删就跟着走。逐 ID 盖章（章挂在**目标**会话上，旧设备也别想 PUT 回来），
    删除，再把每个受影响目标会话的来源版本 +1——目标会话正在跑的整理/提取据此重算。

    调用方必须已经按 `_lock_sessions_exclusive` 取好 {源, 目标...} 的锁。
    """
    rows = await conn.fetch(
        "SELECT id, conversation_id FROM chat_messages "
        "WHERE role = 'divider' AND handoff_info->>'sourceId' = $1",
        source_id,
    )
    if not rows:
        return 0
    await conn.executemany(
        "INSERT INTO message_tombstones (session_id, message_id) VALUES ($1, $2) "
        "ON CONFLICT DO NOTHING",
        [(r["conversation_id"], r["id"]) for r in rows],
    )
    await conn.execute(
        "DELETE FROM chat_messages WHERE id = ANY($1::text[])", [r["id"] for r in rows])
    for target in sorted({r["conversation_id"] for r in rows}):
        await _bump_source_rev_tx(conn, target)
    return len(rows)


async def _handoff_source_alive_tx(conn, source_id: str, source_rev) -> bool:
    """这张换窗卡的来源现在还在、版本还对得上吗？

    来源已删（会话章）、目录里根本没有、或版本已经往前走过，都说明这张卡浓缩的是
    删除前的正文——它是"终检通过之后源才被删、Chat 更晚才 PUT"那条迟到路径的产物。
    """
    if not source_id or not isinstance(source_rev, int) or isinstance(source_rev, bool):
        return False
    if await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM session_tombstones WHERE session_id = $1)", source_id
    ):
        return False
    if not await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM chat_conversations WHERE id = $1)", source_id
    ):
        return False
    return await _source_rev_tx(conn, source_id) == source_rev


async def _cleanup_sourceless_handoff_dividers(conn) -> int:
    """一次性清掉历史遗留的、追不到来源的换窗卡（幂等迁移）。

    露露已裁定换窗卡是聊天副本，那么"因为旧版本没记 sourceId 所以永远查不出它浓缩的
    是不是已删对话"就不能当成永久边界留着。清一次，之后新写入强制带 sourceId + sourceRev。
    """
    rows = await conn.fetch(
        "SELECT id, conversation_id FROM chat_messages "
        "WHERE role = 'divider' AND handoff_info IS NOT NULL "
        "  AND NULLIF(BTRIM(COALESCE(handoff_info->>'sourceId', '')), '') IS NULL"
    )
    if not rows:
        return 0
    await conn.executemany(
        "INSERT INTO message_tombstones (session_id, message_id) VALUES ($1, $2) "
        "ON CONFLICT DO NOTHING",
        [(r["conversation_id"], r["id"]) for r in rows],
    )
    await conn.execute(
        "DELETE FROM chat_messages WHERE id = ANY($1::text[])", [r["id"] for r in rows])
    for target in sorted({r["conversation_id"] for r in rows}):
        await _bump_source_rev_tx(conn, target)
    print(f"event=handoff_legacy_cleanup purged={len(rows)} increment=1")
    return len(rows)


async def _tombstone_status_tx(conn, session_id: str, *, turn_key: str = None,
                               reset_generation: int = None):
    """事务内判定这个会话/轮次此刻还能不能写；返回 None 表示可以。

    顺序固定：世代 → 会话章 → 轮次章。调用方必须已经取好 G 与 S 锁，
    否则「查了没章、写的时候章已落」的竞态依然存在。
    """
    if reset_generation is not None:
        current = await conn.fetchval("SELECT reset_generation FROM deletion_epoch WHERE id = 1")
        if current is not None and current > reset_generation:
            return "reset"
    if await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM session_tombstones WHERE session_id = $1)", session_id
    ):
        return "session"
    if turn_key and await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM turn_tombstones WHERE session_id = $1 AND turn_key = $2)",
        session_id, turn_key,
    ):
        return "turn"
    return None


async def _message_tombstoned_tx(conn, session_id: str, message_id: str) -> bool:
    """这条 message ID 是否已被单删过——旧设备不得把它 PUT 回来。"""
    return bool(await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM message_tombstones WHERE session_id = $1 AND message_id = $2)",
        session_id, message_id,
    ))


async def _bump_source_rev_tx(conn, session_id: str) -> int:
    """该会话发生了一次删除：来源版本 +1，返回新值。"""
    return await conn.fetchval(
        "INSERT INTO session_source_rev (session_id, rev) VALUES ($1, 1) "
        "ON CONFLICT (session_id) DO UPDATE "
        "SET rev = session_source_rev.rev + 1, updated_at = NOW() "
        "RETURNING rev",
        session_id,
    )


async def _stamp_session_tx(conn, session_id: str) -> None:
    await conn.execute(
        "INSERT INTO session_tombstones (session_id) VALUES ($1) ON CONFLICT DO NOTHING",
        session_id,
    )


async def _stamp_visible_messages_tx(conn, session_id: str) -> dict:
    """Stamp every currently visible message id and turn key for one session.

    The front-end snapshot and the immutable event ledger are separate copies.
    A ledger row may already exist before Chat has uploaded the matching
    ``chat_messages`` row, so deletion must take the non-empty union of both.
    The two set-based statements keep the lock window independent of message
    count and run inside the caller's existing transaction.
    """
    messages = await conn.execute("""
        INSERT INTO message_tombstones (session_id, message_id)
        SELECT $1, visible.message_id
        FROM (
            SELECT id AS message_id
            FROM chat_messages
            WHERE conversation_id = $1 AND NULLIF(BTRIM(id), '') IS NOT NULL
            UNION
            SELECT source_message_id AS message_id
            FROM conversations
            WHERE session_id = $1
              AND NULLIF(BTRIM(source_message_id), '') IS NOT NULL
        ) AS visible
        ON CONFLICT DO NOTHING
    """, session_id)
    turns = await conn.execute("""
        INSERT INTO turn_tombstones (session_id, turn_key)
        SELECT $1, visible.turn_key
        FROM (
            SELECT turn_key
            FROM chat_messages
            WHERE conversation_id = $1 AND NULLIF(BTRIM(turn_key), '') IS NOT NULL
            UNION
            SELECT turn_key
            FROM conversations
            WHERE session_id = $1 AND NULLIF(BTRIM(turn_key), '') IS NOT NULL
        ) AS visible
        ON CONFLICT DO NOTHING
    """, session_id)
    return {"messages": _rowcount(messages), "turns": _rowcount(turns)}


def _rowcount(status) -> int:
    """从 asyncpg 命令标签（'DELETE 3'）取受影响行数；解析不出来按 0，绝不猜大。"""
    try:
        return max(0, int(str(status).split()[-1]))
    except (ValueError, IndexError, TypeError):
        return 0


async def get_source_rev(session_id: str) -> int:
    """读该会话当前来源版本；没有行视为 0。"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        value = await conn.fetchval(
            "SELECT rev FROM session_source_rev WHERE session_id = $1", session_id
        )
    return 0 if value is None else value


async def get_reset_generation():
    """读当前 reset 世代；请求入口取一次快照，落账时用它兜住在途请求。

    读不到就返回 None（该写入不带世代判据），绝不让一次聊天请求因此失败：会话章与轮次章
    仍然在写入事务里逐条验，这里丢掉的只是"重置期间在途请求"这一层额外兜底。
    """
    try:
        return await _current_reset_generation()
    except Exception:
        print("event=reset_generation_unavailable increment=1")
        return None


async def is_session_deleted(session_id: str) -> bool:
    """这段对话是否已经盖上会话章（被永久删除）。"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        return bool(await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM session_tombstones WHERE session_id = $1)", session_id
        ))


# ============================================================
# W2-04 后台任务：读时快照版本，保存时同锁比对
# ============================================================

class SourceSnapshotError(Exception):
    """一次读取里正文与版本自相矛盾——只可能来自并发删除，保存必须放弃（fail closed）。"""


async def _current_reset_generation(conn=None) -> int:
    """当前 reset 世代；没有单例行视为 0。"""
    if conn is not None:
        value = await conn.fetchval("SELECT reset_generation FROM deletion_epoch WHERE id = 1")
        return 0 if value is None else value
    pool = await get_pool()
    async with pool.acquire() as conn2:
        return await _current_reset_generation(conn2)


async def _build_source_snapshot(rows, *, session_key: str) -> dict:
    """把一次素材读取组装成不可变快照：正文 + 每个来源会话的版本 + 全局世代。

    同一份快照里同一会话出现两个 rev、或各行世代不一致，说明这份正文横跨了一次删除，
    宁可抛错放弃也不保存——保存下去就是把半新半旧的素材当成一致素材写进记忆。
    """
    sources: dict = {}
    generation = None
    for row in rows:
        row_generation = row["reset_generation"]
        if generation is None:
            generation = row_generation
        elif generation != row_generation:
            raise SourceSnapshotError("reset generation differs within one snapshot")
        session_id = row[session_key]
        if not session_id:
            continue
        rev = row["source_rev"]
        if sources.setdefault(session_id, rev) != rev:
            raise SourceSnapshotError("source revision differs within one snapshot")
    if generation is None:
        # 一行素材都没有：没有正文要保护，取当前世代即可
        generation = await _current_reset_generation()
    return {
        "rows": tuple(rows),
        "sources": MappingProxyType(sources),
        "generation": generation,
    }


async def save_if_sources_unchanged(conn, snapshot: dict, save_fn):
    """在调用方已开启的显式事务里比对来源版本，一致才整批保存。

    锁序与所有删除路径同向：shared(G) → 逐个 shared(S(sid))。比对、保存与提交共用
    同一连接、同一事务、同一组锁，所以一次删除要么排在整批之前（比对不等，返回
    `("changed", None)`，不调 save_fn），要么排在整批之后（整批已提交，删除照常盖章清账），
    没有第三种中间态。

    `save_fn(conn)` 只能调用 conn-aware 的 `_tx` 原语：LLM、embedding、搜索、去重与候选
    边计算必须在取锁之前做完，锁内一次外呼都不许有。整批任一步抛错则整批回滚。
    """
    sources = snapshot.get("sources") or {}
    await _lock_global_shared(conn)
    await _lock_sessions_shared(conn, sources.keys())
    if await _current_reset_generation(conn) != snapshot.get("generation"):
        return "changed", None
    for session_id in sorted(sources):
        current = await conn.fetchval(
            "SELECT rev FROM session_source_rev WHERE session_id = $1", session_id
        )
        if (0 if current is None else current) != sources[session_id]:
            return "changed", None
    return "saved", await save_fn(conn)


async def save_message(session_id: str, role: str, content: str, model: str = ""):
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO conversations (session_id, role, content, model) VALUES ($1, $2, $3, $4)",
            session_id, role, content, model,
        )


async def delete_latest_assistant_message(session_id: str):
    pool = await get_pool()
    async with pool.acquire() as conn:
        await _delete_latest_assistant_message_tx(conn, session_id)


async def _delete_latest_assistant_message_tx(conn, session_id: str) -> None:
    """在调用方的事务里撤掉该会话最后一条 assistant 行（重生成用）。"""
    await conn.execute(
        """
        DELETE FROM conversations
        WHERE id = (
            SELECT id FROM conversations
            WHERE session_id = $1 AND role = 'assistant'
            ORDER BY created_at DESC, id DESC
            LIMIT 1
        )
        """,
        session_id,
    )


async def get_recent_messages(session_id: str, limit: int = 20):
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT role, content, created_at FROM conversations WHERE session_id = $1 "
            "ORDER BY created_at DESC, id DESC LIMIT $2",
            session_id, limit,
        )
        return list(reversed(rows))


async def get_recent_conversation(limit: int = 20, *, ledger_scope=None):
    """获取最近 N 条对话记录（不限 session，按时间倒序取再正序返回）。

    每行同时带回 `session_id`、该会话的 `source_rev`（缺行为 0）与全局 `reset_generation`，
    **且必须来自这一条 SELECT 的同一快照**：若先读正文再补查版本，一次删除恰好夹在两次
    查询之间时会造出「旧正文 + 新版本」——这是唯一能骗过保存前比对的组合。

    `ledger_scope`（仅关键字，KIWI-PROJ-02）：给了就只读该归属的行，N 数的是过滤之后的行；
    不给是旧签名旧语义（不分归属）。**提取素材的调用方必须显式给**，见
    `_ledger_scope_predicate`。过滤条件就在这同一条 SELECT 里，快照合同不变。
    """
    params: list = []
    where = ""
    if ledger_scope is not None:
        where = "WHERE " + _ledger_scope_predicate(ledger_scope, params) + " "
    params.append(limit)
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT c.role, c.content, c.created_at, c.session_id, "
            "       COALESCE(r.rev, 0) AS source_rev, "
            "       (SELECT reset_generation FROM deletion_epoch WHERE id = 1) AS reset_generation "
            "FROM conversations c "
            "LEFT JOIN session_source_rev r ON r.session_id = c.session_id "
            f"{where}"
            f"ORDER BY c.created_at DESC, c.id DESC LIMIT ${len(params)}",
            *params,
        )
        return list(reversed(rows))


async def snapshot_recent_conversation(limit: int = 20, *, ledger_scope=None) -> dict:
    """把最近 N 条对话读成一份不可变素材快照，交给 `save_if_sources_unchanged` 比对。

    返回 `{"rows": (...), "sources": {session_id: rev}, "generation": int}`。
    `ledger_scope` 含义同 `get_recent_conversation`。
    """
    return await _build_source_snapshot(
        await get_recent_conversation(limit=limit, ledger_scope=ledger_scope),
        session_key="session_id",
    )


async def _resolve_scope_tx(conn, session_id: str, *, client_gave_conv_id: bool,
                            project_id_present: bool, payload_project_id, identity_source: str = "body"):
    """在事务内生成本轮唯一 scope 快照的五个冻结字段。

    返回 ``(scope_known, ledger_project_id, context_mode,
    context_project_id, event_code)``。账本归属记录历史事实；读取授权只给仍存活的
    项目。隔离态保留全局生活底座，但绝不读取已删/未验证项目的私有残留。
    """
    if identity_source == "header":
        metadata = None
    else:
        metadata = await conn.fetchrow(
            "SELECT project_id FROM chat_conversations WHERE id = $1", session_id
        )
    if metadata is not None:
        meta_pid = metadata["project_id"]
        if meta_pid:
            project_alive = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM chat_projects WHERE id = $1)", meta_pid
            )
            if not project_alive:
                return (True, meta_pid, "quarantined_project", None,
                        "scope_project_missing")
            if project_id_present and payload_project_id != meta_pid:
                return (True, meta_pid, "live_project", meta_pid,
                        "scope_mismatch")
            return True, meta_pid, "live_project", meta_pid, None
        if project_id_present and payload_project_id is not None:
            return True, None, "global", None, "scope_mismatch"
        return True, None, "global", None, None

    # 会话 ID 的来源不改变项目能否被数据库验证。参数保留在签名中，供既有
    # 调用方与守卫明确记录入口事实。
    _ = client_gave_conv_id
    if not project_id_present:
        return True, None, "global", None, "scope_default_global"
    if payload_project_id is None:
        return True, None, "global", None, None
    if (isinstance(payload_project_id, str)
            and payload_project_id.strip()
            and len(payload_project_id) <= 128):
        payload_alive = await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM chat_projects WHERE id = $1)", payload_project_id
        )
        if payload_alive:
            return (True, payload_project_id, "live_project", payload_project_id,
                    "scope_payload_trusted")
    return False, None, "quarantined_project", None, "scope_unverified"


async def resolve_scope_snapshot(session_id: str, *, client_gave_conv_id: bool,
                                 project_id_present: bool, payload_project_id, identity_source: str = "body"):
    """Resolve one immutable request scope before prompt/tool/provider work begins."""
    # Pure ASGI/tool-stream regression fixtures intentionally run without PostgreSQL.
    # In that environment only the two database-independent outcomes are possible:
    # ordinary missing/null input is global; any claimed project fails closed.
    if not DATABASE_URL:
        if not project_id_present:
            return True, None, "global", None, "scope_default_global"
        if payload_project_id is None:
            return True, None, "global", None, None
        return False, None, "quarantined_project", None, "scope_unverified"
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            return await _resolve_scope_tx(
                conn,
                session_id,
                client_gave_conv_id=client_gave_conv_id,
                project_id_present=project_id_present,
                payload_project_id=payload_project_id,
                identity_source=identity_source,
            )


async def _reconcile_bucket_tx(conn, ids_sql: str, session_id: str,
                               sample_limit: int) -> dict:
    """Count every defect row/group while returning only bounded integer samples."""
    row = await conn.fetchrow(
        f"""
        WITH defects AS ({ids_sql}), sampled AS (
            SELECT id FROM defects ORDER BY id LIMIT $2
        )
        SELECT (SELECT COUNT(*) FROM defects) AS count,
               COALESCE((SELECT array_agg(id ORDER BY id) FROM sampled),
                        ARRAY[]::BIGINT[]) AS ids
        """,
        session_id,
        sample_limit,
    )
    return {"count": int(row["count"]), "ids": [int(value) for value in row["ids"]]}


def _ledger_survivor_sql(alias: str) -> str:
    """SQL predicate for rows that survived a matching privacy tombstone."""
    return f"""
        (EXISTS (SELECT 1 FROM session_tombstones st
                 WHERE st.session_id = {alias}.session_id)
         OR ({alias}.turn_key IS NOT NULL AND EXISTS (
                SELECT 1 FROM turn_tombstones tt
                WHERE tt.session_id = {alias}.session_id
                  AND tt.turn_key = {alias}.turn_key))
         OR ({alias}.source_message_id IS NOT NULL AND EXISTS (
                SELECT 1 FROM message_tombstones mt
                WHERE mt.session_id = {alias}.session_id
                  AND mt.message_id = {alias}.source_message_id)))
    """


async def _reconcile_event_ledger_tx(conn, *, session_id: str,
                                     sample_limit: int) -> dict:
    """Collect W2-05 facts and evidence inside one immutable database snapshot."""
    scope_filter = "($1::TEXT IS NULL OR c.session_id = $1)"
    totals = await conn.fetchrow(
        f"""
        SELECT COUNT(*) AS total_rows,
               COUNT(*) FILTER (WHERE role = 'user') AS user_rows,
               COUNT(*) FILTER (WHERE role = 'assistant') AS assistant_rows,
               COUNT(*) FILTER (WHERE role NOT IN ('user', 'assistant')) AS other_rows,
               COUNT(*) FILTER (WHERE scope_known IS TRUE AND project_id IS NULL) AS known_global,
               COUNT(*) FILTER (WHERE scope_known IS TRUE AND project_id IS NOT NULL) AS known_project,
               COUNT(*) FILTER (WHERE scope_known IS FALSE) AS unknown
        FROM conversations c WHERE {scope_filter}
        """,
        session_id,
    )
    matrix_rows = await conn.fetch(
        f"""
        SELECT (turn_id IS NOT NULL)::INT AS has_turn_id,
               (turn_key IS NOT NULL)::INT AS has_turn_key,
               (source_message_id IS NOT NULL)::INT AS has_source_message_id,
               scope_known::INT AS scope_known,
               (project_id IS NOT NULL)::INT AS has_project_id,
               (role = 'assistant' AND usage IS NOT NULL)::INT AS has_usage,
               COUNT(*) AS count
        FROM conversations c WHERE {scope_filter}
        GROUP BY 1,2,3,4,5,6 ORDER BY 1,2,3,4,5,6
        """,
        session_id,
    )
    matrix = {
        (f"tid={row['has_turn_id']},tkey={row['has_turn_key']},"
         f"smid={row['has_source_message_id']},known={row['scope_known']},"
         f"pid={row['has_project_id']},usage={row['has_usage']}"): int(row["count"])
        for row in matrix_rows
    }

    survivor = _ledger_survivor_sql("c")
    assistant_survivor = _ledger_survivor_sql("a")
    exact_evidence = """
        a.turn_key IS NOT NULL AND EXISTS (
            SELECT 1 FROM message_tombstones mt
            WHERE mt.session_id = a.session_id AND mt.message_id = a.turn_key)
    """
    missing_user = """
        NOT EXISTS (SELECT 1 FROM conversations u
                    WHERE u.id = a.turn_id AND u.role = 'user')
    """
    anchor_is_non_user = """
        EXISTS (SELECT 1 FROM conversations anchor
                WHERE anchor.id = a.turn_id AND anchor.role <> 'user')
    """

    queries = {
        "unknown_scope_excluded": f"""
            SELECT c.id FROM conversations c
            WHERE {scope_filter} AND c.scope_known IS FALSE AND NOT {survivor}
        """,
        "user_deleted_keeps_assistant_exact": f"""
            SELECT a.id FROM conversations a
            WHERE ($1::TEXT IS NULL OR a.session_id = $1)
              AND a.role='assistant' AND a.scope_known IS TRUE
              AND {missing_user} AND {exact_evidence}
              AND NOT {assistant_survivor}
        """,
        "deletion_anchor_unverifiable": f"""
            SELECT a.id FROM conversations a
            WHERE ($1::TEXT IS NULL OR a.session_id = $1)
              AND a.role='assistant' AND a.scope_known IS TRUE
              AND {missing_user} AND NOT ({exact_evidence})
              AND NOT ({anchor_is_non_user}) AND NOT {assistant_survivor}
              AND EXISTS (SELECT 1 FROM session_source_rev r
                          WHERE r.session_id=a.session_id AND r.rev>0)
        """,
        "assistant_without_usage": f"""
            SELECT a.id FROM conversations a
            JOIN conversations u ON u.id=a.turn_id
                                AND u.role='user'
                                AND u.session_id=a.session_id
            WHERE ($1::TEXT IS NULL OR a.session_id=$1)
              AND a.role='assistant' AND a.scope_known IS TRUE
              AND u.scope_known IS TRUE AND a.usage IS NULL
              AND u.id<a.id
              AND a.project_id IS NOT DISTINCT FROM u.project_id
              AND a.turn_key IS NOT DISTINCT FROM u.turn_key
              AND (SELECT COUNT(*) FROM conversations du
                   WHERE du.session_id=a.session_id AND du.turn_id=a.turn_id
                     AND du.role='user' AND du.scope_known IS TRUE)=1
              AND NOT {assistant_survivor}
        """,
        "turn_orphan": f"""
            SELECT a.id FROM conversations a
            WHERE ($1::TEXT IS NULL OR a.session_id = $1)
              AND a.role='assistant' AND a.scope_known IS TRUE
              AND {missing_user} AND NOT ({exact_evidence})
              AND NOT ({anchor_is_non_user}) AND NOT {assistant_survivor}
              AND NOT EXISTS (SELECT 1 FROM session_source_rev r
                              WHERE r.session_id=a.session_id AND r.rev>0)
        """,
        "turn_cross_session": """
            SELECT a.id FROM conversations a
            WHERE ($1::TEXT IS NULL OR a.session_id=$1)
              AND a.role='assistant' AND a.scope_known IS TRUE
              AND EXISTS (SELECT 1 FROM conversations u WHERE u.id=a.turn_id
                          AND u.role='user' AND u.session_id<>a.session_id)
        """,
        "order_break": """
            SELECT a.id FROM conversations a
            WHERE ($1::TEXT IS NULL OR a.session_id=$1)
              AND a.role='assistant' AND a.scope_known IS TRUE
              AND EXISTS (SELECT 1 FROM conversations u WHERE u.id=a.turn_id
                          AND u.role='user' AND u.session_id=a.session_id
                          AND u.scope_known IS TRUE AND a.id<u.id)
        """,
        "scope_split": """
            SELECT MIN(c.id) AS id FROM conversations c
            WHERE ($1::TEXT IS NULL OR c.session_id=$1) AND c.turn_id IS NOT NULL
            GROUP BY c.session_id,c.turn_id
            HAVING COUNT(DISTINCT (c.scope_known,c.project_id))>1
        """,
        "duplicate_user_in_turn": """
            SELECT MIN(c.id) AS id FROM conversations c
            WHERE ($1::TEXT IS NULL OR c.session_id=$1) AND c.role='user'
              AND c.scope_known IS TRUE AND c.turn_id IS NOT NULL
            GROUP BY c.session_id,c.turn_id HAVING COUNT(*)>1
        """,
        "turn_key_conflict": """
            SELECT MIN(c.id) AS id FROM conversations c
            WHERE ($1::TEXT IS NULL OR c.session_id=$1) AND c.scope_known IS TRUE
              AND c.turn_key IS NOT NULL AND c.turn_id IS NOT NULL
            GROUP BY c.session_id,c.turn_key HAVING COUNT(DISTINCT c.turn_id)>1
        """,
        "session_tombstone_survivor": """
            SELECT c.id FROM conversations c
            WHERE ($1::TEXT IS NULL OR c.session_id=$1)
              AND EXISTS (SELECT 1 FROM session_tombstones st
                          WHERE st.session_id=c.session_id)
        """,
        "turn_tombstone_survivor": """
            SELECT c.id FROM conversations c
            WHERE ($1::TEXT IS NULL OR c.session_id=$1) AND c.turn_key IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM session_tombstones st
                              WHERE st.session_id=c.session_id)
              AND EXISTS (SELECT 1 FROM turn_tombstones tt
                          WHERE tt.session_id=c.session_id AND tt.turn_key=c.turn_key)
        """,
        "message_tombstone_survivor": """
            SELECT c.id FROM conversations c
            WHERE ($1::TEXT IS NULL OR c.session_id=$1)
              AND c.source_message_id IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM session_tombstones st
                              WHERE st.session_id=c.session_id)
              AND NOT (c.turn_key IS NOT NULL AND EXISTS (
                  SELECT 1 FROM turn_tombstones tt
                  WHERE tt.session_id=c.session_id AND tt.turn_key=c.turn_key))
              AND EXISTS (SELECT 1 FROM message_tombstones mt
                          WHERE mt.session_id=c.session_id
                            AND mt.message_id=c.source_message_id)
        """,
        "user_anchor_invalid": """
            SELECT c.id FROM conversations c
            WHERE ($1::TEXT IS NULL OR c.session_id=$1)
              AND c.scope_known IS TRUE AND c.role='user'
              AND (c.turn_id IS NULL OR c.turn_id<>c.id)
        """,
        "assistant_anchor_non_user": """
            SELECT a.id FROM conversations a
            WHERE ($1::TEXT IS NULL OR a.session_id=$1)
              AND a.scope_known IS TRUE AND a.role='assistant'
              AND EXISTS (SELECT 1 FROM conversations anchor
                          WHERE anchor.id=a.turn_id AND anchor.role<>'user')
        """,
        "role_invalid": """
            SELECT c.id FROM conversations c
            WHERE ($1::TEXT IS NULL OR c.session_id=$1)
              AND c.scope_known IS TRUE AND c.role NOT IN ('user','assistant')
        """,
        "turn_key_split": """
            SELECT MIN(c.id) AS id FROM conversations c
            WHERE ($1::TEXT IS NULL OR c.session_id=$1)
              AND c.scope_known IS TRUE AND c.turn_id IS NOT NULL
            GROUP BY c.session_id,c.turn_id
            HAVING COUNT(DISTINCT COALESCE(c.turn_key, '__W205_NULL_TURN_KEY__'))>1
        """,
    }
    explained_names = (
        "unknown_scope_excluded", "user_deleted_keeps_assistant_exact",
        "deletion_anchor_unverifiable", "assistant_without_usage",
    )
    unexplained_names = (
        "turn_orphan", "turn_cross_session", "order_break", "scope_split",
        "duplicate_user_in_turn", "turn_key_conflict",
        "session_tombstone_survivor", "turn_tombstone_survivor",
        "message_tombstone_survivor", "user_anchor_invalid",
        "assistant_anchor_non_user", "role_invalid", "turn_key_split",
    )
    explained = {
        name: await _reconcile_bucket_tx(conn, queries[name], session_id, sample_limit)
        for name in explained_names
    }
    unexplained = {
        name: await _reconcile_bucket_tx(conn, queries[name], session_id, sample_limit)
        for name in unexplained_names
    }
    return {
        "ok": all(bucket["count"] == 0 for bucket in unexplained.values()),
        "total_rows": int(totals["total_rows"]),
        "roles": {"user": int(totals["user_rows"]),
                  "assistant": int(totals["assistant_rows"]),
                  "other": int(totals["other_rows"])},
        "scope": {"known_global": int(totals["known_global"]),
                  "known_project": int(totals["known_project"]),
                  "unknown": int(totals["unknown"])},
        "matrix": matrix,
        "explained": explained,
        "unexplained": unexplained,
    }


async def reconcile_event_ledger(*, session_id: str = None,
                                 sample_limit: int = 50) -> dict:
    """Run the W2-05 audit in one repeatable-read, read-only transaction."""
    if isinstance(sample_limit, bool) or not isinstance(sample_limit, int):
        raise ValueError("sample_limit must be an integer from 1 to 500")
    if not 1 <= sample_limit <= 500:
        raise ValueError("sample_limit must be between 1 and 500")
    if session_id is not None and not isinstance(session_id, str):
        raise ValueError("session_id must be a string or None")
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            return await _reconcile_event_ledger_tx(
                conn, session_id=session_id, sample_limit=sample_limit)


_NORMALIZED_USAGE_KEYS = {"prompt", "completion", "cached"}


def normalize_usage_for_storage(usage):
    """把一份 usage 归一化为 {prompt, completion, cached}，供事件账本落 usage 列。

    兼容 OpenAI（prompt_tokens / completion_tokens / prompt_tokens_details.cached_tokens）
    与 Anthropic 风格（input_tokens / output_tokens / cache_read_input_tokens）。
    非 dict 或空 → None。

    **幂等**：已经是归一化形状的输入原样返回。流式路径按轮累加的是归一化值，
    落库时会再经过本函数一次；若不幂等，第二次会把三个字段全部清零。
    """
    if not isinstance(usage, dict) or not usage:
        return None
    if set(usage) == _NORMALIZED_USAGE_KEYS:
        return dict(usage)

    cache_creation = usage.get("cache_creation_input_tokens") or 0
    cache_read = usage.get("cache_read_input_tokens") or 0

    prompt_tokens = usage.get("prompt_tokens")
    if prompt_tokens is None:
        # Anthropic 口径：input_tokens **不含**缓存部分，真实总输入还要把
        # cache_creation_input_tokens 与 cache_read_input_tokens 加回来。
        # 工具循环在 from_anthropic_response() 之前就归一化原始 usage，拿到的
        # 正是这种形状；漏加会让开了 prompt cache 的多轮工具聊天持续少记。
        prompt = (usage.get("input_tokens") or 0) + cache_creation + cache_read
    else:
        # OpenAI 口径：prompt_tokens 已经把 cached_tokens 算在内，不得重复累加。
        prompt = prompt_tokens

    details = usage.get("prompt_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    if cached is None:
        # cached 只记「读命中」，不含 cache creation——后者是首次写入的成本。
        cached = usage.get("cached_tokens") or cache_read or 0

    return {
        "prompt": prompt,
        "completion": usage.get("completion_tokens") or usage.get("output_tokens") or 0,
        "cached": cached or 0,
    }


_LEDGER_INSERT_SQL = (
    "INSERT INTO conversations "
    "(session_id, role, content, model, project_id, scope_known, usage, turn_id, turn_key, "
    " source_message_id) "
    "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)"
)


async def _regen_turn_tx(conn, session_id, assistant_content, model,
                         scope_known, project_id, usage, turn_key,
                         assistant_message_id=None):
    """事务内的重生成：先定目标轮，再互斥选材，最后按 id 精确删并追加新回复。

    绝不先删后猜。turn_id 非空与 legacy NULL 两条候选分支互斥、禁止 OR 混选——
    混合期（闸门开→关→开）关闸行与新轮并存时，OR 混选会让带合法 turn_id 的新轮
    误删后写入的 NULL 行。
    """
    # 连身份一起取回：替换进来的 assistant 必须继承目标 user 的轮次与归属，
    # 而不是用「本次请求」重新判定的那份——否则同一轮会被撕成两半。
    latest_user = await conn.fetchrow(
        "SELECT id, turn_id, turn_key, scope_known, project_id FROM conversations "
        "WHERE session_id = $1 AND role = 'user' "
        "ORDER BY created_at DESC, id DESC LIMIT 1",
        session_id,
    )

    if latest_user is None:
        # 账本里没有该 session 的 user 行：带键必然查无 → 放弃；缺键走 orphan 分支。
        # 本分支没有 user_id，不得复用 id > user_id 条件。
        if turn_key is not None:
            print("event=regen_target_invalid increment=1")
            return {"ok": False, "path": "regen", "code": "regen_target_invalid"}
        await conn.execute(
            """
            DELETE FROM conversations WHERE id = (
                SELECT id FROM conversations WHERE session_id = $1 AND role = 'assistant'
                AND turn_id IS NULL ORDER BY created_at DESC, id DESC LIMIT 1)
            """,
            session_id,
        )
        await conn.execute(
            _LEDGER_INSERT_SQL, session_id, "assistant", assistant_content, model,
            project_id, scope_known, _to_json(normalize_usage_for_storage(usage)), None, turn_key,
            assistant_message_id,
        )
        print("event=turn_orphan increment=1")
        return {"ok": True, "path": "regen", "turn_id": None}

    user_id, latest_turn = latest_user["id"], latest_user["turn_id"]

    if turn_key is not None:
        # 事务内解析（不走独立连接，保证与选材/删除同一快照）：
        # 键指向的轮必须就是最新轮，否则一律放弃——绝不猜测，也绝不改写历史轮。
        key_turn = await conn.fetchval(
            "SELECT turn_id FROM conversations WHERE session_id = $1 AND role = 'user' "
            "AND turn_key = $2 ORDER BY id DESC LIMIT 1",
            session_id, turn_key,
        )
        if key_turn is None or key_turn != latest_turn:
            print("event=regen_target_invalid increment=1")
            return {"ok": False, "path": "regen", "code": "regen_target_invalid"}

    if latest_turn is not None:
        await conn.execute(
            """
            DELETE FROM conversations WHERE id = (
                SELECT id FROM conversations WHERE session_id = $1 AND role = 'assistant'
                AND turn_id = $2 ORDER BY created_at DESC, id DESC LIMIT 1)
            """,
            session_id, latest_turn,
        )
    else:
        await conn.execute(
            """
            DELETE FROM conversations WHERE id = (
                SELECT id FROM conversations WHERE session_id = $1 AND role = 'assistant'
                AND turn_id IS NULL AND id > $2 ORDER BY created_at DESC, id DESC LIMIT 1)
            """,
            session_id, user_id,
        )

    # 身份四件套一律继承目标 user，不用本次请求重新判定的值：
    #   · 旧客户端重生成不带 turn_key 时，用请求值会把 user 的 k1 配上 assistant 的 NULL；
    #   · 会话在原轮之后被移进/移出项目，或 metadata 此时才同步完成，用当前判定会让
    #     同一轮出现「问题在全局、回答在项目」，W2-06 按 scope 消费时这一轮会被撕开，
    #     项目侧的回答甚至可能单边进入全局池。
    # 当前 scope 判定只在没有目标 user 可继承的 orphan 分支里兜底。
    await conn.execute(
        _LEDGER_INSERT_SQL, session_id, "assistant", assistant_content, model,
        latest_user["project_id"], latest_user["scope_known"],
        _to_json(normalize_usage_for_storage(usage)), latest_turn, latest_user["turn_key"],
        assistant_message_id,
    )
    return {"ok": True, "path": "regen", "turn_id": latest_turn}


async def append_turn_events_atomic(
    session_id: str,
    user_content: str,
    assistant_content: str,
    model: str = "",
    *,
    client_gave_conv_id: bool = False,
    project_id_present: bool = False,
    payload_project_id=None,
    usage=None,
    turn_key: str = None,
    is_regenerate: bool = False,
    user_message_id: str = None,
    assistant_message_id: str = None,
    reset_generation: int = None,
    scope_snapshot=None,
) -> dict:
    """把一轮交互作为单个事务追加进事件账本。

    正常轮：INSERT user（带 scope 与 turn_key）→ 用其自身 id 锚定 turn_id →
    INSERT assistant（同 scope、同 turn_id/turn_key，外加归一化 usage）。
    任一步失败整体回滚，绝不留下半轮。

    **消息身份屏障（W2-04 v3）**：两条行各自记下自己来源的 Chat message ID，落账前
    分别拿它去查消息章。用户"发完就删"时 DELETE 完全可能先到、PUT 还在路上，后台这时
    才来落账——按角色逐条挡，被删的那条不落，另一条照常落。删掉旧 assistant 只封死那个
    ID，换个新 assistant ID 在同一轮重生成仍然放行，所以绝不能拿整轮章代替消息身份。

    失败不抛给调用方：暗写失败不得打断聊天，只记一条无标识的安全计数事件。
    """
    path = "regen" if is_regenerate else "atomic"
    # The HTTP path always supplies the snapshot created before prompt/provider work.
    # A compatibility fallback remains for direct internal callers and old test helpers;
    # it resolves before the write transaction, never after generation and never between
    # tombstone checks and INSERTs.
    if scope_snapshot is None:
        scope_snapshot = await resolve_scope_snapshot(
            session_id,
            client_gave_conv_id=client_gave_conv_id,
            project_id_present=project_id_present,
            payload_project_id=payload_project_id,
        )
        if scope_snapshot[4]:
            print(f"event={scope_snapshot[4]} increment=1")
    scope_known, project_id, _context_mode, _context_project_id, _event_code = scope_snapshot
    pool = await get_pool()
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                # W2-04：先取锁再查章，两者与写入同一事务同一连接。
                # 只查不锁会留下「查的时候没章、写的时候章已经落下」的窗口。
                await _lock_global_shared(conn)
                await _lock_session(conn, session_id)
                blocked = await _tombstone_status_tx(
                    conn, session_id, turn_key=turn_key, reset_generation=reset_generation
                )
                if blocked:
                    # 删除后不可复活：见章即零写入，聊天本身不受影响。
                    print(f"event=ledger_write_skipped reason={blocked} increment=1")
                    return {"ok": False, "path": "tombstoned", "reason": blocked}

                user_blocked = bool(user_message_id) and await _message_tombstoned_tx(
                    conn, session_id, user_message_id)
                assistant_blocked = bool(assistant_message_id) and await _message_tombstoned_tx(
                    conn, session_id, assistant_message_id)
                if user_blocked and assistant_blocked:
                    print("event=ledger_write_skipped reason=message increment=1")
                    return {"ok": False, "path": "tombstoned", "reason": "message"}

                if is_regenerate:
                    if assistant_blocked:
                        print("event=ledger_write_skipped reason=message increment=1")
                        return {"ok": False, "path": "tombstoned", "reason": "message"}
                    return await _regen_turn_tx(
                        conn, session_id, assistant_content, model,
                        scope_known, project_id, usage, turn_key, assistant_message_id,
                    )

                if user_blocked:
                    # 用户那条已被删：这一轮的 assistant 仍然要落，挂回该轮已有的 turn_id
                    # （查不到就留 NULL，与闸门关时代的行为一致）。
                    user_id = await conn.fetchval(
                        "SELECT turn_id FROM conversations WHERE session_id = $1 "
                        "AND turn_key = $2 AND role = 'user' ORDER BY id DESC LIMIT 1",
                        session_id, turn_key,
                    ) if turn_key else None
                    print("event=ledger_write_skipped reason=message increment=1")
                else:
                    user_id = await conn.fetchval(
                        "INSERT INTO conversations "
                        "(session_id, role, content, model, project_id, scope_known, turn_key, "
                        " source_message_id) "
                        "VALUES ($1, 'user', $2, $3, $4, $5, $6, $7) RETURNING id",
                        session_id, user_content, model, project_id, scope_known, turn_key,
                        user_message_id,
                    )
                    await conn.execute(
                        "UPDATE conversations SET turn_id = id WHERE id = $1", user_id
                    )
                if not assistant_blocked:
                    await conn.execute(
                        _LEDGER_INSERT_SQL, session_id, "assistant", assistant_content, model,
                        project_id, scope_known, _to_json(normalize_usage_for_storage(usage)),
                        user_id, turn_key, assistant_message_id,
                    )
                else:
                    print("event=ledger_write_skipped reason=message increment=1")
                return {"ok": True, "path": path, "turn_id": user_id,
                        "scope_known": scope_known, "project_id": project_id}
    except Exception as e:
        # 无 payload、无正文、无 session/project 标识；异常类名单列，异常正文永不外泄。
        print(f"event=ledger_write_failed path={path} code=write_failed "
              f"exception_type={type(e).__name__} increment=1")
        return {"ok": False, "path": path, "code": "write_failed"}


async def append_legacy_turn_if_not_deleted(session_id: str, user_content: str,
                                            assistant_content: str, model: str = "", *,
                                            is_regenerate: bool = False,
                                            turn_key: str = None,
                                            user_message_id: str = None,
                                            assistant_message_id: str = None,
                                            reset_generation: int = None) -> dict:
    """闸门关时的旧路径落账：两条 legacy 行进同一个受锁事务。

    旧路径刻意不**写** turn_key / scope / usage 这些新列（字节级保持旧行为），但本轮的
    turn_key 仍要传进来**查章**：删除语义不看行是从哪扇门进来的，已盖章的会话、已删空的
    轮次与过期世代一律拒写，两条行要么一起落、要么一条都不落。此前这里是两次独立
    save_message，删除恰好夹在中间就会只留半轮——本票关掉这个窗口。
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await _lock_global_shared(conn)
            await _lock_session(conn, session_id)
            blocked = await _tombstone_status_tx(conn, session_id, turn_key=turn_key,
                                                 reset_generation=reset_generation)
            if blocked:
                print(f"event=ledger_write_skipped reason={blocked} increment=1")
                return {"ok": False, "path": "tombstoned", "reason": blocked}
            # 消息身份屏障对两扇门一视同仁：闸门关不改变「这条消息已被删」的事实。
            user_blocked = bool(user_message_id) and await _message_tombstoned_tx(
                conn, session_id, user_message_id)
            assistant_blocked = bool(assistant_message_id) and await _message_tombstoned_tx(
                conn, session_id, assistant_message_id)
            if user_blocked and assistant_blocked:
                print("event=ledger_write_skipped reason=message increment=1")
                return {"ok": False, "path": "tombstoned", "reason": "message"}

            if is_regenerate:
                await _delete_latest_assistant_message_tx(conn, session_id)
            elif not user_blocked:
                await conn.execute(
                    "INSERT INTO conversations (session_id, role, content, model, "
                    " source_message_id) VALUES ($1, 'user', $2, $3, $4)",
                    session_id, user_content, model, user_message_id,
                )
            else:
                print("event=ledger_write_skipped reason=message increment=1")
            if not assistant_blocked:
                await conn.execute(
                    "INSERT INTO conversations (session_id, role, content, model, "
                    " source_message_id) VALUES ($1, 'assistant', $2, $3, $4)",
                    session_id, assistant_content, model, assistant_message_id,
                )
            else:
                print("event=ledger_write_skipped reason=message increment=1")
    return {"ok": True, "path": "legacy"}


async def reset_all_chat_data(sync_setting_keys=()) -> dict:
    """重置全部聊天数据：清四类原始副本、给涉及的每个会话盖章、世代 +1。

    盖章取的是四张表的**并集**：目录行可能早已不在，账本、提取游标或压缩摘要却还留着
    孤儿行——只按目录盖章会漏掉它们，漏掉的那些之后还能被旧设备同步回来。
    排他 G 锁保证所有在途普通写入要么已经落完（随后被这里清掉），要么在世代 +1
    之后才拿到锁，并被 `_tombstone_status_tx` 以 reason=reset 拒掉。
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await _lock_global_exclusive(conn)
            rows = await conn.fetch(
                "SELECT id AS session_id FROM chat_conversations "
                "UNION SELECT session_id FROM conversations "
                "UNION SELECT session_id FROM memory_extraction_state "
                "UNION SELECT conversation_id FROM compression_summaries"
            )
            session_ids = [r["session_id"] for r in rows if r["session_id"]]
            for session_id in session_ids:
                await _stamp_visible_messages_tx(conn, session_id)
                await _stamp_session_tx(conn, session_id)
                await _bump_source_rev_tx(conn, session_id)
            generation = await conn.fetchval(
                "UPDATE deletion_epoch SET reset_generation = reset_generation + 1 "
                "WHERE id = 1 RETURNING reset_generation"
            )
            # 账本按会话删：并集是在排他锁下算的，且 conversations.session_id NOT NULL，
            # 所以这份名单覆盖了此刻账本里的每一行——既守住"账本 DELETE 必带 session_id"，
            # 又不会漏行。
            purged_events = _rowcount(await conn.execute(
                "DELETE FROM conversations WHERE session_id = ANY($1::text[])", session_ids))
            purged_state = _rowcount(await conn.execute("DELETE FROM memory_extraction_state"))
            purged_summaries = _rowcount(await conn.execute("DELETE FROM compression_summaries"))
            deleted_convs = _rowcount(await conn.execute("DELETE FROM chat_conversations"))
            deleted_projs = _rowcount(await conn.execute("DELETE FROM chat_projects"))
            for key in sync_setting_keys:
                await conn.execute("DELETE FROM gateway_config WHERE key = $1", key)
    print(f"event=session_delete kind=reset stamped={len(session_ids)} increment=1")
    return {
        "deleted_conversations": deleted_convs,
        "deleted_projects": deleted_projs,
        "purged_events": purged_events,
        "purged_extraction_state": purged_state,
        "purged_summaries": purged_summaries,
        "reset_generation": generation,
    }


async def save_compression_summary(conv_id: str, summary: str, *, model: str = "",
                                   summary_type: str = "auto", msg_count: int = 0,
                                   expected_source_rev=None):
    """存一条内部压缩摘要，返回 (文案, HTTP 码, 机器码)。

    摘要是原文的浓缩副本，所以跟原文同一套迟到写保护：会话已盖章 410；来源版本缺失或
    过期 409（说明这份摘要是基于删除前的素材算出来的，放进来等于把刚删掉的内容种回去）；
    版本相等才写。查章、比版本与 INSERT 在同一事务、同一连接、同一把会话锁下。
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await _lock_global_shared(conn)
            await _lock_session(conn, conv_id)
            if await _tombstone_status_tx(conn, conv_id) == "session":
                return ("对话已删除", 410, "deleted")
            current = await conn.fetchval(
                "SELECT rev FROM session_source_rev WHERE session_id = $1", conv_id
            )
            current = 0 if current is None else current
            if (not isinstance(expected_source_rev, int) or isinstance(expected_source_rev, bool)
                    or expected_source_rev != current):
                return ("对话素材已变化", 409, "sources_changed")
            await conn.execute(
                "INSERT INTO compression_summaries "
                "(conversation_id, summary, model, summary_type, msg_count) "
                "VALUES ($1, $2, $3, $4, $5)",
                conv_id, summary, model, summary_type, msg_count,
            )
    return ("ok", 200, None)


async def get_handoff_source(exclude_conversation_id: str = None, project_id: str = None):
    """Return the latest eligible conversation for seamless handoff."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        conv = await conn.fetchrow("""
            SELECT c.id, c.title, c.project_id, c.updated_at
            FROM chat_conversations c
            WHERE ($1::text IS NULL OR c.id <> $1)
              AND (
                ($2::text IS NULL AND c.project_id IS NULL)
                OR ($2::text IS NOT NULL AND c.project_id = $2)
              )
              AND (
                SELECT COUNT(*) FROM chat_messages m
                WHERE m.conversation_id = c.id AND m.role IN ('user', 'assistant')
              ) >= 4
            ORDER BY c.updated_at DESC
            LIMIT 1
        """, exclude_conversation_id, project_id)
        return dict(conv) if conv else None


async def handoff_source_unchanged(source_conversation_id: str, source_rev) -> bool:
    """换窗终检：压缩做完、真要注入之前，再问一次源还在不在、版本动没动。

    快照读到的是"开始压缩那一刻"的样子。压缩是一次外呼，几十秒里用户完全来得及把源
    对话删掉；不再验一次就会把一段已删正文的浓缩稿注进新对话。
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            return await _handoff_source_alive_tx(conn, source_conversation_id, source_rev)


async def _handoff_messages_tx(conn, conv_id: str):
    """在调用方的快照里读换窗要用的消息；不自取连接、不外呼。"""
    return await conn.fetch("""
        SELECT role, content, summary, sort_order, time
        FROM chat_messages
        WHERE conversation_id = $1
          AND role IN ('user', 'assistant', 'divider')
        ORDER BY sort_order ASC, time ASC
    """, conv_id)


async def get_handoff_data(source_conversation_id: str, tail_count: int = 6):
    """
    Build v2 seamless handoff data.

    Divider summary is authoritative after a clear/compress boundary.
    Tail text also respects the latest divider and never crosses that boundary.

    W2-04：章、摘要与消息出自**同一个 repeatable read 快照**。两次独立读时，一次删除
    夹在中间就会交出「旧摘要 + 空消息」——那份摘要是已删正文的浓缩副本，会被原样
    注进新对话的换窗提示里，等于把用户删掉的话搬了个家。快照里已盖章的源返回 None，
    调用方按「没有可换窗的源」处理。
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            if await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM session_tombstones WHERE session_id = $1)",
                source_conversation_id,
            ):
                return None
            comp = await conn.fetchrow("""
                SELECT summary, model, summary_type, msg_count, compressed_at
                FROM compression_summaries
                WHERE conversation_id = $1
                ORDER BY compressed_at DESC, id DESC
                LIMIT 1
            """, source_conversation_id)
            rows = await _handoff_messages_tx(conn, source_conversation_id)
            source_rev = await _source_rev_tx(conn, source_conversation_id)

    messages = [dict(r) for r in rows]
    last_div_idx = -1
    for idx, msg in enumerate(messages):
        if msg.get("role") == "divider":
            last_div_idx = idx

    divider_summary = None
    if last_div_idx >= 0:
        divider_summary = (messages[last_div_idx].get("summary") or "").strip() or None

    uncompressed = [
        m for m in (messages[last_div_idx + 1:] if last_div_idx >= 0 else [])
        if m.get("role") in ("user", "assistant")
    ]
    ua_msgs = [m for m in messages if m.get("role") in ("user", "assistant")]

    safe_tail_count = max(0, int(tail_count or 0))
    tail_source = uncompressed if last_div_idx >= 0 else ua_msgs
    tail_messages = tail_source[-safe_tail_count:] if safe_tail_count else []

    comp_summary = comp["summary"] if comp else None
    return {
        # 调用方要拿这两个字段在**外呼压缩结束、注入 prompt 之前**再验一次：
        # 压缩要几十秒，源对话完全可能在这中间被删掉。
        "source_session_id": source_conversation_id,
        "source_rev": source_rev,
        "comp_summary": (comp_summary.strip() if isinstance(comp_summary, str) and comp_summary.strip() else None),
        "divider_summary": divider_summary,
        "has_divider": last_div_idx >= 0,
        "uncompressed": uncompressed,
        "all_messages": ua_msgs,
        "tail_messages": tail_messages,
    }


# ============================================================
# 记忆操作
# ============================================================

async def save_memory(content: str, importance: int = 5, source_session: str = "", title: str = "", category_id: int = None, source: str = "ai_extracted", emotional_weight: int = 0, project_id: str = None) -> int:
    """
    存储新记忆，自动生成 embedding 向量
    如果 embedding 生成失败，记忆仍会存储（只是没有向量，降级为关键词搜索）
    
    source 取值：
    - 'user_explicit': 用户手动添加 / 明确陈述
    - 'ai_extracted': AI 从对话中自动提取
    - 'ai_digest': 每日整理合并生成
    - 'seed_import': （历史遗留，功能已移除，仅用于标识存量数据）
    
    emotional_weight: 情绪浓度 0-10，0=普通，越高越浓
    project_id: 项目ID，非空时为项目级记忆，空为全局记忆
    
    返回：新记忆的 ID（v5.3）
    """
    # 向量在取连接之前生成（title + content 合并，提升语义搜索精度）：
    # 外呼一律留在事务与锁之外，锁内只剩一条 INSERT。
    embed_text = f"{title} {content}" if title else content
    embedding = await get_embedding(embed_text)

    pool = await get_pool()
    async with pool.acquire() as conn:
        return await _insert_memory_tx(
            conn, content=content, importance=importance, source_session=source_session,
            title=title, category_id=category_id, source=source,
            emotional_weight=emotional_weight, project_id=project_id, embedding=embedding,
        )


async def _insert_memory_tx(conn, *, content: str, importance: int = 5, source_session: str = "",
                            title: str = "", category_id: int = None, source: str = "ai_extracted",
                            emotional_weight: int = 0, project_id: str = None,
                            embedding: Optional[EmbeddingResult] = None) -> int:
    """在调用方的事务里写一条记忆，返回新 ID。

    conn-aware 原语：不自取第二条连接、不做任何外部调用——向量由调用方在锁外算好传进来。
    整批提取靠这一点做到"要么全落、要么全不落"。
    """
    payload = embedding_db_payload(embedding, build_memory_embedding_text(title, content))
    new_id = await conn.fetchval(
        "INSERT INTO memories (content, importance, source_session, embedding, title, category_id, source, emotional_weight, project_id, embedding_profile, embedding_model, embedding_dim, embedding_source_hash) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13) RETURNING id",
        content, importance, source_session, payload[0], title, category_id, source, emotional_weight, project_id, *payload[1:],
    )

    emo_tag = f" 🩷emo={emotional_weight}" if emotional_weight > 0 else ""
    proj_tag = f" 📂proj={project_id}" if project_id else ""
    category_tag = f" category={category_id}" if category_id is not None else ""
    vector_tag = f"含向量，{payload[3]}维" if payload[0] is not None else "无向量"
    print(
        f"💎 记忆已存储 #{new_id}（{vector_tag}，{len(content)}字符"
        f"{category_tag}{emo_tag}{proj_tag}）"
    )

    return new_id


# ============================================================
# 备份恢复：记忆、分类、对话的模型绑定（KIWI-BACKUP-01）
# ============================================================
#
# 这一组函数都是 conn-aware 原语（记忆与分类）或只读（对话与项目的预判）：
#   · 不做任何外部调用——恢复不生成向量，向量由用户在「向量对齐」里确认费用后重建；
#   · 记忆与分类在调用方的同一个事务里写，预览（dry_run）就是同一段代码跑完后回滚，
#     所以预览给出的数字和真恢复的数字出自同一条路。

# 备份里带回来的记忆状态列（uid、project_id、category_id 另行处理）。
_BACKUP_MEMORY_COLUMNS = (
    "content", "title", "importance", "memory_type", "source", "source_session",
    "created_at", "last_accessed", "valid_from", "valid_until", "softened_at",
    "dream_processed_at", "is_permanent", "lock_source", "emotional_weight",
    "access_count", "access_query_hashes", "resolution",
)
# 向量与它的身份四列：正文或标题被改回去时一起清空，等用户重建。
_BACKUP_EMBEDDING_COLUMNS = (
    "embedding", "embedding_profile", "embedding_model", "embedding_dim", "embedding_source_hash",
)
# 「这条记录没提分类」≠「这条记录说没有分类」。
BACKUP_KEEP_CATEGORY = object()


def _same_backup_value(column: str, stored, incoming) -> bool:
    if column == "title":
        return (stored or "") == (incoming or "")
    if column == "access_query_hashes":
        if isinstance(stored, str):
            try:
                stored = json.loads(stored)
            except (ValueError, TypeError):
                return False
        return (stored or []) == (incoming or [])
    return stored == incoming


def _backup_sql_value(column: str, value):
    return json.dumps(value, ensure_ascii=False) if column == "access_query_hashes" else value


def _backup_placeholder(column: str, position: int) -> str:
    return f"${position}::jsonb" if column == "access_query_hashes" else f"${position}"


async def restore_memory_from_backup(conn, fields: dict, *, project_id: str = None,
                                     category=BACKUP_KEEP_CATEGORY) -> str:
    """把备份里的一条记忆放回去。返回 created / updated / unchanged / duplicate。

    fields 来自 backup_bundle.normalize_memory：只含这条记录里出现了的列。

    有 uid（本票之后导出的包）：
      · 库里有同一个 uid → 以备份为准，把出现了的列改回备份里的样子；一样就不动。
        正文或标题变了才清向量（它们是向量的原料），别的状态变了向量照旧可用。
      · 库里没有 → 新建，带着这个 uid。
    没有 uid（旧包）：没有身份可认，只能看「同一个归属、同一个标题、同一段正文」
      是否已经在库里——在就算重复、不再添一条；不在就新建。

    备份里没提到的记忆一律不碰：恢复是「把包里的带回来」，不是「把库变成包」。
    """
    values = {column: fields[column] for column in _BACKUP_MEMORY_COLUMNS if column in fields}
    values["project_id"] = project_id
    if category is not BACKUP_KEEP_CATEGORY:
        values["category_id"] = category
    uid = fields.get("uid")
    if uid:
        row = await conn.fetchrow("SELECT * FROM memories WHERE uid = $1 FOR UPDATE", uid)
        if row is not None:
            changed = {column: value for column, value in values.items()
                       if not _same_backup_value(column, row[column], value)}
            if not changed:
                return "unchanged"
            if "content" in changed or "title" in changed:
                changed.update({column: None for column in _BACKUP_EMBEDDING_COLUMNS})
            columns = list(changed)
            assignments = ", ".join(
                f"{column} = {_backup_placeholder(column, position)}"
                for position, column in enumerate(columns, start=2)
            )
            await conn.execute(
                f"UPDATE memories SET {assignments} WHERE id = $1",
                row["id"], *[_backup_sql_value(column, changed[column]) for column in columns],
            )
            return "updated"
        values["uid"] = uid
    else:
        twin = await conn.fetchval(
            "SELECT 1 FROM memories WHERE project_id IS NOT DISTINCT FROM $1 "
            "AND COALESCE(title, '') = $2 AND content = $3 LIMIT 1",
            project_id, values.get("title") or "", values["content"],
        )
        if twin:
            return "duplicate"
    values.setdefault("title", "")
    values.setdefault("importance", 5)
    values.setdefault("source", "backup_import")
    values.setdefault("source_session", "")
    columns = list(values)
    placeholders = ", ".join(_backup_placeholder(column, position)
                             for position, column in enumerate(columns, start=1))
    await conn.execute(
        f"INSERT INTO memories ({', '.join(columns)}) VALUES ({placeholders})",
        *[_backup_sql_value(column, values[column]) for column in columns],
    )
    return "created"


async def restore_category_from_backup(conn, fields: dict) -> tuple:
    """按**名字**把备份里的一个分类放回去。返回 (目标库里的分类 id, created / updated / unchanged)。

    名字相同就是同一个分类（表上本来就有名字唯一的约束），颜色、图标、排序以备份为准。
    """
    row = await conn.fetchrow(
        "SELECT id, color, icon, sort_order FROM memory_categories WHERE name = $1 FOR UPDATE",
        fields["name"],
    )
    if row is None:
        new_id = await conn.fetchval(
            "INSERT INTO memory_categories (name, color, icon, sort_order) "
            "VALUES ($1, COALESCE($2, '#6B7280'), COALESCE($3, '📁'), COALESCE($4, 0)) RETURNING id",
            fields["name"], fields.get("color"), fields.get("icon"), fields.get("sort_order"),
        )
        return new_id, "created"
    changed = {key: fields[key] for key in ("color", "icon", "sort_order")
               if key in fields and row[key] != fields[key]}
    if not changed:
        return row["id"], "unchanged"
    await conn.execute(
        "UPDATE memory_categories SET color = $2, icon = $3, sort_order = $4 WHERE id = $1",
        row["id"], changed.get("color", row["color"]), changed.get("icon", row["icon"]),
        changed.get("sort_order", row["sort_order"]),
    )
    return row["id"], "updated"


async def backup_category_exists(conn, category_id: int) -> bool:
    """旧包没有分类表，只有编号：编号在目标库里存在才沿用（旧行为），不存在就不分类。"""
    return bool(await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM memory_categories WHERE id = $1)", category_id))


async def count_memories_awaiting_embedding(conn) -> int:
    """此刻有多少条「参与搜索但还没有向量」的记忆。口径与向量对齐页一致。"""
    return await conn.fetchval(f"SELECT COUNT(*) FROM memories WHERE embedding IS NULL AND {MEMORY_ELIGIBLE}")


def _backup_json_form(value):
    """数据库行 → 它写进备份包后再读出来的样子（时间变 ISO 字符串），用于比对「是不是没变」。"""
    return json.loads(json.dumps(value, ensure_ascii=False, default=lambda item: item.isoformat()))


async def get_backup_export_extras(conn) -> dict:
    """导出时除对话、项目、记忆、配置之外要带上的东西：分类表、对话绑定的模型的名字、保存过的人设。

    conn-aware：和导出记忆用同一条连接，不另取。
    """
    categories = await conn.fetch(
        "SELECT id, name, color, icon, sort_order FROM memory_categories ORDER BY sort_order, id")
    models = await conn.fetch(
        "SELECT pm.id, p.name AS provider_name, pm.model_id FROM provider_models pm "
        "JOIN providers p ON p.id = pm.provider_id")
    prompt = await conn.fetchrow("SELECT value FROM gateway_config WHERE key = $1", "system_prompt")
    return {
        "categories": [dict(row) for row in categories],
        "provider_models": {row["id"]: {"provider_name": row["provider_name"], "model_id": row["model_id"]}
                            for row in models},
        "system_prompt": prompt["value"] if prompt else None,
    }


async def resolve_backup_model_binding(conv: dict) -> tuple:
    """这段对话在目标库里该绑哪个模型。返回 (provider_model_id 或 None, 是否因此解绑)。

    对话的 `model` 文字照常恢复；这里只决定那个「钉住某个供应商的某个模型」的编号。
      · 包里写了名字（provider_model）：目标库里**恰好一个**同名供应商的同名模型才绑，
        没有或不止一个都不绑。
      · 旧包只有编号：编号在目标库里存在、并且那个模型的 ID 和对话的 `model` 一致才沿用。
        编号对不上就是别人家的东西，不绑。
    解绑不是失败：对话照样回来，只是按 `model` 文字走默认路由；回执里会计数。
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        if "provider_model" in conv:
            ref = conv.get("provider_model")
            if ref is None:
                return None, False
            if (not isinstance(ref, dict) or not isinstance(ref.get("provider_name"), str)
                    or not isinstance(ref.get("model_id"), str)):
                return None, True
            rows = await conn.fetch(
                "SELECT pm.id FROM provider_models pm JOIN providers p ON p.id = pm.provider_id "
                "WHERE p.name = $1 AND pm.model_id = $2 LIMIT 2",
                ref["provider_name"], ref["model_id"],
            )
            return (rows[0]["id"], False) if len(rows) == 1 else (None, True)
        legacy_id = _safe_int(conv.get("providerModelId") or conv.get("provider_model_id"))
        if legacy_id is None:
            return None, False
        model_id = await conn.fetchval("SELECT model_id FROM provider_models WHERE id = $1", legacy_id)
        if model_id is not None and model_id == (conv.get("model") or ""):
            return legacy_id, False
        return None, True


async def plan_backup_conversation(conv: dict, messages, bound_model_id) -> tuple:
    """只读预判：恢复这段对话会发生什么。

    返回 (created / revived / overwritten / unchanged, 会丢掉几条消息, 会滤掉几张无来源的换窗卡)。

    「会丢掉的消息」= 库里现有、但备份里没有的消息（多半是备份之后新说的话）。
    拿不准是否一样时一律报 overwritten——宁可多提醒，不把覆盖说成没变。
    """
    session_id = str(conv.get("id", ""))
    kept, filtered = (None, 0) if messages is None else _drop_sourceless_handoffs(messages)
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            if await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM session_tombstones WHERE session_id = $1)", session_id
            ):
                return "revived", 0, filtered
            current = await conn.fetchrow("SELECT * FROM chat_conversations WHERE id = $1", session_id)
            if current is None:
                return "created", 0, filtered
            rows = await conn.fetch(
                "SELECT * FROM chat_messages WHERE conversation_id = $1 ORDER BY sort_order ASC, time ASC",
                session_id,
            )
    ignored = ("messages", "provider_model", "provider_model_id", "providerModelId", "source_rev")
    stored = _backup_json_form({k: v for k, v in dict(current).items() if k not in ignored})
    incoming = {k: v for k, v in conv.items() if k not in ignored}
    same = stored == incoming and current["provider_model_id"] == bound_model_id
    dropped = 0
    if kept is not None:
        named = {str(m.get("id")) for m in kept if m.get("id")}
        dropped = sum(1 for row in rows if row["id"] not in named)
        same = same and _backup_json_form([dict(row) for row in rows]) == kept
    return ("unchanged" if same else "overwritten"), dropped, filtered


async def plan_backup_project(proj: dict) -> str:
    """只读预判：恢复这个项目会发生什么。返回 created / overwritten / unchanged。"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        current = await conn.fetchrow("SELECT * FROM chat_projects WHERE id = $1", str(proj.get("id", "")))
    if current is None:
        return "created"
    return "unchanged" if _backup_json_form(dict(current)) == proj else "overwritten"


async def delete_memory(memory_id: int, force: bool = False) -> str:
    """条件删除单条记忆，返回 deleted / protected / not_found。"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                """
                DELETE FROM memories
                WHERE id = $1
                  AND (COALESCE(is_permanent, FALSE) = FALSE OR $2)
                RETURNING id
                """,
                memory_id,
                force,
            )
            if row:
                return "deleted"
            exists = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM memories WHERE id = $1)",
                memory_id,
            )
            return "protected" if exists else "not_found"


async def batch_delete_memories_guarded(ids: list, force: bool = False) -> dict:
    """批量条件删除；返回数据库真实删除数与受保护/不存在的唯一 ID。"""
    unique_ids = list(dict.fromkeys(ids))
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            rows = await conn.fetch(
                """
                DELETE FROM memories
                WHERE id = ANY($1::int[])
                  AND (COALESCE(is_permanent, FALSE) = FALSE OR $2)
                RETURNING id
                """,
                unique_ids,
                force,
            )
            deleted_ids = {row["id"] for row in rows}
            unresolved = [memory_id for memory_id in unique_ids if memory_id not in deleted_ids]
            existing_ids = set()
            if unresolved:
                existing = await conn.fetch(
                    "SELECT id FROM memories WHERE id = ANY($1::int[])",
                    unresolved,
                )
                existing_ids = {row["id"] for row in existing}

    return {
        "deleted": len(deleted_ids),
        "rejected": [memory_id for memory_id in unresolved if memory_id in existing_ids],
        "not_found": [memory_id for memory_id in unresolved if memory_id not in existing_ids],
    }


async def clear_all_memories() -> int:
    """清空所有记忆，返回数据库实际删除的行数。"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        return await conn.fetchval(
            """
            WITH deleted AS (
                DELETE FROM memories
                RETURNING 1
            )
            SELECT COUNT(*) FROM deleted
            """
        )


async def update_memory(memory_id: int, content: str = None, importance: int = None, title: str = None, category_id: object = "UNSET") -> bool:
    """更新单条记忆的内容、标题、重要程度或分类（内容/标题变化时重新生成 embedding）"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        # 先获取当前记录（用于合并 embedding 生成）
        current = await conn.fetchrow(
            "SELECT content, title FROM memories WHERE id = $1", memory_id
        )
        if not current:
            return False
        
        new_content = content if content is not None else current["content"]
        new_title = title if title is not None else (current["title"] or "")
        
        # 内容或标题变了，重新生成 embedding
        need_re_embed = (content is not None) or (title is not None)
        
        sets = []
        params = []
        idx = 1
        
        if need_re_embed:
            embed_text = f"{new_title} {new_content}" if new_title else new_content
            embedding = await get_embedding(embed_text)
            payload = embedding_db_payload(embedding, build_memory_embedding_text(new_title, new_content))
            
            for column, value in zip(('embedding','embedding_profile','embedding_model','embedding_dim','embedding_source_hash'), payload):
                sets.append(f'{column} = ${idx}')
                params.append(value)
                idx += 1
            
            if content is not None:
                sets.append(f"content = ${idx}")
                params.append(content)
                idx += 1
                # 内容变了，让 Dream 重新审视这条碎片
                sets.append("dream_processed_at = NULL")
            
            if title is not None:
                sets.append(f"title = ${idx}")
                params.append(title)
                idx += 1
        
        if importance is not None:
            sets.append(f"importance = ${idx}")
            params.append(importance)
            idx += 1
        
        # category_id: None = clear category, int = set category, "UNSET" = don't change
        if category_id != "UNSET":
            sets.append(f"category_id = ${idx}")
            params.append(category_id)
            idx += 1
        
        if not sets:
            return False
        
        params.append(memory_id)
        sql = f"UPDATE memories SET {', '.join(sets)} WHERE id = ${idx}"
        result = await conn.execute(sql, *params)
        return result == "UPDATE 1"


# ============================================================
# 记忆搜索（v3.0 向量语义搜索）
# ============================================================

async def track_memory_recall(memory_ids: list, query: str, conversation_id: str = None):
    """对真正被使用的记忆记一笔召回。
    包含按 conversation_id 去重的 access_count、last_accessed 刷新、召回标识合并、自动锁定检测。
    """
    ids = list(dict.fromkeys(mid for mid in memory_ids if mid is not None))
    if not ids:
        return 0

    entry_value = conversation_id or hashlib.md5(query.strip()[:100].encode()).hexdigest()[:8]
    pool = await get_pool()
    async with pool.acquire() as conn:
        # 单条 UPDATE 合并 access_count + 召回标识，保证原子性
        try:
            await conn.execute("""
                UPDATE memories
                SET last_accessed = NOW(),
                    access_count = CASE
                        WHEN COALESCE(access_query_hashes, '[]'::jsonb) @> $2::jsonb
                        THEN COALESCE(access_count, 0)
                        ELSE COALESCE(access_count, 0) + 1
                    END,
                    valid_until = CASE
                        WHEN resolution < 1.0 AND valid_until IS NOT NULL
                        THEN GREATEST(valid_until, NOW() + INTERVAL '30 days')
                        ELSE valid_until
                    END,
                    access_query_hashes = (
                        SELECT jsonb_agg(elem)
                        FROM (
                            SELECT DISTINCT elem
                            FROM jsonb_array_elements(
                                COALESCE(access_query_hashes, '[]'::jsonb) || $2::jsonb
                            ) AS elem
                            LIMIT 50
                        ) sub
                    )
                WHERE id = ANY($1::int[])
            """, ids, json.dumps([entry_value]))
        except Exception as e:
            # 降级：如果合并语句失败（如 access_query_hashes 列不存在），只更新 access_count
            print(f"   ⚠️ 召回追踪合并 UPDATE 失败，降级为只更新 access_count: {type(e).__name__}: {e}")
            try:
                await conn.execute("""
                    UPDATE memories
                    SET last_accessed = NOW(),
                        access_count = COALESCE(access_count, 0) + 1,
                        valid_until = CASE
                            WHEN resolution < 1.0 AND valid_until IS NOT NULL
                            THEN GREATEST(valid_until, NOW() + INTERVAL '30 days')
                            ELSE valid_until
                        END
                    WHERE id = ANY($1::int[])
                """, ids)
            except Exception as e2:
                print(f"   ❌ 召回追踪降级 UPDATE 也失败: {type(e2).__name__}: {e2}")

    # v5.4：自动锁定检测
    try:
        heat_params = await get_heat_params()
        await _check_auto_lock(ids, heat_params)
    except Exception as e:
        print(f"   ⚠️ 自动锁定检测出错（不影响搜索）: {e}")

    return len(ids)


async def touch_permanent_memories(memory_ids: list):
    """Refresh presence for locked memories without changing recall counters."""
    ids = list(dict.fromkeys(mid for mid in memory_ids if mid is not None))
    if not ids:
        return 0

    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute("""
            UPDATE memories
            SET last_accessed = NOW()
            WHERE id = ANY($1::int[])
              AND is_permanent = TRUE
        """, ids)

    try:
        return int(result.split()[-1]) if result else 0
    except (ValueError, IndexError):
        return 0


async def search_memories(query: str, limit: int = 10, track_recall: bool = True, project_id: str = None, return_embedding: bool = False, project_only: bool = False,
                          category_id: int = None, min_importance: int = None):
    """
    搜索相关记忆 —— RRF 混合检索（v5.7）

    流程：
    1. 生成查询向量
    2. 并行执行向量搜索 + 关键词搜索
    3. RRF（Reciprocal Rank Fusion）合并两路结果
    4. 更新召回追踪数据（可关闭）
    5. 返回 top-K

    参数：
        track_recall: 是否记录召回追踪数据。聊天注入时=True，去重对比时=False
        project_id: 项目ID。提供时搜索全局记忆+该项目记忆；不提供时只搜全局记忆
        project_only: 与 project_id 同用时只搜该项目的记忆，不带全局（KIWI-PROJ-02）。筛选在 SQL 里做：
                      先取「全局+项目」的前 N 条再筛，全局命中多时项目的会被挤出去，
                      召回追踪也会记到没有返回的记忆上。没给 project_id 却要求 project_only 时报错，
                      不退回去搜全局
        category_id / min_importance: 只要这个分类 / 不低于这个重要度的记忆。同样筛在 SQL 里，理由相同
        return_embedding: True 时返回 (results, query_embedding) 元组，
                          调用方可复用 embedding 避免重复计算（如工具抽屉路由）

    降级：如果 embedding 生成失败，只用关键词搜索
    """
    if project_only and not project_id:
        raise ValueError("project_only needs a project_id")
    narrow = {"category_id": category_id, "min_importance": min_importance}

    # 候选池扩大到 3 倍，给 RRF 合并留充足的候选
    expanded_limit = limit * 3
    
    # 第一步：生成查询向量
    query_embedding = await get_embedding(query)
    
    heat_params = await get_heat_params()
    from config import get_config_float
    semantic_threshold = await get_config_float("semantic_threshold", fallback=0.25)
    heat_params["_semantic_threshold"] = semantic_threshold
    
    if query_embedding is None:
        # embedding 失败，只用关键词搜索
        print("⚠️  向量搜索不可用 → 仅关键词搜索")
        results = await _keyword_search(query, limit, heat_params, project_id=project_id, project_only=project_only, **narrow)
    else:
        # 第二步：并行执行两路搜索
        vec_task = _vector_search(query_embedding, expanded_limit, heat_params, project_id=project_id, project_only=project_only, **narrow)
        kw_task = _keyword_search(query, expanded_limit, heat_params, project_id=project_id, project_only=project_only, **narrow)
        vec_results, kw_results = await asyncio.gather(vec_task, kw_task)
        
        # 第三步：RRF 合并
        if vec_results and kw_results:
            results = _rrf_merge(vec_results, kw_results, k=RRF_K, final_limit=limit)
            v_only = sum(1 for r in results if r.get("_source") == "vector_only")
            k_only = sum(1 for r in results if r.get("_source") == "keyword_only")
            both = sum(1 for r in results if r.get("_source") == "both")
            print(f"🔍 RRF 混合搜索 '{query[:30]}...' → 向量{len(vec_results)}条 + 关键词{len(kw_results)}条 → 合并top-{len(results)}（双命中{both}/仅向量{v_only}/仅关键词{k_only}，阈值{semantic_threshold:.3f}）")
        elif vec_results:
            results = vec_results[:limit]
            print(f"🔍 向量搜索 '{query[:30]}...' → {len(vec_results)}条（关键词无结果，阈值{semantic_threshold:.3f}）")
        elif kw_results:
            results = kw_results[:limit]
            print(f"🔍 关键词搜索 '{query[:30]}...' → {len(kw_results)}条（向量无结果，阈值{semantic_threshold:.3f}）")
        else:
            results = []
            print(f"🔍 搜索 '{query[:30]}...' → 无结果（阈值{semantic_threshold:.3f}）")
    
    # 打印 top-3 详情
    for r in results[:3]:
        src_tag = r.get("_source", "?")
        print(f"   📌 [score={r['score']:.3f}, sim={r.get('similarity', 0):.3f}, heat={r.get('heat', 0):.2f}, src={src_tag}] {r['content'][:60]}...")
    
    # 清理内部标记
    for r in results:
        r.pop("_source", None)
    
    # 第四步：更新召回追踪（统一在这里做，两路搜索不各自追踪）
    if results and track_recall:
        await track_memory_recall([r["id"] for r in results], query)

    # v6.0：可选返回 query_embedding（供工具抽屉路由复用）
    if return_embedding:
        return results, query_embedding

    return results


async def _vector_search(query_embedding: EmbeddingResult, limit: int, heat_params: dict, project_id: str = None, project_only: bool = False,
                         category_id: int = None, min_importance: int = None) -> list:
    """
    纯向量语义搜索 —— 不做召回追踪，仅返回评分结果。
    project_id: 提供时搜全局(NULL)+该项目；不提供时只搜全局(NULL)
    project_only: 与 project_id 同用时只搜该项目（KIWI-PROJ-02）
    category_id / min_importance: 筛在 SQL 里，不等取完前 N 条再筛
    """
    if not isinstance(query_embedding, EmbeddingResult):
        return []
    semantic_threshold = heat_params.get("_semantic_threshold", 0.25)
    pool = await get_pool()
    async with pool.acquire() as conn:
        # 分类、最低重要度：参数序号接在范围参数后面
        narrow_sql, narrow_args = "", []
        scope_args = 2 if project_id else 1
        if category_id is not None:
            narrow_args.append(category_id)
            narrow_sql += f" AND m.category_id = ${scope_args + len(narrow_args)}"
        if min_importance is not None:
            narrow_args.append(min_importance)
            narrow_sql += f" AND COALESCE(m.importance, 0) >= ${scope_args + len(narrow_args)}"
        # 构建项目过滤条件
        if project_id:
            project_filter = "AND (m.project_id IS NULL OR m.project_id = $1) AND m.embedding_profile = $2"
            if project_only:
                project_filter = "AND m.project_id = $1 AND m.embedding_profile = $2"
            rows = await conn.fetch(
                f"""SELECT m.id, m.content, m.importance, m.created_at, m.embedding, m.embedding_profile, m.embedding_dim, m.embedding_source_hash,
                          COALESCE(m.title, '') as title, COALESCE(m.memory_type, 'fragment') as memory_type,
                          m.category_id, COALESCE(c.name, '') as category_name, COALESCE(c.color, '') as category_color,
                          COALESCE(m.source, 'ai_extracted') as source,
                          COALESCE(m.emotional_weight, 0) as emotional_weight,
                          COALESCE(m.access_count, 0) as access_count,
                          COALESCE(m.access_query_hashes, '[]'::jsonb) as access_query_hashes,
                          COALESCE(m.is_permanent, false) as is_permanent,
                          COALESCE(m.resolution, 1.0) as resolution,
                          m.valid_until, m.project_id, m.last_accessed
                   FROM memories m LEFT JOIN memory_categories c ON m.category_id = c.id
                   WHERE COALESCE(m.memory_type, 'fragment') NOT IN ('digested', 'dream_deleted')
                     AND (m.valid_until IS NULL OR m.valid_until > NOW())
                     {project_filter}{narrow_sql}""",
                project_id, query_embedding.profile, *narrow_args,
            )
        else:
            rows = await conn.fetch(
                f"""SELECT m.id, m.content, m.importance, m.created_at, m.embedding, m.embedding_profile, m.embedding_dim, m.embedding_source_hash,
                          COALESCE(m.title, '') as title, COALESCE(m.memory_type, 'fragment') as memory_type,
                          m.category_id, COALESCE(c.name, '') as category_name, COALESCE(c.color, '') as category_color,
                          COALESCE(m.source, 'ai_extracted') as source,
                          COALESCE(m.emotional_weight, 0) as emotional_weight,
                          COALESCE(m.access_count, 0) as access_count,
                          COALESCE(m.access_query_hashes, '[]'::jsonb) as access_query_hashes,
                          COALESCE(m.is_permanent, false) as is_permanent,
                          COALESCE(m.resolution, 1.0) as resolution,
                          m.valid_until, m.project_id, m.last_accessed
                   FROM memories m LEFT JOIN memory_categories c ON m.category_id = c.id
                   WHERE COALESCE(m.memory_type, 'fragment') NOT IN ('digested', 'dream_deleted')
                     AND (m.valid_until IS NULL OR m.valid_until > NOW())
                     AND m.project_id IS NULL AND m.embedding_profile = $1{narrow_sql}""",
                query_embedding.profile, *narrow_args,
            )
    
    if not rows:
        return []
    
    scored = []
    no_embedding_count = 0
    stale_count = 0
    
    for row in rows:
        kind = classify_embedding_row(row['embedding'],row['embedding_profile'],row['embedding_dim'],row['embedding_source_hash'],query_embedding.profile,build_memory_embedding_text(row['title'],row['content']))
        if kind != 'current':
            no_embedding_count += kind == 'missing'
            stale_count += kind == 'stale'
            continue
        mem_embedding = json.loads(row['embedding'])
        sim = cosine_similarity(query_embedding.vector, mem_embedding)
        if sim is None or sim < semantic_threshold:
            continue

        _ca = row["created_at"]
        _ca_utc = _ca.astimezone(timezone.utc) if _ca.tzinfo is not None else _ca.replace(tzinfo=timezone.utc)
        age_seconds = (datetime.now(timezone.utc) - _ca_utc).total_seconds()
        recency = 1.0 / (1.0 + age_seconds / 86400.0)
        
        heat = calculate_heat(row, heat_params)
        
        score = (
            WEIGHT_SEMANTIC * sim +
            WEIGHT_IMPORTANCE * row["importance"] / 10.0 +
            WEIGHT_RECENCY * recency +
            WEIGHT_HEAT * heat
        )
        
        scored.append({
            "id": row["id"],
            "title": row["title"],
            "content": row["content"],
            "importance": row["importance"],
            "created_at": row["created_at"],
            "memory_type": row.get("memory_type", "fragment"),
            "category_id": row.get("category_id"),
            "category_name": row.get("category_name", ""),
            "category_color": row.get("category_color", ""),
            "source": row.get("source", "ai_extracted"),
            "is_permanent": row.get("is_permanent", False),
            "emotional_weight": row.get("emotional_weight", 0),
            "resolution": row.get("resolution", 1.0),
            "project_id": row.get("project_id"),
            "heat": round(heat, 4),
            "similarity": round(sim, 4),
            "score": round(score, 4),
        })
    
    scored.sort(key=lambda x: x["score"], reverse=True)
    
    if no_embedding_count:
        print(f"   ⚠️  {no_embedding_count} 条记忆缺少向量")
    
    if stale_count:
        print(f'event=embedding_skipped stale={stale_count}')
    return scored[:limit]


def _rrf_merge(vec_results: list, kw_results: list, k: int = 60, final_limit: int = 10) -> list:
    """
    Reciprocal Rank Fusion（RRF）合并两路搜索结果。
    
    RRF 公式：rrf_score(d) = Σ 1 / (k + rank_i)
    k=60 是业界标准值，让排名靠后的结果权重衰减温和。
    
    两路搜到同一条记忆 → 分数叠加（双命中加权更高）
    只有一路搜到 → 也保留（单路命中仍有价值）
    """
    rrf_scores = {}   # id → rrf_score
    result_map = {}   # id → result dict
    source_map = {}   # id → set of sources
    
    # 向量搜索结果按排名计分
    for rank, item in enumerate(vec_results):
        mid = item["id"]
        rrf_scores[mid] = rrf_scores.get(mid, 0) + 1.0 / (k + rank + 1)
        result_map[mid] = item
        source_map.setdefault(mid, set()).add("vector")
    
    # 关键词搜索结果按排名计分
    for rank, item in enumerate(kw_results):
        mid = item["id"]
        rrf_scores[mid] = rrf_scores.get(mid, 0) + 1.0 / (k + rank + 1)
        # 如果向量搜索已经有这条，保留向量版（字段更全，有similarity和heat）
        if mid not in result_map:
            result_map[mid] = item
        source_map.setdefault(mid, set()).add("keyword")
    
    # 按 RRF 分数降序排列
    sorted_ids = sorted(rrf_scores.keys(), key=lambda x: rrf_scores[x], reverse=True)
    
    merged = []
    for mid in sorted_ids[:final_limit]:
        item = result_map[mid]
        sources = source_map[mid]
        item["score"] = round(rrf_scores[mid], 6)
        if "vector" in sources and "keyword" in sources:
            item["_source"] = "both"
        elif "vector" in sources:
            item["_source"] = "vector_only"
        else:
            item["_source"] = "keyword_only"
        merged.append(item)
    
    return merged


# ============================================================
# v5.4：记忆自动锁定（模拟高敏感人脑）
# ============================================================

async def _check_auto_lock(memory_ids: list, heat_params: dict = None):
    """
    检查刚被召回的记忆是否达到自动锁定条件。
    
    高敏感人脑模型：
    - 普通记忆：access_count >= 10 且 query_diversity >= 5（跨了很多场景都被想起 → 核心认知）
    - 高情绪记忆：门槛降低到 access_count >= 6 且 query_diversity >= 3（情绪浓的事更容易记死）
    - 已锁定/已失效的跳过
    
    阈值可通过 config 表调整。
    """
    if not memory_ids:
        return
    
    # 加载自动锁定参数
    try:
        from config import get_config_int
        ac_threshold = await get_config_int("autolock_access_count", 10)
        div_threshold = await get_config_int("autolock_diversity", 5)
        emo_ac_threshold = await get_config_int("autolock_emo_access", 6)
        emo_div_threshold = await get_config_int("autolock_emo_diversity", 3)
    except Exception:
        ac_threshold, div_threshold = 10, 5
        emo_ac_threshold, emo_div_threshold = 6, 3
    
    p = heat_params or _HEAT_DEFAULTS
    emotion_line = p.get("emotion_line", 6)
    
    pool = await get_pool()
    async with pool.acquire() as conn:
        # 查询刚被召回的记忆的最新状态
        rows = await conn.fetch("""
            SELECT id, COALESCE(title, '') as title,
                   COALESCE(access_count, 0) as access_count,
                   COALESCE(access_query_hashes, '[]'::jsonb) as access_query_hashes,
                   COALESCE(emotional_weight, 0) as emotional_weight,
                   COALESCE(is_permanent, false) as is_permanent
            FROM memories
            WHERE id = ANY($1::int[])
              AND COALESCE(is_permanent, false) = FALSE
              AND (valid_until IS NULL OR valid_until > NOW())
        """, memory_ids)
        
        for row in rows:
            ac = row["access_count"]
            qh = row["access_query_hashes"]
            if isinstance(qh, str):
                try:
                    qh = json.loads(qh)
                except Exception:
                    qh = []
            diversity = len(set(qh))
            emo = row["emotional_weight"]
            
            # 高情绪记忆：门槛更低（情绪浓的事更容易刻进脑子）
            if emo >= emotion_line:
                should_lock = ac >= emo_ac_threshold and diversity >= emo_div_threshold
            else:
                should_lock = ac >= ac_threshold and diversity >= div_threshold
            
            if should_lock:
                await conn.execute(
                    "UPDATE memories SET is_permanent = TRUE, lock_source = 'auto' WHERE id = $1",
                    row["id"]
                )
                title = row["title"] or f"#{row['id']}"
                emo_tag = "（高情绪加成）" if emo >= emotion_line else ""
                print(f"   🔒 自动锁定: {title}（召回{ac}次，跨{diversity}话题{emo_tag}）")


# ============================================================
# v5.9：记忆软化（模拟人脑遗忘曲线中的细节模糊化）
# ============================================================

async def soften_memory(memory_id: int, softened_content: str, target_resolution: float = 0.5, extend_days: int = 30) -> bool:
    """
    软化一条记忆 —— 用 LLM 压缩后的内容替换原文，降低精度但延长寿命。
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, title, content, is_permanent, resolution FROM memories WHERE id = $1",
            memory_id
        )
        if not row:
            print(f"   ⚠️ 软化失败: #{memory_id} 不存在")
            return False
        if row["is_permanent"]:
            print(f"   ⚠️ 软化跳过: #{memory_id} 已锁定（锁定记忆不软化）")
            return False
        current_resolution = row.get("resolution") or 1.0
        if target_resolution >= current_resolution:
            print(f"   ⚠️ 软化跳过: #{memory_id} 当前精度 {current_resolution} 已 ≤ 目标 {target_resolution}")
            return False

        wrapper_chars = "'\"“”‘’「」『』《》〈〉`´＂"
        original_content = (row["content"] or "").strip()
        cleaned_content = (softened_content or "").strip().strip(wrapper_chars).strip()
        if not cleaned_content:
            print(f"   ⚠️ 软化跳过: #{memory_id} 模型返回空内容或纯引号")
            return False
        if original_content and len(cleaned_content) > len(original_content):
            print(f"   ⚠️ 软化跳过: #{memory_id} 软化后比原文更长（{len(original_content)}字 → {len(cleaned_content)}字）")
            return False
        softened_content = cleaned_content
        title = row["title"] or ""
        embed_text = f"{title} {softened_content}" if title else softened_content
        embedding = await get_embedding(embed_text)
        payload = embedding_db_payload(embedding, build_memory_embedding_text(title, softened_content))
        if embedding is None:
            print(f"   ⚠️ 软化 embedding 生成失败: #{memory_id} 清空旧向量")
        await conn.execute("""
            UPDATE memories
            SET content = $1,
                resolution = $2,
                embedding = $3,
                embedding_profile = $6, embedding_model = $7, embedding_dim = $8, embedding_source_hash = $9,
                valid_until = GREATEST(
                    COALESCE(valid_until, NOW() + $4 * INTERVAL '1 day'),
                    NOW() + $4 * INTERVAL '1 day'
                ),
                softened_at = NOW()
            WHERE id = $5
        """, softened_content, target_resolution, payload[0], extend_days, memory_id, *payload[1:])
        title_tag = row["title"] or f"#{memory_id}"
        old_len = len(row["content"])
        new_len = len(softened_content)
        print(f"   🫧 记忆软化: {title_tag}（{current_resolution:.1f} → {target_resolution:.1f}, {old_len}字 → {new_len}字, +{extend_days}天）")
        return True


# ============================================================
# 关键词搜索（降级方案）
# ============================================================

# 同义词表（保留用于降级搜索）
SYNONYM_GROUPS = [
    {"吃药", "用药", "药物", "服药", "药方"},
    {"名字", "叫什么", "称呼", "昵称", "小名"},
    {"身高", "体重", "多高", "多重", "体型"},
    {"外貌", "长相", "外表", "样子", "容貌"},
    {"性格", "脾气", "个性", "人格"},
    {"工作", "职业", "职位", "职务"},
    {"喜欢", "偏好", "爱好", "兴趣"},
    {"健康", "身体", "疾病", "病史", "生病"},
    {"血糖", "糖尿病", "胰岛素"},
    {"情感", "感情", "情绪", "心理"},

    {"公众号", "小红书", "写作", "创作"},
    {"投资", "理财", "黄金", "资产"},
    # 可按需添加更多同义词组

]

CJK_PATTERN = re.compile(r'[\u4e00-\u9fff\u3400-\u4dbf]')
EN_WORD_PATTERN = re.compile(r'[a-zA-Z0-9]+')
NUM_PATTERN = re.compile(r'\d{2,}')

# ---- jieba 初始化 ----
# 领域专用词汇（防止被错误切分）
_JIEBA_SYSTEM_WORDS = [
    "记忆碎片", "日页面", "用户画像",
]
# 用户自定义词汇：通过环境变量 JIEBA_CUSTOM_WORDS 配置，逗号分隔
# 示例：JIEBA_CUSTOM_WORDS=用户昵称,助手名字,项目名称
_custom_words_env = os.getenv("JIEBA_CUSTOM_WORDS", "")
_JIEBA_USER_WORDS = [w.strip() for w in _custom_words_env.split(",") if w.strip()]

for _w in _JIEBA_SYSTEM_WORDS + _JIEBA_USER_WORDS:
    jieba.add_word(_w)
if _JIEBA_USER_WORDS:
    print(f"📖 jieba 自定义词汇：{', '.join(_JIEBA_USER_WORDS)}")

# 中文停用词（搜索时过滤掉这些无意义的词）
_CHINESE_STOPWORDS = {
    "的", "了", "在", "是", "我", "有", "和", "就", "不", "人", "都", "一", "一个",
    "上", "也", "很", "到", "说", "要", "去", "你", "会", "着", "没有", "看", "好",
    "自己", "这", "他", "她", "吗", "什么", "啊", "呢", "吧", "哦", "嗯",
    "那", "还", "把", "给", "让", "用", "被", "从", "对", "但", "而", "或",
    "如果", "因为", "所以", "可以", "这个", "那个", "就是", "已经", "可能",
    "然后", "但是", "还是", "虽然", "比较", "应该", "一些", "这些", "那些",
    "怎么", "怎么样", "时候", "现在", "今天", "昨天", "明天", "最近",
    "觉得", "知道", "想", "来", "过", "做",
}

# 预热 jieba（首次 cut 会加载词典，启动时就加载好）
jieba.initialize()
print("✅ jieba 分词引擎已初始化")


def _expand_synonyms(keywords: set) -> set:
    """根据同义词表扩展关键词"""
    expanded = set(keywords)
    for group in SYNONYM_GROUPS:
        matched = False
        for kw in keywords:
            if kw in group:
                matched = True
                break
            for syn in group:
                if kw in syn or syn in kw:
                    matched = True
                    break
            if matched:
                break
        
        if not matched:
            for kw in keywords:
                kw_chars = set(c for c in kw if '\u4e00' <= c <= '\u9fff')
                if kw_chars:
                    hit_count = sum(1 for syn in group if kw_chars & set(syn))
                    if hit_count >= 2:
                        matched = True
                        break
        
        if matched:
            expanded.update(group)
    return expanded


def extract_search_keywords(query: str) -> List[str]:
    """
    从查询中提取搜索关键词（v5.7：jieba 分词版）
    
    使用 jieba.cut_for_search 搜索引擎模式：
    - 先精确切分，再把长词拆成子词
    - 例："中华人民共和国" → "中华/华人/人民/共和/共和国/中华人民共和国"
    - 比滑动窗口准确得多，不会切出"糖控""近血"这种垃圾
    """
    keywords = set()
    
    # 英文单词（保留原逻辑）
    for match in EN_WORD_PATTERN.finditer(query):
        word = match.group()
        if len(word) >= 2:
            keywords.add(word.lower())
    
    # 数字（保留原逻辑）
    for match in NUM_PATTERN.finditer(query):
        keywords.add(match.group())
    
    # 中文：jieba 搜索模式分词
    for word in jieba.cut_for_search(query):
        word = word.strip()
        # 跳过：非中文、单字、停用词
        if not word or len(word) < 2:
            continue
        if not CJK_PATTERN.search(word):
            continue
        if word in _CHINESE_STOPWORDS:
            continue
        keywords.add(word)
    
    # 同义词扩展（保留原逻辑）
    keywords = _expand_synonyms(keywords)
    return list(keywords)


async def _keyword_search(query: str, limit: int = 10, heat_params: dict = None, project_id: str = None, project_only: bool = False,
                          category_id: int = None, min_importance: int = None):
    """
    关键词搜索（v5.7：升级为 RRF 混合检索的一路）
    
    改进：
    - 同时搜索标题和内容（标题命中权重更高）
    - 返回格式与向量搜索完全一致（含热度字段）
    - 不做召回追踪（由 search_memories 统一处理）
    - v5.8：project_id 过滤
    """
    keywords = extract_search_keywords(query)
    
    if not keywords:
        return []
    
    if heat_params is None:
        heat_params = await get_heat_params()
    
    pool = await get_pool()
    async with pool.acquire() as conn:
        # 内容命中计分（每个关键词命中 +1）
        content_case_parts = []
        # 标题命中计分（每个关键词命中 +1.5，标题匹配更有价值）
        title_case_parts = []
        params = []
        for i, kw in enumerate(keywords):
            content_case_parts.append(f"CASE WHEN m.content ILIKE '%' || ${i+1} || '%' THEN 1 ELSE 0 END")
            title_case_parts.append(f"CASE WHEN COALESCE(m.title, '') ILIKE '%' || ${i+1} || '%' THEN 1.5 ELSE 0 END")
            params.append(kw)
        
        hit_count_expr = " + ".join(content_case_parts) + " + " + " + ".join(title_case_parts)
        max_hits = len(keywords) * 2.5  # 内容最多 N 分 + 标题最多 1.5N 分
        
        # WHERE：内容 OR 标题命中任一关键词
        content_where = [f"m.content ILIKE '%' || ${i+1} || '%'" for i in range(len(keywords))]
        title_where = [f"COALESCE(m.title, '') ILIKE '%' || ${i+1} || '%'" for i in range(len(keywords))]
        where_clause = " OR ".join(content_where + title_where)
        
        # v5.8：项目过滤
        if project_id:
            proj_idx = len(keywords) + 1
            project_clause = f"AND (m.project_id IS NULL OR m.project_id = ${proj_idx})"
            if project_only:  # KIWI-PROJ-02：只搜该项目，不带全局
                project_clause = f"AND m.project_id = ${proj_idx}"
            params.append(project_id)
            limit_idx = proj_idx + 1
        else:
            project_clause = "AND m.project_id IS NULL"
            limit_idx = len(keywords) + 1
        # 分类、最低重要度筛在查询里：取完前 N 条再筛，排在前面的别的分类会把要找的挤掉
        narrow_clause = ""
        if category_id is not None:
            params.append(category_id)
            narrow_clause += f" AND m.category_id = ${len(params)}"
        if min_importance is not None:
            params.append(min_importance)
            narrow_clause += f" AND COALESCE(m.importance, 0) >= ${len(params)}"
        limit_idx = len(params) + 1
        params.append(limit)
        
        sql = f"""
            SELECT 
                m.id, m.content, m.importance, m.created_at, 
                COALESCE(m.title, '') as title, COALESCE(m.memory_type, 'fragment') as memory_type,
                m.category_id, COALESCE(c.name, '') as category_name, COALESCE(c.color, '') as category_color,
                COALESCE(m.source, 'ai_extracted') as source,
                COALESCE(m.emotional_weight, 0) as emotional_weight,
                COALESCE(m.access_count, 0) as access_count,
                COALESCE(m.access_query_hashes, '[]'::jsonb) as access_query_hashes,
                COALESCE(m.is_permanent, false) as is_permanent,
                COALESCE(m.resolution, 1.0) as resolution,
                m.project_id, m.last_accessed,
                ({hit_count_expr}) AS hit_count,
                (
                    0.5 * ({hit_count_expr})::float / {max_hits} +
                    0.3 * m.importance::float / 10.0 +
                    0.2 * (1.0 / (1.0 + EXTRACT(EPOCH FROM (NOW() - m.created_at)) / 86400.0))
                ) AS score
            FROM memories m LEFT JOIN memory_categories c ON m.category_id = c.id
            WHERE ({where_clause})
              AND COALESCE(m.memory_type, 'fragment') NOT IN ('digested', 'dream_deleted')
              AND (m.valid_until IS NULL OR m.valid_until > NOW())
              {project_clause}{narrow_clause}
            ORDER BY score DESC, m.importance DESC, m.created_at DESC
            LIMIT ${limit_idx}
        """
        
        rows = await conn.fetch(sql, *params)

        results = []
        for r in rows:
            heat = calculate_heat(r, heat_params)
            results.append({
                "id": r["id"],
                "title": r["title"],
                "content": r["content"],
                "importance": r["importance"],
                "created_at": r["created_at"],
                "memory_type": r["memory_type"],
                "category_id": r["category_id"],
                "category_name": r["category_name"],
                "category_color": r["category_color"],
                "source": r["source"],
                "is_permanent": r.get("is_permanent", False),
                "emotional_weight": r.get("emotional_weight", 0),
                "resolution": r.get("resolution", 1.0),
                "project_id": r.get("project_id"),
                "heat": round(heat, 4),
                "similarity": 0.0,
                "score": round(float(r["score"]), 4),
            })

        return results


# ============================================================
# 常用查询
# ============================================================

def _validate_memory_visible_scope(visible_scope, project_id=None):
    if visible_scope is None:
        return
    if project_id is not None:
        raise ValueError("visible_scope and project_id are mutually exclusive")
    if not isinstance(visible_scope, tuple) or len(visible_scope) != 2:
        raise ValueError("invalid memory visible_scope")
    mode, pid = visible_scope
    if mode == "global" and pid is None:
        return
    if mode == "live_project" and isinstance(pid, str) and pid:
        return
    raise ValueError("invalid memory visible_scope")


def _memory_visible_predicate(visible_scope, params, column="project_id"):
    # Callers validate first; only internal, fixed column names reach this helper.
    mode, pid = visible_scope
    if mode == "global":
        return f"{column} IS NULL"
    params.append(pid)
    return f"({column} IS NULL OR {column} = ${len(params)})"


async def get_recent_memories(limit: int = 20, category_id: int = None, project_id: str = None, *, visible_scope=None):
    """
    最近记忆。
    project_id 语义（保持与本函数原有调用方一致）：
      - 传值 → 只看该项目的记忆（m.project_id = project_id）
      - 不传 / 空 → 不过滤项目（全部）
    """
    _validate_memory_visible_scope(visible_scope, project_id)
    pool = await get_pool()
    base_select = """SELECT m.id, m.content, m.importance, m.created_at,
                  COALESCE(m.title, '') as title, COALESCE(m.memory_type, 'fragment') as memory_type,
                  m.category_id, COALESCE(c.name, '') as category_name, COALESCE(c.color, '') as category_color,
                  COALESCE(m.source, 'ai_extracted') as source,
                  COALESCE(m.resolution, 1.0) as resolution,
                  COALESCE(m.is_permanent, false) as is_permanent,
                  COALESCE(m.access_count, 0) as access_count,
                  m.project_id
           FROM memories m LEFT JOIN memory_categories c ON m.category_id = c.id
           WHERE COALESCE(m.memory_type, 'fragment') NOT IN ('digested', 'dream_deleted')
             AND (m.valid_until IS NULL OR m.valid_until > NOW())"""
    params: list = []
    where_extra = ""
    if category_id is not None:
        params.append(category_id)
        where_extra += f" AND m.category_id = ${len(params)}"
    if visible_scope is not None:
        where_extra += " AND " + _memory_visible_predicate(visible_scope, params, "m.project_id")
    elif project_id:
        # 必须参数化, 否则 project_id 来自客户端 body, 直接 f-string 拼会被 SQL 注入
        params.append(project_id)
        where_extra += f" AND m.project_id = ${len(params)}"
    params.append(limit)
    sql = f"{base_select}{where_extra} ORDER BY m.created_at DESC LIMIT ${len(params)}"
    async with pool.acquire() as conn:
        return await conn.fetch(sql, *params)


async def get_all_memories_count():
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT COUNT(*) as cnt FROM memories")
        return row["cnt"]


async def get_memories_count(category_id: int = None, project_id: str = None, *, visible_scope=None):
    """当前筛选下的记忆总数。WHERE 与 get_recent_memories 一致：
    排除 digested/dream_deleted、valid_until 过滤、可选分类/项目过滤。
    用于 /debug/memories 分页的分母（裸 COUNT(*) 不随筛选变化，会让页数虚高）。"""
    _validate_memory_visible_scope(visible_scope, project_id)
    pool = await get_pool()
    conditions = [
        "COALESCE(memory_type, 'fragment') NOT IN ('digested', 'dream_deleted')",
        "(valid_until IS NULL OR valid_until > NOW())",
    ]
    params: list = []
    if category_id is not None:
        params.append(category_id)
        conditions.append(f"category_id = ${len(params)}")
    if visible_scope is not None:
        conditions.append(_memory_visible_predicate(visible_scope, params))
    elif project_id:
        params.append(project_id)
        conditions.append(f"project_id = ${len(params)}")
    where = " AND ".join(conditions)
    async with pool.acquire() as conn:
        row = await conn.fetchrow(f"SELECT COUNT(*) as cnt FROM memories WHERE {where}", *params)
        return row["cnt"]


async def set_memory_permanent_scoped(memory_ids: list[int], is_permanent: bool,
                                      context_mode: str, context_project_id: str | None) -> dict:
    """Atomically change user locks only within the caller's visible collection."""
    visible_scope = (context_mode, context_project_id)
    _validate_memory_visible_scope(visible_scope)
    if any(not isinstance(memory_id, int) or isinstance(memory_id, bool) for memory_id in memory_ids):
        raise ValueError("memory IDs must be integers")
    params = [is_permanent, memory_ids]
    predicate = _memory_visible_predicate(visible_scope, params)
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "UPDATE memories SET is_permanent = $1, "
            "lock_source = CASE WHEN $1 THEN 'user' ELSE NULL END "
            f"WHERE id = ANY($2) AND {predicate} RETURNING id", *params)
    updated = [row["id"] for row in rows]
    updated_ids = set(updated)
    return {"updated": updated, "rejected": [mid for mid in memory_ids if mid not in updated_ids]}


# ============================================================
# 记忆去重检测
# ============================================================

async def check_memory_duplicate(new_content: str, threshold: float = None, new_title: str = "", project_id: str = None):
    """
    检查新记忆是否与已有记忆重复（v5.4：标题不同时不判重复）

    三层检测：
    1. 精确匹配
    2. 包含关系
    3. 字符重叠度 + 标题保护（标题明显不同 → 不同主题 → 放行）

    project_id: 传入时只在该项目内去重；不传时只在全局（project_id IS NULL）去重

    返回：(is_duplicate: bool, similar_results: list)

    注意：去重仍用字符级检测（而非向量），因为去重需要精确判断，
    而向量搜索更适合"模糊相关"的场景。
    """
    if threshold is None:
        from config import get_config_float
        threshold = await get_config_float("dedup_threshold", fallback=0.55)

    pool = await get_pool()

    # 第1层：精确匹配（按作用域过滤）
    async with pool.acquire() as conn:
        if project_id:
            exact_count = await conn.fetchval(
                "SELECT COUNT(*) FROM memories WHERE content = $1 AND project_id = $2",
                new_content, project_id,
            )
        else:
            exact_count = await conn.fetchval(
                "SELECT COUNT(*) FROM memories WHERE content = $1 AND project_id IS NULL",
                new_content,
            )
        if exact_count > 0:
            print(f"🔄 精确重复，跳过: {new_content[:60]}...")
            return True, []

    # 第2层 + 第3层：先用向量搜索找候选，再做精确对比
    try:
        similar = await search_memories(new_content, limit=15, track_recall=False, project_id=project_id)
    except Exception:
        return False, []
    
    if not similar:
        return False, []
    
    new_chars = set(c for c in new_content if '\u4e00' <= c <= '\u9fff')
    
    for mem in similar:
        existing_content = mem["content"]
        
        # 第2层：包含关系
        new_clean = re.sub(r'[^\u4e00-\u9fffa-zA-Z0-9]', '', new_content)
        old_clean = re.sub(r'[^\u4e00-\u9fffa-zA-Z0-9]', '', existing_content)
        
        if len(new_clean) >= 6 and len(old_clean) >= 6:
            if new_clean in old_clean or old_clean in new_clean:
                print(f"🔄 包含关系重复，跳过: {new_content[:60]}...")
                print(f"   已有: {existing_content[:60]}...")
                return True, similar
        
        # 第3层：字符重叠度
        if len(new_chars) < 3:
            continue
        
        existing_chars = set(c for c in existing_content if '\u4e00' <= c <= '\u9fff')
        if len(existing_chars) < 3:
            continue
        
        overlap = new_chars & existing_chars
        ratio_new_to_old = len(overlap) / len(new_chars)
        ratio_old_to_new = len(overlap) / len(existing_chars)
        max_ratio = max(ratio_new_to_old, ratio_old_to_new)
        
        if max_ratio >= threshold:
            # v5.4：标题保护——如果模型给了不同的标题，说明是不同主题，放行
            if new_title:
                old_title = mem.get("title", "")
                if old_title and new_title != old_title:
                    # 标题字符重叠度低于 50% → 不同主题，不判重复
                    t_new = set(c for c in new_title if '\u4e00' <= c <= '\u9fff' or c.isalpha())
                    t_old = set(c for c in old_title if '\u4e00' <= c <= '\u9fff' or c.isalpha())
                    if t_new and t_old:
                        t_overlap = len(t_new & t_old) / max(len(t_new), len(t_old))
                        if t_overlap < 0.5:
                            print(f"🔄 字符重叠 {max_ratio:.0%} 但标题不同（{new_title} vs {old_title}），放行")
                            continue
            print(f"🔄 字符重叠 {max_ratio:.0%}，跳过: {new_content[:60]}...")
            print(f"   已有: {existing_content[:60]}...")
            return True, similar
    
    return False, similar


# ============================================================
# Embedding 迁移工具
# ============================================================



async def backfill_permanent_memory_embeddings(batch_size: int = 20) -> dict:
    """
    为缺少 embedding 的锁定记忆补生成向量。

    阶段 5 起，锁定记忆不再全量注入 system，而是参与向量检索；
    老数据如果没有 embedding，会错过语义命中，所以启动时做一次轻量回填。
    """
    pool = await get_pool()

    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT *
            FROM memories
            WHERE COALESCE(is_permanent, false) = TRUE
              AND embedding IS NULL
              AND (valid_until IS NULL OR valid_until > NOW())
            ORDER BY id
        """)

    if not rows:
        return {"status": "done", "message": "所有锁定记忆都已有向量", "total": 0, "migrated": 0, "failed": 0}

    total = len(rows)
    migrated = 0
    failed = 0
    print(f"🔒 开始回填 {total} 条锁定记忆的向量...")

    for i in range(0, total, batch_size):
        batch = rows[i:i + batch_size]
        ids = [row["id"] for row in batch]
        texts = [
            f"{row['title']} {row['content']}" if row["title"] else row["content"]
            for row in batch
        ]
        print(f"   锁定记忆批次 {i//batch_size + 1}: 处理 {len(batch)} 条 (#{ids[0]} ~ #{ids[-1]})")
        embeddings = await get_embeddings_batch(texts)

        async with pool.acquire() as conn:
            for row, emb in zip(batch, embeddings):
                row_id = row["id"]
                if emb is not None:
                    if await _cas_embedding(conn,'memories',row,emb,missing_only=True):
                        migrated += 1
                    else:
                        failed += 1
                else:
                    failed += 1
                    print(f"   ⚠️  锁定记忆 #{row_id} embedding 生成失败")

    print(f"✅ 锁定记忆向量回填完成：{migrated} 成功，{failed} 失败，共 {total} 条")
    return {
        "status": "done",
        "total": total,
        "migrated": migrated,
        "failed": failed,
    }


async def get_embedding_stats() -> dict:
    """获取 embedding 覆盖统计"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        total = await conn.fetchval("SELECT COUNT(*) FROM memories")
        with_embedding = await conn.fetchval(
            "SELECT COUNT(*) FROM memories WHERE embedding IS NOT NULL"
        )
    route = await _resolve_embedding_route()
    from config import get_config
    emb_model = route.model_id if route else ((await get_config('default_embedding_model')) or EMBEDDING_MODEL)
    source = (route.provider_name or 'provider') if route and route.source == 'provider' else ('env' if route else 'none')
    return {
        "embedding_status": await get_embedding_status(),
        "total_memories": total,
        "with_embedding": with_embedding,
        "without_embedding": total - with_embedding,
        "coverage": f"{with_embedding/total*100:.1f}%" if total > 0 else "N/A",
        "embedding_model": emb_model,
        "embedding_source": source,                 # 供应商名 / "env" / "none"
        "embedding_available": route is not None,    # 向量服务是否可用
    }

async def get_all_providers():
    """获取所有供应商"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id, name, api_base_url, api_key, api_format, enabled, created_at, updated_at
            FROM providers ORDER BY created_at ASC
        """)
        return [dict(r) for r in rows]


async def get_provider(provider_id: int):
    """获取单个供应商"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT id, name, api_base_url, api_key, api_format, enabled, created_at, updated_at
            FROM providers WHERE id = $1
        """, provider_id)
        return dict(row) if row else None


# api_format 的合法取值。供应商级只能是这两个；模型级额外允许 None（表示跟随供应商）。
_VALID_API_FORMATS = {'openai', 'anthropic'}


def _normalize_api_format(value, allow_none: bool = False):
    """把 api_format 收敛到合法白名单。

    入口处统一校验，根治脏数据/恶意值（避免前端拼进 innerHTML 时的 XSS，
    也避免请求链路里拿到未知格式）。
      - 合法（openai/anthropic）→ 原样返回
      - allow_none 且为空 → None（模型级表示"跟随供应商"）
      - 其他一律回落到 'openai'
    """
    v = (value or '').strip().lower()
    if v in _VALID_API_FORMATS:
        return v
    return None if allow_none else 'openai'


async def create_provider(name: str, api_base_url: str, api_key: str = '', enabled: bool = True, api_format: str = 'openai'):
    """创建供应商"""
    api_format = _normalize_api_format(api_format)
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            INSERT INTO providers (name, api_base_url, api_key, enabled, api_format)
            VALUES ($1, $2, $3, $4, $5)
            RETURNING id, name, api_base_url, api_key, api_format, enabled, created_at, updated_at
        """, name, api_base_url, api_key, enabled, api_format)
        return dict(row)


async def update_provider(provider_id: int, **kwargs):
    """更新供应商"""
    pool = await get_pool()
    allowed = {'name', 'api_base_url', 'api_key', 'enabled', 'api_format'}
    fields = {k: v for k, v in kwargs.items() if k in allowed and v is not None}
    if 'api_format' in fields:
        fields['api_format'] = _normalize_api_format(fields['api_format'])
    if not fields:
        return None

    sets = []
    vals = []
    for i, (k, v) in enumerate(fields.items(), 1):
        sets.append(f"{k} = ${i}")
        vals.append(v)
    sets.append(f"updated_at = NOW()")
    vals.append(provider_id)

    query = f"""
        UPDATE providers SET {', '.join(sets)}
        WHERE id = ${len(vals)}
        RETURNING id, name, api_base_url, api_key, api_format, enabled, created_at, updated_at
    """
    async with pool.acquire() as conn:
        row = await conn.fetchrow(query, *vals)
        return dict(row) if row else None


async def delete_provider(provider_id: int):
    """删除供应商"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM providers WHERE id = $1", provider_id
        )
        return "DELETE 1" in result


# ============================================================
# 供应商模型管理
# ============================================================

async def get_provider_models(provider_id: int):
    """获取供应商已保存的模型"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id, provider_id, model_id, display_name, model_type,
                   input_modes, output_modes, capabilities, api_format, created_at
            FROM provider_models WHERE provider_id = $1
            ORDER BY created_at ASC
        """, provider_id)
        return [dict(r) for r in rows]


async def get_all_saved_models():
    """获取所有供应商的已保存模型（含供应商名称，用于默认模型选择器）"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT pm.id, pm.provider_id, pm.model_id, pm.display_name, pm.model_type,
                   pm.input_modes, pm.output_modes, pm.capabilities, pm.api_format, pm.created_at,
                   p.name as provider_name, p.enabled as provider_enabled
            FROM provider_models pm
            JOIN providers p ON pm.provider_id = p.id
            ORDER BY p.name ASC, pm.display_name ASC
        """)
        return [dict(r) for r in rows]


async def get_enabled_provider_models():
    """获取所有【已启用】供应商的已保存模型，供对外的 /v1/models 使用。

    口径与聊天路由（resolve_provider_for_model）保持一致：只返回 enabled=TRUE 的
    供应商下、用户在管理面板里实际配置过的模型——这样前端下拉框里看到的模型，
    就是真正能被路由成功的模型，不会再出现“列表里有、一发就 404”的错位。

    排除 embedding 类型（聊天前端的模型选择器不需要它）。
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT pm.model_id, pm.display_name, pm.model_type, pm.created_at,
                   p.name as provider_name
            FROM provider_models pm
            JOIN providers p ON pm.provider_id = p.id
            WHERE p.enabled = TRUE
              AND COALESCE(pm.model_type, 'chat') <> 'embedding'
            ORDER BY p.name ASC, pm.display_name ASC
        """)
        return [dict(r) for r in rows]


async def add_provider_model(provider_id: int, model_id: str, display_name: str = '',
                             model_type: str = 'chat', input_modes: str = 'text',
                             output_modes: str = 'text', capabilities: str = '', api_format: str = None):
    """添加模型到供应商"""
    api_format = _normalize_api_format(api_format, allow_none=True)
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            INSERT INTO provider_models (provider_id, model_id, display_name, model_type,
                                         input_modes, output_modes, capabilities, api_format)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            ON CONFLICT (provider_id, model_id) DO NOTHING
            RETURNING id, provider_id, model_id, display_name, model_type,
                      input_modes, output_modes, capabilities, api_format, created_at
        """, provider_id, model_id, display_name or model_id, model_type,
             input_modes, output_modes, capabilities, api_format or None)
        return dict(row) if row else None


async def update_provider_model(model_pk_id: int, **kwargs):
    """更新模型配置"""
    pool = await get_pool()
    allowed = {'display_name', 'model_type', 'input_modes', 'output_modes', 'capabilities', 'api_format'}
    fields = {k: v for k, v in kwargs.items() if k in allowed}
    # api_format 允许设为 None/空串（表示跟随供应商），非法值收敛为 None
    if 'api_format' in fields:
        fields['api_format'] = _normalize_api_format(fields['api_format'], allow_none=True)
    fields = {k: v for k, v in fields.items() if v is not None or k == 'api_format'}
    if not fields:
        return None

    sets = []
    vals = []
    for i, (k, v) in enumerate(fields.items(), 1):
        sets.append(f"{k} = ${i}")
        vals.append(v)
    vals.append(model_pk_id)

    query = f"""
        UPDATE provider_models SET {', '.join(sets)}
        WHERE id = ${len(vals)}
        RETURNING id, provider_id, model_id, display_name, model_type,
                  input_modes, output_modes, capabilities, api_format, created_at
    """
    async with pool.acquire() as conn:
        row = await conn.fetchrow(query, *vals)
        return dict(row) if row else None


async def delete_provider_model(model_pk_id: int):
    """删除已保存的模型"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM provider_models WHERE id = $1", model_pk_id
        )
        return "DELETE 1" in result


async def resolve_provider_for_model(model_id: str, provider_model_id: int = None):
    """根据 model_id 查找对应的已启用供应商，返回 {api_base_url, api_key, api_format, provider_name} 或 None

    api_format 优先级：模型级 > 供应商级 > 默认 'openai'
    provider_model_id 存在时优先按保存模型行精确路由，避免多个供应商保存同一个
    model_id 时被供应商名排序抢走。

    同一个 model_id 可能在多个已启用供应商下注册。用确定性 ORDER BY（供应商名→id）
    选第一个，保证：① 路由结果稳定，不随 Postgres 物理顺序漂移；② 与对外 /v1/models
    （get_enabled_provider_models 按 p.name 排序）口径一致——前端看到的同名模型归属，
    就是实际路由到的那个供应商。
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        if provider_model_id is not None:
            row = await conn.fetchrow("""
                SELECT p.id AS provider_id, p.api_base_url, p.api_key,
                       COALESCE(pm.api_format, p.api_format, 'openai') as api_format,
                       p.name as provider_name,
                       pm.model_id,
                       pm.id as provider_model_id
                FROM provider_models pm
                JOIN providers p ON pm.provider_id = p.id
                WHERE pm.id = $1
                  AND p.enabled = TRUE
                  AND ($2::text IS NULL OR pm.model_id = $2)
                LIMIT 1
            """, provider_model_id, model_id or None)
            if row:
                return dict(row)

        row = await conn.fetchrow("""
            SELECT p.id AS provider_id, p.api_base_url, p.api_key,
                   COALESCE(pm.api_format, p.api_format, 'openai') as api_format,
                   p.name as provider_name,
                   pm.model_id,
                   pm.id as provider_model_id
            FROM provider_models pm
            JOIN providers p ON pm.provider_id = p.id
            WHERE pm.model_id = $1 AND p.enabled = TRUE
            ORDER BY p.name ASC, p.id ASC
            LIMIT 1
        """, model_id)
        return dict(row) if row else None


# ============================================================
# 记忆分类管理（v3.7）
# ============================================================

async def get_all_categories():
    """获取所有分类"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT c.id, c.name, c.color, c.icon, c.sort_order, c.created_at,
                   COUNT(m.id) as memory_count
            FROM memory_categories c 
            LEFT JOIN memories m ON c.id = m.category_id AND COALESCE(m.memory_type, 'fragment') NOT IN ('digested', 'dream_deleted') AND (m.valid_until IS NULL OR m.valid_until > NOW())
            GROUP BY c.id
            ORDER BY c.sort_order ASC, c.created_at ASC
        """)
        return [dict(r) for r in rows]


async def create_category(name: str, color: str = '#6B7280', icon: str = '📁', sort_order: int = 0):
    """创建分类"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            INSERT INTO memory_categories (name, color, icon, sort_order)
            VALUES ($1, $2, $3, $4)
            RETURNING id, name, color, icon, sort_order, created_at
        """, name, color, icon, sort_order)
        return dict(row) if row else None


async def update_category(category_id: int, **kwargs):
    """更新分类"""
    pool = await get_pool()
    allowed = {'name', 'color', 'icon', 'sort_order'}
    fields = {k: v for k, v in kwargs.items() if k in allowed and v is not None}
    if not fields:
        return None
    
    sets = []
    vals = []
    for i, (k, v) in enumerate(fields.items(), 1):
        sets.append(f"{k} = ${i}")
        vals.append(v)
    vals.append(category_id)
    
    query = f"""
        UPDATE memory_categories SET {', '.join(sets)}
        WHERE id = ${len(vals)}
        RETURNING id, name, color, icon, sort_order, created_at
    """
    async with pool.acquire() as conn:
        row = await conn.fetchrow(query, *vals)
        return dict(row) if row else None


async def delete_category(category_id: int):
    """删除分类（记忆的 category_id 会自动设为 NULL）"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM memory_categories WHERE id = $1", category_id
        )
        return "DELETE 1" in result


async def match_category_by_name(name_hint: str):
    """
    根据名称模糊匹配分类（用于自动归类）
    返回匹配到的 category_id，没匹配到返回 None
    """
    if not name_hint:
        return None
    pool = await get_pool()
    async with pool.acquire() as conn:
        # 精确匹配
        row = await conn.fetchrow(
            "SELECT id FROM memory_categories WHERE name = $1", name_hint
        )
        if row:
            return row["id"]
        # 模糊匹配（分类名包含提示词，或提示词包含分类名）
        rows = await conn.fetch("SELECT id, name FROM memory_categories")
        for r in rows:
            cat_name = r["name"]
            if cat_name in name_hint or name_hint in cat_name:
                return r["id"]
        return None


# ============================================================
# System Prompt 数据库存储（v3.7）
# ============================================================

async def get_system_prompt_from_db() -> Optional[str]:
    """从数据库读取 system prompt"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT value FROM gateway_config WHERE key = 'system_prompt'"
        )
        return row["value"] if row else None


async def set_system_prompt_in_db(content: str) -> bool:
    """保存 system prompt 到数据库"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO gateway_config (key, value, label, updated_at) 
            VALUES ('system_prompt', $1, 'System Prompt', NOW())
            ON CONFLICT (key) DO UPDATE SET value = $1, updated_at = NOW()
        """, content)
        return True

# ============================================================
# 云端同步 — 对话 CRUD（v4.1）
# ============================================================

def _rowcount_nonzero(status: str) -> bool:
    """解析 asyncpg 命令标签的末位行数；畸形标签一律按零变更处理。"""
    try:
        return int(status.split()[-1]) > 0
    except (AttributeError, IndexError, TypeError, ValueError):
        return False

async def sync_get_conversations():
    """获取所有对话（不含消息体，侧边栏列表用）"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT c.id, c.title, c.model, c.provider_model_id, c.project_id,
                   c.pinned, c.sort_order, c.created_at, c.updated_at,
                   COALESCE(r.rev, 0) AS source_rev
            FROM chat_conversations c
            LEFT JOIN session_source_rev r ON r.session_id = c.id
            ORDER BY c.pinned DESC, c.updated_at DESC
        """)
        return [dict(r) for r in rows]


async def _source_rev_tx(conn, session_id: str) -> int:
    """在调用方的事务/快照里读该会话的来源版本；缺行视为 0。"""
    rev = await conn.fetchval(
        "SELECT rev FROM session_source_rev WHERE session_id = $1", session_id
    )
    return 0 if rev is None else rev


async def sync_get_conversation(conv_id: str):
    """获取单个对话 + 全部消息 + 来源版本。

    元数据、章、消息与版本**必须出自同一个 repeatable read 快照**：分三次独立读时，
    一次删除夹在消息读与版本读之间就会交出「删除前正文 + 删除后版本」——Chat 拿这份
    旧正文去压缩、带着新版本回写，服务端的 409 比对正好被骗过，已删正文就被重新
    浓缩进摘要里。这是唯一一种能穿过所有后端检查的组合。

    快照里已经盖章的对话按不存在处理：普通同步读不到它，也就无从把它带回来。
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            conv = await conn.fetchrow(
                "SELECT * FROM chat_conversations WHERE id = $1", conv_id
            )
            if not conv:
                return None
            if await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM session_tombstones WHERE session_id = $1)", conv_id
            ):
                return None
            msgs = await conn.fetch("""
                SELECT * FROM chat_messages
                WHERE conversation_id = $1
                ORDER BY sort_order ASC, time ASC
            """, conv_id)
            # W2-04：来源版本随对话一起交给客户端，压缩成品回写时要带着它，
            # 好让服务端判断这份成品是不是基于删除前的素材算出来的。
            rev = await _source_rev_tx(conn, conv_id)
        result = dict(conv)
        result["messages"] = [dict(m) for m in msgs]
        result["source_rev"] = rev
        return result


async def _upsert_conversation_tx(conn, conv: dict, *, restore: bool = False):
    """在给定连接/事务内 upsert 对话元数据，不自开连接。

    对应 Gateway G1.1 的 _import_upsert_conversation_tx。供 sync_import_all 把
    「元数据 + 全量消息」合进同一事务，任一步失败整体回滚，绝不留下空壳对话。

    W2-04：调用方必须已经开启显式事务。命中会话章且 restore=False 时抛
    SessionDeletedError——普通同步永远不能复活已删除的对话。
    restore=True 只允许 _restore_conversation_tx（用户明确恢复备份）进入。
    """
    session_id = str(conv.get("id", ""))
    await _lock_global_shared(conn)
    await _lock_session(conn, session_id)
    if not restore and await _tombstone_status_tx(conn, session_id) == "session":
        raise SessionDeletedError(session_id)
    await conn.execute("""
            INSERT INTO chat_conversations (id, title, model, provider_model_id, project_id, pinned, sort_order, created_at, updated_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
            ON CONFLICT (id) DO UPDATE SET
                title = EXCLUDED.title,
                model = EXCLUDED.model,
                provider_model_id = EXCLUDED.provider_model_id,
                project_id = EXCLUDED.project_id,
                pinned = EXCLUDED.pinned,
                sort_order = EXCLUDED.sort_order,
                updated_at = EXCLUDED.updated_at
        """,
            str(conv.get("id", "")),
            conv.get("title", "新对话") or "新对话",
            conv.get("model") or "",
            _safe_int(conv.get("providerModelId") or conv.get("provider_model_id")),
            conv.get("projectId") or conv.get("project_id") or None,
            bool(conv.get("pinned", False)),
            int(conv.get("sortOrder", conv.get("sort_order", 0)) or 0),
            _parse_time(conv.get("createdAt") or conv.get("created_at")),
            _parse_time(conv.get("updatedAt") or conv.get("updated_at")),
    )


async def sync_upsert_conversation(conv: dict):
    """创建或更新对话元数据（不含消息）。

    legacy 全量 PUT 仍走这里。W2-04 起 wrapper 必须开显式事务：顾问锁是事务级的，
    在自动提交语句里取锁等于取完立刻释放，查章与写入之间的窗口依然存在。
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await _upsert_conversation_tx(conn, conv)
    return True


async def sync_create_conversation(conv: dict) -> bool:
    """创建对话元数据；ID 已存在时返回 False，且不覆盖原数据。

    W2-04：命中会话章抛 SessionDeletedError——对话 POST 属于普通同步，不得复活已删对话。
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            session_id = str(conv.get("id", ""))
            await _lock_global_shared(conn)
            await _lock_session(conn, session_id)
            if await _tombstone_status_tx(conn, session_id) == "session":
                raise SessionDeletedError(session_id)
            result = await conn.execute("""
            INSERT INTO chat_conversations (id, title, model, provider_model_id, project_id, pinned, sort_order)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            ON CONFLICT (id) DO NOTHING
        """,
            str(conv.get("id", "")),
            conv.get("title", "新对话") or "新对话",
            conv.get("model") or "",
            _safe_int(conv.get("providerModelId") or conv.get("provider_model_id")),
            conv.get("projectId") or conv.get("project_id") or None,
            bool(conv.get("pinned", False)),
            int(conv.get("sortOrder", conv.get("sort_order", 0)) or 0),
        )
    return _rowcount_nonzero(result)


_CONV_PATCH_COLS = [
    ("title",             ("title",),                          lambda v: v or "新对话"),
    ("model",             ("model",),                          lambda v: v or ""),
    ("provider_model_id", ("providerModelId", "provider_model_id"), lambda v: _safe_int(v)),
    ("project_id",        ("projectId", "project_id"),         lambda v: v if v else None),
    ("pinned",            ("pinned",),                         lambda v: bool(v)),
    ("sort_order",        ("sortOrder", "sort_order"),         lambda v: int(v or 0)),
]


async def sync_patch_conversation(conv_id: str, fields: dict) -> str:
    """局部更新对话元数据；返回 no_fields / not_found / ok。"""
    sets, values = [], []
    for col, aliases, convert in _CONV_PATCH_COLS:
        key = next((key for key in aliases if key in fields), None)
        if key is None:
            continue
        values.append(convert(fields[key]))
        sets.append(f"{col} = ${len(values)}")
    if not sets:
        return "no_fields"
    values.append(conv_id)
    set_clause = ", ".join(sets) + ", updated_at = NOW()"
    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            f"UPDATE chat_conversations SET {set_clause} WHERE id = ${len(values)}",
            *values,
        )
    return "ok" if _rowcount_nonzero(result) else "not_found"


async def sync_delete_conversation(conv_id: str):
    """永久删除一段对话在后台留下的**全部原始副本**。

    产品合同：删除对话即删除聊天界面与后台保存的所有原始消息副本；已经生成的
    记忆、日历等独立产物不随之删除，由用户在各自页面单独管理。

    同一事务清五处：对话元数据（级联消息）、内部压缩摘要、事件账本该会话行、
    提取游标；并盖下永久会话章、把来源版本 +1。任一步失败整体回滚——
    章、版本与数据同生共死，绝不会出现「盖了章但数据还在」或反过来。

    元数据不存在时仍照清照盖：隐私以 session_id 为准，不以目录里还有没有这行为前提
    （公版第三方前端就靠这条抹掉账本）。
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await _lock_global_shared(conn)
            # 换窗副本散在别的会话里；持 S 锁前先问候选目标，再按 ID 排序一起取锁。
            targets = await _handoff_target_sessions_tx(conn, conv_id)
            await _lock_sessions_exclusive(conn, [conv_id, *targets])
            await _stamp_visible_messages_tx(conn, conv_id)
            await _stamp_session_tx(conn, conv_id)
            await _bump_source_rev_tx(conn, conv_id)
            handoff_purged = await _purge_handoff_copies_tx(conn, conv_id)
            result = await conn.execute(
                "DELETE FROM chat_conversations WHERE id = $1", conv_id
            )
            # compression_summaries 没有外键约束，不会随对话级联删除，必须手动删，
            # 否则无缝换窗 v2 读取时可能读到已删对话的旧窗口摘要
            summaries = await conn.execute(
                "DELETE FROM compression_summaries WHERE conversation_id = $1", conv_id
            )
            events = await conn.execute(
                "DELETE FROM conversations WHERE session_id = $1", conv_id
            )
            state = await conn.execute(
                "DELETE FROM memory_extraction_state WHERE session_id = $1", conv_id
            )
    # 观测只记种类与计数，绝不带 session_id
    print("event=session_delete kind=conversation increment=1")
    return {
        "deleted": _rowcount_nonzero(result),
        "purged": {
            "events": _rowcount(events),
            "summaries": _rowcount(summaries),
            "extraction_state": _rowcount(state),
            "handoff_dividers": handoff_purged,
        },
    }


def _message_content_values(msg: dict) -> list:
    """装配 chat_messages 中 role..reminder_source_id 的 23 个内容字段。

    全量 import、legacy 全量替换与 W2-01 单消息 upsert 三条通道共用本函数，
    新增字段只在这里追加一次，避免通道之间出现字段分叉或默认值分叉。
    完整快照语义：请求体缺字段即写空值，不保留该列的旧值。
    """
    return [
        msg.get("role") or "user",
        msg.get("content") or "",
        _parse_time(msg.get("time")),
        msg.get("model") or "",
        False,
        bool(msg.get("error", False)),
        _to_json(msg.get("tokenInfo") or msg.get("token_info")),
        msg.get("thinking") if isinstance(msg.get("thinking"), str) else None,
        _to_json(msg.get("statusEvents") or msg.get("status_events")),
        _to_json(msg.get("toolEvents") or msg.get("tool_events")),
        _to_json(msg.get("memoryResult") or msg.get("memory_result")),
        _to_json(msg.get("memoryEvent") or msg.get("memory_event")),
        _to_json(msg.get("handoffInfo") or msg.get("handoff_info")),
        _to_json(msg.get("webSearchResults") or msg.get("web_search_results")),
        _to_json(msg.get("versions")),
        int(msg.get("versionIndex", msg.get("version_index", 0)) or 0),
        _to_json(msg.get("images")),
        _to_json(msg.get("attachments")),
        _to_json(msg.get("usage")),
        msg.get("summary") if isinstance(msg.get("summary"), str) else None,
        _to_json(msg.get("dreamEvent") or msg.get("dream_event")),
        (msg.get("turnKey") if isinstance(msg.get("turnKey"), str)
         else msg.get("turn_key") if isinstance(msg.get("turn_key"), str) else None),
        (msg.get("reminderSourceId") if isinstance(msg.get("reminderSourceId"), str)
         else msg.get("reminder_source_id")
         if isinstance(msg.get("reminder_source_id"), str) else None),
    ]


_MESSAGE_INSERT_SQL = """
    INSERT INTO chat_messages (
        id, conversation_id, role, content, time, model,
        streaming, error, token_info, thinking, status_events, tool_events,
        memory_result, memory_event, handoff_info, web_search_results, versions, version_index,
        images, attachments, usage, summary, dream_event, turn_key, reminder_source_id, sort_order
    ) VALUES (
        $1, $2, $3, $4, $5, $6,
        $7, $8, $9, $10, $11, $12,
        $13, $14, $15, $16, $17, $18,
        $19, $20, $21, $22, $23, $24, $25, $26
    )
"""


async def _replace_messages_tx(conn, conv_id: str, messages: list):
    """在给定连接/事务内全量替换某对话的消息，不自开连接。

    对应 Gateway G1.1 的 _import_replace_messages_tx。父对话必须已在同一事务内
    upsert，否则外键约束失败并回滚整个事务。legacy 全量通道与 import 通道共用
    本函数，SQL 与字段装配全仓只此一份。
    """
    await conn.execute("DELETE FROM chat_messages WHERE conversation_id = $1", conv_id)
    rows = [
        (
            str(msg.get("id") or f"m-{conv_id}-{idx}"),
            conv_id,
            *_message_content_values(msg),
            idx,  # sort_order 取数组下标，保持前端顺序
        )
        for idx, msg in enumerate(messages)
    ]
    if rows:
        await conn.executemany(_MESSAGE_INSERT_SQL, rows)


async def sync_upsert_messages(conv_id: str, messages: list):
    """批量写入/更新消息（全量替换该对话的所有消息）。

    legacy 全量 PUT 仍走这里：单独取连接、单独事务，行为与 W2-01 冻结时一致。

    W2-04：命中会话章抛 SessionDeletedError。命中消息章的行被滤掉并在回执里点名——
    禁止静默重建已删 ID，也不能因为其中一条已删消息就把整段仍然活着的对话丢掉。
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await _lock_global_shared(conn)
            await _lock_sessions_exclusive(conn, [conv_id, *_handoff_sources_in(messages)])
            if await _tombstone_status_tx(conn, conv_id) == "session":
                raise SessionDeletedError(conv_id)
            kept, skipped = await _filter_stamped_messages_tx(conn, conv_id, messages)
            await _replace_messages_tx(conn, conv_id, kept)
    return {
        "ok": True,
        # 消息章与轮次章都是「这段内容已被永久删除」，调用方处置相同，合并点名；
        # 版本过期的压缩副本是另一回事（重算一次就能重新写进来），单列。
        "skipped_deleted_messages": skipped["message_deleted"] + skipped["turn_deleted"],
        "skipped_stale_summaries": skipped["sources_changed"],
    }


def _message_turn_key(msg: dict):
    """取这条消息声明的轮次键；不是非空字符串一律视为没有。"""
    for key in ("turnKey", "turn_key"):
        value = msg.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _handoff_sources_in(messages) -> list:
    """这一批里所有换窗卡声明的来源会话，用于和目标会话一起排序取锁。"""
    sources = []
    for message in messages or ():
        handoff = _handoff_divider_source(message)
        if handoff and isinstance(handoff[0], str) and handoff[0]:
            sources.append(handoff[0])
    return sources


async def _filter_stamped_messages_tx(conn, conv_id: str, messages: list):
    """滤掉这一批里不该落库的行，并按原因分别点名。

    返回 `(kept, {"message_deleted": [...], "turn_deleted": [...], "sources_changed": [...]})`。
    三条理由各自独立，缺一条就有一条复活路径：
      · 消息章——这个 ID 被单删过，任何通道都不许再写回来；
      · 轮次章——整轮被删空了，换个新 ID 沿用旧 turnKey 照样能把那轮正文种回来；
      · 来源版本——自动压缩 divider 是原文的浓缩副本，版本对不上说明它算自删除前的素材。
    handoff divider 不是压缩副本，不受版本约束。
    """
    stamped_ids = {
        r["message_id"]
        for r in await conn.fetch(
            "SELECT message_id FROM message_tombstones WHERE session_id = $1", conv_id
        )
    }
    stamped_turns = {
        r["turn_key"]
        for r in await conn.fetch(
            "SELECT turn_key FROM turn_tombstones WHERE session_id = $1", conv_id
        )
    }
    current_rev = await _source_rev_tx(conn, conv_id)
    kept = []
    skipped = {"message_deleted": [], "turn_deleted": [], "sources_changed": []}
    for message in messages:
        mid = str(message.get("id") or "")
        if mid and mid in stamped_ids:
            skipped["message_deleted"].append(mid)
            continue
        turn_key = _message_turn_key(message)
        if turn_key and turn_key in stamped_turns:
            skipped["turn_deleted"].append(mid)
            continue
        if _is_auto_compression_divider(message):
            expected = message.get("summarySourceRev", message.get("summary_source_rev"))
            if (not isinstance(expected, int) or isinstance(expected, bool)
                    or expected != current_rev):
                skipped["sources_changed"].append(mid)
                continue
        handoff = _handoff_divider_source(message)
        if handoff is not None:
            source_id, source_rev = handoff
            if not await _handoff_source_alive_tx(conn, source_id, source_rev):
                skipped["sources_changed"].append(mid)
                continue
        kept.append(message)
    return kept, skipped


def _is_sourceless_handoff_divider(msg: dict) -> bool:
    """Match the startup SQL's definition of an untraceable handoff card."""
    if not isinstance(msg, dict) or (msg.get("role") or "") != "divider":
        return False
    if "handoffInfo" in msg:
        raw = msg.get("handoffInfo")
    elif "handoff_info" in msg:
        raw = msg.get("handoff_info")
    else:
        return False
    if raw is None:
        return False
    decoded = raw
    if isinstance(raw, str):
        try:
            decoded = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            return True
    if not isinstance(decoded, dict):
        return True
    source_id = decoded.get("sourceId")
    if source_id is None:
        return True
    if isinstance(source_id, str):
        return not source_id.strip()
    # PostgreSQL JSONB ->> renders every non-null value as non-empty text.
    return not str(source_id).strip()


def _drop_sourceless_handoffs(messages: list) -> tuple:
    kept, dropped = [], 0
    for message in messages:
        if _is_sourceless_handoff_divider(message):
            dropped += 1
        else:
            kept.append(message)
    return kept, dropped


async def _restore_conversation_tx(conn, conv: dict, messages: list) -> int:
    """从用户明确选择的备份文件恢复一段对话——**全仓唯一撤章处**。

    理念：恢复备份是用户明确的「把它带回来」；对话 POST、legacy PUT、/sync/import
    都属于普通同步，普通同步永远不能复活已删除的内容。

    撤章、bump 来源版本、写元数据、替换消息全部在**同一个事务**里完成：
    任一步失败就一起回滚，绝不会出现「章已经撤了但数据没回来」这种半状态。

    **撤章只撤这份备份说得出口的那些**（三态，与 messages 的三态一一对应）：
      · 会话章始终撤——这段对话确实被带回来了；
      · `messages is None`（缺键，只恢复元数据）：这份备份对消息一个字没说，
        消息章与轮次章**一律不动**。否则"只想改个标题"就把用户删过的消息全放开了；
      · `messages == []`（权威空快照）：清空消息，但它同样没有点名任何一条消息，
        所以消息章与轮次章**保留**；
      · 非空：只撤**文件里明确出现**的 message ID 的章，以及这些消息声明的 turnKey
        的轮次章。备份里没提到的旧章继续有效。
    """
    session_id = str(conv.get("id", ""))
    await _lock_global_shared(conn)
    await _lock_session(conn, session_id)
    filtered_count = 0
    if messages is not None:
        messages, filtered_count = _drop_sourceless_handoffs(messages)
    await conn.execute("DELETE FROM session_tombstones WHERE session_id = $1", session_id)
    if messages:
        named_ids = [str(m.get("id")) for m in messages if m.get("id")]
        named_turns = [k for k in (_message_turn_key(m) for m in messages) if k]
        if named_ids:
            await conn.execute(
                "DELETE FROM message_tombstones WHERE session_id = $1 AND message_id = ANY($2::text[])",
                session_id, named_ids,
            )
        if named_turns:
            await conn.execute(
                "DELETE FROM turn_tombstones WHERE session_id = $1 AND turn_key = ANY($2::text[])",
                session_id, named_turns,
            )
    await _bump_source_rev_tx(conn, session_id)
    await _upsert_conversation_tx(conn, conv, restore=True)
    # W2-02 三态：缺键 = 只恢复元数据，保留既有消息；显式 [] = 权威空快照，必须清空。
    # 写成 `if messages:` 会把「备份里这段对话确实一条消息都没有」当成「没说」，
    # 旧正文就留在库里了。
    if messages is not None:
        await _replace_messages_tx(conn, session_id, messages)
    return filtered_count


async def restore_conversation_from_backup(conv: dict, messages: list) -> int:
    """备份恢复的公开入口：一段对话一个事务，原子完成撤章与重建。"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            return await _restore_conversation_tx(conn, conv, messages)


def _handoff_divider_source(msg: dict):
    """这是一张换窗卡吗？是的话返回 `(sourceId, sourceRev)`，否则 None。

    换窗卡不受**目标**会话的压缩版本约束（它浓缩的不是本会话的正文），但必须受
    **来源**会话的存活与版本约束——否则"终检通过之后源才被删、Chat 更晚才 PUT"
    这条迟到路径就能把已删对话的浓缩稿放进另一段对话里。
    """
    if (msg.get("role") or "") != "divider":
        return None
    info = msg.get("handoffInfo") or msg.get("handoff_info")
    if isinstance(info, str):
        try:
            info = json.loads(info)
        except (ValueError, TypeError):
            info = None
    if not isinstance(info, dict):
        return None
    return (info.get("sourceId"), info.get("sourceRev"))


def _is_auto_compression_divider(msg: dict) -> bool:
    """自动压缩 divider：role=divider、带 summary、且不是 handoff divider。

    handoff divider 承载的是无缝换窗的衔接信息，不是对原文的浓缩副本，
    因此不受来源版本约束，也不随单条消息删除被清掉。
    """
    if (msg.get("role") or "") != "divider":
        return False
    summary = msg.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        return False
    return not (msg.get("handoffInfo") or msg.get("handoff_info"))


async def sync_upsert_single_message(conv_id: str, msg_id: str, msg: dict):
    """单事务 upsert 单条完整消息快照，且永不改变既有消息归属。"""
    if "sortOrder" in msg or "sort_order" in msg:
        sort_order = int(msg.get("sortOrder", msg.get("sort_order", 0)) or 0)
    else:
        sort_order = None
    content_values = _message_content_values(msg)
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            # W2-04：先取锁，再依次查会话章与消息章，最后才是既有的归属防线。
            await _lock_global_shared(conn)
            # 换窗卡要连它的来源会话一起锁上：来源与目标去重排序，全站同向，绝不成环。
            _handoff = _handoff_divider_source(msg)
            await _lock_sessions_exclusive(
                conn, [conv_id, _handoff[0] if _handoff else None])
            if await _tombstone_status_tx(conn, conv_id) == "session":
                return ("对话已删除", 410, "deleted")
            if await _message_tombstoned_tx(conn, conv_id, msg_id):
                # 只结清这一条 op：对话本身还活着，不能因为一条消息把整段丢掉。
                return ("消息已删除", 410, "message_deleted")
            turn_key = _message_turn_key(msg)
            if turn_key and await _tombstone_status_tx(
                conn, conv_id, turn_key=turn_key
            ) == "turn":
                # 整轮被删空过。换个新 message ID 沿用旧 turnKey，照样能把那一轮正文种回来，
                # 所以轮次章必须在这里也拦一道。
                return ("消息所在轮次已删除", 410, "turn_deleted")
            if _is_auto_compression_divider(msg):
                # 自动压缩 divider 是原文的浓缩副本，必须带来源版本；
                # 版本过期说明它是基于删除前的素材算出来的，不能种回来。
                # bool 不算版本号：True == 1，放过去就等于接受了一个伪造的 rev。
                expected = msg.get("summarySourceRev", msg.get("summary_source_rev"))
                current = await _source_rev_tx(conn, conv_id)
                if (not isinstance(expected, int) or isinstance(expected, bool)
                        or expected != current):
                    return ("对话素材已变化", 409, "sources_changed")
            if _handoff is not None:
                # 换窗卡看的是**来源**会话的存活与版本。
                if not await _handoff_source_alive_tx(conn, _handoff[0], _handoff[1]):
                    return ("对话素材已变化", 409, "sources_changed")
            parent = await conn.fetchrow(
                "SELECT id FROM chat_conversations WHERE id = $1 FOR UPDATE", conv_id
            )
            if not parent:
                return ("对话不存在", 404, None)
            owner = await conn.fetchrow(
                "SELECT conversation_id FROM chat_messages WHERE id = $1", msg_id
            )
            if owner and owner["conversation_id"] != conv_id:
                return ("消息属于其他对话", 409, None)
            row = await conn.fetchrow("""
                INSERT INTO chat_messages (
                    id, conversation_id, role, content, time, model,
                    streaming, error, token_info, thinking, status_events, tool_events,
                    memory_result, memory_event, handoff_info, web_search_results, versions, version_index,
                    images, attachments, usage, summary, dream_event, turn_key,
                    reminder_source_id, sort_order
                ) VALUES (
                    $1, $2, $3, $4, $5, $6,
                    $7, $8, $9, $10, $11, $12,
                    $13, $14, $15, $16, $17, $18,
                    $19, $20, $21, $22, $23, $24, $25, COALESCE($26, 0)
                )
                ON CONFLICT (id) DO UPDATE SET
                    role = EXCLUDED.role,
                    content = EXCLUDED.content,
                    time = EXCLUDED.time,
                    model = EXCLUDED.model,
                    streaming = EXCLUDED.streaming,
                    error = EXCLUDED.error,
                    token_info = EXCLUDED.token_info,
                    thinking = EXCLUDED.thinking,
                    status_events = EXCLUDED.status_events,
                    tool_events = EXCLUDED.tool_events,
                    memory_result = EXCLUDED.memory_result,
                    memory_event = EXCLUDED.memory_event,
                    handoff_info = EXCLUDED.handoff_info,
                    web_search_results = EXCLUDED.web_search_results,
                    versions = EXCLUDED.versions,
                    version_index = EXCLUDED.version_index,
                    images = EXCLUDED.images,
                    attachments = EXCLUDED.attachments,
                    usage = EXCLUDED.usage,
                    summary = EXCLUDED.summary,
                    dream_event = EXCLUDED.dream_event,
                    turn_key = EXCLUDED.turn_key,
                    reminder_source_id = EXCLUDED.reminder_source_id,
                    sort_order = COALESCE($26, chat_messages.sort_order)
                WHERE chat_messages.conversation_id = EXCLUDED.conversation_id
                RETURNING id
            """, msg_id, conv_id, *content_values, sort_order)
            if row is None:
                return ("消息属于其他对话", 409, None)
            await conn.execute(
                "UPDATE chat_conversations SET updated_at = NOW() WHERE id = $1", conv_id
            )
    return ("ok", 200, None)


async def sync_delete_message(conv_id: str, msg_id: str, *,
                              declared_role: str = None, declared_turn_key: str = None):
    """永久删除一条消息在所有原始副本里的痕迹。

    删这条消息本身 → 盖永久消息章（旧设备不得把这个 ID PUT 回来）→ 镜像清账本 →
    清掉该会话全部内部压缩摘要与自动压缩 divider → 来源版本 +1。全部同一事务。

    账本镜像分三支，**绝不合并**：
      · role 不是 user/assistant（divider 等）：账本里根本没有它的原始副本，
        **什么都不镜像**——既不删账本行，也不盖轮次章。Chat 的自动压缩 / handoff /
        "上下文已清除" divider 都没有 turnKey，若让它们走降级支，删一个 divider
        就把整段账本清一次，编辑截断连删几个 divider 会把刚镜像好的轮次一刀清光。
      · turn_key 非空：只删账本里同一轮同一角色的行；该轮的 chat_messages 清空后
        才盖轮次章（在此之前该轮仍然活着，可以用**新** message ID 重生成）。
        再加一道**无关联清扫**：没有 source_message_id 的行说不清自己来自哪句话——
        闸门关时代的行连轮都没有，W2-03 时代的行有轮无 ID——只要这个会话发生了删除，
        它们就一并清掉（隐私优先；W2-05 裁决不回填，无关联行按历史档处理）；带关联的行一行不动。
      · turn_key 为空的 user/assistant（定位不到轮次）：**隐私优先降级**，清掉该会话
        全部账本行，但**不盖会话章**——对话还活着，之后的新轮照常落账。宁可账本少一段
        W2-05 裁决不回填的历史档，也不让用户以为删掉的正文
        继续留在后台。

    压缩摘要与自动压缩 divider 是系统对原文的浓缩副本，和用户自行管理的记忆、
    日历不在同一层，所以随消息一起清；handoff divider 不是压缩副本，保留。

    服务器上查不到这条消息时**照样盖章、照样清副本**：本地 PUT 还在网络里排队、
    DELETE 先到，是完全正常的时序。只盖章不清副本的话，摘要、自动 divider 与后台
    刚落下的账本行都会带着这句话活下来。账本行按三条线索找，**三条全跑、行数累加**，
    谁也不当谁的兜底（露露裁决 v3.2——先命中一条就收手，等于放过另外两类行）：
      ① 按稳定关联 `source_message_id` 精确删（新客户端）；
      ② 把候选轮次键当成一轮清掉并盖轮次章（只发 turn_key 的客户端）；
      ③ 无条件清掉本会话所有没有 source_message_id 的行。

    ②这条兜底建立在 W2-03 合同"turnKey 就是该轮 user 消息的 id"之上，所以调用方可以用
    `declared_role` / `declared_turn_key` 把话说清楚：
      · `declared_role == "assistant"`：跳过②——assistant 的 ID 本不该是任何轮次键；
      · `declared_turn_key`：②直接用它，不必拿 msg_id 猜；
      · 两者都不声明：②按 msg_id 猜着跑（今天的 Chat 与一切老客户端）。
    申报边界：第三方若让某条 assistant 消息的 ID 恰好等于某个 turnKey 又不声明 role，
    ②会多删那一轮的账本行并封轮。方向是"多删不复活"——聊天正文、记忆、日历不受影响。

    最后，源会话发生任何删除都要顺手清掉别的会话里从它搬过去的换窗卡（露露裁决：
    删了旧对话，新对话就不该再从那里衔接）——所以取锁时把目标会话一起排序取上。
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await _lock_global_shared(conn)
            # 换窗副本可能散在别的会话里：持 S 锁之前先问一次候选目标，
            # 再把 {源, 目标...} 去重排序一起取——两个会话互为来源时也不会成环。
            targets = await _handoff_target_sessions_tx(conn, conv_id)
            await _lock_sessions_exclusive(conn, [conv_id, *targets])
            row = await conn.fetchrow(
                "SELECT role, turn_key FROM chat_messages WHERE id = $1 AND conversation_id = $2",
                msg_id, conv_id,
            )
            await conn.execute(
                "INSERT INTO message_tombstones (session_id, message_id) VALUES ($1, $2) "
                "ON CONFLICT DO NOTHING",
                conv_id, msg_id,
            )
            if row is None:
                # 这条消息服务端还没见过（PUT 还在路上），但后台可能已经用它的 ID 落过账。
                # 三条线索全跑、行数累加：① 稳定关联精确删。
                linked = await conn.execute(
                    "DELETE FROM conversations WHERE session_id = $1 AND source_message_id = $2",
                    conv_id, msg_id,
                )
                ledger_deleted = _rowcount(linked)
                # ② 候选轮次键：只发 turn_key、不发消息 ID 的客户端（今天的 Chat，以及
                # 任何按 W2-03 合同办事的第三方）落下的行没有①那条关联。合同规定 turnKey
                # 就是该轮 user 消息的 id，所以候选键要么由调用方直接声明，要么只能是
                # msg_id 自己——而这条消息服务端并不存在 = 那一轮的 user 载体不存在 =
                # 这一轮本就该死。调用方声明 role=assistant 时这条兜底整段跳过。
                if declared_role != "assistant":
                    belt_key = declared_turn_key or msg_id
                    by_key = await conn.execute(
                        "DELETE FROM conversations WHERE session_id = $1 AND turn_key = $2",
                        conv_id, belt_key,
                    )
                    ledger_deleted += _rowcount(by_key)
                    if _rowcount(by_key):
                        # 清了就要盖章，否则同一个 turn_key 的下一次落账照样进来。
                        await conn.execute(
                            "INSERT INTO turn_tombstones (session_id, turn_key) VALUES ($1, $2) "
                            "ON CONFLICT DO NOTHING",
                            conv_id, belt_key,
                        )
                # ③ 无条件清掉本会话所有无关联的行——①②命中与否都要跑：命中①只证明
                # 那一条行有主，证明不了剩下那些无主的行里没有被删的这句话。
                ledger_deleted += await _sweep_unlinked_legacy_rows_tx(conn, conv_id)
                ledger_mode = "not_present"
                role, turn_key = None, None
                deleted = False
            else:
                await conn.execute(
                    "DELETE FROM chat_messages WHERE id = $1 AND conversation_id = $2",
                    msg_id, conv_id,
                )
                role, turn_key = row["role"], row["turn_key"]
                ledger_mode, ledger_deleted = None, 0
                deleted = True

            if ledger_mode is not None:
                pass
            elif role not in ("user", "assistant"):
                # 账本只存 user/assistant，divider 之流没有可镜像的原始副本。
                ledger_mode = "not_applicable"
            elif turn_key:
                ledger_mode = "turn"
                mirrored = await conn.execute(
                    """
                    DELETE FROM conversations
                    WHERE session_id = $1 AND turn_key = $2 AND role = $3
                    """,
                    conv_id, turn_key, role,
                )
                ledger_deleted = _rowcount(mirrored)
                remaining = await conn.fetchval(
                    "SELECT COUNT(*) FROM chat_messages "
                    "WHERE conversation_id = $1 AND turn_key = $2",
                    conv_id, turn_key,
                )
                if remaining == 0:
                    # 整轮已空：清掉该轮剩余账本行（含 W2-07 之后可能存在的多条 assistant）
                    # 并盖轮次章，旧轮从此不能再落回来。
                    swept = await conn.execute(
                        "DELETE FROM conversations WHERE session_id = $1 AND turn_key = $2",
                        conv_id, turn_key,
                    )
                    ledger_deleted += _rowcount(swept)
                    await conn.execute(
                        "INSERT INTO turn_tombstones (session_id, turn_key) VALUES ($1, $2) "
                        "ON CONFLICT DO NOTHING",
                        conv_id, turn_key,
                    )
                swept_legacy = await _sweep_unlinked_legacy_rows_tx(conn, conv_id)
                if swept_legacy:
                    ledger_deleted += swept_legacy
                    ledger_mode = "turn+legacy_sweep"
            else:
                ledger_mode = "session_fallback"
                swept = await conn.execute(
                    "DELETE FROM conversations WHERE session_id = $1", conv_id
                )
                ledger_deleted = _rowcount(swept)

            summaries = await conn.execute(
                "DELETE FROM compression_summaries WHERE conversation_id = $1", conv_id
            )
            # 判据与 _is_auto_compression_divider 逐字对齐：summary 去掉首尾空白后非空。
            # 只写 `summary IS NOT NULL` 会把空串 divider 也当成压缩副本清掉，而写入侧
            # 又不这么认，两边就会对同一条消息给出不同答案。
            doomed_dividers = [
                r["id"] for r in await conn.fetch(
                    """
                    SELECT id FROM chat_messages
                    WHERE conversation_id = $1 AND role = 'divider'
                      AND NULLIF(BTRIM(summary), '') IS NOT NULL AND handoff_info IS NULL
                    """,
                    conv_id,
                )
            ]
            if doomed_dividers:
                # 先给这些 ID 盖章再删：否则旧设备把整段会话全量上传时，原消息被章挡住，
                # 这些含已删正文浓缩副本的 divider 却能大摇大摆地重新入库。
                await conn.executemany(
                    "INSERT INTO message_tombstones (session_id, message_id) VALUES ($1, $2) "
                    "ON CONFLICT DO NOTHING",
                    [(conv_id, divider_id) for divider_id in doomed_dividers],
                )
                await conn.execute(
                    "DELETE FROM chat_messages WHERE conversation_id = $1 AND id = ANY($2::text[])",
                    conv_id, doomed_dividers,
                )
            dividers = f"DELETE {len(doomed_dividers)}"
            handoff_purged = await _purge_handoff_copies_tx(conn, conv_id)
            source_rev = await _bump_source_rev_tx(conn, conv_id)
            await conn.execute(
                "UPDATE chat_conversations SET updated_at = NOW() WHERE id = $1", conv_id
            )
    print(f"event=message_delete kind=message mode={ledger_mode} increment=1")
    return {
        # 这条消息服务端本来就没有时仍然是 False——章盖了、副本清了，但没删掉任何 Chat 行。
        "deleted": deleted,
        "ledger_events_deleted": ledger_deleted,
        "ledger_mode": ledger_mode,
        "purged": {
            "compression_summaries": _rowcount(summaries),
            "compression_dividers": _rowcount(dividers),
            "handoff_dividers": handoff_purged,
        },
        "source_rev": source_rev,
    }


# ============================================================
# 云端同步 — 项目 CRUD（v4.1）
# ============================================================

async def sync_get_projects():
    """获取所有项目"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT * FROM chat_projects ORDER BY sort_order ASC, created_at ASC
        """)
        return [dict(r) for r in rows]


async def sync_upsert_project(proj: dict):
    """创建或更新项目"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO chat_projects (id, name, icon, description, instructions, files, memory, expanded, sort_order, created_at, updated_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
            ON CONFLICT (id) DO UPDATE SET
                name = EXCLUDED.name,
                icon = EXCLUDED.icon,
                description = EXCLUDED.description,
                instructions = EXCLUDED.instructions,
                files = EXCLUDED.files,
                memory = EXCLUDED.memory,
                expanded = EXCLUDED.expanded,
                sort_order = EXCLUDED.sort_order,
                updated_at = EXCLUDED.updated_at
        """,
            str(proj.get("id", "")),
            proj.get("name", "新项目") or "新项目",
            proj.get("icon", "📁") or "📁",
            proj.get("description") or "",
            proj.get("instructions") or "",
            _to_json(proj.get("files") or []),
            proj.get("memory") or "",
            bool(proj.get("expanded", False)),
            int(proj.get("sortOrder", proj.get("sort_order", 0)) or 0),
            _parse_time(proj.get("createdAt") or proj.get("created_at")),
            _parse_time(proj.get("updatedAt") or proj.get("updated_at")),
        )
    return True


async def sync_create_project(proj: dict) -> bool:
    """创建项目；ID 已存在时返回 False，且不覆盖原数据。"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute("""
            INSERT INTO chat_projects (id, name, icon, description, instructions, files, memory, expanded, sort_order)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
            ON CONFLICT (id) DO NOTHING
        """,
            str(proj.get("id", "")),
            proj.get("name", "新项目") or "新项目",
            proj.get("icon", "📁") or "📁",
            proj.get("description") or "",
            proj.get("instructions") or "",
            _to_json(proj.get("files") or []),
            proj.get("memory") or "",
            bool(proj.get("expanded", False)),
            int(proj.get("sortOrder", proj.get("sort_order", 0)) or 0),
        )
    return _rowcount_nonzero(result)


_PROJ_PATCH_COLS = [
    ("name",         ("name",),                   lambda v: v or "新项目"),
    ("icon",         ("icon",),                   lambda v: v or ""),
    ("description",  ("description",),            lambda v: v or ""),
    ("instructions", ("instructions",),           lambda v: v or ""),
    ("files",        ("files",),                  lambda v: _to_json(v if v else [])),
    ("memory",       ("memory",),                 lambda v: v or ""),
    ("expanded",     ("expanded",),               lambda v: bool(v)),
    ("sort_order",   ("sortOrder", "sort_order"), lambda v: int(v or 0)),
]


async def sync_patch_project(proj_id: str, fields: dict) -> str:
    """局部更新项目；返回 no_fields / not_found / ok。"""
    sets, values = [], []
    for col, aliases, convert in _PROJ_PATCH_COLS:
        key = next((key for key in aliases if key in fields), None)
        if key is None:
            continue
        values.append(convert(fields[key]))
        sets.append(f"{col} = ${len(values)}")
    if not sets:
        return "no_fields"
    values.append(proj_id)
    set_clause = ", ".join(sets) + ", updated_at = NOW()"
    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            f"UPDATE chat_projects SET {set_clause} WHERE id = ${len(values)}",
            *values,
        )
    return "ok" if _rowcount_nonzero(result) else "not_found"


async def sync_delete_project(proj_id: str):
    """删除项目"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM chat_projects WHERE id = $1", proj_id
        )
        return _rowcount_nonzero(result)


# ============================================================
# 云端同步 — 批量导入（首次迁移用）（v4.1）
# ============================================================

# W2-02：import 的受控拒绝码与安全摘要。
# 回执与日志只使用这里的固定文案，绝不回传数据库原始异常——异常文本常带列值片段。
_IMPORT_REJECT_SUMMARIES = {
    "invalid_item": "条目不是 JSON 对象",
    "missing_id": "缺少非空 id",
    "duplicate_id": "同批次内 id 重复",
    "invalid_messages": "messages 不是数组",
    "invalid_message_item": "messages 内含非对象元素",
    "duplicate_message_id": "同一对话内消息 id 重复",
    # W2-04：删除后不可复活——普通同步通道碰到已删对话一律拒绝，不是失败而是拒收。
    "deleted": "对话已删除",
    "message_deleted": "消息已删除",
    "turn_deleted": "消息所在轮次已删除",
    "sources_changed": "对话素材已变化",
}
_IMPORT_FAIL_CODE = "write_failed"
_IMPORT_FAIL_SUMMARY = "数据库写入失败"


def _import_entity_id(item: dict):
    """取实体 ID：只接受非空字符串或整数，其余（None/bool/dict/list）一律视为缺失。"""
    raw = item.get("id")
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):
        return ""
    return str(raw).strip()


def _explicit_message_ids(messages: list) -> list:
    """取消息数组里显式提供的非空 ID。缺 ID 的消息由写入期按下标合成，不参与重复判定。"""
    ids = []
    for msg in messages:
        raw = msg.get("id")
        if isinstance(raw, bool) or not isinstance(raw, (str, int)):
            continue
        text = str(raw).strip()
        if text:
            ids.append(text)
    return ids


def _precheck_import_batch(items: list, *, with_messages: bool) -> list:
    """整批两遍预检，返回与 items 一一对应的 [(entity_id, messages, reject_code), ...]。

    必须先扫完整批再定论：有效 ID 在同一数组出现多次时，**所有同 ID 副本一起拒绝**，
    该 ID 零写库。只拒后来者会让先到的那份静默胜出，与冻结合同冲突。

    冻结优先级：invalid_item → missing_id → duplicate_id → messages 检查。
    messages 为 None 表示 payload 没带 messages 键（只更新 metadata、保留旧消息）；
    messages 为 [] 表示客户端明确要求清空。二者语义不同，不得合并。
    reject_code 非空时该实体一律不写库。
    """
    # 第一遍：只定结构与 ID，不下重复结论
    staged = []
    for item in items:
        if not isinstance(item, dict):
            staged.append(("", "invalid_item"))
            continue
        entity_id = _import_entity_id(item)
        staged.append((entity_id, None if entity_id else "missing_id"))

    frequency: dict = {}
    for entity_id, code in staged:
        if code is None:
            frequency[entity_id] = frequency.get(entity_id, 0) + 1

    # 第二遍：按频次统一裁决，再检查 messages
    resolved = []
    for item, (entity_id, code) in zip(items, staged):
        if code is not None:
            resolved.append((entity_id, None, code))
            continue
        if frequency.get(entity_id, 0) > 1:
            resolved.append((entity_id, None, "duplicate_id"))
            continue
        messages = None
        if with_messages and "messages" in item:
            messages = item.get("messages")
            if not isinstance(messages, list):
                resolved.append((entity_id, None, "invalid_messages"))
                continue
            if any(not isinstance(m, dict) for m in messages):
                resolved.append((entity_id, None, "invalid_message_item"))
                continue
            explicit_ids = _explicit_message_ids(messages)
            if len(explicit_ids) != len(set(explicit_ids)):
                # 同一对话内显式消息 ID 撞车属于输入不合规，在写库前拒绝整条对话，
                # 不让它到主键约束处炸成服务器写入失败。
                resolved.append((entity_id, None, "duplicate_message_id"))
                continue
        resolved.append((entity_id, messages, None))
    return resolved


async def sync_import_all(conversations: list, projects: list):
    """一次性导入所有对话和项目（localStorage → 数据库）。

    W2-02：
      · 每个对话的「元数据 upsert + 消息替换」合并进同一事务（复用同一连接），
        任一步失败整体回滚，服务器绝不留下只有元数据的空壳对话；
      · 项目维持逐项独立原子写，单条失败不阻断其他实体；
      · 输入预检把畸形条目归入 rejected 并且完全不写库，与数据库执行失败
        （failed）分开记账，不再静默接受缺 id 的条目；重复的实体 ID 与
        对话内重复的显式消息 ID 都在写库前整体拒绝；
      · 计数与成功 ID 仅在实体事务提交后累加，回执可直接对账；
      · 回执保留既有兼容字段，并新增结构化三态回执（counts 与 rejected_details）。
    对账不变式：conversations == counts.conversations.success == len(imported_conversation_ids)，
                projects      == counts.projects.success      == len(imported_project_ids)。
    """
    counts = {
        "conversations": {"success": 0, "rejected": 0, "failed": 0},
        "projects": {"success": 0, "rejected": 0, "failed": 0},
        "messages": {"success": 0},
    }
    errors = []
    error_details = []
    rejected_details = []
    imported_conversation_ids = []
    imported_project_ids = []

    def record_reject(kind: str, entity_id: str, code: str) -> None:
        counts[f"{kind}s"]["rejected"] += 1
        rejected_details.append(
            {"type": kind, "id": entity_id, "code": code, "error": _IMPORT_REJECT_SUMMARIES[code]}
        )
        # 观测事件只含实体种类与拒绝码，不含 payload 也不含实体 ID
        print(f"event=sync_import_reject entity={kind} code={code} increment=1")

    def record_failure(kind: str, entity_id: str) -> None:
        counts[f"{kind}s"]["failed"] += 1
        errors.append(f"{'对话' if kind == 'conversation' else '项目'} {entity_id}: {_IMPORT_FAIL_SUMMARY}")
        error_details.append(
            {"type": kind, "id": entity_id, "code": _IMPORT_FAIL_CODE, "error": _IMPORT_FAIL_SUMMARY}
        )
        print(f"event=sync_import_failure entity={kind} code={_IMPORT_FAIL_CODE} increment=1")

    pool = await get_pool()

    # 导入项目（单条 upsert 自身原子；逐项记账，失败不牵连其他实体）
    for proj, (pid, _, reject) in zip(projects, _precheck_import_batch(projects, with_messages=False)):
        if reject:
            record_reject("project", pid, reject)
            continue
        # 复制后覆盖权威 ID：预检已把首尾空白清理掉，写库必须用同一个值，
        # 否则回执报清理后的 ID、主键却落成带空白的原值。
        proj_meta = dict(proj)
        proj_meta["id"] = pid
        try:
            await sync_upsert_project(proj_meta)
            counts["projects"]["success"] += 1
            imported_project_ids.append(pid)
        except Exception:
            record_failure("project", pid)

    # 导入对话 + 消息（每个对话一个事务：元数据与消息同生共死）
    for conv, (cid, messages, reject) in zip(conversations, _precheck_import_batch(conversations, with_messages=True)):
        if reject:
            record_reject("conversation", cid, reject)
            continue
        # 用字典推导而非 .pop()，避免修改调用方的原始数据
        conv_meta = {k: v for k, v in conv.items() if k != "messages"}
        conv_meta["id"] = cid
        try:
            skipped_messages = {"message_deleted": [], "turn_deleted": [], "sources_changed": []}
            async with pool.acquire() as conn:
                async with conn.transaction():
                    # G 永远先于 S；目标与这批换窗卡的来源会话一起去重排序取锁。
                    await _lock_global_shared(conn)
                    await _lock_sessions_exclusive(
                        conn, [cid, *_handoff_sources_in(messages)])
                    await _upsert_conversation_tx(conn, conv_meta)
                    # messages 缺失 → 只更新 metadata，保留既有消息；
                    # 显式 [] → 清空；非空数组 → 完整替换并删除差集。
                    if messages is not None:
                        # W2-04：已删 ID、已删轮次与过期压缩副本各自滤掉并点名，其余原子写入。
                        kept, skipped_messages = await _filter_stamped_messages_tx(
                            conn, cid, messages
                        )
                        await _replace_messages_tx(conn, cid, kept)
            dropped = sum(len(ids) for ids in skipped_messages.values())
            # 事务已提交，方才计数并进入成功 ID 数组
            counts["conversations"]["success"] += 1
            if messages is not None:
                counts["messages"]["success"] += len(messages) - dropped
            imported_conversation_ids.append(cid)
            for code, ids in skipped_messages.items():
                if not ids:
                    continue
                rejected_details.append({
                    "type": "message", "id": cid, "code": code,
                    "error": _IMPORT_REJECT_SUMMARIES[code],
                    "message_ids": ids,
                })
        except SessionDeletedError:
            # 删除后不可复活：整条对话拒收，同批其他实体继续。
            record_reject("conversation", cid, "deleted")
        except Exception:
            record_failure("conversation", cid)

    return {
        "conversations": counts["conversations"]["success"],
        "messages": counts["messages"]["success"],
        "projects": counts["projects"]["success"],
        "errors": errors,
        "imported_conversation_ids": imported_conversation_ids,
        "imported_project_ids": imported_project_ids,
        "error_details": error_details,
        "counts": counts,
        "rejected_details": rejected_details,
    }


# ============================================================
# 云端同步 — 辅助函数（v4.1）
# ============================================================

import json as _json
from datetime import datetime as _dt, timezone as _tz, timedelta as _td

def _to_json(val):
    """将值转为 JSON 字符串（用于 JSONB 列），None 原样返回"""
    if val is None:
        return None
    if isinstance(val, str):
        # 验证是否为合法 JSON，不合法则包装为 JSON 字符串
        try:
            _json.loads(val)
            return val  # 已经是合法 JSON 字符串
        except (ValueError, _json.JSONDecodeError):
            return _json.dumps(val, ensure_ascii=False)  # 包装为 JSON 字符串
    return _json.dumps(val, ensure_ascii=False)


# 东八区固定偏移（中国无夏令时，固定偏移即正确；slim 镜像无 tzdata，禁用 ZoneInfo）。
TZ_CST = _tz(_td(hours=8))


def _local_tz():
    """本系统 naive 时间的本地时区，当前恒为东八区。
    这是"用户可配置时区"功能的预留钩子（届时按用户配置返回时区），勿当作多余抽象删除。"""
    return TZ_CST


def _parse_time(val):
    """将前端的 ISO 时间字符串转为 datetime 对象。

    naive（无时区）时间在本系统语义统一为"用户墙上时钟（东八区）"：模型经 MCP 传入的
    裸时间即此类；前端导入串恒带 Z（JS toISOString）走 aware 分支、不受影响。
    naive 一律本地化到东八区再入库，避免 asyncpg 按 UTC 编码导致触发晚 8 小时。"""
    if val is None:
        return _dt.now(_tz.utc)
    if isinstance(val, _dt):
        # datetime 直传：naive 按东八区解释，aware 原样
        return val if val.tzinfo is not None else val.replace(tzinfo=_local_tz())
    try:
        # ISO 格式 "2026-03-28T10:30:00.000Z"
        parsed = _dt.fromisoformat(val.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return _dt.now(_tz.utc)
    # 字符串解析出的 naive 同样按东八区解释
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=_local_tz())


def _safe_int(val):
    try:
        if val is None or val == "":
            return None
        return int(val)
    except (TypeError, ValueError):
        return None


# ============================================================
# 提醒系统（v4.2）
# ============================================================

async def create_reminder(reminder: dict) -> dict:
    """创建一条提醒"""
    pool = await get_pool()
    r = reminder
    rid = r.get("id", f"rem-{_dt.now(_tz.utc).strftime('%Y%m%d%H%M%S')}-{os.urandom(3).hex()}")
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO reminders (id, title, notes, trigger_time, repeat_type, repeat_config, status, enabled)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            ON CONFLICT (id) DO UPDATE SET
                title = EXCLUDED.title, notes = EXCLUDED.notes,
                trigger_time = EXCLUDED.trigger_time, repeat_type = EXCLUDED.repeat_type,
                repeat_config = EXCLUDED.repeat_config, enabled = EXCLUDED.enabled,
                updated_at = NOW()
        """,
            rid,
            r.get("title", ""),
            r.get("notes", ""),
            _parse_time(r.get("trigger_time")),
            r.get("repeat_type", "once"),
            _to_json(r.get("repeat_config", {})),
            r.get("status", "pending"),
            r.get("enabled", True),
        )
    return {"id": rid, **r}


async def get_reminders(include_completed=False) -> list:
    """获取所有提醒（默认只返回 pending + enabled）"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        if include_completed:
            rows = await conn.fetch("SELECT * FROM reminders ORDER BY trigger_time ASC")
        else:
            rows = await conn.fetch(
                "SELECT * FROM reminders WHERE enabled = TRUE AND status = 'pending' ORDER BY trigger_time ASC"
            )
    result = []
    for row in rows:
        d = dict(row)
        # datetime → ISO string
        for k in ("trigger_time", "last_fired_at", "created_at", "updated_at"):
            if d.get(k) and isinstance(d[k], _dt):
                d[k] = d[k].isoformat()
        # JSONB → dict
        if isinstance(d.get("repeat_config"), str):
            try:
                d["repeat_config"] = _json.loads(d["repeat_config"])
            except Exception:
                d["repeat_config"] = {}
        result.append(d)
    return result


async def update_reminder(rid: str, updates: dict) -> bool:
    """更新提醒的指定字段"""
    pool = await get_pool()
    allowed = {"title", "notes", "trigger_time", "repeat_type", "repeat_config", "status", "enabled", "last_fired_at"}
    sets = []
    vals = []
    idx = 1
    for k, v in updates.items():
        if k not in allowed:
            continue
        if k == "trigger_time" or k == "last_fired_at":
            v = _parse_time(v)
        elif k == "repeat_config":
            v = _to_json(v)
        sets.append(f"{k} = ${idx}")
        vals.append(v)
        idx += 1
    if not sets:
        return False
    sets.append(f"updated_at = ${idx}")
    vals.append(_dt.now(_tz.utc))
    idx += 1
    vals.append(rid)
    sql = f"UPDATE reminders SET {', '.join(sets)} WHERE id = ${idx}"
    async with pool.acquire() as conn:
        result = await conn.execute(sql, *vals)
    return "UPDATE 1" in result


async def delete_reminder(rid: str) -> bool:
    """删除一条提醒"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute("DELETE FROM reminders WHERE id = $1", rid)
    return "DELETE 1" in result


async def get_due_reminders() -> list:
    """获取所有到期但还没触发的提醒"""
    pool = await get_pool()
    now = _dt.now(_tz.utc)
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM reminders WHERE enabled = TRUE AND status = 'pending' AND trigger_time <= $1 ORDER BY trigger_time ASC",
            now,
        )
    result = []
    for row in rows:
        d = dict(row)
        for k in ("trigger_time", "last_fired_at", "created_at", "updated_at"):
            if d.get(k) and isinstance(d[k], _dt):
                d[k] = d[k].isoformat()
        if isinstance(d.get("repeat_config"), str):
            try:
                d["repeat_config"] = _json.loads(d["repeat_config"])
            except Exception:
                d["repeat_config"] = {}
        result.append(d)
    return result


async def fire_reminder(rid: str, repeat_type: str, repeat_config: dict = None) -> bool:
    """
    触发一条提醒：
    - 一次性(once)：标记为 completed
    - 循环(daily/weekly/custom)：计算下一次触发时间，保持 pending
    """
    pool = await get_pool()
    now = _dt.now(_tz.utc)
    async with pool.acquire() as conn:
        if repeat_type == "once":
            await conn.execute(
                "UPDATE reminders SET status = 'completed', last_fired_at = $1, updated_at = $1 WHERE id = $2",
                now, rid,
            )
        else:
            # 计算下一次触发时间
            row = await conn.fetchrow("SELECT trigger_time FROM reminders WHERE id = $1", rid)
            if not row:
                return False
            current = row["trigger_time"]
            from datetime import timedelta
            if repeat_type == "daily":
                next_time = current + timedelta(days=1)
                # 如果算出来的下次时间还是过去的，跳到最近的将来时间
                while next_time <= now:
                    next_time += timedelta(days=1)
            elif repeat_type == "weekly":
                next_time = current + timedelta(weeks=1)
                while next_time <= now:
                    next_time += timedelta(weeks=1)
            elif repeat_type == "hourly":
                hours = max(1, int((repeat_config or {}).get("hours", 1) or 1))
                next_time = current + timedelta(hours=hours)
                while next_time <= now:
                    next_time += timedelta(hours=hours)
            else:
                # 未知循环类型，当一次性处理
                await conn.execute(
                    "UPDATE reminders SET status = 'completed', last_fired_at = $1, updated_at = $1 WHERE id = $2",
                    now, rid,
                )
                return True
            await conn.execute(
                "UPDATE reminders SET trigger_time = $1, last_fired_at = $2, updated_at = $2 WHERE id = $3",
                next_time, now, rid,
            )
    return True


# ============================================================
# 日历记忆页面 CRUD
# ============================================================

async def save_calendar_page(date_str: str, page_type: str, sections: list, diary: str = "",
                              keywords: list = None, model_used: str = "", summary: str = "", digest: str = "",
                              title: str = ""):
    """保存或更新日历页面（upsert），v5.4 summary / v5.5 digest / v6.0 title"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        return await _save_calendar_page_tx(
            conn, date_str, page_type, sections, diary=diary, keywords=keywords,
            model_used=model_used, summary=summary, digest=digest, title=title,
        )


async def _save_calendar_page_tx(conn, date_str: str, page_type: str, sections: list,
                                 diary: str = "", keywords: list = None, model_used: str = "",
                                 summary: str = "", digest: str = "", title: str = ""):
    """在调用方的事务里 upsert 一张日历页；conn-aware，不自取连接、不外呼。"""
    from datetime import date as date_cls
    from calendar_periods import validate_calendar_period_identity
    validate_calendar_period_identity(date_str, page_type)
    d = date_cls.fromisoformat(date_str)
    kw = json.dumps(keywords or [], ensure_ascii=False)
    sec = json.dumps(sections, ensure_ascii=False)
    row = await conn.fetchrow("""
        INSERT INTO calendar_pages (date, type, sections, diary, keywords, model_used, summary, digest, title, updated_at)
        VALUES ($1, $2, $3::jsonb, $4, $5::jsonb, $6, $7, $8, $9, NOW())
        ON CONFLICT (date, type) DO UPDATE SET
            created_at = NOW(),
            sections = EXCLUDED.sections,
            diary = EXCLUDED.diary,
            keywords = EXCLUDED.keywords,
            model_used = EXCLUDED.model_used,
            summary = EXCLUDED.summary,
            digest = EXCLUDED.digest,
            title = EXCLUDED.title,
            updated_at = NOW()
        RETURNING id
    """, d, page_type, sec, diary, kw, model_used, summary, digest, title)
    return row["id"] if row else None


async def save_calendar_page_if_sources_unchanged(snapshot: dict, *, date_str: str, page_type: str,
                                                  sections: list, diary: str = "",
                                                  keywords: list = None, model_used: str = "",
                                                  summary: str = "", digest: str = "",
                                                  title: str = ""):
    """日页面成品落库前，在同一把锁下确认素材没变；返回 `(状态, page_id)`。

    生成一张日页面要调一次模型、耗几十秒，这中间用户完全可能把当天某段对话删掉。
    成品是原文的浓缩副本，素材变了就不能再落——落下去等于把删掉的话又写回库里。
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            return await save_if_sources_unchanged(
                conn, snapshot,
                lambda c: _save_calendar_page_tx(
                    c, date_str, page_type, sections, diary=diary, keywords=keywords,
                    model_used=model_used, summary=summary, digest=digest, title=title,
                ),
            )


async def update_calendar_page_user_edit(date_str: str, page_type: str, diary: str = "", title: str = ""):
    """用户手动编辑日历页：只写 diary / title，保留 AI 生成的 sections / keywords / summary / digest / model_used。

    页面已存在 → 仅改 diary/title/updated_at，其余字段一律不动（避免"改个错别字就清空整页 AI 内容、
    导致该日退出记忆注入"的老 bug）；页面不存在 → 新建，此时无 AI 内容可保留，sections 等为空是合理的，
    model_used 记为 user_edit。返回页面 id。
    """
    from datetime import date as date_cls
    from calendar_periods import validate_calendar_period_identity
    validate_calendar_period_identity(date_str, page_type)
    pool = await get_pool()
    d = date_cls.fromisoformat(date_str)
    empty_json = json.dumps([], ensure_ascii=False)
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            INSERT INTO calendar_pages (date, type, sections, diary, keywords, model_used, summary, digest, title, updated_at)
            VALUES ($1, $2, $3::jsonb, $4, $3::jsonb, 'user_edit', '', '', $5, NOW())
            ON CONFLICT (date, type) DO UPDATE SET
                diary = EXCLUDED.diary,
                title = EXCLUDED.title,
                updated_at = NOW()
            RETURNING id
        """, d, page_type, empty_json, diary, title)
    return row["id"] if row else None


def _calendar_row_to_dict(row) -> dict:
    """把 calendar_pages 行转为 dict，并就地解析 JSONB 列（sections / keywords）为 Python 对象。

    连接池未注册全局 jsonb codec（有意为之：本文件多处已手动 json.loads，注册全局 codec
    会让那些地方对已解析对象二次解析而崩，详见 KNOWN_ISSUES）。因此在读取出口统一解析，
    消费方（dream / daily_digest / main）拿到的 sections/keywords 直接就是 list，
    无需再做 isinstance 字符串判断（此前它们恒为字符串，正文被静默丢弃）。
    """
    d = dict(row)
    if "sections" in d:
        d["sections"] = _jsonb_to_python(d.get("sections"), [])
    if "keywords" in d:
        d["keywords"] = _jsonb_to_python(d.get("keywords"), [])
    return d


async def get_calendar_page(date_str: str, page_type: str = "day"):
    """读取指定日期的日历页面"""
    from datetime import date as date_cls
    pool = await get_pool()
    d = date_cls.fromisoformat(date_str)
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM calendar_pages WHERE date = $1 AND type = $2", d, page_type
        )
    if not row:
        return None
    return _calendar_row_to_dict(row)


async def get_latest_day_page():
    """读取最近一张 day 日历页（供画像更新用）。sections/keywords 已解析为 Python 对象。

    收拢 daily_digest.update_user_profile 原先的内联 SQL，使 JSONB 解析统一在 DB 出口完成。
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT * FROM calendar_pages
            WHERE type = 'day'
            ORDER BY date DESC LIMIT 1
        """)
    if not row:
        return None
    return _calendar_row_to_dict(row)


async def get_calendar_range(start: str, end: str, page_type: str = None):
    """读取一段时间的日历页面"""
    from datetime import date as date_cls
    pool = await get_pool()
    s = date_cls.fromisoformat(start)
    e = date_cls.fromisoformat(end)
    async with pool.acquire() as conn:
        if page_type:
            rows = await conn.fetch(
                "SELECT * FROM calendar_pages WHERE date >= $1 AND date <= $2 AND type = $3 ORDER BY date ASC",
                s, e, page_type
            )
        else:
            rows = await conn.fetch(
                "SELECT * FROM calendar_pages WHERE date >= $1 AND date <= $2 ORDER BY date ASC, type ASC",
                s, e
            )
    return [_calendar_row_to_dict(r) for r in rows]


async def delete_calendar_page(date_str: str, page_type: str = "day"):
    """删除指定日期的日历页面（同时删除关联评论）"""
    from datetime import date as date_cls
    pool = await get_pool()
    d = date_cls.fromisoformat(date_str)
    async with pool.acquire() as conn:
        async with conn.transaction():
            # 页面与关联评论必须同成同败。评论自身的回复树继续由
            # comments.parent_id ON DELETE CASCADE 清理。
            row = await conn.fetchrow(
                "SELECT id FROM calendar_pages WHERE date = $1 AND type = $2", d, page_type
            )
            if row:
                await conn.execute(
                    "DELETE FROM comments WHERE target_type = 'calendar_page' AND target_id = $1", row['id']
                )
            result = await conn.execute(
                "DELETE FROM calendar_pages WHERE date = $1 AND type = $2", d, page_type
            )
    return _rowcount_nonzero(result)


async def get_calendar_for_injection(lookback_days: int = 365):
    """
    v5.5 俄罗斯套娃式日历层级注入：
    查询最近 N 天内所有日历页面，返回按层级去重后的条目列表。
    已被更高层级覆盖的条目不返回。
    返回 [{type, date, label, digest, summary, keywords}, ...]
    """
    from datetime import date as date_cls, timedelta
    import calendar as cal_mod
    pool = await get_pool()
    today = datetime.now(TZ_CST).date()
    start = today - timedelta(days=lookback_days)

    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT date, type, digest, summary, keywords, created_at
            FROM calendar_pages
            WHERE date >= $1
            ORDER BY date ASC
        """, start)

    if not rows:
        return []

    from calendar_periods import is_calendar_period_identity_valid
    pages = [
        page for page in (_calendar_row_to_dict(r) for r in rows)
        if page.get("type") == "day"
        or is_calendar_period_identity_valid(
            page.get("date"), page.get("type"), today=today,
            created_at=page.get("created_at"),
        )
    ]

    # 按类型分组
    by_type = {}
    for p in pages:
        t = p["type"]
        if t not in by_type:
            by_type[t] = []
        by_type[t].append(p)

    day_dates = {p["date"] for p in by_type.get("day", [])}

    def has_source_day(range_start, range_end):
        return any(range_start <= d <= range_end for d in day_dates)

    # 计算每个高层级页面覆盖的日期范围
    covered_dates = set()

    # 层级优先级：year > quarter > month > week > day
    result = []

    # 年总结：覆盖该年所有日期
    for p in by_type.get("year", []):
        year = p["date"].year
        yr_start = date_cls(year, 1, 1)
        yr_end = date_cls(year, 12, 31)
        for d_offset in range((yr_end - yr_start).days + 1):
            covered_dates.add(yr_start + timedelta(days=d_offset))
        if has_source_day(yr_start, yr_end):
            result.append({**p, "label": f"{year}年总结"})

    # 季度总结：覆盖该季度（date 字段存的是季度首日）
    for p in by_type.get("quarter", []):
        q_start = p["date"]
        q_end_month = q_start.month + 2
        q_end_year = q_start.year
        if q_end_month > 12:
            q_end_month -= 12
            q_end_year += 1
        q_end_day = cal_mod.monthrange(q_end_year, q_end_month)[1]
        q_end = date_cls(q_end_year, q_end_month, q_end_day)
        is_covered_by_higher = q_start in covered_dates
        for d_offset in range((q_end - q_start).days + 1):
            d = q_start + timedelta(days=d_offset)
            if d not in covered_dates:
                covered_dates.add(d)
        q_num = (q_start.month - 1) // 3 + 1
        if not is_covered_by_higher and has_source_day(q_start, q_end):
            result.append({**p, "label": f"{q_start.year}年Q{q_num}总结"})

    # 月总结：覆盖该月（date 字段存的是月首日）
    for p in by_type.get("month", []):
        m_start = p["date"]
        m_end_day = cal_mod.monthrange(m_start.year, m_start.month)[1]
        m_end = date_cls(m_start.year, m_start.month, m_end_day)
        is_covered_by_higher = m_start in covered_dates
        for d_offset in range((m_end - m_start).days + 1):
            d = m_start + timedelta(days=d_offset)
            if d not in covered_dates:
                covered_dates.add(d)
        if not is_covered_by_higher and has_source_day(m_start, m_end):
            result.append({**p, "label": f"{m_start.year}年{m_start.month}月总结"})

    # 周总结：覆盖周一~周日（date 字段存的是周一）
    # 自然周与自然月不嵌套，与月/季/年的重叠按三态处理：
    #   七天全未被高层覆盖 → 整周入选并认领七天；
    #   七天全被覆盖 → 跳过整周（高层总结已包含），天数计入 week_covered_dates；
    #   部分覆盖（跨月周撞上月/季/年总结）→ 跳过整周且不认领任何日子——
    #   否则未被高层覆盖的那几天会被这张不注入的周"占位"，
    #   等它们离开最近几天窗口后日页面也不再入选，形成记忆空洞。
    week_covered_dates = set()  # 单独追踪周总结覆盖的日期
    for p in by_type.get("week", []):
        w_start = p["date"]
        w_end = w_start + timedelta(days=6)
        week_days = [w_start + timedelta(days=i) for i in range(7)]
        covered_count = sum(1 for d in week_days if d in covered_dates)
        if covered_count == 7:
            week_covered_dates.update(week_days)
            continue
        if covered_count > 0:
            continue
        covered_dates.update(week_days)
        week_covered_dates.update(week_days)
        if has_source_day(w_start, w_end):
            result.append({**p, "label": f"{w_start.strftime('%m/%d')}-{w_end.strftime('%m/%d')}周总结"})

    # ── 日页面三级注入（v6.1）──
    #
    # 最近 3 天（DETAIL_DAYS）：永远注入 digest（完整版），即使被覆盖也注入
    # 4~7 天前（SUMMARY_DAYS）：
    #   - 被周总结覆盖 → 不注入（周总结够用）
    #   - 没有被覆盖 → 注入 summary（短版）
    #   - 被月/季/年覆盖但没有周总结 → 回退补偿，注入 summary（短版）
    # 7 天以前：正常去重（只在没被任何层级覆盖时注入）
    
    DETAIL_DAYS = 3   # 最近 N 天永远注入详细日页面
    SUMMARY_DAYS = 7  # 最近 N 天没有周总结时注入概要版

    detail_start = today - timedelta(days=DETAIL_DAYS)
    summary_start = today - timedelta(days=SUMMARY_DAYS)

    for p in by_type.get("day", []):
        d = p["date"]

        if d >= detail_start:
            # 最近 3 天：永远注入完整 digest
            result.append({**p, "label": f"{d.strftime('%m/%d')}"})

        elif d >= summary_start:
            # 4~7 天前
            if d in week_covered_dates:
                # 有周总结覆盖，不注入（周总结够了）
                pass
            else:
                # 没有周总结覆盖 → 注入 summary 短版（去掉 digest 让注入端自动 fallback）
                entry = {**p, "label": f"{d.strftime('%m/%d')}（概要）"}
                entry["digest"] = None  # 清掉 digest，main.py 会 fallback 到 summary
                result.append(entry)

        else:
            # 7 天以前：正常去重
            if d not in covered_dates:
                result.append({**p, "label": f"{d.strftime('%m/%d')}"})

    # 按日期排序
    result.sort(key=lambda x: x["date"])

    return result


async def get_invalid_calendar_period_pages():
    """只读诊断存量非法总结页；不重锚、不改写、不删除。"""
    from calendar_periods import calendar_period_invalid_reason

    pool = await get_pool()
    today = datetime.now(TZ_CST).date()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id, date, type, title, created_at, updated_at
            FROM calendar_pages
            WHERE type <> 'day'
            ORDER BY date ASC, type ASC
        """)

    invalid = []
    for row in rows:
        item = dict(row)
        reason = calendar_period_invalid_reason(
            item.get("date"), item.get("type"), today=today,
            created_at=item.get("created_at"),
        )
        if not reason:
            continue
        item["date"] = str(item.get("date"))
        if item.get("created_at"):
            item["created_at"] = item["created_at"].isoformat()
        if item.get("updated_at"):
            item["updated_at"] = item["updated_at"].isoformat()
        item["reason"] = reason
        invalid.append(item)
    return invalid


async def get_chat_messages_for_date(date_str: str):
    """读取指定日期的所有聊天消息（用于生成日页面，排除项目对话）。

    与 `get_recent_conversation` 同规矩：正文、来源会话的 `source_rev` 与全局
    `reset_generation` 出自同一条 SELECT 的同一快照，不留「旧正文 + 新版本」的窗口。
    """
    from datetime import date as date_cls
    pool = await get_pool()
    d = date_cls.fromisoformat(date_str)
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT m.role, m.content, m.time, m.conversation_id,
                   COALESCE(r.rev, 0) AS source_rev,
                   (SELECT reset_generation FROM deletion_epoch WHERE id = 1) AS reset_generation
            FROM chat_messages m
            JOIN chat_conversations c ON m.conversation_id = c.id
            LEFT JOIN session_source_rev r ON r.session_id = m.conversation_id
            WHERE (m.time AT TIME ZONE 'Asia/Shanghai')::date = $1
              AND m.role IN ('user', 'assistant')
              AND m.content != ''
              AND c.project_id IS NULL
            ORDER BY m.time ASC
        """, d)
    return [dict(r) for r in rows]


async def snapshot_chat_messages_for_date(date_str: str) -> dict:
    """把某一天的聊天原文读成不可变素材快照（日页面生成用）。"""
    return await _build_source_snapshot(
        await get_chat_messages_for_date(date_str), session_key="conversation_id"
    )


# ============================================================
# 评论 CRUD
# ============================================================

async def create_comment(target_type: str, target_id: int, content: str,
                          author: str = "user", parent_id: int = None):
    """创建评论"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            INSERT INTO comments (target_type, target_id, parent_id, author, content)
            VALUES ($1, $2, $3, $4, $5)
            RETURNING *
        """, target_type, target_id, parent_id, author, content)
    return dict(row) if row else None


async def get_comments(target_type: str, target_id: int):
    """读取某个内容的所有评论（含嵌套）"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT * FROM comments
            WHERE target_type = $1 AND target_id = $2
            ORDER BY created_at ASC
        """, target_type, target_id)
    return [dict(r) for r in rows]


async def delete_comment(comment_id: int):
    """删除评论"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute("DELETE FROM comments WHERE id = $1", comment_id)
    return "DELETE 1" in result


# ============================================================
# Dream 记忆场景 CRUD
# ============================================================

def _jsonb_to_python(value, fallback):
    if value is None:
        return fallback
    if isinstance(value, str):
        try:
            return json.loads(value)
        except Exception:
            return fallback
    return value


def build_scene_embedding_text(title: str, atomic_facts) -> str:
    """Build the stable text used for scene embeddings."""
    facts = _jsonb_to_python(atomic_facts, [])
    if isinstance(facts, list):
        fact_text = " ".join(
            item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
            for item in facts
            if item is not None
        )
    elif isinstance(facts, str):
        fact_text = facts
    else:
        fact_text = json.dumps(facts, ensure_ascii=False) if facts else ""
    return f"{title or ''} {fact_text}".strip()


async def _get_scene_embedding_json(title: str, atomic_facts, scene_label: str = ""):
    text = build_scene_embedding_text(title, atomic_facts)
    try:
        result = await get_embedding(text) if text else None
        return embedding_db_payload(result, text)
    except Exception as e:
        safe_log('scene_embedding_failed', e)
        return (None,) * 5


async def create_mem_scene(title: str, narrative: str, atomic_facts: list = None,
                            foresight: list = None, related_memory_ids: list = None,
                            dream_id: int = None):
    """创建记忆场景"""
    pool = await get_pool()
    af = json.dumps(atomic_facts or [], ensure_ascii=False)
    fs = json.dumps(foresight or [], ensure_ascii=False)
    rm = json.dumps(related_memory_ids or [], ensure_ascii=False)
    embedding_payload = await _get_scene_embedding_json(title, atomic_facts, f"scene:{title or 'untitled'}")
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            INSERT INTO mem_scenes (title, narrative, atomic_facts, foresight, related_memory_ids, created_by_dream_id, embedding, embedding_profile, embedding_model, embedding_dim, embedding_source_hash)
            VALUES ($1, $2, $3::jsonb, $4::jsonb, $5::jsonb, $6, $7::jsonb, $8, $9, $10, $11)
            RETURNING id
        """, title, narrative, af, fs, rm, dream_id, *embedding_payload)
    return row["id"] if row else None


async def update_mem_scene(scene_id: int, **kwargs):
    """更新记忆场景"""
    pool = await get_pool()
    refresh_embedding = any(key in kwargs for key in ("title", "atomic_facts"))
    embedding_payload = None
    if refresh_embedding:
        async with pool.acquire() as conn:
            current = await conn.fetchrow(
                "SELECT title, atomic_facts FROM mem_scenes WHERE id = $1",
                scene_id,
            )
        if not current:
            return False
        effective_title = kwargs.get("title", current["title"])
        effective_facts = kwargs.get("atomic_facts", current["atomic_facts"])
        embedding_payload = await _get_scene_embedding_json(effective_title, effective_facts, f"scene:{scene_id}")
    sets = []
    vals = []
    idx = 1
    for key, val in kwargs.items():
        if key in ("title", "narrative", "status"):
            sets.append(f"{key} = ${idx}")
            vals.append(val)
            idx += 1
        elif key in ("atomic_facts", "foresight", "related_memory_ids"):
            sets.append(f"{key} = ${idx}::jsonb")
            vals.append(json.dumps(val, ensure_ascii=False))
            idx += 1
    if refresh_embedding:
        for column, value in zip(('embedding','embedding_profile','embedding_model','embedding_dim','embedding_source_hash'), embedding_payload):
            cast = '::jsonb' if column == 'embedding' else ''
            sets.append(f'{column} = ${idx}{cast}')
            vals.append(value)
            idx += 1
    if not sets:
        return False
    sets.append(f"updated_at = NOW()")
    vals.append(scene_id)
    sql = f"UPDATE mem_scenes SET {', '.join(sets)} WHERE id = ${idx}"
    async with pool.acquire() as conn:
        await conn.execute(sql, *vals)
    return True


async def get_active_scenes():
    """获取所有活跃的记忆场景"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM mem_scenes WHERE status = 'active' ORDER BY updated_at DESC"
        )
    return [dict(r) for r in rows]


async def search_scenes(query_embedding: EmbeddingResult, limit: int = 2, min_sim: float = 0.5) -> list:
    """Search active scenes by embedding similarity for Dream scene injection."""
    if not isinstance(query_embedding, EmbeddingResult):
        return []

    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id, title, atomic_facts, foresight, embedding, embedding_profile, embedding_dim, embedding_source_hash
            FROM mem_scenes
            WHERE status = 'active'
              AND embedding IS NOT NULL AND embedding_profile = $1
        """, query_embedding.profile)

    matches = []
    for row in rows:
        r = dict(row)
        emb = _jsonb_to_python(r.get("embedding"), None)
        kind = classify_embedding_row(emb,r['embedding_profile'],r['embedding_dim'],r['embedding_source_hash'],query_embedding.profile,build_scene_embedding_text(r['title'],r['atomic_facts']))
        if kind != 'current':
            print(f'event=embedding_skipped table=mem_scenes kind={kind}')
            continue
        try:
            sim = cosine_similarity(query_embedding.vector, emb)
        except Exception:
            continue
        if sim is None or sim < min_sim:
            continue
        matches.append({
            "id": r["id"],
            "title": r.get("title", ""),
            "atomic_facts": _jsonb_to_python(r.get("atomic_facts"), []),
            "foresight": _jsonb_to_python(r.get("foresight"), []),
            "similarity": sim,
        })

    matches.sort(key=lambda item: item["similarity"], reverse=True)
    return matches[:max(0, limit)]


async def get_unprocessed_memories():
    """获取未被 Dream 处理过的全局普通碎片（排除项目与永久记忆）。"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id, title, content, importance, category_id, created_at,
                   COALESCE(resolution, 1.0) as resolution
            FROM memories
            WHERE dream_processed_at IS NULL
              AND memory_type IN ('fragment', 'daily_digest')
              AND COALESCE(is_permanent, false) = FALSE
              AND (valid_until IS NULL OR valid_until > NOW())
              AND project_id IS NULL
            ORDER BY created_at ASC
        """)
    return [dict(r) for r in rows]


async def get_aging_memories(min_age_days: int = 5, limit: int = 20, cooldown_days: int = 21):
    """
    获取适合软化的老碎片（v5.9）
    
    条件：
    - 已经被 Dream 处理过（不是新碎片）
    - 未锁定
    - 仍然活着
    - resolution > 0.3（还有软化空间）
    - 创建超过 min_age_days 天
    - importance < 8（高重要性的不主动软化）
    - 距离上次软化超过 cooldown_days 天
    
    按创建时间从老到新排序（最老的优先考虑软化）
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id, title, content, importance, created_at,
                   COALESCE(resolution, 1.0) as resolution,
                   COALESCE(access_count, 0) as access_count,
                   COALESCE(emotional_weight, 0) as emotional_weight
            FROM memories
            WHERE dream_processed_at IS NOT NULL
              AND COALESCE(is_permanent, false) = FALSE
              AND COALESCE(memory_type, 'fragment') IN ('fragment', 'daily_digest')
              AND (valid_until IS NULL OR valid_until > NOW())
              AND COALESCE(resolution, 1.0) > 0.3
              AND importance < 8
              AND project_id IS NULL
              AND created_at < NOW() - $1 * INTERVAL '1 day'
              AND (
                    softened_at IS NULL
                 OR softened_at < NOW() - $3 * INTERVAL '1 day'
              )
            ORDER BY created_at ASC
            LIMIT $2
        """, min_age_days, limit, cooldown_days)
    return [dict(r) for r in rows]


async def get_permanent_memories(project_id: str = None):
    """获取长期设定记忆。

    project_id:
      - None（默认，全局对话）→ 只返回全局锁定记忆（project_id IS NULL）
      - 传入值（项目对话）→ 返回全局锁定 + 该项目锁定（IS NULL OR = project_id）

    这样既不会让项目锁定记忆泄漏到全局对话（这是 PR #10 的原始意图），
    也不会让项目对话拿不到自己项目锁定的设定（Codex 反馈的回归 bug）。
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, title, content FROM memories
            WHERE is_permanent = TRUE
              AND (valid_until IS NULL OR valid_until > NOW())
              AND (project_id IS NULL OR project_id = $1)
            ORDER BY created_at ASC
            """,
            project_id,
        )
    return [dict(r) for r in rows]


async def mark_memories_dreamed(memory_ids: list):
    """标记碎片已被Dream处理"""
    if not memory_ids:
        return
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("""
            UPDATE memories SET dream_processed_at = NOW()
            WHERE id = ANY($1::int[])
        """, memory_ids)


async def soft_delete_memories(memory_ids: list):
    """软删除记忆（标记为deleted，不真正删除）"""
    if not memory_ids:
        return
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("""
            UPDATE memories SET memory_type = 'dream_deleted'
            WHERE id = ANY($1::int[])
        """, memory_ids)


async def promote_memory(memory_id: int) -> bool:
    """升格全局碎片；不改用户锁，返回是否实际更新。"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "UPDATE memories SET is_permanent = TRUE, lock_source = 'dream' "
            "WHERE id = $1 AND project_id IS NULL AND lock_source IS DISTINCT FROM 'user' "
            "RETURNING id", memory_id
        )
    return row is not None


# ============================================================
# Dream 日志 CRUD
# ============================================================

async def create_dream_log(trigger_type: str = "manual", model: str = ""):
    """创建Dream执行记录，返回ID"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            INSERT INTO dream_logs (trigger_type, model_used)
            VALUES ($1, $2)
            RETURNING id
        """, trigger_type, model)
    return row["id"] if row else None


async def update_dream_log(dream_id: int, **kwargs):
    """更新Dream执行记录"""
    pool = await get_pool()
    sets = []
    vals = []
    idx = 1
    for key, val in kwargs.items():
        if key == "structured_result":
            sets.append(f"{key} = ${idx}::jsonb")
            vals.append(json.dumps(val, ensure_ascii=False) if isinstance(val, (dict, list)) else val)
        else:
            sets.append(f"{key} = ${idx}")
            vals.append(val)
        idx += 1
    if not sets:
        return
    vals.append(dream_id)
    sql = f"UPDATE dream_logs SET {', '.join(sets)} WHERE id = ${idx} AND NOT deleted"
    async with pool.acquire() as conn:
        await conn.execute(sql, *vals)


async def get_dream_status():
    """获取当前Dream状态"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        # 只认 4 小时内的 running 状态，超时视为崩溃
        running = await conn.fetchrow(
            "SELECT * FROM dream_logs WHERE status = 'running' AND NOT deleted AND started_at > NOW() - INTERVAL '4 hours' ORDER BY started_at DESC LIMIT 1"
        )
        # 自动清理超时的 running 记录
        await conn.execute("""
            UPDATE dream_logs SET status = 'error', finished_at = NOW(),
                dream_narrative = COALESCE(dream_narrative, '') || '\n[超时自动标记为失败]'
            WHERE status = 'running' AND NOT deleted AND started_at <= NOW() - INTERVAL '4 hours'
        """)
        last = await conn.fetchrow(
            "SELECT * FROM dream_logs WHERE status IN ('completed', 'interrupted') AND NOT deleted ORDER BY started_at DESC LIMIT 1"
        )
    return {
        "is_running": running is not None,
        "current": dict(running) if running else None,
        "last_completed": dict(last) if last else None,
    }


async def get_dream_history(limit: int = 10):
    """获取Dream执行历史"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM dream_logs WHERE NOT deleted ORDER BY started_at DESC LIMIT $1", limit
        )
    return [dict(r) for r in rows]


# ============================================================
# 记忆热度报告（v5.2）
# ============================================================

async def get_memory_heat_report(limit: int = 50):
    """
    获取记忆热度报告 — 按热度排序，显示每条记忆的热度和召回数据
    用于 /debug/memory-heat 接口
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id, COALESCE(title, '') as title, content, importance,
                   COALESCE(emotional_weight, 0) as emotional_weight,
                   COALESCE(access_count, 0) as access_count,
                   COALESCE(access_query_hashes, '[]'::jsonb) as access_query_hashes,
                   COALESCE(is_permanent, false) as is_permanent,
                   COALESCE(memory_type, 'fragment') as memory_type,
                   created_at, last_accessed, valid_until
            FROM memories
            WHERE COALESCE(memory_type, 'fragment') NOT IN ('digested', 'dream_deleted')
            ORDER BY created_at DESC
            LIMIT $1
        """, limit)
    
    results = []
    heat_params = await get_heat_params()
    for row in rows:
        heat = calculate_heat(row, heat_params)
        query_hashes = row.get("access_query_hashes") or []
        if isinstance(query_hashes, str):
            try:
                query_hashes = json.loads(query_hashes)
            except Exception:
                query_hashes = []
        
        results.append({
            "id": row["id"],
            "title": row["title"],
            "content": row["content"][:100] + ("..." if len(row["content"]) > 100 else ""),
            "importance": row["importance"],
            "emotional_weight": row["emotional_weight"],
            "access_count": row["access_count"],
            "query_diversity": len(set(query_hashes)),
            "is_permanent": row["is_permanent"],
            "memory_type": row["memory_type"],
            "heat": round(heat, 4),
            "heat_level": "🔥高" if heat > heat_params["threshold_high"] else ("🌡中" if heat > heat_params["threshold_medium"] else "🧊低"),
            "created_at": str(row["created_at"]),
            "last_accessed": str(row["last_accessed"]) if row["last_accessed"] else None,
            "valid_until": str(row["valid_until"]) if row["valid_until"] else None,
        })
    
    # 按热度排序
    results.sort(key=lambda x: x["heat"], reverse=True)
    return results


# ============================================================
# v5.3：时间有效期 + 矛盾检测
# ============================================================

async def invalidate_memory(memory_id: int, reason: str = ""):
    """
    标记记忆失效（设置 valid_until = NOW()）
    不删除数据，仅标记——搜索时会自动过滤，Dream 查历史仍可见
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        return await _invalidate_memory_tx(conn, memory_id, reason)


async def _invalidate_memory_tx(conn, memory_id: int, reason: str = "") -> bool:
    """在调用方的事务里标记一条记忆失效；conn-aware，不自取连接、不外呼。"""
    result = await conn.execute(
        "UPDATE memories SET valid_until = NOW() WHERE id = $1 AND (valid_until IS NULL OR valid_until > NOW())",
        memory_id,
    )
    reason_tag = f" | {reason}" if reason else ""
    ok = result == "UPDATE 1"
    if ok:
        print(f"⏰ 记忆 #{memory_id} 已标记失效{reason_tag}")
    else:
        print(f"⚠️ 记忆 #{memory_id} 标记失效未命中（已失效或不存在）{reason_tag}")
    return ok


async def create_memory_edge(from_id: int, from_type: str, to_id: int, to_type: str, edge_type: str, reason: str = "", created_by: str = "system", validate_ids: bool = False):
    """
    创建记忆关系边（通用辅助函数）
    - 同一对 (from_id, to_id, edge_type) 不重复创建
    - validate_ids=True 时校验 ID 是否存在（Dream 调用时开启）
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        return await _create_memory_edge_tx(
            conn, from_id, from_type, to_id, to_type, edge_type,
            reason=reason, created_by=created_by, validate_ids=validate_ids,
        )


async def _create_memory_edge_tx(conn, from_id: int, from_type: str, to_id: int, to_type: str,
                                 edge_type: str, reason: str = "", created_by: str = "system",
                                 validate_ids: bool = False) -> bool:
    """在调用方的事务里创建一条关系边；conn-aware，不自取连接、不外呼。"""
    # 可选：校验引用的 ID 是否存在，防止垃圾 edge
    if validate_ids:
        from_exists = await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM memories WHERE id = $1)" if from_type == "memory"
            else "SELECT EXISTS(SELECT 1 FROM mem_scenes WHERE id = $1)",
            from_id
        )
        to_exists = await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM memories WHERE id = $1)" if to_type == "memory"
            else "SELECT EXISTS(SELECT 1 FROM mem_scenes WHERE id = $1)",
            to_id
        )
        if not from_exists or not to_exists:
            print(f"⚠️ 关系标注跳过：引用的 ID 不存在 (from={from_id} exists={from_exists}, to={to_id} exists={to_exists})")
            return False

    # 去重：同一对不重复创建
    exists = await conn.fetchval("""
        SELECT EXISTS(
            SELECT 1 FROM memory_edges
            WHERE from_id = $1 AND to_id = $2 AND edge_type = $3
        )
    """, from_id, to_id, edge_type)
    if exists:
        print(f"🔗 关系已存在，跳过: #{from_id} --{edge_type}--> #{to_id}")
        return False

    await conn.execute("""
        INSERT INTO memory_edges (from_id, from_type, to_id, to_type, edge_type, reason, created_by)
        VALUES ($1, $2, $3, $4, $5, $6, $7)
    """, from_id, from_type, to_id, to_type, edge_type, reason, created_by)
    print(f"🔗 关系标注: #{from_id}({from_type}) --{edge_type}--> #{to_id}({to_type}) | {reason[:60]}")
    return True


def detect_contradictions(new_title: str, new_content: str, similar_results: list, title_threshold: float = 0.7) -> list:
    """
    从搜索结果中检测疑似矛盾的旧记忆（纯计算，不调 API）
    
    判断逻辑（v5.3）：
    1. 标题相似度 > title_threshold（同一主题）
    2. 内容相似度在 0.4-0.85 之间（相关但不同——>0.85 是重复不是矛盾）
    3. 新记忆比旧记忆更新（自然成立，因为新记忆还没存入库）
    
    参数：
        new_title: 新记忆的标题
        new_content: 新记忆的内容
        similar_results: check_memory_duplicate 返回的搜索结果（复用，不重复调 embedding）
        title_threshold: 标题相似度阈值，默认 0.7（Code 建议从 0.85 降低）
    
    返回：疑似矛盾的旧记忆 ID 列表
    """
    if not new_title or not similar_results:
        return []
    
    contradicted_ids = []
    new_title_chars = set(c for c in new_title if '\u4e00' <= c <= '\u9fff' or c.isalpha())
    
    for mem in similar_results:
        old_title = mem.get("title", "")
        if not old_title:
            continue
        
        # v5.3 保护：手动录入的记忆置信度最高，不被自动矛盾检测标失效
        # 只有用户手动编辑或 Dream 裁决才能改变手动记忆
        if mem.get("source") == "user_explicit":
            continue
        
        # v5.3 保护：锁定记忆也不被自动标失效
        if mem.get("is_permanent"):
            continue
        
        # 标题相似度：用字符重叠度（和去重逻辑一致的简单方式）
        old_title_chars = set(c for c in old_title if '\u4e00' <= c <= '\u9fff' or c.isalpha())
        if len(new_title_chars) < 2 or len(old_title_chars) < 2:
            continue
        
        overlap = new_title_chars & old_title_chars
        title_sim = len(overlap) / max(len(new_title_chars), len(old_title_chars))
        
        if title_sim < title_threshold:
            continue
        
        # 内容相似度：优先用 search_memories 已经算好的向量 similarity
        content_sim = mem.get("similarity", 0) or 0

        # 修复：关键词命中路径会把 similarity 硬编码成 0.0，embedding 服务降级时整批结果
        # 也全是 0.0——此时 0 表示「没算过」而非「不相似」，不能直接判否漏掉矛盾。
        # 退化为字符重叠度（与上面标题、与去重检测同一套简单算法，口径一致、不引新阈值）。
        # 注意：仅在向量相似度缺失时才兜底，不改变正常向量路径的行为，避免误伤。
        if content_sim <= 0:
            old_content = mem.get("content", "") or ""
            if new_content and old_content:
                new_content_chars = set(c for c in new_content if '一' <= c <= '鿿' or c.isalpha())
                old_content_chars = set(c for c in old_content if '一' <= c <= '鿿' or c.isalpha())
                if len(new_content_chars) >= 2 and len(old_content_chars) >= 2:
                    overlap_c = new_content_chars & old_content_chars
                    content_sim = len(overlap_c) / max(len(new_content_chars), len(old_content_chars))

        # 相似度在 0.4-0.85 之间 = 相关但不同（疑似矛盾/更新）
        # > 0.85 已经被去重检测处理了，< 0.4 说明不是同一件事
        if 0.4 <= content_sim <= 0.85:
            contradicted_ids.append(mem["id"])
            print(f"   ⚡ 疑似矛盾: 新[{new_title}] vs 旧#{mem['id']}[{old_title}]（标题sim={title_sim:.2f}, 内容sim={content_sim:.2f}）")
    
    return contradicted_ids


# ============================================================
# v5.4：后台任务供应商路由
# ============================================================

async def resolve_model_endpoint(model_id: str) -> tuple:
    """
    为后台任务（记忆提取 / Dream / 每日整理 / 切窗摘要）解析模型的 API 端点。

    解析顺序：
    1. 供应商数据库（模型在某个 provider 下注册了）
    2. 环境变量降级（MEMORY_API_BASE_URL / API_BASE_URL + 对应 key）

    返回：(api_url, api_key, api_format)
      - api_format == 'anthropic' 时 api_url 是 Anthropic messages 端点
      - 否则 api_url 以 /chat/completions 结尾
    调用方配合 anthropic_adapter.prepare_background_request /
    parse_background_response 处理请求体和响应。
    """
    if model_id:
        try:
            provider_info = await resolve_provider_for_model(model_id)
            if provider_info:
                base = provider_info["api_base_url"].rstrip("/")
                api_key = provider_info["api_key"]
                api_format = provider_info.get("api_format", "openai") or "openai"
                if api_format == "anthropic":
                    from anthropic_adapter import get_anthropic_url
                    api_url = get_anthropic_url(base)
                else:
                    api_url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
                print(f"🔀 后台任务路由到 [{provider_info['provider_name']}] (format={api_format}): {model_id}")
                return api_url, api_key, api_format
        except Exception as e:
            print(f"⚠️ 供应商路由查询失败，降级到环境变量: {e}")

    # 降级：环境变量（按 OpenAI 兼容端点处理）
    _raw = os.getenv("MEMORY_API_BASE_URL", "") or os.getenv("API_BASE_URL", "https://openrouter.ai/api/v1/chat/completions")
    api_url = _raw if _raw.rstrip("/").endswith("/chat/completions") else f"{_raw.rstrip('/')}/chat/completions"
    api_key = os.getenv("MEMORY_API_KEY", "") or os.getenv("API_KEY", "")
    return api_url, api_key, "openai"


# ============================================================
# v5.8：项目相关函数
# ============================================================

async def get_project_by_id(project_id: str) -> dict:
    """根据 ID 获取项目（含 instructions, memory, files）"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM chat_projects WHERE id = $1", project_id
        )
        if not row:
            return None
        return dict(row)


# ============================================================
# v5.8：项目文件分块 + 向量搜索
# ============================================================

def chunk_text(text: str, chunk_size: int = 500, overlap: int = 50) -> list:
    """
    把长文本切成固定大小的块（带重叠防断句）。
    返回 list[str]。
    """
    if not text or len(text.strip()) == 0:
        return []
    
    text = text.strip()
    chunks = []
    start = 0
    while start < len(text):
        end = start + chunk_size
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end >= len(text):
            break
        start = end - overlap
    
    return chunks


async def save_file_chunks(project_id: str, file_id: str, file_name: str, text_content: str, chunk_size: int = 500, overlap: int = 50) -> int:
    """
    把文件文本切块 + 生成嵌入 + 存入数据库。
    返回存储的块数。
    """
    chunks = chunk_text(text_content, chunk_size=chunk_size, overlap=overlap)
    if not chunks:
        return 0
    
    pool = await get_pool()
    saved = 0
    
    for i, chunk in enumerate(chunks):
        embedding = await get_embedding(chunk)
        payload = embedding_db_payload(embedding, build_file_chunk_embedding_text(chunk))
        
        async with pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO project_file_chunks (project_id, file_id, file_name, chunk_index, content, embedding, embedding_profile, embedding_model, embedding_dim, embedding_source_hash)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)""",
                project_id, file_id, file_name, i, chunk, *payload,
            )
        saved += 1
    
    print(f"📄 文件 [{file_name}] 切成 {saved} 块并存储（项目 {project_id}）")
    return saved


async def search_file_chunks(project_id: str, query: str, limit: int = 6) -> list:
    """
    在项目文件块中语义搜索，返回最相关的块。
    """
    query_embedding = await get_embedding(query)
    if query_embedding is None:
        return []
    
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, file_id, file_name, chunk_index, content, embedding, embedding_profile, embedding_dim, embedding_source_hash FROM project_file_chunks WHERE project_id = $1 AND embedding_profile = $2",
            project_id, query_embedding.profile,
        )
    
    if not rows:
        return []
    
    scored = []
    for row in rows:
        kind = classify_embedding_row(row['embedding'],row['embedding_profile'],row['embedding_dim'],row['embedding_source_hash'],query_embedding.profile,build_file_chunk_embedding_text(row['content']))
        if kind != 'current':
            print(f'event=embedding_skipped table=project_file_chunks kind={kind}')
            continue
        chunk_emb = json.loads(row['embedding'])
        sim = cosine_similarity(query_embedding.vector, chunk_emb)
        if sim is None or sim < 0.3:
            continue

        scored.append({
            "id": row["id"],
            "file_id": row["file_id"],
            "file_name": row["file_name"],
            "chunk_index": row["chunk_index"],
            "content": row["content"],
            "similarity": sim,
        })
    
    scored.sort(key=lambda x: x["similarity"], reverse=True)
    results = scored[:limit]
    
    if results:
        print(f"📂 文件搜索 '{query[:30]}...' → 命中 {len(results)} 块（项目 {project_id}）")
        for r in results[:3]:
            print(f"   📎 [{r['file_name']}#chunk{r['chunk_index']}] sim={r['similarity']:.3f}: {r['content'][:50]}...")
    
    return results


async def delete_file_chunks(project_id: str, file_id: str) -> int:
    """删除某个文件的所有块"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM project_file_chunks WHERE project_id = $1 AND file_id = $2",
            project_id, file_id,
        )
        count = int(result.split()[-1]) if result else 0
        if count:
            print(f"🗑️ 删除了文件块 {count} 条（项目 {project_id}, 文件 {file_id}）")
        return count


async def delete_all_file_chunks(project_id: str) -> int:
    """删除整个项目的所有文件块"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM project_file_chunks WHERE project_id = $1",
            project_id,
        )
        count = int(result.split()[-1]) if result else 0
        if count:
            print(f"🗑️ 删除了项目所有文件块 {count} 条（项目 {project_id}）")
        return count


# ============================================================
# v5.8：对话搜索
# ============================================================

async def _search_initial_state_tx(conn, session_ids: list) -> dict:
    """Read tombstone/revision state in the caller's phase-one snapshot."""
    if not session_ids:
        return {}
    rows = await conn.fetch("""
        SELECT ids.session_id,
               EXISTS(
                   SELECT 1 FROM session_tombstones t
                   WHERE t.session_id = ids.session_id
               ) AS tombstoned,
               COALESCE(r.rev, 0) AS source_rev
        FROM UNNEST($1::text[]) AS ids(session_id)
        LEFT JOIN session_source_rev r ON r.session_id = ids.session_id
    """, sorted(set(session_ids)))
    return {
        row["session_id"]: {
            "tombstoned": bool(row["tombstoned"]),
            "source_rev": int(row["source_rev"]),
        }
        for row in rows
    }


async def _search_final_check(conn, results: dict, initial_state: dict) -> dict:
    """Drop every source deleted or revision-changed after phase one."""
    current_state = await _search_initial_state_tx(conn, list(initial_state))
    allowed = {
        session_id
        for session_id, initial in initial_state.items()
        if not initial["tombstoned"]
        and session_id in current_state
        and not current_state[session_id]["tombstoned"]
        and current_state[session_id]["source_rev"] == initial["source_rev"]
    }
    return {
        "title_matches": [
            row for row in results["title_matches"]
            if row["conversation_id"] in allowed
        ],
        "message_matches": [
            row for row in results["message_matches"]
            if row["conversation_id"] in allowed
        ],
    }


async def search_chat_messages(query: str, project_id: str = None, limit: int = 20,
                               context_size: int = 2):
    """Search message bodies and titles, then reject sources that changed mid-read."""
    if not query or not query.strip():
        return {"title_matches": [], "message_matches": []}

    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            params = [f"%{query.strip()}%"]
            if project_id == "none":
                proj_filter = "AND c.project_id IS NULL"
            elif project_id:
                proj_filter = f"AND c.project_id = ${len(params) + 1}"
                params.append(project_id)
            else:
                proj_filter = ""
            params.append(limit)
            limit_idx = len(params)
            msg_rows = await conn.fetch(f"""
                SELECT m.id, m.conversation_id, m.role, m.content, m.time, m.sort_order,
                       c.title AS conv_title, c.project_id,
                       c.created_at AS conv_created_at
                FROM chat_messages m
                JOIN chat_conversations c ON c.id = m.conversation_id
                WHERE m.content ILIKE $1
                  AND m.role IN ('user', 'assistant')
                  AND m.error = false
                  {proj_filter}
                ORDER BY m.time DESC
                LIMIT ${limit_idx}
            """, *params)

            title_params = [f"%{query.strip()}%"]
            if project_id == "none":
                title_proj_filter = "AND project_id IS NULL"
            elif project_id:
                title_proj_filter = "AND project_id = $2"
                title_params.append(project_id)
            else:
                title_proj_filter = ""
            title_rows = await conn.fetch(f"""
                SELECT id, title, project_id, created_at, updated_at
                FROM chat_conversations
                WHERE title ILIKE $1
                  {title_proj_filter}
                ORDER BY updated_at DESC
                LIMIT 10
            """, *title_params)

            results_by_conv = {}
            for row in msg_rows:
                conv_id = row["conversation_id"]
                if conv_id not in results_by_conv:
                    results_by_conv[conv_id] = {
                        "conversation_id": conv_id,
                        "title": row["conv_title"] or "新对话",
                        "project_id": row["project_id"],
                        "date": (row["conv_created_at"].isoformat()
                                 if row["conv_created_at"] else None),
                        "matches": [],
                    }
                ctx_rows = await conn.fetch("""
                    SELECT id, role, content, time, sort_order
                    FROM chat_messages
                    WHERE conversation_id = $1
                      AND sort_order BETWEEN $2 AND $3
                      AND role IN ('user', 'assistant')
                    ORDER BY sort_order ASC
                """, conv_id, row["sort_order"] - context_size,
                     row["sort_order"] + context_size)
                context_msgs = []
                for context_row in ctx_rows:
                    content = context_row["content"] or ""
                    if len(content) > 300:
                        content = content[:300] + "…"
                    context_msgs.append({
                        "id": context_row["id"],
                        "role": context_row["role"],
                        "content": content,
                        "time": (context_row["time"].isoformat()
                                 if context_row["time"] else None),
                        "is_match": context_row["id"] == row["id"],
                    })
                results_by_conv[conv_id]["matches"].append({
                    "message_id": row["id"],
                    "sort_order": row["sort_order"],
                    "context": context_msgs,
                })

            title_matches = [{
                "conversation_id": row["id"],
                "title": row["title"],
                "project_id": row["project_id"],
                "date": row["created_at"].isoformat() if row["created_at"] else None,
            } for row in title_rows]
            results = {
                "title_matches": title_matches,
                "message_matches": list(results_by_conv.values()),
            }
            session_ids = [row["conversation_id"] for row in title_matches]
            session_ids.extend(results_by_conv)
            initial_state = await _search_initial_state_tx(conn, session_ids)

        return await _search_final_check(conn, results, initial_state)
