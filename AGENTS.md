# Agent Guidelines — comfy-mcp

A short guide for AI agents (and humans). **Keep it in sync:** a PR changing the
architecture rule, the toolchain, or the tool set updates it too. `comfy-mcp` is a small,
standalone [MCP](https://modelcontextprotocol.io) server that lets an agent drive a user's
**local** ComfyUI: a **thin wrapper over
[`comfy-cli`](https://github.com/Comfy-Org/comfy-cli)**, the engine.

## The architecture rule — thin wrapper only (read this first)

Every tool is a passthrough to the `comfy` binary — the only way to reach comfy-cli is the
`_run_comfy(*args)` helper in `src/comfy_mcp/server.py`, which shells out to `comfy --json
--where local <args>` (global flags **before** the subcommand), parses comfy-cli's versioned
`envelope/1` result, and returns its `data`. Do not bypass it.

Hard guardrails — a PR breaking any of these should be rejected:

- **Every tool is a `comfy --json --where local` passthrough.** New functionality belongs in
  comfy-cli, exposed here as a thin `_run_comfy` call. A feature that can't be a `comfy`
  subcommand needs a comfy-cli change, not a workaround here.
- **No HTTP client.** This server never talks to ComfyUI (or anything else) over HTTP
  directly — no `httpx`/`requests`/`aiohttp`/`urllib` calls to a server. comfy-cli owns all
  I/O with ComfyUI (reaching a *local* process means shelling out to `comfy`, never opening
  a socket).
- **No code from the cloud MCP.** Do not copy code, patterns, or dependencies from
  `Comfy-Org/comfy-cloud-mcp-server` — a multi-tenant HTTP service with per-session state,
  signed URLs, analytics, and a cloud API client, none of which apply here. This repo is
  local-only, single-process, with no filesystem/multi-tenancy concerns to design around.

A tool may COMPOSE more than one passthrough when the value is in the sequence, not new
logic — `fetch_template` runs `templates fetch` then `validate`, telling the caller whether
the template it wrote can run; `download_model` submits `model download --background` then
polls `model download-status` so a multi-GB transfer doesn't hold the MCP request open. That
stays inside the rule: every call goes through `_run_comfy`, the verdict is comfy-cli's own,
no product behavior is added. Breaching it means deriving the answer here (parsing the
graph, keeping a table of what is "supported") instead of asking the engine — e.g.
`download_model` sizing the file on disk instead of reading its `status`. `install_node`
composes for a different reason: `comfy node install` runs Manager's `cm-cli`, which a
legacy clone under `custom_nodes/` can't provide, so it reads `comfy env`'s manager fields
BEFORE the consent prompt rather than authorize third-party code on a call that can't
succeed. It fails OPEN and shares `workflow_deps`' two helpers so the two can't drift, and
reads its VERDICT from printed text (`_extract_install_failures`) — cm-cli prints a pack's
failure before consulting `--exit-on-fail`, so a pack that never installed came back `ok:
true` — on the standing of `_extract_saved_paths`: no envelope, so text is the only channel
and the verdict is cm-cli's own sentence, matched one-directionally so a wording change
regresses rather than fails every install. `workflow_deps` reads its answer off DISK because
the engine leaves none — `comfy node deps-in-workflow` emits no envelope and REQUIRES an
`--output` path — so the temp-file round trip is the contract, and the manifest goes back as
written bar `failure_log._scrub_text` masking repo-URL credentials. `restart_comfyui`
composes a THIRD pair: `comfy stop --port <p> --dry-run` / `comfy stop --port <p>` show who
holds a leftover port to recycle — never a `psutil`/HTTP check; that verdict stays
comfy-cli's.

The one thing that legitimately lives here rather than in comfy-cli is **MCP protocol
surface** — capabilities comfy-cli can't express. Today that's the per-call confirmation on
tools that can spend money, destroy local state, run third-party code, kill a process, or
expose the machine: `partner_generate`, `run_template`, `run_workflow`,
`switch_comfyui_version`, `install_node`, `update_comfyui` when `target="all"`, the
`launch_comfyui`/`restart_comfyui` pair when `extra_args` would publish ComfyUI to the
network, and again to kill an untracked server. comfy-cli owns the credit-spend interlock
and the durable "always proceed" (`comfy generate consent always`); this server only raises
the confirmation over MCP **elicitation** — the protocol's y/N prompt — then forwards the
answer as `--yes`/`--allow-spend`, or (for the five the CLI doesn't gate at all) refuses to
run the command. It stores no consent of its own — all share one fail-closed body,
`_elicit_approval`; give a new gate its own `_ApprovalWording`, not a second copy. Adding
*product* behavior here is still a guardrail breach; adapting comfy-cli's contract to an MCP
primitive is this repo's job. Project anchoring (`_project_root`, `COMFY_PROJECT`, the
`project` tool) is the same kind of adaptation: comfy-cli resolves its governing `project/1`
by walking up from its own process cwd, assuming a persistent shell session an MCP client's
arbitrary per-call cwd can't provide, so this server passes `cwd=` on its own spawns instead
— the `status`/`init` verdicts stay entirely comfy-cli's own. `search_models`' retry is the
same kind: a `comfy models` predating `--host` gets the configured target through comfy-cli's
own `COMFY_LOCAL_URL`, set in that child's env only (`_run_comfy(local_url=…)`).

The second MCP-surface capability is the startup **machine snapshot**
(`_machine_snapshot_block`): comfy-cli's own `hardware` payload, quoted verbatim into the
handshake instructions, fail-open on any probe failure — no derived verdict, same guardrail.

The third is the static **tool annotations** every `@mcp.tool()` carries
(`types.ToolAnnotations`: `readOnlyHint` / `destructiveHint` / `idempotentHint` /
`openWorldHint`, plus a `title` where the bare name is opaque — `which` / `discover` /
`nodes`). They are `tools/list` metadata comfy-cli can't express, so a host stops confirming
on the spec's destructive/open-world DEFAULTS before a harmless read like `server_info`. No
product behavior — the hints DESCRIBE each passthrough, they don't gate it (the per-call
confirmation above is the gate): `openWorldHint` is true only where comfy-cli reaches the
open internet / Comfy Cloud / a partner API / a registry, NOT the local ComfyUI process or
filesystem (so `search_models`, a ComfyUI-install read, is closed-world while `download_model`,
an arbitrary-URL fetch, is open-world) — a ComfyUI the user points `COMFYUI_URL`/`HOST` at
still counts as "the ComfyUI process", and a tool that MAY reach out (a partner node, a
cold-cache registry or gallery fetch) is open-world. Multi-mode tools annotate for their
worst action: `job` / `download` for `cancel`, and every tool that can replace a file at a
caller-chosen path (`out_path` / `out_dir` / `overwrite=True`) is destructive. The pinned classification lives in `tests/test_tool_annotations.py` — add
a new tool's row there with the tool.

The fourth is the **MCP Apps output viewer** (`output_viewer`): a `ui://comfy-mcp/output-viewer`
HTML resource, built as an `Apps()` extension and handed to `MCPServer(..., extensions=[...])`,
with `_meta.ui.resourceUri` stamped on `fetch_outputs` and `preview_media` ONLY. An Apps host
renders those tools' output inline; it adds NO product behavior — the resource and its pointer
are advertised unconditionally, so a non-Apps host ignores `_meta.ui` and still gets the same
text/image `content` the tools already return. The document renders the host-delivered tool
result with `data:` URLs and `textContent` only — no `fetch`, no `tools/call`, no socket, no
`file://`/loopback URL — so it needs no CSP widening past the ext-apps default. Same guardrail:
this is a protocol surface comfy-cli can't express, not a derived verdict.

The three *spend* gates — `partner_generate`, `run_template`, `run_workflow` — differ where
the engine's own shape differs, and those differences are load-bearing: `comfy generate`
always spends, so it always prompts and honors `spend.auto_confirm`, while `comfy
run-template` and `comfy run` are usually free and never read that setting, so neither
honors the generate-scoped always-proceed. They differ in what raises the prompt:
`run_template` prompts when `confirm_spend=True` unlocks spending, while `run_workflow`
sends the run unflagged first and prompts only when the ENGINE refuses it with
`spend_consent_required` (a free graph is never prompted, whatever the caller passed).
Its consent is pinned to the graph file's SHA-256 (a file that changes while the prompt is
open is refused, not run), and its `--allow-spend` probe latch is bound to the executable
it was taken against, so swapping `COMFY_BIN` mid-process re-probes. That shared opt-in policy is one body,
`_resolve_optin_spend_consent`, whose per-verb wording is an argument the way
`_ApprovalWording` is `_elicit_approval`'s. What still differs is the capability SIGNAL:
`run_template` can trust the verb, `run_workflow` must PROBE `comfy run --help` for the flag
— its docstring says why. `switch_comfyui_version`, `install_node` and `update_comfyui` sit
outside that axis: none spends credits and the CLI gates none, so their prompt is this
server's only gate, with no always-proceed to read. TWO are ARGUMENT-scoped, the danger
being the argument not the verb: the launch pair prompts only for `extra_args` publishing an
unauthenticated ComfyUI (`_network_exposing_args`), `update_comfyui` only for
`target="all"`, which pip-installs every third-party pack (`comfy`/`cli` never prompt).
`install_node` is NOT one — it prompts on EVERY call, its `names` argument RESTRICTS to
registry slugs, refusing a URL, since the prompt promises a REGISTRY pack.
`restart_comfyui`'s kill gate is STATE-scoped instead, firing mid-sequence once a launch
loses the port. Mirror the engine's contract per tool; never generalize one gate to another.

