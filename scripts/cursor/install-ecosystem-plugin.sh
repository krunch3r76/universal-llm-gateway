#!/usr/bin/env bash
# Assemble ulg-ecosystem plugin from repo SoT and install to
# ~/.cursor/plugins/local/ulg-ecosystem/ (Cursor local-plugin path).
#
# Usage:
#   ./scripts/cursor/install-ecosystem-plugin.sh
#   ./scripts/cursor/install-ecosystem-plugin.sh --dry-run
#
# Roster dests in PLUGIN_INSTALL_DESTS.txt are always synced. An unreachable
# host warns and the local install still succeeds. There is no dest-skip flag.
#
# After install: Developer → Reload Window (or restart Cursor).

set -euo pipefail

DRY_RUN=0
for _arg in "$@"; do
  case "$_arg" in
    --dry-run) DRY_RUN=1 ;;
    --local-only)
      echo "ERROR: --local-only was removed. This script always syncs PLUGIN_INSTALL_DESTS and warns if a host is unreachable." >&2
      exit 1
      ;;
    *) echo "ERROR: unknown arg: $_arg" >&2; exit 1 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ULG_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

# Fail closed when HOME is a cursor-sdk dispatch overlay (option b — arc 6655).
# Guard uses passwd-home python so a contaminated HOME cannot disable detection.
_passwd_home="$(getent passwd "${USER:-$(id -un)}" | cut -d: -f6)"
_guard_py="${_passwd_home}/.venvs/universal/bin/python3"
if [[ ! -x "${_guard_py}" ]]; then
  _guard_py="python3"
fi
if ! "${_guard_py}" -m services.git_integration_worker.dispatch_home_host_guard \
    "bash ${SCRIPT_DIR}/install-ecosystem-plugin.sh"; then
  exit 1
fi

PLUGIN_SRC="${ULG_ROOT}/cursor-plugins/ulg-ecosystem"
CENSUS="${PLUGIN_SRC}/SKILLS_CENSUS.txt"
RULES_CENSUS="${PLUGIN_SRC}/RULES_ULG_CENSUS.txt"
# Shared commands + _ulg rules + census skills: plugin tree is sole Cursor SoT.
COMMANDS_SOT="${PLUGIN_SRC}/commands"
RULES_SOT="${PLUGIN_SRC}/rules"
INSTALL_DIR="${HOME}/.cursor/plugins/local/ulg-ecosystem"
STAGING="${TMPDIR:-/tmp}/ulg-ecosystem-plugin-staging-$$"

cleanup() {
  rm -rf "$STAGING"
}
trap cleanup EXIT

die() { echo "ERROR: $*" >&2; exit 1; }

# NFS SoT → local ext4: GNU cp -a / --preserve=mode dies ("Operation not
# supported"). Same class as fix-jupiter-resume-fence-hook (cp -f).
copy_portable() {
  cp -dR --preserve=timestamps "$@"
}

[[ -d "$PLUGIN_SRC" ]] || die "plugin SoT missing: $PLUGIN_SRC"
[[ -f "$CENSUS" ]] || die "census missing: $CENSUS"
[[ -d "$COMMANDS_SOT" ]] || die "commands SoT missing: $COMMANDS_SOT"

# Block install if shared material was re-added onto inherit/hub discovery paths.
VERIFY_DUPLEX="${SCRIPT_DIR}/verify-ecosystem-no-duplex.sh"
[[ -x "$VERIFY_DUPLEX" ]] || chmod +x "$VERIFY_DUPLEX"
"$VERIFY_DUPLEX" "$ULG_ROOT"

PYTHON="${HOME}/.venvs/universal/bin/python3"
if [[ ! -x "$PYTHON" ]]; then
  PYTHON="python3"
