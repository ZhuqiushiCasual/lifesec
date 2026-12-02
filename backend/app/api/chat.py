"""对话接口 —— 系统唯一入口。"""

import json

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import async_session, get_db
from app.models.user import User
from app.schemas.api import ChatRequest, ChatResponse
from app.services import agent
from app.services.deps import get_current_user

router = APIRouter(prefix="/api/chat", tags=["chat"])


@router.post("", response_model=ChatResponse)
async def chat(
    req: ChatRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ChatResponse:
    result = await agent.handle(db, user, req.content)
    return ChatResponse(**result)


@router.post("/stream")
async def chat_stream(req: ChatRequest, user: User = Depends(get_current_user)) -> StreamingResponse:
    """流式对话：回应边生成边吐（SSE），落库在最后一次性完成。

    自己开 session：请求依赖里的那个会在响应开始后关闭，撑不到流结束。
    事件格式（每条一行 `data:`）：
        {"event":"delta","text":"…"}   文本增量
        {"event":"done","data":{…}}    落库结果，形状与 POST /api/chat 相同
    """
    user_id = user.id

    async def gen():
        async with async_session() as db:
            db_user = await db.get(User, user_id)
            if db_user is None:
                yield 'data: {"event":"error","message":"user not found"}\n\n'
                return
            try:
                async for ev in agent.handle_stream(db, db_user, req.content):
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
            except Exception as e:  # noqa: BLE001 —— 流已经开了，只能以事件形式收尾
                yield f'data: {json.dumps({"event": "error", "message": str(e)[:200]}, ensure_ascii=False)}\n\n'

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",   # 有反代时别缓冲，不然流式会变成一次性
            "Connection": "keep-alive",
        },
    )

