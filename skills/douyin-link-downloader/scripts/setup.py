"""Configure a project-local runtime for Douyin and Bilibili downloads."""

import argparse
import os
from pathlib import Path
import subprocess
import sys
import venv


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--venv", type=Path, default=Path(".douyin-venv"),
                        help="Virtual environment directory, relative to the current project by default")
    parser.add_argument("--no-browser", action="store_true",
                        help="Install the Python dependencies without downloading Chromium")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--bilibili", action="store_true", help="Also install the Bilibili MP4 download tools")
    mode.add_argument("--bilibili-only", action="store_true",
                      help="Install only the Bilibili tools and video validation, without Playwright or Pillow")
    args = parser.parse_args()
    if sys.version_info < (3, 11):
        parser.error("Python 3.11 or later is required; Python 3.12 is tested.")

    location = args.venv.resolve()
    if location.exists() and not (location / "pyvenv.cfg").is_file():
        if not location.is_dir() or any(location.iterdir()):
            parser.error("--venv must be a virtual environment or an empty directory")
    interpreter = location / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    skill = Path(__file__).resolve().parents[1]
    base = "requirements-video.txt" if args.bilibili_only else "requirements.txt"
    requirements = ["-r", str(skill / base)]
    if args.bilibili or args.bilibili_only:
        requirements.extend(["-r", str(skill / "requirements-bilibili.txt")])
    browser_environment = dict(os.environ)
    browser_environment.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(location / "playwright-browsers"))
    try:
        if not interpreter.is_file():
            venv.EnvBuilder(with_pip=True).create(location)
        subprocess.run(
            [str(interpreter), "-m", "pip", "--disable-pip-version-check", "install",
             "--no-input", "--no-cache-dir", "--require-hashes", "--only-binary=:all:",
             *requirements],
            check=True,
        )
        if not (args.no_browser or args.bilibili_only):
            subprocess.run(
                [str(interpreter), "-m", "playwright", "install", "--only-shell", "chromium"],
                env=browser_environment,
                check=True,
            )
    except (OSError, subprocess.CalledProcessError):
        print("Runtime setup failed. See the dependency installation error above.", file=sys.stderr)
        return 1

    print(f"Python interpreter: {interpreter}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
