"""AI domain: course skills, metered DSH client, scoped context, and vertical teaching services."""

from picopg.server.domains.ai.access import AiAccess
from picopg.server.domains.ai.agent import CourseAgent, CourseAgentService
from picopg.server.domains.ai.budget import AiBudget, AiLimited
from picopg.server.domains.ai.context import AiCallContext, bind_ai_context
from picopg.server.domains.ai.course import CourseSkillRepository
from picopg.server.domains.ai.debrief import CourseDebrief, CourseDebriefService
from picopg.server.domains.ai.diagnose import CourseDiagnose, CourseDiagnoseService
from picopg.server.domains.ai.follow import CourseFollow, CourseFollowService
from picopg.server.domains.ai.hint import CourseHint, CourseHintService
from picopg.server.domains.ai.model import CourseAiError, DshModel
from picopg.server.domains.ai.prompt import AiServices

__all__ = [
    "AiAccess",
    "AiBudget",
    "AiCallContext",
    "AiLimited",
    "AiServices",
    "CourseAgent",
    "CourseAgentService",
    "CourseAiError",
    "CourseDebrief",
    "CourseDebriefService",
    "CourseDiagnose",
    "CourseDiagnoseService",
    "CourseFollow",
    "CourseFollowService",
    "CourseHint",
    "CourseHintService",
    "CourseSkillRepository",
    "DshModel",
    "bind_ai_context",
]
