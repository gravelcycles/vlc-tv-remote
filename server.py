#!/usr/bin/env python3
"""Hardened local web remote for VLC and macOS TV setups (zero external dependencies)."""

import argparse
import atexit
import base64
import ctypes
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
VLCRC_PATH = Path.home() / "Library" / "Preferences" / "org.videolan.vlc" / "vlcrc"
CONFIG_DIR = Path.home() / ".config" / "tv-remote"
CONFIG_PATH = CONFIG_DIR / "config.json"
PAD_SOCK_PATH = CONFIG_DIR / "pad.sock"

VLC_MAX_RAW_VOLUME = 512  # 256 = 100%, 512 = 200%
VLC_100_RAW_VOLUME = 256

VIDEO_EXTENSIONS = frozenset({
    ".mp4", ".mkv", ".mov", ".m4v", ".avi", ".webm",
    ".ts", ".m2ts", ".wmv", ".flv", ".mpg", ".mpeg",
})

# Explicit defense-in-depth denylist: never browse, search, or open anything inside
# these paths even if mediaRoots is ever misconfigured.
_HOME = Path.home().resolve()
DENIED_ROOTS = tuple(
    p.resolve(strict=False)
    for p in (
        CONFIG_DIR,
        VLCRC_PATH.parent,
        _HOME / "Library",
        _HOME / ".config",
        _HOME / ".local",
        _HOME / ".ssh",
        _HOME / ".gnupg",
        _HOME / ".aws",
        _HOME / ".kube",
        Path("/etc"),
        Path("/private"),
        Path("/var"),
        Path("/System"),
        Path("/Library"),
        Path("/usr"),
        Path("/bin"),
        Path("/sbin"),
        Path("/dev"),
        Path("/Applications"),
    )
)
DENIED_FILENAMES = frozenset({
    "vlcrc", "config.json", ".env", ".netrc", ".zsh_history", ".bash_history",
    "id_rsa", "id_ed25519", "id_ecdsa", "authorized_keys", "known_hosts",
})
DENIED_EXTENSIONS = frozenset({
    ".json", ".plist", ".pem", ".key", ".p12", ".pfx", ".kdbx", ".keychain",
    ".keychain-db", ".sqlite", ".db", ".env", ".sh", ".command", ".py",
})

SESSION_COOKIE_NAME = "tv_remote_session"
SESSION_TTL_SECONDS = 30 * 24 * 3600  # 30 days
MAX_BODY_BYTES = 16 * 1024

# Login brute-force protection: max 5 failed tries per IP -> 60s lockout
MAX_LOGIN_FAILURES = 5
LOGIN_LOCKOUT_SECONDS = 60

_state_lock = threading.Lock()
_last_nonzero_vlc_raw = VLC_100_RAW_VOLUME
_media_key = None
_selected_sub_track = None  # int stream id, -1 for off, or None if unset
_last_active_sub_track = None
_selected_audio_track = None
_active_sound_mode = "normal"  # "normal", "dialogue", "night", "custom"

_auth_lock = threading.Lock()
_login_failures = {}  # ip -> (count, locked_until)
_server_port = 8765

# Short TTL caches so high-frequency trackpad moves stay sub-millisecond
_cache_lock = threading.Lock()
_cfg_cache = {"mtime": None, "data": None}
_hostname_cache = {"value": None, "expires": 0.0}
_vlc_running_cache = {"value": False, "expires": 0.0}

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


# ---------------------------------------------------------------------------
# macOS Native Bridges (DisplayServices Brightness + tv-remote-pad Helper)
# ---------------------------------------------------------------------------

