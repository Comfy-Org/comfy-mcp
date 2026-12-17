"""The MCP Apps inline output viewer (``ui://comfy-mcp/output-viewer``).

These run in-process against the real :class:`MCPServer` — no host, no iframe.
They pin the two wire-visible facts an Apps host reads (the ``ui://`` resource
and the ``_meta.ui.resourceUri`` pointer), the self-contained-document
invariants that keep the viewer inside the sandbox's default CSP (no ``fetch``,
no ``innerHTML``, no out-of-sandbox URLs), and the graceful-degradation
guarantee that the two result tools still return their existing text payload so
a non-Apps client is unaffected.

The live render path (a real host dropping the HTML into an iframe and
delivering a tool result over ``postMessage``) cannot be exercised here; it is a
manual check, noted in the PR.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess

from conftest import envelope

from comfy_mcp import output_viewer, server

# The real process class, bound before any test patches it (the `patched_run`
# fixture fakes comfy-cli by replacing `subprocess.Popen`).
_REAL_POPEN = subprocess.Popen
# Resolved at import for the same reason: the fixture also patches `shutil.which`.
_NODE = shutil.which("node")

# Any bytes exercise the inline round-trip; the tool does not validate pixels.
_FAKE_PNG = b"\x89PNG\r\n\x1a\nfake-pixels"

# Substrings whose ABSENCE is the contract: the viewer opens no socket, calls no
# tool, assigns no untrusted markup, and points at no origin the ext-apps
# default CSP forbids. A regression that reintroduces one is what this guards.
_FORBIDDEN_HTML_TOKENS = (
    "fetch(",
    "innerHTML",
    "tools/call",
    "file://",
    "http://127.0.0.1",
    "http://localhost",
)


def _list_tools() -> list:
    return asyncio.run(server.mcp.list_tools())


def _read_resource(uri: str) -> list:
    return list(asyncio.run(server.mcp.read_resource(uri)))


def test_resources_read_returns_the_mime_type_and_html():
    """``resources/read`` serves the viewer as the MCP Apps MIME, HTML intact."""
    contents = _read_resource(output_viewer.OUTPUT_VIEWER_URI)

    assert len(contents) == 1
    served = contents[0]
    assert served.mime_type == "text/html;profile=mcp-app"
    assert served.mime_type == output_viewer.OUTPUT_VIEWER_MIME
    # The bytes the host drops into the iframe are the module's document verbatim.
    assert served.content == output_viewer.OUTPUT_VIEWER_HTML
    assert served.content.lstrip().lower().startswith("<!doctype html>")


def test_viewer_is_listed_as_an_apps_resource():
    """The ``ui://`` resource is advertised on ``resources/list`` unconditionally."""
    resources = asyncio.run(server.mcp.list_resources())
    viewer = [r for r in resources if str(r.uri) == output_viewer.OUTPUT_VIEWER_URI]

    assert len(viewer) == 1
    assert viewer[0].mime_type == "text/html;profile=mcp-app"


def test_html_has_no_network_or_unsafe_dom_access():
    """The document stays inside the sandbox: no fetch, no innerHTML, no outside URLs."""
    html = output_viewer.OUTPUT_VIEWER_HTML
    present = [token for token in _FORBIDDEN_HTML_TOKENS if token in html]
    assert not present, f"viewer HTML must not contain {present}"


def test_initialize_request_carries_the_required_bridge_fields():
    """``ui/initialize`` sends ``appInfo`` + ``appCapabilities``, not just the version.

    The 2026-01-26 bridge contract requires all three; a schema-validating host
    rejects a request missing either and never delivers the tool result.
    """
    html = output_viewer.OUTPUT_VIEWER_HTML
    info = output_viewer._APP_INFO
    assert set(info) == {"name", "version"} and all(info.values())
    assert f"var APP_INFO = {json.dumps(info)};" in html
    init = html[html.index('method: "ui/initialize"') :]
    params = init[: init.index("});")]
    for field in ("appInfo: APP_INFO", "appCapabilities: {}", "protocolVersion"):
        assert field in params


def test_bridge_follows_handshake_order_and_trusts_only_the_host():
    """``initialized`` waits for the id-matched response; other frames are ignored."""
    html = output_viewer.OUTPUT_VIEWER_HTML
    kickoff = html[html.index("// Kick off the handshake.") :]
    assert "ui/notifications/initialized" not in kickoff
    assert "msg.id === reqId" in html
    assert "event.source !== window.parent" in html


