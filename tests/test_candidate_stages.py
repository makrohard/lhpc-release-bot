"""The two stages that write the release's commits, driven end to end against a local origin.

`stage_plan` must push the candidate as the moves, then the changelog section alone (LHPC's house rules
cap a commit at two changelog bullets unless it changes CHANGELOG.md alone inside its top section), and
`stage_integrate` must bring all of it back to a `dev` that moved on, its version merge read against the
attempt's base. The upstream scan, LHPC's pin contract and its Python checks are stubbed: they decide
whether a candidate exists, not how its commits are shaped. Real git, a real bare origin."""
from __future__ import annotations

import functools
import hashlib
import http.client
import io
import json
import os
import re
import subprocess
import urllib.error
from pathlib import Path

import pytest

from bot import cli
from bot.attempt import Attempt
from bot.upstream import Finding
from tests.conftest import run_pins_job


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          check=True).stdout.strip()


def write(repo: Path, name: str, text: str):
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(text)


def pyproject(version: str, dep: str) -> str:
    return f'[project]\nname = "lhpc"\nversion = "{version}"\ndependencies = ["{dep}"]\n'


MOVES = [Finding(key=f"src/{n}", track="tip", status="move", current="a" * 40, candidate="b" * 40,
                 tag="1.0", consumers=(n,)) for n in ("reticulum", "lxmf", "nomadnet")]


@pytest.fixture
def origin(tmp_path):
    """A bare LHPC origin: main = dev = 0.3.6."""
    seed = tmp_path / "seed"
    seed.mkdir()
    git("init", "-q", "-b", "main", ".", cwd=seed)
    git("config", "user.email", "t@example.invalid", cwd=seed)
    git("config", "user.name", "t", cwd=seed)
    write(seed, "pyproject.toml", pyproject("0.3.6", "example>=1"))
    write(seed, "lhpc/version.py", '__version__ = "0.3.6"\n')
    write(seed, cli.MANIFEST, 'pin_commit = "a"\n')
    write(seed, "CHANGELOG.md", "# Changelog\n\n## 0.3.6\n\n- the released one\n")
    write(seed, "tools/manifest_pin.py", "")
    git("add", "-A", cwd=seed)
    git("commit", "-q", "-m", "0.3.6", cwd=seed)
    git("branch", "dev", cwd=seed)
    bare = tmp_path / "origin.git"
    git("clone", "-q", "--bare", str(seed), str(bare), cwd=tmp_path)
    return bare


class _Ctx:
    token, retry_of, retry_incident, run_id, attempt_id = "t" * 20, "", [], "5000", "5000"
    round = 0

    def __init__(self, origin: Path, work: Path, mode="full", att=None):
        self.origin, self.work, self.mode, self.version = origin, work, mode, ""
        self.gh = self.bot_gh = self
        self.att, self.prs, self.dispatched, self.summaries = att, [], [], []
        self.bodies = []

    # Ctx
    def clone(self, repo, ref="", token=""):
        dest = self.work / repo.split("/")[-1]
        if not dest.exists():
            git("clone", "-q", str(self.origin), str(dest), cwd=self.work)
            git("checkout", "-q", ref or "main", cwd=dest)
            git("config", "user.name", "bot", cwd=dest)
            git("config", "user.email", "bot@example.invalid", cwd=dest)
        return dest

    def open_attempts(self):
        return []

    def find_attempt(self, run_id=""):
        return 7, self.att

    def save_attempt(self, number, att):
        self.att = att
        return number or 7

    def record_run(self, repo, run_id):
        return {"repo": repo, "id": run_id, "attempt": 1}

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

    def ref(self, repo, ref):
        return git("rev-parse", ref.replace("heads/", "refs/heads/"), cwd=self.origin)

    def is_ancestor(self, repo, ancestor, descendant):
        return subprocess.run(["git", "merge-base", "--is-ancestor", ancestor, descendant],
                              cwd=self.origin).returncode == 0

    def dispatch(self, repo, workflow, ref, inputs=None):
        self.dispatched.append((workflow, ref))
        return 9000 + len(self.dispatched)

    def pull_request(self, repo, head, base, title, body):
        self.prs.append((head, base))
        self.bodies.append(body)
        return {"number": 41}


def _stub_plan(monkeypatch, found):
    """The stubs that stand for the upstream scan (it finds `found`) and LHPC's checks."""
    def edit(text, moved, web):
        return text.replace('"a"', '"b"')
    monkeypatch.setattr(cli, "_findings", lambda *a, **k: (found, None))
    monkeypatch.setattr(cli, "tag_problems", lambda *a, **k: [])
    monkeypatch.setattr(cli, "_degraded", lambda *a, **k: None)
    monkeypatch.setattr(cli, "edit_manifest", edit)
    monkeypatch.setattr(cli.mf, "pinned_sources", lambda text: [])
    monkeypatch.setattr(cli.mf, "binary_index", lambda text: "index-v3.json")
    monkeypatch.setattr(cli.pins, "check_lock", lambda *a, **k: "lock ok")
    monkeypatch.setattr(cli.pins, "check_constraints", lambda *a, **k: "constraints ok")
    monkeypatch.setattr(cli, "binary_rebuilds", lambda *a, **k: [])


@pytest.fixture
def planned(origin, tmp_path, monkeypatch):
    """stage_plan run for 0.3.7 with three moves."""
    _stub_plan(monkeypatch, MOVES)
    work = tmp_path / "plan"
    work.mkdir()
    ctx = _Ctx(origin, work)
    run_pins_job(ctx, monkeypatch)
    assert cli.stage_plan(ctx) == 0
    return ctx


def test_stage_plan_pushes_the_moves_then_the_changelog_section_alone(planned, origin):
    att = planned.att
    base, cand = att.base_sha, att.candidate_sha
    assert git("rev-parse", f"refs/heads/{att.branch}", cwd=origin) == cand
    assert git("rev-list", "--count", f"{base}..{cand}", cwd=origin) == "2"
    assert "CHANGELOG.md" not in git("diff", "--name-only", base, f"{cand}^", cwd=origin).split()
    assert git("diff", "--name-only", f"{cand}^", cand, cwd=origin).split() == ["CHANGELOG.md"]
    top = git("show", f"{cand}:CHANGELOG.md", cwd=origin).split("## ")[1]
    assert top.startswith("0.3.7") and top.count("\n- ") == len(MOVES)
    assert [ref for _, ref in planned.dispatched] == [att.branch]      # LHPC CI, on the candidate


def _retry_run(origin, tmp_path, monkeypatch, found):
    """A retry's plan (the second after parent 100, incident 42) over `found`, with the incident's
    comments recorded on the ctx."""
    _stub_plan(monkeypatch, found)
    work = tmp_path / "plan"
    work.mkdir()
    ctx = _Ctx(origin, work)
    ctx.retry_of, ctx.retry_incident, ctx.round, ctx.said, ctx.run_url = "100", [42], 2, [], "u"
    ctx.comment = lambda repo, number, body: ctx.said.append((number, body))
    ctx.comments = lambda repo, number: [{"body": b, "user": {"login": "github-actions[bot]"}}
                                         for n, b in ctx.said if n == number]
    run_pins_job(ctx, monkeypatch)
    return ctx


HELD = [Finding(key="src/held", track="tip", status="frozen", current="a" * 40)]


@pytest.mark.parametrize("verdict", ["passed", "failed", "unproven"])
def test_a_retry_that_proved_its_held_baseline_tells_the_incident(origin, tmp_path, monkeypatch,
                                                                  verdict):
    """Nothing else moved, so the retry proves the held baseline only, on the ref it was sent for.
    A pass must say so on the incident; anything else says it through the stop report, not here."""
    git("branch", "rehearsal/x", "main", cwd=origin)
    monkeypatch.setenv("LHPC_REF", "rehearsal/x")
    ctx = _retry_run(origin, tmp_path, monkeypatch, HELD)
    # Stand in for the baseline proof run; this test checks its ref and what the incident is told.
    proved = []
    monkeypatch.setattr(cli, "_verify_baseline",
                        lambda c, frozen, ref: proved.append(ref) or verdict)
    if verdict == "passed":
        assert cli.stage_plan(ctx) == 0
    else:
        with pytest.raises(cli.Stop):
            cli.stage_plan(ctx)
    assert proved == ["rehearsal/x"]
    said = [b for n, b in ctx.said if n == 42 and b.startswith("Retry 5000:")]
    assert "proving the held baseline only" in said[0]
    if verdict == "passed":
        assert len(said) == 2 and "passed" in said[-1]
    else:
        assert len(said) == 1


def test_a_planned_retry_remembers_the_incident_it_answers_for(origin, tmp_path, monkeypatch):
    """A hand-run `finish` later carries no retry inputs and the parent is closed by then: the
    record the plan writes must name the incident by itself, and the round its recovery counts."""
    ctx = _retry_run(origin, tmp_path, monkeypatch, MOVES)
    assert cli.stage_plan(ctx) == 0
    record = Attempt.from_body(ctx.att.to_body())
    assert record.round == 2
    told = []

    class Bare:                                 # a run with no retry inputs
        retry_of, retry_incident, run_id = "", [], "900"
        bot_gh = type("Gh", (), {"comment": lambda s, repo, n, body: told.append((n, body))})()
    cli.report_retry_outcome(Bare(), "released", record)
    assert told == [(42, "Retry 5000: released")]


