import argparse
import base64
import http.client
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image, ImageSequence

TMP = tempfile.TemporaryDirectory()
os.environ |= {"YOTO_CONFIG": TMP.name + "/config", "YOTO_CACHE": TMP.name + "/cache",
               "YOTO_KEYCHAIN": f"yoto-test-{os.getpid()}", "YOTO_CALLBACK_PORT": "18787"}
sys.path.insert(0, str(Path(__file__).parent))
from fake_yoto import Fake  # noqa: E402

FAKE = Fake()
os.environ |= {"YOTO_API": FAKE.url, "YOTO_LOGIN": FAKE.url, "YOTO_BROKER": ""}
from yoto import api, audio, cli, icons, jobs, recordings, server, sources, store, youtube  # noqa: E402


def sign_in():
    store.save_tokens({"access_token": FAKE.valid, "refresh_token": FAKE.refresh, "expires_at": time.time() + 3600})


def tone(path, *pattern, extra=()):
    """pattern alternates seconds of tone and seconds of silence."""
    parts = [f"sine=f=300:d={s}" if i % 2 == 0 else f"anullsrc=r=44100:cl=mono:d={s}" for i, s in enumerate(pattern)]
    inputs = [x for p in parts for x in ("-f", "lavfi", "-t", str(pattern[parts.index(p)] if 0 else 9999), "-i", p)]
    chain = "".join(f"[{i}:a]atrim=0:{s}[a{i}];" for i, s in enumerate(pattern))
    chain += "".join(f"[a{i}]" for i in range(len(parts))) + f"concat=n={len(parts)}:v=0:a=1"
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", *inputs, *extra, "-filter_complex", chain, "-b:a", "32k", str(path)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return path


def finish(job):
    job.start()
    for _ in range(600):
        if job.state != "working":
            return job
        time.sleep(0.05)
    raise AssertionError("job hung")


class Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        store.save_config(client_id="test")
        cls.dir = Path(TMP.name)
        cls.song = tone(cls.dir / "The Rabbit.mp3", 30)
        cls.other = tone(cls.dir / "Second.mp3", 20)

    @classmethod
    def tearDownClass(cls):
        store.clear_tokens()

    def setUp(self):
        sign_in()
        FAKE.cards.clear()
        FAKE.audio.clear()
        FAKE.log.clear()
        FAKE.fail_uploads = 0

    def test_tokens_round_trip_long(self):
        big = {"access_token": "x" * 2500, "refresh_token": "y" * 200, "expires_at": 1.5}
        store.save_tokens(big)
        self.assertEqual(store.load_tokens(), big)

    def take(self, volume, *pattern):
        """A take the way a browser sends it: Opus in WebM, with no length written in it."""
        path = self.dir / f"take-{time.time_ns()}.webm"
        tone(self.dir / "take.wav", *pattern)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(self.dir / "take.wav"), "-af", f"volume={volume}dB", "-c:a", "libopus", str(path)], check=True)
        return path

    def test_take_is_cleaned(self):
        for volume in (-26, 0):
            raw = self.take(volume, 0.05, 1.5, 4, 2, 0.05)
            length = audio.voice(raw, self.dir / "clean.m4a")
            self.assertAlmostEqual(length, 4.7, delta=0.3)
            self.assertAlmostEqual(audio.loudness(self.dir / "clean.m4a"), -18, delta=1.5)
        with self.assertRaisesRegex(audio.AudioError, "Nothing could be heard"):
            audio.voice(self.take(-90, 3), self.dir / "silent.m4a")

    def test_read_aloud(self):
        book = server.post("/api/recording", {"title": "Tiger", "reader": "Dad"})
        key = book["id"]
        for seconds in (3, 4, 5):
            book = recordings.add(key, self.take(0, seconds))
        self.assertEqual([p["title"] for p in book["pages"]], ["Page 1", "Page 2", "Page 3"])
        first, second, third = book["pages"]
        again = recordings.add(key, self.take(0, 6), second["take"])
        self.assertEqual([again["pages"][i]["take"] == p["take"] for i, p in enumerate(book["pages"])], [True, False, True])
        with self.assertRaises(audio.AudioError):
            recordings.add(key, self.take(-90, 3))
        self.assertEqual(len(recordings.view(key)["pages"]), 3)

        order = [third["take"], first["take"]]
        self.assertEqual([p["take"] for p in server.post("/api/recording", {"id": key, "pages": [{"take": t} for t in order]})["pages"]], order)
        with self.assertRaises(api.YotoError):
            server.post("/api/recording", {"id": key, "pages": [{"take": "../../secret"}]})

        plan = server.check_plan(server.get("/api/recording/plan", {"id": key}))
        self.assertGreater(plan["tracks"][0]["duration"], third["duration"] + 2)
        self.assertAlmostEqual(plan["tracks"][1]["duration"], first["duration"], delta=0.1)
        with mock.patch("yoto.icons.suggest", side_effect=AssertionError("pages show their numbers")):
            job = finish(jobs.Job(plan))
        self.assertEqual((job.state, job.error), ("done", None))
        card = next(iter(FAKE.cards.values()))
        self.assertEqual([c["title"] for c in card["content"]["chapters"]], ["Page 1", "Page 2"])
        self.assertEqual(card["metadata"]["author"], "Read by Dad")

        server.post("/api/recording/remove", {"id": key})
        self.assertNotIn(key, [b["id"] for b in recordings.everything()])
        self.assertEqual(len(server.post("/api/recording/restore", {"id": key})["pages"]), 2)
        for bad in ("../uploads", "", "f" * 12):
            with self.assertRaises(api.YotoError):
                recordings.view(bad)

    def test_login_flow(self):
        store.clear_tokens()
        login = api.Login()
        state = login.url.split("state=")[1]
        bad, _ = api.http("GET", f"{api.REDIRECT}?code=abc&state=wrong")
        self.assertEqual(bad, 404)
        ok, page = api.http("GET", f"{api.REDIRECT}?code=abc&state={state}")
        self.assertTrue(login.done.wait(3))
        self.assertIn(b"signed in", page)
        self.assertIsNone(login.error)
        self.assertEqual(api.playlists(), [])

    def test_expired_token_refreshes_once_across_threads(self):
        store.save_tokens({"access_token": "old", "refresh_token": FAKE.refresh, "expires_at": 0})
        errors = []

        def go():
            try:
                api.playlists()
            except Exception as e:
                errors.append(e)
        threads = [threading.Thread(target=go) for _ in range(6)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(errors, [])
        self.assertEqual(sum(p == "/oauth/token" for _, p, _ in FAKE.log), 1)

    def test_rejected_token_refreshes(self):
        store.save_tokens({"access_token": "revoked", "refresh_token": FAKE.refresh, "expires_at": time.time() + 999})
        self.assertEqual(api.playlists(), [])

    def test_dead_refresh_token_asks_for_sign_in(self):
        store.save_tokens({"access_token": "x", "refresh_token": "dead", "expires_at": 0})
        with self.assertRaises(api.SignInNeeded):
            api.playlists()

    def test_web_audiobook(self):
        key = "a" * 40
        body = {"id": key}
        size = self.song.stat().st_size
        info = {"percentDone": 1, "errorString": "", "downloadDir": str(self.dir),
                "files": [{"name": self.song.name, "length": size, "bytesCompleted": size}]}
        with mock.patch("yoto.audiobooks.books") as books:
            with self.assertRaises(api.YotoError):
                server.post("/api/audiobooks/preview", body)
            with self.assertRaises(api.YotoError):
                server.post("/api/audiobooks/search", {"query": "-h"})
            books.assert_not_called()
            books.return_value = {"label": "Recording", "hash": key}
            server.post("/api/audiobooks/download", body)
            books.assert_called_once_with("audio-get", "hash:" + key, web=True)
            self.assertEqual(server.get("/api/audiobooks", {}), {key: "Recording"})
            books.return_value = info
            self.assertTrue(server.post("/api/audiobooks/status", body)["ready"])
            plan = server.post("/api/audiobooks/preview", body)
            self.assertEqual(len(plan["tracks"]), 1)
            staged = server.inside_uploads(plan["tracks"][0]["src"])
            self.assertNotEqual(staged, self.song)
            self.assertEqual(staged.read_bytes(), self.song.read_bytes())
            server.post("/api/audiobooks/hide", body)
            self.assertEqual(server.get("/api/audiobooks", {}), {})

    def test_audiobook_transfer(self):
        from yoto import audiobooks
        def entry(path):
            size = path.stat().st_size
            return {"name": path.name, "length": size, "bytesCompleted": size}
        files = [entry(self.song), entry(self.other), {"name": "cover.jpg"}]
        transfer = {"downloadDir": str(self.dir), "percentDone": 1, "files": files, "errorString": ""}
        with mock.patch.object(audiobooks, "books", return_value=transfer):
            plan = audiobooks.plan("a" * 40)
            self.assertEqual([round(t["duration"]) for t in plan["tracks"]], [20, 30])
            transfer["percentDone"] = 0.4
            with self.assertRaisesRegex(api.YotoError, "40%"):
                audiobooks.plan("a" * 40)
            transfer["percentDone"] = 1
            link = self.dir / "alias.mp3"
            link.symlink_to(self.song)
            files[0] = entry(link)
            with self.assertRaisesRegex(api.YotoError, "invalid"):
                audiobooks.plan("a" * 40)
            files[0] = entry(self.song)
            files[0]["bytesCompleted"] = 0
            with self.assertRaisesRegex(api.YotoError, "Incomplete"):
                audiobooks.plan("a" * 40)
            files[0]["name"] = "../outside.mp3"
            with self.assertRaisesRegex(api.YotoError, "invalid"):
                audiobooks.plan("a" * 40)

    def test_files_to_playlist(self):
        plan = sources.files([self.song, self.other])
        self.assertEqual(len(plan["tracks"]), 2)
        job = finish(jobs.Job(plan | {"title": "Mine"}))
        self.assertEqual(job.state, "done", job.error)
        card = FAKE.cards[job.cards[0]["cardId"]]
        self.assertEqual([c["title"] for c in card["content"]["chapters"]], ["Second", "The Rabbit"])
        self.assertEqual(card["content"]["chapters"][1]["display"]["icon16x16"], "yoto:#" + "R" * 43)
        self.assertEqual(len(FAKE.audio), 2)
        self.assertFalse(job.dir.exists())

    def test_failed_upload_then_retry_sends_only_the_rest(self):
        FAKE.fail_uploads = 1
        job = finish(jobs.Job(sources.files([self.song, self.other])))
        self.assertEqual(job.state, "failed")
        self.assertEqual(FAKE.cards, {})
        before = sum(m == "PUT" for m, _, _ in FAKE.log)
        finish(job)
        self.assertEqual(job.state, "done", job.error)
        self.assertEqual(sum(m == "PUT" for m, _, _ in FAKE.log) - before, 1)
        self.assertEqual(len(FAKE.cards), 1)

    def test_chapters_from_m4b(self):
        meta = self.dir / "meta.txt"
        meta.write_text(";FFMETADATA1\ntitle=Big Book\nartist=Ann\n" + "".join(
            f"[CHAPTER]\nTIMEBASE=1/1\nSTART={a}\nEND={b}\ntitle={t}\n" for a, b, t in ((0, 12, "One"), (12, 30, "Two"))))
        book = self.dir / "book.m4b"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", self.song, "-i", meta, "-map", "0:a", "-map_metadata", "1",
                        "-c:a", "aac", "-f", "mp4", book], check=True)
        plan = sources.files([book])
        self.assertEqual((plan["title"], plan["author"], [t["title"] for t in plan["tracks"]]), ("Big Book", "Ann", ["One", "Two"]))
        out = audio.cut(book, self.dir / "c", 12, 30)
        self.assertAlmostEqual(audio.probe(out)["duration"], 18, delta=0.3)

    def test_protected_and_broken_files_are_refused(self):
        (self.dir / "x.aax").write_bytes(b"nope")
        (self.dir / "y.mp3").write_bytes(b"nope")
        with self.assertRaisesRegex(audio.AudioError, "copy-protected"):
            sources.files([self.dir / "x.aax"])
        with self.assertRaisesRegex(audio.AudioError, "readable"):
            sources.files([self.dir / "y.mp3"])

    def test_long_file_splits_at_pauses(self):
        long = tone(self.dir / "long.mp3", 580, 2, 640, 2, 500)
        plan = sources.files([long])
        self.assertEqual(len(plan["tracks"]), 3)
        self.assertAlmostEqual(plan["tracks"][0]["end"], 581, delta=1.5)
        self.assertAlmostEqual(plan["tracks"][1]["end"], 1223, delta=1.5)

    def test_track_over_an_hour_is_split(self):
        parts = audio.fit_tracks(self.song, [{"title": "A", "start": 0, "end": 7300}])
        self.assertEqual(len(parts), 3)
        self.assertTrue(all(p["end"] - p["start"] < 3600 for p in parts))
        self.assertEqual((parts[0]["start"], parts[-1]["end"]), (0, 7300))

    def test_card_limits(self):
        self.assertEqual([len(c) for c in jobs.split_cards([{"size": 1}] * 230)], [100, 100, 30])
        self.assertEqual([len(c) for c in jobs.split_cards([{"size": 200_000_000}] * 5)], [2, 2, 1])

    def test_big_playlist_becomes_numbered_cards(self):
        tracks = [{"title": f"Station {i}", "src": "https://example.com/a", "stream": "mp3"} for i in range(101)]
        job = finish(jobs.Job({"kind": "radio", "title": "Lots", "tracks": tracks}))
        self.assertEqual(job.state, "done", job.error)
        self.assertEqual([c["title"] for c in job.cards], ["Lots (1 of 2)", "Lots (2 of 2)"])

    def test_edit_keeps_untouched_data_and_backs_up(self):
        job = finish(jobs.Job(sources.files([self.song, self.other])))
        cid = job.cards[0]["cardId"]
        FAKE.cards[cid]["content"]["config"] = {"resumeTimeout": 5}
        api.edit_playlist(cid, "New", [{"key": "02", "title": "Renamed"}, {"key": "01"}])
        card = FAKE.cards[cid]
        self.assertEqual([c["title"] for c in card["content"]["chapters"]], ["Renamed", "Second"])
        self.assertEqual(card["content"]["config"], {"resumeTimeout": 5})
        self.assertEqual(len(list((store.CONFIG / "backups").glob(f"{cid}-*.json"))), 1)
        with self.assertRaises(api.YotoError):
            api.edit_playlist(cid, chapters=[])
        with self.assertRaises(api.YotoError):
            api.edit_playlist(cid, chapters=[{"key": "99"}])

    def test_player_settings_keep_the_rest(self):
        before = dict(FAKE.config)
        api.update_device("dev1", {"maxVolumeLimit": "9"})
        self.assertEqual(FAKE.config, before | {"maxVolumeLimit": "9"})
        with self.assertRaises(api.YotoError):
            api.update_device("dev1", {"volumeLevel": "x"})

    def test_shortcut_changes_one_press_only(self):
        job = finish(jobs.Job({"title": "Rabbit", "tracks": sources.files([self.song])["tracks"]}))
        cid = job.view()["cards"][0]["id"]
        self.assertEqual(api.shortcuts("dev1"), {"day": {"once": "daily", "twice": "radio"}, "night": {"once": "daily", "twice": "radio"}})
        night = FAKE.shortcuts["modes"]["night"]
        saved = api.set_shortcut("dev1", "day", "twice", cid)
        self.assertEqual(saved["day"], {"once": "daily", "twice": cid})
        self.assertEqual(FAKE.shortcuts["modes"]["day"]["content"][1], {"cmd": "track-play", "params": {"card": cid, "chapter": "01", "track": "01"}})
        self.assertEqual(FAKE.shortcuts["modes"]["night"], night)
        self.assertEqual(api.set_shortcut("dev1", "night", "once", "radio")["night"]["once"], "radio")
        self.assertEqual(FAKE.shortcuts["modes"]["night"]["content"][0]["params"]["chapter"], "radio-night")
        with self.assertRaises(api.YotoError):
            api.set_shortcut("dev1", "noon", "once", "daily")
        with self.assertRaises(api.YotoError):
            api.set_shortcut("dev1", "day", "once", "zzzzz")

    def test_youtube_accepts_any_channel_and_license(self):
        tools = Path(TMP.name) / "bin"
        tools.mkdir(exist_ok=True)
        about = {"title": "A story", "channel": "Reader", "channel_id": "UCreader", "duration": 3, "license": None}
        fake = tools / "yt-dlp"
        fake.write_text(f"""#!{sys.executable}
import shutil, sys
if "-J" in sys.argv: print(open({str(tools / 'about.json')!r}).read())
else: shutil.copy({str(tools / 'a.m4a')!r}, sys.argv[sys.argv.index("-o") + 1].replace("%(id)s.%(ext)s", "abcdefghijk.m4a"))
""")
        fake.chmod(0o755)
        tone(tools / "a.m4a", 3)
        folder = server.UPLOADS / "youtubetest1"
        link = "https://youtu.be/abcdefghijk?si=x"
        with mock.patch.dict(os.environ, {"PATH": f"{tools}:{os.environ['PATH']}"}):
            def ask(**more):
                (tools / "about.json").write_text(json.dumps(about | more))
                return youtube.plan(link, folder)
            for metadata in ({}, {"license": "Standard YouTube License", "channel_id": "UCother"},
                             {"license": "Creative Commons Attribution license (reuse allowed)"}):
                made = ask(**metadata)
                self.assertEqual((made["title"], made["author"], len(made["tracks"])), ("A story", "Reader", 1))
                server.check_plan(made)
            for metadata in ({"is_live": True}, {"duration": 18001}, {"duration": None}):
                with self.assertRaisesRegex(api.YotoError, "Only finished"):
                    ask(**metadata)
        for bad in ("https://example.com/watch?v=abcdefghijk", "https://youtube.com.evil.example/watch?v=abcdefghijk", "--exec=x", "https://www.youtube.com/watch?v=short"):
            self.assertIsNone(youtube.video_id(bad))
        self.assertEqual(youtube.video_id("https://www.youtube.com/watch?list=a&v=abcdefghijk&t=3"), "abcdefghijk")

    def test_icons_from_pictures_and_moving_numbers(self):
        def picture(kind, size, frames=1):
            shots = [Image.new("RGB", size, (40 * i, 90, 200)) for i in range(frames)]
            out = io.BytesIO()
            shots[0].save(out, kind, **({"save_all": True, "append_images": shots[1:], "duration": [200, 300, 400][:frames], "loop": 0} if frames > 1 else {}))
            return out.getvalue()
        flat = Image.open(io.BytesIO(icons.own(picture("JPEG", (300, 200)))))
        self.assertEqual((flat.format, flat.size, flat.getpixel((8, 0))[3] < 32, flat.getpixel((8, 8))[3]), ("PNG", (16, 16), True, 255))
        small = picture("GIF", (16, 16), 3)
        self.assertEqual(icons.own(small), small)
        big = Image.open(io.BytesIO(icons.own(picture("GIF", (64, 64), 3))))
        times = [f.info["duration"] for f in ImageSequence.Iterator(big)]
        self.assertEqual((big.size, times, big.info["loop"]), ((16, 16), [200, 300, 400], 0))
        for bad in (b"not a picture", b"GIF89a\x10\x00\x10\x00"):
            with self.assertRaises(api.YotoError):
                icons.own(bad)
        for motion in icons.MOTIONS:
            moving = Image.open(io.BytesIO(icons.moving(12, motion)))
            different = {f.convert("RGB").tobytes() for f in ImageSequence.Iterator(moving)}
            self.assertEqual(moving.size, (16, 16))
            self.assertGreater(len(different), 2, motion)
        made = server.post("/api/moving", {"motion": "mix", "count": 5})
        self.assertEqual(len({m["mediaId"] for m in made}), 5)
        self.assertTrue(all(m["url"].startswith("data:image/gif") for m in made))
        self.assertRegex(server.post("/api/icon", {"data": base64.b64encode(picture("PNG", (40, 40))).decode()})["mediaId"], r"^[\w-]{43}$")

    def test_long_thin_picture_stays_small(self):
        out = io.BytesIO()
        Image.new("RGB", (4000, 2), "red").save(out, "PNG")
        with mock.patch.object(icons.Image, "new", wraps=Image.new) as made:
            icon = Image.open(io.BytesIO(icons.own(out.getvalue())))
        self.assertEqual((icon.size, {c.args[1] for c in made.call_args_list}), ((16, 16), {(16, 16)}))
        self.assertEqual([icon.getpixel((8, y))[3] for y in (0, 7, 15)], [0, 255, 0])
        shots = [Image.new("P", (2000, 2000), i) for i in range(60)]
        out = io.BytesIO()
        shots[0].save(out, "GIF", save_all=True, append_images=shots[1:], duration=100)
        with self.assertRaisesRegex(api.YotoError, "too big"):
            icons.own(out.getvalue())

    def test_splitting_choices(self):
        book = tone(self.dir / "gaps.mp3", 30, 3, 30, 1, 40)
        ends = lambda how, times=None: [round(t["end"]) for t in sources.files([book], how, times)["tracks"]]
        self.assertEqual(ends("gaps:2"), [32, 104])
        self.assertEqual(ends("gaps:0.8"), [32, 64, 104])
        self.assertEqual(ends("whole"), [104])
        self.assertEqual(len(ends("minutes:1")), 2)
        times = [{"title": "One", "start": "0:00:00", "end": "0:00:30"}, {"title": "Two", "start_ms": 30000, "end_ms": 60500}, {"title": "Three", "start": "1:10"}]
        self.assertEqual(ends("times", times), [30, 60, 104])
        self.assertEqual(sources.files([book], "times", {"chapters": times})["tracks"][2]["start"], 70)
        for bad in ([], "x", [1], [{"title": "a"}], [{"start": "9:00"}], [{"start": "nan"}], [{"start": 5, "end": 2}], [{"start": -1}]):
            with self.assertRaises(audio.AudioError, msg=str(bad)):
                sources.files([book], "times", bad)
        for bad in ("gaps:0", "gaps:nan", "minutes:900", "other", "gaps"):
            with self.assertRaises(audio.AudioError, msg=bad):
                sources.files([book], bad)

    def test_save_as_files(self):
        out = self.dir / "saved"
        plan = sources.files([self.song, self.other]) | {"title": "../My: book"}
        plan["tracks"][0]["title"] = "../../a/b"
        for want in ("My book", "My book 2"):
            job = finish(jobs.Job(plan | {"export": {"to": str(out), "bitrate": None}}))
            self.assertEqual(job.state, "done", job.error)
            self.assertEqual(job.folder, out / want)
        names = sorted(f.name for f in job.folder.iterdir())
        self.assertEqual((len(names), names[-1]), (3, "chapters.json"))
        self.assertTrue(all(".." not in n and n[:2].isdigit() for n in names[:2]), names)
        again = json.loads((job.folder / "chapters.json").read_text())
        self.assertEqual([round(c["end_ms"] / 1000) for c in again], [round(t["end"]) for t in plan["tracks"]])
        small = finish(jobs.Job(plan | {"export": {"to": str(out), "bitrate": 32}}))
        self.assertEqual({f.suffix for f in small.folder.glob("0*")}, {".m4a"})
        self.assertFalse(FAKE.cards)
        sent = server.post("/api/send", {**self.uploaded(), "export": {"to": "/tmp/elsewhere"}})
        self.assertIsNone(finish(jobs.JOBS[sent["id"]]).folder)

    def uploaded(self):
        folder = server.UPLOADS / "exporttest1"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "a.mp3").write_bytes(self.other.read_bytes())
        return sources.files([folder / "a.mp3"])

    def test_own_cover_and_split_need_an_upload(self):
        plan = self.uploaded()
        picture = Path(plan["tracks"][0]["src"]).with_name("c.png")
        Image.new("RGB", (400, 400), "red").save(picture)
        job = finish(jobs.Job(server.check_plan(plan | {"cover": f"embedded:{picture}"})))
        self.assertTrue(job.cover_url)
        self.assertIsNotNone(server.post("/api/split", {"src": plan["tracks"][0]["src"], "how": "whole"}))
        with self.assertRaisesRegex(api.YotoError, "Choose the file again"):
            server.post("/api/split", {"src": str(self.song), "how": "whole"})

    def test_station_addresses(self):
        def answer(kind, body=b"", url="https://radio.example/live"):
            r = mock.MagicMock(url=url)
            r.__enter__.return_value = r
            r.headers = http.client.HTTPMessage()
            r.headers["Content-Type"] = kind
            r.headers["icy-name"] = "Kids FM"
            r.read.return_value = body
            return r
        def ask(*answers):
            with mock.patch.object(sources, "open_public", side_effect=answers) as opened:
                return sources.station("https://radio.example/x"), opened.call_args[0][0]
        found, _ = ask(answer("audio/mpeg"))
        self.assertEqual((found["title"], found["stream"]), ("Kids FM", "mp3"))
        found, last = ask(answer("audio/x-scpls", b"[playlist]\nFile1=http://s.example/a\nTitle1=x"), answer("audio/aacp"))
        self.assertEqual((found["id"], last, found["stream"]), ("http://s.example/a", "http://s.example/a", "aac"))
        found, last = ask(answer("text/plain", b"#EXTM3U\nhttps://s.example/b\n", "https://radio.example/a.m3u"), answer("audio/mpeg"))
        self.assertEqual(last, "https://s.example/b")
        for bad in ([answer("text/html")], [answer("audio/ogg")], [answer("application/vnd.apple.mpegurl", b"#EXTM3U\n#EXT-X-VERSION:3")],
                    [answer("audio/x-scpls", b"nothing")], [answer("audio/x-scpls", b"File1=http://loop.example/a")] * 3):
            with self.assertRaises(api.YotoError):
                ask(*bad)

    def test_split_every_book_in_a_folder(self):
        shelf, out = self.dir / "shelf", self.dir / "shelf-out"
        (shelf / "deep").mkdir(parents=True)
        (shelf / "a.mp3").write_bytes(self.song.read_bytes())
        (shelf / "deep" / "b.mp3").write_bytes(self.other.read_bytes())
        (shelf / "broken.mp3").write_bytes(b"nope")
        with self.assertRaisesRegex(api.YotoError, "1 of 3 books failed(?s:.*)broken.mp3"), mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            cli.run(argparse.Namespace(cmd="split", source=[str(shelf)], each=True, to=str(out), by=None, bitrate=None, stereo=False, json=True))
        self.assertEqual(len(list(out.glob("*/chapters.json"))), 2)

    def test_podcast_keep_and_direct(self):
        feed = {"tracks": [{"title": f"E{i}", "src": "https://track.example/e", "stream": "mp3", "duration": 5, "size": 1} for i in range(3)], "title": "P", "feed": "https://f.example/x", "kind": "podcast"}
        with mock.patch.object(sources, "open_public") as opened:
            opened.return_value.__enter__.return_value.url = "https://real.example/e.mp3"
            job = finish(jobs.Job(feed | {"direct": True}))
        card = FAKE.cards[job.view()["cards"][0]["id"]]
        self.assertEqual(card["content"]["chapters"][0]["tracks"][0]["trackUrl"], "https://real.example/e.mp3")
        for keep, want in ((7, 7), (900, 100), (None, 3)):
            with mock.patch.object(sources, "podcast", return_value=feed) as asked:
                jobs.refresh_podcast(card["cardId"], keep)
            self.assertEqual(asked.call_args[0][1], want)

    def test_new_try_reuses_the_download(self):
        url = "https://archive.org/download/x/again.mp3"
        plan = {"title": "Again", "tracks": [{"title": "One", "src": url}]}
        opened = mock.MagicMock()
        opened.__enter__.return_value = opened
        opened.headers = {"Content-Length": str(self.song.stat().st_size)}
        opened.read = self.song.open("rb").read
        with mock.patch.object(sources, "open_public", return_value=opened) as reach:
            with mock.patch.object(icons, "upload", side_effect=api.YotoError("no")):
                self.assertEqual(finish(jobs.Job(plan)).state, "failed")
            job = finish(jobs.Job(plan))
            self.assertEqual((job.state, job.error, reach.call_count), ("done", None, 1))
        self.assertFalse(jobs.downloaded(url).exists())

    def test_icon_is_sent_bare(self):
        self.assertEqual(len(api.upload_icon(icons.number(7), "number-7")), 43)
        with self.assertRaisesRegex(api.YotoError, "binary image"):
            api.upload_icon(b"--form" + icons.number(7), "number-7")

    def test_downloads_only_from_the_archive(self):
        job = jobs.Job({"title": "x", "tracks": [{"title": "t", "src": "http://169.254.169.254/x.mp3"}]})
        self.assertEqual(finish(job).state, "failed")
        self.assertIn("Internet Archive", job.error)

    def test_page_cannot_reach_files_or_addresses_it_should_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            secret = tone(Path(tmp) / "private.mp3", 3)
            session = server.UPLOADS / "abcdefgh1234"
            session.mkdir(parents=True, exist_ok=True)
            mine = tone(session / "mine.mp3", 3)
            (session / "link.mp3").symlink_to(secret)
            plan = lambda src, **more: {"title": "x", "tracks": [{"title": "t", "src": str(src)}]} | more
            server.check_plan(plan(mine, cover=f"embedded:{mine}"))
            server.check_plan(plan("https://archive.org/x.mp3", cover="https://archive.org/x.jpg"))
            for bad in (plan(secret), plan(session / "link.mp3"), plan(f"{session}/../../../private.mp3"), plan("concat:/etc/hosts"),
                        plan(mine, cover=str(secret)), plan(mine, cover=f"embedded:{secret}"), plan(mine, cover="file:///etc/hosts")):
                with self.assertRaises(api.YotoError):
                    server.check_plan(bad)

    def test_fetch_refuses_private_addresses(self):
        port = FAKE.url.rsplit(":", 1)[1]
        for url in (FAKE.url, f"http://localhost:{port}/r.png"):
            with self.assertRaisesRegex(api.YotoError, "private network"):
                sources.fetch(url)
        with self.assertRaises(api.YotoError):
            sources.fetch("file:///etc/hosts")

    def test_redirect_cannot_leave_the_web(self):
        reached = []
        trap = socket.create_server(("127.0.0.1", 0))
        trap.settimeout(3)
        def wait():
            try:
                trap.accept()[0].close()
                reached.append(True)
            except OSError:
                pass
        threading.Thread(target=wait, daemon=True).start()
        class Redirect(server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", f"ftp://127.0.0.1:{trap.getsockname()[1]}/x")
                self.send_header("Content-Length", "0")
                self.end_headers()
        web = server.ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
        threading.Thread(target=web.serve_forever, daemon=True).start()
        with mock.patch.object(sources, "_public"), self.assertRaises(api.YotoError):
            sources.open_public(f"http://127.0.0.1:{web.server_port}/", timeout=3)
        time.sleep(0.2)
        self.assertEqual(reached, [])
        web.shutdown()
        trap.close()

    def test_feed_cannot_name_a_local_cover(self):
        for cover, kept in (("/etc/hosts", None), ("embedded:/etc/hosts", None), ("https://example.com/a.jpg", "https://example.com/a.jpg")):
            feed = f'<rss xmlns:i="http://www.itunes.com/dtds/podcast-1.0.dtd"><channel><title>x</title><i:image href="{cover}"/><item><title>e</title><enclosure url="https://example.com/e.mp3"/></item></channel></rss>'
            with mock.patch.object(sources, "fetch", return_value=feed.encode()):
                self.assertEqual(sources.podcast("https://example.com/feed")["cover"], kept)

    def test_other_sites_are_refused(self):
        web = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=web.serve_forever, daemon=True).start()
        def ask(path, method="GET", **headers):
            c = http.client.HTTPConnection("127.0.0.1", web.server_port, timeout=5)
            c.request(method, path, headers={k.replace("_", "-"): v for k, v in headers.items()})
            return c.getresponse().status
        self.assertEqual(ask("/"), 200)
        self.assertEqual(ask("/api/state", X_Yoto="1"), 200)
        self.assertEqual(ask("/api/state"), 403)
        self.assertEqual(ask("/api/podcast?feed=http://192.168.1.1/"), 403)
        self.assertEqual(ask("/api/logout", "POST"), 403)
        self.assertEqual(ask("/api/state", X_Yoto="1", Host="evil.example"), 403)
        self.assertEqual(ask("/audio?src=/etc/hosts"), 404)
        web.shutdown()

    def test_number_icons_are_distinct_16px(self):
        made = {icons.number(n) for n in (*range(1, 100), 100)}
        self.assertEqual(len(made), 100)
        self.assertEqual(icons.suggest("The Tale of Tom Kitten")["title"], "Kitten")
        self.assertIsNone(icons.suggest("The Animal"))

    def test_command_line(self):
        env = os.environ | {"PYTHONPATH": str(Path(__file__).parent.parent)}
        run = lambda *a: subprocess.run([sys.executable, "-m", "yoto", *map(str, a)], capture_output=True, text=True, env=env)
        r = run("add", self.song, "--title", "CLI")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("CLI", run("library").stdout)
        self.assertIn("--yes", run("delete", "CLI").stderr)
        self.assertEqual(len(FAKE.cards), 1)
        self.assertEqual(run("delete", "CLI", "--yes").returncode, 0)
        self.assertEqual(FAKE.cards, {})
        self.assertIn("8 of 16", run("player", "--max-volume", 8).stdout)
        self.assertIn("Yoto Radio", run("shortcuts", "day", "once", "radio").stdout)
        self.assertEqual(run("volume", 30).returncode, 0)
        self.assertEqual(json.loads(FAKE.log[-1][2]), {"volume": 30})

    def test_cover_fits_the_card(self):
        square = Image.new("RGB", (500, 500), "red")
        square.paste((0, 0, 255), (100, 100, 400, 400))
        card = jobs.card_face(square)
        self.assertEqual(card.size, jobs.CARD_FACE)
        top = (1011 - 638) * 2 // 5
        self.assertEqual([card.getpixel(p) for p in ((5, 5), (5, top + 5), (319, top + 319), (5, 1005))], [(255, 0, 0)] * 2 + [(0, 0, 255), (255, 0, 0)])
        tall = Image.new("RGB", (638, 1011))
        self.assertIs(jobs.card_face(tall), tall)

    def test_book_covers_and_shelves(self):
        big = io.BytesIO()
        Image.new("RGB", (900, 900), "red").save(big, "JPEG")
        listing = {"files": [{"name": "x_thumb.jpg", "size": "9"}, {"name": "cover one.jpg", "size": "500"}]}
        asked = []

        def fetch(url, params=None):
            asked.append(url)
            if "/metadata/" in url:
                return json.dumps({"files": []} if url.endswith("bare") else listing).encode()
            return big.getvalue()

        def wait(name):
            for _ in range(100):
                if (got := sources.artwork(name)) is not None:
                    return got
                time.sleep(0.02)

        with mock.patch.object(sources, "fetch", fetch):
            self.assertIsNone(sources.artwork("some_book"))
            self.assertEqual(Image.open(io.BytesIO(wait("some_book"))).size, (640, 640))
            self.assertIn("cover%20one.jpg", asked[-1])
            self.assertEqual(wait("bare"), b"")
            seen = len(asked)
            self.assertEqual(sources.artwork("../../etc/passwd"), b"")
            sources.artwork("some_book")
            self.assertEqual(len(asked), seen)
        found = [{"identifier": i, "title": "Babys Own Aesop" if "aesop_" in i else f"{i} (version 2)", "creator": "A"} for ids in sources.SHELVES.values() for i in ids if i != "heidi_solo_librivox"]
        with mock.patch.object(sources, "fetch", lambda *a: json.dumps({"response": {"numFound": len(found), "docs": found}}).encode()):
            shelves = sources.shelves()
        items = {b["id"]: b for s in shelves for b in s["items"]}
        self.assertEqual([s["title"] for s in shelves], list(sources.SHELVES))
        self.assertNotIn("heidi_solo_librivox", items)
        self.assertEqual(items["babys_own_aesop_librivox"]["title"], "Baby's Own Aesop")
        self.assertEqual(items["wizard_of_oz"]["title"], "wizard_of_oz")
        self.assertTrue(all(b["about"] for b in shelves[0]["items"]))
        with mock.patch.object(sources, "fetch", side_effect=AssertionError):
            self.assertEqual(sources.shelves(), shelves)


if __name__ == "__main__":
    unittest.main()
