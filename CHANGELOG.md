# Changelog

## 1.3.2

- Add the official Cartoon Clipper artwork to the desktop web app manifest, browser tab, and Apple touch icon.

## 1.3.1 — development

- Set new processing defaults to 90-second vertical master clips while retaining saved duration choices and shorter final clips.
- Made the Reel duration ceiling configurable from 60 to 90 seconds; existing queue segment plans and Meta session IDs stay unchanged when the setting changes.
- Upload a byte-identical queued copy of an already compatible single-segment master, preserving its audio and original file; render a separate compatible version only when needed.
- Keep automatic publication above Meta's documented 60-second limit blocked until one explicitly requested 90-second original or licensed Reel is confirmed published by Meta. A rejected trial stays in its existing session for review; changing back to 60 seconds affects only new discoveries.

## 1.3.0 — development

- Added explicit, persistent source authorization with exact file, episode, folder and explicitly enumerated series scopes; documented rights, expiration, source controls and revocation.
- Added signed source-to-clip provenance, nested watcher discovery, source-based queueing, Manual / Review First / Approved Sources modes and a default-off master switch.
- Added source management, queue filters, bulk actions, caption templates, source priority, trusted proxy checks, scheduling intervals and token test status to the dashboard.
- Only the configured original proxy peer may supply the HTTPS scheme for sensitive remote endpoints; forwarded client/host headers cannot establish proxy identity.
- Preserved existing Meta session IDs and conservative reconciliation. Unverified legacy clips remain manual, and migration turns automatic uploading off.

## 1.2.1

- Finalize completed Reel uploads before waiting for Meta processing; preserve the existing video ID and only mark publication when Meta confirms it.
- Hold existing uploaded sessions for explicit operator resumption, subject to distribution-rights approval. Do not retry uncertain finalization requests automatically.
- Restore the generic Page authorization error.

## 1.2.0 — 2026-10-29

- Added encrypted manual Facebook Page-token storage and connection testing for a verified Facebook Page without returning credentials through dashboard APIs.
- Added a persistent SQLite publishing queue and history under `/data/Config`, with restart-safe Meta upload state, Meta video/post IDs, progress, retry backoff, and duplicate prevention.
- Added automatic discovery of validated master clips while preserving existing per-episode output folders and original files.
- Added separate `/data/Output/Queue`, `/data/Output/Published`, and `/data/Output/Failed` publishing areas for derived Reel media only.
- Added chronological 4–60 second Reel segmentation so 120-second masters remain unchanged while their complete timeline can be published as compatible derived segments.
- Added explicit distribution-rights approval, automatic uploading (off by default), seven frequency choices, pause/resume, Publish Now, queue reordering, retry, and publishing history controls.
- Implemented Meta's Page Reels initialize, binary transfer, status, finish/publish, and final publication-confirmation workflow using configurable Graph API versioning.
- Added rate-limit, authorization, expiration, transient-error, and restart-recovery handling. A clip is not marked Published until Meta's status confirms publication.
- Added a standalone publisher process and mocked Meta tests covering authentication, encryption, ordering, duplicate prevention, scheduling, safeguards, retries, and recovery.

## 1.1.1 — 2026-10-28

- Corrected clip audio/video synchronization with normalized video timestamps and asynchronous audio resampling after accurate input seeking.
- Preserved intentional source audio offsets while handling silent inputs and recoverable damaged MP3 frames.
- Added persistent per-show trimming profiles with series-name matching, automatic/manual/disabled opening modes, automatic/manual-start/final-duration/disabled credit modes, and episode-specific overrides.
- Added an enabled ChalkZone sample profile that removes the manual `00:00`–`00:45` opening interval.
- Added dashboard review and approval controls for uncertain automatic opening or credit detection.
- Added strict manual-range validation while retaining separate chronological intervals and continuous part numbering across excluded footage.
- Added beginning, middle, and late-episode synchronization tests, intentional-offset coverage, damaged-MP3 coverage, and expanded manual-trim integration coverage.

## 1.1.0 — 2026-10-28

- Added configurable vertical rendering, defaulting to 1080x1920, with the source aspect ratio centered over an enlarged blurred background.
- Changed clip generation to accurate H.264/yuv420p re-encoding with AAC audio when present and silent-video support.
- Changed the new-installation clip-length default to 120 seconds while preserving explicit V1.0.0 saved values during migration.
- Added continuous chronological `Episode_Part_001.mp4` numbering across retained footage on either side of a removed opening theme.
- Hardened theme matching with a confidence threshold and corrected exclusion boundaries so detected theme footage is not retained.
- Corrected end-credit scan timestamps and added stricter timing validation.
- Added per-job staging, media validation, first-frame decode checks, and rollback-safe promotion so existing output remains untouched until replacements pass validation.
- Added dashboard controls for vertical rendering and output resolution.
- Added migration, resolution, dashboard, and synthetic video integration coverage.

## 1.0.0 — 2026-08-08

- Added opening-theme and ending-credit removal toggles.
- Added persistent processing defaults and per-upload job options.
- Added adjustable clip length.
- Added natural-order bulk episode naming with sequential season and episode numbers.
- Added dashboard theme-reference upload with automatic WAV normalization.
- Combined the dashboard, watcher, FFmpeg, NumPy, and SciPy into one Docker application.
- Added Docker Compose, Unraid template, application icons, health checks, and GHCR publishing workflow.
- Preserved compatibility scripts for the earlier host-side watcher installation.
