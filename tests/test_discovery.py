"""Mocked tests for the discovery tools (nodes / search_models).

These assert the exact ``comfy`` argv each tool composes (the thin-passthrough
contract) against a stubbed ``subprocess.run`` — except ``workflow_deps``, whose
300s child rides the cancellable async runner and is stubbed at
``asyncio.create_subprocess_exec`` instead — plus one error-envelope path
(local server not running) that must surface as ``ComfyCliError``.
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import threading
from pathlib import Path

import pytest
from conftest import envelope

from comfy_mcp import argv, server

_SERVER_SRC = Path(__file__).resolve().parents[1] / "src" / "comfy_mcp" / "server.py"


def test_nodes_search_argv(patched_run):
    calls = patched_run(envelope(data=[{"name": "KSampler"}]))
    assert server.nodes(action="search", query="sampler") == [{"name": "KSampler"}]
    # global flags first, then the subcommand + query verbatim
    assert calls[0]["cmd"] == [
        server.COMFY_BIN,
        "--json",
        "--where",
        "local",
        "nodes",
        "search",
        "sampler",
    ]


def test_nodes_search_is_the_default_action(patched_run):
    """``action`` defaults to ``"search"`` — a bare ``query`` call still works."""
    calls = patched_run(envelope(data=[]))
    server.nodes(query="sampler")
    assert calls[0]["cmd"][4:] == ["nodes", "search", "sampler"]


# `nodes`' leading-dash + NUL rejection is covered for the whole family by
# `test_nodes_reject_option_like_positionals` and
# `test_nodes_reject_embedded_nul` below (landed on main in #86, regrouped in
# the tool-consolidation series).


def test_nodes_get_argv(patched_run):
    calls = patched_run(envelope(data={"name": "KSampler", "inputs": {}}))
    assert server.nodes(action="get", name="KSampler") == {
        "name": "KSampler",
        "inputs": {},
    }
    assert calls[0]["cmd"][4:] == ["nodes", "show", "KSampler"]


def test_nodes_list_no_filters_bare_ls(patched_run):
    calls = patched_run(envelope(data=[{"name": "KSampler"}]))
    assert server.nodes(action="list") == [{"name": "KSampler"}]
    # no filters -> a bare `nodes ls`, no stray flags
    assert calls[0]["cmd"][4:] == ["nodes", "ls"]


def test_nodes_list_all_filters_in_order(patched_run):
    calls = patched_run(envelope(data=[]))
    server.nodes(
        action="list",
        produces="IMAGE",
        accepts="MODEL",
        category="loaders",
        pack="was-suite",
        label="Load",
    )
    assert calls[0]["cmd"][4:] == [
        "nodes",
        "ls",
        "--produces",
        "IMAGE",
        "--accepts",
        "MODEL",
        "--category",
        "loaders",
        "--pack",
        "was-suite",
        "--label",
        "Load",
    ]


def test_nodes_list_omits_empty_filters(patched_run):
    calls = patched_run(envelope(data=[]))
    server.nodes(action="list", produces="IMAGE", category="sampling")
    # only the two non-empty filters are passed, in declared order
    assert calls[0]["cmd"][4:] == [
        "nodes",
        "ls",
        "--produces",
        "IMAGE",
        "--category",
        "sampling",
    ]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"produces": "--help"},
        {"accepts": "-x"},
        {"category": "--pack"},
        {"pack": "-p"},
        {"label": "--label"},
    ],
    ids=lambda kw: next(iter(kw)),
)
def test_nodes_list_rejects_leading_dash_filter_values(patched_run, kwargs):
    """A filter value starting with '-' is rejected before it reaches comfy-cli argv."""
    calls = patched_run(envelope(data=[]))
    with pytest.raises(server.ComfyCliError, match="leading '-'"):
        server.nodes(action="list", **kwargs)
    # refused before the spawn, not after
    assert calls == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"produces": "a\0"},
        {"accepts": "a\0"},
        {"category": "a\0"},
        {"pack": "a\0"},
        {"label": "a\0"},
    ],
    ids=lambda kw: next(iter(kw)),
)
def test_nodes_list_rejects_embedded_nul_filter_values(patched_run, kwargs):
    """A NUL surfaces as ComfyCliError, not subprocess's bare ValueError."""
    calls = patched_run(envelope(data=[]))
    with pytest.raises(server.ComfyCliError, match="embedded NUL"):
        server.nodes(action="list", **kwargs)
    assert calls == []


def test_nodes_list_still_passes_a_normal_filter_value(patched_run):
    """The guards are value-shape only — an ordinary filter still reaches argv."""
    calls = patched_run(envelope(data=[]))
    server.nodes(action="list", produces="IMAGE")
    assert calls[0]["cmd"][4:] == ["nodes", "ls", "--produces", "IMAGE"]


def test_nodes_upstream_without_limit(patched_run):
    calls = patched_run(envelope(data=[{"name": "CheckpointLoaderSimple"}]))
    assert server.nodes(action="upstream", name="KSampler") == [
        {"name": "CheckpointLoaderSimple"}
    ]
    assert calls[0]["cmd"][4:] == ["nodes", "upstream", "KSampler"]


def test_nodes_upstream_with_limit(patched_run):
    calls = patched_run(envelope(data=[]))
    server.nodes(action="upstream", name="KSampler", limit=5)
    assert calls[0]["cmd"][4:] == ["nodes", "upstream", "KSampler", "--limit", "5"]


def test_nodes_downstream_without_limit(patched_run):
    calls = patched_run(envelope(data=[{"name": "VAEDecode"}]))
    assert server.nodes(action="downstream", name="KSampler") == [{"name": "VAEDecode"}]
    assert calls[0]["cmd"][4:] == ["nodes", "downstream", "KSampler"]


def test_nodes_downstream_with_limit(patched_run):
    calls = patched_run(envelope(data=[]))
    server.nodes(action="downstream", name="KSampler", limit=3)
    assert calls[0]["cmd"][4:] == ["nodes", "downstream", "KSampler", "--limit", "3"]


def test_nodes_path_defaults(patched_run):
    calls = patched_run(envelope(data=_TYPED_MODEL_TO_IMAGE))
    server.nodes(action="path", from_type="MODEL", to_type="IMAGE")
    # concrete int defaults are always passed, so the argv is deterministic
    assert calls[0]["cmd"][4:] == [
        "nodes",
        "path",
        "MODEL",
        "IMAGE",
        "--max-depth",
        "6",
        "--max-paths",
        "10",
    ]


def test_nodes_path_overrides(patched_run):
    calls = patched_run(envelope(data=_TYPED_MODEL_TO_IMAGE))
    server.nodes(
        action="path", from_type="LATENT", to_type="IMAGE", max_depth=3, max_paths=2
    )
    assert calls[0]["cmd"][4:] == [
        "nodes",
        "path",
        "LATENT",
        "IMAGE",
        "--max-depth",
        "3",
        "--max-paths",
        "2",
    ]


# The canonical MODEL -> IMAGE answer as a POST-fix comfy-cli (>= 1.16.0)
# returns it: `KSampler -> VAEDecode`, every step naming the socket type it
# traversed. `mode` is the marker `_nodes_path_is_type_constrained` reads —
# comfy-cli added it in the same commit that made its `--exact` walker
# type-constrained, so its presence is what says the default answer is sound.
_TYPED_MODEL_TO_IMAGE = {
    "from": "MODEL",
    "to": "IMAGE",
    "mode": "exact",
    "exact": True,
    "truncated": False,
    "truncated_by": None,
    "depth_limited": False,
    "collapsed": False,
    "not_searched": False,
    "not_searched_reason": None,
    "max_depth": 6,
    "max_paths": 10,
    "count": 1,
    "paths": [
        {
            "from": "MODEL",
            "to": "IMAGE",
            "steps": [
                {"node": "KSampler", "from_type": "MODEL", "to_type": "LATENT"},
                {"node": "VAEDecode", "from_type": "LATENT", "to_type": "IMAGE"},
            ],
            "support": [{"type": "VAE", "node": "CheckpointLoaderSimple"}],
        }
    ],
}

# The SAME query on a PRE-fix comfy-cli (1.13.x-1.15.x, all inside this
# server's supported floor), reproduced from comfy-cli's own
# `nodes_path_object_info` fixture run against its pre-#695 walker. Every
# symptom the ticket reports is here and none of them is visible in the
# payload's SHAPE: a node that takes no MODEL link, a blank `from_type`, and
# no `KSampler -> VAEDecode`. No `mode` key — that is the only tell.
_PRE_FIX_MODEL_TO_IMAGE = {
    "from": "MODEL",
    "to": "IMAGE",
    "exact": True,
    "max_depth": 6,
    "max_paths": 10,
    "count": 1,
    "paths": [
        {
            "from": "MODEL",
            "to": "IMAGE",
            "steps": [
                {"node": "ByteDanceImageNode", "from_type": "", "to_type": "IMAGE"}
            ],
        }
    ],
}


def test_nodes_path_asks_the_engines_default_mode_first(patched_run):
    """A type-constrained engine is asked ONCE, in its own `--exact` default.

    The fallback is for the engines that need it, not a tax on the ones that
    do not: `--exact` on comfy-cli >= 1.16.0 is `--loose` PLUS a satisfiability
    filter, and it is the only mode that reports `support` and can claim
    `exact: true`. Re-asking in `--loose` there would drop both.
    """
    calls = patched_run(envelope(data=_TYPED_MODEL_TO_IMAGE))
    data = server.nodes(action="path", from_type="MODEL", to_type="IMAGE")
    assert len(calls) == 1, [c["cmd"] for c in calls]
    assert "--loose" not in calls[0]["cmd"]
    assert "--exact" not in calls[0]["cmd"]
    assert data == _TYPED_MODEL_TO_IMAGE


