"""OpenAI 兼容的聊天模型：一问一答（JSON 输出）与带工具的一步。"""
from __future__ import annotations

import json
from collections.abc import Callable
from contextvars import ContextVar
from typing import Protocol
from urllib.request import Request, urlopen

from picopg.server.common.validation import is_int


class Meter(Protocol):
    """模型的每一次调用都经过它：调用前放行（不放行就抛错），调用后记下用了多少 token。"""

    def charge(self) -> None: ...

    def spend(self, tokens: int) -> None: ...


class CourseAiError(Exception):
    pass


class ClientGone(Exception):
    """提问的客户端已经断开：不再调用模型，也不换下一个模型。不是模型失败。"""


#: 这次请求的客户端走了没有：HTTP 层设上，模型每次发请求前、流式每到一段时问它。没设时（离线评测）当作一直在。
client_gone: ContextVar[Callable[[], bool] | None] = ContextVar("picopg_ai_client_gone", default=None)


def _gone() -> bool:
    check = client_gone.get()
    return check is not None and check()


class ChatModel(Protocol):
    def complete(self, messages: list[dict[str, str]]) -> str: ...


class ToolModel(Protocol):
    def step(
        self, messages: list[dict[str, object]], tools: list[dict[str, object]],
        on_text: Callable[[str], None] | None = None,
    ) -> dict[str, object]: ...


class _Interrupted(Exception):
    """on_text 自己抛出的异常（例如客户端断开），原样交还调用方，不算模型失败。"""

    def __init__(self, error: BaseException) -> None:
        super().__init__(str(error))
        self.error = error


