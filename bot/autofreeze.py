"""Holding a stack that an upstream update broke, so the rest keep releasing.

This module decides three things and touches nothing: WHICH stack regressed, WHAT that stack's
composition is, and WHAT the policy edit holding it looks like. The stages do the recovering,
the issue and the push.

The rule that shapes all of it: a hold needs a measured red and an input that moved in this run, of
the stack it names, else of LHPC's libraries. A cancelled or foreign run, a typed transfer failure
or an unreadable report gets an ordinary failure report and no hold. One fault can name several
stacks, and each that moved is held: every hold is tried again when it expires, so an innocent one
costs its stack an update, not a release.
"""
from __future__ import annotations

import json
import re
import tomllib

# The grammar `lhpc_testlab.release.stack_regression` writes at a genuine per-stack assertion,
# copied deliberately: the lane owns and documents it, this is its only reader, and an annotation
# that does not match is not attribution. Searched, never anchored: pytest prefixes "E   " and
# "AssertionError: ". The trailing boundary keeps `phase=installx` from reading as `install`.
REGRESSION = re.compile(r"STACK-REGRESSION stack=(?P<stack>[a-z0-9][a-z0-9_-]*) "
                        r"phase=(?P<phase>install|build|start|readiness)(?=\s|$)")

# The label an incident wears. Deliberately NOT the `attempt` label: an attempt blocks the next
# release until it is settled, and a hold that has already been recovered and written must not.
LABEL = "auto-freeze"


# The child claims its work by commenting this on the incident, BEFORE it mutates anything.
# A parent cannot tell a dispatch that was never sent from one whose reply was lost, so it does
# not try: it asks the incident whether a child has claimed the retry, and only one can.
CLAIM = "auto-freeze-claim: run "
# The account the workflow's GITHUB_TOKEN writes as, which posts every claim (`ctx.bot_gh`). The
# repo is public: anybody may comment, and a report may quote a claim; neither is one.
CLAIMER = "github-actions[bot]"


def claimed_by(comments) -> str:
    """The run id that claimed this incident's retry, or "": the first comment by CLAIMER that
    starts with CLAIM and a run id."""
    for c in comments:
        m = re.match(re.escape(CLAIM) + r"(\d+)(?!\S)", c.get("body") or "")
        if m and (c.get("user") or {}).get("login") == CLAIMER:
            return m[1]
    return ""


class Unholdable(RuntimeError):
    """A stack cannot be held, for a reason that is about the source rather than the failure."""


# A CI job of LHPC that runs against ONE stack's pins. `pin-validation` is not one: most of it is
# LHPC's own check.
JOB_STACK = {"meshcore-host": "meshcore",
             "rfdecode-meshtastic": "meshtastic", "rfdecode-reticulum": "reticulum"}
# The jobs whose red measures LHPC itself without naming a stack.
MEASURES = re.compile(r"test \(3\.\d+\)|guards|testlab")
# The stack id of LHPC's own libraries (`_EXTRA_STACK`): blamed by every measured red test, held
# only when no named stack moved (`decide`).
LIBRARIES = "lhpc"
# Runs the Meshtastic develop commit recorded in LHPC, not the pin this bot moves.
DAEMON_LEG = "test_release_meshtastic_daemon"


def attributed_stacks(evidence: str) -> list:
    """Every stack a marker in the evidence blames, newest-first order not implied."""
    return sorted({m["stack"] for m in REGRESSION.finditer(evidence or "")})


def case_stacks(name: str, text: str, known) -> list:
    """The stacks one failing lane case blames: those of its markers; without one, the stack of
    `known` directly after `test_release_` or in the brackets of `test_slow_build_stack[...]`."""
    if name == DAEMON_LEG:
        return []
    marked = attributed_stacks(text)
    if marked:
        return marked
    return [s for s in sorted(known)
            if name in (f"test_release_{s}", f"test_slow_build_stack[{s}]")
            or name.startswith(f"test_release_{s}_")]