class _MacBridge:
    """Brightness via DisplayServices + trackpad via dedicated tv-remote-pad socket."""

    def __init__(self):
        self.cg = None
        self.ds = None
        self._load()

    def _load(self):
        try:
            cg = ctypes.cdll.LoadLibrary(
                "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
            )
            cg.CGGetOnlineDisplayList.argtypes = [
                ctypes.c_uint32,
                ctypes.POINTER(ctypes.c_uint32),
                ctypes.POINTER(ctypes.c_uint32),
            ]
            cg.CGGetOnlineDisplayList.restype = ctypes.c_int
            cg.CGDisplayIsBuiltin.argtypes = [ctypes.c_uint32]
            cg.CGDisplayIsBuiltin.restype = ctypes.c_bool
            self.cg = cg
        except Exception:
            self.cg = None

        try:
            ds = ctypes.cdll.LoadLibrary(
                "/System/Library/PrivateFrameworks/DisplayServices.framework/DisplayServices"
            )
            ds.DisplayServicesGetBrightness.argtypes = [
                ctypes.c_uint32, ctypes.POINTER(ctypes.c_float)
            ]
            ds.DisplayServicesGetBrightness.restype = ctypes.c_int
            ds.DisplayServicesSetBrightness.argtypes = [ctypes.c_uint32, ctypes.c_float]
            ds.DisplayServicesSetBrightness.restype = ctypes.c_int
            self.ds = ds
        except Exception:
            self.ds = None

    def _online_displays(self):
        if not self.cg:
            return []
        displays = (ctypes.c_uint32 * 16)()
        count = ctypes.c_uint32(0)
        if self.cg.CGGetOnlineDisplayList(16, displays, ctypes.byref(count)) != 0:
            return []
        return [int(displays[i]) for i in range(count.value)]

    def _builtin_display_id(self):
        if not self.cg:
            return None
        for did in self._online_displays():
            if self.cg.CGDisplayIsBuiltin(did):
                return did
        return None

    def get_brightness(self):
        did = self._builtin_display_id()
        if did is None or not self.ds:
            return None, False
        val = ctypes.c_float(-1.0)
        if self.ds.DisplayServicesGetBrightness(did, ctypes.byref(val)) != 0:
            return None, False
        pct = int(round(max(0.0, min(1.0, float(val.value))) * 100))
        return pct, True

    def set_brightness(self, pct):
        did = self._builtin_display_id()
        if did is None or not self.ds:
            return None, False
        clamped = max(0, min(100, int(round(pct))))
        rc = self.ds.DisplayServicesSetBrightness(did, ctypes.c_float(clamped / 100.0))
        if rc != 0:
            return None, False
        return self.get_brightness()

    def _pad_cmd(self, line, timeout=0.6):
        if not PAD_SOCK_PATH.exists():
            return None
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(timeout)
                s.connect(str(PAD_SOCK_PATH))
                s.sendall((line + "\n").encode("utf-8"))
                resp = s.recv(128).decode("ascii", "ignore").strip()
                return resp
        except OSError:
            return None

    def is_trackpad_trusted(self):
        return self._pad_cmd("PING") == "OK 1"

    def move_relative(self, dx, dy):
        dx = max(-200.0, min(200.0, float(dx)))
        dy = max(-200.0, min(200.0, float(dy)))
        return self._pad_cmd(f"MOVE {dx:.2f} {dy:.2f}") == "OK"

    def click(self, kind="left"):
        if kind not in ("left", "right", "double"):
            return False
        return self._pad_cmd(f"CLICK {kind}") == "OK"

    def scroll(self, dy, dx=0):
        dy = max(-120.0, min(120.0, float(dy)))
        dx = max(-120.0, min(120.0, float(dx)))
        return self._pad_cmd(f"SCROLL {dy:.2f} {dx:.2f}") == "OK"

    def type_text(self, text):
        cleaned = "".join(ch for ch in str(text) if ord(ch) >= 0x20)[:200]
        if not cleaned:
            return True
        return self._pad_cmd(f"TYPE {cleaned}", timeout=3.0) == "OK"

    def press_key(self, key):
        if key not in ("return", "backspace", "escape", "space", "tab"):
            return False
        return self._pad_cmd(f"KEY {key}") == "OK"


_mac = _MacBridge()


# ---------------------------------------------------------------------------
# Configuration & Auth
# ---------------------------------------------------------------------------

def load_or_create_config():
    """Load ~/.config/tv-remote/config.json (auto-creating with safe defaults, cached by mtime)."""
    try:
        st = CONFIG_PATH.stat()
        with _cache_lock:
            if _cfg_cache["data"] is not None and _cfg_cache["mtime"] == st.st_mtime_ns:
                return _cfg_cache["data"]
    except OSError:
        pass

    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(CONFIG_DIR, 0o700)
    except OSError:
        pass

    cfg = None
    if CONFIG_PATH.exists():
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            cfg = None

    changed = False
    if not isinstance(cfg, dict):
        cfg = {}
        changed = True

    if not cfg.get("sessionSecret"):
        cfg["sessionSecret"] = secrets.token_hex(32)
        changed = True

    if "mediaRoots" not in cfg or not isinstance(cfg["mediaRoots"], list):
        cfg["mediaRoots"] = ["~/Documents/movies"]
        changed = True

    if "pin" not in cfg:
        cfg["pin"] = None
        changed = True

    if changed:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(CONFIG_PATH, 0o600)
        except OSError:
            pass

    try:
        mtime = CONFIG_PATH.stat().st_mtime_ns
    except OSError:
        mtime = None
    with _cache_lock:
        _cfg_cache["mtime"] = mtime
        _cfg_cache["data"] = cfg

    return cfg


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


