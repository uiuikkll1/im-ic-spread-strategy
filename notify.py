"""统一推送层：微信公众平台测试号（模板消息）主通道，Server酱 / PushPlus 兜底。

背景（2026-12-03）：
原系统只用 Server酱，免费版每天 5 条、额度按账号算，被同账号其它来源占满后
推送失败（HTTP 200 但业务 code 非 0），CI 仍显示绿色，导致 12-01 卖出信号漏推
且无人察觉。中间试过 PushPlus（实名要 3.9 元）与 WxPusher（公众号通道已关闭，
只能装它的 App 收），都不满足「免费 + 直接进微信 + 不装 App」。

最终选微信公众平台接口测试号：
  - 腾讯自家沙箱，免费、无需实名、无需企业资质
  - 模板消息直接进微信会话列表，不用装任何 App
  - 每日额度 10 万次，远超我们每天 1~2 条

凭证全部从环境变量读（GitHub Actions 走 Secrets，不落仓库）：
  WX_APPID / WX_SECRET / WX_TEMPLATE_ID / WX_OPENID   主通道
  PUSHPLUS_TOKEN                                       可选备用（未配则跳过）
  SERVERCHAN_KEY                                       可选备用

通道选择规则：
  - 按优先级，第一个「已配置」的通道作主通道，其余依次兜底
  - 失败分三类，见下方 OK / FAIL / UNKNOWN 的注释；只有「确定没发出去」才降级
  - 备用通道发出的消息标题会加「[备用通道]」，避免主通道坏掉后静默退化
"""
import os

import requests

OK = "ok"            # 明确成功
FAIL = "fail"        # 确定没发出去（可安全降级）
UNKNOWN = "unknown"  # 可能已下发（绝不降级重发，否则用户收两条）
SKIP = "skip"        # 未配置该通道

# 本次运行实际走了哪个通道，供调用方打日志排查
_LAST = {"channel": "", "fallback": False}

# 进程内 access_token 缓存（一次运行最多发两条，取一次够用）
_WX_TOKEN = {}

# 微信模板消息单字段上限 200 字符（超限 errcode 45002），留 10 字余量
WX_MAX_FIELD = 190


def _clip(text, limit=WX_MAX_FIELD):
    """超长裁剪兜底。真正该做的是在生成侧把文案压短，这里只是最后一道保险，
    避免「某天文案偏长就天天 45002、天天降级到备用通道」这种慢性故障。"""
    if len(text) <= limit:
        return text
    print(f"::warning::文案 {len(text)} 字超过微信模板消息 {limit} 字上限，已截断，请检查文案生成侧")
    return text[:limit - 1] + "…"


def _classify_exc(e):
    """把网络异常分成「确定没发出」和「可能已发出」两类。

    独立审查指出两个反向错误，都必须避开：
    - DNS 解析失败、连接被拒说明请求根本没到服务端，若判 UNKNOWN 就永远不走兜底，
      等于把「主通道挂了」这种最常见的故障变成单点 → 判 FAIL；
    - RemoteDisconnected（连接已建立、响应读到一半断开）可能已受理，
      若判 FAIL 会重复推送 → 判 UNKNOWN。
    """
    if isinstance(e, requests.exceptions.ReadTimeout):
        return UNKNOWN
    if isinstance(e, requests.exceptions.ConnectTimeout):
        return FAIL
    if isinstance(e, requests.exceptions.ConnectionError):
        s = str(e).lower()
        if ("remote end closed" in s or "connection aborted" in s
                or "remotedisconnected" in s):
            return UNKNOWN
        return FAIL   # DNS 失败 / 连接被拒：请求没发出去
    return UNKNOWN   # 其余异常保守处理：宁可下个定时点重试，也不重复推送


def _classify_status(code):
    """HTTP 状态码分类。5xx / 408 / 429 时上游可能已受理，不能当明确失败重发。"""
    if code == 200:
        return None
    if code >= 500 or code in (408, 429):
        return UNKNOWN
    return FAIL


def _wx_access_token(appid, secret):
    """取 access_token。用 stable_token 接口，避免普通接口重复刷新导致旧 token 失效。"""
    key = (appid, secret)
    if key in _WX_TOKEN:
        return _WX_TOKEN[key]
    r = requests.post(
        "https://api.weixin.qq.com/cgi-bin/stable_token",
        json={"grant_type": "client_credential", "appid": appid,
              "secret": secret, "force_refresh": False},
        timeout=15,
    )
    data = r.json()
    tok = data.get("access_token")
    if not tok:
        raise RuntimeError(f"取 access_token 失败：errcode={data.get('errcode')} errmsg={data.get('errmsg')}")
    _WX_TOKEN[key] = tok
    return tok


