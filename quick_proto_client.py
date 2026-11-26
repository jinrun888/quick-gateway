"""quick_proto_client.py —— 纯协议 Quick 客户端（已跑通）

必要条件（实测）:
  1. payload 必须是 CBOR byte string（0x59），不是 text string
  2. 必须补 flows_list_submitted_drafts
  3. 账号不能处于限流状态（连续连接过多会被静默断开）

握手顺序（照浏览器）:
  session_connect{session_id}      轻量
  session_list
  session_connect{"home"} + flags  完整
  workstreams_summary / federate_status / profile_spaces_list
  getMigrationStatus
  flows_list_submitted_drafts
  ← 等 session_established
  session_connect{thread} + flags
  session_connect{thread} + flags   重复一次
  dock_state_sync{thread}
  ← 等 session_created
  user_message{thread_id=thread}
"""
import json
import os
import time
import uuid
from urllib.parse import quote

import cbor2

from quick_client import HOST, decode_event, encode_event, load_account, parse_msg

# 内联附件上限（原始字节）；超过就走三段式上传
INLINE_LIMIT = int(os.environ.get("ATT_INLINE_LIMIT", "40000"))
from ws_min import MiniWS

def _load_proxies():
    """proxies.txt: host:port:user:pass 每行一条；QP_USE_PROXY=1 时按账号 idx 复用同一条 sticky 会话"""
    import os
    f = os.environ.get("PROXIES_FILE", "proxies.txt")
    if not os.path.exists(f):
        return []
    out = []
    for line in open(f, encoding="utf-8"):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        p = s.split(":")
        if len(p) < 4:
            continue
        out.append({"server": "http://%s:%s" % (p[0], p[1]), "username": p[2], "password": ":".join(p[3:])})
    return out


FLAGS = {
    "focus_only": True, "appVersion": "qbiz-web-bridge",
    "acp_first_text": 1, "user_notification": 1, "subtask_progress": 1,
    "external_agent_sign_in": 1, "recents_promotion": 1, "self_registering_connectors": 1,
}


