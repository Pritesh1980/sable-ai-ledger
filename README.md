# Sable AI usage

**Sable AI Ledger** (GitHub Pages): https://pritesh1980.github.io/sable-ai-ledger/
Rebuilt by `.github/workflows/pages.yml` (which runs `build-site.sh`) on every push that
touches `ledger/`, `out/`, `pwa/` or `build-site.sh`.
The repo is public (since 2026-11-04), so everything in it, data included, is readable
by anyone. The old claude.ai artifact (https://claude.ai/artifact/9rkccTsV3vvha7mtggGaTh)
is no longer updated.

Source `ledger/index.html`. ECharts 6.1 from jsDelivr, loaded only when "Where Claude's cost went" opens,
Marcellus and Archivo from Google Fonts. Loads `data/*.json`
published beside the page. The earlier Dashboard-type page was retired on
2026-10-21; its source is kept in `retired/dashboard/`. For raw rows, read `out/*.json`.

## On the iPhone

Open the Pages link in Safari, tap Share, then **Add to Home Screen**. It opens full screen
as "AI Ledger" with the waveform icon. The files that make this work live in `pwa/`, and only
the Pages build adds them (the page source stays a fragment):

- `manifest.webmanifest` and the icons. `icon.svg` is the source; re-render the PNGs with
  `rsvg-convert -w 512 -h 512 pwa/icon.svg -o pwa/icon-512.png` (and 192, and 180 for
  `apple-touch-icon.png`).
- `sw.js`, a service worker that keeps the last page and data, so the app still opens with no
  signal. It always tries the network first, so with signal you get the latest refresh.
- `app.js` registers it, and reloads the app when it comes back after 30+ minutes in the
  background (a home-screen app has no reload button, and iOS keeps it alive for days).

To preview the built site locally, run `./build-site.sh` and serve `site/` (it is gitignored).

`ingest.py` reads every AI log on this Mac, for every project, and writes one JSON file
per dataset to `out/`. Standard library only, Python 3.8+. Each call is booked to the
project it ran in (`project_of()`): Sable for its checkout, its worktrees, sibling
`tattoo-app-*` clones and Claude Code scratchpads of it; otherwise the folder under
`~/code` (or `~/Documents` and the like). Daily rows carry that `project`. Tasks, PRs
and CI come from Sable's git and GitHub only, so only Sable work is attributed to tasks.

| Source | Path | What it gives |
|---|---|---|
| Claude Code transcripts | `~/.claude/projects/` (every project) | Tokens, cache, thinking, model, branch, folder per reply |
| Codex sessions | `~/.codex/sessions/` and `archived_sessions/`, plain or `.jsonl.zst` (needs the `zstd` tool) | Tokens per call, model, role, branch, folder |
| Antigravity (agy CLI and IDE) | `~/.gemini/antigravity-cli/` and `~/.gemini/antigravity/`, one SQLite file per conversation in `conversations/`, plus each conversation's `brain/<id>/.system_generated/logs/transcript.jsonl` | Tokens per generation, model, effort level and two-model mode (from the SQLite); the branches and PRs its commands named (from the transcript) |
| opencode | `~/.local/share/opencode/opencode*.db` (SQLite) | Tokens and cost per call, model, provider, folder |
| Gemini CLI (before agy) | `~/.gemini/tmp/<project>/chats/` | Tokens per reply, model |
| git + GitHub (`gh`) | the Sable repo | PRs, issues, CI runs, diff sizes, rework |

Do ledger work from this folder: `cd ~/code/ai-usage && claude`, so it is booked to the
ai-usage project. A Claude Code reply is booked by the folder its session ran in, so a
session started in the Sable checkout counts as Sable even when it works on another
repo; the ingest only leaves a commit made into another repo under `~/code` off Sable's
tasks.

## Cloud sessions

Claude Code sessions that run in the cloud (claude.ai/code, marked `anthropic_cloud` in
the sessions list) leave no logs on this Mac. Sessions started from the phone through
Remote Control run on the Mac and are already counted. `cloud/claude-cloud-sessions.json`
holds per-day token counts for cloud sessions, imported by hand: the ingest adds them
to the daily rows as Claude Code, role main, with no task, rebuilds or per-call detail.

Imported on 2026-11-08 from the sessions API (via a Claude session's session tools):
"Sable work history" (Sable, 4-7 Nov) and "Ledger status check" (ai-usage, 31 Oct-8 Nov).
Each session's totals (`get_session`) are exact. The per-day split comes from its reply
events: cache reads and writes by day, with what the events did not reach put on the
session's first day; input and output are spread by cache reads, because streamed
events under-report them. To add a session, append it in the same shape.

Not counted at all: Codex cloud, and chats in the Claude or ChatGPT apps.

## Refresh

Run `./refresh.sh`. It ingests, commits `out/` and pushes; the push redeploys the page.
The Pages workflow adds the document skeleton (`<!doctype html>`, charset, viewport)
in front of `ledger/index.html` and copies `out/{daily,tasks,prices,waveform}.json`
and `out/meta.json` to `data/`, which is where the page fetches them from. `meta.json`
holds the time of the last refresh, which the page shows as "Updated" beside
"Latest activity" (the latest call in the data). `out/insights.json` is copied too.

## Tips and trends

Every ingest also writes `out/insights.json`: tips on working better and trends worth
knowing, from `insights()` in `ingest.py`. The page shows the first three tips under "Do this" and
the rest under More detail, and the ingest prints them at the end of its summary. Weeks count back from the last day
Claude Code was used. Each rule speaks only when the data backs it:

- **Models**: Opus took 80%+ of Claude spend over 28 days, and shipped small or medium
  tasks cost Sonnet under 60% of what they cost Opus (at least 3 tasks each).
- **Context**: main-session replies read 150k+ tokens on average this week; otherwise a 20%+
  drop is noted as a trend.
- **Subagents**: 50+ subagent replies this week, reading 150k+ tokens on average and 30%+ more
  than the week before. Names the task that made half of them or more. Kept apart from
  Context because one task's subagents can move the average.
- **Cache rebuilds**: 3+ rebuilds costing $1+ this week.
- **CI**: first-time CI passes over the last 14 days at least 10 points below earlier
  tasks (a tip), or 10 points above (a trend). Needs 4+ tasks on each side.
- **Rework**: 5+ later fixes to tasks shipped two to six weeks ago. Counts tasks, since one fix
  can touch several tasks' files, and only tasks that have had the full 14 days a fix is looked for.
- **Spend, tools and the biggest task** (trends): this week's Claude spend against last
  week's, with the two weeks before for scale; a 2x swing in calls for a tool with 100+ calls; and a task started this week
  that cost twice the median shipped task or more.

Tips come first, then trends, at most 8 in all.

## The page

Made to be read in the morning on a phone: what the week was worth, what to do about it, every call, which AI
suits which work, and what shipped. Everything else is folded under More detail, and each fold is built when it
opens. Cut on 2026-12-01 from twelve sections to these; the timeline, relay, dot plot, donut, per-model list,
Gemini section, calendar, context line, weekly scatter, monthly chart and Codex roles are in git history before it.

- Weeks are seven days ending on the last full day before the refresh, so the newest is never part-finished.
- A task costs what every AI spent on it: Claude at list prices plus estimated GPT and Gemini work (`cost_usd`,
  `codex_cost_usd`, `gemini_cost_usd` in `out/tasks.json`). Claude's cost alone reads as a saving whenever work
  moves to another AI.
- A rate needs 5 tasks and a median 3, or it is blank. "Fixed later" judges only tasks that have had the full 14
  days a fix is looked for: a newer one has had no time to need one, and would flatter whoever led it.
- One colour, one meaning: red is Claude (and Opus), teal GPT, violet Gemini, gold Sonnet, blue Fable,
  pale mint opencode (a tool, since it runs any maker's models).
  Claude is grouped by family, so a new version needs no edit; tooltips and task rows still name the exact one.
  Haiku has no colour of its own and counts as "Other models".
- Every call marks the day a model came out with a dashed line. The dates are typed into `RELEASES` in
  `ledger/index.html`, so add a line there for a new model. It shows once the model has 5% of the calls in the
  window, at the first call of that day (the chart runs by call, not by clock).
- The spiral above the week's figure is every call of the last 30 days (`out/waveform.json`) drawn with three.js:
  a turn a day from the centre out to today, laid like a clock face with noon at the front, Claude Code's calls
  rising above the disc and the other tools' hanging below, as far as the tokens they read. A week's bar
  lights that week's turns. three.js (pinned, about 170 KB over the wire) loads after the figure has drawn, and
  the service worker keeps it for offline. With no WebGL, or no library, the band never opens.

## Estimated GPT and Gemini costs

OpenAI and Google models have no prices from a source this ledger trusts, so `EST_PRICES` in `ingest.py`
holds estimates gathered from the web on 2026-11-24 (per million tokens: input, output, cached input).
Codex and Antigravity rows in `out/daily.json` gain `est_cost_usd`; `out/prices.json` lists the rates
with `estimated: true`. Task costs include them; spend figures, The bill and By project are Claude only.

- GPT-6.2 Sol and GPT-6.1 Sol ($2 / $10 / $0.10) and GPT-6.2 Astra ($8 / $40 / $0.40): OpenAI's GPT-6.2
  launch post. GPT-6 Astra ($10 / $50 / $1) is 25% above 6.2 Astra, as that post says.
- GPT-6 Sol ($2 / $10 / $0.20): price trackers, citing OpenAI's pricing page in October 2026.
- GPT-5.6 Sol ($5 / $30 / $0.50), Terra ($2 / $12 / $0.20 after the July cut), Luna ($0.20 / $1.20 / $0.02),
  GPT-5.5 ($5 / $30 / $0.50): OpenAI's GPT-5.6 post and trackers. Sol ran a promotional $4 / $20 for a
  while from late August; the list rate is used.
- Gemini 4 Argon ($4 / $20 / $0.20 from 1 December 2026; $2 / $10 / $0.10 before, Google's introductory rate),
  Hydrogen ($1.50 / $7.50 / $0.075) and Neon ($3 / $15 / $0.15): Google's Gemini API pricing page, checked
  2 December 2026. The page doesn't date Argon's change; TechTimes and price trackers put it at 1 December.
- Gemini 3.1 Pro ($2 / $12 / $0.20) and every Flash model at Gemini 3.6 Flash's list rate ($1.50 / $7.50 /
  $0.15): Google Cloud's Vertex AI price list.
- Codex calls that don't name a model (`unknown`, and the `codex-auto-review` approval checker, which
  OpenAI doesn't charge ChatGPT sign-ins for) are priced as that day's busiest named Codex model.

A rate that changed is applied by day (`EST_CHANGES` in `ingest.py`); the rest have one rate, though some
changed over time. These are API prices: Codex and Antigravity run on subscriptions here, as Claude Code
does. Update the table when prices change.

## Antigravity and Gemini

Antigravity can run Claude too, so its calls count by the model that answered. It logs its planner as
"Orchestrator (Argon)", which the ledger counts as `gemini-4-argon`. Its daily rows carry `mode` (plan, execute,
single) and `effort` (Low, Medium, High, or null).

An Antigravity call joins a task in one of two ways. Its transcript's commands (`git checkout
-b`, `git worktree add -b`, `gh pr create --head`, `git push origin`, `gh pr <verb> N`) say
which branch or PR it was on, and each call takes the latest one before it. An `agy --print`
review run with none of those takes the task of the Claude Code reply that launched it, up to
10 minutes earlier. Tasks gain `gemini_tokens` and `gemini_review_tokens` (Gemini models
only), and a Gemini model can be a task's lead model.

Each row of `out/waveform.json` ends with project and session indices (into `projects` and `sessions`), and
`merges` lists main's first-parent history. The timeline used them until 2026-12-01; the page no longer does.

## opencode

opencode runs models from many makers and logs every call, whoever serves it (OpenRouter, Bedrock, its own free
models). `load_opencode()` reads a copy of its database, never message text.

- **Kept after deletion:** `out/opencode_calls.json` holds each call seen (counts, model, provider, project). Deleting
  a session in opencode deletes its calls, which would otherwise trip the shrink guard and stop the refresh.
- **Cost** (`est_cost_usd`) is what opencode worked out for the call. When it recorded none, a model ending in `-free`
  is $0, a model with a price here uses that, and anything else is unpriced and named in the notification.
- **Names:** `norm_model()` turns gateway names into the ledger's own (`anthropic/claude-opus-5.6` on OpenRouter becomes
  `claude-opus-5-6`), in every tool's log.
- **Not yet:** opencode logs no branch, so its calls join no task.
- **If an update moves its tables**, the ingest says so in the log, counts the saved calls and carries on.

## Daily refresh

At 05:00 launchd runs `refresh.sh` on this Mac, or runs it on wake if the Mac was
asleep. It pulls from GitHub first (so a page or script change pushed from elsewhere
can't block its push), then runs the tests and the ingest, commits `out/` (every run,
since `meta.json` stamps each one; the commit says "no new usage" when only that
changed), and pushes to https://github.com/Pritesh1980/sable-ai-ledger. That push runs
the Pages workflow. It waits up to 5 minutes for the network (a run that starts on wake can beat it), and
if the ingest's shrink guard stops it, tries once more 3 minutes later, since a conversation
being written can read short. It shows a macOS notification if anything fails.
It also shows one naming any Claude model with usage but no entry in `PRICES`, or any paid opencode model with no
cost, since either would otherwise count as $0.
The data is still published, and the notification comes back each run until the price is added.

If the Mac sleeps all day, the page shows the previous day's data until the next run.
Change the page itself by committing `ledger/index.html` and pushing.

Until 2026-11-04 a cloud routine republished the claude.ai artifact at 08:13 UTC
(https://claude.ai/code/routines/trig_01VUxd2ZaoXVZNKrvfjTSHRX, now disabled; delete
it there). Its prompt and `check_live.py` are in git history before that date.

- Log: `~/Library/Logs/ai-ledger-refresh.log`
- Run now: `launchctl kickstart gui/$(id -u)/local.sable.ai-ledger` (or `./refresh.sh`)
- Install (done 2026-10-26): `cp launchd/local.sable.ai-ledger.plist ~/Library/LaunchAgents/ && launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.sable.ai-ledger.plist`
- Reload after changing the plist: `launchctl bootout gui/$(id -u)/local.sable.ai-ledger; cp launchd/local.sable.ai-ledger.plist ~/Library/LaunchAgents/ && launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.sable.ai-ledger.plist`
- Stop: `launchctl bootout gui/$(id -u)/local.sable.ai-ledger && rm ~/Library/LaunchAgents/local.sable.ai-ledger.plist`

The ingest refuses to write `out/` when any past day holds fewer tokens than the last
snapshot for the same tool, which means logs went missing. That is what happened on 2026-10-26, when
Codex began compressing old sessions to `.jsonl.zst`. Find the logs, or rerun with
`python3 ingest.py --allow-shrink` to accept the loss.

## Tests

    python3 -m unittest -v

The page has browser checks in `checks/`. Build the site, then run them with Node
and any install of Playwright:

    ./build-site.sh
    PLAYWRIGHT=/path/to/node_modules/playwright node checks/page-check.js

They load the page in Chromium at desktop, iPhone 15 and iPhone SE sizes. They check:

- the page stays phone width and starts at the top
- the week's figure is on the first screen
- the spiral winds up, turns, and reads a call when you tap a dot
- a week bar lights that week
- with reduced motion, the spiral is drawn at once
- with no WebGL, or with three.js blocked, the page still works without the spiral
- the home-screen app still draws the spiral offline

On a Mac they also load the page in WebKit, the engine iPhone Safari uses
(`checks/webkit-check.swift`; set `SKIP_WEBKIT=1` to leave it out). Run them before
pushing a page change. They end with `ALL PASS` or the number that failed.

## Version control

This folder is a git repository, pushed to the GitHub repo
`Pritesh1980/sable-ai-ledger` (since 2026-10-26). The daily job commits and pushes
data. Commit and push page or script changes yourself. `out/` is committed on purpose: Claude Code deletes its transcripts
after `cleanupPeriodDays`, so each commit of `out/*.json` keeps a snapshot of numbers
the logs may no longer hold.

## Notes

- Claude Code deletes transcripts after `cleanupPeriodDays` (now 365 in
  `~/.claude/settings.json`; it was the 30-day default until 2026-10-21, so older
  history is gone).
- The IJFW session log (`tattoo-app/.ijfw/metrics/sessions.jsonl`) is deliberately
  not used. It records running totals for long, parallel sessions; summed it showed
  $172k for August, and even untangled into per-session amounts it came out 1.5 to
  2.3 times the transcripts for the same 30 days.
- Codex and Gemini have no list prices here, so they are compared on tokens, not dollars.
- Antigravity stores each conversation as SQLite rows of protobuf with no published
  schema. `ingest.py` reads a copy of each file (so a running agy is never locked) and
  decodes the few fields it needs: the field numbers are noted in
  `antigravity_generation()`, read off real conversations in October 2026. If an agy
  update moves them, the Antigravity rows vanish and the shrink guard stops the refresh.
- Many agy runs record no folder. A conversation's project comes from the folder
  Antigravity recorded, else the folder the agy CLI log or prompt history names, else
  Sable when its request names Sable (or tattoo) and no other project folder, else
  Unknown. Until 2026-11-08 only Sable conversations were kept; the rest were left out.
  The CLI logs get pruned, so the folders they name are kept in
  `out/antigravity_folders.json`.
- Prices are in `PRICES` at the top of `ingest.py`; update them and `PRICES_AS_OF`
  when Anthropic changes list prices. A Claude model missing from it costs nothing in the
  ledger (Fable 5.2 and Haiku 5.5 did until 2026-11-20), so add new models when they appear.
- The model palette in `ledger/index.html` was checked with the dataviz skill's
  `validate_palette.js` against the ink background; keep its fixed order.
