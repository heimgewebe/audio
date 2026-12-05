import hashlib
import contextlib
import http.client
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from html.parser import HTMLParser
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "audio_control", ROOT / "scripts" / "audio_control.py"
)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


class SurfaceParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = []
        self.routes = []
        self.route_labels = []
        self.inline_handlers = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if "id" in attributes:
            self.ids.append(attributes["id"])
        if "data-route" in attributes:
            self.routes.append(attributes["data-route"])
            self.route_labels.append(attributes.get("aria-label"))
        self.inline_handlers.extend(
            key for key in attributes if key == "style" or key.startswith("on")
        )


class StubTelemetryCollector(MODULE.LIVE_TELEMETRY.Collector):
    """A harmless collector so telemetry lifecycle tests spawn no subprocess."""

    name = "stub"
    stream_id = "stub-stream"
    label = "Stub"
    interval_seconds = 0.05

    def __init__(self):
        self.calls = 0

    def sample(self, context):
        self.calls += 1
        return {"tick": self.calls}


def stub_telemetry_hub():
    return MODULE.LIVE_TELEMETRY.TelemetryHub([StubTelemetryCollector()])


class InMemorySocket:
    def __init__(self, request):
        self.input = io.BytesIO(request)
        self.output = io.BytesIO()

    def makefile(self, mode, _buffering=None):
        if mode != "rb":
            raise AssertionError(f"unexpected socket mode: {mode}")
        return self.input

    def sendall(self, data):
        self.output.write(data)


class InMemoryServer:
    def __init__(self, controller, port=8765):
        self.controller = controller
        self.server_port = port


class FakeRunner:
    def __init__(self):
        self.calls = []
        self.doctor_calls = 0
        self.whale_active = False
        self.whale_mode = None
        self.dauersong_active = False

    def result(self, argv, payload, returncode=0):
        return MODULE.CommandResult(
            tuple(argv),
            returncode,
            json.dumps(payload),
            "",
        )

    def run(self, argv, *, timeout):
        self.calls.append((tuple(argv), timeout))
        executable = pathlib.Path(argv[0]).name
        script = pathlib.Path(argv[1]).name if len(argv) > 1 else ""
        if executable == "git":
            return MODULE.CommandResult(
                tuple(argv),
                0,
                "a" * 40 + "\n",
                "",
            )
        if script == "audio_doctor.py":
            self.doctor_calls += 1
            return self.result(
                argv,
                {
                    "schema_version": 1,
                    "kind": "audio_doctor_report",
                    "read_only_contract": True,
                    "hardware": {"motu_m2": True, "roland_fp_30x": True},
                    "device_truth": {
                        "desired": {"motu_m2": True, "roland_fp_30x": True}
                    },
                    "external_endpoints": {},
                    "graph": {
                        "default_sink": "motu-m2",
                        "default_source": "motu-m2",
                        "force_rate_hz": 48000,
                        "force_quantum_frames": 1024,
                    },
                    "warnings": [
                        {
                            "code": "high-live-quantum",
                            "severity": "medium",
                            "detail": "Stability profile.",
                        }
                    ],
                    "physical_unknowns": ["motu_phantom_48v"],
                    "command_health": [
                        {
                            "command": "wpctl status",
                            "available": True,
                            "returncode": 0,
                        }
                    ],
                },
            )
        if script == "profile_planner.py":
            profile = argv[2]
            apply_authority = next(
                item["apply_authority"]
                for item in MODULE.read_profiles()
                if item["id"] == profile
            )
            return self.result(
                argv,
                {
                    "schema_version": 1,
                    "kind": "audio_profile_plan",
                    "profile": profile,
                    "read_only": True,
                    "ready_for_laboratory_apply": False,
                    "apply_authority": apply_authority,
                    "planned_blocker": None,
                    "readiness_blockers": [],
                    "missing_hardware": [],
                    "missing_physical_facts": [],
                    "unresolved_laboratory_gates": [],
                    "proposed_changes": [],
                },
            )
        if script == "recording_product.py":
            operation = argv[2]
            if operation == "probe":
                return self.result(
                    argv,
                    {
                        "schema_version": 1,
                        "kind": "audio_recording_product_probe",
                        "status": "idle",
                        "active_session_id": None,
                        "session": None,
                        "read_only": True,
                    },
                )
            if operation == "library":
                return self.result(
                    argv,
                    {
                        "schema_version": 1,
                        "kind": "audio_recording_product_library",
                        "items": [],
                        "count": 0,
                        "active_count": 0,
                        "trashed_count": 0,
                        "skipped_invalid": 0,
                        "truncated": False,
                        "read_only": True,
                    },
                )
        if script == "audio-record" and argv[2] == "init":
            return self.result(argv, {"schema_version": 1, "status": "ready"})
        if script == "dauersong_live.py":
            operation = argv[2]
            if operation == "status":
                active = self.dauersong_active
                return self.result(
                    argv,
                    {
                        "schema_version": 1,
                        "kind": "dauersong_live_status",
                        "unit": "grabowski-dauersong.service",
                        "load_state": "loaded",
                        "active_state": "active" if active else "inactive",
                        "sub_state": "running" if active else "dead",
                        "result": "success",
                                                "main_pid": 4242 if active else 0,
                        "active": active,
                        "managed_by": "audio-control-v1",
                        "runtime_max_seconds": 21600,
                        "configured_stream_volume_percent": 100,
                        "hardening_ready": True,
                        "hardening": {
                            "managed_by": "audio-control-v1",
                            "stream_volume_percent": 100,
                            "runtime_max_seconds": 21600,
                        },
                        "stream": (
                            {
                                "found": True,
                                "indexes": [55],
                                "max_volume_percent": 100,
                                "streams": [
                                    {
                                        "index": 55,
                                        "process_id": 4243,
                                        "volume_percent": 100,
                                    }
                                ],
                            }
                            if active
                            else {
                                "found": False,
                                "indexes": [],
                                "max_volume_percent": None,
                            }
                        ),
                        "live": (
                            {
                                "updated_at_unix": 1.0,
                                "section": 3,
                                "name": "Verwandlung",
                                "cycle": 1,
                                "effective_bpm": 70.0,
                                "melody_notes": 42,
                            }
                            if active
                            else None
                        ),
                        "source_binding_ready": True,
                        "source_binding_errors": [],
                        "soundfont_ready": True,
                        "runtime_safe": True,
                    },
                )
            if operation == "start":
                self.dauersong_active = True
                return self.result(argv, {"state": "ready", "unit": "grabowski-dauersong.service"})
            if operation == "stop":
                self.dauersong_active = False
                return self.result(argv, {"state": "stopped", "unit": "grabowski-dauersong.service"})
            if operation == "recover":
                self.dauersong_active = False
                return self.result(argv, {"state": "clean", "unit": "grabowski-dauersong.service"})
        if script == "whale_live.py":
            operation = argv[2]
            if operation == "status":
                return self.result(
                    argv,
                    {
                        "unit": "audio-buckelwal-live-voice-v1.service",
                        "load_state": "loaded" if self.whale_active else "not-found",
                        "active_state": "active" if self.whale_active else "inactive",
                        "sub_state": "running" if self.whale_active else "dead",
                        "voice_mode": self.whale_mode,
                        "midi_port": "24:0" if self.whale_active else None,
                        "target": None,
                        "latency_frames": 128 if self.whale_active else None,
                        "runtime_max_seconds": 21600 if self.whale_active else None,
                    },
                )
            if operation == "start":
                self.whale_active = True
                self.whale_mode = argv[4]
                return self.result(
                    argv,
                    {"state": "ready", "voice_mode": self.whale_mode},
                )
            if operation == "mode":
                self.whale_active = True
                self.whale_mode = argv[3]
                return self.result(
                    argv,
                    {"state": "ready", "voice_mode": self.whale_mode},
                )
            if operation == "stop":
                self.whale_active = False
                return self.result(argv, {"state": "stopped"})
        raise AssertionError(f"unexpected command: {argv!r}")


class SequenceSystemdRunner:
    def __init__(self):
        self.calls = []
        self.status_calls = 0

    def run(self, argv, *, timeout):
        self.calls.append((tuple(argv), timeout))
        if argv[:3] == ["systemctl", "--user", "show"]:
            self.status_calls += 1
            if self.status_calls == 1:
                stdout = (
                    "LoadState=not-found\n"
                    "ActiveState=inactive\n"
                    "SubState=dead\n"
                    "Result=success\n"
                    "ExecMainStatus=0\n"
                    "Environment=\n"
                )
            else:
                stdout = (
                    "LoadState=loaded\n"
                    "ActiveState=active\n"
                    "SubState=running\n"
                    "Result=success\n"
                    "ExecMainStatus=0\n"
                    "Environment=AUDIO_CONTROL_HOST=127.0.0.1 "
                    "AUDIO_CONTROL_PORT=8765 "
                    "AUDIO_CONTROL_MANAGED_BY=audio-control-ui-v1\n"
                )
            return MODULE.CommandResult(tuple(argv), 0, stdout, "")
        script = pathlib.Path(argv[1]).name if len(argv) > 1 else ""
        if script == "audio-record" and argv[2] == "init":
            return MODULE.CommandResult(tuple(argv), 0, "{}", "")
        if argv[0] == "systemd-run":
            return MODULE.CommandResult(tuple(argv), 0, "", "")
        raise AssertionError(f"unexpected command: {argv!r}")


class UnconfirmedActionRunner(FakeRunner):
    def run(self, argv, *, timeout):
        script = pathlib.Path(argv[1]).name if len(argv) > 1 else ""
        if script == "whale_live.py" and argv[2] == "start":
            self.calls.append((tuple(argv), timeout))
            return self.result(
                argv,
                {"state": "ready", "voice_mode": argv[4]},
            )
        return super().run(argv, timeout=timeout)


class PartialModeFailureRunner(FakeRunner):
    def __init__(self):
        super().__init__()
        self.whale_active = True
        self.whale_mode = "realistic"

    def run(self, argv, *, timeout):
        script = pathlib.Path(argv[1]).name if len(argv) > 1 else ""
        if script == "whale_live.py" and argv[2] == "mode":
            self.calls.append((tuple(argv), timeout))
            self.whale_active = False
            self.whale_mode = None
            return self.result(
                argv,
                {"error": "Ersatzstart gescheitert."},
                returncode=1,
            )
        return super().run(argv, timeout=timeout)


class UnreadableActionReadbackRunner(FakeRunner):
    def __init__(self):
        super().__init__()
        self.fail_next_status = False

    def run(self, argv, *, timeout):
        script = pathlib.Path(argv[1]).name if len(argv) > 1 else ""
        if script == "whale_live.py" and argv[2] == "status" and self.fail_next_status:
            self.calls.append((tuple(argv), timeout))
            self.fail_next_status = False
            return self.result(
                argv,
                {"error": "Status-Readback gescheitert."},
                returncode=1,
            )
        result = super().run(argv, timeout=timeout)
        if script == "whale_live.py" and argv[2] == "start":
            self.fail_next_status = True
        return result


class MalformedWhaleStatusRunner(FakeRunner):
    def run(self, argv, *, timeout):
        script = pathlib.Path(argv[1]).name if len(argv) > 1 else ""
        if script == "whale_live.py" and argv[2] == "status":
            self.calls.append((tuple(argv), timeout))
            return self.result(argv, {"active_state": "inactive"})
        return super().run(argv, timeout=timeout)


class TransitionalWhaleStatusRunner(FakeRunner):
    def run(self, argv, *, timeout):
        result = super().run(argv, timeout=timeout)
        script = pathlib.Path(argv[1]).name if len(argv) > 1 else ""
        if script == "whale_live.py" and argv[2] == "status":
            payload = json.loads(result.stdout)
            payload.update(
                {
                    "load_state": "loaded",
                    "active_state": "activating",
                    "sub_state": "start",
                    "voice_mode": "morph",
                }
            )
            return self.result(argv, payload)
        return result


class IncompleteDoctorRunner(FakeRunner):
    def run(self, argv, *, timeout):
        executable = pathlib.Path(argv[0]).name
        script = pathlib.Path(argv[1]).name if len(argv) > 1 else ""
        if executable != "git" and script == "audio_doctor.py":
            self.calls.append((tuple(argv), timeout))
            self.doctor_calls += 1
            return self.result(
                argv,
                {
                    "schema_version": 1,
                    "kind": "audio_doctor_report",
                    "read_only_contract": True,
                },
            )
        return super().run(argv, timeout=timeout)


class StopSystemdRunner:
    def __init__(self, *, managed=True):
        self.calls = []
        self.status_calls = 0
        self.managed = managed

    def run(self, argv, *, timeout):
        self.calls.append((tuple(argv), timeout))
        if argv[:3] == ["systemctl", "--user", "show"]:
            self.status_calls += 1
            active = self.status_calls < 3
            stdout = (
                "LoadState=loaded\n"
                f"ActiveState={'active' if active else 'inactive'}\n"
                f"SubState={'running' if active else 'dead'}\n"
                "Result=success\n"
                "ExecMainStatus=0\n"
                "Environment=AUDIO_CONTROL_HOST=127.0.0.1 "
                "AUDIO_CONTROL_PORT=8765"
                + (
                    " AUDIO_CONTROL_MANAGED_BY=audio-control-ui-v1"
                    if self.managed
                    else ""
                )
                + "\n"
            )
            return MODULE.CommandResult(tuple(argv), 0, stdout, "")
        if argv[:3] == ["systemctl", "--user", "stop"]:
            return MODULE.CommandResult(tuple(argv), 0, "", "")
        raise AssertionError(f"unexpected command: {argv!r}")


class MismatchedSystemdRunner(SequenceSystemdRunner):
    def run(self, argv, *, timeout):
        result = super().run(argv, timeout=timeout)
        if argv[:3] == ["systemctl", "--user", "show"] and self.status_calls > 1:
            return MODULE.CommandResult(
                result.argv,
                result.returncode,
                result.stdout.replace(
                    "AUDIO_CONTROL_PORT=8765", "AUDIO_CONTROL_PORT=9999"
                ),
                result.stderr,
            )
        return result


def operating_mode_doctor(
    *,
    motu=True,
    sink="motu-m2",
    rate=48000,
    quantum=1024,
    qconnect="connected",
    qconnect_session=True,
    qbzd_status="available",
    qobuz_ready=True,
    playing=False,
    track_native=False,
    playback_observed=True,
    playback_snapshot_consistent=True,
    playback_owner=None,
    qconnect_device_name="Heim-PC · MOTU M2",
):
    return {
        "warnings": [],
        "physical_unknowns": [],
        "hardware": {"motu_m2": motu, "roland_fp_30x": True},
        "device_truth": {"desired": {"motu_m2": True, "roland_fp_30x": True}},
        "graph": {
            "default_sink": sink,
            "default_source": "motu-m2",
            "force_rate_hz": rate,
            "force_quantum_frames": quantum,
        },
        "streaming_sources": {
            "qobuz": {
                "selected_reference_provider": "qbzd-qconnect" if qobuz_ready else None,
                "reference_provider_ready": qobuz_ready,
                "track_native_proven": track_native,
                "rate_proof_state": (
                    "verified-current-track"
                    if track_native
                    else "ready-awaiting-playback"
                    if qobuz_ready
                    else "blocked"
                ),
                "motu_hardware_playback": {
                    "observed": playback_observed,
                    "snapshot_consistent": playback_snapshot_consistent,
                    "open": playing,
                    "pcm_state": "RUNNING" if playing else "CLOSED",
                    "owner_class": (
                        playback_owner
                        if playback_owner is not None
                        else "qbzd"
                        if playing
                        else "unknown"
                    ),
                    "rate_hz": 96000 if playing else None,
                },
                "qbzd": {
                    "status": qbzd_status,
                    "qconnect": {
                        "state": qconnect,
                        "session_active": qconnect_session,
                        "device_name": qconnect_device_name,
                    },
                },
            }
        },
        "external_endpoints": {
            "pioneer_vsx_830_k": {
                "software_observed": False,
                "physical_connection": None,
            },
            "transmitter_1mii_b03_pro": {
                "software_observed": False,
                "physical_connection": None,
            },
        },
        "command_health": [],
        "read_only_contract": True,
    }


