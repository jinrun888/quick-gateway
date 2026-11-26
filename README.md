# Quick Gateway

把 **Amazon Quick（AWS Quick / QuickSuite）** 的账号变成标准的 **OpenAI / Anthropic 兼容 API**，
让 Claude Code、Codex、Cline、Continue 这类客户端可以直接用。

**纯协议实现**：不抓包、不装插件、不改客户端，直接跑 Quick 桌面端的 WebSocket 协议。

```
Claude Code ──(Anthropic /v1/messages)──▶ 本网关 ──(CBOR over WebSocket)──▶ AWS Quick
Codex       ──(OpenAI /v1/chat/completions)──┘
```

---

## 特性

| 能力 | 状态 |
|---|---|
| 双协议（OpenAI + Anthropic） | ✅ |
| 工具调用（Function Calling） | ✅ 含流式增量解析 |
| 图片识别（小图内联 + 大图三段式上传） | ✅ |
| 思考过程透传（thinking_delta） | ✅ |
| 真流式输出（SSE） | ✅ |
| 多账号号池 + 会话钉槽 | ✅ |
| 额度感知 + 滚动窗口限流感知 | ✅ |
| 凭据自动刷新（失败驱动） | ✅ |
| 备用上游自动切换 | ✅ |
| 单实例锁 | ✅ |
| WebUI 监控 | ✅ |

---

## 快速开始

### 1. 环境

```
Windows 10/11（也可以改到 Linux，见 FAQ）
Python 3.10+
Node.js 18+
Playwright（用于抓 cookies）
```

```powershell
pip install -r requirements.txt
npm install playwright
npx playwright install chromium
```

### 2. 准备账号

需要一个 `accounts.json`，格式见 [docs/ACCOUNTS.md](docs/ACCOUNTS.md)。

最少需要 `idx / accountId / csrf / cookies` 四项。

### 3. 启动

```powershell
# Windows
.\start_gateway.ps1

# 或者手动
python proto_gateway2.py 8820 --conns 2
```

看到这个就成功了：

```json
{"ok": true, "slots": 176, "usable": 39, "accounts": 88}
```

### 4. 接客户端

**Claude Code** — `~/.claude/settings.json`：

```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:8820",
    "ANTHROPIC_AUTH_TOKEN": "any-non-empty",
    "ANTHROPIC_MODEL": "claude-opus-5-5",
    "ANTHROPIC_SMALL_FAST_MODEL": "claude-opus-5-5"
  }
}
```

**OpenAI 兼容客户端**：

```
Base URL: http://127.0.0.1:8820/v1
API Key : 任意非空
Model   : opus / sonnet / haiku（别名）或 claude-opus-5-5 等全名
```

---

## Linux / 服务器部署

网关本体是跨平台的，**但工具链有历史包袱**（我们踩过并已修）。

### 最小部署（只跑网关）

`ash
# 1. 依赖
apt-get install -y python3-pip
pip3 install -r requirements.txt

# 2. 账号池
cp accounts.example.json accounts.json   # 按 docs/ACCOUNTS.md 填

# 3. 启动
chmod +x start_gateway.sh
./start_gateway.sh

# 4. 验证
curl -s localhost:8820/health
`

### 凭据自动刷新需要 Node

`ash
apt-get install -y nodejs npm
npm i playwright
npx playwright install chromium
`

**没装 Node 也能跑网关**，只是 /health 里 
efresh_available 会是 alse，
凭据用完后需要手工刷新（在别的机器上刷完再同步 ccounts.json）。

启动时会明确提示：

`
[refresh] 自动刷新不可用（没装 node）—— 网关照常工作，但凭据用完后需要手工刷新
`

### 服务器上的注意事项

| 事项 | 说明 |
|---|---|
| 端口只监听 127.0.0.1 | 要对外必须自己加反代（nginx/caddy） |
| 加 --api-keys | 对外暴露时**必须**加，否则谁都能白用你的号 |
| 单实例锁 | 换成了 os.kill(pid, 0)，Linux 上正常工作 |
| 凭据文件权限 | chmod 600 accounts.json |
| 时区 | TZ=Asia/Shanghai 可选，只影响日志 |

### systemd 示例

