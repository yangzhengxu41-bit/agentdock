# AgentDock（中文说明）

**给每个 AI 智能体一块独立的 macOS 虚拟屏——再也不用被抢鼠标和主屏焦点。**

AgentDock 是一个基于 **Apache-2.0** 协议的 macOS 多智能体 GUI 编排网关。它按需创建固定硬件标识的 `1920×1080` 虚拟显示器，将受控软件主窗、子窗与打开/保存弹窗牢牢围栏在各自屏幕内，内置零依赖 **MCP Server**（无缝接入 Claude Desktop / Cursor / Windsurf / Codex / Antigravity），并通过 **零信任 AI 租约策略** 彻底防止任何 AI 偷偷占坑不释放。

[官方网站](https://agentdock.yangzhengxu.com) · [爱发电主页](https://afdian.com/a/agentdock) · [English README](./README.md) · [贡献指南](./CONTRIBUTING.md) · [商标说明](./TRADEMARKS.md) · [安全说明](./SECURITY.md)

---

## 核心解决什么痛点？

在一台 Mac / Mac mini 上同时跑多个 GUI 自动化任务和日常办公时：

- **零抢焦点 / 零占主屏**：每个 AI 都在主屏右侧（`y=0`）独立的 `1920×1080` 虚拟屏里干活。
- **彻底告别 ColorSync / BetterDisplay 膨胀**：内置轻量原生助手 `pgo_vdisplay` 为每个槽位绑定固定 `(vendorID, productID, serialNum)`，反复按需建删 1000 次，macOS 识别到的 Display UUID 依然永恒不变（不再产生上百个 `.icc` 配置文件拖垮系统）。
- **严格四边围栏 & 弹窗拦截**：0.5s 后台巡逻，左边界 0px 容差（绝不探入主屏 1px），同步围栏 `NSOpenPanel`/`NSSavePanel` 跨进程文件弹窗。
- **零信任 AI 租约引擎（防占坑治本）**：默认禁止外部 AI 自行开启 `keep_alive=true`（自动降级为 30 分钟无操作自动回收），封死 `idle_timeout_s=0` 或超大值绕过；提权与改策略直接返回 `HTTP 403`。
- **分层输入路由 + 人类让行门**：优先 AX 语义与后台输入；必须切前台的事务自动等待人类空闲 800ms 后打包执行。
- **零依赖 stdio MCP Server**：一行 JSON 接入所有主流 MCP 客户端。

## 开源 Core vs. AgentDock Pro

| 功能 | AgentDock Core（免费 · Apache-2.0） | AgentDock Pro（早鸟 $29 / ¥199 买断） |
| --- | :---: | :---: |
| 固定 UUID `1920×1080` 按需虚拟屏 | ✅（最多 2 并发） | ✅（最多 8 并发） |
| 严格四边窗口/弹窗围栏 | ✅ | ✅ |
| 分层输入路由 + 人类空闲让行锁 | ✅ | ✅ |
| 零信任 AI 租约 + 自动回收 | ✅ | ✅（+ 可视化白名单管理） |
| 零依赖 stdio MCP Server + HTTP 网关 | ✅ | ✅ |
| 原生 macOS 液态毛玻璃菜单栏浮窗 | — | ✅ |
| 按被控软件真实比例零黑边预览卡片 | — | ✅ |
| 一键「借出到主屏」（0ms 原生操控）+ 切走自动归位灵动条 | — | ✅ |
| 适度居中 30 FPS 实时放大看（Esc/点外围秒退） | — | ✅ |
| 多通道告警（飞书 / 企微 / Bark / Webhook） | — | ✅ |

> AgentDock Pro 采用 **纯离线 RFC 8032 Ed25519 非对称签名授权码**（`ADPRO-...`），无需注册云账号、无强制联网 DRM。

## 快速开始

```bash
git clone https://github.com/yangzhengxu41-bit/agentdock.git
cd agentdock
./install_core.sh
.venv/bin/python -m pgo.server
```

体检与状态：

```bash
curl http://127.0.0.1:18765/health
curl http://127.0.0.1:18765/doctor
```

## 接入 MCP（任意工作目录均可启动）

```json
{
  "mcpServers": {
    "agentdock": {
      "command": "/你的路径/agentdock/.venv/bin/python",
      "args": ["-m", "pgo.mcp_server"]
    }
  }
}
```

## 安全与协议

- 仅监听本机 `127.0.0.1:18765`。
- 释放槽位即使传 `close_apps: true`，也会自动保护常用软件（Chrome/Safari/微信/访达等改发 `Cmd+H` 隐藏，若主屏另有窗口则完全不碰）。
- 代码采用 [Apache License 2.0](./LICENSE)；品牌名称 **"AgentDock" / "AgentDock Pro"** 及图标独立受 [TRADEMARKS.md](./TRADEMARKS.md) 保护。
