# fielddeck-plugin-mc

基于 **Fielddeck Plugin API 2** 的独立外部 Minecraft 服务端托管插件（Stage 1 MVP）。通过目标主机本地 `tmux` 托管多实例 Minecraft 服务端，支持崩溃自动重启与多窗格共享实时日志终端。

## 核心能力（Stage 1 MVP）

- **多实例配置管理**：实例配置原子持久化到 `mc-instances.json`（POSIX 权限 `0600`），严格校验实例 ID、工作目录、启动参数、端口及重启策略。
- **基于 `tmux` 的进程托管**：
  - 使用 `tmux new-session -d -s fd-mc-<id> -c <workdir> -- <argv...>` 直接拉起服务端进程，避免额外外壳吞掉退出码。
  - 启用 `remain-on-exit on` 与 `pipe-pane -o` 持续落盘日志，无浏览器连接时日志不丢失，且能精确捕获普通非零退出码与信号终止（`128 + signal`）。
  - **网关重启接管**：Fielddeck 网关关闭时不终止运行中的 `tmux` 会话；重启后自动发现并重新接管运行中的 `fd-mc-*` 实例。
- **崩溃自动重启状态机**：
  - 区分手动停止（`manual_stop=True`，绝不触发自动重启）、正常 0 退出与非零异常崩溃。
  - 支持等待延迟（`restartDelaySeconds`）、连续重启上限（`maxRestarts`）、稳定运行后计数器清零（`stableResetSeconds`），以及重启等待期内随时手动取消。
- **多窗格共享日志终端**：
  - 同一实例支持多个窗格、多个浏览器客户端同时订阅实时日志；多实例间严格按 `instanceId` 隔离，无串流。
  - 支持自动滚动/暂停、清空视图以及每窗格独立的 `ArrowUp` / `ArrowDown` 历史指令导航。

## 权限模型（RBAC）

| 能力 | 默认角色 | 说明 |
| --- | --- | --- |
| `mc.read` | `viewer`, `operator`, `admin` | 查看实例列表与状态、订阅实时日志 |
| `mc.control` | `operator`, `admin` | 启动、停止、强杀、重启实例以及发送控制台指令 |
| `mc.manage` | `admin` | 新建、编辑、删除实例配置 |

## 安装与启用

1. 在目标主机安装外部运行时依赖（插件仅做只读检测，不会自动安装）：
   - `tmux`（如 `sudo apt install tmux`）
   - 与服务端版本匹配的 Java Runtime（如 OpenJDK 21 / 17）
2. 将本插件目录路径加入 `FIELDDECK_PLUGIN_DIRS`（或在启动网关时传入 `--plugin-dir`），并在 `FIELDDECK_PLUGINS` 中追加 `mc`：

```bash
export FIELDDECK_PLUGIN_DIRS="/opt/fielddeck-plugins/fielddeck-plugin-mc"
export FIELDDECK_PLUGINS="system,services,terminal,files,mc"
```

3. 可选环境变量：
   - `FIELDDECK_MC_CONFIG`：自定义实例配置文件路径（默认 `$FIELDDECK_CONFIG_DIR/mc-instances.json` 或 `~/.config/fielddeck/mc-instances.json`）
   - `FIELDDECK_MC_LOG_DIR`：自定义日志目录路径（默认 `$FIELDDECK_CONFIG_DIR/mc-logs` 或 `~/.config/fielddeck/mc-logs`）

### 实例配置示例

```json
{
  "version": 1,
  "instances": [
    {
      "id": "survival",
      "name": "生存服",
      "workdir": "/srv/mc/survival",
      "command": ["java", "-Xms2G", "-Xmx4G", "-jar", "server.jar", "nogui"],
      "port": 25565,
      "autoRestart": true,
      "restartDelaySeconds": 10,
      "maxRestarts": 3,
      "stableResetSeconds": 300,
      "stopTimeoutSeconds": 30
    }
  ]
}
```

## WebSocket 操作协议

- 请求操作：`mc.list`、`mc.save`、`mc.delete`、`mc.start`、`mc.stop`、`mc.kill`、`mc.restart`、`mc.command`、`mc.logs.subscribe`、`mc.logs.unsubscribe`
- 服务端推送：`mc.status`（实例状态或删除事件）、`mc.log`（按 `instanceId` 隔离的实时日志行批次）

## 验证与测试

```bash
# 后端单元测试 + Fielddeck Kernel/Gateway 集成测试（Linux 下检测到 tmux 时自动加跑真实 tmux 集成测试）
PYTHONPATH=/path/to/fielddeck/server python3 checks/mc_plugin_smoke.py

# 前端语法与激活/隔离/历史导航测试
node --check web/index.js
node checks/mc_ui_smoke.mjs
```
