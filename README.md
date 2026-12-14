# Telegram Job Saver

Watches the job channels/groups you choose, matches posts against your ordered rules,
and keeps every match in a local review list — optionally re-sending it to
**your Saved Messages** — so you can review and apply later, without scrolling
through dozens of channels.

```
  channels / groups  ──►  rule filter  ──►  local review list  (──► Saved Messages)
   (config.yaml)         (include/exclude)    (--review)            (--save)
```

Runs as **your own user account** (not a bot), so it can read any channel or
group you are already a member of — including private ones.

---

## 1. Install

```bash
python -m venv .venv
# Windows
.venv\Scripts\activate
# Linux / macOS
source .venv/bin/activate

pip install -r requirements.txt
```

## 2. Get your Telegram API credentials

1. Open <https://my.telegram.org> and log in with your phone number.
2. Go to **API development tools** → create an app (any name is fine).
3. Copy **api_id** (a number) and **api_hash** (32 characters).

Put them in `config.yaml`:

```yaml
telegram:
  api_id: 1234567
  api_hash: "0123456789abcdef0123456789abcdef"
  phone: "+251912345678"
```

> Keep `config.yaml` private — it is already in `.gitignore`.

## 3. Log in once

```bash
python main.py --login
```

Enter the code Telegram sends you (and your 2FA password if you have one). This
creates `sessions/jobsaver.session`; you won't be asked again.

## 4. Find your channel IDs

```bash
python main.py --chats
```

```
                    ID  TYPE     USERNAME                     TITLE
----------------------------------------------------------------------
          -1001234567890  channel  python_jobs                  Python Jobs
          -1009876543210  group    —                            Addis Tech Jobs
```

Copy the ones you want into `config.yaml` → `sources`. `@username` also works
for public channels; raw `-100…` ids work for private ones.

