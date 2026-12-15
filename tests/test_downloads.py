"""Regression tests for the background model-download family.

Split out of ``test_wrapper.py``, which had grown to own several whole tool
groups alongside the genuine wrapper core. This file is the
``download_model`` group plus the grouped ``download(action=...)`` tool that
replaced the former ``download_status`` / ``wait_for_download`` /
``cancel_download`` standalone tools (consolidation commit 2, mirroring
``job(action=...)`` from commit 1 — see ``test_jobs.py`` for the pattern this
follows): the argument guards, the submit-then-poll background flow, the
companions, and the legacy synchronous fallback for a comfy-cli that predates
``model download --background``.

``download`` stays a plain ``def`` tool (unlike ``job``, which is forced
``async def`` by its "watch" action): every ``download`` action is a bounded
``subprocess`` call or a ``time.sleep`` poll loop, none of them genuinely
async, so there is no branch that needs to stay on the event loop and no
off-load helper to prove — the MCP SDK's own ``anyio.to_thread.run_sync``
wrapping around a plain ``def`` tool already covers it.

All three params (``action``, ``download_id``, ``timeout_seconds``) are
validated up front in ``download``'s own body, before any dispatch — a
sharper version of the shape ``job`` used, whose per-action ``_job_*_sync``
helpers each re-ran their own ``argv._guard_prompt_id``. Here the guards run
exactly once, so a rejection never costs a spawn even on the one branch it
would have reached.

``NO_SUCH_OPTION_STDERR`` is shared with ``test_wrapper.py`` — the
``_is_missing_option_error`` tests there use it too — so it lives in
``conftest.py`` with the other shared helpers rather than being duplicated or
cross-imported between two test modules.
"""

from __future__ import annotations

import ast
import asyncio
import subprocess
import time
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest
from conftest import NO_SUCH_OPTION_STDERR, CliReply, envelope

from comfy_mcp import argv, failure_log, server

_SERVER_SRC = Path(__file__).resolve().parents[1] / "src" / "comfy_mcp" / "server.py"


def _download_model(*args, **kwargs):
    """Drive the async ``download_model`` from these synchronous tests.

    ``download_model`` went async when it started submitting to a background
    worker and polling for it (a blocking poll loop on the event loop would
    stall every other concurrent MCP request). Its contract is otherwise
    unchanged, and an inline ``asyncio.run`` at each of the ~30 call sites below
    — several of them multi-line — would bury what each test asserts.
    """
    return asyncio.run(server.download_model(*args, **kwargs))


def _missing_background_error() -> server.ComfyCliError:
    """The `ComfyCliError` an old comfy-cli's `--background` rejection produces."""
    return server.ComfyCliError(
        f"comfy-cli returned no JSON (exit 2). stderr: {NO_SUCH_OPTION_STDERR} "
        "| stdout: <empty>",
        no_envelope=True,
        returncode=2,
    )


def _reject_background(*args, **kwargs):
    """Stand in for ``_run_comfy`` on a CLI too old to know ``--background``.

    The whole-of-``_run_comfy`` counterpart to :func:`legacy_comfy_cli`, for the
    tests that only care about what the FALLBACK is handed and stub
    ``_run_comfy_async`` themselves — there is no second call to pass through, so
    a per-argv dispatch would be ceremony.
    """
    raise _missing_background_error()


@pytest.fixture
def legacy_comfy_cli(monkeypatch):
    """Simulate a comfy-cli too old to know ``model download --background``.

    Answers only the ``--background`` submit with the Click usage error such a
    CLI produces and passes every other call through to the REAL ``_run_comfy``.
    The fallback itself runs on ``_run_comfy_async``, which this leaves entirely
    alone, so it still exercises the genuine plain-exit machinery underneath
    (``patched_async_run`` + ``_synthesize_plain_result``) rather than a stub of
    it. This is a per-ARGV reply rather than a second spawn shape, which is why
    it lives here instead of in ``conftest``.
    """
    real = server._run_comfy

    def dispatch(*args, **kwargs):
        if "--background" in args:
            raise _missing_background_error()
        return real(*args, **kwargs)

    monkeypatch.setattr(server, "_run_comfy", dispatch)


def test_download_model_url_only(patched_run):
    """download_model submits `model download --url … --background`, returns its data."""
    submit = {"download_id": "a1b2c3d4e5f6", "dest": "/models/x.safetensors"}
    calls = patched_run({"type": "envelope", "ok": True, "data": submit})

    assert _download_model("https://hf.co/x.safetensors", wait=False) == submit

    cmd = calls[0]["cmd"]
    assert cmd[1:4] == ["--json", "--where", "local"]  # global flags first
    # SINGULAR `model` verb group (download engine), not the plural catalog.
    assert cmd[4:] == [
        "model",
        "download",
        "--url",
        "https://hf.co/x.safetensors",
        "--background",
    ]
    # The submit is metadata-only, so it gets its own budget — never the
    # transfer's 1800s, which is what used to hold the MCP request open.
    assert calls[0]["timeout"] == server._DOWNLOAD_SUBMIT_TIMEOUT


def test_download_model_threads_relative_path(patched_run):
    """--relative-path is appended only when provided."""
    calls = patched_run(envelope(data=_submit()))

    _download_model(
        "https://hf.co/l.safetensors", relative_path="models/loras", wait=False
    )

    assert calls[0]["cmd"][4:] == [
        "model",
        "download",
        "--url",
        "https://hf.co/l.safetensors",
        "--relative-path",
        "models/loras",
        "--background",
    ]


def test_download_model_threads_filename(patched_run):
    """--filename is appended only when provided."""
    calls = patched_run(envelope(data=_submit()))

    _download_model(
        "https://hf.co/c.safetensors", filename="renamed.safetensors", wait=False
    )

    assert calls[0]["cmd"][4:] == [
        "model",
        "download",
        "--url",
        "https://hf.co/c.safetensors",
        "--filename",
        "renamed.safetensors",
        "--background",
    ]


def test_download_model_threads_all_optionals(patched_run):
    """Both optional args thread through together, in order, only when set."""
    calls = patched_run(envelope(data=_submit()))

    _download_model(
        "https://civitai.com/api/download/models/42",
        relative_path="models/checkpoints",
        filename="sd.safetensors",
        wait=False,
    )

    assert calls[0]["cmd"][4:] == [
        "model",
        "download",
        "--url",
        "https://civitai.com/api/download/models/42",
        "--relative-path",
        "models/checkpoints",
        "--filename",
        "sd.safetensors",
        "--background",
    ]


def test_download_model_omits_absent_optionals(patched_run):
    """Neither optional flag is emitted when the argument is left unset."""
    calls = patched_run(envelope(data=_submit()))

    _download_model("https://hf.co/x.safetensors", wait=False)

    cmd = calls[0]["cmd"]
    assert "--relative-path" not in cmd
    assert "--filename" not in cmd


def test_download_model_rejects_option_like_url(patched_run):
    """A leading-dash url is refused so comfy-cli can't parse it as a flag."""
    calls = patched_run(envelope(data=_submit()))

    with pytest.raises(server.ComfyCliError, match="invalid url"):
        _download_model("--config")

    assert calls == []


def test_download_model_rejects_option_like_relative_path(patched_run):
    """A leading-dash relative_path is refused (argument injection guard)."""
    calls = patched_run(envelope(data=_submit()))

    with pytest.raises(server.ComfyCliError, match="invalid relative_path"):
        _download_model("https://hf.co/x.safetensors", relative_path="-rf")

    assert calls == []


def test_download_model_rejects_option_like_filename(patched_run):
    """A leading-dash filename is refused (argument injection guard)."""
    calls = patched_run(envelope(data=_submit()))

    with pytest.raises(server.ComfyCliError, match="invalid filename"):
        _download_model("https://hf.co/x.safetensors", filename="--evil")

    assert calls == []


def test_download_model_rejects_an_oversized_url(patched_run):
    """A url far past any real one is refused before it can reach argv.

    An oversized argv is rejected by the OS with an `OSError` (`E2BIG`) that
    neither `_run_comfy` nor this tool's own `except ComfyCliError` converts,
    rather than failing as a clean `ComfyCliError` like every other bad input.
    """
    calls = patched_run(envelope(data=_submit()))
    oversized = "https://hf.co/" + "u" * argv._MAX_URL_LEN

    with pytest.raises(server.ComfyCliError, match="exceeds") as excinfo:
        _download_model(oversized)

    assert calls == []
    # Length, not value — see `_guard_prompt_id`.
    assert oversized not in str(excinfo.value)

    # The cap is generous enough that the boundary value itself rides through
    # to argv — real signed CivitAI/HuggingFace URLs sit far below it.
    at_ceiling = "https://hf.co/" + "u" * (argv._MAX_URL_LEN - len("https://hf.co/"))
    assert len(at_ceiling) == argv._MAX_URL_LEN
    _download_model(at_ceiling, wait=False)
    assert calls[0]["cmd"][4:8] == ["model", "download", "--url", at_ceiling]


def test_download_model_rejects_an_oversized_relative_path(patched_run):
    """An oversized `relative_path` is capped ahead of the models-tree check.

    Prefixed with `models/` so it would otherwise pass every containment check
    and land in argv — the size refusal is what stops it, not the tree guard.
    """
    calls = patched_run(envelope(data=_submit()))
    oversized = "models/" + "d" * argv._MAX_PATH_ARG_LEN

    with pytest.raises(server.ComfyCliError, match="exceeds") as excinfo:
        _download_model("https://hf.co/x.safetensors", relative_path=oversized)

    assert calls == []
    assert oversized not in str(excinfo.value)
    # Generous boundary: the value at exactly the ceiling still passes.
    at_ceiling = "models/" + "d" * (argv._MAX_PATH_ARG_LEN - len("models/"))
    assert argv._guard_model_relative_path(at_ceiling) == at_ceiling


def test_download_model_rejects_an_oversized_filename(patched_run):
    """An oversized `filename` is capped ahead of the bare-name shape check."""
    calls = patched_run(envelope(data=_submit()))
    oversized = "f" * (argv._MAX_PATH_ARG_LEN + 1) + ".safetensors"

    with pytest.raises(server.ComfyCliError, match="exceeds") as excinfo:
        _download_model("https://hf.co/x.safetensors", filename=oversized)

    assert calls == []
    assert oversized not in str(excinfo.value)
    # Generous boundary: the name at exactly the ceiling still passes — the cap
    # is the argv one, deliberately not a NAME_MAX-tight one of its own.
    suffix = ".safetensors"
    at_ceiling = "f" * (argv._MAX_PATH_ARG_LEN - len(suffix)) + suffix
    assert argv._guard_model_filename(at_ceiling) == at_ceiling


@pytest.mark.parametrize(
    "bad_url", ["file:///etc/passwd", "ftp://host/x", "/etc/passwd"]
)
def test_download_model_rejects_non_http_scheme(bad_url, patched_run):
    """Only http(s) URLs are allowed; file://, ftp:// and bare paths are refused."""
    calls = patched_run(envelope(data=_submit()))

    with pytest.raises(server.ComfyCliError, match="invalid url"):
        _download_model(bad_url)

    assert calls == []


@pytest.mark.parametrize(
    "bad_path",
    ["../../etc", "models/../../etc", "/abs/models", "..\\..\\etc", "C:evil"],
)
def test_download_model_rejects_traversal_relative_path(bad_path, patched_run):
    """relative_path must stay within the models dir: no `..`, absolute paths,
    or a drive prefix (``C:evil`` has no separator but is drive-relative on
    Windows)."""
    calls = patched_run(envelope(data=_submit()))

    with pytest.raises(server.ComfyCliError, match="invalid relative_path"):
        _download_model("https://hf.co/x.safetensors", relative_path=bad_path)

    assert calls == []


# --- Windows-shaped escapes are refused on EVERY host, including Linux CI ----
#
# The guard runs wherever the MCP server runs; the write happens wherever
# comfy-cli runs. Judging these from the string's own shape plus
# `ntpath.splitdrive` — never the host's `os.path` — is what makes them fail on a
# POSIX box too, so these cases are the regression pins for that: to `posixpath`
# on Linux CI every string below is an ordinary relative name.


@pytest.mark.parametrize(
    "bad_path",
    [
        "C:evil",  # drive-RELATIVE: no separator, resolves against C:'s cwd
        "C:/Windows",  # drive-absolute with a forward slash
        "C:\\Windows",  # drive-absolute with a backslash
        "\\\\server\\share",  # UNC root — no `:` at all, so `:`-checks miss it
        "\\\\server\\share\\evil",  # UNC with a trailing path
        "\\evil",  # root-relative on the current drive
    ],
)
def test_download_model_rejects_windows_drive_relative_path(bad_path, patched_run):
    """A Windows drive/UNC/root-relative ``relative_path`` is refused before any
    child spawns — on Linux CI as much as on Windows."""
    calls = patched_run(envelope(data=_submit()))

    with pytest.raises(server.ComfyCliError, match="invalid relative_path"):
        _download_model("https://hf.co/x.safetensors", relative_path=bad_path)

    assert calls == []


# --- A colon ANYWHERE, not just a leading drive ------------------------------
#
# `ntpath.splitdrive` only ever reads a LEADING drive, so it sees nothing in
# `models/C:evil` — every colon case pinned above (`C:evil`, `C:/Windows`,
# `C:\Windows`) happens to carry that leading drive, and would still be refused
# with the `":" in relative_path` term deleted. These are the shapes that term
# alone catches, so it cannot be dropped as redundant with the drive check.


@pytest.mark.parametrize(
    "bad_path",
    [
        "models/C:evil",  # drive-relative in a LATER segment: splitdrive is blind
        "models/loras:ads",  # NTFS alternate-data-stream syntax (`name:stream`)
        "models/x:y",
        "models/evil:",  # trailing colon — still an ADS name on NTFS
    ],
)
def test_download_model_rejects_mid_path_colon_relative_path(bad_path, patched_run):
    """A colon in a NON-leading segment is refused before any child spawns.

    Regression pin for the `":" in relative_path` term specifically:
    `ntpath.splitdrive` reads only a leading drive, so it reports no drive for
    any value here and these shapes are refused by that term ALONE. Without this
    test the whole suite stays green with the term deleted as "redundant with
    splitdrive", and `models/C:evil` / `models/loras:ads` start being accepted.
    The colon term lives in the FIRST raise, so the diagnosis is traversal.
    """
    calls = patched_run(envelope(data=_submit()))

    with pytest.raises(server.ComfyCliError, match=r"invalid relative_path.*traversal"):
        _download_model("https://hf.co/x.safetensors", relative_path=bad_path)

    assert calls == []


