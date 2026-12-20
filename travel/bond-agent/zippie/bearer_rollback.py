"""Bearer-token rollback during certificate migration (#344).

A router-local control that re-enables bearer-token acceptance while the
certificate migration is in flight or has hit a field failure. The state is
persisted in the agent's state directory so it survives a restart, and either
expires after a bounded TTL or is reported on /api/status while enabled.

The console handler is the one caller that changes this state, and only after
the operator is already authenticated. This module holds and reports the state;
it never decides whether a request is authenticated.
"""

from __future__ import annotations

import json
import logging
import math
import os
import time
from pathlib import Path

log = logging.getLogger(__name__)

MAX_REASON_LEN = 256  # the reason is persisted; keep it bounded
DEFAULT_TTL_S = 3600.0  # one hour: bounded, not permanent
MAX_TTL_S = 86400.0  # one day: an operator cannot make rollback effectively permanent


class BearerRollback:
    """Persistent rollback state: enabled flag + expiry.

    Stored as JSON in `state_dir/bearer_rollback.json`. Absent or expired means
    disabled. The file is written atomically (staged then replaced) and kept at
    0600 because it sits on a router whose filesystem is readable by anything
    that gets a shell.
    """

    def __init__(self, state_dir: str | Path, clock=time.time) -> None:
        self.path = Path(state_dir) / "bearer_rollback.json"
        self._clock = clock

    # -- reading -----------------------------------------------------------

    def load(self) -> dict[str, object]:
        """Return the persisted state, or a disabled state when the file is
        absent, unreadable, or expired. An expired enabled state is persisted
        back as disabled. If that write fails the error is logged and the
        state is still reported disabled: expiry is computed from the stored
        `expires_at` on every read, so a failed write cannot resurrect it."""
        state = self.state()
        if state["expired"]:
            try:
                self.disable()
            except OSError as exc:
                log.warning("could not persist expired bearer rollback as disabled: %s", exc)
        return {"enabled": state["enabled"], "expires_at": state["expires_at"]}

    def is_enabled(self) -> bool:
        return bool(self.load().get("enabled"))

    def state(self) -> dict[str, object]:
        """The current state as a dict safe to publish on /api/status.

        Includes an `expired` flag so a reader can tell whether an enabled
        rollback has already passed its TTL without the process having been
        restarted to notice. No side effects: the file is read, not written.
        """
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            # First boot has no persisted decision.
            return {"enabled": False, "expires_at": None, "expired": False}
        except (OSError, ValueError, RecursionError) as exc:
            log.warning("cannot read bearer rollback state at %s: %s", self.path, exc)
            return {"enabled": False, "expires_at": None, "expired": False}
        if not isinstance(raw, dict) or raw.get("enabled") is not True:
            return {"enabled": False, "expires_at": None, "expired": False}
        expires_at = raw.get("expires_at")
        if (
            isinstance(expires_at, bool)
            or not isinstance(expires_at, (int, float))
            or not math.isfinite(expires_at)
        ):
            return {"enabled": False, "expires_at": None, "expired": False}
        expired = self._clock() >= expires_at
        return {
            "enabled": not expired,
            "expires_at": expires_at,
            "expired": expired,
        }

    # -- writing -----------------------------------------------------------

    def enable(self, ttl_s: float = DEFAULT_TTL_S, reason: str = "") -> None:
        """Enable rollback for `ttl_s` seconds, persisting the state.

        The TTL is bounded so the rollback cannot be left on forever and
        forgotten. `reason` is free text the operator supplies; it is not
        interpreted, only stored and logged, truncated to MAX_REASON_LEN.
        """
        if isinstance(ttl_s, bool):
            raise ValueError(f"ttl_s must be between 0 and {MAX_TTL_S} seconds")
        ttl = float(ttl_s)
        if not math.isfinite(ttl) or not 0 < ttl <= MAX_TTL_S:
            raise ValueError(f"ttl_s must be between 0 and {MAX_TTL_S} seconds")
        state = {
            "enabled": True,
            "expires_at": self._clock() + ttl,
            "reason": str(reason)[:MAX_REASON_LEN] or "field rollback",
        }
        self._write(state)
        log.info(
            "bearer rollback enabled for %.0f seconds: %s",
            state["expires_at"] - self._clock(),
            state["reason"],
        )

    def disable(self) -> None:
        """Disable rollback and persist the disabled state."""
        self._write({"enabled": False})

    def _write(self, state: dict[str, object]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        staged = self.path.with_name(self.path.name + ".new")
        try:
            with open(staged, "w", encoding="utf-8") as f:
                f.write(json.dumps(state))
            staged.replace(self.path)
        except OSError:
            staged.unlink(missing_ok=True)
            raise
        try:
            os.chmod(self.path, 0o600)
        except OSError as exc:
            log.warning("could not set mode on bearer rollback state: %s", exc)
