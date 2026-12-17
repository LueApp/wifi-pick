#!/usr/bin/python3
"""Compare access points on the current Wi-Fi network using NetworkManager."""

import argparse
import fcntl
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

LIMIT = 5_000_000
DEFAULT_URL = f"https://speed.cloudflare.com/__down?bytes={LIMIT}"
MAC = r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}"


class Error(Exception):
    pass


class ResetError(Error):
    """Stop the comparison if the temporary setting could not be cleared."""


class Roamed(Error):
    """The same Wi-Fi profile moved to a different access point."""


@dataclass(frozen=True)
class AP:
    bssid: str
    channel: int
    mhz: int
    signal: int

    def label(self):
        return f"ch {self.channel:>3}  {self.bssid}"


@dataclass
class Result:
    ap: AP
    speed: float | None = None
    loss: float | None = None
    rtt: float | None = None
    note: str = ""

    def row(self):
        speed = "—" if self.speed is None else f"{self.speed:.2f}"
        latency = "—" if self.rtt is None else f"{self.rtt:.1f}"
        loss = "—" if self.loss is None else f"{self.loss:.0f}%"
        return f"{self.ap.label()}  {speed:>8}  {latency:>8}  {loss:>5}  {self.note}".rstrip()


def run(*args, timeout=15):
    try:
        return subprocess.run(args, text=True, capture_output=True, timeout=timeout,
                              env={**os.environ, "LC_ALL": "C.UTF-8"})
    except subprocess.TimeoutExpired:
        raise Error(f"{args[0]} timed out") from None


def nm(*args):
    proc = run("nmcli", "-t", "-e", "no", *args, timeout=22)
    if proc.returncode:
        raise Error(proc.stderr.strip() or "NetworkManager command failed")
    return proc.stdout.rstrip("\n")


def device():
    lines = nm("-f", "DEVICE,TYPE,STATE", "device", "status").splitlines()
    active = [s.split(":")[0] for s in lines if s.endswith(":wifi:connected")]
    if not active:
        raise Error("Connect to Wi-Fi in NetworkManager first.")
    if len(active) > 1:
        raise Error("Several Wi-Fi adapters are online. Use --interface NAME.")
    return active[0]


def scan(iface, rescan):
    # SSID comes last so a colon or backslash in the name is preserved.
    lines = nm("-f", "IN-USE,BSSID,CHAN,FREQ,SIGNAL,SSID", "device", "wifi",
               "list", "ifname", iface, "--rescan", rescan).splitlines()
    networks = {}
    current = None
    for line in lines:
        match = re.fullmatch(rf"([ *]?):({MAC}):(\d+):(\d+) MHz:(\d+):(.*)", line)
        if not match:
            continue
        active, mac, channel, freq, strength, name = match.groups()
        ap = AP(mac.upper(), int(channel), int(freq), int(strength))
        networks.setdefault(name, {})[ap.bssid] = ap
        if active == "*":
            current, ssid = ap, name
    if not current or not ssid:
        raise Error("No active named Wi-Fi access point found. Check the connection.")
    others = sorted((ap for ap in networks[ssid].values() if ap != current),
                    key=lambda ap: -ap.signal)
    # Prefer different channels, then fill remaining slots by signal strength.
    choices, duplicates = [current], []
    seen = {current.mhz}
    for ap in others:
        (duplicates if ap.mhz in seen else choices).append(ap)
        seen.add(ap.mhz)
    return ssid, choices + duplicates


def linked(iface):
    info = run("iw", "dev", iface, "link").stdout
    link = re.search(rf"^Connected to ({MAC})", info)
    return link[1].upper() if link else None


def profile(iface):
    return nm("-g", "GENERAL.CON-UUID", "device", "show", iface)


def check_profile(iface, uuid):
    active = profile(iface)
    if active and active != uuid:
        raise Error("The active profile changed. Leaving the new connection alone.")


