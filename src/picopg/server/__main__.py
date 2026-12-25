"""CLI entrypoint for picopg server."""

from __future__ import annotations

import argparse
import logging
import os
import resource
from pathlib import Path

from picopg.server.bootstrap.app import build_server
from picopg.server.bootstrap.config import (
    claim_data_directory,
    load_ai_budget,
    load_ai_services,
    load_bindings,
    load_principals,
    load_submission_tag_writer,
    load_token,
)
from picopg.server.domains.ai.access import AiAccess
from picopg.server.domains.telemetry.client_log import write_client_log_to

logger = logging.getLogger("picopg.server")


def build_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="PicoPG replica server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--token")
    parser.add_argument(
        "--binding",
        action="append",
        default=[],
        metavar="LOG_ID=ACCESS",
        help="Expose LOG_ID with ACCESS in {read, append}; repeat per Log.",
    )
    parser.add_argument(
        "--binding-config",
        type=Path,
        help="Path to a JSON file of [[logId, access], ...] bindings.",
    )
    parser.add_argument(
        "--principal-config",
        type=Path,
        help="JSON array of principal sessions with grants and/or semantic capabilities.",
    )
    parser.add_argument(
        "--submission-repositories",
        type=Path,
        help="JSON object mapping playground IDs to Git repository paths.",
    )
    parser.add_argument(
        "--insecure-cookies",
        action="store_true",
        help="Allow browser Session cookies over local HTTP; never use in production.",
    )
    return parser.parse_args(argv)


#: 每台设备有一两路一直开着的事件流；用完描述符，连保存都会失败。
OPEN_FILES = 65536


def raise_open_file_limit() -> None:
    """系统给的默认值常常只有 1024：在允许的范围内调高，不用每处部署各记着配。"""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = OPEN_FILES if hard == resource.RLIM_INFINITY else min(OPEN_FILES, hard)
    if soft != resource.RLIM_INFINITY and soft < wanted:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
        except (OSError, ValueError) as error:
            logger.warning("cannot raise the open file limit from %d: %s", soft, error)


def main(argv: list[str] | None = None) -> int:
    arguments = build_arguments(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    raise_open_file_limit()
    write_client_log_to(arguments.data / "logs" / "client.log")
    token = load_token(arguments.data, arguments.token)
    try:
        claim = claim_data_directory(arguments.data)
        bindings = load_bindings(arguments.binding, arguments.binding_config)
        principal_sessions, principal_accounts = load_principals(arguments.principal_config)
        submission_tag_writer = load_submission_tag_writer(arguments.submission_repositories)
        ai_services = load_ai_services(load_ai_budget(), arguments.data / "packages")
        ai_access = AiAccess.from_setting(os.environ.get("PICOPG_AI_PRINCIPALS"))
    except ValueError as error:
        logger.error("invalid server configuration: %s", error)
        return 2
    server = build_server(
        arguments.data,
        host=arguments.host,
        port=arguments.port,
        token=token,
        bindings=bindings,
        principal_sessions=principal_sessions,
        principal_accounts=principal_accounts,
        secure_cookies=not arguments.insecure_cookies,
        submission_tag_writer=submission_tag_writer,
        ai_services=ai_services,
        ai_access=ai_access,
    )
    host, port = server.server_address
    logger.info(
        "replica server listening on http://%s:%s with %d Log binding(s)",
        host,
        port,
        len(server.bindings),
    )
    if ai_services.course_agent is None:
        logger.info("course AI disabled; clients will use their offline answers")
    elif not ai_access.everyone and not ai_access.principals:
        logger.info(
            "course AI configured but PICOPG_AI_PRINCIPALS is empty; nobody's code is sent to the model"
        )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        claim.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
