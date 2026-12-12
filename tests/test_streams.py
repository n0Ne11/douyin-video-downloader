import asyncio
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr
from importlib.util import find_spec
from pathlib import Path
from threading import Event
from unittest.mock import AsyncMock, patch
from urllib.error import HTTPError

import av
import test_download as fixtures
import bilibili
import bilibili_streams as streams
from download_errors import DownloadError
from download_history import DownloadHistory


VIDEO = bilibili.Video("BV" + "1TestVid00", 2)
URL = "https://cdn.bilivideo.com/sample.mp4"
TRACK = {"url": URL, "acodec": "aac", "vcodec": "avc1", "format_id": "first",
         "height": 1080, "ext": "mp4"}
SECOND = {**TRACK, "url": URL + ".other", "format_id": "second", "vcodec": "hev1"}
BODY = bytes(range(256)) * 512
CUT = 100000


class Response(io.BytesIO):
    def __init__(self, data=BODY, *, offset=0, tag='"fixture"', length=None):
        super().__init__(data[offset:])
        self.status = 206 if offset else 200
        self.headers = {"Content-Length": str(length if length is not None else len(data) - offset),
                        "ETag": tag, "Last-Modified": "Wed, 01 Jan 2025 00:00:00 GMT"}
        if offset:
            self.headers["Content-Range"] = f"bytes {offset}-{len(data) - 1}/{len(data)}"


class TransferTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory(prefix=".douyin-test-", dir=fixtures.ROOT))
        self.output = Path(folder).resolve()
        self.history = DownloadHistory(self.output)
        self.messages = []
        self.request = self.enterContext(patch.object(streams, "open_stream"))
        self.logs = self.enterContext(redirect_stderr(io.StringIO()))

    def transfer(self, *tracks):
        with fixtures.download.staging_directory(self.output) as stage:
            path, _, _ = streams.transfer(tracks or [TRACK], VIDEO, stage, "视频", self.messages.append,
                                          self.history, Event())
            return path.read_bytes()

    def interrupt(self, track=TRACK, tag='"fixture"'):
        self.request.side_effect = [Response(BODY[:CUT], length=len(BODY), tag=tag)]
        with self.assertRaisesRegex(DownloadError, "中断"):
            self.transfer(track)
        self.request.reset_mock()

    def test_resume_after_cdn_and_signature_rotation_prioritizes_saved_format(self):
        self.interrupt(SECOND, tag="")
        changed = {**SECOND, "url": SECOND["url"].replace("cdn.", "backup.") + "?signature=changed"}
        choices, _ = streams.select_tracks([TRACK, changed], self.history.stream_sizes(VIDEO.key))
        self.assertEqual(choices[0], changed)
        offset = CUT - streams.OVERLAP
        self.request.side_effect = [Response(offset=offset)]
        self.assertEqual(self.transfer(*choices), BODY)
        self.request.assert_called_once_with(changed, VIDEO.url, offset)
        self.assertTrue(any("续传" in message for message in self.messages))
        with closing(sqlite3.connect(self.history.database)) as db:
            fields = repr(db.execute("SELECT * FROM stream_parts").fetchall())
        self.assertNotIn("signature=changed", fields)
        self.assertNotIn("fixture", fields)
        self.assertNotIn("bilivideo", fields)

    def test_restart_when_server_ignores_range(self):
        self.interrupt()
        replacement = BODY[::-1]
        self.request.side_effect = [Response(replacement)]
        self.assertEqual(self.transfer(), replacement)
        self.assertEqual(self.request.call_count, 1)

    def test_mismatched_etag_overlap_range_or_size_never_splices_bytes(self):
        offset = CUT - streams.OVERLAP
        wrong_range = Response(offset=offset + 1)
        invalid = [wrong_range, Response(offset=offset, tag='"other"'),
                   Response(BODY[::-1], offset=offset), Response(BODY[:-1], offset=offset),
                   HTTPError(URL, 416, "Range not satisfiable", {}, None)]
        for index, response in enumerate(invalid):
            with self.subTest(case=index):
                self.history.discard_streams(VIDEO.key)
                self.interrupt()
                self.request.side_effect = [response, Response(BODY[::-1])]
                self.assertEqual(self.transfer(), BODY[::-1])
                self.assertEqual([call.args[2] for call in self.request.call_args_list], [offset, 0])

    def test_changed_partial_is_not_appended(self):
        self.interrupt()
        cache, = self.history.part_directory().iterdir()
        cache.write_bytes(b"?" * CUT)
        self.request.side_effect = [Response()]
        self.assertEqual(self.transfer(), BODY)
        self.request.assert_called_once_with(TRACK, VIDEO.url, 0)

    def test_uncommitted_tail_after_force_quit_is_ignored(self):
        self.interrupt()
        cache, = self.history.part_directory().iterdir()
        with cache.open("ab") as stream:
            stream.write(b"unfinished")
        self.request.side_effect = [Response(offset=CUT - streams.OVERLAP)]
        self.assertEqual(self.transfer(), BODY)

    def test_no_hardlink_filesystem_copies_on_interruption(self):
        with patch.object(streams, "CHECKPOINT", 4096), patch("os.link", side_effect=OSError()):
            self.interrupt()
            self.request.side_effect = [Response(offset=CUT - streams.OVERLAP)]
            self.assertEqual(self.transfer(), BODY)

    def test_missing_version_is_not_cached(self):
        response = Response(BODY[:CUT], length=len(BODY), tag="W/weak")
        del response.headers["Last-Modified"]
        self.request.side_effect = [response]
        with self.assertRaises(DownloadError):
            self.transfer()
        self.assertEqual(self.history.stream_sizes(VIDEO.key), {})

    def test_timeout_uses_same_resolution_backup_but_never_lower_quality(self):
        peer = {**TRACK, "url": "https://edge.mcdn.bilivideo.cn:8082/test.mp4"}
        choices, _ = streams.select_tracks([peer, {**TRACK, "height": 720}, SECOND, TRACK], {})
        self.assertEqual(choices, [TRACK, SECOND, peer])
        self.request.side_effect = [TimeoutError(), Response()]
        self.assertEqual(self.transfer(*choices), BODY)
        self.assertEqual(self.request.call_count, 2)
        self.assertTrue(any("备用" in message for message in self.messages))

    def test_access_controls_and_limits_stop_immediately(self):
        for status in (401, 403, 429):
            self.request.reset_mock()
            self.request.side_effect = [HTTPError(URL, status, "Stop", {"Retry-After": "10"}, None)]
            with self.assertRaises(DownloadError) as caught:
                self.transfer(TRACK, SECOND)
            self.assertEqual(caught.exception.code, "rate_limited" if status == 429 else "access_denied")
            self.assertEqual(self.request.call_count, 1)

    def test_optional_refresh_timeout_uses_first_offer_but_denial_stops(self):
        self.interrupt()
        metadata = {"formats": [SECOND], "title": "Part", "duration": 1}
        self.request.side_effect = [Response(fixtures.make_mp4(audio=True))]
        with patch.object(bilibili, "ffmpeg_path", return_value="ffmpeg"), \
                patch.object(bilibili, "probe", side_effect=[
                    metadata, DownloadError("denied", "access_denied"),
                    metadata, DownloadError("timeout", "network_timeout")]):
            row, = asyncio.run(fixtures.download.run_batch([VIDEO.url], self.output))
            self.assertEqual(row["error_code"], "access_denied")
            self.request.assert_not_called()
            row, = asyncio.run(fixtures.download.run_batch([VIDEO.url], self.output, retry_failed=True))
            self.assertEqual(row["status"], "ok")
            self.assertEqual(row["resumed_bytes"], 0)
            self.request.assert_called_once_with(SECOND, VIDEO.url, 0)

    def test_media_origins_and_drm_are_filtered(self):
        for url in ("http://cdn.bilivideo.com/video", "https://bilivideo.com.example.org/video",
                    "https://cdn.bilivideo.com:1234/video", "https://@cdn.bilivideo.com/video"):
            self.assertFalse(streams.allowed_media(url))
        with self.assertRaises(DownloadError):
            streams.select_tracks([{**TRACK, "has_drm": True}], {})

    def test_probe_rejects_private_live_and_preview_before_requesting_streams(self):
        for extra, warning in (({"is_live": True}, ""), ({"availability": "premium_only"}, ""),
                               ({}, "only the preview will be extracted")):
            data = json.dumps({"id": VIDEO.bvid + "_p2", **extra}).encode()
            with patch.object(bilibili, "run_process", return_value=(data, warning)):
                with self.assertRaises(DownloadError) as caught:
                    asyncio.run(bilibili.probe(VIDEO, self.output))
            self.assertEqual(caught.exception.code, "access_denied")
        self.request.assert_not_called()

    def test_interrupted_worker_commits_before_stage_cleanup_and_resumes_with_one_refresh(self):
        data = fixtures.make_mp4(audio=True)
        split = len(data) // 2
        arrived, release, stopped = Event(), Event(), Event()

        class PausedResponse(Response):
            def read1(self, limit):
                arrived.set()
                if not release.wait(10):
                    raise TimeoutError
                return super().read1(split)

        async def interrupt():
            batch = asyncio.create_task(fixtures.download.run_batch([VIDEO.url], self.output))
            try:
                self.assertTrue(await asyncio.to_thread(arrived.wait, 4))
                batch.cancel()
                self.assertTrue(await asyncio.to_thread(stopped.wait, 4))
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await batch

        metadata = {"formats": [TRACK], "title": "Part", "duration": 1}
        self.request.side_effect = [PausedResponse(data), Response(data, offset=1)]
        with patch.object(bilibili, "Event", side_effect=[stopped, Event()]), \
                patch.object(bilibili, "probe", new=AsyncMock(side_effect=[
                metadata, {**metadata, "formats": [SECOND]}, metadata])) as probe, \
                patch.object(bilibili, "ffmpeg_path", return_value="ffmpeg"):
            asyncio.run(interrupt())
            self.assertEqual(self.history.stream_sizes(VIDEO.key), {streams.source_id(TRACK): split})
            self.assertFalse(list(self.output.glob("*.mp4")))
            row, = asyncio.run(fixtures.download.run_batch([VIDEO.url], self.output, retry_failed=True))
            self.assertEqual(probe.await_count, 3)
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["bytes"], len(data))
        self.assertEqual(row["resumed_bytes"], split)
        reused, = asyncio.run(fixtures.download.run_batch([VIDEO.url], self.output, retry_failed=True))
        self.assertTrue(reused["reused"])
        self.assertNotIn("resumed_bytes", reused)
        self.assertEqual((self.output / row["file"]).read_bytes(), data)
        self.assertFalse(list(self.history.part_directory().iterdir()))
        self.assertEqual(self.history.stream_sizes(VIDEO.key), {})

    @unittest.skipUnless(find_spec("imageio_ffmpeg") and find_spec("yt_dlp"), "Optional Bilibili tools required")
    def test_real_merge_after_audio_timeout_reuses_complete_picture_and_cleans_cache(self):
        clip = fixtures.make_mp4(audio=True)

        def extract(kind):
            output = io.BytesIO()
            with av.open(io.BytesIO(clip)) as video, av.open(output, "w", format="mp4") as dest:
                source = getattr(video.streams, kind)[0]
                track = dest.add_stream_from_template(source)
                for packet in video.demux(source):
                    if packet.dts is not None:
                        packet.stream = track
                        dest.mux(packet)
            return output.getvalue()

        video, sound = extract("video"), extract("audio")
        tracks = [{**TRACK, "acodec": "none"},
                  {"ext": "m4a", "vcodec": "none", "acodec": "aac", "url": URL + ".m4a"}]
        self.request.side_effect = [Response(video), TimeoutError(), Response(video, offset=1), Response(sound)]
        with patch.object(bilibili, "probe", return_value={"title": "Two tracks", "duration": 1, "formats": tracks}):
            first, = asyncio.run(fixtures.download.run_batch([VIDEO.url], self.output))
            self.assertEqual(first["error_code"], "network_timeout")
            self.assertFalse(list(self.output.glob("*.mp4")))
            row, = asyncio.run(fixtures.download.run_batch([VIDEO.url], self.output, retry_failed=True))
        self.assertEqual(row["status"], "ok")
        self.assertEqual((row["part"], row["width"], row["height"], row["acodec"]), (2, 32, 32, "aac"))
        self.assertEqual(row["resumed_bytes"], len(video))
        self.assertIn("复用完整视频", self.logs.getvalue())
        self.assertFalse(list(self.history.part_directory().iterdir()))
