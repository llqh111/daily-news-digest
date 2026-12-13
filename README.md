# 📰 Daily News Digest

Every morning, automatically pull news from 20 global outlets → DeepSeek AI writes a deep-dive digest in Chinese → delivered to your WeChat and Telegram. Runs entirely on GitHub Actions for free — set it up once, then just read.

## What it does

- **Auto-fetch** — World news (BBC / DW / AP / Reuters / Nikkei / Al Jazeera / Guardian / SCMP) + Tech (MIT Tech Review / Hacker News / Ars Technica / The Verge / TechCrunch / Wired / 36kr) + Finance (FT / CNBC / CoinDesk / Bloomberg)
- **Smart scoring** — Multi-layer ranking by keyword importance, source trust, freshness, and clickbait detection
- **Deduplication** — Stories covered by multiple outlets are merged into one, labeled "reported by N sources"
- **Full-text AI digest** — Fetches the full article (not just the RSS snippet), feeds it to DeepSeek, produces a reasoned summary with context and judgment
- **3-layer hallucination guard** — Cross-article number verification → prompt-level self-audit → output scan for future dates / fabricated figures
- **Multi-channel delivery** — WeChat (via Server酱) + Telegram; runs on GitHub's overseas runners so it's never blocked
- **Failure alerts** — Any error immediately pushes a fault notification to all available channels
- **Cross-session dedup** — Morning and evening editions never repeat the same story

## How it works

```
20 RSS feeds → time / keyword / source scoring → cluster dedup → full-text fetch
→ DeepSeek AI writes Chinese digest → WeChat / Telegram delivery
```

## Quick start

### Prerequisites

