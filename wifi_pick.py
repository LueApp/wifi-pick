#!/usr/bin/python3
"""Compare access points on the current Wi-Fi network using NetworkManager."""

import argparse
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid as uuidlib
from dataclasses import dataclass
from pathlib import Path
from statistics import mean, median
from urllib.parse import urlsplit

LIMIT = 5_000_000
GATEWAY_TARGET_MS = 50
DEFAULT_URL = "https://mirrors.aliyun.com/ubuntu/dists/noble/universe/binary-amd64/Packages.xz"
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


def scan_rows(iface, rescan):
    # SSID comes last so a colon or backslash in the name is preserved.
    lines = nm("-f", "IN-USE,BSSID,CHAN,FREQ,SIGNAL,SSID", "device", "wifi",
               "list", "ifname", iface, "--rescan", rescan).splitlines()
    for line in lines:
        match = re.fullmatch(rf"([ *]?):({MAC}):(\d+):(\d+) MHz:(\d+):(.*)", line)
        if not match:
            continue
        active, mac, channel, freq, strength, name = match.groups()
        yield active == "*", name, AP(mac.upper(), int(channel), int(freq), int(strength))


def scan(iface, rescan):
    networks = {}
    current = None
    for active, name, ap in scan_rows(iface, rescan):
        networks.setdefault(name, {})[ap.bssid] = ap
        if active:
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


def activate_ap(iface, expected, target, ap):
    args = ("-w", "17", "connection", "up", "uuid", target, "ifname", iface, "ap", ap.bssid)
    try:
        nm(*args)
    except Error as exc:
        # nmcli also emits this generic error if an AP left its scan cache.
        # Detailed incompatibility errors include a reason after the name.
        prefix = f"Error: device '{iface}' not compatible with connection "
        message = str(exc).removesuffix(".")
        if not message.startswith(prefix) or message != f"{prefix}'{setting(target, 'connection.id')}'":
            raise
        check_profile(iface, expected)
        print(f"  Could not select {ap.bssid}. Refreshing the AP list once...", flush=True)
        ssid = setting(target, "802-11-wireless.ssid")
        fresh = next((row for _, name, row in scan_rows(iface, "yes")
                      if name == ssid and row.bssid == ap.bssid), None)
        check_profile(iface, expected)
        if fresh is None:
            raise Error(f"{ap.bssid} is no longer visible on this network.") from exc
        if fresh.mhz != ap.mhz:
            raise Error(f"AP moved to channel {fresh.channel}. Run a fresh comparison.") from exc
        nm(*args)


def retry_on_ap(iface, uuid, ap):
    # Some supplicants associate to a stronger AP despite the 'ap' request.
    # Restrict only this activation, removing the in-memory setting right away.
    prop = "802-11-wireless.bssid"
    check_profile(iface, uuid)
    if nm("-g", prop, "connection", "show", "uuid", uuid):
        raise Error("Profile now has an AP restriction. Leaving it alone.")
    try:
        nm("connection", "modify", "--temporary", "uuid", uuid, prop, ap.bssid)
        activate_ap(iface, uuid, uuid, ap)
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
        activate_ap(iface, uuid, uuid, ap)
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


def preference_file():
    directory = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return directory / "wifi-pick" / "profiles.json"


def read_preferences():
    try:
        pairs = json.loads(preference_file().read_text())
    except FileNotFoundError:
        return {}
    if (not isinstance(pairs, dict) or
            not all(isinstance(v, str) and re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", v)
                    for v in (*pairs.keys(), *pairs.values())) or
            set(pairs).intersection(pairs.values()) or len(set(pairs.values())) != len(pairs)):
        raise Error("Invalid Wi-Fi Pick profile records. Check the state file.")
    return pairs


def write_preferences(pairs):
    path = preference_file()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w") as stream:
        json.dump(pairs, stream, indent=2)
    tmp.replace(path)


def setting(uuid, field):
    return nm("-g", field, "connection", "show", "uuid", uuid)


def inventory():
    profiles = nm("-f", "UUID,NAME", "connection", "show")
    return dict(row.split(":", 1) for row in profiles.splitlines() if ":" in row)


