"""A run GitHub has just started is not at once visible: its id 404s for a while after the
dispatch reply named it, and the runs list may not show it yet. Neither lag may read as "no such
run" — that would end a stage that should wait, or start a second writer beside the first.
The fake stands in for GitHub's HTTP answers only; the stage and its reads are the real ones.
"""
from __future__ import annotations

import pytest

from bot import cli
from bot import gh as ghmod
from bot.attempt import Attempt

CAND = "c" * 40
BUILDER = {"id": 4242, "status": "in_progress", "html_url": "https://example.invalid/4242"}


class Dispatched(Exception):
    """A second image builder was started."""


class _ImageGh(ghmod.GitHub):
    """The images repository while `finish` resumes an incomplete image: the tag stands, the
    release is not complete. A builder (4242) is running; the runs list shows it only from list
    round `listed_from` on, and its own id 404s for its first `lag` reads."""

    def __init__(self, listed_from=1, lag=0):
        super().__init__("t")
        self.listed_from, self.lag, self.rounds, self.dispatched = listed_from, lag, 0, []

    def request(self, method, path, body=None, accept="application/vnd.github+json"):
        assert method == "GET", path
        if f"/actions/workflows/{cli.IMAGE_WORKFLOW}/runs?status=" in path:
            if "status=queued" in path:
                self.rounds += 1
            listed = "status=in_progress" in path and self.rounds >= self.listed_from
            return {"workflow_runs": [BUILDER] if listed else []}
        if path == f"/repos/{cli.IMG}/actions/runs/4242":
            if self.lag:
                self.lag -= 1
                raise ghmod.GitHubError(f"GET {path} -> 404: Not Found", status=404)
            return dict(BUILDER)
        raise AssertionError(path)

    def ref(self, repo, ref):
        return "a" * 40                     # the tag exists: this is the resume branch

    def release_by_tag(self, repo, tag):
        return {}                           # not published yet

    def tag_message(self, repo, tag):
        return f"lhpc-commit: {CAND}\n"

    def dispatch(self, repo, workflow, ref, inputs=None):
        self.dispatched.append(workflow)
        raise Dispatched(workflow)


