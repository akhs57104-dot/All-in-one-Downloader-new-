"""
Tech Arslan Social Downloader
Public social-media video/audio downloader with a multi-source fallback chain.

Per platform, sources are tried in order until one returns usable media:
  1. yt-dlp        (primary extractor library, 1000+ sites)
  2. gallery-dl    (image/social platforms: Instagram, Pinterest, X, Reddit...)
  3. Cobalt API    (public cobalt instance, if reachable)
  4. Direct page   (og:video / twitter:player:stream / JSON-LD contentUrl)

Public content only. No login bypass, no DRM, no private posts.
"""
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
from urllib.parse import urlparse, quote

import requests
from flask import Flask, jsonify, request, Response, stream_with_context

app = Flask(__name__)

UA = ("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36")

PLATFORMS = [
    ("youtube",    r"(youtube\.com|youtu\.be|youtube-nocookie\.com)"),
    ("tiktok",     r"(tiktok\.com|vm\.tiktok|vt\.tiktok)"),
    ("instagram",  r"instagram\.com"),
    ("facebook",   r"(facebook\.com|fb\.watch|fb\.com)"),
    ("twitter",    r"(twitter\.com|x\.com|t\.co)"),
    ("snapchat",   r"snapchat\.com"),
    ("pinterest",  r"(pinterest\.[a-z.]+|pin\.it)"),
    ("reddit",     r"(reddit\.com|redd\.it)"),
    ("vimeo",      r"vimeo\.com"),
    ("dailymotion", r"(dailymotion\.com|dai\.ly)"),
    ("soundcloud", r"soundcloud\.com"),
    ("twitch",     r"twitch\.tv"),
    ("terabox",    r"(terabox|1024tera|mirrobox|nephobox|freeterabox)"),
]

# Fallback order per platform. First source that returns media wins.
CHAINS = {
    "instagram":  ["gallery-dl", "yt-dlp", "cobalt", "direct"],
    "pinterest":  ["gallery-dl", "yt-dlp", "direct"],
    "twitter":    ["yt-dlp", "gallery-dl", "cobalt", "direct"],
    "reddit":     ["yt-dlp", "gallery-dl", "cobalt", "direct"],
    "snapchat":   ["yt-dlp", "direct"],
    "soundcloud": ["yt-dlp", "direct"],
}
DEFAULT_CHAIN = ["yt-dlp", "cobalt", "gallery-dl", "direct"]


def detect_platform(url):
    host = (urlparse(url).hostname or "").lower()
    for name, pat in PLATFORMS:
        if re.search(pat, host):
            return name
    return "web"


def is_safe_url(url):
    """Block non-http(s) and private/loopback targets (SSRF guard)."""
    try:
        p = urlparse(url)
        if p.scheme not in ("http", "https") or not p.hostname:
            return False
        blocked = [ipaddress.ip_network(n) for n in (
            "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
            "127.0.0.0/8", "169.254.0.0/16", "::1/128", "fc00::/7", "fe80::/10")]
        for info in socket.getaddrinfo(p.hostname, None):
            ip = ipaddress.ip_address(info[4][0])
            # 198.18.0.0/15 is used by some proxy DNS setups for public hosts; allow it.
            if any(ip in net for net in blocked):
                return False
        return True
    except Exception:
        return False


def fmt_size(n):
    if not n:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def clean_formats(raw):
    """Dedupe + sort formats: progressive (video+audio) first, then video-only, then audio."""
    seen, out = set(), []
    for f in raw:
        if not f.get("url"):
            continue
        key = (f.get("height") or 0, f.get("ext"), f.get("has_audio"), f.get("has_video"))
        if key in seen:
            continue
        seen.add(key)
        out.append(f)
    def rank(f):
        kind = 0 if (f["has_video"] and f["has_audio"]) else (1 if f["has_video"] else 2)
        return (kind, -(f.get("height") or 0), -(f.get("tbr") or 0))
    return sorted(out, key=rank)[:24]


