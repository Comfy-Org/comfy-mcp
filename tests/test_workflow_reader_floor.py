"""The 1.30.0 floor on the tools that read a workflow's widget values.

comfy-cli before 1.30.0 walked ``widgets_values`` POSITIONALLY against the node
schema (Comfy-Org/comfy-cli#257, fixed in Comfy-Org/comfy-cli#1204), so a node
whose schema skips a widget -- one marked ``serialize: false``, or the
``control_after_generate`` seed -- shifted every later value one slot left. The
conversion still SUCCEEDED, so the symptom was a prompt nobody wrote carried to
execution under ``ok: true``, not an error anyone could see. That is the whole
reason these tools refuse below the floor rather than tolerate the skew: a wrong
value is silent, and silence is not a failure mode this server can absorb.

The floor is per-VERB. The two workflow tools that do NOT read a widget value
stay usable on 1.14.0, and this file pins that exemption too -- widening the
gate later would be a regression, not a tightening.
"""

from __future__ import annotations

import asyncio

import pytest

from comfy_mcp import server

FLOOR = (1, 30, 0)
BELOW = (1, 29, 0)


def _pin(monkeypatch, version: tuple[int, int, int] | None) -> None:
    """Pin the version the per-verb floor reads, without probing comfy-cli."""
    monkeypatch.setattr(server, "_checked_comfy_version", lambda: version)


# Every tool whose answer depends on a widget VALUE. `set_workflow_slot` and
# `vary_workflow` are here because a misread slot is a slot written into the
# wrong FIELD, which destroys the caller's workflow rather than merely
# misreporting it.
READERS = [
    pytest.param(lambda p: asyncio.run(server.run_workflow(p)), id="run_workflow"),
    pytest.param(server.validate_workflow, id="validate_workflow"),
    pytest.param(server.workflow_models, id="workflow_models"),
    pytest.param(server.list_workflow_slots, id="list_workflow_slots"),
    pytest.param(
        lambda p: server.set_workflow_slot(p, ["6.text=x"]), id="set_workflow_slot"
    ),
    pytest.param(
        lambda p: server.vary_workflow(p, ["3.seed=[1,2]"]), id="vary_workflow"
    ),
]


@pytest.mark.parametrize("call", READERS)
def test_reader_refuses_below_the_floor_without_spawning(call, no_spawn, monkeypatch):
    """The refusal is pre-flight: the bad read never reaches comfy-cli.

    ``no_spawn`` turns any spawn into an assertion failure, so this also proves
    the gate sits before the child -- a version that is merely PRINTED after the
    work happened would still have run the work.
    """
    _pin(monkeypatch, BELOW)

    with pytest.raises(server.ComfyCliError, match="1.30.0") as excinfo:
        call("/tmp/f.json")

    # The message has to name the release to upgrade to AND what is wrong, or
    # the caller's only recourse is to guess. Both halves are asserted because
    # the symptom is non-obvious: nothing ERRORED, the values were wrong.
    assert "widget values" in str(excinfo.value)
    assert "pip install -U comfy-cli" in str(excinfo.value)


@pytest.mark.parametrize("version", [FLOOR, (1, 31, 0), (2, 0, 0)])
def test_floor_admits_the_fixed_release_and_above(version, monkeypatch):
    """At the floor and above, the gate is silent."""
    _pin(monkeypatch, version)

    server._reject_stale_workflow_reader()


@pytest.mark.parametrize("version", [None, (0, 0, 0)])
def test_floor_fails_open_on_a_version_it_cannot_establish(version, monkeypatch):
    """A source build must not lose every workflow tool over an unknown number.

    Same policy as the server-wide floor: fail OPEN on an unreadable
    ``--version``. ``(0, 0, 0)`` is here because it is comfy-cli's unstamped
    placeholder, not a real old release -- though it normally arrives as ``None``
    already, so the gate must survive it either way.
    """
    _pin(monkeypatch, version)

    server._reject_stale_workflow_reader()


def test_floor_unlatches_the_memo_so_an_upgrade_takes_effect(monkeypatch):
    """A refusal has to be recoverable inside the same server process.

    The server-wide floor LATCHES ``_version_checked`` for the life of the
    process, so without the un-latch a user who follows the upgrade advice and
    retries is answered from the memo forever.
    """
    _pin(monkeypatch, BELOW)
    calls: list[int] = []
    monkeypatch.setattr(server, "_invalidate_version_cache", lambda: calls.append(1))

    with pytest.raises(server.ComfyCliError):
        server._reject_stale_workflow_reader()

    assert calls == [1]


def test_a_passing_reader_does_not_unlatch(monkeypatch):
    """Only the refusal path pays for the un-latch; a normal read must not.

    Un-latching on every call would re-probe ``comfy --version`` behind the
    world's back on the hot path of every workflow read.
    """
    _pin(monkeypatch, FLOOR)
    calls: list[int] = []
    monkeypatch.setattr(server, "_invalidate_version_cache", lambda: calls.append(1))

    server._reject_stale_workflow_reader()

    assert calls == []


# The workflow tool this floor deliberately does NOT cover. `workflow_deps`
# reads plugin CLASS NAMES out of the graph and never a widget value, so the
# 1.30.0 fix changes nothing it can observe -- and its spawn path is
# `asyncio.create_subprocess_exec`, which `patched_run` does not fake, so it is
# pinned by its own file (`tests/test_workflow_deps.py`) instead of here.
EXEMPT = [
    pytest.param(server.list_workflow_notes, id="list_workflow_notes"),
]


@pytest.mark.parametrize("call", EXEMPT)
def test_widget_free_workflow_tools_stay_usable_below_the_floor(
    call, patched_run, monkeypatch
):
    """`workflow_deps` reads plugin CLASS NAMES; `list_workflow_notes` reads
    ``widgets_values[0]`` of a Note/MarkdownNote, a node with exactly one widget,
    so no index can shift. Refusing them over a bug they cannot hit would cost a
    caller a working tool for nothing.
    """
    _pin(monkeypatch, BELOW)
    calls = patched_run()

    call("/tmp/f.json")

    assert calls, "the call still reached comfy-cli"