def get_expected_passcode():
    """Return the configured PIN/passcode (defaults to VLC's HTTP password)."""
    env_pin = os.environ.get("TV_REMOTE_PIN")
    if env_pin:
        return env_pin
    cfg = load_or_create_config()
    if cfg.get("pin"):
        return str(cfg["pin"])
    _, vlc_pw = read_vlc_config()
    return vlc_pw


def sign_session_token(secret_hex, expires_at):
    payload = str(int(expires_at))
    sig = hmac.new(
        secret_hex.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return f"{payload}.{sig}"


def verify_session_token(token, secret_hex):
    if not token or "." not in token:
        return False
    parts = token.split(".", 1)
    if len(parts) != 2 or not parts[0].isdigit():
        return False
    exp = int(parts[0])
    if exp < int(time.time()):
        return False
    expected = sign_session_token(secret_hex, exp)
    return hmac.compare_digest(token, expected)


def normalize_client_ip(raw_ip):
    """Unwrap IPv4-mapped IPv6 addresses (::ffff:192.168.1.9 -> 192.168.1.9)."""
    try:
        addr = ipaddress.ip_address(raw_ip.split("%", 1)[0])
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
            return addr.ipv4_mapped
        return addr
    except ValueError:
        return None


def is_private_lan_ip(raw_ip):
    """Only allow loopback, private LAN (RFC1918/4193), and link-local clients."""
    addr = normalize_client_ip(raw_ip)
    if addr is None:
        return False
    return bool(addr.is_loopback or addr.is_private or addr.is_link_local)


def get_local_hostname():
    """Return macOS Bonjour LocalHostName (e.g., My-MacBook), cached for 60s."""
    now = time.monotonic()
    with _cache_lock:
        if _hostname_cache["value"] and now < _hostname_cache["expires"]:
            return _hostname_cache["value"]

    result = None
    try:
        out = subprocess.check_output(
            ["scutil", "--get", "LocalHostName"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        ).strip()
        if out:
            result = out
    except Exception:
        pass
    if not result:
        host = socket.gethostname()
        result = host[:-6] if host.endswith(".local") else host

    with _cache_lock:
        _hostname_cache["value"] = result
        _hostname_cache["expires"] = now + 60.0
    return result


def get_lan_ips():
    """Detect all local Wi-Fi / Ethernet IPv4 addresses."""
    ips = []
    for iface in ("en0", "en1", "en2", "en3"):
        try:
            out = subprocess.check_output(
                ["ipconfig", "getifaddr", iface],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1,
            ).strip()
            if out and out not in ips:
                ips.append(out)
        except Exception:
            pass
    if not ips:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("192.168.1.1", 80))
                ips.append(s.getsockname()[0])
        except Exception:
            ips.append("127.0.0.1")
    return ips


def is_allowed_host_header(host_header, port):
    """Reject unexpected Host headers to defend against DNS rebinding."""
    if not host_header:
        return False
    h = host_header.strip().lower()
    if h.startswith("["):
        end = h.find("]")
        if end == -1:
            return False
        host_part = h[1:end]
        port_part = h[end + 2:] if len(h) > end + 2 and h[end + 1] == ":" else ""
    elif ":" in h:
        host_part, port_part = h.rsplit(":", 1)
    else:
        host_part, port_part = h, ""

    if port_part and port_part != str(port):
        return False

    if host_part in ("localhost", "127.0.0.1", "::1"):
        return True
    local_name = get_local_hostname().lower()
    if host_part in (f"{local_name}.local", local_name):
        return True
    # Allow private IP literals (e.g., 192.168.1.11 or link-local IPv6)
    return is_private_lan_ip(host_part)


# ---------------------------------------------------------------------------
# Media Library Allowlist & Safe Path Resolution
# ---------------------------------------------------------------------------

def is_denied_path(resolved_path):
    """Return True if resolved_path hits any denied system/config/credential location."""
    p = resolved_path.resolve(strict=False)
    # Reject filesystem root or entire home directory as a browsable target
    if p == Path("/") or p == _HOME:
        return True
    for denied in DENIED_ROOTS:
        if p == denied or p.is_relative_to(denied):
            return True
    name_lower = p.name.lower()
    if name_lower.startswith(".") or name_lower in DENIED_FILENAMES:
        return True
    if p.is_file() and p.suffix.lower() in DENIED_EXTENSIONS:
        return True
    return False


def get_media_roots():
    """Return resolved existing allowlisted media root directories (excluding denied paths)."""
    env_dirs = os.environ.get("TV_REMOTE_MEDIA_DIRS")
    if env_dirs:
        raw_roots = [p.strip() for p in env_dirs.split(":") if p.strip()]
    else:
        raw_roots = load_or_create_config().get("mediaRoots", ["~/Documents/movies"])

    roots = []
    for raw in raw_roots:
        try:
            p = Path(os.path.expanduser(raw)).resolve(strict=True)
            if p.is_dir() and not is_denied_path(p):
                roots.append(p)
        except OSError:
            continue
    return roots


def resolve_safe_media_path(root_idx, rel_path, require_video_file=False):
    """Safely resolve a path strictly inside an allowlisted media root."""
    roots = get_media_roots()
    if not isinstance(root_idx, int) or root_idx < 0 or root_idx >= len(roots):
        return None, "Invalid media folder."
    root = roots[root_idx]

    rel_str = (rel_path or "").strip().lstrip("/")
    if "\x00" in rel_str:
        return None, "Invalid path."

    candidate = root if not rel_str else (root / rel_str)
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None, "File or folder not found."

    if not resolved.is_relative_to(root) or is_denied_path(resolved):
        return None, "Access outside allowed media folders is blocked."

    # Block hidden files/folders inside the root
    rel_parts = resolved.relative_to(root).parts
    if any(part.startswith(".") for part in rel_parts):
        return None, "Hidden files are not accessible."

    if require_video_file:
        if not resolved.is_file() or resolved.suffix.lower() not in VIDEO_EXTENSIONS:
            return None, "Only video files can be opened."

    return resolved, None


def list_media_directory(root_idx, rel_path=""):
    roots = get_media_roots()
    if not roots:
        return {"roots": [], "rootIndex": 0, "path": "", "folders": [], "files": []}

    root_idx = max(0, min(len(roots) - 1, int(root_idx)))
    root = roots[root_idx]
    target, err = resolve_safe_media_path(root_idx, rel_path, require_video_file=False)
    if err or not target.is_dir():
        return {"error": err or "Not a directory"}

    folders = []
    files = []
    permission_error = None
    try:
        entries = sorted(target.iterdir(), key=lambda p: p.name.lower())
    except PermissionError:
        entries = []
        permission_error = (
            f"macOS blocked Python from reading {target.name}. "
            "Grant Full Disk Access to Python in System Settings -> Privacy & Security, "
            "or use a non-Documents folder like ~/Movies."
        )
    except OSError:
        entries = []

    for entry in entries:
        if entry.name.startswith(".") or entry.is_symlink():
            continue
        try:
            resolved = entry.resolve(strict=True)
            if not resolved.is_relative_to(root) or is_denied_path(resolved):
                continue
        except OSError:
            continue

        rel = str(resolved.relative_to(root))
        if resolved.is_dir():
            folders.append({"name": entry.name, "path": rel})
        elif resolved.is_file() and entry.suffix.lower() in VIDEO_EXTENSIONS:
            try:
                size_mb = round(resolved.stat().st_size / (1024 * 1024))
            except OSError:
                size_mb = 0
            files.append({
                "name": clean_title(entry.name),
                "filename": entry.name,
                "path": rel,
                "root": root_idx,
                "sizeMb": size_mb,
            })

    cur_rel = "" if target == root else str(target.relative_to(root))
    return {
        "roots": [{"index": i, "name": r.name} for i, r in enumerate(roots)],
        "rootIndex": root_idx,
        "path": cur_rel,
        "folders": folders,
        "files": files,
        "permissionError": permission_error,
    }


def search_media(query, limit=80):
    q = (query or "").strip().lower()
    if not q:
        return {"query": "", "results": [], "permissionError": None}
    terms = [t for t in re.split(r"\s+", q) if t]
    roots = get_media_roots()
    results = []
    perm_err = None

    def on_walk_error(err):
        nonlocal perm_err
        if isinstance(err, PermissionError) and perm_err is None:
            perm_err = (
                "macOS blocked Python from searching your media folder. "
                "Grant Full Disk Access to Python in System Settings -> Privacy & Security."
            )

    for idx, root in enumerate(roots):
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=on_walk_error):
            # Prune hidden directories in-place
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for fname in sorted(filenames):
                if fname.startswith("."):
                    continue
                if Path(fname).suffix.lower() not in VIDEO_EXTENSIONS:
                    continue
                full = Path(dirpath) / fname
                if full.is_symlink():
                    continue
                try:
                    resolved = full.resolve(strict=True)
                    if not resolved.is_relative_to(root) or is_denied_path(resolved):
                        continue
                except OSError:
                    continue

                rel = str(resolved.relative_to(root))
                haystack = f"{rel} {clean_title(fname)}".lower()
                if all(t in haystack for t in terms):
                    parent_rel = str(resolved.parent.relative_to(root))
                    folder_label = root.name if parent_rel == "." else f"{root.name}/{parent_rel}"
                    results.append({
                        "name": clean_title(fname),
                        "filename": fname,
                        "path": rel,
                        "folder": folder_label,
                        "root": idx,
                    })
                    if len(results) >= limit:
                        return {"query": query, "results": results, "permissionError": perm_err}

    return {"query": query, "results": results, "permissionError": perm_err}


