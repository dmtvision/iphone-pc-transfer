#!/usr/bin/env python3
"""iPhone -> PC file transfer over Wi-Fi.

Runs a small server on the PC. The iPhone scans the QR code on screen, picks
files in Safari, and they land in the destination folder.

Built for large files: every byte received goes straight to disk, uploads are
sent in chunks and resume where they stopped if the iPhone locks or the
Wi-Fi drops.

No dependencies: Python 3.9 or later is enough.
"""
import argparse
import base64
import collections
import json
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
import zipfile
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import qr

APP_DIR = Path(__file__).resolve().parent
WEB_DIR = APP_DIR / "web"
CONFIG_PATH = APP_DIR / "config.json"
APP_ID = "iphone-pc-transfer"
DEFAULT_PORT = 8765
INCOMING = ".incoming"  # hidden subfolder for files still being received
BLOCK = 1 << 20  # read/write buffer: 1 MB
STALE_PART_AGE = 2 * 24 * 3600  # abandoned uploads are cleaned up after 2 days
UID_RE = re.compile(r"[0-9a-f]{8,40}")

STATE = None  # created in main()


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

def load_config():
    cfg = {}
    try:
        loaded = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            cfg = loaded
    except (OSError, ValueError):
        pass
    before = json.dumps(cfg, sort_keys=True)
    # The secret code stays the same across launches, so the address saved on
    # the iPhone (home screen, bookmark) keeps working.
    if not re.fullmatch(r"[a-z0-9]{6,32}", str(cfg.get("token", ""))):
        cfg["token"] = "".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(8))
    if not cfg.get("dest"):
        cfg["dest"] = str(APP_DIR / "Received")
    if not isinstance(cfg.get("port"), int):
        cfg["port"] = DEFAULT_PORT
    cfg["unzip"] = bool(cfg.get("unzip", True))
    if json.dumps(cfg, sort_keys=True) != before:
        save_config(cfg)
    return cfg


def save_config(cfg):
    try:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


# --------------------------------------------------------------------------
# File names
# --------------------------------------------------------------------------

_BAD_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"{p}{i}" for p in ("COM", "LPT") for i in range(1, 10)}


def clean_rel_path(raw):
    """Turn a path sent by the iPhone into a relative path that is safe on Windows.

    It cannot escape through "..", a drive letter or an absolute path.
    """
    parts = []
    for seg in re.split(r"[\\/]+", raw):
        seg = _BAD_CHARS.sub("_", seg).strip().rstrip(". ")
        if not seg:  # also covers "." and ".."
            continue
        if len(seg) > 150:
            stem, ext = os.path.splitext(seg)
            ext = ext if len(ext) <= 20 else ""
            seg = (stem[:150 - len(ext)] + ext).rstrip(". ") or "file"
        if seg.split(".")[0].upper() in _RESERVED:
            seg = "_" + seg
        parts.append(seg)
    if not parts:
        parts = ["file"]
    if parts[0] == INCOMING:
        parts[0] = "_" + INCOMING
    return Path(*parts)


def unique_path(path):
    """Never overwrite: "photo.jpg" becomes "photo (2).jpg" when needed."""
    if not path.exists():
        return path
    n = 2
    while True:
        candidate = path.with_name(f"{path.stem} ({n}){path.suffix}")
        if not candidate.exists():
            return candidate
        n += 1


def same(a, b):
    return secrets.compare_digest(str(a).encode("utf-8"), str(b).encode("utf-8"))


# --------------------------------------------------------------------------
# Transfer state
# --------------------------------------------------------------------------

class DiskError(Exception):
    """Problem on the PC side (disk full, path refused...): retrying is pointless."""


class Transfer:
    def __init__(self, uid, rel, size, root):
        self.uid, self.rel, self.size, self.root = uid, rel, size, root
        self.received = 0
        self.status = "receiving"  # receiving | paused | done | cancelled | error
        self.saved = None  # final path once complete
        self.is_folder = False
        self.error = ""
        self.started = self.updated = time.time()
        self.finished = 0.0
        self.lock = threading.Lock()  # one writer at a time
        self.conn = None  # connection of the current writer
        self.kicked = False  # a resume is asking the current writer to step aside

    @property
    def part(self):
        return self.root / INCOMING / f"{self.uid}.part"

    def part_size(self):
        try:
            have = self.part.stat().st_size
        except OSError:
            return 0
        if have > self.size:  # leftover from another file: start over
            try:
                self.part.unlink()
            except OSError:
                pass
            return 0
        return have

    def claim(self, wait=20.0):
        """Take ownership of the transfer.

        If an old connection is still writing (iPhone locked, Wi-Fi dropped
        silently), cut it so the upload can resume at the exact byte.
        """
        if self.lock.acquire(blocking=False):
            return True
        self.kicked = True  # the current writer notices within a second and lets go
        conn = self.conn
        if conn is not None:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        return self.lock.acquire(timeout=wait)

    def done_info(self):
        try:
            saved = self.saved.relative_to(self.root).as_posix()
        except ValueError:
            saved = self.saved.name
        return {"done": True, "received": self.size, "saved": saved}


