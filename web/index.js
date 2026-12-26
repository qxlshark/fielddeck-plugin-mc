const MAX_LOG_LINES = 2000;
const MAX_HISTORY = 50;

const STATUS_LABELS = {
  stopped: '已停止',
  starting: '启动中',
  running: '运行中',
  stopping: '停止中',
  restarting: '重启中',
  crashed: '已崩溃',
};

const ACTIVE_STATES = new Set(['starting', 'running', 'stopping', 'restarting']);

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

export function classifyLogLine(text) {
  if (typeof text !== 'string') return '';
  if (/\b(ERROR|FATAL|SEVERE|Exception|OutOfMemoryError)\b|\[STDERR\]/i.test(text)) return 'error';
  if (/\bWARN(?:ING)?\b/i.test(text)) return 'warn';
  return '';
}

export function formatBytes(bytes) {
  if (typeof bytes !== 'number' || !Number.isFinite(bytes) || bytes < 0) return '--';
  if (bytes < 1024) return `${Math.round(bytes)} B`;
  const units = ['KiB', 'MiB', 'GiB', 'TiB'];
  let value = bytes / 1024;
  let idx = 0;
  while (value >= 1024 && idx < units.length - 1) {
    value /= 1024;
    idx += 1;
  }
  return `${value >= 100 ? value.toFixed(1) : value.toFixed(2)} ${units[idx]}`;
}

function formatDiskTooltip(inst, scanning) {
  const parts = [];
  const hasDisk = typeof inst?.diskBytes === 'number' && Number.isFinite(inst.diskBytes) && inst.diskBytes >= 0;
  if (hasDisk) {
    parts.push(`目录占用: ${formatBytes(inst.diskBytes)}`);
  } else if (inst?.diskError) {
    parts.push(`目录统计失败: ${inst.diskError}`);
  } else {
    parts.push('目录占用: 暂无');
  }
  if (typeof inst?.diskFiles === 'number' && Number.isFinite(inst.diskFiles) && inst.diskFiles >= 0) {
    parts.push(`${inst.diskFiles.toLocaleString('en-US')} 个文件`);
  }
  if (typeof inst?.diskUpdatedAt === 'number' && Number.isFinite(inst.diskUpdatedAt)) {
    const timeStr = new Date(inst.diskUpdatedAt * 1000).toLocaleTimeString('zh-CN', { hour12: false });
    parts.push(`更新于 ${timeStr}`);
  }
  parts.push(scanning ? '正在统计…' : '点击重新统计');
  return parts.join(' · ');
}

export class CommandHistory {
  constructor(limit = MAX_HISTORY) {
    this.limit = limit;
    this.items = [];
    this.cursor = 0;
    this.draft = '';
  }

  push(command) {
    const clean = typeof command === 'string' ? command.trim() : '';
    if (!clean) return;
    if (this.items[this.items.length - 1] !== clean) {
      this.items.push(clean);
      if (this.items.length > this.limit) {
        this.items.splice(0, this.items.length - this.limit);
      }
    }
    this.cursor = this.items.length;
    this.draft = '';
  }

  previous(currentValue) {
    if (!this.items.length) return currentValue;
    if (this.cursor === this.items.length) {
      this.draft = currentValue;
    }
    if (this.cursor > 0) {
      this.cursor -= 1;
    }
    return this.items[this.cursor];
  }

  next(currentValue) {
    if (!this.items.length) return currentValue;
    if (this.cursor < this.items.length) {
      this.cursor += 1;
    }
    if (this.cursor >= this.items.length) {
      this.cursor = this.items.length;
      return this.draft;
    }
    return this.items[this.cursor];
  }
}

function statusLabel(status) {
  return STATUS_LABELS[status] || status || '未知';
}

function restartText(inst) {
  const count = Number.isFinite(inst?.restartCount) ? inst.restartCount : 0;
  const max = Number.isFinite(inst?.maxRestarts) ? inst.maxRestarts : 0;
  return `重启: ${count}/${max}`;
}

function sortInstances(list) {
  return [...list].sort((a, b) => {
    const aActive = a.status === 'running' ? 0 : 1;
    const bActive = b.status === 'running' ? 0 : 1;
    if (aActive !== bActive) return aActive - bActive;
    return String(a.name || a.id).localeCompare(String(b.name || b.id));
  });
}

