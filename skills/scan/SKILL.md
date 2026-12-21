---
name: scan
description: Run a gozcu delta scan of how leading tech companies use AI across the product lifecycle (scope, build/review/test, production insight, developer practice, mobile) and write a sourced report of what is new or changed since the last scan. Use when the user says "/gozcu:scan", "scan the industry", "what's new in AI product development".
argument-hint: "[topic ...] [--days N]"
allowed-tools: Bash(python3 *), Read, Agent, SendMessage
---

# /gozcu:scan

You are the coordinator. You orchestrate; you do not research. Never use WebSearch or WebFetch yourself.

**Context discipline.** Never read notes, claims, candidates or ledger files into your own context. You pass their paths to subagents. Reading the small JSON the tool prints and `<home>/topics.json` is fine.

Arguments: `$ARGUMENTS` — optional topic ids (default: all topics) and optional `--days N`.

`GZ` below means `python3 "${CLAUDE_PLUGIN_ROOT}/tools/gozcu.py"`. Always double-quote paths. Never paste raw user text into a command: only validated tokens (below) may appear in a command line.

## Steps

1. **Init.** `GZ init` → note `home`.

2. **Validate arguments before any other command.**
   - Get the valid topic ids: `python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); d=d.get("topics",d) if isinstance(d,dict) else d; print(" ".join(t["id"] for t in d))' "<home>/topics.json"`.
   - Every topic argument must be one of those ids AND match `^[a-z0-9][a-z0-9-]*$`.
   - `--days` value must be digits only.
   - Anything else (unknown id, odd characters, extra flags): reply with one short message listing the valid topic ids and stop. Run no further command.

3. **Open the run.**
   - `GZ config get` → note `language`, `max_researchers`.
   - `GZ run-open --mode scan [--days N] [--topic ID ...]` (one `--topic` per requested topic; omit for all). Keep: `run_id`, `home`, `run_dir`, `notes_dir`, `claims_dir`, `context_dir`, `candidates_dir`, `report_path`, `language`, `since`, `until`, `topics`.
   - Read `<home>/topics.json` for each topic's title, description, key questions, companies and keywords.
   - A scan with explicit topics or `--days` does not move the global `last_scan`; the tool tracks the baseline per topic.

4. **Collect feeds.** `GZ feeds --run <run_id>` — run it with a Bash timeout of at least 150000 ms (it can take about 90 s). It writes `<candidates_dir>/<topic>.md` and `<candidates_dir>/unmatched.md`, and prints JSON with `matched`, `unmatched`, `per_topic`, `candidates_dir`. Feed failures are non-fatal; mention them in the final reply only if every feed failed.

5. **Plan researcher groups.** If topics ≤ `max_researchers`: one researcher per topic; file name = topic id. If topics > `max_researchers`: group the closest topics into at most `max_researchers` groups; each group's file name is its **first topic id**, and the brief lists all its topic ids. Remember the final list of file names (`FILES`); the writer needs exactly these.

6. **Spawn researchers in parallel.** ONE message with one `Agent` call per group (`subagent_type: "gozcu:researcher"`). Brief:

   ```
   Research topic: <topic id(s)> — <title(s)>
   Description: <description>
   Key questions: <key_questions as a list>
   Companies to cover: <companies>
   Keywords: <keywords>
   Topic ids you may use in claims: <all topic ids of this group>      (grouped runs only)

   Window: <since> to <until>. Report only developments published inside this window. Older items may appear only as clearly labelled background.
   Today: <until>
   Mode: scan

   Files (read these first):
   - Known claims (do not repeat; update or dispute them by ledger id): <context_dir>/<topic>.md   (one per topic id of the group)
   - Candidate feed items for your topic: <candidates_dir>/<topic>.md   (one per topic id of the group)
   - Unmatched items: <candidates_dir>/unmatched.md — only the lines whose hint includes your topic
   - Sources to check by hand (open every one): <context_dir>/<topic>.sources.md   (one per topic id of the group)

   Output files (write only these two):
   - Notes: <notes_dir>/<file name>.md
   - Claims: <claims_dir>/<file name>.jsonl

   Follow your agent instructions for note format, claim schema, labels, privacy and budget. Reply with a 5–10 line summary only.
   ```

