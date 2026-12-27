# `stm32.toml` 配置参考 (`Config Reference`)

`stm32.toml` 采用严格校验模式（`extra="forbid"`），未知字段或非法引脚格式会在 `stm32 gen` 前立即报错并给出拼写建议。新工程首行会自动写入 `#:schema ./generated/stm32.schema.json`，也可随时运行 `stm32 schema` 导出 JSON Schema 供编辑器补全与校验。

---

## 1. `[project]`

```toml
[project]
name = "my_robot"
mcu = "STM32H723ZG"
c_standard = "11"
cpp = false
# cxx_standard = "17"
# hal_version = "v1.11.7"
# cmsis_device_version = "v1.10.8"
# cmsis_version = "v5.9.0_20250520"
# extra_hal_modules = ["IWDG", "RNG"]
```

| 字段 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `name` | `str` | 必填 | CMake 工程默认输出名（对 `${CMAKE_PROJECT_NAME}` 设置 `OUTPUT_NAME` 与 `.elf/.bin/.hex/.map`；其它目标默认使用 `${TARGET_NAME}`，亦可用 `stm32_configure_target(<t> OUTPUT_NAME <n>)` 或 `-DSTM32_OUTPUT_NAME=<n>` 覆盖） |
| `mcu` | `str` | 必填 | 目标型号（如 `STM32H723ZG`、`STM32F407VG`、`STM32F103C8`） |
| `c_standard` | `str` | `"11"` | C 语言标准（作用于 `stm32_bsp` 与主目标） |
| `cpp` | `bool` | `false` | 是否启用裸机 C++ 支持（自动附加 `-fno-exceptions -fno-rtti -fno-threadsafe-statics`） |
| `cxx_standard` | `str` | `"17"` | C++ 语言标准（仅 `cpp = true` 时生效） |
| `hal_version` | `str \| null` | `null` | 覆盖 `stm32<series>xx-hal-driver` Tag（优先级高于 `stm32.lock`） |
| `cmsis_device_version` | `str \| null` | `null` | 覆盖 `cmsis-device-<series>` Tag（优先级高于 `stm32.lock`） |
| `cmsis_version` | `str \| null` | `null` | 覆盖 `cmsis-core` Tag（默认 `v5.9.0_20250520`，优先级高于 `stm32.lock`） |
| `extra_hal_modules` | `list[str]` | `[]` | 额外启用的 HAL 模块（如 `["IWDG", "CRC"]`） |

> **版本锁定 (`stm32.lock`)**：`stm32 gen` 与 `stm32 pack lock` 会将解析出的精确版本写入工程根目录的 `stm32.lock`（建议提交到 Git）。版本解析优先级为：`stm32.toml` 显式字段 > `stm32.lock` > 本地缓存/远端最新。

---

## 2. `[clock]`

`[clock]` 与 `source` 为必填项，不再隐式猜测外部晶振频率：

```toml
[clock]
source = "hse"          # 必填："hse" | "hsi"
hse_hz = 25000000       # source = "hse" 时必填；source = "hsi" 时可省略
sysclk_hz = 480000000   # 可选；省略时使用系列默认主频
pwr_supply = "ldo"      # "ldo" | "smps"（STM32H7 电源配置）
```

支持自动 PLL 求解的系列与默认目标频率：
- **STM32H7**：默认 `480 MHz`（HCLK `240 MHz`、PCLK1/2 `120 MHz`、PLL1Q 精确 `80 MHz`，利于 FDCAN 整除分频）；H72x/H73x 仍可通过显式 `sysclk_hz = 550000000` 上调至 `550 MHz`；H7Ax/H7Bx 默认 `280 MHz`。
- **STM32F4**：F405/F407/F417 默认 `168 MHz`，F42x/F43x/F446 默认 `180 MHz`，F401 `84 MHz`，F411 `100 MHz`。
- **STM32G4**：默认 `170 MHz`。
- **STM32F1**：HSE 模式默认 `72 MHz`，HSI 模式上限 `64 MHz`。
- **其他系列**：回落到基础 HSI 默认时钟配置。

可选手工覆盖字段：`pllm`、`plln`、`pllp`、`pllq`、`pllr`、`ahb_div`、`apb1_div`、`apb2_div`、`flash_latency`。

---

## 3. `[console]`