@dataclass
class Profiles:
    base: str
    name: str
    preferred: str | None
    priority: int


def resolve_profiles(active, ssid, saving):
    # Only touch a preferred profile if both its UUID and network match.
    pairs = read_preferences()
    base = next((key for key, value in pairs.items() if value == active), active)
    previous = pairs.get(base)
    if setting(base, "802-11-wireless.bssid"):
        raise Error("This Wi-Fi profile already has an AP lock. No changes made.")
    if not saving and not previous:
        return Profiles(base, "", None, 0)
    names = inventory()
    if base not in names or setting(base, "802-11-wireless.ssid") != ssid:
        raise Error("Cannot identify the original Wi-Fi profile. No changes made.")
    name = names[base] + "-Best"
    if previous not in names:
        previous = None
    if previous and (names[previous] != name or
                     setting(previous, "802-11-wireless.ssid") != ssid or
                     not setting(previous, "802-11-wireless.bssid")):
        raise Error("The saved profile was modified outside Wi-Fi Pick. Check Wi-Fi settings.")
    if saving:
        if any(n == name and key != previous for key, n in names.items()):
            raise Error(f"Another profile already uses {name!r}. Leaving it untouched.")
        if setting(base, "connection.autoconnect") != "yes":
            raise Error("Enable autoconnect on the original profile to keep a fallback.")
        priority = int(setting(base, "connection.autoconnect-priority"))
        if priority >= 999:
            raise Error("The original profile already has the highest autoconnect priority.")
        return Profiles(base, name, previous, min(999, priority + 10))
    return Profiles(base, name, previous, 0)


def activate(iface, expected, target, ap=None):
    check_profile(iface, expected)
    if ap:
        activate_ap(iface, expected, target, ap)
    else:
        nm("-w", "17", "connection", "up", "uuid", target, "ifname", iface)
    time.sleep(0.7)
    actual = linked(iface)
    if profile(iface) != target or not actual or (ap and actual != ap.bssid):
        raise Error("NetworkManager did not activate the requested Wi-Fi profile and AP.")


def save_preference(iface, profiles, ap):
    # Stage a new clone in memory. NetworkManager handles any credentials.
    # Keep the old preference until the replacement has actually connected.
    base, previous = profiles.base, profiles.preferred
    pairs = read_preferences()
    if resolve_profiles(base, setting(base, "802-11-wireless.ssid"), True) != profiles:
        raise Error("Wi-Fi settings changed during the test. No preference saved.")
    check_profile(iface, base)
    staging = "wifi-pick-" + uuidlib.uuid4().hex
    new = None
    try:
        nm("connection", "clone", "--temporary", "uuid", base, staging)
        candidate = nm("-g", "connection.uuid", "connection", "show", "id", staging)
        if candidate in (base, previous) or str(uuidlib.UUID(candidate)) != candidate:
            raise Error("Cannot identify the new Wi-Fi profile.")
        new = candidate
        nm("connection", "modify", "--temporary", "uuid", new,
           "connection.autoconnect", "no", "802-11-wireless.band", "",
           "802-11-wireless.channel", "", "802-11-wireless.bssid", ap.bssid)
        activate(iface, base, new, ap)
        nm("connection", "modify", "uuid", new,
           "connection.id", profiles.name, "connection.autoconnect", "yes",
           "connection.autoconnect-priority", str(profiles.priority),
           "connection.autoconnect-retries", "1")
        if setting(new, "802-11-wireless.bssid").upper() != ap.bssid:
            raise Error("Could not verify the saved access point.")
        verify_sample(iface, new, ap, "while saving")
        write_preferences({**pairs, base: new})
        if previous:
            try:
                nm("connection", "delete", "uuid", previous)
            except BaseException:
                # A timeout can arrive after NetworkManager finished deletion.
                if previous in inventory():
                    write_preferences(pairs)
                    raise
    except BaseException:
        if new:
            nm("connection", "delete", "uuid", new)
        raise
    print(f"Saved and connected to {profiles.name!r} on {ap.label()}.")
    print("The original profile remains available. Use wifi-pick restore to undo.")


