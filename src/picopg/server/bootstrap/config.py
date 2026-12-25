"""命令行与环境变量之外的服务器配置：绑定、账号、提交仓库、令牌与 AI。"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import secrets
from pathlib import Path
from typing import TextIO

from picopg.server.domains.ai import (
    AiBudget,
    AiServices,
    CourseAgentService,
    CourseDebriefService,
    CourseDiagnoseService,
    CourseFollowService,
    CourseHintService,
    CourseSkillRepository,
    DshModel,
)
from picopg.server.domains.auth.model import PrincipalAccount, PrincipalSession
from picopg.server.domains.submissions.git_tags import GitSubmissionTagWriter
from picopg.server.domains.submissions.worker import SubmissionTagWriter
from picopg.server.platform.persistence.packages import FilePackageStore

logger = logging.getLogger("picopg.server")


def _parse_pair(value: str) -> tuple[str, str]:
    if "=" not in value:
        raise ValueError(f"--binding expects LOG_ID=ACCESS, got {value!r}")
    log_id, _, access = value.partition("=")
    log_id = log_id.strip()
    access = access.strip()
    if not log_id:
        raise ValueError(f"--binding expects non-empty logId in {value!r}")
    if access not in ("read", "append"):
        raise ValueError(
            f"--binding access for {log_id!r} must be 'read' or 'append', got {access!r}"
        )
    return log_id, access


def load_bindings(pairs: list[str], config_path: Path | None) -> list[tuple[str, str]]:
    bindings = [_parse_pair(item) for item in pairs]
    if config_path is None:
        return bindings
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError("binding config must be a JSON array of [logId, access] pairs")
    for entry in raw:
        if (
            not isinstance(entry, list)
            or len(entry) != 2
            or not isinstance(entry[0], str)
            or not entry[0]
            or entry[1] not in ("read", "append")
        ):
            raise ValueError(
                f"binding config entry must be [logId, 'read'|'append'], got {entry!r}"
            )
        bindings.append((entry[0], entry[1]))
    return bindings


def load_principals(path: Path | None) -> tuple[list[PrincipalSession], list[PrincipalAccount]]:
    if path is None:
        return [], []
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError("principal config must be a JSON array")
    sessions: list[PrincipalSession] = []
    accounts: list[PrincipalAccount] = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("principal entry must be an object")
        if "accessCode" in item:
            required = {"principalId", "accessCode"}
            allowed = required | {"capabilities"}
            if not required.issubset(item) or not set(item).issubset(allowed):
                raise ValueError("account entry must contain principalId and accessCode")
            capabilities = item.get("capabilities", [])
            if not isinstance(capabilities, list) or any(
                not isinstance(value, str) for value in capabilities
            ):
                raise ValueError("principal capabilities must be an array of strings")
            accounts.append(
                PrincipalAccount.create(item["principalId"], item["accessCode"], capabilities)
            )
            continue
        required = {"principalId", "replicaId", "token"}
        allowed = required | {"grants", "capabilities"}
        if not required.issubset(item) or not set(item).issubset(allowed):
            raise ValueError("principal entry must contain principalId, replicaId and token")
        grants = item.get("grants", [])
        if not isinstance(grants, list):
            raise ValueError("principal grants must be an array")
        mapped: dict[str, str] = {}
        for grant in grants:
            if (
                not isinstance(grant, list)
                or len(grant) != 2
                or not isinstance(grant[0], str)
                or not grant[0]
                or grant[1] not in ("read", "append")
            ):
                raise ValueError("principal grant must be [logId, 'read'|'append']")
            if grant[0] in mapped:
                raise ValueError(f"duplicate principal grant for {grant[0]!r}")
            mapped[grant[0]] = grant[1]
        capabilities = item.get("capabilities", [])
        if not isinstance(capabilities, list) or any(
            not isinstance(value, str) for value in capabilities
        ):
            raise ValueError("principal capabilities must be an array of strings")
        sessions.append(
            PrincipalSession.create(
                item["principalId"], item["replicaId"], item["token"], mapped, capabilities
            )
        )
    if len({session.token for session in sessions}) != len(sessions):
        raise ValueError("principal tokens must be unique")
    if len({(session.principal_id, session.replica_id) for session in sessions}) != len(sessions):
        raise ValueError("principal Replica identities must be unique")
    if len({account.principal_id for account in accounts}) != len(accounts):
        raise ValueError("principal accounts must be unique")
    if len({account.access_code for account in accounts}) != len(accounts):
        raise ValueError("principal access codes must be unique")
    return sessions, accounts


def load_principal_sessions(path: Path | None) -> list[PrincipalSession]:
    sessions, accounts = load_principals(path)
    if accounts:
        raise ValueError("principal config contains bootstrap accounts")
    return sessions


def load_submission_tag_writer(path: Path | None) -> SubmissionTagWriter | None:
    if path is None:
        return None
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or any(
        not isinstance(playground_id, str)
        or not playground_id
        or not isinstance(repository, str)
        or not repository
        for playground_id, repository in raw.items()
    ):
        raise ValueError("submission repository config must map non-empty playground IDs to paths")
    repositories = {
        playground_id: (path.parent / repository).resolve()
        if not Path(repository).is_absolute()
        else Path(repository)
        for playground_id, repository in raw.items()
    }
    return GitSubmissionTagWriter(repositories)


def claim_data_directory(data_dir: Path) -> TextIO:
    """一份数据只能有一个 Server：两个进程各按自己内存里的头追加，日志就断了，下次谁也打不开。拿着返回的文件，进程一结束锁就放开。"""
    data_dir.mkdir(parents=True, exist_ok=True)
    held = open(data_dir / "server.lock", "a", encoding="utf-8")
    try:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        held.close()
        raise ValueError(f"another server is already using {data_dir}") from None
    return held


def load_token(data_dir: Path, argument: str | None) -> str:
    configured = os.environ.get("PICOPG_REPLICA_TOKEN") or argument
    if configured:
        return configured
    path = data_dir / "replica.token"
    if path.exists():
        token = path.read_text(encoding="utf-8").strip()
        if not token:
            raise RuntimeError(f"replica token is empty: {path}")
        return token
    data_dir.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        output.write(token + "\n")
        output.flush()
        os.fsync(output.fileno())
    logger.info("generated replica token at %s", path)
    return token


def load_ai_budget() -> AiBudget:
    """PICOPG_AI_HOURLY：每个账号每小时的模型请求数（默认 120）；PICOPG_AI_BACKGROUND_HOURLY：其中后台助教最多用多少（省略时 2/3）；PICOPG_AI_DAILY_TOKENS：全站每天的 token 上限。"""
    def positive(name: str, allow_zero: bool = False) -> int | None:
        value = os.environ.get(name)
        if not value:
            return None
        if not value.isdigit() or int(value) < (0 if allow_zero else 1):
            kind = "non-negative" if allow_zero else "positive"
            raise ValueError(f"{name} must be a {kind} integer")
        return int(value)

    return AiBudget(
        positive("PICOPG_AI_HOURLY") or 120,
        positive("PICOPG_AI_DAILY_TOKENS"),
        background_per_hour=positive("PICOPG_AI_BACKGROUND_HOURLY", allow_zero=True),
    )


def load_ai_model(budget: AiBudget | None = None) -> DshModel | None:
    """PICOPG_AI_URL：DSH 服务的地址（learn-python 的 apps/ai）；用哪个模型、Key 是什么都配在那边。"""
    url = os.environ.get("PICOPG_AI_URL")
    return DshModel(url, budget) if url else None


def load_ai_services(budget: AiBudget, package_root: Path) -> AiServices:
    model = load_ai_model(budget)
    if model is None:
        return AiServices()
    skills = _course_skills(package_root)
    return AiServices(
        course_agent=CourseAgentService(model, skills),
        course_hint=CourseHintService(model, skills),
        course_diagnose=CourseDiagnoseService(model, skills),
        course_follow=CourseFollowService(model, skills),
        course_debrief=CourseDebriefService(model, skills),
    )


def _course_skills(package_root: Path | None) -> CourseSkillRepository:
    packages = None if package_root is None else FilePackageStore(package_root)
    return CourseSkillRepository(packages)
