"""Tests for the comfy-cli compatibility gate.

comfy-cli is unpinned — it comes from PATH at whatever version — so the whole
contract (envelope shape, flag ordering, error codes) rests on an unversioned
dependency. These lock in the runtime checks that guard it:

1. ``_unwrap_envelope`` refuses an envelope whose declared ``schema`` major
   differs from the ``envelope/N`` this server parses, and passes an envelope
   that declares no schema (backward compatible with older comfy-cli builds).
2. ``server_info`` reports a ``compatibility`` block and, when a
   ``COMFY_CLI_MIN_VERSION`` floor is configured, rejects an older comfy-cli.
"""

from __future__ import annotations

import ast
import inspect
import os
import re
import subprocess
from pathlib import Path

import pytest
from conftest import _FakeRunProc, _raises_at_spawn

from comfy_mcp import server, target

# --- envelope-version assertion (_unwrap_envelope) --------------------------


def test_unwrap_accepts_matching_envelope_major():
    """An ``envelope/1`` schema (the version we speak) unwraps to ``data``."""
    envelope = {
        "schema": "envelope/1",
        "type": "envelope",
        "ok": True,
        "data": {"x": 1},
    }
    assert server._unwrap_envelope(envelope, ("env",), 0, "") == {"x": 1}


def test_unwrap_accepts_schemaless_envelope():
    """An envelope with no ``schema`` is assumed compatible (older comfy-cli)."""
    envelope = {"type": "envelope", "ok": True, "data": {"x": 1}}
    assert server._unwrap_envelope(envelope, ("env",), 0, "") == {"x": 1}


def test_unwrap_rejects_incompatible_envelope_major():
    """A future ``envelope/2`` is a breaking contract change -> refused loudly."""
    envelope = {"schema": "envelope/2", "type": "envelope", "ok": True, "data": {}}
    with pytest.raises(server.ComfyCliError, match="incompatible comfy-cli envelope"):
        server._unwrap_envelope(envelope, ("env",), 0, "")


@pytest.mark.parametrize("schema", ["envelope-v2", "envelope/1-foo", "v2", "envelope/"])
def test_unwrap_rejects_declared_but_unparseable_schema(schema):
    """A declared schema that isn't a bare ``envelope/<N>`` fails closed, not open."""
    envelope = {"schema": schema, "type": "envelope", "ok": True, "data": {"x": 1}}
    with pytest.raises(server.ComfyCliError, match="incompatible comfy-cli envelope"):
        server._unwrap_envelope(envelope, ("env",), 0, "")


def test_unwrap_rejects_incompatible_major_even_on_error_envelope():
    """An incompatible schema is reported as such, not as its (untrusted) error."""
    envelope = {
        "schema": "envelope/2",
        "type": "envelope",
        "ok": False,
        "error": {"code": "whatever", "message": "boom"},
    }
    with pytest.raises(server.ComfyCliError, match="incompatible comfy-cli envelope"):
        server._unwrap_envelope(envelope, ("env",), 0, "")


def test_incompatible_envelope_propagates_through_run_comfy(patched_run):
    """The assertion guards every tool: a bad-schema envelope raises via _run_comfy."""
    # Deliberately NOT conftest's `envelope()` — the whole point is the major
    # this server does not speak, which that builder cannot emit.
    patched_run({"schema": "envelope/99", "type": "envelope", "ok": True})

    with pytest.raises(server.ComfyCliError, match="incompatible comfy-cli envelope"):
        server._run_comfy("env")


# --- version parsing / detection --------------------------------------------


@pytest.mark.parametrize(
    "text,expected",
    [
        ("comfy-cli 1.13.0", (1, 13, 0)),
        ("comfy version 1.5", (1, 5, 0)),
        ("v2.0.3\n", (2, 0, 3)),
        ("no version here", None),
    ],
)
def test_parse_version(text, expected):
    assert server._parse_version(text) == expected


def test_detect_version_none_when_binary_missing(monkeypatch):
    monkeypatch.setattr(server.shutil, "which", lambda _: None)
    assert server._detect_comfy_cli_version() is None


def test_detect_version_parses_cli_output(monkeypatch):
    monkeypatch.setattr(server.shutil, "which", lambda _: "/fake/comfy")

    def fake(cmd, capture_output, text, errors, timeout, check, cwd=None):
        assert cmd == [server.COMFY_BIN, "--version"]
        return subprocess.CompletedProcess(
            cmd, 0, stdout="comfy-cli, 1.13.0\n", stderr=""
        )

    monkeypatch.setattr(server.subprocess, "run", fake)
    assert server._detect_comfy_cli_version() == "1.13.0"


def test_detect_version_ignores_stderr_and_nonzero_exit(monkeypatch):
    """Only stdout on a clean exit is trusted; a stderr number / bad exit -> None."""
    monkeypatch.setattr(server.shutil, "which", lambda _: "/fake/comfy")

    def fake(cmd, capture_output, text, errors, timeout, check, cwd=None):
        # Non-zero exit, and a misleading dotted number only on stderr.
        return subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr="Python 3.11.7 error\n"
        )

    monkeypatch.setattr(server.subprocess, "run", fake)
    assert server._detect_comfy_cli_version() is None


def test_detect_version_none_on_subprocess_error(monkeypatch):
    monkeypatch.setattr(server.shutil, "which", lambda _: "/fake/comfy")

    def boom(*a, **k):
        raise OSError("cannot exec")

    monkeypatch.setattr(server.subprocess, "run", boom)
    assert server._detect_comfy_cli_version() is None


# --- version floor (_check_comfy_cli_version) -------------------------------


def test_check_reports_version_without_floor(monkeypatch):
    """No floor configured: report the version, no warning, never raise."""
    monkeypatch.setattr(server, "MIN_COMFY_CLI_VERSION", None)
    monkeypatch.setattr(server, "_detect_comfy_cli_version", lambda: "1.13.0")

    report = server._check_comfy_cli_version()

    assert report["comfy_cli_version"] == "1.13.0"
    assert report["min_comfy_cli_version"] is None
    assert report["envelope_schema_major"] == server.ENVELOPE_SCHEMA_MAJOR
    assert report["warnings"] == []


def test_check_warns_when_version_unknown_and_no_floor(monkeypatch):
    monkeypatch.setattr(server, "MIN_COMFY_CLI_VERSION", None)
    monkeypatch.setattr(server, "_detect_comfy_cli_version", lambda: None)

    report = server._check_comfy_cli_version()

    assert report["comfy_cli_version"] is None
    assert report["warnings"]  # a non-empty warning about the unknown version


def test_check_passes_when_version_meets_floor(monkeypatch):
    monkeypatch.setattr(server, "MIN_COMFY_CLI_VERSION", "1.5.0")
    monkeypatch.setattr(server, "_detect_comfy_cli_version", lambda: "1.13.0")

    report = server._check_comfy_cli_version()

    assert report["min_comfy_cli_version"] == "1.5.0"
    assert report["warnings"] == []


