"""Cue playback and trigger handling."""

import asyncio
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
        if not isinstance(cue, dict):
            raise ValueError("Invalid cue.")
        trigger = cue.get("trigger")
        cue_type = cue.get("type", "sequential")
        if cue_type not in ("sequential", "easter_egg", "background"):
            raise ValueError("Invalid cue type.")
        if cue_type != "background" and not isinstance(cue.get("scene"), dict):
            raise ValueError("Each scene cue must have a scene.")
        if cue_type == "easter_egg" and trigger is None:
            raise ValueError("Easter Egg cues require a trigger.")
        for trigger in (trigger, cue.get("endTrigger")):
            if trigger is None:
                continue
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
        background = {}
        for field in ("backgroundSound", "backgroundLight"):
            asset_id = cue.get(field)
            if asset_id is not None:
                if not isinstance(asset_id, str) or asset_id not in assets or not assets[asset_id].is_file():
                    raise ValueError("A background cue references a missing asset.")
                background[field] = str(assets[asset_id])
        result.append({
            "id": cue.get("id"),
            "label": cue.get("label"),
            "type": cue_type,
            "trigger": cue.get("trigger"),
            "endTrigger": cue.get("endTrigger"),
            "endCueId": cue.get("endCueId"),
            "scene": scene_runner.resolve_scene_assets(cue["scene"], assets) if cue_type != "background" else None,
            **background,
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
        self._ending_tasks = set()
        self._end_triggers = {}
        self._asset_dir = None

    def _sync_buttons(self):
        pins = {
            cue["trigger"]["value"] for cue in self._armed.values()
            if cue["trigger"]["type"] == "button"
        }
        pins.update(
            trigger["value"] for trigger in self._end_triggers.values()
            if trigger["type"] == "button"
        )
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

    def _release_live_call(self):
        controller = getattr(self.scene_runner, "fax_controller", None)
        if controller is not None:
            controller.release_live_call()

    def expects_live_call(self, kind, value):
        """True when a matching cue has an outgoing phone action to run on this call."""
        if kind != "outgoing_phone_call":
            return False
        return any(
            cue["trigger"]["type"] == kind
            and cue["trigger"]["value"] == value
            and cue.get("scene")
            and any(
                action.get("type") == "call"
                and action.get("sub_type") == "phone"
                and action.get("direction") == "outgoing"
                for track in cue["scene"]["tracks"]
                for action in track["actions"]
            )
            for cue in self._armed.values()
        )

    def notify(self, kind, value):
        for owner, trigger in list(self._end_triggers.items()):
            if trigger["type"] == kind and trigger["value"] == value:
                self._end_background_now(owner)
                self._queue.put_nowait(("ended", None, owner))
        for index, cue in list(self._armed.items()):
            trigger = cue["trigger"]
            if trigger["type"] == kind and trigger["value"] == value:
                self._queue.put_nowait(("cue", index, cue))
                if cue["type"] == "sequential" or self._test:
                    del self._armed[index]
        self._sync_buttons()

    def _disarm(self):
        self._armed.clear()
        self._end_triggers.clear()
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
            if cue["type"] in ("sequential", "background"):
                break
        self._sync_buttons()
        return index

    def _start_background(self):
        for action in self._background:
            if any(existing is action for existing in self._background_tasks.values()):
                continue
            task = asyncio.create_task(self.scene_runner.run_action(action, True, True))
            self._background_tasks[task] = action
            task.add_done_callback(self._background_finished)

    def _background_finished(self, task):
        self._background_tasks.pop(task, None)
        self._ending_tasks.discard(task)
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
        self._end_triggers = {}
        try:
            next_index = self._advance(cues, 0)
        except Exception:
            self._disarm()
            raise
        self._asset_dir = asset_dir
        self._task = asyncio.create_task(self._run(cues, asset_dir, report, next_index))

    async def _run(self, cues, asset_dir, report, next_index):
        try:
            while True:
                if (next_index == len(cues) and not self._armed
                        and self._queue.empty() and not self._background_tasks):
                    await report("completed", None)
                    break
                kind, _, cue = await self._queue.get()
                if kind == "error":
                    raise RuntimeError(f"Background playback failed: {cue}")
                if kind == "ended":
                    continue
                for owner in {action["owner"] for action in self._background if action.get("endCueId") == cue["id"]}:
                    await self._end_background(owner)
                if cue["type"] == "background":
                    for field, action_type in (("backgroundSound", "audio"), ("backgroundLight", "led_strip")):
                        if field not in cue:
                            continue
                        await self._stop_background({action_type})
                        self._background = [action for action in self._background if action["type"] != action_type]
                        self._background.append({
                            "id": cue["id"], "owner": cue["id"], "endCueId": cue.get("endCueId"),
                            "type": action_type, "kind": "state", "file": cue[field],
                            "startTime": 0, "durationMS": 1000,
                        })
                    active_owners = {action["owner"] for action in self._background}
                    self._end_triggers = {
                        owner: trigger for owner, trigger in self._end_triggers.items()
                        if owner in active_owners
                    }
                    if cue.get("endTrigger") and any(action["owner"] == cue["id"] for action in self._background):
                        self._end_triggers[cue["id"]] = cue["endTrigger"]
                    self._sync_buttons()
                    self._start_background()
                    next_index = self._advance(cues, next_index)
                else:
                    async def before_action(action):
                        if action["type"] in ("led_strip", "led_strip_sequence"):
                            await self._stop_background({"led_strip"})
                    async def after_action(action):
                        if action["type"] in ("led_strip", "led_strip_sequence") and not self.scene_runner.light_active:
                            self._start_background()
                    try:
                        await self.scene_runner.run_scene(cue["scene"], None, before_action, after_action)
                    finally:
                        self._release_live_call()
                    self._start_background()
                    if cue["type"] == "sequential":
                        next_index = self._advance(cues, next_index)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            LOGGER.exception("Cue playback failed.")
            await report("error", str(error))
        finally:
            self._disarm()
            await self._stop_background()
            if self._ending_tasks:
                await asyncio.gather(*tuple(self._ending_tasks), return_exceptions=True)
            shutil.rmtree(asset_dir, ignore_errors=True)

    async def _end_background(self, owner):
        tasks = self._end_background_now(owner)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _end_background_now(self, owner):
        tasks = [task for task, action in self._background_tasks.items() if action["owner"] == owner]
        for task in tasks:
            self._background_tasks.pop(task, None)
            self._ending_tasks.add(task)
            task.cancel()
        self._background = [action for action in self._background if action["owner"] != owner]
        self._end_triggers.pop(owner, None)
        self._sync_buttons()
        return tasks

    async def stop(self):
        task = self._task
        self._task = None
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._disarm()
        self._release_live_call()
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
        if fields.get("agi_network_script") == "phone":
            if not channel.startswith(f"PJSIP/{endpoint}-"):
                raise ValueError("Call did not originate from the phone endpoint.")
            await cue_runner.scene_runner.fax_controller.handle_phone_agi(reader, writer)
            return
        kind = fields.get("agi_arg_1")
        number = fields.get("agi_arg_2", "")
        if not channel.startswith(f"PJSIP/{endpoint}-"):
            raise ValueError("Call did not originate from the fax endpoint.")
        if kind not in ("outgoing_fax", "outgoing_phone_call") or not re.fullmatch(r"[0-9]+", number):
            raise ValueError("Invalid AGI trigger.")
        controller = cue_runner.scene_runner.fax_controller
        call = (
            controller.hold_live_call(reader, writer)
            if cue_runner.expects_live_call(kind, number)
            else None
        )
        cue_runner.notify(kind, number)
        if call is not None:
            # the scene's outgoing phone actions use this call until it ends
            await asyncio.wait_for(call["released"], timeout=3600)
    except (ValueError, UnicodeDecodeError, asyncio.TimeoutError):
        LOGGER.exception("Invalid cue AGI event.")
    finally:
        writer.close()
        await writer.wait_closed()
