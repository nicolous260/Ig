#!/usr/bin/env python3
"""
IGSERVE v2 - self-hosted Instagram saver + media library.
Single file. Flask + yt-dlp.

    pip install flask yt-dlp
    python igserver.py            # http://0.0.0.0:8080

Env vars:
    IG_PORT        port (default 8080)
    IG_DATA        storage dir (default ./ig_data)
    IG_COOKIES     path to cookies.txt (Netscape format); needed for stories,
                   private or login-gated posts
    IG_PASSWORD    optional; if set, everything requires it (HTTP basic auth,
                   any username)
    IG_PARALLEL    simultaneous downloads (default 2)

Audio (MP3) mode and merging video+audio need ffmpeg:  pkg/apt install ffmpeg
For personal use on content you have the right to save.
"""
import json
import os
import re
import shutil
import threading
import time
import urllib.request
import uuid
from pathlib import Path

from flask import (Flask, Response, abort, jsonify, request,
                   send_from_directory)

try:
    import yt_dlp
except ImportError:
    raise SystemExit("Missing dependency: pip install yt-dlp flask")

VERSION = "2.0"
BASE = Path(os.environ.get("IG_DATA", "ig_data")).resolve()
MEDIA = BASE / "media"
INDEX = BASE / "index.json"
COOKIES = os.environ.get("IG_COOKIES")
PASSWORD = os.environ.get("IG_PASSWORD")
PORT = int(os.environ.get("IG_PORT", "8080"))
PARALLEL = max(1, int(os.environ.get("IG_PARALLEL", "2")))
HAS_FFMPEG = shutil.which("ffmpeg") is not None
MEDIA.mkdir(parents=True, exist_ok=True)

VIDEO_EXT = {".mp4", ".mov", ".webm", ".mkv"}
AUDIO_EXT = {".mp3", ".m4a", ".opus", ".aac", ".ogg"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp"}

IG_FIND = re.compile(r"https?://(?:www\.|m\.)?instagram\.com/[^\s]+", re.I)
IG_RE = re.compile(
    r"^https?://(www\.|m\.)?instagram\.com/([^/\s]+/)*(p|reel|reels|tv|stories|share)/[^\s]+$",
    re.I)
CODE_RE = re.compile(r"/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)", re.I)

app = Flask(__name__)
lock = threading.Lock()
slots = threading.Semaphore(PARALLEL)
jobs = {}  # job_id -> dict


# ---------- helpers ----------
def kind_of(name):
    e = Path(name).suffix.lower()
    if e in VIDEO_EXT:
        return "video"
    if e in AUDIO_EXT:
        return "audio"
    if e in IMAGE_EXT:
        return "image"
    return None


def load_index():
    if INDEX.exists():
        try:
            return json.loads(INDEX.read_text())
        except Exception:
            return []
    return []


def save_index(items):
    tmp = INDEX.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, indent=1))
    tmp.replace(INDEX)


def clean_url(u):
    u = u.strip().rstrip(").,;!\"'")
    return u.split("#")[0].split("?")[0]


def resolve_share(u):
    """instagram.com/share/... links redirect to the real post; follow once."""
    if "/share/" not in u:
        return u
    try:
        req = urllib.request.Request(
            u, headers={"User-Agent": "Mozilla/5.0 (Linux; Android 13) "
                                      "AppleWebKit/537.36 Chrome/120 Mobile"})
        with urllib.request.urlopen(req, timeout=10) as r:
            final = r.geturl()
        if "instagram.com" in final and "/accounts/login" not in final \
                and "/share/" not in final:
            return clean_url(final)
    except Exception:
        pass
    return u


def dup_key(url, mode):
    m = CODE_RE.search(url)
    return f"{m.group(1)}:{mode}" if m else f"{url}:{mode}"


def friendly(msg):
    msg = re.sub(r"\x1b\[[0-9;]*m", "", str(msg))
    msg = " ".join(msg.replace("ERROR: ", "").split())
    low = msg.lower()
    if any(k in low for k in ("tunnel connection", "connection refused",
                              "temporary failure", "getaddrinfo",
                              "timed out", "network is unreachable")):
        return "Can't reach Instagram from the server. Check its internet connection."
    short = msg if len(msg) <= 200 else msg[:200].rsplit(" ", 1)[0] + "…"
    if any(k in low for k in ("login", "private", "cookie", "rate-limit",
                              "empty media response", "not available")):
        return (short + "\nInstagram wants a login. "
                "Set IG_COOKIES to a cookies.txt exported from your browser.")
    if "ffmpeg" in low:
        return short + "\nInstall ffmpeg on the server."
    return short


def collect_files(outdir):
    files = sorted(p for p in outdir.iterdir() if p.is_file() and kind_of(p.name))
    media_stems = {p.stem for p in files if kind_of(p.name) in ("video", "audio")}
    out, thumb = [], None
    for p in files:
        k = kind_of(p.name)
        if k == "image" and p.stem in media_stems:
            thumb = thumb or p.name  # a poster for a video/audio, not a photo
        else:
            out.append({"name": p.name, "kind": k, "size": p.stat().st_size})
    if not thumb:
        first = next((f for f in out if f["kind"] == "image"), None)
        thumb = first["name"] if first else None
    return out, thumb


def delete_dir(iid):
    d = MEDIA / iid
    if d.is_dir():
        shutil.rmtree(d, ignore_errors=True)


def prune_jobs():
    now = time.time()
    for k in [k for k, j in jobs.items()
              if j.get("done_at") and now - j["done_at"] > 900]:
        jobs.pop(k, None)


# ---------- auth ----------
@app.before_request
def guard():
    if not PASSWORD:
        return
    a = request.authorization
    if not a or a.password != PASSWORD:
        return Response("Password required", 401,
                        {"WWW-Authenticate": 'Basic realm="IGSERVE"'})


