"""The stages, one subcommand each. `release.yml` runs them in order, one job per stage.

Every stage is written so that the world it leaves behind is described by the attempt issue.
Nothing is inferred from "the job failed, so it cannot have happened": a job can be cancelled
after its write, and a reply can be lost after the server accepted it. Where that matters the
stage reads the remote state back and believes THAT.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import zipfile
from dataclasses import asdict
from pathlib import Path

from . import autofreeze as af
from . import changelog as cl
from . import manifest as mf
from . import pins_check as pins
from . import report as rp
from . import upstream as up
from . import web
from .attempt import (
    LABEL,
    OPEN_STATES,
    Attempt,
    Unreadable,
    record_of_labelled_issue,
    recovery_decision,
)
from .gh import RUN_VISIBLE_S, GitHub, GitHubError
from .redaction import scrub

LHPC = "makrohard/loraham-pi-control"
BIN = "makrohard/lhpc-binaries"
IMG = "makrohard/loraham-images"
BOT = os.environ.get("GITHUB_REPOSITORY", "makrohard/lhpc-release-bot")

CI_WORKFLOW = "ci.yml"
TESTLAB_WORKFLOW = "testlab.yml"
BUILD_WORKFLOW = "build.yml"
IMAGE_WORKFLOW = "build-images.yml"
# The one required job whose red is the EXPECTED shape of a stack regression.
LANE_JOB = "release-verify"


def base_ref() -> str:
    """Which controller ref an attempt is based on. `main` for every real release.

    `LHPC_REF` exists for ONE purpose: the auto-freeze rehearsal, which needs a composition the
    bot can move and break without touching `main` or an upstream default branch. It moves only
    the BASE — the release stage still pushes to `main` and still refuses when `main` is not the
    commit it captured, so a run based on anything else can prove a freeze and can never publish.
    """
    return os.environ.get("LHPC_REF", "").strip() or "main"

RELEASE_WORKFLOW = "release.yml"
MANIFEST = "lhpc/data/manifest.example.toml"
LOCK_OUT = "lhpc-lock"                    # the run's refreshed LHPC lock, under ctx.work
BOT_URL = "https://github.com/" + BOT

# Required jobs on the candidate commit. A skipped, neutral or missing one is NOT proof: the
# release is authorised by an admin-bypass push, so nothing downstream re-checks these.
REQUIRED_CI = ("test (3.11)", "test (3.12)", "test (3.13)", "pin-validation", "meshcore-host")
REQUIRED_TESTLAB = ("testlab", "release-verify", "slow-build")

# Per-image gates. They never enter the release verdict: a red gate withholds its image only.
INSTALL_PC_WORKFLOW = "install-pc.yml"
PC_VERIFY_INPUT = "pc_verify"
# The runs a release starts only to gate an image: run key -> (repo, workflow, dispatch inputs).
GATE_RUNS = {"install-pc": (LHPC, INSTALL_PC_WORKFLOW, {}),
             "testlab-pc": (LHPC, TESTLAB_WORKFLOW, {PC_VERIFY_INPUT: "true"})}
# Per image: the (run key, job) pairs that must be green on the candidate. The Pi images are
# gated by the release gate itself (REQUIRED_CI + REQUIRED_TESTLAB), so they need no entry.
IMAGE_GATES = {"pc-headless": (("install-pc", "doc-run (debian13)"),
                               ("testlab-pc", "release-verify-x86"))}
# Read and reported as a degraded issue, never gating.
FLAG_JOBS = (("install-pc", "doc-run (ubuntu2604)"),)
# Every gate run starts together with the Pi run (the PC testlab run is a dispatch of its own,
# in its own LHPC concurrency group). The gates are waited for one after the other once the Pi
# verdict is in; each gets this from the end of the previous wait, for the part of its run
# that outlasts the Pi run (install-pc up to 17 min; measured 2026-12-05: Pi run 73, PC run 36 min).
IMAGE_GATE_WAIT = 20 * 60
# The prove job's own ceiling (release.yml `prove: timeout-minutes`; a test reads the file) and
# what it needs outside stage_prove's waits (job set-up before, verdict and saves after). A gate
# wait never outlasts the prove job: one cut short withholds its image, never kills the stage.
PROVE_JOB_S = 300 * 60
PROVE_MARGIN_S = 15 * 60

# LHPC CI's wait is NOT a constant here: it is read from the candidate's own ci.yml (`ci_bound`).
CI_WORKFLOW_PATH = ".github/workflows/ci.yml"
BOUNDS = {"binary": 190 * 60, "testlab": 280 * 60, "image": 330 * 60,
          "settle": 60 * 60, "web": 320 * 60}
# The release lane's own case count. A lane that reports fewer has lost cases, whatever its
# colour; the exact names are the lane's contract and are checked individually.
# Where the controller states which lane cases a release requires. Read from the CANDIDATE,
# so the list a release is judged against is the one that commit ships.
RELEASE_CASES_PATH = "testlab/lhpc_testlab/data/required-release-cases.json"


# ---------------------------------------------------------------------------- infrastructure


class Stop(RuntimeError):
    """A refusal with a reason fit to put in an issue."""

    def __init__(self, stage: str, observed: str, next_action: str, detail: str = "",
                 findings=(), code: str = ""):
        super().__init__(f"{stage}: {observed}")
        self.stage, self.observed, self.next_action, self.detail = (
            stage, observed, next_action, detail)
        self.findings = list(findings)
        # The reason, as a fixed word, on the stops that recur before any attempt exists. With it a
        # repeated stop reports into one open issue per stage, version and reason (`_stop_key`).
        self.code = code
        # Set by `_recover_stop`: the outcome is the one already reported for the attempt, and
        # (number, record, note, outcome) to write into the record once the report is filed.
        self.unchanged, self.recovery = False, None


def git(*args, cwd=None, check=True) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False,
                       timeout=1800)
    if check and r.returncode != 0:
        # Scrubbed HERE, not at the reporter: the clone URL carries the token, and this message
        # is what the catch-all handler puts into a public issue.
        raise RuntimeError(scrub(f"git {' '.join(args)}: {(r.stderr or r.stdout).strip()[:500]}"))
    return r.stdout.strip()


class Ctx:
    def __init__(self):
        self.token = os.environ.get("AUTO_RELEASE_TOKEN", "")
        self.bot_token = os.environ.get("GITHUB_TOKEN", "")
        self.gh = GitHub(self.token)
        self.bot_gh = GitHub(self.bot_token or self.token)
        self.mode = os.environ.get("MODE", "full")
        # Set only on the ONE child an automatic freeze dispatches. Its presence is what stops a
        # retry from retrying: a chain that could freeze again would peel stacks off one at a
        # time until something passed, which is not a release anybody asked for.
        self.retry_of = os.environ.get("RETRY_OF", "")
        # The incident this run must claim and report back to. Passed by the parent that
        # dispatched it, so a child never has to guess which hold it is answering for.
        self.retry_incident = int(os.environ.get("RETRY_INCIDENT") or 0)
        self.run_id = os.environ.get("GITHUB_RUN_ID", "local")
        self.run_url = (f"https://github.com/{BOT}/actions/runs/{self.run_id}"
                        if self.run_id != "local" else "(local run)")
        # A repair or a recovery works on ANOTHER run's attempt, named on the dispatch.
        self.attempt_id = os.environ.get("ATTEMPT_RUN_ID", "").strip() or self.run_id
        self.version = ""           # the version the plan computed; part of a stop's issue key
        self.work = Path(tempfile.mkdtemp(prefix="release-bot-"))

    # -- the attempt issue is the durable record ------------------------------------------

    def open_attempts(self) -> list:
        """EVERY open attempt record, as (issue number, record).

        An issue that carries a record which cannot be read raises: something wrote it, and
        being unable to say what happened is not the same as nothing having happened. The list
        is complete — a page limit here would let an older unresolved attempt hide behind a
        newer completed one.
        """
        out = []
        for issue in self.bot_gh.open_issues(BOT, LABEL):
            try:
                att = record_of_labelled_issue(issue["number"], issue.get("body", ""))
            except Unreadable as exc:
                raise Unreadable(str(exc)) from None    # the message already names the issue
            out.append((issue["number"], att))
        return out

    def find_attempt(self, run_id: str = "") -> tuple:
        """This run's own attempt (or the one named on the dispatch)."""
        for number, att in self.open_attempts():
            if not run_id or att.run_id == run_id:
                return number, att
        return 0, None

    def save_attempt(self, number: int, att: Attempt) -> int:
        title = f"attempt {att.run_id} — {att.state}"
        if number:
            self.bot_gh.update_issue(BOT, number, title=title, body=att.to_body())
            return number
        return self.bot_gh.create_issue(BOT, title, att.to_body(), [LABEL])["number"]

    def clone(self, repo: str, ref: str = "", token: str = "") -> Path:
        """A checkout of `repo`. `token` names WHICH credential: the release PAT reaches the
        three product repositories and deliberately not this one, so a write to the bot's own
        policy uses the workflow's own `GITHUB_TOKEN` instead."""
        dest = self.work / repo.split("/")[-1]
        if dest.exists():
            return dest
        cred = token or self.token                  # none in the token-free `pins` job
        url = (f"https://x-access-token:{cred}@github.com/{repo}.git" if cred
               else f"https://github.com/{repo}.git")
        git("clone", "-q", url, str(dest))
        git("-c", "advice.detachedHead=false", "checkout", "-q", ref or "main", cwd=dest)
        git("config", "user.name", "lhpc-release-bot", cwd=dest)
        git("config", "user.email", "lhpc-release-bot@users.noreply.github.com", cwd=dest)
        return dest

    def record_run(self, repo: str, run_id: int) -> dict:
        """Everything needed later to prove WHICH execution produced a result: a run id alone
        is not enough, because a re-run keeps the id and the jobs endpoint answers for the
        latest attempt.

        The id comes from the dispatch reply and is kept even when the follow-up read fails: a
        run nobody recorded is a writer nothing can settle. `_wait` then fills the rest from
        the run it waited for."""
        rec = {"repo": repo, "id": int(run_id)}
        try:
            run = self.gh.run(repo, run_id)
        except GitHubError as exc:
            self.summary(f"\n{repo} run {run_id}: started, but it could not be read yet "
                         f"({exc}); its workflow, attempt and commit are taken when it is waited for")
            return rec
        return dict(rec, workflow=run.get("workflow_id"), attempt=run.get("run_attempt", 1),
                    sha=run.get("head_sha", ""))

    def out(self, **kv) -> None:
        path = os.environ.get("GITHUB_OUTPUT")
        if path:
            with open(path, "a", encoding="utf-8") as fh:
                for k, v in kv.items():
                    fh.write(f"{k}={v}\n")
        for k, v in kv.items():
            print(f"[output] {k}={v}")

    def summary(self, text: str) -> None:
        path = os.environ.get("GITHUB_STEP_SUMMARY")
        text = scrub(text)
        if path:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(text + "\n")
        # The text may carry the `pins` job's output. The runner takes any stdout line starting
        # with `::` (or holding `##[`) as a workflow command, `set-output` included; between
        # these two lines it takes none. The token is new per call, so the text cannot end it.
        token = secrets.token_hex(16)
        print(f"::stop-commands::{token}\n{text}\n::{token}::")


# ---------------------------------------------------------------------------- stage: plan


# The lane's typed transfer failure (the contract with the testlab lanes, determinism M4): the
# first line of an assertion message, searched in the failure's message and text.
EXTERNAL = re.compile(r"EXTERNAL-UNAVAILABLE what=([a-z0-9][a-z0-9_.:-]*)(?=\s|$)")
# The only jobs that write a JUnit the bot can read per attempt: (artifact, member).
EXTERNAL_JUNIT = {"release-verify": ("testlab-logs-release-verify", "junit-release.xml"),
                  "slow-build": ("slow-build-evidence", "junit-slow-build.xml")}


def external_whats(junit: bytes) -> list:
    """The `what=` of every failing case when EVERY failure and error in this JUnit is a typed
    external transfer and none carries a regression marker; [] otherwise — no JUnit, no failure
    at all, an unreadable file, or one failure that is anything else."""
    if not junit:
        return []
    import xml.etree.ElementTree as ET  # noqa: S405
    try:
        root = ET.fromstring(junit)     # noqa: S314
    except ET.ParseError:
        return []
    whats = []
    for case in root.iter("testcase"):
        for bad in (e for e in case if e.tag in ("failure", "error")):
            text = (bad.get("message") or "") + "\n" + (bad.text or "")
            found = EXTERNAL.search(text)
            if not found or af.REGRESSION.search(text):
                return []
            whats.append(found.group(1))
    return whats


def _external_jobs(ctx, rec: dict, run: dict) -> list:
    """`<job>: <what>` for each failed job of this attempt when EVERY failed job is one with a
    JUnit and failed only on typed external transfers; [] otherwise (nothing to re-run)."""
    attempt = run.get("run_attempt", 1)
    try:
        failed = [j for j in ctx.gh.jobs(rec["repo"], int(rec["id"]), attempt)
                  if j.get("conclusion") not in ("success", "skipped", "neutral")]
        out = []
        for job in failed:
            where = EXTERNAL_JUNIT.get(job.get("name", ""))
            if not where or job.get("conclusion") != "failure":
                return []
            whats = external_whats(ctx.gh.artifact_member(rec["repo"], int(rec["id"]),
                                                          where[0], where[1], attempt))
            if not whats:
                return []
            out += [f"{job['name']}: {w}" for w in whats]
    except (GitHubError, zipfile.BadZipFile):
        return []               # evidence that cannot be read is no transfer failure: a red
    return out


def _wait(ctx, rec: dict, bound: float, att: Attempt | None = None, number: int = 0,
          external: bool = False) -> dict:
    """The one wait for a run this bot judges. When GitHub re-ran a first attempt that lost its
    runner (`GitHub.wait`), the record moves to the new attempt — every judge compares the run
    against the attempt recorded — and the re-run is written down where a maintainer reads."""
    run = (ctx.gh.wait(rec["repo"], int(rec["id"]), bound,
                       external=lambda r: _external_jobs(ctx, rec, r))
           if external else ctx.gh.wait(rec["repo"], int(rec["id"]), bound))
    filled = "workflow" not in rec and "workflow_id" in run
    if filled:
        # `record_run` could not read the run after its dispatch. A dispatched run starts as
        # attempt 1; a later attempt counts only when this wait asked for it (below).
        rec.update(workflow=run.get("workflow_id"), attempt=1, sha=run.get("head_sha", ""))
    if run.get("rerun"):
        # The attempt THIS bot asked for, not whatever GitHub reports now: a third attempt
        # somebody else started is not the one judged, and the identity check must say so.
        rec["attempt"] = run["rerun"]["attempt"] + 1
        steps = run.get("reruns") or [dict(run["rerun"], reason="runner-lost")]
        said = {"runner-lost": "lost its runner", "external": "failed on an external transfer"}
        note = (f"{rec['repo']} run {rec['id']}: "
                + "; ".join(f"attempt {s['attempt']} {said.get(s.get('reason'), 'failed')} "
                            f"({', '.join(s['jobs'])})" for s in steps)
                + (f"; the failed jobs were re-run once and attempt {rec['attempt']} is the one judged"
                   if len(steps) == 1 else
                   f"; the failed jobs were re-run {len(steps)} times and attempt "
                   f"{rec['attempt']} is the one judged"))
    elif run.get("rerun_error"):
        note = (f"{rec['repo']} run {rec['id']} lost its runner, but the re-run was refused: "
                f"{run['rerun_error']}")
    else:
        note = ""
    if note:
        ctx.summary(f"\n{note}")
    if att is not None and (note or filled):
        # Saved before any evidence is judged: a later job reads the identity from the record.
        if note:
            att.notes.append(note)
        ctx.save_attempt(number, att)
    return run


def tag_problems(ctx, current: str, version: str, base_sha: str) -> list:
    """Why `version` (main's version + 1) cannot be the next release, before anything is
    published. Main's own version must be tagged ON main (the tag's commit is main or an
    ancestor of it; rule A12 releases main's later commits as the next patch) and that commit
    must declare the version; the next tag must still be free."""
    problems, tag = [], f"v{current}"
    tagged = ctx.gh.ref(LHPC, f"tags/{tag}")                 # an annotated tag is peeled
    if not tagged:
        problems.append(f"`main` is at {current}, but there is no tag {tag}")
    elif tagged != base_sha and not ctx.gh.is_ancestor(LHPC, tagged, base_sha):
        problems.append(f"{tag} is on {tagged[:9]}, which is not on `main`")
    else:
        try:
            declared = cl.current_version(ctx.gh.file_at(LHPC, "pyproject.toml", tagged))
        except ValueError:
            declared = "no version"
        if declared != current:
            problems.append(f"{tag} is on {tagged[:9]}, whose pyproject.toml says {declared}")
    if ctx.gh.ref(LHPC, f"tags/v{version}"):
        problems.append(f"the tag v{version} already exists")
    return problems


def _findings(ctx: Ctx, manifest_text: str, policy: dict, dev_manifest_text: str = "", *,
              lhpc: Path, lock_of) -> tuple:
    """Every input's finding. `lock_of(name)` gives LHPC's refreshed library entries (or a
    fault text): the `pins` job refreshes them itself, the plan reads that job's output."""
    sources = mf.pinned_sources(manifest_text)
    dev = [s.path for s in mf.pinned_sources(dev_manifest_text)] if dev_manifest_text else []
    gaps = up.policy_gaps(policy, [s.path for s in sources], dev)
    if gaps:
        raise Stop("watch", "policy.toml and the manifest disagree:\n\n"
                   + "\n".join(f"- {g}" for g in gaps),
                   "Add the missing rule (or drop the stale one) in policy.toml, then re-run. "
                   "A pin with no rule is never moved by a rule nobody wrote.",
                   code="policy-manifest-gap")
    remote = up.Remote(ctx.work / "upstream", token=ctx.token or ctx.bot_token)
    found = [up.examine(s, policy["source"][s.path], remote) for s in sources]
    current = {"graywolf": mf.graywolf_version(manifest_text),
               "meshtastic-web": mf.meshtastic_web(manifest_text)[0],
               "meshtastic-cli": mf.meshtastic_cli(manifest_text)}
    for name, rule in policy.get("extra", {}).items():
        if rule.get("kind") == "lhpc-lock":         # LHPC's own libraries (bot/pins_check.py)
            found.append(_lock_finding(name, rule, lhpc, remote, lock_of))
        else:
            found.append(up.examine_extra(name, rule, current.get(name, ""), remote))
    return found, remote


def _lock_finding(name: str, rule: dict, lhpc: Path, remote, lock_of):
    """LHPC's libraries: a freeze in this job's own policy decides first, and then neither the
    refresh runs nor the `pins` output is read."""
    new, fault = ([], "") if up.freeze_of(rule, f"extra.{name}")[0] else lock_of(name)
    return pins.lock_finding(name, rule, lhpc, new, remote, fault)


def _edit(lhpc: Path, moved, version: str, locks: dict) -> list:
    """The candidate's edit in the checkout: the manifest pins, LHPC's lock (only from checked
    entries, `locks` by input name), the changelog and the version. Returns the bullets. The
    plan and the `pins` job make the same edit, so `pins` checks what the plan pushes."""
    manifest_p = lhpc / MANIFEST
    script_p = lhpc / "lhpc" / "data" / "scripts" / "graywolf-fetch.sh"
    text = manifest_p.read_text()
    gw = next((f for f in moved if f.key == "extra.graywolf"), None)
    if gw:
        sums = _graywolf_sums(gw.candidate)
        script_p.write_text(mf.add_graywolf_checksums(script_p.read_text(), gw.candidate, sums))
        text = mf.set_graywolf_version(text, gw.current, gw.candidate)
    try:
        # The web digest is the release's own build.tar, which the fetch script re-checks on
        # every install. Computed here from the artifact itself, never carried over.
        text = edit_manifest(text, moved, _meshtastic_web_sha)
    except mf.Unreadable as exc:
        # Both moves also write the value LHPC records in the completion marker. A controller
        # that predates `build_inputs` has no such line, and editing only half of the pair would
        # produce a candidate whose manifest LHPC refuses to load.
        raise Stop("plan", f"this manifest cannot carry the move: {exc}",
                   "The controller on `main` predates the recorded build inputs. Release the "
                   "controller change that adds them first; the pin move is then ordinary.",
                   code="manifest-cannot-carry")            from None
    manifest_p.write_text(text)
    keys = {f.key for f in moved}
    for name, entries in locks.items():
        if f"extra.{name}" in keys:
            pins.write_lock(lhpc, entries)                  # proved by check_lock in `pins`

    bullets = cl.pin_bullets(moved)
    (lhpc / "CHANGELOG.md").write_text(
        cl.insert_section((lhpc / "CHANGELOG.md").read_text(), version, bullets))
    (lhpc / "pyproject.toml").write_text(
        cl.set_pyproject_version((lhpc / "pyproject.toml").read_text(), version))
    (lhpc / "lhpc" / "version.py").write_text(
        cl.set_version_module((lhpc / "lhpc" / "version.py").read_text(), version))
    return bullets