def test_check_raises_when_version_below_floor(monkeypatch):
    monkeypatch.setattr(server, "MIN_COMFY_CLI_VERSION", "1.10.0")
    monkeypatch.setattr(server, "_detect_comfy_cli_version", lambda: "1.5.0")

    with pytest.raises(server.ComfyCliError, match="older than the required minimum"):
        server._check_comfy_cli_version()


@pytest.mark.parametrize("bad_floor", ["2", "latest", "v-next"])
def test_check_warns_when_floor_is_unparseable(monkeypatch, bad_floor):
    """A misconfigured floor must not silently no-op: warn instead of failing open."""
    monkeypatch.setattr(server, "MIN_COMFY_CLI_VERSION", bad_floor)
    monkeypatch.setattr(server, "_detect_comfy_cli_version", lambda: "1.13.0")

    report = server._check_comfy_cli_version()

    assert report["warnings"]  # warns the floor was unparseable / not enforced
    assert any("not a parseable" in w for w in report["warnings"])


def test_check_warns_but_does_not_raise_when_floor_set_and_version_unknown(monkeypatch):
    """An undetectable version never hard-fails, even with a floor configured."""
    monkeypatch.setattr(server, "MIN_COMFY_CLI_VERSION", "1.10.0")
    monkeypatch.setattr(server, "_detect_comfy_cli_version", lambda: None)

    report = server._check_comfy_cli_version()

    assert report["comfy_cli_version"] is None
    assert report["warnings"]  # warns that the floor could not be verified


# --- server_info integration ------------------------------------------------


@pytest.fixture
def patched_env(monkeypatch, patched_run):
    """Patch comfy-cli so ``server_info`` sees a given ``comfy env`` envelope."""

    def setup(payload: dict, version: str | None = "1.13.0") -> list[dict]:
        calls = patched_run(payload)
        monkeypatch.setattr(server, "_detect_comfy_cli_version", lambda: version)
        return calls

    return setup


def test_server_info_attaches_compatibility_block(patched_env, monkeypatch):
    monkeypatch.setattr(server, "MIN_COMFY_CLI_VERSION", None)
    calls = patched_env(
        {
            "schema": "envelope/1",
            "type": "envelope",
            "ok": True,
            "data": {"running": True, "url": "http://127.0.0.1:8188"},
        }
    )

    result = server.server_info()

    assert result["running"] is True  # original comfy env data preserved
    compat = result["compatibility"]
    assert compat["comfy_cli_version"] == "1.13.0"
    assert compat["envelope_schema"] == "envelope/1"
    assert compat["envelope_schema_major"] == server.ENVELOPE_SCHEMA_MAJOR
    assert calls[0]["cmd"][4:] == ["env"]  # still `comfy env`


def test_server_info_raises_on_incompatible_envelope(patched_env, monkeypatch):
    monkeypatch.setattr(server, "MIN_COMFY_CLI_VERSION", None)
    patched_env({"schema": "envelope/2", "type": "envelope", "ok": True, "data": {}})

    with pytest.raises(server.ComfyCliError, match="incompatible comfy-cli envelope"):
        server.server_info()


def test_server_info_raises_on_version_below_floor(patched_env, monkeypatch):
    monkeypatch.setattr(server, "MIN_COMFY_CLI_VERSION", "2.0.0")
    patched_env(
        {
            "schema": "envelope/1",
            "type": "envelope",
            "ok": True,
            "data": {"running": False},
        },
        version="1.13.0",
    )

    with pytest.raises(server.ComfyCliError, match="older than the required minimum"):
        server.server_info()


def test_server_info_rejects_a_stray_non_envelope_json(patched_env, monkeypatch):
    """An incidental non-envelope JSON line from `comfy env` is not server info.

    `_run_comfy_raw` hands back `_last_json_object`'s answer, which falls back to
    ANY JSON object on stdout. `server_info` must apply the same `type==envelope`
    contract `_run_comfy` does — otherwise a diagnostic line that happens to
    carry `ok: true` would be reported as a valid environment report, and the
    no-envelope diagnostics (both stream tails) would never be shown.
    """
    monkeypatch.setattr(server, "MIN_COMFY_CLI_VERSION", None)
    patched_env({"ok": True, "data": {"running": True}})

    with pytest.raises(server.ComfyCliError) as excinfo:
        server.server_info()

    msg = str(excinfo.value)
    assert "returned no JSON" in msg
    assert "stdout: " in msg  # the raw line is surfaced, not swallowed


def test_server_info_wraps_non_dict_env_data(patched_env, monkeypatch):
    """If `comfy env` ever returns non-dict data, it is still returned with compat."""
    monkeypatch.setattr(server, "MIN_COMFY_CLI_VERSION", None)
    patched_env({"schema": "envelope/1", "type": "envelope", "ok": True, "data": "raw"})

    result = server.server_info()

    assert result["env"] == "raw"
    assert result["compatibility"]["envelope_schema"] == "envelope/1"


# --- server_info freshness block (`comfy outdated`) --------------------------


_ENV_ENVELOPE = {
    "schema": "envelope/1",
    "type": "envelope",
    "ok": True,
    "data": {"running": True, "url": "http://127.0.0.1:8188"},
}

_OUTDATED_DATA = {
    "core": {
        "installed": "v0.3.40",
        "commit": "abc1234",
        "latest": "v0.3.41",
        "outdated": True,
    },
    "packs": [
        {
            "name": "comfyui-seedream",
            "source": "registry",
            "installed": "1.0.0",
            "latest": "1.2.0",
            "outdated": True,
        }
    ],
    "checked_at": "2026-07-22T00:00:00Z",
}


@pytest.fixture
def patched_env_then_outdated(monkeypatch):
    """Patch comfy-cli so ``server_info``'s two runs each see their own reply.

    ``server_info`` shells out twice — ``comfy env`` then ``comfy outdated`` —
    so unlike ``patched_env`` (same envelope every call) this queues ONE reply
    per call: each entry is a result-shaping tuple ``(returncode, stdout,
    stderr)`` or an exception instance to raise.

    Sequenced replies are the carve-out AGENTS.md allows for a local stub, but
    it still mirrors the shared fake's spawn signature and reuses its
    :class:`_FakeRunProc`, so a change to how ``server`` shells out breaks here
    loudly rather than drifting.
    """

    def setup(replies: list) -> list[dict]:
        calls: list[dict] = []

        def fake(
            cmd, stdout, stderr, stdin, text, encoding, env, start_new_session, cwd
        ):
            record = {"cmd": cmd, "timeout": None, "cwd": cwd}
            calls.append(record)
            reply = replies[len(calls) - 1]
            failed = isinstance(reply, BaseException)
            if failed and _raises_at_spawn(reply):
                raise reply
            returncode, out, err = (None, None, None) if failed else reply
            return _FakeRunProc(
                cmd,
                record,
                stdout=out,
                stderr=err,
                returncode=returncode,
                raises=reply if failed else None,
            )

        monkeypatch.setattr(server.shutil, "which", lambda _: "/fake/comfy")
        monkeypatch.setattr(server.subprocess, "Popen", fake)
        monkeypatch.setattr(server, "_detect_comfy_cli_version", lambda: "1.13.0")
        monkeypatch.setattr(server, "MIN_COMFY_CLI_VERSION", None)
        return calls

    return setup


