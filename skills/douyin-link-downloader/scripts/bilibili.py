from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import subprocess
import sys
from contextlib import suppress
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from download_errors import DownloadError


SHORT_HOST = "b23.tv"
API_HOST = "api.bilibili.com"
PAGE_HOSTS = {SHORT_HOST, "bilibili.com", "www.bilibili.com", "m.bilibili.com"}
BVID = r"BV[A-Za-z0-9]{10}"
VIDEO_PATH = re.compile(r"/video/((?i:bv)[A-Za-z0-9]{10}|(?i:av)[0-9]{1,20})/?")
RESULT_ID = re.compile(rf"({BVID})(?:_p([1-9][0-9]{{0,5}}))?")
ARCHIVE_ID = re.compile(rf"({BVID})-p([1-9][0-9]{{0,5}})")


@dataclass(frozen=True)
class Video:
    bvid: str
    part: int

    @property
    def key(self) -> str:
        return f"{self.bvid}-p{self.part}"

    @property
    def url(self) -> str:
        return f"https://www.bilibili.com/video/{self.bvid}/?p={self.part}"

    @classmethod
    def from_key(cls, key: str) -> Video:
        if match := ARCHIVE_ID.fullmatch(key):
            return cls(match[1], int(match[2]))
        raise DownloadError("B 站作品编号无法识别", "invalid_link")


def allowed_url(url: str, *, api: bool = False) -> bool:
    try:
        address = urlsplit(url)
        hosts = {API_HOST} if api else PAGE_HOSTS
        return (address.scheme == "https" and address.hostname in hosts and address.username is None
                and address.password is None and address.port in {None, 443})
    except ValueError:
        return False


def clean_link(url: str) -> str:
    address = urlsplit(url)
    parts = parse_qs(address.query, keep_blank_values=True).get("p", [])
    query = urlencode([("p", value) for value in parts])
    return urlunsplit((address.scheme, address.netloc, address.path, query, ""))


def part_number(url: str) -> int | None:
    values = parse_qs(urlsplit(url).query, keep_blank_values=True).get("p")
    if values is None:
        return None
    if len(values) != 1 or not re.fullmatch(r"[0-9]{1,6}", values[0]) or int(values[0]) == 0:
        raise DownloadError("B 站分 P 编号不正确", "invalid_link")
    return int(values[0])


def resolve(url: str, open_url) -> Video:
    if not allowed_url(url):
        raise DownloadError("地址不是受支持的 B 站视频链接", "invalid_link")
    requested_part = part_number(url)
    address = urlsplit(url)
    if address.hostname == SHORT_HOST:
        if not re.fullmatch(r"/[A-Za-z0-9_-]{1,80}/?", address.path):
            raise DownloadError("B 站短链格式不正确", "invalid_link")
        with open_url(f"https://{SHORT_HOST}{address.path}") as response:
            url = response.geturl()
        if not allowed_url(url):
            raise DownloadError("B 站短链未指向支持的作品页", "invalid_link")
        address = urlsplit(url)
    match = VIDEO_PATH.fullmatch(address.path)
    if match is None:
        raise DownloadError("链接未指向 B 站普通视频页", "invalid_link")
    part = requested_part or part_number(url) or 1
    identifier = match[1]
    bvid = "BV" + identifier[2:] if identifier[:2].lower() == "bv" else bv_from_av(identifier[2:], open_url)
    return Video(bvid, part)


def bv_from_av(aid: str, open_url) -> str:
    try:
        with open_url(f"https://{API_HOST}/x/web-interface/view?aid={aid}") as response:
            payload = json.loads(response.read(2 * 1024 * 1024))
    except ValueError as error:
        raise DownloadError("B 站未返回可用的 AV 作品信息", "media_not_found") from error
    if not isinstance(payload, dict) or not isinstance(payload.get("code"), int):
        raise DownloadError("B 站未返回可用的 AV 作品信息", "media_not_found")
    code = payload.get("code")
    if code in {-412, -352, -509}:
        raise DownloadError("B 站限制了当前作品的访问频率，请稍后重试", "rate_limited")
    if code in {-101, -403, 62002}:
        raise DownloadError("B 站未开放这条作品的匿名访问", "access_denied")
    if code in {-404, 62004}:
        raise DownloadError("B 站作品不存在或已设为不可用", "unavailable")
    data = payload.get("data")
    bvid = data.get("bvid") if isinstance(data, dict) else None
    if code != 0 or not isinstance(bvid, str) or not re.fullmatch(BVID, bvid):
        raise DownloadError("B 站未返回可用的 AV 作品信息", "media_not_found")
    return bvid


