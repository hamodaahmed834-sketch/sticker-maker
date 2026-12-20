#!/usr/bin/env python3
"""Sticker service: POST /make {urls:[...]} -> downloads videos, cuts 3 clips each,
builds .ssp packs (<=30 stickers, 512x512 animated webp + opus), stores them on disk,
optionally sends them to a Telegram chat.

  GET /            -> ok (no auth)
  GET /packs       -> JSON list of available packs
  GET /packs/<n>   -> that .ssp file
  GET /last        -> newest .ssp file

If AUTH_TOKEN is set, every endpoint except / needs the X-Token header.
"""
import base64
import concurrent.futures as cf
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "10000"))
MAX_PER_PACK = 30
CLIP = 10.0
SIZE = 512
ATTEMPTS = [(CLIP, 12, 70), (CLIP, 12, 55), (CLIP, 12, 40)]  # fps stays 12 (no frame reduction); only webp quality steps down if a clip is over the cap
LIMIT_BYTES = 490 * 1024
WORKERS = int(os.environ.get("WORKERS", "4"))

TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("TG_ADMIN_ID", "").strip()
AUTH_TOKEN = os.environ.get("AUTH_TOKEN", "").strip()
SEND_ENABLED = bool(TOKEN and CHAT_ID) and os.environ.get("SEND_TO_TELEGRAM", "1") != "0"

PACK_DIR = os.environ.get("PACK_DIR", "/tmp/packs")
MAX_PACKS = int(os.environ.get("MAX_PACKS", "10"))
PACK_LOCK = threading.Lock()
LAST_PACK = {"path": None}
os.makedirs(PACK_DIR, exist_ok=True)

try:
    import imageio_ffmpeg
    FFMPEG = shutil.which("ffmpeg") or imageio_ffmpeg.get_ffmpeg_exe()
    FFPROBE = shutil.which("ffprobe") or (FFMPEG.replace("ffmpeg", "ffprobe") if "ffmpeg" in FFMPEG else "ffprobe")
except Exception:
    FFMPEG, FFPROBE = "ffmpeg", "ffprobe"


# --------------------------------------------------------------------------- media
def dur(path):
    try:
        out = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                             capture_output=True, text=True).stdout.strip()
        return float(out)
    except Exception:
        return 0.0


def download(url, path):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=120) as r, open(path, "wb") as f:
        shutil.copyfileobj(r, f)
    return os.path.getsize(path) > 1000


def clip_times(total):
    """Three clip starts per video, chosen from the video length (Ahmed's rule)."""
    if total <= 0:
        return []
    d = float(total)
    if d < 60:
        starts = [0.0, d / 2 - CLIP / 2, d - CLIP]
    elif d <= 180:
        first = 60.0 if d - CLIP >= 60.0 else max(0.0, d - CLIP)
        starts = [first, d / 2 - CLIP / 2, d - 70.0]
    else:
        starts = [120.0, d / 2 - CLIP / 2, d - 130.0]
    out = []
    for s in starts:
        s = max(0.0, s)
        if s + CLIP > d + 0.01:
            continue
        if any(abs(s - o) < 1.0 for o in out):
            continue
        out.append(round(s, 2))
    return sorted(out)


def _encode_webp(src, start, length, fps, q, out):
    vf = ("scale=%d:%d:force_original_aspect_ratio=decrease,pad=%d:%d:(ow-iw)/2:(oh-ih)/2:"
          "color=black@0,format=rgba,fps=%d" % (SIZE, SIZE, SIZE, SIZE, fps))
    r = subprocess.run([FFMPEG, "-v", "error", "-y", "-ss", str(start), "-t", str(length), "-i", src, "-vf", vf,
                        "-c:v", "libwebp_anim", "-lossless", "0", "-q:v", str(q), "-loop", "0", out],
                       capture_output=True)
    return r.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 0


def make_clip(src, start, work, idx):
    """Fast adaptive encode: at most 3 attempts, never drops a clip."""
    webp = os.path.join(work, "stickers", "%04d.webp" % idx)
    opus = os.path.join(work, "sounds", "%04d.opus" % idx)
    chosen = None
    best = None
    for length, fps, q in ATTEMPTS:
        if not _encode_webp(src, start, length, fps, q, webp):
            continue
        size = os.path.getsize(webp)
        print("[clip] %04d dur=%.0fs fps=%d q=%d size=%.1fKB" % (idx, length, fps, q, size / 1024.0), flush=True)
        if best is None or size < best[0]:
            best = (size, length, fps, q)
        if size <= LIMIT_BYTES:
            chosen = (size, length, fps, q)
            break
    if not chosen and best:
        size, length, fps, q = best
        if _encode_webp(src, start, length, fps, q, webp):
            chosen = best
            print("[clip] %04d kept smallest (%.1fKB)" % (idx, size / 1024.0), flush=True)
    if not chosen:
        return None
    subprocess.run([FFMPEG, "-v", "error", "-y", "-ss", str(start), "-t", str(chosen[1]), "-i", src, "-vn",
                    "-ac", "1", "-ar", "48000", "-c:a", "libopus", "-b:a", "24k", opus], capture_output=True)
    return idx


