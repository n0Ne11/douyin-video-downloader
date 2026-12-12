"""Transfer public MP4 tracks. Signed URLs and response validators stay in memory."""

from __future__ import annotations

import asyncio
import hashlib
import re
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener

from download_errors import DownloadError
from download_history import DownloadHistory
from download_http import AllowedRedirects, request_errors


BLOCK = 256 * 1024
CHECKPOINT = 8 * 1024 * 1024
OVERLAP = 64 * 1024
IDLE_TIMEOUT = 15
MEDIA_DOMAINS = ("bilivideo.com", "bilivideo.cn", "bilibili.com", "acgvideo.com")


def allowed_media(url: str) -> bool:
    try:
        address = urlsplit(url)
        host = address.hostname or ""
        valid_port = address.port in (None, 443) or (address.port == 8082 and host.endswith(".mcdn.bilivideo.cn"))
        return (address.scheme == "https" and valid_port
                and address.username is None and address.password is None
                and any(host == domain or host.endswith("." + domain) for domain in MEDIA_DOMAINS))
    except ValueError:
        return False


def is_peer(track: dict) -> bool:
    return "mcdn" in (urlsplit(track["url"]).hostname or "").split(".")


def select_tracks(formats: list, sizes: dict[str, int]) -> tuple[list[dict], list[dict]]:
    """Keep the top picture quality. Prefer normal CDN links and widely supported codecs."""
    usable = [item for item in formats if isinstance(item, dict) and not item.get("has_drm")
              and isinstance(item.get("url"), str) and allowed_media(item["url"])
              and not item.get("fragments")]
    audio = [item for item in usable if item.get("ext") == "m4a" and item.get("vcodec") == "none"]
    video = [item for item in usable if item.get("ext") == "mp4" and item.get("vcodec") != "none"]
    if not video:
        raise DownloadError("B 站未提供支持的公开 MP4 视频流", "media_not_found")
    if not audio and any(item.get("acodec") == "none" for item in video):
        video = [item for item in video if item.get("acodec") != "none"]
        if not video:
            raise DownloadError("B 站未提供可配对的公开音轨", "media_not_found")

    def quality(item):
        return (item.get("height") or 0, item.get("quality") or 0, item.get("fps") or 0)

    highest = max(map(quality, video))
    video = [item for item in video if quality(item) == highest]

    def priority(item):
        return -sizes.get(source_id(item), 0), is_peer(item)

    video.sort(key=lambda item: (priority(item), not str(item.get("vcodec")).startswith(("avc", "h264"))))
    audio.sort(key=lambda item: (-sizes.get(source_id(item), 0), -(item.get("tbr") or 0), is_peer(item)))
    return video[:3], audio[:3]


def source_id(track: dict) -> str:
    # A fresh extraction can change the CDN host and the signed query.
    identity = (urlsplit(track["url"]).path, track.get("format_id"), track.get("vcodec"), track.get("acodec"))
    return hashlib.sha256(repr(identity).encode()).hexdigest()


def validator(response) -> str | None:
    tag = response.headers.get("ETag", "").strip()
    modified = response.headers.get("Last-Modified", "").strip()
    strong = hashlib.sha256(tag.encode()).hexdigest() if tag and not tag.startswith("W/") else ""
    date = hashlib.sha256(modified.encode()).hexdigest() if modified else ""
    return f"{strong}:{date}" if strong or date else None


def same_version(saved: str, current: str | None) -> bool:
    tag, _, date = saved.partition(":")
    other_tag, _, other_date = (current or "").partition(":")
    if tag and other_tag:
        return tag == other_tag
    return bool(date and date == other_date)