def test_bridge_acknowledges_teardown_and_reports_late_resizes():
    """Teardown gets a JSON-RPC reply; media load / ResizeObserver re-report height."""
    html = output_viewer.OUTPUT_VIEWER_HTML
    teardown = html[html.index('method === "ui/resource-teardown"') :]
    assert "reply(msg.id" in teardown[: teardown.index("return;")]
    assert "new ResizeObserver(reportSize).observe(document.body)" in html
    # The root's scrollHeight is floored at the viewport, so a frame the host
    # grew from it could never shrink; the measurement is the body's own box.
    assert "document.body.getBoundingClientRect().height" in html
    assert "scrollHeight" not in html
    assert (
        'addEventListener(tag === "img" ? "load" : "loadedmetadata", reportSize)'
        in html
    )


def test_meta_ui_is_set_on_exactly_the_two_result_tools():
    """``tools/list`` points only ``fetch_outputs`` and ``preview_media`` at the viewer."""
    tools = _list_tools()
    pointed = {
        tool.name
        for tool in tools
        if (tool.meta or {}).get("ui", {}).get("resourceUri")
    }

    assert pointed == {"fetch_outputs", "preview_media"}
    for tool in tools:
        if tool.name in pointed:
            assert tool.meta["ui"]["resourceUri"] == output_viewer.OUTPUT_VIEWER_URI


def test_a_non_result_tool_carries_no_apps_pointer():
    """A representative other tool (``run_workflow``) advertises no ``_meta.ui``."""
    tools = {tool.name: tool for tool in _list_tools()}
    assert not (tools["run_workflow"].meta or {}).get("ui")


def test_fetch_outputs_still_returns_its_text_payload_alongside_images(
    patched_run, tmp_path
):
    """Graceful degradation: the metadata payload is preserved as content[0]."""
    (tmp_path / "gen.png").write_bytes(_FAKE_PNG)
    patched_run(envelope(data={"downloaded": ["gen.png"]}))

    result = server.fetch_outputs("pid", str(tmp_path), inline_images=True)

    assert isinstance(result, server.types.CallToolResult)
    first, *rest = result.content
    assert first.type == "text"
    assert json.loads(first.text) == {"downloaded": ["gen.png"]}  # the payload, first
    assert any(item.type == "image" for item in rest)


def test_preview_media_still_returns_its_text_payload(patched_run):
    """``preview_media`` without an inline image is unchanged by the Apps pointer."""
    metadata = {"kind": "audio", "preview": "track.preview.png"}
    patched_run(envelope(data=metadata))

    assert server.preview_media("track.wav", inline_image=False) == metadata


# A stub DOM just wide enough for the viewer script: it records the element tree
# the script builds so a test can read what a host would show. No real browser.
_DOM_HARNESS = r"""
function El(tag) { this.tagName = tag; this.children = []; this.style = { removeProperty: function () {} }; }
Object.defineProperty(El.prototype, "firstChild", { get: function () { return this.children[0] || null; } });
El.prototype.appendChild = function (c) { this.children.push(c); return c; };
El.prototype.removeChild = function (c) { this.children.splice(this.children.indexOf(c), 1); };
El.prototype.addEventListener = function () {};
El.prototype.getBoundingClientRect = function () { return { height: 10 }; };
var root = new El("main");
var listeners = [];
var hostWindow = { postMessage: function () {} };
globalThis.document = {
  getElementById: function () { return root; },
  createElement: function (tag) { return new El(tag); },
  body: new El("body"),
  documentElement: new El("html"),
};
globalThis.window = { parent: hostWindow, addEventListener: function (t, f) { listeners.push(f); } };
"""

_DOM_DUMP = r"""
listeners.forEach(function (f) {
  f({ source: hostWindow, data: { method: "ui/notifications/tool-result", params: { toolResult: RESULT } } });
});
function walk(el) {
  return { tag: el.tagName, src: typeof el.src === "string" ? el.src.slice(0, 16) : null,
           text: el.textContent || null, children: el.children.map(walk) };
}
process.stdout.write(JSON.stringify(walk(root)));
"""