def test_the_plan_records_which_expired_holds_a_green_release_proves(origin, tmp_path, monkeypatch):
    """Those whose input moves or is really at its pin. One kept back was not tried, one still held
    was not either, and one without a hold has nothing to thaw."""
    found = [*MOVES, *(Finding(key=f"src/{status}", track="tip", status=status, current="a" * 40)
                       for status in ("at-pin", "skipped", "frozen", "manual"))]
    policy = {"source": {f.key: {"track": "tip", "freeze": "x", "held_until": "2026-12-21"}
                         for f in found if f is not MOVES[1]}, "extra": {}}
    policy["source"]["src/frozen"]["held_until"] = "2026-12-28"
    monkeypatch.setattr(cli.up, "today", lambda: "2026-12-21")
    monkeypatch.setattr(cli.up, "load_policy", lambda p: policy)
    ctx = _retry_run(origin, tmp_path, monkeypatch, found)
    assert cli.stage_plan(ctx) == 0
    moved = [f.key for f in MOVES if f is not MOVES[1]]
    assert Attempt.from_body(ctx.att.to_body()).thaw == sorted([*moved, "src/at-pin"])


def test_a_retry_whose_parent_is_still_open_stops_and_names_it_for_recovery(origin, tmp_path,
                                                                            monkeypatch):
    """The reply to its dispatch was lost, so the parent's recovery sends another retry; two would
    put the same candidate through twice."""
    ctx = _retry_run(origin, tmp_path, monkeypatch, MOVES)
    parent = Attempt(run_id="100", state="restored", frozen=["src/held"], incident=[42])
    outs = {}
    ctx.open_attempts, ctx.out = lambda: [(7, parent)], outs.update
    with pytest.raises(cli.Stop) as stop:
        cli.stage_plan(ctx)
    assert stop.value.code == "attempt-unresolved" and outs == {"blocking": "100"}
    assert git("for-each-ref", "refs/heads/pins/", cwd=origin) == ""


LOCK_OLD = f"""# LHPC's runtime dependencies (a header pip-compile does not write)
click==8.5.0 \\
    --hash=sha256:{"1" * 64}
cryptography==50.0.2 \\
    --hash=sha256:{"2" * 64}
"""
LOCK_NEW = LOCK_OLD.split("\n", 1)[1].replace("click==8.5.0", "click==8.5.1")


def test_the_plan_writes_the_refreshed_lock_under_its_header(origin, tmp_path, monkeypatch):
    """The real `_findings` under `stage_plan` (dry run), faked only below it: LHPC's libraries
    move like any input, the lock is written under its header, the bullet names the move, and a
    newer major reaches the run summary only."""
    side = tmp_path / "side"
    git("clone", "-q", str(origin), str(side), cwd=tmp_path)
    git("config", "user.email", "t@example.invalid", cwd=side)
    git("config", "user.name", "t", cwd=side)
    write(side, "requirements.txt", LOCK_OLD)
    git("add", "-A", cwd=side)
    git("commit", "-q", "-m", "the lock", cwd=side)
    git("push", "-q", "origin", "HEAD:main", "HEAD:dev", cwd=side)

    def pip(argv, cwd=None, timeout=900):            # the interpreter probe and the pip calls
        if argv[1:2] == ["-c"]:
            return subprocess.CompletedProcess(argv, 0, "/usr/bin/python3.13\n3.13.5 (main)\n", "")
        if "compile" in argv:
            Path(argv[argv.index("--output-file") + 1]).write_text(LOCK_NEW)
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(cli.pins, "run", pip)
    monkeypatch.setattr(cli.up.Remote, "latest_pypi",
                        staticmethod(lambda package: {"cryptography": "51.0.1"}.get(package, "")))
    monkeypatch.setattr(cli.up, "load_policy", lambda path: {
        "source": {}, "extra": {"lhpc-libraries": dict(LIB_RULE)}})
    monkeypatch.setattr(cli.mf, "pinned_sources", lambda text: [])
    for name, value in (("graywolf_version", ""), ("meshtastic_web", ("", "")),
                        ("meshtastic_cli", "")):
        monkeypatch.setattr(cli.mf, name, lambda text, v=value: v)
    monkeypatch.setattr(cli, "tag_problems", lambda *a, **k: [])
    monkeypatch.setattr(cli, "_degraded", lambda *a, **k: None)
    monkeypatch.setattr(cli, "edit_manifest", lambda text, moved, web: text)
    monkeypatch.setattr(cli.mf, "binary_index", lambda text: "index-v3.json")
    monkeypatch.setattr(cli.pins, "check_lock", lambda *a, **k: "lock ok")
    monkeypatch.setattr(cli.pins, "check_constraints", lambda *a, **k: "constraints ok")
    monkeypatch.setattr(cli, "binary_rebuilds", lambda *a, **k: [])
    work = tmp_path / "plan"
    work.mkdir()
    ctx = _Ctx(origin, work, mode="dry-run")
    run_pins_job(ctx, monkeypatch)
    assert cli.stage_plan(ctx) == 0
    dry = [s for s in ctx.summaries if s.startswith("### Dry run")]
    assert dry, "nothing moved"
    assert (work / "loraham-pi-control" / "requirements.txt").read_text() == (
        LOCK_OLD.split("\n", 1)[0] + "\n" + LOCK_NEW)
    assert "+click==8.5.1" in dry[0] and "+- LHPC libraries: click 8.5.0 -> 8.5.1" in dry[0]
    assert "51.0.1" not in dry[0] and "binaries to rebuild: none" in ctx.summaries
    moved = next(s for s in ctx.summaries if "pin(s) to move" in s)
    assert "LHPC libraries, newer major not moved (a hand item): cryptography 51.0.1" in moved


def _dev_moves(origin, tmp_path, att, files):
    """dev moves on (one commit of `files`), then the release stands on main."""
    side = tmp_path / "side"
    git("clone", "-q", str(origin), str(side), cwd=tmp_path)
    git("config", "user.email", "t@example.invalid", cwd=side)
    git("config", "user.name", "t", cwd=side)
    git("checkout", "-q", "dev", cwd=side)
    for name, text in files.items():
        write(side, name, text)
    git("add", "-A", cwd=side)
    git("commit", "-q", "-m", "a dev commit", cwd=side)
    git("push", "-q", "origin", "dev", "--force", cwd=side)
    git("push", "-q", "origin", f"{att.candidate_sha}:refs/heads/main", "--force", cwd=side)


def _integrate(origin, tmp_path, att):
    work = tmp_path / "integrate"
    work.mkdir()
    ctx = _Ctx(origin, work, att=Attempt(**{**att.__dict__, "state": "released"}))
    assert cli.stage_integrate(ctx) == 0
    return ctx


def _section(text, version):
    lines = text.split("\n")
    start = lines.index(f"## {version}")
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    return "\n".join(lines[start:end]).strip()


DEV_LOGS = {   # merge_back's two inserting paths: before the first older heading, or after every heading
    "inserted-before-an-older-heading-dev-at-the-release": None,
    "inserted-before-an-older-heading-dev-opened-0.4.0":
        "# Changelog\n\n## 0.4.0\n\n- dev's next cycle\n\n## 0.3.6\n\n- the released one\n",
    "appended-after-every-heading": "# Changelog\n\n## 0.4.0\n\n- dev's next cycle\n",
}


@pytest.mark.parametrize("dev_log", list(DEV_LOGS.values()), ids=list(DEV_LOGS))
def test_the_merge_back_is_the_moves_then_the_released_section_alone(planned, origin, tmp_path, dev_log):
    """LHPC caps CHANGELOG bullets at two per commit and exempts a CHANGELOG-alone commit that copies the released
    section whole, wherever it sits: the merge-back PR is (1') everything but CHANGELOG, then (2') CHANGELOG alone,
    adding only the `## <v>` section, as the candidate has it. Red before: one commit with both."""
    att = planned.att
    _dev_moves(origin, tmp_path, att, {"notes.txt": "dev moved on\n", **({"CHANGELOG.md": dev_log} if dev_log else {})})
    _integrate(origin, tmp_path, att)
    head = git("rev-parse", f"refs/heads/integrate/{att.version}", cwd=origin)
    one, two = git("rev-list", "--reverse", f"refs/heads/dev..{head}", cwd=origin).split()
    assert "CHANGELOG.md" not in git("diff", "--name-only", f"{one}^", one, cwd=origin).split()
    assert git("diff", "--name-only", one, two, cwd=origin) == "CHANGELOG.md"
    diff = git("diff", "-U0", one, two, cwd=origin).split("\n")
    assert not [ln for ln in diff if ln.startswith("-") and not ln.startswith("---")]
    added = "\n".join(ln[1:] for ln in diff if ln.startswith("+") and not ln.startswith("+++")).strip()
    assert added == _section(git("show", f"{att.candidate_sha}:CHANGELOG.md", cwd=origin), att.version)
    assert git("log", "-1", "--format=%s", two, cwd=origin) == f"{att.version}: changelog (released from main)"


def test_a_dev_that_has_the_moves_and_a_newer_cycle_gets_the_released_section_alone(planned, origin, tmp_path):
    """Nothing but CHANGELOG differs (dev's scalars win for its newer cycle): no empty (1'), the branch is (2')
    alone and the pull request opens. Red before: `git commit` of the empty (1') raised, no pull request."""
    att = planned.att
    files = {name: git("show", f"{att.candidate_sha}:{name}", cwd=origin) + "\n"
             for name in git("diff", "--name-only", att.base_sha, att.candidate_sha, cwd=origin).split()
             if name != "CHANGELOG.md"}
    for name in files:
        if name.endswith(("pyproject.toml", "version.py")):
            files[name] = re.sub(r'(?i)(version\w* = )"[^"]+"', r'\1"0.4.0"', files[name], count=1)
    log = git("show", f"{att.base_sha}:CHANGELOG.md", cwd=origin)
    files["CHANGELOG.md"] = re.sub(r"^## ", "## 0.4.0\n\n- next\n\n## ", log, count=1, flags=re.M) + "\n"
    _dev_moves(origin, tmp_path, att, files)
    ctx = _integrate(origin, tmp_path, att)
    head = git("rev-parse", f"refs/heads/integrate/{att.version}", cwd=origin)
    assert git("rev-list", f"refs/heads/dev..{head}", cwd=origin).split() == [head]
    assert git("diff", "--name-only", f"{head}^", head, cwd=origin) == "CHANGELOG.md"
    assert ctx.prs == [(f"integrate/{att.version}", "dev")]


