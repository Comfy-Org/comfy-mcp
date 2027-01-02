"""``workflow_models``: a thin passthrough to ``comfy workflow models``.

Pins the argv (bare positional, ``--input`` for a saved catalog, the target
forwarded only when one resolves, refused up front when it is not loopback), that comfy-cli's report comes back untouched
(its ``missing[].download`` keys are exactly ``download_model``'s arguments), the
missing-verb upgrade message, and that a remote answer carries the
"download_model writes locally" note.
"""

from __future__ import annotations

import inspect

import pytest
from conftest import envelope

from comfy_mcp import server, target

# The shape comfy-cli 1.31.0 emits (comfy_cli/schemas/workflow_models.json).
REPORT = {
    "workflow": "/tmp/wf.json",
    "format": "ui",
    "ready": False,
    "stale": False,
    "models": [
        {
            "node_id": "3",
            "class_type": "UpscaleModelLoader",
            "widget": "model_name",
            "value": "RealESRGAN_x2.pth",
            "filename": "RealESRGAN_x2.pth",
            "folder": "upscale_models",
            "url": "https://example.com/RealESRGAN_x2.pth",
            "status": "missing",
            "installed_as": None,
        }
    ],
    "missing": [
        {
            "filename": "RealESRGAN_x2.pth",
            "folder": "upscale_models",
            "url": "https://example.com/RealESRGAN_x2.pth",
            "values": ["RealESRGAN_x2.pth"],
            "node_ids": ["3"],
            "download": {
                "url": "https://example.com/RealESRGAN_x2.pth",
                "relative_path": "models/upscale_models",
                "filename": "RealESRGAN_x2.pth",
            },
            "reason": None,
        }
    ],
    "nodes_missing": [],
    "skipped": [],
    "warnings": [],
}


# What `workflow_models` hands back for REPORT's row: the folder by `model_type`, so
# comfy-cli asks the running ComfyUI (Desktop included) where it goes.
TYPED_MISSING = [
    {
        **REPORT["missing"][0],
        "download": {
            "url": "https://example.com/RealESRGAN_x2.pth",
            "filename": "RealESRGAN_x2.pth",
            "model_type": "upscale_models",
        },
    }
]


def _subcommand(cmd: list[str]) -> list[str]:
    return cmd[cmd.index("workflow") :]


def test_passthrough_argv_and_report(patched_run):
    calls = patched_run(envelope(data=REPORT))

    result = server.workflow_models("wf.json")

    assert result == {**REPORT, "missing": TYPED_MISSING}
    cmd = calls[0]["cmd"]
    assert cmd[1:4] == ["--json", "--where", "local"]
    assert _subcommand(cmd) == ["workflow", "models", "wf.json"]


def test_saved_catalog_is_forwarded_and_no_target(patched_run, monkeypatch):
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_run(envelope(data=REPORT))

    result = server.workflow_models("wf.json", object_info_path="oi.json")

    assert _subcommand(calls[0]["cmd"]) == [
        "workflow",
        "models",
        "wf.json",
        "--input",
        "oi.json",
    ]
    # A saved catalog is not a server: no target note either.
    assert "comfy_target_note" not in result


def test_configured_loopback_target_is_forwarded_and_noted(patched_run, monkeypatch):
    # An SSH tunnel to a remote: comfy-cli reads a loopback catalog live.
    monkeypatch.setenv("COMFYUI_URL", "http://127.0.0.1:9001")
    calls = patched_run(envelope(data=REPORT))

    result = server.workflow_models("wf.json")

    assert _subcommand(calls[0]["cmd"]) == [
        "workflow",
        "models",
        "wf.json",
        "--host",
        "127.0.0.1",
        "--port",
        "9001",
    ]
    note = result["comfy_target_note"]
    assert note["host"] == "127.0.0.1"
    assert "download_model" in note["note"]
    assert result["missing"] == TYPED_MISSING


def test_non_loopback_target_is_refused_with_the_saved_catalog_route(
    patched_run, monkeypatch
):
    # comfy-cli refuses a live catalog from a non-loopback host in local mode
    # ("start ComfyUI" / "--where cloud", both wrong here), so the tool refuses
    # first, names `object_info_path`, and never shells out.
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_run(envelope(data=REPORT))

    with pytest.raises(server.ComfyCliError) as info:
        server.workflow_models("wf.json")

    assert calls == []
    assert info.value.code == target.REMOTE_LIVE_CATALOG_CODE
    message = str(info.value)
    assert "workflow_models" in message
    assert "object_info_path" in message
    assert "--where" not in message


def test_discovered_desktop_port_is_forwarded_with_a_download_caveat(
    patched_run, monkeypatch
):
    monkeypatch.setattr(
        target,
        "_forward_target",
        lambda: ("127.0.0.1", 8000, target._COMFY_DESKTOP_PORT_LOCK_SOURCE),
    )
    calls = patched_run(envelope(data=REPORT))

    result = server.workflow_models("wf.json")

    assert _subcommand(calls[0]["cmd"])[-4:] == [
        "--host",
        "127.0.0.1",
        "--port",
        "8000",
    ]
    # Desktop is not a remote, so no target note; but comfy-cli's workspace need
    # not be the folder Desktop reads, so the re-download trap is named.
    assert "comfy_target_note" not in result
    assert "Comfy Desktop" in result["download_note"]
    assert "do not download it again" in result["download_note"]


