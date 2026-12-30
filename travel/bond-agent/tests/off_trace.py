"""What an agent without `engine_outlives_agent` does to the machine, as a list.

Run as a program with a package on PYTHONPATH, so that two versions can be put side by
side. Python's own audit events name every program started, every signal, every file
written, moved or removed and every connection, whoever in the package asks for it.
"""

import json
import os
import re
import sys
import threading
import time
from pathlib import Path

WATCHED = {"subprocess.Popen", "os.kill", "os.remove", "os.rename", "os.mkdir", "os.truncate"}


def main(folder: Path, binary: str, port: int, impl: str) -> None:
    tools = folder / "bin"
    tools.mkdir()
    for name in ("ip", "iptables", "nft", "wg", "iwinfo", "ubus", "uci", "tc", "ping"):
        (tools / name).write_text("#!/bin/sh\nexit 0\n")
        (tools / name).chmod(0o755)
    os.environ["PATH"] = f"{tools}:{os.environ['PATH']}"

    from zippie import go_datapath
    from zippie.agent import BondAgent
    from zippie.config import parse_config
    from zippie.models import PathState

    seen: list[str] = []
    main_thread = threading.get_ident()

    def note(event, args):
        if event == "open" and isinstance(args[2], int) and args[2] & (os.O_WRONLY | os.O_RDWR):
            what = args[0]
        elif event == "socket.connect":
            what = args[1]
        elif event in WATCHED:
            what = args[1] if event == "subprocess.Popen" else args[0]
        else:
            return
        words = " ".join(map(str, what)) if isinstance(what, (list, tuple)) else str(what)
        words = words.replace(str(folder), "DIR").replace(str(port), "PORT")
        words = re.sub(r"^(DIR/\.[\w-]+\.)\w{8}$", r"\1X", words.replace(binary, "ENGINE"))
        who = "main" if threading.get_ident() == main_thread else "thread"
        # Not a number that differs from run to run, and a thing asked again counts once.
        line = f"{who} {event} {re.sub(r'(?<![0-9.])[0-9]{4,}(?![0-9.])', 'N', words)}"
        if line not in seen:
            seen.append(line)

    real = go_datapath.GoEngine
    go_datapath.GoEngine = lambda **said: real(**{**said, "binary": Path(binary)})
    agent = BondAgent(
        parse_config(
            {
                "agent": {"state_dir": str(folder), "run_dir": str(folder)},
                "home": {
                    "endpoint": "192.0.2.1",
                    "server_public_key": "k",
                },
                "policy": {"datapath": "packet", "datapath_impl": impl, "transport_port": port},
                "paths": [{"name": "eth", "interface": "lo"}],
            }
        )
    )
    agent._packet_prover = lambda *a: None
    agent._start_relay_waker = lambda: None
    sys.addaudithook(note)
    agent.start_transport()
    until = time.monotonic() + 5
    while impl == "go" and not agent._transport._up and time.monotonic() < until:
        time.sleep(0.02)
    leg = agent.paths[0]
    leg.interface, leg.state, leg.loss_pct, leg.rtt_ms = "lo", PathState.UP, 0.0, 20.0
    leg.weight = leg.effective_weight = 100
    for turn in range(3):
        agent._packet_datapath_delivering = lambda turn=turn: turn > 0
        agent.sync_transport()
        agent.apply_policy()
    agent._record_bulk_ping(True)
    engine = agent._transport.engine
    agent.stop_transport()
    time.sleep(0.3)
    left = sorted(p.name for p in folder.iterdir() if p.name != "bin")
    print(
        json.dumps(
            {
                "engine": engine,
                "main": [s for s in seen if s.startswith("main")],
                "thread": sorted(s for s in seen if s.startswith("thread")),
                "left": left,
            }
        )
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]), sys.argv[4])
