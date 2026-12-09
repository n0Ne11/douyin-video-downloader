from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

import av
from PIL import Image
from playwright.async_api import Error as BrowserError
from playwright.async_api import async_playwright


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


class DownloadError(Exception):
    pass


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
                if post.kind == "video" and isinstance(video, dict) and (
                    video.get("play_addr") or video.get("bit_rate")
                ):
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


async def browser_data(browser, post: Post, route: str, *, mobile: bool = False) -> dict | None:
    agent = MOBILE_AGENT if mobile else (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{browser.version} Safari/537.36"
    )
    context = await browser.new_context(locale="zh-CN", user_agent=agent)
    try:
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
        await context.close()


async def post_data(browser, post: Post) -> dict:
    if detail := await asyncio.to_thread(fetch_share_data, post):
        return detail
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
    raise DownloadError("抖音页面没有返回这个作品的媒体信息，请确认作品仍可公开访问")


def media_urls(*addresses) -> list[str]:
    urls = []
    for address in addresses:
        if isinstance(address, dict):
            address = address.get("url_list")
        if isinstance(address, list):
            urls.extend(url for url in address if isinstance(url, str) and allowed_url(url, media=True))
    return list(dict.fromkeys(urls))


def stream_to(url: str, filename: Path) -> None:
    with open_url(url, media=True) as response, filename.open("wb") as output:
        size = response.headers.get("Content-Length")
        shutil.copyfileobj(response, output, length=256 * 1024)
    actual = filename.stat().st_size
    if not actual or (size and size.isdecimal() and actual != int(size)):
        raise DownloadError("媒体传输不完整")


def inspect_video(path: Path) -> float:
    with av.open(str(path)) as container:
        if "mp4" not in container.format.name.split(",") or not container.streams.video or not container.streams.audio:
            raise DownloadError("当前候选地址未提供同时含画面和音轨的 MP4")
        if not container.duration or container.duration < 0:
            raise DownloadError("视频缺少有效时长")
        duration = container.duration / av.time_base
        video = container.streams.video[0]
        audio = container.streams.audio[0]
        decoded = set()
        for packet in container.demux(video, audio):
            if packet.stream.type not in decoded and packet.decode():
                decoded.add(packet.stream.type)
            if len(decoded) == 2:
                break
        if len(decoded) != 2:
            raise DownloadError("无法解码完整的音视频轨")
        container.seek(int(max(0, duration - 2) * av.time_base))
        if not any(frame.time is not None and frame.time >= max(0, duration - 4)
                   for frame in container.decode(video)):
            raise DownloadError("无法解码视频尾部")
        return duration


def save_video(detail: dict, stage: Path) -> tuple[Path, dict]:
    video = detail["video"]
    progressive = [entry for entry in video.get("bit_rate") or []
                   if isinstance(entry, dict) and entry.get("format") == "mp4"]
    progressive.sort(key=lambda entry: int(entry.get("bit_rate") or 0), reverse=True)
    addresses = [entry.get("play_addr") for entry in progressive] + [video.get("play_addr")]
    candidate = stage / "video.mp4"
    for url in media_urls(*addresses):
        try:
            stream_to(url, candidate)
            duration = inspect_video(candidate)
            expected = float(video.get("duration") or 0) / 1000
            if expected and abs(duration - expected) > 2:
                raise DownloadError("文件时长与播放器不一致")
            return candidate, {"seconds": round(duration, 2)}
        except (OSError, HTTPException, ValueError, av.error.FFmpegError, DownloadError):
            continue
    raise DownloadError("可用播放地址未返回通过校验的完整 MP4")


