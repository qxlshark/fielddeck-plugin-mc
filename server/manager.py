"""Runtime supervisor, crash auto-restart state machine, and multi-subscriber log fan-out."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import time
from typing import Any

from .store import InstanceConfig, InstanceStore, validate_instance_id
from .tmux import (
    MAX_LOG_BYTES,
    SESSION_PREFIX,
    SessionState,
    TmuxClient,
    TmuxError,
    default_log_dir,
    log_file_path,
    rotate_log_if_needed,
    session_name,
    strip_ansi,
)

LOG = logging.getLogger('fielddeck.mc')

ACTIVE_STATUSES = frozenset({'starting', 'running', 'stopping', 'restarting'})
MAX_TAIL_CHUNK = 256 * 1024
MAX_PARTIAL_BYTES = 8192
DISK_CACHE_TTL = 60.0


def scan_directory_usage(path: Path) -> tuple[int, int]:
    """Return (total_bytes, file_count) via an iterative scandir walk without following symlinks."""
    root = Path(path)
    if not root.is_dir():
        raise FileNotFoundError(f'工作目录不存在或不是目录: {root}')
    total_bytes = 0
    file_count = 0
    stack: list[str] = [str(root)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            st = entry.stat(follow_symlinks=False)
                            total_bytes += st.st_size
                            file_count += 1
                    except OSError:
                        continue
        except OSError:
            continue
    return total_bytes, file_count


class McManagerError(RuntimeError):
    """Error safe to convert directly into Fielddeck RequestError."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass
class InstanceRuntime:
    status: str = 'stopped'
    pid: int | None = None
    started_at: float | None = None
    started_mono: float | None = None
    exit_code: int | None = None
    restart_count: int = 0
    next_restart_at: float | None = None
    last_error: str | None = None
    manual_stop: bool = False
    adopted: bool = False
    disk_bytes: int | None = None
    disk_files: int | None = None
    disk_updated_at: float | None = None
    disk_scanning: bool = False
    disk_error: str | None = None
    restart_task: asyncio.Task | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class McManager:
    """Manages multiple tmux-hosted Minecraft server instances."""

    def __init__(
        self,
        store: InstanceStore,
        tmux: TmuxClient,
        *,
        log_dir: Path | None = None,
        peers_provider: Callable[[], Iterable[Any]] | None = None,
        poll_interval: float = 0.5,
        log_poll_interval: float = 0.15,
        check_workdir: bool = True,
    ):
        self.store = store
        self.tmux = tmux
        self.log_dir = Path(log_dir) if log_dir is not None else default_log_dir()
        self._peers_provider = peers_provider or (lambda: ())
        self.poll_interval = max(0.02, float(poll_interval))
        self.log_poll_interval = max(0.02, float(log_poll_interval))
        self.check_workdir = check_workdir

        self._runtimes: dict[str, InstanceRuntime] = {}
        self._subs: dict[str, dict[tuple[int, str], Any]] = {}
        self._tail_tasks: dict[str, asyncio.Task] = {}
        self._disk_tasks: dict[str, asyncio.Task] = {}
        self._supervisor_task: asyncio.Task | None = None
        self._stopped = False

    def _runtime(self, instance_id: str) -> InstanceRuntime:
        rt = self._runtimes.get(instance_id)
        if rt is None:
            rt = InstanceRuntime()
            self._runtimes[instance_id] = rt
        return rt

    def log_path(self, instance_id: str) -> Path:
        return log_file_path(instance_id, self.log_dir)

    def _require_config(self, instance_id: str) -> InstanceConfig:
        try:
            clean_id = validate_instance_id(instance_id)
        except ValueError as exc:
            raise McManagerError('invalid', str(exc)) from exc
        cfg = self.store.get(clean_id)
        if cfg is None:
            raise McManagerError('not_found', f'未找到实例: {clean_id}')
        return cfg

    def snapshot(self, cfg: InstanceConfig) -> dict:
        rt = self._runtime(cfg.id)
        data = cfg.to_dict()
        data.update(
            {
                'session': session_name(cfg.id),
                'status': rt.status,
                'pid': rt.pid,
                'startedAt': rt.started_at,
                'exitCode': rt.exit_code,
                'restartCount': rt.restart_count,
                'nextRestartAt': rt.next_restart_at,
                'lastError': rt.last_error,
                'adopted': rt.adopted,
                'diskBytes': rt.disk_bytes,
                'diskFiles': rt.disk_files,
                'diskUpdatedAt': rt.disk_updated_at,
                'diskScanning': rt.disk_scanning,
                'diskError': rt.disk_error,
            }
        )
        return data

    def list_snapshots(self) -> list[dict]:
        now = time.time()
        snapshots: list[dict] = []
        for cfg in self.store.list():
            rt = self._runtime(cfg.id)
            if rt.disk_updated_at is None or (now - rt.disk_updated_at) >= DISK_CACHE_TTL:
                self._schedule_disk_scan(cfg, force=False, ttl=DISK_CACHE_TTL)
            snapshots.append(self.snapshot(cfg))
        return snapshots

    def _cancel_disk_task(self, instance_id: str) -> asyncio.Task | None:
        task = self._disk_tasks.pop(instance_id, None)
        rt = self._runtimes.get(instance_id)
        if rt is not None:
            rt.disk_scanning = False
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
            return task
        return None

    def _schedule_disk_scan(
        self,
        cfg: InstanceConfig,
        *,
        force: bool = False,
        ttl: float = DISK_CACHE_TTL,
    ) -> asyncio.Task | None:
        if self._stopped:
            return None
        existing = self._disk_tasks.get(cfg.id)
        if existing is not None and not existing.done():
            return existing
        rt = self._runtime(cfg.id)
        if rt.disk_scanning:
            return existing
        if not force and rt.disk_updated_at is not None and (time.time() - rt.disk_updated_at) < ttl:
            return None
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return None
        rt.disk_scanning = True
        rt.disk_error = None
        try:
            task = asyncio.create_task(self._run_disk_scan(cfg.id, cfg.workdir))
        except Exception:
            rt.disk_scanning = False
            raise
        self._disk_tasks[cfg.id] = task
        return task

    async def _run_disk_scan(self, instance_id: str, workdir: str) -> dict | None:
        rt = self._runtime(instance_id)
        current_task = asyncio.current_task()
        cancelled = False
        try:
            total_bytes, file_count = await asyncio.to_thread(scan_directory_usage, Path(workdir))
            if self._stopped:
                return None
            cfg = self.store.get(instance_id)
            if cfg is not None and cfg.workdir == workdir and self._runtimes.get(instance_id) is rt:
                rt.disk_bytes = total_bytes
                rt.disk_files = file_count
                rt.disk_updated_at = time.time()
                rt.disk_error = None
        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception as exc:
            if not self._stopped:
                cfg = self.store.get(instance_id)
                if cfg is not None and cfg.workdir == workdir and self._runtimes.get(instance_id) is rt:
                    rt.disk_bytes = None
                    rt.disk_files = None
                    rt.disk_updated_at = time.time()
                    rt.disk_error = str(exc)
        finally:
            if self._disk_tasks.get(instance_id) is current_task:
                self._disk_tasks.pop(instance_id, None)
                rt.disk_scanning = False

        if cancelled or self._stopped:
            return None
        cfg = self.store.get(instance_id)
        if cfg is None or cfg.workdir != workdir or self._runtimes.get(instance_id) is not rt:
            return None
        snap = self.snapshot(cfg)
        await self._broadcast_status(instance=snap)
        return snap

    async def refresh_disk_usage(
        self,
        instance_id: str | None = None,
        *,
        force: bool = False,
        ttl: float = DISK_CACHE_TTL,
    ) -> dict | list[dict]:
        """Scan one or all instance workdirs asynchronously and return updated snapshot(s)."""
        if instance_id is not None:
            cfg = self._require_config(instance_id)
            task = self._schedule_disk_scan(cfg, force=force, ttl=ttl)
            if task is not None:
                await task
            return self.snapshot(cfg)

        configs = list(self.store.list())
        tasks = [
            task
            for cfg in configs
            if (task := self._schedule_disk_scan(cfg, force=force, ttl=ttl)) is not None
        ]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        return [self.snapshot(cfg) for cfg in self.store.list()]

    def metadata_summary(self) -> dict:
        configs = self.store.list()
        running = sum(1 for cfg in configs if self._runtime(cfg.id).status == 'running')
        return {
            'instanceCount': len(configs),
            'runningCount': running,
            'tmuxAvailable': self.tmux.is_available(),
        }

    async def _broadcast_status(self, *, instance: dict | None = None, deleted_id: str | None = None) -> None:
        msg: dict[str, Any] = {'op': 'mc.status'}
        if instance is not None:
            msg['instance'] = instance
        if deleted_id is not None:
            msg['deletedId'] = deleted_id

        peers = list(self._peers_provider())
        if not peers:
            return
        await asyncio.gather(*(self._safe_send(peer, msg) for peer in peers), return_exceptions=True)

    async def _safe_send(self, peer: Any, msg: dict) -> None:
        try:
            if hasattr(peer, 'can') and not peer.can('mc.read'):
                return
            await peer.send(msg)
        except Exception:
            pass

    async def startup(self) -> None:
        """Load configuration, adopt any live fd-mc-* tmux sessions, and start supervisor."""
        self._stopped = False
        configs = self.store.load()
        for cfg in configs:
            self._runtime(cfg.id)

        managed_sessions: set[str] = set()
        if self.tmux.is_available():
            try:
                managed_sessions = set(await self.tmux.list_managed_sessions(SESSION_PREFIX))
            except TmuxError as exc:
                LOG.warning('Failed to enumerate existing tmux sessions on startup: %s', exc)

        for cfg in configs:
            sess = session_name(cfg.id)
            if sess not in managed_sessions:
                continue
            rt = self._runtime(cfg.id)
            try:
                state = await self.tmux.inspect_session(sess)
            except TmuxError:
                continue
            if state is None:
                continue
            if not state.pane_dead:
                rt.status = 'running'
                rt.pid = state.pane_pid
                rt.started_at = time.time()
                rt.started_mono = time.monotonic()
                rt.manual_stop = False
                rt.adopted = True
                rt.exit_code = None
                rt.last_error = None
                try:
                    await self.tmux.attach_pipe_pane(sess, self.log_path(cfg.id))
                except TmuxError as exc:
                    LOG.warning('Failed to attach pipe-pane while adopting %s: %s', cfg.id, exc)
            else:
                rt.exit_code = state.exit_code
                rt.status = 'stopped' if state.exit_code == 0 else 'crashed'
                if state.exit_code != 0:
                    rt.last_error = f'上次运行异常退出（退出码 {state.exit_code}）'
                try:
                    await self.tmux.kill_session(sess)
                except TmuxError:
                    pass

        if self._supervisor_task is None or self._supervisor_task.done():
            self._supervisor_task = asyncio.create_task(self._supervisor_loop())

        for cfg in configs:
            self._schedule_disk_scan(cfg, force=False)

    async def shutdown(self) -> None:
        """Stop supervisor, timers, disk scanners, and log tailers WITHOUT killing running tmux sessions."""
        self._stopped = True
        tasks: list[asyncio.Task] = []

        if self._supervisor_task is not None and not self._supervisor_task.done():
            self._supervisor_task.cancel()
            tasks.append(self._supervisor_task)
        self._supervisor_task = None

        for rt in self._runtimes.values():
            if rt.restart_task is not None and not rt.restart_task.done():
                rt.restart_task.cancel()
                tasks.append(rt.restart_task)
            rt.restart_task = None

        for task in list(self._disk_tasks.values()):
            if not task.done():
                task.cancel()
                tasks.append(task)
        self._disk_tasks.clear()
        for rt in self._runtimes.values():
            rt.disk_scanning = False

        for task in self._tail_tasks.values():
            if not task.done():
                task.cancel()
                tasks.append(task)
        self._tail_tasks.clear()
        self._subs.clear()

        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def save_instance(self, raw: dict) -> dict:
        raw_id = raw.get('id') if isinstance(raw, dict) else None
        prev = self.store.get(raw_id.strip()) if isinstance(raw_id, str) else None
        old_workdir = prev.workdir if prev is not None else None
        try:
            cfg = self.store.upsert(raw)
        except ValueError as exc:
            raise McManagerError('invalid', str(exc)) from exc
        rt = self._runtime(cfg.id)
        if old_workdir is not None and old_workdir != cfg.workdir:
            self._cancel_disk_task(cfg.id)
            rt.disk_bytes = None
            rt.disk_files = None
            rt.disk_updated_at = None
            rt.disk_error = None
        self._schedule_disk_scan(cfg, force=False)
        snap = self.snapshot(cfg)
        await self._broadcast_status(instance=snap)
        return snap

    async def delete_instance(self, instance_id: str) -> str:
        cfg = self._require_config(instance_id)
        rt = self._runtime(cfg.id)
        async with rt.lock:
            if rt.status in ACTIVE_STATUSES:
                raise McManagerError('busy', '请先停止实例后再删除')
            self._cancel_restart_task_locked(rt)
            self._cancel_disk_task(cfg.id)
            self.store.delete(cfg.id)
            self._runtimes.pop(cfg.id, None)
            self._stop_tailer(cfg.id)
            self._subs.pop(cfg.id, None)
        await self._broadcast_status(deleted_id=cfg.id)
        return cfg.id

    def _cancel_restart_task_locked(self, rt: InstanceRuntime) -> None:
        task = rt.restart_task
        current = asyncio.current_task()
        if task is not None and task is not current and not task.done():
            task.cancel()
        if task is not current:
            rt.restart_task = None
        rt.next_restart_at = None

    async def start(self, instance_id: str, *, from_auto_restart: bool = False) -> dict:
        cfg = self._require_config(instance_id)
        rt = self._runtime(cfg.id)
        async with rt.lock:
            if not from_auto_restart:
                self._cancel_restart_task_locked(rt)
            else:
                rt.restart_task = None
                rt.next_restart_at = None

            if rt.status in ('running', 'starting'):
                raise McManagerError('already_running', f'实例 {cfg.name} 已在运行中')
            if rt.status == 'stopping':
                raise McManagerError('busy', f'实例 {cfg.name} 正在停止中，请稍候')

            if self.check_workdir and not Path(cfg.workdir).is_dir():
                raise McManagerError('invalid_workdir', f'工作目录不存在或不是目录: {cfg.workdir}')

            rt.manual_stop = False
            rt.status = 'starting'
            rt.last_error = None
            rt.next_restart_at = None
            rt.adopted = False
            if not from_auto_restart:
                rt.restart_count = 0
                rt.exit_code = None
            await self._broadcast_status(instance=self.snapshot(cfg))

            sess = session_name(cfg.id)
            log_file = self.log_path(cfg.id)
            try:
                state = await self.tmux.start_session(
                    sess,
                    cfg.workdir,
                    cfg.command,
                    log_file,
                    truncate_log=not from_auto_restart,
                )
            except TmuxError as exc:
                rt.status = 'crashed'
                rt.pid = None
                rt.last_error = str(exc)
                await self._broadcast_status(instance=self.snapshot(cfg))
                raise McManagerError(exc.code, str(exc)) from exc

            if state is not None and not state.pane_dead:
                rt.status = 'running'
                rt.pid = state.pane_pid
                rt.started_at = time.time()
                rt.started_mono = time.monotonic()
                snap = self.snapshot(cfg)
                await self._broadcast_status(instance=snap)
                if self._subs.get(cfg.id):
                    self._ensure_tailer(cfg.id, initial_offset=0)
                return snap

            # Process exited immediately upon launch.
            await self._handle_exit_locked(cfg, rt, state)
            return self.snapshot(cfg)

    async def stop(self, instance_id: str, *, force: bool = False) -> dict:
        cfg = self._require_config(instance_id)
        rt = self._runtime(cfg.id)
        async with rt.lock:
            rt.manual_stop = True
            self._cancel_restart_task_locked(rt)
            sess = session_name(cfg.id)

            if rt.status in ('stopped', 'crashed', 'restarting'):
                try:
                    await self.tmux.kill_session(sess)
                except TmuxError:
                    pass
                rt.status = 'stopped'
                rt.pid = None
                rt.last_error = None
                snap = self.snapshot(cfg)
                await self._broadcast_status(instance=snap)
                return snap

            rt.status = 'stopping'
            rt.last_error = None
            await self._broadcast_status(instance=self.snapshot(cfg))

            try:
                state = await self.tmux.inspect_session(sess)
            except TmuxError as exc:
                raise McManagerError(exc.code, str(exc)) from exc

            if state is not None and not state.pane_dead:
                try:
                    await self.tmux.send_line(sess, 'stop')
                except TmuxError:
                    pass

                deadline = time.monotonic() + cfg.stop_timeout_seconds
                wait_step = min(0.15, self.poll_interval)
                while True:
                    state = await self.tmux.inspect_session(sess)
                    if state is None or state.pane_dead:
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    await asyncio.sleep(min(wait_step, remaining))

                if state is not None and not state.pane_dead:
                    if force:
                        await self.tmux.kill_session(sess)
                        rt.exit_code = 137
                        rt.status = 'stopped'
                        rt.pid = None
                        rt.last_error = None
                        snap = self.snapshot(cfg)
                        await self._broadcast_status(instance=snap)
                        return snap

                    rt.status = 'running'
                    rt.last_error = f'优雅停止超时（{cfg.stop_timeout_seconds:g}s），进程仍在运行，可使用强杀'
                    await self._broadcast_status(instance=self.snapshot(cfg))
                    raise McManagerError('stop_timeout', rt.last_error)

            rt.exit_code = state.exit_code if (state is not None and state.exit_code is not None) else 0
            if state is not None:
                try:
                    await self.tmux.kill_session(sess)
                except TmuxError:
                    pass
            rt.status = 'stopped'
            rt.pid = None
            rt.last_error = None
            snap = self.snapshot(cfg)
            await self._broadcast_status(instance=snap)
            return snap

    async def kill(self, instance_id: str) -> dict:
        cfg = self._require_config(instance_id)
        rt = self._runtime(cfg.id)
        async with rt.lock:
            rt.manual_stop = True
            self._cancel_restart_task_locked(rt)
            sess = session_name(cfg.id)
            try:
                existed = await self.tmux.kill_session(sess)
            except TmuxError as exc:
                raise McManagerError(exc.code, str(exc)) from exc
            if existed:
                rt.exit_code = 137
            rt.status = 'stopped'
            rt.pid = None
            rt.last_error = None
            snap = self.snapshot(cfg)
            await self._broadcast_status(instance=snap)
            return snap

    async def restart(self, instance_id: str, *, force: bool = False) -> dict:
        cfg = self._require_config(instance_id)
        rt = self._runtime(cfg.id)
        if rt.status in ACTIVE_STATUSES:
            await self.stop(cfg.id, force=force)
        return await self.start(cfg.id, from_auto_restart=False)

    async def send_command(self, instance_id: str, command: str) -> None:
        cfg = self._require_config(instance_id)
        if not isinstance(command, str) or not command.strip():
            raise McManagerError('invalid', '控制台命令不能为空')
        sess = session_name(cfg.id)
        try:
            state = await self.tmux.inspect_session(sess)
        except TmuxError as exc:
            raise McManagerError(exc.code, str(exc)) from exc
        if state is None or state.pane_dead:
            raise McManagerError('not_running', f'实例 {cfg.name} 当前未运行，无法发送命令')
        try:
            await self.tmux.send_line(sess, command)
        except TmuxError as exc:
            raise McManagerError(exc.code, str(exc)) from exc

    async def _supervisor_loop(self) -> None:
        try:
            while not self._stopped:
                await asyncio.sleep(self.poll_interval)
                if self._stopped:
                    break
                await self.poll_once()
        except asyncio.CancelledError:
            return

    async def poll_once(self) -> None:
        """Inspect all running/starting instances once; useful for deterministic tests."""
        for cfg in list(self.store.list()):
            rt = self._runtime(cfg.id)
            if rt.status not in ('running', 'starting'):
                continue
            if rt.lock.locked():
                continue
            async with rt.lock:
                if rt.status not in ('running', 'starting'):
                    continue
                sess = session_name(cfg.id)
                try:
                    state = await self.tmux.inspect_session(sess)
                except TmuxError:
                    continue

                if state is not None and not state.pane_dead:
                    changed = False
                    if rt.pid != state.pane_pid:
                        rt.pid = state.pane_pid
                        changed = True
                    if rt.status == 'starting':
                        rt.status = 'running'
                        changed = True
                    if (
                        rt.restart_count > 0
                        and rt.started_mono is not None
                        and (time.monotonic() - rt.started_mono) >= cfg.stable_reset_seconds
                    ):
                        rt.restart_count = 0
                        changed = True
                    if changed:
                        await self._broadcast_status(instance=self.snapshot(cfg))
                else:
                    await self._handle_exit_locked(cfg, rt, state)

    async def _handle_exit_locked(
        self,
        cfg: InstanceConfig,
        rt: InstanceRuntime,
        state: SessionState | None,
    ) -> None:
        sess = session_name(cfg.id)
        exit_code = state.exit_code if (state is not None and state.exit_code is not None) else -1
        if state is not None:
            try:
                await self.tmux.kill_session(sess)
            except TmuxError:
                pass

        rt.pid = None
        rt.exit_code = exit_code

        if rt.manual_stop:
            rt.status = 'stopped'
            rt.next_restart_at = None
            rt.last_error = None
            await self._broadcast_status(instance=self.snapshot(cfg))
            return

        if (
            rt.started_mono is not None
            and (time.monotonic() - rt.started_mono) >= cfg.stable_reset_seconds
        ):
            rt.restart_count = 0

        if exit_code == 0:
            rt.status = 'stopped'
            rt.next_restart_at = None
            rt.last_error = None
            await self._broadcast_status(instance=self.snapshot(cfg))
            return

        if cfg.auto_restart:
            if rt.restart_count < cfg.max_restarts:
                rt.restart_count += 1
                rt.status = 'restarting'
                rt.next_restart_at = time.time() + cfg.restart_delay_seconds
                rt.last_error = (
                    f'进程异常退出（退出码 {exit_code}），'
                    f'将于 {cfg.restart_delay_seconds:g}s 后自动重启 ({rt.restart_count}/{cfg.max_restarts})'
                )
                self._cancel_restart_task_locked(rt)
                rt.next_restart_at = time.time() + cfg.restart_delay_seconds
                rt.restart_task = asyncio.create_task(
                    self._delayed_restart(cfg.id, cfg.restart_delay_seconds)
                )
                await self._broadcast_status(instance=self.snapshot(cfg))
                return

            rt.status = 'crashed'
            rt.next_restart_at = None
            rt.last_error = (
                f'进程异常退出（退出码 {exit_code}），'
                f'已达连续重启上限 ({rt.restart_count}/{cfg.max_restarts})'
            )
            await self._broadcast_status(instance=self.snapshot(cfg))
            return

        rt.status = 'crashed'
        rt.next_restart_at = None
        rt.last_error = f'进程异常退出（退出码 {exit_code}）'
        await self._broadcast_status(instance=self.snapshot(cfg))

    async def _delayed_restart(self, instance_id: str, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        if self._stopped:
            return
        cfg = self.store.get(instance_id)
        if cfg is None:
            return
        rt = self._runtime(instance_id)
        if rt.manual_stop or rt.status != 'restarting':
            return
        try:
            await self.start(instance_id, from_auto_restart=True)
        except McManagerError as exc:
            LOG.warning('Auto-restart failed for %s: %s', instance_id, exc)
        except Exception:
            LOG.exception('Unexpected error during auto-restart of %s', instance_id)

    async def subscribe_logs(
        self,
        peer: Any,
        instance_id: str,
        sub_id: str,
        *,
        lines: int = 300,
    ) -> dict:
        cfg = self._require_config(instance_id)
        if not isinstance(sub_id, str) or not sub_id.strip() or len(sub_id) > 128:
            raise McManagerError('invalid', '无效的日志订阅标识 subId')
        clean_sub = sub_id.strip()

        log_file = self.log_path(cfg.id)
        initial_offset = 0
        try:
            if log_file.is_file():
                initial_offset = log_file.stat().st_size
        except OSError:
            initial_offset = 0

        recent = await self.tmux.capture_recent(session_name(cfg.id), log_file, max_lines=lines)
        subs = self._subs.setdefault(cfg.id, {})
        subs[(id(peer), clean_sub)] = peer
        self._ensure_tailer(cfg.id, initial_offset=initial_offset)
        return {
            'instanceId': cfg.id,
            'subId': clean_sub,
            'lines': recent,
            'instance': self.snapshot(cfg),
        }

    async def unsubscribe_logs(
        self,
        peer: Any,
        instance_id: str | None = None,
        sub_id: str | None = None,
    ) -> None:
        peer_key = id(peer)
        target_ids = [instance_id] if instance_id else list(self._subs.keys())
        for inst_id in target_ids:
            subs = self._subs.get(inst_id)
            if not subs:
                continue
            if sub_id:
                subs.pop((peer_key, sub_id), None)
            else:
                for key in [k for k in subs if k[0] == peer_key]:
                    subs.pop(key, None)
            if not subs:
                self._subs.pop(inst_id, None)
                self._stop_tailer(inst_id)

    async def unsubscribe_peer(self, peer: Any) -> None:
        await self.unsubscribe_logs(peer)

    def _ensure_tailer(self, instance_id: str, *, initial_offset: int | None = None) -> None:
        existing = self._tail_tasks.get(instance_id)
        if existing is not None and not existing.done():
            return
        self._tail_tasks[instance_id] = asyncio.create_task(
            self._tail_log_loop(instance_id, initial_offset=initial_offset)
        )

    def _stop_tailer(self, instance_id: str) -> None:
        task = self._tail_tasks.pop(instance_id, None)
        if task is not None and not task.done():
            task.cancel()

    async def _tail_log_loop(self, instance_id: str, *, initial_offset: int | None = None) -> None:
        log_file = self.log_path(instance_id)
        offset = initial_offset if initial_offset is not None else 0
        stat_id: tuple[int, int] | None = None
        partial = b''

        try:
            if log_file.is_file():
                st = log_file.stat()
                if initial_offset is None:
                    offset = st.st_size
                stat_id = (st.st_dev, st.st_ino)
        except OSError:
            offset = 0

        try:
            while not self._stopped and self._subs.get(instance_id):
                await asyncio.sleep(self.log_poll_interval)
                if self._stopped or not self._subs.get(instance_id):
                    break

                try:
                    if not log_file.is_file():
                        offset = 0
                        stat_id = None
                        partial = b''
                        continue
                    st = log_file.stat()
                except OSError:
                    continue

                cur_id = (st.st_dev, st.st_ino)
                if st.st_size < offset or (stat_id is not None and st.st_ino != 0 and cur_id != stat_id):
                    offset = 0
                    partial = b''
                stat_id = cur_id

                if st.st_size <= offset:
                    continue

                try:
                    with open(log_file, 'rb') as fh:
                        fh.seek(offset)
                        chunk = fh.read(MAX_TAIL_CHUNK)
                except OSError:
                    continue

                if not chunk:
                    continue
                offset += len(chunk)

                buf = partial + chunk
                raw_lines = buf.split(b'\n')
                if buf.endswith(b'\n'):
                    partial = b''
                    complete = raw_lines[:-1]
                elif len(raw_lines[-1]) > MAX_PARTIAL_BYTES:
                    partial = b''
                    complete = raw_lines
                else:
                    partial = raw_lines[-1]
                    complete = raw_lines[:-1]

                if complete:
                    lines = [strip_ansi(line.decode('utf-8', errors='replace')) for line in complete]
                    await self._fanout_log_lines(instance_id, lines)

                if st.st_size > MAX_LOG_BYTES:
                    if rotate_log_if_needed(log_file, max_bytes=MAX_LOG_BYTES):
                        offset = 0
                        stat_id = None
                        partial = b''
        except asyncio.CancelledError:
            return

    async def _fanout_log_lines(self, instance_id: str, lines: list[str]) -> None:
        subs = self._subs.get(instance_id)
        if not subs or not lines:
            return
        # Deduplicate per peer: Fielddeck app.js broadcasts each WS message to all mounted panes on that peer.
        unique_peers = list({id(peer): peer for peer in subs.values()}.values())
        msg = {'op': 'mc.log', 'instanceId': instance_id, 'lines': lines}
        await asyncio.gather(*(self._safe_send(peer, msg) for peer in unique_peers), return_exceptions=True)
