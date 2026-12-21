# gozcu design

`gozcu` ("lookout" in Turkish) is a personal Claude Code plugin that researches how leading tech companies use AI across the product lifecycle and reports what changed since the last scan. Everything except the name is in English. Reports and chat summaries are written in the language chosen in settings (`en` default, `tr` optional).

This document is the contract every part of the plugin follows. If code and this document disagree, fix one of them in the same change.

## Principles

- **Delta first.** A scan reports only what is new or changed since the last scan, checked against a claim ledger.
- **Every figure is sourced and labelled.** Each claim carries a URL and one source label: company claim, vendor claim, independent, unverified.
- **Deterministic checks around the model.** Feed collection, ledger merge and report validation are done by `tools/gozcu.py` (Python stdlib only), not by the model.
- **Private by default.** Search queries never contain personal data, employer names or anything from `profile.md`. The profile is read only by the writer, locally.
- **No dependency on any other plugin or project.** Only web search and web fetch.

## Layout

```
gozcu/                              (this repository)
  .claude-plugin/plugin.json
  .claude-plugin/marketplace.json
  skills/scan/SKILL.md              /gozcu:scan
  skills/deep/SKILL.md              /gozcu:deep
  skills/config/SKILL.md            /gozcu:config
  skills/publish/SKILL.md           /gozcu:publish
  agents/researcher.md              gozcu:researcher
  agents/writer.md                  gozcu:writer
  agents/editor.md                  gozcu:editor
  tools/gozcu.py                    CLI, stdlib only, Python >= 3.10
  tools/page.css                    news page stylesheet, inlined by `publish`
  tools/test_gozcu.py               unittest, no network
  tools/fixtures/                   feed fixtures for tests
  defaults/config.json
  defaults/topics.json
  defaults/sources.json
  defaults/profile.example.md
  docs/design.md
  README.md, LICENSE (MIT), .gitignore

~/.gozcu/                           (data home; override with GOZCU_HOME)
  config.json  topics.json  sources.json  profile.md
  ledger.jsonl                      all known claims
  state.json                        {"last_scan": "YYYY-MM-DD" | null, "topic_last_scan": {topic: date}, "runs": [run ids]}
  runs/<run_id>/
    run.json
    candidates.json                 feed items in the window: {"items", "unmatched", "failed"}
    candidates/<topic>.md           compact per-topic candidate lists written by `feeds`
    candidates/unmatched.md         items no topic keyword matched (with source topic hints)
    context/<topic>.md              known claims per topic, written by run-open
    context/<topic>.sources.md      sources of the topic without a feed (check by hand), written by run-open
    notes/<topic or angle>.md       researcher notes
    claims/<topic or angle>.jsonl   researcher claims, one file per researcher
    report.md
    page.<lang>.json                news page content written by gozcu:editor
    page.<lang>.html                rendered news page
  reports/<run_id>.md               copy of each finished report
  reports/<run_id>.html             published news page (<run_id>.<lang>.html when lang differs from the run language)
  reports/archive.js                past editions per language, read by every page's sidebar
```

Skills and agents call the tool as `python3 "${CLAUDE_PLUGIN_ROOT}/tools/gozcu.py" <command>`.

## Settings: `config.json`

```json
{
  "language": "en",
  "default_lookback_days": 30,
  "max_researchers": 5,
  "feed_timeout_seconds": 10,
  "max_candidates_per_topic": 40
}
```

- `language`: `en` or `tr`. Controls the report and the chat summary. Notes and ledger stay in English.
- `default_lookback_days`: window for the first scan when `state.last_scan` is null, and for `--days` default in deep mode.
- `max_researchers`: upper bound on parallel researcher agents per run.
- `max_candidates_per_topic`: cap on lines in each `candidates/<topic>.md` (positive integer, default 40).

## Topics: `topics.json`

