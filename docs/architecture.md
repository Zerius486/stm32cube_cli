# 架构设计 (`Architecture`)

`stm32cube_cli` 的核心设计原则是 **元数据驱动 + 官方轻量固件包按需缓存 + 生成代码与用户代码物理隔离**，彻底替代 STM32CubeMX / STM32CubeIDE / STM32CubeCLT。

---

## 1. 整体工作流

```mermaid
flowchart LR
    Toml["stm32.toml"] --> Gen["stm32 gen"]
    ChipDB["embassy-rs/stm32-data-generated (芯片 JSON)"] --> Gen
    Packs["STMicroelectronics 模块化仓库 (cmsis-core / cmsis-device / hal-driver)"] --> Gen

    Gen --> GenDir["generated/ (只读覆盖)"]
    GenDir --> CMake["CMake + Ninja (arm-none-eabi-gcc)"]
    SrcDir["src/ (用户源码永不覆盖)"] --> CMake

    CMake --> Elf["build/<preset>/*.elf / .bin / .hex / .map"]
    Elf --> Size["stm32 size (Flash/RAM 占用与符号分析)"]
    Elf --> Flash["stm32 flash (probe-rs / pyocd / openocd / dfu-util / UART ISP)"]
    Flash --> Monitor["stm32 monitor (串口调试)"]
```

---

## 2. 为什么放弃 CubeMX 代码生成模式

1. **物理隔离代替 `USER CODE BEGIN/END`**：
   - `stm32 gen` 只写入 `generated/` 目录，可随时清空重建；
   - 用户代码（`src/main.c`、业务逻辑、驱动层）与 `CMakeLists.txt` 在 `stm32 init` 后永不修改，Git Diff 干净可控。
2. **模块化官方仓库代替数百 MB 巨型包**：
   - 不拉取完整 `STM32CubeH7` / `STM32CubeF4` 仓库，而是按系列按需拉取 `STMicroelectronics/cmsis-core`、`cmsis-device-<series>` 和 `stm32<series>xx-hal-driver`；
   - 根据 `stm32.toml` 中的外设配置自动裁剪 `stm32<series>xx_hal_conf.h`，且 CMake 只编译启用到的 `stm32<series>xx_hal_*.c` 源文件，显著缩短编译与 `clangd` 索引时间。
   - **Tag 解析与下载策略**：通过 `git ls-remote --tags --refs` 解析最新版本并使用 GitHub archive tarball 下载（无需 GitHub API Token，避免未认证 `api.github.com` 限流）。
3. **芯片元数据先行校验**：
   - 基于 `embassy-rs/stm32-data-generated` 的芯片 JSON 在代码生成前完成三类静态检查：
     1. 引脚是否真实支持目标外设信号（并给出有效引脚列表提示）及精确 AF 编号；
     2. GPIO 与各外设之间是否存在引脚复用冲突；
     3. DMA Stream/Channel 与 DMAMUX 请求号是否合法及是否存在通道冲突。

---

## 3. 核心模块职责

| 模块 | 路径 | 核心职责 |
| :--- | :--- | :--- |
| 配置模型 | `src/stm32cube_cli/config.py` | Pydantic v2 严格校验 `stm32.toml`（GPIO/UART/SPI/I2C/TIM/CAN/ADC/DMA/HAL/Linker） |
| 开发板预设 | `src/stm32cube_cli/boards.py` | 精选开发板预设（MCU、晶振、默认主频、LED 与调试串口） |
| 路径与缓存 | `src/stm32cube_cli/paths.py` | 基于 `platformdirs` 的跨平台缓存、离线开关、GitHub 镜像重写与根目录探测 |
| 芯片数据库 | `src/stm32cube_cli/chip_db.py` | 芯片 JSON 拉取解析、Cortex-M 编译参数映射、引脚 AF 检查、DMA 校验与自动分配 |
| 官方固件包管理 | `src/stm32cube_cli/packs.py` | 模块化 ST HAL/CMSIS 拉取、CMSIS 设备宏匹配、启动汇编中断向量大小写提取 |
| 时钟树求解器 | `src/stm32cube_cli/clock_solver.py` | H7 / F4 / G4 / F1 PLL 与总线分频自动求解，支持手工参数覆盖与 HSI 回落 |
| 代码与链接生成 | `src/stm32cube_cli/generator.py` | 渲染 `generated/` 下 C/H/LD/CMake 文件（含可重定位 `${STM32CUBE_CLI_PACKS_DIR}`、声明式 MPU/NOLOAD 清零、分级单外设初始化接口与多目标 `OUTPUT_NAME`）并裁剪 `hal_conf.h` |
| `.ioc` 迁移器 | `src/stm32cube_cli/ioc_importer.py` | 解析 CubeMX `.ioc` 为 `stm32.toml` 并汇总需手工接管项 |
| 构建与体积分析 | `src/stm32cube_cli/builder.py`, `size_analyzer.py` | CMake/Ninja 预设编译、ELF 分区占用解析、Top 符号与 `.map` 贡献统计 |
| 烧录与串口 ISP | `src/stm32cube_cli/flasher.py`, `uart_isp.py` | `probe-rs` / `openocd` / `pyocd` / `dfu-util` 适配与纯 Python AN3155 串口 Bootloader 客户端 |
| 串口监视与诊断 | `src/stm32cube_cli/monitor.py`, `doctor.py` | 跨平台非阻塞串口监视器（支持断线重连）与工具链环境诊断 |

---

## 4. 全局缓存结构

默认使用系统标准用户缓存目录（Linux 为 `~/.cache/stm32cube_cli`，Windows 为 `%LOCALAPPDATA%\stm32cube_cli\Cache`），可通过环境变量 `STM32CUBE_CLI_CACHE_DIR` 覆盖：

```text
<cache_dir>/
├── chips/      # STM32H723ZG.json 等芯片元数据缓存
├── index/      # chips.txt 全局芯片索引
└── packs/      # cmsis-core/、cmsis-device-<series>/、stm32<series>xx-hal-driver/
```

当所需芯片和系列的包已缓存后，配合 `--offline` 或 `STM32CUBE_CLI_OFFLINE=1`，`stm32 init`、`stm32 check`、`stm32 gen`、`stm32 build`、`stm32 run` 与 `stm32 size` 均可完全离线运行。
