#!/usr/bin/env python3
"""Batch mode for sticker-maker: reads a chunk file of video links, cuts clips,
builds .ssp packs (<=30 stickers each) and uploads every pack to GoFile.

Usage: python -u batch.py chunks/chunk_01.txt

Same encoding as app.py: 512x512 animated webp, fps 12, quality 70 -> 55 -> 40
only when a clip is over the 490KB cap, 24k opus audio.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import concurrent.futures as cf

HERE = os.path.dirname(os.path.abspath(__file__))

# reuse the media helpers straight out of app.py (everything above the storage section)
_src = open(os.path.join(HERE, "app.py")).read()
_src = _src.split("# --------------------------------------------------------------------------- storage / telegram")[0]
ns = {"__name__": "appmedia"}
exec(compile(_src, "app.py", "exec"), ns)

def _download(url, path):
    """download with browser-ish headers; Twitter CDN 403s plain requests from datacenters."""
    import urllib.request as _u
    req = _u.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
        "Referer": "https://x.com/",
        "Accept": "*/*",
    })
    with _u.urlopen(req, timeout=120) as r, open(path, "wb") as f:
        shutil.copyfileobj(r, f)
    return os.path.getsize(path) > 1000


download = _download
dur = ns["dur"]
clip_times = ns["clip_times"]
make_clip = ns["make_clip"]
build_pack = ns["build_pack"]
MAX_PER_PACK = ns["MAX_PER_PACK"]
# fps stays 12; only webp quality steps down until the clip fits the 490KB sticker cap
ns["ATTEMPTS"] = [(ns["CLIP"], 12, 70), (ns["CLIP"], 12, 30), (ns["CLIP"], 12, 15), (ns["CLIP"], 12, 8)]
WORKERS = int(os.environ.get("WORKERS", "4"))
T0 = time.time()


def log(*a):
    print("[%6.1fs]" % (time.time() - T0), *a, flush=True)


# --------------------------------------------------------------------------- upload
def _post_file(url, path, field="file"):
    boundary = "----b" + str(int(time.time() * 1000))
    name = os.path.basename(path)
    head = ("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\n"
            "Content-Type: application/octet-stream\r\n\r\n" % (boundary, field, name)).encode()
    tail = ("\r\n--%s--\r\n" % boundary).encode()
    body = head + open(path, "rb").read() + tail
    req = urllib.request.Request(url, data=body,
                                 headers={"Content-Type": "multipart/form-data; boundary=%s" % boundary,
                                          "User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=600) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def gofile_upload(path):
    with urllib.request.urlopen("https://api.gofile.io/servers", timeout=60) as r:
        data = json.loads(r.read().decode())
    servers = data["data"]["servers"]
    server = servers[0]["name"]
    out = _post_file("https://%s.gofile.io/contents/uploadfile" % server, path)
    if out.get("status") != "ok":
        raise RuntimeError("gofile: %s" % json.dumps(out)[:200])
    d = out["data"]
    return d.get("downloadPage") or d.get("directLink")


def zerox0_upload(path):
    out = subprocess.run(["curl", "-sS", "-F", "file=@%s" % path, "https://0x0.st"], capture_output=True, text=True)
    link = out.stdout.strip().splitlines()[-1] if out.stdout.strip() else ""
    if not link.startswith("http"):
        raise RuntimeError("0x0: %s" % (out.stdout or out.stderr)[:200])
    return link


def upload(path):
    for fn in (gofile_upload, zerox0_upload):
        try:
            link = fn(path)
            if link:
                return fn.__name__.split("_")[0], link
        except Exception as e:
            log("upload failed via %s: %s" % (fn.__name__, str(e)[:160]))
    return "none", ""


# --------------------------------------------------------------------------- pipeline
def make_video_clips(url, idx):
    """download one video and encode its clips into its own temp dir."""
    d = tempfile.mkdtemp(prefix="v%03d_" % idx)
    os.makedirs(os.path.join(d, "stickers"))
    os.makedirs(os.path.join(d, "sounds"))
    v = os.path.join(d, "src.mp4")
    try:
        if not download(url, v):
            return d, [], "download too small"
    except Exception as e:
        return d, [], "download error: %s" % str(e)[:120]
    total = dur(v)
    starts = clip_times(total)
    made = []
    for k, s in enumerate(starts, 1):
        if make_clip(v, s, d, k):
            made.append(k)
    try:
        os.remove(v)
    except Exception:
        pass
    return d, made, "dur=%.0fs clips=%d" % (total, len(made))


NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip() or "sticker-packs-ahmed-8f3k2q9x7d"


def report_out(links, npacks, nstickers, chunk_id="?"):
    """push the result to an ntfy topic so it can be read without the job log."""
    if not NTFY_TOPIC:
        return
    payload = json.dumps({"chunk": chunk_id, "packs": npacks,
                          "stickers": nstickers, "links": links,
                          "elapsed": round(time.time() - T0, 1)}).encode()
    try:
        req = urllib.request.Request("https://ntfy.sh/" + NTFY_TOPIC, data=payload,
                                     headers={"User-Agent": "sticker-batch", "Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=30).read()
        log("reported to ntfy topic")
    except Exception as e:
        log("ntfy report failed: %s" % str(e)[:120])


def main():
    idx = int(sys.argv[1]) if len(sys.argv) > 1 else 1
    size = int(sys.argv[2]) if len(sys.argv) > 2 else 1000
    all_links = [l.strip() for l in open(os.path.join(HERE, "links.txt")) if l.strip() and not l.strip().startswith("#")]
    start = (idx - 1) * size
    urls = all_links[start:start + size]
    log("chunk %d/%d (size %d): %d of %d links, workers=%d"
        % (idx, (len(all_links) + size - 1) // size, size, len(urls), len(all_links), WORKERS))
    if not urls:
        log("nothing to do for this chunk")
        print("LINKS_JSON []", flush=True)
        return

    pack_dir = tempfile.mkdtemp(prefix="packs_")
    pending = []            # list of (videodir, clipidx)
    packs = []
    lock = threading.Lock()
    upload_pool = cf.ThreadPoolExecutor(max_workers=2)

    def flush(force=False):
        nonlocal pending
        if len(pending) < MAX_PER_PACK and not force:
            return
        if not pending:
            return
        batch = pending[:MAX_PER_PACK]
        pending = pending[MAX_PER_PACK:]
        work = tempfile.mkdtemp(prefix="pack_")
        os.makedirs(os.path.join(work, "stickers"))
        os.makedirs(os.path.join(work, "sounds"))
        indices = []
        for n, (vd, ci) in enumerate(batch, 1):
            shutil.copyfile(os.path.join(vd, "stickers", "%04d.webp" % ci),
                            os.path.join(work, "stickers", "%04d.webp" % n))
            op = os.path.join(vd, "sounds", "%04d.opus" % ci)
            if os.path.exists(op):
                shutil.copyfile(op, os.path.join(work, "sounds", "%04d.opus" % n))
            indices.append(n)
        num = len(packs) + 1
        out = os.path.join(pack_dir, "pack_%d.ssp" % num)
        n = build_pack(work, out, "ملصقات %d" % num, indices)
        shutil.rmtree(work, ignore_errors=True)
        for vd, _ in batch:
            shutil.rmtree(vd, ignore_errors=True)
        log("pack %d built: %d stickers, %.1fMB" % (num, n, os.path.getsize(out) / 1048576.0))
        fut = upload_pool.submit(upload, out)
        packs.append((num, n, out, fut))

    with cf.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futs = {pool.submit(make_video_clips, u, i): u for i, u in enumerate(urls, 1)}
        done = 0
        for f in cf.as_completed(futs):
            d, made, note = f.result()
            done += 1
            log("video %d/%d %s %s" % (done, len(urls), note, "" if made else "(no clips)"))
            with lock:
                for ci in made:
                    pending.append((d, ci))
                if not made:
                    shutil.rmtree(d, ignore_errors=True)
                flush()
    flush(force=True)
    upload_pool.shutdown(wait=True)

    log("=== RESULTS ===")
    total_stickers = 0
    links = []
    for num, n, out, fut in packs:
        total_stickers += n
        try:
            how, link = fut.result()
        except Exception as e:
            how, link = "error", str(e)[:100]
        if link:
            links.append(link)
        print("PACK %d stickers=%d size=%.1fMB link=%s (%s)" % (num, n, os.path.getsize(out) / 1048576.0, link, how),
              flush=True)
    log("packs=%d stickers=%d elapsed=%.1fs" % (len(packs), total_stickers, time.time() - T0))
    print("LINKS_JSON " + json.dumps(links), flush=True)
    report_out(links, len(packs), total_stickers, idx)


if __name__ == "__main__":
    main()
