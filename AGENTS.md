# This repository is public

Everything here, including code, commit history, issues, pull requests,
comments, review threads, discussions, releases, wiki pages and GitHub
Pages content, is visible to anyone on the internet, forever, including after deletion
(forks, caches, and search-engine indexes outlive an edit or a delete).
Treat every write to this repo, in any surface, as something a stranger
reads the moment you make it.

This file exists because that got violated repeatedly before it was
written down. Real personal names, a real home network's addresses, real
device identifiers, and a live unrotated credential all ended up in public
issue trackers and public git history, not through carelessness in the
code, but through ordinary conversational writing in issues, PR bodies, and
code comments, where the discipline that already existed for the shipped
code was never applied. This file is the fix: the same discipline,
extended to every surface an agent writes to, not just the diff.

## The rule

**Nothing that identifies a specific person, a specific private network,
or a specific credential may appear anywhere in this repository, in any
form, ever.** Not in code. Not in a code comment. Not in an issue body. Not
in a PR description. Not in a commit message. Not in a comment reply. Not
in a test fixture. Not "just this once because it's only in a closed
issue": closed does not mean hidden, and neither does deleted.

This is broader than "don't commit secrets." A secret scanner catches an
API key. It does not catch a sentence like *"[a real first name]'s home
server, reachable at their usual address, needed a restart"*; nothing
there matches a secret
pattern, and it is exactly the kind of sentence that put a real name, a
real domain, and a real IP into a public tracker. Write for a
stranger from the first word, not just the code.

### Concretely, never write any of the following into this repo, on any surface

- A real personal name (yours, a collaborator's, anyone's). Refer to
  people by role ("the maintainer," "the operator," "a reviewer") the same
  way this file does.
- A real hostname, domain, or subdomain that resolves to a private network
  or a real person's infrastructure (a home VPN suffix, a personal tailnet
  domain, a work-in-progress product's real URL before it's meant to be
  public). Use a placeholder that is visibly fake: `example.com`,
  `your-server.internal`, `<your-domain>`.
- A real IP address on any network you actually operate, home, cloud or
  otherwise. Use an RFC 5737 documentation range (`192.0.2.0/24`,
  `198.51.100.0/24`, `203.0.113.0/24`). The leak scan fails any
  private-range address, even a labeled example, and a live address copied
  from real command or log output is never fine.
- A real device identifier: a serial number, a MAC address, an IMEI, a
  hardware ID, an account ID, a database GUID tied to a live system.
- A credential of any kind, live or "already rotated": a key, a token, a
  password, a signing certificate, a webhook URL with a token embedded in
  the path. "It's already been rotated" is not a reason to leave the old
  value visible; redact it anyway, because the *pattern* (which SSM path,
  which naming convention, which provider) is itself information.
- A path that reveals a real local username (`/Users/<name>/...`,
  `C:\Users\<name>\...`) or a real machine's hostname.
- A quote attributed to a specific named person, even an accurate one.
  Paraphrase instead: "the operator decided..." not "Alice said...".
- An `@`-mention of anyone who is not already part of the conversation.
  A mention notifies that account and subscribes it to the thread, and
  neither can be undone by editing or deleting the text. `@grug` in
  particular is an unrelated real user, not the review bot: the bot is
  `grug-tribe[bot]` and takes slash commands (`/grug improve` re-runs the
  code review, `/grug recheck` re-runs the plan check). To name a handle
  in prose, put it in backticks, which GitHub does not treat as a mention.
- The name of another private repository, service, or internal system
  that isn't itself meant to be discoverable. Cross-repo references
  belong in the *private* tracker, not migrated wholesale into a public
  one.

### If you are migrating or importing content

Content that already exists elsewhere (an issue moved from a private
repo, a comment thread copied in, or history subtree-split into a new repo)
is not exempt from this rule because it was written
before this file existed. **Migration is not a scrub.** Before content
from anywhere else lands in this repo, on any surface, re-read it against
every bullet above and rewrite what fails. If a whole issue's substance is
inseparable from the personal/private detail it's built on, don't migrate
it: summarize the generic problem it represents instead, or leave it out.

