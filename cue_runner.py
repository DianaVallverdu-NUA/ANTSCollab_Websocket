"""Cue playback and trigger handling."""

import asyncio
import copy
import importlib.util
import logging
import os
import re
import shutil

LOGGER = logging.getLogger(__name__)


def validate_cues(cues, scene_runner, assets):
    if not isinstance(cues, list) or not cues:
        raise ValueError("At least one cue is required.")
    result = []
    led_pins = {
        int(os.environ.get("GPIO_RED_PIN", "17")),
        int(os.environ.get("GPIO_GREEN_PIN", "27")),
        int(os.environ.get("GPIO_BLUE_PIN", "22")),
    }
    for cue in cues:
        if not isinstance(cue, dict) or not isinstance(cue.get("scene"), dict):
            raise ValueError("Each cue must have a scene.")
        trigger = cue.get("trigger")
        cue_type = cue.get("type", "sequential")
        if cue_type not in ("sequential", "easter_egg"):
            raise ValueError("Invalid cue type.")
        if cue_type == "easter_egg" and trigger is None:
            raise ValueError("Easter Egg cues require a trigger.")
        if trigger is not None:
            if not isinstance(trigger, dict):
                raise ValueError("Invalid cue trigger.")
            kind, value = trigger.get("type"), trigger.get("value")
            if not isinstance(value, str):
                raise ValueError("Invalid cue trigger value.")
            if kind == "button":
                if not value.isascii() or not value.isdigit() or not 2 <= int(value) <= 27:
                    raise ValueError("Button GPIO must be between 2 and 27.")
                if int(value) in led_pins:
                    raise ValueError(f"GPIO {value} is reserved for the RGB light.")
                if importlib.util.find_spec("gpiozero") is None:
                    raise ValueError("gpiozero is required for button triggers.")
            elif kind in ("outgoing_fax", "outgoing_phone_call"):
                if not re.fullmatch(r"[0-9]+", value):
                    raise ValueError("Phone and fax trigger numbers must contain digits only.")
            else:
                raise ValueError("Unsupported cue trigger.")
        result.append({
            "id": cue.get("id"),
            "label": cue.get("label"),
            "type": cue_type,
            "trigger": trigger,
            "scene": scene_runner.resolve_scene_assets(cue["scene"], assets),
        })
    return result


