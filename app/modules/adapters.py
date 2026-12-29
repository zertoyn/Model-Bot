from __future__ import annotations

import io
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from xml.etree import ElementTree

SUPPORTED_DOCUMENT_SUFFIXES = {
    ".pdf", ".docx", ".html", ".htm", ".txt", ".md", ".csv", ".json",
    ".xml", ".log", ".py", ".yaml", ".yml", ".toml", ".ini",
}
MAX_DOCUMENT_BYTES = 25 * 1024 * 1024


class _VisibleText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._hidden_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.casefold() in {"script", "style", "noscript"}:
            self._hidden_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.casefold() in {"script", "style", "noscript"} and self._hidden_depth:
            self._hidden_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._hidden_depth:
            return
        value = data.strip()
        if value:
            self.parts.append(value)


def chunk_document_text(
    text: str,
    chunk_chars: int = 3000,
    overlap_chars: int = 0,
    strategy: str = "paragraph",
) -> list[str]:
    if not 256 <= chunk_chars <= 12_000:
        raise ValueError("chunk_chars must be between 256 and 12000")
    if not 0 <= overlap_chars < chunk_chars:
        raise ValueError("chunk_overlap_chars must be smaller than chunk_chars")
    if overlap_chars > chunk_chars // 2:
        raise ValueError("chunk_overlap_chars cannot exceed half of chunk_chars")
    if strategy not in {"paragraph", "fixed"}:
        raise ValueError("chunk_strategy must be 'paragraph' or 'fixed'")
    chunks: list[str] = []
    remaining = text.strip()
    while remaining:
        if len(remaining) <= chunk_chars:
            chunks.append(remaining)
            break
        boundary = chunk_chars
        if strategy == "paragraph":
            boundary = remaining.rfind("\n", 0, chunk_chars + 1)
            if boundary < chunk_chars // 2:
                boundary = remaining.rfind(" ", 0, chunk_chars + 1)
            if boundary < chunk_chars // 2:
                boundary = chunk_chars
        part = remaining[:boundary].strip()
        if part:
            chunks.append(part)
        next_start = max(1, boundary - overlap_chars)
        if overlap_chars:
            separator = remaining.find(" ", next_start, boundary)
            if separator != -1:
                next_start = separator + 1
        remaining = remaining[next_start:].strip()
    return chunks


def extract_document_text(
    path: Path,
    max_chars: int = 24000,
    max_bytes: int = MAX_DOCUMENT_BYTES,
) -> str:
    if not 1 <= max_chars <= 100000:
        raise ValueError("max_document_chars must be between 1 and 100000")
    if not 1 <= max_bytes <= MAX_DOCUMENT_BYTES:
        raise ValueError("max_file_bytes must be between 1 and 25 MiB")
    if path.suffix.casefold() not in SUPPORTED_DOCUMENT_SUFFIXES:
        suffix = path.suffix.casefold()
        raise RuntimeError(
            f"Unsupported document type '{suffix or 'unknown'}'; supported: "
            "PDF, DOCX, TXT, Markdown, CSV, JSON, XML, HTML, YAML, TOML, INI, Python and log"
        )
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError("The uploaded document is empty")
    if path.stat().st_size > max_bytes:
        raise RuntimeError("The uploaded document exceeds the configured file-size limit")
    suffix = path.suffix.casefold()
    data = path.read_bytes()
    if suffix == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError as exc:
            raise RuntimeError("PDF support requires the pypdf package") from exc
        try:
            reader = PdfReader(io.BytesIO(data))
            text = "\n".join(page.extract_text() or "" for page in reader.pages)
        except Exception as exc:
            raise RuntimeError("Could not extract text from this PDF") from exc
    elif suffix == ".docx":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                if sum(info.file_size for info in archive.infolist()) > 100 * 1024 * 1024:
                    raise RuntimeError("DOCX expands beyond the safe extraction limit")
                document = ElementTree.fromstring(archive.read("word/document.xml"))
            text = "\n".join(
                "".join(node.itertext())
                for node in document.iter()
                if node.tag.endswith("}p")
            )
        except (KeyError, zipfile.BadZipFile, ElementTree.ParseError) as exc:
            raise RuntimeError("Could not extract text from this DOCX document") from exc
    elif suffix in {".html", ".htm"}:
        parser = _VisibleText()
        try:
            parser.feed(data.decode("utf-8-sig"))
        except UnicodeDecodeError as exc:
            raise RuntimeError("HTML documents must use UTF-8 encoding") from exc
        text = "\n".join(parser.parts)
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise RuntimeError("Text documents must use UTF-8 encoding") from exc
        if "\x00" in text:
            raise RuntimeError("Text documents must not contain binary data")
    text = text.strip()
    if not text:
        raise RuntimeError(
            "No selectable text was found; scanned PDFs require a configured OCR adapter"
        )
    return text[:max_chars]
