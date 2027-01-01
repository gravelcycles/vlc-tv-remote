#!/usr/bin/env python3
"""Lightweight local web remote for VLC and macOS system volume."""

import argparse
import atexit
import base64
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
VLCRC_PATH = Path.home() / "Library" / "Preferences" / "org.videolan.vlc" / "vlcrc"
VLC_MAX_RAW_VOLUME = 512  # 256 = 100%, 512 = 200%
VLC_100_RAW_VOLUME = 256

_state_lock = threading.Lock()
_last_nonzero_vlc_raw = VLC_100_RAW_VOLUME
_media_key = None
_selected_sub_track = None  # int stream id, -1 for off, or None if not set yet
_last_active_sub_track = None
_selected_audio_track = None
_active_sound_mode = "normal"  # "normal", "dialogue", "night", "custom"

# 10 VLC EQ bands: 60Hz, 170Hz, 310Hz, 600Hz, 1kHz, 3kHz, 6kHz, 12kHz, 14kHz, 16kHz
SOUND_PRESETS = {
    "dialogue": {
        "preamp": -1.0,
        "bands": [-9.0, -7.0, -3.0, 1.0, 4.0, 5.0, 3.0, -1.0, -2.0, -3.0],
    },
    "night": {
        "preamp": -3.0,
        "bands": [-14.0, -12.0, -7.0, 0.0, 4.0, 5.0, 1.0, -4.0, -6.0, -8.0],
    },
}


def read_vlc_config():
    """Read VLC HTTP password and port from vlcrc (with env var overrides)."""
    password = os.environ.get("VLC_PASSWORD")
    port_env = os.environ.get("VLC_PORT")
    port = int(port_env) if port_env else 8080

    if VLCRC_PATH.exists():
        try:
            with VLCRC_PATH.open("r", encoding="utf-8", errors="ignore") as f:
                for raw_line in f:
                    line = raw_line.strip()
                    if not line or line.startswith("#"):
                        continue
                    if password is None and line.startswith("http-password="):
                        password = line.split("=", 1)[1]
                    elif port_env is None and line.startswith("http-port="):
                        val = line.split("=", 1)[1].strip()
                        if val.isdigit():
                            port = int(val)
        except OSError:
            pass

    return port, (password or "")


