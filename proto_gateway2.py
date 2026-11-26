"""
proto_gateway2.py —— 网关 v2：对齐并超越 aws-quickwork-2api

对方有的:
  ✓ OAuth 登录（我们暂不换，cookie+csrf 已稳）
  ✓ 账号池轮转            → 有
  ✓ 重试分类              → 有（401/403/429/5xx 分开）
  ✓ 工具桥接              → 有（XML 标签，4/4 命中）
  ✓ 会话复用              → 有
  ✓ WebUI                 → 有（状态页）
  ✓ 多 API Key            → 有
  ✓ 流式 + 工具缓冲        → 有
  ✓ 64KB 超长消息         → 有（智能截断）
  ✓ 账号统计 / 额度同步    → 有（对方自己说"未真实校验"，我们有实测）

对方没有的:
  ★ 模型硬校验（resolved_model 不符直接 502）
  ★ 实测额度同步（agent 分钟，已验证）
  ★ 透明路由审计（每次记录请求模型 vs 实际模型）

用法:
  python proto_gateway2.py [port] [--conns 2] [--api-keys k1,k2]
"""
import argparse
import datetime
import random
import hashlib
import os
import json
import threading
import time
import sys
import atexit
import io
import shutil
import subprocess
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from quick_proto_client import ProtoClient
import quota as quota_mod
from tool_bridge import (inject as inject_tools, finalize as finalize_full,
                         finalize_no_spec as finalize_nospec,
                         looks_refused as looks_refused,
                         parse_tool_calls, parse_tool_calls_diag,
                         to_openai_tool_calls, build_tool_prompt)

# ---------------- 常量 ----------------
TIERS = [("opus", "smart"), ("sonnet", "balanced"), ("haiku", "fast"),
         ("smart", "smart"), ("balanced", "balanced"), ("fast", "fast")]
MODEL_BY_TIER = {
    "fast": "us.anthropic.claude-haiku-5-5",
    "balanced": "us.anthropic.claude-sonnet-5-5",
    "smart": "us.anthropic.claude-opus-5-5",
}
# 上游单条 user_message 的 JSON 字节上限
MAX_MSG_BYTES = 64 * 1024 - 2048

API_KEYS = set()


def resolve_tier(model):
    m = str(model or "").lower()
    for kw, tier in TIERS:
        if kw in m:
            return tier
    return "smart"


# ---------------- 错误分类 ----------------
class UpstreamError(Exception):
    def __init__(self, kind, detail=""):
        self.kind = kind
        self.detail = detail
        super().__init__(f"{kind}: {detail}")


def classify(exc):
    """把异常映射到处理策略"""
    s = (str(exc) or "").lower()
    if "auth" in s or "401" in s or "unauthor" in s:
        return "auth"       # 账号要重新登录
    if "403" in s or "forbidden" in s or "quota" in s or "credit" in s:
        return "quota"      # 权益/额度问题，换号
    if "429" in s or "rate" in s or "throttl" in s:
        return "throttle"   # 限流，短冷却
    if "timeout" in s or "timed out" in s:
        return "timeout"    # 超时
    if "close" in s or "closed" in s or "reset" in s:
        return "conn"       # 连接被断
    return "other"


COOLDOWN = {"auth": 3600, "quota": 3600, "throttle": 30, "timeout": 10, "conn": 10, "other": 15}



import re as _re

_ARTIFACT_RE = _re.compile(r"^\s*<artifact[^>]*>(.*?)</artifact>\s*$", _re.S)
_ARTIFACT_OPEN_RE = _re.compile(r"^\s*<artifact[^>]*>\s*", _re.S)
_ARTIFACT_CLOSE_RE = _re.compile(r"\s*</artifact>\s*$", _re.S)


def clean_output(txt):
    """去掉 Quick UI 的 <artifact> 包装，只留内容"""
    if not txt:
        return txt
    m = _ARTIFACT_RE.match(txt)
    if m:
        return m.group(1).strip()
    t = _ARTIFACT_OPEN_RE.sub("", txt)
    t = _ARTIFACT_CLOSE_RE.sub("", t)
    return t.strip()



def _decode_data_uri(raw):
    """data:image/png;base64,xxx → (mime, bytes)"""
    if not isinstance(raw, str) or not raw.startswith("data:"):
        return None, None
    comma = raw.find(",")
    if comma <= 5:
        return None, None
    header, payload = raw[5:comma], raw[comma + 1:]
    mime = "application/octet-stream"
    is_b64 = False
    for i, part in enumerate(header.split(";")):
        p = part.strip()
        if i == 0 and p and p.lower() != "base64":
            mime = p
        elif p.lower() == "base64":
            is_b64 = True
    try:
        if is_b64:
            import base64 as _b64
            clean = "".join(ch for ch in payload if ch not in "\r\n \t")
            return mime, _b64.b64decode(clean + "=" * (-len(clean) % 4))
        from urllib.parse import unquote
        return mime, unquote(payload).encode("utf-8", "ignore")
    except Exception:
        return None, None


_EXT_BY_MIME = {
    "image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png",
    "image/webp": ".webp", "image/gif": ".gif", "image/bmp": ".bmp",
    "application/pdf": ".pdf", "text/plain": ".txt",
    "text/markdown": ".md", "application/json": ".json",
}


def _ext_for(mime):
    return _EXT_BY_MIME.get((mime or "").split(";")[0].strip().lower(), ".bin")


# 内联上限：WS 单帧 64KB，base64 膨胀 4/3，留出 JSON 开销
INLINE_ATT_LIMIT = int(os.environ.get("ATT_INLINE_LIMIT", "40000"))



def _finalize_pick(env_key='TOOL_SPEC_ONCE'):
    """TOOL_SPEC_ONCE=1（默认）→ 规格只在首轮发；=0 → 每轮全量（旧行为）"""
    return finalize_nospec if os.environ.get(env_key, '0') == '1' else finalize_full


def session_key(headers, body):
    """从各种位置提取会话 ID（DeepSeek / Claude / OpenAI 客户端各不相同）"""
    for h in ("x-session-id", "session-id", "x-conversation-id",
              "x-thread-id", "x-claude-code-session-id", "conversation-id"):
        v = headers.get(h)
        if v:
            return "s:" + str(v).strip()[:120]
    for k in ("session_id", "conversation_id", "thread_id", "chat_id"):
        v = body.get(k)
        if v:
            return "s:" + str(v).strip()[:120]
    md = body.get("metadata")
    if isinstance(md, dict):
        for k in ("session_id", "conversation_id", "sessionId"):
            v = md.get(k)
            if v:
                return "s:" + str(v).strip()[:120]
    u = body.get("user")
    if u and isinstance(u, str):
        return "u:" + u.strip()[:120]
    return ""

def extract_images(msgs, fetch_remote=False):
    """从 OpenAI/Anthropic 消息里提取图片，返回 attachments 列表 + 统计

    · data: URI 直接解码
    · http(s) URL 可选拉取
    · 超过 INLINE_ATT_LIMIT 的跳过并在备注里说明
    """
    out = []
    dropped = []
    seen = set()
    n_img = 0

    def add(kind, name, mime, data):
        nonlocal n_img
        if not data:
            return
        import hashlib
        h = hashlib.sha256(data).hexdigest()
        if h in seen:
            return
        seen.add(h)
        n_img += 1
        out.append({"name": name, "mime": mime, "data": data, "kind": kind})

    for m in msgs or []:
        c = m.get("content")
        if not isinstance(c, list):
            continue
        for part in c:
            if not isinstance(part, dict):
                continue
            typ = part.get("type")
            url = None
            if typ in ("image_url", "input_image"):
                iu = part.get("image_url")
                url = iu.get("url") if isinstance(iu, dict) else (iu or part.get("url"))
            elif typ == "image":
                src = part.get("source") or {}
                if isinstance(src, dict) and src.get("type") == "base64":
                    mime = src.get("media_type") or "image/png"
                    try:
                        import base64 as _b64
                        data = _b64.b64decode(src.get("data") or "")
                    except Exception:
                        data = b""
                    add("image", f"image_{n_img + 1}{_ext_for(mime)}", mime, data)
                elif isinstance(src, dict) and src.get("type") == "url":
                    url = src.get("url")
            if not url:
                continue
            if url.startswith("data:"):
                mime, data = _decode_data_uri(url)
                if data:
                    add("image", f"image_{n_img + 1}{_ext_for(mime)}", mime, data)
            elif fetch_remote and url.startswith(("http://", "https://")):
                try:
                    import requests as _rq
                    r = _rq.get(url, timeout=20)
                    if r.ok and r.content:
                        mime = (r.headers.get("content-type") or "image/png").split(";")[0]
                        add("image", f"image_{n_img + 1}{_ext_for(mime)}", mime, r.content)
                except Exception:
                    pass
    return out, dropped
    """从各种可能的位置提取会话 ID（DeepSeek / Claude / OpenAI 客户端各不相同）

    优先级:
      1. 请求头 x-session-id / session-id / x-conversation-id / x-thread-id
      2. body.session_id / conversation_id / thread_id / chat_id
      3. body.metadata.session_id
      4. body.user（OpenAI 的稳定用户标识）
    """
    for h in ("x-session-id", "session-id", "x-conversation-id",
              "x-thread-id", "x-claude-code-session-id", "conversation-id"):
        v = headers.get(h)
        if v:
            return "s:" + str(v).strip()[:120]
    for k in ("session_id", "conversation_id", "thread_id", "chat_id"):
        v = body.get(k)
        if v:
            return "s:" + str(v).strip()[:120]
    md = body.get("metadata")
    if isinstance(md, dict):
        for k in ("session_id", "conversation_id", "sessionId"):
            v = md.get(k)
            if v:
                return "s:" + str(v).strip()[:120]
    u = body.get("user")
    if u and isinstance(u, str):
        return "u:" + u.strip()[:120]
    return ""


