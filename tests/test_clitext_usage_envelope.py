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
    message: str, *, code: str = "usage_error", returncode: int = 2
) -> ComfyCliError:
    return ComfyCliError(
        f"comfy workflow failed [{code}]: {message}", code=code, returncode=returncode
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
