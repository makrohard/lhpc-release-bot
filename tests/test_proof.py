"""What counts as proof that THIS candidate is green.

A job name and a green tick are the easiest thing in the world to accept by mistake: the branch
is mutable, a run can be re-run, and a test lane that skipped everything reports success just as
loudly as one that proved something. Each case here is one of those mistakes.
"""
from __future__ import annotations

import json
import re

import pytest
import yaml

from bot import cli
from bot import manifest as mf
from bot.attempt import Attempt
from bot.cli import (
    LANE_JOB,
    REQUIRED_TESTLAB,
    _release_case_problems,
    _run_problems,
    required_release_cases,
)


def _all_problems(*a, **kw):
    """All three kinds together — what every case here means by "is this run evidence".
    The split into identity, offlane and outcome matters only where an attribution or a
    baseline verdict depends on it, which their own cases below cover."""
    identity, offlane, outcome = _run_problems(*a, **kw)
    return identity + offlane + outcome


CAND, OTHER = "c" * 40, "9" * 40
REQUIRED = ("test (3.11)", "testlab")


class FakeCtx:
    """Only what `_run_problems` reaches for."""

    def __init__(self, jobs):
        self._jobs = jobs
        self.gh = self

    def jobs(self, repo, run_id, attempt=0):
        return list(self._jobs)


def att():
    return Attempt(run_id="1", version="0.3.7", base_sha="b" * 40, candidate_sha=CAND,
                   branch="pins/0.3.7-1")


def rec(**kw):
    base = {"repo": "o/r", "id": 5, "workflow": 42, "attempt": 1, "sha": CAND}
    base.update(kw)
    return base


def run(**kw):
    base = {"head_sha": CAND, "workflow_id": 42, "run_attempt": 1, "conclusion": "success"}
    base.update(kw)
    return base


def jobs(**over):
    out = [{"name": n, "conclusion": "success", "head_sha": CAND} for n in REQUIRED]
    for job in out:
        job.update(over.get(job["name"], {}))
    return out


def test_a_run_on_the_candidate_with_every_required_job_green_is_proof():
    assert _all_problems(FakeCtx(jobs()), att(), "ci", rec(), run(), REQUIRED) == []


def test_green_jobs_on_another_commit_are_not_proof_of_this_candidate():
    """The counterexample: the branch moved, the checks are green, and they belong to a commit
    this attempt is not about to release."""
    problems = _all_problems(FakeCtx(jobs()), att(), "ci", rec(), run(head_sha=OTHER), REQUIRED)
    assert any("not on the candidate" in p for p in problems)


def test_a_job_that_ran_on_another_commit_is_caught_even_when_the_run_looks_right():
    ctx = FakeCtx(jobs(**{"testlab": {"head_sha": OTHER}}))
    assert any("ran on another commit" in p
               for p in _all_problems(ctx, att(), "ci", rec(), run(), REQUIRED))


def test_a_rerun_is_not_the_execution_this_attempt_started():
    problems = _all_problems(FakeCtx(jobs()), att(), "ci", rec(attempt=1), run(run_attempt=2),
                             REQUIRED)
    assert any("is not the attempt this run started" in p for p in problems)


def test_a_different_workflow_is_not_the_one_dispatched():
    problems = _all_problems(FakeCtx(jobs()), att(), "ci", rec(workflow=42),
                             run(workflow_id=99), REQUIRED)
    assert any("not the workflow" in p for p in problems)


def test_a_missing_required_job_is_not_a_pass():
    ctx = FakeCtx([j for j in jobs() if j["name"] != "testlab"])
    assert any("testlab: did not run" in p
               for p in _all_problems(ctx, att(), "ci", rec(), run(), REQUIRED))


def test_a_skipped_required_job_is_not_a_pass():
    ctx = FakeCtx(jobs(**{"testlab": {"conclusion": "skipped"}}))
    assert any("testlab: skipped" in p
               for p in _all_problems(ctx, att(), "ci", rec(), run(), REQUIRED))


def test_a_timed_out_run_says_so_and_nothing_else():
    assert _all_problems(FakeCtx(jobs()), att(), "ci", rec(), run(timed_out=True),
                         REQUIRED) == ["ci: did not finish within its bound"]


# ---------------------------------------------------------------- the lane's own cases


def junit(cases) -> bytes:
    body = "".join(cases)
    return f'<testsuites><testsuite>{body}</testsuite></testsuites>'.encode()


def case(name, inner=""):
    return f'<testcase name="{name}">{inner}</testcase>'


# The names the CANDIDATE declares. A release is judged against its own list, never a copy here.
REQUIRED_CASES = ["test_release_kiss", "test_release_meshcom", "test_release_meshtastic"]
ALL = [case(n) for n in REQUIRED_CASES]


def test_a_full_set_of_passing_cases_has_no_problems():
    assert _release_case_problems(junit(ALL), REQUIRED_CASES) == ([], [])


def test_a_lane_that_skipped_a_case_did_not_prove_it():
    """A skip is the quietest possible failure: the suite is green and the stack was never
    started."""
    cases = [*ALL[:-1], case("test_release_meshcom", "<skipped/>")]
    unreadable, red = _release_case_problems(junit(cases), REQUIRED_CASES)
    assert not unreadable and any("skipped" in p for p in red), \
        "the evidence was readable, so this is a measured failure, not an unmeasurable one"


def test_a_failed_case_is_reported_even_if_the_job_was_green():
    cases = [*ALL[:-1], case("test_release_meshcom", "<failure/>")]
    unreadable, red = _release_case_problems(junit(cases), REQUIRED_CASES)
    assert not unreadable and any("failed" in p for p in red)


def test_a_renamed_case_no_longer_satisfies_the_gate():
    """The counterexample a count cannot see: the same NUMBER of cases, one of them replaced,
    so a stack would silently stop being proved while the lane stays green."""
    cases = [*ALL[:-1], case("test_release_something_else")]
    unreadable, red = _release_case_problems(junit(cases), REQUIRED_CASES)
    assert not unreadable, "readable evidence that omits a case is a finding about the lane"
    assert any("test_release_meshtastic: the lane did not report it" in p for p in red)


def test_a_lane_that_lost_cases_is_not_proof():
    unreadable, red = _release_case_problems(junit(ALL[:1]), REQUIRED_CASES)
    assert not unreadable
    assert len(red) == 2 and all("did not report it" in p for p in red)


def test_a_candidate_that_states_no_required_cases_is_not_proof():
    """A candidate predating the list cannot be judged by it, and must not pass by default."""
    unreadable, red = _release_case_problems(junit(ALL), [])
    assert any("does not state its required cases" in p for p in unreadable), \
        "no list to judge by is 'could not check', not 'checked and bad'"
    assert red == []


def test_the_required_list_is_read_from_the_candidates_own_file():
    assert required_release_cases('{"required_cases": ["test_release_kiss"]}') == \
        ["test_release_kiss"]
    for junkish in ("", "not json", "{}", '{"required_cases": "kiss"}'):
        assert required_release_cases(junkish) == []


def test_no_junit_at_all_is_not_proof():
    assert _release_case_problems(b"", REQUIRED_CASES) == (
        ["the release lane produced no JUnit — its cases cannot be confirmed"], []), \
        "a missing artifact is unreadable evidence, and never names a red case"


