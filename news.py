#!/usr/bin/env python3
"""Reuters-first world + Melbourne news brief for a TRMNL display.

Start it every 10 minutes. Each run decides from the schedule what to do:

  full   at each scheduled refresh: the smart model picks and summarizes the top
         stories and the result is pushed to TRMNL.
  check  between refreshes: if any new headlines have appeared, a cheap model decides
         whether one is major breaking news not already on screen, and if it is
         confident, triggers a full run.
  idle   outside active hours: exit without fetching anything.

State (what's on screen, headlines already seen, this month's spend) is kept in
STATE_FILE between runs.

Claude credentials come from the environment. On GitHub Actions that is workload identity
federation (ANTHROPIC_FEDERATION_RULE_ID, ANTHROPIC_ORGANIZATION_ID and
ANTHROPIC_IDENTITY_TOKEN_FILE), so no API key is stored anywhere. Locally,
ANTHROPIC_API_KEY or an `ant auth login` profile works.

Environment:
  TRMNL_WEBHOOK_URL   plugin webhook URL; if unset, the payload is printed instead
  MODE                "full" to force a full run now (otherwise picked from the schedule)
  CLAUDE_MODEL        model that writes the brief, default: claude-opus-5-5
  CHECK_MODEL         cheap breaking-news model, default: claude-haiku-5-5
  MONTHLY_BUDGET      USD; stop calling Claude once this month's spend reaches it, default: 40
  BREAKING_THRESHOLD  confidence needed to trigger a breaking run, default: 0.8
  MAX_BREAKING_RUNS   breaking-triggered full runs allowed per day, default: 6
  MAX_BYTES           webhook payload cap, default: 5000 (falls back to 2000 if TRMNL rejects it)
  SCHEDULE            JSON, see EXAMPLE_SCHEDULE; when to refresh and check
  TIMEZONE            of the schedule, default: UTC
  STATE_FILE          default: state.json
"""

import functools
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

import anthropic

GOOGLE_NEWS = "https://news.google.com/rss"
US_EDITION = {"hl": "en-US", "gl": "US", "ceid": "US:en"}
AU_EDITION = {"hl": "en-AU", "gl": "AU", "ceid": "AU:en"}


def google_search(query, edition=US_EDITION):
    return f"{GOOGLE_NEWS}/search?" + urllib.parse.urlencode({"q": query, **edition})


# (outlet, url, max headlines). Feeds with the same outlet are merged.
# Reuters is the primary world source; AP and BBC are a smaller cross-check for importance
# and for breaking events Reuters hasn't covered yet. Reuters and AP have no public RSS, so
# they come through Google News; Reuters is limited to its news sections because the whole
# site is flooded with syndicated sports briefs.
WORLD_FEEDS = [
    ("Reuters", google_search("site:reuters.com/world OR site:reuters.com/business OR site:reuters.com/markets when:1d"), 60),
    ("AP", google_search("site:apnews.com when:1d"), 15),
    ("BBC", "https://feeds.bbci.co.uk/news/world/rss.xml", 15),
]
# Melbourne news from the public broadcasters only. ABC "Just In" catches national breaking
# news; SBS's own RSS feed is stale, so it comes through Google News.
LOCAL_FEEDS = [
    ("ABC", "https://www.abc.net.au/news/feed/51120/rss.xml", 25),
    ("ABC", google_search("site:abc.net.au (Melbourne OR Victoria) when:1d", AU_EDITION), 30),
    ("SBS", google_search("site:sbs.com.au (Melbourne OR Victoria) when:1d", AU_EDITION), 20),
]
# Drop anything older than this; Google News occasionally returns stale items.
MAX_AGE_HOURS = 36

# Character limits (headline, summary) per slot, sized so each layout fills the screen.
# The world list is 4 stories, or 5 on a heavy news day; the template lays them out
# differently, so the lower slots get different room. The lead gets a three-sentence summary.
WORLD_LIMITS = {
    4: [(75, 420), (75, 200), (60, 200), (60, 200)],
    5: [(75, 420), (75, 200), (55, 130), (55, 130), (55, 130)],
}
LOCAL_LIMITS = (60, 170)
LOCAL_COUNT = 1