def test_server_info_attaches_freshness_block(patched_env_then_outdated):
    """The `comfy outdated` payload passes through as the `freshness` key."""
    import json

    outdated_envelope = {
        "schema": "envelope/1",
        "type": "envelope",
        "ok": True,
        "data": _OUTDATED_DATA,
    }
    calls = patched_env_then_outdated(
        [(0, json.dumps(_ENV_ENVELOPE), ""), (0, json.dumps(outdated_envelope), "")]
    )

    result = server.server_info()

    assert result["running"] is True  # comfy env data preserved
    assert result["freshness"] == _OUTDATED_DATA  # verbatim passthrough
    assert result["freshness"]["core"]["outdated"] is True
    # Second spawn is `comfy --json --where local outdated` with the 15s budget.
    assert calls[1]["cmd"][4:] == ["outdated"]
    assert calls[1]["timeout"] == 15.0


def test_server_info_freshness_degrades_on_missing_verb(patched_env_then_outdated):
    """A comfy-cli without `outdated` -> the purpose-built `unsupported` degrade.

    `comfy outdated` ships in comfy-cli 1.13.0, below this server's floor, so
    a compliant install answers the probe and this is now the RARE path — it
    survives because the version guard fails OPEN, letting an install with an
    unparseable `--version` (a source build, a fork) reach here below the floor.
    It must still read as a capability gap rather than a failure of this server:
    no raw Click/Typer usage dump, no "returned no JSON" wrapper text, and a
    machine-readable `unsupported` flag so a client can branch without
    string-matching.
    """
    import json

    patched_env_then_outdated(
        [
            (0, json.dumps(_ENV_ENVELOPE), ""),
            (2, "", "Usage: comfy [OPTIONS] COMMAND\nNo such command 'outdated'."),
        ]
    )

    result = server.server_info()

    assert result["running"] is True  # env data intact — the probe never breaks it
    assert "compatibility" in result
    assert result["freshness"]["unsupported"] is True
    assert "freshness unavailable" in result["freshness"]["error"]
    # The raw wrapper/CLI text no longer leaks through.
    assert "returned no JSON" not in result["freshness"]["error"]
    assert "No such command" not in result["freshness"]["error"]
    assert "Usage: comfy" not in result["freshness"]["error"]


def test_server_info_freshness_missing_verb_match_is_case_insensitive(
    patched_env_then_outdated,
):
    """`Error: no such command 'outdated'` (lowercase) also degrades cleanly."""
    import json

    patched_env_then_outdated(
        [
            (0, json.dumps(_ENV_ENVELOPE), ""),
            (2, "", "Error: no such command 'outdated'"),
        ]
    )

    result = server.server_info()

    assert result["freshness"]["unsupported"] is True
    assert "freshness unavailable" in result["freshness"]["error"]


def test_server_info_freshness_missing_verb_survives_panel_wrapping(
    patched_env_then_outdated,
):
    """A rich panel that wraps the phrase mid-line still degrades cleanly.

    Typer renders errors inside a bordered rich panel and wraps at the terminal
    width, so `No such command` and `'outdated'` can land on separate lines with
    box-drawing glyphs between them. Matching a literal one-line phrase would
    miss this and leak the raw usage dump — the exact outcome this degrade
    exists to prevent.
    """
    import json

    wrapped_panel = (
        "╭─ Error ─────────────────────────╮\n"
        "│ No such command\n"
        "│ 'outdated'.                     │\n"
        "╰─────────────────────────────────╯"
    )
    patched_env_then_outdated(
        [(0, json.dumps(_ENV_ENVELOPE), ""), (2, "", wrapped_panel)]
    )

    result = server.server_info()

    assert result["freshness"]["unsupported"] is True
    assert "freshness unavailable" in result["freshness"]["error"]


def test_server_info_freshness_relayed_phrase_is_not_unsupported(
    patched_env_then_outdated,
):
    """A REAL failure relaying "no such command" keeps its raw diagnostic.

    A comfy-cli that HAS the verb can fail with an error envelope whose message
    quotes a nested tool's own "no such command" (a git/pip call, a custom-node
    pack's install script, a relayed registry response). Classifying that as
    `unsupported` would tell the agent to skip staleness advice and reassure the
    user that nothing is broken — masking a genuine failure. The presence of an
    envelope at all proves the verb ran, so it must pass through.
    """
    import json

    error_envelope = {
        "schema": "envelope/1",
        "type": "envelope",
        "ok": False,
        "error": {
            "code": "pack_probe_failed",
            "message": "git: 'no such command' while probing pack 'outdated-notifier'",
        },
    }
    patched_env_then_outdated(
        [(0, json.dumps(_ENV_ENVELOPE), ""), (1, json.dumps(error_envelope), "")]
    )

    result = server.server_info()

    assert "unsupported" not in result["freshness"]
    assert "pack_probe_failed" in result["freshness"]["error"]
    assert "freshness unavailable" not in result["freshness"]["error"]


def test_server_info_freshness_envelope_at_exit_two_is_not_unsupported(
    patched_env_then_outdated,
):
    """An error envelope at Click's usage-error status still proves the verb ran.

    Pins the `no_envelope` half of the gate INDEPENDENTLY of the exit code:
    every other envelope-present negative here exits 1, so the exit-code check
    alone would reject them and the provenance condition would go untested. A
    comfy-cli that HAS `outdated` can reject one of its options and report that
    structurally at exit 2 — only the absence of an envelope means the parser
    never dispatched.
    """
    import json

    error_envelope = {
        "schema": "envelope/1",
        "type": "envelope",
        "ok": False,
        "error": {
            "code": "bad_option",
            "message": "No such command 'outdated' handler registered for --json",
        },
    }
    patched_env_then_outdated(
        [(0, json.dumps(_ENV_ENVELOPE), ""), (2, json.dumps(error_envelope), "")]
    )

    result = server.server_info()

    assert "unsupported" not in result["freshness"]
    assert "bad_option" in result["freshness"]["error"]


def test_server_info_freshness_dotted_command_is_not_unsupported(
    patched_env_then_outdated,
):
    """`No such command 'outdated.foo'` is a different command, not our verb.

    The lookahead must reject every character a command name can continue with,
    not just word characters and the hyphen — a `.` would otherwise let the
    `outdated` prefix match and discard a real diagnostic.
    """
    import json

    patched_env_then_outdated(
        [
            (0, json.dumps(_ENV_ENVELOPE), ""),
            (2, "", "Error: No such command 'outdated.foo'."),
        ]
    )

    result = server.server_info()

    assert "unsupported" not in result["freshness"]
    assert "outdated.foo" in result["freshness"]["error"]


