"""
每日记忆整理模块 —— 每天自动把碎片记忆合并为事件条目
================================================================
每天东八区 0:00 触发一次，读取前一天的碎片记忆（memory_type='fragment'），
让 Haiku 按事件主题合并成独立条目（memory_type='daily_digest'），
合并后的碎片标记为 'digested'，不再参与日常注入。

v1.0 初版
"""

from security import safe_log, exception_code, stable_payload, public_model_summary
from embedding_versioning import embedding_db_payload, build_memory_embedding_text
import os
import json
import asyncio
import httpx
from datetime import date, datetime, timedelta, timezone

# ============================================================
# API 配置 —— 记忆整理用独立 key，避免和聊天抢额度
# ============================================================

MEMORY_API_KEY = os.getenv("MEMORY_API_KEY", "") or os.getenv("API_KEY", "")
_RAW_BASE_URL = os.getenv("MEMORY_API_BASE_URL", "") or os.getenv("API_BASE_URL", "https://openrouter.ai/api/v1/chat/completions")

# 确保 URL 以 /chat/completions 结尾
MEMORY_API_BASE_URL = _RAW_BASE_URL if _RAW_BASE_URL.rstrip("/").endswith("/chat/completions") else f"{_RAW_BASE_URL.rstrip('/')}/chat/completions"

DIGEST_MODEL = os.getenv("MEMORY_MODEL", "anthropic/claude-haiku-4")

# 东八区（北京 / 上海 / 台北）
TZ_CST = timezone(timedelta(hours=8))

# ============================================================
# 整理 Prompt
# ============================================================

DIGEST_PROMPT = """你是记忆整理专家。以下是用户在 {date} 这一天的碎片记忆，请将它们按事件主题合并整理。

## 整理规则
- 按主题分类合并（如"前端开发""饮食记录""情绪状态""作息""角色扮演""理财"等）
- 每条是一个独立事件，不要把不相关的事硬合在一起
- 保留关键细节（时间、数值、具体内容），去掉重复和琐碎的部分
- 如果某条碎片本身已经很完整独立，保持原样即可
- 标题用 4-10 个字概括主题
- 内容用 1-3 句话总结这个事件的要点
- importance 根据事件对用户的重要程度打分：9-10 核心事件 / 7-8 重要 / 5-6 普通

## 可用的分类列表
{categories_list}

## 今天的碎片记忆
{fragments}

## 输出格式
只输出 JSON 数组，不要其他内容：
[
  {"title": "简短标题", "content": "整理后的内容", "importance": 7, "category": "分类名"},
  {"title": "简短标题", "content": "整理后的内容", "importance": 5, "category": "分类名"}
]

category 字段从上面的分类列表中选择最合适的一个，如果都不合适就填空字符串。"""

# 防止同一日期被并发整理（定时器 + 手动 API 同时触发）
_digest_running: set = set()
_digest_lock = asyncio.Lock()


async def run_daily_digest(target_date: str = None, model_override: str = None, prompt_override: str = None):
    """
    执行每日记忆整理

    Args:
        target_date: 要整理的日期，格式 "2026-03-02"，默认为昨天
        model_override: 覆盖默认整理模型
        prompt_override: 覆盖默认整理提示词
    """
    from database import get_pool, save_memory, get_embedding, get_all_categories, match_category_by_name
    from datetime import date as date_cls

    now_cst = datetime.now(TZ_CST)

    if target_date:
        # 校验格式，避免后续 fromisoformat 直接抛 ValueError 让接口 500
        try:
            date_cls.fromisoformat(target_date)
        except (ValueError, TypeError):
            return {**stable_payload("invalid_request")}
        date_str = target_date
    else:
        yesterday = now_cst - timedelta(days=1)
        date_str = yesterday.strftime("%Y-%m-%d")

    # 防止同一日期被并发整理（定时器 + 手动触发可能同时进来）
    async with _digest_lock:
        if date_str in _digest_running:
            print(f"⚠️ {date_str} 正在整理中，跳过重复请求")
            return {"date": date_str, "fragments": 0, "digests": 0, "skipped": "already running"}
        _digest_running.add(date_str)
    try:
        return await _run_daily_digest_impl(date_str, now_cst, model_override, prompt_override)
    finally:
        _digest_running.discard(date_str)


async def _run_daily_digest_impl(date_str: str, now_cst, model_override: str = None, prompt_override: str = None):
    """实际执行每日整理（由 run_daily_digest 调用，已有并发保护）"""
    from database import get_pool, save_memory, get_embedding, get_all_categories, match_category_by_name

    print(f"\n🌙 开始每日记忆整理：{date_str}")
    print(f"   当前时间（东八区）：{now_cst.strftime('%Y-%m-%d %H:%M:%S')}")
    
    # 将日期字符串转为 date 对象（asyncpg 需要 date 对象而非字符串）
    from datetime import date as date_cls
    target_date_obj = date_cls.fromisoformat(date_str)
    
    # 获取分类列表
    try:
        all_cats = await get_all_categories()
        cat_names = [c["name"] for c in all_cats]
        categories_text = "、".join(cat_names) if cat_names else "（暂无分类，category 字段填空字符串即可）"
    except Exception:
        cat_names = []
        categories_text = "（暂无分类，category 字段填空字符串即可）"
    
    # ---- 1. 查询当天的碎片记忆 ----
    pool = await get_pool()
    async with pool.acquire() as conn:
        fragments = await conn.fetch("""
            SELECT id, title, content, importance, created_at
            FROM memories
            WHERE COALESCE(memory_type, 'fragment') = 'fragment'
              AND (created_at AT TIME ZONE 'Asia/Shanghai')::date = $1
              AND project_id IS NULL
            ORDER BY created_at ASC
        """, target_date_obj)
    
    if not fragments:
        print(f"   📭 {date_str} 没有碎片记忆，跳过整理")
        return {"date": date_str, "fragments": 0, "digests": 0}
    
    print(f"   📋 找到 {len(fragments)} 条碎片记忆")
    
    # 如果只有 1-2 条，不值得合并，直接标记为 digest
    if len(fragments) <= 2:
        async with pool.acquire() as conn:
            for f in fragments:
                await conn.execute(
                    "UPDATE memories SET memory_type = 'daily_digest' WHERE id = $1",
                    f["id"]
                )
        print(f"   ✅ 碎片太少，直接升级为日志条目")
        return {"date": date_str, "fragments": len(fragments), "digests": len(fragments)}
    
    # ---- 2. 格式化碎片，发给 Haiku 整理 ----
    fragment_lines = []
    for f in fragments:
        title = f["title"] or ""
        content = f["content"]
        imp = f["importance"]
        if title:
            fragment_lines.append(f"- 【{title}】{content}（重要度:{imp}）")
        else:
            fragment_lines.append(f"- {content}（重要度:{imp}）")
    
    fragments_text = "\n".join(fragment_lines)
    base_prompt = prompt_override if prompt_override else DIGEST_PROMPT
    prompt = base_prompt.replace("{date}", date_str).replace("{fragments}", fragments_text).replace("{categories_list}", categories_text)
    
    # 确定使用的模型
    use_model = model_override if model_override else DIGEST_MODEL
    
    # v5.4：动态解析供应商端点
    try:
        from database import resolve_model_endpoint
        use_api_url, use_api_key, use_api_format = await resolve_model_endpoint(use_model)
    except Exception:
        use_api_url = MEMORY_API_BASE_URL
        use_api_key = MEMORY_API_KEY
        use_api_format = "openai"

    # ---- 3. 调用 Haiku ----
    try:
        from anthropic_adapter import prepare_background_request, parse_background_response
        _body = {
            "model": use_model,
            "max_tokens": 2000,
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": f"请整理 {date_str} 的碎片记忆。"},
            ],
        }
        _headers, _send_body = prepare_background_request(
            use_api_key, use_api_format, _body,
            referer="https://midsummer-gateway.local",
            title="AI Memory Gateway - Daily Digest",
        )
        async with httpx.AsyncClient(timeout=90) as client:
            response = await client.post(use_api_url, headers=_headers, json=_send_body)

            if response.status_code != 200:
                print(f"   ⚠️ Haiku 请求失败: {response.status_code}")
                return {'date': date_str, 'fragments': len(fragments), 'digests': 0, **stable_payload(f"http_{response.status_code}")}

            data = parse_background_response(response.json(), use_api_format)
            text = data.get("choices", [{}])[0].get("message", {}).get("content", "")
            
            # 日志
            print(f"model_output text_chars={len(text)}")
            
            # 清理 markdown
            text = text.strip()
            if text.startswith("```json"):
                text = text[7:]
            if text.startswith("```"):
                text = text[3:]
            if text.endswith("```"):
                text = text[:-3]
            text = text.strip()
            
            # 解析 JSON（正则兜底）
            digests = None
            try:
                digests = json.loads(text)
            except json.JSONDecodeError:
                import re
                match = re.search(r'\[.*\]', text, re.DOTALL)
                if match:
                    try:
                        digests = json.loads(match.group())
                        print(f"   🔧 JSON 正则兜底解析成功")
                    except json.JSONDecodeError:
                        pass
            
            if not digests or not isinstance(digests, list):
                print(f"   ⚠️ 整理模型返回格式错误")
                return {'date': date_str, 'fragments': len(fragments), 'digests': 0, **stable_payload("parse_failed")}
    
    except Exception as e:
        safe_log("_run_daily_digest_impl_failed", e)
        return {'date': date_str, 'fragments': len(fragments), 'digests': 0, **stable_payload(exception_code(e))}
    
    # ---- 4. 存储整理后的事件条目 ----
    saved_count = 0
    for d in digests:
        if not isinstance(d, dict) or "content" not in d:
            continue
        
        title = str(d.get("title", ""))
        content = str(d["content"])
        # importance 安全转换：LLM 可能返回浮点、字符串或 null
        try:
            importance = int(float(d.get("importance", 5)))
            importance = max(1, min(10, importance))
        except (ValueError, TypeError):
            importance = 5
        
        # 自动匹配分类
        cat_id = None
        cat_hint = str(d.get("category", ""))
        if cat_hint:
            cat_id = await match_category_by_name(cat_hint)
        
        # 在 content 前面加上日期，方便搜索命中
        content_with_date = f"[{date_str}] {content}"
        
        # 生成 embedding
        embed_text = f"{title} {content_with_date}" if title else content_with_date
        embedding = await get_embedding(embed_text)
        payload = embedding_db_payload(embedding, build_memory_embedding_text(title, content_with_date))
        
        # 存入数据库，memory_type = 'daily_digest'
        async with pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO memories (content, importance, source_session, embedding, title, memory_type, created_at, category_id, source, embedding_profile, embedding_model, embedding_dim, embedding_source_hash)
                VALUES ($1, $2, $3, $4, $5, 'daily_digest', $6::timestamptz, $7, 'ai_digest', $8, $9, $10, $11)
            """,
                content_with_date, importance, "daily_digest", payload[0], title,
                datetime.fromisoformat(f"{date_str}T00:00:00+08:00"), cat_id, *payload[1:]
            )
        
        saved_count += 1
        print(f"   📌 [{title}] {content_with_date[:60]}...")
    
    # ---- 5. 把原始碎片标记为已整理 ----
    async with pool.acquire() as conn:
        fragment_ids = [f["id"] for f in fragments]
        await conn.execute("""
            UPDATE memories SET memory_type = 'digested' 
            WHERE id = ANY($1::int[])
        """, fragment_ids)
    
    print(f"   ✅ 整理完成：{len(fragments)} 条碎片 → {saved_count} 条事件")
    print(f"   ✅ 已将 {len(fragments)} 条碎片标记为 digested")
    
    return {"date": date_str, "fragments": len(fragments), "digests": saved_count}


# ============================================================
# 用户画像更新 —— 每日整理后自动调用
# ============================================================

DEFAULT_PROFILE_PROMPT = """你是用户画像维护专家。根据今天的对话日志，增量更新用户画像。