def test_nodes_path_refuses_a_pre_fix_engines_default_answer(patched_run):
    """A pre-1.16.0 payload is re-asked in `--loose` and never relayed.

    The regression this ticket is about. comfy-cli's pre-#695 `exact_paths`
    admitted any node whose REQUIRED link inputs were satisfied — vacuously
    true of a node with no link inputs — so it answered MODEL -> IMAGE with
    widget-only generators that never consume MODEL, blanked their step's
    `from_type`, and burned `max_paths` on them before the real route was
    reached. Structurally valid, semantically wrong, and unspottable by the
    caller, which is why the wrapper has to catch it rather than pass it on.
    """
    calls = patched_run(envelope(data=_PRE_FIX_MODEL_TO_IMAGE))
    server.nodes(action="path", from_type="MODEL", to_type="IMAGE")
    assert len(calls) == 2, [c["cmd"] for c in calls]
    assert "--loose" not in calls[0]["cmd"]
    assert calls[1]["cmd"][4:] == [
        "nodes",
        "path",
        "MODEL",
        "IMAGE",
        "--max-depth",
        "6",
        "--max-paths",
        "10",
        "--loose",
    ]


def _fake_monotonic(monkeypatch, *ticks: float) -> None:
    """Pin `time.monotonic` to `ticks`, holding the last one once exhausted.

    Only the elapsed-time arithmetic between the two `nodes path` spawns is
    under test, and both spawns are stubbed, so a fake clock is exact where a
    real `sleep` would be slow and flaky. The last tick REPEATS rather than
    raising: nothing else in this call path is supposed to read the clock, but a
    test that pins behavior should not also break if something starts to.
    """
    remaining = list(ticks)

    def fake() -> float:
        return remaining.pop(0) if len(remaining) > 1 else remaining[0]

    monkeypatch.setattr(server.time, "monotonic", fake)


def _no_such_loose_option() -> Exception:
    """Click's `NoSuchOption` for `--loose`, in the shape `_run_comfy` raises it.

    `_is_missing_option_error` requires more than the phrase: `no_envelope`
    (nothing was dispatched, so no `envelope/1` was printed) and Click's exit 2.
    Building the real thing keeps these tests honest about what the degrade
    actually keys on.
    """
    return server.ComfyCliError(
        "comfy-cli returned no JSON (exit 2). stderr: "
        "Usage: comfy nodes path [OPTIONS] FROM_TYPE TO_TYPE\n"
        "Error: No such option: --loose | stdout: <empty>",
        no_envelope=True,
        returncode=2,
    )


def test_nodes_path_fallback_relays_the_canonical_model_to_image_route(patched_run):
    """The route an agent reads back after the fallback fires.

    Pins the ticket's acceptance on the wrapper half: `KSampler -> VAEDecode`
    is present, every step names the socket type it traversed rather than an
    empty string, and the path is longer than one hop. WHICH nodes the engine
    picks is the ENGINE's answer — proven live against a real catalog by the
    gated e2e pin in `tests/e2e/test_smoke.py`, and against comfy-cli's own
    `nodes_path_object_info` fixture in comfy-cli's suite; a mocked test cannot
    and must not assert it.
    """
    loose = {
        "from": "MODEL",
        "to": "IMAGE",
        "exact": False,
        "max_depth": 6,
        "max_paths": 10,
        "count": 1,
        "paths": [
            {
                "from": "MODEL",
                "to": "IMAGE",
                "steps": [
                    {"node": "KSampler", "from_type": "MODEL", "to_type": "LATENT"},
                    {"node": "VAEDecode", "from_type": "LATENT", "to_type": "IMAGE"},
                ],
            }
        ],
    }
    calls = patched_run(
        replies=[
            envelope(data=_PRE_FIX_MODEL_TO_IMAGE),
            envelope(data=loose),
        ]
    )
    data = server.nodes(action="path", from_type="MODEL", to_type="IMAGE")
    assert [c["cmd"][-1] for c in calls] == ["10", "--loose"]
    assert data == loose
    steps = data["paths"][0]["steps"]
    assert [s["node"] for s in steps] == ["KSampler", "VAEDecode"]
    assert all(s["from_type"] for s in steps), steps
    assert len(steps) > 1


def test_nodes_path_relays_an_empty_result_rather_than_inventing_one(patched_run):
    """No route -> the engine's own empty answer, not a consolation payload.

    On a pre-fix engine the routeless IMAGE -> MODEL came back as a bare
    `CheckpointLoaderSimple` — a node that consumes nothing, dressed as a
    one-step path. The `--loose` re-ask returns `count: 0` and no paths, and
    the wrapper hands that straight back: an explicit "no such route" is the
    answer, and synthesizing anything friendlier here would be the
    derive-it-locally breach the architecture rule forbids.

    The pre-fix half, so the re-ask is asserted rather than assumed: `empty`
    carries no `mode`, `patched_run` replays one canned envelope for every call,
    and without the call-count assertion the equality below would hold whichever
    call answered. The modern-engine half is the test underneath.
    """
    empty = {"from": "IMAGE", "to": "MODEL", "count": 0, "paths": []}
    calls = patched_run(envelope(data=empty))
    assert server.nodes(action="path", from_type="IMAGE", to_type="MODEL") == empty
    assert len(calls) == 2, [c["cmd"] for c in calls]
    assert "--loose" in calls[1]["cmd"]


def test_nodes_path_trusts_a_modern_engines_no_route_answer(patched_run):
    """A type-constrained engine's empty answer is FINAL — no second opinion.

    `exact: true` on an empty result is the one thing `--loose` cannot say: it
    is a proof that no route exists, not merely that none was found. Re-asking
    would spend a second full `object_info` traversal to replace that proof with
    a weaker claim. The marker (`mode`) is what separates this from the pre-fix
    empty payload above, which is byte-for-byte plausible and is not trusted.
    """
    empty = {
        "from": "IMAGE",
        "to": "MODEL",
        "mode": "exact",
        "exact": True,
        "count": 0,
        "paths": [],
    }
    calls = patched_run(envelope(data=empty))
    assert server.nodes(action="path", from_type="IMAGE", to_type="MODEL") == empty
    assert len(calls) == 1, [c["cmd"] for c in calls]
    assert "--loose" not in calls[0]["cmd"]


def test_nodes_path_retry_gets_what_is_left_of_the_shared_budget(
    monkeypatch, patched_run
):
    """The pair shares one 60s budget; the re-ask does not get a fresh one.

    Two 60s calls would put the worst case at ~120s — the whole request budget a
    typical MCP client allows — and `nodes` is sync on the shared thread pool,
    where the client's cancellation never reaches the worker, so the second
    child would keep running after the caller gave up.
    """
    _fake_monotonic(monkeypatch, 1000.0, 1041.0)
    calls = patched_run(
        replies=[
            envelope(data=_PRE_FIX_MODEL_TO_IMAGE),
            envelope(data=_PRE_FIX_MODEL_TO_IMAGE),
        ]
    )
    server.nodes(action="path", from_type="MODEL", to_type="IMAGE")
    assert calls[0]["timeout"] == pytest.approx(60.0)
    assert calls[1]["timeout"] == pytest.approx(19.0)


def test_nodes_path_retry_budget_never_falls_below_its_floor(monkeypatch, patched_run):
    """A first call that ate the budget still leaves the re-ask a real attempt.

    The re-ask is the call whose answer is returned; letting the remainder reach
    zero would turn the sound query into an instant synthetic timeout on behalf
    of a payload the wrapper is about to throw away.
    """
    _fake_monotonic(monkeypatch, 1000.0, 1059.5)
    calls = patched_run(
        replies=[
            envelope(data=_PRE_FIX_MODEL_TO_IMAGE),
            envelope(data=_PRE_FIX_MODEL_TO_IMAGE),
        ]
    )
    server.nodes(action="path", from_type="MODEL", to_type="IMAGE")
    assert calls[1]["timeout"] == pytest.approx(15.0)


def test_nodes_path_degrades_when_the_engine_has_no_loose_flag(patched_run):
    """An engine with the verb and no `--loose` gets its own answer back.

    No RELEASE produces this shape — the verb, the mode flags and `envelope/1`
    are one comfy-cli commit — but a source build or a fork can, and the module
    covers the option-shaped half of a gap alongside the verb-shaped half
    everywhere else (`--registry`, `--background`, `--host`/`--port`). There is
    no sounder answer to be had on such an engine, so the choice is this file's
    pre-change behavior or no answer at all.
    """
    calls = patched_run(
        replies=[
            envelope(data=_PRE_FIX_MODEL_TO_IMAGE),
            _no_such_loose_option(),
        ]
    )
    data = server.nodes(action="path", from_type="MODEL", to_type="IMAGE")
    assert data == _PRE_FIX_MODEL_TO_IMAGE
    assert [c["cmd"][-1] for c in calls] == ["10", "--loose"]


def test_nodes_path_reraises_a_retry_failure_that_is_not_a_missing_flag(patched_run):
    """A timeout on the re-ask propagates — the discarded payload stays discarded.

    The engine HAS a sound mode here and simply did not answer. Relaying the
    first payload would hand back the pre-fix engine's plausible-looking wrong
    route with nothing in it to say so, which is the exact failure this fallback
    exists to prevent; an honest error is the better answer.
    """
    patched_run(
        replies=[
            envelope(data=_PRE_FIX_MODEL_TO_IMAGE),
            server.ComfyCliError(
                "`comfy nodes path` timed out after 19s", no_envelope=True
            ),
        ]
    )
    with pytest.raises(server.ComfyCliError, match="timed out"):
        server.nodes(action="path", from_type="MODEL", to_type="IMAGE")


def test_nodes_path_degrade_ignores_a_phrase_the_caller_supplied(patched_run):
    """A caller who types the parser's wording gets the raw error, not a degrade.

    `_phrase_is_only_the_caller_s`, the same guard `node_dependencies` puts on
    `--registry`: with the phrase subtracted nothing of comfy-cli's own is left
    saying the option is missing, so the engine never said it and the first
    payload must not be substituted for the failure.
    """
    patched_run(
        replies=[
            envelope(data=_PRE_FIX_MODEL_TO_IMAGE),
            _no_such_loose_option(),
        ]
    )
    with pytest.raises(server.ComfyCliError, match="No such option"):
        server.nodes(
            action="path", from_type="MODEL", to_type="No such option: --loose"
        )


