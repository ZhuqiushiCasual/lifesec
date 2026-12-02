"""对话接口的核心编排。

    意图路由 → 组装 Context（五个 Block）→ 生成回应 + 归档决定
             → 落窗口（我说的原话）→ 合并/新建事件 → 落待办 → 落回应
             → 记忆迭代时钟（档迭代 / 画像迭代，幂等）

回应与归档由同一次生成完成：意图判定、字段抽取、标签生成、
以及「并入今天哪条事件」本来就是同一个理解的不同侧面，拆开会让模型重复理解同一句话，
也会出现"回应说合并了、归档却新建了一条"这种自相矛盾。

三条入口共用同一套归档：
    handle()        非流式（/api/chat，脚本与 smoke_test）
    handle_stream() 流式（/api/chat/stream，前端）—— 边生成边吐字，落库在最后一次性完成

「这条值不值得记」由模型判断（archive.remember）。不值得记的消息仍然进窗口，
但不产生事件、不产生卡片 —— 闲聊和指令不该污染记忆层。

记忆侧的迭代（档摘要 / 画像）不在这条路径里，它由 lifecycle 的三个时钟驱动。
"""

from __future__ import annotations

import logging
from typing import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.event import TYPE_FEELING, TYPE_FINANCE, TYPE_PLAN, TYPE_RECORD, Event
from app.models.message import KIND_REPLY, KIND_USER, ROLE_ME, ROLE_SECRETARY, Message
from app.models.plan import Plan
from app.models.user import User
from app.services import date_visits, fitness, records
from app.services.ai import reply as ai_reply
from app.services.ai.client import AIUnavailable, stream_chat
from app.services.memory import context as ctx_builder
from app.services.memory import library as mem_library
from app.services.memory import lifecycle

log = logging.getLogger("selfsec.agent")

VALID_TYPES = {TYPE_RECORD, TYPE_PLAN, TYPE_FINANCE, TYPE_FEELING, "chat"}

# 情绪词：命中即认为这次输入主要是在表达情绪，提示模型优先接住
FEELING_WORDS = (
    "累", "难过", "焦虑", "烦", "压力", "不开心", "失落", "崩溃", "委屈", "孤独",
    "失眠", "想哭", "撑不住", "没意思", "迷茫", "害怕",
)

CARD_TITLE = {
    TYPE_RECORD: "已记录",
    TYPE_PLAN: "待办",
    TYPE_FINANCE: "已记账",
}


def route(content: str) -> tuple[str, str]:
    """本地预路由。返回 (intent, hint)。intent 只用于提示，不是最终类型。"""
    if any(w in content for w in FEELING_WORDS):
        return "feeling", "这条输入像是在表达情绪：先接住，不评价、不建议、不说教。"
    return "record", ""


def _build_card(
    etype: str,
    event: Event,
    plan: Plan | None,
    merged: bool,
    workout=None,
    workout_lines: list[str] | None = None,
) -> dict | None:
    """卡片是窗口里唯一的结构化输出——它把「并到哪儿了、贴了什么标签」露出来。"""
    tags = event.tags or []

    if workout is not None:
        return {
            "kind": "workout",
            "title": workout.title or "训练",
            "lines": list(workout_lines or []),
            "meta": {
                "event_id": event.id,
                "workout_id": workout.id,
                "tags": tags,
                "place": workout.place,
                "duration_min": workout.duration_min,
                "merged": merged,
            },
        }

    if plan is not None:
        return {
            "kind": "plan",
            "title": plan.title,
            "lines": ["待办"],
            "meta": {"plan_id": plan.id, "event_id": event.id, "tags": tags},
        }

    if etype in CARD_TITLE:
        entities = event.entities or {}
        lines = [f"{k}：{v}" for k, v in list(entities.items())[:5]]
        if merged:
            lines.insert(0, f"并入 {event.recorded_at:%H:%M} 那条记录")
        return {
            "kind": "record",
            "title": "已并入今天的记录" if merged else CARD_TITLE[etype],
            "lines": lines,
            "meta": {
                "event_id": event.id,
                "tags": tags,
                "merged": merged,
                "merged_count": event.merged_count,
            },
        }

    return None  # feeling / chat 不产生卡片


async def _prepare(db: AsyncSession, user: User, content: str):
    """组装 Context + 构造 prompt。流式与非流式共用。"""
    _, hint = route(content)
    ctx = await ctx_builder.build(db, user, content, hint=hint)

    # 已有标签清单一并给它 —— 标签的"软归一"：优先复用已有写法（设计文档 4.5）
    existing = await mem_library.existing_tags(db, user.id)
    system, messages = ai_reply.build_request(
        ctx.memory_block, ctx.history, content, existing_tags=existing
    )
    return ctx, existing, system, messages