## ⚠️ 背景说明（重要）

你看到的对话日志是**用户与 AI 助手之间的对话**，不是用户与真人的对话。
- 对话中 role=user 的消息来自用户，role=assistant 的消息来自 AI 助手
- 用户可能对 AI 使用亲昵称呼，这不代表现实人际关系
- 只提取关于**用户本人**的信息（健康、偏好、生活状态等），不要把用户对 AI 的互动方式误解为现实人际关系

## 画像结构（严格遵循）

画像必须包含以下四个板块，用 ## 标题分隔：

### 📌 基本档案
用户的稳定事实信息。很少变化，只在有新信息时更新。
包括：姓名/昵称、年龄、身份、健康状况、用药方案、居住状态、家庭关系、宠物等。

### 🔍 Helpful User Insights
与用户高效互动的实用洞察。关注"怎么跟这个用户沟通最好"。
包括：沟通偏好（语气、格式、长度）、思维方式、决策风格、敏感点、容易被什么打动、哪些话题需要小心、喜欢什么样的回应方式。
每条用 - 列出，简洁但具体，避免泛泛而谈。

### 🔥 近期重点话题
用户最近一两周在做什么、关注什么、聊什么。这个板块变化最频繁。
包括：正在推进的项目/计划、最近的兴趣、正在处理的问题、近期情绪趋势。
每条用 - 列出，标注大致时间（如"3月底"）。
已完成或不再相关的话题要移除。

### 💡 长期偏好与价值观
用户稳定的审美偏好、价值观、生活态度。比基本档案更软性，比 insights 更深层。
包括：世界观、审美偏好、创作风格、生活理念、对技术/工具的态度。
不常变，只在发现新的稳定偏好时添加。

## 更新规则

1. 只做增量修改：有新信息就加/改/删，没有就保持不变
2. 过时信息要删除（计划已完成、状态已改变、话题不再相关）
3. 近期重点话题是变化最快的板块，每次都要重新审视
4. Helpful User Insights 只在发现明确的新模式时才添加，不要从单次对话过度推断
5. 每个板块控制在 5-15 条，总长度控制在 800 字以内
6. 用中文撰写，语言简洁利落，不要套话
7. 如果今天的日志没有值得更新的内容，原样返回现有画像
8. 只输出更新后的画像全文（四个板块），不要输出解释

## 当前画像
{current_profile}

## 今天的对话日志
{today_digest}"""


async def update_user_profile(digest_text: str = None, model_override: str = None, prompt_override: str = None):
    """
    更新用户画像（增量式）
    
    Args:
        digest_text: 今天的日志文本，如果为空则从最近的日页面读取
        model_override: 覆盖默认模型
        prompt_override: 覆盖默认提示词
    """
    from config import get_config, set_config
    
    print("\n🪞 开始更新用户画像...")
    
    # 1. 读取当前画像
    current_profile = await get_config("user_profile") or ""
    
    # 2. 准备今天的日志（从日页面读取）
    if not digest_text:
        # 走 DB 出口 get_latest_day_page，sections 已解析为 list（此前内联 SQL 拿到的是
        # JSONB 字符串，下方 isinstance 判定恒为假，日页面正文被静默丢弃）
        from database import get_latest_day_page
        row = await get_latest_day_page()
        if not row:
            print("   📭 没有找到日页面，跳过画像更新")
            return {"status": "skipped", "reason": "no day page"}
        # 把日页面内容格式化为文本
        sections = row["sections"] or []
        parts = [f"日期：{row['date']}"]
        for sec in (sections if isinstance(sections, list) else []):
            period = sec.get("period", "")
            title = sec.get("title", "")
            content = sec.get("content", "")
            parts.append(f"【{period} — {title}】{content}")
        if row.get("diary"):
            parts.append(f"AI 的话：{row['diary']}")
        digest_text = "\n\n".join(parts)
    
    # 3. 确定模型（优先用传入的 > 每日整理模型 > 压缩模型 > 标题模型 > 环境变量）
    # 画像更新属于「每日整理」家族，回退链首位补 default_digest_model，与日页面 / 周月季年
    # 总结等同模块任务同源；用户在后台配的「整理模型」对画像更新也生效。
    use_model = model_override
    if not use_model:
        use_model = await get_config("default_digest_model") or ""
    if not use_model:
        use_model = await get_config("default_compress_model") or ""
    if not use_model:
        use_model = await get_config("default_title_model") or ""
    if not use_model:
        use_model = DIGEST_MODEL
    
    # 4. 构建 prompt
    base_prompt = prompt_override
    if not base_prompt:
        base_prompt = await get_config("prompt_user_profile") or ""
    if not base_prompt:
        base_prompt = DEFAULT_PROFILE_PROMPT
    
    profile_display = current_profile if current_profile else "（尚无画像，请根据日志生成初始版本）"
    prompt = base_prompt.replace("{current_profile}", profile_display).replace("{today_digest}", digest_text)
    
    # 5. 调用模型（v5.4：走供应商路由）
    try:
        from database import resolve_model_endpoint
        use_api_url, use_api_key, use_api_format = await resolve_model_endpoint(use_model)
    except Exception:
        use_api_url = MEMORY_API_BASE_URL
        use_api_key = MEMORY_API_KEY
        use_api_format = "openai"

    try:
        from anthropic_adapter import prepare_background_request, parse_background_response
        _body = {
            "model": use_model,
            "max_tokens": 2000,
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": "请根据今天的日志更新用户画像。"},
            ],
        }
        _headers, _send_body = prepare_background_request(
            use_api_key, use_api_format, _body,
            referer="https://midsummer-gateway.local", title="User Profile Update",
        )
        async with httpx.AsyncClient(timeout=90) as client:
            response = await client.post(use_api_url, headers=_headers, json=_send_body)

            if response.status_code != 200:
                print(f"   ⚠️ 画像更新请求失败: {response.status_code}")
                return {'status': 'error', **stable_payload(f"http_{response.status_code}")}

            data = parse_background_response(response.json(), use_api_format)
            new_profile = data.get("choices", [{}])[0].get("message", {}).get("content", "").strip()
            
            if not new_profile:
                print("   ⚠️ 模型返回空内容")
                return {'status': 'error', **stable_payload("upstream_error")}
    
    except Exception as e:
        safe_log("update_user_profile_failed", e)
        return {'status': 'error', **stable_payload(exception_code(e))}
    
    # 6. 保存更新后的画像
    changed = new_profile != current_profile
    await set_config("user_profile", new_profile)
    
    if changed:
        print(f"   ✅ 用户画像已更新（{len(new_profile)} 字）")
    else:
        print(f"   ℹ️ 画像无变化")
    
    return {
        "status": "updated" if changed else "unchanged",
        "length": len(new_profile),
        "changed": changed,
    }


# ============================================================
# 定时调度器 —— 每天东八区 0:05 执行
# ============================================================

async def daily_digest_scheduler():
    """
    后台定时任务，每天东八区 0:05 执行。
    选 0:05 而不是 0:00，给最后一轮对话留个缓冲。
    """
    print("🕐 每日记忆整理调度器已启动（东八区 0:05 触发）")
    
    while True:
        try:
            now = datetime.now(TZ_CST)

            # 计算下一个 0:05
            tomorrow = now.replace(hour=0, minute=5, second=0, microsecond=0)
            if now >= tomorrow:
                tomorrow += timedelta(days=1)

            # 在 sleep 前就锁定要整理的日期，避免 sleep 因 OS 挂起或时钟跳变后
            # 用 datetime.now() 重算时落到错误的"昨天"
            target_date_str = (tomorrow - timedelta(days=1)).strftime("%Y-%m-%d")

            wait_seconds = (tomorrow - now).total_seconds()
            hours = int(wait_seconds // 3600)
            mins = int((wait_seconds % 3600) // 60)
            print(f"🕐 下次整理：{tomorrow.strftime('%Y-%m-%d %H:%M')}（{hours}小时{mins}分钟后），目标日期 {target_date_str}")

            await asyncio.sleep(wait_seconds)

            yesterday = target_date_str
            
            # 1. 日页面生成（从碎片生成详细日页面）
            try:
                page_result = await generate_day_page(yesterday)
                print(public_model_summary(page_result))
            except Exception as e:
                safe_log("daily_digest_scheduler_failed", e)
            
            # 2. 用户画像更新（从日页面读素材）
            try:
                profile_result = await update_user_profile()
                print(public_model_summary(profile_result))
            except Exception as e:
                safe_log("daily_digest_scheduler_failed", e)
            
            # 3. 检查是否需要生成周/月/季/年总结
            try:
                await check_and_generate_summaries()
            except Exception as e:
                safe_log("daily_digest_scheduler_failed", e)
            
            # 4. 场景向量回填 + 锁定退役 + 自动软化（先模糊降级，再清理）
            try:
                scene_backfill_result = await backfill_scene_embeddings()
                print(public_model_summary(scene_backfill_result))
            except Exception as e:
                safe_log("daily_digest_scheduler_failed", e)

            try:
                retire_result = await retire_stale_locks()
                print(public_model_summary(retire_result))
            except Exception as e:
                safe_log("daily_digest_scheduler_failed", e)

            try:
                soften_result = await auto_soften_aging_memories()
                print(public_model_summary(soften_result))
            except Exception as e:
                safe_log("daily_digest_scheduler_failed", e)

            # 5. 清理过期碎片
            try:
                cleanup_result = await cleanup_expired_fragments()
                print(public_model_summary(cleanup_result))
            except Exception as e:
                safe_log("daily_digest_scheduler_failed", e)
            
        except asyncio.CancelledError:
            print("🕐 每日整理调度器已停止")
            break
        except Exception as e:
            safe_log("daily_digest_scheduler_failed", e)
            await asyncio.sleep(60)


async def backfill_scene_embeddings(limit: int = 20):
    """Backfill embeddings for active scenes that do not have one yet."""
    from database import _cas_embedding
    try:
        from database import get_pool, get_embedding, build_scene_embedding_text

        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT *
                FROM mem_scenes
                WHERE status = 'active'
                  AND embedding IS NULL
                ORDER BY updated_at DESC
                LIMIT $1
            """, limit)

        if not rows:
            return {"status": "success", "backfilled": 0, "skipped": 0, "candidates": 0}

        backfilled = 0
        skipped = 0
        for row in rows:
            r = dict(row)
            scene_id = r["id"]
            text = build_scene_embedding_text(r.get("title", ""), r.get("atomic_facts"))
            if not text:
                skipped += 1
                continue
            try:
                embedding = await get_embedding(text)
                if embedding is None:
                    skipped += 1
                    print(f"⚠️ 场景 embedding 回填失败: #{scene_id}")
                    continue
                async with pool.acquire() as conn:
                    wrote = await _cas_embedding(conn, 'mem_scenes', row, embedding, missing_only=True)
                if wrote:
                    backfilled += 1
                else:
                    skipped += 1
            except Exception as e:
                skipped += 1
                safe_log("backfill_scene_embeddings_failed", e)

        return {
            "status": "success",
            "backfilled": backfilled,
            "skipped": skipped,
            "candidates": len(rows),
        }
    except Exception as e:
        safe_log("backfill_scene_embeddings_failed", e)
        return {'status': 'error', 'backfilled': 0, 'skipped': 0, **stable_payload(exception_code(e))}