def stack_inputs(manifest_text: str, stacks, policy: dict) -> dict:
    """{policy key: why} — every tracked input to hold so `stacks` keep their composition.

    The whole composition, not only the input that moved. Several upstream changes can land in
    one run, and picking the one to blame is the guess this feature exists to avoid: holding the
    stack as a unit is conservative and reviewable, and the other stacks are unaffected.

    A source shared with another stack is named as such, because holding it holds them too.
    Manual inputs are never included — they do not move anyway — and an `owned-by-pin` input is
    held through its owner, which is where a hold on it would have to live.
    """
    from . import manifest as mf

    wanted = set(stacks)
    where = mf.components_of(manifest_text)
    rules = policy.get("source") or {}
    out: dict = {}
    for src in mf.pinned_sources(manifest_text):
        consumers = {where.get(c, "") for c in src.consumers}
        if not consumers & wanted:
            continue
        rule = rules.get(src.path) or {}
        if rule.get("track", "manual") == "manual":
            continue
        if src.artifact:
            # LHPC resolves every selector on an artifact source to the branch tip and never
            # checks the pin, so writing a hold here would be a lie: the retry would install
            # upstream anyway while the incident said the pin was held. Moving its pin is fine;
            # holding it is not, until the source becomes an ordinary pinned one.
            raise Unholdable(
                f"{src.path} is an artifact source: LHPC resolves it to the branch tip and "
                f"never verifies its pin, so a hold on it would not hold")
        others = sorted(consumers - wanted - {""})
        out[src.path] = ("holds " + ", ".join(sorted(consumers & wanted))
                         + (f"; shared with {', '.join(others)}" if others else ""))
    for name, rule in (policy.get("extra") or {}).items():
        if rule.get("track", "manual") == "manual" or rule.get("kind") == "owned-by-pin":
            continue
        if name not in _EXTRA_STACK:
            # Loud, not silent. Dropping it would leave the retry re-resolving this input while
            # the incident claims the whole composition is held.
            raise ValueError(f"extra.{name} is tracked but no stack owns it in _EXTRA_STACK — "
                             f"a hold could not cover it")
        if _EXTRA_STACK[name] in wanted:
            out[f"extra.{name}"] = f"holds {_EXTRA_STACK[name]}"
    return out


# The non-source inputs, and the stack each belongs to. Small and explicit on purpose: these are
# the only inputs whose stack cannot be read out of the manifest's own component graph.
# LHPC's libraries belong to the controller itself.
_EXTRA_STACK = {"graywolf": "graywolf",
                "meshtastic-web": "meshtastic", "meshtastic-cli": "meshtastic",
                "lhpc-libraries": LIBRARIES}


def decide(attributed, moved_keys, manifest_text: str, policy: dict,
           moved_only: bool = False) -> tuple:
    """`({stack: {policy key: why}}, refusal)`: what to hold for the blamed stacks, or why nothing.

    Only a stack that moved an input this run is held: one that broke without an update of its own
    was not broken by this run. LHPC's libraries are held when no other blamed stack moved. Refused
    as a whole when a blamed stack has an input that cannot be held (`Unholdable`).
    """
    if not attributed:
        return {}, "nothing in the evidence named a stack"
    moved = set(moved_keys)
    try:
        inputs = {s: stack_inputs(manifest_text, [s], policy) for s in attributed}
    except Unholdable as exc:
        return {}, str(exc)
    hit = {s: keys for s, keys in inputs.items() if moved & set(keys)}
    held = {s: keys for s, keys in hit.items() if s != LIBRARIES} or hit
    if not held:
        named = ", ".join(s for s in attributed if s != LIBRARIES)
        return {}, ((f"{named} failed but moved nothing this run that this bot may hold" if named
                     else "the red tests name no stack, and LHPC's libraries did not move")
                    + " — this needs investigation, not a hold")
    if moved_only:
        # A BUILD failure is blamed on what changed, not on the stack's whole composition: the
        # inputs this candidate moved are held, the others keep moving.
        held = {s: {k: v for k, v in keys.items() if k in moved} for s, keys in held.items()}
    return held, ""