def test_unreadable_junit_is_not_proof():
    unreadable, red = _release_case_problems(b"<not xml", REQUIRED_CASES)
    assert any("could not be read" in p for p in unreadable) and red == []


# ------------------------------------------------------- the credential a mutation needs


def _expiry(hours):
    import datetime as dt
    return (dt.datetime.now(dt.UTC)
            + dt.timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S UTC")


def test_a_publishing_run_is_refused_when_the_token_cannot_outlast_it():
    """It is not enough to reach the commit point: a run must have credential left to undo
    itself if the proof fails after it published."""
    from bot.cli import _credential_problem
    assert "expires" in _credential_problem(_expiry(2), "full")
    assert _credential_problem(_expiry(24 * 30), "full") == ""


def test_a_read_only_run_is_never_refused_for_credential_time():
    from bot.cli import _credential_problem
    assert _credential_problem(_expiry(1), "watch-only") == ""
    assert _credential_problem(_expiry(1), "dry-run") == ""


def test_an_absent_or_unreadable_expiry_is_unknown_not_unlimited():
    """Both are allowed through — refusing on an unknown would block every run — but neither is
    reported as 'no expiry'."""
    from bot.cli import _credential_problem
    assert _credential_problem("", "full") == ""
    assert _credential_problem("not a date", "full") == ""


# --------------------------------------------------- the budget against the workflow's own bounds


def test_the_credential_budget_covers_the_workflow_it_is_checked_against():
    """A number that has to agree with a YAML file drifts the moment somebody raises a ceiling.

    This re-derives the serial worst case from the workflow itself: every stage a publishing run
    passes through, the binary build twice because the matrix is `max-parallel: 1` over the two
    stacks the bot can dispatch, and the recovery job, because the budget must cover undoing the
    run as well as finishing it.
    """
    import re
    from pathlib import Path

    from bot.cli import MUTATION_BUDGET_H

    text = (Path(__file__).resolve().parents[1]
            / ".github" / "workflows" / "release.yml").read_text()
    bounds, job = {}, ""
    for line in text.splitlines():
        named = re.fullmatch(r"  ([a-z][a-z-]*):", line)
        if named:
            job = named[1]
        if job and line.startswith("    timeout-minutes: "):       # an expression: its highest
            bounds[job] = max(map(int, re.findall(r"\d+", line)))

    # The build runs once per binary stack the bot may dispatch, serially. Two today, because
    # the sources the DAEMON artifact covers are `manual`; assert that rather than trust the
    # comment, since flipping one to `tip` would make the real worst case exceed the budget
    # silently. Named exactly, not matched on "daemon": `src/LoRaHAM_Daemon` is chat's source
    # and no artifact covers it, so tracking that one adds no build. A rename here is a KeyError,
    # which is the loud failure this check wants.
    import tomllib
    policy = tomllib.loads((Path(__file__).resolve().parents[1] / "policy.toml").read_text())
    daemon_artifact_sources = ("src/loraham-daemon", "src/RadioLib")
    movable_daemon = [p for p in daemon_artifact_sources
                      if policy["source"][p].get("track") != "manual"]
    assert not movable_daemon, (
        f"{movable_daemon} became movable, so the bot can dispatch a third binary stack — "
        f"the budget below assumes two")

    serial = ("plan", "prove", "release", "integrate", "image", "finalize", "recover")
    missing = [j for j in (*serial, "build") if j not in bounds]
    assert not missing, f"the workflow no longer declares a bound for {missing}"
    worst = sum(bounds[j] for j in serial) + 2 * bounds["build"]
    assert worst <= MUTATION_BUDGET_H * 60, (
        f"a publishing run can take {worst} min but the budget allows "
        f"{MUTATION_BUDGET_H * 60}: raise MUTATION_BUDGET_H")


def test_only_a_retrys_plan_has_the_time_to_prove_the_held_baseline():
    """A retry with nothing left to move waits for a whole test lab run inside `plan`."""
    from bot.cli import BOUNDS
    from tests.test_one_reporter import RELEASE_YML
    limit = yaml.safe_load(RELEASE_YML.read_text())["jobs"]["plan"]["timeout-minutes"]
    retry = re.fullmatch(r"\$\{\{ inputs\.round && (\d+) \|\| 35 \}\}", limit)
    assert retry and int(retry[1]) * 60 > BOUNDS["testlab"]


def test_every_api_call_the_stages_make_exists():
    """A whole-module invariant with no driven path: `GitHub` is behind one seam, and a stage
    that names a method which is not there fails only when that stage actually runs — which for
    recovery means the one path it exists for. A rename that landed on one side shipped exactly
    that way.
    """
    import re
    from pathlib import Path

    from bot.gh import GitHub

    src = (Path(__file__).resolve().parents[1] / "bot" / "cli.py").read_text()
    called = set(re.findall(r"ctx\.(?:bot_)?gh\.([a-z_]+)\(", src))
    missing = sorted(n for n in called if not hasattr(GitHub, n))
    assert not missing, f"bot/cli.py calls GitHub methods that do not exist: {missing}"
    assert called, "the scan found no API calls at all — it has stopped checking anything"


# ------------------------------------------------- which problems may accompany an attribution
# A red lane is the EXPECTED shape of a stack regression. Anything that questions whether the run
# answers for this candidate is not, and must keep a stack from being named.


def _split(**over):
    ctx = FakeCtx(jobs(**over.pop("jobs", {})))
    return _run_problems(ctx, att(), over.pop("name", "testlab"), rec(), run(**over), REQUIRED)


# ------------------------------------------------- `stage_prove` itself, not only its helper
# Which red holds which stack: tests/test_autofreeze.py, from this stage to the written hold.


class _ProveCtx:
    """Only what `stage_prove` reaches for. The GitHub seam is the only thing faked."""

    attempt_id = run_id = "1"
    run_url = "https://example.invalid/run/1"

    def __init__(self, *, jobs_by_run):
        from bot.attempt import Attempt
        self.gh = self.bot_gh = self
        self._jobs_by_run = jobs_by_run
        self.summaries, self.saved = [], []
        self.att = Attempt(run_id="1", version="0.3.7", base_sha="b" * 40, candidate_sha=CAND,
                           branch="pins/0.3.7-1",
                           runs={"ci": {"repo": "o/r", "id": 5, "workflow": 42,
                                        "attempt": 1, "sha": CAND}})

    # --- Ctx
    def find_attempt(self, wanted=""):
        return 7, self.att

    def record_run(self, repo, run_id):
        return {"repo": repo, "id": int(run_id), "workflow": 42, "attempt": 1, "sha": CAND}

    def save_attempt(self, number, att):
        self.saved.append(number)

    def summary(self, text):
        self.summaries.append(text)

    # --- Gh
    def dispatch(self, repo, workflow, ref, inputs=None):
        return 6

    def wait(self, repo, run_id, bound, external=None):
        # A run is red whenever any of its jobs is, which is what GitHub does.
        red = any(j["conclusion"] != "success" for j in self._jobs_by_run[int(run_id)])
        return {"head_sha": CAND, "workflow_id": 42, "run_attempt": 1,
                "conclusion": "failure" if red else "success", "html_url": "u"}

    def jobs(self, repo, run_id, attempt=1):
        return list(self._jobs_by_run[int(run_id)])

    def open_issues(self, repo, label):
        return []

    def create_issue(self, repo, title, body, labels):
        self.summaries.append(f"issue: {title}")
        return {"number": 1}

    def failing_jobs(self, repo, run_id, attempt, lines=20):
        return [(j["name"], f"https://example.invalid/job/{j['name']}", "E   the last error line")
                for j in self._jobs_by_run[int(run_id)] if j["conclusion"] != "success"]

    def artifact_member(self, repo, run_id, name, member, attempt=1):
        cases = "".join(
            f'<testcase name="{c}">'
            + ('<failure>STACK-REGRESSION stack=kiss phase=start</failure>'
               if c == "test_release_kiss" else "")
            + "</testcase>"
            for c in REQUIRED_CASES)
        return f"<testsuite>{cases}</testsuite>".encode()

    def file_at(self, repo, path, sha):
        import json
        return json.dumps({"required_cases": REQUIRED_CASES}) if path.endswith(".json") else ""


class _GreenLaneCtx(_ProveCtx):
    """Every release case passed."""

    def artifact_member(self, repo, run_id, name, member, attempt=1):
        return ("<testsuite>" + "".join(f'<testcase name="{c}"></testcase>' for c in REQUIRED_CASES)
                + "</testsuite>").encode()


def _ci_red_lane_green():
    from bot import cli
    ci = [{"name": n, "conclusion": "failure" if n == "test (3.12)" else "success",
           "head_sha": CAND} for n in cli.REQUIRED_CI]
    lane = [{"name": n, "conclusion": "success", "head_sha": CAND} for n in cli.REQUIRED_TESTLAB]
    return _GreenLaneCtx(jobs_by_run={5: ci, 6: lane})


def test_prove_and_recovery_ask_one_verdict_ci_red_lane_green():
    """`prove_verdict` is the one judgement `stage_prove` and recovery share. CI red with the lane
    green is not proven, and the stage stops on exactly the same problems."""
    from bot import cli
    ctx = _ci_red_lane_green()
    ctx.att.runs["testlab"] = ctx.record_run("o/r", 6)
    problems, _, _ = cli.prove_verdict(ctx, ctx.att, 7)
    assert problems == ["test (3.12): failure", "ci: failure"]

    staged = _ci_red_lane_green()
    with pytest.raises(cli.Stop) as stop:
        cli.stage_prove(staged)
    assert stop.value.observed == "the candidate is not proven:\n\n" + "\n".join(
        f"- {p}" for p in problems)


def test_a_record_without_a_lane_run_is_not_proven_and_does_not_crash():
    """Recovery asks about attempts whose prove stage never ran."""
    from bot import cli
    ctx = _ci_red_lane_green()
    problems, runs, junit = cli.prove_verdict(ctx, ctx.att, 7)
    assert "testlab: this attempt never recorded a run" in problems
    assert "the release lane produced no JUnit — its cases cannot be confirmed" in problems
    assert junit is None and list(runs) == ["ci"]


def test_the_lane_job_name_is_the_one_the_workflow_declares():
    """The split turns on this exact string. A typo would put the lane's own red into identity
    and silently suppress every attribution again, which no other case here would notice."""
    from pathlib import Path

    from bot.cli import LANE_JOB
    workflow = (Path(__file__).resolve().parents[2] / "lhpc-auto-release-docs"
                / ".github" / "workflows" / "testlab.yml")
    if workflow.exists():                      # the controller checkout is not always beside us
        assert f"\n  {LANE_JOB}:" in workflow.read_text(), \
            f"{LANE_JOB!r} is not a job in the controller's testlab workflow"
    assert LANE_JOB in REQUIRED_TESTLAB, \
        f"{LANE_JOB!r} is not among the required testlab jobs, so its red would never be seen"


def test_only_the_lane_may_be_an_outcome_and_only_when_it_failed():
    """Among required jobs, only lane failure contributes to outcome.
    Cancellation and other jobs' failures prevent attribution."""
    identity, offlane, outcome = _split(conclusion="failure",
                                       jobs={LANE_JOB: {"conclusion": "failure"}})
    assert outcome and not identity and not offlane

    identity, _offlane, _ = _split(conclusion="cancelled",
                                   jobs={LANE_JOB: {"conclusion": "cancelled"}})
    assert identity, "a cancelled run must not look like a regression"

    _identity, offlane, _ = _split(conclusion="failure",
                                   jobs={"testlab": {"conclusion": "failure"}})
    assert any("testlab" in p for p in offlane), "a red job that is not the lane is not an outcome"


def test_a_red_lane_is_an_outcome_not_a_reason_to_distrust_the_run():
    """A failed lane is not a problem with the run: the "no other problems" condition must hold
    for a red lane, or no failure could ever name its stack."""
    identity, offlane, outcome = _split(conclusion="failure",
                                       jobs={"release-verify": {"conclusion": "failure"}})
    assert identity == [] and offlane == [], (identity, offlane)
    assert outcome, "the lane's own red must still be reported"


def test_a_different_red_job_is_measured_but_never_an_outcome():
    """It is `offlane`, and the distinction is the whole point of the third list. As a MEASURED
    negative it must not make a baseline `unproven`; as a red the lane did not produce, it names
    no stack and so must still keep an attribution from being made."""
    identity, offlane, _outcome = _split(conclusion="failure",
                                         jobs={"test (3.11)": {"conclusion": "failure"}})
    assert any("test (3.11): failure" in p for p in offlane)
    assert identity == [], identity


def test_a_non_lane_job_that_is_merely_cancelled_measured_nothing():
    """`offlane` is for a job that RAN and concluded failure. Cancelled or timed out, it measured
    no more than a cancelled lane did, and must stay in identity or a cancellation would read as
    a broken composition."""
    identity, offlane, _outcome = _split(conclusion="failure",
                                         jobs={"testlab": {"conclusion": "cancelled"}})
    assert offlane == [], offlane
    assert any("testlab: cancelled" in p for p in identity)


def test_a_red_job_that_ran_on_another_commit_measured_nothing_here():
    """`ran on another commit` is checked before `conclusion != success`: a RED job that failed on
    somebody else's commit measured nothing here, and must not report the held composition broken
    or settle the parent."""
    identity, offlane, outcome = _split(
        jobs={"testlab": {"conclusion": "failure", "head_sha": OTHER}})
    assert offlane == [] and outcome == [], (offlane, outcome)
    assert any("testlab: ran on another commit" in p for p in identity), identity


def test_a_timeout_or_a_wrong_commit_stays_identity():
    for over in ({"timed_out": True}, {"head_sha": OTHER}):
        identity, offlane, _outcome = _split(**over)
        assert identity and offlane == [], over


def test_the_artifact_download_never_replays_the_credential_at_the_storage_host(monkeypatch):
    """Two live failures in one path, neither of which a fake can show.

    The artifact endpoint refuses an `Accept` it does not know — `application/zip` is a 415
    before any redirect — and it answers 302 to an ALREADY SIGNED storage URL. Following that
    redirect the ordinary way re-sends `Authorization: Bearer ...`, and the storage host rejects
    it with 401 `InvalidAuthenticationInfo`. So the request itself is what is asserted here: the
    API call must not ask for zip, and the signed fetch must carry no credential at all.
    """
    import io
    import json as _json
    import urllib.error
    import urllib.request

    from bot.gh import GitHub

    api_headers, signed_headers = [], []

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        """The plain opener: the run, the artifacts listing, and the signed download."""
        if req.full_url.endswith("/actions/runs/1/attempts/1"):
            return _Resp(_json.dumps({"id": 1, "run_attempt": 1,
                                      "run_started_at": "2026-01-01T00:00:00Z"}).encode())
        if req.full_url.endswith("/actions/runs/1/attempts/2"):
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b""))
        if req.full_url.endswith("/artifacts?per_page=100"):
            api_headers.append({k.lower(): v for k, v in req.headers.items()})
            return _Resp(_json.dumps({"artifacts": [
                {"name": "out", "archive_download_url": "https://api.example/dl",
                 "created_at": "2026-01-01T00:05:00Z"}]}).encode())
        signed_headers.append({k.lower(): v for k, v in req.headers.items()})
        return _Resp(b"PK\x03\x04zipbytes")

    class _Opener:
        def open(self, req, timeout=None):
            api_headers.append({k.lower(): v for k, v in req.headers.items()})
            raise urllib.error.HTTPError(
                req.full_url, 302, "Found",
                {"Location": "https://storage.example/signed?sig=secret"}, None)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **k: _Opener())

    blob = GitHub("t" * 20).artifact("o/r", 1, "out", 1)

    assert blob == b"PK\x03\x04zipbytes", "the zip must come back as bytes, not parsed"
    assert all(h.get("accept") != "application/zip" for h in api_headers), \
        "application/zip is exactly what the endpoint refuses"
    assert signed_headers, "the redirect was never followed"
    assert all("authorization" not in h for h in signed_headers), \
        "the signed URL is already a credential; ours must not be replayed at that host"


