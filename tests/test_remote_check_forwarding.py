"""Checks read the server the run lands on: ``validate`` / ``nodes`` follow the target.

While these two verbs were off ``target._TARGET_AWARE_SUBCOMMANDS``, a session
with ``COMFYUI_URL`` set validated workflows and discovered node classes against
127.0.0.1:8188 while ``run_workflow`` submitted to the configured server. A
class installed only there was reported missing, and one installed only here
passed the check and then failed the run.

comfy-cli fetches a LIVE catalog from loopback hosts only (its local-mode SSRF
guard answers ``cql_no_graph`` for any other host). So a loopback target (a
Desktop port, an SSH tunnel) is forwarded; a non-loopback one is refused up
front with the ``object_info_path`` route; a saved catalog is never forwarded.
"""

from __future__ import annotations

import subprocess

import pytest
from conftest import envelope

from comfy_mcp import server, target
from comfy_mcp.errors import ComfyCliError

_TUNNEL = ["--host", "127.0.0.1", "--port", "9001"]
_VALID = {"valid": True, "errors": [], "warnings": []}


def test_validate_forwards_a_loopback_target(patched_run, monkeypatch):
    monkeypatch.setenv("COMFYUI_URL", "http://127.0.0.1:9001")
    calls = patched_run(envelope(data=_VALID))

    server._run_comfy("validate", "--workflow", "wf.json")

    cmd = calls[0]["cmd"]
    assert cmd[1:4] == ["--json", "--where", "local"]  # global prefix unchanged
    assert cmd[4:] == ["validate", "--workflow", "wf.json", *_TUNNEL]


def test_nodes_tool_forwards_a_loopback_target(patched_run, monkeypatch):
    monkeypatch.setenv("COMFYUI_HOST", "localhost")
    monkeypatch.setenv("COMFYUI_PORT", "9001")
    calls = patched_run(envelope(data=[]))

    server.nodes(action="search", query="KSampler")

    cmd = calls[0]["cmd"][4:]
    assert cmd[:2] == ["nodes", "search"]
    assert cmd[-4:] == ["--host", "localhost", "--port", "9001"]


@pytest.mark.parametrize(
    "args",
    [("validate", "--workflow", "wf.json"), ("nodes", "search", "KSampler")],
)
def test_non_loopback_live_check_refused_before_spawn(patched_run, monkeypatch, args):
    """comfy-cli would refuse this host; reading 127.0.0.1 would answer wrongly."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_run(envelope(data=_VALID))

    with pytest.raises(ComfyCliError, match="object_info_path"):
        server._run_comfy(*args)

    assert calls == []


def test_validate_workflow_tool_names_the_route(patched_run, monkeypatch):
    monkeypatch.setenv("COMFYUI_HOST", "10.0.0.7")
    monkeypatch.setenv("COMFYUI_PORT", "9001")
    calls = patched_run(envelope(data=_VALID))

    with pytest.raises(ComfyCliError) as exc:
        server.validate_workflow("wf.json")

    assert "validate_workflow" in str(exc.value)
    assert "object_info_path" in str(exc.value)
    assert calls == []


@pytest.mark.parametrize(
    "url", ["http://gpu.example:9001", "http://gpu.example:notaport"]
)
def test_saved_catalog_is_not_forwarded(patched_run, monkeypatch, url):
    """``--input`` is read before any host; even a malformed target must not block it."""
    monkeypatch.setenv("COMFYUI_URL", url)
    calls = patched_run(envelope(data=_VALID))

    server.validate_workflow("wf.json", object_info_path="oi.json")
    server.nodes(action="search", query="KSampler", object_info_path="oi.json")

    assert calls[0]["cmd"][4:] == [
        "validate",
        "--workflow",
        "wf.json",
        "--input",
        "oi.json",
    ]
    assert "--host" not in calls[1]["cmd"]


def test_template_local_check_reads_a_loopback_target(patched_run, monkeypatch):
    """``fetch_template`` / ``get_template``'s check must match where the run goes."""
    monkeypatch.setenv("COMFYUI_URL", "http://127.0.0.1:9001")
    calls = patched_run(envelope(data=_VALID))

    server._local_template_check("wf.json")

    assert calls[0]["cmd"][4:] == ["validate", "--workflow", "wf.json", *_TUNNEL]


