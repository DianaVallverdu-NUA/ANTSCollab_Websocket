import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cue_runner import CueRunner, handle_agi, validate_cues
from scene_runner import SceneRunner


def cue(name, trigger=None, cue_type="sequential", scene=None):
    return {
        "id": name, "label": name, "type": cue_type, "trigger": trigger,
        "scene": scene or {"name": name, "durationMS": 0, "tracks": []},
    }


class FakeSceneRunner:
    def __init__(self):
        self.started = []
        self.scenes = []
        self.release = asyncio.Event()
        self.background_events = []

    async def stop(self):
        pass

    async def run_scene(self, scene, asset_dir, before_action=None, after_action=None):
        self.started.append(scene["name"])
        self.scenes.append(scene)
        await self.release.wait()
        self.release.clear()

    async def run_action(self, action, propagate_errors, persistent):
        self.background_events.append(("start", action["id"]))
        try:
            await asyncio.Future()
        finally:
            self.background_events.append(("stop", action["id"]))


class CueRunnerTests(unittest.IsolatedAsyncioTestCase):
    async def test_recording_references_resolve_for_background_fax_and_phone(self):
        ref = "recording:12345678-1234-1234-1234-123456789abc"
        sound = {"file": ref, "durationMS": 5000}
        cues = validate_cues([
            {"id": "bg", "type": "background_sound", "backgroundSound": ref},
            cue("scene"),
            {"id": "end", "type": "background_end", "backgroundOwner": "bg"},
            {"id": "fax", "type": "outgoing_fax", "numbers": [{"number": "1"}], "speakerSound": sound},
            {"id": "phone", "type": "outgoing_phone_call", "numbers": [{"number": "2", "sound": sound}],
             "steps": [{"type": "play", "sound": sound}]},
        ], SceneRunner, {})
        self.assertEqual(cues[0]["backgroundSound"], ref)
        self.assertEqual(cues[3]["speakerSound"]["file"], ref)
        self.assertEqual(cues[4]["trigger"]["numbers"]["2"][0]["file"], ref)
        self.assertEqual(cues[4]["trigger"]["steps"][0]["file"], ref)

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

    async def test_conditional_runs_only_selected_branch_then_continues(self):
        for number in ("1", "2"):
            with self.subTest(number=number), tempfile.TemporaryDirectory() as directory:
                self.scene_runner.started.clear()
                self.reports.clear()
                cues = validate_cues([
                    {"id": "fax", "type": "outgoing_fax", "numbers": [{"number": "1"}, {"number": "2"}]},
                    {"id": "choice", "label": "Choice", "type": "conditional", "sourceCueId": "fax", "branchNumbers": ["1", "2"]},
                    {**cue("one"), "conditions": [{"cueId": "choice", "number": "1"}]},
                    {**cue("two"), "conditions": [{"cueId": "choice", "number": "2"}]},
                    cue("after"),
                ], SceneRunner, {})
                await self.runner.start(cues, Path(directory), self.report)
                self.runner.notify("outgoing_fax", number)
                expected = "one" if number == "1" else "two"
                await self.wait_for(lambda: self.scene_runner.started == [expected])
                self.scene_runner.release.set()
                await self.wait_for(lambda: self.scene_runner.started == [expected, "after"])
                self.scene_runner.release.set()
                await asyncio.wait_for(self.runner._task, 1)
                self.assertEqual(self.reports, [("completed", None)])

    async def test_conditional_missing_value_and_branch_report_errors(self):
        for test_number, expected in ((None, "No dialled number"), ("2", "No branch")):
            with self.subTest(number=test_number), tempfile.TemporaryDirectory() as directory:
                self.reports.clear()
                cues = validate_cues([
                    {"id": "choice", "label": "Choice", "type": "conditional", "sourceCueId": "fax",
                     "branchNumbers": ["1"], "testNumber": test_number},
                    {**cue("one"), "conditions": [{"cueId": "choice", "number": "1"}]},
                ], SceneRunner, {})
                await self.runner.start(cues, Path(directory), self.report, test=True)
                await asyncio.wait_for(self.runner._task, 1)
                self.assertEqual(self.reports[0][0], "error")
                self.assertIn(expected, self.reports[0][1])

    async def test_conditional_test_number_is_local_to_test_run(self):
        cues = validate_cues([
            {"id": "choice", "label": "Choice", "type": "conditional", "sourceCueId": "fax",
             "branchNumbers": ["1"], "testNumber": "1"},
            {**cue("one"), "conditions": [{"cueId": "choice", "number": "1"}]},
        ], SceneRunner, {})
        with tempfile.TemporaryDirectory() as directory:
            await self.runner.start(cues, Path(directory), self.report, test=True)
            await self.wait_for(lambda: self.scene_runner.started == ["one"])
            self.scene_runner.release.set()
            await asyncio.wait_for(self.runner._task, 1)
        with tempfile.TemporaryDirectory() as directory:
            self.reports.clear()
            await self.runner.start(cues, Path(directory), self.report)
            await asyncio.wait_for(self.runner._task, 1)
            self.assertIn("No dialled number", self.reports[0][1])

    def test_conditional_rejects_invalid_membership(self):
        with self.assertRaisesRegex(ValueError, "branch membership"):
            validate_cues([{**cue("one"), "conditions": [{"cueId": "missing", "number": "1"}]}], SceneRunner, {})

    async def test_conditional_branch_keeps_background_scope_and_arms_easter_egg(self):
        sound = Path(self.temp.name) / "sound.wav"
        sound.touch()
        branch = [{"cueId": "choice", "number": "1"}]
        cues = validate_cues([
            {"id": "fax", "type": "outgoing_fax", "number": "1"},
            {"id": "choice", "label": "Choice", "type": "conditional", "sourceCueId": "fax", "branchNumbers": ["1", "2"]},
            {"id": "bg", "type": "background_sound", "backgroundSound": "sound", "conditions": branch},
            {**cue("scene"), "conditions": branch},
            {**cue("egg", {"type": "outgoing_fax", "value": "77"}, "easter_egg"), "conditions": branch},
            {"id": "end:bg", "type": "background_end", "backgroundOwner": "bg", "conditions": branch},
            {**cue("skipped"), "conditions": [{"cueId": "choice", "number": "2"}]},
            cue("after"),
        ], SceneRunner, {"sound": sound})
        await self.runner.start(cues, Path(self.temp.name), self.report)
        self.runner.notify("outgoing_fax", "1")
        await self.wait_for(lambda: self.scene_runner.started == ["scene"])
        await self.wait_for(lambda: ("start", "bg") in self.scene_runner.background_events)
        self.scene_runner.release.set()
        await self.wait_for(lambda: self.scene_runner.started == ["scene", "after"])
        self.assertIn(("stop", "bg"), self.scene_runner.background_events)
        self.runner.notify("outgoing_fax", "77")
        self.scene_runner.release.set()
        await self.wait_for(lambda: self.scene_runner.started == ["scene", "after", "egg"])
        self.scene_runner.release.set()
        await self.runner.stop()

    async def test_phone_number_is_recorded_after_script_and_selects_branch(self):
        from unittest.mock import AsyncMock, Mock
        sound = Path(self.temp.name) / "sound.wav"
        sound.touch()
        cues = validate_cues([
            {"id": "phone", "type": "outgoing_phone_call", "numbers": [{"number": "1"}, {"number": "2"}],
             "steps": [{"type": "play", "sound": {"file": "sound"}}]},
            {"id": "choice", "label": "Choice", "type": "conditional", "sourceCueId": "phone", "branchNumbers": ["2"]},
            {**cue("matched"), "conditions": [{"cueId": "choice", "number": "2"}]},
        ], SceneRunner, {"sound": sound})
        await self.runner.start(cues, Path(self.temp.name), self.report)
        entered, release = asyncio.Event(), asyncio.Event()
        async def script(_channel, _steps):
            entered.set()
            await release.wait()
        reader = asyncio.StreamReader()
        reader.feed_data(b"agi_channel: PJSIP/1000-1\nagi_arg_1: outgoing_phone_call\nagi_arg_2: 2\n\n")
        writer = Mock()
        writer.wait_closed = AsyncMock()
        with patch("cue_runner.run_phone_script", script):
            task = asyncio.create_task(handle_agi(reader, writer, self.runner, "1000"))
            await entered.wait()
            self.assertEqual(self.scene_runner.started, [])
            release.set()
            await task
            await self.wait_for(lambda: self.scene_runner.started == ["matched"])
        self.scene_runner.release.set()
        await asyncio.wait_for(self.runner._task, 1)

    async def test_nested_conditional_skips_unselected_branch_and_continues(self):
        cues = validate_cues([
            {"id": "fax", "type": "outgoing_fax", "number": "1"},
            {"id": "outer", "label": "Outer", "type": "conditional", "sourceCueId": "fax", "branchNumbers": ["1", "2"]},
            {"id": "inner", "label": "Inner", "type": "conditional", "sourceCueId": "fax", "branchNumbers": ["1"],
             "conditions": [{"cueId": "outer", "number": "1"}]},
            {**cue("nested"), "conditions": [{"cueId": "outer", "number": "1"}, {"cueId": "inner", "number": "1"}]},
            {**cue("skipped"), "conditions": [{"cueId": "outer", "number": "2"}]},
            cue("after"),
        ], SceneRunner, {})
        await self.runner.start(cues, Path(self.temp.name), self.report)
        self.runner.notify("outgoing_fax", "1")
        await self.wait_for(lambda: self.scene_runner.started == ["nested"])
        self.scene_runner.release.set()
        await self.wait_for(lambda: self.scene_runner.started == ["nested", "after"])
        self.scene_runner.release.set()
        await asyncio.wait_for(self.runner._task, 1)

    async def test_nested_background_restores_outer_and_easter_egg_stays_armed(self):
        sound = Path(self.temp.name) / "sound.wav"
        sound.touch()
        def background(name):
            return {"id": name, "label": name, "type": "background_sound",
                    "backgroundSound": "sound"}
        def end(name):
            return {"id": f"end:{name}", "type": "background_end", "backgroundOwner": name}
        egg = cue("egg", {"type": "outgoing_fax", "value": "123"}, "easter_egg")
        cues = validate_cues([
            background("outer"), cue("opening"), background("inner"), cue("first"), end("inner"),
            cue("second"), egg, end("outer"), cue("after"),
        ], SceneRunner, {"sound": sound})
        await self.runner.start(cues, Path(self.temp.name), self.report)
        await self.wait_for(lambda: self.scene_runner.started == ["opening"])
        await self.wait_for(lambda: ("start", "outer") in self.scene_runner.background_events)
        self.scene_runner.release.set()
        await self.wait_for(lambda: self.scene_runner.started == ["opening", "first"])
        await self.wait_for(lambda: ("start", "inner") in self.scene_runner.background_events)
        self.scene_runner.release.set()
        await self.wait_for(lambda: self.scene_runner.started == ["opening", "first", "second"])
        await self.wait_for(lambda: self.scene_runner.background_events.count(("start", "outer")) == 2)
        self.scene_runner.release.set()
        await self.wait_for(lambda: self.scene_runner.started == ["opening", "first", "second", "after"])
        self.assertIn(("stop", "outer"), self.scene_runner.background_events)
        self.runner.notify("outgoing_fax", "123")
        self.scene_runner.release.set()
        await self.wait_for(lambda: self.scene_runner.started[-1] == "egg")
        self.scene_runner.release.set()
        self.assertTrue(self.runner._armed)
        await self.runner.stop()

    def test_scoped_background_validation_rejects_empty_or_unbalanced(self):
        sound = Path(self.temp.name) / "sound.wav"
        sound.touch()
        start = {"id": "bg", "type": "background_sound", "backgroundSound": "sound"}
        end = {"id": "end", "type": "background_end", "backgroundOwner": "bg"}
        with self.assertRaisesRegex(ValueError, "sub-cue"):
            validate_cues([start, end], SceneRunner, {"sound": sound})
        with self.assertRaisesRegex(ValueError, "Unclosed"):
            validate_cues([start, cue("scene")], SceneRunner, {"sound": sound})
        with self.assertRaisesRegex(ValueError, "Unbalanced"):
            validate_cues([end], SceneRunner, {"sound": sound})

    async def test_light_sequence_effects_use_legacy_timings_and_colors(self):
        class Led:
            color = (0, 0, 0)
            calls = []

            def pulse(self, **kwargs):
                self.calls.append(("pulse", kwargs))

            def blink(self, **kwargs):
                self.calls.append(("blink", kwargs))

            def off(self):
                pass

        runner = SceneRunner(None)
        runner._led = Led()
        red = {"r": 255, "g": 0, "b": 0}
        blue = {"r": 0, "g": 0, "b": 255}
        await runner._play_light({"type": "led_strip_sequence", "frames": [
            {"colour": red, "duration": 1},
            {"colour": blue, "duration": 1, "effect": "blink"},
            {"colour": red, "endColour": blue, "duration": 1, "effect": "transition"},
            {"colour": blue, "endColour": red, "duration": 1, "effect": "twinkle", "brightness": 50},
        ]})
        blink, transition, twinkle = runner._led.calls
        self.assertEqual(blink[1]["on_time"], 3)
        self.assertEqual(blink[1]["off_time"], 1)
        self.assertEqual(blink[1]["off_color"], (1, 0, 0))
        self.assertEqual(transition[1]["fade_out_time"], 0.001)
        self.assertEqual(transition[1]["off_color"], (0, 0, 1))
        self.assertEqual(twinkle[1]["on_time"], 1)
        self.assertEqual(twinkle[1]["off_time"], 1)
        self.assertEqual(twinkle[1]["off_color"], (0.5, 0, 0))

    async def wait_for(self, predicate):
        async def wait():
            while not predicate():
                await asyncio.sleep(0)
        await asyncio.wait_for(wait(), 1)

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

    async def test_phone_cue_waits_for_call_to_finish_before_next_scene(self):
        sound = Path(self.temp.name) / "sound.wav"
        sound.touch()
        cues = validate_cues([
            {"id": "call", "type": "outgoing_phone_call", "number": "123",
             "steps": [{"type": "play", "sound": {"file": "sound"}}]},
            cue("after"),
        ], SceneRunner, {"sound": sound})
        await self.runner.start(cues, Path(self.temp.name), self.report)
        release = asyncio.Event()
        entered = asyncio.Event()

        async def call_script(_channel, _steps):
            entered.set()
            await release.wait()

        reader = asyncio.StreamReader()
        reader.feed_data(b"agi_channel: PJSIP/1000-1\nagi_arg_1: outgoing_phone_call\nagi_arg_2: 123\n\n")
        from unittest.mock import AsyncMock, Mock
        writer = Mock()
        writer.wait_closed = AsyncMock()
        with patch("cue_runner.run_phone_script", call_script):
            task = asyncio.create_task(handle_agi(reader, writer, self.runner, "1000"))
            await entered.wait()
            self.assertEqual(self.scene_runner.started, [])
            release.set()
            await task
            await self.wait_for(lambda: self.scene_runner.started == ["after"])

    async def test_phone_cue_plays_number_specific_intro_before_shared_steps(self):
        sound = Path(self.temp.name) / "sound.wav"
        sound.touch()
        cues = validate_cues([
            {"id": "call", "type": "outgoing_phone_call",
             "numbers": [{"number": "123"}, {"number": "456", "sound": {"file": "sound"}}],
             "steps": [{"type": "play", "sound": {"file": "sound"}}]},
            cue("after"),
        ], SceneRunner, {"sound": sound})
        await self.runner.start(cues, Path(self.temp.name), self.report)
        played = []

        async def call_script(_channel, steps):
            played.extend(steps)

        reader = asyncio.StreamReader()
        reader.feed_data(b"agi_channel: PJSIP/1000-1\nagi_arg_1: outgoing_phone_call\nagi_arg_2: 456\n\n")
        from unittest.mock import AsyncMock, Mock
        writer = Mock()
        writer.wait_closed = AsyncMock()
        with patch("cue_runner.run_phone_script", call_script):
            await handle_agi(reader, writer, self.runner, "1000")
            await self.wait_for(lambda: self.scene_runner.started == ["after"])
        self.assertEqual(len(played), 2)
        self.assertEqual(played[0]["file"], str(sound))

    async def test_fax_cue_advances_only_on_matching_fax_event(self):
        cues = validate_cues([
            {"id": "fax", "type": "outgoing_fax", "number": "456"},
            cue("after"),
        ], SceneRunner, {})
        await self.runner.start(cues, Path(self.temp.name), self.report)
        self.runner.notify("outgoing_fax", "999")
        await asyncio.sleep(0)
        self.assertEqual(self.scene_runner.started, [])
        self.runner.notify("outgoing_fax", "456")
        await self.wait_for(lambda: self.scene_runner.started == ["after"])

    async def test_each_fax_number_advances_via_agi_only_once(self):
        from unittest.mock import AsyncMock, Mock

        for number in ("123", "456"):
            with self.subTest(number=number):
                cues = validate_cues([
                    {"id": "fax", "type": "outgoing_fax",
                     "numbers": [{"number": "123"}, {"number": "456"}]},
                    cue("after"),
                ], SceneRunner, {})
                self.scene_runner.started.clear()
                await self.runner.start(cues, Path(self.temp.name), self.report)
                self.runner.notify("outgoing_fax", "999")
                await asyncio.sleep(0)
                self.assertEqual(self.scene_runner.started, [])
                reader = asyncio.StreamReader()
                reader.feed_data(
                    f"agi_channel: PJSIP/1000-1\nagi_arg_1: outgoing_fax\nagi_arg_2: {number}\n\n".encode()
                )
                writer = Mock()
                writer.wait_closed = AsyncMock()
                await handle_agi(reader, writer, self.runner, "1000")
                await self.wait_for(lambda: self.scene_runner.started == ["after"])
                self.runner.notify("outgoing_fax", number)
                self.scene_runner.release.set()
                await self.runner._task
                self.assertEqual(self.scene_runner.started, ["after"])

    def test_fax_number_validation_rejects_empty_invalid_and_duplicate_numbers(self):
        for numbers in ([], [{"number": ""}], [{"number": "12x"}],
                        [{"number": "123"}, {"number": "123"}]):
            with self.subTest(numbers=numbers), self.assertRaises(ValueError):
                validate_cues([{"id": "fax", "type": "outgoing_fax", "numbers": numbers}], SceneRunner, {})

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
            button = self.runner._buttons["16"]
            button.when_pressed()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertEqual(self.scene_runner.started, ["button"])
            self.assertTrue(button.closed)

    async def test_easter_eggs_stay_armed_repeat_and_queue_without_blocking(self):
        trigger = {"type": "outgoing_phone_call", "value": "123"}
        cues = [cue("first"), cue("egg", trigger, "easter_egg"), cue("last")]
        await self.runner.start(cues, Path(self.temp.name), self.report)
        await asyncio.sleep(0)
        self.runner.notify("outgoing_phone_call", "123")
        self.scene_runner.release.set()
        await asyncio.sleep(0)
        self.assertEqual(self.scene_runner.started, ["first", "last"])
        self.runner.notify("outgoing_phone_call", "123")
        self.runner.notify("outgoing_phone_call", "123")
        self.scene_runner.release.set()
        await asyncio.sleep(0)
        self.assertEqual(self.scene_runner.started, ["first", "last", "egg"])
        self.scene_runner.release.set()
        await asyncio.sleep(0)
        self.assertEqual(self.scene_runner.started, ["first", "last", "egg", "egg"])
        self.scene_runner.release.set()
        await asyncio.sleep(0)
        self.runner.notify("outgoing_phone_call", "123")
        await asyncio.sleep(0)
        self.assertEqual(self.scene_runner.started, ["first", "last", "egg", "egg", "egg"])

    async def test_testing_easter_egg_runs_once(self):
        trigger = {"type": "outgoing_fax", "value": "123"}
        await self.runner.start([cue("egg", trigger, "easter_egg")], Path(self.temp.name), self.report, True)
        self.runner.notify("outgoing_fax", "123")
        self.runner.notify("outgoing_fax", "123")
        await asyncio.sleep(0)
        self.assertEqual(self.scene_runner.started, ["egg"])
        self.scene_runner.release.set()
        await self.runner._task
        self.assertEqual(self.reports, [("completed", None)])

    async def test_testing_sequential_cue_plays_full_scene_duration(self):
        state = {"type": "audio", "kind": "state", "startTime": 0, "durationMS": 5000}
        scene = {"name": "one", "durationMS": 5000, "tracks": [{"actions": [state]}]}
        await self.runner.start([cue("one", scene=scene)], Path(self.temp.name), self.report, True)
        await self.wait_for(lambda: bool(self.scene_runner.scenes))
        self.assertEqual(self.scene_runner.scenes[0]["durationMS"], 5000)
        self.scene_runner.release.set()
        await self.runner._task

    async def test_scene_failure_is_reported_and_cleans_up(self):
        async def fail(scene, asset_dir, before_action=None, after_action=None):
            raise RuntimeError("device unavailable")
        self.scene_runner.run_scene = fail
        await self.runner.start([cue("one")], Path(self.temp.name), self.report)
        with self.assertLogs("cue_runner", level="ERROR"):
            await self.runner._task
        self.assertEqual(self.reports, [("error", "device unavailable")])
        self.assertFalse(Path(self.temp.name).exists())

    async def test_easter_egg_and_sequential_share_button_without_duplicate_gpio(self):
        class FakeButton:
            def __init__(self, pin, bounce_time):
                self.closed = False

            def close(self):
                self.closed = True

        import sys
        from types import SimpleNamespace
        trigger = {"type": "button", "value": "16"}
        with patch.dict(sys.modules, {"gpiozero": SimpleNamespace(Button=FakeButton)}):
            await self.runner.start(
                [cue("egg", trigger, "easter_egg"), cue("next", trigger)],
                Path(self.temp.name), self.report,
            )
            button = self.runner._buttons["16"]
            button.when_pressed()
            await self.wait_for(lambda: self.scene_runner.started == ["egg"])
            self.assertFalse(button.closed)
            self.scene_runner.release.set()
            await self.wait_for(lambda: self.scene_runner.started == ["egg", "next"])
            self.assertFalse(button.closed)

    async def test_background_continues_through_easter_egg_and_ends_on_trigger(self):
        trigger = {"type": "outgoing_phone_call", "value": "1"}
        end = {"type": "outgoing_phone_call", "value": "2"}
        background = cue("bed", cue_type="background")
        background.update(backgroundSound="sound.wav", endTrigger=end)
        await self.runner.start(
            [background, cue("egg", trigger, "easter_egg"), cue("last", trigger)],
            Path(self.temp.name), self.report,
        )
        await self.wait_for(lambda: bool(self.scene_runner.background_events))
        self.assertEqual(self.scene_runner.background_events, [("start", "bed")])
        self.runner.notify("outgoing_phone_call", "1")
        await self.wait_for(lambda: "egg" in self.scene_runner.started)
        self.assertEqual(self.scene_runner.background_events, [("start", "bed")])
        self.runner.notify("outgoing_phone_call", "2")
        await self.wait_for(lambda: ("stop", "bed") in self.scene_runner.background_events)
        self.scene_runner.release.set()
        await self.wait_for(lambda: "last" in self.scene_runner.started)
        self.assertEqual(self.scene_runner.background_events.count(("start", "bed")), 1)

    async def test_end_cue_stops_only_its_own_background(self):
        first = cue("first", cue_type="background")
        first.update(backgroundSound="first.wav", backgroundLight="light.json", endCueId="end")
        second = cue("second", cue_type="background")
        second.update(backgroundSound="second.wav")
        end = cue("end")
        await self.runner.start([first, second, end], Path(self.temp.name), self.report)
        await self.wait_for(lambda: self.scene_runner.started == ["end"])
        self.assertEqual([action["owner"] for action in self.runner._background], ["second"])

    async def test_end_trigger_after_last_cue_cleans_uploads(self):
        end = {"type": "outgoing_fax", "value": "987"}
        background = cue("bed", cue_type="background")
        background.update(backgroundSound="sound.wav", endTrigger=end)
        await self.runner.start([background], Path(self.temp.name), self.report)
        await self.wait_for(lambda: bool(self.scene_runner.background_events))
        self.assertEqual(self.reports, [])
        self.runner.notify("outgoing_fax", "987")
        await asyncio.wait_for(self.runner._task, 1)
        self.assertIn(("stop", "bed"), self.scene_runner.background_events)
        self.assertEqual(self.reports, [("completed", None)])
        self.assertFalse(Path(self.temp.name).exists())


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

    def test_easter_egg_requires_trigger(self):
        with self.assertRaisesRegex(ValueError, "require a trigger"):
            validate_cues([cue("egg", cue_type="easter_egg")], SceneRunner(None), {})

    def test_background_rejects_missing_asset(self):
        background = cue("background", cue_type="background")
        background["backgroundSound"] = "missing"
        with self.assertRaisesRegex(ValueError, "missing asset"):
            validate_cues([background], SceneRunner(None), {})