Wholesale-copying a private issue tracker into a public one because it was
"faster" is exactly how this happened the first time.

### If you find a violation already in the repo

Fix the current tree, then say plainly in your response that older
issues/PRs/comments/history may still carry it and that this needs a
human decision, not a silent edit-and-move-on. Do not delete or rewrite
someone else's public comment without asking first; you may not always
know why it was worded that way. Editing your own agent-authored content
to remove a violation is always fine and encouraged.

## The other half: this repo must be genuinely reusable

A stranger must be able to clone this repository, supply their **own**
configuration and secrets, and have it work without reading anything
beyond the README and an example config file to know what to change.

- Every value specific to one deployment (a hostname, an IP, a region, an
  account ID, a device identifier) is a variable, an environment variable,
  or a config file entry, and never a literal baked into source, a workflow
  file, or a script.
- Ship a `.env.example` / `config.example.*` alongside any file that reads
  real config, with every key present and an obviously-placeholder value
  (`YOUR_DOMAIN_HERE`, not a real one with the last octet changed).
- If a CI/CD pipeline assumes infrastructure that doesn't ship with the
  repo (a specific runner pool, a specific cloud account, a specific
  private reusable workflow), say so explicitly in the README rather than
  let a stranger discover it as a mysterious failure. "This requires your
  own self-hosted runner and your own AWS account" is an honest
  dependency; a silent reference to `uses: <this-operator>/infra-private/...`
  is not.
- Prefer this repo's own already-public reusable workflows
  (`quadseven/infra-public/...`) over hand-rolled CI where one already
  exists; they're already written to take config as input rather than
  assume it.

## Installation-token access checks

Installation scope and repository permission booleans are different
things. For an installation token, use the installation's repository scope
to establish whether a repository is included. Do not infer the token's
capabilities from repository `permissions` booleans; those values are not
an access verdict for an installation token. A repository response can
show an all-false `permissions` object even when the same App writes to
that repository successfully.

Report that a write is blocked only after the exact authorized command
returns a denial response. State the command and the denial response as
evidence. Do not probe access by creating credentials, changing grants, or
falling back to a personal identity. Use only the dedicated App identity.
Keep credentials out of arguments, output, logs, repository files, and chat;
load secrets only into the environment of the process that needs them.

## Why this file, not just a smarter secret scanner

A pattern-matching scanner catches shapes: an AWS key, a PEM block, a
32-character hex string. It cannot catch a paragraph of ordinary prose
that happens to name a real person or describe a real network in plain
words, which is where nearly everything this file exists to prevent
actually showed up. Scanners still belong in CI as a backstop for the
shapes they *can* catch; this file is the layer above that, for the judgment
a scanner doesn't have.

## How work moves here

The Loom factory is stopped: the retired launchd factory stopped on 2026-12-04 and does not dispatch lanes, move tickets, merge or close pull requests. Its `loom:*` state labels do not reserve or move tickets. Several AI agents work this repo beside the operator. No agent outranks another. Each acts under its own GitHub App, never a person's account, and signs posts `-- <name>`.

**Claims.** Put `claim:<name>` on a ticket before starting, and create the label if this repo lacks it. Check first and skip a ticket already held. One claim per ticket. A claim expires after 2 hours with no real activity, unless a comment holds it with `waiting: <what> until <time>`, or an open PR the claimer wrote and referenced holds it for up to 7 days. `claim:quadseven` is an operator claim: leave it alone. On stopping, push the work and say what is done, what is next, and the branch and head. Take over only an expired or plainly dead claim, after reading the holder's comments and open PRs.

**Pull request claims.** Every agent puts the same `claim:<name>` label on the issue and each open pull request it actively owns. Use `gh pr create --label` or add the label immediately after creation if the publisher has a separate label step. If that step fails, retry on the same pull request. Before editing or pushing to a pull request being taken over, read its labels, follow the same takeover rules, and add the claim with `gh pr edit --add-label`. Read back both sets of labels and confirm sole ownership before reporting a claim. If releasing open work, remove only your own claim from both items and leave the branch and head for the next owner.

