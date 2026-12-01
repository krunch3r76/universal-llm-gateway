"""Shared Cursor Glass instantiationService lookup and composer CDP scripts."""

from __future__ import annotations

import json

from cursor_bridge.chat_target import stale_wake_lines_js
from cursor_bridge.glass_agent_run_state import AGENT_RUN_STATE_FN
from cursor_bridge.molten_composer_submit_js import MOLTEN_COMPOSER_SERVICE_MAP_FN

GLASS_SERVICE_MAP_FN = r"""
function glassServiceMap(startEl) {
  const fiberKey = (el) => Object.keys(el).find((k) => k.startsWith('__reactFiber$')) || null;
  let el = startEl;
  if (!fiberKey(el) && el.parentElement) el = el.parentElement;
  const fk = fiberKey(el);
  if (!fk) return null;
  let f = el[fk];
  for (let i = 0; i < 250 && f; i++, f = f.return) {
    const entries = f.memoizedProps && f.memoizedProps.value && f.memoizedProps.value.workspace
      && f.memoizedProps.value.workspace.instantiationService
      && f.memoizedProps.value.workspace.instantiationService._services
      && f.memoizedProps.value.workspace.instantiationService._services._entries;
    if (!entries || typeof entries.entries !== 'function') continue;
    const byId = new Map();
    for (const [k, ent] of entries.entries()) {
      const inst = ent && (ent.instance !== undefined ? ent.instance : ent);
      byId.set(String(k), inst);
    }
    return byId;
  }
  return null;
}
"""

# Cursor 3.32 Grok Build / Molten dropped workspace.instantiationService on the
# Agents Window page. New-agent creation goes through layout.openNewAgentPage.
MOLTEN_OPEN_NEW_AGENT_FN = r"""
function findMoltenLayout(startEl) {
  const fiberKey = (el) => Object.keys(el || {}).find((k) => k.startsWith('__reactFiber$')) || null;
  const starts = [];
  if (startEl) starts.push(startEl);
  for (const el of document.querySelectorAll('[data-perf-id="glass-sidebar-agent-row"]')) starts.push(el);
  const prompt = document.querySelector('[aria-label="Prompt"][contenteditable="true"]');
  if (prompt) starts.push(prompt);
  if (document.body) starts.push(document.body);
  for (const anchor of starts) {
    let el = anchor;
    if (!fiberKey(el) && el.parentElement) el = el.parentElement;
    const fk = fiberKey(el);
    if (!fk) continue;
    let f = el[fk];
    for (let i = 0; i < 300 && f; i++, f = f.return) {
      let c = f.dependencies && f.dependencies.firstContext;
      let ci = 0;
      while (c && ci < 60) {
        const mv = c.memoizedValue;
        if (mv && typeof mv.openNewAgentPage === 'function') return mv;
        c = c.next;
        ci++;
      }
    }
  }
  return null;
}
function moltenRepoSection(el) {
  let node = el;
  for (let i = 0; i < 12 && node; i++, node = node.parentElement) {
    const scope = node.getAttribute && (
      node.getAttribute('data-sidebar-section')
      || node.getAttribute('data-sidebar-motion-scope')
    );
    if (scope) return String(scope);
  }
  // React props often carry the section when the DOM attribute is absent.
  const fiberKey = (n) => Object.keys(n || {}).find((k) => k.startsWith('__reactFiber$')) || null;
  let cur = el;
  for (let d = 0; d < 8 && cur; d++, cur = cur.parentElement) {
    const fk = fiberKey(cur);
    if (!fk) continue;
    let f = cur[fk];
    for (let i = 0; i < 20 && f; i++, f = f.return) {
      const p = f.memoizedProps;
      if (!p) continue;
      const scope = p['data-sidebar-section'] || p['data-sidebar-motion-scope'];
      if (scope) return String(scope);
    }
  }
  return '';
}
function pickMoltenNewAgentButton() {
  // Prefer the hub checkout over tempworkspace. Two ULG rows exist on Orion:
  // local NFS and ssh:io of the same path — prefer ssh:io (where the attended
  // Beta Agents Window lives), then local NFS, then any ULG label.
  const preferred = [
    'repository:ssh:io:/mnt/torus/projects/universal-llm-gateway',
    'repository:/mnt/torus/projects/universal-llm-gateway',
  ];
  const btns = Array.from(document.querySelectorAll('[aria-label^="New Agent in "]'));
  const ranked = [];
  for (const el of btns) {
    const aria = el.getAttribute('aria-label') || '';
    const section = moltenRepoSection(el);
    if (/tempworkspace/i.test(aria) || /tempworkspace/i.test(section)) continue;
    let score = 100;
    const prefIdx = preferred.indexOf(section);
    if (prefIdx >= 0) score = prefIdx;
    else if (/universal-llm-gateway/i.test(aria) || /universal-llm-gateway/i.test(section)) score = 50;
    else continue;
    ranked.push({el, aria, section, score});
  }
  ranked.sort((a, b) => a.score - b.score);
  return ranked[0] || null;
}
async function moltenOpenNewAgentAndSubmit(text) {
  // Repo-scoped "New Agent in …" binds the worker cwd. Bare openNewAgentPage()
  // lands in tempworkspace on Orion Glass.
  const picked = pickMoltenNewAgentButton();
  let method = '';
  let section = '';
  if (picked) {
    picked.el.click();
    method = 'new-agent-in-repo+glass-composer-send';
    section = picked.section || picked.aria;
  } else {
    const layout = findMoltenLayout(
      document.querySelector('[data-perf-id="glass-sidebar-agent-row"]')
        || document.querySelector('[aria-label="Prompt"][contenteditable="true"]')
    );
    if (!layout) return {ok: false, reason: 'no_services', detail: 'no_molten_layout_or_repo_button'};
    try { layout.openNewAgentPage(); } catch (e) {
      return {ok: false, reason: 'no_services', detail: String((e && e.message) || e)};
    }
    method = 'openNewAgentPage+glass-composer-send';
    section = 'unscoped_fallback';
  }
  await new Promise((r) => setTimeout(r, 500));
  const prompt = document.querySelector('[aria-label="Prompt"][contenteditable="true"]');
  if (!prompt) return {ok: false, reason: 'no_prompt', transport: 'molten_open_new_agent', method, section};
  prompt.focus();
  document.execCommand('selectAll', false, null);
  document.execCommand('insertText', false, text);
  await new Promise((r) => setTimeout(r, 150));
  const send = document.querySelector('[data-perf-id="glass-composer-send"]');
  if (!send || send.disabled) {
    return {ok: false, reason: 'no_send', transport: 'molten_open_new_agent', method, section,
      draft: (prompt.innerText || '').slice(0, 120)};
  }
  send.click();
  await new Promise((r) => setTimeout(r, 800));
  return {
    ok: true,
    delivered: true,
    transport: 'molten_open_new_agent',
    method,
    section,
    draft_cleared: !(prompt.innerText || '').trim(),
  };
}
"""

