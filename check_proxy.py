"""check_proxy.py —— 一键体检住宅代理（换完代理后先跑这个）

用法:
  python check_proxy.py
  python check_proxy.py --file "C:\\path\\代理.txt" --n 8

判定:
  ✅ 200  → 可用
  403 auth fail → 账号密码被服务商拒了（改密码后重新复制）
  403 forbidden ip=... → 源 IP 不在白名单
  502     → 中转/上游异常
"""
import argparse
import base64
import os
import socket
import time

import requests

requests.packages.urllib3.disable_warnings()

DEFAULT_FILE = os.environ.get("PROXY_FILE", "proxy.txt")
CLASH_HOST = os.environ.get("CLASH_HOST", "127.0.0.1")
CLASH_PORT = int(os.environ.get("CLASH_PORT", "7897"))
CLASH = f"http://{CLASH_HOST}:{CLASH_PORT}"


def load(path, n):
    out = []
    for line in open(path, encoding="utf-8", errors="ignore"):
        s = line.strip()
        if s and s.count(":") >= 3:
            out.append(s)
        if len(out) >= n:
            break
    return out


def check_auth(line, timeout=20):
    """走 Clash 手工 CONNECT + Basic 认证，看服务商原始返回"""
    p = line.split(":")
    host, port, user, pwd = p[0], p[1], p[2], p[3]
    auth = base64.b64encode(f"{user}:{pwd}".encode()).decode()
    try:
        s = socket.create_connection((CLASH_HOST, CLASH_PORT), timeout=timeout)
        s.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode())
        first = s.recv(200).decode("latin1", "ignore").split("\r\n")[0]
        if "200" not in first:
            s.close()
            return "CONNECT_FAIL", first
        s.sendall((f"GET http://httpbin.org/ip HTTP/1.1\r\nHost: httpbin.org\r\n"
                   f"Proxy-Authorization: Basic {auth}\r\nProxy-Connection: close\r\n\r\n").encode())
        time.sleep(5)
        s.settimeout(10)
        buf = b""
        try:
            while len(buf) < 3000:
                d = s.recv(4096)
                if not d:
                    break
                buf += d
        except Exception:
            pass
        s.close()
        txt = buf.decode("latin1", "ignore")
        line1 = txt.split("\r\n")[0] if txt else "(空)"
        msg = next((l.strip() for l in txt.split("\n") if "msg:" in l), "")
        if "200" in line1:
            return "OK", txt[-200:]
        return line1, msg
    except Exception as e:
        return type(e).__name__, str(e)[:80]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", default=DEFAULT_FILE)
    ap.add_argument("--n", type=int, default=6)
    a = ap.parse_args()

    lines = load(a.file, a.n)
    print(f"文件: {a.file}")
    print(f"抽样 {len(lines)} 条\n")
    ok = 0
    for i, line in enumerate(lines):
        st, detail = check_auth(line)
        good = "OK" in str(st) and "200" in str(st)
        ok += 1 if good else 0
        host = line.split(":")[0]
        print(f"  [{i}] {host:<22} {'✅' if good else '❌'} {st}  {detail[:70]}")
        time.sleep(1)

    print(f"\n可用 {ok}/{len(lines)}")
    if ok == 0:
        print("""
排查顺序:
  1) 403 里出现 "auth fail" → 账号密码失效，去服务商后台重新复制代理配置
  2) 403 里出现 "forbidden ip=" → 源 IP 不在白名单，后台加白或换节点
  3) 502 / 超时 → 中转或上游异常，先确认 Clash 开着（7897 端口）
""")


if __name__ == "__main__":
    main()