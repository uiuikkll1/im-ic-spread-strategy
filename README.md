# 股指期货跨期展期策略 · IM/IC 推荐实操页

多近月(c1)+空隔季(c4) 吃贴水收敛（展期收益）的股指跨期套利策略实操页，
由 WorkBuddy 云端自动化**每日刷新数据并推送**，GitHub Actions 负责重建页面，电脑关机也能更新。

## 策略概要
- **IM（中证1000）**：近月-隔季（i0_i3 = 多当月 c1 + 空隔季 c4），滚动252日分位 ≥ 0.20（深贴水）时次日开盘开仓。
- **IC（中证500）**：近月-隔季（i0_i3），滚动500日分位 ≥ 0.40（深贴水）时次日开盘开仓。
- 本金 50 万、各 1 手、open 进 close 出、仅换月平仓（近月距到期 ≤ 4 交易日）。
- 实时操作提示卡片基于生成时联网行情（公网页面为静态快照，浏览器端实时刷新受行情源跨域限制可能不生效）。

## 自动更新
- **数据刷新**：WorkBuddy 云端自动化每日用 akshare 增量拉取 IM/IC 日线、重建面板，
  并把白名单 parquet 推送回本仓库（避免 GitHub Actions 云端拉新浪被 403 拒绝）。
- **页面重建**：工作流 `.github/workflows/deploy.yml` 从仓库已提交的 parquet
  重新生成 `public/index.html` 并部署到 GitHub Pages，不再在云端现拉行情。
- **微信告警**：工作流 `.github/workflows/alert_spread.yml` 读取本仓库代码与 parquet，
  按同样的换月缓冲（ROLL_BUF，当前 4）推送每日操作提示。
- 也可在仓库 **Actions** 标签页手动 **Run workflow** 立即触发。

## 本地运行
```bash
pip install -r requirements.txt
python build_reco_strategy_page.py          # 复用本地 parquet（若存在）
FORCE_FETCH=1 python build_reco_strategy_page.py   # 强制联网重建全部数据
```
生成 `股指跨期展期策略_IM_IC推荐实操页.html` 与 `public/index.html`。

## 文件说明
- `build_reco_strategy_page.py` — 主脚本：跑回测 + 生成 HTML
- `fetch_full_data.py` — 从 akshare 全量拉取并重建所有 parquet / 面板
- `spread_hold_lib.py` / `backtest_im_spread.py` — 回测引擎
- `live_signal.py` — 实时信号（合约按当日动态推导，行情优先新浪、回退 akshare）
- `build_all_spread_panels.py` — 跨期价差面板构造
- `echarts.min.js` — 离线内联图表库
