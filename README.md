# trmnl-news

A Reuters-first world + Melbourne news brief for a TRMNL X, run entirely on GitHub Actions.

**Screen:** 4 world stories, or 5 on a heavy news day, laid out by importance. The lead has a large headline and a three-sentence summary, the second story sits under it, and the rest run down a narrower right column. Size and grey tone step down with each story. The single most important Melbourne story sits in a grey tile at the foot of the right column. A script in the template scales the type so both columns fill their space: the lead headline keeps its size, and its summary absorbs any slack. Every story shows its source and age. A black Breaking tag marks major news from the last few hours, and a grey New tag marks stories that weren't on the previous screen. The header shows the date, the last update and the next scheduled refresh.

**Sources:** Reuters (world/business/markets) is the main source, with AP and BBC as a smaller cross-check. Melbourne news comes only from the public broadcasters, ABC and SBS. Reuters, AP and SBS come through Google News, since they have no usable RSS. To change sources, edit `WORLD_FEEDS` / `LOCAL_FEEDS` in `news.py`.

**Errors:** if a scheduled refresh fails, the screen shows the status, the reason, when it failed, when it will retry, and the last successful update. The next good refresh replaces it. Failed breaking-news checks only show in the Actions log, since the news on screen is still current.

## Schedule (Melbourne time)

| | Full refresh (`gpt-6.1-terra`) | Breaking-news checks (`gpt-6-luna`) |
|---|---|---|
| Mon–Fri | 7:00, then hourly 17:00–23:00 | every 10 min, 7:00–7:40 and 17:00–23:00 |
| Wed | 6:00 and 7:00, then hourly 17:00–23:00 | every 10 min, 6:00–7:40 and 17:00–23:00 |
| Sat–Sun | hourly 7:00–23:00 | every 10 min, 7:00–23:00 |

Nothing runs 23:00–7:00 (6:00 on Wednesdays), or 7:40–17:00 on weekdays.

**Breaking checks:** each check fetches the feeds, which costs nothing. If there are new headlines, the cheap model compares them with what's on screen. If it is at least 80% confident there's major breaking news, it triggers a full refresh with that story flagged. Breaking refreshes are capped at 6 a day.

**Missed runs:** GitHub sometimes starts scheduled jobs late or skips them. A missed refresh is done by the next run within 40 minutes.

## Setup

### 1. Create the TRMNL plugin
1. In TRMNL go to **Plugins → Private Plugin → Add new**.
2. Name it "News Brief", set **Strategy** to **Webhook**, and save.
3. Copy the **Webhook URL** shown on the plugin page.
4. Click **Edit Markup**, paste `trmnl/full.liquid` into the **Full** tab, and save. It draws its own full-screen layout, fonts and fitting script, so the preview only fills in once the first update has arrived.
5. Make it the only plugin in the device's **Playlist**.
6. In the device settings, set the **refresh rate** to 10 minutes so breaking updates show up promptly. Optionally turn on **sleep mode** from 23:00 to 7:00.

### 2. Add GitHub secrets
**Settings → Secrets and variables → Actions:**

| Secret | Value |
|---|---|
| `OPENAI_API_KEY` | your OpenAI API key |
| `TRMNL_WEBHOOK_URL` | the webhook URL from step 1 |

Optional **Variables** (same page, Variables tab):

| Variable | Default | |
|---|---|---|
| `OPENAI_MODEL` | `gpt-6.1-terra` | model that writes the brief |
| `CHECK_MODEL` | `gpt-6-luna` | cheap breaking-news checker |
| `MONTHLY_BUDGET` | `18` | USD; OpenAI calls stop for the month once tracked spend reaches this |
| `BREAKING_THRESHOLD` | `0.8` | checker confidence needed to trigger a refresh |
| `MAX_BREAKING_RUNS` | `6` | breaking-triggered refreshes per day |
| `MAX_BYTES` | `5000` | webhook payload cap; automatically retries at 2000 (with shorter summaries) if TRMNL rejects it |

### 3. Run it
Go to **Actions → News brief → Run workflow** to push a full brief now.

### 4. Trigger it from cron-job.org
GitHub's `schedule` event never fired for this repo, so [cron-job.org](https://cron-job.org) starts the workflow instead. `news.py` still decides from Melbourne time what each run does.

Create a fine-grained GitHub token for this repo only, with **Actions: Read and write**. Then create two cron-job.org jobs with these settings:

| Setting | Value |
|---|---|
| URL | `https://api.github.com/repos/scotej/trmnl-news/actions/workflows/news.yml/dispatches` |
| Method | `POST` |
| Header | `Authorization: Bearer <token>` |
| Header | `Accept: application/vnd.github+json` |
| Header | `Content-Type: application/json` |
| Body | `{"ref":"main","inputs":{"mode":"auto"}}` |
| Time zone | `Australia/Melbourne` |

Schedules: `*/10 6-7,17-23 * * 1-5` for weekdays and `*/10 7-23 * * 0,6` for weekends. When the token expires the screen stops updating, so replace it before then.

## Cost

- **Full refreshes:** about 320 a month at roughly 2–3¢ each, so about $7–10.
- **Breaking checks:** about 1,400 a month at under 0.1¢ each, so under $0.50. A check with no new headlines makes no API call.
- **Breaking refreshes:** usually $0–1, at most about $5 with the 6-a-day cap.

Expect about **$8–12 a month**. The script tracks spend from token usage and stops at `MONTHLY_BUDGET` ($18).

That tracking lives in the Actions cache, which can occasionally be evicted. For a hard backstop, also set a monthly budget on the OpenAI project that owns the key.

**GitHub Actions minutes:** about 2,070 jobs a month, each billed as at least a minute. That fits in GitHub Pro's 3,000 private-repo minutes (included in the Student Developer Pack); the free plan's 2,000 would run out late in the month.

## Local test

```sh
OPENAI_API_KEY=sk-... MODE=full python3 news.py   # prints the payload, doesn't push
```
