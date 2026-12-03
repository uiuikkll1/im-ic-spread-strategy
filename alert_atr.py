# -*- coding: utf-8 -*-
"""
ATR 突破策略 —— 收盘后信号推送（Server酱 → 微信）
参数（用户报告 top1）：MA2 / ATR20 / 倍数0.6 / 实体0，无止盈止损
ATR 用 Wilder 平滑（与回测 top1 口径一致）。

逻辑：T 日收盘判断 → T+1 日开盘执行。
【推送时机：只在状态切换时推一次】
  - 空仓 & 突破上轨   → 推「买入」（次日开盘）
  - 持仓 & 跌破 MA    → 推「卖出」（次日开盘离场）
  - 持仓中未触发卖出  → 不推（不打扰）
  - 空仓未突破        → 不推

【防漏推措施】
  1) 幂等守卫：用「数据日(最后交易日的K线日期)」标记已处理，双 cron/周末/重试看到同一根K线只推一次
  2) 数据拉取失败自动重试 3 次，并回退备用数据源
  3) 推送失败 → 保留旧状态、不标记已处理 → 下次重试
  4) 顶层异常兜底 → 推告警、不标记已处理（下次重试）
  5) workflow 双 cron（19:00 + 20:00 北京时间）+ concurrency 防并发双推
"""
import os
import json
import sys
import time
import datetime as dt
import pandas as pd
import numpy as np

# akshare 接口兼容层：1.20.44 起 stock_zh_index_daily 改名 index_zh_daily_sina，
# index_zh_a_hist 改名 index_zh_hist_em，旧名直接 AttributeError。
# 兼容层按「新名 -> 旧名 -> HTTP 直连」探测，不再依赖 akshare 具体版本。
from ak_compat import index_daily_sina, index_daily_em, client_version
from notify import push_wechat, channels as push_channels, last_status, UNKNOWN

# ---------- 策略参数 ----------
SYMBOL = "sh000852"          # 中证1000 指数（新浪系，带 sh 前缀）
EM_SYMBOL = "000852"         # 中证1000 指数（东财系，纯 6 位数字）
MA_N = 2
ATR_N = 20
MULT = 0.6
BODY_THR = 0.0               # 实体阈值（占开盘价比例），0 = 不限制
STATE_FILE = "atr_state.json"

# 本次运行是否有推送失败。命中时整次 run 以非零退出（job 变红），
# 否则「心跳发不出去」这件事在 Actions 上看仍然是一片绿色，等于没有监控。
_PUSH_FAILED = {"v": False}
STALE_TD = 5     # 最新行情距今日超过 5 个交易日即视为数据滞后，发告警
# M7：A股 15:00 收盘，留 10 分钟给数据源落定。此前的当日K线一律视为盘中快照。
CLOSE_SETTLE = dt.time(15, 10)


def is_intraday_snapshot(last_date, now=None):
    """最新K线是「今天」但还没到收盘落定时间 → 这是盘中未完成 bar，不能用来出信号。

    主源新浪日线盘中通常只给到上一交易日（安全）；但备用源东财会返回当日未收盘快照
    （2026-12-02 14:40 实测：东财已给 6283.64，新浪仍停在 12-01），必须拦住。
    """
    now = now or dt.datetime.now()
    return last_date == now.date() and now.time() < CLOSE_SETTLE


# ATR 侧数据滞后判断也用统一真实交易日历（与 IM/IC 推送一致）
# is_exec_day_past：判断「次日开盘」执行时点是否已过（推送延迟时改文案），两脚本共用一份
from trade_calendar import (trading_days_between, calendar_ok, calendar_source,
                            is_exec_day_past)


class StateCorrupt(Exception):
    """状态文件损坏/校验失败：宁可暂停推送，也不在持仓状态未知时误推买卖。"""


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            raw = f.read()
        st = json.loads(raw)
        h = st.get("holding", 0)
        if h not in (0, 1):
            raise ValueError(f"holding 非法: {h}")
        pk = st.get("processed_key", "")
        if not isinstance(pk, str):
            raise ValueError("processed_key 类型错误")
        return st
    except Exception as e:
        print(f"ATR 状态文件读取/校验失败: {e}")
        _alert_once(STATE_FILE + ".corrupt", "⚠️ ATR 状态文件异常",
                    f"atr_state.json 读取/校验失败（{e}），今日暂停推送，请检查文件",
                    dt.date.today().isoformat())
        raise StateCorrupt()


