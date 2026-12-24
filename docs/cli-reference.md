# CLI 命令参考 (`CLI Reference`)

主命令为 `stm32`（同时注册别名 `stm32cube`）。所有工程命令均支持 `--dir / -C <path>` 在任意目录运行，不传时向上查找最近的 `stm32.toml`、`CMakePresets.json` 或 `CMakeLists.txt`。

---

## 1. 环境与工程脚手架

| 命令 | 说明 | 常用参数 |
| :--- | :--- | :--- |
| `stm32 doctor` | 检查 `arm-none-eabi-*`、`cmake`（>= 3.22）、`ninja`、`git` 及各烧录后端（识别 `BROKEN` 与 `gdb-multiarch` 回退） | 无 |
| `stm32 init [DIR]` | 初始化零 Cube 工程骨架（含 `.gitignore`） | `--mcu/-m`（必填）、`--clock`（必填：`hse`/`hsi`）、`--hse`（`hse` 时必填）、`--name/-n`、`--sysclk`、`--cpp`、`--force/-f` |
| `stm32 check` | 无副作用静态体检（无需拉取 HAL 包），打印外设频率/采样点、NVIC 优先级与 DMA 占用表 | `--dir/-C` |
| `stm32 gen` | 校验芯片引脚/DMA/时钟并增量生成 `generated/`（自动清理过期产物） | `--dir/-C`、`--refresh-packs`（别名 `generate`） |
| `stm32 import-ioc <FILE.ioc>` | 将 CubeMX `.ioc` 转为 `stm32.toml` 或完整新工程 | `--output/-o`、`--init-dir/-d`、`--force/-f` |

---

## 2. 编译与体积分析（兼容现成 CMake 工程）

> `build`、`size`、`flash`、`reset`、`erase`、`monitor`、`debug` 可直接用于未包含 `stm32.toml` 的传统 CMake/CubeMX 工程（自动读取 `CMakePresets.json`、`build/` 产物和 `.ld` 内存区域）。

- **`stm32 build`**
  - `--preset/-p <NAME>`：指定 CMake 预设（默认读 `stm32.toml` 或 `Debug`）
  - `--release/-r`：等价于 `--preset Release`
  - `--clean/-c`：清理对应预设构建目录后重新配置编译
  - `--gen/-g`：编译前强制执行一次 `stm32 gen`
  - `--no-gen`：跳过 `stm32.toml` / `stm32.lock` 变更自动重新生成
  - `--jobs/-j <N>`：并行编译线程数
- **`stm32 size`**
  - `--preset/-p <NAME>` / `--elf <PATH>`：指定目标 `.elf`
  - `--top/-t <N>`：显示体积最大的前 N 个符号（默认 `10`，设 `0` 隐藏）
  - `--by-file`：从 `.map` 统计各 `.o` / `.a` 目标文件贡献

---

## 3. 烧录、调试与串口监视

- **`stm32 flash`**
  - `-B / --build`：烧录前先编译
  - `-m / --monitor`：烧录完成后自动打开串口监视器
  - `-v / --verify`：烧录后读回/校验
  - `-b / --backend`：`auto` / `probe-rs` / `openocd` / `pyocd` / `dfu` / `uart`
  - `--connect-under-reset`：连接 SWD 探针时拉住复位脚（支持 `probe-rs` / `pyocd` / `openocd`）
  - `--probe`：`auto` / `cmsis-dap` / `stlink` / `jlink`
  - `--chip <MCU>`、`--speed <kHz>`、`--address <HEX>`、`--file <ELF_OR_BIN>`
  - UART ISP 专属：`--port <PORT>`、`--baud <BAUD>`、`--dtr-rts`（自动拉动 DTR=BOOT0 / RTS=NRST 复位进入 ROM Bootloader）
- **`stm32 reset`** / **`stm32 erase`**：通过所选后端复位或整片擦除芯片。
- **`stm32 debug`**：启动 GDB Server（`probe-rs` / `openocd` / `pyocd`）并自动拉起 `arm-none-eabi-gdb` 连接 `127.0.0.1:3333`（传 `--no-gdb` 仅起服务端）。
- **`stm32 monitor`**：交互式串口监视器，支持 `--port`（默认 `auto` 优先识别 ST-Link VCP / CMSIS-DAP CDC / CP210x / CH340 / FTDI）、`--baud/-b`、`--timestamp/-t`、`--hex` 与断线自动重连（`--no-reconnect` 关闭）；按 `Ctrl+C` 或 `Ctrl+]` 退出。

---

## 4. 芯片查询、固件包与探针管理

```bash
# 搜索芯片型号
stm32 chip search H723

# 查看芯片内核、GCC 编译标志、Flash/RAM 区域与外设列表
stm32 chip info STM32H723ZG

# 查看外设所有可用引脚与 Alternate Function (AF)
stm32 chip pins STM32H723ZG FDCAN1

# 预先拉取/锁定/查看/清理某系列官方 HAL & CMSIS 缓存
stm32 pack fetch h7 --hal-version v1.11.7 --cmsis-device-version v1.10.8
stm32 pack lock                    # 生成/校验 stm32.lock（加 --refresh 强制重新解析）
stm32 pack list
stm32 pack clean

# 列出已连接的 SWD 探针、USB DFU 设备与串口设备
stm32 probe list
```
