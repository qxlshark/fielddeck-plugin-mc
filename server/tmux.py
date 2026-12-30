"""Async tmux process wrapper with injectable command runner for testing."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shlex
import shutil
import signal

from .store import validate_instance_id

SESSION_PREFIX = 'fd-mc-'
MAX_LOG_BYTES = 8 * 1024 * 1024
MAX_CAPTURE_BYTES = 512 * 1024
MAX_SEND_LEN = 4096

# Comprehensive ANSI escape sequence patterns (CSI, OSC, DCS/PM/APC/SOS, 2-byte ESC, BEL),
# plus any Unicode replacement characters immediately adjacent to stripped sequences.
_ANSI_RE = re.compile(
    r'\ufffd*(?:'
    r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)'
    r'|\x1b[PX^_][\s\S]*?\x1b\\'
    r'|\x1b\[[0-?]*[ -/]*[@-~]'
    r'|\x1b[()*+][0-9A-Za-z]'
    r'|\x1b[@-Z\\-_=>]'
    r'|\x07'
    r')+\ufffd*'
)
# Remaining C0/C1 control characters (preserving \t and \n), plus adjacent \ufffd artifacts.
_CTRL_RE = re.compile(r'\ufffd*[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]+\ufffd*')
# JLine prompt prefix (e.g. "⇒ ") leaking immediately before a log timestamp at line start.
_JLINE_PROMPT_RE = re.compile(r'^\s*\u21d2\s*(?=\[\d{2}:\d{2}:\d{2})', re.MULTILINE)

# Fallback POSIX signal numbers for cross-platform signal name resolution (e.g. unit tests on Windows).
_POSIX_SIGNALS: dict[str, int] = {
    'HUP': 1,
    'INT': 2,
    'QUIT': 3,
    'ILL': 4,
    'TRAP': 5,
    'ABRT': 6,
    'BUS': 7,
    'FPE': 8,
    'KILL': 9,
    'USR1': 10,
    'SEGV': 11,
    'USR2': 12,
    'PIPE': 13,
    'ALRM': 14,
    'TERM': 15,
}


class TmuxError(RuntimeError):
    """Structured error raised by tmux operations."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str = ''
    stderr: str = ''


CommandRunner = Callable[[list[str]], Awaitable[CommandResult]]


@dataclass(frozen=True)
class SessionState:
    session: str
    pane_dead: bool
    pane_dead_status: int | None
    pane_dead_signal: int | None
    pane_pid: int | None
    exit_code: int | None


def session_name(instance_id: str) -> str:
    clean_id = validate_instance_id(instance_id)
    return f'{SESSION_PREFIX}{clean_id}'


def default_log_dir() -> Path:
    override = os.environ.get('FIELDDECK_MC_LOG_DIR')
    if override and override.strip():
        return Path(override.strip())
    cfg_dir = os.environ.get('FIELDDECK_CONFIG_DIR')
    base = Path(cfg_dir.strip()) if (cfg_dir and cfg_dir.strip()) else (Path.home() / '.config' / 'fielddeck')
    return base / 'mc-logs'


def log_file_path(instance_id: str, log_dir: Path | None = None) -> Path:
    clean_id = validate_instance_id(instance_id)
    base = Path(log_dir) if log_dir is not None else default_log_dir()
    return base / f'{clean_id}.log'


def strip_ansi(text: str) -> str:
    cleaned = _ANSI_RE.sub('', text)
    if '\r' in cleaned:
        cleaned = cleaned.replace('\r\n', '\n').replace('\r', '')
    cleaned = _CTRL_RE.sub('', cleaned)
    cleaned = _JLINE_PROMPT_RE.sub('', cleaned)
    return cleaned


def parse_signal_value(raw: str) -> int | None:
    """Parse tmux pane_dead_signal (numeric or signal name like KILL/SIGTERM)."""
    value = raw.strip()
    if not value:
        return None
    if value.isdigit():
        num = int(value)
        return num if num > 0 else None

    upper = value.upper()
    short = upper[3:] if upper.startswith('SIG') else upper
    sig_name = f'SIG{short}'

    # Prefer stdlib signal.Signals when defined on the current platform.
    for candidate in (sig_name, upper):
        try:
            sig = signal.Signals[candidate]
            return int(sig)
        except KeyError:
            pass

    return _POSIX_SIGNALS.get(short)


