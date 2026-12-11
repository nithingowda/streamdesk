# Streamdesk

Self-hosted live IPTV management for Raspberry Pi and other Docker hosts, inspired by Dispatcharr. Streamdesk runs a single Python service with SQLite. Live playback sends HTTP redirects or relays streams without transcoding. FFmpeg runs only for DVR recordings.

For the full Dispatcharr app with PostgreSQL and Celery and a Valkey server, see the [full Dispatcharr deployment](STREAMDESK-LITE.md#full-dispatcharr-interface-with-valkey).

The [Streamdesk Lite guide](STREAMDESK-LITE.md) covers the standalone Compose deployment and how to switch from the earlier Dispatcharr-based deployment.

## Install with Docker Compose

```sh
git clone https://github.com/nithingowda/streamdesk.git
cd streamdesk
umask 077
printf 'STREAMDESK_ADMIN_PASSWORD=%s\n' "$(openssl rand -hex 16)" > .env
docker compose up -d --build
```

Open `http://<raspberry-pi-ip>:9193`. Sign in as `admin` using the password in `.env`. The password initializes the account on the first launch. The named Docker volume stores the database and recordings. Set `STREAMDESK_PORT` if 9193 is in use. Set `STREAMDESK_PUBLIC_URL` to the external origin if you use an HTTPS reverse proxy, or if you export feeds from an internal address.

## Workflow

**Dashboard** shows enabled channels, scheduled recordings, and, for administrators, active proxy connections and recent source status.

1. In **M3U & EPG Manager**, add a playlist URL and an XMLTV or XMLTV.gz URL. Edit or refresh individual sources, or set a periodic refresh interval in **Settings**. For an Xtream account, choose **Add Xtream Codes** and enter the server URL, username, and password. Streamdesk adds and refreshes both the live playlist and guide.
2. In **Channels**, search and filter by group, playback profile, or status, edit or add channels. Select channels and apply a bulk action to change their group, visibility, or stream profile. Enter an XMLTV ID manually or use **Match unmapped channels to EPG** to fill empty mappings when a channel name has one unambiguous XMLTV match. Assign a logo URL or choose a saved logo from **Logo Manager**. Refreshing a playlist adds new URLs and keeps channel edits. Deleting a source also deletes its imported channels.
3. Select **Proxy** or **Redirect** in **Settings**. Individual channels can override the default. Proxy relays HTTP streams, rewrites standard HLS playlist links and tries the backup URL when the primary connection fails to open. Redirect sends the player directly to the primary URL and can expose upstream credentials to the player.
4. Copy the **M3U playlist** and **XMLTV guide** links from **Channels** to your player. Each user has separate feed links and credentials for the live-only Xtream Codes endpoint. **Users** lets administrators add viewers and rotate feed tokens. Treat feed links as passwords.
5. Use **TV Guide → Record** to schedule a programme. **DVR** shows its status and offers downloads after completion. Streamdesk runs up to two simultaneous recordings and remuxes them to MPEG-TS without transcoding.
6. **Stats** shows active proxied connections and their bytes sent. Redirect playback goes directly to the provider, so Streamdesk cannot measure its bandwidth.
7. **Settings → Backup and restore** exports and imports Streamdesk configuration, users, channel data and the guide. Store the JSON securely. Recording files live under `/data/recordings` and can be backed up along with the full Docker volume. Stop Streamdesk before making or restoring a whole-volume copy.

## First release scope

Live M3U, XMLTV and Xtream Codes output, standard HLS and MPEG-TS proxying, HTTP redirect, one-time DVR, live proxy statistics, administrator and viewer accounts, logo URLs, and Streamdesk configuration backup are implemented. VOD is planned.

The first release has no HDHomeRun output, Dispatcharr backup import, DRM integration, recurring DVR rules, live stream sharing, or provider-specific catch-up handler. M3U export can carry a source's explicit catch-up URL for players and providers that support it. An imported playlist's vanished entries stay until you remove them. Backups with large guides are subject to a 48 MiB upload limit.

The service is intended for a trusted LAN or a private VPN. Place it behind HTTPS if you expose it through a reverse proxy. The Docker image is configured for ARM64 Raspberry Pi OS and standard x86-64 hosts via the multi-architecture Python base image.
