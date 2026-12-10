"""Interactive phone calls driven through the Asterisk AGI protocol."""

import asyncio
import logging
import math
import os
import re
import time
import uuid
from pathlib import Path

LOGGER = logging.getLogger(__name__)

PHONE_DIGITS = frozenset("0123456789*#")
INTERDIGIT_SECONDS = 3
MENU_ATTEMPTS = 3
MAX_STEPS = 50
MAX_RECORD_SECONDS = 600
RECORDING_REFERENCE = re.compile(
    r"recording:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)


class CallEnded(Exception):
    """The caller hung up."""


def _positive_number(value, name):
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError(f"{name} must be a positive number.")


def _sound_id(sound, name, assets):
    if not isinstance(sound, dict) or not isinstance(sound.get("file"), str):
        raise ValueError(f"Phone call {name} needs a sound.")
    asset_id = sound["file"]
    if RECORDING_REFERENCE.fullmatch(asset_id):
        return asset_id
    if asset_id not in assets:
        raise ValueError("A phone call references a missing asset.")
    path = Path(assets[asset_id])
    if not path.is_file():
        raise ValueError("A phone call references an unavailable asset.")
    return str(path)


def resolve_phone_steps(steps, assets):
    """Validate steps and return a copy whose sound files are real paths."""
    if not isinstance(steps, list) or not steps or len(steps) > MAX_STEPS:
        raise ValueError("A phone call needs between 1 and 50 steps.")
    resolved = []
    for step in steps:
        if not isinstance(step, dict):
            raise ValueError("Invalid phone call step.")
        kind = step.get("type")
        repeat_key = step.get("repeatKey") if kind != "record" else None
        if repeat_key is not None and (
            not isinstance(repeat_key, str) or len(repeat_key) != 1
            or repeat_key not in PHONE_DIGITS
        ):
            raise ValueError("Repeat key must be one phone key.")
        if kind == "play":
            resolved.append(
                {"type": "play", "file": _sound_id(step.get("sound"), "sound", assets)}
            )
        elif kind == "menu":
            options = step.get("options")
            if not isinstance(options, list) or not options:
                raise ValueError("A keypad menu needs at least one key option.")
            digits = set()
            resolved_options = {}
            for option in options:
                digit = option.get("digit") if isinstance(option, dict) else None
                if (
                    not isinstance(digit, str)
                    or not digit
                    or any(c not in PHONE_DIGITS for c in digit)
                    or digit in digits
                ):
                    raise ValueError("Keypad menu keys must be unique phone keys.")
                digits.add(digit)
                resolved_options[digit] = _sound_id(option.get("sound"), "option", assets)
            _positive_number(step.get("timeoutSeconds"), "Menu wait time")
            if repeat_key and any(digit.startswith(repeat_key) for digit in digits):
                raise ValueError("Repeat key conflicts with a menu option.")
            invalid = step.get("invalidSound")
            resolved.append(
                {
                    "type": "menu",
                    "prompt": _sound_id(step.get("prompt"), "menu prompt", assets),
                    "options": resolved_options,
                    "invalid": _sound_id(invalid, "wrong key sound", assets)
                    if invalid
                    else None,
                    "timeout": step["timeoutSeconds"],
                }
            )
        elif kind == "record":
            _positive_number(step.get("maxSeconds"), "Recording length")
            if step["maxSeconds"] > MAX_RECORD_SECONDS:
                raise ValueError("Recordings can be at most 10 minutes long.")
            prompt = step.get("prompt")
            recording_id = step.get("recordingId")
            if recording_id is not None and (
                not isinstance(recording_id, str)
                or not RECORDING_REFERENCE.fullmatch(f"recording:{recording_id}")
            ):
                raise ValueError("Invalid recording step ID.")
            resolved.append(
                {
                    "type": "record",
                    "prompt": _sound_id(prompt, "recording prompt", assets)
                    if prompt
                    else None,
                    "max_seconds": step["maxSeconds"],
                    "recording_id": recording_id,
                }
            )
        else:
            raise ValueError(f"Unsupported phone call step: {kind}.")
        resolved[-1]["repeat_key"] = repeat_key
    return resolved


def recordings_dir():
    configured = os.environ.get("ANTS_RECORDINGS_DIR")
    if configured:
        return Path(configured)
    return Path("/fax/recordings") if Path("/fax").is_dir() else Path(__file__).parent / "recordings"


def playback_path(value, directory=None):
    match = RECORDING_REFERENCE.fullmatch(value)
    if not match:
        if value.startswith("recording:"):
            raise ValueError("Invalid recording reference.")
        return value
    directory = Path(directory) if directory is not None else recordings_dir()
    path = directory / f"{match.group(1).lower()}.wav"
    if not path.is_file():
        raise RuntimeError(f"No audience recording is available for step {match.group(1)}.")
    return str(path)


class AgiChannel:
    def __init__(self, reader, writer):
        self.reader = reader
        self.writer = writer

    async def command(self, text):
        self.writer.write(f"{text}\n".encode())
        await self.writer.drain()
        line = (await self.reader.readline()).decode("utf-8", "replace").strip()
        if not line:
            raise CallEnded
        match = re.match(r"(\d+)\s+result=(-?\d+)", line)
        if not match or match.group(1) != "200":
            raise CallEnded
        return int(match.group(2)), line

    async def stream(self, path, digits=""):
        """Play a sound; returns the interrupting key or None."""
        result, _ = await self.command(
            f'STREAM FILE "{Path(path).with_suffix("")}" "{digits}"'
        )
        if result < 0:
            raise CallEnded
        return chr(result) if result else None

    async def wait_digit(self, seconds):
        result, _ = await self.command(f"WAIT FOR DIGIT {int(seconds * 1000)}")
        if result < 0:
            raise CallEnded
        return chr(result) if result else None

    async def record(self, path, seconds):
        result, line = await self.command(
            f'RECORD FILE "{path}" wav "#" {int(seconds * 1000)} 0 BEEP'
        )
        if result < 0 or "hangup" in line.lower():
            raise CallEnded


async def read_choice(channel, key, options):
    """Collect further keys while they can still match an option."""
    while True:
        if key in options and not any(o != key and o.startswith(key) for o in options):
            return key
        if not any(o.startswith(key) for o in options):
            return None
        more = await channel.wait_digit(INTERDIGIT_SECONDS)
        if more is None:
            return key if key in options else None
        key += more


async def stream_repeating(channel, path, repeat_key=None, digits="", directory=None):
    accepted = "".join(set(digits + (repeat_key or "")))
    while True:
        key = await channel.stream(playback_path(path, directory), accepted)
        if not repeat_key or key != repeat_key:
            return key


async def run_phone_script(channel, steps, directory=None, clock=time.time):
    """Run resolved steps over an AGI channel. Returns when the call is done."""
    directory = Path(directory) if directory else recordings_dir()
    recorded = 0
    for step in steps:
        repeat_key = step.get("repeat_key")
        if step["type"] == "play":
            await stream_repeating(channel, step["file"], repeat_key, directory=directory)
        elif step["type"] == "menu":
            for _ in range(MENU_ATTEMPTS):
                while True:
                    key = await stream_repeating(channel, step["prompt"], repeat_key, "".join(PHONE_DIGITS), directory)
                    if key is None:
                        key = await channel.wait_digit(step["timeout"])
                    if not repeat_key or key != repeat_key:
                        break
                if key is None:
                    continue
                choice = await read_choice(channel, key, step["options"])
                if choice is not None:
                    await stream_repeating(channel, step["options"][choice], repeat_key, directory=directory)
                    break
                if step["invalid"]:
                    await stream_repeating(channel, step["invalid"], repeat_key, directory=directory)
        else:
            if step["prompt"]:
                await stream_repeating(channel, step["prompt"], repeat_key, directory=directory)
            directory.mkdir(parents=True, exist_ok=True)
            recorded += 1
            recording_id = step.get("recording_id")
            if not recording_id:
                name = directory / f"call-{int(clock())}-{recorded}"
                await channel.record(name, step["max_seconds"])
                continue
            name = directory / f"pending-{uuid.uuid4()}"
            temporary = name.with_suffix(".wav")
            try:
                try:
                    await channel.record(name, step["max_seconds"])
                except CallEnded:
                    if temporary.is_file() and temporary.stat().st_size > 44:
                        os.replace(temporary, directory / f"{recording_id.lower()}.wav")
                    raise
                if not temporary.is_file() or temporary.stat().st_size <= 44:
                    raise RuntimeError("The audience recording is empty or unavailable.")
                os.replace(temporary, directory / f"{recording_id.lower()}.wav")
            finally:
                temporary.unlink(missing_ok=True)
