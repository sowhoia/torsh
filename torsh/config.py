"""Typed TOML configuration.

The file lives at ``~/.config/torsh/config.toml`` and is created on first
run.  Every field can be addressed with a dotted key (``limits.download``)
through :func:`get_key`/:func:`set_key`, which powers ``torsh config``.

Design rules:

* unknown keys in the file are ignored, never fatal;
* values are clamped/coerced instead of raising, so a hand-edited config can
  not brick the app;
* rate limits are stored as bytes/second integers but accept human input
  ("2M", "500K", "off") everywhere.
"""

from __future__ import annotations

import contextlib
import math
import os
import re
import sys
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - exercised only on 3.10
    import tomli as tomllib

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

from . import atomic, log, paths
from ._theme import MAX_RATE
from .select import GROUPS, SORT_KEYS  # the one registry of sort keys / status groups
from .units import parse_size

LOG = log.get(__name__)

_MAX_REFRESH_HZ = 10.0
_ENCRYPTION_MODES = frozenset({"require", "prefer", "allow"})
_CONFIG_LOCK = threading.Lock()

_INT_BOUNDS: dict[str, tuple[int, int]] = {
    "network.port": (0, 65535),
    "network.max_connections": (16, 10_000),
    "limits.active_downloads": (1, 1000),
    "limits.active_seeds": (1, 1000),
    "limits.download": (0, MAX_RATE),
    "limits.upload": (0, MAX_RATE),
}

_FLOAT_BOUNDS: dict[str, tuple[float, float | None]] = {
    "limits.ratio": (0.0, None),
    "ui.refresh_hz": (0.2, _MAX_REFRESH_HZ),
    "daemon.resume_save_minutes": (0.5, 60.0),
}


@dataclass
class DownloadsConfig:
    dir: str = ""  # resolved lazily so the default follows $HOME in tests
    sequential: bool = False  # stream-friendly piece order for new torrents
    start_paused: bool = False

    def resolved_dir(self) -> Path:
        raw = self.dir or str(paths.default_download_dir())
        resolved = Path(raw).expanduser()
        if not resolved.is_absolute():
            # The daemon's cwd is meaningless to the user — anchor a relative
            # configured dir to their home instead of "wherever torsh started".
            resolved = Path.home() / resolved
        return resolved


@dataclass
class LimitsConfig:
    download: int = 0  # bytes/s, 0 = unlimited
    upload: int = 0
    ratio: float = 0.0  # pause seeding at this share ratio, 0 = seed forever
    active_downloads: int = 8
    active_seeds: int = 12


@dataclass
class NetworkConfig:
    port: int = 0  # listen port, 0 = pick at random
    interface: str = ""  # optional interface / IP for listen & outgoing_interfaces
    dht: bool = True
    upnp: bool = True
    natpmp: bool = True
    lsd: bool = True
    utp: bool = True
    encryption: str = "prefer"  # require | prefer | allow
    max_connections: int = 400


@dataclass
class DaemonConfig:
    autostart: bool = True  # any CLI/TUI command may spawn the daemon
    resume_save_minutes: float = 3.0


@dataclass
class UIConfig:
    refresh_hz: float = 1.0
    show_details: bool = True
    confirm_delete: bool = True
    sort: str = "added"  # column key, "-" prefix for descending
    status_filter: str = "all"


@dataclass
class Config:
    downloads: DownloadsConfig = field(default_factory=DownloadsConfig)
    limits: LimitsConfig = field(default_factory=LimitsConfig)
    network: NetworkConfig = field(default_factory=NetworkConfig)
    daemon: DaemonConfig = field(default_factory=DaemonConfig)
    ui: UIConfig = field(default_factory=UIConfig)


# ---------------------------------------------------------------------------
# Coercion helpers — the config must never crash torsh, whatever is in it.
# ---------------------------------------------------------------------------


def _coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in {"", "0", "false", "no", "off"}
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _coerce_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, float) and not math.isfinite(value):
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _coerce_float(value: Any, default: float) -> float:
    if isinstance(value, bool):
        return default
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return result if math.isfinite(result) else default


def _coerce_rate(value: Any, default: int) -> int:
    """Rate limits accept human strings in the file too."""
    if isinstance(value, bool):
        return default
    try:
        return max(0, parse_size(value))
    except (TypeError, ValueError, OverflowError):
        return default


def _coerce_field(name: str, value: Any, default: Any) -> Any:
    if name in {"download", "upload"}:
        return _coerce_rate(value, default)
    if isinstance(default, bool):
        return _coerce_bool(value, default)
    if isinstance(default, int):
        return _coerce_int(value, default)
    if isinstance(default, float):
        return _coerce_float(value, default)
    if isinstance(default, str):
        return str(value) if value is not None else default
    return value if value is not None else default


def _clamp_float(value: float, lo: float, hi: float, default: float) -> float:
    if not math.isfinite(value):
        return default
    return min(hi, max(lo, value))


