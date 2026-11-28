-- One request_metrics row per process and minute, so two processes (replicas, or the old and new
-- pod during a rolling update) that flush the same minute never collide on the primary key.
-- The dashboard and scripts/monitoring_report.sql already sum rows per minute and route.
ALTER TABLE request_metrics
  ADD COLUMN instance VARCHAR(64) NOT NULL DEFAULT '',
  DROP PRIMARY KEY,
  ADD PRIMARY KEY (minute, route, instance);