def test_every_job_after_release_survives_a_skipped_build():
    """`build` is SKIPPED on every release that rebuilds no binary, and GitHub
    propagates a skip down the chain to any job whose `if` keeps the implicit `success()`.

    Then the controller is released while `dev` and the image are silently left behind,
    because `integrate` never ran. `integrate`, `image` and `finalize` therefore need a status
    function, `!cancelled()` rather than `always()`, so a cancelled run does not fast-forward
    `dev` or close an attempt behind the operator's back.
    """
    import re
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1]
            / ".github" / "workflows" / "release.yml").read_text()
    jobs = dict(re.findall(r"^  ([a-z][a-z-]*):\n(.*?)(?=^  [a-z][a-z-]*:\n|\Z)",
                           text, re.S | re.M))
    for name in ("integrate", "image", "finalize"):
        body = jobs[name]
        cond = re.search(r"^    if: (.+)$", body, re.M)
        assert cond, f"{name} has no `if`, so a skipped `build` will skip it"
        assert "!cancelled()" in cond[1], (
            f"{name} must survive a SKIPPED build without also running on a CANCELLED run — "
            f"`always()` does the first and the second: {cond[1]}")
        assert "needs.release.result == 'success'" in cond[1], (
            f"{name} must still refuse to run when the release itself did not happen")