def _lock_inputs(policy: dict) -> set:
    return {f"extra.{n}" for n, rule in policy.get("extra", {}).items()
            if rule.get("kind") == "lhpc-lock"}


def _moved_inputs(found, policy: dict) -> dict:
    """What moved, by key, except LHPC's libraries (the plan derives those from the checked
    lock): the two jobs must agree on it."""
    return {f.key: f.candidate for f in found if f.moves and f.key not in _lock_inputs(policy)}


def _pins_output() -> dict:
    """The `pins` job's result and output, as the plan step's env carries them (never through
    `${{ }}` in a `run:`). Untrusted: the job ran third-party build code."""
    result = os.environ.get("PINS_RESULT", "")
    if result != "success":
        raise Stop("plan", f"the token-free `pins` job did not succeed ({result or 'no result'}).",
                   "Read its log, then re-run. Nothing was pushed.", code="pins-job")
    try:
        out = json.loads(os.environ.get("PINS", ""))
    except ValueError:
        out = None
    if not isinstance(out, dict) or not isinstance(out.get("locks"), dict):
        raise Stop("plan", "the `pins` job's output is not readable.",
                   "Read its log, then re-run. Nothing was pushed.", code="pins-job")
    return out


def stage_pins(ctx: Ctx) -> int:
    """The token-free job: everything that runs pip or git on third-party code. It reads
    upstream, refreshes LHPC's lock and, when a run may push (not `watch-only`) and something
    moved, makes the plan's edit and runs both Python pin checks on it. It writes ONE output,
    `pins` (JSON), and publishes nothing; the plan reports and decides."""
    out = {"lhpc": "", "moved": {}, "locks": {}, "checked": False, "summary": [], "stop": None}
    try:
        lhpc = ctx.clone(LHPC, base_ref())
        out["lhpc"] = git("rev-parse", "HEAD", cwd=lhpc)
        manifest_p = lhpc / MANIFEST
        policy = up.load_policy(Path(__file__).resolve().parents[1] / "policy.toml")
        dev_manifest = git("show", f"origin/dev:{MANIFEST}", cwd=lhpc)
        locks = {}

        def refresh(name: str) -> tuple:
            try:
                _old, locks[name] = pins.refresh_lock(lhpc, ctx.work / LOCK_OUT)
            except pins.CheckFailed as exc:
                out["locks"][name] = {"fault": f"{exc.observed}\n{exc.detail}".strip()}
                return [], out["locks"][name]["fault"]
            out["locks"][name] = {"text": (ctx.work / LOCK_OUT / pins.LOCK).read_text()}
            return locks[name], ""

        found, _ = _findings(ctx, manifest_p.read_text(), policy, dev_manifest, lhpc=lhpc,
                             lock_of=refresh)
        out["moved"] = _moved_inputs(found, policy)
        moved = [f for f in found if f.moves]
        if ctx.mode != "watch-only" and moved and not any(f.status == "fault" for f in found):
            try:
                version = cl.next_patch(cl.current_version(
                    (lhpc / "pyproject.toml").read_text()))
                _edit(lhpc, moved, version, locks)
            except Exception as exc:                   # noqa: BLE001
                # Not this job's to report: the plan makes the same edit and meets it there,
                # or returns before it (a held version), as it did before the split.
                print(f"pins: the edit failed ({type(exc).__name__}: {exc}); not checked")
                ctx.out(pins=json.dumps(out))
                return 0
            out["checked"] = True
            try:
                clock = pins.Clock()                   # one bound for both checks
                out["summary"] = [
                    pins.check_lock(lhpc, clock=clock),
                    pins.check_constraints(lhpc, manifest_p.read_text(), moved, clock=clock)]
            except pins.CheckFailed as exc:
                out["stop"] = {"observed": exc.observed, "next_action": exc.next_action,
                               "detail": exc.detail}
    except Stop as stop:
        # The plan meets the same stop itself (same reads, same edit) and reports it.
        print(f"pins: stopped at {stop.stage}: {stop.observed}")
    ctx.out(pins=json.dumps(out))
    return 0


def blocking_attempts(open_attempts, retry_of: str) -> list:
    """Which open attempts stop a new release from starting.

    The ONE retry a hold is owed may pass its OWN parent — that is the work the parent is waiting
    for, and the parent has to stay open to keep the obligation findable. It may not pass any
    other unresolved attempt, and nothing else may pass at all.
    """
    return [(n, a) for n, a in open_attempts
            if a.unresolved and not (retry_of and a.run_id == retry_of)]


DEGRADED = "degraded"
PERSISTENT_AFTER = 3        # occurrences of the same degraded state before its issue says so


def _degraded(ctx: Ctx, kind: str, seen: dict, examined) -> None:
    """One informational issue per degraded state of this kind (a source skipped as unreachable,
    a gate left unproven by an external outage): opened at the first occurrence, a comment per
    run that sees it again, `PERSISTENT` in the title from the third occurrence, closed by the
    first run that no longer sees it. It never holds, freezes or blocks anything.

    Occurrences = the distinct run ids of the bot's own marks (`<!--degraded-run:<id>-->`) in the
    body and the comments; a person's comment is not one, and a run counts once. An issue is closed only
    for a key this run EXAMINED and did not find degraded — a run that never reached it proves
    nothing. Best-effort: a report that cannot be written must not stop a release."""
    prefix = f"degraded {kind}: "
    mark = f"<!--degraded-run:{ctx.run_id}-->"
    try:
        issues = [i for i in ctx.bot_gh.open_issues(BOT, DEGRADED)
                  if i.get("title", "").replace("PERSISTENT ", "", 1).startswith(prefix)]
        by_key = {i["title"].replace("PERSISTENT ", "", 1)[len(prefix):]: i for i in issues}
        for key, why in sorted(seen.items()):
            issue = by_key.get(key)
            if issue is None:
                ctx.bot_gh.create_issue(BOT, prefix + key,
                                        f"Seen in {ctx.run_url}: {why}\n\nInformational: it "
                                        f"holds and blocks nothing, and closes itself when a run "
                                        f"no longer sees it.\n{mark}", [DEGRADED])
                continue
            notes = [issue.get("body") or ""] + [
                c.get("body", "") for c in ctx.bot_gh.comments(BOT, issue["number"])]
            if not any(mark in n for n in notes):
                ctx.bot_gh.comment(BOT, issue["number"], f"Seen again in {ctx.run_url}: {why}\n{mark}")
                notes.append(mark)
            # The opening run's mark is in the body, so a re-run of that run counts once too.
            occurrences = len({m for n in notes
                               for m in re.findall(r"<!--degraded-run:([^>]+)-->", n)})
            if occurrences >= PERSISTENT_AFTER and not issue["title"].startswith("PERSISTENT "):
                ctx.bot_gh.update_issue(BOT, issue["number"], title="PERSISTENT " + prefix + key)
        for key, issue in by_key.items():
            if key in examined and key not in seen:
                ctx.bot_gh.comment(BOT, issue["number"], f"Cleared in {ctx.run_url}.")
                ctx.bot_gh.update_issue(BOT, issue["number"], state="closed")
    except GitHubError as exc:
        print(f"the {kind} degraded issues could not be updated: {exc}", file=sys.stderr)


FINISHABLE_OWES = {"dev integration", "the image"}
REFUSED = re.compile(r"-> 4\d\d\b")     # GitHubError text for an HTTP 4xx answer (gh.py request)


def _finishable(att: Attempt) -> bool:
    """A released attempt whose only debts are the ones `finish` pays."""
    return att.past_commit_point and bool(att.owes) and set(att.owes) <= FINISHABLE_OWES


def _dispatch_finish(ctx: Ctx, number: int, att: Attempt) -> None:
    """Dispatch `finish` for this attempt at most once. The claim is written BEFORE the send, as
    the retry's is: a run lost between the two leaves a claim naming itself, and no later run
    sends a second finish on top of one that may be running."""
    # Runs of this workflow share one concurrency group, so the run that wrote a claim has ended
    # before this one reads it. A claim with no run id, or a finish run that ended with the
    # attempt still owing, will not resolve by waiting: it stops this run, never a silent pass.
    if att.finish_run.startswith("dispatching:"):
        claimant = att.finish_run.split(":", 1)[1]
        raise Stop("observe", f"finish of attempt {att.run_id} was claimed by run {claimant}, "
                   f"which recorded no finish run id.",
                   f"Check run {claimant}. If it started no `finish`, dispatch `finish` with "
                   f"attempt {att.run_id} by hand; if it did, wait for that run.")
    if att.finish_run:
        run = ctx.bot_gh.dispatched_run(BOT, int(att.finish_run))
        if run.get("status") != "completed":
            ctx.summary(f"\nfinish run {att.finish_run} for attempt {att.run_id} is in flight.")
            return
        raise Stop("observe", f"finish run {att.finish_run} for attempt {att.run_id} ended "
                   f"({run.get('conclusion')}) and the attempt still owes {', '.join(att.owes)}.",
                   f"Open that run, fix its cause, then dispatch `finish` with attempt "
                   f"{att.run_id} by hand.")
    att.finish_run = f"dispatching:{ctx.run_id}"
    ctx.save_attempt(number, att)
    try:
        run_id = ctx.bot_gh.dispatch(BOT, RELEASE_WORKFLOW, "main",
                                     {"mode": "finish", "attempt": att.run_id})
    except GitHubError as exc:
        # Only a definite refusal (an HTTP 4xx answer) proves nothing was started; a network
        # error or a 5xx may have been accepted with its reply lost, so the claim stays.
        if REFUSED.search(str(exc)):
            att.finish_run = ""
            ctx.save_attempt(number, att)
        raise Stop("observe", f"attempt {att.run_id} owes only {', '.join(att.owes)}, but the "
                   f"finish dispatch failed: {exc}",
                   f"Dispatch `finish` with attempt {att.run_id} by hand"
                   + ("." if not att.finish_run else f" after checking that run "
                      f"{ctx.run_id} started none.")) from None
    att.finish_run = str(run_id)
    ctx.save_attempt(number, att)
    ctx.summary(f"\nfinishing attempt {att.run_id} (issue #{number}): finish run {run_id}.")


def stage_plan(ctx: Ctx) -> int:
    """Check access, refuse an unresolved attempt, read upstream, and (in `full`) push the
    candidate. Everything before the first push happens here, so a run that is going to stop
    stops cheaply."""
    if not ctx.token:
        raise Stop("observe", "AUTO_RELEASE_TOKEN is not set.",
                   "Add the release token as a repository secret of this repo.",
                   code="token-missing")
    try:
        who = ctx.gh.whoami().get("login", "?")
    except GitHubError as exc:
        raise Stop("observe", f"the release token cannot authenticate: {exc}",
                   "Rotate AUTO_RELEASE_TOKEN and re-run.", code="token-auth") from None
    expiry = ctx.gh.token_expiry()
    budget = _credential_problem(expiry, ctx.mode)
    if budget:
        raise Stop("observe", budget,
                   "Rotate AUTO_RELEASE_TOKEN. Read-only modes (`watch-only`, `dry-run`) run "
                   "regardless — only a run that may publish is refused for want of time to "
                   "finish and, if needed, undo itself.", code="token-budget")
    for repo in (LHPC, BIN, IMG):                       # probe, do not assume
        try:
            ctx.gh.get(f"/repos/{repo}/actions/workflows")
        except GitHubError as exc:
            raise Stop("observe", f"the release token cannot reach {repo}: {exc}",
                       "Check the token's repository access and Actions permission.",
                       code="token-reach") from None
    print(f"authenticated as {who}; token expiry: {expiry or 'none'}")

    if ctx.mode == "full":
        blocking = blocking_attempts(ctx.open_attempts(), ctx.retry_of)
        if blocking and all(_finishable(a) for _, a in blocking):
            # Released attempts that owe only the dev integration and the image: what a person
            # would do is dispatch `finish`, so this run does it, once per attempt, and stops.
            for n, a in blocking:
                _dispatch_finish(ctx, n, a)
            ctx.out(proceed="false")
            return 0
        if blocking:
            # Before the Stop: the recover job of THIS run settles the oldest of them
            # (`inputs.attempt || needs.plan.outputs.blocking`), so a provably settled attempt
            # does not wait for somebody to dispatch `recover` by hand.
            ctx.out(blocking=min(blocking, key=lambda na: na[0])[1].run_id)
            lines = [f"- issue #{n}: attempt {a.run_id}, state `{a.state}`"
                     + (f", still owes {', '.join(a.owes)}" if a.owes else "")
                     for n, a in blocking]
            raise Stop("observe",
                       "an earlier attempt is unresolved:\n\n" + "\n".join(lines),
                       "Finish it (`finish`) or undo it (`recover`) before starting another "
                       "release. Starting one now could make that attempt's image impossible to "
                       "cut, because the image builder resolves `main`.", code="attempt-unresolved")

    lhpc = ctx.clone(LHPC, base_ref())
    base_sha = git("rev-parse", "HEAD", cwd=lhpc)
    dev_sha = ctx.gh.ref(LHPC, "heads/dev")
    manifest_p = lhpc / MANIFEST
    policy = up.load_policy(Path(__file__).resolve().parents[1] / "policy.toml")
    # dev's manifest, from the same clone: a rule for a source dev pins and main not yet is valid.
    dev_manifest = git("show", f"origin/dev:{MANIFEST}", cwd=lhpc)
    # LHPC's libraries were refreshed and checked by the token-free `pins` job; its output is
    # read here as untrusted (`_pins_output`, `pins.checked_lock`), never run.
    pins_out = _pins_output()
    locks = {}

    def lock_of(name: str) -> tuple:
        got = pins_out["locks"].get(name)
        if not isinstance(got, dict):
            raise Stop("plan", f"the `pins` job reported no lock for `{name}`.",
                       "Re-run. Nothing was pushed.", code="pins-stale")
        if "fault" in got:
            return [], (f"{pins.LOCK} could not be refreshed in the `pins` job:\n"
                        + pins.fenced(str(got["fault"]), pins.LOCK_DIFF_MAX))
        try:
            locks[name] = pins.checked_lock(lhpc, str(got.get("text", "")))
        except pins.CheckFailed as exc:
            raise Stop("plan", exc.observed, exc.next_action, exc.detail, code="pins-lock") from None
        return locks[name], ""

    found, remote = _findings(ctx, manifest_p.read_text(), policy, dev_manifest, lhpc=lhpc,
                              lock_of=lock_of)
    if pins_out.get("lhpc") != base_sha or pins_out.get("moved") != _moved_inputs(found, policy):
        raise Stop("plan", "upstream or LHPC moved between the `pins` job and this one.",
                   "Re-run. Nothing was pushed.", code="pins-stale")

    faults = [f for f in found if f.status == "fault"]
    moved = [f for f in found if f.moves]
    if faults:
        raise Stop("watch", "an upstream input could not be judged:\n\n"
                   + "\n".join(f"- `{f.key}`: {f.detail}" for f in faults),
                   "Fix the upstream situation (an orphaned pin, a rewritten branch, an "
                   "unreachable remote) or adjust policy.toml, then re-run.",
                   findings=found, code="input-unjudged")

    ctx.summary(rp.summary(found, "No pin has moved" if not moved else
                           f"{len(moved)} pin(s) to move",
                           extra="\n".join(f.notes for f in found if f.notes)))
    if ctx.mode == "full":
        _degraded(ctx, "source", {f.key: f.detail for f in found if f.status == "skipped"},
                  examined={f.key for f in found})
    if ctx.mode == "watch-only":
        ctx.out(proceed="false")
        print("watch-only: reported, nothing else.")
        return 0
    # BEFORE either branch. The no-move path used to return without claiming, so a child that
    # found nothing eligible did real work — it dispatched proof — while the incident still said
    # the retry was unclaimed and a second child could take it.
    # Validate BEFORE claiming. A child that must refuse — the base moved, or the hold it was
    # sent to prove has been thawed — would otherwise consume the one claim the hold is owed and
    # leave the incident with a claim that led nowhere. The claim itself still settles races: it
    # re-reads the incident and stands down if another run got there first.
    # The version check is validation too: a move that cannot be released must not spend a claim.
    current = cl.current_version((lhpc / "pyproject.toml").read_text())
    version = cl.next_patch(current)
    ctx.version = version
    problems = tag_problems(ctx, current, version, base_sha) if moved else []
    # A version that cannot be released is a HOLD, not a failure: nothing is pushed, the run is
    # green with a warning, and a full run reports it in one degraded issue (closed by the first
    # full run whose tags are clean). The hold returns before the claim, as validation must.
    if ctx.mode == "full" and moved:            # the tag check ran: open, comment or close the issue
        _degraded(ctx, "release", {"version": "; ".join(problems)} if problems else {},
                  examined={"version"})
    if problems:
        report_retry_outcome(ctx, "held at plan — " + "; ".join(problems))
        print(f"::warning::held at plan: version {version} cannot be released: "
              + "; ".join(problems))
        ctx.summary(f"## Held at plan — nothing to release\n\nversion {version} cannot be "
                    "released from this `main`:\n\n" + "\n".join(f"- {p}" for p in problems)
                    + "\n\nNothing was pushed. Tag main's version on main, or move `main` past "
                    "the taken tag; the next run checks again whether the version may be "
                    "released.")
        ctx.out(proceed="false")
        return 0
    _check_parent(ctx, [f for f in found if f.status == "frozen"])
    _claim_the_retry(ctx)

    if not moved:
        # A retry exists BECAUSE a stack was held. With nothing else eligible there is no
        # candidate to build, but the held baseline has still never been proved as a whole — so
        # prove it once, here, and publish nothing: no branch, no binary, no release, no image.
        # Without this the retry returned "nothing to do" and the hold went unverified.
        if ctx.retry_of:
            report_retry_outcome(ctx, "nothing eligible moved; proving the held baseline only")
            verdict, proof = _verify_baseline(ctx, [f for f in found if f.status == "frozen"],
                                              _parent_ref(ctx))
            # Settled on either MEASURED outcome. A retry that proved the held composition still
            # fails has discharged its obligation just as much as one that proved it good — what
            # differs is what a maintainer does next, not who owes the work. `unproven` is
            # neither: nothing was measured, so the obligation stays where it was.
            if verdict != "unproven":
                # No attempt record exists on this path — nothing moved, so none was created —
                # and the dispatch inputs are therefore the only statement of who this retry is.
                # Everywhere a record DOES exist, the record decides; see `_settle_parent`.
                _settle_parent(ctx, Attempt(run_id=ctx.run_id, retry_of=ctx.retry_of),
                               f"held baseline {verdict}", proof=proof)
            if verdict == "failed":
                raise Stop("plan", "the held baseline did not pass.",
                           "Nothing was released. The hold stands; the composition it retains "
                           "is itself failing, so investigate before thawing.", code="baseline-red")
            if verdict == "unproven":
                raise Stop("plan", "the held baseline could not be proved at all.",
                           "Nothing was released and nothing was measured, so the retry is "
                           "still owed. Settle the parent by hand or re-run it.",
                           code="baseline-unproved")
        ctx.out(proceed="false")
        return 0

    branch = f"pins/{version}-{ctx.run_id}"

    # ---- the edit -------------------------------------------------------------------------
    bullets = _edit(lhpc, moved, version, locks)

    # LHPC's own contract for a pin: the file must still parse and every consumer must agree.
    mf.pinned_sources(manifest_p.read_text())
    check = subprocess.run([sys.executable, "tools/manifest_pin.py", "--list"], cwd=lhpc,
                           capture_output=True, text=True, check=False)
    if check.returncode != 0:
        raise Stop("prepare", f"the edited manifest fails LHPC's own pin contract:\n\n```\n"
                   f"{check.stderr.strip()[:1000]}\n```",
                   "Nothing was pushed. Fix the edit rule in `bot/manifest.py`.",
                   code="pin-contract")
    # LHPC's own Python pins (bot/pins_check.py): checked by the token-free `pins` job on the
    # same edit, before anything is pushed. Its result is raised HERE, where the checks ran
    # before the split, so every earlier return (watch-only, a held version, nothing moved)
    # stays as it was. Its texts are untrusted: fenced.
    if pins_out.get("checked") is not True:
        raise Stop("prepare", "the `pins` job did not check this candidate.",
                   "Re-run. Nothing was pushed.", code="pins-stale")
    for line in pins_out.get("summary") or []:
        ctx.summary(pins.fenced(str(line), pins.LOCK_DIFF_MAX))
    if stop := pins_out.get("stop"):
        stop = stop if isinstance(stop, dict) else {"observed": stop}
        observed, next_action, detail = (pins.fenced(str(stop.get(k, "")), pins.LOCK_DIFF_MAX)
                                         for k in ("observed", "next_action", "detail"))
        ctx.summary(detail)                    # the issue gets it as diagnostics; so does this
        raise Stop("prepare", observed, next_action, detail)

    # The binaries index this candidate's builds publish into is the one ITS manifest names.
    try:
        binary_index = mf.binary_index(manifest_p.read_text())
    except mf.Unreadable as exc:
        raise Stop("plan", f"the candidate's binary index: {exc}",
                   "Nothing was pushed. Every [stack.binary] index_url must name the same "
                   "index.json or index-v3.json of lhpc-binaries' `binaries` release.",
                   code="candidate-index") from None
    ctx.summary(f"binary index: `{binary_index}`")
    # Decided BEFORE the dry-run exit, so a dry run shows which binaries the move republishes.
    need = binary_rebuilds(mf.binary_stacks(manifest_p.read_text()),
                           mf.recorded_inputs(manifest_p.read_text()), moved)
    ctx.summary(f"binaries to rebuild: {', '.join(need) or 'none'}")

    if ctx.mode == "dry-run":
        ctx.summary("### Dry run — the diff that would be pushed\n\n```diff\n"
                    + git("diff", cwd=lhpc)[:8000] + "\n```")
        ctx.out(proceed="false")
        return 0

    git("checkout", "-q", "-b", branch, cwd=lhpc)
    candidate = commit_candidate(lhpc, version, bullets)

    att = Attempt(run_id=ctx.run_id, state="prepared", version=version, base_sha=base_sha,
                  candidate_sha=candidate, branch=branch, dev_sha=dev_sha,
                  moved_keys=[f.key for f in moved], retry_of=ctx.retry_of,
                  base_ref=base_ref(), inputs=[asdict(f) for f in moved],
                  binary_index=binary_index,
                  notes=[f"moves: {', '.join(f.key for f in moved)}"])
    # The record exists BEFORE the branch is pushed. A push whose reply is lost still happened,
    # and a branch no attempt names is a mutation nothing would ever clean up.
    number = ctx.save_attempt(0, att)
    git("push", "-q", "origin", f"HEAD:refs/heads/{branch}", cwd=lhpc)
    att.runs["ci"] = ctx.record_run(LHPC, ctx.gh.dispatch(LHPC, CI_WORKFLOW, branch))
    ctx.save_attempt(number, att)

    refusal = rehearsal_publish_refusal(att, need)
    if refusal:
        raise Stop("plan", refusal,
                   "A rehearsal may not publish binaries to the rolling index. Move only pins "
                   "no artifact covers, or run it as an ordinary release from `main`.")
    ctx.out(proceed="true", version=version, candidate=candidate, branch=branch,
            attempt_issue=number, binary_stacks=",".join(need),
            binary_stacks_json=json.dumps(need or ["none"]))
    ctx.summary(f"\nCandidate `{candidate[:9]}` on `{branch}`; binaries to rebuild: "
                f"{', '.join(need) or 'none'}; attempt issue #{number}.")
    return 0


