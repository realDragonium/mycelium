## ADDED Requirements

### Requirement: Media byte store
The system SHALL keep media bytes outside its databases, in a `media/` directory of the data directory by default, or in an S3-compatible bucket when `MYCELIUM_MEDIA_STORE` is `s3://<bucket>/<prefix>`. The server, `mycelium export`, `mycelium import` and the static site export SHALL all use the configured store.

#### Scenario: Default store
- **WHEN** an instance with data directory `/srv/kb/data` and no `MYCELIUM_MEDIA_STORE` stores a screenshot
- **THEN** its bytes are a file under `/srv/kb/data/media/`

#### Scenario: Bucket store
- **WHEN** an instance runs with `MYCELIUM_MEDIA_STORE=s3://workspace-kb/media`
- **THEN** uploaded media bytes are objects under `media/` in the `workspace-kb` bucket and none are written to the data directory

### Requirement: Media bucket settings
The system SHALL reach a service other than AWS S3 at `MYCELIUM_MEDIA_S3_ENDPOINT`, in the region `MYCELIUM_MEDIA_S3_REGION`, with credentials from the S3 client's standard sources. A value of `MYCELIUM_MEDIA_STORE` that is not an `s3://` address with a bucket MUST be refused.

#### Scenario: Cloudflare R2
- **WHEN** an instance runs with `MYCELIUM_MEDIA_STORE=s3://workspace-kb/media`, `MYCELIUM_MEDIA_S3_ENDPOINT` set to the account's R2 endpoint and `MYCELIUM_MEDIA_S3_REGION=auto`
- **THEN** uploaded media bytes are objects in the account's `workspace-kb` R2 bucket

#### Scenario: Unsupported address
- **WHEN** `MYCELIUM_MEDIA_STORE` is `gs://workspace-kb/media`
- **THEN** `mycelium-http` logs a `MYCELIUM_ERROR where=startup` line and exits with status 1

### Requirement: The media byte store is fixed per instance
The system SHALL record in `mycelium-media.db` which byte store holds the instance's media when it first uses one, and MUST refuse to start, export, import over or publish from an instance whose configured store differs from the recorded one, naming both.

#### Scenario: Store setting lost
- **WHEN** an instance that recorded `s3://workspace-kb/media` starts without `MYCELIUM_MEDIA_STORE`
- **THEN** `mycelium-http` logs a `MYCELIUM_ERROR where=startup` line naming the recorded and the configured store and exits with status 1

### Requirement: Media bytes move out of the database on upgrade
The system SHALL, when starting on an instance whose media database still holds bytes, move each item's bytes to the byte store before serving, deleting them from the database once the store holds them, and MUST NOT move bytes that do not match the item's content hash, logging the item and leaving its bytes in the database instead.

#### Scenario: First start after upgrade
- **WHEN** a current build starts on an instance with 40 media items stored by an earlier build
- **THEN** the byte store holds the bytes of all 40 items, each item's content is served from it, and the media database holds no bytes

#### Scenario: Start repeated
- **WHEN** the same instance starts again
- **THEN** no bytes are moved

#### Scenario: Bytes that do not match
- **WHEN** one of the 40 items holds bytes that do not match its content hash
- **THEN** the instance starts, the other 39 items are served, and an error names the item

### Requirement: Media bytes in archives
The system SHALL write each media item's bytes to the export archive as its own file, apart from `media.jsonl`, MUST check every such file against its item's content hash before an import changes the target, and SHALL write imported bytes to the target's byte store.

#### Scenario: Round trip
- **WHEN** an instance with a 12 MB recording is exported and the archive imported into an empty data directory
- **THEN** the recording's content is served from the new instance with the same content hash

#### Scenario: Damaged bytes
- **WHEN** an archive's file for a media item does not match the item's content hash
- **THEN** the import fails and the target is unchanged

### Requirement: Media bytes in archives of earlier builds
The system SHALL import an archive that carries media bytes inside `media.jsonl`, as earlier builds wrote them, into the target's byte store, restoring an item whose bytes there do not match its content hash without them, with a warning naming it.

#### Scenario: Archive from an earlier build
- **WHEN** a current build imports an archive whose `media.jsonl` holds the bytes
- **THEN** every item's bytes are in the target's byte store

#### Scenario: One damaged item
- **WHEN** one of that archive's 40 items holds bytes that do not match its content hash
- **THEN** the import succeeds, 39 items have their bytes, and a warning names the other

### Requirement: Export refuses an archive that would miss media bytes
The system MUST fail an export, asking to be run again, when an item is replaced or deleted while it runs, and MUST fail it when an item's bytes still wait in the media database for the move at startup.

#### Scenario: Replaced during export
- **WHEN** a screenshot is replaced while `mycelium export` runs, after its item was read
- **THEN** the export fails and asks to be run again

#### Scenario: Not started on this build yet
- **WHEN** `mycelium export` runs on an instance upgraded from an earlier build that has not started since
- **THEN** the export fails and asks for the instance to be started once first

### Requirement: Media items without usable bytes in archives
The system SHALL archive and restore an item without its bytes, with a warning naming it, when the instance no longer holds the bytes or holds them damaged so that they do not match the item's content hash.

#### Scenario: File lost from the store
- **WHEN** an item's file is missing from the byte store and the instance is exported and imported elsewhere
- **THEN** the item is restored without bytes and both steps name it in a warning