def test_nodes_path_degrade_subtracts_object_info_path(patched_run):
    """A catalog path cannot forge the missing-``--loose`` fallback."""
    catalog = "catalog No such option: --loose.json"
    echoed = server.ComfyCliError(
        f"invalid value for --input: {catalog}", no_envelope=True, returncode=2
    )
    patched_run(
        replies=[
            envelope(data=_PRE_FIX_MODEL_TO_IMAGE),
            echoed,
        ]
    )

    with pytest.raises(server.ComfyCliError, match="invalid value for --input"):
        server.nodes(
            action="path",
            from_type="MODEL",
            to_type="IMAGE",
            object_info_path=catalog,
        )


def test_nodes_path_unreadable_payload_falls_back_rather_than_trusting_it(
    patched_run,
):
    """A shape this server cannot read is treated as the OLD contract.

    The marker is read out of a dict; a list, a scalar or a null is neither a
    post-fix payload nor something to relay on faith, so it takes the same
    `--loose` re-ask. Fail toward the mode that is sound on every supported
    engine — the cost of guessing wrong that way is one extra call.
    """
    for data in ([], None, "nope", 3):
        calls = patched_run(envelope(data=data))
        server.nodes(action="path", from_type="MODEL", to_type="IMAGE")
        assert len(calls) == 2, (data, [c["cmd"] for c in calls])
        assert "--loose" in calls[1]["cmd"]


def test_nodes_types_argv(patched_run):
    calls = patched_run(envelope(data=["MODEL", "IMAGE", "LATENT"]))
    assert server.nodes(action="types") == ["MODEL", "IMAGE", "LATENT"]
    assert calls[0]["cmd"][4:] == ["nodes", "types"]


def test_nodes_categories_argv(patched_run):
    calls = patched_run(envelope(data={"loaders": {}}))
    assert server.nodes(action="categories") == {"loaders": {}}
    assert calls[0]["cmd"][4:] == ["nodes", "categories"]


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"action": "search", "query": "sampler"}, ["nodes", "search", "sampler"]),
        ({"action": "get", "name": "KSampler"}, ["nodes", "show", "KSampler"]),
        ({"action": "list"}, ["nodes", "ls"]),
        (
            {"action": "upstream", "name": "KSampler"},
            ["nodes", "upstream", "KSampler"],
        ),
        (
            {"action": "downstream", "name": "KSampler"},
            ["nodes", "downstream", "KSampler"],
        ),
        (
            {"action": "path", "from_type": "MODEL", "to_type": "IMAGE"},
            [
                "nodes",
                "path",
                "MODEL",
                "IMAGE",
                "--max-depth",
                "6",
                "--max-paths",
                "10",
            ],
        ),
        ({"action": "types"}, ["nodes", "types"]),
        ({"action": "categories"}, ["nodes", "categories"]),
    ],
    ids=(
        "search",
        "get",
        "list",
        "upstream",
        "downstream",
        "path",
        "types",
        "categories",
    ),
)
def test_every_nodes_action_forwards_object_info_path(patched_run, kwargs, expected):
    """The saved catalog is one shared option on every grouped action."""
    calls = patched_run(envelope(data={}))

    server.nodes(**kwargs, object_info_path="catalog.json")

    assert calls[0]["cmd"][4:] == [*expected, "--input", "catalog.json"]
    if kwargs["action"] == "path":
        assert calls[1]["cmd"][4:] == [
            *expected,
            "--input",
            "catalog.json",
            "--loose",
        ]


@pytest.mark.parametrize(
    ("object_info_path", "match"),
    [
        ("--catalog.json", r"object_info_path.*leading '-'"),
        ("catalog\0.json", r"object_info_path.*embedded NUL"),
        ("c" * (argv._MAX_PATH_ARG_LEN + 1), r"object_info_path.*exceeds"),
        ("/tmp/\ud800.json", r"object_info_path.*cannot be encoded"),
    ],
    ids=("option-like", "nul", "oversized", "unencodable"),
)
def test_nodes_rejects_invalid_object_info_path_before_spawn(
    patched_run, object_info_path, match
):
    calls = patched_run(envelope(data={}))

    with pytest.raises(server.ComfyCliError, match=match):
        server.nodes(
            action="search", query="sampler", object_info_path=object_info_path
        )

    assert calls == []


# --- `exclude_api` (paid partner-API nodes) --------------------------------

# The shape `comfy nodes search` actually emits: `total` counts every match,
# `count` counts the rows that survived the engine's own page cap, and each row
# carries `is_api_node` — except on an engine predating that field, which the
# `"LegacyNode"` row below stands in for.
_SEARCH_PAYLOAD = {
    "query": "minimax",
    "total": 57,
    "count": 3,
    "close_match": False,
    "rows": [
        {"name": "MinimaxHailuoNode", "is_api_node": True},
        {"name": "MinimaxLocalNode", "is_api_node": False},
        {"name": "LegacyNode"},
    ],
}


def test_nodes_search_default_is_untouched_passthrough(patched_run):
    """`exclude_api` defaults off, and off means the payload is not touched at all."""
    patched_run(envelope(data=_SEARCH_PAYLOAD))
    assert server.nodes(action="search", query="minimax") == _SEARCH_PAYLOAD


def test_nodes_search_exclude_api_drops_only_the_true_rows(patched_run):
    patched_run(envelope(data=_SEARCH_PAYLOAD))
    data = server.nodes(action="search", query="minimax", exclude_api=True)
    # The `is_api_node: true` row goes; the explicit `false` row AND the row
    # that never carried the field both stay — unknown is not paid.
    assert [row["name"] for row in data["rows"]] == ["MinimaxLocalNode", "LegacyNode"]


def test_nodes_search_exclude_api_recomputes_count_but_not_total(patched_run):
    """`count` describes the rows you were handed; `total` stays comfy-cli's own.

    Recomputing `total` post-filter would report a truncated page's survivors as
    the match count — a page that happened to be all-paid would come back
    `total: 0`, which reads as "no such node" on a catalog whose free sibling is
    one row past the engine's cap.
    """
    patched_run(envelope(data=_SEARCH_PAYLOAD))
    data = server.nodes(action="search", query="minimax", exclude_api=True)
    assert data["count"] == 2
    assert data["excluded_api"] == 1
    assert data["total"] == 57
    # everything else rides through untouched
    assert data["query"] == "minimax"
    assert data["close_match"] is False
    # and the filter is a copy, not an edit of the payload it was handed
    assert _SEARCH_PAYLOAD["count"] == 3
    assert len(_SEARCH_PAYLOAD["rows"]) == 3


def test_nodes_search_exclude_api_keeps_a_whole_legacy_payload(patched_run):
    """An engine that emits no `is_api_node` at all filters NOTHING (degrade open)."""
    legacy = {
        "query": "sampler",
        "total": 2,
        "count": 2,
        "rows": [{"name": "KSampler"}, {"name": "KSamplerAdvanced"}],
    }
    patched_run(envelope(data=legacy))
    data = server.nodes(action="search", query="sampler", exclude_api=True)
    assert data["rows"] == legacy["rows"]
    assert data["count"] == 2
    assert data["excluded_api"] == 0


@pytest.mark.parametrize("value", ["true", 1, "yes", None], ids=repr)
def test_nodes_search_exclude_api_keeps_a_drifted_flag_value(patched_run, value):
    """Only a literal `True` is the engine's claim — anything else is unknown."""
    patched_run(
        envelope(
            data={
                "total": 1,
                "count": 1,
                "rows": [{"name": "Odd", "is_api_node": value}],
            }
        )
    )
    data = server.nodes(action="search", query="odd", exclude_api=True)
    assert [row["name"] for row in data["rows"]] == ["Odd"]


def test_nodes_search_exclude_api_keeps_a_non_object_row(patched_run):
    """A row that is not an object cannot claim anything — it is kept, not crashed on."""
    patched_run(
        envelope(
            data={"total": 2, "count": 2, "rows": ["KSampler", {"is_api_node": True}]}
        )
    )
    data = server.nodes(action="search", query="ksampler", exclude_api=True)
    assert data["rows"] == ["KSampler"]
    assert data["count"] == 1


def test_nodes_search_exclude_api_does_not_change_the_argv(patched_run):
    """The filter is client-side over comfy-cli's own field — no new CLI flag."""
    calls = patched_run(envelope(data=_SEARCH_PAYLOAD))
    server.nodes(action="search", query="minimax", exclude_api=True)
    assert calls[0]["cmd"][4:] == ["nodes", "search", "minimax"]


def test_nodes_search_exclude_api_raises_on_a_drifted_payload(patched_run):
    """No readable `rows` -> say so, rather than answer 'exclude paid' with paid rows."""
    patched_run(envelope(data=[{"name": "KSampler"}]))
    with pytest.raises(server.ComfyCliError, match="unexpected `comfy nodes search`"):
        server.nodes(action="search", query="sampler", exclude_api=True)


def test_nodes_search_drifted_payload_still_passes_through_by_default(patched_run):
    """The shape guard is opt-in: the default path never inspects the payload."""
    patched_run(envelope(data=[{"name": "KSampler"}]))
    assert server.nodes(action="search", query="sampler") == [{"name": "KSampler"}]


# --- extraneous-parameter / missing-required policy (REJECT LOUDLY) --------


def test_nodes_rejects_an_unknown_action(no_spawn):
    with pytest.raises(server.ComfyCliError, match="invalid nodes action"):
        server.nodes(action="bogus")


def test_nodes_bad_action_error_names_the_valid_ones(no_spawn):
    with pytest.raises(
        server.ComfyCliError,
        match=r"'search'.*'get'.*'list'.*'upstream'.*'downstream'.*'path'.*'types'.*'categories'",
    ):
        server.nodes(action="bogus")


def test_nodes_search_requires_query(no_spawn):
    with pytest.raises(server.ComfyCliError, match=r"requires query"):
        server.nodes(action="search")


@pytest.mark.parametrize("action", ["get", "upstream", "downstream"])
def test_nodes_requires_name(no_spawn, action):
    with pytest.raises(server.ComfyCliError, match=r"requires name"):
        server.nodes(action=action)


