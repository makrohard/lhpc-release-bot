"""What has moved upstream, and which of it this bot is allowed to move.

Pure decisions live in this module and are unit-tested; the git and HTTP calls sit behind
`Remote`, which the tests replace. Nothing here writes anything.
"""
from __future__ import annotations

import http.client
import json
import re
import subprocess
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from .gh import rate_limited

# A RELEASE tag is a whole name of optional `v` plus dot-separated numbers — the same shape
# LHPC's own `--source stable` accepts. A build-suffixed (`v2.8.0.7239fe8`) or prerelease
# (`1.8.2-pre`) name is a snapshot, not a release.
VERSION_TAG = re.compile(r"^v?\d+(\.\d+)*$")


def version_key(tag: str) -> tuple:
    return tuple(int(p) for p in tag.lstrip("v").split("."))


def newest_version_tag(tags) -> str:
    """The newest release-shaped tag, numerically. '' when none qualifies."""
    ok = [t for t in tags if VERSION_TAG.match(t)]
    return max(ok, key=version_key) if ok else ""


@dataclass
class Finding:
    """One tracked input, and what this run decided about it. Every input gets one, moved or
    not: a summary that lists only the movers implies the rest were checked and were current,
    which is exactly the thing a release must not imply."""
    key: str                       # source path, or extra.<name>
    track: str
    status: str                    # "at-pin" | "move" | "manual" | "frozen" | "skipped" | "fault"
    current: str = ""
    candidate: str = ""
    tag: str = ""
    detail: str = ""
    consumers: tuple = ()
    remote: str = ""
    branch: str = ""
    notes: str = ""                # the run summary only, never the release bullet

    @property
    def moves(self) -> bool:
        return self.status == "move"


