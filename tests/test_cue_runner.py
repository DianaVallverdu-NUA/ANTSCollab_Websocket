import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cue_runner import CueRunner, handle_agi, validate_cues
from scene_runner import SceneRunner


def cue(name, trigger=None):
    return {"id": name, "label": name, "trigger": trigger, "scene": {"name": name, "tracks": []}}


class FakeSceneRunner:
    def __init__(self):
        self.started = []
        self.release = asyncio.Event()

    async def stop(self):
        pass

    async def _run_scene(self, scene, asset_dir):
        self.started.append(scene["name"])
        await self.release.wait()
        self.release.clear()


class CueRunnerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.scene_runner = FakeSceneRunner()
        self.runner = CueRunner(self.scene_runner)
        self.reports = []

    async def asyncTearDown(self):
        await self.runner.stop()
        self.temp.cleanup()

    async def report(self, status, error):
        self.reports.append((status, error))

    async def test_triggerless_cues_run_in_sequence_and_ignore_early_trigger(self):
        phone = {"type": "outgoing_phone_call", "value": "123"}
        cues = [cue("first"), cue("second"), cue("third", phone)]
        await self.runner.start(cues, Path(self.temp.name), self.report)
        await asyncio.sleep(0)
        self.assertEqual(self.scene_runner.started, ["first"])
        self.runner.notify("outgoing_phone_call", "123")
        self.scene_runner.release.set()
        await asyncio.sleep(0)
        self.assertEqual(self.scene_runner.started, ["first", "second"])
        self.scene_runner.release.set()
        await asyncio.sleep(0)
        self.assertEqual(self.scene_runner.started, ["first", "second"])
        self.runner.notify("outgoing_fax", "123")
        self.runner.notify("outgoing_phone_call", "456")
        await asyncio.sleep(0)
        self.assertEqual(self.scene_runner.started, ["first", "second"])
        self.runner.notify("outgoing_phone_call", "123")
        await asyncio.sleep(0)
        self.assertEqual(self.scene_runner.started, ["first", "second", "third"])
        self.scene_runner.release.set()
        await self.runner._task
        self.assertEqual(self.reports, [("completed", None)])
        self.assertFalse(Path(self.temp.name).exists())

    async def test_single_triggered_cue_waits_and_triggerless_cue_starts(self):
        fax = {"type": "outgoing_fax", "value": "456"}
        await self.runner.start([cue("fax", fax)], Path(self.temp.name), self.report)
        await asyncio.sleep(0)
        self.assertEqual(self.scene_runner.started, [])
        self.runner.notify("outgoing_fax", "456")
        await asyncio.sleep(0)
        self.assertEqual(self.scene_runner.started, ["fax"])

    async def test_stop_before_task_runs_removes_uploaded_assets(self):
        await self.runner.start([cue("one")], Path(self.temp.name), self.report)
        await self.runner.stop()
        self.assertFalse(Path(self.temp.name).exists())

    async def test_agi_checks_endpoint_and_passes_event(self):
        fax = {"type": "outgoing_fax", "value": "456"}
        await self.runner.start([cue("fax", fax)], Path(self.temp.name), self.report)
        server = await asyncio.start_server(
            lambda r, w: handle_agi(r, w, self.runner, "1000"), "127.0.0.1", 0
        )
        async with server:
            port = server.sockets[0].getsockname()[1]
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"agi_channel: PJSIP/1000-000001\nagi_arg_1: outgoing_fax\nagi_arg_2: 456\n\n")
            await writer.drain()
            await reader.read()
            writer.close()
            await writer.wait_closed()
            await asyncio.sleep(0)
            self.assertEqual(self.scene_runner.started, ["fax"])

    async def test_button_is_armed_and_disarmed(self):
        class FakeButton:
            def __init__(self, pin, bounce_time):
                self.pin = pin
                self.closed = False

            def close(self):
                self.closed = True

        import sys
        from types import SimpleNamespace
        with patch.dict(sys.modules, {"gpiozero": SimpleNamespace(Button=FakeButton)}):
            await self.runner.start([cue("button", {"type": "button", "value": "16"})], Path(self.temp.name), self.report)
            button = self.runner._button
            button.when_pressed()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertEqual(self.scene_runner.started, ["button"])
            self.assertTrue(button.closed)


class CueValidationTests(unittest.TestCase):
    def test_validates_all_scenes_before_start(self):
        scene_runner = SceneRunner(None)
        cues = [cue("good"), cue("bad", {"type": "outgoing_fax", "value": "12x"})]
        with self.assertRaisesRegex(ValueError, "digits"):
            validate_cues(cues, scene_runner, {})

    def test_rejects_reserved_led_gpio(self):
        scene_runner = SceneRunner(None)
        with patch.dict("os.environ", {"GPIO_RED_PIN": "17", "GPIO_GREEN_PIN": "27", "GPIO_BLUE_PIN": "22"}):
            with self.assertRaisesRegex(ValueError, "reserved"):
                validate_cues([cue("bad", {"type": "button", "value": "17"})], scene_runner, {})


if __name__ == "__main__":
    unittest.main()
