# hub/: the page that shows every node

Read the root `AGENTS.md` first. `hub.py` is one program with no dependency outside the standard library; keep it so. It asks the routers, and the phones report to it. Why the page looks as it does: `DESIGN-hub.md`.

Last checked against the code: 2026-12-27.

## Test

- `cd hub && uv run --with 'pytest>=9.0.3' --with pyyaml --python 3.12 python -m pytest -q tests/<file>.py`, and `node hub/tests/hub_js.mjs` from the root for every change in `static/hub.js`.
- Then copy: `cp hub/hub.py hub/static/* deploy/oke/zippie-hub/hub-app/`. `make sync-home-pkg` leaves these files out. `test_hub_app_copy_in_sync.py` in the bond-agent suite, not in `hub/tests`, fails on a difference.
- A new static file also needs a line in `deploy/oke/zippie-hub/kustomization.yaml`. The mount is flat, so the page works on a laptop without that line and the file is missing in the cluster.

## What a merge does

A change to the copies under `deploy/oke/zippie-hub/` restarts the one hub pod, and the page is away for that moment. The phones and the routers carry on.

- A green deploy does not prove a hub change live: the step `Prove the cluster is running THIS commit's code` reads only `zippie-home` and passes without a look at the hub. Read `hub.py` in the ConfigMap that the running Deployment mounts, with `go-template` and `index`; `jsonpath` reads the dot in the file name as a separator and returns nothing.

## Traps

- One slow router or one slow reader must not take the page from everybody: the server has 32 connections, and at most 8 of them may wait for a history (#876, #884). A new route that waits for something else needs a limit of its own, so that `/livez` still answers.
- Python's `json` reads and writes `NaN`, which no browser accepts, so one bad number in one report broke the whole list. Parse every body from outside with `read_json` (#876).
- A node that is down is described by what the hub sees now, never by the last report (#893). The same holds for the page: a list that could not be read is not "All quiet".
- The states and reasons of a leg stand in `hub.py`, in `travel/bond-agent/zippie/dynamic.py` and in `docs/leg-report/schema.json`, which both suites read. A new reason goes into all three, and into the page's words (#869).
- A phone that left by choice is not a fault. Test a new health rule with one that left, one that sleeps and one that is gone (#886).
- Tests here read counters that another thread writes. Wait, with a limit, for the state itself; a test that read two counters in between failed at random (#14).
- A test that sets a bound on time counts processor time, not the wall clock: a busy runner fails the other kind (#724).
