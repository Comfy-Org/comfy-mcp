"""Tests for the template tools — the search -> fetch -> run_workflow on-ramp.

These lock in the passthrough argv (global flags before the subcommand, same
rule the wrapper enforces) and the behaviors ``search_templates`` owns on top of
comfy-cli's real ``templates ls`` payload:

1. comfy-cli emits ``{total_in_gallery, matched, shown, filters, rows: [...]}`` —
   the row list is keyed ``rows`` (verified against comfy-cli
   ``comfy_cli/command/templates.py`` ``ls_cmd``). ``search_templates`` filters
   ``rows`` client-side (free-text ``query`` the CLI has no flag for), forwards
   the CLI's own ``--tag/--type/--model/--provider`` gallery filters, drops
   API-tagged rows on ``exclude_api``, and pages via ``limit``/``offset``.
2. A payload with no ``rows`` list is a shape drift -> raise, never a raw dump.
3. ``fetch_template`` returns ``{"path": <ABSOLUTE path>, "local_check": {...}}``
   — the path for ``run_workflow``, and the cross-check of the template against
   the live local ``object_info`` (``get_template`` reports the same block).
"""

from __future__ import annotations

import os

import pytest
from conftest import envelope

from comfy_mcp import argv, instructions, server

# A representative slice of the real comfy-cli `templates ls` payload shape.
ROWS = [
    {
        "name": "image_to_image",
        "title": "Image to Image",
        "output_type": "image",
        "category_title": "Image",
        "tags": [],
        "models": ["SD1.5"],
        "providers": [],
        "description": "Basic image to image starter.",
    },
    {
        "name": "flux_i2i",
        "title": "Flux I2I",
        "output_type": "image",
        "category_title": "Image",
        "tags": ["API"],
        "models": ["Flux"],
        "providers": ["Black Forest Labs"],
        "description": "image to image with the Flux API.",
    },
    {
        "name": "seedream_5",
        "title": "Seedream 5",
        "output_type": "image",
        "category_title": "Image",
        "tags": ["API"],
        "models": ["Seedream"],
        "providers": ["ByteDance"],
        "description": "Text to image via Seedream 5.",
    },
    {
        "name": "basic_txt2img",
        "title": "Basic Text to Image",
        "output_type": "image",
        "category_title": "Image",
        "tags": [],
        "models": ["SD1.5"],
        "providers": [],
        "description": "Simple prompt to picture.",
    },
    {
        "name": "clip_maker",
        "title": "Clip Maker",
        "output_type": "video",
        "category_title": "Video",
        "tags": [],
        "models": ["Wan"],
        "providers": [],
        "description": "Make short clips from a prompt.",
    },
]


def _payload(rows=None) -> dict:
    rows = ROWS if rows is None else rows
    return {
        "total_in_gallery": 558,
        "matched": len(rows),
        "shown": len(rows),
        "filters": {
            "type": None,
            "category": None,
            "tag": None,
            "model": None,
            "provider": None,
            "name": None,
        },
        "rows": rows,
    }


def _patch_ls(monkeypatch, rows=None):
    """Make `_run_comfy` return the real-shape payload directly (filter-logic tests)."""
    monkeypatch.setattr(server, "_run_comfy", lambda *a, **k: _payload(rows))


def _rows(result) -> list[dict]:
    return result["rows"]


def _names(result) -> list[str]:
    return [r["name"] for r in _rows(result)]


def test_search_templates_argv_and_empty_query_pages(patched_run):
    """Passthrough `comfy --json --where local templates ls`; empty query = first page + total."""
    calls = patched_run(envelope(data=_payload()))

    result = server.search_templates()

    cmd = calls[0]["cmd"]
    assert cmd[1:4] == ["--json", "--where", "local"]  # global flags first
    assert cmd[4:] == ["templates", "ls"]  # no client-only flags forwarded
    # Empty query never returns the whole catalog: paged + a total count.
    assert result["total"] == len(ROWS)
    assert result["offset"] == 0
    assert result["shown"] == len(ROWS)  # fixture is smaller than the default limit


def test_search_templates_compact_projection(monkeypatch):
    """Listing rows stay slim, but carry the paid-vs-local discriminators.

    ``tags`` and ``category_title`` are IN the projection on purpose: the
    gallery titles a paid ``API`` template and its free open-source sibling
    identically ("MiniMax H3: Text to Video", twice), so a listing without
    them left an agent unable to tell the routes apart and steered users into
    the paid one. ``api`` rides alongside as a DERIVED boolean — the one bit
    of ``tags`` a caller can read without scanning the list itself. The heavy
    fields (``models``/``providers``) still live in ``get_template(name)``
    only.
    """
    _patch_ls(monkeypatch)
    row = _rows(server.search_templates())[0]
    assert set(row) == {
        "name",
        "title",
        "description",
        "output_type",
        "tags",
        "category_title",
        "api",
    }
    assert "models" not in row and "providers" not in row


def test_search_templates_identical_titles_stay_distinguishable(monkeypatch):
    """The MiniMax H3 shape: same title twice, told apart only by tags/category.

    Regression — with the discriminators stripped from the rows, agents built
    graphs on the paid partner template and told users "the only H3 path is
    the API node" while the free open-source row sat in the same result page.
    """
    h3_pair = [
        {
            "name": "video_minimax_h3_t2v",
            "title": "MiniMax H3: Text to Video",
            "output_type": "video",
            "category_title": "Video",
            "tags": [],
            "models": ["MiniMax H3"],
            "providers": [],
            "description": "Open-source MiniMax H3 text to video.",
        },
        {
            "name": "api_minimax_h3_t2v",
            "title": "MiniMax H3: Text to Video",
            "output_type": "video",
            "category_title": "Video API",
            "tags": ["API"],
            "models": ["MiniMax H3"],
            "providers": ["MiniMax"],
            "description": "MiniMax H3 text to video via the hosted API.",
        },
    ]
    _patch_ls(monkeypatch, rows=h3_pair)

    rows = _rows(server.search_templates("minimax h3"))

    assert len(rows) == 2
    by_name = {r["name"]: r for r in rows}
    assert by_name["video_minimax_h3_t2v"]["tags"] == []
    assert by_name["api_minimax_h3_t2v"]["tags"] == ["API"]
    assert by_name["video_minimax_h3_t2v"]["category_title"] == "Video"
    assert by_name["api_minimax_h3_t2v"]["category_title"] == "Video API"
    assert by_name["video_minimax_h3_t2v"]["api"] is False
    assert by_name["api_minimax_h3_t2v"]["api"] is True
    # And the free sibling is isolable without eyeballing tags at all.
    free = _rows(server.search_templates("minimax h3", exclude_api=True))
    assert [r["name"] for r in free] == ["video_minimax_h3_t2v"]


def test_instructions_carry_the_dual_route_guidance():
    """The dual-route bullet behind the ask-first behavior still exists.

    Tripwire in the ``test_routing_instructions.py`` style: the guidance is
    prose, so no functional test notices it disappearing. Keyed on the
    load-bearing facts — identical titles, check-both-routes-first, ask the
    user, and no cross-route parameter limits — rather than whole sentences.
    """
    flat = " ".join(instructions.INSTRUCTIONS.split())
    assert "identical titles" in flat
    assert "check BOTH routes" in flat
    assert "ASK the user which they want" in flat
    assert "never read parameter limits across routes" in flat
    # The example that motivated the bullet, so the next H3-style QA round can
    # find this guidance by searching the constant.
    assert "MiniMax H3" in flat


