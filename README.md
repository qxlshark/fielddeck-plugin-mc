# fielddeck-plugin-mc

基于 **Fielddeck Plugin API 2** 的独立外部 Minecraft 服务端托管插件（兼容 `fielddeck >= 0.3.0`，当前版本 `0.2.0`）。通过目标主机本地 `tmux` 托管多实例 Minecraft 服务端，支持 `systemd` 用户作用域隔离、精确 JVM 退出/信号捕获、崩溃自动重启、多窗格共享日志终端以及非阻塞工作目录磁盘统计。

## 画廊 / Gallery

![fielddeck-plugin-mc Visual Gallery](gallery/showcase.png)

<details>
<summary>查看全部 6 张全分辨率原图（16:9 / 21:9 / 9:16 / 32:9 / 4:3 · 深浅双色）</summary>

| 编号 | 比例 | 主题 | 场景说明 | 原图 |
| --- | --- | --- | --- | --- |
| **a** | 16:9 | 深色 | 五窗格 MC 运维看板（多实例管理卡片、htop、`server.properties` 编辑与双实例共享控制台） | [a-dark-16x9-mc-ops-dashboard.png](gallery/a-dark-16x9-mc-ops-dashboard.png) |
| **b** | 21:9 | 浅色 | 宽屏配置与控制台联动（实例状态与磁盘统计、CodeMirror 6 配置文件编辑与实时日志流） | [b-light-21x9-mc-config-console.png](gallery/b-light-21x9-mc-config-console.png) |
| **c** | 9:16 | 深色 | 竖屏巡检布局（多实例状态卡片、实时控制台指令输入与紧凑资源监控） | [c-dark-9x16-mc-portrait.png](gallery/c-dark-9x16-mc-portrait.png) |
| **d** | 32:9 | 深色 | 全景 Minecraft 集群监控墙（管理面板、双独立日志终端、配置编辑与系统/网络遥测） | [d-dark-32x9-mc-ultrawide.png](gallery/d-dark-32x9-mc-ultrawide.png) |
| **e** | 4:3 | 深色 | 实例编辑配置弹窗（JVM 启动参数、监听端口、优雅停止超时与崩溃自动重启状态机参数） | [e-dark-4x3-mc-instance-modal.png](gallery/e-dark-4x3-mc-instance-modal.png) |
| **f** | 16:9 | 浅色 | 置顶浮动 MC 控制台（Pin 图钉置顶叠放于实例管理器与配置文件编辑器之上） | [f-light-16x9-mc-floating-console.png](gallery/f-light-16x9-mc-floating-console.png) |

</details>

## 核心能力（0.2.0）

- **多实例配置管理**：实例配置原子持久化到 `mc-instances.json`（POSIX 权限 `0600`），严格校验实例 ID、工作目录、启动参数、端口及重启策略。
- **基于 `tmux` 的多实例进程托管**：
  - 按 `fd-mc-<id>` 会话命名隔离多实例，启用 `remain-on-exit on` 与幂等 `pipe-pane` 持续落盘日志，网关重启或无浏览器连接时日志不丢失。
  - **网关重启接管**：Fielddeck 网关关闭时不终止运行中的 `tmux` 会话；重启后自动发现并重新接管运行中的 `fd-mc-*` 实例。
- **`systemd` 用户作用域隔离**：
  - 启动新的 `tmux` 服务器时，若环境提供 `systemd-run`，自动通过 `systemd-run --user --scope` 在独立瞬态用户作用域中拉起，避免 `fielddeck@gateway.service` 重启（`KillMode=control-group`）连带终止运行中的 Minecraft 服务端进程。
- **精确 JVM 退出码与 `SIGKILL` 捕获**：
  - 使用最小化前台 POSIX 退出码包装器（直接保留 TTY 标准输入/输出）并配合 `pane_dead` 后 SIGCHLD 回收等待窗口重试，确保大型多线程 JVM 正常退出、异常非零退出或被信号强杀（`128 + signal`，如 `SIGKILL` -> `137`）时都能准确捕获退出状态。
