"""Tests for ``install_comfyui`` — first-run ``comfy install`` behind a consent gate.

On a machine with no ComfyUI no other tool can get an assistant to a first
image, so this tool exists; it downloads several GB and pip-installs into the
user's environment, so it asks first. These tests pin:

1. The consent posture shared with ``update_comfyui(target="all")``: prompt
   every call on a client that can be prompted (``confirm_install=True`` does
   not skip it), no child spawned on refusal, explicit flag only as the
   fallback for a client that cannot be prompted.
2. argv: the caller's ``gpu`` string never reaches argv; ``--skip-prompt`` and
   ``--workspace`` go BEFORE ``install`` (they are comfy-cli global options);
   ``"auto"`` always resolves to a concrete flag, because ``comfy --skip-prompt
   install`` with no GPU flag exits 1.
3. It never overwrites: an existing workspace is refused before anyone is asked.

comfy-cli is mocked throughout.
"""

from __future__ import annotations

import asyncio

import pytest
from test_update_consent import _FakeCtx

from comfy_mcp import server


def _install(*args, **kwargs):
    return asyncio.run(server.install_comfyui(*args, **kwargs))


@pytest.fixture
def no_workspace(monkeypatch):
    monkeypatch.setattr(server, "_workspace_report", lambda: None)


# --- argv -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("gpu", "flag"),
    [
        ("nvidia", "--nvidia"),
        ("amd", "--amd"),
        ("apple", "--m-series"),
        ("cpu", "--cpu"),
        (" CPU ", "--cpu"),
    ],
)
def test_approved_install_forwards_the_mapped_flag(
    patched_plain_run, no_workspace, gpu, flag
):
    calls = patched_plain_run(
        0, stderr="ComfyUI is installed at: /home/u/comfy/ComfyUI"
    )
    ctx = _FakeCtx(action="accept", approve=True)

    result = _install(gpu, ctx=ctx)

    assert len(ctx.elicitations) == 1
    assert calls[0]["cmd"][4:] == ["--skip-prompt", "install", flag]
    assert result["ok"] is True
    assert result["next"] == "launch_comfyui"
    assert result["gpu"] == gpu.strip().lower()


def test_workspace_is_a_global_option_before_install(
    patched_plain_run, no_workspace, tmp_path
):
    target = tmp_path / "fresh"
    calls = patched_plain_run(0)

    _install("cpu", workspace=str(target), ctx=_FakeCtx(action="accept", approve=True))

    assert calls[0]["cmd"][4:] == [
        "--skip-prompt",
        "--workspace",
        str(target),
        "install",
        "--cpu",
    ]


@pytest.mark.parametrize(
    ("platform", "machine", "which", "expected"),
    [
        ("darwin", "arm64", {}, "--m-series"),
        ("darwin", "x86_64", {}, "--cpu"),
        ("linux", "x86_64", {"nvidia-smi": "/usr/bin/nvidia-smi"}, "--nvidia"),
        ("linux", "x86_64", {"rocm-smi": "/opt/rocm/bin/rocm-smi"}, "--amd"),
        ("linux", "x86_64", {}, "--cpu"),
    ],
)
def test_auto_always_resolves_to_a_concrete_flag(
    patched_plain_run, no_workspace, monkeypatch, platform, machine, which, expected
):
    """`comfy --skip-prompt install` with NO gpu flag exits 1, so auto must pick one."""
    import platform as _platform

    monkeypatch.setattr(server.sys, "platform", platform)
    monkeypatch.setattr(_platform, "machine", lambda: machine)
    calls = patched_plain_run(0)
    # After the fixture, which patches `shutil.which` itself to find `comfy`.
    fixture_which = server.shutil.which
    gpu_tools = {"nvidia-smi", "rocm-smi"}
    monkeypatch.setattr(
        server.shutil,
        "which",
        lambda name, *a, **k: (
            which.get(name) if name in gpu_tools else fixture_which(name, *a, **k)
        ),
    )
    ctx = _FakeCtx(action="accept", approve=True)

    _install(ctx=ctx)

    assert calls[0]["cmd"][-1] == expected
    assert calls[0]["cmd"][-2] == "install"


@pytest.mark.parametrize("gpu", ["intel_arc", "--nvidia", "nvidia --cpu", "", None, 3])
def test_unknown_gpu_is_rejected_before_anyone_is_asked(
    patched_plain_run, no_workspace, gpu
):
    calls = patched_plain_run(0)
    ctx = _FakeCtx(action="accept", approve=True)

    with pytest.raises(server.ComfyCliError, match="invalid gpu"):
        _install(gpu, ctx=ctx)

    assert ctx.elicitations == []
    assert calls == []


