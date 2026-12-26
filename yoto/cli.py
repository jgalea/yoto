import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from . import api, audio, audiobooks, icons, jobs, live, sources, store, youtube

PORT = int(os.environ.get("YOTO_PORT", "8790"))


def clock(s):
    s = round(s or 0)
    return f"{s // 3600}h {s % 3600 // 60:02}m" if s >= 3600 else f"{s // 60}m {s % 60:02}s"


def show(data, as_json, lines):
    print(json.dumps(data, indent=2, ensure_ascii=False) if as_json else "\n".join(lines) or "Nothing found.")


def pick_card(text):
    cards = api.playlists()
    exact = [c for c in cards if text in (c["cardId"], c["title"])]
    found = exact or [c for c in cards if text.lower() in c["title"].lower()]
    if len(found) != 1:
        raise api.YotoError(f"No playlist matches '{text}'." if not found else
                            "More than one matches: " + ", ".join(f"{c['title']} ({c['cardId']})" for c in found))
    return found[0]


def pick_player(name=None):
    players = [d for d in api.devices() if not name or name.lower() in d["name"].lower() or name == d["deviceId"]]
    if len(players) != 1:
        raise api.YotoError("No player found." if not players else
                            "Which player? Use --player with one of: " + ", ".join(d["name"] for d in players))
    return players[0]


def follow(job):
    job.start()
    last = {}
    while job.state == "working":
        for i, s in enumerate(job.steps):
            if last.get(i) != s["state"] and s["state"] not in ("waiting",):
                note = f" (cut {s['trimmed']}s of notices)" if s["state"] == "done" and s.get("trimmed") else ""
                print(f"  {i + 1:>3}/{len(job.steps)} {s['state']:<11} {s['title']}{note}", file=sys.stderr)
                last[i] = s["state"]
        time.sleep(0.3)
    if job.state != "done":
        raise api.YotoError(job.error or job.state)
    return job


def how(by):
    """--by as the splitting to use, and the chapter times when it names a file."""
    if not by or not by.lower().endswith(".json"):
        return by, None
    try:
        return "times", json.loads(Path(by).expanduser().read_text())
    except (OSError, ValueError):
        raise api.YotoError(f"{by} isn't a JSON file this can read.") from None


def running():
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=1) as r:
            return r.read() == b"yoto-tool"
    except OSError:
        return False


