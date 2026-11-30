"""Link reconciliation: the control loop's link table, pushed into the transport (#375).

ONE CONCEPT, ONE MODULE. The link table - which pid each leg holds, which links
are in the transport, their weights and health - used to be BondAgent fields
any method could touch. They live here now, and the agent holds one reconciler
and calls it once per tick.

THE RULES, in sync order:

- PIDS COME FROM THE NAME, NOT THE SEAT (#163). A leg keeps its pid for life;
  ids are recycled only when the holder is gone, and never while a live leg
  still holds one.
- USABLE AND CARRYING ARE DIFFERENT QUESTIONS. `usable` means "may be a
  transport link at all" - false for a leg with no interface or one the tier
  gate excluded, and those leave the transport entirely. `carrying` means "may
  payload go down it" - a shed leg stays a link (health false) so it keeps
  keepalives and can measure its way back, but takes no traffic.
- A REMOVED LINK GETS NO KEEPALIVES, so it stops being probed. Dropping it
  from the transport is the only way to shed it completely.
- HEALTH STOPS TRAFFIC, NOT WEIGHT. The scheduler's healthy_paths is what
  send_payload picks from, so an unhealthy link takes no sprayed copy and no
  duplicate. Weight 0 with health true still takes a share - that is how the
  join gate holds a flapping leg.

THE SEAM. Host effects go through `LinkHost`: the transport's link operations.
`NetLinkHost` is the real adapter and looks the transport up at call time, so a
test that replaces the transport after construction still governs it.
`MemoryLinkHost` is the in-memory adapter, for driving the rules with no
transport at all.

The reconciler returns a `LinkChange` naming what the pass did, so the tick can
pass explicit results between steps.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from zippie.datapath_port import LinkEndpoint
from zippie.models import PathRuntime, PathState

log = logging.getLogger("zippie.agent")


@dataclass(frozen=True)
class LinkChange:
    """What one sync pass did to the transport's link table, by pid."""

    added: tuple[int, ...] = ()
    removed: tuple[int, ...] = ()
    #: pids whose weight or health changed this pass.
    updated: tuple[int, ...] = ()


class LinkHost(Protocol):
    """The host effects link reconciliation needs: the transport's link ops.

    Nothing here reads agent state beyond what the caller passes in.
    """

    def add_link(self, ep: LinkEndpoint) -> None: ...

    def remove_link(self, pid: int) -> None: ...

    def forget_link(self, pid: int) -> None: ...

    def set_link_weight(self, pid: int, weight: int) -> None: ...

    def set_link_health(self, pid: int, healthy: bool) -> None: ...


class NetLinkHost:
    """The real adapter: the transport's link operations, looked up at call time.

    The transport is fetched through a getter so a test that replaces it after
    construction still governs the host.
    """

    def __init__(self, transport_getter: Callable[[], Any]) -> None:
        self._transport_getter = transport_getter

    def _transport(self) -> Any | None:
        return self._transport_getter()

    def add_link(self, ep: LinkEndpoint) -> None:
        t = self._transport()
        if t is not None:
            t.add_link(ep)

    def remove_link(self, pid: int) -> None:
        t = self._transport()
        if t is not None:
            t.remove_link(pid)

    def forget_link(self, pid: int) -> None:
        t = self._transport()
        if t is not None:
            t.forget_link(pid)

    def set_link_weight(self, pid: int, weight: int) -> None:
        t = self._transport()
        if t is not None:
            t.set_link_weight(pid, weight)

    def set_link_health(self, pid: int, healthy: bool) -> None:
        t = self._transport()
        if t is not None:
            t.set_link_health(pid, healthy)


class MemoryLinkHost:
    """The in-memory adapter: a simulated transport and link table.

    Read and written on every call, so a test that changes fields between
    passes is a link coming or going.
    """

    def __init__(self) -> None:
        self.links: dict[int, LinkEndpoint] = {}
        self.weights: dict[int, int] = {}
        self.health: dict[int, bool] = {}
        self.removed: list[int] = []
        self.forgotten: list[int] = []
        self.trace: list[tuple] = []

    def add_link(self, ep: LinkEndpoint) -> None:
        self.links[ep.path_id] = ep
        self.weights[ep.path_id] = ep.weight
        self.trace.append(("add", ep.path_id, ep.name, ep.remote, ep.weight))

    def remove_link(self, pid: int) -> None:
        self.links.pop(pid, None)
        self.weights.pop(pid, None)
        self.health.pop(pid, None)
        self.removed.append(pid)
        self.trace.append(("remove", pid))

    def forget_link(self, pid: int) -> None:
        self.forgotten.append(pid)
        self.trace.append(("forget", pid))

    def set_link_weight(self, pid: int, weight: int) -> None:
        self.weights[pid] = weight
        self.trace.append(("weight", pid, weight))

    def set_link_health(self, pid: int, healthy: bool) -> None:
        self.health[pid] = healthy
        self.trace.append(("health", pid, healthy))


