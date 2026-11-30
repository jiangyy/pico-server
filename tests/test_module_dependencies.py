"""Which server domains may import which: facts do not depend on their readers."""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

SERVER = Path(__file__).resolve().parents[1] / "src" / "picopg" / "server"

#: 左边的包不 import 右边这些包。
FORBIDDEN = {
    "assignments": ("submissions", "review", "teacher", "ai", "learner"),
    "classroom": ("assignments", "submissions", "review", "teacher", "ai"),
    # submissions 的学生历史和详情还在读 review 的评语，是已知的反向依赖，以后挪到读模型里。
    "submissions": ("teacher", "ai"),
    "learner": ("assignments", "submissions", "review", "teacher"),
    # 课堂只转发消息：不认识作业、提交、批改与学情。
    "live": ("assignments", "submissions", "review", "teacher", "ai", "learner"),
}


def _imports(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(), str(path))):
        if isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
        elif isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
    return found


class ModuleDependencyTest(unittest.TestCase):
    def test_domains_import_only_in_the_declared_directions(self) -> None:
        for package, forbidden in FORBIDDEN.items():
            for path in sorted((SERVER / package).rglob("*.py")):
                for module in _imports(path):
                    parts = module.split(".")
                    if parts[:2] != ["picopg", "server"] or len(parts) < 3:
                        continue
                    self.assertNotIn(parts[2], forbidden, f"{path.relative_to(SERVER)} imports {module}")


if __name__ == "__main__":
    unittest.main()
