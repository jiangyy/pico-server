"""What a class is being shown right now: the latest value of each part, in memory.

The server does not read the parts. The teacher's page writes them whole, so a duplicate changes nothing,
and a seat that joins or comes back gets the latest values instead of the steps that led to them.
"""

from __future__ import annotations

import json
import secrets
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field

from picopg.server.live.runs import LessonError

#: 一节课此刻全部公开状态加起来最多这么大。
MAX_VIEW_BYTES = 16 * 1024 * 1024


class NotPresenting(LessonError):
    """拿着旧凭证的页面：这节课已经由另一个页面在讲。"""


class Unclaimed(LessonError):
    """没有页面在讲，例如服务器重启过：重新接手再整份发来。"""


class ViewTooLarge(LessonError):
    pass


@dataclass(slots=True)
class _View:
    presenter: str | None = None
    seq: int = 0
    version: int = 0
    #: 每一片的版本和 JSON；写成 null 的就是收走了，留着它，跟着看的人才知道它没了。
    parts: dict[str, tuple[int, str]] = field(default_factory=dict)


class LessonViews:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._views: dict[str, _View] = {}

    def claim(self, run_id: str) -> str:
        """换这个页面来讲：之前那个页面再写就是 NotPresenting。"""
        with self._lock:
            view = self._views.setdefault(run_id, _View())
            view.presenter, view.seq = secrets.token_hex(12), 0
            return view.presenter

    def write(self, run_id: str, presenter: str, seq: int, parts: Mapping[str, object]) -> bool:
        """seq 不比上次大的是迟到或重复的一份，不再写；返回有没有变。"""
        encoded = {key: json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")) for key, value in parts.items()}
        with self._lock:
            view = self._views.get(run_id)
            if view is None or view.presenter is None:
                raise Unclaimed("nobody is presenting this lesson")
            if not secrets.compare_digest(view.presenter.encode(), presenter.encode()):
                raise NotPresenting("another page is presenting this lesson")
            if seq <= view.seq:
                return False
            changed = {key: text for key, text in encoded.items() if view.parts.get(key, (0, "null"))[1] != text}
            size = sum(len(text.encode()) for text in ({key: text for key, (_, text) in view.parts.items()} | changed).values())
            if size > MAX_VIEW_BYTES:
                raise ViewTooLarge("the lesson shows more than the server keeps")
            view.seq = seq
            if not changed:
                return False
            view.version += 1
            view.parts.update({key: (view.version, text) for key, text in changed.items()})
            return True

    def since(self, run_id: str, version: int) -> tuple[int, str]:
        """这一版以后变了的片，拼成一个 JSON 对象；从 0 起就是整份。"""
        with self._lock:
            view = self._views.get(run_id)
            if view is None:
                return 0, "{}"
            changed = (
                f"{json.dumps(key, ensure_ascii=False)}:{text}"
                for key, (at, text) in view.parts.items() if at > version and not (version == 0 and text == "null")
            )
            return view.version, "{" + ",".join(changed) + "}"

    def drop(self, run_id: str) -> None:
        with self._lock:
            self._views.pop(run_id, None)