# Molten 3.32 Agents Window: composers are sidebar rows on the Grok Build shell.
# Identity is LI[data-sidebar-item-key=<uuid>] and/or
# href workspace:view:chat/agent?{"sessionId":"<uuid>"} (sessionId == agent_id).
# Legacy data-agent-id / data-sidebar-file-drop-agent-id may still appear pre-3.32.
GLASS_SIDEBAR_ROW_ID_FN = r"""
function sessionIdFromGlassHref(href) {
  const rawHref = String(href || '').trim();
  if (!rawHref) return '';
  const q = rawHref.indexOf('?');
  if (q < 0) return '';
  let raw = rawHref.slice(q + 1);
  try { raw = decodeURIComponent(raw); } catch (_) {}
  try {
    if (raw.startsWith('{')) {
      const obj = JSON.parse(raw);
      return String((obj && (obj.sessionId || obj.agentId)) || '').trim();
    }
  } catch (_) {}
  const m = raw.match(/(?:^|[?&])sessionId=([^&]+)/);
  if (!m) return '';
  try { return decodeURIComponent(m[1]).trim(); } catch (_) { return String(m[1] || '').trim(); }
}
function glassSidebarAgentId(el) {
  if (!el) return '';
  const key = (el.getAttribute && el.getAttribute('data-sidebar-item-key') || '').trim();
  if (key) return key;
  const legacy = (el.getAttribute && (
    el.getAttribute('data-sidebar-file-drop-agent-id')
    || el.getAttribute('data-agent-id')
  ) || '').trim();
  if (legacy) return legacy;
  const anchors = [];
  if (el.getAttribute && el.getAttribute('href')) anchors.push(el);
  if (el.querySelectorAll) {
    for (const a of el.querySelectorAll('a[href]')) anchors.push(a);
  }
  for (const a of anchors) {
    const sid = sessionIdFromGlassHref(a.getAttribute && a.getAttribute('href'));
    if (sid) return sid;
  }
  if (el.closest) {
    const li = el.closest('li[data-sidebar-item-key]');
    if (li && li !== el) {
      const k = (li.getAttribute('data-sidebar-item-key') || '').trim();
      if (k) return k;
    }
  }
  return '';
}
function findGlassSidebarRowByAgentId(target) {
  const want = String(target || '').trim();
  if (!want) return null;
  const rows = document.querySelectorAll(
    '[data-perf-id="glass-sidebar-agent-row"], li[data-sidebar-item-key], [data-sidebar-item-key]'
  );
  for (const el of rows) {
    if (glassSidebarAgentId(el) !== want) continue;
    return (el.closest && el.closest('[data-perf-id="glass-sidebar-agent-row"]')) || el;
  }
  return null;
}
function findMoltenCommitRename(row) {
  const fiberKey = (n) => Object.keys(n || {}).find((k) => k.startsWith('__reactFiber$')) || null;
  const starts = [];
  if (row) starts.push(row);
  if (row && row.parentElement) starts.push(row.parentElement);
  for (const start of starts) {
    let el = start;
    if (!fiberKey(el) && el.parentElement) el = el.parentElement;
    const fk = fiberKey(el);
    if (!fk) continue;
    let f = el[fk];
    for (let i = 0; i < 300 && f; i++, f = f.return) {
      const p = f.memoizedProps;
      if (p && typeof p.onCommitRename === 'function' && p.agent) {
        return { onCommitRename: p.onCommitRename, agent: p.agent };
      }
    }
  }
  return null;
}
"""


