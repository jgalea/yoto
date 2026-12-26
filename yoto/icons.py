import base64
import hashlib
import io
import json
import math
import re
import threading

from PIL import Image, ImageDraw, ImageSequence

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


MOTIONS = ("scroll", "orbit", "twinkle", "pulse")
RIM = [(x, 0) for x in range(16)] + [(15, y) for y in range(1, 16)] + [(x, 15) for x in range(14, -1, -1)] + [(0, y) for y in range(14, 0, -1)]


def _digits(draw, n, colour, dx=0, dy=0):
    text = str(n)
    scale = 2 if len(text) < 3 else 1
    width = len(text) * 3 * scale + (len(text) - 1) * scale
    x0, y0 = (16 - width) // 2, (16 - 5 * scale) // 2
    for i, char in enumerate(text):
        for y, row in enumerate(GLYPHS[char]):
            for x, on in enumerate(row):
                if on == "1":
                    left, top = x0 + (i * 4 + x) * scale + dx, y0 + y * scale + dy
                    draw.rectangle([left, top, left + scale - 1, top + scale - 1], fill=colour)


def number(n):
    """A 16x16 tile with the track number, drawn pixel by pixel so it stays sharp on the player."""
    image = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
    draw, colour = ImageDraw.Draw(image), COLOURS[(n - 1) % len(COLOURS)]
    _digits(draw, n, colour)
    draw.line([(2, 15), (13, 15)], fill=colour)
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def moving(n, motion):
    """The track number over a moving background, as a 16x16 GIF."""
    if motion not in MOTIONS:
        raise api.YotoError("That isn't one of the moving icons.")
    rgb = tuple(int(COLOURS[(n - 1) % len(COLOURS)][i:i + 2], 16) for i in (1, 3, 5))
    shade = lambda f: tuple(int(c * f) for c in rgb)
    frames = []
    for f in range(12):
        image = Image.new("RGB", (16, 16), shade(0.18))
        draw = ImageDraw.Draw(image)
        if motion == "scroll":
            for x in range(16):
                for y in range(16):
                    if (x + y + f) % 6 < 3:
                        image.putpixel((x, y), shade(0.38))
        elif motion == "orbit":
            for dot in range(4):
                for tail, light in enumerate((1, 0.6, 0.35)):
                    image.putpixel(RIM[(dot * 15 + f * 15 // 12 - tail) % 60], shade(light))
        elif motion == "twinkle":
            for i, spot in enumerate(((1, 1), (14, 2), (2, 14), (13, 13), (7, 0), (8, 15))):
                image.putpixel(spot, shade(1 if (f // 2 + i) % 3 == 0 else 0.3))
        else:
            draw.rectangle([0, 0, 15, 15], fill=shade(0.28 + 0.16 * math.sin(f * math.tau / 12)))
        for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
            _digits(draw, n, (0, 0, 0), dx, dy)
        _digits(draw, n, (255, 255, 255))
        frames.append(image)
    return _gif(frames, [120] * len(frames), 0)


def _gif(frames, times, loop):
    out = io.BytesIO()
    more = {} if loop is None else {"loop": loop}
    frames[0].save(out, "GIF", save_all=True, append_images=frames[1:], duration=times, disposal=2, **more)
    return out.getvalue()


def own(data):
    """Any picture as a 16x16 icon. A GIF keeps its frames and timing."""
    if len(data) > 20_000_000:
        raise api.YotoError("That picture is too big. Use one under 20 MB.")
    try:
        image = Image.open(io.BytesIO(data))
        if image.width * image.height > 40_000_000:
            raise api.YotoError("That picture is too big.")
        count = getattr(image, "n_frames", 1)
        if count > 300:
            raise api.YotoError("That GIF has too many frames. Use one with 300 or fewer.")
        if image.width * image.height * count > 200_000_000:
            raise api.YotoError("That GIF is too big. Use a smaller one.")
        if count > 1 and image.format == "GIF" and image.size == (16, 16):
            return data
        frames, times, loop = [], [], image.info.get("loop")
        for frame in ImageSequence.Iterator(image):
            times.append(frame.info.get("duration") or 100)
            frame = frame.convert("RGBA")
            # Shrunk before it's centred, so a long thin picture never becomes a huge square.
            size = max(frame.size)
            width, height = (max(1, round(side * 16 / size)) for side in frame.size)
            frame = frame.resize((width, height), Image.Resampling.NEAREST if size % 16 == 0 and size <= 128 else Image.Resampling.LANCZOS)
            square = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
            square.paste(frame, ((16 - width) // 2, (16 - height) // 2))
            frames.append(square)
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        raise api.YotoError("That isn't a picture this can read. PNG, JPEG, GIF and WebP work.") from None
    if len(frames) > 1:
        return _gif(frames, times, loop)
    out = io.BytesIO()
    frames[0].save(out, "PNG")
    return out.getvalue()


def ready(data, name):
    """Send an icon to Yoto, and give the page its id and a picture to show."""
    kind = "gif" if data[:4] == b"GIF8" else "png"
    return {"mediaId": upload(data, name), "url": f"data:image/{kind};base64,{base64.b64encode(data).decode()}"}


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
