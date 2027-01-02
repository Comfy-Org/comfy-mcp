# Changelog

Notable changes per release. Dates are UTC.

The version is a **minor** bump whenever a tool's response shape or default
behaviour changes, even though that would be a major bump after 1.0 — while the
project is pre-1.0, minor is the strongest signal available, so read it as
"check the notes before upgrading".

## Unreleased

### Fixed

- `list_workflow_slots`, `set_workflow_slot` and `vary_workflow` now read the
  node catalog of the ComfyUI the run goes to when that is on this machine:
  Comfy Desktop's discovered port, or a loopback `COMFYUI_URL` / `COMFYUI_HOST`
  (an SSH tunnel). Before, they read comfy-cli's default local address (or its
  cached copy), so slot names, the mis-paired-slot refusal and the write could
  follow a different ComfyUI's node definitions than the one `run_workflow`
  runs on. A non-loopback remote is unchanged: comfy-cli reads a live catalog
  only from this machine.
- `run_template` with `params` now refuses, before any spend, a param aimed at
  a slot whose name and value comfy-cli paired wrongly (the same refusal
  `set_workflow_slot` and `vary_workflow` give). Skipped under a remote
  `COMFYUI_URL` / `COMFYUI_HOST`; best-effort, with at most a quarter of the
  call's time budget.
- The server instructions' advice for a template that cannot run (update
  ComfyUI, `install_node` a missing pack) now says both refuse under a remote
  target or `COMFY_LOCAL_URL`, so the fix goes on that ComfyUI's host.
- `workflow_deps` with a remote `COMFYUI_URL` / `COMFYUI_HOST`, an SSH tunnel
  or `COMFY_LOCAL_URL` configured now adds a `target_note`: its install states
  are this machine's, and `install_node` refuses there, so missing packs go on
  that ComfyUI's own host.
- `install_comfyui` on a machine that already has ComfyUI, with `COMFY_LOCAL_URL`
  set, no longer advises `update_comfyui` or `launch_comfyui`, which both refuse
  there; it says so and names the terminal commands (or the other host) instead.
- `install_node(names=["all"])` with a remote `COMFYUI_URL` / `COMFYUI_HOST`,
  an SSH tunnel or `COMFY_LOCAL_URL` configured now returns the LOCAL-ONLY
  refusal instead of advising `update_comfyui(target="all")`, which refuses
  in that configuration too.

- `server_info` with a remote `COMFYUI_URL` / `COMFYUI_HOST`, an SSH tunnel or
  `COMFY_LOCAL_URL` configured now marks `freshness` with a `target_note`: the
  `comfy outdated` report is this machine's install, possibly not the
  configured ComfyUI, so its "update first" advice applies only once both are
  known to be the same install, and `update_comfyui` refuses there. The
  docstring says the same.

- `fetch_template` and `get_template` with an SSH tunnel (a loopback
  `COMFYUI_URL` / `COMFYUI_HOST`) or `COMFY_LOCAL_URL` configured no longer tell
  the user to fix a template with missing weights or nodes through
  `download_model` or `update_comfyui`: both refuse while those are set
  (`download_model` only for `COMFYUI_URL` / `COMFYUI_HOST` without
  `COMFY_MCP_REMOTE_SHARED_MODELS=1`). `local_check` now says to install them on
  that ComfyUI's host, and keeps `download_model` for weights where it still
  works. Unchanged with no target set.
- `fetch_template` and `get_template` no longer tell the user to start ComfyUI
  with `launch_comfyui` when the configured ComfyUI cannot be checked through an
  SSH tunnel (a loopback `COMFYUI_URL` / `COMFYUI_HOST`) or `COMFY_LOCAL_URL`:
  `launch_comfyui` refuses while those are set. `local_check` now names the
  variable and says to start that ComfyUI or its tunnel, under the new reason
  `configured_target_unchecked`.
- `fetch_template` and `get_template` no longer tell the user to start ComfyUI
  with `launch_comfyui` when the template check timed out: ComfyUI may be
  running but busy. `local_check` now says the check did not finish and to
  re-check with `validate_workflow`, under the new reason `check_timed_out`.
- `fetch_template` and `get_template` with a remote ComfyUI configured
  (`COMFYUI_URL` / `COMFYUI_HOST`) no longer say in `local_check` that the
  node catalog was unreachable and to start ComfyUI with `launch_comfyui`. The
  check was never attempted (the remote's live catalog cannot be read from this
  machine) and `launch_comfyui` refuses with a remote. The summary now names the
  route that works, a saved catalog passed as `object_info_path` to
  `validate_workflow`, under the new reason `remote_catalog_unreadable`.
- `get_logs` with a remote ComfyUI configured (`COMFYUI_URL` / `COMFYUI_HOST`)
  now carries a `comfy_target_note`: `comfy logs` reads this machine's log file,
  so an agent diagnosing a failed remote run no longer reads a local log, or a
  local "no log file", as the remote's. Unchanged with no remote configured.
- `emit_partner_workflow` with `COMFY_PROJECT` set and a relative `out_path`
  now stamps the spend warning (`_meta.comfy_mcp`, and `provenance` in the
  reply) into the workflow comfy-cli wrote under the project. It read the path
  against the server's own directory instead, so the warning was silently
  missing, or landed on an unrelated file of the same name there.

## 0.15.0

Node checks and several machine-changing tools now respect the ComfyUI your
runs go to. Live node checks read a configured target only on a loopback
address (a Desktop port, an SSH tunnel); for other hosts they refuse and ask for
a saved `object_info_path`. `launch_comfyui`, `restart_comfyui`,
`update_comfyui` (except `target="cli"`) and `switch_comfyui_version` refuse in
the remote-target configurations described below. Failed CLI calls show the
server's own error text. Minor rather than patch: those four tools now refuse
in configurations where they used to run.

### Fixed

- **A failed CLI call now carries the server's own reply.** comfy-cli's
  `client_error` and Cloud HTTP failures say "check `details.body` for the
  server's message", but this server dropped `details.body`. A ComfyUI 400 that
  names the missing custom node came back as "Error running workflow (HTTP
  400)" and nothing else. The body is now rendered as `body: …`, scrubbed and
  capped like the other detail fields.
