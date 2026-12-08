# -*- coding: utf-8 -*-
"""
IM/IC 跨期展期策略 —— 每日收盘后推送「明日操作」到微信（Server酱）
逻辑（近月-隔季 i0_i3，与实操页一致）：
  - 持仓中 & 当月距到期≤ROLL_BUF(当前4)交易日 → 明日平仓（换月）
  - 持仓中 & 未到换月            → 不推（持仓中不用推）
  - 空仓 & 分位达标 & 未到换月窗口 → 明日开仓：多近月+空隔季
  - 空仓 & 分位不达标            → 明日不用开仓（明确告知）
  - 空仓 & 处于换月窗口         → 不推（等换月后开新合约，避免开快到期/已摘牌合约）
有消息才推。

【防漏推措施】
  1) 幂等守卫：按品种各存「数据日」(IM_key / IC_key)，同一根K线只推一次；双 cron/周末/重试不重复推
  2) 分位信号基于连续价差面板序列（先刷新原始数据+重建面板，失败回退旧面板），
     绝不从单个月份合约历史价算长窗口分位（月份合约寿命仅 1~2 月，历史不足）
  3) 推送失败 → 保留旧状态、不标记已处理 → 下次重试
  4) 顶层异常兜底 → 推告警、不标记已处理（下次重试）
  5) workflow 双 cron + concurrency 防并发双推
"""
import os
import sys
import json
import datetime as dt
import numpy as np
import pandas as pd

# 注意：这里原有一行 `import akshare as ak`，全文并无任何 ak. 调用（僵尸依赖）。
# 已删除 —— 否则 akshare 一旦装坏/改名导致导入异常，IM/IC 推送会在 import 阶段
# 直接崩掉，连告警都发不出去。本模块的数据全部来自已提交的 parquet。
from live_signal import PARAMS
import backtest_im_spread as v1
from spread_hold_lib import contract_last_trade_day
from notify import push_wechat, channels as push_channels

STATE_FILE = "spread_state.json"
# 本次运行是否有推送失败。命中时整次 run 以非零退出（job 变红），
# 否则「该平不平/该开没开」这种事在 Actions 上仍然是一片绿色，等于没有监控。
_PUSH_FAILED = {"v": False}
STALE_TD = 5     # 面板末行距运行日超过 5 个交易日即视为数据滞后，发告警
# M7：股指期货 15:00 收盘，留 10 分钟给数据源落定。此前的当日K线一律视为盘中快照。
CLOSE_SETTLE = dt.time(15, 10)


def is_intraday_snapshot(last_date, now=None):
    """面板末行是「今天」但还没到收盘落定时间 → 拉到的是当日未完成 bar，不能用来判开平仓。"""
    now = now or dt.datetime.now()
    return last_date == now.date() and now.time() < CLOSE_SETTLE


def _c4(c):
    """合约号取后 4 位用于短文案（IM2612 -> 2612）。

    独立审查 L1：直接切片遇 'IM26' / 'IM2612 ' / NaN 会静默输出垃圾
    （'IM26' / '612 ' / 'nan'），这里做长度校验，异常值标上「?」让问题显形。
    """
    s = str(c).strip()
    return s[-4:] if len(s) >= 4 else f"?{s}"

# 真实交易日历 + 换月缓冲统一从 trade_calendar 取，与实操页 / 回测共用同一套，
# 根除「周一到周五」(weekday<5) 口径分裂（H2 统一）。
from trade_calendar import (ROLL_BUF, is_trade_day, trading_days_between,
                            load_trade_calendar, calendar_ok, is_exec_day_past)


class StateCorrupt(Exception):
    """状态文件损坏/校验失败：宁可暂停推送，也不在持仓状态未知时误推开仓/平仓。"""


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            raw = f.read()
        st = json.loads(raw)
        # H4/H5：校验关键字段，避免脏数据导致误推
        for p in ["IM", "IC"]:
            h = st.get(p, 0)
            if h not in (0, 1):
                raise ValueError(f"{p} holding 非法: {h}")
        pk = st.get("processed_key", "")
        if pk and not isinstance(pk, str):
            raise ValueError("processed_key 类型错误")
        for k in ("IM_key", "IC_key", "broken_alerted_date", "stale_alerted_date"):
            v = st.get(k)
            if v is not None and not isinstance(v, str):
                raise ValueError(f"{k} 类型错误")
        return st
    except Exception as e:
        print(f"状态文件读取/校验失败: {e}")
        # 状态损坏：告警（每日最多一次，用独立标记文件去重），然后放弃本次推送
        _alert_once(STATE_FILE + ".corrupt", "⚠️ IM/IC 状态文件异常",
                    f"spread_state.json 读取/校验失败（{e}），今日暂停推送，请检查文件",
                    dt.date.today().isoformat())
        raise StateCorrupt()


