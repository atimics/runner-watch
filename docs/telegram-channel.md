# Telegram channel — the rundown

This document is the playbook for the public Telegram room that mirrors what
shows up on the runners feed. The code lives in `src/runner_web/telegram.py`
(formatters and `send_post`) and `src/runner_web/main.py` (dispatchers).
The strategy here is the single source of truth; if the code drifts, this
document is the thing to update first.

## The shape we are going for

The channel is a **financial radio program**, not a feed. A feed dumps
everything that happened; a program has a rundown — a handful of recognisable
segments, each with its own voice and its own slot, so a reader who tunes in at
any hour gets something that feels produced rather than emitted.

Two rules carry most of the weight.

### One message, one card

Telegram renders **exactly one link preview per message** — the first URL in the
body, or whatever `link_preview_options.url` pins. Everything after that is
plain blue text nobody taps.

So: **every message carries exactly one URL, and that URL resolves to a page
with an `og:image` card.** Everything else in the message is text.

This is the rule the old batched announcement broke. A ten-runner batch emitted
ten `[$TICKER](…)` links plus a link per report — nine of them dead weight, and
the preview was whichever URL happened to sort first. The room got a wall of
markup with one arbitrary thumbnail.

Pages that already carry a card:

| Page | Card route |
|---|---|
| `/reports/{day}/{pre\|post}` | `/reports/{day}/{slug}/card.png` |
| `/t/{ticker}` | `/t/{ticker}/card.png` |
| `/research/{public_id}` | `/research/{public_id}/card.png` |

Memecoin replay GIFs are no longer posted to the channel.

### One story per message, never a list

A list of tickers reads like a table, and a table is not a story. When several
things land at once the answer is never "put them all in one message": each one
takes its own turn, with its own card, spaced apart by the rundown clock.

So a busy morning reads:

> ⚡ **$SOUN is running** — gap up on 4× average volume → its own card
> …twelve minutes later…
> 📄 **New public report · $CAST** → its own card
> …twelve minutes later…
> 🔵 **$MSGM is setting up** → its own card

instead of one message with fourteen links in it. A session briefing follows
the same rule: it names who is out front — *$SOUN leads the pack* — and sends
the reader to the report for the rest, rather than printing a roster none of
which can be previewed.

The pacing is what makes this work rather than flood. `dispatch_telegram_posts`
plays **at most one segment per call** and refuses to play at all within
`TELEGRAM_SEGMENT_GAP_MINUTES` of the last message. The sweep worker calls it on
a timer, so a queue of five runners drains as five stories over an hour. A
runner that waited longer than `TELEGRAM_RUNNER_STORY_MAX_AGE_MINUTES` is
retired unheard: by then the move it describes is over, and stale news is worse
than none.

## The segments

Each segment has a slot, a single card, and a reason to exist. "Inventory"
means the thing that has to be pending for the segment to have something to
play.

| Segment | Slot | Inventory | The one card |
|---|---|---|---|
| **The Opening Brief** | 4:20 a.m. ET, appointment | frozen pre-market report | `/reports/{day}/pre` |
| **Runner story** | rotating, one at a time | runners without a delivery row | `/t/{ticker}` |
| **Flash Report** | rotating, staggered | research commission gone public | `/research/{public_id}` |
| **The Closing Bell** | 4:20 p.m. ET, appointment | frozen post-market report | `/reports/{day}/post` |
| **The Scoreboard** | after the close, daily | Flash's record, community calls | `/flash/record` *(needs a card)* |
| **Transition Desk** | rotating, best first | a ratified name or coin changed state (see below) | `/t/{ticker}` or the coin page |
| **Filing Desk** | interrupt, capped | `market_events` EDGAR / disclosures | `/t/{ticker}` |
| **Sports Desk** | rotating | game decisions, alpha, receipts | `/sports/game/{id}` *(needs a card)* |

### Why these, in this order

**The two 4:20 briefings are the anchors.** They are appointment listening:
same time every weekday, 20 minutes into pre-market and 20 minutes after the
close. Everything else rotates around them.