def test_search_templates_rows_flag_api_templates(monkeypatch):
    """`api` is true exactly for the API-tagged rows, matched case-insensitively.

    Without it the projection stripped `tags` and two templates with identical
    titles (`api_minimax_h3_t2v` / `video_minimax_h3_t2v` in the real gallery)
    were indistinguishable in results — so an agent could recommend the paid one
    while reporting no free version exists.
    """
    rows = [
        {"name": "local_one", "title": "T", "output_type": "image", "tags": []},
        {"name": "paid_upper", "title": "T", "output_type": "image", "tags": ["API"]},
        # comfy-cli passes gallery tags through verbatim, so the case is the
        # gallery's to choose — the same predicate `exclude_api` uses folds it.
        {"name": "paid_lower", "title": "T", "output_type": "image", "tags": ["api"]},
        {"name": "paid_mixed", "title": "T", "output_type": "image", "tags": ["Api"]},
        # A row with no `tags` key at all is local, not a KeyError.
        {"name": "no_tags", "title": "T", "output_type": "image"},
        # `tags` present but null, and a non-string item, are both tolerated.
        {"name": "null_tags", "title": "T", "output_type": "image", "tags": None},
        {"name": "odd_tags", "title": "T", "output_type": "image", "tags": [None, 7]},
        # `tags` not a LIST at all — the shapes that decide the whole call, since
        # the flag is derived for every row of a default page. A bare string
        # must NOT iterate into its characters (`"API"` -> `A`/`P`/`I`, each a
        # str, none equal to "api" — an accidental False on a row that says
        # otherwise), and a number must not raise TypeError mid-listing.
        {"name": "str_tags", "title": "T", "output_type": "image", "tags": "API"},
        {"name": "num_tags", "title": "T", "output_type": "image", "tags": 7},
        {"name": "bool_tags", "title": "T", "output_type": "image", "tags": True},
        {"name": "dict_tags", "title": "T", "output_type": "image", "tags": {"api": 1}},
        # A tuple IS a sequence of tags — tolerated, not drift.
        {"name": "tuple_tags", "title": "T", "output_type": "image", "tags": ("API",)},
    ]
    _patch_ls(monkeypatch, rows)

    flags = {r["name"]: r["api"] for r in _rows(server.search_templates())}
    assert flags == {
        "local_one": False,
        "paid_upper": True,
        "paid_lower": True,
        "paid_mixed": True,
        "no_tags": False,
        "null_tags": False,
        "odd_tags": False,
        # Undecodable `tags` report False — the same answer `exclude_api` gives
        # such a row (it keeps it), so the flag can never contradict the filter.
        # The point is that the call SURVIVES them, not that False is evidence
        # the template is free; `get_template(name)` has the real `tags`.
        "str_tags": False,
        "num_tags": False,
        "bool_tags": False,
        "dict_tags": False,
        "tuple_tags": True,
    }
    assert all(isinstance(v, bool) for v in flags.values())


def test_search_templates_exclude_api_page_is_all_api_false(monkeypatch):
    """The flag and the filter read the same tag, so they can never disagree.

    `exclude_api=True` drops the API rows; whatever survives must therefore
    report `api: false`. A second copy of the tag test is what would let these
    two drift apart.
    """
    _patch_ls(monkeypatch)
    kept = _rows(server.search_templates(exclude_api=True))
    assert kept and all(r["api"] is False for r in kept)


def test_search_templates_survives_a_drifted_tags_value_on_every_path(monkeypatch):
    """A row with a non-list `tags` cannot take down a listing, a filter or a query.

    Three readers walk `tags`: the projected `api` flag (every default call),
    `exclude_api`'s filter, and `_template_matches`' free-text search — which
    also walks `models`. All three go through one drift-tolerant accessor, so a
    single junk row degrades to "no tags on this row" instead of raising
    `TypeError` and failing the whole call for the 557 good rows beside it.
    """
    rows = [
        {"name": "good", "title": "Good", "output_type": "image", "tags": ["API"]},
        {
            "name": "junk",
            "title": "Junk",
            "output_type": "image",
            "tags": 7,
            "models": 9,
        },
    ]
    _patch_ls(monkeypatch, rows)

    assert _names(server.search_templates()) == ["good", "junk"]
    assert _names(server.search_templates(exclude_api=True)) == ["junk"]
    # The query still matches on the fields that ARE readable (name/title), and
    # a tags/models-only query simply misses the junk row rather than raising.
    assert _names(server.search_templates(query="junk")) == ["junk"]
    assert _names(server.search_templates(query="API")) == ["good"]


def test_search_templates_query_narrows_reported_cases(monkeypatch):
    """The two dogfooding queries return only their matches, not the whole catalog."""
    _patch_ls(monkeypatch)

    i2i = server.search_templates("image to image")
    assert set(_names(i2i)) == {"image_to_image", "flux_i2i"}
    assert i2i["total"] == 2

    seedream = server.search_templates("seedream 5")
    assert _names(seedream) == ["seedream_5"]

    # Case-insensitive, and a miss returns an empty page (not the fallback dump).
    assert _names(server.search_templates("IMAGE TO IMAGE")) == [
        "image_to_image",
        "flux_i2i",
    ]
    assert server.search_templates("no-such-template")["total"] == 0


def test_search_templates_query_hits_tags_and_models_not_output_type(monkeypatch):
    """Query matches tags/models list items, but never the output_type field."""
    _patch_ls(monkeypatch)

    # "wan" only appears in clip_maker's models list.
    assert _names(server.search_templates("wan")) == ["clip_maker"]
    # "seedream" appears in seedream_5's models (and name/title).
    assert "seedream_5" in _names(server.search_templates("seedream"))
    # "video" is ONLY clip_maker's output_type -> deliberately NOT matched,
    # otherwise query="image" would hit output_type on hundreds of rows.
    assert server.search_templates("video")["total"] == 0


def test_search_templates_pagination(monkeypatch):
    """limit/offset page the filtered rows deterministically; total is stable."""
    _patch_ls(monkeypatch)

    first = server.search_templates(limit=2, offset=0)
    assert _names(first) == ["image_to_image", "flux_i2i"]
    assert first["total"] == len(ROWS) and first["offset"] == 0 and first["shown"] == 2

    second = server.search_templates(limit=2, offset=2)
    assert _names(second) == ["seedream_5", "basic_txt2img"]
    assert second["offset"] == 2

    tail = server.search_templates(limit=2, offset=4)
    assert _names(tail) == ["clip_maker"]  # last partial page
    assert server.search_templates(limit=2, offset=100)["rows"] == []  # past the end


def test_search_templates_forwards_gallery_filters(patched_run):
    """tag/type/model/provider become the corresponding `templates ls` flags."""
    calls = patched_run(envelope(data=_payload()))

    server.search_templates(
        tag="API", type="image", model="Flux", provider="Black Forest Labs"
    )

    assert calls[0]["cmd"][4:] == [
        "templates",
        "ls",
        "--tag",
        "API",
        "--type",
        "image",
        "--model",
        "Flux",
        "--provider",
        "Black Forest Labs",
    ]


def test_search_templates_runnable_only_adds_flag_and_widens_timeout(patched_run):
    """`runnable_only` appends `--runnable` and gives the slow first fetch 300s."""
    calls = patched_run(envelope(data=_payload()))

    server.search_templates(runnable_only=True)

    assert calls[0]["cmd"][4:] == ["templates", "ls", "--runnable"]
    assert calls[0]["timeout"] == 300.0


def test_search_templates_without_runnable_only_keeps_default_timeout(patched_run):
    """The flag is opt-in: a plain listing stays on the 60s cap and omits `--runnable`."""
    calls = patched_run(envelope(data=_payload()))

    server.search_templates()

    assert "--runnable" not in calls[0]["cmd"]
    assert calls[0]["timeout"] == 60.0


