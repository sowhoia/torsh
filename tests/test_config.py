"""Config: TOML roundtrip, coercion, dotted keys, legacy migration."""

from __future__ import annotations

from pathlib import Path

import pytest

from torsh import config as cfg
from torsh import paths


def test_defaults_written_on_first_load(isolated_home):
    config = cfg.load()
    assert paths.config_file().exists()
    assert config.network.dht is True
    assert config.limits.download == 0
    assert config.downloads.resolved_dir().name == "torsh"


def test_roundtrip_preserves_values():
    config = cfg.load()
    config.limits.download = 2 * 1024**2
    config.ui.refresh_hz = 2.0
    config.downloads.sequential = True
    cfg.save(config)

    loaded = cfg.load()
    assert loaded.limits.download == 2 * 1024**2
    assert loaded.ui.refresh_hz == 2.0
    assert loaded.downloads.sequential is True


def test_corrupted_file_falls_back_to_defaults():
    paths.config_file().parent.mkdir(parents=True, exist_ok=True)
    paths.config_file().write_text("not [valid toml ===", encoding="utf-8")
    config = cfg.load()
    assert config.network.dht is True


def test_human_rates_accepted_in_file():
    paths.config_file().parent.mkdir(parents=True, exist_ok=True)
    paths.config_file().write_text('[limits]\ndownload = "2M"\n', encoding="utf-8")
    config = cfg.load()
    assert config.limits.download == 2 * 1024**2


def test_out_of_range_values_clamped():
    paths.config_file().parent.mkdir(parents=True, exist_ok=True)
    paths.config_file().write_text("[network]\nport = 99999\n[ui]\nrefresh_hz = 500\n", encoding="utf-8")
    config = cfg.load()
    assert config.network.port == 65535
    assert config.ui.refresh_hz == 10.0


def test_nonsense_ui_settings_are_repaired(isolated_home):
    """A hand-edited sort key must be fixed here, not silently ignored by
    each frontend while `config list` keeps advertising it."""
    paths.config_file().parent.mkdir(parents=True, exist_ok=True)
    paths.config_file().write_text('[ui]\nsort = "colour"\nstatus_filter = "sideways"\n', encoding="utf-8")
    config = cfg.load()
    assert config.ui.sort == "added"
    assert config.ui.status_filter == "all"

    # A descending marker on a real column is still legitimate.
    config.ui.sort = "-down"
    cfg.save(config)
    assert cfg.load().ui.sort == "-down"


def test_parse_error_names_the_problem(isolated_home):
    assert cfg.parse_error() is None  # no file yet
    cfg.load()
    assert cfg.parse_error() is None  # freshly written defaults

    paths.config_file().write_text("not [valid toml ===", encoding="utf-8")
    problem = cfg.parse_error()
    assert problem and "line" in problem.lower()


def test_saved_config_is_private(isolated_home):
    import stat

    cfg.load()
    assert stat.S_IMODE(paths.config_file().stat().st_mode) == 0o600


def test_env_overrides(monkeypatch, tmp_path):
    monkeypatch.setenv("TORSH_DOWNLOAD_DIR", str(tmp_path / "dl"))
    monkeypatch.setenv("TORSH_PORT", "7001")
    config = cfg.load()
    assert config.downloads.resolved_dir() == tmp_path / "dl"
    assert config.network.port == 7001


def test_env_overrides_never_persisted(monkeypatch, tmp_path):
    """A one-off TORSH_* override must not be baked into config.toml."""
    monkeypatch.setenv("TORSH_DOWNLOAD_DIR", str(tmp_path / "dl"))
    monkeypatch.setenv("TORSH_PORT", "7001")

    effective = cfg.load()  # first run materialises the file
    assert effective.network.port == 7001

    on_disk = cfg.load(env=False)
    assert on_disk.network.port == 0
    assert on_disk.downloads.dir == ""

    # ...including through a load-modify-save cycle (`torsh config set`).
    on_disk.limits.download = 1024
    cfg.save(on_disk)
    saved = cfg.load(env=False)
    assert saved.limits.download == 1024
    assert saved.network.port == 0


def test_get_set_dotted_keys():
    config = cfg.load()
    assert cfg.get_key(config, "network.dht") is True

    assert cfg.set_key(config, "limits.download", "1.5M") == int(1.5 * 1024**2)
    assert cfg.set_key(config, "network.dht", "off") is False
    assert cfg.set_key(config, "ui.refresh_hz", "2") == 2.0
    assert cfg.set_key(config, "downloads.dir", "~/somewhere") == "~/somewhere"

    with pytest.raises(KeyError):
        cfg.get_key(config, "nope.nope")
    with pytest.raises(ValueError):
        cfg.set_key(config, "network.dht", "sideways")
    with pytest.raises(ValueError):
        cfg.set_key(config, "network.port", "not-a-port")
    with pytest.raises(ValueError):
        cfg.set_key(config, "limits.upload", "12 parrots")


def test_relative_download_dir_anchors_to_home():
    """A relative dir in the file must not depend on the daemon's cwd."""
    config = cfg.load()
    config.downloads.dir = "somewhere/deep"
    assert config.downloads.resolved_dir() == Path.home() / "somewhere/deep"
    config.downloads.dir = "~/explicit"
    assert config.downloads.resolved_dir() == Path.home() / "explicit"


def test_list_keys_covers_all_sections():
    config = cfg.load()
    keys = dict(cfg.list_keys(config))
    for expected in ("downloads.dir", "limits.ratio", "network.port", "daemon.autostart", "ui.sort"):
        assert expected in keys