class OpenAiCompatibleChatModel:
    def __init__(self, base_url: str, model: str, api_key: str | None = None, effort: str | None = None) -> None:
        if not base_url.startswith(("http://", "https://")) or not model:
            raise ValueError("AI base URL must be HTTP(S) and model must be non-empty")
        self.url = f"{base_url.rstrip('/')}/chat/completions"
        self.model = model
        self.api_key = api_key
        self.effort = effort
        # 预算：每一次真正发出的请求都先过它、再记账；没接时（离线评测）不限。
        self.meter: Meter | None = None

    def complete(self, messages: list[dict[str, str]]) -> str:
        content = self._message({
            "messages": messages,
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
        }, timeout=45).get("content")
        if not isinstance(content, str) or not content.strip():
            raise CourseAiError("model returned no content")
        return content

    def step(
        self, messages: list[dict[str, object]], tools: list[dict[str, object]],
        on_text: Callable[[str], None] | None = None,
    ) -> dict[str, object]:
        """一次带工具的补全，返回 assistant 消息（content、tool_calls、reasoning_content）。
        给了 on_text 时流式请求，正文每到一段就交给它。"""
        request: dict[str, object] = {"messages": messages, "temperature": 0.3}
        if tools:
            request["tools"] = tools
        if self.effort:
            request["reasoning_effort"] = self.effort
        if on_text is None:
            return self._message(request, timeout=120)
        try:
            return self._stream(request, on_text, timeout=120)
        except _Interrupted as interrupted:
            raise interrupted.error from None

    def _request(self, request: dict[str, object]) -> Request:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        body = json.dumps({"model": self.model, **request}, ensure_ascii=False).encode("utf-8")
        return Request(self.url, body, headers, method="POST")

    def _charge(self) -> None:
        if self.meter is not None:
            self.meter.charge()

    def _spent(self, usage: object, request: dict[str, object], answer: str) -> None:
        """有 usage 按它记；provider 不报用量时按字符估（约 3 个字符一个 token），不能因此不计费。"""
        if self.meter is None:
            return
        if isinstance(usage, dict) and is_int(usage.get("total_tokens")):
            self.meter.spend(usage["total_tokens"])
        else:
            self.meter.spend((len(json.dumps(request, ensure_ascii=False)) + len(answer)) // 3)

    def _message(self, request: dict[str, object], *, timeout: float) -> dict[str, object]:
        if _gone():
            raise ClientGone()
        self._charge()
        try:
            with urlopen(self._request(request), timeout=timeout) as response:
                raw = response.read().decode("utf-8")
        except Exception as error:
            raise CourseAiError("model request failed") from error
        # 先记账再解析：答得不合格的回复也已经花了钱。
        try:
            reply = json.loads(raw)
        except ValueError as error:
            self._spent(None, request, raw)
            raise CourseAiError("model returned invalid JSON") from error
        self._spent(reply.get("usage") if isinstance(reply, dict) else None, request, raw)
        try:
            message = reply["choices"][0]["message"]
        except Exception as error:
            raise CourseAiError("model request failed") from error
        if not isinstance(message, dict):
            raise CourseAiError("model returned no message")
        if isinstance(reply.get("usage"), dict):
            message["usage"] = reply["usage"]
        return message

    def _stream(self, request: dict[str, object], on_text: Callable[[str], None], *, timeout: float) -> dict[str, object]:
        content: list[str] = []
        reasoning: list[str] = []
        calls: dict[int, dict[str, object]] = {}
        usage: dict[str, object] | None = None
        if _gone():
            raise ClientGone()
        self._charge()
        try:
            with urlopen(self._request({**request, "stream": True, "stream_options": {"include_usage": True}}), timeout=timeout) as response:
                for raw in response:
                    line = raw.decode("utf-8").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    # 有的 provider 用空的 data 行保活：跳过，不当作坏数据。
                    if not data:
                        continue
                    # 推理阶段没有正文要写回，靠写不出发现不了断开：每到一段问一次，走了就关掉上游连接。
                    if _gone():
                        raise _Interrupted(ClientGone())
                    chunk = json.loads(data)
                    if isinstance(chunk.get("usage"), dict):
                        usage = chunk["usage"]
                    for choice in chunk.get("choices") or []:
                        delta = choice.get("delta") or {}
                        text = delta.get("content")
                        if isinstance(text, str) and text:
                            content.append(text)
                            try:
                                on_text(text)
                            except Exception as error:
                                raise _Interrupted(error) from error
                        thought = delta.get("reasoning_content")
                        if isinstance(thought, str):
                            reasoning.append(thought)
                        for call in delta.get("tool_calls") or []:
                            _merge_call(calls, call)
        except _Interrupted:
            self._spent(usage, request, "".join(content))
            raise
        except Exception as error:
            self._spent(usage, request, "".join(content))
            raise CourseAiError("model request failed") from error
        self._spent(usage, request, "".join(content))
        message: dict[str, object] = {"role": "assistant", "content": "".join(content)}
        if calls:
            message["tool_calls"] = [calls[index] for index in sorted(calls)]
        if reasoning:
            message["reasoning_content"] = "".join(reasoning)
        if usage is not None:
            message["usage"] = usage
        return message


def _merge_call(calls: dict[int, dict[str, object]], delta: dict[str, object]) -> None:
    """流式的工具调用按 index 分片到达：id 与名字给一次，参数一段段拼起来。"""
    slot = calls.setdefault(int(delta.get("index") or 0), {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
    if isinstance(delta.get("id"), str):
        slot["id"] = delta["id"]
    function = delta.get("function") or {}
    target = slot["function"]
    assert isinstance(target, dict)
    for key in ("name", "arguments"):
        if isinstance(function.get(key), str):
            target[key] += function[key]


class FallbackModel:
    """按顺序尝试多个模型：一个报 CourseAiError（连不上、没返回内容）就换下一个。

    流式 step 已经给学生发出片段之后才失败的，不再换下一个模型：重讲一遍比失败更糟。
    """

    def __init__(self, models: list[OpenAiCompatibleChatModel]) -> None:
        if not models:
            raise ValueError("fallback needs at least one model")
        self.models = models
        # 最近一次是哪个模型答的；评测结果按它记模型。
        self.answered: str | None = None

    def complete(self, messages: list[dict[str, str]]) -> str:
        last: CourseAiError | None = None
        self.answered = None
        for model in self.models:
            try:
                content = model.complete(messages)
            except CourseAiError as error:
                last = error
                continue
            self.answered = getattr(model, "model", None)
            return content
        raise CourseAiError("all configured models failed") from last

    def step(
        self,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
        on_text: Callable[[str], None] | None = None,
    ) -> dict[str, object]:
        last: CourseAiError | None = None
        self.answered = None
        spoke = [False]

        def speaking(text: str) -> None:
            spoke[0] = True
            on_text(text)  # type: ignore[misc]

        for model in self.models:
            try:
                message = model.step(messages, tools, None if on_text is None else speaking)
            except CourseAiError as error:
                # 学生已经看到这个模型说的一半：换下一个模型会从头重讲一遍，不如如实失败。
                if spoke[0]:
                    raise
                last = error
                continue
            self.answered = getattr(model, "model", None)
            return message
        raise CourseAiError("all configured models failed") from last