def test_server_info_freshness_midrun_crash_is_not_unsupported(
    patched_env_then_outdated,
):
    """A crash in a verb comfy-cli DID accept keeps its raw diagnostic.

    Emitting no envelope only proves comfy-cli died before it could report
    structurally — a recognized verb can do that too by crashing mid-run. Click
    exits 2 only when its parser rejected the command line before dispatch, so a
    no-envelope failure at any other status is a real failure, even when its
    output happens to quote the missing-verb phrase.
    """
    import json

    patched_env_then_outdated(
        [
            (0, json.dumps(_ENV_ENVELOPE), ""),
            (1, "", "Traceback...\nRuntimeError: No such command 'outdated' in hook"),
        ]
    )

    result = server.server_info()

    assert "unsupported" not in result["freshness"]
    assert "Traceback" in result["freshness"]["error"]
    assert "freshness unavailable" not in result["freshness"]["error"]


def test_server_info_freshness_missing_verb_survives_colon_sgr(
    patched_env_then_outdated,
):
    """Colon-separated SGR (`\\x1b[38:5:130m`) is stripped like any other CSI.

    ECMA-48 allows `:<=>` in CSI parameter bytes, and terminals do emit the
    colon form for true-colour. A parameter class of only `[0-9;]` would leave
    those bytes in place, defeating the match and leaking the raw usage dump.
    """
    import json

    coloured = (
        "\x1b[38:5:130mError\x1b[0m: No such \x1b[38:2:255:0:0mcommand\x1b[0m "
        "'outdated'."
    )
    patched_env_then_outdated([(0, json.dumps(_ENV_ENVELOPE), ""), (2, "", coloured)])

    result = server.server_info()

    assert result["freshness"]["unsupported"] is True
    assert "freshness unavailable" in result["freshness"]["error"]


def test_server_info_freshness_missing_verb_on_stdout(patched_env_then_outdated):
    """The usage error degrades cleanly whichever stream Click wrote it to.

    `_unwrap_envelope` renders both streams because comfy-cli splits its
    diagnostics unpredictably — a Typer/click usage error can land on stdout
    rather than stderr. The missing-verb classifier reads the raised message, so
    it must not care which half carried the text.
    """
    import json

    patched_env_then_outdated(
        [
            (0, json.dumps(_ENV_ENVELOPE), ""),
            (2, "Usage: comfy [OPTIONS] COMMAND\nNo such command 'outdated'.", ""),
        ]
    )

    result = server.server_info()

    assert result["freshness"]["unsupported"] is True
    assert "freshness unavailable" in result["freshness"]["error"]


def test_server_info_freshness_codeless_envelope_is_not_unsupported(
    patched_env_then_outdated,
):
    """An error envelope that OMITS `error.code` still proves the verb ran.

    A null `code` is not evidence of a missing verb — `_unwrap_envelope` leaves
    it `None` whenever an otherwise well-formed error envelope has no `code`
    field. Gating on `code is None` would misread this genuine failure as the
    benign capability gap; `no_envelope` is the signal that actually holds.
    """
    import json

    codeless_envelope = {
        "schema": "envelope/1",
        "type": "envelope",
        "ok": False,
        "error": {"message": "No such command 'outdated' in the pack's hook script"},
    }
    patched_env_then_outdated(
        [(0, json.dumps(_ENV_ENVELOPE), ""), (1, json.dumps(codeless_envelope), "")]
    )

    result = server.server_info()

    assert "unsupported" not in result["freshness"]
    assert "hook script" in result["freshness"]["error"]
    assert "freshness unavailable" not in result["freshness"]["error"]


def test_server_info_freshness_hyphenated_command_is_not_unsupported(
    patched_env_then_outdated,
):
    """`No such command 'outdated-notifier'` is a DIFFERENT command, not our verb.

    A trailing `\\b` would treat the hyphen as a word boundary and match the
    `outdated` prefix, discarding a real diagnostic about some other command.
    """
    import json

    patched_env_then_outdated(
        [
            (0, json.dumps(_ENV_ENVELOPE), ""),
            (2, "", "Error: No such command 'outdated-notifier'."),
        ]
    )

    result = server.server_info()

    assert "unsupported" not in result["freshness"]
    assert "outdated-notifier" in result["freshness"]["error"]


def test_server_info_freshness_missing_verb_survives_ansi_colour(
    patched_env_then_outdated,
):
    """Colourized rich output still degrades cleanly.

    Rich styles its error panel with ANSI escapes, whose bytes include word
    characters (digits, `m`). Left in place they land between the matched words
    and defeat the pattern, leaking the raw usage dump.
    """
    import json

    coloured = (
        "\x1b[31mError\x1b[0m: \x1b[1mNo such\x1b[0m \x1b[1mcommand\x1b[0m "
        "\x1b[33m'outdated'\x1b[0m."
    )
    patched_env_then_outdated([(0, json.dumps(_ENV_ENVELOPE), ""), (2, "", coloured)])

    result = server.server_info()

    assert result["freshness"]["unsupported"] is True
    assert "freshness unavailable" in result["freshness"]["error"]


def test_server_info_freshness_unknown_other_verb_is_not_unsupported(
    patched_env_then_outdated,
):
    """ "No such command" naming a DIFFERENT verb is not our capability gap."""
    import json

    patched_env_then_outdated(
        [
            (0, json.dumps(_ENV_ENVELOPE), ""),
            (2, "", "Error: No such command 'git-lfs'."),
        ]
    )

    result = server.server_info()

    assert "unsupported" not in result["freshness"]
    assert "git-lfs" in result["freshness"]["error"]


def test_server_info_freshness_passes_through_other_errors(patched_env_then_outdated):
    """A NON-missing-verb spawn failure keeps the raw reason and no `unsupported`.

    The special case above is deliberately narrow: for a network failure the raw
    reason IS the diagnostic, so it must still reach the caller verbatim.
    """
    import json

    patched_env_then_outdated(
        [
            (0, json.dumps(_ENV_ENVELOPE), ""),
            (1, "", "network unreachable"),
        ]
    )

    result = server.server_info()

    assert result["running"] is True
    assert set(result["freshness"]) == {"error"}  # no `unsupported` key
    assert "unsupported" not in result["freshness"]
    assert "network unreachable" in result["freshness"]["error"]
    assert "freshness unavailable" not in result["freshness"]["error"]


def test_server_info_freshness_degrades_on_error_envelope(patched_env_then_outdated):
    """A structured `comfy outdated` failure (e.g. network) -> freshness.error."""
    import json

    error_envelope = {
        "schema": "envelope/1",
        "type": "envelope",
        "ok": False,
        "error": {"code": "network_error", "message": "registry lookup failed"},
    }
    patched_env_then_outdated(
        [(0, json.dumps(_ENV_ENVELOPE), ""), (1, json.dumps(error_envelope), "")]
    )

    result = server.server_info()

    assert result["running"] is True
    assert "registry lookup failed" in result["freshness"]["error"]


