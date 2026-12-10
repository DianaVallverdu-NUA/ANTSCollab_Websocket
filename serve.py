#!/usr/bin/env python

"""WebSocket server for scene playback and fax-time recalculation."""

import asyncio
import errno
import json
import logging
import os
import shutil
import uuid
from pathlib import Path

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from cue_runner import CueRunner, handle_agi, validate_cues
import fax_scan as fax_scan_module
from fax_scan import FaxScan
from scene_runner import FaxController, SceneRunner

logging.basicConfig(level=logging.INFO)
LOGGER = logging.getLogger(__name__)

MAX_FILE_SIZE = 100 * 1024 * 1024
MAX_SCENE_UPLOAD_SIZE = 100 * 1024 * 1024
MAX_SCENE_ASSETS = 256

DEFAULT_DATA_DIR = (
    Path("/fax/websocket_assets")
    if Path("/fax").is_dir()
    else Path(__file__).parent / "fax_tests"
)
DATA_DIR = Path(
    os.environ.get("ANTSCOLLAB_WEBSOCKET_DATA", DEFAULT_DATA_DIR)
).resolve()
UPLOAD_DIR = DATA_DIR / "uploads"

fax_controller = FaxController()
scene_runner = SceneRunner(fax_controller)
cue_runner = CueRunner(scene_runner)
playback_lock = asyncio.Lock()
fax_scan = FaxScan()
recalculations_active = 0


def _request_id(value):
    if not isinstance(value, str):
        raise ValueError("A requestId is required.")
    try:
        return str(uuid.UUID(value))
    except ValueError as error:
        raise ValueError("requestId must be a UUID.") from error


def _safe_filename(value, extension=None):
    if not isinstance(value, str) or Path(value).name != value:
        raise ValueError("Invalid asset filename.")
    if value in ("", ".", "..") or "\x00" in value:
        raise ValueError("Invalid asset filename.")
    if extension and Path(value).suffix.lower() not in extension:
        raise ValueError("Invalid TIFF filename.")
    return value


def _asset_descriptors(value):
    if not isinstance(value, list) or len(value) > MAX_SCENE_ASSETS:
        raise ValueError("Invalid scene asset list.")

    descriptors = []
    seen_ids = set()
    total_size = 0
    for descriptor in value:
        if not isinstance(descriptor, dict):
            raise ValueError("Invalid scene asset descriptor.")
        asset_id = _request_id(descriptor.get("id"))
        if asset_id in seen_ids:
            raise ValueError("Duplicate scene asset id.")
        seen_ids.add(asset_id)
        filename = _safe_filename(descriptor.get("filename"))
        size = descriptor.get("size")
        if (
            isinstance(size, bool)
            or not isinstance(size, int)
            or size <= 0
            or size > MAX_FILE_SIZE
        ):
            raise ValueError("Invalid scene asset size.")
        total_size += size
        if total_size > MAX_SCENE_UPLOAD_SIZE:
            raise ValueError("Scene assets exceed the total upload limit.")
        descriptors.append({"id": asset_id, "filename": filename, "size": size})
    return descriptors


async def _receive_binary(websocket, descriptor, target):
    message = await websocket.recv()
    if not isinstance(message, bytes):
        raise ValueError("Expected a binary asset after its metadata.")
    if len(message) != descriptor["size"]:
        raise ValueError("Uploaded asset size does not match its metadata.")
    target.parent.mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(target.write_bytes, message)


async def _receive_scene_assets(websocket, request_dir, descriptors):
    assets = {}
    for descriptor in descriptors:
        asset_dir = request_dir / descriptor["id"]
        target = asset_dir / descriptor["filename"]
        await _receive_binary(websocket, descriptor, target)
        assets[descriptor["id"]] = target
    return assets


async def _send_json(websocket, message):
    await websocket.send(json.dumps(message))


