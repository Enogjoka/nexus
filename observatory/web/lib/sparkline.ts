// A 24-hour activity sparkline: hourly buckets of log rows, oldest first.

export interface SparkBucket {
  count: number;
  errors: number;
}

/**
 * Bucket rows into `hours` hourly buckets ending at `endMs` (exclusive of
 * anything later, inclusive of the start). Index 0 is the oldest hour.
 */
export function bucketHourly(
  rows: { ts: string; level?: string | null }[],
  endMs: number,
  hours = 24,
): SparkBucket[] {
  const buckets: SparkBucket[] = Array.from({ length: hours }, () => ({ count: 0, errors: 0 }));
  const startMs = endMs - hours * 3600_000;
  for (const row of rows) {
    const ms = Date.parse(row.ts);
    if (!Number.isFinite(ms) || ms < startMs || ms >= endMs) continue;
    const index = Math.min(hours - 1, Math.floor((ms - startMs) / 3600_000));
    buckets[index].count += 1;
    if (row.level === "ERROR" || row.level === "CRITICAL") buckets[index].errors += 1;
  }
  return buckets;
}

export function sparkTotal(buckets: SparkBucket[]): number {
  return buckets.reduce((sum, b) => sum + b.count, 0);
}