def test_the_held_baseline_is_dispatched_at_a_ref_not_a_commit():
    """`workflow_dispatch` requires a branch or tag. The captured SHA binds the resulting proof."""
    import inspect

    from bot import cli
    src = inspect.getsource(cli._verify_baseline)
    call = src[src.index("ctx.gh.dispatch("):]
    call = call[:call.index(")") + 1]
    assert "baseline" not in call, f"a commit SHA cannot be dispatched: {call}"
    assert "ref," in call, f"dispatch at the ref that was passed in: {call}"
    assert 'Attempt(run_id=ctx.run_id, candidate_sha=baseline)' in src, \
        "the identity must still be asked of the captured commit, not of whatever the ref is now"
    assert "def _verify_baseline(ctx: Ctx, frozen, ref: str)" in inspect.getsource(cli), \
        "the ref is passed in from the parent's record, not resolved from this run's environment"


def test_unreadable_and_red_are_never_both_reported():
    """The contract every caller leans on: reading has to succeed before there is anything to
    judge, so a non-empty `red` is by itself proof that the evidence was readable."""
    for xml, required in ((b"", REQUIRED_CASES), (b"<not xml", REQUIRED_CASES),
                          (junit(ALL), []), (junit(ALL), REQUIRED_CASES),
                          (junit([*ALL[:-1], case("test_release_meshcom", "<failure/>")]),
                           REQUIRED_CASES)):
        unreadable, red = _release_case_problems(xml, required)
        assert not (unreadable and red), f"both reported for {xml[:20]!r}"


def test_a_testlab_run_without_its_slow_build_job_is_not_proof():
    # The release requires the slow-target build proof: a testlab run whose slow-build job was
    # skipped concludes success, and must still not count.
    lane = [{"name": n, "conclusion": "success", "head_sha": CAND} for n in REQUIRED_TESTLAB]
    skipped = [dict(j, conclusion="skipped") if j["name"] == "slow-build" else j for j in lane]
    identity, offlane, outcome = _run_problems(FakeCtx(skipped), att(), "testlab", rec(), run(),
                                               REQUIRED_TESTLAB)
    assert identity == ["slow-build: skipped"] and (offlane, outcome) == ([], [])


def test_a_prove_stop_names_each_failing_job_with_its_last_lines():
    """The diagnostics are links to the red runs with their failing jobs and log tails, not
    bare run ids."""
    import pytest

    from bot import cli
    green = [{"name": n, "conclusion": "success", "head_sha": CAND} for n in cli.REQUIRED_CI]
    lane = [{"name": "testlab", "conclusion": "success", "head_sha": CAND},
            {"name": "slow-build", "conclusion": "success", "head_sha": CAND},
            {"name": cli.LANE_JOB, "conclusion": "failure", "head_sha": CAND}]
    ctx = _ProveCtx(jobs_by_run={5: green, 6: lane})
    with pytest.raises(cli.Stop) as stop:
        cli.stage_prove(ctx)
    detail = stop.value.detail
    assert "https://github.com/makrohard/loraham-pi-control/actions/runs/6" in detail
    assert f"`{cli.LANE_JOB}`" in detail and "the last error line" in detail
    assert "actions/runs/5" not in detail          # the green CI run is not listed


def test_an_external_outage_that_outlasted_the_re_runs_is_unproven_and_blames_nobody():
    """The lane's red is only a transfer that stayed unavailable: the attempt stops, nothing is
    attributed (so nothing is held), and the reason says `unproven, external`."""
    import pytest

    from bot import cli
    green = [{"name": n, "conclusion": "success", "head_sha": CAND} for n in cli.REQUIRED_CI]
    lane = [{"name": "testlab", "conclusion": "success", "head_sha": CAND},
            {"name": "slow-build", "conclusion": "success", "head_sha": CAND},
            {"name": cli.LANE_JOB, "conclusion": "failure", "head_sha": CAND}]

    class _Outage(_ProveCtx):
        def wait(self, repo, run_id, bound, external=None):
            run = super().wait(repo, run_id, bound)
            if int(run_id) == 6:
                run["external_unresolved"] = ["release-verify: binary:meshcom"]
            return run

        def artifact_member(self, repo, run_id, name, member, attempt=1):
            # What the lane writes on an outage: a typed transfer failure, never a marker.
            return EXTERNAL_JUNIT

    ctx = _Outage(jobs_by_run={5: green, 6: lane})
    with pytest.raises(cli.Stop) as stop:
        cli.stage_prove(ctx)
    assert ctx.att.regression == []
    assert any(line.startswith("- testlab: unproven, external") for line in
               stop.value.observed.splitlines())