# ---------------------------------------------------------------------------
# VLC & macOS System Helpers
# ---------------------------------------------------------------------------

def is_vlc_running(fresh=False):
    """Check whether the VLC desktop app is currently running (2s TTL cache for smooth trackpad)."""
    now = time.monotonic()
    if not fresh:
        with _cache_lock:
            if now < _vlc_running_cache["expires"]:
                return _vlc_running_cache["value"]
    running = False
    try:
        res = subprocess.run(
            ["pgrep", "-x", "VLC"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=1.5,
            check=False,
        )
        running = (res.returncode == 0)
    except Exception:
        running = False
    with _cache_lock:
        _vlc_running_cache["value"] = running
        _vlc_running_cache["expires"] = now + 2.0
    return running


def vlc_request(params=None):
    """Call VLC's local HTTP JSON API and return (parsed_json, error)."""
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
        return None, "VLC Web interface is not responding."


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


def get_mac_state():
    """Return Mac volume, MacBook screen brightness, and trackpad permission status."""
    vol = get_mac_volume()
    brightness, bright_ok = _mac.get_brightness()
    vol["brightness"] = brightness
    vol["brightnessAvailable"] = bright_ok
    vol["trackpadReady"] = _mac.is_trackpad_trusted()
    return vol


def set_mac_volume(pct=None, delta_pct=None, mute_toggle=False):
    """Adjust macOS system output volume or mute state."""
    current = get_mac_volume()
    if not current["available"]:
        return get_mac_state()

    if mute_toggle:
        new_muted = not current["muted"]
        flag = "with" if new_muted else "without"
        subprocess.run(
            ["osascript", "-e", f"set volume {flag} output muted"],
            stderr=subprocess.DEVNULL,
            timeout=2,
            check=False,
        )
        return get_mac_state()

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
    return get_mac_state()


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
    """Combine VLC playback state and macOS controls into a clean JSON response."""
    global _media_key, _selected_sub_track, _last_active_sub_track, _selected_audio_track
    mac = get_mac_state() if include_mac else None
    if vlc_data is None:
        return {
            "vlcRunning": is_vlc_running(),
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
        "vlcRunning": True,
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


# ---------------------------------------------------------------------------
# HTTP Request Handler with Security Controls
# ---------------------------------------------------------------------------

class RemoteHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.connection.settimeout(15.0)
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass

    def log_message(self, format, *args):
        # Avoid logging noisy trackpad move spam; log everything else
        msg = format % args
        if "/api/trackpad/move" in msg or "/api/trackpad/scroll" in msg:
            return
        print(f"[{self.address_string()}] {msg}", flush=True)

    def _client_ip_str(self):
        addr = normalize_client_ip(self.client_address[0])
        return str(addr) if addr else self.client_address[0]

    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            pass

    def _send_security_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; connect-src 'self' ws: wss:; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'",
        )

    def _send_bytes(self, status, content_type, body, extra_headers=None):
        try:
            self.close_connection = True
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.send_header("Cache-Control", "no-store")
            self._send_security_headers()
            if extra_headers:
                for k, v in extra_headers:
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_json(self, status, payload, extra_headers=None):
        body = json.dumps(payload).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", body, extra_headers)

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            return None
        if length < 0 or length > MAX_BODY_BYTES:
            return None
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
            return parsed if isinstance(parsed, dict) else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None

    def _check_network_and_host(self):
        if not is_private_lan_ip(self.client_address[0]):
            self._send_json(403, {"error": "Access restricted to local network."})
            return False
        if not is_allowed_host_header(self.headers.get("Host", ""), _server_port):
            self._send_json(403, {"error": "Invalid Host header."})
            return False
        return True

    def _check_csrf(self):
        """Block cross-site POST requests (CSRF defense-in-depth)."""
        if self.headers.get("X-Requested-With") != "tv-remote":
            self._send_json(403, {"error": "Missing required request header."})
            return False

        sec_fetch_site = (self.headers.get("Sec-Fetch-Site") or "").lower()
        if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
            self._send_json(403, {"error": "Cross-site request blocked."})
            return False

        origin = self.headers.get("Origin")
        if origin:
            host = (self.headers.get("Host") or "").lower()
            parsed = urllib.parse.urlsplit(origin)
            if parsed.netloc.lower() != host:
                self._send_json(403, {"error": "Cross-origin request blocked."})
                return False
        return True

    def _is_authenticated(self):
        cookie_header = self.headers.get("Cookie", "")
        if not cookie_header:
            return False
        cookie = SimpleCookie()
        try:
            cookie.load(cookie_header)
        except Exception:
            return False
        morsel = cookie.get(SESSION_COOKIE_NAME)
        if not morsel:
            return False
        cfg = load_or_create_config()
        return verify_session_token(morsel.value, cfg["sessionSecret"])

    def _require_auth(self):
        if not self._is_authenticated():
            self._send_json(401, {"error": "Unlock required.", "authRequired": True})
            return False
        return True

    def _require_vlc(self):
        if not is_vlc_running():
            self._send_json(
                403,
                {"error": "VLC must be open to use remote controls.", "vlcRunning": False},
            )
            return False
        return True

    def _recv_exact(self, n):
        chunks = bytearray()
        while len(chunks) < n:
            chunk = self.connection.recv(n - len(chunks))
            if not chunk:
                return None
            chunks.extend(chunk)
        return bytes(chunks)

    def _handle_pad_websocket(self):
        """Low-latency RFC 6455 WebSocket for 60 FPS trackpad moves & scrolling."""
        # Strict Origin check to prevent Cross-Site WebSocket Hijacking (CSWSH)
        origin = self.headers.get("Origin", "")
        host = (self.headers.get("Host") or "").lower()
        if not origin or urllib.parse.urlsplit(origin).netloc.lower() != host:
            self._send_json(403, {"error": "Cross-origin WebSocket blocked."})
            return

        if not self._require_auth():
            return
        if not self._require_vlc():
            return

        ws_key = (self.headers.get("Sec-WebSocket-Key") or "").strip()
        if not ws_key:
            self._send_json(400, {"error": "Missing Sec-WebSocket-Key."})
            return

        magic = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
        accept = base64.b64encode(
            hashlib.sha1((ws_key + magic).encode("ascii")).digest()
        ).decode("ascii")

        resp = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        )
        self.connection.sendall(resp.encode("ascii"))
        self.close_connection = True
        self.connection.settimeout(60.0)

        try:
            while True:
                hdr = self._recv_exact(2)
                if not hdr:
                    break
                opcode = hdr[0] & 0x0F
                masked = (hdr[1] & 0x80) != 0
                length = hdr[1] & 0x7F

                if opcode == 0x8:  # Close
                    break
                if not masked or length >= 126:
                    break

                mask = self._recv_exact(4)
                if not mask:
                    break
                payload = self._recv_exact(length) if length else b""
                if payload is None:
                    break

                if opcode == 0x9:  # Ping -> Pong
                    self.connection.sendall(b"\x8a\x00")
                    continue
                if opcode != 0x1:  # Text only
                    continue

                if not is_vlc_running():
                    break

                msg = bytes(b ^ mask[i & 3] for i, b in enumerate(payload)).decode(
                    "utf-8", "ignore"
                ).strip()
                parts = msg.split()
                if len(parts) == 3 and parts[0] == "M":
                    try:
                        _mac.move_relative(float(parts[1]), float(parts[2]))
                    except ValueError:
                        pass
                elif len(parts) == 3 and parts[0] == "S":
                    try:
                        _mac.scroll(float(parts[1]), float(parts[2]))
                    except ValueError:
                        pass
        except (OSError, socket.timeout):
            pass

    def do_GET(self):
        if not self._check_network_and_host():
            return

        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        if path == "/ws/pad" and self.headers.get("Upgrade", "").lower() == "websocket":
            self._handle_pad_websocket()
            return

        # Static shell & PWA assets (no sensitive data)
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
                "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
            }
            self._send_json(200, manifest)
            return

        if path == "/api/auth/me":
            self._send_json(200, {"authenticated": self._is_authenticated()})
            return

        # All remaining endpoints require authentication
        if not self._require_auth():
            return

        if path == "/api/status":
            if not is_vlc_running(fresh=True):
                self._send_json(200, {"vlcRunning": False, "connected": False})
                return
            data, err = vlc_request()
            self._send_json(200, build_status_payload(data, err, include_mac=True))
            return

        # All library endpoints require VLC to be open
        if path == "/api/library/list":
            if not self._require_vlc():
                return
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                root_idx = int(qs.get("root", ["0"])[0])
            except ValueError:
                root_idx = 0
            rel_path = qs.get("path", [""])[0]
            res = list_media_directory(root_idx, rel_path)
            status = 400 if "error" in res else 200
            self._send_json(status, res)
            return

        if path == "/api/library/search":
            if not self._require_vlc():
                return
            qs = urllib.parse.parse_qs(parsed.query)
            q = qs.get("q", [""])[0]
            self._send_json(200, search_media(q))
            return

        self._send_json(404, {"error": "Not found"})

    def do_POST(self):
        if not self._check_network_and_host():
            return
        if not self._check_csrf():
            return

        path = urllib.parse.urlsplit(self.path).path
        body = self._read_json()
        if body is None:
            self._send_json(400, {"error": "Invalid JSON body."})
            return

        # Login endpoint (rate-limited)
        if path == "/api/auth/login":
            ip = self._client_ip_str()
            now = time.time()
            with _auth_lock:
                count, locked_until = _login_failures.get(ip, (0, 0.0))
                if now < locked_until:
                    wait = int(locked_until - now) + 1
                    self._send_json(
                        429,
                        {"error": f"Too many attempts. Try again in {wait}s."},
                    )
                    return

            expected = get_expected_passcode()
            if not expected:
                self._send_json(
                    500,
                    {"error": "No VLC password or PIN configured on this Mac."},
                )
                return

            candidate = str(body.get("passcode", ""))
            if not hmac.compare_digest(candidate, expected):
                with _auth_lock:
                    count, _ = _login_failures.get(ip, (0, 0.0))
                    count += 1
                    lock_until = now + LOGIN_LOCKOUT_SECONDS if count >= MAX_LOGIN_FAILURES else 0.0
                    if count >= MAX_LOGIN_FAILURES:
                        count = 0
                    _login_failures[ip] = (count, lock_until)
                self._send_json(401, {"error": "Incorrect passcode."})
                return

            with _auth_lock:
                _login_failures.pop(ip, None)

            cfg = load_or_create_config()
            exp = int(time.time()) + SESSION_TTL_SECONDS
            token = sign_session_token(cfg["sessionSecret"], exp)
            cookie_val = (
                f"{SESSION_COOKIE_NAME}={token}; Path=/; HttpOnly; "
                f"SameSite=Strict; Max-Age={SESSION_TTL_SECONDS}"
            )
            self._send_json(200, {"authenticated": True}, [("Set-Cookie", cookie_val)])
            return

        if path == "/api/auth/logout":
            cookie_val = (
                f"{SESSION_COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"
            )
            self._send_json(200, {"authenticated": False}, [("Set-Cookie", cookie_val)])
            return

        # All remaining POST endpoints require BOTH authentication AND VLC running
        if not self._require_auth():
            return
        if not self._require_vlc():
            return

        # --- VLC Playback ---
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
                delta = max(-3600, min(3600, int(body["delta"])))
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
                pct = max(0.0, min(200.0, float(body["pct"])))
                target_raw = int(round((pct / 100.0) * VLC_100_RAW_VOLUME))
            elif "deltaPct" in body:
                cur_pct = (cur_raw / VLC_100_RAW_VOLUME) * 100.0
                new_pct = max(0.0, min(200.0, cur_pct + float(body["deltaPct"])))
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

        # --- Media Library Play ---
        if path == "/api/library/play":
            try:
                root_idx = int(body.get("root", 0))
            except (TypeError, ValueError):
                self._send_json(400, {"error": "Invalid root index."})
                return
            rel_path = str(body.get("path", ""))
            resolved, err = resolve_safe_media_path(
                root_idx, rel_path, require_video_file=True
            )
            if err:
                self._send_json(403, {"error": err})
                return
            data, err = vlc_request({"command": "in_play", "input": resolved.as_uri()})
            self._send_json(200, build_status_payload(data, err, include_mac=False))
            return

        # --- Mac Controls (Volume, MacBook Brightness, Sleep Now) ---
        if path == "/api/mac/volume":
            mac = set_mac_volume(
                pct=body.get("pct"),
                delta_pct=body.get("deltaPct"),
                mute_toggle=bool(body.get("muteToggle")),
            )
            self._send_json(200, {"mac": mac})
            return

        if path == "/api/mac/brightness":
            cur_b, ok = _mac.get_brightness()
            if not ok:
                self._send_json(400, {"error": "Built-in display brightness unavailable."})
                return
            if "pct" in body:
                target = float(body["pct"])
            elif "deltaPct" in body:
                target = cur_b + float(body["deltaPct"])
            else:
                self._send_json(400, {"error": "Missing pct or deltaPct"})
                return
            _mac.set_brightness(target)
            self._send_json(200, {"mac": get_mac_state()})
            return

        if path == "/api/mac/sleep":
            if body.get("confirm") is not True:
                self._send_json(400, {"error": "Confirmation required."})
                return
            # Pause VLC before sleeping so playback doesn't resume unexpectedly
            vlc_request({"command": "pl_forcepause"})
            self._send_json(200, {"ok": True})
            threading.Timer(
                0.4,
                lambda: subprocess.run(
                    ["pmset", "sleepnow"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                ),
            ).start()
            return

        # --- Mini Trackpad (No arbitrary keyboard injection) ---
        if path == "/api/trackpad/move":
            try:
                dx = float(body.get("dx", 0))
                dy = float(body.get("dy", 0))
            except (TypeError, ValueError):
                self._send_json(400, {"error": "Invalid delta"})
                return
            ok = _mac.move_relative(dx, dy)
            if not ok:
                self._send_json(
                    403,
                    {"error": "Enable Accessibility permission for tv-remote-pad on your Mac.", "trackpadReady": False},
                )
                return
            self._send_json(200, {"ok": True})
            return

        if path == "/api/trackpad/click":
            kind = str(body.get("button", "left"))
            if kind not in ("left", "right", "double"):
                self._send_json(400, {"error": "Invalid button"})
                return
            ok = _mac.click(kind)
            if not ok:
                self._send_json(
                    403,
                    {"error": "Enable Accessibility permission for tv-remote-pad on your Mac.", "trackpadReady": False},
                )
                return
            self._send_json(200, {"ok": True})
            return

        if path == "/api/trackpad/scroll":
            try:
                dy = float(body.get("dy", 0))
                dx = float(body.get("dx", 0))
            except (TypeError, ValueError):
                self._send_json(400, {"error": "Invalid scroll delta"})
                return
            ok = _mac.scroll(dy, dx)
            if not ok:
                self._send_json(
                    403,
                    {"error": "Enable Accessibility permission for tv-remote-pad on your Mac.", "trackpadReady": False},
                )
                return
            self._send_json(200, {"ok": True})
            return

        if path == "/api/trackpad/type":
            text = str(body.get("text", ""))
            if len(text) > 200:
                self._send_json(400, {"error": "Text too long (max 200 chars)."})
                return
            ok = _mac.type_text(text)
            if ok and body.get("enter"):
                ok = _mac.press_key("return")
            if not ok:
                self._send_json(
                    403,
                    {"error": "Enable Accessibility permission for tv-remote-pad on your Mac.", "trackpadReady": False},
                )
                return
            self._send_json(200, {"ok": True})
            return

        if path == "/api/trackpad/key":
            key = str(body.get("key", ""))
            if key not in ("return", "backspace", "escape", "space", "tab"):
                self._send_json(400, {"error": "Unsupported key."})
                return
            ok = _mac.press_key(key)
            if not ok:
                self._send_json(
                    403,
                    {"error": "Enable Accessibility permission for tv-remote-pad on your Mac.", "trackpadReady": False},
                )
                return
            self._send_json(200, {"ok": True})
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
    global _server_port
    parser = argparse.ArgumentParser(description="Local TV Remote for VLC & macOS")
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PORT", "8765")),
        help="Port to listen on (default: 8765)",
    )
    args = parser.parse_args()
    _server_port = args.port

    # Ensure config & session secret exist on startup
    load_or_create_config()

    class DualStackHTTPServer(ThreadingHTTPServer):
        address_family = socket.AF_INET6
        allow_reuse_address = True
        daemon_threads = True

        def server_bind(self):
            try:
                self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            except OSError:
                pass
            super().server_bind()

    server = DualStackHTTPServer(("::", args.port), RemoteHandler)
    start_bonjour_advertisement(args.port)

    hostname = get_local_hostname().lower()
    lan_ip = get_lan_ips()[0]

    def handle_signal(signum, frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    print("", flush=True)
    print("  TV Remote is running!", flush=True)
    print("  ----------------------------------------------", flush=True)
    print(f"  Local hostname:  http://{hostname}.local:{args.port}", flush=True)
    print(f"  Wi-Fi IP:        http://{lan_ip}:{args.port}", flush=True)
    print(f"  Config file:     {CONFIG_PATH}", flush=True)
    print("  ----------------------------------------------", flush=True)
    print("  Controls stay locked unless VLC is open.", flush=True)
    print("  Press Ctrl+C to stop.", flush=True)
    print("", flush=True)

    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
