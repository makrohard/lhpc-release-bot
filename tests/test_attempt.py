"""The attempt record: what a run owes the world, and what a recovery is allowed to undo.

This is the part that decides whether a failed run leaves the last release intact. Each case
here is a way the run could lose track of what it already did: a lost reply, a cancelled job, a
released controller whose image never came, a record that has to survive longer than any run
artifact does, or a record nobody can read.
"""
from __future__ import annotations

import pytest

from bot import gh as ghmod
from bot.attempt import Attempt, Unreadable, recovery_decision
from bot.gh import GitHubError

CAND, OTHER = "c" * 40, "9" * 40
ENTRY = {"sha256": "a" * 64, "filename": "meshtastic-x.tar.zst"}


def att(**kw) -> Attempt:
    base = {"run_id": "1", "version": "0.3.6", "base_sha": "b" * 40, "candidate_sha": CAND,
            "branch": "pins/0.3.6-1"}
    base.update(kw)
    return Attempt(**base)


def test_a_record_survives_a_round_trip_through_an_issue_body():
    """The record lives in an issue because an issue never expires — a run artifact does, and a
    recovery may happen long after the run that needs it."""
    a = att(state="mutated", published={"meshtastic": ENTRY}, dispatched=["meshtastic"],
            index_snapshot={"schema": 2, "stacks": {}},
            runs={"ci": {"repo": "o/r", "id": 1, "workflow": 2, "attempt": 1, "sha": CAND}})
    assert Attempt.from_body(a.to_body()) == a


def test_a_record_written_before_the_history_index_reads_index_json():
    """Records outlive runs: one without `binary_index` published into index.json."""
    import json
    body = att(state="mutated", dispatched=["meshtastic"], index_snapshot={"stacks": {}}).to_body()
    old = body.replace('"binary_index": "index.json",\n  ', "")
    assert "binary_index" not in old and json.loads(old.split("<!--attempt\n")[1].split("\n-->")[0])
    assert Attempt.from_body(old).binary_index == "index.json"


def test_a_record_naming_an_index_the_bot_never_writes_is_unreadable():
    with pytest.raises(Unreadable, match="binary_index"):
        att(state="mutated", dispatched=["meshtastic"], index_snapshot={"stacks": {}},
            binary_index="index.prev.json").validate()


def test_a_body_with_no_record_is_absent_but_an_unreadable_one_raises():
    """The distinction the whole recovery rests on: nothing was written here, versus something
    was written and cannot be read. The second must never be treated as the first."""
    assert Attempt.from_body("just a human wrote here") is None
    assert Attempt.from_body("") is None
    with pytest.raises(Unreadable):
        Attempt.from_body("<!--attempt\nnot json\n-->")
    with pytest.raises(Unreadable):
        Attempt.from_body('<!--attempt\n{"state": "mutated", "run_id": "7"}\n-->')


def test_a_record_must_carry_what_its_own_state_needs():
    with pytest.raises(Unreadable, match="index_snapshot"):
        att(state="mutated").validate()
    with pytest.raises(Unreadable, match="branch"):
        att(state="prepared", branch="").validate()
    with pytest.raises(Unreadable, match="image_tag"):
        att(state="image-published").validate()
    with pytest.raises(Unreadable, match="not a commit sha"):
        att(candidate_sha="abc").validate()
    with pytest.raises(Unreadable, match="unknown attempt state"):
        att(state="halfway").validate()


@pytest.mark.parametrize("state,unresolved", [
    ("prepared", True), ("mutated", True), ("released", True), ("integrated", True),
    ("image-published", True), ("complete", False), ("restored", False)])
def test_only_a_finished_attempt_stops_blocking_the_next_release(state, unresolved):
    """`released` is NOT finished: the image is still owed, and the image builder resolves
    `main` — so another release would make that image impossible to cut."""
    a = att(state=state, index_snapshot={"stacks": {}}, image_tag="v0.3.6")
    assert a.unresolved is unresolved


def test_a_released_attempt_owes_both_integration_and_the_image():
    """Neither stage may declare the attempt finished on its own. An image that succeeded over
    a failed integration would close the only record the repair path can find."""
    assert att(state="released").owes == ["dev integration", "the image"]
    assert att(state="released", integration="fast-forward").owes == ["the image"]
    assert att(state="image-published", image_tag="v0.3.6").owes == ["dev integration"]
    assert att(state="image-published", image_tag="v0.3.6", integration="pr:12").owes == []
    assert att(state="prepared").owes == []          # nothing is owed before the commit point


def test_an_accepted_push_whose_reply_was_lost_is_still_a_release():
    """The job died before it could record `released`, but `main` is the candidate. Rolling the
    binaries back here would point every self-updating box at an index that cannot satisfy the
    release they just took."""
    a = att(state="mutated", published={"meshtastic": ENTRY}, dispatched=["meshtastic"],
            index_snapshot={"stacks": {}})
    assert recovery_decision(a, CAND, "", released_here=False) == "released"
    assert recovery_decision(a, OTHER, CAND, released_here=True) == "released"


