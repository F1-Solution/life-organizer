# Run with: uv run --with pytest --with requests pytest tools/brain -q
from pathlib import Path

from extract import saved_document


class FakeResponse:
    """Just the parts of requests.Response that saved_document reads."""

    def __init__(self, url: str, content: bytes, content_type: str) -> None:
        self.url = url
        self.content = content
        self.headers = {"Content-Type": content_type}


def test_pdf_by_content_type_is_saved_outside_the_work_root(tmp_path):
    resp = FakeResponse("https://example.org/files/verbale.pdf", b"%PDF-1.4 body", "application/pdf")
    doc = saved_document(resp, tmp_path)
    # A subfolder keeps handle_file's copy into the work root from hitting the same path.
    assert doc == tmp_path / "download" / "verbale.pdf"
    assert doc.read_bytes() == b"%PDF-1.4 body"


def test_pdf_served_with_a_generic_type_is_recognised_by_its_magic_bytes(tmp_path):
    resp = FakeResponse("https://example.org/download?id=7", b"%PDF-1.7 x", "application/octet-stream")
    doc = saved_document(resp, tmp_path)
    assert doc is not None and doc.suffix == ".pdf"


def test_office_documents_get_their_extension(tmp_path):
    docx = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    doc = saved_document(FakeResponse("https://example.org/modello", b"PK\x03\x04", docx), tmp_path)
    assert doc is not None and doc.name == "modello.docx"


def test_html_pages_are_left_to_the_web_extractor(tmp_path):
    resp = FakeResponse("https://example.org/articolo", b"<html><body>ciao</body></html>", "text/html; charset=utf-8")
    assert saved_document(resp, tmp_path) is None
    assert not (tmp_path / "download").exists()


def test_url_without_a_file_name_still_gets_one(tmp_path):
    doc = saved_document(FakeResponse("https://example.org/", b"%PDF-1.4", "application/pdf"), tmp_path)
    assert doc is not None and doc.name == "documento.pdf" and isinstance(doc, Path)


def test_frame_times_spread_over_the_whole_clip_and_are_capped():
    from extract import frame_times

    assert frame_times(10.0) == [1.0, 3.0, 5.0, 7.0, 9.0]  # one frame every 2 s, centred in each slot
    many = frame_times(600.0)
    assert len(many) == 30 and many[0] < 20 and many[-1] > 580  # long clips are sampled evenly, not just their start
    assert frame_times(0.0) == [0.0] and frame_times(None) == [0.0]  # unknown duration still reads one frame


def test_frame_lines_drop_repeats_and_noise_keeping_first_appearance_order():
    from extract import merge_frame_lines

    frames = ["SocialEye\nfind leaks", "SocialEye\nfind leaks\n@user", "x\nSongscription", "socialeye"]
    # Text that stays on screen across frames appears once; one-character OCR noise is dropped; case is ignored.
    assert merge_frame_lines(frames) == ["SocialEye", "find leaks", "@user", "Songscription"]


def test_frame_lines_merge_ocr_variants_of_the_same_caption():
    from extract import merge_frame_lines

    frames = ["Claude Code wrote all 27,000 lines. The 3D models,",
              "ClaudeCode wrote all27,000 lines.The 3D models,",
              "Claude Code wrote all 27,000 lines.The 3D modeIs,",
              "Vibe Jam prize."]
    # Spacing, punctuation and single misread letters do not make a new line.
    assert merge_frame_lines(frames) == ["Claude Code wrote all 27,000 lines. The 3D models,", "Vibe Jam prize."]


def test_anti_bot_pages_are_told_apart_from_real_content():
    from extract import is_challenge

    assert is_challenge("Just a moment...", "")
    assert is_challenge("makerworld.com", "Verify you are human by completing the action below.")
    # A long article that merely mentions the phrase is real content.
    assert not is_challenge("Foldable stand", "Description " * 100 + "just a moment")
    assert not is_challenge("10 Minute Mail", "Your inbox is ready")


class FakeTextResponse:
    """The parts of requests.Response that page_text reads."""

    def __init__(self, content: bytes, content_type: str) -> None:
        self.content = content
        self.headers = {"Content-Type": content_type}
        self.encoding = content_type.split("charset=")[-1] if "charset=" in content_type else "ISO-8859-1"
        self.apparent_encoding = "utf-8"

    @property
    def text(self) -> str:
        return self.content.decode(self.encoding, errors="replace")


