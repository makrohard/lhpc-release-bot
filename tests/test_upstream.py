"""Which upstream commit this bot is allowed to move a pin to — and when it must refuse.

Every case here is a way a pin could move to something nobody proved: a prerelease, a tag that
left the branch, a rewritten history, an orphaned pin. The remote is a fake, so the rules are
tested rather than GitHub.
"""
from __future__ import annotations

import http.client
import io
import pathlib

import pytest

from bot.manifest import Source
from bot.upstream import (
    Finding,
    Remote,
    examine,
    examine_extra,
    load_policy,
    newest_version_tag,
    policy_gaps,
    unpaired,
)


class FakeRemote:
    """A branch as a straight line of commits, plus tags and releases on it."""

    def __init__(self, line, tags=None, releases=None, side=None):
        self.line = list(line)
        self.tag_map = dict(tags or {})
        self.releases = list(releases or [])
        # A side branch: commits that descend from a point on the line but are not ON it.
        self.side = dict(side or {})       # sha -> the line commit it forked from

    def branch_tip(self, remote, branch):
        return self.line[-1]

    def tags(self, remote, branch):
        return list(self.tag_map)

    def commit_of_tag(self, remote, branch, tag):
        return self.tag_map[tag]

    def is_ancestor(self, remote, branch, a, b):
        if b in self.side:                      # only its fork point precedes a side commit
            return a in self.line and self.line.index(a) <= self.line.index(self.side[b])
        if a in self.side or a not in self.line or b not in self.line:
            return False
        return self.line.index(a) <= self.line.index(b)

    def describe(self, remote, branch, sha):
        return f"g{sha[:7]}"

    def latest_release(self, repo):
        return self.releases[0] if self.releases else {}

    def latest_pypi(self, package):
        return "9.9.9"


def src(pin, **kw):
    return Source(path=kw.get("path", "src/thing"), pin=pin, tag=kw.get("tag", ""),
                  remote=kw.get("remote", "https://github.com/o/r.git"),
                  branch=kw.get("branch", "main"), consumers=("thing",))


A, B, C = "a" * 40, "b" * 40, "c" * 40
OFF = "d" * 40


def test_newest_version_tag_ignores_snapshots_and_prereleases():
    tags = ["v1.2", "v2.7.26.54e0d8d", "1.5.2", "1.8.2-pre", "v112", "nightly"]
    assert newest_version_tag(tags) == "v112"
    assert newest_version_tag(["1.5.1", "1.5.2", "1.4.9"]) == "1.5.2"
    assert newest_version_tag(["nightly", "latest"]) == ""


def test_tip_tracking_moves_forward_only():
    r = FakeRemote([A, B, C])
    f = examine(src(A), {"track": "tip"}, r)
    assert f.status == "move" and f.candidate == C


def test_a_pin_already_at_the_tip_is_not_a_move():
    r = FakeRemote([A, B, C])
    assert examine(src(C), {"track": "tip"}, r).status == "at-pin"


def test_a_rewritten_history_is_a_fault_not_a_move():
    """The pin is no longer on the branch: a force-push orphaned it. Building a release on a
    commit nobody can fetch is exactly what CI's pin validation exists to stop."""
    r = FakeRemote([B, C])                       # A is gone
    f = examine(src(A), {"track": "tip"}, r)
    assert f.status == "fault" and "not on its branch" in f.detail


def test_a_candidate_that_is_not_a_descendant_keeps_the_pin():
    f = examine(src(C), {"track": "tag"}, FakeRemote([A, B, C], tags={"v1.0": A}))
    assert f.status == "skipped" and "descendant" in f.detail and "pin kept" in f.detail


def test_a_tag_on_a_side_branch_is_no_move_even_though_it_descends_from_the_pin():
    """The candidate is a real descendant of the pin, so the first guard passes — but it is not
    on the branch the manifest declares, and installing it would install something the declared
    branch never carried."""
    r = FakeRemote([A, B, C], tags={"v2.0": OFF}, side={OFF: A})
    f = examine(src(A), {"track": "tag"}, r)
    assert f.status == "skipped" and "not on the declared branch" in f.detail


