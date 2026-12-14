# quant-modules

金融交易框架：模块协议 + 首版三骨架（trend / dip / sentiment）+ 筛选层（selector）。

- 协议与详细设计：`多智能体协作文件夹/金融交易框架/07-模块协议与三骨架设计-v2.3.md`、`quant-modules-详细设计-v3.1.md`
- 数据只读依赖：`stock-data-foundation` 产出的 `market.db`（经 MarketReader 只读）
- 写依赖：本仓库 `analytics.db`（调度器单写者）
- 门禁与 stock-data-foundation 同套：ocr 质量门禁 / CodeReview / 回写门禁

状态：骨架初始化（2026-12-14）。代码实现由 logic-pro 承担。
