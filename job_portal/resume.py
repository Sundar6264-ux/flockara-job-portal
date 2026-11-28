"""Pull plain text out of an uploaded resume.

Three formats, in order of how reliably they work:

  .txt   trivial
  .docx  a zip of XML - handled with the standard library, no dependency
  .pdf   needs pypdf; if it isn't installed the caller is told to paste instead

Pasting the text is always available and always works, so an unparseable file
is an inconvenience rather than a dead end.
"""

from __future__ import annotations

import io
import re
import zipfile
from xml.etree import ElementTree

MAX_BYTES = 8 * 1024 * 1024

_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


class ResumeError(Exception):
    """Could not read the uploaded file."""


def _from_docx(data: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            xml = zf.read("word/document.xml")
    except (zipfile.BadZipFile, KeyError) as exc:
        raise ResumeError("That .docx could not be opened.") from exc
    root = ElementTree.fromstring(xml)
    lines = []
    for para in root.iter(f"{_W_NS}p"):
        text = "".join(node.text or "" for node in para.iter(f"{_W_NS}t"))
        if text.strip():
            lines.append(text.strip())
    return "\n".join(lines)


def _from_pdf(data: bytes) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise ResumeError(
            "PDF support needs pypdf. Install it, or paste your resume text instead."
        ) from exc
    try:
        reader = PdfReader(io.BytesIO(data))
        return "\n".join((page.extract_text() or "") for page in reader.pages)
    except Exception as exc:  # pypdf raises a wide range on malformed files
        raise ResumeError("That PDF could not be read. Try pasting the text.") from exc


def extract_text(filename: str, data: bytes) -> str:
    if not data:
        raise ResumeError("The uploaded file was empty.")
    if len(data) > MAX_BYTES:
        raise ResumeError("That file is larger than 8 MB.")

    name = (filename or "").lower()
    if name.endswith(".docx"):
        text = _from_docx(data)
    elif name.endswith(".pdf"):
        text = _from_pdf(data)
    elif name.endswith((".txt", ".md", ".text")) or not name:
        text = data.decode("utf-8", errors="replace")
    else:
        raise ResumeError("Upload a .txt, .md, .pdf or .docx file, or paste the text.")

    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) < 40:
        raise ResumeError(
            "Almost no text came out of that file - it may be a scanned image. "
            "Paste the text instead."
        )
    return text


_NAME_STOP = {"resume", "cv", "curriculum", "vitae", "profile"}


def guess_candidate_name(text: str, fallback: str = "candidate") -> str:
    """Best-effort name for the download filename: the first line that reads
    like a person's name. Wrong guesses are harmless - the field is editable."""
    for line in (text or "").splitlines()[:8]:
        line = line.strip()
        if not (2 <= len(line.split()) <= 4) or len(line) > 60:
            continue
        if any(ch.isdigit() or ch in "@|/" for ch in line):
            continue
        words = [w for w in re.split(r"\s+", line) if w]
        if any(w.lower().strip(":") in _NAME_STOP for w in words):
            continue
        if all(re.fullmatch(r"[A-Za-z][A-Za-z.'\-]*", w) for w in words):
            return " ".join(w.capitalize() for w in words)
    return fallback
