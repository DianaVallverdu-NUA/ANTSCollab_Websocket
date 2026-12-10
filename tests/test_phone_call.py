import asyncio
import tempfile
import unittest
from pathlib import Path

from phone_call import AgiChannel, CallEnded, playback_path, resolve_phone_steps, run_phone_script
from scene_runner import SceneRunner


def snd(asset_id):
    return {"file": asset_id, "durationMS": 1000}


class FakeChannel(AgiChannel):
    def __init__(self, keys):
        self.keys = list(keys)
        self.log = []

    async def stream(self, path, digits=""):
        self.log.append(("stream", Path(path).name))
        return None

    async def wait_digit(self, seconds):
        self.log.append(("wait", seconds))
        return self.keys.pop(0) if self.keys else None

    async def record(self, path, seconds):
        self.log.append(("record", Path(path).name.split("-")[0], seconds))


class ResolveTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.assets = {}
        for name in ("a", "b", "c"):
            path = Path(self.dir.name) / f"{name}.wav"
            path.touch()
            self.assets[name] = path

    def tearDown(self):
        self.dir.cleanup()

    def test_resolves_sounds_to_paths(self):
        steps = [
            {"type": "play", "sound": snd("a")},
            {
                "type": "menu",
                "prompt": snd("b"),
                "options": [{"digit": "1", "sound": snd("c")}],
                "timeoutSeconds": 5,
            },
            {"type": "record", "maxSeconds": 10},
        ]
        result = resolve_phone_steps(steps, self.assets)
        self.assertEqual(result[0]["file"], str(self.assets["a"]))
        self.assertEqual(result[1]["options"]["1"], str(self.assets["c"]))
        self.assertIsNone(result[2]["prompt"])

    def test_rejects_bad_steps(self):
        bad = [
            [],
            [{"type": "play", "sound": snd("missing")}],
            [{"type": "wat"}],
            [{"type": "record", "maxSeconds": 0}],
            [{"type": "menu", "prompt": snd("a"), "timeoutSeconds": 5,
              "options": [{"digit": "1", "sound": snd("a")}, {"digit": "1", "sound": snd("b")}]}],
            [{"type": "play", "sound": snd("a"), "repeatKey": "12"}],
            [{"type": "menu", "prompt": snd("a"), "timeoutSeconds": 5, "repeatKey": "1",
              "options": [{"digit": "12", "sound": snd("a")}]}],
        ]
        for steps in bad:
            with self.assertRaises(ValueError):
                resolve_phone_steps(steps, self.assets)

    def test_scene_resolution_accepts_phone_call(self):
        scene = {"tracks": [{"actions": [{
            "id": "x", "type": "call", "sub_type": "phone", "file": "",
            "startTime": 0, "durationMS": 500,
            "steps": [{"type": "play", "sound": snd("a")}],
        }]}]}
        result = SceneRunner.resolve_scene_assets(scene, self.assets)
        self.assertEqual(result["durationMS"], 500)
        self.assertEqual(
            result["tracks"][0]["actions"][0]["steps"][0]["file"], str(self.assets["a"])
        )


