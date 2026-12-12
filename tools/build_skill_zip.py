from __future__ import annotations

import argparse
import io
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


SKILL_NAME = "douyin-link-downloader"
SKILL_FILES = (
    "SKILL.md",
    "requirements.txt",
    "requirements-video.txt",
    "requirements-bilibili.txt",
    "scripts/bilibili.py",
    "scripts/bilibili_streams.py",
    "scripts/download_http.py",
    "scripts/download.py",
    "scripts/download_errors.py",
    "scripts/download_history.py",
    "scripts/setup.py",
)


def build_skill_zip(files: dict[str, bytes]) -> bytes:
    stream = io.BytesIO()
    with ZipFile(stream, "w", compression=ZIP_DEFLATED) as archive:
        for name in SKILL_FILES:
            entry = ZipInfo(f"{SKILL_NAME}/{name}")
            entry.compress_type = ZIP_DEFLATED
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, files[name])
    result = stream.getvalue()
    with ZipFile(io.BytesIO(result)) as archive:
        if archive.testzip() is not None:
            raise ValueError("The Skill ZIP did not pass its integrity check")
    return result


def main():
    parser = argparse.ArgumentParser(description="Build the importable Douyin and Bilibili downloader Skill ZIP")
    parser.add_argument("--output", type=Path, required=True, help="Location for the ZIP file")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1] / "skills" / SKILL_NAME
    files = {name: (root / name).read_text(encoding="utf-8").encode("utf-8") for name in SKILL_FILES}
    package = build_skill_zip(files)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    if args.output.exists():
        if args.output.read_bytes() != package:
            parser.error("The output already exists with different contents")
    else:
        with args.output.open("xb") as file:
            file.write(package)


if __name__ == "__main__":
    main()
