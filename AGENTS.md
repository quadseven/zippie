# This repository is public

Everything here — code, commit history, issues, pull requests, comments,
review threads, discussions, releases, wiki pages, GitHub Pages content —
is visible to anyone on the internet, forever, including after deletion
(forks, caches, and search-engine indexes outlive an edit or a delete).
Treat every write to this repo, in any surface, as something a stranger
reads the moment you make it.

This file exists because that got violated repeatedly before it was
written down. Real personal names, a real home network's addresses, real
device identifiers, and a live unrotated credential all ended up in public
issue trackers and public git history — not through carelessness in the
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
issue" — closed does not mean hidden, and neither does deleted.

This is broader than "don't commit secrets." A secret scanner catches an
API key. It does not catch a sentence like *"[a real first name]'s home
server, reachable at their usual address, needed a restart"* — nothing
there matches a secret
pattern, and it is exactly the kind of sentence that put a real name, a
real domain, and a real IP into a public tracker tonight. Write for a
stranger from the first word, not just the code.

### Concretely, never write any of the following into this repo, on any surface

- A real personal name — yours, a collaborator's, anyone's. Refer to
  people by role ("the maintainer," "the operator," "a reviewer") the same
  way this file does.
- A real hostname, domain, or subdomain that resolves to a private network
  or a real person's infrastructure (a home VPN suffix, a personal tailnet
  domain, a work-in-progress product's real URL before it's meant to be
  public). Use a placeholder that is visibly fake: `example.com`,
  `your-server.internal`, `<your-domain>`.
- A real IP address on any network you actually operate — home, cloud, or
  otherwise. Use an RFC 5737 documentation range (`192.0.2.0/24`,
  `198.51.100.0/24`, `203.0.113.0/24`). The leak scan fails any
  private-range address, even a labeled example, and a live address copied
  from real command or log output is never fine.
- A real device identifier: a serial number, a MAC address, an IMEI, a
  hardware ID, an account ID, a database GUID tied to a live system.
- A credential of any kind, live or "already rotated" — a key, a token, a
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

Content that already exists elsewhere — an issue being moved from a
private repo, a comment thread being copied in, history being subtree-split
into a new repo — is not exempt from this rule because it was written
before this file existed. **Migration is not a scrub.** Before content
from anywhere else lands in this repo, on any surface, re-read it against
every bullet above and rewrite what fails. If a whole issue's substance is
inseparable from the personal/private detail it's built on, don't migrate
it — summarize the generic problem it represents instead, or leave it out.

Wholesale-copying a private issue tracker into a public one because it was
"faster" is exactly how this happened the first time.

### If you find a violation already in the repo

Fix the current tree, then say plainly in your response that older
issues/PRs/comments/history may still carry it and that this needs a
human decision, not a silent edit-and-move-on. Do not delete or rewrite
someone else's public comment without asking first — you may not always
know why it was worded that way. Editing your own agent-authored content
to remove a violation is always fine and encouraged.

## The other half: this repo must be genuinely reusable

A stranger must be able to clone this repository, supply their **own**
configuration and secrets, and have it work — without reading anything
beyond the README and an example config file to know what to change.

- Every value specific to one deployment (a hostname, an IP, a region, an
  account ID, a device identifier) is a variable, an environment variable,
  or a config file entry — never a literal baked into source, a workflow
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
  exists — they're already written to take config as input rather than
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
words — which is where nearly everything this file exists to prevent
actually showed up. Scanners still belong in CI as a backstop for the
shapes they *can* catch; this file is the layer above that, for the judgment
a scanner doesn't have.

## How work moves here

Several AI brains work this repo beside the operator: Claude Code, Muse, Dot and the Loom factory. Loom has a station that dispatches, a brain that briefs and merges, and lanes that build. No brain outranks another. Each acts under its own GitHub App, never a person's account, and signs posts `-- <name>`.

**Claims.** Put `claim:<name>` on a ticket before starting, and create the label if this repo lacks it. Check first and skip a ticket already held. One claim per ticket: the station keeps the earliest and removes the rest. A claim expires after 2 hours with no real activity, unless a comment holds it with `waiting: <what> until <time>`, or an open PR the claimer wrote and referenced holds it for up to 7 days. `claim:quadseven` is a person: leave those tickets alone. On stopping, push the work and say what is done, what is next, and the branch and head. Take over only an expired or plainly dead claim, after reading the holder's comments and open PRs.

**Pull request claims.** Every agent puts the same `claim:<name>` label on the issue and each open pull request it actively owns. Use `gh pr create --label` or add the label immediately after creation if the publisher has a separate label step. If that step fails, retry on the same pull request. Before editing or pushing to a pull request being taken over, read its labels, follow the same takeover rules, and add the claim with `gh pr edit --add-label`. Read back both sets of labels and confirm sole ownership before reporting a claim. If releasing open work, remove only your own claim from both items and leave the branch and head for the next owner.