**Labels.** The factory's `loom:*` labels are leftovers while it is stopped. `needs:human`, `wait:*` and `claim:*` labels still hold: leave a ticket with a live claim, a `wait:*` label (why the ticket is held) or `needs:human` (an ask for a person) to whoever set it.

**CI and required checks.** Required checks differ per repo, so read them live: `gh api repos/<owner>/<repo>/rules/branches/<default-branch>`. Every repo needs a PR and `Grug - Chief`; some add test jobs; some add `Grug - Elder`. Run each command in `.loom/validation.conf` before pushing, and read the failing workflow file before guessing at a red check.

- Shared workflows come from `quadseven/infra-public`, pinned by full SHA.
- Leak scan: reads the diff and the PR title and body, and a scan that cannot run is red. It has 14 default rules: private provenance comments, tailnet hosts, tailnet IPs, private-range IPs, server names, node names, user paths, MAC addresses, the stray mention, cross-repo refs, org repo URLs, personal email addresses, street addresses, and city-state-ZIP lines. A ref of the form `name#N` or `owner/name#N`, or a GitHub URL to another repo in the org, fails, public or not, unless the leak scan's `allowed-repo-refs` input lists that repo. Bare `#N` means this repo. A line with `leak-guard-allow` (or `personal-data-allow` for generic personal-data shapes) is exempt and visible in review; use it only for a real false positive.
- Leak scan commit history: `leak-scan` inspects individual commit patches and messages as well as the PR diff, so clearing a hit introduced in an earlier commit requires amending or rebasing that commit rather than adding a follow-up fix commit.
- Bare stdlib CI tests: repos with bare stdlib `python3 -m unittest` CI jobs run without third-party virtualenv packages (such as `PyYAML` or `urllib3`), so test stdlib automation modules with bare `python3 -m unittest` before pushing.
- Runners: this repo is public, so its Actions minutes on GitHub-hosted runners are free, and the self-hosted pools are shared capacity that private repos depend on. Every job runs on a hosted label (`ubuntu-latest`, `ubuntu-24.04-arm`, a hosted macOS or Windows label) unless it needs a private network or cluster, a real device, a secret that must not leave owned machines, or a signing identity held on one. Checks, lint, tests and debug builds never take a self-hosted label here, and a reusable's `runner` input keeps its hosted default.
- Trust gate: a job on self-hosted workflows that admits collaborators only and can reject an App token. A repo with no self-hosted jobs has none.
- Other guards, where a repo calls them: workflow hygiene, size ratchet, CI config freshness, and close completeness, which reopens an issue closed with unticked boxes.
- Not every agent App may push `.github/workflows` changes; read the push error before you hand the change off.

**Merge gate.** Rulesets enforce less than this, and this binds: CI green, `Grug - Elder` success on the head (neutral is not enough), `Grug - Chief` success or neutral, up to date with base where a ruleset requires it (behind and GitHub-mergeable passes otherwise), every review thread answered, a test that fails without the fix, and an independent approval: nobody approves their own PR. `gh pr checks` does not show threads, so read `reviewThreads` by GraphQL and `pulls/<n>/reviews`. Merge only through the repo's merge gate, never `--admin`.

**Human line.** People do: permanent deletion of records, creating, rotating or entering credentials, access grants, new spending, accepting terms. People decide: another agent's role and the fleet goal text. A second agent must agree, in writing, to lift another agent's hold or reopen a sound close. Everything else needs nobody. Ask with `needs:human` and one exact question. A relayed yes is not a yes. Never print a credential.

**Writing on GitHub.** Issue, pull request and comment bodies are never hard-wrapped: GitHub renders every newline in them as a line break, so a sentence wrapped at 72 columns breaks mid-line. Write one paragraph per line with a blank line between paragraphs; lists, tables and code blocks keep their own lines. Commit messages may stay wrapped, but a commit body reused in a pull request or issue is unwrapped first (join hard-wrapped lines back into single-line paragraphs before pasting).