def test_a_tag_of_the_same_name_on_another_commit_is_a_conflict_not_a_release():
    """Somebody else took the version. Neither undoing our binaries nor claiming their release
    is right; the attempt stays open for a person."""
    a = att(state="mutated", published={"meshtastic": ENTRY}, dispatched=["meshtastic"],
            index_snapshot={"stacks": {}})
    assert recovery_decision(a, OTHER, OTHER, released_here=False) == "conflict"


def test_a_dispatch_with_no_recorded_outcome_still_means_restore():
    """A publish was STARTED. That its result was never written down is not evidence that it
    did not happen, so the recovery must go and look rather than take the clean path."""
    a = att(state="mutated", dispatched=["meshtastic"], index_snapshot={"stacks": {}})
    assert recovery_decision(a, OTHER, "", released_here=False) == "restore"


def test_a_run_that_started_no_publish_only_has_a_branch_to_remove():
    assert recovery_decision(att(state="prepared"), OTHER, "", released_here=False) == "clean"


def test_an_open_attempt_names_the_two_commands_that_close_it():
    """The issue is what a maintainer reads at 22:00 on a Monday. Assert the command tokens it
    must offer, not the prose around them."""
    body = att(state="mutated", index_snapshot={"stacks": {}}).to_body()
    human = body.split("<!--attempt")[0]
    assert "finish" in human and "recover" in human
    assert "finish" not in att(state="complete").to_body().split("<!--attempt")[0]


def test_the_body_says_what_a_released_attempt_still_owes():
    human = att(state="released").to_body().split("<!--attempt")[0]
    assert "dev integration" in human and "the image" in human


def test_a_labelled_issue_with_no_readable_record_is_not_silence():
    """The label IS the assertion that a record was written: an issue that carries it and no
    record is unreadable and blocks, never "nothing here"."""
    from bot.attempt import record_of_labelled_issue
    for body in ("", "a person opened this by hand", "<!--attempt {\"run_id\": \"1\"}"):
        with pytest.raises(Unreadable, match="label but no attempt record"):
            record_of_labelled_issue(7, body)


def test_a_mutated_record_must_say_what_it_dispatched():
    """"Mutated" MEANS a publish may have started, so an empty `dispatched` describes something that
    cannot have happened; such a record must not validate and then recover as "clean"."""
    att = Attempt(run_id="1", state="mutated", version="0.3.9", base_sha="a" * 40,
                  candidate_sha="b" * 40, branch="pins/x", index_snapshot={"stacks": {}})
    with pytest.raises(Unreadable, match="dispatched"):
        att.validate()
    att.dispatched = ["meshtastic"]
    att.validate()


# ---- the automatic `finish` of a released attempt that owes only integration and the image ----

class _PlanCtx:
    """Only what `stage_plan` reaches for before the blocking check."""
    token, mode, retry_of, run_id = "t" * 20, "full", "", "5000"

    def __init__(self, att, dispatch_error=None, finish=None):
        self.att, self.saved, self.sent, self.summaries = att, [], [], []
        self.gh = self.bot_gh = self
        self._error, self._finish = dispatch_error, finish or {"status": "in_progress"}

    # Ctx
    def open_attempts(self):
        return [(7, self.att)]

    def save_attempt(self, number, att):
        self.saved.append(att.finish_run)
        return number

    def summary(self, text):
        self.summaries.append(text)

    def out(self, **kv):
        pass

    # GitHub
    def whoami(self):
        return {"login": "bot"}

    def token_expiry(self):
        return ""

    def get(self, path):
        return {}

    def run(self, repo, run_id):
        if self._finish.get("lag"):
            self._finish["lag"] -= 1
            raise GitHubError(f"GET /repos/{repo}/actions/runs/{run_id} -> 404", status=404)
        return dict(self._finish, id=run_id)

    def dispatched_run(self, repo, run_id):
        return ghmod.GitHub.dispatched_run(self, repo, run_id)     # the real wait for it

    def dispatch(self, repo, workflow, ref, inputs=None):
        self.sent.append(inputs)
        if self._error:
            raise self._error
        return 8123


def _owing(**over):
    base = {"run_id": "4000", "state": "released", "version": "0.12.10", "base_sha": "b" * 40,
            "candidate_sha": "c" * 40, "branch": "pins/0.12.10-4000", "image_tag": "",
            "integration": ""}
    return Attempt(**{**base, **over})


def test_an_attempt_owing_only_integration_and_image_is_finished_once():
    from bot import cli
    ctx = _PlanCtx(_owing())
    assert cli.stage_plan(ctx) == 0
    assert ctx.sent == [{"mode": "finish", "attempt": "4000"}]
    assert ctx.saved == ["dispatching:5000", "8123"]          # claimed before the send
    second = _PlanCtx(ctx.att)                                 # the next scheduled run
    assert cli.stage_plan(second) == 0 and second.sent == []


def test_a_claim_without_a_run_id_stops_naming_its_claimant_and_sends_nothing():
    # A green weekly run beside a claim nobody will ever resolve would hide it for good.
    from bot import cli
    ctx = _PlanCtx(_owing(finish_run="dispatching:4999"))
    with pytest.raises(cli.Stop) as stop:
        cli.stage_plan(ctx)
    assert ctx.sent == [] and "4999" in stop.value.observed