```json
[
  {
    "id": "scope-design",
    "title": "Scope, specs and design",
    "description": "...",
    "key_questions": ["..."],
    "companies": ["Google", "..."],
    "keywords": ["spec-driven", "PRD", "Figma", "..."]
  }
]
```

Default topic ids (fixed): `scope-design`, `build-review-test`, `production-insight`, `developer-practice`, `mobile`. `keywords` are case-insensitive and matched by `feeds` on word boundaries (`prd` matches "a PRD." but not "prdx").

## Sources: `sources.json`

```json
[
  {
    "id": "android-developers-blog",
    "name": "Android Developers Blog",
    "url": "https://android-developers.googleblog.com/",
    "feed_url": "https://... (RSS or Atom) or null",
    "kind": "company-blog | vendor-changelog | newsletter | research | report",
    "topics": ["mobile", "build-review-test"],
    "topical": true,
    "company": "Google"
  }
]
```

`topical` is optional (default false). Set it only on feeds that are narrowly about their `topics` (a release feed of one tool, a coding-agent changelog); the source's `topics` then count for every item. Broad blogs leave it off and their `topics` are only hints. Sources with `feed_url` are read by `feeds`. Sources without a feed are passed to researchers as places to check.

## Ledger: `ledger.jsonl` and `claims/*.jsonl`

One JSON object per line. Researchers write claims without `id`, `status` or `run`; `ledger merge` fills them.

```json
{
  "id": "c-1a2b3c4d",
  "topic": "build-review-test",
  "company": "Uber",
  "claim": "uReview reviews over 90% of ~65K weekly diffs; 75% of comments rated useful.",
  "figure": "75% useful",
  "url": "https://www.uber.com/blog/ureview/",
  "label": "company",
  "published": "2025-08-12",
  "found": "2026-12-19",
  "status": "active",
  "supersedes": null,
  "run": "2026-12-19-baseline"
}
```

- `label`: `company` | `vendor` | `independent` | `unverified`.
- `published`: date of the source, `YYYY-MM-DD`, or null if unknown.
- `figure`: the key number as written, or null.
- `status`: `active` | `superseded` | `disputed`.
- `supersedes`: id of an older ledger claim this one replaces or contradicts. On merge the older claim's status becomes `superseded` (or `disputed` when the new claim has `"relation": "disputes"`).
- Optional researcher field `relation`: `new` (default) | `updates` | `disputes`.
- `id` = `c-` + first 8 hex of sha1 of `normalized(url) + "|" + company.lower() + "|" + (figure or claim).lower()`. Same id means duplicate; merge skips it.

## CLI: `tools/gozcu.py`

All commands print JSON to stdout on success (exit 0) and a plain-English error to stderr on failure (exit 1 for validation failures, 2 for usage or environment errors).

