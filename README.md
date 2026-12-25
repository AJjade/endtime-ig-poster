# YouTube → Instagram Reels Auto-Publisher (Free)

Automatically downloads videos from your YouTube channel, formats them for Instagram Reels (`ffmpeg`), and publishes them on a schedule (~17/day = ~500/month) using Meta's official **Instagram Graph API** (`rupload.facebook.com`).

## 1. One-Time Meta Setup (Free)
1. Switch your Instagram account to **Professional** (Creator or Business) in the Instagram app.
2. Link that Instagram account to a **Facebook Page**.
3. Go to [Meta for Developers](https://developers.facebook.com/), create an app, and add **Instagram** / **Facebook Login for Business**.
4. In **Graph API Explorer**, generate a **Long-Lived Access Token** with permissions:
   * `instagram_basic`
   * `instagram_content_publish`
   * `pages_show_list`
   * `pages_read_engagement`
5. Find your `IG_USER_ID` by querying `GET /me/accounts?fields=instagram_business_account` in Graph API Explorer.

## 2. Configure `.env`
Copy `.env.example` to `.env` and fill in:
* `YOUTUBE_URL` (e.g. `https://www.youtube.com/@YourChannel/shorts`)
* `IG_USER_ID`
* `META_ACCESS_TOKEN`

## 3. Test Safely First
```powershell
# Sync your YouTube video list (no downloads yet)
d:\Meta\.venv\Scripts\python.exe d:\Meta\ig_poster.py --sync-only

# Download + convert 1 video without posting
d:\Meta\.venv\Scripts\python.exe d:\Meta\ig_poster.py --dry-run

# Check queue & daily limit status
d:\Meta\.venv\Scripts\python.exe d:\Meta\ig_poster.py --status
```

## 4. Enable Automatic Posting
Once `--dry-run` works and `.env` has your Meta credentials, register the Windows Task Scheduler job (runs every 80 minutes, up to `DAILY_LIMIT=17` per 24 hours):
```powershell
powershell -ExecutionPolicy Bypass -File d:\Meta\setup_scheduler.ps1
```
