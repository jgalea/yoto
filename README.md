<h1 align="center">Yoto</h1>

<p align="center">
  <a href="#install"><img alt="Docs" src="https://img.shields.io/badge/DOCS-SETUP-F5A623?style=for-the-badge"></a>
  <a href="https://rebelcode.com"><img alt="Built by RebelCode" src="https://img.shields.io/badge/BUILT%20BY-REBELCODE-8A2BE2?style=for-the-badge"></a>
</p>

<p align="center"><strong>Make Yoto playlists and control your player from a Mac.</strong></p>

An unofficial local web app and command-line tool.

- Free LibriVox audiobooks, with the spoken announcements at the start and end of each chapter cut off
- Your own files: an M4B splits at its chapter markers, a long MP3 at its pauses, a folder becomes one playlist. Or choose: one track, parts of a set length, silences of a set length, or a JSON file of chapter times
- Save the chapters to a folder instead of sending them, one book or a whole shelf
- Read a book aloud into the app: one track a page, the page's number on the player, and an optional chime when it's time to turn. Volume is evened out and dead air cut. Voice notes from someone else can be added as pages
- Audio from finished YouTube videos up to 5 hours long (requires `yt-dlp`)
- Podcasts and radio stations as streaming playlists, found by name or pasted as an address, with a refresh that keeps as many episodes as you want
- Icons matched from Yoto's own set by track title, still or moving pixel numbers, or your own pictures and GIFs
- Rename, reorder and delete playlists; set volume limits, night mode, sleep timer and what the right-hand button plays

## Install

Needs `uv`, `ffmpeg`, and `whisper-cli` with a ggml model for cutting announcements.

```bash
uv sync
source .venv/bin/activate
```

Create a Public Client at [dashboard.yoto.dev](https://dashboard.yoto.dev) with the callback `http://127.0.0.1:8787/callback` and these scopes ticked: `user:content:manage`, `family:library:view`, `family:devices:manage`, `family:devices:control` and `offline_access`. Yoto refuses the sign-in if one is missing. Then:

```bash
yoto setup <client-id>
yoto login
```

## Use

```bash
yoto app                                  # the app, at http://127.0.0.1:8790
yoto search peter rabbit
yoto add <id from search> --tracks 1-3
yoto add ~/Audiobooks/book.m4b
yoto add https://example.com/feed.xml --episodes 10
yoto add ~/Audiobooks/long.mp3 --by gaps:3 --cover cover.jpg --icons ~/icons
yoto add https://example.com/live.pls --radio
yoto split ~/Audiobooks --each --to ~/Split --bitrate 64
yoto library
yoto player --max-volume 10 --night-volume 6
yoto play "Peter Rabbit"
yoto shortcuts day once "Peter Rabbit"    # right-hand button, no card in
```

`--by` takes `whole`, `minutes:10`, `gaps:3` (seconds of silence) or a JSON file like `[{"title": "Chapter 1", "start": "0:05:42", "end": "0:38:17"}]`.

`--json` before the command gives machine-readable output, and `yoto add --dry-run` shows what would be sent.

To link a Make Your Own card, open the playlist in the Yoto phone app, tap **Link to a Card** and follow the prompts.

The sign-in is kept in the macOS Keychain (service `yoto-tool`). Books read aloud are kept in `~/.config/yoto/recordings`, and a removed one stays there for 30 days. Before an edit or delete, the playlist's data is saved to `~/.config/yoto/backups`.

## Tests

`tests/run.sh` runs against a stand-in for Yoto's servers. `tests/demo.py 8791` runs the app against it.

## Optional audiobook search

This integration requires Transmission and a separate `books` executable on your PATH that supports `audio`, `audio-get` and `audio-files` with JSON output. Use recordings you have permission to download.

```bash
yoto search --kind audio "Pride and Prejudice"
yoto download 1
```

Numbers refer to the latest audiobook search for 30 minutes. The download prints a preview command with a permanent transfer ID. Run it once the audio finishes downloading. Remove `--dry-run` to add the playlist. Keep the transfer in Transmission until import finishes.
