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

UA = "Mozilla/5.0 (compatible; OpenDM/0.1)"
CHUNK = 64 * 1024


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


def headers_for(url, extra=None):
    u = urllib.parse.urlparse(url)
    h = {"User-Agent": UA, "Referer": f"{u.scheme}://{u.netloc}/", "Accept": "*/*"}
    h.update(extra or {})
    return h


def probe(url):
    """Return (final_url, size or None, supports_ranges, filename, content_type)."""
    try:
        r = urllib.request.urlopen(urllib.request.Request(
            url, headers=headers_for(url, {"Range": "bytes=0-0"})), timeout=20)
    except urllib.error.HTTPError:
        # some servers reject Range; try a plain request (no resume then)
        r = urllib.request.urlopen(urllib.request.Request(url, headers=headers_for(url)), timeout=20)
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
    def __init__(self, url, folder, connections=8):
        self.url = url.strip()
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
        final, size, ranges, name, ctype = probe(self.url)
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

    def _run_video(self):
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
        opts = {
            "outtmpl": os.path.join(self.folder, "%(title).120B [%(id)s].%(ext)s"),
            "progress_hooks": [hook], "logger": Quiet(), "noplaylist": True,
            "continuedl": True, "retries": 8, "fragment_retries": 8,
            "concurrent_fragment_downloads": self.connections,
        }
        deno = find_deno()
        if deno:
            opts["js_runtimes"] = {"deno": {"path": deno}}
        ffmpeg = find_ffmpeg()
        if ffmpeg:
            opts.update({"ffmpeg_location": ffmpeg, "format": "bv*+ba/b",
                         "merge_output_format": "mp4"})
        else:  # no ffmpeg: pick a single ready-made file
            opts["format"] = "b[ext=mp4]/b"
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
            elif "403" in msg or "format is not available" in msg:
                msg += "  -- YouTube changed something. Build a fresh OpenDM.exe to get the newest yt-dlp."
            self.error = msg[:300]
            self.status = "Error"

    def _worker(self, p, part):
        retries = 0
        while not self.stop.is_set() and p["pos"] <= p["end"] and retries <= 8:
            try:
                req = urllib.request.Request(self.url, headers=headers_for(
                    self.url, {"Range": f"bytes={p['pos']}-{p['end']}"}))
                with urllib.request.urlopen(req, timeout=20) as r, open(part, "r+b") as f:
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
        req = urllib.request.Request(self.url, headers=headers_for(self.url))
        with urllib.request.urlopen(req, timeout=30) as r, open(part, "wb") as f:
            while not self.stop.is_set():
                data = r.read(CHUNK)
                if not data:
                    return True
                f.write(data)
                self._single_done += len(data)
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
                if n > 8192:
                    raise ValueError
                link = str(json.loads(self.rfile.read(n)).get("url", "")).strip()
                if not re.match(r"https?://\S+$", link):
                    raise ValueError
            except Exception:
                return self._send(400, b"bad request")
            on_url(link)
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
def gui():
    import tkinter as tk
    from tkinter import ttk, filedialog

    root = tk.Tk()
    root.title("OpenDM - Free Download Manager")
    root.geometry("860x420")
    url = tk.StringVar()
    folder = tk.StringVar(value=os.path.join(os.path.expanduser("~"), "Downloads"))
    conns = tk.IntVar(value=8)
    incoming = queue.Queue()
    start_server(incoming.put)
    auto = tk.BooleanVar(value=False)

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
        u = (url.get() if typed else u).strip()
        if not u:
            return
        d = Download(u, folder.get(), conns.get())
        iid = tree.insert("", "end", text=u, values=("?", "0%", "", "Queued"))
        items[iid] = d
        last[iid] = (0, time.time())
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

    watch_clip()
    refresh()
    root.mainloop()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="OpenDM - free open-source download manager")
    ap.add_argument("url", nargs="?")
    ap.add_argument("-o", "--output", default=os.path.join(os.path.expanduser("~"), "Downloads"))
    ap.add_argument("-n", "--connections", type=int, default=8)
    a = ap.parse_args()
    if a.url:
        cli(a.url, a.output, a.connections)
    else:
        gui()
