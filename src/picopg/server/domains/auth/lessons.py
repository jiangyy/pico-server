"""学生自己的课堂记录：一节课每台设备一份 Log，只有本人的设备能读写，下课以后也一样。"""

from __future__ import annotations

from picopg.server.platform.ids import encode_component


class LessonLogRule:
    #: 能存草稿的账号就能存课堂上写的代码，不另发一种权限。
    capability = "drafts"

    def access(
        self,
        principal_id: str,
        replica_id: str,
        replicas: frozenset[str],
        log_id: str,
    ) -> str | None:
        parts = log_id.split("/")
        if not self.claims(log_id) or parts[1] != encode_component(principal_id, "principalId"):
            return None
        # 这节课写过的设备都登记在这里：换一台设备时照它找到以前那几份。
        if len(parts) == 4:
            return "own"
        if parts[4] == encode_component(replica_id, "replicaId"):
            return "own"
        known = {encode_component(value, "replicaId") for value in replicas}
        return "read" if parts[4] in known else None

    def claims(self, log_id: str) -> bool:
        parts = log_id.split("/")
        return len(parts) in (4, 5) and parts[0] == "principal" and parts[2] == "lesson" and all(parts)

    def owner(self, log_id: str) -> tuple[str, str] | None:
        parts = log_id.split("/")
        return (parts[1], parts[4]) if self.claims(log_id) and len(parts) == 5 else None
