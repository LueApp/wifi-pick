"""Run complete CLI flows with a simulated Wi-Fi adapter. No network I/O."""
import io
import os
import tempfile
import subprocess
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import wifi_pick as wp

A, B, C, D, GUEST = [f"00:11:22:33:44:0{i}" for i in range(1, 6)]


BASE = "11111111-2222-4333-8444-555555555555"


class WiFiTests(unittest.TestCase):
    def setUp(self):
        self.active = A
        self.profile = BASE
        state_home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": state_home}))
        self.profiles = {BASE: {"connection.id": "Wi:Fi", "802-11-wireless.ssid": "Wi:Fi",
                                "connection.autoconnect": "yes",
                                "connection.autoconnect-priority": "0"}}
        self.fail_activation = set()
        self.fail_save = False
        self.fail_delete = set()
        self.created = []
        self.pin = ""
        self.pin_changes = []
        self.joins = []
        self.downloads = []
        self.urls = []
        self.pings = []
        self.failed_aps = set()
        self.ignore = set()
        self.transfer = {A: (0, "206 5000000 4"), B: (0, "206 5000000 1"),
                         C: (28, "206 100000 8"), D: (28, "000 0 8")}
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
                entries = [(D, 157, 5785, 98), (B, 60, 5300, 72),
                           (C, 52, 5260, 67), (A, 157, 5785, 48)]
                out = f" :{GUEST}:36:5180 MHz:99:Guest\n" + "\n".join(
                    f"{'*' if mac == self.active else ' '}:{mac}:{ch}:{freq} MHz:{sig}:Wi:Fi"
                    for mac, ch, freq, sig in entries)
            elif args[:2] == ("-g", "GENERAL.CON-UUID"):
                out = self.profile
            elif args[:2] == ("-g", "IP4.GATEWAY"):
                out = "192.0.2.1"
            elif args == ("-f", "UUID,NAME", "connection", "show"):
                out = "\n".join(f"{uid}:{data['connection.id']}"
                                for uid, data in self.profiles.items())
            elif args[:5] == ("-g", "connection.uuid", "connection", "show", "id"):
                out = next(uid for uid, data in self.profiles.items()
                           if data["connection.id"] == args[5])
            elif args[0] == "-g" and args[2:5] == ("connection", "show", "uuid"):
                if args[5] == BASE and args[1] == "802-11-wireless.bssid":
                    out = self.pin
                else:
                    out = self.profiles[args[5]].get(args[1], "")
            elif args[:5] == ("connection", "clone", "--temporary", "uuid", BASE):
                new = str(wp.uuidlib.uuid4())
                self.created.append(new)
                self.profiles[new] = {**self.profiles[BASE], "connection.id": args[-1]}
                out = ""
            elif args[:2] == ("connection", "modify"):
                uid = args[args.index("uuid") + 1]
                fields = args[args.index("uuid") + 2:]
                self.assertEqual(len(fields) % 2, 0)
                if uid == BASE:
                    self.assertIn("--temporary", args)
                    self.assertEqual(fields[0], "802-11-wireless.bssid")
                    self.pin = fields[1]
                    self.pin_changes.append(self.pin)
                elif self.fail_save and "--temporary" not in args:
                    code = 1
                else:
                    self.profiles[uid].update(zip(fields[::2], fields[1::2]))
                out = ""
            elif args[:3] == ("connection", "delete", "uuid"):
                self.assertNotEqual(args[3], BASE)
                if args[3] in self.fail_delete:
                    code = 1
                else:
                    del self.profiles[args[3]]
                    if self.profile == args[3]:
                        self.profile = ""
                out = ""
            elif args[:5] == ("-w", "17", "connection", "up", "uuid"):
                uid = args[5]
                self.assertEqual(args[6:8], ("ifname", "wlan0"))
                ap = args[9] if len(args) > 8 else A
                self.joins.append(ap)
                if ap in self.failed_aps or uid in self.fail_activation:
                    code = 10
                else:
                    self.profile = uid
                    pin = self.profiles[uid].get("802-11-wireless.bssid", self.pin)
                    if ap not in self.ignore or pin == ap:
                        self.active = pin or ap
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
            self.assertEqual(cmd[cmd.index("--range") + 1], "0-4999999")
            self.assertEqual(cmd[cmd.index("--max-filesize") + 1], "5000000")
            self.urls.append(cmd[-1])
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
        self.assertIn("Direct download from mirrors.aliyun.com", out)
        self.assertEqual(self.urls, [
            "https://mirrors.aliyun.com/ubuntu/dists/noble/universe/binary-amd64/Packages.xz"])
        self.assertIn("10.00", out)
        self.assertIn("3.7", out)
        self.assertEqual(self.downloads, [A])
        self.assertFalse(self.joins)

    def test_mirror_rejects_unexpected_page_or_short_range(self):
        for response in ("200 65000 0.1", "206 40000 0.2"):
            with self.subTest(response=response):
                self.transfer[A] = (0, response)
                with self.assertRaisesRegex(wp.Error, "No usable downloads"):
                    self.cli("current")
        self.assertEqual(self.urls, [wp.DEFAULT_URL, wp.DEFAULT_URL])
        self.assertFalse(self.joins)

    def test_custom_file_can_return_200_for_entire_comparison(self):
        url = "https://example.org/test.bin?size=1000000"
        self.transfer[A] = self.transfer[B] = (0, "200 1000000 1")
        out = self.cli("test", "--top", "2", "--url", url)
        self.assertIn("Direct download from example.org", out)
        self.assertIn("8.00 Mbps", out)
        self.assertEqual(self.urls, [url, url])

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

    def simulate_missing_ap(self, *, failures=1, refresh=None, detail="."):
        self.rescans = 0
        self.attempts = 0

        def adapter(*cmd, timeout=None):
            if cmd[-2:] == ("ap", B) and "up" in cmd:
                self.attempts += 1
                if self.attempts <= failures:
                    msg = "Error: device 'wlan0' not compatible with connection 'Wi:Fi'"
                    return subprocess.CompletedProcess(cmd, 4, "", msg + detail)
            result = self.fake_run(*cmd, timeout=timeout)
            if cmd[-2:] == ("--rescan", "yes"):
                self.rescans += 1
                if refresh:
                    result.stdout = refresh(result.stdout)
            return result

        self.enterContext(patch.object(wp, "run", adapter))

    def test_expired_scan_retries_same_radio_once(self):
        self.simulate_missing_ap()
        self.cli("best", "--top", "2")
        self.assertEqual((self.rescans, self.attempts), (1, 2))
        self.assertEqual(self.downloads, [A, B])
        self.assertEqual(self.active, B)

    def test_missing_ap_is_skipped_without_substitution(self):
        self.simulate_missing_ap(refresh=lambda data: data.replace(B, GUEST))
        out = self.cli("test")
        self.assertIn("no longer visible", out)
        self.assertEqual((self.rescans, self.attempts), (1, 1))
        self.assertEqual(self.downloads, [A, C, D])
        self.assertEqual(self.active, A)

    def test_retry_is_bounded(self):
        self.simulate_missing_ap(failures=5)
        self.cli("test")
        self.assertEqual((self.rescans, self.attempts), (1, 2))
        self.assertNotIn(B, self.downloads)

    def test_real_compatibility_reason_is_left_alone(self):
        self.simulate_missing_ap(detail=": mismatching interface name")
        out = self.cli("test")
        self.assertIn("mismatching interface name", out)
        self.assertEqual((self.rescans, self.attempts), (0, 1))

    def test_external_switch_during_refresh_cancels_retry(self):
        def switch(data):
            self.profile = "another-profile"
            return data
        self.simulate_missing_ap(refresh=switch)
        with self.assertRaisesRegex(wp.Error, "profile changed"):
            self.cli("test")
        self.assertEqual((self.rescans, self.attempts), (1, 1))
        self.assertFalse(self.joins or self.pin_changes)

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
        self.transfer[A] = (0, "206 5000000 0.1")

        def roam_once():
            if len(self.downloads) == 1:
                self.active = B
                self.transfer[A] = (0, "206 5000000 4")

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

    def test_menu_save_and_restore_keep_original_settings(self):
        original = self.profiles[BASE].copy()
        self.cli(answers=["S"])
        self.assertEqual(self.downloads, [A, B, C, D, B, A, A, B])
        self.assertEqual(wp.read_preferences(), {BASE: self.profile})
        self.assertNotEqual(self.profile, BASE)
        saved = self.profiles[self.profile]
        self.assertEqual(saved["connection.id"], "Wi:Fi-Best")
        self.assertEqual(saved["connection.autoconnect"], "yes")
        self.assertEqual(saved["connection.autoconnect-priority"], "10")
        self.assertEqual(saved["connection.autoconnect-retries"], "1")
        self.assertEqual(saved["802-11-wireless.bssid"], B)
        self.assertEqual(saved["802-11-wireless.channel"], "")
        self.assertEqual(saved["802-11-wireless.band"], "")
        self.assertEqual(self.active, B)
        self.cli(answers=["R"])
        self.assertEqual(wp.read_preferences(), {})
        self.assertEqual(self.profiles, {BASE: original})
        self.assertEqual(self.profile, BASE)
        self.assertEqual(len(self.downloads), 8)

    def test_save_again_from_preferred_replaces_old_choice(self):
        self.cli("save")
        old = self.profile
        self.transfer[A] = (0, "206 5000000 0.5")
        self.cli("save")
        self.assertEqual(self.active, A)
        self.assertNotIn(old, self.profiles)
        self.assertEqual(set(self.profiles), {BASE, self.profile})
        self.assertEqual(wp.read_preferences(), {BASE: self.profile})

    def test_retest_returns_to_preference_then_temporary_best_leaves_it_saved(self):
        self.cli("save")
        old = self.profile
        self.transfer[A] = (0, "206 5000000 0.5")
        self.cli("test")
        self.assertEqual((self.profile, self.active), (old, B))
        self.cli("best")
        self.assertEqual((self.profile, self.active), (BASE, A))
        self.assertEqual(wp.read_preferences(), {BASE: old})
        self.cli("restore")
        self.assertEqual(set(self.profiles), {BASE})

    def test_first_round_speed_spike_loses_to_better_median(self):
        def slow_down_winner():
            if len(self.downloads) == 2:
                self.transfer[B] = (0, "206 5000000 7")
        self.on_download = slow_down_winner
        out = self.cli("save", "--top", "2")
        self.assertEqual(self.downloads, [A, B, B, A, A, B])
        self.assertIn("sample 3/3", out)
        self.assertEqual(self.profiles[self.profile]["802-11-wireless.bssid"], A)
        self.assertEqual(self.active, A)

    def test_save_with_missing_radio_and_reversed_finalists(self):
        radios = {A: (52, 5260, 61), B: (157, 5785, 55), C: (36, 5180, 49), D: (149, 5745, 45)}
        # The reported trace ended after sample two. Add a synthetic third
        # sample where the faster radio loses once the latency spike counts.
        samples = {A: [(1.68, 30)], C: [(8.70, 27.8), (0.96, 5.7), (6, 9)],
                   D: [(7.21, 6.3), (5.72, 1067), (7.10, 11)]}
        self.ignore.update([C, D])
        self.simulate_missing_ap(refresh=lambda data: data.replace(B, ""))
        adapter = wp.run

        def replay(*cmd, timeout=None):
            if cmd[0] == "ping":
                _, avg = samples[self.active][0]
                stats = f"6 received, 0% packet loss\nrtt min/avg/max/mdev = 1/{avg}/1200/20 ms"
                return subprocess.CompletedProcess(cmd, 0, stats, "")
            if cmd[0] == "curl":
                speed, _ = samples[self.active].pop(0)
                if speed < 5:
                    self.transfer[self.active] = (28, f"206 {int(speed * 1_000_000)} 8")
                else:
                    self.transfer[self.active] = (0, f"206 5000000 {40 / speed}")
            result = adapter(*cmd, timeout=timeout)
            if "list" in cmd and "wifi" in cmd:
                result.stdout = "\n".join(
                    f"{'*' if mac == self.active else ' '}:{mac}:{ch}:{freq} MHz:{sig}:Wi:Fi"
                    for mac, (ch, freq, sig) in radios.items() if mac in result.stdout)
            return result

        with patch.object(wp, "run", replay):
            out = self.cli(answers=["S"])
        self.assertEqual((self.rescans, self.attempts), (1, 1))
        self.assertEqual(self.downloads, [A, C, D, C, D, D, C])
        self.assertEqual(self.urls, [wp.DEFAULT_URL] * 7)
        self.assertIn("1067.0", out)
        self.assertIn("4.84", out)
        self.assertEqual(self.active, C)
        self.assertEqual(self.profiles[self.profile]["802-11-wireless.bssid"], C)

    def test_missing_confirmation_does_not_persist(self):
        def interrupt_runner_up():
            if len(self.downloads) == 2:
                self.transfer[A] = (28, "000 0 6")
        self.on_download = interrupt_runner_up
        with self.assertRaisesRegex(wp.Error, "two usable downloads per finalist"):
            self.cli("save", "--top", "2")
        self.assertFalse(self.created)
        self.assertEqual((self.profile, self.active), (BASE, A))

    def test_packet_loss_can_outweigh_a_small_speed_advantage(self):
        self.transfer[B] = (0, "206 5000000 3.5")

        def lose_packets(iface, result):
            result.rtt = 5
            result.loss = 16.67 if result.ap.bssid == B else 0

        with patch.object(wp, "gateway_probe", lose_packets):
            self.cli("save", "--top", "2")
        self.assertEqual(self.active, A)

    def test_score_combines_loss_latency_and_failed_download(self):
        ap = wp.AP(A, 52, 5260, 61)
        trials = [wp.Result(ap, 12, 0, 50), wp.Result(ap, 18, 20, 100),
                  wp.Result(ap, None, 0, 5)]
        finalist = wp.score_finalist(trials, use_ping=True)
        self.assertEqual(finalist.usable, 2)
        self.assertEqual(finalist.median_speed, 15)
        self.assertAlmostEqual(finalist.score, 15 * (1 + 0.8 * 0.5 + 0) / 3)

    def test_blocked_gateway_pings_on_both_use_downloads_only(self):
        def blocked(iface, result):
            result.loss = 100

        with patch.object(wp, "gateway_probe", blocked):
            out = self.cli("save", "--top", "2")
        self.assertIn("Scoring download results only", out)
        self.assertEqual(self.active, B)

    def test_failed_round_counts_against_finalist_but_third_is_still_measured(self):
        self.transfer[B] = (0, "206 5000000 3.5")

        def drop_one():
            if len(self.downloads) == 2:
                self.transfer[B] = (28, "000 0 6")
            elif len(self.downloads) == 3:
                self.transfer[B] = (0, "206 5000000 3.5")

        self.on_download = drop_one
        out = self.cli("save", "--top", "2")
        self.assertEqual(self.downloads.count(B), 3)
        self.assertIn("2/3", out)
        self.assertEqual(self.active, A)

    def test_last_sample_cancel_keeps_existing_preference(self):
        self.cli("save")
        saved = self.profile
        self.downloads.clear()
        self.transfer[D] = (0, "206 5000000 5")

        def cancel():
            if len(self.downloads) == 6:
                raise KeyboardInterrupt

        self.on_download = cancel
        with self.assertRaises(KeyboardInterrupt):
            self.cli("save", "--top", "2")
        self.assertEqual(self.profile, saved)
        self.assertEqual(wp.read_preferences(), {BASE: saved})

    def test_save_requires_two_candidates(self):
        with self.assertRaisesRegex(wp.Error, "two visible"):
            self.cli("save", "--top", "1")
        self.assertFalse(self.joins or self.created)

    def test_unrelated_profile_with_same_name_is_untouched(self):
        other = str(wp.uuidlib.uuid4())
        self.profiles[other] = {"connection.id": "Wi:Fi-Best"}
        with self.assertRaisesRegex(wp.Error, "already uses"):
            self.cli("save")
        self.assertFalse(self.created or self.joins)
        self.cli("restore")
        self.assertIn(other, self.profiles)

    def test_restore_refuses_modified_profile(self):
        self.cli("save")
        old = self.profile
        self.profiles[old]["connection.id"] = "Manual profile"
        with self.assertRaisesRegex(wp.Error, "modified outside"):
            self.cli("restore")
        self.assertIn(old, self.profiles)

    def test_failed_save_keeps_previous_preference(self):
        self.cli("save")
        old = self.profile
        self.fail_save = True
        with self.assertRaises(wp.Error):
            self.cli("save")
        self.assertEqual((self.profile, self.active), (old, B))
        self.assertEqual(wp.read_preferences(), {BASE: old})
        self.assertEqual(set(self.profiles), {BASE, old})

    def test_failed_activation_removes_staged_profile(self):
        def reject_stage(*cmd, timeout=None):
            if "up" in cmd and self.created:
                self.fail_activation.add(self.created[-1])
            return self.fake_run(*cmd, timeout=timeout)
        with patch.object(wp, "run", reject_stage), self.assertRaises(wp.Error):
            self.cli("save")
        self.assertEqual(set(self.profiles), {BASE})
        self.assertEqual((self.profile, self.active), (BASE, A))
        self.assertFalse(wp.read_preferences())

    def test_failed_state_write_rolls_back(self):
        with patch.object(wp, "write_preferences", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.cli("save")
        self.assertEqual(set(self.profiles), {BASE})
        self.assertEqual((self.profile, self.active), (BASE, A))

    def test_failed_old_profile_removal_rolls_back_new_one(self):
        self.cli("save")
        old = self.profile
        self.fail_delete.add(old)
        with self.assertRaises(wp.Error):
            self.cli("save")
        self.assertEqual(set(self.profiles), {BASE, old})
        self.assertEqual(wp.read_preferences(), {BASE: old})
        self.assertEqual(self.profile, old)

    def test_private_temp_state_and_no_automatic_fallback_guard(self):
        self.profiles[BASE]["connection.autoconnect"] = "no"
        with self.assertRaisesRegex(wp.Error, "autoconnect"):
            self.cli("save")
        self.assertFalse(self.created or self.downloads)

    def test_restore_keeps_preference_when_baseline_activation_fails(self):
        self.cli("save")
        old = self.profile
        self.fail_activation.add(BASE)
        with self.assertRaises(wp.Error):
            self.cli("restore")
        self.assertEqual(wp.read_preferences(), {BASE: old})
        self.assertIn(old, self.profiles)


if __name__ == "__main__":
    unittest.main()
