## Why

Media bytes live in a BLOB table of `mycelium-media.db`. A deployment that restores its databases onto ephemeral disk at every start downloads every screenshot and recording before it serves, and its replication ships each upload as database pages. The content route reads a whole file into memory and answers no `Range` request, so a browser that needs ranges cannot seek or play a recording.

## What Changes

- Media bytes move out of the database into a byte store. Items, labels, attachments and upload links stay in `mycelium-media.db`.
- Two byte stores: a `media/` directory in the data directory (the default, no configuration) and an S3-compatible bucket, selected with `MYCELIUM_MEDIA_STORE=s3://<bucket>/<prefix>`. `MYCELIUM_MEDIA_S3_ENDPOINT` points it at a non-AWS service such as Cloudflare R2 or MinIO.
- An item's bytes are stored once per content under the item's id and content hash, and are never overwritten. A replacement or deletion removes the bytes it supersedes. There is no background cleanup pass.
- The instance records which byte store holds its media and refuses to start on a different one, so a missing setting cannot silently write bytes somewhere that is not kept.
- Bytes already in the database are moved to the byte store at startup: each item's bytes are written to the store and then deleted from the old table. Going back to the previous build afterwards means restoring a backup taken before the upgrade. The emptied table itself stays, on fresh instances too; a later change removes it.
- `GET /api/media/{id}/content` answers single-range requests with 206, streams the bytes, and answers a matching `If-None-Match` without reading them.
- Export archives carry media bytes as separate files instead of base64 inside `media.jsonl`. Archives written before this change still import.

Not part of this change: presigned or public URLs, a CDN, thumbnails, transcoding, version history of replaced media, and an audience-scoped media read for publishing.

## Impact

- **Upgrade:** the first start on this build moves existing media bytes out of the database. Take a backup first: the previous build finds no media bytes afterwards. The database file does not shrink until the later change that drops the old table.
- **Rollback:** going back to the previous build means restoring the backup taken before the upgrade. The previous build finds no media bytes in an upgraded database.
- **Backups by file copy** now need the `media/` directory beside the databases, taken with the server stopped.
- **Deployments on ephemeral disk** must set `MYCELIUM_MEDIA_STORE` to a bucket; with the default, bytes are written to the disk that is lost.
- **New dependency:** an S3 client, installed with the `s3` extra and included in the published server image.
- A bucket with versioning keeps removed bytes as noncurrent versions until its lifecycle rules expire them; that is the operator's configuration.
