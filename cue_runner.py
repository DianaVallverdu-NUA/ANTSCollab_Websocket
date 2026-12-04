"""Sequential cue playback and trigger handling."""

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
        if not isinstance(cue, dict) or not isinstance(cue.get("scene"), dict):
            raise ValueError("Each cue must have a scene.")
        trigger = cue.get("trigger")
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
            "trigger": trigger,
            "scene": scene_runner.resolve_scene_assets(cue["scene"], assets),
        })
    return result


class CueRunner:
    def __init__(self, scene_runner):
        self.scene_runner = scene_runner
        self._task = None
        self._armed = None
        self._button = None
        self._asset_dir = None

    def _arm(self, trigger):
        if trigger is None:
            return None
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self._armed = (trigger, future)
        if trigger["type"] == "button":
            from gpiozero import Button

            try:
                self._button = Button(int(trigger["value"]), bounce_time=0.05)
                self._button.when_pressed = lambda: loop.call_soon_threadsafe(
                    self._fire, future
                )
            except Exception:
                self._disarm()
                raise
        return future

    @staticmethod
    def _fire(future):
        if not future.done():
            future.set_result(None)

    def notify(self, kind, value):
        if self._armed is None:
            return
        trigger, future = self._armed
        if trigger["type"] == kind and trigger["value"] == value:
            self._fire(future)

    def _disarm(self):
        self._armed = None
        if self._button is not None:
            self._button.close()
            self._button = None

    async def start(self, cues, asset_dir, report):
        await self.stop()
        await self.scene_runner.stop()
        first_wait = self._arm(cues[0]["trigger"])
        self._asset_dir = asset_dir
        self._task = asyncio.create_task(self._run(cues, asset_dir, report, first_wait))

    async def _run(self, cues, asset_dir, report, first_wait):
        try:
            for index, cue in enumerate(cues):
                wait = first_wait if index == 0 else self._arm(cue["trigger"])
                if wait is not None:
                    await wait
                self._disarm()
                await self.scene_runner._run_scene(cue["scene"], None)
            await report("completed", None)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            LOGGER.exception("Cue playback failed.")
            await report("error", str(error))
        finally:
            self._disarm()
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