def make_tray(webp_path, out_png):
    try:
        from PIL import Image
    except Exception:
        return False
    try:
        im = Image.open(webp_path)
        try:
            im.seek(0)
        except Exception:
            pass
        im.convert("RGBA").resize((96, 96), Image.LANCZOS).save(out_png, "PNG", optimize=True)
        return os.path.exists(out_png)
    except Exception as e:
        print("[tray] pil failed: %s" % str(e)[:120], flush=True)
        return False


FALLBACK_TRAY_PNG = (
    "iVBORw0KGgoAAAANSUhEUgAAAGAAAABgCAYAAADimHc4AAAAO0lEQVR42u3BMQEAAADCoPVPbQhfoAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAgNcAkGAAAXyEu2cAAAAASUVORK5CYII="
)


def _blank_tray(out_png):
    try:
        from PIL import Image
        Image.new("RGBA", (96, 96), (0, 0, 0, 0)).save(out_png, "PNG")
        if os.path.exists(out_png):
            return True
    except Exception:
        pass
    try:
        with open(out_png, "wb") as fh:
            fh.write(base64.b64decode(FALLBACK_TRAY_PNG))
        return os.path.exists(out_png)
    except Exception:
        return False


def build_pack(work, out_path, name, indices):
    n = len(indices)
    with open(os.path.join(work, "ssp.json"), "w") as fh:
        json.dump({"format": "ssp", "version": 1, "name": name, "author": "01093596527", "isAnimated": True,
                   "stickerCount": n, "createdAt": int(time.time() * 1000)}, fh, ensure_ascii=False)
    tray = os.path.join(work, "tray.png")
    first = os.path.join(work, "stickers", "%04d.webp" % indices[0])
    if not make_tray(first, tray) or not os.path.exists(tray) or os.path.getsize(tray) > 200 * 1024:
        if not _blank_tray(tray):
            subprocess.run([FFMPEG, "-v", "error", "-y", "-i", first, "-vframes", "1",
                            "-vf", "scale=96:96", tray], capture_output=True)
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_STORED) as z:
        z.write(os.path.join(work, "ssp.json"), "ssp.json")
        if os.path.exists(tray):
            z.write(tray, "tray.png")
        for i in indices:
            z.write(os.path.join(work, "stickers", "%04d.webp" % i), "stickers/%04d.webp" % i)
            opus = os.path.join(work, "sounds", "%04d.opus" % i)
            if os.path.exists(opus):
                z.write(opus, "sounds/%04d.opus" % i)
    return n


# --------------------------------------------------------------------------- storage / telegram
def send_doc(path, caption):
    if not SEND_ENABLED:
        return {"ok": False, "skipped": True}
    boundary = "----x" + str(int(time.time() * 1000))
    body = b""
    for k, v in (("chat_id", CHAT_ID), ("caption", caption)):
        body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (boundary, k, v)).encode()
    with open(path, "rb") as fh:
        data = fh.read()
    body += ("--%s\r\nContent-Disposition: form-data; name=\"document\"; filename=\"%s\"\r\n"
             "Content-Type: application/octet-stream\r\n\r\n" % (boundary, os.path.basename(path))).encode()
    body += data + ("\r\n--%s--\r\n" % boundary).encode()
    req = urllib.request.Request("https://api.telegram.org/bot%s/sendDocument" % TOKEN, data=body,
                                 headers={"Content-Type": "multipart/form-data; boundary=%s" % boundary})
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            payload = json.loads(r.read().decode("utf-8", "replace"))
        res = payload.get("result") or {}
        out = {"ok": bool(payload.get("ok")), "message_id": res.get("message_id"),
               "chat_id": (res.get("chat") or {}).get("id")}
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode("utf-8", "replace")).get("description", "")
        except Exception:
            detail = ""
        out = {"ok": False, "code": e.code, "description": str(detail)[:200]}
    except Exception as e:
        out = {"ok": False, "error": str(e)[:200]}
    print("[send] %s -> %s" % (os.path.basename(path), json.dumps(out, ensure_ascii=False)), flush=True)
    return out


def _pack_files():
    try:
        names = [f for f in os.listdir(PACK_DIR) if f.startswith("pack_") and f.endswith(".ssp")]
    except Exception:
        return []
    files = [os.path.join(PACK_DIR, f) for f in names]
    return sorted(files, key=lambda p: os.path.getmtime(p))


def _next_pack_path():
    with PACK_LOCK:
        nums = []
        for f in os.listdir(PACK_DIR):
            if f.startswith("pack_") and f.endswith(".ssp"):
                try:
                    nums.append(int(f[5:-4]))
                except Exception:
                    pass
        return os.path.join(PACK_DIR, "pack_%d.ssp" % ((max(nums) + 1) if nums else 1))


