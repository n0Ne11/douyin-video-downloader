import asyncio
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import test_download as fixtures


download = fixtures.download
bilibili = download.bilibili
transfer_video = bilibili.download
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

    async def save_video(self, video, stage):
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
        cmd = bilibili.command(bilibili.Video(BVID, 2), "ffmpeg")
        self.assertIn("-I", cmd)
        self.assertIn("--ignore-config", cmd)
        self.assertIn("--no-plugin-dirs", cmd)
        self.assertIn("--no-cache-dir", cmd)
        self.assertNotIn("--cookies-from-browser", cmd)
        self.assertEqual(cmd[cmd.index("--use-extractors") + 1], "BiliBili")
        self.assertEqual(cmd[-1], BILI + "?p=2")

    def test_wrong_part_is_not_accepted_as_finished(self):
        media = self.output / "media.mp4"
        media.write_bytes(self.video)
        response = json.dumps({"id": BVID + "_p1", "title": "Other part"}).encode()
        child = SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(response, b"")))
        with patch.object(bilibili, "ffmpeg_path", return_value="ffmpeg"), \
                patch.object(bilibili.asyncio, "create_subprocess_exec", new=AsyncMock(return_value=child)):
            with self.assertRaisesRegex(download.DownloadError, "分 P 不匹配"):
                asyncio.run(transfer_video(bilibili.Video(BVID, 2), self.output))