RESOLVE_WORKSPACE_SERVICES_FN = r"""
function resolveWorkspaceServices(rootMap, agentId) {
  const extractEnv = (h) => (h && ((h.environment && h.environment._value) || h.environment
    || (h.location && h.location.environment) || h.workspaceIdentifier)) || null;
  const isUlgEnv = (env) => String((env && env.uri && (env.uri.fsPath || env.uri.path)) || '')
    .includes('universal-llm-gateway');
  const instPath = (inst) => {
    const wi = inst && inst.workspaceIdentifier;
    const uri = wi && wi.uri;
    return String((uri && (uri.fsPath || uri.path)) || inst.folderUri || inst.displayName
      || inst.name || '');
  };
  const repo = rootMap.get('agentRepositoryService');
  const wcs = rootMap.get('workspaceCollectionService');
  const glassActive = rootMap.get('glassActiveAgentService');
  let activeId = '';
  if (glassActive && typeof glassActive.getActiveAgentId === 'function') {
    try { activeId = String(glassActive.getActiveAgentId() || '').trim(); } catch (e) {}
  }
  if (!activeId) {
    const activeRow = document.querySelector('[data-perf-id="glass-sidebar-agent-row"][data-active="true"]')
      || document.querySelector('.ui-sidebar-menu-button-trigger[aria-current="page"]')
        ?.closest('[data-perf-id="glass-sidebar-agent-row"]');
    if (activeRow) {
      activeId = (activeRow.getAttribute('data-sidebar-file-drop-agent-id')
        || activeRow.getAttribute('data-agent-id') || '').trim();
    }
  }
  const resolvedAgentId = String(agentId || activeId || '').trim();
  const explicitAgentId = String(agentId || '').trim();
  let targetEnv = null;
  let matchedInst = null;
  if (explicitAgentId && repo && typeof repo.getAgentHeader === 'function') {
    try {
      const env = extractEnv(repo.getAgentHeader(explicitAgentId));
      if (env) targetEnv = env;
    } catch (e) {}
  }
  const envKey = (env) => String((env && env.uri && (env.uri.path || env.uri.fsPath)) || (env && env.id) || '');
  if (targetEnv && wcs && typeof wcs.getWorkspaceInstances === 'function') {
    try {
      const want = envKey(targetEnv);
      const list = [...(wcs.getWorkspaceInstances() || [])];
      matchedInst = list.find((inst) => want && envKey(inst && inst.workspaceIdentifier) === want) || null;
    } catch (e) {}
  }
  if (!targetEnv && wcs && typeof wcs.getWorkspaceInstances === 'function') {
    try {
      const instances = wcs.getWorkspaceInstances();
      const list = Array.isArray(instances) ? instances : (instances ? [...instances] : []);
      const ulg = list.filter((inst) => isUlgEnv(inst && inst.workspaceIdentifier)
        || instPath(inst).includes('universal-llm-gateway'));
      if (ulg.length > 0) {
        matchedInst = ulg.find((inst) => {
          const uri = inst && inst.workspaceIdentifier && inst.workspaceIdentifier.uri;
          return uri && uri.scheme === 'vscode-remote';
        }) || ulg.find((inst) => {
          const uri = inst && inst.workspaceIdentifier && inst.workspaceIdentifier.uri;
          return !uri || uri.scheme !== 'empty-window';
        }) || ulg[0];
        targetEnv = matchedInst && (matchedInst.workspaceIdentifier || matchedInst.identifier);
      }
      if (!targetEnv && repo && activeId && typeof repo.getAgentHeader === 'function') {
        try {
          const env = extractEnv(repo.getAgentHeader(activeId));
          if (env) targetEnv = env;
        } catch (e) {}
      }
      if (!targetEnv) {
        const nonEmpty = list.find((inst) => {
          const wi = inst && inst.workspaceIdentifier;
          return wi && wi.id !== 'empty-window';
        });
        if (nonEmpty) {
          matchedInst = nonEmpty;
          targetEnv = nonEmpty.workspaceIdentifier || nonEmpty.identifier;
        }
      }
    } catch (e) {}
  }
  let merged = rootMap;
  const mergeFromInst = (wsInst) => {
    const entries = wsInst && wsInst.instantiationService
      && wsInst.instantiationService._services
      && wsInst.instantiationService._services._entries;
    if (entries && typeof entries.entries === 'function') {
      merged = new Map(rootMap);
      for (const [k, ent] of entries.entries()) {
        const inst = ent && (ent.instance !== undefined ? ent.instance : ent);
        merged.set(String(k), inst);
      }
    }
  };
  if (matchedInst && matchedInst.instantiationService) {
    try { mergeFromInst(matchedInst); } catch (e) {}
  } else if (wcs && targetEnv && typeof wcs.getWorkspaceInstance === 'function') {
    try { mergeFromInst(wcs.getWorkspaceInstance(targetEnv)); } catch (e) {}
  }
  return { services: merged, targetEnv, agentId: resolvedAgentId,
    instanceMatched: merged !== rootMap };
}
"""


RESOLVE_COMPOSER_FOR_AGENT_FN = r"""
async function resolveComposerForAgent(byId, agentId) {
  const target = String(agentId || '').trim();
  if (!target) return {ok: false, reason: 'no_agent_id'};
  let rowFound = false;
  for (const el of document.querySelectorAll('[data-perf-id="glass-sidebar-agent-row"]')) {
    const id = (el.getAttribute('data-sidebar-file-drop-agent-id')
      || el.getAttribute('data-agent-id') || '').trim();
    if (id !== target) continue;
    rowFound = true;
    const active = el.getAttribute('data-active') === 'true'
      || el.querySelector('[aria-current="page"]');
    if (!active) el.click();
    break;
  }
  const glassActive = byId.get('glassActiveAgentService');
  if (glassActive && typeof glassActive.setActiveAgentId === 'function') {
    try { await glassActive.setActiveAgentId(target); } catch (e) {}
  }
  const idsToTry = [target];
  let { services } = resolveWorkspaceServices(byId, target);
  const repo = services.get('agentRepositoryService') || byId.get('agentRepositoryService');
  if (repo && typeof repo.getAgentHeader === 'function') {
    try {
      const h = repo.getAgentHeader(target);
      for (const key of ['composerId', 'id', 'agentId']) {
        const alt = String((h && h[key]) || '').trim();
        if (alt && !idsToTry.includes(alt)) idsToTry.push(alt);
      }
      ({ services } = resolveWorkspaceServices(byId, target));
    } catch (e) {}
  }
  const composerDataService = services.get('composerDataService');
  const composerChatService = services.get('composerChatService');
  const composerUtilsService = services.get('composerUtilsService');
  if (!composerDataService || !composerChatService) {
    return {ok: false, reason: 'missing_services', agent_id: target, row_found: rowFound};
  }
  for (const id of idsToTry) {
    try {
      const handle = await composerDataService.getComposerHandleById(id);
      if (handle) {
        return {
          ok: true, handle, agent_id: id, composerDataService, composerChatService,
          composerUtilsService, services, row_found: rowFound, tried_ids: idsToTry,
        };
      }
    } catch (e) {}
  }
  return {ok: false, reason: 'no_handle', agent_id: target, row_found: rowFound, tried_ids: idsToTry};
}
"""