class LinkReconciler:
    """Owns the link table and the per-tick sync into the transport.

    State:

    - _transport_ids: leg name -> pid, stable for the leg's life.
    - _pid_owner: pid -> the leg name that last held it, for recycling.
    - _transport_links: pids currently in the transport.
    - _link_remotes: pid -> where the link is dialling.
    """

    def __init__(self, host: LinkHost) -> None:
        self.host = host
        self._transport_ids: dict[str, int] = {}
        self._pid_owner: dict[int, str] = {}
        self._transport_links: set[int] = set()
        self._link_remotes: dict[int, tuple[str, int]] = {}

    # ------------------------------------------------------------ pid --

    def _allocate_transport_pid(self, name: str) -> int:
        """The transport id for this leg, stable for as long as the leg exists.

        IDS COME FROM THE NAME, NOT FROM LIST POSITION (#163).
        """
        from zippie.datapath import MAX_PATH_ID

        existing = self._transport_ids.get(name)
        if existing is not None:
            return existing

        taken = set(self._transport_ids.values())
        pid = next(i for i in range(MAX_PATH_ID + 2) if i not in taken)
        if pid > MAX_PATH_ID:
            raise RuntimeError(
                f"no free transport id for {name}: all {MAX_PATH_ID + 1} are held by live legs"
            )

        previous = self._pid_owner.get(pid)
        if previous is not None and previous != name:
            try:
                self.host.forget_link(pid)
            except Exception as exc:  # noqa: BLE001
                log.debug("forget_link %s: %s", pid, exc)
            log.info("transport id %d: %s -> %s (recycled)", pid, previous, name)
        self._pid_owner[pid] = name
        self._transport_ids[name] = pid
        return pid

    def drop_path(self, name: str) -> None:
        """Remove one path from the transport by name, if it is there."""
        pid = self._transport_ids.pop(name, None)
        if pid is None:
            return
        if pid in self._transport_links:
            try:
                self.host.remove_link(pid)
            except Exception as exc:  # noqa: BLE001
                log.debug("remove_link %s: %s", name, exc)
            self._transport_links.discard(pid)
        self._link_remotes.pop(pid, None)

    def pid_for(self, name: str) -> int | None:
        """The transport pid for a leg name, or None when it has none."""
        return self._transport_ids.get(name)

    def is_linked(self, pid: int) -> bool:
        """Whether a pid is currently a transport link."""
        return pid in self._transport_links

    # ------------------------------------------------------------ sync --

    def sync(
        self,
        paths: list[PathRuntime],
        *,
        gated_names: set[str],
        carrying_names: set[str],
        home: str,
        remote_for: Callable[[PathRuntime], tuple[str, int]],
    ) -> LinkChange:
        """Push this pass's link view into the transport.

        Returns a LinkChange naming what changed, so the tick can pass the
        result forward to the next step.
        """
        added: list[int] = []
        removed: list[int] = []
        updated: list[int] = []

        for path in paths:
            pid = self._allocate_transport_pid(path.name)
            remote = remote_for(path)
            usable = path.name in gated_names and path.interface is not None
            carrying = path.name in carrying_names

            if usable and pid in self._transport_links and self._link_remotes.get(pid) != remote:
                log.info("link %s: home moved to %s, rebuilding", path.name, remote[0])
                self._drop_link(pid)
                removed.append(pid)

            if not usable:
                if pid in self._transport_links:
                    self._drop_link(pid)
                    removed.append(pid)
                continue

            if pid not in self._transport_links:
                self.host.add_link(
                    LinkEndpoint(
                        path_id=pid,
                        name=path.name,
                        device=path.interface,
                        remote=remote,
                        weight=path.effective_weight if carrying else 0,
                        max_kbps=path.config.max_kbps,
                    )
                )
                self._transport_links.add(pid)
                self._link_remotes[pid] = remote
                added.append(pid)

            self.host.set_link_weight(pid, path.effective_weight if carrying else 0)
            self.host.set_link_health(pid, carrying and path.state is not PathState.DOWN)
            updated.append(pid)

        return LinkChange(added=tuple(added), removed=tuple(removed), updated=tuple(updated))

    def _drop_link(self, pid: int) -> None:
        """Remove one link and forget everything remembered about it."""
        log.info("link down: pid %d removed from the transport", pid)
        self.host.remove_link(pid)
        self._transport_links.discard(pid)
        self._link_remotes.pop(pid, None)
