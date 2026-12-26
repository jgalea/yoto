import base64
import fcntl
import hashlib
import html
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer

from . import store

API = os.environ.get("YOTO_API", "https://api.yotoplay.com")
LOGIN = os.environ.get("YOTO_LOGIN", "https://login.yotoplay.com")
CALLBACK_PORT = int(os.environ.get("YOTO_CALLBACK_PORT", "8787"))
REDIRECT = f"http://127.0.0.1:{CALLBACK_PORT}/callback"
SCOPES = (
    "offline_access user:content:view user:content:manage user:icons:manage "
    "family:library:view family:devices:view family:devices:manage family:devices:control"
)


class YotoError(Exception):
    pass


class SignInNeeded(YotoError):
    def __init__(self, message="Sign in to Yoto first."):
        super().__init__(message)


def http(method, url, body=None, headers=None, timeout=60, length=None):
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    if length is not None:
        req.add_header("Content-Length", str(length))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        raise YotoError(f"Couldn't reach {urllib.parse.urlsplit(url).hostname}: {getattr(e, 'reason', e)}")


def _token_request(**fields):
    status, raw = http(
        "POST", f"{LOGIN}/oauth/token", urllib.parse.urlencode(fields).encode(),
        {"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        data = json.loads(raw)
    except ValueError:
        data = {}
    if status >= 500:
        raise YotoError("Yoto's sign-in service isn't responding. Try again in a minute.")
    if status != 200:
        raise SignInNeeded(f"Yoto refused the sign-in ({data.get('error', status)}). Sign in again.")
    data["expires_at"] = time.time() + data.get("expires_in", 3600)
    return {k: data[k] for k in ("access_token", "refresh_token", "expires_at") if k in data}


class Login:
    """Browser sign-in with PKCE. Listens on the callback port until Yoto replies."""

    def __init__(self):
        client_id = store.config().get("client_id")
        if not client_id:
            raise YotoError("No client ID saved. Run: yoto setup <client-id>")
        verifier = secrets.token_urlsafe(48)
        state = secrets.token_urlsafe(16)
        self.error = None
        self.done = threading.Event()
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
        self.url = f"{LOGIN}/authorize?" + urllib.parse.urlencode({
            "audience": "https://api.yotoplay.com", "scope": SCOPES, "response_type": "code",
            "client_id": client_id, "code_challenge": challenge.decode(),
            "code_challenge_method": "S256", "redirect_uri": REDIRECT, "state": state,
        })
        login = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                parts = urllib.parse.urlsplit(self.path)
                query = dict(urllib.parse.parse_qsl(parts.query))
                if parts.path != "/callback" or query.get("state") != state:
                    self.send_error(404)
                    return
                try:
                    if "code" not in query:
                        raise YotoError(query.get("error_description") or "Yoto didn't complete the sign-in.")
                    store.save_tokens(_token_request(
                        grant_type="authorization_code", client_id=client_id,
                        code_verifier=verifier, code=query["code"], redirect_uri=REDIRECT,
                    ))
                    message = "You're signed in to Yoto. You can close this tab."
                except Exception as e:
                    login.error = str(e)
                    message = f"Sign-in failed: {e}"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(
                    "<!doctype html><meta charset=utf-8><title>Yoto</title>"
                    "<p style='font:18px system-ui;margin:15vh auto;max-inline-size:32rem;padding:1rem'>"
                    f"{html.escape(message)}".encode())
                login.done.set()

        try:
            self.server = HTTPServer(("127.0.0.1", CALLBACK_PORT), Handler)
        except OSError:
            raise YotoError(f"Port {CALLBACK_PORT} is in use. Quit YotoBookMaker if it's open, then try again.")
        self.server.timeout = 0.5
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        deadline = time.time() + 600
        while not self.done.is_set() and time.time() < deadline:
            self.server.handle_request()
        self.server.server_close()
        if not self.done.is_set():
            self.error = "The sign-in timed out."
            self.done.set()


_thread_lock = threading.Lock()


def access_token(rejected=None):
    tokens = store.load_tokens()
    if not tokens:
        raise SignInNeeded()
    if tokens["access_token"] != rejected and tokens["expires_at"] > time.time() + 60:
        return tokens["access_token"]
    # Refresh tokens are single-use, so the app and the command line must not refresh at once.
    store.CONFIG.mkdir(parents=True, exist_ok=True)
    with _thread_lock, open(store.CONFIG / "refresh.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = store.load_tokens()
        if not current:
            raise SignInNeeded()
        if current["access_token"] != tokens["access_token"]:
            return current["access_token"]
        fresh = _token_request(
            grant_type="refresh_token", client_id=store.config().get("client_id", ""),
            refresh_token=current.get("refresh_token", ""),
        )
        store.save_tokens(current | fresh)
        return fresh["access_token"]


def call(method, path, body=None, params=None, raw=None, content_type=None):
    url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    token = None
    for _ in range(2):
        token = access_token(rejected=token)
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = content_type or "application/json"
        status, out = http(method, url, data, headers)
        if status != 401:
            break
    if status == 401:
        raise SignInNeeded("Yoto signed you out. Sign in again.")
    try:
        payload = json.loads(out) if out else {}
    except ValueError:
        payload = {}
    if status >= 400:
        err = payload.get("error") if isinstance(payload, dict) else None
        message = err.get("message") if isinstance(err, dict) else err
        raise YotoError(f"Yoto said: {message or 'HTTP ' + str(status)}")
    return payload


# Playlists

def playlists():
    return call("GET", "/content/mine").get("cards", [])


def playlist(card_id):
    return call("GET", f"/content/{card_id}")["card"]


def _backup(card, label):
    folder = store.CONFIG / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{card['cardId']}-{label}.json").write_text(json.dumps(card, indent=2))


def save_playlist(card):
    return call("POST", "/content", {k: card[k] for k in ("cardId", "title", "content", "metadata") if k in card})["card"]


def edit_playlist(card_id, title=None, chapters=None):
    """chapters is the wanted order as [{key, title}]; anything left out is removed."""
    card = playlist(card_id)
    _backup(card, datetime.now().strftime("%Y%m%d-%H%M%S"))
    if title:
        card["title"] = title[:140]
    if chapters is not None:
        if not chapters:
            raise YotoError("A playlist needs at least one track.")
        existing = {c["key"]: c for c in card["content"]["chapters"]}
        new = []
        for i, wanted in enumerate(chapters, 1):
            chapter = existing.get(wanted["key"])
            if chapter is None:
                raise YotoError("This playlist changed on Yoto. Reload it and try again.")
            name = (wanted.get("title") or chapter["title"]).strip()
            if len(chapter["tracks"]) == 1 and name != chapter["title"]:
                chapter["tracks"][0]["title"] = name
            new.append(chapter | {"title": name, "overlayLabel": str(i)})
        card["content"]["chapters"] = new
        tracks = [t for c in new for t in c["tracks"]]
        media = card.setdefault("metadata", {}).setdefault("media", {})
        media["duration"] = sum(t.get("duration") or 0 for t in tracks)
        media["fileSize"] = sum(t.get("fileSize") or 0 for t in tracks)
    return save_playlist(card)


def delete_playlist(card_id):
    _backup(playlist(card_id), "deleted")
    return call("DELETE", f"/content/{card_id}")


# Media

def upload_audio(path, cancelled=lambda: False):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            digest.update(chunk)
    upload = call("GET", "/media/transcode/audio/uploadUrl",
                  params={"sha256": digest.hexdigest(), "filename": os.path.basename(path)})["upload"]
    if upload.get("uploadUrl"):
        kind = "audio/mpeg" if str(path).endswith(".mp3") else "audio/mp4"
        with open(path, "rb") as f:
            status, _ = http("PUT", upload["uploadUrl"], f, {"Content-Type": kind},
                             timeout=900, length=os.path.getsize(path))
        if status >= 300:
            raise YotoError(f"The upload was refused (HTTP {status}).")
    deadline = time.time() + 900
    wait = 1
    while time.time() < deadline:
        if cancelled():
            raise YotoError("Cancelled")
        try:
            t = call("GET", f"/media/upload/{upload['uploadId']}/transcoded", params={"loudnorm": "false"})
        except SignInNeeded:
            raise
        except YotoError:
            t = {}
        t = t.get("transcode") or {}
        if t.get("transcodedSha256"):
            return t
        time.sleep(wait)
        wait = min(wait * 1.5, 8)
    raise YotoError("Yoto took too long to process this track.")


def upload_cover(data, mime="image/jpeg"):
    return call("POST", "/media/coverImage/user/me/upload", raw=data, content_type=mime,
                params={"autoconvert": "true", "coverType": "default"})["coverImage"]["mediaUrl"]


def upload_icon(png, name):
    if png[:4] == b"GIF8":
        # Converting would drop the animation, so a GIF has to arrive at 16x16 already.
        return call("POST", "/media/displayIcons/user/me/upload", raw=png, content_type="image/gif",
                    params={"autoConvert": "false", "filename": name})["displayIcon"]["mediaId"]
    boundary = secrets.token_hex(16)
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}.png"\r\n'
            "Content-Type: image/png\r\n\r\n").encode() + png + f"\r\n--{boundary}--\r\n".encode()
    return call("POST", "/media/displayIcons/user/me/upload", raw=body,
                content_type=f"multipart/form-data; boundary={boundary}",
                params={"autoConvert": "true", "filename": name})["displayIcon"]["mediaId"]


def public_icons():
    cached = store.CACHE / "icons.json"
    if cached.exists() and time.time() - cached.stat().st_mtime < 7 * 86400:
        return json.loads(cached.read_text())
    icons = [{k: i.get(k) for k in ("mediaId", "title", "publicTags", "url")}
             for i in call("GET", "/media/displayIcons/user/yoto").get("displayIcons", [])]
    if icons:
        store.write_atomic(cached, json.dumps(icons))
    return icons


# Players

def devices():
    return call("GET", "/device-v2/devices/mine").get("devices", [])


def device(device_id):
    d = call("GET", f"/device-v2/{device_id}/config")["device"]
    d["name"] = d.get("name") or next((x["name"] for x in devices() if x["deviceId"] == device_id), "Yoto player")
    return d


# What the right-hand button does with no card in: the first entry is one press, the second is two.
PRESSES = ("once", "twice")
YOTO = "3nC80"
BUILT_IN = {
    "daily": {"day": ("daily", "<yyyymmdd>"), "night": ("daily", "<yyyymmdd>")},
    "radio": {"day": ("radio-day", "01"), "night": ("radio-night", "01")},
}


def shortcuts(device_id):
    """{"day": {"once": "daily", "twice": <card id>}, "night": ...}"""
    modes = (call("GET", f"/device-v2/{device_id}/config")["device"].get("shortcuts") or {}).get("modes") or {}
    names = {pair: name for name, by_mode in BUILT_IN.items() for pair in by_mode.values()}
    def read(entry):
        p = entry.get("params") or {}
        return names.get((p.get("chapter"), p.get("track"))) if p.get("card") == YOTO else p.get("card")
    return {m: dict(zip(PRESSES, [read(e) for e in (modes.get(m) or {}).get("content") or []] + [None, None]))
            for m in ("day", "night")}


def set_shortcut(device_id, mode, press, target):
    if mode not in ("day", "night") or press not in PRESSES:
        raise YotoError("Choose day or night, and once or twice.")
    if target in BUILT_IN:
        card, (chapter, track) = YOTO, BUILT_IN[target][mode]
    else:
        first = playlist(target)["content"]["chapters"][0]
        card, chapter, track = target, first["key"], first["tracks"][0]["key"]
    modes = (call("GET", f"/device-v2/{device_id}/config")["device"].get("shortcuts") or {}).get("modes") or {}
    content = list((modes.get(mode) or {}).get("content") or [])
    slot = PRESSES.index(press)
    if slot > len(content):
        raise YotoError("Set what one press does first.")
    content[slot:slot + 1] = [{"cmd": "track-play", "params": {"card": card, "chapter": chapter, "track": track}}]
    call("PUT", f"/device-v2/{device_id}/shortcuts", {"shortcuts": {"modes": modes | {mode: {"content": content}}}})
    for wait in (0, 1, 2):
        time.sleep(wait)
        saved = shortcuts(device_id)
        if saved[mode][press] == target:
            return saved
    raise YotoError("Yoto accepted the shortcut but didn't save it.")


SETTINGS = {"maxVolumeLimit", "nightMaxVolumeLimit", "headphonesVolumeLimited", "dayTime", "nightTime",
            "dayDisplayBrightness", "nightDisplayBrightness", "ambientColour", "nightAmbientColour",
            "shutdownTimeout", "displayDimTimeout", "repeatAll", "hourFormat", "btHeadphonesEnabled"}


def update_device(device_id, changes):
    unknown = set(changes) - SETTINGS
    if unknown:
        raise YotoError(f"Unknown setting: {', '.join(sorted(unknown))}")
    current = device(device_id)
    call("PUT", f"/device-v2/{device_id}/config", {"name": current["name"], "config": current["config"] | changes})
    saved = device(device_id)
    missed = [k for k, v in changes.items() if str(saved["config"].get(k)) != str(v)]
    if missed:
        raise YotoError(f"Yoto accepted the change but didn't save: {', '.join(missed)}")
    return saved


COMMANDS = {"play": "card/start", "pause": "card/pause", "resume": "card/resume", "stop": "card/stop",
            "volume": "volume/set", "sleep": "sleep-timer/set"}


def command(device_id, action, body=None):
    if action not in COMMANDS:
        raise YotoError(f"Unknown command: {action}")
    return call("POST", f"/device-v2/{device_id}/command/{COMMANDS[action]}", body or {})
