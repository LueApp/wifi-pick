# Wi-Fi Pick

Compare access points on the same Wi-Fi network and connect to the one with
the fastest measured download. Wi-Fi Pick runs in a Linux terminal and uses
your existing NetworkManager connection.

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

## Choose an access point

Open **Wi-Fi Pick** from the applications menu or run `wifi-pick` in a terminal.
It lists access points that advertise the same Wi-Fi name as your current connection.
The first row is your current access point. Each radio has an address called a
BSSID. Multiple radios can share a channel, so you select a radio by its row.

| Key | Action |
| --- | --- |
| **C** | Check the current connection without asking Wi-Fi to switch. |
| **T** | Test up to four access points. After the results, press **B** for the fastest, enter a row number, or press Enter to return to the original one. |
| **B** | Test and join the fastest measured access point automatically. Requires at least two usable measurements. |
| **Row number** | Connect directly to that access point without testing. |
| **Enter** | Quit from the opening menu. |

**Switching can briefly interrupt calls, downloads, or remote access.** Use C if you need to stay connected. T and B start with the current radio and prefer strong alternatives on different channels. On a busy network, allow about a minute for four radios. Retries can take longer.

## Terminal commands

| Command | Action |
| --- | --- |
| `wifi-pick list` | Scan and show candidate channels, signal and BSSIDs. |
| `wifi-pick current` | Measure only the current connection. |
| `wifi-pick test` | Compare and try to restore the original access point automatically. |
| `wifi-pick best` | Compare and join the fastest. |
| `wifi-pick best --top 3` | Include the current radio and two alternatives. |
| `wifi-pick test --all` | Try every visible radio on the same Wi-Fi name. |
| `wifi-pick connect AA:BB:CC:DD:EE:FF` | Replace the example with a BSSID from the list to connect directly. |

If more than one Wi-Fi adapter is connected, use `--interface` with the adapter name shown by `nmcli device status`, for example `wifi-pick list --interface wlan0`.

## Reading the measurements

- **Mbps** is the effective download rate including connection setup. Higher is faster. Each attempt requests up to 5 MB from `speed.cloudflare.com` over IPv4 with an eight-second limit. Four access points use up to 20 MB of test data, or up to 40 MB if every download needs a retry. Downloads go directly over the chosen adapter and bypass proxy environment variables. They are discarded.
- **Partial** means the time limit expired after at least 32 KiB arrived. The rate uses the actual bytes transferred. Small samples, HTTP errors, failed connections and detected changes of access point are excluded. If every test fails, the tool gives no recommendation.
- **Ping ms** and **Loss** come from six pings to the local IPv4 gateway. Lower is better. Some networks limit ping replies. The fastest download wins, with loss and latency breaking ties. For calls, consider a low-latency row even if its download rate is a little lower.
- The internet route, test server and other traffic can affect results. For a local comparison, point the tool at a file on a wired machine on your LAN, for example `wifi-pick test --url http://192.168.1.10/test.bin`. Use a direct HTTP or HTTPS file URL with no redirects. A 5 MB file works well. Larger files require range support.

## What happens when switching

The tool asks [NetworkManager](https://networkmanager.dev/docs/api/latest/nmcli.html) to activate the current profile on a particular access point. It checks the actual BSSID using `iw`. If Wi-Fi picked another radio, the tool retries with a temporary in-memory BSSID restriction and clears that setting after activation. The active association can stay on that radio until reconnection. The tool does not save a permanent lock or change the router. The laptop may roam again.

If the laptop roams during a comparison, Wi-Fi Pick discards the interrupted measurement. It reconnects to the intended access point with the same temporary restriction and repeats both the ping and the download once. If the retry also roams, the tool skips that access point. **C** and other single-access-point checks never request a reconnection. If you switch to a different network profile, the comparison stops.

If you cancel a comparison with Ctrl+C, the tool tries to restore the original access point. Closing the terminal forcefully, losing signal, or the original radio disappearing can prevent recovery. In that case reconnect from the normal Wi-Fi menu. A profile already locked to a BSSID is left alone.

## Tests

Run `python3 -m unittest -v` in the checkout with Python 3.11 or newer.
The tests simulate the adapter and network commands, including switching,
roaming, failed downloads and cancellation. They make no network requests.