class CueRunner:
    def __init__(self, scene_runner):
        self.scene_runner = scene_runner
        self._task = None
        self._armed = {}
        self._buttons = {}
        self._queue = None
        self._test = False
        self._background = []
        self._background_tasks = {}
        self._asset_dir = None

    def _sync_buttons(self):
        pins = {
            cue["trigger"]["value"] for cue in self._armed.values()
            if cue["trigger"]["type"] == "button"
        }
        for pin in set(self._buttons) - pins:
            self._buttons.pop(pin).close()
        if pins - self._buttons.keys():
            from gpiozero import Button

            loop = asyncio.get_running_loop()
            for pin in pins - self._buttons.keys():
                button = Button(int(pin), bounce_time=0.05)
                self._buttons[pin] = button
                button.when_pressed = lambda pin=pin: loop.call_soon_threadsafe(
                    self.notify, "button", pin
                )

    def notify(self, kind, value):
        for index, cue in list(self._armed.items()):
            trigger = cue["trigger"]
            if trigger["type"] == kind and trigger["value"] == value:
                self._queue.put_nowait(("cue", index, cue))
                if cue["type"] == "sequential" or self._test:
                    del self._armed[index]
        self._sync_buttons()

    def _disarm(self):
        self._armed.clear()
        for button in self._buttons.values():
            button.close()
        self._buttons.clear()

    def _advance(self, cues, index):
        while index < len(cues):
            cue = cues[index]
            if cue["trigger"] is None:
                self._queue.put_nowait(("cue", index, cue))
            else:
                self._armed[index] = cue
            index += 1
            if cue["type"] == "sequential":
                break
        self._sync_buttons()
        return index

    @staticmethod
    def _foreground_scene(scene):
        runnable = copy.deepcopy(scene)
        end = 0
        for track in runnable["tracks"]:
            for action in track["actions"]:
                if action.get("kind") == "state":
                    continue
                duration = action["durationMS"]
                if action["type"] == "call" and duration < 1000:
                    duration = 60_000
                if action["type"] == "led_strip_sequence":
                    duration = max(duration, sum(frame["duration"] for frame in action["frames"]))
                end = max(end, action["startTime"] + duration)
        runnable["durationMS"] = end
        for track in runnable["tracks"]:
            track["actions"] = [
                action for action in track["actions"]
                if action.get("kind") != "state" or action["startTime"] <= end
            ]
            for action in track["actions"]:
                if action.get("kind") == "state":
                    action["durationMS"] = min(action["durationMS"], max(0, end - action["startTime"]))
        return runnable

    @staticmethod
    def _last_background(scene, end):
        audio = []
        lights = []
        for track in scene["tracks"]:
            for action in track["actions"]:
                if (action.get("kind") != "state" or action["durationMS"] <= 0
                        or action["startTime"] > end
                        or action["startTime"] + action["durationMS"] < end):
                    continue
                if action["type"] == "audio":
                    audio.append(action)
                elif action["type"] == "led_strip":
                    lights.append(action)
        return audio + ([max(lights, key=lambda a: a["startTime"])] if lights else [])

    def _start_background(self):
        for action in self._background:
            if any(existing is action for existing in self._background_tasks.values()):
                continue
            task = asyncio.create_task(self.scene_runner.run_action(action, True, True))
            self._background_tasks[task] = action
            task.add_done_callback(self._background_finished)

    def _background_finished(self, task):
        self._background_tasks.pop(task, None)
        if not task.cancelled() and task.exception() is not None:
            self._queue.put_nowait(("error", None, task.exception()))

    async def _stop_background(self, kinds=None):
        tasks = tuple(
            task for task, action in self._background_tasks.items()
            if kinds is None or action["type"] in kinds
        )
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def start(self, cues, asset_dir, report, test=False):
        await self.stop()
        await self.scene_runner.stop()
        self._queue = asyncio.Queue()
        self._test = test
        self._background = []
        try:
            next_index = self._advance(cues, 0)
        except Exception:
            self._disarm()
            raise
        self._asset_dir = asset_dir
        self._task = asyncio.create_task(self._run(cues, asset_dir, report, next_index))

    async def _run(self, cues, asset_dir, report, next_index):
        try:
            completed = False
            while True:
                if next_index == len(cues) and not self._armed and self._queue.empty():
                    if not completed:
                        await report("completed", None)
                        completed = True
                    if not self._background_tasks:
                        break
                kind, _, cue = await self._queue.get()
                if kind == "error":
                    raise RuntimeError(f"Background playback failed: {cue}")
                if cue["type"] == "easter_egg":
                    await self._stop_background()
                    await self.scene_runner.run_scene(cue["scene"], None)
                elif self._test:
                    await self._stop_background()
                    await self.scene_runner.run_scene(cue["scene"], None)
                    next_index = self._advance(cues, next_index)
                else:
                    scene = self._foreground_scene(cue["scene"])
                    actions = [action for track in scene["tracks"] for action in track["actions"]]
                    async def before_action(action):
                        if action["type"] == "audio" and action.get("kind") == "state":
                            await self._stop_background({"audio"})
                        elif action["type"] in ("led_strip", "led_strip_sequence"):
                            await self._stop_background({"led_strip"})

                    await self.scene_runner.run_scene(scene, None, before_action)
                    new_background = self._last_background(cue["scene"], scene["durationMS"])
                    replaced = {
                        action["type"] for action in actions
                        if action.get("kind") == "state"
                        and action["type"] in ("audio", "led_strip")
                    }
                    self._background = [
                        action for action in self._background if action["type"] not in replaced
                    ] + new_background
                    next_index = self._advance(cues, next_index)
                self._start_background()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            LOGGER.exception("Cue playback failed.")
            await report("error", str(error))
        finally:
            self._disarm()
            await self._stop_background()
            shutil.rmtree(asset_dir, ignore_errors=True)

    async def stop(self):
        task = self._task
        self._task = None
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._disarm()
        if self._asset_dir is not None:
            shutil.rmtree(self._asset_dir, ignore_errors=True)
            self._asset_dir = None


async def handle_agi(reader, writer, cue_runner, endpoint):
    try:
        fields = {}
        while True:
            line = await asyncio.wait_for(reader.readline(), timeout=5)
            if not line:
                raise ValueError("Incomplete AGI request.")
            if line in (b"\n", b"\r\n"):
                break
            key, separator, value = line.decode("utf-8").strip().partition(":")
            if not separator or len(fields) >= 100:
                raise ValueError("Invalid AGI request.")
            fields[key] = value.strip()
        channel = fields.get("agi_channel", "")
        kind = fields.get("agi_arg_1")
        number = fields.get("agi_arg_2", "")
        if not channel.startswith(f"PJSIP/{endpoint}-"):
            raise ValueError("Call did not originate from the fax endpoint.")
        if kind not in ("outgoing_fax", "outgoing_phone_call") or not re.fullmatch(r"[0-9]+", number):
            raise ValueError("Invalid AGI trigger.")
        cue_runner.notify(kind, number)
    except (ValueError, UnicodeDecodeError, asyncio.TimeoutError):
        LOGGER.exception("Invalid cue AGI event.")
    finally:
        writer.close()
        await writer.wait_closed()
