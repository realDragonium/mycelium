# storage-and-backup Specification

## Purpose
Keep an instance's state in one data directory of SQLite databases and derived index files, upgrade it safely on startup, and move it between hosts or recover it through portable export archives.

## Requirements

### Requirement: Data directory
The system SHALL keep all instance state in one data directory, taken from the `--data-dir` option of the `mycelium` command, otherwise `MYCELIUM_DATA_DIR`, otherwise `./.mycelium`, and SHALL create the directory on first start.

#### Scenario: Default location
- **WHEN** `mycelium-http` starts with `MYCELIUM_DATA_DIR` unset
- **THEN** it reads and writes `./.mycelium` relative to its working directory

### Requirement: Instance databases
The system SHALL store knowledge in `mycelium.db`, the audit log in `mycelium-history.db`, users and tokens in `mycelium-auth.db`, drafts, documentation runs and the AI usage ledger in `mycelium-drafts.db`, prompt texts and instance settings in `mycelium-prompts.db`, and media in `mycelium-media.db`, and SHALL keep the statement and name vector indexes in `mycelium.vec` and `mycelium-names.vec` beside them.

#### Scenario: Listing the files to restore
- **WHEN** an operator runs `mycelium databases`
- **THEN** it prints `mycelium.db`, `mycelium-history.db`, `mycelium-auth.db`, `mycelium-drafts.db`, `mycelium-prompts.db` and `mycelium-media.db`, one per line

### Requirement: Databases use WAL mode
The system SHALL open its databases in SQLite WAL mode with a 5-second busy timeout, so that copying a live database file is not a safe backup.

#### Scenario: Journal mode of a running instance
- **WHEN** the server has opened `mycelium-drafts.db`
- **THEN** `PRAGMA journal_mode` on that file reports `wal`
- **AND** a consistent copy must be taken with `mycelium export` rather than by copying the file

### Requirement: Partial restore detection
The system SHALL, before opening the data directory, detect a substrate that holds statements or entities while a peer database that its schema version always creates is missing or empty, log a `PARTIAL RESTORE` error naming the missing files, and report them in `partial_restore` from `/api/server-info`, while still starting with those databases recreated empty.

#### Scenario: Restore without the auth database
- **WHEN** a data directory holding knowledge is started without `mycelium-auth.db`
- **THEN** startup logs a `PARTIAL RESTORE` error naming `mycelium-auth.db`
- **AND** `/api/server-info` answers 200 with `"partial_restore": ["mycelium-auth.db"]`

#### Scenario: Fresh instance
- **WHEN** an empty data directory starts
- **THEN** no partial restore is reported

### Requirement: Substrate schema version
The system SHALL record the substrate schema version in `mycelium.db`'s `user_version`, and on startup SHALL apply every migration above the stored version in order, up to the build's current version.

#### Scenario: Instance at an older version
- **WHEN** a substrate at schema version 32 starts on a build at version 34
- **THEN** migrations 33 and 34 run in order and `user_version` becomes 34

#### Scenario: Restart at the current version
- **WHEN** a substrate already at the current version starts
- **THEN** no migration runs

### Requirement: Upgrade floor
The system MUST refuse to start on, and to export, a substrate below schema version 32, the version release v0.8.4 leaves behind, including one from before schema versions were recorded. The refusal MUST come before any database in the data directory is created or changed, from a read-only look at the substrate, and SHALL say to start the instance once on v0.8.4 and then upgrade. Every `mycelium` command that opens the instance SHALL print that message and exit with status 1.

#### Scenario: Instance last run on an older release
- **WHEN** a substrate at schema version 27 starts on the current build
- **THEN** startup fails with "This Mycelium database is at schema version 27; this build upgrades one from v0.8.4 (schema version 32) or newer", and no database is changed

#### Scenario: Unversioned database holding tables
- **WHEN** a `mycelium.db` at `user_version` 0 that already holds tables starts on the current build
- **THEN** startup fails the same way and the database is not treated as new

#### Scenario: Stepping through the floor release
- **WHEN** the operator starts that instance once on v0.8.4 and then on the current build
- **THEN** the current build starts and applies its own migrations

#### Scenario: Other commands
- **WHEN** an operator runs `mycelium docs-site` or `mycelium snapshot-indexes` against a substrate at schema version 27
- **THEN** the command prints the refusal, exits with status 1 and writes nothing

