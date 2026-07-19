"""GPS reader thread backed by gpsd (u-blox 7 / VFAN UG-353).

gpsd owns the serial device (/dev/ttyACM0); this reader consumes fixes from
gpsd's TCP JSON protocol on 127.0.0.1:2947. This avoids the "multiple access on
port" conflict that occurs when both gpsd and a direct serial reader open the
same device.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import threading
import time
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger(__name__)

# A fix is considered stale (and reported as invalid) if no fresh TPV with a
# 2D/3D fix has arrived within this many seconds. gpsd emits TPV ~1 Hz, so this
# catches GPS unplug / signal loss instead of freezing the last known fix.
DEFAULT_FIX_STALE_SECONDS = 5.0


# Conversion: metres/second (gpsd) -> knots (GPSState / Traccar payload)
_MPS_TO_KNOTS = 1.9438444924406


@dataclass
class GPSState:
    """Current GPS fix state, updated by the reader thread."""

    timestamp: str = ""           # ISO8601 UTC from gpsd TPV.time (best effort)
    lat: Optional[float] = None
    lon: Optional[float] = None
    speed_knots: Optional[float] = None
    course: Optional[float] = None
    fix_quality: int = 0
    satellites_used: int = 0
    hdop: Optional[float] = None
    fix_valid: bool = False        # gpsd TPV.mode >= 2 (2D/3D fix)


class GPSReader:
    """Reads fixes from gpsd (TCP JSON) in a background thread.

    Usage::

        reader = GPSReader(device_path="/dev/ttyACM0", raw_nmea_path="/tmp/raw.nmea")
        reader.start()
        state = reader.get_state()
        reader.stop()

    device_path / baud_rate / fallback_device are kept for backward
    compatibility with the previous direct-serial reader, but gpsd now owns the
    device; the gpsd endpoint is configured via GPSD_HOST / GPSD_PORT.
    """

    def __init__(
        self,
        device_path: str,
        baud_rate: int = 9600,
        raw_nmea_path: Optional[str] = None,
        fallback_device: str = "/dev/ttyACM0",
        gpsd_host: Optional[str] = None,
        gpsd_port: Optional[int] = None,
    ):
        self._device_path = device_path
        self._fallback_device = fallback_device
        self._baud_rate = baud_rate
        self._raw_nmea_path = raw_nmea_path
        self._gpsd_host = gpsd_host or os.environ.get("GPSD_HOST", "127.0.0.1")
        self._gpsd_port = int(gpsd_port or os.environ.get("GPSD_PORT", "2947"))
        self._stale_s = float(
            os.environ.get("GPS_FIX_STALE_SECONDS", DEFAULT_FIX_STALE_SECONDS)
        )

        self._state = GPSState()
        self._last_fix_monotonic: Optional[float] = None
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        """Start the reader thread."""
        self._thread = threading.Thread(target=self._run, daemon=True, name="gps-reader")
        self._thread.start()

    def stop(self) -> None:
        """Signal the reader thread to stop and wait for it."""
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=3.0)

    def get_state(self) -> GPSState:
        """Return a snapshot of the current GPS state (thread-safe).

        If no fresh TPV fix has arrived within the staleness window, the fix is
        reported invalid so callers stop trusting a frozen last-known position.
        """
        with self._lock:
            import copy
            snapshot = copy.copy(self._state)
            last = self._last_fix_monotonic
        if last is None or (time.monotonic() - last) > self._stale_s:
            snapshot.fix_valid = False
        return snapshot

    def _connect(self):
        """Connect to gpsd and start a JSON watch. Returns socket or None."""
        try:
            sock = socket.create_connection(
                (self._gpsd_host, self._gpsd_port), timeout=5.0
            )
        except OSError as exc:
            logger.warning(
                "Cannot connect to gpsd %s:%s: %s",
                self._gpsd_host, self._gpsd_port, exc,
            )
            return None
        try:
            sock.settimeout(5.0)
            sock.sendall(b'?WATCH={"enable":true,"json":true};\n')
            logger.info("Connected to gpsd %s:%s", self._gpsd_host, self._gpsd_port)
            return sock
        except OSError as exc:
            logger.warning("gpsd WATCH failed: %s", exc)
            sock.close()
            return None

    def _run(self) -> None:
        """Main loop: connect to gpsd, read JSON reports, update state."""
        raw_file = None
        if self._raw_nmea_path:
            try:
                os.makedirs(os.path.dirname(self._raw_nmea_path), exist_ok=True)
                raw_file = open(self._raw_nmea_path, "a", encoding="ascii", errors="replace")
            except OSError as exc:
                logger.warning("Cannot open raw log file %s: %s", self._raw_nmea_path, exc)

        try:
            while not self._stop_event.is_set():
                sock = self._connect()
                if sock is None:
                    self._stop_event.wait(5.0)
                    continue

                try:
                    self._read_loop(sock, raw_file)
                except Exception as exc:
                    logger.error("gpsd read error: %s", exc)
                finally:
                    try:
                        sock.close()
                    except OSError:
                        pass

                if not self._stop_event.is_set():
                    logger.info("gpsd reconnecting in 2s...")
                    self._stop_event.wait(2.0)
        finally:
            if raw_file:
                raw_file.close()

    def _read_loop(self, sock, raw_file) -> None:
        """Read newline-delimited JSON reports from gpsd until stop event."""
        buffer = b""
        while not self._stop_event.is_set():
            try:
                chunk = sock.recv(4096)
            except socket.timeout:
                # No data within timeout; loop to re-check stop_event.
                continue
            except OSError as exc:
                logger.warning("gpsd socket error: %s", exc)
                break

            if not chunk:
                logger.warning("gpsd closed the connection")
                break

            buffer += chunk
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                text = line.decode("ascii", errors="replace").strip()
                if not text:
                    continue

                if raw_file:
                    try:
                        raw_file.write(text + "\n")
                        raw_file.flush()
                    except OSError:
                        pass

                try:
                    report = json.loads(text)
                except ValueError:
                    continue

                self._update_state(report)

    def _update_state(self, report: dict) -> None:
        """Update internal GPS state from a gpsd JSON report (TPV / SKY)."""
        cls = report.get("class")
        with self._lock:
            if cls == "TPV":
                mode = report.get("mode", 0)
                self._state.fix_quality = 1 if mode >= 2 else 0
                self._state.fix_valid = mode >= 2
                if mode >= 2:
                    self._last_fix_monotonic = time.monotonic()

                if "time" in report:
                    self._state.timestamp = report["time"]
                if report.get("lat") is not None:
                    self._state.lat = report["lat"]
                if report.get("lon") is not None:
                    self._state.lon = report["lon"]
                if report.get("speed") is not None:
                    # gpsd speed is metres/second; GPSState wants knots.
                    self._state.speed_knots = report["speed"] * _MPS_TO_KNOTS
                if report.get("track") is not None:
                    self._state.course = report["track"]

            elif cls == "SKY":
                if report.get("hdop") is not None:
                    self._state.hdop = report["hdop"]
                sats = report.get("satellites")
                if isinstance(sats, list):
                    self._state.satellites_used = sum(
                        1 for s in sats if s.get("used")
                    )
                elif report.get("uSat") is not None:
                    self._state.satellites_used = report["uSat"]
