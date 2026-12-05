-- schema.085.sql -- a science chat's share says whether its person writes: posts a
-- line, a slash line or a stop into the chat, and their agents message its agent.
-- A new share reads only, until the chat's starter grants write
-- (``server/private/chat_shares.py``).
--
-- Every share made before this migration was made under the rule that a share posts,
-- so each keeps write: the column is added with default TRUE, which fills the
-- existing rows, and the default then becomes FALSE for new shares. Revoking write
-- from them instead is the first statement's TRUE made FALSE.
--
-- SIZE: not measured; one row per person a chat is shared with. Adding a column with
-- a constant default rewrites no row (PostgreSQL 11+ stores the default in the
-- catalog), so both statements are catalog changes, at startup. The old build never
-- reads the column and its inserts take the default, so it may serve meanwhile; a
-- share it makes then reads only. Rollback: ``ALTER TABLE science_chat_shares DROP
-- COLUMN writes``.

ALTER TABLE science_chat_shares ADD COLUMN IF NOT EXISTS writes BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE science_chat_shares ALTER COLUMN writes SET DEFAULT FALSE;
