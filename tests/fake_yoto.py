"""A stand-in for Yoto's servers. Refuses what the real API documents as invalid."""
import hashlib
import json
import re
import secrets
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ICON = re.compile(r"^yoto:#[A-Za-z0-9_-]{43}$")


class Fake:
    def __init__(self):
        self.cards, self.uploads, self.audio, self.log = {}, {}, {}, []
        self.fail_uploads = 0
        self.valid, self.refresh = secrets.token_hex(16), secrets.token_hex(16)
        play = lambda chapter, track: {"cmd": "track-play", "params": {"card": "3nC80", "chapter": chapter, "track": track}}
        self.shortcuts = {"versionId": "v1", "modes": {
            "day": {"content": [play("daily", "<yyyymmdd>"), play("radio-day", "01")]},
            "night": {"content": [play("daily", "<yyyymmdd>"), play("radio-night", "01")]}}}
        self.config = {"maxVolumeLimit": "16", "nightMaxVolumeLimit": "10", "dayTime": "07:30", "nightTime": "19:30",
                       "dayDisplayBrightness": "auto", "nightDisplayBrightness": "20", "ambientColour": "#ff0000",
                       "nightAmbientColour": "#000000", "shutdownTimeout": "3600", "displayDimTimeout": "60", "repeatAll": False,
                       "hourFormat": "24", "headphonesVolumeLimited": True, "btHeadphonesEnabled": True, "alarms": []}
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, data, status=200):
                body = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def handle_any(self):
                url = urllib.parse.urlsplit(self.path)
                q = dict(urllib.parse.parse_qsl(url.query))
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                fake.log.append((self.command, url.path, body if len(body) < 1_000_000 else b""))
                if url.path == "/oauth/token":
                    form = dict(urllib.parse.parse_qsl(body.decode()))
                    if form["grant_type"] == "refresh_token" and form["refresh_token"] != fake.refresh:
                        return self.reply({"error": "invalid_grant"}, 403)
                    fake.valid, fake.refresh = secrets.token_hex(16), secrets.token_hex(16)
                    return self.reply({"access_token": fake.valid, "refresh_token": fake.refresh, "expires_in": 3600})
                if url.path.startswith("/put/"):
                    if fake.fail_uploads:
                        fake.fail_uploads -= 1
                        return self.reply({}, 503)
                    key = url.path[5:]
                    if hashlib.sha256(body).hexdigest() != key:
                        return self.reply({}, 400)
                    fake.audio[key] = body
                    return self.reply({})
                if url.path in ("/r.png", "/k.png"):
                    from yoto import icons
                    png = icons.number(1 if url.path == "/r.png" else 2)
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(png)))
                    self.end_headers()
                    return self.wfile.write(png)
                if self.headers.get("Authorization") != f"Bearer {fake.valid}":
                    return self.reply({"error": {"message": "Unauthorized"}}, 401)
                return self.route(self.command, url.path, q, body)

            do_GET = do_POST = do_PUT = do_DELETE = handle_any

            def route(self, method, path, q, body):
                if path == "/media/transcode/audio/uploadUrl":
                    sha = q["sha256"]
                    return self.reply({"upload": {"uploadId": sha, "uploadUrl": None if sha in fake.audio else f"{fake.url}/put/{sha}"}})
                if m := re.match(r"/media/upload/(\w+)/transcoded", path):
                    if m[1] not in fake.audio:
                        return self.reply({"error": {"message": "not found"}}, 404)
                    return self.reply({"transcode": {"transcodedSha256": m[1][:43], "transcodedInfo": {
                        "duration": 61, "fileSize": len(fake.audio[m[1]]), "format": "opus", "channels": "mono"}}})
                if path == "/media/displayIcons/user/yoto":
                    return self.reply({"displayIcons": [
                        {"mediaId": "R" * 43, "title": "Rabbit", "publicTags": ["animal"], "url": f"{fake.url}/r.png"},
                        {"mediaId": "K" * 43, "title": "Kitten", "publicTags": ["cat", "animal"], "url": f"{fake.url}/k.png"}]})
                if path == "/media/displayIcons/user/me/upload":
                    if body[:8] != b"\x89PNG\r\n\x1a\n" and body[:4] != b"GIF8":
                        return self.reply({"error": {"message": "A binary image file is required"}}, 400)
                    if q["autoConvert"] == "false" and (body[:4] != b"GIF8" or body[6:10] != b"\x10\x00\x10\x00"):
                        return self.reply({"error": {"message": "must be 16x16"}}, 400)
                    return self.reply({"displayIcon": {"mediaId": hashlib.sha256(body).hexdigest()[:43]}})
                if path == "/media/coverImage/user/me/upload":
                    return self.reply({"coverImage": {"mediaUrl": "https://example.com/cover.jpg"}})
                if path == "/content/mine":
                    return self.reply({"cards": [{k: v for k, v in c.items() if k != "content"} for c in fake.cards.values()]})
                if path == "/content" and method == "POST":
                    card = json.loads(body)
                    if problem := fake.problem(card):
                        return self.reply({"error": {"message": problem}}, 400)
                    card.setdefault("cardId", secrets.token_hex(3)[:5])
                    fake.cards[card["cardId"]] = card
                    return self.reply({"card": card})
                if m := re.match(r"/content/(\w+)$", path):
                    if m[1] not in fake.cards:
                        return self.reply({"error": {"message": "Card does not exist"}}, 404)
                    if method == "DELETE":
                        del fake.cards[m[1]]
                        return self.reply({"status": "ok"})
                    return self.reply({"card": fake.cards[m[1]]})
                if path == "/device-v2/devices/mine":
                    return self.reply({"devices": [{"deviceId": "dev1", "name": "Mini", "online": True, "deviceFamily": "mini"}]})
                if path == "/device-v2/dev1/config":
                    if method == "PUT":
                        sent = json.loads(body)
                        if not sent.get("name") or len(sent["config"]) < 10:
                            return self.reply({"error": {"message": "name and full config required"}}, 400)
                        fake.config = sent["config"]
                        return self.reply({"status": "ok"})
                    return self.reply({"device": {"deviceId": "dev1", "config": fake.config, "shortcuts": fake.shortcuts}})
                if path == "/device-v2/dev1/shortcuts" and method == "PUT":
                    fake.shortcuts = json.loads(body)["shortcuts"]
                    return self.reply({"status": "ok"})
                if path.startswith("/device-v2/dev1/command/"):
                    return self.reply({"status": "ok"})
                self.reply({"error": {"message": f"no route {method} {path}"}}, 404)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @staticmethod
    def problem(card):
        if not 1 <= len(card.get("title", "")) <= 140:
            return "bad title"
        chapters = card.get("content", {}).get("chapters") or []
        if not 1 <= len(chapters) <= 100:
            return f"{len(chapters)} chapters"
        if len({c["key"] for c in chapters}) != len(chapters):
            return "duplicate keys"
        for c in chapters:
            if not ICON.match(c["display"]["icon16x16"]):
                return "bad icon"
            for t in c["tracks"]:
                if t["type"] == "audio" and not t["trackUrl"].startswith("yoto:#"):
                    return "bad track"
        return None