# ---------------------------------------------------------------- sources
def src_ytdlp(url):
    import yt_dlp
    opts = {
        "quiet": True, "no_warnings": True, "noplaylist": True,
        "socket_timeout": 15, "retries": 1, "extractor_retries": 1,
        "http_headers": {"User-Agent": UA},
        "skip_download": True,
        # Only for local testing behind a TLS-intercepting proxy; keep off in production.
        "nocheckcertificate": os.environ.get("DOWNLOADER_NO_CHECK_CERT") == "1",
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if info.get("_type") == "playlist" and info.get("entries"):
        info = next((e for e in info["entries"] if e), info)
    formats = []
    for f in info.get("formats") or []:
        if f.get("protocol") in ("m3u8", "m3u8_native", "http_dash_segments"):
            continue  # streams that cannot be saved as a single file
        formats.append({
            "url": f.get("url"), "ext": f.get("ext") or "mp4",
            "height": f.get("height"), "width": f.get("width"),
            "tbr": f.get("tbr"), "filesize": f.get("filesize") or f.get("filesize_approx"),
            "has_video": f.get("vcodec") not in (None, "none"),
            "has_audio": f.get("acodec") not in (None, "none"),
            "note": f.get("format_note") or "",
        })
    if not formats and info.get("url"):
        formats.append({"url": info["url"], "ext": info.get("ext") or "mp4",
                        "height": info.get("height"), "width": info.get("width"),
                        "tbr": None, "filesize": info.get("filesize"),
                        "has_video": True, "has_audio": True, "note": ""})
    if not formats:
        raise ValueError("yt-dlp: koi format nahi mila")
    return {"title": info.get("title") or "Video", "thumbnail": info.get("thumbnail"),
            "duration": info.get("duration"), "uploader": info.get("uploader"),
            "formats": clean_formats(formats)}


def src_gallerydl(url):
    exe = os.path.join(os.path.dirname(sys.executable), "gallery-dl")
    if not os.path.exists(exe):
        exe = "gallery-dl"
    proc = subprocess.run([exe, "-j", "--no-input", url],
                          capture_output=True, text=True, timeout=30)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise ValueError("gallery-dl: " + (proc.stderr or "koi media nahi mila")[:200])
    data = json.loads(proc.stdout)
    formats, title, thumb = [], "Media", None
    for item in data:
        # gallery-dl -j rows: [type, url, metadata]
        if isinstance(item, list) and len(item) >= 2 and isinstance(item[1], str) \
                and item[1].startswith("http"):
            meta = item[2] if len(item) > 2 and isinstance(item[2], dict) else {}
            ext = (meta.get("extension") or urlparse(item[1]).path.rsplit(".", 1)[-1] or "mp4").lower()
            is_img = ext in ("jpg", "jpeg", "png", "webp", "gif")
            formats.append({"url": item[1], "ext": ext, "height": meta.get("height"),
                            "width": meta.get("width"), "tbr": None, "filesize": None,
                            "has_video": not is_img, "has_audio": not is_img,
                            "note": "photo" if is_img else ""})
            title = meta.get("title") or meta.get("description") or title
            thumb = thumb or (item[1] if is_img else meta.get("thumbnail"))
    if not formats:
        raise ValueError("gallery-dl: koi media URL nahi mila")
    return {"title": str(title)[:120], "thumbnail": thumb, "duration": None,
            "uploader": None, "formats": clean_formats(formats)}


COBALT_INSTANCES = [
    "https://api.cobalt.tools/",
    "https://cobalt-api.kwiatekmiki.com/",
]


def src_cobalt(url):
    last = None
    for api in COBALT_INSTANCES:
        try:
            r = requests.post(api, json={"url": url, "videoQuality": "1080"},
                              headers={"Accept": "application/json",
                                       "Content-Type": "application/json",
                                       "User-Agent": UA}, timeout=20)
            data = r.json()
            status = data.get("status")
            if status in ("tunnel", "redirect") and data.get("url"):
                return {"title": data.get("filename") or "Video", "thumbnail": None,
                        "duration": None, "uploader": None,
                        "formats": [{"url": data["url"], "ext": "mp4", "height": None,
                                     "width": None, "tbr": None, "filesize": None,
                                     "has_video": True, "has_audio": True, "note": "cobalt"}]}
            if status == "picker" and data.get("picker"):
                formats = [{"url": p["url"], "ext": "mp4" if p.get("type") == "video" else "jpg",
                            "height": None, "width": None, "tbr": None, "filesize": None,
                            "has_video": p.get("type") == "video",
                            "has_audio": p.get("type") == "video",
                            "note": p.get("type") or ""} for p in data["picker"]]
                return {"title": "Media", "thumbnail": data.get("audio"), "duration": None,
                        "uploader": None, "formats": clean_formats(formats)}
            last = (data.get("error") or {}).get("code") or status
        except Exception as e:  # instance down / auth required -> next
            last = str(e)[:120]
    raise ValueError(f"cobalt: {last}")


def src_direct(url):
    r = requests.get(url, headers={"User-Agent": UA}, timeout=20)
    html = r.text
    patterns = [
        r'property="og:video(?::secure_url)?"\s+content="([^"]+)"',
        r'content="([^"]+)"\s+property="og:video(?::secure_url)?"',
        r'name="twitter:player:stream"\s+content="([^"]+)"',
        r'"contentUrl"\s*:\s*"([^"]+\.(?:mp4|webm)[^"]*)"',
        r'"playable_url(?:_quality_hd)?"\s*:\s*"([^"]+)"',
    ]
    found = []
    for pat in patterns:
        for m in re.findall(pat, html):
            u = m.replace("\\/", "/").replace("&amp;", "&")
            if u.startswith("http") and u not in found:
                found.append(u)
    title_m = re.search(r'property="og:title"\s+content="([^"]+)"', html)
    img_m = re.search(r'property="og:image"\s+content="([^"]+)"', html)
    if not found:
        raise ValueError("direct: page mein video link nahi mila")
    formats = [{"url": u, "ext": "mp4", "height": None, "width": None, "tbr": None,
                "filesize": None, "has_video": True, "has_audio": True, "note": ""}
               for u in found[:4]]
    return {"title": title_m.group(1) if title_m else "Video",
            "thumbnail": img_m.group(1).replace("&amp;", "&") if img_m else None,
            "duration": None, "uploader": None, "formats": formats}


SOURCES = {"yt-dlp": src_ytdlp, "gallery-dl": src_gallerydl,
           "cobalt": src_cobalt, "direct": src_direct}


# ---------------------------------------------------------------- routes
@app.get("/healthz")
def healthz():
    return jsonify(ok=True, service="tech-arslan-social-downloader")


@app.post("/api/extract")
def extract():
    url = ((request.get_json(silent=True) or {}).get("url") or "").strip()
    if not url or not is_safe_url(url):
        return jsonify(ok=False, error="Sahi public link paste karo (http/https)."), 400
    platform = detect_platform(url)
    chain = CHAINS.get(platform, DEFAULT_CHAIN)
    tried = []
    for name in chain:
        try:
            result = SOURCES[name](url)
            for f in result["formats"]:
                f["size_label"] = fmt_size(f.get("filesize"))
                h = f.get("height")
                f["label"] = (f"{h}p" if h else "Best") + f" · {f['ext'].upper()}"
                if f["has_video"] and not f["has_audio"]:
                    f["label"] += " · bina awaz"
                elif f["has_audio"] and not f["has_video"]:
                    f["label"] = "Audio · " + f["ext"].upper()
            return jsonify(ok=True, platform=platform, source=name, tried=tried, **result)
        except Exception as e:
            tried.append({"source": name, "error": str(e)[:220]})
    return jsonify(ok=False, platform=platform, tried=tried,
                   error="Saare sources fail ho gaye. Link public hai ya nahi check karo, "
                         "private/login wali video download nahi hoti."), 502


@app.get("/api/download")
def download():
    """Proxy-stream the media file so the browser saves it with a proper name."""
    url = request.args.get("url", "")
    name = re.sub(r"[^\w\-. ]+", "_", request.args.get("name", "video.mp4"))[:90]
    if not is_safe_url(url):
        return jsonify(ok=False, error="Invalid download URL"), 400
    headers = {"User-Agent": UA}
    if request.headers.get("Range"):
        headers["Range"] = request.headers["Range"]
    try:
        upstream = requests.get(url, headers=headers, stream=True, timeout=30)
    except Exception as e:
        return jsonify(ok=False, error=str(e)[:200]), 502
    resp_headers = {
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}",
        "Content-Type": upstream.headers.get("Content-Type", "application/octet-stream"),
        "Accept-Ranges": "bytes",
    }
    for h in ("Content-Length", "Content-Range"):
        if upstream.headers.get(h):
            resp_headers[h] = upstream.headers[h]
    return Response(stream_with_context(upstream.iter_content(256 * 1024)),
                    status=upstream.status_code, headers=resp_headers)


