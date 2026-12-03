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
_LAST = {"channel": "", "fallback": False, "status": ""}

# 进程内 access_token 缓存（一次运行最多发两条，取一次够用）
_WX_TOKEN = {}

# 微信模板消息单字段上限 200 字符（超限 errcode 45002），留 10 字余量
WX_MAX_FIELD = 190
# 微信聊天窗口里一行的可见宽度实测约 40 个中文字（12-03 用 80 字对照实验：
# 「一二三四…」到第 41 字开始出现省略号），但同一行里拉丁数字更窄，所以按 32 字
# 设告警阈值留余量。早期设 22 偏保守，导致正常 27 字的巡检每天刷一条黄色告警，
# 告警疲劳比不告警更糟 —— 真的超长时反而没人看。
WX_MAX_LINE = 32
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
        return UNKNOWN      # 请求已发出、只是等响应超时
    if isinstance(e, requests.exceptions.ConnectTimeout):
        return FAIL         # 连接都没建立，消息必然没发出
    if isinstance(e, requests.exceptions.SSLError):
        # 独立审查 M4：SSL 握手/证书失败发生在请求体发出之前，判 UNKNOWN 会让
        # 兜底通道永远不启用（主通道证书一过期就整条链路死掉）。
        # 但 SSLEOFError 这类"响应读到一半断"也归在 SSLError 下，不能一刀切判 FAIL，
        # 所以只认握手阶段特征明显的措辞。
        s = str(e).lower()
        if ("certificate" in s or "handshake" in s
                or "wrong version number" in s or "ssl module is not available" in s):
            return FAIL
        return UNKNOWN
    if isinstance(e, requests.exceptions.ConnectionError):
        s = str(e).lower()
        # 白名单：只有「连接根本没建立」才确定没发出。
        # 用黑名单（只挑 remote end closed）会漏掉 SSLError/SSLEOFError、
        # ProtocolError('Response ended prematurely') 这类「响应读到一半断」的异常，
        # 把它们当 FAIL 会重复推送。
        if ("failed to establish a new connection" in s
                or "newconnectionerror" in s
                or "nameresolutionerror" in s
                or "name or service not known" in s
                or "nodename nor servname" in s
                or "getaddrinfo failed" in s
                or "connection refused" in s):
            return FAIL
        return UNKNOWN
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


