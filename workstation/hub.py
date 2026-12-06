"""
YumeLab Workstation Hub (PC Central Coordinator).

Connects to either a physical Pico via YumeCore `SerialTransport` or the
pure-software `SimulatedPicoNode`, continuously polls device/app states into
`StateStore` (`state/snapshot.json`), manages workstation scene modes, and
dispatches commands safely across threads.

Hot-plug support:
- The serial node may be unplugged and re-plugged at any time. I/O failures on
  the polling or command path mark the node offline (keeping the last snapshot
  so the HUD does not jump) and a background reconnect loop keeps probing for
  the node until it returns, so the web server never needs a restart.
- `connect()` / `disconnect()` switch between the simulated node and a
  physical port at runtime; the caller never has to restart the process.
"""

import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


PC_DIR = Path(__file__).resolve().parent.parent / "YumeCore" / "PC"
if str(PC_DIR) not in sys.path:
    sys.path.insert(0, str(PC_DIR))

from host import YumeCore  # noqa: E402
from buzzer_piano import BuzzerPlayer  # noqa: E402
from workstation.sim_pico import SimulatedPicoNode, SimulatedTransport  # noqa: E402
from workstation.state_store import StateStore  # noqa: E402

try:
    # Module-level name so tests can patch `workstation.hub.list_ports.comports`
    from serial.tools import list_ports
except Exception:  # pragma: no cover - pyserial is required for real nodes
    list_ports = None


SCENE_MODES: Dict[str, Dict[str, Any]] = {
    "standard": {
        "label": "标准实验模式",
        "description": "保持温度报警与环境光自动联动处于默认平衡态",
        "apps": {
            "thermal": {"enabled": True, "threshold": 45.0},
            "ambient_light": {"enabled": True, "dark_threshold": 35.0, "target_brightness": 60.0},
        },
        "devices": {"led": {"state": "OFF"}},
    },
    "focus": {
        "label": "专注工作模式",
        "description": "柔和补光常备（亮度 80%），提高暗光触发阈值并保持热警戒",
        "apps": {
            "thermal": {"enabled": True, "threshold": 42.0},
            "ambient_light": {"enabled": True, "dark_threshold": 55.0, "target_brightness": 80.0},
        },
    },
    "night_bench": {
        "label": "夜间电路台模式",
        "description": "适合夜间焊接与调试：高亮度工作台照明，温和指示灯",
        "apps": {
            "thermal": {"enabled": True, "threshold": 40.0},
            "ambient_light": {"enabled": True, "dark_threshold": 70.0, "target_brightness": 95.0},
        },
    },
    "alert_cool": {
        "label": "静音休眠模式",
        "description": "关闭自动补光与温控外设输出，仅保留后台传感器采样监控",
        "apps": {
            "thermal": {"enabled": False},
            "ambient_light": {"enabled": False},
        },
        "devices": {"led": {"state": "OFF"}, "actuator.desk_lamp": {"duty": 0}},
    },
}


# Connection lifecycle states exposed to the HUD
STATE_CONNECTED = "connected"
STATE_CONNECTING = "connecting"
STATE_DISCONNECTED = "disconnected"
STATE_RECONNECTING = "reconnecting"

PORT_SCAN_TTL = 1.5          # seconds to cache serial port enumeration
RECONNECT_BASE_DELAY = 0.5   # first retry delay after losing the node
RECONNECT_MAX_DELAY = 5.0    # retry delay ceiling
POLL_FAILURE_THRESHOLD = 2   # consecutive poll failures before declaring the node lost
INTERACTIVE_GRACE = 0.5      # keep polling paused briefly after an interactive command ends

PICO_VID = 0x2E8A            # Raspberry Pi vendor id
PICO_KEYWORDS = ("pico", "micropython", "rp2040", "raspberry pi")
LIKELY_KEYWORDS = ("usb serial", "usb 串行", "cdc")

_UNSET = object()


def _error_text(error: Any) -> str:
    if isinstance(error, BaseException):
        text = str(error).strip()
        return text or error.__class__.__name__
    return str(error).strip() or "UNKNOWN_ERROR"