def restore_roaming(iface, active, profiles):
    # Re-activate without an AP argument to clear even a temporary session lock.
    activate(iface, active, profiles.base)
    if profiles.preferred:
        pairs = read_preferences()
        nm("connection", "delete", "uuid", profiles.preferred)
        pairs.pop(profiles.base, None)
        write_preferences(pairs)
    print("Normal roaming restored on the original Wi-Fi profile.")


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
    elif url == DEFAULT_URL and (status != "206" or (not partial and size != LIMIT)):
        # The mirror file is larger than LIMIT. A 200 page may be a browser challenge.
        result.note = "Expected a 5 MB range from the mirror. Try another --url."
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


@dataclass(frozen=True)
class Finalist:
    ap: AP
    usable: int
    median_speed: float
    worst_ping: float | None
    mean_loss: float | None
    score: float

    def row(self):
        ping = "—" if self.worst_ping is None else f"{self.worst_ping:.1f}"
        loss = "—" if self.mean_loss is None else f"{self.mean_loss:.1f}%"
        return (f"{self.ap.label()}  {self.usable}/3  {self.median_speed:>9.2f}"
                f"  {ping:>8}  {loss:>6}  {self.score:>7.2f}")


def score_finalist(samples, use_ping):
    # Each attempt contributes at most one third of the total weight.
    # A failed download gets no credit, even when gateway pings succeeded.
    speeds = [r.speed for r in samples if r.speed is not None]
    pings = [r.rtt for r in samples if r.rtt is not None]
    losses = [r.loss for r in samples if r.loss is not None]
    weight = 0.0
    for r in samples:
        if r.speed is None:
            continue
        if not use_ping:
            weight += 1
        elif r.rtt is not None:
            delivery = 1 - (r.loss or 0) / 100
            weight += delivery * GATEWAY_TARGET_MS / max(GATEWAY_TARGET_MS, r.rtt)
    speed = median(speeds)
    return Finalist(samples[0].ap, len(speeds), speed, max(pings, default=None),
                    mean(losses) if losses else None, speed * weight / len(samples))


def select_preference(iface, uuid, first, url):
    samples = {r.ap: [r] for r in first}
    order = list(samples)
    for number in (2, 3):
        print(f"\nFinalists · sample {number}/3", flush=True)
        for result in run_round(iface, uuid, order, url):
            samples[result.ap].append(result)
        order.reverse()  # Start the last round on the AP we just tested.

    use_ping = any(r.speed is not None and r.rtt is not None
                   for group in samples.values() for r in group)
    scores = [score_finalist(group, use_ping) for group in samples.values()]
    scores.sort(key=lambda f: (f.score, f.usable), reverse=True)
    print("\nChannel / access point      OK  Med. Mbps  Worst ms    Loss    Score")
    for finalist in scores:
        print(finalist.row())
    if use_ping:
        print(f"Packet loss and gateway pings above {GATEWAY_TARGET_MS} ms reduce the score.")
    else:
        print("No gateway replies for usable downloads. Scoring download results only.")
    if any(f.usable < 2 for f in scores):
        raise Error("Need two usable downloads per finalist. Preference unchanged.")
    winner = scores[0]
    print(f"Selected {winner.ap.label()} by score ({winner.score:.2f}).")
    return winner.ap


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
    print("[S] Save best AP (3 samples per finalist)    [R] Restore normal roaming")
    print("Enter a row number to connect directly. Switching may interrupt calls or SSH.")
    while True:
        key = input("Choose T, B, C, S, R, a row number, or Enter to quit > ").strip().lower()
        if key in ("", "q"):
            return "quit", None
        if key in ("t", "b", "c", "s", "r"):
            return {"t": "choose", "b": "best", "c": "current",
                    "s": "save", "r": "restore"}[key], None
        if key.isdecimal() and 1 <= int(key) <= len(aps):
            return "connect", aps[int(key) - 1]


