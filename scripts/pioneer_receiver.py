"""Bounded VSX-830 IP control; never represents acoustic proof."""
from __future__ import annotations

import datetime as dt
import ipaddress
import os
import pathlib
import tempfile
import fcntl
import re
import socket
import subprocess
import threading
import time

PORT = 8102
MAX_LOCAL_INCREASE_CODE = 161  # 0 dB reference, not a physical SPL limit
MAX_LOCAL_STEP_CODES = 2       # 1 dB per explicit action
MAX_INPUT_SWITCH_CODE = 101    # -30 dB reference, not a physical SPL guarantee
# Bounded physical-input candidates verified by RGB queries on VSX-830.
PHYSICAL_INPUT_CODES = ("04", "05", "06", "15", "19", "20", "22", "23", "24", "25")
QUERY_TIMEOUT = 0.45
MAX_REPLY_BYTES = 8192
MAX_LINES = 64
MODES = {"0110": "STEREO", "0701": "PURE DIRECT", "0118": "ADVANCED GAME", "0212": "ECO MODE 1"}
MODE_COMMANDS = {"STEREO": ("0001SR", "0110"), "PURE DIRECT": ("0008SR", "0701"),
                 "ECO MODE 1": ("0212SR", "0212")}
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
    def __init__(self, address: str, port: int = PORT):
        self.socket = socket.create_connection((address, port), timeout=1.0)
        self.buffer = b""
        self.deadline = time.monotonic() + 6.0

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.socket.close()

    def request(self, command: str, pattern: str, *, timeout: float = QUERY_TIMEOUT) -> str | None:
        end = min(self.deadline, time.monotonic() + timeout)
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


def speaker_diagnosis(receiver: dict, telemetry: dict | None) -> dict:
    """Combine passive observations, never infer sound or a cable defect."""
    graph = {"state": "unknown", "observed_at": None, "motu_sink_state": None,
             "direct_playback_links": None}
    # The audio-levels stream is recorder-bound capture, NOT playback.
    # Only use the live graph, and never turn incomplete graphs into negatives.
    if isinstance(telemetry, dict) and telemetry.get("running") is True:
        streams = telemetry.get("streams")
        if isinstance(streams, list):
            candidates = [s for s in streams if isinstance(s, dict)
                          and s.get("id") == "device-graph"]
            if len(candidates) == 1:
                stream = candidates[0]
                value = stream.get("value")
                age = stream.get("age_ms")
                limit = stream.get("stale_after_ms")
                if (stream.get("availability") == "live"
                        and type(age) in (int, float) and type(limit) in (int, float)
                        and 0 <= age <= limit <= 8000
                        and isinstance(stream.get("updated_at"), str)
                        and isinstance(value, dict) and value.get("truncated") is False
                        and isinstance(value.get("observed_nodes"), list)
                        and isinstance(value.get("observed_links"), list)):
                    nodes = value["observed_nodes"]
                    links = value["observed_links"]
                    # Validate the completeness of the bounded node/link projection.
                    if (value.get("node_count") == len(nodes)
                            and value.get("link_count") == len(links)
                            and all(isinstance(n, dict) and type(n.get("id")) is int
                                    for n in nodes)
                            and len({n["id"] for n in nodes}) == len(nodes)
                            and all(isinstance(link, dict)
                                    and type(link.get("input_node")) is int
                                    and type(link.get("output_node")) is int
                                    and isinstance(link.get("state"), str)
                                    for link in links)):
                        sinks = [n for n in nodes if n.get("media_class") == "Audio/Sink"
                                 and isinstance(n.get("name"), str)
                                 and re.search(r"(?:^|[._\s-])motu[._\s-]+m2(?:[._\s-]|$)",
                                               n["name"], re.IGNORECASE)]
                        graph["observed_at"] = stream["updated_at"]
                        if len(sinks) == 1:
                            sink = sinks[0]
                            sources = {n["id"] for n in nodes
                                       if n.get("media_class") == "Stream/Output/Audio"}
                            direct = sum(1 for link in links
                                         if type(link.get("input_node")) is int
                                         and type(link.get("output_node")) is int
                                         and link["input_node"] == sink["id"]
                                         and link["output_node"] in sources
                                         and link.get("state") == "active")
                            graph.update(state="motu_sink_observed",
                                         motu_sink_state=sink.get("state")
                                         if sink.get("state") in ("running", "idle", "suspended",
                                                                  "error", "creating") else None,
                                         direct_playback_links=direct)
                        elif not sinks:
                            graph["state"] = "motu_sink_not_observed"
                        else:
                            graph["state"] = "motu_sink_ambiguous"

    trims = receiver.get("channel_levels_db")
    left = trims.get("front_left") if isinstance(trims, dict) else None
    right = trims.get("front_right") if isinstance(trims, dict) else None
    difference = None
    if (receiver.get("state") == "available"
            and all(type(v) in (int, float) and -12 <= v <= 12 for v in (left, right))):
        difference = round(abs(left - right), 1)
    checks = []
    state = receiver.get("state")
    if state == "disabled":
        checks.append("configure_receiver")
    elif state == "standby":
        checks.append("check_receiver_standby")
    elif state != "available":
        checks.append("check_receiver_reachability")
    elif receiver.get("muted") is True:
        checks.append("check_receiver_mute")
    if difference is not None and difference >= 3:
        checks.append("check_front_trim_difference")
    if graph["state"] == "motu_sink_not_observed":
        checks.append("check_motu_connection")
    elif graph["state"] != "motu_sink_observed":
        checks.append("check_graph_observation")
    elif graph["direct_playback_links"] == 0:
        checks.append("check_playback_route_if_playing")
    if state == "available":
        checks.append("check_selected_input")
    # These are conditional manual tests, not diagnoses or automatic effects.
    checks.extend(("swap_analog_inputs_if_one_side_silent",
                   "check_speaker_path_if_silence_stays"))
    return {"kind": "audio_speaker_diagnosis", "playback_graph": graph,
            "receiver_observed_at": receiver.get("observed_at"),
            "front_trim_difference_db": difference,
            "playback_levels": "not_measured", "acoustic_output": "not_observed",
            "fault_location": "not_established", "checks": checks}


