"""attachments.py —— Quick 附件三段式（上传 → DLP → 投递）

反推自网页 bundle:
  · ConversationServiceFileAttachmentClient.PROXY_PATH = "/qs-file-proxy"
  · DLP = "/quicksight/dlp/internal"
  · 投递 = invocations/rpc?innerPath=files/upload/{thread}
  · QBS 代理基址 = /sn/account/{ACC}/qbsproxy/{service}

实测：
  POST {base}/qs-file-proxy/accounts/{ACC}/attachments/presigned-url
  → 200 {"attachmentId": "..."}
"""
import base64
import hashlib
import json
import os
import time
from urllib.parse import urlencode

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

HOST = "quick.aws.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36")

EXT = {
    "image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png",
    "image/webp": ".webp", "image/gif": ".gif", "image/bmp": ".bmp",
    "application/pdf": ".pdf", "text/plain": ".txt",
    "text/markdown": ".md", "application/json": ".json",
}


def ext_for(mime):
    return EXT.get((mime or "").split(";")[0].strip().lower(), ".bin")


class AttachmentError(Exception):
    pass


class Uploader:
    def __init__(self, acc):
        self.acc = acc
        self.account = acc.get("accountId") or acc.get("account")
        self.csrf = acc.get("csrf") or ""
        if acc.get("cookie"):
            self.cookie = acc["cookie"]
        else:
            self.cookie = "; ".join(
                f"{c['name']}={c['value']}" for c in acc.get("cookies") or [])
        self.base = f"https://{HOST}/sn/account/{self.account}/qbsproxy"
        self.cache = {}   # sha256 -> (attachmentId, path)
        self.sess = requests.Session()
        _rt = Retry(total=3, backoff_factor=1.2,
                    status_forcelist=(429, 500, 502, 503, 504),
                    allowed_methods=frozenset(["GET", "POST", "PUT", "HEAD"]),
                    raise_on_status=False)
        _ad = HTTPAdapter(max_retries=_rt, pool_connections=4, pool_maxsize=8)
        self.sess.mount("https://", _ad)
        self.sess.mount("http://", _ad)

    def _hdr(self, extra=None):
        h = {
            "cookie": self.cookie,
            "origin": f"https://{HOST}",
            "referer": f"https://{HOST}/",
            "user-agent": UA,
            "accept": "*/*",
        }
        if extra:
            h.update(extra)
        return h

    # ---------- Step 1 ----------
    def upload(self, data, name, mime):
        q = urlencode({
            "awsAccountId": self.account,
            "name": name,
            "contentType": mime,
            "contentLength": str(len(data)),
            "surfaceType": "WEB_EXPERIENCE",
            "mbtc": self.csrf,
        })
        url = (f"{self.base}/qs-file-proxy/accounts/{self.account}"
               f"/attachments/presigned-url?{q}")
        r = self.sess.post(url, data=data,
                           headers=self._hdr({"content-type": mime}), timeout=120)
        if r.status_code != 200:
            raise AttachmentError(f"upload HTTP {r.status_code}: {r.text[:160]}")
        try:
            aid = r.json().get("attachmentId")
        except Exception:
            raise AttachmentError(f"upload 返回非 JSON: {r.text[:160]}")
        if not aid:
            raise AttachmentError(f"upload 没有 attachmentId: {r.text[:160]}")
        return aid

    # ---------- Step 2 ----------
    def wait_dlp(self, att_id, tries=8):
        url = (f"{self.base}/quicksight/dlp/internal/{self.account}"
               f"/data-loss-prevention/job/describe-user-aware"
               f"?mbtc={self.csrf}")
        for i in range(tries):
            try:
                r = self.sess.post(url, json={"ClientReferenceId": att_id},
                                   headers=self._hdr({"content-type": "application/json"}),
                                   timeout=30)
                if r.status_code in (404, 405):
                    return "skip"      # 没有 DLP 也允许
                if r.status_code == 200:
                    try:
                        j = r.json()
                    except Exception:
                        return "unknown"
                    st = str(j.get("dlpJobStatus") or j.get("status") or "").upper()
                    act = str(j.get("policyAction") or j.get("action") or "").upper()
                    if st in ("NOT_APPLICABLE", "SKIPPED"):
                        return "skip"
                    if st == "COMPLETED":
                        if act in ("BLOCK", "DENY"):
                            raise AttachmentError("被 DLP 拦截")
                        return "ok"
                    if st in ("FAILED", "ERROR"):
                        raise AttachmentError(f"DLP 失败 {st}")
            except AttachmentError:
                raise
            except Exception:
                pass
            time.sleep(0.6)
        return "timeout"

    # ---------- Step 3 ----------
    def deliver(self, att_id, thread_id):
        q = urlencode({
            "innerPath": f"files/upload/{thread_id}",
            "_method": "POST",
            "mbtc": self.csrf,
        })
        url = (f"{self.base}/quicksight/accounts/{self.account}"
               f"/invocations/rpc?{q}")
        r = self.sess.post(url, json={"attachmentId": att_id},
                           headers=self._hdr({"content-type": "application/json"}),
                           timeout=60)
        if r.status_code not in (200, 201):
            raise AttachmentError(f"deliver HTTP {r.status_code}: {r.text[:200]}")
        return f"files/upload/{thread_id}"

    # ---------- 组合 ----------
    def send(self, data, name, mime, thread_id):
        """返回可放进 user_message.payload.attachments 的对象"""
        sha = hashlib.sha256(data).hexdigest()
        if sha in self.cache:
            aid, path = self.cache[sha]
            try:
                path = self.deliver(aid, thread_id)
                return self._obj(name, len(data), mime, aid, path, sha), "cached"
            except Exception:
                self.cache.pop(sha, None)
        aid = self.upload(data, name, mime)
        self.wait_dlp(aid)
        path = self.deliver(aid, thread_id)
        self.cache[sha] = (aid, path)
        return self._obj(name, len(data), mime, aid, path, sha), "uploaded"

    def _obj(self, name, size, mime, aid, path, sha):
        return {
            "type": "image" if (mime or "").startswith("image/") else "file",
            "name": name,
            "size": size,
            "mimeType": mime,
            "path": path,
            "attachmentId": aid,
            "contentSha256": sha,
        }


if __name__ == "__main__":
    import sys
    idx = int(sys.argv[1]) if len(sys.argv) > 1 else 1
    accs = json.load(open("accounts.json", encoding="utf-8-sig"))
    acc = next(x for x in accs if x["idx"] == idx)

    # 造一张 400x400 纯绿图（约几百 KB）
    try:
        from PIL import Image
        import io
        im = Image.new("RGB", (400, 400), (0, 200, 0))
        b = io.BytesIO()
        im.save(b, "PNG")
        data = b.getvalue()
    except Exception:
        data = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8"
            "z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
    print(f"图片 {len(data)} 字节")

    up = Uploader(acc)
    t0 = time.time()
    try:
        obj, mode = up.send(data, "green400.png", "image/png", "probe-thread")
        print(f"[{mode}] {time.time()-t0:.1f}s")
        print(json.dumps(obj, ensure_ascii=False, indent=1))
    except Exception as e:
        print("失败:", type(e).__name__, str(e)[:200])
