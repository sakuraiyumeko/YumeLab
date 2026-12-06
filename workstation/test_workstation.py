import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from workstation.cli_bridge import WebCLIBridge
from workstation.commander import WorkstationCommander
from workstation.hub import WorkstationHub
from workstation.server import create_app
from workstation.sim_pico import SimulatedPicoNode, SimulatedTransport

from host import YumeCore


class TestWorkstationEndToEnd(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self._tmp.name)
        self.hub = WorkstationHub(simulate=True, poll_interval=10.0, state_dir=self.state_dir)
        self.hub.connect()

    def tearDown(self):
        self.hub.stop()
        self._tmp.cleanup()

    def test_hub_connect_snapshot_and_state_files(self):
        snap = self.hub.get_snapshot()
        self.assertTrue(snap["connection"]["connected"])
        self.assertEqual(snap["connection"]["mode"], "simulated")
        self.assertIn("sensor.temperature", snap["devices"])
        self.assertIn("sensor.light", snap["devices"])
        self.assertIn("actuator.desk_lamp", snap["devices"])
        self.assertIn("thermal", snap["apps"])
        self.assertIn("ambient_light", snap["apps"])

        snapshot_file = self.state_dir / "snapshot.json"
        self.assertTrue(snapshot_file.exists())
        disk_data = json.loads(snapshot_file.read_text(encoding="utf-8"))
        self.assertEqual(disk_data["connection"]["mode"], "simulated")

    def test_simulated_env_triggers_thermal_and_light_apps(self):
        # Dark + hot environment -> lamp turns on and LED turns on
        snap = self.hub.set_simulation_env(temp_c=48.0, light_pct=20.0)
        self.assertEqual(snap["telemetry"]["led_state"], "ON")
        self.assertEqual(snap["telemetry"]["desk_lamp_duty"], 60.0)

        # Bright + cool environment -> lamp off and LED off
        snap = self.hub.set_simulation_env(temp_c=25.0, light_pct=85.0)
        self.assertEqual(snap["telemetry"]["led_state"], "OFF")
        self.assertEqual(snap["telemetry"]["desk_lamp_duty"], 0.0)

    def test_commander_natural_language_and_modes(self):
        cmd = WorkstationCommander(self.hub)

        # Switch to focus mode
        res = cmd.interpret_and_execute("切换到专注模式")
        self.assertTrue(res["ok"])
        self.assertEqual(res["snapshot"]["workstation"]["active_mode"], "focus")

        # Set lamp duty manually
        res = cmd.interpret_and_execute("把台灯调到 85%")
        self.assertTrue(res["ok"])
        self.assertEqual(res["snapshot"]["telemetry"]["desk_lamp_duty"], 85.0)

        # Adjust thermal threshold
        res = cmd.interpret_and_execute("把温控阈值设为 39.5 度")
        self.assertTrue(res["ok"])
        self.assertEqual(res["snapshot"]["apps"]["thermal"]["values"]["threshold"], 39.5)

        # Query status
        res = cmd.interpret_and_execute("汇报当前状态")
        self.assertIn("温度", res["reply"])
        self.assertIn("85", res["reply"])

    def test_fastapi_hud_and_rest_api(self):
        app = create_app(hub=self.hub)
        with TestClient(app) as client:
            r = client.get("/")
            self.assertEqual(r.status_code, 200)
            self.assertIn("YUMELAB", r.text)

            r = client.get("/api/state")
            self.assertEqual(r.status_code, 200)
            payload = r.json()
            self.assertIn("snapshot", payload)
            self.assertIn("modes", payload)

            r = client.post("/api/mode", json={"mode": "night_bench"})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["snapshot"]["workstation"]["active_mode"], "night_bench")

            r = client.post("/api/sim/env", json={"temp_c": 46.5, "light_pct": 15.0})
            self.assertEqual(r.status_code, 200)
            tel = r.json()["snapshot"]["telemetry"]
            self.assertEqual(tel["led_state"], "ON")
            self.assertEqual(tel["desk_lamp_duty"], 95.0)

            r = client.post("/api/command", json={"text": "把温控阈值设为 41 度"})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["snapshot"]["apps"]["thermal"]["values"]["threshold"], 41.0)

    def test_piano_player_and_sfx_in_workstation(self):
        app = create_app(hub=self.hub)
        with TestClient(app) as client:
            r = client.get("/api/piano/sheets")
            self.assertEqual(r.status_code, 200)
            sheets = r.json()["sheets"]
            self.assertGreaterEqual(len(sheets), 1)
            sheet_ids = [s["id"] for s in sheets]
            self.assertIn("Sakura", sheet_ids)

            r = client.post("/api/piano/play", json={"sheet": "Sakura"})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["player"]["state"], "PLAYING")
            self.assertEqual(r.json()["player"]["sheet"], "Sakura")

            r = client.post("/api/piano/pause")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["player"]["state"], "PAUSED")

            r = client.post("/api/piano/resume")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["player"]["state"], "PLAYING")

            r = client.post("/api/piano/stop")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["player"]["state"], "IDLE")

            # CLI bridge piano commands
            r = client.post("/api/cli", json={"text": "piano ls"})
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.json()["ok"])
            self.assertIn("Sakura", r.json()["output"])

            # Natural language piano play & stop
            r = client.post("/api/command", json={"text": "演奏樱花"})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["snapshot"]["player"]["state"], "PLAYING")

            r = client.post("/api/command", json={"text": "停止演奏"})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["snapshot"]["player"]["state"], "IDLE")

            # SFX property write via REST API
            r = client.post(
                "/api/devices/actuator.buzzer.passive/properties/sfx",
                json={"value": "click"},
            )
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["value"], "click")

            # Verify HUD static HTML & JS expose sheet player and non-numeric SFX input
            html = client.get("/").text
            self.assertIn("sheetSelect", html)
            js = client.get("/static/app.js").text
            self.assertIn("SFX_PRESETS_OPTIONS", js)

    def test_first_note_duration_not_truncated(self):
        import time
        from buzzer_piano import BuzzerPlayer

        notes_log = []

        class DummyDevices:
            def write(self, dev, prop, val):
                # Simulate 80ms RTT for first command (e.g. hub overhead / serial latency)
                if not notes_log:
                    time.sleep(0.08)
                else:
                    time.sleep(0.005)
                notes_log.append((time.monotonic(), val))
                return val

        class DummyCore:
            def __init__(self):
                self.devices = DummyDevices()

        sheet_file = self.state_dir / "first_note_test.toml"
        # 120 BPM quarter note = 0.5s duration, gate=0.9 -> sound ~0.45s
        sheet_file.write_text(
            'title = "First Note"\nbpm = 120\ngate = 0.9\nmelody = ["C5:4"]\n',
            encoding="utf-8",
        )
        player = BuzzerPlayer(DummyCore())
        player.play(sheet_file)
        if player.thread:
            player.thread.join(timeout=2.0)

        # Expected 2 writes: note on (freq=523) and note off (freq=0)
        self.assertEqual(len(notes_log), 2)
        on_time, on_val = notes_log[0]
        off_time, off_val = notes_log[1]
        self.assertEqual(on_val, 524)
        self.assertEqual(off_val, 0)
        sounding_duration = off_time - on_time
        # Duration should be close to 0.45s, definitely NOT truncated by the 80ms startup delay
        self.assertGreaterEqual(sounding_duration, 0.40)

    def test_buzzer_player_absolute_bpm_timing(self):
        import time
        from buzzer_piano import BuzzerPlayer

        class DummyDevices:
            def __init__(self):
                self.calls = []

            def write(self, dev, prop, val):
                # Simulate 15ms serial RTT per command
                time.sleep(0.015)
                self.calls.append((time.monotonic(), val))
                return val

        class DummyCore:
            def __init__(self):
                self.devices = DummyDevices()

        sheet_file = self.state_dir / "bpm_test.toml"
        sheet_file.write_text(
            'title = "BPM Test"\nbpm = 240\ngate = 0.8\nmelody = ["C5:4", "D5:4", "E5:4", "F5:4"]\n',
            encoding="utf-8",
        )
        # 4 quarter notes at 240 BPM = 1.000s total expected duration
        player = BuzzerPlayer(DummyCore())
        t0 = time.monotonic()
        player.play(sheet_file)
        if player.thread:
            player.thread.join(timeout=3.0)
        elapsed = time.monotonic() - t0
        self.assertAlmostEqual(elapsed, 1.0, delta=0.12)

    def test_serial_port_discovery_prefers_pico(self):
        class FakePort:
            def __init__(self, device, description, hwid="", vid=None, pid=None, manufacturer=""):
                self.device = device
                self.description = description
                self.hwid = hwid
                self.vid = vid
                self.pid = pid
                self.manufacturer = manufacturer

        pico = FakePort(
            "COM9",
            "USB Serial Device (COM9)",
            "USB VID:PID=2E8A:0005",
            0x2E8A,
            0x0005,
            "Raspberry Pi",
        )
        bluetooth = FakePort("COM3", "Bluetooth Link", "BTHENUM\\{0000}")

        with mock.patch("workstation.hub.list_ports") as patched:
            patched.comports.return_value = [bluetooth, pico]
            ports = self.hub.list_ports(force=True)

        self.assertEqual(ports[0]["device"], "COM9")
        self.assertTrue(ports[0]["is_pico"])
        self.assertEqual(ports[0]["vid"], "2E8A")
        self.assertFalse(ports[1]["is_pico"])

    def test_disconnect_keeps_last_snapshot_and_reconnect(self):
        before = self.hub.get_snapshot()
        self.assertIn("sensor.temperature", before["devices"])

        snap = self.hub.disconnect()
        self.assertFalse(snap["connection"]["connected"])
        self.assertEqual(snap["connection"]["state"], "disconnected")
        # Hot-plug off: the HUD must keep the last devices/apps for display
        self.assertIn("sensor.temperature", snap["devices"])
        self.assertEqual(snap["apps"]["thermal"]["values"]["threshold"], 45.0)

        snap = self.hub.connect(simulate=True)
        self.assertTrue(snap["connection"]["connected"])
        self.assertEqual(snap["connection"]["mode"], "simulated")
        self.assertEqual(snap["connection"]["state"], "connected")

    def test_auto_reconnect_after_unplug(self):
        hub = WorkstationHub(
            port="COM_TEST",
            simulate=False,
            poll_interval=10.0,
            state_dir=self.state_dir,
        )
        attempts = {"count": 0}

        def fake_create_core():
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise ConnectionError("device unplugged")
            node = SimulatedPicoNode()
            core = YumeCore(transport=SimulatedTransport(node), timeout=2.0)
            return core, core.info(), "COM_TEST"

        hub._create_core_locked = fake_create_core

        try:
            with mock.patch("workstation.hub.list_ports") as patched:
                patched.comports.return_value = []

                with self.assertRaises(ConnectionError):
                    hub.connect(simulate=False, port="COM_TEST")

                snap = hub.get_snapshot()
                self.assertFalse(snap["connection"]["connected"])
                self.assertEqual(snap["connection"]["state"], "reconnecting")
                self.assertTrue(snap["connection"]["auto_reconnect"])
                self.assertIn("device unplugged", snap["connection"]["last_error"])

                hub._next_retry_at = 0.0
                hub._maybe_reconnect()

            snap = hub.get_snapshot()
            self.assertTrue(snap["connection"]["connected"])
            self.assertEqual(snap["connection"]["mode"], "serial")
            self.assertEqual(snap["connection"]["port"], "COM_TEST")
            self.assertEqual(snap["connection"]["reconnect_attempts"], 0)
            self.assertIn("sensor.temperature", snap["devices"])
            self.assertEqual(attempts["count"], 2)
        finally:
            hub.stop()

    def test_poll_failure_escalates_to_reconnecting(self):
        hub = WorkstationHub(
            port="COM_TEST",
            simulate=False,
            poll_interval=10.0,
            state_dir=self.state_dir,
        )
        node = SimulatedPicoNode()
        core = YumeCore(transport=SimulatedTransport(node), timeout=2.0)
        hub._create_core_locked = lambda: (core, core.info(), "COM_TEST")

        try:
            with mock.patch("workstation.hub.list_ports") as patched:
                patched.comports.return_value = []

                snap = hub.connect(simulate=False, port="COM_TEST")
                self.assertTrue(snap["connection"]["connected"])
                self.assertIn("sensor.temperature", snap["devices"])

                # Simulate the cable being pulled: every further request fails
                hub.core.transport.close()

                with self.assertRaises(Exception):
                    hub.poll_once()
                snap = hub.get_snapshot()
                self.assertTrue(snap["connection"]["connected"])  # a single hiccup is tolerated
                self.assertTrue(snap["connection"]["last_error"])

                with self.assertRaises(Exception):
                    hub.poll_once()
                snap = hub.get_snapshot()
                self.assertFalse(snap["connection"]["connected"])
                self.assertEqual(snap["connection"]["state"], "reconnecting")
                self.assertIn("sensor.temperature", snap["devices"])  # last snapshot kept
                self.assertTrue(snap["connection"]["auto_reconnect"])
        finally:
            hub.stop()

    def test_connection_rest_api(self):
        app = create_app(hub=self.hub)
        with TestClient(app) as client:
            r = client.get("/api/connection")
            self.assertEqual(r.status_code, 200)
            payload = r.json()
            self.assertIn("connection", payload)
            self.assertIsInstance(payload["ports"], list)

            r = client.get("/api/state")
            self.assertEqual(r.status_code, 200)
            self.assertIn("ports", r.json())

            r = client.get("/api/ports")
            self.assertEqual(r.status_code, 200)
            self.assertIsInstance(r.json()["ports"], list)

            r = client.post("/api/connection/disconnect")
            self.assertEqual(r.status_code, 200)
            snap = r.json()["snapshot"]
            self.assertFalse(snap["connection"]["connected"])
            self.assertIn("sensor.temperature", snap["devices"])

            r = client.post("/api/connection/connect", json={"simulate": True})
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.json()["snapshot"]["connection"]["connected"])

            r = client.post("/api/connection/auto", json={"enabled": False})
            self.assertEqual(r.status_code, 200)
            self.assertFalse(r.json()["snapshot"]["connection"]["auto_reconnect"])

            r = client.post("/api/connection/auto", json={"enabled": True})
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.json()["snapshot"]["connection"]["auto_reconnect"])

    def test_start_survives_missing_hardware(self):
        hub = WorkstationHub(
            port="COM_DOES_NOT_EXIST",
            simulate=False,
            poll_interval=0.2,
            state_dir=self.state_dir,
        )
        try:
            # Keep the port scan empty so the background probe can never fall back
            # to a real Pico that happens to be plugged into this machine.
            with mock.patch("workstation.hub.list_ports") as patched:
                patched.comports.return_value = []

                # must not raise: the server has to boot before the Pico is plugged
                hub.start()
                snap = hub.get_snapshot()
                self.assertFalse(snap["connection"]["connected"])
                self.assertIn(snap["connection"]["state"], ("disconnected", "reconnecting"))
                self.assertTrue(snap["connection"]["auto_reconnect"])
        finally:
            hub.stop()

    def test_cli_put_get_fixed_dirs_without_commander(self):
        import base64 as b64
        import threading
        from contextlib import contextmanager

        class FakeCore:
            """Minimal FS protocol stub so the test never touches the host filesystem."""

            def __init__(self):
                self.files = {}
                self.calls = []

            def send_request(self, command, *args):
                self.calls.append((command, args))
                if command == "FS_WRITE_BEGIN":
                    path = b64.b64decode(args[0]).decode()
                    self.files[path] = {"data": bytearray(), "size": int(args[1])}
                    return "READY"
                if command == "FS_WRITE_CHUNK":
                    path = b64.b64decode(args[0]).decode()
                    self.files[path]["data"].extend(b64.b64decode(args[2]))
                    return str(len(self.files[path]["data"]))
                if command == "FS_WRITE_END":
                    path = b64.b64decode(args[0]).decode()
                    assert len(self.files[path]["data"]) == self.files[path]["size"]
                    return "WRITTEN"
                if command == "FS_WRITE_ABORT":
                    return "ABORTED"
                if command == "FS_STAT":
                    path = b64.b64decode(args[0]).decode()
                    data = self.files[path]["data"]
                    return json.dumps({
                        "name": path.rsplit("/", 1)[-1],
                        "type": "file",
                        "size": len(data),
                    })
                if command == "FS_READ":
                    path = b64.b64decode(args[0]).decode()
                    offset = int(args[1])
                    size = int(args[2])
                    return b64.b64encode(bytes(self.files[path]["data"][offset:offset + size])).decode()
                raise AssertionError(f"unexpected command: {command}")

        class FakeHub:
            def __init__(self):
                self.core = FakeCore()
                self._io_lock = threading.RLock()
                self.session_count = 0

            @contextmanager
            def interactive_session(self, grace=None):
                self.session_count += 1
                yield

        hub = FakeHub()
        bridge = WebCLIBridge(hub)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bridge.put_dir = tmp_path / "pico"
            bridge.get_dir = tmp_path / "downloads"
            bridge.put_dir.mkdir()

            payload = "hello yumelab\n" * 20  # larger than one read chunk to exercise chunking
            (bridge.put_dir / "hello.txt").write_bytes(payload.encode("utf-8"))

            res = bridge.execute_line("put hello.txt")
            self.assertTrue(res["ok"], res["output"])
            self.assertIn("Uploaded: /hello.txt", res["output"])
            self.assertEqual(bytes(hub.core.files["/hello.txt"]["data"]).decode(), payload)

            write_sizes = [
                len(b64.b64decode(args[2])) for name, args in hub.core.calls if name == "FS_WRITE_CHUNK"
            ]
            self.assertIn(156, write_sizes)

            # Long remote paths shrink the write chunk so the frame still fits 256 bytes
            long_encoded = bridge.encode("/" + "a" * 60)
            size = bridge._write_chunk_size(long_encoded, 0)
            self.assertLess(size, 156)
            worst_line = "0000 FS_WRITE_CHUNK {} 0 {}".format(
                long_encoded, "A" * (((size + 2) // 3) * 4)
            )
            self.assertLessEqual(len(worst_line), 256)

            res = bridge.execute_line("get /hello.txt")
            self.assertTrue(res["ok"], res["output"])
            self.assertEqual((bridge.get_dir / "hello.txt").read_bytes().decode("utf-8"), payload)

            # Reads use the full 256-byte firmware chunk instead of 96
            read_sizes = [int(args[2]) for name, args in hub.core.calls if name == "FS_READ"]
            self.assertIn(256, read_sizes)
            # Every CLI line runs as an interactive session (polling suspended)
            self.assertGreaterEqual(hub.session_count, 1)

            # Path confinement: neither direction may escape its fixed folder
            (tmp_path / "secret.txt").write_text("secret", encoding="utf-8")
            res = bridge.execute_line("put ../secret.txt")
            self.assertFalse(res["ok"])
            self.assertIn("路径必须位于", res["output"])

            res = bridge.execute_line("get /hello.txt ../escape.txt")
            self.assertFalse(res["ok"])
            self.assertIn("路径必须位于", res["output"])
            self.assertFalse((tmp_path / "escape.txt").exists())

            res = bridge.execute_line("put nope.txt")
            self.assertFalse(res["ok"])
            self.assertIn("本地文件不存在", res["output"])

        # Natural language must no longer be dispatched from the terminal
        res = bridge.execute_line("把台灯调到 80%")
        self.assertFalse(res["ok"])
        self.assertIn("Unknown command", res["output"])

    def test_interactive_session_pauses_polling(self):
        import time

        hub = WorkstationHub(simulate=True, poll_interval=0.2, state_dir=self.state_dir)
        hub.connect()

        calls = []

        def counting_poll():
            # Fast stand-in so the test measures scheduling, not simulated serial latency
            calls.append(time.monotonic())
            return hub.get_snapshot()

        hub.poll_once = counting_poll
        hub.start()
        try:
            time.sleep(1.0)
            self.assertGreaterEqual(len(calls), 3)

            with hub.interactive_session(grace=0.0):
                time.sleep(0.25)  # allow an already in-flight poll to finish
                before = len(calls)
                time.sleep(0.6)
                self.assertEqual(len(calls), before)

            time.sleep(0.5)
            self.assertGreater(len(calls), before)
        finally:
            hub.stop()

    def test_active_buzzer_morse_and_commander(self):
        cmd = WorkstationCommander(self.hub)
        # Test direct device write
        res = self.hub.write_device("actuator.buzzer.active", "morse", "SOS", sync_poll=False)
        self.assertEqual(res["value"], "SOS")
        self.assertEqual(self.hub.core.devices.read("actuator.buzzer.active", "morse"), "SOS")

        # Test Commander natural language
        nl_res = cmd.interpret_and_execute("发报 SOS")
        self.assertTrue(nl_res["ok"])
        self.assertIn("SOS", nl_res["reply"])

        nl_res2 = cmd.interpret_and_execute("用摩斯码发报 HELLO")
        self.assertTrue(nl_res2["ok"])
        self.assertIn("HELLO", nl_res2["reply"])


if __name__ == "__main__":
    unittest.main()
