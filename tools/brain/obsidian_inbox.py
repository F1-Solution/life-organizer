# /// script
# requires-python = ">=3.10"
# ///
"""Empty the vault's Inbox/ into the second-brain catalog: notes and files move to inbox/obsidian/<day>/."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import time
from datetime import date
from pathlib import Path

from collect_links import URL_RE, normalize

ROOT = Path(__file__).resolve().parents[2]
VAULT = Path(os.environ.get("BRAIN_VAULT", "C:/ObsidianVault"))
CATALOG = ROOT / "data" / "brain" / "catalog.jsonl"
SEEN = ROOT / "data" / "brain" / "obsidian-inbox.jsonl"
SOURCE = "obsidian-inbox"
MIN_AGE = 600  # Seconds: a note changed more recently may still be open in Obsidian.
FRONT = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.S)


def item_id(key: str) -> str:
    return hashlib.sha1(key.encode()).hexdigest()[:12]


def front_value(front: str, *keys: str) -> str | None:
    for key in keys:
        m = re.search(rf"^{key}:\s*[\"']?([^\"'\n]+)", front, re.M)
        if m:
            return m.group(1).strip()
    return None


def records_for(path: str, text: str | None, day: str) -> list[dict]:
    """A Web Clipper note gives its source link, a shared note one record per link, anything else a file record."""
    base = {"fonti": [SOURCE], "prima_data": day, "flag": [], "stato": "nuova"}
    front = FRONT.match(text or "")
    meta = front.group(1) if front else ""
    body = (text or "")[front.end():] if front else (text or "")
    source = front_value(meta, "source", "url")
    urls = [source] if source and URL_RE.match(source) else URL_RE.findall(body)
    context = (front_value(meta, "title") or URL_RE.sub("", body)).strip()[:300]
    recs = []
    for key in dict.fromkeys(normalize(u) for u in urls):
        recs.append({"id": item_id(key), "url": key, "dominio": key.split("/")[2],
                     "contesti": [{"fonte": SOURCE, "data": day, "contesto": context, "path": path}], **base})
    if not recs:
        recs.append({"id": item_id(f"nota:obsidian/{path}"), "url": None, "dominio": "(nota)",
                     "contesti": [{"fonte": SOURCE, "data": day, "contesto": context, "path": path}], **base})
    return recs


def free_name(dest: Path) -> Path:
    n = 2
    candidate = dest
    while candidate.exists():
        candidate = dest.with_name(f"{dest.stem}-{n}{dest.suffix}")
        n += 1
    return candidate


def capture(inbox: Path, root: Path, day: str, min_age: int = MIN_AGE) -> list[dict]:
    """Move settled files out of the inbox and return their catalog records, each tagged with its new path."""
    out = root / "inbox" / "obsidian" / day
    now = time.time()
    moved = []
    for f in sorted(p for p in inbox.rglob("*") if p.is_file()):
        if any(part.startswith(".") for part in f.relative_to(inbox).parts) or now - f.stat().st_mtime < min_age:
            continue
        out.mkdir(parents=True, exist_ok=True)
        dest = free_name(out / f.name)
        shutil.move(str(f), dest)
        rel = dest.relative_to(root).as_posix()
        text = dest.read_text(encoding="utf-8", errors="replace") if dest.suffix.lower() in {".md", ".txt"} else None
        moved.append({"path": rel, "records": records_for(rel, text, day)})
    for d in sorted((p for p in inbox.rglob("*") if p.is_dir()), reverse=True):  # Subfolders left empty go too.
        if not any(d.iterdir()):
            d.rmdir()
    return moved


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--new-ids", type=Path, required=True, help="JSON list written with the catalog ids added by this run")
    a = p.parse_args()
    inbox = VAULT / "Inbox"
    inbox.mkdir(exist_ok=True)  # Obsidian mobile and the Web Clipper save here.
    day = str(date.today())
    known = {json.loads(line)["id"] for line in CATALOG.open(encoding="utf-8")}
    added: list[str] = []
    moved = capture(inbox, ROOT, day)
    with CATALOG.open("a", encoding="utf-8") as cat, SEEN.open("a", encoding="utf-8") as seen:
        for m in moved:
            for r in m["records"]:
                if r["id"] not in known:
                    known.add(r["id"])
                    added.append(r["id"])
                    cat.write(json.dumps(r, ensure_ascii=False) + "\n")
            seen.write(json.dumps({"path": m["path"], "data": day, "voci": [r["id"] for r in m["records"]]}) + "\n")
    a.new_ids.write_text(json.dumps(added), encoding="utf-8")
    print(f"{len(moved)} file presi da Inbox/, {len(added)} voci nuove nel catalogo")


if __name__ == "__main__":
    main()
