import asyncio
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import serve
from cue_runner import CueRunner
from scene_runner import SceneRunner


class FakeSceneRunner:
    resolve_scene_assets = staticmethod(SceneRunner.resolve_scene_assets)

    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.asset = None

    async def stop(self):
        pass

    async def run_scene(self, scene, asset_dir, before_action=None, after_action=None):
        self.asset = Path(scene["tracks"][0]["actions"][0]["file"])
        self.started.set()
        await self.release.wait()

    async def run_action(self, action, propagate_errors, persistent):
        self.asset = Path(action["file"])
        self.started.set()
        await self.release.wait()


class FakeSocket:
    def __init__(self, frames):
        self.frames = iter(frames)
        self.messages = []

    async def recv(self):
        return next(self.frames)

    async def send(self, value):
        self.messages.append(json.loads(value))


class CueUploadTests(unittest.IsolatedAsyncioTestCase):
    async def test_uploaded_asset_remains_available_until_test_finishes(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            asset_id = str(uuid.uuid4())
            request_id = str(uuid.uuid4())
            scene = {"durationMS": 1, "tracks": [{"actions": [{
                "type": "audio", "kind": "action", "file": asset_id,
                "startTime": 0, "durationMS": 1,
            }]}]}
            trigger = {"type": "outgoing_fax", "value": "123"}
            message = {
                "type": "load_cues", "requestId": request_id, "test": True,
                "assets": [{"id": asset_id, "filename": "sound.wav", "size": 3}],
                "cues": [{"type": "easter_egg", "trigger": trigger, "scene": scene}],
            }
            socket = FakeSocket([b"abc"])
            scene_runner = FakeSceneRunner()
            cue_runner = CueRunner(scene_runner)
            with patch.object(serve, "UPLOAD_DIR", Path(temp_dir)), \
                 patch.object(serve, "scene_runner", scene_runner), \
                 patch.object(serve, "cue_runner", cue_runner):
                try:
                    await serve._handle_load_cues(socket, message)
                    self.assertEqual(socket.messages[0]["status"], "accepted")
                    self.assertFalse(scene_runner.started.is_set())
                    cue_runner.notify("outgoing_fax", "123")
                    await asyncio.wait_for(scene_runner.started.wait(), 1)
                    self.assertEqual(scene_runner.asset.read_bytes(), b"abc")
                    scene_runner.release.set()
                    await asyncio.wait_for(cue_runner._task, 1)
                    self.assertFalse(scene_runner.asset.exists())
                    self.assertEqual(socket.messages[-1]["status"], "completed")
                finally:
                    await cue_runner.stop()

    async def test_background_assets_are_uploaded_and_resolved(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            asset_id = str(uuid.uuid4())
            request_id = str(uuid.uuid4())
            message = {
                "type": "load_cues", "requestId": request_id, "test": False,
                "assets": [{"id": asset_id, "filename": "sound.wav", "size": 3}],
                "cues": [{"id": "bg", "type": "background", "trigger": None,
                          "scene": None, "backgroundSound": asset_id}],
            }
            socket = FakeSocket([b"abc"])
            scene_runner = FakeSceneRunner()
            cue_runner = CueRunner(scene_runner)
            with patch.object(serve, "UPLOAD_DIR", Path(temp_dir)), \
                 patch.object(serve, "scene_runner", scene_runner), \
                 patch.object(serve, "cue_runner", cue_runner):
                try:
                    await serve._handle_load_cues(socket, message)
                    await asyncio.wait_for(scene_runner.started.wait(), 1)
                    self.assertEqual(scene_runner.asset.read_bytes(), b"abc")
                    await cue_runner.stop()
                    self.assertFalse(scene_runner.asset.exists())
                finally:
                    await cue_runner.stop()
