"""DeepSeek 客户端 —— 系统唯一的模型出口。

两处调用（对话 / 摘要）都从这里走，方便统一控制模型、温度与失败兜底。
"""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from functools import lru_cache
from typing import Any

from openai import AsyncOpenAI

from app.config import settings

log = logging.getLogger("selfsec.ai")


@lru_cache(maxsize=1)
def get_client() -> AsyncOpenAI:
    return AsyncOpenAI(api_key=settings.openai_api_key, base_url=settings.openai_base_url)


class AIUnavailable(RuntimeError):
    """模型不可用（未配置 key / 调用失败）——调用方应降级而不是报错给用户。"""


async def chat_json(system: str, messages: list[dict], *, temperature: float = 0.3) -> dict[str, Any]:
    """调用模型并解析 JSON。失败抛 AIUnavailable，由调用方兜底。"""
    if not settings.openai_api_key:
        raise AIUnavailable("OPENAI_API_KEY 未配置")

    try:
        resp = await get_client().chat.completions.create(
            model=settings.openai_model,
            messages=[{"role": "system", "content": system}, *messages],
            temperature=temperature,
            response_format={"type": "json_object"},
        )
        raw = resp.choices[0].message.content or "{}"
        return json.loads(raw)
    except Exception as e:  # noqa: BLE001 —— 任何失败都降级，不让用户看到报错
        log.warning("模型调用失败: %s", e)
        raise AIUnavailable(str(e)) from e


@asynccontextmanager
async def stream_chat(system: str, messages: list[dict], *, temperature: float = 0.6):
    """流式对话。**每次请求用自己的连接，用完就关。**

    不复用全局 client 是有代价也有理由的：流式请求被客户端中途取消时
    （浏览器切页、curl 管道关闭），httpx 池里的连接会处于半死状态，
    下一次请求复用它就会"秒回空流"——表现为连着两条消息都走兜底，
    而且不带任何异常。独立连接把这个问题从根上去掉，代价只是每次多一次 TLS 握手。

    刻意**不开** response_format=json_object：流式输出里回应是纯文本、
    后面才是归档 JSON，用分隔符协议分开（见 ai/reply.py 的 StreamParser）。
    """
    if not settings.openai_api_key:
        raise AIUnavailable("OPENAI_API_KEY 未配置")

    client = AsyncOpenAI(
        api_key=settings.openai_api_key,
        base_url=settings.openai_base_url,
        timeout=120.0,
    )
    stream = None
    try:
        stream = await client.chat.completions.create(
            model=settings.openai_model,
            messages=[{"role": "system", "content": system}, *messages],
            temperature=temperature,
            stream=True,
        )
        yield stream
    except AIUnavailable:
        raise
    except Exception as e:  # noqa: BLE001
        log.warning("流式调用失败: %s", e)
        raise AIUnavailable(str(e)) from e
    finally:
        # 这里用 BaseException：客户端取消时抛的是 CancelledError，不是 Exception
        if stream is not None:
            try:
                await stream.close()
            except BaseException:  # noqa: BLE001
                pass
        try:
            await client.close()
        except BaseException:  # noqa: BLE001
            pass