async def _handle_play_scene(websocket, message):
    request_id = _request_id(message.get("requestId"))
    scene = message.get("scene")
    if not isinstance(scene, dict):
        raise ValueError("Invalid scene payload.")
    descriptors = _asset_descriptors(message.get("assets"))
    request_dir = UPLOAD_DIR / request_id

    async def report(status, error):
        try:
            await _send_json(websocket, {
                "type": "scene_status", "requestId": request_id,
                "status": status, "error": error,
            })
        except ConnectionClosed:
            LOGGER.warning("Scene status could not be delivered: GUI disconnected.")

    try:
        assets = await _receive_scene_assets(websocket, request_dir, descriptors)
        runnable_scene = scene_runner.resolve_scene_assets(scene, assets)
        async with playback_lock:
            if fax_scan.pending is not None:
                raise ValueError("Cancel or finish the fax scan before starting playback.")
            await cue_runner.stop()
            await scene_runner.play(runnable_scene, request_dir, report)
    except Exception:
        shutil.rmtree(request_dir, ignore_errors=True)
        raise

    await _send_json(
        websocket,
        {"type": "play_scene", "requestId": request_id, "status": "accepted"},
    )


async def _handle_stop_playback(websocket, message):
    request_id = _request_id(message.get("requestId"))
    async with playback_lock:
        await cue_runner.stop()
        await scene_runner.stop()
    await _send_json(
        websocket,
        {"type": "stop_scene", "requestId": request_id, "status": "stopped"},
    )


async def _handle_load_cues(websocket, message):
    request_id = _request_id(message.get("requestId"))
    descriptors = _asset_descriptors(message.get("assets"))
    request_dir = UPLOAD_DIR / request_id
    try:
        test = message.get("test", False)
        if not isinstance(test, bool):
            raise ValueError("Invalid cue test mode.")
        assets = await _receive_scene_assets(websocket, request_dir, descriptors)
        cues = validate_cues(message.get("cues"), scene_runner, assets)

        async def report(status, error):
            try:
                await _send_json(websocket, {
                    "type": "cue_status",
                    "requestId": request_id,
                    "status": status,
                    "error": error,
                })
            except ConnectionClosed:
                LOGGER.warning("Cue status could not be delivered: GUI disconnected.")

        async with playback_lock:
            if fax_scan.pending is not None:
                raise ValueError("Cancel or finish the fax scan before starting playback.")
            await cue_runner.start(cues, request_dir, report, test)
    except Exception:
        shutil.rmtree(request_dir, ignore_errors=True)
        raise
    await _send_json(websocket, {
        "type": "load_cues", "requestId": request_id, "status": "accepted"
    })


async def _handle_recalculate_time(websocket, message):
    global recalculations_active
    request_id = _request_id(message.get("requestId"))
    filename = _safe_filename(message.get("filename"), {".tif", ".tiff"})
    size = message.get("size")
    if (
        isinstance(size, bool)
        or not isinstance(size, int)
        or size <= 0
        or size > MAX_FILE_SIZE
    ):
        raise ValueError("Invalid TIFF size.")

    request_dir = UPLOAD_DIR / request_id
    fax_path = request_dir / f"fax-{request_id}{Path(filename).suffix.lower()}"
    async with playback_lock:
        if fax_scan.pending is not None:
            raise ValueError("Cancel or finish the fax scan before recalculating fax time.")
        recalculations_active += 1
    try:
        await _receive_binary(
            websocket,
            {"size": size},
            fax_path,
        )

        async def report_call_sent():
            await _send_json(
                websocket, {"type": "call_sent", "requestId": request_id}
            )

        duration_ms = await fax_controller.recalculate(
            fax_path,
            report_call_sent,
        )
        await _send_json(
            websocket,
            {
                "type": "call_ended",
                "requestId": request_id,
                "durationMS": duration_ms,
            },
        )
    except asyncio.TimeoutError:
        # The GUI owns the user-facing phase timeouts and reports the relevant phase.
        return
    except Exception as error:
        LOGGER.exception("Failed to recalculate fax time.")
        await _send_json(
            websocket,
            {
                "type": "error",
                "requestId": request_id,
                "error": str(error),
            },
        )
    finally:
        recalculations_active -= 1
        shutil.rmtree(request_dir, ignore_errors=True)


