# ScreenLink

[![CI](https://github.com/0xAstaaa/screenLink/actions/workflows/ci.yml/badge.svg)](https://github.com/0xAstaaa/screenLink/actions/workflows/ci.yml)

Use another laptop as an extra screen for your main laptop over Wi-Fi.
The second laptop can run **any OS**: it only needs a web browser.

```
 MAIN LAPTOP (host)                          SECOND LAPTOP (receiver)
 python -m screenlink                        open the link / scan the QR
 ┌──────────────────────────┐   JPEG frames  ┌─────────────────────────┐
 │ capture a monitor        │ ─────────────▶ │ browser draws it        │
 │ show URL + QR + PIN      │ ◀───────────── │ mouse / keyboard (opt.) │
 └──────────────────────────┘     input      └─────────────────────────┘
```

## Quick start

On the **main laptop** (Windows, Linux or macOS, Python 3.10+):

```bash
pip install -r requirements.txt
python -m screenlink
```

It prints a link like `http://192.168.1.20:8765/#pin=482913`, a QR code and a 6-digit PIN.

On the **second laptop**, open that link in a browser (Chrome, Firefox, Edge or Safari),
or open `http://<main-laptop-ip>:8765` and type the PIN. Click **Full screen**. That's it.

Both laptops must be on the same network. On Windows, allow Python through the firewall
when asked (for private networks).

### Options

| Option | What it does |
|---|---|
| `--list-monitors` | Show the monitors the host can share |
| `--monitor N` | Share monitor N by default (default: the last one, usually the virtual one) |
| `--allow-input` | Let the second laptop control the mouse and keyboard on its screen |
| `--fps 30` / `--quality 70` / `--max-width 1920` | Trade smoothness and sharpness for bandwidth |
| `--pin 123456` | Use a fixed PIN instead of a random one |
| `--source test` | Stream an animated test pattern, so you can try it without any setup |

The receiver can also switch monitors from its toolbar.
To use **several** laptops, open the link on each one and pick a different monitor.

## Making it an *extended* screen (not a mirror)

ScreenLink streams whichever monitor you pick. To get an *extra* screen, the main laptop
has to believe a second monitor is plugged in. Create a **virtual monitor** first:

**Windows 10/11:** install an Indirect Display Driver, for example the open-source
[Virtual Display Driver](https://github.com/VirtualDrivers/Virtual-Display-Driver).
Then go to *Settings → System → Display*, choose **Extend these displays**, and arrange the new
monitor where your second laptop sits. Run `python -m screenlink --list-monitors` to find its number.

**Linux (X11):** `./scripts/linux-virtual-display.sh add 1920 1080`
(needs a driver with a `VIRTUAL` output; the script explains the options if there isn't one).

**Linux (Wayland):** use your desktop's own virtual-monitor feature
(KDE: `krfb-virtualmonitor`; GNOME 46+: a headless virtual monitor through the remote-desktop portal).
Note that `mss` capture is X11-only today, so Wayland hosts need XWayland or a PipeWire capture backend, which is on the roadmap.

**No driver?** An HDMI "dummy plug" (a few dollars) makes any OS think a real monitor is connected.

## How it works

- `screenlink/capture.py` grabs the chosen monitor with `mss` and encodes it as JPEG.
  Unchanged frames are skipped, so a still screen uses almost no bandwidth.
- `screenlink/server.py` is an `aiohttp` server. Each receiver authenticates with the PIN over
  a WebSocket, then gets frames. Flow control allows at most 2 frames in flight:
  on a slow link it drops frames instead of building up lag.
- The host sends the cursor position separately, and the receiver draws it, because screen
  capture usually leaves out the pointer.
- `screenlink/input_control.py` replays the receiver's mouse and keyboard events with `pynput`
  (only with `--allow-input`).
- `screenlink/web/` is the receiver: plain HTML/JS, with nothing to install.

## Security notes

- The PIN is random for each run. 5 wrong guesses lock that IP out for 30 seconds.
- The PIN in a QR link sits in the URL `#fragment`, which browsers never send to servers or proxies.
- Traffic is **unencrypted HTTP**, so use it only on networks you trust (home, your own hotspot).
  HTTPS/WebRTC is on the roadmap.

## Development

```bash
pip install -e ".[dev]"
ruff check .
python -m pytest
python -m screenlink --source test   # no real screen needed
```

CI (`.github/workflows/ci.yml`) runs lint and tests on Windows, Linux and macOS for every push
and pull request. Pushing a tag like `v0.2.0` runs `.github/workflows/release.yml`, which builds
standalone executables for all three OSes and attaches them to a GitHub Release.
See [CONTRIBUTING.md](.github/CONTRIBUTING.md).

## Roadmap

- [x] MVP: JPEG over WebSocket, PIN/QR pairing, cursor overlay, remote input, multiple receivers
- [ ] H.264 hardware encoding + WebRTC for lower latency and bandwidth
- [ ] HTTPS with a self-signed certificate and fingerprint shown in the QR
- [ ] Wayland capture via PipeWire, macOS virtual display
- [ ] Auto-discovery (mDNS) so receivers find the host without typing an IP
- [x] Single-file executables (PyInstaller, built on release)
- [ ] Tray app
