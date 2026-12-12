"""The version scalars and the changelog — the three files LHPC pins to each other.

`dev` starts every cycle by bumping the version, so a patch released from `main` ALWAYS collides
with `dev` on exactly these three. That collision is the one this bot resolves; every other
conflict is a judgement call and goes to a pull request.
"""
from __future__ import annotations

import pytest

from bot.changelog import (
    insert_section,
    merge_back,
    next_patch,
    pin_bullets,
    section_of,
    set_pyproject_version,
    set_version_module,
)
from bot.upstream import Finding
from tests.conftest import run_pins_job

CHANGELOG = """# Changelog

## 0.3.5

- something released

## 0.3.4

- older
"""


def test_next_patch():
    assert next_patch("0.3.5") == "0.3.6"
    assert next_patch("1.0.0") == "1.0.1"
    for bad in ("0.3", "v0.3.5", "0.3.5-rc1", ""):
        with pytest.raises(ValueError):
            next_patch(bad)


def test_a_section_goes_above_the_previous_release_not_at_the_end():
    out = insert_section(CHANGELOG, "0.3.6", ["moved a pin"])
    assert out.index("## 0.3.6") < out.index("## 0.3.5")
    assert out.startswith("# Changelog")
    assert "- moved a pin" in out


def test_a_duplicate_section_is_refused():
    with pytest.raises(ValueError, match="already has a section"):
        insert_section(CHANGELOG, "0.3.5", ["x"])


def test_section_of_reads_back_exactly_that_release():
    out = insert_section(CHANGELOG, "0.3.6", ["one", "two"])
    assert section_of(out, "0.3.6") == "- one\n- two"
    assert section_of(out, "0.3.5") == "- something released"
    assert section_of(out, "9.9.9") == ""


# LHPC `dev` collects a release under `## Unreleased` (with its own Fixed/Changed groups); a bot
# release cut from a `main` that fast-forwarded to such a `dev` carries those items.
DEV_SHAPED = """# Changelog

## Unreleased

Fixed

- a fix dev collected

Changed

- a change dev collected

## 0.3.5

- something released
"""


def test_an_unreleased_section_becomes_the_release_with_the_moves_first():
    out = insert_section(DEV_SHAPED, "0.3.6", ["moved a pin"])
    assert "## Unreleased" not in out
    assert out.startswith("# Changelog\n\n## 0.3.6\n\n- moved a pin\n\nFixed\n")
    assert out.index("## 0.3.6") < out.index("## 0.3.5")
    assert section_of(out, "0.3.5") == "- something released"


def test_the_release_notes_carry_devs_items_and_the_moves():
    notes = section_of(insert_section(DEV_SHAPED, "0.3.6", ["moved a pin"]), "0.3.6")
    assert notes == ("- moved a pin\n\nFixed\n\n- a fix dev collected\n\n"
                     "Changed\n\n- a change dev collected")


def test_version_scalars_move_or_raise():
    assert 'version = "0.3.6"' in set_pyproject_version('version = "0.3.5"\n', "0.3.6")
    assert '__version__ = "0.3.6"' in set_version_module('__version__ = "0.3.5"\n', "0.3.6")
    with pytest.raises(ValueError):
        set_pyproject_version("nothing here\n", "0.3.6")
    with pytest.raises(ValueError):
        set_version_module("nothing here\n", "0.3.6")


DEV = """# Changelog

## 0.4.0

- the next feature, still unreleased

## 0.3.5

- something released
"""


def test_merge_back_keeps_devs_unreleased_section_first():
    out = merge_back(DEV, "- moved a pin", "0.3.6")
    assert out.index("## 0.4.0") < out.index("## 0.3.6") < out.index("## 0.3.5")
    assert "- the next feature, still unreleased" in out
    assert "- moved a pin" in out


def test_merge_back_is_idempotent():
    once = merge_back(DEV, "- moved a pin", "0.3.6")
    assert merge_back(once, "- moved a pin", "0.3.6") == once


def test_bullets_name_the_component_the_range_and_the_consumers():
    f = Finding(key="src/reticulum", track="tag", status="move", current="a" * 40,
                candidate="b" * 40, tag="1.5.3", consumers=("rns", "nomadnet"))
    at_pin = Finding(key="src/other", track="tip", status="at-pin")
    out = pin_bullets([f, at_pin])
    assert out == ["reticulum: aaaaaaaaa -> bbbbbbbbb (1.5.3), used by rns, nomadnet"]