# ---------- download ----------
def run_job(job_id, url, mode):
    job = jobs[job_id]
    uid = uuid.uuid4().hex[:10]
    outdir = MEDIA / uid

    def hook(d):
        if d["status"] == "downloading":
            tot = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            if tot:
                job["progress"] = min(99, round(d["downloaded_bytes"] * 100 / tot))
        elif d["status"] == "finished":
            job["progress"] = 99

    slots.acquire()
    try:
        job["status"] = "downloading"
        if mode == "audio" and not HAS_FFMPEG:
            raise RuntimeError("Audio mode needs ffmpeg on the server.")
        outdir.mkdir(parents=True, exist_ok=True)
        opts = {
            "outtmpl": str(outdir / "%(autonumber)02d.%(ext)s"),
            "writethumbnail": True,
            "quiet": True,
            "no_warnings": True,
            "progress_hooks": [hook],
            "retries": 3,
            "restrictfilenames": True,
        }
        if mode == "audio":
            opts["format"] = "bestaudio/best"
            opts["postprocessors"] = [{"key": "FFmpegExtractAudio",
                                       "preferredcodec": "mp3",
                                       "preferredquality": "192"}]
        else:
            opts["format"] = "bv*+ba/b" if HAS_FFMPEG else "b/bv*+ba"
            opts["merge_output_format"] = "mp4"
        if COOKIES and os.path.exists(COOKIES):
            opts["cookiefile"] = COOKIES

        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)

        files, thumb = collect_files(outdir)
        if not files:
            raise RuntimeError("No media found in this post.")

        info = info or {}
        entries = info.get("entries")
        meta = (entries[0] if entries else info) or {}
        desc = (info.get("description") or meta.get("description") or "").strip()
        first_line = desc.splitlines()[0] if desc else ""
        item = {
            "id": uid,
            "url": url,
            "key": dup_key(url, mode),
            "mode": mode,
            "title": (first_line or meta.get("title") or "Instagram post")[:120],
            "description": desc[:3000],
            "uploader": (info.get("uploader") or meta.get("uploader")
                         or meta.get("channel") or ""),
            "duration": meta.get("duration") or 0,
            "files": files,
            "thumb": thumb,
            "size": sum(f["size"] for f in files),
            "fav": False,
            "added": int(time.time()),
        }
        with lock:
            items = load_index()
            items.insert(0, item)
            save_index(items)
        job["item"] = item["id"]
        job["progress"] = 100
        job["status"] = "done"
    except Exception as e:  # noqa
        job["status"] = "error"
        job["error"] = friendly(e)
        delete_dir(uid)
    finally:
        job["done_at"] = time.time()
        slots.release()


# ---------- api ----------
@app.get("/api/health")
def api_health():
    items = load_index()
    return jsonify(app="igserve", version=VERSION, ffmpeg=HAS_FFMPEG,
                   cookies=bool(COOKIES and os.path.exists(COOKIES)),
                   count=len(items), bytes=sum(i.get("size", 0) for i in items))


@app.post("/api/save")
def api_save():
    data = request.get_json(silent=True) or {}
    text = data.get("text") or data.get("url") or ""
    mode = "audio" if data.get("mode") == "audio" else "video"
    force = bool(data.get("force"))
    found = []
    for m in IG_FIND.findall(text):
        u = clean_url(m)
        if u not in found:
            found.append(u)
    if not found:
        return jsonify(error="No Instagram link found. Paste a post, reel or story link."), 400
    bad = [u for u in found if not IG_RE.match(u)]
    if bad and len(bad) == len(found):
        return jsonify(error="That link isn't a post, reel or story."), 400

    prune_jobs()
    queued, dups = [], []
    existing = {i.get("key"): i["id"] for i in load_index()}
    for u in found:
        if not IG_RE.match(u):
            continue
        u = resolve_share(u)
        key = dup_key(u, mode)
        if not force and key in existing:
            dups.append(existing[key])
            continue
        jid = uuid.uuid4().hex[:8]
        jobs[jid] = {"id": jid, "status": "queued", "progress": 0,
                     "url": u, "mode": mode}
        threading.Thread(target=run_job, args=(jid, u, mode), daemon=True).start()
        queued.append({"id": jid, "url": u})
    return jsonify(jobs=queued, dups=dups)


@app.get("/api/job/<jid>")
def api_job(jid):
    j = jobs.get(jid)
    if not j:
        abort(404)
    return jsonify(j)


@app.get("/api/jobs")
def api_jobs():
    return jsonify([j for j in jobs.values()
                    if j["status"] in ("queued", "downloading")])


@app.get("/api/library")
def api_library():
    return jsonify(load_index())


@app.patch("/api/item/<iid>")
def api_patch(iid):
    if not re.fullmatch(r"[0-9a-f]{10}", iid):
        abort(400)
    data = request.get_json(silent=True) or {}
    with lock:
        items = load_index()
        for i in items:
            if i["id"] == iid:
                if "fav" in data:
                    i["fav"] = bool(data["fav"])
                save_index(items)
                return jsonify(i)
    abort(404)


@app.delete("/api/item/<iid>")
def api_delete(iid):
    if not re.fullmatch(r"[0-9a-f]{10}", iid):
        abort(400)
    with lock:
        save_index([i for i in load_index() if i["id"] != iid])
    delete_dir(iid)
    return jsonify(ok=True)


@app.post("/api/delete")
def api_bulk_delete():
    ids = [i for i in (request.get_json(silent=True) or {}).get("ids", [])
           if isinstance(i, str) and re.fullmatch(r"[0-9a-f]{10}", i)]
    with lock:
        save_index([i for i in load_index() if i["id"] not in ids])
    for i in ids:
        delete_dir(i)
    return jsonify(ok=True, deleted=len(ids))


