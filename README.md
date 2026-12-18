# Wi-Fi Pick

Compare access points on the same Wi-Fi network. Connect to the fastest
download for this session or save a preference based on repeated speed,
latency and packet loss measurements. Wi-Fi Pick runs in a Linux terminal
and uses your existing NetworkManager connection.

## Quick start

You need Python 3.10 or newer, NetworkManager (`nmcli`), `iw`, `ping` and `curl`.
Connect to Wi-Fi first. Run the following as your regular user to list access
points and test the current connection without requesting a switch.

```sh
git clone https://github.com/LueApp/wifi-pick.git
cd wifi-pick
./wifi_pick.py list
./wifi_pick.py current
```

Run `./wifi_pick.py` to open the menu. To install the command and optional
desktop launcher for your account, run these commands from the checkout.

```sh
install -Dm755 wifi_pick.py "$HOME/.local/bin/wifi-pick"
install -Dm644 wifi-pick.desktop "$HOME/.local/share/applications/wifi-pick.desktop"
```

The command and launcher expect `~/.local/bin` on your session's `PATH`.
You can also run `~/.local/bin/wifi-pick` directly.

To update an installation made with these commands, run `git pull --ff-only origin main`
in the checkout and repeat the two `install` commands. If you run the script
directly or your command is a symlink to the checkout, pulling is enough.

## Choose an access point

Open **Wi-Fi Pick** from the applications menu or run `wifi-pick` in a terminal.
It lists access points that advertise the same Wi-Fi name as your current connection.
The first row is your current access point. Each radio has an address called a
BSSID. Multiple radios can share a channel, so you select a radio by its row.

| Key | Action |
| --- | --- |
| **C** | Check the current connection without asking Wi-Fi to switch. |
| **T** | Test up to four access points. After the results, press **B** for the fastest, enter a row number, or press Enter to return to the original one. |
| **B** | Test and join the fastest measured access point for this session. Requires at least two usable measurements. |
| **S** | Score the two fastest access points over three samples each. Save and connect to the higher-scoring radio. |
| **R** | Reconnect with the original profile and remove the preference saved by Wi-Fi Pick for this network. |
| **Row number** | Connect directly to that access point without testing. |
| **Enter** | Quit from the opening menu. |

**Switching can briefly interrupt calls, downloads, or remote access.** Use C if you need to stay connected. T, B and S start with the current radio and prefer strong alternatives on different channels. On a busy network, allow about a minute for four radios. Confirmation tests and retries can take longer.

## Save a preferred access point

1. Connect normally and run `wifi-pick save` or select **S**. Keep the original profile's autoconnect enabled. The first comparison selects the two fastest radios. Each gets two more tests, giving three samples per finalist. Each finalist needs at least two usable downloads. If either falls short, Wi-Fi Pick leaves the saved preference alone and tries to return to your starting connection.
2. Wi-Fi Pick asks NetworkManager to clone the original profile, connect to the highest-scoring BSSID and verify the association before saving a profile named `<original>-Best`. The preferred profile follows the radio if its channel changes. The original remains available for normal roaming.
3. Check the active profile with `nmcli -f NAME,DEVICE connection show --active`. Run `wifi-pick save` again from either profile after moving desks or if the network slows down. The comparison uses the original profile and replaces the old preference only after the new one connects.
4. Run `wifi-pick restore` or select **R** to resume roaming. This reconnects the original profile, then removes the matching Wi-Fi Pick profile. It also clears a temporary session lock if you haven't saved a preference.