def test_a_dev_that_already_carries_the_whole_release_needs_no_pull_request(planned, origin, tmp_path):
    """dev has the moves, its own newer cycle's scalars and the released section: nothing is brought back, the stage
    says so and opens no pull request (GitHub refuses one without a commit). Red before: the empty branch went to
    `pull_request`."""
    att = planned.att
    files = {name: git("show", f"{att.candidate_sha}:{name}", cwd=origin) + "\n"
             for name in git("diff", "--name-only", att.base_sha, att.candidate_sha, cwd=origin).split()}
    for name in files:
        if name.endswith(("pyproject.toml", "version.py")):
            files[name] = re.sub(r'(?i)(version\w* = )"[^"]+"', r'\1"0.4.0"', files[name], count=1)
    files["CHANGELOG.md"] = re.sub(r"^## ", "## 0.4.0\n\n- next\n\n## ", files["CHANGELOG.md"], count=1, flags=re.M)
    _dev_moves(origin, tmp_path, att, files)
    ctx = _integrate(origin, tmp_path, att)
    assert ctx.prs == []
    assert ctx.att.integration == "already-on-dev" and ctx.att.state == "integrated"


def test_the_merge_back_pull_request_says_fast_forward_not_squash(planned, origin, tmp_path):
    att = planned.att
    _dev_moves(origin, tmp_path, att, {"notes.txt": "dev moved on\n"})
    ctx = _integrate(origin, tmp_path, att)
    assert "as a fast-forward" in ctx.bodies[0] and ":refs/heads/dev" in ctx.bodies[0]
    assert "Do not use GitHub's merge buttons" in ctx.bodies[0] and "Squash-merge" not in ctx.bodies[0]
    assert "squash and merge commit, not rebase" in ctx.bodies[0] and "linear history" in ctx.bodies[0]


def test_a_dev_that_has_the_released_section_gets_the_moves_alone(planned, origin, tmp_path):
    att = planned.att
    released = git("show", f"{att.candidate_sha}:CHANGELOG.md", cwd=origin)
    _dev_moves(origin, tmp_path, att, {"notes.txt": "dev moved on\n", "CHANGELOG.md": released})
    ctx = _integrate(origin, tmp_path, att)
    head = git("rev-parse", f"refs/heads/integrate/{att.version}", cwd=origin)
    assert len(git("rev-list", f"refs/heads/dev..{head}", cwd=origin).split()) == 1
    assert "unchanged" in ctx.bodies[0]


def test_stage_integrate_brings_the_whole_release_to_a_dev_that_moved_on(planned, origin, tmp_path):
    # dev moves on (an unrelated commit), then the release stands on main
    att = planned.att
    side = tmp_path / "side"
    git("clone", "-q", str(origin), str(side), cwd=tmp_path)
    git("config", "user.email", "t@example.invalid", cwd=side)
    git("config", "user.name", "t", cwd=side)
    git("checkout", "-q", "dev", cwd=side)
    write(side, "notes.txt", "dev moved on\n")
    git("add", "-A", cwd=side)
    git("commit", "-q", "-m", "an unrelated dev commit", cwd=side)
    git("push", "-q", "origin", "dev", "--force", cwd=side)
    git("push", "-q", "origin", f"{att.candidate_sha}:refs/heads/main", "--force", cwd=side)
    released = Attempt(**{**att.__dict__, "state": "released"})
    work = tmp_path / "integrate"
    work.mkdir()
    ctx = _Ctx(origin, work, att=released)
    assert cli.stage_integrate(ctx) == 0
    branch = f"integrate/{att.version}"
    head = git("rev-parse", f"refs/heads/{branch}", cwd=origin)
    assert ctx.prs == [(branch, "dev")]
    assert git("show", f"{head}:{cli.MANIFEST}", cwd=origin) == 'pin_commit = "b"'
    assert "## 0.3.7" in git("show", f"{head}:CHANGELOG.md", cwd=origin)
    assert git("show", f"{head}:pyproject.toml", cwd=origin) == pyproject("0.3.7", "example>=1").strip()
    assert git("show", f"{head}:notes.txt", cwd=origin) == "dev moved on"


def test_a_dev_that_conflicts_gets_the_candidate_itself_as_the_pull_request(planned, origin, tmp_path):
    # Not a version collision: dev changed the same manifest line. The bot resolves nothing else, so
    # the branch is the candidate (both commits) and a person sees the conflict on the PR.
    att = planned.att
    side = tmp_path / "side"
    git("clone", "-q", str(origin), str(side), cwd=tmp_path)
    git("config", "user.email", "t@example.invalid", cwd=side)
    git("config", "user.name", "t", cwd=side)
    git("checkout", "-q", "dev", cwd=side)
    write(side, cli.MANIFEST, 'pin_commit = "z"\n')
    git("add", "-A", cwd=side)
    git("commit", "-q", "-m", "dev moved the same pin", cwd=side)
    git("push", "-q", "origin", "dev", "--force", cwd=side)
    git("push", "-q", "origin", f"{att.candidate_sha}:refs/heads/main", "--force", cwd=side)
    work = tmp_path / "integrate"
    work.mkdir()
    ctx = _Ctx(origin, work, att=Attempt(**{**att.__dict__, "state": "released"}))
    assert cli.stage_integrate(ctx) == 0
    branch = f"integrate/{att.version}"
    assert ctx.prs == [(branch, "dev")]
    assert git("rev-parse", f"refs/heads/{branch}", cwd=origin) == att.candidate_sha
    assert ctx.att.integration == "pr:41"



# ---- the `pins` job and the plan that reads its output as untrusted ------------------------------

def _h(c: str) -> str:
    return "sha256:" + c * 64


COMMITTED = f"""# LHPC's runtime dependencies (a header pip-compile does not write)
click==8.5.0 \\
    --hash={_h("1")}
pycparser==3.11 \\
    --hash={_h("2")}
setuptools==84.0.0 \\
    --hash={_h("3")}
tomli==2.2.1 ; python_version < "3.11" \\
    --hash={_h("4")}
"""
# three moves, as pip-compile writes them (no header)
REFRESHED = (COMMITTED.split("\n", 1)[1].replace("click==8.5.0", "click==8.5.1")
             .replace("pycparser==3.11", "pycparser==3.12")
             .replace("setuptools==84.0.0", "setuptools==84.2.1"))
LIB_RULE = {"kind": "lhpc-lock", "track": "release"}


class _Reached(Exception):
    """Raised right after the check point: the plan got past the `pins` job's result."""


def _pins_plan(tmp_path, monkeypatch, *, rule=LIB_RULE, mode="full"):
    """test_pins_check's plan harness (main 0.12.10, `src/cli` moved) with LHPC's lock committed
    and LHPC's libraries going through the production freeze gate and `lock_of`."""
    from bot import pins_check as pc
    from tests.test_pins_check import SHA, _git, _plan_ctx, _PyPI
    lhpc, ctx = _plan_ctx(tmp_path, monkeypatch)
    (lhpc / "requirements.txt").write_text(COMMITTED)
    _git("add", "-A", cwd=lhpc)
    _git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "lock", cwd=lhpc)
    cli_move = Finding(key="src/cli", track="branch", status="move", current="a" * 40,
                       candidate=SHA, remote="https://example.invalid/cli.git")

    def findings(ctx_, text, policy, dev="", *, lhpc, lock_of):
        return [cli_move, cli._lock_finding("lhpc-libraries", rule, lhpc, _PyPI(), lock_of)], None
    monkeypatch.setattr(cli, "_findings", findings)
    monkeypatch.setattr(cli, "_lock_inputs", lambda policy: {"extra.lhpc-libraries"})
    monkeypatch.setattr(cli.mf, "binary_index", lambda text: (_ for _ in ()).throw(_Reached()))

    def never(*a, **k):
        raise AssertionError("the plan ran a pip or git check")
    monkeypatch.setattr(pc, "check_lock", never)
    monkeypatch.setattr(pc, "check_constraints", never)
    monkeypatch.setattr(pc, "run", never)
    monkeypatch.setattr(pc, "refresh_lock", never)
    ctx.mode = mode
    good = {"lhpc": cli.git("rev-parse", "HEAD", cwd=lhpc), "moved": {"src/cli": SHA},
            "kept": {}, "locks": {"lhpc-libraries": {"text": REFRESHED}}, "checked": True,
            "summary": ["requirements.txt is current."], "stop": None}
    return lhpc, ctx, good


def _plan(ctx, monkeypatch, out, result="success"):
    monkeypatch.setenv("PINS", out if isinstance(out, str) else json.dumps(out))
    monkeypatch.setenv("PINS_RESULT", result)
    try:
        return cli.stage_plan(ctx)
    except (cli.Stop, _Reached) as stop:
        return stop


