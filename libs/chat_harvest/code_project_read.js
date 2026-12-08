function (cfg) {
  const href = location.href || "";
  const loginWall = /\/login/i.test(href) || /\/logout/i.test(href);
  const title = document.title || "";
  const draftEl = document.querySelector("[data-testid='code-prompt-input']");
  const draft = draftEl ? (draftEl.innerText || "") : "";
  const cap = (cfg && cfg.limit) || 40;
  const rows = Array.from(document.querySelectorAll("[data-testid='transcript-row']"));
  const turns = [];
  for (const row of rows) {
    const user = row.querySelector("[data-testid='user-message']");
    const proseNodes = row.querySelectorAll("[data-cds='Prose']");
    let author = "";
    let text = "";
    if (user) {
      author = "user";
      text = user.innerText || "";
    } else if (proseNodes.length) {
      author = "assistant";
      const parts = [];
      for (const node of proseNodes) {
        const bit = node.innerText || "";
        if (bit) parts.push(bit);
      }
      text = parts.join("\n\n");
    }
    if (!author || !text) continue;
    const keyed = row.querySelector("[data-turn-key]");
    const ref = keyed ? (keyed.getAttribute("data-turn-key") || "") : "";
    turns.push({author: author, page_text: text, ref: ref});
  }
  const start = Math.max(0, turns.length - cap);
  return {
    href: href,
    title: title,
    login_wall: loginWall,
    draft_page_text: draft,
    draft_characters: draft.length,
    mounted_turn_count: turns.length,
    mounted_only: true,
    turns: turns.slice(start),
  };
}
