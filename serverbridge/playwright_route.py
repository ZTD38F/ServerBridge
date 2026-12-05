"""Single-session Playwright routing through the existing local MCP endpoint."""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
from typing import Any, Callable

_TAB_LINE = re.compile(r"^-\s+(\d+):\s+(?:(\(current\))\s+)?\[(.*)\]\((.*)\)$")
_REGISTRY = "/root/vps/browser-workstation/bin/tab_registry.py"
_ENDPOINT = "http://localhost:8931/mcp"


def _dump(result: Any) -> dict[str, Any]:
    value = result.model_dump(mode="json", exclude_none=True)
    if not isinstance(value, dict):
        raise RuntimeError("PLAYWRIGHT_INVALID_RESPONSE")
    return value


def _check_success(result: dict[str, Any]) -> None:
    if result.get("isError") or result.get("is_error"):
        raise RuntimeError("PLAYWRIGHT_TOOL_ERROR")


def _parse_tabs(result: dict[str, Any]) -> list[tuple[int, bool, str]]:
    _check_success(result)
    blocks = result.get("content")
    if not isinstance(blocks, list) or len(blocks) != 1:
        raise RuntimeError("PLAYWRIGHT_UNSUPPORTED_TAB_LIST")
    block = blocks[0]
    if not isinstance(block, dict) or block.get("type") != "text":
        raise RuntimeError("PLAYWRIGHT_UNSUPPORTED_TAB_LIST")
    content = block.get("text")
    if not isinstance(content, str):
        raise RuntimeError("PLAYWRIGHT_UNSUPPORTED_TAB_LIST")
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    if not lines or lines[0] != "### Result":
        raise RuntimeError("PLAYWRIGHT_UNSUPPORTED_TAB_LIST")
    tabs: list[tuple[int, bool, str]] = []
    for line in lines[1:]:
        match = _TAB_LINE.fullmatch(line)
        if not match:
            raise RuntimeError("PLAYWRIGHT_UNSUPPORTED_TAB_LIST")
        tabs.append((int(match.group(1)), bool(match.group(2)), match.group(4)))
    if not tabs or len({t[0] for t in tabs}) != len(tabs) or sum(t[1] for t in tabs) != 1:
        raise RuntimeError("PLAYWRIGHT_AMBIGUOUS_TAB_LIST")
    return tabs


def _match(tabs: list[tuple[int, bool, str]], url: str) -> tuple[int, bool, str]:
    matches = [tab for tab in tabs if tab[2] == url]
    if len(matches) != 1:
        raise RuntimeError("PLAYWRIGHT_TARGET_ABSENT_OR_AMBIGUOUS")
    return matches[0]


def _read_registry() -> list[dict[str, Any]]:
    """Read the whole shared browser, not the current MCP session's subset."""
    proc = subprocess.run(
        [_REGISTRY, "list"], text=True, capture_output=True, timeout=15, check=False
    )
    if proc.returncode:
        raise RuntimeError("CDP_REGISTRY_UNAVAILABLE")
    data = json.loads(proc.stdout)
    tabs = data.get("tabs") if isinstance(data, dict) else None
    if (
        not isinstance(tabs, list)
        or data.get("count") != len(tabs)
        or any(
            not isinstance(tab, dict)
            or not isinstance(tab.get("target_id"), str)
            or not tab["target_id"]
            or not isinstance(tab.get("url"), str)
            for tab in tabs
        )
        or len({tab["target_id"] for tab in tabs}) != len(tabs)
    ):
        raise RuntimeError("CDP_REGISTRY_INVALID")
    return tabs


def _verify_registry(target: dict[str, str]) -> None:
    tabs = _read_registry()
    matches = [tab for tab in tabs if tab.get("url") == target["url"]]
    if len(matches) != 1 or matches[0].get("target_id") != target["target_id"]:
        raise RuntimeError("CDP_TARGET_CHANGED_OR_AMBIGUOUS")


def _guard_new_tab(
    arguments: dict[str, Any], read_registry: Callable[[], list[dict[str, Any]]]
) -> None:
    """Fail closed before creating an unnecessary or over-budget automated tab."""
    try:
        limit = int(os.environ.get("SERVERBRIDGE_BROWSER_MAX_TABS", "20"))
    except ValueError as exc:
        raise RuntimeError("BROWSER_TAB_LIMIT_INVALID") from exc
    if limit < 1:
        raise RuntimeError("BROWSER_TAB_LIMIT_INVALID")
    tabs = read_registry()
    url = arguments.get("url") or "about:blank"
    if not isinstance(url, str):
        raise ValueError("BROWSER_TAB_URL_INVALID")
    context = arguments.get("isolatedContext")
    if context in (None, "", "default"):
        matches = [tab for tab in tabs if tab.get("url") == url]
        if len(matches) > 1:
            raise RuntimeError("BROWSER_TAB_DUPLICATE_AMBIGUOUS")
        if matches:
            alias = matches[0].get("alias")
            hint = (
                ": use existing alias " + alias
                if isinstance(alias, str) and re.fullmatch(r"[A-Za-z0-9_.#-]{1,80}", alias)
                else ""
            )
            raise RuntimeError("BROWSER_TAB_REUSE_REQUIRED" + hint)
    if len(tabs) >= limit:
        raise RuntimeError(
            f"BROWSER_TAB_CAPACITY_REACHED: count={len(tabs)} limit={limit}"
        )


async def route_call(
    session: Any,
    request: dict[str, Any],
    verify_registry: Callable[[dict[str, str]], None] = _verify_registry,
    read_registry: Callable[[], list[dict[str, Any]]] = _read_registry,
) -> dict[str, Any]:
    """Select and verify the target in the same MCP session as the operation."""
    if request.get("method") == "list_tools":
        return _dump(await session.list_tools())
    tool = request["tool"]
    arguments = request.get("arguments") or {}
    target = request.get("target")
    if target is not None:
        if tool in {"browser_tabs", "browser_close"}:
            raise ValueError("TARGETED_TAB_MANAGEMENT_NOT_SUPPORTED")
        if not isinstance(target, dict) or not all(
            isinstance(target.get(key), str) and target[key]
            for key in ("url", "target_id")
        ):
            raise ValueError("INVALID_TARGET")
        verify_registry(target)
        listed = _parse_tabs(_dump(await session.call_tool("browser_tabs", {"action": "list"})))
        selected = _match(listed, target["url"])
        if not selected[1]:
            result = _dump(await session.call_tool(
                "browser_tabs", {"action": "select", "index": selected[0]}
            ))
            _check_success(result)
        confirmed = _match(
            _parse_tabs(_dump(await session.call_tool("browser_tabs", {"action": "list"}))),
            target["url"],
        )
        if not confirmed[1] or confirmed[0] != selected[0]:
            raise RuntimeError("PLAYWRIGHT_SELECTION_NOT_CONFIRMED")
        verify_registry(target)
    if tool == "browser_tabs" and arguments.get("action") == "new":
        _guard_new_tab(arguments, read_registry)
    return _dump(await session.call_tool(tool, arguments))


async def main() -> None:
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    request = json.load(sys.stdin)
    async with streamable_http_client(_ENDPOINT) as (read, write, *_):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await route_call(session, request)
            print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