You do not have to edit the file by hand — the same lists can be managed from
the terminal (see [Managing sources & rules](#managing-sources--rules-from-the-terminal)).

## 5. Write your rules

```yaml
filters:
  rules:                    # @tier markers group rules; ! marks exclusions
    - "@tier:1"             # one direct positive includes
    - "lead architect"
    - "@tier:1"             # one Tier 1 exclusion excludes if no Tier 1 positive hit
    - "!unpaid"
    - "!internship"
    - "@tier:2"             # later tiers need enough same-polarity matches
    - "python"
    - "django"
    - "backend developer"
    - "!senior-only"
    - "@tier:3"
    - "office assistant"
    - "@tier:4"
    - "w:IT"                # whole word only (never fuzzy)
  tier_min_matches: 2       # distinct hits required in each Tier 2–4 group
  must_include: []          # ALL must match (AND)
```

Tier markers divide the rules into four behavior groups. A Tier 1 positive includes on one match; if no Tier 1 positive matches, one Tier 1 exclusion excludes. In Tiers 2–4, an inclusion or exclusion needs at least `filters.tier_min_matches` distinct matches of that polarity within the same tier. If both positive and negative matches reach the threshold in one later tier, the exclusion wins. If no tier reaches its threshold, the post stays unmatched.
| form | meaning | example |
|---|---|---|
| `python` | substring, case-insensitive by default | matches "Python dev" |
| `"data engineer"` | multi-word substring | matches "Data Engineer" |
| `!internship` | exclusion (a match drops the post) | drops "unpaid internship" |
| `w:IT` | whole word only, **never fuzzy** | matches "IT support", not "with" |
| `!w:IT` | whole-word exclusion | drops "IT admin", keeps "edit" |
| `'re:\bsenior\b'` | regular expression, **never fuzzy** | matches "senior" only |
| `'!re:\bintern\b'` | regex exclusion | drops "intern", keeps "internal" |

`w:` exists for short rules like `IT`. A plain substring match would hit
"w**it**h", "pos**it**ion" and "qual**it**y"; `w:IT` only matches the standalone
word. Both `w:` and `re:` rules are exact on purpose — fuzzy matching is skipped
for them.

Whole-word matching also works for exclusions. For example,
`!w:Needed: female` matches that exact phrase and will not fuzzily match
`Needed: male`.

Set `case_sensitive: true` if you want exact case.

### Fuzzy matching (misspelling tolerance)

Set `filters.fuzzy: true` so plain substring rules also match via approximate
word/phrase matching (RapidFuzz). This catches typos like "pythn",
"djang0", "backend devloper", etc.

```yaml
filters:
  fuzzy: true
  fuzzy_threshold: 70          # 0-100; lower = more lenient
```

| setting | default | meaning |
|---|---|---|
| `filters.fuzzy` | `false` | enable approximate matching for substring rules |
| `filters.fuzzy_threshold` | `70` | minimum fuzzy score (0-100) |

Only plain substring rules get fuzzy matching — `w:`, `re:` and `must_include`
stay exact.

JobSaver counts positive and negative matches separately within each tier.
By default, two same-polarity matches are required in each of Tiers 2–4. Set
`filters.tier_min_matches` to change the threshold.


## 6. Test, then run

```bash
python main.py --dry-run --once   # preview matches as a table, save nothing
python main.py --once             # one real pass
python main.py                    # keep polling every 5 minutes
```

`--dry-run` prints one row per match, so the matched rule is easy to spot:

```
    #  CHANNEL                       MATCHED RULE              LINK
  ---  ----------------------------  ------------------------  ----
    1  GeezJobs - Ethiopia Jobs      software                  https://t.me/geezjobs_ethiopia/26123
    2  Info                          w:IT                      https://t.me/newinfo3/5076
```

Long channel names and long rule lists are ellipsized to keep the columns
aligned; the link is always last and never truncated.

Press `Ctrl+C` to stop.

---

## Managing sources & rules from the terminal

Both lists in `config.yaml` can be edited without opening the file. The commands
write the file in place and **keep all of its comments**, then check the result
still parses before saving.

```bash
python main.py --sources            # show what is watched (same as "list")
python main.py --rules              # show the ordered rules
```

| command | effect |
|---|---|
| `--sources add REF…` | append channels (`@name`, `-100…`, `t.me/…`); duplicates are skipped |
| `--sources set REF…` | replace the whole watched list |
| `--sources remove REF…` | drop exact entries |
| `--rules add RULE…` | append rules at the **end** (currently Tier 4) |
| `--rules set RULE…` | replace the whole rule list in the given order |
| `--rules remove RULE…` | drop exact rules |

```bash
python main.py --sources add "@hahujobs" -1001212256595 "https://t.me/geezjobs_ethiopia"
python main.py --sources set "@hahujobs" "@sabijobs" "@shegarjob"
python main.py --sources remove "@example_jobs_channel"

python main.py --rules add "backend developer" "w:IT" "!internship"
python main.py --rules set "lead architect" "!unpaid" python django
python main.py --rules remove "!internship"
```

Notes:

- Duplicates are compared case-insensitively (`@HaHuJobs` == `@hahujobs`).
- **In PowerShell, always quote `@username`.** A bare `@name` is parsed as
  splatting and silently dropped, so `--sources add "@hahujobs"` works but
  `--sources add @hahujobs` does nothing. `-100…` ids are fine unquoted.
- Use quotes for anything with spaces, for regex rules
  (`'re:\b(?:django|fastapi)\b'`) and for `-100…` ids if your shell complains.
- Add `--once` / `--dry-run` to the same command to scan immediately after the
  edit: `python main.py --sources add "@hahujobs" --dry-run --once`.
- Without a run flag the command only edits the file and exits.

---

## Date windows, checkpoints & read state

### Pick a window

```bash
# everything posted between Nov 1 and Nov 16 (inclusive), then exit
python main.py --from "2026-11-01" --to "2026-11-16 23:59" --once

# only a single day
python main.py --from "2026-11-14" --to "2026-11-15" --once
```

Accepted formats: `2026-11-14`, `2026-11-14 15:34:45`, `2026-11-14T15:34:45+03:00`,
`14.11.2026 15:34`, `now`, `yesterday`. Dates without an offset are read in
`scan.timezone` (default `UTC`).

The same can be set permanently in `config.yaml`:

```yaml
scan:
  from_date: "2026-11-01"
  to_date: null            # null = now
```

`--from` / `--to` on the command line override the config for that run.

### Resume from where it stopped

Every pass stores a **per-chat checkpoint** (the timestamp of the newest message
it finished) in `jobsaver.sqlite3`. If the process stops — Ctrl+C, crash,
reboot, `--once` — the next run continues at that exact second:

```bash
python main.py --once      # stops at 2026-11-14 15:34:45
python main.py --once      # resumes there, nothing is re-saved
```

```bash
python main.py --checkpoint    # inspect the stored progress
```

```
               CHAT ID  SCANNED UP TO                  LAST MSG  TITLE
----------------------------------------------------------------------
        -1001234567890  2026-11-14 15:34:45 UTC            4211  Python Jobs
```

Order of precedence, per chat:

| priority | condition | starts at |
|---|---|---|
| 1 | `--from` / `scan.from_date` set | that date — **overrides the checkpoint** |
| 2 | `scan.resume: true` and a checkpoint exists | the checkpoint |
| 3 | otherwise | only posts newer than the last one seen |

`scan.resume: false` turns the timestamp checkpoint off and falls back to the
message-id cursor (priority 3).

To start over (re-read history, keep the local record):

```bash
python main.py --reset-checkpoint --once
```

Posts already recorded are never recorded twice even after a reset — the
`(chat_id, message_id)` table blocks them.

### Mark as read, or leave unread

Reading a message through the API does **not** mark it as read by itself, so
the default is completely non-intrusive:

| setting | effect |
|---|---|
| `scan.mark_as_read: false` *(default)* / `--keep-unread` | content is read, chats stay **unread** in Telegram |
| `scan.mark_as_read: true` / `--mark-read` | every scanned chat is marked as read up to the last scanned message |

```bash
python main.py --from "2026-11-01" --to "2026-11-16" --mark-read --once
```

A date window that ends in the past only marks messages up to that point, so
anything newer stays unread. `--dry-run` never changes read state and never
advances the per-chat checkpoint — a preview cannot consume posts that a later
real run still needs to see.

### Replace already-saved posts

By default, posts already in `saved_messages` are skipped — even inside an
explicit `--from` window — so re-running never records or re-sends them.

To force a re-send (for example, after you fixed the rules and want the same
window re-evaluated):

```bash
python main.py --from "2026-11-01" --to "2026-11-16" --replace-saved --once
```

This deletes the old `(chat_id, message_id)` record and writes a fresh one with a
new `saved_at` timestamp. Combine with `--dry-run` to preview what would be
re-sent without touching Saved Messages:

```bash
python main.py --from "2026-11-01" --replace-saved --dry-run --once
```

Permanent config: `runtime.replace_saved: true` (CLI `--replace-saved` wins
over the file for that run).

### Clean up duplicate Telegram Saved Messages

The local review database keeps its own records. Preview Telegram Saved
Messages that already have a local record:

```bash
python main.py --cleanup-saved-messages
```

To delete only the matching Telegram copies while keeping every local record:

```bash
python main.py --cleanup-saved-messages --apply-cleanup
```

Forwarded messages match by original chat and post ID. Copies match by the
exact stored `t.me` link. Unmatched Telegram messages and local records remain.

### Windows bigger than one pass

`scan.max_history_messages` (default 2000) caps how much history one pass reads
per chat, to stay gentle on the API. If a window is larger, run it continuously
(omit `--once`) — each pass continues where the previous one ended, so nothing
is skipped:

```bash
python main.py --from "2026-01-01" --to "2026-11-16"
```

With `--once`, raise `scan.max_history_messages` instead.

---

## How it behaves

**No duplicates.** Three guards: a per-chat checkpoint (timestamp + message id)
so a restart continues cleanly, a unique `(chat_id, message_id)` record for
every saved post, and a `was_saved()` check before sending. Restarting is always
safe.

**First run vs. later runs.** With no `from_date` and no checkpoint yet, the
first scan looks at the last `initial_scan_limit` posts (default 200) per chat,
ignoring anything older than `max_age_days` (default 14). After that it resumes
from the checkpoint.

**Saving modes** (`saving.mode`) — only used when sending to Saved Messages is
switched on:

| mode | what lands in Saved Messages |
|---|---|
| `auto` *(default)* | the forwarded post; falls back to a text copy if the channel blocks forwarding |
| `forward` | always a forward — keeps images, formatting, "Forwarded from …" header |
| `copy` | your own message: header + post text + `t.me` link |

With `append_note: true` a short `🔎 matched: python, django` line follows each
saved post, so you know *why* it was kept.

**Local by default.** A match is recorded in `jobsaver.sqlite3` and nothing is
sent anywhere: the bot never writes to your Saved Messages unless you ask.

```bash
python main.py --once            # record matches, send nothing
python main.py --save --once     # ...and also send each match to Saved Messages
```

Set `runtime.save_to_telegram: true` to make sending permanent, or run with
`--save` when you want it for one pass. `--no-save` still works and is the
default.

**Local history.** Every save is also recorded in `jobsaver.sqlite3`:

```bash
python main.py --stats
```

### Review saved matches by deadline, then matched keywords

`python main.py --review` walks saved posts from the soonest deadline to the
latest; posts whose deadline could not be extracted come last. When two posts
share a deadline, the one that matched more keywords is reviewed first, so a
post that hit five rules sits above one that hit one. Each post shows its
deadline, 0–1 score and matched rules, and opens directly in Telegram Desktop
through a `tg://` deep link — nothing is re-sent to Saved Messages during
review.

```bash
python main.py --review

# start with posts whose deadline could not be extracted
python main.py --review --null-first
```

`--null-first` puts unknown-deadline posts first, ordered by posting date
(oldest first). Each heading shows its match score, matched rule, deadline,
and posting date:

```
[1/395] id=17 Shegerjobs.com matched=agent_filter_jobs: INCLUDE score=0.88 deadline=unknown posted=2026-11-16
  https://t.me/shegerjobs/18067
```

`matched=` is the rule that put the post in the list (`w:IT`, `Computer
Science`, …); `id=` is the row id to use with `--tailor` / `--note`.

| key | action |
|---|---|
| `Enter` / `o` | open the current post in Telegram Desktop |
| `n` | skip this post but open the next one in Telegram Desktop |
| `+` | next post (nothing opened, nothing deleted) |
| `z` | archive this post and open the next one |
| `x` | move the current post to Trash and open the next one |
| `d` | move the current post to Trash |
| `u` | undo the most recent Trash action when its Undo button is available |
| `q` | quit |
| `a` `l` `j` `s` `p` | apply / letter-only / job note / show text / paste a post — see [From review to a tailored CV and a job note](#from-review-to-a-tailored-cv-and-a-job-note) |

If the Telegram app is not registered for `tg://` links, the post opens in your
browser instead. Matches are recorded locally by default, so `--review` is where
everything lands; `--save` additionally mirrors each match to Saved Messages.

### Archive posts you don't want in the way

`z` files the current post away: it disappears from the normal review, but
nothing is deleted — the text, link and deadline stay in the database. Archived
posts never show up in `--review` or `--review --null-first`.

```bash
python main.py --archive         # walk the archived posts (implies --review)
```

The archive view uses the same keys and walks the most recently archived post
first. There `z` does the opposite: it puts the post back into the normal review
list. `python main.py --stats` shows how many posts are archived.

Archive is not a second database and not a separate file — it is one column on
`saved_messages` — so `--tailor`, `--note` and the vault notes work exactly the
same for an archived post.

### Restore posts moved to Trash

`x` and `d` move a post to Trash instead of permanently removing its record.
The original link, matched rule, dates and other metadata stay in the database,
and trashed posts remain deduplicated during later scans. Trashing a post also
deletes the tailored documents, job note, and stored posting text generated for
it, so deleted jobs do not leave orphan files behind. Open `python main.py
--web` and choose **Trash** to review and restore them. Restoring a post returns
it to its previous active or archived state.

### Open the review UI from another device

The web UI listens on all interfaces by default. Run `python main.py --web` and
open one of the printed LAN device URLs from a phone or another computer on the
same network. To restrict the UI to this computer, run:

```bash
python main.py --web --web-private
```

The output lists `0.0.0.0` as the bind address. That is the listening address;
use a printed LAN IP URL on other devices. Every URL contains a random access
token, so share it only with devices you trust. If a device cannot connect,
allow the selected port (8765 by default) through this computer's firewall for
your private network. `--web-host HOST` can bind to a specific interface.

The review card shows the original Telegram post text, including emojis and
links, without loading its images or videos. Use **Previous (-)** and **Next (+)**
or press those keys to move through the current filtered list. Trashing a job
skips the confirmation and offers an **Undo trash** button on the next page.
In the web review, use **Focus (f)** to keep a job in a separate short list for jobs needing attention.
Set **Remind me by** on a job to add it to Focus with a date; the Focus tab shows
how many reminders are due today or overdue, and lists dated reminders first.
Removing a job from Focus clears its reminder. Marking a job as applied also
clears its reminder and removes it from Focus, and archives every similar post
in the same group so the whole duplicate set leaves the active list.
The Active web review also has **Clear filters** and a bulk overdue cleanup. Choose how
many weeks past the deadline a job must be; hidden and already trashed jobs are
left alone. Trashed jobs can be restored from the Trash tab.
The web header on every page includes **Clean all specific folders**, which
deletes everything under `CV/specific`, `CoverLetters/specific`, and
`pdf/specific`; each artifact also has its own **Clean** button. A job's
**Last run produced** card adds **Clean this job's files**, which deletes only
that job's tailored CV/letter/PDF and keeps the note and posting text. The
review filter includes a calendar deadline picker and quick **Today**,
**Tomorrow**, and **After Tomorrow** links.
When a post has similar matches, **Trash all similar** (`t`) moves that group to
Trash. Active posts whose content is at least 90% similar and whose job titles are
compatible are consolidated into one representative. Deadline dates and links
do not count against similarity. A standalone post can be grouped with the same
job inside a longer digest; the standalone version is preferred. The **Similar
hidden** tab keeps every grouped post available for inspection. Use **Keep
separate in Active** when two posts are similar but describe different jobs;
this exception is stored with the job.
Tailoring, letter, and note actions enter a one-at-a-time queue and open their
status in a new browser tab, leaving the review page available. Queued tasks
start automatically when the current task finishes. After tailoring, JobSaver
uses the local model to identify the role and employer, then files the generated
CV and letters under `documents/CV/specific`, `documents/pdf/specific`, and
`documents/CoverLetters/specific`. Existing application files are kept under
unique names, so later tailoring runs do not wait for replacement approval.
The tailoring agent itself remains responsible only for producing the CV and
letters. The read-only documented check opens separately and does not write
files.
Rule analysis also offers an undo action after moving a saved false positive to
Trash. Trash, next and deadline actions update
the review card in place, keeping the current scroll position. The note form
lets you choose a status from the job-note template and an application date.
Selecting `applied` moves the saved post to Archive so it leaves the active
review list. Adding a cover letter remains a separate explicit action.
When you mark a job applied with its cover letter, JobSaver passes the exact
tailored Markdown letter saved for that posting. If no matching letter was
saved, the action stops before creating an applied note.

### In-person versus online applications

Jobs default to an **online** application. On a job card choose **Mark as
in-person application**; the job then appears on the **In person** page, linked
from the web header and the view tabs. That page lists every in-person job with
its tailored CV and cover-letter files, each with open, open-folder, and clean
actions, plus **Mark as online** to move it back. Marked jobs keep an `in person`
badge on their review card. The page only ever shows jobs you explicitly marked;
everything else stays online.

Open **Rule analysis** in the web header to inspect scanned posts by Included,
Excluded, or Unmatched result. The audit stores the original post text, every
matched rule, and the reason for the decision. Edit the ordered rules there and
reevaluate old audit records; saved posts rejected by the rules are hidden from
the active list, and posts that now match are shown again. Archived and trashed
posts keep those states. Unsaved included posts can be added to review from the
analysis page, and false positives can be moved to Trash without losing their
audit history.
After editing `filters.rules` in a text editor, run
`python main.py --reevaluate-rules` to reapply the current rules to stored audit
posts, refresh matched-rule details, and update which saved jobs appear in the
active list. This does not fetch Telegram history or call the AI classifier; it
exits after the rules have been reapplied.
Future scans are audited automatically. Use the historical date-range audit on
that page to fetch and analyze posts scanned before this audit feature existed;
it does not alter scan checkpoints or send anything to Saved Messages.

### Profile-aware AI filter

Scans use `filters.rules` by default. To opt in to profile-aware model
classification for a particular scan or web server, add `--use-ai-filter`:

```powershell
python main.py --once --use-ai-filter
python main.py --web --use-ai-filter
```

The classifier uses the base CV and raw-record profile, with the current
`filters.rules` from `config.yaml` as preference context; there is no copied
rule list to keep synchronized. Run a local `llama-server` at the configured
endpoint (default `http://127.0.0.1:1235/v1`) to use it:

```yaml
ai_filter:
  enabled: false   # model use is opted into per run with --use-ai-filter
  minimum_score: 0.70
```

The model returns only a 0–1 match score. Python makes the include/exclude
decision using `ai_filter.minimum_score`: raise it to narrow the saved list,
lower it to include more adjacent roles. The default is `0.70`. The review
queue sorts by deadline, then by the number of matched keywords; score is shown
but only used after those keys tie. The Rule analysis page shows each post's
score and has a slider for this cutoff. Applying it immediately reclassifies
scored audit posts, updates the active review queue, and opens the refreshed
list without another model run. Jobs intentionally archived or moved to Trash
stay there.

If the model server or agent is unavailable during an opted-in scan, JobSaver
logs one warning and continues with keyword rules. Historical audits follow the
same setting. The Rule analysis page's **Reevaluate** button and
`--reevaluate-rules` command always use keyword rules only.

### Prepare the local agents before job work

Before fetching, tailoring, or writing a job note, JobSaver checks the relevant
agent's saved context against its current source files. It reports whether the
context is current; when it is stale, it shows why and refreshes it before the
job operation. A current context is reused. Tailor and note actions also check
that the required model server is reachable and show how to start it if not.

To check all three agents up front and then start a scan, run:

```powershell
python main.py --prepare-agents --once
```

This checks the AI classifier profile with the current ordered rules, then
checks `agent_tailer` and `agent_jobnote`. Stale contexts are refreshed before
the scan. With `--once`, one scan starts after preparation; without it, the
normal continuous scan starts. If a required preparation fails, that requested
work does not start. Each agent rebuilds its cached context only when its
inputs changed.

You can also prepare them individually from PowerShell:

```powershell
& "..\..\15 - Career & Portfolio\agent_filter_jobs\prepare.ps1"
& "..\..\15 - Career & Portfolio\agent_tailer\prepare.ps1"
& "..\agent_jobnote\prepare.ps1"
```

### Online models for the tailor (OpenRouter)

The tailor can use an OpenAI-compatible online provider before the local
`llama-server`. Set it up once from the review UI: **Tailor models** in the
header (or `/tailor-models?t=...`) stores the base URL, model ids, and any
number of API keys in `15 - Career & Portfolio/agent_tailer/online.json`
(git-ignored). **Test each key** sends one tiny request per key and reports
auth/quota status. Keys are only ever displayed masked.

The pipeline runs the tailor's normal `run.py`, so it inherits the choice:

1. The saved models are tried in order, top to bottom. For each model every
   saved key is tried in order before moving to the next model.
2. A key that reports 401/402 or quota/credit wording is skipped for the rest
   of the run; the next key is used.
3. A region-locked, unknown, or upstream rate-limited model is skipped after
   one request; the next model is tried.
4. When every online target fails, the local `llama-server` is used. The review
   header and the run page show **online quota exhausted — using local**.
5. If the local server is also down, the run stops with one log message that
   names both failures.

The last routing decision comes from
`agent_tailer/context/online_status.json`; the header chip and run page read
it directly. Without the browser:

```powershell
cd "..\..\15 - Career & Portfolio\agent_tailer"
python run.py --online-status
python run.py --online-test
python run.py --online-mode local --posting job.txt   # force one run local
```

Keep keys out of git: `online.json` is ignored, `online.example.json` is the
template to commit.

---

## From review to a tailored CV and a job note

`--review` is also the hand-off to the two local agents that already live in the
vault. Nothing about them is re-implemented here: this program writes the post
text to a file and runs their normal one-shot entry points, streaming their
output back into the review window. There is no second window to close — the
agent runs where you are standing and the review prompt comes back on its own.

```
--review ──► a / l ──► paste the FULL posting (EOF)
                            │
                            ▼
                 _pipeline/inbox/<stamp>-<slug>.md  (full text + link/channel/posted)
                            │
                            ▼
            agent_tailer/run.py --posting <file>
                  (CV + cover letter, or letter only)
                            │
                            ▼
           a / r / s / n ──► agent_jobnote/run.py --posting <file>
                  (applied, or research-only)
```

**The Telegram post is only a teaser.** The saved row holds a short summary that
links to the real listing, and the database deliberately stores metadata only
(no post text, no schema change, no re-saving). So the apply flow asks you to
open the link, copy the listing, and paste it into the terminal. That pasted
text is what both agents receive; the link, channel and posted date still come
from the saved Telegram row.

```
a ─► paste the FULL posting (open the link), then a line with only  EOF
      (type EOF straight away to use the short Telegram text instead)
        │
        ▼
   already in the vault? ─► agent_jobnote --match (read-only, no model)
        │  strong match: the note path, org/role/status/deadline, score
        ▼
   tailor the CV + cover letter? [Y/n] ─► run agent_tailer inline, then come back
                                        └─ n ─► straight to the next question
        ▼
   record it?  a = applied · r = researching · u = update existing · n = no record
```

After you paste, the pipeline asks `agent_jobnote` whether this posting already
has a note (its own fuzzy matcher, no model call) and prints the result before
anything runs:

```
  ! already in the vault: 25 - Opportunities Pipeline/Jobs & Internships/Technical Officer — Bio Safe Trading PLC.md
    Bio Safe Trading PLC | Technical Officer | status applied | deadline 2026-11-20 | score 10/10
    the note agent will not create a second note for this job
```

A strong match is a warning, not a block: you can still tailor a fresh CV, and
the note step then offers `u = update` in addition to the usual choices. Without
`u`, the note agent reports `EXISTS`, writes nothing, and the bridge records the
existing note as `in vault` on that review line (badge) instead of `noted`.

| key | action |
|---|---|
| `a` | Apply: paste the full posting, ask whether to tailor, then ask how to record it. |
| `l` | Same, cover letter only (`agent_tailer --letter-only`): no CV, no PDF. |
| `j` | Write the job note for the current post without tailoring (still asks for the full text). |
| `t` | Alias for `a` (kept from the first version of this section). |
| `s` | Show the current post's text (first 60 lines) without leaving the review. |
| `p` | Paste a posting that is not in the list; finish with a line containing `EOF`. Use it for a multi-line paste. |
| *(free text)* | A long single-line paste at the prompt is treated as `p`, as long as it is longer than one command word. |

Paste a multi-line listing and finish it with a line containing only `EOF`
(`:END`, `###END` and `---END---` work too). If you paste nothing at all, the
short Telegram text is used as a fallback and you are told so — good enough for
a quick research note, rarely good enough for a CV.

| choice | result |
|---|---|
| `a` | `agent_jobnote --cover-letter`: the letter that was just written is copied into the note, `status: applied`, submission date set. If no letter was tailored in this run, you are asked once before the *current* master letter is copied. |
| `r` | Research note: the description block is filled, the letter block stays empty. |
| `u` | Only offered when a note already exists: `agent_jobnote --update` rewrites that note in place. If it is currently `applied` and no fresh letter was tailored, you are asked once first. |
| `n` | Nothing is written to the vault. |

If `agent_tailer` fails (model server down, unusable output, non-zero exit),
nothing is recorded in the vault and the review simply continues.

The same flow without prompts — the full text now has to come from you here as
well, as a file or on stdin, because the saved post is only the teaser:

```bash
python main.py --pipeline-check                            # agent paths + model server status
python main.py --tailor 42 --posting-file full-posting.txt # id= from a --review line
python main.py --tailor 42 --posting-file -                # pipe the listing in
python main.py --tailor 42 --posting-file - --letter-only  # letter only
python main.py --tailor 42 --posting-file - --note-mode none  # tailer only
python main.py --note 42 --posting-file -                  # note only
python main.py --note 42 --posting-file - --note-mode applied # note + the current letter
python main.py --note 42 --posting-file - --update         # rewrite the note that exists
python main.py --tailor 42 --from-telegram                 # short text on purpose
```

Without `--posting-file` or `--from-telegram` these commands stop and show the
options instead of quietly tailoring against a teaser.

Files this bridge writes:

| path | content |
|---|---|
| `_pipeline/inbox/<stamp>-<slug>.md` | the exact post text handed to both agents, plus `Posting:` / `Channel:` / `Posted:` lines |
| `_pipeline/state.json` | which posts were tailored/noted, whether they were marked applied, and which already-existing note a post matched (`duplicate`) |

`_pipeline/` is git-ignored. The two agents keep their own artifacts and their
own write sandboxes: `agent_tailer/out/`, `agent_jobnote/out/`, and the vault
note itself.

Both agents need `llama-server` on `http://127.0.0.1:1234/v1` (or
`LLAMA_SERVER_URL`, which both agents and `--pipeline-check` read). The review
list itself only needs Telegram.

Running from WSL against a server started in Windows? `127.0.0.1` inside WSL is
the Linux guest, not Windows, so point at the host instead:

```bash
export LLAMA_SERVER_URL="http://$(cat /etc/hostname).local:1234/v1"
```

`--pipeline-check` prints which endpoint it probed, so this shows up immediately.

Moved a folder? Point the bridge at it instead of editing the file:

```bash
PIPELINE_TAILER_DIR="D:\...\agent_tailer"
PIPELINE_JOBNOTE_DIR="D:\...\agent_jobnote"
PIPELINE_PYTHON="C:\...\python.exe"
```

---

## Configuration reference

| Key | Default | Meaning |
|---|---|---|
| `telegram.api_id` / `api_hash` / `phone` | — | credentials from my.telegram.org |
| `telegram.session_dir` | `sessions` | where the login session is stored |
| `sources` | — | list of channels/groups (`@name`, `-100…`, `t.me/…`) — edit with `--sources add/set/remove` |
| `filters.rules` | — | ordered rules grouped by `@tier:1`–`@tier:4` markers — edit with `--rules add/set/remove` |
| `filters.tier_min_matches` | `2` | same-polarity hits required in each Tier 2–4 group |
| `filters.must_include` | `[]` | AND list — all must appear literally |
| `filters.exclude_symbol` | `!` | prefix marking an exclusion rule |
| `filters.case_sensitive` | `false` | exact case matching |
| `filters.fuzzy` | `false` | approximate matching for substring rules (misspelling tolerance) |
| `filters.fuzzy_threshold` | `70` | minimum fuzzy score, 0-100 |
| `saving.mode` | `auto` | `auto` / `forward` / `copy` |
| `saving.destination` | `me` | `me` = Saved Messages |
| `saving.include_link` | `true` | add link in copy mode |
| `saving.append_note` | `false` | append the "matched: …" line (forward mode) |
| `saving.header` | `🎯 {channel} · {date}` | copy-mode header template |
| `scan.from_date` | `null` | start of the window (overrides the checkpoint) |
| `scan.to_date` | `null` | end of the window, inclusive (`null` = now) |
| `scan.resume` | `true` | continue from the stored per-chat checkpoint |
| `scan.timezone` | `UTC` | zone for dates without an offset (IANA name) |
| `scan.mark_as_read` | `false` | `false` leaves scanned chats unread |
| `scan.max_history_messages` | `2000` | cap per chat per pass in window mode |
| `runtime.poll_interval_seconds` | `300` | polling frequency |
| `runtime.initial_scan_limit` | `200` | posts examined per chat on the first run |
| `runtime.max_messages_per_poll` | `100` | posts handled per chat per cycle |
| `runtime.max_age_days` | `14` | ignore older posts (`0` = no limit) |
| `runtime.dry_run` | `false` | never save, only print |
| `runtime.save_to_telegram` | `false` | also send each match to Saved Messages (`--save`) |
| `runtime.replace_saved` | `false` | re-send posts already in Saved Messages |
| `storage.database` | `jobsaver.sqlite3` | dedupe/history database |
| `storage.log_file` | `logs/jobsaver.log` | rotating log file |

Any string in the config can reference an environment variable:
`api_hash: "${TG_API_HASH}"`.

Relative paths (`session_dir`, `database`, `log_file`) are resolved against the
directory containing the config file, so the program behaves the same no matter
where you launch it from.

---

## Keeping it running (Windows)

Option A — Task Scheduler:
1. Create Task → *Run whether user is logged on or not*
2. Program: `C:\...\Ai_parser_telegram_jobs\.venv\Scripts\python.exe`
3. Arguments: `main.py`
4. Start in: `C:\...\Ai_parser_telegram_jobs`
5. Trigger: *At startup*, and tick "Restart the task if it fails".

Option B — `run.bat` (double-click and leave the window open):

```bat
@echo off
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (.venv\Scripts\python.exe main.py %*) else (python main.py %*)
pause
```

Linux/macOS: `./run.sh`, or a `systemd --user` service / `tmux` session.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `Cannot resolve source '…'` | You're not a member of that chat, or the id is wrong. Run `python main.py --chats` and copy the **ID** column exactly. |
| Nothing is saved, no errors | Run `python main.py --dry-run -v` — it prints every post it looks at and why each one was skipped (`excluded by …`, `missing:…`). Also check `max_age_days` and `initial_scan_limit`. |
| `FloodWaitError` | The client sleeps automatically; long waits are logged. Raise `poll_interval_seconds`. |
| `Server sent a very old message with ID … ignoring` | Telethon dropped a queued update: while `--review` sits at the prompt the update loop is blocked, and anything older than a few minutes is discarded when it resumes. History comes from `get_messages`, so nothing is missed. Hidden on the console, kept in `logs/jobsaver.log`. |
| Forwarding fails | The channel protects its content. `mode: auto` falls back to a text copy; use `mode: copy` to always copy. |
| Session lost / `AuthKeyUnregistered` | Delete `sessions/jobsaver.session` and run `python main.py --login` again. |
| Want to re-check old posts | `python main.py --reset-checkpoint --once`, or give an explicit `--from` date. |
| Scan stops immediately | A past `scan.to_date` (or `--to`) finishes and exits by design. Set `null` / drop `--to` for continuous polling. |
| Wrong hours in checkpoints | Dates without an offset use `scan.timezone`. Set it to your zone (e.g. `Africa/Addis_Ababa`). |
| `needs the 'tzdata' package` | `pip install tzdata` (required on Windows for non-UTC zones). |

### Notes

* Never commit `config.yaml`, `*.session`, or `jobsaver.sqlite3` — they contain
  your credentials and message history.
* This uses your personal account. Extremely aggressive polling is not needed
  (300s is plenty for job channels) and can trigger Telegram rate limits.
* Run one instance per session file; a second instance will conflict on the
  SQLite database and the session.
