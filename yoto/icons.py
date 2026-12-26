import hashlib
import io
import json
import re
import threading

from PIL import Image, ImageDraw

from . import api, store

GLYPHS = {
    "0": ["111", "101", "101", "101", "111"], "1": ["010", "110", "010", "010", "111"],
    "2": ["111", "001", "111", "100", "111"], "3": ["111", "001", "111", "001", "111"],
    "4": ["101", "101", "111", "001", "001"], "5": ["111", "100", "111", "001", "111"],
    "6": ["111", "100", "111", "101", "111"], "7": ["111", "001", "010", "010", "010"],
    "8": ["111", "101", "111", "101", "111"], "9": ["111", "101", "111", "001", "111"],
}
COLOURS = ["#ffd23f", "#3ec1d3", "#ff6f59", "#8bd450", "#f49ac2", "#ff9f1c", "#9d8df1", "#5fa8ff"]
STOP = set("the a an and of in to on at by for with from is are was his her their chapter part story tale tales book "
           "section little how who what when where new old one two three first second goes gets comes again "
           "version last end introduction preface".split())


def number(n):
    """A 16x16 tile with the track number, drawn pixel by pixel so it stays sharp on the player."""
    image = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    text, colour = str(n), COLOURS[(n - 1) % len(COLOURS)]
    scale = 2 if len(text) < 3 else 1
    width = len(text) * 3 * scale + (len(text) - 1) * scale
    x0, y0 = (16 - width) // 2, (16 - 5 * scale) // 2
    for i, char in enumerate(text):
        for y, row in enumerate(GLYPHS[char]):
            for x, on in enumerate(row):
                if on == "1":
                    left = x0 + (i * 4 + x) * scale
                    draw.rectangle([left, y0 + y * scale, left + scale - 1, y0 + (y + 1) * scale - 1], fill=colour)
    draw.line([(2, 15), (13, 15)], fill=colour)
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


_lock = threading.Lock()


def upload(png, name):
    ids = store.CACHE / "icon-ids.json"
    key = hashlib.sha256(png).hexdigest()
    with _lock:
        known = json.loads(ids.read_text()) if ids.exists() else {}
        if key not in known:
            known[key] = api.upload_icon(png, name)
            store.write_atomic(ids, json.dumps(known))
        return known[key]


def words(text):
    found = (re.sub(r"['’]s$", "", w) for w in re.findall(r"[a-z'’]+", (text or "").lower()))
    return {w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in found} - STOP - {""}


def search(query, limit=60):
    wanted = words(query)
    scored = []
    for icon in api.public_icons():
        title, tags = words(icon["title"]), words(" ".join(icon.get("publicTags") or []))
        score = 2 * len(wanted & title) + len(wanted & tags)
        if score or not wanted:
            scored.append((score - len(title) * 0.1, icon))
    scored.sort(key=lambda s: -s[0])
    return [i for _, i in scored[:limit]]


def suggest(title):
    """A Yoto icon whose own name appears in the track title, or None."""
    best = [i for i in search(title, 1) if words(i["title"]) and words(i["title"]) <= words(title)]
    return best[0] if best else None
