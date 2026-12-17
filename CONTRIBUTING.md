# Contributing to comfy-mcp

Thanks for your interest in improving `comfy-mcp`! This is a small,
standalone [MCP](https://modelcontextprotocol.io) server that lets AI agents
drive a user's **local** ComfyUI by shelling out to
[`comfy-cli`](https://github.com/Comfy-Org/comfy-cli).

By participating in this project you agree to abide by our
[Code of Conduct](CODE_OF_CONDUCT.md).

## Response times

We review issues and pull requests on a best-effort basis and do not commit to a
response-time SLA.

## The one architecture rule — thin wrapper only

Before you write any code, read [`AGENTS.md`](AGENTS.md). The core rule:

**Every tool is a passthrough to the `comfy` binary.** There is exactly one way
to reach comfy-cli — the `_run_comfy(*args)` helper in
`src/comfy_mcp/server.py`, which shells out to
`comfy --json --where local <args>`, parses comfy-cli's versioned `envelope/1`
result, and returns its `data`. Do not bypass it.

This means:

- **No HTTP client.** This server never talks to ComfyUI (or anything else) over
  HTTP directly — comfy-cli owns all I/O with ComfyUI.
- **New functionality belongs in comfy-cli.** If a feature can't be expressed as
  a `comfy` subcommand, the fix is a comfy-cli change, not a workaround here.
- **No code from the cloud MCP.** Don't copy code, patterns, or dependencies
  from the Comfy Cloud MCP — this repo is local-only and single-process.

A PR that breaks any of these guardrails will be asked to change. See
[`AGENTS.md`](AGENTS.md) for the full rationale.

## Dev setup

Python ≥ 3.10. Everything runs through pip + setuptools.

```bash
pip install -e '.[dev]'    # install with dev extras (pytest, ruff)
```

## Run the checks

CI (`.github/workflows/ci.yml`) runs these three on Python 3.10 and 3.14 for
every PR. Get them green locally before pushing:

```bash
pytest                     # run the tests
ruff check .               # lint
ruff format --check .      # format check (run `ruff format .` to fix)
```

The tests mock comfy-cli — they never require a real ComfyUI or the `comfy`
binary, so `pytest` runs anywhere. There is also an opt-in end-to-end smoke test
(`./scripts/smoke.sh`) that drives the real tools against a running local
ComfyUI; it **skips** cleanly when ComfyUI or the `comfy` binary is absent.

## Adding or changing a tool

- Every tool is a thin `_run_comfy(...)` call — keep it that way.
- Add or update the tool's test in the same PR (`tests/` mirrors the tool
  groups: `test_wrapper.py`, `test_parser.py`, `test_discovery.py`,
  `test_templates.py`, …).
- Keep [`README.md`](README.md) and [`AGENTS.md`](AGENTS.md) in sync when you
  change the tool set, the architecture rule, or the toolchain.

## Opening a pull request

1. Fork and branch off `main`.
2. Make your change, with tests, and get the three checks above green.
3. Open a PR and fill in [the template](.github/PULL_REQUEST_TEMPLATE.md).

Two more things run against your work without you asking for them: a
[TruffleHog scan](.github/workflows/secret-scanning.yml) of the pushed range,
and GitHub push protection, which rejects a push carrying a recognized provider
credential to this repository outright. If a push is rejected that way, rotate
the credential and rewrite it out of your commits rather than bypassing the block —
see [`SECURITY.md`](SECURITY.md#automated-security-tooling).

### How a pull request from a fork is reviewed

A PR from a fork is reviewed by CodeRabbit and a maintainer reading the diff.
That is the whole review path for external PRs, and it is how every fork PR
merged so far has landed.

The multi-model panel behind the `cursor-review` label does not run on a fork
PR. Its Gate job succeeds and every panel job skips, so the label alone does
not mean a panel review happened. The skip is deliberate: a fork run gets no
repository secrets and a read-only token, and running the panel with secrets
over fork code would hand those secrets to unreviewed code. Nothing you change
in your PR will make it run.

Before a fork PR can merge, up to three things have to happen:

- **CI approval, until your first contribution is merged.** This repository
  uses GitHub's "first-time contributors" approval policy: until you have had a
  commit merged here (through your own PR or someone else's), GitHub holds your
  workflow runs until a maintainer approves them, and asks again after each
  push. If your checks show as waiting for approval, nothing is wrong with your
  change; it needs a maintainer click. Once you have a merged commit, runs you
  trigger start on their own, so a failing check is a real failure to read, not
  a wait. GitHub checks the user who triggered the run as well as the PR
  author, so a push to your PR by a first-time contributor can still wait.
- **CLA.** Sign the CLA when the `cla-assistant` check asks you to. It is a
  required check, and nobody can bypass it for you.
- **Rebase.** If `main` moved and your branch conflicts, rebase it yourself. A
  maintainer cannot do it without force-pushing your branch.

## Reporting bugs and requesting features

Use the [issue templates](.github/ISSUE_TEMPLATE/) — a bug report or a feature
request. For anything security-sensitive, follow [`SECURITY.md`](SECURITY.md)
instead of opening a public issue.
