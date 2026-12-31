# Image-only updates and rollback

Use this runbook for one already-running Compose service. Get approval for the
target host, project, service, exact candidate pin, downtime window and rollback
plan before changing anything. The plan must say who can authorise a state
restore, which can discard writes made after the backup. Keep other deployments
out of the window and check for active streams, downloads and other work before
stopping the service.

The [deployment playbook](../setup-media-server.playbook.yaml) re-templates
configuration, including credential-bearing files and `.env`, with `config`.
Its `compose` tasks can recreate containers. For an image-only change, edit
only the selected `image:` in its effective live Compose source and the matching
repo pin. Do not run the playbook or initialisation, enable inactive services,
or change dependencies, settings, volumes or the host OS.

## 1. Identify the live service and verify the candidate

1. On the approved host, identify the Docker context/daemon and the running
   Compose project, service and single container. Confirm the project and
   service from the container's Compose labels. Find the exact Compose files
   (in order), project directory, environment inputs and profiles the deployment
   uses. Do not assume the checked-in template or a default project name matches
   production. Record the running container's configured image reference
   (`.Config.Image`), image ID (`.Image`), current repo pin, and actual persistent
   mounts. Check that the current pin and running reference agree and that the
   old pinned reference resolves locally to that image ID. Resolve unexplained
   drift before proceeding. Keep that image locally for rollback; do not prune.
2. [`check-image-updates.py`](../scripts/check-image-updates.py) lists candidate
   tags and checks the registry digest of the **current** tag. Select a
   publisher release from the service's configured channel. Check release
   notes for migrations, compatibility and downgrade limits. Compare the
   registry manifest with the Docker daemon's OS/architecture (not the client
   laptop's), any configured Compose `platform`, and the variant if relevant.
   Set `candidate_tag_ref` to the exact `repository:tag`:

   ```bash
   docker version --format '{{.Server.Os}}/{{.Server.Arch}}'
   docker buildx imagetools inspect "${candidate_tag_ref:?}"
   ```

   Take the top-level manifest or index digest, not an image ID or a child
   manifest digest. Confirm it supports the intended platform (for a single
   manifest, check the image config). Set `candidate_ref` to
   `repository:tag@sha256:<digest>`, inspect that pinned reference too, and set
   `platform` to the verified `os/arch[/variant]`. Stop if the release, digest
   or platform is unclear.
3. Keep main-stack pins in [`vars.yml`](../vars.yml), whose digest fields omit
   the `sha256:` prefix; [`compose.yaml.j2`](../compose.yaml.j2) adds it. If the
   approved target is the already-running optional dashboard, its literal pin
   is in [`compose.media-ops.yaml`](../compose.media-ops.yaml), not `vars.yml`.
   Check namespace dependencies before choosing this path. For example,
   qBittorrent shares Gluetun's network namespace; do not recreate Gluetun on
   the assumption qBittorrent will be unaffected. If a dependency or another
   service needs action, stop and get a broader plan approved.

## 2. Back up and recreate only the selected service

The examples use Bash and the confirmed live Docker context. Set `project`,
`project_dir`, `compose_file` and `service` from the live deployment. Use the
same Compose invocation and working directory throughout, including the exact
overrides and environment/profile options. If you cannot reproduce the live
project context, stop.

```bash
compose=(docker compose --project-name "${project:?}" --project-directory "${project_dir:?}" -f "${compose_file:?}")
docker image pull --platform "${platform:?}" "${candidate_ref:?}"
docker image inspect --format '{{.Id}} {{.Os}}/{{.Architecture}}' "${candidate_ref:?}"
```

1. Before downtime, confirm the pull succeeded on the intended platform and
   record its local image ID. Record the project's container IDs, baseline
   health, endpoint responses and app data for comparison. Keep a private copy
   of the pre-change Compose source. Prepare the matching repo pin change and
   compare the resolved configuration locally before and after editing the
   live `image:`. Only `services.<service>.image` may differ. Do not print or
   share the resolved configuration; it can contain secrets.
2. Stop only the chosen service:

   ```bash
   "${compose[@]}" stop "${service:?}"
   ```

   Confirm it stopped cleanly and take a private cold backup of its exact
   persistent app config/state, including databases and their sidecars (for
   SQLite, keep any WAL with the database). Preserve permissions and
   ownership, check the copy is readable and complete, and validate database
   integrity on a copy where applicable. Do not start the new image without
   a verified restore point. If backup verification fails before the candidate
   starts, restore the old reference before restarting.
3. Once the cold-backup check passes, recreate the selected service.
   `restart` alone does not apply an image change.

   ```bash
   "${compose[@]}" up -d --no-deps --no-build --pull never "${service:?}"
   ```

## 3. Read back health and app data

Use `docker compose ps` with the same project options to find the new container.
Confirm its configured reference matches the repo pin and its running image ID
matches the pre-pulled ID. Check health (where configured), recent startup logs,
and the service's local and, if exposed, published endpoint. Check the actual
app state against the baseline: for example, Jellyfin's existing libraries and
item counts, or qBittorrent's existing jobs and expected VPN egress. Confirm
other services were not recreated. An HTTP success or healthy container does
not prove app data survived. Treat a setup screen, missing state, or failed
checks as a rollback signal; do not initialise or retry with unrelated changes.

## 4. Roll back

Stop only the affected service. Restore the previous live `image:` and matching
repo pin. If the candidate may have migrated or changed persistent state, do
not start the old image on that state. Preserve the failed state privately if
possible, then restore the verified pre-update copy to the exact app mounts
while the service is stopped, under the approved restore plan. If you cannot
establish downgrade safety or restore the backup, leave the service stopped
and escalate. Recreate just that service with the same `up` command and verify
the old image ID, health, endpoints and app data. Retain the rollback image and
backups until cleanup is approved.