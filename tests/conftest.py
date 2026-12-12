"""Every test runs as a job of the release workflow unless it says otherwise: `_report_stop`
files nothing anywhere else (tests/test_one_reporter.py tests both sides)."""
import pytest

from bot import cli


@pytest.fixture(autouse=True)
def _in_the_release_workflow(monkeypatch):
    monkeypatch.setenv("GITHUB_WORKFLOW_REF",
                       f"{cli.BOT}/.github/workflows/{cli.RELEASE_WORKFLOW}@refs/heads/main")


def run_pins_job(ctx, monkeypatch, lhpc=None):
    """The token-free `pins` job before `stage_plan`, as in the workflow: the real `stage_pins`
    on its OWN checkout (another job, another clone) with the same fakes: a copy of `lhpc`, or,
    without one, the ctx's own clone into a work dir of its own. Its one output reaches the plan
    through env (`PINS`, `PINS_RESULT`). Returns that output (JSON)."""
    import shutil
    outs = []
    with monkeypatch.context() as m:
        if lhpc is None:
            m.setattr(ctx, "work", ctx.work.parent / f"{ctx.work.name}-pins-job")
            ctx.work.mkdir()
        else:
            copy = lhpc.parent / f"{lhpc.name}-pins-job"
            shutil.rmtree(copy, ignore_errors=True)
            shutil.copytree(lhpc, copy, symlinks=True)
            m.setattr(ctx, "clone", lambda repo, ref="", token="": copy, raising=False)
        m.setattr(ctx, "out", lambda **kv: outs.append(kv), raising=False)
        assert cli.stage_pins(ctx) == 0
    monkeypatch.setenv("PINS", outs[-1]["pins"])
    monkeypatch.setenv("PINS_RESULT", "success")
    return outs[-1]["pins"]
