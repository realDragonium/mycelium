## Context

Uploads already accept MP4 and WebM, the content route answers Range requests so a player can seek, and the media offer already gives each item's content type. One renderer (`docgen/render.py`) turns a `media:` image into `<img>` for both the document view and the site export. Publishing to GitHub rewrites `](media:<id>)` to a relative path and commits the file.

## Decisions

### One placing syntax, rendered by content type

The writer keeps `![alt](media:<id>)` for everything. The placement gate, the audience checks, the freshness tracking and the read-back of published copies all key on that one form, and none of them cares whether the item moves.

A separate syntax for recordings (a directive, or an HTML `<video>` in the body) was rejected: it is a second thing to teach the writer and to gate, for no gain.

### The renderer is told which placed items are recordings

The renderer gets, next to the URL of each placed item, its content type, and emits `<video controls preload="metadata" src=…>` with the alt text as `aria-label` for `video/*`. `preload="metadata"` fetches the first frame and the duration, not the whole file. No `autoplay`, no `loop`.

Guessing from the URL was rejected: the content route's URL has no extension.

### Published Markdown links a recording instead of embedding it

A Markdown image whose target is an MP4 shows as broken wherever the Markdown is rendered. A plain link `[alt](<stem>-media/<id>-v<n>.mp4)` works everywhere, and a site built from the published Markdown can turn it into a player if it wants. An inline `<video>` element was rejected because Markdown renderers commonly strip it; whether GitHub's own view does is to be confirmed (task 3.3) but does not change this decision.

## Risks

- **Page security policy.** A page whose policy does not allow media from its own origin will not play the recording. Neither the web app nor the site export sets one today.
- **Large recordings in a site export.** The export copies each placed recording once. The upload size cap bounds a single item.
