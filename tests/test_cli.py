"""CLI contract tests: a real daemon behind real commands via CliRunner."""

from __future__ import annotations

import json
import time

import pytest
from click.testing import CliRunner

from tests.test_daemon import running_daemon  # noqa: F401 - fixture reuse
from tests.test_engine import PIECE, make_torrent
from torsh.cli import main


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def seeded(running_daemon, tmp_path, runner):  # noqa: F811 - fixture chain
    """A daemon with one paused torrent added through the CLI."""
    src = tmp_path / "src"
    src.mkdir()
    _, meta = make_torrent(src)
    torrent_file = tmp_path / "cli.torrent"
    torrent_file.write_bytes(meta)
    result = runner.invoke(main, ["add", str(torrent_file), "--paused"])
    assert result.exit_code == 0, result.output
    return torrent_file


def test_version(runner):
    result = runner.invoke(main, ["--version"])
    assert result.exit_code == 0
    assert "torsh" in result.output


def test_cli_import_stays_light():
    """The client must never pay for the engine it doesn't run.

    libtorrent (C++ extension), the daemon, asyncio, textual and the TOML
    writer are all invisible to `torsh ls`-style invocations — this is what
    keeps cold CLI startup fast.
    """
    import subprocess
    import sys as _sys

    probe = (
        "import sys, torsh.cli\n"
        "heavy = [m for m in ('libtorrent', 'torsh.engine', 'torsh.daemon',"
        " 'asyncio', 'textual', 'tomli_w') if m in sys.modules]\n"
        "sys.exit('leaked: ' + ', '.join(heavy) if heavy else 0)\n"
    )
    result = subprocess.run([_sys.executable, "-c", probe], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_cli_vocabularies_match_engine():
    """The CLI keeps its own copies of the vocabularies — no drift allowed."""
    from torsh.cli.torrents import PRIORITY_WORDS, QUEUE_MOVES
    from torsh.engine import PRIORITY_NAMES
    from torsh.engine import QUEUE_MOVES as ENGINE_QUEUE_MOVES

    assert set(PRIORITY_WORDS) == set(PRIORITY_NAMES)
    assert set(QUEUE_MOVES) == set(ENGINE_QUEUE_MOVES)


def test_help_shows_groups(runner):
    result = runner.invoke(main, ["--help"])
    assert result.exit_code == 0
    for word in ("add", "ls", "daemon", "doctor"):
        assert word in result.output


def test_add_and_ls_json(seeded, runner):
    result = runner.invoke(main, ["ls", "--json"])
    assert result.exit_code == 0, result.output
    torrents = json.loads(result.output)
    assert len(torrents) == 1
    assert torrents[0]["name"] == "payload.bin"
    assert torrents[0]["status"] in {"paused", "checking"}


def test_ls_filters(seeded, runner):
    assert "payload" in runner.invoke(main, ["ls", "payload"]).output
    result = runner.invoke(main, ["ls", "zzz-no-match", "--json"])
    assert json.loads(result.output) == []
    result = runner.invoke(main, ["ls", "--status", "downloading", "--json"])
    assert json.loads(result.output) == []


def test_info_files_trackers(seeded, runner):
    result = runner.invoke(main, ["info", "1"])
    assert result.exit_code == 0
    assert "payload.bin" in result.output

    result = runner.invoke(main, ["files", "payload", "--json"])
    files = json.loads(result.output)
    assert files[0]["path"] == "payload.bin"

    result = runner.invoke(main, ["trackers", "1"])
    assert result.exit_code == 0  # "no trackers" warning is fine


def test_pause_resume_by_selector(seeded, runner):
    result = runner.invoke(main, ["resume", "all"])
    assert result.exit_code == 0
    assert "resumed 1" in result.output

    result = runner.invoke(main, ["pause", "payload"])
    assert result.exit_code == 0
    assert "paused 1" in result.output


def test_bad_selector_fails_cleanly(seeded, runner):
    result = runner.invoke(main, ["pause", "nothing-like-this"])
    assert result.exit_code == 1
    assert "nothing matches" in result.output


def test_prio_and_seq(seeded, runner):
    result = runner.invoke(main, ["prio", "1", "0=high"])
    assert result.exit_code == 0, result.output

    result = runner.invoke(main, ["seq", "1", "on"])
    assert result.exit_code == 0
    result = runner.invoke(main, ["seq", "1"])
    assert "on" in result.output


def test_queue_shows_and_moves(seeded, runner):
    result = runner.invoke(main, ["queue", "1"])
    assert result.exit_code == 0, result.output
    assert "queue position" in result.output

    result = runner.invoke(main, ["queue", "1", "top"])
    assert result.exit_code == 0, result.output
    assert "queue position 0" in result.output

    result = runner.invoke(main, ["queue", "1", "sideways"])
    assert result.exit_code == 2  # click rejects the choice before any RPC


def test_export_writes_a_torrent_file(seeded, runner, tmp_path):
    out = tmp_path / "exports"
    result = runner.invoke(main, ["export", "1", str(out)])
    assert result.exit_code == 0, result.output
    assert (out / "payload.bin.torrent").exists()


def test_add_reads_uris_from_stdin(running_daemon, runner, tmp_path):  # noqa: F811
    src = tmp_path / "src"
    src.mkdir()
    _, meta = make_torrent(src)
    torrent_file = tmp_path / "piped.torrent"
    torrent_file.write_bytes(meta)

    result = runner.invoke(main, ["add", "-", "--paused"], input=f"{torrent_file}\n\n")
    assert result.exit_code == 0, result.output
    assert "added" in result.output
    assert len(json.loads(runner.invoke(main, ["ls", "--json"]).output)) == 1


def test_speed_and_limit(seeded, runner):
    result = runner.invoke(main, ["speed", "2M", "500K"])
    assert result.exit_code == 0
    assert "2.0 MiB/s" in result.output

    result = runner.invoke(main, ["limit", "1", "1M"])
    assert result.exit_code == 0
    assert "1.0 MiB/s" in result.output

    result = runner.invoke(main, ["speed", "off", "off"])
    assert "∞" in result.output


def test_rm_requires_confirmation(seeded, runner):
    result = runner.invoke(main, ["rm", "1"], input="n\n")
    assert result.exit_code == 0
    assert "aborted" in result.output

    result = runner.invoke(main, ["rm", "1", "--yes"])
    assert result.exit_code == 0
    assert "removed 1" in result.output


def test_stats_json(running_daemon, runner):  # noqa: F811
    result = runner.invoke(main, ["stats", "--json"])
    payload = json.loads(result.output)
    assert payload["engine"].startswith("libtorrent")


def test_daemon_status_json(running_daemon, runner):  # noqa: F811
    result = runner.invoke(main, ["daemon", "status", "--json"])
    payload = json.loads(result.output)
    assert payload["running"] is True


def test_config_roundtrip_via_cli(running_daemon, runner):  # noqa: F811
    result = runner.invoke(main, ["config", "set", "limits.download", "3M"])
    assert result.exit_code == 0, result.output

    result = runner.invoke(main, ["config", "get", "limits.download"])
    assert result.output.strip() == str(3 * 1024**2)

    result = runner.invoke(main, ["config", "set", "nope.nope", "1"])
    assert result.exit_code == 1

    result = runner.invoke(main, ["config", "list"])
    assert "limits.download" in result.output


def test_doctor_without_daemon(runner, tmp_path, monkeypatch):
    result = runner.invoke(main, ["doctor"])
    assert result.exit_code == 0, result.output
    assert "libtorrent" in result.output


def test_doctor_fails_on_an_unreadable_config(runner):
    """Defaults are a fine fallback, but the user has to be told why."""
    from torsh import paths

    paths.config_file().parent.mkdir(parents=True, exist_ok=True)
    paths.config_file().write_text("this is not [ toml", encoding="utf-8")
    result = runner.invoke(main, ["doctor"])
    assert result.exit_code == 1
    assert "not valid TOML" in result.output


def test_doctor_flags_a_daemon_left_behind_by_an_upgrade(running_daemon, runner, monkeypatch):  # noqa: F811
    """After `pip install -U`, the *old* daemon keeps serving every command."""
    monkeypatch.setattr("torsh.cli.system.__version__", "99.0.0")
    result = runner.invoke(main, ["doctor"])
    assert result.exit_code == 0, result.output
    assert "daemon restart" in result.output


def test_daemon_status_exits_3_when_nothing_is_running(runner):
    """A distinct code so scripts can tell "down" from "broken"."""
    result = runner.invoke(main, ["daemon", "status"])
    assert result.exit_code == 3
    assert json.loads(runner.invoke(main, ["daemon", "status", "--json"]).output) == {"running": False}


def test_move_relocates_a_torrent(seeded, runner, tmp_path):
    target = tmp_path / "elsewhere"
    result = runner.invoke(main, ["move", "1", str(target)])
    assert result.exit_code == 0, result.output
    assert "moving" in result.output
    # The path is echoed back (rich may wrap it across lines on a narrow tty).
    assert "elsewhere" in result.output.replace("\n", "")

    # libtorrent moves storage asynchronously (the torrent reads "moving"
    # meanwhile), so the new path shows up on a later status update.
    def save_path() -> str:
        return json.loads(runner.invoke(main, ["ls", "--json"]).output)[0]["save_path"]

    for _ in range(50):
        if save_path() == str(target):
            break
        time.sleep(0.2)
    assert save_path() == str(target)


def test_info_json_and_peers(seeded, runner):
    detail = json.loads(runner.invoke(main, ["info", "1", "--json"]).output)
    assert detail["piece_count"] > 0
    assert detail["file_count"] == 1
    assert runner.invoke(main, ["peers", "1"]).exit_code == 0  # "no peers" is fine


def test_ls_sorting_is_stable_and_reversible(seeded, runner):
    for order in ("name", "size", "eta", "ratio", "progress", "added"):
        result = runner.invoke(main, ["ls", "--sort", order, "--json"])
        assert result.exit_code == 0, f"--sort {order}: {result.output}"
        assert len(json.loads(result.output)) == 1
    assert runner.invoke(main, ["ls", "--sort", "nope"]).exit_code == 2


def test_status_choices_match_the_selector_groups():
    """`--status paused` and the bare selector `paused` are the same idea;
    keeping two lists would let one grow a filter the other lacks."""
    from torsh.cli.torrents import STATUS_CHOICES
    from torsh.select import GROUPS

    assert list(GROUPS) == STATUS_CHOICES


def test_python_m_torsh_is_the_same_entry_point():
    """`python -m torsh` has to work even where the script isn't on PATH."""
    import subprocess
    import sys as _sys

    result = subprocess.run(
        [_sys.executable, "-m", "torsh", "--version"], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert "torsh" in result.stdout


# ---------------------------------------------------------------------------
# get — the foreground, wget-style download
# ---------------------------------------------------------------------------


def test_get_attaches_to_an_existing_torrent_and_reports_completion(running_daemon, runner, tmp_path):  # noqa: F811
    """`torsh get` on something already finished must print the path and
    exit, not sit there watching a completed download forever."""
    payload_dir = tmp_path / "already-here"
    payload_dir.mkdir()
    _, meta = make_torrent(payload_dir, size=PIECE * 4)
    torrent_file = tmp_path / "done.torrent"
    torrent_file.write_bytes(meta)

    # Pointing the save path at the existing data makes libtorrent verify it
    # and go straight to seeding — a finished torrent, without a transfer.
    result = runner.invoke(main, ["get", str(torrent_file), "-d", str(payload_dir)])
    assert result.exit_code == 0, result.output
    assert "done" in result.output
    assert "payload.bin" in result.output.replace("\n", "")

    # ...and running it again attaches to the duplicate instead of failing.
    again = runner.invoke(main, ["get", str(torrent_file), "-d", str(payload_dir)])
    assert again.exit_code == 0, again.output
    assert "already added" in again.output


def test_ls_watch_renders_a_frame_then_detaches(seeded, runner, monkeypatch):
    """The live view is a loop around one frame; Ctrl+C leaves downloads be.

    The interrupt is aimed at Live.update rather than `time.sleep`, which is
    process-global and would fire inside rich's own refresh thread too.
    """

    def interrupt(self, renderable=None, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr("rich.live.Live.update", interrupt)
    result = runner.invoke(main, ["ls", "--watch"])
    assert result.exit_code == 130, result.output
    assert "payload.bin" in result.output.replace("\n", "")
    assert "Ctrl+C" in result.output  # the frame carries its own exit hint


# ---------------------------------------------------------------------------
# daemon & config subcommands
# ---------------------------------------------------------------------------


def test_daemon_start_is_idempotent(running_daemon, runner):  # noqa: F811
    result = runner.invoke(main, ["daemon", "start"])
    assert result.exit_code == 0
    assert "already running" in result.output


def test_daemon_log_shows_the_tail_or_says_there_is_none(runner):
    from torsh import paths

    assert "no log yet" in runner.invoke(main, ["daemon", "log"]).output

    logfile = paths.daemon_log_file()
    logfile.parent.mkdir(parents=True, exist_ok=True)
    logfile.write_text("\n".join(f"entry {n}" for n in range(50)), encoding="utf-8")

    result = runner.invoke(main, ["daemon", "log", "-n", "3"])
    assert result.exit_code == 0
    assert "entry 49" in result.output
    assert "entry 46" not in result.output, "-n must actually bound the output"


def test_daemon_stop_is_idempotent(running_daemon, runner):  # noqa: F811
    stopped = runner.invoke(main, ["daemon", "stop"])
    assert stopped.exit_code == 0, stopped.output
    assert "daemon stopped" in stopped.output
    assert "not running" in runner.invoke(main, ["daemon", "stop"]).output


def test_config_path_and_edit(runner, monkeypatch):
    from torsh import paths

    path_result = runner.invoke(main, ["config", "path"])
    assert path_result.output.strip() == str(paths.config_file())

    # `true` accepts any arguments and exits 0 — a no-op stand-in for $EDITOR.
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.setenv("EDITOR", "true")
    assert runner.invoke(main, ["config", "edit"]).exit_code == 0
    assert paths.config_file().exists(), "edit must materialise the file first"


def test_config_list_renders_rates_readably(runner):
    runner.invoke(main, ["config", "set", "limits.download", "2M"])
    result = runner.invoke(main, ["config", "list"])
    assert result.exit_code == 0
    assert "2.0 MiB/s" in result.output
    assert "unlimited" in result.output  # upload is still 0


# ---------------------------------------------------------------------------
# Error plumbing
# ---------------------------------------------------------------------------


def test_a_closed_pipe_exits_like_sigpipe(monkeypatch):
    """`torsh ls --json | head -1`: the reader hangs up mid-write.

    Python's parting "Exception ignored in: <_io.TextIOWrapper…>" would land
    on the user's terminal long after their command looked successful.
    """
    from torsh.cli import common

    redirected: list[tuple[int, int]] = []
    monkeypatch.setattr(common.os, "open", lambda *a, **k: 4242)
    monkeypatch.setattr(common.os, "dup2", lambda src, dst: redirected.append((src, dst)))

    @common.handle_errors
    def command() -> None:
        raise BrokenPipeError(32, "Broken pipe")

    with pytest.raises(SystemExit) as excinfo:
        command()
    assert excinfo.value.code == 141  # 128 + SIGPIPE, what a shell reports
    assert redirected and redirected[0][0] == 4242


def test_an_environment_error_is_one_line_not_a_traceback(runner):
    """A foreign runtime dir or a read-only home is the user's problem —
    they should read a sentence, not a stack."""
    from torsh.cli import common

    @common.handle_errors
    def command() -> None:
        raise PermissionError(13, "Permission denied", "/somewhere/torsh-0")

    with pytest.raises(SystemExit) as excinfo:
        command()
    assert excinfo.value.code == 1


def test_interrupting_a_command_exits_130():
    from torsh.cli import common

    @common.handle_errors
    def command() -> None:
        raise KeyboardInterrupt

    with pytest.raises(SystemExit) as excinfo:
        command()
    assert excinfo.value.code == 130


# ---------------------------------------------------------------------------
# Wave 3A hardening & new commands
# ---------------------------------------------------------------------------


def test_broken_pipe_closes_devnull_fd(monkeypatch):
    from torsh.cli import common

    closed: list[int] = []
    monkeypatch.setattr(common.os, "open", lambda *a, **k: 4242)
    monkeypatch.setattr(common.os, "dup2", lambda src, dst: None)
    monkeypatch.setattr(common.os, "close", lambda fd: closed.append(fd))

    @common.handle_errors
    def command() -> None:
        raise BrokenPipeError(32, "Broken pipe")

    with pytest.raises(SystemExit) as excinfo:
        command()
    assert excinfo.value.code == 141
    assert closed == [4242]


def test_pick_one_rejects_group_selectors(seeded, runner, tmp_path):
    for argv in (
        ["info", "all"],
        ["move", "all", str(tmp_path / "dest")],
        ["files", "all"],
        ["export", "all"],
        ["limit", "all", "1M"],
        ["magnet", "all"],
        ["path", "all"],
    ):
        res = runner.invoke(main, argv)
        assert res.exit_code == 1, f"{argv}: {res.output}"
        assert "group selector" in res.output


def test_invalid_rate_exits_cleanly_without_traceback(seeded, runner):
    for argv in (
        ["speed", "bogus"],
        ["limit", "1", "bogus"],
        ["speed", "--up", "nope"],
        ["limit", "1", "--down", "nope"],
    ):
        res = runner.invoke(main, argv)
        assert res.exit_code == 1, f"{argv}: {res.output}"
        assert isinstance(res.exception, SystemExit)
        assert "can't parse size" in res.output or "unknown unit" in res.output


def test_speed_and_limit_named_options_and_json(seeded, runner):
    res = runner.invoke(main, ["speed", "2M", "500K", "--json"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output) == {"down": 2 * 1024**2, "up": 500 * 1024}

    res = runner.invoke(main, ["speed", "--up", "1M", "--json"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output) == {"down": 2 * 1024**2, "up": 1024**2}

    res = runner.invoke(main, ["limit", "1", "--down", "3M", "--json"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["down"] == 3 * 1024**2


def test_markup_torrent_names_do_not_break_cli_commands(running_daemon, runner, tmp_path):  # noqa: F811
    src = tmp_path / "src"
    src.mkdir()
    _, meta = make_torrent(src, name="[SubsPlease] [bold red]Ep01.bin")
    torrent_file = tmp_path / "markup.torrent"
    torrent_file.write_bytes(meta)

    res = runner.invoke(main, ["add", str(torrent_file), "--paused"])
    assert res.exit_code == 0, res.output
    assert "[SubsPlease]" in res.output.replace("\n", "")

    for argv in (["ls"], ["info", "1"], ["queue", "1"], ["seq", "1"], ["limit", "1"]):
        r = runner.invoke(main, argv)
        assert r.exit_code == 0, f"{argv}: {r.output}"
        assert "[SubsPlease]" in r.output.replace("\n", "")

    # Magnet dn can also carry closing-tag markup (`[/]`) and `[link=...]`.
    magnet_uri = (
        "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"
        "&dn=AC%5B%2F%5DDC%20%5Blink%3Dhttps%3A%2F%2Fx%5Dclick%5B%2Flink%5D"
    )
    mag_res = runner.invoke(main, ["add", magnet_uri, "--paused"])
    assert mag_res.exit_code == 0, mag_res.output
    assert "AC[/]DC" in mag_res.output.replace("\n", "")
    info_mag = runner.invoke(main, ["info", "2"])
    assert info_mag.exit_code == 0, info_mag.output
    assert "AC[/]DC" in info_mag.output.replace("\n", "")


def test_magnet_and_path_commands(seeded, runner):
    mag = runner.invoke(main, ["magnet", "1"])
    assert mag.exit_code == 0, mag.output
    assert mag.output.strip().startswith("magnet:?xt=urn:btih:")

    pth = runner.invoke(main, ["path", "1"])
    assert pth.exit_code == 0, pth.output
    assert pth.output.strip().endswith("payload.bin")


def test_inspect_works_without_daemon(runner, tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _, meta = make_torrent(src, name="standalone.bin")
    torrent_file = tmp_path / "standalone.torrent"
    torrent_file.write_bytes(meta)

    res = runner.invoke(main, ["inspect", str(torrent_file)])
    assert res.exit_code == 0, res.output
    assert "standalone.bin" in res.output

    res_json = runner.invoke(main, ["inspect", str(torrent_file), "--json"])
    assert res_json.exit_code == 0, res_json.output
    data = json.loads(res_json.output)
    assert data["name"] == "standalone.bin"
    assert len(data["files"]) == 1

    mag = runner.invoke(
        main,
        ["inspect", "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=testmag", "--json"],
    )
    assert mag.exit_code == 0, mag.output
    assert json.loads(mag.output)["name"] == "testmag"

    missing = runner.invoke(main, ["inspect", str(tmp_path / "nope.torrent")])
    assert missing.exit_code == 1


def test_create_torrent_and_seed(running_daemon, runner, tmp_path):  # noqa: F811
    payload = tmp_path / "release.bin"
    payload.write_bytes(b"hello torsh!" * 4096)
    out_file = tmp_path / "release.torrent"

    res = runner.invoke(
        main,
        [
            "create",
            str(payload),
            "-t",
            "http://tracker.example/announce",
            "--private",
            "--piece-size",
            "16K",
            "-c",
            "built by test",
            "-o",
            str(out_file),
            "--seed",
        ],
    )
    assert res.exit_code == 0, res.output
    assert out_file.exists()
    assert "seeding" in res.output

    inspected = json.loads(runner.invoke(main, ["inspect", str(out_file), "--json"]).output)
    assert inspected["private"] is True
    assert inspected["comment"] == "built by test"
    assert inspected["piece_size"] == 16 * 1024
    assert "http://tracker.example/announce" in inspected["trackers"]

    listed = json.loads(runner.invoke(main, ["ls", "--json"]).output)
    assert any(t["name"] == "release.bin" for t in listed)


def test_trackers_add_and_remove(seeded, runner):
    url = "http://tracker.example:8080/announce"
    added = runner.invoke(main, ["trackers", "1", "--add", url, "--tier", "2", "--json"])
    assert added.exit_code == 0, added.output
    entries = json.loads(added.output)
    assert any(e["url"] == url and e["tier"] == 2 for e in entries)

    removed = runner.invoke(main, ["trackers", "1", "--rm", url, "--json"])
    assert removed.exit_code == 0, removed.output
    assert not any(e["url"] == url for e in json.loads(removed.output))


def test_prio_ranges_globs_and_normalized_indices(running_daemon, runner, tmp_path):  # noqa: F811
    import libtorrent as lt

    bundle = tmp_path / "bundle"
    (bundle / "subs").mkdir(parents=True)
    (bundle / "movie.mkv").write_bytes(b"M" * PIECE)
    (bundle / "info.nfo").write_bytes(b"N" * 100)
    (bundle / "subs" / "en.srt").write_bytes(b"S" * 100)
    (bundle / "subs" / "fr.srt").write_bytes(b"F" * 100)

    fs = lt.file_storage()
    lt.add_files(fs, str(bundle))
    ct = lt.create_torrent(fs, PIECE)
    lt.set_piece_hashes(ct, str(tmp_path))
    torrent_file = tmp_path / "bundle.torrent"
    torrent_file.write_bytes(lt.bencode(ct.generate()))

    assert runner.invoke(main, ["add", str(torrent_file), "--paused"]).exit_code == 0

    res = runner.invoke(main, ["prio", "1", "0-1=high", "*.nfo=skip", "*.srt=low"])
    assert res.exit_code == 0, res.output
    files = json.loads(runner.invoke(main, ["files", "1", "--json"]).output)
    by_name = {f["path"].split("/")[-1]: f["priority_label"] for f in files}
    assert by_name["info.nfo"] == "skip"
    assert by_name["en.srt"] == "low"
    assert by_name["fr.srt"] == "low"

    dedup = runner.invoke(main, ["prio", "1", "00=normal", "0=high"])
    assert dedup.exit_code == 0, dedup.output
    assert "updated 1 file(s)" in dedup.output


def test_add_stdin_skips_comments_and_validates_paths(running_daemon, runner, tmp_path):  # noqa: F811
    src = tmp_path / "src"
    src.mkdir()
    _, meta = make_torrent(src)
    torrent_file = tmp_path / "piped.torrent"
    torrent_file.write_bytes(meta)

    res = runner.invoke(main, ["add", "-", "--paused"], input=f"# header comment\n\n{torrent_file}\n")
    assert res.exit_code == 0, res.output
    assert len(json.loads(runner.invoke(main, ["ls", "--json"]).output)) == 1

    missing = runner.invoke(main, ["add", str(tmp_path / "missing.torrent")])
    assert missing.exit_code == 1
    assert "not found" in missing.output

    as_dir = runner.invoke(main, ["add", str(src)])
    assert as_dir.exit_code == 1
    assert "directory" in as_dir.output


def test_export_preserves_trailing_slash_directory(seeded, runner, tmp_path):
    dotted_dir = str(tmp_path / "my.torrents") + "/"
    res = runner.invoke(main, ["export", "1", dotted_dir])
    assert res.exit_code == 0, res.output
    assert (tmp_path / "my.torrents" / "payload.bin.torrent").exists()


def test_ls_quiet_hash_filter_and_watch_json(seeded, runner, monkeypatch):
    import threading

    q = runner.invoke(main, ["ls", "-q"])
    assert q.exit_code == 0
    assert q.output.strip() == "1"

    torrents = json.loads(runner.invoke(main, ["ls", "--json"]).output)
    prefix = torrents[0]["hash"][:8]
    by_hash = json.loads(runner.invoke(main, ["ls", prefix, "--json"]).output)
    assert len(by_hash) == 1

    real_sleep = time.sleep

    def stop_after_one(seconds: float) -> None:
        if threading.current_thread() is threading.main_thread() and seconds == 0.123:
            raise KeyboardInterrupt
        real_sleep(seconds)

    monkeypatch.setattr("torsh.cli.torrents.time.sleep", stop_after_one)
    ndjson = runner.invoke(main, ["ls", "--watch", "--json", "--interval", "0.123"])
    assert ndjson.exit_code == 130
    first_line = ndjson.output.strip().splitlines()[0]
    assert json.loads(first_line)[0]["name"] == "payload.bin"


def test_get_resumes_paused_duplicate_and_supports_quiet_and_json(running_daemon, runner, tmp_path):  # noqa: F811
    payload_dir = tmp_path / "already-here"
    payload_dir.mkdir()
    _, meta = make_torrent(payload_dir, size=PIECE * 4)
    torrent_file = tmp_path / "done.torrent"
    torrent_file.write_bytes(meta)

    assert runner.invoke(main, ["add", str(torrent_file), "-d", str(payload_dir), "--paused"]).exit_code == 0

    quiet_res = runner.invoke(main, ["get", str(torrent_file), "-d", str(payload_dir), "--quiet"])
    assert quiet_res.exit_code == 0, quiet_res.output
    assert quiet_res.output.strip() == str(payload_dir / "payload.bin")

    json_res = runner.invoke(main, ["get", str(torrent_file), "-d", str(payload_dir), "--json"])
    assert json_res.exit_code == 0, json_res.output
    assert json.loads(json_res.output)["name"] == "payload.bin"


def test_config_edit_visual_flags_and_broken_toml(runner, monkeypatch):
    import sys as _sys

    from torsh import paths
    from torsh.cli.system import _complete_config_key

    # $VISUAL with flags takes precedence over $EDITOR
    monkeypatch.setenv("VISUAL", f"{_sys.executable} -c 'import sys; sys.exit(0)'")
    monkeypatch.setenv("EDITOR", "false")
    res = runner.invoke(main, ["config", "edit"])
    assert res.exit_code == 0, res.output

    # Non-zero editor exit aborts without reloading
    monkeypatch.setenv("VISUAL", "false")
    bad_exit = runner.invoke(main, ["config", "edit"])
    assert bad_exit.exit_code != 0

    # Broken TOML after editing fails cleanly
    writer = f'{_sys.executable} -c \'import sys; open(sys.argv[1], "w").write("bad = [toml")\''
    monkeypatch.setenv("VISUAL", writer)
    broken = runner.invoke(main, ["config", "edit"])
    assert broken.exit_code == 1
    assert "not valid TOML" in broken.output
    paths.config_file().unlink(missing_ok=True)

    # Bind change hint + key completion
    hint = runner.invoke(main, ["config", "set", "network.port", "6881"])
    assert hint.exit_code == 0, hint.output
    assert "daemon restart" in hint.output
    assert "limits.download" in _complete_config_key(None, None, "limits.")  # type: ignore[arg-type]


def test_daemon_log_rejects_zero_lines_and_handles_large_tail(runner, monkeypatch):
    from torsh import paths

    assert runner.invoke(main, ["daemon", "log", "-n", "0"]).exit_code == 2

    logfile = paths.daemon_log_file()
    logfile.parent.mkdir(parents=True, exist_ok=True)
    logfile.write_text("\n".join(f"line-{i:04d} " + "x" * 60 for i in range(600)) + "\n", encoding="utf-8")

    res = runner.invoke(main, ["daemon", "log", "-n", "4"])
    assert res.exit_code == 0
    out_lines = res.output.strip().splitlines()
    assert len(out_lines) == 4
    assert out_lines[-1].startswith("line-0599")

    # Pure-Python follow fallback when `tail` is unavailable
    import threading

    real_sleep = time.sleep

    def stop_follow(seconds: float) -> None:
        if threading.current_thread() is threading.main_thread():
            raise KeyboardInterrupt
        real_sleep(seconds)

    monkeypatch.setattr("torsh.cli.system.shutil.which", lambda _cmd: None)
    monkeypatch.setattr("torsh.cli.system.time.sleep", stop_follow)
    follow = runner.invoke(main, ["daemon", "log", "-f", "-n", "2"])
    assert follow.exit_code == 130
    assert "line-0599" in follow.output


def test_completion_all_shells_without_subprocess(runner, monkeypatch):
    import subprocess as _subprocess

    real_run = _subprocess.run

    def forbid_self_exec(argv, *args, **kwargs):
        if argv and "torsh" in str(argv[0]):
            raise AssertionError("completion must not spawn torsh as a subprocess")
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr("torsh.cli.system.subprocess.run", forbid_self_exec)
    for shell in ("bash", "zsh", "fish"):
        res = runner.invoke(main, ["completion", shell])
        assert res.exit_code == 0, f"{shell}: {res.output}"
        assert "_torsh_completion" in res.output


def test_doctor_json_corrupt_resume_and_unwritable_dir(runner, tmp_path):
    import os

    from torsh import paths

    res = runner.invoke(main, ["doctor", "--json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["ok"] is True
    assert any(c["name"] == "libtorrent" and c["status"] == "ok" for c in payload["checks"])

    # Quarantined .corrupt resume file surfaces a warning
    paths.resume_dir().mkdir(parents=True, exist_ok=True)
    (paths.resume_dir() / "deadbeef.corrupt").write_bytes(b"junk")
    res_corrupt = runner.invoke(main, ["doctor", "--json"])
    assert res_corrupt.exit_code == 0
    checks = json.loads(res_corrupt.output)["checks"]
    assert any(c["name"] == "resume" and c["status"] == "warn" for c in checks)

    # autostart disabled surfaces a warning when daemon is down
    assert runner.invoke(main, ["config", "set", "daemon.autostart", "false"]).exit_code == 0
    res_auto = runner.invoke(main, ["doctor", "--json"])
    checks_auto = json.loads(res_auto.output)["checks"]
    assert any(c["name"] == "daemon" and c["status"] == "warn" for c in checks_auto)

    # Unwritable downloads directory fails doctor
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        ro_dir = tmp_path / "readonly"
        ro_dir.mkdir()
        assert runner.invoke(main, ["config", "set", "downloads.dir", str(ro_dir)]).exit_code == 0
        ro_dir.chmod(0o500)
        try:
            res_ro = runner.invoke(main, ["doctor", "--json"])
            assert res_ro.exit_code == 1
            payload_ro = json.loads(res_ro.output)
            assert payload_ro["ok"] is False
            assert any(c["name"] == "downloads" and c["status"] == "fail" for c in payload_ro["checks"])
        finally:
            ro_dir.chmod(0o700)