class _Ctx:
    attempt_id = run_id = "100"

    def __init__(self, gh, runs=None):
        self.gh, self.summaries = gh, []
        self.att = Attempt(run_id="100", state="released", version="0.14.0", base_sha="b" * 40,
                           candidate_sha=CAND, branch="pins/0.14.0-100", runs=runs or {})

    def find_attempt(self, wanted=""):
        return 7, self.att

    def save_attempt(self, number, att):
        return number

    def summary(self, text):
        self.summaries.append(text)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(ghmod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(ghmod.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    return now


def test_a_builder_not_yet_listed_is_still_found_and_no_second_one_starts():
    """The first list reads miss a builder started moments ago; a later one shows it."""
    gh = _ImageGh(listed_from=3)
    with pytest.raises(cli.Stop, match="still running"):
        cli.stage_image(_Ctx(gh))
    assert gh.dispatched == [] and gh.rounds == 3


def test_a_recorded_builder_still_running_is_asked_by_its_id_through_its_404_lag():
    gh = _ImageGh(listed_from=10**6, lag=2)
    with pytest.raises(cli.Stop, match="still running") as stop:
        cli.stage_image(_Ctx(gh, runs={"image": {"repo": cli.IMG, "id": 4242}}))
    assert gh.dispatched == [] and "4242" in stop.value.detail


def test_none_running_over_the_whole_lag_starts_the_builder_once(clock):
    gh = _ImageGh(listed_from=10**6)
    with pytest.raises(Dispatched):
        cli.stage_image(_Ctx(gh))
    assert gh.dispatched == [cli.IMAGE_WORKFLOW] and clock[0] == ghmod.RUN_VISIBLE_S


def test_any_other_error_on_a_dispatched_run_raises_at_once(clock):
    """Only a 404 is the lag; a refusal or a server error is not waited out here."""
    class Refusing(_ImageGh):
        def request(self, method, path, body=None, accept="application/vnd.github+json"):
            self.reads = getattr(self, "reads", 0) + 1
            raise ghmod.GitHubError(f"GET {path} -> 403: Resource not accessible", status=403)

    gh = Refusing()
    with pytest.raises(ghmod.GitHubError, match="403") as err:
        gh.dispatched_run(cli.IMG, 4242)
    assert err.value.status == 403 and gh.reads == 1 and clock[0] == 0


class _TagPushed(Exception):
    """The release tag of the images repository was pushed; the build search would start."""


def _image_tag_message(monkeypatch, tmp_path, att) -> str:
    """Drive `stage_image` for a release whose image tag does not exist yet, up to its push, and
    return the annotation of the tag it made."""
    calls = []
    monkeypatch.setattr(cli, "git", lambda *a, **k: calls.append(a) or "")
    (tmp_path / "CHANGELOG.md").write_text("# Changelog\n\n## Unreleased\n")

    class Gh(_ImageGh):
        def ref(self, repo, ref):
            return ""                       # no image tag yet

        def get(self, path):
            raise _TagPushed(path)

    class Ctx(_Ctx):
        def __init__(self):
            super().__init__(Gh())
            self.att = att

        def clone(self, repo, ref="", token=""):
            return tmp_path

    with pytest.raises(_TagPushed):
        cli.stage_image(Ctx())
    (tag,) = [a for a in calls if a[:2] == ("tag", "-a")]
    return tag[tag.index("-m") + 1]


@pytest.mark.parametrize("withheld", [[], ["pc-headless"]])
def test_the_image_tag_names_the_images_a_gate_withheld_and_only_then(monkeypatch, tmp_path,
                                                                      withheld):
    att = Attempt(run_id="100", state="released", version="0.14.0", base_sha="b" * 40,
                  candidate_sha=CAND, branch="pins/0.14.0-100")
    att.withheld = withheld
    message = _image_tag_message(monkeypatch, tmp_path, att)
    assert f"lhpc-commit: {CAND}\n" in message
    assert ("withhold: pc-headless\n" in message) == bool(withheld)
    assert ("withhold:" in message) == bool(withheld)


# What the image publisher writes today for a release, transcribed (image names as the maintainer
# gave them), not built by the code under test. 0.14.0 is only an example version, not that
# release's real asset list.
PI_PAIR_0_14_0 = (
    "lhpc-pi-headless-0.14.0.img.xz", "lhpc-pi-desktop-0.14.0.img.xz",
    "lhpc-pi-headless-0.14.0.img.xz.sha256", "lhpc-pi-desktop-0.14.0.img.xz.sha256",
    "provenance-lite.json", "provenance-desktop.json", "components-pi-headless.txt",
    "components-pi-desktop.txt", "packages-lite.txt", "packages-desktop.txt",
    "slim-report-desktop.txt", "SHA256SUMS", "signature.txt", "AUTO-RELEASE")
ALL_THREE_0_14_0 = (
    *PI_PAIR_0_14_0, "lhpc-pc-headless-0.14.0.img.xz", "lhpc-pc-headless-0.14.0.img.xz.sha256",
    "provenance-pc-headless.json", "components-pc-headless.txt", "packages-pc-headless.txt")
WITHOUT_DESKTOP = [n for n in ALL_THREE_0_14_0 if "desktop" not in n]


@pytest.mark.parametrize("path", ["finish", "fresh"])
@pytest.mark.parametrize("assets, stop", [
    (WITHOUT_DESKTOP, None),                                            # the withheld one absent
    (ALL_THREE_0_14_0, "desktop was withheld by its gate but is published"),   # published anyway
    ([*WITHOUT_DESKTOP, "loraham-lhpc-desktop.img.xz"],                 # ... under its old name
     "not this release's: loraham-lhpc-desktop.img.xz"),
])
def test_a_withheld_image_needs_no_evidence_and_may_not_be_published(monkeypatch, tmp_path,
                                                                     assets, stop, path):
    """A gate withheld the desktop variant. On both ways the stage judges the image — `finish`
    resuming a standing tag, and the weekly run after its own build — the release is complete
    without it, and a release that carries it anyway is not this release's image."""
    class Gh(_ImageGh):
        def ref(self, repo, ref):
            return "a" * 40 if path == "finish" else ""

        def release_by_tag(self, repo, tag):
            return {"draft": False, "assets": [{"name": n} for n in assets]}

    class Ctx(_Ctx):
        def clone(self, repo, ref="", token=""):
            return tmp_path

        def record_run(self, repo, run_id):
            return {"repo": repo, "id": run_id}

    if path == "fresh":                     # a new tag, then the build it started is waited for
        (tmp_path / "CHANGELOG.md").write_text("# Changelog\n\n## Unreleased\n")
        monkeypatch.setattr(cli, "git", lambda *a, **k: "")
        monkeypatch.setattr(cli, "_find_image_run", lambda ctx, tag: 4242)
        monkeypatch.setattr(cli, "_wait", lambda *a, **k: {**BUILDER, "conclusion": "success"})
    ctx = Ctx(Gh(listed_from=10**6))
    ctx.att.withheld = ["desktop"]
    if stop is None:
        assert cli.stage_image(ctx) == 0 and ctx.att.state == "image-published"
    elif path == "finish":
        with pytest.raises(Dispatched):     # not complete: the builder is started again
            cli.stage_image(ctx)
    else:
        with pytest.raises(cli.Stop, match=stop):
            cli.stage_image(ctx)


@pytest.mark.parametrize("path", ["finish", "fresh"])
@pytest.mark.parametrize("assets, withheld, complete", [
    (PI_PAIR_0_14_0, [], False),                # the PC image is owed, and missing
    (PI_PAIR_0_14_0, ["pc-headless"], True),    # its gate withheld it: the Pi pair is the release
    (ALL_THREE_0_14_0, [], True),               # every image with its evidence
])
def test_the_pc_image_is_owed_unless_its_gate_withheld_it(monkeypatch, tmp_path, assets, withheld,
                                                          complete, path):
    """The images release carries the PC image beside the Pi pair. Without it, and with no gate
    verdict that withheld it, the release is not this release's image, on both ways the stage
    judges it: `finish` resuming a standing tag, and the weekly run after its own build."""
    class Gh(_ImageGh):
        def ref(self, repo, ref):
            return "a" * 40 if path == "finish" else ""

        def release_by_tag(self, repo, tag):
            return {"draft": False, "assets": [{"name": n} for n in assets]}

    class Ctx(_Ctx):
        def clone(self, repo, ref="", token=""):
            return tmp_path

        def record_run(self, repo, run_id):
            return {"repo": repo, "id": run_id}

    if path == "fresh":
        (tmp_path / "CHANGELOG.md").write_text("# Changelog\n\n## Unreleased\n")
        monkeypatch.setattr(cli, "git", lambda *a, **k: "")
        monkeypatch.setattr(cli, "_find_image_run", lambda ctx, tag: 4242)
        monkeypatch.setattr(cli, "_wait", lambda *a, **k: {**BUILDER, "conclusion": "success"})
    ctx = Ctx(Gh(listed_from=10**6))
    ctx.att.withheld = withheld
    if complete:
        assert cli.stage_image(ctx) == 0 and ctx.att.state == "image-published"
    elif path == "finish":
        with pytest.raises(Dispatched):     # not complete: the builder is started again
            cli.stage_image(ctx)
    else:
        with pytest.raises(cli.Stop, match="missing lhpc-pc-headless-0.14.0.img.xz"):
            cli.stage_image(ctx)