def describe_serial_port(port_info: Any) -> Dict[str, Any]:
    """Normalizes a pyserial `ListPortInfo` into a HUD-friendly dict."""
    device = str(getattr(port_info, "device", "") or "")
    description = str(getattr(port_info, "description", "") or "")
    manufacturer = str(getattr(port_info, "manufacturer", "") or "")
    hwid = str(getattr(port_info, "hwid", "") or "")
    vid = getattr(port_info, "vid", None)
    pid = getattr(port_info, "pid", None)

    haystack = " ".join((description, manufacturer, hwid)).lower()
    is_pico = vid == PICO_VID or any(keyword in haystack for keyword in PICO_KEYWORDS)
    likely_pico = is_pico or any(keyword in haystack for keyword in LIKELY_KEYWORDS)

    return {
        "device": device,
        "description": description,
        "manufacturer": manufacturer,
        "hwid": hwid,
        "vid": "{:04X}".format(vid) if isinstance(vid, int) else None,
        "pid": "{:04X}".format(pid) if isinstance(pid, int) else None,
        "is_pico": is_pico,
        "likely_pico": likely_pico,
    }


def discover_serial_ports() -> List[Dict[str, Any]]:
    """Enumerates serial ports, sorted so Pico candidates come first."""
    if list_ports is None:
        return []
    try:
        entries = [describe_serial_port(info) for info in list_ports.comports()]
    except Exception:
        return []

    entries.sort(key=lambda entry: (not entry["is_pico"], not entry["likely_pico"], entry["device"]))
    return entries


