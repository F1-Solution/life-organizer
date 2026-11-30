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
