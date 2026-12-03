#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""绕过 GitHub 不可靠的 schedule，用 REST API 手动触发两个推送 workflow。

背景（2026-12-01 ~ 12-03 事故）：
- GitHub 免费 runner 的 schedule 会延迟 7~13 小时，甚至会整天不调度；
- 把 cron 从 2 次/天加密到 12 次/天后，两个 workflow 反而连续 50 小时零运行
  （同期每天只跑 1 次的 deploy、每月 2 次的 keepalive 正常）；
- 而 workflow_dispatch（手动触发）实测立刻执行、稳定。

所以改由外部定时器调用本脚本，脚本通过 REST API 触发 workflow_dispatch：
定时器不可靠可以换，但 dispatch 这条通路是可靠的。

token 获取顺序：
  1. 环境变量 GH_TOKEN / GITHUB_TOKEN
  2. git credential fill（本机已登录过 GitHub，凭据在 Windows 凭据管理器里）

用法：
  python trigger_alerts.py            # 触发两个
  python trigger_alerts.py alert_atr  # 只触发名字含 alert_atr 的
退出码：全部 204 -> 0，否则 1（便于外层定时器判失败）
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

REPO = "uiuikkll1/im-ic-spread-strategy"
WORKFLOWS = [
    ("alert_atr.yml", "ATR 突破"),
    ("alert_spread.yml", "IM/IC 跨期"),
]
REF = "main"


def get_token():
    for key in ("GH_TOKEN", "GITHUB_TOKEN", "GH_PAT"):
        tok = os.environ.get(key, "").strip()
        if tok:
            return tok, f"env:{key}"
    try:
        p = subprocess.run(
            ["git", "credential", "fill"],
            input="protocol=https\nhost=github.com\n\n",
            capture_output=True, text=True, timeout=30,
        )
        for line in (p.stdout or "").splitlines():
            if line.startswith("password="):
                return line.split("=", 1)[1].strip(), "git-credential"
    except Exception as e:  # noqa: BLE001
        print(f"[token] git credential 读取失败: {e}")
    return None, None


def dispatch(token, wf):
    url = f"https://api.github.com/repos/{REPO}/actions/workflows/{wf}/dispatches"
    body = json.dumps({"ref": REF}).encode()
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, ""
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")[:300]
    except Exception as e:  # noqa: BLE001
        return 0, str(e)


def main():
    only = sys.argv[1] if len(sys.argv) > 1 else ""
    token, src = get_token()
    if not token:
        print("[FATAL] 拿不到 GitHub token（GH_TOKEN 未设置，git credential 也没命中）")
        return 1
    print(f"[token] 来源 {src}，长度 {len(token)}")

    bad = 0
    for wf, label in WORKFLOWS:
        if only and only not in wf:
            continue
        code, err = dispatch(token, wf)
        ok = code == 204
        print(f"[dispatch] {label:12s} {wf:20s} -> HTTP {code} {'OK' if ok else 'FAIL ' + err}")
        if not ok:
            bad += 1
        time.sleep(1)
    print(f"[done] 失败 {bad} 个")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
