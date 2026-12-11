# Streamdesk Lite

Streamdesk Lite runs the Dispatcharr fork in all-in-one mode with one uWSGI worker and one Celery execution slot by default. PostgreSQL, Redis, and Celery run inside the same container. This profile prioritizes lower baseline memory on a Raspberry Pi. Playlist refreshes, EPG imports, and DVR jobs still use the built-in worker.

## Install

```sh
git clone https://github.com/nithingowda/streamdesk.git
cd streamdesk
docker compose -f compose.lite.yaml up -d --build
```

Open `http://<raspberry-pi-ip>:9193`. Docker fetches [`nithingowda/Dispatcharr` main](https://github.com/nithingowda/Dispatcharr/tree/main) as its build context. A rebuild can pick up changes from that branch. If 9193 is in use, prefix the Compose command with `STREAMDESK_PORT=9194` or set that value in this checkout's `.env` for subsequent runs. Streamdesk Lite has its own Docker project and data volume. If you deployed the earlier Lite Compose file on this Docker host, the new file uses that same project and volume. The standalone Streamdesk and Streamdesk Lite both default to host port 9193, so set a different host port to run both. To migrate from Dispatcharr, use its Backup and Restore interface with a compatible backup. Back up DVR files separately if your Dispatcharr backup excludes them.

## First sign-in

On a fresh data volume, Streamdesk Lite creates the `admin` account with a random password and prints one line starting with `Streamdesk Lite initial login:`. Read it on the Docker host:

```sh
docker compose -f compose.lite.yaml logs streamdesk | grep -F 'Streamdesk Lite initial login:'
```

Existing admin accounts keep their passwords. The initial password remains visible to anyone who can read the container logs, so change it after signing in.

## Streaming and memory

- Select **Redirect** in **Settings → Streaming → Stream Settings** for direct playback when the player can reach the provider. Redirect takes playback traffic off the Pi. Select **Proxy** when the Pi needs to relay the stream. Check channel overrides for streams that need a different profile.
- Start with one Celery execution slot. Set `CELERY_MAX_WORKERS=2` in `.env` and rerun Compose if background imports or DVR regularly wait behind other jobs. Increase `UWSGI_WORKERS` if needed for concurrent web and proxy traffic.
- Compose caps container stdout and stderr logs at two 5 MB files. Dispatcharr manages its own logs and recordings in the data volume.
- Run `docker stats --no-stream` after startup and during a guide refresh or playback. Memory varies with the sources, clients, and recording workload.
