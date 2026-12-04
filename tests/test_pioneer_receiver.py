"""No real network or audio effects in ordinary tests."""
import importlib.util
import pathlib
import socket
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("pioneer_receiver", ROOT / "scripts/pioneer_receiver.py")
P = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(P)


class FakeSession:
    def __init__(self, receiver):
        self.receiver = receiver

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def request(self, command, pattern):
        import re
        self.receiver.commands.append(command)
        if command in ("0001SR", "0008SR"):
            if not self.receiver.ignore_write:
                self.receiver.mode = {"0001SR": "0110", "0008SR": "0701"}[command]
            if self.receiver.lose_ack:
                raise OSError("ack lost")
            return "SR" + command[:4]
        replies = {"?P": "PWR0", "?V": "VOL082", "?M": "MUT1", "?F": "FN04",
                   "?L": "LM" + self.receiver.mode, "?MC": "MC1",
                   "?L__CLV": "CLVL__48", "?R__CLV": "CLVR__48",
                   "?C__CLV": "CLVC__45", "?SL_CLV": "CLVSL_57",
                   "?SR_CLV": "CLVSR_53"}
        value = self.receiver.overrides.get(command, replies.get(command))
        return value if value is not None and re.fullmatch(pattern, value) else None


class FakeReceiver:
    def __init__(self):
        self.mode = "0110"
        self.commands = []
        self.overrides = {}
        self.lose_ack = False
        self.ignore_write = False

    def controller(self):
        return P.PioneerReceiver("receiver.local", resolver=lambda _: "192.168.1.1",
                                 session_factory=lambda _: FakeSession(self))


def payload(mode="PURE DIRECT"):
    return {"mode": mode, "expected_mode_code": "0110",
            "expected_input_code": "04", "expected_volume_code": 82}


def graph_telemetry(*, sink=True, linked=True, truncated=False, age=500):
    nodes = [{"id": 2, "name": "browser", "media_class": "Stream/Output/Audio",
              "state": "running"},
             {"id": 3, "name": "alsa_input.usb-MOTU_M2_serial", "media_class": "Audio/Source",
              "state": "running"}]
    if sink:
        nodes.append({"id": 1, "name": "alsa_output.usb-MOTU_M2_serial.HiFi__Line__sink",
                      "media_class": "Audio/Sink", "state": "running" if linked else "suspended"})
    links = ([{"input_node": 1, "output_node": 2, "state": "active"}]
             if linked and sink else [])
    return {"running": True, "streams": [
        {"id": "device-graph", "availability": "live", "age_ms": age,
         "stale_after_ms": 8000, "updated_at": "2026-12-04T17:00:00Z",
         "value": {"truncated": truncated, "observed_nodes": nodes,
                   "observed_links": links, "node_count": len(nodes), "link_count": len(links)}},
        {"id": "audio-levels", "availability": "live",
         "value": {"channels_analysis": [{"channel": "FL", "rms_dbfs": -160},
                                         {"channel": "FR", "rms_dbfs": -5}]}}]}