def main(argv=None):
    p = argparse.ArgumentParser(prog="yoto", description="Put audiobooks, podcasts and radio on Yoto cards.")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="command")
    add = lambda name, text: sub.add_parser(name, help=text, description=text)
    add("app", "open the app in the browser")
    add("serve", "run the app without opening it")
    add("setup", "save the client ID from dashboard.yoto.dev").add_argument("client_id")
    add("login", "sign in to Yoto")
    add("my-channel", "allow videos from your own YouTube channel").add_argument("url")
    add("logout", "forget the sign-in")
    c = add("search", "find free audiobooks, podcasts or radio")
    c.add_argument("query", nargs="*")
    c.add_argument("--kind", choices=["books", "audio", "podcasts", "radio"], default="books")
    c.add_argument("--language", choices=[*sources.LANGUAGES, "any"], default="english")
    c = add("download", "queue a numbered audiobook in Transmission")
    c.add_argument("number", type=int)
    c = add("add", "make a playlist from a LibriVox book, podcast feed, YouTube link, audio files or a folder")
    c.add_argument("source", nargs="+")
    c.add_argument("--title")
    c.add_argument("--tracks", help="only these tracks, for example 1,3-5")
    c.add_argument("--episodes", type=int, default=30)
    c.add_argument("--keep-notices", action="store_true", help="leave the LibriVox announcements in")
    c.add_argument("--dry-run", action="store_true", help="show what would be sent")
    c.add_argument("--cover", help="a picture for the cover")
    c.add_argument("--icons", help="a folder of pictures, matched to tracks by the number in their names")
    c.add_argument("--moving", choices=[*icons.MOTIONS, "mix"], help="moving number icons")
    c.add_argument("--radio", action="store_true", help="the address is a radio stream, .pls or .m3u")
    c.add_argument("--oldest-first", action="store_true", help="reverse a podcast's order")
    c.add_argument("--direct", action="store_true", help="skip a podcast's tracking redirects")
    by_help = "whole, gaps:3 (seconds of silence), minutes:10, or a JSON file of chapter times"
    c.add_argument("--by", metavar="HOW", help="how to split one long file: " + by_help)
    c = add("split", "split audiobooks into chapter files in a folder, without sending them")
    c.add_argument("source", nargs="+", help="files, or a folder with --each")
    c.add_argument("--each", action="store_true", help="treat every file as its own book")
    c.add_argument("--to", default=".", help="where to put the folders")
    c.add_argument("--by", metavar="HOW", help=by_help)
    c.add_argument("--bitrate", type=int, choices=[32, 48, 64, 96, 128, 192], help="re-encode as mono AAC; left out, the audio is copied as it is")
    c.add_argument("--stereo", action="store_true", help="keep stereo when re-encoding")
    add("library", "list your playlists")
    for name, text in (("show", "list a playlist's tracks"), ("refresh", "load a podcast's newest episodes")):
        c = add(name, text)
        c.add_argument("playlist")
        if name == "refresh":
            c.add_argument("--keep", type=int, metavar="1-100", help="how many episodes to keep")
    c = add("rename", "rename a playlist")
    c.add_argument("playlist")
    c.add_argument("title")
    c = add("delete", "delete a playlist")
    c.add_argument("playlist")
    c.add_argument("--yes", action="store_true")
    c = add("player", "show the player, or change its settings")
    c.add_argument("--player")
    c.add_argument("--max-volume", type=int, metavar="0-16")
    c.add_argument("--night-volume", type=int, metavar="0-16")
    c.add_argument("--day-starts", metavar="HH:MM")
    c.add_argument("--night-starts", metavar="HH:MM")
    c = add("shortcuts", "show or set what the right-hand button plays with no card in")
    c.add_argument("mode", nargs="?", choices=["day", "night"])
    c.add_argument("press", nargs="?", choices=api.PRESSES)
    c.add_argument("playlist", nargs="?", help="a playlist, or daily or radio for Yoto's own")
    c.add_argument("--player")
    for name, text, arg in (("play", "play a playlist on the player", "playlist"), ("volume", "set the volume, 0-100", "level"),
                            ("sleep", "stop after this many minutes, 0 to cancel", "minutes")):
        c = add(name, text)
        c.add_argument(arg, type=str if arg == "playlist" else int)
        c.add_argument("--player")
    for name in ("pause", "resume", "stop"):
        add(name, f"{name} the player").add_argument("--player")
    a = p.parse_args(argv)
    try:
        run(a)
    except (api.YotoError, audio.AudioError) as e:
        sys.exit(f"yoto: {e}")
    except KeyboardInterrupt:
        sys.exit(130)