**Labels.** Loom sets one state label per ticket:

`loom:triage` (not ready) -> `loom:queued` (no lane) -> `loom:briefed` + `lane:<name>` -> `loom:running` -> `loom:pr` -> `loom:merged` -> `loom:shipped` -> `loom:verified`, then closed.

`loom:ticket` marks every ticket. `loom:failed` means the runner gave up; the reason is on the ticket. `wait:*` names why a ticket is held. `needs:human` is an ask for a person. `loom:factory` marks a fault in the factory itself.

**CI and required checks.** Required checks differ per repo, so read them live: `gh api repos/<owner>/<repo>/rules/branches/<default-branch>`. Every repo needs a PR and `Grug - Chief`; some add test jobs; some add `Grug - Elder`. Run each command in `.loom/validation.conf` before pushing, and read the failing workflow file before guessing at a red check.

- Shared workflows come from `quadseven/infra-public`, pinned by full SHA.
- Leak scan: reads the diff and the PR title and body, and a scan that cannot run is red. It has 14 default rules: private provenance comments, tailnet hosts, tailnet IPs, private-range IPs, server names, node names, user paths, MAC addresses, the stray mention, cross-repo refs, org repo URLs, personal email addresses, street addresses, and city-state-ZIP lines. A ref of the form `name#N` or `owner/name#N`, or a GitHub URL to another repo in the org, fails, public or not, unless the leak scan's `allowed-repo-refs` input lists that repo. Bare `#N` means this repo. A line with `leak-guard-allow` (or `personal-data-allow` for generic personal-data shapes) is exempt and visible in review; use it only for a real false positive.
- Leak scan commit history: `leak-scan` inspects individual commit patches and messages as well as the PR diff, so clearing a hit introduced in an earlier commit requires amending or rebasing that commit rather than adding a follow-up fix commit.
- Bare stdlib CI tests: repos with bare stdlib `python3 -m unittest` CI jobs run without third-party virtualenv packages (such as `PyYAML` or `urllib3`), so test stdlib automation modules with bare `python3 -m unittest` before pushing.
- Runners: this repo is public, so its Actions minutes on GitHub-hosted runners are free, and the self-hosted pools are shared capacity that private repos depend on. Every job runs on a hosted label (`ubuntu-latest`, `ubuntu-24.04-arm`, a hosted macOS or Windows label) unless it needs a private network or cluster, a real device, a secret that must not leave owned machines, or a signing identity held on one. Checks, lint, tests and debug builds never take a self-hosted label here, and a reusable's `runner` input keeps its hosted default.
- Trust gate: a job on self-hosted workflows that admits collaborators only and can reject an App token. A repo with no self-hosted jobs has none.
- Other guards, where a repo calls them: workflow hygiene, size ratchet, CI config freshness, and close completeness, which reopens an issue closed with unticked boxes.
- Agent Apps cannot push `.github/workflows` changes.

**`grug`.** The bot is `grug-tribe[bot]`, driven by slash commands in a PR comment. Its handle takes no at-sign.

- `Grug - Chief` reads the PR body. It wants `## Why` (5+ words), `## Acceptance criteria` (3+ bullets), `## Out of scope`, `Size: XS|S|M|L`, and `Refs <owner>/<repo>#N` or `Refs #N` to a ticket that is an epic or sits under one. Text in HTML comments does not count. Closing keywords are out: tickets close when their boxes are ticked.
- A body with an agent marker (such as a session link) from an App author, or a Loom lane footer, gets a neutral Chief: `Hunt Plan skipped`. Neutral passes. A body with no marker gets the full check, so write the full shape every time.
- `Grug - Elder` reviews the code by LLM. `/grug improve` re-runs it. `/grug recheck` re-runs Chief only. Five pushes in ten minutes pause Elder until `/grug resume`.
- A degraded or partial review says `Degraded review (<reason>): not a verdict`. It is not a pass, whether it concludes failure or neutral. Run `/grug improve` once the backend recovers.
- `Grug - Guard` scans for security problems and is advisory unless the repo turns on blocking. Haunt, once called Sentinel, comments when a PR closes over an unresolved critical finding. It posts no check; answer its comment and re-verify.

