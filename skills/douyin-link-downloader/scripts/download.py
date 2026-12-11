from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import sys
from collections.abc import Callable
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from functools import partial
from http.client import HTTPException
from pathlib import Path
from time import monotonic, time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

import av
from PIL import Image

import bilibili
from download_errors import DownloadError
from download_history import ArchiveKey, BatchItem, DownloadHistory, MissingBatchError


SITE = "https://www.douyin.com"
MOBILE_SITE = "https://www.iesdouyin.com"
PAGE_HOSTS = {"douyin.com", "www.douyin.com", "v.douyin.com", "m.douyin.com",
              "iesdouyin.com", "www.iesdouyin.com"}
MEDIA_DOMAINS = {"douyin.com", "iesdouyin.com", "douyinvod.com", "douyinpic.com",
                 "byteimg.com", "byteicdn.com", "bytecdn.cn", "amemv.com",
                 "snssdk.com", "365yg.com"}
LINK = re.compile(r"(https://[a-z0-9.-]+/[a-z0-9/_.~%-]+)(\?[a-z0-9/_.~%=&+@:-]*)?", re.I)
POST_PATH = re.compile(r"/(?:share/)?(video|note|slides)/([0-9]+)/?")
SHORT_PATH = re.compile(r"/[a-zA-Z0-9_-]+/?")
ROUTER_DATA = re.compile(r"window\._ROUTER_DATA\s*=\s*")
MOBILE_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 Mobile/15E148 Safari/604.1"
)
IMAGE_EXTENSION = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp", "AVIF": "avif",
                   "GIF": "gif"}
Report = Callable[[str], None]


def retry_time(value: str | None) -> int | None:
    if not value:
        return None
    try:
        value = value.strip()
        return int(time()) + int(value) if value.isdecimal() else int(parsedate_to_datetime(value).timestamp())
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def status_error(status: int, retry_after: str | None) -> DownloadError:
    if status == 429:
        return DownloadError("作品页或媒体服务器返回限流，请稍后重试", "rate_limited", retry_time(retry_after))
    if status in {401, 403}:
        return DownloadError(f"作品或媒体请求被拒绝（HTTP {status}）", "access_denied")
    if status in {404, 410}:
        return DownloadError(f"作品或媒体地址不可用（HTTP {status}）", "unavailable")
    if status in {408, 504}:
        return DownloadError(f"页面或媒体请求超时（HTTP {status}）", "network_timeout")
    return DownloadError(f"页面或媒体请求失败（HTTP {status}）", "network_error")


@contextmanager
def request_errors():
    try:
        yield
    except HTTPError as error:
        retry_after = error.headers.get("Retry-After") if error.headers else None
        raise status_error(error.code, retry_after) from error
    except (OSError, HTTPException) as error:
        reason = error.reason if isinstance(error, URLError) else error
        if isinstance(reason, TimeoutError):
            raise DownloadError("页面或媒体请求超时", "network_timeout") from error
        raise DownloadError("页面或媒体连接失败", "network_error") from error


DECODE_ERRORS = (OSError, ValueError, av.error.FFmpegError, Image.DecompressionBombError)
CANDIDATE_ERRORS = (*DECODE_ERRORS, DownloadError)


@dataclass(frozen=True)
class Post:
    kind: str
    id: str

    @property
    def page(self) -> str:
        return f"{SITE}/{self.kind}/{self.id}"

    @property
    def share_page(self) -> str:
        return f"{MOBILE_SITE}/share/{self.kind}/{self.id}/"


def allowed_url(url: str, *, media: bool = False) -> bool:
    try:
        address = urlsplit(url)
        host = address.hostname or ""
        if (address.scheme != "https" or address.username is not None
                or address.password is not None or address.port not in {None, 443}):
            return False
    except ValueError:
        return False
    if not media:
        return host in PAGE_HOSTS
    return any(host == domain or host.endswith("." + domain) for domain in MEDIA_DOMAINS)


