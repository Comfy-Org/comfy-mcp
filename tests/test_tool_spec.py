"""Served equals declared: the tools this server lists match ``spec/tools.spec.yaml``.

``spec/tools.spec.yaml`` is the shared tool declaration for both Comfy MCP
deployments: this server (``deployments: [local]``) and Cloud MCP
(``deployments: [hosted]``), which vendors a pinned copy of this file. A tool's
row changes in the same PR as the tool. These tests fail when the server's real
tool list, or a declared tool's argument names, drift from the file, so drift
is caught at review time instead of by a user.

Enumerated, never parsed: the server is imported and asked for its tools, the
same list a client gets from ``tools/list``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml

from comfy_mcp import server

SPEC_PATH = Path(__file__).resolve().parent.parent / "spec" / "tools.spec.yaml"
KNOWN_DEPLOYMENTS = {"local", "hosted"}
KNOWN_TARGETS = {"local", "cloud", "custom-build"}


def _spec() -> dict[str, dict]:
    with SPEC_PATH.open() as f:
        return yaml.safe_load(f)["tools"]


def _served() -> dict[str, list[str]]:
    """Tool name -> sorted argument names, as a client sees them."""
    res = asyncio.run(server.mcp.list_tools())
    tools = res.tools if hasattr(res, "tools") else res
    out = {}
    for t in tools:
        d = t.model_dump(by_alias=False)
        schema = d.get("input_schema") or d.get("inputSchema") or {}
        out[d["name"]] = sorted(schema.get("properties", {}))
    return out


def test_every_row_is_well_formed():
    for name, row in _spec().items():
        assert set(row["deployments"]) <= KNOWN_DEPLOYMENTS, name
        assert row["deployments"], f"{name}: served by no deployment"
        assert set(row["targets"]) <= KNOWN_TARGETS, name
        assert isinstance(row["requires"], list), name


def test_served_tools_equal_declared_local_tools():
    declared = {n for n, row in _spec().items() if "local" in row["deployments"]}
    served = set(_served())
    assert served - declared == set(), (
        "served but not declared: add a row to spec/tools.spec.yaml with deployments: [local]"
    )
    assert declared - served == set(), (
        "declared for local but not served: remove 'local' from the row or register the tool"
    )


@pytest.mark.parametrize(
    "name",
    sorted(n for n, row in _spec().items() if "local" in (row.get("args") or {})),
)
def test_declared_local_argument_names_match(name):
    want = sorted(_spec()[name]["args"]["local"])
    assert _served()[name] == want
