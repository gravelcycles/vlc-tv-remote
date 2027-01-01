# VLC TV Remote (macOS)

A lightweight, zero-dependency, dark-mode phone remote for controlling **VLC** and **macOS** from your couch over local Wi-Fi—with a hardened security model so controls only work when VLC is open.

## Features
- **Remote tab:**
  - Huge Play/Pause button, ±10s skip, scrubbable timeline, and Fullscreen toggle
  - **VLC volume** (0–200%) and **Mac system volume** (0–100%) with tap-or-hold `−`/`+`, Mute, and slider
  - **Subtitles** On/Off toggle + track selector (and Audio Track selector when multiple audio streams exist)
  - **Live Sound Modes** (`Normal`, `Dialogue`, `Night`) via VLC's 10-band Equalizer + live **Bass** and **Voice** sliders, plus a **Compressor ON** status badge
  - **MacBook Screen Brightness** slider + one-tap `0%` / `50%` dim buttons (darkens the laptop display while watching on a TV)
  - **Sleep Mac** button with 2-tap confirmation (pauses VLC, then sleeps the Mac)
- **Movies tab:**
  - Browse and search video files strictly inside allowlisted media folders (defaults to `~/Documents/movies`)
  - One-tap **Play** directly in VLC
- **Trackpad tab:**
  - Mini touch surface (1-finger move with velocity acceleration, tap to click, double-tap, 2-finger scroll & right-click), Cursor Speed selector (`Slow` / `Normal` / `Fast`), and dedicated Left / Double / Right Click buttons
  - **Open Keyboard** drawer with voice-to-text mic button (plus native iPhone keyboard Dictation), **Send** / **Send + ↵**, and safe quick keys (`⌫`, `Space`, `↵ Enter`, `Esc`)

---

## Security Controls
- **VLC-open gate:** Every remote action (playback, volume, brightness, sleep, trackpad, and movie library) is blocked with `403 Forbidden` unless the VLC desktop app is currently running on your Mac. The server cannot launch VLC remotely.
- **Passcode unlock + signed session cookie:** Pair your phone once using your VLC HTTP password (or a custom `"pin"` in `~/.config/tv-remote/config.json`). Sessions use an `HttpOnly; SameSite=Strict` HMAC-SHA256 cookie with per-IP brute-force lockout (5 failed tries → 60s cooldown).
- **Private LAN + DNS-rebinding + CSRF defenses:** Rejects non-LAN client IPs, validates the `Host` header, enforces `Origin` / `Sec-Fetch-Site` / custom `X-Requested-With` headers on all `POST` requests, and sets strict security headers (`CSP`, `X-Frame-Options: DENY`, `nosniff`).
- **Strict media allowlist + sensitive-path denylist:** Only video files inside configured `mediaRoots` can be listed, searched, or played. Symlinks, dotfiles, `..` traversals, and an explicit denylist (`~/.config`, `~/Library`, `vlcrc`, `config.json`, `~/.ssh`, system dirs, key/config extensions, and `~`/`/` itself) are always blocked—even if `mediaRoots` is misconfigured. No user input is ever passed to a shell.
- **VLC localhost-only:** Binding VLC to `http-host=127.0.0.1` keeps VLC's own port `8080` completely off the Wi-Fi network so all traffic goes exclusively through this hardened remote.
- **Safe keyboard & trackpad helper:** `tv-remote-pad` only supports bounded mouse motion/clicks/scrolling, plain Unicode text typing (max 200 chars, no control characters), and 5 safe keys (`Return`, `Backspace`, `Escape`, `Space`, `Tab`)—**no `Cmd`/`Ctrl`/`Option` modifier chords** so shortcuts like Spotlight or Terminal cannot be triggered remotely.

---

## Setup

### 1. Enable VLC's HTTP interface (one-time)
Quit VLC, add these lines to `~/Library/Preferences/org.videolan.vlc/vlcrc`, and reopen VLC:

```ini
extraintf=http
http-host=127.0.0.1
http-password=yourpassword
```

*(Optional — Movie-Night Dynamic Range Compressor to tame loud action scenes while keeping dialogue clear:)*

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

### 2. Install as a background service (auto-starts on login)

```sh
./install.sh
```

This copies the app to `~/.local/share/tv-remote` and registers `~/Library/LaunchAgents/com.local.tv-remote.plist`. To uninstall later:

```sh
~/.local/share/tv-remote/uninstall.sh
```

*(Or run manually anytime with `python3 server.py` or by double-clicking `start.command`.)*

### 3. Optional macOS Permissions (for Trackpad & Media Folders)
- **Mini Trackpad (scoped to a tiny dedicated binary):** `./install.sh` compiles [pad.c](pad.c) into `~/.local/share/tv-remote/tv-remote-pad`—a minimal mouse-only helper listening on a `0600` local Unix socket (`~/.config/tv-remote/pad.sock`) that cannot run commands or type keys. Add **`~/.local/share/tv-remote/tv-remote-pad`** (not Python!) under **System Settings → Privacy & Security → Accessibility**.
- **Movies folder:** macOS does not restrict `~/Movies`, so putting `"mediaRoots": ["~/Movies"]` in `~/.config/tv-remote/config.json` works with zero Full Disk Access permissions. If you instead browse a TCC-protected folder like `~/Documents/movies`, grant Full Disk Access to Python or move your movies into `~/Movies`.

### 4. Configuration (`~/.config/tv-remote/config.json`)
Auto-created on first run (`chmod 600`):

```json
{
  "mediaRoots": ["~/Documents/movies"],
  "sessionSecret": "<auto-generated>",
  "pin": null
}
```

- Add more allowed folders to `"mediaRoots"` anytime (e.g. `["~/Documents/movies", "~/Movies"]`).
- Set `"pin"` to use a separate unlock passcode instead of your VLC HTTP password.
