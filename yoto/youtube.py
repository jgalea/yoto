"""Audio from YouTube videos that may be reused: Creative Commons ones, and those on your own channel."""
import json
import re
import subprocess

from . import sources, store
from .api import YotoError

LINK = re.compile(r"^(?:https?://)?(?:www\.|m\.|music\.)?(?:youtube\.com/(?:watch\?(?:[^#]*&)?v=|shorts/|live/|embed/)|youtu\.be/)([\w-]{11})(?![\w-])")
LONGEST = 5 * 3600


def video_id(url):
    m = LINK.match(url.strip())
    return m and m[1]


def _run(*args, timeout):
    try:
        r = subprocess.run(["yt-dlp", "--ignore-config", "--no-warnings", "--no-playlist", *args],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=timeout)
    except FileNotFoundError:
        raise YotoError("Install yt-dlp first: brew install yt-dlp") from None
    except subprocess.TimeoutExpired:
        raise YotoError("YouTube took too long to answer. Try again.") from None
    if r.returncode:
        reason = (r.stderr.strip().splitlines() or ["no reason given"])[-1]
        raise YotoError(f"YouTube refused: {re.sub(r'^ERROR: (?:[[]youtube[^ ]* [^ ]+ )?', '', reason)}")
    return r.stdout


def _about(url, *args):
    return json.loads(_run("--skip-download", "-J", *args, "--", url, timeout=60))


def add_channel(url):
    if not re.match(r"https://(?:www\.)?youtube\.com/(?:@|channel/)", url):
        raise YotoError("Give your channel's address, for example https://www.youtube.com/@name")
    found = _about(url, "--flat-playlist", "--playlist-end", "1")
    if not found.get("channel_id"):
        raise YotoError("That isn't a YouTube channel.")
    mine = store.config().get("youtube_channels") or []
    store.save_config(youtube_channels=sorted({*mine, found["channel_id"]}))
    return found.get("channel") or found["channel_id"]


def plan(url, folder):
    video = video_id(url)
    if not video:
        raise YotoError("That isn't a link to a YouTube video.")
    address = f"https://www.youtube.com/watch?v={video}"
    about = _about(address)
    licence = about.get("license") or ""
    if not licence.startswith("Creative Commons") and about.get("channel_id") not in (store.config().get("youtube_channels") or []):
        raise YotoError(f"\u201c{about['title']}\u201d isn't marked for reuse. Creative Commons videos and ones on your own channel can be added.")
    if about.get("is_live") or not 0 < (about.get("duration") or 0) <= LONGEST:
        raise YotoError("Only finished videos of up to 5 hours can be added.")
    folder.mkdir(parents=True, exist_ok=True)
    _run("-f", "bestaudio[ext=m4a]/bestaudio", "-x", "--audio-format", "m4a", "-o", f"{folder}/%(id)s.%(ext)s", "--", address, timeout=600)
    made = sources.files([folder / f"{video}.m4a"])
    chapters = [c for c in about.get("chapters") or [] if c["end_time"] - c["start_time"] >= 5]
    if len(made["tracks"]) == 1:
        made["tracks"][0]["title"] = about["title"]
    if about["duration"] > 1200 and len(chapters) > 1:
        whole = sum(t["size"] for t in made["tracks"])
        end = made["tracks"][-1]["end"]
        made["tracks"] = [{"title": c["title"], "src": str(folder / f"{video}.m4a"), "start": c["start_time"], "end": min(c["end_time"], end),
                           "duration": min(c["end_time"], end) - c["start_time"],
                           "size": int(whole * (c["end_time"] - c["start_time"]) / end)} for c in chapters if c["start_time"] < end]
    return made | {"title": about["title"], "author": about.get("channel") or "", "source": None,
                   "cover": f"https://i.ytimg.com/vi/{video}/hqdefault.jpg"}
