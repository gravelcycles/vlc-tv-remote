# VLC TV Remote (macOS)

A lightweight, zero-dependency, dark-mode phone remote for controlling **VLC** and **macOS system volume** from your couch over local Wi-Fi—no phone app or login popup required.

## Features
- **No sign-in screen on your phone:** Runs locally on your Mac and reads your VLC HTTP password directly from `~/Library/Preferences/org.videolan.vlc/vlcrc`.
- **Playback:** Huge Play/Pause button, ±10s skip, scrubbable timeline, Fullscreen toggle, and one-tap **Open VLC** if VLC isn't running.
- **Volume:** Switch between **VLC volume** (0–200%) and **Mac system volume** (0–100%), with large tap-or-hold `−`/`+` buttons, Mute, and slider.
- **Subtitles & Audio Tracks:** One-tap Subtitles On/Off + track picker (and an Audio Track picker when a video has multiple audio languages).
- **Live Sound Modes:** Instant **Normal**, **Dialogue**, and **Night** presets using VLC's live 10-band Equalizer (plus **Bass** and **Voice** fine-tuning sliders) to tame booming action scenes and boost speech.
- **Compressor Status Badge:** Automatically detects and shows when VLC's Dynamic Range Compressor filter is enabled.
- **Dual-stack & Home Screen ready:** Listens on both IPv4 and IPv6, advertises via Bonjour (`dns-sd`), and supports iOS **Share → Add to Home Screen**.

---

## Prerequisites (One-time VLC setup)

Enable VLC's built-in HTTP interface in `~/Library/Preferences/org.videolan.vlc/vlcrc` (quit VLC first, edit, then reopen):

```ini
extraintf=http
http-password=yourpassword
```

*(Or in VLC: **Settings → Show All → Interface → Main interfaces** → enter `http` in **Extra interface modules**, then under **Main interfaces → Lua → Lua HTTP** set a **Password**, save, and restart VLC.)*

### Optional: Movie-Night Dynamic Range Compressor
To automatically push loud explosions downward while keeping quiet dialogue clear, add these settings to `~/Library/Preferences/org.videolan.vlc/vlcrc` (with VLC quit first):

```ini
audio-filter=compressor

[compressor]
compressor-rms-peak=0.100000
compressor-attack=50.000000
compressor-release=250.000000
compressor-threshold=-20.000000
compressor-ratio=6.000000
compressor-knee=5.000000
compressor-makeup-gain=8.000000
```

---

## Auto-start on login (macOS LaunchAgent)

Install it as a silent background service (copies to `~/.local/share/tv-remote` and registers `~/Library/LaunchAgents/com.local.tv-remote.plist`):

```sh
./install.sh
```

To stop and uninstall later:

```sh
~/.local/share/tv-remote/uninstall.sh
```

## Run manually

Double-click `start.command` in Finder, or run:

```sh
python3 server.py
```

Then open the link printed in the terminal on your phone (e.g. `http://your-mac.local:8765` or `http://<your-mac-ip>:8765`).

> **Tip:** In iPhone Safari, tap **Share → Add to Home Screen** to save it as a full-screen remote icon. If your router blocks `.local` (mDNS) between Wi-Fi clients, use your Mac's LAN IP directly (and optionally set a manual DHCP address in macOS Network settings so the IP never changes).
