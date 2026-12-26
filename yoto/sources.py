import http.client
import io
import ipaddress
import json
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from html import unescape
from pathlib import Path

import certifi
from PIL import Image

from . import audio, store
from .api import YotoError

LANGUAGES = {"english": "eng", "spanish": "spa", "portuguese": "por", "russian": "rus",
             "italian": "ita", "french": "fre OR fra", "german": "ger OR deu"}
_CERTIFICATES = ssl.create_default_context()
_CERTIFICATES.load_verify_locations(certifi.where())
AGENT = {"User-Agent": "yoto-tool/0.1"}


def _public(sock):
    # Checked on the live connection, so redirects and changing DNS answers can't get past it.
    if not ipaddress.ip_address(sock.getpeername()[0].split("%")[0]).is_global:
        sock.close()
        raise YotoError("That address is on a private network.")


class _HTTP(http.client.HTTPConnection):
    def connect(self):
        super().connect()
        _public(self.sock)


class _HTTPS(http.client.HTTPSConnection):
    def connect(self):
        super().connect()
        _public(self.sock)


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_HTTP, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_HTTPS, req, context=_CERTIFICATES)


# Built by hand because build_opener adds ftp, file and data, which a redirect could reach unchecked.
_opener = urllib.request.OpenerDirector()
for _handler in (_HTTPHandler, _HTTPSHandler, urllib.request.HTTPRedirectHandler, urllib.request.HTTPDefaultErrorHandler,
                 urllib.request.HTTPErrorProcessor, urllib.request.UnknownHandler):
    _opener.add_handler(_handler())


def open_public(url, timeout=30):
    """Open a web address that came from a feed, a search or the page. Never this Mac or the home network."""
    if not url.startswith(("https://", "http://")):
        raise YotoError("That isn't a web address.")
    host = urllib.parse.urlsplit(url).hostname
    try:
        return _opener.open(urllib.request.Request(url, headers=AGENT), timeout=timeout)
    except urllib.error.HTTPError as e:
        raise YotoError(f"{host} answered with HTTP {e.code}.")
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        raise YotoError(f"Couldn't reach {host}: {getattr(e, 'reason', e)}")


def fetch(url, params=None):
    with open_public(url + ("?" + urllib.parse.urlencode(params, doseq=True) if params else "")) as r:
        return r.read()


def seconds(value):
    if not value:
        return 0
    try:
        total = 0.0
        for part in str(value).split(":"):
            total = total * 60 + float(part)
        return total
    except ValueError:
        return 0


def plain(value):
    text = " ".join(value) if isinstance(value, list) else str(value or "")
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", text))).strip()


def reader(description):
    text = " ".join(description) if isinstance(description, list) else str(description or "")
    lines = unescape(re.sub(r"<(br|/p|/div)[^>]*>", "\n", text))
    m = re.search(r"\b[Rr]ead (?:in \w+ )?by ([^\n]{2,80})", re.sub(r"<[^>]+>", "", lines))
    if not m or re.match(r"(?i)libri ?vox|volunteers|various|a |the ", m.group(1)):
        return None
    # Descriptions often run straight on after the name, so take two full words plus any initials.
    name, full = [], 0
    for word in m.group(1).split():
        bare = word.strip(".,;:()")
        if full == 2 or not bare[:1].isupper() or bare in ("With", "For", "This", "In", "The", "A", "An", "It"):
            break
        name.append(word if len(bare) == 1 else bare)
        full += len(bare) > 1
        if len(bare) > 1 and word[-1] in ".,;:":
            break
    return " ".join(name) or None


def book_title(title):
    return re.sub(r",? by [A-Z][\w. ]+$", "", plain(title))


