# YumeCore 变更日志 (CHANGELOG.md)

所有针对 YumeCore 项目的重要架构重构与代码修改均记录于此。

格式参照 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.0.0/)。

---

## [Unreleased]

### Changed
- `PICO/devices.py`: 新增 `PropertyBacked` 基类，`read()/write()` 由 `properties` 声明自动实现（属性名校验 + 读写权限 + 统一错误串），子类只实现 `_read_value()` / `_write_value()`。`write()` 返回落地后的实际值（`TOGGLE`、PWM 量化等行为不变）。
- `PICO/sensors.py`、`PICO/actuators.py`: `TemperatureSensor` / `AnalogSensor` / `DigitalInputSensor` / `LED` / `DigitalOutput` / `PWMOutput` 改为继承 `PropertyBacked`，删掉各自的 `read`/`write` 分发样板；`LED` 与 `DigitalOutput` 的 ON/OFF/TOGGLE 解析合并为 `apply_binary_state()`。
- `PICO/sensors.py`: `TemperatureSensor` 降级为兼容包装（内部转调 `make_temperature_sensor`），保留一个版本，旧签名仍可用。
- `PICO/main.py`、`workstation/sim_pico.py`: 改用声明式 `make_temperature_sensor()`（行为、四舍五入、事件时机与旧实现逐位一致）。
- `PICO/sensors.py`: `LightSensor` 的 `brightness` 改为在 `update()` 中缓存（原来在 `read()` 现场计算）；标定公式与事件时机不变。
- `README.md`、`USAGE.md`: 新增「如何加一个新传感器」说明与 ≤20 行的声明式示例；`USAGE.md` 5.1 拆为声明式 / 手写类两条路。
- `PICO/sensors.py`: `LightSensor` 新增 `curve="linear"|"log"` 响应曲线。对数映射使用 `100 * ln(raw/dark_raw) / ln(bright_raw/dark_raw)`，适合光敏二极管等室内读数远低于满量程的传感器；默认仍为 `linear`，不影响已有标定。
- `PICO/main.py`、`workstation/sim_pico.py`: 光敏二极管标定改为 `dark_raw=780, bright_raw=65535, curve="log"`（遮光 760~800 → 0%，室内约 6100 → 约 46%，满量程 65535 / 3.3V → 100%）；仿真 ADC 同步使用对数反变换，注入百分比与读回值保持一致。

### Added
- `PICO/declarative.py`: 新增声明式传感器基类 `Sensor` 与 `make_temperature_sensor()`（支持 `setup` / `sample` / `decode` / `teardown`，`deadband=None` 时每次采样都发事件）。
- `tests/test_declarative.py`: `PropertyBacked` 错误串、声明式采样/解码/deadband/事件主题、`teardown` 释放片内温度 ADC 等 11 项测试。
- `tests/test_devices.py`: 光敏对数映射与非法曲线参数测试。

---

## [1.0.0] - 2026-11-13

### Added
- Phase 8: PC 客户端适配与 CLI 增强。
  - `PC/host.py`: 使用 `SerialTransport` 替代裸 pyserial 读写；新增 `devices` 代理（`list`, `info`, `read`, `write`）与 `apps` 代理（`list`, `info`, `read`, `write`）；保持 `reboot()` 直连与原有 `led`, `auto`, `status`, `temp` 便捷方法。
  - `PC/interface.py`: CLI 新增通用 `devices`、`device`、`apps`、`app`、`ping`、`info` 命令；`auto on/off/set` 映射为应用代理调用；完整保留全部文件系统操作指令（`ls`, `cat`, `put`, `get`, `mkdir`, `rm`, `mv`）。
  - `tests/test_pc_host_and_interface.py`: 代理调用、直连重启与兼容层测试全部通过。
  - 全套单元与集成测试（共 27 项测试）100% 通过。

---

## [0.1.0-baseline] - 2026-11-13
- 现有系统基准版本。
- 包含已验证的 USB CDC 通信、文件系统远程管理、板载温度采样与阈值 LED 控制。
