"""Tests for driving a configurable (remote/tailnet) ComfyUI host.

The run/queue tools normally target the implicit local 127.0.0.1:8188. Setting
``COMFYUI_URL`` — or the ``COMFYUI_HOST`` / ``COMFYUI_PORT`` pair — points them
at a ComfyUI running elsewhere by forwarding ``--host`` / ``--port`` to the
comfy-cli verbs that accept them (``comfy run``, ``comfy run-template``, every
``comfy jobs`` subcommand, ``comfy upload``, and ``comfy models`` discovery).
These lock in:

1. ``_comfy_target`` env parsing (URL, host/port, defaults, malformed values).
2. ``--host`` / ``--port`` forwarded into the SUBCOMMAND (not the global prefix)
   for ``run`` / ``run-template`` / ``jobs`` / ``upload`` / ``models``, and NOT
   for verbs that don't accept them (``env`` / ``download`` / …).
3. Byte-identical local behavior when nothing is configured.
4. ``server_info`` surfacing the configured ``comfy_target``.
5. Submit and poll agreeing on ONE server: a ``generate_image`` / ``run_template``
   submission and the ``job(action="wait")`` that follows it must carry the
   same ``--host`` / ``--port``, or the ``prompt_id`` from one is meaningless
   to the other.
6. The tools that CANNOT be diverted saying so themselves: ``download_model``
   and ``restart_comfyui`` (a destructive lifecycle action) refusing outright,
   ``launch_comfyui`` returning a structured refusal, and ``system_stats`` /
   ``free_memory`` annotating their payload with a ``comfy_target_note`` — and,
   since a probe that cannot reach the remote usually FAILS when one is
   configured, appending that same provenance to the error they raise.
"""

from __future__ import annotations

import asyncio
import json
import subprocess

import pytest
from conftest import _OK_STREAM, CliReply, envelope
from test_update_consent import _FakeCtx

from comfy_mcp import errors, server, target

# --- _comfy_target env parsing ---------------------------------------------


def test_target_none_when_unset():
    """Nothing configured -> None -> local default (byte-identical to today)."""
    assert target._comfy_target() is None


def test_target_from_host_defaults_port(monkeypatch):
    monkeypatch.setenv("COMFYUI_HOST", "gpu.example")
    assert target._comfy_target() == (
        "gpu.example",
        target.DEFAULT_COMFYUI_PORT,
        "COMFYUI_HOST",
    )


def test_target_from_host_and_port(monkeypatch):
    monkeypatch.setenv("COMFYUI_HOST", "gpu.example")
    monkeypatch.setenv("COMFYUI_PORT", "9001")
    assert target._comfy_target() == ("gpu.example", 9001, "COMFYUI_HOST")


def test_target_from_url(monkeypatch):
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    assert target._comfy_target() == ("gpu.example", 9001, "COMFYUI_URL")


def test_target_from_url_defaults_port(monkeypatch):
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example")
    assert target._comfy_target() == (
        "gpu.example",
        target.DEFAULT_COMFYUI_PORT,
        "COMFYUI_URL",
    )


def test_target_url_without_scheme(monkeypatch):
    """A scheme-less ``host:port`` still parses (prefixed with ``//`` internally)."""
    monkeypatch.setenv("COMFYUI_URL", "gpu.example:9001")
    assert target._comfy_target() == ("gpu.example", 9001, "COMFYUI_URL")


def test_target_url_ipv6(monkeypatch):
    """An IPv6 URL yields the bare host (comfy-cli re-brackets it for its URLs)."""
    monkeypatch.setenv("COMFYUI_URL", "http://[2001:db8::1]:8188")
    assert target._comfy_target() == ("2001:db8::1", 8188, "COMFYUI_URL")


def test_target_url_wins_over_host(monkeypatch):
    """COMFYUI_URL takes precedence over the COMFYUI_HOST/PORT pair."""
    monkeypatch.setenv("COMFYUI_URL", "http://from-url.example:1234")
    monkeypatch.setenv("COMFYUI_HOST", "from-host.example")
    monkeypatch.setenv("COMFYUI_PORT", "5678")
    assert target._comfy_target() == ("from-url.example", 1234, "COMFYUI_URL")


def test_target_url_no_host_raises(monkeypatch):
    monkeypatch.setenv("COMFYUI_URL", "http://:8188")
    with pytest.raises(server.ComfyCliError, match="names no host"):
        target._comfy_target()


def test_target_bad_port_raises(monkeypatch):
    monkeypatch.setenv("COMFYUI_HOST", "gpu.example")
    monkeypatch.setenv("COMFYUI_PORT", "not-a-number")
    with pytest.raises(server.ComfyCliError, match="COMFYUI_PORT must be an integer"):
        target._comfy_target()


def test_target_port_out_of_range_raises(monkeypatch):
    monkeypatch.setenv("COMFYUI_HOST", "gpu.example")
    monkeypatch.setenv("COMFYUI_PORT", "70000")
    with pytest.raises(server.ComfyCliError, match="out of range"):
        target._comfy_target()


def test_target_url_https_scheme_rejected(monkeypatch):
    """https:// can't be forwarded (comfy-cli speaks http) -> reject, don't downgrade."""
    monkeypatch.setenv("COMFYUI_URL", "https://gpu.example:8188")
    with pytest.raises(server.ComfyCliError, match="scheme"):
        target._comfy_target()


def test_target_url_with_path_rejected(monkeypatch):
    """A reverse-proxy base path can't be forwarded -> reject, don't silently drop."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:8188/comfyui")
    with pytest.raises(server.ComfyCliError, match="path"):
        target._comfy_target()


def test_target_url_with_query_rejected(monkeypatch):
    """An auth proxy's `?token=…` can't be forwarded -> reject, don't drop it silently.

    The realistic shape for an auth-proxied ComfyUI. `_with_target` forwards only
    `--host` / `--port`, so accepting this would submit every run unauthenticated
    and surface as a 401/403 that names nothing about the dropped credential.
    """
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:8188/?token=<SECRETTOKEN>")
    with pytest.raises(server.ComfyCliError, match="query or fragment") as excinfo:
        target._comfy_target()
    # The rejection must not echo back the secret it exists to protect.
    assert "SECRETTOKEN" not in str(excinfo.value)


def test_target_url_with_fragment_rejected(monkeypatch):
    """A fragment is dropped just as silently as a query -> same rejection."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:8188/#SECRETFRAG")
    with pytest.raises(server.ComfyCliError, match="query or fragment") as excinfo:
        target._comfy_target()
    assert "SECRETFRAG" not in str(excinfo.value)


def test_target_url_with_params_rejected(monkeypatch):
    """`;params` is the spelling that slips past the path check.

    `urlparse` splits `;token=abc` off the last path segment, so this value's
    `path` is a bare "/" — accepted by the path check above — while `params`
    carries the credential. It must be rejected alongside query/fragment, and
    redacted the same way even though there is no `?` to cut at.
    """
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:8188/;token=<SECRETTOKEN>")
    with pytest.raises(server.ComfyCliError, match="query or fragment") as excinfo:
        target._comfy_target()
    assert "SECRETTOKEN" not in str(excinfo.value)
    # The host:port — the whole diagnostic — survives the cut.
    assert "http://gpu.example:8188/;<redacted>" in str(excinfo.value)


def test_target_url_root_path_allowed(monkeypatch):
    """A bare trailing slash is not a real base path -> accepted.

    The counter-case to the three rejections above: an empty query, fragment and
    `params` alongside a `/` path must stay accepted, so the new check cannot
    turn the documented `http://host:port/` form into a hard error.
    """
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001/")
    assert target._comfy_target() == ("gpu.example", 9001, "COMFYUI_URL")