def save_state(st):
    # H4：原子写（先写临时文件再 os.replace），避免半截文件导致下次加载损坏
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def _alert_once(marker, title, desp, today):
    """每日最多推送一次某类告警：用 marker 标记文件记录上次推送日期。"""
    try:
        if os.path.exists(marker) and open(marker, "r", encoding="utf-8").read().strip() == today:
            return
        # 微信模板消息一行一个字段，多行文案要按行拆开传，否则换行会被丢掉
        lines = desp if isinstance(desp, list) else str(desp).splitlines()
        if push_wechat(title, lines):
            with open(marker, "w", encoding="utf-8") as f:
                f.write(today)
    except Exception:
        pass


def fetch_index():
    """新浪 + 东财双源候选，取「末行日期更新」的那个（同日优先新浪）。

    2026-12-02 实测：15:13（收盘后 13 分钟）新浪日线末行仍停在 12-01，东财/腾讯已是 12-02。
    如果只认新浪，盘后跑拿到的永远是昨天的 K 线 —— 要么信号滞后一天，要么因幂等键
    「昨天已处理」而直接跳过（这正是 12-01 卖出信号漏推的另一半原因）。
    所以按数据新鲜度选源，而不是固定主备顺序。
    """
    best = None      # (末行日期, 同日优先级, df, 来源描述)
    errs = []
    for fn, sym, prio, tag in ((index_daily_sina, SYMBOL, 1, '新浪'),
                               (index_daily_em, EM_SYMBOL, 0, '东财')):
        for attempt in range(2):
            try:
                df, src = fn(sym)
                if df is not None and len(df) > ATR_N + 5:
                    dmax = pd.to_datetime(df['date']).max()
                    if best is None or (dmax, prio) > (best[0], best[1]):
                        best = (dmax, prio, df, f'{tag}/{src}')
                    break
                errs.append(f'{tag} 行数不足({0 if df is None else len(df)})')
                break
            except Exception as e:
                errs.append(f'{tag}: {e}')
                print(f"[fetch] {tag} attempt {attempt + 1}/2 失败: {e}")
                time.sleep(2)

    if best is None:
        raise RuntimeError(f"指数数据拉取失败（akshare {client_version()}）: " + '; '.join(errs))
    print(f"[fetch] 采用 {best[3]}，{len(best[2])} 行，末行 {best[0]:%Y-%m-%d}")
    return best[2]


def wilder_atr(high, low, close, n):
    prev = close.shift(1)
    tr = pd.concat([(high - low), (high - prev).abs(), (low - prev).abs()], axis=1).max(axis=1)
    tr = tr.to_numpy(dtype=float)
    atr = np.full(len(tr), np.nan)
    if len(tr) > n:
        atr[n - 1] = tr[:n].mean()
        for i in range(n, len(tr)):
            atr[i] = (atr[i - 1] * (n - 1) + tr[i]) / n
    return pd.Series(atr, index=close.index)


def compute_signal():
    df = fetch_index()
    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values("date").reset_index(drop=True)

    close = df["Close"]
    ma = close.rolling(MA_N).mean()
    atr = wilder_atr(df["High"], df["Low"], close, ATR_N)
    upper = ma + MULT * atr
    body = (close - df["Open"]).abs() / df["Open"]

    i = -1
    d = df["date"].iloc[i]
    c = float(close.iloc[i])
    o = float(df["Open"].iloc[i])
    up = float(upper.iloc[i])
    m = float(ma.iloc[i])
    b = float(body.iloc[i])

    # M5：数据新鲜度与有效性校验，避免 NaN/半截 bar 导致误判
    if not (c > 0 and not pd.isna(up) and not pd.isna(m) and not pd.isna(b)):
        raise RuntimeError(f"最新行情无效：date={d}, close={c}, up={up}, ma={m}, body={b}")

    buy_trig = (c > up) and (b >= BODY_THR)
    sell_trig = (c < m)

    # 全序列信号（给 replay 用）。逐 bar 的触发条件与上面「最后一根」完全同一套表达式，
    # 避免两处口径分叉：曾经出现过「最新 bar 用一套判定、历史重放用另一套」的错位。
    sig = pd.DataFrame({
        "date": df["date"],
        "Close": close.astype(float),
        "ma": ma.astype(float),
        "up": upper.astype(float),
        "buy": (close > upper) & (body >= BODY_THR),
        "sell": close < ma,
    })
    return d, c, o, up, m, b, buy_trig, sell_trig, sig