def test_release_tracking_uses_the_newest_non_prerelease():
    r = FakeRemote([A, B, C], tags={"v2.7.26": B, "v2.8.0": C},
                   releases=[{"tag": "v2.7.26"}])
    f = examine(src(A), {"track": "release"}, r)
    assert f.status == "move" and f.candidate == B and f.tag == "v2.7.26"


def test_no_release_at_all_keeps_the_pin_never_a_silent_tip_move():
    r = FakeRemote([A, B, C], releases=[])
    assert examine(src(A), {"track": "release"}, r).status == "skipped"


def test_manual_reports_movement_without_moving():
    r = FakeRemote([A, B, C])
    f = examine(src(A), {"track": "manual", "why": "needs a radio"}, r)
    assert f.status == "manual" and not f.moves
    assert "needs a radio" in f.detail and "has moved" in f.detail


def test_the_meshtastic_firmware_pin_is_reported_never_moved():
    # the live policy: the firmware pin (a develop pre-release, proved on hardware) moves only by hand
    from pathlib import Path

    from bot.upstream import load_policy
    rule = load_policy(Path(__file__).resolve().parents[1] / "policy.toml")["source"]["src/meshtastic-firmware"]
    assert rule["track"] == "manual"
    f = examine(src(A), rule, FakeRemote([A, B, C]))
    assert f.status == "manual" and not f.moves


def test_an_unknown_track_is_a_fault():
    assert examine(src(A), {"track": "whatever"}, FakeRemote([A])).status == "fault"


def test_policy_must_cover_exactly_the_pinned_sources():
    policy = {"source": {"src/a": {}, "src/gone": {}}}
    gaps = policy_gaps(policy, ["src/a", "src/new"])
    assert any("src/new" in g and "absent from policy" in g for g in gaps)
    assert any("src/gone" in g and "no longer pinned" in g for g in gaps)
    assert policy_gaps({"source": {"src/a": {}}}, ["src/a"]) == []


def test_an_extra_input_marked_manual_is_reported_not_moved():
    f = examine_extra("meshtastic-cli", {"kind": "pypi", "package": "meshtastic",
                                         "track": "manual", "why": "by hand"},
                      "2.7.11", FakeRemote([A]))
    assert f.status == "manual" and f.candidate == "9.9.9" and not f.moves


def test_an_extra_release_input_moves_when_it_tracks_releases():
    f = examine_extra("graywolf", {"kind": "github-release", "repo": "o/r",
                                   "track": "release"}, "0.14.12",
                      FakeRemote([A], releases=[{"tag": "v0.14.13"}]))
    assert f.status == "move" and f.candidate == "0.14.13"


@pytest.mark.parametrize("installed, pypi, tags, held, kept", [
    ("1.0", "1.1", {"1.0": A, "v1.1": B}, "", {}),
    ("1.1", "1.1", {"1.0": A, "v1.1": B}, "", {}),
    ("1.0", "1.0", {"1.0": A}, "", {}),
    ("1.0", "1.1", {"1.0": A}, "", {"extra.sbapp": "whose version would be 1.0"}),
    ("1.0", "1.1", {"1.0": A, "1.1": A}, "", {"extra.sbapp": "whose version would be 1.0"}),
    ("1.0", "1.0", {"1.0": A, "1.1": B}, "", {"src/sideband": "whose version would be 1.0"}),
    ("1.0", "1.2", {"1.0": A, "1.1": B}, "",
     {"extra.sbapp": "whose version would be 1.1", "src/sideband": "whose version would be 1.2"}),
    ("1.0", "", {"1.0": A, "1.1": B}, "", {"src/sideband": "cannot move in this run (skipped)"}),
    ("1.0", "1.1", {"1.0": A, "1.1": B}, "app", {"src/sideband": "cannot move in this run (frozen)"}),
    ("1.0", "1.1", {"1.0": A, "1.1": B}, "src", {"extra.sbapp": "cannot move in this run (frozen)"}),
    ("1.0", "1.1", RuntimeError("HTTP Error 502"), "",
     {"extra.sbapp": "cannot move in this run (skipped)"}),
    ("1.0", "1.1", None, "", {"extra.sbapp": "which main does not pin yet"}),
    ("1.1", "1.1", None, "", {}),
], ids=["both-move", "app-there-already", "nothing-new", "only-pypi", "two-tags-on-the-pin",
        "only-the-tag", "different-versions", "app-unreadable", "app-held", "checkout-held",
        "checkout-unreadable", "checkout-only-on-dev",
        "nothing-new-and-checkout-only-on-dev"])