def test_nodes_path_requires_from_type_and_to_type(no_spawn):
    with pytest.raises(server.ComfyCliError, match="requires from_type and to_type"):
        server.nodes(action="path")


def test_nodes_path_missing_to_type_names_only_to_type(no_spawn):
    """Only the ACTUALLY missing param is named — `from_type` was given."""
    with pytest.raises(
        server.ComfyCliError, match=r"requires from_type and to_type"
    ) as excinfo:
        server.nodes(action="path", from_type="MODEL")
    assert "to_type" in str(excinfo.value)
    assert "was not given" in str(excinfo.value)


def test_nodes_path_missing_from_type_names_only_from_type(no_spawn):
    with pytest.raises(
        server.ComfyCliError, match=r"requires from_type and to_type"
    ) as excinfo:
        server.nodes(action="path", to_type="IMAGE")
    assert "from_type" in str(excinfo.value)
    assert "was not given" in str(excinfo.value)


def test_nodes_get_rejects_query(no_spawn):
    with pytest.raises(server.ComfyCliError, match="does not take query"):
        server.nodes(action="get", name="KSampler", query="sampler")


def test_nodes_search_rejects_name(no_spawn):
    with pytest.raises(server.ComfyCliError, match="does not take name"):
        server.nodes(action="search", query="sampler", name="KSampler")


@pytest.mark.parametrize("param", ["produces", "accepts", "category", "pack", "label"])
def test_nodes_search_rejects_list_filters(no_spawn, param):
    with pytest.raises(server.ComfyCliError, match=rf"does not take {param}"):
        server.nodes(action="search", query="sampler", **{param: "x"})


def test_nodes_search_rejects_limit(no_spawn):
    with pytest.raises(server.ComfyCliError, match="does not take limit"):
        server.nodes(action="search", query="sampler", limit=5)


@pytest.mark.parametrize("param", ["from_type", "to_type"])
def test_nodes_search_rejects_path_types(no_spawn, param):
    with pytest.raises(server.ComfyCliError, match=rf"does not take {param}"):
        server.nodes(action="search", query="sampler", **{param: "MODEL"})


@pytest.mark.parametrize("param", ["max_depth", "max_paths"])
def test_nodes_search_rejects_depth_paths(no_spawn, param):
    with pytest.raises(server.ComfyCliError, match=rf"does not take {param}"):
        server.nodes(action="search", query="sampler", **{param: 3})


@pytest.mark.parametrize(
    "kwargs",
    [
        {"action": "list"},
        {"action": "get", "name": "KSampler"},
        {"action": "upstream", "name": "KSampler"},
        {"action": "path", "from_type": "MODEL", "to_type": "IMAGE"},
        {"action": "types"},
        {"action": "categories"},
    ],
    ids=lambda kw: kw["action"],
)
def test_nodes_rejects_exclude_api_outside_search(no_spawn, kwargs):
    """`exclude_api` is search-only; elsewhere it is refused, not silently ignored."""
    with pytest.raises(server.ComfyCliError, match="does not take exclude_api"):
        server.nodes(exclude_api=True, **kwargs)


def test_nodes_exclude_api_false_is_not_a_supplied_param(patched_run):
    """`False` reads as 'not supplied' — every other action still runs normally."""
    calls = patched_run(envelope(data=[{"name": "KSampler"}]))
    server.nodes(action="list", exclude_api=False)
    assert calls[0]["cmd"][4:] == ["nodes", "ls"]


def test_nodes_list_rejects_name(no_spawn):
    with pytest.raises(server.ComfyCliError, match="does not take name"):
        server.nodes(action="list", name="KSampler")


def test_nodes_types_rejects_every_param(no_spawn):
    """`"types"`/`"categories"` take none of the union params — spot-check one each."""
    with pytest.raises(server.ComfyCliError, match="does not take query"):
        server.nodes(action="types", query="sampler")


def test_nodes_categories_rejects_every_param(no_spawn):
    with pytest.raises(server.ComfyCliError, match="does not take name"):
        server.nodes(action="categories", name="KSampler")


def test_node_dependencies_bare_argv(patched_run):
    """No arguments -> a bare `node deps`, which reports every installed pack."""
    data = {"workspace": "/ws", "python": "/ws/.venv/bin/python", "packs": []}
    calls = patched_run(envelope(data=data))
    assert server.node_dependencies() == data
    # `node` (pack-level), NOT the `nodes` class-introspection family
    assert calls[0]["cmd"][4:] == ["node", "deps"]
    assert calls[0]["timeout"] == 60.0


def test_node_dependencies_pack_is_a_positional(patched_run):
    calls = patched_run(envelope(data={"packs": []}))
    server.node_dependencies(pack="comfyui-impact-pack")
    assert calls[0]["cmd"][4:] == ["node", "deps", "comfyui-impact-pack"]


def test_node_dependencies_registry_id_uses_the_flag(patched_run):
    calls = patched_run(envelope(data={"packs": []}))
    server.node_dependencies(registry_id="comfyui-impact-pack")
    assert calls[0]["cmd"][4:] == ["node", "deps", "--registry", "comfyui-impact-pack"]


def test_node_dependencies_both_are_additive(patched_run):
    """The two are not exclusive — comfy-cli emits a row for each.

    Naming the same id both ways is the deliberate "installed vs published"
    comparison, so the positional must stay ahead of the option rather than
    either one replacing the other.
    """
    calls = patched_run(envelope(data={"packs": []}))
    server.node_dependencies(pack="was-suite", registry_id="was-suite")
    assert calls[0]["cmd"][4:] == [
        "node",
        "deps",
        "was-suite",
        "--registry",
        "was-suite",
    ]


@pytest.mark.parametrize(
    "kwargs",
    [{"pack": "--help"}, {"pack": "-p"}, {"registry_id": "--registry"}],
    ids=["pack-long", "pack-short", "registry_id"],
)
def test_node_dependencies_rejects_leading_dash(patched_run, kwargs):
    """Both values are refused before the spawn, `nodes`-style."""
    calls = patched_run(envelope(data={"packs": []}))
    with pytest.raises(server.ComfyCliError, match="leading '-'"):
        server.node_dependencies(**kwargs)
    assert calls == []


@pytest.mark.parametrize(
    "kwargs",
    [{"pack": "was\0suite"}, {"registry_id": "was\0suite"}],
    ids=lambda kw: next(iter(kw)),
)
def test_node_dependencies_rejects_embedded_nul(patched_run, kwargs):
    """A NUL surfaces as ComfyCliError, not subprocess's bare ValueError."""
    calls = patched_run(envelope(data={"packs": []}))
    with pytest.raises(server.ComfyCliError, match="embedded NUL"):
        server.node_dependencies(**kwargs)
    assert calls == []


def test_node_dependencies_returns_the_envelope_payload(patched_run):
    """Thin passthrough: comfy-cli's `data` is returned verbatim, unreshaped."""
    data = {
        "workspace": "/ws",
        "python": "/ws/.venv/bin/python",
        "compiled_lock": {"present": False, "path": None},
        "packs": [
            {
                "pack": "demo-pack",
                "path": "custom_nodes/demo-pack",
                "status": "installed",
                "requirement_files": ["requirements.txt"],
                "requirements": [
                    {
                        "raw": "numpy==1.26.4",
                        "name": "numpy",
                        "specifier": "==1.26.4",
                        "installed": None,
                        "status": "missing",
                        "source": "requirements.txt",
                    }
                ],
                "summary": {
                    "satisfied": 0,
                    "mismatch": 0,
                    "missing": 1,
                    "unparseable": 0,
                    "unknown": 0,
                },
            }
        ],
        "warnings": [],
    }
    patched_run(envelope(data=data))
    assert server.node_dependencies() == data


def test_node_dependencies_degrades_without_the_verb(patched_run):
    """A comfy-cli predating `comfy node deps` reads as a version gap, not a break.

    The verb ships in releases AFTER the `_MIN_COMFY_CLI` floor, so an install
    that satisfies the version guard can still lack it — the common path today.
    Verified against the released 1.13.0: a missing SUBcommand of `node` exits 2
    with no envelope and Click's `No such command 'deps'.` on stderr, exactly the
    shape `_is_missing_verb_error` already matches for a top-level verb.
    """
    patched_run(
        "",
        returncode=2,
        stderr="Usage: comfy node [OPTIONS] COMMAND\nNo such command 'deps'.",
    )

    result = server.node_dependencies()

    assert result["unsupported"] is True
    assert "node_dependencies unavailable" in result["error"]
    assert "comfy node deps" in result["error"]
    # None of the raw wrapper/CLI text leaks through.
    assert "No such command" not in result["error"]
    assert "Usage: comfy" not in result["error"]
    assert "returned no JSON" not in result["error"]


def test_node_dependencies_degrades_through_a_rich_panel(patched_run):
    """Typer wraps the same error in a bordered, width-wrapped rich panel.

    `_normalize_cli_text` folds the box glyphs and the wrap away, so the degrade
    must not depend on the terminal width the child happened to render at. This
    is the stderr the real 1.13.0 emits, box characters and all.
    """
    patched_run(
        "",
        returncode=2,
        stderr=(
            "Usage: comfy node [OPTIONS] COMMAND [ARGS]...\n"
            "Try 'comfy node --help' for help.\n"
            "╭─ Error ─────────────────────╮\n"
            "│ No such command\n"
            "│ 'deps'.                     │\n"
            "╰─────────────────────────────╯\n"
        ),
    )

    assert server.node_dependencies()["unsupported"] is True


def test_node_dependencies_keeps_a_real_error_raw(patched_run):
    """A verb comfy-cli DID dispatch must never be waved through as a gap.

    No workspace is the case that matters: comfy-cli answers with an
    `not_in_workspace` envelope, and the agent has to see it to know the fix is
    `comfy install`, not a comfy-cli upgrade.
    """
    patched_run(
        envelope(
            ok=False,
            error={
                "code": "not_in_workspace",
                "message": "ComfyUI workspace not found.",
            },
        )
    )

    with pytest.raises(server.ComfyCliError, match="not_in_workspace"):
        server.node_dependencies()


