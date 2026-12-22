"""MCP server: in-process (SDK client) and over stdio (subprocess, as an agent launches it)."""
import asyncio
import json
import sys

import pytest

pytest.importorskip("mcp")

from conftest import DUPLICATE, LAUNCHER, init  # noqa: E402


def _payload(result) -> dict:
    assert not getattr(result, "is_error", getattr(result, "isError", False)), result
    return json.loads(result.content[0].text)


async def _exercise(session):
    tools = await session.list_tools()
    assert {t.name for t in tools.tools} == {"find_existing", "check_duplicates"}
    found = _payload(await session.call_tool("find_existing", {"query": "arithmetic mean of numbers", "k": 3}))
    assert found["entries"][0]["qname"] == "pkg.stats.mean_of"
    assert found["entries"][0]["location"] == "pkg/stats.py:2"
    res = _payload(await session.call_tool("check_duplicates", {}))
    (d,) = res["duplicates"]
    assert d["new"] == "pkg.report.average" and d["existing"] == "pkg.stats.mean_of" and d["blocking"]
    assert "same outputs" in d["evidence"]
    only_stats = _payload(await session.call_tool("check_duplicates", {"paths": ["pkg/stats.py"]}))
    assert only_stats["duplicates"] == []


def test_mcp_in_process(repo):
    init(repo, "mcp")
    (repo / "pkg" / "report.py").write_text(DUPLICATE)
    from vernacular_agents.mcp_server import build_server
    server = build_server(repo)
    try:
        from mcp import Client  # mcp >= 2
    except ImportError:
        pytest.skip("in-process Client needs mcp>=2 (the stdio test covers 1.x)")

    async def go():
        async with Client(server) as c:
            await _exercise(c)
    asyncio.run(go())


def test_mcp_stdio_from_installed_config(repo):
    init(repo, "mcp")
    (repo / "pkg" / "report.py").write_text(DUPLICATE)
    entry = json.loads((repo / ".mcp.json").read_text())["mcpServers"]["vernacular"]
    assert entry["command"] == sys.executable and entry["args"][0] == str(LAUNCHER)
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def go():
        params = StdioServerParameters(command=entry["command"], args=entry["args"], cwd=str(repo))
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                await _exercise(session)
    asyncio.run(go())
