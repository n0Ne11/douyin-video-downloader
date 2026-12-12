import asyncio
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.error import HTTPError

import test_download as fixtures
import bilibili_streams


download = fixtures.download
bilibili = download.bilibili
BVID = "BV" + "1TestVid00"
BILI = f"https://www.bilibili.com/video/{BVID}/"
SHORT = "https://b23.tv/" + "fixture"
DOUYIN = fixtures.public_link("101")


class BilibiliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.video = fixtures.make_mp4(audio=True)

    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory(prefix=".douyin-test-", dir=fixtures.ROOT))
        self.output = Path(folder).resolve()
        self.enterContext(redirect_stderr(io.StringIO()))
        self.open = self.enterContext(patch.object(download, "open_url", side_effect=self.open_url))
        self.transfer = self.enterContext(patch.object(bilibili, "download", side_effect=self.save_video))
        self.launch = self.enterContext(patch.object(
            download, "launch_browser", side_effect=AssertionError("Public fixtures do not need Chromium")
        ))

    def open_url(self, url, *, media=False):
        if url == SHORT:
            return fixtures.FixtureResponse(b"", BILI + "?p=2&trace=ignored")
        if url == "https://api.bilibili.com/x/web-interface/view?aid=202":
            return fixtures.FixtureResponse(json.dumps({"code": 0, "data": {"bvid": BVID}}).encode())
        if url == download.Post("video", "101").share_page:
            payload = json.dumps(fixtures.video_detail("101", fixtures.WITH_AUDIO))
            return fixtures.FixtureResponse(f"window._ROUTER_DATA = {payload}".encode())
        if url == fixtures.WITH_AUDIO and media:
            return fixtures.FixtureResponse(self.video)
        raise AssertionError(f"Unexpected fixture request: {url}")

    async def save_video(self, video, stage, history, report):
        media = stage / "media.mp4"
        media.write_bytes(self.video)
        return media, {"id": f"{video.bvid}_p{video.part}", "title": "A public video", "duration": 1,
                       "acodec": "aac"}

    def batch(self, *urls, **options):
        return asyncio.run(download.run_batch(list(urls), self.output, **options))

    def test_mixed_share_text_keeps_order_parts_and_douyin_normalization(self):
        text = (f"抖音 {DOUYIN}?old=ignored\n转发 {BILI}?spm_id_from=ignored&p=2.\n"
                + SHORT.replace(":", r"\:", 1) + "\nhttps://bilibili.com.example/video/invalid")
        self.assertEqual(download.extract_links(text), [DOUYIN, BILI + "?p=2", SHORT])

    def test_mixed_batch_and_bili_aliases_share_the_verified_mp4(self):
        legacy_link = "https://www.bilibili.com/video/av202/?p=2"
        rows = self.batch(DOUYIN, SHORT, BILI + "?p=2", legacy_link)
        self.assertEqual([row["status"] for row in rows], ["ok"] * 4)
        self.assertEqual([row["input"] for row in rows], [1, 2, 3, 4])
        self.assertEqual([row.get("same_as") for row in rows], [None, None, 2, 2])
        for row in rows[1:]:
            self.assertEqual(row["file"], rows[1]["file"])
            self.assertEqual((row["kind"], row["platform"], row["part"]), ("video", "bilibili", 2))
        self.assertEqual(len(list(self.output.glob("*.mp4"))), 2)
        self.assertEqual((self.output / rows[1]["file"]).read_bytes(), self.video)
        self.transfer.assert_awaited_once()
        self.launch.assert_not_called()

    def test_default_part_and_explicit_parts_use_distinct_archive_keys(self):
        first, second = self.batch(BILI, BILI + "?p=2", still_only=True)
        self.assertEqual((first["part"], second["part"]), (1, 2))
        self.assertNotEqual(first["file"], second["file"])
        self.assertEqual(self.transfer.await_count, 2)

    def test_append_continues_a_mixed_collection_and_retry_keeps_the_gap(self):
        (self.output / "08 - Existing photo set").mkdir()
        (self.output / "09 - Old title.mp4").write_bytes(self.video)
        self.transfer.side_effect = download.DownloadError("Test timeout", "network_timeout")
        first, second = self.batch(BILI, DOUYIN, append=True)
        self.assertEqual(first["status"], "failed")
        self.assertTrue(second["file"].startswith("11 - "))
        self.transfer.side_effect = self.save_video
        later, = self.batch(BILI + "?p=2", append=True)
        self.assertTrue(later["file"].startswith("12 - "))
        first, second = self.batch(BILI, DOUYIN, append=True, retry_failed=True)
        self.assertTrue(first["file"].startswith("10 - "))
        self.assertTrue(second["reused"])
        self.assertEqual([first["input"], second["input"]], [1, 2])
        with self.assertRaises(download.MissingBatchError):
            self.batch(BILI, DOUYIN, retry_failed=True)

    def test_append_reserves_last_failed_position_and_releases_duplicate_tail(self):
        self.transfer.side_effect = download.DownloadError("Test timeout", "network_timeout")
        self.batch(DOUYIN, BILI, append=True)
        self.transfer.side_effect = self.save_video
        later, duplicate = self.batch(SHORT, SHORT, append=True)
        self.assertTrue(later["file"].startswith("03 - "))
        self.assertEqual(later["file"], duplicate["file"])
        next_row, = self.batch(BILI + "?p=3", append=True)
        self.assertTrue(next_row["file"].startswith("04 - "))
        _, retried = self.batch(DOUYIN, BILI, append=True, retry_failed=True)
        self.assertTrue(retried["file"].startswith("02 - "))

    def test_append_in_two_simultaneous_batches_has_distinct_prefixes(self):
        async def simultaneous():
            return await asyncio.gather(download.run_batch([BILI], self.output, append=True),
                                        download.run_batch([DOUYIN], self.output, append=True))

        rows = asyncio.run(simultaneous())
        self.assertEqual({batch[0]["file"][:2] for batch in rows}, {"01", "02"})

    def test_retry_failed_reuses_both_sites_and_keeps_bili_dispatch(self):
        self.transfer.side_effect = download.DownloadError("Test timeout", "network_timeout")
        links = [DOUYIN, SHORT]
        one = self.batch(*links)
        self.assertEqual(one[1]["error_code"], "network_timeout")
        self.transfer.side_effect = self.save_video
        self.open.reset_mock()
        two = self.batch(*links, retry_failed=True)
        self.assertTrue(two[0]["reused"])
        self.assertEqual((two[1]["status"], two[1]["part"]), ("ok", 2))
        self.open.assert_not_called()
        self.transfer.reset_mock()
        three = self.batch(*links, retry_failed=True)
        self.assertTrue(all(item["reused"] for item in three))
        self.transfer.assert_not_awaited()

    def test_bad_parts_and_unsupported_pages_fail_individually(self):
        rows = self.batch(BILI + "?p=0", BILI + "?p=1&p=2",
                          "https://www.bilibili.com/bangumi/play/ep12", DOUYIN)
        self.assertEqual([row.get("error_code") for row in rows], ["invalid_link"] * 3 + [None])
        self.assertTrue(all(row["platform"] == "bilibili" for row in rows[:3]))
        self.transfer.assert_not_awaited()

    def test_external_short_link_redirect_is_rejected(self):
        self.open.side_effect = None
        self.open.return_value = fixtures.FixtureResponse(b"", "https://www.example.com/video/anything")
        result, = self.batch(SHORT)
        self.assertEqual(result["error_code"], "invalid_link")
        self.transfer.assert_not_awaited()

    def test_missing_bili_tools_do_not_block_other_downloads(self):
        self.transfer.side_effect = download.DownloadError("B 站依赖未安装", "bilibili_setup_required")
        one, two = self.batch(BILI, DOUYIN)
        self.assertEqual(one["error_code"], "bilibili_setup_required")
        self.assertEqual(two["status"], "ok")

    def test_command_ignores_local_config_and_pins_part(self):
        cmd = bilibili.command(bilibili.Video(BVID, 2))
        self.assertIn("-I", cmd)
        self.assertIn("--ignore-config", cmd)
        self.assertIn("--no-plugin-dirs", cmd)
        self.assertIn("--no-cache-dir", cmd)
        self.assertNotIn("--cookies-from-browser", cmd)
        self.assertEqual(cmd[cmd.index("--use-extractors") + 1], "BiliBili")
        self.assertEqual(cmd[-1], BILI + "?p=2")

    def test_track_request_sends_only_approved_headers_and_stops_on_412(self):
        url = "https://media.bilivideo.com/sample.mp4"
        track = {"url": url, "http_headers": {"Cookie": "sample", "Authorization": "sample"}}
        with patch.object(bilibili_streams, "build_opener") as build:
            opener = build.return_value
            opener.open.side_effect = HTTPError(url, 412, "Stop", {}, None)
            with self.assertRaises(download.DownloadError) as caught:
                bilibili_streams.open_stream(track, BILI, 1024)
            self.assertEqual(caught.exception.code, "rate_limited")
            request = opener.open.call_args.args[0]
            self.assertEqual(request.headers["Range"], "bytes=1024-")
            self.assertNotIn("Cookie", request.headers)
            self.assertNotIn("Authorization", request.headers)
            self.assertEqual(opener.open.call_args.kwargs["timeout"], 15)

    def test_wrong_part_is_not_accepted_as_finished(self):
        media = self.output / "media.mp4"
        media.write_bytes(self.video)
        response = json.dumps({"id": BVID + "_p1", "title": "Other part"}).encode()
        child = SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(response, b"")))
        with patch.object(bilibili.asyncio, "create_subprocess_exec", new=AsyncMock(return_value=child)):
            with self.assertRaisesRegex(download.DownloadError, "分 P 不匹配"):
                asyncio.run(bilibili.probe(bilibili.Video(BVID, 2), self.output))
