"""No real network or audio effects in ordinary tests."""
import importlib.util
import pathlib
import socket
import tempfile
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

    def request(self, command, pattern, **kwargs):
        import re
        self.receiver.commands.append(command)
        if command in ("PO", "PF"):
            if not self.receiver.ignore_write:
                self.receiver.overrides["?P"] = "PWR0" if command == "PO" else "PWR1"
            if self.receiver.lose_ack:
                raise OSError("ack lost")
            return self.receiver.overrides.get("?P", "PWR0")
        if command in ("MO", "MF") or (len(command) == 5 and command.endswith("VL")):
            if not self.receiver.ignore_write:
                if command in ("MO", "MF"):
                    self.receiver.overrides["?M"] = "MUT0" if command == "MO" else "MUT1"
                else:
                    self.receiver.overrides["?V"] = "VOL" + command[:3]
            if self.receiver.lose_ack:
                raise OSError("ack lost")
            return self.receiver.overrides.get("?M", "MUT1") if command in ("MO", "MF") else "VOL" + command[:3]
        if command in ("04FN", "05FN", "06FN"):
            if not self.receiver.ignore_write:
                self.receiver.overrides["?F"] = "FN" + command[:2]
                self.receiver.mode = "0110" if command == "05FN" else "0212"
            if self.receiver.lose_ack:
                raise OSError("ack lost")
            return "FN" + command[:2]
        if command in ("0001SR", "0008SR", "0212SR"):
            if not self.receiver.ignore_write:
                self.receiver.mode = {"0001SR": "0110", "0008SR": "0701", "0212SR": "0212"}[command]
            if self.receiver.lose_ack:
                raise OSError("ack lost")
            return "SR" + command[:4]
        replies = {"?P": "PWR0", "?V": "VOL082", "?M": "MUT1", "?F": "FN04",
                   "?L": "LM" + self.receiver.mode, "?MC": "MC1",
                   "?L__CLV": "CLVL__48", "?R__CLV": "CLVR__48",
                   "?C__CLV": "CLVC__45", "?SL_CLV": "CLVSL_57",
                   "?SR_CLV": "CLVSR_53", "?RGB04": "RGB040DVD",
                   "?RGB05": "RGB051Fernseher", "?RGB06": "RGB060SAT/CBL"}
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
                                 session_factory=lambda _: FakeSession(self),
                                 power_session_factory=lambda _: FakeSession(self))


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