Local differentiators: discovery (`nodes`, `search_models`) reads the **live install**, custom nodes
included (`nodes` can take a saved `object_info`); `preview_media` returns comfy-cli's PNG inline.

## Module layout

`server.py` holds the wrapper core (`_run_comfy`, the envelope parser, the `--json-stream`
machinery, the spend-consent plumbing) and every `@mcp.tool()`. Eleven **leaf** modules sit
under it — none imports `server`, so the dependency edges only ever point one way.

Who owns what, per module: [`docs/agents/module-layout.md`](docs/agents/module-layout.md).

`server` reaches them **module-qualified** (e.g. `failure_log._log_failure(...)`) and
re-exports no BEHAVIOR: patching a moved name on `server` would silently patch nothing.
**Patch the owning module** (`monkeypatch.setattr(failure_log, "_FAILURE_LOG_PATH", …)`),
not `server` — the wrong one now raises `AttributeError`. Carve-out: public exception/model
TYPES (`ComfyCliError`, `SlotOverride`, `SlotVariants`) ARE name-imported — they ride many
`except`/`isinstance`/tool-signature sites and hold no mutable state a test could patch the
wrong copy of, so that risk doesn't apply.

## Toolchain

Python ≥ 3.10; pip + setuptools (no `uv.lock` here — comfy-cli bundles `uv` and may write a
stray one into the working directory; gitignored). **comfy-cli is deliberately NOT a declared
dependency** — don't "fix" that by adding one; `pyproject.toml`'s comment says why.

