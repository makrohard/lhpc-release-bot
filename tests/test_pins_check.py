"""LHPC's Python pins, checked by the `pins` job (bot/pins_check.py).

A moved checkout installed against `{asset}/<name>-constraints.txt` is resolved against that
file with pip's own resolver before anything is pushed. The resolver itself is real here: pip
with `--no-index --find-links` over wheels built in the test, so no network.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot import pins_check as pc
from tests.conftest import run_pins_job

SHA = "c" * 40

MANIFEST = '''
[[stack]]
id = "meshcore"

  [[stack.component]]
  id = "cli"
    build_steps = [
      {{ argv = [".venv/bin/pip", "install", "--prefer-binary", "-c", "{{asset}}/cli-constraints.txt", "."] }},
    ]
    [stack.component.source]
    path = "src/cli"
    pin_commit = "{a}"
    remote = "https://example.invalid/cli.git"

  [[stack.component]]
  id = "webui"
    build_steps = [
      {{ argv = ["backend/.venv/bin/pip", "install", "-c", "{{asset}}/webui-constraints.txt", "./backend"] }},
    ]
    [stack.component.source]
    path = "src/webui"
    pin_commit = "{a}"
    remote = "https://example.invalid/webui.git"

  [[stack.component]]
  id = "node"
    build_steps = [
      {{ argv = [".venv/bin/pip", "install", "."] }},
      {{ argv = [".venv/bin/pip", "install", "-c", "{{asset}}/repeater-constraints.txt", "pyyaml", "psutil"] }},
      {{ argv = [".venv/bin/pip", "install", "--no-deps", "--no-build-isolation", "{{runtime}}/src/repeater"] }},
    ]
    [stack.component.source]
    path = "src/core"
    pin_commit = "{a}"
    remote = "https://example.invalid/core.git"

  [[stack.component]]
  id = "chat"
    build_steps = [
      {{ argv = [".venv/bin/pip", "install", "-c", ".venv/lhpc-rns-constraint.txt", "--constraint", "{{asset}}/chat-constraints.txt", "aiohttp", "rns"] }},
    ]
    [stack.component.source]
    path = "src/chat"
    pin_commit = "{a}"
    remote = "https://example.invalid/chat.git"

  [[stack.component]]
  id = "repeater-src"
    [stack.component.source]
    path = "src/repeater"
    pin_commit = "{a}"
    remote = "https://example.invalid/repeater.git"

  [[stack.component]]
  id = "plain"
  build_steps = [ {{ argv = [".venv/bin/pip", "install", "."] }} ]
    [stack.component.source]
    path = "src/plain"
    pin_commit = "{a}"
    remote = "https://example.invalid/plain.git"
'''.format(a="a" * 40)


def _moved(*paths):
    return [SimpleNamespace(key=p, candidate=SHA, remote=f"https://example.invalid/{p}.git")
            for p in paths]


# ---- which checkouts a constraints file governs (read from the manifest) -----------------------

def test_the_governed_checkouts_are_read_from_the_manifest():
    got = {(g.component, g.checkout, g.subdir, g.names, g.constraints)
           for g in pc.governed(MANIFEST)}
    assert got == {
        ("cli", "src/cli", "", (), "cli-constraints.txt"),
        ("webui", "src/webui", "backend", (), "webui-constraints.txt"),
        # a named list governs its component's own source AND the checkout the component
        # installs from {runtime}/src (the repeater, `--no-deps` beside it)
        ("node", "src/core", "", ("pyyaml", "psutil"), "repeater-constraints.txt"),
        ("node", "src/repeater", "", ("pyyaml", "psutil"), "repeater-constraints.txt"),
        # its own file is the SECOND constraint, spelled `--constraint` (the first, `-c`, holds pip to
        # the node's wheel): still governed
        ("chat", "src/chat", "", ("aiohttp", "rns"), "chat-constraints.txt"),
    }


# ---- what a checkout declares (statically) --------------------------------------------------

def test_pep621_dependencies_minus_direct_urls(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\ndependencies = ["meshcore >= 2.3.15", '
        '"core @ git+https://example.invalid/core.git@dev ; sys_platform == \'linux\'", '
        '"pyyaml>=6 ; python_version >= \'3.11\'"]\n')
    (tmp_path / "requirements.txt").write_text("ignored==1\n")
    assert pc.declared(tmp_path, ()) == ["meshcore>=2.3.15",              # as our code writes it
                                         "pyyaml>=6; python_version >= '3.11'"]


def test_requirements_txt_when_there_is_no_project_table_and_a_named_list_restricts(tmp_path):
    (tmp_path / "setup.py").write_text("from cx_Freeze import setup\n")   # no deps declared here
    (tmp_path / "requirements.txt").write_text(
        "# the app\naiohttp>=3.13.3\ncx_freeze>=7.0.0\nPeewee>=3.18.1,<4.0.0\n")
    assert pc.declared(tmp_path, ("aiohttp", "peewee", "rns")) == [
        "aiohttp>=3.13.3", "Peewee>=3.18.1,<4.0.0", "rns"]


@pytest.mark.parametrize("bad", [
    ("pyproject.toml", b'[project\nname = "x"\n'),                                # not TOML
    ("pyproject.toml", b'[project]\ndependencies = "meshcore>=2"\n'),             # not a list
    ("pyproject.toml", b"\xff\xfe not text"),                                     # not UTF-8
    ("requirements.txt", b"\xff\xfe not text"),
], ids=["toml", "not-a-list", "pyproject-bytes", "requirements-bytes"])
def test_unreadable_metadata_is_the_checks_own_failure(tmp_path, bad):
    (tmp_path / bad[0]).write_bytes(bad[1])
    with pytest.raises(pc.InputFailed, match="`src/x` cccc"):
        pc.declared(tmp_path, (), "`src/x` cccc")


@pytest.mark.parametrize("line", ["-r floor.txt", "-rfloor.txt", "--requirement=floor.txt", "-c pins.txt",
                                  "-cpins.txt", "--requiremen=floor.txt", "--req floor.txt",
                                  "--constr=pins.txt", "-e .", "--index-ur=https://x.invalid",
                                  "--pre -r floor.txt", "--index-url https://x.invalid -r floor.txt",
                                  "-i -r floor.txt", '--pre "-r" floor.txt', "--pre '-rfloor.txt'",
                                  "--index-url https://x.invalid/simple", "-i https://x.invalid",
                                  "--extra-index-url=https://y.invalid", "--no-index", "-f wheels",
                                  "--find-links wheels", "--trusted-host x.invalid", "--pre",
                                  "--prefer-binary", "--only-binary :all:", "--no-binary :all:"])
def test_an_unread_option_line_is_the_checks_own_failure_not_dropped(tmp_path, line):
    # an include's floors would be skipped, so the check could pass unread; pip's own option
    # grammar (shlex, long-option prefixes, attached values) hides it, so every option line stops,
    # index options too
    (tmp_path / "requirements.txt").write_text(f"aiohttp>=3.13.3\n{line}\n")
    (tmp_path / "floor.txt").write_text("fixture-core>=2.0\n")
    with pytest.raises(pc.InputFailed, match=r"has an option line this check does not read \("
                                             + re.escape(line) + r"\)"):
        pc.declared(tmp_path, ())


@pytest.mark.parametrize("source", ["pyproject.toml", "requirements.txt"])
@pytest.mark.parametrize("line, stops", [
    ("--extra-index-url=https://y.invalid", "an option line"),
    ("https://x.invalid/evil-1.0.tar.gz", "a URL or path requirement"),
    ("./evil", "a URL or path requirement"),
    ("/abs/evil-1.0.tar.gz", "a URL or path requirement"),
    ("git+https://x.invalid/pkg.git@v1.0", "a URL or path requirement"),       # bare VCS + @ref
    ("git+https://git@x.invalid/pkg.git", "a URL or path requirement"),        # user@host
    ("vendor/pkg", "a URL or path requirement"),                              # relative path
    ("vendor/pkg-1.0.tar.gz", "a URL or path requirement"),
    ("file:vendor/pkg", "a URL or path requirement"),
    ("pkg-1.0-py3-none-any.whl", "a URL or path requirement"),                # an archive name
    ("pkg-1.0.zip", "a URL or path requirement"),
    ("pkg-1.0.zip[extra]", "a URL or path requirement"),          # pip drops the extras: a file
    ("pkg-1.0-py3-none-any.whl[extra]", "a URL or path requirement"),
    ("pkg-1.0.tar.gz [x] >=1", "a URL or path requirement"),
    ("pkg (>=1", "a URL or path requirement"),
    ("pkg >=1)", "a URL or path requirement"),
    ("pkg==1.0 --hash=sha256:ab", "a URL or path requirement"),
    ("pkg>=1.0.zip", "a URL or path requirement"),                # pip reads it all as a file
    ("pkg===1.0.whl", "a URL or path requirement"),
    ("pkg==1.0.tar.gz", "a URL or path requirement"),
    ("pkg===/../../x/pkg-1.0.zip", "a URL or path requirement"),  # no `/` in a version
    ("pkg==/abs/x", "a URL or path requirement"),
])
def test_an_option_url_or_path_requirement_stops_in_either_source(tmp_path, source, line, stops):
    # pip reads such a pyproject string as an option, or fetches and builds what a URL or path
    # points at, so neither may reach pip's argv
    if source == "pyproject.toml":
        (tmp_path / source).write_text(
            f'[project]\nname = "x"\ndependencies = ["aiohttp>=3.13.3", "{line}"]\n')
    else:
        (tmp_path / source).write_text(f"aiohttp>=3.13.3\n{line}\n")
    with pytest.raises(pc.InputFailed) as got:
        pc.declared(tmp_path, ())
    assert source in got.value.observed and stops in got.value.observed
    assert f"({line})" in got.value.observed and "by hand" in got.value.next_action


def _declare(tmp: Path, source: str, lines) -> None:
    if source == "pyproject.toml":
        (tmp / source).write_text("[project]\nname = \"x\"\ndependencies = ["
                                  + ", ".join(f"{ln!r}" for ln in lines) + "]\n")
    else:
        (tmp / source).write_text("\n".join(lines) + "\n")


WRITTEN = {                                     # declared line -> what pip gets (same meaning)
    "requests": "requests",
    "requests >= 2.0, <3": "requests>=2.0,<3",
    "pkg[a,b]>=1": "pkg[a,b]>=1",
    "pkg (>=1.0)": "pkg>=1.0",
    "pkg~=1.0": "pkg~=1.0",
    "pkg===1.0": "pkg===1.0",
    "pkg>=1.0,!=1.5": "pkg>=1.0,!=1.5",
    "pkg==1.*": "pkg==1.*",
    "pkg==1.0+local": "pkg==1.0+local",
    "Pkg_Name.x": "Pkg_Name.x",
    "uvicorn[standard]>=0.30": "uvicorn[standard]>=0.30",
    'pkg>=1 ; python_version>"3.8"': 'pkg>=1; python_version>"3.8"',
    "lib>=1.0,": "lib>=1.0",
    "lib (>=1.0, <2,)": "lib>=1.0,<2",
    "click[x,y] >=8.0, <9": "click[x,y]>=8.0,<9",
    "tomli==2.2.1 ; python_version < '3.11'": "tomli==2.2.1; python_version < '3.11'",
    "zope.interface~=7.0": "zope.interface~=7.0",
}


@pytest.mark.parametrize("source", ["pyproject.toml", "requirements.txt"])
def test_pip_gets_only_what_our_code_writes_from_the_declared_lines(tmp_path, source):
    _declare(tmp_path, source, list(WRITTEN))
    assert pc.declared(tmp_path, ()) == list(WRITTEN.values())


def test_a_named_list_keeps_the_written_line_of_its_name(tmp_path):
    _declare(tmp_path, "requirements.txt", ["aiohttp>=3.13.3", "click[x] >=8.0,"])
    assert pc.declared(tmp_path, ("click",)) == ["click[x]>=8.0"]


REAL = {   # the six governed checkouts' declared lines at LHPC dev's pins (static, not fetched)
    "loraham-meshtastic-bridge": ("pyproject.toml", ["protobuf>=6.31.1,<7"], None),
    "meshchat": ("requirements.txt", ["aiohttp>=3.13.3", "cx_freeze>=7.0.0", "lxmf>=1.0.1",
                                      "peewee>=3.18.1,<4.0.0", "rns>=1.3.7", "websockets>=16.0"],
                 None),
    "meshcore-cli": ("pyproject.toml", ["meshcore >= 2.3.24", "bleak >= 0.22", "zeroconf >= 0.131",
                                        "prompt_toolkit >= 3.0.50", "requests >= 2.28.0"],
                     ["meshcore>=2.3.24", "bleak>=0.22", "zeroconf>=0.131",
                      "prompt_toolkit>=3.0.50", "requests>=2.28.0"]),
    "meshcore-webui": ("pyproject.toml", [
        "fastapi>=0.118", "uvicorn[standard]>=0.30", "pydantic>=2.7", "pydantic-settings>=2.4",
        "sqlalchemy[asyncio]>=2.0.38", "aiosqlite>=0.20", "alembic>=1.13", "pywebpush>=2.3.0",
        "cryptography>=42", "meshcore>=2.3.7", "python-multipart>=0.0.9", "httpx>=0.27",
        "Pillow>=12.2,<13", "starlette>=1.0.1"], None),
    "openhop-core": ("pyproject.toml", ["pycryptodome>=3.23.0", "PyNaCl>=1.5.0", "pyyaml>=6.0.0"],
                     None),
    "openhop-repeater": ("pyproject.toml", [
        "openhop_core[hardware] @ git+https://github.com/openhop-dev/openhop_core.git@dev ; "
        "sys_platform == 'linux'",
        "openhop_core @ git+https://github.com/openhop-dev/openhop_core.git@dev ; "
        "sys_platform != 'linux'",
        "pyyaml>=6.0.0", "cherrypy>=18.0.0", "paho-mqtt>=1.6.0", "cherrypy-cors==1.7.0",
        "psutil>=5.9.0", "pyserial>=3.5", "pyjwt>=2.8.0", "ws4py>=0.6.0"],
        ["pyyaml>=6.0.0", "cherrypy>=18.0.0", "paho-mqtt>=1.6.0", "cherrypy-cors==1.7.0",
         "psutil>=5.9.0", "pyserial>=3.5", "pyjwt>=2.8.0", "ws4py>=0.6.0"]),
}


@pytest.mark.parametrize("name", list(REAL))
def test_the_governed_checkouts_declared_lines_are_written_unchanged_in_meaning(tmp_path, name):
    source, lines, want = REAL[name]
    _declare(tmp_path, source, lines)
    assert pc.declared(tmp_path, ()) == (lines if want is None else want)   # None: same text


@pytest.mark.parametrize("rc, out", [(0, "/usr/bin/python3.12\n3.12.1 (main)\n"), (1, "")],
                         ids=["wrong-version", "cannot-be-run"])
def test_a_wrong_interpreter_names_the_pins_job_as_the_one_to_fix(rc, out):
    def py(argv, *a, **k):
        return subprocess.CompletedProcess(argv, rc, out, "no such file")
    with pytest.raises(pc.CheckFailed) as got:
        pc.interpreter("python3", runner=py)
    assert "the `pins` job" in got.value.next_action


@pytest.mark.parametrize("source", ["pyproject.toml", "requirements.txt"])
@pytest.mark.parametrize("line", ["pkg @ git+https://x.invalid/pkg",
                                  "pkg[a,b] @ https://x.invalid/p.tar.gz ; python_version >= '3'"])
def test_a_named_direct_url_is_still_dropped_not_stopped(tmp_path, source, line):
    if source == "pyproject.toml":
        (tmp_path / source).write_text(
            f'[project]\nname = "x"\ndependencies = ["aiohttp>=3.13.3", "{line}"]\n')
    else:
        (tmp_path / source).write_text(f"aiohttp>=3.13.3\n{line}\n")
    assert pc.declared(tmp_path, ()) == ["aiohttp>=3.13.3"]


@pytest.mark.parametrize("req,pin,excludes", [
    ("fixture-core>=2.0", "fixture-core==1.9", True),
    ("fixture-core>=1.0", "fixture-core==1.9", False),
    ("fixture-core>=1.9.0", "fixture-core==1.9", False),
    ("fixture-core[x]>1.0,<1.9", "fixture-core==1.9", True),
    ("fixture-core~=2.0 ; python_version >= '3'", "fixture-core==1.9", True),
    ("fixture-core!=1.9", "fixture-core==1.9", True),
    ("fixture-core==2.0", "fixture-core==1.9", True),
    ("fixture-core==1.9.0", "fixture-core==1.9", False),
    ("fixture-core<1.9", "fixture-core==1.9", True),
    ("fixture-core<2.0", "fixture-core==1.9", False),
    ("fixture-core==1.*", "fixture-core==1.9", False),            # not proven: generic stop
    ("fixture-core>=2.0rc1", "fixture-core==1.9", False),
    ("fixture-core>=2.0", "fixture-core==1.9rc1", False),
    ("fixture-core", "fixture-core==1.9", False),
])
def test_a_conflict_is_named_only_when_the_requirement_excludes_the_pin(req, pin, excludes):
    assert pc._excludes(req, pin) is excludes


def test_a_checkout_that_declares_nothing_statically_fails_closed(tmp_path):
    (tmp_path / "setup.py").write_text("setup(install_requires=['x'])\n")
    with pytest.raises(pc.InputFailed, match="declares no dependencies"):
        pc.declared(tmp_path, ())


# ---- the resolver, for real: pip over local wheels --------------------------------------------

def _wheel(dest: Path, name: str, version: str, requires=()):
    dist = f"{name.replace('-', '_')}-{version}"
    meta = (f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
            + "".join(f"Requires-Dist: {r}\n" for r in requires))
    path = dest / f"{dist}-py3-none-any.whl"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(f"{dist}.dist-info/METADATA", meta)
        z.writestr(f"{dist}.dist-info/WHEEL", "Wheel-Version: 1.0\nGenerator: t\n"
                   "Root-Is-Purelib: true\nTag: py3-none-any\n")
        z.writestr(f"{dist}.dist-info/RECORD", "")
    return path


class _Box:
    """The seam: git fetches the fixture checkout, the interpreter reports 3.13, the scratch venv
    is a real one, and pip runs for real with `--no-index --find-links` added."""

    def __init__(self, tmp: Path, checkout: Path, version="3.13.5 (main)", fetch_ok=True):
        self.wheels, self.checkout, self.version, self.fetch_ok = tmp / "wheels", checkout, \
            version, fetch_ok
        self.wheels.mkdir(exist_ok=True)
        self.calls = []
        self.pip_in_empty_dir = []      # per pip call: ran in an empty dir beside the checkout

    def __call__(self, argv, cwd=None, timeout=900):
        self.calls.append(list(argv))
        ok = subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == [pc.PYTHON, "-c"]:
            return subprocess.CompletedProcess(argv, 0, f"/usr/bin/python3.13\n{self.version}\n", "")
        if argv[0] == "git":
            if "fetch" in argv and not self.fetch_ok:
                return subprocess.CompletedProcess(argv, 128, "", "fatal: unable to access")
            if "checkout" in argv:
                co = Path(argv[2])
                co.mkdir(parents=True, exist_ok=True)
                for f in self.checkout.iterdir():
                    (co / f.name).write_bytes(f.read_bytes())
            return ok
        if argv[:3] == [pc.PYTHON, "-m", "venv"]:
            return pc.run([sys.executable, "-m", "venv", "--without-pip", argv[3]])
        if "--dry-run" in argv:            # real pip, offline, from the test's interpreter
            # the scratch venv's python must still be on disk when the check calls it, also for the
            # verbose re-run
            assert Path(argv[0]).exists(), f"the scratch venv is gone: {argv[0]}"
            d = Path(cwd) if cwd else None
            self.pip_in_empty_dir.append(bool(d and d.is_dir() and not any(d.iterdir())
                                              and (d.parent / "checkout").is_dir()))
            i = argv.index("-c")
            r = pc.run([sys.executable, *argv[1:i], "--no-index", "--find-links",
                        str(self.wheels), "--disable-pip-version-check", *argv[i:]], cwd=cwd)
            if d and d.is_dir():           # what a pip run may leave; the next call must not see it
                (d / "left-by-pip").write_text("")
            return r
        raise AssertionError(f"unexpected argv {argv}")


def _lhpc(tmp: Path, pin: str) -> Path:
    data = tmp / "lhpc" / "lhpc" / "data"
    data.mkdir(parents=True)
    (data / "cli-constraints.txt").write_text(f"# pinned\nfixture-core=={pin}\n")
    return tmp / "lhpc"


def _checkout(tmp: Path) -> Path:
    co = tmp / "fixture-checkout"
    co.mkdir()
    (co / "pyproject.toml").write_text(
        '[project]\nname = "fixture-cli"\ndependencies = ["fixture-core>=2.0"]\n')
    return co


@pytest.mark.parametrize("pin,stops", [("1.9", True), ("2.0", False)])
def test_a_raised_floor_stops_naming_the_requirement_and_the_pin(tmp_path, pin, stops):
    box = _Box(tmp_path, _checkout(tmp_path))
    for v in ("1.9", "2.0"):
        _wheel(box.wheels, "fixture-core", v)
    lhpc = _lhpc(tmp_path, pin)
    if stops:
        with pytest.raises(pc.InputFailed) as exc:
            pc.check_constraints(lhpc, MANIFEST, _moved("src/cli"), runner=box)
        assert exc.value.observed == (f"cli {SHA[:9]} needs fixture-core>=2.0 but "
                                      "cli-constraints.txt pins fixture-core==1.9")
        assert "ResolutionImpossible" in exc.value.detail
        assert "hold `src/cli`" in exc.value.next_action
    else:
        line = pc.check_constraints(lhpc, MANIFEST, _moved("src/cli"), runner=box)
        assert f"`src/cli` {SHA[:9]}: fits cli-constraints.txt" in line
    assert (lhpc / "lhpc" / "data" / "cli-constraints.txt").read_text() == \
        f"# pinned\nfixture-core=={pin}\n"                      # never written


def test_pip_runs_in_an_empty_directory_on_the_check_and_on_the_cause_re_run(tmp_path):
    # a relative requirement text can then name no local file or directory; each pip call gets
    # its own fresh directory, so the cause re-run never sees what the check's run left
    box = _Box(tmp_path, _checkout(tmp_path))
    for v in ("1.9", "2.0"):
        _wheel(box.wheels, "fixture-core", v)
    with pytest.raises(pc.InputFailed):
        pc.check_constraints(_lhpc(tmp_path, "1.9"), MANIFEST, _moved("src/cli"), runner=box)
    assert box.pip_in_empty_dir == [True, True]


def test_a_transitive_conflict_names_the_real_requirement_and_its_pin(tmp_path):
    # with --quiet pip names only its target ("Cannot install fixture-mid==1.0"); the cause
    # is read from one more run without --quiet
    co = tmp_path / "fixture-checkout"
    co.mkdir()
    (co / "pyproject.toml").write_text(
        '[project]\nname = "fixture-cli"\ndependencies = ["fixture-mid>=1.0"]\n')
    box = _Box(tmp_path, co)
    for v in ("1.9", "2.0"):
        _wheel(box.wheels, "fixture-core", v)
    _wheel(box.wheels, "fixture-mid", "1.0", ["fixture-core>=2.0"])
    with pytest.raises(pc.InputFailed) as exc:
        pc.check_constraints(_lhpc(tmp_path, "1.9"), MANIFEST, _moved("src/cli"), runner=box)
    assert exc.value.observed == (f"cli {SHA[:9]} needs fixture-core>=2.0 (through fixture-mid "
                                  "1.0) but cli-constraints.txt pins fixture-core==1.9")
    runs = [a for a in box.calls if "--dry-run" in a]
    assert len(runs) == 2 and "--quiet" in runs[0] and "--quiet" not in runs[1]


def test_a_compatible_requirement_listed_first_is_not_named_as_the_conflict(tmp_path):
    # pip lists the direct fixture-core>=1.0 before the transitive >=2.0; only the one that
    # excludes the pin is named
    co = tmp_path / "fixture-checkout"
    co.mkdir()
    (co / "pyproject.toml").write_text('[project]\nname = "fixture-cli"\n'
                                       'dependencies = ["fixture-core>=1.0", "fixture-mid>=1.0"]\n')
    box = _Box(tmp_path, co)
    for v in ("1.9", "2.0"):
        _wheel(box.wheels, "fixture-core", v)
    _wheel(box.wheels, "fixture-mid", "1.0", ["fixture-core>=2.0"])
    with pytest.raises(pc.InputFailed) as exc:
        pc.check_constraints(_lhpc(tmp_path, "1.9"), MANIFEST, _moved("src/cli"), runner=box)
    assert "The user requested fixture-core>=1.0" in exc.value.detail
    assert exc.value.observed == (f"cli {SHA[:9]} needs fixture-core>=2.0 (through fixture-mid "
                                  "1.0) but cli-constraints.txt pins fixture-core==1.9")


def test_no_provable_pair_gives_the_generic_stop():
    out = ("ERROR: ResolutionImpossible\nThe conflict is caused by:\n"
           "    The user requested fixture-core>=1.0\n"
           "    fixture-mid 1.0 depends on fixture-core==2.*\n"
           "    The user requested (constraint) fixture-core==1.9\n\n")
    assert pc._conflict(out) is None


def test_an_abbreviated_include_with_a_conflicting_floor_stops_before_pip(tmp_path):
    # pip reads `--requiremen=floor.txt` and fails on fixture-core>=2.0
    co = tmp_path / "fixture-checkout"
    co.mkdir()
    (co / "requirements.txt").write_text("fixture-core>=1.0\n--requiremen=floor.txt\n")
    (co / "floor.txt").write_text("fixture-core>=2.0\n")
    box = _Box(tmp_path, co)
    for v in ("1.9", "2.0"):
        _wheel(box.wheels, "fixture-core", v)
    with pytest.raises(pc.InputFailed, match=r"option line this check does not read "
                                             r"\(--requiremen=floor.txt\)"):
        pc.check_constraints(_lhpc(tmp_path, "1.9"), MANIFEST, _moved("src/cli"), runner=box)
    assert not [c for c in box.calls if "--dry-run" in c]


def test_the_resolve_argv_and_what_is_not_resolved(tmp_path):
    box = _Box(tmp_path, _checkout(tmp_path))
    _wheel(box.wheels, "fixture-core", "2.0")
    lhpc = _lhpc(tmp_path, "2.0")
    pc.check_constraints(lhpc, MANIFEST, _moved("src/cli", "src/plain", "extra.graywolf"),
                         runner=box)
    pips = [c for c in box.calls if "--dry-run" in c]
    assert len(pips) == 1                       # src/plain has no constraints step; extra.* none
    venv_python = pips[0][0]
    assert venv_python.endswith("/venv/bin/python") and not venv_python.startswith(str(lhpc))
    report = pips[0][pips[0].index("--report") + 1]
    assert pips[0][1:] == ["-m", "pip", "install", "--dry-run", "--ignore-installed", "--quiet",
                           "--report", report, "-c",
                           str(lhpc / "lhpc" / "data" / "cli-constraints.txt"), "--",
                           "fixture-core>=2.0"]
    assert not report.startswith(str(lhpc))     # nothing is written into the checkout
    fetch = next(c for c in box.calls if "fetch" in c)
    assert fetch[-2:] == ["https://example.invalid/src/cli.git", SHA]
    assert next(c for c in box.calls if "venv" in c)[:3] == [pc.PYTHON, "-m", "venv"]


def _page_move(tmp_path, monkeypatch, path, texts=("old", "new")):
    """An upstream whose two commits hold `path` with `texts` (None: without it), as a move of a checkout
    with a prebuilt page: the move and a runner with real git, the rest as in the other tests."""
    up = tmp_path / "upstream"
    up.mkdir()
    _git("init", "-q", cwd=up)
    (up / "requirements.txt").write_text("fixture-core>=1.0\n")
    shas = []
    for text in texts:
        if text is None:
            (up / path).unlink(missing_ok=True)
        else:
            (up / path).parent.mkdir(parents=True, exist_ok=True)
            (up / path).write_text(text)
        _git("add", "-A", cwd=up)
        _git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "c", cwd=up)
        shas.append(pc.run(["git", "-C", str(up), "rev-parse", "HEAD"]).stdout.strip())
    box = _Box(tmp_path, up)
    _wheel(box.wheels, "fixture-core", "1.9")
    monkeypatch.setitem(pc.PREBUILT_PAGE, "src/cli", pc.PREBUILT_PAGE["src/meshchat"])

    def runner(argv, **kw):
        return pc.run(argv, **kw) if argv[0] == "git" else box(argv, **kw)
    return SimpleNamespace(key="src/cli", current=shas[0], candidate=shas[1], remote=str(up)), runner


@pytest.mark.parametrize("path,texts,refused", [
    ("package-lock.json", ("old", "new"), True), ("src/frontend/App.vue", ("old", "new"), True),
    ("src/frontend/New.vue", (None, "new"), True), ("src/frontend/style.css", ("old", None), True),
    ("src/shared/Card.vue", (None, "new"), True), ("src/tools/page.html", ("old", "new"), True),
    ("app.py", ("old", "new"), False), ("src/backend/app.py", ("old", "new"), False)])
def test_a_move_that_changes_a_prebuilt_pages_sources_keeps_its_pin(tmp_path, monkeypatch, path, texts, refused):
    f, runner = _page_move(tmp_path, monkeypatch, path, texts)
    if refused:
        with pytest.raises(pc.InputFailed, match="web page LHPC ships prebuilt") as exc:
            pc.check_constraints(_lhpc(tmp_path, "1.9"), MANIFEST, [f], runner=runner)
        assert path in exc.value.detail
    else:
        line = pc.check_constraints(_lhpc(tmp_path, "1.9"), MANIFEST, [f], runner=runner)
        assert f"`src/cli` {f.candidate[:9]}: fits cli-constraints.txt" in line


@pytest.mark.parametrize("cut_off,failure", [(False, pc.InputFailed), (True, pc.CheckFailed)])
def test_an_old_pin_that_cannot_be_fetched_keeps_that_pin_only(tmp_path, monkeypatch, cut_off, failure):
    f, real = _page_move(tmp_path, monkeypatch, "app.py")
    f.current = "0" * 40                                          # upstream does not have it

    def runner(argv, **kw):
        if cut_off and argv[-1] == f.current:
            return subprocess.CompletedProcess(argv, 124, "", "")
        return real(argv, **kw)
    with pytest.raises(failure, match="could not be compared with") as exc:
        pc.check_constraints(_lhpc(tmp_path, "1.9"), MANIFEST, [f], runner=runner)
    assert exc.type is failure                                    # InputFailed is a CheckFailed too


def test_nothing_moved_under_a_constraints_file_runs_nothing(tmp_path):
    box = _Box(tmp_path, _checkout(tmp_path))
    line = pc.check_constraints(_lhpc(tmp_path, "2.0"), MANIFEST, _moved("src/plain"), runner=box)
    assert box.calls == [] and "no moved pin" in line


@pytest.mark.parametrize("what", ["fetch", "interpreter", "no-declared-deps"])
def test_a_check_that_cannot_judge_fails_closed(tmp_path, what):
    co = _checkout(tmp_path)
    if what == "no-declared-deps":
        (co / "pyproject.toml").write_text('[project]\nname = "x"\ndynamic = ["dependencies"]\n')
    box = _Box(tmp_path, co, fetch_ok=what != "fetch",
               version="3.11.9 (main)" if what == "interpreter" else "3.13.5 (main)")
    with pytest.raises(pc.CheckFailed) as got:
        pc.check_constraints(_lhpc(tmp_path, "2.0"), MANIFEST, _moved("src/cli"), runner=box)
    assert isinstance(got.value, pc.InputFailed) == (what != "interpreter")
    assert not [c for c in box.calls if "--dry-run" in c]


# ---- in the plan: a failed check stops `prepare` before anything is pushed ----------------

class _PlanCtx:
    """What `stage_plan` reaches for up to `prepare`, in `full` mode."""
    token, mode, retry_of, run_id = "t" * 20, "full", "", "5000"
    retry_incident, round, run_url = [], 0, "https://github.com/o/bot/actions/runs/5000"

    def __init__(self, lhpc: Path):
        self.lhpc, self.summaries, self.saved, self.outs = lhpc, [], [], []
        self.issues, self.posted, self.updated = [], [], []     # what the run wrote to issues
        self.gh = self.bot_gh = self

    def whoami(self):
        return {"login": "bot"}

    def token_expiry(self):
        return ""

    def get(self, path):
        return {}

    def ref(self, repo, ref):
        # main's version is tagged on main and the next tag is free (the plan's tag check)
        return "" if ref == "tags/v0.12.11" else "d" * 40

    def is_ancestor(self, repo, ancestor, descendant):
        return True

    def file_at(self, repo, path, sha):
        return (self.lhpc / path).read_text()

    def open_attempts(self):
        return []

    def open_issues(self, repo, label):
        return [i for i in self.issues if i.get("state") == "open" and label in i["labels"]]

    def create_issue(self, repo, title, body, labels):
        self.issues.append({"number": len(self.issues) + 1, "title": title, "body": body,
                            "labels": list(labels), "state": "open"})
        return self.issues[-1]

    def update_issue(self, repo, number, **fields):
        self.updated.append((number, fields))
        return {}

    def comments(self, repo, number):
        return []

    def comment(self, repo, number, body):
        self.posted.append((number, body))
        return {}

    def clone(self, repo, ref=""):
        return self.lhpc

    def summary(self, text):
        self.summaries.append(text)

    def out(self, **kv):
        self.outs.append(kv)

    def save_attempt(self, number, att):
        self.saved.append(att)
        return 1


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _plan_ctx(tmp: Path, monkeypatch):
    """An LHPC checkout and a full-mode ctx that reach `prepare` with `src/cli` moved."""
    from bot import cli
    from bot import upstream as up
    lhpc = tmp / "lhpc"
    (lhpc / "lhpc" / "data").mkdir(parents=True)
    (lhpc / "tools").mkdir()
    (lhpc / cli.MANIFEST).write_text(MANIFEST)
    (lhpc / "tools" / "manifest_pin.py").write_text("")
    (lhpc / "pyproject.toml").write_text('[project]\nname = "lhpc"\nversion = "0.12.10"\n')
    (lhpc / "lhpc" / "version.py").write_text('__version__ = "0.12.10"\n')
    (lhpc / "CHANGELOG.md").write_text("# Changelog\n\n## 0.12.10\n\n- x\n")
    _git("init", "-q", cwd=lhpc)
    _git("add", "-A", cwd=lhpc)
    _git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "base",
         cwd=lhpc)
    _git("update-ref", "refs/remotes/origin/dev", "HEAD", cwd=lhpc)   # a real clone has dev
    moved = up.Finding(key="src/cli", track="branch", status="move", current="a" * 40,
                       candidate=SHA, remote="https://example.invalid/cli.git")
    monkeypatch.setattr(cli, "_findings",
                        lambda ctx, text, policy, dev="", lhpc=None, lock_of=None: (
                            [moved], SimpleNamespace(is_ancestor=lambda *a: True, tags=lambda *a: [],
                                                     branch_tip=lambda *a: SHA)))
    monkeypatch.setattr(pc, "check_lock", lambda lhpc_, **kw: "requirements.txt is current.")
    monkeypatch.setattr(pc, "check_constraints", lambda *a, **kw: "Constraints check: fits.")
    return lhpc, _PlanCtx(lhpc)


@pytest.mark.parametrize("which", ["check_lock", "check_constraints"])
def test_a_failed_check_stops_prepare_with_nothing_pushed_or_saved(tmp_path, monkeypatch, which):
    from bot import cli
    lhpc, ctx = _plan_ctx(tmp_path, monkeypatch)
    seen = []

    def failing(lhpc_, *args, **kw):
        seen.append(args)
        raise pc.CheckFailed("cli c… needs x>=2 but cli-constraints.txt pins x==1", "hold it",
                             "```\nERROR: ResolutionImpossible\n```")
    monkeypatch.setattr(pc, which, failing)
    run_pins_job(ctx, monkeypatch, lhpc)
    with pytest.raises(cli.Stop) as stop:
        cli.stage_plan(ctx)
    assert stop.value.stage == "prepare" and "pins x==1" in stop.value.observed
    assert "ResolutionImpossible" in stop.value.detail
    assert any("ResolutionImpossible" in s for s in ctx.summaries)
    if which == "check_constraints":
        assert [f.key for f in seen[0][1]] == ["src/cli"]    # the EDITED manifest's moves
    assert len(seen) == 1
    assert ctx.saved == []                                    # no attempt
    branches = subprocess.run(["git", "branch", "--list", "pins/*"], cwd=lhpc,
                              capture_output=True, text=True, check=True).stdout
    assert branches == ""                                     # no candidate branch


# ---- bounded: a hung call is the check's own Stop, never an escape -------------------------

def _hanging(tmp: Path):
    """A process that blocks until something writes to its FIFO (nothing does)."""
    fifo = tmp / "never"
    os.mkfifo(fifo)
    return [sys.executable, "-c", f"open({str(fifo)!r}).read()"]


def test_a_call_past_its_bound_is_a_failed_call_not_an_exception(tmp_path):
    r = pc.run(_hanging(tmp_path), timeout=0.5)
    assert r.returncode == 124 and "timed out after 0 s" in r.stderr  # 0.5 printed as "0"


def test_a_program_that_cannot_start_or_prints_bytes_is_a_failed_call_not_an_exception(tmp_path):
    # a start failure is a failed call, like a timeout; undecodable bytes are replaced
    r = pc.run([str(tmp_path / "no-such-python3.13"), "-c", "pass"])
    assert r.returncode == 127 and "could not be started" in r.stderr
    r = pc.run([sys.executable, "-c", "import sys; sys.stdout.buffer.write(bytes([0xff, 0xfe]))"])
    assert r.returncode == 0 and isinstance(r.stdout, str)
    with pytest.raises(pc.CheckFailed):
        pc.check_constraints(_lhpc(tmp_path, "2.0"), MANIFEST, _moved("src/cli"),
                             python=str(tmp_path / "no-such-python3.13"))


def test_no_pip_or_git_call_runs_next_to_the_release_token(tmp_path, monkeypatch):
    # they run third-party code, so never next to the release token
    monkeypatch.setenv("AUTO_RELEASE_TOKEN", "x" * 20)
    box = _Compile(COMPILED)
    with pytest.raises(pc.CheckFailed, match="refuse to run next to the release token"):
        pc.check_lock(_with_lock(tmp_path, LOCK), runner=box)
    assert box.calls == []


def test_a_spent_bound_starts_nothing():
    calls = []
    r = pc.Clock(seconds=0).call(lambda *a, **k: calls.append(a), ["git", "fetch"])
    assert r.returncode == 124 and "bound is spent" in r.stderr and calls == []


def test_all_calls_share_one_bound(monkeypatch):
    now, given = [0.0], []
    monkeypatch.setattr(pc.time, "monotonic", lambda: now[0])

    def six_seconds(argv, cwd=None, timeout=None):
        given.append(timeout)
        now[0] += 6
        return subprocess.CompletedProcess(argv, 0, "", "")
    clock = pc.Clock(seconds=10)
    assert [clock.call(six_seconds, ["git"]).returncode for _ in range(3)] == [0, 0, 124]
    assert given == [10, 4]                 # each call gets only what is left


def test_a_hung_resolve_stops_the_check(tmp_path):
    box = _Box(tmp_path, _checkout(tmp_path))
    hang = _hanging(tmp_path)

    def runner(argv, cwd=None, timeout=900):
        if "--dry-run" in argv:
            return pc.run(hang, timeout=min(timeout, 0.5))
        return box(argv, cwd=cwd, timeout=timeout)
    with pytest.raises(pc.CheckFailed) as exc:
        pc.check_constraints(_lhpc(tmp_path, "2.0"), MANIFEST, _moved("src/cli"), runner=runner)
    assert "could not be resolved" in exc.value.observed and "timed out" in exc.value.detail



def test_malformed_fetched_metadata_keeps_that_pin(tmp_path, monkeypatch):
    # the only move: without it the run is one with nothing to release
    from bot import cli
    co = _checkout(tmp_path)
    (co / "pyproject.toml").write_text('[project\ndependencies = ["fixture-core>=2.0"]\n')
    box = _Box(tmp_path, co)
    real = pc.check_constraints
    lhpc, ctx = _plan_ctx(tmp_path / "plan", monkeypatch)
    monkeypatch.setattr(pc, "check_constraints",
                        lambda lhpc_, text, moved_, **kw: real(lhpc_, text, moved_, runner=box))
    (lhpc / "lhpc" / "data" / "cli-constraints.txt").write_text("fixture-core==2.0\n")
    run_pins_job(ctx, monkeypatch, lhpc)
    assert cli.stage_plan(ctx) == 0 and ctx.saved == []
    [issue] = ctx.open_issues("", "degraded")
    assert issue["title"] == "degraded source: src/cli"
    assert "pyproject.toml is not valid TOML" in issue["body"]

# ---- A: requirements.txt compared by content -------------------------------------------------

H1, H2, H3 = ("sha256:" + c * 64 for c in "123")
LOCK = f"""# LHPC's runtime dependencies (a header the bot never writes)
flask==3.1.3 \\
    --hash={H1} \\
    --hash={H2}
