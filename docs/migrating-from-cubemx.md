# 从 STM32CubeMX (`.ioc`) 迁移指南

`stm32 import-ioc` 是一次性迁移工具：它把 `.ioc` 中的硬件配置提取为可读、可 Diff 的 `stm32.toml`，帮助你彻底移除 `.ioc`、`.mxproject`、`/* USER CODE BEGIN/END */` 以及仓库内臃肿的 `Drivers/` 副本。

> **重要预期**：`stm32cube_cli` 生成的是隔离在 `generated/` 的精简 BSP，而非字节级复刻 CubeMX 的模板输出；遇到 RTOS、MPU 或特殊通信模式时，CLI 会明确列出待手工接管项。

---

## 1. 一键迁移步骤

### 第一步：导入 `.ioc` 并审阅警告表

```bash
# 方式 A：在当前工程目录仅生成 stm32.toml
stm32 import-ioc path/to/project.ioc -o stm32.toml

# 方式 B：直接在新目录生成完整可编译脚手架（推荐先在临时或新分支验证）
stm32 import-ioc path/to/project.ioc --init-dir ./migrated_fw
```

命令运行后会自动打印统计摘要与 **Manual Review Items** 警告表（例如 FreeRTOS、Cortex-M7 MPU、RS485 DE 引脚、PLL2/PLL3 独立内核时钟、非支持外设等）。

### 第二步：按需补充 `[linker]` 内存与段配置

对于带 D-Cache 的 STM32H7 工程，如果业务代码使用了 `.dma_buffer` 或 `RAM_D2` 存放 DMA 收发缓冲区，可以在 `stm32.toml` 补充：

```toml
[linker]
primary_ram = "AXISRAM"

[linker.regions.RAM_D2]
origin = 0x30000000
size = 32768
kind = "ram"

[linker.sections.dma_buffer]
region = "RAM_D2"
align = 32
noload = true
```

### 第三步：生成代码并验证基础构建

```bash
stm32 gen
stm32 build
stm32 size --top 10
```

### 第四步：接入用户业务、FreeRTOS 与手动胶水代码

1. 将业务源码加入 `CMakeLists.txt`（如 `src/` 或自定义框架目录）。
2. 若使用了 FreeRTOS / CMSIS-DSP：在顶层 `CMakeLists.txt` 直接将 `third_party/FreeRTOS` 与 `CMSIS-DSP` 编译为独立静态库并链接到主目标，同时在 `src/` 维护 `FreeRTOSConfig.h` 与任务入口。
3. 若使用了 Cortex-M7 MPU 区域保护（如配置 `RAM_D2` 为 Non-Cacheable），在用户代码实现强定义的 `void board_pre_init(void)`（`board_init()` 会在使能 I-Cache / D-Cache 前自动先调用 `board_pre_init()`）；若使用了 `PLL3` 等特定内核分频，在用户板级初始化中显式配置，彻底摆脱 CubeMX 重新生成覆盖代码的风险。

---

## 2. 自动迁移范围对照表

| 配置类别 | `.ioc` 自动迁移情况 | 说明 |
| :--- | :--- | :--- |
| MCU / 时钟主频 | 自动迁移 | 提取 `Mcu.Name`、HSE/HSI 源、HSE 频率与目标 `SYSCLK` |
| GPIO / EXTI | 自动迁移 | 提取 `GPIO_Output`、`GPIO_Input`、`GPIO_EXTI*`、`GPIO_Label`、`PinState`、`GPIO_Speed`、`GPIO_PuPd` |
| UART / USART | 自动迁移 | 含 `TX/RX`、仅接收模式（`mode = "rx"`）、RS485 DE 引脚（`rs485_de`）及标准 `huartN` 句柄 |
| SPI / I2C / TIM / FDCAN / CAN / ADC | 自动迁移 | 自动提取引脚 AF、波特率/分频/计数周期表达式（如 `10000-1`）与中断使能 |
| DMA / DMAMUX | 自动迁移 | 绑定 Stream/Channel、Circular/Normal、FIFO/Threshold、优先级与 DMA 中断 |
| HAL TIM 时基 & RTOS 让渡 | 自动迁移 | 识别 `NVIC.TimeBaseIP`（如 `TIM6`）与 `FREERTOS`，自动生成 `hal_timebase_tim.c` |
| FreeRTOS 内核与任务列表 | **提示手工接入** | 建议作为独立 CMake 第三方库管理，不混入生成代码 |
| MPU / PLL2-3 / OCTOSPI / USB / ETH | **提示手工接入** | 保持在用户板级胶水代码（如 `board_pre_init()`）中显式维护 |