def test_node_dependencies_relayed_phrase_is_not_unsupported(patched_run):
    """A failure that merely QUOTES the phrase, inside an envelope, stays raw.

    `_is_missing_verb_error` requires the no-envelope + usage-exit pair exactly
    so a nested error relaying "No such command 'deps'" from somewhere else — a
    pack's own build hook, a pip/git call comfy-cli shelled out to — cannot be
    mistaken for the verb itself being absent.
    """
    patched_run(
        envelope(
            ok=False,
            error={
                "code": "pack_scan_failed",
                "message": "a pack hook failed: No such command 'deps'.",
            },
        ),
        returncode=2,
    )

    with pytest.raises(server.ComfyCliError, match="pack_scan_failed"):
        server.node_dependencies()


def test_node_dependencies_different_verb_is_not_unsupported(patched_run):
    """A "no such command" naming a DIFFERENT verb is not this tool's gap.

    A CLI new enough to have `node deps` can still reject something the verb
    shells out to; degrading on that would assert nothing is broken.
    """
    patched_run(
        "",
        returncode=2,
        stderr="Error: No such command 'deps-in-workflow'.",
    )

    with pytest.raises(server.ComfyCliError):
        server.node_dependencies()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"pack": "no such command 'deps'"},
        {"registry_id": "no such command 'deps'"},
    ],
    ids=lambda kw: next(iter(kw)),
)
def test_node_dependencies_echoed_phrase_is_not_unsupported(patched_run, kwargs):
    """A caller cannot forge the version gap through its own argument.

    Click echoes an offending value verbatim in a usage error, on the same exit 2
    with no envelope `_is_missing_verb_error` reads — the one route to a false
    `unsupported` its two conditions cannot close. A real failure must stay a
    real failure rather than becoming "your comfy-cli is just too old".
    """
    value = next(iter(kwargs.values()))
    patched_run(
        "",
        returncode=2,
        stderr=(
            "Usage: comfy node deps [OPTIONS] [PACK]\n"
            f"Error: Invalid value for '[PACK]': {value!r} is not an installed pack."
        ),
    )

    with pytest.raises(server.ComfyCliError):
        server.node_dependencies(**kwargs)


def test_node_dependencies_degrades_with_a_pack_argument(patched_run):
    """The echoed-input check must not cost the genuine degrade.

    Discounting the caller's own text is subtraction, not a veto: an ordinary
    `pack` shares no wording with Click's message, so the parser's own phrase
    survives and the version gap still reports as one.
    """
    patched_run(
        "",
        returncode=2,
        stderr=("Usage: comfy node [OPTIONS] COMMAND\nError: No such command 'deps'."),
    )

    assert server.node_dependencies(pack="comfyui-impact-pack")["unsupported"] is True


def test_node_dependencies_degrades_without_the_registry_option(patched_run):
    """The OPTION half of the version gap, the way `download_model` covers it.

    A comfy-cli that HAS `node deps` but not `--registry` never matches the verb
    pattern, so without this it falls through as the raw usage dump the degrade
    exists to replace.
    """
    patched_run(
        "",
        returncode=2,
        stderr=(
            "Usage: comfy node deps [OPTIONS] [PACK]\n"
            "Try 'comfy node deps --help' for help.\n"
            "Error: No such option: --registry"
        ),
    )

    result = server.node_dependencies(registry_id="comfyui-impact-pack")

    assert result["unsupported"] is True
    assert "--registry" in result["error"]
    # Points at the half that still works rather than dead-ending.
    assert "registry_id empty" in result["error"]
    assert "No such option" not in result["error"]


def test_node_dependencies_registry_option_gap_needs_the_argument(patched_run):
    """With `registry_id` empty the flag is never on the command line.

    So a "no such option: --registry" can only have been relayed from elsewhere,
    and degrading on it would assert this call is fine when it is not.
    """
    patched_run(
        "",
        returncode=2,
        stderr="Error: No such option: --registry",
    )

    with pytest.raises(server.ComfyCliError):
        server.node_dependencies(pack="comfyui-impact-pack")


@pytest.mark.parametrize("label", ["pack", "registry_id"])
def test_node_dependencies_rejects_an_oversized_id(patched_run, label):
    """An id past `ARG_MAX` fails `execve`, not the lookup — refuse it first.

    And the error must report the SIZE: `_reject_option_like` would otherwise
    echo a megabyte-long value back through the response and the failure log.
    """
    calls = patched_run(envelope(data={"packs": []}))
    oversized = "-" + "x" * argv._MAX_NODE_PACK_ID_LEN

    with pytest.raises(server.ComfyCliError, match="exceeds the") as excinfo:
        server.node_dependencies(**{label: oversized})

    assert oversized not in str(excinfo.value)
    assert calls == []


def test_search_models_query_uses_search(patched_run):
    # comfy-cli 1.12's `models search` takes the query as `--text`,
    # not a positional — a positional exits 2 ("returned no JSON (exit 2)").
    calls = patched_run(envelope(data=["sd_xl_base.safetensors"]))
    assert server.search_models(query="xl") == ["sd_xl_base.safetensors"]
    assert calls[0]["cmd"][4:] == ["models", "search", "--text", "xl"]


def test_search_models_folder_uses_list_folder(patched_run):
    calls = patched_run(envelope(data=["model.ckpt"]))
    assert server.search_models(folder="checkpoints") == ["model.ckpt"]
    assert calls[0]["cmd"][4:] == ["models", "list-folder", "checkpoints"]


def test_search_models_empty_lists_folders(patched_run):
    calls = patched_run(envelope(data=["checkpoints", "loras"]))
    assert server.search_models() == ["checkpoints", "loras"]
    assert calls[0]["cmd"][4:] == ["models", "list-folders"]


def test_search_models_query_takes_precedence_over_folder(patched_run):
    calls = patched_run(envelope(data=[]))
    server.search_models(query="xl", folder="checkpoints")
    assert calls[0]["cmd"][4:] == ["models", "search", "--text", "xl"]


@pytest.mark.parametrize("folder", ["--pack", "-c"])
def test_search_models_rejects_leading_dash_folder(patched_run, folder):
    """`folder` is a bare positional — comfy-cli reads a leading dash as an option."""
    calls = patched_run(envelope(data=[]))
    with pytest.raises(server.ComfyCliError, match="leading '-'"):
        server.search_models(folder=folder)
    # refused before the spawn, not after
    assert calls == []


def test_search_models_rejects_an_oversized_folder(no_spawn):
    """An oversized `folder` is refused before it can reach argv.

    `folder` is a models-SUBFOLDER positional — path-shaped, so it takes the
    same ceiling as `download_model`'s `relative_path` and for the same reason:
    an oversized argv string is rejected by the OS with an `OSError` (`E2BIG`)
    `_run_comfy_raw` never converts, because its `try` wraps only
    `communicate()` and not the `Popen(...)` that raises.
    """
    oversized = "checkpoints/" + "f" * argv._MAX_PATH_ARG_LEN

    with pytest.raises(server.ComfyCliError, match="exceeds") as excinfo:
        server.search_models(folder=oversized)

    # Length-not-value: the size check runs ahead of both value guards, whose
    # echoes would name the value instead of its size.
    assert oversized not in str(excinfo.value)


def test_search_models_allows_a_folder_at_the_ceiling(patched_run):
    """The boundary value itself rides through as the `list-folder` positional."""
    calls = patched_run(envelope(data=[]))
    prefix = "checkpoints/"
    at_ceiling = prefix + "f" * (argv._MAX_PATH_ARG_LEN - len(prefix))
    assert len(at_ceiling) == argv._MAX_PATH_ARG_LEN

    server.search_models(folder=at_ceiling)

    assert calls[0]["cmd"][4:] == ["models", "list-folder", at_ceiling]


def test_search_models_leaves_the_free_form_query_uncapped(patched_run):
    """The `--text` query is deliberately NOT capped — it is prompt-shaped.

    The counterpart to the `folder` cap above, and the reason the sweep is
    scoped to path-shaped values: a path-sized ceiling on a free-form search
    term would refuse a legitimately long query while buying nothing a caller
    cannot already spend by sending more of them. See the SCOPE note at
    `_MAX_URL_LEN`.
    """
    calls = patched_run(envelope(data=[]))
    long_query = "q" * (argv._MAX_PATH_ARG_LEN + 1)

    server.search_models(query=long_query)

    assert calls[0]["cmd"][4:] == ["models", "search", "--text", long_query]


@pytest.mark.parametrize("query", ["-fp16", "-fp8-e4m3fn", "--help"])
def test_search_models_allows_leading_dash_query(patched_run, query):
    """`--text` is free-form filename matching: a leading dash is data, not a flag.

    Click takes the token after a value-taking option verbatim, so comfy-cli
    receives these as the search term — and `-fp16` / `-fp8` are ordinary model
    filename substrings with no other spelling. Guarding here would refuse a
    working search. Contrast `folder` above, which really is a positional.
    """
    calls = patched_run(envelope(data=[]))
    server.search_models(query=query)
    assert calls[0]["cmd"][4:] == ["models", "search", "--text", query]


@pytest.mark.parametrize(
    "kwargs",
    [{"query": "x\0l"}, {"folder": "check\0points"}],
    ids=lambda kw: next(iter(kw)),
)
def test_search_models_rejects_embedded_nul(patched_run, kwargs):
    """A NUL surfaces as ComfyCliError, not subprocess's bare ValueError."""
    calls = patched_run(envelope(data=[]))
    with pytest.raises(server.ComfyCliError, match="embedded NUL"):
        server.search_models(**kwargs)
    assert calls == []


def test_search_models_empty_values_still_select_the_mode(patched_run):
    """Empty stays the 'mode not selected' signal — the guards must not reject it."""
    calls = patched_run(envelope(data=["checkpoints"]))
    # empty query falls through to the folder mode, empty folder to list-folders
    server.search_models(query="", folder="checkpoints")
    server.search_models(query="", folder="")
    assert calls[0]["cmd"][4:] == ["models", "list-folder", "checkpoints"]
    assert calls[1]["cmd"][4:] == ["models", "list-folders"]


