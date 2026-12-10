"""Execute GUI scenes on the Raspberry Pi."""

import asyncio
import json
import logging
import math
import os
import shutil
import subprocess
import time
from pathlib import Path

from phone_call import AgiChannel, CallEnded, RECORDING_REFERENCE, playback_path, resolve_phone_steps, run_phone_script


LOGGER = logging.getLogger(__name__)


class FaxController:
    def __init__(self):
        self.endpoint_id = os.environ.get("ASTERISK_FAX_ENDPOINT_ID", "1000")
        self.channel = os.environ.get(
            "ASTERISK_FAX_CHANNEL", f"PJSIP/{self.endpoint_id}"
        )
        self._call_lock = asyncio.Lock()
        self._pending_phone = None

    async def place_phone_call(self, steps):
        """Ring the handset; when picked up, run the steps through AGI."""
        async with self._call_lock:
            if await self._endpoint_busy():
                raise RuntimeError("The phone endpoint is already in use.")
            started = asyncio.get_running_loop().create_future()
            finished = asyncio.get_running_loop().create_future()
            self._pending_phone = (steps, started, finished)
            command = (
                f"channel originate {self.channel} extension call@ants-phone"
            )
            process = await self._start_asterisk_command(command)
            command_result = asyncio.create_task(process.communicate())
            try:
                await self._wait_for_endpoint_state(True, process, command_result, 30)
                # Ringing counts as busy; wait for the audience to answer.
                await asyncio.wait_for(started, timeout=60)
                await finished
            except asyncio.TimeoutError:
                LOGGER.warning("The phone call was not answered.")
            finally:
                self._pending_phone = None
                await self._finish_command(process, command_result)

    async def handle_phone_agi(self, reader, writer):
        pending = self._pending_phone
        if pending is None:
            raise ValueError("No phone call is waiting to run.")
        steps, started, finished = pending
        self._pending_phone = None
        started.set_result(True)
        try:
            await run_phone_script(AgiChannel(reader, writer), steps)
        except CallEnded:
            LOGGER.info("The caller hung up.")
        except BaseException as error:
            if not finished.done() and not isinstance(error, asyncio.CancelledError):
                finished.set_exception(error)
            raise
        finally:
            if not finished.done():
                finished.set_result(True)

    async def recalculate(self, fax_path, on_call_sent):
        async with self._call_lock:
            if await self._endpoint_busy():
                raise RuntimeError("The fax endpoint is already in use.")

            command = (
                f"channel originate {self.channel} application "
                f"SendFax {fax_path}"
            )
            process = await self._start_asterisk_command(command)
            command_result = asyncio.create_task(process.communicate())
            try:
                await self._wait_for_endpoint_state(True, process, command_result, 30)
                started_at = time.monotonic()
                await on_call_sent()
                await self._wait_for_endpoint_state(False, process, command_result, 300)
                return max(1, round((time.monotonic() - started_at) * 1000))
            finally:
                await self._finish_command(process, command_result)

    async def send_fax(self, fax_path):
        async with self._call_lock:
            if await self._endpoint_busy():
                raise RuntimeError("The fax endpoint is already in use.")
            command = (
                f"channel originate {self.channel} application "
                f"SendFax {fax_path}"
            )
            process = await self._start_asterisk_command(command)
            command_result = asyncio.create_task(process.communicate())
            try:
                await self._wait_for_endpoint_state(
                    True, process, command_result, 30
                )
                await self._wait_for_endpoint_state(
                    False, process, command_result, 300
                )
            finally:
                await self._finish_command(process, command_result)

    async def _start_asterisk_command(self, command):
        try:
            return await asyncio.create_subprocess_exec(
                "asterisk",
                "-rx",
                command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except FileNotFoundError as error:
            raise RuntimeError("The Asterisk CLI is not installed or available.") from error

    async def _endpoint_busy(self):
        process = await self._start_asterisk_command("pjsip list endpoints")
        output, _ = await process.communicate()
        if process.returncode:
            raise RuntimeError(
                f"Could not read Asterisk endpoint status: "
                f"{output.decode(errors='replace').strip()}"
            )

        marker = f"{self.endpoint_id}/{self.endpoint_id}"
        for line in output.decode(errors="replace").splitlines():
            if marker not in line:
                continue
            lowered = line.lower()
            if "not in use" in lowered or "unavailable" in lowered:
                return False
            return "in use" in lowered or "ringing" in lowered or "busy" in lowered
        raise RuntimeError(
            f"Asterisk endpoint {self.endpoint_id} was not found."
        )

    async def _wait_for_endpoint_state(
        self, busy, command_process, command_result, timeout_seconds
    ):
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while asyncio.get_running_loop().time() < deadline:
            if command_result.done():
                output, _ = command_result.result()
                self._raise_for_command_error(command_process, output)

            if await self._endpoint_busy() is busy:
                return
            await asyncio.sleep(0.5)
        raise asyncio.TimeoutError

    @staticmethod
    def _raise_for_command_error(process, output):
        response = output.decode(errors="replace").strip()
        lowered = response.lower()
        if process.returncode or any(
            marker in lowered for marker in ("no such command", "no such application", "unable to")
        ):
            raise RuntimeError(f"Asterisk could not complete the fax call: {response}")

    @staticmethod
    async def _finish_command(process, command_result):
        if process.returncode is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
        if not command_result.done():
            try:
                await asyncio.wait_for(asyncio.shield(command_result), timeout=2)
            except asyncio.TimeoutError:
                process.kill()
                await asyncio.wait_for(command_result, timeout=1)


class SceneRunner:
    def __init__(self, fax_controller):
        self.fax_controller = fax_controller
        self._scene_task = None
        self._led_task = None
        self._led = None

    @property
    def light_active(self):
        return self._led_task is not None

    @property
    def light_color(self):
        return tuple(self._led.color) if self._led is not None and self.light_active else None

    @staticmethod
    def resolve_scene_assets(scene, assets):
        runnable_scene = json.loads(json.dumps(scene))
        tracks = runnable_scene.get("tracks")
        if not isinstance(tracks, list):
            raise ValueError("Scene tracks must be a list.")

        scene_duration = runnable_scene.get("durationMS", 0)
        if (
            isinstance(scene_duration, bool)
            or not isinstance(scene_duration, (int, float))
            or not math.isfinite(scene_duration)
            or scene_duration < 0
        ):
            raise ValueError("Scene duration must be non-negative.")
        computed_duration = scene_duration

        for track in tracks:
            if not isinstance(track, dict) or not isinstance(
                track.get("actions"), list
            ):
                raise ValueError("Each scene track must contain an action list.")
            for action in track["actions"]:
                if not isinstance(action, dict):
                    raise ValueError("Invalid scene action.")
                action_type = action.get("type")
                if action_type not in {
                    "audio",
                    "call",
                    "led_strip",
                    "led_strip_sequence",
                    "blank",
                }:
                    raise ValueError(f"Unsupported scene action: {action_type}.")
                if action_type == "call" and action.get("sub_type") not in ("fax", "phone"):
                    raise ValueError("Only fax and phone calls are supported in scene playback.")
                start_time = action.get("startTime")
                duration = action.get("durationMS")
                if (
                    isinstance(start_time, bool)
                    or not isinstance(start_time, (int, float))
                    or not math.isfinite(start_time)
                    or start_time < 0
                    or isinstance(duration, bool)
                    or not isinstance(duration, (int, float))
                    or not math.isfinite(duration)
                    or duration < 0
                ):
                    raise ValueError("Scene action timing must be non-negative.")
                action_duration = duration
                if (
                    action_type == "call"
                    and action.get("sub_type") == "fax"
                    and duration < 1000
                ):
                    action_duration = 60_000
                computed_duration = max(
                    computed_duration,
                    start_time + action_duration,
                )
                if action_type == "blank":
                    continue
                if action_type == "call" and action.get("sub_type") == "phone":
                    action["steps"] = resolve_phone_steps(action.get("steps"), assets)
                    continue
                asset_id = action.get("file")
                if action_type == "audio" and isinstance(asset_id, str) and RECORDING_REFERENCE.fullmatch(asset_id):
                    continue
                if not isinstance(asset_id, str) or asset_id not in assets:
                    raise ValueError("A scene action references a missing asset.")
                asset_path = Path(assets[asset_id])
                if not asset_path.is_file():
                    raise ValueError("A scene action references an unavailable asset.")
                action["file"] = str(asset_path)
                if action_type == "led_strip_sequence":
                    frames = action.get("frames")
                    if not isinstance(frames, list) or not frames:
                        raise ValueError("Light sequences must contain frames.")
                    sequence_duration = 0
                    for frame in frames:
                        if not isinstance(frame, dict):
                            raise ValueError("Light sequence frames must be objects.")
                        SceneRunner._color(frame.get("colour"))
                        SceneRunner._brightness(frame.get("brightness"))
                        effect = frame.get("effect", "constant")
                        if effect not in ("constant", "transition", "blink", "twinkle"):
                            raise ValueError("Unsupported light frame effect.")
                        if effect in ("transition", "twinkle"):
                            SceneRunner._color(frame.get("endColour"))
                        frame_duration = frame.get("duration")
                        if (
                            isinstance(frame_duration, bool)
                            or not isinstance(frame_duration, (int, float))
                            or not math.isfinite(frame_duration)
                            or frame_duration <= 0
                        ):
                            raise ValueError(
                                "Light frame durations must be positive."
                            )
                        sequence_duration += frame_duration
                    computed_duration = max(
                        computed_duration,
                        start_time + sequence_duration,
                    )
        runnable_scene["durationMS"] = computed_duration
        return runnable_scene

    async def play(self, scene, asset_dir, report=None):
        await self.stop()
        async def run():
            try:
                await self.run_scene(scene, asset_dir)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                if report:
                    await report("error", str(error))
                else:
                    LOGGER.exception("Scene playback failed.")
            else:
                if report:
                    await report("completed", None)
        self._scene_task = asyncio.create_task(run())

    async def stop(self):
        task = self._scene_task
        self._scene_task = None
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def run_scene(self, scene, asset_dir, before_action=None, after_action=None):
        action_tasks = set()
        fax_tasks = set()
        action_errors = []
        action_failed = asyncio.Event()

        def action_finished(task):
            action_tasks.discard(task)
            if not task.cancelled():
                error = task.exception()
                if error is not None:
                    action_errors.append(error)
                    action_failed.set()

        async def run_scene_action(action):
            try:
                await self.run_action(action, True)
            finally:
                if after_action is not None:
                    await after_action(action)

        try:
            async def wait_or_fail(seconds):
                if seconds > 0:
                    try:
                        await asyncio.wait_for(action_failed.wait(), timeout=seconds)
                    except asyncio.TimeoutError:
                        pass
                if action_errors:
                    raise RuntimeError(f"Scene action failed: {action_errors[0]}")

            actions = [
                action
                for track in scene["tracks"]
                for action in track["actions"]
            ]
            actions.sort(key=lambda action: action["startTime"])
            loop = asyncio.get_running_loop()
            start = loop.time()
            for action in actions:
                wait_seconds = start + action["startTime"] / 1000 - loop.time()
                await wait_or_fail(wait_seconds)
                if before_action is not None:
                    await before_action(action)
                task = asyncio.create_task(run_scene_action(action))
                action_tasks.add(task)
                task.add_done_callback(action_finished)
                if action["type"] == "call":
                    fax_tasks.add(task)
                    task.add_done_callback(fax_tasks.discard)

            scene_duration = scene.get("durationMS", 0)
            remaining = start + scene_duration / 1000 - loop.time()
            await wait_or_fail(remaining)
            if fax_tasks:
                await asyncio.gather(*tuple(fax_tasks), return_exceptions=True)
            if action_errors:
                raise RuntimeError(f"Scene action failed: {action_errors[0]}")
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("Scene playback failed.")
            raise
        finally:
            for task in tuple(action_tasks):
                task.cancel()
            if action_tasks:
                await asyncio.gather(*action_tasks, return_exceptions=True)
            if self._led_task is None:
                await self._turn_led_off()
            if asset_dir is not None:
                shutil.rmtree(asset_dir, ignore_errors=True)

    async def run_action(self, action, propagate_errors=False, persistent=False):
        try:
            action_type = action["type"]
            if action_type == "call" and action.get("sub_type") == "phone":
                await self.fax_controller.place_phone_call(action["steps"])
            elif action_type == "call":
                await self.fax_controller.send_fax(Path(action["file"]))
            elif action_type == "audio":
                await self._play_audio(action, persistent)
            elif action_type in ("led_strip", "led_strip_sequence"):
                await self._play_light(action, persistent)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("Could not run scene action %s.", action.get("id"))
            if propagate_errors:
                raise

    async def _play_audio(self, action, persistent=False):
        sound_path = playback_path(action["file"])
        executable = shutil.which("cvlc") or shutil.which("vlc")
        if not executable:
            raise RuntimeError("VLC is not installed or available.")

        command = [executable, "--intf", "dummy", "--no-video", "--play-and-exit"]
        if persistent or action.get("repeat") or action.get("loops"):
            command.append("--loop")
        command.append(sound_path)
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        finished_naturally = False
        try:
            if persistent:
                await process.wait()
            else:
                await asyncio.wait_for(
                    process.wait(),
                    timeout=max(0.1, action["durationMS"] / 1000),
                )
            finished_naturally = True
        except asyncio.TimeoutError:
            pass
        finally:
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=2)
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()
        if finished_naturally and process.returncode:
            raise RuntimeError("VLC could not play the scene audio asset.")
        if finished_naturally and persistent:
            raise RuntimeError("Background audio stopped unexpectedly.")

    async def _play_light(self, action, persistent=False):
        current_task = asyncio.current_task()
        previous_task = self._led_task
        if previous_task and previous_task is not current_task and not previous_task.done():
            previous_task.cancel()
            await asyncio.gather(previous_task, return_exceptions=True)
        self._led_task = current_task

        try:
            led = self._get_led()
            if action["type"] == "led_strip_sequence":
                for index, frame in enumerate(action["frames"]):
                    scale = self._brightness(frame.get("brightness"))
                    color = tuple(
                        channel * scale for channel in self._color(frame["colour"])
                    )
                    seconds = frame["duration"] / 1000
                    effect = frame.get("effect", "constant")
                    if effect == "transition":
                        end = tuple(channel * scale for channel in self._color(frame["endColour"]))
                        led.pulse(fade_in_time=0, fade_out_time=seconds, on_color=color, off_color=end, n=1, background=True)
                    elif effect in ("blink", "twinkle"):
                        if effect == "blink":
                            off = action.get("_previous_light_color", led.color) if index == 0 else led.color
                        else:
                            off = tuple(channel * scale for channel in self._color(frame["endColour"]))
                        led.blink(on_time=3 if effect == "blink" else 1, off_time=1,
                                  on_color=color, off_color=off, n=None, background=True)
                    else:
                        led.color = color
                    await asyncio.sleep(seconds)
            else:
                await self._pulse_led(led, action, persistent)
        finally:
            if self._led_task is current_task:
                self._led_task = None
                await self._turn_led_off()

    async def _pulse_led(self, led, action, persistent=False):
        asset = json.loads(Path(action["file"]).read_text(encoding="utf-8"))
        if not isinstance(asset, dict) or asset.get("type") not in ("pulsing", "constant"):
            raise ValueError("State light asset must contain pulsing or constant light data.")
        brightness = self._brightness(asset.get("brightness"))
        if asset["type"] == "constant":
            led.color = tuple(channel * brightness for channel in self._color(asset.get("colour")))
            if persistent:
                await asyncio.Future()
            else:
                await asyncio.sleep(max(0, action["durationMS"]) / 1000)
            return
        period = asset.get("durationMS")
        if isinstance(period, bool) or not isinstance(period, (int, float)) or period <= 0:
            raise ValueError("Pulsing light duration must be positive.")
        led.pulse(
            fade_in_time=period / 1000,
            fade_out_time=period / 1000,
            on_color=tuple(channel * brightness for channel in self._color(asset.get("startColour"))),
            off_color=tuple(channel * brightness for channel in self._color(asset.get("endColour"))),
            n=None,
            background=True,
        )
        if persistent:
            await asyncio.Future()
        else:
            await asyncio.sleep(max(0, action["durationMS"]) / 1000)

    def _get_led(self):
        if self._led is None:
            try:
                from gpiozero import RGBLED
            except ImportError as error:
                raise RuntimeError("gpiozero is required for light playback.") from error
            self._led = RGBLED(
                red=int(os.environ.get("GPIO_RED_PIN", "17")),
                green=int(os.environ.get("GPIO_GREEN_PIN", "27")),
                blue=int(os.environ.get("GPIO_BLUE_PIN", "22")),
            )
        return self._led

    @staticmethod
    def _brightness(value):
        # Percentage 0-100; missing means full brightness (older sequences)
        if value is None:
            return 1.0
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not 0 <= value <= 100
        ):
            raise ValueError("Light brightness must be between 0 and 100.")
        return value / 100

    @staticmethod
    def _color(value):
        if not isinstance(value, dict):
            raise ValueError("Light colours must be RGB objects.")
        channels = []
        for key in ("r", "g", "b"):
            channel = value.get(key)
            if (
                isinstance(channel, bool)
                or not isinstance(channel, (int, float))
                or not 0 <= channel <= 255
            ):
                raise ValueError("RGB channels must be between 0 and 255.")
            channels.append(channel / 255)
        return tuple(channels)

    async def _turn_led_off(self):
        if self._led is None:
            return
        self._led.off()

    async def close(self):
        await self.stop()
        if self._led is not None:
            self._led.close()
            self._led = None