class LightHandoffTests(unittest.IsolatedAsyncioTestCase):
    async def test_background_light_resumes_after_scene_light_finishes(self):
        events = []
        runner = SceneRunner(None)

        async def fake_light(action, persistent=False):
            events.append(("start", action["id"]))
            try:
                if persistent:
                    await asyncio.Future()
                await asyncio.sleep(0.01)
            finally:
                events.append(("stop", action["id"]))

        runner._play_light = fake_light
        cue_runner = CueRunner(runner)
        with tempfile.TemporaryDirectory() as temp_dir:
            background = cue("background", cue_type="background")
            background["backgroundLight"] = "light.json"
            scene = {"name": "scene", "durationMS": 30, "tracks": [{"actions": [{
                "id": "scene-light", "type": "led_strip", "kind": "state",
                "file": "light.json", "startTime": 10, "durationMS": 10,
            }]}]}
            reports = []
            async def report(status, error):
                reports.append((status, error))
            await cue_runner.start([background, cue("scene", scene=scene)], Path(temp_dir), report)
            try:
                async def wait_for_resume():
                    while events.count(("start", "background")) < 2:
                        await asyncio.sleep(0.001)
                await asyncio.wait_for(wait_for_resume(), 1)
                self.assertEqual(events[:4], [
                    ("start", "background"), ("stop", "background"),
                    ("start", "scene-light"), ("stop", "scene-light"),
                ])
            finally:
                await cue_runner.stop()


if __name__ == "__main__":
    unittest.main()
