import json
import re
import subprocess
from pathlib import Path

from . import audio, sources
from .api import YotoError


def books(*args):
    try:
        result = subprocess.run(["books", *args, "--json"], capture_output=True, text=True, timeout=35)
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


def search(query):
    response = books("audio", query, "--limit", "24")
    errors = [f"{key}: {value['error']}" for key, value in response["sources"].items() if not value["ok"]]
    if errors and not response["results"]:
        raise YotoError(", ".join(errors))
    return {"items": [{"title": row["title"], "source": row["source"], "size": row.get("size"),
                       "seeders": row["seeders"], "id": n}
                      for n, row in enumerate(response["results"], 1)], "errors": errors}


def plan(identifier):
    if not re.fullmatch("[a-fA-F0-9]{40}", identifier):
        raise YotoError("Use the audiobook ID printed by yoto download.")
    transfer = books("audio-files", identifier)
    if transfer["percentDone"] < 1 or not transfer["files"]:
        raise YotoError(transfer["errorString"] or f"Still downloading ({transfer['percentDone']:.0%}).")
    root = Path(transfer["downloadDir"]).resolve()
    paths = []
    for item in transfer["files"]:
        name = Path(item["name"])
        if name.suffix.lower() not in audio.AUDIO:
            continue
        path = (root / name).resolve()
        if name.is_absolute() or ".." in name.parts or not path.is_relative_to(root) or not path.is_file():
            raise YotoError("Missing or invalid audiobook file.")
        if item["bytesCompleted"] != item["length"] or path.stat().st_size != item["length"]:
            raise YotoError("Incomplete audiobook file.")
        paths.append(path)
    if not paths:
        raise YotoError("The download contains no supported audio.")
    return sources.files(paths)
