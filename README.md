# YumeLab

YumeLab aims to build a modular, extensible hardware control platform.

Its goal is to provide a unified way to connect, manage, and control different hardware components, allowing them to work together as a flexible system.

Rather than building devices for a single purpose, YumeLab seeks to create a general-purpose foundation that can grow with new hardware, new capabilities, and new ideas.

## 快速启动工作站（纯软件仿真 / 真实 Pico 通用）

当前已实现无需物理硬件即可完整运行的纯软件工作站中枢与 HUD 仪表盘：

```bash
# 1. 启动工作站 HUD（自动探测 Pico；未检测到则运行内置模拟节点）
python run_workstation.py --open-browser

# 2. 指定物理 Pico 串口（例如 COM7）
python run_workstation.py --port COM7 --open-browser

# 3. 强制纯软件仿真
python run_workstation.py --simulate-only --open-browser

# 4. 或者仅使用自然语言命令行交互
python run_workstation.py --cli
```

启动后访问 `http://127.0.0.1:8001/` 即可打开可视化控制台；运行时设备快照与事件流会自动保存在 `state/` 目录中。

## 节点热插拔（Hot-plug）

Web 控制台内置节点链路管理，**拔插 Pico 时无需重启服务或网页**：

- 默认开启掉线自动重连：拔掉 Pico 后界面保留最后一次设备/应用快照并标记为离线，遥测历史不丢失；重新插入后自动恢复轮询，事件流会记录中断与恢复。
- 控制台左侧「00 // 节点链路 NODE LINK」面板可随时执行：`连接`（指定端口或自动探测）、`断开`、`仿真节点`、`掉线自动重连` 开关、`SCAN` 重新扫描串口。
- 从仿真切换到真机（或反向切换）同样在面板中一键完成，无需重启 `run_workstation.py`。
- 命令行终端也提供 `ports`、`connect [端口|sim]`、`disconnect`。
- 相关接口：`GET /api/connection`、`GET /api/ports`、`POST /api/connection/connect`、`POST /api/connection/disconnect`、`POST /api/connection/auto`。

自动重连可通过 `--no-auto-reconnect` 关闭；重连间隔按 0.5s → 1s → 2s → 4s → 5s 退避。

## 串口调度（轮询 vs 文件传输）

后台轮询和终端命令共用同一条 USB CDC 链路，因此做了两级隔离：

- **交互会话优先**：终端里的任意命令（尤其是 `put` / `get` / `cat`）会开启交互会话，执行期间后台轮询完全暂停，结束后再宽限 0.5s，让传输独占串口。暂停期间 HUD 显示最后一次快照（数值短暂冻结），结束后自动恢复；此时点击 `SYNC` 也只会返回当前快照，不会抢总线。
- **分块优化**：读取块增大到 256 字节（固件 `FS_READ` 上限），写入块根据远程路径与偏移量动态计算（最长 156 字节，保证请求行不超过 Pico 的 256 字节行缓冲）。

以 10 KB 文件为例：`put` 由 107 个写块降为 66 个，`get` 由 107 个读块降为 40 个；叠加“传输期间暂停轮询”，实测串口请求吞吐约提升 2 倍，`get` 综合约 5 倍。轮询间隔参数 `--poll-interval` 最小钳制为 0.2s。

## 网页终端（对齐 interface.py）

底部终端只执行 YumeCore CLI 命令，**不再把未识别输入当作自然语言**；自然语言请使用右侧 COMMANDER 面板。未识别的命令会直接返回 `Unknown command`。

文件传输使用固定目录，避免在网页里操作任意本机路径：

- `put <local> [remote]`：只从 `YumeCore/PICO/` 读取本地文件（可带子目录），上传到 Pico 当前目录或指定的远程路径。
- `get <remote> [local]`：下载 Pico 上的文件到 `YumeCore/PICO/downloads/`（自动创建，已加入 `.gitignore`），可用第二个参数指定子路径或重命名。
- 两边的路径均做了目录逃逸检查，`../` 或绝对路径无法跳出上述目录。

> 注：仿真节点的远程文件系统仍是本机磁盘（既有实现），仿真模式下 `put/get/ls/cat` 实际作用在本机路径上；连接真实 Pico 时不受影响。

## 如何加一个新传感器（≤20 行）

设备层分成两条路，别硬套一把尺子：

- **声明式**：`YumeCore/PICO/declarative.py` 的 `Sensor` 把「采样 → 解码 → 缓存 → 超 deadband 发事件」全包了，`read()/write()` 由 `devices.py` 的 `PropertyBacked` 根据 `properties` 声明自动生成（属性名校验、读/写权限、`UNKNOWN_PROPERTY:` / `PROPERTY_READ_ONLY:` 错误串都统一了）。
- **手写类**：有状态机（音符队列、摩尔斯电码）、多寄存器时序、需要 `deinit` 释放独占资源的外设，继续继承 `PropertyBacked` 手写，只实现 `_read_value(name)` / `_write_value(name, value)`。

一个「模拟输入 → 线性换算 → 事件上报」的完整例子：

```python
from declarative import Sensor

def make_distance_sensor(hardware, event_bus=None, pin=27):
    device_id = "sensor.distance.{}".format(pin)
    return Sensor(
        device_id=device_id,
        device_type="distance_sensor",
        properties={
            "value": {"readable": True, "writable": False, "unit": "cm"},
            "raw":   {"readable": True, "writable": False, "unit": "u16"},
        },
        hardware=hardware,
        setup=lambda hw: hw.create_adc(pin, owner=device_id),
        teardown=lambda: hardware.release_pin(pin),
        sample=lambda adc: adc.read_u16(),
        decode=lambda raw: round(100.0 * 65535 / max(raw, 1), 1),
        event_bus=event_bus,
        deadband=0.5,
    )
```

在 `main.py` 里 `registry.register(make_distance_sensor(hardware, event_bus=events))` 就能用：`device read sensor.distance.27 value`，事件主题默认 `<device_id>.changed`。片内温度传感器就是这个形态（`declarative.py` 的 `make_temperature_sensor`）。更多细节见 `YumeCore/USAGE.md` 第 5.1 节。
