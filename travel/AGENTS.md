# travel/: the router and its packet engine

Read the root `AGENTS.md` first. This file covers `gl-mt3000/`, `datapath-go/` and the router scripts in `../scripts/`. The agent has its own in `bond-agent/`, the engine its own in `datapath-go/`.

**The router's only uplink is the bond this code implements.** Its default route is `dev pbz0`; there is no management path beside it. A change that breaks the agent also removes the way to repair it. That has happened (D18 to D21 in `DECISIONS.md`).

## Deploy and rollback

`scripts/deploy-openwrt.sh` is the only way onto the router. It restarts the bond.

- It arms `gl-mt3000/deploy-rollback.sh` in the router's own cron, rehearses it, and disarms it after the running agent has reported the new fingerprint. Keep that order.
- A second deploy of the same commit to a router nobody changed ends at "nothing to install" and restarts nothing (#170). `scripts/lib/already-installed.sh` compares the live router, and anything that differs or cannot be read installs. A new install path goes in its list; `test_deploying_twice_is_a_no_op.py` fails without it. A new cron line goes in `cron_lines` of the deploy and nowhere else. `--reinstall`, or the `reinstall` box of the deploy workflow, skips the comparison, for example to restart a sick agent.
- On this hardware `setsid`, `nohup &` and long sleeps in the background do not survive, and busybox `date` has no `-d "+N min"`. What works is a cron line for a fixed minute that removes itself. **Read the crontab line back**: a malformed one is accepted without a word and never fires.
- An ssh session cannot restart the link it runs over. Hand the restart to the router's cron.
- `scp` does not work (no SFTP server on the router), and a short write through a pipe is silent. Pipe `tar` and compare a hash.
- `tar` on a Mac adds `._*` files to the archive, and a staging folder is then not empty. Set `COPYFILE_DISABLE=1`, as the scripts do.
- "The new files are on disk" is not "the new agent is running": the fingerprint comes from the files. Ask the running process.
- After a rescue look at `/etc/zippie/state/deploy-rollback.fired`. The crontab line is gone, because the rollback disarms itself, and `/tmp` is empty after a reboot (#5).
- **Never reboot the router gracefully.** A shutdown once hung for 76 minutes and needed a hand on the plug, and no watchdog runs during one. `docs/runbook.md` has the way to do it.
- **The router's log does not outlive a restart.** Why it started again and its last lines stand in `/etc/zippie/state/boots.log` and `before-boot.1` (`gl-mt3000/boot-record.sh`, #944). While no leg carries it saves every minute for ten minutes, so a last sign younger than the last answer to the hub means the router lived on without a connection. Before a restart you cause yourself, run `boot-record.sh asked WHY`, as the runbook does; otherwise it reads like a power cut.
- **A rule that keeps devices off the internet must end without us.** The wait after a start hangs on an nftables set entry that runs out by itself, and the script only renews it (`gl-mt3000/boot-wait.sh`, #948). Renew with flush and add in one step: adding an entry that is there keeps its old end.
- **A placeholder in the router's config fails silently.** A `.invalid` home address reached the router once: at home a leg on the house network hides it, and away nothing can be dialed. The deploy refuses reserved values. Take the value as a parameter; leave the refusal in place.

## The keeper and the previous agent

With `engine_outlives_agent` procd starts `gl-mt3000/agent-keeper.sh`, and that starts the agent (#806). It goes back to the snapshot of the last deploy when an agent does not answer.

- It runs the snapshot where it lies. `deploy-rollback.sh` moves it, and stays the one that restores.
- `stop_service` leaves `keeper.stop` first. Without it the keeper starts another agent as soon as the stop has ended this one, and that one builds the tunnel up again.
- "It answers" is not "it runs well": the agent opens its page before it starts the transport, and the previous agent answers too. Look at how long it has lived, and at `config_path` on the page.
- The agent's command line stays `python3 -m zippie up`: the watchdog, the rollback and the deploy look for it. The config goes in by `ZIPPIE_CONFIG`.

## The engine exists in two languages

The router runs the Go engine (`datapath_impl = "go"` in `gl-mt3000/zippie.toml`); the home end runs `bond-agent/zippie/transport.py`. They speak one wire. So a change to `retransmit.py` or another Python packet module does not move packets on the router; `datapath_engine` in `/api/status` says which engine does.

- A change to frames, scheduling, retransmits or reordering goes into both, and into `bond-agent/tests/fixtures/datapath_wire_vectors.json`, which both test suites read. A flag bit that differed made a Go end refuse every retransmit of a Python end (#387).
- Heading D38 in `DECISIONS.md` still says that routers stay on Python. The note of 2026-12-26 below it is the present state.
- `datapath-go/go.mod` stays at Go 1.21 with no dependencies: the deploy builds it on the machine that runs the script. Anything with a dependency goes into `datapath-go/mobile/`.

## Datapath authentication

`bond-agent/zippie/auth.py` has four rungs, `off`, `observe`, `sign`, `require`, and its header has the exact order for turning it on and for rotating the key. In short:

- The two ends are never more than one rung apart, and home moves first at every step.
- `off` stays the zero value, so that code can land without a change on the wire.
- Lower the tunnel MTU by 12 before the router signs. Otherwise only full packets are lost, which looks like a routing fault.
- A new key goes into `.previous` at home first. Removing `.previous` at the end is the operator's act.

## The router's certificate

`gl-mt3000/muster-refresh.sh` runs every hour.

- The router does not decide when to renew: it asks, and muster answers 409 when it is too early. Its clock can read 1970 after a start, so put no date arithmetic here.
- Use `openssl req -new -key`. `-newkey` overwrites the only key with which the router can prove itself, and then somebody has to go there.
- A 403 means revoked. It is loud, and it deletes nothing.

## Pitfalls

- The vendor firmware's package feed has only an old `python3`. Installing it on a router with the pinned runtime puts a second interpreter over `/usr/bin/python3`. The deploy skips `python3-*` once `/opt/python` is linked; `test_pinned_runtime.py` pins that.
- `openwrt-first-boot.sh base` accepts only stock 24.10. `openwrt-first-boot.sh secrets` runs on stock 24.10 and on the vendor's 21.02-SNAPSHOT.
- dnsmasq advertises the router's own address as resolver with no line in the config. A check that looks only for `dhcp-option=lan,6,` calls a working LAN broken, and `lan-guard.sh` then reverted the config twice (#602). `test_lan_health_resolver.py` holds it.
- `uci get` proves only that a file was written. For the shaper, `tc qdisc show dev pbz0` is the proof.
- The time client's step event reports stratum 16: it clears stratum after setting the clock and before the hotplug script. Skipping every stratum 16 also skips the clock-set. `periodic` is not a sync either: a poll timeout can still carry the old stratum after the clock was stepped. Only `step`, and `stratum` at 1..15, write the stamp (`ntp-stamp.sh`).
- **A vendor firmware upgrade with settings kept.** The travel router keeps only the paths named in `/etc/sysupgrade.conf` and `/lib/upgrade/keep.d/*`: the agent, its keys, `/opt/python` and the boot service vanish, while the crontab survives and calls missing scripts. The deploy installs `travel/gl-mt3000/zippie.keep` as `/lib/upgrade/keep.d/zippie`; a new install path goes in that file (`test_deploy_installs_the_keep_list.py`).