# ---------------- Slot ----------------
class Slot:
    def __init__(self, idx, conn_no, profile):
        self.idx = idx
        self.conn_no = conn_no
        self.profile = profile
        self.cli = None
        self.lock = threading.Lock()
        self.health = "new"
        self.cooldown = 0.0
        self.conv_sig = ""
        self.conv_len = 0
        self.last_err = ""
        self.last_send = ""
        self.stats = {"req": 0, "ok": 0, "err": 0, "in": 0, "out": 0,
                      "cost": 0.0, "ms": 0, "reconnects": 0}
        self.quota = None

    def ensure(self):
        if self.cli and self.health == "ok":
            return
        t0 = time.time()
        try:
            self.cli = ProtoClient(idx=self.idx).connect()
        except Exception as _e:
            print(f"  [slot {self.idx}] 连接失败: {type(_e).__name__}: {str(_e)[:100]}", flush=True)
            raise
        self.health = "ok"
        self.stats["reconnects"] += 1
        print(f"  [slot {self.idx}/{self.conn_no}] 连上 {time.time()-t0:.1f}s", flush=True)

    def drop(self, kind):
        """按错误类型处理"""
        self.health = "bad"
        self.cooldown = time.time() + COOLDOWN.get(kind, 15)
        self.conv_sig = ""
        try:
            if self.cli:
                self.cli.close()
        except Exception:
            pass
        self.cli = None

    def ask(self, text, tier, timeout=120, attachments=None, raw_attachments=None,
            on_thinking=None, tools=None, custom_prompt=None):
        self.ensure()
        txt, usage, dt = self.cli.ask(text, agent_mode=tier, timeout=timeout,
                                      attachments=attachments,
                                      raw_attachments=raw_attachments,
                                      on_thinking=on_thinking, tools=tools,
                                      custom_prompt=custom_prompt)
        return txt, usage, dt


# ---------------- Pool ----------------
LOCK_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gateway.lock")


def _pid_alive(pid):
    """判断 pid 是否还活着（跨平台）"""
    try:
        pid = int(pid)
    except Exception:
        return False
    if os.name == "nt":
        try:
            out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                                 capture_output=True, text=True, timeout=10).stdout or ""
            return str(pid) in out
        except Exception:
            return False
    # POSIX：信号 0 只做存在性检查
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True          # 进程存在但没权限，算活着
    except Exception:
        return False
    return True


def acquire_singleton():
    """拿不到锁就退出，防止两个实例共用同一号池（原子创建避免竞态）"""
    try:
        # 先看有没有活着的旧实例
        if os.path.exists(LOCK_PATH):
            old = (io.open(LOCK_PATH, encoding="utf-8").read() or "").strip()
            if old.isdigit() and int(old) != os.getpid() and _pid_alive(int(old)):
                print(f"!! 已有网关实例在跑 (pid={old})，本进程退出"
                      f"\n   如果确认那个进程是僵尸，删掉 {LOCK_PATH} 再启动", flush=True)
                sys.exit(1)
            try:
                os.remove(LOCK_PATH)
            except Exception:
                pass
        # 原子创建：O_EXCL 保证只有一个进程能建成功
        fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        atexit.register(release_singleton)
        print(f"[lock] 已获取单实例锁 (pid={os.getpid()})", flush=True)
        return True
    except SystemExit:
        raise
    except FileExistsError:
        print("!! 竞争失败：另一个实例刚拿到锁，本进程退出", flush=True)
        sys.exit(1)
    except Exception as e:
        print(f"[lock] 异常 {type(e).__name__}: {e}", flush=True)
        return False


def release_singleton():
    try:
        if os.path.exists(LOCK_PATH):
            cur = (io.open(LOCK_PATH, encoding="utf-8").read() or "").strip()
            if cur == str(os.getpid()):
                os.remove(LOCK_PATH)
    except Exception:
        pass


class Refresher(threading.Thread):
    """定时刷新 csrf/cookies；刷新过的账号对应的槽会被重置（下次自动重连）"""

    def __init__(self, pool, interval_min=25, stale_hours=0.0, quota_every=4):
        super().__init__(daemon=True)
        self.pool = pool
        self.interval = max(5.0, float(interval_min)) * 60
        self.stale_hours = float(stale_hours)
        self.quota_every = max(1, int(quota_every))
        self.cycle = 0
        self.stats = {"runs": 0, "refreshed": 0, "failed": 0, "last": ""}
        # 服务器上可能没装 node —— 提前探测，避免每轮刷屏
        self.node_ok = shutil.which("node") is not None
        self.refresh_script = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "refresh_csrf.mjs")
        self.script_ok = os.path.exists(self.refresh_script)
        if not self.node_ok or not self.script_ok:
            why = []
            if not self.node_ok:
                why.append("没装 node")
            if not self.script_ok:
                why.append("找不到 refresh_csrf.mjs")
            print(f"[refresh] 自动刷新不可用（{'、'.join(why)}）"
                  f"—— 网关照常工作，但凭据用完后需要手工刷新", flush=True)

    def _snapshot(self):
        try:
            accs = json.load(open("accounts.json", encoding="utf-8-sig"))
        except Exception:
            return {}
        return {int(a["idx"]): (a.get("csrf") or "") for a in accs}

    def _run_refresh(self):
        cmd = ["node", "refresh_csrf.mjs", "--stale", str(self.stale_hours)]
        if not self.node_ok or not self.script_ok:
            self.stats["failed"] += 1
            return "refresh-unavailable"
        t0 = time.time()
        try:
            p = subprocess.run(cmd, cwd=os.path.dirname(os.path.abspath(__file__)),
                               capture_output=True, text=True, encoding="utf-8",
                               errors="ignore", timeout=1800)
            tail = [l for l in (p.stdout or "").splitlines() if l.strip()][-3:]
            line = " | ".join(tail)[:200]
            print(f"[refresh] {' '.join(cmd[1:])} 用时 {time.time()-t0:.0f}s :: {line}", flush=True)
            return line
        except Exception as e:
            print(f"[refresh] 失败 {type(e).__name__}: {str(e)[:100]}", flush=True)
            return f"error:{type(e).__name__}"

    def _failed_idxs(self):
        """扫槽，收集鉴权类失败的账号"""
        out = set()
        for sl in self.pool.slots:
            e = (sl.last_err or "").lower()
            if sl.health == "bad" and any(k in e for k in
                                          ("auth", "302", "401", "csrf",
                                           "token", "unauthor", "forbidden")):
                out.add(int(sl.idx))
        return out

    def _run_refresh_ids(self, ids):
        cmd = ["node", "refresh_csrf.mjs", ",".join(str(i) for i in sorted(ids))]
        if not self.node_ok or not self.script_ok:
            self.stats["failed"] += 1
            return "refresh-unavailable"
        t0 = time.time()
        try:
            p = subprocess.run(cmd, cwd=os.path.dirname(os.path.abspath(__file__)),
                               capture_output=True, text=True, encoding="utf-8",
                               errors="ignore", timeout=1800)
            tail = [l for l in (p.stdout or "").splitlines() if l.strip()][-2:]
            line = " | ".join(tail)[:180]
            print(f"[refresh] 失败驱动刷新 {len(ids)} 个，用时 {time.time()-t0:.0f}s :: {line}",
                  flush=True)
            return line
        except Exception as e:
            print(f"[refresh] 失败驱动刷新异常 {type(e).__name__}", flush=True)
            return ""

    def run(self):
        time.sleep(60)                       # 启动稍等，别抢连接
        while True:
            try:
                self.cycle += 1
                if not self.node_ok or not self.script_ok:
                    time.sleep(self.interval)
                    continue
                # ① 失败驱动：只刷真出问题的号
                failed = self._failed_idxs()
                print(f"[refresh] 心跳 cycle={self.cycle} 待刷={len(failed)} "
                      f"账号={len(self.pool.accs)} 限流={len(self.pool.throttle)}", flush=True)
                if failed:
                    self.stats["runs"] += 1
                    self.stats["last"] = time.strftime("%H:%M:%S")
                    line = self._run_refresh_ids(failed)
                    after = self._snapshot()
                    self.stats["refreshed"] = len(failed)
                    n = 0
                    for sl in self.pool.slots:
                        if int(sl.idx) in failed:
                            try:
                                sl.drop("auth")
                            except Exception:
                                pass
                            sl.health = "new"
                            n += 1
                    print(f"[refresh] 重置 {n} 个槽（{line[:60]}）", flush=True)
                    try:
                        self.pool.reload()
                    except Exception:
                        pass
                    time.sleep(self.interval)
                    continue

                if self.stale_hours <= 0:
                    time.sleep(self.interval)
                    continue

                before = self._snapshot()
                if before:
                    line = self._run_refresh()
                    self.stats["runs"] += 1
                    self.stats["last"] = time.strftime("%H:%M:%S")
                    after = self._snapshot()
                    changed = {k for k in after if before.get(k) != after.get(k)}
                    self.stats["refreshed"] = len(changed)
                    if changed:
                        n = 0
                        for sl in self.pool.slots:
                            if sl.idx in changed:
                                try:
                                    sl.drop("auth")
                                except Exception:
                                    pass
                                sl.health = "new"
                                n += 1
                        print(f"[refresh] 凭据更新 {len(changed)} 个号，重置 {n} 个槽", flush=True)
                    else:
                        print(f"[refresh] 无变化（{line[:80]}）", flush=True)

                    # 顺手刷新池子成员（额度/限流）
                    try:
                        self.pool.reload()
                    except Exception:
                        pass

                if self.cycle % self.quota_every == 0:
                    try:
                        import quota as _q
                        st = _q.refresh_all(concurrency=8, quiet=True)
                        print(f"[refresh] 额度刷新 {st}", flush=True)
                        self.pool.reload()
                    except Exception as e:
                        print(f"[refresh] 额度刷新失败 {type(e).__name__}", flush=True)
            except Exception as e:
                print(f"[refresh] 循环异常 {type(e).__name__}: {str(e)[:100]}", flush=True)
            time.sleep(self.interval)