def open_stream(track: dict, referer: str, offset: int):
    agent = (track.get("http_headers") or {}).get("User-Agent") or "Mozilla/5.0"
    headers = {"Referer": referer, "User-Agent": agent, "Accept-Encoding": "identity"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    if not allowed_media(track["url"]):
        raise DownloadError("B 站媒体地址不受支持", "invalid_link")
    opener = build_opener(AllowedRedirects(allowed_media))
    try:
        return opener.open(Request(track["url"], headers=headers), timeout=IDLE_TIMEOUT)
    except HTTPError as error:
        if error.code == 412:
            error.close()
            raise DownloadError("B 站媒体服务器暂时限制了访问，请稍后重试", "rate_limited") from error
        raise


@contextmanager
def connection(track: dict, referer: str, target: Path, saved):
    """Accept a ranged response only if both the object and the byte interval match."""
    if saved:
        tag, total, size, _ = saved
        # Some CDN nodes only send Last-Modified. Always compare actual bytes at the join too.
        offset = max(1, size - OVERLAP)
        with request_errors():
            try:
                response = open_stream(track, referer, offset)
            except HTTPError as error:
                if error.code != 416:
                    raise
                error.close()
                response = None
        if response is not None:
            with response:
                if response.status == 200:
                    yield response, None
                    return
                expected_range = f"bytes {offset}-{total - 1}/{total}"
                if (response.status == 206 and same_version(tag, validator(response))
                        and response.headers.get("Content-Range") == expected_range
                        and response.headers.get("Content-Length", str(total - offset)) == str(total - offset)):
                    with target.open("rb") as stream:
                        stream.seek(offset)
                        tail = stream.read(size - offset)
                    with request_errors():
                        overlap = response.read(len(tail))
                    if tail and tail == overlap:
                        yield response, saved
                        return
    with request_errors():
        response = open_stream(track, referer, 0)
    with response:
        if response.status != 200:
            raise DownloadError("B 站未返回完整的媒体响应", "network_error")
        yield response, None


def receive(track: dict, video, target: Path, label: str, report, history: DownloadHistory, stop: Event) -> int:
    identity = source_id(track)
    saved = history.restore_stream(video.key, identity, target)
    if stop.is_set():
        raise asyncio.CancelledError
    with connection(track, video.url, target, saved) as (response, resume):
        if resume:
            tag, total, size, digest = resume
            if size == total:
                report(f"已核对并复用完整{label}")
                return size
            report(f"{label}从 {size / 1048576:.1f} MiB 处续传")
        else:
            if saved:
                report(f"{label}来源有变或不支持续传，重新下载该轨道")
            tag = validator(response)
            length = response.headers.get("Content-Length", "")
            total = int(length) if re.fullmatch(r"[0-9]{1,18}", length) else None
            size, digest = 0, hashlib.sha256()
        resumed = size
        next_report, checkpoint = monotonic() + 1, size
        with target.open("ab" if resume else "wb") as stream:
            def save(final: bool):
                if tag and total and 0 < size <= total:
                    stream.flush()
                    history.checkpoint_stream(video.key, identity, target, tag, total, size,
                                              digest.hexdigest(), final=final)

            try:
                while total is None or size < total:
                    if stop.is_set():
                        raise asyncio.CancelledError
                    with request_errors():
                        data = response.read1(BLOCK)
                    if not data:
                        break
                    stream.write(data)
                    digest.update(data)
                    size += len(data)
                    if size - checkpoint >= CHECKPOINT:
                        save(False)
                        checkpoint = size
                    if monotonic() >= next_report:
                        amount = f" / {total / 1048576:.1f} MiB" if total else ""
                        report(f"{label}已传输 {size / 1048576:.1f} MiB{amount}")
                        next_report = monotonic() + 1
            finally:
                save(True)
        if not size or (total is not None and size != total):
            raise DownloadError(f"{label}传输中断", "network_error")
        return resumed


def transfer(tracks: list[dict], video, stage: Path, label: str, report, history, stop: Event):
    for index, track in enumerate(tracks):
        if stop.is_set():
            raise asyncio.CancelledError
        target = stage / f"track-{index}.{track['ext']}"
        try:
            resumed = receive(track, video, target, label, report, history, stop)
            return target, track, resumed
        except DownloadError as error:
            if error.code not in {"network_timeout", "network_error", "invalid_link"} or index + 1 == len(tracks):
                raise
            report(f"{label}传输受阻，正在切换备用流（{index + 2}/{len(tracks)}）")
