# `stm32cube_cli` (`stm32`) 工程规范

## 架构与分工
- `src/stm32cube_cli/`：零 STM32CubeMX 依赖的跨平台（Linux + Windows）STM32 CLI（芯片元数据校验、HAL/CMSIS 缓存、代码生成、CMake/Ninja 构建、多后端烧录与串口监视）。
- `tests/`：核心求解与生成单测（`test_chip_db.py`、`test_clock_solver.py`、`test_dma_timebase_linker.py`、`test_generator.py`、`test_ioc_importer.py`、`test_flasher_and_size.py`、`test_packs.py`）。

## 核心约束
- **生成物隔离原则**：`stm32 gen` 仅输出到目标工程的 `generated/` 目录，绝对禁止覆写用户 `src/` 业务代码。
- **跨平台兼容**：路径、子进程与串口/烧录后端调用（`probe-rs` / `pyocd` / `openocd` / `dfu-util` / UART ISP）须同时兼容 Linux 与 Windows。
- **芯片元数据边界**：引脚 AF、DMA/DMAMUX 合法性及链接段配置变更必须同步补充单测覆盖。

## 验证与提交
- 运行测试：`uv run pytest`。
- 提交信息遵循中文 Conventional Commits（如 `fix(generator): ...`、`feat(flash): ...`）。