def test_target_url_port_zero_rejected(monkeypatch):
    """`:0` must not silently collapse to 8188 (the COMFYUI_PORT path rejects 0)."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:0")
    with pytest.raises(server.ComfyCliError, match="out of range"):
        target._comfy_target()


def test_target_url_unbalanced_ipv6_raises_comfy_error(monkeypatch):
    """A malformed URL (`http://[::1`) surfaces as ComfyCliError, not raw ValueError."""
    monkeypatch.setenv("COMFYUI_URL", "http://[::1")
    with pytest.raises(server.ComfyCliError, match="malformed"):
        target._comfy_target()


def test_target_url_redacts_userinfo_in_error(monkeypatch):
    """A credential embedded in COMFYUI_URL is not echoed raw in the error message.

    The userinfo is written with angle-bracket placeholders (see AGENTS.md) so a
    secret scanner does not read the fixture itself as a leaked credential; the
    masking under test is scheme- and content-blind, so the assertions below are
    the same ones a bare ``user:sekret`` fixture would make.
    """
    monkeypatch.setenv("COMFYUI_URL", "https://<user>:<sekret>@gpu.example:8188")
    with pytest.raises(server.ComfyCliError) as excinfo:
        target._comfy_target()
    assert "sekret" not in str(excinfo.value)
    assert "***@gpu.example" in str(excinfo.value)


_AT = "@"


@pytest.mark.parametrize(
    "url",
    [
        # `_AT` keeps a scheme, userinfo and host out of one literal, so the
        # PR secret scanner's URI detector does not read a fixture as a leak.
        f"http://<user>:<sekret>{_AT}gpu.example:8188",
        f"http://<user>{_AT}gpu.example:8188",
        f"<user>:<sekret>{_AT}gpu.example:8188",
    ],
)
def test_target_url_rejects_userinfo_over_http(monkeypatch, url):
    """Basic-auth userinfo over http is refused, not dropped (comfy-mcp#344).

    ``https://`` userinfo was already refused by the scheme check; over plain
    http (or scheme-less) every other check passed and the credential vanished
    from the forwarded ``--host``/``--port``.
    """
    monkeypatch.setenv("COMFYUI_URL", url)
    with pytest.raises(server.ComfyCliError, match="credentials") as excinfo:
        target._comfy_target()
    assert "sekret" not in str(excinfo.value)
    assert "<user>" not in str(excinfo.value)


@pytest.mark.parametrize(
    "url",
    [
        # A password with `/`, `?` or `#` puts part of the userinfo past the
        # first delimiter, so the malformed-port check rejects it first.
        f"http://<user>:<sek/ret>{_AT}gpu.example:8188",
        f"http://<user>:<sek?ret>{_AT}gpu.example:8188",
        f"http://<user>:<sek#ret>{_AT}gpu.example:8188",
        # Protocol-relative: empty netloc, rejected by the path check first.
        f"//<user>:<sekret>{_AT}gpu.example:8188",
    ],
)
def test_target_url_redacts_userinfo_past_a_delimiter(monkeypatch, url):
    """Whichever check rejects it, the userinfo is masked (comfy-mcp#345 review)."""
    monkeypatch.setenv("COMFYUI_URL", url)
    with pytest.raises(server.ComfyCliError) as excinfo:
        target._comfy_target()
    assert "sek" not in str(excinfo.value)
    assert "<user>" not in str(excinfo.value)


@pytest.mark.parametrize(
    "url",
    [
        # An `@` inside a query, fragment or `;params` value must not move the
        # userinfo mask past the delimiter and expose the value (#345 review).
        f"http://gpu.example:8188/?token=<abc>{_AT}<private-token>",
        f"http://gpu.example:8188/#token=<abc>{_AT}<private-token>",
        f"http://gpu.example:8188/;token=<abc>{_AT}<private-token>",
    ],
)
def test_target_url_redacts_secret_with_at_in_query(monkeypatch, url):
    """A secret holding `@` after a `?`, `#` or `;` is not echoed in part."""
    monkeypatch.setenv("COMFYUI_URL", url)
    with pytest.raises(server.ComfyCliError) as excinfo:
        target._comfy_target()
    assert "private-token" not in str(excinfo.value)
    assert "<abc>" not in str(excinfo.value)


@pytest.mark.parametrize(
    "url",
    [
        # A `://` inside the query is not a scheme separator; treating it as one
        # started the userinfo scan inside the query and echoed the token
        # before it (#345 review).
        f"gpu.example:8188/?token=<private-token>://a/b{_AT}c",
        f"http://gpu.example:8188/?token=<private-token>://a/b{_AT}c",
        f"gpu.example:8188/;token=<private-token>://a/b{_AT}c",
    ],
)
def test_target_url_redacts_query_holding_a_scheme_separator(monkeypatch, url):
    """A `://` after the host does not move the mask past a query secret."""
    monkeypatch.setenv("COMFYUI_URL", url)
    with pytest.raises(server.ComfyCliError) as excinfo:
        target._comfy_target()
    assert "private-token" not in str(excinfo.value)


def test_target_url_rejects_empty_userinfo(monkeypatch):
    """A bare `@` before the host is refused with the credentials message."""
    monkeypatch.setenv("COMFYUI_URL", f"http://{_AT}gpu.example:8188")
    with pytest.raises(server.ComfyCliError, match="credentials"):
        target._comfy_target()


def test_target_host_strips_ipv6_brackets(monkeypatch):
    """A bracketed COMFYUI_HOST is normalized bare, matching the URL path's hostname."""
    monkeypatch.setenv("COMFYUI_HOST", "[::1]")
    assert target._comfy_target() == (
        "::1",
        target.DEFAULT_COMFYUI_PORT,
        "COMFYUI_HOST",
    )


def test_target_port_without_host_raises(monkeypatch):
    """COMFYUI_PORT alone must not silently fall back to the local default."""
    monkeypatch.setenv("COMFYUI_PORT", "9001")
    with pytest.raises(server.ComfyCliError, match="COMFYUI_HOST is not"):
        target._comfy_target()


def test_local_only_verb_survives_malformed_config(patched_run, monkeypatch):
    """A malformed COMFYUI_URL must not brick local-only verbs (env/download/...)."""
    monkeypatch.setenv(
        "COMFYUI_URL", "https://gpu.example"
    )  # scheme rejected by _comfy_target
    calls = patched_run(envelope())

    # `env` never touches the remote, so it must run despite the bad config.
    server._run_comfy("env")

    assert calls[0]["cmd"][4:] == ["env"]


# --- forwarding into _run_comfy (plain --json path) ------------------------


def test_run_forwards_host_port_into_subcommand(patched_run, monkeypatch):
    """`comfy run` gets --host/--port appended AFTER the verb, not in the global prefix."""
    monkeypatch.setenv("COMFYUI_HOST", "gpu.example")
    monkeypatch.setenv("COMFYUI_PORT", "9001")
    calls = patched_run(envelope(data={"prompt_id": "p1"}))

    server._run_comfy("run", "--workflow", "wf.json")

    cmd = calls[0]["cmd"]
    assert cmd[1:4] == ["--json", "--where", "local"]  # global prefix unchanged
    assert cmd[4:] == [
        "run",
        "--workflow",
        "wf.json",
        "--host",
        "gpu.example",
        "--port",
        "9001",
    ]


def test_jobs_forwards_host_port_into_subcommand(patched_run, monkeypatch):
    """Every `comfy jobs` subcommand accepts --host/--port; they are forwarded."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_run(envelope(data={"status": "running"}))

    server._run_comfy("jobs", "status", "abc")

    assert calls[0]["cmd"][4:] == [
        "jobs",
        "status",
        "abc",
        "--host",
        "gpu.example",
        "--port",
        "9001",
    ]


def test_run_template_forwards_host_port_into_subcommand(patched_run, monkeypatch):
    """`comfy run-template` accepts --host/--port, so a submit follows the remote.

    Driven through the raw wrapper rather than a tool so this asserts the
    allowlist entry itself; the two tool-level tests below cover the argv the
    tools actually build.
    """
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_run(envelope(data={"prompt_id": "p1"}))

    server._run_comfy("run-template", "image_z_image_turbo", "--async")

    cmd = calls[0]["cmd"]
    assert cmd[1:4] == ["--json", "--where", "local"]  # global prefix unchanged
    assert cmd[4:] == [
        "run-template",
        "image_z_image_turbo",
        "--async",
        "--host",
        "gpu.example",
        "--port",
        "9001",
    ]


def test_generate_image_submit_forwards_host_port(patched_run, monkeypatch):
    """`generate_image(wait=False)` submits to the remote, not to this machine.

    The whole ticket in one assertion: this is the easiest text-to-image
    on-ramp, it goes through `run-template`, and while that verb was off the
    allowlist the run happened HERE while `job(action="wait")` polled THERE.
    """
    monkeypatch.setenv("COMFYUI_HOST", "gpu.example")
    monkeypatch.setenv("COMFYUI_PORT", "9001")
    calls = patched_run(envelope(data={"prompt_id": "p1"}))

    result = asyncio.run(server.generate_image("a red fox in snow", wait=False))

    assert result == {"prompt_id": "p1"}
    assert calls[0]["cmd"][4:] == [
        "run-template",
        "image_z_image_turbo",
        '--param=57.text="a red fox in snow"',
        "--timeout=60",
        "--async",
        "--host",
        "gpu.example",
        "--port",
        "9001",
    ]


def test_run_template_tool_submit_forwards_host_port(patched_run, monkeypatch):
    """`run_template(wait=False)` submits to the remote too — same verb, same fix."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_run(envelope(data={"prompt_id": "p1"}))

    asyncio.run(
        server.run_template("image_flux2", params={"prompt": "a cat"}, wait=False)
    )

    # The mis-pairing guard's gallery fetch is not a server verb: it carries no
    # --host/--port. The run itself is the last spawn.
    assert calls[0]["cmd"][4:6] == ["templates", "fetch"]
    assert "--host" not in calls[0]["cmd"]
    assert calls[-1]["cmd"][4:] == [
        "run-template",
        "image_flux2",
        '--param=prompt="a cat"',
        "--timeout=60",
        "--async",
        "--host",
        "gpu.example",
        "--port",
        "9001",
    ]


def test_env_is_not_forwarded_host_port(patched_run, monkeypatch):
    """`comfy env` takes no --host/--port; forwarding would error 'No such option'."""
    monkeypatch.setenv("COMFYUI_HOST", "gpu.example")
    calls = patched_run(envelope())

    server._run_comfy("env")

    assert calls[0]["cmd"][4:] == ["env"]  # untouched even with a remote configured


def test_download_not_forwarded(patched_run, monkeypatch):
    """`comfy download` doesn't accept --host/--port -> stays local-only.

    It used to be asserted alongside ``upload``, which has since GAINED the
    options (comfy-cli 1.14.0) and is forwarded — see the upload tests below.
    ``download`` reaching a remote job's files anyway is
    ``test_fetch_outputs_docs_do_not_deny_remote_retrieval``.
    """
    monkeypatch.setenv("COMFYUI_HOST", "gpu.example")
    calls = patched_run(envelope())

    server._run_comfy("download", "abc", "-o", "/tmp/out")

    assert calls[0]["cmd"][4:] == ["download", "abc", "-o", "/tmp/out"]


def test_fetch_outputs_docs_do_not_deny_remote_retrieval():
    """Not-forwarded must not be documented as not-working, for this one verb.

    ``download`` takes no ``--host`` / ``--port`` (asserted above) and the
    obvious reading — that ``fetch_outputs`` therefore cannot collect a job that
    ran on the configured remote — is wrong, which is why this is a tripwire
    rather than a comment. comfy-cli's ``download`` resolves the ``prompt_id``
    from the state file the SUBMITTING run wrote on THIS machine, and for a
    non-loopback target that file records each output as an absolute
    ``http://<remote>:<port>/view?…`` URL it then streams from the remote (the
    on-disk shortcut in ``run.execution.format_image_path`` is gated on a
    loopback host, so it cannot fire for a remote job). Only an id this machine
    never submitted has no such file.

    Two review passes read the non-forwarding as a broken chain and asked for
    the denial to be written into the docstrings; documenting it would have
    talked users out of a path that works. Keyed on the load-bearing MECHANISM
    (the state file) plus the absence of a denial, so the prose can be rewritten
    without churn.
    """
    doc = server.fetch_outputs.__doc__ or ""
    assert "state file" in doc, (
        "fetch_outputs no longer explains WHY it reaches a remote job's outputs "
        "— the state file is the whole mechanism"
    )
    assert "_TARGET_AWARE_SUBCOMMANDS" in doc, (
        "the docstring no longer ties its behavior to the forwarding allowlist"
    )
    # The denial this guards against, in the spellings a rewrite would reach for.
    lowered = " ".join(doc.split()).lower()
    for denial in (
        "cannot collect",
        "can't collect",
        "cannot fetch a remote",
        "can't fetch a remote",
        "unreachable for these jobs",
    ):
        assert denial not in lowered, (
            f"fetch_outputs' docstring now denies remote retrieval ({denial!r}); "
            "comfy-cli resolves the prompt_id from the local state file, so it works"
        )


def test_local_default_is_byte_identical(patched_run):
    """With nothing configured the argv is exactly today's — no --host appended."""
    calls = patched_run(envelope())

    server._run_comfy("run", "--workflow", "wf.json")

    assert calls[0]["cmd"][4:] == ["run", "--workflow", "wf.json"]  # no --host/--port


def test_run_template_local_default_is_byte_identical(patched_run):
    """Adding `run-template` to the allowlist changes NOTHING with no remote set.

    The mirror of the assertion above for the newly-forwarded verb: forwarding is
    conditional on a resolved target, so an unconfigured install must produce the
    same argv it produced before this verb was ever allowlisted.
    """
    calls = patched_run(envelope(data={"prompt_id": "p1"}))

    asyncio.run(server.generate_image("a cat", wait=False))

    assert calls[0]["cmd"][4:] == [
        "run-template",
        "image_z_image_turbo",
        '--param=57.text="a cat"',
        "--timeout=60",
        "--async",
    ]


def test_run_template_malformed_config_fails_like_run_does(patched_run, monkeypatch):
    """A malformed COMFYUI_URL breaks `run-template` no worse than it breaks `run`.

    `_with_target` checks the VERB before it resolves the target, so a bad config
    can only ever reach a verb that would have used it. For a target-aware verb
    that means a named `ComfyCliError` and NO spawn — the same failure `run` has
    always had, not a silent fall back to running on this machine, which is the
    outcome the ticket is about. (Local-only verbs are unaffected; that is
    `test_local_only_verb_survives_malformed_config` above.)
    """
    monkeypatch.setenv("COMFYUI_URL", "https://gpu.example")  # scheme rejected
    calls = patched_run(envelope(data={"prompt_id": "p1"}))

    with pytest.raises(server.ComfyCliError, match="scheme"):
        server._run_comfy("run", "--workflow", "wf.json")
    with pytest.raises(server.ComfyCliError, match="scheme"):
        asyncio.run(server.generate_image("a cat", wait=False))

    assert calls == []  # neither verb ever spawned comfy-cli


# --- forwarding into upload (the async plain-JSON path) --------------------


def _upload_file(*args, **kwargs):
    """Drive the async ``upload_file`` tool from a sync test (see test_wrapper)."""
    return asyncio.run(server.upload_file(*args, **kwargs))


def test_upload_forwards_host_port_into_subcommand(patched_run, monkeypatch):
    """`comfy upload` accepts --host/--port (comfy-cli 1.14.0), so it is forwarded.

    Driven through the raw wrapper rather than the tool so this asserts the
    allowlist entry itself, the way the ``run-template`` test above does; the
    tool-level argv is the next test.
    """
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_run(envelope(data={"uploads": []}))

    server._run_comfy("upload", "a.png")

    cmd = calls[0]["cmd"]
    assert cmd[1:4] == ["--json", "--where", "local"]  # global prefix unchanged
    assert cmd[4:] == ["upload", "a.png", "--host", "gpu.example", "--port", "9001"]


def test_upload_file_forwards_host_port(patched_async_run, monkeypatch):
    """The whole ticket: staged inputs land on the machine that runs the workflow.

    While ``upload`` was off the allowlist, a session with a remote configured
    staged images into the LOCAL install's ``input`` dir and the remote run then
    failed on a filename it could not see. The flags go AFTER the positionals —
    Click parses options wherever they appear, and a dash-leading path is refused
    up front, so the variadic file list cannot swallow them.
    """
    monkeypatch.setenv("COMFYUI_HOST", "gpu.example")
    monkeypatch.setenv("COMFYUI_PORT", "9001")
    procs = patched_async_run(envelope(data={"uploaded": 2}))

    assert _upload_file(["a.png", "b.png"], overwrite=True) == {"uploaded": 2}

    cmd = procs[0].cmd
    assert cmd[1:4] == ["--json", "--where", "local"]  # global prefix unchanged
    assert cmd[4:] == [
        "upload",
        "a.png",
        "b.png",
        "--overwrite",
        "--host",
        "gpu.example",
        "--port",
        "9001",
    ]


def test_upload_file_local_default_is_byte_identical(patched_async_run):
    """Adding `upload` to the allowlist changes NOTHING with no remote set."""
    procs = patched_async_run(envelope(data={"uploaded": 1}))

    _upload_file(["only.png"])

    assert procs[0].cmd[4:] == ["upload", "only.png", "--no-overwrite"]


def test_upload_file_old_comfy_cli_gets_an_upgrade_instruction(
    patched_async_run, monkeypatch
):
    """A comfy-cli below the floor rejects the forwarded --host — say so, don't retry.

    ``comfy upload`` is far older than its ``--host`` / ``--port`` options, so an
    install that slipped past the fail-OPEN version guard has the verb and
    rejects only the flags, with Click's usage dump (exit 2, no envelope).
    Retrying without them would upload into THIS machine's input dir — the exact
    wrong-machine bug the forward exists to fix — so exactly one spawn happens
    and it carried the flags.

    It must not read as a DEAD END, though, and that half is asserted too: such
    a comfy-cli can still reach the remote, because its ``upload`` resolves the
    address through ``local_address.resolve_local_host_port``, which honors
    ``COMFY_LOCAL_URL`` for any host (verified against comfy-cli 1.13.0's
    ``target.resolve_target`` / ``local_address``). The error names that route
    alongside the upgrade, so a refusal never talks a user out of a path that
    works.
    """
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    procs = patched_async_run(
        "",
        returncode=2,
        stderr=(
            "Usage: comfy upload [OPTIONS] FILES...\n"
            "Try 'comfy upload --help' for help.\n\n"
            "Error: No such option: --host"
        ),
    )

    with pytest.raises(server.ComfyCliError) as excinfo:
        _upload_file(["a.png"])

    message = str(excinfo.value)
    assert "1.14.0" in message
    assert "comfy update cli" in message
    assert "Nothing was uploaded" in message
    assert "COMFY_LOCAL_URL" in message  # the route that works without upgrading
    assert len(procs) == 1  # it really did try, and did NOT retry locally
    assert "--host" in procs[0].cmd


def test_upload_file_real_failure_keeps_its_own_message(patched_async_run, monkeypatch):
    """The translation is narrow: a genuine failure is not relabelled a version gap."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    patched_async_run(
        envelope(
            ok=False, error={"code": "server_not_running", "message": "no server"}
        ),
        returncode=1,
    )

    with pytest.raises(server.ComfyCliError) as excinfo:
        _upload_file(["a.png"])

    message = str(excinfo.value)
    assert "no server" in message
    assert "1.14.0" not in message


def test_upload_file_malformed_target_raises_and_never_spawns(
    patched_async_run, monkeypatch
):
    """A bad COMFYUI_URL now fails `upload_file` the way it already fails `run`.

    The cost of becoming target-aware, and the intended one: a caller who
    configured a remote and typo'd it gets a named error instead of a silent
    upload to the wrong machine.
    """
    monkeypatch.setenv("COMFYUI_URL", "https://gpu.example")  # scheme rejected
    procs = patched_async_run(envelope(data={"uploaded": 1}))

    with pytest.raises(server.ComfyCliError, match="scheme"):
        _upload_file(["a.png"])

    assert procs == []  # never spawned comfy-cli


# --- forwarding into search_models (the `comfy models` discovery leaves) ----


def test_models_forwards_host_port_into_subcommand(patched_run, monkeypatch):
    """`comfy models` accepts --host/--port (comfy-cli#876), so it is forwarded.

    Driven through the raw wrapper rather than the tool so this asserts the
    allowlist entry itself, the way the ``run-template`` / ``upload`` tests above
    do; the tool-level argv for each mode is the next three tests.
    """
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_run(envelope(data={"folders": []}))

    server._run_comfy("models", "list-folders")

    cmd = calls[0]["cmd"]
    assert cmd[1:4] == ["--json", "--where", "local"]  # global prefix unchanged
    assert cmd[4:] == [
        "models",
        "list-folders",
        "--host",
        "gpu.example",
        "--port",
        "9001",
    ]


def test_search_models_query_forwards_host_port(patched_run, monkeypatch):
    """The ticket: a query reads the REMOTE catalog, not this machine's install.

    While ``models`` was off the allowlist, ``search_models`` queried the local
    127.0.0.1:8188 even with a remote configured — surfacing local-only
    custom-pack folders as if they were the remote's, the most severe of the
    inspection-side blindness bugs. The forwarded flags go AFTER the ``--text``
    value (Click parses options wherever they appear).
    """
    monkeypatch.setenv("COMFYUI_HOST", "gpu.example")
    monkeypatch.setenv("COMFYUI_PORT", "9001")
    calls = patched_run(envelope(data={"rows": ["remote_model.safetensors"]}))

    assert server.search_models(query="xl") == {"rows": ["remote_model.safetensors"]}

    cmd = calls[0]["cmd"]
    assert cmd[1:4] == ["--json", "--where", "local"]  # global prefix unchanged
    assert cmd[4:] == [
        "models",
        "search",
        "--text",
        "xl",
        "--host",
        "gpu.example",
        "--port",
        "9001",
    ]


def test_search_models_folder_forwards_host_port(patched_run, monkeypatch):
    """The `folder` mode (`comfy models list-folder`) forwards too."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_run(envelope(data={"files": []}))

    server.search_models(folder="checkpoints")

    assert calls[0]["cmd"][4:] == [
        "models",
        "list-folder",
        "checkpoints",
        "--host",
        "gpu.example",
        "--port",
        "9001",
    ]


def test_search_models_list_folders_forwards_host_port(patched_run, monkeypatch):
    """The default mode (`comfy models list-folders`) forwards too."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_run(envelope(data={"folders": []}))

    server.search_models()

    assert calls[0]["cmd"][4:] == [
        "models",
        "list-folders",
        "--host",
        "gpu.example",
        "--port",
        "9001",
    ]


@pytest.mark.parametrize(
    "kwargs, expected",
    [
        ({"query": "xl"}, ["models", "search", "--text", "xl"]),
        ({"folder": "loras"}, ["models", "list-folder", "loras"]),
        ({}, ["models", "list-folders"]),
    ],
)
def test_search_models_local_default_is_byte_identical(patched_run, kwargs, expected):
    """Adding `models` to the allowlist changes NOTHING with no remote set.

    Forwarding is conditional on a resolved target, so an unconfigured install
    produces the same argv each mode produced before this verb was allowlisted —
    no --host/--port appended.
    """
    calls = patched_run(envelope(data={}))

    server.search_models(**kwargs)

    assert calls[0]["cmd"][4:] == expected  # no --host/--port


_MODELS_NO_HOST_USAGE = (
    "Usage: comfy models search [OPTIONS]\n"
    "Try 'comfy models search --help' for help.\n\n"
    "Error: No such option: --host"
)


@pytest.mark.parametrize(
    "env, expected_url",
    [
        ({"COMFYUI_URL": "http://gpu.example:9001"}, "http://gpu.example:9001"),
        (
            {"COMFYUI_HOST": "gpu.example", "COMFYUI_PORT": "9001"},
            "http://gpu.example:9001",
        ),
        ({"COMFYUI_URL": "http://[2001:db8::1]:9001"}, "http://[2001:db8::1]:9001"),
    ],
)
def test_search_models_old_comfy_cli_retries_via_comfy_local_url(
    patched_run, monkeypatch, env, expected_url
):
    """A comfy-cli whose `comfy models` predates --host still reads the REMOTE.

    The flags landed on `comfy models` in comfy-cli 1.27.0, far
    above this server's floor, so every supported release rejects the forwarded
    ``--host`` with Click's usage dump (exit 2, no envelope). Those builds
    resolve their target through ``COMFY_LOCAL_URL``, so the retry hands the
    configured target over that way: no flags on the argv, the URL in the
    CHILD's env only — the server's own COMFYUI_URL / _HOST / _PORT are left
    set, so the download/lifecycle guards keyed off them still fire. Never a
    flagless retry with no target (this machine's catalog as the remote's).
    """
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("COMFY_LOCAL_URL", raising=False)
    calls = patched_run(
        replies=[
            CliReply("", returncode=2, stderr=_MODELS_NO_HOST_USAGE),
            envelope(data={"rows": ["remote_model.safetensors"]}),
        ]
    )

    assert server.search_models(query="xl") == {"rows": ["remote_model.safetensors"]}

    assert len(calls) == 2
    assert "--host" in calls[0]["cmd"]
    assert "COMFY_LOCAL_URL" not in calls[0]["env"]
    assert calls[1]["cmd"][4:] == ["models", "search", "--text", "xl"]
    assert calls[1]["env"]["COMFY_LOCAL_URL"] == expected_url
    for key, value in env.items():  # the server's own target is untouched
        assert server.os.environ[key] == value
    assert "COMFY_LOCAL_URL" not in server.os.environ


def test_search_models_desktop_discovered_port_retries_via_comfy_local_url(
    patched_run, monkeypatch
):
    """Regression: the retry must key on what was FORWARDED, not on config.

    ``_with_target`` forwards ``--host``/``--port`` from
    :func:`target._forward_target`, which includes Comfy Desktop's discovered
    port-lock. The retry below used to re-resolve through
    :func:`target._comfy_target` — "is a remote CONFIGURED?" — which is ``None``
    for a discovered Desktop. So on the one configuration the fallback exists
    for (nothing set, ComfyUI launched via Desktop) plus a ``comfy models`` that
    predates ``--host``, the forwarded flag was rejected and the retry re-raised
    Click's usage dump under a branch commented "unreachable". It was reachable,
    and ``search_models`` was simply broken there.
    """
    monkeypatch.setattr(target, "_discover_comfy_desktop_port", lambda: 8003)
    monkeypatch.delenv("COMFY_LOCAL_URL", raising=False)
    calls = patched_run(
        replies=[
            CliReply("", returncode=2, stderr=_MODELS_NO_HOST_USAGE),
            envelope(data={"rows": ["desktop_model.safetensors"]}),
        ]
    )

    assert server.search_models(query="xl") == {"rows": ["desktop_model.safetensors"]}

    assert len(calls) == 2
    assert calls[0]["cmd"][4:] == [
        "models",
        "search",
        "--text",
        "xl",
        "--host",
        "127.0.0.1",
        "--port",
        "8003",
    ]
    assert calls[1]["cmd"][4:] == ["models", "search", "--text", "xl"]
    assert calls[1]["env"]["COMFY_LOCAL_URL"] == "http://127.0.0.1:8003"
    # The child's env only, and no remote was ever configured here.
    assert "COMFY_LOCAL_URL" not in server.os.environ
    assert target._comfy_target() is None


@pytest.mark.parametrize(
    "kwargs, expected",
    [
        ({"query": "xl"}, ["models", "search", "--text", "xl"]),
        ({"folder": "loras"}, ["models", "list-folder", "loras"]),
        ({}, ["models", "list-folders"]),
    ],
)
def test_search_models_desktop_discovery_retries_every_mode(
    patched_run, monkeypatch, kwargs, expected
):
    """All three modes share the one call site, so all three retry."""
    monkeypatch.setattr(target, "_discover_comfy_desktop_port", lambda: 8003)
    calls = patched_run(
        replies=[
            CliReply("", returncode=2, stderr=_MODELS_NO_HOST_USAGE),
            envelope(data={}),
        ]
    )

    server.search_models(**kwargs)

    assert len(calls) == 2
    assert calls[1]["cmd"][4:] == expected
    assert calls[1]["env"]["COMFY_LOCAL_URL"] == "http://127.0.0.1:8003"


def test_search_models_with_nothing_forwarded_still_raises(patched_run):
    """The over-correction guard: no target at all is still a hard failure.

    With neither a configured remote nor a discovered Desktop, ``_with_target``
    sends no ``--host``, so a usage error naming it is a genuine failure of the
    engine's own — not a version gap. Retrying flaglessly here would return THIS
    machine's catalog, which is the wrong-machine bug the forward exists to fix.
    One spawn, and the engine's message survives.
    """
    calls = patched_run("", returncode=2, stderr=_MODELS_NO_HOST_USAGE)

    with pytest.raises(server.ComfyCliError):
        server.search_models(query="xl")

    assert len(calls) == 1


def test_search_models_comfy_local_url_set_means_nothing_is_forwarded(
    patched_run, monkeypatch
):
    """A Desktop lock plus an operator-chosen ``COMFY_LOCAL_URL`` forwards nothing.

    ``_forward_target`` stands down for ANY non-empty ``COMFY_LOCAL_URL``, so
    the retry has nothing to hand over and must not overwrite the operator's own
    value with a discovered port.
    """
    monkeypatch.setattr(target, "_discover_comfy_desktop_port", lambda: 8003)
    monkeypatch.setenv("COMFY_LOCAL_URL", "http://127.0.0.1:8189")
    calls = patched_run("", returncode=2, stderr=_MODELS_NO_HOST_USAGE)

    with pytest.raises(server.ComfyCliError):
        server.search_models()

    assert len(calls) == 1
    assert "--host" not in calls[0]["cmd"]


def test_search_models_retry_failure_surfaces_the_engine_s_error(
    patched_run, monkeypatch
):
    """The retry's own failure is comfy-cli's answer, relayed as-is."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_run(
        replies=[
            CliReply("", returncode=2, stderr=_MODELS_NO_HOST_USAGE),
            CliReply(
                envelope(
                    ok=False,
                    error={"code": "server_not_running", "message": "no server"},
                ),
                returncode=1,
            ),
        ]
    )

    with pytest.raises(server.ComfyCliError, match="no server"):
        server.search_models(folder="checkpoints")

    assert len(calls) == 2
    assert calls[1]["env"]["COMFY_LOCAL_URL"] == "http://gpu.example:9001"


def test_search_models_echoed_caller_phrase_is_not_a_version_gap(
    patched_run, monkeypatch
):
    """A usage error quoting the CALLER's own text is not comfy-cli lacking --host.

    Click can echo an argument back in a usage error; a ``query`` that itself
    spells "No such option: --host" must not trigger the retry, so the genuine
    failure passes through and exactly one spawn happens.
    """
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    query = "No such option: --host"
    calls = patched_run(
        "",
        returncode=2,
        stderr=f"Usage: comfy models search [OPTIONS]\n\nError: bad value {query!r}",
    )

    with pytest.raises(server.ComfyCliError):
        server.search_models(query=query)

    assert len(calls) == 1


@pytest.mark.parametrize("host", ["gpu example", "[]"])
def test_search_models_unretriable_host_is_refused_not_listed_locally(
    patched_run, monkeypatch, host
):
    """A host comfy-cli would IGNORE as COMFY_LOCAL_URL is refused, not retried.

    comfy-cli drops a COMFY_LOCAL_URL it cannot parse with a warning and falls
    back to 127.0.0.1:8188, which would list THIS machine's catalog as the
    remote's — so the call fails with nothing listed. ``"[]"`` strips to an
    empty host (``http://:8188``), which comfy-cli ignores the same way.
    """
    monkeypatch.setenv("COMFYUI_HOST", host)
    calls = patched_run("", returncode=2, stderr=_MODELS_NO_HOST_USAGE)

    with pytest.raises(server.ComfyCliError) as excinfo:
        server.search_models()

    assert "NOT returned" in str(excinfo.value)
    assert len(calls) == 1


def test_search_models_real_failure_keeps_its_own_message(patched_run, monkeypatch):
    """The translation is narrow: a genuine failure is not relabelled a version gap."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    patched_run(
        envelope(
            ok=False, error={"code": "server_not_running", "message": "no server"}
        ),
        returncode=1,
    )

    with pytest.raises(server.ComfyCliError) as excinfo:
        server.search_models(query="xl")

    message = str(excinfo.value)
    assert "no server" in message
    assert "comfy update cli" not in message


def test_search_models_malformed_target_raises_and_never_spawns(
    patched_run, monkeypatch
):
    """A bad COMFYUI_URL now fails `search_models` the way it already fails `run`.

    The cost of becoming target-aware, and the intended one: a caller who
    configured a remote and typo'd it gets a named error instead of a silent
    query against the wrong (local) machine.
    """
    monkeypatch.setenv("COMFYUI_URL", "https://gpu.example")  # scheme rejected
    calls = patched_run(envelope(data={}))

    with pytest.raises(server.ComfyCliError, match="scheme"):
        server.search_models(query="xl")

    assert calls == []  # never spawned comfy-cli


# --- forwarding into the streaming (--json-stream) path --------------------


def test_run_workflow_stream_forwards_host_port(patched_stream, monkeypatch):
    """run_workflow(wait=True) streams `comfy run --wait` with --host/--port forwarded."""
    monkeypatch.setenv("COMFYUI_HOST", "gpu.example")
    monkeypatch.setenv("COMFYUI_PORT", "9001")
    procs = patched_stream(_OK_STREAM)

    result = asyncio.run(server.run_workflow("wf.json", wait=True))

    assert result == {"outputs": ["/x.png"]}
    cmd = procs[0].cmd
    assert cmd[1:4] == ["--json-stream", "--where", "local"]  # global prefix unchanged
    assert cmd[4:] == [
        "run",
        "--workflow",
        "wf.json",
        "--wait",
        "--host",
        "gpu.example",
        "--port",
        "9001",
    ]


def test_job_watch_stream_forwards_host_port(patched_stream, monkeypatch):
    """job(action="watch") tails `comfy jobs watch <id>` with --host/--port forwarded."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")

    # The watch branch's two `jobs status` polls spawn through the same
    # `create_subprocess_exec` this fixture patches; stub them so `procs[0]` is
    # the `jobs watch` child this test is about.
    async def fake_status(*args, **kwargs):
        return {"status": "running"}

    monkeypatch.setattr(server, "_run_comfy_async", fake_status)
    procs = patched_stream(_OK_STREAM)

    asyncio.run(server.job(action="watch", prompt_id="pid"))

    assert procs[0].cmd[4:] == [
        "jobs",
        "watch",
        "pid",
        "--host",
        "gpu.example",
        "--port",
        "9001",
    ]


def test_generate_image_stream_forwards_host_port(patched_stream, monkeypatch):
    """`generate_image(wait=True)` streams from the remote, with the flags forwarded."""
    monkeypatch.setenv("COMFYUI_HOST", "gpu.example")
    monkeypatch.setenv("COMFYUI_PORT", "9001")
    procs = patched_stream(_OK_STREAM)

    result = asyncio.run(server.generate_image("a cat"))

    assert result == {"outputs": ["/x.png"]}
    cmd = procs[0].cmd
    assert cmd[1:4] == ["--json-stream", "--where", "local"]  # global prefix unchanged
    assert cmd[4:] == [
        "run-template",
        "image_z_image_turbo",
        '--param=57.text="a cat"',
        # Lowered from comfy-cli's 120s default by `generate_image`'s own 60s
        # default budget (`_T2I_DEFAULT_TIMEOUT`); the forwarding is what this
        # test is about and is unaffected.
        "--timeout=60",
        "--host",
        "gpu.example",
        "--port",
        "9001",
    ]


def test_run_template_stream_forwards_host_port(patched_stream, monkeypatch):
    """`run_template(wait=True)` streams from the remote as well."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    procs = patched_stream(_OK_STREAM)

    asyncio.run(server.run_template("image_flux2"))

    assert procs[0].cmd[4:] == [
        "run-template",
        "image_flux2",
        "--timeout=120",
        "--host",
        "gpu.example",
        "--port",
        "9001",
    ]


# --- submit and poll must agree on ONE server ------------------------------


def _target_flags(cmd: list[str]) -> list[str]:
    """The `--host`/`--port` pair a spawned argv carries, or `[]` for none."""
    if "--host" not in cmd:
        return []
    start = cmd.index("--host")
    return cmd[start : start + 4]


@pytest.mark.parametrize("submit_argv", ["generate_image", "run_template"])
def test_submit_then_job_wait_hit_the_same_server(
    patched_run, patched_async_run, monkeypatch, submit_argv
):
    """The end-to-end break: submit and poll must land on the SAME ComfyUI.

    This is the reported failure, not merely "the run happened on the wrong
    machine". `job(action="wait")` goes through the `jobs` verb, which was
    already forwarded, while the submit went through `run-template`, which was
    not — so a client got a `prompt_id` from a LOCAL run and then asked the
    REMOTE queue about it, where it had never been submitted, and got
    `prompt_not_found`. The invariant that has to hold is agreement, so assert
    the two argvs carry the SAME target rather than re-asserting one tool's
    flags.

    The submit runs on the synchronous `_run_comfy` path (`patched_run`); the
    wait poll now runs on the cancellable `_run_comfy_async` path
    (`patched_async_run`), so both forwarders have to be stubbed — and the
    invariant is exactly that `target._with_target` forwards the same target on
    both spawn paths.
    """
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    submit_calls = patched_run(
        envelope(data={"prompt_id": "p1", "status": "completed"})
    )
    poll_procs = patched_async_run(
        envelope(data={"prompt_id": "p1", "status": "completed"})
    )

    if submit_argv == "generate_image":
        submitted = asyncio.run(server.generate_image("a cat", wait=False))
    else:
        submitted = asyncio.run(server.run_template("image_flux2", wait=False))
    polled = asyncio.run(server.job(action="wait", prompt_id=submitted["prompt_id"]))

    assert polled["status"] == "completed"  # no `prompt_not_found`
    assert submit_calls[0]["cmd"][4] == "run-template"
    assert poll_procs[0].cmd[4:7] == ["jobs", "status", "p1"]
    submit_target = _target_flags(submit_calls[0]["cmd"])
    assert submit_target == ["--host", "gpu.example", "--port", "9001"]
    assert submit_target == _target_flags(poll_procs[0].cmd)


# --- server_info surfaces the configured target ----------------------------


def _patch_env_for_server_info(monkeypatch, patched_run):
    """Stub `comfy env` + the version detection so `server_info()` runs offline."""
    patched_run(envelope(data={"running": False}))
    monkeypatch.setattr(server, "MIN_COMFY_CLI_VERSION", None)
    monkeypatch.setattr(server, "_detect_comfy_cli_version", lambda: "1.13.0")


def test_server_info_reports_remote_target(monkeypatch, patched_run):
    _patch_env_for_server_info(monkeypatch, patched_run)
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")

    result = server.server_info()

    assert result["comfy_target"]["host"] == "gpu.example"
    assert result["comfy_target"]["port"] == 9001
    assert result["comfy_target"]["source"] == "COMFYUI_URL"
    # `search_models` forwards the target, so the note must not file it under
    # the tools that describe THIS machine.
    assert (
        "search_models (the remote's model catalog)" in (result["comfy_target"]["note"])
    )
    assert result["running"] is False  # local `comfy env` data still preserved
    assert result["compatibility"]["envelope_schema"] == "envelope/1"


def test_server_info_omits_target_when_local(monkeypatch, patched_run):
    _patch_env_for_server_info(monkeypatch, patched_run)

    result = server.server_info()

    assert "comfy_target" not in result  # no remote configured -> no block


def test_server_info_reports_malformed_target_as_data(monkeypatch, patched_run):
    """A malformed remote config surfaces as a diagnostic field, not a hard failure."""
    _patch_env_for_server_info(monkeypatch, patched_run)
    monkeypatch.setenv("COMFYUI_URL", "https://gpu.example")

    result = server.server_info()

    assert "error" in result["comfy_target"]
    assert "search_models" in result["comfy_target"]["note"]  # it raises too
    assert result["running"] is False  # local `comfy env` data still returned


@pytest.mark.parametrize(
    ("var", "value", "source"),
    [
        ("COMFYUI_URL", "http://gpu.example:9001", "COMFYUI_URL"),
        # An SSH tunnel: loopback address, server on another host. No carve-out.
        ("COMFYUI_URL", "http://127.0.0.1:8188", "COMFYUI_URL"),
        ("COMFY_LOCAL_URL", "http://gpu.example:8188", "COMFY_LOCAL_URL"),
        # The README's documented case: a ComfyUI on THIS machine, other port.
        # It can be the very install `comfy outdated` read, so no "not".
        ("COMFY_LOCAL_URL", "http://127.0.0.1:8189", "COMFY_LOCAL_URL"),
    ],
)
def test_server_info_freshness_says_it_is_this_machine_when_targeted(
    monkeypatch, patched_run, var, value, source
):
    """`comfy outdated` reads the local install; a remote target must not read as its state."""
    _patch_env_for_server_info(monkeypatch, patched_run)
    monkeypatch.setattr(
        server, "_freshness_report", lambda: {"core": {"outdated": True}, "packs": []}
    )
    monkeypatch.setenv(var, value)

    result = server.server_info()

    note = result["freshness"]["target_note"]
    assert "THIS machine" in note and source in note
    # Reports a POSSIBLE divergence; never asserts one it cannot know.
    assert "possibly not" in note and "same install" in note
    assert ", not the ComfyUI" not in note
    assert "node and model checks" not in note  # check_template reads local
    assert "update_comfyui refuses" in note
    assert result["freshness"]["core"] == {"outdated": True}  # payload preserved


def test_server_info_freshness_has_no_target_note_when_local(monkeypatch, patched_run):
    _patch_env_for_server_info(monkeypatch, patched_run)
    monkeypatch.setattr(server, "_freshness_report", lambda: {"core": {}, "packs": []})

    result = server.server_info()

    assert "target_note" not in result["freshness"]


def test_server_info_freshness_malformed_target_does_not_raise(
    monkeypatch, patched_run
):
    _patch_env_for_server_info(monkeypatch, patched_run)
    monkeypatch.setattr(server, "_freshness_report", lambda: {"core": {}, "packs": []})
    monkeypatch.setenv("COMFYUI_URL", "https://gpu.example")

    result = server.server_info()

    assert "error" in result["comfy_target"]
    assert "target_note" not in result["freshness"]


# --- download_model refuses a configured remote ----------------------------
#
# `comfy model download` is not target-aware and never can be from here: it has
# no `--host` / `--port`, it resolves its destination from the workspace of the
# machine running THIS server, and ComfyUI's HTTP surface has no endpoint that
# writes into a models directory. So with a remote configured the download would
# "succeed" onto a disk the remote cannot read, and the run that needed the model
# would fail later on a missing file. It is refused up front instead.


def _download(**kwargs):
    """Drive the async ``download_model`` from these synchronous tests."""
    return asyncio.run(server.download_model("https://hf.co/x.safetensors", **kwargs))


@pytest.mark.parametrize("wait", [True, False])
def test_download_model_refuses_configured_url_target(patched_run, monkeypatch, wait):
    """A COMFYUI_URL remote fails the call, and spawns NOTHING — either `wait`."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_run(envelope(data={"download_id": "a1b2c3d4e5f6"}))

    with pytest.raises(server.ComfyCliError) as excinfo:
        _download(wait=wait)

    message = str(excinfo.value)
    assert "gpu.example:9001" in message  # names the remote that would miss it
    assert "COMFYUI_URL" in message  # ... and which knob selected it
    assert target.REMOTE_SHARED_MODELS_ENV in message  # ... and the way out
    # The guard is only worth anything if it lands BEFORE the submit: a started
    # transfer writes to the wrong disk whatever this call then returns.
    assert calls == []


def test_download_model_refuses_configured_host_target(patched_run, monkeypatch):
    """The COMFYUI_HOST spelling is guarded too, with its default port named."""
    monkeypatch.setenv("COMFYUI_HOST", "gpu.example")
    calls = patched_run(envelope(data={"download_id": "a1b2c3d4e5f6"}))

    with pytest.raises(server.ComfyCliError) as excinfo:
        _download(wait=False)

    message = str(excinfo.value)
    assert f"gpu.example:{target.DEFAULT_COMFYUI_PORT}" in message
    assert "COMFYUI_HOST" in message
    assert target.REMOTE_SHARED_MODELS_ENV in message
    assert calls == []


def test_download_model_refusal_masks_host_userinfo(patched_run, monkeypatch):
    """``COMFYUI_HOST`` is taken verbatim, so its userinfo must not reach the client."""
    monkeypatch.setenv("COMFYUI_HOST", "<user>:<pass>@gpu.example")
    calls = patched_run(envelope(data={"download_id": "a1b2c3d4e5f6"}))

    with pytest.raises(server.ComfyCliError) as excinfo:
        _download(wait=False)

    message = str(excinfo.value)
    assert "<user>" not in message and "<pass>" not in message
    assert f"***@gpu.example:{target.DEFAULT_COMFYUI_PORT}" in message
    assert calls == []


def test_download_model_refusal_brackets_an_ipv6_host(patched_run, monkeypatch):
    """An IPv6 remote is named as ``[host]:port`` so the port does not read as a hextet."""
    monkeypatch.setenv("COMFYUI_URL", "http://[2001:db8::1]:8188")
    calls = patched_run(envelope(data={"download_id": "a1b2c3d4e5f6"}))

    with pytest.raises(server.ComfyCliError) as excinfo:
        _download(wait=False)

    assert "[2001:db8::1]:8188" in str(excinfo.value)
    assert calls == []


def test_download_model_raises_on_malformed_url_target(patched_run, monkeypatch):
    """A malformed remote config fails LOUDLY here, unlike the local-only verbs.

    ``_with_target`` deliberately ignores a malformed ``COMFYUI_URL`` for verbs
    that never touch the remote, so a bad value cannot brick them. This tool is
    the opposite case: the caller asked for a remote, and the whole question the
    guard answers is *which* one — so an unparseable answer is an error, not
    something to shrug off and download locally.
    """
    monkeypatch.setenv("COMFYUI_URL", "https://gpu.example")  # scheme rejected
    calls = patched_run(envelope(data={"download_id": "a1b2c3d4e5f6"}))

    with pytest.raises(server.ComfyCliError, match="scheme"):
        _download(wait=False)

    assert calls == []


def test_download_model_shared_models_optin_downloads_unchanged(
    patched_run, monkeypatch
):
    """The shared-storage opt-in restores TODAY's argv exactly — no target flags.

    `model` is still not target-aware, so the escape hatch must not start
    forwarding `--host` / `--port` to it; it only says "this workspace IS the
    remote's models volume, proceed."
    """
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    monkeypatch.setenv(target.REMOTE_SHARED_MODELS_ENV, "1")
    submit = {"download_id": "a1b2c3d4e5f6", "dest": "/models/x.safetensors"}
    calls = patched_run(envelope(data=submit))

    assert _download(wait=False) == submit

    assert calls[0]["cmd"][4:] == [
        "model",
        "download",
        "--url",
        "https://hf.co/x.safetensors",
        "--background",
    ]


def test_download_model_shared_models_optin_ignores_malformed_target(
    patched_run, monkeypatch
):
    """Opted in, the target is never resolved — so a malformed one cannot raise.

    The opt-in means "behave exactly as an unconfigured install does", and an
    unconfigured `download_model` ignores `COMFYUI_URL` entirely.
    """
    monkeypatch.setenv("COMFYUI_URL", "https://gpu.example")  # scheme rejected
    monkeypatch.setenv(target.REMOTE_SHARED_MODELS_ENV, "1")
    calls = patched_run(envelope(data={"download_id": "a1b2c3d4e5f6"}))

    _download(wait=False)

    assert calls[0]["cmd"][4] == "model"


@pytest.mark.parametrize("value", ["", "0", "false", "no", "maybe", " "])
def test_download_model_shared_models_optin_fails_closed(
    patched_run, monkeypatch, value
):
    """Anything but a recognized truthy value leaves the guard ARMED.

    A typo'd opt-in must not silently land a multi-GB checkpoint on the wrong
    machine — the failure names the value to set.
    """
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    monkeypatch.setenv(target.REMOTE_SHARED_MODELS_ENV, value)
    calls = patched_run(envelope(data={"download_id": "a1b2c3d4e5f6"}))

    with pytest.raises(server.ComfyCliError, match="LOCAL-ONLY"):
        _download(wait=False)

    assert calls == []


@pytest.mark.parametrize("value", ["1", "true", "TRUE", " yes ", "on"])
def test_download_model_shared_models_optin_spellings(patched_run, monkeypatch, value):
    """The documented `1` plus the obvious synonyms, case- and space-insensitive."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    monkeypatch.setenv(target.REMOTE_SHARED_MODELS_ENV, value)
    calls = patched_run(envelope(data={"download_id": "a1b2c3d4e5f6"}))

    _download(wait=False)

    assert calls[0]["cmd"][4] == "model"


def test_download_model_unconfigured_is_unchanged(patched_run):
    """No remote configured -> byte-identical to today (the guard is a no-op)."""
    submit = {"download_id": "a1b2c3d4e5f6", "dest": "/models/x.safetensors"}
    calls = patched_run(envelope(data=submit))

    assert _download(wait=False) == submit

    assert calls[0]["cmd"][4:] == [
        "model",
        "download",
        "--url",
        "https://hf.co/x.safetensors",
        "--background",
    ]


def test_download_lifecycle_tools_are_not_guarded(patched_run, monkeypatch):
    """status / wait / cancel manage an ALREADY-submitted local download.

    Those ids only exist because a download was submitted on this machine while
    it was allowed to be, so guarding them would strand a transfer mid-flight —
    unpollable and uncancellable — the moment a remote was configured.
    """
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_run(envelope(data={"status": "completed"}))

    server.download(action="status", download_id="a1b2c3d4e5f6")
    server.download(action="wait", download_id="a1b2c3d4e5f6", timeout_seconds=1.0)
    server.download(action="cancel", download_id="a1b2c3d4e5f6")

    assert [call["cmd"][4:6] for call in calls] == [
        ["model", "download-status"],
        ["model", "download-status"],
        ["model", "download-cancel"],
    ]


# --- stop_comfyui caveats "nothing recorded" with a configured remote ------
#
# `comfy stop` consults only comfy-cli's registry of BACKGROUND launches on THIS
# machine, so with a remote configured its "No ComfyUI is running in the
# background" reads as a FALSE verdict on the remote the run/job tools submit to.
# The local stop still runs — a local background server and a loopback/tunnel
# target both need it — and only that one answer is caveated, naming the
# configured target as unchecked. (restart_comfyui refuses a configured remote up
# front; only a lone COMFYUI_PORT reaches its stop half with a note attached.)

_NOTHING_RECORDED = "No ComfyUI is running in the background."


def test_stop_nothing_recorded_names_configured_url_target_unchecked(
    patched_plain_run, monkeypatch
):
    """A COMFYUI_URL remote turns "not running" into "local registry only"."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_plain_run(1, stdout=_NOTHING_RECORDED)

    with pytest.raises(server.ComfyCliError) as excinfo:
        server.stop_comfyui()

    message = str(excinfo.value)
    assert _NOTHING_RECORDED in message  # comfy-cli's own verdict, kept
    assert "COMFYUI_URL is set to gpu.example:9001" in message
    assert "did NOT check" in message
    assert "not a verdict that the configured ComfyUI is down" in message
    # Structure carried across, so restart_comfyui still reads it as benign.
    assert excinfo.value.no_envelope is True
    assert excinfo.value.returncode == 1
    assert errors._is_no_recorded_server(excinfo.value)
    assert calls[0]["cmd"][4:] == ["stop"]  # the local stop really ran


def test_stop_nothing_recorded_names_configured_host_target(
    patched_plain_run, monkeypatch
):
    """The COMFYUI_HOST spelling is named too, with its default port."""
    monkeypatch.setenv("COMFYUI_HOST", "gpu.example")
    patched_plain_run(1, stdout=_NOTHING_RECORDED)

    with pytest.raises(server.ComfyCliError) as excinfo:
        server.stop_comfyui()

    assert f"COMFYUI_HOST is set to gpu.example:{target.DEFAULT_COMFYUI_PORT}" in str(
        excinfo.value
    )


def test_stop_with_remote_configured_still_stops_local_server(
    patched_plain_run, monkeypatch
):
    """A recorded LOCAL background server is still stopped, uncaveated."""
    monkeypatch.setenv("COMFYUI_URL", "http://127.0.0.1:8188")  # e.g. a tunnel
    calls = patched_plain_run(0, stderr="Stopped ComfyUI server (pid 42).")

    result = server.stop_comfyui()

    assert result["ok"] is True
    assert result["action"] == "stop"
    assert "note" not in result["message"]
    assert calls[0]["cmd"][4:] == ["stop"]


def test_stop_other_failures_are_not_caveated(patched_plain_run, monkeypatch):
    """Only the "nothing recorded" answer is about the registry; others pass as-is."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    patched_plain_run(1, stderr="Permission denied killing pid 42")

    with pytest.raises(server.ComfyCliError) as excinfo:
        server.stop_comfyui()

    assert "gpu.example" not in str(excinfo.value)


def test_stop_malformed_target_does_not_brick_local_stop(
    patched_plain_run, monkeypatch
):
    """A malformed config never blocks the LOCAL stop, which ignores it anyway."""
    monkeypatch.setenv("COMFYUI_URL", "https://gpu.example")  # scheme rejected
    calls = patched_plain_run(0, stderr="Stopped ComfyUI server (pid 42).")

    assert server.stop_comfyui()["ok"] is True
    assert calls[0]["cmd"][4:] == ["stop"]


def test_stop_malformed_target_is_named_on_nothing_recorded(
    patched_plain_run, monkeypatch
):
    """... but on "nothing recorded" the typo is named, not read as unconfigured."""
    monkeypatch.setenv("COMFYUI_URL", "https://gpu.example")
    patched_plain_run(1, stdout=_NOTHING_RECORDED)

    with pytest.raises(server.ComfyCliError) as excinfo:
        server.stop_comfyui()

    message = str(excinfo.value)
    assert "set but invalid" in message
    assert "scheme" in message
    assert errors._is_no_recorded_server(excinfo.value)


def test_stop_note_masks_userinfo_in_host(patched_plain_run, monkeypatch):
    """A credential written into COMFYUI_HOST is not echoed raw in the note."""
    monkeypatch.setenv("COMFYUI_HOST", "<user>:<sekret>@gpu.example")
    patched_plain_run(1, stdout=_NOTHING_RECORDED)

    with pytest.raises(server.ComfyCliError) as excinfo:
        server.stop_comfyui()

    assert "<sekret>" not in str(excinfo.value)
    assert "***@gpu.example" in str(excinfo.value)


def test_stop_unconfigured_nothing_recorded_is_unchanged(patched_plain_run):
    """No remote configured -> the SAME error object comfy-cli's verdict raised."""
    patched_plain_run(1, stdout=_NOTHING_RECORDED)

    with pytest.raises(server.ComfyCliError) as excinfo:
        server.stop_comfyui()

    assert "note:" not in str(excinfo.value)
    assert excinfo.value.__cause__ is None  # re-raised, not re-wrapped


def test_restart_with_lone_port_reads_noted_stop_as_benign(
    patched_plain_run, monkeypatch
):
    """A lone COMFYUI_PORT passes the restart guard; the noted stop stays benign."""
    monkeypatch.delenv("COMFYUI_URL", raising=False)
    monkeypatch.delenv("COMFYUI_HOST", raising=False)
    monkeypatch.setenv("COMFYUI_PORT", "8189")
    calls = patched_plain_run(1, stdout=_NOTHING_RECORDED)
    launched = []
    monkeypatch.setattr(
        server, "_launch_comfyui_sync", lambda args: launched.append(args) or {}
    )

    assert target._reject_remote_restart() is None
    with pytest.raises(server.ComfyCliError) as excinfo:
        server.stop_comfyui()
    assert "set but invalid" in str(excinfo.value)  # the note really attaches
    assert server._restart_comfyui_locked(["--cpu"]) == {}

    assert [c["cmd"][4:] for c in calls] == [["stop"], ["stop"]]
    assert launched == [["--cpu"]]


# --- restart_comfyui refuses a configured remote ---------------------------
#
# `restart_comfyui` composes `comfy stop` + `comfy launch`, neither of which
# takes a `--host` / `--port`: they only manage the ComfyUI process comfy-cli
# started on THIS machine. So with a remote configured the call would kill and
# relaunch the LOCAL server while the configured remote was left untouched, and
# (per the reported failure) report success for the wrong machine. It is refused
# up front instead, exactly like `download_model` — the untracked-kill gate's
# own remote skip (test_untracked_kill.py) is never even reached.


def _restart(**kwargs):
    """Drive the async ``restart_comfyui`` tool from these synchronous tests."""
    return asyncio.run(server.restart_comfyui(**kwargs))


def test_restart_comfyui_refuses_configured_url_target(patched_run, monkeypatch):
    """A COMFYUI_URL remote fails the call, and spawns NOTHING."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_run(envelope(data={"pid": 99, "port": 9001}))

    with pytest.raises(server.ComfyCliError) as excinfo:
        _restart()

    message = str(excinfo.value)
    assert "LOCAL-ONLY" in message  # says it can only manage a local process
    assert "gpu.example:9001" in message  # names the remote that was NOT touched
    assert "COMFYUI_URL" in message  # ... and which knob selected it
    assert "NOT touched" in message  # ... and that the remote was left alone
    # The guard is only worth anything if it lands BEFORE any stop/launch: a
    # killed local server is not undoable whatever the call then returns.
    assert calls == []


def test_restart_comfyui_refuses_configured_host_target(patched_run, monkeypatch):
    """The COMFYUI_HOST spelling is guarded too, with its default port named."""
    monkeypatch.setenv("COMFYUI_HOST", "gpu.example")
    calls = patched_run(envelope(data={"pid": 99, "port": 8188}))

    with pytest.raises(server.ComfyCliError) as excinfo:
        _restart()

    message = str(excinfo.value)
    assert f"gpu.example:{target.DEFAULT_COMFYUI_PORT}" in message
    assert "COMFYUI_HOST" in message
    assert calls == []


def test_restart_comfyui_raises_on_malformed_url_target(patched_run, monkeypatch):
    """A malformed remote config fails LOUDLY here, same as ``download_model``.

    The caller asked for a remote, and the whole question the guard answers is
    *which* one — so an unparseable answer is an error, not something to shrug
    off and restart the local server. Unlike the local-only verbs (env / stop /
    logs), which ignore a malformed ``COMFYUI_URL`` (see
    ``test_local_only_verb_survives_malformed_config``), this destructive tool
    refuses rather than act on the wrong machine.
    """
    monkeypatch.setenv("COMFYUI_URL", "https://gpu.example")  # scheme rejected
    calls = patched_run(envelope(data={"pid": 99, "port": 8188}))

    with pytest.raises(server.ComfyCliError, match="scheme"):
        _restart()

    assert calls == []


def test_restart_comfyui_refusal_masks_host_userinfo(patched_run, monkeypatch):
    """``COMFYUI_HOST`` is taken verbatim, so its userinfo must not reach the client."""
    monkeypatch.setenv("COMFYUI_HOST", "<user>:<pass>@gpu.example")
    calls = patched_run(envelope(data={"pid": 99, "port": 8188}))

    with pytest.raises(server.ComfyCliError) as excinfo:
        _restart()

    message = str(excinfo.value)
    assert "<user>" not in message and "<pass>" not in message
    assert f"***@gpu.example:{target.DEFAULT_COMFYUI_PORT}" in message
    assert calls == []


def test_restart_comfyui_refusal_brackets_an_ipv6_host(patched_run, monkeypatch):
    """An IPv6 remote is named as ``[host]:port`` so the port does not read as a hextet."""
    monkeypatch.setenv("COMFYUI_URL", "http://[2001:db8::1]:8188")
    calls = patched_run(envelope(data={"pid": 99, "port": 8188}))

    with pytest.raises(server.ComfyCliError) as excinfo:
        _restart()

    assert "[2001:db8::1]:8188" in str(excinfo.value)
    assert calls == []


def test_restart_comfyui_reject_guard_ignores_a_lone_port(monkeypatch):
    """A port alone selects no remote, so it must not brick a LOCAL restart."""
    monkeypatch.delenv("COMFYUI_URL", raising=False)
    monkeypatch.delenv("COMFYUI_HOST", raising=False)
    monkeypatch.setenv("COMFYUI_PORT", "8189")

    assert target._reject_remote_restart() is None


def test_restart_comfyui_reject_guard_is_a_no_op_when_unconfigured():
    """No remote configured -> the guard returns without raising (byte-identical).

    The full local restart path (stop + launch, and the untracked-kill gate) is
    covered by ``test_untracked_kill.py``; here we pin only that the new guard
    itself does nothing when no remote is set.
    """
    assert target._reject_remote_restart() is None


# --- launch_comfyui refuses a configured remote ----------------------------
#
# `comfy launch` is LOCAL-ONLY — it takes no `--host` / `--port` and always
# spawns ComfyUI on the machine running THIS server. So with a remote configured,
# a launch would start a SECOND local process while the configured remote is
# never (re)started, reporting an unqualified success that hides the swap. It is
# refused up front with a structured verdict instead, so a caller can branch on
# `launched` rather than parse a free-text message.


def _launch(*args, **kwargs):
    """Drive the async ``launch_comfyui`` tool from these synchronous tests."""
    return asyncio.run(server.launch_comfyui(*args, **kwargs))


def test_launch_refuses_configured_url_target(patched_run, monkeypatch):
    """A COMFYUI_URL remote yields a structured refusal and spawns NOTHING."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_run(envelope(data={"pid": 42}))

    result = _launch()

    # The explicit, branchable field the ticket requires: a caller does not have
    # to scrape prose to learn no local process ran.
    assert result["ok"] is False
    assert result["launched"] is False
    assert result["reason"] == "remote_target_configured"
    assert result["remote_target"] == {
        "host": "gpu.example",
        "port": 9001,
        "source": "COMFYUI_URL",
    }
    message = result["message"]
    assert "gpu.example:9001" in message  # names the remote it will not touch
    assert "COMFYUI_URL" in message  # ... and which knob selected it
    assert "No local process was spawned" in message
    # The whole point of the guard: it lands BEFORE the spawn.
    assert calls == []


def test_launch_refuses_configured_host_target(patched_run, monkeypatch):
    """The COMFYUI_HOST spelling is guarded too, with its default port named."""
    monkeypatch.setenv("COMFYUI_HOST", "gpu.example")
    calls = patched_run(envelope(data={"pid": 42}))

    result = _launch()

    assert result["launched"] is False
    assert result["remote_target"] == {
        "host": "gpu.example",
        "port": target.DEFAULT_COMFYUI_PORT,
        "source": "COMFYUI_HOST",
    }
    assert f"gpu.example:{target.DEFAULT_COMFYUI_PORT}" in result["message"]
    assert calls == []


def test_launch_refusal_precedes_the_network_exposure_gate(patched_run, monkeypatch):
    """With a remote configured, the refusal wins over the exposure consent gate.

    A bare-`--listen` launch on an unpromptable client normally RAISES for
    missing consent. With a remote configured there is no local launch to expose,
    so the remote refusal must land first — returned, not raised — and still
    spawn nothing.
    """
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_run(envelope(data={"pid": 42}))

    result = _launch(["--listen"], ctx=None)

    assert result["launched"] is False
    assert result["reason"] == "remote_target_configured"
    assert calls == []


def test_launch_raises_on_malformed_url_target(patched_run, monkeypatch):
    """A malformed remote config fails LOUDLY, never silently launching locally.

    Same posture as ``download_model``: the caller asked for a remote, so an
    unparseable value is an error rather than something to shrug off and launch
    a local process instead.
    """
    monkeypatch.setenv("COMFYUI_URL", "https://gpu.example")  # scheme rejected
    calls = patched_run(envelope(data={"pid": 42}))

    with pytest.raises(server.ComfyCliError, match="scheme"):
        _launch()

    assert calls == []


def test_launch_refusal_masks_userinfo_in_host(patched_run, monkeypatch):
    """A credential written into COMFYUI_HOST is not echoed raw in the refusal."""
    monkeypatch.setenv("COMFYUI_HOST", "<user>:<sekret>@gpu.example")
    calls = patched_run(envelope(data={"pid": 42}))

    result = _launch()

    assert "<sekret>" not in result["message"]
    assert "<sekret>" not in result["remote_target"]["host"]
    assert result["remote_target"]["host"] == "***@gpu.example"
    assert calls == []


def test_launch_lone_port_launches_locally(patched_run, monkeypatch):
    """A lone COMFYUI_PORT selects no remote, so it must not brick the launch.

    It is also what unsetting only COMFYUI_HOST — the refusal's own advice —
    leaves behind from a HOST + PORT setup, so that advice has to land here.
    """
    monkeypatch.setenv("COMFYUI_PORT", "9001")
    calls = patched_run(envelope(data={"pid": 42}))

    assert _launch() == {"pid": 42}

    assert calls[0]["cmd"][4:] == ["launch", "--background"]


def test_launch_refuses_host_with_port_target(patched_run, monkeypatch):
    """COMFYUI_HOST + COMFYUI_PORT is refused with the configured port named."""
    monkeypatch.setenv("COMFYUI_HOST", "gpu.example")
    monkeypatch.setenv("COMFYUI_PORT", "9001")
    calls = patched_run(envelope(data={"pid": 42}))

    result = _launch()

    assert result["launched"] is False
    assert result["remote_target"]["port"] == 9001
    assert calls == []


def test_launch_unconfigured_is_unchanged(patched_run):
    """No remote configured -> byte-identical to today (the guard is a no-op)."""
    calls = patched_run(envelope(data={"pid": 42}))

    assert _launch() == {"pid": 42}

    assert calls[0]["cmd"][4:] == ["launch", "--background"]


# --- system_stats / free_memory annotate a configured remote ---------------
#
# `comfy system-stats` and `comfy free` take no `--host` / `--port` (only
# `--where`), so they read and free whichever ComfyUI comfy-cli itself targets
# while `run_workflow` submits to the configured remote. That divergence is a
# WARNING, not an error — freeing local VRAM while running remote is legitimate
# (the local-LLM coexistence recipe) — so the payload gains a `comfy_target_note`
# rather than the call failing.

_STATS = {
    "devices": [{"name": "cuda:0", "vram_free": 11_000_000_000}],
    "system": {"ram_free": 30_000_000_000, "comfyui_version": "0.3.0"},
}


def test_system_stats_annotates_configured_remote(patched_run, monkeypatch):
    """The note names the remote the RUN tools use; the stats themselves are intact."""
    monkeypatch.setenv("COMFYUI_HOST", "gpu.example")
    patched_run(envelope(data=_STATS))

    result = server.system_stats()

    note = result["comfy_target_note"]
    assert note["host"] == "gpu.example"
    assert note["port"] == target.DEFAULT_COMFYUI_PORT
    assert note["source"] == "COMFYUI_HOST"
    assert "NOT necessarily the host/port above" in note["note"]
    # Annotation only — comfy-cli's own payload is passed through untouched.
    assert result["devices"] == _STATS["devices"]
    assert result["system"] == _STATS["system"]


def test_target_note_does_not_adjudicate_same_machine(patched_run, monkeypatch):
    """A loopback target is annotated too, and the note asserts no verdict.

    The note REPORTS the divergence rather than resolving it: a configured host
    may well be this box, and this server cannot tell (no local hostname or
    interface addresses, and a loopback host can be a tunnel to a remote GPU).
    Suppressing the key for loopback would trade a false alarm for a silent
    miss, so it stays — carrying the host/port for the caller to judge, and
    never claiming the numbers are "the local machine's".
    """
    monkeypatch.setenv("COMFYUI_HOST", "127.0.0.1")
    monkeypatch.setenv("COMFYUI_PORT", "8189")
    patched_run(envelope(data=_STATS))

    note = server.system_stats()["comfy_target_note"]

    assert (note["host"], note["port"]) == ("127.0.0.1", 8189)
    assert "same machine when that host resolves to THIS box" in note["note"]


def test_target_note_masks_credentials_in_the_host(patched_run, monkeypatch):
    """`COMFYUI_HOST` is taken verbatim, so userinfo must not reach the payload.

    Only the `COMFYUI_URL` path runs through `urlparse().hostname`, which drops
    userinfo on its own; a URL-style `COMFYUI_HOST` carries it straight into the
    resolved tuple. Every place that echoes the host back masks it.
    """
    monkeypatch.setenv("COMFYUI_HOST", "<user>:<token>@gpu.example")
    patched_run(envelope(data=_STATS))

    note = server.system_stats()["comfy_target_note"]

    assert note["host"] == "***@gpu.example"
    assert "<token>" not in json.dumps(note)


def test_free_memory_annotates_configured_remote(patched_run, monkeypatch):
    """`free` gets the same note alongside comfy-cli's `requested` acknowledgement."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    ack = {"requested": {"unload_models": True}, "note": "queued"}
    patched_run(envelope(data=ack))

    result = server.free_memory()

    assert result["comfy_target_note"]["host"] == "gpu.example"
    assert result["comfy_target_note"]["port"] == 9001
    assert result["comfy_target_note"]["source"] == "COMFYUI_URL"
    assert result["requested"] == ack["requested"]
    assert result["note"] == "queued"  # comfy-cli's own `note` is not overwritten


def test_resource_tools_unconfigured_are_byte_identical(patched_run):
    """No remote configured -> no key, and the payload is exactly what comfy-cli sent."""
    patched_run(envelope(data=_STATS))
    assert server.system_stats() == _STATS

    ack = {"requested": {"unload_models": True}}
    patched_run(envelope(data=ack))
    assert server.free_memory() == ack


def test_resource_tools_report_a_malformed_target(patched_run, monkeypatch):
    """A malformed remote config is reported in the note, never raised.

    Two contracts at once. The call must still succeed — same one `_with_target`
    honors for the local-only verbs: the caller never asked these two to reach
    the remote. But the key must not simply VANISH either, because "no key" is
    defined to mean "nothing configured", and a typo is the one thing that
    reading must never be confused with. So it takes the error shape
    `server_info` uses for the same breakage.
    """
    monkeypatch.setenv("COMFYUI_URL", "https://gpu.example")  # scheme rejected

    patched_run(envelope(data=_STATS))
    stats = server.system_stats()

    note = stats["comfy_target_note"]
    assert "scheme 'https' is not supported" in note["error"]
    assert "malformed" in note["note"]
    assert "host" not in note  # nothing resolved, so nothing to name
    assert {k: v for k, v in stats.items() if k != "comfy_target_note"} == _STATS

    ack = {"requested": {"unload_models": True}}
    patched_run(envelope(data=ack))
    assert "error" in server.free_memory()["comfy_target_note"]


def test_malformed_target_note_masks_credentials(patched_run, monkeypatch):
    """The error text echoes the offending value, so it is masked there too."""
    monkeypatch.setenv("COMFYUI_URL", "https://<user>:<token>@gpu.example")
    patched_run(envelope(data=_STATS))

    note = server.system_stats()["comfy_target_note"]

    assert "***@gpu.example" in note["error"]
    assert "<token>" not in json.dumps(note)


def test_resource_tools_pass_through_foreign_payload_shapes(patched_run, monkeypatch):
    """A payload that isn't a dict is returned untouched, not reshaped.

    Mirrors `_drop_cloud_jobs`: a comfy-cli that answers with some other shape is
    handed to the caller as-is rather than wrapped to make room for the note.
    """
    monkeypatch.setenv("COMFYUI_HOST", "gpu.example")

    patched_run(envelope(data=["not", "a", "dict"]))
    assert server.system_stats() == ["not", "a", "dict"]

    patched_run(envelope(data="ok"))
    assert server.free_memory() == "ok"


def test_resource_tools_do_not_clobber_a_colliding_key(patched_run, monkeypatch):
    """If comfy-cli ever emitted the key itself, ITS value wins — never overwritten."""
    monkeypatch.setenv("COMFYUI_HOST", "gpu.example")
    payload = {"devices": [], "comfy_target_note": "comfy-cli's own"}
    patched_run(envelope(data=payload))

    assert server.system_stats() == payload


# --- ...and the ERROR path carries the same provenance ----------------------
#
# The note above only reaches a caller when the call SUCCEEDS, and with a remote
# configured the failing case is the common one: neither verb takes
# `--host`/`--port`, so with no local ComfyUI running they raise comfy-cli's bare
# `server_not_running` while the configured remote is up and serving the run/job
# tools fine. Unannotated, that reads as "the remote is down" and an agent
# abandons a `run_workflow` that would have worked.

# Hand-built rather than `envelope(ok=False, error=…)`: that builder carries
# EITHER an error or a `data` payload, and the shape needed here is the one
# `ComfyCliError.data` exists for — a failed envelope that still has a payload —
# so the structured-field test below has a non-default `data` to prove survives.
_FAILED_ENVELOPE = {
    "type": "envelope",
    "ok": False,
    "error": {"code": "server_not_running", "message": "ComfyUI not running"},
    "data": {"probe": "partial"},
}

_NO_VERB_REPLY = {
    "system_stats": (
        2,
        "",
        "Usage: comfy [OPTIONS] COMMAND\nNo such command 'system-stats'.",
    ),
    "free_memory": (2, "", "Usage: comfy [OPTIONS] COMMAND\nNo such command 'free'."),
}


@pytest.mark.parametrize("tool", ["system_stats", "free_memory"])
def test_resource_tool_errors_name_the_configured_target(
    patched_run, monkeypatch, tool
):
    """A raised error says WHICH ComfyUI it is (not) about, and keeps its own text."""
    monkeypatch.setenv("COMFYUI_HOST", "gpu.example")
    monkeypatch.setenv("COMFYUI_PORT", "9001")
    patched_run(_FAILED_ENVELOPE)

    with pytest.raises(server.ComfyCliError) as excinfo:
        getattr(server, tool)()

    message = str(excinfo.value)
    # comfy-cli's own verdict is still the primary text — the note is additive.
    assert "server_not_running" in message
    assert "gpu.example:9001" in message
    assert "COMFYUI_HOST" in message
    # "not AIMED at" is the claim this server can actually make — see the note
    # in `_target_provenance_suffix`; asserting it here keeps a future reword
    # from quietly upgrading it back into a claim about reachability.
    assert "was NOT aimed at it" in message
    # ...and it does not adjudicate, exactly as the success-path note does not.
    assert "may or may not be the same machine" in message
    assert "no evidence about it" in message


@pytest.mark.parametrize("tool", ["system_stats", "free_memory"])
def test_resource_tool_missing_verb_error_also_carries_the_target(
    patched_run, monkeypatch, tool
):
    """The upgrade hint and the provenance note coexist — neither replaces the other.

    A comfy-cli too old for the verb AND a configured remote are independent
    facts, and the caller needs both: the one-command fix, and the fact that
    fixing it still would not have probed the remote.
    """
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    returncode, stdout, stderr = _NO_VERB_REPLY[tool]
    patched_run(stdout, returncode=returncode, stderr=stderr)

    with pytest.raises(server.ComfyCliError) as excinfo:
        getattr(server, tool)()

    message = str(excinfo.value)
    assert "pip install -U comfy-cli" in message  # the hint survived
    assert "gpu.example:9001" in message  # ...and gained the provenance
    assert "COMFYUI_URL" in message
    # The raw Click usage dump the hint replaces still must not leak through.
    assert "No such command" not in message


@pytest.mark.parametrize(
    "tool, argv",
    [
        ("system_stats", "system-stats"),
        ("free_memory", "free --unload-models --free-memory"),
    ],
)
def test_resource_tool_errors_unconfigured_are_byte_identical(patched_run, tool, argv):
    """Nothing configured -> the message is exactly what it was before this note.

    The empty-suffix path must re-raise the SAME error object, so the local
    default is untouched: full equality, not a substring.
    """
    patched_run(_FAILED_ENVELOPE)

    with pytest.raises(server.ComfyCliError) as excinfo:
        getattr(server, tool)()

    assert str(excinfo.value) == (
        f"comfy {argv} failed [server_not_running]: ComfyUI not running"
    )


@pytest.mark.parametrize("tool", ["system_stats", "free_memory"])
def test_resource_tool_errors_report_a_malformed_target(patched_run, monkeypatch, tool):
    """A broken config annotates the error; it never REPLACES comfy-cli's own.

    Same fail-soft rule the success-path note follows: these two verbs never
    touch the remote, so a typo in `COMFYUI_URL` must not change what they fail
    with — only add that a target is configured-but-unreadable, which "no note
    at all" would have read as "nothing configured".
    """
    monkeypatch.setenv("COMFYUI_URL", "::/bad")
    patched_run(_FAILED_ENVELOPE)

    with pytest.raises(server.ComfyCliError) as excinfo:
        getattr(server, tool)()

    message = str(excinfo.value)
    assert message.startswith("comfy ")
    assert "[server_not_running]: ComfyUI not running" in message
    assert "COMFYUI_PORT) is set but invalid" in message
    # `_comfy_target`'s OWN message is interpolated, not just the static note —
    # it is the only part that says which variable and what is wrong with it.
    assert "COMFYUI_URL is malformed: '::/bad'" in message


@pytest.mark.parametrize("tool", ["system_stats", "free_memory"])
def test_resource_tool_errors_mask_credentials_in_the_host(
    patched_run, monkeypatch, tool
):
    """`COMFYUI_HOST` is verbatim, so userinfo must not ride out on the error either.

    Mirrors `test_target_note_masks_credentials_in_the_host`: the error message
    reaches the model's context (and any transcript of it) exactly as the
    payload note does.

    The token carries a `/` on purpose. `_redact_target_host` used to defer to
    `textutil._redact_url`, which stops inspecting at the first `/` because in a
    URL that is where the path starts — so a base64-ish token (they routinely
    contain `/`) put the `@` outside the inspected slice and came back in full.
    A bare host has no path, so every `@` in it is userinfo.
    """
    monkeypatch.setenv("COMFYUI_HOST", "<user>:<tok/en>@gpu.example")
    patched_run(_FAILED_ENVELOPE)

    with pytest.raises(server.ComfyCliError) as excinfo:
        getattr(server, tool)()

    message = str(excinfo.value)
    assert "***@gpu.example" in message
    assert "<tok/en>" not in message


@pytest.mark.parametrize("tool", ["system_stats", "free_memory"])
def test_resource_tool_errors_keep_their_structured_fields(
    patched_run, monkeypatch, tool
):
    """Rewriting the message must not decay the error's structured provenance.

    `code` / `no_envelope` / `returncode` are what callers branch on instead of
    string-matching, so the annotated error carries the originals rather than a
    fresh set of defaults. The fixture's failed envelope carries a `data`
    payload so that attribute is compared at a NON-default value — equality
    against a `None` both sides share would hold even if the rewrite dropped it.
    (`timed_out` gets the same treatment in the timeout test below, which is the
    only path that can set it.)
    """
    patched_run(_FAILED_ENVELOPE)
    with pytest.raises(server.ComfyCliError) as bare:
        getattr(server, tool)()

    monkeypatch.setenv("COMFYUI_HOST", "gpu.example")
    patched_run(_FAILED_ENVELOPE)
    with pytest.raises(server.ComfyCliError) as annotated:
        getattr(server, tool)()

    for attr in ("code", "no_envelope", "returncode", "timed_out", "data"):
        assert getattr(annotated.value, attr) == getattr(bare.value, attr)
    assert annotated.value.code == "server_not_running"
    assert annotated.value.data == {"probe": "partial"}  # not a shared default


@pytest.mark.parametrize("tool", ["system_stats", "free_memory"])
def test_resource_tool_timeout_keeps_the_note_and_its_timed_out_flag(
    patched_run, monkeypatch, tool
):
    """A timeout is a verdict from a child that ran, so it is annotated too.

    And `timed_out` — the one attribute the envelope fixtures leave at its
    default on both sides — has to survive the rewrite: `job(action="wait")`
    branches on it instead of matching the message.
    """
    monkeypatch.setenv("COMFYUI_HOST", "gpu.example")
    patched_run(
        "", raises=subprocess.TimeoutExpired(cmd=[server.COMFY_BIN], timeout=60.0)
    )

    with pytest.raises(server.ComfyCliError) as excinfo:
        getattr(server, tool)()

    assert excinfo.value.timed_out is True
    assert "gpu.example:8188" in str(excinfo.value)


@pytest.mark.parametrize("tool", ["system_stats", "free_memory"])
def test_resource_tool_errors_skip_the_note_when_comfy_cli_never_ran(
    patched_run, monkeypatch, tool
):
    """A missing comfy-cli is about no ComfyUI at all, so it is raised untouched.

    The note tells the caller not to read the failure as a verdict on the
    configured target, which implies the submit tools are unaffected. That is
    true of a dispatched verb's failure and false of every failure raised before
    a verb ran: `run_workflow` shells out to the same absent binary and dies the
    same way. Appending it there would send an agent to retry against a remote
    it equally cannot reach.
    """
    monkeypatch.setenv("COMFYUI_HOST", "gpu.example")
    patched_run(_FAILED_ENVELOPE)
    # After `patched_run`, so it overrides the fixture's resolvable stub.
    monkeypatch.setattr(server.shutil, "which", lambda _: None)
    # Keep the message the PATH one on every runner: on macOS `_require_comfy_bin`
    # would otherwise probe for a TCC denial, which depends on the real PATH.
    monkeypatch.setattr(server.tcc, "_is_macos", lambda: False)

    with pytest.raises(server.ComfyCliError) as excinfo:
        getattr(server, tool)()

    message = str(excinfo.value)
    assert "not found on PATH" in message
    assert "gpu.example" not in message
    assert "note:" not in message


@pytest.mark.parametrize("tool", ["system_stats", "free_memory"])
def test_resource_tool_error_note_brackets_an_ipv6_target(
    patched_run, monkeypatch, tool
):
    """An IPv6 target is re-bracketed so the port is not read as a final hextet.

    `_comfy_target` hands back the bracket-free host every other consumer wants
    (the payload note keeps host and port as separate keys), but this note joins
    the two into one string — where `2001:db8::1:8188` is ambiguous.
    """
    monkeypatch.setenv("COMFYUI_HOST", "[2001:db8::1]")
    monkeypatch.setenv("COMFYUI_PORT", "8188")
    patched_run(_FAILED_ENVELOPE)

    with pytest.raises(server.ComfyCliError) as excinfo:
        getattr(server, tool)()

    assert "[2001:db8::1]:8188" in str(excinfo.value)


@pytest.mark.parametrize("tool", ["system_stats", "free_memory"])
def test_resource_tool_malformed_target_error_redacts_a_query_secret(
    patched_run, monkeypatch, tool
):
    """A token in the query string is masked, not just `user:pass@` userinfo.

    An auth-proxied ComfyUI is routinely addressed as `https://host/?token=…`,
    and a value written that way is echoed back the moment `_comfy_target`
    rejects it — here for the `https` scheme, which is how such a proxy is
    usually reached. The host is the whole diagnostic, so the query goes out as
    a placeholder.
    """
    monkeypatch.setenv("COMFYUI_URL", "https://gpu.example:8188/?token=<sekret>")
    patched_run(_FAILED_ENVELOPE)

    with pytest.raises(server.ComfyCliError) as excinfo:
        getattr(server, tool)()

    message = str(excinfo.value)
    assert "<sekret>" not in message
    assert "?<redacted>" in message  # ...but the user still sees they wrote one


# --- install_node: LOCAL-ONLY, refused with a remote configured --------------


def _install(**kwargs):
    """Drive the async ``install_node`` tool from these synchronous tests."""
    return asyncio.run(server.install_node(**kwargs))


@pytest.mark.parametrize(
    ("var", "value"),
    [
        ("COMFYUI_URL", "http://gpu.example:9001"),
        ("COMFYUI_URL", "http://127.0.0.1:8188"),  # SSH tunnel
        ("COMFY_LOCAL_URL", "http://127.0.0.1:8189"),
    ],
)
def test_install_node_all_under_target_does_not_advise_update_comfyui(
    patched_run, monkeypatch, var, value
):
    """`names=["all"]` must not send the agent to update_comfyui, which refuses here."""
    monkeypatch.setenv(var, value)
    calls = patched_run(envelope(data={"installed": []}))

    with pytest.raises(server.ComfyCliError) as excinfo:
        _install(names=["all"], confirm_install=True)

    message = str(excinfo.value)
    assert "LOCAL-ONLY" in message
    assert "update_comfyui" not in message
    assert calls == []


def test_install_node_refuses_configured_url_target(patched_run, monkeypatch):
    """A COMFYUI_URL remote fails the call before any prompt or spawn."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_run(envelope(data={"installed": ["comfyui-impact-pack"]}))

    with pytest.raises(server.ComfyCliError) as excinfo:
        _install(names=["comfyui-impact-pack"], confirm_install=True)

    message = str(excinfo.value)
    assert "LOCAL-ONLY" in message
    assert "gpu.example:9001" in message  # names the remote that would NOT get it
    assert "COMFYUI_URL" in message
    assert "Nothing was installed" in message
    # Third-party code on the wrong machine is not undoable: nothing may spawn.
    assert calls == []


def test_install_node_refuses_configured_host_target(patched_run, monkeypatch):
    """The COMFYUI_HOST spelling is guarded too, and userinfo never leaks."""
    monkeypatch.setenv("COMFYUI_HOST", "<user>:<pass>@gpu.example")
    calls = patched_run(envelope(data={"installed": []}))

    with pytest.raises(server.ComfyCliError) as excinfo:
        _install(names=["comfyui-impact-pack"], confirm_install=True)

    message = str(excinfo.value)
    assert "<user>" not in message and "<pass>" not in message
    assert f"***@gpu.example:{target.DEFAULT_COMFYUI_PORT}" in message
    assert calls == []


def test_install_node_raises_on_malformed_url_target(patched_run, monkeypatch):
    """A malformed remote config fails loudly rather than installing locally."""
    monkeypatch.setenv("COMFYUI_URL", "https://gpu.example")  # scheme rejected
    calls = patched_run(envelope(data={"installed": []}))

    with pytest.raises(server.ComfyCliError, match="scheme"):
        _install(names=["comfyui-impact-pack"], confirm_install=True)

    assert calls == []


def test_install_node_reject_guard_ignores_a_lone_port(monkeypatch):
    """A port alone selects no remote, so it must not block a LOCAL install."""
    monkeypatch.delenv("COMFYUI_URL", raising=False)
    monkeypatch.delenv("COMFYUI_HOST", raising=False)
    monkeypatch.setenv("COMFYUI_PORT", "8189")

    assert target._reject_remote_node_install() is None


def test_install_node_reject_guard_is_a_no_op_when_unconfigured(monkeypatch):
    """No remote configured -> the guard returns without raising."""
    monkeypatch.delenv("COMFYUI_URL", raising=False)
    monkeypatch.delenv("COMFYUI_HOST", raising=False)

    assert target._reject_remote_node_install() is None


def test_install_node_refuses_an_off_box_comfy_local_url(patched_run, monkeypatch):
    """COMFY_LOCAL_URL repoints the run tools off-box with no target set here."""
    monkeypatch.delenv("COMFYUI_URL", raising=False)
    monkeypatch.delenv("COMFYUI_HOST", raising=False)
    monkeypatch.setenv("COMFY_LOCAL_URL", "http://gpu.example:8188/?token=s3cret")
    calls = patched_run(envelope(data={"installed": ["comfyui-impact-pack"]}))

    with pytest.raises(server.ComfyCliError) as excinfo:
        _install(names=["comfyui-impact-pack"], confirm_install=True)

    message = str(excinfo.value)
    assert "COMFY_LOCAL_URL" in message
    assert "gpu.example" not in message and "s3cret" not in message  # never echoed
    assert calls == []


@pytest.mark.parametrize("value", ["http://127.0.0.1:8189", "localhost:8190"])
def test_install_node_refuses_any_set_comfy_local_url(patched_run, monkeypatch, value):
    """Presence only: this server never parses comfy-cli's variable, so it cannot place it."""
    monkeypatch.delenv("COMFYUI_URL", raising=False)
    monkeypatch.delenv("COMFYUI_HOST", raising=False)
    monkeypatch.setenv("COMFY_LOCAL_URL", value)
    calls = patched_run(envelope(data={"installed": []}))

    with pytest.raises(server.ComfyCliError, match="COMFY_LOCAL_URL"):
        _install(names=["comfyui-impact-pack"], confirm_install=True)

    assert calls == []


def test_install_node_refusal_masks_a_query_in_a_verbatim_host(
    patched_run, monkeypatch
):
    """COMFYUI_HOST is taken verbatim, so a stray ?token= must not be echoed."""
    monkeypatch.delenv("COMFYUI_URL", raising=False)
    monkeypatch.setenv("COMFYUI_HOST", "gpu.example/?token=s3cret")
    calls = patched_run(envelope(data={"installed": []}))

    with pytest.raises(server.ComfyCliError) as excinfo:
        _install(names=["comfyui-impact-pack"], confirm_install=True)

    message = str(excinfo.value)
    assert "s3cret" not in message
    assert "gpu.example/***" in message
    assert calls == []


def test_install_node_refusal_masks_semicolon_params_in_a_verbatim_host(
    patched_run, monkeypatch
):
    """A ``;token=`` on a verbatim COMFYUI_HOST is cut like ``/`` or ``?``."""
    monkeypatch.delenv("COMFYUI_URL", raising=False)
    monkeypatch.setenv("COMFYUI_HOST", "gpu.example;token=s3cret")
    calls = patched_run(envelope(data={"installed": []}))

    with pytest.raises(server.ComfyCliError) as excinfo:
        _install(names=["comfyui-impact-pack"], confirm_install=True)

    message = str(excinfo.value)
    assert "s3cret" not in message
    assert "gpu.example/***" in message
    assert calls == []


def test_install_node_refusal_masks_an_ambiguous_verbatim_host(
    patched_run, monkeypatch
):
    """An ``@`` inside a query must not let the token past the userinfo cut."""
    monkeypatch.delenv("COMFYUI_URL", raising=False)
    monkeypatch.setenv("COMFYUI_HOST", "gpu.example/?user=a@b&token=s3cret")
    calls = patched_run(envelope(data={"installed": []}))

    with pytest.raises(server.ComfyCliError) as excinfo:
        _install(names=["comfyui-impact-pack"], confirm_install=True)

    message = str(excinfo.value)
    assert "s3cret" not in message
    assert "token" not in message
    assert calls == []


def test_install_node_refusal_names_every_target_setting_to_clear(
    patched_run, monkeypatch
):
    """With URL and HOST both set, unsetting only one would refuse again."""
    monkeypatch.setenv("COMFYUI_URL", "http://10.0.0.5:8188")
    monkeypatch.setenv("COMFYUI_HOST", "10.0.0.6")
    patched_run(envelope(data={"installed": []}))

    with pytest.raises(server.ComfyCliError) as excinfo:
        _install(names=["comfyui-impact-pack"], confirm_install=True)

    message = str(excinfo.value)
    for var in ("COMFYUI_URL", "COMFYUI_HOST", "COMFY_LOCAL_URL"):
        assert var in message.split("unset", 1)[1]


def test_a_loopback_url_target_refusal_says_it_may_be_a_tunnel(
    patched_run, monkeypatch
):
    """No loopback carve-out, but the message must not assert a remote exists."""
    monkeypatch.setenv("COMFYUI_URL", "http://127.0.0.1:8189")
    patched_run(envelope(data={"installed": []}))

    with pytest.raises(server.ComfyCliError) as excinfo:
        _install(names=["comfyui-impact-pack"], confirm_install=True)

    message = str(excinfo.value)
    assert "tunnel" in message
    assert "unset COMFYUI_URL" in message


# --- update_comfyui / switch_comfyui_version: LOCAL-ONLY with a remote set ---


def _update(**kwargs):
    """Drive the async ``update_comfyui`` tool from these synchronous tests."""
    return asyncio.run(server.update_comfyui(**kwargs))


def _switch(**kwargs):
    """Drive the async ``switch_comfyui_version`` tool from these synchronous tests."""
    return asyncio.run(server.switch_comfyui_version(**kwargs))


@pytest.mark.parametrize("update_target", ["comfy", "all"])
def test_update_comfyui_refuses_configured_url_target(
    patched_plain_run, monkeypatch, update_target
):
    """`comfy update comfy|all` would update THIS machine, not the remote."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_plain_run(0, stderr="updated")
    ctx = _FakeCtx(action="accept", approve=True)

    with pytest.raises(server.ComfyCliError) as excinfo:
        _update(target=update_target, confirm_update_all=True, ctx=ctx)

    message = str(excinfo.value)
    assert "update_comfyui is LOCAL-ONLY" in message
    assert "gpu.example:9001" in message
    assert "Nothing was changed" in message
    assert "unset COMFYUI_URL, COMFYUI_HOST and COMFY_LOCAL_URL" in message
    assert ctx.elicitations == []  # refused before the prompt
    assert calls == []


def test_update_comfyui_refuses_a_set_comfy_local_url(patched_plain_run, monkeypatch):
    """Presence only: the value is never parsed or echoed."""
    monkeypatch.setenv("COMFY_LOCAL_URL", "http://gpu.example:8188/?token=s3cret")
    calls = patched_plain_run(0, stderr="updated")

    with pytest.raises(server.ComfyCliError) as excinfo:
        _update(target="comfy")

    message = str(excinfo.value)
    assert "COMFY_LOCAL_URL" in message
    assert "gpu.example" not in message and "s3cret" not in message
    assert calls == []


def test_update_comfyui_raises_on_malformed_url_target(patched_plain_run, monkeypatch):
    """A malformed remote config fails loudly rather than updating locally."""
    monkeypatch.setenv("COMFYUI_URL", "https://gpu.example")  # scheme rejected
    calls = patched_plain_run(0, stderr="updated")

    with pytest.raises(server.ComfyCliError, match="scheme"):
        _update(target="comfy")

    assert calls == []


def test_update_comfyui_cli_is_not_refused_with_a_remote(
    patched_plain_run, monkeypatch
):
    """`comfy update cli` upgrades the local comfy-cli package, not a workspace."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_plain_run(0, stderr="Updating comfy-cli...")

    result = _update(target="cli")

    assert result["ok"] is True
    assert calls[0]["cmd"][4:] == ["update", "cli"]


@pytest.mark.parametrize("env", [{}, {"COMFYUI_PORT": "8189"}])
def test_update_comfyui_still_runs_locally_without_a_target(
    patched_plain_run, monkeypatch, env
):
    """Local control: nothing set (or a lone port) -> the update spawns."""
    for var, value in env.items():
        monkeypatch.setenv(var, value)
    calls = patched_plain_run(0, stderr="updated")

    _update(target="comfy")

    assert calls[0]["cmd"][4:] == ["update", "comfy"]


def test_switch_comfyui_version_refuses_configured_url_target(
    patched_plain_run, monkeypatch
):
    """Refused before the `comfy env` pre-flight, the prompt and the switch."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_plain_run(0, stderr="switched")
    ctx = _FakeCtx(action="accept", approve=True)

    with pytest.raises(server.ComfyCliError) as excinfo:
        _switch(version="0.24.0", confirm_switch=True, ctx=ctx)

    message = str(excinfo.value)
    assert "switch_comfyui_version is LOCAL-ONLY" in message
    assert "gpu.example:9001" in message
    assert "Nothing was changed" in message
    assert ctx.elicitations == []  # refused before the prompt
    assert calls == []  # not even the running-server pre-flight


def test_switch_comfyui_version_refuses_a_set_comfy_local_url(
    patched_plain_run, monkeypatch
):
    """Presence only, same as install_node."""
    monkeypatch.setenv("COMFY_LOCAL_URL", "http://127.0.0.1:8190")
    calls = patched_plain_run(0, stderr="switched")

    with pytest.raises(server.ComfyCliError, match="COMFY_LOCAL_URL"):
        _switch(version="0.24.0", confirm_switch=True)

    assert calls == []


def test_switch_comfyui_version_still_runs_locally_without_a_target(
    patched_plain_run, monkeypatch
):
    """Local control: nothing set -> pre-flight passes and the switch spawns."""
    monkeypatch.setattr(server, "_local_comfyui_running", lambda: False)
    calls = patched_plain_run(0, stderr="switched")

    result = _switch(version="0.24.0", confirm_switch=True)

    assert calls[0]["cmd"][4:] == ["update", "comfy", "--version", "0.24.0"]
    assert result["switched_to"] == "0.24.0"


# --- launch_comfyui / restart_comfyui refuse a set COMFY_LOCAL_URL -----------
#
# COMFY_LOCAL_URL steers comfy-cli's run tools, but `comfy launch` never reads
# it, so a launch or restart here may start a server the runs never reach. Same
# rule as install_node / update_comfyui / install_comfyui: presence only, never
# parsed or echoed, no loopback carve-out.


@pytest.mark.parametrize(
    "value", ["http://gpu.example:8188/?token=s3cret", "http://127.0.0.1:8189"]
)
def test_launch_refuses_a_set_comfy_local_url(patched_run, monkeypatch, value):
    monkeypatch.delenv("COMFYUI_URL", raising=False)
    monkeypatch.delenv("COMFYUI_HOST", raising=False)
    monkeypatch.setenv("COMFY_LOCAL_URL", value)
    calls = patched_run(envelope(data={"pid": 42}))

    result = _launch()

    assert result["ok"] is False
    assert result["launched"] is False
    assert result["reason"] == "remote_target_configured"
    assert result["remote_target"] == {
        "host": None,
        "port": None,
        "source": "COMFY_LOCAL_URL",
    }
    message = result["message"]
    assert "COMFY_LOCAL_URL" in message
    assert "No local process was spawned" in message
    assert "gpu.example" not in message and "s3cret" not in message
    assert "8189" not in message
    assert calls == []


@pytest.mark.parametrize(
    "value", ["http://gpu.example:8188/?token=s3cret", "http://127.0.0.1:8189"]
)
def test_restart_comfyui_refuses_a_set_comfy_local_url(patched_run, monkeypatch, value):
    monkeypatch.delenv("COMFYUI_URL", raising=False)
    monkeypatch.delenv("COMFYUI_HOST", raising=False)
    monkeypatch.setenv("COMFY_LOCAL_URL", value)
    calls = patched_run(envelope(data={"pid": 99, "port": 8188}))

    with pytest.raises(server.ComfyCliError) as excinfo:
        _restart()

    message = str(excinfo.value)
    assert "LOCAL-ONLY" in message
    assert "COMFY_LOCAL_URL" in message
    assert "gpu.example" not in message and "s3cret" not in message
    assert calls == []  # before the stop: a killed server is not undoable


def test_launch_and_restart_guards_ignore_an_empty_comfy_local_url(monkeypatch):
    monkeypatch.delenv("COMFYUI_URL", raising=False)
    monkeypatch.delenv("COMFYUI_HOST", raising=False)
    monkeypatch.setenv("COMFY_LOCAL_URL", "  ")

    assert target._local_launch_refusal_for_remote_target() is None
    assert target._reject_remote_restart() is None
