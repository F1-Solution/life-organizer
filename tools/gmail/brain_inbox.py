# /// script
# requires-python = ">=3.10"
# dependencies = ["google-api-python-client>=2.150", "google-auth>=2.35"]
# ///
"""Read the mails labelled 'brain' (read-only) and append their links and attachments to the second-brain catalog."""
from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from googleapiclient.discovery import build

from gmail_scan import load_credentials

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "brain"))
from collect_links import URL_RE, normalize  # noqa: E402

LABEL = "brain"
SEEN = ROOT / "data" / "gmail" / "brain-letti.jsonl"
ATTACH = ROOT / "inbox" / "brain"
CATALOG = ROOT / "data" / "brain" / "catalog.jsonl"
SKIP_ATTACH = re.compile(r"\.(ics|vcf|p7s|asc)$", re.I)  # Calendar invites and signatures are not resources.


def item_id(key: str) -> str:
    return hashlib.sha1(key.encode()).hexdigest()[:12]


def walk(part: dict) -> list[dict]:
    return [part] + [p for sub in part.get("parts") or [] for p in walk(sub)]


def decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def body_text(parts: list[dict]) -> str:
    """Prefer the plain-text body; fall back to the HTML one with its tags removed but its hrefs kept."""
    for mime in ("text/plain", "text/html"):
        chunks = [decode(p["body"]["data"]).decode("utf-8", "replace") for p in parts
                  if p.get("mimeType") == mime and p.get("body", {}).get("data") and not p.get("filename")]
        if chunks:
            text = "\n".join(chunks)
            if mime == "text/html":
                text = html.unescape(re.sub(r"<[^>]+>", " ", re.sub(r'<a\b[^>]*?href="([^"]+)"[^>]*>', r" \1 ", text)))
            return text
    return ""


def header(msg: dict, name: str) -> str:
    return next((h["value"] for h in msg["payload"].get("headers", []) if h["name"].lower() == name), "")


def save_attachments(svc, msg: dict, parts: list[dict]) -> list[str]:  # noqa: ANN001
    saved = []
    for p in parts:
        name = Path(p.get("filename") or "").name
        att = p.get("body", {}).get("attachmentId")
        if not name or not att or SKIP_ATTACH.search(name):
            continue
        data = svc.users().messages().attachments().get(userId="me", messageId=msg["id"], id=att).execute()["data"]
        dest = ATTACH / msg["id"] / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(decode(data))
        saved.append(str(dest.relative_to(ROOT)).replace("\\", "/"))
    return saved


def catalog_records(msg_id: str, day: str, subject: str, text: str, files: list[str]) -> list[dict]:
    """Turn one mail into catalog records: one per link, one per attachment, or a note when it has neither."""
    context = URL_RE.sub("", f"{subject}\n{text}").strip()[:300]
    base = {"fonti": ["gmail-brain"], "prima_data": day, "flag": [], "stato": "nuova"}
    recs = []
    for key in dict.fromkeys(normalize(u) for u in URL_RE.findall(text)):
        recs.append({"id": item_id(key), "url": key, "dominio": key.split("/")[2],
                     "contesti": [{"fonte": "gmail-brain", "data": day, "contesto": context, "ref": msg_id}], **base})
    for path in files:
        recs.append({"id": item_id(f"nota:gmail/{path}"), "url": None, "dominio": "(nota)",
                     "contesti": [{"fonte": "gmail-brain", "data": day, "contesto": context, "path": path, "ref": msg_id}], **base})
    if not recs and context:
        recs.append({"id": item_id(f"nota:gmail/{msg_id}"), "url": None, "dominio": "(nota)",
                     "contesti": [{"fonte": "gmail-brain", "data": day, "contesto": context, "ref": msg_id}], **base})
    return recs


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--new-ids", type=Path, required=True, help="JSON list written with the catalog ids added by this run")
    a = p.parse_args()
    svc = build("gmail", "v1", credentials=load_credentials(), cache_discovery=False)
    seen = {json.loads(line)["id"] for line in SEEN.open(encoding="utf-8")} if SEEN.exists() else set()
    known = {json.loads(line)["id"] for line in CATALOG.open(encoding="utf-8")}
    ids, token = [], None
    while True:
        resp = svc.users().messages().list(userId="me", q=f"label:{LABEL}", maxResults=500, pageToken=token).execute()
        ids += [m["id"] for m in resp.get("messages", []) if m["id"] not in seen]
        token = resp.get("nextPageToken")
        if not token:
            break
    added: list[str] = []
    for mid in reversed(ids):  # Oldest first, so the catalog keeps the order in which links were sent.
        msg = svc.users().messages().get(userId="me", id=mid, format="full").execute()  # Reading does not mark it read.
        parts = walk(msg["payload"])
        day = datetime.fromtimestamp(int(msg["internalDate"]) / 1000, timezone.utc).strftime("%Y-%m-%d")
        recs = catalog_records(mid, day, header(msg, "subject"), body_text(parts), save_attachments(svc, msg, parts))
        with CATALOG.open("a", encoding="utf-8") as fh:
            for r in recs:
                if r["id"] not in known:
                    known.add(r["id"])
                    added.append(r["id"])
                    fh.write(json.dumps(r, ensure_ascii=False) + "\n")
        with SEEN.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"id": mid, "data": day, "voci": [r["id"] for r in recs]}) + "\n")
    a.new_ids.write_text(json.dumps(added), encoding="utf-8")
    print(f"{len(ids)} mail nuove, {len(added)} voci nuove nel catalogo")


if __name__ == "__main__":
    main()
