## ADDED Requirements

### Requirement: Configurable site destinations
An administrator SHALL be able to configure named site destinations in Documentation settings with an external profile, site source, public address, provider, connection, bucket, region, optional prefix and optional AWS CloudFront distribution. A new instance MUST have none. Saving settings MUST NOT publish or require a GitHub connection.

#### Scenario: Another operator changes settings
- **WHEN** an administrator saves a stale settings revision
- **THEN** the save is refused and the newer destinations remain

#### Scenario: Choose a connection
- **WHEN** an administrator chooses an S3-compatible service
- **THEN** only operator-configured connections are available and no secret is saved in site settings

### Requirement: Prepare a public site
The system SHALL build a public site from an external profile or accept a static package containing explicit media references. It MUST refuse a release when a required item is unavailable, hidden, mismatched or changed since approval.

#### Scenario: A recording was replaced
- **WHEN** a package pins a previous version of a recording
- **THEN** the release fails before any upload

#### Scenario: Public rendering
- **WHEN** an administrator prepares a native site
- **THEN** the site omits editorial reports and source references

### Requirement: Explicit deployment
Only an administrator SHALL be able to upload a site, after inspecting a release plan. The system MUST reject a changed plan and MUST NOT publish from quarantine. Uploads SHALL replace the selected files, remove only previously managed obsolete mutable files and retain fingerprinted assets. A successful upload records a receipt without asserting that any document was verified live.

#### Scenario: Review goes stale
- **WHEN** the settings, previous release or planned content changes after inspection
- **THEN** the administrator must review the release again before upload

#### Scenario: First deployment to a populated bucket
- **WHEN** the first release completes
- **THEN** files outside the release remain untouched and the upload receipt is shown

### Requirement: Optional website builders and independent destinations
A website SHALL share a writing profile and builder across its named destinations. Each destination SHALL have its own public URL, storage and optional CloudFront settings. The system MUST allow direct publishing to a single destination with no prerequisite release to another one. The built-in renderer and custom package path MUST remain available without a worker.

#### Scenario: Publish to the only destination
- **WHEN** an administrator configures a website with only its production destination
- **THEN** the administrator can review and confirm that upload without creating another destination

#### Scenario: Add a second destination
- **WHEN** an administrator adds another destination to the same website
- **THEN** the website settings are shared while upload plans, managed storage and target URLs are independent

### Requirement: Integrated Astro build and preview
When enabled, the server SHALL retrieve one commit from a connected GitHub project, validate the selected reviewed documents and translations, load approved media and build for the selected public URL. Repository code MUST run outside the server in an isolated offline worker without the server's credentials. The system MUST require a separately confirmed reviewed build before upload and record its commit.

#### Scenario: Preview before uploading
- **WHEN** an administrator chooses Build and review for an Astro destination
- **THEN** the administrator can inspect the resolved commit, file changes and a sandboxed page preview and download the complete site without uploading anything to hosting

#### Scenario: Publish after the selected branch moves
- **WHEN** the administrator confirms the current valid preview after the branch has advanced
- **THEN** the server rechecks the approved inputs and uploads the reviewed build without fetching a second commit

#### Scenario: A build becomes invalid
- **WHEN** another administrator tries to use the preview, the build has expired, a pinned input loses approval, or the destination settings change
- **THEN** confirmation fails before any file is uploaded

### Requirement: Website deployment progress
The initiating administrator SHALL be able to check the stage, elapsed time, applicable time limits and outcome of a build or a confirmed publication. Progress checks MUST NOT repeat a build or publication. The interface SHALL distinguish a lost status connection from a reported failure.

#### Scenario: An optional build host starts on demand
- **WHEN** a configured private build host needs to start
- **THEN** the administrator can follow bounded startup, installation, offline tests and build stages
- **AND** if the worker fails or times out the administrator sees the failed stage without repository logs

#### Scenario: Check an upload after a disconnection
- **WHEN** a browser reconnects with a known publication ID
- **THEN** the initiating administrator can resume checks for that publication without sending another upload
- **AND** the transfer counters cover only acknowledged writes against the planned uploads
- **AND** success requires a receipt even if all files have transferred

### Requirement: Incremental website uploads and recovery
The system SHALL compare the entire reviewed output with the acknowledged writes for the exact storage location. It SHALL show transfer size, reuse, retained assets and cache refresh paths before confirmation. It MUST NOT skip approval checks for unchanged files. An administrator MAY request a full upload for a single release after a restore.

#### Scenario: An article changes and a recording stays the same
- **WHEN** only an article changes after a successful upload
- **THEN** the server uploads the changed article and reuses the recording
- **AND** if path refresh is configured for directory indexes, CloudFront receives the affected page and its viewer aliases

#### Scenario: The build is unchanged
- **WHEN** a previously completed release matches the new output and there is no pending cache refresh
- **THEN** the server makes no hosting changes and keeps the previous receipt

#### Scenario: A cache refresh fails
- **WHEN** all writes succeeded but the cache refresh failed
- **THEN** the next review shows the outstanding refresh and reuses the acknowledged files

#### Scenario: An operator recovers the site
- **WHEN** the administrator requests a full upload after an external restore
- **THEN** the plan includes all files and requires a new confirmation while retaining the same restrictions on removal

#### Scenario: An asset leaves the release
- **WHEN** the new build no longer includes a fingerprinted asset
- **THEN** Mycelium retains the public object and records its path and retirement date separately from the active release
