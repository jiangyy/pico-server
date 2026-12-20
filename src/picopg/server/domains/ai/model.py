"""模型、多步循环与工具排队都在 DSH 服务里（learn-python 的 apps/ai）；这里只是它的客户端，管额度与提问的人还在不在。"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Literal, Protocol
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from picopg.server.domains.ai.context import client_gone, is_current_client_gone
from picopg.server.platform.validation import is_int

__all__ = [
    "ANSWER_SECONDS",
    "ClientGone",
    "CourseAiError",
    "DshModel",
    "Meter",
    "Model",
    "SILENCE_SECONDS",
    "Thinking",
    "TurnModel",
    "client_gone",
]

#: 一问一答最久等多久。
ANSWER_SECONDS = 120
#: 一轮里 DSH 服务每秒写一个空行；这么久一点动静都没有就是它不在了。
SILENCE_SECONDS = 30
#: 开口前先推理多少。
Thinking = Literal["off", "low", "high"]


class Meter(Protocol):
    """模型的每一次调用都经过它：调用前放行（不放行就抛错），调用后记下用了多少 token。"""

    def charge(self) -> None: ...
    def spend(self, tokens: int) -> None: ...


class CourseAiError(Exception):
    pass


class ClientGone(Exception):
    """提问的客户端已经断开：不再调用模型。不是模型失败。"""


class Model(Protocol):
    def answer(self, messages: list[dict[str, object]], *, thinking: Thinking) -> str:
        """一问一答；第一条消息是系统提示。"""
        ...


class TurnModel(Model, Protocol):
    def turn(self, task: dict[str, object]) -> Iterator[dict[str, object] | None]:
        """一轮：逐帧交出（见 learn-python 的 teaching/api/model.ts），None 是心跳。"""
        ...

    def reply(self, key: str, reply: dict[str, object]) -> bool:
        """交回一帧的回信；那一轮已经结束时为 False。"""
        ...


class DshModel:
    def __init__(self, url: str, meter: Meter | None = None) -> None:
        if not url.startswith(("http://", "https://")):
            raise ValueError("PICOPG_AI_URL must be HTTP(S)")
        self.url = url.rstrip("/")
        # 没接额度时（离线评测）不限。
        self.meter = meter
        # 最近一次是哪个模型答的；离线评测的结果按它记。
        self.answered: str | None = None

    def answer(self, messages: list[dict[str, object]], *, thinking: Thinking) -> str:
        return self._answer("/answer", messages, thinking)

    def ask(self, messages: list[dict[str, object]]) -> str:
        """学生程序的一问一答：用哪个模型由 DSH 服务另定。"""
        return self._answer("/ask", messages, "off")

    def _answer(self, path: str, messages: list[dict[str, object]], thinking: Thinking) -> str:
        if is_current_client_gone():
            raise ClientGone()
        self._charge()
        system, *rest = messages
        task = {"system": system["content"], "messages": rest, "thinking": thinking}
        try:
            with self._post(path, task, ANSWER_SECONDS) as response:
                reply = json.loads(response.read())
            text, tokens = reply["text"], reply["tokens"]
            self.answered = reply["model"]
        except Exception as error:
            raise CourseAiError("model request failed") from error
        # 答得不合格的回复也已经花了钱：先记账再检查。
        self._spend(tokens if is_int(tokens) and tokens > 0 else _estimate(task, text))
        if not text.strip():
            raise CourseAiError("model returned no content")
        return text

    def turn(self, task: dict[str, object]) -> Iterator[dict[str, object] | None]:
        # 想到一半就断开的一步没有用量：按字符估，不能因此不计费。
        asking, said = False, ""
        try:
            with self._post("/turn", task, SILENCE_SECONDS) as response:
                for line in response:
                    if is_current_client_gone():
                        raise ClientGone()
                    frame = json.loads(line) if line.strip() else None
                    kind = None if frame is None else frame["type"]
                    # 浏览器回了这一帧模型才开始想：不放行就不把它交出去。
                    if kind == "step":
                        self._charge()
                        asking, said = True, ""
                    elif kind == "retry":
                        # 重试也是一次模型调用；断掉的那次说了多少照估。
                        if said:
                            self._spend(_estimate(task, said))
                        self._charge()
                        said = ""
                    elif kind == "text":
                        said += frame["text"]
                    elif kind == "said":
                        self._spend(frame["tokens"] or _estimate(task, said))
                        asking = False
                    yield frame
        except (OSError, ValueError, KeyError) as error:
            raise CourseAiError("model request failed") from error
        finally:
            if asking:
                self._spend(_estimate(task, said))

    def reply(self, key: str, reply: dict[str, object]) -> bool:
        try:
            with self._post("/reply", {"key": key, "reply": reply}, SILENCE_SECONDS):
                return True
        except HTTPError as error:
            if error.code == 410:
                return False
            raise CourseAiError("model request failed") from error
        except OSError as error:
            raise CourseAiError("model request failed") from error

    def media(self, task: dict[str, object]) -> dict[str, object]:
        if is_current_client_gone():
            raise ClientGone()
        self._charge()
        try:
            with self._post("/media", task, ANSWER_SECONDS) as response:
                reply = json.loads(response.read(4_100_000))
            if not isinstance(reply, dict):
                raise ValueError("bad response")
        except Exception as error:
            raise CourseAiError("media service unavailable") from error
        if reply.get("unsupported") is True:
            return {"unsupported": True}
        tokens = reply.get("tokens")
        self._spend(
            tokens if is_int(tokens) and tokens > 0 else max(1, len(str(task["prompt"])) // 3)
        )
        field = "text" if task["operation"] == "describe" else "data"
        value = reply.get(field)
        limit = 4096 if field == "text" else 4_000_000
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise CourseAiError("invalid media response")
        return {field: value}

    def _post(self, path: str, value: dict[str, object], timeout: float):  # type: ignore[no-untyped-def]
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        req = Request(self.url + path, body, {"Content-Type": "application/json"}, method="POST")
        return urlopen(req, timeout=timeout)

    def _charge(self) -> None:
        if self.meter is not None:
            self.meter.charge()

    def _spend(self, tokens: int) -> None:
        if self.meter is not None:
            self.meter.spend(tokens)


def _estimate(task: dict[str, object], text: str) -> int:
    """约 3 个字符一个 token。"""
    return (len(json.dumps(task, ensure_ascii=False)) + len(text)) // 3