def replay(sig):
    """从第一根 K 线开始按策略规则顺序推演，返回 (信号列表, 最终持仓)。

    为什么不再相信状态文件里累加出来的 holding：
    2026-12-01 那天因为 GitHub 定时任务没跑，卖出信号从未被评估，holding 就永久卡在
    1（持仓），到 12-03 还在推「持仓中无需操作」——实际策略早已空仓。只要有一天的
    运行被跳过，累加式状态就再也回不来。改成每次从全历史确定性重放后，holding 变成
    数据的函数，跟过去有没有跑成功无关，这类漂移在结构上不可能发生。

    信号列表元素：(数据日, 'buy'/'sell', 收盘价, 参照线(上轨或均线))。
    """
    hold = 0
    out = []
    for i in range(len(sig)):
        up_i = sig["up"].iat[i]
        ma_i = sig["ma"].iat[i]
        if pd.isna(up_i) or pd.isna(ma_i):
            continue                      # 均线/ATR 未成形的预热期
        if hold == 0 and bool(sig["buy"].iat[i]):
            hold = 1
            out.append((sig["date"].iat[i], "buy", float(sig["Close"].iat[i]), float(up_i)))
        elif hold == 1 and bool(sig["sell"].iat[i]):
            hold = 0
            out.append((sig["date"].iat[i], "sell", float(sig["Close"].iat[i]), float(ma_i)))
    return out, hold


# 推送层已抽到 notify.py（PushPlus 主 + Server酱 兜底），此处不再自带实现。
# 2026-12-03：Server酱免费版 5 条/天额度被占满后会静默失败，故改双通道。


