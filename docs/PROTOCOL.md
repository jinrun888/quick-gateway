# WebSocket 协议

本文记录 Quick 对话服务的私有协议细节。**基于逆向客户端行为得到，非官方文档。**

---

## 1. 连接

```
wss://quick.aws.com/sn/account/<ACC>/wsproxy/service/SpaceNeedleConversationService
    /operation/ChatBidirectionalStream
    ?wsproxy-protocol=rpc-v2-cbor
    &awsAccountId=<ACC>
    &surfaceType=WEB_EXPERIENCE
    &agentServiceType=UNIFIED_QUICK
    &outpostId=web0
    &workingSessionId=<uuid>
    &mbtc=<csrf>
```

| 参数 | 说明 |
|---|---|
| `ACC` | 账号 ID（URL 里的那串数字） |
| `mbtc` | CSRF 令牌，会轮换，来自 WS URL 本身 |
| `workingSessionId` | 每次新建连接随机 UUID |
| `outpostId` | 设备标识，Web 端固定 `web0` |
| `awsAccountId` | 同 `ACC` |

**握手必须带 cookie，关键是 `aws-ds-access-token`。**
缺 `qs-nonce` 时新建连接会 302。

---

## 2. 帧格式

### 上行（客户端 → 服务端）

二进制帧，CBOR 编码：

```
{"type": "<事件名>", "payload": {...}}
```

**注意**：payload 里的字符串必须是 **byte string（CBOR major type 2，首字节 `0x59`）**，
不是 text string（`0x79`）。用 text 会被拒。

### 下行（服务端 → 客户端）

AWS event-stream 格式，每个事件带 `:event-type` 头。

我们关心的是 `rawOutputEvent`，其 body 是 CBOR，
解码后形如：

```json
{"type": "text_delta", "payload": {"delta": "..."}}
```

---

## 3. 上行事件

### 3.1 `user_message`

```json
{
  "traceId": "<uuid>",
  "text": "<最终 prompt，工具说明放最末尾>",
  "send_origin": "composer",
  "had_physical_input": true,
  "appVersion": "qbiz-web-bridge",
  "acp_first_text": 1,
  "user_notification": 1,
  "subtask_progress": 1,
  "external_agent_sign_in": 1,
  "recents_promotion": 1,
  "self_registering_connectors": 1,
  "message_id": "msg-<hex8>",
  "thread_id": "<线程 uuid>",
  "agent_mode": "fast | balanced | smart",
  "thinking_effort": "off | low | medium | high",
  "user_timezone": "Asia/Shanghai",
  "user_locale": "en-US",
  "custom_prompt": null,
  "chat_agent_id": null,
  "auto_routing": false,
  "web_search_enabled": false,
  "direct_chat": false,
  "voice_mode": false,
  "voice_id": "matthew",
  "tts_speed": 1.1
}
```

| 字段 | 说明 |
|---|---|
| `agent_mode` | 决定上游模型档位 |
| `text` | 单条最多 **64KB**，超了要截断 |
| `custom_prompt` | **系统提示专用字段**（见下） |
| `thread_id` | 同一线程共享上下文 |
| `web_search_enabled` | 我们固定 `false` |

### 3.2 `custom_prompt` 字段

这是**专用系统提示位**（参考 magpie-aws-quick 的验证结论）。

- 放在 `text` 里 = 用户输入，容易被安全过滤 / 被当成"粘贴的配置"
- 放在 `custom_prompt` = 系统提示，模型更容易遵守

**实测**：把工具协议从这里传，配合「拒绝检测 + 重试」，成功率明显提升。
但单独用它不会自动变好，还是要配合检测重试。

### 3.3 必须发的 `flows_list_submitted_drafts`

不发这个事件，会话状态不完整，后续行为异常。

### 3.4 `stop_generation`

客户端中断时发这个，让上游停止当前回合。
**不发的话上游会继续跑完，白烧额度。**

---

## 4. 下行事件

| 事件 | payload | 说明 |
|---|---|---|
| `text_delta` | `{delta}` | 正文增量 |
| `thinking_delta` | `{delta}` | 思考增量 |
| `tool_start` | `{...}` | Quick 自己调工具（我们不用） |
| `tool_result` | `{...}` | 同上 |
| `turn_usage` | `{input_tokens, output_tokens, cache_read_tokens, resolved_model_id}` | 用量 |
| `message_complete` | `{text, tool_calls, initiator, kernel_thread_id}` | 回合结束 |
| `text_complete` | `{text}` | 全文（兜底用） |
| `approval_list` | `{...}` | 需要审批的操作 |

### 4.1 回合结束判定

```python
if payload.get("continuation_expected") is True:
    continue          # 本轮还没完
return text           # 结束
```

我们实测多数响应里没有 `continuation_expected` 字段（等价于结束），
但按这条规则判断更稳（借鉴 magpie-aws-quick）。

### 4.2 `resolved_model_id` 必须校验

`turn_usage` 里会返回上游**实际使用的模型**。

我们做过**硬校验**：如果返回的模型和请求的不一致，直接返回 502。
原因：某些中转会偷偷路由到便宜模型，不校验就发现不了。

---

## 5. 模型档位

| `agent_mode` | 实际模型 |
|---|---|
| `fast` | `us.anthropic.claude-haiku-5-5` |
| `balanced` | `us.anthropic.claude-sonnet-5-5` |
| `smart` | `us.anthropic.claude-opus-5-5` |

---

## 6. 额度接口

```
GET /sn/account/<ACC>/qbsproxy/quicksight/agenticmetering/v1/
    get-available-entitlement-units
    ?unitType=AUTOMATION_AGENT_HOUR_UNIT
    &mbtc=<csrf>
```

响应（关键字段）：

```json
{
  "entitlements": [{
    "numMinsAvailable": 262,
    "numMinsProvisioned": 600,
    "overageAllowed": false,
    "rateLimitStatus": {
      "consumptionPercentage": 100,
      "estimatedMinutesToResume": 132,
      "isThrottled": true,
      "reason": "ROLLING_WINDOW_LIMIT_EXCEEDED"
    }
  }],
  "subscriptionMetadata": {
    "freeTrialMetadata": {"expiryDate": 1798017811.0, "status": "ACTIVE"},
    "subscriptionType": "QUICK_LITE_FREE_TRIAL"
  }
}
```

计费单位是 **agent 运行分钟**，不是 token。600 分钟 / 号。

`rateLimitStatus` 是**独立于额度**的滚动窗口限流，详见 [QUOTA.md](QUOTA.md)。

---

## 7. 附件（三段式）

小图（≤ 40000 B）直接内联：

```json
{"user_message": {"payload": {"attachments": ["data:image/png;base64,..."]}}}
```

大图要三段式：

```
① POST /sn/account/{ACC}/qbsproxy/qs-file-proxy/accounts/{ACC}/attachments/presigned-url
② DLP 检查：/quicksight/dlp/internal
③ 投递：invocations/rpc?innerPath=files/upload/{thread}
```

QBS 代理基址：`/sn/account/{ACC}/qbsproxy/{服务名}`

**带附件必须换新线程**，否则多张图会串。

---

## 8. 心跳

每 25 秒发一次 WS 层 ping（opcode `0x9`），防止中间设备掐空闲连接。

```python
self.ws.send(b"", opcode=0x9)
```