### Requirement: Upgrade floor of the auth and drafts databases
Each database commits its own upgrade, so the system MUST also refuse an instance whose `mycelium-auth.db` or `mycelium-drafts.db` does not have the tables release v0.8.4 leaves. The refusal MUST come from the same read-only check, before any database is created or changed, and SHALL name the file and say to start the instance once on v0.8.4 until it is ready.

#### Scenario: Auth or drafts database the floor release did not finish
- **WHEN** a substrate at schema version 32 sits beside a `mycelium-auth.db` or `mycelium-drafts.db` in which a table lacks a column v0.8.4 leaves, or still has a column v0.8.4 drops
- **THEN** startup fails naming that file and saying to start the instance once on v0.8.4 until it is ready, and no database is changed

### Requirement: Substrate missing beside other databases
The system MUST refuse to start on a data directory that holds other instance databases but no `mycelium.db`, or one without tables, without changing it, and SHALL say to restore the substrate or move the other files away. A new substrate SHALL receive its first tables and its version in one transaction, before any other database is written, so an interrupted first start is retried as a new instance.

#### Scenario: Restore without the substrate
- **WHEN** a data directory holding `mycelium-auth.db` and `mycelium-drafts.db` but no `mycelium.db` starts
- **THEN** startup fails naming those files, and no database is created or changed

#### Scenario: Version without tables
- **WHEN** a data directory holding a populated `mycelium-auth.db` and a `mycelium.db` that carries the current version but no tables starts
- **THEN** startup fails naming `mycelium-auth.db`, and no database is created or changed

#### Scenario: Interrupted first start
- **WHEN** the first start of a new instance stops after `mycelium.db` was created and the instance is started again
- **THEN** it starts as a new instance

### Requirement: Fresh databases skip migrations
The system SHALL create a new substrate directly at the current schema and set its version without running any migration. Only an empty database counts as new.

#### Scenario: First start
- **WHEN** a new data directory starts
- **THEN** `mycelium.db` is created at the current schema version and no migration is logged

### Requirement: Migrations commit one at a time
The system SHALL commit each migration and its version number together, so that a failed migration leaves the substrate at the last version that completed.

#### Scenario: Failure partway
- **WHEN** migration 34 fails during an upgrade from 32
- **THEN** the substrate stays at version 33 and startup fails

### Requirement: Migrations are logged
The system SHALL log each migration it runs with its version, name and duration.

#### Scenario: Progress in the log
- **WHEN** a migration to version 33 named "audience labels" runs
- **THEN** the log shows "substrate migration v33 (audience labels): starting" and then "... done in" with the seconds taken

### Requirement: No schema downgrade
The system MUST refuse to start on a substrate whose schema version is newer than the build knows, without changing it.

#### Scenario: Older build on migrated data
- **WHEN** a build whose latest version is 24 starts on a substrate at version 25
- **THEN** startup fails with "database schema version 25 is newer than this build's latest known version 24" and the database is unchanged

### Requirement: Auxiliary databases upgrade themselves
The system SHALL bring `mycelium-history.db`, `mycelium-auth.db`, `mycelium-drafts.db`, `mycelium-prompts.db` and `mycelium-media.db` up to the build's shape on every start without a schema version, and an older build SHALL NOT refuse them.

#### Scenario: Table added by a newer build
- **WHEN** a current build starts on an instance whose `mycelium-prompts.db` lacks a table this build added
- **THEN** the table is created and the saved prompt texts and settings are unchanged

### Requirement: Upgrades keep data
The system SHALL upgrade a populated instance from every schema version shipped since the upgrade floor to the current one without losing rows, except where a migration deliberately rewrites them, ending in the schema a fresh database has.

#### Scenario: Upgrade from the floor
- **WHEN** a populated instance captured at schema version 32 starts on the current build
- **THEN** every statement, entity, link and draft it held is still present afterwards

### Requirement: Export archive
The system SHALL write, through `mycelium export <archive>`, one gzip-compressed tar archive containing a `manifest.json`, the substrate's relational data, the audit log, auth records, drafts and their reviews, applications and runs with the AI usage ledger, every prompt-text version including retirements, when each shipped prompt default was first seen, generated documentation, media, saved draft-review, model and product settings, and the vector indexes with their `.meta.json` files.

