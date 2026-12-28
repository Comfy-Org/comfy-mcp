"""Checks read the server the run lands on: ``validate`` / ``nodes`` follow the target.

While these two verbs were off ``target._TARGET_AWARE_SUBCOMMANDS``, a session
with ``COMFYUI_URL`` pointing at a remote GPU box validated workflows and
discovered node classes against 127.0.0.1:8188 while ``run_workflow`` submitted
to the remote. A class installed only on the remote was reported missing, and
one installed only here passed the check and then failed the run. Both verbs
take ``--host`` / ``--port`` at the ``_MIN_COMFY_CLI`` floor (1.14.0), so the
forward needs no version probe.
"""

from __future__ import annotations

from conftest import envelope

from comfy_mcp import server

_REMOTE = ["--host", "gpu.example", "--port", "9001"]


def test_validate_forwards_host_port_into_subcommand(patched_run, monkeypatch):
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_run(envelope(data={"valid": True, "errors": [], "warnings": []}))

    server._run_comfy("validate", "--workflow", "wf.json")

    cmd = calls[0]["cmd"]
    assert cmd[1:4] == ["--json", "--where", "local"]  # global prefix unchanged
    assert cmd[4:] == ["validate", "--workflow", "wf.json", *_REMOTE]


def test_validate_workflow_tool_checks_the_remote(patched_run, monkeypatch):
    monkeypatch.setenv("COMFYUI_HOST", "gpu.example")
    monkeypatch.setenv("COMFYUI_PORT", "9001")
    calls = patched_run(envelope(data={"valid": True, "errors": [], "warnings": []}))

    server.validate_workflow("wf.json")

    assert calls[0]["cmd"][4:] == ["validate", "--workflow", "wf.json", *_REMOTE]


def test_validate_workflow_saved_catalog_still_passed(patched_run, monkeypatch):
    """``--input`` rides alongside; comfy-cli reads an explicit dump before any host."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_run(envelope(data={"valid": True, "errors": [], "warnings": []}))

    server.validate_workflow("wf.json", object_info_path="oi.json")

    assert calls[0]["cmd"][4:] == [
        "validate",
        "--workflow",
        "wf.json",
        "--input",
        "oi.json",
        *_REMOTE,
    ]


def test_template_local_check_reads_the_remote(patched_run, monkeypatch):
    """``fetch_template`` / ``get_template``'s check must match where the run goes."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_run(envelope(data={"valid": True, "errors": [], "warnings": []}))

    server._local_template_check("wf.json")

    assert calls[0]["cmd"][4:] == ["validate", "--workflow", "wf.json", *_REMOTE]


def test_nodes_search_forwards_host_port(patched_run, monkeypatch):
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_run(envelope(data=[]))

    server._run_comfy("nodes", "search", "KSampler")

    assert calls[0]["cmd"][4:] == ["nodes", "search", "KSampler", *_REMOTE]


def test_nodes_tool_discovers_on_the_remote(patched_run, monkeypatch):
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_run(envelope(data=[]))

    server.nodes(action="search", query="KSampler")

    cmd = calls[0]["cmd"][4:]
    assert cmd[:2] == ["nodes", "search"]
    assert cmd[-4:] == _REMOTE


def test_checks_unchanged_without_a_target(patched_run):
    """No remote configured: argv byte-identical to before."""
    calls = patched_run(envelope(data={"valid": True, "errors": [], "warnings": []}))

    server._run_comfy("validate", "--workflow", "wf.json")
    server._run_comfy("nodes", "search", "KSampler")

    assert calls[0]["cmd"][4:] == ["validate", "--workflow", "wf.json"]
    assert calls[1]["cmd"][4:] == ["nodes", "search", "KSampler"]