| Command | Behaviour |
|---|---|
| `init` | Create data home and subfolders; copy `defaults/*.json` and `profile.example.md` → `profile.md` only if missing. Idempotent. Prints `{"home": ..., "created": [...]}`. |
| `config get [key]` | Print the whole config or one key. |
| `config set <key> <value>` | Validate (`language` ∈ {en, tr}; integers for numeric keys) and save. |
| `run-open --mode scan\|deep [--days N] [--topic ID ...] (--question TEXT \| --question-file PATH)` | Create `runs/<run_id>/` with subfolders and `run.json`. `run_id` = `YYYY-MM-DD-scan` or `YYYY-MM-DD-deep-<slug>` (add `-2`, `-3` if taken). `--topic` ids must match `^[a-z0-9][a-z0-9-]*$` and exist in `topics.json`. `--question` and `--question-file` (UTF-8, stripped) are mutually exclusive; deep needs one of them. Scan window: with `--days`, `since` = today − N. Without it, `since` = the earliest, over the selected topics, of `max(topic_last_scan[t], last_scan)` (whichever exist), falling back to today − `default_lookback_days` for a topic with neither; `until` = today. Deep window: today − (`--days` or `default_lookback_days`)… today, but researchers may cite older background. `run.json` records `partial` (scan that does not cover all topics in `topics.json`) and `days_override` (`--days` given). Writes `context/<topic>.md` for each selected topic (scan) from the newest 50 active ledger claims, and `context/<topic>.sources.md` listing the topic's sources without `feed_url` (`- <id> — <name> — <url>`, or a `(none: …)` line). Prints run.json content plus absolute paths `home`, `run_dir`, `notes_dir`, `claims_dir`, `context_dir`, `candidates_dir`, `report_path`, and `language`. |
| `feeds --run ID` | Fetch every source `feed_url` (RSS 2.0 and Atom) in parallel (8 workers, 90 s overall deadline; unfinished sources are reported failed with error `deadline`). Only `http`/`https` URLs, unless env `GOZCU_ALLOW_FILE_URLS=1` (tests). Feeds whose decoded text (BOM or XML-declared encoding, so UTF-16 is covered) contains `<!DOCTYPE` or `<!ENTITY` are refused; a response over 5 MB is failed with `too large`. Keep items dated inside the window. An item's `topics` come only from keyword hits (word boundary, lowercase) in title + summary, plus the source's own `topics` when the source is `topical`. Items are deduplicated by URL; topics from every source that carried the URL are merged. Items with no topic go to `unmatched` with `hint_topics` = the source topics. Writes `candidates.json` `{"items": [{"source", "title", "url", "published", "topics"}], "unmatched": [{..., "hint_topics"}], "failed": [{"source", "error"}]}` and compact lists under `candidates/`: one `<topic>.md` per topic id in `run.json` `topics` (even if empty), `unmatched.md` (cap 60) and, for a deep run with no topics, `all.md` (cap 60). Per-topic header `# <topic> — N items (showing M)`, then `- YYYY-MM-DD \| <source id> \| <title> \| <url>` newest first, capped at `max_candidates_per_topic`; `unmatched.md` lines add ` \| hint: t1,t2`. Newlines and pipes are stripped from titles. Network errors are non-fatal. Prints `sources_fetched`, `items` (matched + unmatched), `matched`, `unmatched`, `per_topic` {topic: count}, `undated`, `failed`, `failed_sources`, `candidates_path`, `candidates_dir`. |
| `ledger context --topic ID [--limit N]` | Print the newest N (default 50, same as the run-open context files) active claims for a topic as markdown bullets (`- [label] company: claim (url, published) id`). |
| `ledger merge --run ID` | Read `claims/*.jsonl`, validate each line (required: topic, company, claim, url, label; url http(s); label valid; date format), report invalid lines with file:line, skip duplicates, apply `supersedes`, append to ledger with `found`=today and `run`. Prints `{"added", "duplicates", "superseded", "disputed", "added_ids", "superseded_ids", "disputed_ids", "invalid": [...]}`. Exit 1 if any invalid line (valid lines are still merged). |
| `ledger import --file PATH --run ID` | Same validation and merge for an arbitrary jsonl file (used for seeding). |
| `ledger show --run ID` | Print markdown: every ledger claim with `run == ID`, then the older claims they supersede or dispute with their current status. Line format `- c-xxxxxxxx [label] Company: claim (figure) — url (published) {status}`; `(figure)` is omitted when null, `published` is `n/a` when unknown. Replaces reading `ledger.jsonl` directly. |
| `notes-check --run ID` | For each `notes/*.md`: requires a `## Checked` section; counts its `- search:` lines (case-insensitive, `-` or `*` bullets) and collects ids from `- source: <id>` lines. Scan mode, file named after a topic: needs at least max(3, ⌈companies/3⌉) searches and every source of that topic without `feed_url`; other files (deep angles, grouped names): at least 3 searches. No notes files is a problem. Prints `{"ok", "problems": [{"file", "message"}]}`; exit 1 if not ok. |
| `check --run ID` | Validate `report.md` (see below). Prints `{"ok": bool, "problems": [...]}`; exit 1 if not ok. |
| `publish [--run ID] [--lang en\|tr] [--plan] [--open]` | Default run: the last id in `state.runs`; default language: config `language`. `--plan` prints `run_id`, `mode`, `language`, `run_language`, `report`, `notes`, `page_json`, `page_html`, `published` and stops. Otherwise: requires `check` to pass, reads `runs/<id>/page.<lang>.json`, validates it (see News page) and on success writes `page.<lang>.html` and the copy under `reports/`; `--open` opens the copy in the default browser. Prints `{"ok", "run_id", "language", "page_html", "published", "opened"}`; exit 1 with `{"ok": false, "problems": [{"path", "message"}]}`. |
| `run-close --run ID` | Requires `check` to pass. Copy report to `reports/<run_id>.md`; append run id to `state.runs`; for scan mode without `--days`: if the scan covered all topics set `state.last_scan` = run `until`, otherwise (partial) set `state.topic_last_scan[topic]` = `until` for each covered topic. A scan with `--days` changes neither. Deep mode changes neither. Prints paths and the resulting `last_scan` and `topic_last_scan`. |