setuptools==84.0.0 \\
    --hash={H3}
tomli==2.2.1 ; python_version < "3.11" \\
    --hash={H1}
"""
# what pip-tools writes for the same content: no header, the build backend in its own section
COMPILED = f"""flask==3.1.3 \\
    --hash={H2} \\
    --hash={H1}
tomli==2.2.1 ; python_version < '3.11' \\
    --hash={H1}

# The following packages are considered to be unsafe in a requirements file:
setuptools==84.0.0 \\
    --hash={H3}
"""


class _Compile:
    """The seam for A: the interpreter reports itself, and `piptools compile` writes `produce`
    into its `--output-file` (an empty `produce` = the compile fails)."""

    def __init__(self, produce: str, version="3.13.5 (main)"):
        self.produce, self.version, self.calls = produce, version, []

    def __call__(self, argv, cwd=None, timeout=900):
        self.calls.append(list(argv))
        if argv[:2] == [pc.PYTHON, "-c"]:
            return subprocess.CompletedProcess(argv, 0, f"/usr/bin/python3.13\n{self.version}\n", "")
        if "compile" in argv:
            if not self.produce:
                return subprocess.CompletedProcess(argv, 1, "", "pip._internal… no matching dist")
            Path(argv[argv.index("--output-file") + 1]).write_text(self.produce)
        return subprocess.CompletedProcess(argv, 0, "", "")


def _with_lock(tmp: Path, text: str) -> Path:
    lhpc = tmp / "lhpc"
    lhpc.mkdir()
    (lhpc / "requirements.txt").write_text(text)
    (lhpc / "pyproject.toml").write_text('[project]\nname = "lhpc"\n')
    return lhpc


def test_header_order_and_quote_style_are_layout_not_content(tmp_path):
    box = _Compile(COMPILED)
    line = pc.check_lock(_with_lock(tmp_path, LOCK), runner=box)
    assert line == "requirements.txt is current (compiled with /usr/bin/python3.13, Python 3.13.5)."


@pytest.mark.parametrize("change", [
    ("tomli==2.2.1 ; python_version < '3.11'", "tomli==2.2.1 ; python_version < '3.12'"),  # marker
    ("flask==3.1.3", "flask==3.1.4"),                                                      # version
    (f"--hash={H2}", f"--hash={H3}"),                                                       # hash
], ids=["marker-only", "version", "hash"])
def test_a_content_change_stops_with_the_normalized_diff(tmp_path, change):
    lhpc = _with_lock(tmp_path, LOCK)
    with pytest.raises(pc.CheckFailed) as exc:
        pc.check_lock(lhpc, runner=_Compile(COMPILED.replace(*change)))
    assert exc.value.observed == "requirements.txt on main is not what its pyproject resolves to"
    assert "--- requirements.txt (main)" in exc.value.detail
    assert "+++ requirements.txt (regenerated)" in exc.value.detail
    assert (lhpc / "requirements.txt").read_text() == LOCK      # never written


def test_the_compile_argv_runs_outside_the_checkout_on_3_13(tmp_path):
    lhpc = _with_lock(tmp_path, LOCK)
    box = _Compile(COMPILED)
    pc.check_lock(lhpc, runner=box)
    venv, install, compile_ = box.calls[1:]
    assert venv[:3] == [pc.PYTHON, "-m", "venv"] and not venv[3].startswith(str(lhpc))
    vpy = str(Path(venv[3]) / "bin" / "python")
    assert install == [vpy, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
                       "pip==24.2", "pip-tools==7.4.1"]
    out = compile_[compile_.index("--output-file") + 1]
    assert compile_ == [vpy, "-m", "piptools", "compile", "--generate-hashes",
                        "--no-reuse-hashes", "--allow-unsafe",
                        "--strip-extras", "--no-header", "--no-annotate", "--no-emit-index-url",
                        "--build-deps-for", "editable", "--output-file", out,
                        str(lhpc / "pyproject.toml")]
    assert not out.startswith(str(lhpc))


@pytest.mark.parametrize("what", ["interpreter-3.11", "compile-fails"])
def test_a_lock_check_that_cannot_judge_stops(tmp_path, what):
    box = _Compile("" if what == "compile-fails" else COMPILED,
                   version="3.11.9 (main)" if what == "interpreter-3.11" else "3.13.5 (main)")
    with pytest.raises(pc.CheckFailed):
        pc.check_lock(_with_lock(tmp_path, LOCK), runner=box)
    if what == "interpreter-3.11":
        assert len(box.calls) == 1                 # nothing compiled on the wrong interpreter


def test_a_lock_that_is_not_text_is_the_checks_own_failure(tmp_path):
    lhpc = _with_lock(tmp_path, "")
    (lhpc / "requirements.txt").write_bytes(b"\xff\xfe")
    box = _Compile(COMPILED)
    with pytest.raises(pc.CheckFailed, match="requirements.txt cannot be read") as got:
        pc.check_lock(lhpc, runner=box)
    assert not isinstance(got.value, pc.InputFailed)            # LHPC's own file, not an input
    assert not [c for c in box.calls if "compile" in c]


def test_check_lock_fails_when_main_has_no_requirements_txt(tmp_path):
    """A missing requirements.txt raises CheckFailed before compilation."""
    box = _Compile(COMPILED)
    with pytest.raises(pc.CheckFailed, match="LHPC `main` has no requirements.txt"):
        pc.check_lock(tmp_path, runner=box)
    assert box.calls == []                         # nothing compiled


# ---- the refresh: LHPC's libraries move inside their major -----------------------------------

REFRESH_OLD = f"""# LHPC's runtime dependencies (a header pip-compile does not write)
click==8.5.0 \\
    --hash={H1}