# --- consent ----------------------------------------------------------------


@pytest.mark.parametrize("action", ["decline", "cancel"])
def test_refusal_spawns_nothing(patched_plain_run, no_workspace, action):
    calls = patched_plain_run(0)

    with pytest.raises(server.ComfyCliError, match="not confirmed"):
        _install("cpu", confirm_install=True, ctx=_FakeCtx(action=action))

    assert calls == []


def test_confirm_flag_does_not_skip_the_prompt(patched_plain_run, no_workspace):
    calls = patched_plain_run(0)
    ctx = _FakeCtx(action="accept", approve=True)

    _install("cpu", confirm_install=True, ctx=ctx)

    assert len(ctx.elicitations) == 1
    prompt = ctx.elicitations[0]
    assert "several GB" in prompt and "PyTorch" in prompt and "'cpu'" in prompt
    assert len(calls) == 1


def test_unpromptable_client_needs_the_flag(patched_plain_run, no_workspace):
    calls = patched_plain_run(0)
    ctx = _FakeCtx(supports_elicitation=False)

    with pytest.raises(server.ComfyCliError, match="confirm_install=True"):
        _install("cpu", ctx=ctx)
    assert calls == []

    _install("cpu", confirm_install=True, ctx=ctx)
    assert ctx.elicitations == []
    assert len(calls) == 1


# --- never overwrite --------------------------------------------------------


def test_existing_default_workspace_is_refused_before_asking(
    patched_plain_run, monkeypatch, tmp_path
):
    (tmp_path / "main.py").write_text("")
    monkeypatch.setattr(server, "_workspace_report", lambda: {"path": str(tmp_path)})
    calls = patched_plain_run(0)
    ctx = _FakeCtx(action="accept", approve=True)

    with pytest.raises(server.ComfyCliError, match="update_comfyui"):
        _install("cpu", ctx=ctx)

    assert ctx.elicitations == []
    assert calls == []


def test_resolved_but_missing_default_workspace_installs(
    patched_plain_run, monkeypatch, tmp_path
):
    """The fresh-machine case: comfy env names ~/comfy/ComfyUI, which does not exist."""
    monkeypatch.setattr(
        server, "_workspace_report", lambda: {"path": str(tmp_path / "nope")}
    )
    calls = patched_plain_run(0)

    _install("cpu", ctx=_FakeCtx(action="accept", approve=True))

    assert len(calls) == 1


def test_non_empty_explicit_workspace_is_refused(
    patched_plain_run, no_workspace, tmp_path
):
    (tmp_path / "something").write_text("x")
    calls = patched_plain_run(0)

    with pytest.raises(server.ComfyCliError, match="never overwrites"):
        _install(
            "cpu", workspace=str(tmp_path), ctx=_FakeCtx(action="accept", approve=True)
        )

    assert calls == []


def test_busy_lock_refuses_before_asking(patched_plain_run, no_workspace):
    calls = patched_plain_run(0)
    ctx = _FakeCtx(action="accept", approve=True)
    server._UPDATE_LOCK.acquire()
    try:
        with pytest.raises(server.ComfyCliError, match="already running"):
            _install("cpu", ctx=ctx)
    finally:
        server._UPDATE_LOCK.release()

    assert ctx.elicitations == []
    assert calls == []


# --- review-panel follow-ups ------------------------------------------------


def test_relative_workspace_is_refused_before_prompting(
    patched_plain_run, no_workspace
):
    calls = patched_plain_run(0)
    ctx = _FakeCtx(action="accept", approve=True)
    with pytest.raises(server.ComfyCliError, match="absolute path"):
        _install("cpu", workspace="relative/dir", ctx=ctx)
    assert ctx.elicitations == [] and calls == []


def test_remote_target_is_refused(patched_plain_run, no_workspace, monkeypatch):
    monkeypatch.setattr(server, "_remote_target_configured", lambda: True)
    calls = patched_plain_run(0)
    ctx = _FakeCtx(action="accept", approve=True)
    with pytest.raises(server.ComfyCliError, match="remote"):
        _install("cpu", ctx=ctx)
    assert ctx.elicitations == [] and calls == []


