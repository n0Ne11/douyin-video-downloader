from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from itertools import count
from pathlib import Path


ArchiveKey = tuple[str, str, str]


def fingerprint(path: Path) -> dict:
    if path.resolve(strict=True) != path or not path.is_file():
        raise OSError("Expected a regular media file inside the output directory")
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        return {"size": size, "sha256": hashlib.file_digest(stream, "sha256").hexdigest()}


def fingerprints(artifact: Path) -> dict:
    if artifact.resolve(strict=True) != artifact:
        raise OSError("Media paths must not redirect outside the output directory")
    if artifact.is_file():
        return {"": fingerprint(artifact)}
    return {file.name: fingerprint(file) for file in artifact.iterdir()}


class DownloadHistory:
    def __init__(self, output: Path):
        self.output = output
        self.database = output / ".douyin-history.sqlite3"
        with self.connection() as connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS downloads (
                    kind TEXT NOT NULL,
                    post_id TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    name TEXT NOT NULL,
                    info TEXT NOT NULL,
                    files TEXT NOT NULL,
                    PRIMARY KEY (kind, post_id, mode)
                )
            """)

    @contextmanager
    def connection(self, *, write: bool = False):
        if self.database.is_symlink() or self.database.resolve() != self.database:
            raise OSError("Download history is outside the output directory")
        with closing(sqlite3.connect(self.database, timeout=30)) as connection, connection:
            if write:
                connection.execute("BEGIN IMMEDIATE")
            yield connection

    def lookup(self, key: ArchiveKey) -> dict | None:
        with self.connection() as connection:
            return self.verified_result(connection, key)

    def verified_result(self, connection, key: ArchiveKey) -> dict | None:
        row = connection.execute(
            "SELECT name, info, files FROM downloads WHERE kind = ? AND post_id = ? AND mode = ?", key
        ).fetchone()
        if row is None:
            return None
        name, info, files = row
        if not name or name in {".", ".."} or any(mark in name for mark in "/\\:"):
            return None
        try:
            artifact = self.output / name
            expected = json.loads(files)
            if not expected or fingerprints(artifact) != expected:
                return None
            return {**json.loads(info), "kind": key[0], "file": name, "reused": True}
        except (OSError, RuntimeError, TypeError, ValueError):
            return None

    def legacy_paths(self, key: ArchiveKey) -> list[Path]:
        with self.connection() as connection:
            registered = {row[0] for row in connection.execute(
                "SELECT name FROM downloads WHERE kind = ? AND post_id = ?", key[:2]
            )}
        extension = r"\.mp4" if key[0] == "video" else ""
        pattern = re.compile(rf"[0-9]{{2,}} - .+ \[{re.escape(key[1])}\]{extension}")
        candidates = []
        for path in sorted(self.output.iterdir()):
            if path.name not in registered and pattern.fullmatch(path.name) and not path.is_symlink():
                candidates.append(path)
        return candidates

    def record(self, key: ArchiveKey, source: Path, info: dict, *, name: str | None = None) -> dict:
        files = fingerprints(source)
        if not files:
            raise OSError("No media files to record")
        with self.connection(write=True) as connection:
            # Serialize publication and check if another process finished this post first.
            if existing := self.verified_result(connection, key):
                return existing
            destination = self.place(source, name) if name is not None else source
            connection.execute("""
                INSERT INTO downloads (kind, post_id, mode, name, info, files)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (kind, post_id, mode) DO UPDATE
                    SET name = excluded.name, info = excluded.info, files = excluded.files
                """, (*key, destination.name, json.dumps(info), json.dumps(files)))
        result = {**info, "kind": key[0], "file": destination.name}
        if name is None:
            result["reused"] = True
        return result

    def place(self, source: Path, name: str) -> Path:
        title, suffix = name.rsplit(" [", 1)
        for number in count(1):
            numbered = title if number == 1 else f"{title} ({number})"
            destination = self.output / f"{numbered} [{suffix}"
            if destination.exists() or destination.is_symlink():
                continue
            try:
                if os.name != "nt" and source.is_file():
                    # POSIX rename can replace a file. Linking is atomic and exclusive.
                    os.link(source, destination)
                else:
                    source.rename(destination)
                return destination
            except FileExistsError:
                continue
