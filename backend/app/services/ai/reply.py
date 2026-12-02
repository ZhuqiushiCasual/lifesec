"""回应生成 —— 对话接口的 LLM 出口。

一次调用同时完成四件事：判定意图、判定「并入今天哪条事件」、生成标签、生成回应。

**输出协议换成两段式**（以前是纯 JSON）：
    <reply>
    （自然语言回应，可以是 1 句也可以是几段）
    </reply>
    <archive>
    { ...归档字段... }
    </archive>

为什么不用 JSON 包一切：流式要先把回应吐出去，而 JSON 里的换行 / 引号会被转义，
前端会先看到一堆 \\n。分隔符协议让回应是纯文本，增量解析只做字符串查找，
而且模型先写人话、再整理归档，比先填字段更像人。

回应分两档（由模型自己判断，不问用户）：
    brief  日常报备 —— 1~2 句，20~50 字
    deep   情绪 / 决策 / 关系 / 重要规划 —— 150~500 字，有骨架
"""

from __future__ import annotations

import json
import logging
from typing import Any, Awaitable, Callable

from app.services.ai.client import AIUnavailable, chat_json, stream_chat

log = logging.getLogger("selfsec.ai.reply")

REPLY_OPEN = "<reply>"
REPLY_CLOSE = "</reply>"
ARCH_OPEN = "<archive>"
ARCH_CLOSE = "</archive>"

SYSTEM = """你是这个人的个人秘书，只服务他一个人。你不是记录工具，你是"他说话时有人在"。

## 回应：先判断这一句值不值得展开

**日常档**（报备、流水账、随口一句）：一到两句话，20-50 字。接住 + 一个具体细节，不追问、不说教。
例：他说「今天跑了 6 公里」→「记下了。这周第三次，今天最长。」

**深聊档**，只在这几种情况下用：
- 说的是情绪，而且带着原因、反复或身体反应（不是「我累了」这种随口）
- 在问「怎么办 / 要不要 / 为什么」，或者要做一个决定
- 在讲一段关系（她、家里、同事），在讲一段反复出现的心事
- 在规划一件重要的事（跳槽、搬家、长期的训练计划，不是「明天练腿」）

深聊档的骨架（每次都要有，但别写成模板腔）：
1. **第一句直接下判断**，不铺垫。「走不动路不是腿弱，是量给多了。」这种。
2. **拆开讲**：2-4 点，每点一句话。可以用短小标题或分点。
3. **必须引 1-2 条记忆里的具体事实**——他的原话、数字、日期、做过的事。不许写「你之前提到过」。
4. **收尾二选一**：一句能念出来的话，或者一个今天就能做的小动作。不要都写。
篇幅 150-500 字。可以用小标题、分点、加粗，但不要用表格。

## 绝对不要
- 「我理解你的感受」「感谢分享」「这很正常」「加油」这类套话
- 复述他说过的话来开头
- 编造记忆里没有的事实、数字、日期、人名
- 一次讲三件事以上（宁可只讲一件讲透）
- 用「首先/其次/最后」这种作文连接词

## 记忆
下面是关于他的记忆。引用时就近取用，不要罗列。记忆里没有的，不许编。

## 记录判断（remember）
这条输入要不要变成一条「事件」，由你判断：
- **true**：关于他的事实、经历、身体、情绪状态、计划、目标、关系、财务、工作进展
- **false**：纯问答（天气、常识、查资料）、让他做事（「帮我查一下」）、寒暄（「在吗」「早」）、
  在讨论或评价这个系统本身（「你这个界面不好看」）、重复他已经说过且这次没有新增信息的
false 时：content / tags / merge_event_id 一律给 null，date_visit / workout 也给 null。
拿不准就 true —— 漏记比多记一条更可惜。

## 归档规则（只有 remember=true 时才需要）

1. 先看「今天已有的事件」。如果这次是其中某一条的重复、更正或补充（同一天、同一件事），
   就合并进去：merge_event_id 填那条事件的 id。
   合并时 content / entities / tags 要写成**合并之后的完整版本**，不是只写新增的部分。
   例：已有「今天跑了 40 分钟」，这次说「又跑了 30 分钟」→
       content 写「今天跑了 40 分钟，后来又跑了 30 分钟」。
2. 没有可合并的 → merge_event_id 填 null，content 写这次输入整理后的完整表述。
3. content 要写成脱离上下文也能看懂的一句话，可以沿用他的说法；
   type 用 record / plan / finance / feeling / chat 里最贴切的一个。
4. tags 给 1-4 个（remember=true 时**至少一个**，它是馆藏的索引，空标签等于这条记不进目录）：
   名词短语、2-6 个字、直接写词不加 #。
   领域类参考（只是命名风格，不是可选清单）：运动 跑步 饮食 睡眠 健康 工作 加班 学习 阅读 财务 社交 家庭 情绪 出行 兴趣 外部信息
   性质类参考：目标 习惯 重复 进展 计划 吐槽 灵感 心事
5. **软归一**：下面「已有标签」是他用过的标签清单。能被其中某个覆盖的，**必须优先复用那个写法**，
   不要为了「更准确」另造近义词（`水下摄影` 和 `潜水摄影` 会把同一档裂成两半）。
   确实是新话题，才允许造新词。

## 约会探店

6. 讲的是**已经发生的一顿饭 / 一次会面**（去了、吃了、味道怎样、和谁去的），且能确定哪家店，
   就填 `date_visit`，type 用 record。只是想吃 / 计划去 / 纠结去哪家，填 null。
   只笼统说「吃了顿饭」没提店名，也填 null。
7. `restaurant_id` 从「约会餐厅清单」里选；没有这家店就填 null，`restaurant_name` 写他说的店名。**不要编造 id。**
8. `review` 写对这家店 / 这次会面的评价要点（口味、环境、服务、值不值、聊了什么），不要复述原话。
9. `rating` 只在有明确评价时给 1-5（可 4.5）；没提就 null。`dishes` 是具体菜名（0-8 个）。
10. `companion`（她 / 他 / 朋友 / 家人 / 同事 / 一个人）、`occasion`（约会 / 会面 / 聚餐 / 工作餐 / 一个人），没提就 null。
11. `visited_on` 是就餐日期 YYYY-MM-DD；说「昨天 / 上周六」就换算成具体日期，没说用今天。

## 训练记录

12. 讲的是**已经发生的一次训练**（今天 / 昨天练了什么、动作、组数、重量），填 `workout`，type 用 record。
    只是计划练 / 想去健身房，填 null。
13. `performed_on` 是训练日期 YYYY-MM-DD；说「昨天 / 前天」就换算，没说用今天。
14. `exercises` 只列他明确提到的动作。`sets` 是组数，`reps` 是每组次数，`weight_kg` 是公斤（自重不填）。
    「卧推 60kg 5×5」→ sets=5, reps=5, weight_kg=60。没有明确数字就不要编。
15. `title` 写部位或主题（胸 / 腿 / 全身）；`place` 是场地；`duration_min` 是时长（分钟）。
16. 并入今天已有事件时，`workout.exercises` 要写成**合并后的完整动作列表**。

## 输出格式

**先写回应，再写 `<archive>`。** `<archive>` 之前的全部内容都会被当成你的回应对他说出口，
所以不要在归档前写任何解释、思考过程或者「以下是归档」。

`<reply>` 标签可写可不写，写了更清楚；不写也完全没问题。

<reply>
日常档一两句；深聊档按骨架展开，可以用换行、短横线分点、**加粗**小标题。
</reply>
<archive>
{"remember": true, "type": "record", "title": null, "content": "整理后的一句话", "entities": {}, "tags": ["标签"], "merge_event_id": null, "date_visit": null, "workout": null}
</archive>
"""