def retry_on_ap(iface, uuid, ap):
    # Some supplicants associate to a stronger AP despite the 'ap' request.
    # Restrict only this activation, removing the in-memory setting right away.
    prop = "802-11-wireless.bssid"
    check_profile(iface, uuid)
    if nm("-g", prop, "connection", "show", "uuid", uuid):
        raise Error("Profile now has an AP restriction. Leaving it alone.")
    try:
        nm("connection", "modify", "--temporary", "uuid", uuid, prop, ap.bssid)
        nm("-w", "17", "connection", "up", "uuid", uuid, "ifname", iface, "ap", ap.bssid)
    finally:
        try:
            if nm("-g", prop, "connection", "show", "uuid", uuid).upper() == ap.bssid:
                nm("connection", "modify", "--temporary", "uuid", uuid, prop, "")
        except Error as exc:
            raise ResetError(f"Could not confirm removal of the temporary AP restriction. "
                             f"Check the BSSID in Wi-Fi settings. {exc}") from exc
    time.sleep(0.7)


def join(iface, uuid, ap):
    check_profile(iface, uuid)
    if linked(iface) != ap.bssid or profile(iface) != uuid:
        nm("-w", "17", "connection", "up", "uuid", uuid, "ifname", iface, "ap", ap.bssid)
        time.sleep(0.7)
        if linked(iface) != ap.bssid:
            print("  Wi-Fi chose another AP. Retrying with a temporary restriction...", flush=True)
            retry_on_ap(iface, uuid, ap)
    actual = linked(iface)
    if actual != ap.bssid or profile(iface) != uuid:
        raise Error(f"Requested {ap.bssid}, got {actual or 'no connection'}.")


def restore(iface, uuid, original):
    check_profile(iface, uuid)
    try:
        join(iface, uuid, original)
    except Error as exc:
        print(f"Could not confirm original AP. {exc}", file=sys.stderr)
        check_profile(iface, uuid)
        if not linked(iface) or not profile(iface):
            print("Reconnecting the original Wi-Fi profile...", file=sys.stderr)
            nm("-w", "17", "connection", "up", "uuid", uuid, "ifname", iface)
        raise Error(f"Check Wi-Fi. Current AP is {linked(iface) or 'unavailable'}.") from exc
    print(f"Back on {original.label()}.")


def gateway_probe(iface, result):
    gateway = nm("-g", "IP4.GATEWAY", "device", "show", iface)
    if not gateway:
        return
    ping = run("ping", "-nq", "-I", iface, "-c", "6", "-i", "0.2", "-W", "1",
               gateway, timeout=5)
    loss = re.search(r"([\d.]+)% packet loss", ping.stdout)
    rtt = re.search(r"min/avg/max/\w+ = [\d.]+/([\d.]+)/", ping.stdout)
    result.loss = float(loss[1]) if loss else None
    result.rtt = float(rtt[1]) if rtt else None


def download(iface, url, result):
    # Ignore .curlrc, URL globbing and proxy variables. Count actual bytes
    # including connection time, even when a slow transfer hits the deadline.
    proc = run("curl", "-q", "-4", "-gsS", "--noproxy", "*", "--interface", f"if!{iface}",
               "--proto", "=http,https", "--max-time", "8", "--connect-timeout", "6",
               "--range", f"0-{LIMIT-1}", "--max-filesize", str(LIMIT), "-o", os.devnull,
               "-w", "%{response_code} %{size_download} %{time_total}", "--", url, timeout=11)
    fields = proc.stdout.split()
    if len(fields) != 3:
        result.note = f"curl error {proc.returncode}"
        return
    status, size, elapsed = fields[0], float(fields[1]), float(fields[2])
    partial = proc.returncode == 28
    if status not in ("200", "206") or proc.returncode not in (0, 28):
        result.note = f"curl error {proc.returncode}" if proc.returncode else f"HTTP {status}"
    elif size < 32768 or elapsed <= 0:
        result.note = "too little data"
    else:
        result.speed = size * 8 / elapsed / 1_000_000
        if partial:
            result.note = "partial (8s limit)"


