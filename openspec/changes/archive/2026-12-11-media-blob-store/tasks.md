## 1. Range requests on the content route

- [x] 1.1 Answer a matching `If-None-Match` before reading bytes
- [x] 1.2 Answer a single byte range with 206, an unsatisfiable one with 416, and send `Accept-Ranges`
- [x] 1.3 Test 200, 206, 416, 304 and a multi-range request

## 2. Byte store interface and directory store

- [x] 2.1 Change `Blobs` to key by item id and content hash, with put, ranged streaming read, exists and remove, and no database connection
- [x] 2.2 Add an in-memory store for tests and a directory store under `<data dir>/media/` that writes atomically
- [x] 2.3 Read `MYCELIUM_MEDIA_STORE`, `MYCELIUM_MEDIA_S3_ENDPOINT` and `MYCELIUM_MEDIA_S3_REGION` in one place, used by the server, export, import and the static site export; refuse an unsupported address
- [x] 2.4 Record the store's identity in `mycelium-media.db` and refuse a different configured store at each entry point
- [x] 2.5 Stream the content route from the store

## 3. Writing through the store

- [x] 3.1 Put bytes before the row transaction in create and replace, under one media content lock
- [x] 3.2 Restructure `complete_upload` to validate the link, put, then consume the link and write the item in one transaction
- [x] 3.3 Remove superseded bytes after a replacement or deletion commits; log a failed removal
- [x] 3.4 Read bytes from the store in publishing and the static site export
- [x] 3.5 Test create, replace, delete, a commit that fails after the put, and an upload link used twice

## 4. S3-compatible store

- [x] 4.1 Add the S3 client as the `s3` extra and install it in the published server image
- [x] 4.2 Implement the store with put, ranged get, head and delete under the configured prefix
- [x] 4.3 Test the store against a stand-in client, and the real client against a local S3 server
- [ ] 4.4 Check uploads, ranged reads and deletes against Cloudflare R2 and AWS S3 themselves

## 5. Upgrade

- [x] 5.1 Move `media_blobs` rows to the store in the startup migration phase, verifying each hash and deleting each row once stored; leave the emptied table
- [x] 5.2 Check the copy on the captured fixtures that hold media bytes, and test a repeated start and a hash mismatch; capture a fixture of the new schema

## 6. Export and import

- [x] 6.1 Write media bytes as archive members read from the store, one item at a time
- [x] 6.2 Import bytes into the target's store after checking each hash, before the rows that name them are committed
- [x] 6.3 Import `media_blobs` records of earlier archives into the store
- [x] 6.4 Keep the target's `media/` directory when an archive without media is force-imported
- [x] 6.5 Test a round trip, an earlier archive, damaged bytes and a no-media restore
- [x] 6.6 Fail an export when an item is replaced or deleted while it runs, or when its bytes still wait in the media database

## 7. Documentation

- [x] 7.1 Update `docs/MEDIA.md` (storage, out of scope) and `docs/DEPLOYMENT.md` (settings table, backups by file copy, ephemeral-disk deployments, R2 example)
- [x] 7.2 Add the three settings to `.env.example`
