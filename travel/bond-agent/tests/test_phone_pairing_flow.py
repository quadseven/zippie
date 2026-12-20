"""The contributor screen and the tunnel use the same protected credential."""

from pathlib import Path


APP = Path(__file__).resolve().parents[3] / "companion" / "ZippieCompanionApp"


def test_first_run_shows_the_router_form_before_start_and_uses_one_confirmation():
    screen = (APP / "Design" / "RelayScreen.swift").read_text()
    first_run = screen.split("if showPairing {", 1)[1].split("} else {", 1)[0]
    assert (
        first_run.index("routerConsole") < first_run.index("endpoint") < first_run.index("control")
    )
    assert "Scan router QR code" in screen
    assert 'SecureField("Router write token"' in screen
    assert '"Pair and start"' in screen
    start = screen.split("private func startBackground()", 1)[1].split("private func persist(", 1)[
        0
    ]
    assert start.index("configFromForm()") < start.index("pairing.confirm(")
    assert "ConsoleWriteToken.shared.save(" in start
    assert "await tunnel.startTunnel(" in start
    assert "ConsoleWriteToken.shared.read()" in (APP / "TunnelController.swift").read_text()
    scan = screen.split("private func loadSetup(", 1)[1].split("\n    }", 1)[0]
    assert 'tokenEntry = ""' in scan
    assert "save(" not in scan and "startBackground()" not in scan