class SpeakerDiagnosisTests(unittest.TestCase):
    def test_graph_is_not_playback_measurement(self):
        receiver = FakeReceiver().controller().observe()
        report = P.speaker_diagnosis(receiver, graph_telemetry())
        self.assertEqual(report["playback_graph"]["state"], "motu_sink_observed")
        self.assertEqual(report["playback_graph"]["direct_playback_links"], 1)
        self.assertEqual(report["front_trim_difference_db"], 0)
        self.assertEqual(report["playback_levels"], "not_measured")
        self.assertEqual(report["acoustic_output"], "not_observed")
        self.assertEqual(report["fault_location"], "not_established")
        self.assertNotIn("check_playback_route_if_playing", report["checks"])
        self.assertIn("swap_analog_inputs_if_one_side_silent", report["checks"])

    def test_offline_receiver_and_idle_graph_are_independent(self):
        report = P.speaker_diagnosis({"state": "unavailable"}, graph_telemetry(linked=False))
        self.assertIn("check_receiver_reachability", report["checks"])
        self.assertIn("check_playback_route_if_playing", report["checks"])
        self.assertEqual(report["playback_graph"]["motu_sink_state"], "suspended")
        self.assertEqual(report["playback_graph"]["direct_playback_links"], 0)
        self.assertEqual(report["fault_location"], "not_established")

    def test_stale_truncated_or_incomplete_graph_never_proves_absence(self):
        incomplete = graph_telemetry(sink=False)
        incomplete["streams"][0]["value"]["node_count"] += 1
        unavailable = graph_telemetry()
        unavailable["streams"][0]["availability"] = "unavailable"
        malformed = graph_telemetry()
        malformed["streams"][0]["value"]["observed_links"][0]["input_node"] = None
        for telemetry in (None, {}, graph_telemetry(truncated=True),
                          graph_telemetry(age=8001), incomplete, unavailable, malformed):
            with self.subTest(telemetry=telemetry):
                report = P.speaker_diagnosis({"state": "available"}, telemetry)
                self.assertEqual(report["playback_graph"]["state"], "unknown")
                self.assertIsNone(report["playback_graph"]["direct_playback_links"])
                self.assertNotIn("check_motu_connection", report["checks"])

    def test_source_is_not_sink(self):
        report = P.speaker_diagnosis({"state": "standby"}, graph_telemetry(sink=False))
        self.assertEqual(report["playback_graph"]["state"], "motu_sink_not_observed")
        self.assertIn("check_motu_connection", report["checks"])
        self.assertIn("check_receiver_standby", report["checks"])

    def test_ambiguous_sink_never_claims_unique_route(self):
        telemetry = graph_telemetry()
        graph = telemetry["streams"][0]["value"]
        graph["observed_nodes"].append(dict(graph["observed_nodes"][-1], id=4))
        graph["node_count"] += 1
        result = P.speaker_diagnosis({"state": "disabled"}, telemetry)
        self.assertEqual(result["playback_graph"]["state"], "motu_sink_ambiguous")
        self.assertIsNone(result["playback_graph"]["direct_playback_links"])
        self.assertIn("configure_receiver", result["checks"])

    def test_trim_difference_and_mute_are_configuration_only(self):
        receiver = {"state": "available", "muted": True,
                    "channel_levels_db": {"front_left": -1, "front_right": 3}}
        report = P.speaker_diagnosis(receiver, None)
        self.assertEqual(report["front_trim_difference_db"], 4)
        self.assertIn("check_receiver_mute", report["checks"])
        self.assertIn("check_front_trim_difference", report["checks"])
        self.assertEqual(report["fault_location"], "not_established")
        receiver["state"] = "partial"
        self.assertIsNone(P.speaker_diagnosis(receiver, None)["front_trim_difference_db"])
        receiver["state"] = "available"
        receiver["channel_levels_db"]["front_right"] = True
        self.assertIsNone(P.speaker_diagnosis(receiver, None)["front_trim_difference_db"])


