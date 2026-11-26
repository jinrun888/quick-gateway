# 额度与限流

Quick 的额度体系和我们直觉里的「token 配额」完全不同，踩过不少坑。

---

## 1. 计费单位

```
AUTOMATION_AGENT_HOUR_UNIT —— agent 运行分钟
```

- 每个免费号 **600 分钟**（10 小时）
- 30 天试用期（`QUICK_LITE_FREE_TRIAL`）
- `overageAllowed: false` —— 用完就是拒绝，不会自动超额

**不是按 token 算。** 一次带 22 个工具、几十 KB 上下文的长回合，
可能吃掉好几分钟。

---

## 2. 两种限制，别混淆

### 2.1 总配额

```json
{"numMinsAvailable": 262, "numMinsProvisioned": 600}
```

### 2.2 滚动窗口限流（关键）

```json
"rateLimitStatus": {
  "consumptionPercentage": 100,
  "estimatedMinutesToResume": 132,
  "isThrottled": true,
  "reason": "ROLLING_WINDOW_LIMIT_EXCEEDED"
}
```

**额度还剩一半，也会被拒。**

短时间高强度调用会触发。我们抽 15 个号，6 个处于限流状态。

---

## 3. 怎么处理限流

### 3.1 派单时跳过

```python
cands = [s for s in slots
         if s.cooldown <= now and not s.lock.locked()
         and not self.is_throttled(s.idx)]
```

### 3.2 命中就冷却 + 换号

```python
if looks_throttled(text):          # "usage limit" / "rate limit" 等
    q = check_quota(account)
    minutes = q.get("resumeInMin") or 30
    mark_throttled(idx, minutes)   # 用真实恢复时间，不是拍脑袋
    continue                       # 换下一个号重试
```

### 3.3 持久化

限流状态写回账号池（`throttledUntil` ISO 时间），
网关启动时预加载，避免重启后又撞已知限流的号。

---

## 4. `/health` 要看 `usable`

```json
{
  "slots": 176,        // 账号 × 连接数，没意义
  "ready": 1,          // 握手成功的槽，也不代表能用
  "usable": 39,        // ★ 额度>0 且未限流的账号数
  "usable_slots": 78,  // ★ 折算槽位
  "throttled": 0,      // 限流中的账号数
  "expiring": 39       // csrf 超过 12 小时的账号数
}
```

**别再拿 `slots` 当容量。**

---

## 5. 查额度的代码

```python
def check(acc):
    url = (f"https://quick.aws.com/sn/account/{acc['accountId']}"
           f"/qbsproxy/quicksight/agenticmetering/v1/"
           f"get-available-entitlement-units"
           f"?unitType=AUTOMATION_AGENT_HOUR_UNIT&mbtc={quote(acc['csrf'])}")
    r = requests.get(url, headers={"cookie": cookie_str}, timeout=25)
    e = r.json()["entitlements"][0]
    rl = e.get("rateLimitStatus") or {}
    return {
        "availableMins": e["numMinsAvailable"],
        "isThrottled": bool(rl.get("isThrottled")),
        "resumeInMin": rl.get("estimatedMinutesToResume"),
        "reason": rl.get("reason"),
    }
```

批量刷新用线程池，8-12 并发比较合适。

---

## 6. 实测消耗参考

| 场景 | 大致消耗 |
|---|---|
| 一轮简单对话（1K 上下文） | 0.1-0.3 分钟 |
| 一轮带 22 工具（50K 上下文） | 1-5 分钟 |
| 一轮带大图 | 2-6 分钟 |
| 一晚上高并发压测（50 号） | **几百小时** |

**结论：别拿生产号池做压测。** 我们一次压测烧掉了 280 小时。

---

## 7. 恢复

- 总配额用完：不可恢复（试用只有一次）
- 滚动窗口限流：等 `estimatedMinutesToResume` 分钟，**会自己恢复**

所以「额度为 0」和「限流中」要分开对待：
前者是永久损失，后者只是一时。