def test_server_info_freshness_degrades_on_timeout(patched_env_then_outdated):
    """A hung `comfy outdated` -> freshness.error, not a server_info timeout raise."""
    import json

    patched_env_then_outdated(
        [
            (0, json.dumps(_ENV_ENVELOPE), ""),
            subprocess.TimeoutExpired(cmd=["comfy", "outdated"], timeout=15.0),
        ]
    )

    result = server.server_info()

    assert result["running"] is True
    assert "timed out" in result["freshness"]["error"]


def test_server_info_freshness_degrades_on_decode_error(patched_env_then_outdated):
    """Non-UTF-8 bytes from `comfy outdated` -> freshness.error, not a raise.

    `_run_comfy_raw` decodes the child's stdout with strict `encoding="utf-8"`
    (no `errors="replace"`), so a pack name/path with non-UTF-8 bytes in the
    user's live custom-node install can make `subprocess.run` itself raise
    `UnicodeDecodeError` — a `ValueError` subclass, not `OSError`/`ComfyCliError`.
    """
    import json

    patched_env_then_outdated(
        [
            (0, json.dumps(_ENV_ENVELOPE), ""),
            UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
        ]
    )

    result = server.server_info()

    assert result["running"] is True  # env data intact — the probe never breaks it
    assert set(result["freshness"]) == {"error"}
    assert "invalid start byte" in result["freshness"]["error"]


def test_server_info_docstring_teaches_freshness_and_update_commands():
    """The tool docstring documents `freshness` + the exact update commands."""
    doc = server.server_info.__doc__ or ""
    assert "freshness" in doc
    assert "comfy update comfy" in doc
    assert "comfy node update" in doc


# --- floor-vs-prose consistency (the desync that outlives a floor raise) -----

# Matches a capability claim that hedges a version: "requires a comfy-cli NEWER
# than 1.13.0", "the verb landed after comfy-cli 1.13.0", "landed in comfy-cli
# after 1.13.0", "ships in releases after 1.13.0". The captured version is what
# the prose says you need to be ABOVE, so it is a bug whenever it is at or below
# the floor.
#
# The `comfy-cli` prefix stays OPTIONAL because the live offenders mostly omit it
# ("the verb ships in releases after 1.14.0" named no product at all). The cost
# of that reach is a false positive on a hedge about some OTHER component's
# version — ComfyUI's own, which `switch_comfyui_version` discusses in 0.x
# numbers that trivially sort below the 1.14.0 floor — so `lead` captures the
# sentence fragment in front of the hedge and `_hedged_versions` drops a match
# whose subject is ComfyUI rather than comfy-cli. A spurious failure here blocks
# unrelated PRs, so the guard has to be able to tell the two apart.
# The `landed ... after` arm allows a bounded clause between the verb and
# "after", because every live offender put one there: "landed on `comfy models`
# only after comfy-cli v1.26.0" and "landed on ``comfy\n models`` (#876) after
# v1.26.0" both sailed past an adjacency-only pattern while reading, to a
# caller, exactly like the hedges it did catch. The clause is capped and stops
# at a sentence end, so it cannot reach across two separate claims.
# Every arm is anchored on a word boundary. Without one the verbs match inside a
# longer word — `ships?` fires on "airships", `after` on "thereafter" — and this
# guard's failure mode is a RED CI on an unrelated PR whose prose happened to
# contain one. A hedge is a phrase, so requiring whole words costs nothing: the
# three live offenders this was written for all read "newer than", "landed ...
# after" and "releases after" as words.
# The boundary has to sit on BOTH ends of the verb. A leading `\b` alone still
# matched "shipments after 1.13.0", because `ships?` consumed "ship" and the
# bounded clause then swallowed "ments " on its way to `after` — so the arm
# closes with `\b` too. Words that merely CONTAIN a verb ("ownership",
# "relationship") never needed the trailing one; words that START with it do.
_HEDGE_RE = re.compile(
    r"(?P<lead>[^.\n]{0,80}?)"
    r"(?:\bnewer than"
    r"|\b(?:landed|shipped|ships?)\b[^.]{0,60}?(?:releases\s+)?\bafter"
    r"|\breleases after)"
    r"\s+(?:comfy-cli\s+)?v?(?P<major>\d+)\.(?P<minor>\d+)(?:\.(?P<patch>\d+))?",
    re.IGNORECASE,
)

# A hint that interpolated the floor would render this phrase; it must not appear.
_MIN_STR_INTERPOLATION_LEAKED = f"NEWER than {server._MIN_COMFY_CLI_STR}"


def _hedged_versions(text: str) -> list[tuple[int, int, int]]:
    """Every version a "you need something newer than this" phrase names."""
    found = []
    for match in _HEDGE_RE.finditer(text):
        subject = f"{match.group('lead')}{match.group(0)}".lower()
        # "a ComfyUI newer than 0.24.0" is a claim about the app, not the CLI.
        if "comfyui" in subject and "comfy-cli" not in subject:
            continue
        found.append(
            (
                int(match.group("major")),
                int(match.group("minor")),
                int(match.group("patch") or 0),
            )
        )
    return found


def _rendered_strings(source: str) -> list[str]:
    """Every string literal in ``source`` as PYTHON will build it at runtime.

    The raw-source scan below cannot see the shape that actually shipped the bug
    this guard exists for. A degrade message is written as several adjacent
    literals — implicit concatenation — with the floor interpolated:

        "... (the verb ships in releases "
        f"after {_MIN_COMFY_CLI_STR}). Nothing else is affected. "

    In the source text there are no digits after "releases after" (just a brace),
    and the phrase is split across a ``" \\n f"`` seam that no ``\\s+`` can
    bridge — so the regex is structurally blind to it while the caller reads
    "ships in releases after 1.14.0". Parsing instead of grepping fixes both at
    once: the parser joins implicit concatenation for us, and a
    ``{_MIN_COMFY_CLI_STR}`` placeholder is resolved to the floor it renders as.
    Any other interpolation becomes ``{…}``, which no version pattern matches —
    this guard only claims to catch the floor leaking into a hedge.
    """

    def render(node: ast.AST) -> str:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.JoinedStr):
            return "".join(render(part) for part in node.values)
        if isinstance(node, ast.FormattedValue):
            expr = node.value
            if isinstance(expr, ast.Name) and expr.id == "_MIN_COMFY_CLI_STR":
                return server._MIN_COMFY_CLI_STR
            return "{…}"
        return "{…}"

    return [
        render(node)
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.JoinedStr)
        or (isinstance(node, ast.Constant) and isinstance(node.value, str))
    ]