class AllowedRedirects(HTTPRedirectHandler):
    def __init__(self, allow: Callable[[str], bool]):
        self.allow = allow

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not self.allow(newurl):
            raise DownloadError("跳转目标超出了作品或媒体域名范围", "invalid_link")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_url(url: str, *, media: bool = False):
    allow = partial(allowed_url, media=media)
    if not media:
        if bilibili.allowed_url(url):
            allow = bilibili.allowed_url
        elif bilibili.allowed_url(url, api=True):
            allow = partial(bilibili.allowed_url, api=True)
    if not allow(url):
        raise DownloadError("请求地址超出了作品或媒体域名范围", "invalid_link")
    headers = {"User-Agent": MOBILE_AGENT, "Accept-Language": "zh-CN,zh;q=0.9"}
    if media:
        headers["Referer"] = SITE + "/"
    opener = build_opener(AllowedRedirects(allow))
    return opener.open(Request(url, headers=headers), timeout=25)


def extract_links(text: str) -> list[str]:
    text = re.sub(r"\\(?=[:/_.?&=-])", "", text)
    links = []
    for match in LINK.finditer(text):
        url = match[1].rstrip(".")
        if allowed_url(url):
            links.append(url)
        elif bilibili.allowed_url(url):
            links.append(bilibili.clean_link(url + (match[2] or "").rstrip(".")))
    return links


def parse_post(url: str) -> Post:
    if not allowed_url(url):
        raise DownloadError("地址不是受支持的抖音作品页", "invalid_link")
    match = POST_PATH.fullmatch(urlsplit(url).path)
    if match is None:
        raise DownloadError("分享链接未指向公开的视频或图文作品", "invalid_link")
    kind, post_id = match.groups()
    return Post("note" if kind == "slides" else kind, post_id)


def resolve_link(url: str) -> Post:
    if bilibili.allowed_url(url):
        with request_errors():
            video = bilibili.resolve(url, open_url)
        return Post("bilibili", video.key)
    address = urlsplit(url)
    if address.hostname != "v.douyin.com":
        return parse_post(url)
    if not SHORT_PATH.fullmatch(address.path):
        raise DownloadError("分享短链格式不正确", "invalid_link")
    with request_errors(), open_url("https://v.douyin.com" + address.path) as response:
        return parse_post(response.geturl())


def image_entries(detail: dict) -> list:
    album = detail.get("image_post_info")
    images = detail.get("images") or (album.get("images") if isinstance(album, dict) else None)
    return images if isinstance(images, list) else []


def media_kind(detail: dict) -> str | None:
    if image_entries(detail):
        return "note"
    video = detail.get("video")
    return "video" if isinstance(video, dict) and video_urls(video) else None


def find_detail(payload: object, post: Post) -> dict | None:
    pending = [payload]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            post_id = node.get("aweme_id") or node.get("awemeId") or node.get("itemId") or node.get("item_id")
            if str(post_id) == post.id and media_kind(node):
                return node
            pending.extend(node.values())
        elif isinstance(node, list):
            pending.extend(node)
    return None


def from_html(html: str, post: Post) -> dict | None:
    decoder = json.JSONDecoder()
    for marker in ROUTER_DATA.finditer(html):
        try:
            payload, _ = decoder.raw_decode(html[marker.end():])
        except ValueError:
            continue
        if detail := find_detail(payload, post):
            return detail
    return None


def fetch_share_data(post: Post) -> dict | None:
    with request_errors(), open_url(post.share_page) as response:
        html = response.read().decode("utf-8", errors="replace")
    return from_html(html, post)