def freeze_edit(policy_text: str, keys: dict, reason: str, until: str = "") -> str:
    """`policy.toml` with a `freeze` added under each key that has none.

    Existing freeze reasons survive. An expiring hold may have its date renewed.
    The edited TOML is parsed to verify that each requested hold is in its own
    entry and its tracking rule is unchanged.
    """
    text = policy_text
    for key in sorted(keys):
        header = (f'[source."{key}"]' if not key.startswith("extra.")
                  else f"[{key}]")
        # Anchored: a header is a line of its own, never a substring of a comment or a value.
        found = re.search(rf"^{re.escape(header)}[ \t]*$", text, re.M)
        if not found:
            raise ValueError(f"policy.toml has no entry {header}")
        start = found.start()
        end = re.compile(r"^\[", re.M).search(text, found.end())
        end = len(text) if end is None else end.start()
        block = text[start:end]
        if re.search(r"^freeze\s*=", block, re.M):
            # A hold somebody else wrote stays exactly as it is. Only an expiring hold of this
            # bot's own (one that carries `held_until`) is renewed when it is written again.
            old_until = re.search(r"^held_until\s*=.*$", block, re.M)
            if until and old_until:
                block = block[:old_until.start()] + f'held_until = "{until}"' \
                    + block[old_until.end():]
                text = text[:start] + block + text[end:]
            continue
        # json.dumps produces a TOML-compatible basic string, so a quote or a backslash in the
        # reason cannot end the value early and leave a file that does not parse.
        line = f"freeze = {json.dumps(f'{reason} — {keys[key]}')}\n"
        if until:
            line += f'held_until = "{until}"\n'
        track = re.search(r"^track\s*=.*\n", block, re.M)
        at = start + (track.end() if track else len(found.group()) + 1)
        text = text[:at] + line + text[at:]
    _verify_edit(policy_text, text, keys)
    return text


def thaw_edit(policy_text: str, keys) -> str:
    """`policy.toml` without the `freeze` and `held_until` lines of each key — only in entries
    that carry `held_until` (a hold this bot wrote), never a person's freeze. Parsed and checked
    like `freeze_edit`."""
    text = policy_text
    for key in sorted(keys):
        header = (f'[source."{key}"]' if not key.startswith("extra.") else f"[{key}]")
        found = re.search(rf"^{re.escape(header)}[ \t]*$", text, re.M)
        if not found:
            raise ValueError(f"policy.toml has no entry {header}")
        start = found.start()
        end = re.compile(r"^\[", re.M).search(text, found.end())
        end = len(text) if end is None else end.start()
        block = text[start:end]
        if not re.search(r"^held_until\s*=", block, re.M):
            continue
        block = re.sub(r"^(freeze|held_until)\s*=.*\n", "", block, flags=re.M)
        text = text[:start] + block + text[end:]
    before, after = tomllib.loads(policy_text), tomllib.loads(text)
    if set(after) != set(before):
        raise ValueError("the thaw changed the policy's top-level keys")
    for key in keys:
        table, name = (("extra", key.split(".", 1)[1]) if key.startswith("extra.")
                       else ("source", key))
        was, now = before[table][name], after[table][name]
        if "held_until" in was and ("freeze" in now or "held_until" in now):
            raise ValueError(f"the thaw left the hold on {key}")
        if now.get("track") != was.get("track"):
            raise ValueError(f"the thaw changed what {key} tracks")
    return text


def _verify_edit(before_text: str, after_text: str, keys: dict) -> None:
    """The edit did what it said: each key holds a freeze INSIDE its own entry, its tracking rule
    survived, and nothing else appeared."""
    before, after = tomllib.loads(before_text), tomllib.loads(after_text)
    if set(after) != set(before):
        raise ValueError(f"the edit changed the policy's top-level keys: "
                         f"{sorted(set(after) ^ set(before))}")
    for key in keys:
        table, name = (("extra", key.split(".", 1)[1]) if key.startswith("extra.")
                       else ("source", key))
        was, now = before[table][name], after[table][name]
        if not str(now.get("freeze", "")).strip():
            raise ValueError(f"the edit did not hold {key} inside its own entry")
        if now.get("track") != was.get("track"):
            raise ValueError(f"the edit changed what {key} tracks")


def incident_title(stacks) -> str:
    return "auto-freeze: " + ", ".join(sorted(stacks))


def already_open(issues, stacks) -> int:
    """The number of the open incident for exactly these stacks, or 0.

    Deduplicated by the held group, so a stack that fails again next week updates one incident
    instead of opening another every Monday.
    """
    want = incident_title(stacks)
    for issue in issues:
        if issue.get("title", "").strip() == want:
            return int(issue.get("number", 0))
    return 0
