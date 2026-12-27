import hashlib
import io
import json
import re
import shutil
import threading
import time
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image, ImageOps, ImageStat

from . import api, audio, icons, sources, store

CARD_FACE = (638, 1011)
CARD_TRACKS = 100
CARD_BYTES = 500_000_000
TRACK_BYTES = 95_000_000
DOWNLOAD_HOSTS = ("archive.org",)
DOWNLOADS = store.CACHE / "downloads"
JOBS = {}


class Cancelled(Exception):
    pass


def card_face(image):
    """Yoto crops covers to the shape of a card, so a wider picture goes on whole, with its edge colours filling the rest."""
    if image.width / image.height <= 0.72:
        return image
    art = ImageOps.contain(image, CARD_FACE)
    top, inset = (CARD_FACE[1] - art.height) * 2 // 5, max(1, art.height // 40)

    def edge(y):
        return tuple(ImageStat.Stat(art.crop((0, y, art.width, y + inset))).median)

    card = Image.new("RGB", CARD_FACE, edge(inset))
    card.paste(edge(art.height - 2 * inset), (0, top, *CARD_FACE))
    card.paste(art, (0, top))
    return card


def downloaded(url):
    return DOWNLOADS / f"{hashlib.sha256(url.encode()).hexdigest()}.mp3"


def split_cards(items, tracks=CARD_TRACKS, size=CARD_BYTES):
    """Group prepared tracks, in order, into as few cards as Yoto's limits allow."""
    cards, total = [[]], 0
    for item in items:
        if cards[-1] and (len(cards[-1]) >= tracks or total + item["size"] > size):
            cards.append([])
            total = 0
        cards[-1].append(item)
        total += item["size"]
    return cards


