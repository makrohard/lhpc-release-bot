"""The downloads that end a run when they fail are tried again after a read's waits: the clones and
fetches, the two reads of the web client's upstream, a run's artifact, the web client's checksum and
the manifests of the policy check."""
from __future__ import annotations

import hashlib
import http.client
import io
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from bot import cli, gh
from tests import policy_covers_manifest as check

WAITS = list(gh.GET_RETRY_WAITS)


@pytest.fixture
def slept(monkeypatch):
    waits = []
    monkeypatch.setattr(gh.time, "sleep", waits.append)      # one `time` module for cli and gh
    return waits


@pytest.fixture
def git_runs(monkeypatch):
    """`git_runs(rc, ...)`: git exits with these codes in turn; returns the commands it was given."""
    def play(*codes):
        calls, left = [], list(codes)

        def run(argv, **kw):
            calls.append((argv[1], kw["timeout"]))
            code = left.pop(0)
            if code == "hangs":
                raise subprocess.TimeoutExpired(argv, kw["timeout"])
            return subprocess.CompletedProcess(argv, code, "abc\trefs/heads/main\n", "broke off")
        monkeypatch.setattr(cli.subprocess, "run", run)
        return calls
    return play


def _ctx(tmp_path):
    ctx = cli.Ctx.__new__(cli.Ctx)
    ctx.work, ctx.token = tmp_path, ""
    return ctx


def test_a_clone_that_breaks_off_is_tried_again(git_runs, slept, tmp_path):
    calls = git_runs(128, 128, 0, 0, 0, 0)
    assert _ctx(tmp_path).clone("o/r") == tmp_path / "r"
    assert [first for first, _ in calls] == ["clone"] * 3 + ["-c", "config", "config"]
    assert slept == WAITS[:2]


def test_a_clone_that_keeps_failing_ends_with_its_error(git_runs, slept, tmp_path):
    git_runs(*[128] * 4)
    with pytest.raises(RuntimeError, match="broke off"):
        _ctx(tmp_path).clone("o/r")
    assert slept == WAITS


def test_a_failed_checkout_is_not_a_download(git_runs, slept, tmp_path):
    git_runs(0, 1)
    with pytest.raises(RuntimeError, match="broke off"):
        _ctx(tmp_path).clone("o/r")
    assert slept == []


def test_the_web_upstream_read_is_tried_again_within_its_own_limit(git_runs, slept):
    calls = git_runs(128, 0)
    assert cli._ls_remote("refs/heads/main") == "abc\trefs/heads/main"
    assert calls == [("ls-remote", 120)] * 2 and slept == WAITS[:1]


def test_a_git_that_gave_no_answer_is_not_run_again(git_runs, slept):
    git_runs("hangs", 0)
    with pytest.raises(RuntimeError, match="no answer within 120 s"):
        cli._ls_remote("refs/heads/main")
    assert slept == []


def test_the_policy_check_reads_the_manifests_again(monkeypatch, slept):
    text, failed = (check.Path(check.__file__).parent / "manifest_pip_pins.toml").read_text(), set()

    def fetch(url):
        if url not in failed:
            failed.add(url)
            raise urllib.error.URLError("connection reset")
        return text
    monkeypatch.setattr(check, "_fetch", fetch)
    monkeypatch.setattr(check.sys, "argv", ["policy_covers_manifest"])
    check.main()
    assert failed == {check.MANIFEST, check.DEV_MANIFEST} and slept == WAITS[:1] * 2


def test_an_answer_that_says_no_is_not_asked_for_again(slept):
    def gone(_what):
        raise urllib.error.HTTPError("u", 404, "Not Found", None, None)
    with pytest.raises(urllib.error.HTTPError):
        gh.with_retries(gone, "x")
    assert slept == []


def test_every_clone_and_fetch_of_a_stage_has_the_waits():
    calls = re.findall(r'\bgit\("(?:clone|fetch|ls-remote)".*', Path(cli.__file__).read_text())
    assert len(calls) >= 4 and [c for c in calls if "waits=GET_RETRY_WAITS" not in c] == []


@pytest.fixture
def storage(monkeypatch):
    """`storage(answer, ...)`: what the signed URLs serve in turn (bytes or an error). Returns the
    signed URLs asked for; each question to the API names a new one. A credential is refused."""
    def play(*answers):
        asked, left = [], list(answers)

        class Api:
            def open(self, req, timeout):
                assert req.get_header("Authorization") == "Bearer t"
                to = {"Location": f"https://storage/{len(asked) + 1}"}
                raise urllib.error.HTTPError(req.full_url, 302, "Found", to, None)

        def urlopen(req, timeout):
            assert not req.has_header("Authorization")
            asked.append(req.full_url)
            answer = left.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return io.BytesIO(answer)
        monkeypatch.setattr(urllib.request, "build_opener", lambda *_a: Api())
        monkeypatch.setattr(urllib.request, "urlopen", urlopen)
        return asked
    return play


def _artifact(monkeypatch):
    g = gh.GitHub("t")
    monkeypatch.setattr(g, "get", lambda _path: {"artifacts": [{"name": "out"}]})
    monkeypatch.setattr(g, "_judged_artifact",
                        lambda *_a: {"archive_download_url": "https://api/zip"})
    return g.artifact("o/r", 1, "out", 1)


def test_an_artifact_that_breaks_off_is_asked_for_again_with_a_new_signed_url(
        monkeypatch, storage, slept):
    asked = storage(http.client.IncompleteRead(b"PK", 9), urllib.error.URLError("reset"), b"PK-zip")
    assert _artifact(monkeypatch) == b"PK-zip"
    assert asked == [f"https://storage/{n}" for n in (1, 2, 3)] and slept == WAITS[:2]


def test_an_artifact_the_storage_refuses_is_not_asked_for_again(monkeypatch, storage, slept):
    storage(urllib.error.HTTPError("https://storage/1", 403, "Forbidden", None, None))
    with pytest.raises(gh.GitHubError, match="-> 403"):
        _artifact(monkeypatch)
    assert slept == []


def test_a_cut_web_client_gives_no_checksum(monkeypatch, slept):
    whole, bodies = b"the web client", [b"the web", b"the web client"]

    def urlopen(_url, timeout):
        r = io.BytesIO(bodies.pop(0))
        r.headers = {"Content-Length": str(len(whole))}
        return r
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    assert (gh.with_retries(cli._meshtastic_web_sha, "2.8.0") == hashlib.sha256(whole).hexdigest()
            and slept == WAITS[:1])