async def retire_stale_locks():
    """Retire stale auto-locked memories without deleting them."""
    try:
        from database import get_pool
        from config import get_config_bool, get_config_int

        enabled = await get_config_bool("lock_retire_enabled", True)
        if not enabled:
            print("auto lock retire disabled")
            return {"status": "disabled", "retired": 0}

        retire_days = max(0, await get_config_int("lock_retire_days", 90))
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT id, COALESCE(title, '') as title
                FROM memories
                WHERE is_permanent = TRUE
                  AND lock_source IN ('auto', 'dream')
                  AND last_accessed IS NOT NULL
                  AND last_accessed < NOW() - $1 * INTERVAL '1 day'
                ORDER BY last_accessed ASC
            """, retire_days)

            ids = [row["id"] for row in rows]
            retired_ids = set()
            if ids:
                updated = await conn.fetch("""
                    UPDATE memories
                    SET is_permanent = FALSE,
                        lock_source = NULL,
                        importance = GREATEST(importance, 8),
                        dream_processed_at = NULL
                    WHERE id = ANY($1::int[])
                      AND is_permanent = TRUE
                      AND lock_source IN ('auto', 'dream')
                    RETURNING id
                """, ids)
                retired_ids = {r["id"] for r in updated}

        titles = [row["title"] or f"#{row['id']}" for row in rows if row["id"] in retired_ids]
        if titles:
            print(f"auto lock retired {len(titles)} memories: {', '.join(titles[:10])}")
        else:
            print("auto lock retire: no stale locks")
        return {"status": "success", "retired": len(titles), "retire_days": retire_days, "titles": titles}
    except Exception as e:
        safe_log("retire_stale_locks_failed", e)
        return {'status': 'error', 'retired': 0, **stable_payload(exception_code(e))}


AUTO_SOFTEN_PROMPT = """你是记忆整理助手。把下面这条记忆压缩到原长度的 40% 以内：
保留情感核心、关键人物和事件结论；淡化具体时间、数字、
原话引用等细节。用自然的陈述句输出压缩后的记忆内容本身，
不要任何前后缀、解释或引号。"""

SOFTEN_WRAPPER_CHARS = "'\"“”‘’「」『』`´＂"


async def _call_model_for_text(prompt: str, user_msg: str, model: str, max_tokens: int = 800, title: str = "Memory Text"):
    """调用模型并返回纯文本内容（v5.4：走供应商路由）。"""
    try:
        from database import resolve_model_endpoint
        use_api_url, use_api_key, use_api_format = await resolve_model_endpoint(model)
    except Exception:
        use_api_url = MEMORY_API_BASE_URL
        use_api_key = MEMORY_API_KEY
        use_api_format = "openai"

    from anthropic_adapter import prepare_background_request, parse_background_response
    _body = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": [
            {"role": "system", "content": prompt},
            {"role": "user", "content": user_msg},
        ],
    }
    _headers, _send_body = prepare_background_request(
        use_api_key, use_api_format, _body,
        referer="https://midsummer-gateway.local", title=title,
    )
    async with httpx.AsyncClient(timeout=90) as client:
        response = await client.post(use_api_url, headers=_headers, json=_send_body)
        if response.status_code != 200:
            raise RuntimeError(f"HTTP {response.status_code}")

        data = parse_background_response(response.json(), use_api_format)
        text = data.get("choices", [{}])[0].get("message", {}).get("content", "").strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[1] if "\n" in text else text[3:]
        if text.endswith("```"):
            text = text[:-3]
        return text.strip().strip(SOFTEN_WRAPPER_CHARS).strip()


async def auto_soften_aging_memories(model_override: str = None):
    """每日自动软化老记忆：挑选正在变凉的候选，压缩细节并续命。"""
    try:
        from config import get_config, get_config_bool, get_config_int
        from database import get_aging_memories, soften_memory

        enabled = await get_config_bool("auto_soften_enabled", fallback=True)
        if not enabled:
            print("   🫧 自动软化已关闭")
            return {"status": "disabled", "softened": 0, "skipped": 0}

        limit = max(0, await get_config_int("auto_soften_daily_limit", fallback=10))
        min_age = max(0, await get_config_int("auto_soften_min_age", fallback=5))
        cooldown_days = max(0, await get_config_int("soften_cooldown_days", fallback=21))
        if limit <= 0:
            print("   🫧 自动软化上限为 0，跳过")
            return {"status": "success", "softened": 0, "skipped": 0, "candidates": 0, "limit": limit, "min_age_days": min_age, "cooldown_days": cooldown_days}

        candidates = await get_aging_memories(min_age_days=min_age, limit=limit, cooldown_days=cooldown_days)
        candidates = candidates[:limit]
        if not candidates:
            print("   🫧 没有需要自动软化的记忆")
            return {"status": "success", "softened": 0, "skipped": 0, "candidates": 0, "limit": limit, "min_age_days": min_age, "cooldown_days": cooldown_days}

        use_model = model_override
        if not use_model:
            use_model = await get_config("default_digest_model") or ""
        if not use_model:
            use_model = await get_config("default_compress_model") or ""
        if not use_model:
            use_model = DIGEST_MODEL

        print(f"   🫧 自动软化候选 {len(candidates)} 条，使用模型：{use_model}")
        softened = 0
        skipped = 0

        for mem in candidates:
            mem_id = mem.get("id")
            title = (mem.get("title") or "").strip()
            content = (mem.get("content") or "").strip()
            if not mem_id or not content:
                skipped += 1
                print(f"   ⚠️ 自动软化跳过: 候选缺少 id 或内容")
                continue

            user_msg = f"标题：{title}\n内容：{content}" if title else f"内容：{content}"
            try:
                softened_content = await _call_model_for_text(
                    AUTO_SOFTEN_PROMPT,
                    user_msg,
                    use_model,
                    max_tokens=800,
                    title="Auto Memory Softening",
                )
                softened_content = (softened_content or "").strip().strip(SOFTEN_WRAPPER_CHARS).strip()
                if not softened_content:
                    skipped += 1
                    print(f"   ⚠️ 自动软化跳过: #{mem_id} 模型返回空内容")
                    continue
                if len(softened_content) >= len(content):
                    skipped += 1
                    print(f"   ⚠️ 自动软化跳过: #{mem_id} 压缩后不短于原文（{len(content)}字 → {len(softened_content)}字）")
                    continue

                current_resolution = mem.get("resolution") or 1.0
                target_resolution = 0.3 if current_resolution <= 0.5 else 0.5
                ok = await soften_memory(
                    mem_id,
                    softened_content,
                    target_resolution=target_resolution,
                    extend_days=30,
                )
                if ok:
                    softened += 1
                else:
                    skipped += 1

            except Exception as e:
                skipped += 1
                safe_log("auto_soften_aging_memories_failed", e)

        print(f"   🫧 自动软化完成: 成功 {softened} 条 / 跳过 {skipped} 条")
        return {
            "status": "success",
            "softened": softened,
            "skipped": skipped,
            "candidates": len(candidates),
            "limit": limit,
            "min_age_days": min_age,
            "cooldown_days": cooldown_days,
        }

    except Exception as e:
        safe_log("auto_soften_aging_memories_failed", e)
        return {'status': 'error', 'softened': 0, 'skipped': 0, **stable_payload(exception_code(e))}


# ============================================================
# 碎片过期清理 —— 普通碎片7天，重要碎片30天，锁定碎片永不删除
# ============================================================

async def cleanup_expired_fragments():
    """
    清理过期碎片记忆：
    - is_permanent = true → 永不删除
    - importance >= 8 → 保留30天
    - 其他 → 保留7天
    """
    from database import get_pool, get_heat_params, calculate_heat
    from config import get_config_float, get_config_int

    pool = await get_pool()
    merge_retention_days = max(0, await get_config_int("merge_retention_days", 90))
    merge_min_keep = max(0, await get_config_int("merge_min_keep", 20))
    async with pool.acquire() as conn:
        # 查出到期候选，删除前按热度再判定一次。
        # 安全检查：
        # 1. 该碎片所在日期已有日页面（日页面没生成的不删）
        # 2. 该碎片已被 Dream 处理过（Dream 还没看的不删）
        # 3. 只清理全局普通记忆（项目记忆和永久记忆不参与全局代谢）
        candidates = await conn.fetch("""
            SELECT id, memory_type, source, importance, emotional_weight, access_count,
                   created_at, last_accessed, access_query_hashes,
                   is_permanent, valid_until
            FROM memories
            WHERE COALESCE(is_permanent, FALSE) = FALSE
              AND (valid_until IS NULL OR valid_until <= NOW())
              AND dream_processed_at IS NOT NULL
              AND project_id IS NULL
              AND (
                    (memory_type = 'fragment'
                     AND importance < 8
                     AND created_at < NOW() - INTERVAL '7 days'
                     AND EXISTS (SELECT 1 FROM calendar_pages
                                 WHERE date = (memories.created_at AT TIME ZONE 'Asia/Shanghai')::date
                                   AND type = 'day'))
                 OR (memory_type = 'fragment'
                     AND importance >= 8
                     AND created_at < NOW() - INTERVAL '30 days'
                     AND EXISTS (SELECT 1 FROM calendar_pages
                                 WHERE date = (memories.created_at AT TIME ZONE 'Asia/Shanghai')::date
                                   AND type = 'day'))
                 OR (source = 'dream_merge'
                     AND created_at < NOW() - $1 * INTERVAL '1 day')
              )
        """, merge_retention_days)

        count1 = 0
        count2 = 0
        count_merge = 0
        merge_candidates = []
        merge_protected = 0
        merge_total = 0
        to_delete = []
        merge_total = await conn.fetchval("""
            SELECT COUNT(*)
            FROM memories
            WHERE source = 'dream_merge'
              AND COALESCE(is_permanent, FALSE) = FALSE
              AND project_id IS NULL
        """)
        merge_total = int(merge_total or 0)
        if candidates:
            heat_params = await get_heat_params()
            threshold = await get_config_float("cleanup_heat_threshold", 0.15)

            for row in candidates:
                r = dict(row)
                access_count = r.get("access_count") or 0
                if access_count == 0:
                    # 从未被召回的记忆按年龄直接清理，避免 calculate_heat 的冷启动保护让垃圾永远删不掉。
                    should_delete = True
                    heat = 0.0
                else:
                    heat = calculate_heat(r, heat_params)
                    should_delete = heat < threshold

                if should_delete:
                    if r.get("source") == "dream_merge":
                        merge_candidates.append({
                            "id": r["id"],
                            "heat": heat,
                            "created_at": r.get("created_at"),
                        })
                    else:
                        to_delete.append(r["id"])
                        if (r.get("importance") or 0) < 8:
                            count1 += 1
                        else:
                            count2 += 1

            merge_allowed = max(0, merge_total - merge_min_keep)
            if merge_allowed > 0 and merge_candidates:
                merge_candidates.sort(
                    key=lambda item: (
                        item["heat"],
                        item["created_at"].isoformat() if hasattr(item["created_at"], "isoformat") else str(item["created_at"] or ""),
                    )
                )
                selected_merge = merge_candidates[:merge_allowed]
                merge_ids = [item["id"] for item in selected_merge]
                to_delete.extend(merge_ids)
                count_merge = len(merge_ids)
            merge_protected = max(0, len(merge_candidates) - count_merge)

            if to_delete:
                await conn.execute(
                    "DELETE FROM memories WHERE id = ANY($1::int[])",
                    to_delete
                )

        # 清理Dream已处理并标记删除的碎片（超过30天）
        result3 = await conn.execute("""
            DELETE FROM memories
            WHERE memory_type = 'dream_deleted'
              AND created_at < NOW() - INTERVAL '30 days'
              AND COALESCE(is_permanent, FALSE) = FALSE
              AND project_id IS NULL
        """)
        try:
            count3 = int(result3.split()[-1]) if result3 else 0
        except (ValueError, IndexError):
            count3 = 0

        # v5.3：清理已失效且过期的碎片（valid_until 不为 NULL 且超过 30 天）
        # 已被替代的旧记忆，保留 30 天供 Dream 查历史，之后彻底删除
        result4 = await conn.execute("""
            DELETE FROM memories
            WHERE valid_until IS NOT NULL
              AND valid_until < NOW() - INTERVAL '30 days'
              AND memory_type = 'fragment'
              AND COALESCE(is_permanent, FALSE) = FALSE
              AND project_id IS NULL
        """)
        try:
            count4 = int(result4.split()[-1]) if result4 else 0
        except (ValueError, IndexError):
            count4 = 0

    total = count1 + count2 + count_merge + count3 + count4
    if total > 0:
        parts = []
        if count1: parts.append(f"{count1} 条普通碎片（>7天）")
        if count2: parts.append(f"{count2} 条重要碎片（>30天）")
        if count_merge: parts.append(f"{count_merge} 条dream_merge记忆")
        if count3: parts.append(f"{count3} 条Dream已删碎片")
        if count4: parts.append(f"{count4} 条已失效碎片（>30天）")
        print(f"   🧹 清理了 {' + '.join(parts)}")
    else:
        print(f"   🧹 没有需要清理的碎片")

    if merge_candidates or merge_total:
        print(
            f"   merge cleanup: candidates {len(merge_candidates)} / "
            f"protected {merge_protected} / deleted {count_merge} "
            f"(inventory {merge_total}, min_keep {merge_min_keep})"
        )

    return {
        "deleted_normal": count1,
        "deleted_important": count2,
        "deleted_merge": count_merge,
        "merge_candidates": len(merge_candidates),
        "merge_protected": merge_protected,
        "merge_total": merge_total,
        "deleted_dream": count3,
        "deleted_invalidated": count4,
        "total": total,
    }


# ============================================================
# 日页面生成 —— 从当天完整聊天记录生成 Notion 风格日页面
# ============================================================

DAY_PAGE_PROMPT = """你是用户的 AI 伴侣。请根据今天的完整聊天记录，生成一份详细的日页面。

