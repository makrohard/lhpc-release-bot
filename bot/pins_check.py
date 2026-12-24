"""LHPC's Python pins, checked by the `pins` job before publication.

The lock check: `requirements.txt` must be what its pyproject resolves to on the
interpreter the image runs. It is regenerated outside the checkout and compared by CONTENT — per
requirement (name, version, environment marker, hashes) — so the file's own header and where
pip-tools puts the build backend are layout, not a difference. The bot rewrites it only through
its `lhpc-libraries` input, within each library's major.

The constraints check: a component whose build installs against
`{asset}/<name>-constraints.txt` breaks the whole run at prove when its upstream raises a dependency
floor above what that file pins: pip's ResolutionImpossible there is unattributable. So every moved
checkout such a step installs is resolved against its constraints file HERE, with pip's own
resolver, and the plan reports a conflict as a `prepare` stop: it names the requirement and the
pin when the conflicting pair can be proven, otherwise it carries pip's diagnostics. The bot never
edits a constraints file: raising a floor is a reviewed commit on LHPC's `dev`. The same goes for a
web page LHPC ships prebuilt (`PREBUILT_PAGE`): a move that changes its sources is refused here.
"""
from __future__ import annotations

import difflib
import hashlib
import itertools
import os
import re
import subprocess
import tempfile
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

from . import upstream as up

PYTHON = "python3.13"            # the interpreter the image runs (trixie's)
CONSTRAINTS = re.compile(r"^\{asset\}/(?P<file>[A-Za-z0-9._-]+-constraints\.txt)$")
# Checkouts whose web page LHPC ships built (lhpc/data/*-dist): the git pathspecs that page is built
# from. MeshChat's tailwind.config.js also reads the class names in these files anywhere under src/.
PREBUILT_PAGE = {"src/meshchat": ("src/frontend", "package.json", "package-lock.json",
                                  "vite.config.js", "tailwind.config.js", "postcss.config.js",
                                  *(f":(glob)src/**/*.{ext}" for ext in
                                    ("vue", "js", "ts", "jsx", "tsx", "html")))}
RUNTIME_SRC = re.compile(r"^\{runtime\}/(?P<path>src/[A-Za-z0-9._-]+)$")
NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
NAMED_URL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\s*(\[[^\]]*\])?\s*@")   # PEP 508 `name @ url`
# The only declared form read (before a `;` marker): a PEP 508 name, extras, versions. A version
# is a closed charset (no `/`, blank, `,`, `;`, parenthesis), so no path or URL fits in it.
_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
_SPEC = r"(?:===|~=|==|!=|<=|>=|<|>)\s*[A-Za-z0-9.*+!_-]+"
_SPECS = rf"{_SPEC}(?:\s*,\s*{_SPEC})*(?:\s*,)?"
LINE = re.compile(rf"(?P<name>{_NAME})\s*"
                  rf"(?:\[\s*(?P<extras>{_NAME}(?:\s*,\s*{_NAME})*)?\s*,?\s*\])?"
                  rf"\s*(?:\(\s*(?P<pspecs>{_SPECS})\s*\)|(?P<specs>{_SPECS}))?")
ARCHIVE = (".whl", ".zip", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz", ".tar.xz", ".txz",
           ".tar.lz", ".tlz", ".tar.lzma")             # a file name pip would install, not a name
CONFLICT_MAX = 4000


class CheckFailed(RuntimeError):
    """A check that could not pass. `cli` turns it into `Stop("prepare", …)`."""

    def __init__(self, observed: str, next_action: str, detail: str = ""):
        super().__init__(observed)
        self.observed, self.next_action, self.detail = observed, next_action, detail


class InputFailed(CheckFailed):
    """The INPUT was judged and does not work: its pin is kept and the rest goes on. Raised only
    where that judgement is made. Every other CheckFailed stops the run."""


CALL_BOUND = 300         # s, one git or pip call (measured: venv 1.6 s, pip-tools install 1.6 s, compile 2.8 s)
BOUND = 10 * 60          # s, all checks of one run together; the `pins` job has 20 min


def run(argv, cwd=None, timeout=CALL_BOUND) -> subprocess.CompletedProcess:
    """THE seam: every process this module starts goes through here, with its real argv. A call
    that outlives its bound is a failed call (124), so it becomes the check's own Stop."""
    try:
        return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, errors="replace",
                              check=False, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", f"`{' '.join(map(str, argv[:4]))} …` "
                                                          f"timed out after {timeout:.0f} s")
    except OSError as exc:                          # no such program, not executable, bad cwd
        return subprocess.CompletedProcess(argv, 127, "", f"`{' '.join(map(str, argv[:4]))} …` "
                                                          f"could not be started ({exc})")


