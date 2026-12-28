#!/usr/bin/env python3
"""Watch the home end after the shared install, from a seat that can read the cluster.

  home-watch.py before [--probe COMMAND]
                                    keeps the live revision, the way back. Refuses when
                                    the node has less than two free cores, when the
                                    priority class is missing, or when the probe fails.
  home-watch.py watch               waits for the new pod and judges it for ten minutes
  home-watch.py watch --undo        the same, and goes back by itself when it is bad.
                                    ONLY WITH THE OPERATOR'S WORD for the undo.
  ... watch [--undo] --probe COMMAND
                                    also asks from the router's side, every five seconds.
                                    COMMAND ends with 0 when a packet went through the
                                    bond and back, as a ping from the router does.
  home-watch.py waits [HOURS]       how long home waited for a processor core

With a probe it goes back when no probe has passed for 45 seconds, at any time in the
ten minutes. An install costs about 16 seconds. A probe that cannot reach the router
counts as failed, so watch from a place with reception.

It also goes back when the new pod
  is not ready two minutes after it was made, or has restarted, or
  says twice that its packet process exited, or
  has written no count of packets for two and a half minutes, or
  has counted no new packet from the router for two minutes.
The road itself is judged by the router's own watch, not here.
"""

import ast
import datetime as dt
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import time

# The bench names its own cluster here.
KUBECTL = shlex.split(os.environ.get("HOME_WATCH_KUBECTL", "kubectl -n zippie"))
KEPT = pathlib.Path(__file__).with_name("home-revision.json")
LABEL = "app=zippie-home"
REVISION = "deployment.kubernetes.io/revision"
CLASS = "zippie-home"
SILENT_S = 45
# A small test cluster has fewer.
FREE_CORES = float(os.environ.get("HOME_WATCH_FREE_CORES", "2"))


def read(*args: str) -> str:
    done = subprocess.run([*KUBECTL, *args], capture_output=True, text=True, timeout=60)
    if done.returncode != 0:
        raise RuntimeError(done.stderr.strip())
    return done.stdout


def live() -> tuple[int, str]:
    """The revision that has a pod, and the name of its set, which an undo brings back."""
    sets = json.loads(read("get", "rs", "-l", LABEL, "-o", "json"))["items"]
    used = [s["metadata"] for s in sets if s["spec"]["replicas"]]
    if len(used) != 1:
        raise RuntimeError(
            f"{len(used)} revisions have a pod; try again when one is left"
        )
    return int(used[0]["annotations"][REVISION]), used[0]["name"]


def cores(text: str) -> float:
    return float(text[:-1]) / 1000 if text.endswith("m") else float(text)


def free_cores(node: str) -> float:
    """What the scheduler has left to give there."""
    room = cores(
        json.loads(read("get", "node", node, "-o", "json"))["status"]["allocatable"][
            "cpu"
        ]
    )
    where = f"spec.nodeName={node}"
    for pod in json.loads(
        read("get", "pods", "-A", "--field-selector", where, "-o", "json")
    )["items"]:
        if pod["status"]["phase"] in ("Succeeded", "Failed"):
            continue
        room -= sum(
            cores(c.get("resources", {}).get("requests", {}).get("cpu", "0"))
            for c in pod["spec"]["containers"]
        )
    return room


def carries(probe: str) -> bool:
    try:
        done = subprocess.run(shlex.split(probe), capture_output=True, timeout=10)
    except subprocess.TimeoutExpired:
        return False
    return done.returncode == 0


def refusal(node: str, probe: str | None) -> str | None:
    """Why an install now would be a risk, or None."""
    free = free_cores(node)
    print(f"{free:.1f} cores are free on the node of home")
    if free < FREE_CORES:
        return f"less than {FREE_CORES:g} cores are free: wait until some builds have ended"
    try:
        read("get", "priorityclass", CLASS)
    except RuntimeError as error:
        return f"the priority class {CLASS} cannot be read, and without it the new pod is refused: {error}"
    if probe and not carries(probe):
        return "the probe fails before the install, so it cannot judge one"
    return None


def age(stamp: str, now: float) -> float:
    return now - dt.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def verdict(pod: dict, log: str, now: float) -> str | None:
    """Why the new pod is bad, or None."""
    old = age(pod["metadata"]["creationTimestamp"], now)
    states = pod["status"].get("containerStatuses", [])
    if old > 120 and not (states and all(s["ready"] for s in states)):
        return "not ready after two minutes"
    if any(s["restartCount"] for s in states):
        return "it restarted"
    if log.count("[transport] exited") >= 2:
        return "its packet process exited twice"
    counts = [
        (
            dt.datetime.fromisoformat(m[1]).replace(tzinfo=dt.timezone.utc).timestamp(),
            int(m[2]),
        )
        for m in re.finditer(
            r"(?m)^(\S+ [\d:]{8})\S* INFO \S+ stats .*?'received': (\d+)", log
        )
    ]
    if old > 150 and (not counts or now - counts[-1][0] > 150):
        return "no count of packets for two and a half minutes"
    if len(counts) >= 3 and counts[-1][1] == counts[-3][1]:
        return "no new packet from the router for two minutes"
    return None