# Picked by hand for a five-year-old: complete recordings, short chapters.
SHELVES = {
    "Short enough for tonight": ["thetaleofpeterrabbitandothers_2008_librivox", "velveteen_rabbit_librivox", "golden_goose_librivox",
                                 "reluctant_dragon_librivox", "my_fathers_dragon_0909_librivox", "babys_own_aesop_librivox",
                                 "childs_garden_verses_librivox", "raggedy_ann_librivox", "real_mother_goose_ah_librivox"],
    "Animals": ["adventurespetercottontail_1412_librivox", "wind_willows_ap_librivox", "reddy_fox_0808_librivox", "jungle_book_mh_0808_librivox",
                "buster_bear_jl_librivox2", "maya_the_bee_0902_librivox", "paddybeaver_jl_librivox", "theadventuresofoldmrtoad_2106_librivox",
                "adventures_of_prickly_porky_ver2_2301_librivox"],
    "Fairy tales": ["andersens_fairytales_librivox", "grimm_fairy_tales_1202_librivox", "english_fairy_tales_joy_librivox", "happyprinceothertales_1705_librivox",
                    "jap_fairytales_0808_librivox", "aesopforchildren_1308_librivox", "nutcracker_and_mouse-king_version_2_2005_librivox",
                    "eastsunwestmoon_1011_librivox", "blue_fairy_book_0707_librivox"],
    "Longer adventures": ["alices_adventures_1003", "wizard_of_oz", "adventures_pinocchio_1207_librivox", "railway_children_librivox",
                          "lookingglass_ap_librivox", "little_princess_krs", "heidi_solo_librivox", "once_on_a_time_1008_librivox"],
}
BLURBS = {
    "thetaleofpeterrabbitandothers_2008_librivox": "Peter Rabbit sneaks into Mr. McGregor's garden, followed by more of Beatrix Potter's tales.",
    "velveteen_rabbit_librivox": "A toy rabbit learns from the old Skin Horse how a toy becomes real.",
    "golden_goose_librivox": "The Golden Goose, The Three Bears, The Three Little Pigs and Tom Thumb.",
    "reluctant_dragon_librivox": "A boy makes friends with a dragon who would sooner write poetry than fight.",
    "my_fathers_dragon_0909_librivox": "Elmer runs away to Wild Island to rescue a baby dragon.",
    "babys_own_aesop_librivox": "Aesop's fables told as very short rhymes.",
    "childs_garden_verses_librivox": "Poems about shadows, swings, toy soldiers and going to bed.",
    "raggedy_ann_librivox": "A rag doll and the other nursery toys get up to things when nobody is looking.",
    "real_mother_goose_ah_librivox": "The nursery rhymes everyone half remembers, all in one place.",
}


def _archive_search(terms, rows, page=1):
    data = json.loads(fetch("https://archive.org/advancedsearch.php", {
        "q": terms, "fl[]": ["identifier", "title", "creator", "runtime", "description", "downloads"],
        "sort[]": "downloads desc", "rows": rows, "page": page, "output": "json"}))
    if "response" not in data:
        raise YotoError("The Internet Archive couldn't run that search.")
    return data["response"]["numFound"], [{
        "id": d["identifier"], "title": book_title(d.get("title")), "author": plain(d.get("creator")),
        "duration": seconds(d.get("runtime") if not isinstance(d.get("runtime"), list) else d["runtime"][0]),
        "reader": reader(d.get("description")), "cover": f"/art?id={urllib.parse.quote(d['identifier'])}",
    } for d in data["response"]["docs"]]


def shelves():
    kept = store.CACHE / "shelves.json"
    if kept.exists() and time.time() - kept.stat().st_mtime < 30 * 86400:
        return json.loads(kept.read_text())
    wanted = [i for ids in SHELVES.values() for i in ids]
    _, found = _archive_search(f"identifier:({' OR '.join(wanted)})", len(wanted))
    known = {b["id"]: b | {"title": re.sub(r" \((solo )?version \d+\)$", "", b["title"], flags=re.I).replace("Babys", "Baby's"), "about": BLURBS.get(b["id"])} for b in found}
    made = [{"title": title, "items": [known[i] for i in ids if i in known]} for title, ids in SHELVES.items()]
    made = [s for s in made if s["items"]]
    if len(known) > len(wanted) * 0.8:
        store.write_atomic(kept, json.dumps(made))
    return made


def search_books(query="", language="english", page=1, rows=24):
    terms = ["collection:librivoxaudio"]
    words = re.findall(r"[\w'’]+", query)
    if words:
        terms += [f"(title:({w}) OR creator:({w}))" for w in (re.sub("['’]", " ", w).strip() for w in words) if w]
    else:
        terms.append("subject:(children OR fairy OR juvenile)")
    if language in LANGUAGES:
        terms.append(f"language:({LANGUAGES[language]})")
    total, items = _archive_search(" AND ".join(terms), rows, page)
    return {"total": total, "items": items}


def clean_title(title):
    title = re.sub(r"^\s*\d+\s*[-–:.]\s*", "", title or "").strip()
    return "" if re.fullmatch(r"\w*_\w*", title) else title


def _pictures(found):
    """The item's cover pictures, largest first."""
    return sorted((f for f in found if f["name"].lower().endswith((".jpg", ".jpeg")) and "thumb" not in f["name"].lower()),
                  key=lambda f: int(f.get("size", 0)), reverse=True)


_drawing, _asked = threading.Semaphore(6), set()


