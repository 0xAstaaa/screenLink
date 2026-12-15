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

It prints a link, a QR code and a 6-digit PIN, and opens the **host dashboard**
(`http://127.0.0.1:8765/host`) showing the same QR code plus the devices connected.

On the **second laptop**, scan the QR code or open the link in a browser (Chrome, Firefox, Edge or Safari).
Even simpler: type **`http://screenlink.local:8765`** and enter the PIN, with no IP address needed.
Click **Full screen**. That's it.

Both laptops must be on the same network. On Windows, allow Python through the firewall
when asked (for private networks).

### Options

| Option | What it does |
|---|---|
| `--list-monitors` | Show the monitors the host can share |
| `--monitor N` | Share monitor N by default (default: the last one, usually the virtual one) |
| `--allow-input` | Give every new receiver mouse and keyboard control. Without it, you allow devices one by one on the dashboard |
| `--clipboard` | Sync copied text both ways between the laptops (Linux hosts need `xclip`, or `wl-clipboard` on Wayland) |
| `--fps 60` / `--quality 75` / `--max-width 1920` | Default limits (each receiver can change them in its Settings panel) |
| `--no-adaptive` | Keep quality fixed instead of lowering it on a slow network |
| `--no-browser` | Don't open the host dashboard on start |
| `--https` | Encrypt the connection (self-signed certificate, see below). Also needed for H.264 video |
| `--codec auto` | `auto`: H.264 video when the receiver supports it, else JPEG tiles. `jpeg`: always JPEG tiles |
| `--encoder auto` | H.264 encoder: `nvenc` (NVIDIA), `qsv` (Intel), `amf` (AMD), `videotoolbox` (Mac), `x264` (software). `auto` picks the first that works |
| `--name desk` | Network name, so receivers open `http://desk.local:8765` (default: `screenlink`) |
| `--no-mdns` | Don't announce the `.local` name on the network |
| `--pin 123456` | Use a fixed PIN instead of a random one |
| `--capture auto` | Screen capture: `portal` (Wayland, through PipeWire) or `x11` (mss: Windows, macOS, X11). `auto` picks `portal` on Wayland |
| `--webrtc` | Offer WebRTC (UDP) video, smoother on busy Wi-Fi. Receivers fall back to the WebSocket by themselves |
| `--audio` | Stream this laptop's sound. Receivers switch it on with the 🔇 button |
| `--audio-device NAME` | Record a specific device instead of the speakers (needed on macOS, e.g. `"BlackHole 2ch"`) |
| `--tray` | Run with an icon in the system tray instead of a terminal: PIN, dashboard, copy link, new PIN, pause, quit |
| `--files` | Send files between the laptops: drag onto the receiver's screen, or **Send file** on the dashboard |
| `--downloads DIR` | Where received files are saved (default: `Downloads/ScreenLink`) |
| `--forget-devices` | Stop trusting every remembered device, so they need the PIN again |
| `--source test` | Stream an animated test pattern, so you can try it without any setup |

To use **several** laptops, open the link on each one and pick a different monitor.

## Features

- **H.264 video** (with `--https`): the screen is sent as real video, using your GPU's encoder
  (NVIDIA, Intel, AMD or Apple) when available and x264 otherwise, and decoded by the browser's
  hardware decoder. A scrolling 1080p terminal needs about **0.25 Mb/s instead of about 9.6 Mb/s** with JPEG tiles.
- **WebRTC** (`--webrtc`): the picture can travel over UDP instead of the WebSocket. On busy or lossy Wi-Fi a
  lost packet then costs a small glitch instead of freezing everything behind it (which is what TCP does).
  Works on plain http pages too. If WebRTC can't connect within a few seconds, the receiver quietly goes back
  to the WebSocket. Settings → *Connection* turns it off per device.
- **Fast updates without H.264:** only the parts of the screen that changed are sent as JPEG tiles.
  Typing uses about 20× less bandwidth than sending whole frames.
- **Smooth cursor:** the pointer has its own 100 Hz channel, so it glides onto the second screen
  even while the picture is updating.
- **Adaptive quality:** on a slow network the picture gets softer instead of lagging behind, and when
  the screen is still a sharp version is sent automatically.
- **Receiver settings:** *Smooth*, *Balanced* and *Sharp* modes, or set quality, frame rate and resolution yourself.
  Choices are remembered per device.