# When to run, per weekday from Monday, in TIMEZONE: [refresh hours, [[check from, check until], ...]].
# This is an example; set your own in the SCHEDULE secret.
EXAMPLE_SCHEDULE = [[[8, 12, 18], [["08:00", "18:00"]]]] * 7


def load_schedule(text):
    days = json.loads(text) if text else EXAMPLE_SCHEDULE
    if len(days) != 7 or not all(hours for hours, _ in days):
        raise ValueError("SCHEDULE needs seven days with at least one refresh hour each")
    minute = lambda clock: tuple(int(part) for part in clock.split(":"))
    return [(sorted(hours), [(minute(start), minute(end)) for start, end in windows]) for hours, windows in days]


SCHEDULE = load_schedule(os.environ.get("SCHEDULE"))
# A trigger can arrive late or get dropped; a refresh missed by up to this much is
# still done by the next run.
CATCH_UP = timedelta(minutes=40)

# USD per 1M (input, output) tokens, for the monthly budget. Unknown models are
# assumed to cost FALLBACK_PRICE so the budget errs on the safe side.
PRICES = {"claude-opus-5-5": (4.00, 20.00), "claude-sonnet-5-5": (2.00, 10.00), "claude-haiku-5-5": (0.10, 0.50)}
FALLBACK_PRICE = (8.00, 40.00)
# Models that can hand a request they decline to another model instead of failing
# (a headline about a cyberattack can trip a safety filter). Haiku can't.
REFUSAL_FALLBACK = {"claude-opus-5-5", "claude-sonnet-5-5"}
USER_AGENT = "Mozilla/5.0 (trmnl-news)"

BRIEF_PROMPT = """You are the editor of a news brief shown on an e-ink screen to someone in Melbourne.
Each headline is tagged [outlet, age].

WORLD: pick the most important world news events. Pick 5 on a heavy news day, when there is
serious news such as a war escalating, a major attack or disaster, a mass-casualty event,
political upheaval or market turmoil. Otherwise pick 4. Reuters is the reader's primary source:
build the list from Reuters coverage, and use AP/BBC only to judge importance or to catch a
major breaking event Reuters hasn't covered yet. Strongly prioritize breaking and
fast-developing news from the last ~12 hours, then the biggest stories of the day. Skip minor,
lifestyle and sports items.

MELBOURNE: pick the single most important story for people living in Melbourne. Breaking
news first (emergencies, major crime, severe weather, transport disruption), then significant
Melbourne or Victorian news (state government and politics, economy, housing, health, schools).
Skip sports, celebrity, lifestyle, event listings, opinion and video-only items, and skip
national or world stories unless they directly affect Melbourne.
{hint}
For both lists merge headlines about the same event and order from most to least important.
For each story write a plain, neutral headline and exactly two sentences of summary: what
happened, then why it matters or what happens next. The lead world story (#1) gets three
sentences instead, adding context or what comes next; every sentence must be about that same
story, never padding from unrelated news. Write fluent, specific news prose that
draws on every related headline, and use most of each summary's limit (aim for 80-100% of
it): the screen is sized for that much text. Only use facts present in the headlines.
Keep within these character limits (headline / summary):
  World, if 4 stories: #1 75/420, #2 75/200, #3-#4 60/200
  World, if 5 stories: #1 75/420, #2 75/200, #3-#5 55/130
  Melbourne: 60/170

For each story also give "src": the outlet tag of the headline it is mainly based on (prefer
Reuters for world stories), "age": that headline's age in hours as a whole number, and "b": true
only for genuinely major news that broke in the last ~3 hours, and "n": true if the story is not
one of those on the previous screen (listed below), even if its wording has changed; when there is
no previous screen, "n" is always false.

Return JSON only, in this shape:
{{"world": [{{"h": "...", "s": "...", "src": "Reuters", "age": 2, "b": false, "n": true}}],
 "local": [{{"h": "...", "s": "...", "src": "ABC", "age": 1, "b": false, "n": false}}]}}

Previous screen:
{previous}

World headlines:
{world}

Melbourne headlines:
{local}"""

HINT = """
A breaking-news monitor flagged this story; include it if the headlines support it: {story}
"""