def commit_candidate(lhpc: Path, version: str, bullets: list) -> str:
    """Commit the edited checkout as the candidate: TWO commits, the moves first (manifest, scripts,
    version scalars; the bullets in the body), then CHANGELOG.md alone. LHPC's house rules cap a
    commit at two changelog bullets unless it changes CHANGELOG.md alone inside its top section
    (the release section, written once), so one commit carrying both fails CI for every release
    with more than two moves. Returns the candidate (the second commit)."""
    git("add", "-A", cwd=lhpc)
    git("reset", "-q", "--", "CHANGELOG.md", cwd=lhpc)
    git("commit", "-q", "-m", version, "-m", "\n".join(f"- {b}" for b in bullets), cwd=lhpc)
    git("add", "CHANGELOG.md", cwd=lhpc)
    git("commit", "-q", "-m", f"{version}: changelog", cwd=lhpc)
    return git("rev-parse", "HEAD", cwd=lhpc)


def release_commit(lhpc: Path, candidate: str, base: str, version: str) -> str:
    """The release as ONE commit object (the candidate's tree over its base), for the merge-back to
    a `dev` that moved on: the candidate is two commits, and cherry-picking only its tip would
    bring the changelog without the moves."""
    return git("commit-tree", f"{candidate}^{{tree}}", "-p", base,
               "-m", f"{version} (released from main)", cwd=lhpc)


# The wall-clock a publishing run may need, including settling and undoing itself. Derived from
# the release workflow's own job ceilings rather than estimated, because a token that expires
# mid-image leaves a released controller with no image and no credential to repair it — the one
# state this check exists to prevent:
#
#   plan 35 + build 210 x 2 stacks (max-parallel: 1) + prove 300 + release 20 + integrate 20
#   + image 350 + finalize 20 + recover 150  =  1315 min  =  21.9 h
#
# Two stacks, not three: the daemon's sources are all `manual` in policy, so the bot can only
# ever dispatch meshtastic and meshcom. `tests/test_proof.py` re-derives this from the workflow
# and fails if a ceiling is raised without raising this.
MUTATION_BUDGET_H = 22
# One weekly cycle plus a day, so a token that will die before the next scheduled run says so
# while somebody is still watching this one.
NEXT_RUN_DAYS = 8


def _credential_problem(expiry: str, mode: str) -> str:
    """"" when this run may proceed. A publishing run needs enough credential left to finish AND
    to recover; a read-only run needs none of that and is never refused for it."""
    if mode in ("watch-only", "dry-run"):
        return ""
    if not expiry:
        # Absent is not "never expires": it is "not stated". Say so rather than assume.
        print("the release token reports no expiry — treated as unknown, not as unlimited")
        return ""
    import datetime as _dt
    try:
        when = _dt.datetime.strptime(expiry.strip()[:19], "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=_dt.UTC)
    except ValueError:
        print(f"the release token's expiry {expiry!r} could not be read — treated as unknown")
        return ""
    left = when - _dt.datetime.now(_dt.UTC)
    if left <= _dt.timedelta(hours=MUTATION_BUDGET_H):
        return (f"the release token expires {expiry} — less than the {MUTATION_BUDGET_H} h a "
                f"publishing run may need to finish and, if it must, undo itself.")
    if left <= _dt.timedelta(days=NEXT_RUN_DAYS):
        print(f"WARNING: the release token expires {expiry}, before the next weekly run")
    return ""


def _meshtastic_web_sha(version: str) -> str:
    """sha256 of that release's own `build.tar` — the exact artifact the box will fetch."""
    import hashlib
    import urllib.request
    url = f"https://github.com/meshtastic/web/releases/download/v{version}/build.tar"
    with urllib.request.urlopen(url, timeout=180) as r:            # noqa: S310 (fixed host)
        digest = hashlib.sha256()
        while chunk := r.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def _graywolf_sums(version: str) -> dict:
    """The release's own checksums.txt, which is where every recorded digest comes from."""
    import urllib.request
    url = (f"https://github.com/chrissnell/graywolf/releases/download/v{version}/checksums.txt")
    with urllib.request.urlopen(url, timeout=60) as r:             # noqa: S310 (fixed host)
        text = r.read().decode()
    out = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].endswith(".deb"):
            for arch in ("arm64", "armhf", "amd64"):
                if parts[1] == f"graywolf_{version}_{arch}.deb":
                    out[arch] = parts[0]
    return out


# ---------------------------------------------------------------------------- stage: build


def _verify_baseline(ctx: Ctx, frozen, ref: str) -> tuple:
    """Prove the held baseline once, on ONE named commit, and report. Mutates nothing.

    This is the whole of what a frozen-only retry can honestly do: there is no candidate, so
    there is nothing to release — but "we held a stack and never checked the result" is not an
    outcome anybody should accept either.

    The ref is passed IN, from the parent's own record — not resolved from this run's
    environment. A retry dispatched by hand with some other ref would otherwise prove a
    composition its parent never held, which is the same class of mistake as reading a child's
    publication mode from the environment.

    Bound to a commit, not to a branch name. A branch is mutable: a queued lane could run against
    a different commit and be reported as proof of the composition being held, which is the same
    unbound-evidence mistake the prove stage exists to prevent. The commit is captured first, the
    required-case contract is read AT it, and the run is checked against it by the same identity
    rules — right SHA, right workflow, right attempt, required jobs green.
    """
    held = ", ".join(f.key for f in frozen) or "nothing"
    baseline = ctx.gh.ref(LHPC, f"heads/{ref}")
    if not baseline:
        # UNPROVEN, not failed. "Could not check" and "checked and bad" are different answers,
        # and reporting this one as a failure would tell a maintainer the held composition is
        # broken when nothing was measured at all.
        ctx.summary(f"\nThe held baseline could not be proved: `{ref}` could not be read.")
        return "unproven", {}
    # Dispatched at the REF, bound to the SHA. `workflow_dispatch` resolves a branch or a tag
    # and refuses a bare commit ("No ref found for: …"), which is how this path failed the first
    # time it ever ran: the frozen-only proof could not start at all. Binding is unchanged and
    # still does the real work — the run's own head is compared with the baseline captured
    # above, and the check below refuses a ref that moved while the proof was in flight.
    run_id = ctx.gh.dispatch(LHPC, TESTLAB_WORKFLOW, ref, {"release_verify": "true"})
    rec = ctx.record_run(LHPC, run_id)
    run = _wait(ctx, rec, BOUNDS["testlab"])
    at = Attempt(run_id=ctx.run_id, candidate_sha=baseline)   # identity is asked of the commit
    identity, offlane, outcome = _run_problems(ctx, at, "testlab", rec, run, REQUIRED_TESTLAB)
    junit = ctx.gh.artifact_member(LHPC, run_id, "testlab-logs-release-verify",
                                   "junit-release.xml", rec.get("attempt", 1))
    unreadable, red = _release_case_problems(
        junit, required_release_cases(ctx.gh.file_at(LHPC, RELEASE_CASES_PATH, baseline)))
    moved = []
    if ctx.gh.ref(LHPC, f"heads/{ref}") != baseline:
        moved.append(f"`{ref}` moved while the baseline was being proved — the result "
                     f"answers for a commit that is no longer released")
    problems = identity + offlane + outcome + unreadable + red + moved

    # `failed` is reserved for a MEASURED negative, and that takes PRECEDENCE, not a majority
    # vote. Anything saying this evidence cannot be trusted to describe the held composition —
    # a run that is not the one dispatched, a cancelled or timed-out run, a missing or unparsable
    # artifact, no case list, a ref that moved under the proof — makes the answer "could not
    # check", however red the rest of it looks.
    #
    # Reading it as `outcome or red` alone was wrong in exactly the combination that matters: red
    # evidence from an INVALID execution was reported as a measured failure, which says a held
    # composition is broken on the strength of a run that never answered for it, and discharges a
    # retry that measured nothing. Each half had a test; their combination did not.
    uncheckable = identity + unreadable + moved
    measured = bool(outcome or red or offlane) and not uncheckable
    # `unreadable` is in that list ON PURPOSE, and it has a cost worth knowing. A lane that
    # concluded failure but died before uploading its JUnit is red in a way a human would call
    # measured; here it is `unproven`, so the parent stays owing and a person has to settle it.
    # The trade is deliberate: what the lane concluded is not the same as which stack it blamed,
    # and holding an upstream pin is a claim about the second. Paying an occasional manual
    # settlement is cheaper than freezing the wrong project on evidence nobody could read.
    #
    # `offlane` counts as measured HERE and not in `stage_prove`, and the difference is the
    # question being asked. There it is "may this bot name a stack and freeze its pin?", and an
    # ordinary job's red names nobody. Here it is only "does the held composition still pass?",
    # and a required job that ran on this commit and concluded failure answers that: no. This is
    # the live kiss-regression shape — release lane red AND the ordinary `testlab` job red — and
    # calling it `unproven` would leave the parent owing forever on evidence that exists.
    ctx.summary(f"\nNothing eligible moved, so nothing was released. The held baseline "
                f"({held}) was proved at `{baseline[:9]}`: "
                + ("every required case passed." if not problems else
                   ("**it did not pass** — " if measured else
                    "**it could not be measured** — ") + "; ".join(problems[:5]))
                + f"\n\nLane run: {run.get('html_url', run_id)}")
    if not problems:
        return "passed", rec
    return ("failed" if measured else "unproven"), rec


def _check_parent(ctx: Ctx, frozen) -> None:
    """A retry answers for ITS parent's composition, or it answers for nothing.

    Execution identity is checked elsewhere; this is identity RELATIVE to the parent. The child
    reads the parent's own record and refuses if the ground it was sent to prove has moved: a
    different base, or holds that are no longer in the policy it just read. Reporting a green run
    against a composition nobody held would be the worst possible outcome — it reads as proof
    that the held revision is fine.
    """
    if not ctx.retry_of:
        return
    parent = next((a for _n, a in ctx.open_attempts() if a.run_id == ctx.retry_of), None)
    if parent is None:
        # Settled by hand, or closed after its hold was thawed. The hold it was owed no longer
        # exists to prove, and inventing an obligation here would block a legitimate release.
        ctx.summary(f"\nParent attempt {ctx.retry_of} is no longer open; continuing as an "
                    f"ordinary run.")
        return
    if parent.base_sha and parent.base_sha != ctx.gh.ref(LHPC, f"heads/{base_ref()}"):
        raise Stop("plan", f"the controller moved since attempt {ctx.retry_of} was held "
                   f"({parent.base_sha[:9]} -> now something else).",
                   "This retry would prove a composition its parent never held. Settle the "
                   "parent and let the next scheduled run start from the new base.")
    missing = [k for k in parent.frozen if k not in {f.key for f in frozen}]
    if missing:
        raise Stop("plan", "the hold this retry was sent to prove is not in the policy any "
                   f"more: {', '.join(missing)}.",
                   "Somebody thawed it. A run proving a composition nobody holds is not "
                   "evidence; re-run the ordinary release instead.")


def _parent_ref(ctx: Ctx) -> str:
    """The controller ref THIS RETRY'S PARENT was planned from.

    Not this run's environment: a retry dispatched by hand, or re-dispatched with different
    inputs, must still answer for the composition its parent held. Falls back to this run's own
    base when there is no parent to ask — an ordinary run answers for itself.
    """
    if ctx.retry_of:
        parent = next((a for _n, a in ctx.open_attempts() if a.run_id == ctx.retry_of), None)
        if parent is not None:
            return parent.base_ref
    return base_ref()


def _settle_parent(ctx: Ctx, att: Attempt, outcome: str, proof: dict | None = None) -> None:
    """Hand the retry obligation back with its TERMINAL result, and close the parent.

    The claim only says a child took the work. Until this is written the parent still owes a
    retry — deliberately, because a child cancelled straight after claiming must leave the
    obligation with somebody. So this runs when the child's own outcome is known and never at
    claim time, which is the difference between transferring responsibility and dropping it.

    **Identity comes from the child's RECORD, never from this dispatch.** `att.retry_of` names the
    parent and `att.run_id` names the retry, both written when the child was planned. Reading them
    from `ctx` instead made settlement depend on inputs only the automatic dispatch carries: an
    operator running `finish` on that child by hand supplies an attempt id and nothing else, so
    the child closed, this returned at once, and the parent stayed unresolved and blocked every
    later release — with no way to reach it, because `recover` on a parent whose child already
    released refuses on the version it now sees held by a different commit.

    The hold and its incident are untouched: they are lifted by hand, and a settled hold must not
    keep blocking unrelated releases.
    """
    if not att.retry_of:
        return
    number, parent = next(((n, a) for n, a in ctx.open_attempts()
                           if a.run_id == att.retry_of), (0, None))
    if parent is None:
        return                                  # already settled, or settled by hand
    parent.retry_run = att.run_id
    if proof:
        parent.runs["baseline"] = proof
    parent.notes.append(f"retry {att.run_id}: {outcome}")
    ctx.save_attempt(number, parent)
    if parent.unresolved:
        ctx.summary(f"\nParent attempt {att.retry_of} recorded this retry but still owes "
                    f"something; leaving it open.")
        return
    ctx.bot_gh.update_issue(BOT, number, state="closed")
    ctx.summary(f"\nParent attempt {att.retry_of} settled ({outcome}); its hold stands until "
                f"somebody thaws it, and it no longer blocks a release.")


def _claim_the_retry(ctx: Ctx) -> None:
    """A retry claims its incident before it changes anything, and only one may.

    The parent cannot tell a dispatch it never sent from one whose reply it lost, so it does not
    decide: it asks the incident. This is the answer. A second child — a duplicate dispatch, or a
    resume that raced — finds the claim already there and stops before it can put a second
    candidate through the same holds.
    """
    if not (ctx.retry_of and ctx.retry_incident):
        return
    held = ctx.bot_gh.comments(BOT, ctx.retry_incident)
    claim = af.claimed_by(held)
    if claim and claim != ctx.run_id:
        raise Stop("plan", f"run {claim} already claimed this retry.",
                   "Nothing was changed. One hold gets one retry; let that run finish.")
    if not claim:
        ctx.bot_gh.comment(BOT, ctx.retry_incident,
                           f"{af.CLAIM}{ctx.run_id} — retrying with the hold in place "
                           f"({ctx.run_url}).")


def report_retry_outcome(ctx: Ctx, outcome: str, att: Attempt | None = None) -> None:
    """Tell the incident what became of its retry. Every outcome, not only failure: an incident
    that says a retry is owed for ever is as misleading as one that claims a hold it never
    wrote."""
    retry_of = att.retry_of if att else ctx.retry_of
    if not retry_of:
        return
    run_id = att.run_id if att else ctx.run_id
    # EVERYTHING here is suppressed, the lookup included. This runs from the `Stop` and
    # `BaseException` handlers in `main`, so anything raised inside it escapes before the run's
    # own failure is reported — and `open_attempts()` is a live API call that raises by design on
    # a corrupt attempt record. A report that cannot be delivered must stay silent, not replace
    # the diagnosis with its own traceback.
    with contextlib.suppress(Exception):        # never turn a report into the run's own failure
        incident = ctx.retry_incident
        if not incident:
            # A hand-run `finish` carries no retry inputs. The parent's own record names the
            # incident it opened, so the report still reaches the right issue.
            parent = next((a for _n, a in ctx.open_attempts() if a.run_id == retry_of), None)
            incident = parent.incident if parent else 0
        if incident:
            ctx.bot_gh.comment(BOT, incident, f"Retry {run_id}: {outcome}")


def rehearsal_publish_refusal(att: Attempt, need) -> str:
    """Why this attempt may not republish binaries, or `""`.

    A rehearsal proves the FREEZE. Publishing a binary built from a rehearsal composition puts it
    in the rolling index every real box installs from, and a rollback afterwards cannot make that
    exposure not have happened. Said at the plan, before anything is dispatched; the build stage
    refuses on the record as well, because a recovery brings its own inputs.
    """
    if att.rehearsal and need:
        return (f"this attempt is planned from `{att.base_ref}`, and its moves would republish "
                f"{', '.join(need)}.")
    return ""


def stage_build(ctx: Ctx) -> int:
    """Publish ONE stack's candidate binaries, one per target it has — the first change to the
    world outside this bot.

    One stack per job: each has its own time bound, and a failure names exactly one entry. The
    entry this attempt owns is taken from the child's OWN validated fragment, never from
    whatever happens to differ in the live index — another publisher's work must never become
    this attempt's rollback expectation.
    """
    stack = os.environ.get("BINARY_STACK", "").strip()
    if not stack or stack == "none":
        print("no binary-covered pin moved — nothing to publish")
        return 0
    number, att = ctx.find_attempt(ctx.attempt_id)
    if not att:
        raise Stop("build", "this run has no attempt record.", "Re-run from the start.")
    if att.rehearsal:
        # The plan refuses this case before dispatching anything; this is the second lock, on the
        # RECORD rather than on the environment, because a recover or a re-run brings its own
        # inputs and must not be able to reinterpret a rehearsal as an ordinary release.
        raise Stop("build", f"attempt {att.run_id} was planned from `{att.base_ref}`, not `main`.",
                   "A rehearsal never publishes a binary. Nothing was dispatched.")

    v3 = att.binary_index == "index-v3.json"
    if not att.index_snapshot:
        live = _live_index(ctx, att.binary_index)
        if v3:
            # Kept as keys: the whole history in the issue body grew towards GitHub's 65,536-
            # character cap. Recovery compares keys; there is no v3 rollback that needs entries.
            # Keyed per unit, from the full entries: a key no longer names its target.
            live = dict(live, stacks={u: [entry_key(e) for e in h]
                                      for u, h in unit_view(live.get("stacks") or {}).items()})
        att.index_snapshot = live
    # Every target the stack already has, from the snapshot: a re-run of this job builds the same
    # set. index.json has one entry per stack: the Pi's.
    units = units_of(stack, att.index_snapshot.get("stacks") or {}) if v3 else [stack]
    att.state = "mutated"
    # The targets build side by side (lhpc-binaries groups builds per stack and target), so
    # they share ONE bound from the first dispatch on: the job's ceiling holds however many
    # targets a stack has and however long their dispatches took.
    deadline = time.monotonic() + BOUNDS["binary"]
    for unit in units:
        # Recorded BEFORE the dispatch: a dispatch whose reply is lost has still started a
        # writer, and recovery must know a publish may exist for this unit.
        if unit not in att.dispatched:
            att.dispatched.append(unit)
        ctx.save_attempt(number, att)
        if f"binary:{unit}" not in att.runs:
            # One publish per unit per attempt: a re-run of this stage waits on the recorded run
            # instead of starting a second writer, which recovery could not tell from the first.
            name, target = split_unit(unit)
            att.runs[f"binary:{unit}"] = ctx.record_run(BIN, ctx.gh.dispatch(
                BIN, BUILD_WORKFLOW, "main", {"stack": name, "source_commit": "",
                                              "lhpc_ref": att.candidate_sha, "smoke_test": "true",
                                              "target": target}))
            ctx.save_attempt(number, att)

    # Every unit is waited for and claimed before any is judged, so a stop at one never leaves
    # a finished sibling unclaimed for recovery to puzzle over.
    runs, entries = {}, {}
    for unit in units:
        rec = att.runs[f"binary:{unit}"]
        runs[unit] = _wait(ctx, rec, max(0.0, deadline - time.monotonic()), att, number)
        entries[unit] = _candidate_entry(ctx, rec, unit, att.candidate_sha)
        if entries[unit]:
            att.published[unit] = entries[unit]
            ctx.save_attempt(number, att)

    # The Pi's build stops the release as before. A PC target's failure is not a stop: it is
    # noted in the attempt and flagged as a degraded binary, which closes itself once published.
    pi = [u for u in units if split_unit(u)[1] == PI_TARGET]
    for unit in pi:
        _judge_build(ctx, att, number, unit, runs[unit], entries[unit], v3)
    pc = [u for u in units if u not in pi]
    seen = {}
    for unit in pc:
        try:
            _judge_build(ctx, att, number, unit, runs[unit], entries[unit], v3)
        except Stop as stop:
            seen[unit] = stop.observed
            att.notes.append(f"{unit} binary not published (a PC target, not a stop): "
                             f"{stop.observed}")
            ctx.summary(f"\n{unit}: {stop.observed} Not a stop: a PC target.")
    if seen:
        ctx.save_attempt(number, att)
    if pc:
        _degraded(ctx, "binary", seen, set(pc))
    return 0