- **Live stats:** frame rate, bandwidth, round-trip time and current quality in the toolbar.
- **Instant monitor switching** without reconnecting. If the connection drops, the last picture stays
  on screen (dimmed) and the receiver reconnects by itself.
- **Sound** (`--audio`): what the main laptop plays comes out of the receiver. Opus (about 100 kb/s) on secure
  pages, uncompressed PCM otherwise. It's kept about 60 ms behind real time and catches up after hiccups.
  Windows and Linux record the speakers directly. macOS can't, so install the free
  [BlackHole](https://github.com/ExistentialAudio/BlackHole) driver and pass `--audio-device "BlackHole 2ch"`.
  If the main laptop can't record its sound, the receiver shows why in a message instead of staying silent.
- **Tray app** (`--tray`): ScreenLink lives in the system tray (Windows, macOS, Linux) with the PIN, *Open dashboard*,
  *Copy connection link*, *New PIN*, *Pause sharing* and *Quit*, and pops up a notification when a device connects.
- **Pause sharing** from the tray or the dashboard: receivers keep the last picture with a "paused" badge
  until you resume, without disconnecting.
- **File transfer** (`--files`): drag files onto the receiver's screen (or use *Send files* in Settings) and they're
  saved on the main laptop. Use **Send file** next to a device on the dashboard to send one the other way, and it
  pops up on the receiver with a **Download** button. Names are cleaned up and nothing is ever overwritten.
- **Trusted devices:** tick *Remember this device* once and that laptop reconnects without the PIN, even after
  the host restarts. The dashboard lists trusted devices with a **Forget** button.
- **Host dashboard:** QR code, PIN, a **New PIN** button, and every connected device with its
  frame rate and bandwidth, plus a **Disconnect** button.
- **Clipboard sync** (`--clipboard`): text you copy on the main laptop lands on the receiver's clipboard,
  and **Ctrl+V** on the receiver pastes the receiver's clipboard on the main laptop. The Settings panel has
  a shared clipboard box too, for phones and browsers that block clipboard access.
- **Mac ⇄ PC shortcuts:** with a Mac on one side and Windows/Linux on the other, ⌘C/⌘V/⌘Z become Ctrl+C/V/Z
  (and the other way round), so shortcuts do what you expect. In full screen on Chrome/Edge, system shortcuts such as
  Alt+Tab go to the main laptop too. Can be turned off in Settings.
- **Remote control:** mouse, wheel and keyboard, plus "type text" for tablets and phones. Control is per device:
  a receiver taps **Ask to control** in Settings, and you click **Allow** (or later **Revoke**) next to it on the dashboard.
  `--allow-input` gives it to every device straight away.
- **Touch and zoom:** pinch to zoom and drag to pan on tablets and phones, Ctrl/⌘ + scroll to zoom with a mouse.
  Tap to click, long-press to right-click.
- **Identify:** flash each receiver's monitor number on screen, handy when several laptops are connected.
- **Live monitor map** on the dashboard: your real monitor layout with live thumbnails and who is watching which screen.
- **Connection bars** in the toolbar show at a glance how good the link is.
- **No IP addresses:** the host announces itself as `screenlink.local` (mDNS/Bonjour).
- **Encrypted mode** with `--https`.
- Full screen after connecting, screen kept awake while viewing, installable as an app on phones and tablets.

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
ScreenLink captures Wayland screens through the desktop's screen-sharing portal and PipeWire, automatically when it
runs in a Wayland session. The first time, your desktop asks which screens to share (pick all of them). The choice
is remembered on desktops that support it. You need GStreamer's PipeWire plugin:
`sudo apt install gstreamer1.0-pipewire` (Debian/Ubuntu) or `sudo dnf install pipewire-gstreamer` (Fedora).

**No driver?** An HDMI "dummy plug" (a few dollars) makes any OS think a real monitor is connected.

## How it works

- `screenlink/capture.py` grabs the chosen monitor with `mss`. On Wayland, `screenlink/wayland.py` asks the
  xdg-desktop-portal ScreenCast API (over D-Bus, with jeepney) for a PipeWire stream per monitor and reads raw frames
  from GStreamer's `pipewiresrc`. The portal draws the pointer into the stream, so the cursor overlay is turned off.
- `screenlink/video.py` encodes H.264 with PyAV (FFmpeg): constrained baseline, no B-frames, zero-latency
  settings, keyframes on demand. It probes hardware encoders and falls back to x264. The receiver decodes
  with WebCodecs. Browsers only offer WebCodecs on secure pages, which is why H.264 needs `--https`.
  Without it the receiver automatically uses JPEG tiles.
- `screenlink/encoder.py` (JPEG tiles) compares each frame with the previous one in 64×64 tiles (with numpy),
  merges the changed tiles into rectangles and JPEG-encodes only those. If most of the screen
  changed it sends one full frame instead.
- `screenlink/protocol.py` defines the binary update format: a small header, then the rectangles.
- `screenlink/server.py` is an `aiohttp` server. Each receiver authenticates with the PIN over
  a WebSocket, then gets updates. Flow control allows at most 2 updates in flight: on a slow link
  the host waits and captures a fresher frame instead of queueing old ones, so lag never builds up.
- The cursor position is sent separately (capture usually leaves out the pointer) and drawn by the receiver.
- `screenlink/webrtc.py` (with `--webrtc`) answers a WebRTC offer that arrives on the WebSocket, using aiortc, and
  streams the monitor as a video track over UDP. Only host candidates are used (no STUN server), since both
  laptops share a network. The receiver draws the video onto the same canvas, so zoom and input work unchanged.
- `screenlink/dashboard.py` serves the host dashboard, only to the host machine itself.
- `screenlink/discovery.py` announces `NAME.local` with mDNS. `screenlink/tls.py` creates the `--https` certificate.
- `screenlink/clipboard.py` reads and writes the host clipboard (Win32 API, `pbcopy`/`pbpaste`,
  `xclip`/`xsel` or `wl-clipboard`). With `--clipboard` the host checks it twice a second and sends new text to receivers.
- `screenlink/input_control.py` replays the receiver's mouse and keyboard events with `pynput`
  (only with `--allow-input`).
- `screenlink/web/` is the receiver: plain HTML/JS, with nothing to install.

## Security notes

- The PIN is random for each run. 5 wrong guesses lock that IP out for 30 seconds.
- A remembered device gets a random 256-bit token. The host stores only its SHA-256 hash (in `devices.json`
  in the ScreenLink settings folder). **Forget** on the dashboard, or `--forget-devices`, revokes it at once.
  A wrong token counts as a wrong PIN for the lockout.
- The PIN in a QR link sits in the URL `#fragment`, which browsers never send to servers or proxies.
- The host dashboard only answers requests from the host machine itself, with a local `Host` header
  (this blocks DNS rebinding). Its buttons also require a custom header, so other websites can't trigger them.
- Clipboard sync is **off** unless you start the host with `--clipboard`, since anything you copy
  (passwords included) is sent to every connected receiver.
- File transfer is **off** unless you start the host with `--files`. Uploads need the connection's own secret key,
  and offered files can only be downloaded by the device they were sent to, for 15 minutes.
- By default traffic is **unencrypted HTTP**, so use it only on networks you trust (home, your own hotspot).
- With **`--https`**, everything is encrypted. ScreenLink creates a self-signed certificate once and
  reuses it, so browsers warn the first time ("Your connection is not private"). The host prints the
  certificate's SHA-256 fingerprint (also shown on the dashboard's 🔒 badge): if it matches what the
  browser shows, it's safe to continue. HTTPS also unlocks browser features that need a secure page,
  such as keeping the screen awake.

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
- [x] Changed-region updates, adaptive quality, 100 Hz cursor, host dashboard, receiver settings
- [x] H.264 video with hardware encoders (NVENC, Quick Sync, AMF, VideoToolbox) and x264
- [x] WebRTC transport (UDP) for even lower latency on busy Wi-Fi
- [x] HTTPS with a self-signed certificate and fingerprint check (`--https`)
- [x] Auto-discovery (mDNS): open `screenlink.local` instead of an IP address
- [x] Touch gestures, zoom/pan, identify monitors, live monitor map, connection bars
- [x] Single-file executables (PyInstaller, built on release)
- [x] Wayland capture via PipeWire
- [ ] macOS virtual display
- [x] Clipboard sync between the laptops (text)
- [x] Audio streaming
- [x] Tray app