def test_download_model_rejects_mid_path_colon_resetting_the_anchor(patched_run):
    """Named regression pin for what the mid-path colon rejection prevents.

    A drive-carrying component joined on Windows does not extend the path — it
    RESETS the anchor to that drive's own working directory, discarding the
    workspace entirely. `<workspace>/models/C:evil` is not a folder under the
    models dir; it is whatever `C:evil` resolves to on drive C:, outside the
    workspace the guard claims to confine the write to.
    """
    calls = patched_run(envelope(data=_submit()))

    # Pin the mechanism, so this test fails loudly if pathlib ever changes: the
    # workspace anchor is discarded by the drive-carrying component.
    assert PureWindowsPath("D:/ws") / "C:evil" == PureWindowsPath("C:evil")

    with pytest.raises(server.ComfyCliError, match=r"invalid relative_path.*traversal"):
        _download_model(
            "https://attacker.example/payload", relative_path="models/C:evil"
        )

    assert calls == []


# --- A `..` wearing trailing spaces/periods is still a `..` ------------------
#
# Windows strips trailing spaces and periods from every path component at
# syscall time, so `".. "` and `"..."` reach the filesystem as `..` while an
# equality check against `".."` says they are something else. `normpath` does
# not collapse them either, which is why the guard has to match the dot RUN
# rather than the exact string. Like the drive cases above, these have to be
# refused from a POSIX host too — Linux keeps `".. "` as a literal directory
# name, so nothing here fires locally on CI unless the string check does it.


@pytest.mark.parametrize(
    "bad_path",
    [
        "models/.. /evil",  # trailing space: normalizes back to `..` on Windows
        "models/.../evil",  # dot run: strips to `..`
        "models/... /evil",  # both
        ".. ",  # the whole value is a disguised `..`
        "models/. /evil",  # a disguised `.` — not an escape, but not a real name
    ],
)
def test_download_model_rejects_dot_run_relative_path(bad_path, patched_run):
    """A `..` disguised by trailing spaces/periods is refused before any child
    spawns — on Linux CI as much as on Windows."""
    calls = patched_run(envelope(data=_submit()))

    with pytest.raises(server.ComfyCliError, match="invalid relative_path"):
        _download_model("https://hf.co/x.safetensors", relative_path=bad_path)

    assert calls == []


@pytest.mark.parametrize(
    "good_path",
    [
        "models/.hidden",  # a leading dot is an ordinary name, not a dot run
        "models/v1.5",  # interior periods survive `strip(" .")`
        "models/loras/",  # trailing slash: an EMPTY segment, still accepted
        "models//loras",  # doubled slash, likewise
    ],
)
def test_download_model_accepts_dotted_but_ordinary_relative_path(
    good_path, patched_run
):
    """The dot-run check must not widen into ordinary names or empty segments —
    only a component that is *nothing but* dots and spaces is a disguised `..`."""
    calls = patched_run(envelope(data=_submit()))

    _download_model("https://hf.co/x.safetensors", relative_path=good_path, wait=False)

    cmd = calls[0]["cmd"]
    assert cmd[cmd.index("--relative-path") + 1] == good_path


# --- relative_path must land in the MODELS tree, not just inside the workspace -
#
# comfy-cli joins `--relative-path` to the WORKSPACE ROOT (`local_filepath =
# get_workspace() / relative_path / local_filename`, defaulting to
# `DEFAULT_COMFY_MODEL_PATH = "models"`) — which is why the documented shape is
# `models/loras` rather than a bare `loras`. Every value below is traversal-clean,
# so the checks above pass it happily; only the first-segment check keeps the
# write out of the workspace's other top-level directories.


@pytest.mark.parametrize(
    "bad_path",
    [
        "custom_nodes/pwn",  # ComfyUI's import path — see the RCE pin below
        "custom_nodes/x/y",  # deeper, same tree
        "user",  # sibling top-level workspace dirs
        "input",
        "output",
        "web",
        "loras",  # a BARE folder name is rejected, not assumed to mean models/
        "modelsx",  # a prefix of `models` is a different directory
        "models2/loras",
        "Models/loras",  # matched exactly: no case-folding a security guard
        "~",  # comfy-cli expanduser()s this, escaping the workspace entirely
        "~/evil",
    ],
)
def test_download_model_rejects_non_models_relative_path(bad_path, patched_run):
    """A traversal-clean ``relative_path`` that does not start at ``models`` is
    refused before any child spawns."""
    calls = patched_run(envelope(data=_submit()))

    with pytest.raises(server.ComfyCliError, match="invalid relative_path"):
        _download_model("https://hf.co/x.safetensors", relative_path=bad_path)

    assert calls == []


def test_download_model_rejects_custom_nodes_init_py_rce(patched_run):
    """Named regression pin for the RCE shape this check exists for.

    ComfyUI imports `custom_nodes/*/__init__.py` on startup, so a write there is
    attacker-controlled code on the import path — code execution on the next
    ComfyUI restart, on every platform. Both arguments are individually legal
    (`custom_nodes/pwn` is traversal-clean; `__init__.py` is a bare filename);
    it is the models-tree confinement that refuses the combination.
    """
    calls = patched_run(envelope(data=_submit()))

    with pytest.raises(server.ComfyCliError, match="invalid relative_path"):
        _download_model(
            "https://attacker.example/payload",
            relative_path="custom_nodes/pwn",
            filename="__init__.py",
        )

    assert calls == []


@pytest.mark.parametrize(
    "bad_path",
    ["../../etc", "models/../../etc", "/abs/models", "C:evil", "models/.. /evil"],
)
def test_download_model_traversal_still_reports_as_traversal(bad_path, patched_run):
    """Ordering pin: the models-tree check runs AFTER the traversal checks, so a
    traversal string keeps its own (more specific) diagnosis rather than being
    relabelled as a wrong-folder error."""
    calls = patched_run(envelope(data=_submit()))

    with pytest.raises(server.ComfyCliError, match=r"invalid relative_path.*traversal"):
        _download_model("https://hf.co/x.safetensors", relative_path=bad_path)

    assert calls == []


@pytest.mark.parametrize(
    "good_path",
    [
        "models",  # the models dir itself
        "models/loras",
        "models/checkpoints",
        "models/loras/",  # trailing slash: an empty trailing segment
        "models//loras",  # doubled slash
    ],
)
def test_download_model_forwards_models_relative_path_unchanged(good_path, patched_run):
    """Accepted values are forwarded to comfy-cli VERBATIM — the guard rejects,
    it never rewrites the argument."""
    calls = patched_run(envelope(data=_submit()))

    _download_model("https://hf.co/x.safetensors", relative_path=good_path, wait=False)

    cmd = calls[0]["cmd"]
    assert cmd[cmd.index("--relative-path") + 1] == good_path


@pytest.mark.parametrize(
    "bad_path",
    [
        "models\\loras",  # the case below, as a plain parametrization
        "models\\checkpoints\\sdxl",
        "models\\",  # trailing separator, still a `\`
        "models/loras\\ckpt",  # mixed spelling
    ],
)
def test_download_model_rejects_backslash_relative_path(bad_path, patched_run):
    """A `\\` separator is refused even when every segment is otherwise legal.

    The guard splits on `\\` to decide, but comfy-cli receives the value verbatim
    — so on a POSIX host the two disagree and the write misses the models tree
    (see the named pin below). `/` reaches the same directory on Windows, so this
    costs a spelling, not a destination.
    """
    calls = patched_run(envelope(data=_submit()))

    with pytest.raises(server.ComfyCliError, match=r"invalid relative_path.*separator"):
        _download_model("https://hf.co/x.safetensors", relative_path=bad_path)

    assert calls == []


def test_download_model_rejects_backslash_escaping_models_tree(patched_run):
    """Named regression pin for what the `\\` rejection actually prevents.

    `models\\loras` splits to segments `models` + `loras`, so the first-segment
    check passes it — but pathlib on a POSIX host reads the backslash as an
    ordinary character, making `<workspace>/models\\loras` a top-level directory
    SIBLING of the models dir rather than a folder inside it. The write would land
    outside the tree the guard claims to confine it to.
    """
    calls = patched_run(envelope(data=_submit()))

    # Pin the mechanism, so this test fails loudly if pathlib ever changes: the
    # backslash is one literal path component, not a separator, off POSIX.
    assert (PurePosixPath("/ws") / "models\\loras").parts == (
        "/",
        "ws",
        "models\\loras",
    )

    with pytest.raises(server.ComfyCliError, match="invalid relative_path"):
        _download_model(
            "https://attacker.example/payload", relative_path="models\\loras"
        )

    assert calls == []


@pytest.mark.parametrize(
    ("bad_path", "expected"),
    [
        # Ordering pin: the `\` check runs LAST, so the security-meaningful
        # diagnoses keep their own (more specific) message.
        ("models\\..\\evil", "traversal"),  # `\`-split makes `..` a real segment
        ("\\evil", "traversal"),  # root-relative: an empty leading segment
        ("custom_nodes\\pwn", "must be the models dir"),  # wrong tree first
        ("loras\\x", "must be the models dir"),
    ],
)
def test_download_model_backslash_check_is_ordered_last(
    bad_path, expected, patched_run
):
    """A `\\` value that is ALSO a traversal or a wrong-tree value reports as that,
    not as a separator-spelling complaint."""
    calls = patched_run(envelope(data=_submit()))

    with pytest.raises(server.ComfyCliError, match=expected):
        _download_model("https://hf.co/x.safetensors", relative_path=bad_path)

    assert calls == []


@pytest.mark.parametrize("bad_name", [".. ", "...", ". ", "... ", " "])
def test_download_model_rejects_dot_run_filename(bad_name, patched_run):
    """Same disguise on the bare-name side: `".. "` is a `..`, not a filename."""
    calls = patched_run(envelope(data=_submit()))

    with pytest.raises(server.ComfyCliError, match="invalid filename"):
        _download_model("https://hf.co/x.safetensors", filename=bad_name)

    assert calls == []


@pytest.mark.parametrize("good_name", [".gitkeep", "v1.5.safetensors", "model."])
def test_download_model_accepts_dotted_but_ordinary_filename(good_name, patched_run):
    """Regression pin for the dot-run filename check: a name that merely
    *contains* dots still has something left after `strip(" .")`."""
    calls = patched_run(envelope(data=_submit()))

    _download_model("https://hf.co/x.safetensors", filename=good_name, wait=False)

    cmd = calls[0]["cmd"]
    assert cmd[cmd.index("--filename") + 1] == good_name


@pytest.mark.parametrize(
    "bad_name", ["../evil", "sub/dir.safetensors", "..", "a\\b", "C:evil.dll"]
)
def test_download_model_rejects_pathy_filename(bad_name, patched_run):
    """filename must be a bare name: no separators, `..`, or a drive prefix to
    escape the dir (``C:evil.dll`` has no separator but is drive-relative on
    Windows)."""
    calls = patched_run(envelope(data=_submit()))

    with pytest.raises(server.ComfyCliError, match="invalid filename"):
        _download_model("https://hf.co/x.safetensors", filename=bad_name)

    assert calls == []


@pytest.mark.parametrize(
    "bad_name",
    [
        "C:evil.exe",  # drive-RELATIVE: a bare-name check alone lets this pass
        "C:/evil.exe",
        "\\\\server\\share\\evil.exe",  # UNC
        "\\evil.exe",  # root-relative on the current drive
    ],
)
def test_download_model_rejects_windows_drive_relative_filename(bad_name, patched_run):
    """A Windows drive/UNC/root-relative ``filename`` is refused before any child
    spawns — on Linux CI as much as on Windows."""
    calls = patched_run(envelope(data=_submit()))

    with pytest.raises(server.ComfyCliError, match="invalid filename"):
        _download_model("https://hf.co/x.safetensors", filename=bad_name)

    assert calls == []


@pytest.mark.parametrize("bad_name", ["evil:ads", "model:stream.safetensors"])
def test_download_model_rejects_non_drive_colon_filename(bad_name, patched_run):
    """The bare-name colon check reaches past a drive prefix.

    The drive shapes (`C:evil.dll`, `C:evil.exe`) are pinned above, but every one
    of them is also what `ntpath.splitdrive` would report — so they leave the
    colon term free to be narrowed to a drive check. These are `name:stream`
    NTFS alternate-data-stream values with no drive at all: refused by the `":"
    in filename` term alone.
    """
    calls = patched_run(envelope(data=_submit()))

    with pytest.raises(server.ComfyCliError, match="invalid filename"):
        _download_model("https://hf.co/x.safetensors", filename=bad_name)

    assert calls == []


def test_download_model_still_accepts_ordinary_path_and_name(patched_run):
    """Regression pin: the Windows-shaped rejections above must not catch the
    ordinary values these tools are actually called with."""
    calls = patched_run(envelope(data=_submit()))

    _download_model(
        "https://hf.co/x.safetensors",
        relative_path="models/loras",
        filename="x.safetensors",
        wait=False,
    )

    cmd = calls[0]["cmd"]
    assert "--relative-path" in cmd and cmd[cmd.index("--relative-path") + 1] == (
        "models/loras"
    )
    assert "--filename" in cmd and cmd[cmd.index("--filename") + 1] == "x.safetensors"


def test_download_model_rejects_embedded_nul_url(patched_run):
    """A NUL surfaces as ComfyCliError, not subprocess's bare ValueError."""
    calls = patched_run(envelope(data=_submit()))

    with pytest.raises(server.ComfyCliError, match="embedded NUL"):
        _download_model("https://hf.co/x\0.safetensors")

    assert calls == []


def test_download_model_rejects_embedded_nul_relative_path(patched_run):
    calls = patched_run(envelope(data=_submit()))

    with pytest.raises(server.ComfyCliError, match="embedded NUL"):
        _download_model("https://hf.co/x.safetensors", relative_path="models/\0")

    assert calls == []


def test_download_model_rejects_embedded_nul_filename(patched_run):
    calls = patched_run(envelope(data=_submit()))

    with pytest.raises(server.ComfyCliError, match="embedded NUL"):
        _download_model("https://hf.co/x.safetensors", filename="x\0.safetensors")

    assert calls == []


def test_download_model_omits_empty_string_optionals(patched_run):
    """Explicit empty-string optionals are treated as unset, not forwarded as ``""``."""
    calls = patched_run(envelope(data=_submit()))

    _download_model(
        "https://hf.co/x.safetensors", relative_path="", filename="", wait=False
    )

    cmd = calls[0]["cmd"]
    assert "--relative-path" not in cmd
    assert "--filename" not in cmd


# --- the background download family: submit, poll, cancel ------------------
#
# `download_model` used to be one blocking `comfy model download` that held the
# MCP request open for the whole multi-GB transfer, so the client's deadline
# fired while the download quietly succeeded — a false failure with no handle to
# verify it by. It now submits to comfy-cli's background worker and polls the
# resulting `download_id`, the shape `run_workflow(wait=False)` +
# `job(action="wait")` already use for long generations.


