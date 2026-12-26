# lhpc-release-bot

The scheduled pin release for [`loraham-pi-control`](https://github.com/makrohard/loraham-pi-control).

Once a week it asks what has moved upstream, and if anything has: moves the pins, rebuilds the
binaries those pins cover, proves the result in the test lab, releases a patch, and cuts the
image. It opens an issue saying what it found and what state it left behind whenever it stops.

There is one moment that cannot be undone. Before it, a failure releases nothing; recovery deletes
the candidate branch and reconciles the binary index. After it — `main` and its tag pushed
together — the release stands, and what is left is finished or repaired rather than reversed.

It exists because the pins are what a NEW box gets. An existing box is updated by its operator; a
fresh image carries whatever the manifest pinned on the day it was built, and keeping that current by
hand across three repositories is a procedure nobody runs weekly.

## Contents

- [What it moves](#what-it-moves)
- [What it does](#what-it-does)
- [What you see](#what-you-see)
- [Freeze a pin](#freeze-a-pin)
- [Running it, pausing it, retrying it](#running-it-pausing-it-retrying-it)
- [When something is left behind](#when-something-is-left-behind)
- [The token](#the-token)
- [Working on the bot](#working-on-the-bot)

## What it moves

`policy.toml` is the whole answer, and every pinned source in the manifest must appear in it —
a source with no rule stops the run rather than being moved by a rule nobody wrote.

| tracks | meaning |
|---|---|
| `tip` | the declared branch's tip |
| `tag` | the newest version-shaped tag on that branch (`v1.2.3`, `1.5.2`, `v112`) |
| `release` | the newest release: on GitHub the newest that is neither a draft nor a prerelease, for a pip package PyPI's newest version |
| `manual` | reported every run, never moved |

A move is only ever forward and only ever on the branch the manifest declares: the candidate
must be a descendant of the current pin and an ancestor of the tip.

An input that cannot move keeps its pin, and the rest is released: no usable tag or release, a
candidate off the branch or behind the pin, a release whose checksums cannot be read, an update
that does not fit its LHPC constraints file or changes the sources of a web page LHPC ships
prebuilt (MeshChat's), a library lock that does not compile or breaks one of the `pins-lock` rules
below. Its `degraded source: <key>` issue says why, and the next run
tries again. What still stops the run: a pin that LHPC's own `pin-validation` would refuse (it is
no longer on its branch, or it would stay although the tag recorded for it is gone or names
another commit; a held or `manual` input is not checked for this), an upstream that refuses the
read instead of being unreachable (no such repository or branch, no permission), and a fault of
the bot's own tools or policy.

LHPC's own libraries (`[extra.lhpc-libraries]`, kind `lhpc-lock`) move together: the run
recompiles LHPC's `requirements.txt` with `--upgrade`, each library held at least at its locked
version and below its next major. A newer major is only named in the run summary, a hand item;
so is a library the refresh adds or drops: the committed lock then ships, and a person recompiles
it on `dev` with the bot's own command and releases it.

Beside the Meshtastic CLI, three pip versions follow PyPI: `sbapp` (the Sideband app),
`platformio` and `meshtastic-decoder-crypto` (the package `pycryptodomex`). A move changes every
install line, announcement and recorded value of the manifest.

- `with` in a `policy.toml` entry makes it a pair with a git source. The Sideband app and its checkout
  move only together, to the same version; if one of them cannot, or names another version, both stay.
- `rebuilds` names the stacks whose binaries a move republishes when LHPC records no such version:
  `platformio` builds the Meshtastic and the MeshCom binary.

Five pins of our own builders are only reported (`kind = "page"`): Node, the JDK, the Debian build
container, the PC image's base and Espressif's QEMU. The run summary shows our version and, when
upstream has a newer one, that one. A page that cannot be read is shown as "not read this time" and
stops nothing.

**It does not move what needs the real daemon:** the daemon with its RadioLib and Meshstick library,
the chat source (the daemon's repository), the Meshtastic firmware and our Meshtastic bridge. The lab
SUBSTITUTES the daemon and RadioLib: its manifest overlay retargets those two sources at local fakes,
so a moved pin would not be exercised by one instruction. These pins are `manual`; the `why` of each
in `policy.toml` says how it moves, by hand with the box
[test matrix](https://github.com/makrohard/loraham-pi-control/blob/main/docs/test-matrix.md).

Chat is not faked. Its source is the daemon's repository, so the lab builds and runs the real
Chat program; what is substituted is the DAEMON it talks to. What that costs is worth stating per
stack, because the lab has more than one backend:

| stack | what it runs against in the lane |
|---|---|
| daemon, chat, kiss, voice, graywolf | the FAKE daemon's implementation of the wire protocol |
| reticulum | its own SPI driver compiled against the FAKE RadioLib |
| meshtastic | the real `meshtasticd`, on upstream's own `Module: sim` radio |
| meshcom | the real firmware, in QEMU |
| meshcore | the real openHop node |

So a green lane is real evidence for the last three and evidence against a fake for the rest.

**The Meshtastic browser client and CLI are not git sources.** The client is named in the
manifest by release version and by the sha256 of that release's `build.tar`; the bot fetches the
archive, hashes it and moves both. The Meshtastic CLI is a pip version in a build step, and its
venv is built on the box, so the box installs the new CLI itself. LHPC records the CLI's version as
a build input in the completion marker that the Meshtastic artifact ships, so a CLI move also moves
that `build_inputs` entry, which is what makes an already-built box notice the bump, and republishes
every binary stack whose covered components record it (today Meshtastic). The web client is its own
component and records no build input: its fetch step is the whole pin, and a move republishes
nothing. Graywolf is pinned by its release version plus the three checksum rows the fetch script
verifies.

A non-git pin moves forward only, like a git one. There is no history to walk, so the versions
are ordered instead: GitHub lists releases newest-CREATED first, and a hotfix on an older line
would otherwise be written into the manifest as a downgrade.

Every run reports every tracked input with a status, so a green run never implies more than it
proved.

## What it does

| stage | what it changes | what stops it |
|---|---|---|
| pins | nothing (no release token; a read-only `GITHUB_TOKEN`): reads upstream, refreshes LHPC's lock and, when the run may push and something moved, tries each moved input alone against its constraints file, makes the plan's edit with those that fit and runs both Python pin checks below on it; its one output goes to the plan | only an unexpected failure (the plan then stops: `pins-job`) |
| plan | pushes a candidate branch | the `pins` job failed or its output is unreadable (`pins-job`), upstream or LHPC moved between the two jobs (`pins-stale`), or the lock it passed on is not only the libraries already locked, at their committed majors and markers, plain release versions, sha256 hashes (`pins-lock`) — these three in every mode; no access, an unresolved earlier attempt, a policy gap, an upstream fault, nothing moved, a constraints check that could not run (a component whose new commit requires what its LHPC constraints file does not allow keeps its pin instead: resolved with pip on Python 3.13 from its declared names only, so an option, URL or path line in its pyproject or `requirements.txt` counts as not fitting; the reason names the requirement and the pin when that pair can be proven, otherwise it carries pip's diagnostics; the bot never edits a constraints file), or LHPC's `requirements.txt` that is not what its pyproject resolves to on Python 3.13 (compared by content: name, version, marker, hashes; the bot rewrites it only through its `lhpc-libraries` input, within each library's major); these two are checked in `pins` and stop here, after the edit, never in `watch-only` |
| build | builds the candidate binaries: each moved stack once per target it already has in `index-v3.json` (the Pi's and every PC target), the targets side by side; each build waits in a file of its own that no box reads | the Pi's build, its smoke test or its clean-runtime test; a PC target's failure is noted and flagged, never a stop |
| prove | once every required job is green, `index-v3.json`: lhpc-binaries' `publish-waiting` makes the waiting builds public. It also starts the PC image's gate runs (`install-pc.yml`, with builds waiting only after they are public, and beside the release lane the test lab with `pc_verify`, a run of its own), and a gate job that is not `success` on the candidate, or a PC binary (`amd64-trixie`) this release needs that is not public, also one an earlier release left behind, marks the PC image withheld in the attempt issue, never a stop | any required job on the candidate that is not `success`, or any release-lane case the candidate requires by name that did not pass — missing and skipped included; a move to the public index that is not confirmed |
| release | `main` and its tag, in ONE atomic push; the candidate branch is removed | `main` moved meanwhile, or the tag exists |
| integrate | fast-forwards `dev`, or opens a pull request | nothing: its failure never unmakes the release |
| image | tags `loraham-images` (its annotation names any image a gate withheld: `withhold: <variant>`), waits for every variant not withheld (lite, desktop, pc-headless) | a red build, a draft release, missing evidence of a built variant, a withheld image published anyway, or a tag that no longer names this release's controller |
| finalize | closes the attempt | anything still owed: it stays open instead |

A run the bot waits on (controller CI, test lab, binary build, image build) whose first attempt is red only because a job lost its runner has its failed jobs re-run once, within the same time bound, and the second attempt is the one judged. Runner loss is what GitHub itself annotates on the job — "The runner has received a shutdown signal", "lost communication with the server" or "was not acquired by Runner" — and every other failed job must `needs` a lost one, directly or through other jobs (read from the run's own workflow file at its commit), and have started after it ended. The attempt issue notes the re-run. Any other red, a workflow file that cannot be read, too little time left, and a runner lost on any later attempt are judged as they are. In the test lab's `release-verify` and `slow-build` jobs (the two that write a JUnit), a job whose every failure carries the lanes' typed line `EXTERNAL-UNAVAILABLE what=<token>` — and no `STACK-REGRESSION` — failed on an external transfer, not on the candidate: its failed jobs are re-run after waits of 0, 1, 2, 5 and 10 minutes, at most five re-runs of either kind in one wait (six attempts), each only while the time left covers its wait plus the last attempt's duration. If the transfer is still unavailable after that, the release stops as `unproven, external`: that red names no stack, the next scheduled run tries again, and a `degraded gate: <job>` issue tracks it. A red `testlab` job, CI, or a transfer that failed before the JUnit was written is judged as an ordinary red (the lanes retry their own downloads first). Evidence read from the re-run's artifacts is the second attempt's own upload, or one from a carried-over job that finished before any failed job started; anything else reads as absent.

When a stage before the commit point fails, recovery reconciles the binary index and deletes the candidate branch. The index is the one the candidate's manifest names (`index.json`, or `index-v3.json`, the per-stack history the current controller reads). In `index.json` recovery restores the entries from before the attempt. In `index-v3.json` it restores nothing: it withdraws only the entries it can identify as this attempt's own, and only when the attempt is not proven; a proven attempt's entries and all others stay. A box that has already installed a withdrawn build keeps it. An entry it cannot tell from somebody else's stops recovery, and a rebuild that replaced a composition already in the index stops it as a conflict. If the failure named the stack that broke, it also holds that stack and sends a retry — see [Freeze a pin](#freeze-a-pin).

The test lab gets the run ids of the waiting builds (its `waiting` input) and installs these, not the public ones.
A red Pi run therefore leaves the public index as it was. The PC builds move only when the PC run is
green too; else they keep waiting, the release goes on, and the attempt issue names the run id that
lhpc-binaries' `publish-waiting` takes to make each public by hand. The lab does not run the daemon's
build or one for Ubuntu 26.04 (`amd64-resolute`); these move with the others of the Pi or the PC. From
the move on, so already before the release, boxes with LHPC 0.14.0 or newer take the new builds: such a
controller installs the newest entry for its target whatever its commits, and offers it to an installed
stack as an update. A candidate whose manifest names `index.json` has no waiting builds: its binaries are
public before the proof.

## What you see

- **Nothing moved:** a green run, a summary table, no branch, no release.
- **Held at plan:** a green run whose summary says "Held at plan — nothing to release" and a
  warning line: `main`'s version is not tagged on `main` (or the next tag is taken); nothing
  pushed. Tag `main`'s version on `main`, or move `main` past the taken tag; the next run checks
  again whether the version may be released.
- **Everything green:** a tag and a one-commit release on `loraham-pi-control`, a new image
  release, older patch images of the current minor line pruned to the newest three, and either a
  fast-forwarded `dev` or a pull request against it. The attempt issue closes itself only once
  both the integration and the image are done.

  **When it opens that pull request, SQUASH-merge it.** `loraham-pi-control`'s `dev` ruleset
  requires linear history, so a merge commit cannot land. The PR brings the release's content to
  `dev`, not the release commit: afterwards `main` is no longer an ancestor of `dev`, so the
  maintainer's next patch is cut as a release commit on top of `main`, not as a fast-forward of
  `main` to `dev`. The next bot release opens its pull request the same way.
  Releases are cut from `main` only, and changes on `dev` do not influence a release: `dev`'s
  state, a merge-back pull request that is still open included, never gates, delays or shapes one.
- **Something failed:** one issue **in this repository**, labelled `auto-release`, naming the
  event (scheduled, dispatched or the retry of an attempt), the stage, the run, the observed
  state, the next action, the pin table with compare links (on a stop after the plan: the inputs
  the attempt recorded), and whatever diagnostics could be fetched (for a prove stop: each red
  run's failing jobs with the last lines of their logs). It lives here rather than in the controller so that a
  run whose release credential is the thing that failed can still report; this repository's own
  `GITHUB_TOKEN` writes it. Diagnostics are best-effort; the rest is never omitted.
  A stop of an attempt reports into that attempt's issue. A stop that belongs to no attempt and
  has a named reason (an unresolved earlier attempt, a token problem, ...)
  reports into ONE open issue per stage, version and reason: later runs add a comment. Only the
  release workflow files these reports (a job of any other workflow files none), and only one
  release run runs at a time (its `release` concurrency group, pinned by
  tests/test_one_reporter.py), so two reports never race; should duplicates exist anyway (an
  issue opened by hand, an interrupted cleanup), the next report keeps the lowest-numbered one
  and closes the others as its duplicates.
- **Something keeps not working, without failing:** one issue labelled `degraded` per state — a
  source that kept its pin because it was unreachable or could not move
  (`degraded source: <key>`), or a person's freeze (`degraded freeze: <key>`, open until its line
  is deleted), or a test-lab gate left unproven by an external outage (`degraded gate: <job>`,
  closed only by a run in which that job succeeded), or a web-client channel the `web` stage could
  not keep current (`degraded web: <key>`), or a PC target's binary that is not public
  (`degraded binary: <stack>@<target>`: its build failed or the PC test lab did not pass it;
  the release that makes a later build public closes it, a move by hand does not; releases leave out the PC image as long as the public `amd64-trixie` binary is at other commits
  than theirs), or a PC image gate job that is not green or could not be judged
  (`degraded image-gate: <job>`; the Ubuntu install job `doc-run (ubuntu2604)` is reported this way
  and gates nothing), or a release held at plan by `main`'s version tags
  (`degraded release: version`, closed by the next full run that moves something and tags clean) —
  opened at the first run that sees it, commented by every later one, titled `PERSISTENT …` from
  the third, and closed by the first run that no longer sees it. The issue itself holds, freezes
  and blocks nothing (a `degraded release` issue reports the plan stage's hold).

## Freeze a pin

When upstream breaks something, hold that one input and let the rest keep releasing. Add a reason
to its entry in `policy.toml`:

```toml
[source."src/openhop-core"]
track = "tip"
freeze = "Upstream startup regression; hold the tested revision until the fix is verified."
```

The held value is whatever the controller manifest already pins — it is never copied into policy,
so there is one source of truth. Every run still reports the input, its hold and what upstream has
done since, and never counts it as something to move; a `degraded freeze: <key>` issue stays open
as a reminder. Delete the line to thaw. A hold you write has no expiry: time passing is not
evidence that the problem is fixed. Only the holds the bot writes itself carry `held_until`
(below).

- **Set or lift a hold while the bot is idle.** Policy is read from the revision a run checked
  out, so a change cannot reach an attempt that has already prepared a candidate. Settle any open
  attempt first.
- **To hold a DIFFERENT revision than the one pinned** — including going back to an older tested
  one — freeze first, then move the pin by the ordinary manual patch: pin, rebuild affected
  binaries, run the lane, release, image. A freeze by itself releases nothing.
- **A hold on a `manual` entry is refused.** It would hold nothing.
- A run in which only frozen inputs moved upstream releases nothing at all.

### When the bot freezes one itself

When the proof of a candidate fails and the failure names a stack that moved an input in this run,
the bot holds that stack, opens an incident and retries the release with everything else still
advancing. Several named stacks are held together, each with its own incident. What names a stack:

| red | stack |
|---|---|
| CI job `meshcore-host` | meshcore |
| CI job `rfdecode-meshtastic` / `rfdecode-reticulum` | meshtastic / reticulum |
| a `release-verify` or `slow-build` case | the one its `STACK-REGRESSION stack=<id>` line names; without one, the stack id after `test_release_` or in the brackets of `test_slow_build_stack[...]` |
| the Pi's binary build | the stack it builds; only the inputs this candidate moved are held |

When none of them moved, but LHPC's own libraries did (`[extra.lhpc-libraries]`), the libraries are
held, provided a test was measured red: a `test (3.x)`, `guards` or `testlab` job, or a case of the
two lanes. The case `test_release_meshtastic_daemon` counts here only: it tests a recorded develop
commit, not the pin, so it names no stack.

Nothing is held for a cancelled or timed-out run, a run of another commit or attempt, a lane case
that failed on a typed external transfer (`EXTERNAL-UNAVAILABLE`), a report that cannot be read, or
`pin-validation` (mostly LHPC's own check). Nor when nothing that is named has moved, except for the
libraries as above. The run then ends in an ordinary failure report. Any other failed download (in
the Pi's build, CI or the `testlab` job) counts as an ordinary red.

One fault can turn the cases of several stacks red, so the bot may hold an innocent stack. Nothing
untested is released by that: the stack stays at its last proven pins until the hold ends.

When `policy.toml` was edited at the same moment, it never overwrites that edit: the run stops, and
the recovery of the next full run tries again to write the hold and send the retry.

What it does, in order: recover the attempt and confirm the binary index, open or update
one incident per stack, labelled `auto-freeze`, write the holds into `policy.toml` on `main`, close
the failure report with a link to the incidents, dispatch the retry, and close the attempt. An
incident carries the rejected candidate, the retained one and the retry link.

**A retry is an ordinary full run** that plans from the current `main` and knows its place in the
chain (the `round` input). When another stack fails in it, that one is held the same way and the next
retry follows, up to three; the failure of the third holds nothing more and stops with the report.
When nothing is left to move, the retry proves the held versions as they stand and releases nothing.
When a hold cannot be followed by a retry, its incidents, or the failure report if there are none
yet, stay open and say why.

Every hold the bot writes carries `held_until`, the next Monday. It holds until that day begins (UTC);
from then on the input moves again and the next run proves it. A green release that tried it, because it
moved or because upstream is at the pin again, deletes the `freeze` and `held_until` lines, and closes
the incident once no line names it (`finalize`). An input that could not move was not tried, so its line
and the incident stay. A red after which the bot holds the stack again renews the hold to the next
Monday; any other red leaves it expired.
On a Monday when nothing at all has an update, nothing is tried: an expired hold and its incident then
stay until a later release has tried the input. To lift a hold sooner, delete both lines, as with any
other hold.

When you thaw by hand, close the incident too: the next hold of the same stack would otherwise be
written into it. An old incident that names several stacks in its title is closed by hand, once no
line in `policy.toml` names it.

## Running it, pausing it, retrying it

Actions → **release** → Run workflow:

| mode | does |
|---|---|
| `full` | the whole thing (this is what the schedule runs) |
| `watch-only` | reports what has moved and stops — the check to run before a minor release; it makes no edit and runs no post-edit check |
| `dry-run` | makes the edit locally, prints the diff and the binaries it would republish, pushes nothing |
| `finish` | finishes whatever an attempt whose controller release already happened still owes — its `dev` integration, its image, or both |
| `recover` | undoes an attempt that stopped before the commit point |
| `web` | keeps the Meshtastic web client's `dev` and `stable` builds current (below); the schedule runs it after the release stages |
| `web-dry-run` | prints what `web` would build, dispatches nothing, writes no issue |

`finish` and `recover` take the attempt's run id, which the attempt issue names.

The `web` stage asks, per channel, which `meshtastic-web` entry in `index-v3.json` a box would take — the
first with that channel and `main`'s meshtasticd pin — and builds the channel when that entry is
missing or is not upstream `main` (dev) or the newest release's commit (stable). An older entry
further down the history does not count. It holds no attempt and never fails the run; a problem
is a `degraded web: <key>` issue (`web/index`, `web/upstream`, `web/dev`, `web/stable`).

There is one further input, `lhpc_ref`, and it is **not** for ordinary use. It names the
controller ref an attempt is planned from; empty — which is every real release — means `main`. It
exists so the automatic freeze can be rehearsed against a composition that may be moved and
broken without touching `main` or an upstream default branch. A retry inherits it.

Such an attempt publishes **nothing**, and that is enforced in three places rather than argued:
the plan refuses a rehearsal whose moves would republish any binary, before dispatching anything;
the build stage refuses outright; and the release stage refuses as well. All three read the
`base_ref` recorded ON THE ATTEMPT, not the environment they happen to run with and not a
comparison of two SHAs — a rehearsal branch may point at exactly the same commit as `main`, and a
recovery brings its own dispatch inputs.

**Before a release is tagged, the release-verification lane must have run on the candidate.** Not
on the `main` push afterwards: proof that arrives after the thing it was meant to gate is not a
gate. For a hand-made patch that means dispatching it on the release branch first:

```sh
gh workflow run testlab.yml --ref <release-branch> -f release_verify=true
```

**The schedule is gated in this file, not in a setting.** A cron in the source proves nothing
about whether scheduled publishing is on — the workflow is enabled server-side and the event
fires regardless. So a scheduled run stops immediately unless the repository variable
`SCHEDULE_ENABLED` is `true`. To turn weekly publishing on: Settings → Secrets and variables →
Actions → Variables → `SCHEDULE_ENABLED` = `true`; to turn it off, remove it. Manual dispatch
works either way.

To pause everything including manual runs: Actions → release → **Disable workflow**. GitHub also
disables the schedule of a repository without activity for 60 days, so every scheduled run pushes one
empty commit when `main` has had none for 28 days (the `heartbeat` job).

## When something is left behind

A run that publishes binaries or pushes a release records what it did in an **issue in this
repository**, labelled `attempt`. The issue, not a run artifact: artifacts expire, and the
record has to outlive the run that made it.

While such an issue is open, a new `full` run refuses to start. That is deliberate: the image
builder resolves `main`, so releasing again while an image is owed would make that image
impossible to cut.

An issue that carries the `attempt` label but no record stops every mode, on purpose: the label
is the claim that something was written, and being unable to read it is not the same as nothing
having happened. If it is not an attempt at all, remove the label.

Two ways out, both from the same issue:

- the controller release exists and something after it is missing → `finish`, which re-runs
  the integration and the image in that order and closes the attempt if nothing is left. Both
  stages are idempotent, so one that already completed is a no-op. When EVERY attempt blocking a
  `full` run owes only these two, that run dispatches `finish` itself, once per attempt (the
  record keeps `finish_run`), and stops without a release. A claim that recorded no finish run,
  or a finish run that ended with the attempt still owing, stops the run (`observe`) and names it;
- nothing was released → `recover`, which cancels the children, WAITS for them to stop,
  reconciles the binary index and deletes the candidate branch.

**If you cannot tell which of those it is, run `recover` on that attempt first.** The two writes
at the commit point go to two different systems — the atomic push to GitHub, then the state to
this issue — so a run that died between them leaves an issue saying less than the world does. The
issue may read `prepared` or `mutated` under a release that really happened, and `finish` will
refuse it, correctly, for not being past the commit point. `recover` reads `main` and the tag
before it decides anything: if **either** holds this attempt's candidate — `main` at it, or the
tag on it — the release happened, so it rolls nothing back, writes the state the refs prove, and
lists what is still owed. Then `finish` that same attempt. Never
edit the record by hand to get past this — `recover` is what reconciles it.

**What the retry is for.** A hold exists so the OTHER stacks keep releasing. The retry therefore
re-plans with the held pin kept at its last known-working revision and releases everything else
that is eligible — a normal release, with a normal image. Only when nothing else is eligible does
it fall back to proving the held composition once and publishing nothing, because there is then
nothing to release: the manifest already IS the last known-working composition.

That fallback reports one of three answers, and the difference matters. **passed** and **failed**
are both measurements; what changes is what you do next. **unproven** is neither, and it takes PRECEDENCE over how red the evidence looks:
the lane could not be reached, its artifact was not there, its JUnit would not parse, the
candidate's case list could not be read, the run was cancelled or timed out, the run that came
back was not the one dispatched, or the baseline ref moved while the proof was in flight. Any of
those means nothing about the composition was measured — even if the evidence in front of it is
failing — so nothing is concluded, and the run stops saying so. Only a trustworthy run that
actually measured a failure is **failed**. A missing artifact is an
infrastructure fault, and it must never be reported as a broken upstream.

**An attempt that wrote a hold stays open until its retry is sent**, or is refused for good. Recovery
reconciles the binary index and deletes the branch, but a job lost before the retry went out leaves
the issue open, and it blocks every later release. The next full run finds it, stops, and its recovery sends the
retry and closes the attempt. So does `recover` with that attempt's id. If the reply to the dispatch
was lost, the retry that did start is stopped the same way and another one takes its place.

After that the retry answers for itself, like any other full run: one that fails is recovered and
reported, and one that released but still owes `dev` or an image is finished with `finish` and its own
id. GitHub keeps one waiting run per workflow group, so a retry that waits is dropped when another run
of this workflow is queued; the hold stands, and the next Monday tries again.

Recovery settles before it restores. A rollback that raced a publisher still running would be
undone by it a minute later, so a writer that will not stop keeps the attempt open instead. A move of
proven builds is never cancelled, only waited for: an upload cut short could leave no index. The run
id of a dispatch whose reply was lost is not in the record. For a build that leaves the attempt open
for a person; for a move, recovery waits for every `publish-waiting` run that has not finished.

Recovery reads `main` and the tag before deciding anything. A missing checkpoint never proves a
push did not happen — the reply may have been lost — and rolling binaries back under a released
controller would leave every box that self-updated pointing at an index that cannot satisfy it.
When those refs prove the release, recovery also **writes that state back** — but only over a
record that has not yet reached the commit point and is still open. A candidate that needed no
binary publish is `prepared` for its whole proof, so that is the shape most likely to be left
behind by a lost write, and leaving it there made the attempt permanently unfinishable and
permanently blocking. A `restored` attempt is deliberately **not** promoted: it was rolled back,
and a ref that happens to match is not evidence it released.
It also refuses to replace an index entry that is not the one this attempt published: another
publish in between is reported as a conflict, never overwritten.

## The token

One fine-grained personal access token, stored here as the repository secret
`AUTO_RELEASE_TOKEN`, with access to `loraham-pi-control`, `lhpc-binaries` and `loraham-images`
and these repository permissions: Contents read/write, Actions read/write, Issues read/write,
Pull requests read/write. It is never given administration; ruleset changes are the
maintainer's own.

The `plan` stage checks it can authenticate and reach all three repositories before it does
anything else (the `pins` job runs first, without the release token), and reports its expiry
in the summary and in every issue. This repository's own `GITHUB_TOKEN` writes the attempt and
failure issues, so a run whose release token has expired can still say that is what happened.

Both tokens are set as env only on the steps that run the bot (`python -m bot.cli ...`), never
on the whole workflow, so no action step (checkout, setup-python) holds the release token;
checkout still uses the job's own `GITHUB_TOKEN`, as it does by default.

The release token never reaches the `pins` job, the only place that builds or installs
third-party code (LHPC's lock refresh and the Python pin checks; a source package may still be
built there, never in a job that holds the token). The plan reads that job's output as
untrusted: it writes LHPC's lock only from entries it checked, builds the release note from
them and its own policy, and shows the job's texts fenced; the runner takes no workflow
command from them.

## Working on the bot

```sh
python -m pytest -q                     # offline: the remotes and GitHub are fakes
ruff check bot tests
python -m tests.policy_covers_manifest  # the one networked check: policy vs the live manifest
```

Decisions live in `bot/upstream.py`, `bot/manifest.py`, `bot/changelog.py`, `bot/attempt.py` and
the pure helpers in `bot/cli.py`; they are unit-tested. `bot/gh.py` holds the GitHub API calls
and `bot/cli.py` the stages. It is not the only code that reaches the network: `bot/upstream.py`
fetches upstream repositories with `git` and reads PyPI, and the stages clone and push with
`git`. What is true is that every stage's DECISION is a function that takes data.
