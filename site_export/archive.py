"""Write a Playwright-compatible HAR ZIP with deduplicated response bodies."""

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from http import HTTPStatus
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

from . import __version__


def headers_list(headers: dict[str, str]) -> list[dict[str, str]]:
    return [{"name": name, "value": value} for name, value in headers.items()]


@dataclass(frozen=True)
class RecordedResponse:
    url: str
    method: str
    status: int
    headers: dict[str, str]
    resource: str
    size: int

    @property
    def content_type(self) -> str:
        return self.headers.get("content-type", "")


class Archive:
    def __init__(self, path: Path):
        self.path = path
        self.lock = sqlite3.connect(path.parent / ".capture-lock.sqlite", timeout=0.1)
        self.database = None

    def __enter__(self):
        try:
            self.lock.execute("BEGIN IMMEDIATE")
            self.database = sqlite3.connect(self.path.parent / "capture.sqlite")
            self.database.executescript("""
                CREATE TABLE IF NOT EXISTS bodies (name TEXT PRIMARY KEY, body BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS responses (entry TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS state (name TEXT PRIMARY KEY, value TEXT NOT NULL);
            """)
            return self
        except BaseException:
            if self.database is not None:
                self.database.close()
            self.lock.close()
            raise

    def __exit__(self, *_):
        try:
            self.database.close()
        finally:
            self.lock.close()

    def get(self, name, default=None):
        row = self.database.execute("SELECT value FROM state WHERE name = ?", (name,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, name, value):
        with self.database:
            self.database.execute("INSERT OR REPLACE INTO state VALUES (?, ?)", (name, json.dumps(value)))

    def entries(self):
        for (entry,) in self.database.execute("SELECT entry FROM responses ORDER BY rowid"):
            yield json.loads(entry)

    def response_count(self):
        return self.database.execute("SELECT COUNT(*) FROM responses").fetchone()[0]

    def last_response(self):
        return self.database.execute("SELECT COALESCE(MAX(rowid), 0) FROM responses").fetchone()[0]

    def discard_after(self, row):
        """Forget responses newer than `row`, so that resume requests them again."""
        with self.database:
            self.database.execute("DELETE FROM responses WHERE rowid > ?", (row,))
            kept = {(entry["response"]["content"].get("_file"),) for entry in self.entries()}
            unused = set(self.database.execute("SELECT name FROM bodies")) - kept
            self.database.executemany("DELETE FROM bodies WHERE name = ?", unused)

    def publish(self):
        temporary = self.path.with_suffix(".tmp")
        with ZipFile(temporary, mode="w", compression=ZIP_DEFLATED, compresslevel=3) as file:
            for name, body in self.database.execute("SELECT name, body FROM bodies"):
                file.writestr(name, body)
            contents = {"log": {
                "version": "1.2",
                "creator": {"name": "Site Export", "version": __version__},
                "entries": list(self.entries()),
            }}
            file.writestr("site.har", json.dumps(contents, ensure_ascii=False))
        temporary.replace(self.path)

    def add(self, method, url, request_headers, status, response_headers, body, elapsed, started=None):
        content = {"size": len(body), "mimeType": response_headers.get("content-type", "")}
        resource = ""
        if body:
            resource = "resources/" + hashlib.sha256(body).hexdigest()
            content["_file"] = resource
        else:
            content["text"] = ""
        try:
            status_text = HTTPStatus(status).phrase
        except ValueError:
            status_text = ""
        entry = {
            "startedDateTime": started or datetime.now(timezone.utc).isoformat(),
            "time": round(elapsed * 1000, 2),
            "request": {
                "method": method, "url": url, "httpVersion": "HTTP/1.1",
                "headers": headers_list(request_headers), "cookies": [],
                "queryString": [{"name": key, "value": value}
                                for key, value in parse_qsl(urlsplit(url).query, keep_blank_values=True)],
                "headersSize": -1, "bodySize": 0,
            },
            "response": {
                "status": status, "statusText": status_text, "httpVersion": "HTTP/1.1",
                "headers": headers_list(response_headers), "cookies": [], "content": content,
                "redirectURL": response_headers.get("location", ""),
                "headersSize": -1, "bodySize": len(body),
            },
            "cache": {}, "timings": {"send": 0, "wait": round(elapsed * 1000, 2), "receive": 0},
        }
        with self.database:
            if resource:
                self.database.execute("INSERT OR IGNORE INTO bodies VALUES (?, ?)", (resource, body))
            self.database.execute("INSERT INTO responses VALUES (?)", (json.dumps(entry, ensure_ascii=False),))
        return RecordedResponse(url, method, status, response_headers, resource, len(body))

    def read(self, response: RecordedResponse) -> bytes:
        if not response.resource:
            return b""
        return self.database.execute("SELECT body FROM bodies WHERE name = ?", (response.resource,)).fetchone()[0]