class Job:
    def __init__(self, plan):
        if not plan.get("tracks"):
            raise api.YotoError("Pick at least one track.")
        self.id = uuid.uuid4().hex[:8]
        self.folder = None
        self.plan = plan
        self.title = (plan.get("title") or "Untitled").strip()[:130]
        self.state = "waiting"
        self.error = None
        self.steps = [{"title": t["title"], "state": "waiting"} for t in plan["tracks"]]
        self.results = [None] * len(plan["tracks"])
        self.cards = []
        self.cover_url = None
        self.dir = store.CACHE / "jobs" / self.id
        self._stop = threading.Event()
        JOBS[self.id] = self

    def view(self):
        return {"id": self.id, "title": self.title, "state": self.state, "error": self.error, "steps": self.steps,
                "cards": [{"id": c["cardId"], "title": c["title"]} for c in self.cards], "kind": self.plan.get("kind"),
                "folder": str(self.folder) if self.folder else None}

    def cancel(self):
        self._stop.set()

    def start(self):
        if self.state in ("working", "done"):
            return
        self._stop.clear()
        self.state, self.error = "working", None
        for s, r in zip(self.steps, self.results):
            if not r:
                s.update(state="waiting", error=None)
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            self.small = sum(t.get("size") or 0 for t in self.plan["tracks"]) > CARD_BYTES * 0.95
            with ThreadPoolExecutor(3) as pool:
                list(pool.map(self.track, range(len(self.steps))))
            self.check()
            failed = [s for s in self.steps if s["state"] == "failed"]
            if failed:
                raise api.YotoError(f"{len(failed)} of {len(self.steps)} tracks failed. {failed[0]['error']}")
            self.save() if self.plan.get("export") else self.create()
            self.state = "done"
            shutil.rmtree(self.dir, ignore_errors=True)
            for t in self.plan["tracks"]:
                downloaded(t["src"]).unlink(missing_ok=True)
        except Cancelled:
            self.state = "cancelled"
        except Exception as e:
            self.state, self.error = "failed", str(e)

    def check(self):
        if self._stop.is_set():
            raise Cancelled()

    def track(self, n):
        if self.results[n] or self._stop.is_set():
            return
        step, t = self.steps[n], self.plan["tracks"][n]
        try:
            self.results[n] = self.stream(n, t) if t.get("stream") and not self.plan.get("export") else self.upload(n, t, step)
            step["state"] = "done"
        except Exception as e:
            step.update(state="waiting" if self._stop.is_set() else "failed", error=str(e))

    def stream(self, n, t):
        src = t["src"]
        if self.plan.get("direct"):
            with sources.open_public(src) as r:
                src = r.url
        return {"title": t["title"], "size": 0, "icon": self.icon(n, t),
                "track": {"trackUrl": src, "type": "stream", "format": t["stream"],
                          "duration": round(t.get("duration") or 0), "fileSize": t.get("size") or 0}}

    def upload(self, n, t, step):
        src = t["src"]
        if src.startswith("http"):
            step["state"] = "downloading"
            src = self.download(src)
        step["state"] = "preparing"
        start, end = t.get("start") or 0, t.get("end") or audio.probe(src)["duration"]
        if self.plan.get("trim"):
            begin, finish = audio.spoken_notices(src, end)
            step["trimmed"] = round(begin + end - finish, 1)
            step["notice_missed"] = begin == 0 and end >= 60
            start, end = begin, finish
        pieces = audio.fit_tracks(src, [{"title": t["title"], "start": start, "end": end}])
        made = []
        if self.plan.get("export"):
            export = self.plan["export"]
            rate = export.get("bitrate")
            for i, piece in enumerate(pieces):
                path = audio.cut(src, self.dir / f"{n:03}-{i}", piece["start"], piece["end"], bool(rate), rate or 64, export.get("channels", 1))
                made.append({"title": piece["title"], "start": piece["start"], "end": piece["end"], "path": path})
            return made
        for i, piece in enumerate(pieces):
            path = audio.cut(src, self.dir / f"{n:03}-{i}", piece["start"], piece["end"], self.small)
            if path.stat().st_size > TRACK_BYTES:
                path = audio.cut(src, self.dir / f"{n:03}-{i}s", piece["start"], piece["end"], True)
            self.check()
            step["state"] = "uploading"
            info = api.upload_audio(path, self._stop.is_set)
            media = info.get("transcodedInfo") or {}
            made.append({"title": piece["title"], "size": media.get("fileSize") or path.stat().st_size, "icon": self.icon(n, t),
                         "track": {"trackUrl": f"yoto:#{info['transcodedSha256']}", "type": "audio",
                                   "format": media.get("format") or "aac", "channels": media.get("channels") or "mono",
                                   "duration": media.get("duration") or round(piece["end"] - piece["start"]),
                                   "fileSize": media.get("fileSize") or path.stat().st_size}})
        return made[0] if len(made) == 1 else made

    def download(self, url):
        """Kept by address until the send is done, so trying again never downloads twice."""
        dest = downloaded(url)
        host = urllib.parse.urlsplit(url).hostname or ""
        if not any(host == h or host.endswith("." + h) for h in DOWNLOAD_HOSTS):
            raise api.YotoError("Audio can only be downloaded from the Internet Archive.")
        if dest.exists():
            return dest
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_suffix(f".{self.id}")
        with sources.open_public(url, timeout=60) as r, open(part, "wb") as f:
            expected = int(r.headers.get("Content-Length") or 0)
            while chunk := r.read(1 << 18):
                self.check()
                f.write(chunk)
        if expected and part.stat().st_size != expected:
            raise api.YotoError("The download was cut short.")
        part.rename(dest)
        return dest

    def save(self):
        """Leave the finished tracks in a folder of their own instead of sending them."""
        safe = lambda text: re.sub(r'[\s\x00-\x1f/:\\?*"<>|]+', " ", text).strip(" .")[:80] or "Untitled"
        parent, base = Path(self.plan["export"]["to"]).expanduser(), safe(self.title)
        parent.mkdir(parents=True, exist_ok=True)
        for n in range(1, 1000):
            folder = parent / (base if n == 1 else f"{base} {n}")
            try:
                folder.mkdir()
                break
            except FileExistsError:
                continue
        else:
            raise api.YotoError(f"There are too many folders called {base} already.")
        flat, listing = [x for r in self.results for x in r], []
        for i, item in enumerate(flat, 1):
            name = f"{i:0{max(2, len(str(len(flat))))}} {safe(item['title'])}{item['path'].suffix}"
            shutil.move(item["path"], folder / name)
            listing.append({"title": item["title"], "start_ms": round(item["start"] * 1000), "end_ms": round(item["end"] * 1000), "file": name})
        (folder / "chapters.json").write_text(json.dumps(listing, indent=2, ensure_ascii=False))
        source = self.plan.get("cover") or ""
        try:
            data = audio.cover(source[9:]) if source.startswith("embedded:") else sources.fetch(source) if source else None
        except api.YotoError:
            data = None
        if data:
            (folder / "cover.jpg").write_bytes(data)
        self.folder = folder

    def icon(self, n, t):
        if t.get("icon"):
            return t["icon"]
        # A recorded book shows the number of the page being read.
        match = None if self.plan.get("kind") == "recording" else icons.suggest(t["title"])
        return match["mediaId"] if match else icons.upload(icons.number(n + 1), f"number-{n + 1}")

    def cover(self):
        source = self.plan.get("cover")
        if not source or self.cover_url:
            return self.cover_url
        try:
            if source.startswith("embedded:"):
                data = audio.cover(source[9:])
            else:
                data = sources.fetch(source)
            image = Image.open(io.BytesIO(data)).convert("RGB")
            image = card_face(image)
            image.thumbnail((1200, 1200))
            out = io.BytesIO()
            image.save(out, "JPEG", quality=90)
            self.cover_url = api.upload_cover(out.getvalue())
        except api.SignInNeeded:
            raise
        except Exception:
            self.plan["cover"] = None
        return self.cover_url

    def create(self):
        flat = [x for r in self.results for x in (r if isinstance(r, list) else [r])]
        groups = split_cards(flat)
        cover = self.cover()
        for g, group in enumerate(groups):
            if g < len(self.cards):
                continue
            chapters = []
            for i, item in enumerate(group, 1):
                display = {"icon16x16": f"yoto:#{item['icon']}"}
                chapters.append({"key": f"{i:02}", "title": item["title"], "overlayLabel": str(i), "display": display,
                                 "tracks": [{"key": "01", "title": item["title"], "overlayLabel": str(i),
                                             "display": display} | item["track"]]})
            metadata = {"author": self.plan.get("author") or "", "description": self.plan.get("description") or "",
                        "media": {"duration": sum(i["track"]["duration"] for i in group),
                                  "fileSize": sum(i["track"]["fileSize"] for i in group)}}
            if cover:
                metadata["cover"] = {"imageL": cover}
            if self.plan.get("feed"):
                metadata["feedUrl"] = self.plan["feed"]
            title = self.title if len(groups) == 1 else f"{self.title} ({g + 1} of {len(groups)})"
            card = {"title": title, "content": {"chapters": chapters}, "metadata": metadata}
            if self.plan.get("cardId"):
                old = api.playlist(self.plan["cardId"])
                api._backup(old, time.strftime("%Y%m%d-%H%M%S"))
                card = {"cardId": old["cardId"], "title": old["title"], "metadata": old.get("metadata", {}) | {"media": metadata["media"]},
                        "content": old["content"] | {"chapters": chapters}}
            self.cards.append(api.save_playlist(card))


def refresh_podcast(card_id, keep=None):
    """Replace a podcast playlist's episodes with the newest ones, keeping its card link."""
    card = api.playlist(card_id)
    feed = (card.get("metadata") or {}).get("feedUrl")
    if not feed:
        raise api.YotoError("This playlist isn't a podcast.")
    plan = sources.podcast(feed, max(1, min(100, keep or len(card["content"]["chapters"]))))
    return Job(plan | {"cardId": card_id, "title": card["title"]})