def _clamp(config: Config) -> Config:
    net, lim, ui = config.network, config.limits, config.ui
    net.port = min(65535, max(0, net.port))
    if net.encryption not in _ENCRYPTION_MODES:
        net.encryption = "prefer"
    net.max_connections = min(10_000, max(16, net.max_connections))
    lim.download = min(MAX_RATE, max(0, lim.download))
    lim.upload = min(MAX_RATE, max(0, lim.upload))
    lim.active_downloads = min(1000, max(1, lim.active_downloads))
    lim.active_seeds = min(1000, max(1, lim.active_seeds))
    lim.ratio = 0.0 if not math.isfinite(lim.ratio) else max(0.0, lim.ratio)
    ui.refresh_hz = _clamp_float(ui.refresh_hz, 0.2, _MAX_REFRESH_HZ, UIConfig.refresh_hz)
    # A nonsense sort/filter is repaired here rather than in each frontend:
    # the TUI would silently ignore it, and `config list` would keep showing
    # a setting that does nothing.
    if ui.sort.lstrip("-") not in SORT_KEYS:
        ui.sort = UIConfig.sort
    if ui.status_filter not in GROUPS:
        ui.status_filter = UIConfig.status_filter
    config.daemon.resume_save_minutes = _clamp_float(
        config.daemon.resume_save_minutes, 0.5, 60.0, DaemonConfig.resume_save_minutes
    )
    return config


# ---------------------------------------------------------------------------
# Load / save
# ---------------------------------------------------------------------------


def _from_dict(data: dict[str, Any]) -> Config:
    config = Config()
    for section_field in fields(config):
        section = getattr(config, section_field.name)
        raw = data.get(section_field.name)
        if not isinstance(raw, dict):
            continue
        for f in fields(section):
            if f.name in raw:
                default = getattr(section, f.name)
                setattr(section, f.name, _coerce_field(f.name, raw[f.name], default))
    return _clamp(config)


def to_dict(config: Config) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for section_field in fields(config):
        section = getattr(config, section_field.name)
        assert is_dataclass(section)
        result[section_field.name] = {f.name: getattr(section, f.name) for f in fields(section)}
    return result