def save_state(s):
    # H4：原子写（先写临时文件再 os.replace），避免半截文件导致下次加载损坏
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=2)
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


# 推送层已抽到 notify.py（PushPlus 主 + Server酱 兜底），此处不再自带实现。


def refresh_panels():
    """刷新全合约原始数据并重建 i0_i3 面板（与实操页同一套管线）。
    任一环节失败都回退到仓库里已有的面板文件（至少能用陈旧数据，不死机）。"""
    try:
        import fetch_full_data as ffd
        for prod in ["IM", "IC"]:
            parquet = f"{prod.lower()}_future_data.parquet"
            try:
                ffd.update_future_data(prod, parquet)
                print(f"[{prod}] 原始数据刷新完成")
            except Exception as e:
                print(f"[{prod}] 原始数据刷新失败（用旧数据）: {e}")
        try:
            import build_all_spread_panels as bap
            bap.build_panels("im_future_data.parquet", "im")
            bap.build_panels("ic_future_data.parquet", "ic")
            print("面板重建完成")
        except Exception as e:
            print(f"面板重建失败（用旧面板）: {e}")
    except Exception as e:
        print(f"refresh_panels 异常（用旧面板）: {e}")


def compute_pct(prod, W):
    """从 i0_i3 面板的连续 spread_rel2 序列算滚动分位。
    返回 (cur_pct, quote_date, near_code, far_code, nlast, flast)。
    必须重算 spread_rel2 = (near_close - far_close) / near_close（深贴水为正，与实操页一致），
    绝不能复用面板里反号的 spread_rel=(far-near)/near。
    月份合约历史太短（仅 1~2 月），无法单独算长窗口分位，必须从连续面板序列取。"""
    panel = pd.read_parquet(f"{prod.lower()}_spread_panel_all_i0_i3.parquet")
    panel = panel.dropna(subset=["near_close", "far_close"]).sort_values("date").reset_index(drop=True)
    if len(panel) < W + 5:
        raise RuntimeError(f"{prod} 面板数据不足 {W} 天，仅 {len(panel)} 行")
    sr = ((panel["near_close"] - panel["far_close"]) / panel["near_close"]).to_numpy(dtype=float)
    pct_all = v1.rolling_pct(sr, W)
    last = panel.iloc[-1]
    return (float(pct_all[-1]), str(last["date"])[:10],
            str(last["near_code"]), str(last["far_code"]),
            float(last["near_close"]), float(last["far_close"]))


