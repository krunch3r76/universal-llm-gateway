"""Read the claude.ai user skill library (Plugins → Skills, or legacy Customize).

2026-12: fleet skills live under ``/plugins/yours`` with an All / Connectors /
Skills filter. Card titles are humanized H1s (``Advisor timing``), not slugs.
Legacy ``Created by you`` cards and the HTML table remain as fallbacks.
"""

from __future__ import annotations

import re

from playwright.async_api import Page

from claude_bundles.composer_skill_match import label_matches_slug

# A count badge ("55") matches a bare alnum slug. Require a letter.
_SLUG_RE = re.compile(r"^(?=.*[a-z])[a-z0-9]+(?:-[a-z0-9]+)*$")

_SELECT_YOURS_JS = """
() => {
  const yours = [...document.querySelectorAll('[role="radio"]')].find(
    (el) => (el.innerText || '').trim() === 'Yours'
  );
  if (!yours) return 'absent';
  if (yours.getAttribute('aria-checked') === 'true') return 'checked';
  yours.click();
  return 'clicked';
}
"""

_SELECT_SKILLS_TAB_JS = """
() => {
  const tab = [...document.querySelectorAll('[role="radio"]')].find((el) =>
    /^skills$/i.test((el.innerText || '').replace(/\\s+/g, ' ').trim())
  );
  if (!tab) return 'absent';
  if (tab.getAttribute('aria-checked') === 'true') return 'checked';
  tab.click();
  return 'clicked';
}
"""

# "By you" skill cards on Plugins → Skills (humanized title precedes a "Skill" line).
_PLUGIN_SKILL_TITLES_JS = """
() => {
  const out = [];
  for (const el of document.querySelectorAll('*')) {
    const t = (el.innerText || '').trim();
    if (!t.includes('By you') || !/\\bSkill\\b/.test(t) || t.length > 400) continue;
    const lines = t.split('\\n').map((l) => l.trim()).filter(Boolean);
    const idx = lines.findIndex((l) => /^Skill$/i.test(l));
    if (idx > 0) out.push(lines[idx - 1]);
  }
  return [...new Set(out)];
}
"""

_CARD_LABELS_JS = """
() => {
  const sections = [...document.querySelectorAll('section')];
  const created = sections.find((section) => {
    const heading = section.querySelector('h3');
    return heading && /^created by you$/i.test((heading.innerText || '').trim());
  });
  if (!created) return null;
  // Card title only. A broader span walk also matches filter chips
  // (new, yesterday, engineering) that are not library slugs.
  return [...created.querySelectorAll('span.truncate.text-body-medium.text-primary')]
    .map((el) => (el.innerText || '').trim());
}
"""


def slugs_from_skill_titles(titles: list[str], catalog_slugs: list[str]) -> set[str]:
    """Map humanized Plugins card titles to catalog slugs."""
    found: set[str] = set()
    for title in titles:
        for slug in catalog_slugs:
            if label_matches_slug(slug, title):
                found.add(slug.lower())
                break
    return found


def slugs_from_card_labels(labels: list[str]) -> set[str]:
    """Keep slug-shaped card titles; drop the section count badge."""
    out: set[str] = set()
    for raw in labels:
        name = raw.strip().split("\n")[0].strip().lower()
        if _SLUG_RE.fullmatch(name):
            out.add(name)
    return out


async def ensure_plugins_skills_tab(page: Page) -> bool:
    """Select Plugins → Skills when that filter exists."""
    state = await page.evaluate(_SELECT_SKILLS_TAB_JS)
    if state == "absent":
        return False
    if state == "clicked":
        await page.wait_for_timeout(800)
    return True


async def plugin_library_slugs(
    page: Page, *, catalog_slugs: list[str]
) -> set[str] | None:
    """Slugs from Plugins → Skills, or None when that surface is absent."""
    if not await ensure_plugins_skills_tab(page):
        return None
    await page.wait_for_timeout(2_000)
    titles = await page.evaluate(_PLUGIN_SKILL_TITLES_JS)
    if not titles:
        await page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
        await page.wait_for_timeout(1_500)
        titles = await page.evaluate(_PLUGIN_SKILL_TITLES_JS)
    return slugs_from_skill_titles(titles, catalog_slugs)


async def yours_created_slugs(page: Page) -> set[str] | None:
    """Slugs under Created by you, or None only when the Yours radio is absent.

    None lets the caller fall back to the legacy HTML table. An empty set
    means the section is present and lists no user skills. Once Yours is
    selected, a missing section raises: the table fallback would report
    ``on_ui=0`` on a page that has no table.
    """
    from claude_bundles.resolver import claude_ai_target_slugs

    plugin = await plugin_library_slugs(page, catalog_slugs=claude_ai_target_slugs())
    if plugin is not None:
        return plugin

    state = await page.evaluate(_SELECT_YOURS_JS)
    if state == "absent":
        return None
    if state not in {"clicked", "checked"}:
        raise RuntimeError(f"unexpected Yours radio state: {state!r}")
    if state == "clicked":
        await page.get_by_role("heading", name="Created by you").wait_for(
            state="visible", timeout=3_000
        )
    labels = await page.evaluate(_CARD_LABELS_JS)
    if labels is None:
        raise RuntimeError(
            "Yours is selected but the Created by you section is missing"
        )
    return slugs_from_card_labels(labels)