@asynccontextmanager
async def launch_browser():
    try:
        from playwright.async_api import Error as BrowserError
        from playwright.async_api import async_playwright
    except ImportError as error:
        raise DownloadError("当前作品需要 Chromium，请先安装 Playwright 和 Chromium", "browser_unavailable") from error
    try:
        playwright = await async_playwright().start()
    except (BrowserError, OSError) as error:
        raise DownloadError("当前作品需要 Chromium，但 Playwright 无法启动", "browser_unavailable") from error
    try:
        try:
            browser = await playwright.chromium.launch(headless=True)
        except (BrowserError, OSError) as error:
            raise DownloadError("当前作品需要 Chromium，但浏览器无法启动，请检查安装", "browser_unavailable") from error
        try:
            yield browser
        finally:
            with suppress(BrowserError, OSError):
                await browser.close()
    finally:
        with suppress(BrowserError, OSError):
            await playwright.stop()


class BrowserFallback:
    def __init__(self, cleanup: AsyncExitStack):
        self.cleanup = cleanup
        self.lock = asyncio.Lock()
        self.browser = None
        self.failure = None

    async def get(self):
        async with self.lock:
            if self.failure is not None:
                raise DownloadError(*self.failure)
            if self.browser is None:
                try:
                    self.browser = await self.cleanup.enter_async_context(launch_browser())
                except DownloadError as error:
                    self.failure = (str(error), error.code)
                    raise
            return self.browser


async def browser_data(browser, post: Post, route: str, *, mobile: bool = False) -> dict | None:
    from playwright.async_api import Error as BrowserError
    from playwright.async_api import TimeoutError as BrowserTimeoutError

    agent = MOBILE_AGENT if mobile else (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{browser.version} Safari/537.36"
    )
    context = None
    try:
        context = await browser.new_context(locale="zh-CN", user_agent=agent)
        page = await context.new_page()
        found = asyncio.get_running_loop().create_future()

        async def on_response(response):
            address = urlsplit(response.url)
            if (address.hostname not in PAGE_HOSTS or found.done()
                    or response.request.resource_type not in {"xhr", "fetch"}
                    or not any(word in address.path.lower() for word in ("detail", "iteminfo", "note", "slides"))):
                return
            try:
                detail = find_detail(await response.json(), post)
                if detail and not found.done():
                    found.set_result(detail)
            except (ValueError, BrowserError):
                return

        page.on("response", on_response)
        response = await page.goto(route, wait_until="commit", timeout=15000)
        if response is not None and response.status >= 400:
            raise status_error(response.status, await response.header_value("retry-after"))
        try:
            return await asyncio.wait_for(found, timeout=16)
        except TimeoutError:
            return from_html(await page.content(), post)
    except BrowserTimeoutError as error:
        raise DownloadError("浏览器加载作品页超时", "network_timeout") from error
    except BrowserError as error:
        raise DownloadError("浏览器无法读取作品页", "network_error") from error
    finally:
        if context is not None:
            with suppress(BrowserError):
                await context.close()


async def browser_note_data(browser, post: Post, *, include_video: bool) -> dict | None:
    routes = [
        browser_data(browser, post, post.page + "?previous_page=web_code_link"),
        browser_data(browser, post, post.share_page, mobile=True),
    ]
    if include_video:
        routes.append(browser_data(browser, post, f"{SITE}/video/{post.id}"))
    tasks = [asyncio.create_task(route) for route in routes]
    errors = []
    try:
        for task in asyncio.as_completed(tasks):
            try:
                if detail := await task:
                    return detail
            except DownloadError as error:
                if error.code in {"rate_limited", "access_denied"}:
                    raise
                errors.append(error)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    if len(errors) == len(routes):
        raise errors[0]
    return None


async def post_data(fallback: BrowserFallback, post: Post, report: Report) -> dict:
    if detail := await asyncio.to_thread(fetch_share_data, post):
        return detail
    report("公开分享页未返回媒体，正在尝试 Chromium")
    browser = await fallback.get()
    if post.kind == "note":
        detail = await browser_note_data(browser, post, include_video=True)
    else:
        detail = await browser_data(browser, post, post.page)
        if detail is None:
            # Share redirects can label a photo post as /video/<id>.
            note = Post("note", post.id)
            detail = await browser_note_data(browser, note, include_video=False)
    if detail:
        return detail
    raise DownloadError("抖音页面没有返回这个作品的媒体信息，请确认作品仍可公开访问", "media_not_found")


