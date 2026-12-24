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


def test_ensure_series_packs_splits_cmsis_device_version(tmp_path: Path, monkeypatch) -> None:
    calls: list[tuple[str, str | None, bool]] = []

    def _fake_dl(repo: str, version: str | None = None, refresh: bool = False, offline: bool = False):
        calls.append((repo, version, refresh))
        d = tmp_path / repo
        if repo == "cmsis-core":
            (d / "Include").mkdir(parents=True, exist_ok=True)
            (d / "Include" / "core_cm7.h").write_text("// stub", encoding="utf-8")
        elif repo.startswith("cmsis-device-"):
            (d / "Include").mkdir(parents=True, exist_ok=True)
        else:
            (d / "Inc").mkdir(parents=True, exist_ok=True)
            (d / "Src").mkdir(parents=True, exist_ok=True)
        return version or "v1.0.0", d

    monkeypatch.setattr(packs_mod, "_download_repo", _fake_dl)
    packs = packs_mod.ensure_series_packs(
        "h7",
        hal_version="v1.11.7",
        cmsis_device_version="v1.10.8",
        cmsis_version="v5.9.0_20250520",
    )
    assert calls == [
        ("cmsis-core", "v5.9.0_20250520", False),
        ("cmsis-device-h7", "v1.10.8", False),
        ("stm32h7xx-hal-driver", "v1.11.7", False),
    ]
    assert packs.cmsis_device_version == "v1.10.8"
    assert packs.hal_driver_version == "v1.11.7"

    # Incremental write_pack_lock / load_pack_lock round-trip
    lock_path, updated1 = packs_mod.write_pack_lock(tmp_path, packs)
    assert updated1 is True and lock_path == tmp_path / "stm32.lock"
    _, updated2 = packs_mod.write_pack_lock(tmp_path, packs)
    assert updated2 is False
    loaded = packs_mod.load_pack_lock(tmp_path)
    assert loaded is not None
    assert loaded.series == "h7"
    assert loaded.cmsis_core == "v5.9.0_20250520"
    assert loaded.cmsis_device == "v1.10.8"
    assert loaded.hal_driver == "v1.11.7"


def test_offline_mode_and_github_mirror_rewrite(tmp_path: Path, monkeypatch) -> None:
    import pytest
    from stm32cube_cli import paths as paths_mod

    # Mirror prefix & template rewriting
    monkeypatch.setenv("STM32CUBE_CLI_GITHUB_MIRROR", "https://ghproxy.example/")
    assert (
        paths_mod.rewrite_github_url("https://github.com/STMicroelectronics/cmsis-core.git")
        == "https://ghproxy.example/https://github.com/STMicroelectronics/cmsis-core.git"
    )
    monkeypatch.setenv("STM32CUBE_CLI_GITHUB_MIRROR", "https://mirror.example/?target={url}")
    assert (
        paths_mod.rewrite_github_url("https://raw.githubusercontent.com/a/b/c.json")
        == "https://mirror.example/?target=https://raw.githubusercontent.com/a/b/c.json"
    )
    assert paths_mod.rewrite_github_url("https://example.com/file") == "https://example.com/file"

    # Offline mode via env var
    monkeypatch.setenv("STM32CUBE_CLI_OFFLINE", "1")
    assert paths_mod.is_offline_mode(False) is True

    monkeypatch.setattr(packs_mod, "get_packs_cache_dir", lambda: tmp_path)
    with pytest.raises(RuntimeError, match="Offline mode"):
        packs_mod._download_repo("stm32f4xx-hal-driver", version=None, offline=True)
    with pytest.raises(RuntimeError, match="Offline mode"):
        packs_mod._download_repo("stm32f4xx-hal-driver", version="v1.8.6", offline=True)
