# OzBargain Radar

[![Checks](https://github.com/Cui-Owen/ozbargain-radar/actions/workflows/check.yml/badge.svg)](https://github.com/Cui-Owen/ozbargain-radar/actions/workflows/check.yml)
[![Release](https://img.shields.io/github/v/release/Cui-Owen/ozbargain-radar)](https://github.com/Cui-Owen/ozbargain-radar/releases/latest)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

给 AI 助手用的轻量级澳洲优惠雷达。统一单脚本 `scripts/ozb.py`（Python 3.9+ 纯标准库，零外部依赖、无 API Key/数据库），支持：

- **全站与多分类并发广扫**：自动按 `node_id` 合并去重、保留低票新帖、默认 24 小时时间窗与超 RSS 自动分页，默认排除 Coles/Woolworths 半价帖。
- **超市半价按需独立查询**：仅在用户明确询问时读取 Coles / Woolworths / Groceries 帖子，并估算单品单位价。
- **单品深度研判**：一次拉取帖子完整正文、优惠码、过滤后的实质买家评论及查价链接（支持多节点并发）。
- **轻量确定性表格渲染**：原帖报价、热度、时间与链接由脚本直接绑定快照输出，模型仅需提供极简中文说明，消除链接错位与价格编造。

支持本地运行的 Codex、Claude Code、Antigravity 及其他兼容 [Agent Skills](https://agentskills.io/) 的助手。

## 安装

直接把下面这句话发给 AI 助手：

```text
请从 https://github.com/Cui-Owen/ozbargain-radar 安装这个 skill 到当前助手的全局技能目录，使用仓库自带的 install.py，保留已有本地修改。
```

或在终端运行（macOS / Linux）：

```bash
curl -fsSL https://raw.githubusercontent.com/Cui-Owen/ozbargain-radar/main/install.py -o /tmp/ozbargain-radar-install.py
python3 /tmp/ozbargain-radar-install.py --agent codex
```

Claude Code 将最后一项改为 `--agent claude`；Antigravity 改为 `--agent antigravity`。Windows 可下载 [install.py](https://raw.githubusercontent.com/Cui-Owen/ozbargain-radar/main/install.py) 执行 `py install.py --agent codex`。

| 助手 | 默认安装位置 |
| --- | --- |
| Codex | `~/.agents/skills/ozbargain-radar` |
| Claude Code | `~/.claude/skills/ozbargain-radar` |
| Antigravity | `~/.gemini/config/skills/ozbargain-radar` |

## 使用

在对话中直接向助手提问：

```text
用 ozbargain-radar 查今天 24 小时的澳洲优惠，含低票新帖，按品类分表展示。
找最近电脑配件和游戏的优惠，分别看最新和热门。
看看 Coles 和 Woolworths 本周半价帖子，给出单位价。
分析这个 OzBargain 帖子：值不值得买，评论里有没有避坑点？
```

也可在技能目录直接运行 CLI：

```bash
python3 scripts/ozb.py scan --save-tmp
python3 scripts/ozb.py scan --cat computing,gaming --hours 48 --save-tmp
python3 scripts/ozb.py scan --store amazon.com.au --query "ssd"
python3 scripts/ozb.py scan --popular
python3 scripts/ozb.py groceries --half-price-only
python3 scripts/ozb.py detail 981477
python3 scripts/ozb.py render --snapshot /tmp/ozbargain-radar/snapshot-xxx.json --notes -
```

## 云端 Agent 只读中继（配合 Tailscale）

若在云端沙盒（如 Meta Muse）运行本 skill，数据中心出口 IP 常会触发 OzBargain 的 Cloudflare `403`。可在家用/住宅网络机器上启动纯标准库只读中继，并通过 `tailscale serve` 仅在私有 Tailnet 内暴露：

```bash
# 1. 在住宅网络主机上启动只读中继（默认仅监听 127.0.0.1:8765，内置 15 分钟缓存）
python3 scripts/ozb_relay.py --host 127.0.0.1 --port 8765 --token-file ~/.config/ozbargain-radar/relay.token

# 2. 通过 Tailscale Serve 仅在私有 Tailnet 暴露（非公网）
tailscale serve --bg http://127.0.0.1:8765

# 3. 在云端 Agent（如 Muse）中一次性写入中继配置
python3 scripts/ozb.py config --relay https://<your-node>.<your-tailnet>.ts.net --token "<your-token>"
```

之后所有 `scan` / `groceries` / `detail` 命令将自动经由中继拉取数据并保留完整的本地快照与 `render` 渲染流程；加 `--direct` 可临时切回直连。

## 更新与测试

```bash
python3 ~/.agents/skills/ozbargain-radar/install.py --agent codex
python3 -m unittest discover -s tests -v
```

固定版本可加 `--ref v2.0.0`；回到持续更新版加 `--ref main`。所有运行期临时快照均写入系统临时目录（`tempfile.gettempdir()/ozbargain-radar`），不会弄脏本地 Git 仓库。

MIT © Cui-Owen。独立社区项目。