def run_core():
    print(f"[push] 可用通道: {', '.join(push_channels()) or '无（配好 token 前所有推送都会失败）'}")
    try:
        state = load_state()
    except StateCorrupt:
        raise       # 交给 main 统一让 job 变红：状态坏了等于持仓状态未知，不能静默

    # 先刷新面板（失败回退旧面板），保证分位基于最新连续序列
    refresh_panels()

    run_day = dt.date.today()           # TZ 已在 workflow 设为 Asia/Shanghai
    gen_date = run_day.isoformat()

    # M2：真实日历降级告警 —— 只有「akshare / XSHG / 内置表」三级全废才算降级，
    #     否则换月倒计时失真会导致提前/延后换月，比不推更危险。
    if not calendar_ok():
        if state.get("cal_alerted_date") != gen_date:
            ok = push_wechat("交易日历降级", "三级来源全失效，换月窗口判断可能失真")
            if ok:
                state["cal_alerted_date"] = gen_date
            else:
                _PUSH_FAILED["v"] = True

    # 逐品种算分位；失败的记下来单独告警，不拖累另一个品种
    pct_map = {}
    failed = []
    for prod in ["IM", "IC"]:
        W, _enter_high, _idx = PARAMS[prod]
        try:
            cur_pct, qdate, pnear, pfar, nlast, flast = compute_pct(prod, W)
            pct_map[prod] = (cur_pct, qdate, pnear, pfar, nlast, flast)
        except Exception as e:
            failed.append(prod)
            print(f"[{prod}] 分位计算失败: {e}")

    # 数据缺失告警（每日最多一次）：某个品种数据坏了，用户至少知道，不会静默丢信号
    # 注意：推送失败则不写去重键 → 下次重试（与主信号同样严格，避免告警静默丢失）
    if failed and state.get("broken_alerted_date") != gen_date:
        ok = push_wechat("数据缺失", f"{'、'.join(failed)} 分位算不出，今日跳过该品种")
        if ok:
            state["broken_alerted_date"] = gen_date
        else:
            _PUSH_FAILED["v"] = True

    if not pct_map:
        print("两品种分位均计算失败，本次不推送（保留旧状态，下次重试）")
        save_state(state)
        # 两个品种都算不出来 = 数据链路整体坏了，必须让 job 变红
        _PUSH_FAILED["v"] = True
        return

    parts = []
    msg_dates = []          # 有消息的品种各自的数据日，标题日期取它（不是运行日）
    results = {}
    evaluated = {}          # 本批实际评估过的品种 -> 数据日（推送成功才标记键）
    held_map = {}           # 本批持仓合约记录：prod -> (near, far) 或 (None, None) 表示清仓
    stale_msgs = []
    for prod in ["IM", "IC"]:
        if prod not in pct_map:
            continue
        cur_pct, qdate, pnear, pfar, nlast, flast = pct_map[prod]
        # 直接用面板末行合约作为交易合约，保证「推送合约」与「算分位合约」同源，
        # 杜绝 current_c1_c4 推导与面板不一致导致的错单（如把隔季算成下季）。
        near, far = pnear, pfar
        W, enter_high, _idx = PARAMS[prod]
        holding = int(state.get(prod, 0))

        # 换月窗口用「数据日(面板末行)」而非「运行日」，消除双 cron 跨午夜的口径漂移
        # H2：用真实交易日历数距到期的交易日，剔除国庆/春节等法定假日，避免误报换月
        qday = dt.date.fromisoformat(qdate)
        ltd = contract_last_trade_day(near).date()
        d = qday
        cnt = 0
        while d <= ltd:
            if is_trade_day(d):
                cnt += 1
            d += dt.timedelta(days=1)
        in_roll = cnt <= ROLL_BUF

        # M7：面板末行是今天但还没收盘落定 → 这是盘中快照，跳过该品种且不标记数据日
        if is_intraday_snapshot(qday):
            print(f"{prod}: 面板末行 {qdate} 为当日盘中快照（现在 {dt.datetime.now():%H:%M} < "
                  f"{CLOSE_SETTLE:%H:%M}），跳过，等收盘后再跑")
            continue

        # 数据新鲜度：面板末行距运行日超过阈值交易日 → 告警（否则数据源一挂就无声死掉）
        tdiff = trading_days_between(qdate, gen_date)
        if tdiff > STALE_TD:
            stale_msgs.append(f"{prod} 滞后 {tdiff} 日 末行{qdate[5:]}")

        # 按品种独立幂等：该品种此数据日已处理过 → 跳过（不重推、不重评）
        if state.get(f"{prod}_key") == qdate:
            print(f"{prod}: 数据日 {qdate} 已处理，跳过")
            continue

        evaluated[prod] = qdate
        new_h = holding
        msg = None

        # C5：持仓合约与状态记录不一致 = 期间换月/到期且平仓推送可能失败，
        #     强制清仓并告警，避免状态机永久错位（用户需人工核对实际持仓）。
        held_near = state.get(f"{prod}_near")
        held_far = state.get(f"{prod}_far")
        mismatch = bool(holding and held_near is not None and (held_near != near or held_far != far))

        if holding:
            if mismatch:
                # 状态机失同步、必须人工干预的分支：必须给出「原持仓 / 现面板」两对代码，
                # 否则用户不知道该平哪个合约（独立审查 C2：压短时把代码删了，指令不可执行）
                msg = (f"{prod} 原{_c4(held_near)}/{_c4(held_far)}"
                       f" 现{_c4(near)}/{_c4(far)} 请核对")
                new_h = 0
                held_map[prod] = (None, None)
            elif in_roll:
                msg = f"{prod} 平{_c4(near)}/{_c4(far)} 换月"
                new_h = 0
                held_map[prod] = (None, None)
            # else 持仓中且未到换月：不推
        else:
            if not in_roll and cur_pct >= enter_high:
                # 多=近月、空=隔季（固定组合）；合约号后 4 位已能看出哪个更近
                msg = f"{prod} 多{_c4(near)}空{_c4(far)}"
                new_h = 1
                held_map[prod] = (near, far)
            # else 空仓且(分位未达标 或 处于换月窗口)：不推（无状态变化，避免每天骚扰「不用开仓」）

        results[prod] = new_h
        if msg:
            parts.append(msg)
            msg_dates.append(qdate)      # 标题日期取「实际有消息的品种」的数据日，不用运行日
            print(f"{prod}: {msg}")
        else:
            print(f"{prod}: 持仓中/换月窗口/等待中，不推送")

    # 数据滞后告警（每日最多一次）：推送失败则不写去重键 → 下次重试
    if stale_msgs and state.get("stale_alerted_date") != gen_date:
        # 一行一个品种，微信模板消息按行渲染，换行符在字段内会被丢掉
        ok = push_wechat("数据滞后告警", stale_msgs + ["请检查数据源"])
        if ok:
            state["stale_alerted_date"] = gen_date
        else:
            _PUSH_FAILED["v"] = True

    if parts:
        # 微信可见约 30 字：动作放标题，正文只放品种与合约，两者都能完整显示
        qdate_shown = max(msg_dates) if msg_dates else gen_date
        # 独立审查 C1：标题必须用「数据日」，不能用运行日。cron 在北京 00:00/01:00 跑，
        # 运行日恒比数据日晚一天，标题写运行日会让「次日开盘」被理解成再晚一天。
        # M5：只按「本条消息涉及的品种」判断延迟，避免另一品种数据滞后把新鲜品种的提示改掉
        late = any(is_exec_day_past(dt.date.fromisoformat(q)) for q in msg_dates)
        act = "已过‧按现价" if late else "次日开盘"
        ok = push_wechat(f"跨期操作 {qdate_shown} {act}", "；".join(parts))
        if ok:
            # 只有推送成功才写新状态 + 标记各品种已处理数据日
            state.update(results)
            for p, q in evaluated.items():
                state[f"{p}_key"] = q
            # C5：记录/清除持仓合约，供下次检测换月错位
            for p, (n, f) in held_map.items():
                if n is None:
                    state.pop(f"{p}_near", None)
                    state.pop(f"{p}_far", None)
                else:
                    state[f"{p}_near"] = n
                    state[f"{p}_far"] = f
        else:
            # 推送失败：保留旧状态，不标记已处理，下次重试
            # 2026-12-03 独立审查 C2：原来只 print，开平仓信号发不出去而 job 仍全绿
            _PUSH_FAILED["v"] = True
            print(f"数据日 {gen_date} 推送失败，保留旧状态，不标记已处理，下次继续尝试")
    else:
        # 无操作日：不翻转持仓，但评估过的品种标记数据日（避免重复跑空/周末噪音）
        for p, q in evaluated.items():
            state[f"{p}_key"] = q

    save_state(state)


