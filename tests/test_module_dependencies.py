"""The architecture, checked: layers import only downwards, domains only each other's declared facts, HTTP stays in api."""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "picopg"
SERVER = PACKAGE / "server"

#: 从里到外。每一层只 import 自己和排在前面的层；没有豁免。
LAYERS = ("replica", "platform", "domains", "application", "api", "bootstrap")

#: 一个领域还认识哪些领域；没列出的一个都不认识。要加一条边，先想想它是不是该在 application 里。
DOMAIN_EDGES: dict[str, frozenset[str]] = {
    "ai": frozenset(),
    "assignments": frozenset({"classroom", "content"}),
    "auth": frozenset(),
    "classroom": frozenset(),
    "content": frozenset(),
    "drafts": frozenset(),
    "learner": frozenset(),
    # 课堂只转发消息：不认识作业、提交、批改与学情。
    "live": frozenset({"classroom", "content"}),
    "review": frozenset(),
    "submissions": frozenset({"assignments", "drafts"}),
    "telemetry": frozenset(),
}

#: 标准库里说 HTTP 的模块：服务端的那一半只在 platform/http 与 bootstrap 里出现。
SERVING_HTTP = ("http.server", "http.cookies", "socketserver")


def _imports(path: Path) -> set[str]:
    """Every module a file imports, wherever the import stands (inside functions and TYPE_CHECKING too)."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), str(path))):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"{path}: imports are absolute"
            found.add(node.module or "")
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
    return found


def _place(module: str) -> tuple[str, str] | None:
    """(layer, the part inside it) of one of our modules; None for anything else."""
    parts = module.split(".")
    if parts[:2] == ["picopg", "replica"]:
        return "replica", ""
    if parts[:2] == ["picopg", "server"] and len(parts) > 2:
        return parts[2], parts[3] if len(parts) > 3 else ""
    return None


def _files(root: Path) -> list[Path]:
    return sorted(root.rglob("*.py"))


class ModuleDependencyTest(unittest.TestCase):
    def test_the_server_is_made_of_these_layers_and_nothing_else(self) -> None:
        folders = {path.name for path in SERVER.iterdir() if path.is_dir() and any(path.rglob("*.py"))}
        self.assertEqual(folders, set(LAYERS) - {"replica"})
        self.assertEqual({path.name for path in SERVER.glob("*.py")}, {"__init__.py", "__main__.py"})

    def test_layers_import_only_downwards(self) -> None:
        for layer in LAYERS:
            root = PACKAGE / layer if layer == "replica" else SERVER / layer
            allowed = LAYERS[: LAYERS.index(layer) + 1]
            for path in _files(root):
                for module in _imports(path):
                    place = _place(module)
                    if place is not None:
                        self.assertIn(place[0], allowed, f"{path.relative_to(PACKAGE)} imports {module}")

    def test_domains_know_only_the_domains_declared_here(self) -> None:
        domains = {path.name for path in (SERVER / "domains").iterdir() if any(path.glob("*.py"))}
        self.assertEqual(domains, set(DOMAIN_EDGES))
        for domain, known in DOMAIN_EDGES.items():
            used: set[str] = set()
            for path in _files(SERVER / "domains" / domain):
                for module in _imports(path):
                    place = _place(module)
                    if place is None or place[0] != "domains" or place[1] == domain:
                        continue
                    self.assertIn(place[1], known, f"{path.relative_to(SERVER)} imports {module}")
                    used.add(place[1])
            self.assertEqual(used, known, f"{domain} no longer needs every edge declared for it")

    def test_domain_edges_have_no_cycle(self) -> None:
        done: set[str] = set()

        def visit(domain: str, path: tuple[str, ...]) -> None:
            self.assertNotIn(domain, path, " -> ".join((*path, domain)))
            if domain not in done:
                for known in DOMAIN_EDGES[domain]:
                    visit(known, (*path, domain))
                done.add(domain)

        for domain in DOMAIN_EDGES:
            visit(domain, ())

    def test_only_the_transport_speaks_http(self) -> None:
        """领域与用例不认识请求、状态码；persistence 也不认识。"""
        for root in (SERVER / "domains", SERVER / "application", SERVER / "platform" / "persistence"):
            for path in _files(root):
                for module in _imports(path):
                    self.assertFalse(
                        module.startswith((*SERVING_HTTP, "picopg.server.platform.http")),
                        f"{path.relative_to(SERVER)} imports {module}",
                    )

    def test_only_the_log_writer_writes_the_store(self) -> None:
        """绕过 LogWriter 写进去的记录，没有人会收到通知。"""
        for path in _files(SERVER):
            if path == SERVER / "platform" / "persistence" / "writer.py":
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Attribute) and node.attr == "append":
                    self.assertNotRegex(
                        ast.unparse(node.value), r"(^|\.)_?store$", f"{path.relative_to(SERVER)}:{node.lineno}"
                    )

    def test_routes_get_their_services_by_name_not_from_the_server(self) -> None:
        """路由只用注入给它的服务，碰不到底下的请求处理器与服务器实例。"""
        for path in _files(SERVER / "api"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Attribute):
                    self.assertNotIn(
                        node.attr, {"_handler", "server"}, f"{path.relative_to(SERVER)}:{node.lineno}"
                    )


if __name__ == "__main__":
    unittest.main()
