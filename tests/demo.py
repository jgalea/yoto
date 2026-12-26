"""Runs the app against the stand-in Yoto, for looking at it. Usage: demo.py PORT [signed-out]"""
import os
import sys
import tempfile
import time

from fake_yoto import Fake

tmp = tempfile.mkdtemp()
fake = Fake()
os.environ |= {"YOTO_CONFIG": tmp + "/config", "YOTO_CACHE": tmp + "/cache", "YOTO_KEYCHAIN": f"yoto-demo-{os.getpid()}",
               "YOTO_API": fake.url, "YOTO_LOGIN": fake.url, "YOTO_EXPORTS": tmp + "/exports"}
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from yoto import live, server, store  # noqa: E402

live.status = lambda device_id: None if "silent" in sys.argv else {"batteryLevel": 38, "charging": 0, "userVolume": 6}

store.save_config(client_id="demo")
if "signed-out" not in sys.argv:
    store.save_tokens({"access_token": fake.valid, "refresh_token": fake.refresh, "expires_at": time.time() + 86400})
if "empty" not in sys.argv:
    for n, title in enumerate(["The Tale of Peter Rabbit and Others", "Bedtime songs", "A very long playlist name that keeps going so the card has to cope with it properly"]):
        icon = {"icon16x16": "yoto:#" + "R" * 43}
        fake.cards[f"abcd{n}"] = {"cardId": f"abcd{n}", "title": title, "metadata": {"author": "Beatrix Potter", "media": {"duration": 4000 * (n + 1), "fileSize": 9e7}},
            "content": {"chapters": [{"key": f"{i:02}", "title": f"Chapter {i}", "display": icon, "tracks": [{"key": "01", "title": f"Chapter {i}", "type": "audio", "trackUrl": "yoto:#x", "duration": 300 + i, "fileSize": 1e6}]} for i in range(1, 6 + n)]}}
    fake.cards["abcd0"]["metadata"]["feedUrl"] = "https://example.com/feed.xml"
try:
    server.serve(int(sys.argv[1]))
finally:
    store.clear_tokens()