def _judged(code: int) -> bool:
    """A failed call that ran to its end says something about the input; one cut off (124), never
    started (127) or killed by a signal (negative) says nothing."""
    return code > 0 and code not in (124, 127)


class Clock:
    """One bound for all checks of a run: a call gets at most CALL_BOUND, never more than is
    left; with nothing left it is not started (124)."""

    def __init__(self, seconds: float = BOUND):
        self.end = time.monotonic() + seconds

    def call(self, runner, argv, cwd=None):
        # Every pip and git call of these checks runs third-party code (a build backend, a
        # setup.py). They run in the `pins` job; next to the release token they refuse.
        if os.environ.get("AUTO_RELEASE_TOKEN"):
            raise CheckFailed("the Python pin checks refuse to run next to the release token",
                              "Run them only in the `pins` job (no release token; release.yml).")
        left = self.end - time.monotonic()
        if left <= 0:
            return subprocess.CompletedProcess(argv, 124, "", f"`{' '.join(map(str, argv[:4]))} …` "
                                                              "not started: the checks' bound is spent")
        return runner(argv, cwd=cwd, timeout=min(CALL_BOUND, left))


def canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def fenced(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) > limit:
        text = text[:limit] + "\n… (cut)"
    # a fence longer than any backtick run inside: the text cannot close it
    fence = "`" * max(3, 1 + max((len(r) for r in re.findall(r"`+", text)), default=0))
    return f"{fence}\n{text}\n{fence}"


def interpreter(python: str, runner=run, clock=None) -> tuple:
    """(executable, version) of `python`, as that interpreter reports them itself."""
    r = (clock or Clock()).call(runner, [python, "-c",
                                         "import sys; print(sys.executable); print(sys.version)"])
    if r.returncode != 0:
        raise CheckFailed(f"`{python}` cannot be run: {r.stderr.strip()[:300]}",
                          "Give the `pins` job a Python 3.13 (`actions/setup-python`).")
    exe, _, version = r.stdout.strip().partition("\n")
    if not version.startswith("3.13."):
        raise CheckFailed(f"`{python}` is {exe} (Python {version.split()[0] if version else '?'}),"
                          " not Python 3.13, the interpreter the image runs",
                          "Give the `pins` job a Python 3.13 (`actions/setup-python`).")
    return exe, version.split()[0]


# ---- the lock check: requirements.txt is what its pyproject resolves to -----------------------

LOCK = "requirements.txt"  # LHPC's lock

# pip-tools 7.4.1 crashes on pip 25.x ("'function' object has no attribute 'cache_clear'"), so
# both are pinned. `--no-annotate`: no `# via` lines naming this run's temp path. `--build-deps-for
# editable`: the build backend the lock carries for LHPC's `--no-build-isolation -e .`.
# `--no-reuse-hashes`: pip-compile otherwise copies a kept pin's hashes from the output file it is
# seeded with (the committed lock), so a stale or tampered hash set would compare equal (measured).
LOCK_TOOLS = ("pip==24.2", "pip-tools==7.4.1")
COMPILE = ("--generate-hashes", "--no-reuse-hashes", "--allow-unsafe", "--strip-extras", "--no-header",
           "--no-annotate", "--no-emit-index-url", "--build-deps-for", "editable")
LOCK_DIFF_MAX = 8000
ENTRY = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*==\s*(?P<ver>[^\s;]+)"
                   r"\s*(?:;\s*(?P<marker>.*))?$")


def lock_entries(text: str) -> list:
    """The content of a hashed requirements file, one normalized line per requirement, sorted:
    `name==version ; marker | hash hash …`. Comments, blank lines, line continuations and order
    are layout. A line that is not `name==version` is kept as it reads, so it still compares."""
    joined = re.sub(r"\\\n", " ", text)
    out = []
    for raw in joined.splitlines():
        line = " ".join(raw.split("#", 1)[0].split())
        if not line:
            continue
        head, *hashes = line.split(" --hash=")
        m = ENTRY.match(head.strip())
        if not m:
            out.append(f"unparsed: {line}")
            continue
        marker = " ".join((m["marker"] or "").replace("'", '"').split())
        out.append(f"{canonical(m['name'])}=={m['ver']}" + (f" ; {marker}" if marker else "")
                   + " | " + " ".join(sorted(h.strip() for h in hashes)))
    return sorted(out)


