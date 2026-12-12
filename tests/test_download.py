import asyncio
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from collections import Counter
from contextlib import asynccontextmanager, closing, redirect_stderr, redirect_stdout
from fractions import Fraction
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

import av
from PIL import Image


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "douyin-link-downloader" / "scripts"))
import download
import download_http


SILENT = "https://media.douyin.com/test/silent.mp4"
WITH_AUDIO = "https://media.douyin.com/test/audio.mp4"
PNG = "https://media.douyin.com/test/image.png"
INVALID = "https://media.douyin.com/test/invalid.mp4"


def make_mp4(*, audio: bool, video_frames: int = 12) -> bytes:
    buffer = io.BytesIO()
    with av.open(buffer, "w", format="mp4") as container:
        video = container.add_stream("mpeg4", rate=12)
        video.width = video.height = 32
        video.pix_fmt = "yuv420p"
        sound = container.add_stream("aac", rate=48000) if audio else None
        if sound is not None:
            sound.layout = "mono"
        for position in range(video_frames):
            frame = av.VideoFrame(32, 32, "yuv420p")
            frame.pts = position
            frame.time_base = Fraction(1, 12)
            for plane in frame.planes:
                plane.update(bytes([96 + position]) * plane.buffer_size)
            container.mux(video.encode(frame))
        container.mux(video.encode())
        if sound is not None:
            for position in range(47):
                frame = av.AudioFrame(format="fltp", layout="mono", samples=1024)
                frame.sample_rate = 48000
                frame.pts = 1024 * position
                frame.time_base = Fraction(1, 48000)
                frame.planes[0].update(bytes(frame.planes[0].buffer_size))
                container.mux(sound.encode(frame))
            container.mux(sound.encode())
    return buffer.getvalue()


def video_detail(post_id, *urls, **metadata):
    return {"aweme_id": post_id, "desc": "Test video",
            "video": {"play_addr": {"url_list": list(urls)}, **metadata}}


def photo_detail(post_id, *slides):
    return {"aweme_id": post_id, "desc": "Test album", "images": list(slides)}


def public_link(post_id, kind="video"):
    return f"https://www.douyin.com/{kind}/{post_id}"


def short_link(name):
    return f"https://v.douyin.com/{name}/"


class FixtureResponse(io.BytesIO):
    def __init__(self, data, final_url=None):
        super().__init__(data)
        self.headers = {"Content-Length": str(len(data))}
        self.final_url = final_url

    def geturl(self):
        return self.final_url


class DownloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        image = io.BytesIO()
        Image.new("RGB", (8, 8), "blue").save(image, format="PNG")
        cls.media = {PNG: image.getvalue(), INVALID: b"not an MP4",
                     SILENT: make_mp4(audio=False), WITH_AUDIO: make_mp4(audio=True)}

    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory(prefix=".douyin-test-", dir=ROOT))
        self.output = Path(folder).resolve()
        self.calls = Counter()
        self.pages = {}
        self.media = self.media.copy()
        self.shortcuts = {}
        self.failures = {}
        self.logs = self.enterContext(redirect_stderr(io.StringIO()))
        self.enterContext(patch.object(download, "open_url", side_effect=self.open_url))
        self.launch = self.enterContext(patch.object(
            download, "launch_browser", side_effect=AssertionError("Chromium was unexpectedly started")
        ))

    def open_url(self, url, *, media=False):
        self.calls[url] += 1
        if url in self.failures:
            raise self.failures[url]
        if url in self.shortcuts:
            return FixtureResponse(b"", final_url=self.shortcuts[url])
        if media:
            return FixtureResponse(self.media[url])
        post_id = url.rstrip("/").rsplit("/", 1)[-1]
        payload = json.dumps({"route": {"item_list": [self.pages.get(post_id)]}})
        return FixtureResponse(f"<script>window._ROUTER_DATA = {payload}</script>".encode())

    def batch(self, *urls, **options):
        return asyncio.run(download.run_batch(list(urls), self.output, **options))

    def test_http_share_page_does_not_start_browser(self):
        self.pages["101"] = video_detail("101", WITH_AUDIO)
        result, = self.batch(public_link("101"))
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["audio"])
        self.assertEqual((self.output / result["file"]).read_bytes(), self.media[WITH_AUDIO])
        self.launch.assert_not_called()

    def test_browser_error_only_fails_fallback_items_and_launches_once(self):
        @asynccontextmanager
        async def broken_browser():
            raise download.DownloadError("Chromium unavailable")
            yield  # pragma: no cover

        self.launch.side_effect = broken_browser
        self.pages["102"] = video_detail("102", WITH_AUDIO)
        rows = self.batch(public_link("101"), public_link("102"), public_link("103"))
        self.assertEqual([row["status"] for row in rows], ["failed", "ok", "failed"])
        self.assertEqual(rows[0]["error"], rows[2]["error"])
        self.launch.assert_called_once_with()

    def test_reordered_batch_reuses_existing_files_and_reports_duplicates(self):
        self.pages.update({"101": video_detail("101", WITH_AUDIO), "102": video_detail("102", SILENT)})
        first = self.batch(public_link("101"), public_link("102"))
        self.calls.clear()
        second = self.batch(public_link("102"), public_link("101"), public_link("102"))
        self.assertEqual([row["file"] for row in second], [first[1]["file"], first[0]["file"], first[1]["file"]])
        self.assertTrue(all(row["reused"] for row in second))
        self.assertEqual(second[2]["same_as"], 1)
        self.assertFalse(self.calls)

    def test_concurrent_batches_publish_one_copy(self):
        self.pages["101"] = video_detail("101", WITH_AUDIO)

        async def run_both():
            links = [public_link("101")]
            return await asyncio.gather(download.run_batch(links, self.output),
                                        download.run_batch(links, self.output))

        batches = asyncio.run(run_both())
        rows = [batch[0] for batch in batches]
        self.assertEqual([row["status"] for row in rows], ["ok", "ok"])
        self.assertEqual(rows[0]["file"], rows[1]["file"])
        self.assertEqual(len(list(self.output.glob("*.mp4"))), 1)

    def test_corrupt_media_is_preserved_and_replaced_under_another_name(self):
        self.pages["101"] = video_detail("101", WITH_AUDIO)
        first, = self.batch(public_link("101"))
        previous = self.output / first["file"]
        changed = self.media[WITH_AUDIO][:-1] + bytes([self.media[WITH_AUDIO][-1] ^ 1])
        previous.write_bytes(changed)
        second, = self.batch(public_link("101"))
        self.assertEqual(second["status"], "ok")
        self.assertNotEqual(first["file"], second["file"])
        self.assertEqual(previous.read_bytes(), changed)
        self.assertEqual((self.output / second["file"]).read_bytes(), self.media[WITH_AUDIO])

    def test_legacy_video_is_reused_after_decoding(self):
        legacy = self.output / "17 - Old video [101].mp4"
        legacy.write_bytes(self.media[WITH_AUDIO])
        row, = self.batch(public_link("101"), adopt_existing=True)
        self.assertEqual(row["file"], legacy.name)
        self.assertTrue(row["reused"])
        self.assertEqual(row["origin"], "adopted")
        self.assertFalse(self.calls)

    def test_legacy_filename_without_adoption_does_not_override_source(self):
        legacy = self.output / "01 - Test video [101].mp4"
        legacy.write_bytes(self.media[SILENT])
        self.pages["101"] = video_detail("101", WITH_AUDIO)
        row, = self.batch(public_link("101"))
        self.assertTrue(row["audio"])
        self.assertEqual(row["origin"], "downloaded")
        self.assertNotEqual(row["file"], legacy.name)
        self.assertEqual(legacy.read_bytes(), self.media[SILENT])

    def test_existing_v12_fingerprints_are_reused_after_upgrade(self):
        history = download.DownloadHistory(self.output)
        file = self.output / "12 - Archived video [101].mp4"
        file.write_bytes(self.media[WITH_AUDIO])
        history.record(("video", "101", "original"), file, {"seconds": 1, "audio": True})
        with closing(sqlite3.connect(history.database)) as connection, connection:
            connection.execute("UPDATE downloads SET info = ?", (json.dumps({"seconds": 1, "audio": True}),))
            for table in ("batch_items", "batch_runs", "album_parts"):
                connection.execute(f"DROP TABLE {table}")
        row, = self.batch(public_link("101"))
        self.assertEqual(row["file"], file.name)
        self.assertTrue(row["reused"])
        self.assertFalse(self.calls)

    def test_silent_mp4_is_valid_and_audible_alternatives_are_preferred(self):
        self.pages.update({"101": video_detail("101", SILENT),
                           "102": video_detail("102", SILENT, WITH_AUDIO),
                           "103": video_detail("103", SILENT, has_audio=True)})
        silent, with_audio, missing_audio = self.batch(*(public_link(i) for i in ("101", "102", "103")))
        self.assertEqual(silent["status"], "ok")
        self.assertFalse(silent["audio"])
        self.assertTrue(with_audio["audio"])
        self.assertEqual(missing_audio["status"], "failed")

    def test_album_preserves_motion_and_does_not_reuse_a_legacy_still_only_copy(self):
        legacy = self.output / "01 - Test album [201]"
        legacy.mkdir()
        (legacy / "01.png").write_bytes(self.media[PNG])
        self.pages["201"] = photo_detail(
            "201", {"url_list": [PNG], "video": {"playAddr": {"urlList": [SILENT]}}}
        )
        link = public_link("201", "note")
        original, = self.batch(link)
        still_only, = self.batch(link, still_only=True, adopt_existing=True)
        self.assertEqual(original["motion"], 1)
        self.assertEqual(original["slides"], 1)
        self.assertEqual({file.name for file in (self.output / original["file"]).iterdir()}, {"01.png", "01.mp4"})
        self.assertEqual(still_only["file"], legacy.name)
        self.assertEqual(still_only["motion"], 0)
        self.assertTrue(still_only["reused"])

    def test_failed_album_resumes_verified_parts_after_url_signature_changes(self):
        motion = SILENT + "?signature=first"
        self.media[motion] = self.media[INVALID]
        self.pages["201"] = photo_detail("201", {"url_list": [PNG], "video": {"play_addr": [motion]}})
        link = public_link("201", "note")
        result, = self.batch(link)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error_code"], "media_invalid")
        self.assertIn("动态片段", result["error"])
        self.assertFalse(list(self.output.glob("* - *")))
        parts = self.output / ".douyin-parts"
        self.assertEqual(len(list(parts.iterdir())), 1)
        refreshed_image, refreshed_motion = PNG + "?signature=new", SILENT + "?signature=new"
        self.media.update({refreshed_image: self.media[PNG], refreshed_motion: self.media[SILENT]})
        self.pages["201"] = photo_detail("201", {"url_list": [refreshed_image], "video": {"play_addr": [refreshed_motion]}})
        self.calls.clear()
        resumed, = self.batch(link, retry_failed=True)
        self.assertEqual(resumed["status"], "ok")
        self.assertEqual({file.name for file in (self.output / resumed["file"]).iterdir()}, {"01.png", "01.mp4"})
        self.assertNotIn(refreshed_image, self.calls)
        self.assertEqual(self.calls[refreshed_motion], 1)
        self.assertFalse(list(parts.iterdir()))

    def test_corrupted_album_part_is_downloaded_again(self):
        self.pages["201"] = photo_detail("201", {"url_list": [PNG], "video": {"play_addr": [SILENT]}})
        self.failures[SILENT] = TimeoutError()
        link = public_link("201", "note")
        failed, = self.batch(link)
        self.assertEqual(failed["error_code"], "network_timeout")
        cached, = (self.output / ".douyin-parts").iterdir()
        cached.write_bytes(b"corrupt")
        self.failures.clear()
        self.calls.clear()
        resumed, = self.batch(link, retry_failed=True)
        self.assertEqual(resumed["status"], "ok")
        self.assertEqual(self.calls[PNG], 1)
        self.assertEqual((self.output / resumed["file"] / "01.png").read_bytes(), self.media[PNG])

    def test_photo_share_redirect_to_video_preserves_album_and_deduplicates(self):
        shortcut = short_link("test-album")
        self.shortcuts[shortcut] = public_link("201")
        self.pages["201"] = photo_detail("201", {"url_list": [PNG]})
        rows = self.batch(shortcut, shortcut, public_link("201", "note"))
        self.assertEqual([row["kind"] for row in rows], ["note", "note", "note"])
        self.assertEqual([row.get("same_as") for row in rows], [None, 1, 1])
        self.assertEqual(len({row["file"] for row in rows}), 1)
        self.assertEqual(self.calls[PNG], 1)
        self.assertEqual(self.calls[shortcut], 1)
        repeated, = self.batch(shortcut)
        self.assertTrue(repeated["reused"])
        self.assertEqual(self.calls[PNG], 1)

    def test_retry_failed_skips_shortlink_redirection_for_completed_entries(self):
        complete, pending = short_link("test-complete"), short_link("test-pending")
        self.shortcuts.update({complete: public_link("101"), pending: public_link("102")})
        self.pages.update({"101": video_detail("101", WITH_AUDIO), "102": video_detail("102", SILENT)})
        self.failures[SILENT] = TimeoutError()
        first = self.batch(complete, pending)
        self.assertEqual(first[1]["error_code"], "network_timeout")
        self.calls.clear()
        self.failures.clear()
        second = self.batch(complete, pending, retry_failed=True)
        self.assertTrue(second[0]["reused"])
        self.assertEqual(second[1]["status"], "ok")
        self.assertEqual(self.calls[SILENT], 1)
        self.assertFalse(any(url in self.calls for url in (complete, pending, WITH_AUDIO)))

    def test_retry_failed_requires_the_same_batch(self):
        with self.assertRaisesRegex(download.MissingBatchError, "找不到这批输入"):
            self.batch(public_link("101"), retry_failed=True)
        self.assertFalse(self.calls)

    def test_rate_limit_uses_retry_after_and_does_not_launch_browser(self):
        link = public_link("101")
        page = download.Post("video", "101").share_page
        self.failures[page] = HTTPError(page, 429, "Too Many Requests", {"Retry-After": "5"}, None)
        with patch.object(download_http, "time", return_value=100):
            first, = self.batch(link)
        self.assertEqual(first["error_code"], "rate_limited")
        self.assertEqual(first["retry_at"], 105)
        with patch.object(download, "time", return_value=104):
            waiting, = self.batch(link, retry_failed=True)
        self.assertEqual(waiting["error_code"], "rate_limited")
        self.assertEqual(self.calls[page], 1)
        self.failures.clear()
        self.pages["101"] = video_detail("101", WITH_AUDIO)
        with patch.object(download, "time", return_value=106):
            resumed, = self.batch(link, retry_failed=True)
        self.assertEqual(resumed["status"], "ok")
        self.launch.assert_not_called()

    def test_http_access_denied_and_removed_are_distinct_failures(self):
        denied = download.Post("video", "101").share_page
        removed = download.Post("video", "102").share_page
        self.failures[denied] = HTTPError(denied, 403, "Forbidden", {}, None)
        self.failures[removed] = HTTPError(removed, 404, "Not Found", {}, None)
        rows = self.batch(public_link("101"), public_link("102"))
        self.assertEqual([row["error_code"] for row in rows], ["access_denied", "unavailable"])
        self.launch.assert_not_called()

    def test_clips_must_decode_past_the_first_frame_and_single_frame_clips_work(self):
        video = SimpleNamespace(time_base=Fraction(1, 12), average_rate=12, duration=12, start_time=0)
        frame = SimpleNamespace(time=0, duration=1, time_base=Fraction(1, 12))
        container = SimpleNamespace(seek=lambda *args, **kwargs: None, decode=lambda stream: iter([frame]))
        with self.assertRaisesRegex(download.DownloadError, "接近视频末尾"):
            download.check_video_end(container, video, 1, 0)
        media = self.output / "one-frame.mp4"
        media.write_bytes(make_mp4(audio=False, video_frames=1))
        seconds, audio = download.inspect_video(media)
        self.assertGreater(seconds, 0)
        self.assertFalse(audio)

    def run_while_link_is_slow(self, *, interrupt):
        released, fast_recorded = Event(), Event()
        slow, fast = short_link("test-slow"), public_link("102")
        self.shortcuts[slow] = public_link("101")
        self.pages.update({"101": video_detail("101", SILENT), "102": video_detail("102", WITH_AUDIO)})
        resolve = download.resolve_link
        save_result = download.DownloadHistory.save_batch_item

        def wait_for_short_link(url):
            if url == slow and not released.wait(10):
                raise AssertionError("Slow fixture was never released")
            return resolve(url)

        def observe_history(history, attempt, position, item):
            save_result(history, attempt, position, item)
            if position == 2 and item.result["status"] == "ok":
                fast_recorded.set()

        async def run():
            task = asyncio.create_task(download.run_batch([slow, fast], self.output))
            try:
                self.assertTrue(await asyncio.to_thread(fast_recorded.wait, 8))
                self.assertFalse(task.done())
                self.assertEqual(len(list(self.output.glob("02 - *.mp4"))), 1)
                if interrupt:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                    return None
            finally:
                released.set()
            return await task

        with patch.object(download, "resolve_link", side_effect=wait_for_short_link), \
                patch.object(download.DownloadHistory, "save_batch_item", new=observe_history):
            rows = asyncio.run(run())
        return (slow, fast), rows

    def test_fast_link_is_published_and_logged_before_slow_link_is_resolved(self):
        _, rows = self.run_while_link_is_slow(interrupt=False)
        self.assertEqual([row["input"] for row in rows], [1, 2])
        self.assertTrue(all(row["status"] == "ok" for row in rows))

    def test_interrupted_batch_recovers_pending_link_using_original_numbers(self):
        urls, _ = self.run_while_link_is_slow(interrupt=True)
        self.calls.clear()
        rows = self.batch(*urls, retry_failed=True)
        self.assertEqual([row["input"] for row in rows], [1, 2])
        self.assertTrue(rows[1]["reused"])
        self.assertEqual(self.calls[SILENT], 1)
        self.assertNotIn(WITH_AUDIO, self.calls)

    def test_cli_keeps_progress_out_of_json_lines(self):
        self.pages["101"] = video_detail("101", WITH_AUDIO)
        with patch.object(sys, "argv", ["download.py", "--output", str(self.output), public_link("101")]):
            with redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(download.main(), 0)
        self.assertEqual(json.loads(stdout.getvalue())["status"], "ok")
        self.assertIn("[1] 已完成", self.logs.getvalue())