def run(a):
    if a.cmd == "setup":
        store.save_config(client_id=a.client_id)
        print("Saved. Next: yoto login")
    elif a.cmd == "login":
        login = api.Login()
        print("Finish signing in in your browser.")
        subprocess.run(["open", login.url])
        login.done.wait()
        if login.error:
            raise api.YotoError(login.error)
        print("Signed in.")
    elif a.cmd == "logout":
        store.clear_tokens()
        print("Signed out.")
    elif a.cmd == "serve":
        from . import server
        server.serve(PORT)
    elif a.cmd == "app":
        if not running():
            subprocess.Popen([sys.executable, "-m", "yoto", "serve"], start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for _ in range(50):
                if running():
                    break
                time.sleep(0.1)
            else:
                raise api.YotoError(f"The app didn't start. Is something else using port {PORT}?")
        subprocess.run(["open", f"http://127.0.0.1:{PORT}/"])
    elif a.cmd == "download":
        result = audiobooks.books("audio-get", str(a.number))
        source = "audio:" + result["hash"]
        show({"source": source, **result}, a.json, [result["label"], f"Preview when complete: yoto add {source} --dry-run"])
    elif a.cmd == "my-channel":
        print(f"Videos on {youtube.add_channel(a.url)} can be added now.")
    elif a.cmd == "search":
        q = " ".join(a.query)
        if a.kind != "books" and not q:
            raise api.YotoError("Say what to search for.")
        if a.kind == "audio":
            r = audiobooks.search(q)
            if not a.json:
                for error in r["errors"]:
                    print(error, file=sys.stderr)
            return show(r, a.json, [f"{i['id']}. {i['title']} ({i['source']}, {i['size'] or 'size unknown'}, {i['seeders']} seeds)"
                                    for i in r["items"]])
        r = {"books": lambda: sources.search_books(q, a.language), "podcasts": lambda: sources.search_podcasts(q),
             "radio": lambda: sources.search_radio(q)}[a.kind]()
        show(r, a.json, [f"{i['title']}, {i['author']}" + (f", read by {i['reader']}" if i.get("reader") else "")
                         + (f" ({clock(i['duration'])})" if i.get("duration") else "") + f"\n    {i['id']}" for i in r["items"]])
    elif a.cmd == "add":
        s = a.source[0]
        local = [os.path.exists(os.path.expanduser(x)) for x in a.source]
        if all(local):
            plan = sources.files(a.source, *how(a.by))
        elif len(a.source) > 1:
            raise api.YotoError(f"Can't find {a.source[local.index(False)]}.")
        elif youtube.video_id(s):
            plan = youtube.plan(s, store.CACHE / "uploads" / ("youtube" + youtube.video_id(s).encode().hex()))
        elif s.startswith("audio:"):
            plan = audiobooks.plan(s[6:])
        elif a.radio:
            found = sources.station(s)
            plan = {"kind": "radio", "title": found["title"], "author": "", "tracks": [
                {"title": found["title"], "src": found["id"], "stream": found["stream"], "duration": 0, "size": 0}]}
        elif s.startswith("http") and "archive.org/" not in s:
            plan = sources.podcast(s, a.episodes)
        else:
            plan = sources.book(s)
        if a.title:
            plan["title"] = a.title
        if a.cover:
            picture = Path(a.cover).expanduser().resolve()
            if not audio.cover(picture):
                raise api.YotoError(f"{a.cover} isn't a picture this can read.")
            plan |= {"cover": f"embedded:{picture}"}
        if a.oldest_first:
            plan["tracks"].reverse()
        plan["direct"] = a.direct
        if a.keep_notices:
            plan["trim"] = False
        if a.tracks:
            wanted = set()
            for part in a.tracks.split(","):
                lo, _, hi = part.partition("-")
                wanted |= set(range(int(lo), int(hi or lo) + 1))
            plan["tracks"] = [t for i, t in enumerate(plan["tracks"], 1) if i in wanted]
        if a.dry_run:
            show(plan, a.json, [f"{plan['title']}, {plan['author']}"] +
                 [f"  {i:>3} {clock(t['duration']):>8}  {t['title']}" for i, t in enumerate(plan["tracks"], 1)])
            return
        api.access_token()
        if a.moving:
            kinds = icons.MOTIONS if a.moving == "mix" else (a.moving,)
            for n, t in enumerate(plan["tracks"], 1):
                t["icon"] = icons.upload(icons.moving(n, kinds[n % len(kinds)]), f"number-{n}")
        if a.icons:
            pictures = {int(m[1]): f for f in sorted(Path(a.icons).expanduser().iterdir())
                        if f.suffix.lower() in (".png", ".jpg", ".jpeg", ".gif", ".webp") and (m := re.search(r"(\d+)\D*$", f.stem))}
            matched = [(t, pictures[n]) for n, t in enumerate(plan["tracks"], 1) if n in pictures]
            if not matched:
                raise api.YotoError("No picture there has a track's number in its name, like 01.png.")
            for t, f in matched:
                t["icon"] = icons.upload(icons.own(f.read_bytes()), f"icon-{f.stem}")
        job = follow(jobs.Job(plan))
        show(job.view(), a.json, [f"Added to your Yoto library: {c['title']} ({c['cardId']})" for c in job.cards]
             + ["To put it on a card: Yoto phone app, open the playlist, Link to a card."])
    elif a.cmd == "split":
        groups = [a.source]
        if a.each:
            found = [Path(s).expanduser() for s in a.source]
            groups = [[f] for s in found for f in (sorted(x for x in s.rglob("*") if x.suffix.lower() in audio.AUDIO and not x.name.startswith("."))
                                                   if s.is_dir() else [s])
                      if not (f.parent / "chapters.json").exists()]
            if not groups:
                raise api.YotoError("No audio files there.")
        done, failed = [], []
        for group in groups:
            try:
                plan = sources.files(group, *how(a.by))
                done.append(follow(jobs.Job(plan | {"export": {"to": a.to, "bitrate": a.bitrate, "channels": None if a.stereo else 1}})))
            except (api.YotoError, audio.AudioError) as e:
                if len(groups) == 1:
                    raise
                failed.append(f"{Path(group[0]).name}: {e}")
        show([j.view() for j in done], a.json, [f"{j.folder} ({len(list(j.folder.glob('[0-9]*')))} tracks)" for j in done])
        if failed:
            raise api.YotoError(f"{len(failed)} of {len(groups)} books failed.\n  " + "\n  ".join(failed))
    elif a.cmd == "library":
        cards = api.playlists()
        show(cards, a.json, [f"{c['cardId']}  {c['title']}  {clock(((c.get('metadata') or {}).get('media') or {}).get('duration'))}" for c in cards])
    elif a.cmd == "show":
        card = api.playlist(pick_card(a.playlist)["cardId"])
        show(card, a.json, [card["title"]] + [f"  {i:>3}  {c['title']}" for i, c in enumerate(card["content"]["chapters"], 1)])
    elif a.cmd == "refresh":
        job = follow(jobs.refresh_podcast(pick_card(a.playlist)["cardId"], a.keep))
        print(f"Updated {job.title} with {len(job.steps)} episodes.")
    elif a.cmd == "rename":
        card = pick_card(a.playlist)
        print(f"Renamed to {api.edit_playlist(card['cardId'], a.title)['title']}")
    elif a.cmd == "delete":
        card = pick_card(a.playlist)
        if not a.yes:
            raise api.YotoError(f"This deletes '{card['title']}' for good, and any card linked to it stops working. Add --yes to do it.")
        api.delete_playlist(card["cardId"])
        print(f"Deleted {card['title']}.")
    elif a.cmd == "player":
        d = pick_player(a.player)
        changes = {}
        for value, key in ((a.max_volume, "maxVolumeLimit"), (a.night_volume, "nightMaxVolumeLimit")):
            if value is not None:
                if not 0 <= value <= 16:
                    raise api.YotoError("Volume limits go from 0 to 16.")
                changes[key] = str(value)
        for value, key in ((a.day_starts, "dayTime"), (a.night_starts, "nightTime")):
            if value:
                changes[key] = value
        full = api.update_device(d["deviceId"], changes) if changes else api.device(d["deviceId"])
        cfg, st = full["config"], (live.status(d["deviceId"]) if d["online"] else None) or {}
        battery = st.get("batteryLevel")
        show({"name": d["name"], "online": d["online"], "config": cfg, "status": st}, a.json, [
            f"{d['name']}: {'online' if d['online'] else 'offline'}" + (f", battery {battery}%, volume {st.get('userVolume')}%" if battery is not None else ""),
            f"  Volume limit: {cfg.get('maxVolumeLimit')} of 16 by day, {cfg.get('nightMaxVolumeLimit')} of 16 at night",
            f"  Day starts {cfg.get('dayTime')}, night starts {cfg.get('nightTime')}"])
    elif a.cmd == "shortcuts":
        d = pick_player(a.player)
        if a.playlist:
            target = a.playlist.lower() if a.playlist.lower() in api.BUILT_IN else pick_card(a.playlist)["cardId"]
            now = api.set_shortcut(d["deviceId"], a.mode, a.press, target)
        elif a.mode or a.press:
            raise api.YotoError('Say what it should play, for example: yoto shortcuts day once "Peter Rabbit"')
        else:
            now = api.shortcuts(d["deviceId"])
        names = {"daily": "Yoto Daily", "radio": "Yoto Radio"} | {c["cardId"]: c["title"] for c in api.playlists()}
        show(now, a.json, [f"{mode.capitalize():6} {press:6} {names.get(target, target or 'nothing')}"
                           for mode, slots in now.items() for press, target in slots.items()])
    else:
        d = pick_player(a.player)
        body = {}
        if a.cmd == "play":
            body = {"uri": f"https://yoto.io/{pick_card(a.playlist)['cardId']}"}
        elif a.cmd == "volume":
            body = {"volume": max(0, min(100, a.level))}
        elif a.cmd == "sleep":
            body = {"seconds": max(0, a.minutes) * 60}
        api.command(d["deviceId"], a.cmd, body)
        print(f"Sent to {d['name']}." + ("" if d["online"] else " It's offline, so nothing will happen until it reconnects."))
