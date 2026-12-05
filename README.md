# IGSERVE

Self-hosted Instagram saver. A small Python server downloads posts, reels and stories
with yt-dlp and keeps them in a library you open from any browser or the Android app.

## Run the server

```
pip install flask yt-dlp
pkg install ffmpeg            # Termux. On Debian/Ubuntu: apt install ffmpeg
cd server
IG_PORT=8090 python igserver.py
```

| Variable | What it does |
| --- | --- |
| `IG_PORT` | Port (default 8080) |
| `IG_DATA` | Where files are stored (default `./ig_data`) |
| `IG_COOKIES` | Path to a `cookies.txt` from your browser. Needed for stories and private posts |
| `IG_PASSWORD` | Require a password for everything |
| `IG_PARALLEL` | Downloads at the same time (default 2) |

## Android app

Download the latest build:
https://github.com/nicolous260/Ig/releases/download/latest/igserve.apk

Open it, enter your server address (`http://127.0.0.1:8090` if the server runs in Termux on
the same phone), and connect.

- **Share to save:** in Instagram tap Share, pick IGSERVE, and the post downloads.
- **Copied link prompt:** copy an Instagram link, open IGSERVE, tap Save.
- **Save to phone:** photos, videos and audio go to your gallery under `IGSERVE`.

## Features

- Video or Audio MP3 mode
- Skips posts you already saved
- Carousels with swipe, captions you can copy
- Favorites, filters, search, sorting
- Select several items to delete or save
- Retry for failed downloads
