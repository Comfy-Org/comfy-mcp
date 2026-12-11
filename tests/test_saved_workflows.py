"""Tests for the saved-workflow library tools.

``list_saved_workflows`` / ``get_saved_workflow`` wrap ``comfy workflow list``
and ``comfy workflow get --out``. Those verbs take no ``--host``/``--port``, so
a configured target reaches comfy-cli as ``COMFY_LOCAL_URL`` in the child's env
instead. These lock in:

1. The exact passthrough argv, with nothing forwarded for the local default.
2. A configured ``COMFYUI_URL`` riding as the child's ``COMFY_LOCAL_URL`` (and
   never as ``--host``/``--port``, which these verbs would reject).
3. A host that cannot ride inside a URL being refused before any spawn, rather
   than silently answering for this machine.
4. ``get_saved_workflow`` returning the absolute path written, ready for
   ``run_workflow``.
"""

from __future__ import annotations

import os

import pytest
from conftest import envelope

from comfy_mcp import errors, server

LIST_DATA = {
    "count": 1,
    "workflows": [{"id": "flux.json", "name": "flux"}],
    "total": 1,
    "has_more": False,
}


@pytest.fixture(autouse=True)
def _no_local_url(monkeypatch):
    monkeypatch.delenv("COMFY_LOCAL_URL", raising=False)


def test_list_argv_local_default(patched_run):
    calls = patched_run(envelope(data=LIST_DATA))

    assert server.list_saved_workflows() == LIST_DATA

    assert calls[0]["cmd"][4:] == [
        "workflow",
        "list",
        "--limit",
        "20",
        "--offset",
        "0",
    ]
    assert "COMFY_LOCAL_URL" not in calls[0]["env"]


def test_list_forwards_name_filter_and_paging(patched_run):
    calls = patched_run(envelope(data=LIST_DATA))

    server.list_saved_workflows(name="flux", limit=5, offset=10)

    assert calls[0]["cmd"][4:] == [
        "workflow",
        "list",
        "--limit",
        "5",
        "--offset",
        "10",
        "--name",
        "flux",
    ]


def test_list_follows_configured_target_as_local_url(monkeypatch, patched_run):
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:8189")
    calls = patched_run(envelope(data=LIST_DATA))

    server.list_saved_workflows()

    assert calls[0]["env"]["COMFY_LOCAL_URL"] == "http://gpu.example:8189"
    assert "--host" not in calls[0]["cmd"]
    assert "--port" not in calls[0]["cmd"]


def test_list_brackets_ipv6_target(monkeypatch, patched_run):
    monkeypatch.setenv("COMFYUI_URL", "http://[2001:db8::1]:8188")
    calls = patched_run(envelope(data=LIST_DATA))

    server.list_saved_workflows()

    assert calls[0]["env"]["COMFY_LOCAL_URL"] == "http://[2001:db8::1]:8188"


def test_unforwardable_host_refused_before_spawn(monkeypatch, patched_run):
    monkeypatch.setenv("COMFYUI_HOST", "gpu box")
    calls = patched_run(envelope(data=LIST_DATA))

    with pytest.raises(errors.ComfyCliError, match="NOT returned instead"):
        server.list_saved_workflows()
    assert calls == []


def test_get_argv_and_returns_abspath(patched_run, tmp_path):
    out = tmp_path / "flux.json"
    calls = patched_run(
        envelope(
            data={
                "workflow_id": "flux.json",
                "out": str(out),
                "bytes": 42,
                "node_count": 3,
            }
        )
    )

    result = server.get_saved_workflow("flux.json", str(out))

    assert calls[0]["cmd"][4:] == ["workflow", "get", "flux.json", "--out", str(out)]
    assert result["path"] == str(out)
    assert result["node_count"] == 3


def test_get_resolves_relative_path(monkeypatch):
    monkeypatch.setattr(server, "_run_comfy", lambda *a, **k: {"bytes": 1})
    result = server.get_saved_workflow("flux.json", "flux.json")
    assert result["path"] == os.path.abspath("flux.json")


def test_get_follows_configured_target_as_local_url(monkeypatch, patched_run, tmp_path):
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:8188")
    calls = patched_run(envelope(data={"workflow_id": "flux.json"}))

    server.get_saved_workflow("flux.json", str(tmp_path / "flux.json"))

    assert calls[0]["env"]["COMFY_LOCAL_URL"] == "http://gpu.example:8188"
    assert "--host" not in calls[0]["cmd"]


@pytest.mark.parametrize(
    ("workflow_id", "out_path"),
    [("-x.json", "flux.json"), ("flux.json", "-out.json")],
)
def test_get_rejects_option_like_args(patched_run, workflow_id, out_path):
    calls = patched_run(envelope(data=None))

    with pytest.raises(errors.ComfyCliError):
        server.get_saved_workflow(workflow_id, out_path)
    assert calls == []


def test_get_rejects_embedded_nul(patched_run):
    calls = patched_run(envelope(data=None))

    with pytest.raises(errors.ComfyCliError):
        server.get_saved_workflow("flux\x00.json", "flux.json")
    assert calls == []


@pytest.mark.parametrize(
    "call",
    [
        lambda: server.list_saved_workflows(),
        lambda: server.get_saved_workflow("a.json", "a.json"),
    ],
    ids=["list", "get"],
)
def test_always_reads_the_local_store_never_cloud(patched_run, call):
    calls = patched_run(envelope())

    call()

    assert calls[0]["cmd"][1:4] == ["--json", "--where", "local"]
