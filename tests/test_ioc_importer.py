"""Tests for CubeMX .ioc parser and importer."""

import os
import tomllib
from pathlib import Path

import pytest

from stm32cube_cli.chip_db import (
    ChipDmaChannel,
    ChipInfo,
    MemoryRegion,
    PeripheralDmaOption,
    PeripheralInfo,
    PinMuxOption,
)
from stm32cube_cli.config import Stm32Config
from stm32cube_cli.ioc_importer import import_ioc, parse_ioc_file


def _synthetic_chip() -> ChipInfo:
    return ChipInfo(
        name="STM32H723VG",
        family="STM32H7",
        line="STM32H723/733",
        core_name="cm7",
        memory_regions=[
            MemoryRegion("FLASH", "flash", 0x08000000, 1048576),
            MemoryRegion("DTCM", "ram", 0x20000000, 131072),
            MemoryRegion("AXISRAM", "ram", 0x24000000, 327680),
        ],
        dma_channels=[
            ChipDmaChannel("DMA1_CH4", "DMA1", 4, "DMAMUX1"),
        ],
        peripherals={
            "USART3": PeripheralInfo(
                name="USART3",
                address=0x40004800,
                kind="usart",
                version="v4",
                block="USART",
                pins=[
                    PinMuxOption("PD8", "TX", 7),
                    PinMuxOption("PD9", "RX", 7),
                    PinMuxOption("PB14", "DE", 7),
                ],
                interrupts={"GLOBAL": "USART3"},
                rcc={"enable": {"field": "USART3EN"}},
            ),
            "UART5": PeripheralInfo(
                name="UART5",
                address=0x40005000,
                kind="usart",
                version="v4",
                block="USART",
                pins=[PinMuxOption("PD2", "RX", 8)],
                interrupts={"GLOBAL": "UART5"},
                rcc={"enable": {"field": "UART5EN"}},
                dma_options=[PeripheralDmaOption("RX", dmamux="DMAMUX1", request=65)],
            ),
            "TIM3": PeripheralInfo(
                name="TIM3",
                address=0x40000400,
                kind="timer",
                version="v1",
                block="TIM_GP16",
                pins=[PinMuxOption("PB1", "CH4", 2)],
                interrupts={"UP": "TIM3"},
                rcc={"enable": {"field": "TIM3EN"}},
            ),
            "TIM6": PeripheralInfo(
                name="TIM6",
                address=0x40001000,
                kind="timer",
                version="v1",
                block="TIM_BASIC",
                interrupts={"UP": "TIM6_DAC"},
                rcc={"bus_clock": "PCLK1", "enable": {"field": "TIM6EN"}},
            ),
            "FDCAN1": PeripheralInfo(
                name="FDCAN1",
                address=0x4000A000,
                kind="can",
                version="fdcan_v1",
                block="FDCAN",
                pins=[PinMuxOption("PD1", "TX", 9), PinMuxOption("PD0", "RX", 9)],
                interrupts={"IT0": "FDCAN1_IT0"},
                rcc={"enable": {"field": "FDCANEN"}},
            ),
            "SPI2": PeripheralInfo(
                name="SPI2",
                address=0x40003800,
                kind="spi",
                version="v3",
                block="SPI",
                pins=[PinMuxOption("PB13", "SCK", 5)],
                interrupts={"GLOBAL": "SPI2"},
                rcc={"enable": {"field": "SPI2EN"}},
            ),
            "I2C1": PeripheralInfo(
                name="I2C1",
                address=0x40005400,
                kind="i2c",
                version="v2",
                block="I2C",
                pins=[PinMuxOption("PB6", "SCL", 4), PinMuxOption("PB7", "SDA", 4)],
                interrupts={"EV": "I2C1_EV", "ER": "I2C1_ER"},
                rcc={"enable": {"field": "I2C1EN"}},
            ),
        },
        interrupts={
            "UART5": 53,
            "TIM3": 29,
            "TIM6_DAC": 54,
            "FDCAN1_IT0": 19,
            "SPI2": 36,
            "I2C1_EV": 31,
            "I2C1_ER": 32,
            "EXTI15_10": 40,
        },
    )