function applyStatusMessage(instances, msg) {
  if (!msg || msg.op !== 'mc.status') return false;
  if (typeof msg.deletedId === 'string') {
    const idx = instances.findIndex(item => item.id === msg.deletedId);
    if (idx >= 0) {
      instances.splice(idx, 1);
      return true;
    }
    return false;
  }
  if (msg.instance && typeof msg.instance.id === 'string') {
    const idx = instances.findIndex(item => item.id === msg.instance.id);
    if (idx >= 0) {
      instances[idx] = msg.instance;
    } else {
      instances.push(msg.instance);
    }
    return true;
  }
  return false;
}

function openConfirmDialog(api, ctx, title, detail, confirmLabel, danger, onConfirm) {
  const wrap = el('div', 'mc-dialog');
  wrap.append(el('p', '', detail));
  const actions = el('div', 'mc-dialog-actions');
  const cancelBtn = el('button', '', '取消');
  cancelBtn.type = 'button';
  const okBtn = el('button', danger ? 'mc-btn-danger' : 'mc-btn-primary', confirmLabel);
  okBtn.type = 'button';
  actions.append(cancelBtn, okBtn);
  wrap.append(actions);

  const dialog = api.dialog(title, wrap);
  const closeOnAbort = () => {
    if (dialog.open) dialog.close();
  };
  ctx.signal.addEventListener('abort', closeOnAbort, { once: true });
  dialog.addEventListener('close', () => {
    ctx.signal.removeEventListener('abort', closeOnAbort);
  }, { once: true });

  cancelBtn.onclick = () => dialog.close();
  okBtn.onclick = async () => {
    okBtn.disabled = true;
    try {
      await onConfirm();
      if (dialog.open) dialog.close();
    } finally {
      okBtn.disabled = false;
    }
  };
}

function openInstanceDialog(api, ctx, existing, onSaved) {
  const isEdit = !!existing;
  const form = el('form', 'mc-dialog');
  const grid = el('div', 'mc-form-grid');

  function makeField(labelText, name, type, value, opts = {}) {
    const wrap = el('div', opts.full ? 'mc-field mc-full' : 'mc-field');
    const lbl = el('label', '', labelText);
    const input = document.createElement('input');
    input.type = type;
    input.name = name;
    input.value = value !== undefined && value !== null ? String(value) : '';
    if (opts.placeholder) input.placeholder = opts.placeholder;
    if (opts.required) input.required = true;
    if (opts.readonly) input.readOnly = true;
    if (opts.min !== undefined) input.min = String(opts.min);
    if (opts.max !== undefined) input.max = String(opts.max);
    if (opts.step !== undefined) input.step = String(opts.step);
    wrap.append(lbl, input);
    grid.append(wrap);
    return input;
  }

  const idInput = makeField('实例 ID', 'id', 'text', existing?.id || '', {
    placeholder: 'survival',
    required: true,
    readonly: isEdit,
  });
  const nameInput = makeField('显示名称', 'name', 'text', existing?.name || '', {
    placeholder: '生存服',
    required: true,
  });
  const workdirInput = makeField('工作目录（绝对路径）', 'workdir', 'text', existing?.workdir || '', {
    placeholder: '/srv/mc/survival',
    required: true,
    full: true,
  });
  const cmdValue = existing?.commandText || (Array.isArray(existing?.command) ? existing.command.join(' ') : '');
  const cmdInput = makeField('启动命令', 'command', 'text', cmdValue, {
    placeholder: 'java -Xms2G -Xmx4G -jar server.jar nogui',
    required: true,
    full: true,
  });
  const portInput = makeField('监听端口', 'port', 'number', existing?.port ?? 25565, {
    min: 1,
    max: 65535,
  });
  const stopTimeoutInput = makeField('优雅停止超时 (秒)', 'stopTimeoutSeconds', 'number', existing?.stopTimeoutSeconds ?? 30, {
    min: 1,
    max: 300,
    step: 1,
  });

  const checkWrap = el('label', 'mc-field-check mc-full');
  const autoRestartInput = document.createElement('input');
  autoRestartInput.type = 'checkbox';
  autoRestartInput.checked = !!existing?.autoRestart;
  checkWrap.append(autoRestartInput, document.createTextNode('启用崩溃自动重启'));
  grid.append(checkWrap);

  const delayInput = makeField('重启等待 (秒)', 'restartDelaySeconds', 'number', existing?.restartDelaySeconds ?? 10, {
    min: 0,
    max: 3600,
    step: 1,
  });
  const maxRestartsInput = makeField('连续重启上限', 'maxRestarts', 'number', existing?.maxRestarts ?? 3, {
    min: 0,
    max: 100,
    step: 1,
  });
  const stableInput = makeField('稳定清零阈值 (秒)', 'stableResetSeconds', 'number', existing?.stableResetSeconds ?? 300, {
    min: 1,
    max: 86400,
    step: 1,
  });

  const errorBox = el('div', 'mc-dialog-error', '');
  errorBox.hidden = true;

  const actions = el('div', 'mc-dialog-actions');
  const cancelBtn = el('button', '', '取消');
  cancelBtn.type = 'button';
  const saveBtn = el('button', 'mc-btn-primary', isEdit ? '保存更改' : '创建实例');
  saveBtn.type = 'submit';
  actions.append(cancelBtn, saveBtn);

  form.append(grid, errorBox, actions);
  const dialog = api.dialog(isEdit ? `编辑实例 · ${existing.name}` : '新建 Minecraft 实例', form);

  const closeOnAbort = () => {
    if (dialog.open) dialog.close();
  };
  ctx.signal.addEventListener('abort', closeOnAbort, { once: true });
  dialog.addEventListener('close', () => {
    ctx.signal.removeEventListener('abort', closeOnAbort);
  }, { once: true });

  cancelBtn.onclick = () => dialog.close();
  form.onsubmit = async ev => {
    ev.preventDefault();
    errorBox.hidden = true;
    saveBtn.disabled = true;
    try {
      const payload = {
        id: idInput.value.trim(),
        name: nameInput.value.trim(),
        workdir: workdirInput.value.trim(),
        command: cmdInput.value.trim(),
        port: Number.parseInt(portInput.value, 10),
        autoRestart: autoRestartInput.checked,
        restartDelaySeconds: Number(delayInput.value),
        maxRestarts: Number.parseInt(maxRestartsInput.value, 10),
        stableResetSeconds: Number(stableInput.value),
        stopTimeoutSeconds: Number(stopTimeoutInput.value),
      };
      const res = await ctx.request('mc.save', { instance: payload });
      if (!ctx.signal.aborted) {
        onSaved?.(res.instance);
        ctx.notify(isEdit ? `已保存实例 ${payload.name}` : `已创建实例 ${payload.name}`);
        if (dialog.open) dialog.close();
      }
    } catch (err) {
      errorBox.textContent = err?.message || '保存失败';
      errorBox.hidden = false;
    } finally {
      saveBtn.disabled = false;
    }
  };
}

