# /// script
# requires-python = ">=3.10,<3.13"
# dependencies = ["yt-dlp[default]", "curl_cffi", "gallery-dl", "trafilatura>=1.12", "faster-whisper>=1.0", "rapidocr-onnxruntime>=1.3",
#                 "pypdf>=4", "pypdfium2>=4", "pillow>=10", "playwright>=1.48", "requests>=2"]
# ///
"""Phase 3, step 1: download each catalog item, extract its text (article, README, transcript, OCR), upload originals to FTP."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import zipfile
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ftp_store import FtpStore  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
VAULT = Path(os.environ.get("BRAIN_VAULT", "C:/ObsidianVault"))  # The Obsidian vault lives outside this repo.
OUT = VAULT / "_estratti"
IG_DIR = Path(os.environ["USERPROFILE"]) / ".config" / "instagram-reader"
COOKIES = IG_DIR / "cookies.txt"
STAGE = Path(os.environ["USERPROFILE"]) / "second-brain-originali"  # Holds originals while no private FTP folder exists.
VIDEO = {".mp4", ".webm", ".mkv", ".mov", ".m4a", ".mp3", ".opus", ".ogg", ".wav"}
AUDIO = {".m4a", ".mp3", ".opus", ".ogg", ".wav"}
IMAGE = {".jpg", ".jpeg", ".png", ".webp", ".heic"}
LOGIN_WALL = {"linkedin.com", "threads.com", "threads.net", "x.com", "twitter.com", "facebook.com"}
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36"}
_whisper = None
_ocr = None
IG_PAUSE = (60, 150)  # Seconds between Instagram downloads: faster bursts make Instagram drop the session.
IG_MAX_FAILS = 3


class SessionLost(RuntimeError):
    """Instagram rejected the session: stop the batch instead of failing every remaining item."""


def export_cookies() -> None:
    """Write the Instagram session cookies of the dedicated Edge profile as a Netscape cookies.txt for gallery-dl/yt-dlp."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(str(IG_DIR / "profile"), channel="msedge", headless=True)
        cookies = ctx.cookies()
        ctx.close()
    lines = ["# Netscape HTTP Cookie File"]
    for c in cookies:
        dom = c["domain"]
        lines.append("\t".join([dom, "TRUE" if dom.startswith(".") else "FALSE", c["path"],
                                "TRUE" if c["secure"] else "FALSE", str(int(max(c.get("expires", 0), 0))), c["name"], c["value"]]))
    COOKIES.write_text("\n".join(lines) + "\n", encoding="utf-8")


def transcribe(path: Path) -> str:
    global _whisper
    if _whisper is None:
        from faster_whisper import WhisperModel

        _whisper = WhisperModel("small", device="cpu", compute_type="int8")
    import numpy as np

    # Decoding with ffmpeg avoids the PyAV build that faster-whisper pins, which rejects its own arguments.
    run = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(path), "-vn", "-f", "s16le", "-ac", "1", "-ar", "16000", "-"],
                         capture_output=True)
    pcm = run.stdout
    if run.returncode or not pcm:  # Silent clips have no audio stream to decode.
        return ""
    audio = np.frombuffer(pcm, np.int16).astype(np.float32) / 32768.0
    segments, _ = _whisper.transcribe(audio, vad_filter=True)
    return " ".join(s.text.strip() for s in segments)


def ocr(path: Path) -> str:
    global _ocr
    if _ocr is None:
        from rapidocr_onnxruntime import RapidOCR

        _ocr = RapidOCR()
    result, _ = _ocr(str(path))
    return "\n".join(r[1] for r in result or [])


def thumbnail(src: Path, dest: Path) -> None:
    from PIL import Image

    if src.suffix.lower() in VIDEO:
        frame = dest.with_suffix(".png")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", "1", "-i", str(src), "-frames:v", "1", str(frame)], check=False)
        if not frame.exists():
            return
        src = frame
    with Image.open(src) as im:
        im.thumbnail((320, 320))
        im.convert("RGB").save(dest, "JPEG", quality=70)
    if src.suffix == ".png" and src.parent == dest.parent:
        src.unlink(missing_ok=True)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


FRAME_STEP = 2.0  # Seconds between read frames: on-screen captions in reels last about that long.
FRAME_CAP = 30
SHORT_CLIP = 180  # Clips up to this length always get their frames read; longer ones only when the speech is thin.
THIN_SPEECH = 200


