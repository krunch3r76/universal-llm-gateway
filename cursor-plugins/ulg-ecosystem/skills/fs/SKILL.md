---
name: fs
trigger_match_terms: ["call", "write", "ops", "tooling-observability", "list", "search", "markdown", "section", "binary", "fs"]
description: On any fs(...) call — cortex/workspaces read-write; optional thread= roots workspaces in a lane worktree; md_* on both sandboxes (writes lease-gated).
---

# Skill: MCP fs Tool

**Trigger:** On any `fs(...)` call: read, write, list, search, binary ops. Markdown section ops (`md_*`) are available on **both** `cortex` and `workspaces`; md writes are lease-gated (`code` for workspaces, `{life, code}` for cortex).

## Sandboxes and paths

| Sandbox | Root | Path rule |
|---|---|---|
| `cortex` | `/data/files` | Path relative to sandbox root. |
| `workspaces` | `/mnt/torus/projects/` (default) | Repo-scoped paths include repo prefix: `universal-llm-gateway/services/...`; shared-parent paths do not: `.cursor/rules/...`. |
| `context` | `tasks/` | Path relative to tasks root. |

**Surface defaults:** `/mcp/code` — bare paths require `sandbox=` or a Share URI (`cortex://` / `workspaces://`). `/mcp/life` — omitted sandbox on an unqualified relative path defaults to cortex; prefer `cortex://notes/...`; workspaces refused unless the surface grant allows them.

Workspaces examples:

```text
fs(workspaces, path=".cursor/rules/handoff-dispatchers.mdc")       # shared-parent, no repo prefix
fs(workspaces, path="universal-llm-gateway/services/mcp-server/tools/cortex.py")
```

`path="projects/.cursor/..." ⇒ wrong`; root already is `/mnt/torus/projects/`.

## Lane worktree via `thread=` (workspaces)

Optional `thread=<agent-bus thread id>` with `sandbox="workspaces"` roots the call in that lane's **current branch worktree** (most-recent association), not the shared checkout.

| Rule | Behavior |
|---|---|
| Association present + worktree resolvable | Ops use that worktree; success may include `lane_thread` / `lane_branch` / `lane_worktree_root` |
| No association / unresolvable | **Refuse** (fail-closed) — never silent fallback to shared `master` |
| `thread` omitted | Prior behavior — shared workspaces root for the surface |
| `fs(op=copy)` workspaces→cortex with `thread=` | Lane worktree bytes copy into cortex via durable leaf (not `move`; cross-sandbox `move` with `thread=` still refuses) |

Branch → directory is resolved via `git worktree list --porcelain` matched on branch name (basename only). Do **not** invent a path from the branch string.

Lane-B admit auto-posts the association (`branch_associate`); life/code callers pass `thread=` explicitly until a seat wires it automatically.

**Life write grant is independent and still fail-closed** when `LIFE_PROJECT_ROOT` is unset — `thread=` alone does not unlock life workspaces writes. Unlock is a separate mission (`cortex://notes/system/prompts/life-write-unlock-via-lane-boot.md`). Plumbing: commit `bfc7fe34`.

## Search

`fs(op="search")` = **literal** (case-sensitive regex) content search over native text and converted PDF/DOCX/ODT/EML/HTML — **not** semantic retrieval.

- Params: `path` (file or dir), `content` (regex pattern — **not** `pattern=`). Workspaces directory mode accepts `include_untracked`.
- `/mcp/life`: cortex literal search **is available** via `fs(op="search", …)`; `find` and `search mode=filename` are `/mcp/code` only.
- Bug-class token sweeps (e.g. raw `--cdp-url` in handoffs): `fs(op="search", path="ephemeral/handoffs/", content="--cdp-url")` — no speculative probe needed.
- PDF search: sidecar-first (`*-readable.md`, `*.readable.md`, `*.extracted.md`), then layout-free pymupdf plaintext with timeout.
- Binary suffixes (images, archives, `.db`, `.safetensors`, compiled artifacts) skip; converted document formats search.
- Directory bounds: 20s aggregate converted extraction + max 10 converted-file extractions; overflow increments `skipped_converted`. Overall 20s wall budget covers enumeration + scan; native files >2MiB increment `skipped_oversized`. Search walks prune `tmp/` and `.runtime/` — narrow `path=` for large trees.

Response shape:

```json
{"path":"...","mode":"file|directory","matches":[{"file":"rel","line":42,"text":"..."}],"truncated":false,"skipped_converted":0,"skipped_oversized":0,"extraction_method":"sidecar_markdown|pymupdf_plaintext|converted|native_text"}
```

File mode omits match `file`. Invalid regex returns `Invalid regex pattern: ...`.

## Consult-class paths (cortex sandbox, write-once)

Cortex-sandbox paths whose filename matches consult-artifact markers (`-architecture-bind`,
`-independent-check`, `-fable-answer`, `opus-grok-instructions`, `cdp-ask-archive`,
`-consult-`, `-amendment-from-`) classify as **consult-class**: immutable, one-shot
artifacts, not living documents (bind:
`cortex://notes/system/threads/6655-consult-artifact-uri-collision-cdp-opus-architecture-bind.md`).

