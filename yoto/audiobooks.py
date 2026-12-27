import json
import os
import re
import shutil
import tempfile
import threading
import subprocess
from pathlib import Path

from . import audio, sources, store
from .api import YotoError


def books(*args, web=False):
    try:
        result = subprocess.run(["books", *args, "--json"], capture_output=True, text=True, timeout=35,
                                env={**os.environ, "YOTO_WEB": "1"} if web else None)
    except FileNotFoundError:
        raise YotoError("Install the books CLI to search audiobooks.") from None
    except subprocess.TimeoutExpired:
        raise YotoError("The books CLI timed out.") from None
    if result.returncode:
        reason = result.stderr.strip().splitlines()
        raise YotoError(reason[0].removeprefix("Error: ") if reason else "The books CLI failed.")
    try:
        return json.loads(result.stdout)
    except ValueError:
        raise YotoError("Unexpected response from The books CLI.") from None


def search(query, web=False):
    if not query.strip() or query.lstrip().startswith("-"):
        raise YotoError("Enter a title or author.")
    response = books("audio", query, "--limit", "24", web=web)
    errors = [f"{key}: {value['error']}" for key, value in response["sources"].items() if not value["ok"]]
    if errors and not response["results"]:
        raise YotoError(", ".join(errors))
    return {"items": [{"title": row["title"], "source": row["source"], "size": row.get("size"),
                       "seeders": row["seeders"], "id": row["id"].split(":")[1].lower() if web else n}
                      for n, row in enumerate(response["results"], 1)], "errors": errors}


def transfer_info(identifier):
    if not re.fullmatch("[a-fA-F0-9]{40}", identifier):
        raise YotoError("Use the audiobook ID printed by yoto download.")
    return books("audio-files", identifier)


def plan(identifier, uploads=None):
    transfer = transfer_info(identifier)
    if transfer["percentDone"] < 1 or not transfer["files"]:
        raise YotoError(transfer["errorString"] or f"Still downloading ({transfer['percentDone']:.0%}).")
    root = Path(transfer["downloadDir"]).resolve()
    paths = []
    for item in transfer["files"]:
        name = Path(item["name"])
        if name.suffix.lower() not in audio.AUDIO:
            continue
        path = (root / name).resolve()
        if name.is_absolute() or ".." in name.parts or path != root / name or not path.is_file():
            raise YotoError("Missing or invalid audiobook file.")
        if item["bytesCompleted"] != item["length"] or path.stat().st_size != item["length"]:
            raise YotoError("Incomplete audiobook file.")
        paths.append(path)
    if not paths:
        raise YotoError("The download contains no supported audio.")
    if uploads is None:
        return sources.files(paths)
    uploads.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(dir=uploads))
    try:
        for path in paths:
            dest = folder / path.relative_to(root)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, dest)
        return sources.files([folder])
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def downloads():
    path = store.CACHE / "audiobooks.json"
    return json.loads(path.read_text()) if path.exists() else {}


_downloads_lock = threading.Lock()


def remember(identifier, label=None):
    with _downloads_lock:
        items = downloads()
        if label is None:
            items.pop(identifier, None)
        else:
            items[identifier] = label
        store.write_atomic(store.CACHE / "audiobooks.json", json.dumps(items))


def queue(identifier):
    if not re.fullmatch("[a-f0-9]{40}", identifier):
        raise YotoError("Choose a recording from the results.")
    result = books("audio-get", "hash:" + identifier, web=True)
    if result["hash"].lower() != identifier:
        raise YotoError("The selected recording changed. Search again.")
    remember(identifier, result["label"])
    return {"id": identifier, "title": result["label"]}
