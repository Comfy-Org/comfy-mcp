"""``search_models(source=...)``: public-model search via ``comfy models search --source``."""

from __future__ import annotations

import pytest

from comfy_mcp import server
from comfy_mcp.server import ComfyCliError


@pytest.fixture
def calls(monkeypatch):
    seen: list[tuple] = []

    def fake(*args, **kwargs):
        seen.append(args)
        return {"mode": "external", "rows": []}

    monkeypatch.setattr(server, "_run_comfy", fake)
    return seen


def test_external_builds_argv(calls):
    server.search_models(
        query="pixel art",
        source="external",
        base="sdxl",
        model_type="lora",
        check_access=True,
    )
    assert calls == [
        (
            "models",
            "search",
            "--source",
            "external",
            "--text",
            "pixel art",
            "--base",
            "sdxl",
            "--type",
            "lora",
            "--check-access",
        )
    ]


def test_external_minimal_argv(calls):
    server.search_models(query="anime", source="civitai")
    assert calls == [("models", "search", "--source", "civitai", "--text", "anime")]


def test_installed_default_unchanged(calls):
    server.search_models(query="sdxl")
    assert calls == [("models", "search", "--text", "sdxl")]


@pytest.mark.parametrize(
    "kw", [{"base": "sdxl"}, {"model_type": "lora"}, {"check_access": True}]
)
def test_external_only_args_refused_on_installed(calls, kw):
    with pytest.raises(ComfyCliError, match="only to an external search"):
        server.search_models(query="x", **kw)
    assert calls == []


def test_external_needs_query(calls):
    with pytest.raises(ComfyCliError, match="needs a query"):
        server.search_models(source="hf")
    assert calls == []


def test_unknown_source_refused(calls):
    with pytest.raises(ComfyCliError, match="unknown source"):
        server.search_models(query="x", source="pypi")


def test_dash_leading_base_refused(calls):
    with pytest.raises(ComfyCliError):
        server.search_models(query="x", source="hf", base="--help")
    assert calls == []


def test_old_cli_without_source_gets_upgrade_message(monkeypatch):
    def fake(*args, **kwargs):
        msg = "No such option: --source (Possible options: --host)"
        raise ComfyCliError(
            f"comfy models search failed [usage_error]: {msg}",
            code="usage_error",
            returncode=2,
            envelope_message=msg,
        )

    monkeypatch.setattr(server, "_run_comfy", fake)
    with pytest.raises(
        ComfyCliError, match="no `--source` option. Nothing was searched"
    ):
        server.search_models(query="pixel art", source="civitai")


def test_other_failure_passes_through(monkeypatch):
    def fake(*args, **kwargs):
        raise ComfyCliError("external_search_failed: civitai: timeout")

    monkeypatch.setattr(server, "_run_comfy", fake)
    with pytest.raises(ComfyCliError, match="timeout"):
        server.search_models(query="pixel art", source="civitai")