fi
SOURCE_REPO="${GIT_INTEGRATION_SOURCE_REPO:-/mnt/torus/projects/universal-llm-gateway}"
SOURCE_REPO="$(cd "$SOURCE_REPO" 2>/dev/null && pwd || echo "$SOURCE_REPO")"
PATCH_BLOCKS="$SOURCE_REPO/scripts/cursor/patch_ecosystem_policy_blocks.py"
[[ -f "$PATCH_BLOCKS" ]] || PATCH_BLOCKS="$ULG_ROOT/scripts/cursor/patch_ecosystem_policy_blocks.py"
[[ -f "$PATCH_BLOCKS" ]] || die "patch_ecosystem_policy_blocks.py missing"
CONSULT_ROUTING_SOT="$PLUGIN_SRC/skills/consult-routing/SKILL.md"
if [[ -f "$CONSULT_ROUTING_SOT" ]]; then
  echo "==> Checking workflow-registry block in repo consult-routing SoT"
  if ! "$PYTHON" "$PATCH_BLOCKS" --check --skill "$CONSULT_ROUTING_SOT"; then
    die "consult-routing/SKILL.md workflow-registry block drift-stale — run: $PYTHON $PATCH_BLOCKS --skill $CONSULT_ROUTING_SOT"
  fi
fi
# SOT parity must run against the live source checkout: gitignored life_local and
# .cursor/skills bodies exist on that disk, and validate_skill_catalog must load
# catalog.py from the same tree (worktree libs pin _REPO_ROOT to the arc checkout).
VALIDATE_SCRIPT="$SOURCE_REPO/scripts/cortex/validate_skill_catalog.py"
[[ -f "$VALIDATE_SCRIPT" ]] || VALIDATE_SCRIPT="$ULG_ROOT/scripts/cortex/validate_skill_catalog.py"
if ! "$PYTHON" "$VALIDATE_SCRIPT" --root "$SOURCE_REPO"; then
  die "census↔catalog parity failed — add matching config/skills.yaml row before install"
fi
# alwaysApply admission must run against the live source checkout: the census
# derives plugin/hub/parent/seats trees from Path(__file__).parents[2], so a
# worktree copy would miss the live parent pack and the seats overlay. Two
# planes (resident 8K/10K, seats 3K/4K) plus per-file 1100 with exemption
# table. Warn is non-fatal; hard-fail is fatal. --quiet must not hide WARN.
CENSUS_SCRIPT="$SOURCE_REPO/scripts/cursor/alwaysapply_rules_census.py"
[[ -f "$CENSUS_SCRIPT" ]] || CENSUS_SCRIPT="$ULG_ROOT/scripts/cursor/alwaysapply_rules_census.py"
if ! "$PYTHON" "$CENSUS_SCRIPT" --quiet --check 10000; then
  die "alwaysApply token budget exceeded — thin kernels before install (resident/seats/per-file)"
fi

resolve_plugin_asset() {
  local rel="$1"
  if [[ -e "$PLUGIN_SRC/$rel" ]]; then
    printf '%s\n' "$PLUGIN_SRC/$rel"
  elif [[ -e "$SOURCE_REPO/cursor-plugins/ulg-ecosystem/$rel" ]]; then
    printf '%s\n' "$SOURCE_REPO/cursor-plugins/ulg-ecosystem/$rel"
  else
    return 1
  fi
}

echo "==> Assembling ulg-ecosystem from $PLUGIN_SRC"
rm -rf "$STAGING"
mkdir -p "$STAGING"/{.cursor-plugin,skills,commands,rules,hooks,scripts}

# Static assets (plugin.json is gitignored — arc worktrees fall back to source repo)
PLUGIN_JSON="$(resolve_plugin_asset ".cursor-plugin/plugin.json")" \
  || die "plugin manifest missing in worktree and source repo"
copy_portable "$PLUGIN_JSON" "$STAGING/.cursor-plugin/"
HOOKS_JSON="$(resolve_plugin_asset "hooks/hooks.json")" \
  || die "hooks.json missing in worktree and source repo"
copy_portable "$HOOKS_JSON" "$STAGING/hooks/"
VERIFY_LIBS="$(resolve_plugin_asset "scripts/verify-ulg-libs.sh")" \
  || die "verify-ulg-libs.sh missing in worktree and source repo"
