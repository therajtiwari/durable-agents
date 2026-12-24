-- Lets a worker's poll find unfinished runs without reading every event.
-- Mirrors the packaged schema.sql.
--
-- On a large live table, run these by hand with CREATE INDEX CONCURRENTLY
-- first: a plain CREATE INDEX blocks writes while it builds.

CREATE INDEX IF NOT EXISTS idx_events_run_start ON events (run_id) WHERE seq = 0;

CREATE INDEX IF NOT EXISTS idx_events_run_end ON events (run_id)
    WHERE type IN ('RunCompleted', 'RunFailed');
