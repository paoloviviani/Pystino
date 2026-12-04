import type { DiscoveredModel } from "./types";

/**
 * Words a search box matches on: lower-cased, split on whitespace. `/` and `-`
 * stay inside the words, so "openai/whisper" is one needle that must appear as
 * typed, while "openai whisper" is two that may sit anywhere in the row.
 */
export function searchWords(query: string): string[] {
  return query.toLowerCase().split(/\s+/).filter(Boolean);
}

/**
 * Every word must appear in the id the provider uses, the name we would give
 * the model, or either with separators folded away ("gpt 4o" finds
 * `gpt-4o`, "openai whisper" finds `openai/whisper-1`).
 */
export function matchesSearch(row: DiscoveredModel, words: string[]): boolean {
  if (words.length === 0) return true;
  const haystack = `${row.upstream_model} ${row.suggested_name}`.toLowerCase();
  const folded = haystack.replace(/[/\-_.:]+/g, " ");
  return words.every((word) => haystack.includes(word) || folded.includes(word));
}

/** The kinds present, in the order they first appear, with their row counts. */
export function kindCounts(rows: DiscoveredModel[]): [string, number][] {
  const counts = new Map<string, number>();
  for (const row of rows) counts.set(row.kind, (counts.get(row.kind) ?? 0) + 1);
  return [...counts.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
}