EXTERNAL_JUNIT = (b'<testsuite><testcase name="test_release_kiss"><failure message="EXTERNAL-'
                  b'UNAVAILABLE what=binary:meshcom">fetch failed</failure></testcase></testsuite>')


class _JobsGh:
    def __init__(self, jobs, junit, error=None):
        self._jobs, self._junit, self._error = jobs, junit, error

    def jobs(self, repo, run_id, attempt=1):
        return self._jobs

    def artifact_member(self, repo, run_id, name, member, attempt=1):
        if self._error:
            raise self._error
        return self._junit


@pytest.mark.parametrize("name, conclusion, junit, error, want", [
    ("release-verify", "failure", EXTERNAL_JUNIT, None, ["release-verify: binary:meshcom"]),
    ("testlab", "failure", EXTERNAL_JUNIT, None, []),            # a job with no JUnit
    ("release-verify", "cancelled", EXTERNAL_JUNIT, None, []),
    ("release-verify", "failure", b"", None, []),                # the artifact is absent
    ("release-verify", "failure", EXTERNAL_JUNIT, "GET … -> 410: expired", []),
    ("release-verify", "failure", EXTERNAL_JUNIT, "bad zip", []),   # not a zip archive
])
def test_only_a_failed_job_whose_own_junit_is_all_external_is_external(name, conclusion, junit,
                                                                      error, want):
    import zipfile
    from types import SimpleNamespace

    from bot import cli
    from bot.gh import GitHubError
    raised = {None: None, "bad zip": zipfile.BadZipFile("File is not a zip file")}
    gh = _JobsGh([{"name": name, "conclusion": conclusion}], junit,
                 raised[error] if error in raised else GitHubError(error))
    got = cli._external_jobs(SimpleNamespace(gh=gh), {"repo": "o/r", "id": 6}, {"run_attempt": 1})
    assert got == want


@pytest.mark.parametrize("verify, closed", [("failure", []), ("success", [3])])
def test_a_degraded_gate_closes_only_when_its_job_succeeded(verify, closed):
    """A red lane for any other reason (here a marked regression) says nothing about the outage."""
    from bot import cli
    green = [{"name": n, "conclusion": "success", "head_sha": CAND} for n in cli.REQUIRED_CI]
    lane = [{"name": "testlab", "conclusion": "failure", "head_sha": CAND},
            {"name": "slow-build", "conclusion": "failure", "head_sha": CAND},
            {"name": cli.LANE_JOB, "conclusion": verify, "head_sha": CAND}]

    class _Gate(_ProveCtx):
        closes = []

        def open_issues(self, repo, label):
            return ([{"number": 3, "title": "degraded gate: release-verify"}]
                    if label == cli.DEGRADED else [])

        def comment(self, repo, number, body):
            pass

        def update_issue(self, repo, number, **fields):
            self.closes.append(number)

    ctx = _Gate(jobs_by_run={5: green, 6: lane})
    with pytest.raises(cli.Stop):
        cli.stage_prove(ctx)
    assert ctx.closes == closed


def test_a_gate_report_that_cannot_read_its_jobs_never_stops_prove():
    """The degraded-gate report is best-effort: an API error there must not replace the stop
    the evidence earned (or stop a proven candidate)."""
    from bot import cli
    from bot.gh import GitHubError
    green = [{"name": n, "conclusion": "success", "head_sha": CAND} for n in cli.REQUIRED_CI]
    lane = [{"name": "testlab", "conclusion": "success", "head_sha": CAND},
            {"name": "slow-build", "conclusion": "success", "head_sha": CAND},
            {"name": cli.LANE_JOB, "conclusion": "failure", "head_sha": CAND}]

    class _Flaky(_ProveCtx):
        reads = 0

        def jobs(self, repo, run_id, attempt=1):
            if int(run_id) == 6:
                self.reads += 1
                if self.reads == 2:                    # the gate report's own read
                    raise GitHubError("GET /actions/runs/6/jobs -> 502")
            return super().jobs(repo, run_id, attempt)

    ctx = _Flaky(jobs_by_run={5: green, 6: lane})
    with pytest.raises(cli.Stop) as stop:
        cli.stage_prove(ctx)
    assert "the candidate is not proven" in stop.value.observed


CI_YML = """on:
  push:
jobs:
  test:
    timeout-minutes: {test}
    steps:
      - run: x
        timeout-minutes: 500
  guards:
    timeout-minutes: 15  # a comment
"""

UNSTATED_JOB = "  meshcore-host:\n    runs-on: x\n"


@pytest.mark.parametrize("text, minutes", [
    (CI_YML.format(test=60), 70),                 # every job states one: the longest 60 + 10
    (CI_YML.format(test=90), 100),                # the ceiling moves, the wait moves with it
    (CI_YML.format(test=60) + UNSTATED_JOB, 370),  # LHPC ci.yml today: meshcore-host states none
    ("jobs:\n  test:\n    runs-on: x\n", 370),  # none stated: GitHub's default 360 + 10
    ("", 370),                                    # unreadable: the same, never shorter
])
def test_the_ci_wait_is_the_candidates_longest_job_ceiling_plus_the_margin(text, minutes):
    # A bound below the CI's own ceiling calls a green, still-running CI "not finished". A job
    # without timeout-minutes runs up to GitHub's 360, a step-level one is not the job's ceiling.
    assert cli.ci_bound(text) == minutes * 60


def test_prove_waits_for_ci_as_long_as_the_candidates_ci_yml_says(monkeypatch):
    waited, read = {}, []

    class Gh:
        def file_at(self, repo, path, ref):
            read.append((path, ref))
            return CI_YML.format(test=90) if path == ".github/workflows/ci.yml" else ""

        def artifact_member(self, *a, **k):
            return None

    class Ctx:
        gh = Gh()

        def save_attempt(self, number, att):
            return number

    def wait(ctx, rec, bound, *a, **k):
        waited[rec["id"]] = bound
        return {"timed_out": True}

    monkeypatch.setattr(cli, "_wait", wait)
    att = Attempt(run_id="1", state="prepared", version="0.3.7", base_sha="a" * 40,
                  candidate_sha="c" * 40, branch="pins/0.3.7-1",
                  runs={"ci": {"repo": "r", "id": 11}, "testlab": {"repo": "r", "id": 12}})
    cli.prove_verdict(Ctx(), att, 7)
    assert (".github/workflows/ci.yml", "c" * 40) in read
    assert waited[11] == 100 * 60


# ------------------------------------- per-image gates, started beside the Pi run, judged after it
# A gate run only ever withholds its image: the release verdict and the Pi images never wait on
# it. Ids: the release testlab run 6, install-pc 8, the PC testlab run (`pc_verify`) 9.

DEBIAN, UBUNTU, X86 = "doc-run (debian13)", "doc-run (ubuntu2604)", "release-verify-x86"


PINS = {"meshcom": {"meshcom-qemu": "1" * 40, "meshcom-gps-relay": "1" * 40},
        "meshtastic": {"meshtastic": "2" * 40}}