The preferred profile has an autoconnect priority 10 higher than the original (up to 999) and one automatic activation attempt before NetworkManager can try the fallback. If the radio disappears, NetworkManager can use the original profile. A slow but connected radio can stay selected. [Autoconnect priority](https://networkmanager.dev/docs/api/latest/settings-connection.html) applies when making a connection. There is no background speed monitor.

NetworkManager manages credentials and may request permission to create profiles. Wi-Fi Pick stores only the paired profile UUIDs in `$XDG_STATE_HOME/wifi-pick/profiles.json` (by default `~/.local/state/wifi-pick/profiles.json`). Use the same login to save and restore. If the record is missing or a profile was renamed, check the profiles in your Wi-Fi settings. Wi-Fi Pick will not replace an unrelated profile just because its name matches.

### How save mode scores the finalists

**S** multiplies the median usable download speed by the average weight of all three attempts. A radio can win even if the fastest download changes between rounds. The score is for comparing radios. The **Med. Mbps** column shows the measured median.

- A successful sample starts at full weight. Packet loss reduces its weight proportionally. For example, 20% loss leaves 80% of the weight.
- For an average gateway ping above 50 ms, the weight is also multiplied by `50 / ping_ms`. A 100 ms ping halves that sample's contribution. The 50 ms target is a Wi-Fi Pick default.
- A failed download or a sample without a gateway reply has zero weight. If neither finalist receives a gateway reply during any usable download, Wi-Fi Pick uses download results alone. This accommodates gateways that block ping.
- **OK** counts usable downloads, **Worst ms** shows the highest round-average ping and **Loss** shows mean reported packet loss. A tie favors more usable downloads, then the initial ranking.

## Terminal commands

| Command | Action |
| --- | --- |
| `wifi-pick list` | Scan and show candidate channels, signal and BSSIDs. |
| `wifi-pick current` | Measure only the current connection. |
| `wifi-pick test` | Compare and try to restore the original access point automatically. |
| `wifi-pick best` | Compare and join the fastest. |
| `wifi-pick save` | Score the two finalists, save a preferred profile and connect. |
| `wifi-pick restore` | Remove this network's saved preference and return to normal roaming. |
| `wifi-pick best --top 3` | Include the current radio and two alternatives. |
| `wifi-pick test --all` | Try every visible radio on the same Wi-Fi name. |
| `wifi-pick connect AA:BB:CC:DD:EE:FF` | Replace the example with a BSSID from the list to connect directly. |

If more than one Wi-Fi adapter is connected, use `--interface` with the adapter name shown by `nmcli device status`, for example `wifi-pick list --interface wlan0`.

## Download server

Wi-Fi Pick defaults to [Alibaba Cloud's Ubuntu mirror](https://developer.aliyun.com/mirror/ubuntu)
(`mirrors.aliyun.com`) for tests in mainland China. Each attempt requests the
first 5 MB of the same compressed Ubuntu package index over HTTPS. The data
is discarded. This measures the route to the mirror, which can vary by network.
Wi-Fi Pick keeps the same URL for every access point and retry, with no automatic
fallback to another site.

Use `--url` to change the destination for one run. For example, try Huawei Cloud's
mirror or use a file on a wired machine on your LAN to reduce the effect of
internet traffic.

```sh
wifi-pick current --url https://mirrors.huaweicloud.com/ubuntu/dists/noble/universe/binary-amd64/Packages.xz
wifi-pick test --url http://192.168.1.10/test.bin
```

Use a direct HTTP or HTTPS file URL with no redirects. A 5 MB file works well.
Larger files require HTTP range support.

## Reading the measurements

- **Mbps** is the effective download rate including connection setup. Higher is faster. Each attempt requests up to 5 MB over IPv4 with an eight-second limit. Four access points use up to 20 MB, or up to 40 MB including both extra rounds in save mode. Roaming retries can double those totals. Downloads go directly over the chosen adapter and bypass proxy environment variables.
- **Partial** means the time limit expired after at least 32 KiB arrived. The rate uses the actual bytes transferred. Small samples, HTTP errors, failed connections and detected changes of access point are excluded. If every test fails, the tool gives no recommendation.
- **Ping ms** and **Loss** come from six pings to the local IPv4 gateway. Lower is better. Some networks limit ping replies. **B** and **T** rank by download speed, with loss and latency breaking ties. **S** uses the repeated measurements described above.

## What happens when switching

The tool asks [NetworkManager](https://networkmanager.dev/docs/api/latest/nmcli.html) to activate a profile on a particular access point. It checks the actual BSSID using `iw`. If Wi-Fi picked another radio, the tool retries with a temporary in-memory BSSID restriction and clears that setting after activation. The active association can stay on that radio until reconnection. Only **S** saves a persistent preference. The router configuration stays unchanged.

If the laptop roams during a comparison, Wi-Fi Pick discards the interrupted measurement. It reconnects to the intended access point with the same temporary restriction and repeats both the ping and the download once. If the retry also roams, the tool skips that access point. **C** and other single-access-point checks never request a reconnection. If you switch to a different network profile, the comparison stops.

If NetworkManager gives a generic device compatibility error while selecting an access point, its scan list may have changed. Wi-Fi Pick refreshes the list once and retries only if the same radio is still visible on the same network and frequency. A missing radio gets no speed result.

If you cancel a comparison with Ctrl+C, the tool tries to restore the original access point. Closing the terminal forcefully, losing signal, or the original radio disappearing can prevent recovery. In that case reconnect from the normal Wi-Fi menu. A profile locked to a BSSID outside Wi-Fi Pick is left alone.

## Tests

Run `python3 -m unittest -v` in the checkout with Python 3.11 or newer.
The tests simulate the adapter and network commands, including switching,
roaming, failed downloads and cancellation. They make no network requests.
