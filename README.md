# stm32cube_cli (`stm32`)

[![CI](https://github.com/Zerius486/stm32cube_cli/actions/workflows/ci.yml/badge.svg)](https://github.com/Zerius486/stm32cube_cli/actions/workflows/ci.yml)
[![License: MITNC-1.1](https://img.shields.io/badge/License-MITNC--1.1-blue.svg)](LICENSE)
![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)

零 STM32CubeMX / STM32CubeIDE / STM32CubeCLT 依赖的跨平台（Linux + Windows）STM32 全流程命令行开发工具。

---

## 核心特性

- **彻底脱离 Cube 套件**：无需安装庞大的 STM32CubeMX / STM32CubeCLT，通过模块化方式直接按需缓存 ST 官方仓库（`cmsis-core`、`cmsis-device-<series>`、`stm32<series>xx-hal-driver`），并通过 `stm32.lock` 锁定精确版本实现可复现构建。
- **芯片元数据驱动校验**：基于 [`embassy-rs/stm32-data-generated`](https://github.com/embassy-rs/stm32-data-generated) 芯片 JSON 自动验证引脚复用（AF）、引脚冲突、DMA Stream/DMAMUX 合法性，支持离线缓存运行。
- **生成与业务物理隔离**：`stm32 gen` 仅输出到 `generated/`（裁剪后的 `hal_conf.h`、`linker.ld`、时钟树、外设/DMA 初始化、`hal_timebase_tim.c`、`stm32_generated.cmake`），永远不覆写 `src/`，告别 `USER CODE BEGIN/END`。
- **声明式进阶能力**：内置 H7/F4/G4/F1 自动 PLL 求解、`TIM.freq_hz` / `SPI.max_freq_hz` 物理量求解、1 行 `[console]` 串口/ITM `printf` 重定向、DMA/DMAMUX 自动分配与冲突检查、FreeRTOS 专用硬件定时器 HAL 时基（默认零 `_Min_Heap_Size`）、自定义链接段冷启动清零（`zero_init = true`）、声明式 `[mpu]` / `cacheable` 与 H7 D-Cache+DMA 审计、分级单外设初始化接口（`board_core_init()` + `board_init_<inst>()`）、可重定位 `${STM32CUBE_CLI_PACKS_DIR}`、灵活多目标 `OUTPUT_NAME` 与 JSON Schema 补全（`stm32 schema`）。
- **高频开发闭环**：内置 `stm32 run`（按需生成 → 构建 → 烧录 → 串口/RTT 日志监视）、`stm32 clean`、8 块常用开发板预设（`--board`）、构建后 Flash/RAM 增量条、离线模式与 GitHub 镜像支持。
- **CubeMX `.ioc` 一次性迁移**：`stm32 import-ioc` 自动将已有 `.ioc` 转换为干净的 `stm32.toml` 并报告未自动覆盖项，便于存量工程平滑去 Cube 化。
- **现成 CMake 工程零配置兼容**：无需 `stm32.toml`，`build` / `size` / `flash` / `reset` / `erase` / `monitor` / `debug` 可直接在现有 CMake STM32 工程中工作。
- **多后端烧录与内置串口 ISP**：统一封装 `probe-rs`、`pyocd`、`openocd`（覆盖 CMSIS-DAP / ST-Link / J-Link）、`dfu-util`（USB DFU）以及纯 Python 实现的 **STM32 AN3155 UART Bootloader** 烧录器。

---

## 目录结构

```text
stm32cube_cli/
├── pyproject.toml                   # 包元数据、依赖与 stm32 / stm32cube 命令入口
├── LICENSE                          # MITNC-1.1 许可协议
├── .github/workflows/ci.yml         # Linux + Windows 跨平台 CI 测试流水线
├── docs/
│   ├── architecture.md              # 架构设计、模块职责与缓存布局
│   ├── config-reference.md          # stm32.toml 全字段配置手册
│   ├── cli-reference.md             # 全部 CLI 子命令与参数说明
│   └── migrating-from-cubemx.md     # CubeMX (.ioc) 工程迁移与解耦指南
├── src/stm32cube_cli/
│   ├── cli.py                       # Typer CLI 入口与 Rich 终端输出
│   ├── config.py                    # Pydantic v2 配置模型与校验
│   ├── paths.py                     # 跨平台全局缓存与工程根目录探测
│   ├── boards.py                    # 精选开发板预设（Nucleo / WeAct / RoboMaster / Pill）
│   ├── chip_db.py                   # stm32-data-generated 查询、AF 与 DMA 校验分配
│   ├── packs.py                     # ST 官方模块化 HAL/CMSIS 仓库拉取与向量表解析
│   ├── clock_solver.py              # H7 / F4 / G4 / F1 时钟树与 PLL 求解器
│   ├── generator.py                 # HAL 裁剪、链接脚本、BSP 代码与 CMake 生成器
│   ├── ioc_importer.py              # CubeMX .ioc 解析与 stm32.toml 转换器
│   ├── builder.py                   # CMake + Ninja 预设编译封装
│   ├── size_analyzer.py             # ELF / .ld / .map 内存分区与最大符号分析
│   ├── flasher.py                   # probe-rs / openocd / pyocd / dfu-util / UART 统一调度
│   ├── uart_isp.py                  # 纯 Python STM32 AN3155 串口 Bootloader 客户端
│   ├── monitor.py                   # 跨平台非阻塞串口调试监视器
│   ├── doctor.py                    # 本机交叉编译与烧录工具链诊断
│   └── templates/                   # Jinja2 代码、链接脚本与工程脚手架模板
└── tests/                           # 覆盖配置、芯片库、时钟、DMA/时基、导入、烧录的单元测试
```

---

## 安装与环境准备

### 1. 安装 CLI

```bash
# 从源码目录可编辑安装（全局注册 stm32 与 stm32cube 命令）
uv tool install --editable .

# 或直接从 GitHub 安装
uv tool install git+https://github.com/Zerius486/stm32cube_cli.git
```

### 2. 检查本机工具链

```bash
stm32 doctor
```

- **编译必需**（需在 `PATH` 中）：`arm-none-eabi-gcc`（含 `objcopy`、`size`、`nm`）、`cmake`（>= 3.22）、`ninja`
- **SWD 烧录/调试（按需三选一）**：推荐 `probe-rs`（单二进制支持 CMSIS-DAP / ST-Link / J-Link），或 `openocd` / `pyocd`
- **USB DFU 烧录（可选）**：`dfu-util`
- **UART ISP 烧录（内置）**：无需额外外部二进制工具

---

## 快速上手

### 方式一：创建全新零 Cube 工程

```bash
# 1. 创建工程（使用内置板卡预设，或显式传入 --mcu 与 --clock/--hse）
stm32 init my_robot --board weact-h723vg
cd my_robot

# 2. 一键完成按需增量生成 → 编译（含 Flash/RAM 增量条）→ 烧录 → 串口监视（加 --rtt 走 probe-rs RTT）
stm32 run

# 3. 常用辅助命令
stm32 size --top 10
stm32 chip pin PA9              # 在工程目录内自动读取当前 MCU 反查引脚复用
stm32 monitor --decode --log uart.log
stm32 clean --preset Debug
```

### 方式二：从已有 CubeMX `.ioc` 工程迁移

```bash
# 将 .ioc 一键转换为 stm32.toml 与可编译脚手架
stm32 import-ioc path/to/board.ioc --init-dir ./board_fw
cd board_fw
stm32 gen && stm32 build && stm32 size
```

### 方式三：在现有 CMake STM32 工程中直接使用

在任意已有 `CMakePresets.json` 或 `CMakeLists.txt` 的 STM32 工程根目录直接运行：

```bash
stm32 build
stm32 size --top 15
stm32 flash -b probe-rs --chip STM32H723VG
stm32 monitor --baud 921600
```

---

## 系列支持矩阵

| 系列 | 芯片元数据与引脚 AF | HAL/CMSIS 自动拉取 | 自动 PLL 时钟树 | 外设 + DMA 生成 |
| :--- | :---: | :---: | :---: | :---: |
| **STM32H7** | 全系 | 支持 | 自动求解 | 支持（含 DMAMUX1/BDMA） |
| **STM32F4** | 全系 | 支持 | 自动求解 | 支持（Stream + Channel） |
| **STM32G4** | 全系 | 支持 | 自动求解 | 支持（DMAMUX1） |
| **STM32F1** | 全系 | 支持 | 自动求解 | 支持（Channel） |
| **F0 / F3 / F7 / G0 / L4 / H5 / U5 等** | 全系 | 支持 | 基础 HSI（支持手动覆盖） | 基础外设支持 |

---

## 烧录后端支持

| 场景 | 后端参数 | 说明 |
| :--- | :--- | :--- |
| CMSIS-DAP / ST-Link / J-Link | `-b auto` / `probe-rs` / `pyocd` / `openocd` | 自动探测已安装后端，支持 `--probe cmsis-dap \| stlink \| jlink` |
| USB DFU (`0483:df11`) | `-b dfu` | 调用 `dfu-util`，若输入为 `.elf` 则自动转换为 `.bin` |
| 串口 ISP (`AN3155`) | `-b uart --port <PORT>` | 内置纯 Python 协议实现，支持 `--verify` 与 `--dtr-rts` 自动复位 |

---

## 文档导航

- [架构设计 (`docs/architecture.md`)](docs/architecture.md)
- [`stm32.toml` 配置参考 (`docs/config-reference.md`)](docs/config-reference.md)
- [CLI 命令参考 (`docs/cli-reference.md`)](docs/cli-reference.md)
- [从 STM32CubeMX (`.ioc`) 迁移指南 (`docs/migrating-from-cubemx.md`)](docs/migrating-from-cubemx.md)

## 开源协议

本项目采用 [MITNC-1.1（MIT + No Capture）](LICENSE) 许可协议（`LicenseRef-MITNC-1.1`）。