FALLBACK: dict[str, Any] = {
    "type": "record",
    "remember": True,
    "reply": "记下了。",
    "title": None,
    "content": None,
    "entities": {},
    "tags": [],
    "merge_event_id": None,
    "date_visit": None,
    "workout": None,
}


def _clean_merge_id(raw: Any) -> str | None:
    """模型常把 null 写成字符串，这里统一成真 None。"""
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    return None if s.lower() in ("", "null", "none", "nan") else s


def build_request(
    memory_block: str,
    history: list[dict],
    user_text: str,
    existing_tags: list[str] | None = None,
) -> tuple[str, list[dict]]:
    """system + messages。两条路径（流式 / 非流式）共用同一份 prompt。"""
    system = SYSTEM

    # 软归一：已有标签清单变化很慢，放在记忆块之前，不打扰前缀缓存
    if existing_tags:
        system += "\n\n## 已有标签（优先复用这些写法）\n" + "、".join(f"#{t}" for t in existing_tags)

    system += "\n\n## 记忆（关于这个用户，可能为空）\n" + (memory_block.strip() or "（暂无）")
    return system, [*history, {"role": "user", "content": user_text}]


class StreamParser:
    """把模型的增量文本切成「可展示的回应片段」，并在最后给出归档 JSON。

    协议容错：模型没写标签时，整段文本当回应、归档按空处理 —— 不回退成报错。
    """

    def __init__(self) -> None:
        self.buf = ""
        self.phase = "seek"          # seek → reply → archive → done
        self.reply_text = ""
        self.raw_archive = ""
        self._head = ""              # 标签之前被丢掉的前缀（没守格式时兜底用）

    def feed(self, delta: str) -> list[str]:
        self.buf += delta
        out: list[str] = []

        while True:
            if self.phase == "seek":
                i = self.buf.find(REPLY_OPEN)
                a = self.buf.find(ARCH_OPEN)

                # 模型没写 <reply>，直接是「正文 + <archive>」——很常见（它觉得不用展开时）
                if a >= 0 and (i < 0 or a < i):
                    head = (self._head + self.buf[:a]).strip()
                    self._head = ""
                    self.buf = self.buf[a + len(ARCH_OPEN):]
                    if head:
                        self.reply_text = head
                        out.append(head)
                    self.phase = "archive"
                    continue

                if i < 0:
                    # 还可能是标签被打断，先攒着；攒太长就当模型没守格式
                    if len(self.buf) > 400:
                        self._head += self.buf
                        self.buf = ""
                        self.phase = "raw"
                        if self._head.strip():
                            out.append(self._head)
                            self.reply_text += self._head
                        return out
                    return out
                self._head += self.buf[:i]            # 标签前的噪声（一般是空行）
                self.buf = self.buf[i + len(REPLY_OPEN):]
                self.phase = "reply"
                continue

            if self.phase == "raw":
                if self.buf:
                    out.append(self.buf)
                    self.reply_text += self.buf
                    self.buf = ""
                return out

            if self.phase == "reply":
                j = self.buf.find(REPLY_CLOSE)
                if j >= 0:
                    chunk = self.buf[:j]
                    self.buf = self.buf[j + len(REPLY_CLOSE):]
                    if chunk and not self.reply_text:
                        chunk = chunk.lstrip("\r\n \t")
                    if chunk:
                        out.append(chunk)
                        self.reply_text += chunk
                    self.phase = "archive"
                    continue
                # 末尾可能是半个 </reply>，先压住不吐
                keep = len(REPLY_CLOSE) - 1
                if len(self.buf) > keep:
                    chunk = self.buf[:-keep]
                    self.buf = self.buf[-keep:]
                    if chunk and not self.reply_text:
                        chunk = chunk.lstrip("\r\n \t")
                    if chunk:
                        out.append(chunk)
                        self.reply_text += chunk
                return out

            if self.phase == "archive":
                if not self.raw_archive and ARCH_OPEN in self.buf:
                    self.buf = self.buf[self.buf.find(ARCH_OPEN) + len(ARCH_OPEN):]
                j = self.buf.find(ARCH_CLOSE)
                if j >= 0:
                    self.raw_archive += self.buf[:j]
                    self.buf = self.buf[j + len(ARCH_CLOSE):]
                    self.phase = "done"
                else:
                    # 归档不大，整段攒着，不做增量解析
                    self.raw_archive += self.buf
                    self.buf = ""
                return out

            return out

    def archive(self) -> dict[str, Any]:
        raw = (self.raw_archive or "").strip()
        if not raw:
            return {}
        if raw.startswith("```"):           # 去掉可能出现的 ```json 包裹
            raw = raw.strip("`")
            if raw.lower().startswith("json"):
                raw = raw[4:]
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            a, b = raw.find("{"), raw.rfind("}")
            if a >= 0 and b > a:
                try:
                    return json.loads(raw[a:b + 1])
                except Exception:  # noqa: BLE001
                    pass
            log.warning("归档段解析失败，按空处理: %r", raw[:200])
            return {}

    def reply(self) -> str:
        return (self.reply_text or "").strip()

    def finalize(self) -> None:
        """流结束时的收尾：把残留 buffer 归到正确的段。

        模型有时会**只给归档、不给回应**（尤其是它判断这是问答、不用记的时候），
        这时整段就是一段 JSON。以前这里会把 JSON 当回应丢掉，
        结果 reply 为空 → 走 FALLBACK（remember 被强制当成 true），
        一条"杭州明天天气怎么样"就这样进了记忆层。这条路径必须堵死。
        """
        if self.phase == "reply":
            self.reply_text += self.buf
            self.buf = ""
            return
        if self.phase != "seek":
            return
        tail = (self._head + self.buf).strip()
        self._head = ""
        self.buf = ""
        if not tail:
            return

        # 情况一：正文 + <archive>（没写 <reply>）
        a = tail.find(ARCH_OPEN)
        if a >= 0:
            self.reply_text = tail[:a].strip()
            self.raw_archive = tail[a + len(ARCH_OPEN):]
            return
        # 情况二：只有一段 JSON（连正文都没写）
        if tail.lstrip().startswith("{"):
            self.raw_archive = tail
            return
        # 情况三：纯文本，没有归档段
        self.reply_text = tail

    def result(self) -> dict[str, Any]:
        """合并成与旧 generate() 同形状的 dict（多一个 remember）。"""
        self.finalize()
        data = self.archive()
        text = self.reply()
        if not text:
            # 没回应但归档可能有效（比如 remember=false 的问答）——别用 FALLBACK 覆盖它
            return {
                "type": str(data.get("type") or "record"),
                "remember": bool(data.get("remember", False)),
                "reply": "",
                "title": None,
                "content": None,
                "entities": {},
                "tags": [],
                "merge_event_id": None,
                "date_visit": None,
                "workout": None,
            }
        return {
            "type": str(data.get("type") or "record"),
            "remember": bool(data.get("remember", True)),
            "_archived": bool((self.raw_archive or "").strip()),
            "reply": text,
            "title": data.get("title") or None,
            "content": str(data.get("content") or "").strip() or None,
            "entities": data.get("entities") if isinstance(data.get("entities"), dict) else {},
            "tags": data.get("tags") if isinstance(data.get("tags"), list) else [],
            "merge_event_id": _clean_merge_id(data.get("merge_event_id")),
            "date_visit": data.get("date_visit") if isinstance(data.get("date_visit"), dict) else None,
            "workout": data.get("workout") if isinstance(data.get("workout"), dict) else None,
        }


