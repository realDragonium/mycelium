## MODIFIED Requirements

### Requirement: Serving media bytes
The system SHALL serve an item's bytes through `GET /api/media/{id}/content` to authenticated callers as its sniffed content type with `X-Content-Type-Options: nosniff`, `Content-Security-Policy: default-src 'none'; sandbox`, `Content-Disposition: inline; filename="<id>.<ext>"`, `Cache-Control: private, no-cache`, `Accept-Ranges: bytes` and an ETag of its content hash, answering 304 to a matching `If-None-Match`. A request with a single byte range SHALL get 206 with `Content-Range` and only those bytes, and a range outside the content SHALL get 416. A request naming several ranges SHALL get the whole content with 200.

#### Scenario: Revalidating a cached image
- **WHEN** a browser requests content with the current ETag in `If-None-Match`
- **THEN** the response is 304 with no body

#### Scenario: Seeking in a recording
- **WHEN** a browser requests a 1,000,000-byte recording with `Range: bytes=500000-`
- **THEN** the response is 206 with `Content-Range: bytes 500000-999999/1000000` and those 500,000 bytes

#### Scenario: Range past the end
- **WHEN** a client requests a 1,000,000-byte recording with `Range: bytes=2000000-`
- **THEN** the response is 416 with `Content-Range: bytes */1000000`

### Requirement: Media storage
The system SHALL keep media items, attachments and pending upload links in their own `mycelium-media.db`, apart from the knowledge database, and the bytes in the instance's media byte store (see the `storage-and-backup` capability), and include media in `mycelium export` unless `--no-media` is given. Replacing an item's bytes or deleting the item SHALL remove the bytes it supersedes from the byte store.

#### Scenario: Export without media
- **WHEN** an operator runs `mycelium export --no-media`
- **THEN** the archive carries no media items or bytes

#### Scenario: Replaced screenshot
- **WHEN** a writer replaces the bytes of a media item
- **THEN** the byte store holds the new bytes for that item and no longer holds the old ones