def _render_in_stub_dom(tool_result: dict) -> dict:
    """Run the viewer's own script against ``tool_result`` and return the DOM it built."""
    import re

    import pytest

    node = _NODE
    if node is None:
        pytest.skip("node is not installed")
    html = output_viewer.OUTPUT_VIEWER_HTML
    script = re.search(r"<script>(.*)</script>", html, re.S).group(1)
    program = (
        _DOM_HARNESS
        + script
        + f"\nvar RESULT = {json.dumps(tool_result)};\n"
        + _DOM_DUMP
    )
    with _REAL_POPEN(
        [node, "-e", program],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        # Node writes UTF-8; a non-UTF-8 locale decoder would garble the em dash.
        encoding="utf-8",
    ) as proc:
        stdout, stderr = proc.communicate(timeout=30)
    assert proc.returncode == 0, stderr
    return json.loads(stdout)


def _items(tree: dict) -> list[dict]:
    return [child for child in tree["children"] if child["tag"] == "div"]


def test_viewer_reads_the_manifest_key_fetch_outputs_emits(patched_run, tmp_path):
    """The manifest key the server emits is the one the viewer reads."""
    (tmp_path / "gen.png").write_bytes(_FAKE_PNG)
    patched_run(envelope(data={"downloaded": ["gen.png"]}))

    result = server.fetch_outputs("pid", str(tmp_path), inline_images=True)

    assert output_viewer.MEDIA_MANIFEST_KEY in result.structured_content
    assert output_viewer.MEDIA_MANIFEST_KEY == "media"
    html = output_viewer.OUTPUT_VIEWER_HTML
    assert 'var MEDIA_MANIFEST_KEY = "media";' in html
    assert "structured[MEDIA_MANIFEST_KEY]" in html
    assert "structured.files" not in html


def test_viewer_renders_inline_audio_and_lists_path_only_files(patched_run, tmp_path):
    """Audio renders as <audio>, an image as <img>, a video as a path-only row."""
    (tmp_path / "gen.png").write_bytes(_FAKE_PNG)
    (tmp_path / "voice.wav").write_bytes(b"RIFF\x00\x00\x00\x00WAVEfake")
    (tmp_path / "clip.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42fake")
    patched_run(envelope(data={"downloaded": ["gen.png", "voice.wav", "clip.mp4"]}))
    result = server.fetch_outputs("pid", str(tmp_path), inline_images=True)
    wire = result.model_dump(by_alias=True, mode="json", exclude_none=True)
    assert any(block["type"] == "audio" for block in wire["content"])

    items = _items(_render_in_stub_dom(wire))

    media_tags = [
        c["tag"] for item in items for c in item["children"] if c["tag"] != "div"
    ]
    assert sorted(media_tags) == ["audio", "img"]
    assert all(
        c["src"].startswith("data:")
        for item in items
        for c in item["children"]
        if c["tag"] in ("audio", "img")
    )
    path_rows = [
        item
        for item in items
        if any(c["text"] == "File on disk — not inlined." for c in item["children"])
    ]
    assert len(path_rows) == 1
    assert any("clip.mp4" in (c["text"] or "") for c in path_rows[0]["children"])


def _media_tags(items: list[dict]) -> list[str]:
    return sorted(
        c["tag"] for item in items for c in item["children"] if c["tag"] != "div"
    )


def test_fetch_outputs_sends_the_shared_contract_items(patched_run, tmp_path):
    """`fetch_outputs` opts into contract version 1: one item per file, no bytes.

    The image and audio bytes stay on their content blocks; the items only flag
    which one each pairs with, so no base64 reaches ``structuredContent``.
    """
    (tmp_path / "gen.png").write_bytes(_FAKE_PNG)
    (tmp_path / "voice.wav").write_bytes(b"RIFF\x00\x00\x00\x00WAVEfake")
    (tmp_path / "clip.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42fake")
    patched_run(envelope(data={"downloaded": ["gen.png", "voice.wav", "clip.mp4"]}))

    result = server.fetch_outputs("pid", str(tmp_path), inline_images=True)

    structured = result.structured_content
    assert structured["contract_version"] == 1
    assert output_viewer.CONTRACT_VERSION == 1
    assert output_viewer.ITEMS_KEY == "items"
    items = structured["items"]
    assert [(i["filename"], i["kind"], i["mime_type"]) for i in items] == [
        ("gen.png", "image", "image/png"),
        ("voice.wav", "audio", "audio/wav"),
        ("clip.mp4", "video", "video/mp4"),
    ]
    assert [i.get("image_block") for i in items] == [True, None, None]
    assert [i.get("audio_block") for i in items] == [None, True, None]
    assert all(i["prompt_id"] == "pid" for i in items)
    assert [i["size_bytes"] for i in items] == [r["bytes"] for r in structured["media"]]
    assert not any("url" in i for i in items)
    # The agent-facing manifest stays beside the opt-in.
    assert len(structured["media"]) == 3
    html = output_viewer.OUTPUT_VIEWER_HTML
    assert 'var CONTRACT_VERSION_KEY = "contract_version";' in html
    assert 'var ITEMS_KEY = "items";' in html