def test_discover_defaults_to_schemas_only(patched_run):
    """The default MUST forward `--schemas-only`.

    The full command surface is ~5x the schemas bundle and ~1.8x the 25,000
    tokens Claude Code's `MAX_MCP_OUTPUT_TOKENS` defaults to (caps are set by the
    client, not by MCP) — and that cap truncates rather than rejects, so the full
    mode hands back JSON cut mid-structure.
    Defaulting to the slim mode is what keeps this tool's response parseable.
    """
    calls = patched_run(envelope(data={"schemas": {}}))
    # The schema BODIES are replaced by an index (see the oversized-default fix);
    # what this test pins is the forwarded flag, asserted below.
    assert server.discover()["schema_index"] == []
    assert calls[0]["cmd"] == [
        server.COMFY_BIN,
        "--json",
        "--where",
        "local",
        "discover",
        "--schemas-only",
    ]


def test_discover_schemas_only_false_omits_the_flag(patched_run):
    """`schemas_only=False` still reaches the full surface — flag simply absent."""
    calls = patched_run(envelope(data={"commands": {}}))
    assert server.discover(schemas_only=False) == {"commands": {}}
    assert calls[0]["cmd"][4:] == ["discover"]


def test_discovery_surfaces_error_envelope(patched_run):
    """A local server-not-running envelope must raise, not return silently."""
    patched_run(
        envelope(
            ok=False,
            error={
                "code": "server_not_running",
                "message": "local ComfyUI not running",
            },
        )
    )
    with pytest.raises(server.ComfyCliError, match="server_not_running"):
        server.nodes(action="search", query="sampler")


def test_nodes_reject_option_like_positionals(monkeypatch):
    """Every bare positional on the `nodes` actions refuses a leading-dash value.

    "search"/"get"/"upstream"/"downstream"/"path" all splat their caller
    string in as a positional, so comfy-cli reads a dash-leading value as an
    option — sharpest on `upstream`/`downstream` (beside their own `--limit`)
    and on `path`, where consuming the first type as a flag shifts the second
    into its slot.
    """

    def boom(*a, **k):
        raise AssertionError("no comfy-cli child may be spawned")

    monkeypatch.setattr(server, "_run_comfy", boom)

    for call in (
        lambda: server.nodes(action="search", query="--help"),
        lambda: server.nodes(action="get", name="--help"),
        lambda: server.nodes(action="upstream", name="--help"),
        lambda: server.nodes(action="downstream", name="--help"),
        lambda: server.nodes(action="path", from_type="--help", to_type="IMAGE"),
        lambda: server.nodes(action="path", from_type="MODEL", to_type="--help"),
    ):
        with pytest.raises(server.ComfyCliError, match="leading '-'"):
            call()


def test_nodes_path_still_passes_negative_bounds_through(patched_run):
    """The guard covers the two types only — the int bounds are untouched.

    They ride behind `--max-depth`/`--max-paths` as option values (Click takes
    those verbatim), so even a negative bound is comfy-cli's to reject, not the
    wrapper's to refuse for looking dash-leading.
    """
    calls = patched_run(envelope(data=_TYPED_MODEL_TO_IMAGE))
    server.nodes(
        action="path", from_type="MODEL", to_type="IMAGE", max_depth=-1, max_paths=-2
    )
    assert calls[0]["cmd"][4:] == [
        "nodes",
        "path",
        "MODEL",
        "IMAGE",
        "--max-depth",
        "-1",
        "--max-paths",
        "-2",
    ]


def test_nodes_reject_embedded_nul(monkeypatch):
    """A NUL surfaces as ComfyCliError, not subprocess's bare ValueError.

    Orthogonal to the leading-dash guard: `subprocess` cannot carry a NUL in
    argv at all, so it is refused wherever the value rides.
    """

    def boom(*a, **k):
        raise AssertionError("no comfy-cli child may be spawned")

    monkeypatch.setattr(server, "_run_comfy", boom)

    for call in (
        lambda: server.nodes(action="search", query="samp\0ler"),
        lambda: server.nodes(action="get", name="KSamp\0ler"),
        lambda: server.nodes(action="upstream", name="KSamp\0ler"),
        lambda: server.nodes(action="downstream", name="KSamp\0ler"),
        lambda: server.nodes(action="path", from_type="MOD\0EL", to_type="IMAGE"),
        lambda: server.nodes(action="path", from_type="MODEL", to_type="IMA\0GE"),
    ):
        with pytest.raises(server.ComfyCliError, match="embedded NUL"):
            call()


# --- tool docstring budget (<=500 est. tokens) ------------------------------
#
# Raised 300 -> 375 when the "search" bullet gained `nodes search`'s matching
# semantics (case-insensitive, word-order-independent token match; close-name
# fallback). That is not decoration: the docstring IS the tool description an
# agent reads, and without it an agent composes single-word queries and reads
# a `close_match` guess as a real hit. Raised 375 -> 500 for the paid/free
# paragraph: `is_api_node` is the ONE bit that separates a row billing the
# user's credits from its identically-titled free twin, and `exclude_api` is
# useless to an agent that is not told when to pass it — an undocumented flag
# is an unused one. Measured ~475 after that edit; the ceiling sits just above
# so ordinary rewording never trips it while real growth does. Ratchet DOWN if
# this bullet list is trimmed; never bump without saying why in the same PR.
# The whole-server ceiling in `test_payload_budget.py` is the other half of
# this guard and was NOT raised.
#
# Raised 500 -> 508 for the "path" bullet's two added clauses — every step is a
# real socket link, and no route means no paths. Stated plainly because the
# previous bump's own note applies again: the tree was ALREADY at ~493 of 500,
# so the slack that ceiling was set with had been spent by intervening growth,
# not by this edit, which costs ~12. Not decoration either: `path` shipped
# answers that were structurally valid and semantically wrong, and an agent not
# told the steps are type-checked links has no way to tell this tool's output
# from that one. Measured ~505. The whole-server ceiling in
# `test_payload_budget.py` was again NOT raised.
_NODES_DOC_BUDGET_TOKENS = 508