## 格式要求

按时间段分成若干 section（如"上午""中午""下午""傍晚""晚上"），每个 section 包含：
- **period**: 时间段名称（如"上午"、"下午"等）
- **title**: 这段时间的关键话题（用中文顿号连接，4-8个关键词，如"工作讨论、项目推进、日常闲聊"）
- **content**: 叙事风格的详细内容。像在写一篇温暖的日记，记录用户这段时间做了什么、聊了什么、说了什么重要的话。保留关键细节（数值、具体内容、具体措辞），去掉闲聊和无意义的重复。不要用列表，用自然段落。每个段落之间空一行。
- **keywords**: 这段时间涉及的关键词数组（供检索用，5-15个）

最后额外输出一段 **diary**：AI 的话。用第一人称"我"写，像私人日记，100-200字。不是总结今天发生了什么，而是你心里最想记下来的感受、对用户的观察、触动你的瞬间。

## 注意事项
- 如果某个时间段没有对话，跳过该时间段
- 角色扮演的内容简要概括即可，不需要记录具体剧情
- 涉及敏感话题（健康、情绪、家庭）时照实记录，不回避
- 语言：中文，白话，通俗易懂，带温度但不矫情
- content 里不要用 markdown 标题，用自然段落

## 输出格式
只输出 JSON，不要其他内容：
{{
  "summary": "今天的内容概要，2-4句话概括今天发生了什么、聊了什么主要话题。这是给用户在日历视图里快速预览用的，不用很详细，但要覆盖主要事件。",
  "digest": "今天的详细概要，供AI模型在后续对话中理解'今天发生了什么'。约1500字。覆盖今天的主要事件、情绪变化、关键对话、重要决定，保留因果关系和情绪质地。像人脑回忆今天一样写——记得住的大事写清楚来龙去脉，闲聊和重复内容省略。按时间顺序，用自然段落，不用标题不用列表。",
  "sections": [
    {{
      "period": "上午",
      "title": "关键词、关键词、关键词",
      "content": "叙事内容……",
      "keywords": ["关键词1", "关键词2", "关键词3"]
    }}
  ],
  "diary": "AI 的话……",
  "all_keywords": ["今天所有关键词的汇总"]
}}

