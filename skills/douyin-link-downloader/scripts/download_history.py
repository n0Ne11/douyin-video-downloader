from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from uuid import uuid4


ArchiveKey = tuple[str, str, str]


@dataclass(frozen=True)
class BatchItem:
    post: tuple[str, str] | None
    result: dict


class MissingBatchError(Exception):
    pass


def safe_name(name: str) -> bool:
    return bool(name and name not in {".", ".."} and not any(mark in name for mark in "/\\:"))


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
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS downloads (
                    kind TEXT NOT NULL,
                    post_id TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    name TEXT NOT NULL,
                    info TEXT NOT NULL,
                    files TEXT NOT NULL,
                    PRIMARY KEY (kind, post_id, mode)
                );
                CREATE TABLE IF NOT EXISTS batch_runs (
                    id INTEGER PRIMARY KEY,
                    signature TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS batch_signatures ON batch_runs (signature, id);
                CREATE TABLE IF NOT EXISTS batch_numbers (
                    batch_id INTEGER PRIMARY KEY,
                    base INTEGER NOT NULL,
                    reserved_until INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS batch_items (
                    batch_id INTEGER NOT NULL,
                    position INTEGER NOT NULL,
                    kind TEXT,
                    post_id TEXT,
                    result TEXT NOT NULL,
                    PRIMARY KEY (batch_id, position)
                );
                CREATE TABLE IF NOT EXISTS album_parts (
                    post_id TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    slot TEXT NOT NULL,
                    source_id TEXT NOT NULL,
                    cache_file TEXT NOT NULL,
                    name TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    PRIMARY KEY (post_id, mode, slot)
                );
                CREATE TABLE IF NOT EXISTS stream_parts (
                    post_id TEXT NOT NULL,
                    source_id TEXT NOT NULL,
                    cache_file TEXT NOT NULL,
                    validator TEXT NOT NULL,
                    total INTEGER NOT NULL,
                    size INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    PRIMARY KEY (post_id, source_id)
                );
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

    def begin_batch(self, links: list[str], *, still_only: bool, retry: bool, append: bool = False):
        # Preserve the original signature for batches created before --append.
        identity = [still_only, links, "append"] if append else [still_only, links]
        signature = hashlib.sha256(json.dumps(identity).encode("utf-8")).hexdigest()
        previous = {}
        base = 0
        with self.connection(write=True) as connection:
            attempt = connection.execute(
                "INSERT INTO batch_runs (signature) VALUES (?)", (signature,)
            ).lastrowid
            if retry:
                parent = connection.execute(
                    "SELECT MAX(id) FROM batch_runs WHERE signature = ? AND id < ?", (signature, attempt)
                ).fetchone()[0]
                if parent is None:
                    raise MissingBatchError("找不到这批输入的记录，请核对链接顺序、输出目录、--append 和 --still-only")
                if append:
                    base = connection.execute("SELECT base FROM batch_numbers WHERE batch_id = ?", (parent,)).fetchone()[0]
                    connection.execute("UPDATE batch_numbers SET reserved_until = 0 WHERE batch_id = ?", (parent,))
                connection.execute("""
                    INSERT INTO batch_items (batch_id, position, kind, post_id, result)
                    SELECT ?, position, kind, post_id, result FROM batch_items WHERE batch_id = ?
                """, (attempt, parent))
                previous = {
                    position: BatchItem((kind, post_id) if kind and post_id else None, json.loads(result))
                    for position, kind, post_id, result in connection.execute(
                        "SELECT position, kind, post_id, result FROM batch_items WHERE batch_id = ?", (attempt,)
                    )
                }
            elif append:
                highest = max((int(match[1]) for item in self.output.iterdir()
                               if (match := re.match(r"^([0-9]{2,9}) - ", item.name))), default=0)
                reserved = connection.execute("SELECT MAX(reserved_until) FROM batch_numbers").fetchone()[0] or 0
                base = max(highest, reserved)
            if append:
                connection.execute("INSERT INTO batch_numbers VALUES (?, ?, ?)", (attempt, base, base + len(links)))
        return attempt, previous, base

    def finish_append(self, attempt: int) -> None:
        # Completed and duplicate entries already have files on disk.
        with self.connection(write=True) as connection:
            connection.execute("UPDATE batch_numbers SET reserved_until = 0 WHERE batch_id = ?", (attempt,))

    def save_batch_item(self, attempt: int, position: int, item: BatchItem) -> None:
        kind, post_id = item.post or (None, None)
        with self.connection(write=True) as connection:
            connection.execute("""
                INSERT OR REPLACE INTO batch_items (batch_id, position, kind, post_id, result)
                VALUES (?, ?, ?, ?, ?)
            """, (attempt, position, kind, post_id, json.dumps(item.result)))

    def verified_result(self, connection, key: ArchiveKey) -> dict | None:
        row = connection.execute(
            "SELECT name, info, files FROM downloads WHERE kind = ? AND post_id = ? AND mode = ?", key
        ).fetchone()
        if row is None:
            return None
        name, info, files = row
        if not safe_name(name):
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
        info = {**info, "origin": "downloaded" if name is not None else "adopted"}
        cached = []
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
            if key[0] == "note":
                cached = [row[0] for row in connection.execute(
                    "SELECT cache_file FROM album_parts WHERE post_id = ? AND mode = ?", key[1:]
                )]
                connection.execute("DELETE FROM album_parts WHERE post_id = ? AND mode = ?", key[1:])
            elif key[0] == "video":
                cached = self.pop_streams(connection, key[1])
        for cache_file in cached:
            self.remove_part_file(cache_file)
        result = {**info, "kind": key[0], "file": destination.name}
        if name is None:
            result["reused"] = True
        return result

    def part_directory(self) -> Path:
        directory = self.output / ".douyin-parts"
        if directory.is_symlink() or directory.resolve() != directory:
            raise OSError("Media cache is outside the output directory")
        return directory

    def remove_part_file(self, name: str) -> None:
        if re.fullmatch(r"[0-9a-f]{32}", name):
            try:
                (self.part_directory() / name).unlink(missing_ok=True)
            except OSError:
                pass

    @staticmethod
    def pop_streams(connection, post_id: str) -> list[str]:
        names = [row[0] for row in connection.execute(
            "SELECT cache_file FROM stream_parts WHERE post_id = ?", (post_id,)
        )]
        connection.execute("DELETE FROM stream_parts WHERE post_id = ?", (post_id,))
        return names

    def discard_streams(self, post_id: str) -> None:
        with self.connection(write=True) as connection:
            names = self.pop_streams(connection, post_id)
        for name in names:
            self.remove_part_file(name)

    def stream_sizes(self, post_id: str) -> dict[str, int]:
        with self.connection() as connection:
            return dict(connection.execute("SELECT source_id, size FROM stream_parts WHERE post_id = ?", (post_id,)))

    def restore_stream(self, post_id: str, source_id: str, target: Path):
        """Copy only the committed prefix. A killed writer may have appended more bytes."""
        with self.connection() as connection:
            row = connection.execute("""
                SELECT cache_file, validator, total, size, sha256 FROM stream_parts
                WHERE post_id = ? AND source_id = ?
            """, (post_id, source_id)).fetchone()
        if not row:
            return None
        name, validator, total, size, checksum = row
        if not re.fullmatch(r"[0-9a-f]{32}", name) or not 0 < size <= total:
            return None
        source = self.part_directory() / name
        digest = hashlib.sha256()
        try:
            if source.is_symlink() or source.resolve() != source or not source.is_file():
                return None
            with source.open("rb") as saved, target.open("xb") as output:
                remaining = size
                while remaining:
                    data = saved.read(min(remaining, 1024 * 1024))
                    if not data:
                        break
                    output.write(data)
                    digest.update(data)
                    remaining -= len(data)
        except FileNotFoundError:
            # Another batch may have published the finished video.
            return None
        if remaining or digest.hexdigest() != checksum:
            target.unlink()
            return None
        return validator, total, size, digest

    def checkpoint_stream(self, post_id: str, source_id: str, source: Path, validator: str,
                          total: int, size: int, checksum: str, *, final: bool) -> None:
        """Keep a link to a private, append-only staging file, or copy once on filesystems without links."""
        directory = self.part_directory()
        directory.mkdir(exist_ok=True)
        previous = None
        created = None
        try:
            with self.connection(write=True) as connection:
                row = connection.execute(
                    "SELECT cache_file FROM stream_parts WHERE post_id = ? AND source_id = ?",
                    (post_id, source_id)
                ).fetchone()
                if not row and self.verified_result(connection, ("video", post_id, "original")):
                    return
                if row and re.fullmatch(r"[0-9a-f]{32}", row[0]):
                    previous = row[0]
                cached = directory / previous if previous else None
                if cached and not cached.is_symlink() and cached.is_file() and cached.samefile(source):
                    name = previous
                else:
                    name = uuid4().hex
                    destination = directory / name
                    try:
                        os.link(source, destination)
                        created = name
                    except OSError:
                        if not final:
                            return
                        with destination.open("xb") as out, source.open("rb") as stream:
                            created = name
                            shutil.copyfileobj(stream, out)
                connection.execute("""
                    INSERT OR REPLACE INTO stream_parts (post_id, source_id, cache_file, validator, total, size, sha256)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (post_id, source_id, name, validator, total, size, checksum))
        except BaseException:
            if created:
                self.remove_part_file(created)
            raise
        if previous and previous != name:
            self.remove_part_file(previous)

    def restore_part(self, key: ArchiveKey, slot: str, source_id: str, directory: Path) -> bool:
        # Publication cannot remove the cached file while it is being restored.
        with self.connection(write=True) as connection:
            row = connection.execute("""
                SELECT cache_file, name, fingerprint FROM album_parts
                WHERE post_id = ? AND mode = ? AND slot = ? AND source_id = ?
            """, (*key[1:], slot, source_id)).fetchone()
            if row is None:
                return False
            cache_file, name, digest = row
            if not re.fullmatch(r"[0-9a-f]{32}", cache_file) or not safe_name(name):
                return False
            path = self.part_directory() / cache_file
            try:
                if fingerprint(path) != json.loads(digest):
                    return False
            except (OSError, RuntimeError, ValueError):
                return False
            shutil.copyfile(path, directory / name)
            return True

    def remember_part(self, key: ArchiveKey, slot: str, source_id: str, media: Path) -> None:
        digest = fingerprint(media)
        cache_name = uuid4().hex
        directory = self.part_directory()
        directory.mkdir(exist_ok=True)
        cache_file = directory / cache_name
        previous = None
        try:
            with self.connection(write=True) as connection:
                if self.verified_result(connection, key):
                    return
                previous = connection.execute("""
                    SELECT cache_file FROM album_parts WHERE post_id = ? AND mode = ? AND slot = ?
                """, (*key[1:], slot)).fetchone()
                shutil.copyfile(media, cache_file)
                connection.execute("""
                    INSERT OR REPLACE INTO album_parts (post_id, mode, slot, source_id, cache_file, name, fingerprint)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (*key[1:], slot, source_id, cache_name, media.name, json.dumps(digest)))
        except BaseException:
            self.remove_part_file(cache_name)
            raise
        if previous is not None:
            self.remove_part_file(previous[0])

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