def claim_boot_wake(state_directory: pathlib.Path, boot_id: str) -> bool:
    if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", boot_id):
        raise ReceiverError("Ungültige Boot-ID.")
    if not state_directory.is_absolute() or not state_directory.is_dir():
        raise ReceiverError("Boot-Wake benötigt ein systemd StateDirectory.")
    marker = state_directory / "pioneer-wake-boot-id"
    lock_path = state_directory / "pioneer-wake.lock"
    with lock_path.open("a", encoding="ascii") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            if marker.read_text(encoding="ascii").strip() == boot_id:
                return False
        except FileNotFoundError:
            pass
        fd, tmp = tempfile.mkstemp(prefix=".pioneer-wake-", dir=state_directory)
        try:
            with os.fdopen(fd, "w", encoding="ascii") as output:
                output.write(boot_id + "\n")
                output.flush()
                os.fsync(output.fileno())
            os.replace(tmp, marker)
            dir_fd = os.open(state_directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return True


def wake_once_at_boot(receiver, perform_action, state_directory: pathlib.Path,
                      boot_id: str, *, monotonic=time.monotonic, sleep=time.sleep) -> dict:
    if not receiver.host:
        return {"status": "disabled"}
    if not claim_boot_wake(state_directory, boot_id):
        return {"status": "already_claimed"}
    deadline = monotonic() + 45
    while monotonic() < deadline:
        observed = receiver.observe()
        if observed.get("power") is True:
            return {"status": "already_on"}
        if observed.get("state") == "standby" and observed.get("power") is False:
            # One explicit invocation. On uncertainty, do not replay this boot.
            result = perform_action({"action": "power", "target": True, "expected_power": False})
            return {"status": "verified" if result.get("status") == "verified" else "unconfirmed"}
        sleep(2)
    return {"status": "unavailable"}


class PioneerReceiver:
    def __init__(self, host: str = "", *, resolver=resolve_host, session_factory=Session,
                 power_session_factory=None):
        self.host = host.strip()
        self._resolve = resolver
        self._session = session_factory
        self._power_session = power_session_factory or (lambda address: Session(address, 23))
        self._lock = threading.Lock()

    @staticmethod
    def _base(state: str) -> dict:
        return {"kind": "audio_pioneer_state", "state": state,
                "observed_at": _time(), "acoustic_output": "not_observed",
                "power": None, "power_actions": [], "volume_code": None, "volume_db": None, "muted": None,
                "input_code": None, "input_name": None, "input_options": [],
                "input_switch_limit_code": MAX_INPUT_SWITCH_CODE,
                "mode_code": None, "mode": None,
                "mcacc": None, "channel_levels_db": {}, "mode_actions": [],
                "output_actions": [], "volume_increase_limit_code": MAX_LOCAL_INCREASE_CODE,
                "volume_step_codes": MAX_LOCAL_STEP_CODES}

    @staticmethod
    def _field(session, command, pattern, prefix):
        reply = session.request(command, pattern)
        return reply[len(prefix):] if reply is not None else None

    @staticmethod
    def _source_name(session, code: str) -> str | None:
        reply = session.request("?RGB" + code, r"RGB" + re.escape(code) + r"[01][ -~]{1,32}")
        return (reply[6:].strip() or None) if reply is not None else None

    def _read(self, address: str, *, detailed: bool = True) -> dict:
        state = self._base("partial")
        with self._session(address) as session:
            field = self._field
            power = field(session, "?P", r"PWR[01]", "PWR")
            if power is None:
                return self._base("unavailable")
            state["power"] = power == "0"
            state["power_actions"] = ["on", "off"]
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
            if state["volume_code"] is not None and state["volume_code"] > 0:
                state["volume_db"] = (state["volume_code"] - 161) / 2
            if detailed:
                memory = field(session, "?MC", r"MC[1-6]", "MC")
                state["mcacc"] = memory
                for channel, code in CHANNELS.items():
                    prefix = "CLV" + code
                    level = field(session, "?" + code + "CLV", re.escape(prefix) + r"[0-9]{2}", prefix)
                    if level is not None and 26 <= int(level) <= 74:
                        state["channel_levels_db"][channel] = int(level) * 0.5 - 25
                # Optional name discovery must not discard core observations.
                try:
                    codes = tuple(dict.fromkeys(([source] if source else []) + list(PHYSICAL_INPUT_CODES)))
                    for code in codes:
                        name = self._source_name(session, code)
                        if name is None:
                            continue
                        if code == source:
                            state["input_name"] = name
                        if code in PHYSICAL_INPUT_CODES:
                            state["input_options"].append({"code": code, "name": name})
                except (OSError, ReceiverError):
                    pass
            core = ("volume_code", "muted", "input_code", "mode_code")
            if all(state[key] is not None for key in core):
                state["state"] = "available"
                state["mode_actions"] = list(MODE_COMMANDS)
                state["output_actions"] = ["volume", "mute", "input"]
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

    def set_power(self, payload: dict) -> dict:
        if (set(payload) != {"action", "target", "expected_power"}
                or payload["action"] != "power"
                or type(payload["target"]) is not bool
                or type(payload["expected_power"]) is not bool):
            raise ReceiverError("Ungültige Receiver-Power-Aktion.")
        if not self.host:
            raise ReceiverError("Receiver-Integration ist deaktiviert.")
        if not self._lock.acquire(blocking=False):
            raise ReceiverError("Receiver-Zugriff läuft bereits.")
        try:
            address = self._resolve(self.host)
            target = payload["target"]
            # Use port 23, verified on VSX-830 in standby. Query and command
            # share the same session; do not send a blind command to an unknown device.
            before = None
            try:
                with self._power_session(address) as session:
                    # A standby receiver can answer its first power query
                    # later than the ordinary 450 ms observation budget.
                    # Keep this pre-read in the same bounded command session.
                    raw = session.request("?P", r"PWR[01]", timeout=2.0)
                    if raw is None:
                        raise ReceiverError("Receiver-Power-Zustand unbekannt.")
                    before = raw == "PWR0"
                    if before != payload["expected_power"]:
                        raise ReceiverError("Receiver-Zustand geändert; neu lesen.")
                    if before == target:
                        observed = self._base("partial" if target else "standby")
                        observed.update(power=target, power_actions=["on", "off"])
                        return {"kind": "audio_pioneer_action", "status": "verified",
                                "changed": False, "receiver": observed}
                    try:
                        session.request("PO" if target else "PF", r"PWR[01]", timeout=3.0)
                    except (OSError, ReceiverError):
                        pass
            except OSError as error:
                if before is None:
                    raise ReceiverError("Receiver-Power-Verbindung nicht verfügbar.") from error
            # Independently poll only; never send a second power command.
            for _ in range(6):
                time.sleep(0.75)
                try:
                    with self._session(address) as session:
                        raw = session.request("?P", r"PWR[01]")
                    if raw == ("PWR0" if target else "PWR1"):
                        observed = self._base("partial" if target else "standby")
                        observed.update(power=target, power_actions=["on", "off"])
                        return {"kind": "audio_pioneer_action", "status": "verified",
                                "changed": True, "receiver": observed}
                except (OSError, ReceiverError):
                    continue
            raise ReceiverError("Power-Ergebnis nicht bestätigt; neu lesen.")
        finally:
            self._lock.release()

    def set_mode(self, payload: dict) -> dict:
        if set(payload) != {"mode", "expected_mode_code", "expected_input_code", "expected_volume_code"}:
            raise ReceiverError("Ungültige Receiver-Aktion.")
        mode = payload["mode"]
        if not isinstance(mode, str) or mode not in MODE_COMMANDS:
            raise ReceiverError("Hörmodus nicht freigegeben.")
        command, target = MODE_COMMANDS[mode]
        return self._apply(payload, "mode_code", target, command, r"SR[0-9]{4}")

    def set_output(self, payload: dict) -> dict:
        if set(payload) != {"action", "target", "expected_mode_code", "expected_input_code",
                            "expected_volume_code", "expected_muted"}:
            raise ReceiverError("Ungültige Receiver-Ausgabeaktion.")
        self._validate_preimage(payload)
        if type(payload["expected_muted"]) is not bool:
            raise ReceiverError("Ungültiger Stumm-Vorzustand.")
        action, target = payload["action"], payload["target"]
        volume = payload["expected_volume_code"]
        if action == "volume":
            if (type(target) is not int or not 0 <= target <= 185
                    or abs(target - volume) > MAX_LOCAL_STEP_CODES
                    or (target > volume and target > MAX_LOCAL_INCREASE_CODE)
                    or (target > volume and payload["expected_muted"])):
                raise ReceiverError("Lautstärkeänderung außerhalb der lokalen Schrittgrenze.")
            return self._apply(payload, "volume_code", target, f"{target:03d}VL", r"VOL[0-9]{3}")
        if action == "input":
            if (not isinstance(target, str) or target not in PHYSICAL_INPUT_CODES
                    or payload["expected_muted"] is not True or volume > MAX_INPUT_SWITCH_CODE):
                raise ReceiverError("Eingangswahl nur stumm und bei begrenztem Pegel möglich.")
            return self._apply(payload, "input_code", target, target + "FN", r"FN[0-9]{2}")
        if action == "mute":
            if type(target) is not bool or (not target and volume > MAX_LOCAL_INCREASE_CODE):
                raise ReceiverError("Stumm-Aktion ungültig oder Pegel oberhalb der lokalen Freigabe.")
            return self._apply(payload, "muted", target, "MO" if target else "MF", r"MUT[01]")
        raise ReceiverError("Receiver-Ausgabeaktion nicht freigegeben.")

    @staticmethod
    def _validate_preimage(payload: dict) -> None:
        if (not isinstance(payload["expected_mode_code"], str)
                or not re.fullmatch(r"[0-9]{4}", payload["expected_mode_code"])
                or not isinstance(payload["expected_input_code"], str)
                or not re.fullmatch(r"[0-9]{2}", payload["expected_input_code"])
                or type(payload["expected_volume_code"]) is not int
                or not 0 <= payload["expected_volume_code"] <= 185):
            raise ReceiverError("Ungültiger Receiver-Vorzustand.")

    def _apply(self, payload: dict, field: str, target, command: str, pattern: str) -> dict:
        if not self.host:
            raise ReceiverError("Receiver-Integration ist deaktiviert.")
        self._validate_preimage(payload)
        keys = ("mode_code", "input_code", "volume_code", "muted")
        expected = tuple(key for key in keys if "expected_" + key in payload)
        if not self._lock.acquire(blocking=False):
            raise ReceiverError("Receiver-Zugriff läuft bereits.")
        try:
            address = self._resolve(self.host)
            before = self._read(address, detailed=False)
            if (before["state"] != "available" or before["power"] is not True
                    or any(before[k] != payload["expected_" + k] for k in expected)):
                raise ReceiverError("Receiver-Zustand geändert oder unbekannt; neu lesen.")
            if before[field] == target:
                return {"kind": "audio_pioneer_action", "status": "verified",
                        "changed": False, "receiver": before}
            if field == "input_code":
                with self._session(address) as session:
                    if self._source_name(session, target) is None:
                        raise ReceiverError("Eingang am Receiver nicht bestätigt.")
                # Recheck the preimage after the optional target query.
                fresh = self._read(address, detailed=False)
                if fresh["state"] != "available" or any(fresh[k] != before[k] for k in keys):
                    raise ReceiverError("Receiver-Zustand geändert; neu lesen.")
            # Never repeat a possibly applied write. A separate connection reads
            # authoritative state even when the acknowledgement was lost.
            try:
                with self._session(address) as session:
                    session.request(command, pattern)
            except (OSError, ReceiverError):
                pass
            time.sleep(0.25)
            try:
                after = self._read(address, detailed=False)
            except (OSError, ReceiverError) as error:
                raise ReceiverError("Receiver-Ergebnis unbekannt; neu lesen, nicht blind wiederholen.") from error
            # Input-specific modes may change; volume and mute may not.
            changed_fields = {field, "mode_code"} if field == "input_code" else {field}
            if (after["state"] != "available" or after["power"] is not True
                    or after[field] != target
                    or any(after[key] != before[key] for key in keys if key not in changed_fields)):
                raise ReceiverError("Receiver-Änderung nicht eindeutig bestätigt; neu lesen.")
            return {"kind": "audio_pioneer_action", "status": "verified",
                    "changed": True, "receiver": after}
        except OSError as error:
            raise ReceiverError("Receiver-Verbindung nicht verfügbar.") from error
        finally:
            self._lock.release()