def test_template_local_check_unchecked_for_a_non_loopback_target(
    patched_run, monkeypatch
):
    """The refusal degrades the template check to ``checked: False``, never a denial."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_run(envelope(data=_VALID))

    result = server._local_template_check("wf.json")

    assert result["checked"] is False
    assert calls == []
    # The refusal happened before any spawn, so the summary must not claim the
    # server was unreachable or send the user to launch_comfyui (which refuses
    # with a remote configured); it must name the route that works.
    assert result["reason"] == "remote_catalog_unreadable"
    assert "launch_comfyui" not in result["summary"]
    assert "unreachable" not in result["summary"]
    assert "object_info_path" in result["summary"]


@pytest.mark.parametrize("written", [True, False])
@pytest.mark.parametrize(
    ("var", "value"),
    [
        ("COMFYUI_URL", "http://127.0.0.1:9001"),
        ("COMFY_LOCAL_URL", "http://127.0.0.1:8188"),
    ],
)
def test_template_local_check_unreachable_configured_target_no_launch_hint(
    patched_run, monkeypatch, var, value, written
):
    """A tunnel or COMFY_LOCAL_URL that does not answer is not fixed by launch_comfyui.

    launch_comfyui refuses while either variable is set, so the summary must
    name the configured target instead of sending the user to a tool that refuses.
    """
    for name in ("COMFYUI_URL", "COMFYUI_HOST", "COMFYUI_PORT", "COMFY_LOCAL_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(var, value)
    patched_run(
        envelope(ok=False, error={"code": "comfyui_unreachable", "message": "down"})
    )

    result = server._local_template_check("wf.json", written=written)

    assert result["checked"] is False
    assert result["reason"] == "configured_target_unchecked"
    assert "`launch_comfyui` cannot" in result["summary"]
    assert "Start ComfyUI with `launch_comfyui`" not in result["summary"]
    assert var in result["summary"]


def test_template_local_check_malformed_target_stays_advisory(patched_run, monkeypatch):
    """A malformed COMFYUI_URL never raises out of the advisory template check."""
    monkeypatch.setenv("COMFYUI_URL", "http://127.0.0.1:notaport")
    patched_run(
        envelope(ok=False, error={"code": "comfyui_unreachable", "message": "down"})
    )

    result = server._local_template_check("wf.json")

    assert result["checked"] is False


def test_template_local_check_unreachable_local_still_says_launch(
    patched_run, monkeypatch
):
    """With no remote configured, a failed check keeps the launch_comfyui hint."""
    monkeypatch.delenv("COMFYUI_URL", raising=False)
    monkeypatch.delenv("COMFYUI_HOST", raising=False)
    monkeypatch.delenv("COMFYUI_PORT", raising=False)
    patched_run(
        envelope(ok=False, error={"code": "comfyui_unreachable", "message": "down"})
    )

    result = server._local_template_check("wf.json")

    assert result["reason"] == "check_unavailable"
    assert "launch_comfyui" in result["summary"]


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("127.0.0.1", True),
        ("127.8.9.10", True),
        ("localhost", True),
        ("LOCALHOST", True),
        ("::1", True),
        ("[::1]", True),
        ("gpu.example", False),
        ("10.0.0.7", False),
        ("0.0.0.0", False),
        ("", False),
    ],
)
def test_loopback_rule_matches_comfy_cli(host, expected):
    assert target._host_is_loopback(host) is expected


def test_checks_unchanged_without_a_target(patched_run):
    """No remote configured: argv byte-identical to before."""
    calls = patched_run(envelope(data=_VALID))

    server._run_comfy("validate", "--workflow", "wf.json")
    server._run_comfy("nodes", "search", "KSampler")

    assert calls[0]["cmd"][4:] == ["validate", "--workflow", "wf.json"]
    assert calls[1]["cmd"][4:] == ["nodes", "search", "KSampler"]


def test_template_local_check_timeout_does_not_say_launch(patched_run):
    """A validate that ran out of time must not tell the user to start ComfyUI."""
    patched_run(raises=subprocess.TimeoutExpired(cmd="comfy", timeout=60))

    result = server._local_template_check("wf.json")

    assert result["checked"] is False
    assert result["reason"] == "check_timed_out"
    assert "launch_comfyui" not in result["summary"]
    assert "still written" in result["summary"]
    assert "validate_workflow" in result["summary"]


def test_get_template_timeout_routes_retry_through_fetch_template(patched_run):
    """get_template's scratch copy is deleted, so the retry cannot name its path."""
    patched_run(raises=subprocess.TimeoutExpired(cmd="comfy", timeout=60))

    result = server._local_template_check("wf.json", written=False)

    assert "still written" not in result["summary"]
    assert "fetch_template" in result["summary"]