def run_core():
    print(f"[push] 可用通道: {', '.join(push_channels()) or '无（配好 token 前所有推送都会失败）'}")
    try:
        st = load_state()
    except StateCorrupt:
        raise       # 交给 main 统一让 job 变红：状态坏了等于持仓状态未知，不能静默

    # 1) 取信号（失败=数据缺失）
    try:
        d, c, o, up, m, b, buy_trig, sell_trig, sig = compute_signal()
    except Exception as e:
        err = f"ATR 数据源缺失/异常：{e}"
        print(err)
        today = dt.date.today().isoformat()
        if st.get("data_alerted_date") != today:
            # 告警文案同样受「一行约 20 字」限制，只留最短的可行动信息
            if push_wechat("ATR 数据缺失", f"拉取失败：{str(e)[:28]}"):
                st["data_alerted_date"] = today
                save_state(st)
            else:
                _PUSH_FAILED["v"] = True
        return

    d_str = f"{d:%Y-%m-%d}"

    # M7：盘中快照守卫（2026-12-02 加）
    # 主源新浪日线盘中只给到上一交易日（安全），但备用源东财会返回「当日未收盘的盘中快照」，
    # 用它算信号等于拿半截K线判买卖。此时直接跳过、不标记 processed_key，等收盘后那次 cron 再评估。
    if is_intraday_snapshot(d.date()):
        now = dt.datetime.now()
        print(f"最新K线 {d_str} 为当日盘中快照（现在 {now:%H:%M}，收盘落定 {CLOSE_SETTLE:%H:%M} 之前），"
              f"跳过本次评估，不标记已处理，等收盘后再跑")
        return

    # M2：真实日历降级告警 —— 只有「akshare / XSHG / 内置表」三级全废才算降级
    if not calendar_ok():
        today = dt.date.today().isoformat()
        if st.get("cal_alerted_date") != today:
            if push_wechat("交易日历降级", "三级来源全失效，滞后计数回退为工作日近似"):
                st["cal_alerted_date"] = today
                save_state(st)
            else:
                _PUSH_FAILED["v"] = True

    # 2) H3 数据滞后告警（必须在幂等守卫之前！即便今天已处理过该数据日，
    #    只要行情冻结(d 不前进)也应每日告警，否则数据源一挂就静默死掉、
    #    且因下面守卫早 return 永远走不到这里）
    tdiff = trading_days_between(d_str, dt.date.today().isoformat())
    if tdiff > STALE_TD:
        today = dt.date.today().isoformat()
        if st.get("stale_alerted_date") != today:
            if push_wechat("ATR 数据滞后", f"最新 {d_str} 距今日 {tdiff} 日，信号可能失真"):
                st["stale_alerted_date"] = today
                save_state(st)
            else:
                _PUSH_FAILED["v"] = True

    # 3) 状态自愈：holding 一律由全历史重放推导，不再采信状态文件里的累加值。
    #    即使本次因为幂等守卫要跳过推送，也先把持仓纠正过来——12-03 那次就是
    #    「今天已处理过」直接 return，导致错误的 holding=1 一直挂在文件里。
    #    注意：这一步必须在幂等守卫之前，否则自愈永远轮不到执行。
    signals, holding = replay(sig)
    if int(st.get("holding", 0)) != holding:
        print(f"[state] 持仓状态自愈：文件 {st.get('holding')} -> 重放推导 {holding}")
        st["holding"] = holding
        save_state(st)

    # 5) 防漏推：该数据日已处理过（重复跑/双 cron/重试/周末）则跳过。
    #    用数据日而非运行日：双 cron 19:00/20:00 与周末看到的是同一根K线，第二次应跳过。
    #    必须用 <= 而不是 ==：数据源偶发回退（东财瞬时失败、只剩新浪但新浪滞后一天）时
    #    d_str 会小于已处理的数据日。用 == 会漏过守卫 → pending 为空 → 走巡检分支把
    #    processed_key 写回更早的日子 → 数据恢复后那一天被当成新信号**重复推送**一次。
    prev_key = str(st.get("processed_key") or "")
    if prev_key and d_str <= prev_key:
        print(f"{d_str} 不晚于已处理数据日 {prev_key}，跳过（防重复推送）")
        return

    # 6) 信号推送。待推 = 重放出的、晚于上次已处理数据日的信号。
    #    正常情况下最多 1 条；若中间几天定时任务被跳过，会一次拿到多条。
    pending = [s for s in signals if f"{s[0]:%Y-%m-%d}" > prev_key]

    msg = None          # 正文。微信模板消息一行可见约 40 字、换行直接被吞，
    title = None        # 所以文案必须短：动作和日期放标题，数字放正文

    if not prev_key:
        # 首次运行 / 状态文件被重建：只建立基线，不追认历史信号。
        # 否则可能把几年前的最后一笔信号当"按现价执行"推给用户，那是纯粹的误导。
        st["processed_key"] = d_str
        save_state(st)
        print(f"无历史处理记录，仅建立基线 processed_key={d_str}，不追认历史信号")
    elif pending:
        sd, sd_kind, sd_close, sd_ref = pending[-1]
        sd_str = f"{sd:%Y-%m-%d}"
        # 时点用「信号日」判断，不是最新 bar：补推三天前的信号时"次日开盘"早已过去
        act = "时点已过" if is_exec_day_past(sd.date()) else "次日开盘"
        word = "买入" if sd_kind == "buy" else "卖出"
        pos = "持仓" if holding else "空仓"
        if sd_str == d_str:
            # 当日信号：是"该做什么"的指令
            title = f"ATR {word}信号 {sd_str} {act}"
            if sd_kind == "buy":
                msg = f"收盘 {sd_close:.2f} 破上轨 {sd_ref:.2f}"
            else:
                msg = f"收盘 {sd_close:.2f} 破 MA{MA_N} {sd_ref:.2f}"
        elif len(pending) > 1:
            # 漏了多天：净仓位是重放出来的最终态。措辞必须落在"现应如何"上，
            # 不能只说"末次买入"——原本持仓的用户看到"买入"会误以为要加仓。
            title = f"ATR 漏推{len(pending)}条 现应{pos}"
            msg = f"末次{word} {sd_str} 收{sd_close:.2f}"
        else:
            # 漏了一天：同样给"现应如何"，不给过期指令
            title = f"ATR 漏推{word} {sd_str}"
            msg = f"现应{pos} 收{sd_close:.2f}"

    if msg:
        # 上一次是「结果未知」（请求已发出但没拿到确定回复）时，本轮重发必须自报家门：
        # 不重发可能漏掉信号，重发又可能让用户收到两条一样的买卖指令 ——
        # 折中是照发，但标题加「重发·」，用户一眼能认出这条是重复的，不会误当新信号加仓。
        if st.get("retry_unknown"):
            title = f"重发·{title}"
        ok = push_wechat(title, msg)
        if ok:
            # 只有推送成功才标记该数据日已处理；holding 已在上面按重放结果落盘
            st.pop("retry_unknown", None)
            st["processed_key"] = d_str
            save_state(st)
        else:
            # 推送失败：不标记已处理，下次运行会重算出同一批 pending 继续重试。
            # 2026-12-03 独立审查 C1：只 print 时 job 依然全绿、没有 ::error::，
            # 与心跳分支口径不一致（心跳修了、信号漏了）。买卖信号发不出去比心跳丢更严重。
            _PUSH_FAILED["v"] = True
            if last_status() == UNKNOWN:
                st["retry_unknown"] = True
                save_state(st)
                print(f"{d_str} 推送结果未知（可能已送达），下轮重发并在标题标注「重发·」")
            else:
                print(f"{d_str} 推送失败，不标记已处理，下次继续尝试")
    else:
        # 无信号日：不翻转状态（holding 已由重放确定）。
        # 2026-12-03 加：每日巡检心跳。
        # 之前「无信号就静默」有个致命副作用——用户无法区分「今天真没信号」和「系统挂了没跑」，
        # 12-01 漏推就是这么被发现的（还是靠人去翻 Actions 记录）。每个数据日推一条极简巡检，
        # 收不到就说明链路断了，可以立刻察觉。去重直接复用 processed_key（同一天只发一次）。
        beat_ok = push_wechat(
            f"ATR 巡检 {d_str} 无信号",
            f"{c:.2f}｜MA{MA_N} {m:.2f}｜{'持仓中' if holding else '空仓'}无需操作"
        )
        if beat_ok:
            st["processed_key"] = d_str
            save_state(st)
            print(f"{d_str} 无信号（holding={holding}），已推送巡检")
        else:
            # C1：推送失败绝不能推进 processed_key。否则幂等守卫会把这个数据日挡死，
            # 后续补跑点再也不会重试 —— 心跳永远发不出去，也永远不报错，
            # 正好复现这次要消灭的「静默失效」。与上面信号分支保持一致：失败即不标记。
            _PUSH_FAILED["v"] = True
            print(f"{d_str} 巡检推送失败，不标记已处理，等下次运行重试")