def test_an_app_and_its_checkout_move_only_as_a_pair(installed, pypi, tags, held, kept):
    """With the real policy's entry of the Sideband app."""
    rule = load_policy(pathlib.Path(__file__).parents[1] / "policy.toml")["extra"]["sbapp"]
    remote = FakeRemote([A, B], tags=tags if isinstance(tags, dict) else {})
    remote.latest_pypi = lambda package: pypi
    if isinstance(tags, Exception):
        def unreadable(*_):
            raise tags
        remote.tags = unreadable
    hold = {"freeze": "broken"}
    found = [examine_extra("sbapp", {**rule, **(hold if held == "app" else {})}, installed, remote)]
    if tags is not None:                        # else the manifest has no checkout
        found.append(examine(src(A, path="src/sideband", tag="1.0"),
                             {"track": "tag", **(hold if held == "src" else {})}, remote))
    got = unpaired(found, {"other": {"kind": "pypi"}, "sbapp": rule})
    assert got.keys() == kept.keys()
    assert all(why in got[key] for key, why in kept.items())


def test_a_pair_with_a_source_the_policy_does_not_name_is_a_gap():
    policy = {"source": {"src/a": {}}, "extra": {"x": {}, "app": {"with": "src/gone"}}}
    assert policy_gaps(policy, ["src/a"]) == [
        "extra.app: `with` names src/gone, which has no rule in policy.toml"]


def test_an_older_release_than_the_pin_keeps_the_pin():
    """GitHub lists releases newest-CREATED first, so a hotfix cut on an older line after a
    newer major is the first non-draft entry. The pin is kept, as for a git candidate that does not
    descend from it: never a downgrade written into the manifest as an ordinary move."""
    f = examine_extra("graywolf", {"kind": "github-release", "repo": "o/r",
                                   "track": "release"}, "0.15.0",
                      FakeRemote([A], releases=[{"tag": "v0.14.13"}]))
    assert f.status == "skipped" and not f.moves
    assert "behind the pinned 0.15.0" in f.detail


def test_a_version_that_cannot_be_ordered_keeps_the_pin():
    """A pin the bot cannot compare is a pin it must not move on its own."""
    f = examine_extra("graywolf", {"kind": "github-release", "repo": "o/r",
                                   "track": "release"}, "0.14.12",
                      FakeRemote([A], releases=[{"tag": "nightly"}]))
    assert f.status == "skipped" and "not a dotted numeric version" in f.detail


def test_a_newer_release_is_still_an_ordinary_move():
    f = examine_extra("graywolf", {"kind": "github-release", "repo": "o/r",
                                   "track": "release"}, "0.14.13",
                      FakeRemote([A], releases=[{"tag": "v0.15.0"}]))
    assert f.status == "move" and f.candidate == "0.15.0"


NODE = '{"version":"v27.0.0-alpha.0.4.0"},{"version":"v24.9.0"},{"version":"v24.24.0"},{"version":"v24.21.0"}'
JDK = '"jdk-21+35", "jdk-21.0.13+9", "jdk-21.0.13.1+2", "jdk-21.0.9+10"'
OLD, NEW, ONE_ARCH = (f"sha256:{c * 64}" for c in "123")
HUB = (f'"images":[{{"architecture":"amd64","digest":"{ONE_ARCH}"}}],"media_type":"application/'
       f'vnd.oci.image.index.v1+json","content_type":"image","digest":"{NEW}"}}')
BASES = '<a href="20261217-2695/"><a href="20261123-2671/"><a href="daily/"><a href="latest/">'
CONTAINER = f"  CONTAINER_IMAGE: ${{{{ x && 'ubuntu@{ONE_ARCH}' || 'debian@{{}}' }}}}"


