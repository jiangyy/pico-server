"""The teacher's review drafts: read and save the draft of one Submission, then publish it as one round."""

from __future__ import annotations

import secrets
from collections.abc import Mapping
from typing import TYPE_CHECKING
from urllib.parse import unquote

from picopg.server.review.comments import CommentError
from picopg.server.submissions.reader import SubmissionError, SubmissionNotFound

if TYPE_CHECKING:
    from picopg.server.app import PicoRequestHandler

_ROOT = ["", "api", "v1", "teacher", "submissions"]


def dispatch_teacher_reviews(handler: PicoRequestHandler, path: str) -> bool:
    parts = path.split("/")
    if parts[:5] != _ROOT or len(parts) not in (7, 8) or parts[6] != "review" or not parts[5]:
        return False
    if len(parts) == 8 and parts[7] != "publish":
        return False
    try:
        identity = handler.authenticated_replica()
        if identity is None:
            handler.error(401, "auth.required", "valid Session required")
            return True
        teacher = identity.principal_id
        students = handler.server.class_rosters.directory().students_of(teacher)
        submission = handler.server.submissions.get_for(unquote(parts[5]), students)
        drafts = handler.server.review_drafts
        request = submission.request.record_id
        if len(parts) == 8:
            if handler.command != "POST":
                handler.error(405, "method.not_allowed", "method not allowed")
                return True
            draft = drafts.get(teacher, request)
            if draft is None or not draft.items:
                raise CommentError("there is nothing to publish")
            positions = handler.server.comments.publish(
                submission.principal_id, submission.playground_id, teacher,
                submission.submission_id, submission.request, submission.revision,
                draft.items, f"p-{secrets.token_hex(6)}",
            )
            drafts.clear(teacher, request)
            handler.send_json(201, {"published": len(positions)})
            return True
        if handler.command == "GET":
            draft = drafts.get(teacher, request)
            handler.send_json(200, {"draft": None if draft is None else draft.value()}, (("Cache-Control", "no-store"),))
        elif handler.command == "POST":
            body = handler.read_json()
            if not isinstance(body, Mapping) or set(body) != {"comments"}:
                raise CommentError("body must contain comments")
            handler.send_json(200, {"draft": drafts.save(teacher, request, body["comments"]).value()})
        else:
            handler.error(405, "method.not_allowed", "method not allowed")
    except SubmissionNotFound as error:
        handler.error(404, "submission.not_found", str(error))
    except (CommentError, SubmissionError) as error:
        handler.error(400, "review.invalid", str(error))
    return True
