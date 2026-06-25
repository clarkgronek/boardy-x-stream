#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DOCS="$ROOT/docs"
BASE="https://docs.x.com"

mkdir -p "$DOCS/indexes" "$DOCS/pages/enterprise-api" "$DOCS/pages/enterprise-gnip-2.0" "$DOCS/full-bundle"

echo "==> Downloading documentation indexes..."
curl -fsSL "$BASE/llms.txt" -o "$DOCS/indexes/llms.txt"
curl -fsSL "$BASE/enterprise-api/llms.txt" -o "$DOCS/indexes/enterprise-api-llms.txt"
curl -fsSL "$BASE/x-api/llms.txt" -o "$DOCS/indexes/x-api-llms.txt"
curl -fsSL "$BASE/tools/ai.md" -o "$DOCS/indexes/ai-agent-resources.md"
curl -fsSL "$BASE/AGENTS.md" -o "$DOCS/indexes/AGENTS.md"
curl -fsSL "$BASE/skill.md" -o "$DOCS/indexes/skill.md"

echo "==> Downloading full documentation bundle (~7.7 MB)..."
curl -fsSL "$BASE/llms-full.txt" -o "$DOCS/full-bundle/llms-full.txt"

extract_urls() {
  local index_file="$1"
  grep -oE 'https://docs\.x\.com[^)]+\.md' "$index_file" | sort -u
}

download_pages() {
  local index_file="$1"
  local out_dir="$2"
  local urls_file
  urls_file="$(mktemp)"
  extract_urls "$index_file" > "$urls_file"
  local total
  total="$(wc -l < "$urls_file" | tr -d ' ')"

  echo "==> Downloading $total pages into $(basename "$out_dir")..."
  local i=0
  while IFS= read -r url; do
    [[ -z "$url" ]] && continue
    i=$((i + 1))
    rel="${url#https://docs.x.com/}"
    dest="$out_dir/$rel"
    mkdir -p "$(dirname "$dest")"
    if [[ -f "$dest" ]]; then
      continue
    fi
    if curl -fsSL "$url" -o "$dest" 2>/dev/null; then
      printf '\r  [%d/%s] %s' "$i" "$total" "$rel"
    else
      echo
      echo "  warning: failed $url" >&2
    fi
    sleep 0.05
  done < "$urls_file"
  rm -f "$urls_file"
  echo
}

download_pages "$DOCS/indexes/enterprise-api-llms.txt" "$DOCS/pages/enterprise-api"

# Legacy GNIP / PowerTrack enterprise docs live under x-api index.
grep -oE 'https://docs\.x\.com/x-api/enterprise-gnip-2\.0[^)]+\.md' "$DOCS/indexes/x-api-llms.txt" | sort -u > "$DOCS/indexes/enterprise-gnip-urls.txt"
download_pages "$DOCS/indexes/enterprise-gnip-urls.txt" "$DOCS/pages/enterprise-gnip-2.0"

echo "==> Done."
echo "Enterprise API pages: $(find "$DOCS/pages/enterprise-api" -name '*.md' | wc -l | tr -d ' ')"
echo "GNIP 2.0 pages:       $(find "$DOCS/pages/enterprise-gnip-2.0" -name '*.md' | wc -l | tr -d ' ')"
echo "Full bundle size:     $(du -h "$DOCS/full-bundle/llms-full.txt" | awk '{print $1}')"