class ProtoClient:
    def __init__(self, acc=None, idx=None):
        self.acc = acc or load_account(idx)
        self.account = self.acc["account"]
        self.csrf = self.acc["csrf"]
        self.cookie = self.acc["cookie"]
        self.ws = None
        self.thread = None
        self._buf = b""

    def connect(self, timeout=45):
        q = quote(self.csrf, safe="")
        wsid = str(uuid.uuid4())
        url = (
            f"/sn/account/{self.account}/wsproxy/service/"
            f"SpaceNeedleConversationService/operation/ChatBidirectionalStream"
            f"?wsproxy-protocol=rpc-v2-cbor&awsAccountId={self.account}"
            f"&surfaceType=WEB_EXPERIENCE&agentServiceType=UNIFIED_QUICK"
            f"&outpostId=web0&workingSessionId={wsid}&mbtc={q}"
        )
        hdrs = {
            "Cookie": self.cookie, "Origin": f"https://{HOST}",
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36"),
            "Accept-Language": "en-US",
            # 与浏览器抓包一致：第二段是「再编码一次」的 JSON（csrf 本身已 quote 过）
            "Sec-WebSocket-Protocol": "subprotocol-json, " + quote(json.dumps({"csrfToken": q}, separators=(",", ":")), safe=""),
        }
        import os
        proxy = None
        if os.environ.get("QP_USE_PROXY") == "1":
            plist = _load_proxies()
            if plist:
                proxy = plist[int(self.acc.get("idx", 0)) % len(plist)]
        self.ws = MiniWS(HOST, url, headers=hdrs, timeout=timeout, proxy=proxy)
        self.ws.connect()
        self.thread = str(uuid.uuid4())
        self.approvals = []

        self._send("session_connect", {"session_id": str(uuid.uuid4())})
        time.sleep(0.12)
        self._send("session_list", {"limit": 50, "profileGeneration": 0,
                                   "includePromotedSessions": True,
                                   "pageRequestId": int(time.time() * 1000) % 10**15})
        time.sleep(0.12)
        self._send("session_connect", {"session_id": "home", **FLAGS})
        time.sleep(0.12)
        self._send("workstreams_summary", {"workstream_ids": []})
        self._send("federate_status", {})
        self._send("profile_spaces_list", {})
        time.sleep(0.25)
        self._send("getMigrationStatus", {"clientSurface": "WEB_EXPERIENCE"})
        time.sleep(0.25)
        self._send("flows_list_submitted_drafts",
                   {"request_id": "flow-submitted-list-" + str(uuid.uuid4()), "payload": {}})

        ev = self._read(3.0, want={"session_established"})
        if "session_established" not in ev:
            raise ConnectionError(f"首页握手失败: {ev[:6]}")

        self._send("session_connect", {"session_id": self.thread, **FLAGS})
        time.sleep(0.12)
        self._send("session_connect", {"session_id": self.thread, **FLAGS})
        time.sleep(0.12)
        self._send("dock_state_sync", {"session_id": self.thread, "files": [], "focused_file": "",
                                      "sidebar_open": False, "surfaceType": "WEB_EXPERIENCE"})
        self._read(1.5)
        return self

    def _send(self, typ, payload):
        msg = json.dumps({"type": typ, "payload": payload}, ensure_ascii=False,
                         separators=(",", ":"))
        frame = encode_event(
            {":event-type": "rawInputEvent", ":content-type": "application/cbor",
             ":message-type": "event"},
            cbor2.dumps({"payload": msg.encode("utf-8")}),  # ← 必须 bytes
        )
        self.ws.send(frame)

    def _read(self, seconds, want=None):
        got = []
        t0 = time.time()
        while time.time() - t0 < seconds:
            try:
                self.ws.sock.settimeout(max(0.4, seconds - (time.time() - t0)))
                op, pl = self.ws.recv()
            except Exception:
                break
            if op == 0x8:
                got.append("CLOSE")
                break
            if op != 0x2:
                continue
            self._buf += pl
            while True:
                r = decode_event(self._buf)
                if not r:
                    break
                h, body, total = r
                self._buf = self._buf[total:]
                if h.get(":event-type") != "rawOutputEvent":
                    continue
                try:
                    m = parse_msg(body)
                except Exception:
                    continue
                t = m.get("type")
                if t and ("tool" in t or t in ("usage", "text_complete")):
                    last_text_ts = time.time()
                if t:
                    got.append(t)
                    setattr(self, "last_" + t, m)
            if want and want & set(got):
                break
        return got

    def stop(self):
        """让上游停止当前回合（客户端中断/超时时调用，省额度）"""
        try:
            self._send("stop_generation", {
                "thread_id": self.thread,
                "message_id": getattr(self, "_last_msg_id", ""),
            })
            return True
        except Exception:
            return False

    def new_thread(self):
        """换一个上游会话线程：避免无关请求在同一 slot 里互相串上下文"""
        try:
            self.thread = str(uuid.uuid4())
            self.approvals = []
            self._tool_sig = ""   # 新线程要重发全量规格
            self._send("session_connect", {"session_id": self.thread, **FLAGS})
            time.sleep(0.12)
            self._send("dock_state_sync", {
                "session_id": self.thread, "files": [], "focused_file": "",
                "sidebar_open": False, "surfaceType": "WEB_EXPERIENCE",
            })
            time.sleep(0.12)
            return True
        except Exception:
            return False

    def ask(self, text, agent_mode="fast", thinking="off", timeout=120, on_delta=None, attachments=None, raw_attachments=None, on_thinking=None,
                 tools=None, custom_prompt=None):
        t0 = time.time()
        # 装死检测阈值随输入长度自适应：大上下文首字本来就慢，固定 8s 会误杀
        _base = float(os.environ.get("QP_SILENT_SEC", "8"))
        _cap = float(os.environ.get("QP_SILENT_MAX", "90"))
        silent_limit = min(_cap, max(_base, len(text or "") / 1000.0))
        # 带图片/附件时上游要先处理图像，首字更慢，放宽到至少 45 秒
        if attachments or raw_attachments:
            silent_limit = max(silent_limit, float(os.environ.get("QP_SILENT_ATT", "45")))
        last_text_ts = t0
        # ★ 带附件必须开新线程：旧线程里已有的图片会和这次的混在一起，
        #   模型会去描述上一张图（实测过）
        if raw_attachments or attachments:
            try:
                self.new_thread()
            except Exception:
                pass
        # ★ 原始字节附件必须先处理（小图内联、大图走三段式），再发 user_message
        if raw_attachments:
            try:
                from attachments import Uploader
                import base64 as _b64
                up = None
                for ra in raw_attachments:
                    data = ra.get("data") or b""
                    if not data:
                        continue
                    name = ra.get("name") or "attachment"
                    mime = ra.get("mime") or "application/octet-stream"
                    if len(data) <= INLINE_LIMIT:
                        att = {
                            "type": "image" if mime.startswith("image/") else "file",
                            "name": name, "size": len(data), "mimeType": mime,
                            "data": "data:" + mime + ";base64," + _b64.b64encode(data).decode(),
                        }
                    else:
                        if up is None:
                            up = Uploader(self.acc)
                        att, _mode = up.send(data, name, mime, self.thread)
                        print(f"[att] 上传 {name} {len(data)}B -> {att.get('attachmentId')}", flush=True)
                    attachments = (attachments or []) + [att]
            except Exception as _e:
                print(f"[att] 附件处理失败: {_e}", flush=True)

        self._mid = "msg-" + uuid.uuid4().hex[:8]
        # 工具规格只在本线程首轮全量发送，后续只发精简提醒（省 token）
        if tools and os.environ.get("TOOL_SPEC_ONCE", "0") == "1":
            try:
                from tool_bridge import (build_tool_prompt, build_reminder,
                                         tools_signature)
                _sig = tools_signature(tools)
                if getattr(self, "_tool_sig", "") == _sig:
                    _note = build_reminder(tools)
                    self._tool_mode = "reminder"
                else:
                    _note = build_tool_prompt(tools)
                    self._tool_sig = _sig
                    self._tool_mode = "full"
                if _note:
                    text = (text or "") + "\n\n" + _note
            except Exception:
                pass
        self._send("user_message", {
            "traceId": str(uuid.uuid4()), "text": text,
            "send_origin": "composer", "had_physical_input": True,
            "appVersion": "qbiz-web-bridge",
            "acp_first_text": 1, "user_notification": 1, "subtask_progress": 1,
            "external_agent_sign_in": 1, "recents_promotion": 1,
            "self_registering_connectors": 1,
            "message_id": self._mid, "thread_id": self.thread,
            "agent_mode": agent_mode, "thinking_effort": thinking,
            "user_timezone": "Asia/Shanghai", "user_locale": "en-US",
            "custom_prompt": custom_prompt, "chat_agent_id": None, "auto_routing": False,
            "web_search_enabled": False, "direct_chat": False, "voice_mode": False,
            "voice_id": "matthew", "tts_speed": 1.1,
            **({"attachments": attachments} if attachments else {}),
        })
        parts, usage = [], {}
        t0 = time.time()
        while time.time() - t0 < timeout:
            try:
                self.ws.sock.settimeout(6)
                op, pl = self.ws.recv()
            except Exception:
                # 保活：每 25 秒发一次 WS ping，避免中间设备掐连接
                now_p = time.time()
                if now_p - getattr(self, "_last_ping", 0) > 25:
                    try:
                        self.ws.send(b"", opcode=0x9)
                    except Exception:
                        pass
                    self._last_ping = now_p
                continue
            if op == 0x8:
                raise ConnectionError("连接被关闭")
            if op != 0x2:
                continue
            self._buf += pl
            while True:
                r = decode_event(self._buf)
                if not r:
                    break
                h, body, total = r
                self._buf = self._buf[total:]
                if h.get(":event-type") != "rawOutputEvent":
                    continue
                try:
                    m = parse_msg(body)
                except Exception:
                    continue
                t = m.get("type")
                if t and ("tool" in t or t in ("usage", "text_complete")):
                    last_text_ts = time.time()
                if t == "text_delta":
                    d = (m.get("payload") or {}).get("delta", "")
                    if d:
                        parts.append(d)
                        last_text_ts = time.time()
                        if on_delta:
                            on_delta(d)
                elif t == "thinking_delta":
                    _th = (m.get("payload") or {}).get("delta", "")
                    if _th:
                        last_text_ts = time.time()
                        self.last_thinking = (getattr(self, "last_thinking", "") or "") + _th
                        if on_thinking:
                            try:
                                on_thinking(_th)
                            except Exception:
                                pass
                elif t == "text_complete":
                    tx = (m.get("payload") or {}).get("text") or ""
                    if tx and not parts:
                        parts.append(tx)
                elif t == "approval_list":
                    reqs = (m.get("payload") or {}).get("requests") or []
                    if reqs:
                        print(f"[approval] 收到 {len(reqs)} 个云端工具审批请求，自动拒绝", flush=True)
                        self.approvals.extend(reqs)
                        try:
                            self.deny_approvals(reqs, m.get("thread_id") or self.thread)
                        except Exception as e:
                            print(f"[approval] 拒绝失败: {e}", flush=True)
                elif t == "turn_usage":
                    usage = m.get("payload") or {}
                elif t == "message_complete":
                    _p = m.get("payload") or {}
                    # magpie 的规则：continuation_expected === true 表示本轮还没完
                    if _p.get("continuation_expected") is True:
                        continue
                    _tx = _p.get("text")
                    if _tx and not parts:
                        parts.append(_tx)
                    return "".join(parts), usage, time.time() - t0
            # 装死检测：迟迟没有任何内容/用量就直接判死，别等到 180s
            if (time.time() - last_text_ts) > silent_limit:
                try:
                    self.stop()
                except Exception:
                    pass
                raise ConnectionError("silent socket (no message_start)")
        return "".join(parts), usage, time.time() - t0


    def deny_approvals(self, requests, thread_id):
        """拒绝 Quick 想用云端工具的审批请求（逼它改用客户端工具）

        API 形态（从抓包推断）:
          POST /sn/account/<ACC>/qbsproxy/quicksight/accounts/<ACC>/invocations/
               store/sessions/<session>/approvals/<id>?_method=PUT
        """
        import requests as _rq
        base = (f"https://{HOST}/sn/account/{self.account}"
                f"/qbsproxy/quicksight/accounts/{self.account}/invocations"
                f"/store/sessions/{thread_id}/approvals")
        hdrs = {
            "cookie": "; ".join(f"{c[0]}={c[1]}" for c in getattr(self, "cookie_pairs", []))
                      if hasattr(self, "cookie_pairs") else "",
            "content-type": "application/json",
            "origin": f"https://{HOST}",
            "user-agent": UA,
        }
        cookie_str = getattr(self, "cookie", None) or self._cookie_header()
        if cookie_str:
            hdrs["cookie"] = cookie_str
        q = f"?_method=PUT&mbtc={quote(self.csrf, safe='')}"
        for req in requests:
            rid = req.get("request_id") or req.get("id") or req.get("approval_id")
            if not rid:
                continue
            for payload in ({"action": "deny"}, {"decision": "deny"}, {"approved": False}):
                try:
                    r = _rq.post(base + "/" + str(rid) + q, headers=hdrs,
                                 json=payload, timeout=15)
                    print(f"[approval] deny {rid} -> {r.status_code}", flush=True)
                    if r.status_code < 300:
                        break
                except Exception as e:
                    print(f"[approval] deny 异常: {str(e)[:50]}", flush=True)

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


if __name__ == "__main__":
    import sys
    idx = int(sys.argv[1]) if len(sys.argv) > 1 else 4
    n = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    tier = sys.argv[3] if len(sys.argv) > 3 else "fast"

    t_conn = time.time()
    c = ProtoClient(idx=idx).connect()
    print(f"✅ 连上 (耗时 {time.time()-t_conn:.2f}s) idx={idx} tier={tier}")

    for i in range(n):
        txt, u, dt = c.ask(f"Reply with exactly: P{i}", agent_mode=tier)
        print(f"  [{i+1}] {dt*1000:.0f}ms  {txt!r}  model={u.get('resolved_model_id')} "
              f"tok={u.get('input_tokens')}/{u.get('output_tokens')} cost={u.get('cost_usd')}")
    c.close()