def _prune_packs():
    with PACK_LOCK:
        files = _pack_files()
        while len(files) > MAX_PACKS:
            try:
                os.remove(files.pop(0))
            except Exception:
                pass


def store_pack(tmp_path):
    dest = _next_pack_path()
    shutil.move(tmp_path, dest)
    with PACK_LOCK:
        LAST_PACK["path"] = dest
    _prune_packs()
    return dest


# --------------------------------------------------------------------------- pipeline
def run(urls):
    t_start = time.time()
    work_root = tempfile.mkdtemp()
    work = os.path.join(work_root, "work")
    os.makedirs(os.path.join(work, "stickers"))
    os.makedirs(os.path.join(work, "sounds"))
    stats = {"videos": 0, "clips": 0, "packs": 0, "failed": 0, "names": [], "seconds": 0}

    def fetch(i, u):
        path = os.path.join(work_root, "v%03d.mp4" % i)
        try:
            return path if download(u, path) else None
        except Exception:
            return None

    videos = []
    with cf.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = [pool.submit(fetch, i, u) for i, u in enumerate(urls, 1)]
        for fut in cf.as_completed(futures):
            got = fut.result()
            if got:
                videos.append(got)
            else:
                stats["failed"] += 1
    stats["videos"] = len(videos)

    jobs = []
    idx = 0
    for v in videos:
        for start in clip_times(dur(v)):
            idx += 1
            jobs.append((v, start, idx))

    done = []
    with cf.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = [pool.submit(make_clip, v, s, work, i) for v, s, i in jobs]
        for fut in cf.as_completed(futures):
            got = fut.result()
            if got:
                done.append(got)
    done.sort()
    stats["clips"] = len(done)

    for chunk_start in range(0, len(done), MAX_PER_PACK):
        chunk = done[chunk_start:chunk_start + MAX_PER_PACK]
        if not chunk:
            continue
        tmp = os.path.join(work_root, "pack_tmp_%d_%d.ssp" % (int(time.time() * 1000), chunk_start))
        build_pack(work, tmp, "ملصقات %d" % (stats["packs"] + 1), chunk)
        dest = store_pack(tmp)
        stats["names"].append(os.path.basename(dest))
        stats["packs"] += 1
        send_doc(dest, "باكج ملصقات بصوت")

    stats["seconds"] = round(time.time() - t_start, 1)
    shutil.rmtree(work_root, ignore_errors=True)
    return stats


# --------------------------------------------------------------------------- http
class H(BaseHTTPRequestHandler):
    def _allowed(self):
        return not AUTH_TOKEN or self.headers.get("X-Token", "") == AUTH_TOKEN

    def _send_json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_pack(self, path):
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except Exception:
            self._send_json(404, {"error": "not found"})
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Disposition", 'attachment; filename="%s"' % os.path.basename(path))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/health"):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"ok")
            return
        if not self._allowed():
            self._send_json(401, {"error": "unauthorized", "hint": "send X-Token header"})
            return
        if path == "/packs":
            files = _pack_files()
            self._send_json(200, {"count": len(files), "max_packs": MAX_PACKS,
                                  "packs": [{"name": os.path.basename(p), "size": os.path.getsize(p),
                                             "modified": int(os.path.getmtime(p))} for p in files]})
            return
        if path == "/last":
            last = LAST_PACK.get("path")
            if not last or not os.path.exists(last):
                files = _pack_files()
                last = files[-1] if files else None
            if not last:
                self._send_json(404, {"error": "no packs yet"})
                return
            self._send_pack(last)
            return
        if path.startswith("/packs/"):
            name = os.path.basename(path[len("/packs/"):])
            if not name.endswith(".ssp") or name != os.path.basename(name):
                self._send_json(400, {"error": "bad name"})
                return
            target = os.path.join(PACK_DIR, name)
            if not os.path.exists(target):
                self._send_json(404, {"error": "not found"})
                return
            self._send_pack(target)
            return
        self._send_json(404, {"error": "not found"})

    def do_POST(self):
        if not self._allowed():
            self._send_json(401, {"error": "unauthorized", "hint": "send X-Token header"})
            return
        if self.path.split("?")[0] != "/make":
            self._send_json(404, {"error": "not found"})
            return
        try:
            n = int(self.headers.get("Content-Length", "0"))
            data = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            self._send_json(400, {"error": "bad json"})
            return
        urls = data.get("urls") or []
        if not isinstance(urls, list) or not urls:
            self._send_json(400, {"error": "urls required"})
            return
        threading.Thread(target=lambda: print(run(urls), flush=True), daemon=True).start()
        self._send_json(200, {"status": "started", "count": len(urls)})

    def log_message(self, *a):
        pass


print("sticker service on :%d (workers=%d, packs: %s, max %d)" % (PORT, WORKERS, PACK_DIR, MAX_PACKS), flush=True)
ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