def verify_sample(iface, uuid, ap, phase):
    actual = linked(iface)
    if profile(iface) != uuid:
        raise Error(f"Wi-Fi profile changed {phase}. Sample discarded.")
    if not actual:
        raise Error(f"Wi-Fi disconnected {phase}. Sample discarded.")
    if actual != ap.bssid:
        raise Roamed(f"Roamed to {actual} {phase}. Sample discarded.")


def measure(iface, uuid, ap, url):
    result = Result(ap)
    verify_sample(iface, uuid, ap, "before the test")
    gateway_probe(iface, result)
    verify_sample(iface, uuid, ap, "during the ping")
    download(iface, url, result)
    verify_sample(iface, uuid, ap, "during the download")
    return result


def ranked(results):
    def value(v):
        return float("inf") if v is None else v

    return sorted((r for r in results if r.speed is not None),
                  key=lambda r: (-r.speed, value(r.loss), value(r.rtt)))


def show(aps, count):
    print("      Channel   MHz   Signal   Access point")
    for i, ap in enumerate(aps, 1):
        flag = "connected" if i == 1 else "test" if i <= count else ""
        print(f"  {i:2}      {ap.channel:3}   {ap.mhz:4}     {ap.signal:3}%   {ap.bssid}  {flag}".rstrip())


def summary(results):
    print("\n      Channel / access point      Mbps   Ping ms   Loss")
    for i, result in enumerate(results, 1):
        print(f"  {i:2}  {result.row()}")
    print("Ping and loss use the local gateway. Mbps includes connection time.")


def menu(aps, count):
    print(f"\n[T] Test {count} and choose    [B] Test and join fastest    [C] Current only")
    print("Enter a row number to connect directly. Switching may interrupt calls or SSH.")
    while True:
        key = input("Choose T, B, C, a row number, or Enter to quit > ").strip().lower()
        if key in ("", "q"):
            return "quit", None
        if key in ("t", "b", "c"):
            return {"t": "choose", "b": "best", "c": "current"}[key], None
        if key.isdecimal() and 1 <= int(key) <= len(aps):
            return "connect", aps[int(key) - 1]