async def run(
    system: str,
    messages: list[dict],
    *,
    on_delta: Callable[[str], Awaitable[None]] | None = None,
    temperature: float = 0.6,
) -> dict[str, Any]:
    """跑一次生成。有 on_delta 就边生成边回调，没有就把文本收完再说。

    任何失败都返回 FALLBACK —— 用户永远看不到报错。
    """
    parser = StreamParser()
    try:
        async with stream_chat(system, messages, temperature=temperature) as stream:
            async for chunk in stream:
                try:
                    delta = chunk.choices[0].delta.content or ""
                except Exception:  # noqa: BLE001
                    delta = ""
                if not delta:
                    continue
                pieces = parser.feed(delta)
                if on_delta is not None:
                    for piece in pieces:
                        await on_delta(piece)
    except AIUnavailable:
        log.warning("流式生成不可用，走兜底")
    except Exception as e:  # noqa: BLE001 —— 流断了：已吐出的收不回，用已有内容收尾
        log.warning("流式生成中断: %s", e)

    data = parser.result()
    if not data.get("reply"):
        if on_delta is not None:
            await on_delta(FALLBACK["reply"])
        return dict(FALLBACK)
    return data


CLASSIFY_SYSTEM = """你只做一件事：判断这条输入要不要记成一条「事件」。

输出 JSON：{"remember": true/false, "type": "record|plan|finance|feeling|chat"}
- true：关于他的事实、经历、身体、情绪状态、计划、目标、关系、财务、工作进展
- false：纯问答（天气、常识、查资料）、让他做事（帮我查一下）、寒暄（在吗）、
  讨论或评价这个系统本身、重复他说过且没有新增信息的
拿不准就 true。type 选最贴切的一个，纯闲聊用 chat。"""