GATE_MANIFEST = "".join(
    f"""
[[stack]]
id = "{stack}"
binary = {{ covers = ["{next(iter(pins))}"], index_url = "{mf.BINARY_RELEASE}index-v3.json" }}
""" + "".join(f"""
[[stack.component]]
id = "{c}"
source = {{ path = "src/{c}", pin_commit = "{pin}" }}
""" for c, pin in pins.items()) for stack, pins in PINS.items())


def _public_entry(stack, day, target="amd64-trixie", **components):
    """A public entry at the manifest's commits, except for the `components` named."""
    return {"target": target, "published_at": f"2026-12-{day}T00:00:00Z",
            "components": {**PINS[stack], **{c.replace("_", "-"): p for c, p in components.items()}}}


class _GateCtx(_GreenLaneCtx):
    """stage_prove with the CI run green, the Pi lane at `pi`, and both gate runs faked."""

    def __init__(self, *, pi="success", debian="success", ubuntu="success", x86="success",
                 drop=(), sha=CAND, refuse=(), timeouts=(), unreadable=None, attempts=None,
                 flag_issue=False, waiting=(), move="success", newer=False):
        def job(name, conclusion, head=CAND):
            return {"name": name, "conclusion": conclusion, "head_sha": head}
        install = [j for j in (job(DEBIAN, debian, sha), job(UBUNTU, ubuntu))
                   if j["name"] not in drop]
        super().__init__(jobs_by_run={
            5: [job(n, "success") for n in cli.REQUIRED_CI],
            6: [job(n, pi if n == cli.LANE_JOB else "success") for n in cli.REQUIRED_TESTLAB],
            8: install,
            # The PC run's other jobs are not the gate, whatever their colour.
            9: [job("testlab", "failure"), job("testlab-x86", "failure"), job(X86, x86)]})
        # `waiting`: units whose builds wait. The public list gets them when the move is started;
        # `newer`: somebody else's entry comes before them.
        self.entries = {u: {"filename": f"{n}.tar.zst", "sha256": f"{n:064x}",
                            "target": u.partition("@")[2] or cli.PI_TARGET,
                            "components": PINS[u.partition("@")[0]]}
                        for n, u in enumerate(waiting, 70)}
        self.before = {stack: [_public_entry(stack, "01")] for stack in PINS}   # earlier releases'
        self.att.binary_index, self.att.waiting = "index-v3.json", list(waiting)
        self.att.published = dict(self.entries)
        self.att.runs.update({f"binary:{u}": {"repo": cli.BIN, "id": n}
                              for n, u in enumerate(waiting, 70)})
        self.public, self.newer = {}, newer
        self.moves = [move] if isinstance(move, str) else list(move)      # one per dispatched move
        if waiting:     # a PC build that failed after its fragment: claimed, but it does not wait
            self.att.published["meshcom@amd64-resolute"] = {"filename": "x"}
            self.att.runs["binary:meshcom@amd64-resolute"] = {"repo": cli.BIN, "id": 79}
            self.att.dispatched = [*waiting, "meshcom@amd64-resolute"]
        self.refuse, self.timeouts = refuse, timeouts
        self.unreadable, self.attempts = unreadable or {}, attempts or {}
        self.flag_issue, self.calls, self.waited, self.closed = flag_issue, [], [], []
        self.bodies = []

    def save_attempt(self, number, att):
        self.bodies.append(att.to_body())       # what the image stage, another job, reads

    @staticmethod
    def _id(workflow, inputs):
        # The interface names, written out: a rename on either side must fail here.
        if workflow == "install-pc.yml":
            return 8
        if workflow == "publish-waiting.yml":
            return 10
        return 9 if (inputs or {}).get("pc_verify") == "true" else 6

    def dispatch(self, repo, workflow, ref, inputs=None):
        run_id = self._id(workflow, inputs)
        self.calls.append((run_id, dict(inputs or {}), [w for w, _ in self.waited]))
        if run_id in self.refuse:
            raise cli.GitHubError(f"POST {workflow} dispatches -> 422")
        if run_id == 10:
            for unit, entry in self.entries.items():
                if str(self.att.runs[f"binary:{unit}"]["id"]) not in inputs["runs"].split():
                    continue
                other = [dict(entry, sha256="f" * 64)] if self.newer else []
                self.public.setdefault(unit.partition("@")[0], []).extend(
                    [*other, dict(entry, published_at="2026-12-24T12:00:00Z", build_run="70.1")])
        return run_id

    def release_asset(self, repo, tag, name):
        import json
        assert name == "index-v3.json"
        if self.before is None:
            raise cli.GitHubError("GET index-v3.json -> 502")
        stacks = {s: self.public.get(s, []) + self.before.get(s, []) for s in PINS}
        return json.dumps({"schema": 3, "stacks": stacks}).encode()

    def file_at(self, repo, path, sha):
        return GATE_MANIFEST if path == cli.MANIFEST else super().file_at(repo, path, sha)

    def wait(self, repo, run_id, bound, external=None):
        self.waited.append((int(run_id), bound))
        if int(run_id) == 10:
            assert '"publish-waiting"' in self.bodies[-1], "recorded before it is waited for"
            return ({"timed_out": True} if 10 in self.timeouts else
                    {"head_sha": CAND, "workflow_id": 42, "run_attempt": 1,
                     "conclusion": self.moves.pop(0), "html_url": "u"})
        if self.unreadable.get(int(run_id)) == "wait":
            raise cli.GitHubError(f"GET /actions/runs/{run_id} -> 502")
        if int(run_id) in self.timeouts:
            return {"timed_out": True}
        run = super().wait(repo, run_id, bound, external)
        run["run_attempt"] = self.attempts.get(int(run_id), 1)
        return run

    def jobs(self, repo, run_id, attempt=1):
        if self.unreadable.get(int(run_id)) == "jobs":
            raise cli.GitHubError(f"GET /actions/runs/{run_id}/jobs -> 502")
        return super().jobs(repo, run_id, attempt)

    def open_issues(self, repo, label):
        return ([{"number": 4, "title": f"degraded image-gate: {UBUNTU}"}]
                if self.flag_issue and label == cli.DEGRADED else [])

    def comments(self, repo, number):
        return []

    def comment(self, repo, number, body):
        pass

    def update_issue(self, repo, number, **fields):
        if fields.get("state") == "closed":
            self.closed.append(number)


def _notes(ctx):
    return "\n".join(ctx.att.notes)


def test_a_red_pc_gate_withholds_the_pc_image_and_releases_the_rest():
    ctx = _GateCtx(debian="failure", x86="failure")
    assert cli.stage_prove(ctx) == 0
    assert getattr(ctx.att, "withheld", None) == ["pc-headless"]
    assert f"image pc-headless withheld: {DEBIAN}: failure; {X86}: failure" in _notes(ctx)
    assert any("image pc-headless withheld" in s for s in ctx.summaries)
    assert getattr(Attempt.from_body(ctx.bodies[-1]), "withheld", None) == ["pc-headless"]
    assert {f"issue: degraded image-gate: {DEBIAN}", f"issue: degraded image-gate: {X86}"} <= set(
        ctx.summaries)


def test_green_pc_gates_withhold_nothing_and_a_red_ubuntu_run_is_only_reported():
    ctx = _GateCtx(ubuntu="failure")
    assert cli.stage_prove(ctx) == 0
    assert [(i, inputs) for i, inputs, _ in ctx.calls] == [
        (6, {"release_verify": "true"}), (8, {}), (9, {"pc_verify": "true"})]
    assert getattr(ctx.att, "withheld", None) == []
    assert [s for s in ctx.summaries if s.startswith("issue: degraded image-gate")] == [
        f"issue: degraded image-gate: {UBUNTU}"]