def media_urls(*addresses) -> list[str]:
    urls = []
    for address in addresses:
        if isinstance(address, dict):
            address = address.get("url_list") or address.get("urlList")
        if isinstance(address, list):
            urls.extend(url for url in address if isinstance(url, str) and allowed_url(url, media=True))
    return list(dict.fromkeys(urls))


def stream_to(url: str, filename: Path, label: str, report: Report) -> None:
    actual = 0
    next_report = monotonic() + 1
    with request_errors():
        response = open_url(url, media=True)
    with response, filename.open("wb") as output:
        size = response.headers.get("Content-Length", "")
        expected = int(size) if size.isdecimal() else None
        while True:
            with request_errors():
                block = response.read(256 * 1024)
            if not block:
                break
            output.write(block)
            actual += len(block)
            now = monotonic()
            if now >= next_report:
                total = f" / {expected / 1048576:.1f} MiB" if expected is not None else ""
                report(f"{label}已传输 {actual / 1048576:.1f} MiB{total}")
                next_report = now + 1
    if not actual or (expected is not None and actual != expected):
        raise DownloadError("媒体传输不完整")


def inspect_video(path: Path) -> tuple[float, bool]:
    with av.open(str(path)) as container:
        if "mp4" not in container.format.name.split(",") or not container.streams.video:
            raise DownloadError("当前候选地址未提供含画面的 MP4")
        if not container.duration or container.duration < 0:
            raise DownloadError("视频缺少有效时长")
        duration = container.duration / av.time_base
        video = container.streams.video[0]
        streams = [video, *container.streams.audio[:1]]
        decoded = set()
        first_video_time = None
        for packet in container.demux(*streams):
            if packet.stream.type in decoded:
                continue
            if frames := packet.decode():
                decoded.add(packet.stream.type)
                if packet.stream.type == "video":
                    first_video_time = frames[0].time
            if len(decoded) == len(streams):
                break
        if len(decoded) != len(streams):
            raise DownloadError("无法解码视频画面或现有音轨")
        check_video_end(container, video, duration, first_video_time)
        return duration, "audio" in decoded


def check_video_end(container, video, duration: float, first_video_time: float | None) -> None:
    time_base = video.time_base
    video_length = float(video.duration * time_base) if video.duration and video.duration > 0 and time_base else duration
    start = float(video.start_time * time_base) if video.start_time is not None and time_base else first_video_time or 0.0
    seek_time = start + max(0.0, video_length - 2)
    if time_base:
        container.seek(math.floor(seek_time / time_base), stream=video)
    else:
        container.seek(math.floor(seek_time * av.time_base))
    required_end = start + video_length - min(0.25, video_length * 0.1)
    interval = 1 / float(video.average_rate) if video.average_rate else 0.0
    for frame in container.decode(video):
        if frame.time is not None:
            length = float(frame.duration * frame.time_base) if frame.duration and frame.time_base else interval
            if frame.time + max(length, 0.0) >= required_end:
                return
    raise DownloadError("无法解码接近视频末尾的画面")


def nonnegative_number(value) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return number if math.isfinite(number) and number >= 0 else 0


def video_urls(video: dict) -> list[str]:
    rates = video.get("bit_rate") or video.get("bitRate")
    progressive = [entry for entry in rates
                   if isinstance(entry, dict) and entry.get("format") == "mp4"] if isinstance(rates, list) else []
    progressive.sort(key=lambda entry: nonnegative_number(entry.get("bit_rate")), reverse=True)
    addresses = [entry.get("play_addr") or entry.get("playAddr") for entry in progressive]
    return media_urls(*addresses, video.get("play_addr"), video.get("playAddr"))


def audio_expected(video: dict) -> bool:
    return (video.get("has_audio") is True or nonnegative_number(video.get("bit_rate_audio")) > 0
            or bool(media_urls(video.get("audio"))))


