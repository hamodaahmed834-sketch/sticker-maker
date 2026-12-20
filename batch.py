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
import zipfile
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
CLIP = ns["CLIP"]
LIMIT_BYTES = ns["LIMIT_BYTES"]
FFMPEG = ns["FFMPEG"]
# fps stays 12; only webp quality steps down until the clip fits the 490KB sticker cap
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
    with urllib.request.urlopen(req, timeout=900) as r:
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


def telegram_send(path, caption):
    token = os.environ.get("TG_BOT_TOKEN", "").strip()
    chat = os.environ.get("TG_ADMIN_ID", "").strip()
    if not token or not chat:
        return None
    boundary = "----t" + str(int(time.time() * 1000))
    body = b""
    for k, v in (("chat_id", chat), ("caption", caption)):
        body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (boundary, k, v)).encode()
    body += ("--%s\r\nContent-Disposition: form-data; name=\"document\"; filename=\"%s\"\r\n"
             "Content-Type: application/octet-stream\r\n\r\n" % (boundary, os.path.basename(path))).encode()
    body += open(path, "rb").read() + ("\r\n--%s--\r\n" % boundary).encode()
    req = urllib.request.Request("https://api.telegram.org/bot%s/sendDocument" % token, data=body,
                                 headers={"Content-Type": "multipart/form-data; boundary=%s" % boundary})
    with urllib.request.urlopen(req, timeout=600) as r:
        ok = json.loads(r.read().decode()).get("ok")
    return "https://t.me/c/%s" % chat if ok else None


def handle_pack(path, num, n):
    """artifact is uploaded by the workflow; telegram is the fallback channel."""
    link = None
    try:
        link = telegram_send(path, "باكج ملصقات %d - %d ملصق" % (num, n))
    except Exception as e:
        log("telegram failed: %s" % str(e)[:120])
    return ("telegram" if link else "artifact"), (link or os.path.basename(path))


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
def plan_clips(total):
    """Ahmed's clip rule, plus: a video shorter than one clip still yields a sticker."""
    d = float(total)
    if d <= 0.2:
        return []
    if d < CLIP:
        return [(0.0, round(d, 2))]
    if d < 20.0:
        return [(0.0, CLIP), (round(d - CLIP, 2), CLIP)]
    if d < 60.0:
        starts = [0.0, d / 2 - CLIP / 2, d - CLIP]
    elif d <= 180.0:
        first = 60.0 if d - CLIP >= 60.0 else max(0.0, d - CLIP)
        starts = [first, d / 2 - CLIP / 2, d - 70.0]
    else:
        starts = [120.0, d / 2 - CLIP / 2, d - 130.0]
    out = []
    for st in starts:
        st = max(0.0, round(st, 2))
        if st + CLIP > d + 0.01:
            st = max(0.0, round(d - CLIP, 2))
        if any(abs(st - o[0]) < 1.0 for o in out):
            continue
        out.append((st, CLIP))
    return out


_ENC = ns["_encode_webp"]


def encode_clip(src, start, length, work, idx):
    """Encode one sticker. Quality steps down until it fits 490KB, then the
    length drops to 8s. fps stays 12 throughout. Never gives up while a file exists."""
    webp = os.path.join(work, "stickers", "%04d.webp" % idx)
    opus = os.path.join(work, "sounds", "%04d.opus" % idx)
    lengths = [length] if length <= 8.0 else [length, 8.0]
    best = None
    for L in lengths:
        q = 70
        for attempt in range(7):
            if not _ENC(src, start, L, 12, q, webp):
                break
            size = os.path.getsize(webp)
            if best is None or size < best[0]:
                best = (size, L, q)
            if size <= LIMIT_BYTES:
                best = (size, L, q)
                break
            if attempt == 0:
                q = max(4, min(int(70 * (LIMIT_BYTES / float(size)) ** 0.9), 60))
            else:
                q = max(4, int(q * 0.6))
            if q <= 4 and attempt > 1:
                _ENC(src, start, L, 12, 4, webp)
                size = os.path.getsize(webp)
                if best is None or size < best[0]:
                    best = (size, L, 4)
                break
        if best and best[0] <= LIMIT_BYTES:
            break
    if not best:
        return None
    size, L, q = best
    if not os.path.exists(webp):
        # a failed final attempt can leave no file behind - redo the best settings
        _ENC(src, start, L, 12, q, webp)
    if not os.path.exists(webp):
        return None
    print("[clip] %04d start=%.1f len=%.1f q=%d size=%.1fKB" % (idx, start, L, q, size / 1024.0), flush=True)
    subprocess.run([FFMPEG, "-v", "error", "-y", "-ss", str(start), "-t", str(L), "-i", src, "-vn",
                    "-ac", "1", "-ar", "48000", "-c:a", "libopus", "-b:a", "24k", opus], capture_output=True)
    return idx