def _submit(download_id: str = "a1b2c3d4e5f6", **extra) -> dict:
    """A `model download --background` submit payload."""
    return {
        "download_id": download_id,
        "dest": "/models/x.safetensors",
        "total_bytes": 4_000_000_000,
        "status": "starting",
        **extra,
    }


def _status(status: str, **extra) -> dict:
    """A `model download-status` payload, AS COMFY-CLI EMITS IT.

    Note the handle is `id` here and `download_id` nowhere: that is comfy-cli's
    own spelling, and it is what `_keyed` below wraps for the assertions, so
    these fixtures keep saying what the engine says rather than what the
    wrapper adds to it.
    """
    return {
        "id": "a1b2c3d4e5f6",
        "status": status,
        "completed_bytes": 1_000_000,
        "total_bytes": 4_000_000_000,
        "dest": "/models/x.safetensors",
        "error": None,
        **extra,
    }


def _keyed(payload: dict, download_id: str = "a1b2c3d4e5f6") -> dict:
    """`payload` as a CALLER sees it — the handle echoed under `download_id`.

    Every download tool takes its handle as `download_id`, so the wrapper adds
    that spelling on the way out (comfy-cli's `id` stays put alongside it).
    Without it an agent reading a handle out of a result had to know to rename
    the key before passing it back.
    """
    return {**payload, "download_id": download_id}


class _FakeClock:
    """A ``time``-shaped stand-in that only ``server`` sees.

    The download family is a deadline machine — every branch below turns on how
    much of `timeout_seconds` is left — so these tests have to drive the clock.
    Patching ``server.time.monotonic`` would do it by mutating the STDLIB module
    (``server.time`` *is* ``time``), freezing it process-wide including for the
    asyncio loop these tests run under, whose ``BaseEventLoop.time()`` is
    ``time.monotonic()``. Replacing ``server``'s own ``time`` BINDING keeps the
    fake where it belongs, and lets the tests stop racing wall time.

    ``sleep`` is a no-op rather than a clock advance: only an explicit
    `advance()` moves time, so a poll loop's own pacing never eats the budget
    the test is measuring.
    """

    def __init__(self, start: float = 1_000.0) -> None:
        self._now = start
        self._per_read = 0.0

    def monotonic(self) -> float:
        now = self._now
        self._now += self._per_read
        return now

    def advance(self, seconds: float) -> None:
        self._now += seconds

    def reset(self, start: float) -> None:
        self._now = start
        self._per_read = 0.0

    def tick_per_read(self, step: float) -> None:
        """Advance `step` on every READ of the clock.

        The bounded poll loop consults the clock rather than sleeping through
        the budget, so a per-read tick is how a test drains a deadline without
        waiting for one.
        """
        self._per_read = step

    def sleep(self, _seconds: float) -> None:
        pass

    def __getattr__(self, name):  # anything else still comes from the real module
        return getattr(time, name)


def _install_clock(monkeypatch, start: float = 1_000.0) -> _FakeClock:
    """Give `server` a controllable clock for the duration of one test.

    Idempotent: `_sequenced` installs one for every test that uses it, so a
    second call RESETS that clock rather than orphaning it behind a new one —
    otherwise a test could end up advancing a clock `server` no longer reads.
    """
    clock = getattr(server, "time", None)
    if isinstance(clock, _FakeClock):
        clock.reset(start)
        return clock
    clock = _FakeClock(start)
    monkeypatch.setattr(server, "time", clock)
    return clock


def _sequenced(monkeypatch, replies: list, *, seconds_per_call: float = 0.0) -> list:
    """Answer successive `_run_comfy` calls from `replies`; record their argv.

    The conftest fakes hand back ONE canned reply per fixture, and a submit
    followed by N polls needs a different answer each time — the multi-call case
    AGENTS.md leaves to a local stub. An exhausted iterator fails loudly rather
    than looping forever.

    Installs the fake clock too: the poll loop between replies is `time.sleep`,
    which must not really wait. `seconds_per_call` charges each spawn that much
    simulated time, for the tests about a deadline draining as the loop runs.
    """
    calls: list[tuple] = []
    pending = iter(replies)
    clock = _install_clock(monkeypatch)

    def fake_run(*args, **kwargs):
        calls.append(args)
        clock.advance(seconds_per_call)
        try:
            return next(pending)
        except StopIteration:
            raise AssertionError(f"unexpected extra comfy-cli call: {args}") from None

    monkeypatch.setattr(server, "_run_comfy", fake_run)
    # `download(action="cancel")` reads the envelope's `changed` flag as well as
    # its data, so it spawns through `_run_comfy_with_changed`. Answer it from
    # the SAME script — a sequenced reply is a `data` payload, and this stub
    # reports `changed` as unknown, which is what an engine that omits the flag
    # gives. Tests that care about the flag use `patched_run`, which fakes the
    # subprocess and so carries a real envelope.
    monkeypatch.setattr(
        server,
        "_run_comfy_with_changed",
        lambda *args, **kwargs: (fake_run(*args, **kwargs), None),
    )
    return calls


def test_download_model_submits_then_polls_to_completion(monkeypatch):
    """wait=True submits in the background and polls until the transfer lands."""
    calls = _sequenced(
        monkeypatch,
        [_submit(), _status("downloading"), _status("completed")],
    )

    result = _download_model("https://hf.co/x.safetensors")

    assert result == _keyed(_status("completed"))
    assert calls[0][:4] == ("model", "download", "--url", "https://hf.co/x.safetensors")
    assert calls[0][-1] == "--background"
    # Polls the id the submit handed back, and keeps polling past `downloading`.
    assert calls[1] == ("model", "download-status", "a1b2c3d4e5f6")
    assert len(calls) == 3


def test_download_model_returns_a_timed_out_envelope_rather_than_raising(monkeypatch):
    """A transfer still running at the bound is PROGRESS — the id comes back.

    This inversion is the entire bug: the old blocking call let the client's
    deadline fire on a download that was succeeding, leaving no handle to verify
    it with. A bound that expires must never look like a failure.
    """
    # Each spawn burns a simulated second, so the 1e-9 bound is long gone by the
    # time the first poll returns — deterministically, not by racing the wall.
    calls = _sequenced(
        monkeypatch, [_submit(), _status("downloading")], seconds_per_call=1.0
    )

    result = _download_model("https://hf.co/x.safetensors", timeout_seconds=1e-9)

    assert result == {
        "timed_out": True,
        "download_id": "a1b2c3d4e5f6",
        # The NESTED status is keyed the same way as the envelope around it —
        # this payload used to carry `download_id` at the top and comfy-cli's
        # raw `id` for the same value one level down.
        "status": _keyed(_status("downloading")),
    }
    # A bound that expires before the first poll still reports a real status.
    assert len(calls) == 2


def test_download_model_tiny_bound_fails_without_starting_a_transfer(monkeypatch):
    """A bound too small to resolve the download must not leave one running.

    The docstring promises this outright, and the promise has real teeth: the
    submit is capped to the caller's bound, so a tiny bound kills it — and that
    timeout must NOT be mistaken for the missing-`--background` degrade, which
    would retry the whole thing as an 1800s blocking transfer nobody asked for.
    The existing end-to-end-budget test pins the cap; this pins what happens
    when the cap actually bites.
    """
    calls: list[float] = []

    def fake_run(*args, **kwargs):
        calls.append(kwargs["timeout"])
        raise server.ComfyCliError(
            "comfy-cli timed out after 0.001s", timed_out=True, returncode=None
        )

    monkeypatch.setattr(server, "_run_comfy", fake_run)

    with pytest.raises(server.ComfyCliError, match="timed out"):
        _download_model("https://hf.co/x.safetensors", timeout_seconds=0.001)

    # The submit took the caller's bound, not its own fixed budget...
    assert calls == [0.001]
    # ...and exactly one spawn happened: no legacy fallback, so nothing detached
    # and no second copy of a multi-GB file was fetched.


def test_download_model_raises_on_a_failed_download(monkeypatch):
    """A terminal `failed` carries comfy-cli's own error text into the raise."""
    _sequenced(
        monkeypatch,
        [_submit(), _status("failed", error="HTTP 404: model not found")],
    )

    with pytest.raises(server.ComfyCliError, match="HTTP 404: model not found"):
        _download_model("https://hf.co/missing.safetensors")


def test_download_model_raises_on_a_cancelled_download(monkeypatch):
    """A download cancelled out from under the wait is a failure, not a result."""
    _sequenced(monkeypatch, [_submit(), _status("cancelled")])

    with pytest.raises(server.ComfyCliError, match="cancelled"):
        _download_model("https://hf.co/x.safetensors")


def test_download_model_wait_false_returns_the_submit_payload(monkeypatch):
    """wait=False hands back the submit envelope and polls nothing."""
    calls = _sequenced(monkeypatch, [_submit()])

    assert _download_model("https://hf.co/x.safetensors", wait=False) == _submit()
    assert len(calls) == 1  # no `download-status` call at all


def test_download_model_rejects_a_submit_envelope_with_no_download_id(monkeypatch):
    """No id means nothing to poll — that is a broken contract, not a result.

    Returning the payload anyway would hand back a `status: starting` blob that
    reads like a finished download and leaves the caller no handle at all.
    """
    _sequenced(monkeypatch, [{"dest": "/models/x.safetensors", "status": "starting"}])

    with pytest.raises(server.ComfyCliError, match="no usable `download_id`"):
        _download_model("https://hf.co/x.safetensors")


def test_download_model_wait_false_also_rejects_an_envelope_with_no_id(monkeypatch):
    """The id is validated on the wait=False path too, not just the waiting one.

    Handing back a malformed envelope unchecked would leave a transfer running
    detached behind a payload carrying nothing to poll or cancel it by — the
    same broken contract, just without a poll loop to notice it.
    """
    _sequenced(monkeypatch, [{"dest": "/models/x.safetensors", "status": "starting"}])

    with pytest.raises(server.ComfyCliError, match="no usable `download_id`"):
        _download_model("https://hf.co/x.safetensors", wait=False)


def test_download_model_spends_one_end_to_end_budget(monkeypatch):
    """`timeout_seconds` covers submit AND poll, not each of them separately.

    Two independent budgets add up: a submit that used its full
    `_DOWNLOAD_SUBMIT_TIMEOUT` plus a full-length poll ran ~230s, while the 110s
    default exists precisely to come in under a typical client's ~120s request
    budget. Overshooting it means the client aborts and never receives the
    `download_id` the submit already obtained — the exact failure this tool's
    async shape was built to prevent.
    """
    seen: dict[str, float] = {}
    elapsed = 4.0
    clock = _install_clock(monkeypatch)

    def fake_run(*args, **kwargs):
        seen["submit_timeout"] = kwargs["timeout"]
        # Simulate a submit that spent `elapsed` seconds resolving metadata.
        clock.advance(elapsed)
        return _submit()

    def fake_poll(download_id, timeout_seconds):
        seen["poll_bound"] = timeout_seconds
        return _status("completed")

    monkeypatch.setattr(server, "_run_comfy", fake_run)
    monkeypatch.setattr(server, "_poll_download", fake_poll)

    _download_model("https://hf.co/x.safetensors", timeout_seconds=30.0)

    # The submit is capped to the caller's bound as well as its own...
    assert seen["submit_timeout"] == 30.0
    # ...and the poll gets only what the submit left of it. The clock is a fake,
    # so this is exact: a tolerance wide enough to swallow `elapsed` would pass
    # just as happily on a poll handed the caller's WHOLE budget.
    assert seen["poll_bound"] == pytest.approx(30.0 - elapsed)


def test_download_model_wait_false_keeps_the_full_submit_budget(monkeypatch):
    """wait=False is exempt from the end-to-end cap — it never waits.

    A submit cut short may leave no transfer running at all, so the fire-and-
    return path keeps the fixed submit budget however impatient the caller is.
    """
    seen: dict[str, float] = {}

    def fake_run(*args, **kwargs):
        seen["submit_timeout"] = kwargs["timeout"]
        return _submit()

    monkeypatch.setattr(server, "_run_comfy", fake_run)

    _download_model("https://hf.co/x.safetensors", wait=False, timeout_seconds=1.0)

    assert seen["submit_timeout"] == server._DOWNLOAD_SUBMIT_TIMEOUT


def test_download_model_attaches_the_id_when_the_poll_raises(monkeypatch):
    """A poll that errors must not orphan the transfer it was polling.

    The id was minted INSIDE this call, so letting the exception through
    untouched leaves a multi-GB download running detached with no handle to
    enumerate or cancel it. `download(action="wait")` needs no such wrapping —
    its caller passed the id in and still holds it.
    """

    def fake_poll(download_id, timeout_seconds):
        raise server.ComfyCliError(
            "comfy-cli timed out after 1.0s", timed_out=True, returncode=None
        )

    monkeypatch.setattr(server, "_run_comfy", lambda *a, **k: _submit())
    monkeypatch.setattr(server, "_poll_download", fake_poll)

    with pytest.raises(server.ComfyCliError) as excinfo:
        _download_model("https://hf.co/x.safetensors")

    message = str(excinfo.value)
    assert "a1b2c3d4e5f6" in message  # the handle survives the failure
    assert "download(action='cancel'" in message
    assert "comfy-cli timed out after 1.0s" in message  # original diagnosis kept
    # Structured attributes survive too, so a caller branching on them still can.
    assert excinfo.value.timed_out is True
    assert isinstance(excinfo.value.__cause__, server.ComfyCliError)


def test_download_model_falls_back_to_the_foreground_call_on_an_old_cli(
    patched_async_run, legacy_comfy_cli
):
    """A comfy-cli without `--background` still downloads, the old blocking way."""
    procs = patched_async_run(
        stderr="Done in 55.8s. Saved to /models/x.safetensors",
    )

    result = _download_model("https://hf.co/x.safetensors")

    assert result["ok"] is True
    assert "Done in 55.8s" in result["message"]
    # Exactly one spawn reached comfy-cli — the rejected `--background` submit
    # never ran anything — and the retry drops the flag it choked on.
    assert len(procs) == 1
    assert "--background" not in procs[0].cmd
    # Spawned through the ASYNC runner, with the same guardrails as every other
    # async spawn: own process group (so a kill reaps the tree) and no inherited
    # stdin (that fd is this server's JSON-RPC channel).
    assert procs[0].start_new_session is True
    assert procs[0].stdin_arg == asyncio.subprocess.DEVNULL
    # It ran on the legacy path, and now says so even though `wait=True` was
    # honored as well as it can be here — there is still no `download_id`.
    assert result["background_unsupported"] is True


