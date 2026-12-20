#!/usr/bin/env python3
"""
OpenDM - a free & open-source download manager (MIT License).

Features
  * Multi-connection (segmented) downloading for higher speed
  * Pause / Resume, and resume after restart or network failure
  * Auto retry on connection errors
  * Simple GUI (Tkinter) + command line mode
  * Zero dependencies: only Python 3.8+ standard library

Run GUI :  python opendm.py
Run CLI :  python opendm.py URL [-o FOLDER] [-n CONNECTIONS]

Only download files you have the right to download.
"""
import argparse
import json
import os
import queue
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

# a windowed .exe has no console; make print()/library output harmless
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

VERSION = "0.4"
UA = f"Mozilla/5.0 (compatible; OpenDM/{VERSION})"
CHUNK = 64 * 1024


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    """Never send the browser's cookies to a different site after a redirect."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.parse.urlparse(newurl).netloc != urllib.parse.urlparse(req.full_url).netloc:
            for h in ("Cookie", "Authorization"):
                new.headers.pop(h, None)
                new.unredirected_hdrs.pop(h, None)
        return new


OPENER = urllib.request.build_opener(SafeRedirect)


def human(n):
    if n is None:
        return "?"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} PB"


class NotDirect(Exception):
    """The link is a web page (YouTube, Facebook...), not a plain file."""


def find_ffmpeg():
    """ffmpeg joins video+audio streams. Use the system one, or the bundled one."""
    import shutil
    path = shutil.which("ffmpeg")
    if path:
        return path
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def find_deno():
    """YouTube needs a JavaScript engine (Deno). The .exe carries its own copy."""
    import shutil
    base = getattr(sys, "_MEIPASS", None)
    for name in ("deno.exe", "deno"):
        if base and os.path.exists(os.path.join(base, name)):
            return os.path.join(base, name)
    return shutil.which("deno")


def clean_cookies(raw):
    """Cookies sent by the browser extension -> safe list (no tabs/newlines)."""
    out = []
    if isinstance(raw, list):
        for c in raw[:400]:
            if isinstance(c, dict) and c.get("name") is not None and c.get("domain"):
                f = lambda k: re.sub(r"[\t\r\n]", "", str(c.get(k) or ""))[:4000]
                try:
                    exp = int(c.get("expires") or 0)
                except (TypeError, ValueError):
                    exp = 0
                out.append({"domain": f("domain"), "path": f("path") or "/", "name": f("name"),
                            "value": f("value"), "secure": bool(c.get("secure")),
                            "httpOnly": bool(c.get("httpOnly")), "expires": exp})
    return out


def cookies_to_header(url, cookies):
    """Cookie header for one address (only cookies that belong to that site)."""
    u = urllib.parse.urlparse(url)
    host, path = u.hostname or "", u.path or "/"
    parts = []
    for c in cookies:
        dom = c["domain"].lstrip(".")
        if not dom or not (host == dom or host.endswith("." + dom)):
            continue
        if not path.startswith(c["path"] or "/"):
            continue
        if c["secure"] and u.scheme != "https":
            continue
        parts.append(f"{c['name']}={c['value']}")
    return "; ".join(parts)


def write_cookie_file(cookies):
    """Temporary cookies.txt for yt-dlp (deleted right after the download)."""
    import tempfile
    fd, path = tempfile.mkstemp(prefix="opendm_", suffix=".txt")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("# Netscape HTTP Cookie File\n")
        for c in cookies:
            dom = ("#HttpOnly_" if c["httpOnly"] else "") + c["domain"]
            f.write("\t".join([dom, "TRUE" if c["domain"].startswith(".") else "FALSE",
                               c["path"] or "/", "TRUE" if c["secure"] else "FALSE",
                               str(c["expires"]), c["name"], c["value"]]) + "\n")
    return path


def headers_for(url, extra=None):
    u = urllib.parse.urlparse(url)
    h = {"User-Agent": UA, "Referer": f"{u.scheme}://{u.netloc}/", "Accept": "*/*"}
    h.update(extra or {})
    return h


def probe(url, extra=None):
    """Return (final_url, size or None, supports_ranges, filename, content_type)."""
    try:
        r = OPENER.open(urllib.request.Request(
            url, headers=headers_for(url, dict(extra or {}, Range="bytes=0-0"))), timeout=20)
    except urllib.error.HTTPError:
        # some servers reject Range; try a plain request (no resume then)
        r = OPENER.open(urllib.request.Request(url, headers=headers_for(url, extra)), timeout=20)
    with r:
        final = r.geturl()
        cr = r.headers.get("Content-Range")
        if r.status == 206 and cr and cr.split("/")[-1].isdigit():
            size, ranges = int(cr.split("/")[-1]), True
        else:
            cl = r.headers.get("Content-Length")
            size, ranges = (int(cl) if cl and cl.isdigit() else None), False
        ctype = (r.headers.get("Content-Type") or "").lower()
        name = None
        cd = r.headers.get("Content-Disposition", "")
        m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', cd, re.I)
        if m:
            name = urllib.parse.unquote(m.group(1))
        if not name:
            name = os.path.basename(urllib.parse.unquote(urllib.parse.urlparse(final).path))
        name = re.sub(r'[\\/:*?"<>|]', "_", name or "") or "download"
    return final, size, ranges, name, ctype


def unique_path(folder, name):
    base, ext = os.path.splitext(name)
    path, i = os.path.join(folder, name), 1
    while os.path.exists(path) or os.path.exists(path + ".part"):
        path = os.path.join(folder, f"{base} ({i}){ext}")
        i += 1
    return path


class Download:
    def __init__(self, url, folder, connections=8, cookie=None, referer=None, cookies=None):
        self.url = url.strip()
        self.cookies = cookies or []     # login cookies from the browser (list)
        self._cookiefile = None
        self.extra = {}          # browser cookie / referer for protected downloads
        if cookie:
            self.extra["Cookie"] = re.sub(r"[\r\n]", "", cookie)
        if referer:
            self.extra["Referer"] = re.sub(r"[\r\n]", "", referer)
        self.folder = folder
        self.connections = max(1, min(32, int(connections)))
        self.name = self.url
        self.size = None
        self.ranges = False
        self.parts = []          # each: {"start", "end", "pos"}
        self.status = "Queued"   # Queued/Downloading/Paused/Done/Error
        self.error = ""
        self.note = ""
        self.mode = "file"      # "file" or "video"
        self.chooser = None     # GUI asks quality/format through this
        self.choice = None
        self._vparts = {}
        self.stop = threading.Event()
        self._thread = None
        self._single_done = 0
        self.path = None

    # ---------- progress ----------
    @property
    def downloaded(self):
        if self.ranges:
            return sum(p["pos"] - p["start"] for p in self.parts)
        if self.mode == "video":
            return sum(v[0] for v in self._vparts.values())
        return self._single_done

    @property
    def percent(self):
        if self.status == "Done":
            return 100.0
        return (self.downloaded * 100.0 / self.size) if self.size else 0.0

    # ---------- control ----------
    def start(self):
        """Start or resume."""
        if self._thread and self._thread.is_alive():
            return
        self.stop.clear()
        self.error = ""
        self.status = "Downloading"
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def pause(self):
        if self.status == "Downloading":
            self.stop.set()
            self.status = "Paused"

    def join(self):
        if self._thread:
            self._thread.join()

    # ---------- internals ----------
    def _prepare(self):
        if self.path:
            return
        os.makedirs(self.folder, exist_ok=True)
        if self.cookies and "Cookie" not in self.extra:
            hdr = cookies_to_header(self.url, self.cookies)
            if hdr:
                self.extra["Cookie"] = hdr
        final, size, ranges, name, ctype = probe(self.url, self.extra)
        if urllib.parse.urlparse(final).netloc != urllib.parse.urlparse(self.url).netloc:
            self.extra.pop("Cookie", None)   # other site now: do not share cookies
        if ctype.startswith("text/html") and not os.path.splitext(name)[1] in (".html", ".htm"):
            raise NotDirect()
        self.url, self.size, self.ranges, self.name = final, size, ranges, name
        self.path = unique_path(self.folder, name)
        part = self.path + ".part"
        state = self.path + ".state"
        if ranges and size:
            n = self.connections if size > 1024 * 1024 else 1
            step = size // n
            self.parts = [
                {"start": i * step, "end": (size - 1 if i == n - 1 else (i + 1) * step - 1),
                 "pos": i * step}
                for i in range(n)
            ]
            with open(part, "wb") as f:
                f.truncate(size)
        self._save_state(state)

    def _save_state(self, state=None):
        state = state or (self.path + ".state")
        with open(state, "w") as f:
            json.dump({"url": self.url, "size": self.size, "ranges": self.ranges,
                       "parts": self.parts}, f)

    def _run(self):
        try:
            try:
                self._prepare()
            except NotDirect:
                self._run_video()
                return
            part = self.path + ".part"
            if self.ranges and self.size:
                workers = [threading.Thread(target=self._worker, args=(p, part), daemon=True)
                           for p in self.parts]
                for w in workers:
                    w.start()
                last = time.time()
                while any(w.is_alive() for w in workers):
                    time.sleep(0.3)
                    if time.time() - last > 3:
                        self._save_state()
                        last = time.time()
                self._save_state()
                complete = all(p["pos"] > p["end"] for p in self.parts)
            else:
                complete = self._single(part)
            if self.error:
                self.status = "Error"
            elif complete:
                os.replace(part, self.path)
                for ext in (".state",):
                    try:
                        os.remove(self.path + ext)
                    except OSError:
                        pass
                self.status = "Done"
            else:
                self.status = "Paused"
        except Exception as e:  # network / disk problems
            self.error = str(e)
            self.status = "Error"

    def _peek(self, yt_dlp, base):
        """Look at the video first: its title and the qualities it really has."""
        fallback = [(f"{h}p", {"mode": "best", "height": h}) for h in (1080, 720, 480, 360, 240)]
        try:
            info = {}
            for process in (False, True):
                try:
                    with yt_dlp.YoutubeDL(dict(base, skip_download=True)) as y:
                        info = y.extract_info(self.url, download=False, process=process) or {}
                except Exception:
                    info = {}
                if any(f.get("vcodec") != "none" for f in info.get("formats") or []):
                    break
            best = {}
            for f in info.get("formats") or []:
                if f.get("vcodec") == "none" or f.get("ext") == "mhtml" or f.get("format_note") == "storyboard":
                    continue
                h = f.get("height")
                if not h and not f.get("format_id"):
                    continue                      # nothing we could select later
                key = ("h", int(h)) if h else ("id", str(f.get("format_id")))
                score = f.get("tbr") or f.get("filesize") or 0
                if key not in best or score > best[key][0]:
                    best[key] = (score, f)
            known = sorted((k for k in best if k[0] == "h"), key=lambda k: -k[1])
            other = sorted((k for k in best if k[0] == "id"), key=lambda k: -(best[k][0] or 0))
            options = []
            for k in known + other:
                f = best[k][1]
                size = f.get("filesize") or f.get("filesize_approx")
                name = f"{k[1]}p" if k[0] == "h" else str(f.get("format_note") or f.get("format_id"))
                label = name + (f"  (~{human(size)})" if size else "")
                options.append((label, {"mode": "id", "fid": k[1]} if k[0] == "id"
                                else {"mode": "best", "height": k[1]}))
            title = info.get("title") or info.get("webpage_url_basename") or info.get("id")
            return {"title": title, "duration": info.get("duration"), "options": options or fallback}
        except Exception:
            return {"title": None, "duration": None, "options": fallback}

    def _run_video(self):
        cf = write_cookie_file(self.cookies) if self.cookies else None
        self._cookiefile = cf
        try:
            self._run_video_inner()
        finally:
            if cf:                         # never leave login cookies lying around
                try:
                    os.remove(cf)
                except OSError:
                    pass

    def _run_video_inner(self):
        """Web-page links (YouTube, Facebook, ...) are handled by yt-dlp."""
        try:
            import yt_dlp
        except ImportError:
            self.error = "Video links need yt-dlp:  pip install yt-dlp  (the .exe has it built in)"
            self.status = "Error"
            return
        self.mode = "video"
        owner = self

        class Quiet:  # no console in the .exe, so keep yt-dlp silent
            def debug(self, m): pass
            def info(self, m): pass
            def warning(self, m): pass
            def error(self, m): owner.note = str(m)[:80]

        def hook(d):
            if owner.stop.is_set():
                raise RuntimeError("paused")
            title = (d.get("info_dict") or {}).get("title")
            if title:
                owner.name = title
            fn = d.get("filename") or ""
            if d.get("status") == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                owner._vparts[fn] = (d.get("downloaded_bytes") or 0, total)
            elif d.get("status") == "finished":
                size = d.get("total_bytes") or d.get("downloaded_bytes") or 0
                owner._vparts[fn] = (size, size)
            owner.size = sum(v[1] for v in owner._vparts.values()) or None

        os.makedirs(self.folder, exist_ok=True)
        base = {"logger": Quiet(), "noplaylist": True}
        if self._cookiefile:
            base["cookiefile"] = self._cookiefile
        deno = find_deno()
        if deno:
            base["js_runtimes"] = {"deno": {"path": deno}}
        ffmpeg = find_ffmpeg()

        # ask the person: quality / format (only when a window is there to ask)
        if self.chooser and self.choice is None:
            self.note = "Checking video..."
            info = self._peek(yt_dlp, base)
            if info.get("title"):
                self.name = info["title"]
            self.choice = self.chooser(self, info)
            self.note = ""
            if self.choice is None:
                self.status = "Cancelled"
                return
        choice = self.choice or {}

        opts = dict(base)
        opts.update({
            "outtmpl": os.path.join(self.folder, "%(title).120B [%(id)s].%(ext)s"),
            "progress_hooks": [hook], "continuedl": True, "retries": 8,
            "fragment_retries": 8, "concurrent_fragment_downloads": self.connections,
        })
        if ffmpeg:
            opts["ffmpeg_location"] = ffmpeg
        mode = choice.get("mode", "best")
        if choice.get("kind") == "audio":
            opts["format"] = "ba/b"
            if ffmpeg:
                opts["postprocessors"] = [{"key": "FFmpegExtractAudio",
                                           "preferredcodec": "mp3", "preferredquality": "192"}]
        else:
            if mode == "lowest":
                opts["format"] = "wv*+wa/w" if ffmpeg else "w[ext=mp4]/w"
            elif mode == "id":
                fid = choice["fid"]
                opts["format"] = f"{fid}[acodec!=none]/{fid}+ba/{fid}" if ffmpeg else f"{fid}/b"
            else:
                h = choice.get("height")
                cap = f"[height<=?{h}]" if h else ""
                opts["format"] = f"bv*{cap}+ba/b{cap}" if ffmpeg else f"b{cap}[ext=mp4]/b{cap}/b"
            if ffmpeg:
                opts["merge_output_format"] = choice.get("container", "mp4")
                if opts["merge_output_format"] == "mp4" and mode != "id":
                    opts["format_sort"] = ["res", "vcodec:h264", "acodec:m4a"]
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(self.url, download=True)
                done = (info.get("requested_downloads") or [{}])[0].get("filepath")
                self.path = done or ydl.prepare_filename(info)
            self.name = os.path.basename(self.path)
            try:
                self.size = os.path.getsize(self.path)
            except OSError:
                pass
            self.status = "Done"
        except Exception as e:
            if self.stop.is_set():
                self.status = "Paused"   # user pressed Pause, press Resume to continue
                return
            msg = str(e).replace("ERROR: ", "")
            if "Unsupported URL" in msg:
                msg = "Not a file link and not a supported video site."
            elif "not a bot" in msg or "Sign in" in msg:
                msg = "YouTube asks for a sign-in (bot check). Try again later or on another network."
            elif any(k in msg.lower() for k in ("registered users", "log in", "login", "logged-in", "cookies", "private", "no video found")):
                msg = ("This video needs your login. Use the browser extension's Download button "
                       "while you are logged in there (it sends your login to OpenDM).")
            elif "403" in msg or "format is not available" in msg:
                msg += "  -- YouTube changed something. Build a fresh OpenDM.exe to get the newest yt-dlp."
            self.error = msg[:300]
            self.status = "Error"

    def _worker(self, p, part):
        retries = 0
        while not self.stop.is_set() and p["pos"] <= p["end"] and retries <= 8:
            try:
                req = urllib.request.Request(self.url, headers=headers_for(
                    self.url, dict(self.extra, Range=f"bytes={p['pos']}-{p['end']}")))
                with OPENER.open(req, timeout=20) as r, open(part, "r+b") as f:
                    if r.status != 206:
                        raise IOError("Server stopped supporting resume")
                    f.seek(p["pos"])
                    while not self.stop.is_set() and p["pos"] <= p["end"]:
                        data = r.read(min(CHUNK, p["end"] - p["pos"] + 1))
                        if not data:
                            break
                        f.write(data)
                        p["pos"] += len(data)
                        retries = 0
            except urllib.error.HTTPError as e:
                if e.code in (408, 429, 500, 502, 503, 504) and retries < 8:
                    retries += 1
                    self.note = f"Retrying ({e.code})..."
                    time.sleep(min(2 * retries, 10))
                    continue
                self.error = f"HTTP {e.code}: server refused the download"
                self.stop.set()
                return
            except Exception as e:
                retries += 1
                self.note = f"Retrying: {e}"[:60]
                if retries > 8:
                    self.error = str(e)
                    self.stop.set()
                    return
                time.sleep(min(2 * retries, 10))

    def _single(self, part):
        """Fallback for servers without Range support (no resume possible)."""
        self._single_done = 0
        req = urllib.request.Request(self.url, headers=headers_for(self.url, self.extra))
        with OPENER.open(req, timeout=30) as r, open(part, "wb") as f:
            while not self.stop.is_set():
                data = r.read(CHUNK)
                if not data:
                    return True
                f.write(data)
                self._single_done += len(data)
        return False


# ================= tray icon + start with Windows =================
def setup_tray(cmdq):
    """Little icon near the clock so OpenDM can keep running after the window is closed."""
    try:
        import pystray
        from PIL import Image, ImageDraw
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.ellipse([0, 0, 63, 63], fill=(30, 136, 229, 255))
        d.rectangle([27, 14, 37, 36], fill="white")
        d.polygon([(18, 32), (46, 32), (32, 49)], fill="white")
        d.rectangle([16, 52, 48, 56], fill="white")
        menu = pystray.Menu(
            pystray.MenuItem("Open OpenDM", lambda: cmdq.put("show"), default=True),
            pystray.MenuItem("Quit", lambda: cmdq.put("quit")))
        icon = pystray.Icon("OpenDM", img, "OpenDM", menu)
        threading.Thread(target=icon.run, daemon=True).start()
        return icon
    except Exception:
        return None


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def is_autostart():
    if not sys.platform.startswith("win"):
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, "OpenDM")
        return True
    except Exception:
        return False


def set_autostart(on):
    """Windows only. Returns True when it worked."""
    if not sys.platform.startswith("win"):
        return False
    try:
        import winreg
        cmd = f'"{sys.executable}" --minimized' if getattr(sys, "frozen", False) \
            else f'"{sys.executable}" "{os.path.abspath(__file__)}" --minimized'
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            if on:
                winreg.SetValueEx(k, "OpenDM", 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(k, "OpenDM")
                except FileNotFoundError:
                    pass
        return True
    except Exception:
        return False


# ================= browser extension bridge =================
PORT = 9614


def start_server(on_url):
    """Tiny local server (127.0.0.1 only). The browser extension sends links here.
    Only requests coming from a browser *extension* are accepted, so websites cannot use it."""
    import http.server

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body=b"ok"):
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self._send(200, b"OpenDM is running")

        def do_OPTIONS(self):
            self._send(200, b"")

        def do_POST(self):
            origin = self.headers.get("Origin", "")
            host = self.headers.get("Host", "")
            if not origin.startswith(("chrome-extension://", "moz-extension://")) \
                    or host not in (f"127.0.0.1:{PORT}", f"localhost:{PORT}"):
                return self._send(403, b"forbidden")
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 65536:
                    raise ValueError
                data = json.loads(self.rfile.read(n))
                link = str(data.get("url", "")).strip()
                if not re.match(r"https?://\S+$", link):
                    raise ValueError
                job = {"url": link, "cookie": str(data.get("cookie") or "")[:16000],
                       "referer": str(data.get("referer") or "")[:2000],
                       "cookies": clean_cookies(data.get("cookies"))}
            except Exception:
                return self._send(400, b"bad request")
            on_url(job)
            self._send(200)

    try:
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), H)
    except OSError:  # port busy (OpenDM already open elsewhere)
        return None
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


# ======================= CLI =======================
def cli(url, folder, n):
    d = Download(url, folder, n)
    d.start()
    last, t0 = 0, time.time()
    try:
        while d.status in ("Queued", "Downloading"):
            time.sleep(1)
            cur = d.downloaded
            print(f"\r{d.name[:40]:40} {d.percent:5.1f}%  {human(cur)} / {human(d.size)}  "
                  f"{human(cur - last)}/s   ", end="", flush=True)
            last = cur
    except KeyboardInterrupt:
        d.pause()
        d.join()
        print("\nPaused. Run the same command again to resume.")
        return
    d.join()
    print(f"\n{d.status}: {d.path}" + (f"  ({d.error})" if d.error else ""))


# ======================= GUI =======================
def gui(start_hidden=False):
    import tkinter as tk
    from tkinter import ttk, filedialog

    root = tk.Tk()
    root.title(f"OpenDM {VERSION} - Free Download Manager")
    root.geometry("860x420")
    url = tk.StringVar()
    folder = tk.StringVar(value=os.path.join(os.path.expanduser("~"), "Downloads"))
    conns = tk.IntVar(value=8)
    incoming = queue.Queue()
    start_server(incoming.put)
    auto = tk.BooleanVar(value=False)
    askq = tk.BooleanVar(value=True)
    startup = tk.BooleanVar(value=is_autostart())
    cmdq, ask_q = queue.Queue(), queue.Queue()
    tray = setup_tray(cmdq)

    top = ttk.Frame(root, padding=8)
    top.pack(fill="x")
    top.columnconfigure(1, weight=1)
    ttk.Label(top, text="URL").grid(row=0, column=0, sticky="w")
    ttk.Entry(top, textvariable=url).grid(row=0, column=1, sticky="ew", padx=6)
    ttk.Button(top, text="Download", command=lambda: add()).grid(row=0, column=2)
    ttk.Label(top, text="Save to").grid(row=1, column=0, sticky="w", pady=4)
    ttk.Entry(top, textvariable=folder).grid(row=1, column=1, sticky="ew", padx=6)
    ttk.Button(top, text="Browse", command=lambda: folder.set(
        filedialog.askdirectory() or folder.get())).grid(row=1, column=2)
    ttk.Label(top, text="Connections").grid(row=2, column=0, sticky="w")
    ttk.Spinbox(top, from_=1, to=32, textvariable=conns, width=5).grid(row=2, column=1, sticky="w", padx=6)
    ttk.Checkbutton(top, text="Auto-add copied links", variable=auto).grid(row=2, column=2)
    opt = ttk.Frame(top)
    opt.grid(row=3, column=1, sticky="w", pady=2)
    ttk.Checkbutton(opt, text="Ask quality/format for video links", variable=askq).pack(side="left")
    ttk.Checkbutton(opt, text="Start with Windows", variable=startup,
                    command=lambda: startup.set(set_autostart(startup.get()) and startup.get())
                    ).pack(side="left", padx=12)

    cols = ("size", "progress", "speed", "status")
    tree = ttk.Treeview(root, columns=cols, show="tree headings", height=10)
    tree.heading("#0", text="File")
    tree.column("#0", width=320)
    for c, w in zip(cols, (90, 90, 100, 200)):
        tree.heading(c, text=c.capitalize())
        tree.column(c, width=w)
    tree.pack(fill="both", expand=True, padx=8)

    items, last = {}, {}

    def add(u=None):
        typed = u is None
        extra = u if isinstance(u, dict) else {}
        u = (url.get() if typed else (extra.get("url") if extra else u)).strip()
        if not u:
            return
        d = Download(u, folder.get(), conns.get(), extra.get("cookie"), extra.get("referer"),
                     extra.get("cookies"))
        iid = tree.insert("", "end", text=u, values=("?", "0%", "", "Queued"))
        items[iid] = d
        last[iid] = (0, time.time())
        if askq.get():
            d.chooser = chooser
        d.start()
        if typed:
            url.set("")

    def selected():
        return [items[i] for i in tree.selection() if i in items]

    bar = ttk.Frame(root, padding=8)
    bar.pack(fill="x")
    ttk.Button(bar, text="Pause", command=lambda: [d.pause() for d in selected()]).pack(side="left")
    ttk.Button(bar, text="Resume", command=lambda: [d.start() for d in selected()]).pack(side="left", padx=6)

    def remove():
        for i in tree.selection():
            items[i].pause()
            items.pop(i, None)
            tree.delete(i)
    ttk.Button(bar, text="Remove", command=remove).pack(side="left")

    def open_folder():
        p = folder.get()
        os.makedirs(p, exist_ok=True)
        if sys.platform.startswith("win"):
            os.startfile(p)
        elif sys.platform == "darwin":
            os.system(f'open "{p}"')
        else:
            os.system(f'xdg-open "{p}"')
    ttk.Button(bar, text="Open folder", command=open_folder).pack(side="left", padx=6)

    def refresh():
        try:
            while True:                      # links sent by the browser extension
                add(incoming.get_nowait())
        except queue.Empty:
            pass
        try:
            while True:                      # clicks on the tray icon
                cmd = cmdq.get_nowait()
                if cmd == "show":
                    show_window()
                elif cmd == "quit":
                    quit_app()
                    return
        except queue.Empty:
            pass
        for iid in [i for i, d in items.items() if d.status == "Cancelled"]:
            items.pop(iid)
            tree.delete(iid)
        for iid, d in items.items():
            prev, t = last[iid]
            now = time.time()
            cur = d.downloaded
            speed = (cur - prev) / max(now - t, 0.001) if d.status == "Downloading" else 0
            last[iid] = (cur, now)
            status = d.status + (f": {d.error[:60]}" if d.error else (f" - {d.note}" if d.note and d.status == "Downloading" else ""))
            tree.item(iid, text=d.name, values=(
                human(d.size), f"{d.percent:.0f}%", f"{human(speed)}/s" if speed else "", status))
        root.after(700, refresh)

    def details(_event=None):
        from tkinter import messagebox
        for d in selected():
            messagebox.showinfo("OpenDM", f"{d.name}\n\nStatus: {d.status}\n"
                                f"{d.error or d.note or ''}\n\nLink: {d.url}")
    tree.bind("<Double-1>", details)

    def show_window():
        root.deiconify()
        root.lift()
        root.focus_force()

    def quit_app():
        for d in items.values():
            d.pause()
        time.sleep(0.6)                      # let running parts save their place
        if tray:
            try:
                tray.stop()
            except Exception:
                pass
        root.destroy()

    told = {"x": False}

    def on_close():
        if tray:                             # keep working in the background
            root.withdraw()
            if not told["x"]:
                told["x"] = True
                try:
                    tray.notify("OpenDM keeps running here. Right-click this icon to quit.", "OpenDM")
                except Exception:
                    pass
        else:
            quit_app()

    def chooser(d, info):                    # called from a download thread
        box, ev = {}, threading.Event()
        ask_q.put((d, info, box, ev))
        ev.wait()
        return box.get("choice")

    def show_dialog(d, info, box, ev):
        show_window()
        dlg = tk.Toplevel(root)
        dlg.title("OpenDM - choose quality")
        dlg.transient(root)
        dlg.attributes("-topmost", True)
        dlg.resizable(False, False)
        ttk.Label(dlg, text=(info.get("title") or d.url)[:90], wraplength=380,
                  font=("", 10, "bold")).grid(row=0, column=0, columnspan=2, padx=14, pady=(14, 4), sticky="w")
        if info.get("duration"):
            m, sec = divmod(int(info["duration"]), 60)
            ttk.Label(dlg, text=f"Length: {m}:{sec:02d}").grid(row=1, column=0, columnspan=2, padx=14, sticky="w")
        kind = tk.StringVar(value="video")
        ttk.Radiobutton(dlg, text="Video", variable=kind, value="video").grid(row=2, column=0, padx=14, pady=(10, 0), sticky="w")
        ttk.Radiobutton(dlg, text="Audio only (MP3)", variable=kind, value="audio").grid(row=2, column=1, pady=(10, 0), sticky="w")
        ttk.Label(dlg, text="Quality").grid(row=3, column=0, padx=14, pady=6, sticky="w")
        opts_list = info.get("options") or []
        quality = ttk.Combobox(dlg, values=["Best available"] + [o[0] for o in opts_list]
                               + ["Lowest (smallest file)"], state="readonly", width=34)
        quality.current(0)
        quality.grid(row=3, column=1, sticky="w")
        ttk.Label(dlg, text="Format").grid(row=4, column=0, padx=14, sticky="w")
        cont = ttk.Combobox(dlg, values=["mp4", "mkv"], state="readonly", width=34)
        cont.current(0)
        cont.grid(row=4, column=1, sticky="w")
        btns = ttk.Frame(dlg)
        btns.grid(row=5, column=0, columnspan=2, pady=14)

        def finish(ok):
            if ok:
                i = quality.current()
                ch = {"kind": kind.get(), "container": cont.get(), "mode": "best"}
                if i == len(opts_list) + 1:
                    ch["mode"] = "lowest"
                elif i > 0:
                    ch.update(opts_list[i - 1][1])
                box["choice"] = ch
            ev.set()
            dlg.destroy()

        ttk.Button(btns, text="Download", command=lambda: finish(True)).pack(side="left", padx=6)
        ttk.Button(btns, text="Cancel", command=lambda: finish(False)).pack(side="left", padx=6)
        dlg.protocol("WM_DELETE_WINDOW", lambda: finish(False))
        dlg.bind("<Return>", lambda e: finish(True))
        try:
            dlg.wait_visibility()
            dlg.grab_set()
        except tk.TclError:
            pass
        dlg.wait_window()

    def poll_ask():
        try:
            d, info, box, ev = ask_q.get_nowait()
        except queue.Empty:
            root.after(500, poll_ask)
            return
        try:
            show_dialog(d, info, box, ev)
        finally:
            ev.set()
            root.after(300, poll_ask)

    seen = {"clip": ""}

    def watch_clip():
        try:
            c = root.clipboard_get().strip()
        except Exception:
            c = ""
        if c != seen["clip"]:
            seen["clip"] = c
            if auto.get() and re.match(r"https?://\S+$", c):
                add(c)
        root.after(1000, watch_clip)

    root.protocol("WM_DELETE_WINDOW", on_close)
    if start_hidden:
        root.withdraw() if tray else root.iconify()
    watch_clip()
    poll_ask()
    refresh()
    root.mainloop()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="OpenDM - free open-source download manager")
    ap.add_argument("url", nargs="?")
    ap.add_argument("-o", "--output", default=os.path.join(os.path.expanduser("~"), "Downloads"))
    ap.add_argument("-n", "--connections", type=int, default=8)
    ap.add_argument("--minimized", action="store_true", help="start hidden in the tray")
    a = ap.parse_args()
    if a.url:
        cli(a.url, a.output, a.connections)
    else:
        gui(a.minimized)