# --------------------------------------------------- R7-3: dev that has NOT opened a new cycle

# The ordinary case, and the one every earlier fixture missed: `dev` has not moved since the last
# release, so its first section is the OLD released one rather than a newer unreleased cycle.
DEV_NOT_MOVED = """# Changelog

## 0.3.14

- openhop-repeater: 47e49e64a -> 4705c99c3

## 0.3.13

- something older
"""


def test_a_patch_lands_above_a_stale_dev_section_not_below_it():
    """R7-3, the live defect. `dev` at 0.3.14, releasing 0.3.15.

    Inserting after the first heading assumed that heading was newer. Here it is older, so the
    file came out `0.3.14, 0.3.15, 0.3.13` — which is what the bot actually opened as PR #4.
    """
    out = merge_back(DEV_NOT_MOVED, "- kiss + bridge", "0.3.15")
    order = [line[3:].strip() for line in out.splitlines() if line.startswith("## ")]
    assert order == ["0.3.15", "0.3.14", "0.3.13"], f"out of order: {order}"
    assert "- openhop-repeater: 47e49e64a -> 4705c99c3" in out, "dev's own section survives"
    assert "- kiss + bridge" in out


def test_a_genuinely_newer_dev_cycle_still_keeps_its_place():
    """The other half: when `dev` really has opened 0.4.0, the patch belongs beneath it. Version
    order says so without the helper needing to know which situation it is in."""
    out = merge_back(DEV, "- moved a pin", "0.3.6")
    order = [line[3:].strip() for line in out.splitlines() if line.startswith("## ")]
    assert order == ["0.4.0", "0.3.6", "0.3.5"], f"out of order: {order}"


def test_a_patch_older_than_everything_goes_last():
    out = merge_back(DEV_NOT_MOVED, "- an old one", "0.3.12")
    order = [line[3:].strip() for line in out.splitlines() if line.startswith("## ")]
    assert order == ["0.3.14", "0.3.13", "0.3.12"], f"out of order: {order}"


def test_merge_back_stays_idempotent_on_the_stale_dev_case():
    once = merge_back(DEV_NOT_MOVED, "- kiss + bridge", "0.3.15")
    assert merge_back(once, "- kiss + bridge", "0.3.15") == once


def test_the_result_always_ends_with_a_newline():
    """The caller reads `dev` through a helper that strips trailing whitespace, so the text
    arriving here has usually already lost its final newline. Preserving that faithfully put
    `\\ No newline at end of file` in every merge-back pull request and left a spurious one-line
    diff for whatever touched the file next. Found by a reviewer reading the live PR."""
    for stripped in (DEV_NOT_MOVED.rstrip(), DEV.rstrip()):
        for version in ("0.3.15", "0.3.6", "0.0.1"):
            out = merge_back(stripped, "- a bullet", version)
            assert out.endswith("\n"), f"{version} on {stripped[:20]!r} lost the final newline"
            assert not out.endswith("\n\n\n"), "and must not gain blank lines instead"


def test_idempotence_survives_a_heading_with_trailing_whitespace():
    """The guard and the insertion must read the file the same way. The guard was a substring
    search for `## <version>\\n` while `HEADING` tolerates trailing spaces, so a heading written
    `## 0.3.15 ` — which the insertion happily counts as 0.3.15 — slipped past it and the section
    was added a second time. Deciding both from the same parse removes the disagreement."""
    once = merge_back(DEV_NOT_MOVED, "- kiss + bridge", "0.3.15")
    padded = once.replace("## 0.3.15\n", "## 0.3.15 \n", 1)
    again = merge_back(padded, "- kiss + bridge", "0.3.15")
    assert again == padded
    assert again.count("kiss + bridge") == 1, "the section must not be inserted a second time"


def test_the_idempotent_path_still_ends_with_a_newline():
    """The trailing-newline guard has to cover the path where NOTHING is inserted too. An early
    return there hands back the caller's text unchanged — and the caller reads `dev` through a
    helper that strips trailing whitespace, so it is exactly the text that has already lost its
    newline. That path writes `CHANGELOG.md` on a pull request this bot opens, where a missing
    final newline is `\\ No newline at end of file` and a `ruff` W292 failure."""
    once = merge_back(DEV_NOT_MOVED, "- kiss + bridge", "0.3.15")
    assert merge_back(once.rstrip(), "- kiss + bridge", "0.3.15").endswith("\n"), \
        "the no-op path must normalise the newline like every other path"


