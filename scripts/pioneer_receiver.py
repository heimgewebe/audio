"""Bounded VSX-830 IP control; never represents acoustic proof."""
from __future__ import annotations

import datetime as dt
import ipaddress
import re
import socket
import subprocess
import threading
import time

PORT = 8102
QUERY_TIMEOUT = 0.45
MAX_REPLY_BYTES = 8192
MAX_LINES = 64
MODES = {"0110": "STEREO", "0701": "PURE DIRECT", "0118": "ADVANCED GAME"}
MODE_COMMANDS = {"STEREO": ("0001SR", "0110"), "PURE DIRECT": ("0008SR", "0701")}
CHANNELS = {"front_left": "L__", "front_right": "R__", "center": "C__",
            "surround_left": "SL_", "surround_right": "SR_"}
PRIVATE = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


class ReceiverError(RuntimeError):
    """Bounded, safe diagnostic message."""


def private_ipv4(value: str) -> str:
    try:
        address = ipaddress.IPv4Address(value)
    except ValueError as error:
        raise ReceiverError("Receiver-Adresse ist keine IPv4-Adresse.") from error
    if not any(address in network for network in PRIVATE):
        raise ReceiverError("Receiver-Adresse liegt nicht im privaten LAN.")
    return str(address)


def resolve_host(host: str) -> str:
    if re.fullmatch(r"[0-9.]+", host):
        return private_ipv4(host)
    # The host comes exclusively from administrator configuration, never HTTP.
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,251}[A-Za-z0-9]", host):
        raise ReceiverError("Receiver-Hostname ungültig.")
    try:
        result = subprocess.run(
            ["getent", "ahostsv4", host], capture_output=True, text=True,
            timeout=1.5, check=True,
        )
        addresses = {private_ipv4(line.split()[0]) for line in result.stdout.splitlines() if line.split()}
    except (OSError, subprocess.SubprocessError, UnicodeError) as error:
        raise ReceiverError("Receiver-Hostname nicht auflösbar.") from error
    if len(addresses) != 1:
        raise ReceiverError("Receiver-Adresse nicht eindeutig.")
    return addresses.pop()


class Session:
    def __init__(self, address: str):
        self.socket = socket.create_connection((address, PORT), timeout=1.0)
        self.buffer = b""
        self.deadline = time.monotonic() + 6.0

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.socket.close()

    def request(self, command: str, pattern: str) -> str | None:
        end = min(self.deadline, time.monotonic() + QUERY_TIMEOUT)
        if end <= time.monotonic():
            return None
        self.socket.settimeout(max(0.001, end - time.monotonic()))
        self.socket.sendall((command + "\r\n").encode("ascii"))
        for _ in range(MAX_LINES):
            while b"\n" not in self.buffer:
                remaining = end - time.monotonic()
                if remaining <= 0:
                    return None
                self.socket.settimeout(remaining)
                try:
                    chunk = self.socket.recv(1024)
                except socket.timeout:
                    return None
                if not chunk:
                    raise ReceiverError("Receiver hat die Verbindung beendet.")
                self.buffer += chunk
                if len(self.buffer) > MAX_REPLY_BYTES:
                    raise ReceiverError("Receiver-Antwort zu groß.")
            raw, self.buffer = self.buffer.split(b"\n", 1)
            line = raw.rstrip(b"\r").decode("ascii", errors="replace")
            if re.fullmatch(pattern, line):
                return line
            if re.fullmatch(r"E[0-9]{2}", line):
                return None
        return None


def _time() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


