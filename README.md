# lhpc-release-bot

The scheduled pin release for [`loraham-pi-control`](https://github.com/makrohard/loraham-pi-control).

Once a week it asks what has moved upstream, and if anything has: moves the pins, rebuilds the
binaries those pins cover, proves the result in the test lab, releases a patch, and cuts the
image. It opens an issue saying what it found and what state it left behind whenever it stops.

There is one moment that cannot be undone. Before it, a failure restores everything the run
changed and releases nothing. After it — `main` and its tag pushed together — the release
stands, and what is left is finished or repaired rather than reversed.

It exists because the pins are what a NEW box gets. Existing boxes update themselves; a fresh
image carries whatever the manifest pinned on the day it was built, and keeping that current by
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
| `release` | the newest GitHub release that is neither a draft nor a prerelease |
| `manual` | reported every run, never moved |

A move is only ever forward and only ever on the branch the manifest declares: the candidate
must be a descendant of the current pin and an ancestor of the tip. A rewritten history, an
orphaned pin or a tag that left the branch is a fault, and a fault stops the run.

LHPC's own libraries (`[extra.lhpc-libraries]`, kind `lhpc-lock`) move together: the run
recompiles LHPC's `requirements.txt` with `--upgrade`, each library held at least at its locked
version and below its next major. A newer major is only named in the run summary, a hand item;
so is a library the refresh adds or drops: the run stops (`pins-lock`) and a person recompiles
the lock on `dev` with the bot's own command and releases it.

**It does not move the daemon, RadioLib or the shared chat source.** Not because they are
risky, but because the lab SUBSTITUTES them: its manifest overlay retargets those two sources at
local fakes, so a moved pin would not be exercised by one instruction. Those pins move by hand,
with the box
[test matrix](https://github.com/makrohard/loraham-pi-control/blob/main/docs/test-matrix.md).

Chat is not faked. Its source is the daemon's repository, so the lab builds and runs the real
Chat program; what is substituted is the DAEMON it talks to. What that costs is worth stating per
stack, because the lab has more than one backend:

| stack | what it runs against in the lane |
|---|---|
| daemon, chat, kiss, voice, graywolf | the FAKE daemon's implementation of the v112 wire protocol |
| reticulum | its own SPI driver compiled against the FAKE RadioLib |
| meshtastic | the real `meshtasticd`, on upstream's own `Module: sim` radio |
| meshcom | the real firmware, in QEMU |
| meshcore | the real openHop node |

So a green lane is real evidence for the last three and evidence against a fake for the rest.

**Two pins that are not git sources are moved.** The Meshtastic browser client is named in the
manifest by release version and by the sha256 of that release's `build.tar`; the bot fetches the
archive, hashes it and moves both. The Meshtastic CLI is a pip version in a build step, and its
venv is built on the box, so the box installs the new CLI itself. LHPC records both versions as
build inputs in the completion marker that the Meshtastic artifact ships, so moving either one
republishes every binary stack whose covered components record that input (read from the
candidate's manifest: today Meshtastic; once the web client is its own component, a web move
republishes nothing). Where the manifest records them, both also move the matching
`build_inputs` entry, which is what makes an already-built box notice the bump at all; the web
client as its own component records none, so its fetch step is the whole pin. Graywolf is
the third: its release version plus the three checksum rows the fetch script verifies.

A non-git pin moves forward only, like a git one. There is no history to walk, so the versions
are ordered instead: GitHub lists releases newest-CREATED first, and a hotfix on an older line
would otherwise be written into the manifest as a downgrade.

Every run reports every tracked input with a status, so a green run never implies more than it
proved.

## What it does

| stage | what it changes | what stops it |
|---|---|---|
| pins | nothing (no release token; a read-only `GITHUB_TOKEN`): reads upstream, refreshes LHPC's lock and, when the run may push and something moved, makes the plan's edit and runs both Python pin checks below on it; its one output goes to the plan | only an unexpected failure (the plan then stops: `pins-job`) |
| plan | pushes a candidate branch | the `pins` job failed or its output is unreadable (`pins-job`), upstream or LHPC moved between the two jobs (`pins-stale`), or its refreshed lock is not only the libraries already locked, at their committed majors and markers, plain release versions, sha256 hashes (`pins-lock`) — these three in every mode; no access, an unresolved earlier attempt, a policy gap, an upstream fault, nothing moved, a moved component whose new commit requires what its LHPC constraints file does not allow (resolved with pip on Python 3.13 from its declared names only: an option, URL or path line in its pyproject or `requirements.txt` stops; the stop names the requirement and the pin when that pair can be proven, otherwise it carries pip's diagnostics; the bot never edits a constraints file), or LHPC's `requirements.txt` that is not what its pyproject resolves to on Python 3.13 (compared by content: name, version, marker, hashes; the bot rewrites it only through its `lhpc-libraries` input, within each library's major); these two are checked in `pins` and stop here, after the edit, never in `watch-only` |
| build | publishes the candidate binaries: each moved stack once per target it already has in `index-v3.json` (the Pi's and every PC target), the targets side by side | the Pi's build, its smoke test or its clean-runtime test; a PC target's failure is noted and flagged, never a stop |
| prove | nothing; it also starts the PC image's gate runs (`install-pc.yml`, and beside the release lane the test lab with `pc_verify`, a run of its own), and a gate job that is not `success` on the candidate marks the PC image withheld in the attempt issue, never a stop | any required job on the candidate that is not `success`, or any release-lane case the candidate requires by name that did not pass — missing and skipped included |
| release | `main` and its tag, in ONE atomic push; the candidate branch is removed | `main` moved meanwhile, or the tag exists |
| integrate | fast-forwards `dev`, or opens a pull request | nothing: its failure never unmakes the release |
| image | tags `loraham-images` (its annotation names any image a gate withheld: `withhold: <variant>`), waits for every variant not withheld (lite, desktop, pc-headless) | a red build, a draft release, missing evidence of a built variant, a withheld image published anyway, or a tag that no longer names this release's controller |
| finalize | closes the attempt | anything still owed: it stays open instead |

A run the bot waits on (controller CI, test lab, binary build, image build) whose first attempt is red only because a job lost its runner has its failed jobs re-run once, within the same time bound, and the second attempt is the one judged. Runner loss is what GitHub itself annotates on the job — "The runner has received a shutdown signal", "lost communication with the server" or "was not acquired by Runner" — and every other failed job must `needs` a lost one, directly or through other jobs (read from the run's own workflow file at its commit), and have started after it ended. The attempt issue notes the re-run. Any other red, a workflow file that cannot be read, too little time left, and a runner lost on any later attempt are judged as they are. In the test lab's `release-verify` and `slow-build` jobs (the two that write a JUnit), a job whose every failure carries the lanes' typed line `EXTERNAL-UNAVAILABLE what=<token>` — and no `STACK-REGRESSION` — failed on an external transfer, not on the candidate: its failed jobs are re-run after waits of 0, 1, 2, 5 and 10 minutes, at most five re-runs of either kind in one wait (six attempts), each only while the time left covers its wait plus the last attempt's duration. If the transfer is still unavailable after that, the release stops as `unproven, external`: nothing is attributed or held, the next scheduled run tries again, and a `degraded gate: <job>` issue tracks it. A red `testlab` job, CI, or a transfer that failed before the JUnit was written is judged as an ordinary red (the lanes retry their own downloads first). Evidence read from the re-run's artifacts is the second attempt's own upload, or one from a carried-over job that finished before any failed job started; anything else reads as absent.

When a stage before the commit point fails, recovery restores the index and deletes the candidate branch. The index is the one the candidate's manifest names (`index.json`, or `index-v3.json`, the per-stack history newer controllers read); in `index-v3.json` nothing is restored: an entry of a new composition stays (only a controller with exactly those pins selects it), and a rebuild that replaced a composition already in the index stops recovery as a conflict. If the failure named the stack that broke, it also holds that stack and retries once — see [Freeze a pin](#freeze-a-pin).

The order is forced by the proof: the aarch64 test lab installs MeshCom and Meshtastic from the
published index, so the candidate binaries have to be live before the lane can run. Between that
publish and the proof, a fresh install of a moved stack on the released `main` is refused with
the channel's typed message and offered the source build. Installed boxes are untouched.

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
  source skipped as unreachable (`degraded source: <key>`), or a test-lab gate left unproven by an
  external outage (`degraded gate: <job>`, closed only by a run in which that job succeeded), or
  a web-client channel the `web` stage could not keep current (`degraded web: <key>`), or a PC
  target's binary the `build` stage could not publish (`degraded binary: <stack>@<target>`), or a PC
  image gate job that is not green or could not be judged (`degraded image-gate: <job>`; the
  Ubuntu install job `doc-run (ubuntu2604)` is reported this way and gates nothing), or a release
  held at plan by `main`'s version tags (`degraded release: version`, closed by the next full run
  that moves something and tags clean) — opened at the first run that sees it,
  commented by every later one, titled `PERSISTENT …` from the third, and closed by the first run
  that no longer sees it. The issue itself holds, freezes and blocks nothing (a `degraded release`
  issue reports the plan stage's hold).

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
done since, and never counts it as something to move. Delete the line to thaw. A hold you write
has no expiry: time passing is not evidence that the problem is fixed. Only the holds the bot
writes itself carry `held_until` (below).

- **Set or lift a hold while the bot is idle.** Policy is read from the revision a run checked
  out, so a change cannot reach an attempt that has already prepared a candidate. Settle any open
  attempt first.
- **To hold a DIFFERENT revision than the one pinned** — including going back to an older tested
  one — freeze first, then move the pin by the ordinary manual patch: pin, rebuild affected
  binaries, run the lane, release, image. A freeze by itself releases nothing.
- **A hold on a `manual` or an `owned-by-pin` entry is refused.** Neither would hold anything; the
  refusal names the owner to freeze instead.
- A run in which only frozen inputs moved upstream releases nothing at all.

### When the bot freezes one itself

If the release lane fails and its evidence NAMES the stack that failed, the bot holds that
stack's composition itself, opens an incident and retries once with everything else still
advancing. When the evidence is the binary builder's own (a stack's binary build failed at its
compile step), only the inputs this candidate MOVED are held; the stack's other inputs keep moving. It never guesses: it acts only on an assertion the lane marked as that stack's own
install, build, start or readiness, so an infrastructure failure, a cancelled run, or a case that
failed while stopping its predecessor produces an ordinary failure report and no hold.

It refuses in three more places, each because a hold would be a lie: when the named stack moved
nothing this run, so this run did not break it; when the stack has no input this bot may hold, as
chat does not; and when the policy moved underneath it, which stops the chain rather than
overwriting somebody's edit.

**The regression has to be confined to the release lane.** Any required job other than the lane
going red is treated as a different problem and suppresses the hold — deliberately, because a
lane that blames one stack while something else is also broken is not evidence about that stack.
**A failure that also turns the ordinary `testlab` job red cannot produce a lane attribution.** A
kiss readiness regression, for example, made the lane emit `STACK-REGRESSION stack=kiss
phase=start` while six ordinary tests errored at setup with `Run FAILED for 'kiss'`, so the bot
reported an ordinary failure and held nothing.

That does **not** mean a stack in the ordinary suite can never be held. It depends on the failure,
not on the stack: a different fault in the same stack need not touch the ordinary cases at all,
and owned binary-build attribution runs earlier and is unaffected by this rule.

That is the intended trade, not an oversight: the alternative is a rule that can freeze an
upstream pin while the real cause is somewhere else entirely. For a widely-depended-on stack the
bot stops and reports, and a person decides whether to freeze.

The rule is about ATTRIBUTION only. When a hold is already in place and the bot is merely proving
the held baseline, the question is not "which stack may be blamed?" but "does this still pass?" —
and a required job that ran on that commit and concluded failure answers it. So the same
doubly-red shape reads `failed` there while it names nobody here, and the retry that measured it
settles its parent instead of leaving the obligation open for ever.

What it does, in order: recover the attempt and confirm the binary index is back, open or update
one incident labelled `auto-freeze`, write the holds into `policy.toml` on `main`, then dispatch
exactly one retry. The retry cannot retry — a chain would peel stacks off one at a time until
something passed. The incident carries the rejected candidate, the retained one and the retry
link, and it does not block later releases, because by then the attempt is settled.

Every hold the bot writes carries `held_until`, seven days later. Until then it holds; from that
date the input moves again and the next run proves it. A green release that moved it deletes the
`freeze` and `held_until` lines and closes the incident (`finalize`); an attributable regression
that holds the input again renews the date, and an unmarked red leaves it expired. To
lift it sooner, delete both lines, as with any other hold.

**Close the incident when you thaw, not later.** A hold and its incident are two pieces of state,
and deleting the `freeze` lines without closing the issue leaves a trap that fires on the NEXT
freeze rather than on the edit that caused it: an automatic freeze updates the open `auto-freeze`
incident instead of opening a fresh one, and that issue still carries the claim comment from the
retry the previous hold already spent. The new retry then reads a claim that is not its own and
stands down — *"run … already claimed this retry"* — dying at `plan` for a reason that has nothing
to do with the stack it was sent to prove.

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
broken without touching `main` or an upstream default branch. The one retry inherits it.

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
disables an idle schedule after about 60 days.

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
- nothing was released → `recover`, which cancels the children, WAITS for them to stop, puts the
  binary index back and deletes the candidate branch.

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
are both measurements, and either settles the retry — what changes is what you do next, not who
owes the work. **unproven** is neither, and it takes PRECEDENCE over how red the evidence looks:
the lane could not be reached, its artifact was not there, its JUnit would not parse, the
candidate's case list could not be read, the run was cancelled or timed out, the run that came
back was not the one dispatched, or the baseline ref moved while the proof was in flight. Any of
those means nothing about the composition was measured — even if the evidence in front of it is
failing — so nothing is concluded, the retry stays owed, and the run stops saying so. Only a
trustworthy run that actually measured a failure is **failed**. A missing artifact is an
infrastructure fault, and it must never be reported as a broken upstream.

**An attempt that wrote a hold stays open until its retry is SETTLED** — not until it is claimed.
Recovery restores the index and deletes the branch, but keeps the issue open: `attempt` issues are
looked up by OPEN state, so a closed one would answer "no attempt to recover" while the policy
still carries the hold. The summary says so, and the issue keeps blocking unrelated releases —
except the one retry it is owed, which is allowed past its own parent and nothing else's.

**A claim is not a settlement.** The claim only records that a child took the work; the parent is
settled when that child's own outcome is KNOWN — it released with the hold in place, or it proved
the held composition and measured a result. A child that is cancelled or stops halfway leaves the
obligation exactly where it was, deliberately: otherwise a child cancelled one second after
claiming would drop the retry silently and nobody would be answerable for it. The cost is that
such a case ends with a person closing the parent, which is the right party to decide. If no
retry ever runs, close it by hand once you have decided what to do with the hold (the incident
names the `freeze` lines to delete).

Two ways that obligation ends other than a green retry:

- **the retry crashes.** One hold gets one retry, and a crashed child has spent it: no other run
  may claim that incident. `recover` on the PARENT is the way out — it reconciles the child that
  did claim, settles the parent and stops it blocking. The hold itself stands until you thaw it.
- **the retry releases but `finalize` does not run** (cancelled, or skipped). Run
  **`finish` on the CHILD** — the attempt that released, whose id is in the incident and in the
  parent's record. Not on the parent: the parent was restored and released nothing, and `finish`
  refuses it for that reason, because pointing a repair at a rejected candidate would integrate
  and tag something no release stands behind. Finishing the child re-runs what is missing, closes
  it, and settles the parent with the child's own identity — you do not have to reconstruct the
  automatic dispatch's retry inputs, and the finish run's own id is never recorded as the retry.

Recovery settles before it restores. A rollback that raced a publisher still running would be
undone by it a minute later, so a writer that will not stop keeps the attempt open instead. A
publish whose own run id was never recorded — a dispatch whose reply was lost — is settled the
only way it can be: nothing is concluded about it while any build is still running.

Recovery reads `main` and the tag before deciding anything. A missing checkpoint never proves a
push did not happen — the reply may have been lost — and rolling binaries back under a released
controller would leave every box that self-updated pointing at an index that cannot satisfy it.
When those refs prove the release, recovery also **writes that state back** — but only over a
record that has not yet reached the commit point and is still open. A candidate that needed no
binary publish is `prepared` for its whole proof, so that is the shape most likely to be left
behind by a lost write, and leaving it there made the attempt permanently unfinishable and
permanently blocking. A `restored` attempt is deliberately **not** promoted: it was rolled back,
its binaries are out of the index, and a ref that happens to match is not evidence it released.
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