def artwork(identifier):
    """A book's cover at a size fit for the screen. Empty when it has none, None while it is still being fetched."""
    if not re.fullmatch(r"[\w.-]{1,120}", identifier):
        return b""
    kept = store.CACHE / "art" / f"{identifier}.jpg"
    if kept.exists():
        return kept.read_bytes()
    if identifier not in _asked:
        _asked.add(identifier)
        threading.Thread(target=_draw, args=(identifier, kept), daemon=True).start()
    return None


def _draw(identifier, kept):
    try:
        with _drawing:
            listing = json.loads(fetch(f"https://archive.org/metadata/{identifier}")).get("files") or []
            picture = next((f for f in _pictures(listing) if int(f.get("size", 0)) < 15_000_000), None)
            out = io.BytesIO()
            if picture:
                image = Image.open(io.BytesIO(fetch(f"https://archive.org/download/{identifier}/{urllib.parse.quote(picture['name'])}")), formats=("JPEG",)).convert("RGB")
                image.thumbnail((640, 640))
                image.save(out, "JPEG", quality=86)
            store.write_atomic(kept, out.getvalue())
    except (YotoError, OSError, ValueError, Image.DecompressionBombError):
        pass
    finally:
        _asked.discard(identifier)


def book(identifier):
    identifier = identifier.rstrip("/").split("/")[-1]
    data = json.loads(fetch(f"https://archive.org/metadata/{urllib.parse.quote(identifier)}"))
    if not data.get("files"):
        raise YotoError(f"No book called {identifier} on the Internet Archive.")
    meta = data["metadata"]
    base = f"https://archive.org/download/{identifier}/"
    mp3 = [f for f in data["files"] if f["name"].lower().endswith(".mp3")]
    chosen = [f for f in mp3 if f.get("source") == "original"] or [f for f in mp3 if "64Kbps" in f.get("format", "")]
    if not chosen:
        raise YotoError("This recording has no MP3 files.")
    natural = lambda f: [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", f["name"])]
    tracks = [{"title": clean_title(f.get("title")) or f"Chapter {i}", "src": base + urllib.parse.quote(f["name"]),
               "start": 0, "end": None, "duration": seconds(f.get("length")), "size": int(f.get("size", 0))}
              for i, f in enumerate(sorted(chosen, key=natural), 1)]
    art = _pictures(data["files"])
    about = plain(meta.get("description"))
    return {"kind": "book", "title": book_title(meta.get("title")), "author": plain(meta.get("creator")),
            "description": about[:600], "reader": reader(meta.get("description")), "trim": "librivoxaudio" in str(meta.get("collection")),
            "cover": base + urllib.parse.quote(art[0]["name"]) if art else None,
            "thumb": f"/art?id={urllib.parse.quote(identifier)}",
            "source": f"https://archive.org/details/{identifier}", "tracks": tracks}


def files(paths, how=None, times=None):
    found = []
    for p in map(lambda x: Path(x).expanduser().resolve(), paths):
        found += [f for f in p.rglob("*") if f.suffix.lower() in audio.AUDIO] if p.is_dir() else [p]
    natural = lambda f: [int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", str(f))]
    found = sorted((f for f in found if not f.name.startswith(".")), key=natural)
    if not found:
        raise YotoError("No audio files there.")
    missing = [f.name for f in found if not f.exists()]
    if missing:
        raise YotoError(f"Can't find {missing[0]}.")
    if how and len(found) > 1:
        raise YotoError("Choose how to split one file at a time.")
    info = [(f, audio.probe(f)) for f in found]
    tracks = []
    for f, i in info:
        name = (i["title"] if len(info) > 1 else None) or i["title"] or f.stem
        whole = [{"title": clean_title(name) or f.stem, "start": 0, "end": i["duration"]}]
        if how and len(info) == 1:
            parts = audio.split(f, how, times)
        elif len(info) == 1 and len(i["chapters"]) > 1:
            parts = i["chapters"]
        elif len(info) == 1 and i["duration"] > 1200:
            parts = audio.chapters_from_silence(f, i["duration"])
        else:
            parts = whole
        tracks += [{"title": p["title"], "src": str(f), "start": p["start"], "end": p["end"],
                    "duration": p["end"] - p["start"],
                    "size": int(f.stat().st_size * (p["end"] - p["start"]) / i["duration"])}
                   for p in audio.fit_tracks(f, parts)]
    first = info[0][1]
    single = len(info) == 1
    title = first["album"] or (first["title"] if single else None) or (found[0].stem if single else found[0].parent.name)
    return {"kind": "files", "title": title, "author": first["author"] or "", "description": "", "trim": False,
            "cover": f"embedded:{found[0]}" if audio.cover(found[0]) else None, "tracks": tracks}


def search_podcasts(query):
    data = json.loads(fetch("https://itunes.apple.com/search", {"media": "podcast", "term": query, "limit": 24}))
    return {"total": len(data["results"]), "items": [{
        "id": r["feedUrl"], "title": r["collectionName"], "author": r.get("artistName", ""),
        "cover": r.get("artworkUrl600"), "episodes": r.get("trackCount"),
        "explicit": r.get("collectionExplicitness") == "explicit",
    } for r in data["results"] if r.get("feedUrl")]}


def podcast(feed, limit=30):
    if not feed.startswith(("https://", "http://")):
        raise YotoError("That isn't a feed address.")
    try:
        channel = ET.fromstring(fetch(feed)).find("channel")
    except ET.ParseError:
        channel = None
    if channel is None:
        raise YotoError("That address isn't a podcast feed.")
    it = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"
    tracks = []
    for item in channel.findall("item"):
        enclosure = item.find("enclosure")
        if enclosure is None or not enclosure.get("url"):
            continue
        try:
            date = parsedate_to_datetime(item.findtext("pubDate")).date().isoformat()
        except (TypeError, ValueError):
            date = None
        tracks.append({"title": plain(item.findtext("title")) or "Episode", "src": enclosure.get("url"), "date": date,
                       "stream": "aac" if "m4a" in (enclosure.get("type") or "") or "mp4" in (enclosure.get("type") or "") else "mp3",
                       "duration": seconds(item.findtext(it + "duration")), "size": int(re.sub(r"\D", "", enclosure.get("length") or "") or 0),
                       "explicit": (item.findtext(it + "explicit") or "").lower() in ("yes", "true", "explicit")})
        if len(tracks) >= min(limit, 100):
            break
    if not tracks:
        raise YotoError("This podcast has no episodes to play.")
    art = channel.find(it + "image")
    art = (art.get("href") if art is not None else channel.findtext("image/url")) or ""
    return {"kind": "podcast", "title": plain(channel.findtext("title")), "author": plain(channel.findtext(it + "author")),
            "description": plain(channel.findtext("description"))[:600], "trim": False, "feed": feed,
            "cover": art if art.startswith(("https://", "http://")) else None, "tracks": tracks}


def station(url):
    """A radio stream from its address, or from the .pls or .m3u file that points to it."""
    for _ in range(3):
        try:
            with open_public(url, timeout=10) as r:
                kind, name = r.headers.get_content_type(), (r.headers.get("icy-name") or "").encode("latin-1", "replace").decode("utf-8", "replace")
                path = urllib.parse.urlsplit(r.url).path.lower()
                listing = path.endswith((".pls", ".m3u", ".m3u8")) or "mpegurl" in kind or "scpls" in kind
                text = r.read(65536).decode(errors="replace") if listing else ""
        except http.client.HTTPException:
            raise YotoError("That address didn't answer like a radio stream.") from None
        if not listing:
            break
        if "#EXT-X-" in text:
            raise YotoError("That's an HLS stream, which the player can't play. Look for an MP3 or AAC address.")
        found = re.search(r"(?mi)^(?:file\d+=)?(https?://\S+)", text)
        if not found:
            raise YotoError("There's no station address in that file.")
        url = found[1]
    if listing or not kind.startswith(("audio/", "application/ogg")):
        raise YotoError(f"That address gives {kind}, not audio.")
    if "ogg" in kind or "opus" in kind:
        raise YotoError("That's an Ogg stream. Yoto needs MP3 or AAC.")
    host = urllib.parse.urlsplit(url).hostname
    return {"id": url, "title": plain(name) or host, "author": host, "cover": None, "stream": "aac" if "aac" in kind or "mp4" in kind else "mp3"}


def search_radio(query):
    data = json.loads(fetch("https://all.api.radio-browser.info/json/stations/search", {
        "name": query, "limit": 40, "hidebroken": "true", "order": "votes", "reverse": "true"}))
    return {"total": len(data), "items": [{
        "id": s["url_resolved"] or s["url"], "title": s["name"].strip(), "author": s.get("country", ""),
        "cover": s.get("favicon") if (s.get("favicon") or "").startswith("https") else None,
        "stream": "aac" if "AAC" in s.get("codec", "").upper() else "mp3", "bitrate": s.get("bitrate"),
    } for s in data if s.get("codec", "").upper() in ("MP3", "AAC", "AAC+") and not s.get("hls")]}
