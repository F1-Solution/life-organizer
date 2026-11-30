# /// script
# requires-python = ">=3.10,<3.13"
# dependencies = ["faster-whisper>=1.0", "rapidocr-onnxruntime>=1.3", "pillow>=10", "requests>=2", "trafilatura>=1.12"]
# ///
"""Add the on-screen text of videos already extracted, reading the originals from FTP instead of downloading them again."""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import extract  # noqa: E402
from ftp_store import FtpStore  # noqa: E402,F401

VIDEO_EXT = (".mp4", ".webm", ".mkv", ".mov")


def reread(cid: str, store: FtpStore) -> int:
    """Append a 'Testo a schermo' section per video of the item; returns how many sections were added."""
    folder = extract.OUT / cid
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    testo = folder / "testo.md"
    body = testo.read_text(encoding="utf-8") if testo.exists() else ""
    added = []
    with tempfile.TemporaryDirectory() as tmp:
        for remote in meta.get("ftp") or []:
            name = remote.rsplit("/", 1)[1].removeprefix(f"{cid}-")
            if not name.lower().endswith(VIDEO_EXT) or f"## Testo a schermo ({name})" in body:
                continue
            local = Path(tmp) / name
            with local.open("wb") as fh:
                store.ftp.retrbinary(f"RETR {remote}", fh.write)
            screen = extract.frames_text(local, extract.duration_of(local))
            if screen:
                added.append(f"## Testo a schermo ({name})\n\n{screen}")
    if added:
        testo.write_text(body + "\n\n" + "\n\n".join(added), encoding="utf-8")
    return len(added)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--ids", type=Path, required=True, help="JSON list of catalog ids")
    a = p.parse_args()
    for i, cid in enumerate(json.loads(a.ids.read_text(encoding="utf-8")), 1):
        store = None
        try:
            store = extract.reconnect()  # Fresh connection per item, waiting out short network drops.
            print(f"[{i}] {cid} +{reread(cid, store)}", flush=True)
        except Exception as exc:  # One unreadable item must not stop the rest.
            print(f"[{i}] {cid} errore {type(exc).__name__}: {exc}", flush=True)
        finally:
            if store:
                store.close()


if __name__ == "__main__":
    main()