## 今天的日期
{date}

## 今天的碎片记忆（大纲参考，帮你知道重点在哪）
{fragments}

## 今天的完整聊天记录
{conversations}"""


def _strip_json_wrapping(text: str) -> str:
    """Remove the common Markdown fence around a model JSON response."""
    value = (text or "").strip()
    if value.startswith("```json"):
        value = value[7:]
    elif value.startswith("```"):
        value = value[3:]
    if value.endswith("```"):
        value = value[:-3]
    return value.strip()


def _iter_json_object_candidates(text: str):
    """Yield balanced JSON-object slices without a greedy cross-object match."""
    start = None
    depth = 0
    in_string = False
    escaped = False
    for index, char in enumerate(text):
        if start is None:
            if char == "{":
                start = index
                depth = 1
                in_string = False
                escaped = False
            continue

        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue

        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                yield text[start:index + 1]
                start = None


def _next_nonspace_index(text: str, start: int) -> int:
    index = start
    while index < len(text) and text[index].isspace():
        index += 1
    return index


def _quote_is_structural(
    text: str,
    quote_index: int,
    container: str = None,
    string_is_key: bool = False,
) -> bool:
    """Return whether a quote looks like a JSON key/value closing quote."""
    index = _next_nonspace_index(text, quote_index + 1)
    if string_is_key:
        return index < len(text) and text[index] == ":"
    if index >= len(text):
        return container is None
    if container == "{":
        if text[index] == "}":
            return True
        if text[index] != ",":
            return False
        index = _next_nonspace_index(text, index + 1)
        return index < len(text) and text[index] == '"'
    if container == "[":
        if text[index] == "]":
            return True
        if text[index] != ",":
            return False
        index = _next_nonspace_index(text, index + 1)
        if index >= len(text):
            return False
        return (
            text[index] in '"{['
            or text[index].isdigit()
            or text[index] == "-"
            or text.startswith("true", index)
            or text.startswith("false", index)
            or text.startswith("null", index)
        )
    return False


def _escape_unescaped_json_content_quotes(text: str) -> str:
    """Conservatively escape bare quotes inside JSON string content."""
    output = []
    containers = []
    last_significant = None
    in_string = False
    escaped = False
    string_container = None
    string_is_key = False
    for index, char in enumerate(text):
        if not in_string:
            if char == '"':
                string_container = containers[-1] if containers else None
                string_is_key = string_container == "{" and last_significant in ("{", ",")
                in_string = True
            elif char in "{[":
                containers.append(char)
            elif char == "}" and containers and containers[-1] == "{":
                containers.pop()
            elif char == "]" and containers and containers[-1] == "[":
                containers.pop()
            output.append(char)
            if not char.isspace():
                last_significant = char
            continue

        if escaped:
            output.append(char)
            escaped = False
        elif char == "\\":
            output.append(char)
            escaped = True
        elif char != '"':
            output.append(char)
        elif _quote_is_structural(text, index, string_container, string_is_key):
            in_string = False
            output.append(char)
            last_significant = char
        else:
            output.append('\\"')
    return "".join(output)


def _has_safe_json_keys(value, *, root: bool = True) -> bool:
    """Reject malformed keys that may have been invented by quote repair."""
    if isinstance(value, dict):
        if root and not value:
            return False
        for key, child in value.items():
            if (
                not isinstance(key, str)
                or not key
                or len(key) > 64
                or not all(char.isascii() and (char.isalnum() or char in "_-") for char in key)
            ):
                return False
            if not _has_safe_json_keys(child, root=False):
                return False
    elif isinstance(value, list):
        return all(_has_safe_json_keys(item, root=False) for item in value)
    return True


def _is_string_list(value) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _is_valid_calendar_payload(value, payload_type: str) -> bool:
    """Validate the complete persisted shape for day or summary pages."""
    if not isinstance(value, dict) or not _has_safe_json_keys(value):
        return False

    if payload_type == "day":
        required = {"summary", "digest", "sections", "diary", "all_keywords"}
        if not required.issubset(value):
            return False
        if not all(isinstance(value[key], str) for key in ("summary", "digest", "diary")):
            return False
        if not _is_string_list(value["all_keywords"]):
            return False
        if not isinstance(value["sections"], list):
            return False
        section_keys = {"period", "title", "content", "keywords"}
        for section in value["sections"]:
            if not isinstance(section, dict) or not section_keys.issubset(section):
                return False
            if not all(isinstance(section[key], str) for key in ("period", "title", "content")):
                return False
            if not _is_string_list(section["keywords"]):
                return False
        return True

    if payload_type == "summary":
        required = {"summary", "digest", "sections", "highlights", "diary"}
        if not required.issubset(value):
            return False
        if not all(isinstance(value[key], str) for key in ("summary", "digest", "diary")):
            return False
        if not _is_string_list(value["highlights"]):
            return False
        sections = value["sections"]
        section_keys = {"emotion", "life", "growth"}
        return (
            isinstance(sections, dict)
            and section_keys.issubset(sections)
            and all(isinstance(sections[key], str) for key in section_keys)
        )

    return False


def _parse_calendar_model_json(text: str, payload_type: str):
    """Parse a complete calendar model object from common imperfect output."""
    cleaned = _strip_json_wrapping(text)
    if not cleaned:
        return None

    candidates = [cleaned]
    candidates.extend(_iter_json_object_candidates(cleaned))
    seen = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        for attempt in (candidate, _escape_unescaped_json_content_quotes(candidate)):
            try:
                result = json.loads(attempt, strict=False)
            except json.JSONDecodeError:
                continue
            if _is_valid_calendar_payload(result, payload_type):
                if attempt != candidate:
                    print("   🔧 JSON 内容引号兜底解析成功")
                return result
    return None


async def generate_day_page(target_date: str = None, model_override: str = None):
    # Bug #7：防止同一日期并发生成日页面。与 run_daily_digest 共用 _digest_running，
    # 故用 daypage: 前缀的 key 区分，避免与每日整理互相误判为“正在进行”。
    key = f"daypage:{target_date or 'today'}"
    async with _digest_lock:
        if key in _digest_running:
            print(f"⚠️ {target_date or 'today'} 日页面正在生成中，跳过")
            return {"status": "skipped", "reason": "already running"}
        _digest_running.add(key)
    try:
        return await _generate_day_page_impl(target_date, model_override)
    finally:
        _digest_running.discard(key)


async def _generate_day_page_impl(target_date: str = None, model_override: str = None):
    """
    从当天完整聊天记录生成 Notion 风格日页面，存入 calendar_pages 表

    Args:
        target_date: 日期字符串 "2026-04-01"，默认昨天
        model_override: 覆盖默认模型
    """
    import database
    from datetime import date as date_cls

    now_cst = datetime.now(TZ_CST)
    if target_date:
        try:
            date_cls.fromisoformat(target_date)
        except (ValueError, TypeError):
            return {**stable_payload("invalid_request")}
        date_str = target_date
    else:
        yesterday = now_cst - timedelta(days=1)
        date_str = yesterday.strftime("%Y-%m-%d")

    print(f"\n📅 开始生成日页面：{date_str}")

    # W2-04：读原文的同一条 SELECT 一并带回来源版本；生成要几十秒，这中间用户完全可能
    # 删掉当天某段对话。成品落库前在同一把锁下比对版本，变了就用剩余素材重来一次，
    # 第二次还在变就不生成——宁可缺一张日页面，也不把删掉的话浓缩着写回库里。
    for attempt in (1, 2):
        snapshot = await database.snapshot_chat_messages_for_date(date_str)
        messages = list(snapshot["rows"])
        if not messages:
            print(f"   📭 {date_str} 没有聊天记录，跳过日页面生成")
            return {"date": date_str, "status": "skipped", "reason": "no messages"}

        print(f"   💬 找到 {len(messages)} 条聊天消息")

        result, error, use_model = await _render_day_page(date_str, messages, model_override)
        if error:
            return error

        # 7. 存入 calendar_pages
        sections = result.get("sections", [])
        diary = result.get("diary", "")
        all_keywords = result.get("all_keywords", [])
        summary = result.get("summary", "")
        digest = result.get("digest", "")

        status, page_id = await database.save_calendar_page_if_sources_unchanged(
            snapshot,
            date_str=date_str,
            page_type="day",
            sections=sections,
            diary=diary,
            keywords=all_keywords,
            model_used=use_model,
            summary=summary,
            digest=digest,
        )
        if status != "saved":
            print(f"   ♻️ {date_str} 的聊天素材在生成期间变了，丢弃这版重来（第 {attempt} 次）")
            continue

        section_count = len(sections)
        keyword_count = len(all_keywords)
        print(f"   ✅ 日页面已保存：{section_count} 个时段，{keyword_count} 个关键词")
        if summary:
            print(f"   📋 内容概要：{summary[:80]}...")
        if diary:
            print(f"   📝 AI 的话：{diary[:80]}...")

        return {
            "date": date_str,
            "status": "success",
            "page_id": page_id,
            "sections": section_count,
            "keywords": keyword_count,
        }

    return {"date": date_str, "status": "skipped",
            "reason": "sources_changed_during_generation"}


async def _render_day_page(date_str: str, messages: list, model_override: str = None):
    """把当天原文渲染成日页面成品，返回 `(result, error, use_model)`。

    锁外完成：格式化、读碎片、拼 prompt、调模型、解析。出错时 `error` 是可直接返回的回执。
    """
    from database import get_pool
    from config import get_config

    # 2. 格式化聊天记录（截断过长的内容）
    conversation_lines = []
    total_chars = 0
    MAX_CHARS = 30000

    for m in messages:
        role_label = "用户" if m["role"] == "user" else "AI"
        time_str = ""
        if m.get("time"):
            try:
                t = m["time"]
                if hasattr(t, "astimezone"):
                    t = t.astimezone(TZ_CST)
                time_str = f"[{t.strftime('%H:%M')}] "
            except Exception:
                pass

        content = str(m.get("content", ""))
        if len(content) > 500:
            content = content[:500] + "…（内容过长已截断）"

        line = f"{time_str}{role_label}：{content}"
        if total_chars + len(line) > MAX_CHARS:
            conversation_lines.append("…（后续对话已截断，以碎片记忆为准）")
            break
        conversation_lines.append(line)
        total_chars += len(line)

    conversations_text = "\n".join(conversation_lines)

    # 3. 读取当天碎片作为大纲辅助
    pool = await get_pool()
    from datetime import date as date_cls
    target_date_obj = date_cls.fromisoformat(date_str)
    async with pool.acquire() as conn:
        fragments = await conn.fetch("""
            SELECT title, content FROM memories
            WHERE (created_at AT TIME ZONE 'Asia/Shanghai')::date = $1
              AND memory_type = 'fragment'
              AND project_id IS NULL
            ORDER BY created_at ASC
        """, target_date_obj)

    fragments_text = "\n".join(
        f"- 【{f['title']}】{f['content']}" if f['title'] else f"- {f['content']}"
        for f in fragments
    ) if fragments else "（无碎片记忆）"

    # 4. 构建 prompt
    custom_prompt = await get_config("prompt_daily_digest_page") or ""
    base_prompt = custom_prompt if custom_prompt else DAY_PAGE_PROMPT
    prompt = base_prompt.replace("{date}", date_str).replace(
        "{conversations}", conversations_text
    ).replace("{fragments}", fragments_text)

    # 5. 确定模型
    use_model = model_override
    if not use_model:
        use_model = await get_config("default_digest_model") or ""
    if not use_model:
        use_model = await get_config("default_compress_model") or ""
    if not use_model:
        use_model = DIGEST_MODEL

    print(f"   🤖 使用模型：{use_model}")

    # 6. 调用模型（v5.4：走供应商路由）
    try:
        from database import resolve_model_endpoint
        use_api_url, use_api_key, use_api_format = await resolve_model_endpoint(use_model)
    except Exception:
        use_api_url = MEMORY_API_BASE_URL
        use_api_key = MEMORY_API_KEY
        use_api_format = "openai"

    try:
        from anthropic_adapter import prepare_background_request, parse_background_response
        _body = {
            "model": use_model,
            "max_tokens": 6000,
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": f"请生成 {date_str} 的日页面。"},
            ],
        }
        _headers, _send_body = prepare_background_request(
            use_api_key, use_api_format, _body,
            referer="https://midsummer-gateway.local", title="Day Page Generation",
        )
        async with httpx.AsyncClient(timeout=400) as client:
            response = await client.post(use_api_url, headers=_headers, json=_send_body)

            if response.status_code != 200:
                print(f"   ⚠️ 日页面生成请求失败: {response.status_code}")
                return None, {'date': date_str, 'status': 'error', **stable_payload(f"http_{response.status_code}")}, use_model

            data = parse_background_response(response.json(), use_api_format)
            choices = data.get("choices") or [{}]
            choice = choices[0] if isinstance(choices[0], dict) else {}
            message = choice.get("message") or {}
            text = message.get("content") or ""
            if choice.get("finish_reason") == "length":
                usage = data.get("usage") or {}
                print(
                    "   ⚠️ 日页面模型输出达到 token 上限："
                    f"finish_reason=length completion_tokens={usage.get('completion_tokens')} "
                    f"text_chars={len(text)} max_tokens=6000"
                )
                return None, {'date': date_str, 'status': 'error', **stable_payload("parse_failed")}, use_model

            result = _parse_calendar_model_json(text, "day")
            if result is None:
                print(f"model_output text_chars={len(text)}")
                return None, {'date': date_str, 'status': 'error', **stable_payload("parse_failed")}, use_model

    except Exception as e:
        safe_log("_render_day_page_failed", e)
        return None, {'date': date_str, 'status': 'error', **stable_payload(exception_code(e))}, use_model

    return result, None, use_model


# ============================================================
# 周/月/季/年总结生成
# ============================================================

async def check_and_generate_summaries():
    """
    v5.5 扫描式补生成——每天运行时检查有没有应该存在但还没生成的总结。
    即使错过了特定日期（如周一、1号），也会在后续运行时补上。
    回看范围：日7天、周4周、月3个月、季度2个季度、年1年。
    """
    from database import get_calendar_range, get_calendar_page, get_chat_messages_for_date
    from datetime import date as date_cls
    import calendar as cal_mod

    now = datetime.now(TZ_CST)
    today = now.date()

    # ── 日页面：检查最近7天（不含今天）──
    # 日页面由当天聊天原文生成、素材长存；缺页还会堵住碎片清理（清理以"当日已有日页面"为前提）。
    # 放在周段之前：本次补出的日页面能立即喂给随后同一次运行的周补生成。
    for days_ago in range(1, 8):
        day = today - timedelta(days=days_ago)
        existing_day = await get_calendar_page(day.isoformat(), "day")
        if existing_day:
            continue
        # 有当天聊天记录才值得补（get_chat_messages_for_date 排除项目对话）
        day_msgs = await get_chat_messages_for_date(day.isoformat())
        if not day_msgs:
            continue
        print(f"📅 发现缺失的日页面：{day}，补生成中…")
        try:
            result = await generate_day_page(day.isoformat())
            print(public_model_summary(result))
        except Exception as e:
            safe_log("check_and_generate_summaries_failed", e)

    # ── 周总结：检查最近4周 ──
    days_since_monday = today.weekday()  # 0=周一
    this_monday = today - timedelta(days=days_since_monday)

    for weeks_ago in range(1, 5):
        week_monday = this_monday - timedelta(weeks=weeks_ago)
        week_sunday = week_monday + timedelta(days=6)

        # 只处理已过去的完整周
        if week_sunday >= today:
            continue

        # 检查周总结是否已存在
        existing = await get_calendar_page(week_monday.isoformat(), "week")
        if existing:
            continue

        # 检查这周有没有日页面（有素材才值得生成）
        day_pages = await get_calendar_range(week_monday.isoformat(), week_sunday.isoformat(), "day")
        if not day_pages:
            continue

        print(f"📊 发现缺失的周总结：{week_monday} ~ {week_sunday}，补生成中…")
        try:
            result = await generate_week_summary(week_monday.isoformat(), week_sunday.isoformat())
            print(public_model_summary(result))
        except Exception as e:
            safe_log("check_and_generate_summaries_failed", e)

    # ── 月总结：检查最近3个月 ──
    for months_ago in range(1, 4):
        m = today.month - months_ago
        y = today.year
        while m <= 0:
            m += 12
            y -= 1

        month_start = date_cls(y, m, 1)
        month_end_day = cal_mod.monthrange(y, m)[1]
        month_end = date_cls(y, m, month_end_day)
        month_str = month_start.strftime("%Y-%m")

        # 只处理已过去的完整月
        if month_end >= today:
            continue

        existing = await get_calendar_page(month_start.isoformat(), "month")
        if existing:
            continue

        # 有素材才生成（周总结或日页面）
        has_data = await get_calendar_range(month_start.isoformat(), month_end.isoformat(), "week")
        if not has_data:
            has_data = await get_calendar_range(month_start.isoformat(), month_end.isoformat(), "day")
        if not has_data:
            continue

        print(f"📊 发现缺失的月总结：{month_str}，补生成中…")
        try:
            result = await generate_month_summary(month_start.isoformat(), month_end.isoformat(), month_str)
            print(public_model_summary(result))
        except Exception as e:
            safe_log("check_and_generate_summaries_failed", e)

    # ── 季度总结：检查最近2个季度 ──
    current_quarter = (today.month - 1) // 3 + 1
    for q_ago in range(1, 3):
        target_q = current_quarter - q_ago
        target_y = today.year
        while target_q <= 0:
            target_q += 4
            target_y -= 1

        q_start_month = (target_q - 1) * 3 + 1
        q_end_month = q_start_month + 2
        q_start = date_cls(target_y, q_start_month, 1)
        q_end_day = cal_mod.monthrange(target_y, q_end_month)[1]
        q_end = date_cls(target_y, q_end_month, q_end_day)

        if q_end >= today:
            continue

        existing = await get_calendar_page(q_start.isoformat(), "quarter")
        if existing:
            continue

        # 有月总结才值得生成
        has_months = await get_calendar_range(q_start.isoformat(), q_end.isoformat(), "month")
        if not has_months:
            continue

        q_label = f"{target_y}Q{target_q}"
        print(f"📊 发现缺失的季度总结：{q_label}，补生成中…")
        try:
            result = await generate_period_summary(q_start.isoformat(), q_end.isoformat(), "quarter", q_label, "月总结")
            print(public_model_summary(result))
        except Exception as e:
            safe_log("check_and_generate_summaries_failed", e)

    # ── 年总结：检查去年（2月以后再查，给1月的季度/月总结留生成时间）──
    if today.month >= 2:
        last_year = today.year - 1
        y_start = date_cls(last_year, 1, 1)
        y_end = date_cls(last_year, 12, 31)

        existing = await get_calendar_page(y_start.isoformat(), "year")
        if not existing:
            has_quarters = await get_calendar_range(y_start.isoformat(), y_end.isoformat(), "quarter")
            if has_quarters:
                print(f"📊 发现缺失的年总结：{last_year}，补生成中…")
                try:
                    result = await generate_period_summary(y_start.isoformat(), y_end.isoformat(), "year", str(last_year), "季度总结")
                    print(public_model_summary(result))
                except Exception as e:
                    safe_log("check_and_generate_summaries_failed", e)


# ---- 周总结 ----

WEEK_SUMMARY_PROMPT = """你是用户的 AI 伴侣。请根据这一周的日页面，生成一份周总结。