- The **first** `write` to a not-yet-existing consult-class path succeeds and echoes
  `artifact_class: "consult"` + a `consult_notice` in the response — treat that as a hard
  stop, not a formality.
- **Every** op after that on the same path refuses unconditionally: `write` (with or
  without `if_absent`), `append`, `prepend`, `replace`, `insert_at_line`, and every
  `md_*` write op. A matching `expected_sha256` does **not** open a bypass — this is an
  immutable-per-address design invariant, not a race guard you can satisfy.
- **Consequence:** compose the entire final content before the first `write` call on a
  consult-class path. Never plan a write-then-append (or write-then-`md_replace`)
  sequence for one — mint a fresh seat+execution_id address (`mint_consult_artifact_rel_path`)
  if content needs to change.
- The `multi_section_revision` rule below is for shared/ordinary documents — it does
  **not** apply here; `md_replace`/`md_append`/`md_insert` refuse identically to `append`
  on an existing consult-class path.

Failure mode this stanza exists to prevent: `write` of a 27KB chunk of a 45KB doc
succeeded, the follow-up CAS-guarded `append` was refused (`consult_class.in_place_edit`),
forcing a full 45KB re-emission at a new path (friction `a:31802`).

## Read and markdown ops

`read` converts supported document formats on both sandboxes. **`md_*` section ops
are available on both sandboxes** — use `md_list` / section-scoped `md_read` on
cortex durable artifacts (`cortex://…`) and on workspaces repo source.

Markdown section writes are text-file-only; converted formats reject.

Handoff implement packets use six line-anchored XML blocks (`<scope>`, `<invariants>`, `<task_guidance>`, `<corpus>`, `<mcp_capabilities>`, `<output_format>`). On those files, `md_list` surfaces each block as a navigable section and `md_read(section="<task_guidance>")` (or bare `task_guidance`) returns the block body without the tags. ATX heading navigation is unchanged on normal markdown.

`md_replace | md_append | md_insert ⇒ content = section body only`, not the heading. **`md_replace` requires `target`** — patches within the section only; use **`md_rewrite_section`** for a full body rewrite after `md_read`. Heading-less normalization applies to `md_rewrite_section` / `md_append` / `md_insert` only.

`md_insert` creates a new section: `heading`, `level ∈ 1..6`, `position ∈ {end, after, before}`. `after/before` require `section` anchor; `after` lands past the anchor's whole subtree. Use `md_insert`, not append/replace, to add a section.

`multi_section_revision(existing_doc) ⇒ md_replace(each_section) ∧ ¬whole_file_reemit`; whole-file re-emission risks transcription drift. `guarded_whole_file_write ⇒ expected_sha256`. Exception: consult-class paths (above) refuse `md_replace`/`md_append`/`md_insert` on an existing file identically to `append` — this rule never applies there.

Exception: when a downstream consumer needs the post-edit file hash (for example, a bus pointer), whole-file `write` returns `written_sha256`; `md_*` currently do not.

Successful `read` responses include `read_sha256`: bare lowercase hex of the on-disk source file bytes, computed before decode/conversion and independent of `offset`/`limit` windowing on `content`. Callers compose `sha256:` / `spec_sha256:` when citing on assertions — the field has no prefix. Symmetric to `written_sha256` on write ops.


Writes: default `span=own_body` on section ops; optional `expected_sha256` CAS; `md_create` create-only.

## Recent commits (life catch-up)

`fs(op="recent_commits", sandbox="workspaces", path="universal-llm-gateway", since="<sha>")` is the life catch-up query for parallel git work — oneline subjects, no diffs, not a project index. Default last 15 (cap 20). `git_*` stays banned on life; do not commission Auto for `git log`.

Full guide: `markdown-navigation`; canonical tool reference: `universal-llm-gateway/docs/tool-reference.md`.

## Alternatives

- Semantic retrieval ⇒ `rag(op="search")`, not `fs` search.
- Large markdown ⇒ `md_list` / section `md_read` before whole-file search/read when possible.
- Filename lookup in workspaces ⇒ use `find` when available; `search` scans contents.

## Oversized responses (section tree before `rs_`)

When an `fs` (or other) result exceeds the response-size threshold **and** the payload is markdown-shaped, the size guard may return a **structure manifest** first — not only an opaque `rs_xxxx` stub:

- `kind: "markdown_structure"` with `sections[]` (`heading` / `level` / `path` / `line` / `chars` from lib navigation rows; may be capped → `structure_truncated`).
- `selective_options` typically suggest `fs(md_list|md_read|read…)` against the durable `uri`/`path` when present.
- `full_retrieve_last_resort`: `retrieve(id="rs_…")` — use only after section navigation fails or you truly need the whole blob.

Anti-pattern: immediately `retrieve(id=rs_…)` and dump the full body when the section tree already tells you which heading to `md_read`. Source: `services/mcp-server/response_overflow_manifest.py`.