def _resolve_catalog_js() -> str:
    return r"""
const slugShape = (id) => typeof id === 'string' && id.length > 0 && !/\s/.test(id);
const parseEffort = (text) => {
  const lower = text.toLowerCase();
  if (/\bxhigh\b|extra\s+high/.test(lower)) return 'xhigh';
  if (/\bhigh\b/.test(lower)) return 'high';
  if (/\bmedium\b/.test(lower)) return 'medium';
  if (/\blow\b/.test(lower)) return 'low';
  return null;
};
const mapFromLabel = (labelStr) => {
  const lower = labelStr.toLowerCase();
  const effort = parseEffort(lower);
  if (lower.includes('gemini') && lower.includes('4') && lower.includes('argon')) {
    return {
      modelId: 'gemini-4-argon',
      parameters: [{ id: 'reasoning_effort', value: effort || 'low' }],
    };
  }
  if (lower.includes('grok') && lower.includes('4.7')) {
    return {
      modelId: 'grok-4.7',
      parameters: [
        { id: 'context', value: '256k' },
        { id: 'reasoning_effort', value: effort || 'xhigh' },
        { id: 'fast', value: 'false' },
      ],
    };
  }
  if (lower.includes('composer') && lower.includes('2.5')) {
    return { modelId: 'composer-2.5', parameters: [] };
  }
  if (lower.includes('opus') && (lower.includes('5.5') || lower.includes('5-5'))) {
    return {
      modelId: 'claude-opus-5-5',
      parameters: [{ id: 'effort', value: effort || 'high' }],
    };
  }
  if (lower.includes('opus') && lower.includes('5')
      && !lower.includes('5.5') && !lower.includes('5-5')) {
    return {
      modelId: 'claude-opus-5',
      parameters: [{ id: 'reasoning_effort', value: effort || 'high' }],
    };
  }
  if (lower.includes('sonnet') && (lower.includes('5.5') || lower.includes('5-5'))) {
    return {
      modelId: 'claude-sonnet-5-5',
      parameters: [{ id: 'reasoning_effort', value: effort || 'high' }],
    };
  }
  if (lower.includes('fable') && (lower.includes('5.1') || lower.includes('5-1'))) {
    return {
      modelId: 'claude-fable-5-1',
      parameters: [{ id: 'reasoning_effort', value: effort || 'xhigh' }],
    };
  }
  const stripped = labelStr.replace(/\s+(extra\s+high|xhigh|high|medium|low|fast)$/i, '').trim();
  const slug = stripped.toLowerCase().replace(/\s+/g, '-');
  if (slugShape(slug)) {
    const params = effort ? [{ id: 'reasoning_effort', value: effort }] : [];
    return { modelId: slug, parameters: params };
  }
  return null;
};
function catalogNameSet(modelConfigService) {
  if (!modelConfigService || typeof modelConfigService.getAvailableDefaultModels !== 'function') {
    return null;
  }
  try {
    const models = modelConfigService.getAvailableDefaultModels();
    const list = Array.isArray(models) ? models : [];
    const names = new Set();
    for (const m of list) {
      if (!m || typeof m !== 'object') continue;
      const name = String(m.name || '').trim();
      const server = String(m.serverModelName || '').trim();
      if (name) names.add(name);
      if (server) names.add(server);
    }
    return { names, empty: !list.length };
  } catch (e) {
    return null;
  }
}
async function pickCatalogModel(modelConfigService, modelLabel, catRaw) {
  const requested = String(modelLabel || '').trim();
  const tried = [];
  const push = (id) => {
    const s = String(id || '').trim();
    if (s && !tried.includes(s)) tried.push(s);
  };
  if (catRaw && catRaw.modelId) push(catRaw.modelId);
  const mapped = mapFromLabel(requested);
  if (mapped && mapped.modelId) push(mapped.modelId);
  const stripped = requested.replace(/\s+(extra\s+high|xhigh|high|medium|low|fast)$/i, '').trim();
  const slug = stripped.toLowerCase().replace(/\s+/g, '-');
  if (slugShape(slug)) push(slug);
  push(requested);
  const catInfo = catalogNameSet(modelConfigService);
  if (!catInfo) {
    return { status: 'catalog_unavailable', requested, applied_model_id: null, tried };
  }
  if (catInfo.empty) {
    return { status: 'catalog_unavailable', requested, applied_model_id: null, tried };
  }
  for (const cand of tried) {
    if (catInfo.names.has(cand)) {
      return { status: 'hit', requested, applied_model_id: cand, tried };
    }
  }
  return { status: 'not_in_catalog', requested, applied_model_id: null, tried };
}
async function resolveCatalog(modelConfigService, label) {
  const q = String(label || '').trim();
  if (!q) return null;
  if (modelConfigService && typeof modelConfigService.resolveModelNameToCatalog === 'function') {
    try {
      const cat = await modelConfigService.resolveModelNameToCatalog(q);
      if (cat && typeof cat === 'object') {
        if (slugShape(cat.modelId)) {
          return { modelId: cat.modelId, parameters: cat.parameters || [] };
        }
        if (slugShape(cat.modelName)) {
          return { modelId: cat.modelName, parameters: cat.parameters || [] };
        }
        const mapped = mapFromLabel(q);
        if (mapped) return mapped;
      }
      if (typeof cat === 'string') {
        if (slugShape(cat)) return { modelId: cat, parameters: [] };
        const mapped = mapFromLabel(q) || mapFromLabel(cat);
        if (mapped) return mapped;
      }
    } catch (e) { /* fall through */ }
  }
  return mapFromLabel(q) || { modelId: q, parameters: [] };
}
"""


LOAD_PARAMETER_DEFINITIONS_FN = r"""
function loadParameterDefinitions(modelConfigService, modelId) {
  if (!modelConfigService || typeof modelConfigService.getAvailableDefaultModels !== 'function') {
    return { defs: [], warnings: ['parameterDefinitions unavailable'] };
  }
  try {
    const models = modelConfigService.getAvailableDefaultModels();
    const list = Array.isArray(models) ? models : [];
    const mid = String(modelId || '').trim();
    for (const m of list) {
      if (!m || typeof m !== 'object') continue;
      const name = String(m.name || m.serverModelName || '').trim();
      if (name === mid) {
        const defs = m.parameterDefinitions;
        return { defs: Array.isArray(defs) ? defs : [], warnings: [] };
      }
    }
    return { defs: [], warnings: [`no parameterDefinitions for model ${mid}`] };
  } catch (e) {
    return { defs: [], warnings: ['parameterDefinitions load failed'] };
  }
}
"""

