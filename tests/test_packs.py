"""Tests for ST HAL/CMSIS pack macro matching and source filtering."""

from pathlib import Path

from stm32cube_cli import packs as packs_mod
from stm32cube_cli.packs import _download_repo, match_device_macro, parse_device_macros


def test_match_device_macros() -> None:
    h7_macros = ["STM32H743xx", "STM32H723xx", "STM32H750xx"]
    assert match_device_macro("STM32H723ZG", h7_macros) == "STM32H723xx"

    f4_macros = ["STM32F405xx", "STM32F407xx", "STM32F429xx"]
    assert match_device_macro("STM32F407VG", f4_macros) == "STM32F407xx"

    f1_macros = ["STM32F103x6", "STM32F103xB", "STM32F103xE", "STM32F103xG"]
    assert match_device_macro("STM32F103C8", f1_macros) == "STM32F103xB"
    assert match_device_macro("STM32F103ZE", f1_macros) == "STM32F103xE"


def test_parse_device_macros_from_header(tmp_path: Path) -> None:
    hdr = tmp_path / "stm32h7xx.h"
    hdr.write_text(
        """
#if defined(STM32H743xx)
#elif defined(STM32H723xx)
#elif defined(STM32H750xx)
#endif
""",
        encoding="utf-8",
    )
    assert parse_device_macros(hdr) == ["STM32H743xx", "STM32H723xx", "STM32H750xx"]


def test_download_repo_prefers_highest_cached_tag_offline(tmp_path: Path, monkeypatch) -> None:
    repo = "stm32h7xx-hal-driver"
    for ver in ("v1.9.0", "v1.11.7"):
        d = tmp_path / repo / ver
        d.mkdir(parents=True)
        (d / "marker.txt").write_text(ver, encoding="utf-8")

    monkeypatch.setattr(packs_mod, "get_packs_cache_dir", lambda: tmp_path)

    def _no_network(_repo: str) -> str:
        raise AssertionError("resolve_latest_tag should not be called when cache exists")

    monkeypatch.setattr(packs_mod, "resolve_latest_tag", _no_network)
    tag, path = _download_repo(repo, version=None, refresh=False)
    assert tag == "v1.11.7"
    assert path == tmp_path / repo / "v1.11.7"