def test_comfy_local_url_is_refused(patched_plain_run, no_workspace, monkeypatch):
    # COMFY_LOCAL_URL alone can point the run tools at another machine; the
    # install_node guard already refuses it, and so must this one, before asking.
    monkeypatch.delenv("COMFYUI_URL", raising=False)
    monkeypatch.delenv("COMFYUI_HOST", raising=False)
    monkeypatch.setenv("COMFY_LOCAL_URL", "http://10.0.0.7:8188")
    calls = patched_plain_run(0)
    ctx = _FakeCtx(action="accept", approve=True)
    with pytest.raises(server.ComfyCliError, match="COMFY_LOCAL_URL"):
        _install("cpu", ctx=ctx)
    assert ctx.elicitations == [] and calls == []


def test_comfy_local_url_with_existing_install_says_already_installed(
    patched_plain_run, monkeypatch, tmp_path
):
    # COMFY_LOCAL_URL often names this machine's own ComfyUI on another port.
    # Then the accurate answer is "already installed", not "unset the variable".
    monkeypatch.delenv("COMFYUI_URL", raising=False)
    monkeypatch.delenv("COMFYUI_HOST", raising=False)
    monkeypatch.setenv("COMFY_LOCAL_URL", "http://127.0.0.1:8189")
    (tmp_path / "main.py").write_text("")
    monkeypatch.setattr(server, "_workspace_report", lambda: {"path": str(tmp_path)})
    calls = patched_plain_run(0)
    ctx = _FakeCtx(action="accept", approve=True)
    with pytest.raises(server.ComfyCliError, match="already installed") as err:
        _install("cpu", ctx=ctx)
    # Not the "unset COMFY_LOCAL_URL to install here" refusal either.
    assert "unset comfy_local_url" not in str(err.value).lower()
    assert ctx.elicitations == [] and calls == []


def test_existing_install_advice_names_no_tool_that_refuses_under_comfy_local_url(
    patched_plain_run, monkeypatch, tmp_path
):
    # update_comfyui and launch_comfyui both refuse while COMFY_LOCAL_URL is
    # set, so "Use update_comfyui ... or launch_comfyui" was a dead end.
    monkeypatch.delenv("COMFYUI_URL", raising=False)
    monkeypatch.delenv("COMFYUI_HOST", raising=False)
    monkeypatch.setenv("COMFY_LOCAL_URL", "http://127.0.0.1:8189")
    (tmp_path / "main.py").write_text("")
    monkeypatch.setattr(server, "_workspace_report", lambda: {"path": str(tmp_path)})
    calls = patched_plain_run(0)
    with pytest.raises(server.ComfyCliError, match="already installed") as err:
        _install("cpu", ctx=_FakeCtx(action="accept", approve=True))
    msg = str(err.value)
    assert "Use update_comfyui" not in msg
    assert "refuse while COMFY_LOCAL_URL is set" in msg
    assert "launch -- --port <that port>" in msg
    assert "--workspace" in msg
    assert "unset comfy_local_url" not in msg.lower()
    assert "never overwrites" in msg
    assert calls == []


def test_existing_install_advice_without_a_target_names_the_tools(
    patched_plain_run, monkeypatch, tmp_path
):
    monkeypatch.delenv("COMFYUI_URL", raising=False)
    monkeypatch.delenv("COMFYUI_HOST", raising=False)
    monkeypatch.delenv("COMFY_LOCAL_URL", raising=False)
    (tmp_path / "main.py").write_text("")
    monkeypatch.setattr(server, "_workspace_report", lambda: {"path": str(tmp_path)})
    calls = patched_plain_run(0)
    with pytest.raises(server.ComfyCliError, match="already installed") as err:
        _install("cpu", ctx=_FakeCtx(action="accept", approve=True))
    assert "Use update_comfyui to update it, or launch_comfyui" in str(err.value)
    assert calls == []


def test_a_file_at_the_workspace_path_counts_as_taken(tmp_path):
    f = tmp_path / "afile"
    f.write_text("x")
    assert server._existing_comfyui_workspace(str(f)) == str(f)
    assert server._existing_comfyui_workspace(str(tmp_path / "missing")) is None


def test_install_rechecks_the_target_after_approval(
    patched_plain_run, no_workspace, tmp_path, monkeypatch
):
    target = tmp_path / "ws"
    seen = iter([None, str(target)])
    monkeypatch.setattr(server, "_existing_comfyui_workspace", lambda _w: next(seen))
    calls = patched_plain_run(0)
    with pytest.raises(server.ComfyCliError, match="while this request waited"):
        _install(
            "cpu", workspace=str(target), ctx=_FakeCtx(action="accept", approve=True)
        )
    assert calls == []
    assert not server._UPDATE_LOCK.locked()
