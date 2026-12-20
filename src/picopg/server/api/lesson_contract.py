"""The live-lesson wire contract (error codes, seats), shared by the teacher's lesson routes and the classroom routes."""

from __future__ import annotations

from collections.abc import Mapping

from picopg.server.domains.live.broker import MessageTooLarge, Seat
from picopg.server.domains.live.published import LessonConflict
from picopg.server.domains.live.runs import LessonError
from picopg.server.domains.live.service import LessonInClass, LessonNotFound, NotTheTeacher
from picopg.server.domains.live.stage import (
    NotPresenting,
    StaleConnection,
    Unclaimed,
    ViewTooLarge,
)
from picopg.server.platform.http.context import HttpExchange
from picopg.server.platform.http.router import ErrorMap
from picopg.server.platform.persistence.packages import PackageError, PackageNotFound
from picopg.server.platform.validation import require_non_blank_text

LESSON_ERRORS: ErrorMap = {
    LessonError: (400, "lesson.invalid"),
    NotTheTeacher: (403, "lesson.forbidden"),
    LessonNotFound: (404, "lesson.not_found"),
    PackageError: (404, "lesson.missing", "work unavailable"),
    PackageNotFound: (404, "lesson.missing", "work unavailable"),
    LessonInClass: (409, "lesson.in_class"),
    LessonConflict: (409, "lesson.conflict"),
    NotPresenting: (409, "lesson.superseded"),
    StaleConnection: (409, "lesson.reconnected"),
    Unclaimed: (409, "lesson.unclaimed"),
    MessageTooLarge: (413, "lesson.message_too_large"),
    ViewTooLarge: (413, "lesson.view_too_large"),
}


def parse_seat(raw: object, prefix: str = "") -> Seat:
    if not isinstance(raw, Mapping):
        raise LessonError("expected seat")
    return Seat(
        require_non_blank_text(
            raw.get("principalId"), f"{prefix}principalId", error_type=LessonError
        ),
        require_non_blank_text(raw.get("replicaId"), f"{prefix}replicaId", error_type=LessonError),
    )


def read_object(req: HttpExchange) -> dict[str, object]:
    body = req.read_json()
    if not isinstance(body, dict):
        raise LessonError("expected object")
    return body