def _push_wxtpl(title, body_lines):
    """微信测试号模板消息：errcode=0 才算成功。

    模板内容（测试号里手工建）：
        标题：{{title.DATA}}
        内容：{{content.DATA}}

    2026-12-03 实测结论：
    - 单字段在聊天窗口可见约 40 个中文字，超过部分被省略号盖住且点不开，
      所以正文压成一行、控制在 30 字内（多行传进来会用「｜」合并）；
    - 字段值里的 \\n 会被丢掉，多行必须靠模板里的多个变量，但测试号对自定义
      变量名的识别不稳定（曾出现接口成功、客户端渲染空白），故不采用多行方案；
    - 单字段硬上限 200 字符（errcode 45002），超了整条发不出。
    """
    appid = os.environ.get("WX_APPID", "").strip()
    secret = os.environ.get("WX_SECRET", "").strip()
    tpl = os.environ.get("WX_TEMPLATE_ID", "").strip()
    touser = os.environ.get("WX_OPENID", "").strip()
    if not all([appid, secret, tpl, touser]):
        print("[push] 未完整配置 WX_APPID/WX_SECRET/WX_TEMPLATE_ID/WX_OPENID")
        return SKIP

    desp = "｜".join(str(x) for x in body_lines if str(x).strip())
    if len(desp) > WX_MAX_LINE:
        print(f"::warning::正文 {len(desp)} 字超过微信可见宽度约 {WX_MAX_LINE} 字，末尾会被省略：{desp}")
    data = {"title": {"value": _clip(title)},
            "content": {"value": _clip(desp)}}

    for attempt in (1, 2):
        # 取 token 单独 try：这一阶段失败说明消息一定没发出去，属于可安全降级的 FAIL。
        try:
            tok = _wx_access_token(appid, secret)
        except Exception as e:
            print(f"[push] 取 access_token 失败（{type(e).__name__}），消息未发出 -> fail")
            return FAIL

        try:
            r = requests.post(
                "https://api.weixin.qq.com/cgi-bin/message/template/send",
                params={"access_token": tok},
                json={"touser": touser, "template_id": tpl, "data": data},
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
            resp = r.json()
        except Exception as e:
            print(f"[push] 微信返回不是合法 JSON（结果未知）: {e}")
            return UNKNOWN
        if not isinstance(resp, dict):
            print(f"[push] 微信返回结构异常（结果未知）: {type(resp)}")
            return UNKNOWN

        code = resp.get("errcode")
        if str(code) == "0":
            print("[push] 微信模板消息成功")
            return OK
        # 40001/42001/40014：token 失效，清缓存重取一次再试
        if str(code) in ("40001", "42001", "40014") and attempt == 1:
            print(f"[push] token 失效（errcode={code}），重取后重试")
            _WX_TOKEN.pop((appid, secret), None)
            continue
        print(f"[push] 微信模板消息失败：errcode={code} errmsg={resp.get('errmsg')}")
        return FAIL

    return FAIL


def _push_pushplus(title, body_lines):
    """PushPlus：业务 code=200 才算成功。template 必须显式指定 txt，
    默认模板是 html，正文里的 \\n 不会换行。"""
    desp = "\n".join(body_lines)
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


def _push_serverchan(title, body_lines):
    """Server酱：业务 code=0 才算成功。"""
    desp = "\n".join(body_lines)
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


def push_wechat(title, body):
    """按优先级尝试已配置的通道，任一成功即 True。

    body 可以是单行字符串，也可以是字符串列表：
      - 微信模板消息按「一行一个字段」渲染，传列表才能显示多行；
      - PushPlus / Server酱 会用 \\n 把各行拼起来。

    「第一个已配置的通道」视为主通道，之后的都算备用（标题加前缀 + warning）。
    """
    body_lines = [body] if isinstance(body, str) else [str(x) for x in body]
    _LAST["channel"], _LAST["fallback"], _LAST["status"] = "", False, ""
    is_primary = True      # 还没遇到任何「已配置且尝试过」的通道
    tried = []

    for name, fn in _CHAIN:
        status = fn(title if is_primary else f"[备用通道] {title}", body_lines)

        if status == SKIP:
            continue                     # 未配置，不参与，也不改变主/备身份
        tried.append(name)

        if status == OK:
            _LAST["channel"] = name
            _LAST["fallback"] = not is_primary
            _LAST["status"] = OK
            if not is_primary:
                print(f"::warning::主通道失败，本条已由 {name} 备用通道发出，请检查主通道配置")
            return True

        if status == UNKNOWN:
            # 可能已下发，绝不重发
            _LAST["channel"] = f"{name}-unknown"
            _LAST["status"] = UNKNOWN
            print(f"[push] {name} 结果未知，停止尝试其他通道（避免重复推送）")
            return False

        # FAIL：确定没发出去，换下一个通道
        print(f"[push] {name} 明确失败，尝试下一个通道")
        is_primary = False               # 从此刻起，后续通道都是备用

    _LAST["channel"] = ",".join(tried) if tried else "none"
    _LAST["status"] = FAIL
    print("[push] 所有已配置通道均失败" if tried else "[push] 没有任何可用通道（所有 token 都没配）")
    return False


def last_channel():
    """上一次推送实际走的通道，以及是否发生降级。"""
    return dict(_LAST)


def last_status():
    """上一次推送的终态：OK / FAIL / UNKNOWN（""=本次进程还没推过）。

    调用方必须区分 FAIL 与 UNKNOWN：
      - FAIL  确定没发出，可以放心重试；
      - UNKNOWN 可能已下发，重试就会重复。调用方要么不重试，要么重试时明确标注「重发」。
    """
    return _LAST.get("status", "")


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