def test_viewer_draws_contract_items_and_ignores_the_legacy_manifest():
    """With `contract_version: 1` + `items`, the viewer renders items only."""
    wire = {
        "content": [
            {"type": "text", "text": "{}"},
            {"type": "image", "data": "AAAA", "mimeType": "image/png"},
        ],
        "structuredContent": {
            "contract_version": 1,
            "items": [
                {
                    "mime_type": "image/png",
                    "kind": "image",
                    "filename": "a.png",
                    "image_block": True,
                },
                {
                    "mime_type": "video/mp4",
                    "kind": "video",
                    "filename": "b.mp4",
                    "size_bytes": 9,
                },
            ],
            # A legacy manifest a v1 viewer must NOT also draw.
            "media": [
                {
                    "path": "/x/c.mp4",
                    "media_type": "video/mp4",
                    "bytes": 1,
                    "inline": False,
                }
            ],
        },
    }

    items = _items(_render_in_stub_dom(wire))

    assert _media_tags(items) == ["img"]
    texts = [c["text"] or "" for item in items for c in item["children"]]
    assert any("b.mp4" in t and "9 bytes" in t for t in texts)
    assert not any("c.mp4" in t for t in texts)


def test_viewer_pairs_nothing_when_flags_and_blocks_disagree():
    """An `image_block` count that differs from the image blocks pairs nothing."""
    wire = {
        "content": [{"type": "image", "data": "AAAA", "mimeType": "image/png"}],
        "structuredContent": {
            "contract_version": 1,
            "items": [
                {
                    "mime_type": "image/png",
                    "kind": "image",
                    "filename": "a.png",
                    "image_block": True,
                },
                {
                    "mime_type": "image/png",
                    "kind": "image",
                    "filename": "b.png",
                    "image_block": True,
                },
            ],
        },
    }

    wire["content"].insert(0, {"type": "text", "text": "saved to /x/a.png"})

    tree = _render_in_stub_dom(wire)

    assert _media_tags(_items(tree)) == []
    texts = [c["text"] for c in tree["children"]]
    assert "No inline preview available." in texts
    assert "saved to /x/a.png" in texts  # the contract's text fallback


def test_viewer_shows_text_only_for_an_unknown_contract_version():
    """A future `contract_version` draws no media, even with legacy arrays present."""
    wire = {
        "content": [
            {"type": "text", "text": "see text"},
            {"type": "image", "data": "AAAA", "mimeType": "image/png"},
        ],
        "structuredContent": {
            "contract_version": 2,
            "items": [
                {
                    "mime_type": "image/png",
                    "kind": "image",
                    "filename": "a.png",
                    "image_block": True,
                }
            ],
            "media": [
                {
                    "path": "/x/a.png",
                    "media_type": "image/png",
                    "bytes": 3,
                    "inline": True,
                }
            ],
        },
    }

    tree = _render_in_stub_dom(wire)

    assert _media_tags(_items(tree)) == []
    assert "newer viewer" in (tree["children"][0]["text"] or "")
    assert tree["children"][1]["text"] == "see text"


def test_viewer_keeps_the_legacy_manifest_without_the_opt_in():
    """No `contract_version`: the legacy `media` manifest still renders."""
    wire = {
        "content": [{"type": "image", "data": "AAAA", "mimeType": "image/png"}],
        "structuredContent": {
            "media": [
                {
                    "path": "/x/a.png",
                    "media_type": "image/png",
                    "bytes": 3,
                    "inline": True,
                },
                {
                    "path": "/x/b.mp4",
                    "media_type": "video/mp4",
                    "bytes": 4,
                    "inline": False,
                },
            ],
        },
    }

    items = _items(_render_in_stub_dom(wire))

    assert _media_tags(items) == ["img"]
    assert any("b.mp4" in (c["text"] or "") for item in items for c in item["children"])