def test_a_rehearsal_lock_check_names_the_ref_it_checked(origin, tmp_path, monkeypatch):
    """A rehearsal plans from `LHPC_REF`, so the lock the `pins` job checks is that ref's: a
    difference must name it, never `main`."""
    side = tmp_path / "side"
    git("clone", "-q", str(origin), str(side), cwd=tmp_path)
    git("config", "user.email", "t@example.invalid", cwd=side)
    git("config", "user.name", "t", cwd=side)
    write(side, "requirements.txt", LOCK_OLD)
    git("add", "-A", cwd=side)
    git("commit", "-q", "-m", "the lock", cwd=side)
    git("push", "-q", "origin", "HEAD:refs/heads/rehearsal/x", cwd=side)
    monkeypatch.setenv("LHPC_REF", "rehearsal/x")

    def pip(argv, cwd=None, timeout=900):            # the interpreter probe and the pip calls
        if argv[1:2] == ["-c"]:
            return subprocess.CompletedProcess(argv, 0, "/usr/bin/python3.13\n3.13.5 (main)\n", "")
        if "compile" in argv:
            Path(argv[argv.index("--output-file") + 1]).write_text(LOCK_NEW)
        return subprocess.CompletedProcess(argv, 0, "", "")
    real_check_lock = cli.pins.check_lock
    _stub_plan(monkeypatch, MOVES)
    monkeypatch.setattr(cli.pins, "check_lock",                  # the real check, faked pip
                        lambda lhpc, **kw: real_check_lock(lhpc, runner=pip, **kw))
    work = tmp_path / "plan"
    work.mkdir()
    stop = json.loads(run_pins_job(_Ctx(origin, work), monkeypatch))["stop"]
    assert stop, "the changed lock was not reported"
    assert "rehearsal/x" in stop["observed"] and "(rehearsal/x)" in stop["detail"]
    assert "on main" not in stop["observed"] and "(main)" not in stop["detail"]


def test_a_rehearsal_without_a_lock_is_reported_against_its_own_ref(origin, tmp_path, monkeypatch):
    """The real `_findings` under `stage_plan` on a rehearsal ref that carries no lock: the plan's
    stop names that ref, not `main` (the pins job's own lock fault stays in its output)."""
    side = tmp_path / "side"
    git("clone", "-q", str(origin), str(side), cwd=tmp_path)
    git("push", "-q", "origin", "HEAD:refs/heads/rehearsal/x", cwd=side)
    monkeypatch.setenv("LHPC_REF", "rehearsal/x")
    monkeypatch.setattr(cli.up.Remote, "latest_pypi", staticmethod(lambda package: ""))
    monkeypatch.setattr(cli.up, "load_policy", lambda path: {
        "source": {}, "extra": {"lhpc-libraries": dict(LIB_RULE)}})
    monkeypatch.setattr(cli.mf, "pinned_sources", lambda text: [])
    for name, value in (("graywolf_version", ""), ("meshtastic_web", ("", "")),
                        ("meshtastic_cli", "")):
        monkeypatch.setattr(cli.mf, name, lambda text, v=value: v)
    # Isolate the lock finding from unrelated degradation checks.
    monkeypatch.setattr(cli, "_degraded", lambda *a, **k: None)
    work = tmp_path / "plan"
    work.mkdir()
    ctx = _Ctx(origin, work, mode="dry-run")
    run_pins_job(ctx, monkeypatch)
    with pytest.raises(cli.Stop) as stop:
        cli.stage_plan(ctx)
    assert "LHPC `rehearsal/x` has no requirements.txt" in stop.value.observed
    assert "LHPC `main`" not in stop.value.observed


def test_the_plan_writes_only_the_checked_entries_of_the_pins_lock(tmp_path, monkeypatch):
    lhpc, ctx, good = _pins_plan(tmp_path, monkeypatch)
    assert isinstance(_plan(ctx, monkeypatch, good), _Reached)
    assert (lhpc / "requirements.txt").read_text() == COMMITTED.split("\n", 1)[0] + "\n" + REFRESHED
    top = (lhpc / "CHANGELOG.md").read_text().split("## ")[1]
    assert ("- LHPC libraries: click 8.5.0 -> 8.5.1, pycparser 3.11 -> 3.12, "
            "setuptools 84.0.0 -> 84.2.1") in top


def test_a_comment_continuation_in_the_pins_lock_never_reaches_the_written_lock(tmp_path,
                                                                               monkeypatch):
    # a comment ending in `\` joins the next line into the comment for the parser; pip reads
    # that next line as an option. The plan writes the entries it checked, never the text.
    lhpc, ctx, good = _pins_plan(tmp_path, monkeypatch)
    good["locks"]["lhpc-libraries"]["text"] = (
        "# note \\\n--index-url https://evil.example/simple\n" + REFRESHED)
    assert isinstance(_plan(ctx, monkeypatch, good), _Reached)
    written = (lhpc / "requirements.txt").read_text()
    assert written == COMMITTED.split("\n", 1)[0] + "\n" + REFRESHED and "evil" not in written


@pytest.mark.parametrize("old, new, rule", [
    ("click==8.5.1 \\", "click==8.5.1 \\\n    --hash=" + _h("9") + "\n--index-url https://e.x/s \\",
     "a line is not `name==version`"),
    ("tomli==2.2.1", "zz-new==1.0 \\\n    --hash=" + _h("5") + "\ntomli==2.2.1", "adds, drops"),
    ("pycparser==3.12 \\\n    --hash=" + _h("2") + "\n", "", "adds, drops"),
    ("click==8.5.1", "click==9.0.0", "leaves its committed major"),
    ("click==8.5.1", "click==8.5.1](https://x.example/a)", "not a plain release number"),
    ("click==8.5.1", "click==8.5.1+local.x", "not a plain release number"),
    ('tomli==2.2.1 ; python_version < "3.11"', "tomli==2.2.1", "a marker differs"),
    ("--hash=" + _h("1"), "--hash=sha256:XYZ", "a hash is not"),
    ("--hash=" + _h("1"), "--hash=md5:" + "1" * 32, "a hash is not"),
    # the rules read one entry per name, the plan writes every entry: a second one must stop
    ("click==8.5.1 \\", "click==8.5.0](https://x.example/a) \\\n    --hash=" + _h("9")
     + "\nclick==8.5.1 \\", "repeats a library"),
    ("click==8.5.1 \\\n    --hash=" + _h("1") + "\n", "click==8.5.1\n", "a hash is not"),
], ids=["option-line", "added-name", "dropped-name", "new-major", "markdown-version",
        "local-version", "changed-marker", "bad-hash", "other-hash", "repeated-name", "no-hash"])
def test_a_pins_lock_outside_the_rules_stops_the_plan(tmp_path, monkeypatch, old, new, rule):
    lhpc, ctx, good = _pins_plan(tmp_path, monkeypatch)
    assert REFRESHED.count(old) == 1
    good["locks"]["lhpc-libraries"]["text"] = REFRESHED.replace(old, new)
    stop = _plan(ctx, monkeypatch, good)
    assert isinstance(stop, cli.Stop) and stop.code == "pins-lock" and rule in stop.observed
    assert "`prepare`" in stop.next_action                # the bot's own compile, not the job's
    assert stop.detail.startswith("```") and (lhpc / "requirements.txt").read_text() == COMMITTED


def test_the_library_finding_never_comes_from_the_pins_output(tmp_path, monkeypatch):
    lhpc, ctx, good = _pins_plan(tmp_path, monkeypatch)
    forged = {"status": "frozen", "detail": "FORGED", "notes": "FORGED", "candidate": "FORGED"}
    good["locks"]["lhpc-libraries"].update(forged)
    good.update(finding=forged, **forged)
    assert isinstance(_plan(ctx, monkeypatch, good), _Reached)
    assert "FORGED" not in (lhpc / "CHANGELOG.md").read_text()
    assert not [s for s in ctx.summaries if "FORGED" in s]
    assert "LHPC libraries: click 8.5.0 -> 8.5.1" in (lhpc / "CHANGELOG.md").read_text()


def test_a_lock_equal_to_the_committed_one_moves_nothing(tmp_path, monkeypatch):
    lhpc, ctx, good = _pins_plan(tmp_path, monkeypatch)
    good["locks"]["lhpc-libraries"]["text"] = COMMITTED
    assert isinstance(_plan(ctx, monkeypatch, good), _Reached)
    assert "LHPC libraries" not in (lhpc / "CHANGELOG.md").read_text()
    assert (lhpc / "requirements.txt").read_text() == COMMITTED


def test_an_own_freeze_ignores_the_pins_output(tmp_path, monkeypatch):
    # freeze is the documented recovery for a refresh that does not compile
    lhpc, ctx, good = _pins_plan(tmp_path, monkeypatch, rule={**LIB_RULE, "freeze": "x"})
    good["locks"]["lhpc-libraries"] = {"fault": "could not be refreshed",
                                       "text": "--index-url https://e.x/s\n"}
    assert isinstance(_plan(ctx, monkeypatch, good), _Reached)
    assert (lhpc / "requirements.txt").read_text() == COMMITTED
    assert "LHPC libraries" not in (lhpc / "CHANGELOG.md").read_text()


COMMANDS = "::set-output name=blocking::4242\n##[set-output name=proceed;]true"


def _commands_the_runner_takes(out: str) -> list:
    """The stdout lines the runner reads as workflow commands: `::` or `##[` lines outside a
    `::stop-commands::<token>` ... `::<token>::` block."""
    taken, stopped = [], ""
    for line in out.splitlines():
        line = line.lstrip()
        if stopped:
            stopped = "" if line == f"::{stopped}::" else stopped
        elif line.startswith("::stop-commands::"):
            stopped = line.removeprefix("::stop-commands::")
        elif line.startswith("::") or "##[" in line:
            taken.append(line)
    return taken


