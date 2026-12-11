# Genealogy development stack

This directory is the simplified replacement for the experimental rollout
helpers. The stack and systemd unit are installed on beelink; the site is
available for preview behind HTTP Basic authentication as `genealogie-user`.
Dedicated backups run daily at 22:30. A separate copy is running on mac2016
and is synchronized by the daily 03:05 Apache mirror job.

The Compose stack uses its own MySQL data directory, WordPress files and
internal Docker network. It does not publish ports. The existing frontend
proxies `genealogie.mxtracks.info` to the isolated Apache container and
requires authentication. The dedicated WordPress configuration is mounted
read-only over the copied site's existing `wp-config.php`; it must point to
`genealogie-dedicated-mysql` and be readable by the Apache container.

The systemd unit starts the stack after the encrypted `/daten` mount and
production frontend are available. Containers use `restart: no` so Docker
does not independently start them before the mount is ready. `genealogie.sh`
attaches the existing frontend to the dedicated network; it does not change
the frontend's vhost or readiness marker. The frontend is consequently also
connected to the dedicated database network.

The installed stack files are under
`/usr/local/libexec/beelink-genealogie-stack`, separate from the existing
`/usr/local/libexec/beelink-genealogie` rollout helpers.

The Git checkout at `/home/hannes/git/genealogie-develop` is mounted read-only
into only the development container. Update it directly as `hannes` on beelink:

```bash
cd ~/git/genealogie-develop
git pull --ff-only
```

The checkout is a standalone repository, not a submodule. If dependencies or
PHP autoloaded classes change, refresh Composer's dependencies and autoloader.
The optional `genealogie-update` command performs the Git update and runs
Composer:

```bash
~/.local/bin/genealogie-update
```

A plain `git pull` changes the mounted files but does not refresh Composer's
autoload files. Updates are live, not atomic, and database changes made by the
plugin are not rolled back automatically. New runs of `backup.sh` include this
checkout, its Git metadata and the WordPress files; historical archives are not
changed.

`publish-beelink.sh` was used for the initial publication. It
changes only the genealogy frontend route, enables the existing Basic Auth
protection on both layers, and verifies it with the authenticated monitor
probe. It restores the blocked route on failure and retains the original
frontend configuration for inspection. It does not configure the admin link,
scheduled backups, monitoring or mirror. Run it with the three vhost renderer
modules from `monitoring/` alongside the script; it refuses to overwrite an
existing publication and is not a routine update command.

`backup.sh` is installed under `/usr/local/libexec/beelink-genealogie-backup`. It
stops the dedicated service, archives its database, WordPress files, dedicated
configuration and plugin checkout, verifies the archive and restarts the
service if it was running. It does not change the existing backup jobs. There
is currently no automatic retention for these archives. The backup fails before
archiving if it cannot leave the configured free-space reserve.
An earlier isolated test restored and restarted a synthetic MySQL 8.0 database
from an archive.
On 2026-12-09, `enable-backup.py --enable` verified a real dedicated archive:
it cold-started the archived MySQL data in an internal-only test network and
checked WordPress installation, the active plugin, uploads and login HTTP 200.
It then enabled `beelink-genealogie-backup.timer` for daily 22:30 backups.
The first scheduled run is 2026-12-10. Archive verification is recorded in
`RESTORE-VERIFIED.json`; restore rehearsal is performed during activation,
not on every scheduled backup. The runner records status in
`/var/lib/beelink-jobs/genealogie-backup.json` and emails backup failures.
Inspect the job with `journalctl -u beelink-genealogie-backup.service`.
Two manual archives of the real dedicated installation were created on
2026-12-09, and the service restarted after both. These do not replace the
existing scheduled backup until the dedicated backup and recovery transition
is complete.

## mac2016 mirror

The independent WordPress and MySQL containers use
`/Users/hannes/server/genealogie-mirror` and the existing Apache frontend at
`https://genealogie16.mxtracks.info:8443/wordpress/`. The source files and
database were copied online, not as one point-in-time snapshot. Independent
mirror edits are not synchronized back to beelink. `sync-mac2016-mirror.py`
refreshes this isolated copy; the older shared-container sync is not used.
The first refresh and automatic sync activation were completed on 2026-12-09;
the activation refresh finished at 22:56 CET.

The sync stages the live files (including the mounted plugin) and a transactional
dump of the dedicated source database before pausing only the mirror WordPress
container. It preserves the mirror's configuration, credentials, TLS and Basic
authentication, replaces the mirror database and rewrites production URLs.
Files and database are still copied online, not as one point-in-time snapshot.
Failed imports restore the previous mirror; an interrupted or failed rollback
retains `sync-recovery.json` and its work directory for manual recovery and
blocks further syncs. Successful syncs remove their temporary rollback data;
there is no automatic archive retention on mac2016. The last successful refresh
is recorded in `/Users/hannes/server/genealogie-mirror/sync-status.json`.

The mirror's active plugin is mounted read-only from the existing
`/Users/hannes/git/genealogical-tree` checkout on mac2016. This is independent
of the plugin files copied from beelink, so changing the local checkout also
changes the plugin used by `genealogie16`; the daily mirror sync does not reset
that selection. To select a version, run on mac2016 as `hannes`:

```bash
git -C ~/git/genealogical-tree status --short --branch
git -C ~/git/genealogical-tree fetch origin --tags
git -C ~/git/genealogical-tree switch --detach <tag-or-commit>
git -C ~/git/genealogical-tree submodule update --init --recursive --checkout
```

If that version changes Composer dependencies, refresh `vendor/` with Composer
in the checkout. Then recreate only the mirror WordPress container to reload
PHP and the selected plugin:

```bash
docker compose --project-directory ~/server/genealogie-mirror \
  -f ~/server/genealogie-mirror/compose.yml up -d --force-recreate wordpress
```

Use `git switch <branch>` to return to a branch. Keep any local edits; Git will
refuse a switch that would overwrite them. The mirror sync replaces its
database with a fresh source copy, so plugin-generated test data is not
persistent across a sync.

Install the sync helper as `/Users/hannes/bin/sync-genealogie-mirror.py` on
mac2016. To activate it after `dev16` and `www16` in the existing daily 03:05
beelink Apache mirror job, run `monitoring/enable-genealogie-mirror-sync.py`
as root directly on beelink. This verifies a real sync before enabling it and
updates only the genealogy integration in the installed controllers, preserving
the existing schedule and other jobs. Failures use the Apache job's existing
status, journal and email reporting. A full `beelink-jobs.py --install` preserves
the enabled marker. No additional wake delay or timer is introduced.

For LAN access, the client must resolve `genealogie16.mxtracks.info` to
`192.168.178.70`, as it does for `dev16`. Public DNS currently points to the
Fritz!Box rather than mac2016, and the active beelink DNS does not yet provide
the genealogy mirror override. A hosts entry applies only to the client on
which it is configured.

The `genealogie16` Let's Encrypt certificate is deployed and its daily
renewal distribution is enabled via beelink, like `dev16`. The restricted
certificate receiver on mac2016 accepts `genealogie16`. For initial activation,
`monitoring/enable-genealogie-mirror-certificate.py` validates the existing
Certbot lineage, deploys it and checks TLS and the Basic authentication barrier
before enabling renewal. It does not issue a new certificate if the lineages
are missing or expired.