async def _persist(db: AsyncSession, user: User, content: str, ctx, data: dict) -> dict:
    """落库：事件（可选）→ 我说的 → 探店 / 训练 → 待办 → 它说的。"""
    remember = bool(data.get("remember", True))
    etype = data["type"] if data["type"] in VALID_TYPES else TYPE_RECORD

    # 1. 事件：只有 remember=true 才落。模型判 false 的（问答 / 指令 / 寒暄）只进窗口
    event: Event | None = None
    merged = False
    if remember:
        event, merged = await records.apply(
            db,
            user,
            content=data["content"] or content,
            etype=etype,
            entities=data.get("entities") or {},
            tags=records.clean_tags(data.get("tags")),
            merge_id=data.get("merge_event_id"),
            candidates=ctx.candidates,
        )

    # 2. 我说的这条：原样进窗口（时间点 = created_at），指向它归入的事件
    db.add(
        Message(
            user_id=user.id,
            role=ROLE_ME,
            kind=KIND_USER,
            content=content,
            ref_event_id=event.id if event is not None else None,
        )
    )
    await db.flush()

    # 3. 探店 / 训练 / 待办：都挂在事件上，没有事件就不可能有它们
    visit = None
    workout = None
    workout_lines: list[str] = []
    plan = None
    if event is not None:
        visit = await date_visits.apply(
            db,
            user,
            event,
            data.get("date_visit"),
            content=content,
            restaurants=ctx.restaurants,
        )
        workout, workout_lines = await fitness.apply(
            db, user, event, data.get("workout"), content=content
        )
        if etype == TYPE_PLAN and data.get("title"):
            plan = Plan(
                user_id=user.id,
                title=str(data["title"])[:255],
                ref_event_id=event.id,
                kind="todo",
                source="chat",
            )
            db.add(plan)
            await db.flush()

    # 4. 它的回应：挂在同一条事件上（没事件就只挂消息），卡片带标签与合并信息
    card = _build_card(etype, event, plan, merged, workout, workout_lines) if event is not None else None
    if card is not None and visit is not None:
        card["meta"]["date_visit"] = {
            "id": visit.id,
            "restaurant_id": visit.restaurant_id,
            "restaurant_name": visit.restaurant_name,
            "visited_on": visit.visited_on.isoformat(),
            "rating": visit.rating,
        }

    msg = Message(
        user_id=user.id,
        role=ROLE_SECRETARY,
        kind=KIND_REPLY,
        content=data["reply"],
        card=card,
        ref_event_id=event.id if event is not None else None,
    )
    db.add(msg)
    await db.commit()
    await db.refresh(msg)

    return {
        "reply": msg.content,
        "card": card,
        "message_id": msg.id,
        "event_id": event.id if event is not None else None,
        "merged": merged,
        "remembered": event is not None,
        "date_visit_id": visit.id if visit is not None else None,
        "restaurant_id": visit.restaurant_id if visit is not None else None,
        "workout_id": workout.id if workout is not None else None,
    }


async def _tick(db: AsyncSession, user_id: str) -> None:
    """记忆迭代时钟（每 10 轮档迭代 / 每 20 轮画像迭代；每日兜底在调度器里）。

    幂等由 job_runs 保证；没到条件时内部直接返回。失败不影响本次回应。
    """
    try:
        await lifecycle.tick(db, user_id)
    except Exception as e:  # noqa: BLE001
        log.warning("记忆迭代失败: %s", e)


async def handle(db: AsyncSession, user: User, content: str) -> dict:
    """处理一次用户输入（非流式），返回 {reply, card, message_id, event_id, merged, remembered}。"""
    ctx, existing, system, messages = await _prepare(db, user, content)
    # 刻意走 generate() 而不是 run()：它是这条路径的公开入口，
    # smoke_test 与脚本都注入它（假模型），换成 run() 会让注入静默失效
    data = await ai_reply.generate(ctx.memory_block, ctx.history, content, existing_tags=existing)
    if not data.pop("_archived", True):
        # 模型没写归档：补一次判定，别让"天气怎么样"这种进记忆层
        cls = await ai_reply.classify(ctx.memory_block, content)
        data["remember"] = cls["remember"]
        data["type"] = cls["type"]
    if not data.get("reply"):
        data["reply"] = await ai_reply.quick_reply(ctx.memory_block, content) or ai_reply.FALLBACK["reply"]
    result = await _persist(db, user, content, ctx, data)
    await _tick(db, user.id)
    return result


async def handle_stream(db: AsyncSession, user: User, content: str) -> AsyncIterator[dict]:
    """流式处理一次输入。

    yield 两类事件（前端按 SSE 消费）：
        {"event": "delta", "text": "..."}   回应文本增量
        {"event": "done",  "data": {...}}   落库结果（与 /api/chat 返回同形）
    """
    ctx, _existing, system, messages = await _prepare(db, user, content)
    parser = ai_reply.StreamParser()
    emitted = False

    try:
        async with stream_chat(system, messages) as stream:
            async for chunk in stream:
                try:
                    delta = chunk.choices[0].delta.content or ""
                except Exception:  # noqa: BLE001
                    delta = ""
                if not delta:
                    continue
                for piece in parser.feed(delta):
                    emitted = True
                    yield {"event": "delta", "text": piece}
    except AIUnavailable:
        log.warning("流式生成不可用，走兜底")
    except Exception as e:  # noqa: BLE001 —— 流断了：已吐出的收不回，用已有内容收尾
        log.warning("流式生成中断: %s", e)

    data = parser.result()
    if not data.pop("_archived", True):
        cls = await ai_reply.classify(ctx.memory_block, content)
        data["remember"] = cls["remember"]
        data["type"] = cls["type"]
    if not data.get("reply"):
        # 模型只给了归档、没写回应（常见于它判断这条不用记的问答）：
        # 再要一次纯文本。**保留它的 remember 判断**，不要用 FALLBACK 覆盖。
        text = await ai_reply.quick_reply(ctx.memory_block, content)
        data["reply"] = text or ai_reply.FALLBACK["reply"]
        if not emitted:
            yield {"event": "delta", "text": data["reply"]}

    result = await _persist(db, user, content, ctx, data)
    await _tick(db, user.id)
    yield {"event": "done", "data": result}