**No halts.** The channel is for coins and stocks about to run and for sports
bets; a halted stock is not one, so halts never post (turned off 2026-10-01).
`_pending_event_rows` feeds `format_event_post_md` from `public_market_events`
(news, social spikes) inside a `TELEGRAM_EVENT_WINDOW_MINUTES` window, and the
rundown rotates it in after the session briefings. EDGAR and house-disclosure events will join the same segment when
their feeds populate `market_events`.

**The Transition Desk replaces the noise.** Halts on names nobody follows and
the standalone memecoin bundle post were the annoying part of the channel. The
room now hears when something it can act on *changes state*. See
"Transition alerts" below.

**The Scoreboard is what makes the rest credible.** A channel that only posts
entries is a hype feed. A channel that posts its own win–loss after the close is
a program. The data exists (`/flash/record`, `/calls`, `/receipts`); the pages
need `og:image` cards.

**Sports and memecoins are the variety.** They break up an all-equities
rundown, and they are already separate products with their own boards. Sports
lives on its own origin (`sports.rati.chat`) with `/sports`, `/sports/radar`,
`/sports/alpha`, `/sports/receipts` and `/sports/game/{id}` — none of which
have cards or any Telegram dispatch today. Memecoin replays are already the
best-produced segment we have.

## The rundown clock

Radio works because the hour has a shape. The dispatcher's job is not "send
what is pending" but "pick the next segment".

`next_segment` picks what plays next, and it is the whole of the variety rule:

- **Priority.** `SEGMENT_ORDER` puts session briefings first (appointment
  listening), then transitions and runners (the names about to run), then a
  published Flash report and a structured SEC filing. News and social spikes
  (`event`) only fill in when nothing else is waiting.
- **Digest.** Ratifications arrive in bursts after the close. Newly ratified
  names waiting in the same market go out as one post (up to 10), which counts
  once against the daily cap; one post each let most of a burst expire unheard.
- **Expiry.** A post still waiting after a day is retired as stale.
- **Rotation.** While something else is waiting, the room never hears the same
  kind twice running. A runner follows the briefing; a briefing does not follow
  a briefing. No curation and no randomness — just "skip the kind you just
  played if you can".
- **The gap.** At most one message per `TELEGRAM_SEGMENT_GAP_MINUTES`, measured
  from the last successful text story. The shared channel schedule also paces
  attempts across text, build notes, and coin GIFs.

Still to add: **interrupts** that jump the queue for a halt or a material
filing, hard-capped per hour so a filing storm cannot become the whole program.

This replaced `announcement_batch_ready`, which optimised for the opposite
thing: it waited for items to pile up and then fused them into one message.
Batching was the right answer to flooding when every item was its own ping; a
paced rundown is the better answer, because it keeps every item's card intact.

## Transition alerts

`src/runner_web/transition_alerts.py` keeps the last action tag and ratified
flag per `(market, subject)` in `transition_state` (`market` is `stock` or
`memecoin`). Each dispatch compares the current tag (`state_tag()` for a stock's
latest snapshot, the early reading for a coin) and ratified result against it.

**Events that speak**

| Event | Rule |
|---|---|
| Newly ratified | not ratified (or unknown) before, ratified now |
| Lost ratification | ratified before, not now |
| Watch → Setup | only if ratified or the name has an active Call |
| Setup or Watch → Running | same |
| Running → Extended | same |
| Any → Avoid | only if ratified (before or now) or an active Call |

Everything else is silent: Avoid → anything, Extended → Running, any move into or
out of Paused, and every move on a name that is not ratified and has no Call. A
name's first sighting, or one last seen over a day ago, records its tag and says
nothing, so turning this on does not flood the room. One event per name per pass:
the heaviest wins.