def test_import_synthetic_ioc(tmp_path: Path) -> None:
    ioc = tmp_path / "demo.ioc"
    ioc.write_text(
        r"""#MicroXplorer Configuration settings
Mcu.Name=STM32H723VGTx
Mcu.IP0=CORTEX_M7
Mcu.IP1=DMA
Mcu.IP2=FDCAN1
Mcu.IP3=FREERTOS
Mcu.IP4=NVIC
Mcu.IP5=RCC
Mcu.IP6=TIM3
Mcu.IP7=UART5
Mcu.IP8=USART3
Mcu.IP9=SPI2
Mcu.IP10=I2C1
Mcu.IPNb=11
ProjectManager.ProjectName=robot_ctrl
ProjectManager.HeapSize=0x2000
ProjectManager.StackSize=0x4000
RCC.HSE_VALUE=24000000
RCC.PLLSourceVirtual=RCC_PLLSOURCE_HSE
RCC.SYSCLKFreq_VALUE=480000000
NVIC.TimeBase=TIM6_DAC_IRQn
NVIC.TimeBaseIP=TIM6
NVIC.TIM6_DAC_IRQn=true\:15\:0\:false\:false
NVIC.UART5_IRQn=true\:5\:0\:true\:false
NVIC.TIM3_IRQn=true\:4\:0\:false\:false
NVIC.FDCAN1_IT0_IRQn=true\:6\:0\:false\:false
NVIC.SPI2_IRQn=true\:2\:0\:false\:false
NVIC.I2C1_EV_IRQn=true\:7\:0\:false\:false
NVIC.I2C1_ER_IRQn=true\:3\:0\:false\:false
NVIC.EXTI15_10_IRQn=true\:1\:0\:false\:false
NVIC.DMA1_Stream4_IRQn=true\:5\:0\:false\:false
PC13.Signal=GPIO_EXTI13
PC13.GPIO_Label=BTN_USER
PC13.GPIO_ModeDefaultEXTI=GPIO_MODE_IT_FALLING
PC14-OSC32_IN.Signal=GPIO_Output
PC14-OSC32_IN.GPIO_Label=LED_STAT
PC14-OSC32_IN.PinState=GPIO_PIN_SET
PD2.Signal=UART5_RX
PD8.Signal=USART3_TX
PD9.Signal=USART3_RX
PB14.Signal=USART3_DE
PB13.Signal=SPI2_SCK
PB6.Signal=I2C1_SCL
PB7.Signal=I2C1_SDA
USART3.BaudRate=1000000
NVIC.USART3_IRQn=true\:5\:0\:true\:false
PB1.Signal=S_TIM3_CH4
PD0.Signal=FDCAN1_RX
PD1.Signal=FDCAN1_TX
UART5.BaudRate=100000
UART5.Mode=MODE_RX
UART5.WordLength=WORDLENGTH_9B
UART5.Parity=PARITY_EVEN
UART5.StopBits=UART_STOPBITS_2
TIM3.Prescaler=240-1
TIM3.Period=10000-1
FDCAN1.CalculateBaudRateNominal=1000000
FDCAN1.NominalPrescaler=3
FDCAN1.NominalTimeSeg1=29
FDCAN1.NominalTimeSeg2=10
FDCAN1.NominalSyncJumpWidth=10
Dma.RequestsNb=1
Dma.Request0=UART5_RX
Dma.UART5_RX.0.Instance=DMA1_Stream4
Dma.UART5_RX.0.Mode=DMA_CIRCULAR
Dma.UART5_RX.0.Priority=DMA_PRIORITY_HIGH
Dma.UART5_RX.0.FIFOMode=DMA_FIFOMODE_DISABLE
""",
        encoding="utf-8",
    )

    props = parse_ioc_file(ioc)
    assert props["NVIC.TIM6_DAC_IRQn"].startswith("true:15:")

    res = import_ioc(ioc, chip_override=_synthetic_chip())
    cfg = res.config
    assert cfg.project.name == "robot_ctrl"
    assert cfg.clock.hse_hz == 24_000_000
    assert cfg.clock.sysclk_hz == 480_000_000
    assert cfg.hal.timebase == "TIM6"
    assert cfg.hal.rtos == "freertos"
    assert cfg.build.heap_size == 0x2000
    assert cfg.peripherals.gpio["led_stat"].pin == "PC14"
    assert cfg.peripherals.gpio["led_stat"].initial == "high"
    assert cfg.peripherals.uart["UART5"].mode == "rx"
    assert cfg.peripherals.uart["UART5"].word_length == 9
    assert cfg.peripherals.uart["UART5"].dma is not None
    assert cfg.peripherals.uart["UART5"].dma.rx is not None
    assert cfg.peripherals.uart["UART5"].dma.rx.stream == "DMA1_STREAM4"
    assert cfg.peripherals.uart["USART3"].rs485_de == "PB14"
    assert cfg.peripherals.tim["TIM3"].prescaler == 239
    assert cfg.peripherals.tim["TIM3"].period == 9999
    assert cfg.peripherals.tim["TIM3"].channels[4] == "PB1"
    assert cfg.peripherals.can["FDCAN1"].prescaler == 3
    assert cfg.peripherals.gpio["btn_user"].irq_priority == 1
    assert cfg.peripherals.spi["SPI2"].irq_priority == 2
    assert cfg.peripherals.i2c["I2C1"].irq_priority == 3
    assert cfg.peripherals.tim["TIM3"].irq_priority == 4
    assert cfg.peripherals.can["FDCAN1"].irq_priority == 6

    reparsed = Stm32Config.model_validate(tomllib.loads(res.toml_text))
    assert reparsed.peripherals.gpio["btn_user"].irq_priority == 1
    assert reparsed.peripherals.spi["SPI2"].irq_priority == 2
    assert reparsed.peripherals.i2c["I2C1"].irq_priority == 3
    assert reparsed.peripherals.tim["TIM3"].irq_priority == 4
    assert reparsed.peripherals.can["FDCAN1"].irq_priority == 6

    assert any("FreeRTOS" in w for w in res.warnings)
    assert any("CORTEX_M7" in w for w in res.warnings)
    assert any("FDCAN1 manual timing" in w and "-33.33%" in w for w in res.warnings)


def test_import_external_ioc_via_env() -> None:
    env_ioc = os.environ.get("STM32CUBE_CLI_TEST_IOC")
    if not env_ioc:
        pytest.skip("Set STM32CUBE_CLI_TEST_IOC to verify an external .ioc file")
    ioc_path = Path(env_ioc)
    assert ioc_path.is_file(), f"STM32CUBE_CLI_TEST_IOC not found: {ioc_path}"

    res = import_ioc(ioc_path)
    assert res.summary["mcu"]
    assert res.toml_text.strip()
