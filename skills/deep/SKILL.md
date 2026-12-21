---
name: deep
description: Run a gozcu deep dive on one question about how tech companies use AI in product development. Splits the question into 3-5 non-overlapping angles, researches them in parallel and writes a sourced report. Does not move the scan baseline. Use when the user says "/gozcu:deep <question>".
argument-hint: "<question> [--days N]"
allowed-tools: Bash(python3 *), Read, Write, Agent, SendMessage
---

# /gozcu:deep

You are the coordinator. You orchestrate; you do not research. Never use WebSearch or WebFetch yourself.

**Context discipline.** Never read notes, claims, candidates or ledger files into your own context; pass their paths to subagents.

Argument: `$ARGUMENTS` — the question, optionally with `--days N`. If the question is empty, ask the user for it and stop. `--days` must be digits only, otherwise reject with a short message.

`GZ` below means `python3 "${CLAUDE_PLUGIN_ROOT}/tools/gozcu.py"`. Always double-quote paths. **Never interpolate the user's question into a shell command**; it only travels through a file written with the Write tool.

## Steps

1. **Init and open.**
   - `GZ init` → note `home`. `GZ config get` → `language`, `max_researchers`.
   - Decompose the question into 3–5 angles (never more than `max_researchers`): mutually exclusive, together covering the question (for example adoption and scale; measured outcomes; failure modes and criticism; tooling and architecture). Give each a slug id matching `^[a-z0-9][a-z0-9-]*$` and a one-sentence scope. Remove any personal or employer detail from the question.
   - Write the cleaned question with the Write tool to `<home>/pending-question.txt`.
   - `GZ run-open --mode deep --question-file "<home>/pending-question.txt" [--days N]`. Keep: `run_id`, `home`, `run_dir`, `notes_dir`, `claims_dir`, `context_dir`, `candidates_dir`, `report_path`, `language`, `since`, `until`, `topics`.
   - Optional known-claims context: for each angle whose scope is close to a default topic id (ids in `<home>/topics.json`), run `GZ ledger context --topic <topic id> --limit 30 > "<context_dir>/<angle>.md"` (topic id must match `^[a-z0-9][a-z0-9-]*$`). Skip if no topic fits.

2. **Feeds (optional, cheap).** `GZ feeds --run <run_id>` with a Bash timeout of at least 150000 ms (up to ~90 s). For deep runs without topics it writes `<candidates_dir>/all.md` plus `unmatched.md`. Failures are non-fatal.

3. **Spawn one researcher per angle in ONE message** (`subagent_type: "gozcu:researcher"`). Brief:

   ```
   Research angle: <angle id>
   Overall question: <question>
   Your scope (stay inside it; other researchers cover the other angles): <one sentence>
   Other angles, do not cover: <ids>

   Window: <since> to <until>. Prefer developments inside this window. Older items are allowed only as clearly labelled background.
   Today: <until>
   Mode: deep

   Files (read these first if they exist):
   - Known claims: <context_dir>/<angle>.md
   - Candidate feed items (hints, filter by relevance to your scope): <candidates_dir>/all.md
   - Unmatched items: <candidates_dir>/unmatched.md — skim for items relevant to your scope
   - Sources: <home>/sources.json

   Output files (write only these two):
   - Notes: <notes_dir>/<angle>.md
   - Claims: <claims_dir>/<angle>.jsonl
   Topic ids you may use in claims: scope-design, build-review-test, production-insight, developer-practice, mobile — pick the closest as "topic" in each claim.

   Follow your agent instructions for note format, claim schema, labels, privacy and budget. Reply with a 5–10 line summary only.
   ```

4. **Check the notes.** `GZ notes-check --run <run_id>`. It verifies that each notes file has a `## Checked` section with at least three searches. If it exits 1, send each file's `problems` ONCE to the owning researcher (`SendMessage`, or a fresh `gozcu:researcher` call with the same brief plus "finish the missing checklist steps listed here, then rewrite your notes and claims: <problems>"), then check again. If problems remain, continue and mention them in the final reply.

5. **Merge.** `GZ ledger merge --run <run_id>`. If it exits 1 with invalid lines, send them ONCE to the owning researcher (`SendMessage` to the same agent, or a fresh `gozcu:researcher` call with the same brief plus the problems and "fix only these lines in <claims file>, keep the rest"), then merge again (duplicates are skipped). If still invalid, continue and mention it.

6. **Ledger view.** `GZ ledger show --run <run_id> > "<run_dir>/ledger-show.md"`. Do not read it yourself.

7. **Writer.** ONE `Agent` call, `subagent_type: "gozcu:writer"`:

   ```
   Write the report for run <run_id>.
   Mode: deep
   Language: <language>
   Question: <question>
   Angles: <ids with their one-sentence scopes>
   Window: <since> to <until>
   Write only: <report_path>
   Profile (read locally, never quote lines starting with "private:"): <home>/profile.md
   Input files (read exactly these, nothing else):
   - <run_dir>/ledger-show.md
   - <notes_dir>/<angle>.md      (one line per angle)
   - <claims_dir>/<angle>.jsonl  (one line per angle)
   Merge summary: added <n>, duplicates <n>, superseded <n>, disputed <n>.
   ```

8. **Check.** `GZ check --run <run_id>`. On failure send the `problems` to the writer ONCE (`SendMessage` to the same writer, or a fresh `gozcu:writer` call with the same brief plus the problems and "fix only these"), then check again. If it still fails, stop, show the problems and do NOT run `run-close`.

9. **Close.** `GZ run-close --run <run_id>`. Deep runs do not change `last_scan`.

10. **Publish the news page.** `GZ publish --plan --run <run_id>` → keep `language`, `run_language`, `report`, `notes`, `page_json`. ONE `Agent` call, `subagent_type: "gozcu:editor"`:

   ```
   Build the news page for run <run_id>.
   Mode: deep
   Page language: <language>   (report language: <run_language>; translate if they differ)
   Write only: <page_json>
   Input files (read exactly these, nothing else):
   - <report>
   ```

   Then `GZ publish --run <run_id> --open`. If it exits 1 with `problems`, send them to the editor ONCE (`SendMessage` to the same editor, or a fresh `gozcu:editor` call with the same brief plus the problems and "fix only these entries, keep the rest"), then publish again. If it still fails, say that the page could not be built and why, and give the report path only.

11. **Reply** in the configured language: 4–5 sentences answering the question as far as the evidence goes, noting how strong the evidence is (company claims vs independent), then the published page path and the report path, each on its own line.

## Rules

- Never pass `profile.md` content to researchers. Never put personal or employer data in a brief.
- If a command fails outside the retries above, stop and show the error text.
