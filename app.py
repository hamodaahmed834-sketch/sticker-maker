#!/usr/bin/env python3
"""Sticker service: POST /make {urls:[...], chat_id?:int} -> downloads videos, cuts 3x10s clips,
builds .ssp packs (<=30 stickers, 512x512 animated webp + opus), sends them via Telegram bot, returns JSON."""
import os, json, time, zipfile, shutil, subprocess, tempfile, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import urllib.request

TOKEN = os.environ.get("TG_BOT_TOKEN", "")
CHAT_ID = os.environ.get("TG_ADMIN_ID", "")
PORT = int(os.environ.get("PORT", "10000"))
MAX_PER_PACK = 30
CLIP = 10.0
SIZE = 512

try:
    import imageio_ffmpeg
    FFMPEG = shutil.which("ffmpeg") or imageio_ffmpeg.get_ffmpeg_exe()
    FFPROBE = shutil.which("ffprobe") or (FFMPEG.replace("ffmpeg", "ffprobe") if "ffmpeg" in FFMPEG else "ffprobe")
except Exception:
    FFMPEG, FFPROBE = "ffmpeg", "ffprobe"

def dur(p):
    try:
        out = subprocess.run([FFPROBE,"-v","error","-show_entries","format=duration","-of","csv=p=0",p],
                             capture_output=True, text=True).stdout.strip()
        return float(out)
    except Exception:
        return 0.0

def download(url, path):
    req = urllib.request.Request(url, headers={"User-Agent":"Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=90) as r, open(path,"wb") as f:
        shutil.copyfileobj(r, f)
    return os.path.getsize(path) > 1000

def clip_times(total):
    if total <= 0: return []
    ts = [0.0]
    if total >= 2*CLIP: ts.append(max(0.0, total/2 - CLIP/2))
    if total >= 1.5*CLIP: ts.append(max(0.0, total - CLIP))
    return sorted(set(round(t,2) for t in ts))

def make_clip(src, start, work, idx):
    webp = os.path.join(work,"stickers","%04d.webp"%idx); opus = os.path.join(work,"sounds","%04d.opus"%idx)
    vf = "scale=%d:%d:force_original_aspect_ratio=decrease,pad=%d:%d:(ow-iw)/2:(oh-ih)/2:color=black@0,format=rgba,fps=12"%(SIZE,SIZE,SIZE,SIZE)
    r = subprocess.run([FFMPEG,"-v","error","-y","-ss",str(start),"-t",str(CLIP),"-i",src,"-vf",vf,
                        "-c:v","libwebp_anim","-lossless","0","-q:v","70","-loop","0",webp], capture_output=True)
    if r.returncode != 0 or not os.path.exists(webp): return False
    subprocess.run([FFMPEG,"-v","error","-y","-ss",str(start),"-t",str(CLIP),"-i",src,"-vn",
                    "-ac","1","-ar","48000","-c:a","libopus","-b:a","32k",opus], capture_output=True)
    return True

def build_pack(work, out_path, name):
    n = len(os.listdir(os.path.join(work,"stickers")))
    json.dump({"format":"ssp","version":1,"name":name,"author":"01093596527","isAnimated":True,
               "stickerCount":n,"createdAt":int(time.time()*1000)},
              open(os.path.join(work,"ssp.json"),"w"), ensure_ascii=False)
    subprocess.run([FFMPEG,"-v","error","-y","-i",os.path.join(work,"stickers","0001.webp"),
                    "-vframes","1","-vf","scale=96:96",os.path.join(work,"tray.png")], capture_output=True)
    if not os.path.exists(os.path.join(work,"tray.png")):
        shutil.copyfile(os.path.join(work,"stickers","0001.webp"), os.path.join(work,"tray.png"))
    with zipfile.ZipFile(out_path,"w",zipfile.ZIP_STORED) as z:
        for root,_,files in os.walk(work):
            for f in files:
                full=os.path.join(root,f); z.write(full, os.path.relpath(full,work))
    return n

def send_doc(path, caption):
    boundary = "----x" + str(int(time.time()*1000))
    body = b""
    for k,v in (("chat_id",CHAT_ID),("caption",caption)):
        body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"%(boundary,k,v)).encode()
    with open(path,"rb") as f: data = f.read()
    body += ("--%s\r\nContent-Disposition: form-data; name=\"document\"; filename=\"%s\"\r\nContent-Type: application/octet-stream\r\n\r\n"%(boundary,os.path.basename(path))).encode()
    body += data + ("\r\n--%s--\r\n"%boundary).encode()
    req = urllib.request.Request("https://api.telegram.org/bot%s/sendDocument"%TOKEN, data=body,
                                 headers={"Content-Type":"multipart/form-data; boundary=%s"%boundary})
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            return r.status == 200
    except Exception as e:
        print("send err", e, flush=True); return False

def run(urls):
    work_root = tempfile.mkdtemp(); packs=[]; stats={"videos":0,"clips":0,"packs":0,"failed":0}
    work = tempfile.mkdtemp(); os.makedirs(os.path.join(work,"stickers")); os.makedirs(os.path.join(work,"sounds")); count=0
    for i,u in enumerate(urls,1):
        v = os.path.join(work_root, "v%03d.mp4"%i)
        try:
            if not download(u, v): stats["failed"]+=1; continue
        except Exception: stats["failed"]+=1; continue
        stats["videos"]+=1
        for t in clip_times(dur(v)):
            if count >= MAX_PER_PACK:
                p = os.path.join(work_root, "ملصقات_%d.ssp"%(len(packs)+1))
                build_pack(work, p, "ملصقات %d"%(len(packs)+1)); packs.append(p)
                shutil.rmtree(work); work=tempfile.mkdtemp()
                os.makedirs(os.path.join(work,"stickers")); os.makedirs(os.path.join(work,"sounds")); count=0
            if make_clip(v, t, work, count+1): count+=1; stats["clips"]+=1
        os.remove(v)
    if count:
        p = os.path.join(work_root, "ملصقات_%d.ssp"%(len(packs)+1)); build_pack(work, p, "ملصقات %d"%(len(packs)+1)); packs.append(p)
    shutil.rmtree(work, ignore_errors=True)
    for p in packs:
        if send_doc(p, "باكج ملصقات بصوت"): stats["packs"]+=1
    shutil.rmtree(work_root, ignore_errors=True)
    return stats

class H(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.send_header("Content-Type","text/plain"); self.end_headers(); self.wfile.write(b"ok")
    def do_POST(self):
        n = int(self.headers.get("Content-Length","0")); data = json.loads(self.rfile.read(n) or b"{}")
        urls = data.get("urls") or []
        if data.get("chat_id"): globals()["CHAT_ID"] = str(data["chat_id"])
        out = {"status":"started","count":len(urls)}
        threading.Thread(target=lambda: print(run(urls), flush=True), daemon=True).start()
        body = json.dumps(out).encode()
        self.send_response(200); self.send_header("Content-Type","application/json"); self.end_headers(); self.wfile.write(body)
    def log_message(self, *a): pass

print("sticker service on :%d"%PORT, flush=True)
ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
