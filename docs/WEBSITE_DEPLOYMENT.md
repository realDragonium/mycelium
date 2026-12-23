# Publish a documentation site

An administrator can publish directly from **Settings → Documentation →
Website deployments**. A new instance has no site destinations. Saving one
does not upload files. Each release needs a separate confirmation. GitHub
delivery, merging a pull request and automatic revisions never start a site
upload.

Start with **Add website** and a single destination. You can publish directly
to production. **Add destination to website** shares the writing profile,
builder and project settings while giving each destination its own URL,
storage, optional CDN and last upload record. Editing shared settings
updates every destination on that website. Destination names are unique
across the instance. You can publish to any destination in any order.

## Choose a site format

| Format | What to provide | What gets published |
| --- | --- | --- |
| **Astro** | Connected GitHub project, branch, tag or commit, with the design only or with source pins | An isolated build of that project for the chosen URL, with approved articles and media loaded automatically |
| **Mycelium website** | An external writing profile and optional title | All current reviewed articles in the profile, with Mycelium's layout, search, paths and approved media |
| **Built website ZIP** | A trusted static build prepared with the [packaging script](../scripts/package_docs_site.py) | Your own routes, theme, search, scripts and other static files, plus the originals Mycelium resolves from the media pins |

The form defaults to Astro when the worker is configured. Otherwise it
defaults to the built-in renderer. GitHub and Docker are optional for both
the built-in and ZIP formats. Use the ZIP for another framework or a project
that requires a custom installation step.
A native release uses `<template>/<slug>.html` addresses. Unlike the
[offline download](DOCUMENTATION_MODELS.md#download-as-a-website), it omits
authoring reports, evidence lists and generated concept pages. It stops
when a required document is ineligible instead of quietly dropping it.

All formats require a live external profile. A profile restricted to
specific GitHub destinations is excluded. Checked revisions must still be
current, reviewed for that audience and up to date with their sources and
translations. Referenced media must still be available, labelled for the
audience, confirmed after replacement and appropriate for the document
locale. A native release uses content hashes for public media filenames.

## Enable the optional Astro builder

1. Give the server a Docker CLI and access to a dedicated Linux Docker
   daemon. The server does not need Node, Bun or Astro. To add the CLI to a
   containerized Mycelium release, set `MYCELIUM_SERVER` to the image of
   that release and build the [optional layer](../docker/Dockerfile.astro-client).

   ```sh
   docker build --load --build-arg MYCELIUM_SERVER="$MYCELIUM_SERVER" \
     -t mycelium-with-builder:local - < docker/Dockerfile.astro-client
   ```

   Use [authenticated Docker access](https://docs.docker.com/engine/security/protect-access/)
   to a separate worker host. For mutual TLS set `DOCKER_HOST`,
   `DOCKER_TLS_VERIFY=1` and `DOCKER_CERT_PATH` on the Mycelium service.
   Protect these credentials as administrative access to the build host.
   Keep the production host's Docker socket out of the web container.
2. Build the [worker image](../docker/Dockerfile.astro) on the daemon used
   for builds. The server starts only a preloaded image.

   ```sh
   docker build --load -t mycelium-astro:local - < docker/Dockerfile.astro
   ```

   Set `MYCELIUM_ASTRO_IMAGE=mycelium-astro:local` on Mycelium and restart
   the service. Unset it to disable new builds. Each phase gets two CPUs,
   2 GiB of memory and a four-minute timeout. Allow temporary disk space
   on the server for the checkout, dependencies and static files.
3. [Connect the repository](GITHUB_APP.md) through Documentation delivery.
   The source must match an enabled GitHub App connection or a configured
   github.com documentation destination with a working token binding.
   The builder needs [Contents read access](https://docs.github.com/en/rest/repos/contents#download-a-repository-archive-zip).
   Use a trusted project and protect the branch. A commit SHA selects an
   exact version. The UI shows the resolved commit before publication.
4. Commit the Astro project and page templates. Let Mycelium supply the articles
   from their [website pages](#website-pages), or commit [source pins](#document-and-media-pins).
   Use a standalone root project with `package.json`, a text `bun.lock`,
   a build script and public npm dependencies. Ignore the pinned media,
   generated `dist/`, local caches and `.mycelium/`. Keep symlinks out of
   build inputs. The GitHub archive limit is 64 MiB compressed, 256 MiB
   expanded and 10,000 entries.
5. Read `process.env.SITE_URL` in the project configuration. For projects
   that import a named `site` constant instead, enter the path of its
   dedicated TypeScript file, e.g. `src/site.ts`, in **Site URL module**.
   Mycelium replaces that whole module in the temporary copy with a named
   `site` export set to the destination URL without the trailing slash.
   Use a file with no other exports. The original repository stays intact.
   A site served under a public subpath also needs matching base-path
   handling in its theme. The storage prefix alone does not provide it.

### Wake a dedicated EC2 worker on demand

Leave both settings unset for an always-on Docker host. To start a stopped
EC2 worker, set `MYCELIUM_ASTRO_EC2_INSTANCE_ID` and
`MYCELIUM_ASTRO_EC2_REGION` on the Mycelium server. Install the `s3` extra
for the AWS SDK and grant the server role only `ec2:StartInstances` on the
specific instance ARN for this feature. The worker needs no AWS credentials.

Use a stable private address for `DOCKER_HOST=tcp://worker.internal:2376`,
set `DOCKER_TLS_VERIFY=1` and point `DOCKER_CERT_PATH` at an absolute
directory containing `ca.pem`, `cert.pem` and `key.pem`. Leave `DOCKER_CONTEXT`
unset. Configure Docker to start at boot and keep the worker image on
persistent storage.

After checking the build inputs, Mycelium checks Docker over mutual TLS.
If the daemon is unavailable, Mycelium requests a start and waits up to
three minutes for Docker, retrying if the instance was still stopping.
The host must handle its own idle shutdown. Allow time between the install
and build containers, and keep the machine running during active jobs.

### Keep a custom website design

Select **Astro** and point the website at the project that builds your
current site. Mycelium runs the project's own build script. Keep the
theme, layout components, navigation, CSS, fonts, redirects and custom
MDX pages in that project. If it uses Starlight, keep the dependency and
any component overrides there. Plain Astro projects work too.

For example, a screenshot viewer can keep importing its image from
`src/assets/`. Give the media pin the same filename the viewer imports.
The worker puts the approved original there before Astro processes it.
Keep the viewer's markup, caption and placement in the page or component.
To change the design, update the project and choose **Build and review**
on the new commit. The static preview disables scripts. Use the downloaded
site to check interactive components such as search and media players.

### What the worker receives

Mycelium resolves the Git ref once, checks the selected translations and revisions,
and puts approved originals in `src/assets/`. Templates can read
`.mycelium/documents.json`, keyed by document ID. Each value contains
`title`, `body`, `locale`, `revision` and `document_type`. Keep private IDs
out of the rendered files. A template that uses committed MDX continues
to render that MDX. Mycelium checks the source pins but does not regenerate
custom pages or prove they match the reviewed text.

The installer sees dependency manifests with install scripts disabled. Limit
its outbound access to the npm registry on the worker host. The second
container runs `bun test --pass-with-no-tests` and `bun run build` with
[external networking disabled](https://docs.docker.com/engine/network/drivers/none/).
It gets the hydrated project, dependency files and public URL. Source records,
hidden files except the generated document snapshot, and server credentials
stay outside this container. No host directory is mounted. The worker must
emit static files in `dist/`, including a nonempty `index.html` and
byte-identical copies of pinned originals. The project and expanded site
each have a 256 MiB and 10,000-file limit. Compressed output excluding
original media must fit in 32 MiB.

## Connect storage

Provision a dedicated website bucket or prefix, serving configuration and
HTTPS domain separately. The app creates no hosting resources. Keep the
[private media store](DEPLOYMENT.md#media-bytes) in a different bucket.
Install the server's `s3` extra, for example `uv sync --extra s3` and
`uv run --extra s3 mycelium-http`. The published server image includes it.

- **AWS S3** uses the server's AWS SDK credential chain. On ECS grant the
  [task role](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/task-iam-roles.html)
  only the needed permissions. A GitHub Actions role that trusts GitHub's
  identity provider does not grant the server this access.
- **S3-compatible storage** uses a named connection. Set
  `MYCELIUM_SITE_CONNECTIONS` on the server to JSON like the following and
  provide the two named environment variables through your secret store.
  Only connection names appear in the UI. Use the service's HTTPS endpoint
  without a path. This adapter uses path-style requests.

```json
{
  "Object storage": {
    "endpoint": "https://objects.example.com",
    "access_key_env": "HELP_SITE_KEY_ID",
    "secret_key_env": "HELP_SITE_SECRET"
  }
}
```

Adding another destination to an existing connection needs no code or
server restart. Changing the server environment requires restarting the
service. Keep authentication on for network access. As elsewhere in the
app, an auth-off loopback server gives its caller the local administrator
role. Quarantine disables access checks, planning and publishing.

| Permission | Scope and purpose |
| --- | --- |
| `s3:ListBucket` | Website bucket, limited to the configured prefix if applicable. **Test access** lists at most one key. |
| `s3:PutObject` | Website keys under that prefix. The first upload includes the whole site. Subsequent uploads usually send only new and changed files. |
| `s3:DeleteObject` | Same prefix. Needed to retire previously uploaded mutable files. |
| `cloudfront:CreateInvalidation` | Optional, on the selected distribution. Use a dedicated distribution. By default a cache refresh covers `/*`. |

The probe does not exercise writes, deletes or CDN permissions. See
[AWS S3 policy actions](https://docs.aws.amazon.com/AmazonS3/latest/userguide/using-with-s3-policy-actions.html)
and [CloudFront actions](https://docs.aws.amazon.com/service-authorization/latest/reference/list_cloudfront.html).

## Configure and release

1. Choose **Add website**, give it a name and choose the writing profile
   and site format. Configure the repository for Astro. Enter a destination
   name, public HTTPS URL, provider, connection, bucket and region. An empty
   prefix writes at the bucket root. Use a relative prefix such as `help/en`
   without leading or trailing slashes to scope writes. Mycelium rejects
   overlapping prefixes in one bucket. Set up DNS and hosting separately.
2. On AWS optionally enter a CloudFront distribution ID. Save and use
   **Test access** to check the connection. Select the destination to publish.
   For a site at the bucket and domain root with direct paths and directory
   indexes, enable **Refresh changed CloudFront paths only when possible**.
   This covers [both viewer and rewritten paths](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/invalidation-specifying-objects.html)
   such as `/help`, `/help/` and `/help/index.html`. Leave it off for other
   rewrites or query string caching. Review the paths before publishing.
   The first upload, a full upload, a new distribution, recovery after a
   failed publish, changes to `404.html` or more than 100 affected URLs
   trigger a distribution-wide refresh.
3. For Astro, choose **Build and review**. Select pages from the static
   preview. It disables scripts, links, video playback and remote resources.
   **Download site ZIP** includes the full public site for local testing.
   Save the exact reviewed ZIP privately alongside the pre-release backup
   for [rollback cleanup](#withdraw-the-extra-files-of-a-rolled-back-release).
   Only the initiating admin can access the preview. Mycelium rechecks
   document and media approvals on preview and download. The preview expires
   after 30 minutes, on server restart or when a new build starts. One build
   runs at a time per instance. Stopping the wait leaves it running without
   publishing anything.

   For the built-in renderer choose **Review changes**. For a custom build,
   select its prepared ZIP first. The URL field does not rewrite a ZIP.

   Inspect the target, file counts and paths, especially removals. The
   comparison uses Mycelium's record of writes for the exact endpoint,
   bucket and prefix. It does not read the live site or detect other writers.
   On the first upload, files at matching paths can be overwritten and
   unrelated keys are left alone. Take a [backup](#back-up-and-restore-an-aws-site)
   before replacing an existing site.

   For later releases, compare **Upload** with **Complete site**. Mycelium
   checks all approved inputs and computes a SHA-256 for each output file.
   Only new paths and changed bytes need a transfer to hosting. An unchanged
   build leaves the last receipt intact and sends no writes or cache requests.
   A change limited to new fingerprinted assets also skips the cache refresh.
   A new distribution or pending cache refresh can require confirmation
   even when no files need uploading.
4. Choose **Confirm publish**. The server checks the settings, profile,
   revisions, media, content and previous upload again. A changed plan
   requires a new review. Astro uses the same server-held build, even if
   the branch moved. For a custom ZIP, the web app resends the same file.
   Allow enough time and upload size for that request at the proxy. The
   server then uploads to the destination in the background. Follow
   [progress](#follow-a-build-or-publication) until the receipt appears.
5. Check the public URLs, languages, redirects, missing-page behavior, search,
   assets and video seeking. An upload receipt records the actor, time,
   public URL, release digest, site size and actual transfer. It does not assert that
   the CDN has refreshed. With [website pages](#website-pages) and one
   destination for the profile, publishing has also
   [saved the live addresses](#live-addresses). Otherwise, once verified,
   [record the deployed revisions](DOCUMENTATION_MODELS.md#external-publication-reports)
   for the canonical production site. Keep previews out of those reports.

### Follow a build or publication

The selected destination shows the current stage, elapsed time, applicable
stage limit and age of the last response from Mycelium. A fresh response
shows that Mycelium can still report on the job. A stage can take several
minutes without producing new output.

- **Build and review** shows source and media checks, worker startup when
  needed, dependency installation, offline tests, the Astro build and final
  checks. Worker startup has a three-minute budget. Installation gets four
  minutes, then transfer, tests and build share another four-minute budget.
  An error identifies the stage that failed. A build never publishes.
- **Confirm publish** shows the files and bytes acknowledged by storage
  against the planned transfer. A large video counts when its upload
  completes. Unchanged files are excluded. Deletions, the cache refresh
  request and saving the receipt are separate steps. A full progress bar
  alone does not establish success.
- **Stop waiting** pauses status checks. Work continues on the server.
  Use **Resume status checks** in the same tab, including after a reload,
  to check that operation without resubmitting it. The browser warns about
  slow responses and pauses checks after a disconnect or 15 minutes.
  Keep the tab open if you plan to resume. Browser session storage holds
  the operation ID, destination, operation type and settings revision. The
  tab saves the ID before contacting Mycelium, so you can also check after
  losing the first response.
- A warning about **no new progress** means Mycelium still responds, but
  the stage or transfer counts have not changed. A connection warning means
  the current outcome is unknown. Check the original operation first.
- A restart or the 30-minute expiry after completion can make status
  unavailable. A new build replaces the previous preview. Mycelium keeps
  status for up to 32 recent publications. If publication status is lost,
  refresh destinations, check **Last uploaded** and review changes again.
  Some files may already have changed. A warning stays with a destination
  where writing began without a final receipt, even across a restart.

## Website pages

With website pages, the Git project holds the design and Mycelium decides
which articles the site shows. Writing or revising an article then needs no
commit. Leave out the `sources/` directory to use this mode. A project that
has one keeps using its [pins](#document-and-media-pins), so an older commit
still builds the way it did.

Open a document under **Documents** and fill in **Website page**, or have an
agent call `set_website_page`:

- **Page path** is the address without a leading slash or language, such as
  `account/sign-in`. Translations share it. An address belongs to one article.
- **Search description** is one line in the document's language.
- **Position** optionally orders the page within its menu section.

A path change moves every translation, and Mycelium adds no redirect for the
old address. Add one in the website project when people may have the link.
The review shows the old address next to the new one.

**Build and review** takes the current revision of every document of the
profile that has a page path. The build stops if one is unreviewed, out of
date or behind its translation source. The review lists documents without a
page path, which the build leaves out.

Page addresses, search descriptions and media captions are not part of a
document's own review. Check them in the preview before you confirm. If one
changes after the build, publishing stops and asks for a new build. A page
added since then waits for the next one.

`.mycelium/documents.json` then also holds `path`, `description`, `position`
and `media` for each document. `media` maps each media ID placed in the body
to its `asset`, a content-hashed file name in `src/assets/`, and the item's
`caption`. The project's build script turns these into pages. It must replace
every `media:` reference, because a private ID in the output stops the release.
An optional `/src/assets/guide-*` ignore rule keeps local copies out of Git.

### Live addresses

When a writing profile has one website destination, the review lists new,
changed and removed documents with their addresses, and counts documents whose
page only changed around the same text. **Confirm publish** then saves each
document's live URL and revision once the upload succeeds. It clears the
address of a document whose page the release took down. Nobody has to
[report them](DOCUMENTATION_MODELS.md#external-publication-reports).

Mycelium finds a document's page in the build at its page path, as
`<path>/index.html` or `<path>.html`. It looks in a folder named after the
locale (`nl-NL`, `nl-nl`) or its language (`nl`) first, and then in the root.
The page's `<html lang>` must match the document's language. The review names
documents without such a page and saves no address for them. If one is live
at another address, report it yourself.

If no file changed but addresses still need saving, **Confirm publish** saves
those without uploading anything.

With several destinations for one profile, such as a preview and a production
site, Mycelium cannot tell which address readers use. The review then lists
files only, and you report the live addresses of the production site yourself.
The same applies to projects with [pins](#document-and-media-pins), website
ZIPs and the built-in renderer.

## Document and media pins

Use pins when the project commits its own pages. Use a trusted checkout. Each `sources/**/*.json` entry containing `documents`
pins the reviewed document for each language. The following example illustrates
one entry. Substitute the actual values, including the SHA-256 of the
**stored, metadata-stripped** original. Add an entry in `media` for every
recording, every media placement in reviewed text and every image you want
to keep out of Git.

```json
{
  "documents": {
    "en-GB": {
      "id": "gdc_0123456789ab",
      "revision": 3,
      "media": [{
        "id": "med_0123456789ab",
        "version": 1,
        "asset": "export-en.mp4",
        "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
      }]
    }
  }
}
```

Ignore those asset paths in Git. For example, add `/src/assets/*.mp4` and
`/src/assets/*.webm` to the site's ignore file. Keep design assets tracked.
For already tracked media, review and verify the corresponding library bytes
before removing the paths from the Git index. This change leaves old commits
intact.

## Prepare a custom website ZIP

Skip this step for integrated Astro builds. Run the helper from a Mycelium
source checkout with Python 3.11 or newer. For a missing local file,
`hydrate` reads `MYCELIUM_TOKEN` from the environment, downloads the pinned
file to `src/assets/` and checks its SHA-256. It refuses to overwrite a
different local file. Use a read-only token and keep it out of build scripts.
A checkout with all matching assets already present needs no download.
Adapt the build commands to the trusted site.

```sh
# Start in the Mycelium checkout with MYCELIUM_TOKEN provided to this shell.
helper="$PWD/scripts/package_docs_site.py"
cd /path/to/help-site
python3 "$helper" hydrate --server https://knowledge.example.com
unset MYCELIUM_TOKEN
bun install --frozen-lockfile
bun test
bun run build
python3 "$helper" package --out ../help-release.zip
```

Choose a new ZIP path outside `dist/`. The helper removes byte-identical
pinned originals from the package and writes their output paths into a
private `site.json`. Preserve the original in the build alongside any image
derivatives. Keep the ZIP private. Mycelium verifies the pins and supplies
the original bytes at upload. Readers load static assets from the website
without credentials or a connection to Mycelium.

**Trust boundary.** Only package a reviewed build. The custom ZIP path never runs
repository scripts. It checks declared revisions and media, but
it cannot establish that arbitrary compiled HTML matches the reviewed text.
Inspect the actual output, including unpinned images, derivatives, JavaScript,
search data and custom pages. The ZIP limit is 32 MiB. The expanded release,
including resolved media, is limited to 256 MiB and 10,000 files.

## Failure and recovery

Use a single publisher per target. Disable any previous bucket sync before
cutover. The server uploads dependencies before pages and the home page last,
then removes obsolete mutable keys previously managed at this location.
`_astro/` and native content-hashed media are retained with a one-year cache
lifetime. Other files use five minutes. Give each new immutable asset a new
path. Check **Older assets kept for cached pages** in the release plan for
retired paths and dates. These are historical records. Mycelium does not
inspect the bucket or automatically delete those objects. Check active and
rollback releases before cleaning them up. If an asset returns to the site,
Mycelium sends it again.
Replacing or unlabelling an item in Mycelium does not revoke a public copy.
For urgent withdrawal, remove affected pages, originals and derivatives
from hosting and purge caches.

Updates happen in place. A failed operation can leave a partial release.
Review and retry after correcting the cause. The last successful receipt
is preserved. A retry reuses acknowledged writes, repeats uncertain changes
and requests any outstanding cache refresh. If only CloudFront failed, no
files need to be sent again. A process crash can leave new files outside
the recorded inventory. Inspect those keys separately.

After an external restore, manual storage changes or suspected drift, select
**Upload all files for this release** before reviewing the next publish.
This option includes unchanged files and is bound to the review. It does
not give Mycelium permission to clean up unknown keys.

Keep an independent snapshot of the last good **complete** site for
recovery. A thin ZIP cannot reliably
rebuild an older release after a document or media replacement. Instance
backups include the destination settings, omit provider secrets and exclude
the upload history so a restored instance does not inherit deletion authority.

## Back up and restore an AWS site

Use a private bucket with S3 Versioning and a lifecycle rule for previous
versions. Pick the retention period to suit your recovery window and costs.
When first enabling versioning, [AWS recommends waiting 15 minutes](https://docs.aws.amazon.com/AmazonS3/latest/userguide/manage-versioning-examples.html)
before writing or deleting objects. A lifecycle rule for previous versions
does not clean up retained assets that are still current objects.

Pause other writers. Run the [snapshot helper](../scripts/snapshot_docs_site.py)
from a trusted checkout with the `s3` extra installed. Use a separate operator
identity with `s3:ListBucket` and `s3:GetObject` on a dedicated website location.
Set `SITE` to the exact `s3://bucket` or `s3://bucket/prefix`, `REGION` to its
AWS region and `BACKUP` to a new ZIP path in private storage outside Git.

```sh
helper=scripts/snapshot_docs_site.py
python3 -I "$helper" backup "$SITE" --region "$REGION" --out "$BACKUP"
python3 -I "$helper" verify "$BACKUP"
python3 -I "$helper" restore "$BACKUP" --target "$SITE" --region "$REGION"
```

The last command is an **offline dry run**. Keep the printed archive SHA-256
separately. The ZIP is unencrypted and contains all current objects under
the prefix, their original HTTP headers and user metadata. Protect it like
the original data. It omits permissions, object history, tags and hosting
configuration.

For an actual rollback, pause publishing, verify that the contents are
still approved, compare the SHA-256 with the saved value and inspect the
dry run. With an operator authorized for `s3:PutObject`, repeat the final
command with `--confirm` followed by that exact archive SHA-256. It overwrites
the original keys in place, writing the home page last. Review keys added
since the snapshot separately, including any public pages or recordings
that now need removal. Refresh the CDN, verify the restored site, reconcile
publication reports and use the full upload option for the next release.

### Withdraw the extra files of a rolled-back release

Restoring earlier files can leave new URLs accessible. If you have the
full **Download site ZIP** from the release being withdrawn, set `RELEASE`
to its path. Run this offline dry run after restoring the snapshot.

```sh
python3 -I "$helper" cleanup "$BACKUP" --release "$RELEASE" --target "$SITE" --region "$REGION"
```

Inspect the eligible paths. To withdraw them, repeat with `--confirm`
and the **cleanup digest** from this dry run. This digest binds both
archives. The operator needs `s3:GetBucketVersioning`, `s3:ListBucket`,
`s3:GetObject` and `s3:DeleteObject`. Use a current boto3 with support for
[conditional deletes](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-deletes.html).
Cleanup requires enabled versioning and a matching restored home page.
It only targets release files absent from the previous snapshot, verifies
the current bytes and conditions each delete on the object's ETag.
It skips changed or missing objects and preserves historical versions.
Inspect any skipped paths and refresh the CDN after cleanup.