def _judge_build(ctx: Ctx, att: Attempt, number: int, unit: str, run: dict, entry, v3: bool):
    """One unit's build: it finished, it is green, its fragment is claimable, and its entry is
    the live one. Stops otherwise."""
    rec = att.runs[f"binary:{unit}"]
    run_id = int(rec["id"])
    if run.get("timed_out"):
        raise Stop("build", f"the {unit} binary build did not finish within its bound.",
                   "Recovery settles the run before deciding anything; the attempt stays open "
                   "until it can.", detail=run.get("html_url", ""))
    if run.get("conclusion") != "success":
        # A red builder is not by itself an upstream fault: it is just as likely to be the
        # runner, the network, or a cancellation. It attributes only when the build ITSELF says
        # the recipe broke — the same marker the release lane emits, written by the builder at
        # its own compile step and read here, bound to this stack, this run and this candidate.
        # Attributed only from the Pi's build: a PC target's failure never holds a pin.
        if split_unit(unit)[1] == PI_TARGET:
            att.regression = _builder_regression(ctx, split_unit(unit)[0], run_id, run, att)
        if att.regression:
            att.evidence = (f"binary build run {run_id} for {unit} on "
                            f"{att.candidate_sha[:9]}")
            ctx.save_attempt(number, att)
        # The failing gate (the builder's compile, its smoke boot, …) is named by the job and its
        # last log lines — what a firmware or runner move failed on, without opening the run.
        raise Stop("build", f"the {unit} binary build did not succeed "
                   f"({run.get('conclusion')}).",
                   "Recovery restores the index for whatever this attempt published; nothing "
                   "was released.",
                   detail=_red_runs(ctx, {f"binary:{unit}": rec}) or run.get("html_url", ""))
    if not entry:
        raise Stop("build", f"the {unit} build reported success but published no fragment this "
                   f"attempt can claim.",
                   "Nothing was released. Inspect the publish job before re-running.",
                   detail=run.get("html_url", ""))
    live = _live_index(ctx, att.binary_index).get("stacks", {})
    if not (published_first(unit_view(live), unit, entry) if v3
            else _canon(live.get(unit)) == _canon(entry)):
        raise Stop("build", f"the {unit} entry this build produced is not the live one — "
                   f"somebody published in between.",
                   "Nothing was released. Recovery will report the conflict rather than "
                   "overwrite another publisher's entry.", detail=run.get("html_url", ""))
    ctx.summary(f"published {unit}: {entry.get('sha256', '?')[:12]}")


def edit_manifest(text: str, moved, web_digest) -> str:
    """The candidate's manifest text: every moved commit pin, then the web client and the CLI
    (`web_digest(version)` = the sha256 of that release's `build.tar`). Graywolf is moved by the
    caller, which also edits its fetch script. Raises `mf.Unreadable` when the manifest cannot
    carry a move."""
    for f in moved:
        if not f.key.startswith("extra."):
            text = mf.set_pin(text, f.key, f.candidate, f.tag)
    web = next((f for f in moved if f.key == "extra.meshtastic-web"), None)
    cli = next((f for f in moved if f.key == "extra.meshtastic-cli"), None)
    if web:
        text = mf.set_meshtastic_web(text, web.current, web.candidate, web_digest(web.candidate))
    if cli:
        text = mf.set_meshtastic_cli(text, cli.current, cli.candidate)
    return text


def binary_rebuilds(binary_stacks: dict, recorded: dict, moved) -> list:
    """Which published binaries this candidate makes stale.

    A moved component pin makes stale every artifact that COVERS it — that is the pins-must-match
    gate's own rule. A moved pin that is not a commit (`extra.<name>`: the Meshtastic web client,
    the CLI) is invisible to that rule, yet LHPC records its value as a build input in the
    completion marker, and the artifact ships that marker: an un-republished binary then reads
    "not built" on every box, and the reinstall hands back the same stale marker. So such a move
    republishes every binary stack whose covered components RECORD it (`recorded`, read from the
    candidate's manifest). The rule follows the manifest: a renamed stack is still the one
    rebuilt, and a value no artifact records any more (the web client as its own component)
    republishes nothing.
    """
    moved_components = {c for f in moved for c in f.consumers}
    need = {s for s, covers in binary_stacks.items() if moved_components.intersection(covers)}
    for f in moved:
        if f.key.startswith("extra."):
            name = f.key.split(".", 1)[1]
            need |= {s for s, names in recorded.items() if name in names}
    return sorted(need)


def _canon(entry) -> str:
    return json.dumps(entry, sort_keys=True, separators=(",", ":")) if entry else ""


def unrecorded_dispatches(att) -> list:
    """Stacks a publish was STARTED for whose run id was never written down.

    The record is saved before the dispatch precisely so a lost reply leaves a trace, but the
    trace is only the stack name. Recovery cancels and waits by run id, so for these it would
    cancel nothing, wait for nothing, and then read an index a publisher may still be writing.
    """
    return sorted(s for s in att.dispatched if f"binary:{s}" not in att.runs)


def reconcile(dispatched, ours: dict, live: dict, snapshot: dict) -> tuple:
    """Per stack a publish was started for: (restore, no-op, conflict).

    The whole entry is compared, never a few fields: an entry with the same artifact digest but
    different provenance is a different entry, and treating it as ours would let this attempt
    overwrite somebody else's publication.

      restore   the live entry IS the one this attempt produced
      no-op     the live entry is already the snapshot; there is nothing to undo
      conflict  anything else, INCLUDING a dispatch whose own outcome is unknown — an
                unrecorded publish is not evidence that no publish happened
    """
    restore, noop, conflicts = [], [], []
    for stack in dispatched:
        mine, current = ours.get(stack), live.get(stack)
        if mine and _canon(current) == _canon(mine):
            restore.append(stack)
        elif _canon(current) == _canon(snapshot.get(stack)):
            noop.append(stack)
        else:
            conflicts.append(stack)
    return restore, noop, conflicts


# A publish UNIT is one stack built for one target. The Pi's unit keeps the bare stack name, so
# a record written before targets existed, and the index.json path, mean what they always meant.
PI_TARGET = "aarch64-trixie"


def unit_id(stack: str, target: str) -> str:
    return stack if target == PI_TARGET else f"{stack}@{target}"


def split_unit(unit: str) -> tuple:
    """`(stack, target)` of a unit id: the one place a unit becomes a stack-level name."""
    stack, _, target = unit.partition("@")
    return stack, target or PI_TARGET


def unit_view(stacks: dict) -> dict:
    """index-v3 `stacks` keyed by unit: each unit's history is its stack's entries of that
    target, in index order. Every published entry names its target; a key list (`entry_key`
    drops the target) or an entry without one cannot be placed and is refused, so it can never
    pass for the Pi's."""
    view = {}
    for stack, history in stacks.items():
        for e in history or []:
            if not isinstance(e, dict) or not e.get("target"):
                raise Unreadable(f"an index-v3 entry of {stack} names no target")
            view.setdefault(unit_id(stack, e["target"]), []).append(e)
    return view


def units_of(stack: str, view: dict) -> list:
    """The units a moved `stack` is built for: the Pi's, and every other target the stack's
    history already carries. A stack's first entry for a new target comes from its own lane,
    never from this bot."""
    return [stack] + sorted(u for u in view if u != stack and split_unit(u)[0] == stack)


def composition(e: dict) -> tuple:
    """What a box compares before it downloads (index-v3.json): an entry of the same composition
    REPLACES the older one in the history; any other composition is kept beside it."""
    return (e.get("target"), e.get("channel"), sorted((e.get("components") or {}).items()),
            sorted((e.get("inputs") or {}).items()))


def entry_key(e) -> list:
    """An index-v3 entry as `[filename, sha256, fp, comp]`: `fp` stands for the whole entry and
    `comp` for its composition (each the first 16 hex of a sha256). A key is returned as it is,
    so a record holding full entries (written before keys) and one holding keys compare alike."""
    if isinstance(e, list):
        return e

    def digest(value) -> str:
        return hashlib.sha256(_canon(value).encode()).hexdigest()[:16]
    return [e.get("filename"), e.get("sha256"), digest(e), digest(composition(e))]


def _same_build(a: dict, b: dict) -> bool:
    """The same published artifact, compared on everything the fragment states. `inputs`,
    `published_at` and `build_run` are the publisher's own fields in index-v3.json; the fragment
    has none of them."""
    def core(e):
        return {k: v for k, v in e.items() if k not in ("inputs", "published_at", "build_run")}
    return _canon(core(a)) == _canon(core(b))


def own_entry(att, stack: str, history) -> tuple:
    """`(entry, legacy)`: this attempt's OWN live entry of `stack`, positively: its `build_run`
    is the recorded build run's id AND attempt, and it agrees with the fragment on everything the
    fragment states. An entry of the same build that someone else published (another run, or a
    re-run this bot did not ask for) is not ours. `legacy`: no own entry, but one that matches the
    fragment carries no `build_run` (published before the publisher wrote it), so whose it is
    cannot be told."""
    rec, frag = att.runs.get(f"binary:{stack}"), att.published.get(stack)
    if not isinstance(rec, dict) or not frag:
        return None, False
    run = f"{rec['id']}.{rec.get('attempt', 1)}"
    same = [e for e in history or [] if _same_build(e, frag)]
    own = next((e for e in same if e.get("build_run") == run), None)
    return own, own is None and any("build_run" not in e for e in same)


def _ours_in(history: list, mine: dict):
    """This attempt's entry in a stack's index-v3 history (by filename and digest), or None."""
    for e in history or []:
        if e.get("filename") == mine.get("filename") and e.get("sha256") == mine.get("sha256"):
            return e
    return None


def published_first(stacks: dict, stack: str, entry: dict) -> bool:
    """index-v3.json: this build's entry is the NEWEST of its stack, and it is this build's (the
    whole fragment-stated entry, not a few fields)."""
    history = stacks.get(stack) or []
    return bool(history) and _ours_in(history[:1], entry) is not None \
        and _same_build(history[0], entry)


def reconcile_v3(dispatched, ours: dict, live: dict, snapshot: dict) -> tuple:
    """index-v3.json, per stack a publish was started for: (no-op, conflict). There is no restore:
    the history keeps every other composition, and B1 has no v3 rollback.

      no-op     nothing reached the index (live is the snapshot), or our entry is a NEW
                composition: only a controller with exactly these pins and inputs selects it
      conflict  our rebuild REPLACED a composition the snapshot already had (an older
                controller's proven entry is gone), or the outcome is unknown or foreign
    """
    noop, conflicts = [], []
    for stack in dispatched:
        mine, history = ours.get(stack), live.get(stack) or []
        before = snapshot.get(stack) or []
        found = _ours_in(history, mine) if mine else None
        keys = [entry_key(e) for e in history]
        if found is None:
            (noop if keys == [entry_key(e) for e in before] else conflicts).append(stack)
        elif _same_build(found, mine) and not any(entry_key(e)[3] == entry_key(found)[3]
                                                    for e in before):
            noop.append(stack)
        else:
            conflicts.append(stack)
    return noop, conflicts


ARTIFACT_NAME = re.compile(r"(?P<stack>[a-z0-9-]+)-(?P<sha>[0-9a-f]{64})\.tar\.zst\Z")


def entry_from_fragment(raw, stack: str, candidate_sha: str, target: str = PI_TARGET):
    """The index entry a build claims to have published, or `None`.

    The fragment comes out of the build container, which is the least trusted thing this bot
    reads: it later becomes the expectation a rollback is judged against, so a fragment that is
    merely well-formed JSON is not enough. It must name THIS stack (present, never defaulted —
    a missing key used to pass as the stack we hoped for), carry a content-addressed filename
    that agrees with its own digest, say it was built from THIS candidate, and for THIS target
    (the publisher binds it to the dispatched one; a fragment of another target is another
    unit's). Anything else is a build whose output this attempt cannot claim.
    """
    try:
        frag = json.loads(raw) if raw else None
    except ValueError:
        return None
    if not isinstance(frag, dict):
        return None
    if frag.pop("stack", None) != stack:
        return None
    name = ARTIFACT_NAME.fullmatch(str(frag.get("filename", "")))
    if not name or name["stack"] != stack or name["sha"] != frag.get("sha256"):
        return None
    if frag.get("lhpc_commit") != candidate_sha:
        return None
    if frag.get("target") != target:
        return None
    frag["url"] = ("https://github.com/" + BIN + "/releases/download/binaries/"
                   + frag["filename"])
    return frag


def _builder_regression(ctx: Ctx, stack: str, run_id: int, run: dict, att: Attempt) -> list:
    """`[stack]` when THIS builder execution blamed the recipe for THIS candidate, else `[]`.

    Deliberately narrow, and bound at every step. `conclusion == "failure"` only — a cancelled or
    timed-out builder says nothing about upstream. The builder must have written the evidence
    file at its own compile step, naming exactly the stack it was dispatched for. And the
    evidence must answer for THIS execution: a marker alone only says "some meshtastic build
    broke once", which is not grounds to hold an upstream pin. So the run id, the run attempt and
    the controller candidate are compared against what this attempt actually dispatched.

    Anything else is an unclassified failure and gets an ordinary report — the right outcome for
    a runner that died, a registry that was unreachable, or evidence from some other run.
    """
    if run.get("conclusion") != "failure":
        return []
    rec = att.runs.get(f"binary:{stack}") or {}
    raw = ctx.gh.artifact_member(BIN, run_id, f"out-{stack}-{run_id}", f"{stack}.regression",
                                 rec.get("attempt", 1))
    text = raw.decode("utf-8", "replace") if raw else ""
    if af.attributed_stacks(text) != [stack]:
        # It may only blame the stack it was dispatched for; anything else is a builder that has
        # lost track of what it was building.
        return []
    # The run GitHub returned must be the execution this attempt started. A re-run keeps the run
    # id while the attempt number changes, so evidence written by an earlier execution would
    # otherwise be read as what a later red one proved. The builder SHA is compared against the
    # BUILDER record — it is the builder repo's head, not the controller candidate.
    for what, got, want in (("workflow", run.get("workflow_id"), rec.get("workflow")),
                            ("run attempt", run.get("run_attempt", 1), rec.get("attempt", 1)),
                            ("builder commit", run.get("head_sha"), rec.get("sha"))):
        if not want:
            # Nothing recorded to compare against. Absence is not agreement: a record this bot
            # cannot check is a record it must not hold an upstream pin on.
            ctx.summary(f"\nignoring {stack} build evidence: this attempt recorded no {what} "
                        f"for the run it dispatched, so the evidence cannot be tied to it")
            return []
        if got != want:
            ctx.summary(f"\nignoring {stack} build evidence: the run GitHub returned has "
                        f"{what} {got}, not the {what} {want} this attempt dispatched")
            return []
    for field, expected in (("builder-run", str(run_id)),
                            ("builder-attempt", str(rec.get("attempt", ""))),
                            ("lhpc-commit", att.candidate_sha)):
        got = _evidence_field(text, field)
        if not expected or got != expected:
            ctx.summary(f"\nignoring {stack} build evidence: {field} is {got or 'absent'}, not "
                        f"{expected or 'anything this attempt can check'} — it does not answer "
                        f"for this execution")
            return []
    return [stack]


def _evidence_field(text: str, field: str) -> str:
    """One `field: value` line of the builder's evidence file, or `""`."""
    for line in text.splitlines():
        head, sep, rest = line.partition(":")
        if sep and head.strip() == field:
            return rest.strip()
    return ""


def _candidate_entry(ctx: Ctx, rec: dict, unit: str, candidate_sha: str):
    """`entry_from_fragment` on the build job's own artifact, from the recorded attempt — the
    fetch, nothing more. `unit` is a unit id; the artifact and the fragment name its stack."""
    run_id = int(rec["id"])
    stack, target = split_unit(unit)
    return entry_from_fragment(
        ctx.gh.artifact_member(BIN, run_id, f"out-{stack}-{run_id}", ".frag.json",
                               rec.get("attempt", 1)),
        stack, candidate_sha, target)


def _live_index(ctx: Ctx, name: str) -> dict:
    """The published index this attempt publishes into (`index.json` or `index-v3.json`, as the
    candidate's manifest names it), read through the AUTHENTICATED API.

    Not the public download URL: that is served by a CDN which can return the previous bytes
    for a while after a pointer switch, and a rollback decided on stale bytes is a decision
    about the past.
    """
    return json.loads(ctx.gh.release_asset(BIN, "binaries", name))


# ---------------------------------------------------------------------------- stage: prove


def prove_verdict(ctx: Ctx, att: Attempt, number: int, settled: bool = False) -> tuple:
    """`(problems, lane_only, junit)`: THE judgement of this attempt's recorded CI and testlab runs
    (identity, off-lane, outcome, the release lane's JUnit cases). `stage_prove` and recovery
    both ask it, so "proven" means one thing. `lane_only`: the lane's own cases were red and
    nothing questions the runs' identity, the only shape that may name a stack.

    `settled` (recovery): the runs are judged as they stand after recovery cancelled them; no
    failed job is re-run and no degraded-gate report is written. The judgement is the same."""
    identity, outcome = [], []
    ci_wait = ci_bound(ctx.gh.file_at(LHPC, CI_WORKFLOW_PATH, att.candidate_sha))
    for name, required, bound in (("ci", REQUIRED_CI, ci_wait),
                                  ("testlab", REQUIRED_TESTLAB, BOUNDS["testlab"])):
        rec = att.runs.get(name)
        if not rec:
            identity.append(f"{name}: this attempt never recorded a run")
            continue
        run = (ctx.gh.wait(rec["repo"], int(rec["id"]), BOUNDS["settle"], poll_s=15, rerun=False)
               if settled else _wait(ctx, rec, bound, att, number, external=(name == "testlab")))
        got_identity, got_offlane, got_outcome = _run_problems(ctx, att, name, rec, run,
                                                                required)
        if name == "testlab" and not run.get("timed_out") and not settled:
            # A transfer that stayed unavailable through every re-run proves nothing either way:
            # `unproven, external` — in identity, so it can never attribute a stack. It is
            # retried by the next scheduled run, and its gate is reported as degraded.
            unresolved = run.get("external_unresolved") or []
            if unresolved:
                identity.append("testlab: unproven, external — " + "; ".join(unresolved))
            # A gate is examined only when its job succeeded on the attempt judged: a job that
            # was red for any other reason says nothing about the outage, so it closes nothing.
            try:
                green = {j.get("name") for j in ctx.gh.jobs(LHPC, int(rec["id"]),
                                                            run.get("run_attempt", 1))
                         if j.get("conclusion") == "success"}
            except GitHubError:
                green = set()           # a report that cannot be read closes nothing
            _degraded(ctx, "gate", {u.split(":", 1)[0]: u for u in unresolved},
                      examined=set(EXTERNAL_JUNIT) & green)
        # A measured red OUTSIDE the release lane disqualifies an attribution exactly as a broken
        # identity does, so it joins the same list here: the lane did not name it, and holding an
        # upstream pin for it would freeze the wrong project.
        identity += got_identity + got_offlane
        # Only the LANE's own outcome may accompany an attribution. A red CI run is a different
        # run answering a different question.
        (outcome if name == "testlab" else identity).extend(got_outcome)
    problems = identity + outcome

    lab = att.runs.get("testlab")
    junit = ctx.gh.artifact_member(LHPC, int(lab["id"]), "testlab-logs-release-verify",
                                   "junit-release.xml", lab.get("attempt", 1)) if lab else None
    unreadable, red = _release_case_problems(
        junit, required_release_cases(
            ctx.gh.file_at(LHPC, RELEASE_CASES_PATH, att.candidate_sha)))
    # A stack may be named when the lane's cases failed and NOTHING questions the run's identity.
    # The lane's own red conclusion is expected here and does not disqualify it. Evidence this bot
    # could not read never blames an upstream project either, and needs no separate guard: the
    # helper reports EITHER what it could not read OR what it read as red, never both, so `red`
    # is non-empty only when the evidence was readable.
    lane_only = bool(red) and not identity
    problems += unreadable + red
    return problems, lane_only, junit


