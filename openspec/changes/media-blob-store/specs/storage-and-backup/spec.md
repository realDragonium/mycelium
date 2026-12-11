## ADDED Requirements

### Requirement: Media byte store
The system SHALL keep media bytes outside its databases, in a `media/` directory of the data directory by default, or in an S3-compatible bucket when `MYCELIUM_MEDIA_STORE` is `s3://<bucket>/<prefix>`. `MYCELIUM_MEDIA_S3_ENDPOINT` SHALL select a service other than AWS S3, and `MYCELIUM_MEDIA_S3_REGION` its region. Credentials SHALL come from the S3 client's standard sources. The server, `mycelium export`, `mycelium import` and the static site export SHALL all use the configured store. A value of `MYCELIUM_MEDIA_STORE` that is not an `s3://` address with a bucket MUST be refused.

#### Scenario: Default store
- **WHEN** an instance with data directory `/srv/kb/data` and no `MYCELIUM_MEDIA_STORE` stores a screenshot
- **THEN** its bytes are a file under `/srv/kb/data/media/`

#### Scenario: Cloudflare R2
- **WHEN** an instance runs with `MYCELIUM_MEDIA_STORE=s3://workspace-kb/media`, `MYCELIUM_MEDIA_S3_ENDPOINT` set to the account's R2 endpoint and `MYCELIUM_MEDIA_S3_REGION=auto`
- **THEN** uploaded media bytes are objects under `media/` in the `workspace-kb` bucket and none are written to the data directory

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
The system SHALL write each media item's bytes to the export archive as its own file, apart from `media.jsonl`, MUST check every such file against its item's content hash before an import changes the target, and SHALL write imported bytes to the target's byte store. An archive that carries media bytes inside `media.jsonl`, as earlier builds wrote them, SHALL import the same way, except that an item whose bytes there do not match its content hash is restored without them, with a warning naming it. An export MUST fail, asking to be run again, when an item is replaced or deleted while it runs, and MUST fail when an item's bytes still wait in the media database for the move at startup. An item whose bytes the instance no longer holds, or holds damaged so that they do not match its content hash, SHALL be archived and restored without them, with a warning naming it.

#### Scenario: Round trip
- **WHEN** an instance with a 12 MB recording is exported and the archive imported into an empty data directory
- **THEN** the recording's content is served from the new instance with the same content hash

#### Scenario: Archive from an earlier build
- **WHEN** a current build imports an archive whose `media.jsonl` holds the bytes
- **THEN** every item's bytes are in the target's byte store

#### Scenario: Damaged bytes
- **WHEN** an archive's file for a media item does not match the item's content hash
- **THEN** the import fails and the target is unchanged