def main():
    try:
        run_core()
    except StateCorrupt:
        # 状态损坏已在 load_state 内告警，但 job 仍需变红：
        # 状态机坏了意味着该平不平/可能重复开仓，不能靠用户自己翻日志发现。
        sys.exit(1)
    except Exception as e:
        err = f"IM/IC 信号系统异常：{e}"
        print(err)
        # C3：状态读不出来时绝不回写默认值 —— 那会把 IM/IC 持仓、合约记录、幂等键全部抹掉，
        # 之后该平不平、该开重复开。宁可这次不记录，也不覆盖原文件。
        try:
            st = json.load(open(STATE_FILE, "r", encoding="utf-8"))
        except Exception:
            print("状态文件不可读，跳过告警去重写入（不覆盖原文件，避免持仓被清空）")
            sys.exit(1)
        today = dt.date.today().isoformat()
        # 只有推送成功才写去重键，避免当天告警因推送失败而静默丢失
        if st.get("alerted_date") != today and push_wechat("IM/IC 系统异常", f"运行失败：{str(e)[:36]}"):
            st["alerted_date"] = today
            save_state(st)   # M6：原子写，且不改持仓状态（异常后下次继续重试）
        # 不标记 processed_key → 下次运行继续重试
        sys.exit(1)   # 2026-12-03 独立审查 C2：异常必须让 job 变红

    # 推送失败（开平仓信号或各类告警）同样让 run 变红，否则「发不出去」在 Actions 上无迹可寻
    if _PUSH_FAILED["v"]:
        print("::error::存在推送失败，本次 run 标记为失败（未标记数据日，下次会重试）")
        sys.exit(1)


if __name__ == "__main__":
    main()
