# Cartoon Clipper

![Cartoon Clipper icon](Assets/cartoon-clipper.png)

Cartoon Clipper is a self-hosted video clipper for source media you own or are licensed to use. It creates consecutive vertical H.264 clips with the original picture centered over a blurred background. The dashboard manages trimming profiles, source authorization, a persistent publishing queue, and optional Facebook Page Reels publishing. No episodes, Page tokens, or other media are included.

## Features

- Default 90-second, 1080 × 1920 clips; configurable duration and even output dimensions; shorter final part.
- Accurate re-encoding with synchronized audio, silent-input support, chronological numbering, and output validation before replacement.
- Manual, automatic, or disabled opening and credit trims; per-show profiles, episode overrides, and review when detection is uncertain.
- Persistent source-to-clip provenance and source authorization with expiration, revocation, and documented distribution rights.
- Manual, Review First, and Approved Sources publishing modes; automatic uploading is off by default.
- Encrypted Facebook Page token, queue history, captions, rate-limit handling, and duplicate-safe Meta session recovery.
- An original application icon. Screenshots will be added after a public demo using synthetic media.

You are responsible for securing the necessary rights to distribute media you publish. The MIT source-code license does not license any third-party entertainment content.

## Docker Compose installation

Copy `deploy/docker-compose.example.yml` and `.env.example` into the same deployment directory. Rename `.env.example` to `.env`, set `CARTOON_CLIPPER_DATA` to a persistent directory with sufficient free space, change to that deployment directory, and run:

```bash
docker compose -f docker-compose.example.yml up -d
```

The example binds the dashboard to `127.0.0.1:1124` and uses one `/data` volume. Set `CARTOON_CLIPPER_BIND` to a suitable interface only when access is protected. New installations require the published `ghcr.io/tbritton0826/cartoon-clipper:1.3.2` image; the image is not available until the approved release workflow runs. To build locally for testing, use `docker build --build-arg APP_VERSION=1.3.1 -t cartoon-clipper:local .` and change the example image reference to `cartoon-clipper:local` in your own deployment copy.

The source repository's root `docker-compose.yml` is a private production configuration and is intentionally excluded from Git. It is not the public install example.

## Unraid Community Applications

After the repository and GHCR image are public and the template is accepted by Community Applications, search Apps for **Cartoon Clipper**. Choose a persistent host path for `/data` (default `/mnt/user/appdata/cartoon-clipper`) with enough space for originals, clips, and temporary rendering. The template uses bridge networking, port 1124, and no trusted proxy by default. It does not contain a Page token or turn on automatic publishing. The [template](templates/cartoon-clipper.xml) is prepared but not submitted yet.

## Persistent folders and first setup

The container creates `/data/Input`, `/data/Output`, `/data/Output/Queue`, `/data/Output/Published`, `/data/Output/Failed`, `/data/Processed`, `/data/Status`, `/data/Config`, and `/data/tmp`. Keep the full `/data` tree together: the database, token vault, provenance key, media, completion markers, and saved profiles refer to these paths. New files can be uploaded through the dashboard or placed in `Input`. Generated masters remain in per-episode `Output` folders; derived publishing copies go into the queue folders. `Config` contains sensitive credentials and databases. Restrict host access to it.

Open the dashboard, set clip length and vertical dimensions, and configure opening and credit trims. Automatic detection may require a reference theme WAV. Review uncertain matches before rendering. Manual ranges must stay within the episode and must not overlap incorrectly. The watcher scans new files inside `Input`; it does not accept symlink escapes. Clips retain signed provenance to the actual source.

## Authorized Sources and Facebook

In **Authorized Sources**, add an exact file, episode, or folder path relative to `Input`. Document the rights basis, who authorized use, and any expiration date. Folder authorization can include or exclude descendants. Enable automatic publishing for a source only if its rights cover that use. Existing media is never automatically authorized. Revoking or expiring authorization holds future publication requests.

In **Facebook Publishing**, paste a Page Access Token. For a new installation, enter a numeric Page ID or let the Page token resolve its identity through Meta's `/me` endpoint. The dashboard shows the verified Page name and ID. Replacing a token must keep the same Page when publishing history exists. The token is encrypted in `/data/Config/facebook-token.enc`; its separate key is `/data/Config/.facebook-token.key`. Neither is returned in API responses. The optional `CARTOON_CLIPPER_META_APP_ACCESS_TOKEN` enables expiration details; otherwise expiration may be unknown until Meta reports an authorization failure. Test the connection before publishing.