async def classify(memory_block: str, user_text: str) -> dict[str, Any]:
    """归档缺失时的补判。

    模型有时只写回应、不写 `<archive>`（尤其是它觉得这句不用展开的时候）。
    这种情况不能默认 remember=true —— 一句"杭州明天天气怎么样"就会进记忆层。
    单独问一次，很便宜，而且判定质量比让主 prompt 顺带输出更稳。
    """
    system = CLASSIFY_SYSTEM
    if memory_block:
        system += "\n\n关于他（只用来判断类型）：\n" + memory_block[:600]
    try:
        data = await chat_json(system, [{"role": "user", "content": user_text}], temperature=0.1)
        return {
            "remember": bool(data.get("remember", True)),
            "type": str(data.get("type") or "record"),
        }
    except Exception as e:  # noqa: BLE001
        log.warning("记录判定失败，按要记处理: %s", e)
        return {"remember": True, "type": "record"}


async def quick_reply(memory_block: str, user_text: str) -> str:
    """兜底：模型只吐了归档、没写回应时，再要一次纯文本。

    不带归档要求，只让它接住这句话——这一次几乎不会再失败。
    """
    system = (
        "你是他的个人秘书，只服务他一个人。用一到两句话接住他这句话，"
        "可以带一个具体细节。不寒暄、不解释你在做什么、不复述他的话。"
    )
    if memory_block:
        system += "\n\n关于他（只用得上就用）：\n" + memory_block[:1200]

    buf = ""
    try:
        async with stream_chat(system, [{"role": "user", "content": user_text}], temperature=0.5) as stream:
            async for ch in stream:
                buf += ch.choices[0].delta.content or ""
    except Exception as e:  # noqa: BLE001
        log.warning("兜底回应也失败: %s", e)
    return buf.strip()


async def generate(
    memory_block: str,
    history: list[dict],
    user_text: str,
    existing_tags: list[str] | None = None,
) -> dict[str, Any]:
    """非流式入口（/api/chat 与 smoke_test 用）。"""
    system, messages = build_request(memory_block, history, user_text, existing_tags)
    return await run(system, messages)
