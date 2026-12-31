-- schema.090.sql -- ``users.consents``: every answer a person gave to the terms, oldest
-- first and never rewritten, so who agreed to which words, when and how, and when they
-- turned training on or off, can be shown later. ``acknowledged_*`` keep the last
-- agreement alone. Additive with a default: the old build never reads it, so this is
-- safe to apply before the restart, and an agreement recorded before it stays in
-- ``acknowledged_*``.
ALTER TABLE users ADD COLUMN IF NOT EXISTS consents JSONB NOT NULL DEFAULT '[]'
    CHECK (jsonb_typeof(consents) = 'array');
