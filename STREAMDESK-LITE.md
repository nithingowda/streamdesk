# Streamdesk Lite

Streamdesk Lite runs the standalone Streamdesk server. Live playback uses one Python server process and SQLite. Proxy mode relays HTTP MPEG-TS and HLS streams and Redirect mode sends the player to the provider. Live playback needs no Redis, PostgreSQL, Celery, or FFmpeg. Scheduled DVR recordings start FFmpeg when needed.

## Install

For a fresh install:

```sh
git clone https://github.com/nithingowda/streamdesk.git
cd streamdesk
```

For an existing checkout, run `git pull --ff-only` from the repository.

Add `STREAMDESK_ADMIN_PASSWORD` to `.env` if it is missing. To generate an initial password while keeping the current entries:

```sh
if ! grep -qs '^STREAMDESK_ADMIN_PASSWORD=' .env; then
  umask 077
  password=$(openssl rand -hex 16) &&
    printf '\nSTREAMDESK_ADMIN_PASSWORD=%s\n' "$password" >> .env
fi

docker compose -f compose.lite.yaml up -d --build
```

Open `http://<raspberry-pi-ip>:9193` and sign in as `admin` using the password in `.env`. Streamdesk uses this password to initialize a fresh database. If 9193 is occupied, set `STREAMDESK_PORT=9194` in `.env`. For an HTTPS reverse proxy, set `STREAMDESK_PUBLIC_URL` to the external origin.

## Play live TV in TiviMate

1. In **M3U & EPG Manager**, add the provider's M3U playlist URL and, if available, its XMLTV guide. For one stream URL, add a channel under **Channels** and enter the URL there.
2. Under **Settings**, choose **Proxy** to relay playback through the Pi, or **Redirect** to send TiviMate to the provider. Check each channel's profile if it overrides the default.
3. In TiviMate, add the Streamdesk playlist using the M3U link under **Channels** or use the live-only Xtream Codes credentials from Streamdesk.

The standalone server supports standard unencrypted HLS and HTTP MPEG-TS. If you depend on Dispatcharr's DRM passthrough or other Dispatcharr-specific features, use the Dispatcharr deployment below.

## Switching from the Dispatcharr-based Lite deployment

The Lite command replaces the previous Lite container using the same Compose project name. Standalone Streamdesk starts with its own SQLite volume. The old Dispatcharr volume remains available for rollback. Add your live sources again in Streamdesk. Existing standalone users can continue using `docker compose up -d --build` with their current volume.

To return to the previous Dispatcharr-based Lite deployment using its existing volume:

```sh
docker compose -f compose.dispatcharr.yaml up -d --build
```

On a fresh Dispatcharr volume, retrieve the automatically generated admin password with `docker compose -f compose.dispatcharr.yaml logs streamdesk | grep -F 'Streamdesk Lite initial login:'`.

## Full Dispatcharr interface with Valkey

Use `compose.dispatcharr-valkey.yaml` to run the actual Dispatcharr fork with its own interface, PostgreSQL, and Celery. Valkey serves the cache, job queue, WebSockets, and live proxy using Dispatcharr's existing Redis-compatible client settings. The deployment runs no Redis server. Valkey still uses RAM for shared stream buffers and other temporary data.

From your Streamdesk checkout, run:

```sh
git pull --ff-only
if ! grep -qs '^STREAMDESK_DB_PASSWORD=' .env; then
  umask 077
  if password=$(openssl rand -hex 24); then
    printf '\nSTREAMDESK_DB_PASSWORD=%s\n' "$password" >> .env
  fi
fi

docker compose -f compose.dispatcharr-valkey.yaml build web
docker compose -f compose.dispatcharr-valkey.yaml up -d --no-build
```

Open `http://<raspberry-pi-ip>:9194` and follow Dispatcharr's initial setup from your local network. Set `STREAMDESK_DISPATCHARR_PORT` in `.env` to change the published port. The build uses the fork's `main` branch by default. Set `STREAMDESK_DISPATCHARR_REF` to pin a branch, tag, or commit.

The full deployment uses separate PostgreSQL and application data volumes. To bring across settings from a compatible Dispatcharr deployment, export a Dispatcharr backup and restore it through the full app's Backup and Restore interface. Copy DVR files separately if they are outside your backup. Keep the same database password in `.env` after the database has initialized.
