# Test fixtures

Every fixture here is offline and synthetic or hand-written. None is a recording of a paid or keyed API.

| Path | Provenance |
|---|---|
| `radar/*.json` | Hand-written payloads shaped like each public API's documented response, copied from the fields the legacy collectors parse. Values are invented. |
| `rss/*.xml` | Hand-written RSS 2.0 documents. |
| `legacy_radar.sql` | The DDL of Sentiment-Radar's `radar.db` (from its `radar/db.py`) plus invented rows. |
| `legacy_collectors.json` | What Sentiment-Radar's collectors returned on the fixtures above, recorded once before that code was retired. |
| Synthetic market data | Generated at test time by `quantradar.data_hub.synthetic` with fixed seeds. |