cryptography==50.0.2 \\
    --hash={H2}
oldpkg==1.0 \\
    --hash={H3}
"""
REFRESHED = f"""click==8.5.1 \\
    --hash={H3}
cryptography==50.0.2 \\
    --hash={H1}
newpkg==1.0.0 \\
    --hash={H1}
"""
RULE = {"kind": "lhpc-lock", "track": "release"}


class _PyPI:
    """`Remote.latest_pypi` per package; an exception value is raised."""

    def __init__(self, **latest):
        self.latest = latest

    def latest_pypi(self, package):
        v = self.latest.get(package, "")
        if isinstance(v, Exception):
            raise v
        return v


def _refresh(tmp: Path, produce: str, pypi=None, rule=RULE):
    """What the two jobs do for LHPC's libraries: `pins` refreshes (not when frozen; a failed
    compile is the fault text), the finding is built from the refreshed entries."""
    from bot import upstream as up
    lhpc, box = _with_lock(tmp, REFRESH_OLD), _Compile(produce)
    new, fault = [], ""
    if not up.freeze_of(rule, "extra.lhpc-libraries")[0]:
        try:
            _old, new = pc.refresh_lock(lhpc, tmp / "work", runner=box)
        except pc.CheckFailed as exc:
            fault = f"{exc.observed}\n{exc.detail}".strip()
    f = pc.lock_finding("lhpc-libraries", rule, lhpc, new, pypi or _PyPI(), fault)
    return f, box, lhpc


def test_lock_refresh_moves_within_the_major(tmp_path):
    f, box, lhpc = _refresh(tmp_path, REFRESHED)
    assert (f.key, f.status) == ("extra.lhpc-libraries", "move") and f.current != f.candidate
    assert f.detail == (
        "click 8.5.0 -> 8.5.1, cryptography 50.0.2 (new files), + newpkg 1.0.0, - oldpkg")
    compile_ = next(c for c in box.calls if "compile" in c)
    assert "--upgrade" in compile_
    caps = Path(compile_[compile_.index("-c") + 1]).read_text().split()
    assert caps == ["click>=8.5.0,<9", "cryptography>=50.0.2,<51", "oldpkg>=1.0,<2"]
    assert (lhpc / "requirements.txt").read_text() == REFRESH_OLD     # examining writes nothing


@pytest.mark.parametrize("rule", [{**RULE, "track": "manual"}, {"kind": "lhpc-lock"}])
def test_a_manual_lock_rule_reports_the_moves_and_never_moves(tmp_path, rule):
    f, _box, _lhpc = _refresh(tmp_path, REFRESHED, rule=rule)
    assert (f.status, f.track) == ("manual", "manual") and f.current != f.candidate
    assert f.detail.startswith("click 8.5.0 -> 8.5.1, ")


def test_lock_refresh_at_pin_when_nothing_changed(tmp_path):
    same = REFRESH_OLD.split("\n", 1)[1]                  # pip-compile's output: no header
    f, _box, lhpc = _refresh(tmp_path, same)
    assert f.status == "at-pin" and f.detail == "" and f.current == f.candidate
    assert (lhpc / "requirements.txt").read_text() == REFRESH_OLD


def test_a_frozen_lock_rule_is_not_compiled(tmp_path):
    f, box, _lhpc = _refresh(tmp_path, REFRESHED, rule={**RULE, "freeze": "waiting for x 2"})
    assert f.status == "frozen" and "waiting for x 2" in f.detail and box.calls == []


def test_a_failed_lock_compile_is_a_fault(tmp_path):
    f, _box, _lhpc = _refresh(tmp_path, "")
    assert f.status == "fault" and "could not be refreshed" in f.detail
    assert "no matching dist" in f.detail                          # the compile's stderr


def test_a_new_major_is_reported_not_moved(tmp_path):
    from bot import changelog as cl
    f, box, _lhpc = _refresh(tmp_path, REFRESHED, _PyPI(cryptography="51.0.1", click="8.5.1"))
    assert f.notes == "LHPC libraries, newer major not moved (a hand item): cryptography 51.0.1"
    assert "51.0.1" not in f.detail and "major" not in f.detail
    assert cl.pin_bullets([f]) == [
        "LHPC libraries: click 8.5.0 -> 8.5.1, cryptography 50.0.2 (new files), "
        "+ newpkg 1.0.0, - oldpkg"]
    compile_ = next(c for c in box.calls if "compile" in c)
    assert "cryptography>=50.0.2,<51" in Path(compile_[compile_.index("-c") + 1]).read_text()


def test_an_unreadable_pypi_read_is_a_note_not_a_fault(tmp_path):
    f, _box, _lhpc = _refresh(tmp_path, REFRESHED,
                              _PyPI(click=RuntimeError("cannot read PyPI click: HTTP 500")))
    assert f.status == "move"
    assert f.notes == "LHPC libraries, newest version not readable this run: click"


def test_a_fenced_text_cannot_close_its_own_fence():
    # `pins` text goes into the bot's issue: with its own ``` it would end the block and render
    text = "x\n```\n[click](https://x.example) @someone\n````"
    lines = pc.fenced(text, pc.LOCK_DIFF_MAX).splitlines()
    fence = lines[0]
    assert set(fence) == {"`"} and lines[-1] == fence and lines[1:-1] == text.splitlines()
    assert not [ln for ln in lines[1:-1] if ln.lstrip().startswith(fence)]