#### Scenario: Export prints counts
- **WHEN** an operator runs `mycelium export /backups/workspace-kb.tar.gz`
- **THEN** the archive is written and a row count per table is printed to standard error

#### Scenario: No substrate
- **WHEN** an operator exports a data directory without `mycelium.db`
- **THEN** the export fails and no archive is written

### Requirement: Export options
The system SHALL leave the audit log out with `--no-history`, the vector indexes and their ID mappings out with `--no-vectors`, and screenshots and recordings out with `--no-media`, recording each choice in the manifest.

#### Scenario: Smaller archive without media
- **WHEN** an operator exports with `--no-media`
- **THEN** the manifest has `includes_media` false and the archive holds no `media.jsonl`

### Requirement: Export is safe while serving
The system SHALL read each database as one consistent snapshot without writing to the live files, so that export can run while the server serves, while different databases MAY be read at different moments.

#### Scenario: Writes during export
- **WHEN** a statement and a link to it are written while an export reads the substrate
- **THEN** the archive holds either both or neither

### Requirement: Archives are owner-only
The system SHALL create the export archive with mode 0600 before writing any data to it.

#### Scenario: File permissions
- **WHEN** an export finishes
- **THEN** the archive is readable and writable only by its owner

### Requirement: Deliberately unarchived data
The system SHALL leave out of archives only OAuth authorization codes and consent screens, pending media upload links, outside agents' curation claims, the mark that default settings were saved and the removed operation telemetry, and SHALL archive every other table of every instance database.

#### Scenario: Curation claims after a restore
- **WHEN** an instance is restored from an archive taken while an agent held curation claims
- **THEN** the restored instance has no claims and the agent must claim again

### Requirement: Unreadable configuration blocks export
The system MUST fail an export when saved model, draft-review or product settings cannot be read, and SHALL instead export without a prompt-text section when only prompt-text rows cannot be serialised.

#### Scenario: Corrupt model settings
- **WHEN** a saved model selection cannot be parsed
- **THEN** `mycelium export` fails rather than writing an archive without it

### Requirement: Import into an empty data directory
The system SHALL restore an archive with `mycelium import <archive>` only into a data directory that holds no instance databases, and MUST otherwise refuse unless `--force` is given.

#### Scenario: Existing instance
- **WHEN** an operator imports into a data directory that already holds `mycelium.db`
- **THEN** the import fails saying the directory already contains an instance

### Requirement: Forced import keeps a safety export
The system SHALL, on `mycelium import --force` over an existing substrate, first export it to `<data dir>.before-restore.<UTC timestamp>.tar.gz` beside the data directory and then replace the instance, and MUST refuse a forced import into a directory holding documentation data without a substrate.

#### Scenario: Forced restore
- **WHEN** an operator force-imports an archive over `/srv/kb/data`
- **THEN** a file `/srv/kb/data.before-restore.<timestamp>.tar.gz` is written before any data is replaced

### Requirement: Archive compatibility
The system SHALL import an archive whose manifest `schema_version` lies between 32, the version v0.8.4 exports, and the build's own. It MUST refuse a newer archive, one without a valid `manifest.json`, and an older one; the refusal of an older archive SHALL say to restore it on v0.8.4 and export it again, and MUST leave the target unchanged.

#### Scenario: Archive from a newer build
- **WHEN** a build at schema version 24 imports an archive with `schema_version` 25
- **THEN** the import fails saying the build is too old for the archive

#### Scenario: Archive from the floor release
- **WHEN** a current build imports an archive exported by v0.8.4
- **THEN** the data is restored and brought to the current shape

#### Scenario: Archive from before the floor
- **WHEN** a current build force-imports an archive with `schema_version` 27 over an instance
- **THEN** the import fails with "Restore it on v0.8.4, export it again there, then import that archive", and the instance is unchanged

### Requirement: Archives are validated before the target changes
The system SHALL check the archive's knowledge, settings, documentation and section contents before replacing anything in the data directory, and treat archive contents as untrusted (no unsafe paths, no record kinds or columns the destination lacks).

#### Scenario: Unknown column
- **WHEN** an archive record names a column the destination table does not have
- **THEN** the import fails without leaving a partial database

#### Scenario: Unknown record kind
- **WHEN** an archive carries a record of a table this build does not have
- **THEN** the import fails and the target is unchanged