class AudioControlTests(unittest.TestCase):
    def controller(self, runner=None):
        return MODULE.AudioControl(
            runner=runner or FakeRunner(),
            action_token="test-token",
            cache_seconds=4,
            clock=lambda: 100.0,
        )

    def test_snapshot_projects_qobuz_diagnostics_without_raw_provider_fields(self):
        controller = self.controller()
        doctor = operating_mode_doctor(playing=True, track_native=True)
        qobuz = doctor["streaming_sources"]["qobuz"]
        qobuz["qbzd"]["account_id"] = "private-account-marker"
        qobuz["qbzd"]["qconnect"]["device_name"] = "private-device-marker"
        qobuz["motu_hardware_playback"]["owner_pid"] = 123456
        with mock.patch.object(controller, "_doctor", return_value=("ok", doctor, None)):
            snapshot = controller.snapshot(refresh=True)
        diagnostics = snapshot["doctor"]["streaming_sources"]["qobuz"]
        self.assertEqual(diagnostics["selected_reference_provider"], "qbzd-qconnect")
        self.assertTrue(diagnostics["reference_provider_ready"])
        self.assertTrue(diagnostics["track_native_proven"])
        self.assertEqual(diagnostics["rate_proof_state"], "verified-current-track")
        self.assertEqual(diagnostics["motu_hardware_playback"]["pcm_state"], "RUNNING")
        self.assertEqual(diagnostics["motu_hardware_playback"]["owner_class"], "qbzd")
        self.assertEqual(diagnostics["qbzd"], {"status": "available"})
        self.assertNotIn("owner_pid", diagnostics["motu_hardware_playback"])
        self.assertNotIn("private-", json.dumps(diagnostics))

    def test_qobuz_diagnostics_distinguish_provider_absence_from_pcm_unknown(self):
        doctor = operating_mode_doctor(
            motu=False, qobuz_ready=False, qbzd_status="api-unavailable",
            playback_observed=False, qconnect=None, qconnect_session=False,
        )
        result = MODULE.qobuz_browser_diagnostics(doctor)["qobuz"]
        self.assertEqual(result["qbzd"]["status"], "api-unavailable")
        self.assertFalse(result["reference_provider_ready"])
        self.assertFalse(result["track_native_proven"])
        self.assertIsNone(result["motu_hardware_playback"]["open"])
        self.assertIsNone(result["selected_reference_provider"])

    def test_qobuz_diagnostics_do_not_forward_unrecognized_values(self):
        doctor = operating_mode_doctor(playing=True, track_native=True)
        raw = doctor["streaming_sources"]["qobuz"]
        raw["qbzd"]["status"] = "private-status"
        raw["rate_proof_state"] = "verified-current-track"
        raw["motu_hardware_playback"]["owner_class"] = "private-owner"
        raw["motu_hardware_playback"]["pcm_state"] = "private-pcm"
        result = MODULE.qobuz_browser_diagnostics(doctor)["qobuz"]
        self.assertEqual(result["qbzd"]["status"], "not-observed")
        self.assertEqual(result["rate_proof_state"], "blocked")
        self.assertFalse(result["track_native_proven"])
        self.assertIsNone(result["motu_hardware_playback"]["owner_class"])
        self.assertNotIn("private-", json.dumps(result))

    def test_release_marker_preserves_archived_commit_identity(self):
        commit = "b" * 40
        with tempfile.TemporaryDirectory() as directory:
            marker = pathlib.Path(directory) / ".audio-control-release.json"
            marker.write_text(json.dumps({"commit": commit}), encoding="utf-8")
            runner = mock.Mock()
            with mock.patch.object(MODULE, "RELEASE_MARKER", marker):
                self.assertEqual(MODULE.current_revision(runner), commit)
            runner.run.assert_not_called()

    def test_invalid_release_marker_fails_closed_without_git_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = pathlib.Path(directory) / ".audio-control-release.json"
            marker.write_text(json.dumps({"commit": "NOT-A-COMMIT"}), encoding="utf-8")
            runner = mock.Mock()
            with mock.patch.object(MODULE, "RELEASE_MARKER", marker):
                self.assertEqual(MODULE.current_revision(runner), "unavailable")
            runner.run.assert_not_called()

    def test_snapshot_keeps_backend_authority_and_fail_closed_capabilities(self):
        controller = self.controller()
        snapshot = controller.snapshot(refresh=True)
        self.assertEqual(snapshot["kind"], "audio_control_snapshot")
        self.assertEqual(snapshot["service"]["authority"], "local-backend")
        self.assertFalse(snapshot["service"]["browser_audio_authority"])
        self.assertEqual(snapshot["service"]["action_token"], "test-token")
        self.assertEqual(snapshot["repository"]["runtime_head"], "a" * 40)
        self.assertEqual(
            snapshot["repository"]["spec_base_revision"],
            MODULE.SPEC_BASE_REVISION,
        )
        self.assertFalse(snapshot["capabilities"]["profile_apply"])
        self.assertTrue(snapshot["capabilities"]["recording_control"])
        self.assertTrue(snapshot["capabilities"]["dauersong_control"])
        self.assertEqual(snapshot["recording"]["status"], "idle")
        self.assertEqual(snapshot["recording"]["contract"]["profile"], "voice-recording")
        self.assertEqual(snapshot["recording"]["contract"]["source"]["kind"], "motu-voice")
        self.assertEqual(snapshot["recording"]["contract"]["monitoring"]["mode"], "hardware-direct")
        recording_modes = {
            mode["id"]: mode for mode in snapshot["recording"]["modes"]
        }
        self.assertEqual(recording_modes["voice"]["label"], "Nur Gesang")
        self.assertEqual(recording_modes["piano-vocal"]["label"], "Klavier + Gesang")
        self.assertTrue(recording_modes["voice"]["actionable"])
        self.assertFalse(recording_modes["piano-vocal"]["actionable"])
        self.assertEqual(
            recording_modes["piano-vocal"]["blocker"],
            "exact-midi-gate-requires-plan",
        )
        self.assertEqual(snapshot["dauersong"]["status"], "ok")
        self.assertTrue(snapshot["dauersong"]["actionable"])
        self.assertFalse(snapshot["dauersong"]["service"]["active"])
        self.assertFalse(snapshot["summary"]["active_dauersong"])
        self.assertEqual(len(snapshot["profiles"]), 10)
        self.assertFalse(snapshot["summary"]["active_whale"])
        self.assertEqual(snapshot["whale"]["contract"]["default_mode"], "morph")
        self.assertEqual(snapshot["whale"]["contract"]["keyboard"]["key_count"], 88)
        self.assertEqual(
            snapshot["whale"]["contract"]["keyboard"]["midi_note_range"],
            [21, 108],
        )
        self.assertEqual(
            {mode["id"] for mode in snapshot["whale"]["contract"]["modes"]},
            {"morph", "organic", "realistic", "ufo"},
        )

        self.assertEqual(snapshot["deployment"]["status"], "source-checkout")
        self.assertFalse(snapshot["deployment"]["automatic"])
        self.assertEqual(snapshot["summary"]["runtime_state"], "healthy")
        self.assertEqual(snapshot["summary"]["profile_state_counts"]["planned"], 1)
        profiles = {profile["id"]: profile for profile in snapshot["profiles"]}
        self.assertEqual(profiles["desktop-mixed"]["dashboard_state"], "plan-ready")
        self.assertEqual(profiles["voice-recording"]["dashboard_state"], "onsite")
        self.assertEqual(profiles["production"]["dashboard_state"], "planned")

    def test_operating_mode_model_keeps_truth_axes_orthogonal(self):
        configuration = MODULE.default_operating_mode_configuration()
        doctor = operating_mode_doctor(qobuz_ready=True, playing=False, track_native=False)
        projection = MODULE.project_operating_modes(
            configuration, doctor_status="ok", doctor=doctor
        )
        self.assertEqual(projection["state"], "ready")
        self.assertEqual(projection["configured"]["mode"], "desktop-listening")
        self.assertEqual(projection["observed"]["mode"], "desktop-listening")
        self.assertTrue(projection["physical"]["motu_m2"])
        self.assertTrue(projection["executable"]["qobuz-reference"]["allowed"])
        self.assertFalse(projection["truth_boundary"]["track_native_proven"])
        self.assertIsNone(projection["truth_boundary"]["track_sample_rate_hz"])
        self.assertEqual(
            {mode["id"] for mode in projection["modes"]},
            {"desktop-listening", "qobuz-reference", "recording", "performance"},
        )

    def test_qobuz_projection_separates_connect_readiness_from_renderer_handoff(self):
        doctor = operating_mode_doctor(
            qobuz_ready=True,
            playing=True,
            playback_owner="pipewire",
            track_native=False,
        )
        qobuz = MODULE._qobuz_projection(doctor)
        self.assertTrue(qobuz["reference_ready"])
        self.assertFalse(qobuz["current_qbzd_playback"])
        self.assertEqual(qobuz["motu_playback_owner"], "pipewire")
        self.assertEqual(qobuz["renderer_handoff_state"], "peer-playback-observed")
        self.assertTrue(qobuz["renderer_handoff_required"])
        self.assertEqual(qobuz["qconnect_device_name"], "Heim-PC · MOTU M2")

        configuration = MODULE.default_operating_mode_configuration()
        configuration["configured_mode"] = "qobuz-reference"
        projection = MODULE.project_operating_modes(
            configuration, doctor_status="ok", doctor=doctor
        )
        modes = {mode["id"]: mode for mode in projection["modes"]}
        self.assertEqual(projection["state"], "ready")
        self.assertEqual(projection["observed"]["mode"], "desktop-listening")
        self.assertEqual(
            projection["observed"]["qobuz_renderer_handoff_state"],
            "peer-playback-observed",
        )
        self.assertEqual(modes["qobuz-reference"]["state"], "ready")
        self.assertTrue(modes["qobuz-reference"]["activation"]["handoff_required"])
        self.assertEqual(
            modes["qobuz-reference"]["activation"]["authority"],
            "motu-hardware-playback-owner-v1",
        )
        self.assertTrue(projection["executable"]["qobuz-reference"]["allowed"])

    def test_qobuz_projection_confirms_direct_activation_only_for_qbzd_owned_pcm(self):
        projection = MODULE.project_operating_modes(
            MODULE.default_operating_mode_configuration(),
            doctor_status="ok",
            doctor=operating_mode_doctor(qobuz_ready=True, playing=True),
        )
        qobuz_mode = next(
            mode for mode in projection["modes"] if mode["id"] == "qobuz-reference"
        )
        self.assertEqual(qobuz_mode["activation"]["state"], "direct-playback-confirmed")
        self.assertFalse(qobuz_mode["activation"]["handoff_required"])
        self.assertEqual(qobuz_mode["activation"]["motu_playback_owner"], "qbzd")

    def test_qobuz_projection_fails_closed_when_motu_is_absent_even_if_qbzd_is_stale_ready(self):
        doctor = operating_mode_doctor(
            motu=False, qobuz_ready=True, playing=True, track_native=True
        )
        qobuz = MODULE._qobuz_projection(doctor)
        self.assertFalse(qobuz["reference_ready"])
        self.assertFalse(qobuz["current_qbzd_playback"])
        self.assertFalse(qobuz["track_native_proven"])
        self.assertEqual(qobuz["rate_proof_state"], "motu-not-observed")

        projection = MODULE.project_operating_modes(
            MODULE.default_operating_mode_configuration(),
            doctor_status="ok",
            doctor=doctor,
        )
        qobuz_mode = next(
            mode for mode in projection["modes"] if mode["id"] == "qobuz-reference"
        )
        self.assertEqual(qobuz_mode["state"], "blocked")
        self.assertEqual(qobuz_mode["reason"], "motu-not-observed")
        self.assertEqual(qobuz_mode["quality"]["rate_proof_state"], "motu-not-observed")
        self.assertEqual(qobuz_mode["qconnect"]["state"], "connected")
        self.assertTrue(qobuz_mode["qconnect"]["session_active"])
        self.assertFalse(projection["executable"]["qobuz-reference"]["allowed"])

    def test_qobuz_projection_fails_closed_when_adjacent_motu_observation_is_absent(self):
        doctor = operating_mode_doctor(
            motu=True,
            qobuz_ready=True,
            playing=True,
            track_native=True,
            playback_observed=False,
        )
        qobuz = MODULE._qobuz_projection(doctor)
        self.assertTrue(doctor["hardware"]["motu_m2"])
        self.assertFalse(qobuz["motu_reference_present"])
        self.assertFalse(qobuz["reference_ready"])
        self.assertFalse(qobuz["current_qbzd_playback"])
        self.assertFalse(qobuz["track_native_proven"])
        self.assertEqual(qobuz["rate_proof_state"], "motu-not-observed")

        projection = MODULE.project_operating_modes(
            MODULE.default_operating_mode_configuration(),
            doctor_status="ok",
            doctor=doctor,
        )
        qobuz_mode = next(
            mode for mode in projection["modes"] if mode["id"] == "qobuz-reference"
        )
        desktop_mode = next(
            mode for mode in projection["modes"] if mode["id"] == "desktop-listening"
        )
        self.assertTrue(projection["physical"]["motu_m2"])
        self.assertIsNone(projection["observed"]["mode"])
        self.assertEqual(desktop_mode["state"], "blocked")
        self.assertEqual(desktop_mode["reason"], "motu-not-observed")
        self.assertFalse(projection["executable"]["desktop-listening"]["allowed"])
        self.assertFalse(
            MODULE.operating_mode_target_ready("desktop-listening", "ok", doctor)
        )
        self.assertEqual(qobuz_mode["state"], "blocked")
        self.assertEqual(qobuz_mode["reason"], "motu-not-observed")
        self.assertEqual(qobuz_mode["quality"]["rate_proof_state"], "motu-not-observed")
        self.assertEqual(qobuz_mode["qconnect"]["state"], "connected")
        self.assertTrue(qobuz_mode["qconnect"]["session_active"])
        self.assertFalse(projection["executable"]["qobuz-reference"]["allowed"])

    def test_qobuz_and_desktop_fail_closed_when_adjacent_motu_snapshot_is_inconsistent(self):
        doctor = operating_mode_doctor(
            motu=True,
            qobuz_ready=True,
            playing=True,
            track_native=True,
            playback_observed=True,
            playback_snapshot_consistent=False,
        )
        qobuz = MODULE._qobuz_projection(doctor)
        self.assertTrue(doctor["hardware"]["motu_m2"])
        self.assertTrue(
            doctor["streaming_sources"]["qobuz"]["motu_hardware_playback"]["observed"]
        )
        self.assertFalse(
            doctor["streaming_sources"]["qobuz"]["motu_hardware_playback"][
                "snapshot_consistent"
            ]
        )
        self.assertFalse(qobuz["motu_reference_present"])
        self.assertFalse(qobuz["reference_ready"])
        self.assertFalse(qobuz["current_qbzd_playback"])
        self.assertFalse(qobuz["track_native_proven"])
        self.assertEqual(qobuz["rate_proof_state"], "motu-not-observed")

        projection = MODULE.project_operating_modes(
            MODULE.default_operating_mode_configuration(),
            doctor_status="ok",
            doctor=doctor,
        )
        modes = {mode["id"]: mode for mode in projection["modes"]}
        self.assertIsNone(projection["observed"]["mode"])
        self.assertTrue(projection["physical"]["motu_m2"])
        self.assertEqual(modes["desktop-listening"]["state"], "blocked")
        self.assertEqual(modes["desktop-listening"]["reason"], "motu-not-observed")
        self.assertEqual(modes["qobuz-reference"]["state"], "blocked")
        self.assertEqual(modes["qobuz-reference"]["reason"], "motu-not-observed")
        self.assertFalse(projection["executable"]["desktop-listening"]["allowed"])
        self.assertFalse(projection["executable"]["qobuz-reference"]["allowed"])
        self.assertFalse(
            MODULE.operating_mode_target_ready("desktop-listening", "ok", doctor)
        )
        self.assertFalse(
            MODULE.operating_mode_target_ready("qobuz-reference", "ok", doctor)
        )

    def test_recording_mode_projects_recorder_authority_without_second_mode_action(self):
        projection = MODULE.project_operating_modes(
            MODULE.default_operating_mode_configuration(),
            doctor_status="ok",
            doctor=operating_mode_doctor(),
            recording_status="ok",
            recording={"status": "idle", "session": None},
        )
        recording = next(mode for mode in projection["modes"] if mode["id"] == "recording")
        self.assertEqual(recording["state"], "attention")
        self.assertEqual(recording["reason"], "recording-preflight-required")
        self.assertEqual(recording["activity"], "idle")
        self.assertTrue(projection["executable"]["recording"]["allowed"])
        self.assertEqual(
            projection["executable"]["recording"]["authority"],
            "recorder-plan-hash-and-current-readback",
        )
        self.assertFalse(MODULE.OPERATING_MODES["recording"]["actionable"])
        self.assertEqual(projection["observed"]["mode"], "desktop-listening")

    def test_performance_mode_projects_existing_whale_authority_without_second_mode_action(self):
        projection = MODULE.project_operating_modes(
            MODULE.default_operating_mode_configuration(),
            doctor_status="ok",
            doctor=operating_mode_doctor(),
            whale_status="ok",
            whale={
                "active": True,
                "voice_mode": "morph",
                "latency_frames": 128,
                "midi_port": "Roland FP-30X MIDI 1",
            },
        )
        performance = next(
            mode for mode in projection["modes"] if mode["id"] == "performance"
        )
        self.assertEqual(performance["state"], "ready")
        self.assertIsNone(performance["reason"])
        self.assertEqual(performance["activity"], "playing")
        self.assertEqual(performance["quality"]["voice_mode"], "morph")
        self.assertEqual(performance["quality"]["latency_frames"], 128)
        self.assertTrue(performance["quality"]["midi_source_bound"])
        self.assertEqual(projection["observed"]["mode"], "performance")
        self.assertEqual(projection["observed"]["signal_state"], "playing")
        self.assertEqual(
            projection["active_signal_path"]["nodes"],
            ["Roland FP-30X", "Buckelwal Live"],
        )
        self.assertTrue(projection["physical"]["roland_fp_30x"])
        self.assertTrue(projection["executable"]["performance"]["allowed"])
        self.assertEqual(
            projection["executable"]["performance"]["authority"],
            "whale-actions-and-current-readback",
        )
        self.assertFalse(MODULE.OPERATING_MODES["performance"]["actionable"])

    def test_performance_mode_is_attention_when_roland_is_present_but_whale_is_idle(self):
        projection = MODULE.project_operating_modes(
            MODULE.default_operating_mode_configuration(),
            doctor_status="ok",
            doctor=operating_mode_doctor(),
            whale_status="ok",
            whale={"active": False, "voice_mode": "morph", "midi_port": None},
        )
        performance = next(
            mode for mode in projection["modes"] if mode["id"] == "performance"
        )
        self.assertEqual(performance["state"], "attention")
        self.assertEqual(performance["reason"], "performance-start-required")
        self.assertEqual(performance["activity"], "idle")
        self.assertTrue(projection["executable"]["performance"]["allowed"])
        self.assertEqual(projection["observed"]["mode"], "desktop-listening")

    def test_performance_mode_fails_closed_for_missing_roland_or_whale_readback(self):
        doctor = operating_mode_doctor()
        doctor["hardware"]["roland_fp_30x"] = False
        missing_roland = MODULE.project_operating_modes(
            MODULE.default_operating_mode_configuration(),
            doctor_status="ok",
            doctor=doctor,
            whale_status="ok",
            whale={"active": False},
        )
        performance = next(
            mode for mode in missing_roland["modes"] if mode["id"] == "performance"
        )
        self.assertEqual(performance["state"], "blocked")
        self.assertEqual(performance["reason"], "roland-not-observed")
        self.assertFalse(missing_roland["executable"]["performance"]["allowed"])

        stale_active_whale = MODULE.project_operating_modes(
            MODULE.default_operating_mode_configuration(),
            doctor_status="ok",
            doctor=doctor,
            whale_status="ok",
            whale={"active": True, "voice_mode": "morph", "midi_port": "24:0"},
        )
        performance = next(
            mode for mode in stale_active_whale["modes"] if mode["id"] == "performance"
        )
        self.assertEqual(performance["state"], "blocked")
        self.assertEqual(performance["activity"], "runtime-active-blocked")
        self.assertNotEqual(stale_active_whale["observed"]["mode"], "performance")
        self.assertNotEqual(stale_active_whale["observed"]["signal_state"], "playing")

        unbound_active_whale = MODULE.project_operating_modes(
            MODULE.default_operating_mode_configuration(),
            doctor_status="ok",
            doctor=operating_mode_doctor(),
            whale_status="ok",
            whale={"active": True, "voice_mode": "morph", "midi_port": None},
        )
        performance = next(
            mode for mode in unbound_active_whale["modes"] if mode["id"] == "performance"
        )
        self.assertEqual(performance["state"], "blocked")
        self.assertEqual(performance["reason"], "performance-midi-source-unbound")
        self.assertEqual(performance["activity"], "runtime-active-blocked")
        self.assertFalse(performance["quality"]["midi_source_bound"])
        self.assertNotEqual(unbound_active_whale["observed"]["mode"], "performance")

        unavailable_whale = MODULE.project_operating_modes(
            MODULE.default_operating_mode_configuration(),
            doctor_status="ok",
            doctor=operating_mode_doctor(),
            whale_status="unavailable",
            whale={},
        )
        performance = next(
            mode for mode in unavailable_whale["modes"] if mode["id"] == "performance"
        )
        self.assertEqual(performance["state"], "blocked")
        self.assertEqual(performance["reason"], "whale-unavailable")
        self.assertFalse(unavailable_whale["executable"]["performance"]["allowed"])

    def test_running_recording_precedes_active_performance_in_observed_mode(self):
        projection = MODULE.project_operating_modes(
            MODULE.default_operating_mode_configuration(),
            doctor_status="ok",
            doctor=operating_mode_doctor(),
            recording_status="ok",
            recording={
                "status": "running",
                "session": {
                    "active": True,
                    "capture": {"sample_rate_hz": 48_000, "channels": 2},
                    "source": {"bound": True},
                    "recovery_required": False,
                },
            },
            whale_status="ok",
            whale={"active": True, "voice_mode": "morph", "midi_port": "24:0"},
        )
        self.assertEqual(projection["observed"]["mode"], "recording")
        self.assertEqual(projection["active_signal_path"]["nodes"], ["RØDE NT1-A", "MOTU M2", "Recorder"])
        performance = next(
            mode for mode in projection["modes"] if mode["id"] == "performance"
        )
        self.assertEqual(performance["state"], "ready")
        self.assertEqual(performance["activity"], "playing")

    def test_running_recording_becomes_observed_mode_with_bound_capture_truth(self):
        projection = MODULE.project_operating_modes(
            MODULE.default_operating_mode_configuration(),
            doctor_status="ok",
            doctor=operating_mode_doctor(),
            recording_status="ok",
            recording={
                "status": "running",
                "session": {
                    "active": True,
                    "capture": {"sample_rate_hz": 48_000, "channels": 2},
                    "source": {"bound": True, "identity_sha256": "a" * 64},
                    "recovery_required": False,
                },
            },
        )
        recording = next(mode for mode in projection["modes"] if mode["id"] == "recording")
        self.assertEqual(recording["state"], "ready")
        self.assertEqual(recording["activity"], "recording")
        self.assertEqual(recording["quality"]["sample_rate_hz"], 48_000)
        self.assertEqual(recording["quality"]["channels"], 2)
        self.assertTrue(recording["quality"]["source_bound"])
        self.assertEqual(projection["observed"]["mode"], "recording")
        self.assertEqual(projection["observed"]["signal_state"], "recording")
        self.assertEqual(projection["active_signal_path"]["nodes"], ["RØDE NT1-A", "MOTU M2", "Recorder"])

    def test_recording_recovery_projects_recovering_without_claiming_ready(self):
        projection = MODULE.project_operating_modes(
            MODULE.default_operating_mode_configuration(),
            doctor_status="ok",
            doctor=operating_mode_doctor(),
            recording_status="ok",
            recording={
                "status": "recovery-required",
                "session": {"active": False, "recovery_required": True},
            },
        )
        recording = next(mode for mode in projection["modes"] if mode["id"] == "recording")
        self.assertEqual(recording["state"], "recovering")
        self.assertEqual(recording["reason"], "recording-recovery-required")
        self.assertEqual(recording["activity"], "idle")
        self.assertEqual(projection["observed"]["mode"], "desktop-listening")

    def test_persisted_transition_projects_explicit_transitioning_state(self):
        configuration = {
            "schema_version": 1,
            "kind": "audio_operating_mode_configuration",
            "configured_mode": "qobuz-reference",
            "transition": {
                "request_id": "transitioning-mode-0001",
                "from_mode": "qobuz-reference",
                "target_mode": "desktop-listening",
                "state": "transitioning",
                "effect_started": False,
                "reason": None,
            },
            "last_request": None,
            "updated_at": "2026-08-23T12:00:00+00:00",
        }
        projection = MODULE.project_operating_modes(
            MODULE.validate_operating_mode_configuration(configuration),
            doctor_status="ok",
            doctor=operating_mode_doctor(sink="spdif"),
        )
        self.assertEqual(projection["state"], "transitioning")
        self.assertEqual(
            projection["configured"]["transition"]["target_mode"],
            "desktop-listening",
        )

    def test_operating_mode_receipt_is_private_and_rejects_symlink_paths(self):
        configuration = {
            "schema_version": 1,
            "kind": "audio_operating_mode_configuration",
            "configured_mode": "desktop-listening",
            "transition": None,
            "last_request": None,
            "updated_at": "2026-08-23T12:00:00+00:00",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            path = root / "mode.json"
            MODULE.write_operating_mode_configuration(path, configuration)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            target = root / "target.json"
            target.write_text("unchanged", encoding="utf-8")
            alias = root / "alias.json"
            alias.symlink_to(target)
            with self.assertRaises(MODULE.ControlError):
                MODULE.read_operating_mode_configuration(alias)
            with self.assertRaises(MODULE.ControlError):
                MODULE.write_operating_mode_configuration(alias, configuration)
            self.assertEqual(target.read_text(encoding="utf-8"), "unchanged")

    def test_desktop_to_qobuz_binds_ready_qbzd_without_audio_effect(self):
        with tempfile.TemporaryDirectory() as directory:
            controller = self.controller()
            controller.operating_mode_state_path = pathlib.Path(directory) / "mode.json"
            doctor = operating_mode_doctor(qobuz_ready=True)
            with (
                mock.patch.object(controller, "_doctor", return_value=("ok", doctor, None)),
                mock.patch.object(controller, "_apply_desktop_operating_mode") as apply,
            ):
                result = controller.perform_operating_mode_transition(
                    {
                        "request_id": "desktop-to-qobuz-0001",
                        "target_mode": "qobuz-reference",
                    }
                )
        apply.assert_not_called()
        self.assertEqual(result["status"], "ready")
        self.assertTrue(result["configuration_changed"])
        self.assertFalse(result["audio_mutated"])
        self.assertEqual(
            result["snapshot"]["operating_mode"]["configured"]["mode"],
            "qobuz-reference",
        )
        self.assertFalse(
            result["snapshot"]["operating_mode"]["truth_boundary"][
                "track_native_proven"
            ]
        )

    def test_qobuz_to_desktop_uses_existing_profile_transition_and_readback(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "mode.json"
            MODULE.write_operating_mode_configuration(
                path,
                {
                    "schema_version": 1,
                    "kind": "audio_operating_mode_configuration",
                    "configured_mode": "qobuz-reference",
                    "transition": None,
                    "last_request": None,
                    "updated_at": "2026-08-23T12:00:00+00:00",
                },
            )
            controller = self.controller()
            controller.operating_mode_state_path = path
            live = {"doctor": operating_mode_doctor(sink="spdif", qobuz_ready=True)}

            def apply_desktop():
                live["doctor"] = operating_mode_doctor(qobuz_ready=True)
                return {"status": "applied", "mutated": True}

            with (
                mock.patch.object(
                    controller,
                    "_doctor",
                    side_effect=lambda: ("ok", live["doctor"], None),
                ),
                mock.patch.object(
                    controller,
                    "_apply_desktop_operating_mode",
                    side_effect=apply_desktop,
                ) as apply,
            ):
                result = controller.perform_operating_mode_transition(
                    {
                        "request_id": "qobuz-to-desktop-0001",
                        "target_mode": "desktop-listening",
                    }
                )
        apply.assert_called_once_with()
        self.assertTrue(result["audio_mutated"])
        self.assertEqual(result["operating_mode"]["state"], "ready")
        self.assertEqual(
            result["operating_mode"]["configured"]["mode"], "desktop-listening"
        )

    def test_desktop_transition_journal_uses_the_canonical_transition_default(self):
        with tempfile.TemporaryDirectory() as directory:
            controller = self.controller()
            state_path = pathlib.Path(directory) / "operating-mode-v1.json"
            controller.operating_mode_state_path = state_path
            transition = mock.Mock()
            transition.TransitionError = RuntimeError
            transition.PLANNER.PHYSICAL.DEFAULT_STATE = pathlib.Path("physical.json")
            transition.PLANNER.LABORATORY.DEFAULT_STATE = pathlib.Path("gates.json")
            transition.build_plan.return_value = {"plan_sha256": "a" * 64}
            transition.apply_plan.return_value = {
                "status": "applied",
                "mutated": True,
            }
            with mock.patch.object(
                MODULE, "load_profile_transition", return_value=transition
            ):
                result = controller._apply_desktop_operating_mode()

        self.assertTrue(result["mutated"])
        transition.apply_plan.assert_called_once_with(
            "desktop-mixed",
            "a" * 64,
            pathlib.Path("physical.json"),
            pathlib.Path("gates.json"),
            transition.DEFAULT_STATE_ROOT,
        )

    def test_missing_motu_blocks_mode_transition_before_any_effect(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "mode.json"
            controller = self.controller()
            controller.operating_mode_state_path = path
            doctor = operating_mode_doctor(motu=False, qobuz_ready=False)
            with (
                mock.patch.object(controller, "_doctor", return_value=("ok", doctor, None)),
                mock.patch.object(controller, "_apply_desktop_operating_mode") as apply,
            ):
                with self.assertRaisesRegex(
                    MODULE.OperatingModeError, "MOTU M2 ist aktuell nicht physisch"
                ) as caught:
                    controller.perform_operating_mode_transition(
                        {
                            "request_id": "missing-motu-mode-0001",
                            "target_mode": "desktop-listening",
                        }
                    )
        self.assertEqual(caught.exception.code, "operating_mode_physical_blocked")
        apply.assert_not_called()
        self.assertFalse(path.exists())

    def test_adjacent_motu_loss_blocks_desktop_transition_before_any_effect(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "mode.json"
            controller = self.controller()
            controller.operating_mode_state_path = path
            doctor = operating_mode_doctor(
                motu=True,
                sink="motu-m2",
                playback_observed=False,
            )
            with (
                mock.patch.object(controller, "_doctor", return_value=("ok", doctor, None)),
                mock.patch.object(controller, "_apply_desktop_operating_mode") as apply,
            ):
                with self.assertRaises(MODULE.OperatingModeError) as caught:
                    controller.perform_operating_mode_transition(
                        {
                            "request_id": "adjacent-motu-loss-mode-0001",
                            "target_mode": "desktop-listening",
                        }
                    )
        self.assertEqual(caught.exception.code, "operating_mode_physical_blocked")
        apply.assert_not_called()
        self.assertFalse(path.exists())

    def test_inconsistent_adjacent_motu_snapshot_blocks_desktop_transition_before_any_effect(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "mode.json"
            controller = self.controller()
            controller.operating_mode_state_path = path
            doctor = operating_mode_doctor(
                motu=True,
                sink="motu-m2",
                playback_observed=True,
                playback_snapshot_consistent=False,
            )
            with (
                mock.patch.object(controller, "_doctor", return_value=("ok", doctor, None)),
                mock.patch.object(controller, "_apply_desktop_operating_mode") as apply,
            ):
                with self.assertRaises(MODULE.OperatingModeError) as caught:
                    controller.perform_operating_mode_transition(
                        {
                            "request_id": "inconsistent-adjacent-motu-mode-0001",
                            "target_mode": "desktop-listening",
                        }
                    )
        self.assertEqual(caught.exception.code, "operating_mode_physical_blocked")
        apply.assert_not_called()
        self.assertFalse(path.exists())

    def test_running_qbzd_pcm_blocks_desktop_before_any_effect(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "mode.json"
            controller = self.controller()
            controller.operating_mode_state_path = path
            doctor = operating_mode_doctor(playing=True, track_native=True)
            with (
                mock.patch.object(controller, "_doctor", return_value=("ok", doctor, None)),
                mock.patch.object(controller, "_apply_desktop_operating_mode") as apply,
            ):
                with self.assertRaises(MODULE.OperatingModeError) as caught:
                    controller.perform_operating_mode_transition(
                        {
                            "request_id": "qbzd-playing-mode-0001",
                            "target_mode": "desktop-listening",
                        }
                    )
        self.assertEqual(caught.exception.code, "qobuz_playback_must_stop")
        apply.assert_not_called()
        self.assertFalse(path.exists())

    def test_active_recorder_blocks_mode_transition_before_doctor_or_effect(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "mode.json"
            controller = self.controller()
            controller.operating_mode_state_path = path
            active_recording = {
                "session": {"active": True, "recovery_required": False}
            }
            with (
                mock.patch.object(
                    controller,
                    "_recording_probe",
                    return_value=("ok", active_recording, None),
                ),
                mock.patch.object(controller, "_doctor") as doctor,
                mock.patch.object(controller, "_apply_desktop_operating_mode") as apply,
            ):
                with self.assertRaises(MODULE.OperatingModeError) as caught:
                    controller.perform_operating_mode_transition(
                        {
                            "request_id": "active-recording-mode-0001",
                            "target_mode": "qobuz-reference",
                        }
                    )
        self.assertEqual(caught.exception.code, "operating_mode_workload_active")
        doctor.assert_not_called()
        apply.assert_not_called()
        self.assertFalse(path.exists())

    def test_qconnect_retrying_projects_recovering_and_blocks_qobuz_bind(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "mode.json"
            controller = self.controller()
            controller.operating_mode_state_path = path
            doctor = operating_mode_doctor(
                qconnect="retrying",
                qconnect_session=False,
                qbzd_status="not-ready",
                qobuz_ready=False,
            )
            projection = MODULE.project_operating_modes(
                MODULE.default_operating_mode_configuration(),
                doctor_status="ok",
                doctor=doctor,
            )
            qobuz_mode = next(
                mode for mode in projection["modes"] if mode["id"] == "qobuz-reference"
            )
            self.assertEqual(qobuz_mode["state"], "recovering")
            self.assertEqual(qobuz_mode["reason"], "qconnect-retrying")
            with mock.patch.object(
                controller, "_doctor", return_value=("ok", doctor, None)
            ):
                with self.assertRaises(MODULE.OperatingModeError) as caught:
                    controller.perform_operating_mode_transition(
                        {
                            "request_id": "qconnect-retrying-0001",
                            "target_mode": "qobuz-reference",
                        }
                    )
        self.assertEqual(caught.exception.code, "qobuz_reference_not_ready")
        self.assertFalse(path.exists())

    def test_qconnect_retrying_cannot_be_hidden_by_inconsistent_ready_flag(self):
        projection = MODULE.project_operating_modes(
            MODULE.default_operating_mode_configuration(),
            doctor_status="ok",
            doctor=operating_mode_doctor(
                qconnect="retrying",
                qconnect_session=False,
                qbzd_status="not-ready",
                qobuz_ready=True,
            ),
        )
        qobuz_mode = next(
            mode for mode in projection["modes"] if mode["id"] == "qobuz-reference"
        )
        self.assertEqual(qobuz_mode["state"], "recovering")
        self.assertFalse(projection["executable"]["qobuz-reference"]["allowed"])
        self.assertFalse(projection["truth_boundary"]["track_native_proven"])

    def test_response_loss_is_reconciled_by_authoritative_desktop_readback(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "mode.json"
            MODULE.write_operating_mode_configuration(
                path,
                {
                    "schema_version": 1,
                    "kind": "audio_operating_mode_configuration",
                    "configured_mode": "qobuz-reference",
                    "transition": None,
                    "last_request": None,
                    "updated_at": "2026-08-23T12:00:00+00:00",
                },
            )
            controller = self.controller()
            controller.operating_mode_state_path = path
            live = {"doctor": operating_mode_doctor(sink="spdif")}

            def lost_response():
                live["doctor"] = operating_mode_doctor()
                raise MODULE.OperatingModeError(
                    "desktop_transition_blocked", "Profilantwort ging verloren."
                )

            with (
                mock.patch.object(
                    controller,
                    "_doctor",
                    side_effect=lambda: ("ok", live["doctor"], None),
                ),
                mock.patch.object(
                    controller,
                    "_apply_desktop_operating_mode",
                    side_effect=lost_response,
                ) as apply,
            ):
                result = controller.perform_operating_mode_transition(
                    {
                        "request_id": "response-loss-mode-0001",
                        "target_mode": "desktop-listening",
                    }
                )
                repeated = controller.perform_operating_mode_transition(
                    {
                        "request_id": "response-loss-mode-0001",
                        "target_mode": "desktop-listening",
                    }
                )
        apply.assert_called_once_with()
        self.assertTrue(result["reconciled_after_uncertain_effect"])
        self.assertIsNone(result["audio_mutated"])
        self.assertTrue(repeated["idempotent"])
        self.assertFalse(repeated["reconciled_after_uncertain_effect"])

    def test_pre_effect_transition_resumes_same_request_without_uncertain_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "mode.json"
            MODULE.write_operating_mode_configuration(
                path,
                {
                    "schema_version": 1,
                    "kind": "audio_operating_mode_configuration",
                    "configured_mode": "qobuz-reference",
                    "transition": {
                        "request_id": "pre-effect-resume-0001",
                        "from_mode": "qobuz-reference",
                        "target_mode": "desktop-listening",
                        "state": "transitioning",
                        "effect_started": False,
                        "reason": None,
                    },
                    "last_request": None,
                    "updated_at": "2026-08-23T12:00:00+00:00",
                },
            )
            controller = self.controller()
            controller.operating_mode_state_path = path
            live = {"doctor": operating_mode_doctor(sink="spdif")}

            def apply_desktop():
                live["doctor"] = operating_mode_doctor()
                return {"status": "applied", "mutated": True}

            with (
                mock.patch.object(
                    controller,
                    "_doctor",
                    side_effect=lambda: ("ok", live["doctor"], None),
                ),
                mock.patch.object(
                    controller,
                    "_apply_desktop_operating_mode",
                    side_effect=apply_desktop,
                ) as apply,
            ):
                result = controller.perform_operating_mode_transition(
                    {
                        "request_id": "pre-effect-resume-0001",
                        "target_mode": "desktop-listening",
                    }
                )
                persisted = MODULE.read_operating_mode_configuration(path)

        apply.assert_called_once_with()
        self.assertEqual(result["status"], "ready")
        self.assertFalse(result["reconciled_after_uncertain_effect"])
        self.assertTrue(result["audio_mutated"])
        self.assertIsNone(persisted["transition"])
        self.assertEqual(persisted["configured_mode"], "desktop-listening")

    def test_unclear_mutation_outcome_fails_closed_and_retry_does_not_reapply(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "mode.json"
            MODULE.write_operating_mode_configuration(
                path,
                {
                    "schema_version": 1,
                    "kind": "audio_operating_mode_configuration",
                    "configured_mode": "qobuz-reference",
                    "transition": None,
                    "last_request": None,
                    "updated_at": "2026-08-23T12:00:00+00:00",
                },
            )
            controller = self.controller()
            controller.operating_mode_state_path = path
            doctor = operating_mode_doctor(sink="spdif")
            with (
                mock.patch.object(controller, "_doctor", return_value=("ok", doctor, None)),
                mock.patch.object(
                    controller,
                    "_apply_desktop_operating_mode",
                    side_effect=MODULE.OperatingModeError(
                        "desktop_transition_blocked", "Antwort unklar."
                    ),
                ) as apply,
            ):
                payload = {
                    "request_id": "unclear-mode-outcome-0001",
                    "target_mode": "desktop-listening",
                }
                with self.assertRaises(MODULE.OperatingModeError) as first:
                    controller.perform_operating_mode_transition(payload)
                with self.assertRaises(MODULE.OperatingModeError) as retry:
                    controller.perform_operating_mode_transition(payload)
                persisted = MODULE.read_operating_mode_configuration(path)
        self.assertEqual(first.exception.code, "operating_mode_transition_uncertain")
        self.assertEqual(retry.exception.code, "operating_mode_transition_uncertain")
        apply.assert_called_once_with()
        self.assertEqual(persisted["configured_mode"], "qobuz-reference")
        self.assertEqual(persisted["transition"]["state"], "recovering")

    def test_known_desktop_precondition_failure_clears_nonmutating_intent(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "mode.json"
            MODULE.write_operating_mode_configuration(
                path,
                {
                    "schema_version": 1,
                    "kind": "audio_operating_mode_configuration",
                    "configured_mode": "qobuz-reference",
                    "transition": None,
                    "last_request": None,
                    "updated_at": "2026-08-23T12:00:00+00:00",
                },
            )
            controller = self.controller()
            controller.operating_mode_state_path = path
            doctor = operating_mode_doctor(sink="spdif")
            with (
                mock.patch.object(controller, "_doctor", return_value=("ok", doctor, None)),
                mock.patch.object(
                    controller,
                    "_apply_desktop_operating_mode",
                    side_effect=MODULE.OperatingModeError(
                        "desktop_transition_precondition_blocked",
                        "Plan war vor der Wirkung blockiert.",
                    ),
                ) as apply,
            ):
                with self.assertRaises(MODULE.OperatingModeError) as caught:
                    controller.perform_operating_mode_transition(
                        {
                            "request_id": "precondition-mode-0001",
                            "target_mode": "desktop-listening",
                        }
                    )
                persisted = MODULE.read_operating_mode_configuration(path)

        self.assertEqual(
            caught.exception.code, "desktop_transition_precondition_blocked"
        )
        apply.assert_called_once_with()
        self.assertEqual(persisted["configured_mode"], "qobuz-reference")
        self.assertIsNone(persisted["transition"])

    def test_current_track_native_requires_current_playback_proof(self):
        connected = MODULE.project_operating_modes(
            MODULE.default_operating_mode_configuration(),
            doctor_status="ok",
            doctor=operating_mode_doctor(qobuz_ready=True, playing=False, track_native=True),
        )
        playing = MODULE.project_operating_modes(
            MODULE.default_operating_mode_configuration(),
            doctor_status="ok",
            doctor=operating_mode_doctor(qobuz_ready=True, playing=True, track_native=True),
        )
        self.assertFalse(connected["truth_boundary"]["track_native_proven"])
        self.assertIsNone(connected["truth_boundary"]["track_sample_rate_hz"])
        self.assertTrue(playing["truth_boundary"]["track_native_proven"])
        self.assertEqual(playing["truth_boundary"]["track_sample_rate_hz"], 96000)

    def test_operating_mode_bind_preserves_recorder_dauersong_whale_and_telemetry_authorities(self):
        with tempfile.TemporaryDirectory() as directory:
            controller = self.controller()
            controller.operating_mode_state_path = pathlib.Path(directory) / "mode.json"
            doctor = operating_mode_doctor(qobuz_ready=True)
            telemetry = controller.telemetry
            with mock.patch.object(
                controller, "_doctor", return_value=("ok", doctor, None)
            ):
                before = controller.snapshot(refresh=True)
                result = controller.perform_operating_mode_transition(
                    {
                        "request_id": "authority-preserve-0001",
                        "target_mode": "qobuz-reference",
                    }
                )
        after = result["snapshot"]
        self.assertEqual(after["recording"]["authority"], before["recording"]["authority"])
        self.assertEqual(after["recording"]["actions"], before["recording"]["actions"])
        self.assertEqual(after["dauersong"]["actions"], before["dauersong"]["actions"])
        self.assertEqual(after["whale"]["actions"], before["whale"]["actions"])
        self.assertIs(controller.telemetry, telemetry)

    def test_absent_desired_hardware_is_onsite_truth_not_runtime_failure(self):
        controller = self.controller()
        doctor = {
            "warnings": [
                {
                    "code": "voice-source-not-motu",
                    "severity": "high",
                    "detail": "MOTU is not selected.",
                }
            ],
            "physical_unknowns": [],
            "hardware": {"motu_m2": False, "roland_fp_30x": False},
            "device_truth": {"desired": {"motu_m2": True, "roland_fp_30x": True}},
            "graph": {},
            "external_endpoints": {},
            "command_health": [],
            "read_only_contract": True,
        }
        with (
            mock.patch.object(controller, "_doctor", return_value=("ok", doctor, None)),
            mock.patch.object(
                controller,
                "_whale_status",
                return_value=("ok", {"active": False}, None),
            ),
        ):
            snapshot = controller.snapshot(refresh=True)
        self.assertEqual(snapshot["presence"]["state"], "offline")
        self.assertTrue(snapshot["presence"]["onsite_required"])
        self.assertEqual(snapshot["summary"]["state"], "stable")
        self.assertEqual(snapshot["summary"]["runtime_state"], "healthy")
        self.assertEqual(snapshot["summary"]["onsite_warning_count"], 1)
        self.assertEqual(snapshot["summary"]["runtime_high_warning_count"], 0)
        self.assertEqual(
            snapshot["summary"]["operational_state"], "ready-onsite-required"
        )

    def test_voice_source_warning_remains_runtime_attention_when_motu_is_present(self):
        controller = self.controller()
        doctor = {
            "warnings": [
                {
                    "code": "voice-source-not-motu",
                    "severity": "high",
                    "detail": "MOTU is present but not selected.",
                }
            ],
            "physical_unknowns": [],
            "hardware": {"motu_m2": True, "roland_fp_30x": False},
            "device_truth": {"desired": {"motu_m2": True, "roland_fp_30x": True}},
            "graph": {},
            "external_endpoints": {},
            "command_health": [],
            "read_only_contract": True,
        }
        with (
            mock.patch.object(controller, "_doctor", return_value=("ok", doctor, None)),
            mock.patch.object(
                controller,
                "_whale_status",
                return_value=("ok", {"active": False}, None),
            ),
        ):
            snapshot = controller.snapshot(refresh=True)
        self.assertEqual(snapshot["presence"]["state"], "partial")
        self.assertEqual(snapshot["summary"]["state"], "attention")
        self.assertEqual(snapshot["summary"]["runtime_high_warning_count"], 1)
        self.assertEqual(snapshot["summary"]["onsite_warning_count"], 0)

    def test_missing_roland_blocks_only_performance_recording_mode(self):
        controller = self.controller()
        doctor = {
            "warnings": [],
            "physical_unknowns": [],
            "hardware": {"motu_m2": True, "roland_fp_30x": False},
            "device_truth": {"desired": {"motu_m2": True, "roland_fp_30x": True}},
            "graph": {},
            "external_endpoints": {},
            "command_health": [],
            "read_only_contract": True,
        }
        with (
            mock.patch.object(controller, "_doctor", return_value=("ok", doctor, None)),
            mock.patch.object(
                controller, "_whale_status", return_value=("ok", {"active": False}, None)
            ),
        ):
            snapshot = controller.snapshot(refresh=True)
        modes = {mode["id"]: mode for mode in snapshot["recording"]["modes"]}
        self.assertTrue(modes["voice"]["actionable"])
        self.assertFalse(modes["piano-vocal"]["actionable"])
        self.assertEqual(
            modes["piano-vocal"]["blocker"], "roland-midi-source-not-observed"
        )

    def test_qobuz_recovery_projection_reads_both_services_in_one_call(self):
        class RecoveryRunner:
            def __init__(self):
                self.calls = []

            def run(self, argv, *, timeout):
                self.calls.append((tuple(argv), timeout))
                stdout = (
                    f"Id={MODULE.QOBUZ_DESKTOP_RECOVERY_UNIT}\n"
                    "LoadState=loaded\n"
                    "ActiveState=active\n"
                    "SubState=running\n\n"
                    f"Id={MODULE.QBZD_QCONNECT_RECOVERY_UNIT}\n"
                    "LoadState=loaded\n"
                    "ActiveState=active\n"
                    "SubState=running\n"
                )
                return MODULE.CommandResult(tuple(argv), 0, stdout, "")

        runner = RecoveryRunner()
        projection = MODULE.qobuz_recovery_projection(runner, required=True)
        self.assertEqual(projection["status"], "healthy")
        self.assertTrue(projection["healthy"])
        self.assertTrue(projection["read_only"])
        self.assertEqual(projection["active_count"], 2)
        self.assertEqual(projection["total_count"], 2)
        self.assertEqual(len(runner.calls), 1)
        argv, timeout = runner.calls[0]
        self.assertEqual(argv[:3], ("systemctl", "--user", "show"))
        self.assertIn(MODULE.QOBUZ_DESKTOP_RECOVERY_UNIT, argv)
        self.assertIn(MODULE.QBZD_QCONNECT_RECOVERY_UNIT, argv)
        self.assertEqual(timeout, 2)
        self.assertTrue(
            projection["services"][MODULE.QOBUZ_DESKTOP_RECOVERY_UNIT]["active"]
        )
        self.assertTrue(
            projection["services"][MODULE.QBZD_QCONNECT_RECOVERY_UNIT]["active"]
        )

    def test_qobuz_recovery_projection_rejects_incomplete_or_foreign_output(self):
        valid_desktop = (
            f"Id={MODULE.QOBUZ_DESKTOP_RECOVERY_UNIT}\n"
            "LoadState=loaded\n"
            "ActiveState=active\n"
            "SubState=running\n"
        )
        malformed_outputs = (
            valid_desktop,
            (
                valid_desktop
                + "\nId=foreign-recovery.service\n"
                "LoadState=loaded\n"
                "ActiveState=active\n"
                "SubState=running\n"
            ),
            valid_desktop + "\n" + valid_desktop,
            (
                valid_desktop
                + f"\nId={MODULE.QBZD_QCONNECT_RECOVERY_UNIT}\n"
                "LoadState=loaded\n"
                "ActiveState=active\n"
            ),
        )

        for stdout in malformed_outputs:
            with self.subTest(stdout=stdout):
                class RecoveryRunner:
                    def run(self, argv, *, timeout):
                        return MODULE.CommandResult(tuple(argv), 0, stdout, "")

                projection = MODULE.qobuz_recovery_projection(
                    RecoveryRunner(), required=True
                )
                self.assertEqual(projection["status"], "unavailable")
                self.assertFalse(projection["healthy"])
                self.assertIsNone(projection["active_count"])
                self.assertEqual(projection["services"], {})

    def test_managed_runtime_marks_inactive_qobuz_recovery_as_attention(self):
        class ManagedRecoveryRunner(FakeRunner):
            def run(self, argv, *, timeout):
                if argv[:3] == ["systemctl", "--user", "show"]:
                    self.calls.append((tuple(argv), timeout))
                    stdout = (
                        f"Id={MODULE.QOBUZ_DESKTOP_RECOVERY_UNIT}\n"
                        "LoadState=loaded\n"
                        "ActiveState=active\n"
                        "SubState=running\n\n"
                        f"Id={MODULE.QBZD_QCONNECT_RECOVERY_UNIT}\n"
                        "LoadState=loaded\n"
                        "ActiveState=inactive\n"
                        "SubState=dead\n"
                    )
                    return MODULE.CommandResult(tuple(argv), 0, stdout, "")
                return super().run(argv, timeout=timeout)

        commit = "a" * 40
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            marker = root / ".audio-control-release.json"
            latest = root / "latest.json"
            marker.write_text(json.dumps({"commit": commit}), encoding="utf-8")
            latest.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "kind": "audio_control_deploy_receipt",
                        "commit": commit,
                        "changed": False,
                        "deployed_at_unix": 1_700_000_000,
                        "service": {"health": {"status": "serving"}},
                    }
                ),
                encoding="utf-8",
            )
            with (
                mock.patch.object(MODULE, "RELEASE_MARKER", marker),
                mock.patch.object(MODULE, "DEPLOY_LATEST", latest),
            ):
                snapshot = self.controller(ManagedRecoveryRunner()).snapshot(refresh=True)

        self.assertEqual(snapshot["deployment"]["status"], "current")
        self.assertTrue(snapshot["qobuz_recovery"]["required"])
        self.assertFalse(snapshot["qobuz_recovery"]["healthy"])
        self.assertEqual(snapshot["qobuz_recovery"]["status"], "attention")
        self.assertEqual(snapshot["qobuz_recovery"]["active_count"], 1)
        self.assertEqual(snapshot["summary"]["qobuz_recovery_state"], "attention")
        self.assertEqual(snapshot["summary"]["runtime_state"], "attention")
        self.assertEqual(snapshot["summary"]["state"], "attention")
        self.assertEqual(snapshot["summary"]["operational_state"], "attention")

    def test_source_checkout_does_not_require_qobuz_recovery_services(self):
        runner = FakeRunner()
        controller = self.controller(runner)
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            with (
                mock.patch.object(MODULE, "RELEASE_MARKER", root / "missing-marker.json"),
                mock.patch.object(MODULE, "DEPLOY_LATEST", root / "missing-latest.json"),
            ):
                snapshot = controller.snapshot(refresh=True)

        self.assertEqual(snapshot["deployment"]["status"], "source-checkout")
        self.assertFalse(snapshot["qobuz_recovery"]["required"])
        self.assertEqual(snapshot["qobuz_recovery"]["status"], "not-required")
        self.assertIsNone(snapshot["qobuz_recovery"]["healthy"])
        self.assertIsNone(snapshot["qobuz_recovery"]["active_count"])
        self.assertEqual(snapshot["summary"]["runtime_state"], "healthy")
        self.assertFalse(
            any(call[:3] == ("systemctl", "--user", "show") for call, _ in runner.calls)
        )

    def test_deployment_projection_is_bounded_current_and_path_free(self):
        commit = "c" * 40
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            marker = root / ".audio-control-release.json"
            latest = root / "latest.json"
            marker.write_text(json.dumps({"commit": commit}), encoding="utf-8")
            latest.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "kind": "audio_control_deploy_receipt",
                        "commit": commit,
                        "changed": False,
                        "deployed_at_unix": 1_700_000_000,
                        "source_repo": "/private/source",
                        "deployment_repository": "/private/deploy",
                        "service": {"health": {"status": "serving"}},
                    }
                ),
                encoding="utf-8",
            )
            with (
                mock.patch.object(MODULE, "RELEASE_MARKER", marker),
                mock.patch.object(MODULE, "DEPLOY_LATEST", latest),
            ):
                projection = MODULE.deployment_projection(commit)
        self.assertEqual(projection["status"], "current")
        self.assertTrue(projection["in_sync"])
        self.assertEqual(projection["receipt_commit"], commit)
        self.assertEqual(projection["source_ref"], "origin/main")
        serialized = json.dumps(projection)
        self.assertNotIn("/private", serialized)
        self.assertNotIn("source_repo", serialized)
        self.assertNotIn("deployment_repository", serialized)

    def test_deployment_projection_rejects_foreign_receipt_schema(self):
        commit = "d" * 40
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            marker = root / ".audio-control-release.json"
            latest = root / "latest.json"
            marker.write_text(json.dumps({"commit": commit}), encoding="utf-8")
            latest.write_text(
                json.dumps(
                    {
                        "schema_version": 2,
                        "kind": "audio_control_deploy_receipt",
                        "commit": commit,
                        "service": {"health": {"status": "serving"}},
                    }
                ),
                encoding="utf-8",
            )
            with (
                mock.patch.object(MODULE, "RELEASE_MARKER", marker),
                mock.patch.object(MODULE, "DEPLOY_LATEST", latest),
            ):
                projection = MODULE.deployment_projection(commit)
        self.assertEqual(projection["status"], "unavailable")
        self.assertFalse(projection["in_sync"])
        self.assertIsNone(projection["receipt_commit"])

    def test_bounded_deploy_reader_rejects_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            target = root / "target.json"
            link = root / "latest.json"
            target.write_text("{}", encoding="utf-8")
            os.symlink(target, link)
            with self.assertRaisesRegex(MODULE.ControlError, "nicht lesbar"):
                MODULE.read_bounded_json_object(
                    link, label="Deploy-Beleg", maximum_bytes=128
                )

    def test_dauersong_action_is_local_allowlisted_and_read_back(self):
        runner = FakeRunner()
        controller = self.controller(runner)
        started = controller.perform_dauersong_action({"operation": "start"})
        self.assertEqual(started["kind"], "audio_control_dauersong_action_result")
        self.assertEqual(started["operation"], "start")
        self.assertTrue(started["snapshot"]["dauersong"]["service"]["active"])
        self.assertEqual(
            started["snapshot"]["dauersong"]["service"]["stream"]["max_volume_percent"],
            100,
        )
        stopped = controller.perform_dauersong_action({"operation": "stop"})
        self.assertFalse(stopped["snapshot"]["dauersong"]["service"]["active"])
        action_calls = [
            call[0]
            for call in runner.calls
            if len(call[0]) > 2
            and pathlib.Path(call[0][1]).name == "dauersong_live.py"
            and call[0][2] != "status"
        ]
        self.assertEqual(
            action_calls,
            [
                (sys.executable, str(MODULE.DAUERSONG_SCRIPT), "start"),
                (sys.executable, str(MODULE.DAUERSONG_SCRIPT), "stop"),
            ],
        )

    def test_dauersong_action_rejects_extra_fields_and_unknown_operations(self):
        controller = self.controller(FakeRunner())
        with self.assertRaisesRegex(MODULE.ControlError, "genau das Feld operation"):
            controller.perform_dauersong_action({"operation": "start", "mode": "x"})
        with self.assertRaisesRegex(MODULE.ControlError, "Unbekannte Dauersong-Aktion"):
            controller.perform_dauersong_action({"operation": "toggle"})

    def test_absent_optional_dauersong_does_not_alarm_healthy_audio(self):
        runner = FakeRunner()
        previous_run = runner.run

        def stopped_optional_service(argv, *, timeout):
            result = previous_run(argv, timeout=timeout)
            if (
                len(argv) > 2
                and pathlib.Path(argv[1]).name == "dauersong_live.py"
                and argv[2] == "status"
            ):
                report = json.loads(result.stdout)
                report["load_state"] = "not-found"
                report["hardening_ready"] = False
                report["source_binding_ready"] = False
                return runner.result(argv, report)
            return result

        runner.run = stopped_optional_service
        snapshot = self.controller(runner).snapshot(refresh=True)
        self.assertEqual(snapshot["dauersong"]["status"], "ok")
        self.assertFalse(snapshot["dauersong"]["service"]["active"])
        self.assertFalse(snapshot["dauersong"]["actionable"])
        self.assertEqual(snapshot["summary"]["runtime_state"], "healthy")
        self.assertEqual(snapshot["summary"]["state"], "stable")

    def test_dauersong_unsafe_active_stream_stays_stoppable_and_marks_attention(self):
        runner = FakeRunner()
        runner.dauersong_active = True
        original_run = runner.run

        def unsafe_run(argv, *, timeout):
            result = original_run(argv, timeout=timeout)
            if (
                len(argv) > 2
                and pathlib.Path(argv[1]).name == "dauersong_live.py"
                and argv[2] == "status"
                and runner.dauersong_active
            ):
                report = json.loads(result.stdout)
                report["stream"]["max_volume_percent"] = 101
                report["runtime_safe"] = False
                return runner.result(argv, report)
            return result

        runner.run = unsafe_run
        controller = self.controller(runner)
        snapshot = controller.snapshot(refresh=True)
        self.assertTrue(snapshot["dauersong"]["service"]["active"])
        self.assertFalse(snapshot["summary"]["dauersong_runtime_safe"])
        self.assertEqual(snapshot["summary"]["runtime_state"], "attention")
        self.assertFalse(snapshot["dauersong"]["actionable"])

        stopped = controller.perform_dauersong_action({"operation": "stop"})
        self.assertFalse(stopped["snapshot"]["dauersong"]["service"]["active"])

    def test_unhardened_active_dauersong_remains_stoppable(self):
        runner = FakeRunner()
        runner.dauersong_active = True
        original_run = runner.run

        def unhardened_run(argv, *, timeout):
            result = original_run(argv, timeout=timeout)
            if (
                len(argv) > 2
                and pathlib.Path(argv[1]).name == "dauersong_live.py"
                and argv[2] == "status"
                and runner.dauersong_active
            ):
                report = json.loads(result.stdout)
                report["managed_by"] = None
                report["hardening_ready"] = False
                report["configured_stream_volume_percent"] = 185
                report["runtime_safe"] = False
                report["stream"]["max_volume_percent"] = 185
                return runner.result(argv, report)
            return result

        runner.run = unhardened_run
        controller = self.controller(runner)
        snapshot = controller.snapshot(refresh=True)
        self.assertTrue(snapshot["dauersong"]["service"]["active"])
        self.assertFalse(snapshot["dauersong"]["actionable"])
        self.assertEqual(snapshot["summary"]["runtime_state"], "attention")
        stopped = controller.perform_dauersong_action({"operation": "stop"})
        self.assertFalse(stopped["snapshot"]["dauersong"]["service"]["active"])

    def test_dauersong_start_readback_rejects_stream_above_100_percent(self):
        runner = FakeRunner()
        original_run = runner.run

        def unsafe_after_start(argv, *, timeout):
            result = original_run(argv, timeout=timeout)
            if (
                len(argv) > 2
                and pathlib.Path(argv[1]).name == "dauersong_live.py"
                and argv[2] == "status"
                and runner.dauersong_active
            ):
                report = json.loads(result.stdout)
                report["stream"]["max_volume_percent"] = 101
                report["runtime_safe"] = False
                return runner.result(argv, report)
            return result

        runner.run = unsafe_after_start
        controller = self.controller(runner)
        with self.assertRaisesRegex(MODULE.ControlError, "sicher begrenztem Audiostream"):
            controller.perform_dauersong_action({"operation": "start"})

    def test_snapshot_cache_and_explicit_refresh(self):
        runner = FakeRunner()
        controller = self.controller(runner)
        first = controller.snapshot()
        second = controller.snapshot()
        self.assertIsNot(first, second)
        self.assertEqual(first["generated_at"], second["generated_at"])
        self.assertEqual(
            first["truth_stream"]["sequence"],
            second["truth_stream"]["sequence"],
        )
        self.assertEqual(runner.doctor_calls, 1)
        controller.snapshot(refresh=True)
        self.assertEqual(runner.doctor_calls, 2)

    def test_snapshot_single_flight_rejects_cached_reads_during_readback(self):
        runner = FakeRunner()
        controller = self.controller(runner)
        controller.snapshot()
        calls_before_readback = list(runner.calls)
        self.assertTrue(controller._snapshot_lock.acquire(blocking=False))
        try:
            with self.assertRaisesRegex(MODULE.ActionBusy, "Aktions-Readback"):
                controller.snapshot()
        finally:
            controller._snapshot_lock.release()
        self.assertEqual(runner.calls, calls_before_readback)

    def test_malformed_success_status_is_unavailable_not_inactive_truth(self):
        snapshot = self.controller(MalformedWhaleStatusRunner()).snapshot(refresh=True)
        self.assertEqual(snapshot["whale"]["status"], "unavailable")
        self.assertEqual(snapshot["whale"]["service"], {})
        self.assertEqual(snapshot["summary"]["state"], "attention")

    def test_incomplete_doctor_success_is_not_rendered_as_healthy(self):
        snapshot = self.controller(IncompleteDoctorRunner()).snapshot(refresh=True)
        self.assertEqual(snapshot["doctor"]["status"], "unavailable")
        self.assertEqual(snapshot["doctor"]["graph"], {})
        self.assertEqual(snapshot["summary"]["state"], "attention")

    def test_doctor_success_rejects_malformed_nested_entries(self):
        runner = FakeRunner()
        result = runner.run(
            [sys.executable, str(MODULE.DOCTOR_SCRIPT)],
            timeout=30,
        )
        report = json.loads(result.stdout)
        mutations = (
            ("warning", lambda value: value["warnings"].append("not-an-object")),
            (
                "physical unknown",
                lambda value: value["physical_unknowns"].append({"id": "not-text"}),
            ),
            (
                "command health",
                lambda value: value["command_health"].append(
                    {"command": "anything", "available": "yes", "returncode": 0}
                ),
            ),
            (
                "desired hardware",
                lambda value: value["device_truth"]["desired"].pop("motu_m2"),
            ),
        )
        for label, mutate in mutations:
            with self.subTest(label=label):
                malformed = json.loads(json.dumps(report))
                mutate(malformed)
                with self.assertRaises(MODULE.ControlError):
                    MODULE.validate_doctor_report(malformed)

    def test_transitional_whale_status_is_not_rendered_as_inactive(self):
        snapshot = self.controller(TransitionalWhaleStatusRunner()).snapshot(
            refresh=True
        )
        self.assertEqual(snapshot["whale"]["status"], "unavailable")
        self.assertEqual(snapshot["whale"]["service"], {})
        self.assertEqual(snapshot["summary"]["state"], "attention")

    def test_whale_action_is_allowlisted_and_read_back(self):
        runner = FakeRunner()
        controller = self.controller(runner)
        result = controller.perform_whale_action(
            {"operation": "start", "mode": "realistic"}
        )
        self.assertEqual(result["result"]["state"], "ready")
        self.assertTrue(result["snapshot"]["whale"]["service"]["active"])
        self.assertEqual(
            result["snapshot"]["whale"]["service"]["voice_mode"], "realistic"
        )
        whale_call = next(call for call, _timeout in runner.calls if "start" in call)
        self.assertEqual(
            whale_call,
            (
                sys.executable,
                str(MODULE.WHALE_SCRIPT),
                "start",
                "--voice-mode",
                "realistic",
            ),
        )

    def test_whale_action_rejects_generic_fields_and_unknown_modes(self):
        controller = self.controller()
        with self.assertRaisesRegex(MODULE.ControlError, "unbekannte Felder"):
            controller.perform_whale_action(
                {
                    "operation": "start",
                    "mode": "realistic",
                    "command": "anything",
                }
            )
        with self.assertRaisesRegex(MODULE.ControlError, "nicht verfügbar"):
            controller.perform_whale_action(
                {"operation": "start", "mode": "not-a-mode"}
            )
        with self.assertRaisesRegex(MODULE.ControlError, "benötigt"):
            controller.perform_whale_action({"operation": "mode"})

    def test_whale_action_fails_closed_without_matching_status_readback(self):
        controller = self.controller(UnconfirmedActionRunner())
        with self.assertRaisesRegex(MODULE.ControlError, "nicht.*bestätigt"):
            controller.perform_whale_action({"operation": "start", "mode": "morph"})

    def test_mode_action_requires_fresh_active_status_before_dispatch(self):
        runner = FakeRunner()
        runner.whale_active = True
        runner.whale_mode = "realistic"
        controller = self.controller(runner)
        before = controller.snapshot()
        self.assertTrue(before["whale"]["service"]["active"])
        self.assertEqual(before["operating_mode"]["observed"]["mode"], "performance")
        performance = next(
            mode
            for mode in before["operating_mode"]["modes"]
            if mode["id"] == "performance"
        )
        self.assertEqual(performance["state"], "ready")
        self.assertEqual(performance["activity"], "playing")

        runner.whale_active = False
        runner.whale_mode = None
        with self.assertRaisesRegex(MODULE.ControlError, "bereits aktive"):
            controller.perform_whale_action({"operation": "mode", "mode": "morph"})

        self.assertFalse(
            any(
                pathlib.Path(call[1]).name == "whale_live.py" and call[2] == "mode"
                for call, _timeout in runner.calls
                if len(call) > 2
            )
        )
        after = controller.snapshot()
        self.assertFalse(after["whale"]["service"]["active"])
        self.assertEqual(runner.doctor_calls, 2)

    def test_failed_mode_action_replaces_pre_action_cache_with_fresh_truth(self):
        runner = PartialModeFailureRunner()
        controller = self.controller(runner)
        before = controller.snapshot()
        self.assertTrue(before["whale"]["service"]["active"])
        self.assertEqual(before["whale"]["service"]["voice_mode"], "realistic")

        with self.assertRaisesRegex(MODULE.ControlError, "Ersatzstart gescheitert"):
            controller.perform_whale_action({"operation": "mode", "mode": "morph"})

        after = controller.snapshot()
        self.assertFalse(after["whale"]["service"]["active"])
        self.assertEqual(runner.doctor_calls, 2)

    def test_action_readback_failure_is_cached_only_as_unavailable(self):
        runner = UnreadableActionReadbackRunner()
        controller = self.controller(runner)
        controller.snapshot()

        with self.assertRaisesRegex(MODULE.ControlError, "nicht.*bestätigt"):
            controller.perform_whale_action({"operation": "start", "mode": "morph"})

        after = controller.snapshot()
        self.assertEqual(after["whale"]["status"], "unavailable")
        self.assertEqual(after["whale"]["service"], {})
        self.assertEqual(runner.doctor_calls, 2)

    def test_failed_action_keeps_its_cause_when_readback_cannot_be_built(self):
        runner = PartialModeFailureRunner()
        controller = self.controller(runner)
        controller.snapshot()

        with mock.patch.object(
            MODULE,
            "read_profiles",
            side_effect=MODULE.ControlError("Readback-Vertrag unlesbar."),
        ) as read_profiles:
            with self.assertRaisesRegex(MODULE.ControlError, "Ersatzstart gescheitert"):
                controller.perform_whale_action({"operation": "mode", "mode": "morph"})
            read_profiles.assert_called_once_with()
            self.assertIsNone(controller._cached_snapshot)

        after = controller.snapshot()
        self.assertFalse(after["whale"]["service"]["active"])

    def test_whale_action_reserves_readback_before_mutation(self):
        runner = FakeRunner()
        controller = self.controller(runner)
        self.assertTrue(controller._snapshot_lock.acquire(blocking=False))
        try:
            with self.assertRaisesRegex(MODULE.ActionBusy, "Aktions-Readback"):
                controller.perform_whale_action({"operation": "start", "mode": "morph"})
        finally:
            controller._snapshot_lock.release()
        self.assertFalse(runner.whale_active)
        self.assertEqual(runner.calls, [])

    def test_profile_plan_rejects_unknown_identifier_without_subprocess(self):
        runner = FakeRunner()
        controller = self.controller(runner)
        with self.assertRaisesRegex(MODULE.ControlError, "Unbekanntes"):
            controller.profile_plan("../../anything")
        self.assertEqual(runner.calls, [])

    def test_profile_plan_rejects_incomplete_success_schema(self):
        runner = FakeRunner()
        original_run = runner.run

        def incomplete_plan(argv, *, timeout):
            result = original_run(argv, timeout=timeout)
            if pathlib.Path(argv[1]).name == "profile_planner.py":
                payload = json.loads(result.stdout)
                payload.pop("readiness_blockers")
                return runner.result(argv, payload)
            return result

        runner.run = incomplete_plan
        with self.assertRaisesRegex(MODULE.ControlError, "readiness_blockers"):
            self.controller(runner).profile_plan("desktop-mixed")

    def test_profile_plans_bind_each_catalogued_apply_authority(self):
        controller = self.controller()
        for profile in MODULE.read_profiles():
            with self.subTest(profile=profile["id"]):
                report = controller.profile_plan(profile["id"])
                self.assertEqual(
                    report["apply_authority"],
                    profile["apply_authority"],
                )

    def test_profile_plan_concurrency_is_bounded(self):
        controller = self.controller()
        self.assertTrue(controller._plan_lock.acquire(blocking=False))
        try:
            with self.assertRaisesRegex(MODULE.ActionBusy, "Profilplanung"):
                controller.profile_plan("desktop-mixed")
        finally:
            controller._plan_lock.release()

    def test_command_runner_bounds_timeout_and_captured_output(self):
        runner = MODULE.CommandRunner()
        started = time.monotonic()
        with self.assertRaisesRegex(MODULE.CommandTimedOut, "Zeitlimit"):
            runner.run(
                [sys.executable, "-c", "import time; time.sleep(5)"],
                timeout=0.05,
            )
        self.assertLess(time.monotonic() - started, 2)
        with self.assertRaisesRegex(MODULE.OutputLimitExceeded, "zu viele Daten"):
            runner.run(
                [
                    sys.executable,
                    "-c",
                    (
                        "import os; os.write(1, b'x' * "
                        f"{MODULE.MAX_SUBPROCESS_OUTPUT_BYTES + 1})"
                    ),
                ],
                timeout=3,
            )

    def test_managed_start_has_runtime_and_resource_contract(self):
        runner = SequenceSystemdRunner()
        transition_root = pathlib.Path.home() / ".local/state/audio/profile-transitions-v1"
        laboratory_root = pathlib.Path.home() / ".local/state/audio/laboratory"

        def prepare_transition_state():
            self.assertFalse(
                any(call[0][0] == "systemd-run" for call in runner.calls)
            )
            return transition_root

        with (
            mock.patch.object(
                MODULE,
                "ensure_profile_transition_state_root",
                side_effect=prepare_transition_state,
            ) as prepare,
            mock.patch.object(
                MODULE,
                "ensure_laboratory_state_root",
                return_value=laboratory_root,
            ) as prepare_laboratory,
        ):
            report = MODULE.start_managed_service(
                runner,
                host="127.0.0.1",
                port=8765,
                runtime_seconds=3600,
            )
        prepare.assert_called_once_with()
        prepare_laboratory.assert_called_once_with()
        self.assertEqual(report["state"], "ready")
        self.assertEqual(report["managed_by"], MODULE.UNIT_MANAGED_BY)
        command = next(
            call for call, _timeout in runner.calls if call[0] == "systemd-run"
        )
        self.assertIn(
            f"AUDIO_CONTROL_MANAGED_BY={MODULE.UNIT_MANAGED_BY}",
            command,
        )
        self.assertIn("MemoryMax=134217728", command)
        self.assertIn("CPUQuota=50%", command)
        self.assertIn("TasksMax=32", command)
        self.assertIn("RuntimeMaxSec=3600", command)
        self.assertIn("LogRateLimitBurst=100", command)
        self.assertIn("NoNewPrivileges=yes", command)
        self.assertIn("ProtectSystem=strict", command)
        self.assertIn("ProtectHome=read-only", command)
        self.assertIn("StateDirectory=audio-control-ui", command)
        self.assertIn("StateDirectoryMode=0700", command)
        self.assertIn(
            (
                f"ReadWritePaths={MODULE.RECORDING_OUTPUT_ROOT} "
                f"{MODULE.RECORDING_STATE_ROOT} {transition_root} {laboratory_root}"
            ),
            command,
        )
        self.assertIn("RestrictAddressFamilies=AF_UNIX AF_INET", command)
        self.assertNotIn("ProtectKernelModules=yes", command)
        self.assertIn("--service-type", command)
        self.assertIn("notify", command)
        self.assertNotIn("bash", command)
        self.assertNotIn("sh", command)

    def test_managed_start_does_not_claim_ready_for_mismatched_bind(self):
        runner = MismatchedSystemdRunner()
        with (
            mock.patch.object(MODULE.time, "sleep"),
            mock.patch.object(
                MODULE,
                "ensure_profile_transition_state_root",
                return_value=pathlib.Path.home()
                / ".local/state/audio/profile-transitions-v1",
            ),
            mock.patch.object(
                MODULE,
                "ensure_laboratory_state_root",
                return_value=pathlib.Path.home() / ".local/state/audio/laboratory",
            ),
            self.assertRaisesRegex(MODULE.ControlError, "keine Laufbereitschaft"),
        ):
            MODULE.start_managed_service(
                runner,
                host="127.0.0.1",
                port=8765,
                runtime_seconds=3600,
            )

    def test_managed_start_fails_before_systemd_when_transition_root_is_unsafe(self):
        runner = SequenceSystemdRunner()
        with (
            mock.patch.object(
                MODULE,
                "ensure_profile_transition_state_root",
                side_effect=MODULE.ControlError("unsafe transition root"),
            ),
            self.assertRaisesRegex(MODULE.ControlError, "unsafe transition root"),
        ):
            MODULE.start_managed_service(
                runner,
                host="127.0.0.1",
                port=8765,
                runtime_seconds=3600,
            )
        self.assertFalse(any(call[0][0] == "systemd-run" for call in runner.calls))

    def test_transition_state_preparation_reuses_transition_default_and_safety(self):
        transition = MODULE.load_profile_transition()
        with tempfile.TemporaryDirectory() as directory:
            state_root = pathlib.Path(directory) / "audio" / "profile-transitions-v1"
            with (
                mock.patch.object(transition, "DEFAULT_STATE_ROOT", state_root),
                mock.patch.object(MODULE, "PROFILE_TRANSITION_STATE_ROOT", state_root),
                mock.patch.object(
                    MODULE, "load_profile_transition", return_value=transition
                ),
            ):
                observed = MODULE.ensure_profile_transition_state_root()
            self.assertEqual(observed, state_root)
            self.assertEqual(state_root.stat().st_mode & 0o777, 0o700)
            self.assertEqual(
                (state_root / "operations").stat().st_mode & 0o777, 0o700
            )

    def test_managed_stop_waits_for_inactive_readback(self):
        runner = StopSystemdRunner()
        report = MODULE.stop_managed_service(runner)
        self.assertEqual(report["state"], "stopped")
        self.assertEqual(report["active_state"], "inactive")
        self.assertEqual(runner.status_calls, 3)

    def test_managed_stop_rejects_same_name_unit_without_ownership_marker(self):
        runner = StopSystemdRunner(managed=False)
        with self.assertRaisesRegex(MODULE.ControlError, "gehört nicht"):
            MODULE.stop_managed_service(runner)
        self.assertFalse(
            any(call[:3] == ("systemctl", "--user", "stop") for call, _ in runner.calls)
        )

    def test_repository_contract_check_covers_every_view(self):
        report = MODULE.validate_repository_contract()
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["whale_keyboard_keys"], 88)
        self.assertEqual(
            set(report["areas"]),
            {"home", "hoeren", "aufnehmen", "spielen", "material", "system"},
        )
        self.assertEqual(
            report["replay_scenarios"],
            ["normal", "clip", "xrun", "device-loss", "stale-telemetry", "recovery"],
        )

    def test_serve_validates_contract_before_claiming_readiness(self):
        with (
            mock.patch.object(
                MODULE,
                "validate_repository_contract",
                side_effect=MODULE.ControlError("broken contract"),
            ),
            mock.patch.object(MODULE, "AudioControlHTTPServer") as server_class,
            self.assertRaisesRegex(MODULE.ControlError, "broken contract"),
        ):
            MODULE.serve(host="127.0.0.1", port=8765, cache_seconds=4)
        server_class.assert_not_called()

    def test_host_and_origin_policy_is_loopback_only(self):
        self.assertTrue(MODULE.request_host_is_local("127.0.0.1:8765", 8765))
        self.assertTrue(MODULE.request_host_is_local("localhost:8765", 8765))
        self.assertFalse(MODULE.request_host_is_local("127.0.0.1", 8765))
        self.assertFalse(MODULE.request_host_is_local("127.0.0.2:8765", 8765))
        self.assertFalse(MODULE.request_host_is_local("user@127.0.0.1:8765", 8765))
        self.assertFalse(MODULE.request_host_is_local("evil.example:8765", 8765))
        self.assertFalse(MODULE.request_host_is_local("127.0.0.1:9000", 8765))
        self.assertTrue(MODULE.origin_is_local("http://127.0.0.1:8765", 8765))
        self.assertFalse(MODULE.origin_is_local(None, 8765))
        self.assertFalse(MODULE.origin_is_local("https://127.0.0.1:8765", 8765))
        self.assertFalse(MODULE.origin_is_local("http://evil.example:8765", 8765))
        self.assertFalse(MODULE.origin_is_local("http://127.0.0.1:8765/path", 8765))
        self.assertFalse(
            MODULE.origin_matches_request(
                "http://localhost:8765",
                "127.0.0.1:8765",
                8765,
            )
        )

    def test_static_reader_rejects_symlinks_and_unknown_names(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = pathlib.Path(temporary_directory)
            target = root / "outside"
            target.write_text("private", encoding="utf-8")
            os.symlink(target, root / "index.html")
            with mock.patch.object(MODULE, "UI_ROOT", root):
                with self.assertRaisesRegex(MODULE.ControlError, "nicht verfügbar"):
                    MODULE.read_static_file("index.html")
                with self.assertRaisesRegex(MODULE.ControlError, "allowlistet"):
                    MODULE.read_static_file("unknown.html")

    def test_whale_contract_rejects_88_key_morph_drift(self):
        contract = json.loads(MODULE.WHALE_PROFILE.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = pathlib.Path(temporary_directory) / "whale.json"
            for field, original in contract["voice_modes"]["morph"].items():
                with self.subTest(field=field):
                    drifted = json.loads(json.dumps(contract))
                    if isinstance(original, bool):
                        replacement = not original
                    elif isinstance(original, int):
                        replacement = original + 1
                    elif isinstance(original, list):
                        replacement = [original[0] + 1, *original[1:]]
                    else:
                        replacement = f"{original}-drift"
                    drifted["voice_modes"]["morph"][field] = replacement
                    path.write_text(json.dumps(drifted), encoding="utf-8")
                    with (
                        mock.patch.object(MODULE, "WHALE_PROFILE", path),
                        self.assertRaisesRegex(MODULE.ControlError, "88-Tasten"),
                    ):
                        MODULE.read_whale_contract()

    def test_whale_contract_rejects_organic_mode_drift(self):
        contract = json.loads(MODULE.WHALE_PROFILE.read_text(encoding="utf-8"))
        required_fields = (
            "backend",
            "base_backend",
            "manifest",
            "voice_model_manifest",
            "voice_model_manifest_sha256",
            "trajectory_count",
            "source_family_count",
            "trajectory_selection",
            "evaluation",
            "note_range",
            "tuning",
            "keyboard_slot_count",
            "preset_count",
            "control_key_count",
            "voice_count",
            "permanent_noise_layer",
            "long_phrase_playback",
            "organic_features",
            "temporal_articulation",
            "low_register",
            "maximum_additional_pitch_drift_cents",
            "comparison",
            "hold",
            "legato",
            "detached_retrigger",
            "repeated_note",
            "pitch_bend_range_semitones",
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = pathlib.Path(temporary_directory) / "whale.json"
            for field in required_fields:
                with self.subTest(field=field):
                    drifted = json.loads(json.dumps(contract))
                    original = drifted["voice_modes"]["organic"][field]
                    if isinstance(original, bool):
                        replacement = not original
                    elif isinstance(original, int):
                        replacement = original + 1
                    elif isinstance(original, list):
                        replacement = [*original, "drift"]
                    else:
                        replacement = f"{original}-drift"
                    drifted["voice_modes"]["organic"][field] = replacement
                    path.write_text(json.dumps(drifted), encoding="utf-8")
                    with (
                        mock.patch.object(MODULE, "WHALE_PROFILE", path),
                        self.assertRaisesRegex(
                            MODULE.ControlError, "organischen 88-Tasten"
                        ),
                    ):
                        MODULE.read_whale_contract()

    def test_whale_contract_rejects_schema_and_truth_boundary_drift(self):
        contract = json.loads(MODULE.WHALE_PROFILE.read_text(encoding="utf-8"))
        cases = (
            ("schema_version", 2, "Schemavertrag"),
            ("kind", "foreign_profile", "Schemavertrag"),
            ("voice_model", "sample-zones", "Schemavertrag"),
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = pathlib.Path(temporary_directory) / "whale.json"
            for field, value, message in cases:
                with self.subTest(field=field):
                    drifted = json.loads(json.dumps(contract))
                    drifted[field] = value
                    path.write_text(json.dumps(drifted), encoding="utf-8")
                    with (
                        mock.patch.object(MODULE, "WHALE_PROFILE", path),
                        self.assertRaisesRegex(MODULE.ControlError, message),
                    ):
                        MODULE.read_whale_contract()
            drifted = json.loads(json.dumps(contract))
            drifted["truth_boundary"]["biological_voice_model_claim"] = True
            path.write_text(json.dumps(drifted), encoding="utf-8")
            with (
                mock.patch.object(MODULE, "WHALE_PROFILE", path),
                self.assertRaisesRegex(MODULE.ControlError, "Wahrheitsgrenze"),
            ):
                MODULE.read_whale_contract()

    def test_static_surface_has_unique_ids_and_no_inline_code(self):
        parser = SurfaceParser()
        parser.feed((ROOT / "ui" / "index.html").read_text())
        self.assertEqual(len(parser.ids), len(set(parser.ids)))
        self.assertEqual(
            set(parser.routes),
            {"home", "hoeren", "aufnehmen", "spielen", "material", "system"},
        )
        self.assertEqual(parser.inline_handlers, [])
        self.assertNotIn(None, parser.route_labels)
        html = (ROOT / "ui" / "index.html").read_text()
        self.assertIn('rel="icon" href="data:,"', html)
        self.assertIn('aria-labelledby="motion-toggle-label"', html)
        self.assertIn('aria-describedby="motion-toggle-description"', html)
        self.assertIn('aria-labelledby="auto-refresh-toggle-label"', html)
        self.assertIn('aria-describedby="auto-refresh-toggle-description"', html)
        styles = (ROOT / "ui" / "styles.css").read_text()
        self.assertIn("*::before,", styles)
        self.assertIn("*::after {\n  box-sizing: border-box;", styles)
        javascript = (ROOT / "ui" / "app.js").read_text()
        self.assertNotIn("innerHTML", javascript)
        self.assertNotIn(".style.overflow", javascript)
        self.assertIn("AbortController", javascript)
        self.assertIn("keepDialogFocus", javascript)
        self.assertIn("prefersReducedMotion", javascript)
        self.assertIn("wireDepthPanels", javascript)
        self.assertIn("openDepthFocus", javascript)
        self.assertIn('fetchJson("/api/v1/replay"', javascript)
        lesson_javascript = (ROOT / "ui" / "whale-lesson.js").read_text()
        self.assertIn('fetchJson("/api/v1/whale/lesson"', lesson_javascript)
        self.assertIn('audio.addEventListener("play"', lesson_javascript)
        self.assertIn("stopLessonAudio(audio)", lesson_javascript)
        self.assertIn("trackLessonAudio(audio)", lesson_javascript)
        self.assertIn("--mint-border:", styles)
        self.assertIn("border-color: var(--mint-border);", styles)
        self.assertIn('id="whale-learning-lesson"', html)
        self.assertIn('"snapshot_busy"', javascript)
        self.assertIn("Backend beschäftigt", javascript)
        self.assertIn('fetchJson("/api/v1/actions/recording"', javascript)
        self.assertIn('fetchJson("/api/v1/actions/whale"', javascript)
        self.assertIn('fetchJson("/api/v1/actions/operating-mode"', javascript)
        self.assertIn('fetchJson("/api/v1/actions/pioneer"', javascript)
        self.assertEqual(javascript.count("/api/v1/actions/"), 6)

    def test_static_surface_prioritizes_compact_functional_controls(self):
        html = (ROOT / "ui" / "index.html").read_text()
        self.assertNotIn("hero-card", html)
        self.assertNotIn("page-intro", html)
        self.assertNotIn("boundary-card", html)
        self.assertNotIn("Was möchtest du hören oder machen?", html)
        self.assertIn("Was möchtest du tun?", html)
        self.assertIn('id="home-metrics"', html)
        self.assertIn('id="home-actions"', html)
        self.assertIn('id="home-signal-flow"', html)
        self.assertIn('id="deployment-status"', html)
        self.assertIn('id="system-summary"', html)
        self.assertIn('class="truth-strip"', html)
        self.assertIn("data-depth-panel", html)
        self.assertIn('id="replay-scenario"', html)
        self.assertIn('id="whale-lesson-summary"', html)
        self.assertIn('data-focus-kind="whale-learning"', html)
        self.assertNotIn('data-route="diagnose"', html)
        self.assertNotIn('data-route="einstellungen"', html)

        styles = (ROOT / "ui" / "styles.css").read_text()
        self.assertNotIn(".hero-card", styles)
        self.assertNotIn(".page-intro", styles)
        self.assertIn(".overview-grid", styles)
        self.assertIn(".home-command-grid", styles)
        self.assertIn(".home-action-grid", styles)
        self.assertIn(".home-signal-flow", styles)
        self.assertIn(".signal-topology", styles)
        self.assertIn(".truth-strip", styles)
        self.assertIn(".depth-panel", styles)
        self.assertIn(".replay-grid", styles)
        self.assertIn("grid-template-columns: repeat(2, minmax(0, 1fr));", styles)

        javascript = (ROOT / "ui" / "app.js").read_text()
        self.assertIn('href: "#hoeren"', javascript)
        self.assertIn('href: "#aufnehmen"', javascript)
        self.assertIn('href: "#spielen"', javascript)
        self.assertIn('byId("home-metrics")', javascript)
        self.assertNotIn('byId("home-readiness")', javascript)
        self.assertIn("homeAttentionItems", javascript)
        self.assertIn('priority: "secondary"', javascript)
        self.assertIn('byId("deployment-status")', javascript)
        self.assertIn('klaenge: "material"', javascript)
        self.assertIn('now: "home"', javascript)
        self.assertIn('setups: "home"', javascript)
        self.assertIn('library: "material"', javascript)
        self.assertIn('installTaskWorkspaceLayout', javascript)
        self.assertIn('diagnose: "system"', javascript)
        self.assertIn('["Rate", graph.force_rate_hz', javascript)
        self.assertIn('["Quantum",', javascript)

    def test_listening_workspace_shows_both_physical_playback_chains(self):
        html = (ROOT / "ui" / "index.html").read_text()
        javascript = (ROOT / "ui" / "app.js").read_text()
        styles = (ROOT / "ui" / "styles.css").read_text()
        signal_path = json.loads((ROOT / "inventory" / "signal-path.v1.json").read_text())
        profiles = json.loads((ROOT / "profiles" / "audio-profiles.v1.json").read_text())
        profile_contracts = json.loads((ROOT / "profiles" / "audio-profile-contracts.v1.json").read_text())
        physical_facts = json.loads((ROOT / "inventory" / "physical-facts.v1.json").read_text())

        self.assertIn("Hörmodi", html)
        self.assertIn('listeningTopology(', javascript)
        self.assertIn('listeningPathCard("Kopfhörer · Referenz"', javascript)
        self.assertIn('listeningPathCard("Lautsprecher · Receiver"', javascript)
        self.assertIn('"Quelle · Desktop"', javascript)
        self.assertIn('"Heim-PC / Qobuz"', javascript)
        self.assertIn('"Quelle · Mobil"', javascript)
        self.assertIn('"iPad / Handy"', javascript)
        self.assertIn('mögliche Wiedergabequelle · Anschlussweg offen', javascript)
        self.assertIn('"Zentraler Knoten"', javascript)
        self.assertIn(
            'homePhysicalTruthReadable = doctor.status === "ok" && Array.isArray(doctor.physical_unknowns)',
            javascript,
        )
        self.assertIn('homeUnknownFacts.has("motu_output_to_lake_people")', javascript)
        self.assertIn('homeUnknownFacts.has("focal_connected_output")', javascript)
        self.assertIn('homeUnknownFacts.has("pioneer_pc_connection")', javascript)
        self.assertIn(
            '"MOTU Monitor Out (MOTU-seitig TRS belegt) · Lake People / Focal: physischer Weg offen"',
            javascript,
        )
        self.assertIn(
            '"MOTU RCA/Cinch (MOTU-seitig belegt) · Verbindung zum Pioneer physisch offen · Lautsprecherzuordnung offen"',
            javascript,
        )
        self.assertNotIn(
            '"MOTU Monitor Out (MOTU-seitig TRS belegt) → Lake People → Focal"',
            javascript,
        )
        self.assertNotIn(
            '"MOTU RCA/Cinch (spiegelt Monitor 1/2) → Pioneer → ELAC/Canton"',
            javascript,
        )
        self.assertIn('"zentraler Hörknoten"', javascript)
        self.assertIn(
            'Zwischen gemeinsamem Desktop-Pfad und geprüftem Qobuz-Referenzpfad wechseln',
            javascript,
        )
        self.assertNotIn('homeSignalNode("Quelle", "Qobuz / Desktop"', javascript)
        self.assertNotIn('gemeinsamer Ausgangspunkt', javascript)
        self.assertNotIn('"PC-Ausgang",\n        "Heim-PC"', javascript)
        self.assertIn('"Pioneer VSX-830-K"', javascript)
        self.assertIn('"Lautsprecher"', javascript)
        self.assertIn("2× ELAC FS 109.2", javascript)
        self.assertIn("Canton Center + 4 Satelliten", javascript)
        self.assertIn("kein Subwoofer", javascript)
        self.assertIn("aktive Zuordnung offen", javascript)
        self.assertIn(".listening-path-flow", styles)
        self.assertIn(".listening-topology", styles)
        self.assertIn(".listening-input-grid", styles)
        self.assertIn(".listening-hub-stage", styles)
        self.assertIn(".listening-branch-grid", styles)
        self.assertNotIn(".listening-split-marker", styles)
        self.assertNotIn("2 Ausgabeäste", javascript)
        speaker_system = next(
            node for node in signal_path["nodes"] if node.get("id") == "pioneer-speaker-system"
        )
        self.assertEqual(speaker_system["type"], "speaker-system")
        self.assertEqual(speaker_system["verification"], "user-declared")
        self.assertFalse(speaker_system["subwoofer"])
        self.assertEqual(len(speaker_system["components"]), 3)
        self.assertTrue(
            any(
                edge.get("from") == "pioneer-vsx-830-k"
                and edge.get("to") == "pioneer-speaker-system"
                and edge.get("verification") == "user-declared-unresolved"
                for edge in signal_path["edges"]
            )
        )
        self.assertTrue(
            any(
                edge.get("from") == "motu-m2"
                and edge.get("to") == "pioneer-vsx-830-k"
                and edge.get("verification") == "human-visual"
                for edge in signal_path["edges"]
            )
        )
        self.assertFalse(
            any(
                edge.get("from") == "heim-pc" and edge.get("to") == "pioneer-vsx-830-k"
                for edge in signal_path["edges"]
            )
        )
        receiver_profile = profiles["profiles"]["receiver"]
        self.assertEqual(receiver_profile["required_hardware"], ["motu_m2"])
        self.assertEqual(receiver_profile["desired"]["default_sink"], "motu-m2")
        self.assertIn("über MOTU M2", receiver_profile["purpose"])
        receiver_contract = profile_contracts["profiles"]["receiver"]
        self.assertEqual(receiver_contract["devices"], ["motu_m2", "pioneer_vsx_830_k"])
        self.assertEqual(receiver_contract["sink"], "motu-m2")
        self.assertIn("MOTU M2", physical_facts["facts"]["pioneer_pc_connection"]["prompt"])

    def test_visual_system_v2_has_functional_zones_and_readable_signal_paths(self):
        html = (ROOT / "ui" / "index.html").read_text()
        javascript = (ROOT / "ui" / "app.js").read_text()
        styles = (ROOT / "ui" / "styles.css").read_text()

        self.assertIn('id="view-description"', html)
        for zone in ("home", "listening", "recording", "playing", "library", "system"):
            self.assertIn(f'data-zone="{zone}"', html)
        self.assertIn('class="workspace-zone profile-zone"', html)
        self.assertIn('id="listening-profile-title">Receiver und Hörprofile</h3>', html)

        self.assertIn('document.documentElement.dataset.activeRoute = route;', javascript)
        self.assertIn('byId("view-description").textContent = ROUTES[route].description;', javascript)
        self.assertIn('const SIGNAL_GLYPHS = Object.freeze({', javascript)
        self.assertIn('`listening-path-card is-${tone}`', javascript)
        self.assertIn('"receiver"),', javascript)
        self.assertIn('"metric-card listen-metric-card"', javascript)
        visual = styles.index("/* Audiozentrale visual system v2")
        self.assertGreater(visual, styles.index(".home-signal-node strong,"))
        visual_css = styles[visual:]
        self.assertIn('.listen-metric-card > .metric-glyph {', visual_css)
        icon_css = visual_css.split('.listen-metric-card > .metric-glyph {', 1)[1].split('}', 1)[0]
        self.assertIn('display: grid;', icon_css)
        self.assertIn('place-items: center;', icon_css)
        self.assertIn('align-self: start;', icon_css)
        self.assertIn('margin: 0;', icon_css)
        self.assertIn('font-size: 1rem;', icon_css)
        self.assertIn('line-height: 1;', icon_css)

        for token in (
            "--listen-accent:",
            "--receiver-accent:",
            "--record-accent:",
            "--play-accent:",
            "--library-accent:",
            "--system-accent:",
        ):
            self.assertIn(token, visual_css)
        self.assertIn('.listening-path-card.is-reference', visual_css)
        self.assertIn('.listening-path-card.is-receiver', visual_css)
        self.assertIn('.listening-path-card .home-signal-node.attention {', visual_css)
        attention_block = visual_css.split(
            '.listening-path-card .home-signal-node.attention {', 1
        )[1].split('}', 1)[0]
        self.assertIn('border-left-color: var(--red);', attention_block)
        self.assertIn('white-space: normal;', visual_css)
        self.assertIn('overflow-wrap: anywhere;', visual_css)
        self.assertIn('@media (max-width: 1360px)', visual_css)
        self.assertIn('.listening-path-flow { grid-template-columns: repeat(2, minmax(0, 1fr)); }', visual_css)
        self.assertIn('@media (max-width: 620px)', visual_css)
        topology_css = styles[styles.index("/* Listening topology v3"):]
        self.assertIn('.listening-input-grid {', topology_css)
        self.assertIn('grid-template-columns: repeat(2, minmax(0, 1fr));', topology_css)
        self.assertIn('.listening-branch-grid {', topology_css)
        branch_grid_block = topology_css.split('.listening-branch-grid {', 1)[1].split('}', 1)[0]
        self.assertIn('--branch-rise: 30px;', branch_grid_block)
        self.assertIn('padding-top: var(--branch-rise);', branch_grid_block)
        branch_rail_block = topology_css.split('.listening-branch-grid::before {', 1)[1].split('}', 1)[0]
        self.assertIn('top: 0;', branch_rail_block)
        self.assertIn('linear-gradient(90deg, var(--listen-accent), var(--receiver-accent))', branch_rail_block)
        branch_stem_block = topology_css.split(
            '.listening-branch-grid .listening-path-card::before {', 1
        )[1].split('}', 1)[0]
        self.assertIn('top: calc(-1 * var(--branch-rise));', branch_stem_block)
        self.assertIn('height: calc(var(--branch-rise) + 1px);', branch_stem_block)
        self.assertIn('.listening-branch-grid .listening-path-flow {', topology_css)
        branch_flow_block = topology_css.split(
            '.listening-branch-grid .listening-path-flow {', 1
        )[1].split('}', 1)[0]
        self.assertIn('grid-template-columns: minmax(0, 1fr);', branch_flow_block)
        self.assertIn('gap: 18px;', branch_flow_block)
        branch_chain_connector = topology_css.split(
            '.listening-branch-grid .home-signal-node + .home-signal-node::before {', 1
        )[1].split('}', 1)[0]
        self.assertIn('display: block;', branch_chain_connector)
        self.assertIn('top: -18px;', branch_chain_connector)
        self.assertIn('left: 50%;', branch_chain_connector)
        self.assertIn('width: 1px;', branch_chain_connector)
        self.assertIn('height: 18px;', branch_chain_connector)
        self.assertIn('transform: translateX(-50%);', branch_chain_connector)
        input_stage_block = topology_css.split('.listening-input-stage {', 1)[1].split('}', 1)[0]
        self.assertIn('width: 100%;', input_stage_block)
        input_grid_block = topology_css.split('.listening-input-grid {', 1)[1].split('}', 1)[0]
        self.assertIn('gap: 18px;', input_grid_block)
        self.assertNotIn('width: min(100%, 760px);', topology_css)
        self.assertGreaterEqual(topology_css.count('right: calc(25% - 4.5px);'), 2)
        self.assertGreaterEqual(topology_css.count('left: calc(25% - 4.5px);'), 2)
        for connector_selector in (
            '.listening-input-grid .home-signal-node::after {',
            '.listening-hub-stage::before,\n.listening-hub-stage::after {',
            '.listening-branch-grid .listening-path-card::before {',
        ):
            connector_block = topology_css.split(connector_selector, 1)[1].split('}', 1)[0]
            self.assertIn('transform: translateX(-50%);', connector_block)
        input_connector_block = topology_css.split(
            '.listening-input-grid .home-signal-node::after {', 1
        )[1].split('}', 1)[0]
        self.assertIn('left: calc(50% - 0.5px);', input_connector_block)

    def test_auto_refresh_policy_blocks_dialogs_and_audio_actions(self):
        javascript = (ROOT / "ui" / "app.js").read_text()
        policy_start = javascript.index("function autoRefreshBlocked()")
        policy_end = javascript.index("function autoRefreshTick()", policy_start)
        policy = javascript[policy_start:policy_end]
        self.assertNotIn("activeElement", policy)
        self.assertIn('!byId("dialog-backdrop").hidden', policy)
        self.assertIn("state.loading", policy)
        self.assertIn("state.interactionUntil", policy)
        self.assertIn("state.recordingActionPending", policy)
        self.assertIn("state.h2ActionPending", policy)
        self.assertNotIn("state.h2AnnotationDrafts.size", policy)
        self.assertIn("state.whaleActionPending", policy)
        self.assertIn("state.replayPlaying", policy)
        self.assertIn("recordingPlaybackActive()", policy)
        self.assertIn('document.querySelectorAll("audio.recording-player, audio.h2-audio")', javascript)
        self.assertIn("!audio.paused && !audio.ended", javascript)
        self.assertIn("runWhaleAction", javascript)

        self.assertIn("function recordingLibraryActionsAllowed()", javascript)
        self.assertIn("localRecordingLibraryActionsAllowed()", javascript)
        self.assertIn("remoteRecordingLibraryActionsAllowed()", javascript)
        library_gate_start = javascript.index("function localRecordingLibraryActionsAllowed()")
        library_gate_end = javascript.index("function localWhaleActionsAllowed()", library_gate_start)
        library_gate = javascript[library_gate_start:library_gate_end]
        self.assertNotIn("recording?.actionable", library_gate)
        self.assertIn("function whaleActionsAllowed()", javascript)
        self.assertIn("directLoopbackControlOrigin()", javascript)
        self.assertIn("state.remoteBridgeProjection !== true", javascript)
        self.assertIn("state.snapshot?.capabilities?.whale_control === true", javascript)
        self.assertNotIn("WHALE_ACTION_TIMEOUT_MS", javascript)
        self.assertIn('fetchJson("/api/v1/actions/recording"', javascript)
        self.assertIn('fetchJson("/api/v1/actions/whale"', javascript)
        self.assertIn('fetchJson("/api/v1/actions/operating-mode"', javascript)
        self.assertIn('fetchJson("/api/v1/actions/pioneer"', javascript)
        self.assertEqual(javascript.count("/api/v1/actions/"), 6)
        self.assertIn("state.replayPlaying", javascript)
        self.assertIn("stopReplay", javascript)

    def test_qobuz_handoff_ui_preserves_observed_motu_owner_class(self):
        javascript = (ROOT / "ui" / "app.js").read_text(encoding="utf-8")
        self.assertIn('qobuzActivation.motu_playback_owner === "pipewire"', javascript)
        self.assertIn('"Browser/PipeWire spielt"', javascript)
        self.assertIn('"Ein anderer MOTU-Client spielt"', javascript)

    def test_operating_mode_ui_keeps_only_uncertain_request_ids(self):
        javascript = (ROOT / "ui" / "app.js").read_text(encoding="utf-8")
        self.assertIn(
            "state.operatingModeRetry?.targetMode === targetMode",
            javascript,
        )
        self.assertIn("return state.operatingModeRetry.requestId", javascript)
        self.assertIn('"operating_mode_transition_uncertain"', javascript)
        self.assertIn('"operating_mode_postcondition_failed"', javascript)
        self.assertIn("function operatingModeFailureNeedsSameRequest(error)", javascript)
        self.assertIn("if (!keepRetry) state.operatingModeRetry = null", javascript)
        self.assertIn("const retryForOtherMode =", javascript)
        self.assertIn(
            "state.operatingModeActionPending ||\n    retryForOtherMode ||",
            javascript,
        )

    def test_pioneer_is_first_and_auto_reads_only_once_on_listening_entry(self):
        javascript = (ROOT / "ui" / "app.js").read_text(encoding="utf-8")
        start = javascript.index("function readOnlyListeningCard(")
        end = javascript.index("function renderProfiles(", start)
        harness = r"""
const assert = require("node:assert/strict");
class Node {
  constructor(tag, cls, text) {
    this.tag = tag; this.cls = cls || ""; this.textContent = text || "";
    this.children = []; this.dataset = {}; this.disabled = false;
    this.classList = {
      add: x => { this.cls += " " + x; },
      remove: x => { this.cls = this.cls.split(" ").filter(y => y !== x).join(" "); },
    };
  }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  setAttribute() {}
  addEventListener() {}
  get childElementCount() { return this.children.length; }
  querySelector(selector) {
    const cls = selector.slice(1);
    for (const node of this.children) {
      if (node.cls.split(" ").includes(cls)) return node;
      const child = node.querySelector(selector);
      if (child) return child;
    }
    return null;
  }
}
function element(tag, cls, text) { return new Node(tag, cls, text); }
function appendText(parent, tag, cls, text) {
  const node = element(tag, cls, text); parent.append(node); return node;
}
const target = element("div");
function byId(id) { return id === "listening-profiles" ? target : null; }
function formatTimestamp(value) { return value; }
function showNotice() {}
function backendAllowed() { return true; }
function directLoopbackControlOrigin() { return true; }
function operatingModeCard(mode) { const n = element("article"); n.dataset.mode = mode.id; return n; }
const state = {route: "home", snapshot: {
  capabilities: {pioneer_read: true, pioneer_control: true},
  service: {action_token: "fixture-local-authority"},
  operating_mode: {modes: [{id:"desktop-listening"},{id:"qobuz-reference"}]}
}};
const requests = [];
async function fetchJson(url, options) {
  requests.push([url, options?.method || "GET"]);
  return {kind:"audio_pioneer_state", state:"available", power:true, power_actions:["on","off"],
    mode:"STEREO", mode_actions:["STEREO","PURE DIRECT"], input_code:"04",
    input_name:"DVD", input_options:[{code:"04",name:"DVD"},{code:"05",name:"TV"}],
    volume_code:82, volume_db:-39.5, muted:true, output_actions:["volume","mute","input"],
    volume_increase_limit_code:161, volume_step_codes:2, input_switch_limit_code:101,
    mcacc:"1", channel_levels_db:{front_left:-1}};
}
""" + javascript[start:end] + r"""
(async () => {
  renderOperatingModeCards();
  assert.equal(requests.length, 0);
  assert.equal(target.children[0].dataset.listeningOutput, "pioneer");
  assert.ok(target.children[0].cls.includes("pioneer-control-card"));
  state.route = "hoeren";
  renderOperatingModeCards();
  await Promise.resolve();
  await Promise.resolve();
  assert.deepEqual(requests, [["/api/v1/pioneer","GET"]]);
  renderOperatingModeCards();
  assert.equal(requests.length, 1);
  const card = target.children[0];
  const controls = card.querySelector(".pioneer-controls");
  assert.deepEqual(controls.children.map(x => x.textContent),
    ["Standby","Leiser","Lauter","Stumm aufheben","Receiver lesen"]);
  assert.equal(controls.children[2].disabled, true);
  assert.equal(card.children.at(-1).tag, "details");
  assert.equal(target.children[1].dataset.mode, "desktop-listening");
  state.remoteBridgeProjection = true;
  renderOperatingModeCards();
  assert.deepEqual(target.children[0].querySelector(".pioneer-controls").children.map(x=>x.textContent),
    ["Receiver lesen"]);
  assert.equal(requests.length, 1);
  console.log("PIONEER_LISTENING_RENDER_PASS");
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-e", harness], check=True,
                                capture_output=True, text=True, timeout=8)
        self.assertIn("PIONEER_LISTENING_RENDER_PASS", result.stdout)
        css = (ROOT / "ui" / "styles.css").read_text(encoding="utf-8")
        self.assertIn("#setup-listening .pioneer-control-card", css)
        self.assertIn("grid-column: 1 / -1", css)
        self.assertIn('if (route !== state.route && route === "hoeren") pioneerAutoReadAttempted = false;', javascript)

    def test_operating_mode_ui_retry_classifier_executes_ambiguity_boundary(self):
        javascript = (ROOT / "ui" / "app.js").read_text(encoding="utf-8")
        start = javascript.index("const OPERATING_MODE_RETRY_ERROR_CODES")
        end = javascript.index("async function runOperatingModeTransition", start)
        helper = javascript[start:end]
        harness = helper + (
            "\nfunction coded(code) {\n"
            "  const error = new Error(\"test\");\n"
            "  error.code = code;\n"
            "  return operatingModeFailureNeedsSameRequest(error);\n"
            "}\n"
            "process.stdout.write(JSON.stringify({\n"
            "  uncoded: operatingModeFailureNeedsSameRequest(new Error(\"network\")),\n"
            "  uncertain: coded(\"operating_mode_transition_uncertain\"),\n"
            "  postcondition: coded(\"operating_mode_postcondition_failed\"),\n"
            "  precondition: coded(\"desktop_transition_precondition_blocked\"),\n"
            "  workload: coded(\"operating_mode_workload_active\"),\n"
            "}));\n"
        )
        completed = subprocess.run(
            ["node", "-e", harness],
            check=True,
            capture_output=True,
            text=True,
            timeout=8,
        )
        self.assertEqual(
            json.loads(completed.stdout),
            {
                "uncoded": True,
                "uncertain": True,
                "postcondition": True,
                "precondition": False,
                "workload": False,
            },
        )

    def test_recording_shortcut_opens_authoritative_action_workspace(self):
        html = (ROOT / "ui" / "index.html").read_text()
        javascript = (ROOT / "ui" / "app.js").read_text()

        self.assertIn('id="view-aufnehmen" data-view="aufnehmen"', html)
        self.assertIn('id="recording-live-host"', html)
        self.assertIn('id="recording-recent-takes"', html)
        self.assertIn('id="library-view"', html)
        self.assertIn('id="library-category-filter"', html)
        self.assertIn('id="library-sort"', html)
        self.assertIn('"Löschen"', javascript)
        self.assertIn('"Wiederherstellen"', javascript)
        self.assertIn('window.confirm(', javascript)
        self.assertIn('id="recording-recent-title">Letzte Takes</h3>', html)
        self.assertIn('href="#material">Alle Aufnahmen</a>', html)
        self.assertEqual(html.count('id="recorder-workspace"'), 1)
        self.assertIn(
            'id="recorder-workspace" tabindex="-1" aria-label="Recorder-Arbeitsbereich"',
            html,
        )
        self.assertIn(
            'byId("recording-live-host").append(byId("now-signal-lanes"));',
            javascript,
        )
        self.assertIn('lanes.filter((lane) => lane.key === "recording")', javascript)
        recent_start = javascript.index("function renderRecordingRecentTakes()")
        recent_end = javascript.index("function captureRecorderInteraction", recent_start)
        recent = javascript[recent_start:recent_end]
        self.assertIn('item.status === "completed"', recent)
        self.assertIn(".slice(0, 3)", recent)
        self.assertIn('item.status === "completed"', recent)
        self.assertIn("appendTakeListenButton(card, item);", recent)
        self.assertIn("audio.src = item.audio_url", javascript)
        self.assertIn('"Klavier + Gesang · Stereo-Mix WAV + MIDI"', javascript)
        self.assertIn('"Stereo-Mix WAV: Gesang + echter Roland-Klang · MIDI zusätzlich"', javascript)
        self.assertIn('"Klavier: MIDI-only · Gesang WAV (Legacy-Take)"', javascript)
        self.assertIn('"WAV sichern"', javascript)
        self.assertIn('"MIDI sichern"', javascript)
        self.assertIn("renderRecordingRecentTakes();", javascript)
        for label in (
            "Zieldatei",
            "Mikrofon und MOTU",
            "Technischer Audiopfad",
            "Audio- und MIDI-Quellen",
            "Recorder-Werkzeuge",
            "Speicherplatz",
            "Recorder-Zustand",
        ):
            self.assertIn(f'"{label}"', javascript)
        self.assertIn('element("ul", "recording-preflight")', javascript)
        self.assertIn('"voice-level": "Pegelhinweis"', javascript)
        self.assertIn("Aufnahme ist trotzdem möglich", javascript)
        self.assertIn(
            '"Take finalisiert; die WAV-Datei wurde als aktuelle Datei verifiziert."',
            javascript,
        )
        self.assertIn(
            '"Take finalisiert; WAV und Roland-MIDI wurden als aktuelle Dateien verifiziert."',
            javascript,
        )

        controls_start = javascript.index("function renderRecordingControls(")
        controls_end = javascript.index("async function loadRecordingLibrary", controls_start)
        controls = javascript[controls_start:controls_end]
        self.assertEqual(javascript.count("renderRecordingControls("), 2)
        self.assertIn("const writable = recordingActionsAllowed();", controls)
        self.assertIn("stopButton.disabled = !writable || !active", controls)
        self.assertIn(
            'runRecordingAction({ operation: "stop", session_id: session?.session_id })',
            controls,
        )
        for label in ("Aufnahmepfad prüfen", "Aufnahme starten", "Stop", "Recovery"):
            with self.subTest(label=label):
                self.assertEqual(controls.count(f'"{label}"'), 1)
                self.assertNotIn(f">{label}</button>", html)

        permission_start = javascript.index("function localRecordingActionsAllowed()")
        permission_end = javascript.index("function recordingStatusLabel", permission_start)
        permission = javascript[permission_start:permission_end]
        self.assertIn("state.snapshot?.recording?.actionable === true", permission)
        self.assertIn('typeof state.snapshot?.service?.action_token === "string"', permission)
        self.assertIn("state.snapshot.service.action_token.length >= 16", permission)

        action_start = javascript.index("async function postRecordingAction(")
        action_end = javascript.index("async function runRecordingAction", action_start)
        action = javascript[action_start:action_end]
        self.assertIn("RECORDING_LIBRARY_ACTIONS.has(payload?.operation)", action)
        self.assertIn("recordingLibraryActionsAllowed()", action)
        self.assertIn("recordingActionsAllowed()", action)
        self.assertIn("if (!allowed)", action)
        self.assertIn('"X-Audio-Control-Token": state.snapshot.service.action_token', action)
        self.assertIn('"X-Audio-Bridge-Session": state.remoteWhaleSessionToken', action)
        self.assertIn('/bridge/v1/actions/recording', action)

    def test_recording_library_controls_lock_while_an_action_is_pending(self):
        javascript = (ROOT / "ui" / "app.js").read_text()
        helper_start = javascript.index("function syncRecordingLibraryControls()")
        helper_end = javascript.index("async function runRecordingStart()", helper_start)
        helper = javascript[helper_start:helper_end]
        self.assertEqual(javascript.count("syncRecordingLibraryControls();"), 3)
        start_end = javascript.index("async function runRecordingAction(", helper_end)
        start = javascript[helper_end:start_end]
        action_end = javascript.index("function renderRecordingControls(", start_end)
        action = javascript[start_end:action_end]
        for operation in (start, action):
            self.assertLess(
                operation.index("syncRecordingLibraryControls();"),
                operation.index("try {"),
            )
        library_start = javascript.index("function renderLibrary()")
        library_end = javascript.index("async function loadReplay()", library_start)
        library = javascript[library_start:library_end]
        self.assertLess(
            library.index("target.replaceChildren(...cards);"),
            library.index("syncRecordingLibraryControls();"),
        )

        harness = f"""
{helper}
const attributes = {{}};
const controls = [{{ disabled: false }}, {{ disabled: false }}, {{ disabled: false }}];
const target = {{
  setAttribute(name, value) {{ attributes[name] = value; }},
  querySelectorAll(selector) {{
    if (selector !== ".recording-category-select, .recording-take button") {{
      throw new Error(`unexpected selector: ${{selector}}`);
    }}
    return controls;
  }},
}};
const state = {{ recordingActionPending: true }};
function byId(id) {{ return id === "library-takes" ? target : null; }}
syncRecordingLibraryControls();
const pending = {{ busy: attributes["aria-busy"], disabled: controls.map((control) => control.disabled) }};
state.recordingActionPending = false;
syncRecordingLibraryControls();
const settled = {{ busy: attributes["aria-busy"], disabled: controls.map((control) => control.disabled) }};
process.stdout.write(JSON.stringify({{ pending, settled }}));
"""
        completed = subprocess.run(
            ["node", "-e", harness],
            check=True,
            capture_output=True,
            text=True,
        )
        result = json.loads(completed.stdout)
        self.assertEqual(
            result["pending"],
            {"busy": "true", "disabled": [True, True, True]},
        )
        self.assertEqual(
            result["settled"],
            {"busy": "false", "disabled": [True, True, True]},
        )

    def test_task_workspace_focus_reuses_the_live_panel_dom(self):
        html = (ROOT / "ui" / "index.html").read_text()
        javascript = (ROOT / "ui" / "app.js").read_text()
        styles = (ROOT / "ui" / "styles.css").read_text()
        plan = (ROOT / "docs" / "plans" / "audiozentrale-task-workspaces-v1.md").read_text()

        for route in ("home", "hoeren", "aufnehmen", "spielen", "material", "system"):
            with self.subTest(route=route):
                self.assertIn(f'data-route="{route}"', html)
                self.assertIn(f'id="view-{route}"', html)
        self.assertIn("Home → Arbeitsbereich → Fokus", plan)
        self.assertIn("nicht dupliziert", plan)
        self.assertNotIn("focusLines(panel)", javascript)
        self.assertIn('panel.classList.add("is-workspace-focused")', javascript)
        self.assertIn('panel.classList.remove("is-workspace-focused")', javascript)
        self.assertIn('document.body.classList.add("workspace-focus-open")', javascript)
        self.assertIn("keepDepthFocus", javascript)
        self.assertIn('!node.closest("[hidden]")', javascript)
        self.assertIn("body.workspace-focus-open", styles)
        self.assertIn(".depth-panel.is-workspace-focused", styles)

    def test_whale_rerender_preserves_pending_mode_and_keyboard_focus(self):
        javascript = (ROOT / "ui" / "app.js").read_text()
        render_start = javascript.index("function renderWhale()")
        render_end = javascript.index("function selectedWhaleMode()", render_start)
        renderer = javascript[render_start:render_end]

        self.assertIn("whaleModeDraft: null", javascript)
        self.assertIn("state.whaleModeDraft = null", javascript)
        self.assertIn("const selectedMode = state.whaleModeDraft || currentMode", renderer)
        invalidation_start = renderer.index("if (\n    !writable ||")
        invalidation_end = renderer.index("const selectedMode", invalidation_start)
        invalidation = renderer[invalidation_start:invalidation_end]
        self.assertIn("!writable ||", invalidation)
        self.assertIn("state.whaleModeDraft = null", invalidation)
        self.assertIn("input.checked = mode.id === selectedMode", renderer)
        self.assertIn("state.whaleModeDraft = event.target.value", renderer)
        picker_end = renderer.index('const actions = element("div", "card-actions")')
        picker_prefix = renderer[:picker_end]
        self.assertIn("state.whaleModeDraft = event.target.value", picker_prefix)
        self.assertNotIn("input.disabled = state.loading ||", renderer)
        self.assertIn("const focusedMode =", renderer)
        self.assertIn("input.value === focusedMode", renderer)
        self.assertIn("replacement.focus({ preventScroll: true })", renderer)
        self.assertIn('state.route === "spielen"', renderer)

        selected_start = javascript.index("function selectedWhaleMode()")
        selected_end = javascript.index("function setWhalePending", selected_start)
        selected = javascript[selected_start:selected_end]
        self.assertIn('typeof state.whaleModeDraft === "string"', selected)

        action_start = javascript.index("async function runWhaleAction(")
        action_end = javascript.index("function detailRow", action_start)
        action = javascript[action_start:action_end]
        self.assertIn("state.whaleModeDraft = null", action)

    def test_recorder_rerender_preserves_focus_draft_and_workspace_node(self):
        html = (ROOT / "ui" / "index.html").read_text()
        javascript = (ROOT / "ui" / "app.js").read_text()
        self.assertIn('data-lane="recording" data-control="recorder-workspace"', html)

        controls_start = javascript.index("function renderRecordingControls(")
        controls_end = javascript.index("async function loadRecordingLibrary", controls_start)
        controls = javascript[controls_start:controls_end]
        for key in (
            "take-name",
            "maximum-seconds",
            "plan",
            "start",
            "stop",
            "recovery",
        ):
            with self.subTest(control=key):
                self.assertEqual(controls.count(f'dataset.control = "{key}"'), 1)
        self.assertIn('nameInput.addEventListener("input", () => invalidatePlan({ nameEdited: true }))', controls)
        self.assertIn('durationInput.addEventListener("input", () => invalidatePlan())', controls)
        self.assertIn("name: nameInput.value", controls)
        self.assertIn("automaticName: nameEdited ? false", controls)

        lanes_start = javascript.index("function renderActiveLanes(")
        lanes_end = javascript.index("function homeProfile(", lanes_start)
        lanes = javascript[lanes_start:lanes_end]
        self.assertNotIn('byId("now-signal-lanes").replaceChildren', lanes)
        self.assertIn("existingCards.get(lane.key)", lanes)
        self.assertIn("reconcileKeyedChildren(container, cards)", lanes)
        self.assertIn(
            "restoreRecorderInteraction(workspace, interaction, { preserveDraft })",
            lanes,
        )

        action_start = javascript.index("async function runRecordingAction(")
        action_end = javascript.index("function renderRecordingControls(", action_start)
        action = javascript[action_start:action_end]
        self.assertIn("renderActiveLanes({ preserveDraft: false })", action)
        self.assertIn("renderAll({ preserveRecorderDraft: false })", action)

        helpers_start = javascript.index("function captureRecorderInteraction(")
        helpers_end = javascript.index("function renderActiveLanes(", helpers_start)
        helpers = javascript[helpers_start:helpers_end]
        harness = f"""
{helpers}
const events = [];
const active = {{
  dataset: {{ control: "take-name" }},
  value: "draft-name.wav",
  selectionStart: 2,
  selectionEnd: 8,
  selectionDirection: "forward",
}};
const control = {{
  dataset: {{ control: "take-name" }},
  value: "authoritative.wav",
  disabled: false,
  closest() {{ return null; }},
  focus() {{ events.push("control-focus"); }},
  setSelectionRange(start, end, direction) {{
    events.push(["selection", start, end, direction]);
  }},
}};
const workspace = {{
  dataset: {{ control: "recorder-workspace" }},
  contains(node) {{ return node === active || node === workspace; }},
  querySelectorAll() {{ return [control]; }},
  focus() {{ events.push("workspace-focus"); }},
}};
globalThis.document = {{ activeElement: active }};
const interaction = captureRecorderInteraction(workspace);
restoreRecorderInteraction(workspace, interaction, {{ preserveDraft: true }});
const passive = {{ value: control.value, events: [...events] }};

control.value = "new-authoritative.wav";
events.length = 0;
restoreRecorderInteraction(workspace, interaction, {{ preserveDraft: false }});
const action = {{ value: control.value, events: [...events] }};

control.disabled = true;
events.length = 0;
restoreRecorderInteraction(workspace, interaction, {{ preserveDraft: true }});
const fallback = [...events];

control.disabled = false;
workspace.querySelectorAll = () => [];
events.length = 0;
restoreRecorderInteraction(workspace, interaction, {{ preserveDraft: true }});
const missing = [...events];

document.activeElement = workspace;
events.length = 0;
const workspaceInteraction = captureRecorderInteraction(workspace);
restoreRecorderInteraction(workspace, workspaceInteraction, {{ preserveDraft: true }});
const routeFocus = [...events];

let recorderRemoved = false;
const listening = {{ remove() {{ remove(this); }} }};
const playing = {{ remove() {{ remove(this); }} }};
const stale = {{ remove() {{ remove(this); }} }};
const recorder = {{ remove() {{ recorderRemoved = true; remove(this); }} }};
const parent = {{
  children: [listening, stale, recorder],
  insertBefore(child, reference) {{
    const oldIndex = this.children.indexOf(child);
    if (oldIndex >= 0) this.children.splice(oldIndex, 1);
    const index = reference === null ? this.children.length : this.children.indexOf(reference);
    this.children.splice(index, 0, child);
  }},
}};
function remove(child) {{
  const index = parent.children.indexOf(child);
  if (index >= 0) parent.children.splice(index, 1);
}}
reconcileKeyedChildren(parent, [listening, playing, recorder]);
const keyed = {{
  order: parent.children.map((child) =>
    child === listening ? "listening" : child === playing ? "playing" : "recording"
  ),
  recorderRemoved,
}};
process.stdout.write(JSON.stringify({{ passive, action, fallback, missing, routeFocus, keyed }}));
"""
        completed = subprocess.run(
            ["node", "-e", harness],
            check=True,
            capture_output=True,
            text=True,
        )
        result = json.loads(completed.stdout)
        self.assertEqual(result["passive"]["value"], "draft-name.wav")
        self.assertEqual(
            result["passive"]["events"],
            ["control-focus", ["selection", 2, 8, "forward"]],
        )
        self.assertEqual(result["action"], {
            "value": "new-authoritative.wav",
            "events": ["control-focus"],
        })
        self.assertEqual(result["fallback"], ["workspace-focus"])
        self.assertEqual(result["missing"], ["workspace-focus"])
        self.assertEqual(result["routeFocus"], ["workspace-focus"])
        self.assertEqual(
            result["keyed"],
            {
                "order": ["listening", "playing", "recording"],
                "recorderRemoved": False,
            },
        )

    def test_home_view_preserves_unreadable_whale_truth(self):
        javascript = (ROOT / "ui" / "app.js").read_text()
        home_start = javascript.index("function renderHome()")
        home_end = javascript.index("function insightCard", home_start)
        home = javascript[home_start:home_end]
        self.assertIn('snapshot.whale.status === "ok"', home)
        self.assertIn('"Walstatus nicht lesbar"', home)
        self.assertIn('"Bibliothek verfügbar · Livezustand nicht lesbar"', home)
        self.assertNotIn('"Replay verfügbar · Livezustand nicht lesbar"', home)

    def test_home_qobuz_reference_status_is_evidence_bound(self):
        javascript = (ROOT / "ui" / "app.js").read_text()
        home_start = javascript.index("function renderHome()")
        home_end = javascript.index("function insightCard", home_start)
        home = javascript[home_start:home_end]
        self.assertIn("doctor.streaming_sources?.qobuz", home)
        self.assertIn("snapshot.operating_mode || {}", home)
        self.assertIn(
            "operatingMode.truth_boundary?.track_native_proven === true", home
        )
        self.assertIn('qobuzProvider === "qbzd-qconnect"', home)
        self.assertIn(
            '"Qobuz Connect bereit · aktueller Track-Native-Beleg offen"', home
        )
        self.assertIn('qobuzModeCard.state === "recovering"', home)
        self.assertIn("TRACK-NATIVE ✓", home)
        self.assertIn("toFixed(qobuzRate % 1000 === 0 ? 0 : 1)", home)
        self.assertIn('qobuzSourceTone = "attention"', home)
        self.assertNotIn("proofStateDetail", home)
        self.assertNotIn("snapshot.qobuz_recovery", home)
        self.assertNotIn("BITPERFEKT ✓", home)
        diagnostics = javascript[
            javascript.index("function renderDiagnostics()") : javascript.index(
                "function renderSettings()"
            )
        ]
        self.assertIn('"Qobuz PCM"', diagnostics)
        self.assertIn('"Qobuz Recovery"', diagnostics)
        self.assertIn('"QBZD-Provider"', diagnostics)
        self.assertIn("Nur Dienststatus · kein Wiedergabebeleg", diagnostics)
        self.assertIn("qobuz.rate_proof_state", diagnostics)

    def test_home_attention_filters_context_free_diagnostics(self):
        javascript = (ROOT / "ui" / "app.js").read_text()
        attention_start = javascript.index("function homeAttentionItems")
        attention_end = javascript.index("const SIGNAL_GLYPHS", attention_start)
        attention = javascript[attention_start:attention_end]
        self.assertIn('warning.code === "voice-source-not-motu"', attention)
        self.assertIn('presence.observed?.motu_m2 === true', attention)
        self.assertIn('warning.code?.startsWith("qobuz-") && qobuzConfigured', attention)
        self.assertIn('warning.severity === "high"', attention)
        self.assertNotIn('"high-live-quantum"', attention)
        self.assertNotIn('"bluetooth-service-inactive"', attention)
        self.assertIn("return items.slice(0, 2);", attention)

        home_start = javascript.index("function renderHome()")
        home_end = javascript.index("function insightCard", home_start)
        home = javascript[home_start:home_end]
        self.assertIn("insightHost.hidden = attention.length === 0", home)
        self.assertIn('"MOTU M2 verbinden · dann Desktop, Spotify oder Browser"', home)

    def test_home_task_status_uses_runtime_actionability_not_profile_gates(self):
        javascript = (ROOT / "ui" / "app.js").read_text()
        home_start = javascript.index("function renderHome()")
        home_end = javascript.index("function insightCard", home_start)
        home = javascript[home_start:home_end]

        self.assertIn('recordingModeCard.state === "recovering"', home)
        self.assertIn('recording.status === "recovery-required"', home)
        self.assertIn("recording.session?.recovery_required === true", home)
        self.assertIn(
            "const recordingReady = motuObserved && recordingActionsAllowed() && !recordingRecovering;",
            home,
        )
        self.assertIn('performanceModeCard.state === "attention"', home)
        self.assertIn('performanceModeCard.reason === "performance-start-required"', home)
        self.assertIn("rolandObserved &&", home)
        self.assertIn("whaleActionsAllowed();", home)
        self.assertNotIn("const playingReady = rolandObserved && whaleActionsAllowed();", home)
        self.assertIn('performanceModeCard.state === "ready" && performanceModeCard.activity === "playing"', home)
        self.assertIn("status: performancePlaying", home)
        self.assertIn("tone: performancePlaying || playingReady", home)
        self.assertNotIn("status: activeWhale", home)
        self.assertIn('? "Recovery"', home)
        self.assertIn('? "bereit"', home)
        self.assertIn('playingReady ? "bereit" : "prüfen"', home)
        self.assertIn('"qobuz-reference": "Qobuz direkt"', home)
        self.assertIn('"desktop-listening": "Desktop gemischt"', home)
        self.assertIn('recording: "Aufnahme"', home)
        self.assertIn('performance: "Roland / Buckelwal"', home)
        self.assertIn('["Signalweg", activeSignalLabel, operatingMode.active_signal_path?.state || "unbekannt"]', home)
        self.assertIn('"MOTU M2 erkannt · Recordersteuerung prüfen"', home)
        self.assertIn('"Roland FP-30X erkannt · Spielsteuerung prüfen"', home)
        self.assertNotIn("recordingProfile.label", home)
        self.assertNotIn("playingProfile.label", home)
        self.assertNotIn("function homeProfileStatus", javascript)

    def test_sound_library_requires_confirmed_active_whale_truth(self):
        javascript = (ROOT / "ui" / "app.js").read_text()
        sounds_start = javascript.index("function renderSounds()")
        sounds_end = javascript.index("function soundModeDescription", sounds_start)
        sounds = javascript[sounds_start:sounds_end]
        self.assertIn(
            'whale.status === "ok" && whale.service?.active === true',
            sounds,
        )
        self.assertIn("? whale.service.voice_mode", sounds)
        self.assertIn(": null;", sounds)

    def test_live_telemetry_is_bound_to_the_service_lifetime(self):
        controller = MODULE.AudioControl(
            runner=FakeRunner(),
            action_token="test-token",
            cache_seconds=0,
            telemetry=stub_telemetry_hub(),
        )
        self.assertFalse(controller.telemetry.running)
        started = controller.start_telemetry()
        try:
            self.assertEqual(started["state"], "running")
            self.assertTrue(controller.telemetry.running)
            self.assertEqual(
                controller.telemetry.control.snapshot()["accepted_total"], 1
            )
        finally:
            stopped = controller.stop_telemetry()
        self.assertEqual(stopped["state"], "stopped")
        self.assertEqual(stopped["timed_out"], 0)
        self.assertFalse(controller.telemetry.running)
        self.assertEqual(controller.stop_telemetry()["state"], "already-stopped")

    def test_broken_telemetry_never_blocks_the_control_service(self):
        controller = MODULE.AudioControl(
            runner=FakeRunner(),
            action_token="test-token",
            cache_seconds=0,
            telemetry=None,
        )
        self.assertIsNone(controller.telemetry)
        self.assertEqual(controller.start_telemetry()["state"], "unavailable")
        self.assertEqual(controller.stop_telemetry()["state"], "unavailable")
        with self.assertRaises(MODULE.ControlError):
            controller.telemetry_snapshot()
        snapshot = controller.snapshot(refresh=True)
        self.assertFalse(snapshot["capabilities"]["live_telemetry"])
        self.assertEqual(snapshot["summary"]["runtime_state"], "healthy")

        with mock.patch.object(
            MODULE.load_live_telemetry(),
            "build_default_hub",
            side_effect=RuntimeError("telemetry core is broken"),
        ):
            degraded = MODULE.AudioControl(runner=FakeRunner(), cache_seconds=0)
        self.assertIsNone(degraded.telemetry)
        self.assertEqual(degraded.start_telemetry()["state"], "unavailable")


    def test_live_telemetry_import_failure_is_lazy_and_degrades_service_validation(self):
        real_spec_from_file_location = importlib.util.spec_from_file_location

        class FailingLoader:
            def create_module(self, _spec):
                return None

            def exec_module(self, _module):
                raise SystemExit("broken optional telemetry module")

        def spec_factory(name, location, *args, **kwargs):
            if name == "audio_control_live_telemetry":
                return importlib.util.spec_from_loader(name, FailingLoader())
            return real_spec_from_file_location(name, location, *args, **kwargs)

        module_name = "audio_control_lazy_telemetry_failure_test"
        fresh_spec = real_spec_from_file_location(
            module_name, ROOT / "scripts" / "audio_control.py"
        )
        fresh = importlib.util.module_from_spec(fresh_spec)
        assert fresh_spec and fresh_spec.loader
        previous_modules = {
            name: sys.modules.get(name)
            for name in (
                module_name,
                "audio_control_telemetry_replay",
                "audio_control_whale_learning_lesson",
                "audio_control_live_telemetry",
            )
        }
        sys.modules[module_name] = fresh
        try:
            with mock.patch.object(
                importlib.util,
                "spec_from_file_location",
                side_effect=spec_factory,
            ):
                fresh_spec.loader.exec_module(fresh)
                self.assertIsNone(fresh.AudioControl._build_telemetry())
                degraded = fresh.validate_repository_contract(
                    require_live_telemetry=False
                )
                self.assertEqual(degraded["live_telemetry_streams"], [])
                self.assertEqual(degraded["live_telemetry_safety"], "unavailable")
                with self.assertRaises(fresh.ControlError):
                    fresh.validate_repository_contract()
        finally:
            for name, previous in previous_modules.items():
                if previous is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = previous

    def test_telemetry_snapshot_stays_passive_and_declares_its_boundary(self):
        controller = self.controller()
        telemetry = controller.telemetry_snapshot()
        self.assertEqual(telemetry["kind"], "audio_live_telemetry_snapshot")
        self.assertEqual(telemetry["authority"], "passive-observation")
        self.assertTrue(telemetry["read_only"])
        self.assertFalse(telemetry["authoritative"])
        self.assertFalse(telemetry["running"])
        self.assertEqual(
            {stream["id"] for stream in telemetry["streams"]},
            set(MODULE.LIVE_TELEMETRY.STREAM_IDS),
        )
        for key in (
            "modifies_defaults",
            "modifies_routes",
            "modifies_profiles",
            "modifies_volumes",
            "modifies_links",
        ):
            with self.subTest(key=key):
                self.assertFalse(telemetry["safety"][key])
        self.assertTrue(telemetry["control_channel"]["lossless"])
        self.assertFalse(telemetry["control_channel"]["shares_telemetry_queue"])
        self.assertEqual(self.runner_calls_for_telemetry(controller), [])

    @staticmethod
    def runner_calls_for_telemetry(controller):
        return [
            call
            for call in controller.runner.calls
            if "pw-dump" in call[0] or "pw-top" in call[0]
        ]

    def test_serve_starts_and_stops_telemetry_with_the_service(self):
        events = []

        class RecordingServer:
            def __init__(self, address, controller):
                self.controller = controller

            def __enter__(self):
                return self

            def __exit__(self, *_exception):
                return False

            def serve_forever(self, poll_interval=0.25):
                events.append(("serving", self.controller.telemetry.running))
                raise KeyboardInterrupt

        with (
            mock.patch.object(MODULE, "validate_repository_contract", return_value={}),
            mock.patch.object(MODULE, "AudioControlHTTPServer", RecordingServer),
            mock.patch.object(MODULE, "notify_systemd_ready", return_value=False),
            mock.patch.object(
                MODULE.load_live_telemetry(),
                "build_default_hub",
                side_effect=lambda **kwargs: stub_telemetry_hub(),
            ),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            MODULE.serve(host="127.0.0.1", port=8765, cache_seconds=0)
        self.assertEqual(events, [("serving", True)])
        readiness = json.loads(output.getvalue())
        self.assertEqual(readiness["live_telemetry"], "running")

    def test_repository_contract_binds_the_passive_telemetry_boundary(self):
        report = MODULE.validate_repository_contract()
        self.assertEqual(
            set(report["live_telemetry_streams"]),
            set(MODULE.LIVE_TELEMETRY.STREAM_IDS),
        )
        self.assertEqual(report["live_telemetry_safety"], "passive-observation")

    def test_telemetry_panel_and_polling_are_bound_without_touching_controls(self):
        html = (ROOT / "ui" / "index.html").read_text()
        self.assertIn('id="live-telemetry"', html)
        self.assertIn('id="telemetry-grid"', html)
        self.assertIn('id="telemetry-authority"', html)
        self.assertIn('id="telemetry-detail"', html)

        styles = (ROOT / "ui" / "styles.css").read_text()
        self.assertIn(".telemetry-grid", styles)
        self.assertIn(".telemetry-card.is-stale", styles)
        self.assertIn('.telemetry-chip[data-availability="unavailable"]', styles)

        javascript = (ROOT / "ui" / "app.js").read_text()
        self.assertIn('fetchJson("/api/v1/telemetry"', javascript)
        self.assertIn("scheduleTelemetryPolling", javascript)
        self.assertIn("TELEMETRY_POLL_MS", javascript)
        self.assertIn("telemetryInFlight", javascript)
        self.assertIn("window.setTimeout(telemetryPollTick", javascript)
        self.assertIn("await requestTelemetry()", javascript)
        self.assertIn('document.addEventListener("visibilitychange"', javascript)
        self.assertIn("Number.isFinite", javascript)
        self.assertIn("unvollständige Beobachtung", javascript)
        telemetry_scheduler_start = javascript.index("function requestTelemetry()")
        telemetry_scheduler_end = javascript.index("function renderSounds()", telemetry_scheduler_start)
        telemetry_scheduler = javascript[telemetry_scheduler_start:telemetry_scheduler_end]
        self.assertNotIn("setInterval", telemetry_scheduler)
        loader_start = javascript.index("async function loadTelemetry()")
        loader_end = javascript.index("function requestTelemetry()", loader_start)
        loader = javascript[loader_start:loader_end]
        self.assertNotIn("showNotice", loader)
        self.assertNotIn("setLoading", loader)
        self.assertNotIn("refreshSnapshot", loader)
        self.assertIn("state.telemetryError", loader)
        renderer_start = javascript.index("function renderTelemetry()")
        renderer_end = javascript.index("async function loadTelemetry()", renderer_start)
        renderer = javascript[renderer_start:renderer_end]
        self.assertIn("state.telemetryError ||", renderer)
        self.assertIn("nicht lesbar", renderer)
        self.assertIn("ausdrücklich als veraltet", renderer)
        self.assertIn("TELEMETRY_AVAILABILITY_LABELS", javascript)
        self.assertNotIn("innerHTML", javascript)
        renderer_all_start = javascript.index("function renderAll(")
        renderer_all_end = javascript.index("function renderTruth()", renderer_all_start)
        self.assertNotIn(
            "renderTelemetry",
            javascript[renderer_all_start:renderer_all_end],
        )

    def test_telemetry_ui_separates_active_levels_from_read_only_authority(self):
        html = (ROOT / "ui" / "index.html").read_text()
        self.assertIn("Read-only-Kern · keine Steuerwirkung", html)
        self.assertIn("exakt an die Recorder-MOTU-Quelle gebundener Pegelobserver", html)
        self.assertIn("exakt recordergebundenen MOTU-Quelle", html)
        self.assertIn("ändert keine Default-Quelle", html)
        self.assertNotIn("Passiv beobachtet · nicht wirkend", html)

        javascript = (ROOT / "ui" / "app.js").read_text()
        helpers_start = javascript.index("function hasActivePipeWireLevel(")
        helpers_end = javascript.index("function finiteTelemetryNumber(", helpers_start)
        helpers = javascript[helpers_start:helpers_end]
        harness = f"""
{helpers}
const active = {{
  id: "audio-levels",
  availability: "live",
  value: {{ source: "active-recorder-bound-capture" }},
}};
const stale = {{ ...active, availability: "stale" }};
const passive = {{
  ...active,
  value: {{ source: "external-passive-level-file" }},
}};
process.stdout.write(JSON.stringify({{
  active: telemetryObservationSummary([active]),
  stale: telemetryObservationSummary([stale]),
  passive: telemetryObservationSummary([passive]),
  missing: telemetryObservationSummary([]),
  activeSource: telemetryLevelSourceLabel(active),
  passiveSource: telemetryLevelSourceLabel(passive),
}}));
"""
        completed = subprocess.run(
            ["node", "-e", harness],
            check=True,
            capture_output=True,
            text=True,
        )
        result = json.loads(completed.stdout)
        self.assertIn("Pegel aktiv auf recordergebundener MOTU-Quelle", result["active"])
        for case in ("stale", "passive", "missing"):
            with self.subTest(case=case):
                self.assertNotIn("Pegel aktiv", result[case])
                self.assertIn("read-only/ohne Steuerwirkung", result[case])
        self.assertEqual(result["activeSource"], "Quelle: exakt recordergebundene MOTU-Aufnahmequelle")
        self.assertEqual(result["passiveSource"], "Quelle: externe Pegeldatei")
        self.assertIn(
            "Telemetriekern: passive-observation · read-only · keine Steuerwirkung",
            javascript,
        )
        self.assertNotIn("passiv beobachtet", javascript)

    def test_telemetry_card_distinguishes_channel_and_aggregate_levels(self):
        javascript = (ROOT / "ui" / "app.js").read_text()
        helpers = javascript[
            javascript.index("function telemetryLevelSourceLabel("):
            javascript.index("function renderTelemetry()")
        ]
        harness = helpers + """
const TELEMETRY_STREAM_LABELS = {"audio-levels": "Pegel"};
const TELEMETRY_AVAILABILITY_LABELS = {live: "live", stale: "veraltet", unavailable: "nicht verfügbar"};
function element(tag, className) {
  return {tag, className, children: []};
}
function appendText(parent, tag, className, text) {
  const child = {tag, className, text, setAttribute() {}};
  parent.children.push(child);
  return child;
}
function visible(stream) {
  return telemetryCard(stream).children.map((child) => child.text);
}
const active = {
  id: "audio-levels", availability: "live", sequence: 1, age_ms: 10, dropped_total: 0,
  value: {
    source: "active-recorder-bound-capture",
    channel_map: "front-left,front-right",
    peak_dbfs: 0, rms_dbfs: -9, clipping: true,
    channels_analysis: [
      {channel: "FL", peak_dbfs: 0, rms_dbfs: -6, clipping: true},
      {channel: "FR", peak_dbfs: -100, rms_dbfs: -110, clipping: false},
    ],
  },
};
const stale = {...active, availability: "stale"};
const missing = {...active, availability: "unavailable"};
const passive = {...active, value: {...active.value, source: "external-passive-level-file"}};
const invalid = {...active, value: {...active.value, channels_analysis: [
  active.value.channels_analysis[0], {...active.value.channels_analysis[1], channel: "FL"},
]}};
const inconsistent = {...active, value: {...active.value, channels_analysis: [
  active.value.channels_analysis[0], {...active.value.channels_analysis[1], rms_dbfs: -80},
]}};
const unknown = {...active, value: {...active.value, channel_map: null}};
process.stdout.write(JSON.stringify({
  active: visible(active), stale: visible(stale), missing: visible(missing),
  passive: visible(passive), invalid: visible(invalid), inconsistent: visible(inconsistent),
  unknown: visible(unknown),
}));
"""
        completed = subprocess.run(
            ["node", "-e", harness], check=True, capture_output=True, text=True,
        )
        result = json.loads(completed.stdout)
        self.assertIn("Stereo aggregiert · Peak / RMS: 0 / -9 dBFS · Clipping", result["active"])
        self.assertIn("Eingang 1 (FL) · Peak / RMS: 0 / -6 dBFS · Clipping", result["active"])
        self.assertIn("Eingang 2 (FR) · Peak / RMS: -100 / -110 dBFS", result["active"])
        self.assertIn("Zuletzt · Eingang 1 (FL) · Peak / RMS: 0 / -6 dBFS · Clipping", result["stale"])
        self.assertIn("Zuletzt · Stereo aggregiert · Peak / RMS: 0 / -9 dBFS · Clipping", result["stale"])
        self.assertIn("keine aktuelle Pegelbeobachtung", result["missing"])
        self.assertNotIn("Eingang", " ".join(result["missing"]))
        self.assertNotIn("dBFS", " ".join(result["missing"]))
        self.assertNotIn("Eingang", " ".join(result["passive"]))
        self.assertNotIn("Stereo aggregiert", " ".join(result["passive"]))
        for case in ("invalid", "inconsistent", "unknown"):
            with self.subTest(case=case):
                self.assertIn("Kanalpegel nicht vollständig lesbar", result[case])
                self.assertNotIn("Eingang", " ".join(result[case]))

    def test_specification_is_bound_to_exact_base_revision(self):
        text = (ROOT / "docs" / "plans" / "local-audio-control-ui-v1.md").read_text()
        self.assertIn(MODULE.SPEC_BASE_REVISION, text)
        self.assertIn("keine Digital Audio Workstation", text)
        self.assertIn("88-Tasten-Wal-Morph-Stimme", text)


class AudioControlHTTPTests(unittest.TestCase):
    def setUp(self):
        self.runner = FakeRunner()
        self.mode_state_directory = tempfile.TemporaryDirectory()
        self.mode_state_path = (
            pathlib.Path(self.mode_state_directory.name) / "operating-mode.json"
        )
        self.controller = MODULE.AudioControl(
            runner=self.runner,
            action_token="http-token",
            host="127.0.0.1",
            port=0,
            cache_seconds=0,
            operating_mode_state_path=self.mode_state_path,
        )
        try:
            self.server = MODULE.AudioControlHTTPServer(
                ("127.0.0.1", 0), self.controller
            )
        except PermissionError as error:
            self.skipTest(f"Loopback-Sockets sind in dieser Sandbox gesperrt: {error}")
        self.port = self.server.server_port
        self.controller.port = self.port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.thread.join(timeout=2)
        self.server.server_close()
        self.mode_state_directory.cleanup()

    def request(self, method, path, *, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        payload = response.read()
        response_headers = dict(response.getheaders())
        status = response.status
        connection.close()
        return status, response_headers, payload

    def test_health_and_static_assets_have_security_headers(self):
        status, headers, payload = self.request("GET", "/api/v1/health")
        self.assertEqual(status, 200)
        health = json.loads(payload)
        self.assertEqual(health["authority"], "local-backend")
        self.assertEqual(health["status"], "serving")
        self.assertEqual(health["runtime_head"], "a" * 40)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertIn("object-src 'none'", headers["Content-Security-Policy"])
        self.assertIn("media-src 'self'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertEqual(headers["Cross-Origin-Resource-Policy"], "same-origin")
        self.assertNotIn("Python", headers["Server"])

        status, headers, payload = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"Audiozentrale", payload)
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")

    def test_http_concurrency_and_socket_io_are_explicitly_bounded(self):
        acquired = [
            self.server._request_slots.acquire(blocking=False)
            for _index in range(MODULE.MAX_CONCURRENT_REQUESTS)
        ]
        try:
            self.assertTrue(all(acquired))
            self.assertFalse(self.server._request_slots.acquire(blocking=False))
            self.assertEqual(self.server.request_queue_size, 12)
            self.assertEqual(MODULE.REQUEST_IO_TIMEOUT_SECONDS, 5.0)
        finally:
            for did_acquire in acquired:
                if did_acquire:
                    self.server._request_slots.release()

    def test_parallel_snapshot_is_rejected_without_starting_subprocesses(self):
        self.assertTrue(self.controller._snapshot_lock.acquire(blocking=False))
        try:
            status, _headers, payload = self.request(
                "GET", "/api/v1/snapshot?refresh=1"
            )
        finally:
            self.controller._snapshot_lock.release()
        self.assertEqual(status, 429)
        self.assertEqual(json.loads(payload)["error"]["code"], "snapshot_busy")
        self.assertEqual(self.runner.calls, [])

    def test_nonlocal_host_and_static_path_traversal_are_rejected(self):
        status, _headers, _payload = self.request(
            "GET", "/api/v1/health", headers={"Host": "evil.example"}
        )
        self.assertEqual(status, 421)
        self.assertEqual(
            json.loads(_payload)["error"]["code"],
            "invalid_host",
        )
        status, _headers, _payload = self.request("GET", "/../../README.md")
        self.assertEqual(status, 404)

    def test_post_requires_token_origin_and_json(self):
        body = json.dumps({"operation": "start", "mode": "realistic"})
        base_headers = {
            "Content-Type": "application/json",
            "Origin": f"http://127.0.0.1:{self.port}",
        }
        status, _headers, _payload = self.request(
            "POST",
            "/api/v1/actions/whale",
            body=body,
            headers=base_headers,
        )
        self.assertEqual(status, 403)
        self.assertFalse(self.runner.whale_active)

        status, _headers, _payload = self.request(
            "POST",
            "/api/v1/actions/whale",
            body=body,
            headers={
                **base_headers,
                "Origin": "https://evil.example",
                "X-Audio-Control-Token": "http-token",
            },
        )
        self.assertEqual(status, 403)
        self.assertFalse(self.runner.whale_active)

        status, _headers, payload = self.request(
            "POST",
            "/api/v1/actions/whale",
            body=body,
            headers={**base_headers, "X-Audio-Control-Token": "http-token"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(payload)["snapshot"]["whale"]["service"]["active"])

    def test_profile_plan_endpoint_is_read_only(self):
        status, _headers, payload = self.request(
            "GET", "/api/v1/profiles/desktop-mixed/plan"
        )
        self.assertEqual(status, 200)
        report = json.loads(payload)
        self.assertTrue(report["read_only"])
        self.assertEqual(report["profile"], "desktop-mixed")

    def test_get_head_and_refresh_never_mutate_operating_mode(self):
        with mock.patch.object(
            self.controller, "_apply_desktop_operating_mode"
        ) as apply:
            for method, path in (
                ("GET", "/"),
                ("HEAD", "/api/v1/snapshot"),
                ("GET", "/api/v1/snapshot?refresh=1"),
            ):
                with self.subTest(method=method, path=path):
                    status, _headers, _payload = self.request(method, path)
                    self.assertEqual(status, 200)
        apply.assert_not_called()
        self.assertFalse(self.mode_state_path.exists())

    def test_operating_mode_endpoint_is_typed_local_and_readback_bound(self):
        doctor = operating_mode_doctor(qobuz_ready=True)
        body = json.dumps(
            {
                "request_id": "http-mode-transition-0001",
                "target_mode": "qobuz-reference",
            }
        )
        headers = {
            "Content-Type": "application/json",
            "Origin": f"http://127.0.0.1:{self.port}",
            "X-Audio-Control-Token": "http-token",
        }
        with mock.patch.object(
            self.controller, "_doctor", return_value=("ok", doctor, None)
        ):
            status, _headers, payload = self.request(
                "POST", "/api/v1/actions/operating-mode", body=body, headers=headers
            )
            repeated_status, _headers, repeated_payload = self.request(
                "POST", "/api/v1/actions/operating-mode", body=body, headers=headers
            )
        self.assertEqual(status, 200)
        report = json.loads(payload)
        self.assertEqual(report["kind"], "audio_operating_mode_transition_result")
        self.assertEqual(report["status"], "ready")
        self.assertEqual(report["target_mode"], "qobuz-reference")
        self.assertFalse(report["audio_mutated"])
        self.assertEqual(repeated_status, 200)
        self.assertTrue(json.loads(repeated_payload)["idempotent"])

    def test_replay_endpoint_is_synthetic_read_only_and_rejects_query(self):
        before = list(self.runner.calls)
        status, _headers, payload = self.request("GET", "/api/v1/replay")
        self.assertEqual(status, 200)
        report = json.loads(payload)
        self.assertFalse(report["authoritative"])
        self.assertEqual(report["authority"], "synthetic-replay")
        self.assertEqual(len(report["catalog"]["scenarios"]), 6)
        self.assertEqual(self.runner.calls, before)
        status, _headers, payload = self.request(
            "GET", "/api/v1/replay?scenario=normal"
        )
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(payload)["error"]["code"], "invalid_query")
        self.assertEqual(self.runner.calls, before)

    def test_telemetry_endpoint_is_read_only_bounded_and_query_free(self):
        before = list(self.runner.calls)
        status, headers, payload = self.request("GET", "/api/v1/telemetry")
        self.assertEqual(status, 200)
        telemetry = json.loads(payload)
        self.assertEqual(telemetry["kind"], "audio_live_telemetry_snapshot")
        self.assertEqual(telemetry["authority"], "passive-observation")
        self.assertTrue(telemetry["read_only"])
        self.assertFalse(telemetry["authoritative"])
        self.assertEqual(
            len(telemetry["streams"]), len(MODULE.LIVE_TELEMETRY.STREAM_IDS)
        )
        for stream in telemetry["streams"]:
            with self.subTest(stream=stream["id"]):
                self.assertIn(
                    stream["availability"],
                    {"starting", "live", "stale", "unavailable"},
                )
                self.assertLessEqual(stream["buffer_depth"], stream["buffer_capacity"])
                self.assertGreaterEqual(stream["sequence"], 0)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["Cache-Control"], "no-store")
        # The endpoint only reads already collected state; it starts nothing.
        self.assertEqual(self.runner.calls, before)

        status, _headers, payload = self.request("GET", "/api/v1/telemetry?stream=xruns")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(payload)["error"]["code"], "invalid_query")
        self.assertEqual(self.runner.calls, before)

    def test_telemetry_endpoint_reports_stale_and_unavailable_explicitly(self):
        self.assertFalse(
            json.loads(self.request("GET", "/api/v1/telemetry")[2])["running"]
        )
        broken = self.controller.telemetry
        self.controller.telemetry = None
        try:
            status, _headers, payload = self.request("GET", "/api/v1/telemetry")
        finally:
            self.controller.telemetry = broken
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(payload)["error"]["code"], "telemetry_unavailable")

        class ExplodingHub:
            def snapshot(self):
                raise RuntimeError("telemetry core exploded")

        self.controller.telemetry = ExplodingHub()
        try:
            status, _headers, payload = self.request("GET", "/api/v1/telemetry")
        finally:
            self.controller.telemetry = broken
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(payload)["error"]["code"], "telemetry_unavailable")
        # A failing telemetry core must not disturb the ordinary state contract.
        status, _headers, payload = self.request("GET", "/api/v1/snapshot")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload)["kind"], "audio_control_snapshot")

    def test_telemetry_endpoint_rejects_write_methods(self):
        status, _headers, _payload = self.request(
            "POST",
            "/api/v1/telemetry",
            body="{}",
            headers={
                "Content-Type": "application/json",
                "Origin": f"http://127.0.0.1:{self.port}",
                "X-Audio-Control-Token": "http-token",
            },
        )
        self.assertEqual(status, 404)

    def test_whale_lesson_endpoint_and_audio_are_read_only_and_bound(self):
        before = list(self.runner.calls)
        status, headers, payload = self.request("GET", "/api/v1/whale/lesson")
        self.assertEqual(status, 200)
        lesson = json.loads(payload)
        self.assertFalse(lesson["authoritative"])
        self.assertTrue(lesson["read_only"])
        self.assertEqual(lesson["authority"], "educational-model")
        self.assertEqual(len(lesson["variants"]), 5)
        self.assertEqual(self.runner.calls, before)

        reference = lesson["variants"][0]
        status, audio_headers, audio = self.request("GET", reference["audio_url"])
        self.assertEqual(status, 200)
        self.assertEqual(audio_headers["Content-Type"], "audio/wav")
        self.assertEqual(hashlib.sha256(audio).hexdigest(), reference["audio_sha256"])
        self.assertIn("media-src 'self'", audio_headers["Content-Security-Policy"])
        self.assertEqual(audio_headers["Accept-Ranges"], "bytes")
        self.assertEqual(self.runner.calls, before)

        status, range_headers, partial = self.request(
            "GET",
            reference["audio_url"],
            headers={"Range": "bytes=0-1023"},
        )
        self.assertEqual(status, 206)
        self.assertEqual(partial, audio[:1024])
        self.assertEqual(range_headers["Accept-Ranges"], "bytes")
        self.assertEqual(
            range_headers["Content-Range"],
            f"bytes 0-1023/{len(audio)}",
        )
        self.assertEqual(int(range_headers["Content-Length"]), 1024)

        status, suffix_headers, suffix = self.request(
            "GET",
            reference["audio_url"],
            headers={"Range": "bytes=-32"},
        )
        self.assertEqual(status, 206)
        self.assertEqual(suffix, audio[-32:])
        self.assertEqual(
            suffix_headers["Content-Range"],
            f"bytes {len(audio) - 32}-{len(audio) - 1}/{len(audio)}",
        )

        status, head_headers, head_payload = self.request(
            "HEAD",
            reference["audio_url"],
            headers={"Range": "bytes=0-31"},
        )
        self.assertEqual(status, 206)
        self.assertEqual(head_payload, b"")
        self.assertEqual(int(head_headers["Content-Length"]), 32)
        self.assertEqual(
            head_headers["Content-Range"],
            f"bytes 0-31/{len(audio)}",
        )

        status, invalid_headers, invalid_payload = self.request(
            "GET",
            reference["audio_url"],
            headers={"Range": f"bytes={len(audio)}-"},
        )
        self.assertEqual(status, 416)
        self.assertEqual(invalid_payload, b"")
        self.assertEqual(
            invalid_headers["Content-Range"],
            f"bytes */{len(audio)}",
        )

        status, _headers, payload = self.request(
            "GET", "/api/v1/whale/lesson?variant=morph"
        )
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(payload)["error"]["code"], "invalid_query")
        self.assertEqual(self.runner.calls, before)

    def test_remote_h2_endpoints_reject_query_strings(self):
        before = list(self.runner.calls)
        targets = (
            "/api/v1/h2/remote-inbox",
            "/api/v1/h2/remote-inbox/budget",
            "/api/v1/h2/remote-inbox/transfer-budget/ipad-260926",
            "/api/v1/h2/remote-inbox/import-budget/ipad-260926/170926_191401",
        )
        for target in targets:
            with self.subTest(target=target):
                status, _headers, payload = self.request(
                    "GET", target + "?unexpected=1"
                )
                self.assertEqual(status, 400)
                self.assertEqual(
                    json.loads(payload)["error"]["code"],
                    "invalid_query",
                )
        self.assertEqual(self.runner.calls, before)


class AudioControlInMemoryHTTPTests(unittest.TestCase):
    def setUp(self):
        self.runner = FakeRunner()
        self.mode_state_directory = tempfile.TemporaryDirectory()
        self.mode_state_path = pathlib.Path(self.mode_state_directory.name) / "mode.json"
        self.controller = MODULE.AudioControl(
            runner=self.runner,
            action_token="memory-token",
            host="127.0.0.1",
            port=8765,
            cache_seconds=0,
            operating_mode_state_path=self.mode_state_path,
        )
        self.server = InMemoryServer(self.controller)

    def tearDown(self):
        self.mode_state_directory.cleanup()

    def request(self, method, path, *, body=b"", headers=None):
        request_headers = {
            "Host": "127.0.0.1:8765",
            "Connection": "close",
            **(headers or {}),
        }
        if body:
            request_headers["Content-Length"] = str(len(body))
        head = f"{method} {path} HTTP/1.1\r\n".encode()
        encoded_headers = b"".join(
            f"{key}: {value}\r\n".encode() for key, value in request_headers.items()
        )
        return self.raw_request(head + encoded_headers + b"\r\n" + body)

    def raw_request(self, request):
        transport = InMemorySocket(request)
        with contextlib.redirect_stderr(io.StringIO()):
            MODULE.AudioControlHandler(
                transport,
                ("127.0.0.1", 50123),
                self.server,
            )
        response_head, response_body = transport.output.getvalue().split(b"\r\n\r\n", 1)
        lines = response_head.split(b"\r\n")
        status = int(lines[0].split()[1])
        response_headers = {
            key.decode(): value.decode().strip()
            for key, value in (line.split(b":", 1) for line in lines[1:])
        }
        return status, response_headers, response_body

    def test_health_static_and_path_allowlist(self):
        status, headers, payload = self.request("GET", "/api/v1/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload)["authority"], "local-backend")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        status, _headers, payload = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"Audiozentrale", payload)
        before = list(self.runner.calls)
        status, _headers, payload = self.request("GET", "/api/v1/replay")
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(payload)["authoritative"])
        self.assertEqual(self.runner.calls, before)
        status, _headers, payload = self.request("GET", "/api/v1/whale/lesson")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload)["authority"], "educational-model")
        self.assertEqual(self.runner.calls, before)
        status, _headers, payload = self.request("GET", "/api/v1/telemetry")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload)["authority"], "passive-observation")
        self.assertEqual(self.runner.calls, before)
        status, _headers, _payload = self.request("GET", "/../../README.md")
        self.assertEqual(status, 404)

    def test_nonlocal_host_is_rejected(self):
        status, _headers, _payload = self.request(
            "GET",
            "/api/v1/health",
            headers={"Host": "evil.example"},
        )
        self.assertEqual(status, 421)

    def test_valid_action_is_executed_and_read_back(self):
        body = json.dumps({"operation": "start", "mode": "realistic"}).encode()
        status, _headers, payload = self.request(
            "POST",
            "/api/v1/actions/whale",
            body=body,
            headers={
                "Content-Type": "application/json",
                "Origin": "http://127.0.0.1:8765",
                "X-Audio-Control-Token": "memory-token",
            },
        )
        self.assertEqual(status, 200)
        report = json.loads(payload)
        self.assertTrue(report["snapshot"]["whale"]["service"]["active"])

    def test_refresh_is_read_only_and_operating_mode_post_is_explicit(self):
        with mock.patch.object(
            self.controller, "_apply_desktop_operating_mode"
        ) as apply:
            status, _headers, payload = self.request(
                "GET", "/api/v1/snapshot?refresh=1"
            )
        self.assertEqual(status, 200)
        self.assertEqual(
            json.loads(payload)["operating_mode"]["configured"]["mode"],
            "desktop-listening",
        )
        apply.assert_not_called()
        self.assertFalse(self.mode_state_path.exists())

        doctor = operating_mode_doctor(qobuz_ready=True)
        body = json.dumps(
            {
                "request_id": "memory-mode-action-0001",
                "target_mode": "qobuz-reference",
            }
        ).encode()
        with mock.patch.object(
            self.controller, "_doctor", return_value=("ok", doctor, None)
        ):
            status, _headers, payload = self.request(
                "POST",
                "/api/v1/actions/operating-mode",
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "Origin": "http://127.0.0.1:8765",
                    "X-Audio-Control-Token": "memory-token",
                },
            )
        self.assertEqual(status, 200)
        report = json.loads(payload)
        self.assertEqual(report["status"], "ready")
        self.assertEqual(report["target_mode"], "qobuz-reference")
        self.assertTrue(self.mode_state_path.is_file())

    def test_pioneer_get_and_local_action_boundary(self):
        observed = {"kind": "audio_pioneer_state", "state": "available",
                    "acoustic_output": "not_observed"}
        result = {"kind": "audio_pioneer_action", "status": "verified"}
        with mock.patch.object(self.controller.pioneer, "observe", return_value=observed) as read:
            status, _headers, body = self.request("GET", "/api/v1/pioneer")
            self.assertEqual(status, 200)
            report = json.loads(body)
            self.assertEqual({key: report[key] for key in observed}, observed)
            self.assertEqual(report["diagnosis"]["kind"], "audio_speaker_diagnosis")
            self.assertEqual(report["diagnosis"]["playback_levels"], "not_measured")
            self.assertEqual(report["diagnosis"]["fault_location"], "not_established")
            status, _headers, _body = self.request("GET", "/api/v1/pioneer?refresh=1")
            self.assertEqual(status, 400)
            read.assert_called_once_with()
        action = {"mode": "STEREO", "expected_mode_code": "0701",
                  "expected_input_code": "04", "expected_volume_code": 82}
        body = json.dumps(action).encode()
        headers = {"Content-Type": "application/json",
                   "Origin": "http://127.0.0.1:8765",
                   "X-Audio-Control-Token": "memory-token"}
        with mock.patch.object(self.controller.pioneer, "set_mode", return_value=result) as write:
            for bad_headers in (dict(headers, Origin="https://invalid.example"),
                                dict(headers, **{"X-Audio-Control-Token": "bad-token"})):
                status, _headers, _body = self.request(
                    "POST", "/api/v1/actions/pioneer", body=body, headers=bad_headers)
                self.assertEqual(status, 403)
            write.assert_not_called()
            status, _headers, response = self.request(
                "POST", "/api/v1/actions/pioneer", body=body, headers=headers)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(response), result)
            write.assert_called_once_with(action)

        output = {"action": "volume", "target": 80, "expected_mode_code": "0701",
                  "expected_input_code": "04", "expected_volume_code": 82,
                  "expected_muted": False}
        with mock.patch.object(self.controller.pioneer, "set_output", return_value=result) as write:
            status, _headers, _body = self.request(
                "POST", "/api/v1/actions/pioneer", body=json.dumps(output).encode(),
                headers=dict(headers, **{"X-Audio-Control-Token": "bad-token"}))
            self.assertEqual(status, 403)
            write.assert_not_called()
            status, _headers, response = self.request(
                "POST", "/api/v1/actions/pioneer", body=json.dumps(output).encode(), headers=headers)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(response), result)
            write.assert_called_once_with(output)

    def test_pioneer_power_uses_existing_local_authority(self):
        payload = {"action": "power", "target": True, "expected_power": False}
        body = json.dumps(payload).encode()
        headers = {"Content-Type": "application/json",
                   "Origin": "http://127.0.0.1:8765",
                   "X-Audio-Control-Token": "memory-token"}
        result = {"kind": "audio_pioneer_action", "status": "verified",
                  "receiver": {"power": True}}
        with mock.patch.object(self.controller.pioneer, "set_power", return_value=result) as write:
            status, _, _ = self.request("POST", "/api/v1/actions/pioneer", body=body,
                headers=dict(headers, Origin="https://invalid.example"))
            self.assertEqual(status, 403)
            write.assert_not_called()
            status, _, response = self.request("POST", "/api/v1/actions/pioneer",
                body=body, headers=headers)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(response), result)
            write.assert_called_once_with(payload)

    def test_action_rejects_bad_origin_token_and_content_type(self):
        body = json.dumps({"operation": "start", "mode": "realistic"}).encode()
        cases = [
            {
                "Content-Type": "application/json",
                "Origin": "https://evil.example",
                "X-Audio-Control-Token": "memory-token",
            },
            {
                "Content-Type": "application/json",
                "Origin": "http://127.0.0.1:8765",
                "X-Audio-Control-Token": "bad-token",
            },
            {
                "Content-Type": "application/json",
                "X-Audio-Control-Token": "memory-token",
            },
            {
                "Content-Type": "text/plain",
                "Origin": "http://127.0.0.1:8765",
                "X-Audio-Control-Token": "memory-token",
            },
        ]
        for headers in cases:
            with self.subTest(headers=headers):
                status, _response_headers, _payload = self.request(
                    "POST",
                    "/api/v1/actions/whale",
                    body=body,
                    headers=headers,
                )
                self.assertIn(status, {403, 415})
        self.assertFalse(self.runner.whale_active)

    def test_h2_request_budget_covers_ui_annotation_contract_without_broadening_other_actions(self):
        payload = {
            "operation": "annotate",
            "material_id": "a" * 24,
            "title": "😀" * 160,
            "note": "😀" * 2000,
            "tags": ["😀" * 48] * 16,
        }
        body = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        self.assertGreater(len(body), MODULE.MAX_REQUEST_BYTES)
        self.assertLessEqual(len(body), MODULE.MAX_H2_REQUEST_BYTES)
        result = {
            "schema_version": 1,
            "kind": "audio_control_h2_action_result",
            "operation": "annotate",
            "result": {"kind": "audio_material_annotation_result"},
            "library": {
                "kind": "audio_h2_library",
                "library": {"count": 1, "items": []},
            },
        }
        headers = {
            "Content-Type": "application/json",
            "Origin": "http://127.0.0.1:8765",
            "X-Audio-Control-Token": "memory-token",
        }
        with mock.patch.object(
            self.controller, "perform_h2_action", return_value=result
        ) as perform:
            status, _response_headers, response = self.request(
                "POST",
                "/api/v1/actions/h2",
                body=body,
                headers=headers,
            )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(response)["kind"], "audio_control_h2_action_result")
        perform.assert_called_once_with(payload)

        status, _response_headers, response = self.request(
            "POST",
            "/api/v1/actions/whale",
            body=body,
            headers=headers,
        )
        self.assertEqual(status, 413)
        self.assertEqual(json.loads(response)["error"]["code"], "invalid_content_length")

    def test_header_and_request_line_limits_fail_closed(self):
        oversized_header = (
            b"GET /api/v1/health HTTP/1.1\r\n"
            b"Host: 127.0.0.1:8765\r\n"
            b"X-Fill: "
            + b"x" * MODULE.MAX_HEADER_BYTES
            + b"\r\nConnection: close\r\n\r\n"
        )
        status, _headers, payload = self.raw_request(oversized_header)
        self.assertEqual(status, 431)
        self.assertEqual(
            json.loads(payload)["kind"],
            "audio_control_error",
        )

        oversized_target = (
            b"GET /"
            + b"x" * MODULE.MAX_REQUEST_LINE_BYTES
            + b" HTTP/1.1\r\nHost: 127.0.0.1:8765\r\n\r\n"
        )
        status, _headers, _payload = self.raw_request(oversized_target)
        self.assertEqual(status, 414)

    def test_post_rejects_duplicate_headers_and_transfer_encoding(self):
        body = b'{"operation":"start","mode":"morph"}'
        requests = [
            (
                b"POST /api/v1/actions/whale HTTP/1.1\r\n"
                b"Host: 127.0.0.1:8765\r\n"
                b"Origin: http://127.0.0.1:8765\r\n"
                b"Origin: http://127.0.0.1:8765\r\n"
                b"Content-Type: application/json\r\n"
                b"X-Audio-Control-Token: memory-token\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode()
                + body
            ),
            (
                b"POST /api/v1/actions/whale HTTP/1.1\r\n"
                b"Host: 127.0.0.1:8765\r\n"
                b"Origin: http://127.0.0.1:8765\r\n"
                b"Content-Type: application/json\r\n"
                b"X-Audio-Control-Token: memory-token\r\n"
                b"Transfer-Encoding: chunked\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode()
                + body
            ),
        ]
        for request in requests:
            with self.subTest(request=request[:80]):
                status, _headers, payload = self.raw_request(request)
                self.assertIn(status, {400, 403})
                self.assertEqual(
                    json.loads(payload)["kind"],
                    "audio_control_error",
                )
        self.assertFalse(self.runner.whale_active)


    def test_task_workspace_controls_have_contextual_accessible_names_and_modal_isolation(self):
        javascript = (ROOT / "ui" / "app.js").read_text(encoding="utf-8")

        self.assertIn(
            'button.setAttribute("aria-label", `${mode.label}: ${button.textContent}`)',
            javascript,
        )
        self.assertIn(
            '`${displayProfile(profile.id)}: ${button.textContent}`',
            javascript,
        )
        self.assertIn(
            '`Remote-H2-Aufnahme ${h2DisplayTimestamp(session)}, Transfer ${String(session.transfer_id || "unbekannt")} behalten`',
            javascript,
        )
        self.assertIn(
            '`H2-Aufnahme ${h2DisplayTimestamp(session)} behalten`',
            javascript,
        )
        self.assertIn(
            '`Metadaten für ${materialLabel} speichern`',
            javascript,
        )
        self.assertIn("function setDepthToggleLabel", javascript)
        self.assertIn("function setDepthFocusLabel", javascript)
        self.assertIn("function ensureDepthPanelId(panel, index)", javascript)
        self.assertIn('const base = `audio-depth-panel-${index + 1}`', javascript)
        self.assertIn(
            "document.getElementById(`${candidate}-detail`)", javascript
        )
        self.assertIn("const panelId = ensureDepthPanelId(panel, index)", javascript)
        self.assertIn('toggle.setAttribute("aria-controls", detail.id)', javascript)
        self.assertIn('focus.setAttribute("aria-controls", panelId)', javascript)
        self.assertNotIn("if (detail && panel.id)", javascript)
        self.assertNotIn('if (panel.id) focus.setAttribute("aria-controls", panel.id)', javascript)

        modal_start = javascript.index("function isolateDepthFocusBackground")
        modal_end = javascript.index("function keepDepthFocus", modal_start)
        modal = javascript[modal_start:modal_end]
        self.assertIn('sibling.id === "dialog-backdrop"', modal)
        self.assertIn("sibling.inert = true", modal)
        self.assertIn('sibling.setAttribute("aria-hidden", "true")', modal)
        self.assertIn('panel.setAttribute("role", "dialog")', modal)
        self.assertIn('panel.setAttribute("aria-modal", "true")', modal)
        self.assertIn("restoreDepthFocusBackground()", modal)
        self.assertIn("restoreDepthFocusSemantics(panel)", modal)
        self.assertIn("attachGlobalTakePlayerToDepthFocus()", modal)
        self.assertIn("restoreGlobalTakePlayerHome()", modal)
        self.assertIn("trigger.focus({ preventScroll: true })", modal)

        player_start = javascript.index("function captureGlobalTakePlayerHome")
        player_end = javascript.index("function clearGlobalTakePlayer", player_start)
        player = javascript[player_start:player_end]
        self.assertIn("focusedDepthPanel.append(player)", player)
        self.assertIn("home.parent.insertBefore(player, home.nextSibling)", player)
        self.assertIn("attachGlobalTakePlayerToDepthFocus()", player)
        self.assertIn("audio[controls]", javascript)



class H2MaterialControlTests(unittest.TestCase):
    class Runner:
        def __init__(
            self,
            *,
            sessions=None,
            skipped_invalid_sessions=None,
            library_items=None,
            budget_error=False,
        ):
            self.calls = []
            self.sessions = sessions
            self.skipped_invalid_sessions = list(skipped_invalid_sessions or [])
            self.library_items = list(library_items or [])
            self.budget_error = budget_error

        def run(self, argv, *, timeout):
            self.calls.append((tuple(argv), timeout))
            command = argv[2] if len(argv) > 2 else ""
            if command == "scan":
                projection = (
                    argv[argv.index("--projection") + 1]
                    if "--projection" in argv
                    else "full"
                )
                if projection == "budget":
                    if self.budget_error:
                        return MODULE.CommandResult(tuple(argv), 1, "{}", "")
                    if self.sessions is None:
                        budget_sessions = 1
                        candidate_files = 3
                        total_candidate_bytes = 3 * 1_048_576
                    else:
                        budget_sessions = len(self.sessions) + len(
                            self.skipped_invalid_sessions
                        )
                        total_candidate_bytes = sum(
                            item.get("total_bytes", 0)
                            for item in self.sessions
                            if isinstance(item, dict)
                        )
                        candidate_files = (
                            sum(
                                max(1, len(item.get("roles", [])))
                                * max(1, item.get("segment_count", 1))
                                for item in self.sessions
                                if isinstance(item, dict)
                            )
                            if total_candidate_bytes > 0
                            else 0
                        )
                    report = {
                        "schema_version": 1,
                        "kind": "audio_h2_source_scan_budget",
                        "projection": "control-budget-v1",
                        "read_only": True,
                        "source_mutated": False,
                        "matching_session_count": budget_sessions,
                        "candidate_file_count": candidate_files,
                        "total_candidate_bytes": total_candidate_bytes,
                    }
                    return MODULE.CommandResult(
                        tuple(argv), 0, json.dumps(report), ""
                    )
                report = {
                    "schema_version": 1,
                    "kind": "audio_h2_source_scan",
                    "projection": "control-v1",
                    "read_only": True,
                    "source_mutated": False,
                    "count": 1,
                    "device": {"model": "ZOOM H2essential"},
                    "sessions": [
                        {
                            "scene": "170926_191401",
                            "recorded_date": "2026-09-17",
                            "recorded_time": "19:14:01",
                            "duration_seconds": 21.5,
                            "sample_rate_hz": 44100,
                            "roles": ["front", "rear", "mix"],
                            "segment_count": 1,
                            "total_bytes": 3 * 1_048_576,
                            "max_file_bytes": 1_048_576,
                            "files": [
                                {
                                    "name": "170926_191401_FRONT.WAV",
                                    "role": "front",
                                    "segment_index": 0,
                                    "bytes": 1_048_576,
                                },
                                {
                                    "name": "170926_191401_REAR.WAV",
                                    "role": "rear",
                                    "segment_index": 0,
                                    "bytes": 1_048_576,
                                },
                                {
                                    "name": "170926_191401_MIX.WAV",
                                    "role": "mix",
                                    "segment_index": 0,
                                    "bytes": 1_048_576,
                                },
                            ],
                        }
                    ],
                    "skipped_invalid_sessions": self.skipped_invalid_sessions,
                }
                if self.sessions is not None:
                    report["sessions"] = list(self.sessions)
                    report["count"] = len(report["sessions"])
            elif command == "library":
                report = {
                    "schema_version": 1,
                    "kind": "audio_material_library",
                    "projection": "control-v1",
                    "read_only": True,
                    "count": len(self.library_items),
                    "total_count": len(self.library_items),
                    "truncated": False,
                    "items": self.library_items,
                }
            elif command == "import":
                report = {
                    "schema_version": 1,
                    "kind": "audio_h2_import_result",
                    "status": "imported",
                    "material_id": "a" * 24,
                }
            elif command == "annotate":
                report = {
                    "schema_version": 1,
                    "kind": "audio_material_annotation_result",
                    "material_id": "a" * 24,
                    "changed": True,
                    "annotations": {},
                }
            else:
                report = {}
            return MODULE.CommandResult(tuple(argv), 0, json.dumps(report), "")

    def test_h2_material_root_uses_one_primary_or_legacy_path(self):
        self.assertEqual(
            MODULE.STATIC_H2_LIBRARY_ROOT,
            MODULE.STATIC_H2_PRIMARY_LIBRARY_ROOT,
        )
        with tempfile.TemporaryDirectory() as directory:
            base = pathlib.Path(directory)
            primary = base / "Audio-Aufnahmen" / "H2-Material"
            legacy = base / "Audio-Material" / "H2"
            self.assertEqual(MODULE._select_h2_library_root(primary, legacy), primary)
            legacy.mkdir(parents=True)
            self.assertEqual(MODULE._select_h2_library_root(primary, legacy), primary)
            primary.mkdir(parents=True)
            self.assertEqual(MODULE._select_h2_library_root(primary, legacy), primary)

            (legacy / ("a" * 24)).mkdir()
            self.assertEqual(MODULE._select_h2_library_root(primary, legacy), legacy)

            (primary / ("b" * 24)).mkdir()
            with self.assertRaisesRegex(RuntimeError, "Primär- und Legacy-Root"):
                MODULE._select_h2_library_root(primary, legacy)

        unit = (ROOT / "systemd" / "user" / "audio-control-ui-v1.service").read_text()
        self.assertIn("%h/Music/Audio-Aufnahmen", unit)
        self.assertIn("-%h/Music/Audio-Material/H2", unit)
        self.assertNotIn(" %h/Music/Audio-Material ", unit)

    def test_h2_root_conflict_is_lazy_until_h2_use(self):
        with tempfile.TemporaryDirectory() as directory:
            base = pathlib.Path(directory)
            primary = base / "primary"
            legacy = base / "legacy"
            (primary / ("a" * 24)).mkdir(parents=True)
            (legacy / ("b" * 24)).mkdir(parents=True)
            with (
                mock.patch.object(MODULE, "STATIC_H2_PRIMARY_LIBRARY_ROOT", primary),
                mock.patch.object(MODULE, "STATIC_H2_LEGACY_LIBRARY_ROOT", legacy),
            ):
                with self.assertRaisesRegex(MODULE.ControlError, "Primär- und Legacy-Root"):
                    MODULE._current_h2_library_root()

    def test_managed_audio_control_rejects_custom_h2_material_root(self):
        with mock.patch.dict(
            os.environ,
            {"AUDIO_MATERIAL_ROOT": "/tmp/custom-material"},
            clear=False,
        ):
            with self.assertRaisesRegex(
                MODULE.ControlError,
                "AUDIO_MATERIAL_ROOT.*nicht unterstützt",
            ):
                MODULE.AudioControl(runner=self.Runner(), telemetry=None)

    def test_h2_workspace_budget_projects_dynamic_workspace_and_annotation_bounds(self):
        runner = self.Runner()
        controller = MODULE.AudioControl(runner=runner, telemetry=None)
        budget = controller.h2_workspace_budget()
        expected_scan_timeout = controller._h2_timeout_for_bytes(
            3 * 1_048_576,
            passes=1,
            minimum=MODULE.H2_METADATA_TIMEOUT_SECONDS,
        )
        expected_workspace = controller._h2_workspace_timeout_for_scan(
            expected_scan_timeout
        )
        self.assertEqual(budget["kind"], "audio_h2_workspace_budget")
        self.assertTrue(budget["read_only"])
        self.assertFalse(budget["source_mutated"])
        self.assertEqual(budget["workspace_timeout_seconds"], expected_workspace)
        self.assertEqual(
            budget["annotation_timeout_seconds"],
            controller.h2_library_budget()["annotation_timeout_seconds"],
        )
        self.assertEqual(len(runner.calls), 1)
        call, timeout = runner.calls[0]
        self.assertEqual(call[2], "scan")
        self.assertIn("budget", call)
        self.assertEqual(timeout, MODULE.H2_SCAN_BUDGET_TIMEOUT_SECONDS)

    def test_h2_scan_budget_timeout_covers_every_bounded_raw_entry(self):
        expected_entries = MODULE.H2_SCAN_BUDGET_MAX_ROOT_ENTRIES + (
            MODULE.H2_SCAN_BUDGET_MAX_SESSIONS
            * MODULE.H2_SCAN_BUDGET_MAX_SESSION_DIRECTORY_ENTRIES
        )
        self.assertEqual(MODULE.H2_SCAN_BUDGET_MAX_ENTRIES, expected_entries)
        self.assertEqual(
            MODULE.H2_SCAN_BUDGET_TIMEOUT_SECONDS,
            float(
                MODULE.H2_IO_TIMEOUT_OVERHEAD_SECONDS
                + MODULE.math.ceil(
                    expected_entries
                    / MODULE.H2_MIN_SCAN_BUDGET_ENTRIES_PER_SECOND
                )
            ),
        )

    def test_h2_workspace_budget_keeps_archive_reachable_without_source(self):
        archived = {
            "material_id": "a" * 24,
            "source": {
                "scene": "170926_191401",
                "recorded_date": "2026-09-17",
                "recorded_time": "19:14:01",
            },
            "imported_at": "2026-09-17T19:15:00+00:00",
            "annotations": {"title": "Archiv", "note": "", "tags": []},
            "roles": ["mix"],
            "segment_count": 1,
            "total_bytes": 1_048_576,
            "max_file_bytes": 1_048_576,
        }
        runner = self.Runner(
            library_items=[archived],
            budget_error=True,
        )
        controller = MODULE.AudioControl(runner=runner, telemetry=None)
        budget = controller.h2_workspace_budget()
        expected_workspace = controller._h2_workspace_timeout_for_scan(
            float(MODULE.H2_METADATA_TIMEOUT_SECONDS)
        )
        self.assertFalse(budget["source_budget_available"])
        self.assertEqual(budget["workspace_timeout_seconds"], expected_workspace)
        self.assertEqual(
            budget["annotation_timeout_seconds"],
            controller.h2_library_budget()["annotation_timeout_seconds"],
        )

        workspace = controller.h2_workspace()
        self.assertEqual(workspace["source"]["status"], "unavailable")
        self.assertEqual(workspace["source"]["count"], 0)
        self.assertEqual(workspace["library"]["count"], 1)
        self.assertEqual(
            workspace["library"]["items"][0]["material_id"],
            archived["material_id"],
        )

    def test_h2_workspace_combined_projection_stays_under_bridge_cap(self):
        tags = ["😀" * 47 + chr(0x1F600 + index) for index in range(16)]
        source_sessions = [
            {
                "scene": f"{index:06d}_235959",
                "recorded_date": "9999-12-31",
                "recorded_time": "23:59:59",
                "duration_seconds": 1.7976931348623157e308,
                "sample_rate_hz": 96000,
                "roles": ["front", "rear", "mix"],
                "segment_count": 192,
                "total_bytes": (2**63 - 1) * 192,
                "max_file_bytes": 2**63 - 1,
            }
            for index in range(2048)
        ]
        library_items = [
            {
                "material_id": f"{index:024x}",
                "source": {
                    "scene": f"{index:06d}_235959",
                    "recorded_date": "9999-12-31",
                    "recorded_time": "23:59:59",
                },
                "imported_at": "x" * 64,
                "annotations": {
                    "title": "😀" * 160,
                    "note": "😀" * 2000,
                    "tags": tags,
                },
                "roles": ["front", "rear", "mix"],
                "segment_count": 192,
                "total_bytes": (2**63 - 1) * 192,
                "max_file_bytes": 2**63 - 1,
            }
            for index in range(80)
        ]
        controller = MODULE.AudioControl(
            runner=self.Runner(
                sessions=source_sessions,
                library_items=library_items,
            ),
            telemetry=None,
        )
        workspace = controller.h2_workspace()
        encoded = (
            json.dumps(
                workspace,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            + "\n"
        ).encode("utf-8")
        self.assertEqual(len(workspace["source"]["sessions"]), 2048)
        self.assertEqual(len(workspace["library"]["items"]), 80)
        self.assertGreater(len(encoded), 1_048_576)
        self.assertLessEqual(
            len(encoded),
            MODULE.MAX_H2_WORKSPACE_RESPONSE_BYTES,
        )

    def test_h2_source_projection_never_reads_persistent_library(self):
        runner = self.Runner()
        controller = MODULE.AudioControl(runner=runner, telemetry=None)
        with mock.patch.object(
            controller,
            "_h2_library_projection",
            side_effect=AssertionError("source projection touched library"),
        ):
            source = controller.h2_source()
        self.assertEqual(source["kind"], "audio_h2_source")
        self.assertEqual(source["source"]["status"], "ready")
        self.assertEqual(source["source"]["count"], 1)
        self.assertFalse(any(call[0][2] == "library" for call in runner.calls))

    def test_h2_workspace_projects_source_and_empty_archive(self):
        runner = self.Runner()
        controller = MODULE.AudioControl(runner=runner, telemetry=None)
        workspace = controller.h2_workspace()
        self.assertEqual(workspace["kind"], "audio_h2_workspace")
        self.assertEqual(workspace["source"]["status"], "ready")
        self.assertEqual(workspace["source"]["count"], 1)
        self.assertEqual(workspace["source"]["skipped_invalid_sessions"], [])
        self.assertEqual(workspace["library"]["count"], 0)
        library_call, library_timeout = next(
            (call, timeout) for call, timeout in runner.calls if call[2] == "library"
        )
        self.assertEqual(library_timeout, controller._h2_library_timeout())
        self.assertEqual(
            library_timeout,
            controller._h2_timeout_for_bytes(
                MODULE.H2_MAX_CONTROL_LIBRARY_ITEMS
                * 2
                * MODULE.H2_MAX_METADATA_JSON_BYTES,
                passes=1,
                minimum=MODULE.H2_METADATA_TIMEOUT_SECONDS,
            ),
        )
        self.assertGreater(library_timeout, MODULE.H2_METADATA_TIMEOUT_SECONDS)
        self.assertIn("--projection", library_call)
        self.assertIn("control", library_call)
        self.assertFalse(workspace["source_delete_authorized"])
        session = workspace["source"]["sessions"][0]
        self.assertEqual(session["scene"], "170926_191401")
        self.assertEqual(
            session["audio_url"],
            "/api/v1/h2/source/170926_191401/audio/0",
        )
        expected_scan_timeout = controller._h2_timeout_for_bytes(
            3 * 1_048_576,
            passes=1,
            minimum=MODULE.H2_METADATA_TIMEOUT_SECONDS,
        )
        self.assertEqual(
            session["media_timeout_seconds"],
            controller._h2_source_media_outer_timeout_for_bytes(
                1_048_576,
                scan_timeout=expected_scan_timeout,
            ),
        )
        self.assertEqual(
            session["import_timeout_seconds"],
            controller._h2_import_action_timeout_for_bytes(
                3 * 1_048_576,
                scan_timeout=expected_scan_timeout,
            ),
        )

    def test_h2_workspace_surfaces_invalid_only_source_without_claiming_empty(self):
        controller = MODULE.AudioControl(
            runner=self.Runner(
                sessions=[],
                skipped_invalid_sessions=["170926_191402"],
            ),
            telemetry=None,
        )
        workspace = controller.h2_workspace()
        self.assertEqual(workspace["source"]["status"], "ready")
        self.assertEqual(workspace["source"]["count"], 0)
        self.assertEqual(
            workspace["source"]["skipped_invalid_sessions"],
            ["170926_191402"],
        )

    def test_h2_workspace_never_suppresses_import_by_scene_name_alone(self):
        archived = {
            "material_id": "a" * 24,
            "source": {
                "scene": "170926_191401",
                "recorded_date": "2026-09-17",
                "recorded_time": "19:14:01",
            },
            "annotations": {
                "title": "",
                "note": "",
                "tags": [],
            },
            "roles": ["mix"],
            "segment_count": 1,
            "total_bytes": 1_048_576,
            "max_file_bytes": 1_048_576,
        }
        controller = MODULE.AudioControl(
            runner=self.Runner(library_items=[archived]),
            telemetry=None,
        )
        workspace = controller.h2_workspace()
        session = workspace["source"]["sessions"][0]
        material = workspace["library"]["items"][0]
        self.assertEqual(session["scene"], archived["source"]["scene"])
        self.assertNotIn("already_imported", session)
        self.assertEqual(workspace["library"]["count"], 1)
        self.assertGreater(material["media_timeout_seconds"], 120)

    def test_h2_import_uses_material_lock_not_global_audio_action_lock(self):
        runner = self.Runner()
        controller = MODULE.AudioControl(runner=runner, telemetry=None)
        controller._action_lock.acquire()
        try:
            with mock.patch.object(
                controller,
                "h2_workspace",
                return_value={
                    "schema_version": 1,
                    "kind": "audio_h2_workspace",
                    "source": {"status": "ready", "count": 0, "sessions": []},
                    "library": {"count": 1, "items": []},
                    "source_delete_authorized": False,
                    "creative_handoff_authorized": False,
                },
            ):
                result = controller.perform_h2_action(
                    {"operation": "import", "scene": "170926_191401"}
                )
        finally:
            controller._action_lock.release()
        self.assertEqual(result["operation"], "import")
        budget_call, budget_timeout = runner.calls[0]
        self.assertEqual(budget_call[2], "scan")
        self.assertIn("--projection", budget_call)
        self.assertIn("budget", budget_call)
        self.assertEqual(budget_timeout, MODULE.H2_SCAN_BUDGET_TIMEOUT_SECONDS)
        scan_call, scan_timeout = runner.calls[1]
        self.assertEqual(scan_call[2], "scan")
        self.assertIn("--projection", scan_call)
        self.assertIn("control", scan_call)
        expected_scan_timeout = controller._h2_timeout_for_bytes(
            3 * 1_048_576,
            passes=1,
            minimum=MODULE.H2_METADATA_TIMEOUT_SECONDS,
        )
        self.assertEqual(scan_timeout, expected_scan_timeout)
        self.assertGreater(scan_timeout, MODULE.H2_METADATA_TIMEOUT_SECONDS)
        call, timeout = runner.calls[2]
        self.assertEqual(pathlib.Path(call[1]).name, "h2_ingest.py")
        self.assertIn("import", call)
        self.assertIn(str(MODULE.STATIC_H2_LIBRARY_ROOT), call)
        expected = controller._h2_timeout_for_bytes(
            3 * 1_048_576,
            passes=MODULE.H2_IMPORT_IO_PASSES,
            minimum=300,
        )
        self.assertEqual(timeout, expected)
        self.assertGreaterEqual(timeout, 300)

    def test_h2_import_timeout_runs_lock_bound_staging_cleanup_before_returning_error(self):
        class TimeoutImportRunner(self.Runner):
            def run(self, argv, *, timeout):
                command = argv[2] if len(argv) > 2 else ""
                if command == "import":
                    self.calls.append((tuple(argv), timeout))
                    raise MODULE.CommandTimedOut(
                        "Die lokale Audioabfrage hat das Zeitlimit erreicht."
                    )
                if command == "_cleanup-import-staging":
                    self.calls.append((tuple(argv), timeout))
                    return MODULE.CommandResult(
                        tuple(argv),
                        0,
                        json.dumps(
                            {
                                "schema_version": 1,
                                "kind": "audio_h2_import_staging_cleanup",
                                "library_root": str(MODULE.STATIC_H2_LIBRARY_ROOT),
                                "removed": 1,
                            }
                        ),
                        "",
                    )
                return super().run(argv, timeout=timeout)

        runner = TimeoutImportRunner()
        controller = MODULE.AudioControl(runner=runner, telemetry=None)
        with self.assertRaisesRegex(MODULE.CommandTimedOut, "Zeitlimit"):
            controller.perform_h2_action(
                {"operation": "import", "scene": "170926_191401"}
            )
        commands = [call[0][2] for call in runner.calls]
        self.assertEqual(commands[-2:], ["import", "_cleanup-import-staging"])
        cleanup_call, cleanup_timeout = runner.calls[-1]
        self.assertEqual(cleanup_call[-1], str(MODULE.STATIC_H2_LIBRARY_ROOT))
        self.assertEqual(
            cleanup_timeout,
            MODULE.H2_STAGING_CLEANUP_TIMEOUT_SECONDS,
        )

    def test_h2_media_and_import_timeouts_scale_with_bound_master_bytes(self):
        controller = MODULE.AudioControl(runner=self.Runner(), telemetry=None)
        two_gib = 2 * 1024 * 1024 * 1024
        source_session = {
            "scene": "170926_191401",
            "recorded_date": "2026-09-17",
            "recorded_time": "19:14:01",
            "duration_seconds": 21.5,
            "roles": ["mix"],
            "segment_count": 1,
            "total_bytes": two_gib,
            "max_file_bytes": two_gib,
        }
        library_item = {
            "material_id": "a" * 24,
            "source": {
                "scene": "170926_191401",
                "recorded_date": "2026-09-17",
                "recorded_time": "19:14:01",
            },
            "annotations": {"title": "", "note": "", "tags": []},
            "roles": ["mix"],
            "segment_count": 1,
            "total_bytes": two_gib,
            "max_file_bytes": two_gib,
        }
        observed = []

        def fake_run(arguments, *, timeout, label, fallback):
            observed.append((tuple(arguments), timeout))
            if arguments[0] == "scan":
                projection = arguments[arguments.index("--projection") + 1]
                if projection == "budget":
                    return {
                        "schema_version": 1,
                        "kind": "audio_h2_source_scan_budget",
                        "projection": "control-budget-v1",
                        "read_only": True,
                        "source_mutated": False,
                        "matching_session_count": 1,
                        "candidate_file_count": 1,
                        "total_candidate_bytes": two_gib,
                    }
                return {
                    "schema_version": 1,
                    "kind": "audio_h2_source_scan",
                    "projection": "control-v1",
                    "read_only": True,
                    "source_mutated": False,
                    "count": 1,
                    "sessions": [source_session],
                    "skipped_invalid_sessions": [],
                }
            if arguments[0] == "library":
                return {
                    "schema_version": 1,
                    "kind": "audio_material_library",
                    "projection": "control-v1",
                    "read_only": True,
                    "count": 1,
                    "total_count": 1,
                    "truncated": False,
                    "items": [library_item],
                }
            if arguments[0] == "source-media":
                return {"schema_version": 1, "kind": "audio_h2_source_media_binding"}
            return {"schema_version": 1, "kind": "audio_h2_material_media_binding"}

        with (
            mock.patch.object(controller, "_run_h2_command", side_effect=fake_run),
            mock.patch.object(controller, "_validate_h2_media_binding"),
        ):
            controller.verified_h2_source_media("170926_191401", 0)
            controller.verified_h2_material_media("a" * 24, 0)

        control_scan_timeout = next(
            timeout
            for arguments, timeout in observed
            if arguments[0] == "scan"
            and arguments[arguments.index("--projection") + 1] == "control"
        )
        source_timeout = next(
            timeout for arguments, timeout in observed if arguments[0] == "source-media"
        )
        material_timeout = next(
            timeout for arguments, timeout in observed if arguments[0] == "material-media"
        )
        self.assertGreater(control_scan_timeout, MODULE.H2_METADATA_TIMEOUT_SECONDS)
        self.assertEqual(
            control_scan_timeout,
            controller._h2_timeout_for_bytes(
                two_gib,
                passes=1,
                minimum=MODULE.H2_METADATA_TIMEOUT_SECONDS,
            ),
        )
        self.assertGreater(source_timeout, 60)
        self.assertGreater(material_timeout, 120)
        self.assertEqual(
            source_timeout,
            controller._h2_source_media_binding_timeout_for_bytes(
                two_gib,
                scan_timeout=control_scan_timeout,
            ),
        )
        self.assertEqual(
            material_timeout,
            controller._h2_material_binding_timeout_for_bytes(two_gib),
        )

        workspace_controller = MODULE.AudioControl(
            runner=self.Runner(
                sessions=[source_session],
                library_items=[library_item],
            ),
            telemetry=None,
        )
        workspace = workspace_controller.h2_workspace()
        source_projection = workspace["source"]["sessions"][0]
        source_outer = source_projection["media_timeout_seconds"]
        import_outer = source_projection["import_timeout_seconds"]
        material_outer = workspace["library"]["items"][0]["media_timeout_seconds"]
        expected_scan_timeout = controller._h2_timeout_for_bytes(
            two_gib,
            passes=1,
            minimum=MODULE.H2_METADATA_TIMEOUT_SECONDS,
        )
        self.assertEqual(
            source_outer,
            controller._h2_source_media_outer_timeout_for_bytes(
                two_gib,
                scan_timeout=expected_scan_timeout,
            ),
        )
        self.assertEqual(
            material_outer,
            controller._h2_material_media_outer_timeout_for_bytes(
                two_gib,
                max_file_bytes=two_gib,
            ),
        )
        self.assertEqual(
            import_outer,
            controller._h2_import_action_timeout_for_bytes(
                two_gib,
                scan_timeout=expected_scan_timeout,
            ),
        )
        self.assertGreater(source_outer, source_timeout)
        self.assertGreater(material_outer, material_timeout)
        self.assertGreater(
            import_outer,
            controller._h2_timeout_for_bytes(
                two_gib,
                passes=MODULE.H2_IMPORT_IO_PASSES,
                minimum=300,
            ),
        )

    def test_h2_annotation_rejects_unencodable_or_control_text_before_subprocess(self):
        runner = self.Runner()
        controller = MODULE.AudioControl(runner=runner, telemetry=None)
        invalid_payloads = (
            {
                "operation": "annotate",
                "material_id": "a" * 24,
                "title": "nul\x00title",
                "note": "",
                "tags": [],
            },
            {
                "operation": "annotate",
                "material_id": "a" * 24,
                "title": "\ud800",
                "note": "",
                "tags": [],
            },
            {
                "operation": "annotate",
                "material_id": "a" * 24,
                "title": "",
                "note": "",
                "tags": ["bad\x00tag"],
            },
        )
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                before = len(runner.calls)
                with self.assertRaises(MODULE.ControlError):
                    controller.perform_h2_action(payload)
                self.assertEqual(len(runner.calls), before)

    def test_h2_annotation_budget_and_readback_never_scan_source(self):
        material = {
            "material_id": "a" * 24,
            "source": {
                "scene": "170926_191401",
                "recorded_date": "2026-09-17",
                "recorded_time": "19:14:01",
            },
            "imported_at": "2026-09-17T19:15:00+00:00",
            "annotations": {"title": "", "note": "", "tags": []},
            "roles": ["mix"],
            "segment_count": 1,
            "total_bytes": 1_048_576,
            "max_file_bytes": 1_048_576,
        }
        runner = self.Runner(library_items=[material], budget_error=True)
        controller = MODULE.AudioControl(runner=runner, telemetry=None)

        budget = controller.h2_library_budget()
        self.assertEqual(budget["kind"], "audio_h2_library_budget")
        self.assertGreater(budget["annotation_timeout_seconds"], 0)
        self.assertEqual(runner.calls, [])

        result = controller.perform_h2_action(
            {
                "operation": "annotate",
                "material_id": "a" * 24,
                "title": "Archiv",
                "note": "Quelle darf dafür nicht gelesen werden.",
                "tags": ["archiv"],
            }
        )
        commands = [call[0][2] for call in runner.calls]
        self.assertEqual(commands, ["annotate", "library"])
        self.assertNotIn("scan", commands)
        self.assertNotIn("workspace", result)
        self.assertEqual(result["library"]["kind"], "audio_h2_library")
        self.assertEqual(result["library"]["library"]["count"], 1)

    def test_h2_annotation_normalizes_before_argv(self):
        runner = self.Runner()
        controller = MODULE.AudioControl(runner=runner, telemetry=None)
        with mock.patch.object(
            controller,
            "h2_library",
            return_value={
                "schema_version": 1,
                "kind": "audio_h2_library",
                "library": {"count": 1, "items": []},
            },
        ):
            controller.perform_h2_action(
                {
                    "operation": "annotate",
                    "material_id": "a" * 24,
                    "title": "  Titel  ",
                    "note": "\nNotiz\t",
                    "tags": [" Metall ", "metall", "", " Raum "],
                }
            )
        call, _timeout = runner.calls[0]
        self.assertIn("--title=Titel", call)
        self.assertIn("--note=Notiz", call)
        self.assertIn('--tags-json=["Metall","Raum"]', call)

    def test_h2_annotation_argv_binds_leading_dashes_as_values(self):
        runner = self.Runner()
        controller = MODULE.AudioControl(runner=runner, telemetry=None)
        with mock.patch.object(
            controller,
            "h2_library",
            return_value={
                "schema_version": 1,
                "kind": "audio_h2_library",
                "library": {"count": 1, "items": []},
            },
        ):
            controller.perform_h2_action(
                {
                    "operation": "annotate",
                    "material_id": "a" * 24,
                    "title": "- draft",
                    "note": "- note",
                    "tags": ["- tag"],
                }
            )
        call, timeout = runner.calls[0]
        self.assertIn("--title=- draft", call)
        self.assertIn("--note=- note", call)
        self.assertIn('--tags-json=["- tag"]', call)
        self.assertNotIn("- draft", call)
        self.assertNotIn("- note", call)
        self.assertEqual(
            timeout,
            controller._h2_annotation_command_timeout(),
        )

    def test_h2_library_accepts_only_bounded_migration_pending_projection(self):
        report = {
            "schema_version": 1,
            "kind": "audio_material_library",
            "projection": "control-v1",
            "read_only": True,
            "items": [],
            "count": 0,
            "total_count": 1,
            "projected_count": 1,
            "truncated": False,
            "migration_pending": [
                {
                    "material_id": "a" * 24,
                    "status": "migration_required",
                    "metadata": ["manifest.json"],
                }
            ],
            "migration_pending_count": 1,
        }
        MODULE.AudioControl._validate_h2_library(report)

        controller = MODULE.AudioControl(runner=self.Runner(), telemetry=None)
        with mock.patch.object(
            controller,
            "_h2_library_report",
            return_value=report,
        ):
            projected = controller._h2_library_projection()
        self.assertEqual(projected["count"], 0)
        self.assertEqual(projected["projected_count"], 1)
        self.assertEqual(projected["migration_pending_count"], 1)
        self.assertEqual(projected["migration_pending"], report["migration_pending"])

        invalid = dict(report)
        invalid["migration_pending"] = [
            {
                "material_id": "a" * 24,
                "status": "migration_required",
                "metadata": ["master.wav"],
            }
        ]
        with self.assertRaisesRegex(
            MODULE.ControlError,
            "Migrationshinweis",
        ):
            MODULE.AudioControl._validate_h2_library(invalid)

    def test_h2_workspace_never_scans_remote_inbox(self):
        runner = self.Runner()
        controller = MODULE.AudioControl(runner=runner, telemetry=None)
        with mock.patch.object(
            controller,
            "_h2_remote_transfer_roots",
            side_effect=AssertionError("workspace touched remote inbox"),
        ):
            workspace = controller.h2_workspace()
        self.assertEqual(workspace["kind"], "audio_h2_workspace")
        self.assertNotIn("remote_inbox", workspace)

    def test_h2_remote_inbox_projects_only_two_latest_safe_transfers(self):
        with tempfile.TemporaryDirectory() as directory:
            inbox = pathlib.Path(directory) / "H2-Remote-Inbox"
            inbox.mkdir(mode=0o700)
            transfer_times = (
                ("old", 1_000_000_000),
                ("middle", 2_000_000_000),
                ("new", 3_000_000_000),
            )
            for name, mtime_ns in transfer_times:
                transfer = inbox / name
                transfer.mkdir(mode=0o700)
                os.utime(transfer, ns=(mtime_ns, mtime_ns))
            runner = self.Runner()
            controller = MODULE.AudioControl(runner=runner, telemetry=None)
            with mock.patch.object(MODULE, "STATIC_H2_REMOTE_INBOX_ROOT", inbox):
                remote = controller.h2_remote_inbox()
            projected = remote["inbox"]
            self.assertEqual(projected["transfer_count"], 2)
            self.assertEqual(projected["total_transfer_count"], 3)
            self.assertTrue(projected["truncated"])
            self.assertEqual(projected["count"], 2)
            self.assertEqual(
                [item["transfer_id"] for item in projected["sessions"]],
                ["new", "middle"],
            )
            self.assertFalse(remote["source_delete_authorized"])

    def test_h2_remote_inbox_future_mtime_cannot_pin_projection_slot(self):
        with tempfile.TemporaryDirectory() as directory:
            inbox = pathlib.Path(directory) / "H2-Remote-Inbox"
            inbox.mkdir(mode=0o700)
            future = inbox / "z-future"
            future.mkdir(mode=0o700)
            future_ns = time.time_ns() + 365 * 24 * 60 * 60 * 1_000_000_000
            os.utime(future, ns=(future_ns, future_ns))
            for name in ("a-newer", "b-newest"):
                (inbox / name).mkdir(mode=0o700)
            runner = self.Runner()
            controller = MODULE.AudioControl(runner=runner, telemetry=None)
            with mock.patch.object(MODULE, "STATIC_H2_REMOTE_INBOX_ROOT", inbox):
                projected = controller.h2_remote_inbox()["inbox"]
            self.assertEqual(projected["transfer_count"], 2)
            self.assertNotIn(
                "z-future",
                [item["transfer_id"] for item in projected["sessions"]],
            )

    def test_h2_remote_inbox_streams_large_root_without_entry_count_dos(self):
        with tempfile.TemporaryDirectory() as directory:
            inbox = pathlib.Path(directory) / "H2-Remote-Inbox"
            inbox.mkdir(mode=0o700)
            for index in range(6):
                transfer = inbox / f"transfer-{index}"
                transfer.mkdir(mode=0o700)
                mtime_ns = (index + 1) * 1_000_000_000
                os.utime(transfer, ns=(mtime_ns, mtime_ns))
            runner = self.Runner()
            controller = MODULE.AudioControl(runner=runner, telemetry=None)
            with mock.patch.object(MODULE, "STATIC_H2_REMOTE_INBOX_ROOT", inbox):
                projected = controller.h2_remote_inbox()["inbox"]
            self.assertEqual(projected["transfer_count"], 2)
            self.assertEqual(projected["total_transfer_count"], 6)
            self.assertTrue(projected["truncated"])
            self.assertEqual(
                [item["transfer_id"] for item in projected["sessions"]],
                ["transfer-5", "transfer-4"],
            )

    def test_h2_remote_inbox_bounds_root_work_without_locking_whole_inbox(self):
        with tempfile.TemporaryDirectory() as directory:
            inbox = pathlib.Path(directory) / "H2-Remote-Inbox"
            inbox.mkdir(mode=0o700)
            for index in range(6):
                (inbox / f"transfer-{index}").mkdir(mode=0o700)
            runner = self.Runner()
            controller = MODULE.AudioControl(runner=runner, telemetry=None)
            with (
                mock.patch.object(MODULE, "STATIC_H2_REMOTE_INBOX_ROOT", inbox),
                mock.patch.object(MODULE, "H2_REMOTE_MAX_ROOT_ENTRIES", 3),
            ):
                budget = controller.h2_remote_inbox_budget()
                projected = controller.h2_remote_inbox()["inbox"]
            self.assertFalse(budget["enumeration_complete"])
            self.assertFalse(budget["counts_exact"])
            self.assertTrue(budget["truncated"])
            self.assertEqual(budget["total_transfer_count"], 3)
            self.assertFalse(projected["enumeration_complete"])
            self.assertFalse(projected["counts_exact"])
            self.assertEqual(projected["status"], "partial")
            self.assertTrue(projected["truncated"])
            self.assertEqual(projected["total_transfer_count"], 3)
            self.assertEqual(projected["transfer_count"], 2)

    def test_h2_remote_direct_budget_survives_zero_projection_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            inbox = pathlib.Path(directory) / "H2-Remote-Inbox"
            inbox.mkdir(mode=0o700)
            transfer = inbox / "known-transfer"
            transfer.mkdir(mode=0o700)
            runner = self.Runner()
            controller = MODULE.AudioControl(runner=runner, telemetry=None)
            with (
                mock.patch.object(MODULE, "STATIC_H2_REMOTE_INBOX_ROOT", inbox),
                mock.patch.object(MODULE, "H2_REMOTE_MAX_ROOT_ENTRIES", 0),
            ):
                projected = controller.h2_remote_inbox()["inbox"]
                budget = controller.h2_remote_import_budget(
                    "known-transfer",
                    "170926_191401",
                )
            self.assertFalse(projected["enumeration_complete"])
            self.assertEqual(projected["transfer_count"], 0)
            self.assertEqual(budget["transfer_id"], "known-transfer")
            self.assertEqual(budget["scene"], "170926_191401")

    def test_h2_remote_inbox_bounds_unsafe_ids_but_keeps_exact_count(self):
        with tempfile.TemporaryDirectory() as directory:
            inbox = pathlib.Path(directory) / "H2-Remote-Inbox"
            inbox.mkdir(mode=0o700)
            for index in range(5):
                transfer = inbox / f"unsafe-{index}"
                transfer.mkdir(mode=0o700)
                transfer.chmod(0o777)
            runner = self.Runner()
            controller = MODULE.AudioControl(runner=runner, telemetry=None)
            with (
                mock.patch.object(MODULE, "STATIC_H2_REMOTE_INBOX_ROOT", inbox),
                mock.patch.object(MODULE, "H2_REMOTE_MAX_SKIPPED_TRANSFER_IDS", 2),
            ):
                budget = controller.h2_remote_inbox_budget()
                projected = controller.h2_remote_inbox()["inbox"]
            self.assertEqual(budget["skipped_unsafe_transfer_count"], 5)
            self.assertEqual(projected["skipped_invalid_transfer_count"], 5)
            self.assertEqual(len(projected["skipped_invalid_transfers"]), 2)
            self.assertTrue(projected["skipped_invalid_transfers_truncated"])
            self.assertTrue(
                set(projected["skipped_invalid_transfers"])
                <= {f"unsafe-{index}" for index in range(5)}
            )

    def test_h2_remote_import_budget_addresses_transfer_outside_projection(self):
        with tempfile.TemporaryDirectory() as directory:
            inbox = pathlib.Path(directory) / "H2-Remote-Inbox"
            inbox.mkdir(mode=0o700)
            transfer_times = (
                ("old", 1_000_000_000),
                ("middle", 2_000_000_000),
                ("new", 3_000_000_000),
            )
            for name, mtime_ns in transfer_times:
                transfer = inbox / name
                transfer.mkdir(mode=0o700)
                os.utime(transfer, ns=(mtime_ns, mtime_ns))
            runner = self.Runner()
            controller = MODULE.AudioControl(runner=runner, telemetry=None)
            with mock.patch.object(MODULE, "STATIC_H2_REMOTE_INBOX_ROOT", inbox):
                projected = controller.h2_remote_inbox()["inbox"]
                budget = controller.h2_remote_import_budget(
                    "old",
                    "170926_191401",
                )
            self.assertNotIn(
                "old",
                [item["transfer_id"] for item in projected["sessions"]],
            )
            self.assertEqual(
                budget,
                {
                    "schema_version": 1,
                    "kind": "audio_h2_remote_import_budget",
                    "source": "remote-inbox",
                    "transfer_id": "old",
                    "scene": "170926_191401",
                    "import_timeout_seconds": budget["import_timeout_seconds"],
                    "read_only": True,
                    "source_mutated": False,
                },
            )
            self.assertGreater(budget["import_timeout_seconds"], 0)
            budget_scan = runner.calls[-2][0]
            control_scan = runner.calls[-1][0]
            self.assertEqual(budget_scan[2], "scan")
            self.assertEqual(control_scan[2], "scan")
            self.assertEqual(
                budget_scan[budget_scan.index("--source-root") + 1],
                str(inbox / "old"),
            )
            self.assertEqual(
                control_scan[control_scan.index("--source-root") + 1],
                str(inbox / "old"),
            )
            self.assertEqual(
                budget_scan[budget_scan.index("--projection") + 1],
                "budget",
            )
            self.assertEqual(
                control_scan[control_scan.index("--projection") + 1],
                "control",
            )
            with mock.patch.object(MODULE, "STATIC_H2_REMOTE_INBOX_ROOT", inbox):
                with self.assertRaises(MODULE.ControlError):
                    controller.h2_remote_import_budget(
                        "old",
                        "../bad",
                    )

    def test_h2_device_import_timeout_covers_pre_scan_import_and_workspace_readback(self):
        controller = MODULE.AudioControl(runner=self.Runner(), telemetry=None)
        byte_count = 8 * 1024 * 1024 * 1024
        scan_timeout = 321.0
        import_work = controller._h2_timeout_for_bytes(
            byte_count,
            passes=MODULE.H2_IMPORT_IO_PASSES,
            minimum=300,
        )
        post_workspace = controller._h2_workspace_timeout_for_scan(scan_timeout)
        expected = (
            MODULE.H2_SCAN_BUDGET_TIMEOUT_SECONDS
            + scan_timeout
            + import_work
            + post_workspace
        )
        projected = controller._h2_import_action_timeout_for_bytes(
            byte_count,
            scan_timeout=scan_timeout,
        )
        self.assertEqual(projected, expected)
        self.assertGreater(
            projected,
            MODULE.H2_SCAN_BUDGET_TIMEOUT_SECONDS + scan_timeout + import_work,
        )

    def test_h2_remote_import_timeout_covers_pre_scan_import_and_library_readback(self):
        controller = MODULE.AudioControl(runner=self.Runner(), telemetry=None)
        byte_count = 8 * 1024 * 1024 * 1024
        scan_timeout = 321.0
        import_work = controller._h2_timeout_for_bytes(
            byte_count,
            passes=MODULE.H2_IMPORT_IO_PASSES,
            minimum=300,
        )
        post_library = controller._h2_library_timeout()
        expected = (
            MODULE.H2_SCAN_BUDGET_TIMEOUT_SECONDS
            + scan_timeout
            + import_work
            + post_library
            + MODULE.REQUEST_IO_TIMEOUT_SECONDS
        )
        projected = controller._h2_remote_import_action_timeout_for_bytes(
            byte_count,
            scan_timeout=scan_timeout,
        )
        self.assertEqual(projected, expected)
        self.assertGreater(
            projected,
            MODULE.H2_SCAN_BUDGET_TIMEOUT_SECONDS + scan_timeout + import_work,
        )

    def test_h2_remote_import_budget_rejects_missing_valid_scene(self):
        with tempfile.TemporaryDirectory() as directory:
            inbox = pathlib.Path(directory) / "H2-Remote-Inbox"
            transfer = inbox / "ipad-260926"
            transfer.mkdir(parents=True, mode=0o700)
            controller = MODULE.AudioControl(runner=self.Runner(), telemetry=None)
            report = {
                "sessions": [
                    {
                        "scene": "170926_191400",
                        "total_bytes": 1024,
                    }
                ]
            }
            with (
                mock.patch.object(MODULE, "STATIC_H2_REMOTE_INBOX_ROOT", inbox),
                mock.patch.object(
                    controller,
                    "_h2_control_scan_for_root",
                    return_value=(report, 123.0),
                ) as control_scan,
                mock.patch.object(
                    controller,
                    "_h2_remote_import_action_timeout_for_bytes",
                ) as timeout_for_bytes,
            ):
                with self.assertRaisesRegex(
                    MODULE.ControlError,
                    "Remote-H2-Szene ist nicht importierbar",
                ):
                    controller.h2_remote_import_budget(
                        "ipad-260926",
                        "170926_191401",
                    )
            control_scan.assert_called_once_with(transfer)
            timeout_for_bytes.assert_not_called()

    def test_h2_remote_import_budget_uses_requested_scene_actual_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            inbox = pathlib.Path(directory) / "H2-Remote-Inbox"
            transfer = inbox / "ipad-260926"
            transfer.mkdir(parents=True, mode=0o700)
            controller = MODULE.AudioControl(runner=self.Runner(), telemetry=None)
            actual_bytes = 8 * 1024 * 1024 * 1024
            report = {
                "sessions": [
                    {
                        "scene": "170926_191401",
                        "total_bytes": actual_bytes,
                    }
                ]
            }
            with (
                mock.patch.object(MODULE, "STATIC_H2_REMOTE_INBOX_ROOT", inbox),
                mock.patch.object(
                    controller,
                    "_h2_control_scan_for_root",
                    return_value=(report, 123.0),
                ) as control_scan,
                mock.patch.object(
                    controller,
                    "_h2_remote_import_action_timeout_for_bytes",
                    return_value=999.0,
                ) as timeout_for_bytes,
            ):
                budget = controller.h2_remote_import_budget(
                    "ipad-260926",
                    "170926_191401",
                )
            control_scan.assert_called_once_with(transfer)
            timeout_for_bytes.assert_called_once_with(
                actual_bytes,
                scan_timeout=123.0,
            )
            self.assertEqual(budget["import_timeout_seconds"], 999.0)

    def test_h2_remote_transfer_budget_covers_requested_import_budget_scan(self):
        with tempfile.TemporaryDirectory() as directory:
            inbox = pathlib.Path(directory) / "H2-Remote-Inbox"
            transfer = inbox / "ipad-260926"
            transfer.mkdir(parents=True, mode=0o700)
            controller = MODULE.AudioControl(runner=self.Runner(), telemetry=None)
            scan_timeout = 974.0
            with (
                mock.patch.object(MODULE, "STATIC_H2_REMOTE_INBOX_ROOT", inbox),
                mock.patch.object(
                    controller,
                    "_h2_scan_budget_for_root",
                    return_value=({"kind": "unused"}, scan_timeout),
                ) as scan_budget,
            ):
                budget = controller.h2_remote_transfer_budget("ipad-260926")
            scan_budget.assert_called_once_with(transfer)
            self.assertEqual(budget["kind"], "audio_h2_remote_transfer_budget")
            self.assertEqual(budget["transfer_id"], "ipad-260926")
            self.assertEqual(
                budget["import_budget_timeout_seconds"],
                MODULE.H2_SCAN_BUDGET_TIMEOUT_SECONDS
                + scan_timeout
                + MODULE.REQUEST_IO_TIMEOUT_SECONDS,
            )
            self.assertGreater(budget["import_budget_timeout_seconds"], 1800.0)

    def test_h2_remote_transfer_identity_rejects_escape_symlink_and_world_write(self):
        with tempfile.TemporaryDirectory() as directory:
            inbox = pathlib.Path(directory) / "H2-Remote-Inbox"
            inbox.mkdir(mode=0o700)
            outside = pathlib.Path(directory) / "outside"
            outside.mkdir(mode=0o700)
            (inbox / "linked").symlink_to(outside, target_is_directory=True)
            unsafe = inbox / "unsafe"
            unsafe.mkdir(mode=0o700)
            unsafe.chmod(0o777)
            with mock.patch.object(MODULE, "STATIC_H2_REMOTE_INBOX_ROOT", inbox):
                for transfer_id in ("../x", "x/y", ".", "..", "bad id"):
                    with self.subTest(transfer_id=transfer_id), self.assertRaises(
                        MODULE.ControlError
                    ):
                        MODULE.AudioControl._h2_remote_transfer_root(transfer_id)
                for transfer_id in ("linked", "unsafe"):
                    with self.subTest(transfer_id=transfer_id), self.assertRaisesRegex(
                        MODULE.ControlError,
                        "sichere lokale Identität",
                    ):
                        MODULE.AudioControl._h2_remote_transfer_root(transfer_id)

    def test_h2_remote_import_uses_only_server_bound_transfer_root(self):
        with tempfile.TemporaryDirectory() as directory:
            base = pathlib.Path(directory)
            inbox = base / "H2-Remote-Inbox"
            transfer = inbox / "ipad-260926"
            transfer.mkdir(parents=True, mode=0o700)
            library = base / "library"
            runner = self.Runner()
            controller = MODULE.AudioControl(runner=runner, telemetry=None)
            payload = {
                "operation": "import",
                "source": "remote-inbox",
                "transfer_id": "ipad-260926",
                "scene": "170926_191401",
            }
            with (
                mock.patch.object(MODULE, "STATIC_H2_REMOTE_INBOX_ROOT", inbox),
                mock.patch.object(
                    MODULE,
                    "_current_h2_library_root",
                    return_value=library,
                ),
            ):
                result = controller.perform_h2_action(payload)
                import_call = next(
                    call for call, _timeout in runner.calls if call[2] == "import"
                )
                self.assertEqual(
                    import_call[import_call.index("--source-root") + 1],
                    str(transfer),
                )
                self.assertEqual(result["source"], "remote-inbox")
                self.assertEqual(result["transfer_id"], "ipad-260926")
                self.assertEqual(result["library"]["kind"], "audio_h2_library")
                self.assertNotIn("workspace", result)
                before = len(runner.calls)
                with self.assertRaises(MODULE.ControlError):
                    controller.perform_h2_action(
                        {**payload, "source_root": "/tmp/client-selected"}
                    )
                self.assertEqual(len(runner.calls), before)

    def test_h2_surface_is_task_named_and_has_no_delete_action(self):
        javascript = (ROOT / "ui" / "app.js").read_text()
        html = (ROOT / "ui" / "index.html").read_text()
        for needle in (
            "Material importieren",
            "Mein Klangmaterial",
            "BEHALTEN",
            "Was ist zu hören?",
            "Originale werden beim Archivieren nicht vom H2 gelöscht",
            "Von unterwegs lesen",
            "Von unterwegs",
            "Vom Aufnahmegerät",
        ):
            self.assertIn(needle, html + javascript)
        self.assertNotIn(">Remote-Inbox<", html)
        self.assertNotIn("Remote-H2-Import", javascript)
        self.assertIn('fetchJson("/api/v1/actions/h2"', javascript)
        self.assertIn("function h2ActionsAllowed()", javascript)
        self.assertIn('fetchJson("/bridge/v1/actions/h2"', javascript)
        self.assertIn('fetchJson("/api/v1/h2/remote-inbox"', javascript)
        self.assertIn("state.h2RemoteInboxLoading ||", javascript)
        self.assertIn('state.remoteActionScopes.includes("h2")', javascript)
        self.assertIn("h2_material_control", javascript)
        self.assertIn("note.maxLength = 2000", javascript)
        self.assertNotIn('operation: "delete"', javascript)
        self.assertNotIn('operation: "source-delete"', javascript)



class TelemetryTruthSeparationTests(unittest.TestCase):
    def test_slow_truth_sequence_and_cache_freshness_are_independent(self):
        now = [100.0]
        runner = FakeRunner()
        controller = MODULE.AudioControl(
            runner=runner,
            telemetry=None,
            cache_seconds=5.0,
            clock=lambda: now[0],
        )
        first = controller.snapshot()
        self.assertEqual(first["truth_stream"]["sequence"], 1)
        self.assertEqual(first["truth_stream"]["freshness"], "fresh")
        self.assertEqual(first["truth_stream"]["age_ms"], 0)

        now[0] += 1.25
        cached = controller.snapshot()
        self.assertEqual(cached["truth_stream"]["sequence"], 1)
        self.assertEqual(cached["truth_stream"]["freshness"], "cached")
        self.assertEqual(cached["truth_stream"]["age_ms"], 1250)
        self.assertEqual(cached["generated_at"], first["generated_at"])

        refreshed = controller.snapshot(refresh=True)
        self.assertEqual(refreshed["truth_stream"]["sequence"], 2)
        self.assertEqual(refreshed["truth_stream"]["freshness"], "fresh")
        self.assertEqual(refreshed["truth_stream"]["age_ms"], 0)
        self.assertEqual(runner.doctor_calls, 2)

    def test_ui_rejects_out_of_order_telemetry_and_tracks_presentation(self):
        source = (ROOT / "ui" / "app.js").read_text()
        for needle in (
            "telemetryRequestSequence: 0",
            "telemetryPresentationSequence: 0",
            "const requestId = ++state.telemetryRequestSequence",
            "requestId !== state.telemetryRequestSequence",
            "state.telemetryPresentationSequence += 1",
            "state.telemetryPresentedRequest = requestId",
            "Wahrheit Seq",
            "snapshot.truth_stream",
            "window.setTimeout(telemetryPollTick",
            "requestTelemetry().finally(() => scheduleTelemetryPolling())",
            "unvollständige Beobachtung",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, source)



if __name__ == "__main__":
    unittest.main()