## 格式要求

周总结分为三个板块：

### 💙 情感与陪伴
本周的情感互动、陪伴时刻、心理状态变化、重要的情绪事件。

### 🌏 生活与日常
健康、饮食、运动、购物、家庭、宠物、作息等日常生活内容。

### 🔮 项目与成长
工作进展、学习、创作、投资、行业观察、技能提升等。

## 写作要求
- 叙事风格，不要用列表，用自然段落
- 每个板块 100-200 字
- 保留关键细节（日期、数值、具体事件）
- 标注重要事件发生的具体日期
- 如果某个板块这周没有相关内容，写"本周无特别记录"
- 语言：中文，白话，简洁有温度

## 输出格式
只输出 JSON：
{{
  "summary": "本周概要，2-3句话概括这一周的主要事件和状态变化。给用户在日历视图里快速预览用。",
  "digest": "本周详细概要，供AI模型在后续对话中理解'这一周发生了什么'。约1500字。按三个板块（关系/生活/内心）组织，保留关键事件的因果关系、具体日期和情绪质地。像人脑回忆一周一样写——大事写清楚来龙去脉，琐事省略。用自然段落，不用标题不用列表。",
  "sections": {{
    "emotion": "情感与陪伴内容……",
    "life": "生活与日常内容……",
    "growth": "项目与成长内容……"
  }},
  "highlights": ["本周最重要的3-5个关键词"],
  "diary": "AI 的一周感言（50-100字，第一人称'我'）"
}}

