"""Molten 3.32 Glass sidebar identity + onCommitRename contract (offline)."""

from __future__ import annotations

import inspect
import json
import shutil
import subprocess

import pytest
from cursor_bridge.chat_surface import _PROBE_JS, select_sidebar_target
from cursor_bridge.glass_services_js import (
    GLASS_SIDEBAR_ROW_ID_FN,
    rename_composer_title_js,
)

pytestmark = pytest.mark.offline

_AGENT = "da5ba145-0000-4000-8000-000000000099"


def test_rename_js_prefers_on_commit_rename_without_services_gate() -> None:
    js = rename_composer_title_js(_AGENT, "25750 Glass infra repair")
    assert "findGlassSidebarRowByAgentId" in js
    assert "onCommitRename" in js
    assert "persist_path: 'onCommitRename'" in js
    # Success path must not hard-fail on missing glassServiceMap.
    assert "reason: 'no_services'" not in js.split("findMoltenCommitRename")[0]
    assert "glassServiceMap(row)" in js  # legacy fallback only after molten miss
    assert "no_onCommitRename" in js


def test_sidebar_helper_resolves_item_key_and_href_session_id() -> None:
    assert "data-sidebar-item-key" in GLASS_SIDEBAR_ROW_ID_FN
    assert "sessionIdFromGlassHref" in GLASS_SIDEBAR_ROW_ID_FN
    assert "findGlassSidebarRowByAgentId" in GLASS_SIDEBAR_ROW_ID_FN
    assert "findMoltenCommitRename" in GLASS_SIDEBAR_ROW_ID_FN


def test_probe_js_reads_molten_sidebar_identity() -> None:
    assert "data-sidebar-item-key" in _PROBE_JS
    assert "sessionIdFromGlassHref" in _PROBE_JS


def test_select_sidebar_uses_shared_row_helper() -> None:
    src = inspect.getsource(select_sidebar_target)
    assert "GLASS_SIDEBAR_ROW_ID_FN" in src
    assert "findGlassSidebarRowByAgentId" in src
    assert "titleMatches === 1" in src


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_node_identity_and_rename_contract() -> None:
    script = f"""
{GLASS_SIDEBAR_ROW_ID_FN}
const agentId = {json.dumps(_AGENT)};
const href = 'workspace:view:chat/agent?' + JSON.stringify({{sessionId: agentId}});

function el(tag, attrs, kids) {{
  const node = {{
    tagName: tag,
    attrs: attrs || {{}},
    children: kids || [],
    parentElement: null,
    isConnected: true,
    getAttribute(name) {{ return this.attrs[name] == null ? null : String(this.attrs[name]); }},
    querySelector(sel) {{
      const all = [];
      const walk = (n) => {{ (n.children || []).forEach((c) => {{ all.push(c); walk(c); }}); }};
      walk(this);
      if (sel.includes('agent-item__title')) {{
        return all.find((n) => String(n.className || '').includes('agent-item__title')) || null;
      }}
      if (sel.includes('a[href')) {{
        return all.find((n) => n.tagName === 'A' && n.getAttribute('href')) || null;
      }}
      return null;
    }},
    querySelectorAll(sel) {{
      const all = [];
      const walk = (n) => {{ (n.children || []).forEach((c) => {{ all.push(c); walk(c); }}); }};
      walk(this);
      if (sel.includes('a[href')) return all.filter((n) => n.tagName === 'A' && n.getAttribute('href'));
      return [];
    }},
    closest(sel) {{
      let cur = this;
      while (cur) {{
        if (sel.includes('data-sidebar-item-key') && cur.getAttribute('data-sidebar-item-key')) return cur;
        if (sel.includes('glass-sidebar-agent-row')
            && cur.getAttribute('data-perf-id') === 'glass-sidebar-agent-row') return cur;
        cur = cur.parentElement;
      }}
      return null;
    }},
  }};
  for (const c of node.children) c.parentElement = node;
  return node;
}}

const link = el('A', {{href}});
const title = el('SPAN', {{}}, []);
title.className = 'agent-item__title';
title.textContent = 'old title';
const row = el('LI', {{
  'data-perf-id': 'glass-sidebar-agent-row',
  'data-sidebar-item-key': agentId,
}}, [link, title]);
link.parentElement = row;
title.parentElement = row;

const fiber = {{
  memoizedProps: {{
    onCommitRename: (agent, title) => {{ globalThis.__renamed = {{id: agent.id, title}}; }},
    agent: {{id: agentId, name: 'old title'}},
  }},
  return: null,
}};
row.__reactFiber$test = fiber;

globalThis.document = {{
  querySelectorAll(sel) {{
    if (sel.includes('glass-sidebar-agent-row') || sel.includes('data-sidebar-item-key')) {{
      return [row];
    }}
    return [];
  }},
}};

const byKey = glassSidebarAgentId(row);
const byHref = sessionIdFromGlassHref(href);
const found = findGlassSidebarRowByAgentId(agentId);
const molten = findMoltenCommitRename(row);
molten.onCommitRename(molten.agent, '25750 Glass infra repair');
process.stdout.write(JSON.stringify({{
  byKey,
  byHref,
  foundKey: found && found.getAttribute('data-sidebar-item-key'),
  renamed: globalThis.__renamed,
}}));
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["byKey"] == _AGENT
    assert out["byHref"] == _AGENT
    assert out["foundKey"] == _AGENT
    assert out["renamed"] == {"id": _AGENT, "title": "25750 Glass infra repair"}


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_node_href_only_row_resolves_without_item_key() -> None:
    script = f"""
{GLASS_SIDEBAR_ROW_ID_FN}
const agentId = {json.dumps(_AGENT)};
const href = 'workspace:view:chat/agent?' + encodeURIComponent(JSON.stringify({{sessionId: agentId}}));
function el(tag, attrs, kids) {{
  const node = {{
    tagName: tag,
    attrs: attrs || {{}},
    children: kids || [],
    parentElement: null,
    getAttribute(name) {{ return this.attrs[name] == null ? null : String(this.attrs[name]); }},
    querySelector(sel) {{
      const all = [];
      const walk = (n) => {{ (n.children || []).forEach((c) => {{ all.push(c); walk(c); }}); }};
      walk(this);
      if (sel.includes('a[href')) return all.find((n) => n.tagName === 'A') || null;
      return null;
    }},
    querySelectorAll(sel) {{
      const all = [];
      const walk = (n) => {{ (n.children || []).forEach((c) => {{ all.push(c); walk(c); }}); }};
      walk(this);
      if (sel.includes('a[href')) return all.filter((n) => n.tagName === 'A');
      return [];
    }},
    closest() {{ return this; }},
  }};
  for (const c of node.children) c.parentElement = node;
  return node;
}}
const link = el('A', {{href}});
const row = el('DIV', {{'data-perf-id': 'glass-sidebar-agent-row'}}, [link]);
link.parentElement = row;
globalThis.document = {{
  querySelectorAll(sel) {{
    if (sel.includes('glass-sidebar-agent-row') || sel.includes('data-sidebar-item-key')) return [row];
    return [];
  }},
}};
process.stdout.write(JSON.stringify({{
  id: glassSidebarAgentId(row),
  found: !!findGlassSidebarRowByAgentId(agentId),
}}));
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["id"] == _AGENT
    assert out["found"] is True