copy_portable "$VERIFY_LIBS" "$STAGING/scripts/"
chmod +x "$STAGING/scripts/verify-ulg-libs.sh"
RESUME_HOOK="$ULG_ROOT/scripts/cursor/resume_fence_hook.py"
[[ -f "$RESUME_HOOK" ]] || RESUME_HOOK="$SOURCE_REPO/scripts/cursor/resume_fence_hook.py"
[[ -f "$RESUME_HOOK" ]] || die "resume_fence_hook.py missing in worktree and source repo"
mkdir -p "$STAGING/scripts/cursor"
cp -f "$RESUME_HOOK" "$STAGING/scripts/cursor/resume_fence_hook.py"
chmod 755 "$STAGING/scripts/cursor/resume_fence_hook.py"
copy_portable "$PLUGIN_SRC/README.md" "$STAGING/"
copy_portable "$CENSUS" "$STAGING/SKILLS_CENSUS.txt"
[[ -f "$RULES_CENSUS" ]] && copy_portable "$RULES_CENSUS" "$STAGING/RULES_ULG_CENSUS.txt"
[[ -f "$PLUGIN_SRC/RULES_ULG_CENSUS.md" ]] && copy_portable "$PLUGIN_SRC/RULES_ULG_CENSUS.md" "$STAGING/"
[[ -f "$PLUGIN_SRC/SATELLITES.txt" ]] && copy_portable "$PLUGIN_SRC/SATELLITES.txt" "$STAGING/"
if [[ -d "$PLUGIN_SRC/templates" ]]; then
  mkdir -p "$STAGING/templates"
  copy_portable "$PLUGIN_SRC/templates/." "$STAGING/templates/"
fi

