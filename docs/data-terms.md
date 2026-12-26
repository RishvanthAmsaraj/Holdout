# Data terms

Holdout ships no market data. It fetches from others when you tell it to, under their terms, which are between you and
them. Most free sources allow personal or research use and forbid passing the data on. A backtest you publish may contain
enough of a price series to count as that. Read the terms before you use a source commercially.

This page repeats the note each source carries in the code; `tests/test_docs.py` keeps the two the same.

## Daily prices (`quantradar data fetch`)

| Source | Terms |
|---|---|
| `ccxt` | Public exchange market data via CCXT; each exchange's terms of service apply. |
| `edgar` | SEC EDGAR: public data; declared User-Agent identity and <=10 req/s required. |
| `french` | Kenneth R. French Data Library: free academic data; cite the source. |
| `rss` | Publisher terms apply to each feed. |
| `stooq` | Stooq: free CSV downloads for personal use. |
| `yahoo` | Yahoo Finance data: personal/research use only; unofficial API. |

## The radar's collectors

"On" means that it runs without being asked for. Others are turned on in the configuration, and some need a key.

| Collector | Terms | On | Needs |
|---|---|---|---|
| `alpaca_bars` | Alpaca market data: subject to your Alpaca account agreement. | no | alpaca api key, alpaca secret key |
| `alpaca_snapshot` | Alpaca market data: subject to your Alpaca account agreement. | no | alpaca api key, alpaca secret key |
| `coingecko_global` | CoinGecko public API (free tier, attribution required). | yes | – |
| `congress` | Unofficial third-party aggregation of STOCK Act filings (rate limit ~500 req/day). | no | – |
| `edgar_13f` | SEC EDGAR: public data; declared User-Agent identity and <=10 req/s required. | no | sec identity |
| `edgar_facts` | SEC EDGAR XBRL company facts: public data; identify yourself (sec_identity), <10 requests/s. | no | sec identity |
| `edgar_insider` | SEC EDGAR: public data; declared User-Agent identity and <=10 req/s required. | no | sec identity |
| `fear_greed` | alternative.me Crypto Fear & Greed Index API (free; attribution requested). | yes | – |
| `gnews` | Google News RSS: Google's terms of service apply. | no | – |
| `google_trends` | Unofficial Google Trends access via pytrends; Google's terms apply. | no | – |
| `kraken_ohlc` | Kraken public market data API. | yes | – |
| `kraken_ticker` | Kraken public market data API. | yes | – |
| `polymarket` | Polymarket public gamma API; market data only. | yes | – |
| `reddit_comments` | Arctic Shift Reddit archive; Reddit's content policy applies. | no | – |
| `reddit_posts` | Arctic Shift Reddit archive; Reddit's content policy applies. | no | – |
| `rss` | Each feed publisher's terms apply. | yes | – |
| `stocktwits` | StockTwits API terms apply; requires an access token. | no | stocktwits token |
| `stooq_quote` | Stooq free delayed quotes; personal, non-commercial use. | yes | – |

Collected texts (headlines, posts) belong to their authors. They are kept on your machine only, shortened, and shown with
their source.
