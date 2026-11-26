# 安全与密钥管理

这个项目会接触到**账号凭据**，处理不当会直接丢号。

---

## 1. 绝对不要提交的东西

```gitignore
accounts.json          # 明文凭据（账号 + csrf + cookies）
*.log                  # 可能含 cookie
qprofiles/             # 浏览器 profile，含完整登录态
proxy.txt              # 代理账号密码
pool*.json             # 邮箱池（含取码 key）
qr_*.json              # 注册结果（含 csrf）
.env
```

**一次误提交就是永久泄露**（git 历史清不干净）。

---

## 2. 本项目的脱敏约定

所有敏感项都走环境变量，源码里不留：

| 环境变量 | 用途 |
|---|---|
| `FALLBACK_KEY` | 备用上游密钥 |
| `CLASH_SECRET` | 本地 Clash API 密钥 |
| `PROXY_FILE` | 代理列表路径 |
| `QUICK_ACCOUNTS` | 账号池路径 |

**代码里不允许出现**：

- 任何以 `sk-` 开头的字符串
- 真实域名/账号
- 绝对路径（如 `C:\Users\<name>\...`）
- 个人邮箱

提交前自查：

```powershell
# 自己跑一遍
git diff --cached | Select-String 'sk-[A-Za-z0-9]{20,}|@icloud\.com|C:\\Users\\'
```

---

## 3. 如果你 fork 了自己用

### 3.1 用环境变量而不是配置文件

```powershell
$env:FALLBACK_KEY = "sk-xxxx"
$env:QUICK_ACCOUNTS = "D:\my\accounts.json"
```

### 3.2 账号池放仓库外面

```powershell
python proto_gateway2.py 8820 --conns 2
# 默认读同目录 accounts.json，也可以：
$env:QUICK_ACCOUNTS = "E:\secrets\accounts.json"
```

### 3.3 分享 / 提 issue 前脱敏

贴日志时至少要去掉：

- 邮箱 → `user***@example.com`
- accountId → 前 4 位 + `****`
- csrf → 前 4 位 + `****`
- cookies → 只保留 **cookie 名字**，不要值
- 代理 → `host:port`，不要账号密码

我们提供了一个脱敏思路：

```python
def mask(acc):
    return {
        "idx": acc["idx"],
        "accountId": str(acc["accountId"])[:4] + "****",
        "csrf": (acc.get("csrf") or "")[:4] + "****",
        "cookies": [c["name"] for c in acc.get("cookies") or []],  # 只要名字
    }
```

---

## 4. 网关本身的鉴权

默认**不鉴权**（只监听 `127.0.0.1`，本地信任）。

要暴露到局域网/公网时必须加：

```powershell
python proto_gateway2.py 8820 --conns 2 --api-keys "sk-local-1,sk-local-2"
```

然后客户端带 `Authorization: Bearer sk-local-1`。

**注意**：加了鉴权 `AUTH` 头之后，`/admin/*` 也要带，否则 401。

---

## 5. 凭据泄露了怎么办

1. **立刻**把号从池子里摘掉
2. 去 Quick 登出该设备（会失效 access token）
3. 改密码
4. 如果代理凭据泄露 → 服务商后台改密码

csrf 和 access token 不会永久有效（会轮换），但 cookie 有效期可能很长。

---

## 6. 关于合规

本项目逆向的是官方客户端的**私有协议**（非公开 API）。

- 可能违反服务条款
- 账号可能被限流或封禁
- 请自行评估，风险自担

**仅供技术研究与学习使用，不要用于商业转售。**