`ini
[Unit]
Description=Quick Gateway
After=network.target

[Service]
Type=simple
User=quick
WorkingDirectory=/opt/quick-gateway
Environment=QUICK_ACCOUNTS=/opt/quick-gateway/accounts.json
Environment=AUTO_REFRESH=1
ExecStart=/usr/bin/python3 proto_gateway2.py 8820 --conns 2 --api-keys YOUR_KEY
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
`

---

## 端点

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/v1/chat/completions` | OpenAI 兼容 |
| POST | `/v1/messages` | Anthropic 兼容 |
| POST | `/v1/messages/count_tokens` | Token 估算 |
| GET | `/v1/models` | 模型列表 |
| GET | `/health` | 健康检查（含真实可用数） |
| GET | `/admin/quota` | 每号额度 + 限流状态 |
| GET | `/admin/stats` | 槽位统计 |
| GET | `/admin/requests` | 请求审计 |
| GET | `/` | WebUI |

### `/health` 字段说明

```json
{
  "slots": 176,          // 总槽位（账号 × 连接数）
  "ready": 1,            // 已建立连接的槽
  "usable": 39,          // ★ 真正有额度且未被限流的账号数
  "usable_slots": 78,    // ★ 折算可用槽
  "expiring": 39,        // csrf 超过 12 小时的账号数
  "throttled": 0,        // 限流中的账号数
  "accounts": 88,
  "refresh": {"runs": 1, "refreshed": 1, "last": "19:49:24"}
}
```

**看 `usable`，不要看 `slots`。**

---

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `QUICK_ACCOUNTS` | `accounts.json` | 账号池路径 |
| `TOOL_SPEC_ONCE` | `0` | 工具规格只发首轮（省 token，见 docs） |
| `AUTO_REFRESH` | `1` | 凭据自动刷新开关 |
| `REFRESH_MIN` | `8` | 刷新扫描间隔（分钟） |
| `REFRESH_STALE_H` | `0` | 长周期兜底阈值，0 = 只按失败刷 |
| `CSRF_WARN_HOURS` | `12` | `/health` 里 expiring 的阈值 |
| `QP_SILENT_ATT` | `45` | 带附件时的静默超时（秒） |
| `FALLBACK_BASE` | 空 | 备用上游地址 |
| `FALLBACK_KEY` | 空 | 备用上游密钥 |
| `FALLBACK_FORCE` | `0` | 1 = 强制走备用 |

---

## 文档

| 文档 | 内容 |
|---|---|
| [docs/PROTOCOL.md](docs/PROTOCOL.md) | WebSocket 协议细节（帧格式、事件、字段） |
| [docs/TOOL_CALLS.md](docs/TOOL_CALLS.md) | 工具调用怎么打通（含踩坑记录） |
| [docs/QUOTA.md](docs/QUOTA.md) | 额度计算与滚动窗口限流 |
| [docs/ACCOUNTS.md](docs/ACCOUNTS.md) | 账号池格式与凭据获取 |
| [docs/REGISTRATION.md](docs/REGISTRATION.md) | 批量注册流程 |
| **[docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md)** | **我们遇到过的所有问题及解法** |
| [docs/SECURITY.md](docs/SECURITY.md) | 密钥管理与脱敏 |

---

## 已知问题

见 [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md)，里面记录了我们踩过的每一个坑：

- 工具说明放开头会被安全过滤拦掉
- 大图必须走三段式上传
- 新号首屏要等 40 秒才建 WS
- 滚动窗口限流（额度没用完也会被拒）
- `message_complete` 的 `continuation_expected` 判断
- BOM 导致全池 0 槽
- 两个实例共用号池导致 `stream ended before completion`
- Windows 下 `claude` 传中文提示词被编码破坏
- 等等

---

## 参与

欢迎 Issue / PR，见 [CONTRIBUTING.md](CONTRIBUTING.md)。

遇到问题请先翻 [TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md)。

---

## 免责声明

本项目仅用于**技术研究与个人学习**，逆向的是官方客户端使用的私有协议（非公开 API）。

- 使用前请确认符合你所在地区法律与服务条款
- 账号可能被限流或封禁，风险自担
- 不要用于商业转售

作者不对任何使用后果负责。

---

## License

MIT