"""Per-device discovery secrets and the stable client ids they belong to.

WHY THIS EXISTS. The discovery roster (GET /api/discovery/roster) is what a
companion checks a nearby device's Bonjour/NSD proof against. It used to hand
out one key for every entry, derived from the console bearer token, and number
the entries by their position in the list of announced legs. Two faults
followed from that (#470):

  - ONE KEY FOR EVERY DEVICE. A proof is only as specific as the key that
    signed it, so any device holding a roster could prove itself as any other,
    and a key that leaked from one phone proved as all of them.
  - IDS THAT MOVE. A client id that is a list position names a different
    phone every time a leg is added or removed, so "client 2 proved itself"
    meant nothing a moment later.

WHAT THIS DOES INSTEAD. Every device that completes pairing is issued its own
random 32-byte secret and a client id. The roster carries, for each device,
PeerDiscoveryKey(secret): HMAC-SHA256(secret, "zippie/peer-proof/v1"), the
same one-way derivation the Go core uses (travel/datapath-go/zippie/
discovery.go). The secret itself goes back exactly once, to the phone that
paired, in the shape the Go core's PeerTXT takes (`client_id`, `key_hex`). The
roster never carries a secret, so holding the roster verifies proofs and signs
none.

CLIENT IDS ARE STORED, NEVER COMPUTED. Each id is allocated from a counter kept
in the same file and is never reused, even after a device is forgotten. Zero is
never issued: the Go core refuses a credential with client id 0, because it
cannot be told apart from a field nobody set.

RE-PAIRING KEEPS THE ID AND REPLACES THE SECRET. A device pairing again under a
name it already holds keeps its client id and gets a new secret. The old secret
stops verifying at once, which is the point: pairing again is how a lost or
leaked phone is rotated out. Pairing needs the operator to type the code shown
on the phone, so only an operator can make that swap.

PERSISTED, unlike pending pairings and announced legs. A phone keeps its secret
across a router reboot, so the router has to as well; otherwise every reboot
would orphan every proof. The file is written only when a device pairs, so it
costs the router's flash nothing in normal running. It is 0600, like the
console token, because the secrets in it are what proofs are made from.

A FILE THAT CANNOT BE READ IS NOT TREATED AS EMPTY. Treating it as empty would
let the next pairing overwrite it and silently drop every other device's
secret. Instead the store refuses to issue, the roster is empty (a verifier
then trusts nobody, the safe direction), and the agent keeps running.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
from pathlib import Path
from typing import Any, Callable

from zippie.store import _atomic_write

log = logging.getLogger(__name__)

FILENAME = "device_keys.json"
FORMAT_VERSION = 1

# Must equal peerDomain in travel/datapath-go/zippie/discovery.go. Changing it
# invalidates every proof every paired device can make.
PEER_DOMAIN = b"zippie/peer-proof/v1"

SECRET_BYTES = 32

# The Go core carries client ids as uint32.
MAX_CLIENT_ID = 2**32 - 1


class DeviceKeyStoreError(Exception):
    """The store's file exists but cannot be trusted, so nothing is issued."""


def peer_discovery_key(secret: bytes) -> bytes:
    """The Go core's PeerDiscoveryKey: HMAC-SHA256(secret, PEER_DOMAIN)."""
    return hmac.new(secret, PEER_DOMAIN, hashlib.sha256).digest()


class DeviceKeys:
    """Paired devices, each with its own secret and a client id that stays."""

    def __init__(
        self,
        state_dir: str | os.PathLike[str],
        *,
        secret_fn: Callable[[int], bytes] = secrets.token_bytes,
    ) -> None:
        self.path = Path(state_dir) / FILENAME
        self._secret_fn = secret_fn
        self._lock = threading.Lock()

    def issue(self, name: str) -> dict[str, Any]:
        """Give `name` a fresh secret and return its credential.

        The result is the client_id/key_hex JSON the Go core's PeerTXT takes.
        It holds the secret, so it goes to the paired phone and nowhere else.
        """
        if not name:
            raise ValueError("a device needs a name to be issued a key")
        with self._lock:
            doc = self._load_locked()
            devices = doc["devices"]
            entry = devices.get(name)
            if entry is None:
                client_id = doc["next_client_id"]
                if client_id > MAX_CLIENT_ID:
                    raise DeviceKeyStoreError("no client ids left to issue")
                doc["next_client_id"] = client_id + 1
            else:
                client_id = entry["client_id"]
            secret = self._secret_fn(SECRET_BYTES)
            if len(secret) != SECRET_BYTES:
                raise DeviceKeyStoreError("secret source returned the wrong length")
            devices[name] = {"client_id": client_id, "secret_hex": secret.hex()}
            self._save_locked(doc)
        return {"client_id": client_id, "key_hex": secret.hex()}

    def roster(self) -> list[dict[str, Any]]:
        """Every paired device's DISCOVERY key, by client id. Never a secret.

        Empty when the file cannot be trusted, so a verifier trusts nobody
        rather than somebody it should not.
        """
        with self._lock:
            try:
                doc = self._load_locked()
            except DeviceKeyStoreError as exc:
                log.error("discovery roster is empty: %s", exc)
                return []
        entries = [
            {
                "client_id": entry["client_id"],
                "key_hex": peer_discovery_key(bytes.fromhex(entry["secret_hex"])).hex(),
            }
            for entry in doc["devices"].values()
        ]
        return sorted(entries, key=lambda e: e["client_id"])

    def _load_locked(self) -> dict[str, Any]:
        try:
            raw = self.path.read_text()
        except FileNotFoundError:
            return {"version": FORMAT_VERSION, "next_client_id": 1, "devices": {}}
        except OSError as exc:
            raise DeviceKeyStoreError(f"{self.path} cannot be read: {exc}") from exc
        try:
            doc = json.loads(raw)
        except ValueError as exc:
            raise DeviceKeyStoreError(f"{self.path} is not valid JSON: {exc}") from exc
        return _checked(doc, self.path)

    def _save_locked(self, doc: dict[str, Any]) -> None:
        # mkstemp inside _atomic_write already creates the file 0600; the chmod
        # says so out loud and covers a file an operator copied in by hand.
        _atomic_write(self.path, json.dumps(doc, indent=2, sort_keys=True) + "\n")
        self.path.chmod(0o600)


def _checked(doc: Any, path: Path) -> dict[str, Any]:
    """The document if every field is the shape issue() writes, else raise."""

    def bad(why: str) -> DeviceKeyStoreError:
        return DeviceKeyStoreError(f"{path} is not a device key store: {why}")

    if not isinstance(doc, dict) or doc.get("version") != FORMAT_VERSION:
        raise bad("unknown version")
    next_id = doc.get("next_client_id")
    devices = doc.get("devices")
    if not _is_client_id(next_id) or not isinstance(devices, dict):
        raise bad("missing next_client_id or devices")
    seen: set[int] = set()
    for name, entry in devices.items():
        if not isinstance(entry, dict):
            raise bad(f"entry {name!r} is not an object")
        client_id = entry.get("client_id")
        if not _is_client_id(client_id) or client_id >= next_id or client_id in seen:
            raise bad(f"entry {name!r} has a client id that was never issued once")
        seen.add(client_id)
        secret_hex = entry.get("secret_hex")
        try:
            secret = bytes.fromhex(secret_hex) if isinstance(secret_hex, str) else b""
        except ValueError:
            secret = b""
        if len(secret) != SECRET_BYTES:
            raise bad(f"entry {name!r} has no usable secret")
    return doc


def _is_client_id(value: Any) -> bool:
    # bool is an int in Python; true is not a client id.
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1
