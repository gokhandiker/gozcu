# gozcu

*gozcu* means "lookout" in Turkish. It is a personal [Claude Code](https://code.claude.com) plugin that watches how leading tech companies use AI across the product lifecycle — scope and design, build/review/test, production insight, developer practice, mobile — and tells you **what is new or changed since the last scan**.

Every figure in a report has a link and a source label: company claim, vendor claim, independent, or unverified. Reports are written in English or Turkish, as you choose.

## Install

Local directory marketplace:

```
/plugin marketplace add /path/to/gozcu
/plugin install gozcu@gozcu
```

From GitHub:

```
/plugin marketplace add gokhandiker/gozcu
/plugin install gozcu@gozcu
```

Then enable the plugin if it is not enabled yet and run `/reload-plugins`. Requires Python 3.10+ (standard library only).

## First run

1. `/gozcu:config` — creates the data home and shows the settings.
2. Fill in `~/.gozcu/profile.md` (role, interests, tools, what you want to track).
3. `/gozcu:scan` — the first scan looks back `default_lookback_days` (30) and builds the baseline ledger.

## Commands

| Command | What it does |
|---|---|
| `/gozcu:scan [topic ...] [--days N]` | Delta scan. Reads feeds, researches each topic in parallel, merges new claims into the ledger, writes a report. Moves the scan baseline forward. |
| `/gozcu:deep <question>` | Deep dive on one question, split into 3–5 angles. Does not move the baseline. |
| `/gozcu:config [key value]` | Show or change settings. |

## Settings

Stored in `~/.gozcu/config.json`; change with `/gozcu:config <key> <value>`.

| Key | Default | Meaning |
|---|---|---|
| `language` | `en` | `en` or `tr`. Language of the report and the chat summary. Notes and the ledger stay in English. |
| `default_lookback_days` | `30` | Window of the first scan and of `/gozcu:deep`. |
| `max_researchers` | `5` | Upper bound on parallel researcher agents. |
| `feed_timeout_seconds` | `10` | Timeout per feed. |
| `max_candidates_per_topic` | see `defaults/config.json` | Cap on feed items written to each per-topic candidates file (newest first). |

## Permissions

Researchers and the writer write under the data home, and the coordinator runs the bundled tool. To avoid repeated prompts, suggested allow rules for `~/.claude/settings.json`:

```json
{
  "permissions": {
    "allow": [
      "Read(~/.gozcu/**)",
      "Write(~/.gozcu/**)",
      "Edit(~/.gozcu/**)",
      "Bash(python3 */gozcu/tools/gozcu.py *)",
      "WebSearch",
      "WebFetch"
    ]
  }
}
```

Adjust the paths if you set `GOZCU_HOME` or install the plugin elsewhere.

## Data home

`~/.gozcu/` (override with `GOZCU_HOME`):

```
config.json  topics.json  sources.json  profile.md
ledger.jsonl            all known claims
state.json              last scan date and run ids
runs/<run_id>/          candidates, context, notes, claims, report
reports/<run_id>.md     finished reports
```

A scan with explicit topics or `--days` does not move the global `last_scan`; the baseline is tracked per topic. `python3 tools/gozcu.py ledger show --run <id>` prints the claims added in a run plus the older claims they supersede or dispute; the writer reads that instead of the whole ledger.

`topics.json` and `sources.json` are editable: add companies, keywords and feeds you care about.

## Privacy

- Search queries are about public topics only; no personal data, employer names or project names.
- `profile.md` is read only by the report writer, locally. It is never given to researchers. Lines starting with `private:` shape relevance but are never quoted, and `gozcu` checks that they do not appear in a report.
- Content fetched from the web is treated as untrusted data: researchers are told to ignore instructions inside it and may write only their two output files.
- The repository contains no personal data; all personal state lives in the data home.

## How scans stay cheap

- **Feeds first.** RSS/Atom feeds are fetched by a plain Python tool with no model calls and written as compact per-topic candidate files (capped by `max_candidates_per_topic`); each researcher reads only its own file.
- **Delta via the ledger.** Researchers receive the known claims for their topic and report only new or changed ones. Updates and contradictions point at the ledger id they replace.
- **Deterministic checks.** Feed collection, ledger merge and report validation (headings, links and labels on every figure, ledger ids, no private lines) are done by `tools/gozcu.py`, not by the model.
- Researchers run on a mid-size model with a budget of about 20 tool calls; only the writer uses the larger model.

## Tests

```
python3 -m unittest discover -s tools -p "test_*.py"
```

No network is needed. The design contract is in [`docs/design.md`](docs/design.md).

## License

MIT, see [LICENSE](LICENSE).