def test_pages_without_a_declared_charset_keep_their_accents():
    from extract import page_text

    # requests falls back to ISO-8859-1 here, which turns "già" into "giÃ ".
    resp = FakeTextResponse("<p>già fatto, perché</p>".encode("utf-8"), "text/html")
    assert page_text(resp) == "<p>già fatto, perché</p>"


def test_pages_without_a_charset_that_are_not_utf8_use_the_detected_encoding():
    from extract import page_text

    resp = FakeTextResponse("<p>già</p>".encode("cp1252"), "text/html")
    resp.apparent_encoding = "cp1252"
    assert page_text(resp) == "<p>già</p>"


def test_a_declared_charset_is_respected():
    from extract import page_text

    resp = FakeTextResponse("<p>già</p>".encode("latin-1"), "text/html; charset=ISO-8859-1")
    assert page_text(resp) == "<p>già</p>"


def test_google_docs_links_map_to_their_plain_text_export():
    from extract import gdoc_export_url

    url = "https://docs.google.com/document/d/1Q_b-x9/edit?usp=drivesdk&ouid=1"
    assert gdoc_export_url(url) == "https://docs.google.com/document/d/1Q_b-x9/export?format=txt"
    assert gdoc_export_url("https://docs.google.com/spreadsheets/d/abc/edit") is None
    assert gdoc_export_url("https://example.com/document/d/abc") is None


def test_text_figures_such_as_copyable_prompts_survive_extraction():
    from extract import unwrap_text_figures

    html = (
        '<p>Incolla:</p><figure class="prompt"><figcaption>Scrivi a Claude</figcaption>'
        '<div>Avvia la mia app</div></figure>'
        '<figure><img src="a.png"><figcaption>Foto</figcaption></figure>'
    )
    out = unwrap_text_figures(html)
    assert '<blockquote class="prompt"><figcaption>Scrivi a Claude</figcaption><div>Avvia la mia app</div></blockquote>' in out
    # Figures holding pictures are left as they are.
    assert '<figure><img src="a.png"><figcaption>Foto</figcaption></figure>' in out


def clip_item(tmp_path, body: str) -> dict:
    note = tmp_path / "inbox" / "obsidian" / "2026-12-02" / "clip.md"
    note.parent.mkdir(parents=True)
    note.write_text(f'---\nsource: "https://blocked.example/a"\n---\n{body}', encoding="utf-8")
    return {"url": "https://blocked.example/a", "fonti": ["obsidian-inbox"],
            "contesti": [{"fonte": "obsidian-inbox", "path": "inbox/obsidian/2026-12-02/clip.md"}]}


def test_a_page_that_blocks_automated_reading_uses_the_web_clipper_copy(tmp_path, monkeypatch):
    import extract

    monkeypatch.setattr(extract, "ROOT", tmp_path)
    monkeypatch.setattr(extract, "handle_web", lambda url, work, meta: meta.update(avviso="verifica anti-bot non superata") or ["## Testo\n\nJust a moment"])
    item = clip_item(tmp_path, "Articolo completo. " * 40)
    meta: dict = {}
    parts = extract.dispatch(item, tmp_path, meta)
    assert parts[0].startswith("## Testo (copia salvata con il Web Clipper)") and "Articolo completo." in parts[0]
    assert "source:" not in parts[0]
    assert "avviso" not in meta and meta["testo_da"] == "copia del Web Clipper"


def test_the_clipper_copy_is_ignored_when_the_page_reads_fine_or_the_copy_is_empty(tmp_path, monkeypatch):
    import extract

    monkeypatch.setattr(extract, "ROOT", tmp_path)
    monkeypatch.setattr(extract, "handle_web", lambda url, work, meta: ["## Testo\n\npagina vera"])
    item = clip_item(tmp_path, "Articolo completo. " * 40)
    assert extract.dispatch(item, tmp_path, {}) == ["## Testo\n\npagina vera"]
    monkeypatch.setattr(extract, "handle_web", lambda url, work, meta: meta.update(avviso="testo breve") or ["## Testo\n\npoco"])
    (tmp_path / "inbox/obsidian/2026-12-02/clip.md").write_text("---\nsource: x\n---\nsolo il link", encoding="utf-8")
    meta: dict = {}
    assert extract.dispatch(item, tmp_path, meta) == ["## Testo\n\npoco"] and meta["avviso"] == "testo breve"
