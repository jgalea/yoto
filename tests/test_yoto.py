import http.client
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

TMP = tempfile.TemporaryDirectory()
os.environ |= {"YOTO_CONFIG": TMP.name + "/config", "YOTO_CACHE": TMP.name + "/cache",
               "YOTO_KEYCHAIN": f"yoto-test-{os.getpid()}", "YOTO_CALLBACK_PORT": "18787"}
sys.path.insert(0, str(Path(__file__).parent))
from fake_yoto import Fake  # noqa: E402

FAKE = Fake()
os.environ |= {"YOTO_API": FAKE.url, "YOTO_LOGIN": FAKE.url, "YOTO_BROKER": ""}
from yoto import api, audio, icons, jobs, server, sources, store, youtube  # noqa: E402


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

    def test_youtube_takes_only_reusable_videos(self):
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
            with self.assertRaisesRegex(api.YotoError, "isn't marked for reuse"):
                ask()
            self.assertFalse(folder.exists())
            made = ask(license="Creative Commons Attribution license (reuse allowed)")
            self.assertEqual((made["title"], made["author"], len(made["tracks"])), ("A story", "Reader", 1))
            server.check_plan(made)
            self.assertEqual(youtube.add_channel("https://www.youtube.com/@reader"), "Reader")
            self.assertEqual(ask()["title"], "A story")
            with self.assertRaisesRegex(api.YotoError, "isn't marked for reuse"):
                ask(channel_id="UCother")
        for bad in ("https://example.com/watch?v=abcdefghijk", "https://youtube.com.evil.example/watch?v=abcdefghijk", "--exec=x", "https://www.youtube.com/watch?v=short"):
            self.assertIsNone(youtube.video_id(bad))
        self.assertEqual(youtube.video_id("https://www.youtube.com/watch?list=a&v=abcdefghijk&t=3"), "abcdefghijk")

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


if __name__ == "__main__":
    unittest.main()
