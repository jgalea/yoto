import base64
import json
import mimetypes
import os
import re
import shutil
import subprocess
import time
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import api, audio, audiobooks, icons, jobs, live, recordings, sources, store, youtube

PAGE = Path(__file__).parent / "web" / "index.html"
UPLOADS = store.CACHE / "uploads"
EXPORTS = Path(os.environ.get("YOTO_EXPORTS", "~/Downloads")).expanduser()
LOGIN = {}


def upload_folder(session):
    if not re.fullmatch(r"[a-z0-9]{8,32}", session):
        raise api.YotoError("Bad upload.")
    return UPLOADS / session


def inside_uploads(src):
    path = Path(src).resolve()
    ours = any(path.is_relative_to(root.resolve()) for root in (UPLOADS, recordings.ROOT))
    return path if ours and path.is_file() else None


def check_plan(plan):
    """The page may send files it uploaded and web addresses, never another path on this Mac."""
    cover = plan.get("cover")
    if cover and not (inside_uploads(cover[9:]) if cover.startswith("embedded:") else cover.startswith(("https://", "http://"))):
        raise api.YotoError("That cover can't be used.")
    for t in plan["tracks"]:
        if not (t["src"].startswith(("https://", "http://")) or not t.get("stream") and inside_uploads(t["src"])):
            raise api.YotoError(f"{t['title']} isn't one of your uploaded files. Choose the files again.")
    return plan


def summary(card):
    meta = card.get("metadata") or {}
    media = meta.get("media") or {}
    return {"id": card["cardId"], "title": card["title"], "author": meta.get("author") or "",
            "cover": (meta.get("cover") or {}).get("imageL"), "duration": media.get("duration") or 0,
            "size": media.get("fileSize") or 0, "podcast": bool(meta.get("feedUrl")), "updated": card.get("updatedAt")}


def detail(card):
    known = {i["mediaId"]: i["url"] for i in api.public_icons()}
    chapters = [{"key": c["key"], "title": c["title"],
                 "duration": sum(t.get("duration") or 0 for t in c["tracks"]),
                 "icon": known.get(((c.get("display") or {}).get("icon16x16") or "").removeprefix("yoto:#"))}
                for c in card["content"]["chapters"]]
    return summary(card) | {"chapters": chapters, "duration": sum(c["duration"] for c in chapters)}


def get(path, q):
    if path == "/api/state":
        return {"ready": bool(store.config().get("client_id")), "signed_in": store.load_tokens() is not None,
                "listens": audio.model() is not None, "jobs": [j.view() for j in reversed(jobs.JOBS.values())]}
    if path == "/api/login":
        login = LOGIN.get("now")
        return {"done": bool(login and login.done.is_set()), "error": login.error if login else None}
    if path == "/api/search":
        kind, text = q.get("kind", "books"), q.get("q", "").strip()
        if kind == "podcasts":
            return sources.search_podcasts(text or "kids stories")
        if kind == "radio":
            return sources.search_radio(text or "kids")
        return sources.search_books(text, q.get("language", "english"), int(q.get("page", 1)))
    if path == "/api/audiobooks":
        return audiobooks.downloads()
    if path == "/api/shelves":
        return sources.shelves()
    if path == "/api/recordings":
        return recordings.everything()
    if path == "/api/recording":
        return recordings.view(q["id"])
    if path == "/api/recording/plan":
        return recordings.plan(q["id"])
    if path == "/api/book":
        return sources.book(q["id"])
    if path == "/api/station":
        return sources.station(q["url"].strip())
    if path == "/api/podcast":
        return sources.podcast(q["feed"], int(q.get("limit", 30)))
    if path == "/api/icons":
        return icons.search(q.get("q", ""))
    if path == "/api/suggest":
        return {t: icons.suggest(t) for t in json.loads(q["titles"])}
    if path == "/api/library":
        return [summary(c) for c in api.playlists()]
    if path == "/api/playlist":
        return detail(api.playlist(q["id"]))
    if path == "/api/players":
        return api.devices()
    if path == "/api/player":
        return api.device(q["id"])
    if path == "/api/status":
        return live.status(q["id"]) or {}
    if path == "/api/shortcuts":
        return api.shortcuts(q["id"])
    raise KeyError(path)


