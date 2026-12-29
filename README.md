# Tech Arslan — Social Downloader

Kisi bhi social media app ki **public** video/audio download karne ki website.
YouTube, TikTok, Instagram, Facebook, X/Twitter, Pinterest, Reddit, Vimeo,
Dailymotion, SoundCloud, Snapchat — link paste karo, quality choose karo, download.

## Fallback system (asli feature)

Har platform ke peeche 3–4 sources hain. Ek source fail ho to website
**khud** agla source try karti hai, user ko kuch nahi karna parta:

| Platform | Source 1 | Source 2 | Source 3 | Source 4 |
|---|---|---|---|---|
| YouTube / Facebook / Vimeo / Dailymotion / TikTok | yt-dlp | Cobalt API | gallery-dl | Direct page (og:video) |
| Instagram / Pinterest | gallery-dl | yt-dlp | Cobalt API | Direct page |
| X / Twitter, Reddit | yt-dlp | gallery-dl | Cobalt API | Direct page |
| Snapchat, SoundCloud | yt-dlp | Direct page | — | — |

- **yt-dlp** — main extractor library (1000+ sites)
- **gallery-dl** — photo/social platforms ke liye
- **Cobalt API** — public cobalt instance (agar reachable ho)
- **Direct page** — page ke og:video / twitter:player:stream link se

## GitHub par upload (nayi repo)

1. GitHub par **New repository** banao, naam maslan `social-downloader`
2. Is folder ki saari files upload karo (`app.py`, `requirements.txt`,
   `vercel.json`, `README.md`, `.gitignore`) — `.venv` upload **nahi** karna
3. Commit kar do

## Vercel par live karna (free)

1. [vercel.com](https://vercel.com) par login karo → **Add New → Project**
2. Apni nayi GitHub repo `social-downloader` import karo
3. Koi setting change nahi karni — **Deploy** dabao
4. 1–2 minute mein website live, link mil jayega

Ya bina GitHub ke: is project ki zip Vercel par drag-drop bhi kar sakte ho,
lekin GitHub wala tareeqa behtar hai (update asaan hota hai).

## Apne computer par chalana

```bash
pip install -r requirements.txt
python app.py
# browser mein http://localhost:5000 kholo
```

## Limits (saaf baat)

- Sirf **public** content. Private, login wali, paid ya DRM videos nahi hongi.
- YouTube ki high quality (720p+) aksar **bina awaz** wali file hoti hai —
  awaz wali quality list mein alag se mark hoti hai, wahi choose karo.
  (Vercel par ffmpeg nahi hota, is liye video+audio merge nahi ho sakta.)
- Bari files Vercel free plan par slow/fail ho sakti hain (60 second limit).
- Kuch platforms server IP ko block kar dete hain — isiliye fallback chain hai,
  lekin kabhi kabhi saare sources fail bhi ho sakte hain.
- Download ki hui video ka istemal apni zimmedari par — copyright ka khayal rakho.

## Files

- `app.py` — poori website (Flask backend + frontend, ek hi file)
- `requirements.txt` — Python libraries
- `vercel.json` — Vercel deploy setting
- `/healthz` — health check endpoint