1 行配置接管 `printf`（重写弱符号 `_write()`）：

```toml
[console]
target = "USART1"       # "none" | "itm" | 已配置的 UART/USART 实例名
crlf = true             # 自动将孤立 '\n' 转为 '\r\n'
timeout_ms = 100        # HAL_UART_Transmit 超时时间（ms）
```

- `target = "itm"` 通过 CMSIS `ITM_SendChar` 输出 SWO 日志（不支持 Cortex-M0/M0+）。
- 指定 UART 实例时要求对应外设已在 `[peripherals.uart]` 中启用 TX（`mode = "tx_rx"` 或 `"tx"`）。

---

## 4. `[hal]`

用于对接 FreeRTOS 等 RTOS、替换 HAL 1ms 滴答定时器或控制 STM32H7 I/D-Cache：

```toml
[hal]
timebase = "TIM6"
timebase_irq_priority = 15
rtos = "freertos"       # "none" | "freertos"
enable_icache = true    # H7 是否在 board_core_init() 中开启 I-Cache
enable_dcache = true    # H7 是否在 board_core_init() 中开启 D-Cache
```

- 当 `timebase` 不为 `"SysTick"` 时：自动生成 `generated/hal_timebase_tim.c`、启用 HAL `TIM` 驱动并设置 `TICK_INT_PRIORITY`。该定时器不能与 `[peripherals.tim]` 中的实例重复。
- 当 `rtos = "freertos"` 时：`generated/stm32_it.c` 不生成 `SVC_Handler`、`PendSV_Handler` 与 `SysTick_Handler`，完全交由 FreeRTOS `port.c` 接管，且 `build.heap_size` 省略时默认 `0x0`（避免与 `heap_4` 等重复预留 `_Min_Heap_Size`）。
- STM32H7 且 `enable_dcache = true` 时，若存在 DMA 通道却无 Non-Cacheable MPU 区域，或名称含 `dma` 的非 DTCM/ITCM 自定义 RAM 段未被 Non-Cacheable MPU 区域覆盖，`stm32 check` / `stm32 gen` 会输出一致性风险警告。

---

## 5. `[linker]`

用于切换主 RAM（如 H7 从 `DTCM` 切换到 `AXISRAM`）、合并自定义内存区域与声明自定义链接段：

```toml
[linker]
primary_ram = "AXISRAM"

[linker.regions.RAM_D2]
origin = 0x30000000
size = 32768
kind = "ram"            # "ram" | "flash"
cacheable = false       # 可选（仅 ram）；自动派生 Non-Cacheable/Normal MPU 区域

[linker.sections.dma_buffer]
region = "RAM_D2"
align = 32
noload = true
zero_init = true        # 可选（仅 ram）；在 board_zero_noload_sections() 中冷启动清零 + __DSB()

# 如需在 Flash 末尾划出独立参数扇区（同时缩小主 FLASH）：
# [linker.regions.FLASH]
# origin = 0x08000000
# size = 917504         # 896 KB
# kind = "flash"
#
# [linker.regions.FLASH_PARAM]
# origin = 0x080E0000
# size = 131072         # 128 KB
# kind = "flash"
#
# [linker.sections.param_store]
# region = "FLASH_PARAM"
# align = 4
# noload = true
```

- 自定义 `[linker.regions.<NAME>]` 中 `kind = "ram"` 会自动替代落入其地址范围的芯片子区间（如 `RAM_D2` 自动合并 `SRAM1` + `SRAM2`）。
- `cacheable = false` / `true`（仅允许 `kind = "ram"`）自动生成 `MPU_TEX_LEVEL1`（Normal 内存，避免 Strongly-Ordered 非对齐访问 Fault）的弱符号 `board_mpu_init()`；`false` 为 Non-Cacheable/Non-Bufferable，`true` 为 Write-Back/Write-Allocate。
- `kind = "flash"` 时仅 `NAME = "FLASH"` 覆写主 `FLASH`，其余名称（如 `FLASH_PARAM`）会生成额外的 `(rx)` 内存区并自动校验所有 Flash 区域互不重叠。
- `[linker.sections.<NAME>]` 会生成 `.NAME` 输出段及起止符号 `_sNAME` / `_eNAME`。开启 `zero_init = true`（仅允许 RAM 区域）后，`board_core_init()` 会在 `board_mpu_init()` 与 `board_pre_init()` 之后、开启 I/D-Cache 与 `HAL_Init()` 之前自动执行 `board_zero_noload_sections()`（在 H7 D2 域地址范围内自动使能 `D2SRAM1/2/3` 时钟并追加 `__DSB()`）。