@pytest.mark.parametrize("conclusion", ["failure", "success", "cancelled"])
def test_a_finish_run_that_ended_with_the_attempt_still_owing_stops(conclusion):
    from bot import cli
    ctx = _PlanCtx(_owing(finish_run="8123"),
                   finish={"status": "completed", "conclusion": conclusion})
    with pytest.raises(cli.Stop) as stop:
        cli.stage_plan(ctx)
    assert ctx.sent == [] and "8123" in stop.value.observed and conclusion in stop.value.observed


def test_a_finish_run_not_yet_readable_is_waited_for_not_an_error(monkeypatch):
    """The finish run's id came from its dispatch reply; GitHub may 404 it for a while after."""
    from bot import cli
    monkeypatch.setattr(ghmod.time, "sleep", lambda s: None)
    ctx = _PlanCtx(_owing(finish_run="8123"), finish={"status": "in_progress", "lag": 2})
    assert cli.stage_plan(ctx) == 0
    assert ctx.sent == [] and "8123" in ctx.summaries[-1] and "in flight" in ctx.summaries[-1]


def test_a_refused_finish_dispatch_releases_its_claim():
    from bot import cli
    from bot.gh import GitHubError
    ctx = _PlanCtx(_owing(), dispatch_error=GitHubError("POST /repos/o/r/… -> 422: bad input"))
    with pytest.raises(cli.Stop):
        cli.stage_plan(ctx)
    assert ctx.att.finish_run == "" and ctx.saved == ["dispatching:5000", ""]


@pytest.mark.parametrize("said", ["POST /repos/o/r/… -> <urlopen error timed out>",
                                  "POST /repos/o/r/… -> 502: bad gateway"])
def test_a_finish_dispatch_that_may_have_been_accepted_keeps_its_claim(said):
    # The request may have started a run whose reply was lost: never send a second one.
    from bot import cli
    from bot.gh import GitHubError
    ctx = _PlanCtx(_owing(), dispatch_error=GitHubError(said))
    with pytest.raises(cli.Stop):
        cli.stage_plan(ctx)
    assert ctx.att.finish_run == "dispatching:5000"
    later = _PlanCtx(ctx.att)
    with pytest.raises(cli.Stop):
        cli.stage_plan(later)
    assert later.sent == []

# ---- one unreachable upstream does not stop the others from moving ----

class _Reached(Exception):
    """Raised where the plan goes on to edit the manifest: it got past the fault gate."""


def test_an_unreachable_source_beside_a_move_is_reported_and_the_plan_goes_on(tmp_path,
                                                                              monkeypatch):
    from bot import cli
    from bot.upstream import examine
    from tests.conftest import run_pins_job
    from tests.test_upstream import A, B, FakeRemote, _Unreadable, src
    unreachable = _Unreadable("git -C x fetch -q --tags origin main: fatal: unable to access "
                              "'https://h/': Could not resolve host: h")
    found = [examine(src(A, path="src/a"), {"track": "tip"}, unreachable),
             examine(src(A, path="src/b"), {"track": "tip"}, FakeRemote([A, B]))]
    (tmp_path / "loraham-pi-control").mkdir()
    (tmp_path / "loraham-pi-control" / cli.MANIFEST.split("/")[-1]).write_text("")
    (tmp_path / "loraham-pi-control" / "pyproject.toml").write_text('version = "0.3.6"\n')
    monkeypatch.setattr(cli, "tag_problems", lambda *a: [])      # its own file: test_changelog
    monkeypatch.setattr(cli, "MANIFEST", cli.MANIFEST.split("/")[-1])
    monkeypatch.setattr(cli, "git", lambda *a, **k: "b" * 40)
    monkeypatch.setattr(cli, "_findings",
                        lambda ctx, text, policy, dev="", lhpc=None, lock_of=None: (found, None))
    def note(ctx, kind, seen, examined):
        ctx.degraded.append((kind, sorted(seen), sorted(examined)))
    monkeypatch.setattr(cli, "_degraded", note, raising=False)       # absent before the change
    ctx = _PlanCtx(_owing(state="complete"))
    ctx.degraded = []
    ctx.clone = lambda repo, ref="", token="": tmp_path / "loraham-pi-control"
    ctx.ref = lambda repo, ref: "d" * 40
    run_pins_job(ctx, monkeypatch, tmp_path / "loraham-pi-control")
    monkeypatch.setattr(cli, "_edit", lambda *a, **k: (_ for _ in ()).throw(_Reached))
    with pytest.raises(_Reached):
        cli.stage_plan(ctx)
    assert any("Not moved this run" in s and "`src/a`" in s for s in ctx.summaries)
    assert ctx.degraded == [("source", ["src/a"], ["src/a", "src/b"]),
                            ("freeze", [], ["src/a", "src/b"]),
                            ("release", [], ["version"])]     # tags clean: the hold is examined


# ---- one failed read after a dispatch never loses the run it started ----

