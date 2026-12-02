#!/usr/bin/env python3
"""
IGSERVE - self-hosted Instagram media saver + library server.
Single file. Flask + yt-dlp.

    pip install flask yt-dlp
    python igserver.py            # http://0.0.0.0:8080

Env vars:
    IG_PORT        port (default 8080)
    IG_DATA        storage dir (default ./ig_data)
    IG_COOKIES     path to cookies.txt (Netscape format) - needed for
                   private/age-gated posts and stories
    IG_PASSWORD    optional; if set, UI/API require it (HTTP basic auth,
                   any username)

For personal use on content you have the right to save.
"""
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path

from flask import (Flask, Response, abort, jsonify, request,
                   send_from_directory)

try:
    import yt_dlp
except ImportError:
    raise SystemExit("Missing dependency: pip install yt-dlp flask")

BASE = Path(os.environ.get("IG_DATA", "ig_data")).resolve()
MEDIA = BASE / "media"
INDEX = BASE / "index.json"
COOKIES = os.environ.get("IG_COOKIES")
PASSWORD = os.environ.get("IG_PASSWORD")
PORT = int(os.environ.get("IG_PORT", "8080"))
MEDIA.mkdir(parents=True, exist_ok=True)

IG_RE = re.compile(
    r"^https?://(www\.|m\.)?instagram\.com/([^/\s]+/)*(p|reel|reels|tv|stories)/[^\s]+$",
    re.I)


def resolve_share(u):
    """instagram.com/share/... links redirect to the real post; follow once."""
    if "/share/" not in u:
        return u
    try:
        import urllib.request
        req = urllib.request.Request(
            u, headers={"User-Agent": "Mozilla/5.0 (Linux; Android 13) "
                                      "AppleWebKit/537.36 Chrome/120 Mobile"})
        with urllib.request.urlopen(req, timeout=10) as r:
            final = r.geturl()
        if "instagram.com" in final and "/accounts/login" not in final \
                and "/share/" not in final:
            return final
    except Exception:
        pass
    return u

app = Flask(__name__)
lock = threading.Lock()
jobs = {}  # job_id -> dict(status, progress, error, url)


# ---------- storage ----------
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


# ---------- auth ----------
@app.before_request
def guard():
    if not PASSWORD:
        return
    a = request.authorization
    if not a or a.password != PASSWORD:
        return Response("Auth required", 401,
                        {"WWW-Authenticate": 'Basic realm="IGSERVE"'})


# ---------- download ----------
def run_job(job_id, url):
    job = jobs[job_id]
    uid = uuid.uuid4().hex[:10]
    outdir = MEDIA / uid
    outdir.mkdir(parents=True, exist_ok=True)

    def hook(d):
        if d["status"] == "downloading":
            tot = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            if tot:
                job["progress"] = round(d["downloaded_bytes"] * 100 / tot)
        elif d["status"] == "finished":
            job["progress"] = 100

    opts = {
        "outtmpl": str(outdir / "%(autonumber)02d.%(ext)s"),
        "format": "bv*+ba/b",
        "merge_output_format": "mp4",
        "writethumbnail": True,
        "noplaylist": False,
        "quiet": True,
        "no_warnings": True,
        "progress_hooks": [hook],
        "retries": 3,
        "restrictfilenames": True,
    }
    if COOKIES and os.path.exists(COOKIES):
        opts["cookiefile"] = COOKIES

    try:
        job["status"] = "downloading"
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)

        files = []
        thumb = None
        for f in sorted(outdir.iterdir()):
            ext = f.suffix.lower()
            if ext in (".mp4", ".mov", ".webm", ".mkv"):
                files.append({"name": f.name, "kind": "video"})
            elif ext in (".jpg", ".jpeg", ".png", ".webp"):
                # thumbnails written for videos share the stem of the video
                stem = f.stem
                if any(Path(x["name"]).stem == stem and x["kind"] == "video"
                       for x in files) or \
                        (outdir / (stem + ".mp4")).exists():
                    thumb = thumb or f.name
                else:
                    files.append({"name": f.name, "kind": "image"})
        if not files:
            raise RuntimeError("No media found")

        if not thumb:
            first_img = next((x for x in files if x["kind"] == "image"), None)
            thumb = first_img["name"] if first_img else None

        entries = info.get("entries") if info else None
        meta = (entries[0] if entries else info) or {}
        item = {
            "id": uid,
            "url": url,
            "title": (meta.get("title") or meta.get("description")
                      or "Instagram media")[:140],
            "uploader": meta.get("uploader") or meta.get("channel") or "",
            "files": files,
            "thumb": thumb,
            "added": int(time.time()),
        }
        with lock:
            items = load_index()
            items.insert(0, item)
            save_index(items)
        job["status"] = "done"
        job["item"] = item
    except Exception as e:  # noqa
        job["status"] = "error"
        msg = str(e)
        msg = re.sub(r"\x1b\[[0-9;]*m", "", msg)
        if "login" in msg.lower() or "private" in msg.lower() \
                or "rate-limit" in msg.lower():
            msg += "  (Instagram needs a login: set IG_COOKIES to a cookies.txt)"
        job["error"] = msg[-400:]
        try:
            for f in outdir.iterdir():
                f.unlink()
            outdir.rmdir()
        except Exception:
            pass