#### Scenario: Knowledge in an older shape
- **WHEN** an operator force-imports an archive that v0.8.4 exported from an instance that never finished starting on it, whose records carry a column this build does not have
- **THEN** the import fails saying to start that instance once on v0.8.4 and export again, and the target instance is unchanged

### Requirement: Sections replace only what the archive carries
The system SHALL replace the auth, drafts, shipped-default and media tables only when the archive carries that section, leaving a target's existing rows in place otherwise.

#### Scenario: Restore of a no-media archive
- **WHEN** an archive exported with `--no-media` is force-imported over an instance that has media
- **THEN** the media already in the data directory is kept

### Requirement: Restored settings come from the archive
The system SHALL restore settings as the archive holds them, except that it SHALL switch a saved `connect_automatically` off, and SHALL restore an archive without settings with no models chosen and draft review off; environment variables MUST NOT select or override either.

#### Scenario: Archive without settings
- **WHEN** an archive that carries no settings is imported and the restored instance is started
- **THEN** no action has a model, the draft review mode is `off` and applying accepted reviews is not allowed

#### Scenario: Saved limit at a former default
- **WHEN** an archive whose saved `ingest` limits hold `max_tokens` 8000 is imported
- **THEN** the restored `ingest` limits hold `max_tokens` 8000 at the archived revision

#### Scenario: Automatic connect in the archive
- **WHEN** an archive whose saved `connect` settings hold `connect_automatically` true is imported
- **THEN** the restored `connect` settings hold `connect_automatically` false with a new revision, and no connect pass starts until an admin switches it on

### Requirement: Restored GitHub App connections are disabled
The system SHALL restore GitHub App connections from an archive in a disabled state.

#### Scenario: Moving hosts
- **WHEN** an instance with an enabled GitHub App connection is exported and imported on a new host
- **THEN** the connection exists on the new host but is disabled until an admin re-enables it

### Requirement: Inconsistent indexes are rebuilt
The system SHALL copy an archived vector index into the data directory only when it serves exactly the archived vector IDs, and otherwise leave it out so that the next start rebuilds it by re-embedding.

#### Scenario: Index changed during a live export
- **WHEN** a statement was deleted between the export's database snapshot and its index copy
- **THEN** import logs that the index disagrees and does not restore it, and the next start rebuilds it

### Requirement: Import reports the archive's counts
The system SHALL print, after an import, the archive's `exported_at` and the row counts recorded in its manifest.

#### Scenario: Checking a backup
- **WHEN** an operator imports an archive into a scratch directory
- **THEN** the printed counts are the ones recorded at export, not a recount of the restored data

### Requirement: Knowledge-base scaffold
The system SHALL create, through `mycelium-init <directory>`, a knowledge-base directory holding an empty `data/` directory, a `.mcp.json` that starts this installation's stdio server with `MYCELIUM_DATA_DIR` pointing at `data/`, a `.gitignore` excluding `data/` and `.mcp.json`, and a README, and MUST refuse a non-empty directory.

#### Scenario: Non-empty target
- **WHEN** an operator runs `mycelium-init` on a directory that already contains files
- **THEN** it exits with "refusing to overwrite non-empty directory" and writes nothing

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
The system MUST fail an export, asking to be run again, when an item is replaced or deleted while it runs, and MUST fail it when bytes that match an item's content hash still wait in the media database for the move at startup.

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

### Requirement: Offline export verification
The system SHALL provide `mycelium verify-backup <archive>` to restore a portable export in temporary local storage, check SQLite integrity and foreign keys, compare restored counts with the manifest, and verify the size and SHA-256 of restored media. Verification SHALL leave the configured instance and byte store untouched and require no server or model calls.

#### Scenario: An operator verifies a complete archive
- **WHEN** the archive restores successfully and all checks pass
- **THEN** the command reports the database, table, row and media totals, removes the temporary copy and exits successfully

#### Scenario: An included record or file is missing
- **WHEN** a declared section is missing, a restored count differs from the manifest or an included media item lacks valid bytes
- **THEN** verification reports the failure and exits unsuccessfully

#### Scenario: Media intentionally omitted
- **WHEN** the export excluded media and the remaining checks pass
- **THEN** verification succeeds and reports that media was omitted