def test_nodes_tool_docstring_within_its_own_token_budget():
    tree = ast.parse(_SERVER_SRC.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "nodes":
            doc = ast.get_docstring(node)
            assert doc is not None
            est_tokens = len(doc) // 4
            assert est_tokens <= _NODES_DOC_BUDGET_TOKENS, (
                f"nodes() docstring ~{est_tokens} est. tokens"
            )
            return
    pytest.fail("nodes() tool not found in server.py")


# ---------------------------------------------------------------------------
# workflow_deps — `comfy node deps-in-workflow`
#
# The one verb here whose answer is a FILE rather than stdout, so every test
# below drives it through `patched_async_run`'s `on_spawn` hook: the fake writes
# the manifest to the `--output` path it was handed, exactly as ComfyUI-Manager
# does. `_writes(...)` is that fake. `patched_async_run` rather than
# `patched_run`, because the tool rides `_run_comfy_async` — its 300s
# network-backed child must die with a cancelling client — and both runners
# build the same `[COMFY_BIN, "--json", "--where", "local", *args]` argv, so
# the assertions themselves are the thread-pool path's, unchanged.
# ---------------------------------------------------------------------------


def _workflow_deps(*args, **kwargs):
    """Drive the async ``workflow_deps`` tool from a sync test.

    Matches the ``asyncio.run`` convention the other async tools' tests use; the
    tool went async so a cancelling client kills the ``comfy`` child instead of
    orphaning it on the sync-tool worker pool.
    """
    return asyncio.run(server.workflow_deps(*args, **kwargs))


# The manifest ComfyUI-Manager's `deps-in-workflow` writes: a pack map keyed by
# registry id / repo URL with an install `state` each, plus the classes it could
# not attribute to any pack. Verbatim shape, so a drift in Manager's output
# breaks a test rather than an agent.
_DEPS_MANIFEST = {
    "custom_nodes": {
        "comfyui-impact-pack": {"state": "not-installed", "hash": "-"},
        "comfyui-kjnodes": {"state": "installed", "hash": "-"},
    },
    "unknown_nodes": ["HandRolledNode"],
}

# comfy-cli's own words when ComfyUI-Manager is not importable from the
# workspace Python — `execute_cm_cli` prints this to stderr and exits 1 (a
# `typer.Exit` from the command BODY, so status 1, not Click's usage 2).
_MANAGER_MISSING_STDERR = (
    "\nComfyUI-Manager not found. 'cm-cli' command is not available.\n"
)


def _output_path(cmd: list[str]) -> str:
    """The `--output` value out of a recorded argv."""
    return cmd[cmd.index("--output") + 1]


def _writes(payload, *, encode=json.dumps):
    """An `on_spawn` fake that writes *payload* to the argv's `--output` path."""

    def write(cmd):
        with open(_output_path(cmd), "w", encoding="utf-8") as handle:
            handle.write(encode(payload))

    return write


def test_workflow_deps_argv_and_manifest(patched_async_run):
    """The passthrough's argv, and the manifest read back off `--output`."""
    procs = patched_async_run(
        "Workflow dependencies are being saved into /tmp/x.json.",
        on_spawn=_writes(_DEPS_MANIFEST),
    )

    assert _workflow_deps("/tmp/flux.json") == _DEPS_MANIFEST

    cmd = procs[0].cmd
    assert cmd[:8] == [
        server.COMFY_BIN,
        "--json",
        "--where",
        "local",
        "node",
        "deps-in-workflow",
        "--workflow",
        "/tmp/flux.json",
    ]
    assert cmd[8] == "--output"
    # The engine REQUIRES an output path, so this server supplies one — but it
    # is ours, not the caller's, and not somewhere in the user's workspace.
    assert cmd[9].endswith(".json")
    assert "comfy-mcp-deps-" in cmd[9]


@pytest.mark.parametrize(
    "env",
    [
        {"COMFYUI_URL": "http://10.0.0.7:8188"},
        {"COMFYUI_HOST": "10.0.0.7"},
        {"COMFY_LOCAL_URL": "http://127.0.0.1:8189"},
    ],
)
def test_workflow_deps_notes_local_states_under_a_target(
    patched_async_run, monkeypatch, env
):
    """`not-installed` is this machine's, and install_node refuses here."""
    for var in ("COMFYUI_URL", "COMFYUI_HOST", "COMFY_LOCAL_URL"):
        monkeypatch.delenv(var, raising=False)
    for var, value in env.items():
        monkeypatch.setenv(var, value)
    patched_async_run("saved", on_spawn=_writes(_DEPS_MANIFEST))

    out = _workflow_deps("/tmp/flux.json")

    assert out["custom_nodes"] == _DEPS_MANIFEST["custom_nodes"]
    assert out["unknown_nodes"] == _DEPS_MANIFEST["unknown_nodes"]
    note = out["target_note"]
    assert "THIS machine's" in note and "install_node refuses" in note


def test_workflow_deps_has_no_target_note_locally(patched_async_run, monkeypatch):
    for var in ("COMFYUI_URL", "COMFYUI_HOST", "COMFY_LOCAL_URL"):
        monkeypatch.delenv(var, raising=False)
    patched_async_run("saved", on_spawn=_writes(_DEPS_MANIFEST))

    assert _workflow_deps("/tmp/flux.json") == _DEPS_MANIFEST


def test_workflow_deps_removes_its_temp_file(patched_async_run):
    """The round-trip through disk leaves nothing behind — file AND directory."""
    procs = patched_async_run("saved", on_spawn=_writes(_DEPS_MANIFEST))

    _workflow_deps("/tmp/flux.json")

    out_path = _output_path(procs[0].cmd)
    assert not os.path.exists(out_path)
    assert not os.path.exists(os.path.dirname(out_path))


def test_workflow_deps_removes_its_temp_file_when_the_call_fails(patched_async_run):
    """…including on the raising paths: cleanup is the context manager's, not a
    trailing statement only the success path reaches."""
    procs = patched_async_run(
        envelope(ok=False, error={"code": "not_in_workspace", "message": "nope"}),
        returncode=1,
    )

    with pytest.raises(server.ComfyCliError):
        _workflow_deps("/tmp/flux.json")

    assert not os.path.exists(os.path.dirname(_output_path(procs[0].cmd)))


def test_workflow_deps_degrades_without_comfyui_manager(patched_async_run):
    """A missing ComfyUI-Manager reports as a capability gap, not a usage dump.

    The verb resolves classes through Manager's map, so without Manager
    comfy-cli refuses — the same shape `node_dependencies` uses for a comfy-cli
    that predates its verb, and for the same reason: the agent needs "install
    this prerequisite", not comfy-cli's stderr.
    """
    patched_async_run("", returncode=1, stderr=_MANAGER_MISSING_STDERR)

    result = _workflow_deps("/tmp/flux.json")

    assert result["unsupported"] is True
    assert "ComfyUI-Manager" in result["error"]
    # The degrade must route on, not dead-end — and it must route somewhere that
    # actually WORKS. `comfy nodes search/show` reads the running ComfyUI, so
    # `nodes` is unaffected by a missing Manager…
    assert "`nodes`" in result["error"]
    # …while `comfy node install` goes through the very same `execute_cm_cli`
    # that aborted here, so `install_node` is NOT an alternative. Naming it as
    # one would send the agent into a second guaranteed failure.
    assert "`install_node` is NOT a way around this" in result["error"]
    # It still ROUTES rather than dead-ends: the remedy named restores both
    # tools, and is checked here so a future reword cannot drop it.
    assert "Installing ComfyUI-Manager into the workspace" in result["error"]


def test_workflow_deps_degrades_through_a_rich_panel(patched_async_run):
    """Rich frames and width-wraps the message; the match must survive both.

    `_normalize_cli_text` folds the box glyphs and the wrap away, so the degrade
    cannot depend on the terminal width the child happened to render at.
    """
    patched_async_run(
        "",
        returncode=1,
        stderr=(
            "╭─ Error ─────────────────────╮\n"
            "│ ComfyUI-Manager not found.\n"
            "│ 'cm-cli' command is not     │\n"
            "│ available.                  │\n"
            "╰─────────────────────────────╯\n"
        ),
    )

    assert _workflow_deps("/tmp/flux.json")["unsupported"] is True


def test_workflow_deps_echoed_phrase_is_not_unsupported(patched_async_run):
    """A caller cannot forge the degrade through its own `workflow_path`.

    This path is exit 1 from the command BODY, so unlike `node deps` there is no
    usage-status condition to narrow it — and cm-cli echoes an unreadable path
    verbatim (`File not found: <path>`) on that same exit 1 with no envelope.
    Subtracting the caller's own text is what keeps a real "your workflow file
    is missing" from becoming "your install has no ComfyUI-Manager".
    """
    forged = "ComfyUI-Manager not found. 'cm-cli' command is not available."
    patched_async_run("", returncode=1, stderr=f"File not found: {forged}")

    with pytest.raises(server.ComfyCliError):
        _workflow_deps(forged)


def test_workflow_deps_keeps_a_real_error_raw(patched_async_run):
    """A failure comfy-cli reported STRUCTURALLY is never a capability gap.

    No workspace is the case that matters: the fix is `comfy install`, not
    installing ComfyUI-Manager, and the agent has to see which.
    """
    patched_async_run(
        envelope(
            ok=False,
            error={
                "code": "not_in_workspace",
                "message": "ComfyUI workspace not found.",
            },
        )
    )

    with pytest.raises(server.ComfyCliError, match="not_in_workspace"):
        _workflow_deps("/tmp/flux.json")


def test_workflow_deps_relayed_phrase_is_not_unsupported(patched_async_run):
    """A failure that merely QUOTES the phrase, inside an envelope, stays raw.

    An envelope means comfy-cli got far enough to report structurally, which the
    Manager abort never does — so a nested error relaying Manager's own sentence
    (a pack hook, a subprocess comfy-cli shelled out to) is not this gap.
    """
    patched_async_run(
        envelope(
            ok=False,
            error={
                "code": "manager_call_failed",
                "message": (
                    "a hook failed: ComfyUI-Manager not found. "
                    "'cm-cli' command is not available."
                ),
            },
        ),
        returncode=1,
    )

    with pytest.raises(server.ComfyCliError, match="manager_call_failed"):
        _workflow_deps("/tmp/flux.json")


def test_workflow_deps_reports_a_manifest_that_was_never_written(patched_async_run):
    """Exit 0 with no file is a contract break, named rather than left as OSError."""
    patched_async_run("saved")  # no `on_spawn`: nothing writes the output path

    with pytest.raises(server.ComfyCliError, match="wrote no dependency manifest"):
        _workflow_deps("/tmp/flux.json")


def test_workflow_deps_quotes_comfy_cli_when_no_manifest_was_written(patched_async_run):
    """A FAILED cm-cli run arrives as exit 0 + no file, and only stderr says why.

    comfy-cli's `execute_cm_cli` catches Manager's non-zero status, prints the
    reason, and returns — so the verb exits 0 having written nothing, and an
    error that reported only the missing file would drop the one line naming the
    cause (here: the workflow file could not be read).
    """
    patched_async_run(
        "",
        stderr="Execution error: cm-cli deps-in-workflow\nFile not found: /tmp/flux.json",
    )

    with pytest.raises(server.ComfyCliError, match="File not found") as excinfo:
        _workflow_deps("/tmp/flux.json")

    assert "wrote no dependency manifest" in str(excinfo.value)


def test_workflow_deps_reports_an_unreadable_manifest(patched_async_run):
    """Unparseable JSON is comfy-cli's/Manager's problem, reported as such.

    And it quotes comfy-cli's printed output for the same reason the
    never-written branch does: a cm-cli run that creates the file and then fails
    mid-write lands HERE, and its "Execution error: …" line is still the only
    place the cause survives.
    """
    patched_async_run(
        "",
        stderr="Execution error: cm-cli deps-in-workflow\nchannel unreachable",
        on_spawn=_writes("{not json", encode=str),
    )

    with pytest.raises(server.ComfyCliError, match="could not read") as excinfo:
        _workflow_deps("/tmp/flux.json")

    assert "channel unreachable" in str(excinfo.value)


@pytest.mark.parametrize(
    "payload",
    [
        # Well-formed JSON that a given interpreter may decline to BUILD, both
        # far under the size cap and neither a `JSONDecodeError`: nesting past
        # the stack raises `RecursionError`, and an integer literal over
        # `sys.get_int_max_str_digits` raises a plain `ValueError` (3.11+). A
        # decode-error-only `except` lets both escape as an internal error.
        "[" * 20_000 + "]" * 20_000,
        "1" * 10_000,
    ],
    ids=["deeply-nested", "huge-int-literal"],
)
def test_workflow_deps_reports_a_manifest_this_interpreter_cannot_build(
    patched_async_run, payload
):
    """Never an UNCONVERTED interpreter error, on any supported interpreter.

    Which branch catches these is deliberately not asserted, because it is a
    property of the running Python and not of this server: 3.10 refuses the deep
    nesting the parse where 3.14's scanner builds it, and only 3.11+ has the
    integer-literal ceiling. Either way the caller must see a named
    `ComfyCliError` — the parse failure on the interpreter that refuses, the
    wrong-shape error on the one that succeeds — and never a bare
    `RecursionError` / `ValueError` surfacing as an internal error.
    """
    patched_async_run("saved", on_spawn=_writes(payload, encode=str))

    with pytest.raises(server.ComfyCliError, match="dependency manifest"):
        _workflow_deps("/tmp/flux.json")


def test_workflow_deps_reports_a_manifest_that_is_not_utf8(patched_async_run):
    """A non-utf-8 manifest is a read failure, not an unconverted decode error."""

    def write_latin1(cmd):
        with open(_output_path(cmd), "wb") as handle:
            handle.write(b'{"custom_nodes": {"caf\xe9": {}}}')

    patched_async_run("saved", on_spawn=write_latin1)

    with pytest.raises(server.ComfyCliError, match="could not read"):
        _workflow_deps("/tmp/flux.json")


def test_workflow_deps_says_empty_when_the_child_printed_nothing(patched_async_run):
    """A silent child reads as `<empty>`, never as the wrapper's own placeholder.

    `_synthesize_plain_result` INVENTS "comfy … completed (exit 0)." when both
    streams are empty, so quoting it under "comfy-cli's own output" would pass a
    wrapper line off as the engine's and hide that there was nothing to say.
    """
    patched_async_run("", stderr="")  # no `on_spawn`: nothing writes the output path

    with pytest.raises(server.ComfyCliError, match="wrote no dependency manifest"):
        _workflow_deps("/tmp/flux.json")


def test_workflow_deps_masks_credentials_in_repo_url_keys(patched_async_run):
    """A private channel can key a pack by a URL carrying userinfo — mask it.

    The manifest reaches the MCP client and the model transcript, which is the
    same path `failure_log._scrub_text` already guards everywhere else here.
    Slug keys are untouched: the scrubber anchors on `https?://`.
    """
    patched_async_run(
        "saved",
        on_spawn=_writes(
            {
                "custom_nodes": {
                    "https://<user>:<pass>@example.invalid/pack.git": {
                        "state": "not-installed"
                    },
                    "comfyui-kjnodes": {"state": "installed"},
                },
                "unknown_nodes": [],
            }
        ),
    )

    packs = _workflow_deps("/tmp/flux.json")["custom_nodes"]

    assert "comfyui-kjnodes" in packs
    assert not any("<pass>" in key for key in packs)
    assert any("example.invalid/pack.git" in key for key in packs)


def test_workflow_deps_leaves_a_credential_free_manifest_identical(patched_async_run):
    """The ordinary case is not copied or reordered — same object back."""
    patched_async_run("saved", on_spawn=_writes(_DEPS_MANIFEST))

    assert _workflow_deps("/tmp/flux.json") == _DEPS_MANIFEST


def test_workflow_deps_reports_a_manifest_of_the_wrong_shape(patched_async_run):
    """A non-object manifest cannot carry the documented keys — say so.

    Passing it through would hand an agent a payload it will index blindly.
    """
    patched_async_run("saved", on_spawn=_writes(["comfyui-impact-pack"]))

    with pytest.raises(server.ComfyCliError, match="unexpected shape"):
        _workflow_deps("/tmp/flux.json")


def test_workflow_deps_refuses_an_oversized_manifest(patched_async_run):
    """The read-back is bounded: a pathological file never lands in the response.

    The bound is on bytes this process actually CONSUMES — one read of
    `_MAX_DEPS_MANIFEST_BYTES + 1` — not on a `getsize` taken before it, so a
    file that grows between the two cannot slip past.
    """
    oversized = {"custom_nodes": {"x" * (server._MAX_DEPS_MANIFEST_BYTES + 1): {}}}
    patched_async_run("saved", on_spawn=_writes(oversized))

    with pytest.raises(server.ComfyCliError, match="maximum"):
        _workflow_deps("/tmp/flux.json")


def test_workflow_deps_reads_a_manifest_exactly_at_the_ceiling(patched_async_run):
    """…and the ceiling itself is INSIDE the bound, not one byte outside it."""
    pad = "y" * (server._MAX_DEPS_MANIFEST_BYTES - len('{"custom_nodes": {"": {}}}'))
    at_limit = {"custom_nodes": {pad: {}}}
    patched_async_run("saved", on_spawn=_writes(at_limit))

    assert _workflow_deps("/tmp/flux.json") == at_limit


def test_workflow_deps_rejects_an_empty_path(no_spawn):
    """An empty path is a caller mistake, named here rather than by the engine.

    The shared `_guard_workflow_path` cannot catch it — empty is neither
    dash-leading nor oversized — so it would otherwise ride out as
    `--workflow ""`. `run_workflow` guards this the same way.
    """
    with pytest.raises(server.ComfyCliError, match="empty"):
        _workflow_deps("   ")


@pytest.mark.parametrize("workflow_path", ["-flux.json", "--workflow=x"])
def test_workflow_deps_rejects_a_leading_dash_path(workflow_path, no_spawn):
    """Input hygiene shared with `validate_workflow`: a dash-leading `--workflow`
    value reaches comfy-cli as a usage error, and a named one beats that."""
    with pytest.raises(server.ComfyCliError, match="leading '-'"):
        _workflow_deps(workflow_path)


def test_workflow_deps_rejects_an_embedded_nul(no_spawn):
    """A NUL cannot ride in argv at all — ComfyCliError, not subprocess's ValueError."""
    with pytest.raises(server.ComfyCliError, match="embedded NUL"):
        _workflow_deps("/tmp/fl\0ux.json")


def test_workflow_deps_rejects_an_oversized_path(no_spawn):
    """Length is checked ahead of the value guards — see `_guard_workflow_path`."""
    with pytest.raises(server.ComfyCliError, match="exceeds"):
        _workflow_deps("/tmp/" + "f" * argv._MAX_PATH_ARG_LEN)


def test_workflow_deps_cancellation_reaps_the_resolver(patched_async_run, monkeypatch):
    """Cancelling the tool call must kill the resolve, not orphan it.

    This is why the tool rides `_run_comfy_async` at all: on the sync path a
    client's cancel (or disconnect) never reached the worker thread, so the
    `comfy` child and its `cm-cli` grandchild kept fetching Manager's node map
    for up to 300s with nobody waiting. Same proof as `download_model`'s legacy
    fallback: the async runner's `finally` fires on `CancelledError`.
    """
    procs = patched_async_run(hang=True)

    async def drive():
        # Wrap the fixture's fake so the cancel fires at a DETERMINISTIC point —
        # once the child exists. Cancelling on a fixed number of loop turns
        # would race the `to_thread` hop the version guard makes first.
        spawned = asyncio.Event()
        fake_exec = server.asyncio.create_subprocess_exec

        async def notifying_exec(*args, **kwargs):
            proc = await fake_exec(*args, **kwargs)
            spawned.set()
            return proc

        monkeypatch.setattr(server.asyncio, "create_subprocess_exec", notifying_exec)
        task = asyncio.ensure_future(server.workflow_deps("/tmp/flux.json"))
        await spawned.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(drive())

    assert len(procs) == 1
    assert procs[0].killed is True  # the `finally` fired and the tree died
    # And the temp output directory went with it: `CancelledError` propagates
    # through the `with tempfile.TemporaryDirectory(...)`, so nothing is left
    # in the system temp directory on the cancellation path either.
    assert not os.path.exists(os.path.dirname(_output_path(procs[0].cmd)))


def test_workflow_deps_cancel_mid_read_waits_for_the_reader(
    patched_async_run, monkeypatch
):
    """A cancel landing during the manifest read waits the reader THREAD out.

    `asyncio.to_thread` cannot interrupt a worker, so if the tool unwound the
    moment the cancel arrived, `TemporaryDirectory.__exit__` would delete the
    manifest out from under the still-live read — on Windows the open handle
    fails the unlink and `ignore_cleanup_errors=True` silently leaks the
    directory. The tool shields the read and awaits its completion before
    re-raising, so teardown always runs AFTER the thread is done.
    """
    procs = patched_async_run("saved", on_spawn=_writes(_DEPS_MANIFEST))
    release = threading.Event()

    async def drive():
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        real_parse = server._parse_deps_manifest

        def blocking_parse(out_path, plain):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(timeout=30), "the tool never released the reader"
            return real_parse(out_path, plain)

        monkeypatch.setattr(server, "_parse_deps_manifest", blocking_parse)
        task = asyncio.ensure_future(server.workflow_deps("/tmp/flux.json"))
        await entered.wait()
        task.cancel()
        # The reader thread is still parked on `release`: the tool must be
        # blocked waiting it out, not unwound. Give the loop real turns —
        # if the shield-and-wait were missing, the task would finish
        # cancelled within one or two.
        for _ in range(20):
            await asyncio.sleep(0)
        assert not task.done()
        # The manifest is still on disk under the reader — teardown has not
        # raced it. (Off the loop, as ruff's ASYNC240 asks even of tests.)
        assert await asyncio.to_thread(os.path.exists, _output_path(procs[0].cmd))
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(drive())

    # The cancellation still landed, and the temp directory was removed —
    # after the thread finished, not under it.
    assert not os.path.exists(os.path.dirname(_output_path(procs[0].cmd)))


# --- QA 0.8.0: discover was uncallable at its own default ---------------------
# ~63 KB from the CLI, ~109 KB pretty-printed — over a standard 25,000-token cap,
# so the client REJECTED the call outright. `schemas` was ~95% of the payload.

_DISCOVER_PAYLOAD = {
    "version": "1.15.0",
    "capabilities": {"stream": True},
    "schemas": {
        "run": {"name": "run", "title": "Run", "schema": {"x": "y" * 400}},
        "jobs": {"name": "jobs", "title": "Jobs", "schema": {"x": "z" * 400}},
    },
}


def test_discover_default_omits_schema_bodies(patched_run):
    """The default returns an index, not 35 schema bodies."""
    patched_run(envelope(data=_DISCOVER_PAYLOAD))

    result = server.discover()

    assert result["schema_index"] == ["jobs", "run"]
    assert "schemas" not in result
    # The parts that were never the problem survive.
    assert result["capabilities"] == {"stream": True}
    assert result["version"] == "1.15.0"
    # And it says how to get a body.
    assert "discover(command=" in result["hint"]


def test_discover_command_returns_one_schema(patched_run):
    """`command=` fetches a single body — the escape hatch the index points at."""
    patched_run(envelope(data=_DISCOVER_PAYLOAD))

    result = server.discover(command="run")

    assert result["schema"]["name"] == "run"
    assert "jobs" not in json.dumps(result)


def test_discover_unknown_command_lists_the_real_ones(patched_run):
    """A wrong name names the right ones rather than returning empty."""
    patched_run(envelope(data=_DISCOVER_PAYLOAD))

    with pytest.raises(server.ComfyCliError) as exc:
        server.discover(command="nope")

    assert "no schema named 'nope'" in str(exc.value)
    assert "jobs, run" in str(exc.value)


def test_discover_full_surface_is_untouched(patched_run):
    """`schemas_only=False` still returns everything for a client that can take it."""
    patched_run(envelope(data=_DISCOVER_PAYLOAD))

    result = server.discover(schemas_only=False)

    assert "schemas" in result
    assert "schema_index" not in result
