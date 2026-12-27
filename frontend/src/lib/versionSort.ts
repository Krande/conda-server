import type { PackageVersion } from "@/lib/types";

export type SortKey = "version" | "build" | "subdir" | "size" | "added";
export type SortDir = "asc" | "desc";
export interface SortState {
  key: SortKey;
  dir: SortDir;
}

/** Direction a column starts in when you first click it.
 *
 *  Newest-first for the two time-ish columns and biggest-first for size
 *  — the interesting end of each — but A→Z for the text columns, where
 *  ascending is what people expect.
 */
export const INITIAL_DIR: Record<SortKey, SortDir> = {
  version: "desc",
  build: "asc",
  subdir: "asc",
  size: "desc",
  added: "desc",
};

/** Compare two rows *ascending* by the given column.
 *
 *  Version ordering is not computed here: conda's rules (epochs,
 *  `.post` / `.dev`, `2.31` == `2.31.0`, segment-wise numeric compare)
 *  are subtle enough that reimplementing them in the browser would be a
 *  second thing to keep correct. The server ranks the versions with
 *  rattler and sends the rank as `version_order` (0 = newest), so this
 *  is a numeric compare — inverted, because ascending *version* means
 *  descending rank.
 *
 *  Missing values (no size, no date — both happen on mirror channels)
 *  sort last in whichever direction is active, so a column of blanks
 *  never pushes real rows off the top.
 */
export function compareAsc(key: SortKey, a: PackageVersion, b: PackageVersion): number {
  switch (key) {
    case "version":
      return (b.version_order ?? 0) - (a.version_order ?? 0);
    case "build":
      return a.build.localeCompare(b.build);
    case "subdir":
      return a.subdir.localeCompare(b.subdir);
    case "size":
      return nullsLast(a.size, b.size);
    case "added":
      return nullsLast(dateValue(a.created_at), dateValue(b.created_at));
  }
}

function dateValue(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const t = new Date(iso).getTime();
  return Number.isNaN(t) ? null : t;
}

function nullsLast(a: number | null | undefined, b: number | null | undefined): number {
  if (a == null && b == null) return 0;
  if (a == null) return 1;
  if (b == null) return -1;
  return a - b;
}
