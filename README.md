# marketscan-real-data

Marketscan 真实行情公开数据仓库：GitHub Actions 每小时（UTC 每小时 17 分）从 GeckoTerminal 公开 OHLCV 接口抓取 1H K 线，累积写入 `datasets/<ID>.csv`。

- 只读公开行情：不接交易接口、不持有账户/密钥、不下单。
- 数据集清单：`marketscan/config/real_data.json`。
- 本机（中国大陆）拉取：`python tools/pull_dataset.py`（经 api.github.com）。
- 数据为 DEX 池子聚合的 USD 计价 1H K 线，用于本地研究回放；来源、完整性与条款由使用者自行核验。
