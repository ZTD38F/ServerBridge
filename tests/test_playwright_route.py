from __future__ import annotations

import asyncio
import unittest

from serverbridge.playwright_route import route_call


def tabs(*rows):
    return {"content": [{"type": "text", "text": "### Result\n" + "\n".join(rows)}], "is_error": False}


class Result:
    def __init__(self, value):
        self.value = value

    def model_dump(self, **kwargs):
        return self.value


class Session:
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []

    async def call_tool(self, name, args):
        self.calls.append((name, args))
        if not self.answers:
            raise AssertionError("unexpected call")
        return Result(self.answers.pop(0))

    async def list_tools(self):
        self.calls.append(("list_tools", {}))
        return Result({"tools": []})


class RoutingTests(unittest.TestCase):
    target = {"url": "https://example.test/target", "target_id": "T"}
    req = {"tool": "browser_snapshot", "arguments": {}, "target": target}
    original = tabs("- 0: (current) [Other](https://example.test/other)", "- 1: [Target](https://example.test/target)")
    confirmed = tabs("- 0: [Other](https://example.test/other)", "- 1: (current) [Target](https://example.test/target)")
    ok = {"content": [], "is_error": False}

    def run_route(self, session, verifier=lambda target: None, request=None):
        return asyncio.run(route_call(session, request or self.req, verifier))

    def test_select_and_action_one_session(self):
        session = Session([self.original, self.ok, self.confirmed, self.ok])
        checks = []
        self.assertEqual(self.run_route(session, lambda target: checks.append(target)), self.ok)
        self.assertEqual([x[0] for x in session.calls], ["browser_tabs", "browser_tabs", "browser_tabs", "browser_snapshot"])
        self.assertEqual(session.calls[1][1], {"action": "select", "index": 1})
        self.assertEqual(len(checks), 2)

    def test_already_selected(self):
        session = Session([self.confirmed, self.confirmed, self.ok])
        self.run_route(session)
        self.assertEqual(len(session.calls), 3)

    def test_missing_target(self):
        session = Session([tabs("- 0: (current) [Other](https://example.test/other)")])
        with self.assertRaisesRegex(RuntimeError, "ABSENT_OR_AMBIGUOUS"):
            self.run_route(session)
        self.assertEqual(len(session.calls), 1)

    def test_duplicate_url(self):
        session = Session([tabs("- 0: (current) [Target](https://example.test/target)", "- 1: [Other](https://example.test/target)")])
        with self.assertRaisesRegex(RuntimeError, "ABSENT_OR_AMBIGUOUS"):
            self.run_route(session)
        self.assertEqual(len(session.calls), 1)

    def test_selection_error(self):
        session = Session([self.original, {"is_error": True}])
        with self.assertRaisesRegex(RuntimeError, "TOOL_ERROR"):
            self.run_route(session)
        self.assertEqual(len(session.calls), 2)

    def test_selection_not_confirmed(self):
        session = Session([self.original, self.ok, self.original])
        with self.assertRaisesRegex(RuntimeError, "NOT_CONFIRMED"):
            self.run_route(session)
        self.assertEqual(len(session.calls), 3)

    def test_registry_changed_before_action(self):
        session = Session([self.original, self.ok, self.confirmed])
        checks = []
        def verify(target):
            checks.append(target)
            if len(checks) == 2:
                raise RuntimeError("CDP_TARGET_CHANGED_OR_AMBIGUOUS")
        with self.assertRaisesRegex(RuntimeError, "CDP_TARGET_CHANGED"):
            self.run_route(session, verify)
        self.assertEqual(len(session.calls), 3)

    def test_malformed_listing(self):
        session = Session([{"content": [{"type": "text", "text": "unknown"}]}])
        with self.assertRaisesRegex(RuntimeError, "UNSUPPORTED_TAB_LIST"):
            self.run_route(session)
        self.assertEqual(len(session.calls), 1)

    def test_tab_management_rejected(self):
        session = Session([])
        with self.assertRaisesRegex(ValueError, "TARGETED_TAB_MANAGEMENT"):
            self.run_route(session, request={**self.req, "tool": "browser_tabs"})
        self.assertEqual(session.calls, [])

    def test_untargeted_compatibility(self):
        session = Session([self.ok])
        self.assertEqual(self.run_route(session, request={"tool":"browser_snapshot","arguments":{}}), self.ok)
        self.assertEqual(session.calls, [("browser_snapshot", {})])


if __name__ == "__main__":
    unittest.main()
