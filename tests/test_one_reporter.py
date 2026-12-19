"""No two stop reports ever run at the same time, so one key never gets two open issues by a race.

1. At run time, `_report_stop` files only in a job of this repository's release.yml, identified
   by file (GITHUB_WORKFLOW_REF, any ref), never by the `name:` other workflows may share; a report
   from any other workflow, which could run beside a release run, is refused.
2. release.yml is ONE concurrency group, `release`, never cancelled in progress, which no job
   overrides; its one matrix (`build`) runs one instance at a time: one release run, and in it
   one instance of each job at a time.
3. Inside one run, the reporting jobs' `needs` and their WHOLE `if:` expressions are exactly the
   reviewed ones below, and release.yml has no job but these and `web`/`heartbeat`. With them, two
   reporting jobs either depend on each other or cannot both run: a `finish-*` job runs only in
   `finish` mode, where `plan` (the root of every other chain) never runs; integrate/image/finalize
   need `release` to have SUCCEEDED, while `recover` runs only in `recover` mode (no plan, so no
   release) or when a stage before them failed or was cancelled. Any change to one of these fails
   here and must be reviewed against that argument.
4. `web` and `heartbeat`, which may run beside them, return before the report path, whatever they
   raise.
`_file_report` still reconciles on every report, so a duplicate left by anything else (an issue
opened by hand, an interrupted cleanup) converges at the next report.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from bot import cli
from tests.test_report import _plan_stop, _StopCtx, _StopStore

RELEASE_YML = Path(__file__).resolve().parents[1] / ".github" / "workflows" / cli.RELEASE_WORKFLOW
HERE = f"{cli.BOT}/.github/workflows/{cli.RELEASE_WORKFLOW}"
NOT_REPORTING = {"web", "heartbeat", "pins"}

EXPECTED = {   # reporting job: (needs, whole `if:`, whitespace normalised)
    "plan": (["pins"], "${{ !cancelled() && (github.event_name != 'schedule' || vars.SCHEDULE_ENABLED == 'true') && "
                 "((inputs.mode || 'full') == 'full' || inputs.mode == 'watch-only' || "
                 "inputs.mode == 'dry-run') }}"),
    "build": (["plan"], "${{ needs.plan.outputs.proceed == 'true' && "
                        "needs.plan.outputs.binary_stacks != '' }}"),
    "prove": (["plan", "build"], "${{ always() && needs.plan.outputs.proceed == 'true' && "
                                 "needs.build.result != 'failure' && "
                                 "needs.build.result != 'cancelled' }}"),
    "release": (["plan", "prove"], "${{ always() && needs.plan.outputs.proceed == 'true' && "
                                   "needs.prove.result == 'success' }}"),
    "integrate": (["plan", "release"], "${{ !cancelled() && needs.release.result == 'success' }}"),
    "image": (["plan", "release", "integrate"],
              "${{ !cancelled() && needs.release.result == 'success' }}"),
    "finalize": (["plan", "release", "integrate", "image"],
                 "${{ !cancelled() && needs.release.result == 'success' }}"),
    "recover": (["plan", "build", "prove", "release"],
                "${{ always() && (inputs.mode == 'recover' || needs.plan.result == 'failure' || "
                "needs.plan.result == 'cancelled' || needs.build.result == 'failure' || "
                "needs.build.result == 'cancelled' || needs.prove.result == 'failure' || "
                "needs.prove.result == 'cancelled' || needs.release.result == 'failure' || "
                "needs.release.result == 'cancelled') }}"),
    "finish-integrate": ([], "${{ inputs.mode == 'finish' }}"),
    "finish-image": (["finish-integrate"], "${{ always() && inputs.mode == 'finish' }}"),
    "finish-close": (["finish-integrate", "finish-image"],
                     "${{ always() && inputs.mode == 'finish' }}"),
}


def _release() -> dict:
    return yaml.safe_load(RELEASE_YML.read_text())


@pytest.mark.parametrize("ref", [
    None,                                                    # outside GitHub Actions
    "",
    f"{cli.BOT}/.github/workflows/other.yml@refs/heads/main",   # a workflow NAMED release, elsewhere
    f"someone/fork/.github/workflows/{cli.RELEASE_WORKFLOW}@refs/heads/main",  # another repo
    f"{HERE}x@refs/heads/main",                              # a longer file name
    f"x{HERE}@refs/heads/main",                              # a longer repository
    f"{HERE}",                                               # no ref
    f"{HERE}@",                                              # an empty ref
    f"{cli.BOT}/.github/workflows/sub/{cli.RELEASE_WORKFLOW}@refs/heads/main",
], ids=["unset", "empty", "other-file", "other-repo", "longer-file", "longer-repo", "no-ref",
        "empty-ref", "sub-dir"])
def test_a_report_outside_this_repositorys_release_yml_files_nothing(monkeypatch, ref):
    if ref is None:
        monkeypatch.delenv("GITHUB_WORKFLOW_REF")
    else:
        monkeypatch.setenv("GITHUB_WORKFLOW_REF", ref)
    monkeypatch.setenv("GITHUB_WORKFLOW", "release")         # the name proves nothing
    store = _StopStore()
    cli._report_stop(_StopCtx(store, "101", version="0.12.11"), _plan_stop())
    assert store.issues == {} and store.notes == {}


@pytest.mark.parametrize("ref", ["refs/heads/main", "refs/heads/topic", "refs/tags/v1"])
def test_a_report_in_release_yml_at_any_ref_files_its_issue(monkeypatch, ref):
    monkeypatch.setenv("GITHUB_WORKFLOW_REF", f"{HERE}@{ref}")
    store = _StopStore()
    cli._report_stop(_StopCtx(store, "101", version="0.12.11"), _plan_stop())
    assert list(store.issues) == [1]


def test_one_release_run_at_a_time_with_one_instance_of_each_job_at_a_time():
    flow = _release()
    assert flow["concurrency"] == {"group": "release", "cancel-in-progress": False}
    assert [n for n, j in flow["jobs"].items() if "concurrency" in j] == []
    # The one matrix, `build`, runs its instances one after another: max-parallel 1.
    assert {n: j["strategy"] for n, j in flow["jobs"].items() if "strategy" in j} == {
        "build": {"max-parallel": 1, "fail-fast": True,
                  "matrix": {"stack": "${{ fromJSON(needs.plan.outputs.binary_stacks_json) }}"}}}


def test_the_jobs_and_the_reporting_conditions_are_exactly_the_reviewed_ones():
    jobs = _release()["jobs"]
    assert sorted(jobs) == sorted({*EXPECTED, *NOT_REPORTING})
    for name, (needs, cond) in EXPECTED.items():
        got = jobs[name].get("needs") or []
        assert ([got] if isinstance(got, str) else list(got)) == needs, name
        assert " ".join(str(jobs[name].get("if", "")).split()) == cond, name


@pytest.mark.parametrize("stage", sorted(NOT_REPORTING))
@pytest.mark.parametrize("error", [cli.Stop("x", "boom", "nothing"), RuntimeError("boom")],
                         ids=["stop", "unexpected"])
def test_web_and_heartbeat_return_before_the_report_path(monkeypatch, stage, error):
    reported = []
    monkeypatch.setattr(cli, "_report_stop", lambda ctx, stop: reported.append(stop))

    def fails(*a, **k):
        raise error
    monkeypatch.setattr(cli, f"stage_{stage}", fails)
    with pytest.raises(type(error)):
        cli.main([stage])
    assert reported == []


def test_an_unexpected_error_in_a_stage_takes_the_generic_report_and_is_raised(monkeypatch):
    reported = []
    monkeypatch.setattr(cli, "_report_stop", lambda ctx, stop: reported.append(stop))
    monkeypatch.setattr(cli, "report_retry_outcome", lambda ctx, text: None)

    def fails(ctx):
        raise RuntimeError("boom")
    monkeypatch.setattr(cli, "stage_plan", fails)
    with pytest.raises(RuntimeError):
        cli.main(["plan"])
    assert len(reported) == 1 and "unexpected RuntimeError" in reported[0].observed
    assert reported[0].code == "", "an unnamed cause is never merged"


def test_a_retry_comment_keeps_a_fenced_stop_text_in_its_fence(monkeypatch, tmp_path):
    # the pins job's stop text is fenced; glued to the comment's first line its fence would not
    # open and the untrusted text would render as Markdown on the public incident
    from bot import pins_check as pc
    observed = pc.fenced("[click](https://x.example) @someone", pc.LOCK_DIFF_MAX)
    posted = []

    class Gh:
        def comment(self, repo, number, body):
            posted.append(body)

    class C:
        run_id, retry_of, retry_incident, bot_gh, work = "1001", "100", [42], Gh(), tmp_path / "work"
    monkeypatch.setattr(cli, "Ctx", C)
    monkeypatch.setattr(cli, "_report_stop", lambda ctx, stop: False)

    def stops(ctx):
        raise cli.Stop("prepare", observed, "hold")
    monkeypatch.setattr(cli, "stage_plan", stops)
    assert cli.main(["plan"]) == 1
    assert posted == [f"Retry 1001: stopped at prepare —\n\n{observed}"]
    assert [ln for ln in posted[0].splitlines() if "`" in ln] == ["```", "```"]


def test_an_unreadable_record_still_tells_the_retrys_incident(monkeypatch, tmp_path):
    """A retry that ends on an attempt record it cannot read reports that end on its incident,
    as every other stop does, rather than leaving the incident waiting on it."""
    from bot.attempt import Unreadable
    posted = []

    class Gh:
        def comment(self, repo, number, body):
            posted.append((number, body))

    class C:
        run_id, retry_of, retry_incident, bot_gh, work = "1001", "100", [42], Gh(), tmp_path / "work"
    monkeypatch.setattr(cli, "Ctx", C)
    # Isolate incident reporting from the separate stop-report delivery.
    monkeypatch.setattr(cli, "_report_stop", lambda ctx, stop: False)

    def unreadable(ctx):
        raise Unreadable("an attempt record could not be read (x)")
    monkeypatch.setattr(cli, "stage_plan", unreadable)
    assert cli.main(["plan"]) == 1
    assert len(posted) == 1, "the incident was not told"
    [(number, said)] = posted
    assert number == 42 and said.startswith("Retry 1001: stopped at plan")
    assert "could not be read (x)" in said


def test_the_tokens_reach_the_bots_own_steps_only():
    # no workflow-level token, so no action step (checkout, setup-python) holds one
    wf = _release()
    tokens = {"AUTO_RELEASE_TOKEN", "GITHUB_TOKEN"}
    assert not tokens & set(wf["env"])
    assert all(not tokens & set(job.get("env", {})) for job in wf["jobs"].values())  # job-level
    steps = [s for job in wf["jobs"].values() for s in job["steps"]]
    bot = [s for s in steps if str(s.get("run", "")).startswith("python -m bot.cli ")
           and s["run"] != "python -m bot.cli pins"]
    assert len(bot) == 13 and all(tokens <= set(s.get("env", {})) for s in bot)
    assert all(not tokens & set(s.get("env", {})) for s in steps if "uses" in s)


def test_the_pins_job_never_holds_the_release_token():
    # pip and git on third-party code (a build backend may run) happen in `pins` only
    jobs = _release()["jobs"]
    pins = jobs["pins"]
    assert "secrets." not in yaml.safe_dump(pins) and "AUTO_RELEASE_TOKEN" not in yaml.safe_dump(pins)
    assert pins["permissions"] == {"contents": "read"}
    assert isinstance(pins.get("timeout-minutes"), int)
    assert pins["steps"][:2] == jobs["plan"]["steps"][:2]     # checkout (no credentials), Pythons
    assert pins["steps"][0]["with"] == {"persist-credentials": False}
    assert pins["steps"][2]["run"] == "python -m bot.cli pins"
    assert pins["steps"][2]["env"] == {"GITHUB_TOKEN": "${{ github.token }}"}
    # its output is data: it reaches the plan step through env only, never into a script
    for job in jobs.values():
        for s in job["steps"]:
            assert "needs.pins.outputs" not in str(s.get("run", "")) + str(s.get("with", ""))
    assert jobs["plan"]["steps"][2]["env"]["PINS"] == "${{ needs.pins.outputs.pins }}"
