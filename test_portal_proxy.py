"""Offline checks for the portal-only proxy configuration."""

import ast
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock


class PortalProxyTests(unittest.TestCase):
    def test_proxy_is_confined_to_the_moodle_session(self):
        tree = ast.parse(Path(__file__).with_name("schedule_updates.py").read_text(encoding="utf-8"))
        client_class = next(node for node in tree.body
                            if isinstance(node, ast.ClassDef) and node.name == "MoodleClient")
        constructor = next(node for node in client_class.body
                           if isinstance(node, ast.FunctionDef) and node.name == "__init__")
        for proxy in ("", "http://127.0.0.1:40000"):
            with self.subTest(proxy=proxy):
                session = SimpleNamespace(proxies={}, headers={}, trust_env=True)
                namespace = {"requests": SimpleNamespace(Session=Mock(return_value=session))}
                exec(compile(ast.Module(body=[constructor], type_ignores=[]), "portal", "exec"), namespace)
                instance = SimpleNamespace()
                namespace["__init__"](instance, "https://portal.example.invalid/login/index.php",
                                      "user", "password", proxy)
                self.assertIs(instance._session, session)
                self.assertEqual(session.proxies, {"http": proxy, "https": proxy} if proxy else {})
                self.assertEqual(session.trust_env, not bool(proxy))


if __name__ == "__main__":
    unittest.main()