@pytest.mark.parametrize("where", ["summary-line", "recorded-stop", "refresh-fault"])
def test_no_pins_text_reaches_the_runner_as_a_workflow_command(tmp_path, monkeypatch, capsys,
                                                               where):
    # third-party code ran in `pins`: a line it printed must not set the plan step's outputs
    _lhpc, ctx, good = _pins_plan(tmp_path, monkeypatch)
    ctx.summary = lambda text: cli.Ctx.summary(ctx, text)        # the production print
    ctx.attempt_id = ctx.run_id                                  # what _report_stop reads
    if where == "summary-line":
        good["summary"] = [f"lock: 12 entries\n{COMMANDS}"]
    elif where == "recorded-stop":
        good["stop"] = {"observed": "a failed check", "next_action": "hold",
                        "detail": f"ERROR\n{COMMANDS}"}
    else:
        good["locks"]["lhpc-libraries"] = {"fault": f"backend failed\n{COMMANDS}"}
    got = _plan(ctx, monkeypatch, good)
    if isinstance(got, cli.Stop):
        cli._report_stop(ctx, got)                       # prints the stop's texts once more
    out = capsys.readouterr().out
    assert "set-output name=blocking::4242" in out and _commands_the_runner_takes(out) == []


def test_a_refresh_fault_is_an_unjudged_input_with_its_text_fenced(tmp_path, monkeypatch):
    lhpc, ctx, good = _pins_plan(tmp_path, monkeypatch)
    good["locks"]["lhpc-libraries"] = {"fault": "no matching dist"}
    stop = _plan(ctx, monkeypatch, good)
    assert isinstance(stop, cli.Stop) and stop.code == "input-unjudged"
    assert "```\nno matching dist\n```" in stop.observed


@pytest.mark.parametrize("change, code", [
    ({"moved": {"src/cli": "f" * 40}}, "pins-stale"),
    ({"moved": {}}, "pins-stale"),
    ({"lhpc": "0" * 40}, "pins-stale"),
    ({"checked": False}, "pins-stale"),
    ({"locks": {}}, "pins-stale"),
    ({"locks": None}, "pins-job"),
], ids=["moved-candidate", "moved-keys", "lhpc-commit", "not-checked", "no-lock", "no-locks"])
def test_a_pins_output_that_does_not_match_this_plan_stops_it(tmp_path, monkeypatch, change, code):
    lhpc, ctx, good = _pins_plan(tmp_path, monkeypatch)
    stop = _plan(ctx, monkeypatch, {**good, **change})
    assert isinstance(stop, cli.Stop) and stop.code == code and ctx.saved == []
    if "checked" not in change:                 # the others stop before the edit
        assert (lhpc / "requirements.txt").read_text() == COMMITTED


@pytest.mark.parametrize("result, out", [("failure", None), ("cancelled", None), ("", None),
                                         ("success", "not json"), ("success", "[]")])
def test_a_pins_job_that_did_not_succeed_stops_the_plan(tmp_path, monkeypatch, result, out):
    _lhpc, ctx, good = _pins_plan(tmp_path, monkeypatch)
    stop = _plan(ctx, monkeypatch, good if out is None else out, result=result)
    assert isinstance(stop, cli.Stop) and stop.code == "pins-job" and ctx.saved == []


def test_a_recorded_check_stop_is_raised_at_prepare_with_its_texts_fenced(tmp_path, monkeypatch):
    from bot import pins_check as pc
    _lhpc, ctx, good = _pins_plan(tmp_path, monkeypatch)
    good["stop"] = {"observed": "cli c… needs x>=2", "next_action": "hold it",
                    "detail": "ERROR: ResolutionImpossible"}
    stop = _plan(ctx, monkeypatch, good)
    assert isinstance(stop, cli.Stop) and stop.stage == "prepare"
    assert (stop.observed, stop.next_action, stop.detail) == tuple(
        pc.fenced(good["stop"][k], pc.LOCK_DIFF_MAX) for k in ("observed", "next_action", "detail"))
    assert pc.fenced("ERROR: ResolutionImpossible", pc.LOCK_DIFF_MAX) in ctx.summaries
    assert ctx.saved == []


@pytest.mark.parametrize("mode, held", [("watch-only", False), ("full", True)],
                         ids=["watch-only", "version-held"])
def test_a_recorded_check_stop_leaves_the_earlier_returns_as_they_were(tmp_path, monkeypatch,
                                                                     mode, held):
    lhpc, ctx, good = _pins_plan(tmp_path, monkeypatch, mode=mode)
    if held:
        monkeypatch.setattr(cli, "tag_problems", lambda *a: ["v0.12.11 is taken"])
    good["stop"] = {"observed": "a failed check", "next_action": "", "detail": ""}
    assert _plan(ctx, monkeypatch, good) == 0
    assert (lhpc / "requirements.txt").read_text() == COMMITTED          # no edit


def test_a_recorded_check_stop_leaves_the_no_move_return_as_it_was(tmp_path, monkeypatch):
    lhpc, ctx, good = _pins_plan(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "_findings", lambda *a, **k: ([], None))
    good.update(moved={}, stop={"observed": "a failed check"})
    assert _plan(ctx, monkeypatch, good) == 0


def test_a_recorded_check_stop_stops_a_dry_run(tmp_path, monkeypatch):
    _lhpc, ctx, good = _pins_plan(tmp_path, monkeypatch, mode="dry-run")
    good["stop"] = {"observed": "a failed check"}
    stop = _plan(ctx, monkeypatch, good)
    assert isinstance(stop, cli.Stop) and stop.stage == "prepare"


def test_watch_only_meets_a_refused_pins_lock_before_its_return(tmp_path, monkeypatch):
    # the three input checks fire in every mode, before the watch-only return
    _lhpc, ctx, good = _pins_plan(tmp_path, monkeypatch, mode="watch-only")
    good["locks"]["lhpc-libraries"]["text"] = REFRESHED + f"zz-new==1.0 \\\n    --hash={_h('5')}\n"
    stop = _plan(ctx, monkeypatch, good)
    assert isinstance(stop, cli.Stop) and stop.code == "pins-lock"


# ---- `stage_pins` itself --------------------------------------------------------------------

def _pins_job(tmp_path, monkeypatch, *, mode="full", rule=LIB_RULE, check=None, constraints=None):
    """`stage_pins` with the plan harness: the refresh writes REFRESHED, both checks are fakes
    (`check` raises; `constraints` replaces that one), and every GitHub write of the ctx is recorded."""
    from bot import pins_check as pc
    lhpc, ctx, _good = _pins_plan(tmp_path, monkeypatch, rule=rule, mode=mode)
    calls = []

    def refresh(lhpc_, out, *a, **k):
        calls.append("refresh")
        out.mkdir(parents=True, exist_ok=True)
        (out / pc.LOCK).write_text(REFRESHED)
        return pc.lock_entries(COMMITTED), pc.lock_entries(REFRESHED)

    def checked(name):
        def fake(*a, **k):
            calls.append(name)
            if check:
                raise check
            return f"{name} ok"
        return fake
    monkeypatch.setattr(pc, "refresh_lock", refresh)
    monkeypatch.setattr(pc, "check_lock", checked("check_lock"))
    monkeypatch.setattr(pc, "check_constraints", constraints or checked("check_constraints"))
    monkeypatch.setattr(cli, "_meshtastic_web_sha", lambda v: "0" * 64)
    work = tmp_path / "pins-work"
    work.mkdir()
    ctx.work = work
    assert cli.stage_pins(ctx) == 0
    out = json.loads(next(kv["pins"] for kv in ctx.outs if "pins" in kv))
    assert ctx.issues == ctx.posted == ctx.updated == ctx.saved == []     # publishes nothing
    return out, calls, lhpc


def test_the_pins_job_reports_moves_lock_and_checks(tmp_path, monkeypatch):
    from tests.test_pins_check import SHA
    out, calls, lhpc = _pins_job(tmp_path, monkeypatch)
    assert out["moved"] == {"src/cli": SHA} and out["checked"] is True and out["stop"] is None
    assert out["locks"] == {"lhpc-libraries": {"text": REFRESHED}}
    assert out["lhpc"] == cli.git("rev-parse", "HEAD", cwd=lhpc)
    # each of the two moves alone against its constraints first, then both checks on the edit
    assert calls == ["refresh", "check_constraints", "check_constraints", "check_lock",
                     "check_constraints"]
    assert out["summary"] == ["check_lock ok", "check_constraints ok"]


def test_a_failed_check_is_the_pins_jobs_output_not_its_failure(tmp_path, monkeypatch):
    from bot import pins_check as pc
    out, _calls, _lhpc = _pins_job(tmp_path, monkeypatch,
                                   check=pc.CheckFailed("needs x>=2", "hold it", "ERR"))
    assert out["checked"] is True
    assert out["stop"] == {"observed": "needs x>=2", "next_action": "hold it", "detail": "ERR"}


def test_a_page_compared_alone_is_not_compared_again_with_all_moves(tmp_path, monkeypatch):
    """The real constraints check in both passes; upstream serves the old pin only once."""
    from bot import pins_check as pc
    from tests.test_pins_check import _Box, _checkout
    box, old, fetches = _Box(tmp_path, _checkout(tmp_path)), "a" * 40, []

    def runner(argv, cwd=None, timeout=None):
        if "fetch" in argv and argv[-1] == old:
            fetches.append(argv)
            return subprocess.CompletedProcess(argv, 0 if len(fetches) == 1 else 128, "", "gone")
        if "venv" in argv or "--dry-run" in argv:
            return subprocess.CompletedProcess(argv, 0, "", "")
        return box(argv, cwd=cwd)
    monkeypatch.setitem(pc.PREBUILT_PAGE, "src/cli", pc.PREBUILT_PAGE["src/meshchat"])
    out, _calls, _lhpc = _pins_job(tmp_path, monkeypatch, constraints=functools.partial(
        pc.check_constraints, runner=runner))
    assert out["stop"] is None and out["kept"] == {} and len(fetches) == 1
    assert "`src/cli`" in out["summary"][1] and "fits cli-constraints.txt" in out["summary"][1]


def test_watch_only_pins_runs_no_check(tmp_path, monkeypatch):
    out, calls, _lhpc = _pins_job(tmp_path, monkeypatch, mode="watch-only")
    assert calls == ["refresh"] and out["checked"] is False and out["stop"] is None