@pytest.mark.parametrize("entry, ours, page, now, newest", [
    ("node", "NODE_VERSION=v24.21.0", NODE, "24.21.0", "24.24.0"),
    ("node", "NODE_VERSION=v24.24.0", NODE, "24.24.0", ""),
    ("node", "NODE_VERSION=v24.25.0", NODE, "24.25.0", ""),
    ("jdk", "JDK_VERSION=21.0.13+9", JDK, "21.0.13+9", "21.0.13.1+2"),
    ("jdk", "JDK_VERSION=21.0.13.1+2", JDK, "21.0.13.1+2", ""),
    ("jdk", "JDK_VERSION=21.0.13+9", '"jdk-21.0.13+9", "jdk-21.0.13+11"', "21.0.13+9", "21.0.13+11"),
    ("build-container", CONTAINER.replace("{}", OLD), HUB, OLD, NEW),
    ("build-container", CONTAINER.replace("{}", NEW), HUB, NEW, ""),
    ("build-container", CONTAINER.replace("{}", NEW), HUB.replace(NEW, OLD), NEW, OLD),
    ("pc-image-base", "BASE_URL=https://h/cloud/trixie/20261123-2671/x-20261123-2671.qcow2", BASES,
     "20261123-2671", "20261217-2695"),
    ("qemu-esp", 'QEMU_TAG="esp-develop-9.2.2-20260417"', "esp-develop-9.2.2-20261109",
     "esp-develop-9.2.2-20260417", "esp-develop-9.2.2-20261109"),
    ("qemu-esp", 'QEMU_TAG="esp-develop-20220919"', "esp-develop-9.2.2-20261109",
     "esp-develop-20220919", "esp-develop-9.2.2-20261109"),
    ("node", "NODE_VERSION=v24.21.0", "<html>", "24.21.0", "no version found at https://nodejs.org"),
    ("node", "renamed=1", NODE, "", "no pin found in https://raw.githubusercontent.com"),
    ("node", "NODE_VERSION=v24.21.0", RuntimeError("cannot read it: 403"), "24.21.0", "cannot read it: 403"),
    ("node", RuntimeError("cannot read ours: 404"), NODE, "", "cannot read ours: 404"),
    ("qemu-esp", 'QEMU_TAG="x"', "", "x", "no version found at espressif/qemu"),
])
def test_a_builders_pin_is_compared_with_upstreams_page_and_never_moves(entry, ours, page, now, newest):
    """The real policy entries over pieces of the real files and pages."""
    rule = load_policy(pathlib.Path(__file__).parents[1] / "policy.toml")["extra"][entry]
    remote = FakeRemote([A], releases=[{"tag": page}])

    def read(url):
        said = f"# a script\n{ours}\n" if url == rule["file"] and isinstance(ours, str) else (
            ours if url == rule["file"] else page)
        if isinstance(said, Exception):
            raise said
        return said
    remote.page = read
    f = examine_extra(entry, rule, "", remote)
    assert f.current == now
    if newest.startswith(("no ", "cannot ")):
        assert f.status == "manual" and f"not read this time ({newest}" in f.detail
    elif newest:
        assert (f.status, f.candidate) == ("manual", newest) and "a newer version exists" in f.detail
    else:
        assert f.status == "at-pin"


@pytest.mark.parametrize("ours, theirs", [
    (ConnectionResetError(104, "reset"), b""), (http.client.IncompleteRead(b"x"), b""), (b"\xff", b""),
    *((b'NODE_VERSION=v24.21.0\nQEMU_TAG="24.21.0"\n', theirs) for theirs in (
        http.client.IncompleteRead(b"[{"), b'{"message": "not available"}', b"null"))],
    ids=["reset", "cut-off", "no-text", "their-page-cut-off", "a-message", "null"])
@pytest.mark.parametrize("entry", ["node", "qemu-esp"])
def test_a_page_that_breaks_off_is_only_not_read(tmp_path, monkeypatch, entry, ours, theirs):
    """Through the real reads of a page and of the releases."""
    rule = load_policy(pathlib.Path(__file__).parents[1] / "policy.toml")["extra"][entry]

    def urlopen(req, timeout):
        said = ours if req.full_url == rule["file"] else theirs
        if isinstance(said, Exception):
            raise said
        return io.BytesIO(said)
    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    f = examine_extra(entry, rule, "", Remote(tmp_path))
    assert f.status == "manual" and "not read this time (" in f.detail
    assert f.current == ("24.21.0" if theirs else "")      # ours is reported when only theirs is unread