def run_round(iface, uuid, aps, url):
    results = []
    for i, ap in enumerate(aps, 1):
        print(f"[{i}/{len(aps)}] Testing {ap.label()}...", flush=True)
        try:
            if len(aps) > 1:
                join(iface, uuid, ap)
            try:
                result = measure(iface, uuid, ap, url)
            except Roamed as exc:
                if len(aps) == 1:
                    raise  # Current-only checks must never reconnect.
                print(f"  {exc} Retrying {ap.label()} once...", flush=True)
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
    return results


def choose_target(iface, uuid, aps, url, mode):
    valid = ranked(run_round(iface, uuid, aps, url))
    if not valid:
        raise Error("No usable downloads. Try another --url or rerun the test.")
    if len(aps) > 1:
        label = "Fastest measured" if len(valid) >= 2 else "Only usable download"
        print(f"\n{label}  {valid[0].ap.label()}  ({valid[0].speed:.2f} Mbps)")
    if mode == "test" or len(aps) == 1:
        return None
    winner = valid[0].ap
    if mode in ("best", "save"):
        if len(valid) < 2:
            raise Error("Need two usable samples for automatic selection.")
        if mode == "save":
            return select_preference(iface, uuid, valid[:2], url)
        return winner
    key = input("B to join this AP, row number to pick, Enter to return > ").strip().lower()
    if key == "b":
        return winner
    if key.isdecimal() and 1 <= int(key) <= len(aps):
        return aps[int(key) - 1]
    return None


def compare(iface, active, profiles, aps, url, mode, target):
    # Test through the unrestricted profile even if we started on the saved AP.
    base = profiles.base
    revert = mode == "connect" or len(aps) > 1
    try:
        if base != active:
            activate(iface, active, base)
        if mode != "connect":
            target = choose_target(iface, base, aps, url, mode)
            if not target:
                return
        if mode == "save":
            save_preference(iface, profiles, target)
        else:
            join(iface, base, target)
            print(f"Connected to {target.label()}. Saved preferences unchanged.")
        revert = False
    finally:
        if revert:
            if active == base:
                restore(iface, base, aps[0])
            elif profile(iface) != active:
                activate(iface, base, active, aps[0])
                print(f"Back on {aps[0].label()}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        "Open the menu with wifi-pick. 'list' scans, 'current' tests without "
        "switching, 'test' compares then returns, 'best' joins the fastest, "
        "'save' scores the top two on three samples each, 'restore' removes "
        "the preference and resumes roaming, and 'connect BSSID' selects one AP. "
        "Switching can interrupt calls or SSH."))
    parser.add_argument("action", nargs="?", default="menu",
                        choices=("menu", "list", "current", "test", "best", "save", "restore", "connect"))
    parser.add_argument("bssid", nargs="?", help="access point address for connect")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--top", type=int, default=4, metavar="N",
                       help="test N APs including current, preferring distinct channels (default 4)")
    group.add_argument("--all", action="store_true", help="test all APs on this Wi-Fi")
    parser.add_argument("--interface", help="Wi-Fi adapter to use")
    parser.add_argument("--url", default=DEFAULT_URL,
                       help=f"HTTP(S) test file, up to 5 MB per attempt (default {urlsplit(DEFAULT_URL).hostname})")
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
    if mode not in ("connect", "restore"):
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
    if mode == "save" and count < 2:
        raise Error("Saving needs at least two visible APs. Preference unchanged.")
    if linked(iface) != aps[0].bssid or profile(iface) != uuid:
        raise Error("Wi-Fi changed since the scan. Run again for a fresh list.")
    if mode in ("connect", "restore") or count > 1:
        profiles = resolve_profiles(uuid, ssid, mode == "save")
        print("Switching access points may briefly interrupt Wi-Fi.", flush=True)
        if mode == "restore":
            restore_roaming(iface, uuid, profiles)
            return
        if mode == "save":
            print(f"Scoring the top two over three samples each for {profiles.name!r}.")
    else:
        profiles = Profiles(uuid, "", None, 0)
    compare(iface, uuid, profiles, aps[:count], args.url, mode, target)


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
