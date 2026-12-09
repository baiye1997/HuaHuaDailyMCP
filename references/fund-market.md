# 基金与市场

## 基金识别

- 用户提供 6 位代码：直接调用对应批量或单只工具。
- 用户只提供名称：先 `search_item`；多个候选时向用户轻确认。
- 多只基金优先批量工具，避免逐只循环。

## 常用能力

- 当前估值：`get_item_estimate`。
- 画像、费率、周期排名、量化指标：优先批量版本。
- 市场概览：`get_overview`；只需要交易状态时用 `get_status`。
- 指数/ETF：先 catalog，再 quotes；时间线和历史只在用户需要时读取。
- 指数/板块均线优先 `get_index_metrics` / `get_sector_metrics`，直接使用后端 MA5/MA10/MA20/MA60，不拉日线重算。`get_instrument_history` 也返回 `movingAverages`，检查其自身 asOf/validPoints/complete；均线取样独立于图表 period。
- 资金流和板块：使用 fund flow、sector metrics 等有界工具，不把单一指标解释成确定交易信号。
- 交易日、确认日推导：使用 `calculate_trading_dates` / `get_next_trading_day`，不按自然日猜节假日。

## 数据表达

- 分时图可能追加同一交易会话的最新真实报价点，不保证等间隔。保留各点 time；latestQuote.stale / freshness=stale 表示旧帧，不能改成当前时间或当作实时行情。

- 明确区分官方净值、盘中估算和 QDII 夜盘参考。
- 夜盘只作执行参考，不是官方净值，也不是已确认收益。
- 夜盘共六个阶段：`overnight`、`premarket`、`regular`、`after_hours`、`maintenance`、`closed`。`maintenance` 是美股 23/5 每日清算暂停（美东 20:00-21:00），内容为最近收盘快照，不是周末或假日休市；`us_segment` 是美股原始时段分段，对外阶段以 `phase` 为准。
- 美股 `overnight` 阶段优先使用实时 23/5 夜盘个股行情（`sina_overnight`），仅当单只个股缺失或校验未通过时按股回退至期货代理（`futures_proxy`）。
- 独立「理财」页中的货币基金账本与主基金持仓、首页资产、收益日历和量化分析彻底隔离，不混入组合统计。
- 债券/固收/货币类 QDII 没有可匹配的权益期货代理时保持 pending，不套用纳指等权益代理，pending 不等于 0% 涨跌。
- 多只基金的今日分时曲线用 `get_batch_fund_timeline`（去重后最多 200 只）一次读取，不逐只调用 `get_fund_timeline`。
- 今日涨跌榜只保留约 30 个交易分钟内的估算行（午休不计时）和当日官方净值行，条目可能少于活跃基金数。
- 技术指标数据不足、freshness 不可靠或 partial 时说明限制。
- 联接基金同日 IOPV 参考继续保留 stale/partial 与原观察时间。报价的 `estimateDecision.iopvReference` 和持仓的 `estimateAudit.iopvReference` 给出目标 ETF、来源、观察/采集时点和官方前净值日期；不把当日早先参考改称实时，不自行再拉 ETF 重算。
- 基金量化结果存在 `retryAfterMs` 且 complete=false、stale 或 computing 时，按该间隔有界重取，最多 3 次；仍不完整则披露补数状态。
- 用户问当前或刚刷新结果时，必须在当前轮重新调用工具，不复用早先上下文中的数据。
- 用户要完整长区间历史文件时使用 CLI export；普通分析使用 MCP 的范围参数。
