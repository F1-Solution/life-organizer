# /// script
# requires-python = ">=3.10"
# dependencies = ["playwright>=1.48"]
# ///
"""Daily Instagram lot: open the unread DMs of allowlisted accounts (max 15, 30-90 s pauses) and catalogue their links; never types or sends."""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "brain"))
from collect_links import normalize  # noqa: E402

DATA = ROOT / "data" / "instagram"
ALLOWLIST = DATA / "allowlist.json"
TO_APPROVE = DATA / "da-approvare.json"
PAUSE = DATA / "pausa.json"
LINKS = DATA / "dm-links.jsonl"
CATALOG = ROOT / "data" / "brain" / "catalog.jsonl"
SOURCE = "instagram-dm"
MAX_LOT = 15
BLOCKED = re.compile(r"action blocked|try again later|we restrict certain activity|azione bloccata|abbiamo limitato|"
                     r"riprova più tardi", re.I)


AGE = re.compile(r"^(\d+)\s*([mhdw])$")
UNITS = {"m": timedelta(minutes=1), "h": timedelta(hours=1), "d": timedelta(days=1), "w": timedelta(weeks=1)}
RECENT = timedelta(days=7)  # Unknown accounts that wrote within this window are listed for approval.


def newest_time(age: str, now: datetime) -> datetime | None:
    """The latest moment the thread's last message can date from, given the inbox's "17h" or "2d" label."""
    m = AGE.match(age.strip())
    return now - int(m.group(1)) * UNITS[m.group(2)] if m else None


def pick_lot(rows: list[dict], allow: list[str], excluded: list[str], last_read: dict[str, datetime],
             now: datetime, limit: int = MAX_LOT) -> tuple[list[str], list[str]]:
    """Approved threads that are unread or newer than the job's last read go in the lot; recent unknown ones await approval."""
    lot, to_approve = [], []
    for r in rows:
        if any(r["name"].startswith(x) for x in excluded):
            continue
        newest = newest_time(r["age"], now)
        approved = max((a for a in allow if r["name"].startswith(a)), key=len, default=None)  # "Bot 10" is not "Bot 1".
        if approved is None:
            if r["unread"] or (newest is not None and now - newest <= RECENT):
                to_approve.append(r["name"])
            continue
        # Bot DMs are often read on the phone first, so "unread" alone would miss them.
        is_new = r["unread"] or approved not in last_read or (newest is not None and newest > last_read[approved])
        if is_new and approved not in lot and len(lot) < limit:
            lot.append(approved)
    return lot, to_approve


def last_reads() -> dict[str, datetime]:
    """When the job last opened each approved thread, from the saved lot records."""
    out: dict[str, datetime] = {}
    if LINKS.exists():
        for line in LINKS.open(encoding="utf-8"):
            r = json.loads(line)
            if r.get("letto_il") and not r.get("error"):
                t = datetime.fromisoformat(r["letto_il"])
                out[r["name"]] = max(t, out.get(r["name"], t))
    return out


def is_blocked(text: str) -> bool:
    return bool(BLOCKED.search(text))


def paused(pause_file: Path, today: date) -> bool:
    if not pause_file.exists():
        return False
    return today <= date.fromisoformat(json.loads(pause_file.read_text(encoding="utf-8"))["fino_al"])


def dm_records(rec: dict) -> list[dict]:
    day = rec["letto_il"][:10]
    out = []
    for key in dict.fromkeys(normalize(u) for u in rec.get("urls", [])):
        out.append({"id": hashlib.sha1(key.encode()).hexdigest()[:12], "url": key, "dominio": key.split("/")[2],
                    "fonti": [SOURCE], "prima_data": day,
                    "contesti": [{"fonte": SOURCE, "data": day, "contesto": rec["name"], "ref": rec.get("thread_url")}],
                    "flag": [], "stato": "nuova"})
    return out


def note_to_approve(names: list[str], today: str) -> None:
    pending = json.loads(TO_APPROVE.read_text(encoding="utf-8")) if TO_APPROVE.exists() else []
    known = {p["name"] for p in pending}
    pending += [{"name": n, "visto_il": today} for n in names if n not in known]
    TO_APPROVE.write_text(json.dumps(pending, ensure_ascii=False, indent=1), encoding="utf-8")


def run_lot(today: date) -> tuple[list[dict], str | None]:
    """Read the inbox, open the lot's threads and return their records, plus the reason if the lot stopped early."""
    from playwright.sync_api import sync_playwright

    from ig_dm_list import PROFILE, read_inbox
    from ig_lot import read_thread

    allow = json.loads(ALLOWLIST.read_text(encoding="utf-8"))
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(str(PROFILE), channel="msedge", headless=False)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            rows = read_inbox(page)
            if "/accounts/login" in page.url:
                return [], "login scaduto: rifai l'accesso nel profilo dedicato"
            if is_blocked(page.inner_text("body")):
                return [], "azione limitata da Instagram"
            (DATA / f"inbox-{today}.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
            lot, to_approve = pick_lot(rows, allow["account"], allow.get("escluse_persone", []), last_reads(),
                                       datetime.now(timezone.utc))
            note_to_approve(to_approve, str(today))
            (DATA / f"lotto-{today}.json").write_text(json.dumps(lot, ensure_ascii=False), encoding="utf-8")
            print(f"{len(rows)} thread, lotto di {len(lot)}, {len(to_approve)} account nuovi da approvare", flush=True)
            records = []
            for i, name in enumerate(lot):
                rec = read_thread(page, name)
                records.append(rec)
                print(f"{name}: {rec.get('error') or str(len(rec['urls'])) + ' link'}", flush=True)
                if is_blocked(rec.get("text", "")):
                    return records, "azione limitata da Instagram"
                if i < len(lot) - 1:
                    page.wait_for_timeout(random.uniform(30, 90) * 1000)
            return records, None
        finally:
            ctx.close()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--new-ids", type=Path, required=True, help="JSON list written with the catalog ids added by this run")
    a = p.parse_args()
    a.new_ids.write_text("[]", encoding="utf-8")
    today = date.today()
    if paused(PAUSE, today):
        print("Instagram in pausa dopo un blocco: salto")
        return
    if (DATA / f"lotto-{today}.json").exists():
        print("lotto di oggi già fatto: salto")  # One lot a day, even if the job runs again.
        return
    records, stop = run_lot(today)
    if stop and "limitata" in stop:
        PAUSE.write_text(json.dumps({"fino_al": str(today + timedelta(days=1)), "motivo": stop}), encoding="utf-8")
    known = {json.loads(line)["id"] for line in CATALOG.open(encoding="utf-8")}
    added: list[str] = []
    with LINKS.open("a", encoding="utf-8") as links, CATALOG.open("a", encoding="utf-8") as cat:
        for rec in records:
            links.write(json.dumps(rec, ensure_ascii=False) + "\n")
            for r in dm_records(rec) if "urls" in rec else []:
                if r["id"] not in known:
                    known.add(r["id"])
                    added.append(r["id"])
                    cat.write(json.dumps(r, ensure_ascii=False) + "\n")
    a.new_ids.write_text(json.dumps(added), encoding="utf-8")
    print(f"{len(records)} thread letti, {len(added)} voci nuove nel catalogo" + (f"; fermato: {stop}" if stop else ""))
    if stop:
        sys.exit(2)


if __name__ == "__main__":
    main()
