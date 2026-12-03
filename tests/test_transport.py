"""Tests for transport selection and the HTTP bind's loopback default.

``comfy-mcp`` served stdio and only stdio until comfy-mcp#273 asked for a
Streamable HTTP listener, so these cover two different kinds of claim:

1. **Nothing changed for anyone who did not ask.** An empty environment, and an
   environment that sets the HTTP knobs but not the transport, both still
   resolve to plain stdio with no keyword arguments — the exact call the entry
   point made before. This is the assertion that keeps the feature free.
2. **The bind is loopback unless the USER opted out**, which is the decision
   #273 settled. The opt-in is an environment variable, so it can only be set by
   whoever launches the process; a prompt-injected caller has no route to it,
   which is why there is no elicitation here to mirror the ``--listen`` gate's.

The bad-value cases assert a **named refusal rather than a fallback**. A typo'd
transport that quietly served stdio, or a port the SDK rejected deep inside
uvicorn, would both present as "it starts and nothing connects".
"""

from __future__ import annotations

import pytest

from comfy_mcp import errors, server

# Every spelling that must reach the Streamable HTTP transport. `http` is the
# alias people type; the SDK's own name is the long one.
_HTTP_SPELLINGS = ["http", "HTTP", "streamable-http", "Streamable-HTTP"]

# Addresses that name only this machine, in the spellings a user actually
# writes. `[::1]` is included because that is how a v6 literal is copied out of
# a URL, and `_address_is_loopback` unwraps the brackets.
_LOOPBACK_HOSTS = ["127.0.0.1", "127.0.0.53", "localhost", "::1", "[::1]"]

# Addresses that publish the listener. `0.0.0.0` and `::` are the two every
# "make it reachable" tutorial reaches for; the rest are the fail-closed cases —
# a routable literal, and a DNS name `_address_is_loopback` will not resolve.
_REMOTE_HOSTS = ["0.0.0.0", "::", "10.0.0.5", "192.168.1.20", "comfy.internal"]


def test_empty_environment_serves_stdio_with_no_kwargs():
    """The pre-#273 call, unchanged: `mcp.run(transport="stdio")` and nothing else."""
    assert server._resolve_transport({}) == ("stdio", {})


@pytest.mark.parametrize("value", ["", "   "])
def test_blank_transport_is_treated_as_unset(value):
    """An `env` block that sets the variable to nothing is not a request for HTTP."""
    assert server._resolve_transport({server._TRANSPORT_ENV: value}) == ("stdio", {})


def test_stdio_ignores_the_http_knobs_rather_than_refusing():
    """Host and port set without the transport bind nothing, so they are ignored.

    Asserted explicitly because the alternative — refusing to start on a
    leftover variable — would turn a harmless misconfiguration into an outage,
    and because the combination is reachable by exactly one mistake (setting the
    host and forgetting the transport) whose outcome is already the safe one.
    """
    env = {
        server._TRANSPORT_ENV: "stdio",
        server._HTTP_HOST_ENV: "0.0.0.0",
        server._HTTP_PORT_ENV: "9999",
    }
    assert server._resolve_transport(env) == ("stdio", {})


@pytest.mark.parametrize("spelling", _HTTP_SPELLINGS)
def test_http_spellings_resolve_to_the_sdk_transport_name(spelling):
    transport, kwargs = server._resolve_transport({server._TRANSPORT_ENV: spelling})
    assert transport == "streamable-http"
    assert kwargs["host"] == "127.0.0.1"
    assert kwargs["port"] == 8765
    assert kwargs["transport_security"].enable_dns_rebinding_protection


def test_sse_is_not_offered():
    """The SDK still has an `sse` transport; this server does not expose it.

    Deprecated in the MCP spec, and nothing asked for it — so it stays out
    rather than becoming a surface that has to keep working.
    """
    with pytest.raises(errors.ComfyCliError) as caught:
        server._resolve_transport({server._TRANSPORT_ENV: "sse"})
    assert "sse" not in str(caught.value).split("accepted:")[1]


@pytest.mark.parametrize("host", _LOOPBACK_HOSTS)
def test_loopback_hosts_need_no_opt_in(host):
    _, kwargs = server._resolve_transport(
        {server._TRANSPORT_ENV: "http", server._HTTP_HOST_ENV: host}
    )
    # The bracketed URL spelling is bound as the bare literal: `[::1]` is not
    # an address, and handing it to uvicorn fails inside `getaddrinfo`.
    assert kwargs["host"] == host.strip("[]")