# ---------- api ----------
@app.post("/api/save")
def api_save():
    data = request.get_json(silent=True) or {}
    urls = [u.strip() for u in re.split(r"\s+", data.get("url", "")) if u.strip()]
    if not urls:
        return jsonify(error="No URL"), 400
    ids = []
    for u in urls:
        u = u.split("#")[0]
        if not IG_RE.match(u):
            return jsonify(error=f"Not an Instagram post/reel/story URL: {u}"), 400
        u = resolve_share(u)
        jid = uuid.uuid4().hex[:8]
        jobs[jid] = {"status": "queued", "progress": 0, "url": u}
        threading.Thread(target=run_job, args=(jid, u), daemon=True).start()
        ids.append(jid)
    return jsonify(jobs=ids)


@app.get("/api/job/<jid>")
def api_job(jid):
    j = jobs.get(jid)
    if not j:
        abort(404)
    return jsonify(j)


@app.get("/api/library")
def api_library():
    return jsonify(load_index())


@app.delete("/api/item/<iid>")
def api_delete(iid):
    if not re.fullmatch(r"[0-9a-f]{10}", iid):
        abort(400)
    with lock:
        items = [i for i in load_index() if i["id"] != iid]
        save_index(items)
    d = MEDIA / iid
    if d.is_dir():
        for f in d.iterdir():
            f.unlink()
        d.rmdir()
    return jsonify(ok=True)


@app.get("/m/<iid>/<name>")
def media(iid, name):
    if not re.fullmatch(r"[0-9a-f]{10}", iid):
        abort(400)
    dl = request.args.get("dl")
    # send_from_directory blocks traversal and supports Range (video seeking)
    return send_from_directory(MEDIA / iid, name, as_attachment=bool(dl),
                               conditional=True, max_age=86400)


@app.get("/")
def index():
    return Response(PAGE, mimetype="text/html")


