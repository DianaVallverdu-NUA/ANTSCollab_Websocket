"""Cue playback and trigger handling."""

import asyncio
import importlib.util
import logging
import math
import os
import re
import shutil

from phone_call import AgiChannel, CallEnded, RECORDING_REFERENCE, resolve_phone_steps, run_phone_script

LOGGER = logging.getLogger(__name__)


def validate_cues(cues, scene_runner, assets):
    if not isinstance(cues, list) or not cues:
        raise ValueError("At least one cue is required.")
    result = []
    scope_stack = []
    cue_ids = set()
    conditional_branches = {}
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
        if cue_type not in ("sequential", "easter_egg", "background", "background_sound", "background_light", "background_end", "outgoing_phone_call", "outgoing_fax", "conditional"):
            raise ValueError("Invalid cue type.")
        is_background = cue_type in ("background", "background_sound", "background_light", "background_end")
        call_cue = cue_type in ("outgoing_phone_call", "outgoing_fax")
        if not is_background and not call_cue and cue_type != "conditional" and not isinstance(cue.get("scene"), dict):
            raise ValueError("Each scene cue must have a scene.")
        conditions = cue.get("conditions", [])
        if not isinstance(conditions, list) or any(
            not isinstance(condition, dict)
            or not isinstance(condition.get("cueId"), str)
            or not isinstance(condition.get("number"), str)
            or condition.get("cueId") not in conditional_branches
            or condition.get("number") not in conditional_branches[condition["cueId"]]
            for condition in conditions
        ):
            raise ValueError("Invalid conditional branch membership.")
        if cue_type == "background_end" and not isinstance(cue.get("backgroundOwner"), str):
            raise ValueError("Invalid background end marker.")
        cue_id = cue.get("id")
        if cue_id is not None:
            if not isinstance(cue_id, str) or not cue_id or cue_id in cue_ids:
                raise ValueError("Cue IDs must be unique non-empty strings.")
            cue_ids.add(cue_id)
        if cue_type in ("background_sound", "background_light"):
            if not cue_id:
                raise ValueError("Scoped backgrounds require an ID.")
            scope_stack.append((cue_id, len(result), conditions))
        elif cue_type == "background_end":
            if not scope_stack or scope_stack[-1][0] != cue["backgroundOwner"]:
                raise ValueError("Unbalanced background cue scope.")
            _, start, opening_conditions = scope_stack.pop()
            if opening_conditions != conditions:
                raise ValueError("Background scope crosses conditional branches.")
            if len(result) == start + 1:
                raise ValueError("A background cue must have a sub-cue.")
        if call_cue:
            number = cue.get("number")
            numbers = cue.get("numbers")
            if numbers is None:
                numbers = [{"number": number}]
            if not isinstance(numbers, list) or not numbers:
                raise ValueError("At least one phone number is required.")
            if any(not isinstance(item, dict) or not isinstance(item.get("number"), str)
                   or not re.fullmatch(r"[0-9]+", item["number"]) for item in numbers):
                raise ValueError("Phone and fax cue numbers must contain digits only.")
            if len({item["number"] for item in numbers}) != len(numbers):
                raise ValueError("Phone and fax cue numbers must be unique.")
            trigger = {"type": cue_type, "value": numbers[0]["number"]}
            if cue_type == "outgoing_phone_call":
                trigger["steps"] = resolve_phone_steps(cue.get("steps"), assets)
                trigger["numbers"] = {
                    item["number"]: resolve_phone_steps(
                        [{"type": "play", "sound": item["sound"]}], assets
                    ) if item.get("sound") else []
                    for item in numbers
                }
            else:
                trigger["numbers"] = {item["number"]: [] for item in numbers}
        if cue_type == "conditional":
            source = cue.get("sourceCueId")
            branches = cue.get("branchNumbers")
            if not cue_id or not isinstance(source, str) or not source:
                raise ValueError("Conditional cues require an ID and source cue.")
            if (not isinstance(branches, list) or not branches
                    or any(not isinstance(number, str) or not re.fullmatch(r"[0-9]+", number) for number in branches)
                    or len(set(branches)) != len(branches)):
                raise ValueError("Conditional cue branches must have unique dialled numbers.")
            test_number = cue.get("testNumber")
            if test_number is not None and (not isinstance(test_number, str) or not re.fullmatch(r"[0-9]+", test_number)):
                raise ValueError("Invalid conditional test number.")
            conditional_branches[cue_id] = set(branches)
        if cue_type == "easter_egg" and trigger is None:
            raise ValueError("Easter Egg cues require a trigger.")
        resolved_triggers = {}
        for field, trigger in (("trigger", trigger), ("endTrigger", cue.get("endTrigger"))):
            if trigger is None:
                continue
            if not isinstance(trigger, dict):
                raise ValueError("Invalid cue trigger.")
            resolved_triggers[field] = trigger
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
                if kind == "outgoing_phone_call" and trigger.get("steps") and not call_cue:
                    resolved_triggers[field] = {
                        **trigger,
                        "steps": resolve_phone_steps(trigger["steps"], assets),
                    }
            else:
                raise ValueError("Unsupported cue trigger.")
        background = {}
        for field in ("backgroundSound", "backgroundLight"):
            asset_id = cue.get(field)
            if asset_id is not None:
                if field == "backgroundSound" and isinstance(asset_id, str) and RECORDING_REFERENCE.fullmatch(asset_id):
                    background[field] = asset_id
                    continue
                if not isinstance(asset_id, str) or asset_id not in assets or not assets[asset_id].is_file():
                    raise ValueError("A background cue references a missing asset.")
                background[field] = str(assets[asset_id])
        if cue_type == "background_sound" and "backgroundSound" not in background:
            raise ValueError("Background sound is required.")
        if cue_type == "background_light" and "backgroundLight" not in background:
            raise ValueError("Background light is required.")
        speaker_sound = cue.get("speakerSound")
        if speaker_sound is not None:
            if (cue_type != "outgoing_fax" or not isinstance(speaker_sound, dict)
                    or not isinstance(speaker_sound.get("file"), str)
                    or (not RECORDING_REFERENCE.fullmatch(speaker_sound["file"]) and
                        (speaker_sound["file"] not in assets or not assets[speaker_sound["file"]].is_file()))
                    or isinstance(speaker_sound.get("durationMS"), bool)
                    or not isinstance(speaker_sound.get("durationMS"), (int, float))
                    or not math.isfinite(speaker_sound["durationMS"])
                    or speaker_sound["durationMS"] <= 0):
                raise ValueError("Invalid fax speaker sound.")
            speaker_sound = {
                "file": speaker_sound["file"] if RECORDING_REFERENCE.fullmatch(speaker_sound["file"]) else str(assets[speaker_sound["file"]]),
                "durationMS": speaker_sound["durationMS"],
            }
        result.append({
            "id": cue.get("id"),
            "label": cue.get("label"),
            "type": cue_type,
            "trigger": resolved_triggers.get("trigger"),
            "endTrigger": resolved_triggers.get("endTrigger"),
            "endCueId": cue.get("endCueId"),
            "backgroundOwner": cue.get("backgroundOwner"),
            "conditions": conditions,
            "sourceCueId": cue.get("sourceCueId"),
            "branchNumbers": cue.get("branchNumbers"),
            "testNumber": cue.get("testNumber"),
            "speakerSound": speaker_sound,
            "scene": scene_runner.resolve_scene_assets(cue["scene"], assets) if not is_background and not call_cue and cue_type != "conditional" else None,
            **background,
        })
    if scope_stack:
        raise ValueError("Unclosed background cue scope.")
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
        self._active_calls = {}
        self._dialled_numbers = {}
        self._selected_branches = {}
        self._speaker_tasks = {}

    def start_fax_speaker(self, number):
        cue = next((item for item in self._armed.values()
                    if item["type"] == "outgoing_fax" and (
                        item["trigger"]["value"] == number
                        or number in item["trigger"].get("numbers", {})
                    )), None)
        if not cue:
            return
        sound = cue.get("speakerSound")
        if not sound or cue["id"] in self._speaker_tasks:
            return
        action = {"id": cue["id"], "type": "audio", **sound}
        task = asyncio.create_task(self.scene_runner.run_action(action, True))
        self._speaker_tasks[cue["id"]] = task

        def finished(done):
            self._speaker_tasks.pop(cue["id"], None)
            if not done.cancelled():
                error = done.exception()
                self._queue.put_nowait(("error", None, error) if error else ("ended", None, cue["id"]))

        task.add_done_callback(finished)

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

    def phone_steps(self, number):
        """Call logic for a number the audience dialled, if any armed trigger has it."""
        triggers = [cue["trigger"] for cue in self._armed.values()]
        triggers += list(self._end_triggers.values())
        for trigger in triggers:
            if (
                trigger["type"] == "outgoing_phone_call"
                and trigger["value"] == number
                and trigger.get("steps")
            ):
                return trigger["steps"]
        return None

    def notify(self, kind, value):
        for owner, trigger in list(self._end_triggers.items()):
            if trigger["type"] == kind and (
                trigger["value"] == value or value in trigger.get("numbers", {})
            ):
                self._end_background_now(owner)
                self._queue.put_nowait(("ended", None, owner))
        for index, cue in list(self._armed.items()):
            trigger = cue["trigger"]
            if trigger["type"] == kind and (
                trigger["value"] == value or value in trigger.get("numbers", {})
            ):
                if cue["type"] in ("outgoing_phone_call", "outgoing_fax"):
                    self._dialled_numbers[cue["id"]] = value
                self._queue.put_nowait(("cue", index, cue))
                if cue["type"] in ("sequential", "outgoing_phone_call", "outgoing_fax") or self._test:
                    del self._armed[index]
        self._sync_buttons()

    def _disarm(self):
        self._armed.clear()
        self._active_calls.clear()
        self._end_triggers.clear()
        for button in self._buttons.values():
            button.close()
        self._buttons.clear()

    def _advance(self, cues, index):
        while index < len(cues):
            cue = cues[index]
            if any(self._selected_branches.get(condition["cueId"]) != condition["number"]
                   for condition in cue.get("conditions", [])):
                index += 1
                continue
            if cue["trigger"] is None:
                self._queue.put_nowait(("cue", index, cue))
            else:
                self._armed[index] = cue
            index += 1
            if cue["type"] in ("sequential", "background", "background_sound", "background_light", "background_end", "outgoing_phone_call", "outgoing_fax", "conditional"):
                break
        self._sync_buttons()
        return index

    def _start_background(self):
        active = {}
        for action in self._background:
            active[action["type"]] = action
        for action in active.values():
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
        self._dialled_numbers = {}
        self._selected_branches = {}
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
                        and self._queue.empty() and not self._background_tasks
                        and not self._speaker_tasks):
                    await report("completed", None)
                    break
                kind, _, cue = await self._queue.get()
                if kind == "error":
                    raise RuntimeError(f"Background playback failed: {cue}")
                if kind == "ended":
                    continue
                for owner in {action["owner"] for action in self._background if action.get("endCueId") == cue["id"]}:
                    await self._end_background(owner)
                if cue["type"] == "conditional":
                    number = cue.get("testNumber") if self._test and cue.get("testNumber") else self._dialled_numbers.get(cue["sourceCueId"])
                    if number is None:
                        raise RuntimeError(f'No dialled number was recorded for conditional cue "{cue["label"]}".')
                    if number not in cue["branchNumbers"]:
                        raise RuntimeError(f'No branch for dialled number {number} in conditional cue "{cue["label"]}".')
                    self._selected_branches[cue["id"]] = number
                    next_index = self._advance(cues, next_index)
                elif cue["type"] in ("background", "background_sound", "background_light"):
                    for field, action_type in (("backgroundSound", "audio"), ("backgroundLight", "led_strip")):
                        if field not in cue:
                            continue
                        await self._stop_background({action_type})
                        if cue["type"] == "background":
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
                elif cue["type"] == "background_end":
                    await self._end_background(cue["backgroundOwner"])
                    self._start_background()
                    next_index = self._advance(cues, next_index)
                elif cue["type"] in ("outgoing_phone_call", "outgoing_fax"):
                    next_index = self._advance(cues, next_index)
                else:
                    async def before_action(action):
                        if action["type"] in ("led_strip", "led_strip_sequence"):
                            previous_color = self.scene_runner.light_color
                            if previous_color is not None:
                                action["_previous_light_color"] = previous_color
                            await self._stop_background({"led_strip"})
                    async def after_action(action):
                        if action["type"] in ("led_strip", "led_strip_sequence") and not self.scene_runner.light_active:
                            self._start_background()
                    await self.scene_runner.run_scene(cue["scene"], None, before_action, after_action)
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
            speaker_tasks = tuple(self._speaker_tasks.values())
            for task in speaker_tasks:
                task.cancel()
            if speaker_tasks:
                await asyncio.gather(*speaker_tasks, return_exceptions=True)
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
        if self._asset_dir is not None:
            shutil.rmtree(self._asset_dir, ignore_errors=True)
            self._asset_dir = None


