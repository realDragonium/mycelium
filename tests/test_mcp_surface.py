"""The MCP surface is a deliberate subset of the registered tools.

`server.MCP_TOOLS` decides what MCP clients are sent; everything else must stay
reachable over HTTP, and `docs/MCP_TOOLS.md` must say which is which.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from mycelium import auth, server
from mycelium.http import create_app
from mycelium.http.tool_routes import _path_for
from mycelium.server.registry import satisfies

_ROOT = Path(__file__).resolve().parents[1]
_MANIFEST = _ROOT / "docs" / "MCP_TOOLS.md"


def _registered() -> set[str]:
    return {tool.__name__ for tool in server.TOOLS}


def _manifest_section(heading: str) -> set[str]:
    text = _MANIFEST.read_text()
    section = text.split(f"## {heading}\n", 1)[1].split("\n## ", 1)[0]
    return set(re.findall(r"^\| `(\w+)` \|", section, flags=re.MULTILINE))


def test_mcp_advertises_exactly_the_allowlisted_tools():
    advertised = {t.name for t in server.mcp._tool_manager.list_tools()}

    assert advertised == server.MCP_TOOLS
    assert server.MCP_TOOLS <= _registered()


def test_every_tool_kept_off_mcp_still_has_an_http_route():
    paths = {getattr(route, "path", None) for route in create_app().routes}
    off_mcp = _registered() - server.MCP_TOOLS

    assert off_mcp
    assert {name for name in off_mcp if _path_for(name) not in paths} == set()


def test_manifest_documents_each_tool_on_the_side_it_is_on():
    on_mcp = _manifest_section("Over MCP")
    off_mcp = _manifest_section("HTTP and in-process only")

    assert on_mcp == server.MCP_TOOLS
    assert off_mcp == _registered() - server.MCP_TOOLS


def _visible_to(role: auth.Role) -> int:
    principal = auth.Principal(id="u", name="u", role=role, type="human")
    tools = {tool.__name__: tool for tool in server.TOOLS}
    return sum(
        satisfies(
            principal,
            tools[name]._mycelium_required_role,
            tools[name]._mycelium_real_role,
        )
        for name in server.MCP_TOOLS
    )


def test_manifest_and_readme_state_the_current_tool_counts():
    manifest = " ".join(_MANIFEST.read_text().split())
    readme = " ".join((_ROOT / "README.md").read_text().split())
    advertised = len(server.MCP_TOOLS)

    assert f"advertises {advertised} of its {len(_registered())} registered" in (
        manifest
    )
    assert f"a reader sees {_visible_to('reader')} tools" in manifest
    assert f"A drafter sees {_visible_to('drafter')}" in manifest
    assert f"A writer sees {_visible_to('writer')}" in manifest
    assert f"An admin sees all {_visible_to('admin')}" in manifest
    assert f"MCP advertises {advertised} tools" in readme


_BOUNDED_READS = ("search_statements", "list_statements", "list_entities")


def test_bounded_reads_advertise_their_result_ceiling():
    advertised = {t.name: t for t in server.mcp._tool_manager.list_tools()}

    for name in _BOUNDED_READS:
        limit = advertised[name].parameters["properties"]["limit"]
        assert (limit["minimum"], limit["maximum"]) == (1, 100), name


@pytest.mark.parametrize("name", _BOUNDED_READS)
def test_bounded_reads_refuse_an_oversized_limit_in_process(name):
    """The loops call these functions directly, past schema validation."""
    query = {"query": "x"} if name == "search_statements" else {}
    with pytest.raises(ValueError, match="limit must be between 1 and 100"):
        getattr(server, name)(limit=101, **query)


def test_draft_redirection_is_declared_by_the_decorator(monkeypatch) -> None:
    monkeypatch.setattr(server.registry, "TOOLS", [])
    monkeypatch.setattr(server.registry, "_ORIG_SIGNATURES", {})

    @server.tool(role="writer", real_role=True)
    def upsert_widget() -> None: ...

    @server.registry.draftable_tool(role="writer")
    def create_widget() -> None: ...

    assert set(server.registry._ORIG_SIGNATURES) == {"create_widget"}
    assert "draft_id" in create_widget.__annotations__
    assert "draft_id" not in upsert_widget.__annotations__
