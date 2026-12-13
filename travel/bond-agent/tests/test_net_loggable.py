from zippie import net


def test_loggable_masks_the_value_after_a_secret_flag():
    args = ["nmcli", "connection", "modify", "c", "wifi-sec.psk", "hunter2", "ssid", "x"]
    line = net._loggable(args)
    assert "hunter2" not in line
    assert line == "nmcli connection modify c wifi-sec.psk *** ssid x"


def test_loggable_leaves_plain_commands_unchanged():
    assert net._loggable(["ip", "-j", "route", "show"]) == "ip -j route show"
