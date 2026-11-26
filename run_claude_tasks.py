"""run_claude_tasks.py —— 串行跑 Claude Code 任务（UTF-8 安全版）

修掉的两个坑:
  1) 提示词里有 `>` 会被 cmd 当成重定向 → 改成从 stdin 传
  2) 中文参数在 cmd 里被编码破坏 → 提示词写 UTF-8 文件，用 type 管道喂进去

用法:
  python run_claude_tasks.py --tasks tasks.txt
  python run_claude_tasks.py --prompt "用 Bash 执行 hostname"
"""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

WORKDIR = r"D:\kiro-shiyong\kiro_stu"
OUT = "claude_tasks.json"


IS_WIN = os.name == "nt"
# Linux/macOS 上没有 CREATE_NO_WINDOW，用 getattr 兜底
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def kill_claude():
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/IM", "claude.exe", "/F"],
                           capture_output=True, timeout=15)
        else:
            subprocess.run(["pkill", "-f", "claude"], capture_output=True, timeout=15)
    except Exception:
        pass


def run_one(prompt, timeout=240):
    kill_claude()
    time.sleep(0.5)
    pf = Path(WORKDIR) / "_ct_prompt.txt"
    of = Path(WORKDIR) / "_ct_out.txt"
    ef = Path(WORKDIR) / "_ct_err.txt"
    # 提示词用 UTF-8 写文件，避免 cmd 编码破坏
    pf.write_text(prompt, encoding="utf-8")
    for f in (of, ef):
        if f.exists():
            f.unlink()

    # 直接用 Python 写 stdin（UTF-8 字节），不走 cmd 的参数/管道解析
    if IS_WIN:
        cmd = ["cmd", "/c", "claude -p --dangerously-skip-permissions"]
    else:
        cmd = ["bash", "-lc", "claude -p --dangerously-skip-permissions"]
    t0 = time.time()
    try:
        p = subprocess.Popen(cmd, cwd=WORKDIR,
                             stdin=subprocess.PIPE,
                             stdout=open(of, "w", encoding="utf-8"),
                             stderr=open(ef, "w", encoding="utf-8"),
                             creationflags=_NO_WINDOW)
        try:
            p.communicate(prompt.encode("utf-8"), timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                p.kill()
            except Exception:
                pass
            kill_claude()
            return False, f"[超时 {timeout}s]", time.time() - t0
        dt = time.time() - t0
        txt = of.read_text(encoding="utf-8", errors="ignore").strip()
        err = ef.read_text(encoding="utf-8", errors="ignore").strip()
        if not txt and err:
            return False, f"[stderr] {err[:200]}", dt
        if not txt:
            return False, "[无输出]", dt
        return True, txt, dt
    except Exception as e:
        return False, f"[异常] {type(e).__name__}: {str(e)[:80]}", time.time() - t0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tasks", default="")
    ap.add_argument("--prompt", default="")
    ap.add_argument("--timeout", type=int, default=240)
    ap.add_argument("--retry", type=int, default=1)
    a = ap.parse_args()

    tasks = []
    if a.prompt:
        tasks.append(a.prompt)
    if a.tasks:
        for line in open(a.tasks, encoding="utf-8", errors="ignore"):
            s = line.strip().lstrip("\ufeff")
            if s and not s.startswith("#"):
                tasks.append(s)
    if not tasks:
        print("没有任务")
        return 1

    print(f"任务 {len(tasks)} 个 | 超时 {a.timeout}s | 重试 {a.retry} | 串行")
    rows, ok_n = [], 0
    t_all = time.time()
    for i, t in enumerate(tasks, 1):
        print(f"\n[{i}/{len(tasks)}] {t[:70]}")
        ok, txt = False, ""
        for attempt in range(a.retry + 1):
            ok, txt, dt = run_one(t, a.timeout)
            if ok:
                break
            if attempt < a.retry:
                print(f"   第{attempt+1}次失败({txt[:40]}) → 重试")
                time.sleep(2)
        ok_n += 1 if ok else 0
        print(f"   {'✅' if ok else '❌'} {dt:.0f}s  {txt[:110].replace(chr(10),' ')}")
        rows.append({"i": i, "prompt": t, "ok": ok, "out": txt[:4000],
                     "sec": round(dt, 1), "attempts": attempt + 1})
        Path(OUT).write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n=== 完成 {ok_n}/{len(tasks)} | {(time.time()-t_all)/60:.1f} 分钟 ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())