@pytest.mark.parametrize(
    "host", _LOOPBACK_HOSTS + ["LOCALHOST", "::ffff:127.0.0.1", "127.1.2.3"]
)
def test_every_loopback_bind_gets_dns_rebinding_protection(host):
    """Not only the three spellings the SDK auto-protects.

    The SDK enables Host/Origin validation by itself only for `127.0.0.1`,
    `localhost` and `::1`. Any other loopback spelling this server accepts
    without an opt-in must still carry it, and must allow the address bound.
    """
    _, kwargs = server._resolve_transport(
        {server._TRANSPORT_ENV: "http", server._HTTP_HOST_ENV: host}
    )
    security = kwargs["transport_security"]
    assert security.enable_dns_rebinding_protection
    bare = host.strip("[]").lower()
    bound = f"[{bare}]" if ":" in bare else bare
    assert f"{bound}:*" in security.allowed_hosts
    assert f"http://{bound}:*" in security.allowed_origins
    assert "evil.example:*" not in security.allowed_hosts


def test_loopback_protection_accepts_port_less_host_and_origin():
    """A client on the default port sends `Host` and `Origin` without one.

    The SDK's `name:*` wildcard only matches when a colon follows the name, so
    the exact forms must be listed too, and an unrelated host must still fail.
    """
    from mcp.server.transport_security import TransportSecurityMiddleware

    _, kwargs = server._resolve_transport(
        {
            server._TRANSPORT_ENV: "http",
            server._HTTP_HOST_ENV: "127.0.0.53",
            server._HTTP_PORT_ENV: "80",
        }
    )
    guard = TransportSecurityMiddleware(kwargs["transport_security"])
    assert guard._validate_host("127.0.0.53")
    assert guard._validate_host("127.0.0.53:80")
    assert guard._validate_origin("http://127.0.0.53")
    assert guard._validate_origin("http://127.0.0.53:80")
    assert not guard._validate_host("evil.example")
    assert not guard._validate_host("127.0.0.53.evil.example")
    assert not guard._validate_origin("http://evil.example")


@pytest.mark.parametrize("host", _REMOTE_HOSTS)
def test_non_loopback_bind_is_refused_without_the_opt_in(host):
    """The #273 decision: loopback by default, explicit opt-in for wider.

    The message is asserted on three things rather than wording: it names the
    variable that caused it, it states the no-authentication stake the decision
    rests on, and it names the variable that permits it. A refusal that fails
    any of those leaves the user guessing.
    """
    with pytest.raises(errors.ComfyCliError) as caught:
        server._resolve_transport(
            {server._TRANSPORT_ENV: "http", server._HTTP_HOST_ENV: host}
        )
    message = str(caught.value)
    assert server._HTTP_HOST_ENV in message
    assert "NO authentication" in message
    assert server._ALLOW_REMOTE_BIND_ENV in message


@pytest.mark.parametrize("host", _REMOTE_HOSTS)
@pytest.mark.parametrize("opt_in", ["1", "true", "TRUE", "yes", "on"])
def test_non_loopback_bind_is_allowed_with_the_opt_in(host, opt_in):
    _, kwargs = server._resolve_transport(
        {
            server._TRANSPORT_ENV: "http",
            server._HTTP_HOST_ENV: host,
            server._ALLOW_REMOTE_BIND_ENV: opt_in,
        }
    )
    assert kwargs["host"] == host
    # The Host a client sends through a proxy is not knowable here.
    assert "transport_security" not in kwargs


@pytest.mark.parametrize("value", ["0", "false", "no", "off", "", "  ", "maybe"])
def test_a_negative_or_unrecognized_opt_in_is_not_an_opt_in(value):
    """A set-to-something check is the wrong test for a bind decision.

    `COMFY_MCP_ALLOW_REMOTE_BIND=0` is how a user writes "no", and a presence
    check would read it as "yes" — the one direction of this mistake that
    publishes an unauthenticated listener.
    """
    with pytest.raises(errors.ComfyCliError):
        server._resolve_transport(
            {
                server._TRANSPORT_ENV: "http",
                server._HTTP_HOST_ENV: "0.0.0.0",
                server._ALLOW_REMOTE_BIND_ENV: value,
            }
        )


