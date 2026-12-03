"""统一推送层：WxPusher 主通道，PushPlus / Server酱 依次兜底。

背景（2026-12-03）：原系统只用 Server酱，免费版每天 5 条、额度按账号算，
被同账号其它来源占满后推送失败（HTTP 200 但业务 code 非 0），而 CI 仍显示绿色，
导致 12-01 的卖出信号漏推且无人察觉。

最终选型：WxPusher「极简推送（SPT）」
  - 免费、无需实名、无需注册账号（PushPlus 实名要收 3.9 元）
  - 微信扫码即得 SPT，消息直接进微信
  - 每天额度远大于我们的 1~2 条

三个通道的凭证都从环境变量读（GitHub Actions 里走 Secrets，不落仓库）：
  WXPUSHER_SPT     WxPusher 极简推送 token，形如 SPT_xxx（主通道）
  PUSHPLUS_TOKEN   PushPlus token（可选备用，需实名）
  SERVERCHAN_KEY   Server酱 SendKey（可选备用）

通道选择规则：
  - 按上面的顺序，第一个「已配置」的通道作为主通道，其余依次兜底
  - 明确失败（HTTP 非 200 / 业务 code 非成功）→ 尝试下一个通道，
    备用通道发出的消息标题会加「[备用通道]」，避免主通道坏掉后静默退化
  - 结果未知（超时 / 连接异常 / 返回非法 JSON）→ **立刻停止**，直接返回 False。
    因为服务端可能已经下发，再走备用会让用户收到两条一样的消息。
    代价是该次算失败：不推进幂等键，下一个定时点会重试。
  - 未配置的通道直接跳过，不算失败，也不加「[备用通道]」前缀
"""
import os

import requests

OK = "ok"            # 明确成功
FAIL = "fail"        # 明确失败（可安全降级）
UNKNOWN = "unknown"  # 结果未知（可能已下发，不可降级重发）
SKIP = "skip"        # 未配置该通道

# 本次运行实际走了哪个通道，供调用方打日志排查
_LAST = {"channel": "", "fallback": False}


def _push_wxpusher(title, desp):
    """WxPusher 极简推送：业务 code=1000 才算成功。

    contentType=1 是纯文本，正文里的 \\n 会保留换行。
    """
    spt = os.environ.get("WXPUSHER_SPT", "")
    if not spt:
        print("[push] 未配置 WXPUSHER_SPT")
        return SKIP
    try:
        r = requests.post(
            "https://wxpusher.zjiecode.com/api/send/message/simple-push",
            json={"spt": spt, "summary": title, "content": desp,
                  "contentType": 1},
            timeout=15,
        )
    except Exception as e:
        # 超时/连接失败：请求可能已到达服务端并下发，属于「结果未知」
        print(f"[push] WxPusher 请求异常（结果未知，不降级重发）: {e}")
        return UNKNOWN

    print("[push] WxPusher 返回:", r.status_code, r.text[:300])
    if r.status_code != 200:
        return FAIL
    try:
        data = r.json()
    except Exception as e:
        print(f"[push] WxPusher 返回不是合法 JSON（结果未知）: {e}")
        return UNKNOWN
    if not isinstance(data, dict):
        print(f"[push] WxPusher 返回结构异常（结果未知）: {type(data)}")
        return UNKNOWN
    # 部分网关会把 code 序列化成字符串，统一按字符串比
    if str(data.get("code")) == "1000":
        print("[push] WxPusher 成功")
        return OK
    print(f"[push] WxPusher 失败：code={data.get('code')} msg={data.get('msg')}")
    return FAIL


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
    if str(data.get("code")) == "200":
        print("[push] PushPlus 成功")
        return OK
    print(f"[push] PushPlus 失败：code={data.get('code')} msg={data.get('msg')}")
    return FAIL


def _push_serverchan(title, desp):
    """Server酱：业务 code=0 才算成功。"""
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


# 优先级顺序：排在前面的优先作为主通道
_CHAIN = [
    ("wxpusher", _push_wxpusher),
    ("pushplus", _push_pushplus),
    ("serverchan", _push_serverchan),
]


def push_wechat(title, desp):
    """按优先级尝试已配置的通道，任一成功即 True。

    「第一个已配置的通道」视为主通道，之后的都算备用（标题加前缀 + warning）。
    """
    _LAST["channel"], _LAST["fallback"] = "", False
    is_primary = True      # 还没遇到任何「已配置且尝试过」的通道
    tried = []

    for name, fn in _CHAIN:
        # 主通道不加前缀；一旦有过失败尝试，后续通道都算备用
        status = fn(title if is_primary else f"[备用通道] {title}", desp)

        if status == SKIP:
            continue                     # 未配置，不参与，也不改变主/备身份
        tried.append(name)

        if status == OK:
            _LAST["channel"] = name
            _LAST["fallback"] = not is_primary
            if not is_primary:
                print(f"::warning::主通道失败，本条已由 {name} 备用通道发出，请检查主通道配置")
            return True

        if status == UNKNOWN:
            # 可能已下发，绝不重发，否则用户收两条
            _LAST["channel"] = f"{name}-unknown"
            print(f"[push] {name} 结果未知，停止尝试其他通道（避免重复推送）")
            return False

        # status == FAIL：明确失败，记录后换下一个
        print(f"[push] {name} 明确失败，尝试下一个通道")
        is_primary = False               # 从此刻起，后续通道都是备用

    _LAST["channel"] = ",".join(tried) if tried else "none"
    print("[push] 所有已配置通道均失败" if tried else "[push] 没有任何可用通道（所有 token 都没配）")
    return False


def last_channel():
    """上一次推送实际走的通道，以及是否发生降级。"""
    return dict(_LAST)


def channels():
    """当前已配置的通道，按优先级排列；运行开始打印一行环境快照。"""
    c = []
    if os.environ.get("WXPUSHER_SPT"):
        c.append("wxpusher")
    if os.environ.get("PUSHPLUS_TOKEN"):
        c.append("pushplus")
    if os.environ.get("SERVERCHAN_KEY"):
        c.append("serverchan")
    return c
