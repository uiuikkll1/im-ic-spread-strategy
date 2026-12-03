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
import requests
import pandas as pd
import numpy as np

# akshare 接口兼容层：1.20.44 起 stock_zh_index_daily 改名 index_zh_daily_sina，
# index_zh_a_hist 改名 index_zh_hist_em，旧名直接 AttributeError。
# 兼容层按「新名 -> 旧名 -> HTTP 直连」探测，不再依赖 akshare 具体版本。
from ak_compat import index_daily_sina, index_daily_em, client_version

# ---------- 策略参数 ----------
SYMBOL = "sh000852"          # 中证1000 指数（新浪系，带 sh 前缀）
EM_SYMBOL = "000852"         # 中证1000 指数（东财系，纯 6 位数字）
MA_N = 2
ATR_N = 20
MULT = 0.6
BODY_THR = 0.0               # 实体阈值（占开盘价比例），0 = 不限制
STATE_FILE = "atr_state.json"

SERVERCHAN_KEY = os.environ.get("SERVERCHAN_KEY", "")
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
        if push_wechat(title, desp):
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
    return d, c, o, up, m, b, buy_trig, sell_trig


def push_wechat(title, desp):
    """调用 Server酱，并校验返回 JSON 中的 code；code=0 才算真正递交到微信。"""
    if not SERVERCHAN_KEY:
        print("未配置 SERVERCHAN_KEY，跳过推送")
        return False
    try:
        r = requests.post(
            f"https://sctapi.ftqq.com/{SERVERCHAN_KEY}.send",
            data={"title": title, "desp": desp},
            timeout=10,
        )
        print("Server酱返回:", r.status_code, r.text[:300])
        if r.status_code != 200:
            print(f"推送失败：HTTP {r.status_code}")
            return False
        try:
            data = r.json()
        except Exception as e:
            print(f"推送失败：返回不是合法 JSON，{e}")
            return False
        code = data.get("code")
        if code == 0:
            print("推送成功：平台已递交微信")
            return True
        print(f"推送失败：Server酱 code={code}，message={data.get('message', '')}")
        return False
    except Exception as e:
        print("推送异常:", e)
        return False