class ScriptTests(unittest.TestCase):
    menu = {
        "type": "menu", "prompt": "/p/prompt.wav", "timeout": 4,
        "options": {"1": "/p/one.wav", "2": "/p/two.wav"}, "invalid": "/p/bad.wav",
    }

    def run_script(self, keys, steps):
        channel = FakeChannel(keys)
        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(run_phone_script(channel, steps, directory))
        return channel.log

    def test_menu_plays_chosen_option(self):
        log = self.run_script(["2"], [self.menu])
        self.assertEqual(log, [("stream", "prompt.wav"), ("wait", 4), ("stream", "two.wav")])

    def test_menu_retries_then_continues(self):
        log = self.run_script(["9", None, None], [self.menu, {"type": "play", "file": "/p/end.wav"}])
        self.assertEqual(log.count(("stream", "prompt.wav")), 3)
        self.assertEqual(log.count(("stream", "bad.wav")), 1)
        self.assertEqual(log[-1], ("stream", "end.wav"))

    def test_record_step(self):
        log = self.run_script([], [{"type": "record", "prompt": None, "max_seconds": 7}])
        self.assertEqual(log, [("record", "call", 7)])

    def test_recording_is_replaced_atomically_and_can_be_played(self):
        recording_id = "12345678-1234-1234-1234-123456789abc"
        ref = f"recording:{recording_id}"
        class RecordingChannel(FakeChannel):
            async def record(self, path, seconds):
                Path(f"{path}.wav").write_bytes(b"wave" * 20)
            async def stream(self, path, digits=""):
                self.log.append(Path(path).read_bytes())

        with tempfile.TemporaryDirectory() as directory:
            channel = RecordingChannel([])
            with self.assertRaisesRegex(RuntimeError, "No audience recording"):
                playback_path(ref, directory)
            steps = resolve_phone_steps([
                {"type": "record", "recordingId": recording_id, "maxSeconds": 7},
                {"type": "play", "sound": snd(ref)},
            ], {})
            asyncio.run(run_phone_script(channel, steps, directory))
            self.assertEqual(channel.log, [b"wave" * 20])
            self.assertEqual(Path(playback_path(ref, directory)).read_bytes(), b"wave" * 20)

            class FailedRecording(RecordingChannel):
                async def record(self, path, seconds):
                    Path(f"{path}.wav").write_bytes(b"short")
                    raise RuntimeError("record failed")
            with self.assertRaisesRegex(RuntimeError, "record failed"):
                asyncio.run(run_phone_script(FailedRecording([]), steps[:1], directory))
            self.assertEqual(Path(playback_path(ref, directory)).read_bytes(), b"wave" * 20)
            self.assertEqual(len(list(Path(directory).iterdir())), 1)

    def test_recording_step_captures_audio_on_hangup(self):
        recording_id = "12345678-1234-1234-1234-123456789abc"
        class HangupChannel(FakeChannel):
            async def record(self, path, seconds):
                Path(f"{path}.wav").write_bytes(b"wave" * 20)
                raise CallEnded
        with tempfile.TemporaryDirectory() as directory:
            steps = resolve_phone_steps([{"type": "record", "recordingId": recording_id, "maxSeconds": 7}], {})
            with self.assertRaises(CallEnded):
                asyncio.run(run_phone_script(HangupChannel([]), steps, directory))
            self.assertTrue(Path(playback_path(f"recording:{recording_id}", directory)).is_file())

    def test_recording_reference_rejects_traversal(self):
        with self.assertRaises(ValueError):
            resolve_phone_steps([{"type": "record", "recordingId": "../escape", "maxSeconds": 7}], {})
        with self.assertRaises(ValueError):
            playback_path("recording:../../escape")

    def test_hangup_stops_script(self):
        class Hangup(FakeChannel):
            async def stream(self, path, digits=""):
                raise CallEnded

        with self.assertRaises(CallEnded):
            asyncio.run(run_phone_script(Hangup([]), [{"type": "play", "file": "/p/a.wav"}]))

    def test_repeat_key_restarts_current_sound_and_menu_prompt(self):
        class RepeatChannel(FakeChannel):
            def __init__(self):
                super().__init__(["2"])
                self.interrupts = ["*", None, "*", None, "*", None]

            async def stream(self, path, digits=""):
                self.log.append(("stream", Path(path).name, digits))
                return self.interrupts.pop(0)

        channel = RepeatChannel()
        steps = [
            {"type": "play", "file": "/p/a.wav", "repeat_key": "*"},
            {**self.menu, "repeat_key": "*"},
        ]
        asyncio.run(run_phone_script(channel, steps))
        self.assertEqual([item[1] for item in channel.log if item[0] == "stream"],
                         ["a.wav", "a.wav", "prompt.wav", "prompt.wav", "two.wav", "two.wav"])


class TriggerCallTests(unittest.TestCase):
    def test_trigger_call_logic_is_resolved_and_run_on_dialled_call(self):
        from unittest import mock
        import cue_runner
        from cue_runner import CueRunner, handle_agi, validate_cues

        async def scenario():
            with tempfile.TemporaryDirectory() as directory:
                sound = Path(directory) / "a.wav"
                sound.touch()
                trigger = {"type": "outgoing_phone_call", "value": "123",
                           "steps": [{"type": "play", "sound": snd("a")}]}
                scene = {"durationMS": 0, "tracks": []}
                cues = validate_cues(
                    [{"id": "c", "label": "c", "type": "sequential", "trigger": trigger, "scene": scene}],
                    SceneRunner, {"a": sound},
                )
                self.assertEqual(cues[0]["trigger"]["steps"][0]["file"], str(sound))

                runner = CueRunner(mock.Mock())
                runner._armed = {0: cues[0]}
                runner.notify = mock.Mock()
                self.assertEqual(runner.phone_steps("123"), cues[0]["trigger"]["steps"])
                self.assertIsNone(runner.phone_steps("999"))

                ran = []

                async def fake_script(channel, steps):
                    ran.append(steps)

                reader = asyncio.StreamReader()
                reader.feed_data(b"agi_channel: PJSIP/1000-1\nagi_arg_1: outgoing_phone_call\nagi_arg_2: 123\n\n")
                writer = mock.Mock()
                writer.wait_closed = mock.AsyncMock()
                with mock.patch.object(cue_runner, "run_phone_script", fake_script):
                    await handle_agi(reader, writer, runner, "1000")
                self.assertEqual(ran, [cues[0]["trigger"]["steps"]])
                runner.notify.assert_called_once_with("outgoing_phone_call", "123")

        asyncio.run(scenario())


class MultiKeyTests(unittest.TestCase):
    def test_read_choice_collects_multiple_keys(self):
        from phone_call import read_choice

        class Chan:
            def __init__(self, keys):
                self.keys = list(keys)

            async def wait_digit(self, seconds):
                return self.keys.pop(0) if self.keys else None

        async def go():
            options = {"1": 0, "12": 0, "3": 0}
            self.assertEqual(await read_choice(Chan("2"), "1", options), "12")
            self.assertEqual(await read_choice(Chan(""), "1", options), "1")
            self.assertEqual(await read_choice(Chan(""), "3", options), "3")
            self.assertIsNone(await read_choice(Chan(""), "9", options))

        asyncio.run(go())


if __name__ == "__main__":
    unittest.main()
