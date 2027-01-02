"""The real `zippie-datapath` program for the tests that run it.

Not a test module. CI has the Go toolchain on its runner, so there a missing one
is an error: a skip would leave the Go adapter untested on a green run.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path

import pytest

_MODULE = Path(__file__).resolve().parents[2] / "datapath-go"


def _build(program: str):
    go = shutil.which("go")
    if go is None:
        if os.environ.get("CI"):
            pytest.fail("no Go toolchain on the CI runner")
        pytest.skip("no Go toolchain here")
    with tempfile.TemporaryDirectory(prefix="zd") as out:
        binary = Path(out) / program
        subprocess.run(
            [go, "build", "-o", str(binary), f"./cmd/{program}"],
            cwd=_MODULE,
            check=True,
            env={**os.environ, "CGO_ENABLED": "0"},
        )
        yield binary


@pytest.fixture(scope="session")
def go_binary():
    yield from _build("zippie-datapath")


@pytest.fixture(scope="session")
def judge_binary():
    yield from _build("zippie-judge")


@pytest.fixture()
def socket_path():
    # A unix socket path is limited to about 100 bytes, and tmp_path can be longer.
    with tempfile.TemporaryDirectory(prefix="zs") as directory:
        yield Path(directory) / "datapath.sock"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
