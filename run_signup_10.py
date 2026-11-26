"""run_signup_10.py —— 10 并发注册驱动

输入可以是:
  A) pool_new_alive_url.json 里已有的邮箱（缺号时补位）
  B) 指定 "email----key" 或 "email----url" 的文件

用法:
  python run_signup_10.py --workers 10 --limit 20
  python run_signup_10.py --pool my_pool.txt --workers 10
"""
import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

sys.path.insert(0, r"D:\zhuceji")
from core.proxy_chain import ProxyChainRelay

requests.packages.urllib3.disable_warnings()

CLASH_HOST = os.environ.get("CLASH_HOST", "127.0.0.1")
CLASH_API_PORT = os.environ.get("CLASH_API_PORT", "9097")
API = f"http://{CLASH_HOST}:{CLASH_API_PORT}"
HEAD = {"Authorization": "Bearer " + os.environ.get("CLASH_SECRET", "")}
GOOD_NODE = os.environ.get("CLASH_NODE", "")   # 留空 = 不切换节点
PROXY_POOL = os.environ.get("PROXY_FILE", "proxy.txt")

_lock = threading.Lock()
_done = []
_proxy_cursor = [0]


def clash_use(name):
    if not name:
        return None          # 没配置就不动节点
    try:
        avail = requests.get(f"{API}/proxies/GLOBAL", headers=HEAD, timeout=15).json().get("all", [])
        hit = [n for n in avail if name in n]
        if not hit:
            return None
        requests.put(f"{API}/proxies/GLOBAL", headers=HEAD, json={"name": hit[0]}, timeout=15)
        time.sleep(2)
        return requests.get(f"{API}/proxies/GLOBAL", headers=HEAD, timeout=15).json().get("now")
    except Exception:
        return None


def proxy_lines():
    return [l.strip() for l in open(PROXY_POOL, encoding="utf-8", errors="ignore")
            if l.strip() and l.count(":") >= 3]


def next_proxy(lines):
    with _lock:
        i = _proxy_cursor[0]
        _proxy_cursor[0] = (i + 1) % len(lines)
    return lines[i]


def make_relay(line):
    p = line.split(":")
    r = ProxyChainRelay(f"http://{p[2]}:{p[3]}@{p[0]}:{p[1]}",
                        "http://127.0.0.1:7897", timeout=25.0)
    r.start()
    return r


def check_ip(proxy):
    try:
        r = requests.get("https://api.ipify.org?format=json",
                         proxies={"http": proxy, "https": proxy}, timeout=18, verify=False)
        return r.json().get("ip")
    except Exception:
        return None


def load_pool(path):
    """返回 [{i, email, url}]；i 是池内下标"""
    if path and path.lower().endswith(".json") and os.path.exists(path):
        data = json.load(open(path, encoding="utf-8"))
        return [{"i": k, "email": d.get("email"), "url": d.get("url")} for k, d in enumerate(data)]
    if path and os.path.exists(path):
        out = []
        for i, line in enumerate(open(path, encoding="utf-8", errors="ignore")):
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            if "----" in s:
                email, rest = s.split("----", 1)
                out.append({"idx": i, "email": email.strip(), "url": rest.strip()})
            elif "@" in s:
                out.append({"idx": i, "email": s, "url": ""})
        return out
    pool = json.load(open("pool_new_alive_url.json", encoding="utf-8"))
    return [{"idx": i, "email": p.get("email"), "url": p.get("url")} for i, p in enumerate(pool)]


def worker(task, lines, budget):
    idx = task["idx"]
    email = task["email"]
    pool_file = task.get("pool_file") or ""
    base_idx = task.get("base_idx") or 0
    for attempt in range(budget):
        relay = None
        try:
            relay = make_relay(next_proxy(lines))
            ip = check_ip(relay.proxy_url)
            if not ip:
                relay.close()
                relay = None
                continue
            env = dict(os.environ)
            env.update({"RELAY": relay.proxy_url, "HEADLESS": "1",
                        "PYTHONIOENCODING": "utf-8"})
            if pool_file:
                env["POOL_FILE"] = pool_file
                env["BASE_IDX"] = str(base_idx)
            p = subprocess.run(["node", "signup_profile.mjs", str(idx)],
                               capture_output=True, text=True, encoding="utf-8",
                               errors="ignore", env=env, timeout=1500)
            tail = [l for l in (p.stdout or "").splitlines() if l.strip()][-2:]
            try:
                r = json.loads(Path(f"qr_{idx}.json").read_text(encoding="utf-8"))
                ok = bool(r.get("ok"))
                acc = r.get("quickAccountId") or ""
                err = (r.get("error") or r.get("stage") or "")[:40]
            except Exception:
                ok, acc, err = False, "", "qr缺失"
            line = f"[{idx}] {email} ip={ip} {'✅' + acc if ok else '❌ ' + err}"
            print(line, flush=True)
            with _lock:
                _done.append({"idx": idx, "email": email, "ok": ok, "acc": acc,
                              "ip": ip, "err": err})
                Path("signup_10.json").write_text(
                    json.dumps(_done, ensure_ascii=False, indent=2), encoding="utf-8")
            if ok:
                # 注册成功后补抓 csrf + cookies（新号首屏要等约 40 秒）
                try:
                    g = subprocess.run(["node", "grab_csrf_long.mjs", str(idx)],
                                       capture_output=True, text=True, encoding="utf-8",
                                       errors="ignore", env=env, timeout=300)
                    for ln in (g.stdout or "").splitlines():
                        if "csrf=" in ln or "额度" in ln or "已写入" in ln:
                            print(f"  [补凭据{idx}] {ln.strip()[:100]}", flush=True)
                except Exception as e:
                    print(f"  [补凭据{idx}] 异常 {type(e).__name__}", flush=True)
                return True
        except Exception as e:
            print(f"[{idx}] 异常 {type(e).__name__}: {str(e)[:60]}", flush=True)
        finally:
            if relay:
                try:
                    relay.close()
                except Exception:
                    pass
        time.sleep(1)
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=10)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--budget", type=int, default=3)
    ap.add_argument("--pool", default="")
    ap.add_argument("--base-idx", type=int, default=1000)
    a = ap.parse_args()

    pool = load_pool(a.pool)
    print(f"Clash 节点: {clash_use(GOOD_NODE)}", flush=True)
    lines = proxy_lines()
    print(f"代理行: {len(lines)} | 待注册 {len(pool)} | 并发 {a.workers}", flush=True)
    if a.limit:
        pool = pool[: a.limit]
        print(f"限流后: {len(pool)} 个", flush=True)

    # 把池内下标映射成全局 idx，并带上池文件
    tasks = []
    for t in pool:
        tasks.append({"idx": a.base_idx + int(t["i"]), "email": t["email"],
                      "pool_file": a.pool, "base_idx": a.base_idx})

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        list(ex.map(lambda t: worker(t, lines, a.budget), tasks))

    ok = sum(1 for r in _done if r["ok"])
    print(f"\n=== 完成 {ok}/{len(pool)} | 耗时 {(time.time()-t0)/60:.1f} 分钟 ===", flush=True)


if __name__ == "__main__":
    main()