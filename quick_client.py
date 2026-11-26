"""quick_client.py —— 纯协议 Quick 客户端（WebSocket 直连，不用浏览器）

依赖: ws_min.py（自写 WS）、cbor2
鉴权: qauth.json 里的全部 cookie + CSRF token
"""
import json
import struct
import time
import uuid
import zlib
from urllib.parse import quote

import cbor2

from ws_min import MiniWS

ACC = "486243787769"
CSRF_RAW = "d8qMo8I0IQDcuvmKsAOQxSOnCqF3jakQyONHow5uo70="
HOST = "quick.aws.com"


def load_account(idx=None):
    """从 accounts.json 取一个号（推荐）；没有就回退到 qauth.json"""
    import os
    if os.path.exists("accounts.json"):
        try:
            lst = json.load(open("accounts.json", encoding="utf-8-sig"))
            if idx is not None:
                hit = [x for x in lst if int(x["idx"]) == int(idx)]
                lst = hit or lst
            cand = [x for x in lst if x.get("csrf") and x.get("cookies")]
            if cand:
                a = cand[0]
                ck = "; ".join(f"{c['name']}={c['value']}" for c in a["cookies"]
                               if c["domain"].endswith("quick.aws.com")
                               or c["name"] in ("EXP_cf772eebbe_identity", "AMP_cf772eebbe"))
                return {"account": a["accountId"], "csrf": a["csrf"], "cookie": ck, "idx": a["idx"],
                        "email": a.get("email")}
        except Exception:
            pass
    return {"account": ACC, "csrf": CSRF_RAW, "cookie": load_cookies(), "idx": None, "email": None}


def load_cookies(path="qauth.json"):
    ck = json.load(open(path, encoding="utf-8-sig"))
    keep, out = set(), []
    for c in ck["cookies"]:
        d = c["domain"]
        if d.endswith("quick.aws.com") or c["name"] in ("EXP_cf772eebbe_identity", "AMP_cf772eebbe"):
            out.append(f"{c['name']}={c['value']}")
    return "; ".join(out)


# ---------- EventStream ----------
def encode_event(headers, payload):
    hdr = b""
    for k, v in headers.items():
        kb, vb = k.encode(), v.encode()
        hdr += struct.pack(">B", len(kb)) + kb
        hdr += struct.pack(">B", 7) + struct.pack(">H", len(vb)) + vb
    total = 12 + len(hdr) + len(payload) + 4
    prelude = struct.pack(">II", total, len(hdr))
    prelude += struct.pack(">I", zlib.crc32(prelude) & 0xFFFFFFFF)
    body = prelude + hdr + payload
    return body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)


def decode_event(data):
    if len(data) < 12:
        return None
    total, hlen = struct.unpack(">II", data[:8])
    if len(data) < total:
        return None
    i, hend = 12, 12 + hlen
    headers = {}
    while i < hend:
        nlen = data[i]
        i += 1
        name = data[i:i + nlen].decode(errors="ignore")
        i += nlen
        vt = data[i]
        i += 1
        if vt == 7:
            vl = struct.unpack(">H", data[i:i + 2])[0]
            i += 2
            headers[name] = data[i:i + vl].decode(errors="ignore")
            i += vl
        elif vt in (0, 1):
            headers[name] = bool(data[i])
            i += 1
        elif vt == 2:
            headers[name] = data[i]
            i += 1
        elif vt == 3:
            headers[name] = struct.unpack(">H", data[i:i + 2])[0]
            i += 2
        elif vt == 4:
            headers[name] = struct.unpack(">I", data[i:i + 4])[0]
            i += 4
        else:
            break
    return headers, data[hend:total - 4], total


def parse_msg(pl):
    """CBOR payload -> dict（payload 可能是 str 或 bytes）"""
    obj = cbor2.loads(pl)
    if not isinstance(obj, dict):
        return {}
    p = obj.get("payload")
    if isinstance(p, (bytes, bytearray)):
        p = p.decode("utf-8", "ignore")
    if isinstance(p, str):
        try:
            return json.loads(p)
        except Exception:
            return {}
    return obj