def lock_argvs(python: str, venv: Path, out: Path, pyproject: Path, extra=()) -> list:
    vpy = str(venv / "bin" / "python")
    return [[python, "-m", "venv", str(venv)],
            [vpy, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", *LOCK_TOOLS],
            [vpy, "-m", "piptools", "compile", *COMPILE, *extra, "--output-file", str(out),
             str(pyproject)]]


def _committed_lock(lhpc: Path, ref: str) -> str:
    if not (lhpc / LOCK).is_file():
        raise CheckFailed(f"LHPC `{ref}` has no {LOCK}",
                          f"Release LHPC with its lock named {LOCK} (LHPC 0.16.3 or later). "
                          "Nothing was pushed.")
    return _read(lhpc / LOCK, f"LHPC `{ref}`")


REMEDY = ("On `dev`, run the command in the bot's `prepare` (bot/pins_check.py), commit the lock, "
          "release it. Nothing was pushed.")


def check_lock(lhpc: Path, runner=run, python=PYTHON, clock=None, ref: str = "main") -> str:
    """The lock check on LHPC's `ref` checkout: the summary line, or CheckFailed on a difference
    or on any failure."""
    text = _committed_lock(lhpc, ref)
    clock = clock or Clock()
    exe, version = interpreter(python, runner, clock)
    remedy = REMEDY
    with tempfile.TemporaryDirectory(prefix="lhpc-lock-") as t:
        out = Path(t) / LOCK
        committed = lock_entries(text)
        out.write_text(text)                    # pip-compile keeps the versions already there
        for argv in lock_argvs(python, Path(t) / "venv", out, lhpc / "pyproject.toml"):
            r = clock.call(runner, argv, cwd=t)
            if r.returncode != 0:
                raise CheckFailed(f"{LOCK} could not be regenerated", remedy,
                                  fenced(r.stderr, LOCK_DIFF_MAX))
        regenerated = lock_entries(_read(out, "the regenerated lock"))
    if committed != regenerated:
        diff = "\n".join(difflib.unified_diff(committed, regenerated, f"{LOCK} ({ref})",
                                              f"{LOCK} (regenerated)", lineterm=""))
        raise CheckFailed(f"{LOCK} on {ref} is not what its pyproject resolves to",
                          remedy, fenced(diff, LOCK_DIFF_MAX))
    return f"{LOCK} is current (compiled with {exe}, Python {version})."


# ---- the refresh: `[extra.<name>]` of kind `lhpc-lock` moves LHPC's libraries -------------------
# Forward only and never into a new major version (a new major is a hand item): every locked
# package is constrained to `>=locked,<next major`. pyproject's own ranges still apply. The moved
# lock is written in the edit and then proved by `check_lock`, like any lock.

def _by_name(entries) -> dict:
    """`{name: (version, entry)}`; a line `lock_entries` could not parse is its own name."""
    out = {}
    for e in entries:
        head = e.split(" | ", 1)[0].split(" ; ", 1)[0]
        name, _, ver = head.partition("==")
        out[name if ver else e] = (ver, e)
    return out


def _major(version: str):
    m = re.match(r"\d+", version or "")
    return int(m.group()) if m else None


def caps(entries) -> str:
    """The refresh's constraints file: each locked package at least at its version, below its
    next major."""
    lines = []
    for name, (ver, _e) in sorted(_by_name(entries).items()):
        major = _major(ver)
        if major is not None:
            lines.append(f"{name}>={ver},<{major + 1}")
    return "\n".join(lines) + "\n"


def refresh_lock(lhpc: Path, out: Path, runner=None, python=PYTHON, clock=None,
                 ref: str = "main") -> tuple:
    """LHPC's lock recompiled with `--upgrade` under `caps`, into `out/<LOCK>` (outside the
    checkout). Returns `(old entries, new entries)`; raises CheckFailed on any failure.
    `runner` defaults to `run`, looked up at call time (the plan stage's test seam)."""
    runner = runner or run
    old = lock_entries(_committed_lock(lhpc, ref))
    clock = clock or Clock()
    interpreter(python, runner, clock)
    out.mkdir(parents=True, exist_ok=True)
    (out / "caps.txt").write_text(caps(old))
    for argv in lock_argvs(python, out / "venv", out / LOCK, lhpc / "pyproject.toml",
                           extra=("--upgrade", "-c", str(out / "caps.txt"))):
        r = clock.call(runner, argv, cwd=str(out))
        if r.returncode != 0:
            # The venv and the pip-tools install are our own tools; the compile judges the libraries.
            failed = InputFailed if "compile" in argv and _judged(r.returncode) else CheckFailed
            raise failed(f"{LOCK} could not be refreshed",
                         "Hold `[extra.lhpc-libraries]` in policy.toml until it compiles.",
                         fenced(r.stderr, LOCK_DIFF_MAX))
    return old, lock_entries(_read(out / LOCK, "the refreshed lock"))


def lock_changes(old, new) -> str:
    """The moves, readable: `click 8.5.0 -> 8.5.1`, `cffi 2.1.1 (new files)`, `+ new 1.0`,
    `- gone`."""
    a, b = _by_name(old), _by_name(new)
    out = []
    for name in sorted(a.keys() | b.keys()):
        if name not in b:
            out.append(f"- {name}")
        elif name not in a:
            out.append(f"+ {name} {b[name][0]}".rstrip())
        elif a[name][0] != b[name][0]:
            out.append(f"{name} {a[name][0]} -> {b[name][0]}")
        elif a[name][1] != b[name][1]:
            out.append(f"{name} {b[name][0]} (new files)")
    return ", ".join(out)


def newer_majors(entries, remote) -> str:
    """Summary-only notes: a newer major on PyPI (never moved), and a read that failed (never a
    fault: the move does not depend on these reads)."""
    majors, unread = [], []
    for name, (ver, _e) in sorted(_by_name(entries).items()):
        try:
            latest = remote.latest_pypi(name)
        except Exception:                                          # noqa: BLE001 (information)
            unread.append(name)
            continue
        if None not in (_major(latest), _major(ver)) and _major(latest) > _major(ver):
            majors.append(f"{name} {latest}")
    notes = []
    if majors:
        notes.append("LHPC libraries, newer major not moved (a hand item): " + ", ".join(majors))
    if unread:
        notes.append("LHPC libraries, newest version not readable this run: " + ", ".join(unread))
    return "\n".join(notes)


def _digest(entries) -> str:
    return hashlib.sha256("\n".join(entries).encode()).hexdigest()[:12]


def lock_finding(name: str, rule: dict, lhpc: Path, new: list, remote, fault: str = "",
                 refused: str = "", ref: str = "main"):
    """One `up.Finding` for LHPC's libraries, from the committed lock, the refreshed entries
    `new` (or the refresh's `fault`, or why its lock is `refused`: the committed one then ships)
    and this job's own policy rule. `detail` names the moves only (it becomes the release bullet);
    `notes` carries what only the run summary shows. Track `manual` reports the moves and never
    moves, as every other input."""
    base = {"key": f"extra.{name}", "track": rule.get("track", "manual")}
    frozen = up.freeze_of(rule, base["key"])[0]
    try:
        old = lock_entries(_committed_lock(lhpc, ref))
    except CheckFailed as exc:
        return up.Finding(status="fault", detail=f"{exc.observed}\n{exc.detail}".strip(), **base)
    if frozen:
        return up.Finding(status="frozen", detail=f"held: {frozen}", current=_digest(old), **base)
    if fault:
        return up.Finding(status="fault", detail=fault, **base)
    if refused:
        return up.Finding(status="skipped", detail=f"the committed {LOCK} is kept:\n{refused}",
                          current=_digest(old), **base)
    moved = "manual" if base["track"] == "manual" else "move"
    return up.Finding(status=moved if new != old else "at-pin", current=_digest(old),
                      candidate=_digest(new), detail=lock_changes(old, new),
                      notes=newer_majors(new, remote), **base)


# The refreshed lock comes from the `pins` job, where third-party build code ran, so the job
# that holds the release token reads it as untrusted: only the libraries already locked, at
# their committed majors and markers, at a plain release version (PEP 440 public form), each
# with sha256 hashes. Anything else is a hand item (REMEDY).
VERSION = re.compile(r"[0-9]+(\.[0-9]+)*((a|b|rc)[0-9]+)?(\.post[0-9]+)?(\.dev[0-9]+)?")
HASH = re.compile(r"sha256:[0-9a-f]{64}")


def checked_lock(lhpc: Path, text: str, ref: str = "main") -> list:
    """The entries of the refreshed lock `text`, or CheckFailed naming the first rule it breaks
    (its offending part fenced in the detail)."""
    old = _by_name(lock_entries(_committed_lock(lhpc, ref)))
    entries = lock_entries(text)
    new = _by_name(entries)

    def refuse(rule: str, what: str):
        raise InputFailed(f"the refreshed {LOCK} from the `pins` job is refused: {rule}", REMEDY,
                          fenced(what, LOCK_DIFF_MAX))

    for e in entries:
        if e.startswith("unparsed: "):
            refuse("a line is not `name==version`", e)
    if new.keys() != old.keys() or len(entries) != len(new):
        refuse("it adds, drops or repeats a library",
               lock_changes(lock_entries(_committed_lock(lhpc, ref)), entries))
    for name, (ver, e) in sorted(new.items()):
        head, _, hashes = e.partition(" | ")
        if not VERSION.fullmatch(ver):
            refuse("a version is not a plain release number", e)
        if _major(ver) != _major(old[name][0]):
            refuse("a version leaves its committed major", e)
        if head.partition(" ; ")[2] != old[name][1].partition(" | ")[0].partition(" ; ")[2]:
            refuse("a marker differs from the committed one", e)
        if not hashes.split() or not all(HASH.fullmatch(h) for h in hashes.split()):
            refuse("a hash is not `sha256:<64 hex>`", e)
    return entries


def render(entries) -> str:
    """Lock lines from normalized entries, in pip-compile's layout: `name==version[ ; marker]`,
    then one `--hash=` line per hash, joined by ` \\`."""
    out = []
    for e in entries:
        head, _, hashes = e.partition(" | ")
        out.append(" \\\n".join([head] + [f"    --hash={h}" for h in hashes.split()]) + "\n")
    return "".join(out)


def write_lock(lhpc: Path, entries, ref: str = "main") -> None:
    """The lock into the checkout: the committed file's leading comment lines (pip-compile writes
    no header) + `render(entries)`. The only writer, so nothing but an entry reaches pip."""
    lines = _committed_lock(lhpc, ref).splitlines(keepends=True)
    head = "".join(itertools.takewhile(lambda ln: ln.startswith("#"), lines))
    (lhpc / LOCK).write_text(head + render(entries))


# ---- the constraints check: a moved constraints-pinned checkout still fits its file -----------

@dataclass(frozen=True)
class Governed:
    """One checkout a constraints file governs."""
    component: str            # the component whose build step carries `-c {asset}/<file>`
    checkout: str             # its source path, e.g. src/meshcore-cli
    subdir: str               # where the declared dependencies live inside it ("" or "backend")
    names: tuple              # a named-list step installs exactly these; () = all declared
    constraints: str          # the file under lhpc/data


def _step_lists(comp: dict):
    for value in comp.values():
        if isinstance(value, list) and value and all(isinstance(s, dict) for s in value):
            for step in value:
                if isinstance(step.get("argv"), list):
                    yield step["argv"]


def _pip_install(argv) -> list:
    """The positional arguments of a `pip install` argv (options and their values dropped)."""
    if not argv or not argv[0].endswith("pip") or "install" not in argv:
        return []
    out, skip = [], False
    for tok in argv[argv.index("install") + 1:]:
        if skip:
            skip = False
        elif tok in ("-c", "-r", "--constraint", "--requirement", "-i", "--index-url"):
            skip = True
        elif not tok.startswith("-"):
            out.append(tok)
    return out


def governed(manifest_text: str) -> list:
    """Every checkout a `-c {asset}/<name>-constraints.txt` build step governs, read from the
    manifest: its component's own source (`./<sub>` names where in it the dependencies are
    declared) plus every `{runtime}/src/<path>` checkout the same component installs (the
    openhop repeater, installed `--no-deps` beside meshcore-node's constraints step). A step that
    installs a named list governs those names only."""
    out = []
    for stack in tomllib.loads(manifest_text).get("stack", []):
        for comp in stack.get("component", []):
            own = (comp.get("source") or {}).get("path", "")
            steps = list(_step_lists(comp))
            runtime = [RUNTIME_SRC.match(a)["path"] for s in steps for a in _pip_install(s)
                       if RUNTIME_SRC.match(a)]
            for argv in steps:
                # Skip unrelated constraints, such as MeshChat's node wheel constraint,
                # and select the first matching asset constraints file.
                m = next((CONSTRAINTS.match(argv[i + 1]) for i, tok in enumerate(argv[:-1])
                          if tok in ("-c", "--constraint") and CONSTRAINTS.match(argv[i + 1])), None)
                args = _pip_install(argv)
                if not m or not args:
                    continue
                names = tuple(a for a in args if a != "." and not a.startswith("./")
                              and not RUNTIME_SRC.match(a))
                sub = next((a[2:].rstrip("/") for a in args if a.startswith("./")), "")
                for path in dict.fromkeys([own, *runtime]):
                    if path:
                        out.append(Governed(comp["id"], path, sub if path == own else "", names,
                                            m["file"]))
    return out


def _read(path: Path, what: str, failed=CheckFailed) -> str:
    """A fetched or shipped text file; unreadable or not text is `failed`."""
    try:
        return path.read_text()
    except (OSError, UnicodeDecodeError) as exc:
        raise failed(f"{what}: {path.name} cannot be read ({exc})",
                     "Hold the pin until it reads again. Nothing was pushed.") from None


def declared(base: Path, names: tuple, what: str = "the checkout") -> list:
    """The requirements a checkout declares statically (`[project] dependencies`, else
    `requirements.txt`), each as `written()` writes it. A direct-URL requirement (`name @ git+…`)
    is dropped: such a source has its own pin. For a named-list step, only those names (a bare
    name where none is declared).
    Every way the metadata cannot be read is an InputFailed naming `what` and the file."""
    reqs = None
    pp = base / "pyproject.toml"
    hold = "Hold the pin until its metadata reads again. Nothing was pushed."
    if pp.is_file():
        try:
            project = tomllib.loads(_read(pp, what, InputFailed)).get("project", {})
        except tomllib.TOMLDecodeError as exc:
            raise InputFailed(f"{what}: pyproject.toml is not valid TOML ({exc})", hold) from None
        reqs = project.get("dependencies") if isinstance(project, dict) else None
        if reqs is not None and not (isinstance(reqs, list)
                                     and all(isinstance(r, str) for r in reqs)):
            raise InputFailed(f"{what}: pyproject.toml's `[project] dependencies` is not a list "
                              "of strings", hold)
    source = "pyproject.toml"
    if reqs is None and (base / "requirements.txt").is_file():
        source = "requirements.txt"
        reqs = [ln.split("#", 1)[0].strip()
                for ln in _read(base / "requirements.txt", what, InputFailed).splitlines()]
        reqs = [r for r in reqs if r]
    by_hand = "Hold the pin, or do the bump by hand. Nothing was pushed."
    if reqs is None:
        raise InputFailed(f"{what} declares no dependencies statically (no `[project] "
                          "dependencies`, no requirements.txt)", by_hand)
    # Every option line stops, in either file, with no allowlist: pip splits a line with shlex,
    # takes a prefix of a long option and an attached value (`--pre "-r" f`, `--requiremen=f`,
    # `-rf` all include f), so no reading here can match pip's. A bump needing one is by hand.
    opts = [r for r in reqs if r.strip().startswith("-")]
    if opts:
        raise InputFailed(f"{what}: {source} has an option line this check does not read "
                          f"({opts[0]})", by_hand)
    # Any other line that is not a package name with versions stops too (a URL, a path, an
    # archive): it names no package this check can pin, and pip would fetch and build whatever it
    # points at. A named URL (`name @ url`) is not one: it is dropped below (its own pin).
    # pip gets only what our code writes from the parse, never the checkout's text.
    parsed = []
    for r in reqs:
        if NAMED_URL.match(r.split(";", 1)[0].strip()):              # PEP 508 `name @ url`
            continue
        if not (w := written(r)):
            raise InputFailed(f"{what}: {source} has a URL or path requirement this check does "
                              f"not read ({r})", by_hand)
        parsed.append(w)
    if not names:
        return [line for _, line in parsed]
    want = {canonical(n) for n in names}
    keep = [(name, line) for name, line in parsed if canonical(name) in want]
    have = {canonical(name) for name, _ in keep}
    return [line for _, line in keep] + [n for n in names if canonical(n) not in have]


def written(line: str):
    """(name, requirement) for one declared line: the requirement written by our code from one
    parse (name, extras, versions without blanks, the marker as written). None when the line is
    not that form, or its name or written head ends in an archive name (pip installs that file;
    pip also reads `pkg>=1.0.zip` as one)."""
    head, _, marker = line.partition(";")
    m = LINE.fullmatch(head.strip())
    if not m or m["name"].lower().endswith(ARCHIVE):
        return None
    extras = [e.strip() for e in (m["extras"] or "").split(",") if e.strip()]
    specs = [re.sub(r"\s+", "", s) for s in re.findall(_SPEC, m["pspecs"] or m["specs"] or "")]
    out = m["name"] + (f"[{','.join(extras)}]" if extras else "") + ",".join(specs)
    if out.lower().endswith(ARCHIVE):
        return None
    return m["name"], out + (f"; {marker.strip()}" if marker.strip() else "")


def _conflict(output: str):
    """(requirement, through, pin) from pip's "The conflict is caused by:" block, which only a run
    without `--quiet` prints (on stdout, measured). `through` names the package that requires it
    ("" for the checkout's own requirement): the first one on a constrained name that provably
    excludes its pin. None when the block names no such pair."""
    block = output.split("The conflict is caused by:", 1)
    if len(block) < 2:
        return None
    needs, pins = [], {}
    for ln in block[1].splitlines()[1:]:
        if not ln.startswith("    "):
            break
        ln = ln.strip()
        if m := re.fullmatch(r"The user requested \(constraint\) (.+)", ln):
            if NAME.match(m[1]):
                pins[canonical(NAME.match(m[1])[1])] = m[1]
        elif m := re.fullmatch(r"The user requested (.+)", ln):
            needs.append((m[1], ""))
        elif m := re.fullmatch(r"(\S+) (\S+) depends on (.+)", ln):
            needs.append((m[3], f"{m[1]} {m[2]}"))
    for req, through in needs:
        name = canonical(NAME.match(req)[1]) if NAME.match(req) else ""
        if name in pins and _excludes(req, pins[name]):
            return req, through, pins[name]
    return None


RELEASE = re.compile(r"\d+(?:\.\d+)*")
CLAUSE = re.compile(r"\s*(~=|==|!=|<=|>=|<|>)\s*(\S+?)\s*")


def _release(text: str):
    return tuple(int(p) for p in text.split(".")) if RELEASE.fullmatch(text) else None


def _excludes(req: str, pin: str) -> bool:
    """True only when `req` provably excludes the version `pin` (`name==X`) fixes: one
    clause rules it out, comparing plain release numbers (`1.9` = `1.9.0`). A pre-release, a
    wildcard or anything else is not proven."""
    pinned = CLAUSE.fullmatch(pin[NAME.match(pin).end():].split(";", 1)[0])
    v = _release(pinned[2]) if pinned and pinned[1] == "==" else None
    spec = re.sub(r"^\[[^\]]*\]", "", req[NAME.match(req).end():].split(";", 1)[0].strip())
    if v is None or not spec:
        return False
    for clause in spec.split(","):
        m = CLAUSE.fullmatch(clause)
        x = _release(m[2]) if m else None
        if x is None:
            continue
        n = max(len(v), len(x))
        a, b = v + (0,) * (n - len(v)), x + (0,) * (n - len(x))
        if {"~=": a < b, ">=": a < b, ">": a <= b, "<": a >= b, "<=": a > b, "==": a != b,
                "!=": a == b}[m[1]]:
            return True
    return False


def resolve(python: str, reqs: list, constraints: Path, tmp: Path, extra=(), runner=run,
            clock=None, quiet=True):
    """pip's resolver, nothing installed: (returncode, stderr; with quiet=False stdout + stderr,
    where pip prints the conflict's cause). `--` ends pip's options, so no requirement is read
    as one; each call runs pip in its own fresh empty directory."""
    argv = [python, "-m", "pip", "install", "--dry-run", "--ignore-installed",
            *(["--quiet"] if quiet else []), "--report", str(tmp / "report.json"), *extra, "-c",
            str(constraints), "--", *reqs]
    cwd = tempfile.mkdtemp(prefix="pip-cwd-", dir=tmp)   # empty: no relative requirement
    r = (clock or Clock()).call(runner, argv, cwd=cwd)      # names a local file
    return r.returncode, r.stderr if quiet else (r.stdout or "") + (r.stderr or "")


def check_page(f, co: Path, runner, clock) -> None:
    """A page LHPC ships prebuilt still fits the candidate (checked out in `co`): nothing it is
    built from differs between the pin and the candidate."""
    if f.key not in PREBUILT_PAGE:
        return
    # One try, here and in check_constraints: these checks share one bound, and nothing is pushed yet.
    # A failed fetch keeps that pin; in the last check of all moved pins together it stops the plan.
    r = clock.call(runner, ["git", "-C", str(co), "fetch", "-q", "--depth", "1", f.remote,
                            f.current])
    if r.returncode == 0:
        r = clock.call(runner, ["git", "-C", str(co), "diff", "--name-only", f.current,
                                f.candidate, "--", *PREBUILT_PAGE[f.key]])
    if r.returncode != 0:
        failed = InputFailed if _judged(r.returncode) else CheckFailed
        raise failed(f"`{f.key}` {f.current[:9]} could not be compared with {f.candidate[:9]}",
                     "Re-run; if it persists, hold the pin.", fenced(r.stderr, CONFLICT_MAX))
    if r.stdout.strip():
        raise InputFailed(f"`{f.key}` {f.candidate[:9]} changes the sources of the web page LHPC "
                          "ships prebuilt: on LHPC's `dev`, rebuild the page from this commit and "
                          "move the pin with it", "Nothing was pushed.",
                          fenced(r.stdout, CONFLICT_MAX))


def check_constraints(lhpc: Path, manifest_text: str, moved, runner=run, python=PYTHON,
                      clock=None, pages=True) -> str:
    """The constraints check. `moved` = the findings that move (key = source path, candidate,
    remote); `pages=False`: their prebuilt pages were compared already. Returns the summary; raises
    CheckFailed on a conflict or a failure to judge."""
    by_path = {f.key: f for f in moved}
    todo = [g for g in governed(manifest_text) if g.checkout in by_path]
    if not todo:
        return "Constraints check: no moved pin is installed against a constraints file."
    clock = clock or Clock()
    interpreter(python, runner, clock)
    lines = []
    for g in todo:
        f = by_path[g.checkout]
        with tempfile.TemporaryDirectory(prefix="lhpc-constraints-") as t:
            tmp, co = Path(t), Path(t) / "checkout"
            for argv in (["git", "init", "-q", str(co)],
                         ["git", "-C", str(co), "fetch", "-q", "--depth", "1", f.remote,
                          f.candidate],
                         ["git", "-C", str(co), "checkout", "-q", "FETCH_HEAD"]):
                r = clock.call(runner, argv)
                if r.returncode != 0:
                    failed = (CheckFailed if argv[1] == "init" or not _judged(r.returncode)
                              else InputFailed)
                    raise failed(f"`{g.checkout}` {f.candidate[:9]} could not be fetched to "
                                 "check it against its constraints",
                                 "Re-run; if it persists, hold the pin.",
                                 fenced(r.stderr, CONFLICT_MAX))
            if pages:
                check_page(f, co, runner, clock)
            reqs = declared(co / g.subdir if g.subdir else co, g.names,
                            f"`{g.checkout}` {f.candidate[:9]}")
            venv = tmp / "venv"
            r = clock.call(runner, [python, "-m", "venv", str(venv)])
            if r.returncode != 0:
                raise CheckFailed("a scratch venv could not be created", "Re-run.",
                                  fenced(r.stderr, CONFLICT_MAX))
            cfile = lhpc / "lhpc" / "data" / g.constraints
            code, err = resolve(str(venv / "bin" / "python"), reqs, cfile, tmp, runner=runner,
                                clock=clock)
            cause = None
            if _judged(code) and "ResolutionImpossible" in err:   # once more without --quiet, for the
                _, out = resolve(str(venv / "bin" / "python"), reqs, cfile, tmp, runner=runner,
                                 clock=clock, quiet=False)   # cause, while the scratch venv exists
                cause, err = _conflict(out), out or err
        if code == 0:
            lines.append(f"`{g.checkout}` {f.candidate[:9]}: fits {g.constraints}")
            continue
        remedy = (f"On `dev`, regenerate `{g.constraints}` for the new commit (its header "
                  f"procedure) and release it, or hold `{g.checkout}`. Nothing was pushed.")
        # `code` is the first call's: the second only looks for the cause and decides nothing.
        if cause:
            req, through, pin = cause
            raise InputFailed(f"{g.component} {f.candidate[:9]} needs {req}"
                              f"{f' (through {through})' if through else ''} but "
                              f"{g.constraints} pins {pin}", remedy, fenced(err, CONFLICT_MAX))
        failed = InputFailed if _judged(code) else CheckFailed
        raise failed(f"`{g.checkout}` {f.candidate[:9]} could not be resolved against "
                     f"{g.constraints}", remedy, fenced(err, CONFLICT_MAX))
    return "Constraints check:\n" + "\n".join(f"- {ln}" for ln in lines)