class State:
    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()  # protects transfers and cfg
        self.final_lock = threading.Lock()  # serializes the choice of final names
        self.transfers = {}  # uid -> Transfer, in order of arrival
        self.session_dest = None  # folder set by --dest, leaves config.json alone
        self.visitors = {}  # ip -> last contact from a device on the network (for the PC screen)
        self.journal = collections.deque(maxlen=400)  # latest exchanges with the phone, for troubleshooting
        self._ips = ([], 0.0)

    def log(self, ip, text):
        self.journal.append((time.time(), ip, text))

    def note_visit(self, ip, agent=None):
        """Remember that a device reached the PC. agent=None: connection opened, nothing readable received yet."""
        if ip in ("127.0.0.1", "::1") or ip in self.ips():  # this PC itself does not count
            return
        seen = self.visitors.get(ip, {})
        if agent is None:
            agent, http = seen.get("agent", ""), seen.get("http", False)
        else:
            http = True
        self.visitors[ip] = {"seen": time.time(), "agent": agent, "http": http}

    def visitor_rows(self):
        now = time.time()
        rows = []
        for ip, v in sorted(self.visitors.items(), key=lambda kv: -kv[1]["seen"])[:4]:
            agent = v["agent"]
            device = next((d for d in ("iPhone", "iPad", "Android", "Macintosh", "Windows") if d in agent), "Device")
            browser = ("Chrome" if "CriOS" in agent or "Chrome" in agent else "Firefox" if "FxiOS" in agent
                       else "Edge" if "EdgiOS" in agent else "Safari" if "Safari" in agent else "")
            rows.append({"ip": ip, "device": device, "browser": browser, "http": v["http"],
                         "ago": int(now - v["seen"])})
        return rows

    @property
    def dest(self):
        return self.session_dest or Path(self.cfg["dest"])

    def set_dest(self, path):
        path.mkdir(parents=True, exist_ok=True)
        with self.lock:
            self.session_dest = None
            self.cfg["dest"] = str(path)
            save_config(self.cfg)

    def set_unzip(self, on):
        with self.lock:
            self.cfg["unzip"] = bool(on)
            save_config(self.cfg)

    def transfer(self, uid, rel, size):
        with self.lock:
            t = self.transfers.get(uid)
            if t is None or t.size != size:
                t = Transfer(uid, rel, size, self.dest)
            elif t.status in ("done", "cancelled", "error") and not t.lock.locked():
                # File sent again: it goes to the current folder, at the end of the list.
                del self.transfers[uid]
                t.rel, t.root, t.started = rel, self.dest, time.time()
            self.transfers[uid] = t
            return t

    def ips(self):
        ips, stamp = self._ips
        if time.time() - stamp > 3:
            ips = lan_ips()
            self._ips = (ips, time.time())
        return ips

    def snapshot(self, port):
        now = time.time()
        with self.lock:
            items = list(self.transfers.values())
        rows, count, total = [], 0, 0
        for t in reversed(items):
            status = t.status
            if status == "cancelled":
                continue
            if status == "receiving" and t.conn is None and now - t.updated > 4:
                status = "paused"  # the iPhone has gone quiet
            if status == "done":
                count += 1
                total += t.size
            if len(rows) < 300:
                name = t.done_info()["saved"] if t.saved else t.rel.as_posix()
                rows.append({
                    "uid": t.uid, "name": name, "size": t.size, "received": t.received,
                    "status": status, "folder": t.is_folder, "error": t.error,
                    "time": t.finished or t.started,
                })
        try:
            free = shutil.disk_usage(self.dest).free
        except OSError:
            free = None
        return {
            "dest": str(self.dest), "free": free, "unzip": self.cfg["unzip"],
            "pc": socket.gethostname(), "count": count, "bytes": total,
            "urls": [{"ip": ip, "url": phone_url(ip, port)} for ip in self.ips()],
            "visitors": self.visitor_rows(),
            "transfers": rows,
        }