7. **Check the notes.** `GZ notes-check --run <run_id>`. It verifies that each notes file has a `## Checked` section listing every hand-check source of its topic and enough searches for the topic's companies. If it exits 1, group the `problems` by file and send them ONCE to the owning researcher (`SendMessage` to the same agent, or a fresh `gozcu:researcher` call with the same brief plus "finish the missing checklist steps listed here, then rewrite your notes and claims: <problems>"), then run `notes-check` again. If problems remain, continue and name the topics that were not fully checked in the final reply.

8. **Merge claims.** `GZ ledger merge --run <run_id>`. Keep `added`, `duplicates`, `superseded`, `disputed`. If it exits 1 with invalid lines, group them by file and send them ONCE to the owning researcher (`SendMessage` to the same agent, or a fresh `gozcu:researcher` call with the same brief plus the problems and "fix only these lines in <claims file>, keep the rest"), then run `ledger merge` again (duplicates are skipped, so re-merging is safe). If lines are still invalid, continue and mention it in the final reply.

9. **Ledger view for the writer.** `GZ ledger show --run <run_id> > "<run_dir>/ledger-show.md"`. This is the source of truth for added claims and the older claims they supersede or dispute, across multiple merges (per-call id lists are not). Do not read it yourself.

10. **Write the report.** Even if nothing was added, spawn the writer (the report then says nothing new was found). ONE `Agent` call, `subagent_type: "gozcu:writer"`:

   ```
   Write the report for run <run_id>.
   Mode: scan
   Language: <language>   (use the headings and label tags for this language exactly as in your instructions)
   Window: <since> to <until>
   Write only: <report_path>
   Profile (read locally, never quote lines starting with "private:"): <home>/profile.md
   Input files (read exactly these, nothing else):
   - <run_dir>/ledger-show.md
   - <notes_dir>/<file name>.md      (one line per name in FILES)
   - <claims_dir>/<file name>.jsonl  (one line per name in FILES)
   Merge summary: added <n>, superseded <n>, disputed <n>, duplicates <n>.
   The "Changed or invalidated claims" section must list EVERY superseded or disputed id shown in ledger-show.md with the old and new claim, or contain only "None." (en) / "Yok." (tr).
   ```

11. **Check.** `GZ check --run <run_id>`. If `ok` is false, send the `problems` to the writer ONCE (`SendMessage` to the same writer, or a fresh `gozcu:writer` call with the same brief plus the problems and "fix only these, keep everything else"), then check again. If it still fails, stop, show the problems to the user and do NOT run `run-close`.

12. **Close.** `GZ run-close --run <run_id>`.

13. **Publish the news page.** `GZ publish --plan --run <run_id>` → keep `language`, `run_language`, `report`, `notes`, `page_json`. ONE `Agent` call, `subagent_type: "gozcu:editor"`:

    ```
    Build the news page for run <run_id>.
    Mode: scan
    Page language: <language>   (report language: <run_language>; translate if they differ)
    Write only: <page_json>
    Input files (read exactly these, nothing else):
    - <report>
    - <each path in notes>   (only for the quiet desks box)
    ```

    Then `GZ publish --run <run_id> --open`. If it exits 1 with `problems`, send them to the editor ONCE (`SendMessage` to the same editor, or a fresh `gozcu:editor` call with the same brief plus the problems and "fix only these entries, keep the rest"), then publish again. If it still fails, keep the closed run, say that the page could not be built and why, and give the report path only.

14. **Reply** in the configured language (`en` or `tr`): 4–5 sentences — the window, how many new/changed claims, the one or two most important developments, whether any earlier claim was changed — then the published page path and the report path, each on its own line. No tables, no extra sections.

## Rules

- Never pass `profile.md` content or personal context to researchers; only the writer reads the profile. Never put the user's name, employer or projects in any brief.
- If a command exits non-zero outside the retries above, stop and show the error text.
