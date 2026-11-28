-- Raw-data companion for the ARTI409 write-up, plain MySQL (run with the mysql client).
-- This is NOT the protocol tool. Accuracy needs the official fuel values, which live only in the
-- vehicles CSV, and drift needs the training shares, which live only in the model card. The
-- dashboard (/internal/dashboard) is where those comparisons happen; use this file for the raw
-- numbers and as a backup.
-- Change the window by editing @days (30 for the monthly protocol).
SET @days = 30;
SET @since = UTC_TIMESTAMP() - INTERVAL @days DAY;

-- ---------------------------------------------------------------------------
-- Check 1: accuracy.
-- Official fuel values live only in the vehicles CSV, not in MySQL, so MAE cannot be computed
-- here. This lists the predicted rows that matched a CSV row (vehicle_id set). Join them to the
-- CSV offline on vehicle_id, then compare MAE with 0.617 (time-check MAE) and RMSE with 0.888.
-- ---------------------------------------------------------------------------
SELECT vehicle_id, fuel_pred, created_at, model_version
FROM prediction_log
WHERE created_at >= @since AND vehicle_id IS NOT NULL
ORDER BY vehicle_id, created_at;

-- ---------------------------------------------------------------------------
-- Check 2: drift. Logged share of each field; compare with category_counts in model-card.json
-- (training share) and flag differences over 10 points. Also watch year-out-of-range rejections
-- in the errors summary below.
-- ---------------------------------------------------------------------------
SELECT 'fuel_type' AS field, fuel_type AS value, COUNT(*) AS n,
       COUNT(*) / (SELECT COUNT(*) FROM prediction_log WHERE created_at >= @since) AS logged_share
FROM prediction_log WHERE created_at >= @since GROUP BY fuel_type
UNION ALL
SELECT 'vehicle_class', vehicle_class, COUNT(*),
       COUNT(*) / (SELECT COUNT(*) FROM prediction_log WHERE created_at >= @since)
FROM prediction_log WHERE created_at >= @since GROUP BY vehicle_class
UNION ALL
SELECT 'make', make, COUNT(*),
       COUNT(*) / (SELECT COUNT(*) FROM prediction_log WHERE created_at >= @since)
FROM prediction_log WHERE created_at >= @since GROUP BY make
UNION ALL
SELECT 'model_year_band', CONCAT(model_year - model_year % 5, '-', model_year - model_year % 5 + 4), COUNT(*),
       COUNT(*) / (SELECT COUNT(*) FROM prediction_log WHERE created_at >= @since)
FROM prediction_log WHERE created_at >= @since GROUP BY 2
ORDER BY field, n DESC;

-- ---------------------------------------------------------------------------
-- Check 3: search misses. Top recurring misses are alias candidates (PR + test).
-- ---------------------------------------------------------------------------
SELECT normalized_query, COUNT(*) AS n
FROM search_miss
WHERE created_at >= @since
GROUP BY normalized_query
ORDER BY n DESC, normalized_query
LIMIT 20;

-- ---------------------------------------------------------------------------
-- Traffic summary: per route, with status classes and the worst-minute p95.
-- ---------------------------------------------------------------------------
SELECT route,
       SUM(count) AS requests,
       SUM(status_2xx) AS ok_2xx,
       SUM(status_4xx) AS err_4xx,
       SUM(status_5xx) AS err_5xx,
       SUM(p50_ms * count) / NULLIF(SUM(CASE WHEN p50_ms IS NULL THEN 0 ELSE count END), 0) AS avg_p50_ms,
       MAX(p95_ms) AS worst_minute_p95_ms,
       SUM(db_write_failures) AS db_write_failures
FROM request_metrics
WHERE minute >= @since
GROUP BY route
ORDER BY route;

-- ---------------------------------------------------------------------------
-- Errors summary: top 20 error codes (includes requested years after 2026).
-- ---------------------------------------------------------------------------
-- Needs MySQL 8.0.14+ (JSON_TABLE referencing a preceding table).
SELECT k.code,
       SUM(CAST(JSON_EXTRACT(rm.error_codes, CONCAT('$."', k.code, '"')) AS UNSIGNED)) AS n
FROM request_metrics rm,
     JSON_TABLE(JSON_KEYS(rm.error_codes), '$[*]' COLUMNS (code VARCHAR(128) PATH '$')) AS k
WHERE rm.minute >= @since AND rm.error_codes IS NOT NULL
GROUP BY k.code
ORDER BY n DESC, k.code
LIMIT 20;