# --------------------------------------------------------------------------
# Network, windows, icon
# --------------------------------------------------------------------------

def lan_ips():
    """IPv4 addresses of this PC on the local network, most likely one first."""
    found = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # sends nothing: only reveals the outgoing interface
            found.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        found += [info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
    except OSError:
        pass
    ips = []
    for ip in found:
        if ip not in ips and not ip.startswith(("127.", "169.254.", "0.")):
            ips.append(ip)

    def rank(ip):
        if ip.startswith("192.168."):
            return 0
        if ip.startswith("10.") or re.match(r"172\.(1[6-9]|2\d|3[01])\.", ip):
            return 1
        return 2

    return sorted(ips, key=rank)  # stable sort: the outgoing interface stays first within a rank


def phone_url(ip, port):
    return f"http://{ip}:{port}/t/{STATE.cfg['token']}"


def open_window(url):
    """Open the PC screen in its own window (Edge or Chrome), or else in the default browser."""
    if sys.platform == "win32":
        roots = [os.environ.get(v) for v in ("ProgramFiles(x86)", "ProgramFiles", "LocalAppData")]
        for rel in (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe"):
            for root in filter(None, roots):
                exe = Path(root) / rel
                if exe.exists():
                    try:
                        subprocess.Popen([str(exe), f"--app={url}", "--window-size=1040,740"],
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        return
                    except OSError:
                        pass
    webbrowser.open(url)


def show_in_explorer(path):
    """Open a folder, or show a file selected in Explorer."""
    if sys.platform == "win32":
        if path.is_dir():
            os.startfile(path)
        else:
            subprocess.Popen(f'explorer /select,"{path}"')
    else:
        webbrowser.open((path if path.is_dir() else path.parent).as_uri())


_CHOOSER = (
    "import sys, tkinter as tk\n"
    "from tkinter import filedialog\n"
    "root = tk.Tk(); root.withdraw(); root.attributes('-topmost', True)\n"
    "path = filedialog.askdirectory(initialdir=sys.argv[1], title='Destination folder')\n"
    "sys.stdout.buffer.write((path or '').encode('utf-8'))\n"
)


def choose_folder(current):
    """Show the system folder picker (in a separate process)."""
    try:
        out = subprocess.run([sys.executable, "-c", _CHOOSER, str(current)],
                             capture_output=True, timeout=900)
        path = out.stdout.decode("utf-8").strip()
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
        return None
    return Path(path) if path else None


def hide(path):
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x02)
        except Exception:
            pass


def purge_stale_parts(dest):
    folder = dest / INCOMING
    try:
        for part in folder.glob("*.part"):
            if time.time() - part.stat().st_mtime > STALE_PART_AGE:
                part.unlink()
        folder.rmdir()  # only succeeds when empty
    except OSError:
        pass


_AWAKE = None


def awake_uri():
    """Tiny black video with a silent audio track, embedded in the iPhone page.

    iOS keeps the screen on while it plays. It is the only way for a page
    served over http (the official Wake Lock API requires https).
    """
    global _AWAKE
    if _AWAKE is None:
        try:
            data = (WEB_DIR / "awake.mp4").read_bytes()
            _AWAKE = "data:video/mp4;base64," + base64.b64encode(data).decode("ascii")
        except OSError:
            _AWAKE = ""
    return _AWAKE


_ICON = None


def icon_png(size=180, ss=3):
    """App icon (iPhone home screen, browser tab): an arrow dropping into a tray."""
    global _ICON
    if _ICON is not None:
        return _ICON

    def white(u, v):
        if 0.44 <= u <= 0.56 and 0.20 <= v <= 0.48:  # shaft
            return True
        if 0.44 <= v <= 0.66 and abs(u - 0.5) <= 0.21 * (0.66 - v) / 0.22:  # arrowhead
            return True
        if 0.72 <= v <= 0.80 and 0.24 <= u <= 0.76:  # tray bottom
            return True
        return 0.58 <= v <= 0.80 and (0.24 <= u <= 0.32 or 0.68 <= u <= 0.76)  # tray sides

    top, bottom = (56, 132, 255), (88, 70, 232)
    n = size * ss
    raw = bytearray()
    for y in range(size):
        raw.append(0)
        for x in range(size):
            hits = sum(white((x * ss + i + 0.5) / n, (y * ss + j + 0.5) / n)
                       for j in range(ss) for i in range(ss))
            alpha = hits / (ss * ss)
            mix = (x + 2 * y) / (3 * size)
            for c in range(3):
                bg = top[c] + (bottom[c] - top[c]) * mix
                raw.append(round(bg + (255 - bg) * alpha))

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    _ICON = (b"\x89PNG\r\n\x1a\n"
             + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
             + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
             + chunk(b"IEND", b""))
    return _ICON


# --------------------------------------------------------------------------
# End of a transfer: final name, date, unzipping
# --------------------------------------------------------------------------

def finish_transfer(t, mtime):
    try:
        with STATE.final_lock:
            dest = unique_path(t.root / t.rel)
            if t.root.resolve() not in dest.resolve().parents:
                raise DiskError("path refused")
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(t.part, dest)  # same disk: instant, even for 50 GB
    except OSError as exc:
        raise DiskError(str(exc)) from exc
    if mtime > 0:
        try:
            os.utime(dest, (mtime, mtime))  # keep the file's original date
        except (OSError, ValueError, OverflowError):
            pass
    if STATE.cfg["unzip"] and dest.suffix.lower() == ".zip":
        folder = unzip(dest)
        if folder is not None:
            dest, t.is_folder = folder, True
    t.saved, t.status, t.finished = dest, "done", time.time()
    try:
        (t.root / INCOMING).rmdir()  # only succeeds when empty
    except OSError:
        pass


def unzip(zip_path):
    """Extract a received .zip (a folder compressed on the iPhone), then delete the .zip.

    Returns the folder created, or None if the .zip was kept as is.
    """
    out = None
    try:
        with zipfile.ZipFile(zip_path) as z:
            infos = [i for i in z.infolist()
                     if not i.is_dir() and not i.filename.startswith("__MACOSX/")
                     and i.filename.rsplit("/", 1)[-1] != ".DS_Store"]
            if not infos or any(i.flag_bits & 1 for i in infos):  # empty or password-protected
                return None
            if sum(i.file_size for i in infos) > shutil.disk_usage(zip_path.parent).free:
                return None
            # "Holiday.zip" holding a single "Holiday/" folder: avoid Holiday/Holiday.
            tops = {i.filename.split("/", 1)[0] for i in infos}
            nested = len(tops) == 1 and all("/" in i.filename for i in infos)
            name = clean_rel_path(tops.pop()).name if nested else zip_path.stem
            with STATE.final_lock:
                out = unique_path(zip_path.parent / name)
                out.mkdir(parents=True)
            for info in infos:
                rel = info.filename.split("/", 1)[1] if nested else info.filename
                target = out / clean_rel_path(rel)
                target.parent.mkdir(parents=True, exist_ok=True)
                with z.open(info) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst, BLOCK)
                try:
                    stamp = time.mktime(info.date_time + (0, 0, -1))
                    os.utime(target, (stamp, stamp))
                except (OSError, ValueError, OverflowError):
                    pass
        zip_path.unlink()
        return out
    except Exception:  # damaged or unusual archive (zlib, struct, EOF...): keep the .zip as received
        if out is not None:
            shutil.rmtree(out, ignore_errors=True)
        return None


# --------------------------------------------------------------------------
# HTTP server
# --------------------------------------------------------------------------

MESSAGE_PAGE = """<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>iPhone Transfer</title>
<body style="font:17px/1.5 -apple-system,system-ui,sans-serif;margin:0;min-height:100vh;display:grid;
place-items:center;text-align:center;background:#f2f4f8;color:#1b2333">
<div style="padding:32px;max-width:320px"><div style="font-size:52px">📷</div>
<h1 style="font-size:22px;margin:12px 0 8px">%s</h1><p style="margin:0;color:#5b6577">%s</p></div>"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # reused connections: essential to send many small files quickly
    server_version = "iPhoneTransfer"
    timeout = 15  # frees a connection that went silent (iPhone left without notice)
    disable_nagle_algorithm = True  # send responses right away

    def log_message(self, fmt, *args):
        pass

    def parse_request(self):
        ok = super().parse_request()
        if ok:
            STATE.note_visit(self.client_address[0], self.headers.get("User-Agent", ""))
        return ok

    # ---- responses ----

    def send_body(self, code, body, ctype, close=False, cache=False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "max-age=86400" if cache else "no-store")
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, code, obj, close=False):
        self.send_body(code, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8", close)

    def send_page(self, name, boot):
        html = (WEB_DIR / name).read_text(encoding="utf-8")
        html = html.replace("/*BOOT*/null", json.dumps(boot).replace("</", "<\\/"))
        self.send_body(200, html.encode("utf-8"), "text/html; charset=utf-8")

    def send_message(self, code, title, text):
        self.send_body(code, (MESSAGE_PAGE % (title, text)).encode("utf-8"), "text/html; charset=utf-8")

    # ---- who is talking? ----

    def route(self):
        url = urlsplit(self.path)
        parts = [p for p in url.path.split("/") if p]
        query = {k: v[0] for k, v in parse_qs(url.query, keep_blank_values=True).items()}
        return parts, query

    def is_local(self):
        """True only for this PC's own browser (the control screen is not exposed to the network)."""
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        return self.client_address[0] in ("127.0.0.1", "::1") and host in ("127.0.0.1", "localhost")

    def api_allowed(self):
        return self.is_local() and same(self.headers.get("X-Token", ""), STATE.cfg["token"])

    def phone_action(self, parts):
        """Action requested by the iPhone ("" = the page), or None if the link is wrong."""
        if len(parts) >= 2 and parts[0] == "t" and same(parts[1], STATE.cfg["token"]):
            return parts[2] if len(parts) > 2 else ""
        return None

    def skip_body(self, length):
        """Discard an unwanted request body. False = better to close the connection."""
        if length > 64 * BLOCK:  # a chunk sent by the iPhone is 32 MB at most
            return False
        try:
            while length > 0:
                data = self.rfile.read(min(length, BLOCK))
                if not data:
                    return False
                length -= len(data)
        except OSError:
            return False
        return True

    # ---- GET ----

    def do_GET(self):
        parts, query = self.route()
        if not parts:
            if self.is_local():
                return self.send_page("pc.html", {"token": STATE.cfg["token"]})
            return self.send_message(200, "Scan the QR code", "It is shown on the PC screen.")
        if parts == ["ping"]:
            return self.send_json(200, {"app": APP_ID})
        if parts == ["icon.png"]:
            return self.send_body(200, icon_png(), "image/png", cache=True)
        if parts[0] == "api":
            return self.api_get(parts[1:], query)
        if parts[0] != "t":
            return self.send_message(404, "Page not found", "Scan the QR code shown on the PC.")
        action = self.phone_action(parts)
        if action is None:
            return self.send_message(403, "Link expired", "Scan the QR code shown on the PC again.")
        if action == "":
            self.note("page opened")
            return self.send_page("phone.html", {"pc": socket.gethostname(), "awake": awake_uri()})
        if action == "status":
            return self.status(query)
        self.send_json(404, {"error": "unknown"})

    def note(self, text):
        STATE.log(self.client_address[0], text)

    def api_get(self, parts, query):
        if not self.api_allowed():
            return self.send_json(403, {"error": "forbidden"})
        port = self.server.server_port
        if parts == ["state"]:
            return self.send_json(200, STATE.snapshot(port))
        if parts == ["journal"]:
            return self.send_json(200, [
                {"t": time.strftime("%H:%M:%S", time.localtime(t)), "ip": ip, "text": text}
                for t, ip, text in list(STATE.journal)])
        if parts == ["qr"] and query.get("ip") in STATE.ips():
            return self.send_body(200, qr.svg(phone_url(query["ip"], port)).encode("utf-8"), "image/svg+xml")
        self.send_json(404, {"error": "unknown"})

    def status(self, query):
        """Tell the iPhone where a file stands: already here, or resume from a given byte."""
        uid = query.get("uid", "")
        if not UID_RE.fullmatch(uid):
            return self.send_json(400, {"error": "bad request"})
        t = STATE.transfers.get(uid)
        if t is None:  # not seen since launch: a partial file may still be on disk
            try:
                have = (STATE.dest / INCOMING / f"{uid}.part").stat().st_size
            except OSError:
                have = 0
            self.note(f"status: unknown file, {have} bytes on disk")
            return self.send_json(200, {"done": False, "received": have})
        if not t.claim():
            return self.send_json(409, {"error": "transfer busy"})
        try:
            if t.status == "done" and t.saved.exists():
                self.note(f"status: {t.rel.name} already received")
                return self.send_json(200, t.done_info())
            t.received = t.part_size()
            self.note(f"status: {t.rel.name} at {t.received} of {t.size} bytes")
            return self.send_json(200, {"done": False, "received": t.received})
        finally:
            t.lock.release()

    # ---- POST: buttons on the PC screen ----

    def do_POST(self):
        parts, query = self.route()
        length = int(self.headers.get("Content-Length") or 0)
        if not self.skip_body(length):
            return self.send_json(413, {"error": "too large"}, close=True)
        if self.phone_action(parts) == "event":  # the iPhone page reports what is happening to it
            self.note("page: " + re.sub(r"[^\w .:,;=%+()/'-]", "", query.get("name", ""))[:160])
            return self.send_json(200, {"ok": True})
        if parts[:1] != ["api"] or not self.api_allowed():
            return self.send_json(403, {"error": "forbidden"})
        action = parts[1:]
        try:
            if action == ["open"]:
                STATE.dest.mkdir(parents=True, exist_ok=True)
                show_in_explorer(STATE.dest)
            elif action == ["reveal"]:
                t = STATE.transfers.get(query.get("uid", ""))
                if t is None or t.saved is None or not t.saved.exists():
                    return self.send_json(404, {"error": "This file was moved or deleted."})
                show_in_explorer(t.saved)
            elif action == ["choose"]:
                path = choose_folder(STATE.dest)
                if path is not None:
                    STATE.set_dest(path)
            elif action == ["unzip"]:
                STATE.set_unzip(query.get("on") == "1")
            else:
                return self.send_json(404, {"error": "unknown"})
        except OSError as exc:
            return self.send_json(500, {"error": str(exc)})
        self.send_json(200, {"ok": True})

    # ---- PUT: receive one chunk of a file ----

    def do_PUT(self):
        parts, query = self.route()
        if self.phone_action(parts) != "upload":
            return self.send_json(403, {"error": "link expired", "fatal": True}, close=True)
        try:
            length = int(self.headers.get("Content-Length") or 0)
            uid, size, offset = query["uid"], int(query["size"]), int(query.get("offset") or 0)
            mtime = float(query.get("mtime") or 0) / 1000
            if not UID_RE.fullmatch(uid) or length < 0 or offset < 0 or offset + length > size:
                raise ValueError
            rel = clean_rel_path(query["path"])
        except (KeyError, ValueError):
            return self.send_json(400, {"error": "bad request", "fatal": True}, close=True)

        t = STATE.transfer(uid, rel, size)
        if not t.claim():
            return self.send_json(409, {"error": "transfer busy"}, close=True)
        try:
            t.conn = self.connection
            if t.status == "done" and t.saved.exists():  # already here: nothing to do
                return self.send_json(200, t.done_info(), close=not self.skip_body(length))
            have = t.part_size()
            if have != offset:  # iPhone and PC disagree: realign
                t.received = have
                return self.send_json(409, {"error": "offset mismatch", "received": have},
                                      close=not self.skip_body(length))
            if offset == 0:
                t.root.mkdir(parents=True, exist_ok=True)
                if size > shutil.disk_usage(t.root).free:
                    raise DiskError("Not enough free space on the PC.")
            t.status, t.received, t.error = "receiving", have, ""
            self.note(f"chunk of {rel.name}: {length} bytes from {offset}")
            if self.receive(t, length):  # connection lost: keep what arrived so it can resume
                t.status = "paused"
                self.close_connection = True
                self.note(f"{rel.name} interrupted at {t.received} of {t.size} bytes")
                return
            if t.received < t.size:
                # The connection is closed after each chunk so the next one uses a fresh one:
                # Safari cannot send it over a connection the PC is about to release.
                self.send_json(200, {"done": False, "received": t.received}, close=True)
                self.note(f"chunk of {rel.name} received, reply sent ({t.received} of {t.size} bytes)")
                return
            finish_transfer(t, mtime)
            self.note(f"{rel.name} fully received ({t.size} bytes)")
            self.send_json(200, t.done_info())
        except DiskError as exc:
            t.status, t.error = "error", str(exc)
            self.send_json(507, {"error": str(exc), "fatal": True}, close=True)
        finally:
            t.conn = None
            t.lock.release()

    def receive(self, t, length):
        """Append `length` bytes to the partial file. Returns what is missing (0 = all received)."""
        try:
            folder = t.part.parent
            if not folder.exists():
                folder.mkdir(parents=True, exist_ok=True)
                hide(folder)
            out = open(t.part, "ab", buffering=0)
        except OSError as exc:
            raise DiskError(str(exc)) from exc
        def store(view):
            try:
                while view:
                    view = view[out.write(view):]
            except OSError as exc:
                raise DiskError(str(exc)) from exc

        sock = self.connection
        buf = memoryview(bytearray(BLOCK))
        remaining = length
        t.kicked = False
        with out:
            try:
                # 1) What the header reader already holds in memory (without waiting for the network).
                sock.settimeout(0)
                while remaining:
                    data = self.rfile.read1(min(remaining, BLOCK))
                    if not data:
                        break
                    store(memoryview(data))
                    remaining -= len(data)
                    t.received += len(data)
                # 2) The rest, read straight from the connection in 1 MB blocks.
                #    Short timeout: check often whether a resume wants to take over.
                sock.settimeout(0.5)
                silence = 0.0
                while remaining:
                    try:
                        n = sock.recv_into(buf[:min(remaining, BLOCK)])
                    except socket.timeout:
                        silence += 0.5
                        if t.kicked or silence >= self.timeout:
                            break
                        continue
                    if not n:
                        break
                    silence = 0.0
                    store(buf[:n])
                    remaining -= n
                    t.received += n
                    t.updated = time.time()
            except OSError:  # connection cut
                pass
            finally:
                try:
                    sock.settimeout(self.timeout)
                except OSError:
                    pass
        return remaining

    # ---- DELETE: cancelled from the iPhone ----

    def do_DELETE(self):
        parts, query = self.route()
        if self.phone_action(parts) != "upload":
            return self.send_json(403, {"error": "link expired"})
        t = STATE.transfers.get(query.get("uid", ""))
        if t is not None and t.status != "done" and t.claim():
            try:
                t.status, t.received = "cancelled", 0
                try:
                    t.part.unlink()
                except OSError:
                    pass
            finally:
                t.lock.release()
        self.send_json(200, {"ok": True})


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64
    # On Windows, "reuse address" would let two instances listen on the same port.
    allow_reuse_address = sys.platform != "win32"

    def server_bind(self):
        if sys.platform == "win32":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def verify_request(self, request, client_address):
        STATE.note_visit(client_address[0])  # trace any connection, even if nothing readable follows
        return True

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], OSError):
            return  # the iPhone hung up midway: harmless, it will resume
        super().handle_error(request, client_address)


