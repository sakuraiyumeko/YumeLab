"""
YumeLab Web CLI Bridge.
Wraps PicoInterface commands to execute directly through WorkstationHub
without opening a separate serial port or conflicting with background polling.
"""

import base64
import json
import posixpath
import shlex
from pathlib import Path
from typing import Any, Dict

from workstation.hub import WorkstationHub

READ_CHUNK_SIZE = 256   # firmware FS_READ accepts at most 256 bytes per request
MAX_REQUEST_LINE = 256  # Pico transport line buffer (excluding the trailing newline)
WRITE_CHUNK_CAP = 156   # upper bound for one FS_WRITE_CHUNK payload (leaves frame margin)

WORKSPACE_DIR = Path(__file__).resolve().parent.parent
PUT_DIR = WORKSPACE_DIR / "YumeCore" / "PICO"
GET_DIR = PUT_DIR / "downloads"


class WebCLIBridge:
    """
    Executes full YumeCore PC interface.py CLI commands (ls, cat, put, get,
    mkdir, rm, mv, devices, device, apps, app, ping, info, send, reboot)
    reusing the active WorkstationHub connection inside hub._io_lock to guarantee
    exclusive, collision-free serial request/response framing against background polling.
    Every CLI line runs inside hub.interactive_session(), which suspends background
    polling for its duration so file transfers get the full link bandwidth.

    The terminal intentionally does NOT fall back to natural language: unknown
    commands are rejected, and the Commander panel is the only NL entry point.
    """

    # Fixed local folders for file transfer (overridable in tests)
    put_dir = PUT_DIR
    get_dir = GET_DIR

    def __init__(self, hub: WorkstationHub):
        self.hub = hub
        self.cwd = "/"

    @staticmethod
    def encode(value: str) -> str:
        return base64.b64encode(value.encode("utf-8")).decode("ascii")

    @staticmethod
    def decode(value: str) -> bytes:
        return base64.b64decode(value)

    def remote_path(self, path: str) -> str:
        if path.startswith("/"):
            return posixpath.normpath(path)
        return posixpath.normpath(posixpath.join(self.cwd, path))

    @staticmethod
    def _resolve_within(base: Path, relative: str) -> Path:
        """Resolves `relative` under `base`, rejecting anything that escapes it."""
        base_dir = Path(base).resolve()
        candidate = (base_dir / relative).resolve()
        try:
            candidate.relative_to(base_dir)
        except ValueError:
            raise ValueError(f"路径必须位于 {base_dir} 内: {relative}")
        return candidate

    @staticmethod
    def _display_path(path: Path) -> str:
        try:
            return path.relative_to(WORKSPACE_DIR).as_posix()
        except ValueError:
            return str(path)

    @staticmethod
    def _write_chunk_size(encoded_path: str, offset: int) -> int:
        """
        Largest base64-safe chunk whose FS_WRITE_CHUNK request line still fits
        the Pico's 256-byte line buffer:
        `<id> FS_WRITE_CHUNK <b64path> <offset> <b64data>`
        """
        overhead = (
            len("0000") + 1 + len("FS_WRITE_CHUNK") + 1
            + len(encoded_path) + 1 + len(str(offset)) + 1
        )
        available = MAX_REQUEST_LINE - overhead
        max_bytes = (available // 4) * 3  # multiple of 3 => base64 has no padding
        if max_bytes < 24:
            raise ValueError("REMOTE_PATH_TOO_LONG: 远程路径过长，无法分块上传")
        return min(WRITE_CHUNK_CAP, max_bytes)

    def request(self, command: str, *args: Any) -> str:
        with self.hub._io_lock:
            if self.hub.core is None:
                raise RuntimeError("Hardware node is not connected.")
            return self.hub.core.send_request(command, *args)

    def execute_line(self, line: str) -> Dict[str, Any]:
        """Runs one CLI line with background polling suspended for its duration."""
        with self.hub.interactive_session():
            return self._execute_line(line)

    def _execute_line(self, line: str) -> Dict[str, Any]:
        raw = line.strip()
        if not raw:
            return {"ok": True, "output": "", "cwd": self.cwd}

        parts = shlex.split(raw)
        cmd = parts[0].lower()
        args = parts[1:]

        try:
            if cmd == "help":
                output = (
                    "Available YumeCore CLI Commands:\n"
                    "  help                        Show this command manual\n"
                    "  ping                        Test connection to Pico\n"
                    "  info                        Show Pico system information\n"
                    "  devices                     List all registered devices\n"
                    "  device info <id>            Inspect device properties\n"
                    "  device read <id> <prop>     Read device property\n"
                    "  device write <id> <p> <v>   Write device property\n"
                    "  apps                        List registered applications\n"
                    "  app info <name>             Inspect application properties\n"
                    "  app read <name> <prop>      Read application property\n"
                    "  app write <name> <p> <v>    Write application property\n"
                    "  auto <on|off|set <temp>>    Quick thermal auto control\n"
                    "  ports                       List serial ports (hot-plug scan)\n"
                    "  connect [port|sim]          Connect a real node or the simulated one\n"
                    "  disconnect                  Drop the node (hot-plug safe)\n"
                    "  piano <ls|play <name>|pause|resume|stop>  Buzzer sheet player\n"
                    "  ls [path]                   List remote directory\n"
                    "  cd <path>                   Change remote directory\n"
                    "  pwd                         Show current remote directory\n"
                    "  cat <file>                  Display a remote text file\n"
                    "  put <local> [remote]        Upload YumeCore/PICO/<local> to Pico\n"
                    "  get <remote> [local]        Download into YumeCore/PICO/downloads\n"
                    "  mkdir <path>                Create a remote directory\n"
                    "  rm <path>                   Delete a remote file\n"
                    "  mv <src> <dst>              Rename or move a remote file\n"
                    "  reboot                      Reboot Pico (software reset)\n"
                    "  send <cmd> [args...]        Send raw protocol frame\n"
                    "  clear                       Clear terminal output\n"
                    "\nput 读取目录: YumeCore/PICO ｜ get 保存目录: YumeCore/PICO/downloads\n"
                    "自然语言指令请使用右侧 COMMANDER 面板。"
                )
                return {"ok": True, "output": output, "cwd": self.cwd}

            elif cmd == "pwd":
                return {"ok": True, "output": self.cwd, "cwd": self.cwd}

            elif cmd == "ping":
                with self.hub._io_lock:
                    ok = self.hub.core.ping() if self.hub.core else False
                return {"ok": True, "output": "PONG" if ok else "PING failed", "cwd": self.cwd}

            elif cmd == "info":
                with self.hub._io_lock:
                    info = self.hub.core.info() if self.hub.core else "Not connected"
                return {"ok": True, "output": info, "cwd": self.cwd}

            elif cmd == "devices":
                with self.hub._io_lock:
                    devs = self.hub.core.devices.list()
                lines = [f"{'DEVICE ID':<24} {'TYPE':<20} PROPERTIES", "-" * 68]
                for dev in devs:
                    props = ", ".join(dev.get("properties", {}).keys())
                    lines.append(f"{dev['id']:<24} {dev['type']:<20} {props}")
                return {"ok": True, "output": "\n".join(lines), "cwd": self.cwd}

            elif cmd == "device":
                if not args:
                    return {"ok": False, "output": "Usage: device <info|read|write> <id> [prop] [val]", "cwd": self.cwd}
                action = args[0].lower()
                if action == "info":
                    if len(args) != 2:
                        return {"ok": False, "output": "Usage: device info <device_id>", "cwd": self.cwd}
                    with self.hub._io_lock:
                        data = self.hub.core.devices.info(args[1])
                    return {"ok": True, "output": json.dumps(data, indent=2), "cwd": self.cwd}
                elif action == "read":
                    if len(args) != 3:
                        return {"ok": False, "output": "Usage: device read <device_id> <property>", "cwd": self.cwd}
                    with self.hub._io_lock:
                        val = self.hub.core.devices.read(args[1], args[2])
                    return {"ok": True, "output": f"{args[1]}.{args[2]} = {val}", "cwd": self.cwd}
                elif action == "write":
                    if len(args) < 4:
                        return {"ok": False, "output": "Usage: device write <device_id> <property> <value>", "cwd": self.cwd}
                    val = " ".join(args[3:])
                    res = self.hub.write_device(args[1], args[2], val)
                    return {"ok": True, "output": f"{args[1]}.{args[2]} -> {res.get('value')}", "cwd": self.cwd, "snapshot": res.get("snapshot")}
                return {"ok": False, "output": f"Unknown device action: {action}", "cwd": self.cwd}

            elif cmd == "apps":
                with self.hub._io_lock:
                    apps = self.hub.core.apps.list()
                lines = [f"{'APP NAME':<16} {'DESCRIPTION':<32} PROPERTIES", "-" * 75]
                for app in apps:
                    props = ", ".join(app.get("properties", {}).keys())
                    lines.append(f"{app['name']:<16} {app.get('description', '')[:30]:<32} {props}")
                return {"ok": True, "output": "\n".join(lines), "cwd": self.cwd}

            elif cmd == "app":
                if not args:
                    return {"ok": False, "output": "Usage: app <info|read|write> <name> [prop] [val]", "cwd": self.cwd}
                action = args[0].lower()
                if action == "info":
                    if len(args) != 2:
                        return {"ok": False, "output": "Usage: app info <app_name>", "cwd": self.cwd}
                    with self.hub._io_lock:
                        data = self.hub.core.apps.info(args[1])
                    return {"ok": True, "output": json.dumps(data, indent=2), "cwd": self.cwd}
                elif action == "read":
                    if len(args) != 3:
                        return {"ok": False, "output": "Usage: app read <app_name> <property>", "cwd": self.cwd}
                    with self.hub._io_lock:
                        val = self.hub.core.apps.read(args[1], args[2])
                    return {"ok": True, "output": f"{args[1]}.{args[2]} = {val}", "cwd": self.cwd}
                elif action == "write":
                    if len(args) < 4:
                        return {"ok": False, "output": "Usage: app write <app_name> <property> <value>", "cwd": self.cwd}
                    val = " ".join(args[3:])
                    res = self.hub.write_app(args[1], args[2], val)
                    return {"ok": True, "output": f"{args[1]}.{args[2]} -> {res.get('value')}", "cwd": self.cwd, "snapshot": res.get("snapshot")}
                return {"ok": False, "output": f"Unknown app action: {action}", "cwd": self.cwd}

            elif cmd == "auto":
                if not args:
                    return {"ok": False, "output": "Usage: auto <on|off|set <threshold>>", "cwd": self.cwd}
                subcmd = args[0].lower()
                if subcmd == "on":
                    res = self.hub.write_app("thermal", "enabled", True)
                    return {"ok": True, "output": "Thermal auto mode: ON", "cwd": self.cwd, "snapshot": res.get("snapshot")}
                elif subcmd == "off":
                    res = self.hub.write_app("thermal", "enabled", False)
                    return {"ok": True, "output": "Thermal auto mode: OFF", "cwd": self.cwd, "snapshot": res.get("snapshot")}
                elif subcmd == "set":
                    if len(args) != 2:
                        return {"ok": False, "output": "Usage: auto set <threshold>", "cwd": self.cwd}
                    thresh = float(args[1])
                    res = self.hub.write_app("thermal", "threshold", thresh)
                    return {"ok": True, "output": f"Thermal threshold set to: {thresh}°C", "cwd": self.cwd, "snapshot": res.get("snapshot")}
                return {"ok": False, "output": f"Unknown auto action: {subcmd}", "cwd": self.cwd}

            elif cmd == "piano":
                if not args:
                    st = self.hub.get_piano_status()
                    return {"ok": True, "output": json.dumps(st, ensure_ascii=False, indent=2), "cwd": self.cwd}
                sub = args[0].lower()
                if sub in ("ls", "list"):
                    sheets = self.hub.get_piano_sheets()
                    if not sheets:
                        return {"ok": True, "output": "(no sheets found)", "cwd": self.cwd}
                    lines = [f"{i}. {s['id']} — {s['title']} (BPM={s['bpm']}, {s['notes']} notes)" for i, s in enumerate(sheets, 1)]
                    return {"ok": True, "output": "\n".join(lines), "cwd": self.cwd}
                elif sub == "play":
                    if len(args) < 2:
                        return {"ok": False, "output": "Usage: piano play <index|name>", "cwd": self.cwd}
                    res = self.hub.play_piano_sheet(" ".join(args[1:]))
                    p = res["player"]
                    return {"ok": True, "output": f"Playing: {p.get('title')} (BPM={p.get('bpm')})", "cwd": self.cwd, "snapshot": res.get("snapshot")}
                elif sub == "pause":
                    res = self.hub.pause_piano()
                    return {"ok": True, "output": f"Player state: {res['player'].get('state')}", "cwd": self.cwd, "snapshot": res.get("snapshot")}
                elif sub == "resume":
                    res = self.hub.resume_piano()
                    return {"ok": True, "output": f"Player state: {res['player'].get('state')}", "cwd": self.cwd, "snapshot": res.get("snapshot")}
                elif sub == "stop":
                    res = self.hub.stop_piano()
                    return {"ok": True, "output": f"Player state: {res['player'].get('state')}", "cwd": self.cwd, "snapshot": res.get("snapshot")}
                return {"ok": False, "output": "Usage: piano <ls|play <name>|pause|resume|stop>", "cwd": self.cwd}

            elif cmd == "ports":
                ports = self.hub.list_ports(force=True)
                if not ports:
                    return {"ok": True, "output": "(未检测到串行端口)", "cwd": self.cwd}
                lines = [f"{'PORT':<8} {'PICO':<6} DESCRIPTION", "-" * 64]
                for entry in ports:
                    tag = "YES" if entry.get("is_pico") else ("~" if entry.get("likely_pico") else "")
                    lines.append(
                        f"{entry.get('device', ''):<8} {tag:<6} {entry.get('description', '')}"
                    )
                return {"ok": True, "output": "\n".join(lines), "cwd": self.cwd}

            elif cmd == "connect":
                target = args[0] if args else None
                sim = bool(target) and target.lower() in ("sim", "simulate", "simulated", "仿真")
                try:
                    if sim:
                        snap = self.hub.connect(simulate=True)
                        message = "已切换到仿真节点。"
                    else:
                        snap = self.hub.connect(port=target, simulate=False)
                        message = f"已连接到串口节点 {self.hub.port}。"
                except Exception as exc:
                    return {"ok": False, "output": f"连接失败: {exc}", "cwd": self.cwd}
                return {"ok": True, "output": message, "cwd": self.cwd, "snapshot": snap}

            elif cmd == "disconnect":
                try:
                    snap = self.hub.disconnect()
                except Exception as exc:
                    return {"ok": False, "output": f"断开失败: {exc}", "cwd": self.cwd}
                return {
                    "ok": True,
                    "output": "节点连接已断开（已保留最后快照，可随时重连）。",
                    "cwd": self.cwd,
                    "snapshot": snap,
                }

            # Remote Filesystem Operations
            elif cmd == "ls":
                target = self.remote_path(args[0] if args else ".")
                res = self.request("FS_LIST", self.encode(target))
                entries = json.loads(res)
                lines = []
                for entry in entries:
                    if entry.get("type") == "dir":
                        lines.append(f"[DIR]  {entry['name']}")
                    else:
                        lines.append(f"{entry.get('size', 0):>8}  {entry['name']}")
                return {"ok": True, "output": "\n".join(lines) if lines else "(empty directory)", "cwd": self.cwd}

            elif cmd == "cd":
                if not args:
                    return {"ok": False, "output": "Usage: cd <path>", "cwd": self.cwd}
                target = self.remote_path(args[0])
                stat = json.loads(self.request("FS_STAT", self.encode(target)))
                if stat.get("type") != "dir":
                    return {"ok": False, "output": f"Not a directory: {target}", "cwd": self.cwd}
                self.cwd = target
                return {"ok": True, "output": f"Directory changed to: {self.cwd}", "cwd": self.cwd}

            elif cmd == "cat":
                if not args:
                    return {"ok": False, "output": "Usage: cat <file>", "cwd": self.cwd}
                target = self.remote_path(args[0])
                info = json.loads(self.request("FS_STAT", self.encode(target)))
                size = info["size"]
                buf = bytearray()
                for offset in range(0, size, READ_CHUNK_SIZE):
                    chunk_size = min(READ_CHUNK_SIZE, size - offset)
                    chunk_res = self.request("FS_READ", self.encode(target), offset, chunk_size)
                    buf.extend(self.decode(chunk_res))
                return {"ok": True, "output": bytes(buf).decode("utf-8", errors="replace"), "cwd": self.cwd}

            elif cmd == "put":
                if not args:
                    return {
                        "ok": False,
                        "output": f"Usage: put <{self._display_path(self.put_dir)} 内的文件> [remote_path]",
                        "cwd": self.cwd,
                    }
                local = self._resolve_within(self.put_dir, args[0])
                if not local.exists():
                    return {"ok": False, "output": f"本地文件不存在: {self._display_path(local)}", "cwd": self.cwd}
                if not local.is_file():
                    return {"ok": False, "output": f"只能上传文件，不支持目录: {self._display_path(local)}", "cwd": self.cwd}

                remote = self.remote_path(args[1] if len(args) > 1 else local.name)
                encoded = self.encode(remote)
                data = local.read_bytes()
                try:
                    self.request("FS_WRITE_BEGIN", encoded, len(data))
                    offset = 0
                    while offset < len(data):
                        chunk_size = self._write_chunk_size(encoded, offset)
                        chunk = data[offset:offset + chunk_size]
                        self.request(
                            "FS_WRITE_CHUNK",
                            encoded,
                            offset,
                            base64.b64encode(chunk).decode("ascii"),
                        )
                        offset += len(chunk)
                    self.request("FS_WRITE_END", encoded)
                except Exception:
                    try:
                        self.request("FS_WRITE_ABORT", encoded)
                    except Exception:
                        pass
                    raise
                return {"ok": True, "output": f"Uploaded: {remote} ({len(data)} bytes)", "cwd": self.cwd}

            elif cmd == "get":
                if not args:
                    return {"ok": False, "output": "Usage: get <remote_file> [local_name]", "cwd": self.cwd}
                remote = self.remote_path(args[0])
                info = json.loads(self.request("FS_STAT", self.encode(remote)))
                if info.get("type") == "dir":
                    return {"ok": False, "output": f"远程路径是目录，暂不支持递归下载: {remote}", "cwd": self.cwd}

                local_name = args[1] if len(args) > 1 else posixpath.basename(remote)
                local = self._resolve_within(self.get_dir, local_name)
                local.parent.mkdir(parents=True, exist_ok=True)

                size = int(info.get("size", 0))
                buf = bytearray()
                for offset in range(0, size, READ_CHUNK_SIZE):
                    chunk_size = min(READ_CHUNK_SIZE, size - offset)
                    chunk_res = self.request("FS_READ", self.encode(remote), offset, chunk_size)
                    buf.extend(self.decode(chunk_res))
                local.write_bytes(bytes(buf))
                return {
                    "ok": True,
                    "output": f"Downloaded: {self._display_path(local)} ({len(buf)} bytes)",
                    "cwd": self.cwd,
                }

            elif cmd == "mkdir":
                if not args:
                    return {"ok": False, "output": "Usage: mkdir <path>", "cwd": self.cwd}
                self.request("FS_MKDIR", self.encode(self.remote_path(args[0])))
                return {"ok": True, "output": "Directory created.", "cwd": self.cwd}

            elif cmd == "rm":
                if not args:
                    return {"ok": False, "output": "Usage: rm <path>", "cwd": self.cwd}
                self.request("FS_DELETE", self.encode(self.remote_path(args[0])))
                return {"ok": True, "output": "Deleted.", "cwd": self.cwd}

            elif cmd == "mv":
                if len(args) != 2:
                    return {"ok": False, "output": "Usage: mv <source> <destination>", "cwd": self.cwd}
                self.request("FS_RENAME", self.encode(self.remote_path(args[0])), self.encode(self.remote_path(args[1])))
                return {"ok": True, "output": "Moved.", "cwd": self.cwd}

            elif cmd == "reboot":
                with self.hub._io_lock:
                    if self.hub.core:
                        self.hub.core.reboot()
                return {"ok": True, "output": "Reboot command sent to Pico.", "cwd": self.cwd}

            elif cmd == "send":
                if not args:
                    return {"ok": False, "output": "Usage: send <command> [args...]", "cwd": self.cwd}
                res = self.request(*args)
                return {"ok": True, "output": res, "cwd": self.cwd}

            return {
                "ok": False,
                "output": (
                    f"Unknown command: {cmd}\n"
                    "输入 help 查看 YumeCore CLI 命令；自然语言指令请使用右侧 COMMANDER 面板。"
                ),
                "cwd": self.cwd,
            }

        except Exception as exc:
            return {"ok": False, "output": f"Error: {exc}", "cwd": self.cwd}
