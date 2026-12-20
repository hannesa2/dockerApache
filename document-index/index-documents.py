#!/usr/bin/env python3
"""Build a local read-only source document index outside the ownCloud tree."""

from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from typing import Iterable


DEFAULT_SOURCE = Path("/daten/beelink-runtime/rootfs/daten/owncloud/data/hannes/files/privateDok")
DEFAULT_OUTPUT = Path("/daten/beelink-runtime/rootfs/daten/document-index/hannes")
TEXT_EXTENSIONS = {
    ".csv", ".htm", ".html", ".ini", ".json", ".log", ".md", ".rst",
    ".tex", ".text", ".txt", ".tsv", ".xml", ".yaml", ".yml",
}
PDF_EXTENSIONS = {".pdf"}
WORD_EXTENSIONS = {".doc", ".docx", ".odt", ".rtf"}
IMAGE_EXTENSIONS = {".bmp", ".gif", ".jpeg", ".jpg", ".png", ".tif", ".tiff", ".webp"}
SUPPORTED_EXTENSIONS = TEXT_EXTENSIONS | PDF_EXTENSIONS | WORD_EXTENSIONS | IMAGE_EXTENSIONS


def command_exists(name: str) -> bool:
    return shutil.which(name) is not None


def read_text(path: Path) -> str:
    data = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-16", "cp1252", "iso-8859-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            pass
    return data.decode("utf-8", errors="replace")


def run_text(command: list[str]) -> str:
    result = subprocess.run(command, check=True, capture_output=True, text=True)
    return result.stdout


def extract_pdf(path: Path, temporary: Path, language: str) -> str:
    if not command_exists("pdftotext"):
        raise RuntimeError("pdftotext is required for PDF files")
    text_file = temporary / "document.txt"
    result = subprocess.run(
        ["pdftotext", "-layout", str(path), str(text_file)],
        check=False,
        capture_output=True,
        text=True,
    )
    text = text_file.read_text(errors="replace") if text_file.exists() else ""
    if text.strip():
        return text
    if not command_exists("ocrmypdf"):
        raise RuntimeError("PDF has no text; ocrmypdf is required for OCR")
    ocr_file = temporary / "document-ocr.pdf"
    subprocess.run(
        ["ocrmypdf", "--skip-text", "--deskew", "-l", language, str(path), str(ocr_file)],
        check=True,
        capture_output=True,
        text=True,
    )
    return run_text(["pdftotext", "-layout", str(ocr_file), "-"])


def extract_word(path: Path, temporary: Path) -> str:
    if path.suffix.lower() == ".docx" and command_exists("pandoc"):
        return run_text(["pandoc", str(path), "-t", "plain", "--from", "auto"])
    if command_exists("libreoffice"):
        subprocess.run(
            [
                "libreoffice", "--headless", "--convert-to", "txt",
                "--outdir", str(temporary), str(path),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        converted = temporary / (path.stem + ".txt")
        if converted.exists():
            return converted.read_text(errors="replace")
    raise RuntimeError("pandoc or libreoffice is required for document files")


def extract_image(path: Path, language: str) -> str:
    if not command_exists("tesseract"):
        raise RuntimeError("tesseract is required for image files")
    return run_text(["tesseract", str(path), "stdout", "-l", language])


def extract(path: Path, temporary: Path, language: str) -> str:
    suffix = path.suffix.lower()
    if suffix in TEXT_EXTENSIONS:
        return read_text(path)
    if suffix in PDF_EXTENSIONS:
        return extract_pdf(path, temporary, language)
    if suffix in WORD_EXTENSIONS:
        return extract_word(path, temporary)
    if suffix in IMAGE_EXTENSIONS:
        return extract_image(path, language)
    raise ValueError(f"Unsupported file type: {path.suffix}")


def source_files(source: Path) -> Iterable[Path]:
    for root, directories, files in os.walk(source, followlinks=False):
        directories[:] = sorted(name for name in directories if not name.startswith("."))
        for name in sorted(files):
            path = Path(root) / name
            if path.is_symlink() or path.suffix.lower() not in SUPPORTED_EXTENSIONS:
                continue
            yield path


def database(output: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(output / "documents.sqlite3")
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS documents (
            id INTEGER PRIMARY KEY,
            relative_path TEXT NOT NULL UNIQUE,
            size INTEGER NOT NULL,
            mtime_ns INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            text TEXT NOT NULL,
            error TEXT
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
            relative_path, text
        );
        """
    )
    return connection


def process(source: Path, output: Path, language: str, force: bool) -> tuple[int, int]:
    connection = database(output)
    seen: set[str] = set()
    processed = skipped = 0
    temporary_root = output / "tmp"
    temporary_root.mkdir(mode=0o700, exist_ok=True)
    try:
        for path in source_files(source):
            relative = path.relative_to(source).as_posix()
            seen.add(relative)
            stat = path.stat()
            old = connection.execute(
                "SELECT id, size, mtime_ns FROM documents WHERE relative_path = ?",
                (relative,),
            ).fetchone()
            if old and not force and old[1:] == (stat.st_size, stat.st_mtime_ns):
                skipped += 1
                continue
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            temporary = Path(tempfile.mkdtemp(prefix="extract-", dir=temporary_root))
            error = None
            try:
                text = extract(path, temporary, language)
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                text = ""
                error = str(exc)
            finally:
                shutil.rmtree(temporary)
            row = connection.execute(
                "SELECT id FROM documents WHERE relative_path = ?", (relative,)
            ).fetchone()
            if row:
                connection.execute(
                    "DELETE FROM documents_fts WHERE rowid = ?", (row[0],)
                )
                connection.execute(
                    """
                    UPDATE documents SET size=?, mtime_ns=?, sha256=?, text=?, error=?
                    WHERE id=?
                    """,
                    (stat.st_size, stat.st_mtime_ns, digest.hexdigest(), text, error, row[0]),
                )
                document_id = row[0]
            else:
                cursor = connection.execute(
                    """
                    INSERT INTO documents(relative_path, size, mtime_ns, sha256, text, error)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (relative, stat.st_size, stat.st_mtime_ns, digest.hexdigest(), text, error),
                )
                document_id = cursor.lastrowid
            connection.execute(
                "INSERT INTO documents_fts(rowid, relative_path, text) VALUES (?, ?, ?)",
                (document_id, relative, text),
            )
            processed += 1
            print(f"{'ERROR' if error else 'OK'} {relative}", flush=True)
        stale = connection.execute("SELECT id, relative_path FROM documents").fetchall()
        for document_id, relative in stale:
            if relative not in seen:
                connection.execute("DELETE FROM documents_fts WHERE rowid = ?", (document_id,))
                connection.execute("DELETE FROM documents WHERE id = ?", (document_id,))
        connection.commit()
    finally:
        connection.close()
        shutil.rmtree(temporary_root, ignore_errors=True)
    return processed, skipped


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--language", default="deu+eng")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    source = args.source.resolve()
    output = args.output.resolve()
    if not source.is_dir():
        parser.error(f"source directory does not exist: {source}")
    if output == source or source in output.parents:
        parser.error("output must be outside the source directory")
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.umask(0o077)
    processed, skipped = process(source, output, args.language, args.force)
    print(f"Indexed {processed} files; skipped {skipped} unchanged files.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
