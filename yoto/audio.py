import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

AUDIO = {".mp3", ".m4a", ".m4b", ".aac", ".wav", ".flac", ".ogg", ".opus", ".aiff", ".aif", ".mp4", ".aax", ".aaxc"}
MAX_TRACK = 3600
MODELS = [
    "~/.voicemode/services/whisper/models/ggml-base.bin",
    "~/.voicemode/services/whisper/models/ggml-small.bin",
    "~/.cache/whisper-cpp/ggml-large-v3-turbo.bin",
]
VOX = r"\blib\w{0,4}[\s-]?v[ao]x"
NOTICE = re.compile(VOX + r"|public domain|domaine public|dom[ií]nio p[uú]blico?|\bvolunteer\b", re.I)
VOX = re.compile(VOX, re.I)
OUTRO = re.compile(VOX.pattern + r"|public domain|^\W*(the )?end of\b", re.I)


CREDIT = re.compile(r"^\W*(this |by\b|recording|recorded|reading by|read by)|\b(read|reading|recorded|recording) by\b|\.(com|org|net)\b", re.I)

UNFINISHED = re.compile(r"\b(by|reading|recorded|recording)\W*$", re.I)


class AudioError(Exception):
    pass


def run(*args):
    return subprocess.run([str(a) for a in args], capture_output=True, text=True, errors="replace",
                          stdin=subprocess.DEVNULL)


def only(path):
    # A file can name other files or web addresses inside it. ffmpeg must open this one and nothing online.
    return ["-protocol_whitelist", "file", "-i", f"file:{path}"]


def probe(path):
    name = Path(path).name
    r = run("ffprobe", "-v", "error", "-show_format", "-show_streams", "-show_chapters", "-of", "json", *only(path))
    data = json.loads(r.stdout or "{}")
    audio = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), None)
    if Path(path).suffix.lower() in (".aax", ".aaxc") or (audio and audio.get("codec_tag_string") in ("drms", "aavd")):
        raise AudioError(f"{name} is copy-protected, so it can't go on a card.")
    if r.returncode or not audio or not float(data["format"].get("duration", 0)):
        raise AudioError(f"{name} isn't a readable audio file.")
    tags = {k.lower(): v for k, v in (data["format"].get("tags") or {}).items()}
    return {
        "duration": float(data["format"]["duration"]), "codec": audio["codec_name"],
        "title": tags.get("title"), "album": tags.get("album"),
        "author": tags.get("album_artist") or tags.get("artist"), "track": tags.get("track"),
        "chapters": [{"title": (c.get("tags") or {}).get("title") or f"Chapter {i}",
                      "start": float(c["start_time"]), "end": float(c["end_time"])}
                     for i, c in enumerate(data.get("chapters", []), 1)],
    }


def silences(path, start=0, length=None, minimum=0.35):
    args = ["ffmpeg", "-hide_banner", "-nostats", "-ss", start]
    if length:
        args += ["-t", length]
    r = run(*args, *only(path), "-vn", "-af", f"silencedetect=n=-35dB:d={minimum}", "-f", "null", "-")
    found, begin = [], None
    for kind, value in re.findall(r"silence_(start|end): (-?[\d.]+)", r.stderr):
        if kind == "start":
            begin = max(0.0, float(value))
        elif begin is not None:
            found.append((start + begin, start + float(value)))
            begin = None
    return found


def chapters_from_silence(path, duration, target=600):
    """Break a file with no chapter markers at its longest pauses, about every ten minutes."""
    pauses = silences(path, minimum=0.8)
    edges = [0.0]
    while duration - edges[-1] > target * 1.5:
        near = [p for p in pauses if edges[-1] + target * 0.5 < p[0] < edges[-1] + target * 1.5]
        best = max(near, key=lambda p: p[1] - p[0]) if near else None
        edges.append(sum(best) / 2 if best else edges[-1] + target)
    edges.append(duration)
    return [{"title": f"Part {i}", "start": a, "end": b} for i, (a, b) in enumerate(zip(edges, edges[1:]), 1)]