Manual mode requires individual approval. Review First presents authorized clips for review. Approved Sources can queue clips from sources that explicitly allow automatic publishing. The master **Automatic uploading** switch remains off until enabled, and the configured interval controls subsequent attempts. Each candidate is rechecked against current authorization before a Meta request. Queue controls include Publish Now, pause, reorder, bulk review, retry, and history. An uncertain Meta outcome retains its session ID for reconciliation; it is never blindly uploaded again.

## Reel duration compatibility

New master clips default to 90 seconds, but the publishing limit defaults to 60 seconds because Meta's published Page Reels documentation is inconsistent about 90-second API support. The queue creates separate, chronological compatible copies when needed; master files are unchanged. A compatible single clip can be copied intact to the queue without a second encode. Existing queue segments, Meta IDs, and publication history do not change when the setting changes.

To evaluate 90 seconds, keep Automatic uploading off. Use one original or licensed 90-second clip, confirm its signed source authorization and caption, set the dashboard Reel maximum to 90 seconds, and use Publish Now once. Wait for Meta to confirm publication and inspect the Page before enabling unattended 90-second publishing. If Meta rejects the request, inspect the saved Meta Video ID and Page status; select 60 seconds for future discoveries. Do not retry an uncertain session as a new upload. Clips shorter than Meta's four-second minimum stay as master clips but are not queued for Reels.

## Remote access and security

Publishing and source APIs require either the actual loopback TCP peer or HTTPS supplied by an explicitly trusted reverse proxy. For a remote deployment, place the dashboard behind an authenticated HTTPS proxy, restrict direct access to port 1124, set `CARTOON_CLIPPER_TRUST_PROXY=1`, and set `CARTOON_CLIPPER_TRUSTED_PROXY_CIDRS` to the exact CIDR addresses of that proxy's TCP peers. Do not trust a broad LAN range. Forward a single `X-Forwarded-Proto: https`. Client-supplied forwarding headers never prove proxy identity. Same-origin and CSRF checks remain active. Leave both proxy settings disabled/blank if no trusted proxy is in place. The public Compose example intentionally starts with loopback binding and proxy trust disabled.

## Backups, updates, and rollback

Back up the entire persistent `/data` tree, including `Config` and its SQLite WAL/SHM files, encrypted token and key, source authorization and provenance key, input originals, output, profiles, completion markers, and publishing history. Stop the application or use a consistent filesystem/database snapshot before copying an active SQLite database. Keep the backup private. Restore the same `/data` mapping before starting a replacement container.

GitHub holds source code; GitHub Actions validates and builds a release; GHCR holds the image. Unraid can detect a changed stable `latest` image and offer a Docker update. For a controlled deployment, pin a version tag or image digest. Optional Unraid update automation is user controlled and may interrupt active processing or publishing. Check the queue and wait for operations to finish before any update. Do not mount the Docker socket into Cartoon Clipper. Roll back by restoring the prior image tag and a compatible data snapshot if a migration needs reversal; preserve Meta session IDs and reconcile uncertain uploads before resuming. The current migrations are additive and default automation off.

## Troubleshooting and limitations

- A failed health check can mean the watcher is not running. Inspect container logs and `/data/watcher.log` without exposing credentials.
- If clips are not created, inspect `Status` and the dashboard review prompt; missing theme references or uncertain detection can hold processing.
- If Facebook connection fails, verify a Page Access Token, its Page identity, permissions, and HTTPS/proxy configuration. Meta app review and Page permissions vary by account.
- If a Reel is held, inspect its authorization, token state, duration limit, and Meta session status before retrying.
- ARM64 images are not published until the full app and FFmpeg integration are validated there. Initial image workflow targets AMD64.
- A successful connection or synthetic test cannot prove Meta will accept a 90-second Reel for every Page. Live confirmation requires the controlled licensed-media trial above.
- The GHCR image and Community Applications listing are pending public-release approval and validation.

See [CHANGELOG.md](CHANGELOG.md), [SECURITY.md](SECURITY.md), and [RELEASE_NOTES_v1.3.1.md](RELEASE_NOTES_v1.3.1.md).