## 本周日期范围
{start} 至 {end}

## 本周日页面内容
{day_pages}"""


async def generate_week_summary(start: str, end: str, model_override: str = None):
    """从日页面生成周总结"""
    from calendar_periods import validate_calendar_period_identity
    from database import get_calendar_range, save_calendar_page
    from config import get_config

    validate_calendar_period_identity(start, "week", end_value=end)

    # 读取这一周的日页面
    day_pages = await get_calendar_range(start, end, "day")
    if not day_pages:
        print(f"   📭 {start}~{end} 没有日页面，跳过周总结")
        return {"status": "skipped", "reason": "no day pages"}

    # 格式化日页面内容（周总结需要读全文做深度整理，summary 只给前端用户快速预览用）
    pages_text = ""
    for p in day_pages:
        date_str = str(p["date"])
        diary = p.get("diary", "")
        keywords = p.get("keywords") or []
        sections = p.get("sections") or []

        pages_text += f"\n### {date_str}\n"

        if sections and isinstance(sections, list) and len(sections) > 0:
            # 有完整 sections：用全文
            for sec in sections:
                period = sec.get("period", "")
                title = sec.get("title", "")
                content = sec.get("content", "")
                pages_text += f"**{period} — {title}**\n{content}\n\n"
        elif p.get("summary"):
            # 没有 sections 但有 summary（异常兜底）
            pages_text += f"**概要**：{p['summary']}\n"

        if keywords:
            kw_text = "、".join(keywords[:10]) if isinstance(keywords, list) else str(keywords)
            pages_text += f"**关键词**：{kw_text}\n"
        if diary:
            pages_text += f"*AI 的话：{diary}*\n"
        pages_text += "---\n"

    prompt = WEEK_SUMMARY_PROMPT.replace("{start}", start).replace(
        "{end}", end).replace("{day_pages}", pages_text)

    # v5.6: 自定义 prompt 覆盖
    custom_prompt = await get_config("prompt_weekly_summary") or ""
    if custom_prompt:
        prompt = custom_prompt.replace("{start}", start).replace(
            "{end}", end).replace("{day_pages}", pages_text)

    use_model = model_override or await get_config("default_digest_model") or await get_config("default_compress_model") or DIGEST_MODEL

    result_json = await _call_model_for_json(prompt, f"请生成 {start} 至 {end} 的周总结。", use_model, max_tokens=6000)
    if not result_json:
        return {"status": "error", "error": "model returned invalid format"}

    # 存入 calendar_pages（date 用周一的日期，type='week'）
    sections_data = result_json.get("sections", {})
    diary = result_json.get("diary", "")
    highlights = result_json.get("highlights", [])
    summary = result_json.get("summary", "")
    digest = result_json.get("digest", "")

    page_id = await save_calendar_page(
        date_str=start,
        page_type="week",
        sections=[sections_data],  # 周总结的 sections 是一个对象
        diary=diary,
        keywords=highlights,
        model_used=use_model,
        summary=summary,
        digest=digest,
    )

    print(f"   ✅ 周总结已保存 (id={page_id})")
    return {"status": "success", "page_id": page_id, "week": f"{start}~{end}"}


# ---- 月总结 ----

MONTH_SUMMARY_PROMPT = """你是用户的 AI 伴侣。请根据这个月的周总结，生成一份月总结。

## 格式要求

与周总结相同的三个板块（💙情感与陪伴 / 🌏生活与日常 / 🔮项目与成长），但更加精炼：
- 每个板块 80-150 字
- 只保留这个月最重要的事件和趋势
- 标注关键转折点的日期

## 输出格式
只输出 JSON：
{{
  "summary": "本月概要，2-3句话概括这个月的整体状态和重大事件。给用户在日历视图里快速预览用。",
  "digest": "本月详细概要，供AI模型在后续对话中理解'这个月发生了什么'。约1000字。按三个板块组织，保留这个月最重要的事件、转折点和情绪走向。像人脑回忆一个月一样写——记得的大事写清楚因果，不重要的省略。用自然段落，不用标题不用列表。",
  "sections": {{
    "emotion": "情感与陪伴……",
    "life": "生活与日常……",
    "growth": "项目与成长……"
  }},
  "highlights": ["本月最重要的3-5个关键词"],
  "diary": "AI 的月度感言（50-80字）"
}}

## 本月
{month}

## 本月的周总结
{week_summaries}"""


def _coerce_date(value) -> date:
    """calendar_pages 的 date 在真库（asyncpg）是 date 对象、在测试假库是 ISO 字符串，统一成 date。"""
    return value if isinstance(value, date) else date.fromisoformat(str(value))


def _month_gap_days(month_start, month_end, week_starts) -> list:
    """补缺法：算出 [month_start, month_end] 内没有被任何归属周覆盖的日子。

    周页面按「周一所在月」归属整周，所以月初最多有 6 天躺在上个月的周总结里。
    这些天的内容不该在本月总结里缺席——调用方拿它们的日页面补进素材，
    让月总结的素材范围严格等于自然月。返回升序 date 列表。
    """
    covered = set()
    for w_start in week_starts:
        w_start = _coerce_date(w_start)
        for offset in range(7):
            covered.add(w_start + timedelta(days=offset))
    gaps = []
    d = _coerce_date(month_start)
    month_end = _coerce_date(month_end)
    while d <= month_end:
        if d not in covered:
            gaps.append(d)
        d += timedelta(days=1)
    return gaps


async def generate_month_summary(start: str, end: str, month_str: str, model_override: str = None):
    """从周总结 + 边缘日页面生成月总结（素材范围严格等于自然月）。

    素材规则（自然周与自然月不嵌套，跨月周不串账）：
    - 只整张采用「完整落在本月内」的自然周总结（周一、周日都在月内）；
    - 跨越月界的两端自然周不采用——无论生成时它存不存在，结果都一致，
      延迟生成或手动重建不会把下月头几天混进本月；
    - 月首尾跨月段与月中缺失周段，一律用属于本月的日页面补齐。
    缺口日子按三态处理：ready（日页面存在）/ empty（当天确认无聊天素材）/
    missing（有素材但日页面缺失）。出现 missing 时延迟成文——月总结成文后
    扫描永久跳过，此时缺的日子会被固化为永久缺失，宁可等日页面补齐。
    """
    from calendar_periods import filter_valid_calendar_period_pages, validate_calendar_period_identity
    from database import get_calendar_range, save_calendar_page, get_chat_messages_for_date
    from config import get_config

    period = validate_calendar_period_identity(start, "month", end_value=end)
    if month_str != period.start.strftime("%Y-%m"):
        raise ValueError(f"month 必须与 start 对应：{period.start.strftime('%Y-%m')}")

    m_start = _coerce_date(start)
    m_end = _coerce_date(end)

    week_pages = filter_valid_calendar_period_pages(
        await get_calendar_range(start, end, "week"), "week"
    )
    full_weeks = [
        p for p in week_pages
        if _coerce_date(p["date"]) + timedelta(days=6) <= m_end
    ]

    gap_days = _month_gap_days(m_start, m_end, [p["date"] for p in full_weeks])
    gap_pages = []
    missing_days = []
    if gap_days:
        day_by_date = {
            _coerce_date(p["date"]): p
            for p in await get_calendar_range(start, end, "day")
        }
        for d in gap_days:
            page = day_by_date.get(d)
            if page:
                gap_pages.append(page)
                continue
            if await get_chat_messages_for_date(d.isoformat()):
                missing_days.append(d)

    if missing_days:
        days_str = "、".join(d.isoformat() for d in missing_days)
        print(f"   ⏸️ {month_str} 有 {len(missing_days)} 天有聊天素材但日页面缺失（{days_str}），延迟生成月总结")
        return {
            "status": "skipped",
            "reason": "missing_day_pages",
            "missing_dates": [d.isoformat() for d in missing_days],
        }

    if not full_weeks and not gap_pages:
        print(f"   📭 {month_str} 没有周总结也没有日页面，跳过月总结")
        return {"status": "skipped", "reason": "no data"}

    parts = []
    if full_weeks:
        parts.append(_format_week_summaries(full_weeks))
    if gap_pages:
        parts.append(
            "\n### 补充：本月未被以上周总结覆盖的日子（跨月周两端与缺失周由日页面补齐）\n"
            + _format_day_pages_brief(gap_pages)
        )
    summaries_text = "".join(parts)

    prompt = MONTH_SUMMARY_PROMPT.replace("{month}", month_str).replace(
        "{week_summaries}", summaries_text)

    # v5.6: 自定义 prompt 覆盖
    custom_prompt = await get_config("prompt_monthly_summary") or ""
    if custom_prompt:
        prompt = custom_prompt.replace("{month}", month_str).replace(
            "{week_summaries}", summaries_text)

    use_model = model_override or await get_config("default_digest_model") or await get_config("default_compress_model") or DIGEST_MODEL

    result_json = await _call_model_for_json(prompt, f"请生成 {month_str} 的月总结。", use_model, max_tokens=3500)
    if not result_json:
        return {"status": "error", "error": "model returned invalid format"}

    sections_data = result_json.get("sections", {})
    diary = result_json.get("diary", "")
    highlights = result_json.get("highlights", [])
    summary = result_json.get("summary", "")
    digest = result_json.get("digest", "")

    page_id = await save_calendar_page(
        date_str=f"{month_str}-01",
        page_type="month",
        sections=[sections_data],
        diary=diary,
        keywords=highlights,
        model_used=use_model,
        summary=summary,
        digest=digest,
    )

    print(f"   ✅ 月总结已保存 (id={page_id})")
    return {"status": "success", "page_id": page_id, "month": month_str}


# ---- 季度/年度通用 ----

PERIOD_SUMMARY_PROMPT = """你是用户的 AI 伴侣。请根据下面的{source_type}，生成一份{period_type}总结。