@app.get("/")
def index():
    return INDEX_HTML


INDEX_HTML = r"""<!DOCTYPE html>
<html lang="ur"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Tech Arslan — Social Downloader</title>
<style>
*{box-sizing:border-box;margin:0;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
body{background:linear-gradient(160deg,#0b1020,#131a33 55%,#0b2a2a);color:#eef2ff;min-height:100vh;padding:18px 14px 40px}
.wrap{max-width:640px;margin:0 auto}
.logo{display:flex;align-items:center;gap:12px;margin:10px 0 4px}
.badge{width:52px;height:52px;border-radius:16px;background:linear-gradient(135deg,#f5c542,#ff8a3d);display:grid;place-items:center;font-weight:900;color:#1a1200;font-size:20px}
h1{font-size:24px} .sub{color:#aab6d8;font-size:13px;margin:2px 0 18px 64px}
.card{background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.12);border-radius:20px;padding:16px;backdrop-filter:blur(8px)}
input{width:100%;padding:15px;border-radius:14px;border:1px solid rgba(255,255,255,.18);background:rgba(0,0,0,.35);color:#fff;font-size:15px;outline:none}
input:focus{border-color:#f5c542}
button{width:100%;margin-top:12px;padding:15px;border:0;border-radius:14px;background:linear-gradient(135deg,#f5c542,#ff8a3d);color:#1a1200;font-weight:800;font-size:16px;cursor:pointer}
button:disabled{opacity:.55}
.platforms{display:flex;flex-wrap:wrap;gap:7px;margin-top:14px}
.platforms span{font-size:12px;padding:6px 10px;border-radius:999px;background:rgba(255,255,255,.08);color:#cdd8f5}
#status{margin-top:14px;font-size:14px;color:#ffd98a;min-height:20px}
#result{margin-top:16px;display:none}
#result img{width:100%;border-radius:16px;max-height:320px;object-fit:cover}
.title{font-weight:700;margin:12px 0 4px;font-size:16px}
.meta{color:#aab6d8;font-size:13px;margin-bottom:12px}
.fmt{display:flex;justify-content:space-between;align-items:center;gap:10px;background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.1);border-radius:14px;padding:12px;margin-top:9px}
.fmt b{font-size:15px}.fmt small{color:#aab6d8;display:block}
.fmt a{background:#22c55e;color:#04150a;font-weight:800;text-decoration:none;padding:10px 16px;border-radius:11px;white-space:nowrap}
.note{color:#8fa0c4;font-size:12px;margin-top:18px;line-height:1.6}
.src{color:#7ee2a8;font-size:13px}
</style></head><body><div class="wrap">
<div class="logo"><div class="badge">TA</div><h1>Social Downloader</h1></div>
<p class="sub">Tech Arslan Software Solutions — kisi bhi social app ki public video download karo</p>
<div class="card">
<input id="url" type="url" placeholder="Video ka link yahan paste karo…">
<button id="go" onclick="extract()">Download Nikalo</button>
<div class="platforms"><span>YouTube</span><span>TikTok</span><span>Instagram</span><span>Facebook</span><span>X / Twitter</span><span>Pinterest</span><span>Reddit</span><span>Vimeo</span><span>Dailymotion</span><span>SoundCloud</span><span>Snapchat</span></div>
<div id="status"></div>
<div id="result"></div>
</div>
<p class="note">Note: Sirf public videos download hoti hain. Private, login wali ya paid/DRM content nahi. Har platform ke peeche 3–4 sources hain — ek fail ho to website khud doosra try karti hai. Apni download ki hui video ka istemal apni zimmedari par karo.</p>
</div>
<script>
const $=id=>document.getElementById(id);
function esc(s){return (s||'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
async function extract(){
  const url=$('url').value.trim();
  if(!url){$('status').textContent='Pehle link paste karo.';return}
  $('go').disabled=true;$('result').style.display='none';
  $('status').textContent='Sources try ho rahe hain… (ek fail ho to doosra chalega)';
  try{
    const r=await fetch('/api/extract',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({url})});
    const d=await r.json();
    if(!d.ok){$('status').textContent='❌ '+d.error;return}
    $('status').innerHTML='✅ Mil gaya — source: <span class="src">'+esc(d.source)+'</span> · platform: '+esc(d.platform);
    let h='';
    if(d.thumbnail)h+='<img src="'+esc(d.thumbnail)+'" alt="">';
    h+='<div class="title">'+esc(d.title)+'</div>';
    h+='<div class="meta">'+esc(d.uploader||'')+(d.duration?' · '+Math.round(d.duration/60)+':'+String(Math.round(d.duration%60)).padStart(2,'0'):'')+'</div>';
    const base=(d.title||'video').replace(/[^\w\- ]+/g,'_').slice(0,60);
    for(const f of d.formats){
      const name=base+'.'+f.ext;
      const dl='/api/download?url='+encodeURIComponent(f.url)+'&name='+encodeURIComponent(name);
      h+='<div class="fmt"><div><b>'+esc(f.label)+'</b><small>'+esc(f.size_label||'')+(f.note?' · '+esc(f.note):'')+'</small></div><a href="'+dl+'">Download</a></div>';
    }
    $('result').innerHTML=h;$('result').style.display='block';
  }catch(e){$('status').textContent='❌ Network error, dobara try karo.'}
  finally{$('go').disabled=false}
}
$('url').addEventListener('keydown',e=>{if(e.key==='Enter')extract()});
</script></body></html>"""

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
