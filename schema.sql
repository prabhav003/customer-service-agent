-- App-owned PostgreSQL schema. All application connections set search_path=voice_demo.
CREATE SCHEMA IF NOT EXISTS voice_demo;
SET search_path TO voice_demo;

CREATE TABLE IF NOT EXISTS customers (
    customer_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    phone TEXT NOT NULL,
    opted_out BOOLEAN NOT NULL DEFAULT FALSE
);

CREATE TABLE IF NOT EXISTS technicians (
    technician_id TEXT PRIMARY KEY,
    name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS visits (
    visit_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers,
    visit_date DATE NOT NULL,
    status TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS waiting_list (
    customer_id TEXT PRIMARY KEY REFERENCES customers,
    position INT NOT NULL
);

CREATE TABLE IF NOT EXISTS call_responses (
    call_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers,
    attempt INT NOT NULL,
    response TEXT,
    status TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS final_schedule (
    visit_id TEXT PRIMARY KEY REFERENCES visits,
    customer_id TEXT NOT NULL REFERENCES customers,
    technician_id TEXT NOT NULL REFERENCES technicians,
    visit_date DATE NOT NULL,
    slot TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL,
    CONSTRAINT no_double_booking UNIQUE (technician_id, visit_date, slot)
);

CREATE TABLE IF NOT EXISTS human_reviews (
    review_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers,
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    resolution TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
