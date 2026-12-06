---
name: cdp-interface-map
description: Use when a dispatch, verb or hop must drive a web page or an Electron app over CDP and either no map exists for it, a step failed on a selector or menu, or the app or site has changed — map or re-map the interface before touching code that drives it.
---

# Map an interface over CDP

**Builds on:** runbook:site-maps · Molten interface map Part 4 (upkeep) · agent_skill:claude-ai-cdp-navigation

**Why:** reasoning from failure step names is slow and wrong. A worker that looks at the live interface maps it in minutes. Look first, then fix code.

**Falsifier:** a picker or selector fix written from failure names when no live census newer than the last failure exists.

## Common core (website and Electron)

1. **Load the map.** Website: `cortex://notes/runbooks/site-maps/{host}.md`. Electron app: its interface map (e.g. Molten map). If none, the census below mints it. Never rediscover selectors in chat when a map exists.
2. **Find the host the real path uses.** Trace from the code that drives it (config, pins, house registries) to the exact display and CDP origin. Census that host. If you can only reach a different one, census it, and write the gap into the stamp; do not claim the real host was observed.
3. **Look before touching.** Read-only check existing tabs/windows on that host: is any menu, dialog or overlay already open? Record yes/no per tab. Never close or click in a tab you did not open.
4. **Census in your own tab or window.** Open one; wait for the page-ready END. For each control in scope record: role, aria-label, data-testid, visible text, visible/hidden count, bounding box. Screenshot each step.
5. **Open, do not select.** Open each menu or flyout and record: how it opens (click or hover, and timing), how many `[role=menu]` exist at each level, each item's role / aria-label / testid / text / checked / haspopup. Never choose an option, type, send, or change settings.
6. **Close and prove it.** Close what you opened (count Escapes); confirm zero menus; close your tab.
6a. **Map each control as a contract, not a count.** For every control record: what opens each level, what closes it, how to verify zero remain, and the end state that proves an action took plus how to read it back **without opening anything** (claude.ai/code: the button's own aria-label `Model: {family} {effort}`). If the readback did not change, the action did not happen. Counts and timings are supporting evidence; they go stale first. Keep each surface's facts in its own section.
7. **Write the result as a diff against the map**: confirmed / changed / new / gone. Stamp it: UTC time, host, display, CDP origin, build or app version, method. Mark every row `observed-live {date}`, `from-code-only`, or `not observed`.
8. **Prefer stable hooks.** data-testid > role + aria-label > role + accessible name > visible text. Say "text-only" wherever nothing better exists — those rows break first.
9. **Hand selectors to whoever owns the code**, then patch the map. The map changes with no review; code that uses it follows the normal landing rules.
10. **Bind identity, not location.** A page URL or heading does not prove which menu, dialog or tab a control belongs to (a Project-settings edit once hit the wrong Project that way). Record the exact menu aria-label and dialog name for each row, and re-probe before reusing any target id.
11. **On stale or odd state, compare one fresh entry** (new tab, supported entry path) before calling it a site change or outage.

**Recording limits:** no cookies, tokens, auth headers or message bodies. Key names and shapes only. Screenshots stay on the host; list their paths.

**Seat:** a census is `work.mechanical` duty; let route_policy name the model (the house practice is Composer, used liberally, per `decision:web-automation-specialist-primary`). Give the worker one named leg: the host, the controls in scope, steps 2–7, and the receipt that closes it (the diff plus screenshots). Record its cost: discovery runs cost more than repeats, and the map is what makes repeats cheap.

**This skill maps; it does not drive.** For acting on a page (forms, uploads, checkout, verify-after-mutation) load `web-automation-discipline`.

## Website branch

- Probes: DOM and accessibility tree over CDP `Runtime.evaluate`, screenshots. The DOM describes itself, so no enumerator is needed.
- Key: host + path + logged-in profile + CDP origin.
- Hop scripts: `scripts.local/site-maps/{host}/` (never `scripts/`). Secrets: `~/.gateway/secrets/{host}.env`.
- Breaks one selector at a time, so patch-on-failure keeps the map honest. Still re-census when a step fails twice with the same name.
- Watch for: one control holding what another surface splits (claude.ai/code: model and effort in one button whose label reads `Model: {family} {effort}`); submenus that open on hover; menu counts that differ between a fresh open and a nested open.

## Electron branch

- Probes: everything in the website branch, plus the layers under the DOM. Order by stability and read at the lowest layer that answers: L0 process/display/CDP origin · L1 versioned agent-host API · L2 renderer IPC objects via `Runtime.evaluate` · L3 DOM · L4 local stores (sqlite, state db, transcripts) · L5 host logs.
- Key: app build + era + workspace + display + CDP origin, not a hostname. Read the build first (step 0) and stamp it.
- No login leg; a process leg instead: launch, display, window registry, CDP origin, workspace binding.
- **Enumerators are required:** IPC surfaces do not describe themselves. Enumerate bridge members, CDP targets per display, store tables and keys, log line kinds. A checker can only confirm known rows; only an enumerator finds new ones.
- **Keystone first:** if one accessor chain carries the IPC surface, probe it first; if it is gone, report every row under it as gone for one reason.
- Re-map on every app update, not only on failure: an update moves many rows at once and often shows as a stall, not an exception.

## Re-map as a diff (both branches)

Every row carries: accessor, layer, probe (present / absent / changed shape), dependent verbs, observed_at, build. A re-map runs each probe and sorts:

| Class | Meaning | Hands you |
|---|---|---|
| unchanged | present, same shape | nothing |
| surface_changed | present, shape differs | the verbs on that row need new logic |
| surface_gone | absent | those verbs are broken; find another layer |
| surface_new | found with no row | a gap; decide whether a verb is worth minting |
| dependency_unmapped | a verb names a surface no row carries | a live dependency nobody probes |

Verbs own `depends_on_surfaces[]`; rows own existence and shape; a row's verb list is derived at re-map time, never hand-kept.

## Sources this draws on

- `runbook:site-maps` (`cortex://notes/runbooks/site-maps.md`): map file + hop scripts per host, probe → bind → one hop → verify, never rediscover in chat; a:42464 asks to sharpen maps toward stable selectors and end-state polls.
- Per-host maps, e.g. `cortex://notes/runbooks/site-maps/claude.ai.md` (column key Pre / Live / END / Fail / Code / St, Improvement loop).
- `decision:web-automation-specialist-primary` (2026-11-03): Composer as web operator; closed loop observe → retrieve map → bounded action → verify → classify failure → update map with provenance.
- `runbook:orion-web-automation-routing`: one named Composer leg with a receipt; fold stable selectors and failure cases into the map; identity binding (URL ≠ menu); fresh-entry comparison on stale state; discovery vs repeat cost.
- Molten interface map Part 4 (`/mnt/project-files/molten-map/molten-interface-map.md`): layers, five-class re-map diff, verb/row ownership split, keystone-first, enumerators, and where site-maps must stretch for Electron.
- `agent_skill:claude-ai-cdp-navigation`: claude.ai transport and completion rules.

## Worked example

claude.ai/code, 2026-12-06T07:28Z: the map said a model click opens 2 menus with 13 radios; the census showed 1 menu, 4 radios, an `Effort` row that opens on hover, rung `Extra`, and one Escape closing both levels. It also found that dispatches use a different Chrome (`:2`) from the one censused (`:13`). See `cortex://notes/runbooks/site-maps/claude.ai.md` Known breaks.