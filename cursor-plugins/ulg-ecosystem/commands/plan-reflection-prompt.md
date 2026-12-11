Author a fleet **plan-reflection commission prompt** from the canonical template and show it here for copy/paste.

**Argument (required):** `$ARGUMENTS` — plan Share URI (`cortex://…`, `workspaces://…`) or Cortex entity id (`document:…`, `plan:…`, etc.). If empty, ask once for that value only.

## Procedure

1. **Template** — Load full body of `document:plan-reflection-prompt-authoring` (`cortex` `entity_get` with body, or `fs` `md_read` on `cortex://notes/system/templates/plan-reflection-prompt-authoring.md`). That text is the commission procedure, not a shortcut to skip.

2. **Methods** — Before authoring, load and apply:
   - `Use the retrieval-before-authoring skill`
   - `Use the plan-reflection skill`
   - `Use the reflection-principles skill`  
   If a slug is not in harness, read its canonical `source_uri` from `entity_get(agent_skill:…)` (record route + coverage).

3. **Execute the template** — Follow its Steps 1–6 for the plan named in `$ARGUMENTS`: resolve plan shape, `document:ulg-design-philosophy`, evidence loci, retrieval report at `cortex://notes/tmp/packets/<plan-slug>-reflection-prompt-retrieval-report.md`, save prompt at `cortex://notes/tmp/prompts/<plan-slug>-reflection.md`. Do not dispatch readers.

4. **Display (this chat)** — Read back the saved prompt file and paste the **complete prompt body** in one fenced `markdown` code block (no truncation). Below the fence, one line: `saved:` Share URI + `sha256:` from the write/read verification. Optional second line: retrieval report URI. Do not paste the template or the reflection itself—only the **commission prompt** you authored.

**Out of scope this command:** running the reflection, editing the plan, `team_dispatch` unless the operator asks separately.