def test_default_host_is_loopback_without_consulting_the_sdk():
    """The default is stated here, not inherited.

    `run_streamable_http_async` happens to default to `127.0.0.1` today. This
    asserts our own constant, so an SDK upgrade that changed its default could
    not widen this server's bind silently.
    """
    assert server._address_is_loopback(server._DEFAULT_HTTP_HOST)


@pytest.mark.parametrize("bad", ["htp", "streamablehttp", "tcp", "websocket", "-"])
def test_an_unknown_transport_is_named_not_silently_stdio(bad):
    with pytest.raises(errors.ComfyCliError) as caught:
        server._resolve_transport({server._TRANSPORT_ENV: bad})
    message = str(caught.value)
    assert server._TRANSPORT_ENV in message
    # Every accepted spelling is listed, so the fix is in the error.
    for spelling in ("stdio", "streamable-http", "http"):
        assert spelling in message


@pytest.mark.parametrize("port,expected", [("8000", 8000), ("1", 1), ("65535", 65535)])
def test_port_is_read_from_the_environment(port, expected):
    _, kwargs = server._resolve_transport(
        {server._TRANSPORT_ENV: "http", server._HTTP_PORT_ENV: port}
    )
    assert kwargs["port"] == expected


@pytest.mark.parametrize("bad", ["nope", "80.5", "0x50", "", " "])
def test_a_non_integer_port_is_named_or_falls_back_to_the_default(bad):
    """A blank port is "unset"; anything non-numeric is a named refusal.

    Grouped in one test because the boundary between them is the thing worth
    pinning: `""` must not raise (an empty `env` entry is not a value), and
    `"80.5"` must, because it is a value the user believed they had set.
    """
    env = {server._TRANSPORT_ENV: "http", server._HTTP_PORT_ENV: bad}
    if bad.strip():
        with pytest.raises(errors.ComfyCliError) as caught:
            server._resolve_transport(env)
        assert server._HTTP_PORT_ENV in str(caught.value)
    else:
        _, kwargs = server._resolve_transport(env)
        assert kwargs["port"] == server._DEFAULT_HTTP_PORT


@pytest.mark.parametrize("bad", ["0", "-1", "65536", "99999999"])
def test_an_out_of_range_port_is_refused_before_it_reaches_the_sdk(bad):
    """Named here rather than surfacing as a socket error with no variable in it."""
    with pytest.raises(errors.ComfyCliError) as caught:
        server._resolve_transport(
            {server._TRANSPORT_ENV: "http", server._HTTP_PORT_ENV: bad}
        )
    assert server._HTTP_PORT_ENV in str(caught.value)


def test_a_bad_transport_exits_before_any_startup_probe_or_child(monkeypatch, capsys):
    """A typo'd transport fails fast: no `comfy` probe, no gallery-warm child.

    Resolving after the probes made a bad value wait on them, and could leave
    the warm thread's `comfy` child orphaned when the process exited with 2.
    """
    calls: list[str] = []
    monkeypatch.setattr(
        server, "_apply_startup_instructions", lambda: calls.append("probe")
    )
    monkeypatch.setattr(server, "_warm_template_gallery", lambda: calls.append("warm"))
    monkeypatch.setattr(server.mcp, "run", lambda **_: calls.append("run"))
    monkeypatch.setenv(server._TRANSPORT_ENV, "htp")
    with pytest.raises(SystemExit) as caught:
        server.main([])
    assert caught.value.code == 2
    assert calls == []
    assert server._TRANSPORT_ENV in capsys.readouterr().err


def test_a_comfy_cli_error_while_serving_is_not_reported_as_config(monkeypatch):
    """Only transport resolution is a config error; one raised by `mcp.run` keeps its traceback."""
    monkeypatch.setattr(server, "_apply_startup_instructions", lambda: None)
    monkeypatch.setattr(server, "_warm_template_gallery", lambda: None)

    def boom(**_):
        raise errors.ComfyCliError("raised while serving")

    monkeypatch.setattr(server.mcp, "run", boom)
    monkeypatch.delenv(server._TRANSPORT_ENV, raising=False)
    with pytest.raises(errors.ComfyCliError, match="raised while serving"):
        server.main([])


