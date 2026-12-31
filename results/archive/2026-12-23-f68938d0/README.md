Archived 2026-12-23 run against apache/superset#46353 commit f68938d0.
Superseded by results/flag-demo-2026-12-30.txt and
results/step-breakdown-2026-12-30.txt (commit 6c70a4f1). Kept for comparison;
do not treat these numbers as current.

On this date the step breakdown and main table disagreed for Postgres at 1M
rows (11.97 s / 5.24 s vs 4.94 s / 1.92 s): chart `get_df` timing still
included `df.to_json`, and the two scripts were separate runs under different
load. The 2026-12-30 re-run times `get_df` without JSON and keeps both scripts
on one machine so the totals line up.