def compare(iface, uuid, aps, url, mode, target):
    original = aps[0]
    revert = False
    try:
        if mode != "connect":
            results = []
            for i, ap in enumerate(aps, 1):
                print(f"[{i}/{len(aps)}] Testing {ap.label()}...", flush=True)
                try:
                    if i > 1:
                        revert = True
                        join(iface, uuid, ap)
                    try:
                        result = measure(iface, uuid, ap, url)
                    except Roamed as exc:
                        if len(aps) == 1:
                            raise  # Current-only checks must never reconnect.
                        print(f"  {exc} Retrying {ap.label()} once...", flush=True)
                        revert = True
                        retry_on_ap(iface, uuid, ap)
                        result = measure(iface, uuid, ap, url)
                except ResetError:
                    raise
                except Error as exc:
                    result = Result(ap, note=str(exc))
                results.append(result)
                if len(aps) > 1:
                    speed = f"{result.speed:.2f} Mbps" if result.speed is not None else "No download"
                    print(f"      {speed}  {result.note}".rstrip(), flush=True)
                check_profile(iface, uuid)
            summary(results)
            valid = ranked(results)
            if not valid:
                raise Error("No usable downloads. Try another --url or rerun the test.")
            if len(aps) == 1:
                return
            winner = valid[0]
            label = "Fastest measured" if len(valid) >= 2 else "Only usable download"
            print(f"\n{label}  {winner.ap.label()}  ({winner.speed:.2f} Mbps)")
            if mode == "test":
                return
            if mode == "best":
                if len(valid) < 2:
                    raise Error("Need two usable samples for automatic selection.")
                target = winner.ap
            else:
                key = input("B to join this AP, row number to pick, Enter to return > ").strip().lower()
                if key == "b":
                    target = winner.ap
                elif key.isdecimal() and 1 <= int(key) <= len(aps):
                    target = aps[int(key) - 1]
                else:
                    return

        revert = True
        join(iface, uuid, target)
        revert = False
        print(f"Connected to {target.label()}. No permanent AP lock.")
    finally:
        if revert:
            restore(iface, uuid, original)


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        "Open the menu with wifi-pick. 'list' scans, 'current' tests without "
        "switching, 'test' compares then returns, 'best' joins the fastest, "
        "and 'connect BSSID' selects a specific AP. Switching can interrupt calls or SSH."))
    parser.add_argument("action", nargs="?", default="menu",
                        choices=("menu", "list", "current", "test", "best", "connect"))
    parser.add_argument("bssid", nargs="?", help="access point address for connect")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--top", type=int, default=4, metavar="N",
                       help="test N APs including current, preferring distinct channels (default 4)")
    group.add_argument("--all", action="store_true", help="test all APs on this Wi-Fi")
    parser.add_argument("--interface", help="Wi-Fi adapter to use")
    parser.add_argument("--url", default=DEFAULT_URL,
                       help="HTTP(S) test file, up to 5 MB per attempt (default speed.cloudflare.com)")
    args = parser.parse_args()
    if (args.action == "connect") != bool(args.bssid):
        parser.error("only 'connect' takes a BSSID, e.g. wifi-pick connect AA:BB:CC:DD:EE:FF")
    if args.top < 1:
        parser.error("--top must be positive")
    url = urlsplit(args.url)
    if not url.hostname or url.scheme not in ("http", "https"):
        parser.error("--url needs an HTTP or HTTPS file URL")
    mode = args.action
    if mode == "menu" and not sys.stdin.isatty():
        mode = "list"
    for tool in ("nmcli", "iw", "curl", "ping"):
        if not shutil.which(tool):
            raise Error(f"Install {tool} before running Wi-Fi Pick.")
    iface = args.interface or device()
    uuid = profile(iface)
    if not uuid:
        raise Error(f"No Wi-Fi profile active on {iface}.")
    ssid, aps = scan(iface, "no" if mode == "current" else "auto")
    count = len(aps) if args.all else min(args.top, len(aps))
    print(f"\nWi-Fi Pick   {ssid!r}   {iface}   {len(aps)} access point(s)")
    if mode in ("menu", "list"):
        show(aps, count)
    if mode == "list":
        return
    if mode != "connect":
        print(f"Direct download from {url.hostname}, up to 5 MB per attempt.")
    target = None
    if mode == "menu":
        mode, target = menu(aps, count)
        if mode == "quit":
            return
    elif mode == "connect":
        target = next((ap for ap in aps if ap.bssid == args.bssid.upper()), None)
        if not target:
            raise Error("Choose a BSSID from 'wifi-pick list' on the current network.")
    if mode == "current":
        count = 1
    if mode == "connect" or count > 1:
        if nm("-g", "802-11-wireless.bssid", "connection", "show", "uuid", uuid):
            raise Error("This Wi-Fi profile is locked to a specific AP. No changes made.")
        print("Switching access points may briefly interrupt Wi-Fi.")
    if linked(iface) != aps[0].bssid or profile(iface) != uuid:
        raise Error("Wi-Fi changed since the scan. Run again for a fresh list.")
    compare(iface, uuid, aps[:count], args.url, mode, target)


def interrupt(*_):
    raise KeyboardInterrupt


def entrypoint():
    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGHUP, interrupt)
    runtime = Path(os.getenv("XDG_RUNTIME_DIR", Path.home()))
    try:
        with (runtime / ".wifi-pick.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Error("Another Wi-Fi Pick window is open.") from None
            main()
    except (Error, OSError, ValueError) as exc:
        print(f"Wi-Fi Pick: {exc}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nStopped.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    # A .desktop launch can have a shorter PATH than an interactive shell.
    os.environ["PATH"] += ":/usr/sbin"
    code = entrypoint()
    if sys.argv[1:] == ["menu"] and sys.stdin.isatty():
        try:
            input("\nPress Enter to close.")
        except (EOFError, KeyboardInterrupt):
            pass
    sys.exit(code)