def test_comfy_local_url_gets_the_download_caveat(patched_run, monkeypatch):
    monkeypatch.setenv("COMFY_LOCAL_URL", "http://box.example:8188")
    calls = patched_run(envelope(data=REPORT))

    result = server.workflow_models("wf.json")

    # comfy-cli resolves COMFY_LOCAL_URL itself: nothing is forwarded.
    assert _subcommand(calls[0]["cmd"]) == ["workflow", "models", "wf.json"]
    assert "COMFY_LOCAL_URL" in result["download_note"]


def test_plain_local_default_is_returned_untouched(patched_run):
    patched_run(envelope(data=REPORT))

    result = server.workflow_models("wf.json")

    assert "download_note" not in result and "comfy_target_note" not in result


def test_download_rows_are_download_model_arguments(patched_run):
    """``missing[].download`` must splat into ``download_model`` unchanged."""
    patched_run(envelope(data=REPORT))
    result = server.workflow_models("wf.json")
    params = inspect.signature(server.download_model).parameters
    for key in result["missing"][0]["download"]:
        assert key in params


@pytest.mark.parametrize(
    "download",
    [
        # Not `models/<folder>`: whatever comfy-cli offered is relayed as is.
        {
            "url": "https://e.x/a.pth",
            "relative_path": "models/other",
            "filename": "a.pth",
        },
        None,
    ],
)
def test_only_a_models_folder_row_is_rewritten(patched_run, download):
    row = {**REPORT["missing"][0], "download": download}
    patched_run(envelope(data={**REPORT, "missing": [row]}))

    result = server.workflow_models("wf.json")

    assert result["missing"] == [row]


def test_saved_catalog_rows_are_typed_too(patched_run):
    patched_run(envelope(data=REPORT))

    result = server.workflow_models("wf.json", object_info_path="oi.json")

    assert result["missing"] == TYPED_MISSING


def test_missing_verb_names_the_release(patched_run):
    patched_run(
        "",
        returncode=2,
        stderr=(
            "Usage: comfy workflow [OPTIONS] COMMAND [ARGS]...\n"
            "Error: No such command 'models'."
        ),
    )

    with pytest.raises(server.ComfyCliError, match="workflow_models unavailable") as ei:
        server.workflow_models("wf.json")

    assert "1.31.0" in str(ei.value)


def test_missing_verb_names_the_release_on_an_enveloped_usage_error(patched_run):
    """comfy-cli 1.25.0+ wraps Click's rejection in a ``usage_error`` envelope.

    Measured on the published 1.30.0 wheel: exit 2, ``ok: false``, code
    ``usage_error``, message ``No such command 'models'.`` Before this case the
    upgrade text was unreachable on every comfy-cli from 1.25.0 to 1.30.0.
    """
    patched_run(
        envelope(
            ok=False,
            error={
                "code": "usage_error",
                "message": "No such command 'models'.",
                "hint": "run `comfy workflow --help` for the accepted arguments and options",
            },
        ),
        returncode=2,
    )

    with pytest.raises(server.ComfyCliError, match="workflow_models unavailable") as ei:
        server.workflow_models("wf.json")

    assert "1.31.0" in str(ei.value)


def test_a_relayed_phrase_under_another_code_is_not_a_missing_verb(patched_run):
    """Only comfy-cli's own ``usage_error`` envelope counts, not any exit-2 envelope."""
    patched_run(
        envelope(
            ok=False,
            error={"code": "cql_no_graph", "message": "No such command 'models'."},
        ),
        returncode=2,
    )

    with pytest.raises(server.ComfyCliError) as ei:
        server.workflow_models("wf.json")

    assert "unavailable" not in str(ei.value)


def test_echoed_path_is_not_mistaken_for_a_missing_verb(patched_run):
    """A path that itself spells the phrase must not trigger the upgrade text."""
    path = "No such command 'models'.json"
    patched_run(
        "",
        returncode=2,
        stderr=f"Usage: comfy workflow models [OPTIONS] WORKFLOW\nError: bad path {path}",
    )

    with pytest.raises(server.ComfyCliError) as ei:
        server.workflow_models(path)

    assert "unavailable" not in str(ei.value)


def test_other_failures_are_relayed(patched_run):
    patched_run(
        envelope(
            ok=False,
            error={"code": "cql_no_graph", "message": "Could not read the node list"},
        ),
        returncode=1,
    )

    with pytest.raises(server.ComfyCliError) as ei:
        server.workflow_models("wf.json")

    assert "unavailable" not in str(ei.value)
    assert ei.value.code == "cql_no_graph"


@pytest.mark.parametrize("bad", ["--help", "-x.json"])
def test_option_like_path_is_refused_before_spawning(patched_run, bad):
    calls = patched_run(envelope(data=REPORT))

    with pytest.raises(server.ComfyCliError):
        server.workflow_models(bad)

    assert calls == []


def test_instructions_route_missing_models_through_the_tool():
    from comfy_mcp import instructions

    flat = " ".join(instructions.INSTRUCTIONS.split())
    assert "`workflow_models`" in flat
    assert 'download_model(**row["download"])' in flat
    assert "re-check live" in flat