def _push_wxtpl(title, desp):
    """微信测试号模板消息：errcode=0 才算成功。

    模板内容需为：
        标题：{{title.DATA}}
        内容：{{content.DATA}}

    两个约束（2026-12-03 实测）：
    1) data 值里的 \\n 会被丢掉，只显示第一行 —— 所以正文必须是单行，用「｜」分隔；
    2) 单字段上限 200 字符，超过返回 errcode 45002 —— 超了不仅发不出，
       还会因为判 FAIL 而天天降级到备用通道，故此处做截断兜底并打 warning。
    """
    appid = os.environ.get("WX_APPID", "").strip()
    secret = os.environ.get("WX_SECRET", "").strip()
    tpl = os.environ.get("WX_TEMPLATE_ID", "").strip()
    touser = os.environ.get("WX_OPENID", "").strip()
    if not all([appid, secret, tpl, touser]):
        print("[push] 未完整配置 WX_APPID/WX_SECRET/WX_TEMPLATE_ID/WX_OPENID")
        return SKIP

    title = _clip(title)
    desp = _clip(desp)

    for attempt in (1, 2):
        # 取 token 单独 try：这一阶段失败说明消息一定没发出去，属于可安全降级的 FAIL。
        # （独立审查 C1：原先与发送混在同一个 try 里，被归为「结果未知」，
        #  导致 token 一坏就永远不走兜底，模板消息一次都不会尝试。）
        try:
            tok = _wx_access_token(appid, secret)
        except Exception as e:
            print(f"[push] 取 access_token 失败（{type(e).__name__}），消息未发出 -> fail")
            return FAIL

        try:
            r = requests.post(
                "https://api.weixin.qq.com/cgi-bin/message/template/send",
                params={"access_token": tok},
                json={"touser": touser, "template_id": tpl,
                      "data": {"title": {"value": title},
                               "content": {"value": desp}}},
                timeout=15,
            )
        except Exception as e:
            # 不打印 URL（可能带凭证），只打类型
            kind = _classify_exc(e)
            print(f"[push] 微信模板消息请求异常（{type(e).__name__}）-> {kind}")
            return kind

        print("[push] 微信模板消息返回:", r.status_code, r.text[:300])
        st = _classify_status(r.status_code)
        if st:
            return st

        try:
            data = r.json()
        except Exception as e:
            print(f"[push] 微信返回不是合法 JSON（结果未知）: {e}")
            return UNKNOWN
        if not isinstance(data, dict):
            print(f"[push] 微信返回结构异常（结果未知）: {type(data)}")
            return UNKNOWN

        code = data.get("errcode")
        if str(code) == "0":
            print("[push] 微信模板消息成功")
            return OK
        # 40001/42001：token 失效，清缓存重取一次再试
        if str(code) in ("40001", "42001", "40014") and attempt == 1:
            print(f"[push] token 失效（errcode={code}），重取后重试")
            _WX_TOKEN.pop((appid, secret), None)
            continue
        print(f"[push] 微信模板消息失败：errcode={code} errmsg={data.get('errmsg')}")
        return FAIL

    return FAIL


def _push_pushplus(title, desp):
    """PushPlus：业务 code=200 才算成功。template 必须显式指定 txt，
    默认模板是 html，正文里的 \\n 不会换行。"""
    token = os.environ.get("PUSHPLUS_TOKEN", "").strip()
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
        kind = _classify_exc(e)
        print(f"[push] PushPlus 请求异常（{type(e).__name__}）-> {kind}")
        return kind

    print("[push] PushPlus 返回:", r.status_code, r.text[:300])
    st = _classify_status(r.status_code)
    if st:
        return st
    try:
        data = r.json()
    except Exception as e:
        print(f"[push] PushPlus 返回不是合法 JSON（结果未知）: {e}")
        return UNKNOWN
    if str(data.get("code")) == "200":
        print("[push] PushPlus 成功")
        return OK
    print(f"[push] PushPlus 失败：code={data.get('code')} msg={data.get('msg')}")
    return FAIL


def _push_serverchan(title, desp):
    """Server酱：业务 code=0 才算成功。"""
    key = os.environ.get("SERVERCHAN_KEY", "").strip()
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
        # 审查 M5：异常信息里带完整 URL（含 SendKey），只打类型，避免凭证进日志
        kind = _classify_exc(e)
        print(f"[push] Server酱请求异常（{type(e).__name__}）-> {kind}")
        return kind

    print("[push] Server酱返回:", r.status_code, r.text[:300])
    st = _classify_status(r.status_code)
    if st:
        return st
    try:
        data = r.json()
    except Exception as e:
        print(f"[push] Server酱返回不是合法 JSON: {e}")
        return UNKNOWN
    if str(data.get("code")) == "0":
        print("[push] Server酱成功")
        return OK
    print(f"[push] Server酱失败：code={data.get('code')} msg={data.get('message', '')}")
    return FAIL


# 优先级顺序：排在前面的优先作为主通道
_CHAIN = [
    ("wxtpl", _push_wxtpl),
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
            # 可能已下发，绝不重发
            _LAST["channel"] = f"{name}-unknown"
            print(f"[push] {name} 结果未知，停止尝试其他通道（避免重复推送）")
            return False

        # FAIL：确定没发出去，换下一个通道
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
    if all(os.environ.get(k, "").strip() for k in
           ("WX_APPID", "WX_SECRET", "WX_TEMPLATE_ID", "WX_OPENID")):
        c.append("wxtpl")
    if os.environ.get("PUSHPLUS_TOKEN", "").strip():
        c.append("pushplus")
    if os.environ.get("SERVERCHAN_KEY", "").strip():
        c.append("serverchan")
    return c
