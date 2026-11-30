# Scarlett build of Butler (`0.6.0+scarlett.1`)

This fork of [haykguy/butler](https://github.com/haykguy/butler) (based on upstream commit `018a484`, plugin `v0.5.0`)
keeps the plugin shape but changes who is allowed to talk to it, what the model may change, and how check-ins are
delivered. `requires_hermes` is unchanged (`>=0.23.1`); it was written against Hermes `0.23.4`.

Why: the main chat model is expensive, so Butler must not run a full agent turn for a check-in. A separate cron job
(the **tick**) decides with Claude Code CLI (Haiku decides, Sonnet writes), Hermes delivers the tick's stdout to the owner's
Discord DM, and if she does not answer the tick escalates to a text message and then a phone call.

## 1. What changed versus upstream, and why

A security review of `018a484` found no malicious code but these problems. Each is fixed:

| Problem upstream | Change here |
| --- | --- |
| Hooks and tools worked in every chat, including public servers; any chat reset the unanswered counter and captured routes | `butler/owner.py: owner_turn_allowed()` gates the `pre_llm_call` context, route capture/recording, engagement tracking, `post_llm_call` and **every** Butler tool. Tools return `{"ok": false, "error": "butler_owner_dm_only"}` with no side effects. |
| Model could set `applySystemControls` (rewrites Hermes `config.yaml` for every platform); `apply_preset` wiped owner settings | Model-mutable settings are an allowlist: `tone`, `persistence`, `displayName`, `addressAs`, `paused`. `apply_preset` is gone from `butler_controls`. Model updates never write Hermes config. |
| Per-turn standing directive told the model to act autonomously and never end on a question | Replaced by a short neutral block: today's open items (id, title, kind, local due time, status), the latest check-in/escalation, and one instruction. All autonomy-pushing directives were removed from `context.py`, `followup.py` and the bundled skill. |
| Stored notes re-injected into prompts as if trusted | Notes, hints and inbound text enter prompts only inside a fenced block with a one-line "untrusted data" warning (`butler/untrusted.py`). |
| `watch_file` could point anywhere; watchers read arbitrary files | `watch_file` is rejected and dropped from the schema. File/JSON watchers never run; a stored watch spec is ignored. |
| Model-triggerable IP timezone lookup | `use_ip` returns `use_ip_removed`; no lookup path from the model. (The owner-only dashboard button is unchanged.) |
| `ownerPhone` reached the model | Never in model-visible context or tool results. `mask_phone` is used only in owner-facing CLI output. |
| LiveKit phone tools, iMessage/expression tools, `voice_worker.py` (runs `hermes chat` with caller speech) | Not registered unless host config `minimal_tools: false` (default true). `python -m butler.voice_worker start|dev` refuses unless `BUTLER_ENABLE_VOICE_WORKER=1`. The plugin never starts it. |
| Weak defaults | `dailyLimit` 8 (was unset), `minWakeGapMinutes` 30 (was 1), `maxUnanswered` 3 (was 5). |

Owner paths (dashboard API, `python -m butler.admin`) can still change everything, with validation.

### Owner gate rules (fail closed)

* cron sessions: denied
* local operator sessions (`cli`, `tui`, `desktop`, `local`): allowed
* gateway sessions: allowed only when the session platform equals `owner.platform`, the chat type is `dm` and the user id is in
  `owner.user_ids`
* missing or invalid `owner` config: every gateway session is denied

Session values come from `gateway.session_context.get_session_env` (`HERMES_SESSION_PLATFORM`, `HERMES_SESSION_CHAT_TYPE`,
`HERMES_SESSION_USER_ID`, `HERMES_CRON_SESSION`); config comes from `hermes_cli.config.load_config`.

## 2. Configuration

### Host config: `plugins.entries.butler.settings` in Hermes `config.yaml`

```yaml
plugins:
  entries:
    butler:
      settings:
        owner:
          platform: discord
          user_ids: ["123456789012345678"]
        minimal_tools: true            # default true; false also registers phone/iMessage/expression tools
        sms_command: ["/usr/local/bin/butler-sms"]      # argv list, host config only
        call_command: ["/usr/local/bin/butler-call"]    # argv list, host config only
        composer:
          claude_bin: /root/.local/bin/claude           # default
          triage_model: haiku                           # default
          writer_model: sonnet                          # default
          workdir: /root/.local/share/butler-brain      # default, created if missing
```

`owner` is required for the gateway; without it Butler works only in local operator sessions. `sms_command` and `call_command`
are optional: without them the tick skips that stage.

### Butler settings JSON (`<data_dir>/settings.json`)

Everything below is **owner-only** (admin CLI or dashboard) except where noted. The model can change only the keys marked "model".

| Key | Default | Notes |
| --- | --- | --- |
| `wakeDelivery` | `external` | `external`: the in-gateway Runner starts no wake thread and never calls `inject_message`; the tick delivers. `inject`: upstream behavior. |
| `addressAs` | `""` | How messages may address her (max 40 chars). **model** |
| `tone`, `persistence`, `displayName`, `paused` | `Balanced`, `Occasional`, `""`, `false` | **model** |
| `dailyLimit` | `8` | Discord check-ins per owner-local day (`null` = unlimited). |
| `minWakeGapMinutes` | `30` | Minimum gap between Discord check-ins. |
| `maxUnanswered` | `3` | New episodes stop until she replies. `0` disables. |
| `notificationsEnabled` | `false` | **Must be `true` for the tick to send check-ins** (existing policy gate). |
| `timezone` | `""` | IANA zone; falls back to Hermes config `timezone`, then the OS, then UTC. |
| `quietEnabled`, `quietStart`, `quietEnd` | off | Quiet hours apply to Discord, SMS and calls. |
| `smsEnabled` | `true` | |
| `smsAfterMinutes` | `15` (5-240) | No owner engagement since the Discord check-in for this long. |
| `maxSmsPerDay` | `4` (0-20) | Escalation texts per local day. Every attempt counts, including one whose outcome is unknown. Acknowledgement texts are not counted. |
| `callEscalationEnabled` | `true` | |
| `callAfterMinutes` | `15` (5-240) | After the SMS, or after a failed SMS attempt (after the Discord check-in when SMS is skipped). |
| `callKinds` | `["non_negotiable"]` | At least one open item in the episode must have one of these kinds; only those items are listed to the call command. Add `"commitment"` yourself to allow calls for commitments. |
| `maxCallsPerDay` | `3` (0-10) | Every call attempt counts, including one whose outcome is unknown. |
| `ownerRingEnabled` | `false` | Must be `true` to allow calls. Existing key. |
| `ownerPhone` | `""` | E.164, validated by `check_number_allowed`. Existing key. |
| `maxRingsPerHour`, `minRingGapSeconds` | `3`, `120` | Existing keys, applied to tick calls. |

The existing `phone_stopped` kill switch blocks tick calls (`python -m butler.admin stop-calls` / `resume-calls`).

### Environment variables

* `BUTLER_DATA_DIR`: data dir override for the tick and admin CLI (`--data-dir` wins). **Set it in the deployed cron wrapper** (or pass `--data-dir`): the template otherwise relies on the Hermes-less fallback path to find the profile's `plugin-data/butler` directory.
* `BUTLER_PLUGIN_DIR`: used by `scripts/butler_tick_cron.py` to find the installed plugin directory.
* `BUTLER_ENABLE_VOICE_WORKER=1`: re-enables the (unwanted) voice worker CLI.

Data dir default: `plugins.plugin_storage.plugin_data_dir('butler')`.
Files: `settings.json`, `responsibilities.sqlite3` (items, engagement, escalation episodes/events, holds, inbox dedupe, pending
Discord notes), `policy.sqlite3`, `phone.sqlite3`, `inbox.jsonl`, `inbox.offset`, `tick.lock`, `tick.log`.

## 3. The tick

Run (idempotent, quick, safe every 2 minutes):

1. non-blocking `flock` on `<data_dir>/tick.lock`; busy means exit 0 silently
2. load settings, store, policy and host config
3. daily reset (the same function the Runner uses; see "Daily non-negotiables")
4. process new inbox lines, then advance open episodes, then start at most one new episode
5. print at most one Discord message (check-in plus any pending notes, at most 1800 chars); empty stdout means silent. A single note longer than the cap is truncated; a note that fits alone but not beside the check-in waits for the next tick, so the queue never blocks.
6. **Time budget:** the tick has a 100 s monotonic budget. Once it is spent no new Claude call, SMS or call command starts; remaining inbox lines are left unconsumed (the offset does not advance past them) and episodes wait for the next tick.
7. log decisions to `<data_dir>/tick.log` (no message bodies, phone masked). Exit 0 on handled errors; non-zero only for a real crash.

### Escalation episodes

An episode covers the items due together for one owner-local day (stored in the sqlite store, `BEGIN IMMEDIATE`):

1. **Discord check-in.** Existing policy gates (pause, notifications, daily cap, quiet hours, min gap, max unanswered), then Haiku
   returns `{"action": "nudge"|"skip"|"snooze", "snooze_minutes": int, "reason": str}`; Sonnet writes the message. `skip` holds the
   items for at least 30 minutes, `snooze` moves their due time.
2. **SMS** after `smsAfterMinutes` without engagement (Sonnet, at most 280 chars, invites "done" or "later").
3. **Call** after `callAfterMinutes` without engagement (Sonnet writes a brief and one opening sentence). Needs
   `callEscalationEnabled`, `ownerRingEnabled`, a valid `ownerPhone`, an item kind in `callKinds`, `phone_stopped` clear, under
   `maxCallsPerDay`, `maxRingsPerHour` and `minRingGapSeconds`, and not in quiet hours. Rate limits and quiet hours make the
   episode wait; permanent blocks close it as `exhausted`.

**At-most-once sends.** Before an SMS or call command runs, one transaction inserts an attempt row (`escalation_events`, `ok=0`,
`detail='attempt'`) and advances the episode stage; only then does the command run, and the row is updated with the result. A crash,
a kill or a failed result write therefore never causes a resend: an unknown outcome counts as sent, and all caps and the ring
limits count attempts. A call attempt that never reports an outcome closes as `no_answer` after 45 minutes.

Episodes end with a reason: `engaged` (an owner DM after the check-in, an inbound text, or an answered call), `done`,
`rescheduled`, `no_answer` (call not answered, or no outcome within 45 minutes), `call_failed`, `exhausted`, `expired` (6 hours).
Calls never loop inside one episode.

Persistence per item per local day: Minimal 1 episode; Occasional 2 (second starts at least 120 min after the first ended, calls
only in the first); Regular 3 (90 min, calls in the first two); Persistent 4 (60 min, calls in all). Global caps always apply.
Items due together share one message, one SMS and one call.

### Style rules for model-written text

Written by Mira to Scarlett, tone from settings, may use `addressAs`, text emoticons (`<3 :3 ><`) allowed, no emoji, never `--`, an
em dash or an en dash (post-processing strips emoji, replaces those dashes with " - ", collapses spaces and enforces length). Discord
check-ins are one or two short sentences. Never mentions models, Claude or AI and never adds facts beyond the items. If Claude Code
fails or times out, deterministic templates are used so check-ins still go out.

### Composer (Claude Code CLI)

`<claude_bin> -p --model <model> --output-format json --tools "" --system-prompt <sys>` with the prompt on stdin, cwd = composer
workdir, timeout 45 s (Haiku) / 60 s (Sonnet). `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` are removed from the child env so Claude
Code uses its subscription login. `result` is parsed from the JSON output. Prompts contain stored notes and inbound text only inside
fenced untrusted-data blocks.

### Daily non-negotiables with their own time

Item metadata `daily_time` ("HH:MM", owner local time) and `grace_minutes` (default 10). On the daily reset the item's `due_at`
becomes that day's `daily_time` plus grace in the owner timezone (DST-safe via `zoneinfo`). Items without `daily_time` keep upstream
behavior (due immediately on reset), so quiet hours and the Haiku triage matter for them. Create daily items with
`python -m butler.admin add-daily`.

## 4. Contracts

### SMS command (`sms_command`)

argv list from host config only. Run with the SMS body on stdin (UTF-8), timeout 60 s, minimal environment (`PATH`, `HOME`, locale).
Success is exit 0 and stdout JSON `{"ok": true, "message_id": "..."}`. The tick never passes a recipient; the command owns the
destination (for example email to Google Fi's email-to-SMS gateway).

### Call command (`call_command`)

argv list from host config. Run with JSON on stdin, timeout 30 s:

```json
{"to": "+14155550123", "episode_id": "ep_...", "items": [{"id": "...", "title": "...", "kind": "..."}],
 "brief": "...", "opening": "...", "inbox": "/abs/path/to/inbox.jsonl"}
```

Success is exit 0 and stdout JSON `{"ok": true, "call_id": "..."}`; the command detaches the real call. `to` is `settings.ownerPhone`
after `check_number_allowed`.

### Inbox (`<data_dir>/inbox.jsonl`)

Append-only JSON lines written by other programs under `fcntl.flock`:

```json
{"type": "sms_reply", "from": "...", "text": "...", "received_at": "ISO8601", "message_id": "..."}
{"type": "call_outcome", "call_id": "...", "episode_id": "...", "outcome": "answered|no_answer|voicemail|busy|failed",
 "transcript": "...", "started_at": "ISO", "ended_at": "ISO"}
```

The tick keeps a byte offset in `inbox.offset` (atomic replace), consumes only complete lines, skips and logs malformed lines, and
dedupes by `message_id` / `call_id` (texts without a `message_id` are deduped by a hash).

* `sms_reply` sender check: the last 10 digits of the sender's local part (before `@`, or the whole value) must equal the last 10
  digits of `ownerPhone`. Otherwise the text is ignored. If `ownerPhone` is unset, texts are ignored, the tick logs it once per run
  and adds one Discord note per local day saying so.
* `sms_reply` from the owner records engagement and ends open episodes as `engaged`. Haiku classifies it
  (`{"intents": [{"item_id", "action": "done"|"snooze"|"skip_today"|"none", "minutes"}]}`) against **only** the items due now or
  belonging to an open or recently ended (within 3 hours) episode, and intents for any other item id are ignored, so a morning
  "done" cannot complete an evening item. If classification fails, a one-word "done" or "later" reply is handled deterministically
  for the same scope.
  * Applied an intent, or arrived while an episode was open or recently ended: Discord note ("You texted: ... I marked ...") plus
    one short acknowledgement text (not counted in `maxSmsPerDay`, at most one per inbound message).
  * Otherwise (unrelated text, nothing open): no SMS. One Discord note: `You texted me: "..." It wasn't about a check-in, so I didn't
    change anything.` (quoted text sanitized, at most 300 chars). It still counts as engagement.
* `call_outcome` `answered`: records engagement. Only lines starting with `Scarlett:` are used (the call worker also writes
  `Bridget:`, `Voicemail:`, `Bridget (voicemail):` and `(call connected)` lines, which are ignored); they are classified like a text
  (the tail is kept when truncating) and `phone_stopped` is latched only if one of Scarlett's lines contains a stop request
  (`is_verbal_stop_request`). Any other outcome closes the episode as `no_answer` and adds a Discord note, but only when the episode
  was still open (a late outcome for a closed episode is ignored). Unknown episode or mismatched call id is ignored.
* A single inbox line over 1 MiB without a newline is skipped (to the next newline, or to EOF) and logged instead of stalling the inbox.

## 5. Admin CLI (owner/operator only, never a model tool)

```
python -m butler.admin [--data-dir DIR] <command>
  paths                                    where everything lives
  status                                   masked phone, items, today's episodes and counters
  settings-get [KEY]                       phone is masked
  settings-set KEY VALUE                   VALUE is JSON, validated (e.g. settings-set dailyLimit 5)
  add-daily --title T --time HH:MM [--grace N] [--kind non_negotiable]
  list | done ID | snooze ID --minutes N | delete ID
  tick [--dry-run]                         dry run: no sends, no claude calls; works on a throwaway copy of the data dir so the real
                                           sqlite files are never opened or written; prints PLAN lines
  stop-calls | resume-calls                latch / clear phone_stopped
  inbox-append --type sms_reply --from A --text T [--message-id M]
```

Run it from the plugin directory (or with it on `PYTHONPATH`) as the same user as the gateway so `HERMES_HOME` resolves identically.

## 6. Cron setup

1. Copy `scripts/butler_tick_cron.py` to `~/.hermes/scripts/` and set `BUTLER_PLUGIN_DIR` (or edit `PLUGIN_DIR`) to the installed plugin
   directory, the folder that contains the `butler/` package.
2. Configure the host settings above, then the Butler settings:
   ```
   python -m butler.admin settings-set timezone '"America/Chicago"'
   python -m butler.admin settings-set notificationsEnabled true
   python -m butler.admin settings-set ownerPhone '"+1XXXXXXXXXX"'
   python -m butler.admin settings-set ownerRingEnabled true
   python -m butler.admin add-daily --title "Take meds" --time 09:00
   python -m butler.admin tick --dry-run
   ```
3. Register the no-agent job (script stdout is delivered verbatim, empty stdout is silent, non-zero exit is an error alert):
   ```
   hermes cron create --name butler-tick --no-agent --script butler_tick_cron.py \
     --deliver discord:<your DM channel id> "every 2m"
   ```
   Use `--interpreter` if the script must run under a specific Python. The tick needs only the standard library (PyYAML is used only
   to read `config.yaml` when `hermes_cli` is not importable).

## 7. Duet mode: morning brief and check-in sweeps

Duet adds two more no-agent cron entry points next to the tick. Both are deterministic first (sources are read by code),
then Claude Code composes (Haiku triages, Sonnet writes), and code adds citations, redaction and style. Nothing here
sends mail, changes mail state or writes to Kanboard. Drafts and tasks are not part of this build yet.

### Entry points

```
python -m butler.brief [--data-dir DIR] [--dry-run | --preview]
python -m butler.sweep [--data-dir DIR] [--dry-run | --preview]
python -m butler.admin brief|sweep [--dry-run | --preview]
```

* `--dry-run` gathers read-only, reads no mail previews, calls no model, and prints `PLAN:` lines. `--preview` also reads
  previews and calls Claude and prints the message. Both run on a throwaway copy of the data dir, so the live sqlite
  files, logs and locks' contents are never written.
* Exit code 0 for every handled outcome (silent, busy, offline, nothing new), 1 for a real crash (one stderr line, the
  exception type in `brief.log` or `sweep.log`), 2 for bad arguments.
* Each uses its own non-blocking `flock` (`brief.lock`, `sweep.lock`). A sweep also stays silent while `brief.lock` is held.
* Time budgets: brief 300 s, sweep 240 s. Once spent, no new source call, Claude call or send starts.
* Commit before print: the job row and the reported observations are committed in one transaction before the text is
  printed, so a crash loses a message but never repeats one.

### Morning brief

Runs when `briefEnabled`, not `paused`, `notificationsEnabled` and outside quiet hours, local time is from `briefTime` until
`briefCatchupUntil`, and today's brief was not delivered. Before composing it probes TCP 443 to api.anthropic.com and
discord.com (5 s each); offline means a silent exit with no state, so the next 15 minute run retries. If Claude fails, a
deterministic brief is delivered instead.

Layout (Discord markdown, at most 1,900 characters, no tables, no emoji, 24-hour times, no double hyphens, no em or en dashes):
greeting with `addressAs` and the date, a weather line such as `Weather: 18°C, cloudy. High 22, low 11, 30% rain.`,
**Needs you today** (up to 3), **Heads up** (up to 4), **Also** (up to 5), **Want me to...** (up to 3) and an optional
**Headlines** section. Empty sections are omitted. Today's all-day calendar events, for example birthdays, are included as
observations. A source that could not be read is named once at the end: `(couldn't reach Kanboard)`.

### Check-in sweeps

Slots are `sweepWindowStart + k * sweepIntervalMinutes` up to `sweepWindowEnd` (07:00, 09:00, ..., 23:00 by default), built
with zoneinfo so they are right on DST days. A slot is open for 60 minutes and runs at most once (persisted). A sweep waits,
writing no state so a later run in the same slot retries, while: paused, notifications off, quiet hours, today's brief is
pending inside its catch-up window, a Butler tick check-in went out in the last 10 minutes, the host is offline, or
`sweepDailyLimit` messages were already sent today.

With nothing new there is no model call and no output. Deterministic catches skip triage: new mail from a VIP, calendar
events starting within 3 hours (all-day events excluded) and overlapping events starting within 12 hours; later overlaps
are queued for the brief. Everything else goes through Haiku triage (`now`, `brief` or `ignore`, plus `needs_reply`).
After 21:00 local, `now` becomes `brief` unless urgent. Sonnet writes at most 4 items and 2 offers in at most 900
characters; items over that wait for the next slot. An observation is never mentioned twice in one local day, and an
unreachable source is mentioned at most once per local day.

### Preference settings (Butler settings JSON)

| Key | Default | Notes |
| --- | --- | --- |
| `vipSenders`, `ignoreSenders` | `[]` | Emails or domains (subdomains match), lowercased, at most 100 entries. **model** |
| `topics` | `[]` | Free text boosts, at most 100 entries. **model** |
| `calendars` | `[]` | Home Assistant `calendar.*` entity ids, at most 30. Owner-only. |
| `weatherEntity` | `""` | A `weather.*` entity id. Owner-only. |
| `briefEnabled`, `briefTime` | `false`, `06:30` | **model** |
| `briefCatchupUntil` | `11:00` | Must be later than `briefTime`. Owner-only. |
| `sweepEnabled`, `sweepIntervalMinutes` | `false`, `120` (60-480) | **model** |
| `sweepWindowStart`, `sweepWindowEnd` | `07:00`, `23:00` | Start before end. **model** |
| `sweepDailyLimit` | `6` (0-24) | Owner-only. |
| `followupAfterDays` | `3` (1-14) | **model** |
| `followupMaxAgeDays` | `14` (2-60) | Must exceed `followupAfterDays`. Owner-only. |

`butler_controls update` accepts a `list_changes` argument to add or remove single entries of the three list keys, for
example `{"vipSenders": {"add": ["jane@example.com"], "remove": []}}`.

### Host config (`plugins.entries.butler.settings.duet`)

```yaml
duet:
  mail:
    himalaya_bin: /root/.local/bin/himalaya     # absolute path, required
    page_size: 30
    accounts:
      - {name: lenleyemail, label: Lenley, address: contact@example.com}
  calendar: {env_file: /root/.hermes/.env, url_var: HASS_URL, token_var: HASS_TOKEN, labels: {calendar.family: Family}}
  kanboard:
    url: http://kanboard.example/jsonrpc.php
    token_file: /root/.hermes/secrets/kanboard_api_token
    read_project_ids: [34, 35, 36]
    owner_user_id: 1
  gmail: {command: []}          # optional argv, empty disables
  news: {feeds: ["https://example.com/rss"], max: 3}   # optional, brief only
```

Missing or invalid sections disable only that feature. An account named `bridget` (the assistant's own inbox) is always
rejected. Secrets are read from the env file and token file at call time and never logged or shown to the model.

* Mail uses himalaya only through `envelope list` and `message read --preview` (a structural whitelist; reading without
  `--preview` would mark mail as seen). Unread mail from the last 72 hours is considered; at most 25 candidates and 10
  previews (15 in the brief) of 1,500 characters go to the model, always inside untrusted fences.
* Quiet threads: mail Scarlett sent between `followupAfterDays` and `followupMaxAgeDays` ago to a human with no later reply,
  at most 5 new suggestions per run, each sent message suggested once.
* Calendar and weather use Home Assistant (`/api/calendars/<entity>`, `/api/states/<weather>` and the `get_forecasts` service).
  The forecast response shape is parsed defensively; if it is unknown only the current conditions are shown.
* Kanboard is read-only: open tasks owned by `owner_user_id` that are overdue, due today or due tomorrow. Requests send
  `User-Agent: curl/8.5.0`. The first failure (522, 403, timeout) marks Kanboard down for the rest of the run.
* Gmail contract: argv run with JSON on stdin `{"since_hours": 48, "max": 30}`, timeout 45 s, answering
  `{"ok": true, "messages": [{"id","from_name","from_addr","subject","date","snippet","unread"}]}`.
* News: RSS or Atom, 10 s timeout, responses capped at 1 MB, DTDs rejected. The newest titles across feeds are de-duplicated,
  cleaned and capped at 120 characters, then listed as code-only **Headlines** with no model and no links.

State lives in `duet.sqlite3` (observations, job runs, small meta values). Observations older than 30 days are purged
(quiet threads 65 days, job runs 60 days).

### Cron registration

```
cp scripts/butler_brief_cron.py scripts/butler_sweep_cron.py ~/.hermes/scripts/
hermes cron create --name butler-brief --no-agent --script butler_brief_cron.py \
  --interpreter /usr/bin/python3 --timezone America/Chicago --no-wrap-response \
  --deliver discord:<your DM channel id> "*/15 6-10 * * *"
hermes cron create --name butler-sweep --no-agent --script butler_sweep_cron.py \
  --interpreter /usr/bin/python3 --timezone America/Chicago --no-wrap-response \
  --deliver discord:<your DM channel id> "*/30 * * * *"
```

Use `--no-wrap-response` on the tick job too, so Hermes does not prepend a header to the delivered text.

### Tick change

The first episode of the local day for a `non_negotiable` item with `daily_time` skips Haiku triage and nudges. Every policy
gate still applies and later episodes keep triage.

## 8. Known limitations

* Not exercised against a real Hermes gateway, Discord, Claude Code, Google Fi gateway or TextNow rig; tests mock every subprocess,
  clock and network call. The exact `HERMES_SESSION_*` values a Discord DM binds on Hermes 0.23.4 were taken from the public
  `gateway.session_context` source, not observed live. Verify with a message in your DM and one in a server.
* Whether Hermes accepts the new `plugins.entries.butler.settings.*` keys without declaring them in `plugin.yaml` `config_schema` was
  not verified (they are read straight from config, like upstream's other settings).
* Escalation is at-most-once by design: if a text or call command dies after sending, nothing retries it (the cost is a possibly
  unsent escalation, never a repeated one).
* Daily items without `daily_time` become due at the first tick after local midnight; use quiet hours or `daily_time`.
* The pre-existing failure `tests/test_phone.py::test_inbound_screening_links_open_plans_and_parks_clean_wake` (LiveKit path) is
  unchanged.
* With `minimal_tools: false`, `butler_phone` still returns masked numbers to the model; leave it at the default.
