"""quota.py —— 查账号额度与滚动窗口限流状态

关键字段（实测）:
  entitlements[0].numMinsAvailable        剩余额度（分钟）
  entitlements[0].rateLimitStatus.isThrottled     是否被滚动窗口限流
  entitlements[0].rateLimitStatus.estimatedMinutesToResume  多少分钟后恢复
  entitlements[0].rateLimitStatus.reason  ROLLING_WINDOW_LIMIT_EXCEEDED
"""
import json
from urllib.parse import quote

import requests

requests.packages.urllib3.disable_warnings()

HOST = "quick.aws.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36")


def check(acc, timeout=25):
    """返回 {availableMins, isThrottled, resumeInMin, reason, ok}"""
    acc_id = acc.get("accountId") or acc.get("account")
    csrf = acc.get("csrf") or ""
    if not acc_id or not csrf:
        return {"ok": False, "err": "缺 accountId/csrf"}
    if acc.get("cookie"):
        ck = acc["cookie"]
    else:
        ck = "; ".join(f"{c['name']}={c['value']}" for c in acc.get("cookies") or [])
    u = (f"https://{HOST}/sn/account/{acc_id}/qbsproxy/quicksight/agenticmetering/v1/"
         f"get-available-entitlement-units?unitType=AUTOMATION_AGENT_HOUR_UNIT"
         f"&mbtc={quote(csrf, safe='')}")
    try:
        r = requests.get(u, headers={
            "cookie": ck, "user-agent": UA, "origin": f"https://{HOST}",
            "accept": "application/json",
        }, timeout=timeout, verify=False)
        if r.status_code != 200:
            return {"ok": False, "err": f"HTTP {r.status_code}"}
        j = r.json()
        e = (j.get("entitlements") or [{}])[0] or {}
        rl = e.get("rateLimitStatus") or {}
        return {
            "ok": True,
            "availableMins": e.get("numMinsAvailable"),
            "provisionedMins": e.get("numMinsProvisioned"),
            "overageAllowed": e.get("overageAllowed"),
            "isThrottled": bool(rl.get("isThrottled")),
            "resumeInMin": rl.get("estimatedMinutesToResume"),
            "consumptionPct": rl.get("consumptionPercentage"),
            "reason": rl.get("reason") or "",
        }
    except Exception as e:
        return {"ok": False, "err": f"{type(e).__name__}: {str(e)[:50]}"}


THROTTLE_PHRASES = ("usage limit", "rate limit", "reached your", "too many requests")


def looks_throttled(text):
    t = (text or "").lower()
    return any(p in t for p in THROTTLE_PHRASES)


if __name__ == "__main__":
    import sys
    idx = int(sys.argv[1]) if len(sys.argv) > 1 else 1
    accs = json.load(open("accounts.json", encoding="utf-8-sig"))
    a = next(x for x in accs if int(x["idx"]) == idx)
    print(json.dumps(check(a), ensure_ascii=False, indent=1))


def refresh_all(path="accounts.json", concurrency=8, quiet=False):
    """批量查额度+限流，写回 accounts.json

    写入字段:
      quota.availableMins / provisionedMins / isThrottled / resumeInMin / reason
      quota.checkedAt      本次查询时间（ISO）
      throttledUntil       如果不限流则为 null，否则是恢复时间（ISO）
    返回统计 dict
    """
    import concurrent.futures
    import datetime
    import threading

    accs = json.load(open(path, encoding="utf-8-sig"))
    lock = threading.Lock()
    results = {}

    def work(a):
        r = check(a)
        with lock:
            results[int(a["idx"])] = r
        return r

    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as ex:
        list(ex.map(work, accs))

    now = datetime.datetime.now(datetime.timezone.utc)
    ok = thr = fail = 0
    for a in accs:
        idx = int(a["idx"])
        r = results.get(idx) or {}
        if not r.get("ok"):
            fail += 1
            continue
        ok += 1
        q = a.get("quota") or {}
        q.update({
            "availableMins": r.get("availableMins"),
            "provisionedMins": r.get("provisionedMins"),
            "isThrottled": r.get("isThrottled"),
            "resumeInMin": r.get("resumeInMin"),
            "reason": r.get("reason"),
            "checkedAt": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        })
        a["quota"] = q
        if r.get("isThrottled"):
            thr += 1
            mins = r.get("resumeInMin") or 30
            a["throttledUntil"] = (now + datetime.timedelta(minutes=int(mins))).strftime(
                "%Y-%m-%dT%H:%M:%SZ")
        else:
            a["throttledUntil"] = None

    json.dump(accs, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    stat = {"total": len(accs), "ok": ok, "throttled": thr, "fail": fail}
    if not quiet:
        tot = sum((a.get("quota") or {}).get("availableMins") or 0 for a in accs)
        print(f"额度刷新: {ok}/{len(accs)} 成功 | 限流 {thr} | 失败 {fail}")
        print(f"总可用: {tot} 分钟 = {tot/60:.1f} 小时")
    return stat