CHECK_PROMPT = """You monitor news feeds for a reader in Melbourne. Their screen currently shows:
{shown}

These headlines appeared since the last check (outlet, age):
{new}

Is any of the new headlines a MAJOR breaking news event that is not already on screen and is
important enough to update the screen for right now? That means things like a war starting or
escalating sharply, a major terror attack or mass-casualty event, a major natural disaster, a
head of state dying or resigning, a market crash, or a serious emergency in Melbourne/Victoria.
Routine news, follow-ups to stories already on screen, business deals, politics as usual,
sports and opinion do not count. Most checks should return false.

Return JSON only: {{"breaking": true or false, "confidence": 0.0 to 1.0, "story": "the headline, or empty"}}"""

# Structured outputs: Claude's reply is guaranteed to parse and match these.
STORY_SCHEMA = {
    "type": "object",
    "properties": {
        "h": {"type": "string"},
        "s": {"type": "string"},
        "src": {"type": "string"},
        "age": {"type": "integer"},
        "b": {"type": "boolean"},
        "n": {"type": "boolean"},
    },
    "required": ["h", "s", "src", "age", "b", "n"],
    "additionalProperties": False,
}
BRIEF_SCHEMA = {
    "type": "object",
    "properties": {"world": {"type": "array", "items": STORY_SCHEMA}, "local": {"type": "array", "items": STORY_SCHEMA}},
    "required": ["world", "local"],
    "additionalProperties": False,
}
CHECK_SCHEMA = {
    "type": "object",
    "properties": {"breaking": {"type": "boolean"}, "confidence": {"type": "number"}, "story": {"type": "string"}},
    "required": ["breaking", "confidence", "story"],
    "additionalProperties": False,
}


class BriefError(Exception):
    """A failure to show on the screen: a short status and the reason behind it."""

    def __init__(self, status, reason):
        super().__init__(f"{status}: {reason}")
        self.status, self.reason = status, reason


def http(url, data=None, headers=None, timeout=60):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def clock(dt, now):
    """'5:00 pm', or 'Sat 11:00 pm' when it isn't today."""
    time = dt.strftime("%-I:%M %p").lower()
    return time if dt.date() == now.date() else f"{dt:%a} {time}"


# --- schedule ---------------------------------------------------------------


def refresh_hours(day):
    return SCHEDULE[day.weekday()][0]


def due_refresh(now, last_full):
    """The scheduled refresh that should run now, or None."""
    for hour in reversed(refresh_hours(now)):
        slot = now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if slot <= now:
            if now - slot <= CATCH_UP and (last_full is None or last_full < slot):
                return slot
            return None
    return None


def next_refresh(now):
    """The first scheduled refresh after now."""
    for days in range(8):
        day = now + timedelta(days=days)
        for hour in refresh_hours(day):
            slot = day.replace(hour=hour, minute=0, second=0, microsecond=0)
            if slot > now:
                return slot
    return None


def next_try(now):
    """When a failed scheduled refresh will next be retried."""
    slot = due_refresh(now, None)
    tick = now.replace(second=0, microsecond=0) + timedelta(minutes=10 - now.minute % 10)
    if slot and tick - slot <= CATCH_UP:
        return tick
    return next_refresh(now)


def in_check_window(now):
    windows = SCHEDULE[now.weekday()][1]
    t = (now.hour, now.minute)
    return any(start <= t < end for start, end in windows)


# --- state ------------------------------------------------------------------