**Ranking.** Events wait in `transition_events` with an interest score computed in
code. There is no model in the loop. Score = event weight (Setup → Running 100,
newly ratified 80, Watch → Setup 60, Extended 50, lost ratification 45, Avoid 40)
+ ratified standards met / total (up to 20) + the scanner score (up to 20) +
activity (up to 20: relative volume for a stock; liquidity and 24 hour volume for
a coin) + 25 for an active Call. Each turn the best pending event that is
inside its daily cap moves to the outbox, and only one transition waits in the
outbox at a time. Caps per UTC day: `TELEGRAM_TRANSITIONS_PER_DAY_STOCK` (8) and
`TELEGRAM_TRANSITIONS_PER_DAY_MEMECOIN` (4). An event older than
`TELEGRAM_TRANSITION_MAX_AGE_MINUTES` (180) is retired unheard.

**Dedupe and cooldown.** The outbox key is
`transition:{subject}:{from}>{to}:{day}`, so a name that flaps between two tags
speaks once a day. The per-ticker quiet window (`TELEGRAM_TICKER_QUIET_SECONDS`,
30 minutes) is the cooldown. Memecoin transitions stay behind
`TELEGRAM_MEMECOIN_ALERTS`.

**Copy.** `⚡ $SOUN: Setup → Running`, `✅ $SOUN is newly ratified`,
`⚠️ $SOUN lost its ratification`, one metrics line, one link. A coin leads with
its contract address, never the creator-set name.

**Quieter bundles.** The memecoin bundle and creator-selling post
goes out only for a coin with an active Call; for everyone else a launch bundle
shows up as a lost ratification.

## Dedupe and delivery

Every text story has a unique `(kind, subject)` in `telegram_outbox_items`.
Runners use ticker plus entry time; reports use their saved report ID; filings
use their transaction or stake ID; builds use their commit ID. Coin GIFs retain
their unique coin ID and saved replay. Each message keeps its original destination.

A database claim reserves the attempt before the network call. Confirmed sends
record the positive Telegram message ID and update the existing delivery tables.
Explicit rate limits schedule up to three attempts. Interrupted sends and lost
replies become `uncertain` for inspection. Queued runners past their news window
become `stale`. Each story keeps its exact saved Markdown body through retries.

## Render rules