---

## 6. `[mpu]`

如需显式控制 MPU 区域属性（优先级高于同 `(origin, size)` 的 `[linker.regions.*].cacheable`），可在 `[mpu.regions.<name>]` 中声明：

```toml
[mpu.regions.ram_d2]
origin = 0x30000000
size = 32768            # 2 的幂（32 B .. 4 GB），且 origin 须按 size 对齐
cacheable = false
bufferable = false
shareable = false
exec = false
access = "full"         # "full" | "ro" | "none"
```

- Cortex-M7 最多 16 个区域，Cortex-M3/M4/M33 最多 8 个区域；Cortex-M0/M0+ 不支持 MPU 配置。
- 统一采用 `MPU_TEX_LEVEL1`（Normal 内存），生成 `__attribute__((weak)) void board_mpu_init(void)`。

---

## 7. `[peripherals.*]` 与 DMA 配置

### 5.1 GPIO / EXTI (`[peripherals.gpio.<name>]`)

```toml
[peripherals.gpio.led]
pin = "PC13"
mode = "output_pp"      # output_pp | output_od | input | exti_rising | exti_falling | exti_both
pull = "none"           # none | up | down
speed = "low"           # low | medium | high | very_high
initial = "low"         # low | high（输出模式在 HAL_GPIO_Init 前先写电平）
label = "LED_STATUS"    # 可选；生成 LED_STATUS_Pin 与 LED_STATUS_GPIO_Port 宏
irq_priority = 5        # 可选（0..15）；仅 exti_* 模式生效，共享 EXTI 向量须一致
```

### 5.2 UART / USART (`[peripherals.uart.<INSTANCE>]`)

```toml
[peripherals.uart.UART5]
baud = 100000
mode = "rx"             # tx_rx | rx | tx
rx = "PD2"
word_length = 9         # 8 | 9
stop_bits = 2           # 1 | 2
parity = "even"         # none | even | odd
irq = true
irq_priority = 5
# rs485_de = "PD4"      # 可选 RS485 DE 硬件流控引脚（自动生成 HAL_RS485Ex_Init）
# rs485_polarity = "high" # high | low

# 说明：所有 UART/USART 实例统一导出标准句柄名 huartN（如 USART1 -> huart1，UART5 -> huart5）。
# 如需在 I-Cache/D-Cache 开启前配置 MPU，可在用户代码中实现 void board_pre_init(void)。

[peripherals.uart.UART5.dma.rx]
stream = "DMA1_Stream4" # 可省略，省略时自动分配空闲 Stream/Channel
mode = "circular"       # normal | circular
priority = "low"        # low | medium | high | very_high
data_width = "byte"     # byte | halfword | word
fifo = false            # H7 / F4 DMA FIFO 开关
fifo_threshold = "full" # 1quarter | half | 3quarters | full
irq = true
irq_priority = 5
```

### 5.3 SPI (`[peripherals.spi.<INSTANCE>]`)

```toml
[peripherals.spi.SPI2]
mode = "master"         # master | slave
sck = "PB13"
miso = "PB14"
mosi = "PB15"
prescaler = 8           # 与 max_freq_hz 互斥；可选 2 | 4 | 8 | 16 | 32 | 64 | 128 | 256
# max_freq_hz = 10000000 # 按实际总线时钟自动选择不超过上限的最小 2 的幂分频
cpol = "high"           # low | high
cpha = "2edge"          # 1edge | 2edge
data_size = 8           # 8 | 16
irq = false
irq_priority = 5        # 0..15

[peripherals.spi.SPI2.dma.rx]
stream = "DMA2_Stream3"
fifo = true
```

### 5.4 I2C (`[peripherals.i2c.<INSTANCE>]`)

```toml
[peripherals.i2c.I2C1]
scl = "PB6"
sda = "PB7"
speed_hz = 400000
# timing = 0x00B03FDB   # H7/G4 (I2C v2) 默认按 PCLK1 自动求解 TIMINGR；也可显式指定并自动校验偏差
irq = false
irq_priority = 5        # 0..15（同时作用于 EV 与 ER 中断）
# 支持 .dma.rx / .dma.tx
```

