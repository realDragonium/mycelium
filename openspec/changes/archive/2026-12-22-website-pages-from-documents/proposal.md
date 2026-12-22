## Why

A website built from a Git project needed a copy of every article and a list of exact revisions in that project. A one-sentence correction, already reviewed in the knowledge base, still took a commit before it could be published.

## What Changes

- Record a page path, search description and menu position per document, shared between its translations where they belong to the article rather than the language.
- When a website project carries no source pins, build it from the current revision of every document with a page path, and hand the project the media those documents place.
- List the documents a build leaves out because they have no page path.

## Impact

Projects with source pins build as before. A design-only project must turn the supplied documents into pages itself. Publishing still needs an administrator to review and confirm each build.
