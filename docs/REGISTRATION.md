# 批量注册

把「开邮箱 → 过 AWS 注册页 → 收验证码 → 落 profile → 抓凭据」做成流水线。

---

## 1. 流程

```
① 建邮箱（iCloud 隐私邮箱 / 真实域名邮箱）
② 住宅代理 → 打开 AWS Quick 注册页
③ 填邮箱 → 填姓名 → 等验证码 → 填码
④ 建 Builder ID → 进 Quick → 抓 cookies + csrf
⑤ 读额度 → 写入 accounts.json
```

---

## 2. 邮箱输入格式

支持两种：

```json
[
  {"email": "xxx+suffix@icloud.com",
   "url": "https://mail.example.com/api/v1/code?key=..."}
]
```

或文本：

```
邮箱----https://取码接口
```

取码接口要返回类似：

```json
{"code": "123456", "success": true}
```

---

## 3. 跑起来

```powershell
# 先单号验证链路
$env:HEADLESS="1"
$env:POOL_FILE="pool.json"
$env:BASE_IDX="1000"
$env:RELAY="http://user:pass@host:port"
node signup_profile.mjs 1000

# 补 csrf（新号首屏要等 40 秒，单独跑）
node grab_csrf_long.mjs 1000

# 批量（多并发）
python run_signup_10.py --workers 8 --pool pool.json --base-idx 2000
```

---

## 4. 参数

| 参数 | 说明 |
|---|---|
| `--workers` | 并发数（3-10，见下） |
| `--pool` | 邮箱池文件 |
| `--base-idx` | 起始编号（避免和已有 profile 冲突） |
| `--budget` | 每号重试次数，默认 3 |

环境变量：

| 变量 | 说明 |
|---|---|
| `CODE_GAP_SEC` | 取码轮询间隔，默认 15 |
| `RELAY` | 住宅代理 |
| `POOL_FILE` / `BASE_IDX` | 传给 `signup_profile.mjs` |

---

## 5. 并发怎么选

| 并发 | 成功率 | 出号速度 | 主要失败原因 |
|---|---|---|---|
| 3 | 57% | 0.29 个/分 | 代理断 |
| 10 | 13-16% | **0.5 个/分** | CAPTCHA / 代理断 / 页面超时 |

**10 并发绝对更快，但 CAPTCHA 触发率明显上升。**

推荐：**8 并发起步**，观察 CAPTCHA 比例再调。

---

## 6. 三个必须知道的限制

### 6.1 注册必须走住宅 IP，登录必须直连

方向相反：

| 操作 | 路由 |
|---|---|
| 新号注册 | 住宅代理（直连弹 CAPTCHA） |
| 已有号登录 | 直连（住宅代理弹 CAPTCHA） |

### 6.2 取码轮询别太快

```
6 秒  → 服务商会临时封 key（403 无效的 API Key）
15 秒 → 稳定
25 秒 → 10 并发下推荐
```

**403 是临时的**，冷却后恢复。

### 6.3 一次性邮箱域名会被拦

```
Error ERR-837 - Sorry, there was an error processing your request.
Type: Signup
```

AWS 在创建 Builder ID 时查域名信誉。
必须用**真实域名**（iCloud / Outlook / 自建域名邮箱）。

---

## 7. 代理体检

换完代理先验证再开跑：

```powershell
python check_proxy.py --file proxy.txt --n 8
```

判定：

| 返回 | 含义 |
|---|---|
| `200` + 出口 IP | ✅ 可用 |
| `403 ... auth fail` | 账号密码失效，去后台重新复制 |
| `403 ... forbidden ip=` | 源 IP 不在白名单 |
| `502` / 超时 | 本地中转（Clash）没开 |

---

## 8. 产出

每个号生成：

```
qr_<idx>.json          注册结果（含 accountId、csrf、quota）
qprofiles/q_<idx>/     浏览器 profile（后续刷新凭据要用）
```

成功后自动追加进 `accounts.json`。

---

## 9. 失败原因对照

| 现象 | 原因 | 处理 |
|---|---|---|
| `ERR_TUNNEL_CONNECTION_FAILED` | 代理行失效 | 自动换行重试 |
| `CAPTCHA` | AWS 人机验证 | 换 IP；降并发 |
| `未收到验证码` | 取码接口被限流 | 加大 `CODE_GAP_SEC` |
| `locator.waitFor Timeout` | 页面加载慢 | 加大超时；降并发 |
| `ERR-837` | 邮箱域名被拦 | 换真实域名 |
| `TIMEOUT` | 流程卡住 | 重试 |