APPLY_HOUSE_KNOBS_FN = r"""
function defAllowedValues(defn) {
  if (!defn || typeof defn !== 'object') return null;
  for (const key of ['enum', 'values', 'allowedValues']) {
    const raw = defn[key];
    if (Array.isArray(raw) && raw.length) return raw.map((v) => String(v));
  }
  if (String(defn.type || '').toLowerCase() === 'boolean') return ['false', 'true'];
  return null;
}
function suffixToken(defId) {
  const parts = String(defId || '').replace(/-/g, '_').split('_').filter(Boolean);
  return parts.length ? parts[parts.length - 1] : String(defId || '');
}
function resolveKnobDefId(knobKey, defs) {
  const byId = new Map();
  for (const d of defs) {
    if (d && d.id != null) byId.set(String(d.id), d);
  }
  if (byId.has(knobKey)) return { defId: knobKey, warning: null };
  const matches = [];
  for (const d of defs) {
    if (!d || d.id == null) continue;
    if (suffixToken(String(d.id)) === knobKey) matches.push(String(d.id));
  }
  if (matches.length === 1) return { defId: matches[0], warning: null };
  if (matches.length > 1) {
    return { defId: null, warning: `ambiguous knob ${knobKey} matches def ids ${matches.join(',')}` };
  }
  return { defId: null, warning: `unmapped knob ${knobKey}` };
}
function mapHouseKnobParameters(defs, knobs, existingParameters) {
  const warnings = [];
  const params = [];
  for (const entry of existingParameters || []) {
    if (!entry || entry.id == null) continue;
    const val = entry.value;
    if (val == null || String(val).trim() === '') continue;
    params.push({ id: String(entry.id), value: String(val) });
  }
  const validDefIds = new Set(
    defs.filter((d) => d && d.id != null).map((d) => String(d.id)),
  );
  if (!validDefIds.size) {
    warnings.push('missing parameterDefinitions for model');
    return { parameters: params, knob_warnings: warnings };
  }
  const filtered = params.filter((p) => validDefIds.has(p.id));
  const setParam = (id, value) => {
    const s = String(value);
    const idx = filtered.findIndex((p) => p && p.id === id);
    const entry = { id, value: s };
    if (idx >= 0) filtered[idx] = entry;
    else filtered.push(entry);
  };
  for (const [knobKey, rawValue] of Object.entries(knobs || {})) {
    if (rawValue == null || String(rawValue).trim() === '') continue;
    const value = String(rawValue).trim();
    const { defId, warning } = resolveKnobDefId(knobKey, defs);
    if (warning) {
      warnings.push(warning);
      continue;
    }
    const defn = defs.find((d) => d && String(d.id) === defId) || {};
    const allowed = defAllowedValues(defn);
    if (allowed && !allowed.includes(value)) {
      warnings.push(`knob ${knobKey} value ${value} outside allowed ${allowed.join(',')}`);
      continue;
    }
    setParam(defId, value);
  }
  return { parameters: filtered, knob_warnings: warnings };
}
async function applyHouseKnobs(modelConfigService, cat, knobs) {
  if (!cat || !cat.modelId || !knobs || typeof knobs !== 'object') {
    return { ...cat, knob_warnings: [] };
  }
  const loaded = loadParameterDefinitions(modelConfigService, cat.modelId);
  const mapped = mapHouseKnobParameters(
    loaded.defs,
    knobs,
    Array.isArray(cat.parameters) ? cat.parameters : [],
  );
  const knob_warnings = [...loaded.warnings, ...mapped.knob_warnings];
  return { modelId: cat.modelId, parameters: mapped.parameters, knob_warnings };
}
"""


