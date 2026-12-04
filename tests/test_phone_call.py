import asyncio
import tempfile
import unittest
from pathlib import Path

from phone_call import AgiChannel, CallEnded, resolve_phone_steps, run_phone_script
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

    def test_hangup_stops_script(self):
        class Hangup(FakeChannel):
            async def stream(self, path, digits=""):
                raise CallEnded

        with self.assertRaises(CallEnded):
            asyncio.run(run_phone_script(Hangup([]), [{"type": "play", "file": "/p/a.wav"}]))


if __name__ == "__main__":
    unittest.main()