class OutputControlTests(unittest.TestCase):
    @staticmethod
    def request(action, target, volume=82, muted=False):
        return {"action": action, "target": target, "expected_mode_code": "0110",
                "expected_input_code": "04", "expected_volume_code": volume,
                "expected_muted": muted}

    def test_db_conversion(self):
        fake = FakeReceiver()
        c = fake.controller()
        for code, db in ((0, None), (1, -80.0), (82, -39.5), (161, 0), (185, 12)):
            fake.overrides["?V"] = f"VOL{code:03d}"
            self.assertEqual(c.observe()["volume_db"], db)

    def test_volume_absolute_step_and_readback(self):
        fake = FakeReceiver()
        c = fake.controller()
        r = c.set_output(self.request("volume", 80))
        self.assertEqual(r["receiver"]["volume_db"], -40.5)
        self.assertEqual(fake.commands.count("080VL"), 1)
        self.assertEqual(r["receiver"]["mode_code"], "0110")
        self.assertEqual(r["receiver"]["input_code"], "04")
        self.assertFalse(r["receiver"]["muted"])

    def test_mute_lost_ack_and_explicit_restore(self):
        fake = FakeReceiver()
        fake.lose_ack = True
        c = fake.controller()
        r = c.set_output(self.request("mute", True))
        self.assertTrue(r["receiver"]["muted"])
        self.assertEqual(fake.commands.count("MO"), 1)
        r = c.set_output(self.request("mute", False, muted=True))
        self.assertFalse(r["receiver"]["muted"])
        self.assertEqual(fake.commands.count("MF"), 1)

    def test_noop_does_not_write(self):
        fake = FakeReceiver()
        r = fake.controller().set_output(self.request("volume", 82))
        self.assertFalse(r["changed"])
        self.assertTrue(all(c.startswith("?") for c in fake.commands))

    def test_invalid_steps_and_muted_increases_are_rejected_before_connection(self):
        fake = FakeReceiver()
        c = fake.controller()
        requests = [self.request("volume", 85), self.request("volume", True),
                    self.request("volume", 162, volume=160),
                    self.request("volume", 84, muted=True),
                    self.request("mute", False, volume=162, muted=True),
                    self.request("mute", 1), self.request("raw", "PO"),
                    dict(self.request("volume", 80), expected_muted=0)]
        for request in requests:
            with self.subTest(request=request), self.assertRaises(P.ReceiverError):
                c.set_output(request)
        self.assertEqual(fake.commands, [])

    def test_high_existing_volume_can_be_reduced(self):
        fake = FakeReceiver()
        fake.overrides["?V"] = "VOL170"
        r = fake.controller().set_output(self.request("volume", 168, volume=170))
        self.assertEqual(r["receiver"]["volume_code"], 168)

    def test_stale_mute_blocks_write(self):
        fake = FakeReceiver()
        fake.overrides["?M"] = "MUT0"
        with self.assertRaises(P.ReceiverError):
            fake.controller().set_output(self.request("volume", 80))
        self.assertTrue(all(c.startswith("?") for c in fake.commands))

    def test_unrelated_state_change_during_write_blocks_success(self):
        fake = FakeReceiver()
        c = fake.controller()
        original = FakeSession.request

        def request(session, command, pattern):
            result = original(session, command, pattern)
            if command == "080VL":
                fake.overrides["?F"] = "FN05"
            return result

        with mock.patch.object(FakeSession, "request", request):
            with self.assertRaises(P.ReceiverError):
                c.set_output(self.request("volume", 80))
        self.assertEqual(fake.commands.count("080VL"), 1)

    def test_failed_output_readback_does_not_repeat(self):
        fake = FakeReceiver()
        fake.ignore_write = True
        with self.assertRaises(P.ReceiverError):
            fake.controller().set_output(self.request("volume", 80))
        self.assertEqual(fake.commands.count("080VL"), 1)