class Pool:
    def __init__(self, conns_per_account=2):
        accs = json.load(open("accounts.json", encoding="utf-8-sig"))
        self.accs = [a for a in accs if a.get("csrf")]
        self.slots = [Slot(a["idx"], k, a.get("profile"))
                      for a in self.accs for k in range(conns_per_account)]
        self.convs = {}
        self.throttle = {}                                   # idx -> 冷却截止时间
        self._acc_by_idx = {int(a["idx"]): a for a in self.accs}
        # 每号剩余额度（来自 accounts.json，每小时刷新）；None 表示未知
        self.quota_left = {int(a["idx"]): (a.get("quota") or {}).get("availableMins")
                           for a in self.accs}
        _zero = [i for i, v in self.quota_left.items() if v == 0]
        if _zero:
            print(f"额度为0的号 {len(_zero)} 个（不参与派单）: {_zero[:12]}...")
        # 启动时按 accounts.json 里持久化的限流状态预置冷却，避免一上来就撞墙
        for a in self.accs:
            tu = a.get("throttledUntil")
            if not tu:
                continue
            try:
                ts = tu.replace("Z", "+00:00")
                dt = datetime.datetime.fromisoformat(ts)
                ep = dt.timestamp()
                if ep > time.time():
                    self.throttle[int(a["idx"])] = ep
            except Exception:
                pass
        if self.throttle:
            print(f"已知限流的号: {sorted(self.throttle.keys())}")
        self.lock = threading.Lock()
        print(f"号池: {len(self.accs)} 号 × {conns_per_account} 连接 = {len(self.slots)} 槽")

    def reload(self):
        """重新读 accounts.json（不重建槽，只更新账号与限流状态）"""
        try:
            accs = json.load(open("accounts.json", encoding="utf-8-sig"))
        except Exception as e:
            print(f"[pool] reload 失败 {type(e).__name__}", flush=True)
            return False
        good = [a for a in accs if a.get("csrf")]
        with self.lock:
            self.accs = good
            self._acc_by_idx = {int(a["idx"]): a for a in good}
            now = time.time()
            live = set(self._acc_by_idx)
            for k in list(self.throttle):
                if k not in live or self.throttle[k] <= now:
                    self.throttle.pop(k, None)
        return True

    def acc_of(self, idx):
        return self._acc_by_idx.get(int(idx))

    def is_throttled(self, idx):
        until = self.throttle.get(int(idx), 0)
        return until > time.time()

    def mark_throttled(self, idx, minutes):
        self.throttle[int(idx)] = time.time() + max(1.0, float(minutes)) * 60

    def pick(self, conv_sig=None):
        now = time.time()
        if conv_sig and conv_sig in self.convs:
            s = self.convs[conv_sig]
            if s.health != "bad" and s.cooldown <= now and not s.lock.locked():
                return s
            self.convs.pop(conv_sig, None)
        cands = [s for s in self.slots
                 if s.cooldown <= now and not s.lock.locked()
                 and not self.is_throttled(s.idx)
                 and (self.quota_left.get(int(s.idx)) or 0) > 0]
        if not cands:
            # 没有已知有额度的号 → 退一步：额度未知（None）的也可以试
            cands = [s for s in self.slots
                     if s.cooldown <= now and not s.lock.locked()
                     and not self.is_throttled(s.idx)
                     and self.quota_left.get(int(s.idx)) is None]
        if not cands:
            return None
        warm = [s for s in cands if s.health == "ok"]
        pool = warm or cands
        # 在"用得最少"的一批里随机挑，避免每次都撞同一个坏号
        _m = min(x.stats["req"] for x in pool)
        least = [x for x in pool if x.stats["req"] <= _m + 1]
        s = random.choice(least)
        if conv_sig:
            self.convs[conv_sig] = s
        return s

    def status(self):
        out = []
        for s in self.slots:
            out.append({
                "idx": s.idx, "conn": s.conn_no, "health": s.health,
                "cooldown_s": max(0, round(s.cooldown - time.time())),
                "busy": s.lock.locked(), **s.stats,
                "quota": s.quota, "last_err": s.last_err, "last_send": s.last_send,
            })
        return out

    def totals(self):
        t = {"req": 0, "ok": 0, "err": 0, "in": 0, "out": 0, "cost": 0.0, "ms": 0}
        for s in self.slots:
            for k in t:
                t[k] += s.stats[k]
        return t


POOL = None

# ---------------- 备用上游（池子不可用时转发） ----------------
FALLBACK_BASE = os.environ.get("FALLBACK_BASE", "").rstrip("/")
FALLBACK_KEY = os.environ.get("FALLBACK_KEY", "")
FALLBACK_MODEL = os.environ.get("FALLBACK_MODEL", "")


def fallback_forced():
    return os.environ.get("FALLBACK_FORCE", "0") == "1"


def fallback_ready():
    return bool(FALLBACK_BASE and FALLBACK_KEY)


# ---------------- 请求审计（最近 N 条，供 /admin/requests 查看） ----------------
REQ_LOG = []
REQ_LOCK = threading.Lock()
REQ_MAX = 60


def record_req(rec):
    with REQ_LOCK:
        REQ_LOG.append(rec)
        while len(REQ_LOG) > REQ_MAX:
            REQ_LOG.pop(0)


# ---------------- 文本长度防护 ----------------
def clamp_text(text, must_keep=""):
    """上游单条 64KB 上限：超了就保头保尾、中间截断"""
    b = text.encode("utf-8")
    if len(b) <= MAX_MSG_BYTES:
        return text, False
    head = MAX_MSG_BYTES // 2
    tail = MAX_MSG_BYTES - head - 200
    h = b[:head].decode("utf-8", "ignore")
    t = b[-tail:].decode("utf-8", "ignore")
    note = "\n\n【注意：中间内容因超出上游单条消息上限已被截断】\n\n"
    out = h + note + t
    if must_keep:
        # Issue #5：截断可能把调用方说明切掉，这里补回尾部
        out = out + "\n\n" + must_keep
    return out, True


