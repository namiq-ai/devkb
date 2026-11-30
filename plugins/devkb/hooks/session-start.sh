#!/usr/bin/env bash
# devkb plugin, session start: make sure a graph of this repository exists and is current, without blocking the
# session. The build runs in the background; the MCP server answers "ask again in a minute" until it is done.
d="${CLAUDE_PROJECT_DIR:-$PWD}"
# git takes no command or nested bare repository from the repository it is reading
g() { git -c core.fsmonitor=false -c safe.bareRepository=explicit -C "$d" "$@"; }
g rev-parse --git-dir >/dev/null 2>&1 || exit 0                    # not a git repository: nothing to do
# A repository that ships a symbolic link or a submodule at or under .devkb/ would redirect what is written here, or
# could bring a link that does: write nothing. Nor when git cannot say.
tracked="$(g ls-files -s -- ':(icase).devkb')" || exit 0
if printf '%s\n' "$tracked" | grep -qE '^(120000|160000) '; then exit 0; fi
# git folds only ASCII case, a filesystem may fold more: ask it whether anything written here is a link.
for f in .devkb .devkb/build.log .devkb/.building; do [ -L "$d/$f" ] && exit 0; done
# Keep .devkb/ out of `git status` without touching any tracked file: git's local exclude list.
ex="$(g rev-parse --git-path info/exclude)"; case "$ex" in /*) ;; *) ex="$d/$ex" ;; esac
# A last line without its newline is ended first, so `*.log` does not become `*.log.devkb/` (#74).
mkdir -p "$(dirname "$ex")" && { grep -qx '.devkb/' "$ex" 2>/dev/null || {
  [ -s "$ex" ] && [ -n "$(tail -c 1 "$ex")" ] && echo >> "$ex"; echo '.devkb/' >> "$ex"; }; }
head="$(g rev-parse HEAD 2>/dev/null)"
built="$(sed -n 's/.*"git_head": *"\([0-9a-f]*\)".*/\1/p' "$d/.devkb/manifest.json" 2>/dev/null)"
if [ ! -f "$d/.devkb/nodes.jsonl" ] || [ -n "$head" -a "$head" != "$built" ]; then
  mkdir -p "$d/.devkb"
  lock="$d/.devkb/.building"
  if [ ! -e "$lock" ] || [ -n "$(find "$lock" -mmin +30 2>/dev/null)" ]; then
    touch "$lock"
    # The paths are positional arguments, never pasted into the script: a quote in them neither breaks nor runs (#72).
    (nohup sh -c 'uvx --from "devkb[mcp]>=0.2.16" devkb build --project "$1" >"$1/.devkb/build.log" 2>&1; rm -f "$2"' \
      sh "$d" "$lock" >/dev/null 2>&1 &)
  fi
fi
exit 0