@pytest.mark.parametrize("body", ["readable", "cut-short"])
def test_a_failed_read_after_a_dispatch_keeps_the_run_and_its_identity(tmp_path, monkeypatch,
                                                                       body):
    """A 500 on the first read of a build just started must not lose the dispatch reply's id.
    The id is recorded at once; workflow and commit come from the run the wait returns,
    and are saved before the evidence is judged, so the red build still names its stack."""
    from bot import cli
    from bot.gh import GitHubError
    from tests.test_autofreeze import BUILD_POLICY, _BuildCtx

    class Ctx(_BuildCtx):
        record_run = cli.Ctx.record_run         # the real one

        def save_attempt(self, number, att):
            self.records.append({k: dict(v) for k, v in att.runs.items()})
            return super().save_attempt(number, att)

    def blip(repo, run_id):
        if body == "readable":
            raise GitHubError(f"GET /repos/{repo}/actions/runs/{run_id} -> 500: Server Error")
        return transport.run(repo, run_id)       # the real client: a 500 whose body is cut

    import email.message
    import http.client
    import io
    import urllib.error

    from bot import gh
    from bot.gh import GitHub

    class _CutBody(io.BytesIO):
        def read(self, *a):
            raise http.client.IncompleteRead(b"<ht")

    def cut_500(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 500, "said", email.message.Message(),
                                     _CutBody())
    transport = GitHub("t")
    monkeypatch.setattr(gh.urllib.request, "urlopen", cut_500)    # the fake: no network
    monkeypatch.setattr(gh.time, "sleep", lambda s: None)

    monkeypatch.setenv("BINARY_STACK", "meshtastic")
    monkeypatch.setattr(cli, "MANIFEST", "m.toml")
    monkeypatch.setattr(cli.up, "load_policy", lambda p: BUILD_POLICY)
    monkeypatch.setattr(cli, "git", lambda *a, **k: "")
    key, judged = "binary:meshtastic", []
    real_entry = cli._candidate_entry

    def entry(c, rec, stack, candidate):        # the first evidence read after the wait
        judged.append(ctx.records[-1][key])
        return real_entry(c, rec, stack, candidate)

    monkeypatch.setattr(cli, "_candidate_entry", entry)
    ctx = Ctx(tmp_path)
    ctx.records = []
    ctx.gh.run = blip
    with pytest.raises(cli.Stop):
        cli.stage_build(ctx)
    first = next(r[key] for r in ctx.records if key in r)
    assert first == {"repo": cli.BIN, "id": 777}                 # saved before the wait
    assert judged == [{"repo": cli.BIN, "id": 777, "workflow": 9, "attempt": 1,
                       "sha": "c" * 40}]                         # saved before it is judged
    cli._auto_freeze(ctx, 5, ctx.att)
    assert ctx.att.regression == ["meshtastic"]


def test_the_build_stage_run_twice_dispatches_one_build(tmp_path, monkeypatch):
    """A re-run of the build job on the same record waits on the build it recorded; a second
    dispatch would start a second writer of the same stack that recovery cannot tell apart."""
    from bot import cli
    from tests.test_autofreeze import BUILD_POLICY, _BuildCtx

    monkeypatch.setenv("BINARY_STACK", "meshtastic")
    monkeypatch.setattr(cli, "MANIFEST", "m.toml")
    monkeypatch.setattr(cli.up, "load_policy", lambda p: BUILD_POLICY)
    monkeypatch.setattr(cli, "git", lambda *a, **k: "")
    ctx = _BuildCtx(tmp_path)
    waited, wait = [], ctx.gh.wait

    def counted(repo, run_id, bound):
        waited.append(run_id)
        return wait(repo, run_id, bound)

    ctx.gh.wait = counted
    for _ in range(2):
        with pytest.raises(cli.Stop, match="did not succeed"):
            cli.stage_build(ctx)
    assert len(ctx.gh.dispatched) == 1
    assert waited == [777, 777]
    assert ctx.att.runs["binary:meshtastic"]["id"] == 777 and ctx.att.dispatched == ["meshtastic"]


def test_a_record_built_from_a_full_history_index_stays_small(tmp_path, monkeypatch):
    """A full index-v3 fixture produces an attempt body below 10,000 characters."""
    import json

    from bot import cli
    from tests.test_autofreeze import BUILD_POLICY, _BuildCtx

    def v3(stack, n):
        sha = f"{n:064x}"
        return {"filename": f"{stack}-{sha}.tar.zst", "sha256": sha, "size": 41_000_000 + n,
                "url": f"https://example.invalid/releases/download/binaries/{stack}-{sha}.tar.zst",
                "built_from": f"{n:040x}", "components": {stack: f"{n:040x}",
                                                          f"{stack}-qemu": f"{n + 1:040x}"},
                "lhpc_commit": f"{n + 2:040x}", "builder_commit": f"{n + 3:040x}",
                "target": "aarch64-trixie", "os": "trixie",
                "container_digest": "debian@sha256:" + f"{n:064x}",
                "runtime_deps": [f"lib{stack}-dep{i}" for i in range(12)],
                "smoke": {"mode": "mandatory", "result": "passed"}, "extract_to": "runtime-root",
                "inputs": {stack: f"{n + 4:064x}"}, "published_at": "2026-11-10T03:51:59Z"}
    index = {"schema": 3, "stacks": {s: [v3(s, 10 * i + k) for k in range(6)]
                                     for i, s in enumerate(("meshtastic", "meshcom", "daemon"))}}
    assert len(json.dumps(index, indent=2)) > 25_000  # about the size of a full index-v3 history
    monkeypatch.setenv("BINARY_STACK", "meshtastic")
    monkeypatch.setattr(cli, "MANIFEST", "m.toml")
    monkeypatch.setattr(cli.up, "load_policy", lambda p: BUILD_POLICY)
    monkeypatch.setattr(cli, "git", lambda *a, **k: "")
    ctx = _BuildCtx(tmp_path)
    ctx.att.binary_index = "index-v3.json"
    ctx.gh.release_asset = lambda repo, tag, name: json.dumps(index).encode()
    with pytest.raises(cli.Stop):
        cli.stage_build(ctx)
    assert len(ctx.att.to_body()) < 10_000