def test_legacy_yaml_migration():
    legacy = paths.legacy_config_file()
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(
        "rpc:\n  host: localhost\npaths:\n  download_dir: /data/torrents\n",
        encoding="utf-8",
    )
    config = cfg.load()
    assert config.downloads.resolved_dir() == Path("/data/torrents")


def test_legacy_yaml_migration_strips_comments_and_keeps_quoted_hash():
    legacy = paths.legacy_config_file()
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(
        "paths:\n  download_dir: /data/torrents  # inline comment\n",
        encoding="utf-8",
    )
    assert cfg.load(create=False).downloads.dir == "/data/torrents"

    legacy.write_text(
        'paths:\n  download_dir: "/data/my #1 torrents"  # trailing comment\n',
        encoding="utf-8",
    )
    assert cfg.load(create=False).downloads.dir == "/data/my #1 torrents"


def test_bool_and_nonfinite_values_in_toml_are_rejected():
    paths.config_file().parent.mkdir(parents=True, exist_ok=True)
    paths.config_file().write_text(
        "[network]\nport = true\nmax_connections = false\n"
        "[limits]\ndownload = true\nupload = false\nratio = inf\n"
        "[ui]\nrefresh_hz = nan\n"
        "[daemon]\nresume_save_minutes = inf\n",
        encoding="utf-8",
    )
    config = cfg.load()
    assert config.network.port == 0
    assert config.network.max_connections == 400
    assert config.limits.download == 0
    assert config.limits.upload == 0
    assert config.limits.ratio == 0.0
    assert config.ui.refresh_hz == 1.0
    assert config.daemon.resume_save_minutes == 3.0


def test_clamp_bounds_rates_and_nonfinite_ratio():
    from torsh._theme import MAX_RATE

    config = cfg.Config()
    config.limits.download = MAX_RATE + 500
    config.limits.upload = -100
    config.limits.ratio = float("nan")
    cfg.save(config)

    loaded = cfg.load()
    assert loaded.limits.download == MAX_RATE
    assert loaded.limits.upload == 0
    assert loaded.limits.ratio == 0.0


def test_load_create_false_and_readonly_config_dir(tmp_path, monkeypatch):
    assert not paths.config_file().exists()
    cfg.load(create=False)
    assert not paths.config_file().exists()

    ro = tmp_path / "ro_cfg"
    ro.mkdir(mode=0o500)
    monkeypatch.setenv("TORSH_CONFIG_DIR", str(ro))
    try:
        loaded = cfg.load(create=True)
        assert loaded.network.dht is True
        assert not (ro / "config.toml").exists()
    finally:
        ro.chmod(0o700)


def test_env_port_is_clamped(monkeypatch):
    monkeypatch.setenv("TORSH_PORT", "99999")
    assert cfg.load(create=False).network.port == 65535
    monkeypatch.setenv("TORSH_PORT", "-42")
    assert cfg.load(create=False).network.port == 0


def test_network_interface_roundtrips():
    config = cfg.load()
    assert config.network.interface == ""
    assert cfg.set_key(config, "network.interface", "wg0") == "wg0"
    cfg.save(config)
    assert cfg.load().network.interface == "wg0"


@pytest.mark.parametrize(
    "key,bad",
    [
        ("network.encryption", "strict"),
        ("network.port", "-1"),
        ("network.port", "70000"),
        ("network.max_connections", "10"),
        ("network.max_connections", "20000"),
        ("limits.active_downloads", "0"),
        ("limits.active_downloads", "1001"),
        ("limits.active_seeds", "0"),
        ("limits.active_seeds", "1001"),
        ("limits.ratio", "-0.5"),
        ("limits.ratio", "nan"),
        ("limits.ratio", "inf"),
        ("limits.download", "3G"),
        ("limits.upload", "3G"),
        ("ui.refresh_hz", "0.1"),
        ("ui.refresh_hz", "20"),
        ("ui.refresh_hz", "nan"),
        ("ui.sort", "colour"),
        ("ui.sort", "-colour"),
        ("ui.status_filter", "sideways"),
        ("daemon.resume_save_minutes", "0.1"),
        ("daemon.resume_save_minutes", "120"),
        ("daemon.resume_save_minutes", "inf"),
    ],
)
def test_set_key_validates_bounds_and_enums(key, bad):
    config = cfg.Config()
    before = cfg.get_key(config, key)
    with pytest.raises(ValueError):
        cfg.set_key(config, key, bad)
    assert cfg.get_key(config, key) == before


def test_update_config_serializes_concurrent_writers():
    import threading

    cfg.load()
    errors: list[BaseException] = []

    def bump_port() -> None:
        try:
            for i in range(1, 15):
                cfg.update_config(lambda c, v=i: setattr(c.network, "port", 6000 + v))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def bump_downloads() -> None:
        try:
            for i in range(1, 15):
                cfg.update_config(lambda c, v=i: setattr(c.limits, "active_downloads", v))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=bump_port)
    t2 = threading.Thread(target=bump_downloads)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert not errors
    final = cfg.load(env=False)
    assert final.network.port == 6014
    assert final.limits.active_downloads == 14


def test_update_config_refuses_to_overwrite_broken_toml(isolated_home):
    from torsh import paths

    paths.ensure_dirs()
    broken = "not valid = [toml\n"
    paths.config_file().write_text(broken, encoding="utf-8")

    with pytest.raises(ValueError, match="not valid TOML"):
        cfg.update_config(lambda c: setattr(c.limits, "download", 1024))

    assert paths.config_file().read_text(encoding="utf-8") == broken
