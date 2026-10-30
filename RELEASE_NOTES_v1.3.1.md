# Cartoon Clipper v1.3.1 release notes (draft)

- New clip settings default to 90-second 9:16 H.264 masters with synchronized audio and shorter final parts. Saved clip settings remain unchanged.
- Compatible clips publish as one Reel copy without secondary segmentation. Existing queued segments and Meta Video IDs remain unchanged.
- Added persistent authorized-source rules, signed clip provenance, Manual / Review First / Approved Sources modes, captions, queue management, and scheduled publishing. Automatic uploading remains off by default.
- Publishing checks current source authorization before Meta requests and preserves uncertain upload sessions for review instead of creating duplicate uploads.
- Sensitive remote operations accept HTTPS forwarding only from configured trusted proxy peers. Page identity is now verified per installation rather than hardcoded.

## Upgrade

Back up the complete persistent `/data` tree with a consistent SQLite snapshot, retain the same mapping, review outstanding Meta sessions, and perform an image update during a maintenance window. Additive database migrations preserve queue rows, authorization records, Meta IDs, tokens, profiles, and history. Existing automatic uploading remains off after migration. Do not resume failed legacy sessions without review.

## Known limitations

Meta's 90-second API support is not established by synthetic tests. The Reel limit starts at 60 seconds and unattended 90-second publishing remains blocked until one authorized manual 90-second Reel is confirmed by Meta for the selected API version. The initial public image targets Linux AMD64. Container and Community Applications publication are pending approval and registry validation. Add the immutable GHCR digest to the final published release after the approved workflow completes.
