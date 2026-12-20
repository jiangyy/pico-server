"""客户端能用的 prompt。信封是 {prompt, course, input}，input 由 prompt 自己校验。

prompt 是服务端的名字，客户端只选用哪一个；系统提示、课程知识与学习者画像都在服务端拼，客户端带不进来。
ANSWERS 一问一答（/api/v1/ai/answer）；TURNS 是带工具的一轮（/api/v1/ai/turn），run 给出交给模型的那件事。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from picopg.server.domains.ai.agent import CourseAgent, turn_request
from picopg.server.domains.ai.debrief import CourseDebrief, debrief_request
from picopg.server.domains.ai.diagnose import CourseDiagnose, diagnose_request
from picopg.server.domains.ai.follow import CourseFollow, follow_request
from picopg.server.domains.ai.hint import CourseHint, hint_request
from picopg.server.domains.ai.pipeline import validate_course_ids

Learner = dict[str, object] | None


@dataclass(frozen=True)
class Course:
    playground_id: str
    version_id: str


@dataclass(frozen=True, slots=True)
class AiServices:
    """没配置模型时都是 None，客户端用离线回答。"""

    course_agent: CourseAgent | None = None
    course_hint: CourseHint | None = None
    course_diagnose: CourseDiagnose | None = None
    course_follow: CourseFollow | None = None
    course_debrief: CourseDebrief | None = None

    def resolve(self, key: str) -> object | None:
        table: dict[str, object | None] = {
            "course_agent": self.course_agent,
            "course_hint": self.course_hint,
            "course_diagnose": self.course_diagnose,
            "course_follow": self.course_follow,
            "course_debrief": self.course_debrief,
        }
        return table.get(key)


@dataclass(frozen=True)
class Prompt:
    #: Server 上提供它的服务。
    service: str
    #: 校验 input，交给 run；坏的 input 抛 ValueError。
    parse: Callable[[Course | None, object], object]
    run: Callable[[object, Course | None, object, Learner], dict[str, object]]
    #: 要不要课程；要时 course 必须给出。
    course: bool = True
    #: 带本课那一片过程画像；diagnose 只管定位错误，不要。
    process: bool = False


def _in(course: Course | None, value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("input must be an object")
    assert course is not None
    return {"playgroundId": course.playground_id, "versionId": course.version_id, **value}


def _program_input(course: Course | None, value: object) -> str:
    if course is not None or not isinstance(value, str) or not 1 <= len(value) <= 4096:
        raise ValueError("python.ask requires a short question and null course")
    return value


def _media_input(course: Course | None, value: object) -> dict[str, object]:
    if not isinstance(value, dict) or value.get("operation") not in ("describe", "draw", "speak"):
        raise ValueError("invalid media operation")
    _program_input(course, value.get("prompt"))
    if value["operation"] == "describe":
        image = value.get("image")
        if (
            not isinstance(image, str)
            or len(image) > 2_000_000
            or not re.fullmatch(
                r"data:image/png;base64,iVBORw0KGgo[A-Za-z0-9+/]*={0,2}", image
            )
        ):
            raise ValueError("expected a small PNG")
        if set(value) != {"operation", "prompt", "image"}:
            raise ValueError("unexpected image fields")
    elif set(value) != {"operation", "prompt"}:
        raise ValueError("unexpected media fields")
    return value


ANSWERS: dict[str, Prompt] = {
    "python.media": Prompt(
        "course_agent",
        course=False,
        parse=_media_input,
        run=lambda agent, _course, task, _learner: agent.model.media(task),  # type: ignore[attr-defined]
    ),
    "python.ask": Prompt(
        "course_agent",
        course=False,
        parse=_program_input,
        run=lambda agent, _course, question, _learner: {
            "text": agent.model.ask([  # type: ignore[attr-defined]
                {"role": "system", "content": "请用适合小学生的语言简短、安全地回答问题。"},
                {"role": "user", "content": question},
            ])
        },
    ),
    "coach.hint": Prompt(
        "course_hint",
        process=True,
        parse=lambda course, value: hint_request(_in(course, value))[2:],
        run=lambda hint, course, parsed, learner: hint.hint(  # type: ignore[attr-defined]
            course.playground_id,  # type: ignore[union-attr]
            course.version_id,  # type: ignore[union-attr]
            *parsed,  # type: ignore[misc]
            learner,
        ),
    ),
    "coach.follow": Prompt(
        "course_follow",
        process=True,
        parse=lambda course, value: follow_request(_in(course, value))[2],
        run=lambda follow, course, parsed, learner: follow.follow(  # type: ignore[attr-defined]
            course.playground_id,  # type: ignore[union-attr]
            course.version_id,  # type: ignore[union-attr]
            parsed,
            learner,
        ),
    ),
    "coach.diagnose": Prompt(
        "course_diagnose",
        parse=lambda course, value: diagnose_request(_in(course, value))[2],
        run=lambda diagnose, course, parsed, _learner: diagnose.diagnose(  # type: ignore[attr-defined]
            course.playground_id,  # type: ignore[union-attr]
            course.version_id,  # type: ignore[union-attr]
            parsed,
        ),
    ),
    "coach.debrief": Prompt(
        "course_debrief",
        process=True,
        parse=lambda course, value: debrief_request(_in(course, value))[2],
        run=lambda debrief, course, parsed, learner: debrief.debrief(  # type: ignore[attr-defined]
            course.playground_id,  # type: ignore[union-attr]
            course.version_id,  # type: ignore[union-attr]
            parsed,
            learner,
        ),
    ),
}

_COURSE_TURN = Prompt(
    "course_agent",
    parse=lambda _course, value: turn_request(value),
    run=lambda agent, course, parsed, learner: agent.course(  # type: ignore[attr-defined]
        course.playground_id,  # type: ignore[union-attr]
        course.version_id,  # type: ignore[union-attr]
        parsed,
        learner,
    ),
)

TURNS: dict[str, Prompt] = {
    "course.agent": _COURSE_TURN,
    "coach.agent": _COURSE_TURN,
    "pico.tutor": Prompt(
        "course_agent",
        course=False,
        parse=lambda _course, value: turn_request(value),
        run=lambda agent, _course, parsed, learner: agent.tutor(parsed, learner),  # type: ignore[attr-defined]
    ),
}


def ai_request(
    prompts: Mapping[str, Prompt], value: object
) -> tuple[str, Prompt, Course | None, object]:
    if not isinstance(value, dict) or set(value) != {"prompt", "course", "input"}:
        raise ValueError("body must contain prompt, course and input")
    name = value["prompt"]
    prompt = prompts.get(name) if isinstance(name, str) else None
    if prompt is None:
        raise ValueError(f"unknown prompt {name!r}")
    course = _course_of(value["course"])
    if prompt.course and course is None:
        raise ValueError(f"prompt {name} needs a course")
    return name, prompt, course, prompt.parse(course, value["input"])


def _course_of(value: object) -> Course | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"playgroundId", "versionId"}:
        raise ValueError("course must contain playgroundId and versionId")
    playground_id, version_id = validate_course_ids(
        value["playgroundId"], value["versionId"]
    )
    return Course(playground_id, version_id)