def video_info(path: Path, video: dict) -> dict:
    duration, has_audio = inspect_video(path)
    expected = nonnegative_number(video.get("duration")) / 1000
    if expected and abs(duration - expected) > 2:
        raise DownloadError("文件时长与播放器不一致")
    if not has_audio and audio_expected(video):
        raise DownloadError("作品标有音轨，但文件未提供音轨")
    return {"seconds": round(duration, 2), "audio": has_audio}


def checked_candidate(url: str, filename: Path, label: str, report: Report, verify):
    stream_to(url, filename, label, report)
    try:
        return verify(filename)
    except DECODE_ERRORS as error:
        raise DownloadError(f"{label}未通过媒体校验") from error


def candidate_failure(errors: list[DownloadError], label: str) -> DownloadError:
    if errors:
        error = next((item for item in errors if item.code == "media_invalid"), errors[0])
        return DownloadError(f"{label}下载失败，{error}", error.code, error.retry_at)
    return DownloadError(f"{label}没有可用的媒体地址", "media_not_found")


def save_mp4(video: dict, stage: Path, label: str, report: Report) -> tuple[Path, dict]:
    candidate = stage / "video.part"
    silent = stage / f"silent-{uuid4().hex}.part"
    silent_info = None
    errors = []
    for url in video_urls(video):
        try:
            info = checked_candidate(url, candidate, label, report, partial(video_info, video=video))
            if info["audio"]:
                return candidate, info
            if silent_info is None:
                candidate.rename(silent)
                silent_info = info
        except DownloadError as error:
            if error.code == "rate_limited":
                if silent_info is not None:
                    return silent, silent_info
                raise
            errors.append(error)
    if silent_info is not None:
        return silent, silent_info
    raise candidate_failure(errors, label)


@dataclass(frozen=True)
class AlbumSlide:
    still: list[str]
    motion: dict | None


def album_slides(detail: dict, *, still_only: bool) -> list[AlbumSlide]:
    slides = []
    for number, entry in enumerate(image_entries(detail), start=1):
        if not isinstance(entry, dict):
            raise DownloadError(f"图文第 {number} 项缺少媒体信息", "media_not_found")
        still = media_urls(entry.get("origin_image"), entry, entry.get("download_url_list"))
        video = entry.get("video")
        motion = video if not still_only and isinstance(video, dict) and video_urls(video) else None
        if not still and not motion:
            raise DownloadError(f"图文第 {number} 项缺少可下载的{'静态图片' if still_only else '媒体'}", "media_not_found")
        slides.append(AlbumSlide(still, motion))
    if not slides:
        raise DownloadError("图文没有可下载的媒体", "media_not_found")
    return slides


def image_extension(path: Path) -> str:
    with Image.open(path) as picture:
        extension = IMAGE_EXTENSION.get(picture.format)
        if extension is None:
            raise DownloadError("图片格式不受支持")
        picture.load()
        return extension


def save_still(urls: list[str], candidate: Path, label: str, report: Report) -> str:
    errors = []
    for url in urls:
        try:
            return checked_candidate(url, candidate, label, report, image_extension)
        except DownloadError as error:
            if error.code == "rate_limited":
                raise DownloadError(f"{label}下载失败，{error}", error.code, error.retry_at) from error
            errors.append(error)
    raise candidate_failure(errors, label)


def album_info(slides: list[AlbumSlide]) -> dict:
    return {"images": sum(bool(slide.still) for slide in slides),
            "motion": sum(slide.motion is not None for slide in slides), "slides": len(slides)}


def media_source_id(urls: list[str]) -> str:
    paths = {urlsplit(url)._replace(query="", fragment="").geturl() for url in urls}
    return hashlib.sha256(json.dumps(sorted(paths)).encode("utf-8")).hexdigest()