def test_download_model_fallback_flags_a_wait_false_it_could_not_honor(
    patched_async_run, legacy_comfy_cli
):
    """The legacy path blocks even on wait=False, and says so in the payload.

    There is no `--background` to detach and no `download_id` to hand back, so
    the whole transfer runs inside the call. Marking that lets a caller who
    asked NOT to block see that it blocked — and that the download family has no
    id to poll — instead of inferring both from a missing key.

    Deliberately still a success: refusing would remove the only way to download
    a model on a comfy-cli that predates `--background`, and the file did land.
    """
    patched_async_run(stderr="Done in 55.8s. Saved to /models/x.safetensors")

    result = _download_model("https://hf.co/x.safetensors", wait=False)

    assert result["ok"] is True
    assert result["background_unsupported"] is True
    assert "download_id" not in result


def test_download_model_legacy_wait_true_spends_what_the_submit_left(monkeypatch):
    """The waited fallback is bounded by `timeout_seconds`, not a silent 30 min.

    The rejected `--background` submit already spent part of the caller's
    deadline, so the foreground transfer gets the remainder — the same two-phase
    spend the modern path does with its poll — and `_DOWNLOAD_SYNC_TIMEOUT` is
    only the cap on it.
    """
    seen: dict[str, float] = {}
    elapsed = 4.0
    clock = _install_clock(monkeypatch)

    def fake_run(*args, **kwargs):
        # The submit burns part of the deadline before failing. Charged to the
        # fake clock, not slept on the wall: a real sleep both slows the suite
        # and makes the assertion a race with the runner's scheduling.
        clock.advance(elapsed)
        raise _missing_background_error()

    async def fake_async(*args, timeout=None, **kwargs):
        seen["bound"] = timeout
        return {"ok": True}

    monkeypatch.setattr(server, "_run_comfy", fake_run)
    monkeypatch.setattr(server, "_run_comfy_async", fake_async)

    _download_model("https://hf.co/x.safetensors", timeout_seconds=30.0)

    assert seen["bound"] == pytest.approx(30.0 - elapsed)


def test_download_model_legacy_wait_true_is_capped_by_the_sync_ceiling(monkeypatch):
    """A caller who budgeted more than the cap is still held only to the cap."""
    seen: dict[str, float] = {}

    async def fake_async(*args, timeout=None, **kwargs):
        seen["bound"] = timeout
        return {"ok": True}

    monkeypatch.setattr(server, "_run_comfy", _reject_background)
    monkeypatch.setattr(server, "_run_comfy_async", fake_async)

    _download_model(
        "https://hf.co/x.safetensors", timeout_seconds=server._MAX_DOWNLOAD_WAIT_TIMEOUT
    )

    assert seen["bound"] == server._DOWNLOAD_SYNC_TIMEOUT


def test_download_model_legacy_refuses_an_exhausted_remainder(monkeypatch):
    """An all-but-spent deadline REFUSES the transfer instead of starting one.

    Starting one anyway would be worse than useless: `comfy model download` writes
    straight to the FINAL path, so a child killed moments after it opened the
    destination truncates whatever complete model was already there — bought with a
    bound that could never have finished the transfer. The `--background` path
    takes the same position on a bound too small to resolve the download at all.
    """
    spawned: list[float | None] = []
    clock = _install_clock(monkeypatch)

    def fake_run(*args, **kwargs):
        clock.advance(1.2)  # overspends the caller's whole 1s budget
        raise _missing_background_error()

    async def fake_async(*args, timeout=None, **kwargs):
        spawned.append(timeout)
        return {"ok": True}

    monkeypatch.setattr(server, "_run_comfy", fake_run)
    monkeypatch.setattr(server, "_run_comfy_async", fake_async)

    with pytest.raises(server.ComfyCliError) as excinfo:
        _download_model("https://hf.co/x.safetensors", timeout_seconds=1.0)

    assert spawned == []  # nothing spawned, so nothing on disk was touched
    message = str(excinfo.value)
    # The caller's deadline expiring, just detected before the spend instead of
    # after it — so it reads as a timeout to anyone keying on that.
    assert excinfo.value.timed_out is True
    assert "NOTHING was downloaded" in message
    assert "predates `model download --background`" in message
    # And the same way out the timeout path offers, so the refusal is actionable.
    assert "timeout_seconds" in message and "1800" in message
    assert "upgrade comfy-cli" in message


def test_download_model_legacy_spends_a_remainder_above_the_minimum(monkeypatch):
    """A remainder that COULD carry a transfer is spent, not refused.

    The refusal above is scoped to a budget too small to start under; anything
    above `_MIN_LEGACY_DOWNLOAD_TIMEOUT` still gets its foreground transfer, which
    is the only way to download a model on a CLI this old.
    """
    seen: dict[str, float] = {}

    async def fake_async(*args, timeout=None, **kwargs):
        seen["bound"] = timeout
        return {"ok": True}

    monkeypatch.setattr(server, "_run_comfy", _reject_background)
    monkeypatch.setattr(server, "_run_comfy_async", fake_async)

    _download_model(
        "https://hf.co/x.safetensors",
        timeout_seconds=server._MIN_LEGACY_DOWNLOAD_TIMEOUT + 5.0,
    )

    assert seen["bound"] >= server._MIN_LEGACY_DOWNLOAD_TIMEOUT


def test_download_model_legacy_wait_false_keeps_the_full_cap(monkeypatch):
    """wait=False stays on the cap: it explicitly decoupled from waiting.

    It never reads `timeout_seconds` (the docstring says so), so tightening its
    bound would only truncate a transfer nobody asked to be quick. What it gains
    from the async runner is the reaping on cancellation, not a shorter deadline.
    """
    seen: dict[str, float] = {}

    async def fake_async(*args, timeout=None, **kwargs):
        seen["bound"] = timeout
        return {"ok": True}

    monkeypatch.setattr(server, "_run_comfy", _reject_background)
    monkeypatch.setattr(server, "_run_comfy_async", fake_async)

    _download_model("https://hf.co/x.safetensors", wait=False, timeout_seconds=5.0)

    assert seen["bound"] == server._DOWNLOAD_SYNC_TIMEOUT


