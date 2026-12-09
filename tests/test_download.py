import asyncio
import io
import json
import sys
import tempfile
import unittest
from collections import Counter
from contextlib import asynccontextmanager, redirect_stderr, redirect_stdout
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

import av
from PIL import Image


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "douyin-link-downloader" / "scripts"))
import download


SILENT = "https://media.douyin.com/test/silent.mp4"
WITH_AUDIO = "https://media.douyin.com/test/audio.mp4"
PNG = "https://media.douyin.com/test/image.png"
INVALID = "https://media.douyin.com/test/invalid.mp4"


def make_mp4(*, audio: bool) -> bytes:
    buffer = io.BytesIO()
    with av.open(buffer, "w", format="mp4") as container:
        video = container.add_stream("mpeg4", rate=12)
        video.width = video.height = 32
        video.pix_fmt = "yuv420p"
        sound = container.add_stream("aac", rate=48000) if audio else None
        if sound is not None:
            sound.layout = "mono"
        for position in range(12):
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


class FixtureResponse(io.BytesIO):
    def __init__(self, data):
        super().__init__(data)
        self.headers = {"Content-Length": str(len(data))}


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
        self.logs = self.enterContext(redirect_stderr(io.StringIO()))
        self.enterContext(patch.object(download, "open_url", side_effect=self.open_url))
        self.launch = self.enterContext(patch.object(
            download, "launch_browser", side_effect=AssertionError("Chromium was unexpectedly started")
        ))

    def open_url(self, url, *, media=False):
        self.calls[url] += 1
        if media:
            return FixtureResponse(self.media[url])
        post_id = url.rstrip("/").rsplit("/", 1)[-1]
        payload = json.dumps({"route": {"item_list": [self.pages.get(post_id)]}})
        return FixtureResponse(f"<script>window._ROUTER_DATA = {payload}</script>".encode())

    def batch(self, *urls, still_only=False):
        return asyncio.run(download.run_batch(list(urls), self.output, still_only=still_only))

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
        row, = self.batch(public_link("101"))
        self.assertEqual(row["file"], legacy.name)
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
        still_only, = self.batch(link, still_only=True)
        self.assertEqual(original["motion"], 1)
        self.assertEqual(original["slides"], 1)
        self.assertEqual({file.name for file in (self.output / original["file"]).iterdir()}, {"01.png", "01.mp4"})
        self.assertEqual(still_only["file"], legacy.name)
        self.assertEqual(still_only["motion"], 0)
        self.assertTrue(still_only["reused"])

    def test_failed_motion_leaves_no_partial_album(self):
        self.pages["201"] = photo_detail("201", {"url_list": [PNG], "video": {"play_addr": [INVALID]}})
        result, = self.batch(public_link("201", "note"))
        self.assertEqual(result["status"], "failed")
        self.assertIn("动态片段", result["error"])
        self.assertEqual([path.name for path in self.output.iterdir()], [".douyin-history.sqlite3"])

    def test_cli_keeps_progress_out_of_json_lines(self):
        self.pages["101"] = video_detail("101", WITH_AUDIO)
        with patch.object(sys, "argv", ["download.py", "--output", str(self.output), public_link("101")]):
            with redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(download.main(), 0)
        self.assertEqual(json.loads(stdout.getvalue())["status"], "ok")
        self.assertIn("[1] 已完成", self.logs.getvalue())