async def handle_agi(reader, writer, cue_runner, endpoint, fax_scan=None):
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
        if kind == "scan_finished":
            if fax_scan is None:
                raise ValueError("Fax scanning is unavailable.")
            await fax_scan.finish(fields.get("agi_arg_2", ""), fields.get("agi_arg_3", ""))
            return
        if kind not in ("outgoing_fax", "outgoing_fax_start", "outgoing_phone_call") or not re.fullmatch(r"[0-9]+", number):
            raise ValueError("Invalid AGI trigger.")
        if kind == "outgoing_fax_start":
            token = fax_scan.claim(number) if fax_scan else None
            if token:
                writer.write(f"SET VARIABLE ANTS_SCAN_ID {token}\n".encode())
                await writer.drain()
                response = await asyncio.wait_for(reader.readline(), timeout=5)
                if not response.startswith(b"200 result=1"):
                    fax_scan.pending["claimed"] = False
                    fax_scan.cancel(token)
                    raise ValueError("Could not arm fax reception on the channel.")
                return
            cue_runner.start_fax_speaker(number)
            return
        matched = next((cue for cue in cue_runner._armed.values()
                        if cue["type"] == kind and (
                            cue["trigger"]["value"] == number
                            or number in cue["trigger"].get("numbers", {})
                        )), None)
        if matched and matched["id"] in cue_runner._active_calls:
            return
        if matched:
            cue_runner._active_calls[matched["id"]] = matched
        steps = (matched["trigger"].get("numbers", {}).get(number, [])
                 + matched["trigger"].get("steps", [])) if matched else (
            cue_runner.phone_steps(number) if kind == "outgoing_phone_call" else None
        )
        if not matched:
            cue_runner.notify(kind, number)
        try:
            if steps:
                await run_phone_script(AgiChannel(reader, writer), steps)
        except CallEnded:
            LOGGER.info("The caller hung up.")
        except Exception as error:
            LOGGER.exception("Phone call playback failed.")
            if matched and any(cue is matched for cue in cue_runner._armed.values()):
                cue_runner._queue.put_nowait(("error", None, error))
            return
        finally:
            if matched and cue_runner._active_calls.get(matched["id"]) is matched:
                del cue_runner._active_calls[matched["id"]]
        if matched and any(cue is matched for cue in cue_runner._armed.values()):
            cue_runner.notify(kind, number)
    except (ValueError, UnicodeDecodeError, asyncio.TimeoutError):
        LOGGER.exception("Invalid cue AGI event.")
    finally:
        writer.close()
        await writer.wait_closed()