def post(path, body):
    if path == "/api/login":
        login = LOGIN.get("now")
        if not login or login.done.is_set():
            login = LOGIN["now"] = api.Login()
        return {"url": login.url}
    if path == "/api/logout":
        store.clear_tokens()
        return {}
    if path == "/api/audiobooks/search":
        return audiobooks.search(body["query"].strip(), web=True)
    if path == "/api/audiobooks/download":
        return audiobooks.queue(body["id"])
    if path in ("/api/audiobooks/status", "/api/audiobooks/preview", "/api/audiobooks/hide"):
        key = body["id"]
        items = audiobooks.downloads()
        if key not in items:
            raise api.YotoError("Choose a download from Audiobooks.")
        if path.endswith("/hide"):
            audiobooks.remember(key)
            return {}
        if path.endswith("/preview"):
            return check_plan(audiobooks.plan(key, UPLOADS))
        info = audiobooks.transfer_info(key)
        return {"progress": info["percentDone"], "ready": info["percentDone"] == 1 and bool(info["files"]),
                "error": info["errorString"]}
    if path == "/api/recording":
        if not body.get("id"):
            return recordings.create(body["title"], body.get("reader"), body.get("unit", "Page"))
        cover = inside_uploads((body.get("cover") or "").removeprefix("embedded:")) if body.get("cover") else None
        return recordings.change(body["id"], body, cover)
    if path == "/api/recording/remove":
        recordings.remove(body["id"])
        return {}
    if path == "/api/recording/restore":
        return recordings.restore(body["id"])
    if path == "/api/files":
        folder = upload_folder(body["session"])
        plan = sources.files([f for n in body["names"] if (f := inside_uploads(folder / Path(n).name))])
        if body.get("folder") and plan["title"] == body["session"]:
            plan["title"] = body["folder"]
        return plan
    if path == "/api/split":
        src = inside_uploads(body["src"])
        if not src:
            raise api.YotoError("Choose the file again.")
        return sources.files([src], body["how"], body.get("times"))
    if path == "/api/icon":
        return icons.ready(icons.own(base64.b64decode(body["data"])), "own-icon")
    if path == "/api/moving":
        kinds = icons.MOTIONS if body["motion"] == "mix" else (body["motion"],)
        with ThreadPoolExecutor(4) as pool:
            return list(pool.map(lambda n: icons.ready(icons.moving(n, kinds[n % len(kinds)]), f"number-{n}"), range(1, min(500, int(body["count"])) + 1)))
    if path == "/api/export":
        plan = check_plan(body)
        rate = plan.get("bitrate")
        if rate not in (None, 32, 48, 64, 96, 128, 192):
            raise api.YotoError("That quality isn't available.")
        job = jobs.Job(plan | {"export": {"to": str(EXPORTS), "bitrate": rate}})
        job.start()
        return job.view()
    if path == "/api/reveal":
        folder = jobs.JOBS[body["id"]].folder
        subprocess.run(["open", str(folder)])
        return {}
    if path == "/api/youtube":
        return youtube.plan(body["url"], upload_folder(body["session"]))
    if path == "/api/send":
        api.access_token()
        job = jobs.Job(check_plan({k: v for k, v in body.items() if k != "export"}))
        job.start()
        return job.view()
    if path == "/api/job":
        job = jobs.JOBS[body["id"]]
        {"retry": job.start, "cancel": job.cancel}[body["do"]]()
        return job.view()
    if path == "/api/refresh":
        job = jobs.refresh_podcast(body["id"], body.get("keep"))
        job.start()
        return job.view()
    if path == "/api/playlist":
        return detail(api.edit_playlist(body["id"], body.get("title"), body.get("chapters")))
    if path == "/api/delete":
        return api.delete_playlist(body["id"])
    if path == "/api/player":
        return api.update_device(body["id"], body["changes"])
    if path == "/api/shortcut":
        return api.set_shortcut(body["id"], body["mode"], body["press"], body["target"])
    if path == "/api/command":
        return api.command(body["id"], body["do"], body.get("body"))
    raise KeyError(path)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def send(self, body, kind="application/json", status=200, extra=(), keep=False):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "max-age=604800" if keep else "no-store")
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json(self, data, status=200):
        self.send(json.dumps(data).encode(), status=status)

    def ours(self):
        # A web page elsewhere must not be able to drive this server from the browser.
        port = self.server.server_port
        if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            self.close_connection = True
            self.json({"error": "Not allowed."}, 403)
            return False
        if (self.command == "POST" or self.path.startswith("/api/")) and self.headers.get("X-Yoto") != "1":
            self.close_connection = True
            self.json({"error": "Not allowed."}, 403)
            return False
        return True

    def answer(self, make):
        try:
            self.json(make())
        except api.SignInNeeded as e:
            self.json({"error": str(e), "sign_in": True}, 401)
        except (api.YotoError, audio.AudioError) as e:
            self.json({"error": str(e)}, 400)
        except KeyError:
            self.json({"error": "That's no longer there."}, 404)
        except Exception as e:
            self.log_error("%r", e)
            self.json({"error": f"Something went wrong: {type(e).__name__}."}, 500)

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        q = dict(urllib.parse.parse_qsl(url.query))
        if url.path == "/health":
            return self.send(b"yoto-tool", "text/plain")
        if not self.ours():
            return
        if url.path.startswith("/api/"):
            return self.answer(lambda: get(url.path, q))
        if url.path == "/audio":
            return self.audio(q.get("src", ""))
        if url.path == "/cover":
            path = inside_uploads(q.get("src", ""))
            data = audio.cover(path) if path else None
            return self.send(data, "image/jpeg") if data else self.send(b"", status=404)
        if url.path == "/art":
            data = sources.artwork(q.get("id", ""))
            if data is None:
                return self.send(b"", status=302, extra=[("Location", f"https://archive.org/services/img/{q['id']}")])
            return self.send(data, "image/jpeg", keep=True) if data else self.send(b"", status=404)
        if m := re.fullmatch(r"/pixel/([1-9]\d{0,2})\.png", url.path):
            return self.send(icons.number(int(m[1])), "image/png", keep=True)
        if m := re.fullmatch(r"/fonts/([a-z-]+\.woff2)", url.path):
            font = PAGE.parent / "fonts" / m[1]
            return self.send(font.read_bytes(), "font/woff2", keep=True) if font.is_file() else self.send(b"", status=404)
        if url.path == "/icon.png":
            return self.send((PAGE.parent / "icon.png").read_bytes(), "image/png")
        self.send(PAGE.read_bytes(), "text/html; charset=utf-8")

    def do_POST(self):
        if not self.ours():
            return
        url = urllib.parse.urlsplit(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        if url.path == "/upload":
            q = dict(urllib.parse.parse_qsl(url.query))
            return self.answer(lambda: self.receive(q, length))
        if url.path == "/record":
            q = dict(urllib.parse.parse_qsl(url.query))
            return self.answer(lambda: self.record(q, length))
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self.json({"error": "Bad request."}, 400)
        self.answer(lambda: post(url.path, body))

    def receive(self, q, length):
        folder = upload_folder(q["session"])
        folder.mkdir(parents=True, exist_ok=True)
        self.store(folder / Path(q["name"]).name, length)
        return {"path": str(folder / Path(q["name"]).name)}

    def record(self, q, length):
        self.close_connection = True
        raw = recordings.folder(q["id"]) / f"{uuid.uuid4().hex}.part"
        try:
            self.store(raw, length)
            return recordings.add(q["id"], raw, q.get("replace"))
        finally:
            raw.unlink(missing_ok=True)

    def store(self, path, length):
        with open(path, "wb") as f:
            while length:
                chunk = self.rfile.read(min(length, 1 << 20))
                if not chunk:
                    raise api.YotoError("The file didn't arrive whole. Try again.")
                f.write(chunk)
                length -= len(chunk)

    def audio(self, src):
        path = inside_uploads(src)
        if not path:
            return self.send(b"", status=404)
        size = path.stat().st_size
        start, end = 0, size - 1
        m = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
        if m:
            start = int(m[1])
            end = min(int(m[2] or end), end)
            if start > end:
                return self.send(b"", status=416, extra=[("Content-Range", f"bytes */{size}")])
        kind = {".m4b": "audio/mp4", ".m4a": "audio/mp4"}.get(path.suffix.lower()) or mimetypes.guess_type(path)[0] or "audio/mpeg"
        self.send_response(206 if m else 200)
        self.send_header("Content-Type", kind)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if m:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with open(path, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left and (chunk := f.read(min(left, 1 << 18))):
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True


def serve(port):
    for old in (*UPLOADS.glob("*"), *(store.CACHE / "jobs").glob("*")):
        if time.time() - old.stat().st_mtime > 2 * 86400:
            shutil.rmtree(old, ignore_errors=True)
    for old in jobs.DOWNLOADS.glob("*"):
        if time.time() - old.stat().st_mtime > 7 * 86400:
            old.unlink(missing_ok=True)
    recordings.tidy()
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