def test_search_templates_runnable_only_still_narrows_by_query(monkeypatch):
    """`query` filtering applies on top of the runnable-filtered payload.

    comfy-cli does the `--runnable` narrowing server-side; `query` is the
    client-side free-text pass this tool owns, and it must still run over
    whatever rows came back.
    """
    # `_patch_ls` stands in for the `--runnable` server-side result.
    _patch_ls(monkeypatch)

    narrowed = server.search_templates("clip", runnable_only=True)
    assert _names(narrowed) == ["clip_maker"]


_NO_RUNNABLE_USAGE = (
    "Usage: comfy templates ls [OPTIONS]\n"
    "Try 'comfy templates ls --help' for help.\n"
    "Error: No such option: --runnable"
)


def test_search_templates_runnable_only_names_a_missing_flag(patched_run):
    """A comfy-cli without `--runnable` gets an upgrade error, never the unfiltered gallery.

    The upgrade hint has to name a VERSION. `pip install -U comfy-cli`, which is
    what this asserted until 2026-11-18, is only an instruction while no release
    carries the flag — the install it talks to is already the newest one, so an
    agent that ran it and retried got the same error forever. comfy-cli 1.27.0
    carries `--runnable`, so the bound is sayable and the hint says it.
    """
    calls = patched_run("", returncode=2, stderr=_NO_RUNNABLE_USAGE)

    with pytest.raises(server.ComfyCliError, match="no `--runnable` filter") as ei:
        server.search_templates(runnable_only=True)

    message = str(ei.value)
    assert f"comfy-cli>={server._MIN_RUNNABLE_COMFY_CLI_STR}" in message
    assert "pip install --upgrade" in message
    assert len(calls) == 1  # no unfiltered re-ask


def test_search_templates_runnable_only_keeps_a_caller_forged_phrase_raw(patched_run):
    """A filter value that spells the parser's phrase cannot fake the version gap."""
    forged = "No such option: --runnable"
    patched_run("", returncode=2, stderr=f"Error: Invalid value for '--tag': {forged}")

    with pytest.raises(server.ComfyCliError) as ei:
        server.search_templates(tag=forged, runnable_only=True)

    assert "no `--runnable` filter" not in str(ei.value)


def test_search_templates_runnable_only_reports_no_unmatched_words(monkeypatch):
    """An empty runnable page names no dead words: they may match a non-runnable row."""
    _patch_ls(monkeypatch)

    result = server.search_templates("zzzz", runnable_only=True)

    assert result["total"] == 0
    assert "unmatched_query_words" not in result
    assert "hint" not in result


def test_search_templates_runnable_only_notes_a_configured_remote(
    patched_run, monkeypatch
):
    """`comfy templates` takes no --host: the runnable verdict is comfy-cli's own resolved ComfyUI."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    patched_run(envelope(data=_payload()))

    note = server.search_templates(runnable_only=True)["comfy_target_note"]

    assert (note["host"], note["port"], note["source"]) == (
        "gpu.example",
        9001,
        "COMFYUI_URL",
    )
    assert "comfy templates" in note["note"]
    # A plain listing is gallery metadata, not a verdict about any install.
    patched_run(envelope(data=_payload()))
    assert "comfy_target_note" not in server.search_templates()


def test_search_templates_exclude_api(monkeypatch):
    """exclude_api drops every row whose tags include `API` (case-insensitive)."""
    _patch_ls(monkeypatch)

    kept = server.search_templates(exclude_api=True)
    names = _names(kept)
    assert "flux_i2i" not in names and "seedream_5" not in names
    assert set(names) == {"image_to_image", "basic_txt2img", "clip_maker"}
    assert kept["total"] == 3

    # The fixture tags are upper-case; a lower-case one drops just the same.
    lowered = [dict(r, tags=[t.lower() for t in r["tags"]]) for r in ROWS]
    _patch_ls(monkeypatch, lowered)
    assert set(_names(server.search_templates(exclude_api=True))) == set(names)


def test_search_templates_bad_shape_raises(monkeypatch):
    """A payload with no `rows` list is a shape drift -> raise, never a raw dump."""
    monkeypatch.setattr(server, "_run_comfy", lambda *a, **k: {"count": 2})
    with pytest.raises(server.ComfyCliError, match="rows"):
        server.search_templates("flux")

    # A bare list (an older/other shape) is likewise rejected, not returned.
    monkeypatch.setattr(server, "_run_comfy", lambda *a, **k: ["flux_dev"])
    with pytest.raises(server.ComfyCliError, match="rows"):
        server.search_templates()


def test_search_templates_non_dict_rows_raise(monkeypatch):
    """Non-dict rows are shape drift -> raise loudly, never silently dropped.

    Silently filtering them would undercount `total` and vanish templates, which
    contradicts the loud-fail guard the rest of the function is built around.
    """
    monkeypatch.setattr(
        server, "_run_comfy", lambda *a, **k: _payload(rows=ROWS[:1] + ["bare-string"])
    )
    with pytest.raises(server.ComfyCliError, match="not objects"):
        server.search_templates()


def test_search_templates_rejects_leading_dash_filter_values(monkeypatch):
    """A filter value starting with '-' is rejected before it reaches comfy-cli argv."""
    _patch_ls(monkeypatch)
    for kwargs in (
        {"tag": "--foo"},
        {"type": "-x"},
        {"model": "--bar"},
        {"provider": "-p"},
    ):
        with pytest.raises(server.ComfyCliError, match="leading '-'"):
            server.search_templates(**kwargs)


def test_search_templates_rejects_embedded_nul_filter_values(monkeypatch):
    """A NUL surfaces as ComfyCliError, not subprocess's bare ValueError."""
    _patch_ls(monkeypatch)
    for kwargs in (
        {"tag": "a\0"},
        {"type": "a\0"},
        {"model": "a\0"},
        {"provider": "a\0"},
    ):
        with pytest.raises(server.ComfyCliError, match="embedded NUL"):
            server.search_templates(**kwargs)


def test_search_templates_negative_limit_raises(monkeypatch):
    """A negative limit is a caller typo -> raise, not a silently-empty page."""
    _patch_ls(monkeypatch)
    with pytest.raises(server.ComfyCliError, match="limit"):
        server.search_templates(limit=-1)


def test_search_templates_limit_capped(monkeypatch):
    """An oversized limit is clamped so the response can't blow the tool-output cap."""
    big = [
        dict(ROWS[0], name=f"t{i}") for i in range(server._TEMPLATE_LIST_MAX_LIMIT + 50)
    ]
    monkeypatch.setattr(server, "_run_comfy", lambda *a, **k: _payload(rows=big))

    result = server.search_templates(limit=10_000)
    assert result["total"] == len(big)  # total still reports the full match count
    assert result["shown"] == server._TEMPLATE_LIST_MAX_LIMIT  # page is capped


def test_get_template_argv(patched_run):
    """Passthrough: `comfy --json --where local templates show <name>`."""
    calls = patched_run(envelope(data={"name": "flux_dev", "nodes": 12}))

    result = server.get_template("flux_dev", check_local=False)

    assert calls[0]["cmd"][4:] == ["templates", "show", "flux_dev"]
    # The metadata rides through untouched; only `local_check` is added.
    assert {k: v for k, v in result.items() if k != "local_check"} == {
        "name": "flux_dev",
        "nodes": 12,
    }
    assert result["local_check"] == {
        "checked": False,
        "reason": "not_requested",
        "summary": "not checked against your ComfyUI install (check_local=False).",
    }
    assert len(calls) == 1  # `check_local=False` costs exactly one call


def test_get_template_returns_drifted_payload_untouched(monkeypatch):
    """A non-dict `templates show` payload has nowhere to attach a check."""
    monkeypatch.setattr(server, "_run_comfy", lambda *a, **k: ["not", "a", "dict"])
    assert server.get_template("flux_dev") == ["not", "a", "dict"]