@pytest.mark.parametrize("said", [
    http.client.IncompleteRead(b"{"),
    http.client.RemoteDisconnected("Remote end closed connection without response")])
@pytest.mark.parametrize("rule", [{"kind": "pypi", "package": "p"},
                                  {"kind": "github-release", "repo": "o/r"}], ids=["pypi", "release"])
def test_an_answer_that_breaks_off_keeps_the_pin_for_this_run(tmp_path, monkeypatch, rule, said):
    def urlopen(req, timeout):
        raise said
    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    f = examine_extra("x", {**rule, "track": "release"}, "1.0.0", Remote(tmp_path))
    assert f.status == "skipped" and "not reachable this run, pin kept" in f.detail


PYPI, RELEASE = {"kind": "pypi", "package": "p"}, {"kind": "github-release", "repo": "o/r"}


@pytest.mark.parametrize("rule, said", [
    *((PYPI, said) for said in (b"null", b'{"info": null}', b'{"info": {"version": null}}',
                                b'{"info": {"version": 123}}', b'{"info": {"version": ""}}')),
    *((RELEASE, said) for said in (b"null", b"{}", b'{"message": "not available"}', b'["v1"]', b"[{}]",
                                   b'[{"tag_name": 123}]'))])
def test_an_answer_of_another_shape_is_a_fault_for_an_input_that_moves(tmp_path, monkeypatch, rule, said):
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout: io.BytesIO(said))
    f = examine_extra("x", {**rule, "track": "release"}, "1.0.0", Remote(tmp_path))
    assert f.status == "fault" and f.detail.startswith("cannot read ")


def test_a_repository_without_a_release_keeps_the_pin(tmp_path, monkeypatch):
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout: io.BytesIO(b"[]"))
    f = examine_extra("x", {**RELEASE, "track": "release"}, "1.0.0", Remote(tmp_path))
    assert f.status == "skipped" and "published nothing" in f.detail


@pytest.mark.parametrize("status", ["at-pin", "manual", "fault"])
def test_only_a_move_is_a_move(status):
    assert not Finding(key="k", track="tip", status=status).moves


def test_a_fork_carry_branch_is_tracked_at_its_tip_until_it_is_rebased(tmp_path):
    """The temporary MeshCom carry: the manifest points at a FORK and a NON-default branch
    (`lhpc-speed` = upstream `dev` + our patches). Real git, because the behaviour is git's: the
    real Remote must fetch that branch from that remote, a refresh that MERGES upstream is an
    ordinary forward move, and a refresh that REBASES leaves the pin off the branch — a fault,
    which stops the run. policy.toml's why for src/MeshCom-Firmware depends on exactly this."""
    import subprocess

    from bot.upstream import Remote

    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}

    def git(repo, *args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                              text=True, env=env).stdout.strip()

    def commit(repo, name):
        (repo / name).write_text(name)
        git(repo, "add", name)
        git(repo, "commit", "-q", "-m", name)
        return git(repo, "rev-parse", "HEAD")

    up, fork = tmp_path / "up", tmp_path / "fork"
    up.mkdir()
    git(up, "init", "-q", "-b", "dev")
    commit(up, "u1")
    subprocess.run(["git", "clone", "-q", str(up), str(fork)], check=True, env=env)
    git(fork, "checkout", "-q", "-b", "lhpc-speed")
    pin = commit(fork, "speed-patch")               # the carried patch, pinned by the manifest
    source = src(pin, remote=f"file://{fork}", branch="lhpc-speed", path="src/MeshCom-Firmware")

    def judge(label):
        return examine(source, {"track": "tip"}, Remote(tmp_path / f"work-{label}"))

    commit(up, "u2")                                # upstream moves on

    git(fork, "fetch", "-q", "origin", "dev")      # forward refresh: MERGE upstream dev
    git(fork, "merge", "-q", "--no-edit", "origin/dev")
    merged = git(fork, "rev-parse", "HEAD")
    f = judge("merge")
    assert (f.status, f.candidate) == ("move", merged)

    git(fork, "reset", "-q", "--hard", pin)        # the same refresh done as a REBASE
    git(fork, "rebase", "-q", "origin/dev")
    assert git(fork, "rev-parse", "HEAD") != pin
    f = judge("rebase")
    assert f.status == "fault" and not f.moves