- **崩溃自动重启状态机**：
  - 区分手动停止（`manual_stop=True`，绝不触发自动重启）、正常 `0` 退出与非零异常崩溃。
  - 支持等待延迟（`restartDelaySeconds`）、连续重启上限（`maxRestarts`）、稳定运行后计数器清零（`stableResetSeconds`），以及重启等待期内随时手动取消。
- **多窗格共享日志终端**：
  - 同一实例支持多个窗格、多个浏览器客户端同时订阅实时日志；多实例间严格按 `instanceId` 隔离，无串流。
  - 内置 ANSI/控制字符与 JLine 提示符清理、自动滚动/暂停、清空视图，以及每窗格独立的 `ArrowUp` / `ArrowDown` 历史指令导航。
- **非阻塞工作目录磁盘统计（`mc.disk`）**：
  - 通过异步线程执行迭代式 `os.scandir`（不跟随符号链接）统计各实例工作目录体积与文件数，不阻塞网关事件循环；内置 60 秒 TTL 缓存并支持手动强制刷新。

## 权限模型（RBAC）

| 能力 | 默认角色 | 说明 |
| --- | --- | --- |
| `mc.read` | `viewer`, `operator`, `admin` | 查看实例列表、状态与磁盘占用，订阅实时日志 |
| `mc.control` | `operator`, `admin` | 启动、停止、强杀、重启实例以及发送控制台指令 |
| `mc.manage` | `admin` | 新建、编辑、删除实例配置 |

## 兼容性与依赖

- **Fielddeck**：`>= 0.3.0`（Plugin API 2）
- **目标主机外部依赖**（插件仅做只读检测，不会自动安装）：
  - `tmux`（如 `sudo apt install tmux`）
  - 与服务端版本匹配的 Java Runtime（如 OpenJDK 21 / 17）
  - 可选：`systemd-run`（用于新建 `tmux` 服务器的独立用户作用域隔离）

## 安装与启用

### 方式一：通过 `FIELDDECK_PLUGIN_DIRS` 环境变量

将本插件目录路径加入 `FIELDDECK_PLUGIN_DIRS`（或在启动网关时传入 `--plugin-dir`），并在 `FIELDDECK_PLUGINS` 中追加 `mc`：

```bash
export FIELDDECK_PLUGIN_DIRS="/opt/fielddeck-plugins/fielddeck-plugin-mc"
export FIELDDECK_PLUGINS="system,services,terminal,files,mc"
```

### 方式二：通过 `~/.config/fielddeck/plugin-dirs` 文件

当未设置 `FIELDDECK_PLUGIN_DIRS` 时，Fielddeck 启动脚本会自动读取 `~/.config/fielddeck/plugin-dirs`（每行一个插件目录，忽略空行与 `#` 注释）：

```bash
mkdir -p ~/.config/fielddeck
echo "/opt/fielddeck-plugins/fielddeck-plugin-mc" >> ~/.config/fielddeck/plugin-dirs
```

### 可选环境变量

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

- 请求操作：`mc.list`、`mc.disk`、`mc.save`、`mc.delete`、`mc.start`、`mc.stop`、`mc.kill`、`mc.restart`、`mc.command`、`mc.logs.subscribe`、`mc.logs.unsubscribe`
- 服务端推送：`mc.status`（实例状态、磁盘统计或删除事件）、`mc.log`（按 `instanceId` 隔离的实时日志行批次）

## 验证与测试

```bash
# 后端单元测试 + Fielddeck Kernel/Gateway 集成测试（Linux 下检测到 tmux 时自动加跑真实 tmux 集成测试）
PYTHONPATH=/path/to/fielddeck/server python3 checks/mc_plugin_smoke.py

# 前端语法与激活/隔离/历史导航测试
node --check web/index.js
node checks/mc_ui_smoke.mjs
```

## 许可证

本项目基于 [MIT License](LICENSE) 开源。