def launch_new_agent_tab_js(
    message: str,
    model_query: str,
    model_knobs: dict[str, str] | None = None,
    requested_agent_id: str | None = None,
    *,
    strict_catalog_model: bool = False,
) -> str:
    """CDP expression: create agent tab, set model from label plus house knobs, submit."""
    msg = json.dumps(message)
    mq_stripped = str(model_query or "").strip()
    mq = json.dumps(mq_stripped)
    if mq_stripped and model_knobs is not None:
        knobs_line = f"  const houseKnobs = {json.dumps(model_knobs)};\n"
    else:
        knobs_line = "  const houseKnobs = null;\n"
    req_id = json.dumps(str(requested_agent_id or "").strip())
    strict_js = "true" if strict_catalog_model else "false"
    return (
        "(async () => {\n"
        f"{GLASS_SERVICE_MAP_FN}\n"
        f"{MOLTEN_OPEN_NEW_AGENT_FN}\n"
        f"{RESOLVE_WORKSPACE_SERVICES_FN}\n"
        f"{_resolve_catalog_js()}\n"
        f"{LOAD_PARAMETER_DEFINITIONS_FN}\n"
        f"{APPLY_HOUSE_KNOBS_FN}\n"
        f"  const requestedAgentId = {req_id};\n"
        f"  const strictCatalogModel = {strict_js};\n"
        "  const task = async () => {\n"
        "  let hopKnobWarnings = [];\n"
        "  let modelPick = null;\n"
        "  const withModelPick = (row) => (modelPick ? { ...row, model_pick: modelPick } : row);\n"
        "  const text = "
        f"{msg};\n"
        "  const modelLabel = "
        f"{mq};\n"
        f"{knobs_line}"
        "  const anchor = document.querySelector('[data-perf-id=\"glass-sidebar-agent-row\"]')"
        ' || document.querySelector(\'[aria-label="Prompt"][contenteditable="true"]\');\n'
        "  if (!anchor) return {ok: false, reason: 'no_anchor'};\n"
        "  const byId = glassServiceMap(anchor);\n"
        "  if (!byId) {\n"
        "    // Grok Build / Molten: no instantiationService — open + DOM send.\n"
        "    // Catalog/modelConfigService is also absent; do not refuse on\n"
        "    // strictCatalogModel here or spawn_tab can never land on Molten.\n"
        "    if (modelLabel) {\n"
        "      modelPick = { status: 'catalog_unavailable', requested: String(modelLabel || '').trim(),\n"
        "        applied_model_id: null, tried: [String(modelLabel || '').trim()],\n"
        "        detail: 'molten_fallback_no_model_config_service' };\n"
        "    }\n"
        "    const molten = await moltenOpenNewAgentAndSubmit(text);\n"
        "    return withModelPick(molten);\n"
        "  }\n"
        "  const agentRepositoryService = byId.get('agentRepositoryService');\n"
        "  const glassActiveAgentService = byId.get('glassActiveAgentService');\n"
        "  const composerService = byId.get('composerService');\n"
        "  const composerDataService = byId.get('composerDataService');\n"
        "  const modelConfigService = byId.get('modelConfigService');\n"
        "  const composerChatService = byId.get('composerChatService');\n"
        "  let modelConfig = null;\n"
        "  if (modelLabel && modelConfigService) {\n"
        "    const catRaw = await resolveCatalog(modelConfigService, modelLabel);\n"
        "    modelPick = await pickCatalogModel(modelConfigService, modelLabel, catRaw);\n"
        "    if (strictCatalogModel && modelPick.status === 'not_in_catalog') {\n"
        "      return {ok: false, reason: 'model_not_in_catalog', model_pick: modelPick};\n"
        "    }\n"
        "    let cat = null;\n"
        "    if (modelPick.status === 'hit' && modelPick.applied_model_id) {\n"
        "      cat = {\n"
        "        modelId: modelPick.applied_model_id,\n"
        "        parameters: (catRaw && catRaw.parameters) ? catRaw.parameters : [],\n"
        "      };\n"
        "    } else if (modelPick.status !== 'not_in_catalog' && catRaw && catRaw.modelId) {\n"
        "      cat = catRaw;\n"
        "    }\n"
        "    if (cat && houseKnobs) {\n"
        "      cat = await applyHouseKnobs(modelConfigService, cat, houseKnobs);\n"
        "    }\n"
        "    if (cat && cat.knob_warnings) hopKnobWarnings = cat.knob_warnings;\n"
        "    if (cat && cat.modelId) {\n"
        "      modelConfig = {\n"
        "        modelName: cat.modelId,\n"
        "        maxMode: false,\n"
        "        selectedModels: [{ modelId: cat.modelId, parameters: cat.parameters || [] }],\n"
        "      };\n"
        "    }\n"
        "  } else if (modelLabel) {\n"
        "    const requested = String(modelLabel || '').trim();\n"
        "    modelPick = { status: 'catalog_unavailable', requested, applied_model_id: null, tried: [requested] };\n"
        "    if (strictCatalogModel) {\n"
        "      return {ok: false, reason: 'model_catalog_unavailable', model_pick: modelPick};\n"
        "    }\n"
        "  }\n"
        "  const { targetEnv } = resolveWorkspaceServices(byId, '');\n"
        "  if (requestedAgentId && agentRepositoryService"
        " && typeof agentRepositoryService.getAgentHeader === 'function') {\n"
        "    try {\n"
        "      const existing = agentRepositoryService.getAgentHeader(requestedAgentId);\n"
        "      if (existing) {\n"
        "        return withModelPick({ok: true, agent_id: requestedAgentId, editor_agent_id: requestedAgentId,\n"
        "          transport: 'cdp_glass_services', method: 'already_created',\n"
        "          knob_warnings: hopKnobWarnings});\n"
        "      }\n"
        "    } catch (e) {}\n"
        "  }\n"
        "  if (agentRepositoryService && typeof agentRepositoryService.createAgent === 'function'"
        " && targetEnv) {\n"
        "    const created = await agentRepositoryService.createAgent(\n"
        "      text,\n"
        "      { type: 'existing', environment: targetEnv },\n"
        "      {\n"
        "        composerId: requestedAgentId || undefined,\n"
        "        modelConfig,\n"
        "        destination: { type: 'local' },\n"
        "        promptPreview: text.slice(0, 120),\n"
        "        richText: text,\n"
        "        unifiedMode: 'agent',\n"
        "        skipFocusAfterSubmission: false,\n"
        "      },\n"
        "    );\n"
        "    const agentId = (typeof created === 'string' ? created\n"
        "      : (created && ((created.header && created.header.id)\n"
        "        || (created._inner && created._inner.agentId) || created.agentId\n"
        "        || created.composerId || created.id || created.stableId))) || '';\n"
        "    if (!agentId) return withModelPick({ok: false, reason: 'no_agent_id'});\n"
        "    if (glassActiveAgentService && typeof glassActiveAgentService.setActiveAgentId === 'function') {\n"
        "      await glassActiveAgentService.setActiveAgentId(agentId);\n"
        "    }\n"
        "    return withModelPick({ok: true, agent_id: agentId, editor_agent_id: agentId,\n"
        "      transport: 'cdp_glass_services', method: 'createAgent',\n"
        "      knob_warnings: hopKnobWarnings});\n"
        "  }\n"
        "  if (!composerService || !composerDataService || !composerChatService) {\n"
        "    return {ok: false, reason: 'missing_services'};\n"
        "  }\n"
        "  const created = await composerService.createComposer({\n"
        "    skipShowAndFocus: true,\n"
        "    skipFocus: true,\n"
        "    skipSelect: true,\n"
        "    openInNewTab: true,\n"
        "    unifiedMode: 'agent',\n"
        "    partialState: { unifiedMode: 'agent' },\n"
        "  });\n"
        "  const agentId = created && created.composerId;\n"
        "  if (!agentId) return {ok: false, reason: 'no_composer_id'};\n"
        "  const handle = await composerDataService.getComposerHandleById(agentId);\n"
        "  if (!handle) return {ok: false, reason: 'no_handle', agent_id: agentId};\n"
        "  if (modelConfig) {\n"
        "    modelConfigService.setModelConfigForComposer(handle, modelConfig, 'composer');\n"
        "  }\n"
        "  const prompt = document.querySelector(\n"
        '    \'[aria-label="Prompt"][contenteditable="true"][data-sidebar-file-drop-editor-agent-id="\' + agentId + \'"]\'\n'
        "  );\n"
        "  const hasDomEditor = prompt && prompt.editor && prompt.editor.commands;\n"
        f"  const stale = {stale_wake_lines_js('text')};\n"
        "  if (hasDomEditor) {\n"
        "    const existing = (prompt.innerText || '').trim();\n"
        "    if (existing.length > 0 && !stale && existing !== String(text || '').trim()) {\n"
        "      return withModelPick({ok: false, reason: 'composer_not_empty', draft: existing, agent_id: agentId});\n"
        "    }\n"
        "  }\n"
        "  const composerUtilsService = byId.get('composerUtilsService');\n"
        "  const clearDraft = () => {\n"
        "    try {\n"
        "      if (composerUtilsService && handle) composerUtilsService.clearText(handle);\n"
        "    } catch (_) {}\n"
        "    try {\n"
        "      if (prompt?.editor?.commands?.clearContent) prompt.editor.commands.clearContent();\n"
        "    } catch (_) {}\n"
        "  };\n"
        "  let resolveDispatched;\n"
        "  const dispatchedPromise = new Promise((r) => { resolveDispatched = r; });\n"
        "  const submitOpts = {\n"
        "    richText: text,\n"
        "    skipFocusAfterSubmission: true,\n"
        "    steerIntent: true,\n"
        "    ignoreQueuing: true,\n"
        "    _internalOnMessageRendered: () => { clearDraft(); resolveDispatched('rendered'); },\n"
        "    onDidSendRequest: () => { clearDraft(); resolveDispatched('sent'); },\n"
        "  };\n"
        "  const submitCall = Promise.resolve(\n"
        "    composerChatService.submitChatMaybeAbortCurrent(agentId, text, submitOpts)\n"
        "  ).then(() => 'completed');\n"
        "  const timer = new Promise((r) => setTimeout(() => r('timer'), 500));\n"
        "  let raceWinner;\n"
        "  try {\n"
        "    raceWinner = await Promise.race([submitCall, dispatchedPromise, timer]);\n"
        "  } finally {\n"
        "    clearDraft();\n"
        "  }\n"
        "  const delivered = raceWinner !== 'timer';\n"
        "  return withModelPick({ok: delivered, delivered, race_winner: raceWinner, agent_id: agentId,\n"
        "    editor_agent_id: agentId, transport: 'cdp_glass_services',\n"
        "    knob_warnings: hopKnobWarnings,\n"
        "    reason: delivered ? 'submitted' : 'delivery_unconfirmed'});\n"
        "  };\n"
        "  window.__ulgPendingLaunchPromise = task();\n"
        "  try {\n"
        "    return await window.__ulgPendingLaunchPromise;\n"
        "  } finally {\n"
        "    window.__ulgPendingLaunchPromise = null;\n"
        "  }\n"
        "})()"
    )