class _Unreadable(FakeRemote):
    def __init__(self, said):
        super().__init__([A])
        self.said = said

    def branch_tip(self, remote, branch):
        raise RuntimeError(self.said)

    def latest_pypi(self, package):
        raise RuntimeError(self.said)


@pytest.mark.parametrize("said, status", [
    ("git -C x fetch -q --tags origin main: fatal: unable to access 'https://h/': "
     "Could not resolve host: h", "skipped"),
    ("cannot read PyPI p: <urlopen error [Errno -3] Temporary failure in name resolution>",
     "skipped"),
    ("git -C x fetch -q --tags origin main: fatal: couldn't find remote ref main", "fault"),
    ("cannot read releases of o/r: HTTP Error 404: Not Found", "fault"),
])
def test_an_unreachable_upstream_is_skipped_and_any_other_read_failure_is_a_fault(said, status):
    # A remote nobody could reach keeps its pin for this run; a remote that ANSWERED with
    # something wrong (no such branch, no such repository) still stops the release.
    git_source = examine(src(A), {"track": "tip"}, _Unreadable(said))
    pypi_extra = examine_extra("cli", {"kind": "pypi", "package": "p", "track": "release"},
                               "1.0.0", _Unreadable(said))
    assert (git_source.status, pypi_extra.status) == (status, status)
    assert not git_source.moves and not pypi_extra.moves


# ---- a rule for a source dev pins and main not yet (a new source's rule lands first) ----

def test_a_rule_for_a_source_only_dev_pins_is_not_stale():
    policy = {"source": {"src/a": {}, "src/new": {"track": "manual", "why": "moves by hand"}}}
    assert policy_gaps(policy, ["src/a"], ["src/a", "src/new"]) == []


def test_a_rule_pinned_neither_on_main_nor_on_dev_still_stops():
    policy = {"source": {"src/a": {}, "src/gone": {}}}
    gaps = policy_gaps(policy, ["src/a"], ["src/a"])
    assert gaps == ["src/gone: in policy.toml, no longer pinned in the manifest"]


def test_dev_never_excuses_a_source_main_pins_without_a_rule():
    gaps = policy_gaps({"source": {"src/a": {}}}, ["src/a", "src/new"], ["src/a", "src/new"])
    assert gaps == ["src/new: pinned in the manifest, absent from policy.toml"]


# ---- a rate-limited release read is skipped for the week; any other refusal is a fault ----

class _ApiRemote(FakeRemote):
    """The git side faked, the release read REAL (`Remote.latest_release`) over a fake urlopen."""
    token = ""                  # no credential: the request goes out without one

    def latest_release(self, repo):
        from bot.upstream import Remote
        return Remote.latest_release(self, repo)


def _refused(monkeypatch, code, **headers):
    import email.message
    import io
    import urllib.error

    from bot import upstream as up
    msg = email.message.Message()
    for k, v in headers.items():
        msg[k.replace("_", "-")] = v

    def urlopen(req, timeout):
        raise urllib.error.HTTPError(req.full_url, code, "Forbidden", msg, io.BytesIO(b""))
    monkeypatch.setattr(up.urllib.request, "urlopen", urlopen)    # the fake: no network


@pytest.mark.parametrize("code,headers,status", [
    (403, {"x_ratelimit_remaining": "0"}, "skipped"), (429, {}, "skipped"),
    (403, {}, "fault"), (404, {}, "fault")],
    ids=["403-rate-limit", "429", "403-permission", "404"])
def test_a_rate_limited_release_read_skips_the_source_and_a_refusal_is_a_fault(
        monkeypatch, code, headers, status):
    """A rate-limited response skips the source. An ordinary refusal is a fault."""
    _refused(monkeypatch, code, **headers)
    remote = _ApiRemote([A, B], tags={"v1.0.0": B})
    git = examine(src(A), {"track": "release"}, remote)
    extra = examine_extra("graywolf", {"kind": "github-release", "repo": "o/r",
                                       "track": "release"}, "0.14.12", remote)
    assert (git.status, extra.status) == (status, status)
