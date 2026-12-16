PRAGMA user_version = 0;
BEGIN TRANSACTION;
CREATE TABLE media_attachments (
    media_id    TEXT NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
    target_kind TEXT NOT NULL CHECK (target_kind IN ('statement', 'entity')),
    target_id   TEXT NOT NULL,
    attached_at TEXT NOT NULL,
    attached_by TEXT,
    PRIMARY KEY (media_id, target_kind, target_id)
);
INSERT INTO "media_attachments" VALUES('med_d56243b3afde','statement','stm_3f888586b47c478cbd4bd2fc8fd2c44f','2026-12-15T12:51:23.963Z','curator');
CREATE TABLE media_blobs (
    media_id TEXT PRIMARY KEY REFERENCES media_items(id) ON DELETE CASCADE,
    data     BLOB NOT NULL
);
CREATE TABLE media_byte_store (
    id       INTEGER PRIMARY KEY CHECK (id = 1),
    identity TEXT NOT NULL
);
INSERT INTO "media_byte_store" VALUES(1,'directory');
CREATE TABLE media_items (
    id                  TEXT PRIMARY KEY,
    content_type        TEXT NOT NULL,
    byte_size           INTEGER NOT NULL,
    sha256              TEXT NOT NULL,
    content_version     INTEGER NOT NULL DEFAULT 1,
    content_updated_at  TEXT NOT NULL,
    alt_text            TEXT NOT NULL DEFAULT '',
    caption             TEXT NOT NULL DEFAULT '',
    origin              TEXT NOT NULL CHECK (origin IN ('uploaded', 'agent', 'captured')),
    source_url          TEXT,
    product_version     TEXT,
    captured_at         TEXT,
    audiences           TEXT,
    labelled_by         TEXT,
    labelled_at         TEXT,
    content_changed_at  TEXT,
    created_at          TEXT NOT NULL,
    created_by          TEXT,
    updated_at          TEXT NOT NULL,
    updated_by          TEXT,
    locale              TEXT,
    variant_of          TEXT REFERENCES media_items(id) DEFERRABLE INITIALLY DEFERRED
);
INSERT INTO "media_items" VALUES('med_d56243b3afde','image/png',67,'eaa4a94ea300e0d2c775968cbe42f0b5b51ceafdeb73d64e9efddf6d4e880865',1,'2026-12-15T12:51:23.963Z','The sign-in form','Signing in','uploaded',NULL,NULL,NULL,'["external-technical"]','curator','2026-12-15T12:51:23.964Z',NULL,'2026-12-15T12:51:23.963Z','curator','2026-12-15T12:51:23.963Z','curator','en',NULL);
INSERT INTO "media_items" VALUES('med_bbbbaf4387a3','image/png',67,'faf1e400128414c2065ca85c94b5c0809c4bdd0c48fbe52f94bf093efaacd4f5',1,'2026-12-15T12:51:23.964Z','Het aanmeldformulier','','uploaded',NULL,NULL,NULL,NULL,NULL,NULL,NULL,'2026-12-15T12:51:23.964Z','curator','2026-12-15T12:51:23.964Z','curator','nl','med_d56243b3afde');
CREATE TABLE media_uploads (
    token_hash    TEXT PRIMARY KEY,
    metadata_json TEXT NOT NULL,
    created_by    TEXT,
    created_at    TEXT NOT NULL,
    expires_at    TEXT NOT NULL
);
CREATE INDEX media_attachments_target
    ON media_attachments (target_kind, target_id);
CREATE UNIQUE INDEX media_locales ON media_items (coalesce(variant_of, id), coalesce(locale, ''));
COMMIT;
