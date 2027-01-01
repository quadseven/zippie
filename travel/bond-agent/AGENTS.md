# travel/bond-agent/: the router's agent

Read the root `AGENTS.md` and `../AGENTS.md` first: eight of these modules also run at the home end. A merge installs nothing on the router; the install, which somebody starts by hand, restarts the bond.

- The code must run on Python 3.9: one thread, one poll loop, no `match`, no asyncio. The router now has a newer interpreter, but CI holds 3.9.
- The suite passes on macOS too, but part of the datapath is Linux only, and CI on Linux is the judge.

## Which legs carry

- A leg has two gates: one drops or holds it in `sync_transport`, the other picks the tier that carries. They must agree on legs of different tiers. A leg that was dropped reads `awaiting transport`, which counts as alive, so two legs took turns for a minute (#775). Drive the real gates over many passes, as `tests/test_tier_swap_once.py` does.
- A link that was just opened counts as heard for six seconds without one answer, and has no round trip. That is no evidence that the leg works: a gate that took it as such swapped the two legs every few seconds, and a stall of some seconds became 45 without internet. Ask `_proves_nothing`, and let a stand-in engine age and forget the round trip as `tests/test_a_stall_is_not_an_outage.py` does; one that always answers hides this.
- `PathRuntime.loss_pct` is 100.0 until a probe has measured it, and a leg that has answered before is evicted when 100 holds for `evict_after_ms`. A test that fakes a leg sets a measured `loss_pct`, or the leg vanishes during the run (`test_dead_leg_eviction.py`, `test_probation_is_bounded.py`).

## The shaper on the bond

`zippie/shaper.py` moves the rate of cake on `pbz0`, where the single flows are visible. On the uplink there is only one WireGuard flow.

- It is **off** until somebody sets `sqm.pbz0.enabled=1`: on 2026-12-26 it cost up to half of a download's speed. The deploy writes that switch once and never again.
- What passed through a limit cannot show that the limit is too low. The rate rises in steps while the shaper is the limit and the round trip is flat (#756).
- After a restart the rate starts at its floor. Until the first queue the steps are large and go past the link on purpose, and the first queue on any leg drops the guesses of all legs (#767). One rate holds for all legs, so a guess left on a quiet or absent leg would lift it for the full one. Slow answers from a leg that carries nothing are no queue: test a rule about the round trip also without any load.
- The package's own scripts ask the network daemon about `pbz0`, which it does not know, so they never start. `zippie_bond.qos` does not ask (#763).
- A start that is tried only once hides why it failed: the next check was planned only after a success, so the shaper was configured, enabled and missing (#763). Plan the next try before the first one, and test the case where every try fails (`test_bond_shaper_survives_a_boot.py`).

## An engine that outlives the agent

With `engine_outlives_agent` a new agent finds a bond that works, and it knows nothing yet (#806). Whatever it says before it has measured is wrong for that bond.

- An empty or a partial leg list takes the running legs away. Nothing is sent before `pass_complete()`, and legs nobody asked for stay until the hold ends.
- Its first verdict on every leg is weight 0, and its first verdict on the route is to withdraw it. Both wait, for a fixed time and only on the engine's own word.
- A new process has empty memos, so its first pass rebuilds what is right: the firewall was flushed under running clients, and the resolver restarted. Look at what is there first (`ensure_firewall(adopt=True)`).
- Test the way back too: with the setting turned off, the engine that was left held the port, and the new agent had none for 3 minutes.
- "Somebody answers on the socket" is not "left behind": a clean-up that ran at every start ended the engine of the agent that was running. An engine is left only if it was started to stay and the agent named in its record is gone.
- `stop` in `zippie.init` ends the engine, not `zippie down`: a rollback puts the old package back before it stops, and that one knows of no engine left behind.

## Pitfalls

- `AF_UNIX path too long` from a test that runs the Go engine under `tmp_path`: a socket path holds about 100 bytes. Use the `socket_path` fixture in `tests/go_engine.py`.
- A test that reads the bond's output through a UDP socket with the default buffer blames the engine for its own loss: a gap releases up to 0.25 s of packets at once. Raise `SO_RCVBUF` and pace the sender, as `test_go_travel_python_home.py` does.
- A built file added to `build.fingerprint` reports drift for ever, because the checks compute it from a source tree without the build. Record its digest in the deploy stamp, as `engine_sha256` does (`test_deploy_ships_the_engine.py`).
- Client names in the resolver's log: the client reads them only from the DHCP lease file, where a device without a hostname stands as `*`. `client-names.sh` mirrors the panel's names into it.
- A resolver check that asks for the root name passes while every real lookup times out. Ask for a real name through the client's own listener, as `resolver_query_answers` does.
- An input of `deploy-openwrt.sh` that is judged after the step that arms the rollback costs two restarts of the bond when it is refused. Judge it before, and say NOTHING was sent.
- A firmware upgrade keeps only what `/lib/upgrade/keep.d/*` names. A new path the deploy installs goes into `travel/gl-mt3000/zippie.keep`.
- In fake-uptime keeper tests, an agent-start log can precede the keeper's next `limit=` assignment. Mark the limit assignment in the test keeper copy and wait for that marker before advancing the clock after a transition log.