```bash
pip install -e '.[dev]'   # install with dev extras (pytest, ruff)
pytest -q                 # run the tests
ruff check .              # lint
ruff format --check .     # format check (run `ruff format .` to fix)
```

CI (`.github/workflows/ci.yml`) runs all three on Python 3.10 and 3.14 every PR; get them
green locally. Never add a `paths`/`paths-ignore` filter to its `pull_request` trigger —
`test (py3.10)`/`test (py3.14)` must report every PR; it no-ops on Markdown-only changes.

## Tests

Tests live in `tests/` and mock comfy-cli — no real ComfyUI, no `comfy` binary. `_run_comfy`
and the parser are exercised directly (`test_wrapper.py`, `test_parser.py`); each tool group
has its own file. Add a tool's test with it.

**Mock comfy-cli via the shared fixtures in `tests/conftest.py`, never a hand-rolled stub.**
They mirror how `server` spawns the CLI, so a spawn-signature change is one edit, not a sweep.
The fixture catalogue, the two spawn paths and the local-stub carve-out:
[`docs/agents/testing.md`](docs/agents/testing.md).

## Destined-public hygiene

This repository is **private but destined to go public.** Treat everything you write as if
it were already public:

- **No secrets** — API keys, tokens, or credentials in code, commits, tests, fixtures, or PR
  text. Credential-in-URL fixtures use `https://<user>:<pass>@host`: a bare `user:pass@`
  fails the secret-scanning diff gate, and a fake scheme documents a scrubber gap
  (`failure_log._URL_RE` needs `https?://`).
- **No internal hostnames, IPs, or internal-only URLs** in code, comments, or commit
  messages.
- **No internal-tracker references** in commits or PR titles/bodies — describe the change on
  its own terms.
- Prefer environment variables and documented config over anything hardcoded.

## Pull requests and Greenlight

This repo is enrolled in Greenlight (Swarmhost's agentic PR review), label-gated:

- **Apply the `greenlight` label to every PR you open** — that makes it evaluated and
  approval-eligible; without a trigger there is no evaluation, however green CI is.
  The `greenlight-evaluate` label or assigning `comfy-greenlight-bot` triggers
  evaluation only, without approval eligibility.
- Evaluation runs after CI on the exact head; a new head dismisses any earlier approval.
- Approval publishes only when all five axes are green — yellow posts a comment, no approval.
- Only trusted authors are evaluated (comfy-cloud-team; `cloud-code-bot`, `claude`,
  `swarmhost-app`). Others fail `author_not_trusted` and follow the fork path in
  CONTRIBUTING.md — expected, not a broken check. Re-run with `/swarmhost evaluate`.
