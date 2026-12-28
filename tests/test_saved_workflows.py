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
4. ``get_saved_workflow`` returning the path comfy-cli actually wrote (anchored
   to the child's cwd, ``COMFY_PROJECT`` when set), ready for ``run_workflow``,
   and refusing an empty ``out_path``.
"""

from __future__ import annotations

import ntpath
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


@pytest.mark.parametrize("host", ["gpu:8189", "gpu:", "1:2:3", "fe80::1%eth0"])
def test_colon_host_that_is_not_ipv6_refused_before_spawn(
    monkeypatch, patched_run, host
):
    """`gpu:8189` would become `http://[gpu:8189]:8188`, which comfy-cli cannot
    parse; it would fall back to this machine and answer from the wrong library."""
    monkeypatch.setenv("COMFYUI_HOST", host)
    calls = patched_run(envelope(data=LIST_DATA))

    for call in (
        lambda: server.list_saved_workflows(),
        lambda: server.get_saved_workflow("flux.json", "flux.json"),
    ):
        with pytest.raises(errors.ComfyCliError, match="NOT returned instead"):
            call()
    assert calls == []


@pytest.mark.parametrize("host", ["::1", "2001:db8::1", "[2001:db8::1]"])
def test_valid_ipv6_host_is_forwarded(monkeypatch, patched_run, host):
    monkeypatch.setenv("COMFYUI_HOST", host)
    calls = patched_run(envelope(data=LIST_DATA))

    server.list_saved_workflows()

    assert calls[0]["env"]["COMFY_LOCAL_URL"].startswith("http://[")


@pytest.mark.parametrize("workflow_id", ["", "   "])
def test_get_rejects_blank_workflow_id(patched_run, workflow_id):
    calls = patched_run(envelope(data=None))

    with pytest.raises(errors.ComfyCliError, match="empty"):
        server.get_saved_workflow(workflow_id, "flux.json")
    assert calls == []


def test_get_rejects_an_oversized_workflow_id(patched_run):
    calls = patched_run(envelope(data=None))

    with pytest.raises(errors.ComfyCliError):
        server.get_saved_workflow("x" * 200_000, "flux.json")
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


def test_get_relative_path_follows_comfy_project(monkeypatch, patched_run, tmp_path):
    """With COMFY_PROJECT set, comfy-cli runs there, so a relative out_path lands
    there too. The tool hands comfy-cli that absolute path and returns the same
    one, never one under this server's cwd."""
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("COMFY_PROJECT", str(project))
    monkeypatch.chdir(tmp_path)
    calls = patched_run(envelope(data={"bytes": 1}))

    result = server.get_saved_workflow("flux.json", "flux.json")

    expected = os.path.join(os.path.realpath(str(project)), "flux.json")
    assert os.path.realpath(result["path"]) == expected
    assert calls[0]["cmd"][-1] == result["path"]
    assert calls[0]["cwd"] == str(project)


def test_get_relative_path_without_project_uses_server_cwd(
    monkeypatch, patched_run, tmp_path
):
    monkeypatch.delenv("COMFY_PROJECT", raising=False)
    monkeypatch.chdir(tmp_path)
    calls = patched_run(envelope(data={"bytes": 1}))

    result = server.get_saved_workflow("flux.json", "flux.json")

    assert os.path.realpath(result["path"]) == os.path.join(
        os.path.realpath(str(tmp_path)), "flux.json"
    )
    assert calls[0]["cmd"][-1] == result["path"]


def test_get_expands_home(monkeypatch, patched_run, tmp_path):
    """`~/` is expanded before the spawn, so path and --out agree."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    calls = patched_run(envelope(data={"bytes": 1}))

    result = server.get_saved_workflow("flux.json", "~/flux.json")

    assert result["path"] == str(tmp_path) + "/flux.json"
    assert calls[0]["cmd"][-1] == result["path"]


def test_get_does_not_expand_tilde_name(monkeypatch, patched_run, tmp_path):
    """`~name` is a literal relative name under the project root, not a user's home."""
    monkeypatch.setenv("COMFY_PROJECT", str(tmp_path))
    calls = patched_run(envelope(data={"bytes": 1}))

    result = server.get_saved_workflow("flux.json", "~draft.json")

    assert os.path.basename(result["path"]) == "~draft.json"
    assert calls[0]["cmd"][-1] == result["path"]


def test_get_keeps_dotdot_for_the_filesystem(monkeypatch, patched_run, tmp_path):
    """`link/..` is not collapsed as text (that could redirect the write)."""
    monkeypatch.setenv("COMFY_PROJECT", str(tmp_path))
    calls = patched_run(envelope(data={"bytes": 1}))
    out = os.path.join("link", "..", "flux.json")

    result = server.get_saved_workflow("flux.json", out)

    expected = os.path.join(str(tmp_path), out)
    assert result["path"] == expected
    assert calls[0]["cmd"][-1] == expected


@pytest.mark.parametrize("out_path", ["", "   "])
def test_get_rejects_empty_out_path(patched_run, out_path):
    calls = patched_run(envelope(data=None))

    with pytest.raises(errors.ComfyCliError, match="empty"):
        server.get_saved_workflow("flux.json", out_path)
    assert calls == []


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


def test_list_first_page_sends_no_offset(patched_run):
    """`--offset` needs comfy-cli 1.24.0; the default page works without it."""
    calls = patched_run(envelope(data=LIST_DATA))

    server.list_saved_workflows()

    assert "--offset" not in calls[0]["cmd"]


def test_list_later_page_sends_offset(patched_run):
    calls = patched_run(envelope(data=LIST_DATA))

    server.list_saved_workflows(offset=20)

    cmd = calls[0]["cmd"]
    assert cmd[cmd.index("--offset") + 1] == "20"


def test_list_offset_on_old_comfy_cli_names_the_upgrade(patched_run):
    patched_run("", returncode=2, stderr="Error: No such option: '--offset'.\n")

    with pytest.raises(errors.ComfyCliError, match="1.24.0"):
        server.list_saved_workflows(offset=20)


@pytest.mark.parametrize("out_path", ["flux.json/", "out/", "~/", "dir" + os.sep])
def test_get_rejects_directory_shaped_out_path(patched_run, out_path):
    """comfy-cli writes `Path(out)`, dropping the slash, so the returned string
    would not name the file that was written."""
    calls = patched_run(envelope(data={"bytes": 1}))

    with pytest.raises(errors.ComfyCliError, match="separator"):
        server.get_saved_workflow("flux.json", out_path)
    assert calls == []


@pytest.mark.parametrize("out_path", ["D:flux.json", "D:sub/flux.json"])
def test_get_rejects_drive_relative_out_path(monkeypatch, patched_run, out_path):
    """`D:flux.json` is not anchored by a join on Windows. ntpath's splitdrive
    stands in for it so the check is exercised on every OS."""
    monkeypatch.setattr(os.path, "splitdrive", ntpath.splitdrive)
    calls = patched_run(envelope(data={"bytes": 1}))

    with pytest.raises(errors.ComfyCliError, match="drive"):
        server.get_saved_workflow("flux.json", out_path)
    assert calls == []


@pytest.mark.parametrize("out_path", ["D:/flux.json", "D:" + os.sep + "flux.json"])
def test_get_accepts_drive_absolute_out_path(monkeypatch, patched_run, out_path):
    monkeypatch.setattr(os.path, "splitdrive", ntpath.splitdrive)
    monkeypatch.setattr(os.path, "join", lambda base, p: p)
    calls = patched_run(envelope(data={"bytes": 1}))

    result = server.get_saved_workflow("flux.json", out_path)

    assert result["path"] == out_path
    assert calls[0]["cmd"][-1] == out_path
