"""Books read aloud into the app. They stay on this Mac until they are removed."""
import json
import os
import re
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import audio, store
from .api import YotoError

ROOT = Path(os.environ.get("YOTO_RECORDINGS", store.CONFIG / "recordings")).expanduser()
UNITS = ("Page", "Chapter")
_lock = threading.Lock()


def folder(book_id, removed=False):
    path = ROOT / f"{'.removed-' if removed else ''}{book_id}"
    if not re.fullmatch(r"[a-f0-9]{12}", book_id or "") or not (path / "book.json").is_file():
        raise YotoError("That recording is no longer there.")
    return path


def _read(book_id):
    return json.loads((folder(book_id) / "book.json").read_text())


def _write(book_id, book):
    store.write_atomic(ROOT / book_id / "book.json", json.dumps(book | {"updated": time.time()}, indent=2, ensure_ascii=False))


def view(book_id):
    book, home = _read(book_id), folder(book_id)
    pages = [p | {"title": p.get("title") or f"{book['unit']} {n}", "own": bool(p.get("title")),
                  "duration": book["takes"][p["take"]], "src": str(home / f"{p['take']}.m4a")}
             for n, p in enumerate(book["pages"], 1)]
    return {"id": book_id, "title": book["title"], "reader": book["reader"], "unit": book["unit"], "turn": book["turn"],
            "cover": f"embedded:{home / book['cover']}" if book.get("cover") else None, "updated": book["updated"],
            "pages": pages, "duration": sum(p["duration"] for p in pages)}


def everything():
    return sorted((view(f.parent.name) for f in ROOT.glob("[!.]*/book.json")), key=lambda b: -b["updated"])


def create(title, reader="", unit="Page"):
    book_id = uuid.uuid4().hex[:12]
    if unit not in UNITS:
        raise YotoError("Choose pages or chapters.")
    _write(book_id, {"title": (title or "").strip()[:130] or "My book", "reader": (reader or "").strip()[:80], "unit": unit,
                     "turn": unit == "Page", "cover": None, "takes": {}, "pages": []})
    return view(book_id)


def change(book_id, changes, cover=None):
    with _lock:
        book, home = _read(book_id), folder(book_id)
        if "title" in changes:
            book["title"] = changes["title"].strip()[:130] or book["title"]
        if "reader" in changes:
            book["reader"] = changes["reader"].strip()[:80]
        if changes.get("unit") in UNITS:
            book["unit"] = changes["unit"]
        if "turn" in changes:
            book["turn"] = bool(changes["turn"])
        if "pages" in changes:
            pages = [{"take": p["take"], "title": (p.get("title") or "").strip()[:130] or None} for p in changes["pages"]]
            if len({p["take"] for p in pages}) != len(pages) or any(p["take"] not in book["takes"] for p in pages):
                raise YotoError("Those pages don't match this recording. Reload and try again.")
            book["pages"] = pages
        if cover:
            book["cover"] = f"cover-{uuid.uuid4().hex[:8]}{cover.suffix.lower()}"
            shutil.copy(cover, home / book["cover"])
        _write(book_id, book)
    return view(book_id)


def add(book_id, raw, replace=None):
    """Clean one take and put it at the end, or in place of the take it replaces. The untouched take is kept beside it."""
    home, take = folder(book_id), uuid.uuid4().hex[:12]
    try:
        length = audio.voice(raw, home / f"{take}.m4a")
    except audio.AudioError:
        raw.unlink(missing_ok=True)
        raise
    raw.rename(home / f"{take}.original")
    with _lock:
        book = _read(book_id)
        book["takes"][take] = length
        old = next((p for p in book["pages"] if p["take"] == replace), None)
        if old:
            old["take"] = take
        else:
            book["pages"].append({"take": take, "title": None})
        _write(book_id, book)
    return view(book_id)


def plan(book_id):
    book, home = view(book_id), folder(book_id)
    if not book["pages"]:
        raise YotoError("Read at least one page first.")

    def track(item):
        n, page = item
        src, length = Path(page["src"]), page["duration"]
        if book["turn"] and n < len(book["pages"]) - 1:
            src = home / f"{page['take']}-turn.m4a"
            if not src.exists():
                audio.add_turn(page["src"], src)
            length = audio.probe(src)["duration"]
        return {"title": page["title"], "src": str(src), "start": 0, "end": length, "duration": length, "size": src.stat().st_size}

    with ThreadPoolExecutor(4) as pool:
        tracks = list(pool.map(track, enumerate(book["pages"])))
    return {"kind": "recording", "title": book["title"], "author": f"Read by {book['reader']}" if book["reader"] else "",
            "description": "", "cover": book["cover"], "suggested": True, "tracks": tracks}


def remove(book_id):
    gone = ROOT / f".removed-{book_id}"
    folder(book_id).rename(gone)
    os.utime(gone)


def restore(book_id):
    folder(book_id, removed=True).rename(ROOT / book_id)
    return view(book_id)


def tidy(days=30):
    for old in ROOT.glob(".removed-*"):
        if time.time() - old.stat().st_mtime > days * 86400:
            shutil.rmtree(old, ignore_errors=True)