def save_album(detail: dict, stage: Path) -> tuple[Path, dict]:
    pictures = stage / "pictures"
    pictures.mkdir()
    images = image_entries(detail)
    for number, entry in enumerate(images, start=1):
        if not isinstance(entry, dict):
            raise DownloadError(f"图文第 {number} 张缺少可用图片信息")
        urls = media_urls(entry.get("origin_image"), entry, entry.get("download_url_list"))
        candidate = stage / "image.part"
        for url in urls:
            try:
                stream_to(url, candidate)
                with Image.open(candidate) as picture:
                    extension = IMAGE_EXTENSION[picture.format]
                    picture.load()
                candidate.rename(pictures / f"{number:02d}.{extension}")
                break
            except (OSError, HTTPException, ValueError, KeyError, Image.DecompressionBombError, DownloadError):
                continue
        else:
            raise DownloadError(f"图文第 {number} 张未通过下载校验")
    return pictures, {"images": len(images)}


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


def publish_files(detail: dict, post: Post, number: int, output: Path) -> dict:
    caption = str(detail.get("desc") or detail.get("title") or "").split("#", 1)[0]
    title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", caption)
    title = re.sub(r"\s+", " ", title).strip(" .")[:56].rstrip(" .") or "抖音作品"
    name = f"{number:02d} - {title} [{post.id}]"
    destination = output / (name + ".mp4" if post.kind == "video" else name)
    if destination.exists() or destination.is_symlink():
        raise DownloadError("同名文件已存在，请先核对已有输出或选择其他目录")
    with staging_directory(output) as directory:
        save = save_video if post.kind == "video" else save_album
        artifact, info = save(detail, directory)
        if destination.exists() or destination.is_symlink():
            raise DownloadError("输出文件在下载期间已由其他任务生成")
        artifact.rename(destination)
    return {"kind": post.kind, "file": destination.name, **info}


async def run_batch(links: list[str], output: Path) -> list[dict]:
    slots = asyncio.Semaphore(3)

    async def resolve(number, url):
        async with slots:
            try:
                return await asyncio.to_thread(resolve_link, url)
            except (OSError, HTTPException, DownloadError):
                return {"input": number, "status": "failed", "error": "分享链接解析失败"}

    entries = await asyncio.gather(*(resolve(n, url) for n, url in enumerate(links, 1)))
    if all(isinstance(entry, dict) for entry in entries):
        return entries

    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch(headless=True)
        except BrowserError as error:
            raise DownloadError("Chromium 无法启动，请检查 Playwright 的 Chromium 安装") from error

        async def download(number, post):
            async with slots:
                for attempt in range(2):
                    try:
                        detail = await post_data(browser, post)
                        result = await asyncio.to_thread(publish_files, detail, post, number, output)
                        return {"input": number, "status": "ok", **result}
                    except DownloadError as error:
                        if attempt == 0 and "没有返回这个作品的媒体信息" in str(error):
                            continue
                        return {"input": number, "status": "failed", "error": str(error)}
                    except (OSError, ValueError, BrowserError):
                        return {"input": number, "status": "failed", "error": "无法读取媒体或写入输出目录"}

        scheduled = {}
        try:
            for number, entry in enumerate(entries, 1):
                if isinstance(entry, Post) and entry.id not in scheduled:
                    scheduled[entry.id] = asyncio.create_task(download(number, entry))
            results = []
            for number, entry in enumerate(entries, 1):
                if isinstance(entry, dict):
                    results.append(entry)
                    continue
                result = await scheduled[entry.id]
                if number != result["input"]:
                    result = {**result, "input": number, "same_as": result["input"]}
                results.append(result)
            return results
        finally:
            await asyncio.gather(*scheduled.values(), return_exceptions=True)
            await browser.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="下载公开的抖音视频和图文。")
    parser.add_argument("shares", nargs="*", help="分享文案或作品链接")
    parser.add_argument("--input", type=Path, help="UTF-8 分享文案文件。省略时可从标准输入读取")
    parser.add_argument("--output", type=Path, default=Path("downloads"), help="输出目录")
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
        results = asyncio.run(run_batch(links, output))
    except (OSError, UnicodeError, DownloadError) as error:
        print(str(error) if isinstance(error, DownloadError) else "无法读取输入或创建输出目录",
              file=sys.stderr)
        return 1
    for result in results:
        print(json.dumps(result, ensure_ascii=False))
    return 0 if all(result["status"] == "ok" for result in results) else 1


if __name__ == "__main__":
    sys.exit(main())
