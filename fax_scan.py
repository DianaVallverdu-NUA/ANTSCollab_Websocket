"""Coordinate a single incoming fax scan with the Asterisk dialplan."""

import asyncio
import base64
import logging
import uuid
from pathlib import Path

LOGGER = logging.getLogger(__name__)
MAX_SCAN_SIZE = 100 * 1024 * 1024
SCAN_TIMEOUT = 10 * 60
# Must match the ReceiveFAX path in asterisk-cues.conf.
SCAN_DIR = Path("/var/spool/ants-scans")


class FaxScan:
    def __init__(self):
        self.pending = None

    def start(self):
        if self.pending is not None:
            raise ValueError("A fax scan is already in progress.")
        token = str(uuid.uuid4())
        future = asyncio.get_running_loop().create_future()
        timer = asyncio.get_running_loop().call_later(SCAN_TIMEOUT, self.expire, token)
        self.pending = {"token": token, "future": future, "claimed": False, "timer": timer}
        return token, future

    def expire(self, token):
        pending = self.pending
        if pending and pending["token"] == token:
            if not pending["future"].done():
                pending["future"].set_exception(TimeoutError("Fax scan timed out."))
            self.pending = None

    def claim(self, number):
        pending = self.pending
        if number != "1" or not pending or pending["claimed"]:
            return None
        pending["claimed"] = True
        return pending["token"]

    def cancel(self, token):
        pending = self.pending
        if pending and pending["token"] == token:
            if not pending["future"].done():
                pending["future"].cancel()
            if not pending["claimed"]:
                pending["timer"].cancel()
                self.pending = None

    async def finish(self, token, status):
        try:
            token = str(uuid.UUID(token))
        except ValueError:
            raise ValueError("Invalid scan identifier.") from None
        target = SCAN_DIR / f"ants-scan-{token}.tif"
        pending = self.pending
        result = None
        try:
            if not pending or pending["token"] != token or not pending["claimed"]:
                return
            future = pending["future"]
            if future.done():
                return
            if status != "SUCCESS":
                future.set_exception(RuntimeError("Fax reception failed. Please try again."))
                return
            if not target.is_file() or not 0 < target.stat().st_size <= MAX_SCAN_SIZE:
                raise ValueError("The received fax is missing or too large.")
            process = await asyncio.create_subprocess_exec(
                "tiff2pdf", str(target),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            pdf, error = await process.communicate()
            if process.returncode:
                raise RuntimeError(f"Could not convert the scan to PDF: {error.decode(errors='replace').strip()}")
            if not pdf.startswith(b"%PDF-") or len(pdf) > MAX_SCAN_SIZE:
                raise ValueError("The converted scan is invalid or too large.")
            result = base64.b64encode(pdf).decode("ascii")
        except Exception as error:
            LOGGER.exception("Fax scan failed.")
            if pending and not pending["future"].done():
                pending["future"].set_exception(error)
        finally:
            try:
                target.unlink(missing_ok=True)
            except OSError:
                LOGGER.warning(
                    "Could not remove received fax %s; the server user may not own it.",
                    target,
                )
            if result is not None and pending and not pending["future"].done():
                pending["future"].set_result(result)
            if self.pending is pending and pending and pending["token"] == token:
                pending["timer"].cancel()
                self.pending = None
