CREATE TABLE IF NOT EXISTS qd_market_holidays (
    exchange_code VARCHAR(8) NOT NULL,
    calendar_year SMALLINT NOT NULL,
    holidays DATE[] NOT NULL CHECK (cardinality(holidays) > 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (exchange_code, calendar_year)
);
