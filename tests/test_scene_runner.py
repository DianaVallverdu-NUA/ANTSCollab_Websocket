import tempfile
import unittest
import asyncio
import json
from pathlib import Path
from unittest.mock import Mock

from scene_runner import SceneRunner


class SceneRunnerTests(unittest.TestCase):
    def test_recording_scene_audio_uses_latest_file_without_looping(self):
        async def run():
            from unittest.mock import AsyncMock, patch
            ref = "recording:12345678-1234-1234-1234-123456789abc"
            with tempfile.TemporaryDirectory() as directory:
                recording = Path(directory) / "12345678-1234-1234-1234-123456789abc.wav"
                recording.write_bytes(b"first")
                runner = SceneRunner(Mock())
                process = Mock(returncode=0)
                process.wait = AsyncMock(return_value=0)
                with patch("phone_call.recordings_dir", return_value=Path(directory)), \
                     patch("scene_runner.shutil.which", return_value="/usr/bin/vlc"), \
                     patch("scene_runner.asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=process) as start:
                    await runner._play_audio({"file": ref, "durationMS": 30000})
                    args = start.call_args.args
                    self.assertEqual(args[-1], str(recording))
                    self.assertNotIn("--loop", args)
                    recording.write_bytes(b"new")
                    await runner._play_audio({"file": ref, "durationMS": 30000})
                    self.assertEqual(recording.read_bytes(), b"new")
        asyncio.run(run())

    def test_missing_recording_stops_scene_and_reports_error(self):
        async def run():
            ref = "recording:12345678-1234-1234-1234-123456789abc"
            scene = {"tracks": [{"actions": [
                {"id": "missing", "type": "audio", "file": ref, "startTime": 0, "durationMS": 10000},
                {"id": "later", "type": "blank", "file": "", "startTime": 5000, "durationMS": 0},
            ]}], "durationMS": 10000}
            runner = SceneRunner(Mock())
            calls = []
            async def report(status, error):
                calls.append((status, error))
            runnable = runner.resolve_scene_assets(scene, {})
            with tempfile.TemporaryDirectory() as directory:
                from unittest.mock import patch
                with patch("phone_call.recordings_dir", return_value=Path(directory)):
                    await runner.play(runnable, None, report)
                    await asyncio.wait_for(runner._scene_task, timeout=1)
            self.assertEqual(calls[0][0], "error")
            self.assertIn("No audience recording", calls[0][1])
        asyncio.run(run())

    def test_constant_and_pulsing_background_apply_brightness(self):
        async def run():
            with tempfile.TemporaryDirectory() as directory:
                file = Path(directory) / "light.json"
                runner = SceneRunner(Mock())
                light = Mock()
                file.write_text(json.dumps({"type": "constant", "colour": {"r": 255, "g": 0, "b": 0}, "brightness": 50}))
                await runner._pulse_led(light, {"file": str(file), "durationMS": 0})
                self.assertEqual(light.color, (0.5, 0.0, 0.0))
                file.write_text(json.dumps({"type": "pulsing", "startColour": {"r": 255, "g": 0, "b": 0},
                                            "endColour": {"r": 0, "g": 0, "b": 255}, "durationMS": 1000, "brightness": 25}))
                await runner._pulse_led(light, {"file": str(file), "durationMS": 0})
                self.assertEqual(light.pulse.call_args.kwargs["on_color"], (0.25, 0.0, 0.0))
                self.assertEqual(light.pulse.call_args.kwargs["off_color"], (0.0, 0.0, 0.25))
        asyncio.run(run())

    def test_resolves_asset_references_without_mutating_source_scene(self):
        asset_id = "0b4e14e1-4a2d-4c64-b891-6972e40cfb32"
        scene = {
            "tracks": [
                {
                    "kind": "action",
                    "actions": [
                        {
                            "id": "action-1",
                            "type": "audio",
                            "kind": "action",
                            "file": asset_id,
                            "startTime": 0,
                            "durationMS": 1000,
                        }
                    ],
                }
            ]
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            asset_path = Path(temp_dir) / "sound.wav"
            asset_path.touch()
            result = SceneRunner.resolve_scene_assets(
                scene, {asset_id: asset_path}
            )

        self.assertEqual(
            result["tracks"][0]["actions"][0]["file"], str(asset_path)
        )
        self.assertEqual(scene["tracks"][0]["actions"][0]["file"], asset_id)

    def test_rejects_missing_assets(self):
        scene = {
            "tracks": [
                {
                    "kind": "action",
                    "actions": [
                        {
                            "id": "action-1",
                            "type": "audio",
                            "file": "missing",
                            "startTime": 0,
                            "durationMS": 1000,
                        }
                    ],
                }
            ]
        }

        with self.assertRaisesRegex(ValueError, "missing asset"):
            SceneRunner.resolve_scene_assets(scene, {})

    def test_rejects_non_fax_call_actions(self):
        scene = {
            "tracks": [
                {
                    "kind": "action",
                    "actions": [
                        {
                            "id": "action-1",
                            "type": "call",
                            "sub_type": "sms",
                            "file": "asset-id",
                            "startTime": 0,
                            "durationMS": 1000,
                        }
                    ],
                }
            ]
        }

        with self.assertRaisesRegex(ValueError, "Only fax and phone calls"):
            SceneRunner.resolve_scene_assets(scene, {})

    def test_unknown_fax_duration_reserves_one_minute(self):
        asset_id = "0b4e14e1-4a2d-4c64-b891-6972e40cfb32"
        scene = {
            "durationMS": 0,
            "tracks": [
                {
                    "kind": "action",
                    "actions": [
                        {
                            "id": "fax-1",
                            "type": "call",
                            "sub_type": "fax",
                            "file": asset_id,
                            "startTime": 0,
                            "durationMS": 0,
                        }
                    ],
                }
            ],
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            asset_path = Path(temp_dir) / "fax.tif"
            asset_path.touch()
            result = SceneRunner.resolve_scene_assets(
                scene, {asset_id: asset_path}
            )

        self.assertEqual(result["durationMS"], 60_000)

    def test_rejects_invalid_timing(self):
        scene = {
            "tracks": [
                {
                    "kind": "action",
                    "actions": [
                        {
                            "id": "action-1",
                            "type": "audio",
                            "file": "asset-id",
                            "startTime": True,
                            "durationMS": 1000,
                        }
                    ],
                }
            ]
        }

        with self.assertRaisesRegex(ValueError, "timing"):
            SceneRunner.resolve_scene_assets(scene, {"asset-id": Path("unused")})

    def test_converts_rgb_channels_to_gpiozero_values(self):
        self.assertEqual(
            SceneRunner._color({"r": 255, "g": 127.5, "b": 0}),
            (1, 0.5, 0),
        )

    def test_rejects_rgb_channels_out_of_range(self):
        with self.assertRaisesRegex(ValueError, "between 0 and 255"):
            SceneRunner._color({"r": 256, "g": 0, "b": 0})

    def test_brightness_defaults_to_full_and_validates_range(self):
        self.assertEqual(SceneRunner._brightness(None), 1.0)
        self.assertEqual(SceneRunner._brightness(25), 0.25)
        with self.assertRaisesRegex(ValueError, "between 0 and 100"):
            SceneRunner._brightness(101)


if __name__ == "__main__":
    unittest.main()