`--run` values (every command, and `ledger import --run`) must match `^[0-9a-z][0-9a-z-]*$`, otherwise exit 2. Claims and candidates files are read with `errors="replace"`; unreadable or malformed lines become `invalid` entries (or a check problem), never a traceback.

## Report format and `check` rules

Section headings by mode and language (exact `## ` headings, in this order):

| Mode | en | tr |
|---|---|---|
| scan | Summary · New developments · Changed or invalidated claims · What it means for you · Watch list · Sources | Özet · Yeni gelişmeler · Değişen ya da geçersizleşen iddialar · Senin için ne anlama geliyor · İzlenecekler · Kaynaklar |
| deep | Summary · Findings · What it means for you · Open questions · Sources | Özet · Bulgular · Senin için ne anlama geliyor · Açık sorular · Kaynaklar |

Source label tags in report text:

| label | en | tr |
|---|---|---|
| company | `[company claim]` | `[şirket beyanı]` |
| vendor | `[vendor claim]` | `[satıcı beyanı]` |
| independent | `[independent]` | `[bağımsız]` |
| unverified | `[unverified]` | `[doğrulanmamış]` |

`check` rules:
1. The report starts with a `# ` title and contains all required `## ` headings for its mode and language, in order.
2. Outside the Sources section, every paragraph or list item that contains a figure (a digit followed by `%`, `x`/`×`, or a number ≥ 2 digits that is not a year 1990–2099 and not inside a link) contains at least one markdown link `](http` and at least one label tag of the run language.
3. Every link URL in the report is either in the ledger, in `claims/*.jsonl`, in `candidates.json`, or listed under Sources.
4. Scan mode: "Changed or invalidated claims" section is either non-empty with ledger ids (`c-xxxxxxxx`) or contains the single line `None.` / `Yok.`. If the ledger holds claims with `run == ID` and a non-null `supersedes`, `None.`/`Yok.` is invalid and every one of those `supersedes` ids must appear in the section; the problem lists the missing ids.
5. No line contains text from the `profile.md` file's lines marked private (lines matching `^\s*(?:[-*+]\s+)?private:\s*(.+)`, case-insensitive, so `private: x` and `- private: x` both work; the captured text is protected).

## News page: `page.<lang>.json` and `publish`

`gozcu:editor` turns `report.md` into page content; `publish` validates and renders it with a fixed template (`tools/page.css` inlined, all text HTML-escaped, links only from validated URLs). Schema (all strings plain text):

