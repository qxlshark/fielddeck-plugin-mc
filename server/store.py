"""Persistent configuration store and strict validation for Minecraft instances."""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import shlex
import tempfile

INSTANCE_ID_RE = re.compile(r'^[a-z][a-z0-9_-]{0,31}$')
MAX_NAME_LEN = 64
MAX_ARGV_LEN = 128
MAX_ARG_CHARS = 4096


def default_config_path() -> Path:
    override = os.environ.get('FIELDDECK_MC_CONFIG')
    if override and override.strip():
        return Path(override.strip())
    cfg_dir = os.environ.get('FIELDDECK_CONFIG_DIR')
    base = Path(cfg_dir.strip()) if (cfg_dir and cfg_dir.strip()) else (Path.home() / '.config' / 'fielddeck')
    return base / 'mc-instances.json'


def _is_absolute_path(raw: str) -> bool:
    if raw.startswith('/'):
        return True
    return Path(raw).is_absolute()


def _parse_int(value, field_name: str, *, minimum: int, maximum: int, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f'{field_name} 必须是整数')
    if value < minimum or value > maximum:
        raise ValueError(f'{field_name} 超出范围（{minimum}..{maximum}）')
    return value


def _parse_number(value, field_name: str, *, minimum: float, maximum: float, default: float) -> float:
    if value is None:
        return float(default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f'{field_name} 必须是数字')
    num = float(value)
    if not math.isfinite(num) or num < minimum or num > maximum:
        raise ValueError(f'{field_name} 超出范围（{minimum:g}..{maximum:g}）')
    return num


def _parse_bool(value, field_name: str, *, default: bool) -> bool:
    if value is None:
        return default
    if type(value) is not bool:
        raise ValueError(f'{field_name} 必须是布尔值')
    return value


def parse_command(raw_command) -> tuple[tuple[str, ...], str]:
    """Validate and normalize command into an argv tuple and display string."""
    if isinstance(raw_command, str):
        if '\x00' in raw_command or '\r' in raw_command or '\n' in raw_command:
            raise ValueError('command 不能包含控制换行或空字节')
        text = raw_command.strip()
        if not text:
            raise ValueError('command 不能为空')
        try:
            argv_list = shlex.split(text, posix=True)
        except ValueError as exc:
            raise ValueError(f'command 语法无效: {exc}') from exc
    elif isinstance(raw_command, (list, tuple)):
        argv_list = []
        for idx, item in enumerate(raw_command):
            if not isinstance(item, str):
                raise ValueError(f'command[{idx}] 必须是字符串')
            if '\x00' in item or '\r' in item or '\n' in item:
                raise ValueError(f'command[{idx}] 包含非法字符')
            if not item:
                raise ValueError(f'command[{idx}] 不能为空字符串')
            argv_list.append(item)
    else:
        raise ValueError('command 必须是非空命令字符串或参数数组')

    if not argv_list:
        raise ValueError('command 参数列表不能为空')
    if len(argv_list) > MAX_ARGV_LEN:
        raise ValueError(f'command 参数数量不能超过 {MAX_ARGV_LEN}')
    for idx, arg in enumerate(argv_list):
        if len(arg) > MAX_ARG_CHARS:
            raise ValueError(f'command[{idx}] 长度超过限制')
    if not argv_list[0].strip():
        raise ValueError('command 可执行文件不能为空')

    argv = tuple(argv_list)
    return argv, shlex.join(argv)


@dataclass(frozen=True)
class InstanceConfig:
    id: str
    name: str
    workdir: str
    command: tuple[str, ...]
    command_text: str
    port: int = 25565
    auto_restart: bool = False
    restart_delay_seconds: float = 10.0
    max_restarts: int = 3
    stable_reset_seconds: float = 300.0
    stop_timeout_seconds: float = 30.0

    def to_dict(self) -> dict:
        return {
            'id': self.id,
            'name': self.name,
            'workdir': self.workdir,
            'command': list(self.command),
            'commandText': self.command_text,
            'port': self.port,
            'autoRestart': self.auto_restart,
            'restartDelaySeconds': self.restart_delay_seconds,
            'maxRestarts': self.max_restarts,
            'stableResetSeconds': self.stable_reset_seconds,
            'stopTimeoutSeconds': self.stop_timeout_seconds,
        }


def validate_instance_id(instance_id) -> str:
    if not isinstance(instance_id, str) or not INSTANCE_ID_RE.fullmatch(instance_id):
        raise ValueError('实例 ID 必须以小写字母开头，仅含小写字母、数字、_ 或 -，长度 1..32')
    return instance_id