def test_the_hedge_detector_actually_detects():
    """Self-test: a clean sweep below must mean "clean", not "regex rotted"."""
    assert _hedged_versions("requires a comfy-cli NEWER than 1.13.0") == [(1, 13, 0)]
    assert _hedged_versions("the verb landed after comfy-cli 1.13.0") == [(1, 13, 0)]
    assert _hedged_versions("landed in comfy-cli after 1.13.0") == [(1, 13, 0)]
    assert _hedged_versions("ships in releases after 1.9") == [(1, 9, 0)]
    assert _hedged_versions("the TTL shipped in v1.14.0") == []
    # A hedge about ComfyUI's own version is not a comfy-cli claim, and its 0.x
    # numbering would otherwise sort below the floor and fail CI for nothing.
    assert _hedged_versions("pin a ComfyUI newer than 0.24.0") == []
    assert _hedged_versions("needs comfy-cli newer than 1.13.0 to drive ComfyUI") == [
        (1, 13, 0)
    ]
    # The two live offenders the adjacency-only pattern could not see: a clause
    # sits between the verb and "after". Both read, to a caller, exactly like
    # the hedges above.
    assert _hedged_versions(
        "The `--host` options landed on `comfy models` only after comfy-cli v1.26.0"
    ) == [(1, 26, 0)]
    assert _hedged_versions(
        "the options landed on ``comfy models`` (comfy-cli#876) after v1.26.0"
    ) == [(1, 26, 0)]
    # The clause stops at a sentence end, so one claim's verb cannot reach the
    # next claim's version and report a hedge nobody wrote.
    assert _hedged_versions("the verb shipped in 1.17.0. Upgrade after v1.26.0") == []
    # Whole words only. A verb matched inside a longer word turns this guard
    # into a red CI on prose that hedges nothing, which is the one failure mode
    # a lint like this cannot afford -- the next author's fix is to delete it.
    assert _hedged_versions("the airships after 1.13.0 were decommissioned") == []
    assert _hedged_versions("the verb landed thereafter v1.13.0") == []
    assert _hedged_versions("preleases after 1.13.0 are unsupported") == []
    # A trailing boundary too: the verb must not be the head of a longer word,
    # which a leading `\b` alone permitted.
    assert _hedged_versions("shipments after 1.13.0 are unsupported") == []
    assert _hedged_versions("shipping after v1.13.0 is unaffected") == []
    # ... while the real phrases still fire, mid-sentence and capitalised.
    assert _hedged_versions("it landed, finally, after comfy-cli 1.13.0") == [
        (1, 13, 0)
    ]
    assert _hedged_versions("Releases after 1.13.0 carry it") == [(1, 13, 0)]


def test_the_rendered_string_reader_sees_through_concat_and_interpolation():
    """Self-test for the renderer: the blind spot must actually be covered.

    Both halves matter. Joining without resolving leaves a brace where the
    version goes; resolving without joining leaves the phrase split at the seam.
    Only doing both reproduces what the caller reads.
    """
    source = (
        'x = ("the verb ships in releases "\n'
        '     f"after {_MIN_COMFY_CLI_STR}). Nothing else is affected.")\n'
    )
    rendered = _rendered_strings(source)
    joined = [s for s in rendered if "releases after" in s]
    assert joined, f"implicit concatenation not joined: {rendered}"
    assert _hedged_versions(joined[0]) == [server._MIN_COMFY_CLI]
    # Any other interpolation stays opaque rather than being guessed at.
    assert "{…}" in "".join(_rendered_strings('y = f"ships after {some_other_var}"'))


def test_no_capability_claim_hedges_a_comfy_cli_version_at_all():
    """No prose here may say "you need a comfy-cli newer than X". Name the release.

    This started as a FLOOR-relative guard: a hedge was an offender only when X
    was at or below `_MIN_COMFY_CLI`, on the reasoning that the floor already
    guaranteed it. That caught the staleness a floor RAISE creates and missed
    the larger half of the class, which needs no floor move at all.

    A hedge names the newest release that does NOT have the capability, so it is
    only ever honest while no release has it — and upstream, not this repo,
    decides when that stops being true. Three lived examples, all true the day
    they were written:

    * "`--runnable` landed after 1.26.0" was the only thing sayable while the
      flag was unreleased. comfy-cli 1.27.0 shipped it on 2026-11-18 and the
      sentence became a riddle: the degrade told a 1.27.0 user to
      `pip install -U comfy-cli` when they already had the flag, and told a
      1.20.0 user to upgrade without saying how far.
    * "`--host` on `comfy models` ships in a comfy-cli newer than v1.26.0" went
      the same way on the same release.
    * "token search works on a comfy-cli newer than v1.15.0" was never wrong,
      but it makes the reader derive 1.16.0 from a number that is not it.

    So the rule is now absolute, and that is also what makes it cheap to obey:
    a floor has a release number, and `_MIN_WATCH_COMFY_CLI_STR`,
    `_MIN_BILLING_COMFY_CLI_STR`, `_MIN_SLOT_FILTER_COMFY_CLI_STR`,
    `_MIN_RUNNABLE_COMFY_CLI_STR` and `_MIN_MODELS_HOST_COMFY_CLI_STR` are
    where the per-verb ones live. Spell it out or interpolate one of those —
    never `_MIN_COMFY_CLI_STR`, which is the server-wide floor and re-creates
    the vacuous-claim bug this test was originally written for.

    Three surfaces, because the offenders were spread across all three and a
    sweep of one file reported clean while two others carried the same sentence.
    `server.py` gets both a RAW pass (comments and docstrings, which the parser
    does not reassemble) and a RENDERED pass (`_rendered_strings`, for a degrade
    message built from adjacent literals with a constant interpolated, which the
    raw pass is structurally blind to). `target.py` and `README.md` are prose
    only, so the raw pass is the whole check there. The README is located from
    this file rather than from the package, the way `test_failure_log` and
    `test_address_env_docs` already do it, so an editable install cannot point
    the sweep at a directory with no README and pass by reading nothing.
    """
    surfaces: list[tuple[str, str]] = []
    for module in (server, target):
        source = Path(module.__file__).read_text(encoding="utf-8")
        surfaces.append((Path(module.__file__).name, source))
    readme = Path(__file__).resolve().parent.parent / "README.md"
    assert readme.is_file(), f"README.md not beside the test suite: {readme}"
    surfaces.append(("README.md", readme.read_text(encoding="utf-8")))

    offenders: list[str] = []
    for name, source in surfaces:
        hedged = list(_hedged_versions(source))
        if name.endswith(".py"):
            for rendered in _rendered_strings(source):
                hedged.extend(_hedged_versions(rendered))
        offenders.extend(f"{name}: {'.'.join(map(str, v))}" for v in hedged)

    assert offenders == [], (
        f"{len(offenders)} capability claim(s) hedge a comfy-cli version "
        f"({', '.join(offenders)}). A hedge names the release that does NOT "
        "have the capability, so it expires the moment upstream ships one that "
        "does — and nothing here notices. Name the release that carries it, or "
        "interpolate the per-verb floor constant for it."
    )