class PioneerReceiver:
    def __init__(self, host: str = "", *, resolver=resolve_host, session_factory=Session):
        self.host = host.strip()
        self._resolve = resolver
        self._session = session_factory
        self._lock = threading.Lock()

    @staticmethod
    def _base(state: str) -> dict:
        return {"kind": "audio_pioneer_state", "state": state,
                "observed_at": _time(), "acoustic_output": "not_observed",
                "power": None, "volume_code": None, "muted": None,
                "input_code": None, "mode_code": None, "mode": None,
                "mcacc": None, "channel_levels_db": {}, "mode_actions": []}

    @staticmethod
    def _field(session, command, pattern, prefix):
        reply = session.request(command, pattern)
        return reply[len(prefix):] if reply is not None else None

    def _read(self, address: str, *, detailed: bool = True) -> dict:
        state = self._base("partial")
        with self._session(address) as session:
            field = self._field
            power = field(session, "?P", r"PWR[01]", "PWR")
            if power is None:
                return self._base("unavailable")
            state["power"] = power == "0"
            if not state["power"]:
                state["state"] = "standby"
                return state
            volume = field(session, "?V", r"VOL[0-9]{3}", "VOL")
            mute = field(session, "?M", r"MUT[01]", "MUT")
            source = field(session, "?F", r"FN[0-9]{2}", "FN")
            mode = field(session, "?L", r"LM[0-9]{4}", "LM")
            state.update(volume_code=int(volume) if volume is not None and int(volume) <= 185 else None,
                         muted=None if mute is None else mute == "0",
                         input_code=source, mode_code=mode,
                         mode=MODES.get(mode, "UNKNOWN") if mode else None)
            if detailed:
                memory = field(session, "?MC", r"MC[1-6]", "MC")
                state["mcacc"] = memory
                for channel, code in CHANNELS.items():
                    prefix = "CLV" + code
                    level = field(session, "?" + code + "CLV", re.escape(prefix) + r"[0-9]{2}", prefix)
                    if level is not None and 26 <= int(level) <= 74:
                        state["channel_levels_db"][channel] = int(level) * 0.5 - 25
            core = ("volume_code", "muted", "input_code", "mode_code")
            if all(state[key] is not None for key in core):
                state["state"] = "available"
                state["mode_actions"] = list(MODE_COMMANDS)
            return state

    def observe(self) -> dict:
        if not self.host:
            return self._base("disabled")
        if not self._lock.acquire(blocking=False):
            return self._base("busy")
        try:
            return self._read(self._resolve(self.host))
        except (OSError, ReceiverError):
            return self._base("unavailable")
        finally:
            self._lock.release()

    def set_mode(self, payload: dict) -> dict:
        if not self.host:
            raise ReceiverError("Receiver-Integration ist deaktiviert.")
        if set(payload) != {"mode", "expected_mode_code", "expected_input_code", "expected_volume_code"}:
            raise ReceiverError("Ungültige Receiver-Aktion.")
        mode = payload["mode"]
        if not isinstance(mode, str) or mode not in MODE_COMMANDS:
            raise ReceiverError("Hörmodus nicht freigegeben.")
        if (not isinstance(payload["expected_mode_code"], str)
                or not re.fullmatch(r"[0-9]{4}", payload["expected_mode_code"])
                or not isinstance(payload["expected_input_code"], str)
                or not re.fullmatch(r"[0-9]{2}", payload["expected_input_code"])
                or type(payload["expected_volume_code"]) is not int
                or not 0 <= payload["expected_volume_code"] <= 185):
            raise ReceiverError("Ungültiger Receiver-Vorzustand.")
        if not self._lock.acquire(blocking=False):
            raise ReceiverError("Receiver-Zugriff läuft bereits.")
        try:
            address = self._resolve(self.host)
            before = self._read(address, detailed=False)
            if (before["state"] != "available" or before["power"] is not True
                    or any(before[k] != payload["expected_" + k] for k in
                           ("mode_code", "input_code", "volume_code"))):
                raise ReceiverError("Receiver-Zustand geändert oder unbekannt; neu lesen.")
            command, target = MODE_COMMANDS[mode]
            if before["mode_code"] == target:
                return {"kind": "audio_pioneer_action", "status": "verified",
                        "changed": False, "receiver": before}
            # Never repeat a possibly applied write. A separate connection reads
            # authoritative state even when the acknowledgement was lost.
            try:
                with self._session(address) as session:
                    session.request(command, r"SR[0-9]{4}")
            except (OSError, ReceiverError):
                pass
            # Allow the device's asynchronous listening-mode update to settle.
            # This delays only the readback; never sends a second write.
            time.sleep(0.25)
            try:
                after = self._read(address, detailed=False)
            except (OSError, ReceiverError) as error:
                raise ReceiverError("Hörmodus-Ergebnis unbekannt; neu lesen, nicht blind wiederholen.") from error
            if (after["state"] != "available" or after["power"] is not True
                    or after["mode_code"] != target
                    or after["input_code"] != before["input_code"]
                    or after["volume_code"] != before["volume_code"]):
                raise ReceiverError("Hörmodus nicht eindeutig bestätigt; neu lesen.")
            return {"kind": "audio_pioneer_action", "status": "verified",
                    "changed": True, "receiver": after}
        except OSError as error:
            raise ReceiverError("Receiver-Verbindung nicht verfügbar.") from error
        finally:
            self._lock.release()