def stage_prove(ctx: Ctx) -> int:
    """Every required job succeeded ON THIS CANDIDATE, and the release lane actually ran its
    cases.

    A job name and a green tick are not proof: the branch is mutable, a run can be re-run, and
    a lane can report success having skipped everything. So each result is bound to the run
    this attempt started, to that run's attempt number, and to the candidate commit — and the
    lane's own JUnit is read for the cases it must have run.
    """
    started = time.monotonic()
    number, att = ctx.find_attempt(ctx.attempt_id)
    if not att:
        raise Stop("prove", "this run has no attempt record.", "Re-run from the start.")
    testlab = ctx.gh.dispatch(LHPC, TESTLAB_WORKFLOW, att.branch, {"release_verify": "true"})
    att.runs["testlab"] = ctx.record_run(LHPC, testlab)
    ctx.save_attempt(number, att)
    refused = _dispatch_gate_runs(ctx, att, number, list(GATE_RUNS))

    problems, lane_only, junit = prove_verdict(ctx, att, number)

    if problems:
        # Record WHO the lane blamed, before stopping. Acting on it here would be wrong: the
        # index still holds this attempt's binaries, and a hold written before the rollback
        # would describe a composition that does not exist yet. Recovery acts on this.
        att.regression = af.attributed_stacks(_failure_text(junit)) if lane_only else []
        if att.regression:
            unmarked = af.unattributed_failures(_failure_text(junit))
            att.evidence = (f"release lane run {att.runs['testlab']['id']} attempt "
                            f"{att.runs['testlab']['attempt']} on {att.candidate_sha[:9]}"
                            + ("; " + " ".join(f"UNATTRIBUTED-FAILURE {c}" for c in unmarked)
                               if unmarked else ""))
            ctx.save_attempt(number, att)
        raise Stop("prove", "the candidate is not proven:\n\n"
                   + "\n".join(f"- {p}" for p in problems),
                   "Recovery restores whatever this attempt published and deletes the candidate "
                   "branch; nothing was released.",
                   # The verdict's runs only: an image gate run is never a cause of this stop
                   # (recovery cancels it with every other recorded run).
                   detail=_red_runs(ctx, {k: att.runs[k] for k in ("ci", "testlab")
                                          if k in att.runs}))
    ctx.summary(f"every required job succeeded on `{att.candidate_sha[:9]}`, and the release "
                f"lane ran its cases.")

    withheld, seen, examined = image_gate_verdict(ctx, att, number, refused, started)
    att.withheld = sorted(withheld)
    att.notes += [f"image {v} withheld: " + "; ".join(withheld[v]) for v in att.withheld]
    # The image stage runs in another job and reads `withheld` from the saved record.
    ctx.save_attempt(number, att)
    _degraded(ctx, "image-gate", seen, examined)
    ctx.summary("\n" + ("\n".join(f"image {v} withheld: " + "; ".join(withheld[v])
                                  for v in att.withheld)
                        if att.withheld else "every image gate is green."))
    return 0


def _dispatch_gate_runs(ctx: Ctx, att: Attempt, number: int, keys: list) -> dict:
    """Start the named GATE_RUNS on the candidate branch, each recorded before anything waits.
    A refused dispatch stops nothing: `{key: reason}` comes back, and the images that run gates
    are withheld for that reason."""
    refused = {}
    for key in keys:
        repo, workflow, inputs = GATE_RUNS[key]
        try:
            run_id = ctx.gh.dispatch(repo, workflow, att.branch, dict(inputs))
        except GitHubError as exc:
            refused[key] = f"dispatch refused: {exc}"
            continue
        att.runs[key] = ctx.record_run(repo, run_id)
        ctx.save_attempt(number, att)
    return refused


def _gate_bound(own: float, started: float) -> float:
    """A gate wait's bound: its own, cut to what the prove job has left (never below zero)."""
    left = PROVE_JOB_S - PROVE_MARGIN_S - (time.monotonic() - started)
    return max(0.0, min(own, left))


def _gate_job_problem(att: Attempt, rec: dict, run: dict, job: dict | None) -> str:
    """Why a gate job is not green on this candidate, in the run attempt recorded; "" if it is."""
    if job is None:
        return "no such job in the run"
    if job.get("head_sha") != att.candidate_sha:
        return f"ran on {str(job.get('head_sha'))[:9]}, not the candidate"
    if run.get("run_attempt", 1) != rec.get("attempt", 1):
        return f"run attempt {run.get('run_attempt')} is not the recorded {rec.get('attempt', 1)}"
    if job.get("conclusion") != "success":
        return job.get("conclusion") or "not finished"
    return ""


def image_gate_verdict(ctx: Ctx, att: Attempt, number: int, refused: dict,
                       started: float) -> tuple:
    """`(withheld, seen, examined)` for the image gates, after a green release verdict.

    A gate job is green only when it succeeded on the candidate, in the run attempt recorded.
    Anything else withholds its image with a reason: red, skipped, missing, another commit or
    attempt, a run that did not finish, a refused dispatch, evidence that could not be read.
    `withheld`: image -> reasons. `seen` (every job not green, a flag job included) and `examined`
    feed the `image-gate` degraded issue; only a run whose jobs were read is examined, so a run
    nobody read closes no issue."""
    why, seen, examined = {}, {}, set()     # why: (run key, job) -> why it is not green
    for key in GATE_RUNS:
        names = [j for gates in IMAGE_GATES.values() for k, j in gates if k == key]
        flags = [j for k, j in FLAG_JOBS if k == key]
        rec = att.runs.get(key)
        if key in refused or not rec:
            bad = dict.fromkeys(names, refused.get(key, "never dispatched"))
        else:
            bound = _gate_bound(IMAGE_GATE_WAIT, started)
            try:
                run = _wait(ctx, rec, bound, att, number)
                if run.get("timed_out"):
                    bad = dict.fromkeys(names, f"did not finish within {round(bound / 60)} min")
                else:
                    jobs = {j.get("name"): j for j in ctx.gh.jobs(rec["repo"], int(rec["id"]),
                                                                  rec.get("attempt", 1))}
                    examined.update(names + flags)
                    bad = {n: b for n in names + flags
                           if (b := _gate_job_problem(att, rec, run, jobs.get(n)))}
            except GitHubError as exc:
                bad = dict.fromkeys(names, f"evidence unreadable: {exc}")
        for name, problem in bad.items():
            why[(key, name)] = problem
            seen[name] = (f"{problem}; its image is withheld" if name in names
                          else f"{problem} (reported only, gates nothing)")
    withheld = {image: [f"{j}: {why[(k, j)]}" for k, j in gates if (k, j) in why]
                for image, gates in IMAGE_GATES.items()}
    return {i: r for i, r in withheld.items() if r}, seen, examined


def _red_runs(ctx: Ctx, runs: dict) -> str:
    """Each recorded run with a failing job: a link, the failing jobs and the end of their logs.
    What a maintainer opens first; a run whose jobs cannot be read says so instead."""
    out = []
    for name, rec in runs.items():
        link = f"https://github.com/{rec['repo']}/actions/runs/{rec['id']}"
        try:
            failed = ctx.gh.failing_jobs(rec["repo"], int(rec["id"]), rec.get("attempt", 1))
        except GitHubError as exc:
            out.append(f"- {name}: {link} — its jobs could not be read ({exc})")
            continue
        if not failed:
            continue
        out.append(f"- **{name}**: {link}")
        for job, url, tail in failed:
            out.append(f"  - failing job `{job}` {url}".rstrip())
            if tail:
                out += ["", "    ```", *("    " + ln for ln in scrub(tail).splitlines()),
                        "    ```", ""]
    return "\n".join(out)


def _run_problems(ctx: Ctx, att: Attempt, name: str, rec: dict, run: dict,
                  required) -> tuple:
    """`(identity, offlane, outcome)` — why this run is not evidence, split by KIND.

    * `identity` says "this run does not answer for this candidate at all": a different commit,
      a different workflow, a different attempt, a timeout, a cancellation, a required job that
      is missing or skipped. Nothing here was measured.
    * `offlane` is a MEASURED negative that the release lane did not produce — an ordinary
      required job going red. Something really is broken; the release lane just did not say so,
      and it names no stack.
    * `outcome` is the one thing an attributed regression is expected to produce: this run, or
      the lane job itself, concluded failure because its cases failed.

    All three were once one list, and conflating them disabled the automatic freeze completely:
    a red lane always put a problem in the list, so no failure could ever name the stack that
    caused it. `offlane` is separate from `identity` for the mirror-image reason: it must block
    ATTRIBUTION (freezing an upstream pin for someone else's breakage blames the innocent) while
    still counting as a measured negative when the question is merely "does this still pass?".
    Folding it into `identity` made a doubly-red run — lane red AND ordinary job red, the
    ordinary shape of a broken held baseline — report `unproven` instead of `failed`.
    """
    identity, offlane, outcome = [], [], []
    if run.get("timed_out"):
        return ([f"{name}: did not finish within its bound"], [], [])
    if run.get("head_sha") != att.candidate_sha:
        identity.append(f"{name}: ran on {str(run.get('head_sha'))[:9]}, not on the candidate "
                        f"{att.candidate_sha[:9]}")
    if rec.get("workflow") and run.get("workflow_id") != rec["workflow"]:
        identity.append(f"{name}: is not the workflow this attempt dispatched")
    attempt_no = run.get("run_attempt", 1)
    if attempt_no != rec.get("attempt", 1):
        identity.append(f"{name}: attempt {attempt_no} is not the attempt this run started "
                        f"({rec.get('attempt')})")
    if run.get("conclusion") != "success":
        # ONLY `failure`. A lane whose cases failed concludes failure, and that is the signal.
        # `cancelled` is not: pytest still writes its JUnit on interrupt, so a run somebody
        # cancelled mid-lane publishes a partial file with one marked failure in it — and
        # treating that as the expected shape would freeze a stack on a cancelled run.
        (outcome if run.get("conclusion") == "failure" else identity).append(
            f"{name}: {run.get('conclusion')}")
    jobs = {j["name"]: j for j in ctx.gh.jobs(LHPC, int(rec["id"]), attempt_no)}
    for job_name in required:
        job = jobs.get(job_name)
        if job is None:
            identity.append(f"{job_name}: did not run")
        elif job.get("head_sha") and job["head_sha"] != att.candidate_sha:
            # WHICH COMMIT FIRST, before the conclusion is read at all. As a later branch of the
            # same chain this was unreachable for a red job, so a job that failed on somebody
            # ELSE's commit was classified by its conclusion and counted as a measurement of
            # this one. Nothing that ran elsewhere measured anything here, red or green.
            identity.append(f"{job_name}: ran on another commit")
        elif job.get("conclusion") != "success":
            # The LANE's own red is the expected shape of a regression. Any OTHER required job
            # going red is a different problem: it was measured, but freezing upstream pins for
            # it would blame the innocent while the real cause stays live.
            (outcome if job_name == LANE_JOB and job.get("conclusion") == "failure"
             else offlane if job.get("conclusion") == "failure"
             else identity).append(f"{job_name}: {job.get('conclusion')}")
    return identity, offlane, outcome


def _failure_text(junit: bytes) -> str:
    """The text of FAILING cases only, and the names of any that failed unmarked.

    Two reasons not to search the whole document. A marker in `system-out`, in a skip reason or
    in a passing case is not a failure. And a failure with no marker beside marked ones means
    something happened that nobody attributed — a teardown that left a band held, say — so the
    caller must see it and refuse rather than believe the marker it can read.
    """
    if not junit:
        return ""
    import xml.etree.ElementTree as ET  # noqa: S405
    try:
        root = ET.fromstring(junit)     # noqa: S314
    except ET.ParseError:
        return ""
    out = []
    for case in root.iter("testcase"):
        bad = [e for e in case if e.tag in ("failure", "error")]
        if not bad:
            continue
        text = " ".join((e.get("message") or "") + " " + (e.text or "") for e in bad)
        if af.REGRESSION.search(text):
            out.append(text)
        else:
            # Named so it cannot be read as an attribution, and so `decide` sees a stack it
            # cannot group and refuses.
            out.append(f"UNATTRIBUTED-FAILURE {case.get('name', '?')}")
    return "\n".join(out)


def _release_case_problems(junit: bytes, required) -> tuple:
    """`(unreadable, red)` — what stopped the measurement, and what the measurement found.

    The release lane must have PASSED every case the candidate requires, by name. Counting was
    not enough: fourteen cases named anything at all satisfied a count, so a renamed or replaced
    case stopped proving its stack without stopping the release. The names come from the
    candidate itself, so a release is judged against the list that commit ships.

    Both lists block a release — every caller concatenates them — but they are not the same
    statement. `unreadable` means this bot could not look; `red` means it looked and the lane
    was not green. Only the second is grounds to tell a maintainer a composition is broken, or
    to blame an upstream project for it.

    At most one of the two is ever non-empty: reading has to succeed before there is anything to
    judge. Callers rely on that — a non-empty `red` is by itself proof that the evidence was
    readable.
    """
    if not junit:
        return ["the release lane produced no JUnit — its cases cannot be confirmed"], []
    if not required:
        return [f"the candidate does not state its required cases ({RELEASE_CASES_PATH})"], []
    # The JUnit comes from our own workflow's artifact, not from a third party, and it is
    # parsed only for element names and attributes.
    import xml.etree.ElementTree as ET  # noqa: S405
    try:
        root = ET.fromstring(junit)     # noqa: S314
    except ET.ParseError as exc:
        return [f"the release lane's JUnit could not be read ({exc})"], []
    cases = {c.get("name", ""): c for c in root.iter("testcase")}
    red = []
    for name in sorted(required):
        case = cases.get(name)
        if case is None:
            # Readable evidence that does not contain the case the candidate requires. The lane
            # ran and did not prove it, which is a finding about the lane, not about this bot.
            red.append(f"{name}: the lane did not report it")
        elif case.find("skipped") is not None:
            red.append(f"{name}: skipped — a skip is not proof")
        elif case.find("failure") is not None or case.find("error") is not None:
            red.append(f"{name}: failed")
    return [], red


# GitHub's own ceiling for a job that states none, and the margin over a stated one for queueing
# on hosted runners and the status lag of a poll.
GITHUB_DEFAULT_JOB_MINUTES = 360
CI_WAIT_MARGIN_S = 10 * 60


def ci_bound(workflow_text: str) -> int:
    """How long to wait for LHPC CI: the longest job ceiling (after which CI fails that job
    itself, so waiting up to it can never hide a red run) plus the margin. A job's ceiling is
    its job-level `timeout-minutes`; a job that states none runs up to GitHub's default, so it
    counts as that default. A workflow with no jobs, or one that cannot be read, gets the
    default too. The bound used to be a constant below the CI's own: at 40 min the bot judged
    green, still-running CI "not finished" (green runs took 29-51 min against a 60 min job
    ceiling)."""
    ceilings: dict = {}
    job, job_indent, key_indent, in_jobs = None, None, None, False
    for line in (workflow_text or "").splitlines():
        body = line.strip()
        if not body or body.startswith("#"):
            continue
        lead = len(line) - len(line.lstrip(" "))
        if lead == 0:
            in_jobs = re.fullmatch(r"jobs:\s*(#.*)?", body) is not None
            job = None
            continue
        if not in_jobs:
            continue
        if job_indent is None:
            job_indent = lead
        if lead == job_indent:
            job, key_indent = body.split(":", 1)[0], None
            ceilings[job] = GITHUB_DEFAULT_JOB_MINUTES
            continue
        if job is None:
            continue
        if key_indent is None:
            key_indent = lead
        stated = re.fullmatch(r"timeout-minutes:\s*(\d+)\s*(#.*)?", body)
        if lead == key_indent and stated:
            ceilings[job] = int(stated[1])
    return max(ceilings.values(), default=GITHUB_DEFAULT_JOB_MINUTES) * 60 + CI_WAIT_MARGIN_S


def required_release_cases(text: str) -> list:
    """The case names the candidate's own list declares. [] if it cannot be read."""
    try:
        got = json.loads(text)["required_cases"]
    except (ValueError, KeyError, TypeError):
        return []
    return [str(n) for n in got] if isinstance(got, list) else []


# ---------------------------------------------------------------------------- stage: release


def stage_release(ctx: Ctx) -> int:
    """The commit point: `main` and its tag move together, or neither moves."""
    number, att = ctx.find_attempt(ctx.attempt_id)
    if not att:
        raise Stop("release", "this run has no attempt record.", "Re-run from the start.")
    tag = f"v{att.version}"
    if att.rehearsal:
        # NOT the same thing as "main moved": a rehearsal branch may point at exactly the same
        # commit as main, and that is still a rehearsal. The record says what this attempt is.
        raise Stop("release", f"attempt {att.run_id} was planned from `{att.base_ref}`, not "
                   f"`main`.",
                   "A rehearsal proves the freeze and publishes nothing. Recovery will undo it.")
    now = ctx.gh.ref(LHPC, "heads/main")
    if now != att.base_sha:
        raise Stop("release", f"`main` moved from {att.base_sha[:9]} to {now[:9]} during this "
                   f"run.", "Someone released meanwhile. The index is rolled back and the "
                   "candidate branch deleted; re-run to rebase on the new main.")
    if ctx.gh.ref(LHPC, f"tags/{tag}"):
        raise Stop("release", f"the tag {tag} already exists.",
                   "Recover this attempt by hand: the version was taken by someone else.")

    lhpc = ctx.clone(LHPC, att.branch)
    git("fetch", "-q", "origin", att.candidate_sha, cwd=lhpc)
    git("tag", "-a", tag, "-m", f"{att.version}\n\n"
        + cl.section_of((lhpc / "CHANGELOG.md").read_text(), att.version), att.candidate_sha,
        cwd=lhpc)
    # ONE ref update: a tagless main would let boxes self-update to an unreleased commit.
    git("push", "--atomic", "origin", f"{att.candidate_sha}:refs/heads/main",
        f"refs/tags/{tag}", cwd=lhpc, check=False)

    # Believe the remote, not the exit status: a push can be accepted and its reply lost, or
    # refused while somebody else moved the refs. Released only when BOTH name the candidate
    # (the tag peeled to its commit).
    if ctx.gh.ref(LHPC, "heads/main") != att.candidate_sha \
            or ctx.gh.ref(LHPC, f"tags/{tag}") != att.candidate_sha:
        raise Stop("release", "the atomic push did not take effect.",
                   "Nothing is released. Recover the attempt.")
    att.state = "released"
    att.notes.append(f"released {tag} at {att.candidate_sha[:9]}")
    ctx.save_attempt(number, att)
    # `main` now carries the commit, so the candidate branch is litter. Removed here rather
    # than at the end: every later stage reads the commit, none reads the branch.
    git("push", "-q", "origin", "--delete", att.branch, cwd=lhpc, check=False)
    ctx.out(version=att.version, tag=tag, candidate=att.candidate_sha)
    ctx.summary(f"released **{tag}** — `main` is now {att.candidate_sha[:9]}.")
    return 0


# ---------------------------------------------------------------------------- stage: dev