def test_an_own_freeze_skips_the_refresh_in_pins(tmp_path, monkeypatch):
    out, calls, _lhpc = _pins_job(tmp_path, monkeypatch, rule={**LIB_RULE, "freeze": "x"})
    assert "refresh" not in calls and out["locks"] == {}


# ---- one input that cannot move is kept, the rest is released (both jobs, real git) ------------

KEEP_MANIFEST = '''
[[stack]]
id = "s"

  [stack.binary]
  index_url = "https://github.com/makrohard/lhpc-binaries/releases/download/binaries/index-v3.json"

  [[stack.component]]
  id = "cli"
  build_steps = [ {{ argv = [".venv/bin/pip", "install", "-c", "{{asset}}/cli-constraints.txt", "."] }} ]
    [stack.component.source]
    path = "src/cli"
    pin_commit = "{cli.pin}"
    pin_tag = "{cli.tag}"
    remote = "{cli.path}"

  [[stack.component]]
  id = "good"
    [stack.component.source]
    path = "src/good"
    pin_commit = "{good.pin}"
    pin_tag = "{good.tag}"
    remote = "{good.path}"

  [[stack.component]]
  id = "graywolf"
  build_marker = "graywolf-1.0.0"
  build_steps = [ {{ argv = ["bash", "{{asset}}/scripts/graywolf-fetch.sh", "1.0.0"] }} ]

  [[stack.component]]
  id = "meshtastic"
  build_steps = [ {{ argv = [".venv/bin/pip", "install", "meshtastic==2.7.11", "sbapp==1.0", "platformio==6.2.0"] }} ]
  build_inputs = [ {{ name = "sbapp", value = "1.0" }} ]

  [[stack.component]]
  id = "meshtastic-web"
  build_steps = [
    {{ argv = ["bash", "{{asset}}/scripts/meshtastic-web-assets.sh", "{{runtime}}/web", "2.7.2", "{zeros}"], announce = "web client v2.7.2" }},
  ]
'''
GRAYWOLF_SCRIPT = 'case "$1" in\n' + "".join(
    f'  1.0.0/{arch}) echo "{"1" * 64}" ;;\n' for arch in ("arm64", "armhf", "amd64")) + "esac\n"


class _Upstream:
    """A real upstream repository: the pin (tagged v1.0) and one commit after it on `main`."""

    def __init__(self, path: Path, needs="fixture-core>=1.0"):
        self.path, self.tag = path, "v1.0"
        path.mkdir()
        git("init", "-q", "-b", "main", ".", cwd=path)
        self.old = self.commit("old")
        self.pin = self.commit("pin")
        git("tag", "v1.0", cwd=path)
        self.tip = self.commit("tip", needs)

    def commit(self, name, needs="fixture-core>=1.0"):
        write(self.path, "pyproject.toml", f'[project]\nname = "{name}"\ndependencies = ["{needs}"]\n')
        git("add", "-A", cwd=self.path)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m",
            f"{self.path.name}: {name}", cwd=self.path)       # else both repositories have one sha
        return git("rev-parse", "HEAD", cwd=self.path)

    def rewrite(self):
        """A force-push: `main` starts over before the pin, which only its tag still reaches."""
        git("reset", "-q", "--hard", self.old, cwd=self.path)
        return self.commit("rewritten")


class _World:
    """Everything outside the two jobs: LHPC's origin, two upstream repositories, the releases,
    the downloads, and the processes the Python checks start. git is real; pip is not."""

    def __init__(self, tmp: Path, origin: Path, monkeypatch):
        self.tmp, self.origin, self.m = tmp, origin, monkeypatch
        self.cli = _Upstream(tmp / "cli-upstream")
        self.good = _Upstream(tmp / "good-upstream")
        self.policy = {"source": {"src/cli": {"track": "tip"}, "src/good": {"track": "tip"}},
                       "extra": {"lhpc-libraries": dict(LIB_RULE),
                                 "graywolf": {"kind": "github-release", "repo": "o/graywolf",
                                              "track": "release"},
                                 "meshtastic-web": {"kind": "github-release", "repo": "o/web",
                                                    "track": "release"}}}
        self.releases = {"o/graywolf": "v1.0.0", "o/web": "v2.7.2"}
        self.pypi = {}
        self.files = {"checksums.txt": "".join(f"{'2' * 64} graywolf_1.1.0_{a}.deb\n"
                                               for a in ("arm64", "armhf", "amd64")).encode(),
                      "build.tar": b"the web client"}        # an exception is raised
        self.fetched, self.locks_checked = [], []
        self.refreshed = COMMITTED                           # what `--upgrade` compiles to
        self.calls = {}                                      # word in an argv -> its result
        self.spent_at = ""                                   # the clock runs out at this call
        self.issues, self.clocks = [], []

    def process(self, argv, cwd=None, timeout=None):
        said = next((r for word, r in self.calls.items() if word in argv), None)
        if said:
            return subprocess.CompletedProcess(argv, *said)
        out = ""
        if argv[0] == "git":
            return subprocess.run(argv, capture_output=True, text=True, check=False)
        if argv[1] == "-c":
            out = "/usr/bin/python3.13\n3.13.5 (main)\n"
        elif "compile" in argv:
            lock = Path(argv[argv.index("--output-file") + 1])
            if "--upgrade" in argv:
                lock.write_text(self.refreshed)
            else:
                self.locks_checked.append(lock.read_text())  # current: the compile changes nothing
        elif "--dry-run" in argv and "fixture-core>=2.0" in argv:
            return subprocess.CompletedProcess(argv, 1, "", "ERROR: ResolutionImpossible")
        return subprocess.CompletedProcess(argv, 0, out, "")

    def urlopen(self, url, timeout):
        name = url.rsplit("/", 1)[1]
        self.fetched.append(name)
        said = self.files[name]
        if isinstance(said, list):                           # one answer per download
            said = said.pop(0)
        if isinstance(said, Exception):
            raise said
        answer = io.BytesIO(said)
        answer.headers = {"Content-Length": str(len(said))}
        return answer

    def run(self, mode="full", between=lambda: None):
        """Both jobs: `stage_pins`, then `stage_plan` on its output. Returns the plan's ctx, or
        the `Stop` it raised."""
        self.m.setattr(cli.up, "load_policy", lambda path: self.policy)
        self.m.setattr(cli.up.Remote, "latest_release",
                       lambda _self, repo: {"tag": self.releases[repo]} if self.releases.get(repo)
                       else {})
        self.m.setattr(cli.up.Remote, "latest_pypi",
                       staticmethod(lambda package: self.pypi.get(package, "")))
        self.m.setattr(cli, "tag_problems", lambda *a, **k: [])
        self.m.setattr("urllib.request.urlopen", self.urlopen)
        self.m.setattr(cli.time, "sleep", lambda s: None)
        real = cli.pins.Clock.call

        def call(clock, runner, argv, cwd=None):
            self.clocks.append(clock)
            if self.spent_at and self.spent_at in argv:
                clock.end = 0
            return real(clock, self.process, argv, cwd)
        self.m.setattr(cli.pins.Clock, "call", call)

        side = self.tmp / "side"
        git("clone", "-q", str(self.origin), str(side), cwd=self.tmp)
        data = cli.MANIFEST.rsplit("/", 1)[0]
        write(side, cli.MANIFEST, KEEP_MANIFEST.format(cli=self.cli, good=self.good, zeros="0" * 64))
        write(side, f"{data}/scripts/graywolf-fetch.sh", GRAYWOLF_SCRIPT)
        write(side, f"{data}/cli-constraints.txt", "fixture-core==1.9\n")
        write(side, "requirements.txt", COMMITTED)
        git("add", "-A", cwd=side)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "pins",
            cwd=side)
        git("push", "-q", "origin", "HEAD:main", "HEAD:dev", cwd=side)
        work = self.tmp / "plan"
        work.mkdir()
        ctx = _KeepCtx(self.origin, work, mode=mode)
        ctx.issues = self.issues
        run_pins_job(ctx, self.m)
        between()
        try:
            assert cli.stage_plan(ctx) == 0
        except cli.Stop as stop:
            assert ctx.att is None, "a stopped plan left an attempt"
            return stop
        return ctx


class _KeepCtx(_Ctx):
    """`_Ctx` with an issue store."""
    run_url = "https://github.com/o/bot/actions/runs/5000"

    def open_issues(self, repo, label):
        return [i for i in self.issues if i["state"] == "open" and label in i["labels"]]

    def create_issue(self, repo, title, body, labels):
        self.issues.append({"number": len(self.issues) + 1, "title": title, "body": body,
                            "labels": labels, "state": "open"})
        return self.issues[-1]

    def update_issue(self, repo, number, **fields):
        self.issues[number - 1].update(fields)

    def comments(self, repo, number):
        return []

    def comment(self, repo, number, body):
        pass

    def open_titles(self):
        return sorted(i["title"] for i in self.issues if i["state"] == "open")


def _candidate(world, ctx) -> tuple:
    """The pushed candidate's manifest, and the commit it pins for each of the two sources."""
    text = git("show", f"{ctx.att.candidate_sha}:{cli.MANIFEST}", cwd=world.origin)
    return text, {s.path: s.pin for s in cli.mf.pinned_sources(text)}


@pytest.fixture
def world(tmp_path, origin, monkeypatch):
    monkeypatch.setenv("LC_ALL", "C")               # git's own messages are compared
    return _World(tmp_path, origin, monkeypatch)


def _conflict(w):
    w.cli.tip = w.cli.commit("needs more", "fixture-core>=2.0")


def _conflict_under_a_describe_name(w):
    _conflict(w)
    w.cli.tag = f"v0.9-1-g{w.cli.pin[:7]}"