- A GitHub account (for Actions)
- DeepSeek API Key — sign up at [platform.deepseek.com](https://platform.deepseek.com); ¥10 (~$1.40) lasts months
- Server酱 SendKey — sign up at [sct.ftqq.com](https://sct.ftqq.com), bind WeChat, get your SendKey
- *(Optional)* Telegram Bot Token + Chat ID — useful outside China where Server酱 may be slow

### 1. Fork & clone

```bash
git clone https://github.com/YOUR_USERNAME/daily-news-digest.git
cd daily-news-digest
```

### 2. Configure environment variables

```bash
cp .env.example .env
```

Edit `.env` and fill in your keys:

```ini
DEEPSEEK_API_KEY=sk-your-deepseek-key
SERVERCHAN_SENDKEY=SCTyour-sendkey
# Multiple recipients — comma-separated:
# SERVERCHAN_SENDKEY=SCTyourkey,SCTfriendkey

# Optional: Telegram
TELEGRAM_BOT_TOKEN=123456:ABCdef...
TELEGRAM_CHAT_ID=your-numeric-id
```

### 3. Run locally to verify

```bash
pip install -r requirements.txt
python main.py
```

If everything is set up correctly, you should receive a digest on WeChat / Telegram within a minute.

### 4. Enable automatic scheduling on GitHub

1. Fork this repository
2. Go to `Settings → Secrets and variables → Actions` and add these secrets:
   - `DEEPSEEK_API_KEY`
   - `SERVERCHAN_SENDKEY`
   - `TELEGRAM_BOT_TOKEN` *(optional)*
   - `TELEGRAM_CHAT_ID` *(optional)*
3. Configure cron-job.org to call the workflow with `workflow_dispatch` at **07:30 Beijing time** every day
4. You can also trigger a run manually via `Actions → Run workflow`

### 证据质量与模型对照

数字校验现在区分正文/摘要支持、提取器漏识别、仅标题支持与当前证据中缺失；
质量报告使用 `schema_version: 2`，不要直接与旧口径混算。重要新闻抓不到全文时，
会有预算地补查同题来源；仍无全文则收缩为来源快讯。有证据问题的条目单独修订，
裁判失败和修订结果会写入质量报告。

离线重放：`python -m digest.quality_replay 2026-11-29-AM`。
追加 `--models deepseek-flash deepseek-v4-pro` 可使用同一素材对照写稿和裁判模型，
需要环境变量 `DEEPSEEK_API_KEY`，会产生 API 用量，不推送消息、不改历史档案。
可用 `DIGEST_CRITIQUE_MODEL` 单独指定生产裁判模型；默认仍为 Flash。
实现边界、重放结果和操作说明见
[质量修复复核](docs/quality/2026-11-29/evidence-repair-review.md)。

### Weekly review

日报会维护最近 30 天的活跃事件总览：`digests/ACTIVE_EVENTS.md`。每篇日报顶部先给出 3 条“1 分钟先读”，正文只在材料不足、单一信源或来源冲突时标记证据提示。

每周复盘通过 `python main.py --weekly` 生成，只读取已送达且证据卡、质量报告均完整的最近 7 天档案；不会重新抓取 RSS。它包含“本周真正变化”“本周值得回看”“尚未兑现或仍有分歧”和“下周观察点”。

现有调度由 cron-job.org 调用 `workflow_dispatch`。北京时间每天 07:30 使用默认的 `mode=morning` 正式发送，保留班次去重。此模式在 04:00 至 16:00 以外跳过，16:00 起不再发送晨报。周日 09:00 的复盘使用 `mode=weekly`。手动测试请明确选择 `preview`（生成但不发送）或 `verify`（仅离线测试）。

### 晨报七天试用

GitHub Actions 仓库变量 `AM_TRIAL_START` 填写上海日期（YYYY-MM-DD）。从当天到第七天，正式晨报同时试用新版分析和排序，每期最多 60 次模型请求，沿用一份晨报和原有发送渠道。试用依赖 `AM_P1`、`AM_FACTS_V2`、`AM_TRACK` 均开启。缺少可比历史时沿用原排序。质检报告中的 `run.trial_day` 标记试用日，`ranking_comparison.active_mode` 和 `fallback` 记录实际排序与回退原因。

第八天起或提前删除变量后，恢复 `AM_ANALYSIS_V2`、`AM_RANK_V2` 原有设置（均默认关闭），继续正常发送。按自然日计，漏发不补发，试用不计入盲评。

> ⚠️ **Note**: The workflow requires `contents: write` permission because it commits `sent_articles.json` after each run to track delivered articles and prevent duplicates.

## Customization

All tunable parameters live in `digest/config.py`. Editing this file changes "editorial preferences" without touching any business logic.

### Change news sources

```python
RSS_FEEDS = [
    {"name": "BBC World", "url": "http://feeds.bbci.co.uk/news/world/rss.xml", "category": "国际"},
    # Add a new source: one dict, pick a name, paste the RSS URL, set category
]
```

### Tune what counts as important

Three keyword lists, all lowercase:

```python
HIGH_SIGNAL_KEYWORDS = ["war", "ceasefire", "nuclear", ...]   # +3 points
MEDIUM_SIGNAL_KEYWORDS = ["ai", "apple", "earnings", ...]     # +1 point
LOW_VALUE_KEYWORDS = ["celebrity", "quiz", "gossip", ...]     # -2 points
```

### Prioritize sources you trust more

```python
SOURCE_TRUST = {
    "Reuters": 2,     # +2 points
    "The Verge": 1,   # +1 point
    # unlisted sources default to 0
}
```

### Other parameters

| Parameter | Default | Description |
|-----------|---------|-------------|
| `MAX_PER_FEED` | 8 | Max articles fetched per RSS source |
| `TIME_WINDOW_HOURS` | 24 | Only keep articles published within this window |
| `FINAL_PICK` | 13 | Total articles in the final digest |
| `CATEGORY_QUOTA` | `{"国际":6, "科技":4, "财经":3}` | Per-category cap (sums to `FINAL_PICK`; each category ranks independently — no cross-category competition) |
| `FULLTEXT_MAX_CHARS` | 2800 | Max characters per article fed to the AI (controls token cost) |
| `BATCH_SIZE` | 7 | Articles per AI call; auto-splits if exceeded |

## Diagnostics & testing

```bash
# Full diagnostic: checks .env → DeepSeek API → Server酱 → all RSS feeds
python diagnose.py

# RSS connectivity test: checks which sources are alive
python test_rss.py
```

## Project structure

```
daily-news-digest/
├── main.py                  # Entry point (orchestrates: fetch → score → AI → push)
├── digest/                  # Core business logic
│   ├── config.py            # ⭐ Config center (RSS feeds / keywords / trust scores / constants)
│   ├── fetch.py             # RSS + full-text scraping
│   ├── scoring.py           # Keyword / source / freshness scoring
│   ├── triage.py            # Cluster deduplication
│   ├── topics.py / scout.py # Topic selection + search-augmented scout agent
│   ├── ai.py                # DeepSeek API calls + digest writing
│   ├── factcheck.py         # Hallucination guard
│   ├── bio.py               # Life-sciences section (dedicated single slot)
│   ├── push.py              # WeChat / Telegram delivery
│   └── storage.py           # Delivery log read/write (dedup)
├── test_core.py             # Core unit tests (CI gate — failing tests block delivery)
├── test_rss.py              # RSS connectivity test
├── diagnose.py              # Full-chain diagnostic (API / push / RSS)
├── requirements.txt         # Python dependencies
├── .env.example             # Environment variable template
├── .gitignore
├── LICENSE                  # MIT License
├── sent_articles.json       # Delivery log (auto-generated, prevents duplicates)
├── digests/                 # Sample digest archive
├── .github/workflows/
│   └── daily-digest.yml     # GitHub Actions workflow triggered by cron-job.org
└── 运行.bat / 诊断.bat       # Windows double-click launchers
```

## FAQ

**Q: Why can't some sources fetch full text?**
A: Reuters, AP, and Bloomberg don't expose public RSS. The project uses Google News as a proxy. Their summaries still participate in scoring, but full text is marked "summary only."

**Q: Not receiving WeChat notifications?**
A: GitHub Actions runs on overseas servers; Server酱 occasionally drops packets from outside China. The project has built-in 3x retry + Telegram as a fallback channel.

**Q: How do I add more recipients?**
A: Server酱 supports multiple SendKeys comma-separated: `SERVERCHAN_SENDKEY=SCTyourkey,SCTfriendkey`

**Q: What if DeepSeek goes down?**
A: No fallback AI provider yet (planned). You'll receive a failure alert push.

**Q: Can I swap in a different AI model?**
A: Yes. Change the API endpoint and model name in `_call_deepseek_once()` in `digest/ai.py`. Any OpenAI-compatible API works (Gemini, Claude, GPT, etc.).

## License

This project is released under the [MIT License](LICENSE) — free to use, modify, and redistribute. Provided as-is; the author is not liable for any consequences of use.