def save_album(slides: list[AlbumSlide], stage: Path, report: Report,
               history: DownloadHistory, key: ArchiveKey) -> tuple[Path, dict]:
    pictures = stage / "pictures"
    pictures.mkdir()
    for number, slide in enumerate(slides, 1):
        stem = f"{number:02d}"
        if slide.still:
            slot = f"{stem}-still"
            source_id = media_source_id(slide.still)
            label = f"图文第 {number} 项图片"
            if history.restore_part(key, slot, source_id, pictures):
                report(f"已复用{label}")
            else:
                candidate = stage / "image.part"
                extension = save_still(slide.still, candidate, label, report)
                media = candidate.rename(pictures / f"{stem}.{extension}")
                history.remember_part(key, slot, source_id, media)
        if slide.motion is not None:
            slot = f"{stem}-motion"
            source_id = media_source_id(video_urls(slide.motion))
            label = f"图文第 {number} 项动态片段"
            if history.restore_part(key, slot, source_id, pictures):
                report(f"已复用{label}")
            else:
                video, _ = save_mp4(slide.motion, stage, label, report)
                media = video.rename(pictures / f"{stem}.mp4")
                history.remember_part(key, slot, source_id, media)
    return pictures, album_info(slides)


@contextmanager
def staging_directory(output: Path):
    stage = output / f".douyin-{uuid4().hex}"
    # Inherit the output directory's ACL so files remain accessible after a rename.
    stage.mkdir()
    try:
        yield stage
    finally:
        if not stage.is_symlink() and stage.resolve().parent == output:
            shutil.rmtree(stage)


def legacy_video(history: DownloadHistory, key: ArchiveKey) -> dict | None:
    for path in history.legacy_paths(key):
        if path.resolve() != path or not path.is_file():
            continue
        try:
            info = video_info(path, {})
        except CANDIDATE_ERRORS:
            continue
        return history.record(key, path, info)
    return None


def matches_album(path: Path, slides: list[AlbumSlide]) -> bool:
    if path.resolve() != path or not path.is_dir():
        return False
    files = {file.name: file for file in path.iterdir()}
    if any(file.resolve() != file or not file.is_file() for file in files.values()):
        return False
    for number, slide in enumerate(slides, 1):
        stem = f"{number:02d}"
        if slide.still:
            stills = [f"{stem}.{extension}" for extension in IMAGE_EXTENSION.values()
                      if f"{stem}.{extension}" in files]
            if len(stills) != 1:
                return False
            still = files.pop(stills[0])
            if still.suffix != "." + image_extension(still):
                return False
        if slide.motion is not None:
            motion = files.pop(f"{stem}.mp4", None)
            if motion is None:
                return False
            video_info(motion, slide.motion)
    return not files


def legacy_album(history: DownloadHistory, key: ArchiveKey, slides: list[AlbumSlide]) -> dict | None:
    for path in history.legacy_paths(key):
        try:
            if not matches_album(path, slides):
                continue
        except CANDIDATE_ERRORS:
            continue
        return history.record(key, path, album_info(slides))
    return None


def output_name(caption: str, number: int, post_id: str, default: str) -> str:
    title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", caption)
    title = re.sub(r"\s+", " ", title).strip(" .")[:56].rstrip(" .") or default
    return f"{number:02d} - {title} [{post_id}]"


def publish_files(detail: dict, key: ArchiveKey, number: int, history: DownloadHistory, report: Report,
                  *, adopt_existing: bool) -> dict:
    kind, post_id, mode = key
    if kind == "note":
        slides = album_slides(detail, still_only=mode == "still")
        if adopt_existing:
            if existing := legacy_album(history, key, slides):
                return existing
    caption = str(detail.get("desc") or detail.get("title") or "").split("#", 1)[0]
    name = output_name(caption, number, post_id, "抖音作品")
    report("正在下载并校验媒体")
    with staging_directory(history.output) as directory:
        if kind == "video":
            artifact, info = save_mp4(detail["video"], directory, "视频", report)
            name += ".mp4"
        else:
            artifact, info = save_album(slides, directory, report, history, key)
        return history.record(key, artifact, info, name=name)


