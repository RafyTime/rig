---
name: pr-media
description: Upload visual evidence (screenshots, recordings, GIFs, WebPs) for a pull request.
---

# PR Media

Upload visual evidence for public-repo pull requests to `RafyTime/pr-media` before embedding it in the PR body.

## Steps

1. Export each visual as `.webp` or `.gif` named `<repo>-<YYYYMMDD>-<slug>.<ext>`.
2. For public repos, upload the file to `RafyTime/pr-media` under release `YYYY-MM` with `gh release upload` (create the release and tag if missing).
3. Verify each download URL returns HTTP `200` with non-zero size before embedding `![alt](url)` in the PR body.
4. For private repos or failed uploads, keep text or local evidence in the PR body and state that media was not uploaded.

## Done when

Every visual embedded in a public-repo PR body resolves to a verified HTTP `200` non-zero download URL, or any omitted upload is explicitly noted in the PR body.