# ---- every target a stack has: one build per target, judged per target ----
TARGETS = ("aarch64-trixie", "amd64-trixie", "amd64-resolute")
OUR_RELEASES = ("makrohard/lhpc-binaries binaries", "makrohard/lhpc-binaries binaries-2")
FOREIGN_RELEASES = ("makrohard/lhpc-binaries binaries-3", "someone/lhpc-binaries binaries-2")


def _target_entry(stack, target, n, own_run=None, release="makrohard/lhpc-binaries binaries"):
    """An index-v3 entry of `stack` for `target`, as the publisher writes it; `own_run` makes it
    the build of that run (its fragment is `_target_frag`), `release` is where its package is."""
    entry = {k: v for k, v in _target_frag(stack, target, n).items() if k != "stack"}
    repo, tag = release.split()
    entry["url"] = f"https://github.com/{repo}/releases/download/{tag}/{entry['filename']}"
    return dict(entry, inputs={stack: f"{n:064x}"}, published_at="2026-12-05T08:00:00Z",
                build_run=f"{own_run}.1" if own_run else f"{n}.1")


def _target_frag(stack, target, n):
    sha = f"{n:064x}"
    return {"stack": stack, "filename": f"{stack}-{sha}.tar.zst", "sha256": sha,
            "lhpc_commit": CAND, "components": {stack: f"{n:040x}"}, "target": target}


class _TargetsCtx:
    """`stage_build` on index-v3 with a stack built for several targets. The build of the n-th
    dispatched target is run 700 + n; `red` holds the run ids whose build fails, `unclaimed` the
    run ids whose fragment cannot be read. Each run leaves `waiting-<run id>.json` in the release;
    `files` replaces the content of a run's file (None: there is no such file). `index` is the
    public list. `log` is what happened, in order."""

    attempt_id = ""
    run_id = "500"
    run_url = "https://example.invalid/run/500"

    def __init__(self, stack, index, red=(), unclaimed=(), timeouts=(), regress=(),
                 open_issue="", files=None):
        self.gh = self.bot_gh = self
        self.files = files or {}
        self.stack, self.index, self.red, self.unclaimed = stack, index, set(red), set(unclaimed)
        # `regress`: red runs GitHub returns with the builder commit that was recorded.
        self.timeouts, self.regress, self.open_issue = set(timeouts), set(regress), open_issue
        self.log, self.summaries, self.frags = [], [], {}
        self.opened, self.closed, self.saved_notes = [], [], []
        self.att = Attempt(run_id="500", state="prepared", version="0.3.7", base_sha="b" * 40,
                           candidate_sha=CAND, branch="pins/0.3.7-500",
                           binary_index="index-v3.json")

    # --- Ctx
    def find_attempt(self, wanted=""):
        return 5, self.att

    def save_attempt(self, number, att):
        self.log.append(("save", list(att.dispatched), sorted(att.runs)))
        self.saved_notes.append(len(att.notes))
        self.stored = Attempt.from_body(att.to_body())       # what the prove stage, another job, reads

    def record_run(self, repo, run_id):
        return {"repo": repo, "id": int(run_id), "workflow": 9, "attempt": 1, "sha": CAND}

    def summary(self, text):
        self.summaries.append(text)

    # --- Gh
    def release_asset(self, repo, tag, name):
        import json
        import re
        run = re.fullmatch(r"waiting-(\d+)\.json", name)
        if not run:
            assert name == self.att.binary_index
            return json.dumps(self.index).encode()
        run_id = int(run[1])
        stack, target = self.frags[run_id]
        entries = self.files.get(run_id, [_target_entry(stack, target, run_id, own_run=run_id)])
        if entries is None:
            raise GitHubError(f"{repo} release {tag} has no asset {name!r}")
        return json.dumps({"schema": 3, "stacks": {stack: entries}}).encode()

    def dispatch(self, repo, workflow, ref, inputs=None):
        run_id = 700 + sum(1 for e in self.log if e[0] == "dispatch")
        target = inputs.get("target")     # no target = the builder's default, the Pi's
        self.log.append(("dispatch", inputs["stack"], target))
        self.frags[run_id] = (inputs["stack"], target or "aarch64-trixie")
        return run_id

    def wait(self, repo, run_id, bound):
        self.log.append(("wait", int(run_id), bound))
        if int(run_id) in self.timeouts:
            return {"timed_out": True, "html_url": f"https://example.invalid/build/{run_id}"}
        return {"conclusion": "failure" if int(run_id) in self.red else "success",
                "workflow_id": 9, "run_attempt": 1,
                "head_sha": CAND if int(run_id) in self.regress else "d" * 40,
                "html_url": f"https://example.invalid/build/{run_id}"}

    def artifact_member(self, repo, run_id, name, suffix, attempt=1):
        import json
        if suffix != ".frag.json" or int(run_id) in self.unclaimed:
            return b""
        stack, target = self.frags[int(run_id)]
        assert name == f"out-{stack}-{run_id}", "the artifact is named after the STACK"
        return json.dumps(_target_frag(stack, target, int(run_id))).encode()

    def failing_jobs(self, repo, run_id, attempt, lines=20):
        return [("build", f"https://example.invalid/job/{run_id}", "E   compile failed")]

    def open_issues(self, repo, label):
        return ([{"number": 9, "title": f"degraded binary: {self.open_issue}"}]
                if self.open_issue and label == "degraded" else [])

    def create_issue(self, repo, title, body, labels):
        self.opened.append(title)
        return {"number": 10}

    def comments(self, repo, number):
        return []

    def comment(self, repo, number, body):
        pass

    def update_issue(self, repo, number, **fields):
        if fields.get("state") == "closed":
            self.closed.append(number)