# `get_template` / `fetch_template` leading-dash + NUL rejection is covered by
# `test_get_template_rejects_option_like_name`,
# `test_fetch_template_rejects_option_like_name_and_out_path` and
# `test_template_tools_reject_embedded_nul` below (landed on main in #86).


def test_fetch_template_argv_and_returns_abspath(patched_run, tmp_path):
    """Passthrough argv is `templates fetch <name> --out <path>`; returns the abs path."""
    calls = patched_run(envelope(data=None))

    out = tmp_path / "flux.json"
    result = server.fetch_template("flux_dev", str(out), check_local=False)

    assert calls[0]["cmd"][4:] == ["templates", "fetch", "flux_dev", "--out", str(out)]
    assert result["path"] == str(out)  # tmp_path is already absolute
    assert os.path.isabs(result["path"])
    assert result["local_check"]["reason"] == "not_requested"
    assert len(calls) == 1  # no validate call when the check is skipped


def test_fetch_template_checks_the_configured_catalog(
    monkeypatch, patched_run, tmp_path
):
    monkeypatch.setenv("COMFYUI_HOST", "localhost")
    monkeypatch.setenv("COMFYUI_PORT", "9001")
    calls = patched_run(envelope(data={"valid": True, "errors": []}))
    out = tmp_path / "flux.json"

    result = server.fetch_template("flux_dev", str(out))

    assert calls[0]["cmd"][4:] == ["templates", "fetch", "flux_dev", "--out", str(out)]
    assert calls[1]["cmd"][4:] == [
        "validate",
        "--workflow",
        str(out),
        "--host",
        "localhost",
        "--port",
        "9001",
    ]
    assert result["local_check"]["runnable"] is True


@pytest.mark.parametrize("tool", ["fetch", "get"])
@pytest.mark.parametrize("outcome", ["unavailable", "missing_nodes"])
@pytest.mark.parametrize(
    "target_env, target_flags",
    [
        ({}, []),
        (
            {"COMFYUI_URL": "http://gpu.example:9001"},
            [],
        ),
        (
            {"COMFYUI_HOST": "[2001:db8::1]", "COMFYUI_PORT": "9002"},
            [],
        ),
        (
            {"COMFYUI_HOST": "127.0.0.1"},
            ["--host", "127.0.0.1", "--port", "8188"],
        ),
    ],
    ids=["local", "url", "ipv6-host", "explicit-loopback"],
)
def test_template_repair_guidance_follows_the_checked_target(
    monkeypatch, patched_run, tmp_path, tool, outcome, target_env, target_flags
):
    """Both entry points relay repair advice for the catalog they actually checked."""
    for name, value in target_env.items():
        monkeypatch.setenv(name, value)
    finding = {"node_id": "12", "code": "missing_node_type", "message": "missing Foo"}
    response = (
        envelope(ok=False, error={"code": "cql_no_graph", "message": "no object_info"})
        if outcome == "unavailable"
        else envelope(ok=False, data=_report(valid=False, errors=[finding]))
    )
    validation_batches = []

    def after_fetch(cmd):
        # Keep the shared spawn fixture for both replies: template fetch succeeds,
        # then the real validation wrapper unwraps the failure envelope.
        if cmd[4:6] == ["templates", "fetch"]:
            validation_batches.append(patched_run(response, returncode=1))

    template_calls = patched_run(envelope(data={}), on_spawn=after_fetch)
    if tool == "fetch":
        out = tmp_path / "flux.json"
        result = server.fetch_template("flux_dev", str(out))
        assert result["path"] == str(out)
    else:
        result = server.get_template("flux_dev")

    assert len(template_calls) == (1 if tool == "fetch" else 2)
    assert all(call["cmd"][4] == "templates" for call in template_calls)
    assert len(validation_batches) == 1
    assert len(validation_batches[0]) == 1
    cmd = validation_batches[0][0]["cmd"]
    assert cmd[4:6] == ["validate", "--workflow"]
    assert cmd[7:] == target_flags  # No lifecycle/update child was spawned.
    check = result["local_check"]
    summary = check["summary"]
    if outcome == "unavailable":
        assert check["checked"] is False
        assert check["reason"] == "check_unavailable"
        assert "runnable" not in check
        assert "cql_no_graph" in summary
        if target_flags:
            assert "Start ComfyUI on the configured target" in summary
        elif target_env:
            assert "Start ComfyUI locally using your usual launch method" in summary
        else:
            assert summary.split("Details: ", 1)[0] == (
                "could not check this template against your ComfyUI install "
                "(the live node catalog was unreachable — the server may not be "
                "running). The template was still written. Start ComfyUI with "
                "`launch_comfyui`, then re-check with "
                "`validate_workflow(workflow_path=...)`. "
            )
    else:
        assert check["checked"] is True
        assert check["runnable"] is False
        assert check["error_count"] == 1
        assert check["errors"] == ["node 12: missing Foo"]
        if target_flags:
            assert (
                "Update ComfyUI and its custom nodes on the configured target"
                in summary
            )
        elif target_env:
            assert (
                "Update ComfyUI and its custom nodes locally using your usual update method"
                in summary
            )
        else:
            assert summary == (
                "1 problem(s): this template needs a node class or an input option "
                "your ComfyUI install does not have — a template served from the "
                "gallery can be newer than your install. Update ComfyUI and its "
                "custom nodes (`update_comfyui`), or pick another template. "
                "First: node 12: missing Foo"
            )
    if target_env:
        assert "launch_comfyui" not in summary
        assert "update_comfyui" not in summary


@pytest.mark.parametrize("tool", ["fetch", "get"])
def test_template_local_success_does_not_validate_remote_target(
    monkeypatch, patched_run, tmp_path, tool
):
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    calls = patched_run(envelope(data={"valid": True, "errors": []}))
    result = (
        server.fetch_template("flux_dev", str(tmp_path / "flux.json"))
        if tool == "fetch"
        else server.get_template("flux_dev")
    )
    check = result["local_check"]
    assert check["checked"] is True
    assert check["runnable"] is True
    assert "configured non-loopback target was not checked" in check["summary"]
    assert "comfy-cli's local catalog" in check["summary"]
    assert all("--host" not in call["cmd"] for call in calls)


@pytest.mark.parametrize("url", ["https://gpu.example", "http://[2001:db8::1"])
def test_template_bad_target_does_not_recommend_local_repair(
    monkeypatch, patched_run, url
):
    monkeypatch.setenv("COMFYUI_URL", url)
    calls = patched_run()

    check = server._local_template_check("workflow.json")

    assert calls == []
    assert check["checked"] is False
    assert check["reason"] == "check_unavailable"
    assert "COMFYUI_URL" in check["summary"]
    assert "launch_comfyui" not in check["summary"]
    assert "update_comfyui" not in check["summary"]


def test_fetch_template_resolves_relative_path(patched_run):
    """A relative out_path is returned as an absolute path (ready for run_workflow)."""
    calls = patched_run(envelope(data=None))
    result = server.fetch_template("flux_dev", "flux.json", check_local=False)
    assert result["path"] == os.path.abspath("flux.json")
    assert os.path.isabs(result["path"])
    assert calls[0]["cmd"][-1] == result["path"]


def test_fetch_template_relative_path_follows_comfy_project(
    monkeypatch, patched_run, tmp_path
):
    """With COMFY_PROJECT set, comfy-cli runs there, so a relative out_path lands
    there too. The tool hands comfy-cli that absolute path and returns the same
    one, never one under this server's cwd."""
    monkeypatch.setenv("COMFY_PROJECT", str(tmp_path))
    calls = patched_run(envelope(data=None))

    result = server.fetch_template("flux_dev", "flux.json", check_local=False)

    expected = os.path.join(os.path.realpath(str(tmp_path)), "flux.json")
    assert os.path.realpath(result["path"]) == expected
    assert calls[0]["cmd"][-1] == result["path"]