def stage_integrate(ctx: Ctx) -> int:
    """`dev` gets the patch as a fast-forward, or as a pull request — never as a rewrite."""
    number, att = ctx.find_attempt(ctx.attempt_id)
    if not att:
        raise Stop("integrate", "this run has no attempt record.", "Re-run from the start.")
    if not att.past_commit_point:
        # A `finish` repair completes a release that STANDS. Pointed at a rejected or restored
        # attempt — an operator typo away — this would otherwise integrate a candidate nothing
        # released and cut an image for a tag that does not exist. Recovery owns those.
        raise Stop("integrate", f"attempt {att.run_id} never reached the commit point "
                   f"(state `{att.state}`).",
                   "`finish` repairs a release that stands. This attempt released nothing, so "
                   "there is nothing to integrate or cut an image for; `recover` owns it.")
    if att.integration:
        # A recorded integration is a person's from here on: a PR whose `dev` moves on before it is
        # merged is rebased or landed by hand; re-running this stage does not rebuild it.
        # Idempotent so a repair can re-run it: an attempt that owes integration is closed by
        # running this stage again, and one that does not must not push `dev` a second time.
        print(f"integration already done: {att.integration}")
        return 0
    lhpc = ctx.clone(LHPC, "main")
    git("fetch", "-q", "origin", "dev", cwd=lhpc)
    dev_now = ctx.gh.ref(LHPC, "heads/dev")
    if dev_now != att.base_sha and ctx.gh.is_ancestor(LHPC, att.candidate_sha, dev_now):
        # It already happened and the record did not survive to say so. Believing our own note
        # over the remote is what made this stage impossible to repair: the cherry-pick applies
        # nothing, the commit fails with "nothing to commit", and the attempt can never close.
        att.state = "integrated" if att.state == "released" else att.state
        att.integration = "fast-forward"
        att.notes.append("dev already contains the release")
        ctx.save_attempt(number, att)
        ctx.summary("`dev` already contains the release.")
        return 0
    if dev_now == att.base_sha:
        # `dev` never moved: the release IS its next commit.
        git("push", "-q", "--force-with-lease=refs/heads/dev:" + att.base_sha, "origin",
            f"{att.candidate_sha}:refs/heads/dev", cwd=lhpc)
        att.state = "integrated" if att.state == "released" else att.state
        att.integration = "fast-forward"
        att.notes.append("dev fast-forwarded")
        ctx.save_attempt(number, att)
        ctx.summary("`dev` fast-forwarded to the release.")
        return 0

    branch = f"integrate/{att.version}"
    git("checkout", "-q", "-B", branch, "origin/dev", cwd=lhpc)
    release = release_commit(lhpc, att.candidate_sha, att.base_sha, att.version)
    pick = subprocess.run(["git", "cherry-pick", "-n", release], cwd=lhpc,
                          capture_output=True, text=True, check=False)
    resolved = _resolve_version_conflicts(lhpc, att.version, att.candidate_sha, att.base_sha)
    att.integration = ""
    conflicts = [ln[3:] for ln in git("status", "--porcelain", cwd=lhpc).splitlines()
                 if ln.startswith(("UU ", "AA ", "DU ", "UD "))]
    if pick.returncode != 0 and conflicts:
        # A real conflict is a judgement call. Give the reviewer the release patch itself, with
        # the conflict visible on GitHub — never a resolved-looking branch, never conflict
        # markers, never an empty PR.
        # `cherry-pick -n` keeps no sequencer state, so `--abort` has nothing to abort and the
        # conflicted index stayed: the checkout below then refused and this path never opened its
        # PR. The scratch clone is discarded to the integration branch's start instead.
        git("reset", "-q", "--hard", cwd=lhpc)
        git("checkout", "-q", "-B", branch, att.candidate_sha, cwd=lhpc)
        git("push", "-q", "-f", "origin", f"HEAD:refs/heads/{branch}", cwd=lhpc)
        pr = ctx.gh.pull_request(
            LHPC, branch, "dev", f"Bring {att.version} back to dev",
            f"`{att.version}` was released from `main`. `dev` has moved on, and these paths "
            f"conflict:\n\n" + "\n".join(f"- `{c}`" for c in conflicts)
            + "\n\nThe branch is the release commit itself, so the conflict is visible here "
              "rather than resolved by a bot. Version scalars and changelog placement are the "
              "only things this bot resolves automatically.")
        att.state = "integrated" if att.state == "released" else att.state
        att.integration = f"pr:{pr['number']}"
        att.notes.append(f"dev diverged; PR #{pr['number']} opened with the conflict visible")
        ctx.save_attempt(number, att)
        ctx.summary(f"`dev` diverged — pull request #{pr['number']} opened.")
        return 0

    # Two commits, as the candidate is: LHPC caps CHANGELOG bullets at two per commit and exempts only a
    # CHANGELOG-alone commit that copies a released section whole, so the moves and the scalars go first and the
    # released section, placed by `merge_back`, follows on its own (none when dev already had it).
    placed = (lhpc / "CHANGELOG.md").read_text()
    git("checkout", "-q", "origin/dev", "--", "CHANGELOG.md", cwd=lhpc)
    git("add", "-A", cwd=lhpc)
    # a dev that already carries the moves (and keeps its newer cycle's scalars) leaves nothing for (1')
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=lhpc, check=False).returncode:
        git("commit", "-q", "-m", f"{att.version} (released from main)", cwd=lhpc)
    # compared stripped, as `resolved` reports it: merge_back's trailing-newline normalisation alone is no change
    if placed.strip() != (lhpc / "CHANGELOG.md").read_text().strip():
        (lhpc / "CHANGELOG.md").write_text(placed)
        git("add", "CHANGELOG.md", cwd=lhpc)
        git("commit", "-q", "-m", f"{att.version}: changelog (released from main)", cwd=lhpc)
    if git("rev-parse", "HEAD", cwd=lhpc) == git("rev-parse", "origin/dev", cwd=lhpc):
        # dev already carries the moves and the section: nothing to bring back, and GitHub refuses a pull
        # request without a commit
        att.state = "integrated" if att.state == "released" else att.state
        att.integration = "already-on-dev"
        att.notes.append("dev already carries the release's changes; nothing merged back")
        ctx.save_attempt(number, att)
        ctx.summary("`dev` already carries the release's changes — nothing to merge back.")
        return 0
    git("push", "-q", "-f", "origin", f"HEAD:refs/heads/{branch}", cwd=lhpc)
    pr = ctx.gh.pull_request(
        LHPC, branch, "dev", f"Bring {att.version} back to dev",
        f"`{att.version}` was released from `main`. Version scalars and changelog placement "
        f"were resolved automatically ({', '.join(resolved) or 'nothing to resolve'}); "
        f"everything else is the release commit unchanged.\n\nLand it by hand once its checks are green: "
        f"push this branch's head to `dev` as a fast-forward (`git push origin "
        f"<head sha>:refs/heads/dev`). Do not use GitHub's merge buttons (this repository offers squash "
        f"and merge commit, not rebase): a squash puts the changelog and the moves in one commit, which "
        f"LHPC's house rules refuse, and a merge commit breaks `dev`'s required linear history.")
    att.state = "integrated" if att.state == "released" else att.state
    att.integration = f"pr:{pr['number']}"
    att.notes.append(f"dev diverged; PR #{pr['number']} opened")
    ctx.save_attempt(number, att)
    ctx.summary(f"`dev` diverged — pull request #{pr['number']} opened.")
    return 0


def _merge_but_for_the_scalar(repo: Path, path: str, candidate: str, set_version, version: str,
                              base: str = ""):
    """A real three-way merge of one version-bearing file, with the version taken out of the
    argument. Returns the merged text, or `None` if the rest of the file genuinely conflicts.
    `base` is the attempt's base: the candidate is two commits over it, so `<candidate>^` (the
    default, for a one-commit candidate) is no longer the merge base.

    The version line is the ONE thing the two sides are always expected to disagree about, and it
    has a known answer — decided by the caller, and passed in as `version`. So the scalar is set
    to that answer on all three sides before merging, which makes it identical everywhere and
    removes it from the merge; git then decides the rest, which is the part neither side may lose.

    The answer is NOT "dev keeps its own", as this said while that was the rule. It is whichever
    version is genuinely newer, which is only `dev`'s when `dev` has opened a later cycle.

    Rewriting the file from one side, as this used to do, is not a merge in either direction: it
    dropped whatever the OTHER side had changed there while producing a branch that looked
    cleanly resolved.
    """
    try:
        sides = [set_version(git("show", f"{ref}:{path}", cwd=repo), version)
                 for ref in ("origin/dev", base or f"{candidate}^", candidate)]
    except (RuntimeError, ValueError):
        return None                      # absent on a side, or no scalar to set: not ours to do
    with tempfile.TemporaryDirectory() as d:          # OUTSIDE the work tree: `git add -A` runs
        files = []                                    # over it later and would commit strays
        for name, text in zip(("ours", "base", "theirs"), sides, strict=True):
            f = Path(d) / name
            f.write_text(text)
            files.append(str(f))
        r = subprocess.run(["git", "merge-file", "-p", *files],
                           capture_output=True, text=True, check=False, timeout=120)
    if r.returncode != 0:
        return None
    # `git show` is read through a stripping helper, so the merge output loses the final newline
    # and `ruff` fails the very pull request this opens (W292).
    return r.stdout if r.stdout.endswith("\n") else r.stdout + "\n"


def _resolve_version_conflicts(repo: Path, version: str, candidate: str, base: str = "") -> list:
    """The ONE resolution this bot makes: the two version scalars and the changelog placement.

    The scalars go to whichever version is genuinely newer — `dev`'s own if it has opened a later
    cycle, the released one otherwise — and the released section is inserted in version order.
    Both halves move together, because the controller gates that the newest changelog section
    equals the version scalar, and fixing either alone fails that gate.

    Everything else in those files is MERGED, not chosen. A file whose remainder really does
    conflict is left conflicted and unstaged, so it reaches the pull request for a person —
    which is the whole point of opening one.
    """
    resolved = []
    dev_version = cl.current_version(git("show", "origin/dev:pyproject.toml", cwd=repo))

    # Which scalar `dev` should end up with is decided by comparing it with the version being
    # RELEASED, not with the base.
    #
    #   dev NEWER than the release -> somebody deliberately opened a cycle of their own (0.4.0).
    #                                 That is a real decision and this bot does not overwrite it.
    #   otherwise                  -> `dev`'s scalar is simply an older one. Keeping it leaves
    #                                 `dev` claiming a version older than the release it just
    #                                 absorbed, and the controller's own gate — the newest
    #                                 changelog section must equal the version scalar — then
    #                                 rejects the correctly ordered changelog.
    #
    # Comparing against the BASE instead looked equivalent and is not: `dev` differs from the base
    # whenever the PREVIOUS merge-back PR is still unmerged, which is the ordinary state, since
    # this bot opens a PR for a person to merge. `dev` 0.3.14 with base 0.3.15 releasing 0.3.16
    # would then have been read as "dev opened its own cycle" and left at 0.3.14 under a 0.3.16
    # section — the very inconsistency this resolution exists to prevent.
    # `version_order`, not `version_tuple`: a scalar on `dev` is written by a person and may carry
    # a pre-release marker. `0.4.0rc1` IS a newer cycle and must be kept; ordering it by the
    # numbers in front says so, where a strict triple parse would raise. And that raise mattered:
    # this runs AFTER the commit point, so an exception here leaves a release standing with no
    # integration branch and an attempt owing one.
    try:
        keep = cl.version_order(dev_version) > cl.version_order(version)
    except ValueError:
        # A scalar that does not BEGIN with a version number. Nothing can be inferred from it,
        # so take the released patch — the value the controller's own consistency gate expects —
        # and let the resolution note below name what it replaced, on a branch a person merges.
        keep = False
    target = dev_version if keep else version

    for path, setter in (("pyproject.toml", cl.set_pyproject_version),
                         ("lhpc/version.py", cl.set_version_module)):
        merged = _merge_but_for_the_scalar(repo, path, candidate, setter, target, base)
        if merged is None:
            continue                     # stays conflicted -> the PR shows a person the reason
        (repo / path).write_text(merged)
        git("add", path, cwd=repo, check=False)
        why = ("dev's own newer cycle kept" if keep else
               f"advanced to the released patch from {dev_version}")
        resolved.append(f"{path}: merged, version -> {target} ({why})")

    ours = git("show", f"{candidate}:CHANGELOG.md", cwd=repo)
    dev_log = git("show", "origin/dev:CHANGELOG.md", cwd=repo)
    section = cl.section_of(ours, version)
    if section:
        # Not a merge: where a released section belongs relative to dev's unreleased one is a
        # decided ordering, and `merge_back` owns it.
        merged = cl.merge_back(dev_log, section, version)
        (repo / "CHANGELOG.md").write_text(merged)
        git("add", "CHANGELOG.md", cwd=repo, check=False)
        # Say what HAPPENED, not what was attempted. `merge_back` is idempotent: if `dev` already
        # carries a section for this version it keeps its own and inserts nothing. Reporting an
        # insertion anyway told a pull request's reviewer that the released notes had been placed
        # when dev's — possibly different — text was kept and the cherry-picked one discarded.
        # Compared on the STRIPPED text: `merge_back` normalises the trailing newline, and the
        # caller's `dev_log` has usually already lost it, so a raw `!=` would call every no-op an
        # insertion — the same trap in miniature.
        resolved.append(f"CHANGELOG.md: {version} inserted in version order"
                        if merged.strip() != dev_log.strip() else
                        f"CHANGELOG.md: unchanged — `dev` already has a {version} section, and "
                        f"the released one was NOT merged into it")
    return resolved


# ---------------------------------------------------------------------------- stage: image


def stage_image(ctx: Ctx) -> int:
    number, att = ctx.find_attempt(ctx.attempt_id)
    if not att:
        raise Stop("image", "this run has no attempt record.", "Re-run from the start.")
    if not att.past_commit_point:
        # A `finish` repair completes a release that STANDS. Pointed at a rejected or restored
        # attempt — an operator typo away — this would otherwise integrate a candidate nothing
        # released and cut an image for a tag that does not exist. Recovery owns those.
        raise Stop("image", f"attempt {att.run_id} never reached the commit point "
                   f"(state `{att.state}`).",
                   "`finish` repairs a release that stands. This attempt released nothing, so "
                   "there is nothing to integrate or cut an image for; `recover` owns it.")
    tag = f"v{att.version}"
    att.image_tag = tag
    ctx.save_attempt(number, att)
    built = [v for v in IMAGE_VARIANTS if v not in att.withheld]
    withheld = f" (withheld by its gate: {', '.join(att.withheld)})" if att.withheld else ""

    if not ctx.gh.ref(IMG, f"tags/{tag}"):
        img = ctx.clone(IMG, "main")
        changelog = img / "CHANGELOG.md"
        changelog.write_text(_image_changelog(changelog.read_text(), att))
        git("add", "-A", cwd=img)
        git("commit", "-q", "-m", f"{tag}: rebuild on loraham-pi-control {tag} "
            f"({att.candidate_sha[:7]})", cwd=img)
        # `withhold:` names the images a gate withheld; the images builder leaves them out.
        git("tag", "-a", tag, "-m",
            f"auto-release: rebuild on loraham-pi-control {tag} ({att.candidate_sha[:7]})\n"
            f"lhpc-commit: {att.candidate_sha}\n"
            + (f"withhold: {' '.join(att.withheld)}\n" if att.withheld else ""), cwd=img)
        git("push", "--atomic", "origin", "HEAD:refs/heads/main", f"refs/tags/{tag}", cwd=img)
        run_id = _find_image_run(ctx, tag)
    else:
        # Resuming. Ask FIRST whether the image is already there: a wait that timed out while the
        # build actually succeeded would otherwise rebuild every variant from scratch.
        done = image_problems(tag, att.candidate_sha, {}, ctx.gh.release_by_tag(IMG, tag),
                              ctx.gh.tag_message(IMG, tag), built, att.withheld)
        if not done:
            att.state = "image-published"
            att.notes.append(f"image {tag} was already published; nothing rebuilt")
            ctx.save_attempt(number, att)
            ctx.summary(f"\nImage `{tag}` was already published.")
            return 0
        # The recorded run is asked by its id. A builder started just before a lost checkpoint
        # may not be listed yet, so "none running" has to hold for the list's lag as well.
        recorded = att.runs.get("image")
        last = ctx.gh.dispatched_run(IMG, int(recorded["id"])) if recorded else {}
        busy = ([last] if last and last.get("status") != "completed" else
                ctx.gh.unfinished_runs(IMG, IMAGE_WORKFLOW, confirm_s=RUN_VISIBLE_S))
        if busy:
            raise Stop("image", f"an image build is still running while {tag} is incomplete.",
                       "Wait for it and re-run `finish`. A second builder on the same tag would "
                       "upload over the first one's assets.",
                       detail="\n".join(str(r.get("html_url", "")) for r in busy))
        # The tag stands and the controller identity stands; only the run is new. `builder_ref`
        # is explicit: without it the images workflow resolves the builder from the TAG, which is
        # the very revision that failed. `main` is the only builder revision that has been
        # through that repository's own CI, and the run records which one it really used.
        run_id = ctx.gh.dispatch(IMG, IMAGE_WORKFLOW, "main",
                                 {"publish_to_tag": tag,
                                  "expected_lhpc_sha": att.candidate_sha,
                                  "builder_ref": "main"})
    att.runs["image"] = ctx.record_run(IMG, run_id)
    ctx.save_attempt(number, att)

    run = _wait(ctx, att.runs["image"], BOUNDS["image"], att, number)
    reasons = image_problems(tag, att.candidate_sha, run, ctx.gh.release_by_tag(IMG, tag),
                             ctx.gh.tag_message(IMG, tag), built, att.withheld)
    if reasons:
        att.notes.append(f"image {tag} not published: {reasons[0]}")
        ctx.save_attempt(number, att)
        raise Stop("image", "the image is not published:\n\n"
                   + "\n".join(f"- {r}" for r in reasons),
                   f"The controller release {tag} STANDS — boxes self-update to it. Only the "
                   f"image is missing, and the previous image is still the latest. Re-run this "
                   f"workflow with mode `finish` once the cause is fixed.",
                   detail=run.get("html_url", ""))
    att.state = "image-published"
    att.notes.append(f"image {tag} published: {', '.join(built)}{withheld}")
    ctx.save_attempt(number, att)
    ctx.summary(f"image **{tag}** published: {', '.join(built)}{withheld}. Integration: "
                f"{att.integration or 'still owed'}.")
    return 0


# The evidence a published image must carry beside each of its variants.
# Everything the image publisher writes for a bot-made release — its `assemble` step is the
# source of truth, and it refuses to publish without any of these. The list was a hand-kept
# subset, so a build whose signature or package report never landed read as a published image.
# The image variants the images builder makes for a bot release, each with the name its image
# file carries (images `config/<variant>.env` IMAGE_NAME).
IMAGE_STEMS = {"lite": "pi-headless", "desktop": "pi-desktop", "pc-headless": "pc-headless"}
IMAGE_VARIANTS = tuple(IMAGE_STEMS)


def image_file(variant: str, version: str) -> str:
    """The published image file of `variant` for release `version`."""
    return f"lhpc-{IMAGE_STEMS[variant]}-{version}.img.xz"


def image_evidence(variants, version: str) -> tuple:
    """Every asset of release `version` that carries `variants`: each image with its evidence,
    the desktop slimming report, and the release-wide files. Nothing else belongs there."""
    return (*(image_file(v, version) for v in variants),
            *(image_file(v, version) + ".sha256" for v in variants),
            *(f"provenance-{v}.json" for v in variants),
            *(f"components-{v}.txt" for v in variants),
            *(f"packages-{v}.txt" for v in variants),
            *(["slim-report-desktop.txt"] if "desktop" in variants else []),
            "SHA256SUMS", "signature.txt", "AUTO-RELEASE")


def image_problems(tag: str, candidate: str, run: dict, release: dict,
                   tag_message: str, variants=IMAGE_VARIANTS, withheld=()) -> list:
    """Why this is not a published image for THIS release. [] when it is.

    A green build is not a published image, and a published image is not THIS release's: the
    release must be out of draft, carry every built variant with its evidence and nothing else
    (no image a gate withheld, no old or other-version file), and its tag must still name the
    controller commit this attempt released.
    """
    out = []
    # A falsy `run` means "not asking about a build" — used to judge whether a release is already
    # complete BEFORE deciding to start one.
    if run and run.get("timed_out"):
        out.append("the build did not finish within its bound")
    elif run and run.get("conclusion") != "success":
        out.append(f"the build concluded {run.get('conclusion')}")
    if not release:
        out.append(f"{tag} has no release")
        return out
    if release.get("draft"):
        out.append("the release is still a draft — its assets were not all verified")
    names = {a["name"] for a in release.get("assets", [])}
    version = tag.removeprefix("v")
    inventory = image_evidence(variants, version)
    missing = [n for n in inventory if n not in names]
    if missing:
        out.append("the release is missing " + ", ".join(missing))
    extra = sorted(names - set(inventory))
    if extra:
        out.append("the release carries assets that are not this release's: " + ", ".join(extra))
    out += [f"{v} was withheld by its gate but is published" for v in withheld
            if image_file(v, version) in names]
    if f"lhpc-commit: {candidate}" not in (tag_message or ""):
        out.append(f"{tag} does not name the controller commit this attempt released")
    return out


def _image_changelog(text: str, att: Attempt) -> str:
    tag = f"v{att.version}"
    line = (f"- Rebuild on `loraham-pi-control` **{tag}** (`{att.candidate_sha[:7]}`); see that "
            f"repo's changelog.\n")
    if "## Unreleased\n" in text:
        head, _, rest = text.partition("## Unreleased\n")
        return f"{head}## {tag}\n{line}{rest}"
    marker = "\n## "
    at = text.find(marker)
    section = f"## {tag}\n\n{line}\n"
    return text[:at + 1] + section + text[at + 1:] if at > 0 else text + "\n" + section


def _find_image_run(ctx: Ctx, tag: str) -> int:
    """The run a TAG PUSH started — the one case with no dispatch reply to read the id from."""
    import time
    for _ in range(30):
        runs = ctx.gh.get(f"/repos/{IMG}/actions/runs?per_page=20")["workflow_runs"]
        for run in runs:
            if run.get("head_branch") == tag:
                return int(run["id"])
        time.sleep(10)
    raise Stop("image", f"no image build appeared for {tag} within five minutes.",
               "The tag is pushed. Re-run with mode `finish` once Actions is healthy.")