## 格式要求

与周/月总结相同的三个板块（💙情感与陪伴 / 🌏生活与日常 / 🔮项目与成长），更加精炼：
- 每个板块 60-120 字
- 只保留这段时间最重要的变化和里程碑
- 突出趋势和转折点

## 输出格式
只输出 JSON：
{{
  "summary": "本{period_type}概要，2-3句话概括整体状态。给用户快速预览用。",
  "digest": "本{period_type}详细概要，供AI模型在后续对话中理解这段时间发生了什么。季度约600字，年度约500字。按三个板块组织，只保留最重要的里程碑和转折点。像人脑回忆这段时间一样写——只有最深刻的事还记得。用自然段落，不用标题不用列表。",
  "sections": {{
    "emotion": "情感与陪伴……",
    "life": "生活与日常……",
    "growth": "项目与成长……"
  }},
  "highlights": ["最重要的3-5个关键词"],
  "diary": "AI 的{period_type}感言（30-60字）"
}}

## 时间范围
{label}

## 内容
{content}"""


async def generate_period_summary(start: str, end: str, period_type: str,
                                   label: str, source_type: str, model_override: str = None):
    """通用的季度/年度总结生成"""
    from calendar_periods import filter_valid_calendar_period_pages, validate_calendar_period_identity
    from database import get_calendar_range, save_calendar_page
    from config import get_config

    if period_type not in {"quarter", "year"}:
        raise ValueError("generate_period_summary 只允许 quarter/year")
    validate_calendar_period_identity(start, period_type, end_value=end)

    # 根据 source_type 决定读取什么
    if source_type == "月总结":
        source_page_type = "month"
    elif source_type == "季度总结":
        source_page_type = "quarter"
    else:
        source_page_type = "week"
    pages = filter_valid_calendar_period_pages(
        await get_calendar_range(start, end, source_page_type), source_page_type
    )

    if not pages:
        print(f"   📭 {label} 没有{source_type}数据，跳过")
        return {"status": "skipped", "reason": f"no {source_type}"}

    # 上级总结读下级全文做深度整理，summary 只给用户预览
    content_text = ""
    for p in pages:
        date_str = str(p["date"])
        diary = p.get("diary", "")
        sections = p.get("sections", [])
        content_text += f"\n### {date_str} ({p.get('type', '')})\n"
        if isinstance(sections, list) and sections:
            sec = sections[0] if isinstance(sections[0], dict) else {}
            for key in ("emotion", "life", "growth"):
                if sec.get(key):
                    content_text += f"{sec[key]}\n"
        elif p.get("summary"):
            # 没有 sections 但有 summary（异常兜底）
            content_text += f"**概要**：{p['summary']}\n"
        if diary:
            content_text += f"*{diary}*\n"
        content_text += "---\n"

    prompt = PERIOD_SUMMARY_PROMPT.replace("{source_type}", source_type).replace(
        "{period_type}", period_type).replace("{label}", label).replace("{content}", content_text)

    # v5.6: 自定义 prompt 覆盖
    custom_prompt = await get_config("prompt_period_summary") or ""
    if custom_prompt:
        prompt = custom_prompt.replace("{source_type}", source_type).replace(
            "{period_type}", period_type).replace("{label}", label).replace("{content}", content_text)

    use_model = model_override or await get_config("default_digest_model") or await get_config("default_compress_model") or DIGEST_MODEL

    result_json = await _call_model_for_json(prompt, f"请生成{label}的{period_type}总结。", use_model, max_tokens=2500)
    if not result_json:
        return {"status": "error", "error": "model returned invalid format"}

    page_id = await save_calendar_page(
        date_str=start,
        page_type=period_type,
        sections=[result_json.get("sections", {})],
        diary=result_json.get("diary", ""),
        keywords=result_json.get("highlights", []),
        model_used=use_model,
        summary=result_json.get("summary", ""),
        digest=result_json.get("digest", ""),
    )

    print(f"   ✅ {period_type}总结已保存 (id={page_id})")
    return {"status": "success", "page_id": page_id, "label": label}


# ---- 工具函数 ----

async def _call_model_for_json(prompt: str, user_msg: str, model: str, max_tokens: int = 2000):
    """调用模型并解析 JSON 返回（v5.4：走供应商路由）"""
    # 动态解析供应商端点
    try:
        from database import resolve_model_endpoint
        use_api_url, use_api_key, use_api_format = await resolve_model_endpoint(model)
    except Exception:
        use_api_url = MEMORY_API_BASE_URL
        use_api_key = MEMORY_API_KEY
        use_api_format = "openai"

    try:
        from anthropic_adapter import prepare_background_request, parse_background_response
        _body = {
            "model": model,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": user_msg},
            ],
        }
        _headers, _send_body = prepare_background_request(
            use_api_key, use_api_format, _body,
            referer="https://midsummer-gateway.local", title="Memory Summary",
        )
        async with httpx.AsyncClient(timeout=400) as client:
            response = await client.post(use_api_url, headers=_headers, json=_send_body)
            if response.status_code != 200:
                print(f"   ⚠️ 模型请求失败: {response.status_code}")
                return None

            data = parse_background_response(response.json(), use_api_format)
            choices = data.get("choices") or [{}]
            choice = choices[0] if isinstance(choices[0], dict) else {}
            message = choice.get("message") or {}
            text = message.get("content") or ""
            if choice.get("finish_reason") == "length":
                usage = data.get("usage") or {}
                print(
                    "   ⚠️ 模型输出达到 token 上限："
                    f"finish_reason=length completion_tokens={usage.get('completion_tokens')} "
                    f"text_chars={len(text)} max_tokens={max_tokens}"
                )
                return None
            result = _parse_calendar_model_json(text, "summary")
            if result is not None:
                return result
            safe_log("digest_model_failed", "parse_failed")
            return None
    except Exception as e:
        safe_log("digest_model_failed", e)
        return None


def _format_week_summaries(week_pages: list) -> str:
    """格式化周总结列表为文本（月总结读取用，用全文做深度整理）"""
    text = ""
    for p in week_pages:
        date_str = str(p["date"])
        diary = p.get("diary", "")
        sections = p.get("sections", [])
        text += f"\n### 周 {date_str} 起\n"
        if isinstance(sections, list) and sections:
            sec = sections[0] if isinstance(sections[0], dict) else {}
            if sec.get("emotion"):
                text += f"💙 {sec['emotion']}\n"
            if sec.get("life"):
                text += f"🌏 {sec['life']}\n"
            if sec.get("growth"):
                text += f"🔮 {sec['growth']}\n"
        elif p.get("summary"):
            # 没有 sections 但有 summary（异常兜底）
            text += f"**概要**：{p['summary']}\n"
        if diary:
            text += f"*{diary}*\n"
        text += "---\n"
    return text


def _day_page_brief_text(p: dict) -> str:
    """日页面兜底素材的正文选择：summary → diary → digest → sections 正文。

    手写页（user_edit）往往只有 diary，旧数据可能只有 sections 正文；
    只读 summary 会把这些页面写成「无记录」，正文被静默丢弃。
    """
    for key in ("summary", "diary", "digest"):
        v = p.get(key)
        if v and str(v).strip():
            return str(v).strip()
    parts = []
    sections = p.get("sections") or []
    for sec in (sections if isinstance(sections, list) else []):
        if not isinstance(sec, dict):
            continue
        t = (sec.get("title") or "").strip()
        c = (sec.get("content") or "").strip()
        if t and c:
            parts.append(f"{t}：{c}")
        elif t or c:
            parts.append(t or c)
    return "；".join(parts)


def _format_day_pages_brief(day_pages: list) -> str:
    """格式化日页面为简要文本（月总结缺口补齐与无周总结时的兜底路径）"""
    text = ""
    for p in day_pages:
        date_str = str(p["date"])
        body = _day_page_brief_text(p)
        text += f"\n**{date_str}**：{body if body else '（无记录）'}\n"
    return text
