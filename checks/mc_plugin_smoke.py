"""Comprehensive verification suite for fielddeck-plugin-mc."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import sys
import tempfile
import time
from types import SimpleNamespace

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from server.manager import DISK_CACHE_TTL, McManager, McManagerError, scan_directory_usage
from server.store import InstanceStore, validate_instance_dict
from server.tmux import (
    CommandResult,
    TmuxClient,
    compute_exit_code,
    parse_signal_value,
    session_name,
    strip_ansi,
)


def assert_raises(exc_type, fn, *args, match=None, **kwargs):
    try:
        fn(*args, **kwargs)
    except exc_type as exc:
        if match and match not in str(exc):
            raise AssertionError(f'Expected {match!r} in {str(exc)!r}') from exc
        return exc
    raise AssertionError(f'Expected {exc_type.__name__} to be raised')


async def assert_raises_async(exc_type, coro, *, match=None):
    try:
        await coro
    except exc_type as exc:
        if match and match not in str(exc):
            raise AssertionError(f'Expected {match!r} in {str(exc)!r}') from exc
        return exc
    raise AssertionError(f'Expected {exc_type.__name__} to be raised')


@dataclass
class FakeSession:
    name: str
    workdir: str
    argv: list[str]
    pid: int
    remain_on_exit: bool = False
    history_limit: int = 2000
    pipe_cmd: str | None = None
    pane_dead: bool = False
    pane_dead_status: str = ''
    pane_dead_signal: str = ''
    sent_keys: list[str] = field(default_factory=list)
    stop_on_command: bool = True
    capture_lines: list[str] = field(default_factory=list)


class FakeTmuxHarness:
    """In-memory deterministic tmux emulator for cross-platform unit tests."""

    def __init__(self):
        self.sessions: dict[str, FakeSession] = {}
        self.calls: list[list[str]] = []
        self._next_pid = 10000
        self.stop_on_command_default = True
        self.on_start_hook = None

    def mark_crashed(self, session: str, *, status: int | None = None, sig: str | int | None = None) -> None:
        s = self.sessions[session]
        s.pane_dead = True
        s.pane_dead_status = '' if status is None else str(status)
        s.pane_dead_signal = '' if sig is None else str(sig)

    async def runner(self, argv: list[str]) -> CommandResult:
        self.calls.append(list(argv))
        assert argv[0] == 'tmux', argv
        cmd = argv[1]

        if cmd == 'list-sessions':
            if not self.sessions:
                return CommandResult(1, '', 'no server running on /tmp/tmux-test')
            return CommandResult(0, '\n'.join(sorted(self.sessions.keys())) + '\n', '')

        if cmd == 'list-panes':
            sess = argv[argv.index('-t') + 1]
            s = self.sessions.get(sess)
            if s is None:
                return CommandResult(1, '', f"can't find session: {sess}")
            dead_flag = '1' if s.pane_dead else '0'
            out = f'{dead_flag}|{s.pane_dead_status}|{s.pane_dead_signal}|{s.pid}\n'
            return CommandResult(0, out, '')

        if cmd == 'new-session':
            sess = argv[argv.index('-s') + 1]
            workdir = argv[argv.index('-c') + 1]
            sep = argv.index('--')
            proc_argv = argv[sep + 1:]
            if sess in self.sessions:
                return CommandResult(1, '', f'duplicate session: {sess}')
            self._next_pid += 1
            s = FakeSession(
                name=sess,
                workdir=workdir,
                argv=proc_argv,
                pid=self._next_pid,
                stop_on_command=self.stop_on_command_default,
            )
            self.sessions[sess] = s
            if callable(self.on_start_hook):
                self.on_start_hook(s)
            return CommandResult(0, '', '')

        if cmd == 'set-option':
            sess = argv[argv.index('-t') + 1]
            s = self.sessions.get(sess)
            if s is None:
                return CommandResult(1, '', f"can't find session: {sess}")
            opt, val = argv[-2], argv[-1]
            if opt == 'remain-on-exit':
                s.remain_on_exit = (val == 'on')
            elif opt == 'history-limit':
                s.history_limit = int(val)
            return CommandResult(0, '', '')

        if cmd == 'pipe-pane':
            assert '-o' not in argv, f'pipe-pane must not pass -o (toggles open pipe off): {argv}'
            sess = argv[argv.index('-t') + 1]
            s = self.sessions.get(sess)
            if s is None:
                return CommandResult(1, '', f"can't find session: {sess}")
            s.pipe_cmd = argv[-1]
            return CommandResult(0, '', '')

        if cmd == 'send-keys':
            sess = argv[argv.index('-t') + 1]
            s = self.sessions.get(sess)
            if s is None:
                return CommandResult(1, '', f"can't find session: {sess}")
            if '-l' in argv:
                sep = argv.index('--')
                s.sent_keys.append(argv[sep + 1])
            else:
                key = argv[-1]
                s.sent_keys.append(key)
                if key == 'Enter' and len(s.sent_keys) >= 2 and s.sent_keys[-2] == 'stop' and s.stop_on_command:
                    s.pane_dead = True
                    s.pane_dead_status = '0'
                    s.pane_dead_signal = ''
            return CommandResult(0, '', '')

        if cmd == 'capture-pane':
            sess = argv[argv.index('-t') + 1]
            s = self.sessions.get(sess)
            if s is None:
                return CommandResult(1, '', f"can't find session: {sess}")
            return CommandResult(0, '\n'.join(s.capture_lines) + '\n', '')

        if cmd == 'kill-session':
            sess = argv[argv.index('-t') + 1]
            if sess not in self.sessions:
                return CommandResult(1, '', f"can't find session: {sess}")
            del self.sessions[sess]
            return CommandResult(0, '', '')

        raise AssertionError(f'Unhandled tmux command: {argv}')


class FakePeer:
    def __init__(self, name: str, perms: set[str] | None = None):
        self.name = name
        self.perms = perms if perms is not None else {'mc.read', 'mc.control', 'mc.manage'}
        self.messages: list[dict] = []

    def can(self, perm: str) -> bool:
        return perm in self.perms

    async def send(self, msg: dict) -> None:
        self.messages.append(msg)


def test_store_and_helpers(tmp: Path):
    # Signal parsing & exit code calculation
    assert parse_signal_value('9') == 9
    assert parse_signal_value('KILL') == 9
    assert parse_signal_value('SIGKILL') == 9
    assert parse_signal_value('TERM') == 15
    assert parse_signal_value('SIGTERM') == 15
    assert parse_signal_value('') is None
    assert compute_exit_code(False, 0, None) is None
    assert compute_exit_code(True, 0, None) == 0
    assert compute_exit_code(True, 42, None) == 42
    assert compute_exit_code(True, 0, 9) == 137
    assert compute_exit_code(True, None, 15) == 143
    assert strip_ansi('\x1b[32m[INFO]\x1b[0m Server ready!\r\n') == '[INFO] Server ready!\n'
    # Enhanced JLine / OSC / DCS / C0-C1 / replacement / stray prompt cleaning
    assert strip_ansi('\x1b]0;Minecraft 1.21.1\x07[12:34:56 INFO]: 服务器已启动') == '[12:34:56 INFO]: 服务器已启动'
    assert strip_ansi('\x1b]8;;https://example.com\x1b\\link\x1b]8;;\x1b\\') == 'link'
    assert strip_ansi('\x1bP+q544e\x1b\\[12:34:56] [INFO]: 你好世界') == '[12:34:56] [INFO]: 你好世界'
    assert strip_ansi('\x1b[?2004h\ufffd[12:34:56] [INFO]: ok\ufffd\x1b[?2004l') == '[12:34:56] [INFO]: ok'
    assert strip_ansi('\x1b(B\x1b=中文\t保留\n换行') == '中文\t保留\n换行'
    assert strip_ansi('a\x00\x08\x0b\x0c\x0e\x1f\x7f\x80\x9b\x9fb') == 'ab'
    assert strip_ansi('x\x00\ufffdy\ufffdz') == 'xy\ufffdz'
    assert strip_ansi('\u21d2 [12:34:56] [Server thread/INFO]: Ready') == '[12:34:56] [Server thread/INFO]: Ready'
    assert strip_ansi('[12:34:56] [INFO]: msg \u21d2 [12:34:56]') == '[12:34:56] [INFO]: msg \u21d2 [12:34:56]'

    # Validation checks
    valid_dir = tmp / 'survival'
    valid_dir.mkdir()
    store_path = tmp / 'cfg' / 'mc-instances.json'
    store = InstanceStore(store_path)

    cfg = store.upsert({
        'id': 'survival_1',
        'name': '生存服',
        'workdir': str(valid_dir),
        'command': 'java -Xms2G -Xmx4G -jar "server pack.jar" nogui',
        'port': 25565,
        'autoRestart': True,
        'restartDelaySeconds': 5,
        'maxRestarts': 4,
        'stableResetSeconds': 120,
        'stopTimeoutSeconds': 20,
    })
    assert cfg.command == ('java', '-Xms2G', '-Xmx4G', '-jar', 'server pack.jar', 'nogui')
    assert 'server pack.jar' in cfg.command_text
    assert store_path.is_file()
    if os.name != 'nt':
        assert (store_path.stat().st_mode & 0o777) == 0o600

    # Reload from disk
    reloaded = InstanceStore(store_path)
    items = reloaded.load()
    assert len(items) == 1 and items[0].id == 'survival_1' and items[0].auto_restart is True

    # Invalid entries rejected
    bad_cases = [
        {'id': 'BadID', 'name': 'x', 'workdir': '/srv/mc/a', 'command': ['java']},
        {'id': '1abc', 'name': 'x', 'workdir': '/srv/mc/a', 'command': ['java']},
        {'id': 'ok', 'name': '', 'workdir': '/srv/mc/a', 'command': ['java']},
        {'id': 'ok', 'name': 'x' * 65, 'workdir': '/srv/mc/a', 'command': ['java']},
        {'id': 'ok', 'name': 'x', 'workdir': 'relative/path', 'command': ['java']},
        {'id': 'ok', 'name': 'x', 'workdir': '/srv/mc/\x00a', 'command': ['java']},
        {'id': 'ok', 'name': 'x', 'workdir': '/srv/mc/a', 'command': ''},
        {'id': 'ok', 'name': 'x', 'workdir': '/srv/mc/a', 'command': []},
        {'id': 'ok', 'name': 'x', 'workdir': '/srv/mc/a', 'command': ['java', 'bad\x00arg']},
        {'id': 'ok', 'name': 'x', 'workdir': '/srv/mc/a', 'command': ['java'], 'port': 0},
        {'id': 'ok', 'name': 'x', 'workdir': '/srv/mc/a', 'command': ['java'], 'port': 70000},
        {'id': 'ok', 'name': 'x', 'workdir': '/srv/mc/a', 'command': ['java'], 'port': True},
        {'id': 'ok', 'name': 'x', 'workdir': '/srv/mc/a', 'command': ['java'], 'autoRestart': 'yes'},
        {'id': 'ok', 'name': 'x', 'workdir': '/srv/mc/a', 'command': ['java'], 'maxRestarts': 101},
        {'id': 'ok', 'name': 'x', 'workdir': '/srv/mc/a', 'command': ['java'], 'restartDelaySeconds': -1},
        {'id': 'ok', 'name': 'x', 'workdir': '/srv/mc/a', 'command': ['java'], 'stopTimeoutSeconds': 0},
    ]
    for bad in bad_cases:
        assert_raises(ValueError, validate_instance_dict, bad)

    print('PASS: config store validation, atomic persistence, ANSI stripping, and signal exit-code math')


async def test_lifecycle_stop_kill_restart(tmp: Path):
    harness = FakeTmuxHarness()
    wd = tmp / 'mc_life'
    wd.mkdir()
    store = InstanceStore(tmp / 'life.json')
    tmux = TmuxClient(runner=harness.runner)
    peer = FakePeer('op')
    mgr = McManager(store, tmux, log_dir=tmp / 'logs', peers_provider=lambda: [peer], poll_interval=0.04, log_poll_interval=0.04)
    await mgr.startup()
    try:
        await mgr.save_instance({
            'id': 'survival',
            'name': '生存服',
            'workdir': str(wd),
            'command': ['java', '-jar', 'server.jar', 'nogui'],
            'autoRestart': True,
            'restartDelaySeconds': 0.1,
            'maxRestarts': 3,
            'stopTimeoutSeconds': 1,
        })

        # Start
        snap = await mgr.start('survival')
        assert snap['status'] == 'running' and snap['pid'] is not None
        sess = session_name('survival')
        assert harness.sessions[sess].remain_on_exit is True
        assert harness.sessions[sess].history_limit == 5000
        assert harness.sessions[sess].pipe_cmd and 'cat >> ' in harness.sessions[sess].pipe_cmd

        # Send command
        await mgr.send_command('survival', 'say hello')
        assert 'say hello' in harness.sessions[sess].sent_keys

        # Graceful stop -> manual_stop=True -> NO auto-restart
        stopped = await mgr.stop('survival')
        assert stopped['status'] == 'stopped'
        assert sess not in harness.sessions
        await asyncio.sleep(0.18)
        assert mgr.snapshot(store.get('survival'))['status'] == 'stopped'
        assert sess not in harness.sessions

        # Timeout stop: process ignores 'stop'
        harness.stop_on_command_default = False
        await mgr.start('survival')
        # Set short stopTimeoutSeconds=1 for quick test
        await assert_raises_async(McManagerError, mgr.stop('survival', force=False), match='超时')
        assert mgr.snapshot(store.get('survival'))['status'] == 'running'
        assert sess in harness.sessions

        # stop(force=True) force kills after timeout
        forced = await mgr.stop('survival', force=True)
        assert forced['status'] == 'stopped' and sess not in harness.sessions

        # Manual restart & immediate kill
        await mgr.start('survival')
        old_pid = harness.sessions[sess].pid
        restarted = await mgr.restart('survival', force=True)
        assert restarted['status'] == 'running' and restarted['pid'] != old_pid
        killed = await mgr.kill('survival')
        assert killed['status'] == 'stopped' and sess not in harness.sessions
    finally:
        await mgr.shutdown()

    print('PASS: start, command, graceful stop (no auto-restart), timeout force-kill, restart, and kill')


async def test_crash_auto_restart_state_machine(tmp: Path):
    harness = FakeTmuxHarness()
    wd = tmp / 'mc_crash'
    wd.mkdir()
    store = InstanceStore(tmp / 'crash.json')
    tmux = TmuxClient(runner=harness.runner)
    mgr = McManager(store, tmux, log_dir=tmp / 'logs_crash', poll_interval=0.03, log_poll_interval=0.03)
    await mgr.startup()
    try:
        await mgr.save_instance({
            'id': 'modpack',
            'name': '模组服',
            'workdir': str(wd),
            'command': ['java', '-jar', 'forge.jar', 'nogui'],
            'autoRestart': True,
            'restartDelaySeconds': 0.12,
            'maxRestarts': 2,
            'stableResetSeconds': 1,
        })
        sess = session_name('modpack')

        # 1) Crash with non-zero status -> restart 1/2
        await mgr.start('modpack')
        harness.mark_crashed(sess, status=1)
        await mgr.poll_once()
        s1 = mgr.snapshot(store.get('modpack'))
        assert s1['status'] == 'restarting' and s1['restartCount'] == 1 and s1['exitCode'] == 1
        assert sess not in harness.sessions  # dead session cleaned up

        # Wait for delayed restart to launch
        await asyncio.sleep(0.22)
        s1_run = mgr.snapshot(store.get('modpack'))
        assert s1_run['status'] == 'running' and s1_run['restartCount'] == 1

        # 2) Crash with SIGKILL (signal name KILL -> exitCode 137) -> restart 2/2
        harness.mark_crashed(sess, status=0, sig='KILL')
        await mgr.poll_once()
        s2 = mgr.snapshot(store.get('modpack'))
        assert s2['status'] == 'restarting' and s2['restartCount'] == 2 and s2['exitCode'] == 137

        await asyncio.sleep(0.22)
        s2_run = mgr.snapshot(store.get('modpack'))
        assert s2_run['status'] == 'running' and s2_run['restartCount'] == 2

        # 3) Crash again at limit -> transitions to crashed, does NOT restart again
        harness.mark_crashed(sess, sig=9)
        await mgr.poll_once()
        s3 = mgr.snapshot(store.get('modpack'))
        assert s3['status'] == 'crashed' and s3['restartCount'] == 2 and s3['exitCode'] == 137
        assert '连续重启上限 (2/2)' in (s3['lastError'] or '')
        await asyncio.sleep(0.2)
        assert mgr.snapshot(store.get('modpack'))['status'] == 'crashed'
        assert sess not in harness.sessions

        # 4) Manual stop during restarting delay cancels timer cleanly
        await mgr.start('modpack')
        await mgr.save_instance({
            'id': 'modpack',
            'name': '模组服',
            'workdir': str(wd),
            'command': ['java', '-jar', 'forge.jar', 'nogui'],
            'autoRestart': True,
            'restartDelaySeconds': 0.5,
            'maxRestarts': 3,
            'stableResetSeconds': 1,
        })
        harness.mark_crashed(sess, status=2)
        await mgr.poll_once()
        assert mgr.snapshot(store.get('modpack'))['status'] == 'restarting'
        await mgr.stop('modpack')
        assert mgr.snapshot(store.get('modpack'))['status'] == 'stopped'
        await asyncio.sleep(0.6)
        assert mgr.snapshot(store.get('modpack'))['status'] == 'stopped'
        assert sess not in harness.sessions

        # 5) Clean exit code 0 (e.g. /stop in-game) -> stopped, NO restart
        await mgr.start('modpack')
        harness.mark_crashed(sess, status=0)
        await mgr.poll_once()
        s_clean = mgr.snapshot(store.get('modpack'))
        assert s_clean['status'] == 'stopped' and s_clean['exitCode'] == 0

        # 6) Running past stableResetSeconds resets restartCount to 0
        await mgr.save_instance({
            'id': 'modpack',
            'name': '模组服',
            'workdir': str(wd),
            'command': ['java', '-jar', 'forge.jar', 'nogui'],
            'autoRestart': True,
            'restartDelaySeconds': 0.05,
            'maxRestarts': 3,
            'stableResetSeconds': 1,
        })
        await mgr.start('modpack')
        harness.mark_crashed(sess, status=1)
        await mgr.poll_once()
        await asyncio.sleep(0.12)
        assert mgr.snapshot(store.get('modpack'))['restartCount'] == 1
        # Simulate uptime > stableResetSeconds cleanly
        mgr._runtime('modpack').started_mono = time.monotonic() - 2.0
        await mgr.poll_once()
        assert mgr.snapshot(store.get('modpack'))['restartCount'] == 0
    finally:
        await mgr.shutdown()

    print('PASS: crash auto-restart (exit code + SIGKILL, max limit, delay cancel, clean exit 0, stable reset)')


async def test_multi_subscriber_log_isolation(tmp: Path):
    harness = FakeTmuxHarness()
    wd_a = tmp / 'inst_a'
    wd_b = tmp / 'inst_b'
    wd_a.mkdir()
    wd_b.mkdir()
    log_dir = tmp / 'logs_iso'
    store = InstanceStore(tmp / 'iso.json')
    tmux = TmuxClient(runner=harness.runner)
    mgr = McManager(store, tmux, log_dir=log_dir, poll_interval=0.05, log_poll_interval=0.03)
    await mgr.startup()
    try:
        await mgr.save_instance({'id': 'alpha', 'name': 'Alpha', 'workdir': str(wd_a), 'command': ['java', '-jar', 'a.jar']})
        await mgr.save_instance({'id': 'beta', 'name': 'Beta', 'workdir': str(wd_b), 'command': ['java', '-jar', 'b.jar']})
        await mgr.start('alpha')
        await mgr.start('beta')

        log_a = mgr.log_path('alpha')
        log_b = mgr.log_path('beta')
        log_a.write_text('\x1b[32malpha initial\x1b[0m\n', encoding='utf-8')
        log_b.write_text('beta initial\n', encoding='utf-8')

        peer1 = FakePeer('peer1')  # 2 panes watching alpha
        peer2 = FakePeer('peer2')  # 1 pane watching alpha
        peer3 = FakePeer('peer3')  # 1 pane watching beta

        r1a = await mgr.subscribe_logs(peer1, 'alpha', 'pane-1')
        r1b = await mgr.subscribe_logs(peer1, 'alpha', 'pane-2')
        r2 = await mgr.subscribe_logs(peer2, 'alpha', 'pane-a')
        r3 = await mgr.subscribe_logs(peer3, 'beta', 'pane-b')
        assert r1a['lines'] == ['alpha initial'] and r1b['lines'] == ['alpha initial']
        assert r2['lines'] == ['alpha initial'] and r3['lines'] == ['beta initial']

        with open(log_a, 'a', encoding='utf-8') as fh:
            fh.write('[INFO] alpha live 1\n[WARN] alpha live 2\n')
        with open(log_b, 'a', encoding='utf-8') as fh:
            fh.write('[INFO] beta secret 1\n')

        await asyncio.sleep(0.12)

        p1_logs = [m for m in peer1.messages if m.get('op') == 'mc.log']
        p2_logs = [m for m in peer2.messages if m.get('op') == 'mc.log']
        p3_logs = [m for m in peer3.messages if m.get('op') == 'mc.log']

        # peer1 has 2 panes on alpha, should receive lines ONCE (no duplicate WS frames) and zero beta lines
        p1_lines = [line for m in p1_logs for line in m['lines']]
        p2_lines = [line for m in p2_logs for line in m['lines']]
        p3_lines = [line for m in p3_logs for line in m['lines']]
        assert all(m['instanceId'] == 'alpha' for m in p1_logs)
        assert all(m['instanceId'] == 'alpha' for m in p2_logs)
        assert all(m['instanceId'] == 'beta' for m in p3_logs)
        assert p1_lines == ['[INFO] alpha live 1', '[WARN] alpha live 2']
        assert p2_lines == ['[INFO] alpha live 1', '[WARN] alpha live 2']
        assert p3_lines == ['[INFO] beta secret 1']

        # Unsubscribe pane-1 on peer1; pane-2 keeps subscription active
        await mgr.unsubscribe_logs(peer1, 'alpha', 'pane-1')
        # Truncate log_a (simulate fresh restart) and write new line
        log_a.write_text('after truncate\n', encoding='utf-8')
        await asyncio.sleep(0.12)
        p1_after = [line for m in peer1.messages if m.get('op') == 'mc.log' for line in m['lines']]
        assert 'after truncate' in p1_after

        # Peer disconnect cleans up subscriptions and stops tailer
        await mgr.unsubscribe_peer(peer1)
        await mgr.unsubscribe_peer(peer2)
        await mgr.unsubscribe_peer(peer3)
        assert 'alpha' not in mgr._subs and 'beta' not in mgr._subs
        assert not mgr._tail_tasks
    finally:
        await mgr.shutdown()

    print('PASS: multi-subscriber log fan-out, zero cross-talk, dedup per peer, truncation recovery, and cleanup')


async def test_disk_usage_scanner_and_op(tmp: Path):
    # 1) Direct scan_directory_usage with nested dirs & symlink ignored
    wd1 = tmp / 'disk_alpha'
    nested = wd1 / 'world' / 'region'
    nested.mkdir(parents=True)
    (wd1 / 'server.jar').write_bytes(b'a' * 100)
    (nested / 'r.0.0.mca').write_bytes(b'b' * 250)

    outside = tmp / 'outside_big.bin'
    outside.write_bytes(b'z' * 5000)
    symlink_supported = False
    try:
        (wd1 / 'link_big.bin').symlink_to(outside)
        symlink_supported = True
    except (OSError, NotImplementedError):
        pass

    total_bytes, file_count = scan_directory_usage(wd1)
    assert total_bytes == 350 and file_count == 2, (total_bytes, file_count, symlink_supported)

    # Missing directory raises FileNotFoundError
    assert_raises(FileNotFoundError, scan_directory_usage, tmp / 'no_such_dir')

    # 2) Second workdir for multi-instance scan
    wd2 = tmp / 'disk_beta'
    wd2.mkdir()
    (wd2 / 'paper.jar').write_bytes(b'c' * 400)

    harness = FakeTmuxHarness()
    store = InstanceStore(tmp / 'disk.json')
    peer = FakePeer('viewer', perms={'mc.read'})
    mgr = McManager(store, TmuxClient(runner=harness.runner), log_dir=tmp / 'logs_disk', peers_provider=lambda: [peer])
    await mgr.startup()
    try:
        await mgr.save_instance({'id': 'alpha', 'name': 'Alpha', 'workdir': str(wd1), 'command': ['java', '-jar', 'server.jar']})
        await mgr.save_instance({'id': 'beta', 'name': 'Beta', 'workdir': str(wd2), 'command': ['java', '-jar', 'paper.jar']})

        # Wait briefly for background scan triggered by save_instance()
        await asyncio.sleep(0.15)
        snaps = mgr.list_snapshots()
        by_id = {s['id']: s for s in snaps}
        assert by_id['alpha']['diskBytes'] == 350 and by_id['alpha']['diskFiles'] == 2
        assert by_id['alpha']['diskUpdatedAt'] is not None and by_id['alpha']['diskScanning'] is False
        assert by_id['beta']['diskBytes'] == 400 and by_id['beta']['diskFiles'] == 1
        assert any(m.get('op') == 'mc.status' and m.get('instance', {}).get('diskBytes') == 350 for m in peer.messages)

        # Modify file: cached non-force refresh skips rescan (TTL fresh)
        (wd1 / 'extra.dat').write_bytes(b'x' * 50)
        cached_snap = await mgr.refresh_disk_usage('alpha', force=False, ttl=DISK_CACHE_TTL)
        assert cached_snap['diskBytes'] == 350 and cached_snap['diskFiles'] == 2

        # Force refresh picks up the new file immediately
        refreshed = await mgr.refresh_disk_usage('alpha', force=True)
        assert refreshed['diskBytes'] == 400 and refreshed['diskFiles'] == 3

        # Stale cache triggers lazy non-blocking scan from list_snapshots()
        (wd1 / 'extra2.dat').write_bytes(b'y' * 20)
        mgr._runtime('alpha').disk_updated_at = time.time() - (DISK_CACHE_TTL + 5)
        lazy_snaps = mgr.list_snapshots()
        alpha_lazy = next(s for s in lazy_snaps if s['id'] == 'alpha')
        assert alpha_lazy['diskBytes'] == 400  # returns cached value immediately without blocking
        assert alpha_lazy['diskScanning'] is True
        await asyncio.sleep(0.15)
        assert mgr.snapshot(store.get('alpha'))['diskBytes'] == 420

        # Refresh all instances at once
        (wd2 / 'world.dat').write_bytes(b'w' * 100)
        all_snaps = await mgr.refresh_disk_usage(None, force=True)
        all_by_id = {s['id']: s for s in all_snaps}
        assert all_by_id['alpha']['diskBytes'] == 420
        assert all_by_id['beta']['diskBytes'] == 500 and all_by_id['beta']['diskFiles'] == 2

        # Direct op registration check (even without full Fielddeck kernel on Windows)
        registered_ops = {}
        hooks = {}

        class FakeApi:
            def __init__(self):
                self.kernel = SimpleNamespace(clients=[])

            def capability(self, *args, **kwargs):
                pass

            def operation(self, name, perm, handler, background=False):
                registered_ops[name] = (perm, handler, background)

            def on(self, event, handler):
                hooks[event] = handler

            def metadata(self, **kwargs):
                pass

        from kernel import RequestError as KernelRequestError
        import server as plugin_mod

        old_mc_cfg = os.environ.get('FIELDDECK_MC_CONFIG')
        old_mc_log = os.environ.get('FIELDDECK_MC_LOG_DIR')
        os.environ['FIELDDECK_MC_CONFIG'] = str(tmp / 'disk.json')
        os.environ['FIELDDECK_MC_LOG_DIR'] = str(tmp / 'logs_disk')
        try:
            fake_api = FakeApi()
            plugin_mod.setup(fake_api)
            assert 'mc.disk' in registered_ops
            perm, handler, bg = registered_ops['mc.disk']
            assert perm == 'mc.read' and bg is True
            await hooks['startup']()
            try:
                res_one = await handler(peer, {'instanceId': 'alpha'})
                assert res_one['instance']['id'] == 'alpha' and res_one['instance']['diskBytes'] == 420
                res_all = await handler(peer, {'force': True})
                assert {i['id'] for i in res_all['instances']} == {'alpha', 'beta'}
                err = await assert_raises_async(KernelRequestError, handler(peer, {'instanceId': ''}))
                assert err.code == 'invalid'
            finally:
                await hooks['shutdown']()
        finally:
            if old_mc_cfg is None:
                os.environ.pop('FIELDDECK_MC_CONFIG', None)
            else:
                os.environ['FIELDDECK_MC_CONFIG'] = old_mc_cfg
            if old_mc_log is None:
                os.environ.pop('FIELDDECK_MC_LOG_DIR', None)
            else:
                os.environ['FIELDDECK_MC_LOG_DIR'] = old_mc_log
    finally:
        await mgr.shutdown()

    print('PASS: scan_directory_usage, non-blocking disk cache, mc.disk op, and symlink handling')


async def test_gateway_restart_adoption(tmp: Path):
    harness = FakeTmuxHarness()
    wd = tmp / 'mc_adopt'
    wd.mkdir()
    cfg_path = tmp / 'adopt.json'
    log_dir = tmp / 'logs_adopt'

    # Manager #1 starts server, then shuts down (gateway restart)
    store1 = InstanceStore(cfg_path)
    mgr1 = McManager(store1, TmuxClient(runner=harness.runner), log_dir=log_dir, poll_interval=0.05)
    await mgr1.startup()
    await mgr1.save_instance({'id': 'world', 'name': '主世界', 'workdir': str(wd), 'command': ['java', '-jar', 'mc.jar']})
    started = await mgr1.start('world')
    pid1 = started['pid']
    await mgr1.shutdown()

    # Tmux session MUST still be alive after gateway shutdown!
    sess = session_name('world')
    assert sess in harness.sessions and not harness.sessions[sess].pane_dead

    # Manager #2 starts up and adopts the live session without restarting it
    store2 = InstanceStore(cfg_path)
    mgr2 = McManager(store2, TmuxClient(runner=harness.runner), log_dir=log_dir, poll_interval=0.05)
    await mgr2.startup()
    try:
        adopted = mgr2.snapshot(store2.get('world'))
        assert adopted['status'] == 'running'
        assert adopted['adopted'] is True
        assert adopted['pid'] == pid1
    finally:
        await mgr2.shutdown()
    assert sess in harness.sessions

    print('PASS: gateway restart adoption preserves running tmux sessions and re-attaches cleanly')


async def test_fielddeck_kernel_gateway_integration(tmp: Path):
    try:
        from aiohttp import ClientSession, DummyCookieJar
        from aiohttp.test_utils import TestServer
        from bridge import Gateway
        import identity
        from kernel import Kernel
    except ImportError as exc:
        print(f'SKIP: Fielddeck Kernel/Gateway integration (add Fielddeck server/ to PYTHONPATH): {exc}')
        return

    old_cfg = os.environ.get('FIELDDECK_MC_CONFIG')
    old_logs = os.environ.get('FIELDDECK_MC_LOG_DIR')
    os.environ['FIELDDECK_MC_CONFIG'] = str(tmp / 'gw_mc.json')
    os.environ['FIELDDECK_MC_LOG_DIR'] = str(tmp / 'gw_logs')
    try:
        identity.configure(tmp / 'identity')
        secret = secrets.token_urlsafe(24)
        for role in identity.ROLES:
            identity.create_user(role, secret, role)

        kernel = Kernel(SimpleNamespace(root=tmp))
        ordered = kernel.install_all(['mc'], extra_dirs=(PLUGIN_ROOT,))
        assert [m.id for m in ordered] == ['mc']

        gateway = Gateway(kernel)
        async with TestServer(gateway.create_app(), host='127.0.0.1') as server, ClientSession(cookie_jar=DummyCookieJar()) as client:
            url = server.make_url
            base = {'Origin': str(url('/').origin()), 'X-Fielddeck': '1'}

            async def auth(role):
                key, _, _ = await asyncio.to_thread(identity.sign_in, role, secret, False)
                return dict(base, Cookie=identity.COOKIE + '=' + key)

            admin_hdr = await auth('admin')
            operator_hdr = await auth('operator')
            viewer_hdr = await auth('viewer')

            # Unauthenticated asset rejected
            assert (await client.get(url('/plugins/mc/index.js'), headers=base)).status == 401

            # Authenticated bootstrap & external assets
            boot = await (await client.get(url('/api/bootstrap'), headers=admin_hdr)).json()
            assert boot['apiVersion'] == 2
            assert set(boot['plugins']['mc']) == {'mc.read', 'mc.control', 'mc.manage'}
            assert boot['pluginMeta']['mc']['clientEntry'] == './plugins/mc/index.js'

            v_boot = await (await client.get(url('/api/bootstrap'), headers=viewer_hdr)).json()
            assert v_boot['plugins']['mc'] == ['mc.read']
            o_boot = await (await client.get(url('/api/bootstrap'), headers=operator_hdr)).json()
            assert set(o_boot['plugins']['mc']) == {'mc.read', 'mc.control'}

            r_js = await client.get(url('/plugins/mc/index.js'), headers=viewer_hdr)
            assert r_js.status == 200 and 'mc.manager' in await r_js.text()
            r_css = await client.get(url('/plugins/mc/style.css'), headers=viewer_hdr)
            assert r_css.status == 200 and '.mc-pane' in await r_css.text()

            async def rpc(ws, msg):
                rid = msg['id']
                await ws.send_json(msg)
                while True:
                    reply = await ws.receive_json(timeout=3)
                    if reply.get('id') == rid:
                        return reply

            # Admin saves an instance
            ws_admin = await client.ws_connect(url('/ws'), headers=admin_hdr)
            hello_a = await ws_admin.receive_json(timeout=3)
            assert 'mc' in hello_a['extensions']

            mc_dir = tmp / 'srv_mc'
            mc_dir.mkdir()
            saved = await rpc(ws_admin, {
                'op': 'mc.save',
                'id': 's1',
                'instance': {
                    'id': 'survival',
                    'name': '生存服',
                    'workdir': str(mc_dir),
                    'command': 'java -Xms1G -Xmx2G -jar server.jar nogui',
                    'port': 25565,
                },
            })
            assert saved['op'] == 'mc.save' and saved['instance']['id'] == 'survival'

            # Viewer: can list, disk-scan & subscribe; forbidden on control & manage ops
            ws_viewer = await client.ws_connect(url('/ws'), headers=viewer_hdr)
            await ws_viewer.receive_json(timeout=3)
            v_list = await rpc(ws_viewer, {'op': 'mc.list', 'id': 'vl1'})
            assert v_list['op'] == 'mc.list' and len(v_list['instances']) == 1
            v_disk_one = await rpc(ws_viewer, {'op': 'mc.disk', 'id': 'vd1', 'instanceId': 'survival', 'force': True})
            assert v_disk_one['op'] == 'mc.disk' and v_disk_one['instance']['id'] == 'survival'
            assert isinstance(v_disk_one['instance']['diskBytes'], int)
            v_disk_all = await rpc(ws_viewer, {'op': 'mc.disk', 'id': 'vd2'})
            assert v_disk_all['op'] == 'mc.disk' and len(v_disk_all['instances']) == 1
            v_sub = await rpc(ws_viewer, {'op': 'mc.logs.subscribe', 'id': 'vs1', 'instanceId': 'survival', 'subId': 'p1'})
            assert v_sub['op'] == 'mc.logs.subscribe' and v_sub['instanceId'] == 'survival'
            for idx, forbidden_op in enumerate(('mc.start', 'mc.stop', 'mc.kill', 'mc.restart', 'mc.command', 'mc.save', 'mc.delete')):
                res = await rpc(ws_viewer, {'op': forbidden_op, 'id': f'vf{idx}', 'instanceId': 'survival'})
                assert res['op'] == 'error' and res['code'] == 'forbidden', (forbidden_op, res)
            await ws_viewer.close()

            # Operator: can read & control (passes RBAC), forbidden on save/delete
            ws_op = await client.ws_connect(url('/ws'), headers=operator_hdr)
            await ws_op.receive_json(timeout=3)
            for idx, forbidden_op in enumerate(('mc.save', 'mc.delete')):
                res = await rpc(ws_op, {'op': forbidden_op, 'id': f'of{idx}', 'instanceId': 'survival'})
                assert res['op'] == 'error' and res['code'] == 'forbidden', (forbidden_op, res)
            # Operator calling mc.command on stopped instance passes RBAC (gets not_running or tmux_missing, NOT forbidden)
            op_cmd = await rpc(ws_op, {'op': 'mc.command', 'id': 'oc1', 'instanceId': 'survival', 'command': 'list'})
            assert op_cmd['op'] == 'error' and op_cmd['code'] != 'forbidden', op_cmd
            await ws_op.close()

            # Admin deletes instance cleanly
            deleted = await rpc(ws_admin, {'op': 'mc.delete', 'id': 'd1', 'instanceId': 'survival'})
            assert deleted['op'] == 'mc.delete' and deleted['deletedId'] == 'survival'
            await ws_admin.close()

        print('PASS: Fielddeck Kernel + Gateway external discovery, assets, and viewer/operator/admin RBAC')
    finally:
        if old_cfg is None:
            os.environ.pop('FIELDDECK_MC_CONFIG', None)
        else:
            os.environ['FIELDDECK_MC_CONFIG'] = old_cfg
        if old_logs is None:
            os.environ.pop('FIELDDECK_MC_LOG_DIR', None)
        else:
            os.environ['FIELDDECK_MC_LOG_DIR'] = old_logs


async def test_real_tmux_if_available(tmp: Path):
    if shutil.which('tmux') is None or os.name == 'nt':
        print('SKIP: real tmux test (tmux binary not available on this platform)')
        return

    suffix = secrets.token_hex(3)
    crash_id = f'smk_c_{suffix}'
    kill_id = f'smk_k_{suffix}'
    live_id = f'smk_l_{suffix}'
    wd = tmp / 'real_mc'
    wd.mkdir()
    log_dir = tmp / 'real_logs'
    store = InstanceStore(tmp / 'real_mc.json')
    tmux = TmuxClient()
    mgr = McManager(store, tmux, log_dir=log_dir, poll_interval=0.1, log_poll_interval=0.08)
    await mgr.startup()
    try:
        # 1) Crash with exit code 42 + auto-restart limit=1 -> reaches crashed
        await mgr.save_instance({
            'id': crash_id,
            'name': 'CrashTest',
            'workdir': str(wd),
            'command': [sys.executable, '-c', 'import sys, time; print("booting", flush=True); time.sleep(0.25); sys.exit(42)'],
            'autoRestart': True,
            'restartDelaySeconds': 0.25,
            'maxRestarts': 1,
        })
        await mgr.start(crash_id)
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            snap = mgr.snapshot(store.get(crash_id))
            if snap['status'] == 'crashed':
                break
            await asyncio.sleep(0.1)
        snap = mgr.snapshot(store.get(crash_id))
        assert snap['status'] == 'crashed' and snap['exitCode'] == 42 and snap['restartCount'] == 1, snap

        # 2) Real SIGKILL -> exitCode == 137
        await mgr.save_instance({
            'id': kill_id,
            'name': 'KillTest',
            'workdir': str(wd),
            'command': [sys.executable, '-c', 'import time; print("alive", flush=True); time.sleep(30)'],
            'autoRestart': False,
        })
        started = await mgr.start(kill_id)
        assert started['status'] == 'running' and started['pid']
        await asyncio.sleep(0.25)
        os.kill(started['pid'], signal.SIGKILL)
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            snap_k = mgr.snapshot(store.get(kill_id))
            if snap_k['status'] == 'crashed':
                break
            await asyncio.sleep(0.1)
        snap_k = mgr.snapshot(store.get(kill_id))
        assert snap_k['status'] == 'crashed' and snap_k['exitCode'] == 137, snap_k

        # 3) Real pipe-pane live log streaming + graceful stop
        live_script = wd / 'live_echo.py'
        live_script.write_text(
            'import sys\n'
            'print("ready", flush=True)\n'
            'for line in sys.stdin:\n'
            '    cmd = line.strip()\n'
            '    print("ECHO:" + cmd, flush=True)\n'
            '    if cmd == "stop":\n'
            '        break\n',
            encoding='utf-8',
        )
        await mgr.save_instance({
            'id': live_id,
            'name': 'LiveTest',
            'workdir': str(wd),
            'command': [sys.executable, str(live_script)],
            'stopTimeoutSeconds': 5,
        })
        await mgr.start(live_id)
        peer = FakePeer('live-peer')
        await mgr.subscribe_logs(peer, live_id, 'pane-live')
        await asyncio.sleep(0.2)
        await mgr.send_command(live_id, 'hello_world')
        deadline = time.monotonic() + 3.0
        seen = []
        while time.monotonic() < deadline:
            seen = [line for m in peer.messages if m.get('op') == 'mc.log' for line in m['lines']]
            if any('ECHO:hello_world' in line for line in seen):
                break
            await asyncio.sleep(0.1)
        assert any('ECHO:hello_world' in line for line in seen), seen
        # Simulate gateway restart re-attaching pipe-pane to an already-piped live session:
        # pipe must stay open (pane_pipe == 1) and continue streaming subsequent output.
        await tmux.attach_pipe_pane(session_name(live_id), mgr.log_path(live_id))
        pipe_check = await tmux._run('display-message', '-p', '-t', session_name(live_id), '#{pane_pipe}')
        assert pipe_check.returncode == 0 and pipe_check.stdout.strip() == '1', pipe_check
        await mgr.send_command(live_id, 'after_reattach')
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            seen = [line for m in peer.messages if m.get('op') == 'mc.log' for line in m['lines']]
            if any('ECHO:after_reattach' in line for line in seen):
                break
            await asyncio.sleep(0.1)
        assert any('ECHO:after_reattach' in line for line in seen), seen
        stopped = await mgr.stop(live_id)
        assert stopped['status'] == 'stopped' and stopped['exitCode'] == 0
        print('PASS: real tmux remain-on-exit, exit code 42, SIGKILL 137, idempotent pipe-pane re-attach, and graceful stop')
    finally:
        await mgr.shutdown()
        for inst_id in (crash_id, kill_id, live_id):
            try:
                await tmux.kill_session(session_name(inst_id))
            except Exception:
                pass


async def main():
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        test_store_and_helpers(tmp)
        await test_lifecycle_stop_kill_restart(tmp)
        await test_crash_auto_restart_state_machine(tmp)
        await test_multi_subscriber_log_isolation(tmp)
        await test_disk_usage_scanner_and_op(tmp)
        await test_gateway_restart_adoption(tmp)
        await test_fielddeck_kernel_gateway_integration(tmp)
        await test_real_tmux_if_available(tmp)
    print('ALL MC PLUGIN SMOKE CHECKS PASSED')


if __name__ == '__main__':
    asyncio.run(main())