class InputControlTests(unittest.TestCase):
    def test_names_are_receiver_observed_and_bounded(self):
        fake = FakeReceiver()
        fake.overrides["?RGB06"] = "RGB050WRONG"
        report = fake.controller().observe()
        self.assertEqual(report["input_name"], "DVD")
        self.assertEqual(report["input_options"], [
            {"code": "04", "name": "DVD"}, {"code": "05", "name": "Fernseher"}])
        self.assertTrue(all(c.startswith("?") for c in fake.commands))

    def test_switch_preserves_mute_and_volume_but_allows_input_mode(self):
        fake = FakeReceiver()
        fake.mode = "0212"
        fake.overrides["?M"] = "MUT0"
        c = fake.controller()
        payload = OutputControlTests.request("input", "05", muted=True)
        payload["expected_mode_code"] = "0212"
        r = c.set_output(payload)
        self.assertTrue(r["changed"])
        self.assertEqual(r["receiver"]["input_code"], "05")
        self.assertEqual(r["receiver"]["mode_code"], "0110")
        self.assertEqual(r["receiver"]["volume_code"], 82)
        self.assertTrue(r["receiver"]["muted"])
        self.assertEqual(fake.commands.count("05FN"), 1)
        self.assertNotIn("MF", fake.commands)

    def test_input_rejects_unmuted_high_or_network_target_before_connection(self):
        fake = FakeReceiver()
        c = fake.controller()
        for p in (OutputControlTests.request("input", "05"),
                  OutputControlTests.request("input", "05", volume=102, muted=True),
                  OutputControlTests.request("input", "38", muted=True),
                  OutputControlTests.request("input", 5, muted=True)):
            with self.assertRaises(P.ReceiverError):
                c.set_output(p)
        self.assertEqual(fake.commands, [])

    def test_target_must_be_observed_on_device(self):
        fake = FakeReceiver()
        fake.overrides.update({"?M": "MUT0", "?RGB05": None})
        with self.assertRaises(P.ReceiverError):
            fake.controller().set_output(OutputControlTests.request("input", "05", muted=True))
        self.assertTrue(all(c.startswith("?") for c in fake.commands))

    def test_state_drift_during_target_query_prevents_write(self):
        fake = FakeReceiver()
        fake.overrides["?M"] = "MUT0"
        original = FakeSession.request
        def request(session, command, pattern):
            result = original(session, command, pattern)
            if command == "?RGB05":
                fake.overrides["?M"] = "MUT1"
            return result
        with mock.patch.object(FakeSession, "request", request), self.assertRaises(P.ReceiverError):
            fake.controller().set_output(OutputControlTests.request("input", "05", muted=True))
        self.assertTrue(all(c.startswith("?") for c in fake.commands))

    def test_unexpected_mute_change_fails_without_automatic_write(self):
        fake = FakeReceiver()
        fake.overrides["?M"] = "MUT0"
        original = FakeSession.request
        def request(session, command, pattern):
            result = original(session, command, pattern)
            if command == "05FN":
                fake.overrides["?M"] = "MUT1"
            return result
        with mock.patch.object(FakeSession, "request", request), self.assertRaises(P.ReceiverError):
            fake.controller().set_output(OutputControlTests.request("input", "05", muted=True))
        self.assertEqual(fake.commands.count("05FN"), 1)
        self.assertNotIn("MO", fake.commands)
        self.assertNotIn("MF", fake.commands)

    def test_eco_mode_command_verified(self):
        fake = FakeReceiver()
        c = fake.controller()
        r = c.set_mode(payload("ECO MODE 1"))
        self.assertEqual(r["receiver"]["mode_code"], "0212")
        self.assertEqual(fake.commands.count("0212SR"), 1)


