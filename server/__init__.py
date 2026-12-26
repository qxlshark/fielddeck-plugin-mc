"""Fielddeck Plugin API 2 server entry point for Minecraft server management."""
from __future__ import annotations

from kernel import RequestError

from .manager import McManager, McManagerError
from .store import InstanceStore
from .tmux import TmuxClient, TmuxError


def _require_str(req: dict, *keys: str, label: str = '参数') -> str:
    for key in keys:
        if key in req and req[key] is not None:
            val = req[key]
            if not isinstance(val, str) or not val.strip():
                raise RequestError('invalid', f'{label}无效')
            return val.strip()
    raise RequestError('invalid', f'缺少必需参数: {label}')


def _optional_bool(req: dict, key: str, default: bool = False) -> bool:
    if key not in req or req[key] is None:
        return default
    val = req[key]
    if type(val) is not bool:
        raise RequestError('invalid', f'{key} 必须是布尔值')
    return val


def _optional_lines(req: dict, default: int = 300) -> int:
    raw = req.get('lines')
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise RequestError('invalid', 'lines 必须是整数')
    return max(1, min(raw, 2000))


def _wrap_call(fn):
    async def wrapped(peer, req):
        try:
            return await fn(peer, req)
        except (McManagerError, TmuxError) as exc:
            raise RequestError(exc.code, str(exc)) from exc
    return wrapped


def setup(api):
    """Register Minecraft server capabilities, operations, lifecycle hooks, and metadata."""
    api.capability('mc.read', roles=('viewer', 'operator'))
    api.capability('mc.control', roles=('operator',))
    api.capability('mc.manage')

    store = InstanceStore()
    tmux = TmuxClient()
    manager = McManager(
        store,
        tmux,
        peers_provider=lambda: [p for p in tuple(api.kernel.clients) if p.can('mc.read')],
    )

    async def op_list(peer, req):
        return {'instances': manager.list_snapshots()}

    async def op_disk(peer, req):
        raw_inst = req.get('instanceId')
        if raw_inst is None:
            instance_id = None
        elif isinstance(raw_inst, str) and raw_inst.strip():
            instance_id = raw_inst.strip()
        else:
            raise RequestError('invalid', '实例 ID 无效')
        force = _optional_bool(req, 'force', True)
        result = await manager.refresh_disk_usage(instance_id, force=force)
        if instance_id is not None:
            return {'instance': result}
        return {'instances': result}

    async def op_save(peer, req):
        payload = req.get('instance')
        if not isinstance(payload, dict):
            raise RequestError('invalid', '缺少实例配置对象 instance')
        snapshot = await manager.save_instance(payload)
        return {'instance': snapshot}

    async def op_delete(peer, req):
        instance_id = _require_str(req, 'instanceId', label='实例 ID')
        deleted_id = await manager.delete_instance(instance_id)
        return {'deletedId': deleted_id}

    async def op_start(peer, req):
        instance_id = _require_str(req, 'instanceId', label='实例 ID')
        snapshot = await manager.start(instance_id)
        return {'instance': snapshot}

    async def op_stop(peer, req):
        instance_id = _require_str(req, 'instanceId', label='实例 ID')
        force = _optional_bool(req, 'force', False)
        snapshot = await manager.stop(instance_id, force=force)
        return {'instance': snapshot}

    async def op_kill(peer, req):
        instance_id = _require_str(req, 'instanceId', label='实例 ID')
        snapshot = await manager.kill(instance_id)
        return {'instance': snapshot}

    async def op_restart(peer, req):
        instance_id = _require_str(req, 'instanceId', label='实例 ID')
        force = _optional_bool(req, 'force', False)
        snapshot = await manager.restart(instance_id, force=force)
        return {'instance': snapshot}

    async def op_command(peer, req):
        instance_id = _require_str(req, 'instanceId', label='实例 ID')
        command = req.get('command')
        if not isinstance(command, str) or not command.strip():
            raise RequestError('invalid', '控制台命令不能为空')
        await manager.send_command(instance_id, command)
        return {'ok': True, 'instanceId': instance_id}

    async def op_logs_subscribe(peer, req):
        instance_id = _require_str(req, 'instanceId', label='实例 ID')
        sub_id = req.get('subId')
        if sub_id is None:
            sub_id = 'default'
        if not isinstance(sub_id, str) or not sub_id.strip():
            raise RequestError('invalid', '无效的 subId')
        lines = _optional_lines(req, 300)
        return await manager.subscribe_logs(peer, instance_id, sub_id.strip(), lines=lines)

    async def op_logs_unsubscribe(peer, req):
        raw_inst = req.get('instanceId')
        instance_id = raw_inst.strip() if isinstance(raw_inst, str) and raw_inst.strip() else None
        raw_sub = req.get('subId')
        sub_id = raw_sub.strip() if isinstance(raw_sub, str) and raw_sub.strip() else None
        await manager.unsubscribe_logs(peer, instance_id=instance_id, sub_id=sub_id)
        return {'ok': True}

    api.operation('mc.list', 'mc.read', _wrap_call(op_list), background=True)
    api.operation('mc.disk', 'mc.read', _wrap_call(op_disk), background=True)
    api.operation('mc.save', 'mc.manage', _wrap_call(op_save), background=True)
    api.operation('mc.delete', 'mc.manage', _wrap_call(op_delete), background=True)
    api.operation('mc.start', 'mc.control', _wrap_call(op_start), background=True)
    api.operation('mc.stop', 'mc.control', _wrap_call(op_stop), background=True)
    api.operation('mc.kill', 'mc.control', _wrap_call(op_kill), background=True)
    api.operation('mc.restart', 'mc.control', _wrap_call(op_restart), background=True)
    api.operation('mc.command', 'mc.control', _wrap_call(op_command), background=True)
    api.operation('mc.logs.subscribe', 'mc.read', _wrap_call(op_logs_subscribe), background=True)
    api.operation('mc.logs.unsubscribe', 'mc.read', _wrap_call(op_logs_unsubscribe), background=True)

    api.on('startup', manager.startup)
    api.on('shutdown', manager.shutdown)
    api.on('disconnect', manager.unsubscribe_peer)

    api.metadata(
        hello=manager.metadata_summary,
        health=manager.metadata_summary,
    )