@dataclass
class Remote:
    """Every outward call the watch makes. Replaced wholesale in tests.

    `token` authenticates the GitHub reads. They are all public, but anonymous requests share
    one small hourly quota per source IP, and a hosted runner's IP is shared with everybody
    else's jobs — so unauthenticated release lookups fail on a busy hour and the whole run
    refuses over a rate limit rather than over anything real.
    """
    workdir: Path
    token: str = ""
    _fetched: dict = field(default_factory=dict)

    def _repo(self, remote: str, branch: str) -> Path:
        """A bare-ish mirror of one branch, fetched once per (remote, branch) per run."""
        key = f"{remote}#{branch}"
        if key in self._fetched:
            return self._fetched[key]
        dest = self.workdir / re.sub(r"[^A-Za-z0-9_.-]", "_", key)
        dest.mkdir(parents=True, exist_ok=True)
        self._git(["init", "-q", str(dest)])
        self._git(["-C", str(dest), "remote", "add", "origin", remote], check=False)
        self._git(["-C", str(dest), "fetch", "-q", "--tags", "origin", branch])
        self._fetched[key] = dest
        return dest

    @staticmethod
    def _git(args, check=True) -> str:
        r = subprocess.run(["git", *args], capture_output=True, text=True, check=False,
                           timeout=600)
        if check and r.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()[:300]}")
        return r.stdout.strip()

    def branch_tip(self, remote: str, branch: str) -> str:
        return self._git(["-C", str(self._repo(remote, branch)), "rev-parse", "FETCH_HEAD"])

    def tags(self, remote: str, branch: str) -> list:
        d = self._repo(remote, branch)
        return [t for t in self._git(["-C", str(d), "tag", "-l"]).splitlines() if t]

    def commit_of_tag(self, remote: str, branch: str, tag: str) -> str:
        d = self._repo(remote, branch)
        return self._git(["-C", str(d), "rev-list", "-n", "1", tag])

    def is_ancestor(self, remote: str, branch: str, a: str, b: str) -> bool:
        d = self._repo(remote, branch)
        r = subprocess.run(["git", "-C", str(d), "merge-base", "--is-ancestor", a, b],
                           capture_output=True, check=False, timeout=120)
        return r.returncode == 0

    def describe(self, remote: str, branch: str, sha: str) -> str:
        d = self._repo(remote, branch)
        out = self._git(["-C", str(d), "describe", "--tags", "--always", sha], check=False)
        return out or sha[:7]

    def latest_release(self, repo: str) -> dict:
        """The newest release that is neither a draft nor a prerelease, as {tag, published}."""
        url = f"https://api.github.com/repos/{repo}/releases?per_page=30"
        headers = {"Accept": "application/vnd.github+json",
                   "User-Agent": "lhpc-release-bot"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:      # noqa: S310 (fixed host)
                data = json.load(r)
            if not isinstance(data, list):
                raise TypeError("the answer is no list")
            for rel in data:
                if not rel.get("draft") and not rel.get("prerelease"):
                    return {"tag": _text(rel["tag_name"]), "published": rel.get("published_at", "")}
            return {}
        except urllib.error.HTTPError as exc:
            if rate_limited(exc.code, exc.headers):     # skipped for the week, like an outage
                raise RuntimeError(f"cannot read releases of {repo}: rate limit "
                                   f"(HTTP {exc.code})") from None
            raise RuntimeError(f"cannot read releases of {repo}: {exc}") from None
        except (urllib.error.URLError, ValueError, OSError, http.client.HTTPException,
                KeyError, TypeError, AttributeError) as exc:        # the last three: another shape
            raise RuntimeError(f"cannot read releases of {repo}: {exc}") from None

    @staticmethod
    def page(url: str) -> str:
        req = urllib.request.Request(url, headers={"User-Agent": "release-bot"})   # one refuses urllib's
        try:
            with urllib.request.urlopen(req, timeout=30) as r:      # noqa: S310 (policy's https URL)
                return r.read().decode()
        except (urllib.error.URLError, ValueError, OSError, http.client.HTTPException) as exc:
            raise RuntimeError(f"cannot read {url}: {exc}") from None

    @staticmethod
    def latest_pypi(package: str) -> str:
        url = f"https://pypi.org/pypi/{package}/json"
        try:
            with urllib.request.urlopen(url, timeout=30) as r:      # noqa: S310 (fixed host)
                return _text(json.load(r)["info"]["version"])
        except (urllib.error.URLError, ValueError, KeyError, TypeError, OSError,
                http.client.HTTPException) as exc:
            raise RuntimeError(f"cannot read PyPI {package}: {exc}") from None


def _text(value) -> str:
    """A version or tag of an answer, which must be a text that says something."""
    if not isinstance(value, str) or not value:
        raise TypeError(f"{value!r} is no version")
    return value


def load_policy(path: Path) -> dict:
    return tomllib.loads(Path(path).read_text(encoding="utf-8"))


def policy_gaps(policy: dict, pinned_paths, dev_paths=()) -> list:
    """Reasons the policy and the manifest disagree. A new pinned source with no rule is a
    STOP: it must never be moved by a rule nobody wrote, nor silently left behind.

    `dev_paths` are the sources the controller's `dev` pins. A rule for one of them is not stale
    although the manifest checked (main) does not pin it yet: a new source's rule must exist
    BEFORE it reaches dev (the controller's CI checks that), so it is here while main lags. Such
    a rule is inert — a run examines only what its manifest pins. A rule pinned nowhere stops."""
    declared = set(policy.get("source", {}))
    actual = set(pinned_paths)
    gaps = [f"{p}: pinned in the manifest, absent from policy.toml" for p in sorted(actual - declared)]
    gaps += [f"{p}: in policy.toml, no longer pinned in the manifest"
             for p in sorted(declared - actual - set(dev_paths))]
    gaps += [f"extra.{name}: `with` names {rule['with']}, which has no rule in policy.toml"
             for name, rule in policy.get("extra", {}).items()
             if "with" in rule and rule["with"] not in declared]
    # A malformed hold is as fatal as a missing rule, and for the same reason: it decides whether
    # an input moves, so it must never be guessed at.
    return gaps + freeze_problems(policy)


HELD_UNTIL = re.compile(r"\d{4}-\d{2}-\d{2}")


def _is_date(value) -> bool:
    """A real YYYY-MM-DD calendar date: `2026-13-45` has the shape and is not one."""
    import datetime
    if not (isinstance(value, str) and HELD_UNTIL.fullmatch(value)):
        return False
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        return False
    return True


def today() -> str:
    """The UTC date a hold's `held_until` is compared with. A function so tests can set it."""
    import datetime
    return datetime.datetime.now(datetime.UTC).date().isoformat()


def freeze_of(rule: dict, key: str) -> tuple:
    """`(reason, problem)` for one policy entry. A nonblank reason is a hold; a problem is fatal.

    A freeze is a REASON, never a flag. `freeze = true` tells a maintainer nothing months later
    about what is being waited for, so only a nonblank string is accepted. Refusing the
    entry where a hold would be a lie matters as much: a manual input is never moved anyway.
    """
    until = rule.get("held_until")
    if until is not None and "freeze" not in rule:
        return "", f"{key}: held_until without a freeze"
    if "freeze" not in rule:
        return "", ""
    if until is not None and not _is_date(until):
        return "", f"{key}: held_until must be a YYYY-MM-DD date, got {until!r}"
    value = rule["freeze"]
    if not isinstance(value, str) or not value.strip():
        return "", f"{key}: freeze must be a nonblank reason string, got {value!r}"
    if rule.get("track") == "manual":
        return "", f"{key}: freeze on a manual input, which is never moved anyway"
    if until is not None and today() >= until:
        # A hold the BOT wrote expires: the pin moves again, and a green release thaws it. A
        # person's freeze has no `held_until` and never expires.
        return "", ""
    return value.strip(), ""


def expired_holds(policy: dict) -> list:
    """The keys whose bot-written hold has expired (`held_until` reached)."""
    out = []
    for table in ("source", "extra"):
        for name, rule in (policy.get(table) or {}).items():
            until = (rule or {}).get("held_until")
            if _is_date(until) and today() >= until:
                out.append(name if table == "source" else f"extra.{name}")
    return sorted(out)


def hand_freezes(policy: dict) -> dict:
    """{key: reason} of every freeze a person wrote: no `held_until`, so it never ends by itself."""
    out = {}
    for table in ("source", "extra"):
        for name, rule in (policy.get(table) or {}).items():
            key = name if table == "source" else f"extra.{name}"
            reason = freeze_of(rule or {}, key)[0]
            if reason and "held_until" not in rule:
                out[key] = reason
    return out


def freeze_problems(policy: dict) -> list:
    out = []
    for table in ("source", "extra"):
        for name, rule in (policy.get(table) or {}).items():
            key = name if table == "source" else f"extra.{name}"
            problem = freeze_of(rule or {}, key)[1]
            if problem:
                out.append(problem)
    return out


ORPHANED = ("the CURRENT pin is not on its branch any more (orphaned by a force-push?) — a release "
            "cannot be built on it")


def pin_fault(source, remote: Remote) -> str:
    """Why LHPC's own `pin-validation` would refuse `source`'s current pin, or "". An update may be
    left out only while the pin that then ships stands: on its branch, and named by its tag (a
    pin_tag upstream has must be the pin; one that is no tag must end in the pin's short sha)."""
    at = (source.remote, source.branch)
    if not remote.is_ancestor(*at, source.pin, remote.branch_tip(*at)):
        return ORPHANED
    if source.tag in remote.tags(*at):
        named = remote.commit_of_tag(*at, source.tag)
        return "" if named == source.pin else (
            f"the CURRENT pin's tag {source.tag} now names {named[:9]}, not the pin")
    sha = source.tag.rsplit("-", 1)[-1].removeprefix("g")
    if source.tag and not (re.fullmatch(r"[0-9a-f]{7,40}", sha) and source.pin.startswith(sha)):
        return f"the CURRENT pin's tag {source.tag} is gone upstream"
    return ""


def examine(source, rule: dict, remote: Remote) -> Finding:
    """Decide one git source. `source` is the manifest contract for one path."""
    track = rule.get("track", "")
    base = {"key": source.path, "track": track, "current": source.pin,
            "consumers": tuple(source.consumers), "remote": source.remote,
            "branch": source.branch}
    frozen = freeze_of(rule, source.path)[0]
    if track == "manual" or frozen:
        # Held or permanently manual, the report is the same shape: what upstream looks like, and
        # why this input is not following it. A frozen input keeps its declared `track` so the
        # hold can be lifted by deleting one line.
        status = "frozen" if frozen else "manual"
        why = frozen or rule.get("why", "")
        try:
            tip = remote.branch_tip(source.remote, source.branch)
            newest = newest_version_tag(remote.tags(source.remote, source.branch))
            ahead = tip != source.pin
            detail = (f"upstream {'has moved' if ahead else 'is at the pin'}"
                      + (f" (tip {tip[:9]}" + (f", newest tag {newest}" if newest else "") + ")"
                         if ahead else "")
                      + (f" — {why}" if why else ""))
            return Finding(status=status, candidate=tip if ahead else "", detail=detail, **base)
        except RuntimeError as exc:
            # A hold survives an unreadable upstream. Downgrading it to a fault would let a
            # transient lookup failure block every unrelated change in the same run.
            return Finding(status=status,
                           detail=f"upstream not readable ({exc})"
                                  + (f" — held: {why}" if why else ""), **base)

    def unusable(why: str, **more) -> Finding:
        """No update this run: the pin is kept while it stands, else a fault."""
        broken = pin_fault(source, remote)
        return Finding(status="fault" if broken else "skipped",
                       detail=f"{why}; {broken or 'pin kept'}", **more, **base)

    try:
        tip = remote.branch_tip(source.remote, source.branch)
        if not remote.is_ancestor(source.remote, source.branch, source.pin, tip):
            return Finding(status="fault", detail=ORPHANED, **base)
        if track == "tip":
            candidate, tag = tip, ""
        elif track == "tag":
            tag = newest_version_tag(remote.tags(source.remote, source.branch))
            if not tag:
                return unusable("no release-shaped tag upstream")
            candidate = remote.commit_of_tag(source.remote, source.branch, tag)
        elif track == "release":
            tag = remote.latest_release(_repo_of(source.remote)).get("tag", "")
            if not tag:
                return unusable("no published non-prerelease release")
            if tag not in remote.tags(source.remote, source.branch):
                return unusable(f"the newest release names the tag {tag}, which upstream does not have")
            candidate = remote.commit_of_tag(source.remote, source.branch, tag)
        else:
            return Finding(status="fault", detail=f"unknown track {track!r}", **base)

        if candidate == source.pin:
            broken = pin_fault(source, remote)      # the tag the manifest records, not the new one
            return Finding(status="fault" if broken else "at-pin", detail=broken,
                           candidate=candidate, tag=source.tag, **base)
        if not remote.is_ancestor(source.remote, source.branch, source.pin, candidate):
            return unusable("the candidate is not a descendant of the current pin — upstream "
                            "rewrote history or the tag left the branch",
                            candidate=candidate, tag=tag)
        if not remote.is_ancestor(source.remote, source.branch, candidate, tip):
            return unusable("the candidate is not on the declared branch",
                            candidate=candidate, tag=tag)
        described = tag or remote.describe(source.remote, source.branch, candidate)
        return Finding(status="move", candidate=candidate, tag=described, **base)
    except RuntimeError as exc:
        return _unreadable(exc, base)


# Words of a transfer that did not happen — the remote, DNS or the network, never the content.
# Anything else a git or HTTP read says (a missing ref, a rewritten branch, a 404) stays a fault.
UNREACHABLE = re.compile(
    r"Could not resolve host|Temporary failure in name resolution|Name or service not known|"
    r"Failed to connect|Connection (timed out|refused|reset)|timed out|"
    r"The requested URL returned error: 5\d\d|HTTP Error 5\d\d|rate limit|"
    r"RPC failed|early EOF|IncompleteRead|closed connection without response", re.IGNORECASE)


def _unreadable(exc: Exception, base: dict) -> Finding:
    """An upstream that could not be REACHED is skipped for this run, not a stop: the pin stays
    where it is and next week's run looks again. Every other read failure is a fault."""
    if UNREACHABLE.search(str(exc)):
        return Finding(status="skipped", detail=f"not reachable this run, pin kept ({exc})", **base)
    return Finding(status="fault", detail=str(exc), **base)


def unpaired(found, extras: dict) -> dict:
    """{key: why} of every move to leave out because its partner does not make it too. An extra
    with `with = "<source path>"` and that source move only as a pair: both can move, or are there
    already, and both name the same version."""
    by_key, kept = {f.key: f for f in found}, {}
    for name, rule in extras.items():
        if "with" not in rule or f"extra.{name}" not in by_key:
            continue
        a, b = pair = by_key[f"extra.{name}"], by_key.get(rule["with"])
        if b is None:                       # only dev pins it yet (`policy_gaps`)
            if a.moves:
                kept[a.key] = f"it moves only together with `{rule['with']}`, which main does not pin yet"
            continue
        goal = {f.key: f.tag.removeprefix("v") if f.status in ("move", "at-pin") else ""
                for f in pair}
        if goal[a.key] == goal[b.key]:
            continue
        for f, other in (pair, pair[::-1]):
            if f.moves:
                kept[f.key] = f"it moves only together with `{other.key}`, " + (
                    f"whose version would be {goal[other.key]}" if goal[other.key]
                    else f"which cannot move in this run ({other.status})")
    return kept


def _repo_of(remote_url: str) -> str:
    m = re.search(r"github\.com[/:]([^/]+/[^/]+?)(?:\.git)?$", remote_url)
    if not m:
        raise RuntimeError(f"not a GitHub remote: {remote_url}")
    return m.group(1)


def _version_parts(v: str):
    """A release-shaped version as a comparable tuple, or None. Same shape rule as the tags —
    one definition of "a version" for git tags and for the pins that are not git."""
    return version_key(v) if VERSION_TAG.match(v or "") else None


def _is_backwards(current: str, latest: str) -> str:
    """"" when `latest` is a legitimate forward move, else why it is not.

    Unorderable is refused too: a pin the bot cannot compare is a pin it must not move on its
    own, and saying so is cheaper than discovering it in a published release.
    """
    a, b = _version_parts(current), _version_parts(latest)
    if a is None or b is None:
        return "neither is a dotted numeric version" if a is None and b is None else (
            f"{current!r} is not a dotted numeric version" if a is None
            else f"{latest!r} is not a dotted numeric version")
    return "" if b > a else "numerically older"


def _page_key(version: str) -> tuple:
    """The numbers of a version, those before a `+` first: 21.0.13.1+2 is above 21.0.13+9."""
    return tuple(tuple(map(int, re.findall(r"\d+", part))) for part in version.partition("+"))


def _examine_page(rule: dict, base: dict, remote: Remote) -> Finding:
    """A pin that only a person moves, compared with what upstream's page offers: the highest version
    on it, the digest on it, or with `repo` the newest release. A page that cannot be read, or on
    which the pattern finds nothing, is no reason to stop a run."""
    try:
        pinned = re.search(rule["pin"], remote.page(rule["file"]), re.M)
        if not pinned:
            raise RuntimeError(f"no pin found in {rule['file']}")
        now = base["current"] = pinned[1]
        if "repo" in rule:
            newest = remote.latest_release(rule["repo"]).get("tag", "")
        else:
            newest = max(re.findall(rule["newest"], remote.page(rule["page"])), key=_page_key,
                         default="")
        if not newest:
            raise RuntimeError(f"no version found at {rule.get('repo') or rule['page']}")
    except RuntimeError as exc:
        return Finding(status="manual", detail=f"not read this time ({exc})", **base)
    ordered = "repo" not in rule and not newest.startswith("sha256:")
    if newest == now or ordered and _page_key(newest) <= _page_key(now):
        return Finding(status="at-pin", candidate=now, **base)
    return Finding(status="manual", candidate=newest,
                   detail=f"a newer version exists — {rule['why']}", **base)


def examine_extra(name: str, rule: dict, current: str, remote: Remote) -> Finding:
    """A pinned input that is not a git source: a fetched release, a pip version, or one a page is
    only compared with."""
    kind, track = rule.get("kind", ""), rule.get("track", "manual")
    base = {"key": f"extra.{name}", "track": track, "current": current}
    if kind == "page":
        return _examine_page(rule, base, remote)
    frozen = freeze_of(rule, f"extra.{name}")[0]
    try:
        if kind == "github-release":
            rel = remote.latest_release(rule["repo"])
            latest = rel.get("tag", "").lstrip("v")
        elif kind == "pypi":
            latest = remote.latest_pypi(rule["package"])
        else:
            return Finding(status="fault", detail=f"unknown extra kind {kind!r}", **base)
    except RuntimeError as exc:
        if frozen:
            return Finding(status="frozen",
                           detail=f"upstream not readable ({exc}) — held: {frozen}", **base)
        return _unreadable(exc, base)

    if not latest:
        return Finding(status="frozen" if frozen else "skipped",
                       detail="upstream published nothing readable"
                              + (f" — held: {frozen}" if frozen else "; pin kept"), **base)
    if latest == current:
        return Finding(status="frozen" if frozen else "at-pin", candidate=latest, tag=latest,
                       detail=f"held: {frozen}" if frozen else "", **base)
    if frozen:
        # Never a move, and never a fault either: a newer release is information, not evidence
        # that the problem being waited on is fixed.
        return Finding(status="frozen", candidate=latest, tag=latest,
                       detail=f"upstream is at {latest} — held: {frozen}", **base)
    # FORWARD ONLY, the same rule a git source gets. A git candidate must descend from the pin;
    # here there is no history to walk, so the versions are ordered instead. It matters because
    # GitHub returns releases newest-CREATED first: a hotfix cut on an older line after a newer
    # major is the first non-draft entry, and without this the bot would write that downgrade
    # into the manifest as an ordinary move.
    back = _is_backwards(current, latest)
    if back:
        return Finding(status="skipped", candidate=latest, tag=latest,
                       detail=f"upstream's newest is {latest}, behind the pinned {current} "
                              f"({back}) — a downgrade is never an automatic move; pin kept",
                       **base)
    if track == "manual":
        return Finding(status="manual", candidate=latest, tag=latest,
                       detail=f"{current} -> {latest} available"
                              + (f" — {rule['why']}" if rule.get("why") else ""), **base)
    return Finding(status="move", candidate=latest, tag=latest, **base)
