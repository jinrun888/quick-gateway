# 账号池（accounts.json）

网关的输入就是这个文件。本文说明格式和每个字段怎么来。

---

## 1. 最小格式

```json
[
  {
    "idx": 1,
    "accountId": "502244073165",
    "csrf": "4E8R0AqhF7IzX28Iz0QcmL/XlV3h2oUosiAoDo0+ZeI=",
    "cookies": [
      {"name": "aws-ds-access-token", "value": "...", "domain": ".aws.amazon.com", "path": "/"},
      {"name": "qs-nonce", "value": "...", "domain": ".quick.aws.com", "path": "/"}
    ]
  }
]
```

| 字段 | 必需 | 说明 |
|---|---|---|
| `idx` | ✅ | 内部编号，唯一 |
| `accountId` | ✅ | 账号 ID（URL 里的数字串） |
| `csrf` | ✅ | `mbtc` 令牌，会轮换 |
| `cookies` | ✅ | 完整 cookie 数组，**必须含 `aws-ds-access-token`** |
| `email` | 建议 | 便于排查 |
| `pwd` | 建议 | 重新登录要用 |
| `quota` | 可选 | 额度与限流状态，网关会自动更新 |
| `csrfAt` | 可选 | 上次刷新时间（ISO） |
| `profile` | 可选 | 浏览器 profile 路径 |

---

## 2. 关键 cookie

| cookie | 作用 |
|---|---|
| `aws-ds-access-token` | **WS 握手必需** |
| `qs-nonce` | 缺了新建连接会 302 |
| `JSESSIONID` | 会话 |
| `awsc-authTimer` | 会话计时 |
| `aws-usi-authn` | 认证 |

**判断凭据有效的最低要求**：`aws-ds-access-token` + `csrf` 都在。

---

## 3. 凭据怎么来

两条路：

### 3.1 浏览器抓（当前实现）

```
登录 quick.aws.com → 进 /start/chat → 等 WebSocket 建起来
→ 从 WS URL 里取 mbtc（就是 csrf）→ 导出 ctx.cookies()
```

参考 `refresh_csrf.mjs`。

**注意**：新号首次进 chat 页要 **约 40 秒**才建立 WS，
等不够会抓到一堆空 cookie（见 TROUBLESHOOTING 3.2）。

### 3.2 OAuth（更优，尚未实现）

[magpie-aws-quick](https://github.com/httpdone/magpie-aws-quick) 的做法：

```
Quick 桌面端自带一个 Python 后端（quickwork-agent）
用 --outpost-only 跑起来后：
  GET /auth/sncs-session  → {id_token, ws_host, actor_arn, ...}
  GET /local/outpost-id   → 设备 id
```

**完全绕开 cookie，带 refresh_token 自动续期。**
这是更可持续的路线，欢迎 PR。

---

## 4. 额度和限流字段

网关会回写：

```json
"quota": {
  "availableMins": 262,
  "provisionedMins": 600,
  "isThrottled": false,
  "resumeInMin": null,
  "reason": "",
  "checkedAt": "2026-11-26T07:52:55Z"
},
"throttledUntil": null
```

见 [QUOTA.md](QUOTA.md)。

---

## 5. 刷新策略

### 不要按时间刷

实测凭据能活 **12 小时以上**（12 小时前的 csrf，握手仍 101）。
按 2.5 小时刷是白费功夫，而且「重新开浏览器会话」反而拿不到新 nonce。

### 按失败驱动刷

```python
# 扫槽，收集鉴权失败的账号
failed = [s.idx for s in slots
          if s.health == "bad" and any(k in s.last_err.lower()
              for k in ("auth", "302", "401", "csrf", "token"))]
if failed:
    run("node refresh_csrf.mjs " + ",".join(map(str, failed)))
    for slot in slots:
        if slot.idx in failed:
            slot.drop("auth")   # 下次请求自动重连
```

实测：1 个号 42 秒刷完。

### 刷不回来的情况

`缺关键 cookie: qs-nonce` = 会话彻底失效，只能**重新登录**。

---

## 6. BOM

`accounts.json` 可能被某些工具写成带 BOM 的版本。

**所有读取必须用 `utf-8-sig`**，否则 `json.load` 直接抛 `JSONDecodeError`，
网关全池 0 槽且不重启不恢复。

Node 侧：

```js
JSON.parse(fs.readFileSync('accounts.json', 'utf8').replace(/^\uFEFF/, ''))
```

**注意 Node 不支持 `utf8-sig` 这个编码名。**

---

## 7. 安全

这个文件是**明文凭据**，等于账号密码。

- 别提交到 git（见 `.gitignore`）
- 别放进公开的 docker 镜像
- 分享给朋友时考虑先脱敏

见 [SECURITY.md](SECURITY.md)。