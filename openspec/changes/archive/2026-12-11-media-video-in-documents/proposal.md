## Why

A recording attached to a procedure or one of its steps is offered to the documentation writer like any screenshot and placed with image syntax. The document view and the site export then render it as an `<img>`, which a browser does not play, and the published Markdown links an MP4 as an image. So a how-to can carry a GIF but not a recording, and a GIF cannot be paused, sought or heard.

## What Changes

- A document places a recording the same way as an image: `![what it shows](media:med_<id>)`. The item's content type decides how it is rendered; there is no second syntax.
- The document view and the site export render a placed MP4 or WebM as a video player with controls, with the alt text as its label.
- Published Markdown links a placed recording as a plain link to the file committed beside it, instead of as an image.
- The writer's instructions and the reviewer's check say "image or recording" where they say "image" today. The offer already names each item's content type.

Not part of this change: poster images, subtitles or transcripts, transcoding, autoplay or looping, embedding recordings hosted elsewhere, and a player in GitHub's own Markdown view.

## Impact

- Documents that already place a recording start to play it in the document view and the site export; today they show a broken image.
- A published document that places a recording changes on its next publication: the image link becomes a plain link.
- The site export writes recordings into its media directory as it does images, so a site grows by the size of the recordings its pages place.