def record_bilibili(media: Path, metadata: dict, video: bilibili.Video, number: int,
                    history: DownloadHistory, key: ArchiveKey) -> dict:
    audio_codec = metadata.get("acodec")
    expected = {"duration": nonnegative_number(metadata.get("duration")) * 1000,
                "has_audio": isinstance(audio_codec, str) and audio_codec.lower() not in {"", "na", "none"}}
    try:
        info = video_info(media, expected)
    except DECODE_ERRORS as error:
        raise DownloadError("B 站 MP4 未通过媒体校验") from error
    info.update(platform="bilibili", video_id=video.bvid, part=video.part)
    name = output_name(str(metadata.get("title") or ""), number, video.key, "B 站视频") + ".mp4"
    return history.record(key, media, info, name=name)


async def publish_bilibili(key: ArchiveKey, number: int, history: DownloadHistory, report: Report) -> dict:
    video = bilibili.Video.from_key(key[1])
    report(f"正在下载 B 站视频 P{video.part}")
    with staging_directory(history.output) as directory:
        media, metadata = await bilibili.download(video, directory)
        report("正在校验 B 站视频")
        verification = asyncio.create_task(asyncio.to_thread(record_bilibili, media, metadata, video, number, history, key))
        try:
            return await asyncio.shield(verification)
        except asyncio.CancelledError:
            await asyncio.gather(verification, return_exceptions=True)
            raise


def progress(number: int, message: str) -> None:
    sys.stderr.write(f"[{number}] {message}\n")
    sys.stderr.flush()


def batch_rows(items: list[BatchItem]) -> list[dict]:
    first = {}
    results = []
    for number, item in enumerate(items, 1):
        result = {"input": number, **item.result}
        if item.post is not None:
            original = first.setdefault(item.post[1], number)
            if original != number:
                result["same_as"] = original
        results.append(result)
    return results


