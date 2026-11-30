# Run with: uv run --with pytest --with google-api-python-client --with google-auth pytest tools/gmail -q
import base64

from brain_inbox import body_text, catalog_records


def b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def test_each_link_becomes_one_record_with_the_mail_as_context():
    recs = catalog_records("m1", "2026-11-30", "Da vedere", "guarda https://example.org/a?utm_source=x e https://example.org/a", [])
    # Tracking parameters are dropped, so the same link sent twice is one record.
    assert [r["url"] for r in recs] == ["https://example.org/a"]
    assert recs[0]["fonti"] == ["gmail-brain"] and recs[0]["contesti"][0]["ref"] == "m1"
    assert "Da vedere" in recs[0]["contesti"][0]["contesto"]


def test_attachments_and_plain_notes_are_catalogued_without_a_url():
    files = catalog_records("m2", "2026-11-30", "ricevuta", "", ["inbox/brain/m2/doc.pdf"])
    assert files[0]["url"] is None and files[0]["contesti"][0]["path"] == "inbox/brain/m2/doc.pdf"
    note = catalog_records("m3", "2026-11-30", "Idea", "provare a fare il pane", [])
    assert len(note) == 1 and note[0]["url"] is None
    assert catalog_records("m4", "2026-11-30", "", "", []) == []  # an empty mail adds nothing


def test_html_only_mails_keep_their_link_targets():
    parts = [{"mimeType": "text/html", "body": {"data": b64('<p>Leggi <a href="https://example.org/x">qui</a></p>')}}]
    assert "https://example.org/x" in body_text(parts)