def run_core():
    try:
        st = load_state()
    except StateCorrupt:
        return   # 状态损坏已在 load_state 内告警，今日放弃推送

    # 1) 取信号（失败=数据缺失）
    try:
        d, c, o, up, m, b, buy_trig, sell_trig = compute_signal()
    except Exception as e:
        err = f"ATR 数据源缺失/异常：{e}"
        print(err)
        today = dt.date.today().isoformat()
        if st.get("data_alerted_date") != today:
            if push_wechat("⚠️ ATR 数据缺失告警", err):
                st["data_alerted_date"] = today
                save_state(st)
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
            if push_wechat("⚠️ 交易日历降级告警",
                           "真实交易日历全部来源失败（akshare 新浪 / XSHG 离线日历 / 内置节假日表），"
                           "数据滞后计数已回退为周一到周五近似，请检查依赖环境"):
                st["cal_alerted_date"] = today
                save_state(st)

    # 2) H3 数据滞后告警（必须在幂等守卫之前！即便今天已处理过该数据日，
    #    只要行情冻结(d 不前进)也应每日告警，否则数据源一挂就静默死掉、
    #    且因下面守卫早 return 永远走不到这里）
    tdiff = trading_days_between(d_str, dt.date.today().isoformat())
    if tdiff > STALE_TD:
        today = dt.date.today().isoformat()
        if st.get("stale_alerted_date") != today:
            if push_wechat("⚠️ ATR 数据滞后告警",
                           f"ATR 最新行情为 {d_str}，距今日已 {tdiff} 个交易日（阈值 {STALE_TD}），"
                           f"信号可能基于旧数据，请检查数据源"):
                st["stale_alerted_date"] = today
                save_state(st)

    # 3) 防漏推：该数据日(最后交易日的K线)已处理过（重复跑/双 cron/重试/周末）则跳过。
    #    用数据日而非运行日：双 cron 19:00/20:00 与周末看到的是同一根K线，第二次应跳过。
    if st.get("processed_key") == d_str:
        print(f"{d_str} 已处理过（防重复推送），跳过")
        return

    # 4) 信号推送（仅在状态切换时推一次）
    holding = int(st.get("holding", 0))
    msg = None
    new_state = holding

    if holding == 0:                       # 当前空仓
        if buy_trig:
            msg = (f"【ATR 买入信号】{d_str}\n\n"
                   f"中证1000 收盘 {c:.2f} > 上轨 {up:.2f}（MA{MA_N}+{MULT}×ATR{ATR_N}），实体比 {b:.3f}≥{BODY_THR}\n\n"
                   f"→ 次日开盘买入")
            new_state = 1
        # 否则：空仓未突破，不推
    else:                                  # 当前持仓
        if sell_trig:
            msg = (f"【ATR 卖出信号】{d_str}\n\n"
                   f"中证1000 收盘 {c:.2f} < MA{MA_N} {m:.2f}\n\n"
                   f"→ 次日开盘离场")
            new_state = 0
        # 否则：持仓中未触发卖出，不推（不打扰）

    if msg:
        # C1：推送延迟到「次日开盘之后」才送达时，加显式标注，避免用户照「次日开盘」操作
        if is_exec_day_past(d.date()):
            msg += (f"\n\n⚠️ 推送延迟：数据日为 {d_str}，原定执行时点（下一交易日 09:30 开盘）已过。"
                    f"若尚未执行，请按当前价自行判断再操作。")
        ok = push_wechat("ATR突破策略信号", msg)
        if ok:
            # 只有推送成功才写新状态 + 标记已处理（数据日）
            st["holding"] = new_state
            st["processed_key"] = d_str
            save_state(st)
        else:
            # 推送失败：保留旧状态（holding 不变），不标记已处理，下次重试
            print(f"{d_str} 推送失败，保留旧状态，不标记已处理，下次继续尝试")
    else:
        # 无信号日：不翻转状态。
        # 2026-12-03 加：每日巡检心跳。
        # 之前「无信号就静默」有个致命副作用——用户无法区分「今天真没信号」和「系统挂了没跑」，
        # 12-01 漏推就是这么被发现的（还是靠人去翻 Actions 记录）。每个数据日推一条极简巡检，
        # 收不到就说明链路断了，可以立刻察觉。去重直接复用 processed_key（同一天只发一次）。
        beat_ok = push_wechat(
            f"ATR 巡检 {d_str}：无信号",
            f"中证1000 收盘 {c:.2f}｜MA{MA_N} {m:.2f}｜上轨 {up:.2f}\n\n"
            f"当前状态：{'持仓中' if holding else '空仓'}\n"
            f"数据日 {d_str} 无信号，无需操作。\n\n"
            f"—— 每个交易日都会发这条巡检，用来确认推送链路正常。\n"
            f"如果某个交易日没收到，说明推送没跑成功，请检查。"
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
        return   # 状态损坏已告警，不再重复推异常
    except Exception as e:
        err = f"ATR 信号系统异常：{e}"
        print(err)
        # C3：状态读不出来时绝不回写默认值 —— 那会把真实持仓抹成空仓，
        # 之后该卖不卖（本系统最致命的漏推形态）。宁可这次不记录，也不覆盖原文件。
        try:
            st = json.load(open(STATE_FILE, "r", encoding="utf-8"))
        except Exception:
            print("状态文件不可读，跳过告警去重写入（不覆盖原文件，避免持仓被清零）")
            return
        today = dt.date.today().isoformat()
        # 只有推送成功才写去重键，否则当天告警会因推送失败而静默丢失
        if st.get("alerted_date") != today and push_wechat("⚠️ ATR 信号系统异常", err):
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
