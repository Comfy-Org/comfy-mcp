"""The MCP Apps inline output viewer (``ui://comfy-mcp/output-viewer``).

A leaf module — it imports the MCP SDK, the standard library and the ``cli``
leaf (for the release version), never ``server`` — that owns the one UI resource this server ships. ``server`` builds
the :class:`~mcp.server.apps.Apps` extension from :func:`build_apps`, passes it
to ``MCPServer(..., extensions=[...])``, and stamps :data:`TOOL_META` onto the
two result tools (``fetch_outputs``, ``preview_media``) so an Apps-capable host
renders their output inline.

Why a self-contained HTML string rather than a bundled asset: this repo has no
frontend toolchain, and a ``ui://`` resource is one document the host drops into
a sandboxed iframe. The document reads the tool result the host delivers over
``postMessage`` and renders it with DOM text and ``data:`` URLs only — it opens
no socket, calls no tool, and runs no ``fetch``. The MCP Apps contract keeps the
server blind to the iframe's ``ui/*`` traffic, so there is nothing here but the
bytes.

Graceful degradation is the whole point of registering the resource and the
``_meta.ui`` pointer UNCONDITIONALLY: a host that never negotiated the extension
ignores the field and shows the tool's existing text/image ``content``, so the
viewer is strictly additive. The same ``content`` block — the metadata payload
and any bounded inline image — is what the model reads either way; the iframe is
for the person.

CSP is deliberately left to the ext-apps DEFAULT policy (``default-src 'none'``;
``img-src``/``media-src`` allow ``'self'`` and ``data:``; ``connect-src`` and
``frame-src`` allow nothing). The viewer needs no connect or resource domains —
it renders ``data:`` URLs and text — so declaring any would only widen the
sandbox past what it uses. See :func:`build_apps`.
"""

from __future__ import annotations

import json

from mcp.server.apps import APP_MIME_TYPE, Apps

from . import cli

# The resource URI the two result tools point at via ``_meta.ui.resourceUri``.
# The ``ui://`` scheme is what the SDK (and hosts) key the extension off; the
# path is this server's namespace plus the widget name.
OUTPUT_VIEWER_URI = "ui://comfy-mcp/output-viewer"

# Human label the host shows for the resource / the rendered panel.
OUTPUT_VIEWER_TITLE = "Output preview"

# The MIME a ``ui://`` HTML resource is served as. Re-exported from the SDK so
# this module's constant and the bytes ``add_html_resource`` actually writes
# cannot drift; the viewer test pins the served resource to this value.
OUTPUT_VIEWER_MIME = APP_MIME_TYPE

# The ``_meta`` block to pass to ``@mcp.tool(meta=...)`` on the result tools.
# The SDK serializes ``Tool.meta`` as ``_meta`` on the wire, so this lands as
# ``_meta.ui.resourceUri`` in ``tools/list`` — the Apps pointer — without moving
# the tool onto a second decorator. Stamped on ``fetch_outputs`` and
# ``preview_media`` ONLY; every other tool leaves ``_meta`` unset.
TOOL_META = {"ui": {"resourceUri": OUTPUT_VIEWER_URI}}

# The ext-apps iframe<->host bridge protocol revision. Apps does not require the
# 2026-07-28 core MRTR work (hosts advertise the extension inside `initialize`),
# so the viewer is independent of that; this is the UI bridge's own version.
_UI_PROTOCOL_VERSION = "2026-01-26"

# The `appInfo` the viewer sends in `ui/initialize` — required by the bridge
# contract alongside `appCapabilities`, so a schema-validating host accepts the
# handshake. The version is the installed release, the same string the server
# reports as `serverInfo.version`.
_APP_INFO = {"name": "comfy-mcp-output-viewer", "version": cli._version()}

# The ``structuredContent`` key the result tools carry their file manifest under,
# and the key the viewer reads. ONE constant for both sides: the viewer used to
# read ``files`` while ``fetch_outputs`` emits ``media``, so that branch was dead
# and inline audio was dropped silently. ``server`` imports this for
# the payload it builds; the viewer test pins the two to each other.
MEDIA_MANIFEST_KEY = "media"