@pytest.mark.parametrize("over, reason", [
    ({"debian": "skipped"}, f"{DEBIAN}: skipped"),
    ({"drop": (DEBIAN,)}, f"{DEBIAN}: no such job in the run"),
    ({"sha": "d" * 40}, f"{DEBIAN}: ran on ddddddddd, not the candidate"),
    ({"attempts": {8: 2}}, f"{DEBIAN}: run attempt 2 is not the recorded 1"),
    ({"timeouts": (8,)}, f"{DEBIAN}: did not finish within 40 min"),
])
def test_a_debian_job_that_is_not_green_on_this_candidate_withholds_the_pc_image(over, reason):
    ctx = _GateCtx(**over)
    assert cli.stage_prove(ctx) == 0
    assert getattr(ctx.att, "withheld", None) == ["pc-headless"]
    assert f"image pc-headless withheld: {reason}" in _notes(ctx)
    assert f"issue: degraded image-gate: {DEBIAN}" in ctx.summaries


def test_a_refused_pc_dispatch_withholds_the_pc_image_and_stops_nothing():
    ctx = _GateCtx(refuse=(9,))
    assert cli.stage_prove(ctx) == 0
    assert getattr(ctx.att, "withheld", None) == ["pc-headless"]
    assert f"{X86}: dispatch refused: POST testlab.yml dispatches -> 422" in _notes(ctx)
    assert "testlab-pc" not in ctx.att.runs
    assert f"issue: degraded image-gate: {X86}" in ctx.summaries


def test_a_green_install_pc_run_never_masks_a_red_pi_lane():
    with pytest.raises(cli.Stop):
        cli.stage_prove(_GateCtx(pi="failure"))


def test_a_prove_stop_lists_only_the_release_verdicts_runs():
    ctx = _GateCtx(pi="failure", debian="failure")
    with pytest.raises(cli.Stop) as stop:
        cli.stage_prove(ctx)
    detail = stop.value.detail
    assert f"`{cli.LANE_JOB}`" in detail and "actions/runs/6" in detail
    assert "actions/runs/8" not in detail and DEBIAN not in detail


def test_every_gate_run_starts_beside_the_pi_run():
    ctx = _GateCtx()
    assert cli.stage_prove(ctx) == 0
    started = {i: waited for i, _, waited in ctx.calls}
    assert started[8] == [] and started[9] == []    # nothing was waited for before either start
    order = [i for i, _ in ctx.waited]
    assert order.index(6) < order.index(8) and order.index(6) < order.index(9)
    assert dict(ctx.waited)[8] == dict(ctx.waited)[9] == cli.IMAGE_GATE_WAIT


WAITING = ("meshcom", "meshcom@amd64-trixie")


def test_waiting_builds_are_tested_then_moved_and_only_then_installed_on_a_pc():
    """Both lab runs install the waiting builds by their run ids. The move starts after the Pi
    verdict, install-pc (it reads the public list) after the move."""
    ctx = _GateCtx(waiting=WAITING)
    assert cli.stage_prove(ctx) == 0
    assert [(i, inputs) for i, inputs, _ in ctx.calls] == [
        (6, {"release_verify": "true", "waiting": "70 71"}),
        (9, {"pc_verify": "true", "waiting": "70 71"}), (10, {"runs": "70 71"}), (8, {})]
    started = {i: waited for i, _, waited in ctx.calls}
    assert started[9] == [] and 6 in started[10]
    assert [i for i, _ in ctx.waited][-3:] == [9, 10, 8]    # each once, the PC lab before the move
    assert ctx.att.withheld == []
    assert ctx.att.runs["publish-waiting"]["repo"] == cli.BIN


@pytest.mark.parametrize("over, why", [
    ({"x86": "failure"}, "failure"),
    ({"timeouts": (9,)}, "did not finish within 40 min"),
    ({"refuse": (9,)}, "dispatch refused"),
    ({"unreadable": {9: "jobs"}}, "evidence unreadable"),
])
def test_pc_builds_the_pc_lab_did_not_pass_stay_out_of_the_public_list(over, why):
    """The Pi's builds go public and the release goes on. The PC build keeps waiting; the note and
    its issue name the run that makes it public by hand."""
    ctx = _GateCtx(waiting=(*WAITING, "meshtastic@amd64-resolute"), **over)
    assert cli.stage_prove(ctx) == 0
    assert [inputs for i, inputs, _ in ctx.calls if i == 10] == [{"runs": "70"}]
    assert [e["target"] for e in ctx.public["meshcom"]] == [cli.PI_TARGET]
    assert Attempt.from_body(ctx.bodies[-1]).waiting == ["meshcom"]
    note = next(n for n in ctx.att.notes if n.startswith("meshcom@amd64-trixie binary"))
    assert f"{X86}: {why}" in note and "publish-waiting.yml with run 71" in note
    assert "issue: degraded binary: meshcom@amd64-trixie" in ctx.summaries
    assert ctx.att.withheld == ["pc-headless"]


@pytest.mark.parametrize("x86, closed", [("success", [5]), ("failure", [])])
def test_the_issue_of_a_pc_build_is_closed_once_the_build_is_public(monkeypatch, x86, closed):
    """A red PC lab in every release is one state that lasts, so its issue stays open and counts on."""
    ctx = _GateCtx(waiting=WAITING, x86=x86)
    monkeypatch.setattr(ctx, "open_issues", lambda repo, label: [
        {"number": 5, "title": "degraded binary: meshcom@amd64-trixie"}] if label == cli.DEGRADED else [])
    assert cli.stage_prove(ctx) == 0
    assert ctx.closed == closed
    assert "issue: degraded binary: meshcom@amd64-trixie" not in ctx.summaries


def test_no_move_is_started_when_only_a_pc_build_waited_and_its_lab_is_red():
    ctx = _GateCtx(waiting=("meshcom@amd64-trixie",), x86="failure")
    assert cli.stage_prove(ctx) == 0
    assert 10 not in [i for i, _, _ in ctx.calls]


def test_a_failed_pc_build_withholds_the_pc_image_although_every_gate_is_green():
    """The images builder checks the public list for all images of a tag at once: one without its
    binary would stop the Pi images too. Ubuntu 26.04's build (failed as well) is in no image. The
    public PC build is at the same commits: a move of the web client or the CLI changes none."""
    ctx = _GateCtx(waiting=("meshcom",))
    ctx.att.dispatched.append("meshcom@amd64-trixie")
    ctx.att.published["meshcom@amd64-trixie"] = {"filename": "x"}   # claimed before it failed
    assert cli.stage_prove(ctx) == 0
    assert ctx.att.withheld == ["pc-headless"]
    assert ("image pc-headless withheld: meshcom@amd64-trixie: its new build is not public"
            in ctx.att.notes)


OLD = "0" * 40
NOT_AT_PINS = "meshcom@amd64-trixie: its public build is not at this release's commits"