def _parse_optional_int(raw: str) -> int | None:
    value = raw.strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def compute_exit_code(
    pane_dead: bool,
    pane_dead_status: int | None,
    pane_dead_signal: int | None,
) -> int | None:
    """Accurately compute process exit code for normal exit and signal death."""
    if not pane_dead:
        return None
    if pane_dead_signal is not None and pane_dead_signal > 0:
        return 128 + pane_dead_signal
    if pane_dead_status is not None:
        return pane_dead_status
    return 1


def rotate_log_if_needed(log_file: Path, *, max_bytes: int = MAX_LOG_BYTES) -> bool:
    """Rotate log_file to .log.1 when it exceeds max_bytes."""
    try:
        if log_file.is_file() and log_file.stat().st_size > max_bytes:
            backup = log_file.with_name(log_file.name + '.1')
            os.replace(log_file, backup)
            log_file.touch(exist_ok=True)
            return True
    except OSError:
        pass
    return False


def prepare_log_file(log_file: Path, *, truncate: bool = True, max_bytes: int = MAX_LOG_BYTES) -> None:
    """Ensure log directory exists, rotate oversize logs, and truncate on fresh start."""
    log_file.parent.mkdir(parents=True, exist_ok=True)
    rotated = rotate_log_if_needed(log_file, max_bytes=max_bytes)
    if truncate and not rotated:
        with open(log_file, 'wb'):
            pass
    elif not log_file.exists():
        log_file.touch(exist_ok=True)


async def default_subprocess_runner(argv: list[str]) -> CommandResult:
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise TmuxError(
            'tmux_missing',
            '目标主机未安装 tmux，请先安装 tmux 后重试（如 sudo apt install tmux）',
        ) from exc
    except OSError as exc:
        raise TmuxError('tmux_exec_failed', f'启动 tmux 命令失败: {exc}') from exc

    stdout_b, stderr_b = await proc.communicate()
    return CommandResult(
        returncode=proc.returncode if proc.returncode is not None else 1,
        stdout=stdout_b.decode('utf-8', errors='replace'),
        stderr=stderr_b.decode('utf-8', errors='replace'),
    )


def _is_missing_session_error(stderr: str) -> bool:
    lower = stderr.lower()
    return any(
        needle in lower
        for needle in (
            "can't find session",
            'no server running',
            'no current target',
            'session not found',
            "can't find pane",
            'no sessions',
            'error connecting to',
        )
    )