function mountManager(hostEl, ctx, api) {
  const root = el('div', 'mc-pane mc-manager');
  hostEl.append(root);

  const toolbar = el('div', 'mc-toolbar');
  const canControl = ctx.can('mc.control');
  const canManage = ctx.can('mc.manage');

  let createBtn = null;
  if (canManage) {
    createBtn = el('button', 'mc-btn-primary', '+ 新建实例');
    createBtn.type = 'button';
    toolbar.append(createBtn);
  }
  const summary = el('span', 'mc-toolbar-summary', '正在加载…');
  const spacer = el('span', 'mc-toolbar-spacer');
  const refreshBtn = el('button', 'mc-icon-btn');
  refreshBtn.type = 'button';
  refreshBtn.title = '刷新实例列表';
  refreshBtn.setAttribute('aria-label', '刷新实例列表');
  refreshBtn.innerHTML = api.icon('refresh', 15);
  toolbar.append(summary, spacer, refreshBtn);

  const cardsWrap = el('div', 'mc-cards-wrap');
  const cards = el('div', 'mc-cards');
  const empty = el('div', 'mc-empty', '');
  cardsWrap.append(cards, empty);
  root.append(toolbar, cardsWrap);

  let instances = [];
  let loading = false;
  let errorText = '';
  const busyIds = new Set();
  const diskBusyIds = new Set();

  function openConsoleFor(inst) {
    const opts = {
      title: 'MC · ' + inst.name,
      params: { instanceId: inst.id },
    };
    if (ctx.hostId && ctx.hostId !== 'local') {
      opts.hostId = ctx.hostId;
    }
    api.openPane('mc.console', opts);
  }

  async function runAction(inst, op, label, extra = {}) {
    if (busyIds.has(inst.id) || ctx.signal.aborted) return;
    busyIds.add(inst.id);
    render();
    try {
      const res = await ctx.request(op, { instanceId: inst.id, ...extra });
      if (!ctx.signal.aborted && res?.instance) {
        applyStatusMessage(instances, { op: 'mc.status', instance: res.instance });
      }
      if (!ctx.signal.aborted) ctx.notify(`${label}成功 · ${inst.name}`);
    } catch (err) {
      if (!ctx.signal.aborted) ctx.notify(`${label}失败 · ${err.message}`);
    } finally {
      busyIds.delete(inst.id);
      if (!ctx.signal.aborted) render();
    }
  }

  async function refreshDisk(inst) {
    if (diskBusyIds.has(inst.id) || inst.diskScanning || ctx.signal.aborted) return;
    diskBusyIds.add(inst.id);
    render();
    try {
      const res = await ctx.request('mc.disk', { instanceId: inst.id, force: true });
      if (!ctx.signal.aborted && res?.instance) {
        applyStatusMessage(instances, { op: 'mc.status', instance: res.instance });
      }
    } catch (err) {
      if (!ctx.signal.aborted) ctx.notify(`统计目录占用失败 · ${err.message}`);
    } finally {
      diskBusyIds.delete(inst.id);
      if (!ctx.signal.aborted) render();
    }
  }

  function render() {
    const ordered = sortInstances(instances);
    const runningCount = ordered.filter(item => item.status === 'running').length;
    let totalDiskBytes = 0;
    let hasAnyDisk = false;
    for (const item of ordered) {
      if (typeof item.diskBytes === 'number' && Number.isFinite(item.diskBytes) && item.diskBytes >= 0) {
        totalDiskBytes += item.diskBytes;
        hasAnyDisk = true;
      }
    }
    summary.textContent = hasAnyDisk
      ? `共 ${ordered.length} 个实例 · ${runningCount} 运行中 · 总占用 ${formatBytes(totalDiskBytes)}`
      : `共 ${ordered.length} 个实例 · ${runningCount} 运行中`;
    refreshBtn.disabled = loading;

    cards.replaceChildren();
    if (errorText) {
      empty.hidden = false;
      empty.textContent = `加载失败：${errorText}`;
      return;
    }
    if (!ordered.length) {
      empty.hidden = false;
      empty.textContent = loading
        ? '正在读取 Minecraft 实例列表…'
        : (canManage ? '暂无 Minecraft 服务端实例，点击左上角「+ 新建实例」开始配置。' : '暂无已配置的 Minecraft 服务端实例。');
      return;
    }

    empty.hidden = true;
    const frag = document.createDocumentFragment();
    for (const inst of ordered) {
      const card = el('article', 'mc-card');
      card.dataset.instanceId = inst.id;

      const head = el('div', 'mc-card-head');
      const titleWrap = el('div', 'mc-card-title');
      titleWrap.append(
        el('strong', '', inst.name),
        el('span', 'mc-badge', inst.id),
        el('span', 'mc-badge', `:${inst.port}`),
      );
      const pill = el('span', 'mc-status-pill', statusLabel(inst.status));
      pill.dataset.status = inst.status;
      head.append(titleWrap, pill);

      const meta = el('div', 'mc-card-meta');
      meta.append(el('span', 'mc-badge', `tmux · ${inst.session || 'fd-mc-' + inst.id}`));
      meta.append(el('span', 'mc-badge', restartText(inst)));
      if (inst.pid) {
        meta.append(el('span', 'mc-badge', `PID ${inst.pid}`));
      }
      if (inst.exitCode !== null && inst.exitCode !== undefined) {
        meta.append(el('span', 'mc-badge', `退出码 ${inst.exitCode}`));
      }
      if (inst.autoRestart) {
        meta.append(el('span', 'mc-badge mc-badge-accent', `自动重启 · ${inst.restartDelaySeconds}s`));
      }
      const diskScanning = !!inst.diskScanning || diskBusyIds.has(inst.id);
      const hasDisk = typeof inst.diskBytes === 'number' && Number.isFinite(inst.diskBytes) && inst.diskBytes >= 0;
      const diskLabel = diskScanning ? '统计中…' : (hasDisk ? `占用 ${formatBytes(inst.diskBytes)}` : '占用 --');
      const diskChip = el('button', 'mc-badge mc-disk-chip', diskLabel);
      diskChip.type = 'button';
      if (diskScanning) diskChip.dataset.scanning = 'true';
      diskChip.disabled = diskScanning;
      const diskTip = formatDiskTooltip(inst, diskScanning);
      diskChip.title = diskTip;
      diskChip.setAttribute('aria-label', diskTip);
      diskChip.onclick = () => refreshDisk(inst);
      meta.append(diskChip);

      const kv = el('div', 'mc-card-kv');
      const dirRow = el('div');
      dirRow.append(el('span', '', '目录'), el('code', '', inst.workdir));
      dirRow.title = inst.workdir;
      const cmdRow = el('div');
      const cmdText = inst.commandText || (Array.isArray(inst.command) ? inst.command.join(' ') : '');
      cmdRow.append(el('span', '', '命令'), el('code', '', cmdText));
      cmdRow.title = cmdText;
      kv.append(dirRow, cmdRow);

      card.append(head, meta, kv);

      if (inst.lastError) {
        card.append(el('div', 'mc-card-error', inst.lastError));
      }

      const actions = el('div', 'mc-card-actions');
      const busy = busyIds.has(inst.id);
      const isActive = ACTIVE_STATES.has(inst.status);

      if (canControl) {
        const startBtn = el('button', 'mc-btn-primary', '启动');
        startBtn.type = 'button';
        startBtn.disabled = busy || inst.status === 'running' || inst.status === 'starting' || inst.status === 'stopping';
        startBtn.onclick = () => runAction(inst, 'mc.start', '启动');

        const stopBtn = el('button', '', '停止');
        stopBtn.type = 'button';
        stopBtn.disabled = busy || !isActive;
        stopBtn.onclick = () => runAction(inst, 'mc.stop', '停止');

        const restartBtn = el('button', '', '重启');
        restartBtn.type = 'button';
        restartBtn.disabled = busy || inst.status === 'stopping';
        restartBtn.onclick = () => runAction(inst, 'mc.restart', '重启');

        const killBtn = el('button', 'mc-btn-danger', '强杀');
        killBtn.type = 'button';
        killBtn.disabled = busy || !isActive;
        killBtn.onclick = () => openConfirmDialog(
          api,
          ctx,
          `强杀实例 · ${inst.name}`,
          `立即终止 tmux 会话 ${inst.session}，可能导致未保存的世界区块丢失。确定继续吗？`,
          '确认强杀',
          true,
          () => runAction(inst, 'mc.kill', '强杀'),
        );

        actions.append(startBtn, stopBtn, restartBtn, killBtn);
      }

      const consoleBtn = el('button', '', '日志终端');
      consoleBtn.type = 'button';
      consoleBtn.onclick = () => openConsoleFor(inst);
      actions.append(consoleBtn);

      if (canManage) {
        const editBtn = el('button', '', '编辑');
        editBtn.type = 'button';
        editBtn.disabled = busy;
        editBtn.onclick = () => openInstanceDialog(api, ctx, inst, saved => {
          if (saved) {
            applyStatusMessage(instances, { op: 'mc.status', instance: saved });
            render();
          }
        });

        const delBtn = el('button', 'mc-btn-danger', '删除');
        delBtn.type = 'button';
        delBtn.disabled = busy || isActive;
        delBtn.title = isActive ? '请先停止实例后再删除' : '删除此实例配置';
        delBtn.onclick = () => openConfirmDialog(
          api,
          ctx,
          `删除实例 · ${inst.name}`,
          `仅删除 Fielddeck 中的实例配置（${inst.id}），不会删除磁盘上的存档与目录文件。确定删除吗？`,
          '确认删除',
          true,
          async () => {
            await ctx.request('mc.delete', { instanceId: inst.id });
            if (!ctx.signal.aborted) {
              applyStatusMessage(instances, { op: 'mc.status', deletedId: inst.id });
              ctx.notify(`已删除实例 ${inst.name}`);
              render();
            }
          },
        );
        actions.append(editBtn, delBtn);
      }

      card.append(actions);
      frag.append(card);
    }
    cards.append(frag);
  }

  async function load() {
    if (ctx.signal.aborted) return;
    loading = true;
    errorText = '';
    render();
    try {
      const res = await ctx.request('mc.list');
      if (ctx.signal.aborted) return;
      instances = Array.isArray(res?.instances) ? res.instances : [];
    } catch (err) {
      if (ctx.signal.aborted) return;
      errorText = err?.message || '请求失败';
    } finally {
      if (!ctx.signal.aborted) {
        loading = false;
        render();
      }
    }
  }

  if (createBtn) {
    createBtn.onclick = () => openInstanceDialog(api, ctx, null, saved => {
      if (saved) {
        applyStatusMessage(instances, { op: 'mc.status', instance: saved });
        render();
      }
    });
  }
  refreshBtn.onclick = () => load();
  load();

  return {
    message(msg) {
      if (applyStatusMessage(instances, msg)) {
        render();
      }
    },
    destroy() {
      root.remove();
    },
  };
}