PAGE = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#0b0b0d">
<title>IGSERVE</title>
<style>
:root{--bg:#0b0b0d;--panel:#141418;--line:#232329;--txt:#ececf1;--dim:#8b8b96;
--acc:#e1306c;--acc2:#f7a24a;--ok:#4ade80;--err:#f87171}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--txt);font:15px/1.4 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;
padding:env(safe-area-inset-top) 0 40px}
.wrap{max-width:1100px;margin:0 auto;padding:0 16px}
header{padding:28px 0 18px;display:flex;align-items:baseline;gap:12px}
h1{font-size:22px;letter-spacing:.18em;font-weight:800;
background:linear-gradient(90deg,var(--acc),var(--acc2));-webkit-background-clip:text;color:transparent}
header span{color:var(--dim);font-size:13px}
.bar{display:flex;gap:8px;background:var(--panel);border:1px solid var(--line);
border-radius:14px;padding:8px}
.bar input{flex:1;min-width:0;background:transparent;border:0;outline:0;color:var(--txt);
font-size:15px;padding:10px 12px}
button{cursor:pointer;border:0;border-radius:10px;font-weight:700;font-size:14px}
.go{background:linear-gradient(90deg,var(--acc),var(--acc2));color:#fff;padding:0 22px}
.go:disabled{opacity:.5}
#jobs{margin:12px 0 4px;display:grid;gap:8px}
.job{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:10px 12px;font-size:13px}
.job .u{color:var(--dim);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.job .s{margin-top:6px;display:flex;justify-content:space-between}
.pb{height:4px;background:var(--line);border-radius:4px;margin-top:6px;overflow:hidden}
.pb i{display:block;height:100%;width:0;background:linear-gradient(90deg,var(--acc),var(--acc2));transition:width .3s}
.job.error .s{color:var(--err)}.job.done .s{color:var(--ok)}
.tools{display:flex;justify-content:space-between;align-items:center;margin:22px 0 12px}
.tools h2{font-size:13px;color:var(--dim);letter-spacing:.12em;font-weight:600}
.tools input{background:var(--panel);border:1px solid var(--line);border-radius:10px;
color:var(--txt);padding:8px 12px;outline:0;width:180px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(160px,1fr));gap:10px}
.card{position:relative;background:var(--panel);border:1px solid var(--line);border-radius:12px;
overflow:hidden;cursor:pointer;aspect-ratio:4/5}
.card img,.card video{width:100%;height:100%;object-fit:cover;display:block}
.card .meta{position:absolute;left:0;right:0;bottom:0;padding:22px 10px 8px;font-size:12px;
background:linear-gradient(transparent,rgba(0,0,0,.85))}
.card .meta b{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.card .meta span{color:var(--dim)}
.badge{position:absolute;top:8px;right:8px;background:rgba(0,0,0,.65);border-radius:8px;
padding:2px 7px;font-size:11px;font-weight:700}
.empty{color:var(--dim);text-align:center;padding:60px 0}
#lb{position:fixed;inset:0;background:rgba(0,0,0,.94);display:none;z-index:10;
flex-direction:column;align-items:center;justify-content:center;padding:16px}
#lb.on{display:flex}
#stage{max-width:min(94vw,720px);max-height:72vh;display:flex;align-items:center}
#stage img,#stage video{max-width:100%;max-height:72vh;border-radius:10px}
#cap{margin-top:12px;color:var(--dim);font-size:13px;max-width:700px;text-align:center}
.act{margin-top:12px;display:flex;gap:8px;flex-wrap:wrap;justify-content:center}
.act a,.act button{background:var(--panel);border:1px solid var(--line);color:var(--txt);
padding:9px 16px;border-radius:10px;text-decoration:none;font-size:14px;font-weight:600}
.act .del{color:var(--err)}
.x{position:absolute;top:calc(12px + env(safe-area-inset-top));right:16px;background:var(--panel);
color:var(--txt);width:38px;height:38px;border-radius:50%;font-size:18px}
</style></head><body>
<div class="wrap">
<header><h1>IGSERVE</h1><span id="count"></span></header>
<form class="bar" id="f">
<input id="u" placeholder="Paste Instagram post / reel / story link(s)" autocomplete="off" autofocus>
<button class="go" id="b">Save</button>
</form>
<div id="jobs"></div>
<div class="tools"><h2>LIBRARY</h2><input id="q" placeholder="Search"></div>
<div class="grid" id="g"></div>
</div>

<div id="lb">
<button class="x" onclick="closeLb()">✕</button>
<div id="stage"></div><div id="cap"></div>
<div class="act" id="act"></div>
</div>

<script>
const $=s=>document.querySelector(s);
let lib=[],cur=null,idx=0;
const esc=s=>(s||'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const mu=(i,n,dl)=>`/m/${i.id}/${encodeURIComponent(n)}${dl?'?dl=1':''}`;

async function load(){
  lib=await (await fetch('/api/library')).json();
  render();
}
function render(){
  const q=$('#q').value.toLowerCase();
  const items=lib.filter(i=>(i.title+i.uploader).toLowerCase().includes(q));
  $('#count').textContent=lib.length+' saved';
  $('#g').innerHTML=items.length?items.map(i=>{
    const t=i.thumb?mu(i,i.thumb):null;
    const first=i.files[0];
    const vid=first.kind==='video';
    const media=t?`<img loading="lazy" src="${t}">`:
      (vid?`<video muted preload="metadata" src="${mu(i,first.name)}#t=0.1"></video>`:`<img loading="lazy" src="${mu(i,first.name)}">`);
    const badge=i.files.length>1?i.files.length+' ▦':(vid?'▶':'');
    return `<div class="card" onclick="openLb('${i.id}')">${media}
      ${badge?`<div class="badge">${badge}</div>`:''}
      <div class="meta"><b>${esc(i.title)}</b><span>${esc(i.uploader)}</span></div></div>`}).join('')
    :'<div class="empty" style="grid-column:1/-1">Nothing here yet. Paste a link above.</div>';
}
function openLb(id){cur=lib.find(i=>i.id===id);idx=0;show();$('#lb').classList.add('on')}
function closeLb(){$('#lb').classList.remove('on');$('#stage').innerHTML=''}
function show(){
  const f=cur.files[idx];
  $('#stage').innerHTML=f.kind==='video'
    ?`<video src="${mu(cur,f.name)}" controls autoplay playsinline loop></video>`
    :`<img src="${mu(cur,f.name)}">`;
  $('#cap').textContent=(cur.uploader?'@'+cur.uploader+' · ':'')+cur.title+
    (cur.files.length>1?`  (${idx+1}/${cur.files.length})`:'');
  let h='';
  if(cur.files.length>1)h+=`<button onclick="step(-1)">‹</button><button onclick="step(1)">›</button>`;
  h+=`<a href="${mu(cur,f.name,1)}">Download</a><a href="${esc(cur.url)}" target="_blank" rel="noopener">Original</a>
      <button class="del" onclick="del('${cur.id}')">Delete</button>`;
  $('#act').innerHTML=h;
}
function step(d){idx=(idx+d+cur.files.length)%cur.files.length;show()}
async function del(id){
  if(!confirm('Delete this item?'))return;
  await fetch('/api/item/'+id,{method:'DELETE'});closeLb();load();
}
document.addEventListener('keydown',e=>{
  if(!$('#lb').classList.contains('on'))return;
  if(e.key==='Escape')closeLb();
  if(cur&&cur.files.length>1){if(e.key==='ArrowRight')step(1);if(e.key==='ArrowLeft')step(-1)}
});
$('#q').oninput=render;

$('#f').onsubmit=async e=>{
  e.preventDefault();
  const url=$('#u').value.trim();if(!url)return;
  $('#b').disabled=true;
  try{
    const r=await fetch('/api/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({url})});
    const d=await r.json();
    if(!r.ok){toast(url,d.error);return}
    $('#u').value='';
    d.jobs.forEach(track);
  }finally{$('#b').disabled=false}
};
function toast(u,msg){
  const el=document.createElement('div');el.className='job error';
  el.innerHTML=`<div class="u">${esc(u)}</div><div class="s"><span>${esc(msg)}</span></div>`;
  $('#jobs').prepend(el);setTimeout(()=>el.remove(),8000);
}
function track(id){
  const el=document.createElement('div');el.className='job';
  el.innerHTML=`<div class="u"></div><div class="pb"><i></i></div><div class="s"><span>queued</span><span></span></div>`;
  $('#jobs').prepend(el);
  const t=setInterval(async()=>{
    const j=await (await fetch('/api/job/'+id)).json();
    el.querySelector('.u').textContent=j.url;
    el.querySelector('.pb i').style.width=j.progress+'%';
    el.querySelector('.s span').textContent=j.status==='error'?j.error:j.status;
    el.querySelector('.s span:last-child').textContent=j.status==='downloading'?j.progress+'%':'';
    if(j.status==='done'||j.status==='error'){
      clearInterval(t);el.classList.add(j.status);
      if(j.status==='done'){el.querySelector('.s span').textContent='saved';load();setTimeout(()=>el.remove(),3000)}
      else setTimeout(()=>el.remove(),15000);
    }
  },800);
}
load();
// Opened via share-to-app (or a bookmark): /?url=<instagram link> saves it straight away.
const sharedUrl=new URLSearchParams(location.search).get('url');
if(sharedUrl){$('#u').value=sharedUrl;history.replaceState(null,'','/');$('#f').requestSubmit();}
</script></body></html>
"""

if __name__ == "__main__":
    print(f"IGSERVE on http://0.0.0.0:{PORT}  data: {BASE}")
    if not COOKIES:
        print("tip: set IG_COOKIES=cookies.txt for private posts / stories")
    app.run(host="0.0.0.0", port=PORT, threaded=True)
