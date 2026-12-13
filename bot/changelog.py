"""Version scalars and changelog sections — the three files a release commit always touches.

LHPC pins `pyproject.toml`, `lhpc/version.py` and the first `## X.Y.Z` changelog heading to each
other in its own test suite, so these must move together or CI stops the release.
"""
from __future__ import annotations

import re

VERSION = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
HEADING = re.compile(r"^## (\d+\.\d+\.\d+)\s*$", re.M)


def next_patch(version: str) -> str:
    m = VERSION.match(version)
    if not m:
        raise ValueError(f"not a release triple: {version!r}")
    major, minor, patch = (int(x) for x in m.groups())
    return f"{major}.{minor}.{patch + 1}"


def set_pyproject_version(text: str, version: str) -> str:
    new, n = re.subn(r'^version = "[^"]*"', f'version = "{version}"', text, count=1, flags=re.M)
    if n != 1:
        raise ValueError("pyproject.toml: no version line to move")
    return new


def set_version_module(text: str, version: str) -> str:
    new, n = re.subn(r'__version__ = "[^"]*"', f'__version__ = "{version}"', text, count=1)
    if n != 1:
        raise ValueError("version.py: no __version__ to move")
    return new


def current_version(pyproject_text: str) -> str:
    m = re.search(r'^version = "([^"]+)"', pyproject_text, re.M)
    if not m:
        raise ValueError("pyproject.toml: no version line")
    return m.group(1)


UNRELEASED = re.compile(r"^## Unreleased[ \t]*\n", re.M)


def insert_section(changelog: str, version: str, bullets) -> str:
    """Put this release's section at the top, under the title, above the previous release.

    A `## Unreleased` section is what `dev` collected for this release: it is retitled
    `## <version>` and the bullets go first under the heading, so the release notes are dev's
    items plus the moves, and nothing shipped stays listed as unreleased."""
    if f"## {version}\n" in changelog:
        raise ValueError(f"the changelog already has a section for {version}")
    body = "".join(f"- {b}\n" for b in bullets)
    section = f"## {version}\n\n{body}\n"
    m = UNRELEASED.search(changelog)
    if m:
        rest = changelog[m.end():].lstrip("\n")
        return changelog[:m.start()] + section + rest
    m = HEADING.search(changelog)
    if m:
        return changelog[:m.start()] + section + changelog[m.start():]
    head, sep, rest = changelog.partition("\n")
    return f"{head}{sep}\n{section}{rest.lstrip(chr(10))}"


def section_of(changelog: str, version: str) -> str:
    """The bullets of one release's section, for the commit body and the release notes."""
    start = changelog.find(f"## {version}\n")
    if start < 0:
        return ""
    rest = changelog[start + len(f"## {version}\n"):]
    m = HEADING.search(rest)
    return rest[:m.start()].strip() if m else rest.strip()


def version_tuple(text: str) -> tuple:
    """`"0.3.15"` -> `(0, 3, 15)`, so versions compare as numbers and not as strings."""
    return tuple(int(part) for part in text.split("."))


NUMERIC_HEAD = re.compile(r"^[vV]?(\d+(?:\.\d+)*)")


def version_order(text: str) -> tuple:
    """`version_tuple`, but tolerant of a suffix: `"0.4.0rc1"` -> `(0, 4, 0)`.

    Changelog HEADINGS stay strict triples and are read with `version_tuple`. A version SCALAR on
    `dev` is written by a person and may carry a pre-release marker or PEP 440's optional `v` (in
    either case). The only question asked of it is whether `dev` has opened a later cycle than the
    release being merged back; treating it as unorderable would silently downgrade that cycle. An
    epoch (`1!0.4.0`) is not handled; LHPC uses none.
    """
    m = NUMERIC_HEAD.match(text.strip())
    if not m:
        raise ValueError(f"no version number in {text!r}")
    return tuple(int(part) for part in m.group(1).split("."))


def merge_back(dev_changelog: str, patch_section: str, patch_version: str) -> str:
    """Insert the released patch in VERSION ORDER, wherever that puts it.

    This is the ONE conflict resolved automatically, because it is the one that is guaranteed:
    a cycle starts by bumping the version on `dev`, so `dev` and a patch from `main` always
    collide on the changelog heading and on the two version scalars. Everything else is a real
    conflict and belongs in a pull request.

    Version order, not "after the first heading": `dev`'s first section may be a newer cycle
    (`0.4.0` sorts above the patch) or still the last released one (`0.3.14` sorts below it).
    """
    section = f"## {patch_version}\n\n{patch_section.strip()}\n\n"
    headings = list(HEADING.finditer(dev_changelog))
    if not headings:
        raise ValueError("dev changelog has no release heading to insert after")
    mine = version_tuple(patch_version)
    # Idempotence comes from the same parse as the insertion, not from a substring search
    # (`HEADING` tolerates a trailing space: `## 0.3.15 `). No early return: the newline guard
    # below runs on this path too.
    if any(version_tuple(h.group(1)) == mine for h in headings):
        out = dev_changelog
    else:
        for h in headings:
            if version_tuple(h.group(1)) < mine:
                out = dev_changelog[:h.start()] + section + dev_changelog[h.start():]
                break
        else:
            # Older than everything already there — the end of the file is where it belongs.
            out = dev_changelog.rstrip() + "\n\n" + section.rstrip() + "\n"
    # The caller strips trailing whitespace, so the text usually arrives without its final
    # newline; without it every merge-back pull request shows `\ No newline at end of file`.
    return out if out.endswith("\n") else out + "\n"


def pin_bullets(findings) -> list:
    """One short line per moved input — the changelog is the release note."""
    out = []
    for f in findings:
        if not f.moves:
            continue
        if f.key == "extra.lhpc-libraries":            # the moves, readable (bot/pins_check.py)
            out.append(f"LHPC libraries: {f.detail}")
            continue
        name = f.key.split("/")[-1]
        if len(f.current) == 40 and len(f.candidate) == 40:
            what = f"{f.current[:9]} -> {f.candidate[:9]}"
        else:
            what = f"{f.current} -> {f.candidate}"
        line = f"{name}: {what}"
        if f.tag:
            line += f" ({f.tag})"
        if f.consumers:
            line += f", used by {', '.join(f.consumers)}"
        out.append(line)
    return out
