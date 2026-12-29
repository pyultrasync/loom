# Plane CE (pinned) — loom's work-state backbone

Pinned to **v1.4.0** (`APP_RELEASE` in `plane.env`). Compose file fetched verbatim from
`makeplane/plane@v1.4.0:deployments/cli/community/docker-compose.yml` — do not edit it;
all configuration goes through `plane.env` (copy `plane.env.example`, generate secrets).

```sh
colima start --cpu 4 --memory 5 --disk 40        # docker daemon (Intel Mac: qemu VM)
docker compose --env-file plane.env up -d        # first run: migrator seeds the DB
curl -fsS http://localhost:8091/                 # proxy up ⇒ HTML
```

First-time setup (human, once): open http://localhost:8091 → create the admin
account → workspace → Settings → API tokens → mint the token loom uses
(`PLANE_API_TOKEN` in loom's `.env`). Upgrades: bump `APP_RELEASE`, `docker compose
--env-file plane.env pull`, then `up -d` (migrator handles schema).