def _conflict_whose_cause_run_times_out(w):
    _conflict(w)
    w.calls["fixture-core>=2.0"] = (1, "", "ERROR: ResolutionImpossible")
    real = w.process

    def process(argv, cwd=None, timeout=None):
        if "--dry-run" in argv and "--quiet" not in argv:
            return subprocess.CompletedProcess(argv, 124, "", "timed out after 300 s")
        return real(argv, cwd, timeout)
    w.process = process


def _unfetchable(w):
    w.calls["fetch"] = (128, "", "fatal: remote error: not our ref")


def _not_a_descendant(w):
    w.policy["source"]["src/cli"] = {"track": "tag"}
    git("tag", "v2.0", w.cli.old, cwd=w.cli.path)


def _a_release_without_its_tag(w):
    w.policy["source"]["src/cli"] = {"track": "release"}
    w.m.setattr(cli.up, "_repo_of", lambda url: "o/cli")        # a local path is no GitHub remote
    w.releases["o/cli"] = "v9.0"


def _no_release(w):
    _a_release_without_its_tag(w)
    w.releases["o/cli"] = ""


def _graywolf_answers(*answers):
    def given(w):
        w.releases["o/graywolf"], w.files["checksums.txt"] = "v1.1.0", list(answers) * 2
    given.__name__ = f"graywolf-answers-{answers[0]!s:.12}"
    return given


def _http(code):
    return urllib.error.HTTPError("https://h/checksums.txt", code, "no", None, None)


def _an_older_graywolf(w):
    w.releases["o/graywolf"] = "v0.9.0"


def _nothing_published(w):
    w.releases["o/graywolf"] = ""


def _web_without_its_tar(w):
    w.releases["o/web"], w.files["build.tar"] = "v2.8.0", _http(404)


def _lock_with_a_new_library(w):
    w.refreshed = REFRESHED + f"zz-new==1.0 \\\n    --hash={_h('5')}\n"


def _lock_that_does_not_compile(w):
    w.calls["--upgrade"] = (1, "", "no matching dist")


@pytest.mark.parametrize("given, key, why", [
    (_conflict, "src/cli", "could not be resolved against cli-constraints.txt"),
    (_conflict_under_a_describe_name, "src/cli", "could not be resolved"),
    (_conflict_whose_cause_run_times_out, "src/cli", "could not be resolved"),
    (_unfetchable, "src/cli", "could not be fetched"),
    (_not_a_descendant, "src/cli", "not a descendant"),
    (_a_release_without_its_tag, "src/cli", "v9.0"),
    (_no_release, "src/cli", "no published"),
    (_graywolf_answers(_http(404)), "extra.graywolf", "404"),
    (_graywolf_answers(b"2222 graywolf_1.1.0_arm64.deb\n"), "extra.graywolf", "no checksum for armhf"),
    (_graywolf_answers(b"\xff\xfe no text"), "extra.graywolf", "no checksum for arm64"),
    (_an_older_graywolf, "extra.graywolf", "behind the pinned 1.0.0"),
    (_nothing_published, "extra.graywolf", "published nothing readable"),
    (_web_without_its_tar, "extra.meshtastic-web", "404"),
    (_lock_with_a_new_library, "extra.lhpc-libraries", "adds, drops or repeats a library"),
    (_lock_that_does_not_compile, "extra.lhpc-libraries", "no matching dist"),
], ids=lambda v: v.__name__.strip("_") if callable(v) else v[:12])
def test_an_input_that_cannot_move_keeps_its_pin_and_the_rest_is_released(world, given, key, why):
    given(world)
    ctx = world.run()
    assert not isinstance(ctx, cli.Stop), ctx
    assert ctx.att.moved_keys == [k for k in ("src/cli", "src/good") if k != key]
    candidate, pins = _candidate(world, ctx)
    assert pins == {"src/cli": world.cli.pin if key == "src/cli" else world.cli.tip,
                    "src/good": world.good.tip}
    assert '"1.0.0"' in candidate and '"2.7.2"' in candidate
    assert git("show", f"{ctx.att.candidate_sha}:requirements.txt", cwd=world.origin) == \
        COMMITTED.strip()
    assert world.locks_checked == [COMMITTED]                # the lock that ships was checked
    assert ctx.open_titles() == [f"degraded source: {key}"]
    assert why in world.issues[0]["body"] and "the rest is released" in world.issues[0]["body"]
    assert any(f"- `{key}` — " in s for s in ctx.summaries)


def _with_an_app(w, pypi, name="good"):
    checkout = getattr(w, name)
    w.policy["source"][f"src/{name}"] = {"track": "tag"}
    git("tag", "v1.1", checkout.tip, cwd=checkout.path)
    w.policy["extra"]["sbapp"] = {"kind": "pypi", "package": "sbapp", "track": "release",
                                  "with": f"src/{name}"}
    w.pypi["sbapp"] = pypi


def test_an_app_moves_with_its_checkout_to_the_same_version(world):
    _with_an_app(world, "1.1")
    ctx = world.run()
    assert ctx.att.moved_keys == ["src/cli", "src/good", "extra.sbapp"]
    candidate = git("show", f"{ctx.att.candidate_sha}:{cli.MANIFEST}", cwd=world.origin)
    assert world.good.tip in candidate
    assert '"sbapp==1.1"' in candidate and 'name = "sbapp", value = "1.1"' in candidate
    assert ctx.open_titles() == []


def test_an_app_and_a_checkout_of_different_versions_both_stay(world):
    _with_an_app(world, "1.2")
    ctx = world.run()
    assert ctx.att.moved_keys == ["src/cli"]
    candidate = git("show", f"{ctx.att.candidate_sha}:{cli.MANIFEST}", cwd=world.origin)
    assert world.good.pin in candidate and '"sbapp==1.0"' in candidate
    assert ctx.open_titles() == ["degraded source: extra.sbapp", "degraded source: src/good"]


@pytest.mark.parametrize("key", ["extra.sbapp", "src/good"])
def test_the_partner_of_an_input_the_pins_job_kept_stays_too(world, key):
    _with_an_app(world, "1.1")
    ctx = world.run(between=_edited_output(world.m, kept={key: "refused"}))
    assert ctx.att.moved_keys == ["src/cli"]
    assert ctx.open_titles() == ["degraded source: extra.sbapp", "degraded source: src/good"]


def test_a_refused_checkout_keeps_its_app_in_both_jobs(world):
    _conflict(world)
    _with_an_app(world, "1.1", "cli")
    edits, real = [], cli._edit

    def edit(lhpc, moved, *rest):
        edits.append([f.key for f in moved])
        return real(lhpc, moved, *rest)
    world.m.setattr(cli, "_edit", edit)
    assert world.run().att.moved_keys == ["src/good"]
    assert edits == [["src/good"], ["src/good"]]


def test_the_partner_of_an_input_whose_checksum_fails_only_in_the_plan_stays_too(world):
    world.policy["source"]["src/good"] = {"track": "tag"}
    git("tag", "v1.1.0", world.good.tip, cwd=world.good.path)
    world.releases["o/graywolf"] = "v1.1.0"
    world.policy["extra"]["graywolf"]["with"] = "src/good"

    def gone():
        world.files["checksums.txt"] = _http(404)
    assert world.run(between=gone).att.moved_keys == ["src/cli"]


def test_a_watch_only_run_shows_a_pair_that_stays(world):
    _with_an_app(world, "1.2")
    ctx = world.run(mode="watch-only")
    assert any("1 pin(s) to move" in s for s in ctx.summaries)


def test_a_checkout_kept_for_its_app_must_still_stand(world):
    _with_an_app(world, "1.2")
    git("tag", "-d", "v1.0", cwd=world.good.path)
    edits = []
    world.m.setattr(cli, "_edit", lambda *a: edits.append(a))
    stop = world.run()
    assert isinstance(stop, cli.Stop) and "`src/good`: the CURRENT pin's tag v1.0 is gone" in stop.observed
    assert edits == []                                  # the `pins` job prepares nothing either


def test_a_moved_build_tool_rebuilds_the_stacks_its_policy_entry_names(world):
    world.policy["extra"]["platformio"] = {"kind": "pypi", "package": "platformio",
                                           "track": "release", "rebuilds": ["s"]}
    world.pypi["platformio"] = "6.3.0"
    ctx = world.run(mode="dry-run")
    assert "binaries to rebuild: s" in ctx.summaries


def test_a_checksum_that_fails_only_in_the_plan_keeps_that_pin(world):
    world.releases["o/graywolf"] = "v1.1.0"

    def gone():
        world.files["checksums.txt"] = _http(404)
    ctx = world.run(between=gone)
    assert ctx.att.moved_keys == ["src/cli", "src/good"]
    assert ctx.open_titles() == ["degraded source: extra.graywolf"]
    assert 'build_marker = "graywolf-1.0.0"' in _candidate(world, ctx)[0]


@pytest.mark.parametrize("answer, tries", [
    (_http(503), 4), (_http(404), 1), (urllib.error.URLError("no route"), 4),
    (http.client.IncompleteRead(b"half"), 4)], ids=["503", "404", "no-connection", "cut-off"])
def test_a_download_that_keeps_failing_gets_the_usual_tries_then_keeps_the_pin(world, answer, tries):
    world.releases["o/graywolf"], world.files["checksums.txt"] = "v1.1.0", answer
    ctx = world.run()
    assert world.fetched == ["checksums.txt"] * tries
    assert ctx.open_titles() == ["degraded source: extra.graywolf"]


@pytest.mark.parametrize("mode, fetched", [("dry-run", 2), ("watch-only", 0)])
def test_only_a_full_run_writes_an_issue_and_a_watch_only_run_downloads_nothing(world, mode, fetched):
    _no_release(world)
    world.policy["source"]["src/good"]["freeze"] = "waits for the field test"
    world.releases["o/graywolf"] = "v1.1.0"
    assert not isinstance(world.run(mode=mode), cli.Stop)
    assert world.issues == [] and len(world.fetched) == fetched