def probe_glass_composer_budget_js(transcript_id: str) -> str:
    """CDP expression: read live composer context budget fields for one tab."""
    tid = json.dumps(str(transcript_id or "").strip())
    return (
        "(async () => {\n"
        f"{GLASS_SERVICE_MAP_FN}\n"
        f"{RESOLVE_WORKSPACE_SERVICES_FN}\n"
        f"  const agentId = {tid};\n"
        "  const anchor = document.querySelector('[data-perf-id=\"glass-sidebar-agent-row\"]')"
        ' || document.querySelector(\'[aria-label="Prompt"][contenteditable="true"]\');\n'
        "  if (!anchor) return {ok: false, reason: 'no_anchor'};\n"
        "  const byId = glassServiceMap(anchor);\n"
        "  if (!byId) return {ok: false, reason: 'no_services'};\n"
        "  const { services } = resolveWorkspaceServices(byId, agentId);\n"
        "  const composerDataService = services.get('composerDataService');\n"
        "  if (!composerDataService) return {ok: false, reason: 'missing_services'};\n"
        "  const handle = await composerDataService.getComposerHandleById(agentId);\n"
        "  if (!handle) return {ok: false, reason: 'no_handle'};\n"
        "  const data = handle.data || {};\n"
        "  let summarized = 0;\n"
        "  const cats = (((data.promptTokenBreakdown || {}).categories) || []);\n"
        "  const prompt_breakdown = {};\n"
        "  for (const cat of cats) {\n"
        "    if (cat && cat.id) {\n"
        "      prompt_breakdown[cat.id] = Number(cat.estimatedTokens || 0) || 0;\n"
        "    }\n"
        "    if (cat && cat.id === 'summarized_conversation') {\n"
        "      summarized = Number(cat.estimatedTokens || 0) || 0;\n"
        "    }\n"
        "  }\n"
        "  const headers = data.fullConversationHeadersOnly || [];\n"
        "  return {\n"
        "    ok: true,\n"
        "    contextTokensUsed: Number(data.contextTokensUsed || 0) || 0,\n"
        "    contextTokenLimit: Number(data.contextTokenLimit || 0) || 0,\n"
        "    contextUsagePercent: Number(data.contextUsagePercent || 0) || 0,\n"
        "    status: String(data.status || ''),\n"
        "    model: String((data.modelConfig && data.modelConfig.modelName) || ''),\n"
        "    glass_summarized_tokens: summarized,\n"
        "    glass_headers_count: Array.isArray(headers) ? headers.length : 0,\n"
        "    prompt_breakdown,\n"
        "  };\n"
        "})()"
    )