async def _handle_scan(websocket, message):
    request_id = _request_id(message.get("requestId"))
    async with playback_lock:
        tasks = (cue_runner._task, scene_runner._scene_task)
        if any(task is not None and not task.done() for task in tasks) or recalculations_active:
            raise ValueError("Stop playback and fax recalculation before scanning.")
        token, future = fax_scan.start()
    closed = asyncio.create_task(websocket.wait_closed())
    try:
        await _send_json(websocket, {"type": "scan_ready", "requestId": request_id})
        done, _ = await asyncio.wait((future, closed), return_when=asyncio.FIRST_COMPLETED)
        if future in done:
            try:
                tiff = future.result()
            except (RuntimeError, ValueError, TimeoutError, OSError) as error:
                await _send_json(websocket, {"type": "error", "requestId": request_id, "error": str(error)})
            else:
                await _send_json(websocket, {"type": "scan_complete", "requestId": request_id, "tiff": tiff})
    finally:
        fax_scan.cancel(token)
        closed.cancel()
        await asyncio.gather(closed, return_exceptions=True)


async def handler(websocket):
    async for raw_message in websocket:
        if raw_message == "Hello Server!":
            await websocket.send("Hello Client!")
            continue
        if not isinstance(raw_message, str):
            await _send_json(
                websocket,
                {"type": "error", "error": "Expected a JSON command."},
            )
            continue

        request_id = None
        try:
            message = json.loads(raw_message)
            if not isinstance(message, dict):
                raise ValueError("Expected a JSON object.")
            request_id = message.get("requestId")
            command = message.get("type")
            if command == "play_scene":
                await _handle_play_scene(websocket, message)
            elif command == "stop_scene":
                await _handle_stop_playback(websocket, message)
            elif command == "load_cues":
                await _handle_load_cues(websocket, message)
            elif command == "recalculate_time":
                await _handle_recalculate_time(websocket, message)
            elif command == "scan_fax":
                await _handle_scan(websocket, message)
            else:
                raise ValueError("Unsupported WebSocket command.")
        except (json.JSONDecodeError, ValueError) as error:
            await _send_json(
                websocket,
                {
                    "type": "error",
                    "requestId": request_id,
                    "error": str(error),
                },
            )
        except Exception:
            LOGGER.exception("WebSocket command failed.")
            await _send_json(
                websocket,
                {
                    "type": "error",
                    "requestId": request_id,
                    "error": "The WebSocket command could not be completed.",
                },
            )


AGI_HOST = "127.0.0.1"
AGI_PORT = int(os.environ.get("ANTS_AGI_PORT", "4574"))
AGI_BIND_ATTEMPTS = 30
AGI_BIND_RETRY_SECONDS = 2


async def start_agi_server():
    # At boot another service (e.g. FreePBX) may briefly hold the port.
    for attempt in range(1, AGI_BIND_ATTEMPTS + 1):
        try:
            return await asyncio.start_server(
                lambda reader, writer: handle_agi(
                    reader, writer, cue_runner, fax_controller.endpoint_id, fax_scan
                ),
                AGI_HOST,
                AGI_PORT,
                reuse_address=True,
            )
        except OSError as error:
            if error.errno != errno.EADDRINUSE or attempt == AGI_BIND_ATTEMPTS:
                raise
            LOGGER.warning(
                "AGI port %s in use (attempt %s/%s); retrying in %ss.",
                AGI_PORT,
                attempt,
                AGI_BIND_ATTEMPTS,
                AGI_BIND_RETRY_SECONDS,
            )
            await asyncio.sleep(AGI_BIND_RETRY_SECONDS)


def check_system_dependencies():
    if not fax_scan_module.SCAN_DIR.is_dir():
        LOGGER.warning(
            "Fax scan directory %s does not exist; see the README to create it.",
            fax_scan_module.SCAN_DIR,
        )


async def main():
    check_system_dependencies()
    try:
        agi = await start_agi_server()
        async with agi:
            async with serve(handler, "", 8765, max_size=MAX_FILE_SIZE):
                await asyncio.Future()
    finally:
        await cue_runner.stop()
        await scene_runner.close()


if __name__ == "__main__":
    asyncio.run(main())
