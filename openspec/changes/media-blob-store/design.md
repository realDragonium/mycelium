## Context

`media_store.Blobs` already separates bytes from items, with one implementation that writes to `media_blobs` inside the caller's SQLite transaction. Its `put` and `get` take the connection and the media id and move whole `bytes`. Items already record `sha256` and `content_version`.

Three entry points open the media database on their own: the server, `mycelium export` / `import`, and the static site export.

## Decisions

### Key bytes by item id and content hash: `<id>/<sha256>`

A key belongs to one item and names one content, so a write is idempotent and two items never share bytes. The row's existing `sha256` is the pointer; no schema change is needed to find an item's bytes.

- *Hash only* (`<sha256>`) shares bytes between items. Removing one item's bytes then needs reference counting across items, and a concurrent upload of the same content can end with a row pointing at nothing.
- *Id and version* (`<id>/v<n>`) lets two concurrent replacements both write `v<n+1>` with different bytes; the row that commits may not be the bytes that landed last.

### Write the bytes first, outside the database transaction

Order: clean and hash the upload, put the bytes, then commit the row in a short transaction. A failed commit leaves bytes no row names, which is harmless. `complete_upload` is restructured to match: validate the link, put, then in one transaction re-check and consume the link and write the item.

The store's write transaction holds a process-wide lock, so a bucket upload inside it would stall every other write.

### One content change at a time

Creating, replacing and deleting media content run under one media lock, held across put, commit and the removal of superseded bytes. One server process owns a data directory, so an in-process lock is enough. It is separate from the store's write lock and blocks nothing else.

Without it, replacing A with B while another request replaces B with A could remove A's bytes after the second request's row already names them.

### Remove superseded bytes directly; no cleanup pass

After a replacement or deletion commits, the bytes it superseded are removed. A failed removal is logged and leaves stray bytes. Because keys are per item, the removal needs no scan and no grace period.

A background pass that deletes whatever no row names would have to reason about restores to an earlier database state and about uploads in flight. Stray bytes from failed commits are rare and small, so nothing collects them.

### Record the byte store's identity in the media database

On first use the instance writes the store's identity (`directory`, or the endpoint, bucket and prefix) into `mycelium-media.db`. Every entry point compares it with the configured store before reading or writing bytes and refuses on a mismatch.

This catches an instance whose database was restored but whose store setting was dropped or changed. It does not catch a first start that is misconfigured from the beginning; a deployment on ephemeral disk should check the setting in its own entrypoint.

Moving between stores is `mycelium export` then `import` into an instance configured for the new store.

### Move the bytes at startup

During the migration phase, each `media_blobs` row is written to the byte store and then deleted, one item at a time, so an interrupted start loses nothing and the next one carries on. Bytes that do not match the item's recorded hash are logged and left in the table: one damaged item should not keep the whole instance down. Nothing else reads the table.

Keeping the rows for a rollback was rejected. It needed a fallback read in export and publishing, repeated the copy check at every start, and let an export archive bytes that do not match their hash. The cost of dropping it: going back to the previous build means restoring a backup taken before the upgrade, and an export archives media bytes only once the instance has started on this build. An archive written by this build is not for the previous build, which would restore its media items without bytes.

The emptied table stays in the schema so that upgraded and fresh instances match; a later change drops it and reclaims the space.

A separate command was rejected: a deployment without a shell cannot run one.

### One S3-compatible driver, endpoint configurable

AWS S3, Cloudflare R2 and MinIO differ in endpoint, region name and addressing style, not in the calls used here (put, ranged get, head, delete). Credentials come from the client's standard chain: environment variables, or the role of the machine.

The client is an optional extra so an install that uses the directory store carries no cloud SDK.

### Archive bytes as tar members

`media.jsonl` keeps the item and attachment records; each item's bytes are a member `media/<id>/<sha256>`, handled one item at a time. Import checks each member's hash against its record before the target changes, and writes bytes before it commits the rows that name them. `media_blobs` records in older archives are read as bytes for the store.

An export reads item rows from a snapshot and bytes from the live store. When an item is replaced or deleted in between, its bytes are gone; the export then fails and asks to be run again, instead of writing an archive that misses them. A forced import does not remove bytes of items the archive does not carry; they stay in the store unused.

## Risks

- **Database and byte store restored to different moments.** A database restored to a point before a deletion names bytes that are gone. The item then serves 404 for its content. The window is the replication lag, and the item was deleted on purpose.
- **Rollback after uploads on this build.** Those items have rows and no bytes in the previous build.
- **R2 and newer checksum defaults.** Recent S3 clients add request checksums that some S3-compatible services have rejected, so the client is set to send them only when an operation requires one. Not yet verified against R2 itself.
- **Two instances on one bucket and prefix** would each record the same identity and remove each other's superseded bytes. One prefix belongs to one instance.
