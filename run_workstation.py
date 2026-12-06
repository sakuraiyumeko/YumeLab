"""
YumeLab Workstation Launcher.

Run the full pure-software workstation (Simulated Pico + PC Hub + HUD + Commander):
    python run_workstation.py

Or connect to a physical Pico on serial port COM7:
    python run_workstation.py --port COM7

Or run an interactive natural-language CLI session without starting HTTP server:
    python run_workstation.py --cli

Hot-plug: when no --port is given, any detected Pico is used and the HUD keeps
auto-reconnecting after the board is unplugged and re-plugged.
"""

import argparse
import threading
import webbrowser

import uvicorn

from workstation.commander import WorkstationCommander
from workstation.hub import WorkstationHub, discover_serial_ports
from workstation.server import create_app


def run_cli(hub: WorkstationHub) -> None:
    commander = WorkstationCommander(hub)
    hub.start()
    print("YumeLab Workstation Commander CLI (输入 'exit' 退出)")
    try:
        while True:
            try:
                line = input("YumeLab> ").strip()
            except EOFError:
                break
            if not line:
                continue
            if line.lower() in ("exit", "quit"):
                break
            res = commander.interpret_and_execute(line)
            print(res["reply"])
    finally:
        hub.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description="YumeLab Modular Workstation Launcher")
    parser.add_argument("--port", default=None, help="Serial port (e.g. COM7). Any detected Pico is used when omitted.")
    parser.add_argument("--simulate-only", action="store_true", help="Force pure-software simulation even if physical Pico is plugged in")
    parser.add_argument("--host", default="127.0.0.1", help="HUD web server bind host (default: 127.0.0.1)")
    parser.add_argument("--http-port", type=int, default=8001, help="HUD web server port (default: 8001)")
    parser.add_argument("--poll-interval", type=float, default=1.0, help="Hub polling interval in seconds")
    parser.add_argument("--open-browser", action="store_true", help="Automatically open HUD in browser")
    parser.add_argument("--cli", action="store_true", help="Run interactive natural-language CLI instead of web server")
    parser.add_argument("--no-auto-reconnect", action="store_true", help="Disable automatic reconnect after the node is unplugged")
    args = parser.parse_args()

    auto_reconnect = not args.no_auto_reconnect

    # Resolve the node target: explicit port > auto-detected Pico > simulated fallback
    target_port = args.port
    simulate = False
    if args.simulate_only:
        simulate = True
        target_port = None
    elif target_port:
        simulate = False
    else:
        candidates = discover_serial_ports()
        candidate = next((p for p in candidates if p["is_pico"]), None)
        if candidate is None:
            candidate = next((p for p in candidates if p["likely_pico"]), None)
        if candidate is not None:
            target_port = candidate["device"]
            simulate = False
        else:
            simulate = True

    if simulate:
        if args.simulate_only:
            print("[YumeLab] 已按 --simulate-only 启动内置仿真节点。")
        else:
            print("[YumeLab] 未检测到 Pico，已启动内置仿真节点；插入真机后可在 Web 面板一键切换。")
    else:
        print(f"[YumeLab] 使用串口节点 {target_port}（支持拔插后自动重连）。")

    if args.cli:
        hub = WorkstationHub(
            port=target_port,
            simulate=simulate,
            poll_interval=args.poll_interval,
            auto_reconnect=auto_reconnect,
            allow_serial=not args.simulate_only,
        )
        run_cli(hub)
        return

    app = create_app(
        port=target_port,
        simulate=simulate,
        poll_interval=args.poll_interval,
        auto_reconnect=auto_reconnect,
        allow_serial=not args.simulate_only,
    )
    if args.open_browser:
        url = f"http://{args.host}:{args.http_port}/"
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()

    uvicorn.run(app, host=args.host, port=args.http_port, log_level="info")


if __name__ == "__main__":
    main()