@pytest.mark.parametrize("meshcom, reason", [
    ([_public_entry("meshcom", "02", meshcom_qemu=OLD), _public_entry("meshcom", "01")], NOT_AT_PINS),
    ([_public_entry("meshcom", "02", meshcom_gps_relay=OLD)], NOT_AT_PINS),     # carried, not covered
    ([_public_entry("meshcom", "02", cli.PI_TARGET)], NOT_AT_PINS),             # none for a PC
    (None, "the public binaries could not be compared: GET index-v3.json -> 502"),
    ([_public_entry("meshcom", "01", meshcom_qemu=OLD), _public_entry("meshcom", "02")], ""),
])
def test_a_pc_binary_an_earlier_release_left_behind_withholds_the_pc_image(meshcom, reason):
    """This release moves nothing, so its record knows no build. The public list does: the entry
    published last is the one an image gets, and the images builder checks just that one."""
    ctx = _GateCtx()
    ctx.before = meshcom and {**ctx.before, "meshcom": meshcom}
    assert cli.stage_prove(ctx) == 0
    assert ctx.att.withheld == (["pc-headless"] if reason else [])
    assert (f"image pc-headless withheld: {reason}" in ctx.att.notes) == bool(reason)


def test_a_candidate_on_the_older_index_withholds_the_pc_image_only(monkeypatch):
    """index.json has one entry per stack, the Pi's, where index-v3.json has a list."""
    ctx = _GateCtx()
    ctx.att.binary_index = "index.json"
    monkeypatch.setitem(globals(), "GATE_MANIFEST", GATE_MANIFEST.replace("index-v3.json", "index.json"))
    monkeypatch.setattr(ctx, "release_asset", lambda repo, tag, name: json.dumps(
        {"schema": 2, "stacks": {s: _public_entry(s, "01", cli.PI_TARGET) for s in PINS}}).encode())
    assert cli.stage_prove(ctx) == 0
    assert ctx.att.withheld == ["pc-headless"]


def test_a_pc_install_refused_after_the_move_withholds_the_pc_image_by_name():
    ctx = _GateCtx(waiting=WAITING, refuse=(8,))
    assert cli.stage_prove(ctx) == 0
    assert ctx.att.withheld == ["pc-headless"]
    assert f"{DEBIAN}: dispatch refused: POST install-pc.yml dispatches -> 422" in _notes(ctx)


def test_a_cancelled_move_is_asked_for_once_more():
    ctx = _GateCtx(waiting=WAITING, move=("cancelled", "success"))
    assert cli.stage_prove(ctx) == 0
    assert [i for i, _, _ in ctx.calls] == [6, 9, 10, 10, 8]


def test_a_red_pi_lane_leaves_the_waiting_builds_where_they_are():
    ctx = _GateCtx(pi="failure", waiting=WAITING)
    with pytest.raises(cli.Stop):
        cli.stage_prove(ctx)
    assert [i for i, _, _ in ctx.calls] == [6, 9]           # no move, no install-pc
    assert ctx.public == {}


@pytest.mark.parametrize("over, said", [
    ({"move": "failure"}, "could not be made public (failure)"),
    ({"move": ("cancelled", "cancelled")}, "could not be made public (cancelled)"),
    ({"timeouts": (10,)}, "could not be made public (not finished)"),
    ({"newer": True}, "meshcom, meshcom@amd64-trixie is not the newest entry"),
])
def test_a_move_that_is_not_confirmed_stops_the_release(monkeypatch, over, said):
    ctx = _GateCtx(waiting=WAITING, **over)
    monkeypatch.setattr(ctx, "open_issues", lambda repo, label: [
        {"number": 5, "title": "degraded binary: meshcom@amd64-trixie"}] if label == cli.DEGRADED else [])
    with pytest.raises(cli.Stop) as stop:
        cli.stage_prove(ctx)
    assert said in stop.value.observed
    assert 8 not in [i for i, _, _ in ctx.calls]
    assert ctx.closed == [], "the issue of a build that is not known to be public"


def test_a_red_pi_lane_stops_and_the_running_pc_run_is_never_its_cause():
    ctx = _GateCtx(pi="failure", x86="failure")
    with pytest.raises(cli.Stop) as stop:
        cli.stage_prove(ctx)
    assert 9 in [i for i, _, _ in ctx.calls]
    assert 9 not in dict(ctx.waited)
    assert "actions/runs/9" not in stop.value.detail and X86 not in stop.value.detail


@pytest.mark.parametrize("left, gate, move", [
    (40 * 60, 10 * 60, 30 * 60), (10 * 60, 0, 10 * 60), (-5, 0, 0)])
def test_the_waits_never_outlast_the_prove_job_and_the_move_keeps_its_time(
        monkeypatch, left, gate, move):
    import types
    now = {"t": 0.0}
    monkeypatch.setattr(cli, "time", types.SimpleNamespace(monotonic=lambda: now["t"]))

    class _Slow(_GateCtx):
        def wait(self, repo, run_id, b, external=None):
            if int(run_id) == 6:            # the Pi run used the prove job's time up to `left`
                now["t"] = (300 - 15) * 60 - left   # the prove job's 300 min less the margin
            return super().wait(repo, run_id, b, external)

    ctx = _Slow(timeouts=(9,), waiting=WAITING)
    assert cli.stage_prove(ctx) == 0
    assert dict(ctx.waited).get(9) == gate
    assert dict(ctx.waited).get(10) == move
    assert f"{X86}: did not finish within {round(gate / 60)} min" in _notes(ctx)


def test_the_prove_ceiling_is_the_prove_jobs_own_timeout():
    import re
    from pathlib import Path
    text = (Path(__file__).resolve().parents[1]
            / ".github" / "workflows" / "release.yml").read_text()
    jobs = re.split(r"\n  (?=[a-z][a-z-]*:\n)", text)
    prove = next(j for j in jobs if j.startswith("prove:"))
    minutes = int(re.search(r"\n    timeout-minutes: (\d+)", prove)[1])
    assert minutes * 60 == getattr(cli, "PROVE_JOB_S", None)


@pytest.mark.parametrize("unreadable", [{9: "jobs"}, {8: "wait"}])
def test_unreadable_pc_evidence_withholds_the_pc_image_and_never_ends_prove(unreadable):
    ctx = _GateCtx(unreadable=unreadable, flag_issue=True)
    assert cli.stage_prove(ctx) == 0
    assert getattr(ctx.att, "withheld", None) == ["pc-headless"]
    assert "evidence unreadable: GET /actions/runs/" in _notes(ctx)
    assert f"issue: degraded image-gate: {X86 if 9 in unreadable else DEBIAN}" in ctx.summaries
    if 8 in unreadable:
        assert ctx.closed == []             # an unread install-pc run closes no Ubuntu issue


def test_a_green_ubuntu_job_read_on_the_candidate_closes_its_issue():
    ctx = _GateCtx(flag_issue=True)
    assert cli.stage_prove(ctx) == 0
    assert ctx.closed == [4]


def test_the_image_stage_reads_the_withheld_image_from_the_saved_record(monkeypatch, tmp_path):
    """The image stage is another job: what it knows of the gates is the record prove saved."""
    from tests.test_dispatch_lag import _image_tag_message
    ctx = _GateCtx(debian="failure")
    assert cli.stage_prove(ctx) == 0
    att = Attempt.from_body(ctx.bodies[-1])
    att.state = "released"                  # the release stage's step, between the two jobs
    assert "withhold: pc-headless\n" in _image_tag_message(monkeypatch, tmp_path, att)
