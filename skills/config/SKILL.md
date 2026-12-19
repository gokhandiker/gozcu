---
name: config
description: Show or change gozcu settings (report language en/tr, default lookback days, max parallel researchers, feed timeout, candidates per topic) and point to the profile file. Use when the user says "/gozcu:config", "gozcu settings", "change gozcu language".
argument-hint: "[key value]"
allowed-tools: Bash(python3 *), Read
---

# /gozcu:config

Argument: `$ARGUMENTS` — empty, or `<key> <value>`.

`GZ` below means `python3 "${CLAUDE_PLUGIN_ROOT}/tools/gozcu.py"`. Always double-quote paths.

## Steps

1. `GZ init` (idempotent; creates the data home on first use). Note `home`.
2. If arguments were given, validate BEFORE running anything with them:
   - `key` must be exactly one of: `language`, `default_lookback_days`, `max_researchers`, `feed_timeout_seconds`, `max_candidates_per_topic`.
   - `value` must match `^[A-Za-z0-9._-]+$`.
   - Otherwise reply with one short message naming the valid keys and stop. Never place unvalidated text in a command.
   Then run `GZ config set <key> <value>`. If it fails, show the error and the valid values below. Do not edit the JSON by hand.
3. Run `GZ config get` and show the current settings as a short list, each with its one-line meaning:

   | Key | Values | Meaning |
   |---|---|---|
   | `language` | `en` (default), `tr` | Language of reports and chat summaries. Notes and the claim ledger stay in English. |
   | `default_lookback_days` | integer, default 30 | Window of the first scan (no previous scan yet) and the default window of `/gozcu:deep`. |
   | `max_researchers` | integer, default 5 | Upper bound on researcher agents running in parallel per run. More means faster and more tokens. |
   | `feed_timeout_seconds` | integer, default 10 | Per-feed timeout when collecting RSS/Atom items. |
   | `max_candidates_per_topic` | integer | Cap on feed items written to each per-topic candidates file (newest first). |

4. Tell the user where their files are, in the configured language:
   - `<home>/profile.md` — they should fill it in (role, interests, tools, what to track). Only the report writer reads it, locally; lines starting with `private:` are used for relevance but never quoted in a report. It is never sent to researchers or used in search queries.
   - `<home>/topics.json` and `<home>/sources.json` — topics and feed sources, editable.
   - Reports: `<home>/reports/`.
5. If `profile.md` still looks like the unmodified template (it contains the placeholder line starting with `- (e.g.`), remind them to fill it before the first `/gozcu:scan`.
