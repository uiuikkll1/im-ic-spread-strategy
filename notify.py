"""统一推送层：PushPlus 主通道 + Server酱 兜底。

2026-12-03 起的改动原因：
Server酱免费版每天只有 5 条，且额度是按账号算的，被其它来源占满后
推送会静默失败（HTTP 200 但业务 code 非 0），而 run 仍然显示绿色。
PushPlus 免费版每天 200 条，独立 token，故改为主通道。

两个通道的 token 都从环境变量读（GitHub Actions 里走 Secrets）：
  PUSHPLUS_TOKEN   PushPlus 的 token
  SERVERCHAN_KEY   Server酱的 SendKey（保留作备份）

降级策略（2026-12-03 独立审查后收窄）：
  - 明确失败（HTTP 非 200 / 业务 code 非成功 / 未配置）→ 切备用通道，
    并在标题前加「[备用通道]」，让用户一眼看出主通道有问题，避免静默退化。
  - 结果未知（超时 / 连接异常 / 返回非法 JSON）→ **不切**，直接返回 False。
    因为服务端可能已经下发，再走备用会让用户收到两条一样的消息、白烧备用额度。
    代价是该次推送算失败：不推进幂等键，下一个定时点会重试。
"""
import os

import requests

OK = "ok"            # 明确成功
FAIL = "fail"        # 明确失败（可安全降级）
UNKNOWN = "unknown"  # 结果未知（可能已下发，不可降级重发）
SKIP = "skip"        # 未配置该通道

# 本次运行实际用了哪个通道，供调用方打日志排查
_LAST = {"channel": "", "fallback": False}


def _push_pushplus(title, desp):
    """PushPlus：业务 code=200 才算成功。template 必须显式指定 txt，
    默认模板是 html，正文里的 \\n 不会换行。"""
    token = os.environ.get("PUSHPLUS_TOKEN", "")
    if not token:
        print("[push] 未配置 PUSHPLUS_TOKEN")
        return SKIP
    try:
        r = requests.post(
            "https://www.pushplus.plus/send",
            json={"token": token, "title": title, "content": desp,
                  "template": "txt"},
            timeout=15,
        )
    except Exception as e:
        # 超时/连接失败：请求可能已经到达服务端并下发，属于「结果未知」
        print(f"[push] PushPlus 请求异常（结果未知，不降级重发）: {e}")
        return UNKNOWN

    print("[push] PushPlus 返回:", r.status_code, r.text[:300])
    if r.status_code != 200:
        return FAIL
    try:
        data = r.json()
    except Exception as e:
        print(f"[push] PushPlus 返回不是合法 JSON（结果未知）: {e}")
        return UNKNOWN
    if not isinstance(data, dict):
        print(f"[push] PushPlus 返回结构异常（结果未知）: {type(data)}")
        return UNKNOWN
    # 审查 M7：部分网关会把 code 序列化成字符串 "200"，严格比 int 会误判失败从而重复推送
    if str(data.get("code")) == "200":
        print("[push] PushPlus 成功")
        return OK
    print(f"[push] PushPlus 失败：code={data.get('code')} msg={data.get('msg')}")
    return FAIL


def _push_serverchan(title, desp):
    """Server酱：业务 code=0 才算成功。作为最后一道，超时也按失败返回（下次重试）。"""
    key = os.environ.get("SERVERCHAN_KEY", "")
    if not key:
        print("[push] 未配置 SERVERCHAN_KEY")
        return SKIP
    try:
        r = requests.post(
            f"https://sctapi.ftqq.com/{key}.send",
            data={"title": title, "desp": desp},
            timeout=10,
        )
    except Exception as e:
        print(f"[push] Server酱请求异常: {e}")
        return UNKNOWN

    print("[push] Server酱返回:", r.status_code, r.text[:300])
    if r.status_code != 200:
        return FAIL
    try:
        data = r.json()
    except Exception as e:
        print(f"[push] Server酱返回不是合法 JSON: {e}")
        return UNKNOWN
    if not isinstance(data, dict):
        return UNKNOWN
    if str(data.get("code")) == "0":
        print("[push] Server酱成功")
        return OK
    print(f"[push] Server酱失败：code={data.get('code')} msg={data.get('message', '')}")
    return FAIL


def push_wechat(title, desp):
    """主通道 PushPlus，明确失败时切 Server酱。任一成功即 True。

    返回值同时记录在 _LAST，供调用方区分「正常」与「降级」。
    """
    _LAST["channel"], _LAST["fallback"] = "", False

    pp = _push_pushplus(title, desp)
    if pp == OK:
        _LAST["channel"] = "pushplus"
        return True
    if pp == UNKNOWN:
        # 主通道可能已下发，绝不重发（否则用户收两条）
        _LAST["channel"] = "pushplus-unknown"
        return False

    # 走到这里只可能是 FAIL 或 SKIP，降级是安全的
    print("[push] 主通道未成功，切备用通道")
    # 只有「主通道原本可用但失败了」才在标题加标记；主通道没配置属于正常配置形态，不加噪音
    sc_title = f"[备用通道] {title}" if pp == FAIL else title
    sc = _push_serverchan(sc_title, desp)
    _LAST["channel"] = "serverchan"
    _LAST["fallback"] = (pp == FAIL and sc == OK)
    if pp == FAIL and sc == OK:
        # 备用通道兜住了，但主通道确实坏了 —— 让状态在 Actions 摘要里显形
        print("::warning::PushPlus 主通道失败，本条已用 Server酱 备用通道发出，请检查 PushPlus token/实名/额度")
    return sc == OK


def last_channel():
    """上一次推送实际走的通道，以及是否发生了降级。"""
    return dict(_LAST)


def channels():
    """当前已配置的通道，便于运行开始时打印一行环境快照。"""
    c = []
    if os.environ.get("PUSHPLUS_TOKEN"):
        c.append("pushplus")
    if os.environ.get("SERVERCHAN_KEY"):
        c.append("serverchan")
    return c