def test_fetch_template_expands_home(monkeypatch, patched_run, tmp_path):
    """`~` is expanded before the spawn, so path and --out agree."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    calls = patched_run(envelope(data=None))

    result = server.fetch_template("flux_dev", "~/flux.json", check_local=False)

    # _expand_home keeps the caller's separator, so expect "/" on every OS.
    assert result["path"] == str(tmp_path) + "/flux.json"
    assert calls[0]["cmd"][-1] == result["path"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX HOME semantics")
def test_fetch_template_empty_home_keeps_project_anchor(
    monkeypatch, patched_run, tmp_path
):
    """An empty POSIX HOME makes expanduser("~") return "/", which would turn
    `~/flux.json` into `//flux.json` and drop the project root. The `~/` prefix
    stays a literal relative name under the project root instead."""
    monkeypatch.setenv("HOME", "")
    monkeypatch.setenv("COMFY_PROJECT", str(tmp_path))
    calls = patched_run(envelope(data=None))

    result = server.fetch_template("flux_dev", "~/flux.json", check_local=False)

    assert os.path.realpath(result["path"]) == os.path.join(
        os.path.realpath(str(tmp_path)), "~", "flux.json"
    )
    assert calls[0]["cmd"][-1] == result["path"]


def test_fetch_template_does_not_expand_tilde_name(monkeypatch, patched_run, tmp_path):
    """`~name` is a literal relative name under the project root, not a user's home."""
    monkeypatch.setenv("COMFY_PROJECT", str(tmp_path))
    calls = patched_run(envelope(data=None))

    result = server.fetch_template("flux_dev", "~draft.json", check_local=False)

    assert os.path.basename(result["path"]) == "~draft.json"
    assert os.path.realpath(os.path.dirname(result["path"])) == os.path.realpath(
        str(tmp_path)
    )
    assert calls[0]["cmd"][-1] == result["path"]


def test_fetch_template_keeps_dotdot_through_symlink(
    monkeypatch, patched_run, tmp_path
):
    """`link/../x` must reach comfy-cli unnormalized: the kernel resolves `..`
    after following `link`, so collapsing it as text would redirect the write."""
    project = tmp_path / "project"
    other = tmp_path / "other" / "child"
    project.mkdir()
    other.mkdir(parents=True)
    (project / "link").symlink_to(other)
    monkeypatch.setenv("COMFY_PROJECT", str(project))
    calls = patched_run(envelope(data=None))

    out = os.path.join("link", os.pardir, "flux.json")
    result = server.fetch_template("flux_dev", out, check_local=False)

    assert result["path"].endswith(out)
    assert calls[0]["cmd"][-1] == result["path"]
    # The path comfy-cli receives names the symlink target's sibling.
    assert os.path.realpath(os.path.dirname(result["path"])) == os.path.realpath(
        str(tmp_path / "other")
    )


def test_get_template_rejects_option_like_name(monkeypatch):
    """A leading-dash name is refused before any child spawns.

    ``name`` is a bare positional on ``templates show``, so comfy-cli reads a
    dash-leading value as an option rather than the template to show.
    """

    def boom(*a, **k):
        raise AssertionError("no comfy-cli child may be spawned")

    monkeypatch.setattr(server, "_run_comfy", boom)

    with pytest.raises(server.ComfyCliError, match="leading '-'"):
        server.get_template("--help")


def test_fetch_template_rejects_option_like_name_and_out_path(monkeypatch):
    """Both the ``name`` positional and the ``--out`` value are guarded."""

    def boom(*a, **k):
        raise AssertionError("no comfy-cli child may be spawned")

    monkeypatch.setattr(server, "_run_comfy", boom)

    with pytest.raises(server.ComfyCliError, match="leading '-'"):
        server.fetch_template("--help", "/tmp/flux.json")

    # The escape hatch is named in the error, so a genuinely dash-leading
    # filename stays reachable as `./-flux.json`.
    with pytest.raises(server.ComfyCliError, match=r"leading '-'.*\./"):
        server.fetch_template("flux_dev", "--help")


def test_fetch_template_rejects_an_oversized_out_path(no_spawn):
    """An oversized `out_path` is refused before it can reach argv.

    `--out`'s value rides the same argv as everything else, where the OS rejects
    an oversized exec with an `OSError` (`E2BIG`) that `_run_comfy_raw` does not
    convert — its `try` wraps only `communicate()`, not the `Popen(...)` that
    raises. The cap is what turns that into a clean `ComfyCliError`.
    """
    oversized = "/tmp/" + "o" * argv._MAX_PATH_ARG_LEN + ".json"

    with pytest.raises(server.ComfyCliError, match="exceeds") as excinfo:
        server.fetch_template("flux_dev", oversized)

    # Length-not-value: the size check runs ahead of `_reject_option_like` /
    # `_reject_nul`, whose echoes would name the value instead of its size.
    assert oversized not in str(excinfo.value)


def test_fetch_template_reports_a_bad_name_ahead_of_an_oversized_out_path(no_spawn):
    """Size-before-value is a PER-VALUE rule, not a whole-function one.

    `out_path`'s cap sits ahead of `out_path`'s own guards so an oversized path
    is named as a size rather than as a shape. Hoisting it above `name`'s check
    too would make a call with both mistakes report the wrong argument.
    """
    oversized = "/tmp/" + "o" * argv._MAX_PATH_ARG_LEN + ".json"

    with pytest.raises(server.ComfyCliError, match="invalid name") as excinfo:
        server.fetch_template("--help", oversized)

    assert "exceeds" not in str(excinfo.value)


def test_fetch_template_allows_an_out_path_at_the_ceiling(patched_run):
    """The boundary value itself rides through to argv — the cap is generous."""
    calls = patched_run(envelope(data=None))
    at_ceiling = "/tmp/" + "o" * (argv._MAX_PATH_ARG_LEN - len("/tmp/"))
    assert len(at_ceiling) == argv._MAX_PATH_ARG_LEN

    server.fetch_template("flux_dev", at_ceiling, check_local=False)

    assert calls[0]["cmd"][4:] == [
        "templates",
        "fetch",
        "flux_dev",
        "--out",
        at_ceiling,
    ]


def test_template_tools_reject_embedded_nul(monkeypatch):
    """A NUL surfaces as ComfyCliError, not subprocess's bare ValueError."""

    def boom(*a, **k):
        raise AssertionError("no comfy-cli child may be spawned")

    monkeypatch.setattr(server, "_run_comfy", boom)

    for call in (
        lambda: server.get_template("flux\0dev"),
        lambda: server.check_template("flux\0dev"),
        lambda: server.fetch_template("flux\0dev", "/tmp/flux.json"),
        lambda: server.fetch_template("flux_dev", "/tmp/f\0.json"),
    ):
        with pytest.raises(server.ComfyCliError, match="embedded NUL"):
            call()


def test_check_template_argv_and_passes_verdict_through(patched_run):
    """Passthrough: `comfy --json --where local templates check <name>`, 120s cap.

    The verdict is comfy-cli's own — a thin passthrough hands the envelope data
    straight back, adding no logic of its own.
    """
    verdict = {
        "verdict": "missing-models",
        "missing": [
            {"name": "flux1-dev.safetensors", "url": "https://x/flux.safetensors"}
        ],
    }
    calls = patched_run(envelope(data=verdict))

    result = server.check_template("flux_dev")

    assert calls[0]["cmd"][1:4] == ["--json", "--where", "local"]  # global flags first
    assert calls[0]["cmd"][4:] == ["templates", "check", "flux_dev"]
    assert calls[0]["timeout"] == 120.0
    assert result == verdict  # handed back untouched


