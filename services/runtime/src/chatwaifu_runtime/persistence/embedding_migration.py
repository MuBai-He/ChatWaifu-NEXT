"""Keep compatible projections across model changes, invalidate on source mutations."""

EMBEDDING_CACHE_MIGRATION: str = """
DROP TRIGGER photo_assets_after_delete_embeddings;
CREATE TABLE photo_embeddings_next (
    photo_id TEXT NOT NULL REFERENCES photo_assets(photo_id) ON DELETE CASCADE,
    representation TEXT NOT NULL,
    principal_scope TEXT NOT NULL,
    character_id TEXT NOT NULL,
    vector_space_id TEXT NOT NULL,
    model_fingerprint TEXT NOT NULL,
    route_generation INTEGER NOT NULL DEFAULT 0,
    vector_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(photo_id, representation, vector_space_id)
);
INSERT INTO photo_embeddings_next SELECT * FROM photo_embeddings;
DROP TABLE photo_embeddings;
ALTER TABLE photo_embeddings_next RENAME TO photo_embeddings;
CREATE INDEX photo_embeddings_lookup_idx
    ON photo_embeddings(principal_scope, character_id, representation, vector_space_id);
CREATE TRIGGER photo_assets_after_delete_embeddings AFTER DELETE ON photo_assets
BEGIN
    DELETE FROM photo_embeddings WHERE photo_id = OLD.photo_id;
END;

CREATE TRIGGER photo_assets_invalidate_embeddings
AFTER UPDATE OF principal_scope, character_id, sha256, title, description, keywords,
                caption, user_annotations_json ON photo_assets
WHEN OLD.principal_scope IS NOT NEW.principal_scope OR OLD.character_id IS NOT NEW.character_id
  OR OLD.sha256 IS NOT NEW.sha256 OR OLD.title IS NOT NEW.title
  OR OLD.description IS NOT NEW.description OR OLD.keywords IS NOT NEW.keywords
  OR OLD.caption IS NOT NEW.caption OR OLD.user_annotations_json IS NOT NEW.user_annotations_json
BEGIN
    DELETE FROM photo_embeddings WHERE photo_id = OLD.photo_id;
END;

DELETE FROM memory_embeddings WHERE NOT EXISTS (
    SELECT 1 FROM memory_records m WHERE m.memory_id = memory_embeddings.memory_id
      AND m.state = 'active' AND m.sensitivity != 'sensitive'
);
CREATE TRIGGER memory_records_invalidate_embeddings
AFTER UPDATE OF text, namespace, state, sensitivity ON memory_records
WHEN OLD.text IS NOT NEW.text OR OLD.namespace IS NOT NEW.namespace
  OR OLD.state IS NOT NEW.state OR OLD.sensitivity IS NOT NEW.sensitivity
BEGIN
    DELETE FROM memory_embeddings WHERE memory_id = OLD.memory_id;
END;
"""