# ---------------------------------------------------------------------------- stage: finalize


def _thaw_proved(ctx: Ctx, att: Attempt) -> None:
    """A release that MOVED an input whose bot-written hold had expired has proved it: delete the
    hold from `policy.toml` and close each incident none of whose holds remain. Best-effort after
    the release — a thaw that fails leaves an expired hold, which already holds nothing."""
    try:
        bot = ctx.clone(BOT, "main", token=ctx.bot_token or ctx.token)
        policy_p = bot / "policy.toml"
        policy = up.load_policy(policy_p)
    except (RuntimeError, OSError, ValueError) as exc:
        ctx.summary(f"\nThe policy could not be read for a thaw ({exc}); nothing was thawed.")
        return
    keys = sorted(set(up.expired_holds(policy)) & set(att.moved_keys))
    if not keys:
        return

    def rule(key):
        return (policy["extra"][key.split(".", 1)[1]] if key.startswith("extra.")
                else policy["source"][key])
    incidents = {int(n) for k in keys for n in re.findall(r"/issues/(\d+)", rule(k)["freeze"])}
    try:
        thawed = af.thaw_edit(policy_p.read_text(), keys)
    except (OSError, ValueError) as exc:
        ctx.summary(f"\nThe proved holds on {', '.join(keys)} could not be thawed ({exc}); "
                    f"they have expired and hold nothing. Delete their lines by hand.")
        return
    left = tomllib.loads(thawed)
    # Each incident is closed BEFORE the policy is pushed: an incident stays open while a line
    # naming it is in the policy, so a close that fails leaves both for the next release that
    # moves the input, never an open incident whose hold is already gone. (An incident closed
    # before a later one failed is named by an expired line until then: harmless, it holds nothing.)
    try:
        for number in sorted(incidents):
            still = [k for entries in (left.get("source", {}), left.get("extra", {}))
                     for k, r in entries.items() if f"/issues/{number}" in str(r.get("freeze", ""))]
            if still:
                continue
            ctx.bot_gh.comment(BOT, number, f"Thawed: {', '.join(keys)} moved in {att.version} "
                                            f"and every required check passed ({ctx.run_url}).")
            ctx.bot_gh.update_issue(BOT, number, state="closed")
    except GitHubError as exc:
        ctx.summary(f"\nThe incidents of the proved holds on {', '.join(keys)} could not be closed "
                    f"({exc}); nothing was thawed. The holds have expired and hold nothing; the "
                    f"next release that moves them thaws them again.")
        return
    try:
        policy_p.write_text(thawed)
        git("add", "policy.toml", cwd=bot)
        git("commit", "-q", "-m", f"auto-thaw: {', '.join(keys)} proved by {att.version}", cwd=bot)
        git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=bot)      # never forced
    except (RuntimeError, OSError) as exc:
        ctx.summary(f"\nThe proved holds on {', '.join(keys)} could not be thawed ({exc}); "
                    f"they have expired and hold nothing. Delete their lines by hand.")
        return
    ctx.summary(f"\nThawed the proved holds on {', '.join(keys)}.")


def stage_finalize(ctx: Ctx) -> int:
    """The ONE place an attempt is closed, and only when nothing is owed.

    Integration and the image are separate stages that can each fail on their own. Neither may
    decide the attempt is finished: an image that succeeded would otherwise close over a failed
    integration, and the repair path could never find it again.
    """
    number, att = ctx.find_attempt(ctx.attempt_id)
    if not att:
        print("no attempt to finalize")
        return 0
    if not att.past_commit_point:
        print(f"attempt {att.run_id} never reached the commit point — recovery owns it")
        return 0
    if att.owes:
        att.notes.append(f"left open: still owes {', '.join(att.owes)}")
        ctx.save_attempt(number, att)
        ctx.summary(f"attempt {att.run_id} stays open — still owes {', '.join(att.owes)}.")
        return 0
    att.state = "complete"
    ctx.save_attempt(number, att)
    _thaw_proved(ctx, att)
    report_retry_outcome(ctx, f"released {att.version} with the hold in place — the held stack "
                              f"and every other required case passed", att)
    # A retry that RELEASED has discharged its obligation too. Same settlement as the
    # frozen-only path, in the other place a child can terminate.
    #
    # BEFORE the child's issue is closed, deliberately. Attempt lookup searches OPEN issues, so a
    # crash between the two writes used to leave the parent unresolved and the child unreachable —
    # re-running this stage answered "no attempt to finalize" while the parent blocked every later
    # release. In this order an interruption leaves the child open, which is exactly what a repeat
    # run needs to find; settling twice is harmless, because the second call finds no open parent.
    _settle_parent(ctx, att, f"released {att.version} with the hold in place")
    ctx.bot_gh.update_issue(BOT, number, state="closed")
    ctx.summary(f"attempt {att.run_id} complete: released {att.version}, "
                f"integration {att.integration}, image {att.image_tag}.")
    return 0


# ---------------------------------------------------------------------------- stage: recover


def _replaced(stack: str, live: dict, snapshot: dict) -> str:
    """A v3 conflict line: the stack, and each snapshot entry no longer in the index, by its key."""
    now = [entry_key(e) for e in live.get(stack) or []]
    gone = [k for k in (entry_key(e) for e in snapshot.get(stack) or []) if k not in now]
    return stack + "".join(f"; the snapshot's {k[0]} (sha256 {k[1]}) is no longer in the index"
                           for k in gone)


def _recover_stop(ctx: Ctx, number: int, att: Attempt, outcome: str, stop: Stop,
                  run: dict | None = None) -> Stop:
    """End a recovery that cannot finish. Every scheduled run re-recovers a blocked attempt, and
    the same outcome said each run is noise: an outcome equal to the one last REPORTED for the
    attempt is marked unchanged and `main` reports nothing. Any other outcome is reported, and only
    once its report was filed does `main` write the note and `last_report` (`_remember_report`): a
    report that failed, or a run that died on the way, leaves the record as it was, so the next
    run reports again. The run is red either way, and its job summary says why.

    `outcome` holds nothing that changes from run to run. `run`, the rollback run that failed, is
    named in the note only (`<outcome>: <its url>`): every recovery dispatches a new one, so the
    same failure comes with a new url each time."""
    note = f"{outcome}: {run.get('html_url')}" if run else outcome
    stop.unchanged, stop.recovery = outcome == att.last_report, (number, att, note, outcome)
    return stop


def _remember_report(ctx: Ctx, number: int, att: Attempt, note: str, outcome: str) -> None:
    """After a recovery's report was filed: the note into the record, and the outcome as reported.
    A save that fails only means the next run reports the same outcome once more."""
    att.notes.append(note)
    att.last_report = outcome
    try:
        ctx.save_attempt(number, att)
    except Exception as exc:                                       # noqa: BLE001
        print(f"the report was filed but the record could not be saved: {exc}", file=sys.stderr)


def _withdraw_unproven(ctx: Ctx, number: int, att: Attempt, live: dict) -> dict:
    """An attempt that is NOT proven (`prove_verdict`) takes its own live index-v3 entries out
    (rollback-binary `withdraw-v3`, recorded as `rollback`), and the index is read back. Returns
    the index as it now is. A proven attempt keeps its binaries; installed copies stay either
    way. An own entry published before `build_run` existed cannot be told from a foreign one,
    so it stops recovery for a person to decide."""
    if not att.dispatched or not prove_verdict(ctx, att, number, settled=True)[0]:
        return live
    owned = {s: own_entry(att, s, live.get(s)) for s in att.dispatched}
    legacy = sorted(s for s, (e, old) in owned.items() if old)
    if legacy:
        raise _recover_stop(ctx, number, att, (
            "recovery stopped: the live entry of " + ", ".join(legacy)
            + " matches this attempt's build but names no build_run"), Stop(
            "recover", "this attempt is not proven, and its build of " + ", ".join(legacy)
            + " is live without the run that published it (published before `build_run`), so it "
            "cannot be told from somebody else's.",
            "Nothing was withdrawn. The attempt stays open; withdraw the entry by hand "
            "(rollback-binary, mode withdraw-v3) or keep it, then settle the attempt."))
    keys = {u: [entry_key(e)] for u, (e, _) in owned.items() if e}
    if not keys:
        return live
    # rollback-binary names STACKS, each with the list of its keys to remove: a stack's units
    # (one per target) go into that stack's one list.
    by_stack = {}
    for unit, k in sorted(keys.items()):
        by_stack.setdefault(split_unit(unit)[0], []).extend(k)
    rb = ctx.gh.dispatch(BIN, "rollback.yml", "main", {
        "stacks": ",".join(sorted(by_stack)), "mode": "withdraw-v3",
        "keys_json": json.dumps(by_stack)})
    att.runs["rollback"] = ctx.record_run(BIN, rb)          # recorded BEFORE the wait
    ctx.save_attempt(number, att)
    run = ctx.gh.wait(BIN, rb, BOUNDS["settle"], poll_s=15, rerun=False)
    if run.get("conclusion") != "success":
        raise _recover_stop(ctx, number, att, (
            f"WITHDRAWAL NOT CONFIRMED ({run.get('conclusion') or 'not finished'})"), Stop(
            "recover", "this attempt's unproven binaries could not be withdrawn from "
            "index-v3.json.", "The attempt stays open and blocks new releases. Inspect the "
            "rollback run, then re-run `recover`.", detail=run.get("html_url", "")), run=run)
    live = unit_view(_live_index(ctx, att.binary_index).get("stacks", {}))
    still = sorted(u for u, k in keys.items() if k[0] in [entry_key(e) for e in live.get(u) or []])
    if still:
        raise _recover_stop(ctx, number, att, (
            "withdrawal reported success but the index still holds " + ", ".join(still)), Stop(
            "recover", "the index read back still holds this attempt's entry for "
            + ", ".join(still) + ".", "The attempt stays open. Inspect the rolling release by "
            "hand."))
    att.notes.append("withdrawn, not proven: " + ", ".join(
        f"{s} {k[0][0]}" for s, k in sorted(keys.items())))
    ctx.save_attempt(number, att)
    return live


def stage_recover(ctx: Ctx, run_id: str = "") -> int:
    """Undo what this attempt changed — but only what is provably still this attempt's, and
    only after every writer it started has stopped.

    The order matters. Settling first means a rollback can never race the publisher that is
    still running; reconciling from the child's own recorded entry means another publisher's
    work is reported as a conflict rather than overwritten; and reading the refs before any of
    it means a release whose reply was lost is never undone.
    """
    number, att = ctx.find_attempt(run_id or ctx.attempt_id)
    if not att:
        print("no attempt to recover")
        return 0

    tag = f"v{att.version}"
    main_now = ctx.gh.ref(LHPC, "heads/main")
    tag_sha = ctx.gh.ref(LHPC, f"tags/{tag}")
    released_here = bool(att.candidate_sha) and (
        tag_sha == att.candidate_sha
        or ctx.gh.is_ancestor(LHPC, att.candidate_sha, main_now or att.candidate_sha)
        and main_now == att.candidate_sha)
    decision = recovery_decision(att, main_now, tag_sha, released_here)

    if decision == "released":
        # The REMOTE has just said this attempt's release exists, so the record is behind the
        # world and it is the record that must move. Normalising only from `mutated` left the one
        # shape that needs it most stuck: a candidate needing NO binary publish stays `prepared`
        # through its whole proof, so an accepted atomic push whose journal write was lost kept a
        # `prepared` record. `past_commit_point` was then false, `owes` empty, and recovery said
        # "nothing owed" about a release that had really happened — while the attempt stayed open
        # and blocked every later one, and the finish guards (rightly) refused it. Repeating
        # recover or finish could not resolve it.
        #
        # `OPEN_STATES` matters as much as the negation: it promotes a live pre-commit record and
        # never a terminal one. A `restored` attempt is not past the commit point either, and
        # nothing may promote it to released on a ref coincidence.
        if att.state in OPEN_STATES and not att.past_commit_point:
            att.state = "released"
        att.notes.append("recovery found this attempt's controller release already published — "
                         "its binaries stay; only what it still owes is outstanding")
        ctx.save_attempt(number, att)
        ctx.summary(f"{tag} is released. Nothing rolled back; still owed: "
                    f"{', '.join(att.owes) or 'nothing'}.")
        return 0
    if decision == "conflict":
        raise _recover_stop(ctx, number, att, (
            f"recovery stopped: {tag} exists at {tag_sha[:9]}, not at this attempt's candidate "
            f"{att.candidate_sha[:9]}"), Stop(
            "recover", f"the version {att.version} is held by a different commit.",
            "This attempt stays open. Somebody else released that version; decide by hand what "
            "should happen to this attempt's candidate."))

    # ---- settle every writer this attempt started, BEFORE touching anything -------------
    unsettled = []
    # A publish was started for these and the reply was lost, so there is no run id to cancel or
    # wait for. Silence about them is not evidence, and "no build is running now" is not either:
    # that writer may have finished and published, and nothing ties its entry to this attempt.
    # So such an attempt is never settled here; a person decides.
    forgotten = unrecorded_dispatches(att)
    if forgotten:
        unsettled.append(f"{', '.join(forgotten)} dispatched with no recorded run, so its "
                         f"publisher cannot be identified or waited for")
    for _name, rec in att.runs.items():
        repo = rec.get("repo", BIN) if isinstance(rec, dict) else BIN
        rid = int(rec["id"]) if isinstance(rec, dict) else int(rec)
        ctx.gh.cancel(repo, rid)
    for name, rec in att.runs.items():
        if not (name.startswith("binary:") or name == "rollback"):
            continue
        rid = int(rec["id"]) if isinstance(rec, dict) else int(rec)
        run = ctx.gh.wait(BIN, rid, BOUNDS["settle"], poll_s=15, rerun=False)
        if run.get("timed_out") or run.get("status") != "completed":
            unsettled.append(f"{name} (run {rid}) is still running")
    if unsettled:
        raise _recover_stop(ctx, number, att, "recovery could not settle: " + "; ".join(unsettled),
                            Stop("recover", "a publisher this attempt started has not stopped:\n\n"
                                 + "\n".join(f"- {u}" for u in unsettled),
                                 "The attempt stays open and keeps blocking new releases. Rolling "
                                 "the index back while that job can still write would undo the "
                                 "rollback. Re-run `recover` once it is terminal."))

    # ---- reconcile every stack a publish was STARTED for --------------------------------
    live = _live_index(ctx, att.binary_index).get("stacks", {})
    if att.binary_index == "index-v3.json":
        live = unit_view(live)          # keyed like `dispatched`, `published` and the snapshot
    snapshot = (att.index_snapshot or {}).get("stacks", {})
    for unit in att.dispatched:
        if unit not in att.published:
            # A dispatch whose outcome was never recorded: ask its artifact once more before
            # concluding anything about it. What comes back is WRITTEN DOWN — the rollback is
            # judged against `published`, so an entry known only to this loop would reach the
            # child as no expectation at all, and the child would overwrite whatever it found.
            rec = att.runs.get(f"binary:{unit}")
            entry = (_candidate_entry(ctx, rec, unit, att.candidate_sha)
                     if rec else None)
            if entry:
                att.published[unit] = entry
                ctx.save_attempt(number, att)
    ours = dict(att.published)
    if att.binary_index == "index-v3.json":
        # A history, not a pointer: nothing is restored. An unproven attempt's OWN entries leave
        # it first; then an entry of a NEW composition stays where it is, and a replaced one is a
        # conflict. Only an entry positively ours counts as ours: a same-file entry of another
        # publisher is a changed history, so a conflict.
        live = _withdraw_unproven(ctx, number, att, live)
        restore = []
        mine = {s: e for s in att.dispatched if (e := own_entry(att, s, live.get(s))[0])}
        noop, conflicts = reconcile_v3(att.dispatched, mine, live, snapshot)
        why = ("this attempt's rebuild replaced a composition the index already served, or the "
               "outcome of this attempt's own build is unknown")
        conflicts = [_replaced(c, live, snapshot) for c in conflicts]
    else:
        restore, noop, conflicts = reconcile(att.dispatched, ours, live, snapshot)
        why = ("somebody published in between, or the outcome of this attempt's own build is "
               "unknown")

    if conflicts:
        raise _recover_stop(ctx, number, att, (
            f"recovery stopped ({att.binary_index}): the live entry for {', '.join(conflicts)} is "
            "not one this attempt may leave or restore"), Stop(
            "recover", f"the binary index ({att.binary_index}) holds an entry this attempt cannot "
            "claim:\n\n" + "\n".join(f"- {c}" for c in conflicts),
            f"Nothing was changed: {why}. The attempt stays open for inspection."))

    if restore:
        stacks = ",".join(sorted(restore))
        rb = ctx.gh.dispatch(BIN, "rollback.yml", "main", {
            "stacks": stacks,
            "snapshot_json": json.dumps(att.index_snapshot),
            # No `if s in published` filter: a stack chosen for restore whose entry is missing
            # is a bug here, and must fail here, not silently disable the child's ownership
            # check and let it overwrite a foreign entry.
            "expect_json": json.dumps({s: ours[s] for s in restore})})
        # Recorded BEFORE the wait, like every other dispatch: a cancellation in between would
        # otherwise leave no trace of a writer that is mid-write on the index, and the next
        # `recover` would start a second rollback on top of it.
        att.runs["rollback"] = ctx.record_run(BIN, rb)
        ctx.save_attempt(number, att)
        run = ctx.gh.wait(BIN, rb, BOUNDS["settle"], poll_s=15, rerun=False)
        if run.get("conclusion") != "success":
            raise _recover_stop(ctx, number, att, (
                f"ROLLBACK NOT CONFIRMED ({run.get('conclusion') or 'not finished'})"), Stop(
                "recover", "the binary index could not be restored.", "This attempt stays open "
                "and blocks new releases. Inspect the rollback run, then re-run `recover`.",
                detail=run.get("html_url", "")), run=run)
        back = _live_index(ctx, att.binary_index).get("stacks", {})
        wrong = [s for s in restore if _canon(back.get(s)) != _canon(snapshot.get(s))]
        if wrong:
            raise _recover_stop(ctx, number, att, (
                "rollback reported success but the index still differs for " + ", ".join(wrong)),
                Stop("recover", "the index read back is not the snapshot for "
                     + ", ".join(wrong) + ".",
                     "This attempt stays open. Inspect the rolling release by hand."))
        att.notes.append(f"index restored for {stacks}")
    if noop:
        att.notes.append(("left in the history (a new composition, or nothing published): "
                          if att.binary_index == "index-v3.json" else "already at the snapshot: ")
                         + ", ".join(sorted(noop)))

    if att.branch:
        lhpc = ctx.clone(LHPC, "main")
        git("push", "-q", "origin", "--delete", att.branch, cwd=lhpc, check=False)
    att.state = "restored"
    ctx.save_attempt(number, att)
    ctx.summary("attempt restored: index back, candidate branch deleted, nothing released.")
    # ONLY here: the index is provably back, so a hold now describes a composition that exists.
    # The attempt issue is still OPEN while this runs — it is the durable record of a hold that
    # was written and a retry that is owed, and a job lost midway must leave that readable.
    _auto_freeze(ctx, number, att)      # mutates `att`: the hold, the incident, the claim
    if att.unresolved:
        # A hold was written and its retry has not been claimed. Closing here lost the obligation
        # outright: `open_attempts` reads OPEN issues, so recovering it afterwards answered "no
        # attempt to recover" while the policy still carried the hold. It stays open until a
        # child claims it or somebody settles it by hand.
        ctx.summary("\nThis attempt stays OPEN: a hold was written and its retry is still owed.")
        return 0
    ctx.bot_gh.update_issue(BOT, number, state="closed")
    return 0


HOLD_DAYS = 7      # a hold this bot writes is re-proved after a week; a person's freeze never


def _hold_until(days: int) -> str:
    import datetime
    return (datetime.date.fromisoformat(up.today()) + datetime.timedelta(days=days)).isoformat()


