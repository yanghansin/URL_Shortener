CREATE TABLE IF NOT EXISTS urls (
    short_code      VARCHAR(64)  NOT NULL,
    original_url    TEXT         NOT NULL,
    creation_time   TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    expiration_time TIMESTAMPTZ,
    created_by      VARCHAR(255),

    CONSTRAINT urls_pkey PRIMARY KEY (short_code)
);

-- Explicit index on PK is created automatically, but document intent:
-- short_code lookups are the hot path; the PK B-tree index covers them.

COMMENT ON TABLE  urls                    IS 'URL shortening mappings';
COMMENT ON COLUMN urls.short_code         IS 'PK: base62-encoded counter value, or user-supplied custom alias';
COMMENT ON COLUMN urls.original_url       IS 'The long URL to redirect to';
COMMENT ON COLUMN urls.creation_time      IS 'When the mapping was created';
COMMENT ON COLUMN urls.expiration_time    IS 'If set and in the past, the code is treated as not found (410)';
COMMENT ON COLUMN urls.created_by         IS 'Requester identifier; nullable for anonymous submissions';