def test_the_spelled_out_upgrade_hints_name_a_release_the_floor_guarantees():
    """The two hand-written upgrade hints must not outlive the floor either.

    `_RESOURCE_VERB_UPGRADE_HINT` and `_LOG_PORT_UPGRADE_HINT` deliberately spell
    their version out instead of interpolating `_MIN_COMFY_CLI_STR`, because that
    constant is the floor and these sentences are about the release a verb landed
    in. That is correct, and it is also exactly why they cannot be reflowed
    automatically when the floor moves — so pin them here. Both name 1.14.0,
    which the floor covers, so the message reads as "this build is not a
    published release" rather than "upgrade to what you already run".
    """
    for hint in (server._RESOURCE_VERB_UPGRADE_HINT, server._LOG_PORT_UPGRADE_HINT):
        assert "1.14.0" in hint
        assert _MIN_STR_INTERPOLATION_LEAKED not in hint
        assert _hedged_versions(hint) == []


def test_the_token_search_floor_constant_is_the_docstring_s_only_source():
    """`_MIN_MODELS_TOKEN_SEARCH_COMFY_CLI_STR` is read by prose, so pin the prose.

    The other four per-verb floors are interpolated into a degrade message, so a
    stale one shows up as a wrong sentence at runtime. This one has no degrade to
    live in: token-AND search fails SOFT -- a narrower match, no error -- so the
    only place the number is stated is the `search_models` docstring, and a
    constant nothing reads is a constant nothing keeps honest. Flagged in review
    on comfy-mcp PR 325 as simply unused; deleting it would have been the smaller
    change and the wrong one, because the number would then live only in prose,
    which is the drift this whole module exists to catch.

    A docstring cannot interpolate, so the direction is reversed: the constant
    stays the source and this test is what makes it load-bearing. If the floor
    moves, this fails and names the sentence to edit.
    """
    floor = server._MIN_MODELS_TOKEN_SEARCH_COMFY_CLI_STR
    doc = inspect.getdoc(server.search_models) or ""
    assert f"comfy-cli {floor} and newer" in doc, (
        f"the search_models docstring must date token-AND search to {floor}, the "
        "release that carries it, in the words this test pins -- otherwise "
        "`_MIN_MODELS_TOKEN_SEARCH_COMFY_CLI_STR` is read by nothing and stops "
        f"being the source of the number. Docstring says: {doc[:400]!r}"
    )
    # And the sentence must not be a hedge, which is the failure the floor
    # constant was introduced to retire.
    assert _hedged_versions(doc) == []


def test_the_degrade_messages_name_the_release_that_carries_their_verb():
    """The two version-naming degrade payloads are pinned for the same reason.

    Neither is a module constant, so the test above cannot reach them — they are
    built inline where the degrade returns. Both are read ONLY by an install that
    got past the fail-OPEN version guard from BELOW the floor, so each has to
    name the release that actually carries its verb rather than the floor.

    They point in OPPOSITE directions from that floor, which is precisely why no
    single interpolated constant can serve both: `workflow notes` ships AT the
    floor (1.14.0), while `comfy outdated` shipped one release BELOW it (1.13.0),
    and a 1.13.x source build reading "upgrade to >= 1.14.0" for `outdated` is
    being told to clear a bar it does not need to. The hedge guard above catches
    neither mistake — ">= 1.14.0" hedges nothing — so pin the versions here.
    """
    rendered = _rendered_strings(Path(server.__file__).read_text(encoding="utf-8"))
    for prefix, expected in (
        ("workflow notes unavailable", "1.14.0 and newer"),
        ("freshness unavailable", "comfy-cli 1.13.0 and newer"),
    ):
        matches = [text for text in rendered if text.startswith(prefix)]
        assert matches, f"no {prefix!r} degrade message found in server.py"
        # `ast.walk` yields the joined string AND the leading fragment it was
        # concatenated from, so take the longest — the fully assembled message.
        assert expected in max(matches, key=len)


def test_server_info_reports_the_resolved_comfy_bin(patched_env, monkeypatch, tmp_path):
    # A shell-enabled client should not have to hunt for `comfy`; it gets the
    # absolute path of the binary this server runs, resolved from COMFY_BIN.
    monkeypatch.setattr(server, "MIN_COMFY_CLI_VERSION", None)
    patched_env(
        {
            "schema": "envelope/1",
            "type": "envelope",
            "ok": True,
            "data": {"running": True},
        }
    )
    # A native absolute path, so the assertion holds on Windows too, where the
    # report's absolutization would rewrite a POSIX-style string.
    found = str(tmp_path / "comfy-renamed")
    monkeypatch.setattr(server, "COMFY_BIN", "comfy-renamed")
    monkeypatch.setattr(
        server.shutil,
        "which",
        lambda name: found if name == "comfy-renamed" else None,
    )

    assert server.server_info()["comfy_bin"] == found


def _exe(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


@pytest.mark.skipif(os.name == "nt", reason="POSIX exec semantics")
def test_comfy_bin_relative_with_project_names_the_project_binary(
    tmp_path, monkeypatch
):
    # The spawn chdirs to COMFY_PROJECT before exec, so `./bin/comfy` there is
    # what runs, not the one under the server's own cwd.
    server_cwd, project = tmp_path / "cwd", tmp_path / "proj"
    _exe(server_cwd / "bin" / "comfy")
    want = _exe(project / "bin" / "comfy")
    monkeypatch.chdir(server_cwd)
    monkeypatch.setenv("COMFY_PROJECT", str(project))
    monkeypatch.setattr(server, "_project_root_env", server._PROJECT_ENV_UNREAD)
    monkeypatch.setattr(server, "COMFY_BIN", "./bin/comfy")
    assert server._spawned_comfy_bin() == str(want)


@pytest.mark.skipif(os.name == "nt", reason="POSIX exec semantics")
def test_comfy_bin_from_a_relative_path_entry_is_absolute(tmp_path, monkeypatch):
    want = _exe(tmp_path / "bin" / "comfy")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("COMFY_PROJECT", raising=False)
    monkeypatch.setattr(server, "_project_root_env", server._PROJECT_ENV_UNREAD)
    monkeypatch.setenv("PATH", "bin")
    monkeypatch.setattr(server, "COMFY_BIN", "comfy")
    got = server._spawned_comfy_bin()
    assert got == str(want) and os.path.isabs(got)


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink semantics")
def test_comfy_bin_keeps_symlink_dotdot_as_the_kernel_resolves_it(
    tmp_path, monkeypatch
):
    # `link/..` is the parent of the link's TARGET to the kernel, so the spawn
    # runs other/bin/comfy; a lexical abspath would report tmp/bin/comfy, a
    # different install.
    _exe(tmp_path / "bin" / "comfy")
    want = _exe(tmp_path / "other" / "bin" / "comfy")
    (tmp_path / "other" / "nested").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "other" / "nested")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("COMFY_PROJECT", raising=False)
    monkeypatch.setattr(server, "_project_root_env", server._PROJECT_ENV_UNREAD)
    monkeypatch.setattr(server, "COMFY_BIN", "link/../bin/comfy")
    got = server._spawned_comfy_bin()
    assert os.path.isabs(got) and os.path.samefile(got, want)


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink semantics")
def test_comfy_bin_and_child_path_agree_through_symlink_dotdot(tmp_path, monkeypatch):
    # Bare name found via a PATH entry `link/../bin`: the report and the
    # child's PATH prepend must name the same install, or the spawn runs a
    # different comfy than server_info says.
    _exe(tmp_path / "bin" / "comfy")
    want = _exe(tmp_path / "other" / "bin" / "comfy")
    (tmp_path / "other" / "nested").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "other" / "nested")
    monkeypatch.delenv("COMFY_PROJECT", raising=False)
    monkeypatch.setattr(server, "_project_root_env", server._PROJECT_ENV_UNREAD)
    monkeypatch.setenv("PATH", f"{tmp_path}/link/../bin")
    monkeypatch.setattr(server, "COMFY_BIN", "comfy")
    got = server._spawned_comfy_bin()
    assert os.path.samefile(got, want)
    first = server._comfy_env()["PATH"].split(os.pathsep)[0]
    assert os.path.samefile(os.path.join(first, "comfy"), want)