```json
{
  "language": "en|tr",
  "brief": "…",
  "lead": {"kicker", "headline", "dek"?, "note"?, "paragraphs": [..], "bullets"?: [..],
           "stats"?: [{"value", "caption"}], "source": {"title", "url", "date"?}, "label"} | null,
  "stories": [same shape as lead],
  "implications": {"note"?, "items": [{"text", "label"?}]},
  "corrections": [{"old_id", "new_id"?, "kind": "superseded|disputed", "old", "new",
                   "old_source"?: {"title", "url"}, "new_source": {"title", "url"}, "label"}],
  "watch": [{"title", "text"}],
  "quiet": [{"title", "text"}],
  "sources": [{"title", "url", "label", "date"?}]
}
```

`publish` validation:
1. Shape: required fields, plain text (no HTML tags), length caps, at most 8 stories, 4 stats per story, 6 implications.
2. `language` equals the page language; `label` ∈ company, vendor, independent, unverified; `date` is `YYYY-MM-DD` or null.
3. Every URL appears in `report.md`.
4. Every figure (same definition as check rule 2) appears in `report.md`. Numbers are compared without separators, so `156.3k` matches `156,3 bin`; the whole part of a decimal is also accepted (`156k`). Quiet-desk text has no figures. An implication with a figure needs a label.
5. Scan mode: every id this run supersedes or disputes appears as a `corrections[].old_id`.
6. No text from `private:` lines of `profile.md`.

Past editions: every page has a sidebar that lists the finished runs that have a published page, newest first, in the page language (a run without one falls back to its page in the other language, marked with the language code). The list is rendered into the page and, in the browser, replaced from `reports/archive.js`, which `publish` rewrites each time, so older pages also show newer editions without being re-rendered.

Page language comes from config (or `--lang`); when it differs from the run language the editor translates. Turkish pages and reports keep established software terms in English (merge, code review, review agent, shadow mode, flaky test, test suite, repo, star, release, changelog …).

## Run flow

**scan** (`/gozcu:scan [topic ...] [--days N]`)
1. `init`, then `run-open --mode scan`.
2. `feeds --run`. Researchers read `candidates/<topic>.md` (and `unmatched.md` for relevant leftovers), not `candidates.json`.
3. Spawn one `gozcu:researcher` per topic in a single message (parallel, ≤ `max_researchers`; group topics if more). Each gets: run dir, topic object, window, its `context/<topic>.md`, its `candidates/<topic>.md`, sources without feeds for its topic, and its output paths `notes/<topic>.md`, `claims/<topic>.jsonl`.
4. `notes-check --run`. If notes lack the `## Checked` coverage, send the problems back to the owning researcher once.
4a. `ledger merge --run`. If invalid lines are reported, send them back to the owning researcher once.
5. Spawn `gozcu:writer` with run dir, mode, language, profile path, ledger ids touched in this run.
6. `check --run`. On failure, send problems to the writer once; re-check.
7. `run-close --run`.
8. `publish --plan`, spawn `gozcu:editor` with the report, notes and `page_json`, then `publish --open`. On failure, send problems to the editor once; re-publish.
9. Reply in the configured language: 4–5 sentences plus the page path and the report path.

**deep** (`/gozcu:deep <question>`): same, except the coordinator splits the question into 3–5 angles (ids are slugs), researchers are per angle, and `last_scan` is not changed.

## Agents

- `gozcu:researcher` — model `sonnet`. Tools: WebSearch, WebFetch, Read, Write. Writes only its two output files. Follows a checklist before concluding: known claims, candidates, unmatched items hinted at its topic, every hand-check source, searches covering every company. Notes in English using: Takeaway, Findings (each with URL, label, date), Inferences, Gaps, Checked (`- source:`, `- search:`, `- candidate:` lines). Target ~30 tool calls.
- `gozcu:writer` — model `opus`. Tools: Read, Write. Writes only `report.md`, in the run language, following the format above.
- `gozcu:editor` — model `sonnet`. Tools: Read, Write. Writes only `page.<lang>.json` from `report.md` (and notes, for quiet desks), in the page language.

## Privacy

- Queries are about public topics only. No names of the user, their employer, colleagues or projects.
- `profile.md` is never passed to researchers.
- The repository contains no personal data; all personal state lives in the data home.