- **`validate_workflow`, `nodes` and the template `local_check` now check the
  configured remote (`COMFYUI_URL` / `COMFYUI_HOST`), not this machine.** Runs
  already went to the remote, so a node class installed only there was reported
  missing, and one installed only here passed the check and then failed the
  run. A loopback target (a Desktop port, an SSH tunnel) gets `--host` /
  `--port` the same way as `run`. comfy-cli reads a live catalog from loopback
  hosts only, so for any other host these checks now refuse up front and name
  `object_info_path` (a saved copy of the remote's `/object_info`); the template
  `local_check` reports `checked: false`. A saved catalog is never forwarded, so
  it works even if `COMFYUI_URL` is malformed; live checks now reject a
  malformed value, as runs do. With no remote configured,
  the only change is that a single live Comfy Desktop port is now passed to
  these checks, as it already was to runs.

- **`launch_comfyui` and `restart_comfyui` refuse when `COMFY_LOCAL_URL` is
  set, like `install_node`, `update_comfyui` and `install_comfyui` already do.**
  That variable points the run tools at another ComfyUI, but `comfy launch`
  ignores it. So a launch or restart started a server on this machine that runs
  never reached, and reported success. `launch_comfyui` now returns
  `reason: remote_target_configured` with `remote_target.source:
  COMFY_LOCAL_URL` (host and port `null`: the value is never read or echoed).
  `restart_comfyui` raises before any stop. `download_model` is unchanged: with
  `COMFY_LOCAL_URL` set it still downloads here, and `workflow_models` says
  where the file lands.

- **`update_comfyui` and `switch_comfyui_version` no longer change the wrong
  machine when a remote ComfyUI is configured.** Both wrap `comfy update`,
  which takes no `--host`/`--port`, so with `COMFYUI_URL` / `COMFYUI_HOST` set
  they updated or switched the ComfyUI install on the machine running this
  server, while the remote the run tools submit to kept its old code. They now
  refuse up front, before the consent prompt and before anything spawns
  (including `switch_comfyui_version`'s running-server check), the same way
  `install_node` does: same rules, so a set `COMFY_LOCAL_URL` and a loopback
  target are refused too, and a lone `COMFYUI_PORT` or no target config behaves
  as before. `update_comfyui(target="cli")` is unchanged: it upgrades the local
  comfy-cli package, which is correct whichever ComfyUI runs go to.

- **An empty filtered `search_templates` no longer blames the query word.**
  With a `type`, `tag`, `model` or `provider` filter set, the hint said the
  word "matched nothing in the gallery", though it was only checked against the
  filtered rows (`kontext` with `type="video"` matches nothing, but matches 4
  image templates). The hint now names the filter and says the word may match
  without it. With no filter the wording is unchanged.

## 0.14.0

The inline output viewer plays audio, and an install can no longer land on a
different machine from the one runs go to. Minor rather than patch:
`fetch_outputs(inline_images=True)` adds the shared output-viewer contract
(`contract_version`, `items`) to its structured result.

### Added

- The server passes the name your assistant gives itself (`clientInfo.name`,
  e.g. `claude-ai`, `cursor-vscode`) to comfy-cli as `COMFY_MCP_CLIENT`, so
  local MCP usage can be split by assistant the way hosted usage already is.
  Lowercased, limited to `[a-z0-9._/+-]`, capped at 64 characters; a
  URL-shaped name is dropped whole. comfy-cli records it only in a release
  that reads the variable, and subject to its consent settings.

### Changed

- `fetch_outputs(inline_images=True)` now also sends the shared output-viewer
  contract (`contract_version: 1` and `items`, one per file) in its structured
  result, and the inline viewer draws from `items`. The `media` manifest is
  unchanged. Items carry no bytes: an inlined image or audio clip is flagged
  `image_block` / `audio_block` and its bytes stay on the content block.

### Fixed

- `install_comfyui` now refuses when `COMFY_LOCAL_URL` is set, as `install_node`
  already does: that variable can point the run tools at another machine, so
  a local install might not be the ComfyUI runs go to. Nothing is installed
  and the user is not asked.
- The inline output viewer now plays audio. It read a `files` manifest the
  server never sent (the server sends `media`), so only images showed and
  inline audio from `fetch_outputs(inline_images=True)` was dropped. Files
  that were not inlined (a video, or one past the inline budget) now show
  their path and size.

## 0.13.0

An agent can now install ComfyUI where there is none, and a workflow's missing
model downloads into the folder Comfy Desktop reads. Minor rather than patch:
`workflow_models`' `missing[].download` changes shape (`model_type` replaces
`relative_path` for a models-folder row), and a `COMFYUI_URL` with credentials
or a loopback target for `install_node` is now refused.

### Added

- **`install_comfyui`: an assistant can now install ComfyUI on a machine that has
  none.** Before this, no tool could, so a new user asking for a first image hit a
  dead end. Wraps `comfy --skip-prompt install --<gpu>`; asks the user every call
  (or `confirm_install=True` on a client that cannot prompt); `gpu="auto"` picks a
  concrete flag; refuses if ComfyUI is already there. Then `launch_comfyui`.

- `server_info` now reports `comfy_bin`, the absolute path of the `comfy`
  binary this server runs, so an assistant debugging its setup can see which
  comfy-cli install is in use instead of searching for it.

- `server_info`'s `freshness` block carries `"timed_out": true` when this
  server stopped the `comfy outdated` probe at its time limit, beside the raw
  `error`, so an agent can tell a slow probe from a comfy-cli failure.

- **A Streamable HTTP transport, off by default.** `comfy-mcp` has only ever
  served stdio, which requires each client to spawn its own copy — so a server
  already running next to ComfyUI, in the same container or on another machine,
  had nothing to connect to. Set `COMFY_MCP_TRANSPORT=http` (or
  `streamable-http`) to serve Streamable HTTP instead, with `COMFY_MCP_HOST` and
  `COMFY_MCP_PORT` for the listener (default `127.0.0.1:8765`, clear of
  ComfyUI Desktop's 8000 and ComfyUI's 8188). It serves one session at a
  time; a second client gets 503 until the first ends or idles out (10 min). Unset, everything behaves exactly as
  before. **The bind is loopback by default and a non-loopback address is
  refused** unless `COMFY_MCP_ALLOW_REMOTE_BIND=1` is also set: this server has
  no authentication and neither does the ComfyUI it drives, so binding it wide
  publishes arbitrary workflow execution and file access under ComfyUI's
  directories to anything that can reach the host. An unrecognized transport, a
  bad port, or a non-loopback bind without the opt-in each fail at startup with
  a message naming the variable, rather than falling back to stdio and leaving
  nothing listening on the port you expected.
  Every loopback bind also validates the `Host` and `Origin` headers, so a
  web page cannot reach the listener through DNS rebinding.

### Changed

- **A workflow's missing model now downloads into the folder Comfy Desktop
  reads.** `workflow_models` hands each row's folder to `download_model` as the
  new `model_type`, and `download_model` forwards it as `comfy model download
  --type` with Desktop's discovered port, so comfy-cli asks that ComfyUI where
  the type goes (its model library, `extra_model_paths`) instead of writing into
  its own workspace. **Response shape change:** `missing[].download` carries
  `model_type` instead of `relative_path` for a `models/<folder>` row. Needs
  comfy-cli 1.32.0; an older one saves into `models/<type>` as before, with a
  `model_type_note`.
- **`run_workflow` asks about credits when the ENGINE says there is something
  to spend, not when the caller passes `confirm_spend=True`.** The prompt was
  driven off the argument, so an agent that passed it prophylactically — which
  the tool description gave it every reason to do — put a credit confirmation
  in front of every run, including the overwhelming majority that run for free
  on the user's own ComfyUI. Only comfy-cli can tell a paid graph from a free
  one, so the run now goes out unflagged first: a partner-free graph is
  byte-identical without `--allow-spend` and simply runs, while a paid one
  fails closed with `spend_consent_required` having submitted nothing, and
  *that* refusal is what raises the prompt. A free workflow is therefore never
  prompted whatever the caller passed, and consent is still per-call and still
  asked exactly once per call. Declining it returns that refusal too, so the
  `partner_nodes` it names and its `spend_consent_required` code survive the
  decline. On a client that supports MCP elicitation it is
  still never something the model can grant itself. On one that cannot elicit
  there is no prompt to raise, so `confirm_spend=True` is the only consent
  there is and the tool description says to set it only when the user has
  actually agreed — unchanged by this release, and the same fallback
  `partner_generate` documents. Reported in #300. An engine with no interlock
  keeps the up-front prompt, because no refusal will ever arrive to raise it;
  that is a build past the fail-open version check, or a capability probe that
  could not answer — see the next entry for what happens when it was wrong.

### Fixed

- **A cached capability answer could let a paid graph run with nobody asked.**
  `run_workflow` skips the up-front spend prompt when `comfy run --help` says
  the engine has `--allow-spend`, because a gated engine will refuse the
  unflagged run and the prompt is better raised on that refusal. That probe
  latched on a process-wide boolean, so ONE positive answer silenced the
  up-front prompt for the life of the server — and a `COMFY_BIN` replaced or
  rolled back to an ungated build inside that lifetime has no interlock to
  refuse with, so the next paid graph simply ran and spent. The latch is now
  bound to the executable it was taken against (resolved real path plus
  device, inode, size and mtime), so a rollback re-probes; an identity that
  cannot be read — a macOS TCC denial resolves on PATH and refuses to be
  stat'ed — re-probes every call rather than latching, and deliberately does
  not refuse, because refusing would re-prompt every `confirm_spend=True`
  caller on FREE graphs ([#300](https://github.com/Comfy-Org/comfy-mcp/issues/300)).
  Reported by @skishore23 on [#322](https://github.com/Comfy-Org/comfy-mcp/pull/322).

- **A spend approval could be discarded and the same person asked twice.** On
  the `2026-07-28` transport the answer arrives on a RETRY of the whole tool
  call, and `request_state` is keyed on the prompt's text. This gate has two
  wordings — up front on an engine with no interlock, after the engine's
  refusal otherwise — chosen by a `comfy run --help` probe that can fail
  transiently. A probe that failed on the asking round and succeeded on the
  answering one rendered the other wording, whose digest did not match, so a
  valid approval was thrown away and a second prompt went out. The gate now
  also accepts the counterpart wording it could have minted on the asking
  round; both texts carry the same subject and the same graph digest, so a
  graph swapped under the prompt still defeats the claim and one answer is
  still redeemable exactly once. Reported by @skishore23 on
  [#322](https://github.com/Comfy-Org/comfy-mcp/pull/322).

- **A `run_workflow` spend approval covered a path, and now covers a graph.**
  `comfy run` re-reads the workflow file when the consented run spawns, and the
  human's decision sits between that read and the one the refusal came from — a
  window as long as a person takes to answer. Anything writing the file inside
  it, including a parallel `emit_partner_workflow` with the same `out_path`,
  changed what the approval bought: on the retry transport, where the answer
  arrives on a fresh call, the yes was spent on bytes nobody had been shown. The
  approval is now pinned to the file's SHA-256. The digest is quoted in the
  prompt — which is what the sealed `request_state` is keyed on, so a changed
  graph fails the nonce claim and is asked about afresh — and re-read in-frame
  for clients that elicit over the back-channel, where a mismatch refuses the
  run with nothing spent. A path this server cannot read itself pins on that
  fact and quotes nothing, so a run comfy-cli resolves on its own is unaffected.

- **An approved `run_workflow` spend could be discarded rather than spent.**
  The `--allow-spend` capability probe answers False whenever it *cannot*
  answer — a `comfy run --help` that exits nonzero, or that will not spawn —
  and neither says anything about whether the flag exists. So a `--help` hiccup
  could send a fully capable comfy-cli up the no-interlock branch, where the
  user was prompted up front, approved, and then had the run refused anyway
  with `spend_consent_required`: told consent was required moments after giving
  it, with the flag they authorized never forwarded. The refusal settles which
  answer was wrong — an engine lacking the flag has no gate to engage and would
  have run the graph and spent, so it can never emit that code — and the engine
  outranks the probe. The consent already in hand is now forwarded instead:
  exactly one prompt per call, as before, and no new route to spending
  unapproved, because the up-front prompt raises on a decline before any child
  is spawned.

- **The `run_workflow` decline message was wrong about every supported
  engine.** It told a caller who had just refused a spend not to retry with
  `confirm_spend=False`, because "`comfy run`'s spend gate is not in a
  comfy-cli release yet" and the graph would therefore run and spend. The gate
  shipped in comfy-cli **1.14.0 on 2026-08-04** — which is this server's own
  enforced floor — so on every engine that has the gate, the opposite was
  true: the graph fails closed and spends nothing. A build whose version
  cannot be parsed can pass the fail-open version guard without the gate; that
  case is still asked up front, because it would spend. The message now
  says so, and says it knowing the graph is paid, because the engine has
  already refused it by the time anyone is asked.

- **`install_node` no longer installs onto the wrong machine when a remote
  ComfyUI is configured.** It wraps `comfy node install`, which takes no
  `--host`/`--port`, so with `COMFYUI_URL` / `COMFYUI_HOST` set it installed the
  pack (and ran its install code) on the machine running this server and
  reported success, while the remote the run tools submit to never got it. It
  now refuses up front, before the consent prompt and before anything spawns,
  naming the remote and how to install there, the same way `restart_comfyui`
  and `download_model` already do. A set `COMFY_LOCAL_URL` (comfy-cli's
  variable, checked for presence only) is refused the same way, since it can
  point the run tools at another machine. **Behaviour change:** a loopback
  `COMFYUI_URL`/`COMFYUI_HOST` (e.g. `http://127.0.0.1:8189`) is now refused
  too, because it is as often a tunnel to another machine; unset it to install
  into this machine's comfy-cli workspace. A lone `COMFYUI_PORT` or no target
  config behaves as before.

- **`fetch_template` returns the path comfy-cli actually wrote.** comfy-cli
  runs in the `COMFY_PROJECT` directory when one is set, so a relative
  `out_path` was written there while the tool returned a path under the
  server's own working directory, and `run_workflow` then read a missing or
  stale file. `out_path` is now anchored once (a leading `~` or `~/`
  expanded, relative paths joined to comfy-cli's working directory, `..` and
  symlinks left for the filesystem to resolve), passed to `--out` as that
  absolute path, and returned unchanged.

- **`search_templates(exclude_api=True)` could return MORE rows than the same
  search without it, and every extra row was wrong.** A filter is a narrowing
  instruction, so it must not turn a filtering miss into loose matches. `image to image` with
  `exclude_api=True` dropped the only two phrase matches (both paid `API` rows),
  the phrase pass came back empty, and the all-words fallback then matched every
  `X to Image` row on the word `to` — a page of unrelated templates presented as
  the answer to a narrowed search. When the filter removed every phrase match,
  the fallback now keeps only free rows carrying the query words IN ORDER (gaps
  allowed), and an empty reply says why: `excluded_api_matches` counts the API
  rows the filter removed, and no word is called "matched nothing in the
  gallery" because it only appears on an API row. A PHRASING miss is still
  rescued (`MiniMax Text to Video` still finds `MiniMax H3: Text to Video`),
  including beside a paid `MiniMax: Text to Video` that matches the phrase,
  and the in-order test reads `tags` and `models` items as well as titles.
  That rescue can still return more rows than the unfiltered phrase pass (one
  paid phrase match, two free in-order matches); what it no longer returns is
  any-order matches.
  The promise covers `exclude_api` only: `tag` / `type` / `model` / `provider`
  and `runnable_only` are applied inside comfy-cli's `templates ls`, so the
  same widening is still reachable through them; closing that needs a second
  `templates ls` call per search and is not done. Found by @skishore23 in #221.

- **A `COMFYUI_URL` carrying a user name or password is refused with a
  redacted error** instead of quietly sending every request to
  that host without them. **Behaviour change:** such a URL used to be accepted.

- **The "upgrade comfy-cli" messages work again on comfy-cli 1.25.0 and newer.**
  From 1.25.0 comfy-cli reports an unknown verb or option as a `usage_error`
  envelope (exit 2) instead of a bare Click usage dump, and every missing-verb
  and missing-option degrade here required the bare dump. So on comfy-cli
  1.25.0 to 1.30.0, `workflow_models` (needs 1.31.0) returned
  `No such command 'models'.` with a `comfy workflow --help` hint instead of
  naming the release to upgrade to, and the same held for every other tool
  that gates on a newer verb or option. Both detectors now also accept
  comfy-cli's own `usage_error` envelope; an exit-2 envelope with any other
  code is still relayed as is.

## 0.12.0

A failing tool now tells the agent why. In 0.11.0 every tool failure reached
the client as the single line `Error executing tool <name>`, so an agent could
not tell "ComfyUI is not installed" from "the workflow is invalid" and had
nothing to act on. Minor rather than patch: the data tools gain an
`outputSchema` and `structuredContent`, every tool now declares explicit
`ToolAnnotations`, and consent prompts move to `InputRequiredResult` on the
2026-07-28 protocol revision.

The comfy-cli floor stays **>= 1.14.0**; `workflow_models` needs comfy-cli
**>= 1.31.0** and says so on an older one.

### Added

- **`workflow_models`: a workflow's missing models, with how to get each.**
  Wraps comfy-cli 1.31.0's `comfy workflow models`. Each missing file comes back
  with its models folder and, when the workflow's own notes give an https link,
  the exact `download_model` arguments, so an agent can fetch the files without
  the user naming a path, then check again live: `ready: true` confirms ComfyUI
  sees them. A check that read Comfy Desktop or `COMFY_LOCAL_URL` carries a
  `download_note`: a file still missing after a completed download landed where
  that ComfyUI does not read, so do not download it again.
  Read-only; an older comfy-cli gets an upgrade message.
- **Tool failures carry their reason to the client (#284, fixes #267).**
  `ComfyCliError` is now a `ToolError`, so the message and hint comfy-cli
  returned reach the agent instead of a bare `Error executing tool <name>`.
- **Workflow validation errors keep their details (#319).** A rejected
  workflow's `details.errors` and `details.node_errors` are included in the
  error, so the agent can name the node and input to fix.
- **`check_template` and `search_templates(runnable_only=True)` (#320).** Ask
  whether this install can run a template before running it: `runnable`,
  `missing-models` (with file names and download URLs), `api-required`, or
  `unknown`. It checks model files only, not custom nodes or input values, so
  validate with `local_check` before running.
- **Inline output viewer for MCP Apps hosts (#311, #312).** `fetch_outputs`
  and `preview_media` link a `ui://comfy-mcp/output-viewer` resource, so hosts
  that support MCP Apps show inline images in the chat; audio and video are not
  previewed there yet. Other hosts get the same text as before.
- **`fetch_outputs` reports video and audio outputs (#315).** With
  `inline_images=True` (default `False`), short audio is embedded and listed in
  the media manifest within the same count and size budget as images; video and
  large files come back as a path and size. A default call returns metadata
  only.
- **Structured results for the data tools (#314).** `job`, `fetch_outputs`,
  `server_info`, `run_workflow`, `run_template`, `partner_generate`,
  `download` and `download_model` publish an `outputSchema` and return
  `structuredContent` that mirrors the text block. **Behaviour change:** a
  payload that is not an object (a list, `null` or a scalar) is now wrapped
  as `{"data": ...}` in the text block too, so a caller that parsed the old
  bare value must read `data`. `fetch_outputs(inline_images=True)` also adds
  a `media` manifest to `structuredContent` that the text block does not
  carry; the manifest is absent when `url_only=True` or when no output
  directory resolves.
- **Explicit `ToolAnnotations` on every tool (#313).** Reads such as
  `server_info` and `nodes` are marked read-only and non-destructive, so hosts
  that confirm on the spec defaults stop prompting for them.
- **Consent prompts work on MCP 2026-07-28 (#317).** That revision has no
  server-to-client back-channel; spend and install gates now return an
  `InputRequiredResult` and read the answer back. Older protocol versions keep
  `ctx.elicit()`. Both fail closed.
- **Comfy Desktop's port is discovered when nothing is configured.** Comfy
  Desktop picks its port per launch (it moves off 8000 when that is taken), so
  the hardcoded `127.0.0.1:8188` default was frequently the wrong ComfyUI. With
  no `COMFYUI_URL` / `COMFYUI_HOST` and no `COMFY_LOCAL_URL`, the verbs that
  take `--host`/`--port` (`run`, `run-template`, `jobs`, `upload`, `models`) now
  follow the port in Desktop's own `port-locks` directory, but only when exactly
  one lock names a live process. Zero, stale or several live locks resolve to
  nothing, so behaviour is unchanged from today. Lock files are read from
  Desktop's own state directory (Windows/macOS: its `Comfy Desktop` user-data
  folder; Linux: `$XDG_STATE_HOME/comfyui-desktop-2`). A configured address
  always wins, and a discovered Desktop is never treated as a remote, so
  `download_model`, `restart_comfyui` and `server_info` behave as they do for a
  plain local install. `COMFY_LOCAL_URL` is only checked for being set, never
  parsed.
- **`list_workflow_slots` can answer for one node.** The new `node` parameter
  forwards `comfy workflow slots --node`, which has existed engine-side since
  comfy-cli 1.23.0 and was not reachable through this server. On a large graph
  the unfiltered answer is most of what an agent spends its context on, which is
  the first thing the reporter of
  [#303](https://github.com/Comfy-Org/comfy-mcp/issues/303) asked for: "on
  complex graph too much parameters occured as choice, waste of context". Takes
  a node id or a subgraph instance id, and a subgraph instance brings every
  `<id>/<inner>` slot inside it. On comfy-cli below 1.23.0 the call is refused
  with the version named rather than answered unfiltered, because an agent that
  believes the filter applied reads a whole graph's slots as one node's. An
  unknown id is comfy-cli's own `workflow_slot_invalid`, which lists the ids
  that do exist.

### Fixed

- **`search_models` asks the configured ComfyUI, not the local machine
  (#318).** `--host`/`--port` are forwarded to `comfy models`.
- **Cancelling `job(action="wait")` stops the wait (#316)** instead of polling
  for up to an hour on an abandoned thread.
- **A source or editable comfy-cli install is no longer refused as too old
  (#327).** Its unstamped `0.0.0` is treated as unknown, which fails open as
  the floor documents.
- **`emit_partner_workflow` names the aliases comfy-cli can emit (#221)**
  (`flux-ultra`, not `flux-pro`), and `validate_workflow` documents its
  `partner_nodes` / `spends_credits` cost signal.
- **`search_models` worked everywhere except on a Comfy Desktop install.** The
  verbs that take `--host`/`--port` forward a discovered Desktop port the same
  way they forward a configured remote, but `search_models`' version-skew retry
  — the one that re-sends the request through `COMFY_LOCAL_URL` when the
  installed `comfy models` predates those flags — asked a different question,
  "is a remote configured?", which a discovered Desktop answers no to. So with
  nothing configured, ComfyUI launched via Desktop, and a comfy-cli older than
  the release that added `--host` to `comfy models`, the flag was sent, rejected,
  and the retry re-raised Click's usage dump instead of running. That is exactly
  the configuration the Desktop fallback was added for. Nothing changes for a
  configured remote, for an operator-set `COMFY_LOCAL_URL` (which still stands
  the fallback down), or for an install with no target at all, where no `--host`
  is sent and a usage error naming it is still a real failure.
- **Three capability claims named the release that does NOT have the feature.**
  `search_templates(runnable_only=True)` told a caller its `--runnable` filter
  "landed after comfy-cli 1.26.0", the `search_models` remote refusal said
  `--host` "ships in a comfy-cli newer than v1.26.0", and the `search_models`
  docstring dated token-AND search to "newer than v1.15.0". All three were true
  when written — the first two had no release at all to point at — and all three
  made the reader derive the number that matters. comfy-cli **1.27.0** shipped
  both flags on 2026-11-18 ([#878](https://github.com/Comfy-Org/comfy-cli/pull/878),
  [#876](https://github.com/Comfy-Org/comfy-cli/pull/876)) and token search has
  been in **1.16.0** since 2026-08-10
  ([#684](https://github.com/Comfy-Org/comfy-cli/pull/684)), so each site now
  names its release, the two degrades name a `pip install --upgrade` bound you
  can act on, and the floors are constants
  (`_MIN_RUNNABLE_COMFY_CLI_STR`, `_MIN_MODELS_HOST_COMFY_CLI_STR`) beside
  `_MIN_WATCH_COMFY_CLI_STR` and `_MIN_BILLING_COMFY_CLI_STR`. The existing
  hedge guard only failed a claim at or below the **server-wide** floor, so it
  passed all three; it now fails *any* hedged comfy-cli version, across
  `server.py`, `target.py` and the README, and sees the shape that hid two of
  them (a clause between "landed" and "after"), on whole words only so a verb
  inside a longer word cannot fail CI on prose that hedges nothing. Two contract
  tests ask the real binary whether the flags are there, because a mocked
  `NoSuchOption` proves the message's wording and never its version. The
  token-search floor has no degrade to live in -- that path fails soft, with a
  narrower match and no error -- so its constant is pinned to the `search_models`
  docstring by a test instead, which is what keeps the number in one place.
- **`billing_status` described a comfy-cli that stopped existing in August.**
  0.11.0 said in five places — these release notes, the tool docstring, the
  README tool table, a code comment and a test — that no tagged comfy-cli
  release had `comfy cloud status` yet, and that its `unsupported: true`
  degrade was therefore "the common result today". The verb shipped in
  comfy-cli **1.17.0 on 2026-08-22**, nine releases before 0.11.0 went out,
  so on any install at or above **1.17.0** the degrade is unreachable
  and the message asking the user to upgrade could reach only installs
  still below comfy-cli **1.17.0**. The degrade now names the floor it is about — comfy-cli
  1.17.0 — the way `job(action="watch")` names 1.16.0, and a scheduled
  contract test asserts the real binary still has the verb, so the claim
  cannot go stale again without something failing.

### Changed

- **`download_model` and `download` no longer tell the agent that `completed`
  proves a model is usable.** Both said it was "the only proof", and it is not:
  nothing on comfy-cli's download path reads the response body or its
  content-type, so a URL answering `200 text/html` — a Hugging Face or Civitai
  repo *page*, a GitHub blob page, a Drive link — transfers successfully and
  leaves the web page at `dest` under the filename the caller asked for, with
  `status: "completed"`, `percent: 100.0` and `error: null`. Measured against
  comfy-cli `main`: 577 bytes of HTML saved as `notamodel.safetensors`, and
  276,289 bytes of model-card HTML as `flux1-dev.safetensors` from a bare
  `huggingface.co/<org>/<repo>` link. `search_models` cannot catch it either,
  because it lists filenames and never content, so both docstrings now say that
  `completed` proves the *transfer* finished and that the size has to be checked
  before reporting a model installed. The README tool table carried the same
  claim in both rows — `download(action="status")` as "the source of truth" and
  as "the only proof a model is complete and loadable" — and is corrected with
  them, so the user-facing docs and the agent-facing docstrings no longer
  disagree. Documentation only — no tool behaviour or response shape changes.
  The Hugging Face case is refused at the source as of Comfy-Org/comfy-cli#1187;
  the general content-type case is still open.
- **`fetch_outputs` no longer requires `out_dir`.** Omit it and `-o` is left
  off the argv entirely, so comfy-cli resolves the destination it already knows
  how to resolve. This tool was stricter than the command it wraps: a caller
  with a configured download directory still had to name a path on every call,
  and an LLM caller has to invent one — which is what the reporter of
  [#304](https://github.com/Comfy-Org/comfy-mcp/issues/304) asked to stop doing
  ("llm model do not assure the path, it should be made programmatically").
  Passing `out_dir` is unchanged, including both of its input guards. With
  `inline_images=True` the media manifest is now scoped by the directory
  comfy-cli reports in its own payload rather than by one recomputed here; with
  no parameter and no reported directory there is nothing to scope to, so the
  download's metadata is returned without a manifest instead of one built
  against the wrong directory. Full effect needs
  [comfy-cli#1158](https://github.com/Comfy-Org/comfy-cli/pull/1158), whose
  absence leaves `comfy download`'s own default shadowing its project-aware
  resolver.

## 0.11.0

The server now introduces itself, and a few answers that used to look finished
were not. `comfy-mcp --help` and `--version` print instead of exiting with no
output, and the MCP `initialize` handshake reports the installed package
version. Node search can tell a free node from a paid partner node,
`billing_status` is wired to `comfy cloud status` — **corrected
2026-11-17: that verb shipped in comfy-cli 1.17.0 on 2026-08-22; the
sentence published here claimed no tagged release had it** — and image,
video, and audio outputs can come back as an inline preview. Minor rather than patch:
several tool responses gain fields, and `launch_comfyui` / `restart_comfyui`
stop acting on the local server when a remote ComfyUI is configured.

The comfy-cli floor stays **>= 1.14.0**. Two verbs sit beside that floor
rather than under it. `job(action="watch")` needs comfy-cli >= 1.16.0, and a
server-wide raise would refuse every other tool on an install where only
watch is broken. `billing_status` is the other caveat: it needs
comfy-cli >= 1.17.0. **Corrected 2026-11-17** — as published this paragraph
said the verb was newer than every tagged release and that a current install
returns `unsupported: true`; 1.17.0 shipped 2026-08-22 and returns a
balance.

### Added

- **`comfy-mcp --help` and `--version`.** A bare `comfy-mcp` still serves MCP
  over stdio. The two flags print a short usage screen and the installed
  version, then exit 0, so a first install is distinguishable from a process
  that started, read nothing, and left. (#228)
- **`billing_status`.** One read-only passthrough of `comfy cloud status`:
  remaining credits, plan, and how many jobs can run at once, once the
  engine has the verb. It does not spend and it does not prompt.
  **Corrected 2026-11-17:** `comfy cloud status` shipped in comfy-cli 1.17.0
  (2026-08-22), so the `unsupported: true` degrade described here is the rare
  case, not the common one, and the message now names 1.17.0 as the floor.
  (#250)
- **`preview_media`.** Wraps `comfy preview` and returns comfy-cli's metadata
  plus an optional bounded inline PNG — an image thumbnail, a video contact
  sheet, or an audio waveform — so an agent can look at video and audio that
  `fetch_outputs` can download but cannot show through the MCP image path.
  (#256, thanks @wgu9)
- **`is_api_node` on node rows, and `exclude_api` on `nodes(action="search")`.**
  comfy-cli tags each `nodes search` / `nodes ls` row with `is_api_node`. The
  field is documented on `nodes`, and `exclude_api=True` drops the paid rows
  when the caller asked for free, local generation. The default is `False`,
  so an existing caller sees the same rows plus the flag. A comfy-cli too old
  to send the flag is left unfiltered: a node that cannot be classified is
  shown. (#235)
- **`object_info_path` on `nodes` and `validate_workflow`.** Optional saved
  `object_info` catalog, forwarded as comfy-cli's `--input`, for installs
  whose live catalog exceeds the engine's response ceiling. Live discovery
  stays the default. (#246, thanks @wgu9)
- **PyPI project URLs.** `[project.urls]` now carries Homepage, Repository,
  Documentation, and Issues. Through 0.10.0 the published metadata had
  `project_urls: null` and a blank Home-page, so the PyPI sidebar linked
  nowhere. (#227)
- **MCP Registry listing, published with the GitHub Release.** `server.json`
  names `io.github.Comfy-Org/comfy-mcp` and points at the PyPI package over
  stdio. `publish.yml` publishes that listing after the PyPI upload, once the
  registry can see this exact version. Cutting the 0.11.0 GitHub Release is
  what sends it; this changelog entry does not. (#232)

### Changed

Check these before upgrading. The floor is unchanged; the verbs below are not.

- **`job(action="watch")` refuses a comfy-cli it can identify as older than
  1.16.0.** On those builds the watch attached as a new session, heard no
  execution events, and after its timeout returned a payload that looked like
  a job that never started. It now fails immediately, says to upgrade with
  `pip install -U comfy-cli`, and points at `job(action="wait")`, which is
  unaffected. Timeouts that still happen report
  how many events arrived, and attach a `jobs status` reading when that count
  is zero. Other tools keep working on 1.14.x and 1.15.x. (#241)
- **`launch_comfyui` and `restart_comfyui` refuse a configured remote.** With
  `COMFYUI_URL` or `COMFYUI_HOST` set, both used to act on the local server
  and report success. `launch_comfyui` now starts nothing and returns a
  structured refusal (`launched: false`). `restart_comfyui` names the remote
  it did not touch and says to restart that one on its own machine. (#274,
  #275)
- **`stop_comfyui` says a configured remote was not checked.** `comfy stop`
  only knows about background launches on this machine, so a remote used to
  come back as "No ComfyUI is running in the background". The same answer now
  says the configured remote was not inspected and may still be up. (#276)
- **A declined consent prompt no longer says "the user declined".** Some
  clients answer `decline` themselves when they cannot show a prompt. The
  error now says the prompt was declined and that a client may have done so
  on its own. The gates still fail closed, and what they allow is unchanged.
  (#236)
- **Download results spell the handle `download_id`.** Arguments already did.
  comfy-cli's own `id` stays beside the new key, so a caller reading `id`
  keeps working. (#234)
- **The template gallery cache is warmed at startup.** A missing or corrupt
  `~/.cache/comfy-cli/gallery/index.json` used to be fetched inside the first
  `search_templates` call. That fetch now runs once on a background thread at
  process start. (#243)

### Fixed

- **The MCP handshake reports this package's version.** `initialize` was
  answering `serverInfo.version: ""` because the SDK does not invent one. It
  now reports the installed distribution version, falling back to the
  `__version__` literal when there is no distribution metadata. (#230)
- **comfy-cli JSON that contains U+2028 parses.** `_last_json_object` split
  stdout with `str.splitlines()`, which also breaks on Unicode line
  separators. A one-line envelope whose string value held U+2028 (the MiniMax
  H3 image-to-video template prompt) was cut in two, and the tool raised
  "comfy-cli returned no JSON". Captured stdout now splits on `\n`, `\r\n`,
  and a bare `\r` only. (#307, fixes #296)
- **Inline output previews resolve inside the project directory.** With
  `COMFY_PROJECT` set and a relative `out_dir`, `fetch_outputs(inline_images=True)`
  wrote the files into the project and then looked for them relative to the
  MCP process directory, so it could return a stale image or omit one it had
  just downloaded. The preview directory is resolved against the download
  child's project directory. (#294, thanks @allenflux)
- **`generate_image(wait=True)` returns the `prompt_id` when the wait
  expires.** The job kept running with no handle in the error. The bounded
  wait now comes back with the id either way: finished outputs, or still
  running. (#238)
- **`download(action="cancel")` says whether the transfer actually stopped.**
  The reply used to be the same `status: "completed"` row a finished download
  returns. It now carries `cancelled`, comfy-cli's `changed`, and a one-line
  `note` for the case where the call was too late. (#237)
- **`nodes(action="path")` falls back to `--loose` when the engine's default
  walk is not type-constrained.** On those builds an exact path search
  returned nodes that do not accept the requested socket, with nothing in the
  payload saying so. The fallback is the query that engine answers correctly.
  (#239)
- **Launch and restart report the pid that holds the port.** comfy-cli records
  the detached `comfy launch` wrapper, and killing that pid left `python
  main.py` running. The reported pid is the process bound to the port; the
  wrapper pid stays beside it, labelled. (#233)
- **Racing first calls share one `comfy --version` probe.** The version guard
  memoized only after the probe finished, so several tools arriving during
  that first cold start each spawned their own. They now wait on the in-flight
  probe. (#240)

### Docs

- **Install comfy-cli next to comfy-mcp.** The wheel still does not depend on
  comfy-cli — the binary that matters is the one on `PATH` — and the README
  quickstart now installs both in one command,
  `pip install comfy-mcp "comfy-cli>=1.14.0"`, and says why a bare
  `pip install comfy-mcp` then fails on every tool call. (#229)
- **Hand-written workflow nodes get a plain-language `_meta.title`.** Agent
  instructions say to title every node, pre-flight the graph with
  `validate_workflow`, and prefer a template when one fits. (#287)
- **`AGENTS.md` reference tables moved under `docs/agents/`.** The module
  layout and the test-fixture catalogue moved verbatim so the root file stays
  inside its line ceiling. The architecture rules stay in `AGENTS.md`. (#298)
- **Vulnerability reports go to support@comfy.org.** GitHub private
  vulnerability reporting is not enabled here, so `SECURITY.md` no longer
  offers that form. The issue chooser's security contact link opens the same
  policy. (#308, fixes #295)
- **ComfyUI Desktop and the Windows portable package.** The README only
  described a comfy-cli workspace on `127.0.0.1:8188`. It now says how to
  point this server at Desktop — the app defaults to port 8000, so set
  `COMFY_LOCAL_URL` — and at `ComfyUI_windows_portable`. A comfy-cli
  background server still outranks 8188. `restart_comfyui` asks before
  killing an untracked listener on a taken port, which can be Desktop's
  server or the portable one. `comfy set-default` on the portable tree makes
  that tree the workspace for launch and node installs too, and those use
  the Python comfy-cli resolves rather than `python_embeded`. A plain file
  URL still downloads into the workspace `models` directory; a typed CivitAI
  or Hugging Face download on comfy-cli 1.25 or newer can follow the running
  server's model folder. (#309, fixes #258)

### Internal

CI and dependency bumps, folded together: shared-workflow SHA updates (#231,
#244, #249, #253, #260, #262, #263, #264, #266, #268, #269, #270, #271, #277,
#280, #282, #283, #289, #290), adoption of the public-repo-hygiene check and
its ECMA-48 allowlist (#254, #261), re-pinning `agents-md-integrity` so `uses:`
and `workflows_ref` name one commit (#279), GitHub Actions and TruffleHog
updates (#265, #288, #306), and the ruff dev extra widened to `>=0.16,<0.18`
(#292). Tests: the packaged version files are pinned to agree at PR time
(#226), and the blocking-child stub lives in one shared fixture (#242).

## 0.10.0

`search_templates` rows can now tell a paid template from a free one.

### Added

- **An `api` boolean on every `search_templates` row.** The gallery's `API` tag
  — the one meaning "this template runs the model on a hosted partner API and
  spends your credits" — was dropped on the way out. Two templates can carry
  the same title and differ only by that tag (`api_minimax_h3_t2v` vs
  `video_minimax_h3_t2v`), so an agent reading the results could not tell them
  apart, and would recommend the paid one while saying no free version existed.
  Each row now carries a plain `api: true`/`false`, derived with the exact tag
  test `exclude_api` already used and factored into one shared helper so the
  flag and the filter cannot drift apart. The raw `tags` list stays out of the
  rows, so the listing is as compact as before. This is additive — a caller
  ignoring the field sees no change — but it is a response-shape change, hence
  the minor bump.

### Documentation

- The tokenized matching semantics that `nodes` and `search_models` inherit
  from comfy-cli are now documented, so a caller knows how a multi-word query
  is matched instead of inferring it from results.
- The comfy-cli floor's rationale records that its cheap-to-raise precedent
  expired once this server began publishing to PyPI: the guard refuses up front
  in `_run_comfy` rather than degrading per verb, so a raise is a breaking
  change for anyone below the new floor. The floor itself stays at 1.14.0 —
  comfy-cli 1.15.0 and 1.16.0 both shipped fixes to verbs called here without
  warranting a move.

### Known issues from 0.9.0 — two now fixed upstream

comfy-cli 1.16.0 resolves two of the three upstream defects 0.9.0 shipped with.
Upgrade the engine (`pip install --upgrade comfy-cli`) to pick them up: this
server needs no change, and its floor is deliberately unmoved, so an install
below 1.16.0 keeps working with the old behaviour rather than being refused.

- **Progress streaming works.** `comfy jobs watch` delivered a single envelope
  at the end claiming no nodes had run, because it connected under a fresh
  client id and a local ComfyUI addresses execution events only to the session
  that submitted the prompt. It now attaches as the submitter and streams live
  progress.
- **`nodes(action="path")` respects `from_type` and `max_depth`**, and claims
  `"exact": true` only when the search actually finished. It previously
  returned identical rows for unrelated source types while reporting the answer
  as exact.
- **Still open:** the slot mis-pairing originating in `comfy workflow slots`.
  This server continues to detect and refuse it, but cannot repair the pairing.

## 0.9.0

Seven P1 defects found by two independent QA passes (Claude Code and Codex CLI).
Both clients hitting the same failures is what established them as server-side
rather than client quirks.

### Fixed

- **`generate_image` was dead.** It shelled out to `comfy run-template default`,
  but `default` had left the gallery, so every call failed with
  `template_not_found`. Reproduced on a fresh install with the cache refreshed,
  on macOS/MPS and Linux/CUDA alike. The on-ramp now runs
  `image_z_image_turbo`, and a template that goes missing in future yields an
  error naming templates that exist rather than a dead-end hint.
- **`search_templates` answered the wrong rows.** `query` was a raw substring
  test, wrong in both directions: `MiniMax Text to Video` returned nothing while
  `MiniMax H3: Text to Video` existed, and the mid-word fragment `ext to imag`
  matched 91 rows. It now runs a word-anchored phrase pass, falling back to
  all-words only when the phrase matches nothing.
- **Consent gates blamed the user for refusals nobody made.** Every non-accept
  answer collapsed into "the user declined", including clients that resolve the
  request without ever showing a prompt. Only an actual decline says so now.
  Gates still fail closed.
- **`discover` could not be called at its own default.** It returned every
  schema body — ~63 KB, ~109 KB once a client pretty-prints it — over a typical
  25,000-token cap, so the call was rejected outright.
- **Mis-paired workflow slots were relayed as fact.** On dynamic-combo partner
  templates, `list_workflow_slots` reported an `INT` slot holding a model title.
  `set_workflow_slot` would have written into the wrong field while reporting
  success, with `validate_workflow` still reporting valid.
- **`update_comfyui` leaked a traceback on a detached HEAD** — a normal state for
  a version-pinned install — instead of git's own "you are not currently on a
  branch".
- **Emitted partner workflows carried no cost provenance.** The file is the
  thing handed to `run_workflow`, where billing happens, often by someone who
  never saw the tool response that said it would bill.

### Added

- **`COMFY_MCP_ASSUME_CONSENT`** — pre-authorize specific confirmation gates from
  the server's environment, for clients that cannot display a prompt. Set by
  whoever configures the server, in a file the model cannot edit; an agent
  cannot grant itself permission. Spending is excluded by construction: no
  value, including `all`, reaches the credit gates. See the README.

### Changed — check before upgrading

- `discover()` now returns a `schema_index` of names instead of every schema
  body. Pass `command="<name>"` for one body, or `schemas_only=False` for the
  full surface.
- `generate_image` runs a different template, and `checkpoint=` is refused on
  graphs that load weights through split UNET/CLIP/VAE loaders — which is now
  the gallery norm — rather than failing mid-run.
- `search_templates` may return `match: "all-words"`, flagging a result widened
  beyond the phrase that was typed.

### Known issues — upstream in comfy-cli, not this server

- **Progress streaming delivers nothing.** `job(action="watch")` relays what the
  engine sends, and `comfy jobs watch` emits a single envelope at the end even
  for a job whose ComfyUI log shows a live progress bar. Poll
  `job(action="status")` meanwhile. Docstrings no longer promise otherwise.
- **`nodes(action="path")` ignores `from_type` and `max_depth`** while labelling
  its result `"exact": true`.
- The slot mis-pairing above originates in `comfy workflow slots`; this release
  detects and refuses it but cannot repair the pairing.