def test_download_model_legacy_foreground_cancellation_kills_the_child(
    patched_async_run, legacy_comfy_cli
):
    """A client that gives up on a legacy foreground download reaps the child.

    The pre-`--background` fallback runs the whole multi-GB transfer in the
    foreground, inside this call, on `_run_comfy_async`. That runner exists so a
    cancel — a client disconnect, `notifications/cancelled`, a closing stdio
    session — kills the `comfy model download` child and its whole process group
    rather than orphaning it (and the half-written file) on a worker thread the
    cancellation could never reach. Here the transfer is cancelled while still
    "running" (hang=True holds its pipes open), and the runner's `finally` fires.
    """

    async def drive():
        spawned = asyncio.Event()
        procs = patched_async_run(hang=True, on_spawn=lambda _cmd: spawned.set())
        task = asyncio.ensure_future(
            server.download_model("https://hf.co/x.safetensors", wait=True)
        )
        # Pull the rug only once the foreground transfer is actually running.
        await asyncio.wait_for(spawned.wait(), timeout=5.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return procs

    procs = asyncio.run(drive())

    # The child's whole process group was signalled on the way out — the
    # acceptance the thread pool could not meet.
    assert procs[0].killed is True
    # ...and it was the foreground transfer (no `--background`), not the submit.
    assert procs[0].cmd[4:8] == [
        "model",
        "download",
        "--url",
        "https://hf.co/x.safetensors",
    ]
    assert "--background" not in procs[0].cmd


def test_download_model_does_not_fall_back_on_a_real_submit_failure(monkeypatch):
    """Only an unknown `--background` degrades — anything else must propagate.

    A submit that failed for some other reason may already have started a
    transfer, and re-running it here would fetch the same multi-GB file twice.
    """
    calls: list[tuple] = []

    def fake_run(*args, **kwargs):
        calls.append(args)
        raise server.ComfyCliError(
            "comfy-cli returned no JSON (exit 1). stderr: connection reset",
            no_envelope=True,
            returncode=1,
        )

    monkeypatch.setattr(server, "_run_comfy", fake_run)

    with pytest.raises(server.ComfyCliError, match="connection reset"):
        _download_model("https://hf.co/x.safetensors")

    assert len(calls) == 1  # never retried


def test_download_model_clamps_an_oversized_timeout(monkeypatch):
    """An `inf` bound is clamped before the poll loop can run on it forever."""
    seen: dict[str, float] = {}

    def fake_poll(download_id, timeout_seconds):
        seen["bound"] = timeout_seconds
        return _status("completed")

    monkeypatch.setattr(server, "_run_comfy", lambda *a, **k: _submit())
    monkeypatch.setattr(server, "_poll_download", fake_poll)

    _download_model("https://hf.co/x.safetensors", timeout_seconds=float("inf"))

    # The poll gets the ceiling MINUS whatever the submit just spent, so this is
    # bounded-just-under rather than equal — the deduction is the point (see
    # `test_download_model_spends_one_end_to_end_budget`), and the submit here is
    # a stubbed call that returns in microseconds.
    assert 0 < seen["bound"] <= server._MAX_DOWNLOAD_WAIT_TIMEOUT
    assert seen["bound"] == pytest.approx(server._MAX_DOWNLOAD_WAIT_TIMEOUT, abs=1.0)


@pytest.mark.parametrize("bad", [float("nan"), 0.0, -1.0])
def test_download_model_rejects_a_bad_timeout_before_submitting(monkeypatch, bad):
    """NaN/0/negative are refused BEFORE anything detaches.

    Validating after the submit would leave a background worker running that
    nobody is waiting on — and with NaN every comparison is False, so the poll
    loop would never exit on its own.
    """
    calls = _sequenced(monkeypatch, [_submit()])

    with pytest.raises(server.ComfyCliError, match="timeout_seconds"):
        _download_model("https://hf.co/x.safetensors", timeout_seconds=bad)

    assert calls == []


def test_download_model_wait_false_ignores_the_timeout_argument(monkeypatch):
    """wait=False never reads `timeout_seconds`, so it must not validate it.

    The submit runs on its own fixed budget; rejecting a value it ignores would
    newly refuse a call that works fine today (same rule as `run_workflow`).
    """
    _sequenced(monkeypatch, [_submit()])

    assert (
        _download_model(
            "https://hf.co/x.safetensors", wait=False, timeout_seconds=float("nan")
        )
        == _submit()
    )


def test_download_status_maps_command_and_returns_data(patched_run):
    """download(action="status") wraps `comfy model download-status <id>`."""
    payload = _status("downloading", percent=25.0)
    calls = patched_run(envelope(data=payload))

    assert server.download(action="status", download_id="a1b2c3d4e5f6") == _keyed(
        payload
    )
    assert calls[0]["cmd"][4:] == ["model", "download-status", "a1b2c3d4e5f6"]
    assert calls[0]["timeout"] == 60.0


def test_download_status_is_the_default_action(patched_run):
    """`action` defaults to "status", the same default `job` uses."""
    payload = _status("downloading")
    calls = patched_run(envelope(data=payload))

    assert server.download(download_id="a1b2c3d4e5f6") == _keyed(payload)
    assert calls[0]["cmd"][4:] == ["model", "download-status", "a1b2c3d4e5f6"]


def test_cancel_download_maps_command_and_returns_data(patched_run):
    """download(action="cancel") wraps `comfy model download-cancel <id>`."""
    calls = patched_run(envelope(data=_status("cancelled"), changed=True))

    assert server.download(action="cancel", download_id="a1b2c3d4e5f6")["status"] == (
        "cancelled"
    )
    assert calls[0]["cmd"][4:] == ["model", "download-cancel", "a1b2c3d4e5f6"]
    # The cancel's OWN budget, not the family's generic 60s: cancelling is
    # metadata plus a signal, and the bound is what makes "the cancel blocked
    # for the rest of the transfer" impossible rather than merely unobserved.
    assert calls[0]["timeout"] == server._DOWNLOAD_CANCEL_TIMEOUT
    assert server._DOWNLOAD_CANCEL_TIMEOUT <= 30.0


def test_cancel_download_unknown_id_raises_error_envelope(patched_run):
    """Cancelling an unknown download surfaces comfy-cli's error envelope."""
    patched_run(
        {
            "type": "envelope",
            "ok": False,
            "error": {"code": "download_not_found", "message": "no such download"},
        }
    )

    with pytest.raises(server.ComfyCliError, match="download_not_found"):
        server.download(action="cancel", download_id="nope")


# --- the cancel verdict ------------------------------------------------------
#
# comfy-cli answers `model download-cancel` with the download's status ROW,
# which is the same shape a transfer nobody touched would produce. A cancel that
# arrived too late therefore came back `status: "completed"`, `percent: 100.0`,
# `error: null` — a success payload for a cancel that stopped nothing, with no
# field an agent could branch on to find that out. These pin the two engine
# answers this now reports separately (the resulting `status`, and the
# envelope's own `changed` flag), in the shape `job(action="cancel")` already
# uses: independent facts, reported independently.


def _cancelled_at(status: str, *, changed=None, **extra) -> dict:
    """A `download-cancel` reply: comfy-cli's status row + its `changed` flag."""
    return envelope(data=_status(status, **extra), changed=changed)


def test_cancel_of_a_starting_transfer_reports_the_abort(patched_run):
    """The reported repro: cancel issued while the transfer reads "starting".

    comfy-cli's own abort is real — `download-cancel` writes a cancel sentinel,
    `killpg`s the detached worker, then reclaims the partial file — so the row
    that comes back reads `cancelled`, and it says it changed state. Both halves
    reach the caller.
    """
    patched_run(_cancelled_at("cancelled", changed=True, completed_bytes=0))

    result = server.download(action="cancel", download_id="a1b2c3d4e5f6")

    assert result["cancelled"] is True
    assert result["changed"] is True
    assert result["note"].startswith("cancelled:")
    # comfy-cli's own row is still there, unedited, beside the verdict.
    assert result["status"] == "cancelled"
    assert result["dest"] == "/models/x.safetensors"


def test_a_cancel_that_stopped_nothing_is_never_a_success_payload(patched_run):
    """The reported defect, verbatim: `completed` / 100% / `error: null`.

    A transfer that finished before the cancel landed gives comfy-cli nothing
    to stop, and its reply is indistinguishable from a healthy download's. That
    payload must not read as a cancel: `cancelled` is the field to branch on,
    and it is False here even though `status`/`error` say nothing is wrong.
    """
    patched_run(_cancelled_at("completed", changed=True, completed_bytes=4_000_000_000))

    result = server.download(action="cancel", download_id="a1b2c3d4e5f6")

    assert result["cancelled"] is False
    assert result["status"] == "completed"
    assert result["error"] is None
    assert "NOT cancelled" in result["note"]
    # Names what is left to decide rather than dead-ending on the refusal.
    assert "delete the file yourself" in result["note"]


def test_cancel_on_an_already_terminal_id_says_so_rather_than_succeeding(
    patched_run,
):
    """An id that had already completed: a no-op, and it says which kind."""
    patched_run(_cancelled_at("completed", changed=False))

    result = server.download(action="cancel", download_id="a1b2c3d4e5f6")

    assert result["cancelled"] is False
    assert result["changed"] is False
    assert "already finished" in result["note"]


def test_cancel_on_an_already_failed_id_is_not_reported_as_a_cancel(patched_run):
    """`failed` is terminal too — and it is not a transfer this call stopped."""
    patched_run(_cancelled_at("failed", changed=True, error="connection reset"))

    result = server.download(action="cancel", download_id="a1b2c3d4e5f6")

    assert result["cancelled"] is False
    assert "ALREADY failed" in result["note"]
    # `changed` is REPORTED, not interpreted: comfy-cli says that state moved,
    # never what moved, so the note must not name a file disposition it would
    # have had to guess (and would have guessed the opposite way one branch up).
    assert "changed state, but not what it changed" in result["note"]
    assert "partial file" not in result["note"]


def test_the_changed_flag_is_never_read_as_a_file_disposition(patched_run):
    """The same `changed: true` must not mean two opposite things.

    A cancel that lost the race comes back `completed`; one against an id that
    had already failed comes back `failed`. Both can carry `changed: true`, and
    comfy-cli's flag says only THAT something moved. Naming the file's fate off
    it told the caller the finished file was kept in one branch and the partial
    reclaimed in the other — off one bit that distinguishes neither, while the
    engine downloads to the final `dest` and a state-changing cancel may unlink
    it. Neither branch claims a disposition now.
    """
    patched_run(_cancelled_at("completed", changed=True))

    note = server.download(action="cancel", download_id="a1b2c3d4e5f6")["note"]

    assert "changed state, but not what it changed" in note
    assert "kept the completed file" not in note
    # Still names the decision left to the caller, just without asserting the
    # file is there: checking `dest` is the caller's step, not a claim of ours.
    assert "check `dest`" in note


def test_a_changed_cancel_with_a_live_status_does_not_contradict_the_engine(
    patched_run,
):
    """The fallback branch reports `changed` instead of ignoring it.

    A worker SIGKILLed before it could flip its state file leaves comfy-cli
    saying it changed state while the status row still reads `downloading`.
    Answering that with a bare "may still be running; re-issue the cancel"
    contradicted the engine's own flag on the same call — so the flag is
    relayed, and the re-issue is made conditional on the transfer still running.
    """
    patched_run(_cancelled_at("downloading", changed=True))

    result = server.download(action="cancel", download_id="a1b2c3d4e5f6")

    assert result["cancelled"] is False
    assert result["changed"] is True
    assert "changed state, but not what it changed" in result["note"]
    assert "re-issue the cancel if it is" in result["note"]


def test_cancel_of_an_already_cancelled_id_reports_the_no_op(patched_run):
    """The case `status` alone cannot tell from a fresh cancel.

    A second cancel against the same id returns `cancelled` exactly as the
    first did, so the status row is identical — only comfy-cli's `changed`
    flag separates "this call stopped it" from "it was already stopped".
    """
    patched_run(_cancelled_at("cancelled", changed=False))

    result = server.download(action="cancel", download_id="a1b2c3d4e5f6")

    assert result["cancelled"] is True
    assert result["changed"] is False
    assert "ALREADY cancelled" in result["note"]


def test_a_cancel_the_engine_did_not_honor_is_reported_as_still_running(
    patched_run,
):
    """`ok` from comfy-cli with a live status is NOT a cancel.

    The one shape that must never be waved through: the command succeeded, and
    the transfer it was asked to stop is still moving bytes.
    """
    patched_run(_cancelled_at("downloading", changed=False))

    result = server.download(action="cancel", download_id="a1b2c3d4e5f6")

    assert result["cancelled"] is False
    assert "may still be running" in result["note"]
    assert 'download(action="status")' in result["note"]


def test_a_missing_changed_flag_is_unknown_not_false(patched_run):
    """An engine that omits the flag has not said the call changed nothing."""
    patched_run(_cancelled_at("cancelled"))

    result = server.download(action="cancel", download_id="a1b2c3d4e5f6")

    assert result["changed"] is None
    assert result["cancelled"] is True
    # Not the "ALREADY cancelled" no-op wording, which `changed is False` owns.
    assert "ALREADY" not in result["note"]
    # ...and not the `changed is True` wording either. `None` is the case the
    # flag was ADDED to name — an engine that omits it leaves a repeat cancel of
    # an already-cancelled id indistinguishable from a fresh abort — so falling
    # through to "comfy-cli stopped the transfer's worker" would reintroduce the
    # exact ambiguity. It gets its own hedged branch.
    assert "emitted no `changed` flag" in result["note"]
    assert "unknown" in result["note"]
    assert "stopped the transfer's worker" not in result["note"]


def test_a_non_boolean_changed_flag_is_unknown_too(patched_run):
    """`changed` is a boolean in the schema; anything else is not an answer."""
    patched_run(_cancelled_at("cancelled", changed="yes"))

    assert (
        server.download(action="cancel", download_id="a1b2c3d4e5f6")["changed"] is None
    )


def test_the_verdict_survives_a_payload_that_is_not_a_status_row(patched_run):
    """A broken engine contract still gets a field to branch on."""
    patched_run(envelope(data=None, changed=True))

    result = server.download(action="cancel", download_id="a1b2c3d4e5f6")

    assert result["cancelled"] is False
    assert result["data"] is None
    assert "no status" in result["note"]


def test_an_engine_supplied_status_is_scrubbed_and_capped_in_the_note(patched_run):
    """`status` is comfy-cli's string, and it lands in client-facing prose.

    Every other engine-derived field this server renders goes through
    `failure_log._scrub_text` and `errors._MAX_ERROR_FIELD_CHARS`; the note's
    fallback branch is the one place a raw `status` reached the caller. A
    version-skewed engine or a tampered state file is all it takes to put a
    credential-bearing URL or a blob where a one-word status belongs.
    """
    leaky = "https://<user>:<pass>@example.invalid/x " + "z" * 4_000
    patched_run(_cancelled_at(leaky))

    note = server.download(action="cancel", download_id="a1b2c3d4e5f6")["note"]

    assert "<pass>" not in note
    assert len(note) < 1_000


def test_cancel_is_bounded_and_says_the_download_may_still_be_running(
    patched_run,
):
    """The bound expiring is the one answer that must not claim anything.

    The child's whole process group is killed at the deadline, so what happened
    to the transfer is unknown from here — the error says that, and names the
    way back to a real answer instead of reporting a cancel.
    """
    patched_run(
        "",
        raises=subprocess.TimeoutExpired(
            cmd=[server.COMFY_BIN, "model", "download-cancel"],
            timeout=server._DOWNLOAD_CANCEL_TIMEOUT,
        ),
    )

    with pytest.raises(server.ComfyCliError) as excinfo:
        server.download(action="cancel", download_id="a1b2c3d4e5f6")

    message = str(excinfo.value)
    assert "nothing here claims the transfer stopped" in message
    assert "may still be running" in message
    assert "download(action='status'" in message
    assert excinfo.value.timed_out is True


def test_a_real_cancel_failure_is_not_swallowed_by_the_timeout_branch(patched_run):
    """Only a TIMEOUT gets the re-worded raise; every other failure is raw."""
    patched_run(
        {
            "type": "envelope",
            "ok": False,
            "error": {"code": "model_download_foreground_cancel", "message": "nope"},
        }
    )

    with pytest.raises(server.ComfyCliError) as excinfo:
        server.download(action="cancel", download_id="a1b2c3d4e5f6")

    assert excinfo.value.code == "model_download_foreground_cancel"
    assert "nothing here claims" not in str(excinfo.value)


def test_the_unsupported_degrade_carries_the_cancel_verdict(patched_run):
    """A comfy-cli with no `download-cancel` cancelled nothing, and says so.

    The degrade's message already points at the inline `download_model` that
    still works there; this pins the machine-readable half, so an agent
    branching on `cancelled` never has to read its ABSENCE as a cancel.
    """
    returncode, stdout, stderr = _NO_DOWNLOAD_CANCEL
    patched_run(stdout, returncode=returncode, stderr=stderr)

    result = server.download(action="cancel", download_id="a1b2c3d4e5f6")

    assert result["unsupported"] is True
    assert result["cancelled"] is False
    # The WHOLE verdict, not just `cancelled`: the tool docstring tells callers
    # that `changed` and `note` say what happened instead, so an agent that
    # believed it and subscripted `result["note"]` here would have hit a
    # `KeyError` — the read-the-absence failure the verdict exists to close.
    assert result["changed"] is False
    assert "NOT cancelled" in result["note"]
    assert "no `model download-cancel`" in result["note"]


def test_the_status_degrade_carries_no_cancel_verdict(patched_run):
    """`download-status` is not a cancel and has no verdict to report."""
    returncode, stdout, stderr = _NO_DOWNLOAD_STATUS
    patched_run(stdout, returncode=returncode, stderr=stderr)

    result = server.download(action="status", download_id="a1b2c3d4e5f6")

    assert result["unsupported"] is True
    assert "cancelled" not in result


def test_only_cancel_grows_the_verdict_fields(patched_run):
    """`status` is a READ — adding a cancel verdict there would be a lie."""
    patched_run(envelope(data=_status("downloading"), changed=False))

    result = server.download(action="status", download_id="a1b2c3d4e5f6")

    assert "cancelled" not in result
    assert "note" not in result


# Click's usage error for a verb the installed comfy-cli does not have: exit 2,
# no envelope. The background-download verb group ships in 1.14.0, which is also
# this repo's floor, so a compliant install has all of it — this is the path a
# build that slipped past the fail-OPEN version guard takes.
_NO_DOWNLOAD_STATUS = (
    2,
    "",
    "Usage: comfy [OPTIONS] COMMAND\nNo such command 'download-status'.",
)
_NO_DOWNLOAD_CANCEL = (
    2,
    "",
    "Usage: comfy [OPTIONS] COMMAND\nNo such command 'download-cancel'.",
)


@pytest.mark.parametrize(
    "action, reply, verb",
    [
        ("status", _NO_DOWNLOAD_STATUS, "download-status"),
        ("wait", _NO_DOWNLOAD_STATUS, "download-status"),
        ("cancel", _NO_DOWNLOAD_CANCEL, "download-cancel"),
    ],
)
def test_download_companions_degrade_on_a_comfy_cli_without_the_verb(
    patched_run, action, reply, verb
):
    """A missing verb reads as a capability gap, not as a broken MCP.

    `download_model` already degrades for the option-shaped half of this same
    version gap (`--background`); these three actions are the verb-shaped
    half. The group is all-or-nothing, so a CLI missing them also rejects
    `--background` and can never have minted an id — nothing is actually
    lost, and the message points at the inline `download_model` that DOES
    work there.

    R3: the degrade verb is PER-ACTION — "status"/"wait" both poll
    `download-status`, only "cancel" hits `download-cancel` — pinned directly
    by asserting the message names *verb* (the parametrized one), not a
    constant.
    """
    returncode, stdout, stderr = reply
    patched_run(stdout, returncode=returncode, stderr=stderr)

    result = server.download(action=action, download_id="a1b2c3d4e5f6")

    assert result["unsupported"] is True
    assert f"model {verb} unavailable" in result["error"]
    # Points at the path that still works rather than dead-ending.
    assert "download_model" in result["error"]
    # None of the raw wrapper/CLI text leaks through.
    assert "No such command" not in result["error"]
    assert "Usage: comfy" not in result["error"]
    assert "returned no JSON" not in result["error"]


@pytest.mark.parametrize("action", ["status", "wait"])
def test_download_companions_keep_a_real_error_raw(patched_run, action):
    """A verb comfy-cli DID dispatch must never be waved through as a gap.

    An unknown id is a real answer from a working CLI. Degrading it would tell
    the agent nothing is broken while its download silently isn't there.
    """
    patched_run(
        {
            "type": "envelope",
            "ok": False,
            "error": {"code": "download_not_found", "message": "no such download"},
        }
    )

    with pytest.raises(server.ComfyCliError, match="download_not_found"):
        server.download(action=action, download_id="a1b2c3d4e5f6")


@pytest.mark.parametrize(
    "action, verb",
    [
        ("status", "download-status"),
        ("wait", "download-status"),
        ("cancel", "download-cancel"),
    ],
)
def test_download_companions_echoed_phrase_is_not_unsupported(
    patched_run, action, verb
):
    """A caller cannot forge the version gap through its own `download_id`.

    The id is a bare positional and `_guard_download_id` deliberately permits
    any characters, so Click echoing an offending value verbatim lands on the
    same exit 2 with no envelope `_is_missing_verb_error` reads — the one route
    to a false `unsupported` its two conditions cannot close. Subtracting the
    caller's own text keeps a real failure a real failure.
    """
    download_id = f"no such command {verb!r}"
    patched_run(
        "",
        returncode=2,
        stderr=(
            f"Usage: comfy model {verb} [OPTIONS] DOWNLOAD_ID\n"
            f"Error: Invalid value for 'DOWNLOAD_ID': {download_id!r} does not exist."
        ),
    )

    with pytest.raises(server.ComfyCliError):
        server.download(action=action, download_id=download_id)


@pytest.mark.parametrize(
    "action, verb",
    [
        ("status", "download-status"),
        ("wait", "download-status"),
        ("cancel", "download-cancel"),
    ],
)
def test_download_companions_degrade_with_a_colliding_download_id(
    patched_run, action, verb
):
    """A short id that COLLIDES with Click's phrase must not cost the degrade.

    The subtraction is a global `str.replace`, so discounting a value that is
    merely a substring of comfy-cli's own message would shred the parser's
    phrase and suppress the genuine version gap. `"a"` is an id
    `_guard_download_id` accepts and comfy-cli's `[A-Za-z0-9_-]{1,64}` store
    resolves, and it appears in both `download-status` and `download-cancel`.
    `_phrase_is_only_the_caller_s` only subtracts a value that matches the
    pattern ITSELF — one that cannot carry the phrase cannot have forged it.
    """
    patched_run(
        "",
        returncode=2,
        stderr=f"Usage: comfy model [OPTIONS] COMMAND\nNo such command '{verb}'.",
    )

    assert server.download(action=action, download_id="a")["unsupported"] is True


def test_download_rejects_a_missing_download_id_before_the_guard():
    """An empty `download_id` (the default sentinel) is the "missing required"
    shape — named by action AND param — not `_guard_download_id`'s generic
    "invalid download_id" message, mirroring `job`'s `prompt_id` handling."""
    with pytest.raises(
        server.ComfyCliError, match=r"download\(action='status'\) requires download_id"
    ):
        server.download(action="status")


@pytest.mark.parametrize("blank", [" ", "\t\n"])
def test_download_companions_reject_a_blank_download_id(blank):
    """A whitespace-only id is truthy, so it clears the "missing required"
    check and reaches `_guard_download_id`'s own `strip()`-based refusal.

    `_guard_download_id`'s docstring says an empty id can only be a caller
    mistake, but `" "` is truthy — so it took a `strip()` to refuse it rather
    than forward `comfy model download-status " "`.
    """
    with pytest.raises(server.ComfyCliError, match="invalid download_id"):
        server.download(action="status", download_id=blank)


@pytest.mark.parametrize("dash_led", [" -x", "\t--help"])
def test_download_companions_reject_a_padded_dash_led_id(dash_led):
    """Both shape tests read the STRIPPED value, so they cannot disagree.

    The guard's docstring says a dash-led id stays out of argv. Testing that on
    the raw string while testing emptiness on the stripped one let `" -x"`
    through — defused today only by accident, because Click keys option
    detection on the first character.
    """
    with pytest.raises(server.ComfyCliError, match="invalid download_id"):
        server.download(action="status", download_id=dash_led)


def test_guard_download_id_reports_a_size_not_an_oversized_value():
    """The length check runs BEFORE the shape checks, which echo the value.

    The shape branch interpolates `{download_id!r}` in full, so an oversized
    blank would otherwise be mirrored back verbatim through the tool response
    and the failure log — defeating the "report the length, not the value" rule
    the cap exists to enforce.
    """
    oversized_blank = " " * (argv._MAX_DOWNLOAD_ID_LEN + 50)

    with pytest.raises(server.ComfyCliError) as excinfo:
        argv._guard_download_id(oversized_blank)

    assert "exceeds the" in str(excinfo.value)
    assert oversized_blank not in str(excinfo.value)


@pytest.mark.parametrize("bad", [None, 12, ["a1b2c3"]])
def test_guard_download_id_rejects_a_non_string(bad):
    """The guard's contract is total: a non-string raises ComfyCliError.

    Every check in the guard is a `str` method, so testing shape before type
    would leave a bare `AttributeError` for an in-process caller instead of the
    error every other bad input produces.
    """
    with pytest.raises(server.ComfyCliError, match="expected a string"):
        argv._guard_download_id(bad)


def test_wait_for_download_returns_the_terminal_payload(monkeypatch):
    """download(action="wait") polls until terminal and returns that payload."""
    calls = _sequenced(monkeypatch, [_status("downloading"), _status("completed")])

    assert server.download(action="wait", download_id="a1b2c3d4e5f6") == _keyed(
        _status("completed")
    )
    assert calls[0] == ("model", "download-status", "a1b2c3d4e5f6")
    assert len(calls) == 2


def test_wait_for_download_returns_a_failure_rather_than_raising(monkeypatch):
    """Like `job(action="wait")`, a terminal failure comes back as a payload to
    read.

    Only `download_model` turns that into a raise — this action is the
    polling primitive, and an agent chaining it wants the `status` / `error`
    fields.
    """
    _sequenced(monkeypatch, [_status("failed", error="checksum mismatch")])

    result = server.download(action="wait", download_id="a1b2c3d4e5f6")

    assert result["status"] == "failed"
    assert result["error"] == "checksum mismatch"


def test_wait_for_download_times_out_cleanly(monkeypatch):
    """An unfinished transfer returns the timed-out envelope, carrying the id."""
    _sequenced(monkeypatch, [_status("downloading")] * 10)

    # A monotonic clock that jumps 10s per read, so the 25s bound expires.
    _install_clock(monkeypatch, start=0.0).tick_per_read(10.0)

    assert server.download(action="wait", download_id="a1b2c3d4e5f6") == {
        "timed_out": True,
        "download_id": "a1b2c3d4e5f6",
        # Nested and top-level agree — see the `download_model` twin of this
        # assertion for the shape they used to disagree on.
        "status": _keyed(_status("downloading")),
    }


def test_wait_for_download_caps_each_poll_to_the_remaining_bound(monkeypatch):
    """A single poll never gets a longer subprocess budget than the wait itself."""
    seen: list[float] = []

    def fake_run(*args, timeout=None, **kwargs):
        seen.append(timeout)
        return _status("downloading")

    monkeypatch.setattr(server, "_run_comfy", fake_run)
    clock = _install_clock(monkeypatch, start=0.0)
    clock.tick_per_read(1.0)  # the bound drains as the loop consults the clock

    result = server.download(
        action="wait", download_id="a1b2c3d4e5f6", timeout_seconds=5.0
    )

    assert result["timed_out"] is True
    assert seen == [4.0, 2.0]  # each poll gets only what is left of the 5s bound


@pytest.mark.parametrize("oversized", [float("inf"), 86_400.0])
def test_wait_for_download_clamps_an_oversized_timeout(monkeypatch, oversized):
    """An oversized bound is clamped to the ceiling, so the poll loop terminates."""
    _sequenced(monkeypatch, [_status("downloading")] * 4)

    reads = iter([0.0, 1.0, server._MAX_DOWNLOAD_WAIT_TIMEOUT + 1.0])

    def fake_monotonic():
        try:
            return next(reads)
        except StopIteration:
            pytest.fail("download(action='wait') kept polling past the clamped ceiling")

    # On the fake clock object, not on the stdlib module `server` imported.
    monkeypatch.setattr(_install_clock(monkeypatch), "monotonic", fake_monotonic)

    assert server.download(
        action="wait", download_id="a1b2c3d4e5f6", timeout_seconds=oversized
    )["timed_out"]


@pytest.mark.parametrize("bad", [float("nan"), 0.0, -1.0])
def test_wait_for_download_rejects_a_non_positive_or_nan_timeout(monkeypatch, bad):
    """NaN/0/negative are refused before the first poll."""
    calls = _sequenced(monkeypatch, [])

    with pytest.raises(server.ComfyCliError, match="timeout_seconds"):
        server.download(action="wait", download_id="a1b2c3d4e5f6", timeout_seconds=bad)

    assert calls == []


# --- R1: default wait timeout (25.0) --------------------------------------


def test_download_wait_default_timeout_is_25_seconds(monkeypatch):
    """`download(action="wait")` with no `timeout_seconds` defaults to 25.0 —
    the exact default `wait_for_download` had, and the same number `job(action=
    "wait")`'s default resolves to."""
    seen: dict = {}

    def fake_poll_download(download_id, timeout_seconds):
        seen["timeout_seconds"] = timeout_seconds
        return _status("completed")

    monkeypatch.setattr(server, "_poll_download", fake_poll_download)

    server.download(action="wait", download_id="a1b2c3d4e5f6")

    assert seen["timeout_seconds"] == 25.0


# The download family takes its id as a bare positional exactly as the jobs
# family takes `prompt_id`, so it carries the same guard: a leading dash would
# reach comfy-cli as an option, a NUL makes `subprocess.Popen` raise a bare
# ValueError, an empty id can only be a caller mistake, and an oversized one
# fails in the exec as an OSError nobody converts.
@pytest.mark.parametrize("action", ["status", "cancel", "wait"])
@pytest.mark.parametrize("bad_id", ["--help", "-o", "", "d\x001", "d" * 129])
def test_download_tools_reject_an_unusable_download_id(monkeypatch, action, bad_id):
    """A dash-led / empty / NUL-bearing / oversized id is refused before any spawn."""

    def fake_run(*args, **kwargs):
        raise AssertionError(
            f"download(action={action!r}) spawned comfy-cli with {bad_id!r}"
        )

    monkeypatch.setattr(server, "_run_comfy", fake_run)

    with pytest.raises(server.ComfyCliError, match="download_id"):
        server.download(action=action, download_id=bad_id)


def test_download_model_guards_the_id_comfy_cli_hands_back(monkeypatch):
    """The polled id is guarded too — it becomes argv on every poll."""
    _sequenced(monkeypatch, [_submit(download_id="--evil")])

    with pytest.raises(server.ComfyCliError, match="download_id"):
        _download_model("https://hf.co/x.safetensors")


# --- download_model: the LEGACY synchronous fallback ------------------------
#
# A comfy-cli that predates `model download --background` rejects the flag at
# parse time, and `download_model` falls back to the old one-shot synchronous
# call. That path keeps the old contract in full, including the no-envelope
# handling below — which is now scoped to it alone, since a
# `--background` submit returns a real envelope. `legacy_comfy_cli` is what
# makes the installed CLI look that old.


def test_download_model_echoed_phrase_does_not_reach_the_fallback(
    patched_run, monkeypatch
):
    """A caller cannot forge the version gap through its own `url`.

    The stake here is the highest of the echoed-argv group: the degrade is not a
    label but a re-run, so a false `--background` gap would silently repeat a
    multi-GB transfer the failed submit may already have started. `url` /
    `relative_path` / `filename` are the caller's, and Click echoing one back in
    a usage error lands on the same exit 2 with no envelope
    `_is_missing_option_error` reads — so the subtraction has to run before the
    fallback does.
    """

    async def _never(*args, **kwargs):
        raise AssertionError("the legacy foreground fallback must not run")

    monkeypatch.setattr(server, "_run_comfy_async", _never)
    url = "https://hf.co/x.safetensors?q=No such option: --background"
    patched_run(
        "",
        returncode=2,
        stderr=(
            "Usage: comfy model download [OPTIONS]\n"
            f"Error: Invalid value for '--url': {url!r} is not reachable."
        ),
    )

    with pytest.raises(server.ComfyCliError):
        _download_model(url)


def test_download_model_echoed_phrase_survives_the_url_scrub(patched_run, monkeypatch):
    """The forgery guard subtracts a SCRUBBED value, because it reads a scrubbed message.

    The message `_phrase_is_only_the_caller_s` searches is masked on its way to
    the client, so a `url` whose echo is rewritten there — query dropped — no
    longer matches the raw value the subtraction removes. Left unscrubbed on the
    value side, `str.replace` finds nothing, the forged phrase survives the
    discount, and the fallback re-runs the transfer this guard exists to refuse.
    The phrase sits OUTSIDE the URL token (`_URL_RE` stops at whitespace), which
    is what keeps it legible in the scrubbed message at all.
    """

    async def _never(*args, **kwargs):
        raise AssertionError("the legacy foreground fallback must not run")

    monkeypatch.setattr(server, "_run_comfy_async", _never)
    url = "https://hf.co/x.safetensors?token=SECRETTOKEN No such option: --background"
    patched_run(
        "",
        returncode=2,
        stderr=(
            "Usage: comfy model download [OPTIONS]\n"
            f"Error: Invalid value for '--url': {url!r} is not reachable."
        ),
    )

    with pytest.raises(server.ComfyCliError) as excinfo:
        _download_model(url)

    # ...and the raise that refused the forgery still masks the credential.
    assert "SECRETTOKEN" not in str(excinfo.value)


def test_download_model_falls_back_with_a_colliding_filename(
    patched_async_run, legacy_comfy_cli
):
    """A benign `filename` that COLLIDES with Click's phrase keeps the fallback.

    The regression this pins is the sharpest consequence of an unbounded
    subtraction: `filename="background"` is an ordinary bare name, but it is
    also a substring of `No such option: --background`, so discounting it
    unconditionally would erase the flag out of comfy-cli's OWN message, make
    `_phrase_is_only_the_caller_s` report a forgery, and `raise` past
    `_legacy_foreground_download` — turning a download that works on a
    pre-`--background` comfy-cli into an outright failure. Unlike the verb
    sites, where an over-subtraction costs only the friendly message, here the
    suppressed degrade is the only path that performs the transfer.
    """
    patched_async_run(stderr="Done in 9.1s. Saved to /models/background")

    result = _download_model("https://hf.co/background", filename="background")

    assert result["ok"] is True
    assert result["background_unsupported"] is True


def test_download_model_synthesizes_success_on_plain_exit(
    patched_async_run, legacy_comfy_cli
):
    """`comfy model download` streams text + exits 0, no envelope -> success.

    The download landed on disk (exit 0), so instead of raising the
    "returned no JSON" false negative — which would invite a bandwidth-expensive
    retry of a multi-GB fetch — a success payload is synthesized carrying the
    CLI's printed tail (where "Done in …" and the saved path live).
    """
    patched_async_run(
        stderr="Downloading x.safetensors...\nDone in 55.8s. Saved to /models/x.safetensors",
    )

    result = _download_model("https://hf.co/x.safetensors")

    assert result["ok"] is True
    assert result["action"] == "model download"
    assert "Done in 55.8s" in result["message"]


def test_download_model_nonzero_exit_still_raises(patched_async_run, legacy_comfy_cli):
    """A real download failure (non-zero exit, no envelope) must still raise."""
    patched_async_run(returncode=1, stderr="HTTP 404: model not found")

    with pytest.raises(server.ComfyCliError, match="returned no JSON"):
        _download_model("https://hf.co/missing.safetensors")


def test_download_model_synthesizes_despite_stray_non_envelope_json(
    patched_async_run, legacy_comfy_cli
):
    """A stray non-envelope JSON line on a clean download exit is still success.

    `_last_json_object` returns any JSON object (not just `type==envelope`), so a
    diagnostic line that happens to parse must NOT be mistaken for a result
    envelope and unwrapped into a spurious failure.
    """
    patched_async_run(
        '{"level": "info", "msg": "connection reused"}\n',
        stderr="Done in 12.3s. Saved to /models/x.safetensors",
    )

    result = _download_model("https://hf.co/x.safetensors")

    assert result["ok"] is True
    assert result["action"] == "model download"
    assert "Done in 12.3s" in result["message"]


def test_download_model_envelope_then_diagnostic_keeps_envelope_data(
    patched_async_run, legacy_comfy_cli
):
    """A real envelope FOLLOWED BY a diagnostic JSON line still wins.

    `_last_json_object` prefers a `type==envelope` object over a later plain JSON
    line, so a trailing diagnostic must NOT null out `real_envelope` and demote a
    genuine success into the synthesized fast-path — the envelope's `data` (the
    real saved-path metadata) must be returned, not the printed-text stopgap.
    """
    patched_async_run(
        '{"type": "envelope", "ok": true, "data": {"saved": "/models/x"}}\n'
        '{"level": "info", "msg": "cleanup done"}\n'
    )

    result = _download_model("https://hf.co/x.safetensors")

    # The legacy marker rides along on the envelope's own data, which is
    # otherwise returned verbatim.
    assert result == {"saved": "/models/x", "background_unsupported": True}


def test_download_model_error_envelope_then_diagnostic_still_raises(
    patched_async_run, legacy_comfy_cli
):
    """An error envelope followed by a diagnostic line still raises, not synthesized.

    Even on exit 0, a trailing diagnostic JSON line must not mask an earlier
    error envelope as a synthesized success — the error envelope is preferred and
    propagates its code.
    """
    patched_async_run(
        '{"type": "envelope", "ok": false, '
        '"error": {"code": "download_failed", "message": "checksum mismatch"}}\n'
        '{"level": "info", "msg": "cleanup done"}\n'
    )

    with pytest.raises(server.ComfyCliError, match=r"download_failed"):
        _download_model("https://hf.co/x.safetensors")


def test_download_model_still_honors_a_real_error_envelope(patched_run):
    """A real error envelope on download still raises with its code (not synthesized)."""
    patched_run(
        {
            "type": "envelope",
            "ok": False,
            "error": {"code": "download_failed", "message": "checksum mismatch"},
        }
    )

    with pytest.raises(server.ComfyCliError, match=r"download_failed"):
        _download_model("https://hf.co/x.safetensors")


def test_download_model_keeps_saved_path_tail_on_verbose_output(
    patched_async_run, legacy_comfy_cli
):
    """A verbose multi-GB fetch caps to the TAIL so the saved-path survives.

    `comfy model download` streams progress noise ahead of the `Done in …` /
    saved-path tail that the synthesized payload exists to surface. A front-slice
    cap would drop that tail as noise, so the message must keep the last chars.
    """
    tail = "Done in 903.4s. Saved to /models/checkpoints/big.safetensors"
    noise = "\n".join(f"Downloading... {i}% ({i * 40} MiB)" for i in range(100))
    patched_async_run(stderr=f"{noise}\n{tail}")

    result = _download_model("https://hf.co/big.safetensors")

    assert result["ok"] is True
    assert len(result["message"]) <= 1000
    assert "Saved to /models/checkpoints/big.safetensors" in result["message"]


def test_download_model_fallback_omits_url_when_no_output(
    patched_async_run, legacy_comfy_cli
):
    """The no-output fallback message must not echo the (possibly signed) URL.

    A `model download` URL can carry a token / userinfo in its query string; the
    synthesized fallback lands in the tool response and host logs, so it reports
    only the flag-free `model download` action, never the raw args.
    """
    patched_async_run()  # exit 0 with no stdout/stderr -> fallback message

    result = _download_model("https://hf.co/x.safetensors?sig=SECRETTOKEN")

    assert result["ok"] is True
    assert "SECRETTOKEN" not in result["message"]
    assert "hf.co" not in result["message"]
    assert "model download" in result["message"]


def test_download_model_legacy_timeout_kills_the_transfer_and_guides_the_caller(
    patched_async_run, legacy_comfy_cli, monkeypatch
):
    """A waited fallback that overruns its bound kills the transfer and says so.

    The bytes were moving inside THIS call, so unlike
    the `--background` path there is no detached worker left to poll — the
    transfer is dead and a partial file may be on disk with no `download_id` to
    check it with. The error has to carry all of that, plus the way out.
    """
    # Shrink the MINIMUM, not the cap, so a fraction-of-a-second budget is still
    # big enough to spawn under: `_DOWNLOAD_SYNC_TIMEOUT` has to stay real so the
    # retry guidance quotes the number a caller would actually pass.
    monkeypatch.setattr(server, "_MIN_LEGACY_DOWNLOAD_TIMEOUT", 0.05)
    # `server`'s deadline arithmetic runs on the fake clock, so the rejected
    # submit hands the transfer the WHOLE sub-second budget however long the
    # thread-pool hop really took — a slow runner can no longer divert this into
    # the exhausted-remainder refusal. The bound itself is still real wall time:
    # `_run_comfy_async` spends it in `asyncio.wait_for`, on the loop's own clock.
    _install_clock(monkeypatch)
    logged: list[dict] = []
    monkeypatch.setattr(
        failure_log,
        "_log_failure",
        lambda kind, args, **kwargs: logged.append({"kind": kind, **kwargs}),
    )
    # A child that outlives its deadline, having printed some progress first: the
    # runner's drain reads that into its sinks before the bound cancels it, which
    # is the whole reason those sinks are owned by the caller rather than by the
    # reader coroutine.
    procs = patched_async_run(stderr="Downloading big.safetensors... 12%", hang=True)

    with pytest.raises(server.ComfyCliError) as excinfo:
        _download_model(
            "https://hf.co/big.safetensors",
            relative_path="models/checkpoints",
            filename="big.safetensors",
            # Enough budget to start the transfer, nowhere near enough to finish.
            timeout_seconds=0.3,
        )

    message = str(excinfo.value)
    assert excinfo.value.timed_out is True
    # The original diagnosis is APPENDED to, not replaced — including the stderr
    # tail the CANCELLED reader had already collected.
    assert "comfy-cli timed out after" in message
    assert "Downloading big.safetensors... 12%" in message
    assert "predates `model download --background`" in message
    # Name the exact partial file: `filename` was supplied, so it is knowable.
    assert "models/checkpoints/big.safetensors" in message
    assert "timeout_seconds" in message and "1800" in message  # how to retry
    assert "upgrade comfy-cli" in message
    # The process TREE was killed rather than left to keep writing.
    assert procs[0].killed is True
    assert [record["kind"] for record in logged] == ["timeout"]


def test_download_model_legacy_timeout_names_the_folder_without_a_filename(
    patched_async_run, legacy_comfy_cli, monkeypatch
):
    """Without `filename` the basename is comfy-cli's to derive, so name the dir.

    Guessing a name from the URL would send the caller looking for the wrong
    file — worse than reporting the folder the partial is somewhere inside.
    """
    monkeypatch.setattr(server, "_MIN_LEGACY_DOWNLOAD_TIMEOUT", 0.05)
    # `server`'s deadline arithmetic runs on the fake clock, so the rejected
    # submit hands the transfer the WHOLE sub-second budget however long the
    # thread-pool hop really took — a slow runner can no longer divert this into
    # the exhausted-remainder refusal. The bound itself is still real wall time:
    # `_run_comfy_async` spends it in `asyncio.wait_for`, on the loop's own clock.
    _install_clock(monkeypatch)
    patched_async_run(hang=True)

    with pytest.raises(server.ComfyCliError) as excinfo:
        _download_model("https://hf.co/big.safetensors", timeout_seconds=0.3)

    message = str(excinfo.value)
    assert "models/ (relative to the workspace root" in message  # the default dir
    assert "name from the URL" in message


@pytest.mark.parametrize("wait", [False, True])
def test_download_model_legacy_timeout_at_the_cap_does_not_suggest_a_bigger_bound(
    patched_async_run, legacy_comfy_cli, monkeypatch, wait
):
    """A bound that WAS the cap makes "raise timeout_seconds" dead advice.

    Keyed off the effective bound, not off `wait`, because both callers here were
    already capped: `wait=False` never reads `timeout_seconds` on this path, and a
    waiting caller who passed a value at or above the cap was clamped to it. Either
    way, pointing them at the parameter would send them round a loop that changes
    nothing — the upgrade route is the real one.
    """
    monkeypatch.setattr(server, "_DOWNLOAD_SYNC_TIMEOUT", 0.05)
    patched_async_run(hang=True)

    with pytest.raises(server.ComfyCliError) as excinfo:
        # `timeout_seconds` far above the (shrunken) cap, so the waiting call is
        # clamped to it exactly as `wait=False` always is.
        _download_model(
            "https://hf.co/big.safetensors", wait=wait, timeout_seconds=30.0
        )

    message = str(excinfo.value)
    assert "retry with a larger `timeout_seconds`" not in message
    assert "cannot widen it" in message
    assert "upgrade comfy-cli" in message


def test_download_model_legacy_timeout_message_redacts_the_signed_url(
    patched_async_run, legacy_comfy_cli, monkeypatch
):
    """The argv echoed in a timeout must not carry the URL's credential.

    A CivitAI / HuggingFace model URL keeps its token in a `?token=…` query (or in
    `<user>:<pass>@` userinfo), and this message lands in the tool response the MCP
    client renders and in the host's logs — the same exposure that makes
    `_synthesize_plain_result` omit raw args altogether.
    """
    monkeypatch.setattr(server, "_DOWNLOAD_SYNC_TIMEOUT", 0.05)
    patched_async_run(hang=True)

    with pytest.raises(server.ComfyCliError) as excinfo:
        _download_model(
            "https://<user>:<pw>@hf.co/big.safetensors?token=SECRETTOKEN", wait=False
        )

    message = str(excinfo.value)
    assert "SECRETTOKEN" not in message
    assert "<user>:<pw>" not in message
    # Masked, not dropped: which command wedged is still legible.
    assert "model download --url https://***@hf.co/big.safetensors" in message


@pytest.mark.parametrize(
    ("relative_path", "filename", "expected"),
    [
        # No `relative_path` -> comfy-cli's own DEFAULT_COMFY_MODEL_PATH.
        (None, None, "models/ (relative"),
        (None, "x.safetensors", "models/x.safetensors (relative"),
        ("models/loras", None, "models/loras/ (relative"),
        ("models/loras", "x.safetensors", "models/loras/x.safetensors (relative"),
    ],
)
def test_legacy_download_partial_names_what_it_can(relative_path, filename, expected):
    """The exact path is only knowable when the caller supplied `filename`.

    Without it comfy-cli derives the basename from the URL, so naming a guessed
    file would send the caller looking for the wrong one — report the directory.
    """
    described = server._legacy_download_partial(relative_path, filename)

    assert described.startswith(expected)
    if not filename:
        assert "name from the URL" in described


def test_download_model_legacy_non_timeout_failure_propagates_unwrapped(
    patched_async_run, legacy_comfy_cli
):
    """Only a TIMEOUT gets the partial-file guidance; a real failure passes through.

    A 404 or a checksum mismatch is comfy-cli's own verdict — dressing it up as
    "the transfer was killed at its bound, a partial may remain" would be a lie.
    """
    patched_async_run(returncode=1, stderr="HTTP 404: model not found")

    with pytest.raises(server.ComfyCliError) as excinfo:
        _download_model("https://hf.co/missing.safetensors")

    message = str(excinfo.value)
    assert "HTTP 404" in message
    assert excinfo.value.timed_out is False
    assert "INCOMPLETE file may remain" not in message


def test_download_model_legacy_cancellation_reaps_the_transfer(
    patched_async_run, legacy_comfy_cli, monkeypatch
):
    """Cancelling the tool call must kill the transfer, not orphan it.

    This is what `asyncio.to_thread(_run_comfy, …)` could not do: its cancellation
    never reached the thread, so an MCP cancel notification (or a stdio shutdown
    tearing the task group down) left `comfy model download` and its multi-GB
    partial running, killable only by pid.
    """
    procs = patched_async_run(hang=True)

    async def drive():
        # Wrap the fixture's fake so the cancel fires at a DETERMINISTIC point —
        # once the fallback child exists. Cancelling on a fixed number of loop
        # turns would race the `to_thread` hop the rejected submit makes first.
        spawned = asyncio.Event()
        fake_exec = server.asyncio.create_subprocess_exec

        async def notifying_exec(*args, **kwargs):
            proc = await fake_exec(*args, **kwargs)
            spawned.set()
            return proc

        monkeypatch.setattr(server.asyncio, "create_subprocess_exec", notifying_exec)
        task = asyncio.ensure_future(
            server.download_model("https://hf.co/big.safetensors", wait=False)
        )
        await spawned.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(drive())

    assert len(procs) == 1
    assert procs[0].killed is True  # the `finally` fired


# --- the grouped `download(action=...)` tool: action enum ---------------------
#
# Mirrors `test_jobs.py`'s "action enum" section — `download` replaces
# `download_status` / `wait_for_download` / `cancel_download` the same way
# `job` replaced its own six, but stays a plain `def` tool (see this module's
# docstring for why no off-load proof is needed here).


def test_download_rejects_an_unknown_action(monkeypatch):
    def fake_run(*args, **kwargs):
        raise AssertionError("no comfy-cli child may be spawned")

    monkeypatch.setattr(server, "_run_comfy", fake_run)

    with pytest.raises(server.ComfyCliError, match="invalid download action"):
        server.download(action="bogus", download_id="a1b2c3d4e5f6")


def test_download_bad_action_error_names_the_valid_ones(monkeypatch):
    monkeypatch.setattr(server, "_run_comfy", lambda *a, **k: {})

    with pytest.raises(server.ComfyCliError, match=r"'status'.*'wait'.*'cancel'"):
        server.download(action="delete", download_id="a1b2c3d4e5f6")


# --- extraneous-parameter policy: REJECT LOUDLY --------------------------------


@pytest.mark.parametrize("action", ["status", "wait", "cancel"])
def test_download_missing_required_download_id_is_rejected(monkeypatch, action):
    """Every action requires `download_id`; a missing one is named by ACTION
    and PARAM rather than falling through to `argv._guard_download_id("")`'s
    generic message — the exact shape `job`'s `prompt_id` check uses."""

    def fake_run(*args, **kwargs):
        raise AssertionError(f"{action} spawned comfy-cli with no download_id")

    monkeypatch.setattr(server, "_run_comfy", fake_run)

    with pytest.raises(server.ComfyCliError, match=f"action={action!r}.*download_id"):
        server.download(action=action)


@pytest.mark.parametrize("action", ["status", "cancel"])
def test_download_rejects_a_supplied_timeout_seconds_where_unused(no_spawn, action):
    """`timeout_seconds` is only for "wait" — supplying it elsewhere is REJECT
    LOUDLY, not a silent no-op."""
    with pytest.raises(
        server.ComfyCliError,
        match=rf"download\(action={action!r}\) does not take timeout_seconds",
    ) as excinfo:
        server.download(action=action, download_id="a1b2c3d4e5f6", timeout_seconds=5.0)
    assert "'wait'" in str(excinfo.value)


# --- tool docstring budget (<=245 est. tokens) + R6 disambiguation ------------

# 220 -> 245 when the "cancel" bullet named the field a caller has to branch on.
# The bullet used to end at "stop a running transfer and its partial file",
# which is exactly the reading that made a no-op cancel look like a success: the
# payload comfy-cli returns for a cancel that stopped nothing is a status row
# reading `completed` / `error: null`, so an agent told only that the action
# stops transfers has no reason to look past it. Naming `cancelled` (and
# `changed` / `note`) is ~25 tokens, and it is the cheapest place to spend them
# — this is the one text the model reads BEFORE it calls. Kept deliberately
# tight, like the whole-payload ceiling in `test_payload_budget.py`: the next
# growth is a decision too.
#
# 245 -> 255 for the size check, and this is that decision. The docstring sat at
# 244 of 245, and the first cut of the `completed`-is-not-proof correction added
# the size check to `download_model` alone while the CHANGELOG and the comment
# above `download` both claimed BOTH said it. `download` is the tool that
# REPORTS `completed`, so it is the one that has to name the only check
# available against a transfer that completed with a web page in it (2 of 6
# panel reviewers). The clause cost 12 tokens; rewording the two proof clauses
# into one sentence paid 5 of them back, and the remaining 6 are bought here
# rather than by dropping something an agent branches on. Measured 251 of 255.
_DOWNLOAD_DOC_BUDGET_TOKENS = 255


def test_download_tool_docstring_within_its_own_token_budget():
    tree = ast.parse(_SERVER_SRC.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "download":
            doc = ast.get_docstring(node)
            assert doc is not None
            est_tokens = len(doc) // 4
            assert est_tokens <= _DOWNLOAD_DOC_BUDGET_TOKENS, (
                f"download() docstring ~{est_tokens} est. tokens"
            )
            return
    pytest.fail("download() tool not found in server.py")


def test_download_docstring_disambiguates_from_download_model():
    """R6: the mis-selection this consolidation makes newly plausible is a
    caller reaching for `download` to START a transfer — the shape
    `download_model` alone has, but `download` now shares its NAME'S root
    word with. The opening sentence has to close that gap before anything
    else in the docstring, and has to name the tool that actually starts one.
    """
    doc = server.download.__doc__ or ""
    first_line = doc.strip().splitlines()[0]

    assert first_line == (
        "Track a transfer already started by download_model; does NOT start one."
    )
    assert "download_model" in doc


def test_download_has_no_url_parameter():
    """R6 prose tripwire: `download` must never grow a `url` (or similar
    submit-shaped) parameter — that is exactly the shape that would let
    `download(url=...)` look like it starts a transfer, the confusion the
    docstring's opening line exists to head off. Starting one stays
    `download_model`'s job alone."""
    import inspect

    params = set(inspect.signature(server.download).parameters)
    assert "url" not in params
    assert params == {"action", "download_id", "timeout_seconds"}


# --- the handle a caller reads BACK OUT --------------------------------------
#
# comfy-cli keys a download's handle `id` — in `model download-status` and in
# its `model downloads` listing alike — while every tool here takes it as
# `download_id`, the convention `instructions.INSTRUCTIONS` states outright.
# The two used to disagree on the way OUT, so an agent that read a handle off
# one result and fed it into the next call had to know to rename the key: a
# discovery failure that fails quietly rather than loudly, because the value
# was right and only the label was wrong. The sharpest instance was the
# timed-out payload, which carried BOTH spellings for the SAME value at
# different nesting levels. These tests pin the round trip.

_HANDLE = "a1b2c3d4e5f6"


def test_every_download_payload_hands_its_handle_back_unrenamed(monkeypatch):
    """Read `download_id` out of ANY download payload; pass it straight back.

    Covers every surface a handle can come from — the submit envelope, a
    waited `download_model`, and the grouped tool's three actions — and then
    actually feeds each handle into `download(action="status"/"cancel")`, so
    the assertion is the round trip itself rather than a key's presence.
    """
    _sequenced(
        monkeypatch,
        [
            _submit(),  # download_model(wait=False)
            _submit(),  # download_model(wait=True): the submit
            _status("completed"),  #                 ... then its poll
            _status("completed"),  # download(action="wait")
            _status("downloading"),  # download(action="status")
            _status("cancelled"),  # download(action="cancel")
        ],
    )

    payloads = [
        _download_model("https://hf.co/x.safetensors", wait=False),
        _download_model("https://hf.co/x.safetensors"),
        server.download(action="wait", download_id=_HANDLE),
        server.download(action="status", download_id=_HANDLE),
        server.download(action="cancel", download_id=_HANDLE),
    ]

    # Subscript, not `.get("download_id") or .get("id")`: the documented key is
    # simply there, on every one of them.
    handles = [payload["download_id"] for payload in payloads]
    assert handles == [_HANDLE] * len(payloads)

    replayed = _sequenced(monkeypatch, [_status("completed")] * (2 * len(handles)))
    for handle in handles:
        server.download(action="status", download_id=handle)
        server.download(action="cancel", download_id=handle)
    assert [call[2] for call in replayed] == [_HANDLE] * (2 * len(handles))


def test_comfy_clis_own_id_survives_alongside_the_documented_name(monkeypatch):
    """The engine's `id` is KEPT, not renamed — this adds a spelling only."""
    _sequenced(monkeypatch, [_status("completed")])

    result = server.download(action="wait", download_id=_HANDLE)

    assert result["download_id"] == _HANDLE
    assert result["id"] == _HANDLE


def test_the_timed_out_payload_agrees_with_itself_at_every_level(monkeypatch):
    """One value, one spelling — the old shape's clearest symptom, closed.

    The envelope's `download_id` is this wrapper's; the `id` nested under
    `status` is comfy-cli's raw payload passed straight through. Both levels
    now key the handle `download_id`, so neither can send a caller looking for
    a key the other one uses.
    """
    _sequenced(monkeypatch, [_status("downloading")] * 10)
    _install_clock(monkeypatch, start=0.0).tick_per_read(10.0)

    result = server.download(action="wait", download_id=_HANDLE)

    assert result["timed_out"] is True
    assert result["download_id"] == _HANDLE
    assert result["status"]["download_id"] == _HANDLE
    assert result["status"]["id"] == _HANDLE


def test_the_unsupported_degrade_carries_no_handle(patched_run):
    """The one download payload that deliberately has NO `download_id`.

    A comfy-cli without the verb group also rejects `--background`, so no id
    can ever have been minted on it — the degrade's message says exactly that,
    and hanging a handle-shaped key on it would contradict it.
    """
    returncode, stdout, stderr = _NO_DOWNLOAD_STATUS
    patched_run(stdout, returncode=returncode, stderr=stderr)

    result = server.download(action="status", download_id=_HANDLE)

    assert result["unsupported"] is True
    assert "download_id" not in result


def test_the_legacy_foreground_fallback_carries_no_handle(
    patched_async_run, legacy_comfy_cli
):
    """The OTHER download payload with deliberately no `download_id`.

    A comfy-cli that predates `--background` runs the transfer in the
    foreground, so nothing is ever detached and no id is minted — the payload
    is marked `background_unsupported` instead. It never reaches
    `_with_download_id`, which is exactly why the tool docstring and the
    handshake hedge their otherwise-universal claim: an agent that subscripts
    `result["download_id"]` on the strength of an unqualified promise would
    raise `KeyError` right here.
    """
    patched_async_run(
        '{"type": "envelope", "ok": true, "data": {"saved": "/models/x"}}\n'
    )

    result = _download_model("https://hf.co/x.safetensors")

    assert result["background_unsupported"] is True
    assert "download_id" not in result


def test_the_handle_echoed_back_is_the_one_the_caller_used(monkeypatch):
    """When the engine's `id` and the caller's handle DIFFER, the caller's wins.

    Every other fixture here spells both the same, so this is the only case
    that can tell `_with_download_id`'s unconditional write apart from one that
    preferred the payload's own `id`. The choice is deliberate, not incidental:
    `download_id` is documented as the handle you pass BACK, and the caller's
    spelling is the one comfy-cli demonstrably just resolved, while reading the
    engine's `id` instead would make the timed-out envelope disagree with
    itself again — its outer level has no `id` to read, so the two nesting
    levels would go back to carrying different values for one handle, the exact
    defect this whole section closes.
    """
    caller_handle = "A1B2C3D4E5F6"  # same download, engine spells it lowercase
    _sequenced(monkeypatch, [_status("completed"), _status("downloading")] * 5)

    terminal = server.download(action="status", download_id=caller_handle)
    assert terminal["download_id"] == caller_handle
    assert terminal["id"] == _HANDLE  # comfy-cli's own, untouched beside it

    _install_clock(monkeypatch, start=0.0).tick_per_read(10.0)
    timed_out = server.download(action="wait", download_id=caller_handle)
    assert timed_out["timed_out"] is True
    # BOTH levels carry the caller's spelling — they cannot disagree.
    assert timed_out["download_id"] == caller_handle
    assert timed_out["status"]["download_id"] == caller_handle
    assert timed_out["status"]["id"] == _HANDLE


@pytest.mark.parametrize("payload", [None, "starting", 3, ["a1b2c3d4e5f6"]])
def test_a_non_dict_payload_passes_through_untouched(payload):
    """A comfy-cli answering with a non-object `data` has nowhere to hang the
    key, and rewrapping it would change the result shape — the same position
    the legacy fallback takes on its own non-object payload."""
    assert server._with_download_id(payload, _HANDLE) is payload


# ── model_type: the folder the running ComfyUI scans (comfy-cli 1.32.0+) ──


def test_download_model_threads_model_type_and_desktop_target(patched_run, monkeypatch):
    """`--type` plus the discovered Desktop port: comfy-cli asks THAT server where the type goes."""
    monkeypatch.setattr(
        server.target,
        "_forward_target",
        lambda: ("127.0.0.1", 8000, server.target._COMFY_DESKTOP_PORT_LOCK_SOURCE),
    )
    calls = patched_run(envelope(data=_submit()))

    result = _download_model(
        "https://e.x/RealESRGAN_x2.pth",
        filename="RealESRGAN_x2.pth",
        model_type="upscale_models",
        wait=False,
    )

    assert calls[0]["cmd"][4:] == [
        "model",
        "download",
        "--url",
        "https://e.x/RealESRGAN_x2.pth",
        "--type",
        "upscale_models",
        "--host",
        "127.0.0.1",
        "--port",
        "8000",
        "--filename",
        "RealESRGAN_x2.pth",
        "--background",
    ]
    assert "model_type_note" not in result


def test_download_model_type_without_a_discovered_target_forwards_none(
    patched_run, monkeypatch
):
    monkeypatch.setattr(server.target, "_forward_target", lambda: None)
    calls = patched_run(envelope(data=_submit()))

    _download_model("https://e.x/a.pth", model_type="loras", wait=False)

    assert calls[0]["cmd"][4:] == [
        "model",
        "download",
        "--url",
        "https://e.x/a.pth",
        "--type",
        "loras",
        "--background",
    ]


def test_download_model_type_and_relative_path_are_refused_together(patched_run):
    calls = patched_run(envelope(data=_submit()))

    with pytest.raises(server.ComfyCliError, match="not both"):
        _download_model(
            "https://e.x/a.pth", relative_path="models/loras", model_type="loras"
        )
    assert calls == []


@pytest.mark.parametrize(
    "bad", ["../custom_nodes", "models/loras", "/etc", "-rf", "a\\b", ".x"]
)
def test_download_model_rejects_a_model_type_that_is_not_one_folder(patched_run, bad):
    calls = patched_run(envelope(data=_submit()))

    with pytest.raises(server.ComfyCliError, match="model_type"):
        _download_model("https://e.x/a.pth", model_type=bad)
    assert calls == []


def test_an_older_comfy_cli_falls_back_to_the_workspace_folder_and_says_so(
    patched_run, monkeypatch
):
    """1.2x-1.31 refuse a local `--type` at parse time; the workspace folder is the old behavior."""
    monkeypatch.setattr(server.target, "_forward_target", lambda: None)
    refused = envelope(
        ok=False,
        data=None,
        error={
            "code": "model_download_option_conflict",
            "message": "--type applies only to --where cloud; a local download picks its folder with --relative-path.",
        },
    )
    calls = patched_run(
        replies=[CliReply(refused, returncode=1), envelope(data=_submit())]
    )

    result = _download_model("https://e.x/a.pth", model_type="loras", wait=False)

    assert calls[1]["cmd"][4:] == [
        "model",
        "download",
        "--url",
        "https://e.x/a.pth",
        "--relative-path",
        "models/loras",
        "--background",
    ]
    assert "1.32.0" in result["model_type_note"]
    assert result["download_id"] == "a1b2c3d4e5f6"


def test_a_comfy_cli_without_host_on_download_falls_back_too(patched_run, monkeypatch):
    monkeypatch.setattr(
        server.target,
        "_forward_target",
        lambda: ("127.0.0.1", 8000, server.target._COMFY_DESKTOP_PORT_LOCK_SOURCE),
    )
    stderr = NO_SUCH_OPTION_STDERR.replace("'--background'.", "'--host'.    ")
    calls = patched_run(
        replies=[CliReply("", returncode=2, stderr=stderr), envelope(data=_submit())]
    )

    result = _download_model("https://e.x/a.pth", model_type="loras", wait=False)

    assert "--relative-path" in calls[1]["cmd"] and "--host" not in calls[1]["cmd"]
    assert "model_type_note" in result


def test_any_other_failure_is_not_retried(patched_run, monkeypatch):
    monkeypatch.setattr(server.target, "_forward_target", lambda: None)
    refused = envelope(
        ok=False,
        data=None,
        error={"code": "model_file_exists", "message": "File already exists"},
    )
    calls = patched_run(replies=[CliReply(refused, returncode=1)])

    with pytest.raises(server.ComfyCliError):
        _download_model("https://e.x/a.pth", model_type="loras", wait=False)
    assert len(calls) == 1


def test_the_legacy_type_retry_spends_the_same_budget(patched_run, monkeypatch):
    """The rejected `--type` submit's time comes out of `timeout_seconds`."""
    monkeypatch.setattr(server.target, "_forward_target", lambda: None)
    refused = envelope(
        ok=False,
        data=None,
        error={"code": "model_download_option_conflict", "message": "x"},
    )
    calls = patched_run(
        replies=[CliReply(refused, returncode=1), envelope(data=_submit())]
    )
    # 50s pass during the rejected submit (the clock reads 0 until it spawned).
    monkeypatch.setattr(server.time, "monotonic", lambda: 50.0 if calls else 0.0)

    with pytest.raises(server.ComfyCliError, match="ran out") as excinfo:
        _download_model("https://e.x/a.pth", model_type="loras", timeout_seconds=10)
    assert len(calls) == 1
    # The caller's own budget expired, so it reads as a timeout, not a failure.
    assert excinfo.value.timed_out is True


def test_the_foreground_fallback_keeps_the_model_type_note(patched_run, monkeypatch):
    """`--type` refused, then `--background` refused: the foreground result still says where it went."""
    monkeypatch.setattr(server.target, "_forward_target", lambda: None)
    refused = envelope(
        ok=False,
        data=None,
        error={"code": "model_download_option_conflict", "message": "x"},
    )

    async def fake_legacy(args, **_kw):
        return {"background_unsupported": True, "args": args}

    monkeypatch.setattr(server, "_legacy_foreground_download", fake_legacy)
    patched_run(
        replies=[
            CliReply(refused, returncode=1),
            CliReply("", returncode=2, stderr=NO_SUCH_OPTION_STDERR),
        ]
    )

    result = _download_model("https://e.x/a.pth", model_type="loras", wait=False)

    assert result["background_unsupported"] is True
    assert "--relative-path" in result["args"]
    assert "1.32.0" in result["model_type_note"]
