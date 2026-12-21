## Why

A help site needs a release that includes its reviewed screenshots and recordings without putting those files in Git. Its operator should be able to change hosting from the web app. The existing GitHub delivery opens a pull request for one document, and the offline site download includes editorial reports that do not belong on a public site.

## What Changes

- Add administrator-managed site destinations to Documentation settings. Start empty. Support AWS S3 with optional CloudFront and operator-configured S3-compatible services.
- Offer two inputs. Render a public site from an external writing profile, or accept a trusted static build that references pinned media. Keep custom build code outside the server.
- Preview a release, confirm its exact content and destination, upload it, and keep a per-destination receipt. Leave existing GitHub delivery, offline exports and verified live publication reports independent.

## Impact

Requires the S3 extra and an authorized workload identity for uploads. Configuring a site creates no cloud resources. Existing installations have no deployment destination until an administrator adds one.

## Integrated builds

An optional Astro worker adds a third source alongside the built-in renderer
and the custom package. A website shares its build settings across one or
more independently publishable destinations. Administrators can inspect
the actual output for the chosen URL before confirming an upload.