def test_a_v_prefixed_cycle_is_still_a_version():
    """PEP 440 permits a leading `v`, and one character was the whole difference between the case
    the pre-release fix handles and the downgrade it exists to prevent: `v0.4.0` failing to parse
    sends the caller down the "nothing can be inferred" path, which advances and overwrites the
    cycle somebody opened."""
    from bot.changelog import version_order
    assert version_order("v0.4.0") == (0, 4, 0) == version_order("0.4.0")
    assert version_order("V0.4.0") == (0, 4, 0), "PEP 440 is case-insensitive about the prefix"
    assert version_order("v0.4.0rc1") == (0, 4, 0)
    assert version_order("v0.4.0") > version_order("0.3.16")
    # The strings the optional prefix makes newly interesting: it must not turn a bare `v`, or a
    # word beginning with one, into a version.
    for junk in ("unreleased", "", "rc1", "main", "v", "V", "version 0.4.0", "v 0.4.0"):
        try:
            version_order(junk)
        except ValueError:
            continue
        raise AssertionError(f"{junk!r} has no version at its start and must not parse as one")


# ---- the version a run would release: checked at plan, before anything is published ----

def _tagged_plan(tmp_path, monkeypatch, tags, on_main=True, declared="0.12.10", retry_of="",
                 mode="full", issues=()):
    """`stage_plan` up to `prepare` with main at 0.12.10 (tests/test_pins_check.py's harness),
    the controller's tags as `{name: commit}` (peeled, as `GitHub.ref` returns them), whether a
    tag's commit is on main, and the version that commit's pyproject declares. Returns the
    outcome (the `Stop` raised, or what `stage_plan` returned) and the ctx."""
    from bot import cli
    from bot import pins_check as pc
    from tests.test_pins_check import _plan_ctx
    lhpc, ctx = _plan_ctx(tmp_path, monkeypatch)
    ctx.retry_of, ctx.claims, ctx.mode = retry_of, [], mode
    if retry_of:
        ctx.retry_incident = 77
    for title in issues:                                   # issues open before the run
        ctx.create_issue("bot", title, "", ["degraded"])
    monkeypatch.setattr(cli, "_claim_the_retry", lambda c: c.claims.append(c.retry_of))
    head = cli.git("rev-parse", "HEAD", cwd=lhpc)
    tags = {k: head if v == "MAIN" else v for k, v in tags.items()}
    ctx.ref = lambda repo, ref: tags.get(ref.removeprefix("tags/"), "") if ref.startswith(
        "tags/") else "d" * 40
    ctx.is_ancestor = lambda repo, a, b: on_main
    ctx.file_at = lambda repo, path, sha: (                # main itself says 0.12.10
        "" if declared is None and sha == tags.get("v0.12.10") else
        f'[project]\nversion = "{declared if sha == tags.get("v0.12.10") else "0.12.10"}"\n')

    def reached(*a, **k):
        raise pc.CheckFailed("reached prepare", "", "")
    monkeypatch.setattr(pc, "check_lock", reached)
    run_pins_job(ctx, monkeypatch, lhpc)
    try:
        return cli.stage_plan(ctx), ctx
    except cli.Stop as stop:
        return stop, ctx


def _held(ctx) -> bool:
    """The decision of a hold: proceed=false, no attempt record (nothing pushed)."""
    return {"proceed": "false"} in ctx.outs and ctx.saved == []


@pytest.mark.parametrize("tags,on_main,declared,why", [
    ({}, True, "0.12.10", "there is no tag v0.12.10"),
    ({"v0.12.10": "e" * 40}, False, "0.12.10", "which is not on `main`"),
    ({"v0.12.10": "e" * 40}, True, "0.12.9", "whose pyproject.toml says 0.12.9"),
    ({"v0.12.10": "e" * 40}, True, None, "whose pyproject.toml says no version"),
    ({"v0.12.10": "e" * 40, "v0.12.11": "f" * 40}, True, "0.12.10",
     "the tag v0.12.11 already exists")],
    ids=["main-untagged", "tag-off-main", "tag-declares-another-version", "tag-declares-none",
         "next-tag-taken"])
