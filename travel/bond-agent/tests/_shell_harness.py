"""Shared carrying-predicate harness helpers for router shell-guard tests.

Tests that exercise shell-guard counter, streak, budget, or re-arm state
machines can use a pure-shell carrying shim instead of sourcing the real
``travel/gl-mt3000/carrying.sh`` (which forks ``curl`` and ``python3`` on every
check). Tests that cover the carrying predicate itself (dead console,
``in_bond: true`` with ``effective_weight: 0``, missing library, or end-to-end
revert/teardown) must pass ``use_real=True`` so the real ``carrying.sh`` is
sourced unchanged.
"""

from __future__ import annotations

import shlex
from pathlib import Path

REAL_CARRYING_LIB = Path(__file__).resolve().parents[2] / "gl-mt3000" / "carrying.sh"


def write_carrying_shim(
    dest: Path,
    *,
    state_file: Path | None = None,
    absent_files: tuple[Path, ...] = (),
) -> Path:
    """Write a pure-shell ``any_leg_carrying()`` shim to ``dest``.

    Uses only POSIX ``sh`` builtins (``read`` and ``[``) so loop tests avoid
    forking ``curl`` and ``python3`` on every guard invocation.
    """
    if state_file is None and not absent_files:
        raise ValueError("specify state_file and/or absent_files")

    checks: list[str] = []
    if state_file is not None:
        quoted = shlex.quote(str(state_file))
        checks.append(
            f'    _state=""\n'
            f"    if [ -r {quoted} ]; then\n"
            f"        read -r _state < {quoted} || true\n"
            f"    fi\n"
            f'    [ "$_state" = "yes" ] || return 1'
        )
    for path in absent_files:
        checks.append(f"    [ ! -f {shlex.quote(str(path))} ] || return 1")

    body = "#!/bin/sh\nany_leg_carrying() {\n" + "\n".join(checks) + "\n    return 0\n}\n"
    dest.write_text(body, encoding="ascii")
    dest.chmod(0o755)
    return dest


def resolve_carrying_lib(
    dest: Path,
    *,
    use_real: bool = False,
    state_file: Path | None = None,
    absent_files: tuple[Path, ...] = (),
) -> Path:
    """Return the real ``carrying.sh`` or a generated pure-shell shim."""
    if use_real:
        return REAL_CARRYING_LIB
    return write_carrying_shim(dest, state_file=state_file, absent_files=absent_files)
