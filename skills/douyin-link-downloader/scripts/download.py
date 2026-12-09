from __future__ import annotations

import argparse
import asyncio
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
from functools import partial
from http.client import HTTPException
from pathlib import Path
from time import monotonic
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

import av
from PIL import Image

from download_history import ArchiveKey, DownloadHistory


SITE = "https://www.douyin.com"
MOBILE_SITE = "https://www.iesdouyin.com"
PAGE_HOSTS = {"douyin.com", "www.douyin.com", "v.douyin.com", "m.douyin.com",
              "iesdouyin.com", "www.iesdouyin.com"}
MEDIA_DOMAINS = {"douyin.com", "iesdouyin.com", "douyinvod.com", "douyinpic.com",
                 "byteimg.com", "byteicdn.com", "bytecdn.cn", "amemv.com",
                 "snssdk.com", "365yg.com"}
LINK = re.compile(r"https://[a-z0-9.-]+/[a-z0-9/_.~%-]+", re.I)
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


class DownloadError(Exception):
    pass


class MissingMediaError(DownloadError):
    pass


CANDIDATE_ERRORS = (OSError, HTTPException, ValueError, av.error.FFmpegError,
                    Image.DecompressionBombError, DownloadError)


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
    def __init__(self, *, media: bool):
        self.media = media

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not allowed_url(newurl, media=self.media):
            raise DownloadError("跳转目标超出了抖音作品或媒体域名范围")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_url(url: str, *, media: bool = False):
    if not allowed_url(url, media=media):
        raise DownloadError("请求地址超出了抖音作品或媒体域名范围")
    headers = {"User-Agent": MOBILE_AGENT, "Accept-Language": "zh-CN,zh;q=0.9"}
    if media:
        headers["Referer"] = SITE + "/"
    opener = build_opener(AllowedRedirects(media=media))
    return opener.open(Request(url, headers=headers), timeout=25)


def extract_links(text: str) -> list[str]:
    text = re.sub(r"\\(?=[:/_.-])", "", text)
    links = []
    for match in LINK.finditer(text):
        url = match.group().rstrip(".")
        if allowed_url(url):
            links.append(url)
    return links


def parse_post(url: str) -> Post:
    if not allowed_url(url):
        raise DownloadError("地址不是受支持的抖音作品页")
    match = POST_PATH.fullmatch(urlsplit(url).path)
    if match is None:
        raise DownloadError("分享链接未指向公开的视频或图文作品")
    kind, post_id = match.groups()
    return Post("note" if kind == "slides" else kind, post_id)


def resolve_link(url: str) -> Post:
    address = urlsplit(url)
    if address.hostname != "v.douyin.com":
        return parse_post(url)
    if not SHORT_PATH.fullmatch(address.path):
        raise DownloadError("分享短链格式不正确")
    with open_url("https://v.douyin.com" + address.path) as response:
        return parse_post(response.geturl())


def image_entries(detail: dict) -> list:
    album = detail.get("image_post_info")
    images = detail.get("images") or (album.get("images") if isinstance(album, dict) else None)
    return images if isinstance(images, list) else []


def find_detail(payload: object, post: Post) -> dict | None:
    pending = [payload]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            post_id = node.get("aweme_id") or node.get("awemeId") or node.get("itemId") or node.get("item_id")
            if str(post_id) == post.id:
                video = node.get("video")
                if post.kind == "video" and isinstance(video, dict) and video_urls(video):
                    return node
                if post.kind == "note" and image_entries(node):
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
    try:
        with open_url(post.share_page) as response:
            html = response.read().decode("utf-8", errors="replace")
        return from_html(html, post)
    except (URLError, OSError, HTTPException, DownloadError):
        return None


@asynccontextmanager
async def launch_browser():
    try:
        from playwright.async_api import Error as BrowserError
        from playwright.async_api import async_playwright
    except ImportError as error:
        raise DownloadError("当前作品需要 Chromium，请先安装 Playwright 和 Chromium") from error
    try:
        playwright = await async_playwright().start()
    except (BrowserError, OSError) as error:
        raise DownloadError("当前作品需要 Chromium，但 Playwright 无法启动") from error
    try:
        try:
            browser = await playwright.chromium.launch(headless=True)
        except (BrowserError, OSError) as error:
            raise DownloadError("当前作品需要 Chromium，但浏览器无法启动，请检查安装") from error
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
                raise DownloadError(self.failure)
            if self.browser is None:
                try:
                    self.browser = await self.cleanup.enter_async_context(launch_browser())
                except DownloadError as error:
                    self.failure = str(error)
                    raise
            return self.browser


