"""Configuration parsing and precedence."""

from __future__ import annotations

import pytest

from ytaudio.config import ConfigError, Settings, build_settings, config_path, load_config


def write_config(tmp_path, text):
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_defaults_work_without_a_config_file(tmp_path) -> None:
    values, path, warnings = load_config(str(tmp_path / "missing.toml"))
    assert values == {} and warnings == []
    settings = build_settings(values, {})
    assert settings.format == "source"
    assert settings.container == "auto"
    assert settings.embed_metadata is True


def test_config_values_are_applied(tmp_path) -> None:
    path = write_config(tmp_path, 'format = "mp3"\nbitrate = "192k"\nembed_thumbnail = true\n')
    values, _, _ = load_config(str(path))
    settings = build_settings(values, {})
    assert (settings.format, settings.bitrate, settings.embed_thumbnail) == ("mp3", "192k", True)


def test_cli_overrides_config(tmp_path) -> None:
    path = write_config(tmp_path, 'format = "mp3"\noutput = "/tmp/from-config"\n')
    values, _, _ = load_config(str(path))
    settings = build_settings(values, {"format": "flac", "output": None})
    assert settings.format == "flac"
    assert settings.output == "/tmp/from-config"  # None never overrides


def test_documented_aliases_are_accepted(tmp_path) -> None:
    path = write_config(tmp_path, 'default_format = "opus"\ndefault_output = "/tmp/x"\nretry_count = 3\n')
    values, _, warnings = load_config(str(path))
    settings = build_settings(values, {})
    assert (settings.format, settings.output, settings.retries) == ("opus", "/tmp/x", 3)
    assert warnings == []


def test_ytaudio_section_is_supported(tmp_path) -> None:
    path = write_config(tmp_path, '[ytaudio]\nformat = "m4a"\n')
    values, _, _ = load_config(str(path))
    assert build_settings(values, {}).format == "m4a"


def test_unknown_keys_warn_but_do_not_fail(tmp_path) -> None:
    path = write_config(tmp_path, 'nonsense = 1\nformat = "opus"\n')
    values, _, warnings = load_config(str(path))
    assert build_settings(values, {}).format == "opus"
    assert any("nonsense" in w for w in warnings)


def test_malformed_toml_raises_a_clear_error(tmp_path) -> None:
    path = write_config(tmp_path, "this is = = not toml")
    with pytest.raises(ConfigError):
        load_config(str(path))


def test_invalid_format_is_rejected() -> None:
    with pytest.raises(ConfigError):
        build_settings({"format": "aiff"}, {})


def test_invalid_container_is_rejected() -> None:
    with pytest.raises(ConfigError):
        build_settings({"container": "nope"}, {})


def test_numeric_settings_are_clamped() -> None:
    settings = build_settings({"concurrent_fragments": 999, "retries": -5, "socket_timeout": 1}, {})
    assert settings.concurrent_fragments == 16
    assert settings.retries == 0
    assert settings.socket_timeout == 5


def test_tilde_in_output_is_expanded() -> None:
    settings = build_settings({"output": "~/Music/x"}, {})
    assert not settings.output.startswith("~")


def test_config_path_respects_env(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("YTAUDIO_CONFIG", str(tmp_path / "c.toml"))
    assert config_path() == tmp_path / "c.toml"
    monkeypatch.delenv("YTAUDIO_CONFIG")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert config_path() == tmp_path / "ytaudio" / "config.toml"


def test_sample_config_is_valid_and_loadable(tmp_path) -> None:
    from ytaudio.config import SAMPLE_CONFIG

    path = write_config(tmp_path, SAMPLE_CONFIG)
    values, _, warnings = load_config(str(path))
    assert warnings == []
    build_settings(values, {})
