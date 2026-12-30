"""Offline unit tests for titan/fast_tools.py (zero OS input / zero network)."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "titan"))
import fast_tools as ft


class FastToolsTest(unittest.TestCase):
    def test_schemas_match_amphionlive_contract(self):
        self.assertEqual(len(ft.SESSION_TOOLS), 8)
        names = [t["name"] for t in ft.SESSION_TOOLS]
        self.assertEqual(len(set(names)), 8)
        self.assertNotIn("delegate", names)
        self.assertNotIn("memory", names)
        for spec in ft.SESSION_TOOLS:
            self.assertEqual(set(spec), {"name", "description", "parameters"})
            params = spec["parameters"]
            self.assertEqual(params["type"], "object")
            self.assertIs(params["additionalProperties"], False)
            self.assertEqual(set(params["required"]), set(params["properties"]))

    def test_validate_public_domain_strict(self):
        self.assertEqual(ft.validate_public_domain("example.com"), "https:" + "//example.com")
        self.assertEqual(ft.validate_public_domain("docs.python.org。"), "https:" + "//docs.python.org")
        self.assertEqual(
            ft.validate_public_domain("https:" + "//github.com/openai"),
            "https:" + "//github.com/openai",
        )
        for bad in [
            "",
            "localhost",
            "127.0.0.1",
            "192.168.1.1",
            "http:" + "//127.0.0.1:8080",
            "file:" + "///C:/Windows/win.ini",
            "javascript:alert(1)",
            "mailto:test@example.com",
            "notes.txt",
            "foo.local",
            "example.com;calc.exe",
            "https:" + "//user@" + "example.com",
            "bad domain.com",
        ]:
            self.assertIsNone(ft.validate_public_domain(bad), f"should reject {bad!r}")

    def test_parse_fast_call_valid_and_invalid(self):
        ok_cases = [
            ("open_app", {"app": "Notepad"}),
            ("switch_window", {"app": "Chrome"}),
            ("open_website", {"site": "GitHub"}),
            ("open_domain", {"domain": "arxiv.org"}),
            ("scroll_page", {"direction": "down", "amount": "page"}),
            ("browser_tab", {"action": "next"}),
            ("browser_nav", {"action": "reload"}),
            ("media_control", {"action": "play_pause"}),
        ]
        for name, args in ok_cases:
            ev = {"type": "tool_call", "frame": 1, "name": name, "arguments": args}
            parsed = ft.parse_fast_call(ev)
            self.assertIsNotNone(parsed, f"failed on {name}")
            self.assertEqual(parsed[0], name)

        bad_cases = [
            ("open_app", {"app": "cmd.exe"}),
            ("open_app", {"app": "Notepad", "extra": "1"}),
            ("switch_window", {"app": "UnknownApp"}),
            ("open_website", {"site": "EvilSite"}),
            ("open_domain", {"domain": "127.0.0.1"}),
            ("scroll_page", {"direction": "left", "amount": "small"}),
            ("browser_tab", {"action": "close"}),
            ("browser_nav", {"action": "close_window"}),
            ("media_control", {"action": "shutdown"}),
        ]
        for name, args in bad_cases:
            ev = {"type": "tool_call", "frame": 2, "name": name, "arguments": args}
            self.assertIsNone(ft.parse_fast_call(ev), f"should reject {name} {args}")

    def test_preview_mode_has_zero_os_side_effects(self):
        for name, args in [
            ("open_app", {"app": "Notepad"}),
            ("switch_window", {"app": "Chrome"}),
            ("open_website", {"site": "GitHub"}),
            ("open_domain", {"domain": "arxiv.org", "url": "https:" + "//arxiv.org"}),
            ("scroll_page", {"direction": "down", "amount": "small"}),
            ("browser_tab", {"action": "new"}),
            ("browser_nav", {"action": "back"}),
            ("media_control", {"action": "mute"}),
        ]:
            status, detail = ft.execute_fast_tool(name, args, live=False)
            self.assertEqual(status, "done")
            self.assertIn("预演未执行", detail)


if __name__ == "__main__":
    unittest.main(verbosity=2)