def ffmpeg_path() -> str:
    if find_spec("yt_dlp") is None:
        raise DownloadError("缺少 B 站下载依赖，请运行 setup.py --bilibili", "bilibili_setup_required")
    try:
        from imageio_ffmpeg import get_ffmpeg_exe

        return get_ffmpeg_exe()
    except (ImportError, RuntimeError, OSError) as error:
        raise DownloadError("缺少 B 站音视频合并工具，请运行 setup.py --bilibili", "bilibili_setup_required") from error


def command(video: Video, ffmpeg: str) -> list[str]:
    return [sys.executable, "-I", "-X", "utf8", "-m", "yt_dlp", "--ignore-config", "--no-plugin-dirs",
            "--no-cache-dir", "--use-extractors", "BiliBili", "--no-playlist", "--playlist-items", "1",
            "--socket-timeout", "25", "--retries", "0", "--fragment-retries", "0", "--extractor-retries", "0",
            "--abort-on-unavailable-fragments", "--match-filters", "!is_live & availability =? public",
            "--quiet", "--no-progress", "--color", "never", "--no-mtime", "--no-simulate",
            "--ffmpeg-location", ffmpeg, "--format", "bv[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv[ext=mp4]",
            "--merge-output-format", "mp4", "--output", "media.%(ext)s",
            "--print", "after_move:%(.{id,title,duration,acodec})j", "--", video.url]


def transfer_error(stderr: str) -> DownloadError:
    reason = stderr.lower()
    if "http error 429" in reason or "rate limit" in reason:
        return DownloadError("B 站或媒体服务器返回限流，请稍后重试", "rate_limited")
    if any(word in reason for word in ("http error 401", "http error 403", "login", "log in", "drm", "premium", "geo-restricted", "private video", "members only")):
        return DownloadError("B 站未开放这条作品的匿名下载", "access_denied")
    if "timed out" in reason or "timeout" in reason:
        return DownloadError("B 站页面或媒体请求超时", "network_timeout")
    if any(word in reason for word in ("http error 404", "http error 410", "no such video", "has been deleted")):
        return DownloadError("B 站作品或媒体地址不可用", "unavailable")
    if "ffmpeg" in reason and any(word in reason for word in ("not found", "not installed")):
        return DownloadError("缺少 B 站音视频合并工具，请运行 setup.py --bilibili", "bilibili_setup_required")
    if "no module named yt_dlp" in reason:
        return DownloadError("缺少 B 站下载依赖，请运行 setup.py --bilibili", "bilibili_setup_required")
    return DownloadError("B 站未返回可下载的完整 MP4，请检查作品与分 P", "media_not_found")


async def stop_transfer(process) -> None:
    if process.returncode is not None:
        return
    if os.name == "nt":
        # FFmpeg can be a child of the downloader during the final merge.
        taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
        with suppress(OSError):
            worker = await asyncio.create_subprocess_exec(str(taskkill), "/PID", str(process.pid), "/T", "/F",
                                                         stdout=asyncio.subprocess.DEVNULL,
                                                         stderr=asyncio.subprocess.DEVNULL,
                                                         creationflags=subprocess.CREATE_NO_WINDOW)
            await worker.wait()
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
    else:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
    await process.wait()


async def download(video: Video, stage: Path) -> tuple[Path, dict]:
    flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    process = await asyncio.create_subprocess_exec(*command(video, ffmpeg_path()), cwd=stage,
                                                   stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                   **flags)
    try:
        stdout, stderr = await process.communicate()
    except asyncio.CancelledError:
        await stop_transfer(process)
        raise
    if process.returncode != 0:
        raise transfer_error(stderr.decode("utf-8", errors="replace"))
    media = stage / "media.mp4"
    if not media.is_file() or media.resolve() != media:
        raise transfer_error(stderr.decode("utf-8", errors="replace"))
    try:
        metadata = json.loads(stdout)
    except (UnicodeError, ValueError) as error:
        raise DownloadError("B 站下载结果缺少可核对的作品信息") from error
    match = RESULT_ID.fullmatch(str(metadata.get("id"))) if isinstance(metadata, dict) else None
    if match is None or match[1] != video.bvid or int(match[2] or "1") != video.part:
        raise DownloadError("下载结果与所选 B 站作品或分 P 不匹配")
    return media, metadata