def load(*, env: bool = True, create: bool = True) -> Config:
    """Read the config file, falling back to (and optionally writing) defaults.

    ``env=False`` skips the ``TORSH_*`` overrides — required for every
    load-modify-save cycle, otherwise a per-process override would be
    baked into the file permanently.  ``create=False`` avoids writing a new
    config file on first load.
    """
    file = paths.config_file()
    data: dict[str, Any] = {}
    if file.exists():
        try:
            data = tomllib.loads(file.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            # Falling back to defaults keeps torsh usable, but doing it in
            # total silence makes a typo look like torsh forgetting settings.
            LOG.warning("ignoring unreadable config %s: %s", file, exc)
            data = {}
    else:
        legacy = _migrate_legacy_yaml()
        if legacy:
            data = legacy
    config = _from_dict(data)
    if create and not file.exists():
        try:
            save(config)  # materialise defaults before env overrides can leak in
        except OSError as exc:
            LOG.warning("could not write default config %s: %s", file, exc)
    if env:
        _apply_env_overrides(config)
        _clamp(config)
    return config


def parse_error() -> str | None:
    """Why the config file is being ignored, if it is — powers ``torsh doctor``.

    :func:`load` is deliberately forgiving, which means a typo shows up as
    "my settings reverted" rather than an error.  This is how the user gets
    told which line to fix.
    """
    file = paths.config_file()
    if not file.exists():
        return None
    try:
        tomllib.loads(file.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return str(exc)
    return None


def save(config: Config) -> None:
    import tomli_w  # deferred: the CLI read path never needs the writer

    # Atomic: `torsh config set`, the TUI persisting its sort order and the
    # daemon persisting speed limits can all land at the same moment.
    atomic.write_text(paths.config_file(), tomli_w.dumps(to_dict(_clamp(config))), follow_symlinks=True)


@contextlib.contextmanager
def _config_file_lock() -> Iterator[None]:
    lock_path = paths.config_dir() / ".config.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _CONFIG_LOCK:
        if fcntl is None:  # pragma: no cover - Windows
            yield
            return
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, atomic.PRIVATE)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def update_config(mutator: Callable[[Config], None]) -> Config:
    """Atomically load, mutate, and save the on-disk config under a lock.

    Serialises concurrent read-modify-write callers across threads and
    processes so updates to different keys never clobber one another.
    Refuses to overwrite a syntactically broken config file with defaults.
    """
    with _config_file_lock():
        broken = parse_error()
        if broken is not None:
            raise ValueError(f"config at {paths.config_file()} is not valid TOML: {broken}")
        cfg = load(env=False, create=False)
        mutator(cfg)
        save(cfg)
        return cfg


def _apply_env_overrides(config: Config) -> None:
    """A few high-value env knobs; everything else goes through the file."""
    env_dir = os.environ.get("TORSH_DOWNLOAD_DIR")
    if env_dir:
        config.downloads.dir = env_dir
    port = os.environ.get("TORSH_PORT")
    if port:
        config.network.port = _coerce_int(port, config.network.port)


def _migrate_legacy_yaml() -> dict[str, Any] | None:
    """Best-effort import of the single useful key from the 0.x YAML config.

    Pre-1.0 torsh drove an external Transmission daemon; none of those
    settings apply any more except where downloads land.  Parsed with a
    regex on purpose — not worth a YAML dependency.
    """
    legacy = paths.legacy_config_file()
    if not legacy.exists():
        return None
    try:
        text = legacy.read_text(encoding="utf-8")
    except OSError:
        return None
    match = re.search(
        r"""^\s*download_dir:\s*(?:"([^"]*)"|'([^']*)'|([^#\r\n]+?))\s*(?:#.*)?$""",
        text,
        re.MULTILINE,
    )
    if not match:
        return None
    value = next((g for g in match.groups() if g is not None), "").strip()
    if not value:
        return None
    return {"downloads": {"dir": value}}


# ---------------------------------------------------------------------------
# Dotted-key access for `torsh config get/set`
# ---------------------------------------------------------------------------


def list_keys(config: Config) -> list[tuple[str, Any]]:
    pairs: list[tuple[str, Any]] = []
    for section, values in to_dict(config).items():
        for key, value in values.items():
            pairs.append((f"{section}.{key}", value))
    return pairs


def get_key(config: Config, dotted: str) -> Any:
    section_name, _, key = dotted.partition(".")
    if not key:
        raise KeyError(dotted)
    try:
        section = getattr(config, section_name)
        if not is_dataclass(section):
            raise AttributeError
        return getattr(section, key)
    except AttributeError:
        raise KeyError(dotted) from None


def _parse_key_value(dotted: str, key: str, current: Any, raw: str) -> Any:
    if key in {"download", "upload"}:
        return parse_size(raw)  # raises ValueError with a helpful message
    if isinstance(current, bool):
        cleaned = raw.strip().lower()
        if cleaned not in {"1", "0", "true", "false", "yes", "no", "on", "off"}:
            raise ValueError(f"{dotted} expects true/false, got {raw!r}")
        return cleaned in {"1", "true", "yes", "on"}
    if isinstance(current, int):
        try:
            return int(raw)
        except ValueError:
            raise ValueError(f"{dotted} expects an integer, got {raw!r}") from None
    if isinstance(current, float):
        try:
            return float(raw)
        except ValueError:
            raise ValueError(f"{dotted} expects a number, got {raw!r}") from None
    return raw


def _validate_float_bound(dotted: str, value: float, lo: float, hi: float | None) -> None:
    if not math.isfinite(value) or value < lo or (hi is not None and value > hi):
        bound = f">= {lo}" if hi is None else f"between {lo} and {hi}"
        raise ValueError(f"{dotted} must be {bound}, got {value}")


def _validate_enum(dotted: str, value: str) -> None:
    if dotted == "network.encryption" and value not in _ENCRYPTION_MODES:
        choices = ", ".join(sorted(_ENCRYPTION_MODES))
        raise ValueError(f"{dotted} must be one of {choices}, got {value!r}")
    if dotted == "ui.sort" and value.lstrip("-") not in SORT_KEYS:
        choices = ", ".join(SORT_KEYS)
        raise ValueError(f"{dotted} must be one of {choices} (optional '-' prefix), got {value!r}")
    if dotted == "ui.status_filter" and value not in GROUPS:
        choices = ", ".join(GROUPS)
        raise ValueError(f"{dotted} must be one of {choices}, got {value!r}")


def _validate_value(dotted: str, value: Any) -> None:
    if dotted in _INT_BOUNDS:
        int_lo, int_hi = _INT_BOUNDS[dotted]
        if not (int_lo <= value <= int_hi):
            raise ValueError(f"{dotted} must be between {int_lo} and {int_hi}, got {value}")
        return
    if dotted in _FLOAT_BOUNDS:
        float_lo, float_hi = _FLOAT_BOUNDS[dotted]
        _validate_float_bound(dotted, value, float_lo, float_hi)
        return
    if isinstance(value, str):
        _validate_enum(dotted, value)


def set_key(config: Config, dotted: str, raw: str) -> Any:
    """Set a dotted key from string input, returning the coerced value.

    Unlike file loading (which is forgiving), explicit ``config set`` input
    raises :class:`ValueError` on invalid types, enums, or out-of-range values
    so the user sees what went wrong instead of getting silently clamped.
    """
    section_name, _, key = dotted.partition(".")
    current = get_key(config, dotted)  # raises KeyError for unknown keys
    section = getattr(config, section_name)

    value = _parse_key_value(dotted, key, current, raw)
    _validate_value(dotted, value)
    setattr(section, key, value)
    return getattr(section, key)
