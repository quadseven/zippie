# travel/datapath-go/: the packet engine

Read the root `AGENTS.md` and `travel/AGENTS.md` first: the engine exists in two languages, and the second one says which. `zippie/` is the engine, `cmd/` holds its three programs (the router's engine, the phones' home end, the judge of a new engine), `mobile/` is the binding for both phone apps and a module of its own.

Last checked against the code: 2026-12-27.

## Test

- One test, from this folder: `go test ./zippie -run '<TestName>' -count=1`. CI adds `-race`, which needs cgo and a C compiler.
- After a change on the wire, in the scheduler, in retransmits or in the control socket, also from `travel/bond-agent`: `uv run --with 'pytest>=8.0' --with tomli --python 3.9 python -m pytest -q tests/test_datapath_vectors.py tests/test_go_travel_python_home.py tests/test_go_datapath_supervisor.py`. The last two build this engine and run it against the Python home end. Without Go on the machine they skip; CI refuses the skip.
- The judge starts a new engine with the flags of the engine in service. A new version that no longer knows one of them ends at once and can never pass: drop a flag from the agent's start line one version before the engine.
- After a change in the judge, from `travel/bond-agent`: `tests/test_judge_runs_a_real_newcomer.py` and `tests/test_an_agent_adopts_the_newcomer.py`, the same way.
- There is no way to mark a shared vector as a known difference. Mend the engine that is wrong.

## What a merge does

Nothing on a router. It publishes a `zippie-clienthome` image that runs only once somebody pins its digest, and the next daily run brings the engine to the phones. So a change made for the router reaches the phones first.

## Traps

- The home end learns a leg only when it hears from it, so it cannot tell how many legs the far end has. A setting that is right with one carrying leg is refused at home (`DeliverAtOnceOnOneLeg` with `Roam`), because it handed up packets out of order (#865).
- Sent minus received is the shape of the traffic, not loss: an upload looks broken and a download looks fine. Loss comes from the engine's own probes, for each leg, against the other engine on the same path (#888).
- A leg replaced by a new socket on the same path number is a new leg. `AddLink` clears its evidence and its round trip times; a new figure kept by path number must be cleared there too (#893).
- `wg.Add` while `Close` is in `wg.Wait` ends the whole program. `startMu` keeps the two apart, and a `Close` that has begun wins: start a goroutine only behind the same check (#893).
- A weight of zero means that the leg carries nothing. Do not raise it to 1, and count a duplicate on two legs at most (#737).
- `TestIdleTransportZeroWakeups` counts the wakeups of the whole test process. A ticker or packet loop that an earlier test left running fails it, so stop and wait for yours in `t.Cleanup` (#888).
- Before you name a cause, read the engine's log line by line around the event. A deadline of 1 s was filed as one slow reading; the log showed steps of 50 ms, and ticket, comments and pull request had to be corrected (2026-12-26).