# The shared output-viewer contract (``docs/research/mcp-apps-output-viewer-contract.md``,
# version 1) that both this server and the cloud server's viewer read. A result
# opts in with ``contract_version: 1`` plus an ``items`` array; the viewer then
# renders ``items`` and ignores the legacy manifest. The ``media`` manifest stays
# beside it because agents read its on-disk paths. ``server`` imports these for
# the payload it builds and the viewer embeds them, so the two cannot drift.
CONTRACT_VERSION_KEY = "contract_version"
CONTRACT_VERSION = 1
ITEMS_KEY = "items"

# The self-contained document. It speaks the ext-apps postMessage bridge:
# announces `ui/initialize` at the protocol version above, then sends
# `ui/notifications/initialized` only once the id-matched response arrives;
# ignores any message not posted by the host window; handles the `tool-result` delivery, the
# `host-context-changed` theme signal, and `ui/resource-teardown` (acknowledged
# with an empty result); and reports its height with
# `ui/notifications/size-changed`, again whenever the content resizes (media
# decodes after it is inserted). It never calls a tool, never
# fetches, and never touches `innerHTML` — DOM text goes through `textContent`
# and media through `data:` URLs, so the default CSP is all it needs.
#
# Rendering model: a result that opts into the shared contract
# (`contract_version: 1` plus an `items` array, which `fetch_outputs` sends) is
# drawn from `items` alone; see `renderItems`. Any other contract version shows
# text only. Without the opt-in (`preview_media`), the legacy model applies:
# a `content[]` block of `type: "image"` or `type: "audio"`
# carries base64 the host already delivered (what
# `fetch_outputs(inline_images=True)` and `preview_media` produce), rendered as a
# `data:` URL in an <img> / <audio>. The `structuredContent` manifest
# (MEDIA_MANIFEST_KEY: `{path, media_type, bytes, inline}` per file) adds a
# path-and-size row for every file that was NOT inlined (a video, or one past
# the inline budget); an inlined file is already shown from its content block.
OUTPUT_VIEWER_HTML = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>{OUTPUT_VIEWER_TITLE}</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{
    margin: 0;
    padding: 12px;
    font: 13px/1.5 system-ui, -apple-system, sans-serif;
  }}
  .item {{ margin: 0 0 16px; }}
  .item:last-child {{ margin-bottom: 0; }}
  .media {{
    display: block;
    max-width: 100%;
    height: auto;
    border-radius: 6px;
  }}
  .meta {{ margin-top: 4px; opacity: 0.7; word-break: break-all; }}
  .empty {{ opacity: 0.7; }}