def _meshcom_index():
    """The public list: meshcom on three targets, its NEWEST entry a PC one (as daemon's is in
    the live index). No build of this attempt is in it."""
    history = [_target_entry("meshcom", t, 100 + i) for i, t in enumerate(reversed(TARGETS))]
    return {"schema": 3, "stacks": {"meshcom": history,
                                    "meshtastic": [_target_entry("meshtastic", TARGETS[0], 50)]}}


def _build(monkeypatch, ctx, stack):
    from bot import cli
    monkeypatch.setenv("BINARY_STACK", stack)
    return cli.stage_build(ctx)


def test_the_record_fits_an_issue_beside_the_largest_index_a_box_reads(monkeypatch):
    """The record names every entry of the index, and the index only grows. A box reads an index
    of at most 1 MiB, some 650 entries; an issue body holds 65,536 characters, of which this
    attempt's own builds and runs may need 20,000."""
    index = _meshcom_index()
    index["stacks"]["daemon"] = [_target_entry("daemon", TARGETS[0], n) for n in range(1000, 1650)]
    ctx = _TargetsCtx("meshcom", index)
    assert _build(monkeypatch, ctx, "meshcom") == 0
    assert len(ctx.att.index_snapshot["stacks"]["daemon"]) == 650
    assert len(ctx.att.to_body()) < 45_536


def test_a_stack_is_built_for_every_target_it_has_each_recorded_before_the_next(monkeypatch):
    """meshcom has Pi and two PC targets: three builds, each with its target, each written down
    (unit, then its run) before the next is started, and all started before any is waited for.
    The Pi's unit keeps the bare stack name."""
    ctx = _TargetsCtx("meshcom", _meshcom_index())
    assert _build(monkeypatch, ctx, "meshcom") == 0
    units = ["meshcom", "meshcom@amd64-resolute", "meshcom@amd64-trixie"]
    assert ctx.att.dispatched == units
    assert sorted(ctx.att.published) == units
    assert ctx.att.waiting == units            # judged by their files: the public list has none
    assert ctx.stored.waiting == units
    assert ctx.log[:3] == [("save", units[:1], []), ("dispatch", "meshcom", "aarch64-trixie"),
                           ("save", units[:1], ["binary:meshcom"])]
    for unit, target in zip(units, ("aarch64-trixie", "amd64-resolute", "amd64-trixie"), strict=True):
        at = ctx.log.index(("dispatch", "meshcom", target))
        assert unit in ctx.log[at - 1][1], "the unit is saved before its dispatch"
        assert f"binary:{unit}" in ctx.log[at + 1][2], "its run is saved before the next step"
    first_wait = next(i for i, e in enumerate(ctx.log) if e[0] == "wait")
    assert all(e[0] != "dispatch" for e in ctx.log[first_wait:])


def test_a_stack_with_only_a_pi_entry_is_built_once_as_before(monkeypatch):
    """meshtastic has no PC entry yet: one build, recorded under the stack name, as on the
    index.json path."""
    ctx = _TargetsCtx("meshtastic", _meshcom_index())
    assert _build(monkeypatch, ctx, "meshtastic") == 0
    assert [e for e in ctx.log if e[0] == "dispatch"] == [("dispatch", "meshtastic",
                                                           "aarch64-trixie")]
    assert ctx.att.dispatched == ["meshtastic"] and list(ctx.att.runs) == ["binary:meshtastic"]