def test_default_port_stays_clear_of_comfyui_and_desktop():
    """8000 is Desktop's preferred port and it walks upward from there when taken;
    8188 is ComfyUI's. A default inside either would collide, or make
    `launch_comfyui`/`restart_comfyui` treat this listener as a ComfyUI to kill."""
    port = server._DEFAULT_HTTP_PORT
    assert not 8000 <= port <= 8099
    assert port != 8188


@pytest.mark.parametrize("host", ["127.0.0.1", "0.0.0.0"])
def test_http_serves_one_session_at_a_time(host):
    """Module state such as the in-flight `auth_login` child assumes one session.

    A second concurrent session could receive the first one's pending OAuth URL
    or finish its sign-in with another account, so the SDK is told to refuse it
    (503) until the first ends. The idle reap is shortened from the SDK's 30
    minutes so a client that crashed without closing does not lock out the next.
    """
    env = {server._TRANSPORT_ENV: "http", server._HTTP_HOST_ENV: host}
    if host == "0.0.0.0":
        env[server._ALLOW_REMOTE_BIND_ENV] = "1"
    _, kwargs = server._resolve_transport(env)
    assert kwargs["max_sessions"] == 1
    assert 0 < kwargs["session_idle_timeout"] <= 600


@pytest.mark.parametrize(
    "host",
    [
        "http://127.0.0.1",
        "http://0.0.0.0:8765",
        "example.com/mcp",
        "0.0.0.0:8765",
        "user@example.com",
        "exa mple.com",
        "-bad.example",
    ],
)
def test_an_opted_in_host_that_is_not_an_address_is_refused_by_name(host):
    """The opt-in widens WHERE to bind, not WHAT counts as an address.

    A URL or `host:port` passed the opt-in branch unchecked and reached uvicorn
    after the startup probes, outside the configuration-error path, as a
    resolver error that never named `COMFY_MCP_HOST`.
    """
    with pytest.raises(errors.ComfyCliError) as excinfo:
        server._resolve_transport(
            {
                server._TRANSPORT_ENV: "http",
                server._HTTP_HOST_ENV: host,
                server._ALLOW_REMOTE_BIND_ENV: "1",
            }
        )
    assert server._HTTP_HOST_ENV in str(excinfo.value)


def _asgi_call(app, headers):
    """Drive one HTTP request through an ASGI app; return (status, body, reached)."""
    import anyio

    reached = []
    sent = []

    async def inner(scope, receive, send):
        reached.append(scope)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
    }
    anyio.run(app(inner), scope, receive, send)
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    body = b"".join(
        m.get("body", b"") for m in sent if m["type"] == "http.response.body"
    )
    return status, body, bool(reached)


def test_a_sessionless_modern_request_is_refused_before_it_reaches_a_tool():
    """`max_sessions` bounds stateful sessions only.

    The SDK sends any request whose `MCP-Protocol-Version` is not a handshake
    version to its sessionless modern entry BEFORE the session limit, so a second
    client could call `auth_login` beside the admitted one. Refused here instead.
    """
    status, body, reached = _asgi_call(
        server._refuse_sessionless_http, {"MCP-Protocol-Version": "2026-07-28"}
    )
    assert status == 400
    assert not reached
    assert b"session" in body


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"MCP-Protocol-Version": "2025-11-25"},
        {"MCP-Protocol-Version": "2025-06-18"},
    ],
)
def test_handshake_requests_still_reach_the_session_manager(headers):
    status, _, reached = _asgi_call(server._refuse_sessionless_http, headers)
    assert status == 200
    assert reached


@pytest.mark.parametrize(
    ("transport", "consent", "warned"),
    [("http", "all", True), ("http", "", False), ("stdio", "all", False)],
)
def test_http_with_preauthorized_consent_warns_on_stderr(
    monkeypatch, capsys, transport, consent, warned
):
    """Over HTTP every connected client inherits pre-answered consent gates; say so."""
    monkeypatch.setattr(server, "_apply_startup_instructions", lambda: None)
    monkeypatch.setattr(server, "_warm_template_gallery", lambda: None)
    monkeypatch.setattr(server, "_serve_http", lambda *_: None)
    monkeypatch.setattr(server.mcp, "run", lambda **_: None)
    monkeypatch.setenv(server._TRANSPORT_ENV, transport)
    monkeypatch.setenv(server._ASSUME_CONSENT_ENV, consent)
    server.main([])
    err = capsys.readouterr().err
    assert (server._ASSUME_CONSENT_ENV in err) is warned