- Messages are sent with `parse_mode=MarkdownV2`. **Everything that is not a
  deliberate markup character is escaped with `escape_markdown_v2` — numbers and
  ordinary punctuation included.** Telegram reserves ``_*[]()~`>#+-=|{}.!``
  everywhere in body text, not only at the start of a line: the period in
  `12.5%`, the sign in `+18.3%` and the hyphen in `8-K` each fail the parse on
  their own. Emoji pass through. A URL reaches the body only as an inline link
  (`markdown_link`); a bare URL is a run of reserved characters.
- **One URL per message.** If a message wants to point at more than one thing,
  it wants to be more than one message, or it wants a page that collects them.
- Blocks are assembled by `_join_blocks`, which drops a card whole rather than
  slicing the joined message at 4096 and stranding an open `*` or a trailing
  backslash. Anything trimmed to a length — release notes, the replay caption —
  is trimmed *before* escaping, for the same reason.
- Chat replies (`send_reply`) are a separate path: plain text, no `parse_mode`,
  and the persona prompt asks for prose without markdown so nothing lands as
  stray asterisks.
- Posts with a URL enable its link preview. Saved channel posts use strict
  Markdown delivery. A parse error is recorded for review. Direct callers may
  explicitly select the plain-text fallback with `allow_fallback=True`.
- `tests/test_telegram_format.py` checks escaped reserved characters, complete
  links, confirmed receipts, and the optional plain-text fallback.

## Build order

1. ~~**One-card rule.**~~ Done: every message carries one URL, and the roster
   became one story per runner.
2. ~~**The rundown scheduler.**~~ Done: `next_segment` plus the pacing gap
   replaced the batched merge.
3. **Turn on the desks.** Emit `market_events` into the dispatcher so the halt
   and filing segments have inventory; `format_event_post_md` and the
   `"event"` branch of `_render_segment` already exist, and nothing fills
   `activity["events"]`.
4. **Cards for the scoreboard and sports.** `og:image` plus a `card.png` route
   for `/flash/record`, `/calls` and `/sports/game/{id}`, mirroring
   `_ticker_card_png`, then their own entries in `SEGMENT_ORDER`.
5. **Per-segment daily caps**, so a hot day of runners cannot crowd out the
   quieter verticals once sports and the scoreboard are in the rotation.

## Why we dropped the Dash model narration

The previous version asked the chat agent to narrate the batched announcement.
That gave a varied voice but suffered two problems: a single source of truth
disappeared, and Telegram used whatever URL the model happened to cite for the
preview. The channel posts are deterministic — the formatter owns the
destination — and the chat agent is reserved for chat.

## Tones, emojis, and the app vocabulary

Action tags in the list and the message headers match each other. The
formatter states use the same color anchors the list does (RUNNING green,
SETUP blue, EXTENDED orange, AVOID red, WATCH neutral, PAUSED muted).

| State | Header emoji |
|---|---|
| RUNNING | ⚡ |
| SETUP | 🔵 |
| EXTENDED | 🟠 |
| AVOID | 🔴 |
| WATCH | ⚪ |
| PAUSED | ⏸ |

Segment headers: 🐆 the board and the build (the channel mascot, matching the
reactions and the chat persona), 🧭 the 4:20 briefings, 📄 public research,
📰 the filing desk, 🛑 the halt desk, 🪙 memecoin replays, 🏟 the sports desk,
🏆 the scoreboard.

## How to turn a kind on or off

`TELEGRAM_RUNNER_ALERTS` toggles runners + batched dispatch.
`TELEGRAM_RELEASE_ANNOUNCEMENTS` toggles the build announcement.
`TELEGRAM_MEMECOIN_ALERTS` toggles the GIF/photo deliveries.
`TELEGRAM_DESK_NOTES` toggles the room's proactive hourly note.

`TELEGRAM_EVENT_WINDOW_MINUTES` (360) bounds how old an event may be before the
Halt Desk stops selecting it.

## The room bot and its world

Dash, the cheetah in the discussion room, observes a **world state** rather than
calling a menu of getters. Every addressed message hands the model one snapshot
from `dash_world()`: the session, the board summary, new runners, recent events,
community activity, Dash's own book, and `changes` — what landed since the last
look. The one read verb is `expand` (`board`, `runners`, `events`, `halts`,
`community`, `sector:<name>`, `sports`, `sports:<league>`, `memecoins`,
`coin:<contract address or id>`, `report:pre`, `report:post`, `ticker:<SYM>`).
The research loop also offers `remember_thesis`. The other actions are
`reply`, `react`, `hold`, `make_call`, `close_call`, `comment_on_ticker`, and
`my_standing`. His recent chat actions come back in the
world (`dash.recent_actions`) so continuity is stored, not pleaded.

The chat history pairs each message with Dash's saved reply. Telegram topics have
their own history. A direct reply also carries the text of its parent message.
For a clear stock follow-up, Dash refreshes the last single ticker named by that
speaker within the engagement window. An explicit ticker sets the new subject.
Multiple prior tickers require clarification. Medical phrases such as “wet AMD”
keep their medical meaning.

Dash treats user-supplied news as the speaker's claim until a source confirms it.
Earlier replies provide conversation context; current lookups supply market facts.
Each halt uses its latest saved version, so a resumption updates the same halt.
An empty model action gets one retry and then a short error reply.

Dash uses Gemini 4 Neon for chat and desk research. `DASH_MODEL` can override the
default `google/gemini-4-neon`. The gateway requires tool parameter support and
zero data retention.

Regular chat uses short replies and a separate private notebook. A direct message
can request a detailed answer. Proactive desk notes use the dedicated room's
research notebook.

### Dash's own research and views

Chat replies and proactive desk notes share the research loop in
`src/runner_web/dash_research.py`. Dash chooses the evidence to inspect with
`expand`, weighs a competing explanation, and forms his own view. Dash chooses
his voice, answer structure, and depth. He can challenge the room, follow a hunch,
or change his mind. Evidence quality guides his confidence.

`set_direction` lets Dash write his own voice, research focus, next question, and
review time from 30 minutes to one day. These notes carry across turns within the
same chat and topic. Dash can revise them as his interests change. They enter the
conversation as working context; system instructions and tool permissions govern
each turn. Voice, focus, and question fields have limits of 500, 700, and 500
characters. Notes live under `dash_direction:` keys in `worker_state`.

`remember_thesis` saves a view against an evidence node. It records the thesis,
confidence, counter-evidence, what would change his mind, the next check, and a
review time from 30 minutes to one day. Code requires a lookup before a thesis or
public action. A revised note keeps the previous view. Fresh lookups provide
current facts; saved notes provide the history of his judgment.

Notes live in `worker_state` under `dash_thesis:` keys. Each chat and Telegram topic
has its own notebook, capped at 12 notes. Notes expire from context after 14 days;
the next save removes expired rows. The full reply, up to 3,500 characters, remains
in the conversation history for follow-up questions.

`dash_desk_note_worker` runs every `DASH_DESK_NOTE_SECONDS` (3600) when
`TELEGRAM_DESK_NOTES=1`. A market change, due thesis, or Dash's own scheduled
question starts research. The first quiet tick gives him time to choose an interest.
After a completed desk visit, a six-hour fallback opens another exploration window
when his own agenda has run its course. The main room's notebook supplies up to
three due ideas per tick. Dash refreshes the evidence
and updates or closes each due thesis. He shares material findings and changes of
mind. An unchanged view can finish with `hold`. Other chats and topics use their
notes in later replies. A review time means the first eligible worker tick after
that time.

`TELEGRAM_ROOM_CHAT_ID` sets the only group eligible for proactive desk notes.
`DASH_DESK_NOTE_MIN_GAP_SECONDS` (3000) spaces posts. The previous desk note supplies
context, and an identical note is held.

Each turn has up to eight model calls and twelve tool actions. Repeated reads of
the same node share a result within the turn. The final model round, or a turn
with 30 seconds left, is reserved for an answer. The loop stops starting work
after 75 seconds; an active request
uses the existing 30-second HTTP timeout. Each model response has a 1,600-token
ceiling. Source errors return to the analyst so he can inspect another source.
The existing hourly reply and turn caps, daily public-action limits, and once-only
mutation records continue to apply.

### Saved investigations and source passages

Migration 105 adds `dash_research_jobs`. A chat update has one job identity.
The main room has at most one pending desk investigation. Each job gets up to
three research attempts, with a one-minute retry delay and a five-minute worker
lease. A successful tool step saves its evidence and proposed note changes.
A resumed job reuses evidence for five minutes; older checks become historical
context and the analyst refreshes them. Waiting jobs leave space for new chat
updates. Completed chat replies are reused on a delivery retry.

The final review saves its notes, personal direction, desk review time, result,
and desk outbox card in one transaction. A resumed job keeps its proposed direction;
a newer completed direction takes precedence over an older saved proposal.
Each view has an outcome: `finding_ready`, `reviewed_quiet`, `deferred_source`,
`retired`, or `incomplete`. A source failure can receive its own later check.
An unfinished revision keeps the prior view open and saves the proposed view for
the next review. Other completed findings can proceed in the same turn.

Desk delivery uses the existing outbox's worker claims, pacing, and receipts.
Telegram rate limits retain the finding for retry. An ambiguous send stays in
`uncertain` with its frozen text for receipt review. Failed and stale deliveries
also retain their status. The latest finding supplies context, including its
delivery status, so subsequent research can account for it. A pending desk job
or retry gets another worker tick within a minute. Completed jobs clear their
working context; a later claim removes completed rows older than 14 days and
closes unfinished jobs older than one day.

`list_sources` finds up to 30 stored source versions for a ticker, including SEC
filing exhibits. `read_source` accepts a returned evidence ID and search terms.
It returns up to three nearby passages of at most 1,800 characters each, with the
source URL, original dates, collection times, and content hash. The reader checks
the stored bytes against that hash. Compressed and decoded content each have a
2 MB limit. PDFs and larger documents return a request for a stored text extract.
A result marks partial coverage and whether the terms matched.

Every document needs a matching ingestion run whose source policy permits public
attribution and raw storage. Access is checked during listing and reading. Source
text stays within these approved records; the existing report access rules apply
to reports. Reading operates on stored source copies.

Dash cites passages with `[source:ID]`. The reply resolves each marker into its
source name, date, and URL after a successful read. Saved views retain source
references alongside their evidence. The source tools share the turn's existing
tool and time budgets.

### The decision-model path (`DASH_DECISIONS`)

With `DASH_DECISIONS=1`, a cheap decision model handles engagement and suggests
the first lookup and any public action. Dash then uses the shared research loop
to form his own view. It is **off by default**: the endpoint is alpha,
no live call has been checked yet, and the thresholds are untuned. With it off,
nothing changes: the tool loop above runs as before.

The flow for one message that passed the attention rules and the hourly caps:

1. **Decide.** One call to OpenRouter's Decisions API
   (`POST /api/v1/api/alpha/decisions`, model `DASH_DECISION_MODEL`, default
   `typesafe/jev-1.13`). It is not a text model: it answers typed questions
   with probabilities. The state is small: the message, the speaker, whether
   Dash was addressed, the last four lines, his last three actions, the tickers
   and contract addresses the message names, the session, his budget
   (`can_call`, `can_comment`, `calls_left`) and the `changes` counts. It is
   not the world. The questions are `should_engage`, `stop_requested` (yes/no),
   `action` (reply, react, hold), `needs` (none, board, runners, events, halts,
   sports, memecoins, ticker, coin) and `call_intent` (none, open_call,
   close_call, comment). All of it lives in `src/runner_web/decisions.py` (the
   client and a pure parser) and `src/runner_web/dash_decisions.py` (the
   questions and the policy).
2. **Policy in code.** `choose_turn` turns probabilities into one plan.
   A stop request at or above `DASH_DECISION_CONFIDENCE` (0.6) holds and mutes
   that person with the usual mute. An action below that bar holds, or reacts
   when Dash was addressed, so a direct question is still acknowledged. An
   unaddressed message also needs `should_engage` to pass. `needs` becomes one
   `dash_expand` node; the ticker or address comes from the message text, never
   from the model. A Call or comment needs `DASH_DECISION_MUTATION_CONFIDENCE`
   (0.8), a named ticker, budget left, and a reply to announce it.
3. **Research.** A reply plan enters the shared research loop with the prefetched
   evidence and suggested node. Dash can inspect further sources and save a thesis.
   Each reply gets a ticker and contract-address check. An unsupported subject gets
   one correction attempt, followed by a short error reply if it remains unsupported.
4. **Act.** The plan makes its permitted public action available for its ticker.
   Dash chooses whether his evidence supports that action. `make_call`, `close_call`,
   and `comment_on_ticker` still run through `dash_once`. The tool result tells Dash
   what happened so he can describe it in his reply.

The desk note uses the decision model for new market changes after the spacing
check. A `worth_speaking` score (0 to 3) must reach `DASH_DESK_NOTE_MIN_SCORE` (2.0)
with confidence at or above `DASH_DECISION_CONFIDENCE`. Due theses go straight to
research so Dash can evaluate fresh evidence before choosing whether to speak.

**Fallback.** Any decision failure (timeout, network error, 402 out of credits,
429, 5xx, or an answer that does not parse) falls back to the tool loop for
that message, or to the old desk-note behaviour, so the room never goes silent.
The error goes to `worker_state` key `dash_decision_last_error`.

**Log.** Every decision is a row in `dash_decisions`: update id, kind (`turn` or
`desk_note`), source (`decision` or `fallback`), chosen action, answers and
probabilities, the plan, model, cost, and error. Use it to tune the thresholds:

```sql
SELECT action, COUNT(*), AVG(cost) FROM dash_decisions
WHERE kind='turn' AND source='decision' GROUP BY action;
```

**Alpha risk.** The Decisions API is marked alpha. Its URL, body or answer
shape may change without notice. That is why every detail of it is in one file
with a strict parser: a changed shape is refused whole and falls back, rather
than being half read. The request sends `provider: {"zdr": true}` like every
other Dash call. The documented schema accepts `zdr`, but whether
`typesafe/jev-1.13` has any zero-data-retention endpoint is not known. If it has
none, every call fails and falls back; check `dash_decision_last_error` after
turning the flag on.

The daily free-report cap lives in `TELEGRAM_RUNNER_REPORTS_PER_DAY` (20) and
the per-batch pick in `TELEGRAM_RUNNER_REPORTS_PER_RUN` (3), staggered by
`TELEGRAM_RUNNER_REPORT_STAGGER_MINUTES`.

## Contract addresses sent to Dash

A Solana CA sent to Dash enters the same assessment queue as a search on
`runners.rati.chat/memecoins`. The existing quote worker finds its pool, reads the
market data, and adds the coin to the website. The website's normal assessment,
RATi checks, ranking, and retention rules apply.

Dash accepts direct messages, forwarded text, photo captions, and full token links
from Pump.fun, Solscan, and GMGN. Telegram's `forward_origin` keeps the channel label
when it is available. A copied forward works with the CA in its text. Token identity
uses the full, case-sensitive Solana address. Pool links need the token's CA.

Each message processes up to five unique CAs. The existing Dash queue limit allows
five new addresses per five minutes. Repeated submissions share the same queue entry
and keep its first request time. Group messages can add CAs while Dash's normal
attention rules decide whether to reply. Direct messages count as addressed messages.

A forwarded submission receives a short receipt and a link to the website search
or saved coin page. A normal question receives the website's current assessment,
freshness, risks, and RATi checks as context for Dash's reply. Once a coin leaves the
live board, sending its CA queues it for a new quote while keeping its saved page.

Account-based forwarders can send messages directly. For a bot-based forwarder,
set `TELEGRAM_FORWARDER_BOT_IDS` to its numeric Telegram sender ID. Separate multiple
IDs with commas. Those senders enter the CA intake path. Telegram must also deliver
their messages to Dash under its bot communication settings. The Bot API describes
[message origins and entities](https://core.telegram.org/bots/api#message).

The proactive desk note continues to use a group destination. Each direct-message
reply stays in the chat that supplied the CA.

## Anti-flood watch

`TELEGRAM_SEGMENT_GAP_MINUTES` (12) is the primary flood control: one message
per dispatch, never closer together than the gap, however much is pending.
`TELEGRAM_RUNNER_STORY_MAX_AGE_MINUTES` (180) drains the other end, retiring
stories the room would no longer care about instead of letting a backlog play
out hours late.

Per-runner Flash reports are queued by `_queue_telegram_runner_reports` and
capped at `TELEGRAM_RUNNER_REPORTS_PER_DAY`. If a hot day saturates that cap,
the rest wait until tomorrow.


### Confirmed delivery and evidence cards

Every story now passes through the saved outbox described in
[Telegram announcements](telegram-announcements.md). The outbox stores the exact
Markdown body and destination before an attempt. A positive Telegram message ID
confirms delivery. Rate limits schedule a retry; lost acknowledgements hold the
post for review. The shared channel schedule also covers GIFs and build notes.

New structured SEC filings enter the rundown as one story per transaction or
reported stake. They name the filers and their roles, label the reported action,
and keep dates, share classes, joint ownership, and amendments visible. The one
link opens the ticker map with its SEC evidence. The existing filing archive is
the starting baseline. The channel history is available at
`/telegram/announcements` with the operations access key.

Saved channel posts use strict Markdown delivery so their saved body matches
what was sent. The optional plain-text fallback remains available to direct
callers. Formatters bound source fields before escaping and retain complete links.