# Skills from census
MISSING=0
while IFS= read -r line || [[ -n "$line" ]]; do
  # trim
  slug="${line%%#*}"
  slug="$(echo "$slug" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
  [[ -z "$slug" ]] && continue

  dest="$STAGING/skills/$slug"
  mkdir -p "$dest"

  # SoT = plugin tree (sole Cursor discovery). Fallback: hub .cursor only.
  # ¬ .claude/skills — shared_sync staging is out-of-tree; census there is duplex.
  src=""
  if [[ -f "$PLUGIN_SRC/skills/$slug/SKILL.md" ]]; then
    src="$PLUGIN_SRC/skills/$slug/SKILL.md"
  elif [[ -f "$ULG_ROOT/.cursor/skills/$slug/SKILL.md" ]]; then
    src="$ULG_ROOT/.cursor/skills/$slug/SKILL.md"
  else
    echo "  MISSING skill body: $slug" >&2
    MISSING=$((MISSING + 1))
    continue
  fi

  copy_portable "$src" "$dest/SKILL.md"
  # Copy companion files if present next to SoT
  src_dir="$(dirname "$src")"
  shopt -s nullglob
  for extra in "$src_dir"/*; do
    base="$(basename "$extra")"
    [[ "$base" == "SKILL.md" ]] && continue
    [[ -f "$extra" ]] && copy_portable "$extra" "$dest/"
  done
  shopt -u nullglob
  echo "  skill: $slug ← $src"
done < "$CENSUS"

[[ "$MISSING" -eq 0 ]] || die "$MISSING skill(s) missing from census"

CONSULT_ROUTING_SKILL="$STAGING/skills/consult-routing/SKILL.md"
if [[ -f "$CONSULT_ROUTING_SKILL" ]]; then
  echo "==> Patching workflow-registry block in consult-routing"
  if ! "$PYTHON" "$PATCH_BLOCKS" --skill "$CONSULT_ROUTING_SKILL"; then
    die "workflow-registry skill patch failed"
  fi
fi

# Commands from plugin SoT (sole Cursor discovery for shared commands)
cmd_count=0
shopt -s nullglob
for cmd in "$COMMANDS_SOT"/*.md; do
  copy_portable "$cmd" "$STAGING/commands/"
  cmd_count=$((cmd_count + 1))
done
shopt -u nullglob
[[ "$cmd_count" -gt 0 ]] || die "no commands found in $COMMANDS_SOT"
echo "  commands: $cmd_count from $COMMANDS_SOT"

# Rules from _ulg census (SoT: cursor-plugins/ulg-ecosystem/rules/)
rule_count=0
rule_missing=0
if [[ -f "$RULES_CENSUS" ]]; then
  [[ -d "$RULES_SOT" ]] || die "rules SoT missing: $RULES_SOT"
  while IFS= read -r line || [[ -n "$line" ]]; do
    name="${line%%#*}"
    name="$(echo "$name" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
    [[ -z "$name" ]] && continue
    src="$RULES_SOT/${name}.mdc"
    if [[ ! -f "$src" ]]; then
      echo "  MISSING rule: $src" >&2
      rule_missing=$((rule_missing + 1))
      continue
    fi
    copy_portable "$src" "$STAGING/rules/"
    rule_count=$((rule_count + 1))
    echo "  rule: ${name}.mdc ← $src"
  done < "$RULES_CENSUS"
  [[ "$rule_missing" -eq 0 ]] || die "$rule_missing _ulg rule(s) missing"
  echo "  rules: $rule_count from $RULES_SOT"
else
  echo "  rules: SKIP (no RULES_ULG_CENSUS.txt)"
fi

# Also refresh assembled skills/commands/rules into plugin SoT tree (repo checkout).
# NEVER delete PLUGIN_SRC root — only replace leaf content under known subdirs.
if [[ "$DRY_RUN" -eq 0 ]]; then
  echo "==> Refreshing plugin SoT skills/ + commands/ + rules/ under $PLUGIN_SRC"
  mkdir -p "$PLUGIN_SRC/skills/satellite-workspace" "$PLUGIN_SRC/commands" "$PLUGIN_SRC/rules"

  # Replace skill dirs except keep satellite-workspace SoT if staging lacks updates from .claude
  for d in "$STAGING/skills"/*; do
    [[ -d "$d" ]] || continue
    slug="$(basename "$d")"
    rm -rf "$PLUGIN_SRC/skills/$slug"
    copy_portable "$d" "$PLUGIN_SRC/skills/$slug"
  done

  # Commands: replace contents
  find "$PLUGIN_SRC/commands" -mindepth 1 -maxdepth 1 -exec rm -rf {} +
  copy_portable "$STAGING/commands/." "$PLUGIN_SRC/commands/"

  # Rules: replace contents
  find "$PLUGIN_SRC/rules" -mindepth 1 -maxdepth 1 -exec rm -rf {} +
  if [[ "$rule_count" -gt 0 ]]; then
    copy_portable "$STAGING/rules/." "$PLUGIN_SRC/rules/"
  fi
fi

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "==> DRY RUN — staging at $STAGING (not installing)"
  echo "    skills: $(find "$STAGING/skills" -name SKILL.md | wc -l)"
  echo "    commands: $(ls "$STAGING/commands" | wc -l)"
  echo "    rules: $(ls "$STAGING/rules" 2>/dev/null | wc -l)"
  exit 0
fi

echo "==> Installing to $INSTALL_DIR"
mkdir -p "$(dirname "$INSTALL_DIR")"
# Replace install dir atomically via temp rename
INSTALL_TMP="${INSTALL_DIR}.new-$$"
rm -rf "$INSTALL_TMP"
mkdir -p "$INSTALL_TMP"
copy_portable "$STAGING"/. "$INSTALL_TMP/"
rm -rf "$INSTALL_DIR"
mv "$INSTALL_TMP" "$INSTALL_DIR"

# Sync universal-venv pin into every listed satellite (continual drift correction).
# SoT: templates/satellite-vscode-settings.json + templates/satellite.envrc
# Roster: SATELLITES.txt — add/remove names there; re-run this script.
sync_satellite_pins() {
  local roster="$PLUGIN_SRC/SATELLITES.txt"
  local tpl_vscode="$PLUGIN_SRC/templates/satellite-vscode-settings.json"
  local tpl_envrc="$PLUGIN_SRC/templates/satellite.envrc"
  local projects_root
  projects_root="$(cd "$ULG_ROOT/.." && pwd)"
  [[ -f "$roster" ]] || { echo "  pins: SKIP (no SATELLITES.txt)"; return 0; }
  [[ -f "$tpl_vscode" && -f "$tpl_envrc" ]] || die "pin templates missing under $PLUGIN_SRC/templates/"

  local pinned=0 skipped=0
  while IFS= read -r line || [[ -n "$line" ]]; do
    name="${line%%#*}"
    name="$(echo "$name" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
    [[ -z "$name" ]] && continue
    [[ "$name" == "universal-llm-gateway" ]] && continue
    sat="$projects_root/$name"
    if [[ ! -d "$sat" ]]; then
      echo "  pin SKIP (missing dir): $name"
      skipped=$((skipped + 1))
      continue
    fi
    if [[ -f "$sat/.cursor/mcp.json" ]]; then
      die "satellite $name has .cursor/mcp.json — shadows user-global vortex-code/life; delete it"
    fi
    mkdir -p "$sat/.vscode"
    copy_portable "$tpl_vscode" "$sat/.vscode/settings.json"
    copy_portable "$tpl_envrc" "$sat/.envrc"
    echo "  pin: $name → universal venv"
    pinned=$((pinned + 1))
  done < "$roster"
  echo "  pins: $pinned synced, $skipped skipped"
}

echo "==> Syncing satellite universal-venv pins from SATELLITES.txt"
sync_satellite_pins

# Glass/IDE homes are per-host local disks. NFS shares SoT only. Roster
# dests get the assembled tree from this run (skip this INSTALL_DIR).
propagate_plugin_copies() {
  local roster="$PLUGIN_SRC/PLUGIN_INSTALL_DESTS.txt"
  [[ -f "$roster" ]] || { echo "  copies: SKIP (no PLUGIN_INSTALL_DESTS.txt)"; return 0; }
  local this_host
  this_host="$(hostname -s 2>/dev/null || hostname)"
  local copied=0 skipped=0 failed=0
  local -a lines=()
  # Load roster first — rsync/ssh must not consume the dest list on stdin.
  mapfile -t lines < "$roster"
  local line dest host path
  for line in "${lines[@]}"; do
    dest="${line%%#*}"
    dest="$(echo "$dest" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
    [[ -z "$dest" ]] && continue
    [[ "$dest" == *:* ]] || die "PLUGIN_INSTALL_DESTS: want host:/abs/path, got: $dest"
    host="${dest%%:*}"
    path="${dest#*:}"
    [[ "$path" == /* ]] || die "PLUGIN_INSTALL_DESTS path must be absolute: $dest"
    if [[ "$host" == "$this_host" && "$path" == "$INSTALL_DIR" ]]; then
      echo "  copy SKIP (this home): $dest"
      skipped=$((skipped + 1))
      continue
    fi
    if ! ssh -n -o BatchMode=yes -o ConnectTimeout=8 "$host" \
      "mkdir -p $(printf '%q' "$(dirname "$path")")"; then
      echo "  WARN: copy SKIP (host unreachable): $dest" >&2
      failed=$((failed + 1))
      continue
    fi
    if ! rsync -a --delete --no-acls --no-xattrs --no-perms \
      -e 'ssh -o BatchMode=yes -o ConnectTimeout=8' \
      "$INSTALL_DIR/" "$host:$path/"; then
      echo "  WARN: copy FAILED (rsync): $dest" >&2
      failed=$((failed + 1))
      continue
    fi
    echo "  copy: $dest"
    copied=$((copied + 1))
  done
  echo "  copies: $copied synced, $skipped skipped, $failed failed"
  if [[ "$failed" -gt 0 ]]; then
    echo "WARN: $failed PLUGIN_INSTALL_DESTS host(s) did not sync (e.g. orion-node offline)." >&2
    echo "      Local install at $INSTALL_DIR succeeded — re-run this script when hosts are reachable." >&2
  fi
}

echo "==> Copying assembled plugin to PLUGIN_INSTALL_DESTS.txt"
propagate_plugin_copies

echo
echo "Installed ulg-ecosystem → $INSTALL_DIR"
echo "  skills:   $(find "$INSTALL_DIR/skills" -name SKILL.md | wc -l)"
echo "  commands: $(ls "$INSTALL_DIR/commands" | wc -l)"
echo "  rules:    $(ls "$INSTALL_DIR/rules" 2>/dev/null | wc -l)"
echo "  manifest: $INSTALL_DIR/.cursor-plugin/plugin.json"
echo
echo "DONE: plugin install is cursor-seat duty (¬ ask operator to sync/install)."
echo "NOTE: Developer → Reload Window only if IDE skill/rule picker still stale after install."
echo "THEN: Settings → Plugins → confirm 'ulg-ecosystem' is Installed"
echo "Venv: all satellites in SATELLITES.txt pinned to \$HOME/.venvs/universal (re-run install to correct drift)"