@pytest.mark.skipif(os.name == "nt", reason="POSIX PATH and exec semantics")
def test_comfy_bin_follows_child_path_when_prepend_is_skipped(tmp_path, monkeypatch):
    # The server cwd contains `:`, so `_comfy_env` cannot prepend its
    # directory; the child then resolves the relative PATH entry `bin` under
    # COMFY_PROJECT, and the report must name that file.
    odd = tmp_path / "a:b"
    _exe(odd / "bin" / "comfy")
    project = tmp_path / "project"
    want = _exe(project / "bin" / "comfy")
    monkeypatch.chdir(odd)
    monkeypatch.setenv("COMFY_PROJECT", str(project))
    monkeypatch.setattr(server, "_project_root_env", server._PROJECT_ENV_UNREAD)
    monkeypatch.setenv("PATH", "bin")
    monkeypatch.setattr(server, "COMFY_BIN", "comfy")
    assert server._comfy_env()["PATH"] == "bin"
    assert server._spawned_comfy_bin() == str(want)


def test_relative_comfy_bin_resolves_per_platform(tmp_path, monkeypatch):
    # POSIX: the child chdirs to COMFY_PROJECT before exec. Windows:
    # CreateProcess resolves against the server's own cwd.
    # Keep the executable lookup valid on Windows versions of shutil.which
    # that consult PATHEXT even for commands with a directory component.
    name = "comfy.exe" if os.name == "nt" else "comfy"
    if os.name == "nt":
        monkeypatch.setenv("PATHEXT", ".EXE")
    here = tmp_path / "here"
    project = tmp_path / "project"
    in_here = _exe(here / "bin" / name)
    in_project = _exe(project / "bin" / name)
    monkeypatch.chdir(here)
    monkeypatch.setenv("COMFY_PROJECT", str(project))
    monkeypatch.setattr(server, "_project_root_env", server._PROJECT_ENV_UNREAD)
    monkeypatch.setattr(server, "COMFY_BIN", os.path.join("bin", name))
    want = in_here if os.name == "nt" else in_project
    assert os.path.samefile(server._spawned_comfy_bin(), want)


@pytest.mark.skipif(os.name == "nt", reason="simulates the Windows branch on POSIX")
def test_relative_comfy_bin_uses_server_cwd_on_windows_branch(tmp_path, monkeypatch):
    here = tmp_path / "here"
    project = tmp_path / "project"
    in_here = _exe(here / "bin" / "comfy")
    _exe(project / "bin" / "comfy")
    monkeypatch.chdir(here)
    monkeypatch.setenv("COMFY_PROJECT", str(project))
    monkeypatch.setattr(server, "_project_root_env", server._PROJECT_ENV_UNREAD)
    monkeypatch.setattr(server, "COMFY_BIN", os.path.join("bin", "comfy"))
    monkeypatch.setattr(server.os, "name", "nt")
    got = server._spawned_comfy_bin()
    monkeypatch.undo()
    assert os.path.samefile(got, in_here)


def test_comfy_bin_is_none_when_not_found(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(server, "COMFY_BIN", "comfy-missing")
    assert server._spawned_comfy_bin() is None


# --- the freshness TIMEOUT degrade (`timed_out` marker) ---------------------


def test_freshness_timeout_is_marked_machine_readably(patched_env_then_outdated):
    """A probe killed at our own deadline carries ``timed_out``, not just prose.

    The timeout is the one failure in this degrade that is not comfy-cli
    misbehaving — we killed the child. `ComfyCliError` already knows that at the
    raise site, and `str(exc)` was the only thing reaching the client, so a
    client could tell "we ran out of time" from "comfy-cli failed" only by
    matching the message text. The raw reason stays: for a timeout the reason IS
    the diagnostic, so the marker is additive.

    Driven through the shared fixture rather than a stub on `_run_comfy`, so the
    `TimeoutExpired` enters where the real one does and the marker is asserted
    at its actual producer — `_run_comfy` raising `ComfyCliError(timed_out=…)`
    after the kill → reap → drain. A stub that hands `_freshness_report` a
    pre-built error cannot see that flag stop being set.
    """
    import json

    patched_env_then_outdated(
        [
            (0, json.dumps(_ENV_ENVELOPE), ""),
            subprocess.TimeoutExpired(cmd=["comfy", "outdated"], timeout=15.0),
        ]
    )

    result = server.server_info()

    assert result["running"] is True  # env data intact — the probe never breaks it
    assert result["freshness"]["timed_out"] is True
    assert "timed out" in result["freshness"]["error"]
    # NOT the capability gap: the verb exists and ran, it was just too slow.
    assert "unsupported" not in result["freshness"]


def test_freshness_non_timeout_failure_is_not_marked(patched_env_then_outdated):
    """A comfy-cli failure that is not a timeout must NOT carry the marker.

    `timed_out` asserts WHICH side ran out of time. Attaching it to an ordinary
    error envelope would tell a client to skip staleness advice on a genuinely
    broken install, which is the same masking the `unsupported` guard above
    refuses. The non-timeout failure arrives as comfy-cli's own error envelope,
    the shape the CLI really emits.
    """
    import json

    error_envelope = {
        "schema": "envelope/1",
        "type": "envelope",
        "ok": False,
        "error": {"code": "pack_probe_failed", "message": "git exited 128"},
    }
    patched_env_then_outdated(
        [(0, json.dumps(_ENV_ENVELOPE), ""), (1, json.dumps(error_envelope), "")]
    )

    result = server.server_info()

    assert result["running"] is True
    assert "timed_out" not in result["freshness"]
    assert "git exited 128" in result["freshness"]["error"]