def _auto_freeze(ctx: Ctx, number: int, att: Attempt) -> None:
    """Hold the stack this run's evidence blamed, say so in an incident, and retry once.

    Everything about this is deliberately conservative. It runs after a CONFIRMED restore, never
    on a released attempt, never for a failure that did not name a stack, never for a stack that
    moved nothing, and never twice: a run that is itself the retry hands off to nobody. A hold
    that cannot be written stops the chain rather than dispatching a child that would rediscover
    the same break.
    """
    if att.retry_of and att.regression:
        # The one retry failed too. Say so on the incident rather than only on stdout: it is
        # still open and still claiming a retry is in flight.
        print("this run is already the one retry; not freezing again")
        open_incident = af.already_open(ctx.bot_gh.open_issues(BOT, af.LABEL), att.regression)
        if open_incident:
            ctx.bot_gh.comment(BOT, open_incident,
                               f"The retry failed too ({ctx.run_url}). The hold stands and this "
                               f"chain stops here — peeling off more stacks to get a green run "
                               f"is not a release. Investigate before thawing.")
        return
    if not att.regression or att.retry_of:
        return
    # The manifest at the attempt's OWN base, not at whatever `main` is now. A controller change
    # landing in between would otherwise be used to group a composition captured before it, and
    # the hold would cover the wrong set — or be refused for the wrong reason.
    def _no_hold(why: str) -> None:
        """Say it where somebody will read it. An incident opened by an earlier pass says a
        retry is owed; if these guards now fire, no re-run can ever satisfy it, so the incident
        must be told rather than left asserting it for ever."""
        print(f"no automatic hold: {why}")
        if att.incident:
            ctx.bot_gh.comment(BOT, att.incident,
                               f"No retry will follow: {why}. The hold, if one was written, "
                               f"stands. Settle this attempt by hand.")

    if ctx.gh.ref(LHPC, f"heads/{att.base_ref}") != att.base_sha:
        _no_hold("the controller moved since this attempt started")
        return
    manifest = ctx.gh.file_at(LHPC, MANIFEST, att.base_sha)
    if not manifest:
        _no_hold("the manifest at the attempt's base could not be read")
        return
    bot = ctx.clone(BOT, "main", token=ctx.bot_token or ctx.token)
    policy_p = bot / "policy.toml"
    keys, refusal = af.decide(att.regression, att.moved_keys, manifest,
                              up.load_policy(policy_p),
                              unattributed=af.unattributed_failures(att.evidence),
                              moved_only=att.evidence.startswith("binary build run"))
    if refusal:
        # In the run's summary, not only on stdout: a refused build hold is the internal-regression
        # report (a failed build that moved nothing of its own stack).
        ctx.summary(f"\nno automatic hold: {refusal}")
        return

    incident = af.already_open(ctx.bot_gh.open_issues(BOT, af.LABEL), att.regression)
    until = _hold_until(HOLD_DAYS)
    body = rp.incident(att, keys, ctx.run_url, until=until)
    if incident:
        ctx.bot_gh.update_issue(BOT, incident, body=body)
    else:
        incident = ctx.bot_gh.create_issue(
            BOT, af.incident_title(att.regression), body, [af.LABEL])["number"]

    # Written down BEFORE the policy is touched. From here on this attempt owes a retry, and a
    # job lost between the issue and the push must leave that readable — the issue already
    # asserts it.
    att.incident = incident
    ctx.save_attempt(number, att)

    reason = (f"Automatic hold after {att.evidence or 'a failed release'}; "
              f"see {BOT_URL}/issues/{incident}")
    try:
        policy_p.write_text(af.freeze_edit(policy_p.read_text(), keys, reason, until=until))
        if git("status", "--porcelain", "policy.toml", cwd=bot).strip():
            git("add", "policy.toml", cwd=bot)
            git("commit", "-q", "-m",
                f"auto-freeze: hold {', '.join(att.regression)} (#{incident})", cwd=bot)
            # No force. A policy somebody edited meanwhile is a reason to stop and reconcile,
            # never to overwrite: the other edit may be a hold of their own.
            git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=bot)
        else:
            # The hold is ALREADY there — `freeze_edit` changed nothing because a previous run of
            # this same recovery wrote it and then died. Committing would fail with "nothing to
            # commit" and be reported as "the hold was NOT written", which is the opposite of the
            # truth and the reason a resume could never finish.
            print(f"the hold on {', '.join(sorted(keys))} is already in policy.toml; resuming")
    except (RuntimeError, ValueError) as exc:
        ctx.bot_gh.update_issue(BOT, incident, body=body + "\n\n**The hold was NOT written**: "
                                f"{exc}. Nothing was retried. Apply the freeze by hand.")
        raise Stop("recover", f"the automatic hold could not be written: {exc}",
                   "The attempt is recovered and nothing was released. Apply the freeze by "
                   "hand, or re-run once the policy is settled.") from None

    # Written down BEFORE the dispatch. A job lost between here and the dispatch must leave a
    # record that says the hold stands and a retry is owed — the alternative is an incident
    # asserting a retry that nobody ever started.
    att.frozen, att.incident = sorted(keys), incident
    ctx.save_attempt(number, att)
    ctx.bot_gh.update_issue(BOT, incident, body=body + "\n\nThe hold is written. A retry is "
                            "owed; re-run `recover` for this attempt if none is linked below.")
    ctx.summary(f"\nHeld {', '.join(att.regression)} and recorded incident #{incident}.")

    # A parent cannot tell a dispatch that was never sent from one whose reply was lost, and a
    # sentinel written before the POST made every resume believe a child existed — leaving a real
    # hold, no child, and nothing owed by anybody. So the CHILD claims the work on the incident
    # before it mutates anything, and the parent asks the incident rather than its own note.
    claim = af.claimed_by(ctx.bot_gh.comments(BOT, incident))
    if claim:
        att.retry_run = claim
        ctx.save_attempt(number, att)
        ctx.summary(f"\nRetry run {claim} has already claimed this hold; not sending another.")
        return
    child = ctx.bot_gh.dispatch(BOT, RELEASE_WORKFLOW, "main",
                                {"mode": "full", "retry_of": att.run_id,
                                 "retry_incident": str(incident),
                                 # From the RECORD, not the environment. An ordinary `recover`
                                 # dispatch supplies no `lhpc_ref`, so reading the environment
                                 # here turned a recorded rehearsal into an ordinary child that
                                 # was allowed to publish — the record-based locks stopped at
                                 # this boundary. A rehearsal's child is a rehearsal.
                                 "lhpc_ref": "" if att.base_ref == "main" else att.base_ref})
    att.notes.append(f"retry dispatched: run {child}, awaiting its claim")
    ctx.save_attempt(number, att)
    ctx.bot_gh.update_issue(BOT, incident, body=body
                            + f"\n\nThe hold is written. Retry: {BOT_URL}/actions/runs/{child}")
    ctx.summary(f"Retry dispatched as run {child}; this run ends here rather than waiting for "
                f"a child that shares its concurrency group.")


# ---------------------------------------------------------------------------- entry point


# ---------------------------------------------------------------------------- stage: web


WEB_UPSTREAM = "https://github.com/meshtastic/web"


def _ls_remote(ref: str) -> str:
    r = subprocess.run(["git", "ls-remote", WEB_UPSTREAM, ref], capture_output=True, text=True,
                       check=False, timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"git ls-remote {ref}: {r.stderr.strip()[:200]}")
    return r.stdout


def _web_upstream(ctx: Ctx) -> tuple:
    """({channel: wanted web commit} for each channel read, [problem]). dev = upstream `main`;
    stable = the newest release's peeled commit — read as the builder reads them."""
    want, problems = {}, []
    try:
        head = (_ls_remote("refs/heads/main").split("\t", 1) + [""])[0].strip()
        if not mf.SHA.match(head):
            raise RuntimeError(f"no commit for main ({head[:40]!r})")
        want["dev"] = head
    except Exception as exc:                                       # noqa: BLE001
        problems.append(f"upstream main could not be read: {exc}")
    try:
        tag = str(ctx.gh.get("/repos/meshtastic/web/releases/latest").get("tag_name", ""))
        if not web.RELEASE_TAG.match(tag):
            raise RuntimeError(f"unexpected release tag {tag[:40]!r}")
        commit = web.peeled_commit(_ls_remote(f"refs/tags/{tag}*"), tag)
        if not commit:
            raise RuntimeError(f"tag {tag} does not resolve to a commit")
        want["stable"] = commit
    except Exception as exc:                                       # noqa: BLE001
        problems.append(f"the newest upstream release could not be read: {exc}")
    return want, problems


# GitHub switches off the schedule of a public repository after 60 days without activity.
HEARTBEAT_DAYS = 28


def stage_heartbeat(ctx: Ctx, now: float | None = None) -> int:
    """The maintainer's Q2: when the newest commit on this repository's `main` is older than
    HEARTBEAT_DAYS, push one empty commit to it, so the weekly schedule stays on. Every other
    landing on `main` resets GitHub's counter too, and then this pushes nothing. A `main` that
    moved meanwhile refuses the plain push; the next week tries again."""
    bot = ctx.clone(BOT, "main", token=ctx.bot_token or ctx.token)
    age = (time.time() if now is None else now) - int(git("log", "-1", "--format=%ct", cwd=bot))
    if age < HEARTBEAT_DAYS * 86400:
        print(f"heartbeat: the newest commit on main is {int(age // 86400)} days old; nothing to do")
        return 0
    git("commit", "-q", "--allow-empty", "-m", "heartbeat: keep the weekly schedule active",
        cwd=bot)
    git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=bot)
    ctx.summary(f"\nheartbeat: main had no commit for {int(age // 86400)} days; one empty commit "
                "pushed to keep the weekly schedule active.")
    return 0


def stage_web(ctx: Ctx, dry: bool = False) -> int:
    """Keep each web-client channel's SELECTED entry current (bot/web.py), on `main`'s pin.

    Independent of the release pipeline: no attempt, no candidate, nothing rolled back. Every
    problem is a `_degraded` issue of kind `web` with four keys — `web/index` (the index or the
    daemon entry the smoke runs), `web/upstream` (an upstream read), `web/dev`, `web/stable` (that
    channel's build or read-back). A channel key is examined only when the index is usable and
    that channel's upstream commit was read; a run that stopped earlier leaves its issue as it is.
    Web, build and read-back problems are converted to degraded keys; the previous proven entry
    stays the one boxes take. An unexpected stage failure is isolated from the release workflow
    by the job's `continue-on-error`."""
    seen, examined = {}, {"web/index", "web/upstream"}
    entries, daemon, pin, main_sha = [], False, "", ""
    try:
        main_sha = ctx.gh.ref(LHPC, "heads/main")
        pin = mf.component_pin(ctx.gh.file_at(LHPC, MANIFEST, main_sha), "meshtastic")
        stacks = _live_index(ctx, "index-v3.json").get("stacks", {})
        entries = stacks.get(web.STACK, [])
        daemon = web.has_daemon_entry(stacks.get("meshtastic", []), pin)
        if not isinstance(entries, list) or not all(
                isinstance(e, dict) and isinstance(e.get("components"), dict) for e in entries):
            raise ValueError(f"stacks[{web.STACK!r}] is not a list of entries with a components map")
        if not daemon:
            seen["web/index"] = f"index-v3.json has no meshtastic entry for the pin {pin[:9]}"
    except Exception as exc:                                       # noqa: BLE001
        seen["web/index"] = f"main's pin or index-v3.json could not be read: {exc}"
    want, problems = _web_upstream(ctx)
    if problems:
        seen["web/upstream"] = "; ".join(problems)
    todo = []
    if "web/index" not in seen:
        todo = web.web_dispatches(pin, want, entries, daemon)
        examined |= {f"web/{ch}" for ch in want}       # only once the selection has succeeded
    ctx.summary(f"## web\n\nmeshtastic pin `{pin[:9] or '?'}`; wanted "
                + (", ".join(f"{ch} `{c[:9]}`" for ch, c in want.items()) or "nothing read")
                + f"; to build: {', '.join(todo) or 'nothing'}"
                + "".join(f"\n- {k}: {v}" for k, v in sorted(seen.items())))
    if dry:
        print("dry run: nothing dispatched, no issue written")
        return 0
    deadline = time.monotonic() + BOUNDS["web"]
    runs = {}
    for ch in todo:
        try:
            runs[ch] = ctx.gh.dispatch(BIN, BUILD_WORKFLOW, "main",
                                       {"stack": web.STACK, "source_commit": "", "lhpc_ref": main_sha,
                                        "smoke_test": "true", "channel": ch})
        except Exception as exc:                                   # noqa: BLE001
            seen[f"web/{ch}"] = f"the {ch} build could not be dispatched: {exc}"
    for ch, run_id in runs.items():
        try:
            run = ctx.gh.wait(BIN, run_id, max(0.0, deadline - time.monotonic()))
            url = run.get("html_url", f"run {run_id}")
            if run.get("timed_out"):
                seen[f"web/{ch}"] = f"the {ch} build did not finish within its bound ({url})"
            elif run.get("conclusion") != "success":
                seen[f"web/{ch}"] = f"the {ch} build ended {run.get('conclusion')} ({url})"
            else:
                after = _live_index(ctx, "index-v3.json").get("stacks", {}).get(web.STACK, [])
                if not web.is_current(after, ch, pin, want[ch]):
                    seen[f"web/{ch}"] = (f"the {ch} build succeeded ({url}) but the entry boxes "
                                         f"select is not {want[ch][:9]} with {pin[:9]}")
                else:
                    ctx.summary(f"published {ch}: {want[ch][:9]} with meshtasticd {pin[:9]} ({url})")
        except Exception as exc:                                   # noqa: BLE001
            seen[f"web/{ch}"] = f"the {ch} build could not be followed: {exc}"
    _degraded(ctx, "web", seen, examined)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="bot")
    ap.add_argument("stage", choices=("pins", "plan", "build", "prove", "release", "integrate",
                                      "image", "finalize", "recover", "web", "heartbeat"))
    ap.add_argument("--attempt", default="")
    ap.add_argument("--dry-run", action="store_true", help="web: print the decision only")
    args = ap.parse_args(argv)
    ctx = Ctx()
    if args.stage == "pins":
        # Outside the release's error path: it holds no token and no attempt. Its failure is the
        # plan's `pins-job` stop, which reports it.
        try:
            return stage_pins(ctx)
        finally:
            shutil.rmtree(ctx.work, ignore_errors=True)
    if args.stage == "heartbeat":
        # Outside the release's error path too: it holds no attempt, and a failure is this job's
        # own red, which a person reads in the run.
        try:
            return stage_heartbeat(ctx)
        finally:
            shutil.rmtree(ctx.work, ignore_errors=True)
    if args.stage == "web":
        # Not the release's error path: the web stage holds no attempt; an unexpected failure
        # ends only this job, which `continue-on-error` keeps out of the run's result.
        try:
            return stage_web(ctx, dry=args.dry_run)
        finally:
            shutil.rmtree(ctx.work, ignore_errors=True)
    try:
        if args.stage == "recover":
            return stage_recover(ctx, args.attempt)
        return {"plan": stage_plan, "build": stage_build, "prove": stage_prove,
                "release": stage_release, "integrate": stage_integrate,
                "image": stage_image, "finalize": stage_finalize}[args.stage](ctx)
    except Stop as stop:
        if stop.unchanged:
            ctx.summary(f"## Stopped at {stop.stage} (unchanged, already reported)\n\n"
                        f"{stop.observed}\n\n{stop.next_action}")
            return 1
        # its own paragraph: a fenced text opens its fence only at a line start
        report_retry_outcome(ctx, f"stopped at {stop.stage} —\n\n{stop.observed}")
        if _report_stop(ctx, stop) and stop.recovery:
            _remember_report(ctx, *stop.recovery)
        return 1
    except Unreadable as exc:
        # An issue wearing the `attempt` label with no record in it. Fail closed, but say the
        # remedy: this reaches EVERY stage, including the two that repair an attempt, and the
        # generic advice ("run recover") cannot work until the label is gone.
        _report_stop(ctx, Stop(
            args.stage, str(exc),
            "If that issue is not an attempt, remove its `attempt` label and re-run. If it is, "
            "its record was lost and the attempt must be settled by hand."))
        return 1
    except BaseException as exc:                                   # noqa: BLE001
        report_retry_outcome(ctx, f"ended unexpectedly ({type(exc).__name__})")
        # Anything at all — an API error, a git failure, a bug here, a cancellation. A run that
        # may already have changed something must never end without saying so, and the reason
        # this bot exists is a red run nobody was told about.
        _report_stop(ctx, Stop(
            args.stage, f"an unexpected {type(exc).__name__} ended this stage: {exc}",
            "The attempt (if any) is left open and keeps blocking new releases. Run `recover` "
            "with its run id to settle and undo it, or `finish` if the release already "
            "stands.", detail=_traceback_tail()))
        raise
    finally:
        shutil.rmtree(ctx.work, ignore_errors=True)


def _traceback_tail(limit: int = 2000) -> str:
    import traceback
    return "```\n" + traceback.format_exc()[-limit:] + "\n```"


def _opening(ctx: Ctx) -> str:
    """Who stopped, in the report's first words: a retry, a scheduled run or a dispatched one."""
    if ctx.retry_of:
        return f"The retry of attempt {ctx.retry_of}"
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule":
        return "The scheduled release run"
    return "The dispatched release run"


def _report_stop(ctx: Ctx, stop: Stop) -> bool:
    """Always produce a report. Everything that could fail on the way is optional. True when the
    issue report was filed."""
    att, number, looked = Attempt(run_id=ctx.attempt_id), 0, True
    try:
        found_number, found = ctx.find_attempt(ctx.attempt_id)
        if found:
            att, number = found, found_number
    except Exception as exc:                                       # noqa: BLE001
        looked = False
        stop.detail = (stop.detail + f"\n\n_the attempt record could not be read: {exc}_")
    expiry = ""
    try:
        expiry = ctx.gh.token_expiry() if ctx.token else ""
    except Exception:                                              # noqa: BLE001
        expiry = ""
    observed = stop.observed
    if number:
        observed += (f"\n\nThe attempt is issue #{number}, state `{att.state}`"
                     + (f", still owes {', '.join(att.owes)}" if att.owes else "") + ".")
    # A stage after the plan stops without the findings in hand; the attempt kept them.
    findings = stop.findings or [up.Finding(**{**d, "consumers": tuple(d.get("consumers") or ())})
                                 for d in att.inputs]
    title, body = rp.failure_issue(
        stage=stop.stage, run_url=ctx.run_url, attempt=att, findings=findings,
        observed=observed, next_action=stop.next_action, diagnostics=stop.detail,
        token_expiry=expiry, opening=_opening(ctx))
    ctx.summary(f"## Stopped at {stop.stage}\n\n{observed}\n\n{stop.next_action}")
    if not _in_release_workflow():
        # Any other workflow may run beside a release run, so a report from it could race one.
        print(f"no issue filed: stop reports come only from {BOT}'s {RELEASE_WORKFLOW}, not from "
              f"{os.environ.get('GITHUB_WORKFLOW_REF') or 'outside a workflow'!r}",
              file=sys.stderr)
        return False
    try:
        key = (_stop_key(ctx, stop) if looked and not number and ctx.attempt_id == ctx.run_id
               else "")
        _file_report(ctx, f"<!--auto-release:{key or att.run_id or ctx.run_id}-->", title, body)
    except Exception as exc:                                       # noqa: BLE001
        print(f"could not open the failure issue: {exc}", file=sys.stderr)
        return False
    return True


def _in_release_workflow() -> bool:
    """This job belongs to this repository's release.yml, by file, at any ref. GITHUB_WORKFLOW_REF
    is `<owner>/<repo>/<workflow file>@<ref>`; a workflow's `name:` is not unique, its file is. Only
    release.yml files stop reports: its one `release` concurrency group lets one run at a time,
    so two reports of one key never race (tests/test_one_reporter.py pins the group)."""
    path, at, ref = os.environ.get("GITHUB_WORKFLOW_REF", "").partition("@")
    return bool(at and ref) and path == f"{BOT}/.github/workflows/{RELEASE_WORKFLOW}"


def _stop_key(ctx: Ctx, stop: Stop) -> str:
    """The issue key of a stop CONFIRMED to belong to no attempt: one open issue per stage, version
    and reason, so a release blocked every week is one issue with a comment per run. A stop without
    a reason code gets "" and keeps its run's own issue: a cause nobody named is never merged.

    The caller asks only when the record lookup succeeded, found nothing, and the dispatch named no
    attempt. A lookup that failed, or a named attempt, keeps the attempt's run id: a stop that may
    belong to an attempt must stay on that attempt's issue."""
    if not stop.code:
        return ""
    return f"stop:{stop.stage}:{ctx.version or '-'}:{stop.code}"


def _file_report(ctx: Ctx, marker: str, title: str, body: str) -> None:
    """Report into the ONE open issue carrying `marker`, and leave exactly one open.

    One release run runs at a time (release.yml's concurrency group), so two reports of one key do
    not normally race. Should they, or should an earlier cleanup have been cut short, every report
    settles the same way: the survivor is the LOWEST number among the open issues with the marker
    and the issue this report created (which a listing right after the create may not show yet);
    it carries the report, and every other one is closed as its duplicate. Two runs that see each
    other's issues therefore pick the same survivor."""
    text = body + f"\n{marker}\n"

    def holders() -> set:
        # the marker is the body's last line (`text`); a report quoting it is no holder
        return {i["number"] for i in ctx.bot_gh.open_issues(BOT, "auto-release")
                if (i.get("body") or "").rstrip().rpartition("\n")[2].strip() == marker}

    found = holders()
    own = 0 if found else ctx.bot_gh.create_issue(BOT, title, text, ["auto-release"])["number"]
    if own:
        found = holders() | {own}
    survivor, *duplicates = sorted(found)
    if survivor != own:
        ctx.bot_gh.comment(BOT, survivor, text)
    for number in duplicates:
        ctx.bot_gh.comment(BOT, number, f"Duplicate of #{survivor}: the same stop was reported "
                                        "into more than one issue; that one carries the reports.")
        ctx.bot_gh.update_issue(BOT, number, state="closed")


if __name__ == "__main__":
    sys.exit(main())