def test_the_targets_of_a_stack_share_one_bound_from_the_first_dispatch(monkeypatch):
    """Built side by side, they are waited for against ONE deadline that starts before the first
    dispatch: the time the dispatches and their records take is already spent, each wait gets
    what is left, so the job's ceiling holds however many targets a stack has."""
    from bot import cli
    now = [0.0]
    monkeypatch.setattr(cli.time, "monotonic", lambda: now[0])

    class Ctx(_TargetsCtx):
        def save_attempt(self, number, att):
            now[0] += 10.0
            return super().save_attempt(number, att)

        def dispatch(self, repo, workflow, ref, inputs=None):
            now[0] += 100.0
            return super().dispatch(repo, workflow, ref, inputs)

        def wait(self, repo, run_id, bound):
            got = super().wait(repo, run_id, bound)
            now[0] += 3000.0
            return got

    ctx = Ctx("meshcom", _meshcom_index())
    _build(monkeypatch, ctx, "meshcom")
    spent = 3 * 100.0 + 6 * 10.0            # three dispatches, each unit and run saved
    bound = cli.BOUNDS["binary"] - spent
    waits = [e[2] for e in ctx.log if e[0] == "wait"]
    assert waits[0] == bound
    assert waits[1:] == [bound - 3000 - 10, bound - 6000 - 20]   # one claim saved per wait


def test_every_target_is_claimed_before_a_red_one_stops_the_stage(monkeypatch):
    """The Pi's build is red. The PC builds of the same stack finished and published: they are
    written into the record before the stop, so recovery knows them as this attempt's."""
    from bot import cli
    ctx = _TargetsCtx("meshcom", _meshcom_index(), red={700}, unclaimed={700})
    with pytest.raises(cli.Stop, match="meshcom binary build did not succeed"):
        _build(monkeypatch, ctx, "meshcom")
    assert sorted(ctx.att.published) == ["meshcom@amd64-resolute", "meshcom@amd64-trixie"]


def test_a_red_pc_build_is_flagged_and_never_stops_the_release(monkeypatch):
    """The amd64-resolute build (run 701) is red, although it is the recorded execution: the
    Pi's build is published, the stage goes on, the PC target is noted and flagged, and no pin is
    held for it."""
    ctx = _TargetsCtx("meshcom", _meshcom_index(), red={701}, unclaimed={701}, regress={701})
    assert _build(monkeypatch, ctx, "meshcom") == 0
    assert ctx.att.regression == []
    assert "meshcom@amd64-resolute binary not published" in "\n".join(ctx.att.notes)
    assert ctx.saved_notes[-1] == len(ctx.att.notes) == 1      # the note is in the record
    assert ctx.opened == ["degraded binary: meshcom@amd64-resolute"]
    assert sorted(ctx.att.published) == ["meshcom", "meshcom@amd64-trixie"]


def test_a_pc_build_that_is_red_after_its_fragment_never_waits_for_the_move(monkeypatch):
    """Its fragment is this attempt's (recovery needs it), but its publish step may never have run:
    its run id would make the whole move stop on a file that is not there."""
    ctx = _TargetsCtx("meshcom", _meshcom_index(), red={701})
    assert _build(monkeypatch, ctx, "meshcom") == 0
    assert "meshcom@amd64-resolute" in ctx.att.published
    assert ctx.att.waiting == ["meshcom", "meshcom@amd64-trixie"]


@pytest.mark.parametrize("entries, said", [
    (None, "waiting-700.json"),
    ([], "waiting-700.json does not hold"),
    ([_target_entry("meshcom", "aarch64-trixie", 699, own_run=699)], "waiting-700.json does not hold"),
    *(([_target_entry("meshcom", "aarch64-trixie", 700, own_run=700, release=foreign)],
       "waiting-700.json does not hold") for foreign in FOREIGN_RELEASES),
])
def test_a_green_pi_build_without_its_own_waiting_entry_stops_the_release(monkeypatch, entries, said):
    from bot import cli
    ctx = _TargetsCtx("meshcom", _meshcom_index(), files={700: entries})
    with pytest.raises(cli.Stop, match=said):
        _build(monkeypatch, ctx, "meshcom")
    assert ctx.att.waiting == []


@pytest.mark.parametrize("release", OUR_RELEASES)
def test_a_waiting_build_is_ours_in_either_package_release(monkeypatch, release):
    """The publisher decides which release a package goes to; the build's fragment names none."""
    own = _target_entry("meshcom", TARGETS[0], 700, own_run=700, release=release)
    ctx = _TargetsCtx("meshcom", {"schema": 3, "stacks": {}}, files={700: [own]})
    assert _build(monkeypatch, ctx, "meshcom") == 0
    assert ctx.att.waiting == ["meshcom"]


@pytest.mark.parametrize("release", [*OUR_RELEASES, *FOREIGN_RELEASES, None])
def test_a_build_for_index_json_is_judged_by_the_public_list_and_never_waits(monkeypatch, release):
    """The older controllers' index has no waiting files: its build is public at once. It is ours
    in either package release and nowhere else."""
    from bot import cli
    ctx = _TargetsCtx("meshcom", {"schema": 2, "stacks": {}}, files={700: None})
    ctx.att.binary_index = "index.json"
    if release:
        entry = _target_entry("meshcom", TARGETS[0], 700, release=release)
        ctx.index["stacks"]["meshcom"] = {k: v for k, v in entry.items() if k not in (
            "inputs", "published_at", "build_run")}
    if release in OUR_RELEASES:
        assert _build(monkeypatch, ctx, "meshcom") == 0
    else:
        with pytest.raises(cli.Stop, match="not the live one"):
            _build(monkeypatch, ctx, "meshcom")
    assert ctx.att.waiting == []