def validate_instance_dict(raw, *, require_existing_workdir: bool = False) -> InstanceConfig:
    if not isinstance(raw, dict):
        raise ValueError('实例配置必须是 JSON 对象')

    instance_id = validate_instance_id(raw.get('id'))

    raw_name = raw.get('name')
    if not isinstance(raw_name, str):
        raise ValueError('实例名称必须是字符串')
    if '\x00' in raw_name or '\r' in raw_name or '\n' in raw_name:
        raise ValueError('实例名称不能包含换行或空字节')
    name = raw_name.strip()
    if not name or len(name) > MAX_NAME_LEN:
        raise ValueError(f'实例名称不能为空且不能超过 {MAX_NAME_LEN} 个字符')

    raw_workdir = raw.get('workdir')
    if not isinstance(raw_workdir, str):
        raise ValueError('workdir 必须是字符串')
    if '\x00' in raw_workdir or '\r' in raw_workdir or '\n' in raw_workdir:
        raise ValueError('workdir 不能包含换行或空字节')
    workdir = raw_workdir.strip()
    if not workdir or not _is_absolute_path(workdir):
        raise ValueError('workdir 必须是非空绝对路径（例如 /srv/mc/survival）')
    wd_path = Path(workdir)
    if require_existing_workdir:
        if not wd_path.is_dir():
            raise ValueError(f'工作目录不存在或不是目录: {workdir}')
    elif wd_path.exists() and not wd_path.is_dir():
        raise ValueError(f'工作目录路径不是目录: {workdir}')

    argv, cmd_text = parse_command(raw.get('command'))
    port = _parse_int(raw.get('port'), 'port', minimum=1, maximum=65535, default=25565)
    auto_restart = _parse_bool(raw.get('autoRestart'), 'autoRestart', default=False)
    restart_delay = _parse_number(
        raw.get('restartDelaySeconds'),
        'restartDelaySeconds',
        minimum=0.0,
        maximum=3600.0,
        default=10.0,
    )
    max_restarts = _parse_int(raw.get('maxRestarts'), 'maxRestarts', minimum=0, maximum=100, default=3)
    stable_reset = _parse_number(
        raw.get('stableResetSeconds'),
        'stableResetSeconds',
        minimum=1.0,
        maximum=86400.0,
        default=300.0,
    )
    stop_timeout = _parse_number(
        raw.get('stopTimeoutSeconds'),
        'stopTimeoutSeconds',
        minimum=1.0,
        maximum=300.0,
        default=30.0,
    )

    return InstanceConfig(
        id=instance_id,
        name=name,
        workdir=workdir,
        command=argv,
        command_text=cmd_text,
        port=port,
        auto_restart=auto_restart,
        restart_delay_seconds=restart_delay,
        max_restarts=max_restarts,
        stable_reset_seconds=stable_reset,
        stop_timeout_seconds=stop_timeout,
    )


class InstanceStore:
    """Atomic JSON persistence for configured Minecraft server instances."""

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path is not None else default_config_path()
        self._instances: dict[str, InstanceConfig] = {}

    def load(self) -> list[InstanceConfig]:
        if not self.path.exists():
            self._instances = {}
            return []
        try:
            raw = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            raise ValueError(f'读取实例配置失败 ({self.path}): {exc}') from exc

        if isinstance(raw, dict):
            entries = raw.get('instances', [])
        elif isinstance(raw, list):
            entries = raw
        else:
            raise ValueError('实例配置文件格式无效')

        if not isinstance(entries, list):
            raise ValueError('实例配置 instances 字段必须是数组')

        loaded: dict[str, InstanceConfig] = {}
        for item in entries:
            cfg = validate_instance_dict(item)
            if cfg.id in loaded:
                raise ValueError(f'配置文件中存在重复实例 ID: {cfg.id}')
            loaded[cfg.id] = cfg
        self._instances = loaded
        return list(self._instances.values())

    def save_atomic(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if os.name != 'nt':
            try:
                os.chmod(self.path.parent, 0o700)
            except OSError:
                pass

        payload = {
            'version': 1,
            'instances': [cfg.to_dict() for cfg in self._instances.values()],
        }
        encoded = json.dumps(payload, ensure_ascii=False, indent=2) + '\n'

        fd, tmp_name = tempfile.mkstemp(
            prefix=f'.{self.path.name}.',
            suffix='.tmp',
            dir=str(self.path.parent),
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as fh:
                fh.write(encoded)
                fh.flush()
                os.fsync(fh.fileno())
            if os.name != 'nt':
                os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self.path)
            if os.name != 'nt':
                os.chmod(self.path, 0o600)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def list(self) -> list[InstanceConfig]:
        return list(self._instances.values())

    def get(self, instance_id: str) -> InstanceConfig | None:
        return self._instances.get(instance_id)

    def upsert(self, raw: dict, *, require_existing_workdir: bool = False) -> InstanceConfig:
        cfg = validate_instance_dict(raw, require_existing_workdir=require_existing_workdir)
        self._instances[cfg.id] = cfg
        self.save_atomic()
        return cfg

    def delete(self, instance_id: str) -> bool:
        validate_instance_id(instance_id)
        if instance_id not in self._instances:
            return False
        del self._instances[instance_id]
        self.save_atomic()
        return True