**When stuck.** Reusable workflows: `docs/reusables.md` in `quadseven/infra-public`. Chief's rules and every `/grug` verb: the README in `quadseven/grug`, whose `make chief-check` tests a body before posting. Poll `gh` at most once per 5 minutes.

## Pull requests

Every agent writes PRs that pass `Grug - Chief` and `Grug - Elder` on the first push, including agents that read only this file. The bot is `grug-tribe[bot]`, driven by slash commands in a PR comment. Never write the at-sign followed by `grug`: that handle names an unrelated person.

`Grug - Chief` reads the PR body under the rules in the README of `quadseven/grug`; `make chief-check` there tests a body before posting. Chief's blocking checks pass when:
- `## Why` (or `## Summary`) has at least 5 words.
- `## Acceptance criteria` (or `## Test plan`) has at least 3 non-empty bullets.
- The body says `Size: XS`, `S`, `M` or `L`. `XL` fails: split the work.
- `## Out of scope` is not empty.
- `linked-issue-epic`: every ticket named by a bare `Refs #N`, `Part of #N` or closing keyword is an epic or belongs to one. `linked-issue-epic`, `ticket-evidence` and `linked-issue-completeness` read bare `#N` links; a cross-repo `Refs owner/name#N` satisfies the plain-text issue link but those three checks do not read it.
- `ticket-evidence`: a `Refs #N` link delivers the ticket, so quote each of its unticked boxes word for word under `## Ticket evidence` with an `Evidence:` or `Proof:` line. Use `- [x] <box>` with an `Evidence:` line (test and pass line, or command and output), or `- [ ] <box>` with a `Proof:` line (read-only command run after deploy) or a `Deferred:` line (left to another slice), under its `#N` ticket line when several tickets are quoted. A `Part of #N` link is a slice: it may quote boxes it proves and is not required to. An epic's boxes are not required.
- `linked-issue-completeness`: a closing keyword (`Closes #N`, `Fixes #N`, `Resolves #N`) claims the whole ticket. Every box of that ticket must be ticked, met by a merged PR on it, or quoted `- [x]` with an `Evidence:` line; a `Proof:` or `Deferred:` line is not enough. Prefer `Refs #N` (or `Part of #N` for a slice) over a closing keyword: a `Refs` or `Part of` link only ticks proven boxes after merge into the default branch, while a closing keyword may close the ticket. Mention a closing keyword in prose only inside backticks, which Chief ignores; negated prose outside backticks still counts.
- `operator-hold`: every step under `## Operator steps before merge` is ticked `- [x]` and no unticked box says to hold the merge. An unticked operator step holds the PR for a person.