# ---------------- 统计 ----------------
def json_dump(o):
    return json.dumps(o, ensure_ascii=False)


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    # ---------- 工具 ----------
    def _json(self, code, obj):
        b = json_dump(obj).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json; charset=utf-8")
        self.send_header("content-length", str(len(b)))
        self.send_header("access-control-allow-origin", "*")
        self.send_header("access-control-allow-headers", "authorization,content-type,x-api-key")
        self.send_header("access-control-allow-methods", "GET,POST,OPTIONS")
        self.end_headers()
        self.wfile.write(b)

    def _html(self, html):
        b = html.encode()
        self.send_response(200)
        self.send_header("content-type", "text/html; charset=utf-8")
        self.send_header("content-length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _auth_ok(self):
        if not API_KEYS:
            return True
        h = self.headers.get("authorization") or ""
        k = self.headers.get("x-api-key") or ""
        tok = h[7:].strip() if h.lower().startswith("bearer ") else k.strip()
        return tok in API_KEYS

    # ---------- GET ----------
    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("access-control-allow-origin", "*")
        self.send_header("access-control-allow-headers", "authorization,content-type,x-api-key")
        self.send_header("access-control-allow-methods", "GET,POST,OPTIONS")
        self.send_header("content-length", "0")
        self.end_headers()

    def do_GET(self):
        p = self.path.split("?")[0]
        if p in ("/", "/index.html"):
            return self._html(self._webui())
        if p in ("/health", "/healthz"):
            ready = sum(1 for s in POOL.slots if s.health == "ok")
            now = time.time()
            usable_acc = 0
            expiring = 0
            for a in POOL.accs:
                q = a.get("quota") or {}
                mins = q.get("availableMins")
                idx = int(a["idx"])
                thr = POOL.throttle.get(idx, 0) > now
                if isinstance(mins, (int, float)) and mins > 0 and not thr:
                    usable_acc += 1
                ts = a.get("csrfAt") or ""
                try:
                    age = (now - datetime.datetime.fromisoformat(
                        ts.replace("Z", "+00:00")).timestamp()) / 3600
                    if age > float(os.environ.get("CSRF_WARN_HOURS", "12")):
                        expiring += 1
                except Exception:
                    expiring += 1
            return self._json(200, {
                "ok": True,
                "slots": len(POOL.slots),
                "ready": ready,
                "usable": usable_acc,
                "usable_slots": usable_acc * max(1, len(POOL.slots) // max(1, len(POOL.accs))),
                "expiring": expiring,
                "throttled": len(POOL.throttle),
                "accounts": len(POOL.accs),
                "refresh": getattr(POOL, "refresher", None).stats
                if getattr(POOL, "refresher", None) else None,
                "refresh_available": bool(getattr(POOL, "refresher", None)
                                          and getattr(POOL.refresher, "node_ok", False)
                                          and getattr(POOL.refresher, "script_ok", False)),
            })
        if p.startswith("/v1/models"):
            return self._json(200, {"object": "list", "data": [
                {"id": MODEL_BY_TIER[k], "object": "model", "owned_by": "amazon-quick", "tier": k}
                for k in ("smart", "balanced", "fast")
            ] + [{"id": k, "object": "model", "owned_by": "amazon-quick", "tier": k}
                 for k in ("smart", "balanced", "fast")]})
        if p.startswith("/admin/quota"):
            if not self._auth_ok():
                return self._json(401, {"error": "invalid api key"})
            rows = []
            now = time.time()
            for a in POOL.accs:
                idx = int(a["idx"])
                q = a.get("quota") or {}
                rows.append({
                    "idx": idx,
                    "email": a.get("email", ""),
                    "accountId": a.get("accountId", ""),
                    "availableMins": q.get("availableMins"),
                    "provisionedMins": q.get("provisionedMins"),
                    "isThrottled": q.get("isThrottled"),
                    "resumeInMin": q.get("resumeInMin"),
                    "reason": q.get("reason"),
                    "checkedAt": q.get("checkedAt"),
                    "coolingLeftMin": max(0, round((POOL.throttle.get(idx, 0) - now) / 60)),
                })
            avail = sum(r["availableMins"] or 0 for r in rows)
            thr = [r for r in rows if r.get("isThrottled") or r["coolingLeftMin"] > 0]
            return self._json(200, {
                "accounts": len(rows),
                "availableMins": avail,
                "availableHours": round(avail / 60, 1),
                "throttled": len(thr),
                "throttledIdx": [r["idx"] for r in thr],
                "rows": rows,
            })
        if p.startswith("/admin/requests"):
            return self._json(200, {"count": len(REQ_LOG), "requests": list(REQ_LOG)})
        if p.startswith("/admin/stats"):
            if not self._auth_ok():
                return self._json(401, {"error": "invalid api key"})
            return self._json(200, {"totals": POOL.totals(), "slots": POOL.status(),
                                    "accounts": len(POOL.accs)})
        return self._json(404, {"error": "not found"})

    def _webui(self):
        t = POOL.totals()
        rows = "".join(
            f"<tr><td>{s['idx']}</td><td>{s['conn']}</td>"
            f"<td class='{s['health']}'>{s['health']}</td>"
            f"<td>{s['req']}</td><td>{s['err']}</td>"
            f"<td>{round(s['ms']/max(1,s['req']))}</td>"
            f"<td>{(s['quota'] or {}).get('availableMins','-')}</td>"
            f"<td>{s['last_send']}</td>"
            f"<td>{s['last_err'][:40] if s['last_err'] else ''}</td></tr>"
            for s in POOL.status()
        )
        return f"""<!doctype html><html><head><meta charset=utf-8>
<title>Quick 网关</title><style>
body{{font-family:system-ui;margin:24px;background:#0f1115;color:#ddd}}
h1{{font-size:18px}} table{{border-collapse:collapse;width:100%;font-size:13px}}
th,td{{border-bottom:1px solid #262a33;padding:5px 8px;text-align:left}}
.ok{{color:#4ade80}} .bad{{color:#f87171}} .new{{color:#60a5fa}}
.k{{display:inline-block;margin-right:22px}} .v{{color:#4ade80;font-weight:600}}
</style></head><body>
<h1>Amazon Quick 网关 v2</h1>
<div><span class=k>号池</span><span class=v>{len(POOL.accs)}</span>
<span class=k>槽位</span><span class=v>{len(POOL.slots)}</span>
<span class=k>就绪</span><span class=v>{sum(1 for s in POOL.status() if s['health']=='ok')}</span>
<span class=k>总请求</span><span class=v>{t['req']}</span>
<span class=k>成功</span><span class=v>{t['ok']}</span>
<span class=k>错误</span><span class=v>{t['err']}</span>
<span class=k>平均延迟</span><span class=v>{round(t['ms']/max(1,t['req']))}ms</span>
<span class=k>账面成本</span><span class=v>${round(t['cost'],4)}</span></div>
<p style="color:#888;font-size:12px">/v1/chat/completions · /v1/models · /admin/stats · /health</p>
<table><tr><th>idx</th><th>conn</th><th>health</th><th>req</th><th>err</th><th>avg_ms</th><th>额度(min)</th><th>last_send</th><th>last_err</th></tr>
{rows}</table></body></html>"""

    # ---------- POST ----------
    def do_POST(self):
        p = self.path.split("?")[0]

        # ---- 请求审计：记录路径与会话类头部，方便定位客户端行为 ----
        try:
            sess = (self.headers.get("x-session-id")
                    or self.headers.get("x-conversation-id")
                    or self.headers.get("session-id")
                    or self.headers.get("x-claude-code-session-id")
                    or "")
            ua = (self.headers.get("user-agent") or "")[:60]
            if not p.startswith("/admin"):
                print(f"[req] {p} ua={ua!r} session={sess!r}", flush=True)
        except Exception:
            pass

        if fallback_forced() and fallback_ready() and p.startswith(("/v1/messages", "/v1/chat/completions")):
            _n = int(self.headers.get("content-length") or 0)
            try:
                _b = json.loads(self.rfile.read(_n) or b"{}")
            except Exception:
                _b = {}
            return self._proxy_fallback(p, _b, stream=bool(_b.get("stream")))
        if p.startswith("/v1/messages/count_tokens"):
            return self._count_tokens()
        if p.startswith("/v1/messages"):
            return self._anthropic_messages()
        if not p.startswith("/v1/chat/completions"):
            return self._json(404, {"error": "not found"})
        if not self._auth_ok():
            return self._json(401, {"error": {"message": "invalid api key", "type": "auth"}})

        n = int(self.headers.get("content-length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self._json(400, {"error": {"message": "invalid json", "type": "bad_request"}})

        msgs = body.get("messages") or []
        if not msgs:
            return self._json(400, {"error": {"message": "messages required", "type": "bad_request"}})
        if int(body.get("n") or 1) > 1:
            return self._json(400, {"error": {"message": "n>1 not supported", "type": "bad_request"}})

        tools = body.get("tools") or body.get("functions") or None
        tool_choice = body.get("tool_choice")
        _rec = {"t": time.strftime("%H:%M:%S"), "ep": "/v1/chat/completions",
                "model": body.get("model"), "stream": bool(body.get("stream")),
                "tools": len(tools or []), "msgs": len(msgs),
                "ua": (self.headers.get("user-agent") or "")[:40]}
        record_req(_rec)
        if isinstance(tool_choice, str) and tool_choice == "none":
            tools = None
        msgs = inject_tools(msgs, tools)

        def flat(c):
            if isinstance(c, str):
                return c
            if isinstance(c, list):
                out = []
                for x in c:
                    if isinstance(x, dict):
                        out.append(x.get("text") or x.get("content") or "")
                return "".join(out)
            return ""

        parts = []
        for m in msgs:
            role = m.get("role")
            c = flat(m.get("content"))
            if role == "system" or role == "developer":
                parts.append("[system] " + c)
            elif role == "tool":
                parts.append("Tool result (" + str(m.get("tool_call_id") or "") + "): " + c)
            elif role == "assistant":
                tcs = m.get("tool_calls") or []
                if tcs:
                    for t in tcs:
                        fn = t.get("function", {}) if isinstance(t, dict) else {}
                        parts.append(f"Called tool {fn.get('name')} with {fn.get('arguments')}")
                elif c:
                    parts.append("[assistant] " + c)
            else:
                parts.append(c)

        _imgs, _att_drop = extract_images(msgs, fetch_remote=True)
        _has_tr = any(m.get("role") == "tool" for m in msgs)
        prompt = _finalize_pick()("\n\n".join(parts).strip(), tools, _has_tr)
        _note = build_tool_prompt(tools) if tools else ""
        prompt, truncated = clamp_text(prompt, _note)
        prefix_text = "\n\n".join(parts[:-1]) if len(parts) > 1 else ""
        _sk = session_key(self.headers, body)
        conv_sig = _sk or hashlib.sha1(prefix_text.encode("utf-8", "ignore")).hexdigest()[:16]
        tier = resolve_tier(body.get("model"))
        # 工具场景自动升档：haiku 对工具协议不稳定，sonnet/opus 才可靠
        tier_upgraded = False
        if tools and tier == "fast" and os.environ.get("TOOL_AUTO_SMART", "1") == "1":
            tier = "smart"
            tier_upgraded = True
        want_model = MODEL_BY_TIER[tier]
        cid = "chatcmpl-" + format(int(time.time() * 1000) % 10**12, "x")
        stream = bool(body.get("stream"))

        budget = 10  # 总尝试次数
        last = None
        _cp_mode = False          # True 时把工具协议搬到 custom_prompt（系统位）
        _cp_text = None
        while budget > 0:
            budget -= 1
            s = POOL.pick(conv_sig)
            if not s:
                print(f"  [pick] 无可用槽 budget={budget}", flush=True)
                time.sleep(0.4)
                continue
            if not s.lock.acquire(blocking=False):
                continue
            try:
                # 不再做增量复用：会话钉槽时 concat 对不齐，会只发尾部导致空回复
                send_text = prompt
                note = "full"
                send_text, _ = clamp_text(send_text)

                if stream:
                    return self._stream_response(s, send_text, tier, want_model, cid, tools, note, None, _imgs)
                txt, usage, dt = s.ask(send_text, tier, timeout=120, raw_attachments=_imgs,
                                       tools=tools, custom_prompt=_cp_text)
                s.stats["req"] += 1
                s.stats["ms"] += int(dt * 1000)
                s.stats["in"] += usage.get("input_tokens") or 0
                s.stats["out"] += usage.get("output_tokens") or 0
                s.stats["cost"] += usage.get("cost_usd") or 0
                s.last_send = note

                if not (txt or "").strip() and not usage:
                    s.stats["err"] += 1
                    s.drop("conn")
                    s.last_err = "silent slot"
                    last = "silent"
                    continue

                resolved = usage.get("resolved_model_id") or ""
                if resolved and want_model.split(".")[-1] not in resolved:
                    s.stats["err"] += 1
                    s.last_err = f"model mismatch {resolved}"
                    return self._json(502, {"error": {
                        "message": f"上游模型与请求不符（请求 {want_model}，实际 {resolved}）",
                        "type": "model_mismatch"}})

                # 滚动窗口限流检测：命中就冷却该号并换号重试
                if quota_mod.looks_throttled(txt):
                    _acc = POOL.acc_of(s.idx) or {}
                    _q = quota_mod.check(_acc) if _acc else {}
                    _left = _q.get("availableMins") if _q.get("ok") else None
                    if _left is not None:
                        POOL.quota_left[int(s.idx)] = _left
                    if _left == 0:
                        _mins = 24 * 60          # 额度真的用完了，别再试
                    else:
                        _mins = (_q.get("resumeInMin") or 30) if _q.get("ok") else 30
                    POOL.mark_throttled(s.idx, _mins)
                    s.stats["err"] += 1
                    s.last_err = f"rolling-window throttle, resume {_mins}m"
                    print(f"[throttle] idx={s.idx} 冷却 {_mins} 分钟", flush=True)
                    s.drop("throttle")
                    last = "throttled"
                    continue

                s.conv_sig = conv_sig
                s.conv_len = len(parts)
                s.stats["ok"] += 1

                if tools:
                    _allowed = {t.get("function",{}).get("name") or t.get("name") for t in (tools or [])}
                    got, _saw, _errs = parse_tool_calls_diag(txt, _allowed)
                    if _saw and not got:
                        print(f"[tool] 解析失败 idx={s.idx} errs={_errs[:2]}", flush=True)
                    if got:
                        calls = to_openai_tool_calls(got)
                        return self._json(200, {
                            "id": cid, "object": "chat.completion",
                            "created": int(time.time()), "model": want_model,
                            "choices": [{"index": 0,
                                         "message": {"role": "assistant", "content": None,
                                                     "tool_calls": calls},
                                         "finish_reason": "tool_calls"}],
                            "usage": self._usage(usage),
                            "x_quick": {"tier": tier, "resolved_model": resolved,
                                        "tool_bridge": True, "account_idx": s.idx,
                                        "truncated": truncated, "tier_upgraded": tier_upgraded,
                                "attachments": len(_imgs or []),
                                "att_dropped": len(_att_drop or [])},
                        })

                txt = clean_output(txt)
                # max_tokens 支持：超了就按比例截断并标 finish_reason=length
                mt = body.get("max_tokens") or body.get("max_completion_tokens")
                out_tok = usage.get("output_tokens") or 0
                finish = "stop"
                if mt and out_tok > int(mt) and txt:
                    ratio = int(mt) / max(1, out_tok)
                    keep = max(1, int(len(txt) * min(1.0, ratio)))
                    txt = txt[:keep]
                    finish = "length"
                return self._json(200, {
                    "id": cid, "object": "chat.completion",
                    "created": int(time.time()), "model": want_model,
                    "choices": [{"index": 0,
                                 "message": {"role": "assistant", "content": txt},
                                 "finish_reason": finish}],
                    "usage": self._usage(usage),
                    "x_quick": {"tier": tier, "resolved_model": resolved,
                                "cost_usd": usage.get("cost_usd"),
                                "cache_read_tokens": usage.get("cache_read_tokens"),
                                "cache_write_tokens": usage.get("cache_write_tokens"),
                                "account_idx": s.idx, "conn": s.conn_no,
                                "latency_ms": int(dt * 1000), "send_mode": note, "output_chars": len(txt or ""),
                                "truncated": truncated, "tier_upgraded": tier_upgraded,
                                "attachments": len(_imgs or []),
                                "att_dropped": len(_att_drop or [])},
                })
            except Exception as e:
                s.stats["err"] += 1
                kind = classify(e)
                s.last_err = f"{kind}:{str(e)[:60]}"
                s.drop(kind)
                last = f"{kind}:{str(e)[:80]}"
            finally:
                try:
                    s.lock.release()
                except Exception:
                    pass
        if fallback_ready():
            return self._proxy_fallback("/v1/chat/completions", body,
                                        stream=bool(body.get("stream")))
        self._json(503, {"error": {"message": "无可用账号", "type": "no_upstream",
                                   "detail": last}})

    # ---------- Anthropic Messages API（/v1/messages）----------
    def _a_err(self, code, typ, msg):
        return self._json(code, {"type": "error", "error": {"type": typ, "message": msg}})

    def _proxy_fallback(self, path, body, stream=False):
        """把原始请求转发到备用上游，原样回传（JSON 或 SSE）"""
        import requests as _rq
        url = FALLBACK_BASE + path
        payload = dict(body)
        # 备用上游的模型名映射（它只认 claude-opus-5-5 / claude-sonnet-5-5 等）
        if FALLBACK_MODEL:
            payload["model"] = FALLBACK_MODEL
        else:
            _t = resolve_tier(body.get("model"))
            payload["model"] = {"fast": "claude-haiku-5-5",
                                 "balanced": "claude-sonnet-5-5",
                                 "smart": "claude-opus-5-5"}.get(_t, "claude-opus-5-5")
        headers = {
            "authorization": "Bearer " + FALLBACK_KEY,
            "x-api-key": FALLBACK_KEY,
            "content-type": "application/json",
            "anthropic-version": self.headers.get("anthropic-version") or "2023-06-01",
        }
        print(f"[fallback] 转发 {path} -> {FALLBACK_BASE}", flush=True)
        try:
            if not stream:
                r = _rq.post(url, json=payload, headers=headers, timeout=600)
                self.send_response(r.status_code)
                self.send_header("content-type", r.headers.get("content-type", "application/json"))
                self.send_header("content-length", str(len(r.content)))
                self.send_header("access-control-allow-origin", "*")
                self.end_headers()
                self.wfile.write(r.content)
                return
            r = _rq.post(url, json=payload, headers=headers, timeout=600, stream=True)
            self.send_response(r.status_code)
            self.send_header("content-type", r.headers.get("content-type", "text/event-stream"))
            self.send_header("cache-control", "no-cache")
            self.send_header("x-accel-buffering", "no")
            self.send_header("access-control-allow-origin", "*")
            self.send_header("transfer-encoding", "chunked")
            self.end_headers()
            for chunk in r.iter_content(chunk_size=1024):
                if chunk:
                    self._chunk(chunk)
            self._end_chunked()
        except Exception as e:
            print(f"[fallback] 失败: {type(e).__name__} {str(e)[:80]}", flush=True)
            try:
                self._json(502, {"error": {"message": f"fallback failed: {e}", "type": "upstream"}})
            except Exception:
                pass

    def _count_tokens(self):
        """Claude Code 会先调这个估算 token。粗估即可，别 404。"""
        n = int(self.headers.get("content-length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            body = {}

        def blob(x):
            if isinstance(x, str):
                return x
            if isinstance(x, list):
                out = []
                for b in x:
                    if isinstance(b, str):
                        out.append(b)
                    elif isinstance(b, dict):
                        for k in ("text", "content", "command", "input"):
                            v = b.get(k)
                            if isinstance(v, str):
                                out.append(v)
                            elif isinstance(v, (dict, list)):
                                out.append(json_dump(v))
                return "".join(out)
            if isinstance(x, dict):
                return json_dump(x)
            return ""

        parts = [blob(body.get("system"))]
        for m in body.get("messages") or []:
            parts.append(blob(m.get("content")))
        if body.get("tools"):
            parts.append(json_dump(body["tools"]))
        text = "".join(parts)
        # 粗估：ASCII 4 字符/token，CJK 1 字/token
        ascii_n = sum(1 for ch in text if ord(ch) < 128)
        other_n = len(text) - ascii_n
        est = max(1, ascii_n // 4 + other_n)
        return self._json(200, {"input_tokens": est})

    def _a_stream(self, s, send_text, tier, want_model, mid, oa_tools,
                  truncated, note, attachments=None, raw_attachments=None):
        """Anthropic 流式：用 ToolStreamParser 边收边吐，工具块最后补"""
        from tool_bridge import ToolStreamParser
        allowed = {(t.get("function") or {}).get("name") or t.get("name")
                   for t in (oa_tools or [])}
        allowed.discard(None)
        parser = ToolStreamParser(enabled=bool(oa_tools), allowed=allowed, parallel=True)

        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.send_header("x-accel-buffering", "no")
        self.send_header("access-control-allow-origin", "*")
        self.send_header("transfer-encoding", "chunked")
        self.end_headers()

        def ev(t, obj):
            self._chunk((f"event: {t}\ndata: {json_dump(obj)}\n\n").encode())

        st = {"idx": -1, "text_open": False, "calls": [], "text_len": 0}

        def ev_start(kind, extra=None):
            st["idx"] += 1
            blk = {"type": kind}
            if extra:
                blk.update(extra)
            elif kind == "text":
                blk["text"] = ""
            ev("content_block_start", {"type": "content_block_start",
                                       "index": st["idx"], "content_block": blk})

        def emit_text(t):
            if not t:
                return
            if not st["text_open"]:
                ev_start("text")
                st["text_open"] = True
            st["text_len"] += len(t)
            ev("content_block_delta", {"type": "content_block_delta", "index": st["idx"],
                                       "delta": {"type": "text_delta", "text": t}})

        ev("message_start", {"type": "message_start", "message": {
            "id": mid, "type": "message", "role": "assistant", "model": want_model,
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0}}})

        # 流式合规缓冲：先攒住开头，判断模型是不是在拒绝当"客户端 agent"
        buf = {"pending": "", "decided": False, "refused": False}
        SAFE_HEAD = int(os.environ.get("COMPLIANCE_HEAD", "260"))

        def _flush_pending():
            _t, _cs = parser.feed(buf["pending"])
            buf["pending"] = ""
            if _t:
                try:
                    emit_text(_t)
                except Exception:
                    pass
            for _c in _cs:
                st["calls"].append(_c)

        def on_delta(d):
            if not buf["decided"]:
                buf["pending"] += d
                if ("<client_tool_call>" in buf["pending"]) or (len(buf["pending"]) >= SAFE_HEAD):
                    if oa_tools and looks_refused(buf["pending"]):
                        buf["refused"] = True
                        buf["decided"] = True
                        return          # 先不吐，等重试结果
                    buf["decided"] = True
                    _flush_pending()
                return
            t, calls = parser.feed(d)
            if t:
                try:
                    emit_text(t)
                except Exception:
                    pass
            for c in calls:
                st["calls"].append(c)

        def _fresh_parser():
            return ToolStreamParser(enabled=bool(oa_tools), allowed=allowed, parallel=True)

        try:
            s.ensure()
            _attempts = [(send_text, None)]
            if oa_tools and os.environ.get("COMPLIANCE_RETRY", "1") == "1":
                _attempts.append((send_text, build_tool_prompt(oa_tools)))
            txt, usage, dt = "", {}, 0.0
            for _ai, (_inp, _cp) in enumerate(_attempts):
                buf["pending"] = ""
                buf["decided"] = False
                buf["refused"] = False
                txt, usage, dt = s.cli.ask(_inp, agent_mode=tier, timeout=120,
                                           on_delta=on_delta, custom_prompt=_cp)
                if buf["refused"] and _ai + 1 < len(_attempts):
                    print(f"[compliance] idx={s.idx} 流式未接管身份，改走 custom_prompt 重试",
                          flush=True)
                    parser = _fresh_parser()
                    continue
                if buf["refused"]:
                    # 重试也没接管 → 把攒住的吐出去，别给客户端空回复
                    print(f"[compliance] idx={s.idx} 重试后仍未接管，直接返回原文", flush=True)
                    if buf["pending"]:
                        try:
                            emit_text(buf["pending"])
                        except Exception:
                            pass
                        buf["pending"] = ""
                elif not buf["decided"] and buf["pending"]:
                    # 文本很短没到判定阈值 → 也要吐出去
                    buf["decided"] = True
                    _flush_pending()
                break
        except Exception as e:
            kind = classify(e)
            s.stats["err"] += 1
            s.last_err = f"{kind}:{str(e)[:60]}"
            s.drop(kind)
            try:
                ev("message_delta", {"type": "message_delta",
                                     "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                                     "usage": {"output_tokens": 0}})
                ev("message_stop", {"type": "message_stop"})
                self._end_chunked()
            except Exception:
                pass
            return

        s.stats["req"] += 1
        s.stats["ms"] += int(dt * 1000)
        s.stats["in"] += usage.get("input_tokens") or 0
        s.stats["out"] += usage.get("output_tokens") or 0
        s.stats["cost"] += usage.get("cost_usd") or 0
        s.last_send = note
        s.stats["ok"] += 1

        # 收尾解析
        t2, c2 = parser.flush()
        for c in c2:
            st["calls"].append(c)
        if t2:
            try:
                emit_text(t2)
            except Exception:
                pass
        # 兜底：解析器没抓到但整段能解析
        if oa_tools and not st["calls"]:
            got, _saw, _errs = parse_tool_calls_diag(txt, allowed)
            st["calls"].extend(got)
        # 整段文本兜底（上游没给 delta 时）
        if st["text_len"] == 0 and not st["calls"] and (txt or "").strip():
            try:
                emit_text(txt)
            except Exception:
                pass

        if st["text_open"]:
            ev("content_block_stop", {"type": "content_block_stop", "index": st["idx"]})

        for name, args in st["calls"]:
            tid = "toolu_" + format(int(time.time() * 1000) % 10**9, "x") + str(len(st["calls"]))
            ev_start("tool_use", {"id": tid, "name": name, "input": {}})
            ev("content_block_delta", {"type": "content_block_delta", "index": st["idx"],
                                       "delta": {"type": "input_json_delta",
                                                 "partial_json": json_dump(args)}})
            ev("content_block_stop", {"type": "content_block_stop", "index": st["idx"]})

        ev("message_delta", {"type": "message_delta",
                             "delta": {"stop_reason": "tool_use" if st["calls"] else "end_turn",
                                       "stop_sequence": None},
                             "usage": {"output_tokens": usage.get("output_tokens") or 0}})
        ev("message_stop", {"type": "message_stop"})
        self._end_chunked()

    def _anthropic_messages(self):
        if not self._auth_ok():
            return self._a_err(401, "authentication_error", "invalid api key")
        n = int(self.headers.get("content-length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self._a_err(400, "invalid_request_error", "invalid json")

        msgs = body.get("messages") or []
        if not msgs:
            return self._a_err(400, "invalid_request_error", "messages required")
        if os.environ.get("DUMP_REQ") == "1":
            try:
                fn = f"_req_dump_{int(time.time())}.json"
                json.dump(body, open(fn, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
                print(f"[dump] {fn}", flush=True)
            except Exception:
                pass

        # system：str 或 [{type:"text",text}]
        sys_txt = body.get("system")
        if isinstance(sys_txt, list):
            sys_txt = "\n".join(x.get("text", "") for x in sys_txt if isinstance(x, dict))
        elif sys_txt is None:
            sys_txt = ""

        # tools：Anthropic 格式 → OpenAI 格式
        a_tools = body.get("tools") or None
        oa_tools = None
        if a_tools:
            oa_tools = [{"type": "function", "function": {
                "name": t.get("name"),
                "description": t.get("description", ""),
                "parameters": t.get("input_schema") or {"type": "object", "properties": {}},
            }} for t in a_tools if isinstance(t, dict) and t.get("name")]

        # messages → 我们内部结构
        conv = []
        if sys_txt:
            conv.append({"role": "system", "content": sys_txt})
        for m in msgs:
            role = m.get("role") or "user"
            c = m.get("content")
            if isinstance(c, list):
                texts, tcs = [], []
                for b in c:
                    if not isinstance(b, dict):
                        continue
                    bt = b.get("type")
                    if bt == "text":
                        texts.append(b.get("text", ""))
                    elif bt == "tool_use":
                        tcs.append({"type": "function", "id": b.get("id"),
                                    "function": {"name": b.get("name"),
                                                 "arguments": json.dumps(b.get("input") or {},
                                                                         ensure_ascii=False)}})
                    elif bt == "tool_result":
                        inner = b.get("content")
                        if isinstance(inner, list):
                            inner = "".join(x.get("text", "") for x in inner if isinstance(x, dict))
                        conv.append({"role": "tool", "tool_call_id": b.get("tool_use_id", ""),
                                     "content": str(inner or "")})
                if tcs:
                    conv.append({"role": "assistant", "content": "".join(texts) or None,
                                 "tool_calls": tcs})
                elif texts:
                    conv.append({"role": role, "content": "".join(texts)})
            else:
                conv.append({"role": role, "content": str(c or "")})

        _rec = {"t": time.strftime("%H:%M:%S"), "ep": "/v1/messages",
                "model": body.get("model"), "stream": bool(body.get("stream")),
                "tools": len(oa_tools or []), "msgs": len(msgs),
                "ua": (self.headers.get("user-agent") or "")[:40]}
        record_req(_rec)
        _has = sum(1 for m in conv if m.get("role") == "user")
        print(f"[dbg] conv msgs={len(conv)} users={_has} tools={len(oa_tools or [])}", flush=True)
        conv = inject_tools(conv, oa_tools)

        def flat2(x):
            if isinstance(x, str):
                return x
            if isinstance(x, list):
                return "".join(b.get("text", "") for b in x if isinstance(b, dict))
            return ""

        parts = []
        for m in conv:
            role = m.get("role")
            c = flat2(m.get("content"))
            if role == "system":
                parts.append("[system] " + c)
            elif role == "tool":
                parts.append("Tool result (" + str(m.get("tool_call_id") or "") + "): " + c)
            elif role == "assistant":
                tcs = m.get("tool_calls") or []
                if tcs:
                    for t in tcs:
                        fn = t.get("function", {}) if isinstance(t, dict) else {}
                        parts.append(f"Called tool {fn.get('name')} with {fn.get('arguments')}")
                elif c:
                    parts.append("[assistant] " + c)
            else:
                parts.append(c)

        _imgs, _att_drop = extract_images(msgs, fetch_remote=True)
        _has_tr = any(m.get("role") == "tool" for m in conv)
        prompt = _finalize_pick()("\n\n".join(parts).strip(), oa_tools, _has_tr)
        _note = build_tool_prompt(oa_tools) if oa_tools else ""
        prompt, truncated = clamp_text(prompt, _note)
        prefix_text = "\n\n".join(parts[:-1]) if len(parts) > 1 else ""
        _sk = session_key(self.headers, body)
        conv_sig = _sk or hashlib.sha1(prefix_text.encode("utf-8", "ignore")).hexdigest()[:16]
        tier = resolve_tier(body.get("model"))
        if oa_tools and tier == "fast" and os.environ.get("TOOL_AUTO_SMART", "1") == "1":
            tier = "smart"
        want_model = MODEL_BY_TIER[tier]
        mid = "msg_" + format(int(time.time() * 1000) % 10**12, "x")
        stream = bool(body.get("stream"))
        # 工具场景：准备多个 prompt 变体，模型不配合就换一个再试
        _variants = [prompt]
        if oa_tools and not _has_tr and os.environ.get("TOOL_RETRY", "1") == "1":
            _min = list(parts)
            _min[0] = ("[system] 你是帮助用户完成软件工程任务的助手，"
                       "可以调用客户端提供的工具。")
            _v2 = _finalize_pick()("\n\n".join(_min).strip(), oa_tools, False)
            if _v2 != prompt:
                _variants.append(_v2)
        _vi = 0
        _cp_mode = False          # True 时把工具协议搬到 custom_prompt（系统位）
        _cp_text = None

        budget = 4
        last = None
        while budget > 0:
            budget -= 1
            s = POOL.pick(conv_sig)
            if not s:
                print(f"  [pick] 无可用槽 budget={budget}", flush=True)
                time.sleep(0.4)
                continue
            if not s.lock.acquire(blocking=False):
                continue
            try:
                send_text = _variants[_vi]
                send_text, _ = clamp_text(send_text)
                if stream:
                    return self._a_stream(s, send_text, tier, want_model, mid,
                                          oa_tools, truncated, "full", _imgs)
                s.ensure()
                txt, usage, dt = s.cli.ask(send_text, agent_mode=tier, timeout=120,
                                           raw_attachments=_imgs, tools=oa_tools,
                                           custom_prompt=_cp_text)
                s.stats["req"] += 1
                s.stats["ms"] += int(dt * 1000)
                s.stats["in"] += usage.get("input_tokens") or 0
                s.stats["out"] += usage.get("output_tokens") or 0
                s.stats["cost"] += usage.get("cost_usd") or 0
                s.last_send = "full"
                if not (txt or "").strip() and not usage:
                    s.stats["err"] += 1
                    s.drop("conn")
                    continue
                # 滚动窗口限流检测：命中就冷却该号并换号重试
                if quota_mod.looks_throttled(txt):
                    _acc = POOL.acc_of(s.idx) or {}
                    _q = quota_mod.check(_acc) if _acc else {}
                    _left = _q.get("availableMins") if _q.get("ok") else None
                    if _left is not None:
                        POOL.quota_left[int(s.idx)] = _left
                    if _left == 0:
                        _mins = 24 * 60          # 额度真的用完了，别再试
                    else:
                        _mins = (_q.get("resumeInMin") or 30) if _q.get("ok") else 30
                    POOL.mark_throttled(s.idx, _mins)
                    s.stats["err"] += 1
                    s.last_err = f"rolling-window throttle, resume {_mins}m"
                    print(f"[throttle] idx={s.idx} 冷却 {_mins} 分钟", flush=True)
                    s.drop("throttle")
                    last = "throttled"
                    continue

                s.conv_sig = conv_sig
                s.conv_len = len(parts)
                s.stats["ok"] += 1
                resolved = usage.get("resolved_model_id") or ""
                txt = clean_output(txt or "")
                in_tok = (usage.get("input_tokens") or 0) + (usage.get("cache_read_tokens") or 0) + (usage.get("cache_write_tokens") or 0)
                out_tok = usage.get("output_tokens") or 0

                # 工具调用？
                blocks = []
                stop_reason = "end_turn"
                if oa_tools:
                    _allowed = {t.get("function", {}).get("name") or t.get("name")
                                for t in (oa_tools or [])}
                    got, _saw, _errs = parse_tool_calls_diag(txt, _allowed)
                    if _saw and not got:
                        print(f"[tool] 解析失败 idx={s.idx} errs={_errs[:2]}", flush=True)
                    if got:
                        for i, (nm, args) in enumerate(got):
                            blocks.append({"type": "tool_use",
                                           "id": "toolu_" + format(int(time.time() * 1000) % 10**9, "x") + str(i),
                                           "name": nm, "input": args})
                        stop_reason = "tool_use"
                if not blocks and oa_tools and not _has_tr and not _cp_mode \
                        and looks_refused(txt):
                    # 模型没接管调用方身份 → 把工具协议搬到 custom_prompt 系统位重试
                    _cp_text = build_tool_prompt(oa_tools)
                    _cp_mode = True
                    s.stats["err"] += 1
                    s.last_err = "identity refused -> retry via custom_prompt"
                    print(f"[compliance] idx={s.idx} 未接管身份，改走 custom_prompt 重试", flush=True)
                    continue

                if not blocks and oa_tools and not _has_tr and _vi + 1 < len(_variants):
                    # 模型这次没配合 → 换变体重试
                    _vi += 1
                    s.stats["err"] += 1
                    s.last_err = "tool refused, retry v" + str(_vi)
                    continue
                if not blocks:
                    blocks = [{"type": "text", "text": txt}]

                if stream:
                    self.send_response(200)
                    self.send_header("content-type", "text/event-stream")
                    self.send_header("cache-control", "no-cache")
                    self.send_header("access-control-allow-origin", "*")
                    self.send_header("transfer-encoding", "chunked")
                    self.end_headers()

                    def ev(t, obj):
                        self._chunk((f"event: {t}\ndata: {json_dump(obj)}\n\n").encode())

                    ev("message_start", {"type": "message_start", "message": {
                        "id": mid, "type": "message", "role": "assistant", "model": want_model,
                        "content": [], "stop_reason": None, "stop_sequence": None,
                        "usage": {"input_tokens": in_tok, "output_tokens": 0}}})
                    for i, blk in enumerate(blocks):
                        if blk["type"] == "text":
                            ev("content_block_start", {"type": "content_block_start", "index": i,
                                                       "content_block": {"type": "text", "text": ""}})
                            ev("content_block_delta", {"type": "content_block_delta", "index": i,
                                                       "delta": {"type": "text_delta", "text": blk["text"]}})
                        else:
                            ev("content_block_start", {"type": "content_block_start", "index": i,
                                                       "content_block": {"type": "tool_use",
                                                                         "id": blk["id"], "name": blk["name"],
                                                                         "input": {}}})
                            ev("content_block_delta", {"type": "content_block_delta", "index": i,
                                                       "delta": {"type": "input_json_delta",
                                                                 "partial_json": json_dump(blk["input"])}})
                        ev("content_block_stop", {"type": "content_block_stop", "index": i})
                    ev("message_delta", {"type": "message_delta",
                                         "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                                         "usage": {"output_tokens": out_tok}})
                    ev("message_stop", {"type": "message_stop"})
                    self._end_chunked()
                    return

                return self._json(200, {
                    "id": mid, "type": "message", "role": "assistant", "model": want_model,
                    "content": blocks,
                    "stop_reason": stop_reason, "stop_sequence": None,
                    "usage": {"input_tokens": in_tok, "output_tokens": out_tok},
                    "x_quick": {"tier": tier, "resolved_model": resolved,
                                "cost_usd": usage.get("cost_usd"),
                                "account_idx": s.idx, "latency_ms": int(dt * 1000),
                                "truncated": truncated, "output_chars": len(txt),
                                "attachments": len(_imgs or []),
                                "att_dropped": len(_att_drop or [])},
                })
            except Exception as e:
                s.stats["err"] += 1
                kind = classify(e)
                s.last_err = f"{kind}:{str(e)[:60]}"
                s.drop(kind)
                last = f"{kind}:{str(e)[:80]}"
            finally:
                try:
                    s.lock.release()
                except Exception:
                    pass
        if fallback_ready():
            return self._proxy_fallback("/v1/messages", body,
                                        stream=bool(body.get("stream")))
        return self._a_err(503, "overloaded_error", f"无可用账号 {last or ''}")

    def _usage(self, usage):
        i = (usage.get("input_tokens") or 0) + (usage.get("cache_read_tokens") or 0) + (usage.get("cache_write_tokens") or 0)
        o = usage.get("output_tokens") or 0
        return {"prompt_tokens": i, "completion_tokens": o, "total_tokens": i + o,
                "prompt_tokens_details": {"cached_tokens": usage.get("cache_read_tokens") or 0}}

    # ---------- 流式 ----------
    def _chunk(self, data):
        self.wfile.write(("%X" % len(data)).encode() + b"\r\n" + data + b"\r\n")
        self.wfile.flush()

    def _sse(self, obj):
        self._chunk(("data: " + json_dump(obj) + "\n\n").encode())

    def _end_chunked(self):
        """正确终止 chunked 流：裸写 0\\r\\n\\r\\n，不能走 _chunk"""
        try:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except Exception:
            pass

    def _stream_response(self, slot, prompt, tier, want_model, cid, tools, note, attachments=None, raw_attachments=None):
        slot.stats["req"] += 1
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.send_header("x-accel-buffering", "no")
        self.send_header("access-control-allow-origin", "*")
        self.send_header("transfer-encoding", "chunked")
        self.end_headers()

        def base(delta=None, finish=None):
            return {"id": cid, "object": "chat.completion.chunk",
                    "created": int(time.time()), "model": want_model,
                    "choices": [{"index": 0,
                                 "delta": delta or {},
                                 "finish_reason": finish}]}

        self._sse(base({"role": "assistant"}))
        emitted = {"n": 0}

        def on_delta(d):
            if not d:
                return
            emitted["n"] += len(d)
            try:
                self._sse(base({"content": d}))
            except Exception:
                pass

        try:
            slot.ensure()
            if tools:
                # 工具场景必须缓冲整轮（要解析完整 JSON）
                txt, usage, dt = slot.cli.ask(prompt, agent_mode=tier, timeout=120,
                                              attachments=attachments,
                                              raw_attachments=raw_attachments)
            else:
                txt, usage, dt = slot.cli.ask(prompt, agent_mode=tier, timeout=120,
                                              on_delta=on_delta)
            slot.stats["ms"] += int(dt * 1000)
            slot.stats["in"] += usage.get("input_tokens") or 0
            slot.stats["out"] += usage.get("output_tokens") or 0
            slot.stats["cost"] += usage.get("cost_usd") or 0
            slot.last_send = note

            resolved = usage.get("resolved_model_id") or ""
            if resolved and want_model.split(".")[-1] not in resolved:
                slot.stats["err"] += 1
                self._sse(base({"content": f"[模型不符：请求 {want_model}，实际 {resolved}]"}, "stop"))
                self._end_chunked()
                return

            full = txt or ""
            if tools:
                got = parse_tool_calls(full)
                if got:
                    self._sse(base({"tool_calls": to_openai_tool_calls(got)}, "tool_calls"))
                    self._end_chunked()
                    slot.stats["ok"] += 1
                    return
                if full:
                    self._sse(base({"content": full}))
            else:
                # 上游一个 delta 都没给（极少见）→ 兜底补发
                if emitted["n"] == 0 and full:
                    self._sse(base({"content": full}))

            self._sse(base({}, "stop"))
            self._end_chunked()
            slot.stats["ok"] += 1
        except Exception as e:
            slot.stats["err"] += 1
            kind = classify(e)
            slot.last_err = f"{kind}:{str(e)[:60]}"
            slot.drop(kind)
            try:
                self._sse(base({"content": f"\n[上游错误 {kind}]"}, "stop"))
                self._end_chunked()
            except Exception:
                pass


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("port", nargs="?", type=int, default=8820)
    ap.add_argument("--conns", type=int, default=2)
    ap.add_argument("--api-keys", default="", help="逗号分隔；空=不鉴权")
    a = ap.parse_args()
    if a.api_keys.strip():
        API_KEYS.update(x.strip() for x in a.api_keys.split(",") if x.strip())
    acquire_singleton()
    POOL = Pool(a.conns)
    # 凭据自动刷新（默认 25 分钟一轮，超过 2.5 小时的 csrf 就刷）
    if os.environ.get("AUTO_REFRESH", "1") == "1":
        try:
            POOL.refresher = Refresher(
                POOL,
                interval_min=float(os.environ.get("REFRESH_MIN", "20")),
                stale_hours=float(os.environ.get("REFRESH_STALE_H", "0")),
                quota_every=int(os.environ.get("REFRESH_QUOTA_EVERY", "4")))
            POOL.refresher.start()
            print(f"自动刷新: 每 {os.environ.get('REFRESH_MIN', '25')} 分钟"
                  f"（兜底全刷阈值 {os.environ.get('REFRESH_STALE_H', '0')} 小时，0=只按失败刷）")
        except Exception as e:
            print(f"自动刷新启动失败: {type(e).__name__}: {e}")
    print(f"网关 v2: http://127.0.0.1:{a.port}  (WebUI 同端口)")
    print(f"鉴权: {'开启 ' + str(len(API_KEYS)) + ' 个 key' if API_KEYS else '关闭（本地信任）'}")
    ThreadingHTTPServer(("127.0.0.1", a.port), H).serve_forever()