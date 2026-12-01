"""助教的过程画像：本课的概念他以前怎么教的。

放在系统提示的最后，前面的稳定部分仍能命中前缀缓存（与课内对话的画像同一处规矩）。
"""

from __future__ import annotations

from collections.abc import Mapping

LEGEND = "碰到过＝只见过这个点；教过＝以前教过并且他自己解开了；独立用对过＝在助教没教过它的题里自己做对了，而且之后没再卡住。"


def process_section(learner: Mapping[str, object] | None, use: str) -> str:
    """use 是这一轮怎么用这份画像的一句提示，各提示词自己写。"""
    text = learner.get("process") if isinstance(learner, Mapping) else None
    if not isinstance(text, str) or not text.strip():
        return ""
    return f"\n\n## 这个学生在这门课上的过程\n{LEGEND}\n{use}\n{text.strip()}"