def test_check_template_rejects_option_like_name(monkeypatch):
    """A leading-dash name is refused before any child spawns (argument injection).

    ``name`` is a bare positional on ``templates check``, so comfy-cli would read
    a dash-leading value as an option rather than the template to check.
    """

    def boom(*a, **k):
        raise AssertionError("no comfy-cli child may be spawned")

    monkeypatch.setattr(server, "_run_comfy", boom)

    with pytest.raises(server.ComfyCliError, match="leading '-'"):
        server.check_template("--help")


def test_check_template_names_a_missing_verb(patched_run):
    """A comfy-cli without `templates check` gets an upgrade error, not Click's dump."""
    patched_run(
        "",
        returncode=2,
        stderr=(
            "Usage: comfy templates [OPTIONS] COMMAND [ARGS]...\n"
            "Error: No such command 'check'."
        ),
    )

    with pytest.raises(server.ComfyCliError, match="check_template unavailable"):
        server.check_template("flux_dev")


def test_check_template_relays_other_failures_raw(patched_run):
    """Any failure but the missing verb keeps comfy-cli's own message."""
    patched_run(
        envelope(ok=False, error={"code": "template_not_found", "message": "nope"}),
        returncode=1,
    )

    with pytest.raises(server.ComfyCliError) as ei:
        server.check_template("flux_dev")

    assert "unavailable" not in str(ei.value)


def test_check_template_notes_a_configured_remote(patched_run, monkeypatch):
    """With a remote configured the verdict says it is about comfy-cli's own resolved ComfyUI."""
    monkeypatch.setenv("COMFYUI_URL", "http://gpu.example:9001")
    verdict = {"verdict": "runnable"}
    patched_run(envelope(data=verdict))

    result = server.check_template("flux_dev")

    assert result["verdict"] == "runnable"
    assert result["comfy_target_note"]["host"] == "gpu.example"
    assert "comfy templates" in result["comfy_target_note"]["note"]
    # comfy-cli resolves that ComfyUI itself, so COMFY_LOCAL_URL can move it
    # off-box: the note must not pin the verdict on this machine.
    assert "COMFY_LOCAL_URL" in result["comfy_target_note"]["note"]


# --- local_check: does the user's install actually support this template? ----
#
# The gallery is served fresh while the install is whatever the user has, so a
# template can reference a node class — or a model option inside one — that this
# ComfyUI does not expose yet. The tools cross-check via `comfy validate` against
# the LIVE object_info and report it; the checks below pin the three outcomes
# that matter, especially the two that must NOT read as "your install can't run
# this": a check that could not run, and a vacuous pass.


def _fake_comfy(monkeypatch, handler):
    """Dispatch `_run_comfy` per subcommand; returns the recorded arg tuples."""
    calls: list[tuple] = []

    def fake(*args, **kwargs):
        calls.append(args)
        return handler(args)

    monkeypatch.setattr(server, "_run_comfy", fake)
    return calls


def _report(*, valid: bool, errors=(), warnings=(), **extra) -> dict:
    """A `comfy validate` payload, shaped like cmdline.py's `validate` emits."""
    return {
        "valid": valid,
        "error_count": len(errors),
        "warning_count": len(warnings),
        "errors": list(errors),
        "warnings": list(warnings),
        **extra,
    }


def test_fetch_template_reports_a_clean_local_check(monkeypatch, tmp_path):
    """A valid workflow: `validate` runs on the written file, verdict is runnable."""
    out = tmp_path / "flux.json"
    calls = _fake_comfy(
        monkeypatch,
        lambda args: (
            _report(valid=True, converted_from_ui=True)
            if args[0] == "validate"
            else None
        ),
    )

    result = server.fetch_template("flux_dev", str(out))

    assert calls[0] == ("templates", "fetch", "flux_dev", "--out", str(out))
    # Checked against the file just written, by absolute path.
    assert calls[1] == ("validate", "--workflow", str(out))
    assert result["path"] == str(out)
    assert result["local_check"]["checked"] is True
    assert result["local_check"]["runnable"] is True
    assert result["local_check"]["error_count"] == 0


def test_fetch_template_warns_when_the_install_lacks_a_model_option(
    monkeypatch, tmp_path
):
    """The reported case: the template names a model key this install has never seen.

    comfy-cli reports an invalid workflow as an envelope whose `ok` mirrors
    `valid` and whose `data` is the full report, so it reaches us as a raised
    `ComfyCliError` carrying that report — the verdict, not a failure to check.
    """
    out = tmp_path / "seedream.json"
    error = {
        "node_id": "12",
        "code": "invalid_enum_value",
        "message": "'seedream-5.0-pro' is not a valid value for input 'model'",
        "suggestions": ["seedream-5.0-lite", "seedream-4.0"],
    }

    def handler(args):
        if args[0] != "validate":
            return None
        raise server.ComfyCliError(
            "comfy validate --workflow x failed [unknown]: ",
            data=_report(valid=False, errors=[error], converted_from_ui=True),
        )

    _fake_comfy(monkeypatch, handler)
    result = server.fetch_template("seedream_5_pro", str(out))

    check = result["local_check"]
    assert check["checked"] is True
    assert check["runnable"] is False
    assert check["error_count"] == 1
    assert check["errors"] == [
        "node 12: 'seedream-5.0-pro' is not a valid value for input 'model' "
        "(this install has: seedream-5.0-lite, seedream-4.0)"
    ]
    assert "update comfyui" in check["summary"].lower()
    # Advisory, never a refusal: the file is still written and still handed back.
    assert result["path"] == str(out)


def test_fetch_template_masks_credentials_in_a_local_check_finding(
    monkeypatch, tmp_path
):
    """A finding quoting a credential-bearing input is masked in `local_check`.

    Same findings, same client, same mask as `validate_workflow`'s own relay:
    the validator quotes the offending widget value, and a workflow input can
    carry userinfo in a URL.
    """
    out = tmp_path / "wf.json"
    error = {
        "node_id": "4",
        "code": "invalid_value",
        "message": "'https://<user>:<pass>@example.invalid/a.safetensors' is not valid",
    }

    def handler(args):
        if args[0] != "validate":
            return None
        raise server.ComfyCliError(
            "comfy validate --workflow x failed [unknown]: ",
            data=_report(valid=False, errors=[error], converted_from_ui=True),
        )

    _fake_comfy(monkeypatch, handler)
    line = server.fetch_template("flux_dev", str(out))["local_check"]["errors"][0]

    assert "<pass>" not in line
    # The mask removes the credential, not the diagnostic.
    assert "example.invalid" in line
    assert line.startswith("node 4: ")


def test_fetch_template_does_not_deny_when_the_check_cannot_run(monkeypatch, tmp_path):
    """No live object_info (ComfyUI down) is `checked: false`, NOT `runnable: false`.

    An unreachable node catalog says nothing about the template. Reporting it as
    an incompatibility would send the user chasing an install problem that may
    not exist.
    """
    out = tmp_path / "flux.json"

    def handler(args):
        if args[0] != "validate":
            return None
        raise server.ComfyCliError(
            "comfy validate --workflow x failed [cql_no_graph]: no object_info",
            code="cql_no_graph",
        )

    _fake_comfy(monkeypatch, handler)
    check = server.fetch_template("flux_dev", str(out))["local_check"]

    assert check == {
        "checked": False,
        "reason": "check_unavailable",
        "summary": check["summary"],
    }
    assert "runnable" not in check
    assert "launch_comfyui" in check["summary"]
    assert "cql_no_graph" in check["summary"]  # the cause survives for the user