</style>
</head>
<body>
<main id="root"></main>
<script>
(function () {{
  "use strict";
  var PROTOCOL_VERSION = {_UI_PROTOCOL_VERSION!r};
  var APP_INFO = {json.dumps(_APP_INFO)};
  var MEDIA_MANIFEST_KEY = {json.dumps(MEDIA_MANIFEST_KEY)};
  var CONTRACT_VERSION_KEY = {json.dumps(CONTRACT_VERSION_KEY)};
  var CONTRACT_VERSION = {CONTRACT_VERSION};
  var ITEMS_KEY = {json.dumps(ITEMS_KEY)};
  var root = document.getElementById("root");
  var reqId = 0;
  var initialized = false;

  function post(message) {{
    // The iframe origin is opaque under the sandbox, so target "*"; the host
    // validates the source frame on its side.
    if (window.parent && window.parent !== window) {{
      window.parent.postMessage(message, "*");
    }}
  }}

  function notify(method, params) {{
    post({{ jsonrpc: "2.0", method: method, params: params || {{}} }});
  }}

  function reply(id, result) {{
    post({{ jsonrpc: "2.0", id: id, result: result || {{}} }});
  }}

  var lastHeight = -1;
  function reportSize() {{
    // Measure the body's own box (content + its padding), not the root's
    // scroll height: the root never reports less than the iframe viewport, so
    // once a host grows the frame from this number it could never shrink back.
    var height = Math.ceil(document.body.getBoundingClientRect().height);
    if (height === lastHeight) {{ return; }}
    lastHeight = height;
    notify("ui/notifications/size-changed", {{ height: height }});
  }}

  // Media decodes asynchronously (even from a `data:` URL), so the height
  // reported right after `render()` misses it; re-report on every resize of
  // the measured body, growing or shrinking (e.g. a narrowed panel).
  // The per-element load listeners below cover a host without ResizeObserver.
  if (typeof ResizeObserver === "function") {{
    new ResizeObserver(reportSize).observe(document.body);
  }}

  function clear() {{
    while (root.firstChild) {{ root.removeChild(root.firstChild); }}
  }}

  function addText(parent, className, text) {{
    var el = document.createElement("div");
    el.className = className;
    el.textContent = text;
    parent.appendChild(el);
    return el;
  }}

  function isDataUrl(value) {{
    return typeof value === "string" && value.indexOf("data:") === 0;
  }}

  // Default MIME per inline `content[]` block type. MCP carries images and
  // audio as content blocks; there is no video block type.
  var BLOCK_MIME = {{ image: "image/png", audio: "audio/wav" }};

  // Build a `data:` URL from an image/audio `content[]` block. The host
  // delivers the base64 the tool already produced; mirror it back into media.
  function blockDataUrl(block) {{
    if (!block || isDataUrl(block.data)) {{ return block ? block.data : null; }}
    if (typeof block.data !== "string") {{ return null; }}
    var mime = block.mimeType || BLOCK_MIME[block.type];
    return "data:" + mime + ";base64," + block.data;
  }}

  function renderMedia(parent, mediaType, dataUrl) {{
    // Only ever a `data:` URL reaches here — never a path, a file: URL, or a
    // loopback http URL — so the default CSP (img/media `data:`) covers it.
    if (!isDataUrl(dataUrl)) {{ return false; }}
    var kind = (mediaType || "").split("/")[0];
    var tag = kind === "video" ? "video" : kind === "audio" ? "audio" : "img";
    var el = document.createElement(tag);
    el.className = "media";
    if (tag !== "img") {{ el.controls = true; }}
    el.addEventListener(tag === "img" ? "load" : "loadedmetadata", reportSize);
    el.src = dataUrl;
    parent.appendChild(el);
    return true;
  }}

  function renderContentBlock(block) {{
    var item = document.createElement("div");
    item.className = "item";
    var mime = block.mimeType || BLOCK_MIME[block.type];
    if (!renderMedia(item, mime, blockDataUrl(block))) {{
      return false;
    }}
    root.appendChild(item);
    return true;
  }}

  function renderFileRecord(file) {{
    var item = document.createElement("div");
    item.className = "item";
    addText(item, "empty", "File on disk — not inlined.");
    var meta = [];
    if (file && file.path) {{ meta.push(String(file.path)); }}
    if (file && file.media_type) {{ meta.push(String(file.media_type)); }}
    if (file && typeof file.bytes === "number") {{
      meta.push(file.bytes + " bytes");
    }}
    if (meta.length) {{ addText(item, "meta", meta.join(" \\u00b7 ")); }}
    root.appendChild(item);
  }}

  // One `items` entry that is not shown as media: filename, type and size.
  function renderItemRow(entry) {{
    var item = document.createElement("div");
    item.className = "item";
    addText(item, "empty", "File on disk — not inlined.");
    var meta = [];
    if (entry && entry.filename) {{ meta.push(String(entry.filename)); }}
    if (entry && entry.mime_type) {{ meta.push(String(entry.mime_type)); }}
    if (entry && typeof entry.size_bytes === "number") {{
      meta.push(entry.size_bytes + " bytes");
    }}
    if (meta.length) {{ addText(item, "meta", meta.join(" \u00b7 ")); }}
    root.appendChild(item);
  }}

  // Shared contract, version 1: walk `items` in order. An item flagged
  // `image_block` takes the next image `content[]` block and one flagged
  // `audio_block` the next audio block; every other item takes none, so a
  // video or an over-budget file cannot shift a block onto the wrong card. If
  // the flag count and the block count differ, pair nothing (text only).
  function renderItems(entries, content) {{
    var blocks = {{ image: [], audio: [] }};
    var wanted = {{ image: 0, audio: 0 }};
    var i;
    for (i = 0; i < content.length; i++) {{
      if (content[i] && blocks.hasOwnProperty(content[i].type)) {{
        blocks[content[i].type].push(content[i]);
      }}
    }}
    for (i = 0; i < entries.length; i++) {{
      if (entries[i] && entries[i].image_block === true) {{ wanted.image++; }}
      else if (entries[i] && entries[i].audio_block === true) {{ wanted.audio++; }}
    }}
    if (wanted.image !== blocks.image.length || wanted.audio !== blocks.audio.length) {{
      return 0;
    }}
    var next = {{ image: 0, audio: 0 }};
    var rendered = 0;
    for (i = 0; i < entries.length; i++) {{
      var entry = entries[i];
      if (!entry || typeof entry !== "object") {{ continue; }}
      var type = entry.image_block === true ? "image"
        : entry.audio_block === true ? "audio" : null;
      var shown = false;
      if (type !== null) {{
        var block = blocks[type][next[type]++];
        // The block's media type must match the item's, and the item's kind
        // (never the filename) picks the element.
        if (entry.kind === type && block.mimeType === entry.mime_type) {{
          var card = document.createElement("div");
          card.className = "item";
          if (renderMedia(card, type + "/", blockDataUrl(block))) {{
            root.appendChild(card);
            shown = true;
          }}
        }}
      }}
      if (!shown) {{ renderItemRow(entry); }}
      rendered++;
    }}
    return rendered;
  }}

  // The contract's fallback: show the result's own `content[]` text (through
  // `textContent`), never media, when the viewer cannot draw it.
  function renderTextFallback(content, notice) {{
    addText(root, "empty", notice);
    for (var t = 0; t < content.length; t++) {{
      if (content[t] && content[t].type === "text" &&
          typeof content[t].text === "string") {{
        addText(root, "meta", content[t].text);
      }}
    }}
  }}

  function render(result) {{
    clear();
    var content = (result && result.content) || [];
    var structured = result && result.structuredContent;
    var version = structured ? structured[CONTRACT_VERSION_KEY] : undefined;
    if (result && result.isError === true) {{
      renderTextFallback(content, "No inline preview available.");
      reportSize();
      return;
    }}
    if (typeof version === "number" && version !== CONTRACT_VERSION) {{
      // A future contract version: draw no media from version-1 names.
      renderTextFallback(content, "This result needs a newer viewer.");
      reportSize();
      return;
    }}
    if (version === CONTRACT_VERSION && Array.isArray(structured[ITEMS_KEY])) {{
      if (!renderItems(structured[ITEMS_KEY], content)) {{
        renderTextFallback(content, "No inline preview available.");
      }}
      reportSize();
      return;
    }}
    var rendered = 0;
    var i;
    for (i = 0; i < content.length; i++) {{
      if (content[i] && BLOCK_MIME.hasOwnProperty(content[i].type) &&
          renderContentBlock(content[i])) {{
        rendered++;
      }}
    }}
    var media = structured && structured[MEDIA_MANIFEST_KEY];
    if (Array.isArray(media)) {{
      for (i = 0; i < media.length; i++) {{
        // An inlined file was already rendered from its content block.
        if (!media[i] || media[i].inline === true) {{ continue; }}
        renderFileRecord(media[i]);
        rendered++;
      }}
    }}
    if (!rendered) {{
      addText(root, "empty", "No inline preview available.");
    }}
    reportSize();
  }}

  function applyTheme(context) {{
    // A context update carries only the fields that changed: leave the scheme
    // alone when it has no `theme`. Explicit light/dark wins; any other theme
    // falls back to the CSS default (`color-scheme: light dark`).
    if (!context || !("theme" in context)) {{ return; }}
    var theme = context.theme;
    if (theme === "light" || theme === "dark") {{
      document.documentElement.style.colorScheme = theme;
    }} else {{
      document.documentElement.style.removeProperty("color-scheme");
    }}
  }}

  // The host can hand the first tool result either as the `ui/initialize`
  // response or as a follow-up `tool-result` notification; accept both shapes.
  function extractToolResult(payload) {{
    if (!payload) {{ return null; }}
    if (payload.toolResult) {{ return payload.toolResult; }}
    if (payload.content || payload.structuredContent) {{ return payload; }}
    return null;
  }}

  window.addEventListener("message", function (event) {{
    // Only the host window speaks the bridge; a sibling frame holding this
    // window's proxy must not be able to spoof or wipe the preview.
    if (event.source !== window.parent) {{ return; }}
    var msg = event.data;
    if (!msg || typeof msg !== "object") {{ return; }}
    var method = msg.method;
    if (method === "ui/notifications/tool-result") {{
      var tr = extractToolResult(msg.params);
      if (tr) {{ render(tr); }}
      return;
    }}
    if (method === "host-context-changed" ||
        method === "ui/notifications/host-context-changed") {{
      applyTheme(msg.params && (msg.params.hostContext || msg.params));
      return;
    }}
    if (method === "ui/resource-teardown") {{
      clear();
      // A request, not a notification: the host awaits this acknowledgement.
      if (msg.id !== undefined) {{ reply(msg.id, {{}}); }}
      return;
    }}
    if (method === "ping" && msg.id !== undefined) {{
      reply(msg.id, {{}});
      return;
    }}
    // The `ui/initialize` response: id-matched, may carry initial render data
    // and host context. `initialized` is sent only after it, per the bridge's
    // handshake order; an error reply is shown rather than leaving a blank panel.
    if (method === undefined && msg.id === reqId && !initialized) {{
      if (msg.error) {{
        clear();
        addText(root, "empty", "Preview unavailable: " +
          String(msg.error.message || "host rejected the viewer."));
        reportSize();
        return;
      }}
      if (!msg.result) {{ return; }}
      initialized = true;
      applyTheme(msg.result.hostContext);
      notify("ui/notifications/initialized", {{}});
      var initial = extractToolResult(msg.result);
      if (initial) {{ render(initial); }}
    }}
  }});

  // Kick off the handshake.
  reqId++;
  post({{
    jsonrpc: "2.0",
    id: reqId,
    method: "ui/initialize",
    params: {{
      appInfo: APP_INFO,
      appCapabilities: {{}},
      protocolVersion: PROTOCOL_VERSION
    }}
  }});
  reportSize();
}})();
</script>
</body>
</html>
"""


def build_apps() -> Apps:
    """The configured :class:`~mcp.server.apps.Apps` extension to hand ``MCPServer``.

    Registers the single output-viewer resource and nothing else. No ``csp=`` is
    passed, so the SDK writes no ``_meta.ui.csp`` and the host applies the
    ext-apps DEFAULT policy — which already allows the ``data:`` URLs and text
    this viewer uses while forbidding every connect/frame origin it does not. The
    ``_meta.ui.resourceUri`` pointer is stamped on the tools in ``server`` via
    :data:`TOOL_META` rather than through ``apps.tool`` so the existing
    ``@mcp.tool()`` result tools keep their one decorator.
    """
    apps = Apps()
    apps.add_html_resource(
        OUTPUT_VIEWER_URI,
        OUTPUT_VIEWER_HTML,
        name=OUTPUT_VIEWER_URI,
        title=OUTPUT_VIEWER_TITLE,
    )
    return apps