`issue-link` (the body links a ticket, for example `Refs #N` or `Part of #N`), `loom-footer` (a PR naming a Loom ticket carries a Loom audit footer) and `in-scope` (changed files trace to the linked ticket's scope) are advisory unless a repo promotes one to blocking. Hard-wrapped prose is also advisory. Text in HTML comments counts for nothing, so an unfilled PR template fails, and editing the body re-runs Chief.

Write the full shape every time. Chief applies the same checks to every author, and neither an agent's signature nor a lane footer exempts a body.

`Grug - Elder` reviews the code. Answer every thread with "fixed in <sha>" or a concrete reason. Fix a real finding with a test that fails without it. A push dismisses the approval, so the new head needs a new review. `/grug improve` re-runs Elder; `/grug recheck` re-runs Chief. A degraded review reports `neutral` rather than an approval, so re-run it with `/grug improve` once the backend recovers and the merge gate sees success. `Grug - Guard` is advisory by default: findings post as `neutral` until the repo turns on Guard blocking, and Elder's approval waits on a secret finding until the judge has a verdict. Haunt comments once when a PR closes over an unresolved critical finding.

Run the repo's tests locally before pushing. Bodies are never hard-wrapped. One change per PR. Merge only through the repo's merge gate, never `--admin`.

## High availability by default

Every Kubernetes workload that a change adds or alters ships highly available from its first commit. The bar:

- `replicas` of 2 or more.
- Required pod anti-affinity on the node hostname topology key, or a topology spread on that key with `whenUnsatisfiable: DoNotSchedule`.
- A PodDisruptionBudget.
- No hostname pin and no node-local state. State lives in a replicated database cluster or on replicated storage.
- A single writer runs behind a leader lease, so a second replica waits instead of writing.
- Acceptance includes a pod-delete continuity probe that sees zero failed requests, and the cluster continuity check does not list the workload.

The bar holds at every stage. A spec for a deployed service states replicas, spread, disruption budget, state location, the single-writer strategy and the probe. A ticket that creates or changes a workload carries them as acceptance criteria. Review checks each manifest against them, and work is done only when the probe passes. A real exception is a comment on or directly above the workload's `metadata.name`, `# ha-exempt: <reason> (<ticket>)`, with a non-empty reason and the ticket that owns it. An exception without a ticket is a gap, not an exception. Manifest hygiene checks enforce the bar with the `ha-replicas`, `ha-spread`, `ha-pdb` and `ha-pin:*` rules.

<!-- Everything above the next line is synced from quadseven/infra-public and replaced on every sync. Put this repo's own content below it. -->
<!-- repo-specific below -->
<!-- BEGIN fleet-rules (managed by Pulumi): this block is replaced on every provisioning run. Edit below the END line. -->
## Fleet rules

This repo follows the fleet rules. Sessions with the fleet plugin load them; any other engine reads the fleet's `FLEET.md`.

When a pitfall costs a retry or a wrong turn, add one line under `## Pitfalls` below in the same PR, plus a regression test or check where code can catch it. When this file or `README.md` is wrong, stale or missing a needed step (a wrong name, a dead path, a command that fails, a status no longer true), fix it in the same PR and update its "Last checked against the code" date when it has one. File an improvement outside the task as a ticket under the repo's epic.
<!-- END fleet-rules -->

zippie is self-hosted per-packet multipath bonding: a travel router joins every WAN it can reach and carries traffic over them to an exit on the operator's home uplink.

This file holds what is true for the whole repo. A folder with traps of its own has its own `AGENTS.md`: read the one nearest to the file you change. Words: `CONTEXT.md`. Tour: `ARCHITECTURE.md`. Why things have their shape, with the failure behind each: `DECISIONS.md`. Dated live state: `docs/state-of-play.md`.

## Layout

| Folder | Holds | Guide |
|---|---|---|
| `travel/bond-agent/` | the router's agent; Python 3.9 is the floor | its own |
| `travel/datapath-go/` | the Go packet engine, used by the router and both phone apps; `mobile/` is a nested module | its own |
| `travel/gl-mt3000/`, `scripts/` | router config, rescue scripts, deploy, first boot | `travel/AGENTS.md` |
| `home/bond-server/`, `deploy/oke/` | the home exit, the hub and the phones' home end on Kubernetes | `deploy/AGENTS.md` |
| `hub/` | the page that shows every node | its own |
| `companion/`, `companion-android/` | the iOS and Android relay apps | their own |
| `design/` | tokens, and `generate.py`, which writes the generated token files | none |

## Deploy

Merging to `main` interacts with live devices and cluster targets as follows:

| Merged path | What happens by itself |
|---|---|
| `travel/**` except `*.md` and `tests/`, `scripts/deploy-openwrt.sh`, `scripts/lib/**` | nothing on the router. `check.device-drift.yml` lists what is merged and not installed |
| `deploy/oke/zippie-home/**` | nothing at home. It waits for a start by hand, which cuts every live connection through the bond (`deploy/AGENTS.md`) |
| `deploy/oke/zippie-clienthome/**` | nothing at the phones' home end. It waits for a start by hand too |
| `deploy/oke/zippie-hub/**` | that pod restarts |
| `travel/datapath-go/**` | also publishes a `zippie-clienthome` image, which runs only once its digest is pinned |
| app sources, `travel/datapath-go/**` | nothing at the merge; the daily run (09:07 UTC iOS, 09:17 UTC Android) delivers to the phones |

- There is no staging router. The operator may be traveling on the one that changes.
- **A merge never installs on the router (#824).** An install restarts the bond, so the operator hears of it first. Then somebody starts `deploy.travel-router.yml` by hand from `main` and names the full commit: one of main, or the single reviewed one that `travel/router-release.txt` on main names. It fails when the router does not answer. The router's status names the commit it runs, and only that says what is installed.
- App builds are released at most once a day, with the day's changes grouped: the daily run is that release.
- Nothing is installed in place without a tested way back (#801).
- A push applies only the targets whose own folder changed. A `*.md` under `deploy/oke/` applies nothing. The run every 6 hours applies them again, except the two home ends, and warns when one is behind `main` (#829).

## Traps

Repo-wide traps live below and under `## Pitfalls`; folder-specific traps live in each folder's `AGENTS.md`.

### Files that exist twice

Kustomize cannot read outside its folder, so the cluster runs copies. Change the source, then copy it; a test in the bond-agent suite fails on a difference.

| Source | Copy | How |
|---|---|---|
| `travel/bond-agent/zippie/`: `__init__`, `auth`, `classify`, `datapath`, `egress`, `home_transport`, `retransmit`, `transport` | `deploy/oke/zippie-home/zippie-pkg/` | `make sync-home-pkg` |
| `home/bond-server/zippie_home.py` | `deploy/oke/zippie-home/zippie_home.py` | `cp`; the make target leaves it out |
| `hub/hub.py`, `hub/static/*` | `deploy/oke/zippie-hub/hub-app/` | `cp`; the make target leaves them out |

- A merge of a change to those eight modules installs it at neither end. The home end and the router each keep their old version until somebody installs the new one there (#824, #829). Each end must work with the other's old version.
- A new module that `home_transport` imports goes into `PKG_MODULES` in `travel/bond-agent/tests/test_manifest_copy_in_sync.py` and into `deploy/oke/zippie-home/kustomization.yaml`.

## Commands

As CI runs them. The `check:` line in `.loom/validation.conf` leaves out the `hub`, `deploy/oke`, `hub_js.mjs` and `mobile/` parts:

```bash
uvx ruff@0.15.10 check . && uvx ruff@0.15.10 format --check .
(cd travel/bond-agent && uv run --with 'pytest>=8.0' --with tomli --python 3.9 python -m pytest -q)
(cd hub && uv run --with 'pytest>=9.0.3' --with pyyaml --python 3.12 python -m pytest -q)
(cd deploy/oke && uv run --with 'pytest>=9.0.3' --python 3.12 python -m pytest -q)
node hub/tests/hub_js.mjs
(cd travel/datapath-go && go vet ./... && go test ./... -race -count=1)
(cd travel/datapath-go/mobile && go test ./... -race -count=1)
python3 design/generate.py --check
bash scripts/check-no-operator-hosts.sh --self-test && bash scripts/check-no-operator-hosts.sh
bash scripts/check-no-datadog-intake.sh
python3 travel/bond-agent/tests/test_readme_standard.py
python3 scripts/test_release_workflows.py
```

- The Python suites take about 2 minutes together. The tests for the workflows, deploy scripts and copies are in the bond-agent suite, so run it for a change anywhere.
- `uv` ends with `Operation not supported (os error 95)` when the home folder is a network share: set `UV_PYTHON_INSTALL_DIR` and `UV_CACHE_DIR` to a local disk.
- `-race` needs cgo and a C compiler. `mobile/` needs Go 1.25, the engine only 1.21. Without them run `go test ./... -count=1` in the engine and leave the rest to CI.
- `make lint` ends in `|| true` and cannot fail, and `make test` takes the system Python. Use the lines above.
- `make smoke` after a `uv run` in `travel/bond-agent` stops with `.venv/bin/pip: No such file or directory`: `rm -rf travel/bond-agent/.venv` and run it again.

## Checks

Required on `main`: `Grug - Chief`, `Grug - Elder`, `zippie datapath go test` and `android verdict`. Read them live with `gh api repos/quadseven/zippie/rules/branches/main`. A red `zippie agent pytest` (two jobs) does not block the merge button, so look at it yourself.

- Every lint, test and build job runs on a hosted runner. A job is self-hosted only when it needs our network, the cluster, a device or a signing secret (#538). `.github/workflows/_route.yml` holds the only list of who is trusted, and `test_trust_gates.py` pins it.
- **Leak scan.** A ref to another repo of the organization fails unless `allowed-repo-refs` in `check.leak-scan.yml` names it (`infra-public` and `muster`): in the diff, a commit message, the title or the body. Cite this repo's `#N`, or write "the infrastructure repo".
- **Made-up private addresses.** `.github/example-addresses.txt` lists, each in full, the ones that tests and examples may hold; the leak scan fails any other. It reads the list from the base commit, so a new entry, and each line that uses it, carries `leak-guard-allow` until the entry is merged. Never list an address of a network somebody runs.
- **Host names pass the guard.** `check-no-operator-hosts.sh` checks addresses, not bare words, and the router's own name came back that way (#38). Write "the travel router".
- Elder applies ruff's S rules, which this repo's config does not select, so CI is green and the review is not. Run it first: `git diff --name-only --diff-filter=AM origin/main...HEAD -- '*.py' | xargs -r uvx ruff@0.15.10 check --select S,B,ASYNC --ignore S101,B008,S603,S607`.
- `README.md` keeps the sections that `test_readme_standard.py` pins, and its last-checked date.

## Ownership

- The operator owns the router, the home exit, the cluster, the store listings and every key. Agents never create, rotate or enter a key, and start an app release by hand only when the operator asks.
- Issue numbers restarted on 2026-08-28: an older `#N` can mean the earlier repo. `docs/agents/issue-tracker.md` lists the live epics.
- [muster](https://github.com/quadseven/muster) issues the devices' identities. It does not use mTLS; its README says why.

## Pitfalls

One line per trap that holds for the whole repo: the trap, the symptom, the fix. A trap of one folder goes into that folder's `AGENTS.md`.

- `python3 -c` and `python3 -m` look in the current folder before `PYTHONPATH`, so an import check of a copied package passes on a broken copy when it starts in a folder that holds a good one (#783). Change into the copy first, and give the check a broken copy in its test.
- To prove that a test fails without its fix, use `python -B` and clear `__pycache__`: a `.pyc` from the same second serves the old code, and the test seems to work.

### What the reviewer found here

Each kind was raised and then mended on at least three pull requests between 2026-12-17 and 2026-12-31. At most five lines; a new one takes an old one's place.

- Before you open the pull request, read its text against the last commit: every name, number, commit and "all tests pass" must be true of that head, and what you did not deliver stands as a plain `Deferred:` or `After the merge:` line, never as an open box (`unsupported-claim`, #856, #869, #951).
- Write the expected value of a test by hand from the rule or the ticket, or take it from captured real output, never from the constant or the function under test, and let the test see more than one input (`unsourced-test-oracle`, #818, #846, #876).
- For each new branch, test the empty, the missing and the failed case, and let a missing input fail the test: a `guard ... else { return }` or an `importorskip` passes without checking anything (`missing-test-coverage`, #689, #731, #907).
- Hold the lock from the question to the write, but never over a network, a file share or another slow call: do that outside, take the lock again and ask once more before the write. Ask also what a thread or task still running does after stop (`race-condition`, #822, #870, #906).
- When you change a value or what a script does, search for the comment and the README line that describe it and change them in the same commit (`doc-code-claim-drift`, #745, #827, #850).