def already_running(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/ping", timeout=0.6) as resp:
            return json.load(resp).get("app") == APP_ID
    except (OSError, ValueError):
        return False


def main():
    global STATE
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="iPhone -> PC file transfer over Wi-Fi.")
    parser.add_argument("--port", type=int, help="listening port (default: the one in config.json)")
    parser.add_argument("--dest", help="destination folder for this session")
    parser.add_argument("--host", default="0.0.0.0", help=argparse.SUPPRESS)
    parser.add_argument("--no-window", action="store_true", help="do not open the PC screen")
    args = parser.parse_args()

    cfg = load_config()
    wanted = args.port or cfg["port"]

    server = None
    for port in range(wanted, wanted + 10):
        try:
            server = Server((args.host, port), Handler)
            break
        except OSError:
            if already_running(port):  # double-click while the app is already running
                print("The app is already running: opening its screen.")
                if not args.no_window:
                    open_window(f"http://127.0.0.1:{port}/")
                return 0
    if server is None:
        print(f"Could not open a port between {wanted} and {wanted + 9}.")
        return 1

    STATE = State(cfg)
    if args.dest:
        STATE.session_dest = Path(args.dest).resolve()
    try:
        STATE.dest.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"Destination folder unavailable ({exc}).")
        return 1
    purge_stale_parts(STATE.dest)

    ips = lan_ips()
    print()
    print("  iPhone -> PC transfer")
    print("  " + "-" * 21)
    if ips:
        print(f"  Address for the iPhone: {phone_url(ips[0], port)}")
    else:
        print("  No network found: check that the PC is connected to Wi-Fi.")
    print(f"  Destination folder    : {STATE.dest}")
    print()
    print("  Keep this window open during transfers.")
    print("  Close it to stop the app.")
    print()

    if not args.no_window:
        threading.Timer(0.4, open_window, [f"http://127.0.0.1:{port}/"]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