def get_local_hostname():
    """Return macOS Bonjour LocalHostName (e.g., My-MacBook)."""
    try:
        out = subprocess.check_output(
            ["scutil", "--get", "LocalHostName"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        ).strip()
        if out:
            return out
    except Exception:
        pass
    host = socket.gethostname()
    return host[:-6] if host.endswith(".local") else host


def get_lan_ip():
    """Detect the Mac's primary Wi-Fi / LAN IPv4 address."""
    for iface in ("en0", "en1"):
        try:
            out = subprocess.check_output(
                ["ipconfig", "getifaddr", iface],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2,
            ).strip()
            if out:
                return out
        except Exception:
            pass

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.168.1.1", 80))
            return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"


def vlc_request(params=None):
    """Call VLC's local HTTP JSON API and return parsed JSON or None on failure."""
    port, password = read_vlc_config()
    url = f"http://127.0.0.1:{port}/requests/status.json"
    if params:
        query = urllib.parse.urlencode(params)
        url = f"{url}?{query}"

    token = base64.b64encode(f":{password}".encode("utf-8")).decode("ascii")
    req = urllib.request.Request(url, headers={"Authorization": f"Basic {token}"})

    try:
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            raw_vol = data.get("volume")
            if isinstance(raw_vol, (int, float)) and raw_vol > 0:
                with _state_lock:
                    global _last_nonzero_vlc_raw
                    _last_nonzero_vlc_raw = int(raw_vol)
            return data, None
    except urllib.error.HTTPError as e:
        if e.code == 401:
            return None, "VLC rejected the HTTP password from vlcrc."
        return None, f"VLC returned HTTP {e.code}."
    except Exception:
        return None, "VLC is not running (or its Web interface is off)."


def get_mac_volume():
    """Read macOS system output volume and mute state."""
    try:
        out = subprocess.check_output(
            ["osascript", "-e", "get volume settings"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        ).strip()
        vol_match = re.search(r"output volume:(\d+)", out)
        mute_match = re.search(r"output muted:(true|false)", out)
        volume = int(vol_match.group(1)) if vol_match else None
        muted = (mute_match.group(1) == "true") if mute_match else False
        return {"volume": volume, "muted": muted, "available": volume is not None}
    except Exception:
        return {"volume": None, "muted": False, "available": False}


def set_mac_volume(pct=None, delta_pct=None, mute_toggle=False):
    """Adjust macOS system output volume or mute state."""
    current = get_mac_volume()
    if not current["available"]:
        return current

    if mute_toggle:
        new_muted = not current["muted"]
        flag = "with" if new_muted else "without"
        subprocess.run(
            ["osascript", "-e", f"set volume {flag} output muted"],
            stderr=subprocess.DEVNULL,
            timeout=2,
            check=False,
        )
        return get_mac_volume()

    target = current["volume"]
    if pct is not None:
        target = int(round(pct))
    elif delta_pct is not None:
        target = int(round(current["volume"] + delta_pct))

    target = max(0, min(100, target))
    if target > 0 and current["muted"]:
        script = f"set volume output volume {target} without output muted"
    else:
        script = f"set volume output volume {target}"
    subprocess.run(
        ["osascript", "-e", script],
        stderr=subprocess.DEVNULL,
        timeout=2,
        check=False,
    )
    return get_mac_volume()


def clean_title(raw_name):
    """Turn a video filename into a clean, readable title."""
    if not raw_name:
        return ""
    name = re.sub(r"\.[a-zA-Z0-9]{2,4}$", "", raw_name)
    name = re.sub(r"[._]+", " ", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name


def parse_tracks(vlc_data):
    """Extract subtitle and audio tracks from VLC's information.category."""
    category = vlc_data.get("information", {}).get("category", {})
    subtitles = []
    audio_tracks = []

    for key, info in category.items():
        if not isinstance(info, dict):
            continue
        m = re.match(r"^Stream\s+(\d+)$", key)
        if not m:
            continue
        stream_id = int(m.group(1))
        stream_type = info.get("Type", "")
        lang = (info.get("Language") or "").strip()
        desc = (info.get("Description") or "").strip()

        if desc and lang and desc.lower() != lang.lower():
            label = f"{lang} — {desc}"
        elif desc:
            label = desc
        elif lang:
            label = lang
        else:
            label = f"Track {stream_id}"

        if stream_type == "Subtitle":
            subtitles.append({"id": stream_id, "label": label})
        elif stream_type == "Audio":
            audio_tracks.append({"id": stream_id, "label": label})

    subtitles.sort(key=lambda t: t["id"])
    audio_tracks.sort(key=lambda t: t["id"])
    return subtitles, audio_tracks


def parse_equalizer_info(vlc_data):
    """Extract active equalizer bands, preamp, and compressor status."""
    filters = vlc_data.get("audiofilters") or {}
    filter_vals = [str(v).lower() for v in filters.values() if v]
    eq_enabled = "equalizer" in filter_vals
    compressor_active = "compressor" in filter_vals

    eq = vlc_data.get("equalizer")
    bands = [0.0] * 10
    preamp = 0.0
    if isinstance(eq, dict):
        if "preamp" in eq:
            try:
                preamp = float(eq["preamp"])
            except (TypeError, ValueError):
                pass
        raw_bands = eq.get("bands")
        if isinstance(raw_bands, dict):
            for k, v in raw_bands.items():
                m = re.search(r"(\d+)", str(k))
                if m:
                    idx = int(m.group(1))
                    if 0 <= idx < 10:
                        try:
                            bands[idx] = float(v)
                        except (TypeError, ValueError):
                            pass

    bass_db = round((bands[0] + bands[1]) / 2.0, 1)
    voice_db = round((bands[4] + bands[5]) / 2.0, 1)

    with _state_lock:
        mode = _active_sound_mode if eq_enabled else "normal"

    return {
        "enabled": eq_enabled,
        "mode": mode,
        "preamp": round(preamp, 1),
        "bassDb": bass_db,
        "voiceDb": voice_db,
        "compressorActive": compressor_active,
    }


def apply_eq_preset(mode):
    """Enable/disable VLC live equalizer with a preset."""
    global _active_sound_mode
    if mode == "normal":
        with _state_lock:
            _active_sound_mode = "normal"
        return vlc_request({"command": "enableeq", "val": "0"})

    preset = SOUND_PRESETS.get(mode)
    if not preset:
        return None, f"Unknown sound mode: {mode}"

    data, err = vlc_request({"command": "enableeq", "val": "1"})
    if data is None:
        return None, err

    vlc_request({"command": "preamp", "val": str(preset["preamp"])})
    for idx, val in enumerate(preset["bands"]):
        data, err = vlc_request({"command": "equalizer", "band": str(idx), "val": str(val)})

    with _state_lock:
        _active_sound_mode = mode
    return data, err


def apply_eq_tone(bass_db=None, voice_db=None):
    """Adjust bass (60/170/310Hz) or voice (1k/3k/6kHz) bands live."""
    global _active_sound_mode
    data, err = vlc_request({"command": "enableeq", "val": "1"})
    if data is None:
        return None, err

    if bass_db is not None:
        b = max(-18.0, min(10.0, float(bass_db)))
        vlc_request({"command": "equalizer", "band": "0", "val": f"{b:.1f}"})
        vlc_request({"command": "equalizer", "band": "1", "val": f"{b * 0.85:.1f}"})
        data, err = vlc_request({"command": "equalizer", "band": "2", "val": f"{b * 0.45:.1f}"})

    if voice_db is not None:
        v = max(-10.0, min(12.0, float(voice_db)))
        vlc_request({"command": "equalizer", "band": "4", "val": f"{v * 0.8:.1f}"})
        vlc_request({"command": "equalizer", "band": "5", "val": f"{v:.1f}"})
        data, err = vlc_request({"command": "equalizer", "band": "6", "val": f"{v * 0.5:.1f}"})

    with _state_lock:
        _active_sound_mode = "custom"
    return data, err


def build_status_payload(vlc_data, vlc_error, include_mac=True):
    """Combine VLC playback state and macOS volume into a clean JSON response."""
    global _media_key, _selected_sub_track, _last_active_sub_track, _selected_audio_track
    mac = get_mac_volume() if include_mac else None
    if vlc_data is None:
        return {
            "connected": False,
            "error": vlc_error,
            "state": "offline",
            "title": "",
            "time": 0,
            "length": 0,
            "fullscreen": False,
            "vlcVolume": 0,
            "vlcMuted": False,
            "subtitles": [],
            "selectedSubtitle": None,
            "audioTracks": [],
            "selectedAudio": None,
            "sound": {
                "enabled": False,
                "mode": "normal",
                "preamp": 0,
                "bassDb": 0,
                "voiceDb": 0,
                "compressorActive": False,
            },
            "mac": mac,
        }

    meta = (
        vlc_data.get("information", {})
        .get("category", {})
        .get("meta", {})
    )
    filename = meta.get("filename", "")
    title = meta.get("title") or clean_title(filename)
    raw_vol = max(0, int(vlc_data.get("volume", 0)))
    vol_pct = int(round((raw_vol / VLC_100_RAW_VOLUME) * 100))
    subtitles, audio_tracks = parse_tracks(vlc_data)
    sound = parse_equalizer_info(vlc_data)

    cur_key = (vlc_data.get("currentplid"), filename)
    with _state_lock:
        if cur_key != _media_key:
            _media_key = cur_key
            _selected_sub_track = None
            _last_active_sub_track = subtitles[0]["id"] if subtitles else None
            _selected_audio_track = audio_tracks[0]["id"] if audio_tracks else None
        elif _last_active_sub_track is None and subtitles:
            _last_active_sub_track = subtitles[0]["id"]
        sel_sub = _selected_sub_track
        sel_aud = _selected_audio_track

    return {
        "connected": True,
        "error": None,
        "state": vlc_data.get("state", "stopped"),
        "title": title,
        "time": max(0, int(vlc_data.get("time", 0))),
        "length": max(0, int(vlc_data.get("length", 0))),
        "fullscreen": bool(vlc_data.get("fullscreen", False)),
        "vlcVolume": vol_pct,
        "vlcMuted": raw_vol == 0,
        "subtitles": subtitles,
        "selectedSubtitle": sel_sub,
        "audioTracks": audio_tracks,
        "selectedAudio": sel_aud,
        "sound": sound,
        "mac": mac,
    }


ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 180 180">
  <rect width="180" height="180" rx="40" fill="#12151f"/>
  <circle cx="90" cy="90" r="56" fill="#ff8a00"/>
  <path d="M74 63 L122 90 L74 117 Z" fill="#0b0d12"/>
</svg>"""


class RemoteHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        msg = format % args
        print(f"[{self.address_string()}] {msg}", flush=True)

    def _send_bytes(self, status, content_type, body):
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", body)

    def _read_json(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(min(length, 65536))
        try:
            return json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            return {}

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path

        if path in ("/", "/index.html"):
            html = (BASE_DIR / "index.html").read_bytes()
            self._send_bytes(200, "text/html; charset=utf-8", html)
            return

        if path == "/icon.svg":
            self._send_bytes(200, "image/svg+xml", ICON_SVG.encode("utf-8"))
            return

        if path == "/manifest.json":
            manifest = {
                "name": "TV Remote",
                "short_name": "TV Remote",
                "start_url": "/",
                "display": "standalone",
                "background_color": "#0b0d12",
                "theme_color": "#0b0d12",
                "icons": [
                    {
                        "src": "/icon.svg",
                        "sizes": "any",
                        "type": "image/svg+xml",
                    }
                ],
            }
            self._send_json(200, manifest)
            return

        if path == "/api/status":
            data, err = vlc_request()
            self._send_json(200, build_status_payload(data, err, include_mac=True))
            return

        self._send_json(404, {"error": "Not found"})

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        body = self._read_json()

        if path == "/api/vlc/toggle":
            cur, err = vlc_request()
            if cur is None:
                self._send_json(200, build_status_payload(None, err, include_mac=False))
                return
            cmd = "pl_play" if cur.get("state") == "stopped" else "pl_pause"
            data, err = vlc_request({"command": cmd})
            self._send_json(200, build_status_payload(data, err, include_mac=False))
            return

        if path == "/api/vlc/seek":
            if "delta" in body:
                delta = int(body["delta"])
                val = f"+{delta}s" if delta >= 0 else f"{delta}s"
            elif "time" in body:
                val = str(max(0, int(body["time"])))
            else:
                self._send_json(400, {"error": "Missing delta or time"})
                return
            data, err = vlc_request({"command": "seek", "val": val})
            self._send_json(200, build_status_payload(data, err, include_mac=False))
            return

        if path == "/api/vlc/volume":
            cur, err = vlc_request()
            if cur is None:
                self._send_json(200, build_status_payload(None, err, include_mac=False))
                return

            cur_raw = max(0, int(cur.get("volume", 0)))
            if body.get("muteToggle"):
                if cur_raw > 0:
                    with _state_lock:
                        global _last_nonzero_vlc_raw
                        _last_nonzero_vlc_raw = cur_raw
                    target_raw = 0
                else:
                    with _state_lock:
                        target_raw = _last_nonzero_vlc_raw or VLC_100_RAW_VOLUME
            elif "pct" in body:
                pct = max(0, min(200, float(body["pct"])))
                target_raw = int(round((pct / 100.0) * VLC_100_RAW_VOLUME))
            elif "deltaPct" in body:
                cur_pct = (cur_raw / VLC_100_RAW_VOLUME) * 100.0
                new_pct = max(0, min(200, cur_pct + float(body["deltaPct"])))
                target_raw = int(round((new_pct / 100.0) * VLC_100_RAW_VOLUME))
            else:
                self._send_json(400, {"error": "Missing volume parameter"})
                return

            target_raw = max(0, min(VLC_MAX_RAW_VOLUME, target_raw))
            data, err = vlc_request({"command": "volume", "val": str(target_raw)})
            self._send_json(200, build_status_payload(data, err, include_mac=False))
            return

        if path == "/api/vlc/fullscreen":
            data, err = vlc_request({"command": "fullscreen"})
            self._send_json(200, build_status_payload(data, err, include_mac=False))
            return

        if path == "/api/vlc/subtitle":
            global _selected_sub_track, _last_active_sub_track
            cur, err = vlc_request()
            if cur is None:
                self._send_json(200, build_status_payload(None, err, include_mac=False))
                return
            subtitles, _ = parse_tracks(cur)

            if body.get("toggle"):
                with _state_lock:
                    if _selected_sub_track == -1:
                        target = _last_active_sub_track
                        if target is None and subtitles:
                            target = subtitles[0]["id"]
                        target = -1 if target is None else target
                    else:
                        target = -1
            elif "track" in body:
                target = int(body["track"])
            else:
                self._send_json(400, {"error": "Missing track or toggle"})
                return

            data, err = vlc_request({"command": "subtitle_track", "val": str(target)})
            with _state_lock:
                _selected_sub_track = target
                if target != -1:
                    _last_active_sub_track = target
            self._send_json(200, build_status_payload(data, err, include_mac=False))
            return

        if path == "/api/vlc/audio-track":
            global _selected_audio_track
            if "track" not in body:
                self._send_json(400, {"error": "Missing track"})
                return
            target = int(body["track"])
            data, err = vlc_request({"command": "audio_track", "val": str(target)})
            with _state_lock:
                _selected_audio_track = target
            self._send_json(200, build_status_payload(data, err, include_mac=False))
            return

        if path == "/api/vlc/sound":
            if "mode" in body:
                data, err = apply_eq_preset(str(body["mode"]))
            elif "bassDb" in body or "voiceDb" in body:
                data, err = apply_eq_tone(
                    bass_db=body.get("bassDb"),
                    voice_db=body.get("voiceDb"),
                )
            else:
                self._send_json(400, {"error": "Missing mode, bassDb, or voiceDb"})
                return
            self._send_json(200, build_status_payload(data, err, include_mac=False))
            return

        if path == "/api/vlc/launch":
            subprocess.Popen(
                ["open", "-a", "VLC"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._send_json(200, {"ok": True})
            return

        if path == "/api/mac/volume":
            mac = set_mac_volume(
                pct=body.get("pct"),
                delta_pct=body.get("deltaPct"),
                mute_toggle=bool(body.get("muteToggle")),
            )
            self._send_json(200, {"mac": mac})
            return

        self._send_json(404, {"error": "Not found"})


def start_bonjour_advertisement(port):
    """Advertise the remote over Bonjour/mDNS using macOS built-in dns-sd."""
    try:
        proc = subprocess.Popen(
            ["dns-sd", "-R", "TV Remote", "_http._tcp", "local", str(port), "path=/"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        def cleanup():
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    proc.kill()

        atexit.register(cleanup)
        return proc
    except Exception:
        return None


def main():
    parser = argparse.ArgumentParser(description="Local TV Remote for VLC & macOS")
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PORT", "8765")),
        help="Port to listen on (default: 8765)",
    )
    args = parser.parse_args()

    class DualStackHTTPServer(ThreadingHTTPServer):
        address_family = socket.AF_INET6
        allow_reuse_address = True
        daemon_threads = True

        def server_bind(self):
            # Allow both IPv4 and IPv6 clients on the same socket
            try:
                self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            except OSError:
                pass
            super().server_bind()

    server = DualStackHTTPServer(("::", args.port), RemoteHandler)
    start_bonjour_advertisement(args.port)

    hostname = get_local_hostname().lower()
    lan_ip = get_lan_ip()

    def handle_signal(signum, frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    print("", flush=True)
    print("  TV Remote is running!", flush=True)
    print("  ----------------------------------------------", flush=True)
    print(f"  iPhone / Mac (recommended):  http://{hostname}.local:{args.port}", flush=True)
    print(f"  Direct Wi-Fi IP (fallback):  http://{lan_ip}:{args.port}", flush=True)
    print("  ----------------------------------------------", flush=True)
    print("  Tip: On iPhone Safari, tap Share -> Add to Home Screen", flush=True)
    print("       to save it as a one-tap remote icon.", flush=True)
    print("  Press Ctrl+C to stop.", flush=True)
    print("", flush=True)

    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