def go_back(why: str, undo: bool) -> int:
    kept = json.loads(KEPT.read_text())
    revision = kept["revision"]
    command = [
        *KUBECTL,
        "rollout",
        "undo",
        "deployment/zippie-home",
        f"--to-revision={revision}",
    ]
    print(f"BAD: {why}")
    if not undo:
        print("GO BACK, with the operator's word:", " ".join(command))
        return 1
    print("GOING BACK:", " ".join(command), flush=True)
    began = time.time()
    asked = False
    while time.time() - began < 300:
        try:
            if not asked:
                print(read(*command[len(KUBECTL) :]).strip(), flush=True)
                asked = True
            pods = json.loads(read("get", "pods", "-l", LABEL, "-o", "json"))["items"]
            if live()[1] == kept["set"] and len(pods) == 1:
                states = pods[0]["status"].get("containerStatuses", [])
                if states and all(s["ready"] for s in states):
                    print(
                        f"WENT BACK: the old version is ready after {time.time() - began:.0f} s"
                    )
                    print(
                        "Mend or revert it on main before anybody starts the home workflow again."
                    )
                    return 1
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            print("the cluster did not answer, asking again:", error, flush=True)
        time.sleep(2)
    print("NOT BACK AFTER FIVE MINUTES. Look at once. By hand:", " ".join(command))
    return 3


def watch(undo: bool, probe: str | None = None) -> int:
    before = json.loads(KEPT.read_text())
    waited = time.time()
    passed = 0.0
    while True:
        try:
            if probe and carries(probe):
                passed = time.time()
            done = look(before, waited, undo, passed if probe else None)
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            # A read that fails says nothing about home, and must not end the watch.
            print("the cluster did not answer, asking again:", error, flush=True)
            done = None
        if done is not None:
            return done
        time.sleep(5)


def look(
    before: dict, waited: float, undo: bool, passed: float | None = None
) -> int | None:
    """One look at the new pod: an exit code, or None to look again."""
    now = time.time()
    pods = json.loads(read("get", "pods", "-l", LABEL, "-o", "json"))["items"]
    new = [p for p in pods if p["metadata"]["uid"] != before["pod"]]
    if not new:
        if now - waited > 1800:
            print("no new pod in 30 minutes, nothing to judge")
            return 2
        return None
    pod = max(new, key=lambda p: p["metadata"]["creationTimestamp"])
    if passed is not None:
        silent = min(now - passed, age(pod["metadata"]["creationTimestamp"], now))
        if silent > SILENT_S:
            return go_back(f"no packet went through the bond for {silent:.0f} s", undo)
    started = any(
        s.get("state", {}).get("running")
        for s in pod["status"].get("containerStatuses", [])
    )
    why = verdict(pod, read("logs", pod["metadata"]["name"]) if started else "", now)
    if why:
        return go_back(f"{pod['metadata']['name']}: {why}", undo)
    if age(pod["metadata"]["creationTimestamp"], now) > 600:
        print("GOOD for ten minutes. Revision", live()[0])
        return 0
    return None


def waits(hours: float) -> int:
    name = read("get", "pods", "-l", LABEL, "-o", "name").split()[0]
    log = read("logs", name, f"--since={int(hours * 60)}m")
    loads = [ast.literal_eval(m) for m in re.findall(r"(?m) load (\{.*\})$", log)]
    print(f"{name}: {len(loads)} minutes")
    for key in (
        "most_waited_for_core_ms",
        "most_waiting_wireguard_bytes",
        "busiest_second_cores",
    ):
        values = sorted(load[key] for load in loads if load.get(key) is not None)
        if values:
            at = [
                values[min(len(values) - 1, int(len(values) * q))]
                for q in (0.5, 0.9, 1)
            ]
            print(f"  {key}: middle {at[0]}, one in ten over {at[1]}, most {at[2]}")
    return 0


def main(argv: list[str]) -> int:
    probe = None
    if "--probe" in argv:
        at = argv.index("--probe")
        if at + 1 == len(argv):
            print("--probe needs a command")
            return 2
        probe = argv[at + 1]
        argv = argv[:at] + argv[at + 2 :]
    if argv == ["before"]:
        pods = json.loads(read("get", "pods", "-l", LABEL, "-o", "json"))["items"]
        if len(pods) != 1:
            print(f"{len(pods)} pods are there; try again when one is left")
            return 1
        why = refusal(pods[0]["spec"]["nodeName"], probe)
        if why:
            print("DO NOT INSTALL NOW:", why)
            return 1
        revision, name = live()
        kept = {"revision": revision, "set": name, "pod": pods[0]["metadata"]["uid"]}
        KEPT.write_text(json.dumps(kept))
        print("way back:", kept["revision"])
        return 0
    if argv and argv[0] == "watch" and argv[1:] in ([], ["--undo"]):
        return watch(argv[1:] == ["--undo"], probe)
    if argv and argv[0] == "waits":
        return waits(float(argv[1]) if len(argv) > 1 else 6)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