def make_video_clips(url, idx):
    """download one video and encode its clips into its own temp dir."""
    d = tempfile.mkdtemp(prefix="v%03d_" % idx)
    os.makedirs(os.path.join(d, "stickers"))
    os.makedirs(os.path.join(d, "sounds"))
    v = os.path.join(d, "src.mp4")
    try:
        if not download(url, v):
            return d, [], "download too small", "empty", 0.0
    except Exception as e:
        msg = str(e)
        kind = "http403" if "403" in msg else ("http404" if "404" in msg else "error")
        return d, [], "download error: %s" % msg[:120], kind, 0.0
    total = dur(v)
    plan = plan_clips(total)
    made = []
    for k, (st, ln) in enumerate(plan, 1):
        if encode_clip(v, st, ln, d, k):
            made.append(k)
    try:
        os.remove(v)
    except Exception:
        pass
    return d, made, "dur=%.0fs clips=%d/%d" % (total, len(made), len(plan)), "ok", total


NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip() or "sticker-packs-ahmed-8f3k2q9x7d"


def report_out(links, npacks, nstickers, chunk_id="?"):
    """push the result to an ntfy topic so the links can be read without the job log."""
    if not NTFY_TOPIC:
        return
    payload = json.dumps({"chunk": chunk_id, "packs": npacks, "stickers": nstickers,
                          "zips": len(links), "elapsed": round(time.time() - T0, 1)}).encode()
    for attempt in range(3):
        try:
            req = urllib.request.Request("https://ntfy.sh/" + NTFY_TOPIC, data=payload,
                                         headers={"User-Agent": "sticker-batch", "Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=30).read()
            log("reported to ntfy")
            return
        except Exception as e:
            log("ntfy report failed (%d): %s" % (attempt + 1, str(e)[:120]))
            time.sleep(2)


def write_manifest(pack_files, zip_links):
    """append this run's per-chunk numbers to MANIFEST.json and push it."""
    path = os.path.join(HERE, "MANIFEST.json")
    try:
        man = json.load(open(path))
    except Exception:
        man = {"runs": [], "totals": {}}
    chunks = []
    for dirpath, _, names in os.walk(os.path.join(HERE, "all-packs")):
        for nm in sorted(names):
            if nm.startswith("stats_") and nm.endswith(".json"):
                try:
                    chunks.append(json.load(open(os.path.join(dirpath, nm))))
                except Exception:
                    pass
    chunks.sort(key=lambda c: c.get("chunk", 0))
    run = {
        "run_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "github_run": os.environ.get("GITHUB_RUN_ID", ""),
        "jobs": len(chunks),
        "links": sum(c.get("links", 0) for c in chunks),
        "videos_ok": sum(c.get("videos_ok", 0) for c in chunks),
        "dead_links": sum(c.get("dead", 0) for c in chunks),
        "failed_downloads": sum(c.get("failed", 0) for c in chunks),
        "videos_under_3s": sum(c.get("videos_under_3s", 0) for c in chunks),
        "packs": sum(c.get("packs", 0) for c in chunks),
        "stickers": sum(c.get("stickers", 0) for c in chunks),
        "zip_count": len(zip_links),
        "chunks": chunks,
    }
    man["runs"].append(run)
    t = man["totals"]
    for k in ("jobs", "links", "videos_ok", "dead_links", "failed_downloads", "videos_under_3s", "packs", "stickers", "zip_count"):
        t[k] = t.get(k, 0) + run.get(k, 0)
    with open(path, "w") as fh:
        json.dump(man, fh, indent=1)
    log("manifest updated: %d runs, %d packs total" % (len(man["runs"]), t.get("packs", 0)))
    for cmd in (["git", "config", "user.email", "batch@sticker-maker"], ["git", "config", "user.name", "batch"],
                ["git", "add", "MANIFEST.json"], ["git", "commit", "-m", "manifest: run %s (%d packs)" % (os.environ.get("GITHUB_RUN_ID", "?"), run["packs"])],
                ["git", "push"]):
        r = subprocess.run(cmd, cwd=HERE, capture_output=True, text=True)
        if r.returncode != 0:
            log("git %s failed: %s" % (cmd[1], (r.stderr or r.stdout)[:160]))


def bundle():
    """final job: zip the downloaded packs 10 per file and upload every zip."""
    root = os.path.join(HERE, "all-packs")
    links = []
    for dirpath, _, names in os.walk(root):
        for nm in sorted(names):
            if nm.startswith("link_") and nm.endswith(".txt"):
                link = open(os.path.join(dirpath, nm)).read().strip()
                if link:
                    links.append(link)
    log("collected %d zip links from the jobs" % len(links))
    for l in links:
        print("ZIP_LINK " + l, flush=True)
    write_manifest([], links)
    report_out(links, 0, 0, "bundle")
    return
    groups = [files[i:i + 10] for i in range(0, len(files), 10)]
    log("%d zip groups of <=10 packs" % len(groups))
    links = []

    def do_group(args):
        gi, group = args
        zpath = os.path.join(HERE, "packs_%02d.zip" % gi)
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_STORED) as z:
            for f in group:
                z.write(f, os.path.basename(f))
        mb = os.path.getsize(zpath) / 1048576.0
        log("zip %02d built: %d packs, %.1fMB" % (gi, len(group), mb))
        how, link = upload(zpath)
        print("ZIP_LINK %s (%s) packs=%d size=%.1fMB" % (link, how, len(group), mb), flush=True)
        try:
            os.remove(zpath)
        except Exception:
            pass
        return link, len(group)

    with cf.ThreadPoolExecutor(max_workers=3) as pool:
        for link, n in pool.map(do_group, list(enumerate(groups, 1))):
            if link:
                links.append(link)
    log("uploaded %d/%d zips" % (len(links), len(groups)))
    write_manifest(files, links)
    report_out(links, len(files), 0, "bundle")


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "zip":
        bundle()
        return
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

    stats = {"seen": 0, "videos_ok": 0, "dead": 0, "failed": 0, "videos_under_3s": 0}
    pack_dir = os.path.join(HERE, "out")
    os.makedirs(pack_dir, exist_ok=True)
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
        n = 0
        for vd, ci in batch:
            src_webp = os.path.join(vd, "stickers", "%04d.webp" % ci)
            if not os.path.exists(src_webp):
                continue
            n += 1
            shutil.copyfile(src_webp, os.path.join(work, "stickers", "%04d.webp" % n))
            op = os.path.join(vd, "sounds", "%04d.opus" % ci)
            if os.path.exists(op):
                shutil.copyfile(op, os.path.join(work, "sounds", "%04d.opus" % n))
            indices.append(n)
        num = len(packs) + 1
        out = os.path.join(pack_dir, "chunk%02d_pack%d.ssp" % (idx, num))
        n = build_pack(work, out, "ملصقات %d" % num, indices)
        shutil.rmtree(work, ignore_errors=True)
        for vd, _ in batch:
            shutil.rmtree(vd, ignore_errors=True)
        log("pack %d built: %d stickers, %.1fMB" % (num, n, os.path.getsize(out) / 1048576.0))
        fut = upload_pool.submit(handle_pack, out, num, n)
        packs.append((num, n, out, fut))

    with cf.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futs = {pool.submit(make_video_clips, u, i): u for i, u in enumerate(urls, 1)}
        done = 0
        for f in cf.as_completed(futs):
            d, made, note, kind, total = f.result()
            done += 1
            stats["seen"] += 1
            if kind == "ok":
                stats["videos_ok"] += 1
                if total < 3.0:
                    stats["videos_under_3s"] += 1
            elif kind in ("http403", "http404"):
                stats["dead"] += 1
            else:
                stats["failed"] += 1
            log("video %d/%d %s %s" % (done, len(urls), note, "" if made else "(no clips)"))
            with lock:
                for ci in made:
                    pending.append((d, ci))
                if not made:
                    shutil.rmtree(d, ignore_errors=True)
                flush()
    flush(force=True)
    upload_pool.shutdown(wait=True)

    if os.environ.get("ZIP_MODE") == "1" and packs:
        zpath = os.path.join(pack_dir, "chunk%02d_%dpacks.zip" % (idx, len(packs)))
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_STORED) as z:
            for num, n, out, fut in packs:
                z.write(out, os.path.basename(out))
        log("zip built: %s (%.1fMB)" % (zpath, os.path.getsize(zpath) / 1048576.0))
        how, link = upload(zpath)
        print("ZIP_LINK %s (%s) packs=%d stickers=%d" % (link, how, len(packs), sum(p[1] for p in packs)), flush=True)
        report_out([link], len(packs), sum(p[1] for p in packs), idx)
        return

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
    # upload this job's packs as one zip right here (artifacts are too big for the free quota)
    zip_link = ""
    if packs:
        zpath = os.path.join(pack_dir, "chunk%02d_%dpacks.zip" % (idx, len(packs)))
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_STORED) as z:
            for num, n, out, fut in packs:
                z.write(out, os.path.basename(out))
        log("zip built: %s (%.1fMB)" % (os.path.basename(zpath), os.path.getsize(zpath) / 1048576.0))
        how, zip_link = upload(zpath)
        print("ZIP_LINK %s (%s)" % (zip_link, how), flush=True)
        try:
            os.remove(zpath)
        except Exception:
            pass

    stats.update({"chunk": idx, "offset": start, "links": len(urls), "packs": len(packs),
                  "stickers": total_stickers, "elapsed": round(time.time() - T0, 1)})
    with open(os.path.join(pack_dir, "stats_%02d.json" % idx), "w") as fh:
        json.dump(stats, fh)
    with open(os.path.join(pack_dir, "link_%02d.txt" % idx), "w") as fh:
        fh.write(zip_link or "")
    with open(os.path.join(pack_dir, "link_id_%02d.txt" % idx), "w") as fh:
        fh.write(zip_link.rstrip("/").rsplit("/", 1)[-1] if zip_link else "")
    print("STATS_JSON " + json.dumps(stats), flush=True)
    print("LINKS_JSON " + json.dumps(links), flush=True)
    report_out(links, len(packs), total_stickers, idx)


if __name__ == "__main__":
    main()