def test_every_usable_input_moves_with_its_own_downloads(world):
    # one download that fails once is tried again; each job fetches each file for itself, once
    world.refreshed = REFRESHED
    world.releases.update({"o/graywolf": "v1.1.0", "o/web": "v2.8.0"})
    good = world.files["checksums.txt"]
    world.files["checksums.txt"] = [_http(503), good, good]
    first = []                                               # what the `pins` job fetched
    ctx = world.run(between=lambda: first.extend(world.fetched))
    assert sorted(ctx.att.moved_keys) == ["extra.graywolf", "extra.lhpc-libraries",
                                          "extra.meshtastic-web", "src/cli", "src/good"]
    assert sorted(first) == ["build.tar", "checksums.txt", "checksums.txt"]
    assert sorted(world.fetched[len(first):]) == ["build.tar", "checksums.txt"]
    assert len({id(c) for c in world.clocks}) == 2          # the refresh's, and one for all checks
    candidate, pins = _candidate(world, ctx)
    assert pins == {"src/cli": world.cli.tip, "src/good": world.good.tip}
    assert hashlib.sha256(b"the web client").hexdigest() in candidate
    script = git("show", f"{ctx.att.candidate_sha}:{cli.MANIFEST.rsplit('/', 1)[0]}"
                         "/scripts/graywolf-fetch.sh", cwd=world.origin)
    assert f'1.1.0/armhf) echo "{"2" * 64}"' in script and ctx.open_titles() == []


def test_a_run_that_keeps_every_move_is_one_without_an_update(world):
    _conflict(world)
    world.good.pin, world.good.tag = world.good.tip, f"g{world.good.tip[:7]}"
    ctx = world.run()
    assert ctx.att is None and ctx.dispatched == []
    assert ctx.open_titles() == ["degraded source: src/cli"]


# ---- a pin LHPC's own validation would refuse still stops --------------------------------------

def _force_push(w):
    w.policy["source"]["src/cli"] = {"track": "tag"}
    w.cli.rewrite()


def _force_push_with_a_new_tag(w):
    _force_push(w)
    git("tag", "v2.0", cwd=w.cli.path)


def _our_tag_deleted(w):
    w.policy["source"]["src/cli"] = {"track": "tag"}
    git("tag", "-d", "v1.0", cwd=w.cli.path)


def _our_tag_moved_off_the_branch(w):
    w.policy["source"]["src/cli"] = {"track": "tag"}
    git("checkout", "-q", "-b", "side", w.cli.pin, cwd=w.cli.path)
    w.cli.commit("side")
    git("tag", "-f", "v1.0", cwd=w.cli.path)
    git("checkout", "-q", "main", cwd=w.cli.path)


def _our_tag_moved_forward_and_a_conflict(w):
    _conflict(w)
    git("tag", "-f", "v1.0", cwd=w.cli.path)


def _pinned_by(tag):
    def given(w):
        _conflict(w)
        w.cli.tag = tag.format(pin=w.cli.pin)
    given.__name__ = f"conflict-pinned-by-{tag}"
    return given


def _our_tag_replaced(gone):
    """A new tag names the pinned commit; the one the manifest records is gone, or names another."""
    def given(w):
        w.policy["source"]["src/cli"] = {"track": "tag"}
        git("tag", "v1.1", w.cli.pin, cwd=w.cli.path)
        git("tag", *(["-d", "v1.0"] if gone else ["-f", "v1.0"]), cwd=w.cli.path)
    given.__name__ = f"our-tag-replaced-and-{'gone' if gone else 'moved'}"
    return given


def _branch_gone(w):
    git("branch", "-m", "main", "trunk", cwd=w.cli.path)


@pytest.mark.parametrize("given, why", [
    (_force_push, "not on its branch"),
    (_force_push_with_a_new_tag, "not on its branch"),
    (_our_tag_deleted, "v1.0 is gone upstream"),
    (_our_tag_moved_off_the_branch, "v1.0 now names"),
    (_our_tag_moved_forward_and_a_conflict, "v1.0 now names"),
    (_pinned_by("v0.9-1-g{pin:.6}"), "is gone upstream"),          # too short to name a commit
    (_pinned_by("v0.9-1-g0000000"), "is gone upstream"),           # another commit's
    (_our_tag_replaced(True), "v1.0 is gone upstream"),
    (_our_tag_replaced(False), "v1.0 now names"),
    (_branch_gone, "couldn't find remote ref"),
], ids=lambda v: v.__name__.strip("_") if callable(v) else v[:12])
def test_a_pin_that_no_longer_stands_stops_the_plan(world, given, why):
    given(world)
    stop = world.run()
    assert isinstance(stop, cli.Stop) and stop.code == "input-unjudged"
    assert "`src/cli`" in stop.observed and why in stop.observed


# ---- a fault of our own tools or policy is never the input's -----------------------------------

def _no_tool(word, code=1):
    def given(w):
        w.calls[word] = (code, "", "broken")
    given.__name__ = f"{word}-{code}"
    return given


def _spent(word):
    def given(w):
        w.spent_at = word
    given.__name__ = f"spent-at-{word}"
    return given


def _token(w):
    w.m.setenv("AUTO_RELEASE_TOKEN", "t")


def _unknown_track(w):
    w.policy["source"]["src/cli"] = {"track": "nightly"}


@pytest.mark.parametrize("given", [
    _no_tool("-c"), _no_tool("venv"), _no_tool("--disable-pip-version-check"),
    _no_tool("--upgrade", 124), _no_tool("--upgrade", 127), _no_tool("--upgrade", -9),
    _spent("--upgrade"), _token,
    _unknown_track], ids=lambda g: g.__name__.strip("_"))
def test_a_broken_tool_in_the_lock_refresh_or_an_unknown_track_stops(world, given):
    given(world)
    stop = world.run()
    assert isinstance(stop, cli.Stop) and stop.code == "input-unjudged"


def _killed_beside_a_conflict(w):
    """The resolver is killed; the second call, which only looks for the cause, finds one."""
    real = w.process
    cause = ("The conflict is caused by:\n    The user requested fixture-core>=2.0\n"
             "    The user requested (constraint) fixture-core==1.0\n")

    def process(argv, cwd=None, timeout=None):
        if "--dry-run" not in argv:
            return real(argv, cwd, timeout)
        return subprocess.CompletedProcess(argv, *((-9, "", "ERROR: ResolutionImpossible")
                                                   if "--quiet" in argv else (1, cause, "")))
    w.process = process


@pytest.mark.parametrize("given", [
    _no_tool("-c"), _no_tool("venv"), _no_tool("init", 128), _no_tool("fetch", 124),
    _no_tool("fetch", -9), _no_tool("--dry-run", 124), _no_tool("--dry-run", -9),
    _killed_beside_a_conflict, _spent("--dry-run"), _token], ids=lambda g: g.__name__.strip("_"))
def test_a_broken_tool_in_the_constraints_check_stops(world, given):
    world.policy["extra"]["lhpc-libraries"]["freeze"] = "no refresh: the constraints check is first"
    given(world)
    stop = world.run()
    assert isinstance(stop, cli.Stop) and stop.stage == "prepare"


# ---- the plan reads `kept` as untrusted --------------------------------------------------------

def _edited_output(m, **change):
    def edit():
        m.setenv("PINS", json.dumps({**json.loads(os.environ["PINS"]), **change}))
    return edit


def test_a_kept_key_the_plan_did_not_find_moving_changes_nothing(world):
    ctx = world.run(between=_edited_output(world.m, kept={"extra.graywolf": "x", "src/none": "y"}))
    assert ctx.att.moved_keys == ["src/cli", "src/good"] and ctx.open_titles() == []


@pytest.mark.parametrize("change, moved", [
    ({"kept": {"src/cli": "```\n# a heading"}}, ["src/good"]),
    ({"locks": {"lhpc-libraries": {"refused": "```\n# a heading"}}}, ["src/cli", "src/good"]),
], ids=["kept", "refused-lock"])
def test_a_text_of_the_pins_job_is_fenced(world, change, moved):
    ctx = world.run(between=_edited_output(world.m, **change))
    assert ctx.att.moved_keys == moved
    assert "````\n```\n# a heading\n````" in world.issues[0]["body"]


@pytest.mark.parametrize("kept", [None, ["src/cli"], "src/cli"])
def test_an_unreadable_kept_field_stops(world, kept):
    stop = world.run(between=_edited_output(world.m, kept=kept))
    assert isinstance(stop, cli.Stop) and stop.code == "pins-job"


# ---- a person's freeze has an issue until its line goes ----------------------------------------

def test_a_persons_freeze_is_reported_until_its_line_is_deleted_and_a_bots_hold_is_not(world):
    world.policy["source"]["src/cli"]["freeze"] = "waits for the field test"
    world.policy["extra"]["meshtastic-web"]["freeze"] = "waits for a new browser"
    world.policy["extra"]["graywolf"].update(freeze="Automatic hold", held_until="9999-01-01")
    ctx = world.run()
    assert ctx.att.moved_keys == ["src/good"]
    assert ctx.open_titles() == ["degraded freeze: extra.meshtastic-web", "degraded freeze: src/cli"]
    body = world.issues[1]["body"]
    assert "waits for the field test" in body and "until the line is deleted" in body


def test_the_freeze_issue_closes_at_the_first_run_without_the_line(world):
    world.issues.append({"number": 1, "title": "degraded freeze: src/cli", "body": "",
                         "labels": ["degraded"], "state": "open"})
    assert world.run().open_titles() == []
