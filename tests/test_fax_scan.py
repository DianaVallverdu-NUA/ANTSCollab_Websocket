import asyncio
import base64
import json
import re
import shutil
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import fax_scan
import serve
from cue_runner import handle_agi
from fax_scan import FaxScan


class ScanSocket:
    def __init__(self):
        self.messages = []
        self.closed = asyncio.Event()

    async def send(self, value):
        self.messages.append(json.loads(value))

    async def wait_closed(self):
        await self.closed.wait()


class Writer:
    def __init__(self):
        self.data = b""

    def write(self, data):
        self.data += data

    async def drain(self):
        pass

    def close(self):
        pass

    async def wait_closed(self):
        pass


class FaxScanTests(unittest.IsolatedAsyncioTestCase):
    async def test_claim_only_number_one_and_cancel_unclaimed(self):
        scan = FaxScan()
        token, future = scan.start()
        self.assertIsNone(scan.claim("2"))
        scan.cancel(token)
        self.assertTrue(future.cancelled())
        self.assertIsNone(scan.pending)

    async def test_cancel_during_call_stays_busy_until_hangup(self):
        scan = FaxScan()
        token, future = scan.start()
        self.assertEqual(scan.claim("1"), token)
        self.assertIsNone(scan.claim("1"))
        scan.cancel(token)
        self.assertTrue(future.cancelled())
        with self.assertRaisesRegex(ValueError, "already in progress"):
            scan.start()
        await scan.finish(token, "FAILED")
        self.assertIsNone(scan.pending)

    async def test_reception_failure_is_reported(self):
        scan = FaxScan()
        token, future = scan.start()
        scan.claim("1")
        await scan.finish(token, "FAILED")
        with self.assertRaisesRegex(RuntimeError, "reception failed"):
            await future
        self.assertIsNone(scan.pending)

    async def test_agi_assigns_scan_id_only_to_armed_number(self):
        scan = FaxScan()
        token, future = scan.start()
        runner = SimpleNamespace(start_fax_speaker=lambda number: self.fail(number))
        reader = asyncio.StreamReader()
        reader.feed_data(b"agi_channel: PJSIP/1000-abc\nagi_arg_1: outgoing_fax_start\nagi_arg_2: 1\n\n200 result=1\n")
        reader.feed_eof()
        writer = Writer()
        await handle_agi(reader, writer, runner, "1000", scan)
        self.assertEqual(writer.data, f"SET VARIABLE ANTS_SCAN_ID {token}\n".encode())
        self.assertTrue(scan.pending["claimed"])
        scan.cancel(token)
        await scan.finish(token, "FAILED")
        self.assertTrue(future.cancelled())

    async def test_scan_rejects_running_playback(self):
        scan = FaxScan()
        running = asyncio.create_task(asyncio.sleep(60))
        cue = SimpleNamespace(_task=running)
        scene = SimpleNamespace(_scene_task=None)
        try:
            with patch.object(serve, "fax_scan", scan), patch.object(serve, "cue_runner", cue), \
                 patch.object(serve, "scene_runner", scene):
                with self.assertRaisesRegex(ValueError, "Stop playback"):
                    await serve._handle_scan(ScanSocket(), {"requestId": str(uuid.uuid4())})
                self.assertIsNone(scan.pending)
        finally:
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)

    async def test_active_scan_rejects_new_playback_and_recalculation(self):
        scan = FaxScan()
        token, future = scan.start()
        scene = SimpleNamespace(resolve_scene_assets=lambda scene, assets: scene)
        request = {"requestId": str(uuid.uuid4()), "scene": {}, "assets": []}
        try:
            with patch.object(serve, "fax_scan", scan), patch.object(serve, "scene_runner", scene):
                with self.assertRaisesRegex(ValueError, "finish the fax scan"):
                    await serve._handle_play_scene(ScanSocket(), request)
                with self.assertRaisesRegex(ValueError, "finish the fax scan"):
                    await serve._handle_recalculate_time(ScanSocket(), {
                        "requestId": str(uuid.uuid4()), "filename": "fax.tif", "size": 1,
                    })
        finally:
            scan.cancel(token)
            self.assertTrue(future.cancelled())

    async def test_number_one_uses_normal_cue_handling_without_scan(self):
        scan = FaxScan()
        numbers = []
        runner = SimpleNamespace(start_fax_speaker=numbers.append)
        reader = asyncio.StreamReader()
        reader.feed_data(b"agi_channel: PJSIP/1000-abc\nagi_arg_1: outgoing_fax_start\nagi_arg_2: 1\n\n")
        reader.feed_eof()
        writer = Writer()
        await handle_agi(reader, writer, runner, "1000", scan)
        self.assertEqual(numbers, ["1"])
        self.assertEqual(writer.data, b"")

    @unittest.skipUnless(shutil.which("gs") and shutil.which("tiff2pdf"), "Ghostscript and tiff2pdf required")
    async def test_ready_receive_convert_and_send_multipage_pdf(self):
        scan = FaxScan()
        socket = ScanSocket()
        cue = SimpleNamespace(_task=None)
        scene = SimpleNamespace(_scene_task=None)
        request = {"requestId": str(uuid.uuid4())}
        with patch.object(serve, "fax_scan", scan), patch.object(serve, "cue_runner", cue), \
             patch.object(serve, "scene_runner", scene), \
             patch.object(fax_scan, "SCAN_DIR", Path("/tmp")):
            task = asyncio.create_task(serve._handle_scan(socket, request))
            await asyncio.sleep(0)
            self.assertEqual(socket.messages[0]["type"], "scan_ready")
            token = scan.claim("1")
            target = fax_scan.SCAN_DIR / f"ants-scan-{token}.tif"
            try:
                process = await asyncio.create_subprocess_exec(
                    "gs", "-q", "-dNOPAUSE", "-dBATCH", "-sDEVICE=tiffg4",
                    f"-sOutputFile={target}", "-",
                    stdin=asyncio.subprocess.PIPE,
                )
                await process.communicate(b"%!PS\nshowpage\nshowpage\n")
                self.assertEqual(process.returncode, 0)
                await scan.finish(token, "SUCCESS")
                await task
                self.assertEqual(socket.messages[1]["type"], "scan_complete")
                pdf = base64.b64decode(socket.messages[1]["pdf"])
                self.assertTrue(pdf.startswith(b"%PDF-"))
                self.assertEqual(len(re.findall(rb"/Type\s*/Page\b", pdf)), 2)
                self.assertFalse(target.exists())
            finally:
                target.unlink(missing_ok=True)
                if not task.done():
                    socket.closed.set()
                    await task

    async def test_disconnect_before_claim_cancels_scan(self):
        scan = FaxScan()
        socket = ScanSocket()
        with patch.object(serve, "fax_scan", scan), \
             patch.object(serve, "cue_runner", SimpleNamespace(_task=None)), \
             patch.object(serve, "scene_runner", SimpleNamespace(_scene_task=None)):
            task = asyncio.create_task(serve._handle_scan(socket, {"requestId": str(uuid.uuid4())}))
            await asyncio.sleep(0)
            socket.closed.set()
            await task
            self.assertIsNone(scan.pending)
