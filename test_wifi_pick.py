"""Run complete CLI flows with a simulated Wi-Fi adapter. No network I/O."""
import io
import subprocess
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import wifi_pick as wp

A, B, C, D, GUEST = [f"00:11:22:33:44:0{i}" for i in range(1, 6)]


class WiFiTests(unittest.TestCase):
    def setUp(self):
        self.active = A
        self.profile = "my-profile"
        self.pin = ""
        self.pin_changes = []
        self.joins = []
        self.downloads = []
        self.pings = []
        self.failed_aps = set()
        self.ignore = set()
        self.transfer = {A: (0, "200 5000000 4"), B: (0, "200 5000000 1"),
                         C: (28, "200 100000 8"), D: (28, "000 0 8")}
        self.on_download = lambda: None
        self.on_ping = lambda: None
        self.out = io.StringIO()
        self.enterContext(redirect_stdout(self.out))
        self.enterContext(patch.object(wp, "run", self.fake_run))
        self.enterContext(patch.object(wp.shutil, "which", return_value=True))
        self.enterContext(patch.object(wp.time, "sleep"))

    def fake_run(self, *cmd, timeout=None):
        code = 0
        if cmd[0] == "nmcli":
            self.assertEqual(cmd[1:4], ("-t", "-e", "no"))
            args = cmd[4:]
            if args == ("-f", "DEVICE,TYPE,STATE", "device", "status"):
                out = "eth0:ethernet:connected\nwlan0:wifi:connected"
            elif args[0] == "-f" and args[2:5] == ("device", "wifi", "list"):
                out = "\n".join([f" :{GUEST}:36:5180 MHz:99:Guest",
                                 f" :{D}:157:5785 MHz:98:Wi:Fi",
                                 f" :{B}:60:5300 MHz:72:Wi:Fi",
                                 f" :{C}:52:5260 MHz:67:Wi:Fi",
                                 f"*:{A}:157:5785 MHz:48:Wi:Fi"])
            elif args[:2] == ("-g", "GENERAL.CON-UUID"):
                out = self.profile
            elif args[:2] == ("-g", "IP4.GATEWAY"):
                out = "192.0.2.1"
            elif args[:2] == ("-g", "802-11-wireless.bssid"):
                out = self.pin
            elif args[:-1] == ("connection", "modify", "--temporary", "uuid",
                                "my-profile", "802-11-wireless.bssid"):
                self.pin = args[-1]
                self.pin_changes.append(self.pin)
                out = ""
            elif args[:-1] == ("-w", "17", "connection", "up", "uuid", "my-profile",
                                "ifname", "wlan0", "ap"):
                ap = args[-1]
                self.joins.append(ap)
                if ap in self.failed_aps:
                    code = 10
                elif ap not in self.ignore or self.pin == ap:
                    self.active = ap
                out = ""
            else:
                self.fail_command(cmd)
        elif cmd == ("iw", "dev", "wlan0", "link"):
            out = f"Connected to {self.active.lower()} (on wlan0)"
        elif cmd[0] == "ping":
            self.assertEqual(cmd[-1], "192.0.2.1")
            self.pings.append(self.active)
            self.on_ping()
            out = "6 received, 0% packet loss\nrtt min/avg/max/mdev = 1.50/3.70/6.20/1.01 ms"
        elif cmd[0] == "curl":
            self.assertIn("if!wlan0", cmd)
            self.assertIn("--noproxy", cmd)
            self.downloads.append(self.active)
            code, out = self.transfer[self.active]
            self.on_download()
        else:
            self.fail_command(cmd)
        return subprocess.CompletedProcess(cmd, code, out + "\n", "join failed" if code else "")

    @staticmethod
    def fail_command(cmd):
        raise AssertionError(f"Unexpected command {cmd}")

    def cli(self, *args, answers=()):
        with patch.object(wp.sys, "argv", ["wifi-pick", *args]), \
             patch.object(wp.sys.stdin, "isatty", return_value=True), \
             patch("builtins.input", side_effect=answers):
            wp.main()
        return self.out.getvalue()

    def test_scan_current_first_different_channels_and_same_ssid(self):
        out = self.cli("list")
        self.assertIn("Wi:Fi", out)
        self.assertNotIn(GUEST, out)
        self.assertEqual(sorted((A, B, C, D), key=out.index), [A, B, C, D])
        self.assertFalse(self.joins or self.downloads)

    def test_current_only(self):
        out = self.cli(answers=["c"])
        self.assertIn("10.00", out)
        self.assertIn("3.7", out)
        self.assertEqual(self.downloads, [A])
        self.assertFalse(self.joins)

    def test_best_returns_to_fastest(self):
        out = self.cli("best")
        self.assertEqual(self.downloads, [A, B, C, D])
        self.assertEqual(self.joins, [B, C, D, B])
        self.assertIn("40.00 Mbps", out)
        self.assertIn("partial", out)
        self.assertIn("curl error 28", out)
        self.assertEqual(self.active, B)

    def test_test_restores_original(self):
        self.cli("test", "--top", "2")
        self.assertEqual(self.joins, [B, A])

    def test_interactive_choice(self):
        self.cli(answers=["t", "3"])
        self.assertEqual(self.active, C)

    def test_interactive_cancel(self):
        self.cli(answers=["t", ""])
        self.assertEqual(self.active, A)

    def test_direct_connection(self):
        self.cli("connect", B)
        self.assertEqual(self.joins, [B])
        self.assertFalse(self.downloads)

    def test_reject_unrelated_network(self):
        with self.assertRaises(wp.Error):
            self.cli("connect", GUEST)
        self.assertFalse(self.joins)

    def test_reject_existing_lock(self):
        self.pin = A
        with self.assertRaises(wp.Error):
            self.cli("best")
        self.assertFalse(self.joins)
        self.assertEqual(self.pin, A)

    def test_wrong_ap_retries_with_temporary_setting(self):
        self.ignore.add(B)
        self.cli("best", "--top", "2")
        self.assertEqual(self.joins, [B, B])
        self.assertEqual(self.active, B)
        self.assertEqual(self.pin, "")

    def test_failed_ap_and_timeout_do_not_win(self):
        self.failed_aps.add(B)
        self.cli("best")
        self.assertNotIn(B, self.downloads)
        self.assertEqual(self.active, A)

    def test_failed_direct_selection_rolls_back(self):
        self.failed_aps.add(B)
        with self.assertRaisesRegex(wp.Error, "join failed"):
            self.cli("connect", B)
        self.assertEqual(self.active, A)

    def test_single_result_is_not_enough_to_auto_switch(self):
        self.transfer[A] = (28, "000 0 6")
        with self.assertRaisesRegex(wp.Error, "two usable"):
            self.cli("best", "--top", "2")
        self.assertEqual(self.active, A)

    def test_interrupted_retry_clears_temporary_bssid(self):
        self.ignore.add(B)
        def interrupt_when_pinned(*cmd, timeout=None):
            if self.pin and "up" in cmd:
                raise KeyboardInterrupt
            return self.fake_run(*cmd, timeout=timeout)

        with patch.object(wp, "run", interrupt_when_pinned), self.assertRaises(KeyboardInterrupt):
            self.cli("connect", B)
        self.assertEqual(self.pin, "")
        self.assertEqual(self.active, A)

    def test_no_success_restores(self):
        self.transfer = dict.fromkeys(self.transfer, (0, "404 100000 1"))
        with self.assertRaisesRegex(wp.Error, "No usable"):
            self.cli("best")
        self.assertEqual(self.active, A)

    def test_cancel_mid_download(self):
        def stop():
            if self.active == B:
                raise KeyboardInterrupt
        self.on_download = stop
        with self.assertRaises(KeyboardInterrupt):
            self.cli("best")
        self.assertEqual(self.joins, [B, A])

    def test_roam_discards_result_and_does_not_switch_in_current_mode(self):
        self.on_download = lambda: setattr(self, "active", C)
        with self.assertRaises(wp.Error):
            self.cli("current")
        self.assertIn("discarded", self.out.getvalue())
        self.assertFalse(self.joins)
        self.assertFalse(self.pin_changes)

    def test_menu_best_retests_first_ap_after_roam_and_ignores_mixed_speed(self):
        self.transfer[A] = (0, "200 5000000 0.1")

        def roam_once():
            if len(self.downloads) == 1:
                self.active = B
                self.transfer[A] = (0, "200 5000000 4")

        self.on_download = roam_once
        out = self.cli(answers=["B"])
        self.assertEqual(self.pings, [A, A, B, C, D])
        self.assertEqual(self.downloads, [A, A, B, C, D])
        self.assertEqual(self.pin_changes, [A, ""])
        self.assertIn("10.00 Mbps", out)
        self.assertNotIn("400.00", out)
        self.assertEqual(self.active, B)

    def test_retry_after_roam_during_ping_on_second_ap(self):
        def roam_once():
            if self.pings == [A, B]:
                self.active = C

        self.on_ping = roam_once
        self.cli("best", "--top", "2")
        self.assertEqual(self.pings, [A, B, B])
        self.assertEqual(self.downloads, [A, B])
        self.assertEqual(self.pin_changes, [B, ""])
        self.assertEqual(self.active, B)

    def test_second_roam_skips_ap_and_continues(self):
        def roam_off_first():
            if self.active == A:
                self.active = B

        self.on_download = roam_off_first
        out = self.cli("test", "--top", "3")
        self.assertEqual(self.downloads, [A, A, B, C])
        self.assertEqual(self.pin_changes, [A, ""])
        self.assertIn("discarded", out)
        self.assertEqual(self.active, A)

    def test_interrupted_first_measurement_retry_restores_original(self):
        def roam_then_cancel():
            self.active = B
            if len(self.downloads) == 2:
                raise KeyboardInterrupt

        self.on_download = roam_then_cancel
        with self.assertRaises(KeyboardInterrupt):
            self.cli("best")
        self.assertEqual(self.pin_changes, [A, ""])
        self.assertEqual(self.active, A)

    def test_profile_change_on_first_download_never_retries(self):
        def change_network():
            self.active = GUEST
            self.profile = "other-profile"

        self.on_download = change_network
        with self.assertRaisesRegex(wp.Error, "profile changed"):
            self.cli("best")
        self.assertFalse(self.joins or self.pin_changes)
        self.assertEqual(self.active, GUEST)

    def test_external_profile_change_is_respected(self):
        def external():
            if self.active == B:
                self.profile = "different-profile"
        self.on_download = external
        with self.assertRaisesRegex(wp.Error, "profile changed"):
            self.cli("test")
        self.assertEqual(self.joins, [B])


if __name__ == "__main__":
    unittest.main()