class QuickClient:
    """一条 WebSocket 连接 = 一个会话；可连续多轮对话"""

    def __init__(self, account=ACC, csrf=CSRF_RAW, cookie=None, tz="Asia/Shanghai"):
        self.account = str(account)
        self.csrf = csrf
        self.cookie = cookie or load_cookies()
        self.tz = tz
        self.ws = None
        self.thread = None
        self._buf = b""

    def _url(self):
        q = quote(self.csrf, safe="")
        return (
            f"/sn/account/{self.account}/wsproxy/service/"
            f"SpaceNeedleConversationService/operation/ChatBidirectionalStream"
            f"?wsproxy-protocol=rpc-v2-cbor&awsAccountId={self.account}"
            f"&surfaceType=WEB_EXPERIENCE&agentServiceType=UNIFIED_QUICK"
            f"&outpostId=web0&workingSessionId={uuid.uuid4()}&mbtc={q}"
        )

    def connect(self, timeout=45):
        self.thread = str(uuid.uuid4())
        hdrs = {
            "Cookie": self.cookie,
            "Origin": f"https://{HOST}",
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36"),
            "Accept-Language": "en-US",
            "Sec-WebSocket-Protocol": f'subprotocol-json, {{"csrfToken":"{quote(self.csrf, safe="")}"}}',
        }
        self.ws = MiniWS(HOST, self._url(), headers=hdrs, timeout=timeout)
        self.ws.connect()
        self._send("session_connect", {
            "session_id": self.thread, "focus_only": True, "appVersion": "qbiz-web-bridge",
            "acp_first_text": 1, "user_notification": 1, "subtask_progress": 1,
            "external_agent_sign_in": 1, "recents_promotion": 1,
            "self_registering_connectors": 1,
        })
        # 等 session_established 再往下（服务端要求先握手成功）
        t0 = time.time()
        while time.time() - t0 < 30:
            try:
                op, payload = self.ws.recv()
            except Exception:
                break
            if op != 0x2:
                continue
            self._buf += payload
            while True:
                r = decode_event(self._buf)
                if not r:
                    break
                h, pl, total = r
                self._buf = self._buf[total:]
                if h.get(":event-type") != "rawOutputEvent":
                    continue
                try:
                    msg = parse_msg(pl)
                except Exception:
                    continue
                if msg.get("type") == "session_established":
                    self.established = msg.get("payload") or msg
                    break
            if getattr(self, "established", None):
                break
        self._send("dock_state_sync", {
            "session_id": self.thread, "files": [], "focused_file": "",
            "sidebar_open": False, "surfaceType": "WEB_EXPERIENCE",
        })
        return self

    def _send(self, typ, payload):
        msg = json.dumps({"type": typ, "payload": payload}, ensure_ascii=False, separators=(",", ":"))
        # 关键：payload 必须是 CBOR byte string（0x59），不是 text string（0x79）
        frame = encode_event(
            {":event-type": "rawInputEvent", ":content-type": "application/cbor",
             ":message-type": "event"},
            cbor2.dumps({"payload": msg.encode("utf-8")}),
        )
        self.ws.send(frame)

    def ask(self, text, agent_mode="smart", thinking="off", timeout=180, on_delta=None):
        """返回 (text, usage)"""
        self._send("user_message", {
            "traceId": str(uuid.uuid4()), "text": text,
            "send_origin": "composer", "had_physical_input": True,
            "appVersion": "qbiz-web-bridge",
            "acp_first_text": 1, "user_notification": 1, "subtask_progress": 1,
            "external_agent_sign_in": 1, "recents_promotion": 1,
            "self_registering_connectors": 1,
            "message_id": "msg-" + uuid.uuid4().hex[:8],
            "thread_id": self.thread,
            "agent_mode": agent_mode, "thinking_effort": thinking,
            "user_timezone": self.tz, "user_locale": "en-US",
            "custom_prompt": None, "chat_agent_id": None,
            "auto_routing": False, "web_search_enabled": False,
            "direct_chat": False, "voice_mode": False,
            "voice_id": "matthew", "tts_speed": 1.1,
        })
        parts, usage = [], {}
        t0 = time.time()
        while time.time() - t0 < timeout:
            try:
                op, payload = self.ws.recv()
            except Exception:
                break
            if op != 0x2:
                continue
            self._buf += payload
            while True:
                r = decode_event(self._buf)
                if not r:
                    break
                h, pl, total = r
                self._buf = self._buf[total:]
                if h.get(":event-type") != "rawOutputEvent":
                    continue
                try:
                    msg = parse_msg(pl)
                except Exception:
                    continue
                t = msg.get("type")
                if t == "text_delta":
                    d = (msg.get("payload") or {}).get("delta", "")
                    if d:
                        parts.append(d)
                        if on_delta:
                            on_delta(d)
                elif t == "turn_usage":
                    usage = msg.get("payload") or {}
                elif t == "message_complete":
                    return "".join(parts), usage
        return "".join(parts), usage

    def close(self):
        if self.ws:
            self.ws.close()


if __name__ == "__main__":
    import sys
    c = QuickClient().connect()
    print("✅ 连上了")
    t0 = time.time()
    txt, u = c.ask(sys.argv[1] if len(sys.argv) > 1 else "Reply with exactly: DIRECT_OK", agent_mode="fast")
    dt = time.time() - t0
    print(f"\n回复: {txt!r}")
    print(f"耗时: {dt:.2f}s")
    print("usage:", json.dumps({k: u.get(k) for k in
          ("resolved_model_id", "input_tokens", "output_tokens", "cache_read_tokens",
           "cache_write_tokens", "cost_usd")}, ensure_ascii=False))
    c.close()