### 5.5 TIM / PWM (`[peripherals.tim.<INSTANCE>]`)

```toml
[peripherals.tim.TIM3]
prescaler = 239         # 与 freq_hz 互斥
period = 9999           # 与 freq_hz 互斥
# freq_hz = 1000        # 按定时器输入时钟自动求解最优 PSC/ARR（兼容 16/32 位定时器）
channels = { 4 = "PB1" } # 无 channels 时生成 HAL_TIM_Base_Init，有 channels 时生成 PWM
irq = false
irq_priority = 5        # 0..15（同时作用于 Base 与 PWM 模式）
```

### 5.6 CAN / FDCAN (`[peripherals.can.<INSTANCE>]`)

```toml
[peripherals.can.FDCAN1]
tx = "PD1"
rx = "PD0"
baud = 1000000
# prescaler = 4         # 可选显式位时序覆盖；任意显式项与 baud 偏差 > ±1% 时 `stm32 gen` 直接报错
# seg1 = 15
# seg2 = 4
# sjw = 1
irq = true
irq_priority = 5        # 0..15（作用于 FDCAN IT0 或 bxCAN RX0）
```

> **位时序一致性校验**：显式指定 `prescaler` / `seg1` / `seg2` 任意一项时，生成器会按实际 CAN 内核时钟（H7 FDCAN 为 `PLL1Q`，其余为 `PCLK1`）反算波特率并校验寄存器范围与 `sjw <= seg2` / `sjw <= seg1`；偏差超过 `±1%` 直接报错阻断生成。纯自动求解时若受限于时钟无法达到 `±1%`，则在输出中打印警告。

### 5.7 ADC (`[peripherals.adc.<INSTANCE>]`)

```toml
[peripherals.adc.ADC1]
resolution = 12         # 12 | 10 | 8 | 6
# continuous = true     # 可选；省略时仅 circular DMA 默认为 true
channels = { 4 = "PC4", 15 = "PA3" } # 多通道自动开启 Scan 与 NbrOfConversion；H7 自动匹配 INP* 信号

[peripherals.adc.ADC1.dma]
mode = "circular"       # H7 自动设置 ADC_CONVERSIONDATA_DMA_CIRCULAR / _DMA_ONESHOT
```

> **分级初始化与最小化 Bring-up**：`board_config.h` 暴露 `board_core_init()`（MPU → `board_pre_init()` → NOLOAD 清零 → 缓存 → `HAL_Init()` → `SystemClock_Config()`）、分类初始化（`board_gpio_init()`、`board_dma_init()`、`board_{uart,spi,i2c,tim,can,adc}_init()`）以及单实例初始化（如 `board_init_usart1()`、`board_init_fdcan1()`）。DMA 控制器时钟与 NVIC 中断已内聚至对应外设的 `HAL_*_MspInit()`，最小化测试只需调用 `board_core_init()` + 所需外设的 `board_init_<inst>()`，不会开启无关外设中断。`board_init()` 本身亦为 `__attribute__((weak))`。
>
> **用户态异常与黑匣子接管**：生成的 `Error_Handler()`、`board_pre_init()`、`board_mpu_init()`、`board_zero_noload_sections()`、`board_init()` 与 `stm32_it.c` 中的系统异常/Fault 处理函数（`NMI`/`HardFault`/`MemManage`/`BusFault`/`UsageFault`/`DebugMon`）均为 `__attribute__((weak))`，业务代码可直接定义强符号接管。

---

## 8. `[build]` / `[flash]` / `[monitor]`

```toml
[build]
preset = "Debug"
extra_cflags = []
extra_defines = []
use_printf_float = false
# heap_size = 0x400     # 省略时：freertos 默认 0x0，裸机默认 0x400
stack_size = 0x1000

[flash]
backend = "auto"        # auto | probe-rs | openocd | pyocd | dfu | uart
probe = "auto"          # auto | cmsis-dap | stlink | jlink
# probe_id = "00112233" # 可选：多探针场景按序列号选择探针
speed_khz = 4000
address = 0x08000000
# port = "/dev/ttyUSB0"
baud = 115200

[monitor]
port = "auto"
baud = 115200
timestamp = false
```
