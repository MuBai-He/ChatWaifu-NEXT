"""Persist only user event references and bounded processing outcomes."""

MEMORY_PROJECTION_MIGRATION = """
CREATE TABLE memory_turn_projections (
    source_event_id TEXT PRIMARY KEY REFERENCES events(event_id) ON DELETE CASCADE,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN (
        'pending', 'running', 'completed', 'no_facts', 'failed', 'skipped'
    )),
    deferred INTEGER NOT NULL DEFAULT 0 CHECK (deferred IN (0, 1)),
    error_code TEXT
);
CREATE INDEX memory_turn_projections_state_idx ON memory_turn_projections(state);
CREATE INDEX memory_sources_event_idx ON memory_sources(source_event_id);
"""
