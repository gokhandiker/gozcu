---
name: publish
description: Publish a finished gozcu run as a newspaper-style HTML page and open it in the browser. Defaults to the last finished run and the configured language; can re-publish an older run in en or tr. Use when the user says "/gozcu:publish", "haber sayfası", "news page", "show the report in the browser", or asks for a report page in another language.
---

# /gozcu:publish

You are the coordinator. You do not write the page yourself, and you do not read the report or the notes into your own context.

Arguments: `$ARGUMENTS`, which is empty or holds an optional run id and an optional `--lang en|tr`.

`GZ` below means `python3 "${CLAUDE_PLUGIN_ROOT}/tools/gozcu.py"`. Always double-quote paths. Never paste raw user text into a command.

## Steps

1. **Validate.** A run id must match `^[0-9a-z][0-9a-z-]*$`. The `--lang` value must be `en` or `tr`. Anything else: reply with one short message naming the valid form (`/gozcu:publish [run_id] [--lang en|tr]`) and stop.
2. **Plan.** `GZ publish --plan [--run ID] [--lang L]`. Keep `run_id`, `mode`, `language`, `run_language`, `report`, `notes`, `page_json`. An error (no finished run, unknown run) ends here: show the error text.
3. **Editor.** ONE `Agent` call, `subagent_type: "gozcu:editor"`:

   ```
   Build the news page for run <run_id>.
   Mode: <mode>
   Page language: <language>   (report language: <run_language>; translate if they differ)
   Write only: <page_json>
   Input files (read exactly these, nothing else):
   - <report>
   - <each path in notes>   (only for the quiet desks box)
   ```

4. **Render.** `GZ publish --run <run_id> --lang <language> --open`. If it exits 1 with `problems`, send them to the editor ONCE (`SendMessage` to the same editor, or a fresh `gozcu:editor` call with the same brief plus the problems and "fix only these entries, keep the rest"), then run it again. If it still fails, show the problems and stop.
5. **Reply** in the page language. In one or two sentences, say that the page is open in the browser and name the lead story. Put the `published` path on its own line.
