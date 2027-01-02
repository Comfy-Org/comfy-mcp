"""Remote-target resolution, redaction, and provenance for the run/job tools.

Leaf module over :mod:`comfy_mcp.errors` and :mod:`comfy_mcp.textutil`: it owns
everything about pointing the run/job tools (``run_workflow``, ``run_template``,
``generate_image``, the ``jobs``/``upload`` verbs) at a ComfyUI running
ELSEWHERE via ``COMFYUI_URL`` / ``COMFYUI_HOST`` (+ optional ``COMFYUI_PORT``)
instead of the implicit local default — resolution (:func:`_comfy_target`),
the ``--host``/``--port`` forward (:func:`_with_target`), userinfo/credential
redaction on the way back to the client (:func:`_redact_config_url`,
:func:`_redact_target_host`), the local-only ``download_model`` refusal
(:func:`_reject_remote_model_download`), and the divergence notes two
LOCAL-only tools (``system_stats`` / ``free_memory``) attach so an agent does
not gate a remote run on local numbers (:func:`_annotate_comfy_target`,
:func:`_target_provenance_suffix`, :func:`_with_target_provenance`). Nothing
here imports ``server``.

Everything here is private and reached as ``target._name`` — there is no
public name in this module.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from . import textutil
from .errors import ComfyCliError

# Optional: point the run/queue tools at a ComfyUI running ELSEWHERE (e.g. a GPU
# box reachable over a private network / tailnet) instead of the implicit local
# 127.0.0.1:8188. Configure with a single ``COMFYUI_URL`` (e.g.
# ``http://10.0.0.5:8188``) OR the ``COMFYUI_HOST`` (+ optional ``COMFYUI_PORT``)
# pair. When UNSET the tools behave byte-identically to the local-only default
# (no ``--host`` forwarded); when set, ``_with_target`` forwards ``--host`` /
# ``--port`` to the comfy-cli verbs that accept them (see ``_comfy_target`` /
# ``_with_target`` and ``_TARGET_AWARE_SUBCOMMANDS`` below).
DEFAULT_COMFYUI_PORT = 8188

# Escape hatch for the one tool that REFUSES to run against a configured remote:
# ``download_model``. ``comfy model download`` has no target concept at all — it
# writes into the workspace of the machine running this MCP server — so with a
# remote configured it would land the checkpoint on the wrong disk and the run
# that needed it would still fail on a missing model. That combination is
# refused (see ``_reject_remote_model_download``).
#
# The one deployment where today's behavior is CORRECT is shared storage: an NFS
# / tailnet mount where this machine's workspace models dir IS the remote's. No
# environment check can tell that apart from the wrong-disk case, and this
# server may not probe the remote to find out (AGENTS.md: comfy-cli owns all
# I/O), so it is an explicit operator assertion rather than a detection. Set it
# to ``1`` to skip the guard.
#
# Read at CALL time, never cached, so it tracks the environment the same way
# ``COMFYUI_URL`` / ``COMFYUI_HOST`` do. Only the spellings below count: an
# unrecognized value leaves the guard ARMED (fail closed), and the guard's own
# message names the value to set.
REMOTE_SHARED_MODELS_ENV = "COMFY_MCP_REMOTE_SHARED_MODELS"
_REMOTE_SHARED_MODELS_TRUE = frozenset({"1", "true", "yes", "on"})

# The comfy-cli verbs this server forwards ``--host`` / ``--port`` to: ``comfy
# run``, ``comfy run-template``, every ``comfy jobs`` subcommand, ``comfy
# upload``, and ``comfy models`` (discovery: ``search`` / ``list-folder`` /
# ``list-folders``) — every verb that SUBMITS a job, reads one back, stages the
# files a job will read, or INSPECTS what a job will find already there, which is
# the set that has to agree on which server it is talking to. ``run`` / ``jobs``
# / ``upload`` are the set comfy-cli's
# ``comfy_cli/host_port.py`` documents; ``run-template`` declares the same two
# options and resolves them through that module's own ``resolve_host_port``
# (``comfy_cli/command/templates.py``), it is just missing from that docstring's
# list.
#
# ``upload`` is here because an input file is only useful on the machine that
# RUNS the workflow reading it. Without the forward, a session with a remote
# configured staged ``upload_file``'s images into the LOCAL install's ``input``
# directory while ``run_workflow`` submitted to the remote, which then failed on
# a filename it could not see — the same submit/poll-must-agree argument as
# ``run-template``, one step earlier in the flow. comfy-cli resolves the pair for
# this verb through ``target.resolve_target`` rather than ``resolve_host_port``
# (no persisted-background-server fallback), which changes nothing here: this
# server either forwards an explicit host/port or forwards neither.
#
# Unlike ``run-template``, this one gets an explicit VERSION-SKEW error rather
# than relying on the verb's own age. ``comfy upload`` long predates its
# ``--host`` / ``--port`` options — they landed in comfy-cli 1.14.0, which is
# exactly ``_MIN_COMFY_CLI`` — so an older CLI has the verb and rejects only the
# flags, and ``_check_comfy_version`` fails OPEN (an unparseable / erroring /
# timing-out ``--version`` lets a stale install through). ``upload_file``
# therefore translates Click's "No such option" into an upgrade instruction
# instead of leaving a raw usage dump, and deliberately does NOT retry without
# the flags: the caller configured a remote, and a silent local upload is the
# exact wrong-machine bug this forward fixes. It is not a dead end either — that
# error names the workaround that does work on such a CLI, since comfy-cli
# 1.13.0's ``upload`` already resolved its address through
# ``local_address.resolve_local_host_port``, which honors ``COMFY_LOCAL_URL``
# for ANY host (it is not loopback-restricted).
#
# ``models`` (the discovery leaves ``search`` / ``list-folder`` /
# ``list-folders``, behind ``search_models``) is here for the INSPECTION analogue
# of the upload argument: it answers "what models does the install already have?"
# and, unforwarded, answered it about THIS machine while ``run_workflow``
# submitted to the remote — custom-pack folders that exist only locally reported
# as the remote's catalog, so an agent gated a run (or a redundant multi-GB
# ``download_model``) on the wrong disk. Unlike ``upload`` its flags are NEWER
# than ``_MIN_COMFY_CLI``: the ``--host`` / ``--port`` options landed on ``comfy
# models`` (Comfy-Org/comfy-cli#876) in comfy-cli 1.27.0
# (``server._MIN_MODELS_HOST_COMFY_CLI_STR``), long after the discovery leaves
# themselves, so every supported release below that has the verbs and rejects
# only the flags. ``search_models`` therefore retries once on Click's "No such
# option" by handing the same target to comfy-cli's own ``COMFY_LOCAL_URL`` in
# the child's env (the pre-flag ``comfy models`` resolves its target through
# ``resolve_target``, whose local precedence honors it for any host) — never
# without a target, since a local catalog returned as the remote's is the exact
# wrong-machine bug this fixes.
#
# ``run-template`` is here because SUBMIT and POLL must land on the SAME server.
# It backs both ``run_template`` and ``generate_image``, and while it was absent
# the submit-then-poll flow did not merely run on the wrong box, it could not
# complete at all: the run executed locally, ``job(action="wait")`` (a ``jobs``
# verb, forwarded) polled the configured remote, and the local ``prompt_id`` came back
# ``prompt_not_found`` from a queue it was never submitted to. Adding a verb here
# is only safe when comfy-cli actually accepts the flags on it — otherwise the
# forward turns every call into "No such option". There is no such window for
# this one: ``run-template`` shipped WITH both options, in the same comfy-cli
# release (1.13.0) that introduced the verb — which is at or below the floor
# ``_check_comfy_version`` enforces (``_MIN_COMFY_CLI``). A comfy-cli old enough
# to reject ``--host`` here has no ``run-template`` at all, so it fails on the
# verb before the flags are ever parsed. That argument is about RELEASED
# comfy-cli, and the floor guard deliberately fails OPEN, so a fork or source
# build carrying ``run-template`` with its options stripped would still get a
# Click usage error rather than a graceful degrade. No probe is added for it
# because the exposure is not this verb's: ``run`` and ``jobs`` have been
# forwarded unprobed all along and would fail the same way. Probing (the
# ``_comfy_run_takes_allow_spend`` shape) is the fix if that ever stops being
# hypothetical — for ALL THREE verbs, not just this one.
#
# ``validate`` and ``nodes`` are here for the same reason as ``models``: a CHECK
# must read the server the RUN lands on. Unforwarded, ``validate_workflow``, the
# template ``local_check`` and every ``nodes`` action read 127.0.0.1:8188 (or
# Comfy Desktop's port) while ``run_workflow`` submitted to ``COMFYUI_URL`` — so a
# node class present only on the remote was reported missing, and one present only
# here was reported fine and then failed the run. Both verbs carry ``--host`` /
# ``--port`` at ``_MIN_COMFY_CLI`` (1.14.0): ``validate`` and every ``nodes``
# subcommand this server calls (``ls`` / ``show`` / ``search`` / ``upstream`` /
# ``downstream`` / ``path`` / ``types`` / ``categories``), so no version probe is
# needed. ``nodes refresh`` has no such options at that floor, and nothing here
# calls it.
#
# Two limits, both in comfy-cli and both handled in :func:`_with_target`:
#   * comfy-cli fetches a LIVE catalog from loopback hosts only in local mode
#     (``cql.engine._load_from_target`` refuses any other host as a potential
#     SSRF). So forwarding helps a loopback target (a Desktop port, an SSH
#     tunnel); a non-loopback one is refused HERE, up front, with a route this
#     server's caller can take (``object_info_path``) — not forwarded into a
#     guaranteed comfy-cli refusal whose hint names flags the caller cannot pass,
#     and not left reading 127.0.0.1 and answering for the wrong server.
#   * A saved catalog (``object_info_path`` -> ``--input``) is read before any
#     host, so with ``--input`` on the argv nothing is forwarded and the target is
#     not even resolved: a malformed ``COMFYUI_URL`` must not break an offline
#     check.
#
# Deliberately NOT forwarded:
#   * ``env`` / ``download`` / ``templates`` /
#     ``generate`` / the lifecycle verbs take NO ``--host`` / ``--port`` at all,
#     so forwarding would error "No such option" — they stay local-only. That is
#     not always a functional limit: ``download`` still collects a REMOTE job's
#     files, because it resolves the ``prompt_id`` from the state file this
#     machine wrote at submit (which records absolute ``/view`` URLs on the
#     remote) instead of asking a server — see ``fetch_outputs``.
# Forwarding is a no-op for the local default regardless, so unconfigured
# behavior is unchanged for every tool.
_TARGET_AWARE_SUBCOMMANDS = frozenset(
    {"run", "run-template", "jobs", "upload", "models", "validate", "nodes"}
)

# Verbs whose live answer is a catalog read (see the limits above).
_CATALOG_SUBCOMMANDS = frozenset({"validate", "nodes"})


def _host_is_loopback(host: str) -> bool:
    """Mirror of comfy-cli's ``cql._net.is_loopback_host`` (same rule, same inputs).

    ``localhost`` or any address :mod:`ipaddress` calls loopback (127.0.0.0/8,
    ``::1``). Anything else, a DNS name included, is not loopback — which is the
    answer comfy-cli's catalog guard reaches for it.
    """
    h = _strip_brackets(host.strip()).lower()
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _strip_brackets(host: str) -> str:
    """Strip surrounding ``[...]`` from a bracketed IPv6 host for consistency.

    ``urlparse`` already returns an IPv6 ``.hostname`` bracket-free, so normalize
    a bracketed ``COMFYUI_HOST`` (``[::1]``) the same way — both config paths then
    forward a bare host to comfy-cli, which re-brackets it when building its URL.
    """
    if host.startswith("[") and host.endswith("]"):
        return host[1:-1]
    return host


_SCHEME_PREFIX = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")


def _redact_config_url(url: str) -> str:
    """:func:`textutil._redact_url`, plus the query/fragment/params a secret hides in.

    :func:`_comfy_target`'s errors echo the offending ``COMFYUI_URL`` back, and
    that text is quoted onward — into ``server_info``'s ``comfy_target`` block,
    into :func:`_malformed_target_note`, and into the message
    :func:`_target_provenance_suffix` appends to a raised error — so it reaches
    the model's context and any transcript of it. Userinfo is not the only place
    a credential rides in: an auth-proxied ComfyUI is routinely addressed as
    ``https://host/?token=…``, and a value written that way is echoed back the
    moment ANY of the checks below rejects it — the ``https`` scheme most of
    all, which is what such a proxy is usually reached over.

    ``;`` is cut alongside them because ``urlparse`` splits ``;params`` off the
    last path segment: ``http://host:8188/;token=…`` carries a secret with no
    ``?`` anywhere in it, and is rejected (and echoed) by the same check. It is
    searched only from after the scheme separator, the way
    :func:`textutil._redact_url` bounds its own netloc scan — a ``;`` before that
    is inside the scheme, and cutting there would take the host and port with it.

    All three are replaced WHOLESALE rather than parsed for key names: what makes
    the value diagnosable is the scheme, host and port, so nothing in any of them
    is worth echoing — and a placeholder still tells the user they wrote one,
    which "silently dropped" would not.
    """
    masked = textutil._redact_url(url)
    # `_redact_url` masks only an `@` before the first `/`, `?` or `#`, because
    # a URL's path may hold a stray `@`. A COMFYUI_URL may hold no path at all
    # (every path is rejected), so here ANY `@` after the scheme separator is
    # userinfo, and two realistic spellings would otherwise slip past it and be
    # echoed raw by the earlier malformed-port or path checks: a password with
    # a `/`, `?` or `#` in it (a `<user>:ab/cd` userinfo; base64 tokens carry
    # `/`), and a protocol-relative value (no scheme, leading `//`). Masking up to the
    # LAST `@` can only hide more, never less -- unless a delimiter sits before
    # that `@`. Then the boundary is ambiguous: in `http://h:8188/?token=a@b`
    # the `@` is inside the query, and keeping the text after it would delete
    # the `?` the query cut below needs and echo `b`. With `/`, `?`, `#` or `;`
    # before the last `@`, nothing after the scheme is kept.
    # Only a leading RFC 3986 scheme counts as the separator: a `://` later on
    # sits inside a query, fragment or `;params` value, and scanning for
    # userinfo from there would keep (and echo) everything before it.
    scheme = _SCHEME_PREFIX.match(masked)
    if scheme:
        user_from = scheme.end()
    elif masked.startswith("//"):
        user_from = 2
    else:
        user_from = 0
    if "@" in masked[user_from:]:
        userinfo, after_at = masked[user_from:].rsplit("@", 1)
        if any(c in userinfo for c in "/?#;"):
            return f"{masked[:user_from]}<redacted>"
        masked = f"{masked[:user_from]}***@{after_at}"
    cuts = [
        i
        for i in (masked.find("?"), masked.find("#"), masked.find(";", user_from))
        if i != -1
    ]
    if not cuts:
        return masked
    cut = min(cuts)
    return f"{masked[: cut + 1]}<redacted>"


_COMFY_DESKTOP_PORT_LOCK_SOURCE = "comfy_desktop_port_lock"


def _comfy_desktop_port_locks_dir() -> Path | None:
    """The platform-specific ``Comfy Desktop/port-locks`` directory, or None.

    Comfy Desktop (the Electron app) writes one JSON file per port it is
    CURRENTLY bound to, named ``port-<N>.json`` with ``{"pid", "installationName",
    "timestamp"}`` — its own dynamic-port bookkeeping, independent of anything
    comfy-cli tracks. Locations mirror Comfy Desktop's own ``stateDir()``
    (``src/main/lib/paths.ts``) plus ``writePortLock()`` (``process.ts``):
    Electron's ``userData`` on Windows and macOS (``Comfy Desktop`` product
    name; Windows verified against a live Comfy Desktop 1.1.6.0 install), and
    ``$XDG_STATE_HOME/comfyui-desktop-2`` on Linux. Returns None (not a raise) when the platform is
    unrecognized or the directory does not exist, so a Comfy-Desktop-less
    environment resolves this fallback to "no candidates" rather than erroring
    — the same "byte-identical when nothing applies" contract every other
    branch of `_forward_target` keeps. This fallback is a branch of that
    function, not of `_comfy_target`, which stays explicit-only.
    """
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if not appdata:
            return None
        base = Path(appdata) / "Comfy Desktop"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / "Comfy Desktop"
    elif sys.platform == "linux":
        # Unlike Windows/macOS, Comfy Desktop does NOT use Electron's
        # `userData` on Linux: its `stateDir()` is `$XDG_STATE_HOME` (else
        # `~/.local/state`) joined with the package name `comfyui-desktop-2`
        # (the "Comfy Desktop" product name only reaches the path on the
        # other two platforms). Its `migrateXdgPaths()` also moves the old
        # `~/.config/Comfy Desktop/port-locks` here once (only when the state
        # dir does not exist yet; a failed copy leaves the source in place) and
        # writes only to the state dir afterwards, so the legacy location is
        # deliberately not read. A Desktop build that predates that migration
        # finds no lock and falls through to the existing default.
        base = (
            Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
            / "comfyui-desktop-2"
        )
    else:
        # An unrecognized platform gets no fallback rather than guessing at a
        # path convention that may not even apply there.
        return None
    d = base / "port-locks"
    return d if d.is_dir() else None


def _pid_is_alive(pid: Any) -> bool:
    """Best-effort liveness check for *pid*, cross-platform, never raises.

    *pid* comes from a lock file this process did not write, so it is
    accepted as an untyped JSON value, not trusted as an ``int``: a
    non-``int`` (a JSON string, float, bool, or a non-positive value) is
    rejected outright rather than coerced — ``os.kill(0, 0)`` on POSIX checks
    the CALLING process's own group and would make a lock naming pid ``0``
    look alive regardless of whether anything real is listening.

    A STALE lock file (the app crashed instead of cleaning up on exit) must
    not be trusted — this is what distinguishes "the live instance" from
    "whatever port some now-dead process last used". Unable to determine
    (permission denied, an OS quirk) errs TOWARD treating the pid as alive,
    which only means the stale-lock case falls through to the existing
    zero-or-multiple-candidates "don't guess" path below, never a wrong guess.
    """
    if type(pid) is not int or pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        # EPERM means the process exists but is not ours, so it is alive, as in
        # Comfy Desktop's own check. Desktop answers "dead" for every other
        # error; this answers "alive", which can only push a lock into the
        # "more than one live candidate, don't guess" path (the safe direction).
        return True
    return True


def _discover_comfy_desktop_port() -> int | None:
    """The single LIVE port Comfy Desktop is currently bound to, or None.

    Comfy Desktop dynamically picks a port per launch (falling back to another
    one when its preferred port is taken) and has no notion of a static
    ``COMFYUI_URL`` — so a value that was correct at config time silently goes
    stale on the app's next relaunch, with no signal that it did (a healthy
    server, a config confidently pointed at the WRONG one — the failure mode
    this fallback exists to close). Discovered by reading every
    ``port-<N>.json`` lock in :func:`_comfy_desktop_port_locks_dir`, filtering
    to ones whose recorded ``pid`` is still alive (:func:`_pid_is_alive`) — a
    lock left behind by a crashed instance names a port nothing is listening on
    anymore.

    Deliberately conservative, matching :func:`_comfy_target`'s own "raise or
    return None, never guess" discipline: returns the port ONLY when EXACTLY
    ONE live lock exists. Zero live locks means Comfy Desktop is not running
    (or was not launched through it at all) — None, same as today. More than
    one means multiple Comfy Desktop instances are genuinely running at once
    (a real, if unusual, configuration) and there is no principled way to pick
    one over the other from a lock file alone — None here too, so the existing
    local-default (or an explicit ``COMFYUI_URL``/``COMFYUI_HOST``) still
    governs rather than this fallback silently guessing wrong.

    Malformed lock files (bad JSON, a non-integer filename suffix, a missing
    ``pid`` key) are skipped individually rather than aborting the whole scan —
    they are Comfy Desktop's own files, not something this fallback should ever
    raise about.
    """
    locks_dir = _comfy_desktop_port_locks_dir()
    if locks_dir is None:
        return None
    live_ports: list[int] = []
    try:
        candidates = sorted(locks_dir.glob("port-*.json"))
    except OSError:
        return None
    for lock_path in candidates:
        try:
            port = int(lock_path.stem.removeprefix("port-"))
        except ValueError:
            continue
        if not (1 <= port <= 65535):
            continue
        try:
            data = json.loads(lock_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            # A syntactically-valid JSON value that isn't an object (a list,
            # a bare string, a number) -- data["pid"] below would raise
            # TypeError, which is NOT in the except clause, aborting the
            # whole scan instead of skipping this one malformed lock.
            continue
        try:
            pid = data["pid"]
        except KeyError:
            continue
        if _pid_is_alive(pid):
            live_ports.append(port)
    if len(live_ports) == 1:
        return live_ports[0]
    return None


def _comfy_target() -> tuple[str, int, str] | None:
    """Resolve the configured ComfyUI ``(host, port, source)``, or None for local.

    Precedence: ``COMFYUI_URL`` (a full URL, parsed into host + port) wins;
    otherwise ``COMFYUI_HOST`` (+ optional ``COMFYUI_PORT``, default
    :data:`DEFAULT_COMFYUI_PORT`). Returns ``None`` when nothing is set, so the
    tools stay byte-identical to the local-only default (no ``--host`` forwarded,
    comfy-cli's own 127.0.0.1:8188). Raises :class:`ComfyCliError` on a set but
    malformed value rather than silently retargeting to the wrong place.

    comfy-cli's ``--host`` / ``--port`` carry only a host and port, so a
    ``COMFYUI_URL`` that also names a non-``http`` scheme (``https://``), a base
    path (``/comfyui``), or a query / fragment / ``;params`` (``?token=…``) is
    REJECTED rather than silently dropped — otherwise a user asking for TLS, a
    reverse-proxy path, or an auth proxy's token would be quietly downgraded to a
    plain unauthenticated request against the bare host.
    """
    url = os.environ.get("COMFYUI_URL", "").strip()
    if url:
        # urlparse needs a scheme to populate .hostname/.port; a bare
        # "host:port" is otherwise read as scheme:path. Prefix "//" so a
        # scheme-less value parses as a netloc. urlparse itself raises
        # ValueError on a malformed value (e.g. an unbalanced IPv6 bracket
        # "http://[::1"), so it lives inside the try alongside the .port access.
        try:
            parsed = urlparse(url if "://" in url else f"//{url}")
            host, port = parsed.hostname, parsed.port
        except ValueError as exc:  # bad port, or malformed URL (IPv6 brackets)
            # urlparse's own text quotes the bad port ("...as 'ab'"), and with a
            # password containing `/`, `?` or `#` that "port" IS the start of
            # the password; drop the detail whenever userinfo may be present.
            detail = "" if "@" in url else f" ({exc})"
            raise ComfyCliError(
                f"COMFYUI_URL is malformed: {_redact_config_url(url)!r}{detail}."
            ) from exc
        if parsed.scheme and parsed.scheme != "http":
            raise ComfyCliError(
                f"COMFYUI_URL scheme {parsed.scheme!r} is not supported "
                f"({_redact_config_url(url)!r}): comfy-cli's --host/--port speak plain "
                "http only, so an https:// target would be silently downgraded. "
                "Use http://<host>:<port>."
            )
        if parsed.path not in ("", "/"):
            raise ComfyCliError(
                f"COMFYUI_URL must not include a path ({_redact_config_url(url)!r}): "
                "comfy-cli forwards only host/port, so a reverse-proxy base path "
                "would be dropped. Point COMFYUI_URL at the bare host:port."
            )
        # `params` is the `;token=abc` spelling: `urlparse` splits it off the
        # last path segment, so `http://host:8188/;token=abc` leaves `path` at
        # "/" and slips past the check above. Same silent drop, same rejection.
        if parsed.query or parsed.fragment or parsed.params:
            raise ComfyCliError(
                f"COMFYUI_URL must not include a query or fragment "
                f"({_redact_config_url(url)!r}): comfy-cli forwards only "
                "host/port, so a query or fragment (e.g. a proxy auth "
                "?token=...) would be silently dropped. The ';token=...' "
                "spelling goes the same way — it is a path parameter, so it is "
                "neither the path this checks above nor a query. Point "
                "COMFYUI_URL at the bare host:port and carry the credential "
                "another way."
            )
        # Userinfo (a `user:pass` before an `@` in the netloc) is the plain-http spelling of
        # Basic auth. urlparse files it under .username/.password, so every
        # check above passes and the host/port below would go out without it:
        # the same silent drop of auth intent, so the same rejection.
        # An `@` in the netloc is all it takes (`parsed.username` is never None
        # once one is there); a bare `@` before the host is refused too, since an
        # empty userinfo is a typo of the same intent, not a credential-free URL.
        #
        # COMFYUI_HOST is deliberately NOT refused the same way: it is forwarded
        # verbatim as `--host`, so a `user:pass@host` there reaches comfy-cli
        # intact rather than being dropped, and its echo is masked by
        # `_redact_target_host`. This check covers only the URL path, where
        # urlparse provably discards the userinfo.
        if "@" in parsed.netloc:
            raise ComfyCliError(
                f"COMFYUI_URL must not include credentials ({_redact_config_url(url)!r}): "
                "comfy-cli forwards only host/port, so a userinfo@ prefix "
                "would be silently dropped and the request sent unauthenticated. "
                "Point COMFYUI_URL at the bare host:port and carry the credential "
                "another way."
            )
        if not host:
            raise ComfyCliError(
                f"COMFYUI_URL is set but names no host: {_redact_config_url(url)!r}. "
                "Use e.g. http://<host>:8188 (or set COMFYUI_HOST/COMFYUI_PORT)."
            )
        # `port or DEFAULT` alone would treat an explicit :0 as absent and
        # silently target 8188; reject it to match the COMFYUI_PORT path.
        if port == 0:
            raise ComfyCliError(
                f"COMFYUI_URL port is out of range (1-65535): {_redact_config_url(url)!r}."
            )
        return _strip_brackets(host), port or DEFAULT_COMFYUI_PORT, "COMFYUI_URL"

    host = os.environ.get("COMFYUI_HOST", "").strip()
    raw_port = os.environ.get("COMFYUI_PORT", "").strip()
    if not host:
        # A port alone does not select a remote; raise rather than silently
        # ignoring it and defaulting back to the local 127.0.0.1:8188.
        if raw_port:
            raise ComfyCliError(
                "COMFYUI_PORT is set but COMFYUI_HOST is not; a port alone does "
                "not select a remote. Set COMFYUI_HOST (or COMFYUI_URL) to "
                "target a remote ComfyUI."
            )
        # Neither COMFYUI_URL nor COMFYUI_HOST is set: nothing is configured.
        # Comfy Desktop's port-lock fallback deliberately does NOT live here --
        # see _forward_target.
        return None
    if not raw_port:
        return _strip_brackets(host), DEFAULT_COMFYUI_PORT, "COMFYUI_HOST"
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise ComfyCliError(
            f"COMFYUI_PORT must be an integer, got {raw_port!r}."
        ) from exc
    if not (1 <= port <= 65535):
        raise ComfyCliError(f"COMFYUI_PORT is out of range (1-65535): {port}.")
    return _strip_brackets(host), port, "COMFYUI_HOST"


def _redact_target_host(host: str) -> str:
    """Mask any ``user:pass@`` before a resolved target host is echoed back.

    ``COMFYUI_URL`` is parsed with :func:`urlparse`, whose ``.hostname`` already
    drops userinfo — but ``COMFYUI_HOST`` is taken VERBATIM, so a value written
    URL-style (``<user>:<token>@host``) is carried into the tuple as-is and would
    otherwise reach the model's context, and any transcript of it, unmasked. The
    same userinfo masking :func:`_comfy_target`'s own error messages apply to the
    raw value; a host with no ``@`` is returned unchanged, which is every real
    one.

    Masked HERE rather than by delegating to :func:`textutil._redact_url`: that
    helper stops inspecting at the first ``/``, ``?`` or ``#`` because it is
    reading a URL, whose PATH may hold a stray ``@`` that is not userinfo. This
    is a bare host, where there is no path for an ``@`` to belong to — so any
    ``@`` is userinfo, and a token that happens to contain one of those
    delimiters (base64 routinely contains ``/``) would otherwise fall outside
    the inspected slice and be returned in full.
    """
    if "@" in host:
        userinfo, rest = host.rsplit("@", 1)
        # A ``?``/``#`` before the last ``@``, or query punctuation after it,
        # means the ``@`` sat inside a query (``gpu.example/?user=a@b&token=…``):
        # cutting there would drop the delimiter and echo the query's tail, so
        # mask it all. A ``/`` alone is not a signal: base64 userinfo holds one.
        if any(c in userinfo for c in "?#") or any(c in rest for c in "&=;"):
            return "***"
    masked = host if "@" not in host else f"***@{host.rsplit('@', 1)[1]}"
    # A bare host has no path, query or fragment either, so anything after the
    # first ``/``, ``;``, ``?`` or ``#`` (left once userinfo is gone) is
    # misconfiguration that can carry a token (``gpu.example/?token=…``,
    # ``gpu.example;token=…``): replaced wholesale, the way
    # :func:`_redact_config_url` treats the same parts of ``COMFYUI_URL``.
    cut = min((i for i in (masked.find(c) for c in "/;?#") if i != -1), default=-1)
    if cut != -1:
        masked = masked[:cut] + "/***"
    return masked


def _format_target_endpoint(host: str, port: int) -> str:
    """``host:port`` as ONE token, re-bracketing an IPv6 host so the port reads.

    :func:`_strip_brackets` normalizes ``[2001:db8::1]`` to the bare form every
    other consumer wants (comfy-cli re-brackets it when it builds a URL, and the
    payload note keeps ``host`` and ``port`` as separate keys). Joined with a
    colon for prose, though, that bare form renders ``2001:db8::1:8188``, where
    the port is indistinguishable from a final hextet — so the brackets go back
    on for the one caller that has to write the two as a single string.
    """
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _host_fits_local_url(host: str) -> bool:
    """Can ``host`` ride inside a ``COMFY_LOCAL_URL`` that comfy-cli will parse?

    comfy-cli IGNORES a ``COMFY_LOCAL_URL`` it cannot parse (a stderr warning,
    then its 127.0.0.1:8188 default), so handing it an empty host, or one with
    whitespace or URL-special characters, would silently answer for THIS
    machine instead of the configured target. Callers refuse such a host rather
    than forward it.
    """
    if not host or any(
        c.isspace() or not c.isprintable() or c in "/@?#[]\\" for c in host
    ):
        return False
    # A colon means an IPv6 literal, which `_format_target_endpoint` brackets.
    # Anything else (`gpu:8189`) would become `http://[gpu:8189]:8188`, a URL
    # comfy-cli cannot parse, so it would fall back to THIS machine. A zone id
    # (`%eth0`) is refused too: it needs `%25` escaping inside a URL.
    if ":" in host:
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            return False
        return "%" not in host
    return True


def _malformed_target_note(exc: ComfyCliError) -> dict[str, str]:
    """The error-shaped remote-target block for a malformed ``COMFYUI_URL``/``_HOST``.

    Shared by ``server_info`` and :func:`_annotate_comfy_target` so a broken
    config reads the same wherever it surfaces: a diagnostic FIELD rather than a
    raise, since the tools carrying it either never touch the remote
    (``system_stats`` / ``free_memory``) or exist to explain the environment
    (``server_info``). What it must not do is look like "nothing configured" —
    no remote resolves either way, but only one of the two is a typo the user
    wants to hear about. The message is :func:`_comfy_target`'s, already
    userinfo-masked.
    """
    return {
        "error": str(exc),
        "note": (
            "COMFYUI_URL/COMFYUI_HOST is set but malformed, so no remote is "
            "resolved; the submit/poll tools (run_workflow, generate_image, "
            "run_template, the jobs/queue tools, upload_file and search_models) "
            "and the saved-workflow tools (list_saved_workflows, "
            "get_saved_workflow) will raise this same error until it is fixed."
        ),
    }


def _forward_target() -> tuple[str, int, str] | None:
    """Resolve the ``(host, port, source)`` that ``--host``/``--port`` forwards.

    This is :func:`_comfy_target` (an EXPLICITLY configured target) plus one
    extra, forwarding-only fallback: Comfy Desktop's single live port-lock. It
    is deliberately NOT folded into :func:`_comfy_target`, because that function
    answers "did the operator configure a remote?" and feeds every remote-only
    guard (``download_model``'s refusal, the restart kill gate, the divergence
    notes, ``server_info``'s remote banner). A discovered same-machine Desktop is
    not a configured remote, so it must never trip those.

    The fallback stands down — returning ``None`` so comfy-cli resolves the
    address itself — whenever the operator already chose a local address with
    ``COMFY_LOCAL_URL``: ``--host``/``--port`` flags outrank that variable, so
    forwarding a discovered port would silently retarget a configured session at
    a different ComfyUI. It also stays silent when discovery is ambiguous (none,
    stale, or more than one live lock).
    """
    explicit = _comfy_target()
    if explicit is not None:
        return explicit
    if _comfy_local_url_is_set():
        return None
    desktop_port = _discover_comfy_desktop_port()
    if desktop_port is None:
        return None
    return "127.0.0.1", desktop_port, _COMFY_DESKTOP_PORT_LOCK_SOURCE


def _comfy_local_url_is_set() -> bool:
    """Whether comfy-cli's own ``COMFY_LOCAL_URL`` is set — presence only, never parsed.

    The one sanctioned read of comfy-cli's variable (``test_address_env_docs``):
    the Desktop fallback stands down for it, and ``workflow_models`` names it as
    the install its check read.
    """
    return bool(os.environ.get("COMFY_LOCAL_URL", "").strip())


def _with_target(args: tuple[str, ...]) -> tuple[str, ...]:
    """Append ``--host`` / ``--port`` to a target-aware subcommand, if configured.

    The flags are injected into the SUBCOMMAND args (after the ``run`` /
    ``run-template`` / ``jobs`` / ``upload`` / ``models`` / ``validate`` /
    ``nodes`` verb), never into the global
    ``--json`` / ``--where`` prefix, since ``--host`` / ``--port`` are
    subcommand options. A no-op for the local default (:func:`_forward_target`
    is None — note that is the FORWARDING resolver, which includes Comfy
    Desktop's discovered port, not :func:`_comfy_target`) and for any
    subcommand that doesn't accept the flags (see
    :data:`_TARGET_AWARE_SUBCOMMANDS`), so unconfigured behavior is
    byte-identical to today.

    Anything reading back "was ``--host`` sent?" — ``search_models``' version-skew
    retry is the one caller that does — must resolve through
    :func:`_forward_target` too, or it will disagree with what this function
    actually put on the argv.

    They go at the END of the subcommand args, past any positionals — Click
    parses options wherever they appear, and ``upload``'s variadic file list
    does not swallow them because they are dash-leading (a dash-leading PATH is
    refused up front by :func:`argv._validate_upload_paths`, which is the same
    property read from the other side).
    """
    # Check the verb FIRST, then resolve the target. A malformed
    # COMFYUI_URL/PORT must not brick local-only verbs (server_info's `env`,
    # download, the stop/logs lifecycle) that never touch the remote — they'd
    # otherwise raise ComfyCliError here despite ignoring the target entirely,
    # breaking the "local behavior unchanged" contract.
    if not args or args[0] not in _TARGET_AWARE_SUBCOMMANDS:
        return args
    catalog_verb = args[0] in _CATALOG_SUBCOMMANDS
    if catalog_verb and "--input" in args:
        return args
    target = _forward_target()
    if target is None:
        return args
    host, port, source = target
    if catalog_verb and not _host_is_loopback(host):
        _reject_remote_live_catalog(args[0], host, port, source)
    return (*args, "--host", host, "--port", str(port))


# Local error code on the refusal below, so a caller can tell "the check was
# never attempted because the target is remote" from "ComfyUI is not running"
# without string-matching the message.
REMOTE_LIVE_CATALOG_CODE = "remote_live_catalog"


def _reject_remote_live_catalog(verb: str, host: str, port: int, source: str) -> None:
    """Refuse a live catalog check against a non-loopback ComfyUI target.

    comfy-cli will not fetch ``/object_info`` from a non-loopback host in local
    mode, and reading 127.0.0.1 instead would answer for a server the run never
    reaches. The saved-catalog route works for any target, so name it in this
    server's own terms (``object_info_path``), not comfy-cli's flags.
    """
    endpoint = _format_target_endpoint(_redact_target_host(host), port)
    tool = "validate_workflow" if verb == "validate" else "nodes"
    raise ComfyCliError(
        f"{tool} cannot read the configured remote ComfyUI's live node catalog "
        f"({source} -> {endpoint}): comfy-cli fetches a live catalog only from "
        "this machine (a loopback address), and checking this machine instead "
        "would answer for a server the run never reaches. Save the remote's "
        "catalog once — fetch http://<that host>:<port>/object_info into a JSON "
        f"file on this machine — and pass it as `object_info_path` to {tool}. "
        "A loopback address (an SSH tunnel to the remote) also works live.",
        code=REMOTE_LIVE_CATALOG_CODE,
    )


def _remote_shared_models_optin() -> bool:
    """True when the operator asserted this workspace IS the remote's models dir.

    See :data:`REMOTE_SHARED_MODELS_ENV`. Fails CLOSED: anything outside the
    recognized truthy spellings — including an empty value, ``0`` and ``false``
    — leaves :func:`_reject_remote_model_download`'s guard armed.
    """
    return (
        os.environ.get(REMOTE_SHARED_MODELS_ENV, "").strip().lower()
        in _REMOTE_SHARED_MODELS_TRUE
    )


def _reject_remote_model_download() -> None:
    """Refuse a model download while a REMOTE ComfyUI target is configured.

    ``comfy model download`` is not in :data:`_TARGET_AWARE_SUBCOMMANDS` and has
    no ``--host`` / ``--port`` to be added to it: comfy-cli resolves the
    destination from ``get_workspace()``, i.e. the models directory of the
    machine running THIS server. So with ``COMFYUI_URL`` / ``COMFYUI_HOST``
    pointing elsewhere, a download "succeeds" onto the wrong disk — the remote
    never sees the file, and the ``run_workflow`` that needed it still fails on a
    missing model. Refuse early instead: a clear failure beats a silent success
    on the wrong machine.

    There is no remote-download mode to fall back to. Nothing in comfy-cli
    accepts a target for this verb, and ComfyUI's own HTTP surface has no
    endpoint that writes into the models directory (its uploads land in
    ``input``), so this cannot be implemented here without an upstream change —
    which is also why the guard names the ways AROUND it rather than a flag that
    would make it work.

    Deliberately NOT folded into :func:`_with_target`: that helper checks the
    verb before resolving the target precisely so a malformed ``COMFYUI_URL``
    cannot brick local-only verbs. Here the opposite is wanted — the
    caller has opted into a remote, so a malformed value should fail loudly
    rather than be ignored, and the raise comes straight out of
    :func:`_comfy_target`.
    """
    if _remote_shared_models_optin():
        return
    target = _comfy_target()
    if target is None:
        return
    host, port, source = target
    endpoint = _format_target_endpoint(_redact_target_host(host), port)
    raise ComfyCliError(
        "download_model is LOCAL-ONLY, but a remote ComfyUI is configured "
        f"({source} -> {endpoint}). `comfy model download` takes no "
        "--host/--port: it writes into the models directory of the machine "
        "running this MCP server, so that remote would never see the file and a "
        "run there would still fail on a missing model. Either (1) run the "
        "download on the remote host itself (its own comfy-cli / MCP server), "
        "or (2) if this machine's workspace models directory IS the remote's "
        "(shared storage — an NFS / tailnet mount), set "
        f"{REMOTE_SHARED_MODELS_ENV}=1 to allow the download, or (3) unset "
        "COMFYUI_URL/COMFYUI_HOST to work entirely locally. Already-submitted "
        "downloads are unaffected: download(action='status'/'wait'/'cancel') "
        "keeps working."
    )


def _reject_remote_restart() -> None:
    """Refuse a LOCAL restart while a REMOTE ComfyUI target is configured.

    ``restart_comfyui`` composes ``comfy stop`` + ``comfy launch``, and neither
    verb accepts a ``--host`` / ``--port``: comfy-cli only ever stops and
    (re)starts the ComfyUI process it launched on the machine running THIS
    server. So with ``COMFYUI_URL`` / ``COMFYUI_HOST`` pointing elsewhere, the
    call would kill and relaunch the LOCAL server while the configured remote is
    never touched — and, per the reported failure mode, report success for a
    machine it did not act on. That is a destructive wrong-machine action, so it
    is refused up front: a clear failure beats silently killing the wrong server.

    There is no remote-restart mode to fall back to, and none can be added here —
    nothing in comfy-cli's lifecycle verbs accepts a target, so restarting a
    remote is something the caller does ON the remote host. (Remoting the
    lifecycle tools is out of scope by design; they stay local-only.) Hence the
    message names how to reach the remote rather than a flag that would make this
    call do it, and there is deliberately NO shared-storage escape hatch: unlike
    a model download onto a shared volume, a process restart on the wrong host is
    never the right operation.

    Mirrors :func:`_reject_remote_model_download`, down to failing LOUDLY on a
    malformed value: the raise comes straight out of :func:`_comfy_target`,
    because the caller opted into a remote and the only open question is WHICH
    one — an unparseable answer is an error, not something to shrug off and
    restart locally. A lone ``COMFYUI_PORT`` is NOT that case: a port alone
    selects no remote (:func:`_comfy_target` raises only to flag the stray
    knob), so with neither ``COMFYUI_URL`` nor ``COMFYUI_HOST`` set this is a
    purely local session and the restart proceeds — the untracked-kill gate's
    own fail-closed read still declines to kill on that unreadable config.

    No loopback carve-out: ``COMFYUI_URL=http://127.0.0.1:<p>`` is as often an
    SSH tunnel to a remote GPU box as a second local server, and this server
    cannot tell which — the exact wrong-machine guess this guard exists to stop.

    ``COMFY_LOCAL_URL`` is refused too, through :func:`_unplaceable_target`
    like :func:`_reject_remote_node_install`: it repoints the run tools, but
    ``comfy launch`` ignores it, so the relaunched server is not the one runs
    go to.
    """
    placed = _unplaceable_target()
    if placed is None:
        return
    source, endpoint = placed
    raise ComfyCliError(
        "restart_comfyui is LOCAL-ONLY, but a remote ComfyUI is configured "
        f"({source} -> {endpoint}). It composes `comfy stop` + `comfy "
        "launch`, which take no --host/--port and only manage the ComfyUI "
        "process comfy-cli started on the machine running this MCP server — so "
        "it would kill and relaunch the LOCAL server while reporting success, "
        f"and the remote at {endpoint} was NOT touched. stop_comfyui is "
        "equally local-only and launch_comfyui refuses a configured remote "
        "too. To restart that remote, do it on the remote host "
        "itself (its own comfy-cli / MCP server, or however that ComfyUI is "
        "managed). To manage a local server from here, unset "
        "COMFYUI_URL, COMFYUI_HOST and COMFY_LOCAL_URL (a lone COMFYUI_PORT "
        "may stay)."
    )


def _unplaceable_target() -> tuple[str, str] | None:
    """``(source, redacted endpoint)`` of a target this server cannot place locally.

    The env read shared by the guards on tools that change THIS machine's
    ComfyUI workspace (:func:`_reject_remote_node_install`,
    :func:`_reject_remote_workspace_change`). ``COMFYUI_URL`` / ``COMFYUI_HOST``
    win via :func:`_comfy_target`, which raises on a malformed value; a lone
    ``COMFYUI_PORT`` selects nothing; ``COMFY_LOCAL_URL`` is read for presence
    only. No loopback carve-out. ``None`` means a purely local session.
    """
    if (
        os.environ.get("COMFYUI_URL", "").strip()
        or os.environ.get("COMFYUI_HOST", "").strip()
    ):
        target = _comfy_target()
        if target is None:
            return None
        host, port, source = target
        return source, _format_target_endpoint(_redact_target_host(host), port)
    if _comfy_local_url_is_set():
        # comfy-cli's own variable: presence only, so the value is never echoed.
        return "COMFY_LOCAL_URL", "the address it names"
    return None


def _reject_remote_node_install() -> None:
    """Refuse a LOCAL custom-node install while a REMOTE ComfyUI target is configured.

    ``install_node`` wraps ``comfy node install``, which accepts no ``--host`` /
    ``--port``: comfy-cli installs into the workspace on the machine running
    THIS server. With ``COMFYUI_URL`` / ``COMFYUI_HOST`` pointing elsewhere, the
    call would download and run third-party code here and report it installed,
    while the remote the run tools submit to never gets the pack, so the next
    run there still fails on the missing node. Same family as
    :func:`_reject_remote_restart`, with the same rules: fail loudly on a
    malformed value, ignore a lone ``COMFYUI_PORT``, and no loopback carve-out
    (``127.0.0.1:<p>`` is as often a tunnel to a remote box as a second local
    server). No shared-storage escape hatch either: unlike a model file, a node
    pack's Python dependencies install into the local environment, so a shared
    ``custom_nodes`` volume does not make the install correct on the remote.

    ``COMFY_LOCAL_URL`` is guarded too when neither variable above is set: it
    repoints the run tools with no target configured here and can name another
    machine. It is comfy-cli's variable, so only its PRESENCE is read
    (:func:`_comfy_local_url_is_set`); like a loopback ``COMFYUI_URL``, a value this
    server cannot place is refused rather than guessed at.
    """
    placed = _unplaceable_target()
    if placed is None:
        return
    source, endpoint = placed
    raise ComfyCliError(
        "install_node is LOCAL-ONLY, but the run tools are configured to submit "
        f"to a ComfyUI this server cannot place on this machine ({source} -> "
        f"{endpoint}). It wraps `comfy node install`, which takes no "
        "--host/--port and installs into the ComfyUI workspace on the machine "
        "running this MCP server, so the pack would land here and, if that "
        f"address is another machine (a loopback port can be a tunnel to one), "
        f"the ComfyUI at {endpoint} would NOT get it. Nothing was installed. To "
        "add nodes to a remote, install them on that host itself (its own "
        "comfy-cli / ComfyUI-Manager / MCP server). To install into this "
        "machine's comfy-cli workspace from here, unset COMFYUI_URL, "
        "COMFYUI_HOST and COMFY_LOCAL_URL (a lone COMFYUI_PORT may stay)."
    )


def _reject_remote_workspace_change(tool: str, command: str) -> None:
    """Refuse a LOCAL ComfyUI update or version switch while a remote is configured.

    ``update_comfyui`` (``comfy update comfy`` / ``comfy update all``) and
    ``switch_comfyui_version`` (``comfy update comfy --version``) take no
    ``--host`` / ``--port``: comfy-cli rewrites the checkout, custom nodes and
    venv on the machine running THIS server, while the remote the run tools
    submit to keeps its old code. Same rules as
    :func:`_reject_remote_node_install` (see :func:`_unplaceable_target`), and
    raised before any prompt or spawn. ``tool`` and ``command`` only name the
    caller in the message.
    """
    placed = _unplaceable_target()
    if placed is None:
        return
    source, endpoint = placed
    raise ComfyCliError(
        f"{tool} is LOCAL-ONLY, but the run tools are configured to submit to a "
        f"ComfyUI this server cannot place on this machine ({source} -> "
        f"{endpoint}). It wraps `{command}`, which takes no --host/--port and "
        "changes the ComfyUI install on the machine running this MCP server, so "
        "the change would land here and, if that address is another machine (a "
        f"loopback port can be a tunnel to one), the ComfyUI at {endpoint} would "
        "NOT get it. Nothing was changed. To update a remote, do it on that host "
        "itself (its own comfy-cli / ComfyUI-Manager / MCP server). To change "
        "this machine's ComfyUI from here, unset COMFYUI_URL, COMFYUI_HOST and "
        "COMFY_LOCAL_URL (a lone COMFYUI_PORT may stay)."
    )


def _local_launch_refusal_for_remote_target() -> dict[str, Any] | None:
    """The structured refusal ``launch_comfyui`` returns when a remote is configured.

    ``comfy launch`` is a LOCAL-ONLY lifecycle verb — it takes no ``--host`` /
    ``--port`` and always spawns ComfyUI on the machine running THIS server. So
    with ``COMFYUI_URL`` / ``COMFYUI_HOST`` pointing elsewhere, a launch would
    start a SECOND local process while the configured remote is never touched,
    reporting an unqualified success that hides the substitution. Same family as
    :func:`_reject_remote_model_download` — a tool that cannot be diverted saying
    so — but it RETURNS a structured verdict rather than raising, because the
    caller needs a machine-branchable answer (``launched: False``) that
    distinguishes this refusal from a launch failure, not just an error string.

    Returns ``None`` when nothing is configured, so :func:`launch_comfyui` stays
    byte-identical to the local-only default and spawns as it always has. A
    set-but-malformed value raises out of :func:`_comfy_target` (as it does for
    ``download_model``): a typo must fail loudly, never fall through to a silent
    local launch. A lone ``COMFYUI_PORT`` is the exception: it selects no remote
    (:func:`_comfy_target` says so itself), so there is nothing to substitute
    for, and it must not brick the local launch — which is also what makes the
    message's "unset COMFYUI_URL / COMFYUI_HOST" advice sufficient when a
    ``COMFYUI_PORT`` was set alongside the host.
    """
    if (
        os.environ.get("COMFYUI_URL", "").strip()
        or os.environ.get("COMFYUI_HOST", "").strip()
    ):
        target = _comfy_target()
        if target is None:
            return None
        host, port, source = target
        masked_host: str | None = _redact_target_host(host)
        endpoint = _format_target_endpoint(masked_host, port)
    elif _comfy_local_url_is_set():
        # comfy-cli's variable steers the run tools, but `comfy launch` does not
        # read it, so a launch here may start a server runs never reach. Presence
        # only, as in _unplaceable_target: the value is never parsed or echoed.
        masked_host, port, source = None, None, "COMFY_LOCAL_URL"
        endpoint = "the address it names"
    else:
        return None
    return {
        "ok": False,
        "launched": False,
        "reason": "remote_target_configured",
        "remote_target": {"host": masked_host, "port": port, "source": source},
        "message": (
            f"A remote ComfyUI is configured ({source} -> {endpoint}). "
            "launch_comfyui can only start a LOCAL ComfyUI on the machine running "
            "this MCP server — `comfy launch` takes no --host/--port — so it will "
            "not launch, (re)start, or otherwise touch that remote. No local "
            "process was spawned by this call. To (re)start the remote, do so on "
            "the remote host itself (its own comfy-cli / MCP server); to launch a "
            "LOCAL ComfyUI instead, unset COMFYUI_URL, COMFYUI_HOST and "
            "COMFY_LOCAL_URL first (a lone COMFYUI_PORT may stay)."
        ),
    }


_COMFY_TARGET_NOTE_KEY = "comfy_target_note"

# The default `note` text — the resource verbs `_annotate_comfy_target` was built for.
_RESOURCE_TARGET_NOTE = (
    "this payload describes whichever ComfyUI comfy-cli itself "
    "targets — `comfy system-stats` / `comfy free` take no "
    "--host/--port — and NOT necessarily the host/port above, which "
    "is where the run/job tools submit. The two are the same machine "
    "when that host resolves to THIS box and different machines "
    "otherwise; this server does not verify which, so compare them "
    "before gating a run on these numbers, and ask the user when the "
    "host is one you cannot place (a loopback host can be a tunnel "
    "to a remote GPU)."
)

# The same divergence for the template runnability verdicts (`check_template`,
# `search_templates(runnable_only=True)`): `comfy templates` takes no
# --host/--port, so the weights it checks are those of whichever ComfyUI comfy-cli
# itself resolves (its local default, or a ``COMFY_LOCAL_URL`` that can point off-box).
_TEMPLATE_TARGET_NOTE = (
    "this verdict checks the model list of whichever ComfyUI comfy-cli itself "
    "resolves — its local default, or COMFY_LOCAL_URL when set (which can name "
    "another machine) — since `comfy templates` takes no --host/--port; it is "
    "NOT necessarily the host/port above, which is where run_template / "
    "run_workflow submit. The two are the same install when both resolve to the "
    "same ComfyUI (or share a models dir) and different installs otherwise; this "
    "server does not verify which, so do not tell the user to download, or that "
    "nothing is missing, until you have settled that, and ask the user when the "
    "host is one you cannot place."
)


# `get_logs`: `comfy logs` takes no --host (only --port), so it reads the log file
# comfy-cli wrote on THIS machine when it background-launched ComfyUI. With a
# remote configured, an agent diagnosing a failed remote run would otherwise read
# a local log (or a local "no log file") as the remote's.
_LOG_TARGET_NOTE = (
    "these lines come from the log file comfy-cli wrote on THIS machine for a "
    "ComfyUI it launched here — `comfy logs` takes no --host — and NOT "
    "necessarily from the host/port above, which is where run_workflow and the "
    "job tools submit. A remote ComfyUI's log can only be read on that host; do "
    "not conclude the remote is healthy, down, or error-free from these lines "
    "(or from a missing log file) until you have settled that both are the same "
    "ComfyUI, and ask the user when the host is one you cannot place."
)


def _annotate_comfy_target(payload: Any, note: str = _RESOURCE_TARGET_NOTE) -> Any:
    """Return *payload* tagged with the configured remote, for a LOCAL-only tool.

    ``comfy system-stats`` and ``comfy free`` take no ``--host`` / ``--port``
    (only ``--where``), so they read and act on whichever ComfyUI comfy-cli
    itself targets — while ``run_workflow`` submits to the ``COMFYUI_URL`` /
    ``COMFYUI_HOST`` remote. Both docstrings say so, but an agent that skipped
    them sees numbers with no provenance and gates a remote run on local VRAM.
    So the divergence is carried IN the payload: a ``comfy_target_note`` key
    naming the configured target and stating that this payload need not be
    about it.

    A WARNING, deliberately not an error: freeing local VRAM while submitting a
    remote run is a legitimate pattern (the local-LLM coexistence recipe in the
    README keeps it), so the call still succeeds and the payload still carries
    everything comfy-cli returned.

    The note reports the divergence, it does not ADJUDICATE it — the two ends
    are the same machine whenever the configured host resolves to this box, and
    this server cannot tell whether it does. It carries no local hostname or
    interface addresses, a loopback host can be an SSH tunnel to a remote GPU,
    and ``COMFY_LOCAL_URL`` can repoint comfy-cli off-box with no target
    configured here at all — the same reason the routing rule at the top of this
    module tells the agent to ASK about a host it cannot place. So the note
    hands over the host/port and says what is and is not verified, exactly as
    ``server_info``'s ``comfy_target`` block does; suppressing it for a loopback
    host would trade a false alarm for a silent one on the tunnel case.

    Conservative on all three axes:

    * **Nothing configured** (:func:`_comfy_target` is ``None``) → the payload is
      returned unchanged, the same object, so the local default stays
      byte-identical.
    * **Malformed config** → reported, never raised. A bad ``COMFYUI_URL`` raises
      out of :func:`_comfy_target`, and these two tools never touch the remote,
      so it must not break them — the same "local behavior unchanged" contract
      :func:`_with_target` honors. But swallowing it outright would
      make a typo look like "nothing configured", which is the one reading this
      key exists to rule out, so it becomes an ERROR-SHAPED note (``error`` /
      ``note``) the way ``server_info`` reports the same breakage. Absence of the
      key then means exactly one thing: no remote is configured.
    * **Foreign payload shape** (not a ``dict``) → returned untouched rather than
      reshaped, mirroring :func:`_drop_cloud_jobs`.

    The key cannot realistically collide — ComfyUI's ``/system_stats`` has only
    ``system`` and ``devices`` at the top level, and ``comfy free`` returns
    comfy-cli's own ``{"requested": ..., "note": ...}`` — but if one ever
    appeared, the existing value wins: annotation must never clobber engine data.

    *note* is the divergence sentence; it defaults to the resource verbs' text,
    and the template runnability verdicts pass ``_TEMPLATE_TARGET_NOTE``.
    """
    if not isinstance(payload, dict) or _COMFY_TARGET_NOTE_KEY in payload:
        return payload
    try:
        target = _comfy_target()
    except ComfyCliError as exc:
        return {**payload, _COMFY_TARGET_NOTE_KEY: _malformed_target_note(exc)}
    if target is None:
        return payload
    host, port, source = target
    # Shallow copy rather than an in-place insert: reshaping comfy-cli's parsed
    # payload under the caller is not this helper's call (see _drop_cloud_jobs).
    return {
        **payload,
        _COMFY_TARGET_NOTE_KEY: {
            "host": _redact_target_host(host),
            "port": port,
            "source": source,
            "note": note,
        },
    }


def _target_provenance_suffix() -> str:
    """The same divergence :func:`_annotate_comfy_target` carries, for a FAILURE.

    The note above only ever reaches a caller on the SUCCESS path, and the
    common case with a remote configured is the failing one: ``comfy
    system-stats`` / ``comfy free`` take no ``--host`` / ``--port``, so with no
    local ComfyUI running they raise comfy-cli's bare ``server_not_running``
    while the configured remote is up and serving the run/job tools perfectly
    well. An agent reading that error alone concludes the remote is down and
    abandons a ``run_workflow`` that would have worked — the provenance is
    exactly as load-bearing on the error as it is on the payload.

    Returns a suffix to append to the raised message, or ``""`` when nothing is
    configured — in which case the caller must re-raise the original objects
    untouched, so the local default stays byte-identical.

    Fail-soft on a malformed config for the same reason
    :func:`_annotate_comfy_target` is: these two tools never touch the remote,
    so a bad ``COMFYUI_URL`` must not make them fail differently. But it does
    not vanish either — a typo must not read as "nothing configured" — so it
    becomes its own short suffix carrying :func:`_comfy_target`'s own
    (already userinfo-masked) message, the same rationale as
    :func:`_malformed_target_note`.

    It does not ADJUDICATE, exactly as the success-path note does not: the two
    ends are the same machine whenever the configured host resolves to this box
    and this server cannot tell whether it does. What it rules out is the one
    wrong inference — that this error is a verdict on the configured target.
    """
    try:
        target = _comfy_target()
    except ComfyCliError as exc:
        # Names all three knobs rather than the two that resolve a host: a lone
        # `COMFYUI_PORT` raises out of `_comfy_target` too, and blaming
        # `COMFYUI_URL`/`COMFYUI_HOST` for it points at variables that are not
        # even set. The embedded message says which one it actually was.
        return (
            " (note: the remote-target config (COMFYUI_URL / COMFYUI_HOST / "
            "COMFYUI_PORT) is set but invalid, so no remote is resolved and this "
            "error is comfy-cli's own, about whichever ComfyUI it itself targets; "
            f"the config error is: {exc})"
        )
    if target is None:
        return ""
    host, port, source = target
    endpoint = _format_target_endpoint(_redact_target_host(host), port)
    # "not AIMED at it", not "did not REACH it": the absence of --host/--port is
    # a fact about what this invocation asked for, whereas whether it reached
    # that endpoint anyway is exactly what this server cannot know (the host may
    # resolve to this box, `COMFY_LOCAL_URL` may point comfy-cli straight at it).
    # Claiming non-reach would misclassify a genuine failure OF the target as
    # unrelated to it — the same over-reach the closing clause avoids by saying
    # this failure is not evidence either way rather than that the remote is up.
    return (
        f" (note: {source} is set to {endpoint}, but this probe was NOT aimed at "
        "it — `comfy system-stats` / `comfy free` take no --host/--port, so this "
        "error is about whichever ComfyUI comfy-cli itself targets. That may or "
        "may not be the same machine, and this server does not verify which, so "
        "do not read this as a verdict on the configured target: that is where "
        "the run/job tools submit, and this failure is no evidence about it.)"
    )


def _comfy_cli_ran(err: ComfyCliError) -> bool:
    """True when *err* is a verdict from a comfy-cli child that actually RAN.

    ``returncode`` is set wherever :func:`_unwrap_envelope` read a child's exit
    status (the error-envelope path and the no-envelope path alike), and
    ``timed_out`` marks the child we killed at our own deadline; neither can be
    set unless comfy-cli was spawned.

    The failures that leave both at their defaults are the ones raised about
    this machine's INSTALL rather than about any ComfyUI —
    :func:`_require_comfy_bin`'s missing binary and its macOS TCC denial,
    :func:`_check_comfy_version`'s version floor, :func:`_unwrap_envelope`'s
    refusal of an incompatible envelope schema. :func:`_target_provenance_suffix`
    must not be appended to those: it says this failure is not a verdict on the
    configured target, implying the submit tools are unaffected, and every one of
    them breaks ``run_workflow`` in exactly the same way — there is no binary for
    it to shell out to either.
    """
    return err.returncode is not None or err.timed_out


def _with_target_provenance(err: ComfyCliError) -> ComfyCliError:
    """*err* with :func:`_target_provenance_suffix` appended, or *err* itself.

    Returning the SAME object when no remote is configured is the contract: the
    unconfigured path must re-raise exactly what it raises today, message and
    identity included. Every attribute is carried across rather than only the
    two :func:`_resource_verb_upgrade_error` needs — a timeout here really can
    set ``timed_out`` (both tools pass a ``timeout=``), and a message rewrite is
    no reason for the structured provenance to decay.

    A failure comfy-cli never got to run is returned the same untouched way, for
    the reason :func:`_comfy_cli_ran` gives: the note is about which ComfyUI a
    dispatched verb spoke to, and a missing or unusable comfy-cli spoke to none.
    """
    if not _comfy_cli_ran(err):
        return err
    return _with_suffix(err, _target_provenance_suffix())


def _stop_target_suffix() -> str:
    """The remote-target caveat for ``comfy stop``'s "nothing recorded" error.

    ``comfy stop`` consults only comfy-cli's registry of BACKGROUND launches on
    THIS machine, so with ``COMFYUI_URL`` / ``COMFYUI_HOST`` configured its
    "No ComfyUI is running in the background" reads as a verdict on the remote
    the run/job tools submit to — a remote that may well be up. This names the
    configured target as UNCHECKED rather than refusing the stop: the local
    stop still runs (a local background server and a loopback/tunnel target
    both need it), and only the one misleading answer gets the caveat.
    (``restart_comfyui`` never gets here with a remote configured — it refuses
    up front, see :func:`_reject_remote_restart`.)

    Returns ``""`` when nothing is configured, so the local default stays
    byte-identical. Fail-soft on a malformed config, as
    :func:`_target_provenance_suffix` is: stop never touches the remote, so a bad
    ``COMFYUI_URL`` must not change whether it works — but the typo is still
    named rather than read as "nothing configured".
    """
    try:
        target = _comfy_target()
    except ComfyCliError as exc:
        return (
            " (note: the remote-target config (COMFYUI_URL / COMFYUI_HOST / "
            "COMFYUI_PORT) is set but invalid, so no remote is resolved; this "
            "answer covers only comfy-cli's local background-launch registry. "
            f"The config error is: {exc})"
        )
    if target is None:
        return ""
    host, port, source = target
    endpoint = _format_target_endpoint(_redact_target_host(host), port)
    return (
        f" (note: {source} is set to {endpoint}, which this did NOT check — "
        "`comfy stop` only consults comfy-cli's registry of background launches "
        "on THIS machine. This is not a verdict that the configured ComfyUI is "
        "down; it may be up and serving the run/job tools. To stop it, stop it on "
        "the host that runs it.)"
    )


def _with_stop_target_note(err: ComfyCliError) -> ComfyCliError:
    """*err* with :func:`_stop_target_suffix` appended, or *err* itself.

    Every attribute is carried across, so ``errors._is_no_recorded_server``
    still recognizes the result and ``restart_comfyui`` — reachable with a
    lone ``COMFYUI_PORT``, which the restart guard lets through but this note
    names as invalid — still reads it as benign and relaunches.
    """
    return _with_suffix(err, _stop_target_suffix())


def _with_suffix(err: ComfyCliError, suffix: str) -> ComfyCliError:
    """A copy of *err* with *suffix* appended, or *err* itself when it is empty."""
    if not suffix:
        return err
    return ComfyCliError(
        f"{err}{suffix}",
        code=err.code,
        no_envelope=err.no_envelope,
        returncode=err.returncode,
        timed_out=err.timed_out,
        data=err.data,
    )