class TmuxClient:
    """Async tmux controller supporting dependency-injected command execution."""

    def __init__(self, runner: CommandRunner | None = None, *, tmux_bin: str = 'tmux'):
        self._runner: CommandRunner = runner or default_subprocess_runner
        self.tmux_bin = tmux_bin
        self._exit_files: dict[str, Path] = {}

    @property
    def is_custom_runner(self) -> bool:
        return self._runner is not default_subprocess_runner

    @staticmethod
    def _resolve_child_pid(pane_pid: int | None) -> int | None:
        if pane_pid is None or os.name != 'posix':
            return pane_pid
        try:
            comm = Path(f'/proc/{pane_pid}/comm').read_text(encoding='utf-8', errors='ignore').strip()
            if comm != 'sh':
                return pane_pid
            raw = Path(f'/proc/{pane_pid}/task/{pane_pid}/children').read_text(encoding='utf-8', errors='ignore').strip()
            if raw:
                first = raw.split()[0]
                if first.isdigit():
                    return int(first)
        except OSError:
            pass
        return pane_pid

    def _read_exit_file(self, session: str) -> int | None:
        path = self._exit_files.get(session)
        if path is None:
            return None
        try:
            text = path.read_text(encoding='utf-8').strip()
            if text:
                return int(text)
        except (OSError, ValueError):
            pass
        return None

    def is_available(self) -> bool:
        if self.is_custom_runner:
            return True
        return shutil.which(self.tmux_bin) is not None

    async def _run(self, *args: str) -> CommandResult:
        return await self._runner([self.tmux_bin, *args])

    async def inspect_session(self, session: str) -> SessionState | None:
        # In tmux, PTY EOF can set pane_dead=1 before SIGCHLD/waitpid populates
        # pane_dead_status or pane_dead_signal (especially for large JVMs releasing GBs of RAM).
        attempts = 1 if self.is_custom_runner else 12
        last_state: SessionState | None = None
        for attempt in range(attempts):
            res = await self._run(
                'list-panes',
                '-t',
                session,
                '-F',
                '#{pane_dead}|#{pane_dead_status}|#{pane_dead_signal}|#{pane_pid}',
            )
            if res.returncode != 0:
                if _is_missing_session_error(res.stderr):
                    return None
                return None

            line = ''
            for candidate in res.stdout.splitlines():
                if candidate.strip():
                    line = candidate.strip()
                    break
            if not line:
                return None

            parts = line.split('|')
            if len(parts) < 4:
                parts.extend([''] * (4 - len(parts)))
            pane_dead = parts[0].strip() == '1'
            dead_status = _parse_optional_int(parts[1])
            dead_signal = parse_signal_value(parts[2])
            raw_pid = _parse_optional_int(parts[3])
            pane_pid = raw_pid if (pane_dead or self.is_custom_runner) else self._resolve_child_pid(raw_pid)
            if pane_dead and dead_status is None and dead_signal is None and not self.is_custom_runner:
                file_code = self._read_exit_file(session)
                if file_code is not None:
                    dead_status = file_code
            exit_code = compute_exit_code(pane_dead, dead_status, dead_signal)
            last_state = SessionState(
                session=session,
                pane_dead=pane_dead,
                pane_dead_status=dead_status,
                pane_dead_signal=dead_signal,
                pane_pid=pane_pid,
                exit_code=exit_code,
            )
            if not pane_dead or dead_status is not None or dead_signal is not None:
                return last_state
            if attempt + 1 < attempts:
                await asyncio.sleep(0.05)
        return last_state

    async def attach_pipe_pane(self, session: str, log_file: Path) -> None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        if not log_file.exists():
            log_file.touch(exist_ok=True)
        pipe_cmd = f'cat >> {shlex.quote(str(log_file))}'
        # Do NOT pass `-o`: in tmux, `pipe-pane -o` toggles an existing pipe OFF
        # when re-adopting running sessions across gateway restarts. Omitting `-o`
        # cleanly replaces any prior pipe and idempotently guarantees pane_pipe=1.
        res = await self._run('pipe-pane', '-t', session, pipe_cmd)
        if res.returncode != 0 and not _is_missing_session_error(res.stderr):
            raise TmuxError('tmux_pipe_failed', f'绑定日志管道失败: {res.stderr.strip() or res.returncode}')

    async def start_session(
        self,
        session: str,
        workdir: str | Path,
        argv: list[str] | tuple[str, ...],
        log_file: Path,
        *,
        truncate_log: bool = True,
    ) -> SessionState | None:
        if not argv:
            raise TmuxError('invalid_command', '启动命令不能为空')

        existing = await self.inspect_session(session)
        if existing is not None:
            if not existing.pane_dead:
                raise TmuxError('session_exists', f'tmux 会话 {session} 已在运行')
            await self.kill_session(session)

        prepare_log_file(log_file, truncate=truncate_log)

        launch_argv = [str(a) for a in argv]
        if not self.is_custom_runner and Path('/bin/sh').is_file():
            # Minimal foreground POSIX exit-status wrapper: preserves TTY stdin/stdout
            # directly while guaranteeing exact exit code & signal status (128+sig)
            # even for multi-threaded JVMs where tmux's pane_dead_signal can stay empty.
            exit_file = log_file.with_suffix('.exit')
            try:
                exit_file.unlink(missing_ok=True)
            except OSError:
                pass
            self._exit_files[session] = exit_file
            launch_argv = [
                '/bin/sh',
                '-c',
                'ef="$1"; shift; rm -f "$ef"; "$@"; ec=$?; printf "%d\\n" "$ec" > "$ef"; exit "$ec"',
                '_',
                str(exit_file),
                *launch_argv,
            ]

        new_session_args = [
            'new-session',
            '-d',
            '-s',
            session,
            '-c',
            str(workdir),
            '--',
            *launch_argv,
        ]

        res: CommandResult | None = None
        if not self.is_custom_runner:
            systemd_run = shutil.which('systemd-run')
            if systemd_run:
                probe = await self._run('display-message', '-p', '#{pid}')
                if probe.returncode != 0:
                    # Boot the tmux server in its own transient systemd user scope so
                    # restarting fielddeck@gateway.service (KillMode=control-group)
                    # never terminates running Minecraft server processes.
                    scoped = await self._runner(
                        [
                            systemd_run,
                            '--user',
                            '--scope',
                            '--quiet',
                            '--description=Fielddeck MC tmux server',
                            '--',
                            self.tmux_bin,
                            *new_session_args,
                        ]
                    )
                    if scoped.returncode == 0:
                        res = scoped

        if res is None:
            res = await self._run(*new_session_args)
        if res.returncode != 0:
            raise TmuxError('tmux_start_failed', f'启动 tmux 会话失败: {res.stderr.strip() or res.returncode}')

        # Immediately keep dead panes so exit status & signal are never lost.
        opt_dead = await self._run('set-option', '-t', session, 'remain-on-exit', 'on')
        if opt_dead.returncode != 0 and _is_missing_session_error(opt_dead.stderr):
            # Process exited immediately before remain-on-exit took effect.
            return None

        await self._run('set-option', '-t', session, 'history-limit', '5000')
        await self.attach_pipe_pane(session, log_file)
        return await self.inspect_session(session)

    async def send_line(self, session: str, text: str) -> None:
        if not isinstance(text, str):
            raise TmuxError('invalid_command', '命令必须是字符串')
        if '\r' in text or '\n' in text or '\x00' in text:
            raise TmuxError('invalid_command', '单条控制台命令不能包含换行符或空字节')
        if len(text) > MAX_SEND_LEN:
            raise TmuxError('invalid_command', f'命令长度不能超过 {MAX_SEND_LEN} 个字符')

        if text:
            res = await self._run('send-keys', '-t', session, '-l', '--', text)
            if res.returncode != 0:
                raise TmuxError('tmux_send_failed', f'发送命令失败: {res.stderr.strip() or res.returncode}')

        res_enter = await self._run('send-keys', '-t', session, 'Enter')
        if res_enter.returncode != 0:
            raise TmuxError('tmux_send_failed', f'发送回车失败: {res_enter.stderr.strip() or res_enter.returncode}')

    async def capture_recent(
        self,
        session: str,
        log_file: Path,
        max_lines: int = 300,
    ) -> list[str]:
        limit = max(1, min(int(max_lines), 2000))

        # Prefer persistent log file so scrollback survives across reconnects.
        if log_file.is_file():
            try:
                size = log_file.stat().st_size
                if size > 0:
                    read_size = min(size, MAX_CAPTURE_BYTES)
                    with open(log_file, 'rb') as fh:
                        if size > read_size:
                            fh.seek(size - read_size)
                        raw = fh.read(read_size)
                    text = strip_ansi(raw.decode('utf-8', errors='replace'))
                    lines = text.splitlines()
                    if size > read_size and len(lines) > 1:
                        # Drop potentially partial first line when seeking into middle of file.
                        lines = lines[1:]
                    return lines[-limit:]
            except OSError:
                pass

        # Fallback to tmux capture-pane if log file is missing or empty.
        try:
            res = await self._run('capture-pane', '-p', '-J', '-S', f'-{limit}', '-t', session)
        except TmuxError:
            return []
        if res.returncode != 0:
            return []
        text = strip_ansi(res.stdout)
        lines = text.splitlines()
        while lines and not lines[-1].strip():
            lines.pop()
        return lines[-limit:]

    async def kill_session(self, session: str) -> bool:
        res = await self._run('kill-session', '-t', session)
        if res.returncode == 0:
            return True
        if _is_missing_session_error(res.stderr):
            return False
        raise TmuxError('tmux_kill_failed', f'终止 tmux 会话失败: {res.stderr.strip() or res.returncode}')

    async def list_managed_sessions(self, prefix: str = SESSION_PREFIX) -> list[str]:
        res = await self._run('list-sessions', '-F', '#{session_name}')
        if res.returncode != 0:
            return []
        sessions = [
            line.strip()
            for line in res.stdout.splitlines()
            if line.strip().startswith(prefix)
        ]
        return sorted(set(sessions))
