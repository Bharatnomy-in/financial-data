-- =============================================================================
-- Bharatnomy Financial Data Platform — Neon PostgreSQL Schema
-- =============================================================================
-- Architecture:
--   EXACTLY FOUR primary financial data tables (1:1 with data/*.json):
--     1. latest_fpi_dii      <- data/latest_fpi_dii.json (fpi.history + dii.history)
--     2. current_month       <- data/current_month.json (investments + derivatives)
--     3. fortnightly_sector  <- data/fortnightly_sector.json (records)
--     4. financial_year      <- data/financial_year.json (records)
--
--   ONE supporting audit table:
--     * record_revisions     <- preserves superseded row snapshots across all 4 tables
--
-- Design guarantees:
--   * record_key is the PRIMARY KEY within each primary table.
--   * Financial values use NUMERIC (never FLOAT).
--   * Contract counts use BIGINT; revision numbers use INTEGER.
--   * Missing/inapplicable values stay NULL (never fabricated zeros).
--   * raw_record JSONB preserves the complete original source record.
-- =============================================================================

-- -----------------------------------------------------------------------------
-- 1. latest_fpi_dii (discriminator: data_type IN ('fpi', 'dii'))
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS latest_fpi_dii (
    record_key                      TEXT            PRIMARY KEY,
    data_type                       TEXT            NOT NULL CHECK (data_type IN ('fpi', 'dii')),
    row_type                        TEXT            NOT NULL,
    reporting_date                  DATE            NOT NULL,

    -- FPI-specific classification (NULL for DII)
    source_table                    TEXT,
    instrument_category             TEXT,
    derivative_product              TEXT,

    -- DII-specific classification (NULL for FPI)
    dii_type                        TEXT,
    instrument_type                 TEXT,

    -- Shared investment classification & flows (NULL for FPI derivative rows)
    investment_route                TEXT,
    gross_purchases_inr_crore       NUMERIC(20, 4),
    gross_sales_inr_crore           NUMERIC(20, 4),
    net_investment_inr_crore        NUMERIC(20, 4),
    net_investment_usd_million      NUMERIC(20, 4),
    conversion_inr_per_usd          NUMERIC(14, 6),

    -- FPI derivative flows (NULL for investment rows & all DII rows)
    buy_contracts                   BIGINT,
    buy_amount_inr_crore            NUMERIC(20, 4),
    sell_contracts                  BIGINT,
    sell_amount_inr_crore           NUMERIC(20, 4),
    open_interest_contracts         BIGINT,
    open_interest_amount_inr_crore  NUMERIC(20, 4),

    -- Source, revision, and provenance metadata
    source_url                      TEXT            NOT NULL,
    source_host                     TEXT            NOT NULL,
    source_values_json              JSONB,
    extracted_at_utc                TIMESTAMPTZ     NOT NULL,
    first_seen_at_utc               TIMESTAMPTZ     NOT NULL,
    last_updated_at_utc             TIMESTAMPTZ     NOT NULL,
    revision                        INTEGER         NOT NULL DEFAULT 1,
    record_hash                     TEXT            NOT NULL,
    raw_record                      JSONB           NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_latest_fpi_dii_reporting_date
    ON latest_fpi_dii (reporting_date DESC);
CREATE INDEX IF NOT EXISTS idx_latest_fpi_dii_data_type_date
    ON latest_fpi_dii (data_type, reporting_date DESC);
CREATE INDEX IF NOT EXISTS idx_latest_fpi_dii_row_type
    ON latest_fpi_dii (row_type);
CREATE INDEX IF NOT EXISTS idx_latest_fpi_dii_dii_type
    ON latest_fpi_dii (dii_type)
    WHERE dii_type IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_latest_fpi_dii_source_table
    ON latest_fpi_dii (source_table)
    WHERE source_table IS NOT NULL;


-- -----------------------------------------------------------------------------
-- 2. current_month (discriminator: data_type IN ('investment', 'derivative'))
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS current_month (
    record_key                      TEXT            PRIMARY KEY,
    data_type                       TEXT            NOT NULL CHECK (data_type IN ('investment', 'derivative')),
    source_table                    TEXT            NOT NULL,
    reporting_date                  DATE            NOT NULL,

    -- Investment-specific columns (NULL for derivative rows)
    instrument_category             TEXT,
    investment_route                TEXT,
    gross_purchases_inr_crore       NUMERIC(20, 4),
    gross_sales_inr_crore           NUMERIC(20, 4),
    net_investment_inr_crore        NUMERIC(20, 4),
    net_investment_usd_million      NUMERIC(20, 4),
    conversion_inr_per_usd          NUMERIC(14, 6),

    -- Derivative-specific columns (NULL for investment rows)
    derivative_product              TEXT,
    buy_contracts                   BIGINT,
    buy_amount_inr_crore            NUMERIC(20, 4),
    sell_contracts                  BIGINT,
    sell_amount_inr_crore           NUMERIC(20, 4),
    open_interest_contracts         BIGINT,
    open_interest_amount_inr_crore  NUMERIC(20, 4),

    -- Source, revision, and provenance metadata
    source_url                      TEXT            NOT NULL,
    source_host                     TEXT            NOT NULL,
    source_values_json              JSONB,
    extracted_at_utc                TIMESTAMPTZ     NOT NULL,
    first_seen_at_utc               TIMESTAMPTZ     NOT NULL,
    last_updated_at_utc             TIMESTAMPTZ     NOT NULL,
    revision                        INTEGER         NOT NULL DEFAULT 1,
    record_hash                     TEXT            NOT NULL,
    raw_record                      JSONB           NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_current_month_reporting_date
    ON current_month (reporting_date DESC);
CREATE INDEX IF NOT EXISTS idx_current_month_data_type_date
    ON current_month (data_type, reporting_date DESC);
CREATE INDEX IF NOT EXISTS idx_current_month_category
    ON current_month (instrument_category)
    WHERE instrument_category IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_current_month_derivative_product
    ON current_month (derivative_product)
    WHERE derivative_product IS NOT NULL;


-- -----------------------------------------------------------------------------
-- 3. fortnightly_sector
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS fortnightly_sector (
    record_key                      TEXT            PRIMARY KEY,
    reporting_period                TEXT            NOT NULL,
    period_end_date                 DATE            NOT NULL,
    metric_group                    TEXT,
    metric_type                     TEXT            NOT NULL,
    metric_window                   TEXT            NOT NULL,
    auc_as_of_date                  DATE,
    currency                        TEXT            NOT NULL,
    unit                            TEXT            NOT NULL,
    exchange_rate_inr_per_usd       NUMERIC(14, 6),
    sr_no                           TEXT,
    sector                          TEXT            NOT NULL,
    row_type                        TEXT            NOT NULL,

    -- Financial category values (NUMERIC, preserving NULL if absent)
    equity                          NUMERIC(20, 4),
    debt_general_limit              NUMERIC(20, 4),
    debt_vrr                        NUMERIC(20, 4),
    debt_far                        NUMERIC(20, 4),
    hybrid                          NUMERIC(20, 4),
    mf_equity                       NUMERIC(20, 4),
    mf_debt                         NUMERIC(20, 4),
    mf_hybrid                       NUMERIC(20, 4),
    mf_solution_oriented            NUMERIC(20, 4),
    mf_other                        NUMERIC(20, 4),
    aif                             NUMERIC(20, 4),
    total                           NUMERIC(20, 4),

    -- Any extra/unknown dynamic columns from future/legacy NSDL schemas
    extra_columns_json              JSONB,

    -- Source, revision, and provenance metadata
    source_url                      TEXT            NOT NULL,
    selection_url                   TEXT            NOT NULL,
    source_host                     TEXT            NOT NULL,
    extracted_at_utc                TIMESTAMPTZ     NOT NULL,
    first_seen_at_utc               TIMESTAMPTZ     NOT NULL,
    last_updated_at_utc             TIMESTAMPTZ     NOT NULL,
    revision                        INTEGER         NOT NULL DEFAULT 1,
    record_hash                     TEXT            NOT NULL,
    raw_record                      JSONB           NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_fortnightly_sector_period_end_date
    ON fortnightly_sector (period_end_date DESC);
CREATE INDEX IF NOT EXISTS idx_fortnightly_sector_sector
    ON fortnightly_sector (sector);
CREATE INDEX IF NOT EXISTS idx_fortnightly_sector_currency_metric
    ON fortnightly_sector (currency, metric_type, period_end_date DESC);
CREATE INDEX IF NOT EXISTS idx_fortnightly_sector_row_type
    ON fortnightly_sector (row_type);


-- -----------------------------------------------------------------------------
-- 4. financial_year
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS financial_year (
    record_key                      TEXT            PRIMARY KEY,
    row_type                        TEXT            NOT NULL,
    financial_year                  TEXT            NOT NULL,
    is_partial_fy                   BOOLEAN         NOT NULL,
    as_of_date                      DATE,
    currency                        TEXT            NOT NULL,
    unit                            TEXT            NOT NULL,

    -- Financial category values (NUMERIC, preserving NULL if absent)
    equity                          NUMERIC(20, 4),
    debt_general_limit              NUMERIC(20, 4),
    debt_vrr                        NUMERIC(20, 4),
    debt_far                        NUMERIC(20, 4),
    debt_total                      NUMERIC(20, 4),
    hybrid                          NUMERIC(20, 4),
    mf_equity                       NUMERIC(20, 4),
    mf_debt                         NUMERIC(20, 4),
    mf_hybrid                       NUMERIC(20, 4),
    mf_solution_oriented            NUMERIC(20, 4),
    mf_other                        NUMERIC(20, 4),
    aif                             NUMERIC(20, 4),
    total_for_fy                    NUMERIC(20, 4),
    cumulative_total                NUMERIC(20, 4),

    -- Source, revision, and provenance metadata
    source_url                      TEXT            NOT NULL,
    source_host                     TEXT            NOT NULL,
    source_values_json              JSONB,
    extracted_at_utc                TIMESTAMPTZ     NOT NULL,
    first_seen_at_utc               TIMESTAMPTZ     NOT NULL,
    last_updated_at_utc             TIMESTAMPTZ     NOT NULL,
    revision                        INTEGER         NOT NULL DEFAULT 1,
    record_hash                     TEXT            NOT NULL,
    raw_record                      JSONB           NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_financial_year_fy
    ON financial_year (financial_year DESC);
CREATE INDEX IF NOT EXISTS idx_financial_year_currency_fy
    ON financial_year (currency, financial_year DESC);
CREATE INDEX IF NOT EXISTS idx_financial_year_row_type
    ON financial_year (row_type);


-- -----------------------------------------------------------------------------
-- Supporting audit table: record_revisions
-- Preserves superseded record snapshots transactionally across all 4 tables.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS record_revisions (
    id                              BIGSERIAL       PRIMARY KEY,
    table_name                      TEXT            NOT NULL CHECK (
        table_name IN ('latest_fpi_dii', 'current_month', 'fortnightly_sector', 'financial_year')
    ),
    record_key                      TEXT            NOT NULL,
    superseded_revision             INTEGER         NOT NULL,
    superseded_at_utc               TIMESTAMPTZ     NOT NULL,
    previous_record_hash            TEXT,
    previous_record                 JSONB           NOT NULL,
    source_dataset                  TEXT,
    UNIQUE (table_name, record_key, superseded_revision)
);

CREATE INDEX IF NOT EXISTS idx_record_revisions_lookup
    ON record_revisions (table_name, record_key, superseded_revision DESC);
