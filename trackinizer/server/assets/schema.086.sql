-- schema.086.sql -- When each session last took a turn, kept on its own row by triggers,
-- so the session list reads one index instead of every listed session's records; and a
-- partial index over the goal records its goal lookup reads.
--
-- A database without the column gets everything here at startup, the backfill in one
-- statement. A large one runs it BEFORE the restart, old server serving, as
-- ``docs/db_schema_migration.md`` step 5 says, so the restart finds every object and
-- skips the backfill:
--   1. ``ALTER TABLE inquiries ADD COLUMN IF NOT EXISTS last_turn_at timestamptz``, at
--      a quiet moment: it changes ``SELECT * FROM inquiries``, so each statement the
--      old server prepared on a pooled connection fails once inside a transaction,
--      reads and writes alike.
--   2. Both indexes below, built ``CONCURRENTLY``; ``pg_index.indisvalid`` checked.
--   3. This file without its two ``CREATE INDEX``, in one transaction that first locks
--      ``session_manifests`` then ``session_records`` (never ``inquiries``), and never
--      alongside the legacy retype: run as written, it can deadlock with live appends.
--   4. The backfill, one transaction per session, sharded by ``session_id``: lock the
--      session's row, then ``UPDATE session_manifests SET records = records`` for it,
--      which fires the trigger.
--   5. Every session's value compared with the lookup the old list ran.

-- Locks the sessions' rows first, in id order, and reads the turn after, so of two
-- appends to one session the later reads the earlier's records. NO KEY UPDATE never
-- blocks a record insert's foreign-key check.
CREATE OR REPLACE FUNCTION session_last_turn_refresh() RETURNS trigger
LANGUAGE plpgsql AS $refresh$
DECLARE
    sessions uuid[];
BEGIN
    SELECT array_agg(DISTINCT session_id ORDER BY session_id) INTO sessions
      FROM touched;
    PERFORM 1 FROM inquiries WHERE id = ANY (sessions) ORDER BY id FOR NO KEY UPDATE;
    UPDATE inquiries AS s SET last_turn_at = turn.at
      FROM unnest(sessions) AS touched_session(id)
      LEFT JOIN LATERAL (
          SELECT coalesce(r.timestamp, r.created) AS at
            FROM session_records AS r
            JOIN session_manifests AS m
              ON m.session_id = r.session_id AND m.part = r.part
           WHERE r.session_id = touched_session.id AND r.idx < m.records
             AND r.kind IN ('UserMessage', 'AssistantMessage')
           ORDER BY r.part DESC, r.idx DESC LIMIT 1
      ) AS turn ON TRUE
     WHERE s.id = touched_session.id AND s.kind = 'AgentSession'
       AND s.last_turn_at IS DISTINCT FROM turn.at;
    RETURN NULL;
END
$refresh$;

CREATE OR REPLACE TRIGGER session_records_last_turn
    AFTER INSERT ON session_records
    REFERENCING NEW TABLE AS touched
    FOR EACH STATEMENT EXECUTE FUNCTION session_last_turn_refresh();

CREATE OR REPLACE TRIGGER session_manifests_insert_last_turn
    AFTER INSERT ON session_manifests
    REFERENCING NEW TABLE AS touched
    FOR EACH STATEMENT EXECUTE FUNCTION session_last_turn_refresh();

CREATE OR REPLACE TRIGGER session_manifests_update_last_turn
    AFTER UPDATE ON session_manifests
    REFERENCING NEW TABLE AS touched
    FOR EACH STATEMENT EXECUTE FUNCTION session_last_turn_refresh();

-- No backfill where the column was there before this file ran: a large database fills
-- it session by session (step 4 above), and one statement here would hold every
-- session's row locked until it ended.
DO $backfill$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_schema = current_schema() AND table_name = 'inquiries'
           AND column_name = 'last_turn_at'
    ) THEN
        ALTER TABLE inquiries ADD COLUMN last_turn_at timestamptz;
        UPDATE session_manifests SET records = records;
    END IF;
END
$backfill$;

CREATE INDEX IF NOT EXISTS idx_inquiries_session_activity
    ON inquiries (account, (coalesce(last_turn_at, created)) DESC, id DESC)
    WHERE kind = 'AgentSession';

CREATE INDEX IF NOT EXISTS idx_session_records_goals
    ON session_records (session_id, part DESC, idx DESC)
    WHERE (kind = 'ContextState' AND payload ->> 'kind' = 'goal_status')
       OR (kind = 'UncategorizedRecord'
           AND payload ->> 'kind' = 'event_msg/thread_goal_updated');
