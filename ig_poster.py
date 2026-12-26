"""Automated YouTube-to-Instagram Reels publisher using yt-dlp, ffmpeg, and Meta Graph API."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
WORK_DIR = BASE_DIR / "downloads"
STATE_FILE = BASE_DIR / "state.json"


@dataclass
class Config:
    youtube_url: str
    ig_user_id: str
    access_token: str
    api_version: str
    daily_limit: int
    posts_per_run: int
    video_mode: str
    max_duration_seconds: int
    caption_template: str
    delete_after_publish: bool


def load_config() -> Config:
    load_dotenv(BASE_DIR / ".env")
    return Config(
        youtube_url=os.getenv("YOUTUBE_URL", "").strip(),
        ig_user_id=os.getenv("IG_USER_ID", "").strip(),
        access_token=os.getenv("META_ACCESS_TOKEN", "").strip(),
        api_version=os.getenv("META_API_VERSION", "v27.0").strip() or "v27.0",
        daily_limit=max(1, int(os.getenv("DAILY_LIMIT", "17"))),
        posts_per_run=max(1, int(os.getenv("POSTS_PER_RUN", "1"))),
        video_mode=os.getenv("VIDEO_MODE", "auto").strip().lower(),
        max_duration_seconds=max(3, int(os.getenv("MAX_DURATION_SECONDS", "900"))),
        caption_template=os.getenv("CAPTION_TEMPLATE", "{title}").replace("\\n", "\n"),
        delete_after_publish=os.getenv("DELETE_AFTER_PUBLISH", "true").strip().lower() == "true",
    )


def find_ffmpeg() -> str:
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError as exc:
        raise RuntimeError(
            "ffmpeg not found in PATH and imageio-ffmpeg is not installed."
        ) from exc


def find_ffprobe(ffmpeg_path: str) -> str | None:
    system_ffprobe = shutil.which("ffprobe")
    if system_ffprobe:
        return system_ffprobe
    candidate = Path(ffmpeg_path).with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
    return str(candidate) if candidate.exists() else None


def load_state() -> dict[str, Any]:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"queue": [], "posted": {}, "failed": {}, "skipped": {}}


def save_state(state: dict[str, Any]) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


IST = timezone(timedelta(hours=5, minutes=30))


def posts_today_ist(state: dict[str, Any]) -> int:
    today = datetime.now(IST).date()
    count = 0
    for entry in state["posted"].values():
        ts = datetime.fromisoformat(entry["published_at"]).astimezone(IST)
        if ts.date() == today:
            count += 1
    return count


def _fetch_playlist_entries(url: str, limit: int) -> list[dict[str, Any]]:
    cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--flat-playlist",
        "--dump-single-json",
        "--playlist-end",
        str(limit),
        url,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    data = json.loads(result.stdout)
    raw_entries = data.get("entries") or ([data] if data.get("id") else [])

    videos: list[dict[str, Any]] = []
    for entry in raw_entries:
        if entry.get("_type") == "playlist" or entry.get("ie_key") == "YoutubeTab":
            sub_url = entry.get("url")
            if sub_url and len(videos) < limit:
                videos.extend(_fetch_playlist_entries(sub_url, limit - len(videos)))
            continue
        videos.append(entry)
    return videos[:limit]


def sync_youtube_queue(
    youtube_url: str,
    state: dict[str, Any],
    limit: int = 500,
    prepend_new: bool = False,
) -> int:
    """Fetch video metadata from YouTube channel/playlist URL(s) without downloading videos."""
    if not youtube_url:
        raise ValueError("YOUTUBE_URL is not set in .env")

    urls = [u.strip() for u in youtube_url.split(",") if u.strip()]
    entries: list[dict[str, Any]] = []
    for u in urls:
        if len(entries) >= limit:
            break
        entries.extend(_fetch_playlist_entries(u, limit - len(entries)))

    known_ids = {item["id"] for item in state["queue"]}
    known_ids.update(state["posted"].keys())
    known_ids.update(state["skipped"].keys())

    new_items: list[dict[str, Any]] = []
    for entry in entries:
        vid = entry.get("id")
        if not vid or vid in known_ids:
            continue
        url = entry.get("url") or f"https://www.youtube.com/watch?v={vid}"
        if not url.startswith("http"):
            url = f"https://www.youtube.com/watch?v={vid}"
        new_items.append(
            {
                "id": vid,
                "title": entry.get("title") or vid,
                "url": url,
                "duration": entry.get("duration"),
            }
        )
        known_ids.add(vid)

    if new_items:
        if prepend_new:
            state["queue"] = new_items + state["queue"]
        else:
            state["queue"].extend(new_items)
        save_state(state)
    return len(new_items)


def probe_video_dimensions(ffmpeg_path: str, video_path: Path) -> tuple[int, int, float]:
    """Return (width, height, duration_seconds) using ffprobe or ffmpeg."""
    ffprobe_path = find_ffprobe(ffmpeg_path)
    if ffprobe_path:
        cmd = [
            ffprobe_path,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height:format=duration",
            "-of",
            "json",
            str(video_path),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        info = json.loads(res.stdout)
        stream = info["streams"][0]
        duration = float(info.get("format", {}).get("duration") or 0)
        return int(stream["width"]), int(stream["height"]), duration

    # Fallback: parse ffmpeg -i stderr
    res = subprocess.run([ffmpeg_path, "-i", str(video_path)], capture_output=True, text=True)
    width, height, duration = 1080, 1920, 0.0
    for line in res.stderr.splitlines():
        if "Duration:" in line:
            part = line.split("Duration:")[1].split(",")[0].strip()
            h, m, s = part.split(":")
            duration = int(h) * 3600 + int(m) * 60 + float(s)
        if "Video:" in line:
            for token in line.replace(",", " ").split():
                if "x" in token and token.replace("x", "").isdigit():
                    w_str, h_str = token.split("x", 1)
                    width, height = int(w_str), int(h_str)
                    break
    return width, height, duration


def download_and_prepare_video(item: dict[str, Any], cfg: Config) -> Path:
    """Download a single YouTube video and transcode to Instagram Reels MP4 specs."""
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    vid = item["id"]
    raw_template = WORK_DIR / f"{vid}.raw.%(ext)s"
    final_path = WORK_DIR / f"{vid}.reel.mp4"

    if final_path.exists():
        return final_path

    cookies_path = WORK_DIR / "cookies.txt"
    cookies_env = os.getenv("YOUTUBE_COOKIES", "").strip()
    if cookies_env:
        cookies_path.write_text(cookies_env, encoding="utf-8")

    ffmpeg_path = find_ffmpeg()
    dl_cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--ffmpeg-location",
        ffmpeg_path,
        "--retries",
        "5",
        "--fragment-retries",
        "5",
        "--retry-sleep",
        "3",
        "--remote-components",
        "ejs:github",
        *(["--cookies", str(cookies_path)] if cookies_path.exists() else []),
        "-f",
        "bv*[height<=1920][ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b",
        "--merge-output-format",
        "mp4",
        "-o",
        str(raw_template),
        item["url"],
    ]
    subprocess.run(dl_cmd, check=True)

    raw_files = list(WORK_DIR.glob(f"{vid}.raw.*"))
    if not raw_files:
        raise FileNotFoundError(f"Downloaded file not found for {vid}")
    raw_path = raw_files[0]

    width, height, duration = probe_video_dimensions(ffmpeg_path, raw_path)

    if duration < 3:
        raw_path.unlink(missing_ok=True)
        raise ValueError(f"Video {vid} is shorter than 3 seconds ({duration:.1f}s)")

    vf_filter = None
    if cfg.video_mode == "auto" and width > height:
        # Pad 16:9 landscape onto 1080x1920 blurred background
        vf_filter = (
            "split[original][copy];"
            "[copy]scale=1080:1920:force_original_aspect_ratio=increase,"
            "crop=1080:1920,boxblur=20:5[blurred];"
            "[original]scale=1080:-2[fg];"
            "[blurred][fg]overlay=(W-w)/2:(H-h)/2"
        )
    elif cfg.video_mode == "crop" and width > height:
        vf_filter = "scale=-2:1920,crop=1080:1920"

    ff_cmd = [ffmpeg_path, "-y", "-i", str(raw_path)]
    if duration > cfg.max_duration_seconds:
        ff_cmd.extend(["-t", str(cfg.max_duration_seconds)])
    if vf_filter:
        ff_cmd.extend(["-vf", vf_filter])
    ff_cmd.extend(
        [
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-profile:v",
            "high",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-shortest",
            "-movflags",
            "+faststart",
            str(final_path),
        ]
    )
    subprocess.run(ff_cmd, check=True)
    raw_path.unlink(missing_ok=True)
    return final_path


def get_publishing_quota(cfg: Config) -> tuple[int, int]:
    """Return (quota_usage, quota_total) from Instagram Graph API."""
    url = f"https://graph.facebook.com/{cfg.api_version}/{cfg.ig_user_id}/content_publishing_limit"
    resp = requests.get(
        url,
        params={"fields": "quota_usage,quota_total", "access_token": cfg.access_token},
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json().get("data", [{}])[0]
    return int(data.get("quota_usage", 0)), int(data.get("quota_total", 50))


def upload_to_github_release(video_path: Path, repo: str, gh_token: str) -> tuple[str, int]:
    """Upload MP4 to a temporary GitHub Release asset and return (download_url, asset_id)."""
    headers = {
        "Authorization": f"Bearer {gh_token}",
        "Accept": "application/vnd.github+json",
    }
    tag = "temp-media"
    rel_resp = requests.get(
        f"https://api.github.com/repos/{repo}/releases/tags/{tag}",
        headers=headers,
        timeout=30,
    )
    if rel_resp.status_code == 404:
        rel_resp = requests.post(
            f"https://api.github.com/repos/{repo}/releases",
            headers=headers,
            json={"tag_name": tag, "name": "Temporary Media Host", "prerelease": True},
            timeout=30,
        )
    rel_resp.raise_for_status()
    release_data = rel_resp.json()
    release_id = release_data["id"]

    # Remove any leftover asset with the same filename
    for existing in release_data.get("assets", []):
        if existing.get("name") == video_path.name:
            delete_github_release_asset(existing["id"], repo, gh_token)

    upload_url = f"https://uploads.github.com/repos/{repo}/releases/{release_id}/assets"
    with video_path.open("rb") as fh:
        up_resp = requests.post(
            upload_url,
            headers={**headers, "Content-Type": "video/mp4"},
            params={"name": video_path.name},
            data=fh,
            timeout=300,
        )
    up_resp.raise_for_status()
    asset = up_resp.json()
    return asset["browser_download_url"], asset["id"]


def delete_github_release_asset(asset_id: int, repo: str, gh_token: str) -> None:
    headers = {
        "Authorization": f"Bearer {gh_token}",
        "Accept": "application/vnd.github+json",
    }
    requests.delete(
        f"https://api.github.com/repos/{repo}/releases/assets/{asset_id}",
        headers=headers,
        timeout=30,
    )


def _poll_and_publish(container_id: str, cfg: Config) -> str:
    graph_base = f"https://graph.facebook.com/{cfg.api_version}"
    for _ in range(120):
        status_resp = requests.get(
            f"{graph_base}/{container_id}",
            params={"fields": "status_code,status", "access_token": cfg.access_token},
            timeout=30,
        )
        status_resp.raise_for_status()
        status_data = status_resp.json()
        code = status_data.get("status_code")
        if code == "FINISHED":
            break
        if code in {"ERROR", "EXPIRED"}:
            raise RuntimeError(f"Container {container_id} failed: {status_data}")
        time.sleep(5)
    else:
        raise TimeoutError(f"Container {container_id} processing timed out")

    pub_resp = requests.post(
        f"{graph_base}/{cfg.ig_user_id}/media_publish",
        data={"creation_id": container_id, "access_token": cfg.access_token},
        timeout=30,
    )
    if not pub_resp.ok:
        raise RuntimeError(f"Publish failed ({pub_resp.status_code}): {pub_resp.text}")
    return pub_resp.json()["id"]


def upload_reel_resumable(video_path: Path, caption: str, cfg: Config) -> str:
    """Upload and publish a local MP4 Reel (uses GitHub Release video_url when running on GitHub)."""
    graph_base = f"https://graph.facebook.com/{cfg.api_version}"
    gh_repo = os.getenv("GITHUB_REPOSITORY", "").strip()
    gh_token = os.getenv("GITHUB_TOKEN", "").strip()

    if gh_repo and gh_token:
        video_url, asset_id = upload_to_github_release(video_path, gh_repo, gh_token)
        try:
            init_resp = requests.post(
                f"{graph_base}/{cfg.ig_user_id}/media",
                data={
                    "media_type": "REELS",
                    "video_url": video_url,
                    "caption": caption[:2200],
                    "access_token": cfg.access_token,
                },
                timeout=30,
            )
            if not init_resp.ok:
                raise RuntimeError(f"Container init failed ({init_resp.status_code}): {init_resp.text}")
            return _poll_and_publish(init_resp.json()["id"], cfg)
        finally:
            delete_github_release_asset(asset_id, gh_repo, gh_token)

    file_size = video_path.stat().st_size

    # Step 1: Create resumable upload container
    init_resp = requests.post(
        f"{graph_base}/{cfg.ig_user_id}/media",
        data={
            "media_type": "REELS",
            "upload_type": "resumable",
            "caption": caption[:2200],
            "access_token": cfg.access_token,
        },
        timeout=30,
    )
    if not init_resp.ok:
        raise RuntimeError(f"Container init failed ({init_resp.status_code}): {init_resp.text}")
    init_data = init_resp.json()
    container_id = init_data["id"]

    # Step 2: Upload raw MP4 bytes to rupload.facebook.com
    rupload_url = init_data.get("uri") or f"https://rupload.facebook.com/ig-api-upload/{cfg.api_version}/{container_id}"
    with video_path.open("rb") as fh:
        up_resp = requests.post(
            rupload_url,
            headers={
                "Authorization": f"OAuth {cfg.access_token}",
                "offset": "0",
                "file_size": str(file_size),
                "Content-Length": str(file_size),
            },
            data=fh,
            timeout=600,
        )
    if not up_resp.ok:
        raise RuntimeError(f"Resumable upload failed ({up_resp.status_code}) at {rupload_url}: {up_resp.text}")

    return _poll_and_publish(container_id, cfg)


def run_pipeline(cfg: Config, dry_run: bool = False) -> None:
    state = load_state()

    if not state["queue"]:
        print("Queue is empty; syncing from YouTube...")
        added = sync_youtube_queue(cfg.youtube_url, state)
        print(f"Added {added} videos to queue.")
    elif cfg.youtube_url:
        # Check the latest 25 Shorts so newly uploaded videos tomorrow/forward are posted first
        added = sync_youtube_queue(cfg.youtube_url, state, limit=25, prepend_new=True)
        if added:
            print(f"Found {added} new YouTube Shorts; added to front of queue.")

    if not state["queue"]:
        print("No remaining videos to publish.")
        return

    local_today = posts_today_ist(state)
    if local_today >= cfg.daily_limit:
        print(f"Daily limit reached ({local_today}/{cfg.daily_limit} today IST). Exiting.")
        return

    if not dry_run:
        if not cfg.ig_user_id or not cfg.access_token:
            raise ValueError("IG_USER_ID and META_ACCESS_TOKEN must be set in .env")
        quota_used, quota_total = get_publishing_quota(cfg)
        print(f"Instagram API quota: {quota_used}/{quota_total} used in rolling 24h window.")
        if quota_used >= quota_total:
            print("Instagram API 24h quota reached. Exiting.")
            return

    remaining_today = cfg.daily_limit - local_today
    to_post = min(cfg.posts_per_run, remaining_today, len(state["queue"]))

    for _ in range(to_post):
        item = state["queue"][0]
        vid = item["id"]
        caption = cfg.caption_template.format(title=item["title"], url=item["url"])

        print(f"Preparing [{vid}] {item['title']}...")
        try:
            video_path = download_and_prepare_video(item, cfg)
            if dry_run:
                print(f"[DRY RUN] Would publish {video_path} with caption:\n{caption}")
                return

            media_id = upload_reel_resumable(video_path, caption, cfg)
            print(f"Published [{vid}] -> Instagram Media ID: {media_id}")
            state["queue"].pop(0)
            state["posted"][vid] = {
                "title": item["title"],
                "ig_media_id": media_id,
                "published_at": datetime.now(timezone.utc).isoformat(),
            }
            save_state(state)
            if cfg.delete_after_publish:
                video_path.unlink(missing_ok=True)
        except ValueError as skip_err:
            print(f"Skipping [{vid}]: {skip_err}")
            state["queue"].pop(0)
            state["skipped"][vid] = {"title": item["title"], "reason": str(skip_err)}
            save_state(state)
        except Exception as err:
            print(f"Failed [{vid}]: {err}")
            state["failed"][vid] = {
                "title": item["title"],
                "error": str(err),
                "at": datetime.now(timezone.utc).isoformat(),
            }
            save_state(state)
            raise


def main() -> None:
    parser = argparse.ArgumentParser(description="YouTube to Instagram Reels auto-publisher")
    parser.add_argument("--sync-only", action="store_true", help="Only sync YouTube video list")
    parser.add_argument("--dry-run", action="store_true", help="Download and convert 1 video without posting")
    parser.add_argument("--run", action="store_true", help="Sync if needed and publish next batch")
    parser.add_argument("--status", action="store_true", help="Print queue and posting stats")
    args = parser.parse_args()

    cfg = load_config()
    if args.status:
        state = load_state()
        print(
            f"Queued: {len(state['queue'])} | "
            f"Posted: {len(state['posted'])} | "
            f"Skipped: {len(state['skipped'])} | "
            f"Failed: {len(state['failed'])} | "
            f"Today (IST): {posts_today_ist(state)}/{cfg.daily_limit}"
        )
        return

    if args.sync_only:
        state = load_state()
        added = sync_youtube_queue(cfg.youtube_url, state)
        print(f"Synced {added} new videos. Total queued: {len(state['queue'])}")
        return

    if args.dry_run or args.run:
        run_pipeline(cfg, dry_run=args.dry_run)
        return

    parser.print_help()


if __name__ == "__main__":
    main()