@app.get("/m/<iid>/<name>")
def media(iid, name):
    if not re.fullmatch(r"[0-9a-f]{10}", iid):
        abort(400)
    # send_from_directory blocks traversal and supports Range (video seeking)
    return send_from_directory(MEDIA / iid, name,
                               as_attachment=bool(request.args.get("dl")),
                               conditional=True, max_age=86400)


@app.get("/")
def index():
    r = Response(PAGE, mimetype="text/html")
    r.headers["Cache-Control"] = "no-cache"
    return r


PAGE = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#0f0f10">
<title>IGSERVE</title>
<style>
:root{--bg:#141415;--deep:#0f0f10;--s1:#19191b;--s2:#232325;--line:rgba(237,237,237,.08);--line2:rgba(237,237,237,.16);
--tx:#ededed;--tx2:#a1a1a6;--mut:#85858b;--acc:#ff4f93;--on-acc:#1a0a12;--ok:#4cc38a;--err:#e5484d;--on-err:#140808;
--e:cubic-bezier(.22,1,.36,1);--mono:ui-monospace,"SF Mono",Menlo,Consolas,monospace;color-scheme:dark}
*{box-sizing:border-box;margin:0;padding:0;-webkit-tap-highlight-color:transparent}
[hidden]{display:none!important}
html{background:var(--bg)}
body{background:var(--bg);color:var(--tx);font:400 15px/22px system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
min-height:100vh;overscroll-behavior-y:contain;font-variant-numeric:tabular-nums}
body.noscroll{overflow:hidden}
button,input,select{font:inherit;color:inherit}
button{cursor:pointer;border:0;background:none;touch-action:manipulation;
transition:background-color 150ms var(--e),color 150ms var(--e),transform 150ms var(--e),opacity 150ms var(--e)}
button:active{transform:scale(.97)}
:focus-visible{outline:2px solid var(--acc);outline-offset:2px}
svg{width:18px;height:18px;fill:none;stroke:currentColor;stroke-width:1.5;stroke-linecap:round;stroke-linejoin:round;flex:none}
.wrap{max-width:960px;margin:0 auto;padding:0 16px}

