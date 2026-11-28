CREATE TABLE schema_migrations (
  version     VARCHAR(64) PRIMARY KEY,
  applied_at  DATETIME NOT NULL
);

CREATE TABLE prediction_log (
  id             BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  created_at     DATETIME(3) NOT NULL,          -- UTC
  model_version  VARCHAR(16)  NOT NULL,
  model_year     SMALLINT     NOT NULL,
  make           VARCHAR(64)  NOT NULL,
  vehicle_class  VARCHAR(64)  NOT NULL,
  engine_size_l  DOUBLE       NOT NULL,
  cylinders      TINYINT      NOT NULL,
  transmission   VARCHAR(16)  NOT NULL,
  fuel_type      CHAR(1)      NOT NULL,
  fuel_pred      DOUBLE       NOT NULL,         -- unrounded
  co2_pred       DOUBLE       NOT NULL,         -- unrounded
  warning_codes  VARCHAR(255) NULL,             -- e.g. "make:low_data,fuel_type:note"
  latency_ms     DOUBLE       NOT NULL,
  vehicle_id     INT          NULL,             -- set only if inputs exactly match that CSV row
  KEY idx_created (created_at),
  KEY idx_version_created (model_version, created_at)
);

CREATE TABLE search_miss (
  id                BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  created_at        DATETIME(3) NOT NULL,
  normalized_query  VARCHAR(64) NOT NULL,
  best_score        DOUBLE      NULL,
  KEY idx_created (created_at)
);

CREATE TABLE request_metrics (
  minute       DATETIME    NOT NULL,            -- UTC, truncated to the minute
  route        VARCHAR(32) NOT NULL,            -- "predict", "search", "vehicles", "meta", "health"
  count        INT NOT NULL,
  status_2xx   INT NOT NULL, status_4xx INT NOT NULL, status_5xx INT NOT NULL,
  p50_ms       DOUBLE NULL,  p95_ms     DOUBLE NULL,
  error_codes  JSON NULL,                       -- {"model_year:out_of_range:2027": 3, "make:unknown_category": 1}
  db_write_failures INT NOT NULL DEFAULT 0,
  PRIMARY KEY (minute, route)
);