async def browser_data(browser, post: Post, route: str, *, mobile: bool = False) -> dict | None:
    from playwright.async_api import Error as BrowserError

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
        await page.goto(route, wait_until="commit", timeout=15000)
        try:
            return await asyncio.wait_for(found, timeout=16)
        except TimeoutError:
            return from_html(await page.content(), post)
    except BrowserError:
        return None
    finally:
        if context is not None:
            with suppress(BrowserError):
                await context.close()


async def post_data(fallback: BrowserFallback, post: Post, report: Report) -> dict:
    if detail := await asyncio.to_thread(fetch_share_data, post):
        return detail
    report("公开分享页未返回媒体，正在尝试 Chromium")
    browser = await fallback.get()
    if post.kind == "video":
        if detail := await browser_data(browser, post, post.page):
            return detail
    else:
        routes = [
            browser_data(browser, post, post.page + "?previous_page=web_code_link"),
            browser_data(browser, post, f"{SITE}/video/{post.id}"),
            browser_data(browser, post, post.share_page, mobile=True),
        ]
        tasks = [asyncio.create_task(route) for route in routes]
        try:
            for task in asyncio.as_completed(tasks):
                if detail := await task:
                    return detail
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    raise MissingMediaError("抖音页面没有返回这个作品的媒体信息，请确认作品仍可公开访问")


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
    with open_url(url, media=True) as response, filename.open("wb") as output:
        size = response.headers.get("Content-Length", "")
        expected = int(size) if size.isdecimal() else None
        while block := response.read(256 * 1024):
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
        for packet in container.demux(*streams):
            if packet.stream.type not in decoded and packet.decode():
                decoded.add(packet.stream.type)
            if len(decoded) == len(streams):
                break
        if len(decoded) != len(streams):
            raise DownloadError("无法解码视频画面或现有音轨")
        container.seek(int(max(0, duration - 2) * av.time_base))
        if not any(frame.time is not None and frame.time >= max(0, duration - 4)
                   for frame in container.decode(video)):
            raise DownloadError("无法解码视频尾部")
        return duration, "audio" in decoded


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


def save_mp4(video: dict, stage: Path, label: str, report: Report) -> tuple[Path, dict]:
    candidate = stage / "video.part"
    silent = stage / f"silent-{uuid4().hex}.part"
    silent_info = None
    for url in video_urls(video):
        try:
            stream_to(url, candidate, label, report)
            info = video_info(candidate, video)
            if info["audio"]:
                return candidate, info
            if silent_info is None:
                candidate.rename(silent)
                silent_info = info
        except CANDIDATE_ERRORS:
            continue
    if silent_info is not None:
        return silent, silent_info
    raise DownloadError("可用播放地址未返回通过校验的完整 MP4")


@dataclass(frozen=True)
class AlbumSlide:
    still: list[str]
    motion: dict | None


def album_slides(detail: dict, *, still_only: bool) -> list[AlbumSlide]:
    slides = []
    for number, entry in enumerate(image_entries(detail), start=1):
        if not isinstance(entry, dict):
            raise DownloadError(f"图文第 {number} 项缺少媒体信息")
        still = media_urls(entry.get("origin_image"), entry, entry.get("download_url_list"))
        video = entry.get("video")
        motion = video if not still_only and isinstance(video, dict) and video_urls(video) else None
        if not still and not motion:
            raise DownloadError(f"图文第 {number} 项缺少可下载的{'静态图片' if still_only else '媒体'}")
        slides.append(AlbumSlide(still, motion))
    if not slides:
        raise DownloadError("图文没有可下载的媒体")
    return slides


def image_extension(path: Path) -> str:
    with Image.open(path) as picture:
        extension = IMAGE_EXTENSION.get(picture.format)
        if extension is None:
            raise DownloadError("图片格式不受支持")
        picture.load()
        return extension


def save_still(urls: list[str], candidate: Path, label: str, report: Report) -> str:
    for url in urls:
        try:
            stream_to(url, candidate, label, report)
            return image_extension(candidate)
        except CANDIDATE_ERRORS:
            continue
    raise DownloadError(f"{label}未通过下载校验")


def album_info(slides: list[AlbumSlide]) -> dict:
    return {"images": sum(bool(slide.still) for slide in slides),
            "motion": sum(slide.motion is not None for slide in slides), "slides": len(slides)}


def save_album(slides: list[AlbumSlide], stage: Path, report: Report) -> tuple[Path, dict]:
    pictures = stage / "pictures"
    pictures.mkdir()
    for number, slide in enumerate(slides, 1):
        stem = f"{number:02d}"
        if slide.still:
            candidate = stage / "image.part"
            extension = save_still(slide.still, candidate, f"图文第 {number} 项图片", report)
            candidate.rename(pictures / f"{stem}.{extension}")
        if slide.motion is not None:
            try:
                video, _ = save_mp4(slide.motion, stage, f"图文第 {number} 项动态片段", report)
            except DownloadError as error:
                raise DownloadError(f"图文第 {number} 项动态片段未通过下载校验") from error
            video.rename(pictures / f"{stem}.mp4")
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


