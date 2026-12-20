#!/usr/bin/env python3
"""Read-only MCP server for the private SQLite document index."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

from mcp.server.fastmcp import FastMCP


DEFAULT_DATABASE = Path(
    "/daten/beelink-runtime/rootfs/daten/document-index/hannes/documents.sqlite3"
)
MAX_RESULTS = 20
MAX_TEXT_CHARS = 12_000


def open_database(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise RuntimeError(f"Index database does not exist: {path}")
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def fts_query(query: str) -> str:
    terms = re.findall(r"\w+", query, flags=re.UNICODE)
    if not terms:
        raise ValueError("The search query must contain letters or numbers")
    return " OR ".join(f'"{term.replace(chr(34), chr(34) * 2)}"' for term in terms)


def create_server(database: Path) -> FastMCP:
    server = FastMCP("private-document-index")

    @server.tool()
    def search_documents(query: str, limit: int = 10) -> str:
        """Search indexed documents and return matching excerpts."""
        if not 1 <= limit <= MAX_RESULTS:
            raise ValueError(f"limit must be between 1 and {MAX_RESULTS}")
        with open_database(database) as connection:
            rows = connection.execute(
                """
                SELECT relative_path,
                       snippet(documents_fts, 1, '[', ']', ' … ', 40) AS excerpt
                FROM documents_fts
                WHERE documents_fts MATCH ?
                ORDER BY bm25(documents_fts)
                LIMIT ?
                """,
                (fts_query(query), limit),
            ).fetchall()
        return json.dumps(
            [{"path": row["relative_path"], "excerpt": row["excerpt"]} for row in rows],
            ensure_ascii=False,
        )

    @server.tool()
    def get_document(path: str, max_chars: int = MAX_TEXT_CHARS) -> str:
        """Return extracted text for one indexed relative path."""
        relative = Path(path)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("path must be a relative path inside the document index")
        if not 1 <= max_chars <= MAX_TEXT_CHARS:
            raise ValueError(f"max_chars must be between 1 and {MAX_TEXT_CHARS}")
        with open_database(database) as connection:
            row = connection.execute(
                "SELECT relative_path, text, error FROM documents WHERE relative_path = ?",
                (relative.as_posix(),),
            ).fetchone()
        if row is None:
            raise ValueError(f"Document is not indexed: {relative.as_posix()}")
        result: dict[str, Any] = {
            "path": row["relative_path"],
            "text": row["text"][:max_chars],
        }
        if row["error"]:
            result["error"] = row["error"]
        return json.dumps(result, ensure_ascii=False)

    @server.tool()
    def index_status() -> str:
        """Return counts of indexed documents and extraction errors."""
        with open_database(database) as connection:
            totals = connection.execute(
                """
                SELECT count(*) AS documents,
                       sum(CASE WHEN error IS NOT NULL THEN 1 ELSE 0 END) AS errors
                FROM documents
                """
            ).fetchone()
        return json.dumps(
            {"database": str(database), "documents": totals["documents"],
             "errors": totals["errors"] or 0},
            ensure_ascii=False,
        )

    return server


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=DEFAULT_DATABASE)
    args = parser.parse_args()
    create_server(args.database).run()


if __name__ == "__main__":
    main()