function mountConsole(hostEl, ctx, api) {
  const root = el('div', 'mc-pane mc-console');
  hostEl.append(root);

  const canControl = ctx.can('mc.control');

  const bar = el('div', 'mc-console-bar');
  const select = document.createElement('select');
  select.className = 'mc-console-select';
  select.setAttribute('aria-label', '选择 Minecraft 实例');

  const statusPill = el('span', 'mc-status-pill', '未选择');
  const restartBadge = el('span', 'mc-badge', '重启: 0/0');

  const ops = el('div', 'mc-console-ops');
  let startBtn = null;
  let stopBtn = null;
  let restartBtn = null;
  let killBtn = null;
  if (canControl) {
    startBtn = el('button', 'mc-btn-primary', '启动');
    stopBtn = el('button', '', '停止');
    restartBtn = el('button', '', '重启');
    killBtn = el('button', 'mc-btn-danger', '强杀');
    for (const btn of [startBtn, stopBtn, restartBtn, killBtn]) {
      btn.type = 'button';
      ops.append(btn);
    }
  }

  const tools = el('div', 'mc-console-tools');
  const scrollBtn = el('button', 'mc-btn-active', '自动滚动');
  scrollBtn.type = 'button';
  scrollBtn.setAttribute('aria-pressed', 'true');
  const clearBtn = el('button', '', '清空视图');
  clearBtn.type = 'button';
  tools.append(scrollBtn, clearBtn);

  bar.append(select, statusPill, restartBadge, ops, tools);

  const logShell = el('div', 'mc-log-shell');
  const logView = el('div', 'mc-log-view');
  logView.setAttribute('role', 'log');
  logView.tabIndex = 0;
  const logLines = el('div', 'mc-log-lines');
  const logEmpty = el('div', 'mc-log-empty', '正在加载实例列表…');
  logView.append(logLines, logEmpty);

  const scrollCue = el('button', 'mc-scroll-cue', '↓ 回到底部');
  scrollCue.type = 'button';
  scrollCue.hidden = true;
  logShell.append(logView, scrollCue);

  let cmdBar = null;
  let cmdInput = null;
  let sendBtn = null;
  if (canControl) {
    cmdBar = el('form', 'mc-cmd-bar');
    cmdInput = document.createElement('input');
    cmdInput.type = 'text';
    cmdInput.className = 'mc-cmd-input';
    cmdInput.placeholder = '输入服务端指令（如 list、say hello、stop），↑/↓ 切换历史…';
    cmdInput.autocomplete = 'off';
    sendBtn = el('button', 'mc-btn-primary', '发送');
    sendBtn.type = 'submit';
    cmdBar.append(cmdInput, sendBtn);
  }

  const foot = el('div', 'mc-console-foot', '未订阅日志');

  root.append(bar, logShell);
  if (cmdBar) root.append(cmdBar);
  root.append(foot);

  let instances = [];
  let currentInstanceId = typeof ctx.params?.instanceId === 'string' ? ctx.params.instanceId : '';
  let subscribedId = '';
  let autoScroll = true;
  let busy = false;
  let lineCount = 0;
  let subSeq = 0;
  const history = new CommandHistory(MAX_HISTORY);

  function currentInstance() {
    return instances.find(item => item.id === currentInstanceId) || null;
  }

  function scrollToBottom() {
    logView.scrollTop = logView.scrollHeight;
  }

  function setAutoScroll(enabled) {
    autoScroll = enabled;
    scrollBtn.textContent = enabled ? '自动滚动' : '已暂停';
    scrollBtn.setAttribute('aria-pressed', String(enabled));
    scrollCue.hidden = enabled;
    if (enabled) scrollToBottom();
  }

  function updateEmptyCue() {
    if (!currentInstanceId) {
      logEmpty.hidden = false;
      logEmpty.textContent = instances.length ? '请选择一个实例以查看实时日志。' : '暂无可监控的 Minecraft 实例。';
      return;
    }
    logEmpty.hidden = lineCount > 0;
    if (lineCount === 0) {
      logEmpty.textContent = '暂无日志输出，等待服务端写入…';
    }
  }

  function appendLines(lines, { replace = false } = {}) {
    if (replace) {
      logLines.replaceChildren();
      lineCount = 0;
    }
    if (Array.isArray(lines) && lines.length) {
      const frag = document.createDocumentFragment();
      for (const line of lines) {
        const row = el('div', 'mc-log-line', line);
        const level = classifyLogLine(line);
        if (level) row.dataset.level = level;
        frag.append(row);
        lineCount += 1;
      }
      logLines.append(frag);
      while (lineCount > MAX_LOG_LINES && logLines.firstChild) {
        logLines.firstChild.remove();
        lineCount -= 1;
      }
    }
    updateEmptyCue();
    if (autoScroll) scrollToBottom();
  }

  function updateHeader() {
    const inst = currentInstance();
    if (!inst) {
      statusPill.textContent = '未选择';
      delete statusPill.dataset.status;
      restartBadge.textContent = '重启: 0/0';
      foot.textContent = '未选择实例';
      ctx.setTopic?.('Minecraft · 控制台');
    } else {
      statusPill.textContent = statusLabel(inst.status);
      statusPill.dataset.status = inst.status;
      restartBadge.textContent = restartText(inst);
      const parts = [
        `${inst.name} (${inst.id})`,
        `tmux: ${inst.session || 'fd-mc-' + inst.id}`,
        `最多保留 ${MAX_LOG_LINES} 行`,
      ];
      if (inst.lastError) parts.push(inst.lastError);
      foot.textContent = parts.join('  ·  ');
      ctx.setTopic?.(`MC · ${inst.name}`);
    }

    const active = inst ? ACTIVE_STATES.has(inst.status) : false;
    if (canControl) {
      startBtn.disabled = busy || !inst || inst.status === 'running' || inst.status === 'starting' || inst.status === 'stopping';
      stopBtn.disabled = busy || !inst || !active;
      restartBtn.disabled = busy || !inst || inst.status === 'stopping';
      killBtn.disabled = busy || !inst || !active;
      const canSendCmd = !!inst && (inst.status === 'running' || inst.status === 'starting' || inst.status === 'stopping');
      cmdInput.disabled = !canSendCmd;
      sendBtn.disabled = !canSendCmd;
    }
  }

  function renderSelect() {
    const ordered = sortInstances(instances);
    select.replaceChildren();
    if (!ordered.length) {
      const opt = document.createElement('option');
      opt.value = '';
      opt.textContent = '无可用实例';
      select.append(opt);
      select.disabled = true;
      return;
    }
    select.disabled = false;
    for (const inst of ordered) {
      const opt = document.createElement('option');
      opt.value = inst.id;
      opt.textContent = `${inst.name} (${inst.id})`;
      select.append(opt);
    }
    if (currentInstanceId && ordered.some(item => item.id === currentInstanceId)) {
      select.value = currentInstanceId;
    } else {
      currentInstanceId = ordered[0].id;
      select.value = currentInstanceId;
    }
  }

  function unsubscribeCurrent() {
    if (!subscribedId) return;
    const prev = subscribedId;
    subscribedId = '';
    ctx.send({ op: 'mc.logs.unsubscribe', instanceId: prev, subId: ctx.id });
  }

  async function subscribeTo(instanceId) {
    if (ctx.signal.aborted) return;
    if (subscribedId && subscribedId !== instanceId) {
      unsubscribeCurrent();
    }
    currentInstanceId = instanceId || '';
    updateHeader();
    if (!currentInstanceId) {
      appendLines([], { replace: true });
      return;
    }

    const seq = ++subSeq;
    appendLines([], { replace: true });
    logEmpty.hidden = false;
    logEmpty.textContent = '正在订阅实时日志…';
    try {
      const res = await ctx.request('mc.logs.subscribe', {
        instanceId: currentInstanceId,
        subId: ctx.id,
        lines: 300,
      });
      if (ctx.signal.aborted || seq !== subSeq || currentInstanceId !== instanceId) return;
      subscribedId = currentInstanceId;
      if (res?.instance) {
        applyStatusMessage(instances, { op: 'mc.status', instance: res.instance });
      }
      updateHeader();
      appendLines(Array.isArray(res?.lines) ? res.lines : [], { replace: true });
    } catch (err) {
      if (ctx.signal.aborted || seq !== subSeq) return;
      logEmpty.hidden = false;
      logEmpty.textContent = `日志订阅失败：${err?.message || '未知错误'}`;
    }
  }

  async function runOp(op, label) {
    const inst = currentInstance();
    if (!inst || busy || ctx.signal.aborted) return;
    busy = true;
    updateHeader();
    try {
      const res = await ctx.request(op, { instanceId: inst.id });
      if (!ctx.signal.aborted && res?.instance) {
        applyStatusMessage(instances, { op: 'mc.status', instance: res.instance });
      }
      if (!ctx.signal.aborted) ctx.notify(`${label}成功 · ${inst.name}`);
    } catch (err) {
      if (!ctx.signal.aborted) ctx.notify(`${label}失败 · ${err.message}`);
    } finally {
      busy = false;
      if (!ctx.signal.aborted) updateHeader();
    }
  }

  select.onchange = () => {
    const nextId = select.value;
    if (nextId === currentInstanceId) return;
    currentInstanceId = nextId;
    ctx.setParams({ instanceId: nextId });
    subscribeTo(nextId);
  };

  scrollBtn.onclick = () => setAutoScroll(!autoScroll);
  scrollCue.onclick = () => setAutoScroll(true);
  clearBtn.onclick = () => appendLines([], { replace: true });

  logView.onscroll = () => {
    const nearBottom = logView.scrollTop + logView.clientHeight >= logView.scrollHeight - 12;
    if (!nearBottom && autoScroll) {
      setAutoScroll(false);
    } else if (nearBottom && !autoScroll) {
      setAutoScroll(true);
    }
  };

  if (canControl) {
    startBtn.onclick = () => runOp('mc.start', '启动');
    stopBtn.onclick = () => runOp('mc.stop', '停止');
    restartBtn.onclick = () => runOp('mc.restart', '重启');
    killBtn.onclick = () => {
      const inst = currentInstance();
      if (!inst) return;
      openConfirmDialog(
        api,
        ctx,
        `强杀实例 · ${inst.name}`,
        `立即终止 tmux 会话 ${inst.session}，确定继续吗？`,
        '确认强杀',
        true,
        () => runOp('mc.kill', '强杀'),
      );
    };

    cmdInput.onkeydown = ev => {
      if (ev.key === 'ArrowUp') {
        ev.preventDefault();
        cmdInput.value = history.previous(cmdInput.value);
      } else if (ev.key === 'ArrowDown') {
        ev.preventDefault();
        cmdInput.value = history.next(cmdInput.value);
      }
    };

    cmdBar.onsubmit = async ev => {
      ev.preventDefault();
      const inst = currentInstance();
      const command = cmdInput.value.trim();
      if (!inst || !command) return;
      history.push(command);
      cmdInput.value = '';
      try {
        await ctx.request('mc.command', { instanceId: inst.id, command });
      } catch (err) {
        if (!ctx.signal.aborted) ctx.notify(`指令发送失败 · ${err.message}`);
      }
    };
  }

  async function init() {
    try {
      const res = await ctx.request('mc.list');
      if (ctx.signal.aborted) return;
      instances = Array.isArray(res?.instances) ? res.instances : [];
      renderSelect();
      if (currentInstanceId) {
        if (ctx.params?.instanceId !== currentInstanceId) {
          ctx.setParams({ instanceId: currentInstanceId });
        }
        await subscribeTo(currentInstanceId);
      } else {
        updateHeader();
        updateEmptyCue();
      }
    } catch (err) {
      if (ctx.signal.aborted) return;
      logEmpty.hidden = false;
      logEmpty.textContent = `加载实例失败：${err?.message || '未知错误'}`;
      updateHeader();
    }
  }

  init();

  return {
    message(msg) {
      if (!msg || typeof msg !== 'object') return;
      if (msg.op === 'mc.log') {
        if (msg.instanceId !== currentInstanceId) return;
        if (Array.isArray(msg.lines) && msg.lines.length) {
          appendLines(msg.lines);
        }
        return;
      }
      if (msg.op === 'mc.status') {
        const hadCurrent = currentInstanceId;
        if (applyStatusMessage(instances, msg)) {
          renderSelect();
          if (msg.deletedId && msg.deletedId === hadCurrent) {
            unsubscribeCurrent();
            subscribeTo(currentInstanceId);
          } else {
            updateHeader();
          }
        }
      }
    },
    destroy() {
      subSeq += 1;
      unsubscribeCurrent();
      root.remove();
    },
  };
}

export function activate(api) {
  api.style('style.css');

  api.pane({
    type: 'mc.manager',
    title: 'MC 服务端管理',
    icon: 'services',
    topic: 'Minecraft · tmux',
    permission: 'mc.read',
    aliases: ['minecraft', 'mc', '服务端', 'tmux'],
    description: '管理多实例 Minecraft 服务端配置、启停控制与崩溃自动重启状态',
    detailWidth: 520,
    detailHeight: 280,
    mount(elTarget, ctx) {
      return mountManager(elTarget, ctx, api);
    },
  });

  api.pane({
    type: 'mc.console',
    title: 'MC 控制台',
    icon: 'terminal',
    topic: 'Minecraft · 控制台',
    permission: 'mc.read',
    aliases: ['minecraft', 'mc', '日志', '控制台'],
    description: '实时共享查看 Minecraft 服务端日志并发送控制台指令',
    detailWidth: 480,
    detailHeight: 260,
    mount(elTarget, ctx) {
      return mountConsole(elTarget, ctx, api);
    },
  });

  api.preset(
    'mc',
    'Minecraft 服务端',
    'services',
    () => api.split('x', 0.45, api.leaf('mc.manager'), api.leaf('mc.console')),
    45,
  );
}
