-- schema.084.sql -- a stored canvas drops the ``nested`` flag each of its panel trees
-- held (``state.panels.nested``, ``state.chat.nested``), and so does an operation
-- receipt (``response``), which a retry replays as a canvas state. ``Panels``
-- (``server/private/canvas_panels.py``) forbids an unknown key, and showing nested
-- chats is now the person's own preference (``chat_view.nested``,
-- ``server/preferences.py``), so a row still holding the flag would not load.
--
-- SIZE, last measured read-only on two deployments on 2026-11-07 (schema.072.sql):
-- 154 canvases on the first and 80 on the second; at most 64 receipts a canvas.
-- Not re-measured for this migration. One scan of ``visual_canvases`` and one of
-- ``visual_canvas_operations``, neither by an index (none covers ``state`` or
-- ``response``), of tables that size: well under a second, so it runs at startup,
-- in bootstrap's one transaction.
--
-- Data only: no DDL. Only rows holding either key are rewritten, so a second run
-- changes no row. The old build reads the new rows (its flag defaults to hidden), but
-- its next write puts the key back, so the old server must not serve after it. There
-- is no rollback: no build reads the flag.

UPDATE visual_canvases
SET state = state #- '{panels,nested}' #- '{chat,nested}'
WHERE state->'panels' ? 'nested' OR state->'chat' ? 'nested';

UPDATE visual_canvas_operations
SET response = response #- '{panels,nested}' #- '{chat,nested}'
WHERE response->'panels' ? 'nested' OR response->'chat' ? 'nested';