.top{position:sticky;top:0;z-index:5;background:var(--deep);border-bottom:1px solid var(--line)}
.top .wrap{display:flex;align-items:center;gap:4px;height:56px}
h1{font:600 18px/1 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
#stat{flex:1;min-width:0;color:var(--mut);font:400 12px/16px var(--mono);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;padding-left:8px}
.ic{width:40px;height:40px;border-radius:8px;display:grid;place-items:center;color:var(--tx2)}
.ic:active,.ic.on{background:var(--s2);color:var(--tx)}

.saver{margin:16px 0 8px;background:var(--s1);border:1px solid var(--line);border-radius:20px;padding:12px}
.field{display:flex;align-items:center;gap:8px;background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:0 4px 0 12px}
.field:focus-within{border-color:var(--line2)}
.field input{flex:1;min-width:0;background:none;border:0;outline:0;height:48px;font-size:16px}
.field input::placeholder{color:var(--mut)}
.pastebtn{height:40px;padding:0 12px;border-radius:4px;background:var(--s2);font-weight:500;font-size:14px;display:flex;align-items:center;gap:8px}
.row2{display:flex;gap:8px;margin-top:8px}
.seg{display:flex;height:48px;background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:4px;flex:1}
.seg button{flex:1;border-radius:4px;color:var(--tx2);font-weight:500;font-size:14px}
.seg button.on{background:var(--s2);color:var(--tx)}
.go{height:48px;padding:0 32px;border-radius:8px;font-weight:600;font-size:15px;color:var(--on-acc);background:var(--acc)}
.go:disabled{opacity:.5}

#jobs{display:grid;gap:8px;margin-bottom:8px}
.job{background:var(--s1);border:1px solid var(--line);border-radius:12px;padding:12px}
.jh{display:flex;align-items:center;gap:8px}
.ju{flex:1;min-width:0;font-size:13px;line-height:20px;color:var(--tx2);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.jx{width:28px;height:28px;display:grid;place-items:center;color:var(--mut)}
.jx svg{width:16px;height:16px}
.pb{height:4px;background:var(--s2);border-radius:2px;margin:8px 0;overflow:hidden}
.pb i{display:block;height:100%;width:100%;background:var(--acc);transform:scaleX(0);transform-origin:left;transition:transform 300ms var(--e)}
.js{display:flex;justify-content:space-between;gap:12px;font-size:13px;line-height:20px;color:var(--tx2)}
.job.error{border-color:rgba(229,72,77,.32)}
.job.error .st{color:var(--err);white-space:pre-wrap;display:-webkit-box;-webkit-line-clamp:5;-webkit-box-orient:vertical;overflow:hidden;word-break:break-word}
.job.error .js{flex-direction:column;align-items:flex-start;gap:4px}
.job.error .pb{display:none}.job.done .st{color:var(--ok)}
.retry{color:var(--acc);font-weight:500;font-size:13px}

.tabs{display:flex;gap:8px;overflow-x:auto;scrollbar-width:none;margin:16px -16px 0;padding:0 16px}
.tabs::-webkit-scrollbar{display:none}
.tabs button{flex:none;height:32px;padding:0 12px;border-radius:8px;background:var(--s1);border:1px solid var(--line);color:var(--tx2);font-weight:500;font-size:14px}
.tabs button.on{background:var(--tx);border-color:var(--tx);color:var(--bg)}
.tabs .n{font:400 12px/16px var(--mono);margin-left:8px;color:var(--mut)}.tabs .on .n{color:#5f5f66}
.tools{display:flex;gap:8px;margin:8px 0 12px}
.tools input,.tools select{height:40px;background:var(--s1);border:1px solid var(--line);border-radius:8px;padding:0 12px;outline:0;min-width:0;font-size:14px}
.tools input{flex:1}.tools select{flex:none;max-width:128px}
.tools input:focus-visible,.tools select:focus-visible{outline:2px solid var(--acc);outline-offset:2px}

.grid{display:grid;grid-template-columns:repeat(2,1fr);gap:8px;padding-bottom:112px}
@media(min-width:620px){.grid{grid-template-columns:repeat(auto-fill,minmax(176px,1fr))}}
.card{position:relative;aspect-ratio:4/5;border-radius:12px;overflow:hidden;background:var(--s1);border:1px solid var(--line);cursor:pointer;user-select:none;-webkit-user-select:none;-webkit-touch-callout:none}
.media img,.media video,.ph{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.ph{display:grid;place-items:center;color:var(--mut);background:var(--s2)}.ph svg{width:32px;height:32px}
.meta{position:absolute;left:0;right:0;bottom:0;padding:32px 12px 12px;background:linear-gradient(transparent,rgba(0,0,0,.8));font-size:13px;line-height:20px}
.meta b{display:block;font-weight:500;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.meta .m2{display:flex;justify-content:space-between;gap:8px;color:var(--tx2);font-size:12px;line-height:16px}
.meta .m2 span:first-child{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.meta .m2 span:last-child{font-family:var(--mono);flex:none}
.tag{position:absolute;top:8px;left:8px;background:rgba(0,0,0,.6);border-radius:4px;padding:4px 8px;font:400 12px/16px var(--mono);display:flex;align-items:center;gap:4px}
.tag svg{width:16px;height:16px}
.fav{position:absolute;top:0;right:0;width:44px;height:44px;display:grid;place-items:center;color:#fff;filter:drop-shadow(0 1px 2px rgba(0,0,0,.6))}
.fav.on svg,#lbfav.on svg{fill:currentColor}
.chk{display:none;position:absolute;top:8px;right:8px;width:24px;height:24px;border-radius:50%;border:2px solid #fff;background:rgba(0,0,0,.35);place-items:center;color:transparent}
.chk svg{width:16px;height:16px;stroke-width:2.5}
.selmode .chk{display:grid}.selmode .fav{display:none}
.card.sel{outline:2px solid var(--acc);outline-offset:-2px}
.card.sel .chk{background:var(--acc);border-color:var(--acc);color:var(--on-acc)}
.card.sel .media{opacity:.7}

.empty{grid-column:1/-1;text-align:center;color:var(--tx2);padding:48px 16px}
.empty h2{color:var(--tx);font:500 18px/24px system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;margin-bottom:8px}
.empty p{max-width:32ch;margin:0 auto}

.selbar{position:fixed;left:0;right:0;bottom:0;z-index:8;background:var(--deep);border-top:1px solid var(--line);padding:8px 16px calc(8px + env(safe-area-inset-bottom));display:none;align-items:center;gap:8px}
.selmode .selbar{display:flex}
.selbar b{flex:1;font:400 12px/16px var(--mono);color:var(--tx2);white-space:nowrap}
.selbar button{height:40px;padding:0 12px;border-radius:8px;background:var(--s2);font-weight:500;font-size:14px;display:flex;align-items:center;gap:8px}
.selbar .danger{color:var(--err)}

#lb{position:fixed;inset:0;z-index:20;background:#000;display:none;flex-direction:column}
#lb.on{display:flex}
.lbtop{display:flex;align-items:center;gap:4px;padding:8px;padding-top:max(8px,env(safe-area-inset-top))}
#lbt{flex:1;text-align:center;font-weight:500;font-size:14px;color:var(--tx2);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#lbfav.on{color:var(--tx);background:none}
#stage{flex:1;min-height:0;display:flex;align-items:center;justify-content:center;position:relative;touch-action:pan-y}
#stage img,#stage video{max-width:100%;max-height:100%;object-fit:contain}
.aud{display:flex;flex-direction:column;align-items:center;gap:20px;padding:20px;width:100%}
.aud img{width:min(70vw,320px);aspect-ratio:1;object-fit:cover;border-radius:12px}
.aud audio{width:100%;max-width:420px}
.nav{display:none;position:absolute;top:50%;transform:translateY(-50%);width:40px;height:40px;border-radius:50%;background:rgba(255,255,255,.12);align-items:center;justify-content:center}
.nav:active{transform:translateY(-50%) scale(.97)}
.nav.l{left:12px}.nav.r{right:12px}
@media(pointer:fine){.nav{display:flex}}
#dots{display:flex;justify-content:center;gap:8px;min-height:24px;padding:8px 0 0}
#dots i{width:6px;height:6px;border-radius:50%;background:#48484d}#dots i.on{background:#fff}
.sheet{background:var(--s1);border-top:1px solid var(--line);border-radius:20px 20px 0 0;padding:16px 12px calc(12px + env(safe-area-inset-bottom))}
#cap{color:var(--tx2);font-size:14px;line-height:20px;padding:0 4px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;white-space:normal;cursor:pointer;word-break:break-word}
#cap.open{display:block;max-height:32vh;overflow:auto;white-space:pre-wrap}
.act{display:flex;gap:8px;margin-top:12px;overflow-x:auto;scrollbar-width:none}
.act::-webkit-scrollbar{display:none}
.act>*{flex:1 0 auto;min-width:64px;height:56px;border-radius:8px;background:var(--s2);display:flex;flex-direction:column;align-items:center;justify-content:center;gap:4px;font-size:12px;line-height:16px;font-weight:500;color:var(--tx);text-decoration:none;padding:0 12px}
.act .danger{color:var(--err)}

.dlg{position:fixed;inset:0;z-index:40;background:rgba(0,0,0,.6);display:none;align-items:center;justify-content:center;padding:24px}
.dlg.on{display:flex}
.dlg .box{background:var(--s1);border:1px solid var(--line);border-radius:16px;padding:20px;width:100%;max-width:336px}
.dlg p{font-size:16px;line-height:24px;font-weight:500;margin-bottom:16px}
.dlg .btns{display:flex;gap:8px}
.dlg .btns button{flex:1;height:44px;border-radius:8px;background:var(--s2);font-weight:500}
.dlg .btns .danger{background:var(--err);color:var(--on-err)}

#toast{position:fixed;left:50%;bottom:calc(24px + env(safe-area-inset-bottom));transform:translate(-50%,8px);z-index:50;background:var(--tx);color:var(--bg);padding:12px 16px;border-radius:8px;font-weight:500;font-size:14px;line-height:20px;opacity:0;pointer-events:none;transition:opacity 180ms var(--e),transform 180ms var(--e);max-width:88vw;text-align:center}
#toast.on{opacity:1;transform:translate(-50%,0)}#toast.err{background:var(--err);color:var(--on-err)}
.selmode #toast{bottom:calc(80px + env(safe-area-inset-bottom))}
@media(prefers-reduced-motion:reduce){*{transition:none!important}}
</style></head><body>
<header class="top"><div class="wrap">
<h1>igserve</h1><div id="stat"></div>
<button class="ic" id="selBtn" aria-label="Select items"></button>
<button class="ic" id="gear" aria-label="Server settings" hidden></button>
</div></header>

<main class="wrap">
<form class="saver" id="f" autocomplete="off">
<div class="field"><input id="u" placeholder="Instagram link" inputmode="url" autocapitalize="off" autocorrect="off" spellcheck="false" aria-label="Instagram link">
<button type="button" class="pastebtn" id="paste"></button></div>
<div class="row2"><div class="seg" id="seg"><button type="button" data-m="video" class="on">Video</button><button type="button" data-m="audio">Audio MP3</button></div>
<button class="go" id="b">Save</button></div>
</form>
<div id="jobs"></div>
<div class="tabs" id="tabs"></div>
<div class="tools"><input id="q" type="search" placeholder="Search" aria-label="Search saved">
<select id="sort" aria-label="Sort"><option value="new">Newest</option><option value="old">Oldest</option><option value="big">Largest</option><option value="user">By account</option></select></div>
<div class="grid" id="g"></div>
</main>

<div class="selbar"><button id="sx" aria-label="Done"></button><b id="sc"></b>
<button id="sall">All</button><button id="ssave" hidden></button><button id="sdel" class="danger"></button></div>

<div id="lb" role="dialog" aria-modal="true">
<div class="lbtop"><button class="ic" id="lbx" aria-label="Close"></button><div id="lbt"></div><button class="ic" id="lbfav" aria-label="Favorite"></button></div>
<div id="stage"></div>
<button class="nav l" id="prv" aria-label="Previous"></button><button class="nav r" id="nxt" aria-label="Next"></button>
<div id="dots"></div>
<div class="sheet"><div id="cap"></div><div class="act" id="act"></div></div>
</div>

<div class="dlg" id="dlg"><div class="box"><p id="dlgt"></p><div class="btns"><button id="dlgn">Cancel</button><button id="dlgy" class="danger">Delete</button></div></div></div>
<div id="toast" role="status"></div>

<script>
const $=s=>document.querySelector(s),$$=s=>[...document.querySelectorAll(s)];
const NATIVE=!!window.Native;
const send=o=>{try{window.Native.postMessage(JSON.stringify(o))}catch(e){}};
const esc=s=>String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const store={get(k,d){try{const v=localStorage.getItem(k);return v==null?d:v}catch(e){return d}},set(k,v){try{localStorage.setItem(k,v)}catch(e){}}};
const fmtSize=b=>!b?'':b<1024?b+' B':b<1048576?(b/1024).toFixed(0)+' KB':b<1073741824?(b/1048576).toFixed(b<10485760?1:0)+' MB':(b/1073741824).toFixed(2)+' GB';
const fmtDur=s=>{if(!s)return'';s=Math.round(s);return Math.floor(s/60)+':'+String(s%60).padStart(2,'0')};
const mu=(i,n,dl)=>'/m/'+i.id+'/'+encodeURIComponent(n)+(dl?'?dl=1':'');
const P=d=>'<svg viewBox="0 0 24 24">'+d+'</svg>';
const I={
 star:P('<path d="M12 3.5l2.6 5.4 5.9.8-4.3 4.1 1 5.9L12 16.9 6.8 19.7l1-5.9L3.5 9.7l5.9-.8z"/>'),
 x:P('<path d="M6 6l12 12M18 6L6 18"/>'),
 trash:P('<path d="M4 7h16M10 11v6M14 11v6M6 7l1 12h10l1-12M9 7V4h6v3"/>'),
 dl:P('<path d="M12 4v11M7 11l5 5 5-5M5 20h14"/>'),
 copy:P('<rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V5a1 1 0 0 0-1-1H5a1 1 0 0 0-1 1v10a1 1 0 0 0 1 1h3"/>'),
 ext:P('<path d="M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/>'),
 gear:P('<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/>'),
 sel:P('<circle cx="12" cy="12" r="9"/><path d="M8 12l3 3 5-6"/>'),
 check:P('<path d="M5 12l5 5 9-10"/>'),
 paste:P('<rect x="6" y="5" width="12" height="16" rx="2"/><path d="M9 5V4h6v1M9 11h6M9 15h4"/>'),
 play:'<svg viewBox="0 0 24 24" style="fill:currentColor;stroke:none"><path d="M8 5l11 7-11 7z"/></svg>',
 music:P('<path d="M9 18V6l10-2v12"/><circle cx="7" cy="18" r="2"/><circle cx="17" cy="16" r="2"/>'),
 layers:P('<rect x="8" y="8" width="11" height="11" rx="2"/><path d="M5 15V6a1 1 0 0 1 1-1h9"/>'),
 prev:P('<path d="M15 5l-7 7 7 7"/>'),next:P('<path d="M9 5l7 7-7 7"/>')
};
$('#selBtn').innerHTML=I.sel;$('#gear').innerHTML=I.gear;$('#paste').innerHTML=I.paste+'<span>Paste</span>';
$('#lbx').innerHTML=I.x;$('#lbfav').innerHTML=I.star;$('#prv').innerHTML=I.prev;$('#nxt').innerHTML=I.next;
$('#sx').innerHTML=I.x;$('#sdel').innerHTML=I.trash+'Delete';$('#ssave').innerHTML=I.dl+'Save';

let lib=[],shown=[],cur=null,idx=0,selMode=false,suppress=false,lbOpen=false;
const sel=new Set(),tracked=new Set();
let tab=store.get('tab','all'),sort=store.get('sort','new'),mode=store.get('mode','video');
$('#sort').value=sort;

let tt;function toast(m,k){const t=$('#toast');t.textContent=m;t.className='on '+(k||'');clearTimeout(tt);tt=setTimeout(()=>t.className='',2800)}
window.onSaved=(ok,fail)=>toast(fail?('Saved '+ok+', '+fail+' failed'):('Saved to gallery'),fail?'err':'');
window.onClip=t=>{if(!t){toast('Clipboard is empty');return}$('#u').value=t;if(/instagram\.com\//i.test(t))save(t)};
function askConfirm(t,ok){return new Promise(res=>{$('#dlgt').textContent=t;$('#dlgy').textContent=ok;$('#dlg').classList.add('on');
 const done=v=>{$('#dlg').classList.remove('on');res(v)};$('#dlgy').onclick=()=>done(true);$('#dlgn').onclick=()=>done(false)})}
function copyText(t){
 if(NATIVE){send({t:'copy',text:t});toast('Copied');return}
 const fb=()=>{const a=document.createElement('textarea');a.value=t;document.body.appendChild(a);a.select();try{document.execCommand('copy');toast('Copied')}catch(e){}a.remove()};
 try{navigator.clipboard.writeText(t).then(()=>toast('Copied'),fb)}catch(e){fb()}}

async function load(){
 try{lib=await (await fetch('/api/library')).json()}catch(e){toast('Server unreachable','err');return}
 render();
}
function filtered(){
 const q=$('#q').value.trim().toLowerCase();
 const has=(i,k)=>i.files.some(f=>f.kind===k);
 let a=lib.filter(i=>{
  if(tab==='fav'&&!i.fav)return false;
  if(tab==='video'&&!has(i,'video'))return false;
  if(tab==='image'&&!has(i,'image'))return false;
  if(tab==='audio'&&!has(i,'audio'))return false;
  return !q||((i.title||'')+' '+(i.uploader||'')+' '+(i.description||'')).toLowerCase().includes(q)});
 const s={new:(x,y)=>y.added-x.added,old:(x,y)=>x.added-y.added,big:(x,y)=>(y.size||0)-(x.size||0),
  user:(x,y)=>(x.uploader||'~').localeCompare(y.uploader||'~')||y.added-x.added}[sort];
 return a.sort(s)}
function renderTabs(){
 const has=k=>lib.filter(i=>i.files.some(f=>f.kind===k)).length;
 const defs=[['all','All',lib.length],['video','Videos',has('video')],['image','Photos',has('image')],['audio','Audio',has('audio')],['fav','Favorites',lib.filter(i=>i.fav).length]]
  .filter(d=>d[0]==='all'||d[0]===tab||d[2]>0);
 $('#tabs').innerHTML=defs.map(d=>`<button data-t="${d[0]}" class="${d[0]===tab?'on':''}">${d[1]}${d[2]?'<span class="n">'+d[2]+'</span>':''}</button>`).join('')}
function card(i){
 const f0=i.files[0],vid=i.files.some(f=>f.kind==='video'),aud=!vid&&i.files.some(f=>f.kind==='audio');
 const src=i.thumb?mu(i,i.thumb):(f0.kind==='image'?mu(i,f0.name):null);
 const med=src?`<img loading="lazy" alt="" src="${src}">`:vid?`<video muted preload="metadata" src="${mu(i,f0.name)}#t=0.1"></video>`:`<div class="ph">${I.music}</div>`;
 const d=fmtDur(i.duration);
 const tag=i.files.length>1?`<span class="tag">${I.layers}${i.files.length}</span>`:vid?`<span class="tag">${I.play}${esc(d)}</span>`:aud?`<span class="tag">${I.music}${esc(d)}</span>`:'';
 return `<div class="card${sel.has(i.id)?' sel':''}" data-id="${i.id}"><div class="media">${med}</div>${tag}
 <button class="fav${i.fav?' on':''}" data-fav aria-label="Favorite">${I.star}</button><div class="chk">${I.check}</div>
 <div class="meta"><b>${esc(i.title)}</b><div class="m2"><span>${i.uploader?'@'+esc(i.uploader):''}</span><span>${fmtSize(i.size)}</span></div></div></div>`}
function emptyHtml(){
 return lib.length?`<div class="empty"><h2>No matches</h2><p>Try another search or filter</p></div>`
 :`<div class="empty"><h2>Nothing saved yet</h2><p>Paste a link above or share a post from Instagram to IGSERVE</p></div>`}
function render(){
 shown=filtered();
 const bytes=lib.reduce((a,i)=>a+(i.size||0),0);
 $('#stat').textContent=lib.length?lib.length+' saved, '+fmtSize(bytes):'';
 renderTabs();
 $('#g').innerHTML=shown.length?shown.map(card).join(''):emptyHtml();
 updateSel();
}
$('#tabs').onclick=e=>{const b=e.target.closest('button');if(!b)return;tab=b.dataset.t;store.set('tab',tab);render()};
$('#q').oninput=render;
$('#sort').onchange=e=>{sort=e.target.value;store.set('sort',sort);render()};

/* grid interaction */
const g=$('#g');let lp=null;
g.addEventListener('click',e=>{
 if(suppress){suppress=false;return}
 const c=e.target.closest('.card');if(!c)return;const id=c.dataset.id;
 if(selMode){toggleSel(id);return}
 if(e.target.closest('[data-fav]')){toggleFav(id);return}
 openLb(id)});
g.addEventListener('touchstart',e=>{const c=e.target.closest('.card');if(!c||selMode)return;
 lp=setTimeout(()=>{lp=null;suppress=true;setTimeout(()=>suppress=false,700);try{navigator.vibrate&&navigator.vibrate(15)}catch(_){}enterSel(c.dataset.id)},450)},{passive:true});
['touchend','touchmove','touchcancel'].forEach(t=>g.addEventListener(t,()=>{if(lp){clearTimeout(lp);lp=null}},{passive:true}));
g.addEventListener('contextmenu',e=>e.preventDefault());

async function toggleFav(id){
 const i=lib.find(x=>x.id===id);if(!i)return;i.fav=!i.fav;render();if(cur&&cur.id===id)show(true);
 try{await fetch('/api/item/'+id,{method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({fav:i.fav})})}catch(e){toast('Could not update','err')}}

/* select mode */
function enterSel(id){selMode=true;document.body.classList.add('selmode');$('#selBtn').classList.add('on');if(id)sel.add(id);render()}
function exitSel(){selMode=false;sel.clear();document.body.classList.remove('selmode');$('#selBtn').classList.remove('on');render()}
function toggleSel(id){sel.has(id)?sel.delete(id):sel.add(id);if(!sel.size){exitSel();return}render()}
function updateSel(){const n=sel.size;$('#sc').textContent=n+' selected';$('#ssave').hidden=!NATIVE;$('#sall').textContent=n===shown.length?'None':'All'}
$('#selBtn').onclick=()=>selMode?exitSel():enterSel();
$('#sx').onclick=exitSel;
$('#sall').onclick=()=>{if(sel.size===shown.length)sel.clear();else shown.forEach(i=>sel.add(i.id));if(!sel.size){exitSel();return}render()};
$('#sdel').onclick=async()=>{const ids=[...sel];if(!ids.length)return;
 if(!await askConfirm('Delete '+ids.length+(ids.length>1?' items':' item')+' from the server?','Delete'))return;
 await fetch('/api/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ids})});
 lib=lib.filter(i=>!sel.has(i.id));toast('Deleted');exitSel()};
$('#ssave').onclick=()=>{const files=[];sel.forEach(id=>{const i=lib.find(x=>x.id===id);i&&i.files.forEach(f=>files.push({url:location.origin+mu(i,f.name),name:'igserve_'+i.id+'_'+f.name}))});
 if(files.length){send({t:'save',files});toast('Saving '+files.length+' file'+(files.length>1?'s':'')+'…')}};

/* viewer */
function openLb(id,i0){cur=lib.find(x=>x.id===id);if(!cur)return;idx=i0||0;lbOpen=true;
 $('#lb').classList.add('on');document.body.classList.add('noscroll');history.pushState({lb:1},'');show()}
function closeLb(pop){if(!lbOpen)return;lbOpen=false;$('#lb').classList.remove('on');document.body.classList.remove('noscroll');$('#stage').innerHTML='';if(!pop)history.back()}
addEventListener('popstate',()=>{if(lbOpen)closeLb(true)});
function show(keepMedia){
 const f=cur.files[idx],n=cur.files.length;
 if(!keepMedia){
  let h;
  if(f.kind==='video')h=`<video src="${mu(cur,f.name)}" ${cur.thumb?'poster="'+mu(cur,cur.thumb)+'"':''} controls autoplay playsinline loop></video>`;
  else if(f.kind==='audio')h=`<div class="aud">${cur.thumb?'<img alt="" src="'+mu(cur,cur.thumb)+'">':''}<audio src="${mu(cur,f.name)}" controls autoplay></audio></div>`;
  else h=`<img alt="" src="${mu(cur,f.name)}">`;
  $('#stage').innerHTML=h;
 }
 $('#lbt').textContent=(cur.uploader?'@'+cur.uploader:'')+(n>1?'   '+(idx+1)+' of '+n:'');
 $('#dots').innerHTML=n>1?cur.files.map((_,k)=>`<i class="${k===idx?'on':''}"></i>`).join(''):'';
 $('#lbfav').classList.toggle('on',!!cur.fav);
 const cap=$('#cap');cap.textContent=cur.description||cur.title;cap.classList.remove('open');
 let a='';
 if(NATIVE){a+=`<button data-a="save">${I.dl}<span>Save to phone</span></button>`;if(n>1)a+=`<button data-a="all">${I.dl}<span>Save all ${n}</span></button>`}
 else a+=`<a href="${mu(cur,f.name,1)}" download>${I.dl}<span>Download</span></a>`;
 if(cur.description)a+=`<button data-a="copy">${I.copy}<span>Copy caption</span></button>`;
 a+=NATIVE?`<button data-a="orig">${I.ext}<span>Open post</span></button>`:`<a href="${esc(cur.url)}" target="_blank" rel="noopener">${I.ext}<span>Open post</span></a>`;
 a+=`<button data-a="del" class="danger">${I.trash}<span>Delete</span></button>`;
 $('#act').innerHTML=a;
}
function go(d){
 const n=cur.files.length;
 if(n>1&&idx+d>=0&&idx+d<n){idx+=d;show();return}
 const k=shown.findIndex(x=>x.id===cur.id),nx=shown[k+d];if(!nx)return;
 cur=nx;idx=d>0?0:nx.files.length-1;show()}
$('#prv').onclick=()=>go(-1);$('#nxt').onclick=()=>go(1);$('#lbx').onclick=()=>closeLb();
$('#lbfav').onclick=()=>toggleFav(cur.id);
$('#cap').onclick=()=>$('#cap').classList.toggle('open');
$('#act').onclick=async e=>{const b=e.target.closest('[data-a]');if(!b)return;const a=b.dataset.a;
 if(a==='save'){const f=cur.files[idx];send({t:'save',files:[{url:location.origin+mu(cur,f.name),name:'igserve_'+cur.id+'_'+f.name}]});toast('Saving…')}
 if(a==='all'){send({t:'save',files:cur.files.map(f=>({url:location.origin+mu(cur,f.name),name:'igserve_'+cur.id+'_'+f.name}))});toast('Saving '+cur.files.length+' files…')}
 if(a==='copy')copyText(cur.description);
 if(a==='orig')send({t:'open',url:cur.url});
 if(a==='del'){if(!await askConfirm('Delete this post from the server?','Delete'))return;
  const id=cur.id;await fetch('/api/item/'+id,{method:'DELETE'});lib=lib.filter(i=>i.id!==id);closeLb();render();toast('Deleted')}};
let tx=0,ty=0,noswipe=false;const st=$('#stage');
st.addEventListener('touchstart',e=>{const t=e.touches[0];tx=t.clientX;ty=t.clientY;noswipe=false;
 const el=e.target;if(el.tagName==='AUDIO')noswipe=true;
 if(el.tagName==='VIDEO'){const r=el.getBoundingClientRect();if(t.clientY>r.bottom-64)noswipe=true}},{passive:true});
st.addEventListener('touchend',e=>{if(noswipe)return;const t=e.changedTouches[0],dx=t.clientX-tx,dy=t.clientY-ty;
 if(Math.abs(dx)>60&&Math.abs(dx)>Math.abs(dy)*1.5)go(dx<0?1:-1)},{passive:true});
document.addEventListener('keydown',e=>{if(!lbOpen)return;if(e.key==='Escape')closeLb();if(e.key==='ArrowRight')go(1);if(e.key==='ArrowLeft')go(-1)});

/* saving */
function setMode(m){mode=m;store.set('mode',m);$$('#seg button').forEach(b=>b.classList.toggle('on',b.dataset.m===m))}
setMode(mode);
$('#seg').onclick=e=>{const b=e.target.closest('button');if(b)setMode(b.dataset.m)};
$('#f').onsubmit=e=>{e.preventDefault();save($('#u').value.trim())};
async function save(text,force){
 if(!text){$('#u').focus();return}
 const b=$('#b');b.disabled=true;
 try{
  const r=await fetch('/api/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text,mode,force:!!force})});
  const d=await r.json();
  if(!r.ok){toast(d.error||'Could not save','err');return}
  $('#u').value='';
  d.jobs.forEach(j=>track(j.id,j.url));
  if(d.dups.length&&!d.jobs.length){toast('Already saved, opened it');openLb(d.dups[0])}
  else if(d.dups.length)toast(d.dups.length+' already saved, skipped');
 }catch(err){toast('Server unreachable','err')}finally{b.disabled=false}
}
$('#paste').onclick=async()=>{
 if(NATIVE){send({t:'paste'});return}
 try{const t=await navigator.clipboard.readText();if(t){window.onClip(t);return}}catch(e){}
 $('#u').focus();toast('Long-press the field to paste')};

function track(id,url){
 if(tracked.has(id))return;tracked.add(id);
 const el=document.createElement('div');el.className='job';
 el.innerHTML=`<div class="jh"><span class="ju"></span><button class="jx" aria-label="Dismiss">${I.x}</button></div><div class="pb"><i></i></div><div class="js"><span class="st">Waiting</span><span class="pc"></span></div>`;
 el.querySelector('.ju').textContent=url;
 $('#jobs').prepend(el);
 let t=null;const stop=()=>{clearInterval(t)};
 el.querySelector('.jx').onclick=()=>{stop();el.remove()};
 async function poll(){
  let j;try{const r=await fetch('/api/job/'+id);if(r.status===404){stop();el.remove();return}j=await r.json()}catch(e){return}
  el.querySelector('.pb i').style.transform='scaleX('+(j.progress/100)+')';
  const s=el.querySelector('.st'),pc=el.querySelector('.pc');
  if(j.status==='queued')s.textContent='Waiting for a free slot';
  if(j.status==='downloading'){s.textContent='Downloading';pc.textContent=j.progress?j.progress+'%':''}
  if(j.status==='done'){stop();el.classList.add('done');s.textContent='Saved';pc.textContent='';load();setTimeout(()=>el.remove(),2500)}
  if(j.status==='error'){stop();el.classList.add('error');s.textContent=j.error||'Could not save';pc.innerHTML='<button class="retry">Retry</button>';
   pc.querySelector('.retry').onclick=()=>{stop();el.remove();save(url,true)}}
 }
 t=setInterval(poll,900);poll();
}
async function resume(){try{(await (await fetch('/api/jobs')).json()).forEach(j=>track(j.id,j.url))}catch(e){}}

if(NATIVE){$('#gear').hidden=false;$('#gear').onclick=()=>send({t:'settings'})}
document.addEventListener('visibilitychange',()=>{if(!document.hidden)load()});
const shared=new URLSearchParams(location.search).get('url');
if(shared)history.replaceState(null,'','/');
load().then(()=>{resume();if(shared)save(shared)});
</script></body></html>
"""

if __name__ == "__main__":
    print(f"IGSERVE {VERSION} on http://0.0.0.0:{PORT}   data: {BASE}")
    print(f"ffmpeg: {'yes' if HAS_FFMPEG else 'NO (audio mode off; install ffmpeg)'}")
    if not COOKIES:
        print("tip: set IG_COOKIES=cookies.txt for stories and private posts")
    app.run(host="0.0.0.0", port=PORT, threaded=True)