class PioneerTests(unittest.TestCase):
    def test_eco_mode_is_observed_but_not_writable(self):
        fake = FakeReceiver()
        fake.mode = "0212"
        result = fake.controller().observe()
        self.assertEqual(result["mode"], "ECO MODE 1")
        self.assertNotIn("ECO MODE 1", result["mode_actions"])
        self.assertTrue(all(c.startswith("?") for c in fake.commands))


    def test_disabled_never_connects(self):
        resolve = mock.Mock(side_effect=AssertionError)
        state = P.PioneerReceiver("", resolver=resolve).observe()
        self.assertEqual(state["state"], "disabled")
        self.assertEqual(state["acoustic_output"], "not_observed")
        resolve.assert_not_called()

    def test_state_decodes_stereo_and_channel_levels(self):
        fake = FakeReceiver()
        state = fake.controller().observe()
        self.assertEqual(state["state"], "available")
        self.assertEqual(state["mode"], "STEREO")
        self.assertFalse(state["muted"])
        self.assertEqual(state["volume_code"], 82)
        self.assertEqual(state["channel_levels_db"]["front_left"], -1)
        self.assertEqual(state["channel_levels_db"]["surround_left"], 3.5)
        self.assertEqual(state["acoustic_output"], "not_observed")
        self.assertTrue(all(c.startswith("?") for c in fake.commands))

    def test_standby_does_not_send_other_commands(self):
        fake = FakeReceiver()
        fake.overrides["?P"] = "PWR1"
        state = fake.controller().observe()
        self.assertEqual(state["state"], "standby")
        self.assertFalse(state["power"])
        self.assertEqual(fake.commands, ["?P"])

    def test_partial_never_exposes_mode_actions(self):
        fake = FakeReceiver()
        fake.overrides["?L"] = None
        state = fake.controller().observe()
        self.assertEqual(state["state"], "partial")
        self.assertEqual(state["mode_actions"], [])

    def test_unreachable_and_busy_are_not_cached_success(self):
        def fail(_):
            raise OSError("unreachable")
        controller = P.PioneerReceiver("receiver.local", resolver=fail)
        self.assertEqual(controller.observe()["state"], "unavailable")
        controller._lock.acquire()
        try:
            self.assertEqual(controller.observe()["state"], "busy")
        finally:
            controller._lock.release()

    def test_mode_change_readback_even_if_ack_lost(self):
        fake = FakeReceiver()
        fake.lose_ack = True
        result = fake.controller().set_mode(payload())
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["receiver"]["mode"], "PURE DIRECT")
        self.assertEqual(fake.commands.count("0008SR"), 1)

    def test_mode_noop_sends_no_write(self):
        fake = FakeReceiver()
        result = fake.controller().set_mode(payload("STEREO"))
        self.assertFalse(result["changed"])
        self.assertTrue(all(c.startswith("?") for c in fake.commands))

    def test_stale_preimage_blocks_write(self):
        fake = FakeReceiver()
        fake.overrides["?V"] = "VOL083"
        with self.assertRaises(P.ReceiverError):
            fake.controller().set_mode(payload())
        self.assertTrue(all(c.startswith("?") for c in fake.commands))

    def test_failed_readback_never_retries(self):
        fake = FakeReceiver()
        fake.ignore_write = True
        with self.assertRaises(P.ReceiverError):
            fake.controller().set_mode(payload())
        self.assertEqual(fake.commands.count("0008SR"), 1)

    def test_invalid_action_never_connects(self):
        fake = FakeReceiver()
        for bad in (payload("ADVANCED GAME"), dict(payload(), raw="PO"),
                    dict(payload(), expected_volume_code=True)):
            with self.assertRaises(P.ReceiverError):
                fake.controller().set_mode(bad)
        self.assertEqual(fake.commands, [])

    def test_only_private_ipv4(self):
        self.assertEqual(P.private_ipv4("192.168.178.33"), "192.168.178.33")
        for value in ("127.0.0.1", "8.8.8.8", "::1", "192.168.1.999"):
            with self.assertRaises(P.ReceiverError):
                P.private_ipv4(value)

    def test_session_skips_unsolicited_and_handles_fragmentation(self):
        sock = mock.Mock()
        sock.recv.side_effect = [b"FL0220\r\nAUA00\r\nLM01", b"10\r\n"]
        with mock.patch.object(P.socket, "create_connection", return_value=sock):
            with P.Session("192.168.1.1") as session:
                self.assertEqual(session.request("?L", r"LM[0-9]{4}"), "LM0110")
        sock.sendall.assert_called_once_with(b"?L\r\n")
        sock.close.assert_called_once()

    def test_session_timeout_not_success(self):
        sock = mock.Mock()
        sock.recv.side_effect = socket.timeout
        with mock.patch.object(P.socket, "create_connection", return_value=sock):
            with P.Session("192.168.1.1") as session:
                self.assertIsNone(session.request("?L", r"LM[0-9]{4}"))

    def test_session_bounded_line_buffer(self):
        sock = mock.Mock()
        sock.recv.return_value = b"x" * 1024
        with mock.patch.object(P.socket, "create_connection", return_value=sock):
            with P.Session("192.168.1.1") as session:
                with self.assertRaises(P.ReceiverError):
                    session.request("?L", r"LM[0-9]{4}")