def main():
    try:
        run_core()
    except StateCorrupt:
        # 状态损坏已在 load_state 内告警，但 job 仍需变红（持仓状态未知=最危险的状态）
        sys.exit(1)
    except Exception as e:
        err = f"ATR 信号系统异常：{e}"
        print(err)
        # C3：状态读不出来时绝不回写默认值 —— 那会把真实持仓抹成空仓，
        # 之后该卖不卖（本系统最致命的漏推形态）。宁可这次不记录，也不覆盖原文件。
        try:
            st = json.load(open(STATE_FILE, "r", encoding="utf-8"))
        except Exception:
            # 独立审查 M1：这里原来 return，等于 run 退出码 0、Actions 一片绿，
            # 「状态文件损坏 + 每次都异常」这种最该被看见的故障反而完全静默。
            print("::error::状态文件不可读且运行异常，无法写入告警去重（不覆盖原文件，避免持仓被清零）")
            sys.exit(1)
        today = dt.date.today().isoformat()
        # 只有推送成功才写去重键，否则当天告警会因推送失败而静默丢失
        if st.get("alerted_date") != today and push_wechat("ATR 系统异常", f"运行失败：{str(e)[:36]}"):
            st["alerted_date"] = today
            save_state(st)
        # 不标记 processed_key → 下次运行继续重试
        sys.exit(1)   # 异常必须让 job 变红，否则「每天都异常」在 Actions 上也是绿的

    # C2：推送失败（信号或巡检）必须让 run 变红。心跳本身就是活性信号，
    # 它发不出去而 job 仍然是绿的，等于没有监控。
    if _PUSH_FAILED["v"]:
        print("::error::存在推送失败，本次 run 标记为失败（未标记数据日，下次会重试）")
        sys.exit(1)


if __name__ == "__main__":
    main()