def test_a_pc_build_that_misses_the_shared_deadline_is_flagged_and_stays_recorded(monkeypatch):
    """It may still publish later, so recovery must still know its run."""
    ctx = _TargetsCtx("meshcom", _meshcom_index(), timeouts={702}, unclaimed={702})
    assert _build(monkeypatch, ctx, "meshcom") == 0
    assert ctx.opened == ["degraded binary: meshcom@amd64-trixie"]
    assert "meshcom@amd64-trixie" in ctx.att.dispatched
    assert "binary:meshcom@amd64-trixie" in ctx.att.runs


def test_a_pc_target_built_again_keeps_its_issue_until_it_is_public(monkeypatch):
    ctx = _TargetsCtx("meshcom", _meshcom_index(), open_issue="meshcom@amd64-trixie")
    assert _build(monkeypatch, ctx, "meshcom") == 0
    assert ctx.closed == [] and ctx.opened == []


def test_a_pc_build_that_fails_when_it_is_judged_again_no_longer_waits(monkeypatch):
    """A re-run of the job judges the recorded build again; only one that is good now goes to the lab and the move."""
    ctx = _TargetsCtx("meshcom", _meshcom_index())
    assert _build(monkeypatch, ctx, "meshcom") == 0
    waiting = list(ctx.att.waiting)
    ctx.files[ctx.att.runs["binary:meshcom@amd64-trixie"]["id"]] = None
    assert _build(monkeypatch, ctx, "meshcom") == 0
    assert "meshcom@amd64-trixie" in waiting
    assert ctx.att.waiting == [u for u in waiting if u != "meshcom@amd64-trixie"]


def test_a_red_pi_build_still_stops_and_names_its_stack(monkeypatch):
    from bot import cli
    ctx = _TargetsCtx("meshcom", _meshcom_index(), red={700}, unclaimed={700}, regress={700})
    with pytest.raises(cli.Stop, match="meshcom binary build did not succeed"):
        _build(monkeypatch, ctx, "meshcom")
    assert ctx.att.regression == ["meshcom"]


def test_an_index_entry_naming_no_target_stops_the_build_before_any_dispatch(monkeypatch):
    """Every published entry names its target. One that does not cannot be placed in a target's
    history, and filing it under the Pi's would judge the Pi build against a stranger: the stage
    refuses before it starts any writer."""
    from bot.attempt import Unreadable
    index = _meshcom_index()
    del index["stacks"]["meshcom"][0]["target"]
    ctx = _TargetsCtx("meshcom", index)
    with pytest.raises(Unreadable, match="names no target"):
        _build(monkeypatch, ctx, "meshcom")
    assert not [e for e in ctx.log if e[0] == "dispatch"]


# ---- the plan selects the oldest blocking attempt for recovery ----

def test_a_plan_blocked_by_open_attempts_names_the_oldest_before_it_stops(tmp_path, monkeypatch):
    """The recover job of the same run takes the id the plan wrote; it must be written BEFORE the
    Stop (a job's outputs are what its steps wrote), and it must be the oldest attempt."""
    from bot import cli
    from tests.test_pins_check import _plan_ctx
    _, ctx = _plan_ctx(tmp_path, monkeypatch)
    newer = Attempt(run_id="300", state="mutated", version="0.12.11")
    older = Attempt(run_id="200", state="mutated", version="0.12.11")
    ctx.open_attempts = lambda: [(9, newer), (5, older)]
    with pytest.raises(cli.Stop, match="an earlier attempt is unresolved"):
        cli.stage_plan(ctx)
    assert ctx.outs == [{"blocking": "200"}]


def test_the_recover_job_takes_the_blocking_attempt_when_none_was_given():
    import re
    from pathlib import Path
    text = (Path(__file__).resolve().parents[1] / ".github" / "workflows"
            / "release.yml").read_text()
    jobs = dict(re.findall(r"^  ([a-z][a-z-]*):\n(.*?)(?=^  [a-z][a-z-]*:\n|\Z)", text,
                           re.S | re.M))
    out = re.escape("blocking: ${{ steps.plan.outputs.blocking }}")
    env = re.escape("ATTEMPT_RUN_ID: ${{ inputs.attempt || needs.plan.outputs.blocking }}")
    run = re.escape('- run: python -m bot.cli recover --attempt "${ATTEMPT_RUN_ID}"')
    assert re.search(rf"(?m)^      {out}", jobs["plan"])
    recover = jobs["recover"]
    assert re.search(r"(?m)^    needs: \[plan\b", recover)
    assert re.search(rf"(?m)^      {env}$", recover)
    assert re.search(rf"(?m)^      {run}$", recover)