class PowerControlTests(unittest.TestCase):
    def test_explicit_power_on_same_session_and_readback(self):
        fake = FakeReceiver()
        fake.overrides["?P"] = "PWR1"
        fake.lose_ack = True
        c = fake.controller()
        with mock.patch.object(P.time, "sleep"):
            r = c.set_power({"action": "power", "target": True, "expected_power": False})
        self.assertTrue(r["changed"])
        self.assertTrue(r["receiver"]["power"])
        self.assertEqual(fake.commands, ["?P", "PO", "?P"])

    def test_slow_standby_pre_read_still_allows_one_wake(self):
        fake = FakeReceiver()
        fake.overrides["?P"] = "PWR1"
        c = fake.controller()
        original = FakeSession.request

        def delayed(session, command, pattern, **kwargs):
            if command == "?P" and not fake.commands:
                if kwargs.get("timeout", P.QUERY_TIMEOUT) < 1.5:
                    fake.commands.append(command)
                    return None
            return original(session, command, pattern, **kwargs)

        with mock.patch.object(FakeSession, "request", delayed), mock.patch.object(P.time, "sleep"):
            r = c.set_power({"action": "power", "target": True, "expected_power": False})
        self.assertTrue(r["changed"])
        self.assertTrue(r["receiver"]["power"])
        self.assertEqual(fake.commands, ["?P", "PO", "?P"])

    def test_unanswered_standby_pre_read_never_sends_power(self):
        fake = FakeReceiver()
        fake.overrides["?P"] = None
        with self.assertRaises(P.ReceiverError):
            fake.controller().set_power({"action": "power", "target": True,
                                         "expected_power": False})
        self.assertEqual(fake.commands, ["?P"])

    def test_power_off_and_noop(self):
        fake = FakeReceiver()
        c = fake.controller()
        with mock.patch.object(P.time, "sleep"):
            r = c.set_power({"action": "power", "target": False, "expected_power": True})
        self.assertFalse(r["receiver"]["power"])
        self.assertEqual(fake.commands, ["?P", "PF", "?P"])
        r = c.set_power({"action": "power", "target": False, "expected_power": False})
        self.assertFalse(r["changed"])
        self.assertEqual(fake.commands.count("PF"), 1)

    def test_stale_and_invalid_preimage_no_power_write(self):
        fake = FakeReceiver()
        c = fake.controller()
        for p in ({"action": "power", "target": True, "expected_power": False},
                  {"action": "power", "target": 1, "expected_power": True},
                  {"action": "power", "target": False, "expected_power": True, "raw": "PO"}):
            with self.assertRaises(P.ReceiverError):
                c.set_power(p)
        self.assertEqual(fake.commands, ["?P"])

    def test_unconfirmed_power_never_replays(self):
        fake = FakeReceiver()
        fake.ignore_write = True
        c = fake.controller()
        with mock.patch.object(P.time, "sleep"), self.assertRaises(P.ReceiverError):
            c.set_power({"action": "power", "target": False, "expected_power": True})
        self.assertEqual(fake.commands.count("PF"), 1)

    def test_standby_report_has_power_actions_only(self):
        fake = FakeReceiver()
        fake.overrides["?P"] = "PWR1"
        r = fake.controller().observe()
        self.assertEqual(r["power_actions"], ["on", "off"])
        self.assertEqual(r["output_actions"], [])
        self.assertEqual(r["state"], "standby")

    def test_boot_claim_persists_across_restart_and_new_boot(self):
        with tempfile.TemporaryDirectory() as root:
            directory = pathlib.Path(root)
            a = "00000000-0000-0000-0000-000000000001"
            b = "00000000-0000-0000-0000-000000000002"
            self.assertTrue(P.claim_boot_wake(directory, a))
            self.assertFalse(P.claim_boot_wake(directory, a))
            self.assertTrue(P.claim_boot_wake(directory, b))
            self.assertEqual((directory / "pioneer-wake-boot-id").read_text().strip(), b)

    def test_boot_wakes_once_and_no_replay_after_failure(self):
        with tempfile.TemporaryDirectory() as root:
            directory = pathlib.Path(root)
            boot = "00000000-0000-0000-0000-000000000001"
            fake = FakeReceiver()
            fake.overrides["?P"] = "PWR1"
            c = fake.controller()
            action = mock.Mock(side_effect=P.ReceiverError("uncertain"))
            with self.assertRaises(P.ReceiverError):
                P.wake_once_at_boot(c, action, directory, boot)
            self.assertEqual(P.wake_once_at_boot(c, action, directory, boot)["status"],
                             "already_claimed")
            action.assert_called_once_with({"action": "power", "target": True, "expected_power": False})

    def test_boot_already_on_and_unavailable(self):
        with tempfile.TemporaryDirectory() as root:
            directory = pathlib.Path(root)
            a = "00000000-0000-0000-0000-000000000001"
            b = "00000000-0000-0000-0000-000000000002"
            fake = FakeReceiver()
            c = fake.controller()
            action = mock.Mock()
            self.assertEqual(P.wake_once_at_boot(c, action, directory, a)["status"], "already_on")
            fake.overrides["?P"] = None
            clock = iter((0, 0, 46))
            self.assertEqual(P.wake_once_at_boot(c, action, directory, b,
                monotonic=lambda: next(clock), sleep=lambda _: None)["status"], "unavailable")
            action.assert_not_called()


class PioneerTests(unittest.TestCase):
    def test_eco_mode_is_observed_and_writable(self):
        fake = FakeReceiver()
        fake.mode = "0212"
        result = fake.controller().observe()
        self.assertEqual(result["mode"], "ECO MODE 1")
        self.assertIn("ECO MODE 1", result["mode_actions"])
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