async def run_batch(links: list[str], output: Path, *, still_only: bool = False,
                    retry_failed: bool = False, adopt_existing: bool = False) -> list[dict]:
    if not links:
        return []
    history = await asyncio.to_thread(DownloadHistory, output)
    attempt, previous = await asyncio.to_thread(history.begin_batch, links, still_only=still_only, retry=retry_failed)
    resolve_slots = asyncio.Semaphore(3)
    download_slots = asyncio.Semaphore(3)
    scheduled = {}
    resolutions = {}
    link_numbers = {}
    for number, url in enumerate(links, 1):
        link_numbers.setdefault(url, number)

    def archive_key(kind: str, post_id: str) -> ArchiveKey:
        return ("video" if kind == "bilibili" else kind, post_id,
                "still" if still_only and kind == "note" else "original")

    async def resolve(number: int, url: str) -> Post:
        async with resolve_slots:
            progress(number, "正在解析作品链接")
            return await asyncio.to_thread(resolve_link, url)

    async with AsyncExitStack() as cleanup:
        fallback = BrowserFallback(cleanup)

        async def download(number: int, post: Post) -> dict:
            async with download_slots:
                report = partial(progress, number)
                key = archive_key(post.kind, post.id)
                result = await asyncio.to_thread(history.lookup, key)
                if post.kind == "bilibili":
                    if result is None:
                        result = await publish_bilibili(key, number, history, report)
                    return {"status": "ok", **result}
                if result is None:
                    other = "note" if post.kind == "video" else "video"
                    result = await asyncio.to_thread(history.lookup, archive_key(other, post.id))
                if result is None and adopt_existing and post.kind == "video":
                    result = await asyncio.to_thread(legacy_video, history, key)
                if result is None:
                    detail = await post_data(fallback, post, report)
                    kind = media_kind(detail) or post.kind
                    key = archive_key(kind, post.id)
                    result = await asyncio.to_thread(publish_files, detail, key, number, history, report,
                                                     adopt_existing=adopt_existing)
                return {"status": "ok", **result}

        async def process(number: int, url: str) -> BatchItem:
            saved = previous.get(number)
            post = Post(*saved.post) if saved and saved.post is not None else None
            if saved and saved.result.get("error_code") == "rate_limited" and saved.result.get("retry_at", 0) > time():
                progress(number, "仍在服务器要求的等待时间内")
                return saved
            try:
                if post is None:
                    if url not in resolutions:
                        resolutions[url] = asyncio.create_task(resolve(link_numbers[url], url))
                    post = await asyncio.shield(resolutions[url])
                if post.id not in scheduled:
                    scheduled[post.id] = asyncio.create_task(download(link_numbers[url], post))
                result = await asyncio.shield(scheduled[post.id])
                if post.kind != "bilibili":
                    post = Post(result["kind"], post.id)
            except DownloadError as error:
                result = error.result()
            except sqlite3.Error:
                result = DownloadError("无法读取或保存输出目录中的下载记录", "history_error").result()
            except (OSError, ValueError):
                result = DownloadError("无法读取媒体或写入输出目录", "output_error").result()
            if result["status"] == "failed" and bilibili.allowed_url(url):
                result["platform"] = "bilibili"
            identity = (post.kind, post.id) if post else None
            item = BatchItem(identity, result)
            try:
                await asyncio.to_thread(history.save_batch_item, attempt, number, item)
            except (OSError, sqlite3.Error):
                item = BatchItem(identity, DownloadError("无法保存本条运行结果", "history_error").result())
            if item.result["status"] == "ok":
                action = "已校验并复用已有文件" if item.result.get("reused") else "已完成"
                progress(number, f"{action} {item.result['file']}")
            else:
                progress(number, item.result["error"])
            return item

        items = [asyncio.create_task(process(number, url)) for number, url in enumerate(links, 1)]
        try:
            return batch_rows(await asyncio.gather(*items))
        finally:
            tasks = [*items, *scheduled.values(), *resolutions.values()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="下载公开的抖音视频、图文及 B 站视频。")
    parser.add_argument("shares", nargs="*", help="分享文案或作品链接")
    parser.add_argument("--input", type=Path, help="UTF-8 分享文案文件。省略时可从标准输入读取")
    parser.add_argument("--output", type=Path, default=Path("downloads"), help="输出目录")
    parser.add_argument("--still-only", action="store_true", help="图文只保存可用的静态图片")
    parser.add_argument("--retry-failed", action="store_true", help="用相同链接和输出选项续跑上一批失败或中断的条目")
    parser.add_argument("--adopt-existing", action="store_true", help="已核对旧文件的来源后，允许采纳符合旧版命名的文件")
    args = parser.parse_args()
    if args.shares and args.input:
        parser.error("请在位置参数和 --input 中选择一种输入方式")
    try:
        text = (args.input.read_text(encoding="utf-8-sig") if args.input else
                "\n".join(args.shares) if args.shares else sys.stdin.read())
        links = extract_links(text)
        if not links:
            parser.error("没有找到抖音或 B 站的 HTTPS 分享链接")
        output = args.output.resolve()
        output.mkdir(parents=True, exist_ok=True)
        local_browsers = Path(sys.prefix) / "playwright-browsers"
        if local_browsers.is_dir():
            os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(local_browsers))
        results = asyncio.run(run_batch(links, output, still_only=args.still_only,
                                       retry_failed=args.retry_failed, adopt_existing=args.adopt_existing))
    except MissingBatchError as error:
        print(str(error), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("已停止。可以用相同输入加 --retry-failed 继续", file=sys.stderr)
        return 130
    except sqlite3.Error:
        print("无法初始化输出目录中的下载记录", file=sys.stderr)
        return 1
    except (OSError, UnicodeError, DownloadError) as error:
        print(str(error) if isinstance(error, DownloadError) else "无法读取输入或创建输出目录",
              file=sys.stderr)
        return 1
    for result in results:
        print(json.dumps(result, ensure_ascii=False))
    return 0 if all(result["status"] == "ok" for result in results) else 1


if __name__ == "__main__":
    sys.exit(main())