def publish_files(detail: dict, key: ArchiveKey, number: int, history: DownloadHistory, report: Report) -> dict:
    kind, post_id, mode = key
    if kind == "note":
        slides = album_slides(detail, still_only=mode == "still")
        if existing := legacy_album(history, key, slides):
            return existing
    caption = str(detail.get("desc") or detail.get("title") or "").split("#", 1)[0]
    title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", caption)
    title = re.sub(r"\s+", " ", title).strip(" .")[:56].rstrip(" .") or "抖音作品"
    name = f"{number:02d} - {title} [{post_id}]"
    report("正在下载并校验媒体")
    with staging_directory(history.output) as directory:
        if kind == "video":
            artifact, info = save_mp4(detail["video"], directory, "视频", report)
            name += ".mp4"
        else:
            artifact, info = save_album(slides, directory, report)
        return history.record(key, artifact, info, name=name)


def progress(number: int, message: str) -> None:
    sys.stderr.write(f"[{number}] {message}\n")
    sys.stderr.flush()


async def run_batch(links: list[str], output: Path, *, still_only: bool = False) -> list[dict]:
    slots = asyncio.Semaphore(3)

    async def resolve(number, url):
        async with slots:
            progress(number, "正在解析作品链接")
            try:
                return await asyncio.to_thread(resolve_link, url)
            except (OSError, HTTPException, DownloadError):
                progress(number, "分享链接解析失败")
                return {"input": number, "status": "failed", "error": "分享链接解析失败"}

    entries = await asyncio.gather(*(resolve(n, url) for n, url in enumerate(links, 1)))
    if all(isinstance(entry, dict) for entry in entries):
        return entries

    history = await asyncio.to_thread(DownloadHistory, output)
    async with AsyncExitStack() as cleanup:
        fallback = BrowserFallback(cleanup)

        async def download(number, post):
            async with slots:
                report = partial(progress, number)
                mode = "still" if still_only and post.kind == "note" else "original"
                key = (post.kind, post.id, mode)
                try:
                    result = await asyncio.to_thread(history.lookup, key)
                    if result is None and post.kind == "video":
                        result = await asyncio.to_thread(legacy_video, history, key)
                    if result is None:
                        try:
                            detail = await post_data(fallback, post, report)
                        except MissingMediaError:
                            detail = await post_data(fallback, post, report)
                        result = await asyncio.to_thread(publish_files, detail, key, number, history, report)
                    report("已校验并复用已有文件" if result.get("reused") else "已完成")
                    return {"input": number, "status": "ok", **result}
                except DownloadError as error:
                    message = str(error)
                except sqlite3.Error:
                    message = "无法读取或保存输出目录中的下载记录"
                except (OSError, ValueError):
                    message = "无法读取媒体或写入输出目录"
                report(message)
                return {"input": number, "status": "failed", "error": message}

        scheduled = {}
        try:
            for number, entry in enumerate(entries, 1):
                if isinstance(entry, Post) and entry not in scheduled:
                    scheduled[entry] = asyncio.create_task(download(number, entry))
            results = []
            for number, entry in enumerate(entries, 1):
                if isinstance(entry, dict):
                    results.append(entry)
                    continue
                result = await scheduled[entry]
                if number != result["input"]:
                    progress(number, f"与第 {result['input']} 条为同一作品")
                    result = {**result, "input": number, "same_as": result["input"]}
                results.append(result)
            return results
        finally:
            await asyncio.gather(*scheduled.values(), return_exceptions=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="下载公开的抖音视频和图文。")
    parser.add_argument("shares", nargs="*", help="分享文案或作品链接")
    parser.add_argument("--input", type=Path, help="UTF-8 分享文案文件。省略时可从标准输入读取")
    parser.add_argument("--output", type=Path, default=Path("downloads"), help="输出目录")
    parser.add_argument("--still-only", action="store_true", help="图文只保存可用的静态图片")
    args = parser.parse_args()
    if args.shares and args.input:
        parser.error("请在位置参数和 --input 中选择一种输入方式")
    try:
        text = (args.input.read_text(encoding="utf-8-sig") if args.input else
                "\n".join(args.shares) if args.shares else sys.stdin.read())
        links = extract_links(text)
        if not links:
            parser.error("没有找到抖音 HTTPS 分享链接")
        output = args.output.resolve()
        output.mkdir(parents=True, exist_ok=True)
        local_browsers = Path(sys.prefix) / "playwright-browsers"
        if local_browsers.is_dir():
            os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(local_browsers))
        results = asyncio.run(run_batch(links, output, still_only=args.still_only))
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