def test_fetch_template_does_not_report_a_vacuous_pass(monkeypatch, tmp_path):
    """An un-converted UI-format graph validates zero nodes — not a clean bill.

    Gallery templates are UI exports; a comfy-cli too old to lower one to API
    format emits `non_node_key` warnings, checks nothing, and calls it valid.
    """
    out = tmp_path / "flux.json"
    _fake_comfy(
        monkeypatch,
        lambda args: (
            _report(
                valid=True,
                warnings=[{"code": "non_node_key", "message": "ignored key 'links'"}],
            )
            if args[0] == "validate"
            else None
        ),
    )

    check = server.fetch_template("flux_dev", str(out))["local_check"]

    assert check["checked"] is False
    assert check["reason"] == "workflow_not_converted"


def test_fetch_template_survives_a_drifted_validate_payload(monkeypatch, tmp_path):
    """A payload that is not a validate report is `checked: false`, never a verdict."""
    out = tmp_path / "flux.json"
    _fake_comfy(
        monkeypatch,
        lambda args: {"something": "else"} if args[0] == "validate" else None,
    )

    check = server.fetch_template("flux_dev", str(out))["local_check"]

    assert check["checked"] is False
    assert check["reason"] == "unexpected_payload"


def test_get_template_checks_via_a_scratch_copy_and_cleans_up(monkeypatch):
    """`templates show` has no graph, so the check fetches one — to scratch space."""
    fetched: list[str] = []

    def handler(args):
        if args[0] == "templates" and args[1] == "show":
            return {"template": {"name": "flux_dev"}}
        if args[0] == "templates" and args[1] == "fetch":
            fetched.append(args[4])
            return None
        return _report(valid=True, converted_from_ui=True)

    calls = _fake_comfy(monkeypatch, handler)
    result = server.get_template("flux_dev")

    assert result["template"] == {"name": "flux_dev"}
    assert result["local_check"]["runnable"] is True
    # Fetched to a scratch path (never the caller's cwd) and validated there...
    assert calls[1][:4] == ("templates", "fetch", "flux_dev", "--out")
    assert calls[2][:2] == ("validate", "--workflow")
    assert calls[2][2] == fetched[0]
    # ...and the scratch directory is gone afterwards.
    assert not os.path.exists(os.path.dirname(fetched[0]))


def test_get_template_reports_an_unfetchable_template_as_unchecked(monkeypatch):
    """A failed scratch fetch is a check that did not happen, not a bad template."""

    def handler(args):
        if args[0] == "templates" and args[1] == "show":
            return {"template": {"name": "flux_dev"}}
        raise server.ComfyCliError("template fetch failed [template_fetch_failed]")

    _fake_comfy(monkeypatch, handler)
    check = server.get_template("flux_dev")["local_check"]

    assert check["checked"] is False
    assert check["reason"] == "template_fetch_failed"


# --- QA 0.8.0: search_templates returned confidently wrong results -------------
# The gallery's primary discovery path. A raw case-insensitive substring test
# failed in BOTH directions, and every miss came back as a clean `total: 0` that
# is indistinguishable from "this capability does not exist".

_QA_ROWS = [
    {
        "name": "video_minimax_h3_t2v",
        "title": "MiniMax H3: Text to Video",
        "description": "Open-weights text to video.",
        "tags": [],
        "models": [],
        "output_type": "video",
        "category_title": "Video",
    },
    {
        "name": "image_flux2_text_to_image",
        "title": "Flux2: Text to Image",
        "description": "Basic text to image with Flux2.",
        "tags": [],
        "models": ["flux2_dev_fp8mixed.safetensors"],
        "output_type": "image",
        "category_title": "Image",
    },
]


def test_search_templates_finds_a_title_with_something_in_the_middle(monkeypatch):
    """`MiniMax Text to Video` finds `MiniMax H3: Text to Video`.

    The report's sharpest false negative: it returned 0 while
    `MiniMax H3: Text to Video` returned 2, because a substring test needs the
    typed phrase to be contiguous and the stored title has `H3:` inside it.
    """
    _patch_ls(monkeypatch, _QA_ROWS)

    result = server.search_templates("MiniMax Text to Video")

    assert _names(result) == ["video_minimax_h3_t2v"]
    # Flagged as the widened match, not silently passed off as an exact one.
    assert result["match"] == "all-words"


def test_search_templates_rejects_mid_word_fragments(monkeypatch):
    """`ext to imag` matches nothing — it used to match every `text to image` row."""
    _patch_ls(monkeypatch, _QA_ROWS)

    result = server.search_templates("ext to imag")

    assert result["total"] == 0
    # And it says WHICH word was dead, so the retry is obvious.
    assert result["unmatched_query_words"] == ["ext"]
    assert "ext" in result["hint"]


def test_search_templates_phrase_beats_all_words(monkeypatch):
    """A query that matches as a phrase is not diluted by the all-words fallback."""
    _patch_ls(monkeypatch, _QA_ROWS)

    result = server.search_templates("text to image")

    assert _names(result) == ["image_flux2_text_to_image"]
    # The precise pass answered, so no widening happened.
    assert "match" not in result


def test_search_templates_partial_word_still_works(monkeypatch):
    """`flux` still finds `Flux2` — word-anchored, not whole-word-only."""
    _patch_ls(monkeypatch, _QA_ROWS)

    assert _names(server.search_templates("flux")) == ["image_flux2_text_to_image"]


def test_search_templates_finds_a_weight_filename(monkeypatch):
    """The on-disk weight name routes to the template that loads it.

    Without this there is no route from "what I have on disk" to "what I can
    run": the row's `models` list carries the exact UNET filename.
    """
    _patch_ls(monkeypatch, _QA_ROWS)

    assert _names(server.search_templates("flux2_dev_fp8mixed")) == [
        "image_flux2_text_to_image"
    ]


# --- local_check advice must match the actual failure ------------------------
# Two independent QA passes reported the same thing from opposite directions: a
# first-run user following the documented on-ramp, and an error-quality audit.
# A missing WEIGHT was being answered with "update ComfyUI", which is both wrong
# and expensive — and it contradicted comfy-cli's own hint on the same finding.


def _remedy(codes):
    return server._local_check_remedy([{"code": c} for c in codes])


def test_missing_weights_are_answered_with_download_not_update():
    remedy = _remedy(["no_options_available", "no_options_available"])

    assert "download_model" in remedy
    # The expensive wrong turn must not be suggested at all.
    assert "update_comfyui" not in remedy
    # And it says why, so the user does not go looking for an upgrade anyway.
    assert "will not produce them" in remedy


def test_missing_node_classes_still_recommend_updating():
    remedy = _remedy(["unknown_class_type"])

    assert "update_comfyui" in remedy
    assert "download_model" not in remedy


def test_a_mixed_failure_names_both_fixes():
    remedy = _remedy(["no_options_available", "unknown_class_type"])

    assert "download_model" in remedy
    assert "update_comfyui" in remedy


@pytest.mark.parametrize("mixed", [False, True])
def test_weight_advice_does_not_download_to_the_wrong_install(mixed):
    findings = [{"code": "no_options_available"}]
    if mixed:
        findings.append({"code": "unknown_class_type"})

    remedy = server._local_check_remedy(
        findings,
        update_hint="on the configured target",
        explicit_catalog_target=True,
    )

    assert "Install the weights on the configured target" in remedy
    assert "download_model" not in remedy
    assert "update_comfyui" not in remedy
    if mixed:
        assert "update ComfyUI and its custom nodes on the configured target" in remedy


def test_an_unrecognized_code_keeps_the_conservative_advice():
    """Unknown codes must not silently become 'download a model'."""
    remedy = _remedy(["something_new_upstream"])

    assert "update_comfyui" in remedy
    assert "download_model" not in remedy


