"""Regression tests for non-blocking MCP tool execution and worker-thread safety."""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import sys
import threading
import time
from pathlib import Path

import pytest

from xbsl import freshness
from xbsl.rules import comment_names


def test_registered_tools_are_async_and_keep_metadata(mcp_module):
    """Every tool registered on the MCP server is an async wrapper keeping its signature."""
    for name, tool in mcp_module.mcp.tools.items():
        plain = getattr(mcp_module, name)
        assert inspect.iscoroutinefunction(tool), name
        assert tool.__wrapped__ is plain, name
        assert inspect.signature(tool) == inspect.signature(plain), name
        assert tool.__doc__ == plain.__doc__, name


def test_slow_tool_does_not_block_parallel_fast_tool_on_event_loop(mcp_module):
    """A blocking tool runs in a worker thread so a parallel fast tool finishes first."""
    slow_started = threading.Event()
    fast_finished = threading.Event()
    order: list[str] = []

    def slow_tool() -> dict:
        slow_started.set()
        assert fast_finished.wait(timeout=5.0), "fast tool was blocked by slow tool"
        order.append("slow")
        return {"ok": "slow"}

    def fast_tool() -> dict:
        assert slow_started.wait(timeout=5.0), "slow tool never started"
        order.append("fast")
        fast_finished.set()
        return {"ok": "fast"}

    async_slow = mcp_module._offload_to_thread(slow_tool, slow_tool)
    async_fast = mcp_module._offload_to_thread(fast_tool, fast_tool)

    async def run_both():
        return await asyncio.gather(async_slow(), async_fast())

    results = asyncio.run(run_both())
    assert results == [{"ok": "slow"}, {"ok": "fast"}]
    assert order == ["fast", "slow"]


def test_real_mcp_call_tool_runs_slow_and_fast_calls_concurrently(monkeypatch, tmp_path):
    """Through real FastMCP/MCPServer call_tool, a slow lint_paths does not stall list_rules."""
    had_mcpserver = "mcp.server.mcpserver" in sys.modules
    try:
        importlib.import_module("mcp.server.mcpserver")
    except ImportError:
        pytest.importorskip("mcp.server.fastmcp")

    sys.modules.pop("xbsl.mcp_server", None)
    try:
        module = importlib.import_module("xbsl.mcp_server")
        source = tmp_path / "Sample.xbsl"
        source.write_text("line  \n", encoding="utf-8")

        slow_started = threading.Event()
        fast_finished = threading.Event()
        order: list[str] = []

        def fake_run(*args, **kwargs):
            slow_started.set()
            assert fast_finished.wait(timeout=5.0), "list_rules was blocked on event loop"
            order.append("slow")
            return []

        monkeypatch.setattr(module, "run", fake_run)

        async def run_concurrent():
            async def call_slow():
                return await module.mcp.call_tool(
                    "lint_paths", {"paths": [str(source)], "no_baseline": True},
                )

            async def call_fast():
                await asyncio.to_thread(slow_started.wait, 5.0)
                started = time.monotonic()
                res = await module.mcp.call_tool("list_rules", {"select": ["code/blocks"]})
                elapsed = time.monotonic() - started
                order.append("fast")
                fast_finished.set()
                return res, elapsed

            return await asyncio.gather(call_slow(), call_fast())

        slow_res, (fast_res, elapsed) = asyncio.run(run_concurrent())
        assert order == ["fast", "slow"]
        assert elapsed < 3.0

        def decode(res):
            content = res.content if hasattr(res, "content") else (
                res[0] if isinstance(res, tuple) else res
            )
            return json.loads(content[0].text)

        slow_payload = decode(slow_res)
        fast_payload = decode(fast_res)
        assert slow_payload["summary"]["files"] == 1
        first_rule = fast_payload[0] if isinstance(fast_payload, list) else fast_payload
        assert first_rule["id"] == "code/blocks"
    finally:
        sys.modules.pop("xbsl.mcp_server", None)
        if not had_mcpserver:
            sys.modules.pop("mcp.server.mcpserver", None)


def test_other_systems_context_manager_is_isolated_per_thread():
    """Concurrent lint_paths runs with different --other-system lists do not overwrite each other."""
    barrier = threading.Barrier(2, timeout=5.0)
    seen: dict[str, tuple[tuple[str, ...], ...]] = {}

    def worker(tag: str, name: str) -> None:
        with comment_names.other_systems([name]):
            barrier.wait()
            seen[tag] = comment_names._project_systems
            barrier.wait()

    t1 = threading.Thread(target=worker, args=("a", "SystemAlpha"))
    t2 = threading.Thread(target=worker, args=("b", "SystemBeta"))
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert seen == {"a": (("SystemAlpha",),), "b": (("SystemBeta",),)}
    assert comment_names._project_systems == ()


def test_freshness_take_noted_is_isolated_per_thread(monkeypatch):
    """A rule crash noted on one worker thread is not cleared or stolen by another thread."""
    monkeypatch.setattr(
        freshness, "state",
        lambda *, sources=False: {"reason": "version", "loaded": "1.0", "on_disk": "2.0"},
    )
    barrier = threading.Barrier(2, timeout=5.0)
    results: dict[str, dict | None] = {}

    def crashing_worker() -> None:
        assert freshness.crash_note()
        barrier.wait()
        barrier.wait()
        results["crashing"] = freshness.take_noted()

    def clean_worker() -> None:
        barrier.wait()
        results["clean"] = freshness.take_noted()
        barrier.wait()

    t1 = threading.Thread(target=crashing_worker)
    t2 = threading.Thread(target=clean_worker)
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert results["clean"] is None
    assert results["crashing"] == {"reason": "version", "loaded": "1.0", "on_disk": "2.0"}
