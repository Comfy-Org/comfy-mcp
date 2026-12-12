"""``_is_missing_verb_error`` / ``_is_missing_option_error`` on comfy-cli 1.25.0+.

From comfy-cli 1.25.0 a Click usage error arrives as a ``usage_error`` envelope
with exit 2 rather than a bare usage dump. Both shapes are a parser rejection;
an exit-2 envelope with any other code is not.
"""

from __future__ import annotations

import pytest

from comfy_mcp import clitext
from comfy_mcp.errors import ComfyCliError


def _enveloped(
    message: str,
    *,
    code: str | None = "usage_error",
    returncode: int = 2,
    argv: str = "workflow models wf.json",
) -> ComfyCliError:
    # Mirrors server._unwrap_envelope: the rendered text leads with the argv,
    # the envelope's own message rides separately.
    return ComfyCliError(
        f"comfy {argv} failed [{code or 'unknown'}]: {message}",
        code=code,
        returncode=returncode,
        envelope_message=message,
    )


def test_enveloped_missing_verb():
    assert clitext._is_missing_verb_error(
        _enveloped("No such command 'models'."), "models"
    )


def test_enveloped_missing_option():
    exc = _enveloped("No such option: --node (Possible options: --host)")
    assert clitext._is_missing_option_error(exc, "--node")


@pytest.mark.parametrize(
    "exc",
    [
        _enveloped("No such command 'models'.", code="cql_no_graph"),
        _enveloped("No such command 'models'.", returncode=1),
        _enveloped("No such command 'models'.", code=None),
    ],
    ids=["other-code", "not-exit-2", "codeless-envelope"],
)
def test_other_envelopes_are_not_parser_rejections(exc):
    assert not clitext._is_missing_verb_error(exc, "models")


def test_bare_click_dump_still_matches():
    exc = ComfyCliError(
        "Error: No such command 'models'.", no_envelope=True, returncode=2
    )
    assert clitext._is_missing_verb_error(exc, "models")


def test_phrase_forged_across_the_argv_is_not_a_missing_option():
    # A caller value ending in "No such option:" just before a flag the server
    # appends must not read as comfy-cli rejecting that flag.
    exc = _enveloped(
        "Invalid value for '--filename': bad.",
        argv="model download --filename 'x No such option:' --background",
    )
    assert "No such option: --background" in str(exc).replace("'", "")
    assert not clitext._is_missing_option_error(exc, "--background")


def test_phrase_forged_across_the_argv_is_not_a_missing_verb():
    exc = _enveloped(
        "Missing argument 'PATH'.",
        argv="workflow models \"No such command 'models'.\"",
    )
    assert not clitext._is_missing_verb_error(exc, "models")


def test_usage_error_without_envelope_message_does_not_match():
    exc = ComfyCliError(
        "comfy workflow failed [usage_error]: No such command 'models'.",
        code="usage_error",
        returncode=2,
    )
    assert not clitext._is_missing_verb_error(exc, "models")