def fit_tracks(path, chapters):
    """Yoto caps a track at an hour, so split longer chapters at a pause."""
    out = []
    for c in chapters:
        length = c["end"] - c["start"]
        if length <= MAX_TRACK - 60:
            out.append(c)
            continue
        parts = int(length // (MAX_TRACK - 300)) + 1
        edges = [c["start"]]
        for n in range(1, parts):
            want = c["start"] + n * length / parts
            pauses = silences(path, max(0, want - 60), 120)
            edges.append(sum(max(pauses, key=lambda p: p[1] - p[0])) / 2 if pauses else want)
        edges.append(c["end"])
        out += [{"title": f"{c['title']} ({i} of {parts})", "start": a, "end": b}
                for i, (a, b) in enumerate(zip(edges, edges[1:]), 1)]
    return out


def model():
    return next((p for p in map(os.path.expanduser, MODELS) if os.path.exists(p)), None)


def transcribe(path, start, length):
    if not model():
        return []
    with tempfile.TemporaryDirectory() as tmp:
        run("ffmpeg", "-v", "error", "-y", "-ss", start, "-t", length, *only(path),
            "-vn", "-ar", 16000, "-ac", 1, f"{tmp}/a.wav")
        run("whisper-cli", "-m", model(), "-f", f"{tmp}/a.wav", "-l", "auto", "-oj", "-of", f"{tmp}/out", "-np")
        try:
            data = json.loads(Path(f"{tmp}/out.json").read_text(errors="replace"))
        except FileNotFoundError:
            return []
    return [(start + s["offsets"]["from"] / 1000, start + s["offsets"]["to"] / 1000, s["text"].strip())
            for s in data["transcription"]]


def notice_end(path, duration):
    """When the opening LibriVox notice and reader credit stop, or None. Whisper can skip the
    notice when handed a long clip, so listen in short ones and carry on where each stops."""
    after, unfinished = None, False
    for _ in range(4):
        at = after or 0
        said = transcribe(path, at, min(20, duration - at))
        last = -1
        if after is None:
            if not any(VOX.search(t) for _, _, t in said):
                return None
            last = max(i for i, s in enumerate(said) if NOTICE.search(s[2]))
            unfinished = UNFINISHED.search(said[last][2])
        while last + 1 < len(said) and (unfinished or CREDIT.search(said[last + 1][2])):
            last += 1
            unfinished = UNFINISHED.search(said[last][2])
        if last < 0:
            break
        after = said[last][1]
        if after < at + 17:
            break
    return after


def spoken_notices(path, duration):
    """Where the LibriVox announcement ends at the front and begins at the back."""
    begin, end = 0.0, duration
    if duration < 60:
        return begin, end
    after = notice_end(path, duration)
    if after:
        gaps = [p for p in silences(path, 0, after + 6) if p[1] > after - 1.2 and p[0] < after + 3]
        # The pause closest to where the notice stops, keeping a short breath before the story.
        begin = max(0.0, min(gaps, key=lambda p: abs(p[0] - after))[1] - 0.3) if gaps else after
    tail = max(begin, duration - 25)
    marks = [a for a, _, t in transcribe(path, tail, duration - tail) if OUTRO.search(t)]
    if marks:
        gaps = [p for p in silences(path, max(0, marks[0] - 4), 8) if p[0] < marks[0] + 1.2]
        end = min(gaps, key=lambda p: abs(p[1] - marks[0]))[0] + 0.4 if gaps else marks[0]
    return begin, end


def cut(src, dest_base, start, end, small=False):
    """Copy the audio untouched when Yoto takes the format; otherwise make a small AAC."""
    codec = probe(src)["codec"]
    copy = codec in ("mp3", "aac") and not small
    dest = Path(f"{dest_base}{'.mp3' if copy and codec == 'mp3' else '.m4a'}")
    encode = ["-c:a", "copy"] if copy else ["-c:a", "aac", "-b:a", "64k", "-ac", "1"]
    r = run("ffmpeg", "-v", "error", "-y", "-ss", f"{start:.3f}", "-t", f"{end - start:.3f}", *only(src),
            "-map", "0:a:0", "-map_metadata", "-1", "-map_chapters", "-1", *encode, dest)
    if r.returncode or not dest.exists() or abs(probe(dest)["duration"] - (end - start)) > 2:
        raise AudioError(f"Couldn't prepare a track from {Path(src).name}. {r.stderr.strip()[-200:]}")
    return dest


def cover(path):
    r = subprocess.run(["ffmpeg", "-v", "error", *only(path), "-an", "-frames:v", "1", "-c:v", "mjpeg",
                        "-f", "image2pipe", "-"], capture_output=True, stdin=subprocess.DEVNULL)
    return r.stdout or None
