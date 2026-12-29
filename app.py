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
    "facebook":   ["yt-dlp", "gallery-dl", "cobalt", "direct"],
    "tiktok":     ["tikwm", "yt-dlp", "gallery-dl", "cobalt", "direct"],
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
    raw = sorted(raw, key=lambda f: -(f.get("tbr") or 0))
    for f in raw:
        if not f.get("url"):
            continue
        is_img = (f.get("ext") or "").lower() in ("jpg","jpeg","png","webp","gif")
        # Carousel/slideshow ki har photo alag rakho — url se dedupe karo
        if is_img:
            key = ("img", f.get("url"))
        elif f.get("has_audio") and not f.get("has_video"):
            key = ("audio", f.get("ext"), round(f.get("abr") or f.get("tbr") or 0))
        else:
            key = (f.get("height") or 0, f.get("ext"), f.get("has_audio"), f.get("has_video"), f.get("watermark"))
        if key in seen:
            continue
        seen.add(key)
        out.append(f)
    def rank(f):
        is_img = (f.get("ext") or "").lower() in ("jpg","jpeg","png","webp","gif")
        # Video resolutions high->low (awaz wali usi height par pehle), phir audio, photos, thumbnail
        kind = 3 if f.get("kind") == "thumbnail" else (2 if is_img else (0 if f["has_video"] else 1))
        return (kind, -(f.get("height") or 0), 0 if f.get("has_audio") else 1, -(f.get("tbr") or 0))
    return sorted(out, key=rank)[:60]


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
    entries = [e for e in (info.get("entries") or []) if e] if info.get("_type") in ("playlist","multi_video") else []
    formats = []
    for e in entries:  # carousel post: har photo/video alag format
        eu = e.get("url")
        if eu and (e.get("ext") or "").lower() in ("jpg","jpeg","png","webp","gif","mp4","mov"):
            ext = (e.get("ext") or "jpg").lower()
            is_img = ext in ("jpg","jpeg","png","webp","gif")
            formats.append({"url": eu, "ext": ext, "height": e.get("height"),
                            "width": e.get("width"), "tbr": None,
                            "filesize": e.get("filesize"),
                            "has_video": not is_img, "has_audio": not is_img,
                            "note": "photo" if is_img else ""})
    if entries and formats:
        return {"title": info.get("title") or "Post", "thumbnail": info.get("thumbnail"),
                "duration": None, "uploader": info.get("uploader"),
                "formats": clean_formats(formats)}
    if entries:
        info = entries[0]
    for f in info.get("formats") or []:
        if f.get("protocol") in ("m3u8", "m3u8_native", "http_dash_segments"):
            continue  # streams that cannot be saved as a single file
        if (f.get("ext") or "") == "mhtml" or "storyboard" in (f.get("format_note") or ""):
            continue
        if f.get("vcodec") in (None, "none") and f.get("acodec") in (None, "none"):
            continue
        formats.append({
            "url": f.get("url"), "ext": f.get("ext") or "mp4",
            "height": f.get("height"), "width": f.get("width"),
            "tbr": f.get("tbr"), "abr": f.get("abr"), "fps": f.get("fps"),
            "filesize": f.get("filesize") or f.get("filesize_approx"),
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
            "video_id": info.get("id"),
            "playlist_title": info.get("playlist_title"), "playlist_index": info.get("playlist_index"),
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
            is_audio = ext in ("mp3", "m4a", "aac", "ogg", "opus", "wav")
            formats.append({"url": item[1], "ext": ext, "height": meta.get("height"),
                            "width": meta.get("width"), "tbr": None, "filesize": None,
                            "has_video": not is_img and not is_audio,
                            "has_audio": not is_img,
                            "note": "photo" if is_img else ("audio" if is_audio else "")})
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
    def og(prop):
        m = re.search(r'property="og:%s"[^>]*content="([^"]+)"' % prop, html) or \
            re.search(r'content="([^"]+)"[^>]*property="og:%s"' % prop, html)
        return m
    title_m, img_m = og("title"), og("image")
    if not found and img_m:  # photo post: og:image hi asal photo hoti hai aksar
        u = img_m.group(1).replace("&amp;", "&")
        return {"title": title_m.group(1) if title_m else "Photo post",
                "thumbnail": u, "duration": None, "uploader": None,
                "formats": [{"url": u, "ext": "jpg", "height": None, "width": None,
                             "tbr": None, "filesize": None, "has_video": False,
                             "has_audio": False, "note": "photo"}]}
    if not found:
        raise ValueError("direct: page mein video/photo link nahi mila")
    formats = [{"url": u, "ext": "mp4", "height": None, "width": None, "tbr": None,
                "filesize": None, "has_video": True, "has_audio": True, "note": ""}
               for u in found[:4]]
    return {"title": title_m.group(1) if title_m else "Video",
            "thumbnail": img_m.group(1).replace("&amp;", "&") if img_m else None,
            "duration": None, "uploader": None, "formats": formats}


def src_tikwm(url):
    """TikTok reference source: bina-watermark + watermark dono, audio, cover, photos."""
    r = requests.get("https://www.tikwm.com/api/", params={"url": url, "hd": 1},
                     headers={"User-Agent": UA}, timeout=20)
    data = (r.json() or {}).get("data") or {}
    if not data:
        raise ValueError("tikwm: video nahi mili")
    formats = []
    def add(u, note, wm, size=None, audio=False, img=False):
        if u:
            formats.append({"url": u, "ext": "jpg" if img else ("mp3" if audio else "mp4"),
                            "height": None, "width": None, "tbr": None, "abr": None,
                            "filesize": size, "has_video": not audio and not img,
                            "has_audio": not img, "note": note, "watermark": wm})
    add(data.get("hdplay") or data.get("play"), "Bina Watermark · HD", False, data.get("hd_size") or data.get("size"))
    if data.get("play") and data.get("play") != (data.get("hdplay") or ""):
        add(data.get("play"), "Bina Watermark", False, data.get("size"))
    add(data.get("wmplay"), "Watermark ke saath", True, data.get("wm_size"))
    for img in data.get("images") or []:
        add(img, "photo", False, None, img=True)
    add(data.get("music"), "audio", False, None, audio=True)
    if not formats:
        raise ValueError("tikwm: koi media nahi mila")
    author = (data.get("author") or {}).get("unique_id")
    return {"title": data.get("title") or "TikTok Video", "thumbnail": data.get("cover"),
            "duration": data.get("duration"), "uploader": author,
            "formats": clean_formats(formats)}


def youtube_video_id(url):
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/|live/)([A-Za-z0-9_-]{6,})", url)
    return m.group(1) if m else None


def is_youtube_playlist(url):
    return "list=" in url and not youtube_video_id(url) or "/playlist" in urlparse(url).path


def src_youtube_playlist(url):
    import yt_dlp
    opts = {"quiet": True, "no_warnings": True, "extract_flat": "in_playlist",
            "playlistend": 50, "socket_timeout": 20, "retries": 1,
            "skip_download": True,
            "nocheckcertificate": os.environ.get("DOWNLOADER_NO_CHECK_CERT") == "1"}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    entries = []
    for e in info.get("entries") or []:
        if not e:
            continue
        vid = e.get("id")
        thumb = None
        thumbs = e.get("thumbnails") or []
        if thumbs:
            thumb = thumbs[-1].get("url")
        if not thumb and vid:
            thumb = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
        entries.append({"id": vid, "title": e.get("title") or "Video",
                        "url": e.get("url") if str(e.get("url", "")).startswith("http")
                               else f"https://www.youtube.com/watch?v={vid}",
                        "thumbnail": thumb, "duration": e.get("duration"),
                        "uploader": e.get("uploader") or e.get("channel")})
    if not entries:
        raise ValueError("Playlist khaali hai ya private hai")
    total = info.get("playlist_count") or len(entries)
    return {"playlist": True, "title": info.get("title") or "YouTube Playlist",
            "thumbnail": entries[0]["thumbnail"], "duration": None,
            "uploader": info.get("uploader") or info.get("channel"),
            "entries": entries, "total": total, "formats": [],
            "note": (f"Playlist mein kul {total} videos hain. Pehli {len(entries)} dikha raha hoon — "
                     "videos select karke ek saath download karo, ya Options dabao.")}


def add_thumbnails(result, platform, url):
    """Thumbnail download options: YouTube maxres/hq/mq, baaki platforms par jo cover mila."""
    thumbs = []
    vid = result.get("video_id") or (youtube_video_id(url) if platform == "youtube" else None)
    if platform == "youtube" and vid:
        for name, label, w, h in [("maxresdefault", "Thumbnail · Bara (1280×720)", 1280, 720),
                                  ("hqdefault", "Thumbnail · Darmiyana (480×360)", 480, 360),
                                  ("mqdefault", "Thumbnail · Chhota (320×180)", 320, 180)]:
            thumbs.append({"url": f"https://i.ytimg.com/vi/{vid}/{name}.jpg", "ext": "jpg",
                           "height": h, "width": w, "tbr": None, "filesize": None,
                           "has_video": False, "has_audio": False,
                           "note": "thumbnail", "kind": "thumbnail", "label": label})
    elif result.get("thumbnail"):
        thumbs.append({"url": result["thumbnail"], "ext": "jpg", "height": None, "width": None,
                       "tbr": None, "filesize": None, "has_video": False, "has_audio": False,
                       "note": "thumbnail", "kind": "thumbnail", "label": "Thumbnail · JPG"})
    existing = {f.get("url") for f in result["formats"]}
    result["formats"] = result["formats"] + [t for t in thumbs if t["url"] not in existing]


def label_formats(result):
    photo_n = 0
    for f in result["formats"]:
        f["size_label"] = fmt_size(f.get("filesize"))
        h = f.get("height")
        is_img = (f.get("ext") or "").lower() in ("jpg", "jpeg", "png", "webp", "gif")
        if f.get("kind") == "thumbnail":
            continue
        if is_img:
            photo_n += 1
            f["kind"] = "image"
            f["label"] = f"Photo {photo_n} · {f['ext'].upper()}" + (f" · {h}p" if h else "")
        elif f["has_audio"] and not f["has_video"]:
            f["kind"] = "audio"
            kbps = f.get("abr") or f.get("tbr")
            f["label"] = "Audio (MP3 jaisa) · " + f["ext"].upper() + (f" · {int(kbps)} kbps" if kbps else "") + " · bina video"
        else:
            f["kind"] = "video"
            f["label"] = (f"{h}p" if h else "Best") + (f" {int(f['fps'])}fps" if f.get("fps") and f["fps"] > 30 else "") + f" · {f['ext'].upper()}"
            if f.get("note") and ("Watermark" in f["note"]):
                f["label"] += " · " + f["note"]
            if f["has_video"] and f["has_audio"]:
                f["label"] += " · awaz ke saath"
            elif f["has_video"] and not f["has_audio"]:
                f["label"] += " · bina awaz"


SOURCES = {"yt-dlp": src_ytdlp, "gallery-dl": src_gallerydl, "tikwm": src_tikwm,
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
    if platform == "youtube":
        url = re.sub(r"//(m\.|music\.)?youtube\.com/", "//www.youtube.com/", url)
        url = url.replace("//youtube.com/", "//www.youtube.com/")
    # YouTube playlist: videos ki list do, har video click par alag extract hogi
    if platform == "youtube" and is_youtube_playlist(url):
        try:
            result = src_youtube_playlist(url)
            return jsonify(ok=True, platform=platform, source="yt-dlp", tried=[], **result)
        except Exception as e:
            return jsonify(ok=False, platform=platform,
                           tried=[{"source": "yt-dlp-playlist", "error": str(e)[:220]}],
                           error="Playlist nahi khuli. Playlist public hai ya nahi check karo."), 502
    chain = CHAINS.get(platform, DEFAULT_CHAIN)
    tried = []
    for name in chain:
        try:
            result = SOURCES[name](url)
            add_thumbnails(result, platform, url)
            label_formats(result)
            if "list=" in url and platform == "youtube" and not result.get("playlist_title"):
                result["playlist_note"] = "Ye video ek playlist ka hissa hai. Poori playlist chahiye to playlist wala link paste karo."
            elif result.get("playlist_title"):
                result["playlist_note"] = f"Ye video playlist \"{result['playlist_title']}\" ka hissa hai."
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
<meta name="description" content="Tech Arslan Social Downloader — kisi bhi social app ki public video download karo. By Tech Arslan Software Solutions.">
<style>
:root{--bg:#070a18;--ink:#f2f5ff;--mut:#a7b2d8;--acc:#ffb347;--card:rgba(255,255,255,.06);--line:rgba(255,255,255,.14);--pc:#ff7a45;--pc2:#ffb347}
*{box-sizing:border-box;margin:0;padding:0;-webkit-tap-highlight-color:transparent}
html{scroll-behavior:smooth}
body{font-family:system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;background:var(--bg);color:var(--ink);line-height:1.55;overflow-x:hidden;min-height:100vh;display:flex;flex-direction:column}
.bg{position:fixed;inset:0;z-index:-2;background:radial-gradient(900px 600px at 85% -10%,#2a1a5e 0,transparent 60%),radial-gradient(800px 550px at -10% 25%,#07303a 0,transparent 60%),linear-gradient(165deg,#070a18,#0c1230 55%,#071a1c)}
.blob{position:fixed;border-radius:50%;filter:blur(70px);opacity:.5;z-index:-1;pointer-events:none}
.b1{width:340px;height:340px;background:#ff7a45;top:-120px;right:-100px;animation:drift 22s ease-in-out infinite alternate}
.b2{width:300px;height:300px;background:#8b5cf6;top:38%;left:-140px;animation:drift 26s ease-in-out infinite alternate-reverse}
.b3{width:260px;height:260px;background:#0ea5b7;bottom:-110px;right:-70px;animation:drift 24s ease-in-out infinite alternate}
@keyframes drift{from{transform:translate(0,0) scale(1)}to{transform:translate(-40px,50px) scale(1.15)}}
nav{position:sticky;top:0;z-index:50;background:rgba(9,12,28,.78);backdrop-filter:blur(16px) saturate(1.4);-webkit-backdrop-filter:blur(16px) saturate(1.4);border-bottom:1px solid var(--line)}
.navin{display:flex;align-items:center;gap:11px;padding:12px 16px;max-width:760px;margin:0 auto}
.logo{width:46px;height:46px;flex:0 0 46px;border-radius:14px;background:linear-gradient(140deg,#ffd166,#ff7a45 60%,#e94f37);display:grid;place-items:center;font-weight:900;font-size:19px;color:#221100;box-shadow:0 8px 22px rgba(255,122,69,.45),inset 0 1px 0 rgba(255,255,255,.6);text-decoration:none}
.brand{line-height:1.15}.brand b{font-size:18px;letter-spacing:.2px}.brand span{display:block;font-size:10px;letter-spacing:2.4px;color:var(--mut)}
main{flex:1;width:100%;max-width:760px;margin:0 auto;padding:0 16px}
.view{display:none}
.view.on{display:block;animation:fade .28s ease}
@keyframes fade{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
.hero{padding:40px 0 4px;text-align:center}
h1{font-size:clamp(34px,9vw,54px);line-height:1.08;font-weight:900;letter-spacing:-.5px}
h1 .grad{background:linear-gradient(92deg,#ffd166,#ff7a45 45%,#c084fc 80%,#22d3ee);-webkit-background-clip:text;background-clip:text;color:transparent}
.sub{color:var(--mut);font-size:15.5px;margin-top:10px}
.uni{margin:24px auto 6px;text-align:left}
.uni h2{font-size:19px;font-weight:900;margin-bottom:4px}
.uni p{color:var(--mut);font-size:14px;margin-bottom:14px}
.detect{display:none;margin-top:12px;padding:10px 14px;border-radius:999px;background:rgba(255,179,71,.14);border:1px solid rgba(255,179,71,.45);color:#ffe1b3;font-size:14px;font-weight:800;text-align:center}
.pick{margin:26px 2px 12px;font-size:15px;font-weight:800;letter-spacing:.3px;color:var(--ink)}
.pick span{color:var(--mut);font-weight:600}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:14px;padding-bottom:8px}
@media(min-width:640px){.grid{grid-template-columns:repeat(3,1fr)}}
.tile{display:flex;flex-direction:column;align-items:center;gap:3px;text-align:center;text-decoration:none;color:var(--ink);padding:26px 12px 22px;border-radius:24px;border:1px solid var(--line);background:rgba(255,255,255,.055);background:linear-gradient(165deg,color-mix(in srgb,var(--c) 30%,transparent),rgba(255,255,255,.045) 68%);backdrop-filter:blur(18px) saturate(1.5);-webkit-backdrop-filter:blur(18px) saturate(1.5);box-shadow:0 18px 40px rgba(0,0,0,.38),inset 0 1px 0 rgba(255,255,255,.18);transition:transform .15s ease,border-color .15s ease}
.tile:hover{border-color:color-mix(in srgb,var(--c) 65%,white)}
.tile:active{transform:scale(.965)}
.tile .ic{width:62px;height:62px;border-radius:19px;display:grid;place-items:center;margin-bottom:9px;color:#fff;box-shadow:0 12px 26px rgba(0,0,0,.4),inset 0 1px 0 rgba(255,255,255,.45)}
.tile .ic svg{width:31px;height:31px;fill:currentColor}
.tile b{font-size:18px;line-height:1.2}
.tile small{color:var(--mut);font-size:13px;font-weight:600}
.back{display:inline-flex;align-items:center;gap:7px;margin-top:20px;padding:10px 16px;border-radius:999px;background:rgba(255,255,255,.08);border:1px solid var(--line);color:var(--ink);font-size:14.5px;font-weight:800;text-decoration:none}
.back:active{background:rgba(255,255,255,.18)}
.phead{text-align:center;padding:26px 0 2px}
.phead .ic{width:78px;height:78px;border-radius:24px;display:grid;place-items:center;margin:0 auto 14px;color:#fff;box-shadow:0 16px 34px rgba(0,0,0,.45),inset 0 1px 0 rgba(255,255,255,.45)}
.phead .ic svg{width:40px;height:40px;fill:currentColor}
.phead h1{font-size:clamp(30px,8vw,44px)}
.phead h1 .pname{background:linear-gradient(92deg,var(--pc2),var(--pc));-webkit-background-clip:text;background-clip:text;color:transparent}
.glass{background:var(--card);border:1px solid var(--line);border-radius:22px;backdrop-filter:blur(18px) saturate(1.5);-webkit-backdrop-filter:blur(18px) saturate(1.5);box-shadow:0 22px 50px rgba(0,0,0,.4),inset 0 1px 0 rgba(255,255,255,.18)}
.dl{padding:24px 20px;margin:26px auto 10px;position:relative;overflow:hidden}
.dl:before{content:"";position:absolute;inset:0 0 auto;height:3px;background:linear-gradient(90deg,var(--pc2),var(--pc))}
.field{display:flex;gap:9px}
input{flex:1;min-width:0;height:58px;border-radius:15px;border:1.5px solid var(--line);background:rgba(4,6,18,.55);color:var(--ink);padding:0 15px;font-size:15.5px;outline:none}
input:focus{border-color:var(--pc)}
button{font-family:inherit;cursor:pointer;border:0}
.paste{height:58px;padding:0 18px;border-radius:15px;background:rgba(255,255,255,.1);border:1px solid var(--line);color:var(--ink);font-weight:700;font-size:14.5px}
.paste:active{background:rgba(255,255,255,.2)}
.clear{height:58px;padding:0 15px;border-radius:15px;background:rgba(244,63,94,.16);border:1px solid rgba(244,63,94,.5);color:#fecdd3;font-weight:800;font-size:14.5px;white-space:nowrap}
.clear:active{background:rgba(244,63,94,.32)}
.go{width:100%;height:60px;margin-top:12px;border-radius:16px;background:linear-gradient(92deg,var(--pc2),var(--pc));color:#fff;text-shadow:0 1px 3px rgba(0,0,0,.35);font-size:18px;font-weight:900;letter-spacing:.2px;box-shadow:0 14px 32px rgba(0,0,0,.4),inset 0 1px 0 rgba(255,255,255,.5)}
.go:active{transform:scale(.985)}
.go:disabled{opacity:.65}
.msg{margin-top:14px;font-size:14.5px;display:none;padding:13px 15px;border-radius:13px}
.msg.err{display:block;background:rgba(244,63,94,.14);border:1px solid rgba(244,63,94,.45);color:#fecdd3}
.msg.info{display:block;background:rgba(34,211,238,.12);border:1px solid rgba(34,211,238,.4);color:#cffafe}
.spin{display:inline-block;width:17px;height:17px;border:3px solid rgba(255,255,255,.35);border-top-color:#fff;border-radius:50%;vertical-align:-3px;margin-right:8px;animation:sp .7s linear infinite}
@keyframes sp{to{transform:rotate(360deg)}}
.result{margin-top:16px;display:none}
.reshead{display:flex;gap:13px;align-items:center;margin-bottom:13px;text-align:left}
.reshead img{width:88px;height:60px;object-fit:cover;border-radius:12px;border:1px solid var(--line)}
.reshead b{font-size:15px;display:block}.reshead span{color:var(--mut);font-size:13px}
.fmt{display:flex;align-items:center;gap:10px;width:100%;text-align:left;padding:14px 15px;margin-top:9px;border-radius:14px;background:rgba(255,255,255,.07);border:1px solid var(--line);color:var(--ink);font-size:15px;font-weight:700;text-decoration:none}
.fmt small{margin-left:auto;color:var(--mut);font-weight:600}
.fmt .dlic{width:34px;height:34px;flex:0 0 34px;border-radius:10px;background:linear-gradient(140deg,var(--pc2),var(--pc));color:#fff;display:grid;place-items:center;font-weight:900}
.fmt:active{background:rgba(255,255,255,.16)}
.plitem{display:flex;align-items:center;gap:11px;width:100%;text-align:left;padding:11px;margin-top:9px;border-radius:14px;background:rgba(255,255,255,.07);border:1px solid var(--line);color:var(--ink);font-size:14.5px;font-weight:700}
.plitem img{width:92px;height:54px;object-fit:cover;border-radius:10px;flex:none}
.plitem small{display:block;color:var(--mut);font-weight:600;margin-top:2px}
.plitem:active{background:rgba(255,255,255,.16)}

.plbar{margin:14px 0 4px;padding:16px;border-radius:18px;background:rgba(255,255,255,.06);border:1px solid var(--line)}
.plbar .lbl{font-size:13px;font-weight:800;letter-spacing:.4px;color:var(--mut);text-transform:uppercase;margin:12px 0 8px}
.plbar .lbl:first-child{margin-top:0}
.seg{display:flex;gap:8px}
.seg button{flex:1;height:52px;border-radius:14px;background:rgba(255,255,255,.08);border:1.5px solid var(--line);color:var(--ink);font-size:16px;font-weight:900}
.seg button.on{background:linear-gradient(92deg,var(--pc2),var(--pc));border-color:transparent;color:#fff;text-shadow:0 1px 3px rgba(0,0,0,.35)}
.plbar select{width:100%;height:52px;border-radius:14px;border:1.5px solid var(--line);background:rgba(4,6,18,.7);color:var(--ink);padding:0 14px;font-size:15.5px;font-weight:700;outline:none}
.plrow{display:flex;gap:9px;margin-top:12px}
.plrow button{flex:1;height:50px;border-radius:14px;background:rgba(255,255,255,.1);border:1px solid var(--line);color:var(--ink);font-weight:800;font-size:14.5px}
.plrow button:active{background:rgba(255,255,255,.2)}
.selcount{text-align:center;margin-top:12px;font-weight:900;font-size:15px}
.batchgo{width:100%;height:60px;margin-top:10px;border-radius:16px;background:linear-gradient(92deg,var(--pc2),var(--pc));color:#fff;text-shadow:0 1px 3px rgba(0,0,0,.35);font-size:17.5px;font-weight:900;box-shadow:0 14px 32px rgba(0,0,0,.4),inset 0 1px 0 rgba(255,255,255,.5)}
.batchgo:disabled{opacity:.6}
.batchstop{display:none;width:100%;height:52px;margin-top:10px;border-radius:14px;background:rgba(244,63,94,.18);border:1.5px solid rgba(244,63,94,.55);color:#fecdd3;font-size:15.5px;font-weight:900}
.plprog{display:none;margin-top:14px}
.plprog .bar{height:12px;border-radius:999px;background:rgba(255,255,255,.12);overflow:hidden}
.plprog .fill{height:100%;width:0;border-radius:999px;background:linear-gradient(92deg,var(--pc2),var(--pc));transition:width .35s ease}
.plprog .ptxt{margin-top:8px;font-size:14px;font-weight:700;color:var(--mut);text-align:center}
.plhint{margin-top:12px;font-size:13px;color:var(--mut);text-align:center;line-height:1.5}
.plitem.sel{border-color:var(--pc);background:rgba(255,179,71,.13)}
.plcheck{width:27px;height:27px;flex:none;accent-color:#ff7a45;cursor:pointer}
.plopts{flex:none;height:42px;padding:0 13px;border-radius:12px;background:rgba(255,255,255,.1);border:1px solid var(--line);color:var(--ink);font-weight:800;font-size:13px}
.switch{margin-top:20px;text-align:center;color:var(--mut);font-size:13.5px}
.switch a{color:var(--acc);font-weight:800;text-decoration:none}
footer{text-align:center;color:var(--mut);font-size:13.5px;padding:34px 16px 30px}
footer b{color:var(--ink)}
footer a{color:var(--acc);text-decoration:none;font-weight:700}
@media(prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}html{scroll-behavior:auto}}
</style></head><body>
<div class="bg"></div><div class="blob b1"></div><div class="blob b2"></div><div class="blob b3"></div>
<nav><div class="navin">
<a class="logo" href="#/" aria-label="Home">TA</a>
<div class="brand"><b>Tech Arslan</b><span>SOFTWARE SOLUTIONS</span></div>
</div></nav>

<main>
<!-- HOME: platform buttons -->
<section class="view" id="view-home">
<header class="hero">
<h1>Social <span class="grad">Downloader</span></h1>
<p class="sub">Kisi bhi social app ki public video, ek click mein download.</p>
</header>
<div class="glass dl uni" id="universal">
<h2>🔍 Kisi bhi app ka link paste karo</h2>
<p>YouTube, TikTok, Instagram, Facebook — jo bhi ho, platform khud pehchan lega.</p>
<div class="field">
<input id="uUrl" type="url" inputmode="url" placeholder="🔗 Video ka link yahan paste karo…" autocomplete="off">
<button class="paste" id="uPasteBtn" type="button">Paste</button>
<button class="clear" id="uClearBtn" type="button" aria-label="Link clear karo">✕ Clear</button>
</div>
<button class="go" id="uGoBtn" type="button">⬇ Download Nikalo</button>
<div class="detect" id="uDetected"></div>
<div class="msg" id="uMsg" role="status"></div>
<div class="result" id="uResult"></div>
</div>
<p class="pick">Ya platform choose karo <span>— button dabao, usi ka page khul jayega</span></p>
<div class="grid" id="grid"></div>
</section>

<!-- PLATFORM page -->
<section class="view" id="view-platform">
<a class="back" href="#/">← Saaray Platforms</a>
<header class="phead">
<div class="ic" id="pIcon"></div>
<h1><span class="pname" id="pName">Platform</span> Downloader</h1>
<p class="sub" id="pSub"></p>
</header>

<div class="glass dl" id="download">
<div class="field">
<input id="url" type="url" inputmode="url" placeholder="Video ka link yahan paste karo…" autocomplete="off">
<button class="paste" id="pasteBtn" type="button">Paste</button>
<button class="clear" id="clearBtn" type="button" aria-label="Link clear karo">✕ Clear</button>
</div>
<button class="go" id="goBtn" type="button">⬇ Download Nikalo</button>
<div class="msg" id="msg" role="status"></div>
<div class="result" id="result"></div>
</div>
<p class="switch">Doosri app ki video hai? <a href="#/">Platform badal lo →</a></p>
</section>
</main>

<footer><b>Tech Arslan Software Solutions</b> · <a href="https://wa.me/923200199895" target="_blank" rel="noopener">WhatsApp</a> · <a href="https://techarslan.kesug.com" target="_blank" rel="noopener">techarslan.kesug.com</a></footer>

<script>
const $=id=>document.getElementById(id);
const ICONS={
 play:'<svg viewBox="0 0 24 24"><path d="M8 5.5v13l11-6.5z"/></svg>',
 note:'<svg viewBox="0 0 24 24"><path d="M12 3v10.55A4 4 0 1 0 14 17V7h4V3h-6z"/></svg>',
 cam:'<svg viewBox="0 0 24 24"><path d="M12 8.8A3.2 3.2 0 1 0 12 15.2 3.2 3.2 0 0 0 12 8.8zm0-2.3a5.5 5.5 0 1 1 0 11 5.5 5.5 0 0 1 0-11zm6.9-.9a1.3 1.3 0 1 1-2.6 0 1.3 1.3 0 0 1 2.6 0zM12 4.2c2.5 0 2.8 0 3.8.06a5.3 5.3 0 0 1 1.8.33 3.6 3.6 0 0 1 2.1 2.1c.24.55.3 1.1.33 1.8.05 1 .06 1.3.06 3.8s0 2.8-.06 3.8a5.3 5.3 0 0 1-.33 1.8 3.6 3.6 0 0 1-2.1 2.1c-.55.24-1.1.3-1.8.33-1 .05-1.3.06-3.8.06s-2.8 0-3.8-.06a5.3 5.3 0 0 1-1.8-.33 3.6 3.6 0 0 1-2.1-2.1 5.3 5.3 0 0 1-.33-1.8C4.2 14.8 4.2 14.5 4.2 12s0-2.8.06-3.8c.03-.7.09-1.25.33-1.8a3.6 3.6 0 0 1 2.1-2.1c.55-.24 1.1-.3 1.8-.33C9.2 4.2 9.5 4.2 12 4.2zM12 2.5c-2.6 0-2.9 0-3.9.06A6.9 6.9 0 0 0 5.6 3a5.2 5.2 0 0 0-3 3 6.9 6.9 0 0 0-.44 2.5C2 9.5 2 9.8 2 12.4s0 2.9.06 3.9a6.9 6.9 0 0 0 .44 2.5 5.2 5.2 0 0 0 3 3 6.9 6.9 0 0 0 2.5.44c1 .05 1.3.06 3.9.06s2.9 0 3.9-.06a6.9 6.9 0 0 0 2.5-.44 5.2 5.2 0 0 0 3-3 6.9 6.9 0 0 0 .44-2.5c.05-1 .06-1.3.06-3.9s0-2.9-.06-3.9a6.9 6.9 0 0 0-.44-2.5 5.2 5.2 0 0 0-3-3A6.9 6.9 0 0 0 15.9 2.6C14.9 2.5 14.6 2.5 12 2.5z" transform="translate(0,-.4)"/></svg>',
 f:'<svg viewBox="0 0 24 24"><path d="M13.5 21v-7h2.4l.4-3h-2.8V9.1c0-.9.3-1.5 1.6-1.5h1.3V4.9c-.3 0-1.1-.1-2-.1-2 0-3.4 1.2-3.4 3.5V11H8.5v3H11v7h2.5z"/></svg>',
 x:'<svg viewBox="0 0 24 24"><path d="M17.7 3H21l-7.3 8.3L22.2 21h-6.7l-5.2-6.3L4.3 21H1l7.8-8.9L1.8 3h6.9l4.7 5.7L17.7 3zm-1.2 16h1.9L7.1 4.9H5.1L16.5 19z"/></svg>',
 pin:'<svg viewBox="0 0 24 24"><path d="M12 2a10 10 0 0 0-3.6 19.3c-.1-.8-.2-2 0-2.9l1.2-5s-.3-.6-.3-1.5c0-1.4.8-2.4 1.8-2.4.9 0 1.3.6 1.3 1.4 0 .9-.6 2.2-.9 3.4-.2 1 .5 1.9 1.6 1.9 1.9 0 3.3-2 3.3-4.8 0-2.5-1.8-4.3-4.4-4.3a4.6 4.6 0 0 0-4.7 4.6c0 .9.3 1.9.8 2.4.1.1.1.2.1.3l-.3 1.1c0 .2-.2.2-.4.1-1.2-.6-2-2.3-2-3.8 0-3.1 2.2-5.9 6.5-5.9 3.4 0 6 2.4 6 5.7 0 3.4-2.1 6.1-5.1 6.1-1 0-1.9-.5-2.3-1.1l-.6 2.4c-.2.9-.8 2-1.2 2.6A10 10 0 1 0 12 2z"/></svg>',
 reddit:'<svg viewBox="0 0 24 24"><path d="M22 12a10 10 0 1 0-20 0 10 10 0 0 0 20 0zM12 8.2c.5 0 .9.2 1.2.5l1-2.1 2.4.5-.3 1.6a3.6 3.6 0 0 1 1 .9c.5.2 1.1.4 1.6.8a1.7 1.7 0 0 1-.9 3 4.9 4.9 0 0 1-3.6 1.7c-.5.3-1.2.5-1.9.5-.8 0-1.6-.2-2.2-.6a4.9 4.9 0 0 1-3.4-1.7 1.7 1.7 0 0 1-.8-3c.5-.4 1.1-.6 1.6-.8a3.6 3.6 0 0 1 1-.9l-.3-1.6 2.4-.5 1 2.1c.3-.3.7-.5 1.2-.5zm-3.3 5.1a1.1 1.1 0 1 0 0 2.2 1.1 1.1 0 0 0 0-2.2zm6.6 0a1.1 1.1 0 1 0 0 2.2 1.1 1.1 0 0 0 0-2.2zm-6.1 3.2c.7.6 1.7.9 2.8.9s2.1-.3 2.8-.9a.5.5 0 0 0-.7-.7c-.5.4-1.2.6-2.1.6s-1.6-.2-2.1-.6a.5.5 0 0 0-.7.7z"/></svg>',
 v:'<svg viewBox="0 0 24 24"><path d="M21.9 7.1c-.1 2-1.5 4.8-4.2 8.3-2.8 3.6-5.2 5.4-7.1 5.4-1.2 0-2.2-1.1-3-3.3L5.9 11c-.6-2.2-1.3-3.3-2-3.3-.2 0-.7.3-1.6.9L1.3 7.3c1-.9 2-1.8 3-2.7 1.4-1.2 2.4-1.8 3-1.9 1.6-.2 2.6.9 3 3.3.4 2.6.7 4.2.9 4.8.5 2.3 1.1 3.4 1.7 3.4.5 0 1.2-.8 2.2-2.3 1-1.5 1.5-2.7 1.6-3.5.1-1.3-.4-2-1.6-2-.6 0-1.1.1-1.7.4 1.1-3.7 3.3-5.5 6.5-5.4 2.4.1 3.5 1.6 3.4 4.7z" transform="scale(.92) translate(1,1)"/></svg>',
 dm:'<svg viewBox="0 0 24 24"><path d="M5 4h5.2c4 0 6.8 3.2 6.8 8s-2.8 8-6.8 8H5V4zm3.4 3v10h1.7c2.2 0 3.5-1.9 3.5-5s-1.3-5-3.5-5H8.4zM18.6 4H22v3.2h-3.4V4zm0 5H22v11h-3.4V9z" transform="scale(.9) translate(1.2,1.2)"/></svg>',
 cloud:'<svg viewBox="0 0 24 24"><path d="M7 18a4.5 4.5 0 0 1-.4-9A6 6 0 0 1 18.3 10 4 4 0 0 1 17.5 18H7zm-3.5 0H2v-6h1.5v6zm3 0H5V9h1.5v9z" transform="translate(0,-1)"/></svg>',
 ghost:'<svg viewBox="0 0 24 24"><path d="M12 2.5c3.9 0 7 3 7 6.8 0 1.6.5 2.6 1.2 3.7.6 1 .4 1.9-.6 2.2-.7.2-1.4 0-1.9.4-.4.3-.3.9-.4 1.4-.1.8-.7 1.2-1.5 1-.9-.2-1.7-.7-2.8-.7s-1.9.5-2.8.7c-.8.2-1.4-.2-1.5-1-.1-.5 0-1.1-.4-1.4-.5-.4-1.2-.2-1.9-.4-1-.3-1.2-1.2-.6-2.2.7-1.1 1.2-2.1 1.2-3.7 0-3.8 3.1-6.8 7-6.8z"/></svg>',
 twitch:'<svg viewBox="0 0 24 24"><path d="M4.3 2 2.5 6.6v14h5.6V24h3l2.4-2.4h4.4L22.5 16V2H4.3zm16.2 12.9-2.7 2.7h-5.9l-2.4 2.4v-2.4H5.7V4h14.8v10.9zM17 8h-2v5h2V8zm-5.4 0h-2v5h2V8z" transform="scale(.9) translate(1.2,.6)"/></svg>'
};
const PLATS=[
 {id:'youtube',name:'YouTube',label:'Video · Shorts',icon:'play',c:'#ff0033',c2:'#ff5c39',ph:'YouTube video ya Shorts ka link paste karo…',hosts:/youtube\.com|youtu\.be|youtube-nocookie\.com/},
 {id:'tiktok',name:'TikTok',label:'Video',icon:'note',c:'#111827',c2:'#25f4ee',ph:'TikTok video ka link paste karo…',hosts:/tiktok\.com/},
 {id:'instagram',name:'Instagram',label:'Reels · Post',icon:'cam',c:'#d62976',c2:'#fa7e1e',ph:'Instagram Reel ya post ka link paste karo…',hosts:/instagram\.com/},
 {id:'facebook',name:'Facebook',label:'Video · Reels',icon:'f',c:'#1877f2',c2:'#42a5f5',ph:'Facebook video ya Reel ka link paste karo…',hosts:/facebook\.com|fb\.watch|fb\.com/},
 {id:'twitter',name:'X / Twitter',label:'Video',icon:'x',c:'#000000',c2:'#536471',ph:'X (Twitter) post ka link paste karo…',hosts:/twitter\.com|x\.com|t\.co/},
 {id:'pinterest',name:'Pinterest',label:'Pin Video',icon:'pin',c:'#e60023',c2:'#ff5c5c',ph:'Pinterest Pin ka link paste karo…',hosts:/pinterest\.|pin\.it/},
 {id:'reddit',name:'Reddit',label:'Video',icon:'reddit',c:'#ff4500',c2:'#ff8717',ph:'Reddit post ka link paste karo…',hosts:/reddit\.com|redd\.it/},
 {id:'vimeo',name:'Vimeo',label:'Video',icon:'v',c:'#17b3e8',c2:'#1ab7ea',ph:'Vimeo video ka link paste karo…',hosts:/vimeo\.com/},
 {id:'dailymotion',name:'Dailymotion',label:'Video',icon:'dm',c:'#0a0a0a',c2:'#3d3d3d',ph:'Dailymotion video ka link paste karo…',hosts:/dailymotion\.com|dai\.ly/},
 {id:'soundcloud',name:'SoundCloud',label:'Audio',icon:'cloud',c:'#ff5500',c2:'#ff8800',ph:'SoundCloud track ka link paste karo…',hosts:/soundcloud\.com/},
 {id:'snapchat',name:'Snapchat',label:'Spotlight · Story',icon:'ghost',c:'#e6c200',c2:'#fffc00',fg:'#111111',ph:'Snapchat Spotlight ka link paste karo…',hosts:/snapchat\.com/},
 {id:'twitch',name:'Twitch',label:'Clip · VOD',icon:'twitch',c:'#9146ff',c2:'#b07dff',ph:'Twitch clip ya VOD ka link paste karo…',hosts:/twitch\.tv/}
];
const byId={};PLATS.forEach(p=>byId[p.id]=p);
const state={};let cur=null;
function iconBg(p){return 'background:linear-gradient(145deg,'+p.c2+','+p.c+')';}
PLATS.forEach(p=>{
  const a=document.createElement('a');
  a.className='tile';a.href='#/'+p.id;a.style.setProperty('--c',p.c);
  a.innerHTML='<span class="ic" style="'+iconBg(p)+(p.fg?';color:'+p.fg:'')+'">'+ICONS[p.icon]+'</span><b>'+p.name+'</b><small>'+p.label+'</small>';
  $('grid').appendChild(a);
});
function msg(t,cls,el){const m=el||$('msg');m.textContent=t;m.className='msg'+(cls?' '+cls:'');m.style.display=cls?'block':'none';}
function saveState(){if(cur)state[cur]={url:$('url').value,msg:$('msg').textContent,cls:$('msg').className.replace(/^msg\s*/,''),res:$('result').innerHTML,resOn:$('result').style.display};}
function route(){
  saveState();
  const id=(location.hash.replace(/^#\/?/,'')||'').toLowerCase();
  const p=byId[id];
  if(!p){
    cur=null;
    $('view-home').classList.add('on');$('view-platform').classList.remove('on');
    document.title='Tech Arslan — Social Downloader';
  }else{
    cur=p.id;
    document.documentElement.style.setProperty('--pc',p.c);
    document.documentElement.style.setProperty('--pc2',p.c2);
    $('pIcon').innerHTML=ICONS[p.icon];$('pIcon').style.cssText=iconBg(p)+(p.fg?';color:'+p.fg:'');
    $('pName').textContent=p.name;
    $('pSub').textContent=p.name+' ki public '+(p.id==='soundcloud'?'audio':'video')+' ka link paste karo, download ho jayegi.';
    $('url').placeholder='🔗 '+p.ph;
    const s=state[p.id];
    $('url').value=s?s.url:'';
    $('result').innerHTML=s?s.res:'';$('result').style.display=s?s.resOn:'none';
    if(s&&s.cls)msg(s.msg,s.cls);else msg('','');
    $('view-home').classList.remove('on');$('view-platform').classList.add('on');
    document.title=p.name+' Downloader — Tech Arslan';
  }
  window.scrollTo(0,0);
}
window.addEventListener('hashchange',route);
route();
$('pasteBtn').onclick=async()=>{
  try{
    const t=await navigator.clipboard.readText();
    if(t&&t.trim()){$('url').value=t.trim();msg('Link paste ho gaya — ab Download Nikalo dabao.','info');}
    else msg('Clipboard khaali hai. Pehle video ka link copy karo, phir Paste dabao.','err');
  }catch(e){
    $('url').focus();
    msg('Paste button is browser mein kaam nahi kar raha. Box par long-press karke khud Paste kar do.','err');
  }
};
function esc(s){return String(s||'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
function detectName(url){
  let host='';try{host=new URL(url).hostname.toLowerCase();}catch(e){return null;}
  for(const p of PLATS)if(p.hosts.test(host))return p;
  return null;
}
async function extract(U){
  U=U||{input:$('url'),btn:$('goBtn'),msgEl:$('msg'),resEl:$('result'),universal:false};
  const url=U.input.value.trim();
  if(!url){msg('Pehle video ka link paste karo.','err',U.msgEl);U.input.focus();return;}
  if(!/^https?:\/\//i.test(url)){msg('Ye sahi link nahi lag raha. Link https:// se shuru hona chahiye.','err',U.msgEl);return;}
  const p=U.universal?null:byId[cur],det=detectName(url);
  let warn='';
  if(U.universal&&det)warn='Platform pehchan liya: '+det.name+'. ';
  else if(U.universal&&!det)warn='Platform pehchana nahi gaya — phir bhi try kar raha hoon. ';
  else if(p&&det&&det.id!==p.id)warn='Ye link '+det.name+' ka lag raha hai, '+p.name+' ka nahi — phir bhi try kar raha hoon. ';
  else if(p&&!det)warn='Ye link '+p.name+' ka nahi lag raha — phir bhi try kar raha hoon. ';
  const btn=U.btn;btn.disabled=true;btn.innerHTML='<span class="spin"></span>Sources try ho rahe hain…';
  if(warn)msg('ℹ️ '+warn,'info',U.msgEl);else msg('','',U.msgEl);
  U.resEl.style.display='none';
  try{
    const r=await fetch('/api/extract',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({url})});
    let d=null;try{d=await r.json();}catch(e){}
    if(!d)throw new Error('bad');
    if(!d.ok){msg('❌ '+warn+(d.error||'Video nahi mili. Link check karke dobara try karo.'),'err',U.msgEl);return;}
    const res=U.resEl;res.style.display='block';
    if(d.playlist){
      PL[U.resEl.id]={entries:d.entries||[],mode:'video',running:false,cancel:false,U:U};
      let ph='<div class="reshead">'+(d.thumbnail?'<img src="'+esc(d.thumbnail)+'" alt="">':'')+
        '<div><b>📃 '+esc(d.title||'Playlist')+'</b><span>'+esc(d.note||'')+'</span></div></div>';
      ph+='<div class="plbar" data-plbar>'+
        '<div class="lbl">1 · Kya download karna hai?</div>'+
        '<div class="seg"><button type="button" data-pl="mode" data-mode="video" class="on">🎬 Video</button>'+
        '<button type="button" data-pl="mode" data-mode="audio">🎵 Audio (Song)</button></div>'+
        '<div class="lbl">2 · Quality</div>'+
        '<select data-pl="quality">'+
        '<option value="best">Best quality (awaz ke saath)</option>'+
        '<option value="720">720p tak</option>'+
        '<option value="480">480p tak (kam data)</option>'+
        '<option value="small">Sab se chhoti file</option></select>'+
        '<div class="lbl">3 · Videos select karo</div>'+
        '<div class="plrow"><button type="button" data-pl="all">☑ Sab Select Karo</button>'+
        '<button type="button" data-pl="none">✕ Selection Clear</button></div>'+
        '<div class="selcount" data-pl="count">0 videos select hain</div>'+
        '<button type="button" class="batchgo" data-pl="go">⬇ Select Ki Hui Download Karo</button>'+
        '<button type="button" class="batchstop" data-pl="stop">⏹ Roko (Stop)</button>'+
        '<div class="plprog" data-pl="prog"><div class="bar"><div class="fill" data-pl="fill"></div></div>'+
        '<div class="ptxt" data-pl="ptxt"></div></div>'+
        '<p class="plhint">ℹ️ Ek saath kai downloads par browser permission maang sakta hai — '+
        '"Allow / Ijazat do" daba dena, phir saari ek ek karke khud download ho jayengi.</p></div>';
      (d.entries||[]).forEach((e,i)=>{
        const dur=e.duration?Math.floor(e.duration/60)+':'+String(Math.floor(e.duration%60)).padStart(2,'0'):'';
        ph+='<div class="plitem" data-plitem="'+i+'">'+
          '<input type="checkbox" class="plcheck" data-pl="check" data-i="'+i+'" aria-label="Select karo">'+
          (e.thumbnail?'<img src="'+esc(e.thumbnail)+'" alt="">':'')+
          '<span style="flex:1;min-width:0">'+(i+1)+'. '+esc(e.title)+'<small>'+esc(e.uploader||'')+(dur?' · '+dur:'')+'</small></span>'+
          '<button type="button" class="plopts" data-pl="opts" data-i="'+i+'">Options</button></div>';
      });
      res.innerHTML=ph;
      plCount(U.resEl);
      msg('✅ Playlist mil gayi! Videos select karo, phir ek dafa Download dabao — saari ek ek karke download ho jayengi.','info',U.msgEl);
      res.scrollIntoView({behavior:'smooth',block:'nearest'});
      return;
    }
    let h='<div class="reshead">'+(d.thumbnail?'<img src="'+esc(d.thumbnail)+'" alt="">':'')+
      '<div><b>'+esc(d.title||'Video mil gayi')+'</b><span>'+esc(d.platform||'')+(d.uploader?' · '+esc(d.uploader):'')+' — quality choose karo:</span></div></div>';
    if(d.playlist_note)h+='<div class="msg info" style="display:block;margin:0 0 6px">📃 '+esc(d.playlist_note)+'</div>';
    (d.formats||[]).forEach(f=>{
      const name=((d.title||'video').replace(/[^\w\- ]+/g,'').trim().slice(0,60)||'video')+(f.kind==='thumbnail'?'-thumbnail':'')+'.'+(f.ext||'mp4');
      const badge=f.kind==='thumbnail'?'🖼 Thumbnail':(f.kind==='image'?'🖼 Photo':(f.kind==='audio'?'🎵 Audio':'🎬 Video'));
      const prev=(f.kind==='image'||f.kind==='thumbnail')?'<img src="'+esc(f.url)+'" alt="" style="width:54px;height:54px;object-fit:cover;border-radius:10px;flex:none">':'<span class="dlic">⬇</span>';
      h+='<a class="fmt" href="/api/download?url='+encodeURIComponent(f.url)+'&name='+encodeURIComponent(name)+'">'+prev+'<span>'+esc(badge)+' — '+esc(f.label||'Download')+'</span><small>'+esc(f.size_label||'')+'</small></a>';
    });
    res.innerHTML=h;
    msg('✅ '+warn+'Mil gaya! Neeche se video, photo ya audio select karke download karo.','info',U.msgEl);
    res.scrollIntoView({behavior:'smooth',block:'nearest'});
  }catch(e){
    if(location.protocol==='file:')msg('ℹ️ '+warn+'Ye trial version hai — design check karne ke liye. Asal download deploy ke baad chalega.','info',U.msgEl);
    else msg('❌ Server se rabta nahi ho raha. Internet check karke dobara try karo.','err',U.msgEl);
  }finally{
    btn.disabled=false;btn.textContent='⬇ Download Nikalo';
    if(!U.universal)saveState();
  }
}

/* ---------- Playlist batch download (select karke ek saath) ---------- */
const PL={};
function plCtx(el){const r=el.closest('.result');return r?{res:r,st:PL[r.id]}:null;}
function plSelected(res){return [...res.querySelectorAll('[data-pl="check"]:checked')].map(c=>+c.dataset.i);}
function plCount(res){
  const n=plSelected(res).length,el=res.querySelector('[data-pl="count"]');
  if(el)el.textContent=n+' video'+(n===1?'':'s')+' select hain';
  const go=res.querySelector('[data-pl="go"]');
  if(go&&!(PL[res.id]&&PL[res.id].running))
    go.textContent=n?'⬇ '+n+' Video'+(n===1?'':'s')+' Download Karo':'⬇ Select Ki Hui Download Karo';
}
function pickFormat(formats,mode,quality){
  const fs=(formats||[]).filter(f=>f.url&&f.kind!=='thumbnail'&&f.kind!=='image');
  if(mode==='audio'){
    const au=fs.filter(f=>f.kind==='audio'||(f.has_audio&&!f.has_video));
    if(!au.length)return null;
    au.sort((a,b)=>((b.abr||b.tbr||0)-(a.abr||a.tbr||0)));
    return quality==='small'?au[au.length-1]:au[0];
  }
  const vids=fs.filter(f=>f.has_video);
  if(!vids.length)return null;
  const h=f=>f.height||0, byH=(a,b)=>h(b)-h(a);
  if(quality==='small'){
    const withA=vids.filter(f=>f.has_audio).sort((a,b)=>h(a)-h(b));
    return withA[0]||[...vids].sort((a,b)=>h(a)-h(b))[0];
  }
  if(quality==='720'||quality==='480'){
    const cap=+quality;
    const under=vids.filter(f=>h(f)<=cap);
    const withA=under.filter(f=>f.has_audio).sort(byH);
    if(withA.length)return withA[0];
    if(under.length)return under.sort(byH)[0];
    return [...vids].sort((a,b)=>h(a)-h(b))[0];
  }
  const withA=vids.filter(f=>f.has_audio).sort(byH);
  return withA[0]||[...vids].sort(byH)[0];
}
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
async function runBatch(res){
  const st=PL[res.id];if(!st||st.running)return;
  const U=st.U,idx=plSelected(res);
  if(!idx.length){msg('Pehle kam se kam ek video select karo (checkbox par tick lagao).','err',U.msgEl);return;}
  if(location.protocol==='file:'){
    msg('ℹ️ Ye trial version hai — design check karne ke liye. Asal batch download deploy ke baad chalega.','info',U.msgEl);return;
  }
  const quality=res.querySelector('[data-pl="quality"]').value;
  const go=res.querySelector('[data-pl="go"]'),stop=res.querySelector('[data-pl="stop"]');
  const prog=res.querySelector('[data-pl="prog"]'),fill=res.querySelector('[data-pl="fill"]'),ptxt=res.querySelector('[data-pl="ptxt"]');
  st.running=true;st.cancel=false;
  go.disabled=true;go.textContent='⏳ Download ho raha hai…';stop.style.display='block';prog.style.display='block';
  msg('⬇ '+idx.length+' '+(st.mode==='audio'?'audio files':'videos')+' ek ek karke download ho rahi hain. Browser permission maange to Allow daba dena.','info',U.msgEl);
  let done=0,failed=0;
  for(let k=0;k<idx.length;k++){
    if(st.cancel)break;
    const e=st.entries[idx[k]];
    ptxt.textContent=done+'/'+idx.length+' ho gayi — ab: '+(e.title||'Video');
    fill.style.width=Math.round(done/idx.length*100)+'%';
    try{
      const r=await fetch('/api/extract',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({url:e.url})});
      const d=await r.json();
      if(!d||!d.ok||d.playlist)throw new Error('extract fail');
      const f=pickFormat(d.formats,st.mode,quality);
      if(!f)throw new Error('format nahi mila');
      const name=(((d.title||e.title||'video').replace(/[^\w\- ]+/g,'').trim().slice(0,60))||'video')+'.'+(f.ext||'mp4');
      const a=document.createElement('a');
      a.href='/api/download?url='+encodeURIComponent(f.url)+'&name='+encodeURIComponent(name);
      document.body.appendChild(a);a.click();a.remove();
      done++;
    }catch(err){failed++;}
    ptxt.textContent=done+'/'+idx.length+' ho gayi'+(failed?' · '+failed+' fail':'');
    fill.style.width=Math.round((k+1)/idx.length*100)+'%';
    if(k<idx.length-1&&!st.cancel)await sleep(1400);
  }
  st.running=false;go.disabled=false;stop.style.display='none';
  plCount(res);
  if(st.cancel)msg('⏹ Rok diya. '+done+' download shuru ho gayi theen'+(failed?', '+failed+' fail hui':'')+'.','info',U.msgEl);
  else if(failed)msg('✅ '+done+' download shuru ho gayi, '+failed+' fail ho gayi (private ya source masla). Fail wali ko alag se Options se try karo.','info',U.msgEl);
  else msg('✅ Saari '+done+' '+(st.mode==='audio'?'audio files':'videos')+' download shuru ho gayi hain! Browser ke downloads mein check karo.','info',U.msgEl);
}
document.addEventListener('click',ev=>{
  const t=ev.target.closest('[data-pl]');if(!t)return;
  const ctx=plCtx(t);if(!ctx||!ctx.st)return;
  const{res,st}=ctx,act=t.dataset.pl;
  if(act==='mode'){
    st.mode=t.dataset.mode;
    res.querySelectorAll('[data-pl="mode"]').forEach(b=>b.classList.toggle('on',b===t));
    const q=res.querySelector('[data-pl="quality"]');
    q.innerHTML=st.mode==='audio'
      ?'<option value="best">Best audio quality</option><option value="small">Sab se chhoti audio file</option>'
      :'<option value="best">Best quality (awaz ke saath)</option><option value="720">720p tak</option><option value="480">480p tak (kam data)</option><option value="small">Sab se chhoti file</option>';
  }
  else if(act==='all'||act==='none'){
    res.querySelectorAll('[data-pl="check"]').forEach(c=>{
      c.checked=(act==='all');
      c.closest('.plitem').classList.toggle('sel',c.checked);
    });
    plCount(res);
  }
  else if(act==='opts'){
    const e=st.entries[+t.dataset.i];if(!e)return;
    st.U.input.value=e.url;
    if(st.U.universal&&typeof showDetected==='function')showDetected();
    extract(st.U);
  }
  else if(act==='go')runBatch(res);
  else if(act==='stop'){st.cancel=true;t.textContent='⏳ Rok raha hai…';}
});
document.addEventListener('change',ev=>{
  const t=ev.target.closest('[data-pl="check"]');if(!t)return;
  const ctx=plCtx(t);if(!ctx)return;
  t.closest('.plitem').classList.toggle('sel',t.checked);
  plCount(ctx.res);
});
document.addEventListener('click',ev=>{
  const item=ev.target.closest('.plitem[data-plitem]');
  if(!item||ev.target.closest('[data-pl]'))return;
  const c=item.querySelector('[data-pl="check"]');
  if(c){c.checked=!c.checked;c.dispatchEvent(new Event('change',{bubbles:true}));}
});
$('goBtn').onclick=()=>extract();
$('url').addEventListener('keydown',e=>{if(e.key==='Enter')extract();});
const UNI={input:$('uUrl'),btn:$('uGoBtn'),msgEl:$('uMsg'),resEl:$('uResult'),universal:true};
function showDetected(){
  const v=$('uUrl').value.trim(),d=detectName(v),el=$('uDetected');
  if(v&&d){el.textContent='✅ Platform pehchan liya: '+d.name;el.style.display='block';}
  else if(v&&/^https?:\/\//i.test(v)){el.textContent='🔍 Platform pehchana nahi gaya — phir bhi try karenge';el.style.display='block';}
  else el.style.display='none';
}
$('uUrl').addEventListener('input',showDetected);
$('uGoBtn').onclick=()=>extract(UNI);
$('uUrl').addEventListener('keydown',e=>{if(e.key==='Enter')extract(UNI);});
$('uPasteBtn').onclick=async()=>{
  try{
    const t=await navigator.clipboard.readText();
    if(t&&t.trim()){$('uUrl').value=t.trim();showDetected();msg('Link paste ho gaya — ab Download Nikalo dabao.','info',$('uMsg'));}
    else msg('Clipboard khaali hai. Pehle video ka link copy karo, phir Paste dabao.','err',$('uMsg'));
  }catch(e){
    $('uUrl').focus();
    msg('Paste button is browser mein kaam nahi kar raha. Box par long-press karke khud Paste kar do.','err',$('uMsg'));
  }
};
$('clearBtn').onclick=()=>{
  $('url').value='';
  $('result').innerHTML='';$('result').style.display='none';
  msg('','');
  if(cur)delete state[cur];
  $('url').focus();
};
$('uClearBtn').onclick=()=>{
  $('uUrl').value='';
  $('uDetected').textContent='';$('uDetected').style.display='none';
  $('uResult').innerHTML='';$('uResult').style.display='none';
  msg('','',$('uMsg'));
  $('uUrl').focus();
};
</script>
</body></html>
"""