def submit_wake_line_js(line: str, agent_id: str = "") -> str:
    """CDP expression: submit a wake line.

    Molten 3.32 has no ``workspace.instantiationService``. ``glassServiceMap``
    returns null, and the expression calls ``agents.sendMessage`` through the
    page's startup-shared module (``submitViaMountedComposerServiceMap``).

    DEPRECATED (Glass-era dead code, unreachable on Molten 3.32): the branch
    after that return still calls ``composerChatService.submitChatMaybeAbortCurrent``
    when ``instantiationService`` is present. This build does not have that
    service, so the branch never runs. The code is kept intact. Molten does
    not use it. The expression does not call pane onSubmit.
    """
    text = json.dumps(line)
    aid = json.dumps(str(agent_id or "").strip())
    return (
        "(async () => {\n"
        f"{GLASS_SERVICE_MAP_FN}\n"
        f"{GLASS_SIDEBAR_ROW_ID_FN}\n"
        f"{MOLTEN_COMPOSER_SERVICE_MAP_FN}\n"
        f"{RESOLVE_WORKSPACE_SERVICES_FN}\n"
        f"{RESOLVE_COMPOSER_FOR_AGENT_FN}\n"
        f"{AGENT_RUN_STATE_FN}\n"
        f"  const text = {text};\n"
        f"  const scopedId = {aid};\n"
        "  let agentId = scopedId;\n"
        "  if (!agentId) {\n"
        '    const activeRow = document.querySelector(\'[data-perf-id="glass-sidebar-agent-row"][data-active="true"]\')\n'
        "      || document.querySelector('.ui-sidebar-menu-button-trigger[aria-current=\"page\"]')\n"
        "        ?.closest('[data-perf-id=\"glass-sidebar-agent-row\"]');\n"
        "    if (activeRow) {\n"
        "      agentId = (activeRow.getAttribute('data-sidebar-file-drop-agent-id')\n"
        "        || activeRow.getAttribute('data-agent-id') || '').trim();\n"
        "    }\n"
        "  }\n"
        "  const promptSel = agentId\n"
        '    ? \'[aria-label="Prompt"][contenteditable="true"][data-sidebar-file-drop-editor-agent-id="\' + agentId + \'"]\'\n'
        '    : \'[aria-label="Prompt"][contenteditable="true"]\';\n'
        "  const prompt = document.querySelector(promptSel);\n"
        "  const anchor = document.querySelector('[data-perf-id=\"glass-sidebar-agent-row\"]') || prompt;\n"
        "  if (!anchor) return {ok: false, reason: 'no_anchor'};\n"
        "  let byId = glassServiceMap(anchor);\n"
        "  if (!byId) return await submitViaMountedComposerServiceMap(text, agentId);\n"
        "  // DEPRECATED: Glass-era composerChatService.submitChatMaybeAbortCurrent.\n"
        "  // Unreachable on Molten 3.32: instantiationService is absent, so\n"
        "  // glassServiceMap is null and the return above already took\n"
        "  // agents.sendMessage through the startup-shared module.\n"
        "  if (!agentId && prompt) {\n"
        "    agentId = (prompt.getAttribute('data-sidebar-file-drop-editor-agent-id') || '').trim();\n"
        "  }\n"
        "  if (!agentId) return {ok: false, reason: 'no_agent_id'};\n"
        "  const run = await agentRunState(byId, agentId);\n"
        "  if (!run.ok && run.reason === 'workspace_unresolved') {\n"
        "    return {ok: false, reason: run.reason, agent_id: agentId};\n"
        "  }\n"
        "  if (run.running) {\n"
        "    return {ok: false, reason: 'agent_running', agent_id: agentId, status: run.status};\n"
        "  }\n"
        "  const resolved = await resolveComposerForAgent(byId, agentId);\n"
        "  if (!resolved.ok) return resolved;\n"
        "  agentId = resolved.agent_id;\n"
        "  const handle = resolved.handle;\n"
        "  const composerChatService = resolved.composerChatService;\n"
        "  const composerUtilsService = resolved.composerUtilsService;\n"
        "  const clearDraft = () => {\n"
        "    try {\n"
        "      if (composerUtilsService && handle) composerUtilsService.clearText(handle);\n"
        "    } catch (_) {}\n"
        "    try {\n"
        "      if (prompt?.editor?.commands?.clearContent) prompt.editor.commands.clearContent();\n"
        "    } catch (_) {}\n"
        "  };\n"
        "  let resolveDispatched;\n"
        "  const dispatchedPromise = new Promise((r) => { resolveDispatched = r; });\n"
        "  const submitOpts = {\n"
        "    richText: text,\n"
        "    skipFocusAfterSubmission: true,\n"
        "    steerIntent: true,\n"
        "    ignoreQueuing: true,\n"
        "    _internalOnMessageRendered: () => { clearDraft(); resolveDispatched('rendered'); },\n"
        "    onDidSendRequest: () => { clearDraft(); resolveDispatched('sent'); },\n"
        "  };\n"
        "  const submitCall = Promise.resolve(\n"
        "    composerChatService.submitChatMaybeAbortCurrent(agentId, text, submitOpts)\n"
        "  ).then(() => 'completed');\n"
        "  const timer = new Promise((r) => setTimeout(() => r('timer'), 500));\n"
        "  let raceWinner;\n"
        "  try {\n"
        "    raceWinner = await Promise.race([submitCall, dispatchedPromise, timer]);\n"
        "    const delivered = raceWinner !== 'timer';\n"
        "    return {ok: delivered, delivered, race_winner: raceWinner, agent_id: agentId,\n"
        "      reason: delivered ? 'submitted' : 'delivery_unconfirmed'};\n"
        "  } finally {\n"
        "    clearDraft();\n"
        "    try {\n"
        "      if (composerUtilsService && handle) composerUtilsService.clearText(handle);\n"
        "    } catch (_) {}\n"
        "    try {\n"
        "      if (prompt?.editor?.commands?.clearContent) prompt.editor.commands.clearContent();\n"
        "    } catch (_) {}\n"
        "  }\n"
        "})()"
    )


def rename_composer_title_js(agent_id: str, title: str) -> str:
    """Persist sidebar title via Molten onCommitRename (3.32+) or Glass services."""
    aid = json.dumps(agent_id.strip())
    new_title = json.dumps(title.strip())
    return (
        "(async () => {\n"
        f"{GLASS_SIDEBAR_ROW_ID_FN}\n"
        f"{GLASS_SERVICE_MAP_FN}\n"
        f"{RESOLVE_WORKSPACE_SERVICES_FN}\n"
        f"{RESOLVE_COMPOSER_FOR_AGENT_FN}\n"
        f"  const target = {aid};\n"
        f"  const newTitle = {new_title};\n"
        "  const row = findGlassSidebarRowByAgentId(target);\n"
        "  if (!row) return {ok: false, reason: 'row_not_found'};\n"
        "  const labelEl = row.querySelector('[class*=\"agent-item__title\"]')\n"
        "    || row.querySelector('.ui-sidebar-menu-button-trigger[role=\"button\"]');\n"
        "  const prevTitle = labelEl\n"
        "    ? (labelEl.textContent || '').replace(/\\s+/g, ' ').trim()\n"
        "    : ((row.getAttribute('aria-label') || '').split(',')[0].trim());\n"
        "  const molten = findMoltenCommitRename(row);\n"
        "  if (molten) {\n"
        "    molten.onCommitRename(molten.agent, newTitle);\n"
        "    return {ok: true, id: target, editor_agent_id: target,\n"
        "      previous_title: prevTitle, new_title: newTitle,\n"
        "      persist_path: 'onCommitRename', tab_ready_rehandshake: true};\n"
        "  }\n"
        "  const byId = glassServiceMap(row);\n"
        "  if (!byId) return {ok: false, reason: 'no_onCommitRename'};\n"
        "  const resolved = await resolveComposerForAgent(byId, target);\n"
        "  if (!resolved.ok) return resolved;\n"
        "  const composerId = resolved.agent_id;\n"
        "  const handle = resolved.handle;\n"
        "  const services = resolved.services;\n"
        "  const composerService = services.get('composerService');\n"
        "  const composerDataService = resolved.composerDataService;\n"
        "  if (!composerService || !composerDataService) {\n"
        "    return {ok: false, reason: 'missing_services'};\n"
        "  }\n"
        "  handle.setData('name', newTitle);\n"
        "  composerDataService.setAllComposersData(\n"
        "    'allComposers',\n"
        "    (rowData) => rowData.composerId === composerId,\n"
        "    { name: newTitle },\n"
        "  );\n"
        "  await composerService.renameComposer(composerId, newTitle, { throwOnFailure: true });\n"
        "  await composerDataService.manuallyPersistComposerOrThrow(composerId);\n"
        "  await composerDataService.saveComposers();\n"
        "  return {ok: true, id: composerId, editor_agent_id: target, previous_title: prevTitle,\n"
        "    new_title: newTitle, persist_path: 'glass_services', tab_ready_rehandshake: true};\n"
        "})()"
    )