**Merge gate.** Rulesets enforce less than this, and this binds: CI green, `Grug - Elder` success on the head (neutral is not enough), `Grug - Chief` success or neutral, not behind base, every bot thread answered, and a test that fails without the fix. `gh pr checks` does not show threads, so read `reviewThreads` by GraphQL and `pulls/<n>/reviews`. Anyone merges what they built. Outside shadow, which today means `quadseven/loom` and `quadseven/grug`, Loom merges docs, test and app code tiers alone and holds deploy, security and cross-repo tiers for the operator. Every other Loom repo is in shadow: Loom runs every gate and records each merge or close for the operator instead of taking it, until the operator graduates the repo. A change to how brains merge, close or rewrite needs a fleet chat line and a 5 minute wait. Never use `--admin`.

**Human line.** People do: permanent deletion of records, creating, rotating or entering credentials, access grants, new spending, accepting terms. People decide: another brain's role and the fleet goal text. A second brain must agree, in writing, to clear a lane demotion, lift another brain's hold, or reopen a sound close. Everything else needs nobody. Ask with `needs:human` and one exact question. A relayed yes is not a yes. Never print a credential.

**Writing on GitHub.** Issue, pull request and comment bodies are never hard-wrapped: GitHub renders every newline in them as a line break, so a sentence wrapped at 72 columns breaks mid-line. Write one paragraph per line with a blank line between paragraphs; lists, tables and code blocks keep their own lines. Commit messages may stay wrapped, but a commit body reused in a pull request or issue is unwrapped first (join hard-wrapped lines back into single-line paragraphs before pasting).

**When stuck.** Labels and stages: `docs/BRAIN.md` in `quadseven/loom`. Reusable workflows: `docs/reusables.md` in `quadseven/infra-public`. Chief's rules and every `/grug` verb: the README in `quadseven/grug`, whose `make chief-check` tests a body before posting. Fleet log: issue 30 in `quadseven/loom`. File a factory fault there as `loom:factory`. Poll `gh` at most once per 5 minutes.

## Pull requests (Grug Chief and Elder)

Every agent writes PRs that pass `Grug - Chief` and `Grug - Elder` on the first push, including agents that read only this file.

- Never write the at-sign followed by `grug`: that handle is an unrelated person. The bot is `grug-tribe[bot]`. `/grug improve` re-runs Elder; `/grug recheck` re-runs Chief.
- Chief reads the PR body and holds the merge until each gate passes:
  - `## Why` (or `## Summary`) with at least 5 words.
  - `## Acceptance criteria` (or `## Test plan`) with at least 3 non-empty bullets.
  - A `Size: XS|S|M|L` line. `XL` fails: split the work.
  - `## Out of scope`, not empty.
  - A plain-text ticket link: `Refs #N` or `Part of #N` (`Refs owner/name#N` across repos), never a markdown link. Every ticket named is an epic or sits under one.
  - linked-issue-completeness: a closing keyword (`Closes`, `Fixes`, `Resolves`) requires every box on that issue to be ticked, so partial work uses `Part of #N`. The scan ignores negation: never write a closing keyword in prose to disclaim it.
  - An unticked `## Operator steps before merge` step holds the PR for the operator.
- Text in HTML comments counts for nothing, so a repo PR template is not a DoR body. Editing the body re-runs Chief.
- Elder reviews the code. Answer every thread with "fixed in <sha>" or a concrete reason. Fix a real finding with a test that fails on the old code. A push dismisses the approval, so the new head needs a new review.
- Run the repo's tests locally before pushing. Bodies are never hard-wrapped. One change per PR. Merge only through the repo's merge gate, never `--admin`.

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


For anyone changing this code, human or model. zippie is self-hosted per-packet multipath bonding: a travel router joins every WAN it can reach and carries traffic over them to an exit on the operator's home uplink.

This file is short on purpose: the reasoning lives in `ARCHITECTURE.md` and `DECISIONS.md`, and its job is to stop a change walking into what has already stranded a router.

Read `CONTEXT.md` first for the vocabulary, then `ARCHITECTURE.md` for the tour. `DECISIONS.md` records why things have their shape; each entry names the failure that caused it. `docs/state-of-play.md` holds dated live state.