def load_state(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(path, state):
    with open(path, "w") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


# --- feeds ------------------------------------------------------------------


def fetch_headlines(url, limit):
    """Return [(title, age_hours)] for recent items, newest first."""
    now = datetime.now(timezone.utc)
    root = ET.fromstring(http(url))
    items, seen = [], set()
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        source = (item.findtext("source") or "").strip()
        # Google News appends " - Outlet" to every title.
        if source and title.endswith(f" - {source}"):
            title = title[: -len(f" - {source}")]
        try:
            age = (now - parsedate_to_datetime(item.findtext("pubDate"))).total_seconds() / 3600
        except (TypeError, ValueError):
            continue
        if title and title not in seen and age <= MAX_AGE_HOURS:
            seen.add(title)
            items.append((title, max(age, 0)))
    items.sort(key=lambda i: i[1])
    return items[:limit]


def fetch_all(feeds, errors=None):
    """Fetch each feed into {outlet: [(title, age)]}, skipping (with a warning) any that fail."""
    results = {}
    for outlet, url, limit in feeds:
        try:
            items = fetch_headlines(url, limit)
        except Exception as e:
            print(f"warning: {outlet} feed failed: {e}", file=sys.stderr)
            if errors is not None:
                errors.append(f"{outlet}: {e}")
            continue
        merged = dict(results.get(outlet, []))
        for title, age in items:
            merged.setdefault(title, age)
        results[outlet] = sorted(merged.items(), key=lambda i: i[1])
        print(f"{outlet}: {len(items)} headlines", file=sys.stderr)
    return results


def format_headlines(feeds):
    return "\n".join(f"[{outlet}, {age:.0f}h ago] {title}" for outlet, items in feeds.items() for title, age in items)


# --- Claude -----------------------------------------------------------------


@functools.cache
def claude():
    """One client per run, so a breaking run's two calls share one federated sign-in."""
    # Two attempts of at most 2 minutes each fit inside the job's 5-minute limit, so a
    # stuck request still ends with the error screen rather than a killed job.
    return anthropic.Anthropic(timeout=120, max_retries=1)


def chat_json(prompt, model, max_tokens, schema, effort):
    """Send one prompt, return (parsed JSON reply, cost in USD)."""
    request = {
        "model": model,
        "max_tokens": max_tokens,
        "output_config": {"effort": effort, "format": {"type": "json_schema", "schema": schema}},
        "messages": [{"role": "user", "content": prompt}],
    }
    try:
        if model in REFUSAL_FALLBACK:
            response = claude().beta.messages.create(**request, betas=["server-side-fallback-2026-07-01"], fallbacks="default")
        else:
            response = claude().messages.create(**request)
    except anthropic.APIStatusError as e:
        error = e.body.get("error") if isinstance(e.body, dict) else None
        message = error.get("message") if isinstance(error, dict) else None
        raise BriefError("Claude request failed", f"{e.status_code}: {message or e.message}") from e
    except anthropic.APIConnectionError as e:
        raise BriefError("Claude unreachable", str(e)) from e
    except anthropic.AnthropicError as e:
        # Credential problems, e.g. the federation rule rejecting this run's identity token.
        raise BriefError("Claude sign-in failed", str(e)) from e
    # A declined request may be answered by a fallback model; bill at whichever ran.
    tokens_in, tokens_out = response.usage.input_tokens, response.usage.output_tokens
    price_in, price_out = PRICES.get(response.model) or PRICES.get(model, FALLBACK_PRICE)
    cost = (tokens_in * price_in + tokens_out * price_out) / 1e6
    print(f"{response.model}: {tokens_in} in, {tokens_out} out, ${cost:.4f}", file=sys.stderr)
    if response.stop_reason == "end_turn":
        try:
            return json.loads(next(b.text for b in response.content if b.type == "text")), cost
        except (StopIteration, ValueError):
            pass
    raise BriefError(
        "Unexpected response from the model",
        f"{response.model} didn't return valid JSON (stop reason: {response.stop_reason}).",
    )


# --- payload ----------------------------------------------------------------


def clip(text, length):
    """Shorten to at most length characters, at a word boundary."""
    text = " ".join(str(text).split())
    if len(text) <= length:
        return text
    cut = text[: length - 1]
    if " " in cut:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip(" ,;:-–—") + "…"


def story(s, limits):
    try:
        age = max(1, round(float(s.get("age") or 0)))
    except (TypeError, ValueError):
        age = 1
    return {
        "h": clip(s.get("h", ""), limits[0]),
        # The template's fit script absorbs a little overflow, so only clip well past the target.
        "s": clip(s.get("s", ""), int(limits[1] * 1.15)),
        "src": clip(s.get("src") or "", 12),
        "age": f"{age}h",
        "b": bool(s.get("b")),
        # Breaking already marks a story as fresh, so it doesn't also get New.
        "n": bool(s.get("n")) and not s.get("b"),
    }


def build_payload(world, local, now, max_bytes):
    world = world[:5]
    if len(world) < 4:
        print(f"warning: model returned {len(world)} world stories", file=sys.stderr)
    limits = WORLD_LIMITS[5 if len(world) == 5 else 4]
    world = [story(s, lim) for s, lim in zip(world, limits)]
    local = [story(s, LOCAL_LIMITS) for s in local[:LOCAL_COUNT]]
    upcoming = next_refresh(now)

    def payload():
        return {
            "merge_variables": {
                "date": now.strftime("%A %-d %B"),
                "updated": clock(now, now),
                "next": clock(upcoming, now) if upcoming else "",
                "world": world,
                "local": local,
                "error": None,
            }
        }

    # TRMNL rejects oversized webhook bodies; shorten summaries, then drop stories.
    while len(json.dumps(payload(), ensure_ascii=False).encode()) > max_bytes:
        stories = world + local
        longest = max(stories, key=lambda s: len(s["s"]))
        if len(longest["s"]) > 70:
            longest["s"] = clip(longest["s"], len(longest["s"]) - 20)
        elif len(world) > 4:
            world.pop()
        elif len(local) > 1:
            local.pop()
        else:
            break
    return payload()


def send(webhook, payload):
    body = json.dumps(payload, ensure_ascii=False).encode()
    print(f"Payload: {len(body)} bytes", file=sys.stderr)
    if not webhook:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    http(webhook, data=body, headers={"Content-Type": "application/json"})
    print("Pushed to TRMNL", file=sys.stderr)


def push(webhook, world, local, now, max_bytes):
    payload = build_payload(world, local, now, max_bytes)
    try:
        send(webhook, payload)
    except urllib.error.HTTPError as e:
        # 422 is TRMNL's "payload too large" (among others); retry at the older 2 KB limit.
        if e.code != 422 or max_bytes <= 2000:
            raise
        print(f"TRMNL rejected the payload ({e.read().decode(errors='replace')}); retrying at 2000", file=sys.stderr)
        return push(webhook, world, local, now, 2000)
    return payload


def push_error(webhook, error, now, retry, last_ok):
    """Replace the screen with the error. Failing to push it is only logged."""
    payload = {
        "merge_variables": {
            "date": now.strftime("%A %-d %B"),
            "error": {
                "status": clip(error.status, 60),
                "reason": clip(error.reason, 300),
                "at": clock(now, now),
                "retry": clock(retry, now) if retry else "",
                "last": clock(last_ok, now) if last_ok else "",
            },
        }
    }
    try:
        send(webhook, payload)
    except Exception as e:
        print(f"Couldn't push the error screen either: {e}", file=sys.stderr)


# --- runs -------------------------------------------------------------------


def full_run(world, local, hint, model, webhook, now, max_bytes, state):
    prompt = BRIEF_PROMPT.format(
        hint=HINT.format(story=hint) if hint else "",
        world=format_headlines(world),
        local=format_headlines(local) or "(none)",
        previous="\n".join(state.get("shown") or []) or "(none)",
    )
    result, cost = chat_json(prompt, model, 16000, BRIEF_SCHEMA, "medium")
    state["spend"] += cost
    world_stories = result.get("world") or []
    if not isinstance(world_stories, list) or len(world_stories) < 3:
        raise BriefError("Unexpected response from the model", f"Expected 4–5 world stories, got {len(world_stories)}.")
    try:
        payload = push(webhook, world_stories, result.get("local") or [], now, max_bytes)
    except urllib.error.HTTPError as e:
        raise BriefError("TRMNL rejected the update", f"{e.code}: {e.read().decode(errors='replace')[:200]}") from e
    except urllib.error.URLError as e:
        raise BriefError("TRMNL unreachable", str(e.reason)) from e
    mv = payload["merge_variables"]
    state["last_full"] = state["last_ok"] = now.isoformat()
    state["shown"] = [s["h"] for s in mv["world"] + mv["local"]]


def breaking_check(new, model, threshold, state):
    """Return the breaking story's headline if the cheap model is confident, else None."""
    prompt = CHECK_PROMPT.format(
        shown="\n".join(f"- {h}" for h in state.get("shown", [])) or "(nothing yet)",
        new=format_headlines(new),
    )
    result, cost = chat_json(prompt, model, 4000, CHECK_SCHEMA, "low")
    state["spend"] += cost
    confidence = float(result.get("confidence") or 0)
    print(f"Breaking check: {result.get('breaking')} ({confidence:.2f}) {result.get('story', '')}", file=sys.stderr)
    if result.get("breaking") and confidence >= threshold:
        return result.get("story") or "unspecified"
    return None


def main():
    model = os.environ.get("CLAUDE_MODEL") or "claude-opus-5-5"
    check_model = os.environ.get("CHECK_MODEL") or "claude-haiku-5-5"
    budget = float(os.environ.get("MONTHLY_BUDGET") or "40")
    threshold = float(os.environ.get("BREAKING_THRESHOLD") or "0.8")
    max_breaking = int(os.environ.get("MAX_BREAKING_RUNS") or "6")
    max_bytes = int(os.environ.get("MAX_BYTES") or "5000")
    tz = os.environ.get("TIMEZONE") or "UTC"
    state_file = os.environ.get("STATE_FILE") or "state.json"
    webhook = os.environ.get("TRMNL_WEBHOOK_URL")

    now = datetime.now(ZoneInfo(tz))
    state = load_state(state_file)
    if state.get("month") != now.strftime("%Y-%m"):
        state.update(month=now.strftime("%Y-%m"), spend=0.0)
    if state.get("breaking_day") != now.date().isoformat():
        state.update(breaking_day=now.date().isoformat(), breaking_runs=0)
    last_full = datetime.fromisoformat(state["last_full"]) if state.get("last_full") else None

    last_ok = datetime.fromisoformat(state["last_ok"]) if state.get("last_ok") else None

    mode = os.environ.get("MODE")
    if mode != "full":
        if due_refresh(now, last_full) or (last_full is None and in_check_window(now)):
            mode = "full"
        elif in_check_window(now):
            mode = "check"
        else:
            print("Nothing to do now", file=sys.stderr)
            return
    print(f"{mode} run, ${state['spend']:.2f} spent this month", file=sys.stderr)

    try:
        if state["spend"] >= budget:
            print(f"Monthly budget of ${budget:.2f} reached, skipping", file=sys.stderr)
            if mode == "full":
                # Show it once per scheduled refresh rather than retrying every 10 minutes.
                state["last_full"] = now.isoformat()
                next_month = (now.replace(day=1) + timedelta(days=32)).replace(day=1, minute=0, second=0, microsecond=0)
                error = BriefError(
                    "Paused: monthly budget reached",
                    f"${state['spend']:.2f} of ${budget:.2f} spent in {now:%B}. Refreshes resume on 1 {next_month:%B}.",
                )
                push_error(webhook, error, now, next_month.replace(hour=refresh_hours(next_month)[0]), last_ok)
            return

        try:
            feed_errors = []
            world = fetch_all(WORLD_FEEDS, feed_errors)
            if not any(world.values()):
                raise BriefError("News feeds unreachable", "; ".join(feed_errors) or "Reuters, AP and BBC returned no headlines.")
            local = fetch_all(LOCAL_FEEDS)
            titles = [t for feeds in (world, local) for items in feeds.values() for t, _ in items]

            hint = None
            if mode == "check":
                seen = set(state.get("seen", []))
                new = {outlet: [(t, a) for t, a in items if t not in seen] for feeds in (world, local) for outlet, items in feeds.items()}
                new = {outlet: items for outlet, items in new.items() if items}
                state["seen"] = titles
                if not new:
                    print("No new headlines", file=sys.stderr)
                    return
                print(f"{sum(map(len, new.values()))} new headlines", file=sys.stderr)
                hint = breaking_check(new, check_model, threshold, state)
                if not hint:
                    return
                if state["breaking_runs"] >= max_breaking:
                    print(f"Breaking: {hint}, but already did {max_breaking} breaking runs today", file=sys.stderr)
                    return
                state["breaking_runs"] += 1
                print(f"Breaking: {hint}; running full brief", file=sys.stderr)

            full_run(world, local, hint, model, webhook, now, max_bytes, state)
            state["seen"] = titles
        except Exception as e:
            error = e if isinstance(e, BriefError) else BriefError("Refresh failed", f"{type(e).__name__}: {e}")
            print(f"Error: {error}", file=sys.stderr)
            # Between scheduled refreshes the news on screen is still good, so a failed check
            # or breaking update is only logged; the next scheduled refresh will surface it.
            if mode == "full":
                push_error(webhook, error, now, next_try(now), last_ok)
                sys.exit(1)
    finally:
        save_state(state_file, state)


if __name__ == "__main__":
    main()
