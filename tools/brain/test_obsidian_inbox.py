# Run with: uv run --with pytest --with requests pytest tools/brain -q
import os
import time
from pathlib import Path

from obsidian_inbox import capture, records_for

CLIP = """---
title: "Un articolo"
source: "https://www.example.com/articolo?utm_source=x"
tags: [clippings]
---
Testo dell'articolo con un link interno https://example.com/altro che non va catalogato.
"""


def test_a_web_clipper_note_gives_only_its_source_link():
    recs = records_for("inbox/obsidian/2026-12-01/clip.md", CLIP, "2026-12-01")
    assert [r["url"] for r in recs] == ["https://example.com/articolo"]
    ctx = recs[0]["contesti"][0]
    assert ctx["fonte"] == "obsidian-inbox" and ctx["path"] == "inbox/obsidian/2026-12-01/clip.md"
    assert recs[0]["fonti"] == ["obsidian-inbox"] and recs[0]["prima_data"] == "2026-12-01"


def test_a_shared_note_gives_one_record_per_link_with_the_note_as_context():
    text = "Da vedere https://youtu.be/abc e poi https://github.com/a/b?tab=x\n"
    recs = records_for("inbox/obsidian/d/n.md", text, "2026-12-01")
    assert [r["url"] for r in recs] == ["https://youtube.com/watch?v=abc", "https://github.com/a/b"]
    assert recs[0]["contesti"][0]["contesto"] == "Da vedere  e poi"


def test_a_note_without_links_and_a_dropped_file_become_file_records():
    note = records_for("inbox/obsidian/d/idea.md", "Un'idea senza link", "2026-12-01")
    pdf = records_for("inbox/obsidian/d/manuale.pdf", None, "2026-12-01")
    for recs, path in ((note, "inbox/obsidian/d/idea.md"), (pdf, "inbox/obsidian/d/manuale.pdf")):
        assert len(recs) == 1 and recs[0]["url"] is None and recs[0]["dominio"] == "(nota)"
        assert recs[0]["contesti"][0]["path"] == path
    assert note[0]["id"] != pdf[0]["id"]


def test_capture_empties_the_inbox_but_leaves_notes_still_being_written(tmp_path: Path):
    inbox, root = tmp_path / "vault" / "Inbox", tmp_path / "repo"
    (inbox / "sub").mkdir(parents=True)
    (inbox / "a.md").write_text("vedi https://example.com/x", encoding="utf-8")
    (inbox / "sub" / "foto.jpg").write_bytes(b"\xff\xd8")
    (inbox / ".nascosto").write_text("", encoding="utf-8")
    fresh = inbox / "in-corso.md"
    fresh.write_text("sto scrivendo", encoding="utf-8")
    old = time.time() - 3600
    for f in (inbox / "a.md", inbox / "sub" / "foto.jpg"):
        os.utime(f, (old, old))
    moved = capture(inbox, root, "2026-12-01", min_age=600)
    assert sorted(m["path"] for m in moved) == ["inbox/obsidian/2026-12-01/a.md", "inbox/obsidian/2026-12-01/foto.jpg"]
    assert (root / "inbox/obsidian/2026-12-01/foto.jpg").read_bytes() == b"\xff\xd8"
    assert fresh.exists() and not (inbox / "a.md").exists() and not (inbox / "sub" / "foto.jpg").exists()


def test_capture_never_overwrites_a_file_with_the_same_name(tmp_path: Path):
    inbox, root = tmp_path / "Inbox", tmp_path / "repo"
    inbox.mkdir()
    dest = root / "inbox/obsidian/2026-12-01"
    dest.mkdir(parents=True)
    (dest / "a.md").write_text("vecchia", encoding="utf-8")
    (inbox / "a.md").write_text("nuova", encoding="utf-8")
    moved = capture(inbox, root, "2026-12-01", min_age=0)
    assert moved[0]["path"] == "inbox/obsidian/2026-12-01/a-2.md"
    assert (dest / "a.md").read_text(encoding="utf-8") == "vecchia"