def test_instructions_tell_agents_to_title_hand_written_nodes():
    """A hand-written graph carries a `_meta.title` per node; templates win.

    Dragged into ComfyUI, an API-format graph is auto-arranged and each node is
    labelled `_meta.title`, else its generic node-type name — so an untitled
    graph doesn't say what each step does. Its invented class_types are the
    likeliest to be wrong, so it is pre-flighted with `validate_workflow`.
    Tripwire on the load-bearing facts, not whole sentences.
    """
    flat = " ".join(instructions.INSTRUCTIONS.split())
    assert "Hand-writing a workflow" in flat
    assert "`_meta.title` on EVERY node" in flat
    assert "layout is auto-generated" in flat
    assert "`validate_workflow` it before `run_workflow`" in flat
    assert "Prefer `fetch_template` + `set_workflow_slot`" in flat
    assert "generic node-type name" in flat
    # The `run_workflow` description carries the same hint at the call site,
    # and says the title is a canvas label, not a run prerequisite.
    doc = " ".join((server.run_workflow.__doc__ or "").split())
    assert "_meta.title" in doc
    assert "canvas label only, never execution" in doc


# --- a filter must never WIDEN the result (comfy-mcp #221, unlanded since 08-08) -
# `exclude_api=True` on `image to image` returned MORE rows than the same query
# without it, and every extra row was wrong: the filter removed the only phrase
# matches, the phrase pass came back empty, and the all-words fallback then
# matched every `X to Image` row on the word `to`. Reproduced live on `main` at
# 6c43880 before the fix -- 2 correct rows became 11 -- so these are regression
# tests for a defect that shipped, not a hypothetical.

_FILTER_ROWS = [
    {
        "name": "api_i2i_flux",
        "title": "Flux: Image to Image",
        "description": "Paid hosted image to image.",
        "tags": ["API"],
        "models": [],
        "output_type": "image",
        "category_title": "Image",
    },
    {
        "name": "api_i2i_seedream",
        "title": "Seedream: Image to Image",
        "description": "Paid hosted image to image.",
        "tags": ["API"],
        "models": [],
        "output_type": "image",
        "category_title": "Image",
    },
] + [
    {
        "name": f"free_t2i_{i}",
        "title": f"Free Text to Image {i}",
        "description": "Local text to image.",
        "tags": [],
        "models": [],
        "output_type": "image",
        "category_title": "Image",
    }
    for i in range(1, 12)
]


def test_search_templates_exclude_api_cannot_widen_the_result(monkeypatch):
    """The reproduction: `exclude_api` emptied the phrase pass, so no fallback.

    Both phrase matches for `image to image` are API rows, so `exclude_api=True`
    leaves nothing. The honest answer is "nothing matches your filters" -- the
    all-words pass would have returned all eleven `Free Text to Image` rows on
    the word `to`, which is a filter making a result BIGGER.
    """
    _patch_ls(monkeypatch, _FILTER_ROWS)

    result = server.search_templates("image to image", exclude_api=True)

    assert result["total"] == 0
    assert _names(result) == []
    # Not a widened match, because no widening was allowed to happen.
    assert "match" not in result
    # ...and the reply says the filter, not the gallery, emptied it.
    assert result["excluded_api_matches"] == 2
    assert "exclude_api" in result["hint"]
    assert "unmatched_query_words" not in result


def test_search_templates_exclude_api_never_calls_a_brand_word_dead(monkeypatch):
    """`seedream image to image` must not claim `seedream` matched nothing.

    The only row with `seedream` is API-tagged. Computing the dead-word
    vocabulary after `exclude_api` would tell the agent to drop the brand word,
    and dropping it hits the same empty result again.
    """
    _patch_ls(monkeypatch, _FILTER_ROWS)

    result = server.search_templates("seedream image to image", exclude_api=True)

    assert result["total"] == 0
    assert result["excluded_api_matches"] == 1
    assert "unmatched_query_words" not in result


def test_search_templates_exclude_api_rescues_a_free_phrasing_miss_beside_an_api_phrase_match(
    monkeypatch,
):
    """One API row matching the phrase must not cost a free row its rescue.

    API `MiniMax: Text to Video` phrase-matches `MiniMax Text to Video`; free
    `MiniMax H3: Text to Video` is a genuine phrasing miss (one word between).
    With `exclude_api=True` the free row must still come back as all-words.
    """
    _patch_ls(
        monkeypatch,
        [
            _QA_ROWS[0],
            {
                **_QA_ROWS[0],
                "name": "api_minimax_t2v",
                "title": "MiniMax: Text to Video",
                "description": "Hosted MiniMax text to video.",
                "tags": ["API"],
            },
        ],
    )

    result = server.search_templates("MiniMax Text to Video", exclude_api=True)

    assert _names(result) == ["video_minimax_h3_t2v"]
    assert result["match"] == "all-words"


def test_search_templates_exclude_api_rescue_reads_models_items(monkeypatch):
    """The in-order rescue scans ``models`` items, the phrase pass's vocabulary.

    API `Alpha Beta` phrase-matches `alpha beta`; the free row carries the words
    in order only inside one ``models`` item. It must come back, not an empty
    reply claiming no free match.
    """
    free = {
        **_QA_ROWS[0],
        "name": "free_row_one",
        "title": "Unrelated title",
        "description": "Nothing here.",
        "tags": [],
        "models": ["Alpha X Beta"],
    }
    api = {
        **free,
        "name": "api_alpha_beta",
        "title": "Alpha Beta",
        "models": [],
        "tags": ["API"],
    }
    _patch_ls(monkeypatch, [free, api])

    result = server.search_templates("alpha beta", exclude_api=True)

    assert _names(result) == ["free_row_one"]
    assert result["match"] == "all-words"


def test_search_templates_exclude_api_rescue_never_joins_two_fields(monkeypatch):
    """Each field stands alone: words split across title and a tag do not count."""
    free = {
        **_QA_ROWS[0],
        "name": "free_split",
        "title": "Image something",
        "description": "Nothing here.",
        "tags": ["to image"],
        "models": [],
    }
    api = {**free, "name": "api_i2i", "title": "Image to Image", "tags": ["API"]}
    _patch_ls(monkeypatch, [free, api])

    result = server.search_templates("image to image", exclude_api=True)

    assert _names(result) == []
    assert "within the active filters" in result["hint"]


def test_search_templates_without_exclude_api_the_same_query_is_precise(monkeypatch):
    """The control: the filter is what changed the answer, not the query.

    Without it the phrase pass answers with exactly the two img2img rows, so the
    test above is measuring the filter and not a broken phrase pass.
    """
    _patch_ls(monkeypatch, _FILTER_ROWS)

    result = server.search_templates("image to image")

    assert _names(result) == ["api_i2i_flux", "api_i2i_seedream"]
    assert "match" not in result


def test_search_templates_exclude_api_keeps_the_phrasing_rescue(monkeypatch):
    """A PHRASING miss under `exclude_api` still gets the all-words fallback.

    This is the case the cheap fix ("is any filter set? then never fall back")
    gets wrong, and it is a case the tool's own docstring advertises. Nothing
    here carries the phrase `minimax text to video`, filter or no filter, so the
    emptiness is the phrasing's fault rather than `exclude_api`'s and the rescue
    the fallback exists for must still fire.
    """
    _patch_ls(
        monkeypatch,
        [
            _QA_ROWS[0],
            {**_QA_ROWS[0], "name": "api_minimax_h3_t2v", "tags": ["API"]},
        ],
    )

    result = server.search_templates("MiniMax Text to Video", exclude_api=True)

    assert _names(result) == ["video_minimax_h3_t2v"]
    assert result["match"] == "all-words"