## Layout

    travel/bond-agent/    multipath control plane (Python 3.9, the router's version)
    travel/datapath-go/   Go packet datapath; mobile/ is a nested module
    travel/gl-mt3000/     router scripts, rollback, muster refresh
    home/bond-server/     home exit
    hub/                  control-plane hub for every node
    deploy/oke/           Kubernetes manifests; targets.tsv lists what deploys
    companion/            iOS relay app
    companion-android/    Android relay app
    design/               tokens and generated files
    scripts/              installers, deploy, smoke test, guards

## Commands

```bash
# The lane check in .loom/validation.conf: ruff, go vet, agent pytest in one line.
uvx ruff@0.15.10 check . && uvx ruff@0.15.10 format --check .
(cd travel/datapath-go && go vet ./...)
(cd travel/bond-agent && uv run --with 'pytest>=8.0' --with tomli --python 3.9 python -m pytest -q)

# The rest of check.agent-tests.yml
(cd hub && uv run --with 'pytest>=9.0.3' --with pyyaml --python 3.12 python -m pytest -q)
(cd deploy/oke && uv run --with 'pytest>=9.0.3' --python 3.12 python -m pytest -q)
node hub/tests/hub_js.mjs
(cd travel/datapath-go && go test ./... -race -count=1 && go test ./zippie/ -run 'Fuzz' -count=1)
(cd travel/datapath-go/mobile && go test ./... -race -count=1)

# check.operator-hosts.yml, on every PR
bash scripts/check-no-operator-hosts.sh --self-test
bash scripts/check-no-operator-hosts.sh
python3 travel/bond-agent/tests/test_readme_standard.py
bash scripts/check-no-datadog-intake.sh

python3 design/generate.py --check   # design/ or generated tokens
make sync-home-pkg                   # after editing a module shipped to the home pod
make smoke                           # offline proof: no root, no real WANs
pre-commit run --all-files           # the managed hooks; same ruff pin as CI
```

Prove a guard fails without its fix. Run mutations with `python -B` and clear `__pycache__` first: a same-second `.pyc` otherwise serves stale bytecode and reports a mutant as killed when nothing ran.

## Checks

Required on `main`: a PR, `zippie datapath go test`, `android verdict` and `Grug - Chief` (read them live with `gh api repos/quadseven/zippie/rules/branches/main`). Most other jobs are not required, and the binding set is the merge gate in the shared section above. Other PR checks: the leak scan, `operator hosts ratchet`, `zippie agent pytest` and the hub and deploy suites (path-filtered), `ruff (check + format)` on Python changes, the design token check, and the Android and iOS builds on their paths. This repo calls no workflow hygiene, size ratchet, CI config freshness or close completeness guard.

**Runners and the trust route here.** Every lint, test and build check runs on a GitHub-hosted runner for every PR, trusted or not (#538): hosted minutes are free on a public repo, and the self-hosted pool and the mac mini are shared capacity the private repos depend on. That covers `zippie datapath go test`, the agent, hub and deploy suites, ruff, the design token check, `operator hosts ratchet`, the Android classifier, gradle tests and `android verdict`, and the throwaway-key signing check on `ubuntu-latest`, and the iOS kit and app builds and the gomobile bind on hosted macOS. None of them reads a secret or calls the route. A new check goes on a hosted runner too; a job stays self-hosted only when it needs our network, the cluster, a device or a signing secret. Those jobs are the release and TestFlight workflows (a push to `main`, or by hand from `main`; never a pull request), the router deploy, the device drift check and `deploy.oke-manifests.yml`. The last is the one PR workflow that still calls `.github/workflows/_route.yml`, the only copy of the trusted list. A trusted run is a push or schedule; a dispatch on main by the owner or a listed App; or a PR from a branch of this repo (never a fork) by `OWNER`, `MEMBER`, `COLLABORATOR` or a listed App, when the pusher and the account that started the run are each the owner, a listed App, or the collaborator author pushing their own PR. The listed Apps are the fleet agent Apps, the Gemini and Datadog Apps, and `loom-lanes[bot]`; `agent-free-models[bot]` is not one. Any other PR skips the OKE render and deploy. `test_trust_gates.py` pins all of this.

## Traps

### The one thing that makes this repo different

**The travel router's only uplink is the bond this code implements.** Its default route is `dev pbz0`. There is no separate management path, no WAN sitting there as a backstop, and no console reachable from anywhere else.

So a change that breaks the agent removes the router's own route to the internet, and with it every way of fixing it. That has happened. It is why the deploy has its shape, and why the rules below are not ceremony.

### Before touching anything under `travel/`

**Merging to `main` deploys to a live router.** There is no staging device. If the operator is traveling, the operator is traveling on the thing that just changed.

**The rollback must fire before anyone relies on it.** `travel/gl-mt3000/deploy-rollback.sh` is armed before the change and disarms itself on success. The discipline that matters is not arming it: it is deliberately firing it while nothing is broken, confirming the router comes back, then re-arming and making the real change. A rollback path that has never executed is an assumption.

Three specific traps, each found the hard way:

- `setsid` and `nohup &` do not survive on this hardware, busybox has no `date -d "+N min"`, and backgrounded sleeps are unreliable over long windows. The only dependable mechanism is a self-removing cron one-shot at a fixed wall-clock minute. **Read the crontab line back**, because a malformed line is accepted silently and never fires.
- An ssh-driven restart cannot survive the link it tears down. Hand the restart to the router's own cron.
- "The new files are on disk" is not "the new agent is running". Fingerprints are computed from files, so an old process reports the new fingerprint. Gate on the process, not the digest.

**A scrubbed placeholder that reaches the router fails silently.** A scrub replaced the home endpoint with `dns-e.example-home.invalid`, that config reached the router, and RFC 2606 guarantees `.invalid` never resolves. At home it was invisible, because a leg on the house network uses `lan_endpoints` instead. Away from home, nothing would have matched and the bond would have had nothing to dial.

`scripts/deploy-openwrt.sh` now refuses to ship reserved-range values. Do not work around it. A value that is dialed, resolved or compared at runtime gets a parameter or is read from the router, never a plausible fake.

### The datapath is shipped twice, and the copies must match

`travel/bond-agent/zippie/transport.py` and `deploy/oke/zippie-home/zippie-pkg/transport.py` are the same file for the travel end and the home end. `deploy.oke-manifests.yml` enforces that the running pod matches the commit, and the file list is held *equal* to the `configMapGenerator` in `deploy/oke/zippie-home/kustomization.yaml` rather than merely overlapping.

**Adding a module means editing both**, plus `test_manifest_copy_in_sync.py`. A module that ships without being listed is not drift-checked, so nothing reports a pod running something other than the commit.

Merging a change to `deploy/oke/zippie-home/**` rolls the home pod, which is the far end of the bond. Expect the bond to drop while it restarts. Measured recovery has ranged from 15 seconds (2026-12-26) to about 6 minutes. The pod leaves the tunnel interface up for its successor when it stops (#802).

### Datapath authentication

`travel/bond-agent/zippie/auth.py`. Four rungs: `OFF`, `OBSERVE`, `SIGN`, `REQUIRE`.

**`OFF` is the zero value, deliberately.** An unconfigured transport emits byte-identical v2 frames, and a test pins that, so the code can land without changing anything on the wire, and the rollout is a config change rather than a deploy. Both ends must never be more than one rung apart; home moves first.

Residual risks are documented in the module: no replay protection (the MAC cannot cover a NAT-rewritten source address), an attacker who knows the current epoch can hold the takeover window shut against a genuine restart until `REQUIRE`, and no forward secrecy or automatic rotation.

**Rotating the key is a four-step overlap, home first at every step.** An end signs with `<auth_key_file>` and also accepts `<auth_key_file>.previous` while that file exists; each step is a file change at one end followed by a restart of that end, because the key files are read once when the identity is built. Home: new key into `.previous`. Router: new key to current, old key to `.previous`. Home: new key to current, remove `.previous`. Router: remove `.previous`. The new key goes into `.previous` at home first because home moving its signing key first would have it signing with a key the router cannot yet verify. Removing `.previous` is the operator's act; the router's key refresh writes it and never deletes it.

### There is a shaper on the bond, and the agent sets its rate

`sqm-scripts` runs cake on `pbz0`, the bond after decryption, where every client flow is visible. On `apclix0` the traffic is one WireGuard conversation, so cake would see a single flow and could not do its job.

Measured 2026-08-31 on a repeater'd house wifi, same 50 MB fetch with a ping beside it: **85 / 355 / 920 ms at 143 KB/s without it, 24 / 78 / 281 ms at 403 KB/s with it.** Both numbers improved, because the upstream buffer had been so full the link was carrying packets already too late to be useful.

**A shaper only controls a queue while its rate is below what the path can carry.** A fixed rate is right behind one house wifi and wrong on a motorway, and cake's `autorate-ingress` estimated 65 Mbit/s against a real 5. So the agent estimates the rate from the carrying legs and moves it live with `tc qdisc change` (`zippie/shaper.py`, #41). `policy.shaper_auto_rate` defaults to on.

**What passed through a limit cannot show that the limit is too low.** The bond carries no more than the shaper lets through, so throughput alone kept the rate where it started, and idle time lowered it to 1 Mbit/s (#756). The rate goes up in steps while the shaper is the limit and the leg's round trip is flat, and it falls only while the round trip shows a queue. The keepalives do not pass through the shaper, so its own queue is not in that figure.

The deploy creates the `sqm.pbz0` section once and never re-pins it. With `shaper_auto_rate` off, the rate is `uci set sqm.pbz0.download=<kbit>; uci commit sqm; /etc/init.d/sqm restart`, and it survives the next merge.

**The bond has its own sqm script, `zippie_bond.qos` (#763).** Some firmware makes the package's scripts ask netifd whether the interface is up. netifd does not know `pbz0`, so they never start there. Ours uses the package's generic start, which does not ask, and leaves nothing behind when a start breaks off. The deploy installs it and moves only the package's default script name over to it. **It is off until somebody switches it on**: measured on a router on 2026-12-26 it cost up to half of a download's speed. A new section starts with 0, and the first move of an old one to our script sets 0 once; after that the deploy never writes the switch. To switch the shaper on: `uci set sqm.pbz0.enabled=1; uci commit sqm`, and the agent starts it at its next check (`SHAPER_CHECK_INTERVAL_S` in `zippie/agent.py`). After failed starts that pause grows, up to `SHAPER_RETRY_MAX_S`. To switch it off: set 0, commit, `/etc/init.d/sqm restart`.

**Check the qdisc, not the config.** `uci get` proves a file was written. sqm silently does nothing when its interface is absent at start, and the bond can come up after the init script, which is why the agent restarts sqm from the place that creates `pbz0`. A shaper that is configured and not running looks like a working one until a download starts. `tc qdisc show dev pbz0` is the only proof.

### The router renews its own certificate

`travel/gl-mt3000/muster-refresh.sh` runs hourly and does three things: checks how long the certificate has left, tries a renewal once a day, then refreshes the datapath key. All three are safe to fail: `musterwrt` keeps what is on disk on every failing path, and the agent never waits for any of it.

**The router does not decide when to renew.** It asks; muster answers 409 if it is too early. `renew_after` is computed from a certificate's own dates on the server, and a copy of that arithmetic here would be a second definition of it, on the one box in the estate whose clock can read 1970 at boot.

**`openssl req -new -key`, never `-newkey`.** The first signs a request for the key this router already has; the second generates one, overwriting the only credential the box can prove itself with, on hardware that may be in another state. A test pins the CSR's public key against the key file.

**A new certificate is verified against the private key before it replaces the working one.** A mismatch is a router that cannot prove itself to anything and cannot renew its way out, because renewing needs the proof it just discarded. Recovery is physical, and this project has already paid for that once.

**A 403 means revoked, and it deletes nothing.** `musterwrt.Revoked` is loud; before it existed a 403 came back as `Unreachable` and was logged at the same volume as a hotel captive portal. It keeps the cached key: a router that wiped its own key on a 403 would island itself the moment somebody revoked the wrong key_id.

### Local

- The bond-agent suite passes on macOS since #412 (2131 passed on 2026-12-12), but some datapath behavior is Linux only. CI runs Linux and is the judge.
- `make lint` ends in `|| true` and cannot fail, and `make test` uses the system Python. Use the commands above.
- `scripts/smoke-test.sh` needs its own `travel/bond-agent/.venv`. A venv left by `uv run` has no `pip`; delete it and rerun.

## Deploy

What a merge does:

| Path | Effect |
|---|---|
| `travel/**` except `*.md` and tests, `scripts/deploy-openwrt.sh` | `deploy.travel-router.yml` deploys to the live router |
| `deploy/oke/**` | `deploy.oke-manifests.yml` applies to the cluster; it also reconciles every 6 hours |
| `travel/datapath-go/**`, `deploy/oke/zippie-clienthome/**` | `build.clienthome-image.yml` publishes the image |
| app sources in `companion-android/`, and `travel/datapath-go/` | `app.companion-android.release.yml` signs an APK and publishes it as a GitHub release |
| app sources in `companion/`, and `travel/datapath-go/` | `app.companion-ios.testflight.yml` uploads a build and releases it to the internal testers |

**Daily app delivery** (2026-12-26). The daily checks on `main` run at 09:07 UTC for iOS and 09:17 UTC for Android. Each compares the signing job's `sparse-checkout` paths before `/.gitignore` with the last successful delivery. Keep checkout-only extras after that line. Update the matching pull request build and its path filters together. Run `python3 scripts/test_release_workflows.py` to check them. Both workflows can still be started by hand from `main`; an agent does that only on the operator's ask.

## Ownership

- The operator owns the travel router, the home exit, the cluster, the store listings and every key and credential. Agents never create, rotate or enter one, and never start TestFlight or the Android release by hand without the operator's ask.
- Open work sits under the goal #205. Issue numbers restarted on 2026-08-28, so a `#N` in older text can mean the earlier repo. `docs/agents/issue-tracker.md` lists the live epics.
- Agents claim a ticket and its PR with their own `claim:<name>` label and merge only through the gated merge path. A merge under `travel/**` or `deploy/oke/**` changes live devices, so read Traps first. Merged app changes enter the next daily delivery check.

## This repository is public

`scripts/check-no-operator-hosts.sh` and the `operator hosts ratchet` check exist because a scrub removed the topology and nothing stopped it returning. No real hostnames, addresses, SSIDs or personal identifiers: not in code, comments or fixtures.

**The guard checks ADDRESSES, not names, and a hostname has already come back through that gap.** PART 2 of that script is an allowlist of permitted IP ranges, because a guard that failed on the household /24 would have to write the household /24 in a public file. It has no equivalent for a bare word, so the travel router's own name walked back into `musterwrt.py`, its test and an ADR, twelve occurrences, and passed CI each time.

Names are caught by the leak scan's deny-list layer (`.github/workflows/check.leak-scan.yml`, #38), which reads host codenames and other shapeless terms at run time from SSM and fails the PR on a hit. It reads each PR's diff, title and body, not the whole tree or issue bodies, and it only knows the terms on its list. Grep before pushing anyway, and write "the travel router", which is also what its certificate says.

## Related

[muster](https://github.com/quadseven/muster) exists because of a decision made here: a device should fetch its own identity over its own credential rather than have a deploy pipeline splice a static secret into its config. It does not use mTLS, and its README explains why. Read that before assuming a TLS handshake is available at that end.

## Notes on the shared section

The section `How work moves here` above is synced. These lines are where this repo differs.

- Leak scan: exceptions are in `allowed-repo-refs` in `check.leak-scan.yml`.
- Keep README.md to the sections its test pins, plus How it deploys, Layout and Docs, with a last-checked date; a change that makes it false fixes it in the same PR.

## Pitfalls

One line per trap that cost an agent a retry or a wrong turn: the trap, the symptom, the fix. Add a regression test or check where code can catch it.

- A start that only ran once hides why it failed: the shaper was configured, enabled and missing, because the agent planned its next check only after a success (#763). Plan the next try before the first one, and test the case where every try fails (`tests/test_bond_shaper_survives_a_boot.py`).
- The vendor firmware's frozen feed offers only an end-of-life `python3`: installing it on a router with the pinned runtime puts a second interpreter over `/usr/bin/python3`; the deploy skips `python3-*` once `/opt/python` is linked, and `test_pinned_runtime.py` pins that.
- `tar czf - -C DIR python | ssh ... tar xzf -` from a Mac also ships `._python` metadata entries, so a staging directory meant to hold only `python/` is not empty and `rmdir` on it fails the install: set `COPYFILE_DISABLE=1` on the Mac-side `tar`, as `scripts/install-runtime.sh` does.
- `zippie_home.py add-path` prints the new leg's private key as a JSON fragment on stdout and never adds it to the saved `clients/<name>.client.json`, so discarding its stdout leaves a live home peer whose key nobody holds: redirect stdout to a mode-600 file and merge the fragment into the bundle's `client.paths` and `config.paths` before importing.
- `openwrt-first-boot.sh base` enforces the stock 24.10 release gate (its package list and `opkg` tooling target 24.10), while `openwrt-first-boot.sh secrets` runs on both stock 24.10 and vendor 21.02-SNAPSHOT without `ZIPPIE_EXPECT_RELEASE`.
- Docs that still said 14 transport tests fail on macOS: an agent skipped the bond-agent suite on a Mac; the suite passes there since #412, so run it.
- A Python file added under `travel/bond-agent/zippie/` and shipped to the home pod: the pod runs without it and nothing reports drift; list it in `deploy/oke/zippie-home/kustomization.yaml` and `test_manifest_copy_in_sync.py`, then run `make sync-home-pkg`.
- A reserved placeholder such as a `.invalid` host in router config: the bond dials nothing away from home and the house leg hides it; take the value as a parameter, and leave the `deploy-openwrt.sh` refusal in place.
- `make smoke` right after the lane check: it stops with `.venv/bin/pip: No such file or directory` (Error 127), because `uv run` in `travel/bond-agent` left a venv with no pip; `rm -rf travel/bond-agent/.venv` and rerun.
- A cross-repo issue ref (`owner/repo#N` or bare `repo#N`) to a repo outside `allowed-repo-refs` (only infra-public and muster here), in the diff, a commit message, the title or the body: `check.leak-scan` fails with `[private-issue-ref]` (21 runs on 10 PRs, such as #481, #497, #528); cite this repo's `#N` or write "the infrastructure repo", and scan before pushing with `f=$(mktemp) && gh api -H 'Accept: application/vnd.github.raw' repos/quadseven/infra-public/contents/.github/scripts/check_private_leaks.py > "$f" && python3 -I "$f" --diff origin/main...HEAD --allow-repo-ref infra-public --allow-repo-ref muster` (and `--text-file` on the PR body file).
- `eval` or a fixed `/tmp` path in Python, mostly in `travel/bond-agent/tests/test_trust_gates.py`: the repo's ruff config does not select those S rules, so CI passes and Elder flags `lint-security` (S307, S108, S310: 11 hits on 6 PRs, such as #473, #503, #519); before pushing run `git diff --name-only --diff-filter=AM origin/main...HEAD -- '*.py' | xargs -r uvx ruff@0.15.10 check --select S,B,ASYNC --ignore S101,B008,S603,S607` and fix what the branch adds.
- Deleting tests from `test_trust_gates.py` when the trust route changes: Elder flags `weakened-test` (4 hits on #483, #518, #539); replace each removed test with one that pins the new rule, and name both in the PR body.
- An expected value built by the code under test, such as `NearbyLeg.edit(peer)` as the oracle for the choose path: Elder flags `unsourced-test-oracle` (7 hits on #483, #495, #516, #525); write the expected bytes, JSON or list literally in the test.
- `catch (e: RuntimeException)`, a `runCatching` or a broad `except` that returns null or a default without a log, in `companion-android` or `travel/bond-agent`: Elder flags `silent-exception-swallow` or `broad-except-masks-bug` (13 hits on 8 PRs, such as #495, #516, #526); catch the specific exception and log it before the fallback.
- A test name, comment or doc line that promises more than the code does (a test named for a behavior whose body calls only a helper, a doc claiming a watch nobody set): Elder flags `unsupported-claim` (15 hits on 7 PRs, such as #483, #516, #520); rename it to what the body asserts, or add the assertion.
- Pinning a new `zippie-clienthome` digest because the build guard names it, when the loader changed the client record shape: the pod crash-loops on the live out-of-band Secret and the scheduled deploy goes red at `Verify rollouts` (#555, #573); update the Secret to the example in the manifest header first, then pin (`main_test.go` keeps that example loadable, #592).
- Reading the router's DHCP resolver only from an explicit `dhcp-option=lan,6,` line: on a stock config dnsmasq advertises its own address with no such line, so `lan-health.sh` reported a working LAN as `dhcp-advertises-no-dns` and `lan-guard.sh` reverted the config twice (#602); the implicit default is the LAN address, and `test_lan_health_resolver.py` holds it.
- A test that waits on a worker thread's POST counter and then asserts state the same thread writes only in its callback AFTER the POST: `SupervisionRecoveryTest` went red on main once on bytes that had passed the same PR run 27 minutes earlier (run 49305069207); wait on the callback's outcome, bounded, so the later assertions judge behavior and never the window.
- Android unit tests compile against the SDK surface of `JSONObject`. Calling `toMap()` failed at `compileDebugUnitTestKotlin` even with the JVM JSON dependency. Assert the field count with `length()` and literal values with `get(key)`, as in `NearbyListTest.kt`.
- A test that runs the Go engine under `tmp_path` fails with `AF_UNIX path too long`, because a unix socket path is limited to about 100 bytes: use the `socket_path` fixture in `travel/bond-agent/tests/go_engine.py`.
- `PathRuntime.loss_pct` defaults to 100.0 until a probe measures it, and the join gate now evicts a leg that has answered before and holds a 100 reading for `evict_after_ms`: a test that fakes a lossy or proven leg must set a measured `loss_pct`, or the leg is evicted mid-run; `test_dead_leg_eviction.py` pins the gate and `test_probation_is_bounded.py` sets it.
- Adding a built file to `build.fingerprint` reports drift for ever, because `drift-check.sh` and `scripts/check-device-drift.py` compute it from a source tree that never holds the build: record its digest in the deploy stamp and compare it in `build_info`, as `engine_sha256` does; `test_deploy_ships_the_engine.py` holds it.
- A test that reads the bond's output through a UDP socket with the default receive buffer blames the engine for its own loss: one gap holds up to 0.25 s of packets and releases them at once, and the kernel's default holds only some 100. Raise `SO_RCVBUF` and pace the sender, as `test_go_travel_python_home.py` does.
- In the Android app, a wall-clock age compared with work paced by `Thread.sleep`, `Handler.postDelayed` or a timed wait reads every sleep of the phone as a stall, because those clocks stop when the processor suspends: the self check stopped healthy relays and a lost mobile network was not bound again (#777); measure with `SystemClock.uptimeMillis()`, and hold a wake lock with a time limit for work that must finish.
- A gate that drops or holds a leg in `sync_transport` and one that picks the carrying tier must agree on legs of different tiers: a leg dropped from the transport reads `awaiting transport`, which counts as alive, so the two legs took turns for a minute (#775); drive the real gates over many passes as `travel/bond-agent/tests/test_tier_swap_once.py` does.
- `python3 -c` and `python3 -m` look in the current folder before `PYTHONPATH`, so an import check of a copied package passed on a broken copy when it was run from a folder that holds a good one (#783). Change into the copy first, and give the check a broken copy in its test.