def test_a_version_that_cannot_be_released_holds_the_plan_with_nothing_pushed(
        tmp_path, monkeypatch, capsys, tags, on_main, declared, why):
    """Main at 0.14.0 with no v0.14.0 tag made the bot release v0.14.1, and a taken tag was found
    only after the binaries were published. Both are checked at plan: the run holds (green, no
    record, no branch) and says why in one `degraded release: version` issue."""
    outcome, ctx = _tagged_plan(tmp_path, monkeypatch, tags, on_main, declared)
    assert outcome == 0 and _held(ctx)
    [issue] = ctx.issues
    assert issue["title"] == "degraded release: version" and why in issue["body"]
    assert ctx.version == "0.12.11"                  # the version the plan computed is the one held
    assert any("Held at plan" in s and "version 0.12.11 cannot be released" in s
               for s in ctx.summaries)
    [warning] = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("::warning::")]
    assert warning.startswith("::warning::held at plan: version 0.12.11 ") and why in warning


@pytest.mark.parametrize("tagged,on_main", [("e" * 40, True), ("MAIN", False)],
                         ids=["tag-on-an-ancestor", "tag-is-main"])
def test_main_tagged_on_itself_or_an_ancestor_goes_on_to_prepare(tmp_path, monkeypatch, tagged,
                                                                  on_main):
    """Rule A12: main may carry commits after its tag; they are released as the next patch. A
    tag on main itself needs no ancestry answer (`on_main=False` would refuse if it were asked)."""
    stop, _ = _tagged_plan(tmp_path, monkeypatch, {"v0.12.10": tagged}, on_main=on_main)
    assert stop.stage == "prepare" and "reached prepare" in stop.observed


def test_a_retry_whose_move_cannot_be_released_does_not_spend_its_claim(tmp_path, monkeypatch):
    """A hold is owed ONE retry. Validation comes before the claim (the plan's own rule), so a
    retry child held by the version check leaves the claim for the run that can use it, and
    tells its incident why instead of leaving it awaiting the claim."""
    outcome, ctx = _tagged_plan(tmp_path, monkeypatch, {}, retry_of="4000")
    assert outcome == 0 and _held(ctx) and ctx.claims == []
    [(incident, said)] = ctx.posted
    assert incident == 77 and said.startswith("Retry 5000: held at plan — ")
    assert "there is no tag v0.12.10" in said


def test_a_held_dry_run_reports_in_its_summary_only(tmp_path, monkeypatch):
    """A dry-run is a look, not a release: it shows the hold and files no issue."""
    outcome, ctx = _tagged_plan(tmp_path, monkeypatch, {}, mode="dry-run")
    assert outcome == 0 and _held(ctx)
    assert any("Held at plan" in s for s in ctx.summaries)    # the anchor: the hold was reached
    assert ctx.issues == []


def test_a_full_run_that_tags_clean_closes_the_version_issue(tmp_path, monkeypatch):
    """The issue reports a state, so the first full run whose tags are clean closes it."""
    stop, ctx = _tagged_plan(tmp_path, monkeypatch, {"v0.12.10": "MAIN"},
                             issues=["degraded release: version"])
    assert stop.stage == "prepare" and "reached prepare" in stop.observed
    assert (1, {"state": "closed"}) in ctx.updated


def test_a_run_that_moves_nothing_ends_green_without_asking_for_tags(tmp_path, monkeypatch):
    """Nothing to release, nothing to check: an untagged main must not turn the weekly "nothing
    moved" run (or a dry-run of it) red."""
    from bot import cli
    from tests.test_pins_check import _plan_ctx
    lhpc, ctx = _plan_ctx(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "_findings", lambda *a, **k: ([], {}))
    asked = []
    ctx.ref = lambda repo, ref: asked.append(ref) or ("" if ref.startswith("tags/") else "d" * 40)
    run_pins_job(ctx, monkeypatch, lhpc)
    assert cli.stage_plan(ctx) == 0
    assert {"proceed": "false"} in ctx.outs and not [r for r in asked if r.startswith("tags/")]


def test_a_full_run_that_moves_nothing_leaves_the_version_issue_open(tmp_path, monkeypatch):
    """With nothing moved the tags are not checked, so the run proves nothing about them: an open
    `degraded release: version` issue stays as it is."""
    from bot import cli
    from tests.test_pins_check import _plan_ctx
    lhpc, ctx = _plan_ctx(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "_findings", lambda *a, **k: ([], {}))
    ctx.create_issue("bot", "degraded release: version", "", ["degraded"])
    run_pins_job(ctx, monkeypatch, lhpc)
    assert ctx.mode == "full" and cli.stage_plan(ctx) == 0
    assert ctx.updated == [] and ctx.posted == []
