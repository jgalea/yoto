import base64
import json
import os
import subprocess
import threading
from pathlib import Path

CONFIG = Path(os.environ.get("YOTO_CONFIG", "~/.config/yoto")).expanduser()
CACHE = Path(os.environ.get("YOTO_CACHE", "~/.cache/yoto")).expanduser()
SERVICE = os.environ.get("YOTO_KEYCHAIN", "yoto-tool")


def write_atomic(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}")
    temp.write_bytes(text if isinstance(text, bytes) else text.encode())
    temp.replace(path)


def config():
    try:
        return json.loads((CONFIG / "config.json").read_text())
    except FileNotFoundError:
        return {}


def save_config(**values):
    write_atomic(CONFIG / "config.json", json.dumps(config() | values, indent=2))


def load_tokens():
    r = subprocess.run(
        ["security", "find-generic-password", "-a", "tokens", "-s", SERVICE, "-w"],
        capture_output=True, text=True,
    )
    if r.returncode:
        return None
    return json.loads(base64.b64decode(r.stdout.strip()))


def save_tokens(tokens):
    # Fed on stdin so the tokens never appear in the process list.
    blob = base64.b64encode(json.dumps(tokens).encode()).decode()
    subprocess.run(
        ["security", "-i"],
        input=f"add-generic-password -U -a tokens -s {SERVICE} -w {blob}\n",
        text=True, capture_output=True, check=True,
    )
    if load_tokens() != tokens:
        raise RuntimeError("The Keychain didn't store the Yoto sign-in correctly.")


def clear_tokens():
    subprocess.run(["security", "delete-generic-password", "-a", "tokens", "-s", SERVICE], capture_output=True)