def frame_times(duration: float | None, step: float = FRAME_STEP, cap: int = FRAME_CAP) -> list[float]:
    """Pick evenly spread instants to read, at most one per step and never more than cap."""
    if not duration:
        return [0.0]
    n = min(cap, max(1, int(duration // step)))
    slot = duration / n
    return [round(slot * (i + 0.5), 1) for i in range(n)]


def merge_frame_lines(frames: list[str], similar: float = 0.85) -> list[str]:
    """Join the OCR of consecutive frames, keeping each caption once even when OCR reads it slightly differently."""
    from difflib import SequenceMatcher

    keys: list[str] = []
    out = []
    for text in frames:
        for line in (raw.strip() for raw in text.splitlines()):
            key = re.sub(r"[\W_]+", "", line.casefold())
            if len(line) < 2 or not key or key in keys:
                continue
            if len(key) >= 8 and any(abs(len(k) - len(key)) <= len(key) // 4 and SequenceMatcher(None, k, key).ratio() >= similar
                                     for k in keys):
                continue
            keys.append(key)
            out.append(line)
    return out


def duration_of(path: Path) -> float | None:
    run = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                         capture_output=True, text=True)
    try:
        return float(run.stdout.strip())
    except ValueError:
        return None


def frames_text(path: Path, duration: float | None) -> str:
    """OCR the text shown on screen in a video (names of sites and tools that the speech often leaves out)."""
    texts = []
    for n, t in enumerate(frame_times(duration)):
        img = path.with_name(f"{path.stem}-f{n}.png")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", str(t), "-i", str(path), "-frames:v", "1", str(img)], check=False)
        if img.exists():
            texts.append(ocr(img))
            img.unlink()
    return "\n".join(merge_frame_lines(texts))


def media_text(files: list[Path], meta: dict) -> list[str]:
    """Transcribe audio/video, read the on-screen text of short videos and OCR images; returns the text parts in order."""
    parts = []
    for f in files:
        ext = f.suffix.lower()
        if ext in VIDEO:
            text = transcribe(f)
            parts.append(f"## Trascrizione ({f.name})\n\n{text}")
            duration = duration_of(f)
            if ext not in AUDIO and ((duration or 0) <= SHORT_CLIP or len(text) < THIN_SPEECH):
                screen = frames_text(f, duration)
                if screen:
                    parts.append(f"## Testo a schermo ({f.name})\n\n{screen}")
        elif ext in IMAGE:
            text = ocr(f)
            if text.strip():
                parts.append(f"## OCR ({f.name})\n\n{text}")
    meta["media"] = [f.name for f in files]
    return parts


def handle_instagram(url: str, work: Path, meta: dict) -> list[str]:
    run = subprocess.run(["gallery-dl", "--cookies", str(COOKIES), "--write-metadata", "-D", str(work), url],
                         capture_output=True, text=True, timeout=600)
    if re.search(r"401 Unauthorized|checkpoint_required|login required", run.stderr, re.I):
        raise SessionLost(run.stderr.strip().splitlines()[-1])
    info = sorted(work.glob("*.json"))
    if info:
        d = json.loads(info[0].read_text(encoding="utf-8"))
        meta.update(title=(d.get("description") or "")[:120], author=d.get("username") or d.get("fullname"),
                    published=str(d.get("post_date") or d.get("date") or "")[:10], caption=d.get("description"))
    files = sorted(f for f in work.iterdir() if f.suffix.lower() in VIDEO | IMAGE)
    if not files:
        raise RuntimeError("gallery-dl non ha scaricato nulla (post privato, rimosso o cookie scaduti)")
    return ([f"## Didascalia\n\n{meta['caption']}"] if meta.get("caption") else []) + media_text(files, meta)


YT_LIST = re.compile(r"/(playlist|c/|channel/|user/|@)")


def handle_youtube_list(url: str, work: Path, meta: dict) -> list[str]:
    """Channels and playlists: keep the description and the list of videos, without downloading them."""
    run = subprocess.run(["yt-dlp", "--js-runtimes", "node", "--flat-playlist", "-J", "--playlist-end", "200", url],
                         capture_output=True, text=True, encoding="utf-8", timeout=600)
    if run.returncode:
        raise RuntimeError(run.stderr.strip()[-400:])
    info = json.loads(run.stdout)
    entries = [e for e in info.get("entries") or [] if e]
    (work / "elenco.json").write_text(json.dumps(entries, ensure_ascii=False, indent=1), encoding="utf-8")
    meta.update(title=info.get("title"), author=info.get("channel") or info.get("uploader"), description=info.get("description"),
                video_count=info.get("playlist_count") or len(entries))
    lines = [f"- {e.get('title')} ({e.get('url') or e.get('id')})" for e in entries]
    return [f"## Descrizione\n\n{info.get('description') or ''}", "## Video\n\n" + "\n".join(lines)]


def handle_youtube(url: str, work: Path, meta: dict) -> list[str]:
    if YT_LIST.search(urlsplit(url).path + ("/playlist" if "list=" in url and "v=" not in url else "")):
        return handle_youtube_list(url, work, meta)
    base = ["yt-dlp", "--js-runtimes", "node", "--no-playlist", "--write-info-json", "--write-auto-subs", "--write-subs", "--sub-langs", "it,en,en-orig",
            "--sub-format", "vtt", "-o", str(work / "%(id)s.%(ext)s")]
    probe = subprocess.run(["yt-dlp", "--js-runtimes", "node", "-j", "--no-playlist", url], capture_output=True, text=True, encoding="utf-8")
    if probe.returncode:
        raise RuntimeError(probe.stderr.strip()[-400:])
    info = json.loads(probe.stdout)
    fmt = (["-f", "bestaudio[ext=m4a]/bestaudio"] if (info.get("duration") or 0) > 3600
           else ["-f", "bv*+ba/b", "-S", "res:720,ext:mp4:m4a", "--merge-output-format", "mp4"])  # res uses the short side, so Shorts work.
    run = subprocess.run(base + fmt + ["--ignore-errors", url], capture_output=True, text=True, timeout=3600)
    if not any(f.suffix.lower() in VIDEO for f in work.iterdir()):  # Subtitle failures alone must not sink the item.
        raise RuntimeError(run.stderr.strip()[-400:])
    meta.update(title=info.get("title"), author=info.get("channel"), published=(info.get("upload_date") or "")[:8],
                duration_s=info.get("duration"), description=info.get("description"))
    parts = [f"## Descrizione\n\n{info.get('description') or ''}"]
    subs = sorted(work.glob("*.vtt"))
    if subs:
        lines = [l for l in subs[0].read_text(encoding="utf-8").splitlines()
                 if l and "-->" not in l and not l.startswith(("WEBVTT", "Kind:", "Language:")) and not l.strip().isdigit()]
        parts.append("## Sottotitoli\n\n" + " ".join(dict.fromkeys(lines)))
        meta["media"] = [f.name for f in work.iterdir() if f.suffix.lower() in VIDEO]
    else:
        parts += media_text([f for f in work.iterdir() if f.suffix.lower() in VIDEO], meta)
    return parts


def handle_github(url: str, work: Path, meta: dict) -> list[str]:
    owner, repo = urlsplit(url).path.strip("/").split("/")[:2]
    # Explicit UTF-8: with the Windows code page a non-ASCII byte leaves stdout as None.
    got = subprocess.run(["gh", "api", f"repos/{owner}/{repo}"], capture_output=True, text=True, encoding="utf-8")
    if got.returncode:
        raise RuntimeError(f"repo {owner}/{repo} non raggiungibile: {(got.stderr or got.stdout).strip()[-200:]}")
    info = json.loads(got.stdout)
    readme = subprocess.run(["gh", "api", f"repos/{owner}/{repo}/readme", "-H", "Accept: application/vnd.github.raw"],
                            capture_output=True, text=True, encoding="utf-8").stdout
    meta.update(title=f"{owner}/{repo}", author=owner, description=info.get("description"), stars=info.get("stargazers_count"),
                topics=info.get("topics"), published=(info.get("created_at") or "")[:10], updated=(info.get("pushed_at") or "")[:10])
    (work / "README.md").write_text(readme, encoding="utf-8")
    return [f"## Descrizione\n\n{info.get('description') or ''}", f"## README\n\n{readme[:60000]}"]


CHALLENGE = re.compile(r"just a moment|verify you are human|checking your browser|attention required|un momento", re.I)


def is_challenge(title: str, text: str) -> bool:
    """Tell an anti-bot check page (Cloudflare and similar) from the real content."""
    return bool(CHALLENGE.search(title)) or (len(text) < 600 and bool(CHALLENGE.search(text)))


def render(url: str, work: Path, meta: dict) -> list[str]:
    """Open the page in the dedicated Edge profile (logged-in sessions) and keep its visible text."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        for headless in (True, False):  # Anti-bot checks block headless Edge but let a visible window through.
            ctx = pw.chromium.launch_persistent_context(str(IG_DIR / "profile"), channel="msedge", headless=headless)
            page = ctx.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(6000)
            for _ in range(0 if headless else 20):  # The visible window waits until the anti-bot check lets it through.
                if not is_challenge(page.title(), ""):
                    break
                page.wait_for_timeout(2000)
            for _ in range(15):  # Scrolling loads the sections that lazy pages (Notion, Substack) add on demand.
                page.mouse.wheel(0, 3000)
                page.wait_for_timeout(400)
            text = page.evaluate("() => (document.querySelector('article') || document.querySelector('main') || document.body).innerText")
            title = page.title()
            meta.update(final_url=page.url, title=meta.get("title") if meta.get("title") and not is_challenge(meta["title"], "") else title)
            (work / "pagina.html").write_text(page.content(), encoding="utf-8")
            ctx.close()
            if not is_challenge(title, text):
                break
    meta["resa_browser"] = True
    if is_challenge(title, text):
        meta["avviso"] = "verifica anti-bot non superata"
        return [f"## Testo (pagina resa nel browser)\n\n{text[:60000]}"]
    if len(text) < 300:
        meta["avviso"] = "testo breve anche nel browser: serve login o contenuto rimosso"
    else:
        meta.pop("avviso", None)
    return [f"## Testo (pagina resa nel browser)\n\n{text[:60000]}"]


def handle_web(url: str, work: Path, meta: dict) -> list[str]:
    try:
        parts = fetch_web(url, work, meta)
    except requests.RequestException:
        return render(url, work, meta)
    return render(meta.get("final_url") or url, work, meta) if meta.get("avviso") else parts


DOC_TYPES = {
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
}


def saved_document(resp: requests.Response, work: Path) -> Path | None:
    """Save the response to a file when the link serves a document instead of a web page."""
    ctype = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
    suffix = DOC_TYPES.get(ctype) or (".pdf" if resp.content[:4] == b"%PDF" else None)
    if suffix is None:
        return None
    name = Path(urlsplit(resp.url).path).name or "documento"
    if not name.lower().endswith(suffix):
        name += suffix
    dest = work / "download" / name  # Outside the work root: handle_file copies it there.
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(resp.content)
    return dest


def page_text(resp: requests.Response) -> str:
    """Decode the page as UTF-8 when the server declares no charset, instead of requests' ISO-8859-1 default."""
    if "charset=" in resp.headers.get("Content-Type", "").lower():
        return resp.text
    try:
        return resp.content.decode("utf-8")
    except UnicodeDecodeError:
        return resp.content.decode(resp.apparent_encoding or "utf-8", errors="replace")


FIGURE = re.compile(r"<figure\b([^>]*)>(.*?)</figure>", re.S | re.I)
MEDIA = re.compile(r"<(img|picture|video|iframe)\b", re.I)


def unwrap_text_figures(html: str) -> str:
    """Turn figures without pictures (copyable prompts, code, quotes) into blockquotes, which trafilatura keeps."""
    return FIGURE.sub(lambda m: m.group(0) if MEDIA.search(m.group(2)) else f"<blockquote{m.group(1)}>{m.group(2)}</blockquote>", html)


GDOC = re.compile(r"^https://docs\.google\.com/document/d/([\w-]+)")


def gdoc_export_url(url: str) -> str | None:
    """Google Docs draw their text on a canvas: the plain-text export is the readable version."""
    m = GDOC.match(url)
    return f"https://docs.google.com/document/d/{m.group(1)}/export?format=txt" if m else None


def handle_gdoc(url: str, work: Path, meta: dict) -> list[str]:
    """Read a public Google Doc from its text export; private ones go through the browser as before."""
    try:
        resp = requests.get(gdoc_export_url(url), headers=UA, timeout=60)
        ok = resp.status_code == 200 and resp.headers.get("Content-Type", "").startswith("text/plain")
    except requests.RequestException:
        ok = False
    if not ok:
        return handle_web(url, work, meta)
    text = resp.content.decode("utf-8-sig", errors="replace").strip()
    (work / "documento.txt").write_text(text, encoding="utf-8")
    meta.update(final_url=url, title=next((line.strip() for line in text.splitlines() if line.strip()), None))
    return [f"## Testo\n\n{text}"]


def fetch_web(url: str, work: Path, meta: dict) -> list[str]:
    import trafilatura

    resp = requests.get(url, headers=UA, timeout=60)
    resp.raise_for_status()
    meta["final_url"] = resp.url
    doc_file = saved_document(resp, work)
    if doc_file is not None:
        meta["kind"] = "file"
        return handle_file(doc_file, work, meta)
    html = page_text(resp)
    (work / "pagina.html").write_text(html, encoding="utf-8")
    doc = trafilatura.bare_extraction(html, url=resp.url, with_metadata=True)
    doc = doc.as_dict() if hasattr(doc, "as_dict") else (doc or {})
    text = trafilatura.extract(unwrap_text_figures(html), url=resp.url, output_format="markdown") or ""
    meta.update(title=doc.get("title"), author=doc.get("author"), published=doc.get("date"), description=doc.get("description"))
    if len(text) < 300:
        meta["avviso"] = "testo breve: pagina dinamica o dietro login"
    return [f"## Testo\n\n{text}"]


def sniff_suffix(path: Path) -> str:
    """Guess the extension from the first bytes: WhatsApp saves documents and voice notes without one."""
    head = path.read_bytes()[:12]
    if head.startswith(b"%PDF"):
        return ".pdf"
    if head[4:8] == b"ftyp":
        return ".m4a"
    if head[:2] in (b"\xff\xf1", b"\xff\xf9") or head.startswith(b"ID3"):
        return ".mp3"
    if head.startswith(b"OggS"):
        return ".ogg"
    if head.startswith(b"PK"):
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
        return ".docx" if "word/document.xml" in names else ".xlsx" if "xl/workbook.xml" in names else ".zip"
    sample = path.read_bytes()[:4096]
    if b"\x00" not in sample:
        try:
            text = sample.decode("utf-8")
        except UnicodeDecodeError:
            return ""
        return ".html" if text.lstrip().startswith("<") else ".txt"
    return ""


def pdf_text(path: Path, max_ocr_pages: int = 20) -> str:
    """Return the PDF text layer, or the OCR of its first pages when it has none (scans)."""
    from pypdf import PdfReader

    text = "\n".join((p.extract_text() or "") for p in PdfReader(path).pages)
    if len(text.strip()) >= 100:
        return "## Testo PDF\n\n" + text
    import pypdfium2

    pages = []
    pdf = pypdfium2.PdfDocument(path)
    for n in range(min(len(pdf), max_ocr_pages)):
        img = path.with_name(f"{path.stem}-p{n + 1}.png")
        pdf[n].render(scale=2).to_pil().save(img)
        pages.append(f"### Pagina {n + 1}\n\n{ocr(img)}")
        img.unlink()
    more = f"\n\n(OCR limitato alle prime {max_ocr_pages} pagine su {len(pdf)}.)" if len(pdf) > max_ocr_pages else ""
    return "## OCR PDF\n\n" + "\n\n".join(pages) + more


def docx_text(path: Path) -> str:
    with zipfile.ZipFile(path) as z:
        xml = z.read("word/document.xml").decode("utf-8", errors="replace")
    paragraphs = (re.sub(r"<[^>]+>", "", p) for p in re.split(r"</w:p>", xml))
    return "## Testo Word\n\n" + "\n".join(p for p in paragraphs if p.strip())


def xlsx_text(path: Path) -> str:
    """Return the text cells of a workbook (its shared strings), enough to tell what the sheet is about."""
    with zipfile.ZipFile(path) as z:
        xml = z.read("xl/sharedStrings.xml").decode("utf-8", errors="replace") if "xl/sharedStrings.xml" in z.namelist() else ""
    cells = (re.sub(r"<[^>]+>", "", s) for s in re.split(r"</si>", xml))
    return "## Testo Excel\n\n" + "\n".join(c for c in cells if c.strip())


def zip_listing(path: Path) -> str:
    with zipfile.ZipFile(path) as z:
        names = [f"- {i.filename} ({i.file_size} byte)" for i in z.infolist() if not i.is_dir()]
    return "## Contenuto dell'archivio\n\n" + "\n".join(names)


def handle_file(path: Path, work: Path, meta: dict) -> list[str]:
    local = work / (path.name + ("" if path.suffix else sniff_suffix(path)))
    shutil.copy2(path, local)
    path = local
    meta.update(title=path.name)
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return [pdf_text(local)]
    if suffix == ".docx":
        return [docx_text(local)]
    if suffix == ".xlsx" or (suffix == ".zip" and sniff_suffix(local) == ".xlsx"):
        return [xlsx_text(local)]
    if suffix == ".zip":
        return [zip_listing(local)]
    if suffix == ".html":
        import trafilatura

        raw = local.read_text(encoding="utf-8", errors="replace")
        return ["## Testo HTML\n\n" + (trafilatura.extract(raw) or raw)]
    if suffix in {".md", ".txt"}:
        return ["## Testo\n\n" + local.read_text(encoding="utf-8", errors="replace")]
    return media_text([local], meta)


def resolve(url: str) -> str:
    try:
        return requests.head(url, headers=UA, allow_redirects=True, timeout=30).url
    except requests.RequestException:
        return url


def dispatch(item: dict, work: Path, meta: dict) -> list[str]:
    if not item["url"]:
        src = next((s for s in item["contesti"] if isinstance(s, dict) and s.get("path")), None)
        if src is None:  # A note saved without link or file: its own text is the content.
            meta["kind"] = "nota"
            notes = [s if isinstance(s, str) else s.get("contesto", "") for s in item["contesti"]]
            return ["## Appunto\n\n" + "\n\n".join(n for n in notes if n)]
        meta["kind"] = "file"
        return handle_file(ROOT / src["path"], work, meta)
    url = item["url"]
    if urlsplit(url).netloc in {"t.co", "vm.tiktok.com", "share.google", "maps.app.goo.gl", "tr.ee", "bit.ly"}:
        url = meta["final_url"] = resolve(url)
    host = urlsplit(url).netloc.removeprefix("www.")
    if host == "instagram.com":
        meta["kind"] = "instagram"
        return handle_instagram(url, work, meta)
    if host in {"youtube.com", "youtu.be", "m.youtube.com"}:
        meta["kind"] = "video"
        return handle_youtube(url, work, meta)
    if host == "github.com" and len(urlsplit(url).path.strip("/").split("/")) >= 2:
        meta["kind"] = "repo"
        return handle_github(url, work, meta)
    if gdoc_export_url(url):
        meta["kind"] = "articolo"
        return handle_gdoc(url, work, meta)
    meta["kind"] = "social" if host in LOGIN_WALL else "articolo"
    clip = clipped_text(item)
    try:
        parts = handle_web(url, work, meta)
    except Exception:
        if clip is None:
            raise
        parts = []
        meta["avviso"] = "pagina non leggibile"
    if clip is not None and meta.get("avviso"):  # The site blocked us, but the owner's browser saved the page.
        meta.pop("avviso")
        meta["testo_da"] = "copia del Web Clipper"
        return [f"## Testo (copia salvata con il Web Clipper)\n\n{clip}"]
    return parts


CLIP_FRONT = re.compile(r"\A---\s*\n.*?\n---\s*\n", re.S)


def clipped_text(item: dict) -> str | None:
    """Body of the note the Obsidian Web Clipper saved for this link, when it holds real content."""
    for ctx in item.get("contesti", []):
        if not isinstance(ctx, dict):  # Older catalog records keep plain-string contexts.
            continue
        path = ctx.get("path", "")
        if ctx.get("fonte") == "obsidian-inbox" and path.endswith(".md") and (ROOT / path).exists():
            body = CLIP_FRONT.sub("", (ROOT / path).read_text(encoding="utf-8", errors="replace"), count=1).strip()
            if len(body) >= 300:
                return body
    return None


def upload_originals(work: Path, item: dict, meta: dict, store: FtpStore | None) -> None:
    fonte = item["fonti"][0].replace("-file", "").replace("-dm", "")
    anno = (item.get("prima_data") or str(date.today()))[:4]
    originals = [f for f in work.iterdir() if f.is_file() and f.suffix.lower() in VIDEO | IMAGE | {".pdf", ".html", ".docx", ".xlsx", ".zip", ".txt"}]
    meta["ftp"], meta["hash"] = [], {}
    for f in originals:
        meta["hash"][f.name] = sha256(f)
        if store:
            meta["ftp"].append(store.upload(f, fonte, anno, f"{item['id']}-{f.name}"))
        else:
            local = STAGE / fonte / anno / f"{item['id']}-{f.name}"
            local.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, local)
            meta.setdefault("locale", []).append(str(local))


def process(item: dict, store: FtpStore | None) -> dict:
    dest = OUT / item["id"]
    dest.mkdir(parents=True, exist_ok=True)
    meta = {"id": item["id"], "url": item["url"], "fonti": item["fonti"], "prima_data": item["prima_data"],
            "contesti": [c.get("contesto", "") for c in item["contesti"]], "data_analisi": str(date.today())}
    with tempfile.TemporaryDirectory(dir=OUT) as tmp:
        work = Path(tmp)
        try:
            parts = dispatch(item, work, meta)
            (dest / "testo.md").write_text("\n\n".join(parts), encoding="utf-8")
            media = [f for f in sorted(work.iterdir()) if f.suffix.lower() in VIDEO | IMAGE]
            if media:
                thumbnail(media[0], dest / "miniatura.jpg")
            upload_originals(work, item, meta, store)
            meta["stato"] = "estratta"
            (dest / "errore.txt").unlink(missing_ok=True)  # A stale error from an earlier attempt would mislead the Scheda.
        except SessionLost:
            raise
        except Exception as exc:  # One broken link must not stop the batch.
            meta.update(stato="errore", errore=f"{type(exc).__name__}: {exc}"[:500])
            (dest / "errore.txt").write_text(traceback.format_exc(), encoding="utf-8")
    (dest / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    return meta


def reconnect(attempts: int = 5) -> FtpStore:
    """Open a new FTP connection, waiting out short network drops (e.g. after sleep)."""
    for n in range(attempts):
        try:
            return FtpStore()
        except (OSError, EOFError) as exc:
            if n == attempts - 1:
                raise
            print(f"  FTP non raggiungibile ({exc}), riprovo tra 60 s", flush=True)
            time.sleep(60)
    raise AssertionError("unreachable")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--catalog", type=Path, default=ROOT / "data" / "brain" / "catalog.jsonl")
    p.add_argument("--ids", type=Path, required=True, help="JSON list of catalog ids to process")
    p.add_argument("--no-ftp", action="store_true")
    p.add_argument("--redo", action="store_true", help="process items already extracted")
    a = p.parse_args()
    wanted = json.loads(a.ids.read_text(encoding="utf-8"))
    items = {c["id"]: c for c in map(json.loads, a.catalog.open(encoding="utf-8")) if c["id"] in wanted}
    if any(c["url"] and "instagram.com" in c["url"] for c in items.values()):
        export_cookies()
    store = None if a.no_ftp else FtpStore()
    ig_seen, ig_fails = False, 0
    try:
        for i, cid in enumerate(wanted, 1):
            done = OUT / cid / "meta.json"
            if not a.redo and done.exists() and json.loads(done.read_text(encoding="utf-8")).get("stato") == "estratta":
                continue
            if "instagram.com" in (items[cid]["url"] or ""):
                if ig_seen:
                    time.sleep(random.uniform(*IG_PAUSE))
                ig_seen = True
            if store:
                store.close()
                store = reconnect()  # Fresh connection per item: downloads and transcription outlast the FTP idle timeout.
            try:
                meta = process(items[cid], store)
            except SessionLost as exc:
                raise SystemExit(f"[{i}/{len(wanted)}] {cid}: Instagram ha chiuso la sessione ({exc}); rifare il login e rilanciare.")
            if meta.get("kind") == "instagram":
                # A checkpoint answers 400 like a removed post: several failures in a row mean the account is blocked.
                ig_fails = ig_fails + 1 if meta["stato"] == "errore" else 0
                if ig_fails >= IG_MAX_FAILS:
                    raise SystemExit(f"[{i}/{len(wanted)}] {IG_MAX_FAILS} errori Instagram di fila: controllare l'account e rilanciare.")
            print(f"[{i}/{len(wanted)}] {cid} {meta.get('kind')} {meta['stato']} {meta.get('errore', '')[:120]}", flush=True)
    finally:
        if store:
            store.close()


if __name__ == "__main__":
    main()