class WorkstationHub:
    """
    Central PC coordinator for YumeLab.
    Thread-safe wrapper over `YumeCore` + background telemetry polling + `StateStore`.
    """

    def __init__(
        self,
        port: Optional[str] = None,
        simulate: bool = True,
        poll_interval: float = 1.0,
        state_dir: Optional[Path] = None,
        sim_node: Optional[SimulatedPicoNode] = None,
        auto_reconnect: bool = True,
        allow_serial: bool = True,
    ):
        self.port = port
        self.simulate = simulate
        self.poll_interval = max(0.2, float(poll_interval))
        self.state_store = StateStore(state_dir=state_dir)
        self._port_explicit = bool(port)
        self._port_was_live = False
        self.allow_serial = bool(allow_serial)

        self._io_lock = threading.RLock()
        self._ports_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._poll_thread: Optional[threading.Thread] = None

        self.sim_node: Optional[SimulatedPicoNode] = sim_node
        self.core: Optional[YumeCore] = None
        self._node_info: Optional[str] = None
        self.player: Optional[BuzzerPlayer] = None

        # Hot-plug state
        self.auto_reconnect = bool(auto_reconnect)
        self._mode = "simulated" if simulate else "serial"
        self._state = STATE_DISCONNECTED
        self._want_connection = False
        self._reconnect_attempts = 0
        self._retry_delay = RECONNECT_BASE_DELAY
        self._next_retry_at = 0.0
        self._consecutive_failures = 0

        # Interactive serial work (CLI commands, file transfers) suspends polling
        self._interactive_lock = threading.Lock()
        self._interactive_sessions = 0
        self._interactive_until = 0.0

        self._ports_cache: List[Dict[str, Any]] = []
        self._ports_scanned_at = 0.0

    # ------------------------------------------------------------------
    # Serial port discovery
    # ------------------------------------------------------------------

    def list_ports(self, force: bool = False) -> List[Dict[str, Any]]:
        """Returns available serial ports (cached for `PORT_SCAN_TTL` seconds)."""
        if not force:
            with self._ports_lock:
                if (time.monotonic() - self._ports_scanned_at) < PORT_SCAN_TTL:
                    return [dict(entry) for entry in self._ports_cache]

        entries = discover_serial_ports()
        with self._ports_lock:
            self._ports_cache = entries
            self._ports_scanned_at = time.monotonic()
        return [dict(entry) for entry in entries]

    def _autoselect_port(self, preferred: Optional[str] = None) -> Optional[str]:
        """Picks the most plausible Pico port, preferring `preferred` if still present."""
        ports = self.list_ports(force=True)
        devices = [entry["device"] for entry in ports]

        for candidate in (preferred, self.port):
            if candidate and candidate in devices:
                return candidate
        for entry in ports:
            if entry["is_pico"]:
                return entry["device"]
        for entry in ports:
            if entry["likely_pico"]:
                return entry["device"]
        if len(ports) == 1:
            return ports[0]["device"]
        return None

    # ------------------------------------------------------------------
    # Connection lifecycle (hot-plug)
    # ------------------------------------------------------------------

    def _connection_payload(self, last_error: Any = _UNSET) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "connected": self._state == STATE_CONNECTED,
            "state": self._state,
            "mode": self._mode,
            "port": self.port,
            "node_info": self._node_info,
            "auto_reconnect": self.auto_reconnect,
            "allow_serial": self.allow_serial,
            "reconnect_attempts": self._reconnect_attempts,
            "next_retry_in": (
                round(max(0.0, self._next_retry_at - time.monotonic()), 1)
                if self._state == STATE_RECONNECTING
                else 0.0
            ),
        }
        if last_error is not _UNSET:
            payload["last_error"] = last_error
        return payload

    def _close_core_locked(self) -> None:
        """Stops the buzzer player and closes the active transport (idempotent)."""
        player = self.player
        self.player = None
        if player is not None:
            try:
                player.stop()
            except Exception:
                pass
        if self.core is not None:
            try:
                self.core.close()
            except Exception:
                pass
            self.core = None

    def _mark_offline_locked(self, error: Any, quiet: bool = False, reset_backoff: bool = True) -> None:
        """Drops the node, keeps the last snapshot, and schedules a reconnect attempt."""
        message = _error_text(error)
        was_connected = self._state == STATE_CONNECTED

        self._close_core_locked()
        if self._want_connection and self.auto_reconnect and not self.simulate:
            self._state = STATE_RECONNECTING
        else:
            self._state = STATE_DISCONNECTED

        if reset_backoff:
            self._retry_delay = RECONNECT_BASE_DELAY
            self._next_retry_at = time.monotonic() + RECONNECT_BASE_DELAY

        self.state_store.update_snapshot(connection=self._connection_payload(last_error=message))

        if not quiet:
            if was_connected:
                self.state_store.record_event(
                    source="hub",
                    kind="error",
                    message=f"节点连接中断（已保留最后快照，等待热插拔恢复）: {message}",
                    detail={"port": self.port, "mode": self._mode},
                )
            else:
                self.state_store.record_event(
                    source="hub",
                    kind="connection",
                    message=f"连接节点失败: {message}",
                    detail={"port": self.port, "mode": self._mode},
                )

    def _create_core_locked(self) -> Tuple[YumeCore, str, str]:
        """Builds a new transport/core pair and performs the INFO handshake."""
        if self.simulate:
            if self.sim_node is None:
                self.sim_node = SimulatedPicoNode()
            core = YumeCore(transport=SimulatedTransport(self.sim_node), timeout=2.0)
            return core, core.info(), "SIM-PICO-01"

        if not self.port:
            raise ValueError("NO_PORT_AVAILABLE: 未检测到可用串口")

        core = YumeCore(port=self.port, timeout=2.0)
        try:
            node_info = core.info()
        except Exception:
            try:
                core.close()
            except Exception:
                pass
            raise
        return core, node_info, self.port

    def _establish_locked(self, quiet: bool = False, reset_backoff_on_failure: bool = True) -> Dict[str, Any]:
        """Connects the configured node and refreshes one telemetry snapshot."""
        self._state = STATE_CONNECTING
        self.state_store.update_snapshot(connection=self._connection_payload())
        self._close_core_locked()

        try:
            core, node_info, label = self._create_core_locked()
        except Exception as exc:
            self._mark_offline_locked(exc, quiet=quiet, reset_backoff=reset_backoff_on_failure)
            raise

        self.core = core
        self._node_info = node_info
        self._state = STATE_CONNECTED
        self._reconnect_attempts = 0
        self._retry_delay = RECONNECT_BASE_DELAY
        self._next_retry_at = 0.0
        self._consecutive_failures = 0
        if not self.simulate:
            self._port_was_live = True
        self.player = BuzzerPlayer(
            core=self.core,
            io_lock=self._io_lock,
            sheets_dir=PC_DIR / "sheets",
            on_state_change=self._on_player_state_change,
            log_fn=lambda _msg: None,
        )
        self.state_store.update_snapshot(
            connection=self._connection_payload(last_error=None),
            player=self.player.status(),
        )

        try:
            self._poll_once_unlocked()
        except Exception as exc:
            self._mark_offline_locked(exc, quiet=quiet, reset_backoff=reset_backoff_on_failure)
            raise

        if not quiet:
            self.state_store.record_event(
                source="hub",
                kind="connection",
                message=f"已连接到节点 ({label})",
                detail={"mode": self._mode, "info": node_info},
            )
        return self.get_snapshot()

    def connect(self, port: Optional[str] = None, simulate: Optional[bool] = None) -> Dict[str, Any]:
        """
        Connects (or reconnects) to a node without restarting the server.

        - `simulate=True`: use the in-process simulated Pico.
        - `simulate=False`: open a serial port (`port` or auto-detected).
        - Already connected to the requested target: returns the snapshot as-is.
        """
        with self._io_lock:
            target_sim = self.simulate if simulate is None else bool(simulate)

            if not target_sim and not self.allow_serial:
                raise ValueError("SIMULATE_ONLY: 启动参数已锁定纯仿真模式，无法连接真实串口")

            if self.core is not None and self._state == STATE_CONNECTED:
                same_mode = target_sim == self.simulate
                same_port = target_sim or not port or port == self.port
                if same_mode and same_port:
                    return self.get_snapshot()

            self.simulate = target_sim
            self._want_connection = True

            if target_sim:
                self.port = None
                self._port_explicit = False
                self._mode = "simulated"
            else:
                self._mode = "serial"
                if port:
                    if port != self.port:
                        # A newly pinned port must prove itself before we allow switching away
                        self._port_was_live = False
                    self.port = port
                    self._port_explicit = True
                elif not (self.port and self._port_explicit):
                    # Auto-detected ports may be re-selected when the USB CDC re-enumerates
                    self.port = self._autoselect_port(preferred=self.port)

                if not self.port:
                    exc = ValueError(
                        "NO_PORT_AVAILABLE: 未检测到可用串口，请插入 Pico 或手动指定端口"
                    )
                    self._mark_offline_locked(exc)
                    raise exc

            return self._establish_locked()

    def disconnect(self, reason: Optional[str] = None) -> Dict[str, Any]:
        """Manually drops the node. The last snapshot is kept for the HUD."""
        with self._io_lock:
            self._want_connection = False
            self._close_core_locked()
            self._state = STATE_DISCONNECTED
            self._reconnect_attempts = 0
            self._retry_delay = RECONNECT_BASE_DELAY
            self._next_retry_at = 0.0
            self._consecutive_failures = 0
            self.state_store.update_snapshot(connection=self._connection_payload(last_error=None))
            self.state_store.record_event(
                source="hub",
                kind="connection",
                message=reason or "已手动断开节点连接",
                detail={"port": self.port, "mode": self._mode},
            )
            return self.get_snapshot()

    def set_auto_reconnect(self, enabled: bool) -> Dict[str, Any]:
        """Toggles background reconnection after a node disconnects."""
        with self._io_lock:
            self.auto_reconnect = bool(enabled)
            if self.core is None and self._want_connection and self.auto_reconnect and not self.simulate:
                self._state = STATE_RECONNECTING
                self._next_retry_at = time.monotonic()
            elif self.core is None and not self.auto_reconnect:
                self._state = STATE_DISCONNECTED
            self.state_store.update_snapshot(connection=self._connection_payload())
            self.state_store.record_event(
                source="hub",
                kind="connection",
                message="节点自动重连已开启" if self.auto_reconnect else "节点自动重连已关闭",
            )
            return self.get_snapshot()

    def get_connection_info(self) -> Dict[str, Any]:
        """Snapshot + serial port list, used by the HUD node-link panel."""
        return {
            "connection": self.get_snapshot().get("connection", {}),
            "ports": self.list_ports(),
        }

    # ------------------------------------------------------------------
    # Interactive serial access (polling suspension)
    # ------------------------------------------------------------------

    @contextmanager
    def interactive_session(self, grace: Optional[float] = None):
        """
        Marks the serial link as busy for an interactive operation (CLI command,
        file transfer, ...). Background polling is suspended for the duration
        plus a short grace period, so the operation gets the full link bandwidth
        instead of competing with a full telemetry poll every second.
        """
        with self._interactive_lock:
            self._interactive_sessions += 1
        try:
            yield
        finally:
            with self._interactive_lock:
                self._interactive_sessions -= 1
                self._interactive_until = time.monotonic() + (
                    INTERACTIVE_GRACE if grace is None else max(0.0, float(grace))
                )

    def _polling_paused(self) -> bool:
        return self._interactive_sessions > 0 or time.monotonic() < self._interactive_until

    def is_polling_paused(self) -> bool:
        """True while interactive serial work keeps background polling suspended."""
        return self._polling_paused()

    # ------------------------------------------------------------------
    # Runtime
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Starts background polling; a missing node is not fatal (hot-plug wait)."""
        if self.core is None:
            try:
                self.connect()
            except Exception as exc:
                print(f"[YumeLab] 节点暂未连接: {exc} (已进入热插拔等待状态)")

        if self._poll_thread is not None and self._poll_thread.is_alive():
            return
        self._stop_event.clear()
        self._poll_thread = threading.Thread(
            target=self._poll_loop,
            name="YumeLabHubPoller",
            daemon=True,
        )
        self._poll_thread.start()

    def stop(self) -> None:
        self._want_connection = False
        self._stop_event.set()
        if self._poll_thread is not None:
            self._poll_thread.join(timeout=2.5)
            self._poll_thread = None
        with self._io_lock:
            self._close_core_locked()
            self._state = STATE_DISCONNECTED
            self.state_store.update_snapshot(connection=self._connection_payload())

    def _poll_loop(self) -> None:
        while not self._stop_event.wait(self.poll_interval):
            try:
                if self.player is not None and self.player.state.name == "PLAYING":
                    # Avoid stalling serial I/O and drifting note BPM during active buzzer playback
                    self.state_store.update_snapshot(player=self.player.status())
                    continue
                if self._polling_paused():
                    # A CLI command / file transfer owns the link right now
                    continue
                if self.core is None:
                    self._maybe_reconnect()
                    continue
                with self._io_lock:
                    # Re-check after waiting: an interactive command may have started meanwhile
                    if self._polling_paused():
                        continue
                    try:
                        self.poll_once()
                    except Exception:
                        # `poll_once` already escalated this I/O failure into the hub state;
                        # handling it again would double-count and drop the link too eagerly.
                        pass
            except Exception as exc:
                self._handle_io_failure(exc)

    def _maybe_reconnect(self) -> None:
        """Background hot-plug probe: reconnects as soon as the node reappears."""
        if self.simulate or not (self._want_connection and self.auto_reconnect):
            return
        if time.monotonic() < self._next_retry_at:
            return

        with self._io_lock:
            if self.core is not None or not self._want_connection:
                return

            # USB CDC may re-enumerate on a different port after a re-flash.
            # Only follow it when the port was auto-detected or had already worked,
            # otherwise an explicitly configured (typo / wrong) port is never hijacked.
            devices = [entry["device"] for entry in self.list_ports(force=True)]
            may_switch = (not self._port_explicit) or self._port_was_live
            if may_switch and self.port not in devices:
                selected = self._autoselect_port()
                if selected:
                    self.port = selected

            self._reconnect_attempts += 1
            attempts = self._reconnect_attempts
            self._state = STATE_RECONNECTING
            self.state_store.update_snapshot(connection=self._connection_payload())

            try:
                self._establish_locked(quiet=True, reset_backoff_on_failure=False)
            except Exception:
                self._retry_delay = min(RECONNECT_MAX_DELAY, max(RECONNECT_BASE_DELAY, self._retry_delay * 2))
                self._next_retry_at = time.monotonic() + self._retry_delay
                self.state_store.update_snapshot(connection=self._connection_payload())
                return

            self.state_store.record_event(
                source="hub",
                kind="connection",
                message=f"节点已热插拔恢复（第 {attempts} 次重连成功，端口 {self.port or 'SIM'}）",
                detail={"port": self.port, "mode": self._mode},
            )

    def _io_failure_locked(self, error: Any) -> None:
        """Escalates repeated I/O failures into a full disconnect + reconnect cycle."""
        message = _error_text(error)

        if self.core is None and self._state != STATE_CONNECTED:
            self.state_store.update_snapshot(connection={"last_error": message})
            return

        self._consecutive_failures += 1
        if self._consecutive_failures < POLL_FAILURE_THRESHOLD and self.core is not None:
            # Tolerate a single hiccup (e.g. a busy node) before dropping the link.
            self.state_store.update_snapshot(connection={"last_error": message})
            return

        self._mark_offline_locked(message, quiet=False)

    def _handle_io_failure(self, error: Any) -> None:
        with self._io_lock:
            self._io_failure_locked(error)

    # ------------------------------------------------------------------
    # Telemetry
    # ------------------------------------------------------------------

    def poll_once(self) -> Dict[str, Any]:
        with self._io_lock:
            if self.core is None:
                raise RuntimeError("Hub is not connected")
            try:
                snapshot = self._poll_once_unlocked()
            except Exception as exc:
                self._io_failure_locked(exc)
                raise
            self._consecutive_failures = 0
            return snapshot

    def _poll_once_unlocked(self) -> Dict[str, Any]:
        if self.core is None:
            raise RuntimeError("Hub is not connected")

        raw_devices = self.core.devices.list()
        devices_map: Dict[str, Any] = {}
        for dev in raw_devices:
            dev_id = dev["id"]
            values: Dict[str, Any] = {}
            for prop_name, prop_meta in dev.get("properties", {}).items():
                if prop_meta.get("readable", False):
                    values[prop_name] = self.core.devices.read(dev_id, prop_name)
            devices_map[dev_id] = {
                **dev,
                "values": values,
            }

        raw_apps = self.core.apps.list()
        apps_map: Dict[str, Any] = {}
        for app in raw_apps:
            app_name = app["name"]
            values = {}
            for prop_name, prop_meta in app.get("properties", {}).items():
                if prop_meta.get("readable", False):
                    values[prop_name] = self.core.apps.read(app_name, prop_name)
            apps_map[app_name] = {
                **app,
                "values": values,
            }

        telemetry = {
            "temperature_c": devices_map.get("sensor.temperature", {}).get("values", {}).get("value"),
            "brightness_pct": devices_map.get("sensor.light", {}).get("values", {}).get("brightness"),
            "led_state": devices_map.get("led", {}).get("values", {}).get("state"),
            "desk_lamp_duty": devices_map.get("actuator.desk_lamp", {}).get("values", {}).get("duty"),
        }

        self._consecutive_failures = 0
        return self.state_store.update_snapshot(
            connection=self._connection_payload(last_error=None),
            devices=devices_map,
            apps=apps_map,
            telemetry=telemetry,
            player=self.player.status() if self.player is not None else None,
        )

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------

    def write_device(self, device_id: str, property_name: str, value: Any, sync_poll: bool = True) -> Dict[str, Any]:
        if device_id == "actuator.buzzer.passive" and property_name == "sfx" and self.player is not None:
            sfx_name = str(value).lower().strip()
            self.player.play_sfx(sfx_name)
            self.state_store.record_event(
                source="device",
                kind="write",
                message=f"设备 {device_id}.sfx -> {sfx_name}",
                detail={"device_id": device_id, "property": "sfx", "value": sfx_name},
            )
            current_snap = self.state_store.get_snapshot()
            devs = current_snap.get("devices", {})
            if device_id in devs:
                devs[device_id].setdefault("values", {})[property_name] = sfx_name
            snapshot = self.state_store.update_snapshot(devices=devs, player=self.player.status())
            return {"device": device_id, "property": property_name, "value": sfx_name, "snapshot": snapshot}

        with self._io_lock:
            if self.core is None:
                raise RuntimeError("Hub is not connected")
            try:
                new_val = self.core.devices.write(device_id, property_name, value)
            except OSError as exc:
                self._io_failure_locked(exc)
                raise
            self.state_store.record_event(
                source="device",
                kind="write",
                message=f"设备 {device_id}.{property_name} -> {new_val}",
                detail={"device_id": device_id, "property": property_name, "value": new_val},
            )
            # 立即更新 snapshot 中该设备的属性，避免 sync_poll=False 时被旧快照闪烁覆盖
            current_snap = self.state_store.get_snapshot()
            devs = current_snap.get("devices", {})
            if device_id in devs:
                devs[device_id].setdefault("values", {})[property_name] = new_val
            telem = {}
            if device_id == "led" and property_name == "state":
                telem["led_state"] = new_val
            elif device_id == "actuator.desk_lamp" and property_name == "duty":
                telem["desk_lamp_duty"] = new_val

            snapshot = self.state_store.update_snapshot(devices=devs, telemetry=telem if telem else None)
            if sync_poll and not self._polling_paused():
                snapshot = self.poll_once()
            return {"device": device_id, "property": property_name, "value": new_val, "snapshot": snapshot}

    def write_app(self, app_name: str, property_name: str, value: Any) -> Dict[str, Any]:
        with self._io_lock:
            if self.core is None:
                raise RuntimeError("Hub is not connected")
            try:
                new_val = self.core.apps.write(app_name, property_name, value)
            except OSError as exc:
                self._io_failure_locked(exc)
                raise
            self.state_store.record_event(
                source="app",
                kind="write",
                message=f"应用 {app_name}.{property_name} -> {new_val}",
                detail={"app": app_name, "property": property_name, "value": new_val},
            )
            current_snap = self.state_store.get_snapshot()
            apps = current_snap.get("apps", {})
            if app_name in apps:
                apps[app_name].setdefault("values", {})[property_name] = new_val
            snapshot = self.state_store.update_snapshot(apps=apps)
            return {"app": app_name, "property": property_name, "value": new_val, "snapshot": snapshot}

    def apply_mode(self, mode_name: str) -> Dict[str, Any]:
        if mode_name not in SCENE_MODES:
            raise ValueError(f"未知工作模式: {mode_name}")

        preset = SCENE_MODES[mode_name]
        with self._io_lock:
            if self.core is None:
                raise RuntimeError("Hub is not connected")

            for app_name, props in preset.get("apps", {}).items():
                for prop_name, prop_val in props.items():
                    try:
                        self.core.apps.write(app_name, prop_name, prop_val)
                    except Exception:
                        pass

            for dev_id, props in preset.get("devices", {}).items():
                for prop_name, prop_val in props.items():
                    try:
                        self.core.devices.write(dev_id, prop_name, prop_val)
                    except Exception:
                        pass

            self.state_store.update_snapshot(active_mode=mode_name)
            self.state_store.record_event(
                source="mode",
                kind="switch",
                message=f"切换工作模式至「{preset['label']}」({mode_name})",
                detail={"mode": mode_name},
            )
            if self._polling_paused():
                # An interactive transfer owns the link; skip the extra full poll
                return self.get_snapshot()
            return self.poll_once()

    def set_simulation_env(
        self,
        temp_c: Optional[float] = None,
        light_pct: Optional[float] = None,
        auto_wave: bool = False,
    ) -> Dict[str, Any]:
        if not self.simulate or self.sim_node is None:
            raise RuntimeError("当前不是仿真模式，无法注入虚拟环境参数")
        with self._io_lock:
            env = self.sim_node.set_environment(temp_c=temp_c, light_pct=light_pct, auto_wave=auto_wave)
            self.state_store.record_event(
                source="simulator",
                kind="env",
                message=f"仿真环境更新: 温度={env['ambient_temp_c']}°C, 光照={env['ambient_light_pct']}%",
                detail={"auto_wave": auto_wave, **env},
            )
            return self.poll_once()

    # ------------------------------------------------------------------
    # Read-only accessors
    # ------------------------------------------------------------------

    def get_snapshot(self) -> Dict[str, Any]:
        snapshot = self.state_store.get_snapshot()
        connection = snapshot.get("connection")
        if isinstance(connection, dict):
            # Live hot-plug fields, so the HUD never shows a stale link state
            connection["state"] = self._state
            connection["connected"] = self._state == STATE_CONNECTED
            connection["auto_reconnect"] = self.auto_reconnect
            connection["allow_serial"] = self.allow_serial
            connection["reconnect_attempts"] = self._reconnect_attempts
            connection["next_retry_in"] = (
                round(max(0.0, self._next_retry_at - time.monotonic()), 1)
                if self._state == STATE_RECONNECTING
                else 0.0
            )
        return snapshot

    def get_history(self, limit: int = 60) -> List[Dict[str, Any]]:
        return self.state_store.get_history(limit=limit)

    def get_events(self, limit: int = 30) -> List[Dict[str, Any]]:
        return self.state_store.get_events(limit=limit)

    def get_modes(self) -> Dict[str, Dict[str, Any]]:
        return SCENE_MODES

    def _on_player_state_change(self, status: Dict[str, Any]) -> None:
        self.state_store.update_snapshot(player=status)

    def get_piano_sheets(self) -> List[Dict[str, Any]]:
        if self.player is None:
            return []
        return self.player.list_sheets()

    def get_piano_status(self) -> Dict[str, Any]:
        if self.player is None:
            return {"state": "IDLE", "title": None, "sheet": None, "bpm": 120, "progress": 0, "total": 0}
        return self.player.status()

    def play_piano_sheet(self, sheet_ref: str) -> Dict[str, Any]:
        if self.core is None or self.player is None:
            raise RuntimeError("Hub is not connected")
        path = self.player.resolve_sheet(sheet_ref)
        status = self.player.play(path)
        self.state_store.record_event(
            source="piano",
            kind="play",
            message=f"开始演奏乐谱: {status.get('title')} (BPM={status.get('bpm')})",
            detail=status,
        )
        # Note: Do not call poll_once() here; immediate full serial poll delays first note output
        return {"ok": True, "player": status, "snapshot": self.state_store.update_snapshot(player=status)}

    def pause_piano(self) -> Dict[str, Any]:
        if self.player is None:
            raise RuntimeError("Hub is not connected")
        status = self.player.pause()
        self.state_store.record_event(source="piano", kind="pause", message="蜂鸣器演奏已暂停", detail=status)
        return {"ok": True, "player": status, "snapshot": self.state_store.update_snapshot(player=status)}

    def resume_piano(self) -> Dict[str, Any]:
        if self.player is None:
            raise RuntimeError("Hub is not connected")
        status = self.player.resume()
        self.state_store.record_event(source="piano", kind="resume", message="蜂鸣器继续演奏", detail=status)
        return {"ok": True, "player": status, "snapshot": self.state_store.update_snapshot(player=status)}

    def stop_piano(self) -> Dict[str, Any]:
        if self.player is None:
            raise RuntimeError("Hub is not connected")
        status = self.player.stop()
        self.state_store.record_event(source="piano", kind="stop", message="蜂鸣器演奏已停止", detail=status)
        return {"ok": True, "player": status, "snapshot": self.state_store.update_snapshot(player=status)}
