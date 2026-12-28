# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/), and this project adheres to
[Semantic Versioning](https://semver.org/).

## [1.8.227] - 2026-12-29

A way to put the agent back on a reinstalled server. The agent stays 2.84 and the helpers do not change.

### Servers

- The card of a server that reported before and is silent now has a "Reinstall the agent" button for administrators. It asks first, issues a new token and opens the install command. The server keeps its card, history and settings; an agent with the previous token can no longer connect. Before, the panel offered the command only until the first report.
- The same button is on servers that have no report yet after the panel was restored from a settings export.

### Installation

- The install window of a server that goes through a relay starts with that relay. It started with the direct path and took the server off the relay's list as soon as it opened.
- The install window no longer takes an agent download made before the command was issued, such as a self-update, for the new installation. It hid the state of the panel firewall for the server's address. With several backend workers (scale mode) the old download can still show up from time to time.
- A second click on the install command button while the first request is on its way no longer issues another token and breaks the command just shown.

## [1.8.226] - 2026-12-28

Fixes in alerts, in the rollback of a failed deploy and in the quickstart instructions. The agent stays 2.84 and the helpers do not change.

### Alerts

- A snooze of failed Kubernetes jobs or new open ports that is held past its end no longer hides a job that fails for the first time or another new port: the snooze ends and the alert comes. A held snooze of the whole server also ends for a new open port.
- Viewers without access to logs no longer see the pod's log line or probe answer in restart alerts, on the server card, in the alert history and its search. The exit reason stays visible.
- A temporary cert-manager port (`cm-acme-http-solver`) no longer raises the new open port alert at once. It is reported only if it stays open for more than an hour, with a note that the certificate issue seems stuck.

### Installation and operation

- A deploy whose new backend keeps crashing in scale mode is rolled back after about 40 seconds instead of about 12 minutes. The deploy no longer waits out the start period meant for long migrations.
- A rollback no longer puts the old code on a new database schema. A backend that does not answer is stopped before the migration number is read, so a migration that finishes at that moment is noticed and the rollback is refused with instructions.
- When a rollback in scale mode is refused or fails and leaves the scheduler not running, the deploy says that no alerts are sent and prints the command that starts it.
- The commands quickstart prints for going back to the previous release now stop the scheduler too in scale mode. It kept running and could write to the database while it was being restored.

## [1.8.225] - 2026-12-27

Fixes in the agent, the helpers, the panel, alerts, backups and installation. After updating the panel, update the agents to 2.84 and the helpers listed at the end; the panel update alone does not change the scripts on the nodes. Update the panel before the helpers. With several hundred thousand saved events the first start can take a minute or more: migration 0164 hides secrets in the texts saved earlier.

### Alerts

- After an outage of report intake the panel no longer calls servers down while their agents are still coming back. A server that really went down meanwhile is reported once, a few minutes later.
- While a server snooze is held by another problem, a repaired problem gets its recovery, containers, queues and restart loops included. If it breaks again, it is reported under the same rules as without a snooze. Trouble that comes and goes no longer ends the snooze while its alert is still open. New backup server and backup copy troubles and failed cluster jobs also end a held server snooze, even if the backup server or the cluster was not answering when the hold began.
- A held snooze of failed repository checks or of backup copies ends when one more repository or copy breaks.
- In the outages only mode a disk that is critical again after dropping below the critical line is reported under a held snooze just as without one.
- Alerts no longer go silent after the clock of the panel is set back.
- When a server stops being a backup server, its open repository alerts are closed without a recovery message. If the role returns, the repositories are judged afresh.
- A container that was down when Docker was removed no longer stays "down" on the server card.
- What is broken now shows when `units-setup` or `diskhealth-setup` has not updated its data for more than a day, and what to check on the server. No message is sent.
- An alert muted before it could be delivered is no longer lost: if the problem outlives the mute, it is reported. This also covers a higher level, a second item of the same kind, a down site and a new backup client.
- A chat that never got an alert no longer gets its recovery, including a chat added while the problem was open. If nobody who got the alert would get the recovery (the chat was replaced, the server moved to another group, the webhook address changed), it goes to the new place.
- A down site behind a silent server is not reported again after a restart of the panel.
- The restore check alert ends only when the dump it was about has been read again. If that dump can never be checked or is no longer taken, the alert is closed without a recovery message, with the reason in the history.
- A backup cleanup skipped because of an empty retention policy is no longer reported as working while the helper is silent.
- New warning: the GPU helper is installed and the server has an NVIDIA card, but no GPU data arrives. It closes when the helper is removed or the card is given to a virtual machine or another driver.
- A GPU heat alert waits for the card that was hot. If that card cannot be read for an hour while the server is reporting, the alert closes without saying it has cooled, and the next overheating is reported.
- An alert about a lost GPU closes after three days without GPU data, for example when the helper was removed. Before, it stayed open for good.
- A disk temperature alert no longer closes as recovered when the sensor of the hot disk stops answering. It waits up to three days, not counting the time the server or the panel was down. Needs agent 2.84.

### Panel and API

- A very large report no longer blocks the panel. Lists in a report now have a limit far above real servers, and the server card says which parts were cut. A cut part is not treated as removed or recovered.
- When many containers on one server fail at the same time, the panel stays responsive and alerts go out as usual.
- One server can no longer fill the database: its events, bans and OOM records have a limit, and web error details that arrive within a minute are added up. At the limit the oldest rows are removed and new ones are still written; active bans are always kept.
- Agent requests with too many values are rejected before they are read.
- Server graphs and the period report for a month open several times faster.
- Marks set by two people at the same time (known, fixed, muted) are all kept.
- Passwords and tokens are now hidden in container start errors, pod and Flux messages and helper errors. The update also cleans the ones already saved. With several hundred thousand saved events it can take a minute or more.
- Passwords in cron commands are now also removed from saved notifications and the action log; an alert that was open before the update stays the same alert.
- A viewer without access to logs still sees why a container failed, but not the command quoted in the error: on the server card, in the alert history and its search, the report, the timeline and private Telegram messages.
- Accepting several signs of tampering at the same time no longer loses some of them.
- Graphs of a node with thousands of network interfaces keep disks, temperatures and GPUs.
- Messages like "401 Unauthorized" and "Required value" stay readable next to words like token and password; a value quoted by a failed field check is hidden.
- In the scale mode a long database update no longer stops the new scheduler from starting. If a table is busy, the update waits, says in the log which one, and starts over by itself. What the running scheduler writes meanwhile is kept.
- The timeline line about events that were not recorded one by one is translated into English.

### Interface

- Saving the alert settings no longer erases group chats and escalation settings that someone else changed while the window was open. A chat removed in either place stays removed, and a group's own choice about copies to the main chat is kept.
- The alert threshold of one queue no longer resets a threshold set in another tab.
- A panel restart or a lost connection no longer shows the sign-in form. An open page stays, and a page that is loading says what is wrong, retries by itself and lets you sign out.
- English panel: the remaining items of "What is broken", the API refusals and the alert names in the rules and history are translated.
- English panel: pages with hundreds of servers no longer freeze for a second or more on every refresh.
- Failed saves of a snoozed expiry date and of the "I back up these databases myself" checkbox are now reported. A maintenance window says when the list of servers or monitors did not load.
- The home page no longer says there is nothing to fix while data is still loading.
- The backup time field shows the whole time with a 12-hour clock, and long names and versions from a node no longer stretch the page.
- When the weekly restore check could not verify a dump, the panel says so without blaming the lack of time.
- The panel's security policy now allows forms to be sent only to the panel itself.
- English panel: notes, alert rule texts and other text typed by people are shown and saved exactly as typed. Default alert texts are shown in English and stay unchanged in the settings until you edit them.
- English panel: places on the Services page and in mutes, worker failures, the traffic limit, stuck backup transfers, certificate warnings and the lines of the noise report are translated.
- English panel: "1 restart" instead of "1 restarts", and the same for other counts.
- English panel: GPU overheating, silent temperature sensors, stopped helper scripts, the reasons an agent did not update and why an alert was closed without a recovery message are translated.
- Testing a group chat that was removed elsewhere no longer sends anything, even when nothing was changed in the window: it says that the chat is gone. The test result stays with its chat when the list changes.
- If the panel does not answer when you log out, the sign-in page says that the session was not revoked on the server and how to revoke it.
- Damaged group chat or escalation settings no longer block saving the alert window.
- The noise report no longer cuts a line in the middle of brackets.
- API: `PUT /api/alerts` accepts `routes_was` and `escalation_was`, so that only your changes are applied to the stored settings.

### Agent 2.84

- A disk that hangs no longer stops the reports of the whole server: its temperature sensor is read separately, for no more than two seconds.
- Free space is checked before an update is downloaded. When there is not enough, the agent says so in the panel and updates as soon as there is room, instead of downloading the file over and over.
- Sites are checked from the node in parallel, up to eight at a time: one that does not answer no longer holds up the others.
- When a site is checked past the proxy, the backend is asked for the path the proxy would send (handle_path and uri strip_prefix in Caddy, proxy_pass with a path in nginx, exact locations included), after a redirect too.
- An infinite value in the metrics of an LLM server no longer stops the report.
- Data that took hours to collect is no longer shown as fresh.
- The reason why a pod failed is no longer lost when an alert is rechecked during a report.
- The size of the panel reply the agent reads is limited.

### Secrets in logs and commands

- The password in a MySQL address of Go programs (user:password@tcp(db:3306)/app) and values after secretKey:, accessKey: and privateKey: are hidden by the agent, the panel and the helpers. The agent also hides a password given to curl or wget, cookies, and passwords in escaped JSON. Migration 0163 cleans what is already saved.
- Messages such as "invalid cookie: name is empty" are no longer cut.
- A cookie in a curl header is hidden even without a name, and a semicolon, a pipe, an ampersand or an escaped quote inside quotes no longer leaves the rest of a curl command visible. Migration 0163 also clears it from saved cron mutes, and the mutes keep working.

### Backups

- A full disk no longer leaves the backup helpers with empty files: the env, the scripts, the units and the cron entries are replaced only when the new file is whole.
- Dump scripts and prune scripts that a full disk had cut short are brought back from the last whole copy with their settings. Paused dumps, a cleanup that is off and a retention set by hand stay as they are. Without a whole copy the panel says so.
- The logins of the backup server survive a full disk, and a client whose setup failed keeps its old password and goes on with its backups.
- Old Grafana dump scripts are recognized again, whatever the container is called, and get the fixes.
- A Redis dump no longer fills the disk of docker: a copy that would not fit is not begun.
- PostgreSQL databases whose names give the same file name are dumped side by side instead of failing the whole dump.
- Dumps dated in the future no longer push out the real ones.
- Setting a backup up with a list of paths keeps the directories of the enabled dumps in it.
- ClickHouse and RabbitMQ dumps say plainly that they hold the schema or the definitions only, without the data.
- Your own dump script behind a symbolic link is no longer reported as writable by others when only root can write to it.
- Backup passwords are accepted in Alpine.
- After a full disk a cleanup whose retention or on/off state is not known for certain waits for your confirmation instead of running with an older retention. The panel lists it with the steps to take.
- A damaged cleanup script is shown at once, in the same alert as a cleanup that does not run.
- A dump whose number of copies to keep is not known is reported and not rotated. Enabling it again from the panel works when its settings are still there.
- Setting a backup up again on a full disk no longer leaves the server with https and no certificate, or with a script that asks for a removed one.
- A PostgreSQL dump says which file is of which database also when the database properties cannot be read.
- When a client setup fails, the panel says what happened to its old password, also after the backup server changed its address or the client timed out.
- A new backup client can be added when the login file has no newline at its end.

### Installation and operation

- `ops/deploy.sh --rollback` goes back to the last deploy that changed the panel. A later run that was refused or failed to build no longer gets in the way, and it no longer replaces the `:prev` images. After a deploy that failed and went back by itself, `--rollback` changes nothing and tells which version runs; `--rollback-further` goes one version lower. When the images of the wanted version are already gone, both change nothing and tell how to deploy it.
- When an update changed the database schema, the command that `ops/deploy.sh` prints for going back by hand stops the panel first. A release that kept failing after its migrations could change the schema again between the steps, and the old version then did not start.
- `ops/deploy.sh` keeps scale mode as you switched it on or off in the running panel. It used to go by the frontend container, which Docker Compose does not recreate on such a switch, and silently put the old mode back.
- quickstart stops with an explanation when COMPOSE_PROJECT_NAME or COMPOSE_FILE is set in the environment and differs from .env. A COMPOSE_FILE from the environment used to be ignored silently.
- quickstart tells a registry that refused access (usually an old `docker login`) from one that did not answer, and neither is taken for a missing release any more.
- quickstart says so when Docker could not be installed, and removes the half-written database dump of an upgrade that was killed.
- The watchdog sends its alarm again when no channel confirmed it: three times in a row, then once an hour, and at once when the network was down. The recovery message follows such an alarm too. A redirect of the webhook now counts as an error.
- The guide for moving the panel waits for the final start of PostgreSQL before restoring and deletes the copies only after your check. The troubleshooting table explains how a container gets its name back after an upgrade that was cut off.
- Updated FastAPI, python-dotenv, Vite, the flag icons and the Go image that builds caddy.
- `ops/panel-pgdump.sh` reports every failure, also when the disk has become read-only or the disk with the log is full.
- quickstart updates caddy in the compose project it was started in. A caddy first started with COMPOSE_PROJECT_NAME in the environment does not get a second pair of containers.

Helpers to update on the nodes: backup-setup 0.64, backupserver-setup 0.49, cron-setup 0.11, logerr-setup 0.8, queues-setup 0.19, workers-setup 0.17.

## [1.8.224] - 2026-12-26

Fixes a false alert that 1.8.223 brought. After updating the panel, update backup-setup to 0.63 on the nodes: the panel update alone does not change the scripts there.

- backup-setup 0.63: the dumps of a script you edited by hand, or put in place yourself, are counted under any file name again. Version 0.62 looked only for the names it gives itself, so the panel reported "the dump is not updated" for a dump that was taken every night. The dumps themselves were not affected.
- Empty archives and archives with the roles only still do not count as a fresh dump, and neither do the dumps of another slot in a directory below.
- The weekly restore check reads such dumps too. One that is not a text dump of `pg_dump` or `mysqldump` is only read to its end. When every dump is a directory of its own, or the file is a text that does not start like a dump, the check says "not checked" instead of guessing.
- A file name that is not valid UTF-8 in the result of the restore check no longer makes the panel refuse the whole report of the node.

Nothing changes for the dump scripts made by the helper. The agent stays at 2.83.

## [1.8.223] - 2026-12-25

After updating the panel, update the agents to 2.83 and the helpers listed at the end. The panel update alone does not change scripts on the nodes.

Alerts
- A source that goes silent no longer closes its alerts. If the agent or a helper stops reporting backups, units, queues, RAID and so on, the alert is held. After three days without data it closes without a recovery message and the history says why. RAID, a read-only partition, a nearly full disk and a failed backup are never closed by time.
- New warning: the agent cannot see part of a server. You get one message per server that names what is not watched and which alerts are on hold; many such servers are put into one digest.
- After a long Telegram outage the last message now matches the real state. Alerts that used to be lost in such an outage are delivered, and one refused message no longer blocks the whole channel.
- What breaks under a held server snooze, or behind a gateway that was announced and then muted, is reported.
- Repeated messages about the same OOM, about containers that no longer exist and about a queue whose broker is silent are gone. A grouped site alert is repeated while any of its sites is down.
- One digest lists the nodes whose Kervax scripts fell behind.
- A container or queue that was fixed while its alert was muted or snoozed closes without a recovery message, as units and file systems already did.

Backups (backup-setup 0.62, backupserver-setup 0.48)
- The dump scripts are generated anew. An empty or unfinished dump is never published, and old dumps are removed only after a new one has been checked. A dump that would fill the disk is stopped, and the panel shows the reason.
- MySQL and MariaDB dumps include routines and events. A PostgreSQL dump can recreate its databases with their grants and settings. SQLite of k3s and k0s is copied.
- An update rebuilds the scripts made by earlier versions. Scripts edited by hand are left alone and listed; review them yourself.
- The restore check reads dumps to the end and tells apart a broken dump, a dump outside the backup and one that is newer than the backup.
- The backup server holds the cleanup of a repository whose snapshots have suspicious dates until you confirm it. Updating the rest-server image goes back to the previous image when the new one does not answer.
- You may get new warnings about dumps and paths that were not checked before.

Security
- Messages, log lines and probe answers of pods are masked before they are stored and sent. Migrations 0161 and 0162 also clean what is already in the database.
- Text and numbers from nodes and from external sites are cleaned before they are stored. One bad value no longer breaks a page or stops the processing of other servers; the server card names the fields that were dropped.
- quickstart: the allow-list could be bypassed over IPv6 when caddy is published on IPv6 and its docker network has no IPv6. Upgrading with ops/deploy.sh or ops/deploy-remote.sh does not close this on an installed panel behind your own caddy. Run quickstart.sh once, or edit .env: move the gateway address from KERVAX_PROXY_GATEWAY (leave it empty) to KERVAX_SHARED_GATEWAY and recreate the containers of the panel.

Panel
- Settings windows send only what you changed and no longer undo changes made elsewhere. Unsaved backup paths and schedules stay while the window is open.
- A failed load is shown as an error instead of an empty list. Silent nodes stay in the Services list.
- Dates, numbers and all problem texts follow the language of the panel. Windows fit a phone screen.
- The server list and report intake need fewer database queries on large installations.

Agent 2.83
- A hung command, a stuck process, a dead docker or a silent Kubernetes API no longer holds up the whole report. The agent says what it could not collect.
- An old ext4 shutdown line in the kernel log is no longer taken for the current mount.

Installation
- Running quickstart again keeps scale mode, your own compose files and .env. --allow-ips now works on an installed panel, and every address is checked before any change.
- quickstart and deploy stop before any change when caddy would refuse the settings of the panel, and call the panel ready only after it has answered over https.
- The panel needs an amd64 server; this is now checked before the first download.

Versions
- Python 3.15.3, Node 26.15.1, Go 1.27.5, nginx 1.31.11, caddy 2.11.9 with docker-proxy 2.13.1, restic 0.20.0, rest-server 0.15.0, socket-proxy 1.14.0. PostgreSQL stays at 18.7 with a rebuilt image, so the database container is recreated during the update.

Known limitations
- An alert that has not reached Telegram yet can be lost if its kind is muted and unmuted while the server is snoozed. Disk alerts are not affected.
- "GPU cooled down" can still arrive when the card dropped off the bus or its readings froze. A recovery of the repository cleanup can arrive when the backup server helper goes silent while the retention policy is empty.
- If the registry fails once while quickstart looks for the newest release, quickstart installs the previous one and says so in the middle of its output.
- Pulling a new rest-server image for longer than 90 seconds is shown in the panel as a timeout, although the update continues on the server.

Helpers to update: autoban 0.5, backup 0.62, backupserver 0.48, diskusage 0.10, gitlab 0.4, kube 0.18, mirror 0.8, sockfix 0.5, timesync 0.10, units 0.13.

## [1.8.222] - 2026-12-24

- Security: three root helpers on the nodes trusted names they had not chosen. Update queues-setup to 0.18, webserver-setup to 0.41 and dbstat-setup to 0.29 on every node; updating the panel alone does not change the helpers.
- queues-setup 0.18: a specially crafted name in Redis or a database could run a command as root on the node. This needs write access to that Redis or database. Such names are now only treated as data.
- webserver-setup 0.41: the web server configuration check could run a program of a local user as root. A web server that runs as an ordinary user is now checked as that user.
- queues-setup and dbstat-setup: a PostgreSQL database with a crafted name could lead the connection, with its password, to another server.
- Where setpriv is missing or too limited (for example the one of BusyBox), the configuration of a web server that runs as an ordinary user on the host is no longer checked. The same applies to caddy and haproxy in containers with Docker older than 20.10. No alert is raised because of that.
- workers-setup 0.16 receives the same handling of names.

## [1.8.221] - 2026-12-24

- Security: the panel now checks who is asking before it reads a request body. Before this, anyone who could reach the panel could keep it busy with a large request and no token, so pages, agent reports and alerts were delayed. It gave no access to data. Updating is recommended for every panel that is reachable from the internet.
- Agent requests without a valid server token are refused before their body is read. Requests without a sign-in may send up to 64 KB; larger bodies need a valid session or API token.
- The answer to a request with invalid fields lists at most 20 errors and no longer repeats the submitted values.
- A malformed report from a node is refused at the first bad item instead of being checked to the end.
- Sign-in fields have a maximum length: 255 characters for the user name and 1024 for the password.

## [1.8.220] - 2026-12-23

- New critical alert: a partition turned read-only. When a file system or the disk under it fails, the kernel stops writes: the server keeps answering, but databases and services on that partition stop. The alert names the partition, the device and what to do, and also comes in the "Outages only" mode. A root partition that is read-only although /etc/fstab mounts it read-write is reported too.
- Partitions mounted read-only on purpose (fstab, mount units, remounted by hand) do not raise the alert. The disk card marks read-only partitions, and shows "writes: unknown" with a reason where the agent cannot tell; that state never raises an alert.
- The alert closes only when the partition is writable again, or when you mark it fixed after unmounting it or mounting it read-only on purpose. If the partition is no longer mounted, the alert closes after 6 hours without a recovery message. A partition that is repaired and fails again is reported again, even while another one is still read-only. A single partition can be muted.
- What the alert does not see: partitions under 2 GiB, /home and /root, and a failed disk nothing has written to yet. An ext4 partition with the read-only feature (tune2fs) and a btrfs seed device can look like a failure.
- The disk card now describes the file system mounted on top when one is mounted over another, and shows partitions with a space in the mount path.
- A partition that used to be listed under a bind-mounted directory is now listed under the mount point of the file system itself. Its name in the disk card changes, and its history and mutes start over.
- The new alert needs agent 2.82. Older agents do not report this state, so nothing is alerted or closed for them.

## [1.8.219] - 2026-12-22

- Servers have a third alert mode, "Outages only". You are alerted only when the server is offline, a disk or its inodes reach the critical threshold, a drive or RAID fails, or the whole server runs out of memory. Everything else is shown grey in the panel.
- In this mode a disk alert closes when usage falls 3 points below the critical threshold, and a critical threshold of 0 counts as 95%. If the disk fills up again soon after that, you are alerted again after 30 minutes. Another disk that fills up is a separate alert.
- Changing the alert mode does not send old alerts at once and keeps recoveries of alerts that were already sent. If an alert was still waiting to be sent and the new mode cancelled it, its recovery is not sent either.
- API: servers have a new `alert_mode` field (`prod`, `dev`, `critical`). `is_dev` still works. Migration 0160 replaces the `is_dev` column; servers marked as development keep that mode.
- Security: ready-made commands in the "how to fix" cards no longer trust values reported by the node. Before changing anything as root they check the project, folder and files against the container's own labels and check who owns the paths; names, images, ports, units and versions that do not look valid are never put into a command. A compromised agent could previously prepare a command that ran its own code as root when an administrator pasted it. This covers Docker host access, software updates, the Docker socket proxy, databases, OS services, SSH and accounts.
- Undo in these cards is more reliable: every edit keeps its own copy, also when you had to edit the file by hand, repeating a step does not overwrite a good copy, and undo stops and shows the difference if the file was changed by something else. Data archives are kept per image version, and data is not restored until the compose file is back on the previous image.
- Turning off SSH keys of an account handles every key file sshd really reads, including `Match` blocks, leaves key files shared with other accounts alone, and says so when a working key file is left or logins from other addresses could not be checked. Adding a key no longer glues it to an unfinished last line.
- The cards show the actions of a long command first; the checks before them are folded, and Copy takes the whole script.
- Malformed fields in a node report no longer hide safety findings or close the Docker socket alert.
- Flux on large clusters: the five-minute check failed silently once the list of Flux objects exceeded 128 KB, so the panel saw Ready state only once an hour and could report a short failure as a long one. The list no longer has a size limit (kubeexpiry-setup 0.7).
- Flux installed without its optional image controllers is now watched: one missing resource type used to hide all Flux objects of the cluster. Failures that were never reported before may show up after the update.
- A failed read of the cluster no longer looks like a recovery. While the API server is away or still starting, the last known Flux state and the certificate and token dates found in secrets are kept. If Flux state cannot be read for over an hour, or the dates for over three hours, the check stays among the server's problems, without an alert.
- Dates from secrets that could not be read for three days are no longer shown, since the certificate may have been renewed; an open expiry alert is not closed because of that.
- An expired secret that nothing uses no longer raises an alert after a node reboot or an API server restart.
- The expiry date of a Flux token no longer disappears when GitLab or GitHub does not answer or refuses an expired token: it is kept until the token is replaced.
- Clusters with thousands of secrets: Helm release secrets are no longer read, which makes the hourly check several times faster.
- A Flux failure is now counted between actual snapshots, and a jump of the node's clock no longer shortens the wait. Where only hourly snapshots are available, three failed ones in a row are needed for an alert.
- The same size limit is removed from the web server, queue and database helpers on servers with many containers, domains or connections (webserver-setup 0.40, queues-setup 0.17, dbstat-setup 0.28).
- False Flux alerts stop only after the helper on the node is updated to kubeexpiry-setup 0.7; updating the panel alone is not enough.
- If you use compose.scale.yml, stop the scheduler container before upgrading: the previous version cannot work with the new database schema, and alerts are not evaluated until the new scheduler starts.

## [1.8.218] - 2026-12-22

- Cron jobs: each job now has its own mute key (the exact masked command); jobs that only looked alike after masking no longer share a mute, snooze or known issue, and the cron list no longer shows duplicate rows. Mutes saved in the old form still apply when exactly one job on the node matches them.
- cron-setup 0.10: commands that the secret mask turns into the same text are reported as separate jobs ("#2").
- Security: the secret mask (cron-setup 0.10, logerr-setup 0.7, queues-setup 0.16, workers-setup 0.15 and the panel) also hides `vault login <token>`, everything echo or printf pipes into `sudo -S`, the here-string of `sudo -S ... <<<`, the Digest `response=` in an Authorization header, and token-like `auth:` values.
- Security: failed Kubernetes Job alerts: the pod log and the error line now pass the secret mask before they reach chats and the alert history.
- Security: PHP-FPM slow/timeout/crash lines, unit journal lines and the pod log of failed Jobs are hidden from viewers without the "can read logs" permission (sections, alert history and its search), and personal Telegram alerts to such users no longer include node log lines.
- Migration 0159: stored server reports are re-cleaned with the current secret mask (including backup repository credentials), and saved cron mute keys are converted to the new exact form; keys saved by 1.8.217 lose secrets the older mask had left in them.
- Helper text size limits now apply per block, so one large block no longer empties the texts of the others.
- Known limitation: jobs whose commands mask to the same text are told apart by position (" #2"); when one of them is removed, its mute can move to the remaining one, and an ambiguous key saved before 0159 attaches to the job that is left.

## [1.8.217] - 2026-12-21

- Security: cron-setup 0.9, logerr-setup 0.6, queues-setup 0.15 and workers-setup 0.14 mask secrets on the node before cron commands, log error lines, failed job errors, worker logs and worker start errors reach the panel: URL credentials, secret query parameters, Bearer and Basic tokens and the whole Authorization header value, password, secret, token and key variables and config values, password flags and client options (mysql/mariadb -p, mongo and docker login -p, redis-cli -a, curl and wget -u, curl -b, Cookie headers, sshpass -p, zip -P, 7z -p, openssl pass: and -k, smbclient -U, lftp -u, ldapsearch -w, htpasswd -b), Slack and Discord webhooks, AWS access keys, private keys, GitHub, GitLab, Slack, OpenAI, Stripe and Telegram tokens and JWTs. Before, most of them were visible to every viewer of the server and in alert messages. The four helpers share one mask.
- Security: the panel applies the same mask when it receives reports from older helpers, including what their old mask left behind ("Authorization: *** <token>", the rest of a quoted password, the value after "=>"). It parses at most 600 characters per text, 500 texts per helper block and 200,000 characters per report; texts over the limit are emptied, while jobs, daemons and programs are kept, so their alerts still fire.
- Security: the failed jobs cache of queues-setup and the cron cache of cron-setup are masked and readable by root only.
- Security: accounts without "can read logs" no longer see failed job errors, worker start errors and the log or error line of log error, failed job and worker alerts - on the server page, in "what is broken", in mute status, in alert history (search included) and in the period report.
- Migration 0158 masks cron commands in cron mute and snooze keys, alert state, known issues and Telegram button undo data, and brings them to one form; the panel compares cron job keys in that form, so mutes, snoozes and known issues set before the update keep working with old and new helpers. Keys that become identical are merged, the later snooze wins. Alert history and messages already sent are not changed.
- Secrets that appeared in cron commands, log errors, failed job errors or worker logs before this release should be rotated.

## [1.8.216] - 2026-12-21

- Security: the "free up by hand" command for disk usage items is rebuilt by the panel from the item id and path using fixed templates, never taken from the node report; a container log is truncated by container id via docker inspect --type container, an oversized log via find without following symlinks, printing the file it emptied; paths with quotes, control, format, private-use or unassigned characters get no command.
- Security: docker socket fix and proxy upgrade commands now run as one root script that first checks the container's own compose labels (project, working dir, config files) against what the panel shows, then resolves the project path and checks it and every parent directory: owned by root or the project owner, never by the agent user, not world-writable, group-writable only for the owner's own group; otherwise it stops with a clear message and the offending path without changing anything. Backups are made with cp --remove-destination, a failed image line edit stops before pull and up, and any report value with a line break or invisible character gets no command at all.
- Security: a ready docker socket fix is offered only for /var/lib/kervax/sockfix/<project>.yml and a single compose file from the container labels, never under /etc, /usr, /boot or /root outside the project directory; proxy upgrade steps accept only a numeric line, plain image references (both the compose value and the running image) and plain files from the label list, relative compose v1 paths included; the sed replacement is escaped.
- Security: backup server cleanup names, proxy response-code addresses (IPv4 only), compose snippet names and GID, account and PostgreSQL library names no longer accept a trailing newline or other values that could add a line to a copied command; the proxy response-code snapshot is kept in the home directory instead of /tmp.
- Release workflow: images are scanned in a separate job without publishing rights or outputs; publish uses only the checksums, image IDs and artifact ID recorded by build and waits for the scan.

## [1.8.215] - 2026-12-20

Upgrade note: compose.yml and the images must come from the same release - the new compose.yml does not work with an older backend image. Docker Compose 2.23.1 or newer is required.

- Security: the panel's secrets (KERVAX_JWT_SECRET, KERVAX_ADMIN_PASSWORD, KERVAX_DB_PASSWORD, KERVAX_BACKUP_KEY) reach the containers as Compose secrets - files in /run/secrets - instead of environment variables, so `docker inspect`, including the Kervax agent on the panel host through its Docker socket proxy, no longer shows them. The values still come from .env. All four lines must be present in .env (KERVAX_BACKUP_KEY may be empty); quickstart and ops/deploy.sh add a missing empty KERVAX_BACKUP_KEY= in place, and stop before changing anything when one of the other three is missing. After changing a secret in .env run `docker compose up -d --force-recreate backend` (scale mode: backend scheduler).
- Any KERVAX_* setting can be read from a file named in KERVAX_<NAME>_FILE (Kubernetes, custom runners); the file wins over the variable. KERVAX_DB_PASSWORD (or its _FILE) becomes the password of KERVAX_DB_URL when the URL carries none of its own. Plain variables keep working.
- Security: quickstart no longer writes .env through sed substitution - a crafted --domain, --allow-ips or a forged public address answer could run commands as root. --domain and the addresses are validated; a domain kept from an existing .env is cleaned of quotes and CR and only warned about. quickstart prints the admin password only on the first install, not on every upgrade.
- quickstart and ops/deploy.sh stop with a clear message on Docker Compose older than 2.23.1; a deploy rolls the sources back like a failed build.
- Security: the backup repository name no longer follows the hostname the agent reports. The panel pins the repository to the server on first setup and reuses it on later setups; a node reporting another server's hostname gets a new repository instead of that server's password and history.
- Backup setup now creates a new repository by default; a name already taken on the backup server or pinned to another server becomes <name>-<id>. Attaching an existing repository is an explicit choice in the setup dialog (administrators without group restrictions only) and is recorded in the audit log. The dialog shows which repository the backup will use, and says so when a pinned repository is gone from the backup server and will be created anew. It no longer reports any HTTP 409 as "the server already has a backup".
- Servers whose backup was already set up keep their repository: migration 0157 pins the name the panel recorded at setup (confirmed by the agent's reported repository address), or the address of a backup set up outside the panel. A claim backed by the panel's own record wins over claims backed only by the agent's report; ambiguous claims, reported addresses that contradict the panel's record, repositories in the backup server's archive and names of other panel servers are not pinned and can be attached explicitly.
- Creating a repository needs agent 2.69+ and backupserver-setup 0.43+ on the backup server; the error says what to update. Re-running setup into a server's own repository works with older versions.
- Security: autoban (helper 0.4) believes the client address in X-Forwarded-For only from a proxy that adds it itself: an address nginx trusts (`set_real_ip_from`), an address listed in `/etc/kervax/autoban-proxies` on the node, or a container of this node (an address in the subnet of a Docker, Podman or CNI bridge on it, but not the bridge's own address). Behind docker-proxy, a forwarded port, a cloud load balancer in TCP mode, haproxy in tcp mode or sslh the header comes from the client, and a scanner could get any address banned. Caddy or Traefik in a container in front of nginx still get the real client banned. A container that passes TCP through without reading it cannot be told apart by its address: list it as `!<address>` in `/etc/kervax/autoban-proxies`. The panel says when headers are ignored and which container it trusts.
- Security: GRE tunnels (gre-setup 0.5) take addresses only from the configured pool and refuse ones that overlap the node's networks; routes wider than the pool are ignored and running tunnels are kept. relay-setup 0.6, mirror-setup 0.7 and gre-setup quote the panel URL in their applicability checks.
- Security: the agent config is root:kervax 0640 on new installs, and agent-watchdog 1.2 fixes the owner and mode on existing nodes. units-setup 0.12 masks more forms of secrets in unit journals, the panel watchdog keeps its token out of the process list, diskusage-setup 0.9 and timesync-setup 0.9 read requests without following links and without blocking.
- Kubernetes: kube-setup 0.17 keeps the admission policy on workload specs and allows the agent's own restart annotation, so "restart" from the panel works again.
- Kubernetes CronJob and own backup checks follow the schedule calendar: schedules with lists and ranges (`15,45`, `1-5`) no longer stop a server's alerts, and a missed run is reported after two scheduled runs and at least two usual intervals - a daily job still after 48 hours. Without the job's time zone an alert after a weekend or a night window may come up to half a day later rather than falsely.
- Alert mutes: only newly added keys are limited (4096 chars per key, 1000 keys, 256 KB per list), and a single request takes at most 10,000 keys; existing long cron mutes can be saved and removed again, and repeated keys are no longer stored.
- API: NUL bytes and out-of-range timestamps get 422 instead of 500; database errors on agent endpoints stay 500. DNS monitors apply the internal-name policy, the period report follows the panel's retention, location alerts recover when another proxy is down, search treats % and _ literally, and OS fix commands quote package names.
- Interface: copy-paste commands quote names reported by nodes, and the backup mirror hint uses the kervax_outdated group. Pages no longer go blank when the browser blocks site storage. The 2FA step has a way back to another login, Esc closes the settings menu, and switching the language keeps unsaved retention changes. nginx sends relative redirects and caches built assets as immutable with the same security headers.
- Updates: Python 3.15.3, NGINX 1.31.11, Node.js 26.15.0 for the build, a rebuilt PostgreSQL 18.7 image, caddy built with x/net 0.65.0 and compress 1.21.0, socket-proxy 1.14.0 (dockerproxy-setup 0.4 moves existing nodes to it), FastAPI 0.168.1, cryptography 51.0.1, httpx 0.29.0, uvicorn 0.58.0, Vite 8.4.4 and other Python and npm dependencies. A repeated quickstart run recognizes the caddy files of every earlier quickstart, so caddy installed by 1.8.142-1.8.210 gets the updated build too.

Database migration 0157 pins backup repositories. Helpers autoban-setup 0.4, gre-setup 0.5, relay-setup 0.6, mirror-setup 0.7, kube-setup 0.17, units-setup 0.12, diskusage-setup 0.9, timesync-setup 0.9, dockerproxy-setup 0.4 and agent-watchdog 1.2: roll them out to the nodes with the helpers playbook (`kervax_helpers.yml`); the panel lists nodes with older ones as outdated. The agent is unchanged (2.81).

## [1.8.214] - 2026-12-18

- Alerts: a server can keep only its infrastructure alerts for a while. "Service alerts muted" in the server card (1 hour, 1 day, 1 week or until turned back) silences alerts about what runs on the server: Kubernetes pods and jobs, Docker containers, HTTP 5xx and log errors, database health (long transactions, locks, connections), queues, php-fpm, application systemd units and stuck cron jobs. Alerts about the server itself keep coming: the server or agent going offline, CPU, memory and OOM, disks, network, time, Kubernetes nodes, backups, security and certificate expiry. Any alert kind not on the service list keeps alerting.
- Infrastructure units such as docker, containerd, kubelet, k3s, rke2, crio and sshd keep alerting under the mute. Problems that appeared before the mute still get their recovery message when they are fixed. When the mute ends, whatever is still broken is announced as usual. Site monitors are not affected.
- The home page shows servers with muted service alerts, who muted them and until when, with a button to turn the alerts back; their service problems leave the critical list and stay visible in the server card. Turning the mute on and off is recorded in the audit log.
- Telegram: service alerts about a server have a "service alerts for a day" button that mutes the server's service alerts for 24 hours, and a button to undo it, which brings back the previous mute if there was one. A longer mute is never shortened by the button. Buttons work for users who linked their Telegram account to the panel and can edit the server.

Database migration 0156 adds the server's service alert mute. The agent and helpers are unchanged.

## [1.8.213] - 2026-12-18

- Home: when a server is not reporting, the site monitors that wait for it are folded into the server's critical card instead of a card each. The card shows how many sites wait for the server and lists them in the details, its recheck covers them too, and the sites stay on the fleet map. A site is folded only when every silent server it depends on has its own critical card; if that card is muted or not visible, the site keeps its own card.

The agent, helpers and database migrations are unchanged.

## [1.8.212] - 2026-12-17

- Backups: Grafana running in Kubernetes is now found per workload. The agent 2.81 reports the image of Grafana pods, so two Grafana deployments on a node show up as two backup coverage findings, each with its own dump, instead of one "process on the host" finding that could not be dumped.
- Backups: only Grafana server images (`grafana`, `grafana-oss`, `grafana-enterprise`, including `bitnami/grafana`) count as a Grafana database. Loki, Promtail, Alloy, Tempo and other `grafana/*` images no longer produce a Grafana finding in Docker or Kubernetes, and a CronJob with such an image is no longer treated as a configured Grafana dump. Grafana pods are no longer tracked for memory leaks, like other database pods.

Signed agent 2.81. Helpers and database migrations are unchanged.

## [1.8.211] - 2026-12-17

- Security: quickstart and the install guide build the caddy proxy with Go 1.27.5 (CVE-2026-97044 and related issues in the Go standard library), `golang.org/x/net` 0.64.0 and `github.com/klauspost/compress` 1.20.2 (CVE-2026-116591). Existing installations pick this up by downloading the new quickstart and running it again, or by updating the caddy build in their compose file the same way.

The panel, the agent and database migrations are unchanged.

## [1.8.210] - 2026-12-17

- Database dumps from containers and Kubernetes pods read root passwords from `*_PASSWORD_FILE` when the image provides only a secret file, as Bitnami MariaDB charts do, and MySQL/MariaDB dumps use the root user configured by the image. Passwords are still read inside the container and never stored in generated scripts or passed on the host command line. Dump scripts set up before this release keep working as they are; enable the dump again to use the new password lookup.
- Grafana dumps take the database of the selected container or Kubernetes workload instead of the first `grafana.db` found on the node. Without a target, a node with several Grafana databases asks to choose one. A Grafana in Kubernetes is dumped from the node its pod runs on, from the data volume of its Grafana container, and the dump button is offered only for Grafana images (not Loki, Promtail, Alloy or Tempo). The database is looked up on every run and read read-only; if it is gone, the dump fails with "the Grafana database of this target was not found" instead of copying a stale file, and a database reached through a symbolic link out of the volume or a subPath leading out of it is refused. An old Grafana dump without a target no longer counts for a node with several Grafana instances.
- Own backup jobs that take HashiCorp Vault raft snapshots now cover the Vault finding. A file backup of a directory named vault (for example `restic backup /opt/vault`) stays a file backup and does not.
- An own backup job that does not name its database container now covers it when all the paths of the job (its script, working directory, `cd`, compose `-f`) lead into that container's Docker Compose project and the project has only one database of that engine; nested projects count for the innermost one. A script can also list its containers with `# kervax-backup-of: <container>`. Shared directories such as `/root` and jobs touching several projects are never matched, and a job bound to a compose project no longer covers the native database of the same engine.
- Sites: the "Sites" tile filters the list to monitors with problems also when all of them are marked as known; known problems are shown in that filter too, so the sites that are down can be found without scrolling the list.
- Home: problems can be closed right from the home page without opening the server. An access change has a "That was us" button, and problems that support "Fixed" (OOM, restarts, failed jobs, disk and the others the server card offers it for) have a "Fixed" button in the critical cards, in the details and as a quick button in the warnings list. "Fixed" closes the alert now and starts the count over; if the problem is still visible, the panel says so and keeps it.
- Security: the agent 2.80 is built with Go 1.27.5 (CVE-2026-97044, CVE-2026-97047, CVE-2026-97048, CVE-2026-97049, CVE-2026-97053 in the Go standard library), and the backend image installs the Debian shadow update (`login.defs`, `passwd` 1:4.17.5-0+deb13u1, CVE-2026-150246).

Agent helper backup-setup 0.61: roll it out to the nodes with the helpers playbook (`kervax_helpers.yml`); the panel lists nodes with 0.60 and older as outdated. Signed agent 2.80; database migrations are unchanged.

## [1.8.209] - 2026-12-15

- Sites page and monitor card: opening them no longer waits for DNS. To show which server a site depends on, the panel resolves the domains of monitors, and the request of the page waited up to 3 seconds for the resolver whenever a cached answer had expired. A domain that does not resolve is asked again every 5 minutes in each backend worker, so the Sites list, the monitor card and the dependency map regularly opened about 3 seconds slower. Page requests now use the cached addresses, also expired ones, and refresh them in the background for the next request; a domain already being refreshed is not asked twice, and a domain the worker has not resolved yet (right after a restart or for a new monitor) is waited for at most 0.5 seconds. The collector, which decides alerts, and retiring monitors of an application still wait for the resolver (at most 3 seconds), so their result does not depend on the cache of one worker.

## [1.8.208] - 2026-12-13

- API tokens: long-lived per-account tokens for scripts, CI and AI agents (Users -> API tokens, admin only). A token acts with its account's role, sections and groups; scope "read" refuses any change. Issuing needs the admin's current password and a 2FA code when 2FA is on; a token for another admin can only be issued by that admin, and promoting an account to admin revokes its tokens issued by others; lifetime 1-365 days (default 90), no tokens without expiry. Only a hash is stored, last use is shown, tokens are revoked by hand, on account deletion, and when an admin resets the account's password (also tokens the account issued). Sign-in and own account (except GET /api/auth/me, which names the token), accounts, tokens, the backup vault and restore credentials, backup setup, backup mirrors and backup server deployment, agent and ansible tokens, configuration export/restore and login protection are closed to tokens whatever the scope; the check uses the matched route handler, so other spellings of an id do not get around it. Monitor passwords, headers and URL credentials, location proxy credentials and the alert bot token and webhook are never returned to a token (also in answers to changes), "***" sent back means "keep the stored value", a token cannot change the Telegram API address or a location proxy, and moving a monitor or turning off its TLS check with a token clears its credentials. Changes made with a token are marked "via API token name#id" in the audit log, refusals are logged as api_token_denied (at most once per 10 minutes per token and route). /api/openapi.json is available after sign-in; see docs/api.md. Database migration 0155.

## [1.8.207] - 2026-12-13

- Autoban: the Telegram digest of bans ("Autoban in the last day: N addresses on M servers") is now off by default. These are scanners and need no action; alerts that do need it (your own address banned, autoban on but unable to ban, a ban not taking effect, a ban avalanche) still come at once. Panels where the digest setting was never saved stop sending it; a mode chosen and saved in "Autoban: allow list and digest" (once a day at 9 or once an hour) is kept. Switching the digest on starts from new bans: the ones collected while it was off are not sent, so the first digest no longer reports two days of bans as "in the last hour". "Do not send" is now the first choice in the list. An API request to `PUT /api/autoban/settings` without `digest` now sets it to off instead of daily.

## [1.8.206] - 2026-12-10

- Ansible enrollment (`POST /api/ansible/servers`) can put a new server behind GRE to the panel right away, for nodes whose provider's DPI freezes connections to the panel after ~16 KB: with `gre: true` and a public IPv4 in `agent_ip` the panel switches GRE on as the "Via GRE" path of the install window does, and the answer carries the GRE state. `GET /api/ansible/servers/{id}/gre` tells when the panel host has brought its side of the tunnel up and then returns the start of the install command and the panel's address inside the tunnel. The token switches GRE on only while fewer than `KERVAX_ANSIBLE_GRE_MAX` servers (100 by default) have it, and never to an address another server's tunnel already uses. A server the token did not enroll, or one outside its groups, is "not found" there.
- Ansible enrollment: `resume: true` continues an install that was cut off. If the server with that name was enrolled by the ansible token, is in the same group and its agent never reported, the panel issues it a new agent token (the old one stops working) and answers 200 instead of 409. Non-empty `agent_ip` and `agent_source_ips` replace the recorded ones, empty ones keep them; `gre: true` switches GRE on, `gre: false` leaves it as it is. Any other server keeps the usual 409 of a taken name, and the reason goes to the audit log (`ansible_resume_refused`). Servers that exist before this release do not count as enrolled by ansible. Database migration 0154.
- Agent installer: the agent download now really resumes. `curl --retry -C -` asked every retry for the range it started from and threw away what the failed attempt had received, so behind a DPI that freezes every connection after ~17 KB the file stayed at the same size through all ten retries (about 11 minutes) and the install failed. Each attempt is now a separate curl that continues from the current size; the installer gives up after 10 attempts in a row without progress.
- GRE: picking a free tunnel network takes one pass over the pool instead of comparing every candidate with every taken network.

## [1.8.205] - 2026-12-10

- Relay for agents: the relay node took the relay off itself while the panel was being updated. For up to half a minute after a deploy the panel answers agents 403 until it recognizes the new frontend address, and the relay sync read a 401 or 403 as "switched off in the panel": it stopped the proxy, removed its firewall rules, units and the helper, the relay port disappeared (a `listen_gone` alert) and the agents behind the relay lost the panel. Relay helper 0.5 keeps the relay through any failed request, a 401 or 403 included, never reads an error body as an answer and retries on the next minute; only an authorized answer with `enabled` set to false removes it, and an answer without a boolean `enabled` changes nothing. Roll out relay-setup 0.5 to the nodes with the relay (playbook `kervax_helpers.yml`): they show up in "Action needed" as outdated.
- backup-setup 0.60: on servers with systemd 237 or older (Ubuntu 18.04, CentOS 7) the weekly restore check stopped running with the helper from 1.8.168 on (backup-setup 0.53 to 0.59), and the panel reported that the restore had not been checked for 15 days while the nightly backups kept succeeding. This systemd prints the env files of a unit as `EnvironmentFile=` instead of `EnvironmentFiles=`, so the helper did not find the restic env of the backup unit and fell back to `/etc/systemd-resta.conf`, which on servers backed up before the panel is a notification script; the restic check after switching the backup to https ran with that file as well and failed. Both keys are read now, and a failed scan of the node's own backups no longer stops the per-minute refresh before the restore check. Update backup-setup to 0.60 with the helpers playbook (kervax_helpers.yml): the panel lists nodes with 0.59 and older as outdated.

## [1.8.204] - 2026-12-10

- Server edit window: when Save wrote the settings but the window stayed open (the note had been changed elsewhere and you kept it, the note could not be saved, or the relay or GRE switch was refused), a second Save compared the form with the server as it was when the window opened, or with the server list that is reloaded with a delay, and silently dropped an undo: unchecking "Skip Kervax updates" again, removing a mute added by the first Save, switching the relay or GRE off again. It now sends exactly the change from what was written. Settings already written no longer show as "Unsaved changes" with an active Save; after a refused relay or GRE switch only that switch (and GRE after a refused relay) stays unsaved, and undoing settings already written counts as a change.
- Server edit window: settings not touched in the window (relay, GRE, the connection address of a Windows server) are no longer sent back with their old values when they were changed elsewhere while the window was open.
- Server edit window: an emptied relay port is sent as the default port once, not again with every later Save.

## [1.8.203] - 2026-12-10

- Monitor and server edit windows: when Save wrote the settings but the note had been changed elsewhere and you kept it, "Settings saved. The note was changed elsewhere, your text was not saved." stayed in the window until it was closed, also after the note was then saved, kept or cancelled. It now goes away with the note draft, and the next Save shows its own error (settings refused, relay or GRE not switched, monitor not deleted) instead of the old message.
- Monitor edit window: settings already written while the window stays open for the note no longer show as "Unsaved changes" with an active Save.

## [1.8.202] - 2026-12-10

- Agent installer: `install.sh` stopped by a signal (the timeout of an ansible role, Ctrl-C, a dropped SSH session, a closed pipe) no longer leaves its temporary files in the node's `/tmp` (the CA check, the agent manifest, a setup helper) or the download directory, and exits with 128 + the signal. A setup helper running at that moment is stopped as well: it runs under `timeout` in a process group of its own, so the signal never reached it and it kept running for up to 3 minutes after the installer was gone. SIGKILL can still leave the files.

## [1.8.201] - 2026-12-09

- Notes on servers and monitors: two admins or two tabs editing the same note no longer silently overwrite each other. `PUT /api/servers/{id}/note` and `PUT /api/checks/{id}/note` take an optional `expected_note_at`, the `note_at` the client saw when it opened the editor (`null`: there was no note); the panel writes only if the note is still the same (a single conditional UPDATE on PostgreSQL and SQLite) and otherwise answers 409 with the current note, its author and time, writing nothing. If the note already holds the text being saved, the answer is 200 without a write. Clients without the field save unconditionally as before.
- Note editor: if the note was changed elsewhere meanwhile, the draft stays and the card shows the current note with a choice: keep it, or overwrite it with your text. Saving the note together with the settings checks it against the note returned by the settings save, so a change made in between is not lost either. A note conflict is an expected refusal: it is not recorded in Panel errors and is not kept among the recent failed requests sent with Report a problem.
- The Telegram Bot API address (a custom server from the alert settings or KERVAX_ALERT_TELEGRAM_API, api.telegram.org by default) is checked and pinned on every request, like the alert webhook: alerts, message edits, the bot, chat linking and the channel self-check all go one way, so a name that changes its DNS answer later can no longer take a request with the bot token to cloud metadata, link-local, multicast or unspecified addresses. A custom Bot API server on an internal address keeps working; with a proxy in the panel environment the request goes through it as before and the name is checked once per batch by the panel DNS. Such an address is reported in words, in English in the English panel.
- Alert delivery with several addresses (AAAA and A records): a dead address costs at most one second once, the families alternate and the address that worked goes first, so a broken IPv6 route no longer delays every alert or bot call by the whole connect timeout. Telegram messages of one batch reuse one pinned connection per address; the webhook opens a connection per message, as before.
- The heartbeat no longer passes the host watchdog a webhook or Telegram API address that leads to cloud metadata or link-local: it is written empty, like an unsafe value.
- A NO_PROXY entry with an IPv6 address in brackets ([2001:db8::1], [2001:db8::1]:8080, [fe80::1%eth0]) no longer breaks every HTTP client of the panel that reads the environment, so alerts, the bot and feeds are sent again: it is read as the bare address (with a port, for that port only). An entry httpx cannot read at all, such as an IPv6 subnet, is skipped. Each changed or skipped entry is logged once.
- 5xx alert on Kubernetes: the full text in the alert history names the failing pod with the sites of its cluster routes too ("shop-prod/web-7d9f8b6c5d-x2kqz (shop.example.test, www.shop.example.test) - 41"), chosen exactly as in the short alert. Only the head of a reported route host list is read.
- 5xx alert: a backend that closed the connection reads "closed the connection without a response" in full in "what was noisy" with its count, also for alerts already in the history, so a cause behind every error is no longer shown as a minority note.
- The English panel shows Telegram refusals with a hint (chat not found, bot blocked or removed, no rights to post, a group upgraded to a supergroup, a wrong token) and "no description" in English in the Test result, the chat check and the group chat failure in the alert settings; the group chat failure was not translated at all before.
- The English panel shows the 5xx alert in English: the full text and the recovery in the alert history, its line in "what was noisy", the cause in "What is broken" and every nginx upstream failure kind.
- Agent install command: the downloaded installer and the panel CA root no longer stay in the node's `/tmp`. The command removes them when it exits, also when it is stopped by a signal (`timeout`, Ctrl-C, a dropped SSH session with or without a terminal), and a stopped install exits non-zero (129/130/141/143; GNU `timeout` still returns 124). The installer now runs as a child of the command, so `/api/agent/install.sh` stays in the command line while the agent installs and its exit code reaches the caller. This covers the command's own two files; SIGKILL can still leave them.
- Ansible: a token with the right to enroll servers can be limited to chosen server groups (Menu - Ansible - Token, `enroll_groups` in `POST /api/settings/ansible`). Enrolling a server without a group, into another group or into a new group not on the list gets 403 before the token is marked used; names match exactly. Tokens issued without the list, including existing ones, still enroll into any group. A refused enroll is written to the audit log (once a minute per address and group); the Permissions line and the audit entry of the token show the groups. Reissuing a limited token keeps its groups selected and warns before lifting the limit, and a damaged token record shows as such instead of "any group". Rolling the panel back to 1.8.200 drops the group limit from such tokens: reissue them after a rollback.

## [1.8.200] - 2026-12-09

- 5xx alert on Kubernetes: a failing pod is named with its sites from the cluster's routes. Agent 2.79 reports the hosts of HTTPRoute (Gateway API) and Ingress rules per backend service (`kube.route_hosts`, at most three hosts and their count per service), and the short alert reads "web (shop.example.test, www.shop.example.test): 500". Without a route of its own the pod takes the sites of its namespace only when exactly one service there is routed; ingress and gateway controllers never do. Otherwise, and with older agents, the pod keeps its namespace ("shop-prod/web: 500") instead of a bare "web".
- Ansible: the panel's Ansible token can be issued with the right to enroll servers (off by default; Menu - Ansible - Token). `POST /api/ansible/servers` creates a server like the Add server window and returns the agent token, the install command and `install_cmd_env`, the same command that takes the token from the `KERVAX_TOKEN` environment variable instead of the command line. The audit log records the client address and the agent address; reissuing a token without the box drops the right, and the confirmation says so. A token without the right still only lists nodes and gets 403 on enrollment.
- Backend image: the Debian glibc security update (libc6 and libc-bin 2.41-12+deb13u6) is installed at build time.
- Server settings: a name made only of spaces is rejected. A new agent address must be a single usable IP: loopback, link-local, broadcast, multicast, unspecified addresses and zone ids are rejected, and an IPv4-mapped IPv6 address is stored as IPv4. A server whose existing address is left unchanged still saves.

## [1.8.199] - 2026-12-09

- 5xx alert: the short message names the failing site, e.g. "web (ads.example.test): 500" instead of "web: 500": sites from the per-host 5xx split of that log first (the one with the most errors first), otherwise from the log label, at most two plus "+N"; logs without a vhost and multi-site ingress controller labels read as before. Alert history names the full log label too.

## [1.8.198] - 2026-12-08

- Scheduler: a second scheduler instance on the same database now waits for an instance lock instead of duplicating alerts, digests, the bot and auto backups (PostgreSQL: session advisory lock on a dedicated connection with server-side keepalives, PostgreSQL 13 supported; SQLite: file lock). The lock is released when the process dies.
- Scheduler on SQLite: if the instance lock cannot be taken (no locks on the filesystem, too many open files), the scheduler keeps working without it and tries again on every check; only the changes are logged, and it stops and waits if another instance took the lock meanwhile.
- Scheduler: an instance that loses the lock (database restart) stops its bot, pulse and the rest of the tick and waits for the lock again.
- Scheduler: background stage tasks (port scans, liveness baseline, tamper scans, GitLab releases, vulnerability feeds, WordPress checksums) are cancelled and awaited on shutdown before the database pool closes.
- Server alerts: notifications are posted after the server-alert advisory lock is released, so the lock connection no longer sits idle in transaction during network sends; fires and recoveries of a tick are still sent in separate passes, in order.
- GitLab alert: a container that was not asked (at its memory limit or paused) freezes only its own part of an open alert at level 1 and respects its mute, while an instance the autoupgrade marked as broken is not frozen and its cause is still reported; changes and the recovery of other GitLab instances on the same node arrive as usual.
- Prune: a leftover in the notification queue now also schedules the next prune within minutes instead of an hour.
- The alert webhook and the Telegram API address cannot point to cloud metadata, link-local, multicast or unspecified (0.0.0.0, ::) addresses: such a value is refused on save, and the webhook address is checked again and pinned on every send, so a name that changes its DNS answer later cannot send an alert there. Internal addresses set by the admin keep working; with a proxy in the panel environment the name is checked by the panel DNS before sending.
- The alert webhook goes through the proxy from the panel environment exactly when the panel's other HTTP requests do (NO_PROXY is read the httpx way): with NO_PROXY=.example.test a webhook on example.test goes to the proxy again instead of failing on a direct connection, and a NO_PROXY entry with a scheme or a port sends it directly with the address pinned.
- A redirect or any other non-2xx answer from the webhook or the Telegram Bot API is reported as "HTTP <code>" without the request URL, so the webhook secret path or the bot token no longer shows up in the alert settings, the Test result or the log.
- The pinned webhook connection waits for DNS as long as for the connection (4 s instead of 2 s), moves on to the next address when one times out (an AAAA record without an IPv6 route no longer breaks delivery), and says in words when the name stops resolving or turns internal in the middle of a batch.
- A local NAT64 address (64:ff9b:1::/48) no longer gives a false FORBIDDEN because of multicast and 0.0.0.0 read out of a public IPv4 or the operator subnet under another prefix layout; an address that reads as metadata or link-local under any layout is still refused.
- An agent report with a hostname that is not a string (a number, null, a list) is rejected with 422 like any other text field instead of being accepted with an empty name; a malformed hostname string is still ignored without losing the report.
- The English panel shows the backup coverage findings, the reasons a dump is broken (memory, paused container, failed run) and the backup_dump alert reason in English, and the Neo4j dump downtime note is translated too.
- The English panel shows webhook and Telegram send errors from the Test button and the chat check in English.
- Agent 2.78 reports whether the Kubernetes CronJob and Job lists were read in full (cronjobs_complete, jobs_complete). An empty list is not sent, so a cluster without CronJobs looked the same as a 403 or a timeout. While a list is not read, open "CronJobs do not run" and backup CronJob alerts stay open instead of getting a false recovery, the remembered CronJob schedules are kept, and Jobs that failed before the outage are not announced again. A complete empty list closes the alerts. Agents before 2.78 keep the old behaviour. An alert stays open as long as the list cannot be read, as with Kubernetes nodes.
- Agent 2.78 passes on storage_unavailable from the backup server helper, so unmounted repository storage reads as unknown, not as "no repositories", even on a server whose repositories the panel has not seen yet.
- Agent 2.78 reads RabbitMQ queue metrics without a proxy from the environment (HTTP_PROXY), like its other local requests.
- The panel no longer erases the remembered CronJob schedules while it has no access to the cluster.
- A mute is no longer counted as quiet while the panel cannot read its source: no access to the cluster, an unread CronJob or Job list, or another incomplete source such as a node or pod list after a 403. A temporary mute is not lifted as "no problem for a day" in that time, time without data does not count towards that day, and when an expiring snooze is held, the trouble that comes back once the source is read again is not taken as "worse".
- When the agent could not read the Kubernetes pod list, the "pods do not run" alert no longer closes as if all pods ran and its mutes are not counted as quiet; the capped pod list of a large cluster still counts as read. A snooze of the whole server is no longer lifted as quiet for a day while an alert of a kind the panel cannot see right now, such as CronJobs with an unread list, is open.
- agent-signing/release.py accepts only an agent version of two numbers without leading zeros, such as 2.78, and stops before the build otherwise: agents would read 2.77-rc1 as 2.0 and the panel as 0, and both would take 2.7.7 as older than 2.77.
- Lock files of fpm-setup 0.7, autoban-setup 0.3 and mirror-setup 0.6 are root-only (0600), so a local user can no longer hold the lock and stop every run; the umask of the run is kept as it was.
- changes-setup 0.11 records the last SSH logins on systemd before 231 (CentOS 7): the sshd log is read as short-iso where short-unix is unknown. The first fill no longer takes the "-- Logs begin at" header for the oldest entry on systemd before 250.
- webfiles-setup 0.12 resolves the web root of a container inside the container's root and then reaches it only through a directory opened once, one component at a time with no symlink, so a symlink there, or a directory of its path swapped after the check, can no longer get a directory of the node listed, hashed or read under the container's name. In a container WordPress, its wp-content, plugins and themes are looked for with no symlink on the way, so a symlink inside its root no longer reports the node's WordPress; on the node the admin's symlinks are followed as before. A WordPress right in a declared /public, /web or /pub root is version evidence at the root again.
- vpn-setup 0.3 reads a file of a container on a bind mount as the container sees it, from its root with no symlink followed, instead of through the mount source on the node, and opens it for reading only when it is a regular file, so a device node put in place of a base is never opened. 3x-ui and wg-easy SQLite bases are read from a private copy of the opened files with their -wal; the copy stops at 64 MB however the base grows while it is read and is removed when the run is stopped. With the container id known, its process must be in a cgroup of that id.
- dbstat-setup 0.27 and webserver-setup 0.39 remember whether an image has sh per container id and run docker exec by that id, so a container recreated under the same name is asked again and a command no longer goes to another container.
- units-setup 0.11: after a read of the OOM journal by cursor runs out of time, the replay starts at the time of the cursor instead of a week back, so oom.json is no longer frozen for 14 runs and more.
- Helper versions: fpm-setup 0.7, autoban-setup 0.3, mirror-setup 0.6, changes-setup 0.11, units-setup 0.11, webfiles-setup 0.12, vpn-setup 0.3, dbstat-setup 0.27, webserver-setup 0.39. Update them with the helpers playbook.
- Monitor and server edit windows ask before Close, Cancel or Esc discards an unsaved note. The draft survives switching sections, Save stores it together with the settings, and a note changed elsewhere meanwhile is neither reported as unsaved nor overwritten without asking; a note just saved from the card is not mistaken for someone else's change.
- Saving an edit window while the note is already being saved no longer sends the note twice, text typed while the settings are being saved is not lost, a note save that finishes after the window was closed and reopened keeps the new draft, and if such a save fails the text comes back with an error message.
- Dialogs are announced by their titles to screen readers.
- Backup, restic and rest-server commands and the test dump stop polling their status once the card is closed or another section is opened; the page still refreshes right away.
- The English panel shows field check refusals, the panel backup key mismatch and "File not found" in English, and names agent IP, agent source IP and relay port fields by their labels.
- quickstart: when the db definition changed (image, command, stop_grace_period or a value it reads from .env), a repeated run pulls every image (or builds the images and pulls the db image) first, then stops the backend and scheduler, and only then lets compose recreate the database, as deploy does. If an image cannot be pulled, the run fails with the panel still running. The run says when the database container is recreated, and if the start then fails, it says that the backend and scheduler stay stopped and that running the script again starts them.
- CI installs gawk, restic and busybox for the backend tests and keeps awk on mawk. The test run refuses to start when a tool the tests look up is missing or awk is not mawk, instead of skipping those tests or running the mawk checks under gawk.

## [1.8.197] - 2026-12-08

- docker-origin-setup 0.3 writes its version marker from the script version. 0.2 still wrote 0.1, so the panel kept every node with it outdated and the helpers playbook reinstalled it on every run. Update it with the helpers playbook.

## [1.8.196] - 2026-12-08

- Nothing runs in a container unless a quarter of its memory limit is left (8 to 64 MiB; half, at least 16 MiB, where memory.oom.group makes the OOM killer take the whole cgroup), instead of a flat 64 MiB that never let a helper into a container limited to 64-128 MiB. The same check now guards the dumps of backup-setup, the version and background migration reads of gitlab-setup and rest-server --version of backupserver-setup.
- dbstat-setup 0.26 and webserver-setup 0.38 run every docker exec (psql, printenv, clickhouse-client, redis-cli, the Redis config, nginx -T, certificates, log types, the config test) under the container's sh with oom_score_adj 1000, so the OOM killer at the container's memory limit takes the helper's command, not the database or nginx. Whether an image has sh is checked once per container and run (sh -c :); an image without sh (distroless, nginx without busybox) gets the command as is, and in both cases the command runs exactly once. A stopped or paused container gets nothing. Checked with docker 20.10 to 29 and podman 4.9 (crun, runc).
- backup-setup 0.59 does not take the dump of a database container that is paused or has too little memory left under its limit: a dump inside could get the database itself killed by the OOM killer. The run fails with the reason ("memory" or "frozen") in the journal and in the dump error, the panel shows that reason in the backup audit and the dump alert, and the next run with enough memory clears it. Such a container stays without a fresh dump until it has room again. The probe on enabling says the same, and refresh adds the check to older dump scripts.
- gitlab-setup 0.3 does not ask a GitLab container that is paused or near its memory limit and says why in its row; the GitLab section shows the reason, and an open "GitLab outdated" or background migration alert stays as it was instead of clearing and coming back.
- dbstat-setup 0.26 reaches a database in a pod through the unix socket its server listens on, so omnibus GitLab (PostgreSQL in /var/opt/gitlab/postgresql, Redis on /var/opt/gitlab/redis/redis.socket) is no longer reported as "conn"; psql logs in there as the OS user of the server, without passwords. A run stopped by SIGTERM no longer leaves its /tmp/kervax-dbstat.* directory behind.
- webserver-setup 0.38 rebuilds the log map in a unit of its own, so a run stopped by systemd no longer leaves web-logs.tsv.tmp files behind; leftovers are removed after an hour, and gawk no longer warns about the log map regexp.
- webfiles-setup 0.11 no longer lets a repository a container writes run code as root of the host: git runs on such a checkout as nobody (in /proc/PID/root not at all), every transport is off by name, GIT_ALLOW_PROTOCOL is empty and lazy fetch is off, so a promisor remote with ext:: or a git-remote-<name> allowed by the repository config is never started. A file compared with HEAD is read only as a regular file once opened, up to 32 MB and 10 seconds. The container hostname comes from its UTS namespace instead of a file root read, and file names with a tab or a newline are counted in the journal instead of breaking the report.
- vpn-setup 0.2 no longer names an Xray or sing-box user by its id, UUID or password (the credential of VLESS, VMess, trojan and shadowsocks): such users are "user N". A file of a container is read through its bind mount only when its real path stays in the mount, it is a regular file and the opened file is the one checked; otherwise it is read with docker exec cat.
- cron-setup 0.8 resolves every path of a container inside the container's root, component by component, skips a symlinked crontab of a container, reads at most 256 KB for 10 seconds and passes file names to awk through the environment, so a container cannot put host crontab lines or forged rows into its report.
- sockfix-setup 0.4 masks in the diff it reports the password of a URL (an empty user and an @ in the password too), the value of a password-like flag (--requirepass, --password, --auth=, quoted or in the exec form) and -a of redis-cli, valkey-cli and keydb-cli; cp -a and images pinned by digest are left as written.
- diskusage-setup 0.8 takes a du line only with a number for its size, so a directory name with a newline cannot break the report.
- Lock files of cron-setup, gitlab-setup, logerr-setup, sockfix-setup and kubeexpiry-setup are root-only (0600); kubeexpiry-setup 0.6 moved its lock from /var/lock to /run and keeps its temporary files in a private directory.
- Python 3.6 (CentOS 7): kubeexpiry-setup, docker-origin-setup 0.2 and the Qdrant snapshot of backup-setup no longer use Python 3.7+ features. changes-setup 0.10 skips authorized_keys files over 1 MB and gives ssh-keygen 10 seconds. kube-setup 0.16 no longer stops when nothing listens on port 6443. logerr-setup 0.5 skips log paths with an apostrophe or a control character.
- Helper versions: queues-setup 0.14, workers-setup 0.13, dbstat-setup 0.26, webserver-setup 0.38, backup-setup 0.59, gitlab-setup 0.3, backupserver-setup 0.46, webfiles-setup 0.11, diskusage-setup 0.8, vpn-setup 0.2, cron-setup 0.8, kubeexpiry-setup 0.6, sockfix-setup 0.4, logerr-setup 0.5, docker-origin-setup 0.2, changes-setup 0.10, kube-setup 0.16. Update them with the helpers playbook.
- Agent 2.77: agent instances on one server (kervax-agent and kervax-agent@<name>) updating to the same version at once no longer write into one resumable download file. The part file is held under flock; while another instance holds it, the download stays in memory. Before, the mixed file failed the sha256 check and the version was rejected for good as a forgery.
- Agent 2.77: a resumed download whose sha256 does not match the signed manifest, for example because the part file was damaged by a power cut, is fetched again from scratch once instead of being rejected as a forgery. Only a full download that does not match, or a second mismatch of the same version on a link that cannot carry the whole binary at once, rejects the version. The signature and sha256 checks are unchanged.
- Agent 2.77 masks URL passwords without a user name (redis://:pass@host) and passwords containing @ in process command lines, pod log lines and the journal sent to the panel. The mask stops at a double quote, so a later field of a JSON line that contains @ is left intact.
- Agent 2.77 masks the sshpass password (-p PASS, -pPASS, bundled flags, quoted values such as -p 'a b') wherever sshpass appears in a command line, including after sudo, timeout, env and inside bash -c, and in journal lines. Only the options of sshpass itself are masked, so the command it runs keeps its own options, such as ssh -p2221 or rsync -pav.
- Agent 2.77 no longer sends the plain value of a database pod credential variable that carries a password, such as DATABASE_URL with a password in the address or a *_PWD variable; only the variable name is reported. A long user name in a plain value is no longer dropped as a token.
- install.sh and install-ru.sh check the instance name before --uninstall as well. --uninstall '*' removed the configs and panel CAs of every instance, and --uninstall '' removed the whole agent; both are now refused, as is a name with a line break. Plain --uninstall still removes everything.
- Alert escalation repeats an alert to a chosen user only within that user's server groups, site groups and sections, like personal alerts. A repeat that nobody may receive still counts as a repeat level, so an alert is no longer re-examined on every tick, and an account added to the escalation later does not get a first repeat of an old alert.
- The "do not monitor" domain list is shown to and edited by an account with groups only for domains on its own servers and monitors.
- Deleting a server or monitor removes it from maintenance windows; a window left empty is deleted, and the action log entry for the deletion names it. Ids of objects deleted earlier are cleaned from windows by the collector, so a reused id is no longer silenced by an old window, and a window that held a deleted object can again be edited and deleted.
- Exporting the panel configuration and downloading a stored backup file are recorded in the action log. When the record cannot be written, the request is refused with a 503 error and no file is sent.
- A user account created again under the name of a deleted one no longer sees the old account's sign-in history, addresses and password change time, or log results the old account requested.
- Creating or editing a user account rejects unknown section names instead of saving a limit that opened every section. The Users window drops such names saved earlier, so these accounts can be edited again.
- An agent report with a malformed block no longer breaks the server list, server card or inventory for the whole fleet: the server is shown with a "report data could not be parsed" problem, which can be muted per place with "Don't alert".
- A malformed block in an agent report no longer loses the whole report: the rest is accepted, and the card shows which part was not accepted until the block is fixed. A failed part is not rolled back: rows it already wrote stay, and alerts it queued, such as a monitor recovery, are still sent.
- Out-of-range numbers and NaN/Infinity in agent reports no longer lose the report on PostgreSQL: autoban, traffic, per-process usage, OOM counters and site probe values are clamped to column ranges, non-finite values are replaced (0 in number lists, null elsewhere), and an out-of-range value of a numeric top-level field is ignored. A number in a text field such as the agent version is still rejected.
- Site probe results in one agent report are capped and deduplicated, so a report with thousands of probe ids no longer holds the database.
- The liveness probe only connects to public addresses of the server and to at most three valid SSH ports taken from its report.
- Deploy: when the db definition changed, its new image is pulled before the backend and scheduler stop; if it is neither local nor pullable, the run fails with the services still running.
- Pruning continues each batch after the last id of the previous one, so clearing the 5xx log lines on the first run after a start no longer slows down with the table size.
- Maintenance form: an alert time zone unknown to the browser falls back to the browser time with a hint instead of breaking the form; zone aliases no longer show the different-zone hint, and a new window starts at the next full hour of the alert time zone.
- The monitor list is polled without overlapping requests: a refresh after adding, deleting or reordering monitors is no longer dropped or overwritten by an older reply, a hung request no longer stops updates, and the overview request may take up to 60 s before a connection error is shown.
- The monitor card polls uptime, incidents and locations one request at a time with a timeout.
- Bulk monitor edit accepts only whole numbers, and the API answers 422 to an explicit null instead of failing with a server error.
- The agent install wait, domain probe wait and maintenance window refresh no longer stack requests, and a hung request no longer stops them.
- Dump settings tell non-admins that a dump directory outside /backup needs an administrator, checking the directory that is actually sent, instead of failing with 403 after applying.
- The agent install window shows locations whose proxy only an administrator can use as unavailable for other roles instead of failing with 403.
- "Check from inside" reports how many monitors the panel skipped and all possible reasons, and shows request errors instead of doing nothing.
- Backup setup: clicking the current mode no longer replaces the node's own paths with defaults.
- Report a problem: closing the window with unsent text asks first.
- Server and monitor notes: Esc asks before discarding an unsaved note.
- The traffic limit rejects non-numeric input instead of silently removing the limit, and a double click no longer saves twice.
- Shortening data retention asks for confirmation, names every affected data type and also asks when the panel did not report the current period.
- Agent install path: switching away from a relay while the request is in flight still removes the node's address from it, and a failed relay request no longer causes an extra request on the next selection.
- Unmute, push address rotation and link removal show the error when they fail.
- Disk analysis, cleanup, unit restart, backup deprovision and autoban commands stop waiting for their status when the card is closed; batch disk cleanup and restarts of several units still run to the end.
- Accessibility: icon buttons have accessible names, windows are announced as dialogs, and clickable chips and group rows work from the keyboard; Enter or space on a chip, button or checkbox inside a row no longer also opens the row.
- The import list example is translated.

## [1.8.195] - 2026-12-07

- Root helpers no longer enter a container's mount namespace as root of the host. queues-setup, workers-setup and webserver-setup treat a process as being on the host only when its mount namespace is that of pid 1 as well; a database client for a server in another namespace runs as the owner of the process, or as nobody. Database passwords are passed to the client on stdin instead of the command line of timeout, nsenter and env. The mysql client runs with --local-infile=0.
- workers-setup and webserver-setup read supervisord, nginx and traefik configs of containers inside the root of the process, one path component at a time without following symlinks, and open only regular files, so an absolute symlink, a device node or a fifo planted in a container is not read by root of the host. Without python3 on the host, a supervisord in a container is asked by its own python through docker exec, and web server configs of containers are read inside the container's namespaces as its own user.
- Code a helper runs from a container now runs in the container's cgroup (cgroup v2, or devices and pids of v1), under its device rules and limits; timeout stays in the helper's cgroup. Nothing runs in a container with less than 64 MiB of memory left under its limit or the limit of any cgroup above it, counting page cache that the kernel can drop as free, or in a frozen (paused) container; the panel shows such a skip as "memory" or "frozen". The same check guards every docker exec of workers-setup, dbstat-setup and webserver-setup, and the scripts run inside a container set oom_score_adj 1000 first, so a helper client, not the application, is chosen by the OOM killer. A malformed /proc/PID/cgroup is refused.
- queues-setup gives root's MySQL credentials (debian.cnf, /root/.my.cnf, root over the socket) only to a server root can trust: the host's own server run by root or the mysql user, from a binary owned by root, on a socket in a place only they can write to, and never over TCP. Other servers are asked as their own user without them. MariaDB under a hardened systemd unit is asked as its system user over its socket, so MariaDB before 10.4 is no longer reported as "auth".
- A container's config.json is used for its database passwords only for a process in the mount namespace of that container's init (init.pid, or the pidfile of podman and CRI-O); dbstat-setup also finds the config of podman containers under /var/lib and goes on past an outdated config.json.
- dbstat-setup reports a database it skipped for memory or freeze with that reason on the Services page, and keeps its scratch files in a private directory. webserver-setup keeps the log map rows of a container it skipped, so the request counter of its nginx does not stop.
- workers-setup reports a root supervisord of a docker container without python3 on the host through docker exec, like pm2, and names the new skip reasons (nopython, cgroup, memory, frozen) in both languages.
- backup-setup 0.58 reads Redis and RabbitMQ dumps from a container with docker exec cat into a file the script created, instead of docker cp, which copied a symlink as a symlink for gzip to follow as root. A dump is published only when it was read in full and looks like a dump; an empty or broken file is no longer compressed and published as a good one. refresh rewrites the docker cp line in dump scripts generated by older versions and names any dump script that still uses it.
- relay-setup 0.4 opens the firewall only for a port the relay itself listens on. A new port held by another process is refused without touching the config, the relay or its rules, and the error says why.
- timesync-setup 0.8 limits how far its HTTP fallback can step the clock forward during one boot: 6 hours, plus 30 minutes for every day of uptime, so a series of requests cannot carry the clock far into the future. A sync confirmed by the time daemon or a reboot starts the count over. The panel URL is found again on a node with one agent.
- recheck-setup 0.4 no longer stops its pass on a directory named like a request: an empty one is removed, any other is removed without following symlinks or moved aside and deleted a day later.
- Helper versions: queues-setup 0.13, workers-setup 0.12, webserver-setup 0.37, dbstat-setup 0.25, backup-setup 0.58, relay-setup 0.4, timesync-setup 0.8, recheck-setup 0.4. Update them with the helpers playbook.

## [1.8.194] - 2026-12-07

- Sign-in: failed attempts from IPv6 are counted per /64 network, so rotating addresses inside one network no longer resets the limit. After 20 failed attempts on one login within an hour, each further attempt on that login waits 1, 2, 4 and up to 300 seconds after the previous failure, from any address, and only one password check per login runs at a time. A browser that has signed in to the login before carries a signed known-device cookie for 90 days and is not slowed down; a password change, a password reset by an admin or a sign-out revokes it, and five failures with the cookie within an hour stop it from skipping the delay. Addresses on the sign-in allowlist are not slowed down. When the delay starts for an existing account, the panel logs it and sends one security alert per hour, in the background, so the response time does not tell whether a login exists. Retry-After is rounded up to 30 seconds. Changing the password and turning two-factor authentication on or off are not slowed down for a signed-in user.
- The brute-force alert lists only logins that exist on the panel; other tried logins are shown as "? xN", and a tried login that contains a comma or is cut to length no longer looks like an existing one.
- Autoban: the panel allowlist is sent only to nodes where an admin turned autoban on with the "on" button, and it holds addresses only: the servers of the node's own group, the global allowlist and the exits of check locations, without server names or labels. Nodes whose last report shows autoban on are enrolled once on the first start of this version. The "on" button also works for a node already in "on": it enrolls the node, sends the allowlist and then the mode. The autoban window shows when a node runs autoban but does not receive the panel allowlist.
- Network links created by editors may point only to a confirmed external address of a server in their groups, or to the public address the panel saw a server report from when it does not report through a proxy or GRE. Names, agent addresses and local addresses are no longer accepted from editors; admins are not limited. Existing links are kept.
- A report with a malformed web_services list (sites that are not a list of names, kinds that are not strings) no longer breaks the scheduler stage that matches sites to servers or makes the check endpoints answer 500 for the whole fleet. The report is normalized on receipt, and the readers of web_services, setup_scripts, timeline and port check targets skip values of the wrong type.
- Port checks scan public addresses only: the external address and the public addresses from the node report, confirmed ones first, at most four per server.
- A node that went down after a "connection unstable" message no longer gets "connection stable again" while it is still down: the ordinary "unreachable" alert is sent instead. The flapping window now counts from the last change, not from the start of the series, so a node that keeps flapping stays in one muted series. Flapping messages are one-off events, so the following "unreachable" is not taken for a repeat.
- Alert holds and cool-downs no longer reset on every tick when a scheduler tick takes longer than two minutes. The allowed gap between reports follows the longest of the last ten tick intervals plus a minute (between 2 and 10 minutes), so CPU, memory and 5xx alerts close again on slow panels. A report that does not change at all still counts as stale after two minutes.
- After an alert closes, a new problem of the same kind on the same server is no longer treated as a quiet repeat when the kind names no object: it sends a message. Kinds with one problem per server (CPU, memory, temperature, pressure, disk, clock, 5xx, database connections, GRE tunnel, dump space) keep the quiet repeat within six hours.
- An open alert for pods that do not start, Kubernetes nodes, failing backup CronJobs or a spinning process now sends a message when a new pod, node, CronJob or process group joins it; a new pod or node first has to stay bad for the server's alert hold. Within an hour of the last message the news is postponed, not dropped. A second Docker socket proxy now reports as news in an open alert too. An alert that is open during the update does not repeat what it already reported.
- Backup server alerts (rotation, checks, prune, repositories, unmonitored) no longer close falsely when the backup storage is unmounted and the node reports no repositories. A stale helper block still raises "repository outdated", as before. When the storage is readable again and every repository was really removed, the alerts close in the usual way.
- The check after a maintenance window no longer reports kinds that are muted, disabled, covered by a known issue or still within their hold as "not everything came back"; it also takes into account problems that are visible but have not yet passed their hold.
- A Kubernetes report without the nodes field (an access error or timeout) no longer closes the Kubernetes node alert falsely.
- Recoveries during a snooze or maintenance window wait for the usual settle time, a fully muted alert closes without a message, and the history keeps the record. A metric flapping series that ends while the metric is still high, or while the node is silent, no longer sends a false recovery.
- A short gap in a data source, such as Kubernetes API access failing on one report out of ten, no longer resets the hold of an alert.
- The server metrics chart is computed in PostgreSQL: buckets, per-core values and the per-interface, per-disk, GPU, LLM and web lists are aggregated in SQL, and the panel process receives at most a few hundred points. A 30-day chart took about 2 seconds of the panel event loop before and takes about 50 ms now, so reports and other requests are no longer held up while a long chart loads. A metrics row with odd JSON (a NUL character in a name, a boolean in a number field, a list element that is not an object) no longer makes the chart fail.
- The web errors summary reads only the columns it needs and at most the last 30,000 rows of the window; a summary cut by this limit is marked truncated. The 24-hour summary on the server page is complete.
- Retention cleanup deletes in batches of 20,000 rows with a commit after each batch and a 60-second budget per run, going round the tables; what is left is deleted on the next run. Before, one transaction for everything could run past the database command timeout after a retention cut or a long pause and roll back, every hour. Access log lines of old 5xx samples are cleared once instead of being rewritten every hour.
- The agent command poll locks the server row but loads only the columns it needs; the full row is loaded only for a manual site check or a live recheck.
- The availability report counts overlapping outages in one pass instead of comparing every pair.
- Escape closes only the topmost window: a dialog opened over a card no longer closes the card below it. Dialogs with typed text ask before they close, cards ignore Escape while an action is running or a picker is open, and an unsaved queue threshold is saved like Enter. Escape now works in the log, host, journal, bulk edit, import, site adoption, mirror and autoban windows.
- Ctrl+K no longer replaces an open window with search.
- A window that fails to render shows an error that can be closed instead of a blank page, and the app has a root error screen that offers a reload.
- The servers, backups, Docker, Kubernetes, services and home pages poll through one hook: a new request does not start while the previous one is running, an older reply does not overwrite a newer one, a request that hangs is aborted after two and a half intervals (at least 30 seconds), and polling pauses while the tab is hidden and refreshes when it returns. Metric charts of 7 days and longer refresh once a minute.
- Docker and Kubernetes log windows stop waiting for the command when they are closed or another range is requested.
- The end of a copy pause is computed in the panel time zone, and the date follows the interface language.
- quickstart: a repeated run keeps the build mode of the installation. A panel installed with --build stays on local builds (and keeps its agent update key) instead of moving to the GHCR images silently; --no-build switches it to GHCR. Local builds refresh the system package layer weekly.
- quickstart: the Caddy proxy it installed is updated on a repeated run when its compose file changed; a failed build keeps the previous file and the running proxy. A Caddy setup that quickstart did not write is not touched, with a warning.
- quickstart: before an upgrade that changes the version or the database migration, the database is dumped with pg_dump -Fc to pre-upgrade/ in the panel directory (mode 0700, the two newest dumps are kept) and the restore commands are printed. The dump is skipped with --no-dump. The run stops if the disk has less free space than the database size. A stopped database is started alone for the dump; if it does not start, the run warns loudly and repeats the warning in the summary.
- The database container gets 120 seconds to stop. The frontend image receives the weekly package refresh like the backend.
- The backend image is built from an allow-list of files: the repository, data directory and environment file no longer enter the build context.
- GitHub Actions checkouts no longer keep the token in the git configuration.
- The backup, restore test and watchdog scripts find the panel directory from the database container and then /app/kervax, /opt/kervax and /root/kervax. They exit with an error and write to syslog when the environment file or heartbeat is missing, instead of doing nothing. Watchdog webhook messages are valid JSON when the text holds control characters.

## [1.8.193] - 2026-12-04

- dbstat-setup 0.21 loads the environment of a container again when it runs from its systemd timer. The shell it starts in a pod inherited the helper's PATH, and under systemd on a merged-/usr host that PATH has no /bin, where an Alpine image keeps cat. The container environment was not read, so PostgreSQL in such a pod was asked as postgres, and an image with another superuser logged "FATAL: role "postgres" does not exist" on every run, every 15 minutes. The same left MySQL, ClickHouse and Redis in pods without the passwords from their environment. The shell now starts with a full PATH, and the container's own PATH replaces it.
- A CronJob that starts failing while a CronJob alert is already open for the same node now sends its own message, with the new CronJob first and the ones already reported folded into one line. Before, it only joined the open alert silently. CronJobs that fail within an hour of the last message, as in an outage of a shared registry or database, join it without a message of their own. When every CronJob of the alert is muted, the alert closes without a recovery message. An alert that is open during the update does not repeat what it already reported.

## [1.8.192] - 2026-12-04

- An autodeploy job is no longer taken for an own backup because its script runs pg_dump before migrations. A systemd timer or cron job with deploy or rollout in the name of the timer, unit or script, and with no backup word or backup tool in its names, is skipped like an updater (backup-setup 0.56). The panel applies the same rule to timer reports from older helpers. A failed deploy unit now raises the ordinary failed unit alert instead of "own backup failed". A timer that runs pg_dump under its own name, or under a neutral name with pg_dump only in its script, is still watched as a backup.
- An open "own backup failed" alert whose job was dropped by this rule closes after the usual 15-minute settle without a recovery message; the history keeps a record. A job that disappears for any other reason, such as an empty or failed scan, still ends with the ordinary recovery.

## [1.8.191] - 2026-12-03

- Helpers that read the systemd journal every few minutes no longer starve small nodes for disk I/O. journalctl without a file list opens every journal file, and with a large disk read-ahead (8 MB on some virtual disks) each call read most of every file: on a 2 GB node with a 2.7 GB journal one call read about 0.5 GB from disk and took 12-16 seconds, whatever it asked for. units-setup 0.10, cron-setup 0.7, fpm-setup 0.6, diskhealth-setup 0.6 and changes-setup 0.9 now pass journalctl only the files that can hold the entries they need: the active files, and archived files by their last write time and the start time in their name. A read by cursor opens only the files written since the last complete read and the file that holds the entry of the cursor, which journalctl before systemd 255 needs to return the first entry after it; a rotation during such a read keeps the cursor for the next run. A journal file that journalctl cannot open, such as one cut short by a crash, is left out of the read instead of failing it. The log lines of a failed unit are read once per failure and kept. Out-of-memory kills, failed units, crash loops and cron job runs are detected as before.
- The units and cron helper services run at the lowest best-effort I/O priority with a soft memory limit (MemoryHigh=256M).

## [1.8.190] - 2026-12-03

- The home page comes in three views, chosen in the new Interface settings window under the gear menu: Command center (default), Fleet map and Triage inbox. Every issue is listed at once, with no five-row queue and no collapsed blocks. Command center shows section tiles that filter the lists, critical issues as cards with their actions, warnings as compact rows and a column with known issues, updates, expired mutes, allowlist hints, late backups and new domains. Fleet map shows every server and site colored by its worst issue; a click on a tile filters the issue list. Triage inbox lists every issue with row selection, bulk recheck and mute limited to what each row supports, a detail pane and j/k/x/Enter/r/m/e keys.
- The Interface settings window, available to every role, holds the home view, panel width, theme, language and new domain hints. Changes apply at once and are kept in this browser. The panel width selector moved there from the gear menu.

## [1.8.189] - 2026-12-01

- A node whose only advice is a helper marked for explicit installation (KERVAX_SETUP_MANUAL, such as docker-origin-setup) is no longer listed in kervax_outdated or in the fleet helper update. kervax_helpers.yml never installs such helpers in bulk, it only updates them where they are already installed, so these nodes stayed in the group and every run passed over them without changes. The advice and its install command stay on the node page, and the outdated list in the Ansible API names only what the playbook will update.

## [1.8.188] - 2026-12-01

- A newly failed one-off Kubernetes Job now alerts only after it has stayed failed in fresh reports for 15 minutes. Test runs that are deleted, fixed and started again (-v2, -v3 and so on) no longer send a message for every attempt. Time without fresh reports does not count toward the hold and does not reset it. The failed Job still appears on the home page and in the Kubernetes section right away.
- On procps-ng 3.3.10, such as CentOS 7, ps read "-o pid=,ppid=,args=" as one column, so helpers saw no processes there. cron-setup 0.6, dbstat-setup 0.20, fpm-setup 0.5, queues-setup 0.8 and workers-setup 0.7 now pass one column per -o option, so cron daemons, PHP-FPM pools, supervisor and pm2 daemons and database servers are found on these systems.

## [1.8.187] - 2026-12-01

- On systems with systemd older than 231, such as CentOS 7, journalctl has no short-unix output format, so cron and out-of-memory journal reads always failed there. Earlier helper versions hid the error and reported nothing; 1.8.186 stopped refreshing the report instead. cron-setup 0.5 and units-setup 0.9 detect this once per run and read the journal in short-iso, converting its timestamps to epoch seconds, so cron job runs and out-of-memory kills are reported on these systems.

## [1.8.186] - 2026-12-01

- Helpers on bash 4.2 systems such as CentOS 7 no longer stop on empty lists. cron-setup 0.4 and units-setup 0.8 read the journal again there, so cron job counts and out-of-memory events are reported. The same fix covers backup-setup 0.55 (valid unit report without excludes), webfiles-setup 0.10 (git comparison for root-owned repositories), backupserver-setup 0.45, gitlab-setup 0.2, workers-setup 0.6 and webserver-setup 0.31 (web server configuration checks ran on bash 4.4+ only).
- Journal reads that succeed with a warning, such as a truncated journal file that is skipped, now count as successful. Leftover temporary directories from interrupted cron and out-of-memory scans are removed after an hour.
- A confirmed Docker container with host-level access keeps its alert when it restarts or when its set of flags changes. The alert clears 15 minutes after the container is really gone or recreated without host access.
- Home issue queue: when there are no critical issues, warnings are shown expanded. If the selected issue disappears on refresh, its card says so and offers no actions; after your own action the queue moves on to the next issue. An issue that becomes part of a group stays selected in its new row.

## [1.8.185] - 2026-11-27

- The backup helpers now install restic 0.20.0 on supported Linux systems. Managed repositories now offer a read-only retention preview with snapshot IDs, estimated space to reclaim, and data to repack. The same preview is available in cleanup guidance. Older restic versions show the text preview.
- Alerts for Docker containers with host-level access now require repeated fresh observations of the same running container over ten minutes. Short-lived checks still appear in Docker details while running and do not generate an alert and recovery pair.

## [1.8.184] - 2026-11-27

- Each user can choose Narrow, Medium, or Wide in the settings menu. Medium remains the default. The choice applies across panel pages and is remembered for that account in the current browser.

## [1.8.183] - 2026-11-27

- Panel pages and their shared header now grow more slowly on wide screens, keeping lists and issue details centered with more space on either side.

## [1.8.182] - 2026-11-27

- Panel pages and their shared header now use a fluid width on wide screens, leaving more room for lists and details. The home summary column stays compact as the window grows.
- The home issue card now grows to fit a standard alert and its actions when first opened. Long details and large resource groups still scroll inside the card.

## [1.8.181] - 2026-11-26

- Grouped issues on the home page now list affected resources in compact rows. Each row shows the resource name and its details together, with individual actions available on demand. Resource links follow the panel theme and highlight on hover or keyboard focus.
- Long issue cards scroll within the available space. Switching between groups keeps the desktop queue height stable, and the queue remains within reach on narrow screens.

## [1.8.180] - 2026-11-26

- The home issue queue now shows individual and grouped issues in compact, equal-height rows. Selecting a row opens its full description, affected resources and available actions in a side panel.
- On narrow screens, selecting an issue opens its card above the list. Closing the card returns keyboard focus to the selected row.

## [1.8.179] - 2026-11-26

- Local website monitors keep earlier external WordPress version findings visible as historical evidence. A fresh report from the assigned server can confirm the version for the exact site. Missing or ambiguous evidence requests a local recheck without announcing a recovery.
- The cron and systemd helpers retain their last successful journal checkpoint after a failed read. Timed-out reads are retried in smaller batches so cron job counts and recent out-of-memory events can catch up.

## [1.8.178] - 2026-11-26

- The home dashboard now puts critical issues first. Use the severity filters to focus the queue. Each row shows the issue, the affected resource and its age, with diagnostics and available actions in the details.
- The dark theme adds a soft red glow when critical issues are present and a green accent to the summary. Warnings, known issues and updates start collapsed to keep the overview compact on desktop and mobile.

## [1.8.177] - 2026-11-26

- New alert "CPU frequency capped": the CPU is busy (30% or more, iowait excluded) while its frequency stays at half of the node's own peak or lower for 20 minutes. It catches a power or BMC cap, for example a server that lost one of its two power feeds and runs at 800 MHz instead of 3.9 GHz, when the thermal throttling counter stays at zero and the CPU is cold. The peak is learned per node from its reports; VMs with a constant frequency and idle hardware at the minimum frequency stay quiet. The alert clears once the frequency comes back up, not when the load drops while the frequency is still capped.

## [1.8.176] - 2026-11-25

- No more "sudo rights changed" alerts when a sudo package update rewrites the comments of /etc/sudoers.d/README: changes-setup 0.8 hashes sudoers files by the lines that act (comments and blank lines left out, include directives kept). The first snapshot after the helper update does not report the files as changed; new and removed sudoers files are reported as before. The helper is updated with the playbook.

## [1.8.175] - 2026-11-25

- Notification delivery: a failure to read the "do not send" pause between bundles no longer ends the whole delivery pass, and switching alerts off in the middle of a pass stops new sends the same way as the pause. A Telegram answer without a message id is shown in the Delivery window as "the channel answered without a message number, receipt not confirmed" instead of "the channel did not answer".
- On shutdown the scheduler waits for a send already in progress for the rest of the stop budget (42 s instead of 30), and always clears the delivery stop even if it is cancelled again while finishing.
- Deploy: the frontend is no longer rebuilt when only the release version changed, and every deploy step shows the seconds since the start of the run.

## [1.8.174] - 2026-11-25

- The backend image takes the Debian security update of zstd (CVE-2026-124851) instead of the version in the base image.
- When the panel refuses a server's own agent because it comes from an address not in the allowed agent addresses (a new server behind NAT added with its internal address), the bogus requests alert and the server's problems name that server instead of an unknown address, with a hint: if the address is yours, add it in the server settings, if not, the agent token has leaked and should be reissued.

## [1.8.173] - 2026-11-25

- Alerts about the panel itself (bogus requests, password guessing, a changed password, the Telegram link test, a changed server address) are signed with the panel's host from panel_url instead of "Kervax", so it is clear which panel sent them.
- Agent requests refused from an address that no server has are no longer called "not a panel server": usually it is a new server behind NAT whose agent is allowed only its internal address, and the hint says to add the address to the allowed agent addresses. Extra allowed agent addresses now link such requests to their server.

## [1.8.172] - 2026-11-25

- The "Open to the internet" card of a node behind a NAT shared with other panel servers says what the check really saw: it knocks on the gateway at the node's own port numbers, so a port forwarded under another number is not visible and an open port there may lead to a neighbour. Instead of "nothing is open" it shows that nothing is open on the gateway at these numbers. A single node behind a cloud 1:1 NAT is checked as before. Nodes get the mark on their next check, which runs at once after the update.

## [1.8.171] - 2026-11-25

- A server card no longer breaks for a read-only account without access to logs when the server has no recent changes ("Cannot read properties of undefined (reading '0')"): the empty change feed was removed from the answer together with log text.

## [1.8.170] - 2026-11-24

- The GRE tunnel helper runs on python 3.6, so Ubuntu 18.04 and CentOS 7 with the python3 package can use GRE to the panel. It needed python 3.7 only for one subprocess option.

## [1.8.169] - 2026-11-24

- Updating all agents no longer targets a server that was added but never got an agent installed, and the update progress no longer waits for it. Such a server shows no update button until its agent sends the first report.

## [1.8.168] - 2026-11-24

- Agent 2.76 reads systemd unit properties on systemd older than 230, for example CentOS 7. There every such read came back empty, so the backup card lost the time and result of the last run taken from systemd.
- The backup, failed units, GitLab, mirror and time sync helpers read unit properties the same way. On CentOS 7 the backup helper again sees the user, environment files and results of the backup service and tells finished runs apart without InvocationID, a restarted failed unit reports its result, and the one-click time sync recognises a synchronised clock without `timedatectl show`. Helper versions stay: on current systemd nothing changes, and the playbook can reinstall them on the affected servers with `-e kervax_install=...`.

## [1.8.167] - 2026-11-24

- The agent watchdog helper installs on systemd older than 230, for example CentOS 7. It used an option of `systemctl show` that such systemd lacks and stopped after enabling the watchdog and the private /tmp but before recording its version, so the panel kept listing the server for the helper playbook. Its version stays 1.1: servers where it already succeeded are not affected, and the playbook finishes the others.

## [1.8.166] - 2026-11-24

- Agent 2.75. When several agent instances on one server (one per panel) update the shared binary, the newest version wins: a trial run no longer replaces a newer installed binary, a trial does not start when the installed binary is already at the target, and an instance whose installed binary is newer than the running process switches to it after finishing its commands instead of staying on old code or refusing the update.
- Agent 2.75 accepts a step of a synchronised clock back by at most 6 hours within one boot when it checks the age of a signed release, so an unauthenticated time source can no longer widen that window. The first synchronisation after boot may still correct a clock that started ahead, for example a hardware clock kept in local time. A release refused because of the clock is retried, and the message shows the clock the decision was based on.
- The panel shows an agent on a trial run: a chip in the server list, a mark next to the agent version and an explanation in the update progress, where such a server is no longer counted as updated. An error of a stuck trial is shown instead of the trial mark.

## [1.8.165] - 2026-11-24

- The Delivery window shows why a notification needs attention or was refused and what to do about it: a message that could not be prepared, sending interrupted before the channel answered, no answer from the channel, a refusal by the channel or a changed recipient. Only a reason code leaves the server.
- When the scheduler stops during a deployment, notification delivery starts no new sends and no retries, and a send already in progress, including one by the Telegram bot, is finished and recorded instead of being cut off. This removes the uncertain deliveries, the 15-minute transport block and the later "Repeat" duplicate that a deployment could cause. A message prepared but not yet sent goes back to the queue without counting an attempt.
- Pausing alerts now also stops a delivery pass that is already running, between batches and before each send.
- A group refusal always gets its copy in the main chat, also when the sender is stopped in the middle of the send.

## [1.8.164] - 2026-11-24

- Signing in as another user now lasts only while the browser tab that started it is open: the tab confirms it every minute, a closed tab ends it within 30 seconds and a tab that went silent within 5 minutes, with the end recorded in the audit log. A reload keeps it. The one-hour limit stays.
- Old DNS monitors with a DNS-over-HTTPS resolver in the DNS server field no longer send the query, which skipped the check of internal addresses: such a monitor is down with a message asking for the IP address of a DNS server. New monitors already accepted only an IP address.
- Monitors created before internal targets needed an approval get their decision even when the name resolves slower than a second: the lookup finishes in the background instead of being retried forever.

## [1.8.163] - 2026-11-23

- The backend image no longer gives the panel process write access to its own code, migrations and the agent binaries it serves: they belong to root and are only readable, and only /srv/data stays writable. The image drops a 31 MB ownership layer, and the code is compiled at build time.
- ops/deploy.sh compresses the upload, no longer ships the README screenshots and the landing page to panels (the first deployment removes them there), checks that the archive arrived intact before touching the panel, works from any directory of the repository and handles non-ASCII file names. With several services it waits less before checking the scheduler.

## [1.8.162] - 2026-11-23

- The Locations window and the security notes explain that a location proxy resolves site names itself, so the panel cannot verify where it connects: the proxy should refuse connections to private networks, loopback, link-local and cloud metadata addresses. A squid example is in docs/security.en.md, section 3c. Checks behave as before.

## [1.8.161] - 2026-11-23

- The backend image runs on Python 3.15.2 (python:3.15.2-slim-trixie, pinned by digest). CI tests Python 3.12 as the minimum and 3.15 as the runtime version. Locked dependencies are unchanged.

## [1.8.160] - 2026-11-23

- Update frontend dependencies: React 19.3.1, Vite 8.3.8, @vitejs/plugin-react 6.3.0, flag-icons 7.6.0, oxlint 1.93.0, Playwright Core 1.65.1 and @types/node 26.6.6.
- Update the lock generator uv to 0.13.8. Locked backend runtime dependencies are unchanged.

## [1.8.159] - 2026-11-23

- Agent 2.74 updates itself through a trial run. The verified new binary is started first while the installed one stays in place, and it replaces the installed binary only after the panel has accepted three of its reports and it has run for five minutes. If it crashes, hangs or restarts in that window, systemd brings back the previous version, which retries later and gives up on that version after three failed trials. The previous binary is kept as `kervax-agent.prev`. Before switching, the agent finishes the commands it is running and delivers their results; the panel holds new commands for an agent that is finishing them and keeps the update target until the trial is accepted. Updates to 2.74 itself are still done by the previous update code.
- The agent no longer lets a clock moved backwards widen the freshness window of the signed release manifest, and the time sync helper 0.4 refuses to step the clock back repeatedly over its HTTP fallback.
- Only an administrator can set a keyword, target, paths, headers or authentication of a monitor that is checked from inside a server, so the content of a site reachable only from that server can no longer be guessed through repeated checks. A test check from inside a server by a non-administrator runs without the keyword and says so.

## [1.8.158] - 2026-11-23

- The one-command install downloads `quickstart.sh` attached to the latest GitHub Release instead of the main branch: `curl -fsSL https://github.com/mihsergeev/Kervax/releases/latest/download/quickstart.sh | sudo sh`. The attached script is exactly the one in the release tag, so a commit in main no longer runs as root on new installations before it is released. The old address keeps working but follows main.

## [1.8.157] - 2026-11-22

- IPv6 addresses that embed an IPv4 address (NAT64, local NAT64, 6to4, Teredo, IPv4-compatible) are classified by that IPv4 address. Cloud metadata endpoints behind them are always refused, and the well-known NAT64 prefix with a public IPv4 address is treated as public. The Azure WireServer, Oracle Cloud and Google Cloud IPv6 metadata addresses are refused as monitor targets.
- Monitors created before internal targets needed an approval get an explicit decision once their address resolves; an automatic approval of an internal address is recorded in the audit log. Checks through a location proxy reach internal addresses only with an explicit approval.
- The discovered domains probe no longer checks internal addresses or IP literals reported by an agent with the administrator's access; it explains that such a site is checked from the node.
- Ops scripts pass the database password to `docker exec` through the environment or standard input instead of the command line.
- During impersonation the administrator's own token is kept only in the browser tab that started it. "Back to my account" in another tab asks before signing out there.

## [1.8.156] - 2026-11-22

- The agent installer refuses a panel address over plain `http://` unless `--insecure-http` is given, and over https it no longer follows redirects to http. The install command shown by a panel that itself runs on http includes the flag and a warning. Upgrade note: a manual agent installation with an `http://` address now needs `--insecure-http`.
- The installer checks the downloaded agent binary against the panel's signed release manifest before installing it, and stops when the hash does not match or the panel reports a broken release. Panels without a signed release still install their own build, with a warning. The binary is now prepared in a root-only directory and moved into place, so an agent running during a reinstall can no longer redirect the installer's writes.
- Quickstart installs the newest release whose images are published instead of the main branch and the `latest` images, and pins it with `KERVAX_VERSION` in `.env`; `--version` selects a release. Running quickstart again updates the panel to the newest release and refuses to move it to an older one unless `--allow-downgrade` is given. The `.env` file is created private from the start. Upgrade note: a panel installed by an older quickstart from the main branch is pinned to the newest release on the next run; one built from source ahead of that release is left as is with an explanation.

## [1.8.155] - 2026-11-22

- Alert delivery leases now start from the current time even when a long collector stage passes an earlier time, so a parallel Telegram bot pass no longer marks a delivery as uncertain, blocks the transport for 15 minutes and later sends a "Repeat" duplicate.
- A failure while preparing one alert no longer stops the others. A row that fails before sending is put back and retried later without counting a delivery attempt; a row that keeps failing on its own is moved to attention after three tries. Database and network failures only postpone delivery. A storm stays one message when one of its rows cannot be read. Failures inside delivery no longer abort the collector tick and are reported in the heartbeat as a partial stage.
- On shutdown the collector finishes its current stage instead of being cancelled in the middle of sending, and a delivery cancelled before sending returns to the queue. The backend container now gets up to 60 seconds to stop, so a deployment keeps the old backend a little longer.
- Writes of the main-channel delivery record lock the row, so concurrent writers no longer lose entries.
- Backup export on PostgreSQL reads all tables from one consistent snapshot.

## [1.8.154] - 2026-11-22

- Fix the check of the panel database dump in `ops/panel-pgdump.sh`: a complete dump with a long table of contents could be rejected as missing table data. Reinstall the script on panel hosts where it runs from cron.

## [1.8.153] - 2026-11-22

- Agent 2.73: programs started by the agent, including the Docker CLI that reports the client and Compose versions, no longer use `/tmp` as their home directory. A local user could place a Docker CLI plugin under `/tmp/.docker` and have it run as the agent user. Nodes with automatic updates receive the fix with the new signed agent.
- New installations run the agent with a private `/tmp`. The agent watchdog helper 1.1 adds the same setting to existing nodes, checks that it took effect and leaves the agent as it was, with the reason recorded, when the agent does not start with it.
- The agent removes a partly written helper request instead of leaving it in the queue.
- The queue monitoring helper 0.7 runs `psql` without a home directory in `/tmp`.

## [1.8.152] - 2026-11-21

- Lock the backend Python dependencies with hashes (`backend/requirements.txt`, rebuilt with `sh backend/lock.sh`). Images, CI and the dependency audit install exactly the locked packages from wheels, and CI checks that the lock matches `pyproject.toml` and that every hash belongs to a file published for that version.
- Upgrade note: a panel that builds its images during deployment no longer picks up newer Python packages every week. The weekly rebuild still refreshes operating system packages; Python package updates now arrive with a release. A weekly audit workflow and a Dependabot configuration report and propose dependency updates.
- Pin the GitHub Actions used by CI and releases to commit SHAs, and the Go, Python and Node base images to digests.
- The `latest` image tag moves only for the highest stable version, so tagging a backport no longer rolls it back. Releases run one at a time.

## [1.8.151] - 2026-11-21

- Restoring a configuration backup keeps the current access secrets of records that still exist: agent tokens and their site groups, relay proxy credentials, push monitor tokens and the Ansible inventory token. A token reissued or revoked after the backup no longer works again after a restore. Records are matched by id and creation time, so a reused id never inherits another record's access. Records that no longer exist are restored from the file as before, so a restore onto a fresh panel keeps agents working.
- A 2FA code is accepted once for enabling and disabling 2FA, as it already was for sign-in.
- Enabling 2FA asks for the current password under the same attempt limit as sign-in and signs out all other sessions; the browser that enabled it stays signed in. A tab opened before the upgrade is asked to reload instead of counting as a failed attempt.
- Setting up 2FA no longer replaces a secret that was enabled at the same moment, and re-enabling 2FA right after disabling it no longer rejects fresh codes for up to a minute.

## [1.8.150] - 2026-11-21

- Trust X-Forwarded-For only from known proxies, set with `KERVAX_TRUSTED_PROXIES`: `gateway` for a proxy on the panel host in front of `127.0.0.1` (the default for `compose.yml`), `private` for the caddy hop (the default for `compose.caddy.yml`; exact with a fresh agent proxy snapshot), explicit addresses or networks, or `none`. The leftmost, client-written address is never used, and the backend now receives `KERVAX_BIND` and the caddy network gateway.
- Upgrade note: if your reverse proxy runs in another container or on another machine, or the panel is published directly on a public address, set `KERVAX_TRUSTED_PROXIES` (see `.env.example`). Until then every client is seen as the proxy address and shares its sign-in lockout; Panel errors and Users -> Sign-in protection say so. Check that "Your address now" shows your own address.
- The sign-in allow-list applies only to addresses resolved through exactly known proxies; the page shows when it is inactive.
- The fleet autoban allow-list now takes only server addresses received over a trusted path (it refills as agents report after the upgrade), lists the servers left out and why, and an alert is sent when a verified server address changes.
- Importing monitors now checks that the parent server is visible to the user, as creating one does.

## [1.8.149] - 2026-11-20

- Prune the notification queue. Settled deliveries and their events are removed after 90 days and unreviewed problems after 365 days, in short batches limited to about 10 seconds per run; open incidents and anything that still needs action are kept. A large existing history is cleaned up gradually over the following days.
- Speed up the delivery worker on large queues: pending delivery effects are tracked with an indexed flag instead of a JSON scan, and Telegram buttons and incident episodes are looked up by index.
- The retention window and the delivery status view say how long notification history is kept.

## [1.8.148] - 2026-11-20

- Keep the root scripts on the panel host from following links or swapped files in the panel data directory: the firewall and GRE sync scripts, the agent proxy peer sync and the quickstart installer now create their files under unpredictable names, read the lists without following symlinks and with a time limit, and treat a failed read as an error instead of an empty list. Reinstall `ops/agent-firewall-sync.sh`, `ops/gre-sync.sh` and `ops/agent-proxy-peers-sync.py` on the panel host where they are installed.
- With firewalld, keep addresses that are still open in the firewall sync state, so an empty list or the prune limit no longer leaves them open and forgotten.
- Create files with the agent token and the relay proxy password with private permissions from the start (GRE helper 0.4, relay helper 0.2). Nodes receive the new helpers automatically. Other server helpers are unchanged.

## [1.8.147] - 2026-11-20

- Bound HTTP probes against hostile sites. Response bodies are read as a stream up to 2 MB after decompression, redirect bodies are never read, gzip and deflate are decoded with input and output limits (at most two layers), and the probe yields to other work while decoding. A keyword must appear within the first 2 MB, and latency is measured up to that point.
- Limit how long a probe can take. A request with its redirects and body must finish within twice the monitor timeout, and a whole monitor run with retries, extra paths and all addresses has its own budget of at most 5 minutes. When a retry does not fit, the last finished attempt is reported.
- Check up to eight addresses in parallel with "Check all IPs" and say how many were checked. Extra paths read at most 64 KB of the body.
- Search pages with an unusable charset (such as idna or punycode) as UTF-8 instead of failing, and cap the tamper scan of a site. Pages cut at the 2 MB limit are not reported as emptied.
- Correct the 1.8.146 watchdog note: create the state directory with `mkdir -p /lib65/kervax` and do not change the mode of an existing directory.

## [1.8.146] - 2026-11-20

- Harden the host watchdog against heartbeat contents. Numbers are accepted only as plain digits, the heartbeat is read once without following symlinks, alert channel values can no longer become curl options, and a heartbeat from the future raises an alarm. Reinstall `ops/panel-watchdog.sh` on the panel host and make sure its state directory exists with `mkdir -p /lib65/kervax` (do not change the mode of an existing directory, agent helpers may live there): without it the watchdog never sent an alarm when `KERVAX_WD_STRIKES` was 2 or more.
- Reject line breaks and control characters in alert channel settings, require full `http://` or `https://` addresses for the webhook and the Bot API, and keep the bot token and chat ID free of spaces. Invalid values already stored are left out of the heartbeat.

## [1.8.145] - 2026-11-20

- Let administrators mark terminal notification delivery problems as reviewed without resending messages. Reviewed deliveries remain visible with the original outcome, attempts, and who reviewed them.

## [1.8.144] - 2026-11-20

- Spread scheduled HTTP probes across each batch and limit concurrent requests to the same origin or known backend server, including redirects and additional paths.
- Exclude scheduler queue time from measured HTTP latency.

## [1.8.143] - 2026-11-20

- Exclude PostgreSQL base backup connections from replica counts and replay lag. Real replicas in catch-up and streaming state still trigger lag alerts.

## [1.8.142] - 2026-11-19

- Update the frontend to NGINX 1.31.9 and pin the PostgreSQL 18.7 image.
- Use Python 3.14.10 on Debian 13 and apply the Debian OpenSSL security update during backend builds.
- Build Caddy 2.11.9 with the Docker Proxy plugin and updated Go dependencies on new installations.

## [1.8.141] - 2026-11-19

- Keep the trusted agent proxy refresh timer running through temporary Docker unavailability and arm it before the immediate refresh during setup. Exact peer validation and fail-closed behavior stay in place.
- Show a source-access troubleshooting hint for agent API 403 responses. The invalid-token hint applies to 401 responses.
- Ship signed agent 2.72 built with Go 1.27.4 to address CVE-2026-97054.

## [1.8.140] - 2026-11-18

- Add a per-server option to skip Kervax agent and helper updates. Excluded servers leave update reminders, rollout progress and the Ansible update group. Monitoring stays active. Open a server directly from the helper update list.

## [1.8.139] - 2026-11-18

- Removed the maintenance block from the home page. The Maintenance windows menu shows the schedule, and active maintenance badges appear in the server and monitor lists.
- Restricted repeated extended glob patterns in the frontend build toolchain as a temporary mitigation for CVE-2026-112366. CI verifies the patched dependency and checks for other advisories.

## [1.8.138] - 2026-11-16

- Configured dumps remain visible in Coverage when their Docker databases stop. Stopped databases have a separate neutral block showing retained dump files and paths.
- Freshness and low-space checks pause only for an observed clean stop with the unless-stopped policy. Checks resume after startup; missing containers, crashes, OOM and unconfirmed stops remain monitored.
- Existing dump alerts close with a suspension message instead of claiming that dumps are fresh. Dump settings, saved files and backup snapshots are retained.

Agent 2.71, helper payloads and database migration 0149 are unchanged.

## [1.8.137] - 2026-11-15

- HTTP 5xx notifications no longer present a minority upstream log entry as the cause of unrelated HTTP 503 responses. Cause summaries require consistent counts in the same alert window and nginx log.
- Minority observations remain in the detailed journal and history with their counts. Current-report explanations are labeled separately; real 5xx incidents, alert thresholds, deployment filters, mutes and recovery handling are unchanged.

Agent 2.71, helper payloads and database migration 0149 are unchanged.

## [1.8.136] - 2026-11-15

- PHP-FPM alerts distinguish hourly sampled queue history and logged worker-limit hits from the queue in the latest report. The configured limit is no longer presented as the number of occupied workers.
- Notifications preserve the sample count, last limit-hit time and overlapping timeout or crash details, including with long pod names. Alert thresholds, hysteresis, mutes and stored history are unchanged.

Agent 2.71, helper payloads and database migration 0149 are unchanged.

## [1.8.135] - 2026-11-15

- Queued alerts recheck the current source and recipient permissions before sending. Muted, disabled or deleted sources and obsolete group routes no longer send delayed notifications.
- Temporary snoozes postpone ordinary queued alerts without spending retry attempts. Recovery notifications remain available, and new incidents keep their own delivery state. Worsening problems remain deliverable when an automatic snooze hold is released.
- Acknowledging a confirmed incident copy stops automatic retries of an uncertain copy of the same event, while definitely undelivered recipients remain eligible.

Agent 2.71, helper payloads and database migration 0149 are unchanged.

## [1.8.134] - 2026-11-15

- Alerts retain their incident identity and per-recipient results across restarts. Refreshed counters and durations do not resend the same incident.
- Telegram timeouts use persistent backoff and a bounded retry budget. Ambiguous responses remain unconfirmed; exhausted attempts require administrator action.
- Administrators can review delivery problems and request a retry, with an explicit warning when the previous attempt may already have reached Telegram.
- Recovery during a delivery outage produces a completed-incident summary, while a later new failure stays separate. Site-group edits, escalations and delayed main-chat copies use the same durable queue.
- Confirmed recipients are not replayed after partial failure. Telegram rate-limit delays are honored, and a permanently rejected group route falls back once to the current main chat.
- Atomic observer state, fenced POST leases and confirmation repair protect delivery history, original buttons and group membership from overlapping workers and crashes.

Agent 2.71 and helper payloads are unchanged. Database migration 0149 adds the durable notification journal.

## [1.8.133] - 2026-11-14

- Flux failures require an hour of continuous confirmation on the same resource; chart repository warnings keep their two-hour hold. Dependent resources do not repeat the root failure, and generic Git errors no longer assume an expired token.
- Disk forecasts require six hours of measured continuing growth, or one hour when exhaustion is predicted within a day. Flat usage, one-off spikes and cleanup cycles stay silent. Forecasts within six hours, critical disk usage and fast filling retain immediate handling.
- Missing observations restart pending confirmation without declaring recovery. New affected resources keep their own severity and delivery state; a warning does not inherit an older critical incident's nighttime priority.

Agent 2.71, helper payloads and database migration 0148 are unchanged.

## [1.8.132] - 2026-11-13

- Repeated disk-space warnings now show one factual line with the partition, current usage and configured threshold. This is the default on every panel. Duplicate suppression, critical alerts and full history are unchanged.

## [1.8.131] - 2026-11-13

- Mark delayed OOM notifications with the actual event time, including queued repeats. If event details are no longer available, explicitly say the time is unknown. Fresh failures and escalations, repeat suppression, full history and compact notification limits are unchanged.

## [1.8.130] - 2026-11-13

- Prevent kernel OOM log collection from waiting for new messages. Bound reads, handle interrupts and overwritten records, and retain the latest victim found. Includes Linux agent 2.71.

## [1.8.129] - 2026-11-12

- Keep local monitors bound to their permitted server when a domain disappears from discovery. Missing or stale agent observations now mean unknown and neither open nor resolve incidents.
- Follow safe local HTTP redirects to the final application response instead of treating a redirect as healthy. Preserve intentional redirect-only checks and enforce host, credential and upstream boundaries. Raw redirects from older agents cannot confirm recovery. Includes Linux agent 2.70.
- Keep related monitors in an unresolved incident together beyond 30 minutes, updating the existing notification. Missing observations cannot confirm group recovery, and disabled monitors leave the group without a recovery alert.
- Add an Application is no longer in use action to monitor cards. Review and select related monitors to disable, close their incidents without recovery notifications, and retain history.

## [1.8.128] - 2026-11-12

- Restore the compact helper update command using the dynamic kervax_outdated inventory group across connected panels. Inventory aliases work again, targets refresh when the command runs, and reported hostnames cannot alter the command.
- Use the same helper command on the dashboard and in Ansible settings, including when copying a command again during an existing rollout.

## [1.8.127] - 2026-11-10

- Prevent editors from repurposing approved internal HTTP checks, including through bulk edits or concurrent changes. Enforce the configured access policy for custom DNS resolvers.
- Keep at least one administrator when account deletions and role changes overlap.
- Keep monitor history and event filters consistent when requests complete out of order. Full-screen charts preserve the selected range and IP and offer a retry on error. Deleting a monitor no longer closes a different monitor's card.
- Keep server cards and alert processing working when Supervisor or PM2 reports contain invalid entries. Require complete observations before clearing incidents.
- Verify the latest Restic snapshot for the host after backup paths change. Flag lock failures and checks that verify no files or dumps. Includes backup-setup 0.53.

## [1.8.126] - 2026-11-10

- Enforce Telegram alert action and status permissions for the configured sections and groups.
- Keep revoked or rotated Ansible tokens invalid during concurrent inventory requests.
- Keep HTTP credentials and custom headers on the configured origin across redirects.
- Restrict draft and discovered-domain probe results to their authorized requester and source. Restart draft probes and refresh discovered-domain results started before the update.
- Keep server alert processing running when pod, disk or DNS data is malformed. Accept Linux reports with unavailable disk or load metrics.
- Expire queued Docker and Kubernetes commands and honor the configured timeout for backup server setup and moves.
- Ignore stale alert history pages after changing filters, and stop repeated rollout status requests when the server list is unavailable.
- Limit generated helper commands to the selected Ansible hosts and report clipboard errors.
- Linux agent 2.69, backup server helper 0.43, mirror helper 0.5, database migration 0148.

## [1.8.125] - 2026-11-10

- Restrict backup credential recovery and protect existing repositories from setup requests made by users with limited access.
- Scope newly issued agent tokens to the issuer's permitted sites and protect trusted tokens from unauthorized rotation.
- Accept Docker, Kubernetes and backup command results only after dispatch and keep completed results intact on retries.
- Preserve pending site recovery notifications across restarts, serialize concurrent checks, and retry only undelivered messages in a partially delivered batch.
- Keep grouped site alerts and recoveries within their configured routing groups.
- Prevent the Linux agent from forwarding Kubernetes credentials across redirects to another origin.
- Fix backup mirror SSH key parsing on systems using musl.
- Wait for a fresh report after rotating an agent token and ignore late setup checks after switching platforms.
- Linux agent 2.69, backup server helper 0.43, mirror helper 0.5, database migration 0148.

## [1.8.124] - 2026-11-10

- Keep proxy credentials out of editor install commands and enforce server-group access for HTTPS backup changes and manual site checks.
- Send credential-bearing checks only to an explicitly assigned agent, and hide URL secrets in new and stored probe diagnostics.
- Restrict Linux agent 2.68 to same-origin redirects for authenticated panel requests and reject non-loopback HTTP lookalikes.
- Restore PostgreSQL ID sequences transactionally so records can be created after an import.
- Retry undelivered maintenance checks and avoid recording a backup timeout after the agent has finished.
- Quote backup and systemd commands safely and report clipboard errors.
- Keep browser tabs in sync on logout and account changes, isolate search history, and ignore stale search responses.
- Use the configured backup volume for repository cleanup and lock removal, with checks that stop commands if storage has changed or is unavailable.

## [1.8.123] - 2026-11-10

- Allow one login attempt at a time from the same source and accept each two-factor code once.
- Keep bot credentials out of Telegram connection and test errors.
- Apply monitor network permissions to location previews, proxy redirects, discovered-domain checks, and TCP or TLS port changes.
- Deliver each Docker, Kubernetes, and backup command to one agent poll. Encrypt temporary backup credentials and clear them after use.
- Keep the dashboard issue queue visible to users with service access. Let users retry when a recheck result is no longer available.
- Save concurrent alert mute and snooze actions without losing other changes. Keep the mute menu attached to the selected alert.

## [1.8.122] - 2026-11-10

- Apply monitor permissions to discovered domains and certificate checks. Direct HTTP, TCP and TLS probes connect to the addresses they validated.
- Scope manual Restic cleanup to an exact host and tag group. Deletion requires a preview for the same snapshot IDs, and merges require matching tags.
- Retire missing-port alerts without stale notifications or escalations. A port that returns can start a new monitoring episode.
- Update port tracking only from complete inventories. Agent 2.67 distinguishes an empty listener list from a collection failure.
- Keep dashboard alerts current when refreshes overlap, preserve recheck results when a refresh fails, and fit site actions on narrow screens.
- Update the backup-server helper to 0.42. Manual snapshot cleanup becomes available after the next scheduled cleanup refreshes its group data.

## [1.8.121] - 2026-11-09

- Close a missing TCP port alert from the dashboard with “Port no longer needed”. The action is logged and affects only that port.
- If the port returns, monitoring starts over and can alert on a future disappearance.

## [1.8.120] - 2026-11-09

- Fix a server list error when a backup mirror reports structured alert state.
- Backup mirror helper 0.4 copies Restic files on hosts with hardened systemd settings and verifies each transferred file.

## [1.8.119] - 2026-11-08

- The dashboard shows a single issue queue with critical issues first.
- Compact section cards filter the queue. Five rows are shown initially, with the rest available on demand.
- Known issues and updates are collapsed by default.
- The backend image includes the Debian security update for zlib.

## [1.8.118] - 2026-11-08

- Docker host-access guidance detects an existing docker-api service in the same Compose project. It explains how to remove direct socket access from the proxy safely and keeps the security warning visible.

## [1.8.117] - 2026-11-08

- Removed new server onboarding reminders from the home page. Onboarding closes automatically 24 hours after the first agent report, or 24 hours after server creation if no report has arrived. You can also close it from the server card.

## [1.8.116] - 2026-11-08

- The home page shows the “Fixed” button only when at least one alert in the row can be rechecked.

## [1.8.115] - 2026-11-07

- New domains appear in a compact, collapsed row on the home page. Open it to preview up to three domains or review the full list.
- Hide the whole row from its options menu, even with the list closed. Turn it back on from Sites.

## [1.8.114] - 2026-11-07

- Home shows a collapsed count of domains that agents found outside monitoring. Expand it to preview up to three domains, add one through the monitoring wizard, or view the full list.
- Hide a domain from suggestions for everyone on the panel, or turn off homepage suggestions in your browser. Restore hidden domains and re-enable homepage suggestions from Sites.

## [1.8.113] - 2026-11-07

- CPU alerts on primary and secondary backup servers exclude I/O wait. CPU charts still show the full reading, and sustained CPU saturation, backup stalls, and disk errors still trigger their respective alerts.

## [1.8.112] - 2026-11-07

- Enable Qdrant backups from Backups > Coverage for single-pod Kubernetes StatefulSets and Deployments. The helper uses a local port-forward to save a full snapshot with collections and aliases before restic runs. Kubernetes snapshots require backup-setup 0.52.
- Set a company name in About > Appearance > Browser tab title. The tab shows the company name first, including on the sign-in page. Leave it blank to show Kervax.

## [1.8.111] - 2026-11-07

- Archive linked backup repositories when deleting one or more servers. Snapshots stay on the backup server, and archived repositories stop raising missing-agent and overdue backup alerts.

## [1.8.110] - 2026-11-06

- Mark a backup size spike as expected in Backups > Runs. The panel clears the warning for that run and keeps it in the chart. Future spikes can still trigger alerts.

## [1.8.109] - 2026-11-06

- PostgreSQL backup coverage shows database names and estimated sizes when inventory is available. It waits for incomplete Docker inventory and rejects a stale host dump request when PostgreSQL runs in a container.
- Backup rows label muted notifications separately from backup status. The tooltip shows what is muted and for how long.
- The backup credentials vault is hidden from the backup page. Saved credentials are retained.
- The IP geolocation attribution moved from the footer to About.

## [1.8.108] - 2026-11-06

- Automatic logo styling now preserves transparent backgrounds on tightly cropped logos in both themes. Images with an opaque background still use a backing plate.

## [1.8.107] - 2026-11-06

- The backup client header shows a compact button that opens the backup server card. The address and port are shown on the backup server card.

## [1.8.106] - 2026-11-06

- Enable Qdrant backups from the Enable backup button in Backups > Coverage.
- Coverage shows an estimate from the Qdrant storage directory before the first snapshot. Update the database inventory helper to 0.18 to collect it. The compressed snapshot size appears after the first backup.

## [1.8.105] - 2026-11-06

- Manage primary backups and incoming second copies from one backup server card. An existing backup server can enable the reserve role in its Incoming copies section. Select repositories to copy in the source server's Second copy tab.
- The backup window warning recognizes completed runs when the systemd start time and the restic metric differ. Active overruns and late finishes still appear.
- Site alerts on the dashboard keep the domain and status readable when space is tight. Recheck, mute and navigation controls wrap within the card.

## [1.8.104] - 2026-11-06

- Enable scheduled Qdrant snapshots for standalone Docker instances in Backups > Coverage, with a choice of dump directory and retention.
- The backup job saves a compressed snapshot of all collections and aliases before the file backup. Coverage shows failures and keeps the last good archive. For recovery, decompress the archive and start a standalone Qdrant with its storage snapshot option.
- Qdrant snapshots require Linux agent 2.66 and backup helper 0.51.
- Updated the bundled DB-IP country database to the November 2026 edition. Country flags still work offline, with a link to the data source in the panel footer.

## [1.8.103] - 2026-11-05

- Database chips open the Databases and storage section and focus the selected engine. Direct links preserve the selection after reload; other service chips open their own sections.
- Qdrant alerts use a compact switch in the Qdrant card header. Save failures are shown beside it, viewers cannot change it, and an enabled setting can still be disabled if Qdrant disappears from the inventory.

- GRE helper 0.3 preserves existing tunnels through temporary authorization failures during panel updates and retries automatically. Only an authenticated explicit disable removes the tunnel; source restrictions remain enforced.

Agent 2.65, Windows collector 0.3.0, other server helpers and database migration 0145 are unchanged.

## [1.8.102] - 2026-11-05

- Second-copy repositories can verify a sample restore weekly on the mirror, using restic content verification and SHA256 comparisons. The Second copy tab shows the date, result and missing or stale verification.
- Recovery passwords stay on the mirror in root-only files. Restore probes have no network access and read the repository without write or delete permissions; each run checks up to five files, not the entire backup.
- Windows servers can monitor selected services. Stopped or paused services trigger one incident; confirmed recovery sends one recovery notification. Missing or stale service data does not clear an incident.
- Qdrant health alerts are opt-in: API failures and collection errors are reported, while normal optimization is ignored. Incomplete or protected metadata cannot confirm recovery.
- The Fixed action for Windows services and Qdrant requires fresh, complete evidence; unknown telemetry cannot close an incident.

Windows collector 0.3.0, mirror helper 0.3 and database migration 0145. Agent 2.65 and other server helpers are unchanged. Existing Windows collectors and mirror helpers need an update to use the new collection and restore probes.

## [1.8.101] - 2026-11-05

- LLM recovery alerts now follow 15 minutes of continuously confirmed health, without the extra hour of delay.
- Missing, stale or incomplete telemetry does not clear an active LLM alert. Failed recovery delivery is retried; successful delivery is not repeated.
- LLM outage messages say "LLM is not responding" and "model is unavailable". Recovery messages say "LLM is responding again"; technical diagnostics remain in the panel and history.

Agent 2.65, server helpers and database migration 0143 are unchanged.

## [1.8.100] - 2026-11-05

- Services now uses a compact matrix: one desktop row per server, three service categories and a +N button for overflow. Search, groups, filters and service details remain available.
- Service chips use locally bundled official brand logos instead of generic symbols.
- Qdrant details show version, collection count, approximate point counts, indexed vectors and collection status. Read-only collection is bounded; protected or unavailable APIs show unknown values without new alerts.

Agent 2.65. Server helpers and database migration 0143 are unchanged.

## [1.8.99] - 2026-11-05

- Services recognizes Qdrant, Milvus, Weaviate and Chroma in Docker and Kubernetes, plus Qdrant, Milvus and Weaviate running directly on a host. Client, exporter and operator images are excluded.
- Vector databases appear under Databases and stores with their deployment location. They count as database engines without prompts to install an unsupported inventory helper.
- The backend image installs the security update for APT.

## [1.8.98] - 2026-11-05

- The backup server card has a dedicated Second copy tab with repository selection, destination setup and copy status.
- Repository selections stay checked while a reserve server is set up. Copying becomes available once the panel receives its readiness report.

## [1.8.97] - 2026-11-05

- Open server alerts remember the highest reported severity. Returning to that level stays quiet. Disk latency sends one alert per incident, even when the slowest disk changes.
- Repository alerts describe newly affected items and skip daily reminders for unresolved failures.
- If part of a server alert batch fails, the scheduler keeps the confirmed deliveries and retries the pending alerts.

## [1.8.96] - 2026-11-05

- On backup servers, disk latency spikes and disk wait stay on the charts. Disk errors still trigger alerts.
- An active transfer alerts after 30 minutes below 25% of its observed rate or an hour with almost no traffic and writes. A confirmed second-copy pull can also report a stall from startup.
- Transfer incidents notify once and send one recovery. Stale repository locks and second-copy problems notify when a new item is affected.

## [1.8.95] - 2026-11-05

- The Repositories tab lets you select repositories with checkboxes and choose a server for their second copy.
- The second server pulls new snapshots after backup. Source deletions leave existing copies intact. This requires mirror-setup 0.2 or later on the second server.
- The source helper 0.41 restricts mirror reads to the selected repositories, including when the source contains symlinks.
- Backup storage warns about free space only when it drops below both 10% and 2 TB.

## [1.8.94] - 2026-11-04

- Backup-server setup shows progress by stage and waits for the agent to confirm the selected storage path.
- Empty backup servers created by the panel can switch from the system volume to another mounted volume and keep the existing credentials and HTTPS certificate. This requires Linux agent 2.63 and backupserver-setup 0.40 or later.
- The Repositories tab distinguishes an empty server from missing statistics and stops offering the installation command when the helper is already installed.
- New backup servers require an explicit storage choice. Refreshing the panel loads the current interface.

## [1.8.93] - 2026-11-04

- The Add Server dialog now uses large Linux and Windows logos. Linux remains selected by default.
- The backup-server dialog matches the panel and picks up helper installation from the next agent report without reopening the dialog.
- New backup servers can store restic repositories on a selected mounted volume. The dialog shows free space and the final directory. Deployment checks that the volume is mounted before creating storage.
- The panel verifies that rest-server responds and displays deployment progress and errors.
- Separate storage volumes require Linux agent 2.63 and backupserver-setup 0.39 or later.

## [1.8.92] - 2026-11-04

### Fixed
- Legacy Linux agents now have a dedicated badge in the server list and details, styled like other server badges.

## [1.8.91] - 2026-11-04

### Fixed
- Windows servers use the same compact external and local address display and OS icon sizing as other servers.
- Windows collector 0.2.1 reports the local interface address. A configured connection IP takes precedence for Windows servers behind NAT.
- Legacy Linux agents are excluded from automatic updates and update warnings, including existing rollouts. They continue reporting metrics.

## [1.8.90] - 2026-11-04

### Fixed
- Windows servers display a platform icon in the list and details. The card shows the Windows collector version without offering Linux agent updates.
- Windows cards and settings show supported metrics and controls. CPU history plots total usage, and Linux-only menus and onboarding checks are hidden.
- Windows servers behind NAT can have a separate connection IP. The card identifies the source of agent reports separately.

## [1.8.89] - 2026-11-04

### Added
- The Add Server dialog now offers Linux and Windows with platform icons. Linux is selected by default.
- Windows setup uses one PowerShell command to download and verify the collector, install automatic reporting and send the first report. The command includes the enrollment credential.

## [1.8.88] - 2026-11-03

### Added
- Windows monitoring collects CPU usage, physical memory and space on mounted fixed volumes. It uses the existing server history and offline/recovery alerts.
- The server setup dialog provides a PowerShell collector and a separate token copy button for Windows.

## [1.8.87] - 2026-11-03

### Fixed
- An expired domain marked "Do not watch" also suppresses site availability alerts and active issue rows. Monitoring continues, and availability alerts resume once the domain is renewed or watching is restored.

## [1.8.86] - 2026-11-03

### Fixed
- An OOM alert already delivered to Telegram or a webhook stays recorded even when another alert in the batch needs a retry.
- If Telegram may have accepted an OOM notification but its response was lost, Kervax logs the uncertain delivery and skips the duplicate. Connection failures before sending still retry.

## [1.8.85] - 2026-11-03

### Fixed
- Kubernetes restart alerts count failures separately from successful container exits. The panel still shows restart history.
- Telegram reports the cause of the latest eligible failure when known. An old database error is never reused for an unclassified restart.
- Repeated database connection failures still trigger alerts, including when successful runs are interleaved.

## [1.8.84] - 2026-11-02

### Added
- Необязательное ограничение источников агентского API: токен привязан к текущему IP
  своего сервера и явно заданным дополнительным адресам для NAT и HTTP-прокси.
  После смены основного IP старый адрес автоматически перестает подходить.
- Поддержка назначенного GRE-адреса и настроенного ретранслятора без доверия
  к адресу из отчета агента. В настройках видны дополнительные источники и состояние защиты.

### Security
- Адрес клиента определяется только через проверенные роли frontend и прокси.
  Поддельный X-Forwarded-For, чужой адрес агента и отсутствующий либо устаревший
  снимок доверенных прокси не дают доступа. Проверка охватывает все серверные
  ручки агента, а установка, публичные артефакты и push-мониторы сохраняют свои правила.

### Changed
- Для включенной защиты добавлены хостовый синхронизатор точных адресов прокси
  и проверки продолжения отчетов действующих агентов при выкладке. Существующие
  установки без явного включения сохраняют прежнюю авторизацию по токену.

## [1.8.83] - 2026-11-02

### Changed
- Полный CI выполняется в main один раз. Выпуск по тегу проверяет успешный CI точного
  коммита, все обязательные jobs и шаги, свежесть до 24 часов и принадлежность репозиторию.
  Отсутствующие, пропущенные, неуспешные и устаревшие проверки блокируют выпуск.
- Устаревшие прогоны CI отменяются автоматически. Кешируются скачивания pip и npm;
  установка зависимостей, тесты и аудиты не пропускаются.
- Проверки секретов и приватных данных, резервные копии с проверкой восстановления
  и живые проверки всех панелей остаются обязательными. Релизные образы сканируются
  на уязвимости и секреты перед публикацией; независимая подготовка идет параллельно.

## [1.8.82] - 2026-11-02

### Fixed
- Производный Docker socket-proxy распознается по подтвержденному происхождению образа
  и строгим ограничениям контейнера. Имя, rollback-тег и непрозрачный хеш не дают исключения.
- Новый необязательный read-only helper проверяет родительский digest, добавленные слои,
  правила API и права при каждом обновлении. Поддерживаются классический и containerd image store;
  допустимы только пустые заглушки сокета, без изменения программы и конфигурации.
- Свежий результат связан с ID контейнера и образом, снимает только предупреждение о сокете.
  Лишние привилегии, права и доступ к хосту сохраняют предупреждения; без полного доказательства
  исключение не действует. Убрано безусловное доверие имени внутреннего Docker-прокси.

### Changed
- Добавлены проверки происхождения, подмены файлов и метаданных, ограничений API,
  устаревших результатов и повторной проверки прав при использовании кеша.
  Агент 2.62 и миграция 0141 не меняются; новый helper docker-origin-setup версии 0.1.

## [1.8.81] - 2026-11-02

### Added
- Ручная полная проверка восстановления MongoDB archive в одноразовом контейнере без сети:
  validate коллекций, отпечатки документов, индексов, пользователей и ролей, включая базы без
  коллекций. Replica set использует oplogReplay; standalone требует подтверждения остановки записи.
- Результат связан с SHA-256 полного архива, immutable image ID и версиями MongoDB/Tools.
  Отдельно показаны успешность restore, валидации и совпадение с необязательным эталоном.
  Лимиты ресурсов, времени и проверенное удаление собственного sandbox; без сырых логов и секретов.

### Fixed
- Пробелы, устаревшие и неполные данные не подтверждают отбой и не закрывают известную проблему.
  Новые критические сбои из доступной части отчета продолжают уведомлять.
- Порядок отчетов и непрерывность подтверждения сохраняются в SQL между перезапусками:
  старый или повторный отчет и длительный простой наблюдения не заполняют выдержку отбоя.
  Перезагрузка и коррекция часов начинают подтверждение заново.
- Выкладка проверяет резервные исходники, логи, образы и миграцию до распаковки; ошибки
  compose up больше не скрываются за tail. Частичная распаковка и отказ сборки возвращают
  прежние исходники, подписи и теги образов. Откат запрещен при неизвестной или измененной схеме.

### Changed
- Добавлены регрессии MongoDB restore, алертов с перезапуском и PostgreSQL persistence,
  прерванной выкладки и отката; выполнены испытания на трех отдельных тестовых ВМ.
  Агент 2.62, серверные хелперы и миграция 0141 не меняются.

## [1.8.80] - 2026-11-01

### Fixed
- Единое ограничение уведомлений: до четырех строк, 480 видимых символов и 150 символов
  в строке. Ссылки и HTML сохраняются; подробности остаются в истории и панели. Правило
  действует для общих, групповых и личных чатов, вебхуков, старых сообщений и правок кнопок.
- Сводки показывают до трех событий с приоритетом критических сбоев и счетчиком остальных.
  Адресация, права, все события истории, кнопки и подтверждения доставки сохраняются.
- Сокращены автобан, группы сайтов, массовые сбои, заметки и пользовательские шаблоны.
  Сырые логи CronJob и команды установки остаются в панели. Эскалации и отложенные копии
  больше не обходят короткий формат. Внешний watchdog отправляет короткую причину сбоя.
- Внешний watchdog учитывает поля heartbeat о зависшем тике и повторных ошибках стадий;
  сохранены выдержка перед тревогой и отсутствие повторов до восстановления.

## [1.8.79] - 2026-11-01

### Fixed
- Сводка покрытия в уведомлениях занимает три строки: число серверов, суть и не больше
  трех имен со ссылками. Команды и полный список остаются в панели и истории алертов.
  Длинный пользовательский шаблон также сохраняется в истории, а не раздувает сообщение.
- Отсутствие helper для ручной перепроверки больше не вызывает сводку о потере мониторинга
  на всем парке. Подсказка установки остается в панели; реальные пробелы покрытия
  уведомляют с прежней выдержкой и сохраняемым суточным ограничением.

## [1.8.78] - 2026-11-01

### Fixed
- Переход со старой истории памяти сохраняет суточные минимумы и действующий алерт:
  первое получение UID пода не считается его заменой. Подтвержденная смена UID начинает
  отдельную серию, а временное отсутствие UID не стирает известную привязку.

## [1.8.77] - 2026-11-01

### Added
- На главной появилась команда «Исправил»: панель запрашивает свежую проверку источника,
  убирает подтвержденно исправленные алерты и показывает «Проблема осталась» либо
  «Не удалось проверить». В группах каждый объект проверяется отдельно; результаты
  и очередь сохраняются между процессами и перезапусками панели.
- Управляемые дампы MongoDB из раздела «Покрытие»: каталог, ротация, порог свободного
  места и статус первого запуска или ошибки. Native и Docker используют полный archive;
  replica set включает oplog. Для standalone требуется приостановить запись.
  Sharded-кластеры и дампы MongoDB из Kubernetes этим способом не поддерживаются.

### Fixed
- Ручная перепроверка не принимает старый или неполный ответ за восстановление, не
  затирает более новый автоматический результат и не скрывает повторную проблему.
  Проверки бэкапов используют отдельную read-only инспекцию без запуска дампов и повторов.
- Ошибка публикации дампа сохраняет предыдущие копии и не запускает ротацию. Пароли
  MongoDB передаются через закрытый config и не попадают в argv или диагностический вывод.
- Исчезнувшие pod не создают активный mem_leak по сохраненной истории при полном
  свежем инвентаре. Неполный список, локальное усечение и ошибки API не доказывают отбой.
  Known закрывается после подтверждения отсутствия, новый UID начинает отдельную серию.
- Прогноз памяти использует метрики фактической worker-ноды; без свежих метрик прогноз
  отсутствует. Локальные нагрузки объединяются только при подтвержденном совпадении ноды.

### Changed
- Агент 2.62, backup-helper 0.50, read-only helper recheck-setup 0.1 и миграция 0141.
  Старые компоненты получают подсказку об обновлении; неподдерживаемые принудительные
  проверки отмечены явно. Новые root-, PostgreSQL- и browser-регрессии дополняют CI.

## [1.8.76] - 2026-11-01

### Security
- Кнопка выхода отзывает JWT на сервере до закрытия локального входа. При обрыве связи
  локальный вход закрывается, зависший запрос ограничен пятью секундами. Возврат из просмотра
  чужой учетки завершает только этот просмотр и сохраняет обычные сессии обеих учеток.

### Fixed
- backup-setup 0.49: PostgreSQL-дамп не завершается успешно без баз, если имя пользователя
  отличается от имени базы. Служебная база выбирается явно; ошибка globals, списка баз
  или отдельного pg_dump останавливает запуск. Неполная копия удаляется, предыдущая сохраняется.
  Имена со специальными символами передаются целиком, коллизии имен файлов не перезаписывают дампы.
- Refresh обновляет только точное штатное тело прежнего PG runner, сохраняя ручные изменения
  и права отключенных сценариев.
- Проверка восстановления отвергает поврежденный gzip и ошибочный SQL ролей PostgreSQL.
  Временный bootstrap существует только в изолированном контейнере; диагностика globals
  не раскрывается, закрытый временный лог удаляется после проверки.

### Changed
- PostgreSQL читает последние статусы мониторов через существующий индекс без сортировки
  всей истории общего окна. На синтетическом стенде с 550 мониторами медиана API overview
  снизилась с 512 до 89 мс, открытия страницы в браузере - с 915 до 452 мс.
  Результат запроса и временное окно сохранены; новых индексов и изменений схемы нет.
- Добавлены регрессии PG runner, проверки восстановления и запроса последних статусов,
  а также сценарии ролей и выхода в настоящем браузере. Новые root- и PG-тесты включены в CI.

## [1.8.75] - 2026-10-31

### Security
- SQLite: удаление и повторное создание того же имени с повторно выданным id больше не возвращает
  доступ старому обычному JWT. Поколение отзыва токенов сохраняется отдельно от удаляемой учетки,
  в той же транзакции; новая учетка начинает с более новой версии токена.
- Сохраненная информация об отзыве не откатывается при восстановлении старой конфигурации из бэкапа.
  Обновление не отзывает сеансы других действующих учеток и не ослабляет проверки JWT.
- Устаревший запрос удаления не удаляет другую учетку, получившую тот же id: проверяются id и имя.
  Смена пароля атомарно проверяет исходные id, имя и версию токена; конкурентный logout или
  пересоздание учетки не дает старому запросу переписать новый пароль и получить действующий JWT.

## [1.8.74] - 2026-10-31

### Security
- Статус задачи настройки бэкапа доступен только учеткам, которым виден соответствующий сервер.
  Сырые логи шагов скрыты от viewer без права чтения логов. Окна обслуживания учитывают
  не только группы объектов, но и открытые учетке разделы.
- Токены входа под чужой учеткой привязаны к id обеих учеток. Удаление любой из них закрывает
  связанные сессии; пересоздание того же имени не возвращает старому токену доступ.
- Карта зависимостей и поиск маскируют для viewer секреты в адресах мониторов. Имена query-параметров
  перед проверкой декодируются, поэтому кодирование имени token не обходит маскирование.
- Установка дампов бэкапа (backup-setup 0.48) проверяет всю иерархию каталога назначения, включая стандартный путь.
  Небезопасные каталоги и симлинки не используются для записи или смены прав от root.
- Обновлены Vite и source-map-js. Агент 2.61 собирается Go 1.27.3; pip с его встроенными
  библиотеками удаляется из runtime-образа после установки приложения.

### Changed
- Проверки зависимостей и сканирование HIGH/CRITICAL с доступным исправлением больше не
  информационные: находка или ошибка сканера останавливает CI. Проверяются оба runtime-образа.
- Релиз по тегу проходит тот же CI, что main и PR, а перед отправкой в GHCR сканируются именно
  собранные для публикации образы. Тесты backend выполняются на Python 3.12 и 3.14, миграции - на 3.14.

## [1.8.73] - 2026-10-31

### Security
- Root-helper workers-setup 0.5 приводит поля времени, PID и кода выхода от supervisord/pm2 к каноническим
  десятичным числам до арифметики bash. Непривилегированный пользователь или процесс в контейнере больше
  не может выполнить команду от root через подставленное значение `now` или `start`, а `08` и `09` не
  останавливают helper как ошибочные восьмеричные числа.
- queues-setup 0.6 квотирует имена схем и таблиц из каталогов PostgreSQL и MySQL/MariaDB. Имя таблицы с
  кавычкой, бэктиком и дополнительным SQL больше не выполняется с правами учетной записи инвентаризации.
- fpm-setup 0.4 принимает за мастер только процесс php-fpm: root на хосте или процесс контейнера. Конфиги,
  include, timezone и error_log контейнера открываются host Python по одному компоненту через закрепленные
  файловые дескрипторы и `O_NOFOLLOW`; подмена каталога или симлинка во время чтения не выводит helper из
  root контейнера. Без host Python контейнерный FPM пропускается безопасно, host FPM продолжает работать.
- autoban-setup 0.2 берет адрес из последнего поля X-Forwarded-For только когда webserver-setup 0.30 отметил,
  что это поле в log_format действительно последнее. В стандартном combined-логе User-Agent с
  чужим IP больше не превращается в адрес для бана.
- Удаленная сборка подписанного агента больше не отключает проверку SSH host key. Ключ выбирается штатным
  OpenSSH config или явно через `KERVAX_BUILD_SSH_KEY`; имя локального ключа в репозитории не хранится.

## [1.8.72] - 2026-10-30

### Fixed
- Ложное "конфиг caddy не проходит проверку" (helper webserver-setup 0.29): проверка конфига повторяет
  работающий сервер. Helper находит процесс caddy, nginx или haproxy на хосте или в контейнере и берет
  окружение из его /proc/<pid>/environ, путь конфига и флаги из командной строки (caddy --config/--adapter/
  --envfile, nginx -c/-p/-e, haproxy -f/-C). В docker exec передаются только имена переменных, значения в
  argv не попадают. Хостовый сервер проверяется, только если он запущен на самом хосте, caddy без
  --config (docker-proxy, file-server) не проверяется.
- Тест алерта GRE падал в зависимости от времени суток.

### Changed
- Privileged-контейнер, внутри которого работает docker (CI собирает образы), больше не дает совета убрать
  privileged, алерта и пункта в "Требует действий". Вместо него серая заметка "Docker внутри контейнера" с
  цифрами и советом sysbox-runc или отдельной ВМ, кнопка "знаю, так надо". Если dockerd поднят, но без дела,
  совет остается с цифрами, если docker внутри нет - сразу убрать privileged. Агент 2.60 отдает поле dind:
  dockerd в cgroup контейнера, его CPU, контейнеры внутри сейчас и раньше. Со старым агентом как раньше.

## [1.8.71] - 2026-10-30

### Fixed
- Ложный алерт "PHP-FPM не справляется" (helper fpm-setup 0.3): у двух контейнеров с одним путем лога FPM
  внутри (например /var/log/php7.4-fpm.log) позиция чтения была общей, лог второго перечитывался с начала
  каждую минуту, и старые "reached pm.max_children" недельной давности считались заново, за час набиралось
  60+ упоров. Теперь позиция хранится по контейнеру и пути, строка засчитывается по своему времени и только
  если она новее последней посчитанной из этого лога, новый лог читается с конца. Время строки берется из
  лога Docker и пода, а в файле внутри контейнера - по его поясу (TZ или /etc/localtime).
- При обновлении helper'а старые позиции и счет упоров за сутки сбрасываются один раз: в них могли сидеть
  пересчитанные старые строки.

### Changed
- В тексте беды PHP-FPM, в коротком алерте и в разделе PHP-FPM видно, когда пул уперся в pm.max_children
  последний раз: "последний раз 5 мин назад".

## [1.8.70] - 2026-10-30

### Added
- "Починили" у пунктов "Что сломано" на главной (✅ рядом с 📌 и 🔕), у строк сводки в карточке сервера и
  кнопкой "✅ Починили" под алертом в Telegram. Алерт закрывается сейчас, а не после выдержки отбоя: в чат
  уходит отбой "починили" с тем, кто отметил, и комментарием, если его написали; строка с главной пропадает
  сразу. Запись в журнал действий и в хронологию сервера.
- Для бед, которые считаются по окну, отметка начинает счет заново: перезапуски контейнеров и подов за
  сутки, OOM, юнит в цикле перезапусков, быстрый цикл контейнера, 5xx за 15 минут, авария в логах, упавшие
  Job, ошибки ввода-вывода диска. Что было до отметки, больше не в счет ни в алерте, ни на главной (раздел
  карточки помнит сутки как есть). Повторилось после отметки и снова набрался порог - алерт приходит как
  обычно, сразу, не как "тихий повтор" прошлой тревоги.
- Для бед по состоянию (диск полон, юнит лежит, под не поднимается, CPU, очередь, воркер, база и т.п.)
  панель не врет: если беда все еще видна, отметка не ставится, окно пишет "Еще не починено" и что именно
  видно, и предлагает отметить известной проблемой. Если беды уже нет, а алерт держит выдержка отбоя или
  удержание, он закрывается сразу. Недоступность, сроки, бэкапы, проверки доступа и портов кнопки не имеют:
  там "починено" скажет следующая проверка.
- Отметка "починили" снимает известную проблему того же вида и живет сутки.

## [1.8.69] - 2026-10-30

### Added
- Алерт "GRE до панели не работает": сервер на связи, GRE включен и туннель после включения уже работал, а агент
  10 минут подряд ходит в панель напрямую. На прямом пути DPI режет соединения, и отчеты могут теряться, поэтому
  важно отличать "лежит туннель" от "лежит сервер". Разовый откат агента (4 с без ответа и 2 минуты напрямую)
  не в счет, отбой - когда агент снова ходит туннелем и это продержалось. Отдельно, тем же алертом: хост панели
  не поднял свою сторону туннеля (ops/gre-sync.sh ответил err в gre_tunnels.applied), красный, если агент уже
  напрямую, и предупреждение, пока агент еще ходит туннелем. Если сервер не на связи целиком, этот алерт не
  шлется: про сервер говорит "недоступен". В Telegram коротко ("GRE до панели не работает", "Сервер жив, агент
  ходит напрямую, отчеты могут теряться"), в панели - причина (туннель не ответил агенту, helper давно молчит,
  нода за NAT, ошибка хоста) и что проверить: kervax-gre на сервере, gre-sync на хосте панели, не режет ли
  провайдер GRE (proto 47). Виден в "Что сломано" и в замечаниях раздела Сеть, ссылка ведет на карточку
  "GRE до панели", глушится в настройках сервера и кнопкой в Telegram как остальные.
- Отметка "отчет через туннель" сбрасывается, когда GRE включают заново: пока новый туннель ни разу не
  заработал, это настройка, а не авария.

### Fixed
- Свежая нода с сайтами больше не получает через несколько минут после установки "helper'ы: обновить -
  autoban-setup не стоит". Условие autoban-setup на ноде смотрело на карту логов web-logs.tsv, а ее пишет
  таймер webserver-setup только после первой отработки: установщик и плейбук проверяли условие раньше, autoban
  пропускался, потом карта появлялась, и панель его просила. Теперь условие - работает nginx (на хосте, в
  контейнере или поде), тот же признак, по которому webserver-setup собирает карту, и autoban ставится в том же
  заходе. Панель просит его там же: агент видит nginx, в web-rate есть логи nginx (строки Caddy не в счет,
  логов у них нет) или helper уже присылает отчет. selfcheck не пропустит условие helper'а, которое смотрит в
  /var/lib/kervax: там продукт таймеров, при первой установке его еще нет. Нода, где nginx есть, а autoban не
  стоит (карта была пустой), один раз попадет в "обновить" и получит его прогоном плейбука.

## [1.8.68] - 2026-10-29

### Fixed
- Ноды с MTProto, Xray, 3x-ui, Squid, 3proxy, sing-box или Headscale без VPN-туннеля больше не висят в
  "Требует действий" и в группе ansible kervax_outdated из-за helper'а vpnflow-setup. Панель просила его по
  тому же признаку, что и vpn-setup (на сервере что-то раздает VPN или прокси), а условие helper'а на ноде
  требует интерфейс wg/awg/tun/tap или контейнер AmneziaWG, WireGuard, OpenVPN: плейбук на таких нодах ничего
  не ставил и писал "Не подошли этой ноде: vpnflow-setup". Теперь панель смотрит то же, что условие: интерфейсы
  хоста и имена и образы работающих контейнеров. Тест сверяет признаки панели со строкой KERVAX_SETUP_WHEN.

## [1.8.67] - 2026-10-29

### Changed
- GPU: плашка "Xid за сутки" оранжевая или красная, только пока есть ошибка после последней загрузки драйвера или
  карта ждет сброса. После сброса карты (перезагрузка модуля nvidia или драйвер заново принял карту) она сразу
  серая и остается счетчиком истории, а не держится цветом до конца суток.

## [1.8.66] - 2026-10-29

### Added
- Видно, что сервер ходит в панель через GRE: в шапке карточки рядом с адресом плашка "через GRE", в списке
  серверов маленькая "GRE". В подсказке с каких пор агент ходит туннелем, интерфейсы и адреса с двух сторон,
  адрес хоста панели, сеть и MTU, жив ли туннель. Если GRE включен, а последний отчет пришел напрямую, плашка
  "GRE: напрямую" и причина: туннель не ответил агенту, хост панели свою сторону не поднял, нода за NAT и т.п.
  Пока helper не поставлен - серая "GRE настраивается". Без алертов.
- Раздел Сеть: карточка "GRE до панели" - путь последнего отчета и с каких пор, жив ли туннель и когда helper
  проверял его, когда был последний отчет через туннель, замеры кусков по 100 КБ, адреса, MTU, connect= агента,
  фаервол на сервере и на хосте панели.
- Копии алертов в основной чат можно выбирать по группам: в "Алерты" -> "Чаты и группы" клик по
  "Основной чат" в строке группы со своим чатом выключает или возвращает копию ее алертов. Переключатель
  "все алерты / только остальное" остается значением по умолчанию.
- Пауза копий в основной чат на 2 часа, до утра или пока не включат: кнопкой в окне алертов (сразу, без
  сохранения) и командой /copies в основном чате, если включены кнопки бота. Время вышло - копии
  возвращаются сами, пауза и ее срок видны в окне.
- Во время паузы критичное (сервер недоступен, критичный уровень) все равно приходит в основной чат: без кнопок
  бота сразу, с кнопками - если в чате группы за 10 минут никто не нажал "взял". Отбой такого алерта
  тоже приходит в основной чат.

## [1.8.65] - 2026-10-29

### Changed
- GPU: совет при Xid 62 - сначала остановить процессы на карте и перезагрузить модуль nvidia
  (rmmod/modprobe), без nvidia-smi -r и без перезагрузки ВМ. Драйвер отпускает карту и поднимает ее
  заново, микроконтроллер оживает, простой - минуты. Перезагрузка хоста гипервизора (на железе - сервера)
  только если после этого RmInitAdapter failed или карта не видна. То же в плашке "ждет сброса GPU" и в
  Telegram.
- GPU: "Драйвер NVIDIA не отвечает" - только если nvidia-smi молчит дольше 5 минут. Пока модуль nvidia
  перезагружают, в журнале таймаут RISC-V и assert osinit.c, это шум выгрузки, а не авария (helper
  gpu-setup 0.5).
- GPU: после перезагрузки модулей nvidia Xid до нее закрыты, если драйвер заново принял карту и ее
  показания ожили (модуль nvidia при этом может не выгружаться). Плашка "ждет сброса GPU" уходит, у
  ошибки в карточке пометка "карта сброшена" (helper gpu-setup 0.5).
- GPU: драйвер не поднял карту (RmInitAdapter failed) - в тексте сказано, что нужна перезагрузка хоста
  гипервизора на ВМ или сервера на железе.

### Upgrading
- Helper gpu-setup 0.5 (сброс перезагрузкой модуля и выдержка "драйвер не отвечает"), ставится плейбуком kervax_helpers.yml на kervax_outdated.

## [1.8.64] - 2026-10-29

### Changed
- GPU: одиночная ошибка Xid 62 теперь предупреждение "мониторинг GPU слеп, нужен плановый сброс", а не
  красное "нужен сброс GPU". Упал внутренний микроконтроллер карты: nvidia-smi отвечает, но температура и
  нагрузка застыли, а приложения на карте обычно работают дальше - в тексте сказано проверить сервис.
  Красным Xid 62 становится, только если на той же карте есть Xid 79, 48 или 119 или не отвечает
  LLM-сервис на ней. Застывшие показания nvidia-smi при Xid 62 объясняются им и отдельной тревогой больше
  не идут; перегрев, загрузка в плашке и графики по такой карте не считаются сразу.
- GPU на виртуальной машине: советы про сброс карты (Xid 48, 61, 63, 95, 119, 120, 140, 154, сбойная
  память) говорят сбрасывать перезагрузкой хоста гипервизора и не сбрасывать из гостя - на ВМ с пробросом
  nvidia-smi -r или перезагрузка изнутри роняет ВМ. То же в плашке "ждет сброса GPU" и в Telegram.
- Плашка GPU в списке серверов красная только при аварии, предупреждения ее больше не красят.

## [1.8.63] - 2026-10-29

### Added
- VPN на сервере: бейдж в списке и в шапке карточки с тем, что сервер раздает ("VLESS, AmneziaWG, OpenVPN",
  "MTProto, Squid"), подсказка с контейнерами, портами и числом клиентов, клик ведет в новый раздел карточки VPN.
  Определяется по образам работающих контейнеров и интерфейсам хоста, нового агента не нужно. Клиент меша
  (Tailscale на обычной ноде, туннель wg с неизвестной ролью) виден только в шапке карточки, пунктиром. Поиск в
  списке понимает "vpn", "amnezia", "vless", "tailscale".
- Клиенты VPN в разделе VPN: имя, адрес в туннеле, когда был на связи, сколько скачал и отдал, откуда
  подключен. Собирает новый helper vpn-setup (AmneziaWG и WireGuard, 3x-ui, Xray, OpenVPN, sing-box,
  Headscale), ключей и конфигов клиентов в отчете нет. Панель просит helper только там, где сервер раздает VPN.
- Клиенты VPN: кто, похоже, качает торрент и кто качает очень много. Новый helper vpnflow-setup раз в минуту
  читает conntrack в сетях с VPN-интерфейсом (на хосте или в контейнере, как у Amnezia): по внутреннему адресу
  клиента потоки, UDP и разные адреса на высоких портах мимо обычных служб. Алерт "Похоже, качает торрент",
  когда у клиента от 80 таких адресов держится 10 минут из 15; в алерте имя клиента, внутренний адрес, откуда
  подключен, признаки и трафик. Алерт "Клиент VPN качает очень много" - больше 30гб за 3 часа, отбой при
  половине. Заглушка по клиенту на день, неделю или постоянно - в разделе VPN. Клиенты Xray по conntrack не
  видны (соединения открывает сам xray), у них только трафик.
- Проверка изнутри для сайтов за белым списком без правки вайтлиста (агент 2.59). Прокси опубликован не на
  localhost, а на одном из адресов сервера - агент пробует порт сайта на своих адресах: первым тот, куда
  резолвится домен, по https - с сертификатом на этот домен. Белый список caddy или nginx не пускает и сам
  сервер - агент находит бэкенд сайта в конфиге прокси (метки caddy-docker-proxy, admin API caddy, Caddyfile,
  nginx) и спрашивает его напрямую с тем же Host, сертификат снимает с самого прокси. Как проверено, видно
  в мониторе, в "Проверить сейчас", в алерте и строкой "изнутри: ..." в мастере "Домены, найденные на серверах":
  "через адрес 203.0.113.6", "контейнер app-1:80 в обход caddy". Прокси не принимает соединения - монитор красный.

### Upgrading
- Агент 2.59 (проверка изнутри через свои адреса сервера и в обход прокси).
- Новые helper'ы vpn-setup и vpnflow-setup ставятся плейбуком kervax_helpers.yml на ноды из kervax_outdated.

## [1.8.62] - 2026-10-29

### Fixed
- Тесты больше не зависят от сегодняшней даты: история автобана и "не на связи" при нехватке памяти считались
  от текущего времени, а даты в тестах были зашиты, и через месяц тесты начали бы падать сами. Проверено
  прогоном всех тестов с часами, сдвинутыми на годы вперед. Поведение панели не изменилось.

## [1.8.61] - 2026-10-29

### Changed
- Упавший man-db.service (ежедневная пересборка индекса man) больше не алертит и не попадает в "Что сломано",
  как fwupd-refresh и новости motd: он сам повторит на следующий день. В разделе юнитов виден как есть.

## [1.8.60] - 2026-10-29

### Added
- Заглушить один диск: в карточке сервера (Диск -> Здоровье дисков) у диска с поломкой кнопка "заглушить диск".
  Глушится только этот диск (по серийнику) и только то, что у него есть сейчас: стало хуже (ошибок больше, запас
  ячеек ниже, предупреждение NVMe, SMART FAILED, диск пропал или выпал из массива) - заглушка снимается сама и
  алерт приходит с причиной. Второй диск и массивы алертят как обычно. Диск заменили - заглушка уходит сама.
  Заглушенный диск не красный, с пометкой "заглушен: ошибок носителя 8, вернется, если станет больше" и кнопкой
  "вернуть"; в заглушках сервера видно, есть ли сейчас то, что она глушит.

### Changed
- Сервер, у которого кончилась память, больше не молчит до зависания. Когда свободной памяти у всего сервера не
  больше 10% и процессы стоят (давление памяти или чтение страниц с диска), "Сервер задыхается" приходит через
  3 минуты, а не через общую выдержку, с тем, кто ест память. Распорядок такой эпизод не придерживает. Повод:
  две сборки Gradle за семь минут положили сервер на 10 минут, swap был забит заранее, OOM-killer не сработал,
  а пришло только "не на связи".
- "Не на связи" после нехватки памяти приходит на три минуты раньше и с последними метриками перед пропажей:
  память, swap, PSI, load и кто ел память. То же видно на главной и в хронологии. Отбой называет причину: был
  ли OOM, перезагружался ли сервер, кто ел память. Агент 2.58 шлет major faults сервера и владельцев процессов в
  топе памяти.
- Упавший юнит systemd больше не будит на первое падение: задание по таймеру - если лежит дольше 30 минут или
  упало второй раз подряд, демон - если лежит дольше 10 минут, не стартующий вообще (start-limit-hit) - сразу.
  Поднялся сам до выдержки - ни алерта, ни отбоя "упавших юнитов нет". Раздел и "Что сломано" показывают
  упавший юнит сразу, как раньше.

### Upgrading
- Агент 2.58 (major faults и владельцы процессов для причины нехватки памяти). Без него признак работает по
  PSI и памяти контейнеров.

## [1.8.59] - 2026-10-29

### Added
- Сервер разработки: в настройках сервера переключатель "Прод / Разработка". На сервере разработки поведение
  приложений (перезапуски подов и контейнеров, упавшие Job и CronJob, воркеры, очереди, кроны, базы, ошибки в
  логах, 5xx, юниты) не шлется в Telegram, а в панели видно серым с пометкой "разработка" и не попадает на
  главную. Недоступность, диск, память и OOM, бэкапы, безопасность и сертификаты будят как обычно. Для имени
  или группы с -dev, -stage, -test панель подсказывает пометку, но сама ее не ставит.

### Changed
- Ночной дамп базы (pg_dump, pg_restore, pg_basebackup, pgBackRest, mysqldump и др.) больше не дает алерт
  "транзакция висит" или "транзакция идет": дамп держит одну транзакцию весь прогон и между таблицами
  простаивает в ней. Панель помнит, сколько и когда дамп обычно идет, и пишет, только если он идет вдвое и на
  два часа дольше обычного, начался днем не в свое время или идет 12 часов. Ждущие блокировку - как раньше, в
  строке видно идущий дамп.
- Воркер "падает и поднимается" алертит, только если так держится полчаса. Пара перезапусков, которые прошли
  сами, больше не дает ни тревоги, ни "воркеры снова работают". Не запускается - сразу, как раньше.
- Сервер ждет диск, пока на нем идет свой бэкап (задание запущено или стартовало за последний час, дамп базы),
  и на резервном сервере бэкапов: алерт через 6 ч, как на сервере бэкапов. В карточке "Давление" объяснено,
  почему алерта нет. Повод: холодная копия бэкапов на сетевом хранилище каждое утро по 4 часа присылала
  красную тревогу.

## [1.8.58] - 2026-10-29

### Added
- Резервный сервер бэкапов: вторая копия выбранных restic-репозиториев с одного или нескольких
  серверов бэкапов. Резервный сам раз в сутки забирает копию по SSH учеткой kervax-mread, которая на
  основном может только читать разрешенные ему репозитории. Взломав основной сервер бэкапов, клиента
  или панель, копию не удалить: файлы сверяются с хешем и не перезаписываются, удаленное на основном
  держится 30 дней, массовая пропажа снапшотов замораживает копию до решения root на резервном.
  Выбор в карточке репозитория ("Копия на резервном"), сводка в Бэкапы -> "Резервные серверы",
  алерт "копия не обновляется". Нужны агент 2.57, backupserver-setup 0.38 и новый helper mirror-setup.
- Заглушки знают, есть ли сейчас то, что они глушат: рядом с каждой "тихо 2 дн" или "сейчас есть: под
  shop/web перезапускается" - на главной, в карточке сервера (раздел "Алерты") и в "Заглушено" раздела
  Серверы. Там же отбор "Тихо" и кнопка "вернуть все, где тихо".
- Временная заглушка, под которой проблемы нет сутки, снимается сама. В Telegram ничего, запись в журнале.
- Временная заглушка от суток кончилась, а проблема осталась: алерты не летят пачкой в минуту окончания.
  На главной строка "Заглушка кончилась, а проблема есть" с тем, что сейчас, и кнопками "на день",
  "на неделю", "насовсем", "вернуть алерты". Пока не стало хуже, панель молчит; стало хуже (новый под,
  уровень выше) - алерт как обычно; проблема ушла - строка пропадает сама. Короткие заглушки из Telegram
  ("1 ч", "до утра") срабатывают в срок, как раньше.
- Базы в подах Kubernetes видны в инвентаре: PostgreSQL, ClickHouse и Redis (MySQL и раньше), helper
  dbstat-setup 0.17 заходит в под на своей ноде, прав в кластере не нужно. Если базу в поде опросить не
  удалось, в карточке написано почему: нет nsenter, нет клиента в образе, нужен пароль, не ответила; под на
  другой ноде - какой. pg_stat_statements для базы в поде: команды через kubectl, размер баз в подах в "Покрытии".

### Changed
- Блок на главной "заглушено целиком" стал "заглушено на время" и показывает только заглушки со сроком,
  в свернутом виде - имена серверов. Заглушки насовсем - осознанное решение: они живут в карточке и в
  "Заглушено", сами не снимаются и не напоминают.
- Износ SSD по паспорту больше не поломка: NVMe с Percentage Used за 100% и чистым SMART - исправный диск,
  полоса износа серая, в карточке заметка "ресурс по паспорту выработан, ошибок нет"; износ и прогноз до 90%
  не идут ни в алерт, ни в "Что сломано", пункт "запланируйте замену" с главной убран. Тревога по признакам:
  запас ячеек на пороге или до 20%, ошибки носителя NVMe, новые ошибки чтения/записи в журнале ошибок NVMe,
  Critical Warning с расшифровкой битов, SMART FAILED (у SATA SSD только по остатку ресурса - заметка).
  Зеркало, где все диски выработали ресурс: заметка "проверьте бэкап". Открытый алерт только про износ
  закрывается молча, без "диски снова в порядке". helper diskhealth-setup 0.5: какие атрибуты провалили
  SMART, журнал ошибок NVMe (ошибки админ-очереди не в счет).
- Ключи от хоста: контейнер, который стартует от root только ради entrypoint (chown, потом setpriv/gosu на uid
  приложения с no-new-privileges), больше не красный из-за cap_add DAC_READ_SEARCH и подобных. Агент 2.57
  смотрит права главного процесса: не root, опасных caps в CapEff/CapPrm нет, NoNewPrivs=1 - вместо тревоги
  серая строка "Права только на старт". Root, оставшиеся caps или нет no-new-privileges - красное, как было.
  Старый агент - как раньше.
- Доступы: "как отключить" заброшенную учетку теперь одно действие "Отключить учетку" одной командой
  (блокировка и перенос ключей вместе), проверка "ничего не работает" перед ним мелко, а "Если понадобится
  вернуть" и "Удалить совсем" (необратимо) свернуты и раскрываются по клику. У root та же подача, логика прежняя.

### Fixed
- Доступы: чипы учетки ("пароль заблокирован") больше не наезжают на дату входа на узкой карточке.

### Upgrading
- Агент 2.57 (права процесса контейнера, резервный сервер), helper'ы diskhealth-setup 0.5, dbstat-setup 0.17,
  backupserver-setup 0.38 и новый mirror-setup 0.1 (на резервный). Без них панель
  работает как раньше в этих местах.

## [1.8.57] - 2026-10-29

### Fixed
- Ночной бэкап, начатый до полуночи (расписание 23:30, окно до 8:00), больше не "не уложился в окно" сразу после
  старта. Проверка смотрела только на час "сейчас": в 23:35 час 23 больше 8. Дедлайн теперь - ближайшие 8:00
  после старта.
- Агент, поставленный руками новее раскатываемой версии, больше не висит в "Обновлениях" с "обновление агента
  отклонено - панель просит 2.55, а подписан 2.56" при всех агентах на свежей версии. Цель не новее агента
  снимается с первым отчетом, а старый отказ от нее не показывается (агент помнит его текст до перезапуска).

## [1.8.56] - 2026-10-28

### Changed
- Окно установки, путь "Через GRE": выбор карточки больше ничего не включает, GRE включает кнопка "Включить GRE" в
  ней. После включения видны шаги с полосой и временем ожидания: GRE включен (сеть туннеля), хост панели поднимает
  свою сторону (обычно до 2 минут), команда готова. Если что-то не так - что именно и что проверить на хосте
  панели, в том числе новый случай "хост перечитал список, а туннель не поднял" вместо вечного ожидания.
- GRE, включенный в окне, выключается сам, если уйти на другой путь или закрыть окно до установки агента.
  Включенный раньше окно не трогает: на других путях пишет, что агент уйдет в туннель, и дает кнопку "Выключить GRE".
- Подсказка "Агент не достает до панели?" упоминает GRE.
- После установки через GRE панель первые 20 минут не зовет ставить helper gre-setup командой: его ставит
  установщик. Блок "Нужно действие на сервере" появится, только если helper так и не встал.

## [1.8.55] - 2026-10-28

### Changed
- Отказ Telegram при отправке алерта и в кнопке "Тест" пишется понятно: что не так и что сделать, исходный ответ
  Telegram остается в скобках. Например "бот не состоит в чате -100...: добавьте его в группу, а в личке откройте
  бота и нажмите Start (HTTP 400: Bad Request: chat not found)" - типично после смены токена. Так же разобраны
  заблокированный бот, бот удален из группы или не участник, нет прав писать или публиковать в канале, группа
  стала супергруппой (с новым id), неверный или отозванный токен. Незнакомый отказ показывается как раньше.

### Fixed
- Учетка только для просмотра без галки "может читать логи" больше не роняет "Сервисы" и карточку сервера: путь
  лога в потоке запросов и строки упавших юнитов ей не отдаются, подпись лога берется из пода, сайтов или файла.
- Вкладка, открытая до обновления панели, больше не пишет в журнал ошибки старого интерфейса на данных новой
  версии: упавший экран сам перезагружается на новую сборку, один раз.
- Логотип и пульс для сторожа пишутся через свой временный файл, как список адресов агентов с 1.8.26: общее имя
  .tmp у нескольких воркеров давало гонку.
- Сводка ошибок 5xx сайта больше не отдает последние строки access-лога учетке только для просмотра без галки
  "может читать логи" (в URL бывают токены), как и выгрузка строк. Счетчики, коды и пути остаются.

## [1.8.54] - 2026-10-28

### Fixed
- Перезапуски подов на выкатке больше не дают пару "поды перезапускаются" / "поды больше не перезапускаются".
  Панель помнит, когда впервые увидела под или когда он пересоздан: перезапуски нового пода первые 30 минут не
  алертят, а пока рядом работает и готов под прошлой ревизии того же деплоймента (хеш ReplicaSet в имени) - час.
  Падает и после выдержки - выкатка зависла, алерт как раньше со всеми перезапусками; затих - стартовые
  перезапуски в счет не идут. Под, которого уже нет в отчете (его убрала следующая выкатка), алерта не дает.
  "Не поднимается под" новой ревизии при живой прошлой тоже ждет час, без прошлой ревизии - как раньше.
  Старые стабильные поды алертят как раньше. В разделе "Перезапуски" у нового пода написано, до скольки ждем.

### Changed
- Зависшая выкатка приходит алертом примерно через час вместо нескольких минут (константы `YOUNG_S`,
  `ROLLOUT_S`, `CONT_S` в `backend/app/restarts.py`).

## [1.8.53] - 2026-10-28

### Added
- Окно команды установки: пятый путь "Через GRE" для ноды, чье соединение с панелью DPI замораживает после ~16кб.
  Выбор включает серверу GRE до панели (своя /30, как галочка в настройках), неизвестный публичный IP просит там
  же. Команду окно выдает, только когда хост панели поднял свою сторону туннеля, а пока нет - пишет почему
  (ops/gre-sync.sh не стоит, давно не отвечал, еще поднимает, ошибка). Команда до первого запроса в панель
  поднимает на ноде kervax-gre теми же параметрами, что helper (mtu 1476), открывает GRE от хоста панели в
  ufw/firewalld, а скачивание установщика, агента и helper'ов идет на адрес панели в туннеле с ее именем в TLS
  (`KERVAX_CONNECT`, `curl --resolve`), без правки /etc/hosts. Установщик сразу пишет агенту `connect=`. Нода шлет
  к хосту с другого адреса (NAT) - команда сразу останавливается с понятной строкой. Уход на другой путь в окне
  GRE выключает.
- gre-setup 0.2: первый синк идет в панель через туннель, поднятый командой установки (адрес из `connect=`), и
  пересоздает интерфейс с теми же адресами, закачка через туннель при этом не рвется.

### Changed
- В списке серверов больше нет плашки "заглушено": "заглушено бессрочно" в строке читалось как "сервер не
  мониторим", хотя заглушен был один алерт. В шапке карточки сервера плашка теперь говорит, что именно заглушено
  ("заглушено: 5xx сайт"), срок и полный состав - в подсказке.

### Upgrading
- Сначала панель, потом gre-setup 0.2 на нодах с GRE (0.1 работает как раньше).

## [1.8.52] - 2026-10-28

### Fixed
- diskhealth-setup 0.4: счетчик ошибок SMART, который уменьшается, больше не считается счетчиком. У Kingston SA400 в raw
  атрибута 199 лежит упакованное значение (720918, 786455, 851990 туда-обратно с шагом 65536), и "последнее минус
  первое" давало ложные +65533 ошибок CRC, после чего через полчаса приходило "диски снова в порядке". Такое поле
  отбрасывается целиком на двое суток истории: нет ни роста, ни значения в плитке. Правило действует на realloc,
  uncorr, media и crc. pending-секторы законно уменьшаются, их значение остается, а рост считается от минимума за сутки.

### Upgrading
- Обновить helper на нодах до diskhealth-setup 0.4, до этого нода ведет себя по-старому.

## [1.8.51] - 2026-10-28

### Added
- GRE до панели для серверов, чье соединение с панелью режут после ~16кб (DPI у провайдера ноды): галочка
  "GRE до панели" в настройках сервера. Панель выделяет серверу свою /30 из пула (`KERVAX_GRE_POOL`, по умолчанию
  10.254.0.0/16, без пересечений, сеть остается за сервером и после выключения). Helper gre-setup 0.1 поднимает на
  ноде `ip tunnel mode gre` (mtu 1476) отдельным юнитом kervax-gre, разрешает GRE с хоста панели в ufw/firewalld,
  проверяет, что панель через туннель отвечает, и только тогда пишет агенту `connect=`. За NAT ничего не поднимает
  и говорит об этом в карточке. Выключили - снимает `connect=`, туннель, свои правила и себя. Отчет через туннель
  панель записывает с настоящим адресом ноды, а не туннельным. Состояние туннеля - в настройках сервера, раздел
  "GRE до панели".
- ops/gre-sync.sh и юниты kervax-gre-host.path/.service: сторона хоста панели вне docker. По списку от панели
  (data/gre_tunnels) поднимает интерфейсы kvxg<N> и правила ufw (`allow proto gre` с адреса ноды, `allow` и
  `route allow in on <интерфейс>` на 80/443) или firewalld, трогает только свои, отвечает панели в
  data/gre_tunnels.applied, с какого адреса ждет GRE. `KERVAX_GRE_HOST_IP` задает этот адрес руками.
- Агент 2.56: адрес подключения к панели `connect=` в конфиге (TCP на этот адрес, TLS и SNI на имя панели, как
  `curl --resolve`), не отвечает - агент сам идет напрямую и пробует адрес снова через 2 минуты, конфиг
  перечитывается раз в 30 секунд. Раз в 30 минут замер: куски 8кб и 100кб с панели (`/api/agent/probe`), каждый
  своим соединением. Если большие раз за разом замерзают, а мелкие проходят, карточка сервера и "Требует действий"
  подсказывают включить GRE до панели.

## [1.8.50] - 2026-10-28

### Changed
- Правка монитора (сайт, порт, DNS, push) открывается окном поверх карточки, как правка сервера: меню слева -
  Проверка (у push - Сигнал), Что еще (только у сайта), Алерты, Тонкая настройка, Заметка и внизу отдельно
  Удаление. Выбор локаций переехал к "откуда проверять", заглушки - в Алерты. Сохранить активна только при
  изменениях, закрытие с несохраненным спрашивает подтверждение, ошибка в поле открывает его раздел и
  подсвечивает поле. У cert-монитора то же окно с объяснением про API, заметкой и удалением. Добавление монитора
  осталось одной формой с проверкой до сохранения.

### Fixed
- Синхронизация фаервола агентов: sbin добавляется в конец PATH, путь лока через KERVAX_FW_LOCK (тест в CI).

## [1.8.49] - 2026-10-28

### Fixed
- Бэкап: одно зависание соединения до сервера бэкапов ("request timeout", "connection timed out") больше не дает
  красный алерт и пропуск суток. restic backup повторяется до 3 попыток с паузой 5 минут, только при коде 1 и
  сетевой ошибке в выводе (timeout, connection reset/refused, broken pipe, unexpected EOF, no route, TLS
  handshake, 502/503/504). Коды 10/11/12 и прочие ошибки выходят сразу, unlock между попытками не делается,
  метрики пишутся один раз по итогу, длительность - по всем попыткам. helper backup-setup 0.47: так генерируется
  новый раннер, а старые скрипты от ansible-роли и прошлых версий helper'а правятся на обновлении (пометка
  kervax-net-retry, проверка bash -n, копия .kervax-pre-netretry.bak); вставленный руками блок не трогается.
- CI: тест синхронизации фаервола агентов больше не пишет лок в /run (путь через KERVAX_FW_LOCK).

## [1.8.48] - 2026-10-28

### Changed
- Правка сервера открывается окном поверх карточки, в той же раскладке, что окна под шестеренкой: меню слева
  по областям (Сервер, Нагрузка и память, Диск, Сеть, Службы и очереди, Docker и Kubernetes, Веб, СУБД и бэкап,
  Безопасность, GPU и LLM), в разделе пороги области и какие ее алерты слать, порог и переключатель в одной
  строке. Вместо полусотни одинаковых чипов "Не слать алерты" алерты разложены по своим разделам, видны и
  заглушки по юниту, порту, контейнеру, DNS, которых старая форма не показывала. Ретранслятор и удаление -
  отдельными разделами внизу меню, далеко от "Сохранить". Сохранить активна только при изменениях, закрытие с
  несохраненным спрашивает подтверждение.

## [1.8.47] - 2026-10-28

### Added
- Автобан сканеров: нода сама банит адреса, которые стучат в пути-ловушки (/.env, /.git/config, дампы .sql,
  /actuator и т.п.): 3 разные ловушки за 10 минут - бан в nftables только на tcp 80/443 и udp 443, на сутки,
  повтор - неделя, дальше месяц. helper autoban-setup 0.1, после установки режим "только наблюдает", включается в
  карточке сервера, раздел Веб. Там же: кто забанен, за что, на каком сайте, до когда, кнопка разбана, кого бы
  забанило в наблюдении, история за 30 дней. Не банит свои сети, сети подов и Docker, меш, Cloudflare, адреса
  серверов панели и локаций проверок, белый список панели и прокси (адрес с долей больше 20% лога). Где бан не
  работает (сайты за Cloudflare, края без access-лога), в блоке так и написано. Сводка банов в Telegram раз в
  сутки в 9 утра или раз в час (настройка в окне "белый список и сводка"). Отдельным алертом сразу: забанен свой
  адрес, автобан включен и не может банить (10 минут), бан не действует, лавина 30+ банов за час; при 100+ за час
  helper сам переходит в наблюдение. Кнопки режима и разбана - с агентом 2.55.

## [1.8.46] - 2026-10-28

### Fixed
- Веб 5xx: 503, которые ingress-nginx отдает сам, пока у сервиса нет живых подов, первые 10 минут не алертят
  (выкатка, первый под качает образ). Дольше - алерт "Нет живых подов, nginx отвечает 503" с сервисом и хостом,
  а не "N% запросов с ошибкой 5xx". helper webserver-setup 0.28: вид noep с namespace, сервисом, Ingress и
  хостами из nginx.conf контроллера, 503 от limit_req отдельно; без нового helper панель находит то же по строкам
  ошибок.
- Веб 5xx: в "Больше всего" у ingress-контроллера больше нет хостов всех его Ingress, а строки нескольких подов
  одного контроллера за одну минуту больше не затирают друг друга.

## [1.8.45] - 2026-10-28

### Fixed
- Сервер бэкапов: опоздавший репозиторий, в который прямо сейчас идет новый прогон, стоял в списке зеленым "идет
  бэкап", хотя бейдж и плитка "Бэкапы" показывали проблему. Теперь он в "Требуют внимания" с пояснением, что
  прошлый прогон не записал снапшот и что делать. Плитка раздела, главная, бейджи карточки и список считают беды
  репозиториев одной функцией, заглушенный алерт одинаково убирает беду из всех счетчиков.

## [1.8.44] - 2026-10-28

### Changed
- TG-алерт "Покрытие": имя сервера ведет туда, где это чинится (Кубер, Докер или карточка сервера), есть строка
  "Что сделать" с готовой командой. Сервер с несколькими пунктами идет одной строкой, серверы с одинаковыми
  пунктами - вместе.

### Fixed
- Агент 2.54: k3s, kubelet и k0s внутри контейнера Docker не считаются кластером на сервере - стенд rancher/k3s
  давал ложное "Kubernetes без доступа" и "нужен kubeexpiry-setup".

## [1.8.43] - 2026-10-28

### Fixed
- Бэкап (backup-setup 0.46): недельная проверка восстановления оставляла блокировку restic в репозитории - дамп
  читался через head, restic умирал от SIGPIPE, и prune клиентского скрипта без unlock падал на "repository is
  already locked". Теперь проверка читает репозиторий без блокировки (--no-lock), живой prune или check сервера
  пережидает, а свои брошенные блокировки от прошлых проверок снимает сама (только если чужих брошенных нет).
  После обновления helper'а проверка запускается сразу, не дожидаясь недели.
- SSH за белым списком файрвола ноды (по умолчанию отказ, allow только с конкретных сетей) больше не считается
  открытым в интернет: перебор, записанный до закрытия порта, не держит тревогу ssh_risk и "открыт в интернет" в
  карточке. В карточке порт "только белому списку", root по паролю за ним - предупреждение без алерта. Перебор,
  пришедший уже при белом списке, держит тревогу, как раньше.

## [1.8.42] - 2026-10-28

### Changed
- Шапки разделов Серверы, Сайты, Докер, Кубер, Сервисы и Бэкапы - такие же плитки, как на главной: пока все хорошо -
  число и "все в норме", когда есть беда - крупно "N проблем" и строки "сервер - что", клик ведет к проблеме.
  Число в плитке, список под ее фильтром и главная теперь сходятся. Лишние плитки-счетчики убраны или слиты.

## [1.8.41] - 2026-10-27

### Changed
- Главная: плитки сводки переделаны. Пока все хорошо - число раздела с единицей ("12 из 12", "17 контейнеров")
  и "все в норме", числа больше не зеленые. Когда есть беда - крупно "2 проблемы" красным, предупреждения
  чипом, а под чертой сразу какие ("app-01 воркер mailer..."), клик по строке ведет к проблеме, по шапке - в
  раздел. Подписи короче, на телефоне две колонки, плитка с проблемами во всю ширину.

## [1.8.40] - 2026-10-27

### Changed
- Сервер бэкапов, раздел "Репозитории": список слева по группам ("требуют внимания", "обратить внимание", "в
  порядке", "приглушены"), выбранный репозиторий справа - состояние словами, что случилось и что делать с
  кнопками, плитки с подписями (последний бэкап, размер и прирост, снапшоты, хранение словами, проверка, чистка);
  на телефоне выпадашка. Висячий лок моложе суток и невычищаемые старые снапшоты - желтым, а не среди зеленых.

### Fixed
- Главная, блок "Обновления": строка с командой больше не сжимается в узкую колонку - текст на всю ширину,
  кнопки отдельно, команда переносится по пробелам.

## [1.8.39] - 2026-10-27

### Fixed
- Бэкапы: если restic запускает сам юнит (ExecStart, свой скрипт из ansible-роли), карточка "Расписание и пути"
  показывает пути и исключения из юнита как есть, с пометкой, что панель их не меняет, и командами перевода на
  runner панели (adopt). Правка путей для такого runner'а отказывает с подсказкой adopt, аудит покрытия и GitLab
  смотрят на пути юнита, а если юнит не разобрать - ничего не утверждают. Нужен backup-setup 0.45.

## [1.8.38] - 2026-10-26

### Fixed
- Признаки взлома: страница JS-проверки анти-бота (Cloudflare, DDoS-Guard и т.п.) больше не сравнивается с
  главной - ни эталоном, ни разбором, без алерта, в карточке "Главная за JS-проверкой анти-бота". Если главная
  только потеряла title, а не стала меньше, пишется "с главной пропал title". Эталон в карточке - title и размер
  одной страницы.

## [1.8.37] - 2026-10-26

### Fixed
- Группа мониторов одного сервера: одинаковая причина пишется один раз строкой под заголовком, ниже список
  мониторов; разные причины - каждая строкой, под ней ее мониторы. То же в отбое ("еще нет: ...") и при правке
  сообщения. У мониторов, свернутых по домену внутри группы, причина больше не теряется.

## [1.8.36] - 2026-10-25

### Changed
- Мониторы одного сервера или одного адреса приходят одним сообщением: "N мониторов отвечают через раз" и строки
  "хост - коротко что". Место монитора - сервер-родитель, иначе адреса домена из DNS, подпись адреса по PTR.
  Следующий сбой того же места в течение 30 минут не шлет новое сообщение, а дописывает отправленное (в истории
  у каждого монитора своя строка). Отбой - один, когда в норме все; если часть поднялась, а часть нет больше
  часа - отбой поднявшимся и "еще нет: ...". Тревога самого сервера показывается строкой "на сервере тоже".

## [1.8.35] - 2026-10-25

### Fixed
- Установка агента больше не висит 5 минут на diskhealth-setup: на Ubuntu хук needrestart после apt показывал окно
  "Pending kernel upgrade" в терминал ssh, а timeout уводил его в фон, и оно стояло до таймаута. Helper'ы
  (diskhealth-setup 0.3, backup-setup 0.44, backupserver-setup 0.37) ставят пакеты без вопросов и без needrestart,
  ждут блокировку apt не больше минуты; установщик дает одному helper'у не больше 3 минут и пишет, кто не уложился.

## [1.8.34] - 2026-10-25

### Fixed
- Карточка "Прокси держит docker-сокет": если helper sockfix-setup на ноде не стоит, она так и пишет и дает команду
  установки (плейбук на эту ноду), ручные шаги - через "или"; пока установщик свежей ноды еще ставит helper'ы, так
  и сказано. Раньше карточка обещала, что "файл соберет helper", которого не было.
- gitlab-setup ставится и на GitLab из compose-сервиса на своем образе: панель просила helper, а плейбук его
  пропускал.

## [1.8.33] - 2026-10-25

### Fixed
- Алерты с выдержкой отбоя (давление, сеть, CPU, RAM, диск и др.) с 1.8.31 не отбивались никогда: выдержка вида
  и общая выдержка отбоя перезапускали друг друга. Распорядок давления больше не шлет "держится дольше обычного",
  когда беда уже прошла и уровень держит только выдержка: алерт приходил одной припиской, без того, что именно не
  так. Конец ежедневного эпизода теперь считается по тому, когда беда ушла, а не по отбою.

### Changed
- OOM по лимиту контейнера, пода или службы отделен от нехватки памяти на сервере: "Убит по лимиту памяти (OOM)" и
  строка "python - контейнер app-worker-1 уперся в свой лимит 4гб", в подробностях - где поднять лимит или как
  ограничить память в приложении. "Кончилась память на сервере (OOM)" - только когда памяти не хватило всей
  машине.

## [1.8.32] - 2026-10-24

### Fixed
- Докер -> Перезагрузка: контейнер, которого запускает юнит systemd (docker run --rm в ExecStart, процесс docker
  run в юните или юнит с именем контейнера), больше не числится в "не поднимутся после перезагрузки". Для
  контейнера с --rm панель не предлагает docker update --restart, который докер не примет, а советует проверить
  юнит или скрипт; невключенный юнит такого контейнера показывается пунктом про юнит. Нужен агент 2.53.

## [1.8.31] - 2026-10-24

### Changed
- Алерты без дребезга. Отбой приходит только после 15 минут нормы подряд: вернулось раньше - это та же тревога,
  новых сообщений нет. Повтор того же (тот же уровень и те же объекты) в течение 6 часов после отбоя идет тихим
  продолжением прежней тревоги без пары тревога-отбой; если повтор держится 3 часа - одно сообщение "после отбоя
  вернулось и держится уже N". Другой объект или уровень выше - сразу новое сообщение. Офлайн сервера живет по
  своим правилам и не меняется.
- "Уперся в лимит памяти" только при настоящем давлении: у лимита и PSI full от 1% или PSI some от 5% вместе с
  major faults или refault. Кэш страниц у потолка (ClickHouse, bitcoind) с нулевым давлением больше не тревожит.

### Fixed
- Тест прогноза диска не зависит от часа запуска.

## [1.8.30] - 2026-10-24

### Fixed
- "SSH пускает root по паролю" больше не дребезжит: если внешняя проверка порт не видит, открытым его делает
  перебор с внешних адресов, а боты приходят волнами то выше, то ниже порога - тревога и отбой шли каждые 20
  минут. Теперь перебор помнится час, а SSH после него считается открытым в интернет сутки. Отбой приходит сразу,
  когда исправили настройку (root только по ключу, пароли выключены или поставлен fail2ban).

## [1.8.29] - 2026-10-24

### Security
- Helper'ы агента не запускают от root чужой код и не пишут по симлинкам агента: workers-setup 0.4 опрашивает
  supervisord по XML-RPC с хоста, pm2 читается от uid демона; queues-setup 0.5 ходит в redis, PostgreSQL и MySQL
  от uid контейнера, пароли *_FILE читаются внутри контейнера; timesync 0.3, diskusage 0.7, units 0.6 отвечают
  через mktemp, запросы-симлинки выбрасываются.
- Docker-прокси (dockerproxy-setup 0.3) слушает unix-сокет /var/lib/kervax/docker/docker.sock вместо
  127.0.0.1:2375, без сети, образ закреплен по digest, /info закрыт; агенты переключаются на сокет сами.
- kube-setup 0.15: агенту в кластере разрешен только перезапуск деплойментов (ValidatingAdmissionPolicy на k8s
  1.30+, на старых patch не выдается); kubeexpiry-setup 0.5 передает токен не аргументом.
- Время ставится только с адреса панели из конфига агента, шаг больше 6 часов отклоняется; журналы юнитов
  целиком только при journal_all=yes, пароли и токены в журналах скрываются.
- install.sh берет --ca-file только из обычного файла root или вызвавшего sudo пользователя.
- Helper'ы бэкапа (backup-setup 0.43, backupserver-setup 0.36): агент больше не может подменить ответ спула
  симлинком; пароль и адрес репозитория проверяются до записи в env; restic и его каталог принадлежат root;
  каталог метрик закрыт от пользователя бэкапа; состояние недельной проверки перенесено из /var/tmp; restic
  ставится только со вшитой суммой.
- Бэкап ноды уходит только на ее сервер бэкапов или на перечисленные в /etc/kervax/backup-allow.
- Каталог дампов: системные каталоги запрещены, для своего каталога дампы в подкаталоге kervax-dumps, выключение
  дампа удаляет только то, что раскладывал helper.
- Агент 2.52: проверка изнутри только на 80/443 и только GET/HEAD; пароли в командных строках процессов и в
  журнале маскируются; подписанный манифест обновления старше 120 дней не ставится; адрес панели только https
  (http только localhost).

### Fixed
- Настройки дампа одного запроса больше не переходят на следующий запрос того же прохода.
- Сервер бэкапов открывает в ufw фактический порт rest-server и предупреждает, когда docker публикует порт в
  обход ufw.
- Сертификат TLS rest-server не получает лишние SAN из неверного DNS-имени.
- dbstat 0.16 заменяет строковые литералы в текстах запросов PostgreSQL на '?'.

## [1.8.28] - 2026-10-24

### Changed
- Файлы сайтов: красное только по уликам - веб-шелл, php в загрузках, .htaccess или .user.ini, который запускает
  php, файл ядра или плагина WordPress не как в выпуске на wordpress.org, лишний php в wp-admin и wp-includes.
  Выкладка, правки руками, обновления, кэш и файлы плагинов идут серыми строками и не алертят. Эталон WordPress
  панель берет с api.wordpress.org по версии и локали сайта; платные плагины и файлы вне выпуска не сверяются.
  Владелец файла в смонтированном в контейнер каталоге берется с хоста. Переключатель "здесь правят руками"
  убран. Нужен helper webfiles-setup 0.8.

### Fixed
- Под чужой учеткой кнопки правки скрыты; отказ приходит понятным сообщением, а не 403 после клика.
- Раздел из ссылки больше не прилипает к следующим серверам из поиска; ссылка на карточку переживает F5 на
  странице входа.
- Обрыв связи и 502-504 прокси показывают понятное сообщение вместо "Failed to fetch"; Настройки -> Алерты на таких
  ошибках больше не выкидывают из панели.
- Форма правки сервера: смена сервера сбрасывает форму, пустое поле не уходит нулем, дробные округляются, мьюты,
  поставленные в это время, не теряются.
- Два быстрых клика мьюта больше не затирают друг друга; отказанные действия показывают причину, а не молчат.
- Долгие команды агента показывают "еще идет", а не "ошибка" или "готово"; Docker и Kubernetes показывают
  настоящую ошибку.
- Мониторы: пресет 5 минут в разрешенном пределе, HTTP host:port не превращается в TCP при правке, "401 - норма"
  очищает логин и заголовки, один цвет у срока сертификата.
- Сервисы: ошибка вместо бесконечной загрузки, ошибки порога очереди показываются и откатываются, очереди
  dead-letter не считаются переполненными, чипы списка называют очереди и базы.
- Бэкапы: сводка, плитки и колонки сходятся по базам, которые бэкапит владелец; хранилище показывает ошибки
  загрузки.
- Учетка: смена чата Telegram больше не стирает свой токен бота.
- Команды для копирования (ansible -l, restic restore, kubectl delete secret) экранируют значения от нод; ссылки
  из данных агента только http(s).
- Esc закрывает верхнее окно; закрытие начатого нового пользователя или окна обслуживания спрашивает
  подтверждение.
- Даты в ленте и истории алертов на языке панели.

## [1.8.27] - 2026-10-24

### Fixed
- Выкладка (ops/deploy.sh) переживает обрыв связи: работа на сервере идет отдельным процессом с блокировкой от
  второй выкладки, сборка отдельно от пересоздания контейнеров. Упала сборка - исходники возвращаются, контейнеры
  не тронуты. Не прошла проверка (версия, планировщик, ошибки кода в логе планировщика) - откат на прежние
  образы, если номер миграции не менялся. ops/deploy.sh <host> --attach снова показывает лог, --rollback
  возвращает прежнюю версию. Старые образы и образы неудачной версии удаляются, кэш сборки держится 48 часов.
- Логи контейнеров с ротацией (5 файлов по 50 МБ, сжатые) и не пропадают с выкладкой: перед пересозданием каждый
  сохраняется в каталог выкладки, хранятся последние 10. Успешный опрос команд агентом не пишется в лог фронта,
  бэкенд без своего access-лога (его пишет nginx, теперь со временем ответа).
- Тело запросов агентов ограничено 4 МБ (результат docker и kube - 25 МБ), отчет до 512 КБ не пишется во
  временный файл.
- Соединения с базой проверяются перед использованием, запрос ждет не больше 5 минут, миграция ждет блокировку
  не больше 10 секунд, запросы дольше секунды пишутся в лог базы.
- Файл автобэкапа панели пишется целиком или никак. Журнал действий хранится год.
- NOT NULL у колонок, которые модель считает обязательными (миграция 0135).

### Security
- Выгрузка и файлы автобэкапа панели зашифрованы (AES-256-GCM, ключ из KERVAX_BACKUP_KEY или KERVAX_JWT_SECRET):
  в них пароли мониторов, заголовки с токенами и токены ботов. Старые открытые файлы восстанавливаются как
  раньше; файл другой панели открывается, если вписать ее ключ в KERVAX_BACKUP_KEY.

### Added
- ops/panel-pgdump.sh - ночной дамп базы панели с проверкой для хоста без helper'а бэкапа,
  ops/panel-restore-test.sh - проверка, что дамп разворачивается и совпадает с живой базой.
- CI: миграции с нуля, сверка моделей со схемой, откат и накат, часть тестов на PostgreSQL.

## [1.8.26] - 2026-10-24

### Security
- Сжатое тело запросов агента распаковывается только для известного токена сервера и не больше 8 МБ (потоково),
  сжатое больше 2 МБ не читается: gzip-бомба без токена больше не кладет бэкенд.
- Имя хоста от ноды принимается только из букв, цифр, точки, дефиса и подчеркивания: такое имя уходит в команды
  ansible. Записанное раньше не отдается и стирается следующим отчетом.
- Проверка сайта изнутри сервера: в задании агенту только GET/HEAD, порт кроме 80 и 443 задает только
  администратор, автоматическая проверка изнутри при сбое не идет на нестандартные порты. Привязка монитора к
  ноде держится, пока нода обслуживает домен, из нод разных групп панель больше не выбирает молча.
- Мониторы и пробная проверка с хоста панели: метаданные облака, link-local и 0.0.0.0 запрещены всем на каждом
  шаге редиректа, внутренние адреса задает только администратор, редирект с внешнего сайта во внутреннюю сеть не
  выполняется. То же для tcp, сертификата, резолвера DNS-монитора и признаков взлома. Проверка прокси локации -
  только администратор. Импорт мониторов проходит те же нормализации, что создание.
- Каталог дампов: системные и верхние каталоги нельзя, каталог не в /backup задает только администратор.
- Учетка только для просмотра без галки "может читать логи" не получает командные строки процессов, строки логов
  и строки 5xx из access-лога; у мониторов не видит логин и пароль в адресе и значения ?token= и похожих.
- "IP сервера" - только один адрес IPv4 или IPv6, подсеть не принимается ни в API, ни в
  ops/agent-firewall-sync.sh.
- Учетки с группами: окно обслуживания с чужими серверами или мониторами нельзя править, монитор и сервер нельзя
  перенести или завести в чужую группу, инциденты, домены и имена групп чужих мониторов не видны, сервер бэкапов
  чужой группы не выбрать, правка признаков взлома не трогает файлы чужого сервера.
- Токен входа привязан к номеру учетки: токен удаленной учетки не подходит к новой с тем же именем.
  POST /api/auth/logout отзывает токены учетки.
- Смена пароля и отключение 2FA считают неудачи в общий лимит входа с блокировкой адреса.
- Команда установки агента передает токен в KERVAX_TOKEN, а не аргументом, корень CA панели - во временный файл;
  install.sh берет корень только из обычного файла своего пользователя. Старая команда с токеном аргументом
  работает.
- Связь между серверами: localhost и метаданные облака нельзя никому, адрес не из серверов панели добавляет
  только администратор.

### Fixed
- Снуз "Веб: ошибки 5xx" целиком больше не падает с 422.
- PATCH сервера больше не отвечает 500 из-за гонки воркеров на файле адресов агентов.
- Отчет агента и уведомление о штатной перезагрузке больше не затирают друг друга: не пропадает отметка
  перезагрузки, OOM не считается дважды.
- Размер незабэкапленного раздела в аудите бэкапа - в тех же двоичных ГБ, что в карточке дисков.

## [1.8.25] - 2026-10-24

### Fixed
- Серверные алерты: исключение при оценке одного сервера больше не останавливает алерты всего парка - сервер
  пропускается на этот тик, ошибка уходит в "Ошибки панели". Падения стадий планировщика тоже пишутся туда.
- Кнопки в Telegram глушат конкретный юнит, воркер, крон, CronJob, под, Job или контейнер из алерта, а не весь
  вид; "насовсем" у срока кластера ставит "не следить" на этот пункт.
- Главная учитывает мьют вида целиком и показывает внизу действующие широкие мьюты с кнопкой "вернуть".
- Идущий CronJob больше не шлет каждый день отбой и новую тревогу: держится вердикт последнего законченного
  прогона, пока прогон не пройдет успешно.
- Отбой монитора уходит и под снузом, недоставленный отбой повторяется.
- Нет ложного "снова в норме", когда репозитории бэкапа заархивированы или заглушены. Алерт, закрытый правилом
  панели или мьютом, пишется в историю, а не пропадает молча.
- Отбой перезапусков подов говорит, сколько их было за сутки; ежедневный эпизод в то же время считается
  распорядком.
- Если разом замолчало большинство серверов - одно сообщение "панель не получает отчеты" вместо лавины офлайна.
- Порог очереди RabbitMQ ждет 10 минут и снимается ниже 80% порога.
- Мониторы, свернутые в одно сообщение по домену, получают свои строки в истории алертов.
- Заглушенная или отложенная проблема, которая ушла, больше не висит на главной; объявленная проблема,
  ушедшая под мьютом, получает отбой.
- Главная: проблемные поды по тому же правилу, что алерт, и с именами; старые systemd-бэкапы и мьюты бэкапа
  учитываются; плитки считают тот же список, что "Что сломано"; SSH по паролю не дублируется.
- Мьют главной "до нового" не снимается, когда часть пунктов починили.
- Упавший или зацикленный контейнер отслеживается, даже если его алерт заглушен или правило выключено.
- Длинное или кривое сообщение в Telegram больше не блокирует пачку; упавший вебхук не повторяет алерты в
  Telegram. Медленный или недоступный Telegram не растягивает тик планировщика.
- Управляющие символы от агента больше не подделывают строки алерта; текст вебхука без разметки и упоминаний.
- Мониторы проверяются по своему интервалу, а не на 10-15% позже.

### Changed
- Уровни алертов на главной и в Telegram из одного источника.
- Утечка памяти и прогноз диска шлются днем по поясу панели; сутки памяти по поясу панели.
- Офлайн у серверов за ретранслятором ждет на 3 минуты дольше.
- Глушить и подтверждать события безопасности кнопками могут только учетки, привязанные к Telegram, с правом
  правки; "взял" может любой в чате.
- Чат Telegram привязывается только кодом /link: код живет 10 минут и работает только в личном чате; свой
  токен бота проверяется по формату.
- В пульсе время последнего тика и упавшая стадия; сторож на хосте тревожит при зависшем цикле планировщика
  или стадии, которая падает несколько тиков подряд. Планировщик доделывает тик по SIGTERM, stop_grace_period
  60 с.

## [1.8.24] - 2026-10-24

### Changed
- Установка агента: команда сама ждет, пока панель откроет адрес новой ноды (24 попытки через 10 с, потом
  подсказка), установщик запускается только скачанным целиком - на каналах с DPI он больше не зависает на
  половине; бинарь качается сжатым и докачивается после обрыва.
- Окно "Сервер создан": шаг 3 показывает, открыт ли адрес ноды в фаерволе панели, что нода уже скачала и
  пустил ли ее ретранслятор; если IP не указан, его можно вписать прямо там.
- ops: agent-firewall-sync.sh сообщает панели, что открыто, а path-юнит kervax-agent-fw открывает адрес
  сразу, без ожидания крона.

## [1.8.23] - 2026-10-24

### Fixed
- Подмена CF-Connecting-IP: одна строка на ворклоад (Deployment, DaemonSet, StatefulSet) с "подов: N" вместо
  строки на каждый под ingress; решение "так задумано" ставится на ворклоад и переживает пересоздание подов.
- Подмена адреса клиента без allow/deny больше не молчит: веб-сервер, который верит CF-Connecting-IP или
  X-Forwarded-For от любого адреса при открытых в обход Cloudflare 80/443, - желтая строка "IP клиента можно
  подделать" в "Что сломано" и карточке (баны, лимиты входа и логи видят поддельный адрес), без Telegram.
  С allow/deny остается красной с алертом, как было.
- Открытые порты: порт, который на хосте никто не слушает (k3s klipper, hostPort, Cilium), идет через DNAT
  мимо INPUT, поэтому белый список INPUT с адресом проверки больше не помечает его закрытым. Решает только
  внешняя проверка.
- Сроки кластера: истекший TLS-секрет, на который не ссылается ни Ingress, ни Gateway, ни IngressRoute, ни
  под, больше не проблема - он в свернутой серой строке "не используется, можно удалить" (helper
  kubeexpiry-setup 0.4).
- Файлы сайтов: drop-in'ы и файлы, которые плагины WordPress пишут сами, больше не признак "Файлы кода
  изменились не через git/деплой". Helper webfiles-setup 0.7 сверяет drop-in в wp-content (advanced-cache.php,
  object-cache.php, autoptimize_404_handler.php, wp-cache-config.php и т.п.) с файлом установленного плагина:
  те же строки кода в том же порядке, заполнены только пути и версия, поменялись только значения настроек,
  пути не выходят из сайта. Конфиги плагинов без кода и .htaccess, который только закрывает доступ, - тоже не
  правка. Такое видно серой строкой, висящий признак снимается сам. Подмененный drop-in остается признаком,
  похожий на веб-шелл - красным.

## [1.8.22] - 2026-10-24

### Added
- Алерт "уперся в лимит памяти": контейнер, под или юнит занял свой лимит памяти и тормозит, но не падает -
  ядро выкидывает его кэш и код, и он читает их с диска снова. Агент 2.51 собирает по cgroup v2 занятое,
  лимит, давление памяти (PSI) и скорость major faults; алерт - от 95% лимита при давлении или major
  faults, если держится 10 минут, кэш у лимита без давления не в счет. В "Что сломано", в разделе Память
  карточка "У лимита памяти" с кнопкой "так задумано", метка у контейнера и пода. Нужен агент 2.51.

### Fixed
- Мониторы: мигающий сайт больше не шлет тревогу и отбой на каждый поворот. Пока тревога открыта, новые
  падения и "отвечает через раз" молчат; если из "через раз" сайт лег полностью - одно сообщение после 10
  минут падения. Если за последний час было несколько серий сбоев, один отбой "снова отвечает стабильно"
  после 30 минут без падений. Первое падение и одиночные сбои приходят сразу, как раньше.
- "Похоже на белый список" на главной больше не показывает сайты, которые просто лежат. Сайт попадает туда
  только если все точки проверки режут соединение (или получают 403) не меньше 2 часов, а сайт жив:
  открывается изнутри своего сервера или снаружи не открывался ни разу. Зависший сервер, 5xx, сбой, при
  котором изнутри тоже не открылось, и короткие сбои обычно доступного сайта - не белый список. Сайт уходит
  из карточки сам; у каждого одна строка с причиной и кнопка вместо длинного объяснения.
- Перезапуск панели больше не дает ложного "GitLab снова в порядке" и той же тревоги "GitLab устарел"
  через минуту: выпуски GitLab читаются из базы сразу после старта, а пока их нет, открытая тревога
  держит уровень.

## [1.8.21] - 2026-10-24

### Fixed
- Бэкап после перевода на https: на нодах, где скрипт бэкапа вызывает restic по пути (старый ансибл-скрипт),
  ночной прогон падал с "x509: certificate signed by unknown authority", хотя перевод отвечал OK. Сертификат
  теперь задается через RESTIC_CACERT в env, перевод проверяет restic так же, как его запускает сервис бэкапа,
  и при неудаче остается на http. Ноды, переведенные раньше, чинятся на ближайшем обновлении helper'а
  (backup-setup 0.42). Перевод на https доступен с backup-setup 0.42.
- Упавший прогон бэкапа: причина коротко ("сервер бэкапов: сертификат не доверен (x509)") вместо простыни из
  повторов "retrying after", в "Прогонах" под ней свернутый текст ошибки restic.
- Упавший сервис бэкапа больше не показывается в "Что сломано" второй строкой как упавший юнит systemd.

## [1.8.20] - 2026-10-24

### Changed
- Журнал ошибок панели: если форма панели не прошла проверку бэкенда (422), это теперь пишется в журнал -
  маршрут, поля и причины, без значений полей. Одна сломанная форма дает одну строку со счетчиком. 422 от
  скриптов и внешних клиентов API в журнал не идут. ops/panel-errors.py показывает такие записи строкой
  "форма не прошла проверку".

### Fixed
- Свои бэкапы: обновлялка, которая делает бэкап только перед обновлением (gitlab-autoupgrade), больше не
  считается своим бэкапом и не дает тревогу "свой бэкап не отрабатывает". Обертка, внутри которой
  вызывается gitlab-backup create, теперь находится как свой бэкап (backup-setup 0.41).
- Свои бэкапы: выключенный таймер, который ни разу не запускался или у которого последний прогон свежий,
  показывается как "выключен" без алерта; тревога только если последний прогон старше двух интервалов.

## [1.8.19] - 2026-10-24

### Fixed
- Правка монитора сайта или TCP-порта не сохранялась ("Ошибка HTTP 422"): форма отправляла обратно период
  push 0, который есть у всех мониторов кроме push, а бэкенд требовал не меньше 60. Push-монитор без
  периода теперь получает час.
- Ошибки проверки полей называют поле и что не так (например, "Поле "Интервал, сек": должно быть не меньше
  10") вместо голого "Ошибка HTTP 422"; форма монитора подсвечивает поле и раскрывает тонкую настройку,
  если поле там.

## [1.8.18] - 2026-10-23

### Added
- Доступ к kube-api через ansible. В окне кластера в блоке "Нет доступа к kube-api" рядом с curl готовая
  команда плейбука на эту ноду: ansible-playbook playbooks/kervax_helpers.yml -l <нода> -e kervax_install=kube-setup.
  Новый параметр плейбука kervax_install ставит названные helper'ы, в том числе "только вручную", заново даже
  при той же версии и после них перезапускает агент; на ноде без кластера и при опечатке в имени понятная ошибка.
- "Покрытие" бэкапа показывает примерный объем каждой базы: сколько придется бэкапить (дамп PostgreSQL/MySQL
  без индексов, каталог данных MinIO, Prometheus, Redis и других) и сумму по базам под вопросом. Замер раз в
  сутки с низким приоритетом, helper dbstat-setup 0.15.

### Fixed
- Поиск в Сервисах, Серверах, Докере, Кубере и Бэкапах находит сервер по IP: внешний, адрес агента (часто
  меш), локальный и публичные адреса интерфейсов. Совпадение с начала адреса, а если в запросе есть точка
  или двоеточие - с любого места. В Кубере еще и по адресам узлов кластера.
- Бэкапы: после успешного перевода на https плашка "бэкап идет по http", кнопка "оставить http", счетчик
  раздела и пункт "Требует действий" уходят сразу, а в окне бэкапа сразу https с портом TLS. Раньше висели
  до следующего отчета агента. Отчет, собранный до переключения, старый http-адрес не возвращает; если агент
  и через 5 минут шлет http, плашка вернется.

## [1.8.17] - 2026-10-23

### Added
- GitLab в "Сервисах" (helper gitlab-setup 0.1). Helper раз в 15 минут находит контейнеры GitLab (том
  /var/opt/gitlab или образ gitlab/gitlab-ce|ee, в том числе собранный поверх него): версия, редакция,
  external_url, как поставлен (тег образа или Dockerfile с FROM), каталоги данных и конфига; бэкапы
  gitlab-backup - где лежат, последний с размером и пропущенными компонентами (backup_information.yml из
  начала архива), крон и таймеры с их SKIP, архив конфига и gitlab-secrets.json; фоновые миграции по
  статусам; состояние gitlab-autoupgrade. Выпуски панель берет сама одной выборкой на все серверы раз в
  6 часов: теги Docker Hub с датами и обязательные остановки из upgrade_path.yml, только по IPv4. Раздел
  показывает актуальную версию и путь обновления по остановкам.
- Алерт "GitLab устарел": патч своей минорной не стоит дольше 7 дней, версия ниже обязательной
  остановки, вышедшей больше 14 дней назад, автообновление заблокировало версию или пометило GitLab
  сломанным, упали фоновые миграции. Мьют по инстансу. Бэкап без архивов, старше 2 суток, без
  репозиториев или без сохраненного конфига подсвечивается в разделе, без алерта.
- Белые списки обходятся подменой CF-Connecting-IP: красный признак и алерт, когда 80 или 443 открыт в
  обход Cloudflare, а веб-сервер верит CF-Connecting-IP или X-Forwarded-For от любого адреса и у его
  сайтов есть allow/deny. Helper webserver-setup 0.27 читает доверие у nginx (хост, контейнеры, поды,
  ingress-nginx), Caddy и Traefik. Фильтр, пускающий на порты только Cloudflare, снимает признак сам.
  Решение "так задумано" в карточке "Что открыто в интернет".

## [1.8.16] - 2026-10-23

### Changed
- Файлы сайтов: признак по содержимому, а не по времени. Helper webfiles-setup 0.6 хранит sha1 файлов
  корня (набирается за несколько прогонов, с низким приоритетом), перезапись тем же содержимым - тихая
  строка. По каждому присланному файлу: что знает git (как в HEAD, изменен, новый, в .gitignore),
  владелец, записал ли его веб-сервер или php, похож ли php на веб-шелл. Присланный файл 30 дней на
  досмотре: удален, вернули как было, стал как в HEAD, пакет перевода - признак снимается сам. Хеши и
  содержимое с ноды не уходят.
- Данные Wordfence (wflogs/*.php) - не код. Похожий на веб-шелл php - красный признак даже внутри
  выкладки.
- "Здесь правят руками": сам по ветке рабочей копии (не main/master/prod/release и т.п. - значит
  разработчика) или выбором в строке корня. Там правки разработчика - серая строка, признаками остаются
  php в загрузках, веб-шеллы и файлы, записанные самим сайтом.
- Текст признака по файлу: что с ним, владелец, когда записан.

## [1.8.15] - 2026-10-23

### Fixed
- sockfix-setup 0.3: compose-файл с маркером конца YAML-документа "..." (и "---" в начале) правится
  внутри своего документа, несколько документов дают понятную причину отказа. Файл, который не принял
  docker compose, больше не остается в каталоге готовых. На compose 2.24 проверка DOCKER_HOST не
  отказывает зря (environment списком). Для compose без --format проверка разбирает напечатанный YAML.

## [1.8.14] - 2026-10-23

### Fixed
- GPU: карта NVIDIA на драйвере nouveau (вывод на монитор) больше не считается GPU сервера: нет плашки,
  раздела, алертов и строки в инвентаризации, helper gpu-setup ей не нужен и плейбук его не ставит.
  Плашка GPU без драйвера NVIDIA пишет "драйвер NVIDIA не установлен", а не "нет связи".

## [1.8.13] - 2026-10-23

### Changed
- Окно "Сервер создан" тремя шагами по порядку: путь агента, команда, статус. Путь - карточки 2x2
  (на телефоне в столбик) с иконкой и строкой пояснения, по умолчанию "Напрямую", поля ретранслятора,
  локации или прокси под ними. Команда переносится по аргументам, токен размыт до наведения,
  "Копировать" рядом с командой и неактивна, пока путь через прокси не заполнен. Подробности авто-
  настройки свернуты, вместо желтой плашки строка про таймаут curl. Статус "Ждем первый отчет агента"
  сам меняется на "Агент на связи". Окно шире, в стиле остальных.

## [1.8.12] - 2026-10-23

### Added
- "Требует действий": заглушка до нового во всех группах, где строки - серверы, а не только у перезагрузки.
  Галки, "выбрать все", "заглушить выбранные", 🔕 у строки, внизу "заглушено N, показать" с "вернуть".
  Пункт возвращается сам, когда появилось новое: еще контейнер или база, другая версия, другой адрес бэкапа,
  у ОС - другая версия или срок поддержки, другая причина неустановленных обновлений. Устаревшую заглушку
  панель снимает сама и пишет об этом в журнал. Заглушку видно и в карточке сервера.
### Fixed
- В группе с одной строкой (остальные заглушены) ее нельзя было заглушить: теперь кнопка над строкой и 🔕.
### Changed
- Одинаковый у нескольких серверов текст группы показывается один раз над ними, в строках только имена.
  Конец поддержки ОС короче: "Ubuntu 20.04: обычная поддержка кончилась 31.05.2025, дальше Ubuntu Pro
  (ESM до 30.04.2030) или переезд на новую LTS".

## [1.8.11] - 2026-10-23

### Added
- CronJob в карточке кластера: кнопка "Лог последнего запуска". Сверху причина: упал
  (BackoffLimitExceeded, DeadlineExceeded, OOMKilled, ImagePullBackOff, Evicted, код выхода, строка
  из конца лога) или не запускается (Job не создается, пропущен запуск при startingDeadlineSeconds,
  Forbid при идущем прошлом Job, стоят все CronJob кластера). Ниже лог пода последнего Job тем же
  окном, что у подов. Job уже удален по истории - "лог не сохранился" и что известно из событий.
  Учетке только для просмотра лог по галке "может читать логи". Нужен агент 2.50.
- Алерт CronJob по формату A: упал, не запускается или завис, с причиной и строкой лога, если агент
  ее прислал (секреты вырезаны). Ссылка открывает строку CronJob и его лог.

### Fixed
- Смена расписания CronJob (раз в неделю на каждый день) давала ложный алерт "не отработал": отсчет
  теперь от момента смены.

## [1.8.10] - 2026-10-23

### Added
- Учетка только для просмотра: галка "может читать логи контейнеров и подов" в карточке учетки, по
  умолчанию выключена, с предупреждением, что в логах бывают пароли и токены. Открывает только чтение:
  логи docker и подов, журнал юнитов. Рестарт и прочие команды через тот же путь - по-прежнему отказ.
  Результат чужой команды такая учетка не видит. Включение и выключение галки и каждое чтение логов -
  в журнале действий. Без галки кнопки логов приглушены: "логи закрыты для этой учетки, может открыть
  админ".

## [1.8.9] - 2026-10-23

### Added
- Сроки домена и сертификата сайта: напомнить за 7 дней, за 1 день или не следить. На главной 🔕 в
  строке, в списке сайтов по нажатию на бэйдж срока, в карточке. Отложенное возвращается с алертом
  ровно на выбранном пороге, продление снимает отложку само, "не следить" - навсегда. Внизу блока
  "Сайты" строка "отложено: N, не следим: M, показать".

### Changed
- Алерты очередей без мигания: условие должно держаться 10 минут. "Нет потребителей" - только если их
  нет подряд и сообщения копятся. Рост при живых потребителях - только если глубина вдвое выше
  обычной для этой очереди. Отдельно - очередь 3 часа не отдает ни одного сообщения. В тексте: сколько
  в очереди, как давно, скорость, обычный уровень, потребители.
- Файлы сайтов: файл рабочей копии git с тем же содержимым, что в HEAD, - не признак, а тихая строка
  "перезаписаны тем же содержимым, что в git". Другое содержимое - "не закоммиченная правка в рабочей
  копии git (ветка X)". Нужен webfiles-setup 0.5.
- Подсказки "как исправить" одним видом по всей панели: номер в кружке, первая фраза шага яркая,
  пояснение мелко, команда на своем фоне, подробности под "подробнее". Упавшие юниты, обновления ОС,
  SSH и доступы, часы, DNS, бэкап-сервер, Docker и Kubernetes.
- Роли сервера рядом с именем - цветные бэйджи с иконкой, как GPU: бэкап-сервер, ретранслятор, нода за
  ретранслятором, Kubernetes, LLM. В шапке карточки теперь и GPU.
- Ошибки панели без ожидаемых отказов: логи пода или контейнера, которого уже нет, - "под уже
  пересоздан или удален, список обновлен", без JSON и без записи в журнал. Отказ учетке только для
  просмотра и "на сервере уже есть бэкап" в журнал не пишутся. Учетка только для просмотра не шлет
  изменения вовсе, сразу видит отказ. Форма бэкапа на "уже есть" сама переходит в "переустановить
  поверх".
- Отчет и другие окна с меню слева: меню окончательное с первого кадра, пока идет расчет - "считаем...".

## [1.8.8] - 2026-10-23

### Added
- Сроки кластера: у каждого пункта "не нужен, не следить". Пункт уходит из проблем, с главной и из
  алерта, переезжает в свернутую строку "не следим: N, показать", оттуда "следить снова". Обновили
  секрет - отметка снимается сама, секрет удалили - уходит через сутки. Истекший TLS-секрет, который
  не указан ни в одном Ingress, желтый, с пометкой "не используется ни одним ingress" и командой
  kubectl для удаления вручную. Панель сама секреты не удаляет. Нужны kubeexpiry-setup 0.3 и агент
  2.49.
- Бэйдж "ретранслятор" в списке серверов и в шапке карточки: чьи агенты через него ходят или "сейчас
  никто не ходит". У нод за ним - "через ретранслятор X".

- "Нужна перезагрузка" глушится с главной: в группе галки, "выбрать все", "заглушить выбранные", 🔕 у
  строки; внизу "заглушено N, показать". Заглушка до нового: новый пакет, новое ядро или новая
  перезагрузка с тем же требованием возвращают пункт сами. То же в карточке, раздел Обновления.

- Файлы сайтов: штатные обновления WordPress - не признак. Пакет перевода и обновление плагина, темы
  или ядра со сменой версии - серые строки "WordPress сам обновил перевод плагина X (ru_RU)", "обновлен
  плагин X 1.0 -> 1.1 (из админки или автообновлением)". php в загрузках, файлы плагина или ядра без
  смены версии остаются признаком. Нужен webfiles-setup 0.4.

### Changed
- Признак правки кода называется "Файлы кода изменились не через git/деплой", с пояснением в строку;
  если поменялись все файлы одного плагина, темы или ядра - "файлы плагина X изменились без смены
  версии".
- Перезагрузка по-человечески: какое ядро работает и какое заработает после перезагрузки, библиотеки
  держатся старыми в памяти, "последнее обновление N дней назад". Полный список пакетов мелко,
  linux-base не показывается. Только dbus - отдельная группа "перезагрузить при случае" с 30 дней.
- Старый образ прокси коротко: одна строка у контейнера (что стоит, что нужно), три шага по строке с
  командой у каждого, что может сломаться - под "подробнее". Шаги с номером кружком, команда на своем
  фоне. Так же "Доступ к хосту" и "Перезагрузка" в карточке Docker.
- 📌 известных проблем: в подсказке сами проблемы (как в "Что сломано"), что про них отмечено, кто и
  до когда; клик открывает список в карточке, там же снять. Отметка при закрытии подключения - "уже
  было при подключении сервера, отмечено как известное".
- Упавшие юниты: подсказки по схеме "что случилось, что сделать, почему не страшно", с командой или
  плейбуком units_cleanup.yml. Где перезапуск не поможет (mdmonitor, unbound-resolvconf и др.),
  кнопки "Перезапустить" нет. mdmonitor.service и mdmonitor-oneshot.service - одна карточка с одной
  командой.
- Бэкапы: окно ноды без панельного бэкапа (не требуется, свой бэкап) широкое, как окно бэкапа ноды,
  с меню "Покрытие" и "Свои бэкапы", а не узкая модалка.

## [1.8.7] - 2026-10-22

### Added
- Куда идет бэкап - явно: в шапке окна бэкапа и в списке клиентов имя сервера бэкапов из панели, за
  ним адрес, порт и канал ("backup-1 (203.0.113.5:64100, http)"). Сервер ищется по адресам и имени
  из адреса репозитория, имя - ссылка на окно сервера бэкапов. Не нашелся - показан хост как есть.
  Логин и пароль из адреса репозитория панель вырезает на приеме отчета и нигде не хранит.
- Бэкап по http через интернет - пункт "Требует действий" на главной (одной строкой на все такие
  серверы) и замечание в разделе "Расписание и пути" с решением "оставить http". Частные адреса, меш
  и loopback не флагуются. Алерта в Telegram нет: на http ходит почти весь парк, а сам на http бэкап
  не переключается.
- Перевод бэкапа на https кнопкой: в окне бэкапа клиента и пачкой в окне сервера бэкапов (раздел
  "Переход на https", клиенты галками, по очереди, итог по каждому). Бэкап уходит на TLS rest-server
  того же сервера бэкапов (порт 64101, самоподписанный сертификат). Сервер бэкапов открывает клиенту
  порт в ufw, клиент собирает https-адрес из своего env (логин и пароль через панель не идут), читает
  репозиторий по https с сертификатом и переключается, только если это получилось. Не получилось -
  бэкап остается на http, причина видна у сервера. Нужны агент 2.48, backup-setup 0.40 на клиенте и
  backupserver-setup 0.35 на сервере бэкапов, иначе кнопка говорит, чего не хватает.

### Changed
- Переустановка бэкапа поверх существующего начинает с текущих настроек ноды: сервер бэкапов, пути,
  время и хранение. Раньше мастер подставлял стандартные пути и 23:00.

## [1.8.6] - 2026-10-22

### Changed
- Инвентаризация в стиле панели. Сверху плитки итогов (серверы, CPU, RAM, NVMe/SSD/HDD/вирт с
  долей объема, GPU), фильтры одной строкой: группы списком с галками, Все/Baremetal/ВМ, с GPU,
  поиск. Группы - строками-заголовками с подытогами, сворачиваются, галка у группы и у сервера,
  снятые выпадают из итогов и файлов. Шапка и итог прилипают при прокрутке.
- Полный режим плотнее: потоки узкой колонкой, процессор одной строкой с частотой и GPU мелко под
  ним, диски по моделям с моделью под строкой, RAID меткой рядом с первым диском ("raid1 [UU] x2",
  массив без диска красный), ядро под ОС.
- Скачанный HTML читается: сводка полосой с цветными метками, одна таблица с заголовками групп и
  подытогами, зебра, метки типов дисков как в панели. Печать в альбомной A4, шапка на каждой
  странице. В Excel новый лист "По группам" с подытогами.

## [1.8.5] - 2026-10-22

### Changed
- Штатная перезагрузка без алерта "не на связи". Агент 2.47 при остановке systemd сообщает панели,
  что это перезагрузка или выключение, и панель 15 минут не поднимает "не на связи". Вернулся - в
  чат ничего, в ленте сервера "плановая перезагрузка: штатная, без связи N мин". Не вернулся за 15
  минут - алерт "не вернулся после перезагрузки". Остановили только агента - алерт в обычный срок
  "агент остановлен, данных нет". Нужен агент 2.47, со старыми агентами и при жестком сбросе - как
  раньше.

## [1.8.4] - 2026-10-22

### Fixed
- Учетка только для просмотра не видит кнопок, которые бэкенд ей не даст: логи контейнеров и подов,
  "лог прошлого запуска", "не алертить" в "Что сломано", починка покрытия алертов, сейф доступов в
  бэкапах. Пороги очередей видны, но выключены. Плашка "Только просмотр" - только у таких учеток.

## [1.8.3] - 2026-10-22

### Fixed
- Файлы сайтов: выкладка через git (pull, checkout, merge, reset) больше не признак взлома, сколько
  бы файлов ни поменялось. Helper webfiles-setup 0.3 читает reflog репозитория (без запуска git), и
  файлы, записанные в момент события, считаются выкладкой. php в загрузках остается признаком.
- Один каталог, смонтированный в несколько контейнеров (php-fpm и supervisor), - одна строка с
  контейнерами через запятую.

## [1.8.2] - 2026-10-22

### Added
- Найденные на серверах домены: если главная отвечает 404 или ошибкой, панель снаружи и через
  агента пробует типовые пути (/health, /healthz, /api/health, /status, /ping, /ready, /version,
  /api, /docs, /openapi.json, /swagger, /mcp) и предлагает первый, что отвечает 2xx: "/health
  отвечает 200 - мониторить его". MCP-сервер на /mcp с ответом 400-406 считается живым, монитор
  ставится с ожидаемыми кодами 200-403,405-499.

### Fixed
- Главная не падает, если API ответил 200 с телом не в JSON (оборванный ответ на выкладке,
  страница прокси): показывается ошибка "Сервер прислал непонятный ответ, обновите страницу".

## [1.8.1] - 2026-10-22

### Changed
- Сервер лег вместе с сайтами - одно сообщение: в алерте "не на связи" строка "Сайты: a, b, c и еще
  N" ссылками на мониторы, порты и сертификаты своими строками. Отбой одним сообщением: какие сайты
  поднялись, какие еще поднимаются; не поднявшиеся после прогрева приходят отдельно.
- Монитор привязывается к серверу и по DNS: если все адреса домена принадлежат одному серверу
  панели (сайты на панелях хостинга, которые агент не видит). Сбой сайта придерживается, уже когда
  сервер опоздал с отчетом больше чем на минуту.
- Ретранслятор: сервер, на котором его включили, сразу попадает в "Требует действий" и в
  kervax_outdated, без 20-минутного ожидания установщика. В карточке ретранслятора и в строке
  helper'ов видна готовая команда плейбука с именем сервера и кнопка "Скопировать".
- Пачка алертов в Telegram без заголовка "N алертов за раз": только сами строки.

## [1.8.0] - 2026-10-22

### Added
- Инвентаризация серверов: шестеренка -> Отчет -> Инвентаризация. Серверы выбираются группами,
  фильтром, поиском или по одному, отчет краткий или полный, итоги внизу (ядра, RAM, диски по
  типам).
  - Краткий: имя, IP, CPU, RAM, диски вида "2x 1.92 ТБ NVMe", ОС, ВМ или Baremetal.
  - Полный: модель процессора, потоки и частота, каждый диск с моделью, серийником и размером, RAID и
    GPU там, где есть, ОС и ядро, страна, аптайм.
  - Скачать одним HTML-файлом (светлая и темная тема, печать) или Excel (.xlsx: краткий - листы
    "Кратко" и "Итоги", полный - "Полно", "Диски" и "Итоги").
  - Данные из отчета агента и helper'ов disk-health и gpu, новый агент не нужен. Без disk-health
    тип дисков неизвестен.

## [1.7.8] - 2026-10-22

### Fixed
- Признаки взлома: из своих js страницы берутся только адреса, с которых что-то грузится (src,
  fetch, XMLHttpRequest, import, WebSocket, переход, адрес *.js), а не любые ссылки в тексте
  библиотеки. Домены вендорных сборок (*.min.js, *.bundle.js, vendor/, swagger-ui, jquery и т.п.) и
  js, который не прочитался при первом разборе, ложатся в базу без признака.

### Added
- Признаки взлома: "это ок" и "отложить 7 дн" на весь признак сразу, для всех видов. "Это ок"
  принимает все текущее, новое зажжет признак снова, но только с новым. "Отложить" прячет на неделю
  только то, что было на момент нажатия. "Это ок" на версию с дырой держится, пока версия та же.

## [1.7.7] - 2026-10-22

### Fixed
- Главная, "Требует действий": у группы только что подключенных серверов подпись "новые серверы:
  проверьте, что нашлось при подключении, и закройте подключение в карточке" вместо кода onb.

## [1.7.6] - 2026-10-22

### Fixed
- "Хранение данных": у пустой группы прирост в сутки 0, а не размер пустых страниц таблиц на
  Postgres.
- Проверки на GitHub снова зеленые: тест хранения данных на Postgres и selfcheck в публичном
  репозитории (не доехал список осознанно открытых токенов).

## [1.7.5] - 2026-10-22

### Fixed
- Без спама после включения сервера. После загрузки или возврата на связь 10 минут прогрева (до 20,
  пока Kubernetes поднимает поды): алерты сайтов, которые зависят от этого сервера, и его сервисов
  (юниты, поды, воркеры, fpm, кроны, базы, очереди, 5xx, CPU/RAM и т.п.) ждут, перезапуски на
  загрузке не считаются циклом. Не поднялось к концу окна - один алерт. Простой самой панели
  прогрев не запускает.
- Алерт сайта короткий: причина одной строкой ("изнутри сервера порт 443 закрыт"), без пояснений и
  сырой ошибки, они остаются в панели и в истории алертов. Короче стали и таймаут, отказ соединения,
  сертификат, белый список, "все адреса".

## [1.7.4] - 2026-10-22

### Changed
- CPU, RAM, температуры и conntrack в "Что сломано", в карточке сервера и в алерте: среднее за
  время превышения (не больше получаса) и когда алерт снимется, а не значение последнего отчета.
  Например "CPU 85% за 30 мин, сейчас 52% - снимется, если продержится ниже 80% еще 12 мин".
  Раньше в минуту провала висело "CPU 52%" рядом со "сломано", хотя сервер был перегружен часами.

## [1.7.3] - 2026-10-22

### Fixed
- Файлы сайтов: без ложных "код изменен вне выкладки" в контейнерах и подах.
  - Ассеты, которые фреймворк публикует сам (Yii web/assets и похожие), и кэши не считаются кодом,
    в каталогах ассетов смотрится только php.
  - Файлы, которые контейнер пишет при старте (*-local.php из шаблонов и т.п.), и 5 и больше файлов
    с одним временем записи - старт или выкладка, а не правка.
  - Вложенные корни одного пода (/app и /app/admin) не дублируют признак.
  - Поды одного ворклоада - одна строка и одна проблема с именем ворклоада без хеша, "это наше"
    снимает признак со всех подов.
- Helper webfiles-setup 0.2: в контейнере смотрит только то, что записано в живом контейнере (верхний
  слой overlay), корень по id контейнера, первые 10 минут после старта только снимает список, пишет
  неймспейс пода. Без обновления helper'а поды одного ворклоада из разных неймспейсов сливаются в
  одну строку.

## [1.7.2] - 2026-10-21

### Fixed
- "Обновления": helper webfiles-setup больше не числится нужным на серверах без PHP-FPM. Блок fpm
  приходит со всех серверов, даже пустой, и его наличие считалось поводом: плейбук ничего не
  ставил, а сервер так и висел в "все еще старые". Теперь поводом считаются только найденные пулы.

## [1.7.1] - 2026-10-21

### Changed
- Признаки взлома в карточке сайта: сводка по главной компактной сеткой вместо длинной строки -
  заголовок и размер, внешние домены чипами (первые 6, остальные по кнопке "еще"), что видно
  снаружи (движок, PHP) чипами с подсветкой версии с дырой, время разбора мелко.

## [1.7.0] - 2026-10-21

### Added
- Признаки взлома в файлах сайтов. Новый root-helper `webfiles-setup` сам находит веб-корни (рабочий
  каталог php-fpm, php и Apache, root/DocumentRoot из конфигов nginx и Apache, /var/www, в том числе
  внутри контейнеров и подов) и раз в 10 минут присылает разницу в коде: новые, измененные и
  пропавшие php, js, .htaccess, .user.ini. С сервера уходят только пути, размеры и время, без
  содержимого.
  - php в каталоге загрузок или новый php вне выкладки - сильный признак, правка кода или новый
    js/.htaccess вне выкладки - слабый. 10 и больше файлов за раз - выкладка, не признак.
  - Корень, привязанный к сайту (по домену из конфига или единственный сайт на сервере), - признаки
    в карточке сайта вместе с признаками страницы. Корень без сайта - проблема сервера.
  - В "Сервисах" сервера раздел "Файлы сайтов": корни, последняя выкладка, признаки с кнопкой "это
    наше".
  - Helper флагуется в "Требует действий" там, где есть nginx, Apache или пулы PHP-FPM.

## [1.6.0] - 2026-10-21

### Added
- Признаки взлома сайта. Раз в час панель сама разбирает главную каждого http-монитора, который
  отвечает, без настройки:
  - страница изменилась при ответе 200: опустела (размер упал в разы, пропал title) или сменился
    title;
  - подмена для поисковиков: Googlebot получает другой title или страницу другого размера;
  - чужой домен: новый домен в script/iframe на странице или внутри ее собственных js;
  - версия с дырой: WordPress по api.wordpress.org, PHP по php.net из X-Powered-By, если вышло
    исправление безопасности или ветка больше не поддерживается.
  Признак ставится после перепроверки через 10 минут и снимается сам, когда причина ушла. Сильный
  признак или два любых - "похоже на взлом": алерт и красная строка в "Что сломано". Один слабый -
  желтая строка, в Telegram тихо. В карточке сайта раздел "Признаки взлома" с конкретикой и
  кнопками "это наше", "новая норма", "отложить 7 дн", "Разобрались". Сайты, которые проверяет
  агент на сервере, пока не разбираются.

## [1.5.5] - 2026-10-21

### Changed
- Алерт сайта в Telegram: имя ведет на сам сайт, в конце строки "· монитор" - ссылка в монитор
  панели. Значок 🔗 из 1.5.4 убран. У проверок без адреса сайта (TCP, ping) имя ведет в монитор,
  хвоста нет.

## [1.5.4] - 2026-10-21

### Added
- Алерт сайта в Telegram: рядом с именем значок 🔗 - ссылка на сам проверяемый адрес. Имя, как
  и раньше, ведет в монитор панели. У проверок без адреса сайта (TCP, ping) значка нет.

## [1.5.3] - 2026-10-21

### Fixed
- OOM на главной: "из-за контейнера web", а не "из-за контейнер web", и без повтора имени
  контейнера после убитых процессов, если они все из него же. В алерте так же: "в лимите
  контейнера web". Убиты процессы из разных мест - пометки, откуда каждый, остаются.

## [1.5.2] - 2026-10-21

### Fixed
- OOM в контейнере: в алерте и в панели имя контейнера, а не его id. Раньше агент не присылал
  id контейнеров, и имя не находилось никогда. Панель помнит имена контейнеров неделю: контейнер,
  пересозданный после OOM с новым id, называется по имени, в истории OOM имя хранится 30 дней.
  Имени правда нет - короткий id с пометкой "имя неизвестно". Нужен агент 2.46.
- OOM в поде: в карточке и на главной под по имени ворклоада без хеша, а не по uid.
- "Не алертить об OOM" по контейнеру и поду глушит по имени, а не по id: мьют не слетает, когда
  контейнер или под пересоздали. Мьюты, поставленные раньше по id, продолжают работать.

## [1.5.1] - 2026-10-21

### Changed
- Упал Job: в Telegram под именем Job строкой суть ошибки из лога пода (последняя строка,
  похожая на ошибку, без кадров стека). Хвост лога целиком - в панели, как раньше.
- Повторное сообщение при открытом алерте (воркеры, юниты, логи и т.д.) называет только новое:
  уже объявленное больше не повторяется строкой "Еще:" в каждом сообщении.

### Fixed
- Шторм больше 30 серверов: в полном тексте после списка теперь "и еще N", раньше остальные
  серверы молча пропадали.

## [1.5.0] - 2026-10-21

### Changed
- Алерты в Telegram стали короткими: эмодзи уровня и темы, имя сервера или сайта ссылкой в нужный
  раздел панели, что случилось одной фразой и одна-две строки конкретики (процесс, под без хеша,
  контейнер, юнит, репозиторий). Без счетчиков за период, порогов, подсказок, команд и строк
  лога, размеры и сроки по-человечески (1гб, 6 с, 25 тыс.), только символы с клавиатуры.
  Подробный текст пишется в историю алертов и виден в панели, как раньше.
- Отбой одной строкой: "✅ сервер: что снова в норме".
- Пачка алертов: "🌊 N алертов за раз" и по строке на алерт, склонение правильное.
- Шторм: что случилось, конкретика и ссылки на серверы последней строкой.
- Коротко пишутся и служебные: прокси локаций, левые запросы в панель, подбор пароля к панели,
  смена пароля, тестовое сообщение.
- Шаблоны алертов, исправленные в настройках руками, разбираются запасным способом: первая фраза
  до двоеточия - что случилось, остальное - строка конкретики.

## [1.4.326] - 2026-10-21

### Fixed
- Воркеры, которые по плану выходят с кодом 0, больше не дают алерт "поды перезапускаются" и
  отбой через минуту на каждой выкладке: у удаляемого пода Kubernetes стирает прошлый контейнер,
  и причина завершения пропадала из отчета. Панель помнит последнюю известную причину пода.
- Отбой частых перезапусков подов и контейнеров приходит после 30 минут без них: выкладка уносит
  поды вместе с историей перезапусков, и раньше отбой приходил на следующем же отчете.

## [1.4.325] - 2026-10-21

### Fixed
- OOM: виновник эпизода - тот, кто занимал больше всего памяти, а не первый убитый. Если его
  процесс не убит в этом эпизоде, служба берется по его убийствам в соседних эпизодах, иначе
  процесс по имени. Раньше эпизод, где память занимал php-fpm, а убит был mysqld, считался
  эпизодом mysql.service: мьют по php-fpm его не глушил, и он оставался красным в карточке и
  на главной. Эпизод без таблицы памяти при мьюте OOM по виновнику считается заглушенным.
- "Что сломано": единичный OOM, после которого все поднялось, держится час, а не сутки. Повторы
  за сутки и служба, которая после OOM лежит, - пока они есть. В строке указан виновник, 🔕
  подписан тем же и глушит его.

## [1.4.324] - 2026-10-21

### Changed
- Главная, "Обновления": кнопка "Обновить N нод" в строке, подтверждение вторым кликом в ту же
  точку, прогресс в строке, по успеху строка и блок уходят сами; не обновившиеся ноды с причиной,
  "Повторить", "скрыть", "стоп". helper'ы одной строкой: копирование команды ansible и ожидание
  прогона. "Обновить все" только когда есть и агент, и helper'ы. Ход обновления хранится на панели
  и переживает перезагрузку страницы. Баннер "Серверов" - та же строка с canary.
- Цель обновления агента ставится только нодам на связи: офлайн-нода не держит строку "11 из 12",
  а вернувшись, снова появляется среди отстающих.

## [1.4.323] - 2026-10-21

### Added
- PHP-FPM: алерт на падения воркеров (SIGSEGV и другие сигналы сбоя в логе FPM) и падения php
  по журналу ядра ноды, helper fpm-setup 0.2. Подряд падающие воркеры - признак попыток взлома
  через ошибки памяти PHP или битого расширения. Алерт от 3 падений за час, от 10 - проблема,
  отбой на половине. В разделе PHP-FPM счетчик падений по пулу и пример строки.

## [1.4.322] - 2026-10-21

### Fixed
- Бэкап: главная, раздел "Бэкапы", алерты и форма "Настроить бэкап" одинаково решают, есть ли на
  сервере бэкап: есть таймер бэкапа или restic вместе с метрикой. Метрика, оставшаяся от снесенного
  бэкапа, больше не дает "бэкап завершился с ошибкой" на главной и отказ "уже настроен" в форме:
  сервер в "Без бэкапа", строка говорит, что осталось. Висящие по такой метрике алерты закрываются.
- Настройка бэкапа из панели, упавшая на полпути, выносит сервер в "Проблемы" раздела "Бэкапы"
  с причиной и кнопками "Переделать настройку" и "Удалить настройку" (миграция 0127). Удаление
  снимает с клиента только то, что ставит панель; репозиторий на бэкап-сервере не трогается.
  Нужны helper backup-setup 0.39 и агент 2.45.
- Форма "Настроить бэкап" при работающем бэкапе предлагает переустановить поверх, в окне клиента
  кнопка "Переустановить бэкап".
- Ошибка прогона бэкапа на главной, в окне клиента и в алерте показывается с причиной: строкой
  ошибки restic из журнала (helper backup-setup 0.39).

## [1.4.321] - 2026-10-21

### Fixed
- Алерт диска и inode не срабатывает на скачок места на пару минут (скачивание образа, сборка,
  временные файлы, дамп): заход за порог алертит, если держится 30 минут. Отбой - когда значение
  ниже нижнего порога на 3 пункта и держится там 30 минут, поэтому больше нет пар у самого порога
  и отбоя "85% (было 85%)". Пока алерт висит, уровень не снижается, повторного сообщения на
  каждый заход за 90% нет.
- Критичное заполнение (95% по умолчанию) и быстрое приходят сразу, без выдержки. Быстрое - когда
  место ровно растет последние 10 минут и при таком темпе раздел заполнится за полчаса, в алерте
  "заполняется быстро: +N% в минуту, до 100% ~M мин".
- Второй заход диска за порог за 6 часов - одно сообщение "диск скачет 61-88%" и один отбой,
  когда успокоится. Серия мигания любой метрики теперь кончается после 6 часов без заходов, а не
  через 6 часов после первого.
- Известная проблема по диску не закрывается сама, пока идет выдержка алерта.
- Строка "Диск N%" на главной появляется с той же выдержкой, что алерт, и держится до отбоя.

## [1.4.320] - 2026-10-21

### Changed
- Версии ПО в карточке сервера: шаги "как исправить" читаются с первой строки. Сверху одной фразой
  что сделать и где ("поменять FROM на nginx 1.31 в сборке образов ... на ноде делать ничего не
  надо"), ниже строка на контейнер с главным действием, детали и команды по клику. Одинаковый текст
  для нескольких контейнеров один раз, длинный образ коротко (полный в подсказке и в командах), шаг
  одной строкой, "контейнер не нужен" и откат свернуты, время отчета одной строкой внизу.

### Fixed
- Шаг для контейнера без compose больше не говорит про замену строки в compose: "скачать образ и
  пересоздать тем же docker run".

## [1.4.319] - 2026-10-21

### Fixed
- Хронология сервера: "установлено ядро" и "после обновления нужна перезагрузка" пишутся по разу до
  следующей перезагрузки. Раньше каждый рестарт агента (обновление, установка helper'а) добавлял обе
  строки заново, до 15 одинаковых пар на сервер за неделю. Уже накопленные повторы убирает миграция
  0126.
- Выкладка контейнера через compose в хронологии - одно "перезапущен или пересоздан" вместо
  "остановлен", "запущен" и "перезапущен": остановку подтверждает второй отчет подряд, состояние
  created ждем до 15 минут.

## [1.4.318] - 2026-10-20

### Fixed
- После простоя самой панели (ребут машины, деплой, заморозка) первые 3 минуты серверы, которые
  до простоя были на связи, не показываются оффлайн в списке серверов и на главной, пока не придет
  их отчет. Сайты с проверкой через агента не краснеют с "агент не присылает результат", не
  открывают инциденты и не теряют аптайм, пока не придет свежий результат: свежий оценивается
  сразу. Если за это время отчет не пришел - обычный оффлайн или down с алертом.
- Эти 3 минуты отсчитываются и от пробуждения после заморозки процесса или машины: процесс раз
  в 10 секунд сверяет часы, провал больше минуты считается паузой. Работает в планировщике и в
  веб-воркерах.
- OOM, о котором сообщаем позже конца эпизода больше чем на 10 минут, помечен в первой строке
  "с опозданием на ...". У придержанного на час повтора указана причина: повторы в течение часа
  после прошлого сообщения собираются в одно. Раньше одиночный придержанный повтор, особенно
  отправленный после простоя панели, выглядел как свежий алерт.

## [1.4.317] - 2026-10-20

### Changed
- Бессрочный мьют "Диск: поломка" снимается сам, когда диск, из-за которого его ставили,
  заменили и массив собрался: пока идет восстановление, мьют держится, после снятия в Telegram
  одна строка, в журнале действий и хронологии запись "мьют снят: диск <серийник> заменен, массив
  собран". Работает и для мьютов, поставленных раньше. В карточке и в списке заглушенного подпись
  "снимется сам после замены диска и сборки массива".

## [1.4.316] - 2026-10-20

### Added
- OOM можно не алертить на час, день, неделю или постоянно прямо из блока OOM в разделе Память,
  куда ведет ссылка алерта: по виновнику (служба, контейнер или процесс, которые занимали память)
  или любой OOM сервера. Виновник - кто занимал память, а не первый убитый. OOM из-за других служб
  приходят, после OOM, из-за которого служба легла и не поднялась, алерт приходит и с мьютом.
  Заглушенные эпизоды серые, мьют виден чипом со сроком и в Заглушено.
- Ссылка алерта OOM открывает сам эпизод.
- 🔕 у строк Что сломано на главной дает выбор срока, временно заглушенное с главной уходит;
  у OOM мьют по виновнику.

### Changed
- Заглушенный OOM учитывается молча: после мьюта о том, что было во время него, не приходит.

### Fixed
- Заглушенный юнит с @ в имени уходит с главной.
- На телефоне строка эпизода OOM не сжимается в столбик.

## [1.4.315] - 2026-10-20

### Added
- Ретранслятор для агентов: сервер, который сам достает до панели, становится прокси до нее для
  агентов, чей адрес режут на пути к панели. Галочка в настройках сервера, helper relay-setup
  ставится как остальные (появляется в "Требует действий"). Прокси пускает только до панели,
  только с адресов серверов, выбравших ретранслятор, и только с логином, который выдала панель;
  порт для этих адресов открывается в ufw/firewalld. Выключили галочку - helper снимает прокси,
  свои правила фаервола и себя. Миграция 0125.
- Окно команды установки: путь агента в панель - напрямую, через ретранслятор, через локацию или
  свой прокси, логин и пароль подставляются в команду сами.
- Подсказка в карточке сервера, агент которого 10 минут не выходит на связь: поставить его через
  ретранслятор или локацию.

## [1.4.314] - 2026-10-20

### Added
- Агент за прокси (агент 2.44): для нод, чей адрес режут на пути к панели. В окне команды
  установки поле прокси (http://логин:пароль@хост:порт, https://, socks5://), команда
  дополняется в браузере, панель прокси и пароль не хранит. Установщик качает через прокси
  (--proxy) и пишет proxy= в конфиг агента, агент шлет через него отчеты, команды и
  обновления. Понимает и HTTPS_PROXY из окружения.
- Внешний IP сервера за прокси берется из поля "IP сервера", а не из адреса соединения:
  страна и проверки снаружи не уезжают на адрес прокси. В карточке видно, через какой
  прокси ходит агент.

## [1.4.313] - 2026-10-20

### Fixed
- OOM: юнит, процесс которого убит в его cgroup или вложенной (user@N.service/init.scope,
  session-N.scope), идет в алерт OOM, а не отдельным "упал юнит". На одном сервере рядом с OOM
  приходил "упал user@1001.service: убит сигналом KILL".
- Юнит, убитый KILL, ждет, пока helper дочитает журнал ядра за окно вокруг падения: "упал юнит"
  больше не обгоняет алерт OOM.
- Строка лога под упавшим юнитом без строк про другие юниты и рутины systemd, лучше без строки.

## [1.4.312] - 2026-10-20

### Changed
- Раздел Диск в карточке сервера: один блок "Место на дисках" вместо плиток "Диски" и отдельного
  "На что ушло место". На раздел одна строка: процент как у алерта, свободно и отдельно резерв root
  (df считает резерв занятым, отсюда было 79% сверху и 84% ниже у одного диска), прогноз под ней.
  Под разобранным разделом слева дерево каталогов, справа находки короткими строками: риск, что,
  размер, кнопка; пояснение и команда по клику, длинные хэши docker в командах сокращены.
  "Освободить безопасное" запускает все безопасные действия подряд одним подтверждением.
  Нагрузка дисков одной строкой внизу.

## [1.4.311] - 2026-10-20

### Fixed
- Пачки перезапусков подов больше не путают плановый выход воркеров с подвисанием ноды: поды
  с выходом по коду 0 и заглушенные в пачки не идут, а подвисание нужно подтвердить давлением
  на ноде (PSI) в минуты перезапусков или причинами подов (таймаут пробы, потерян lease kube-api).
- Неподтвержденные пачки считаются по подам, каждый со своей причиной.
- Выход с кодом 0 после "leader election lost" считается падением, а не плановым выходом.

### Changed
- В алерте про подвисшую ноду видно, чего ей не хватало: CPU, памяти или диска.

## [1.4.310] - 2026-10-20

### Changed
- Частые перезапуски подов: в алерте у каждого пода причина прошлого завершения: OOMKilled при
  лимите, убит по liveness/startup-пробе с ответом пробы, exit-код и строка из лога (агент 2.43).
- Пороги по причине: OOMKilled от 3 раз за сутки, падения и пробы от 5, выход с кодом 0 только
  в панели.
- Пачки: поды трех и больше ворклоадов разом значат, что подвисла нода или kube-api, они не идут
  в счет пода; от 3 пачек за сутки одна строка про ноду.

### Added
- Раздел кластера "Перезапуски", туда ведут алерт и строка в "Что сломано": когда, почему, лог
  прошлого запуска, команды kubectl, мьют ворклоада.

### Fixed
- Логи пода из нескольких контейнеров больше не падают с ошибкой 400.

## [1.4.309] - 2026-10-20

### Changed
- Вход под чужой учеткой без пароля админа и без диалога: одним кликом, только просмотр на час,
  аудит как был.
- Окно Пользователи в стиле панели: учетки плоскими строками как "Что сломано", роль чипом рядом
  с именем, доступ двумя короткими строками (разделы, группы), последний вход серым, "войти как"
  маленькой кнопкой при наведении и в шапке карточки учетки.

## [1.4.308] - 2026-10-20

### Changed
- Сервер бэкапов: давление только на диск во время prune и check больше не алертит каждый день.
  Алерт приходит, только если давление держится дольше 6 ч подряд, со строкой пояснения.
  Зависшие в D-state, память и дескрипторы на нем алертят с обычной выдержкой, обычные серверы
  как раньше. На главной строки нет до тех же 6 ч, в карточке в разделе Процессы желтая плашка,
  почему алерт не шлем.

## [1.4.307] - 2026-10-20

### Added
- Вход админа под чужой учеткой: в окне Пользователи кнопка "войти как" у не-админских учеток,
  после своего пароля панель открывается с правами пользователя (его разделы, группы и кнопки),
  только просмотр, на час. Сверху плашка с учеткой и кнопкой "Вернуться к себе", начало и конец
  входа в журнале действий, действия за это время помечены "от имени". Миграция 0124.

## [1.4.306] - 2026-10-20

### Added
- OOM: отдельное событие "нехватка памяти (OOM)" вместо "упал user@N.service: убит сигналом KILL".
  В алерте кого убили, кто занимал память, RAM/swap или лимит cgroup, какие службы упали, сколько
  раз за 7 дней. Критично, если убит процесс базы, докера или веб-сервера или служба не поднялась.
  Повторы за час приходят одним сообщением.
- Карточка: блок OOM в "Памяти" (30 дней, по клику убитые, кто занимал память, Mem-Info, задетые
  юниты), отметки OOM на графике памяти, плитка "OOM за 7 дней" на "Сводке", у юнита ссылка на
  эпизод и строка ядра.

### Changed
- Юниты, убитые OOM, не дают отдельного алерта, в "Что сломано" написано "убит OOM killer",
  user@N.service и user-runtime-dir@N.service не считаются упавшими.
- Агент 2.42 шлет счетчик OOM ядра целиком: раньше на каждом OOM агент перезапускался вотчдогом, и
  убийство терялось. Helper units-setup 0.5 разбирает журнал ядра (агент от kervax его не читает).
  Миграция 0123.

### Fixed
- Шаги "как исправить": замена образа в compose срабатывает и на строке с комментарием после тега, в
  кавычках и с лишними пробелами, закомментированные строки не трогает. Раньше sed молча ничего не
  менял, и перезапускался прежний образ.
- Правка и перезапуск сами говорят, вышло ли: "образ заменен" или "НЕ ЗАМЕНЕНО", "контейнер на
  новом образе" или "НЕ ОБНОВЛЕН" по docker inspect; так же у privileged и docker-сокета,
  обновления прокси, pg_stat_statements и репозитория NodeSource.
- Версии ПО: под шагами видно, что на ноде сейчас и когда был отчет агента, есть кнопка "Проверить
  сейчас"; пока шаги открыты, карточка обновляется с каждым отчетом, а если после перезапуска версия
  прежняя - прямо сказано, что образ не заменен.

## [1.4.305] - 2026-10-20

### Fixed
- Алерты: сообщение о новом при уже открытом алерте (еще один лог, второй упавший воркер, очередь,
  конфиг) начинается с нового, об объявленном раньше - одна строка "и еще N, о них уже сообщали".
  Раньше первой строкой шло уже объявленное, и такие сообщения выглядели повтором без отбоя, а новое
  пряталось ниже или в "и еще N".
- Алерты: тот же объект, снова поднявшийся до уже объявленного уровня (проблема, предупреждение,
  снова проблема), больше не шлет повторное сообщение до отбоя.
- Сервер бэкапов: новый проблемный репозиторий идет в списке первым.

## [1.4.304] - 2026-10-20

### Changed
- Алерты только о том, на что надо реагировать:
  - ошибки в логах: в Telegram и "Что сломано" только авария (в 20 раз больше обычного, от 1000
    строк за час, держится 2 часа, helper logerr-setup 0.3+), короткие всплески видны в разделе
    "Ошибки в логах" с историей за сутки;
  - изменился доступ: ключ, который парк уже видел (снимки и лента всех серверов), без алерта, в
    ленте с пометкой;
  - перезагрузка: алерт только на неожиданную; после reboot-required, при новом ядре или в окне
    обслуживания - плановая, только в хронологии;
  - рост памяти: алерт, только если памяти хватит меньше чем на трое суток;
  - прирост бэкапа: без отбоя "снова обычный".

## [1.4.303] - 2026-10-20

### Changed
- Главная, блок "Обновления": одна кнопка "Обновить все" - обновляет агент на всех отстающих нодах и
  дает команду ansible для устаревших helper'ов; перед запуском список, что и где обновится,
  прогресс и итог прямо в блоке, по каждой необновленной ноде - почему и что делать. У каждой
  строки своя кнопка "обновить", у агента еще canary на одну ноду. Баннер на "Серверах" работает
  так же.
- Редактор группы обновляет агент только на серверах своих групп.

## [1.4.302] - 2026-10-20

### Fixed
- LLM: разовый всплеск задержек больше не алерт. Всплески за сутки видны в разделе LLM (когда, до
  скольких, сколько запросов, была ли очередь), в Telegram и в "Что сломано" - только если задержка
  в разы выше обычного держится около получаса при 30+ запросах за 5 минут.
- Сервер бэкапов: чистку, выключенную руками (закомментированная строка cron), helper больше не
  включает при обновлении и переносе со старого скрипта. Команды prune-off / prune-on, во вкладке
  "Чистка" выключенная чистка видна честно, без алерта ротации (backupserver-setup 0.34).

## [1.4.301] - 2026-10-20

### Fixed
- В "Что сломано" и в списке серверов CPU, RAM, температура CPU и дисков, conntrack, коннекты СУБД
  и троттлинг мигали на минуту от одного всплеска в последнем отчете. Теперь они видны, только пока
  висит алерт: с его выдержкой и гистерезисом, а значение показывается текущее.
- Отбой алерта о троттлинге приходит после 15 минут без перегрева, а не после первой спокойной
  минуты.

## [1.4.300] - 2026-10-20

### Changed
- Docker, "Доступ к хосту": вместо общей строки "уберите privileged" готовые шаги под ноду - копия
  compose, правка только в блоке своего сервиса, проверка config, up -d этих сервисов и откат.
  privileged меняется на privileged: false (у VPN-образов сразу на нужные cap_add и devices), у
  CI-агентов сначала проверка, нужен ли docker внутри; docker-сокет уходит за прокси только на
  чтение; контейнеры одного проекта - одним блоком. Пути из меток compose (агент 2.41), у старого
  агента одна команда покажет, где compose.

## [1.4.299] - 2026-10-20

### Changed
- Покрытие бэкапа: заглушенные пункты видны сразу (скрыть можно, выбор запоминается) и показаны
  приглушенными карточками как "Бэкапится": значок, имя, экземпляр, что не бэкапится и как
  бэкапить отдельно, кнопка "вернуть" с подсказкой. Блок встает под более короткую колонку, при
  большом списке - на всю ширину в две колонки.
- Панель "Заглушено" в стиле остальной панели: плоские строки как в "Что сломано", имя сервера без
  синего подчеркивания, срок и "бессрочно" приглушенные без оранжевого, компактные поиск и
  переключатель. Плитка "Заглушено" на "Серверах" и "Бэкапах" и чип заглушенного в строках
  серверов без эмодзи, подписи обычным шрифтом.

## [1.4.298] - 2026-10-20

### Changed
- "Чистка" сервера бэкапов: у каждого пункта "как исправить" с готовыми командами под сервер и
  репозиторий - перевод со старого скрипта /etc/systemd-rest.conf на чистку панели (пробный
  прогон, перенос, проверка, первая чистка, откат), блоки старого скрипта на удаленные репозитории
  (закомментировать с копией файла и откатом), старая группа снапшотов (удалить или склеить,
  сначала без --apply), своя чистка ничего не удаляет, чистка не работает.
- Плашка старого скрипта: только живые репозитории, архив числом; блоки на удаленные репозитории
  списком в колонки, без "шлет ошибки каждый день", если скрипт не запланирован.
- Один репозиторий - одна строка со всеми причинами во вкладке, на главной и в алерте "ротация
  встала"; "261 дн. > 231" теперь "старейшему снапшоту 261 дн. при политике до 231".
- "Что сломано": строка про невычищаемые снапшоты говорит, что делать (перевести на чистку панели,
  удалить старые группы или в архив, нет чистки), и ведет на вкладку "Чистка".

## [1.4.297] - 2026-10-20

### Added
- Журнал ошибок панели. Панель сама записывает, на что люди натыкаются: падения бэкенда с коротким
  traceback, отказы на изменяющие запросы (кроме протухшего входа, неверного пароля и не прошедших
  проверку форм), команды агенту и настройку бэкапа, которые запустил человек и которые не прошли (с
  выводом helper-скрипта и параметрами), ошибки интерфейса и упавшие экраны. Одинаковые
  складываются со счетчиком, секреты маскируются, хранится 30 дней и не больше 5000 записей, в
  Telegram не уходит.
- Под шестеренкой "Сообщить о проблеме": пара слов, а адрес страницы, раздел, версия и ошибки за 15
  минут приложатся сами. Админу - окно "Ошибки панели" с разделами по видам, поиском и отметкой
  "разобрано", число неразобранного у шестеренки. Упавший экран вместо белой страницы показывает,
  что случилось, с кнопками "Сообщить о проблеме" и "Перезагрузить".
- ops/panel-errors.py: сводка свежих ошибок со всех панелей по ssh, только чтение. Миграция 0122.

## [1.4.296] - 2026-10-20

### Fixed
- Причина отказа "включить дамп" всегда видна под кнопкой: что упало и что сделать на сервере, с
  готовой командой. Раньше у MySQL 8 на хосте после "дампы НЕ включены:" стоял прочерк.
- Helper backup-setup 0.38: MySQL/MariaDB на хосте входит через /etc/mysql/debian.cnf,
  /root/.my.cnf, потом root через сокет (как инвентарь СУБД), дамп снимается тем же входом. MySQL 8
  из Ubuntu не пускает root без пароля, и включить дамп там было нельзя.
- Helper backup-setup 0.38: проверки дампа больше не выбрасывают ошибку. Проверка идет до записи на
  ноде: неудачная попытка ничего не оставляет, рабочий дамп при неудачной смене настроек остается
  как был. В mariadb:11 проверка через mariadb-dump, Redis без PONG - отказ с ответом базы.
- Если helper на ноде старше 0.38 и причина пришла пустой, панель пишет, какая версия стоит и как
  обновить.

## [1.4.295] - 2026-10-20

### Changed
- Версии ПО без поддержки: шаги "как исправить" короткие. Шаг - одна фраза и одна-две простые
  команды с готовыми папкой, файлом compose и сервисом (копия compose-файла, замена строки image,
  up -d с ps и логом), откат одной строкой и путь "контейнер не нужен" (down, если контейнер в
  проекте один, иначе rm только этого сервиса; у docker run - stop и rm). Без переменных на ноде,
  когда агент присылает метки compose.
- Агент 2.41 присылает метки compose контейнера (проект, сервис, папка, файлы) и каталоги named
  volumes на запись. Со старым агентом первый шаг находит их на ноде.
- Смена основной версии среды выполнения (например PHP 5.6 на 8.x) - одна заметка, что код может
  не завестись и сначала проверить на копии. Копия данных перед заменой образа только у Grafana,
  Redis и Valkey. Шаги пакетов хоста тоже короче.
- В строке ПО и над шагами видно, что это: контейнер, образ, папка compose и сервис. Шаги с
  командами пронумерованы.

## [1.4.294] - 2026-10-20

### Changed
- Если замечание с шагами исправления (старый прокси, docker-сокет, ключи от хоста, restart policy,
  обновления ОС, SSH, заброшенные учетки, юниты без enable, версии ПО без поддержки,
  pg_stat_statements) исправили, пока раздел открыт, раздел больше не пустеет сразу: на месте
  замечания зеленый бар, что изменилось (например образ прокси обновлен до 2.13.1), и кнопка
  "закрыть". Пустой раздел показывается после "закрыть" или ухода из раздела.

## [1.4.293] - 2026-10-20

### Changed
- "Заглушено" на "Серверах" - пятая плитка рядом с "Проблемы / Всего / Онлайн / Оффлайн": на каких
  серверах, сколько бессрочно и сколько истечет за сутки. По нажатию справа панель со всем списком:
  поиск по серверу и тексту, отбор "бессрочно / со сроком", группы по серверу, сколько осталось и до
  какого времени, переход в карточку на "Алерты" и снятие крестиком (снятое можно тут же вернуть).
  Сводка чипами над списком убрана: на сотне мьютов она закрывала страницу.
- На "Бэкапах" так же: плитка "Заглушено" (репозитории и пункты покрытия) и та же панель вместо
  сводки в подвале.

## [1.4.292] - 2026-10-19

### Changed
- В тестах, комментариях и прошлых записях CHANGELOG вместо поддоменов и доменов, взятых из живых
  случаев, нейтральные: form.shop.example, chat-dev.corp.example, docs-dev.corp.example,
  casino.example, site.example. Поведение панели и агента не меняется.

## [1.4.291] - 2026-10-19

"Как исправить" у старого образа прокси, входа по паролю SSH, давно не входивших учеток, конца
поддержки ПО и pg_stat_statements. Helper'ы sockfix-setup 0.2 и dbstat-setup 0.14 (раскатка
плейбуком kervax_helpers.yml).

### Added
- Старый образ внешнего прокси: у пункта в карточке Docker готовые команды под эту ноду, после
  ручного выполнения которых пункт уходит сам. Коды ответов доменов прокси до обновления (curl
  --resolve на адрес, где он слушает 443), копия compose рядом (.bak-kervax-image), новый тег ровно
  в той строке, где задан image, pull и up -d --no-deps только этого сервиса, проверка (ps, лог, те
  же коды через diff) и откат. На что обновлять: caddy-docker-proxy - 2.13.1, как в роли
  caddy-proxy, обычный caddy - 2.11, traefik - последняя ветка своей версии (v2.11 или v3),
  nginx-proxy - 1.11. Реестр-зеркало и вариант alpine сохраняются, своя сборка - только
  пересобрать. Тег тот же, а образ старый - прежний остается под тегом kervax-old для отката.
  Где compose-файл, проект, сервис и строка image, говорит helper sockfix-setup 0.2: теперь он
  описывает каждый внешний прокси, с docker-сокетом и без. Решение "оставить как есть": пункт
  уходит из "Требует действий", сводки Docker и группы ansible kervax_proxy_old.
- SSH и доступы: у пункта "SSH пускает по паролю, а порт открыт в интернет" - "как исправить".
  Сначала кому добавить ключ: учетка с паролем без ключей, в которую входили за 90 дней, или
  учетка, которая входила по паролю, хотя ключ есть (панель теперь запоминает последний вход по
  паролю). Пароль выключается отдельным файлом /etc/ssh/sshd_config.d/00-no-password.conf: в sshd
  побеждает первое значение, Include стоит в начале sshd_config, а 00- читается раньше
  50-cloud-init.conf, где cloud-init на Ubuntu включает пароль. У OpenSSH старше 8.2 строка
  встает первой в sshd_config, с копией. Дальше sshd -t и sshd -T до применения, reload ssh или
  sshd, напоминание не закрывать сессию до входа по ключу в новом окне, откат. Если пароль нужен:
  только из своих сетей (Match Address) или fail2ban. Решение "вход по паролю нужен".
- У учетки, в которую давно не входят, рядом с "учетка нужна" - "как отключить": проверить, что
  от нее ничего не работает (процессы, crontab, lingering, сервисы с User=), usermod -L -e 1,
  переименовать файлы ключей в .disabled, как вернуть; удалить совсем - отдельным путем, с
  предупреждением. root - только passwd -l и ключи, без срока учетки: истекшая root ломает ее cron
  и su.
- Версии ПО: у пункта о конце поддержки "как исправить". Куда обновляться - из снимка
  endoflife.date: самый новый поддерживаемый цикл своей основной версии (Grafana 13.1 на 13.2), а
  нет такого - самый новый вообще. Официальный образ с версией в теге: новый образ заранее, копия
  compose-файлов с .env и томов на запись при остановленном контейнере, смена тега только в строке
  image этого образа, up -d --no-deps только этого сервиса, проверка, откат из копии. Тег без
  версии - pull, образ собран на ноде - пересборка с --pull. Базы тегом командой не обновляются:
  дамп, копия данных и путь словами. Пакеты хоста через apt: PHP из sury рядом со старым,
  NodeSource, nginx.org, откат на точную версию пакета. Решения "обновить нельзя" и "отложить до
  конца поддержки" (отложенный пункт возвращается, когда поддержка кончилась).
- PostgreSQL, "Что грузит базу": у плашки "Самые долгие запросы покажет pg_stat_statements" -
  "как включить". CREATE EXTENSION первым (работает и до перезапуска и проверяет, что расширение
  есть в сборке), pg_stat_statements дописывается к текущему shared_preload_libraries, каждая
  библиотека своей строкой ('a,b' одной строкой PostgreSQL принимает за одну библиотеку и после
  перезапуска не поднимается). Параметр из конфига - ALTER SYSTEM и перезапуск контейнера или юнита
  экземпляра, из -c в command контейнера (ALTER SYSTEM его не перебивает) - правка compose с копией
  и diff. Проверка и откат. Helper dbstat-setup 0.14 сообщает, откуда задан
  shared_preload_libraries, роль helper'а, метки compose контейнера и юнит хостового экземпляра.
- Шаги "как исправить" у всех пунктов рисует один общий компонент, с вариантами "или" и откатом.

### Changed
- Установщик ставит caddy-docker-proxy 2.13.1-alpine вместо 2.10-alpine (сборка 06.2025, панель
  сама помечала такие хосты как старый прокси).

### Fixed
- root с паролем на ноде с PermitRootLogin no считался учеткой с доступом и попадал в "давно не
  входят". Учетки с uid 0 теперь судятся по PermitRootLogin.
- "ClickHouse 22.04 без поддержки" у clickhouse-server:25.6: метка версии образа была от базового
  Ubuntu. Метка теперь учитывается, только если это цикл из таблицы сроков.
- Версии ПО на телефоне: срок уезжал в колонку точки и раздувал ее.
- Первый час после включения pg_stat_statements панель писала "база почти не нагружена": в снимке
  часовой давности запросов еще не было. Теперь - что запросы появятся примерно через час.

## [1.4.290] - 2026-10-19

Агент 2.40 (раскатка из карточки сервера, как обычно).

### Fixed
- Ложный алерт "зависли в ожидании диска или сети 8 процессов (D-state): postgres (7), systemd (1)",
  который на базе под тяжелой выгрузкой висел три дня. Это не зависание: в D каждый раз другие
  процессы postgres на миллисекунды ждут чтения с диска, за пять минут их было 126 разных, в
  среднем 5, а ядро (hung_task) не нашло ни одного зависшего. Число бралось из одного снимка
  /proc, а отбой ждал часа без единого отчета с 5 и больше, которого на такой ноде не бывает.
  "systemd (1)" - дочерние процессы systemd в момент запуска helper'ов по таймеру. Теперь по числу
  процессов в D панель не алертит вовсе, в том числе у агентов старше 2.40: оно остается в
  карточке справкой, а висящий алерт закрывается одним отбоем после часа спокойствия.

### Changed
- Агент 2.40 считает зависшие так же, как ядро: тот же процесс (pid и starttime) в D отчет за
  отчетом и ни одного переключения контекста дольше 2 минут. Отсчет агент держит между отчетами,
  переключения читает из /proc/PID/status только у процессов в D. В отчете dstate.stuck (процесс,
  PID, wchan, сколько висит), счетчик hung_task_detect_count ядра и его рост за 10 минут. Алерт
  "Сервер задыхается" и строка в "Что сломано" - только по ним, с именем процесса: "завис postgres
  (PID 4242) в ожидании диска или сети 18 мин, wchan ...", второй строкой - что это значит и где
  смотреть (/proc/PID/stack, dmesg). Выдержка та же, что у всего давления.
- Карточка "Давление на ресурсы": плитка D-state красная только при зависших и показывает, кто и
  сколько висит, иначе обычная с пометкой "сменяются, зависших нет". Подпись про "все стоят"
  честнее: ядро считает это по каждому CPU отдельно, и на многоядерном сервере 18% не значит, что
  стоял весь сервер.

## [1.4.289] - 2026-10-19

Плитки сводки на "Докере", "Кубере", "Сервисах" и "Бэкапах" нажимаются.

### Changed
- Плитки сводки на "Докере", "Кубере", "Сервисах" и "Бэкапах" нажимаются и фильтруют список под
  ними, как на "Серверах" и "Сайтах". Нажатая плитка в рамке, повторное нажатие или чип "фильтр:
  ..." над списком снимают фильтр, поиск работает поверх. Плитка-итог (хосты, кластеры, ноды с
  сервисами) снимает фильтр. Отбор считается теми же условиями, что и число в плитке, а под
  именем хоста видно, что нашлось: остановленные, упавшие и unhealthy контейнеры, поды и ноды не
  в порядке, сроки и Flux, очереди и сайты, проверка восстановления. На "Сервисах" у отобранных
  нод остаются только чипы сервисов нажатой плитки, на "Бэкапах" плитка оставляет свой блок
  страницы, "Восстановление проверено X из N" - клиентов без пройденной проверки.

## [1.4.288] - 2026-10-19

Панель в локальной сети ставится одной командой, установщик агента (панель раздает его сама).

### Added
- `quickstart.sh --local-ca` (и `quickstart-ru.sh`): панель в локальной сети. На ВМ в домашней
  или офисной сети quickstart ставил панель, но https не поднимался: Let's Encrypt не достает до
  приватного адреса, а имя `<приватный-IP>.sslip.io` за роутером с защитой от DNS rebinding
  (OpenWrt, все на dnsmasq) не резолвится вовсе, и агенты не ставились. С `--local-ca` адрес
  панели - сам IP в локалке (`https://192.168.1.10`, без DNS и `/etc/hosts`), сертификат выдает
  внутренний CA caddy. Он включается метками на контейнере панели (оверлей
  `compose.localca.yml`: `tls internal` для сайта панели и `default_sni`, без него панель по IP
  отвечала `tlsv1 alert internal error`), без лишнего контейнера, и остальные сайты общего caddy
  остаются на Let's Encrypt. Корень CA quickstart кладет в `data/panel-ca.crt` и печатает его
  отпечаток, проверка https в конце идет этим корнем. Повторный запуск (обновление) режим помнит.
  Можно и `--local-ca --domain <имя>`, тогда имя должно резолвиться на машинах с агентом.
- Команда установки агента везет корень CA панели, если в `data/panel-ca.crt` он есть (внутренний
  CA caddy или свой корпоративный): `curl --cacert` проверяет им панель, `install.sh --ca-file`
  кладет его в системное хранилище ноды (Debian/Ubuntu/Alpine, RHEL/Fedora, SUSE) и проверяет
  https уже через него, как будет ходить агент. Проверка сертификата нигде не отключается.
  `--uninstall` корень снимает (с инстансом - только корень этого инстанса). Сам корень панель
  отдает по `/api/agent/ca.crt`, чтобы импортировать в браузер.
- docs/install.md и install.ru.md: раздел про локальную сеть, DNS rebinding и `/etc/hosts`, три
  строки в "Если что-то пошло не так".

## [1.4.287] - 2026-10-19

### Fixed
- Алерт по 5xx срабатывал на выкладку: пока docker пересоздает контейнер, nginx перед ним
  секунды отдает 502 (имя не резолвится, порт еще не слушают). Две выкладки за восемь минут дали
  три минуты с ошибками, и предел "не меньше трех минут" не спас. Теперь минута не считается
  сбоем, если ее 5xx почти все (от 80%) - отказы связи с контейнером, который выкатили в пределах
  трех минут: в хронологии сервера новый образ, "перезапущен или пересоздан", новый или
  удаленный контейнер. Контейнер узнается по имени из error-лога (backend - это и
  app-backend-1), адрес сети docker без имени - контейнер, которого уже нет. Упал и поднялся сам
  - не выкладка, такие минуты считаются, как и отказы другого контейнера и медленные ответы.

## [1.4.286] - 2026-10-19

Установщик агента (панель раздает его сама, на нодах ничего обновлять не нужно).

### Fixed
- `install.sh --uninstall` снимал агента не до конца: юниты helper'ов он снимал по своему списку,
  а список отстал от helper'ов. После снятия на ноде оставались таймеры, path- и service-юниты
  kervax-changes, cron, disk-health, disk-usage, du-req, fpm, logerr, sockfix, units, units-req,
  web-rate, workers, они продолжали запускаться впустую, а еще /etc/cron.d/kervax-backup и
  /var/lib/kervax со спулами запросов. Теперь uninstall снимает все юниты по маске kervax-* (сначала
  таймеры и path-юниты, потом сервисы), удаляет их файлы, drop-in'ы и ссылки включения, делает
  daemon-reload и reset-failed, удаляет cron helper'ов, /var/lib/kervax, локи в /run и sudoers
  kervax-*. Из контейнеров снимается только свой kervax-docker-proxy (и его копия от обновления),
  чужие socket-proxy на ноде остаются. Ночная чистка репозиториев на сервере бэкапов
  (/etc/cron.d/kervax-prune-*) остается вместе с restic, который она запускает, uninstall пишет,
  что осталось и как снять. Тест сверяет каждый юнит, cron и каталог, которые пишут *-setup.sh, с
  тем, что снимает uninstall, так что новый helper вне маски не пройдет. То же в install-ru.sh.

## [1.4.285] - 2026-10-19

Агент 2.39 (раскатка из карточки сервера, как обычно).

### Added
- Обновления ОС: у каждого пункта "как исправить" - готовые команды под эту ноду, после ручного
  выполнения которых пункт уходит сам. Список пакетов: apt update и, если автообновлений нет,
  ежедневный apt update без автоустановки. Обновления безопасности: unattended-upgrades (ставит
  только исправления из репозитория дистрибутива, docker и другие сторонние репозитории не трогает,
  конфиги оставляет, ничего не удаляет и сам не перезагружает) - поставить, включить, прогнать
  сейчас; если включены, но не запускаются - проверить таймеры и лог. Перезагрузка: сначала
  docker update --restart и systemctl enable для того, что после нее не поднимется, потом reboot,
  с напоминанием про консоль и старое ядро в меню GRUB. Конец поддержки Ubuntu: Ubuntu Pro (pro
  attach, исправления до конца ESM) или переезд через do-release-upgrade; Debian - на следующую
  версию по release notes; RHEL, AlmaLinux, Rocky - leapp.
- Агент 2.39 видит подключенный Ubuntu Pro (репозиторий ESM Infra в apt): конец поддержки тогда -
  конец ESM, и пункт молчит до полугода перед ним ("исправления Ubuntu Pro (ESM) для Ubuntu 20.04
  кончатся 30.04.2030").

### Fixed
- "Список пакетов не обновлялся" висел, хотя apt update шел каждый день: агент брал только отметку
  хука update-notifier, а без пакета update-notifier-common ее нет, и тогда смотрел на каталог
  списков, который у дистрибутива без поддержки больше не меняется. Агент 2.39 берет самую свежую
  из отметок, включая ежедневный прогон apt.systemd.daily.

## [1.4.284] - 2026-10-19

helper cron-setup 0.2 (ставит плейбук helper'ов).

### Fixed
- Ложный алерт "крон висит 47721 сут 20 ч" у минутной задачи с отбоем через минуту. ps из
  procps-ng 4.0.4 (Ubuntu 26.04) печатает etimes 4123168608 у процесса, который родился, пока ps
  читал /proc: CRON только что запущенной копии выглядел 130-летним. Та же цифра оседала в кэше
  helper'а как длительность законченной копии, и месяц задача показывала "обычно до 47721 сут", а
  предел "висит" у нее был в 130 лет. Панель считает копию старше аптайма ноды только что
  начавшейся и не верит длительностям дольше 400 дней; cron-setup 0.2 сверяет etimes с
  /proc/uptime и выбрасывает такие длительности из кэша.

## [1.4.283] - 2026-10-19

helper logerr-setup 0.4 (ставит плейбук helper'ов).

### Fixed
- Живая нода выглядела недоступной: панель отвечала 400 на каждый ее отчет. helper ошибок в
  логах обрезает пример строки по байтам (mawk, LC_ALL=C) и оборвал его посреди русской буквы,
  агент кладет файлы helper'ов в отчет как есть, а один битый байт UTF-8 ронял разбор всего
  тела. Теперь панель заменяет битые байты на U+FFFD и принимает отчет, а logerr-setup 0.4
  пропускает свой отчет через iconv -c перед выдачей.

## [1.4.282] - 2026-10-19

helper backupserver-setup 0.33 (ставит плейбук helper'ов).

### Added
- Переименованный сервер можно склеить с его прежним именем. forget группирует снапшоты по хосту
  и тегам и последние снапшоты каждой группы держит всегда, поэтому история под старым именем не
  уходила никогда и висела как "старые снапшоты не вычищаются". helper 0.33 умеет
  merge-group <репозиторий> <старое имя> <новое имя>: restic rewrite --new-host --forget отдает
  снапшоты новому имени (данные не копируются), дальше их чистит общая политика. Только старую
  группу в живую: старое имя не бэкапилось неделю, у нового снапшоты есть; без --apply команда
  только показывает, что сделает. Панель сама ничего не запускает, дает команду.
- Раздел "Чистка" бэкап-сервера: у каждого репозитория, где старье пережило политику, причина и
  тут же действия - склеить с прежним именем, в архив, как удалить. Раньше была одна строка, а
  кнопки только под репозиторием в разделе репозиториев. Над группами одной фразой, почему
  старая группа сама не уйдет.

### Changed
- Причина словами вместо "233 дн. > 231, старая группа X: 15 снапшотов": "сервер переименовали
  из X: 15 снапшотов под старым именем, по 19.07.2026" (самая свежая группа началась не позже
  недели после конца старой, пути и теги те же) или "группа X больше не бэкапится: 15
  снапшотов, по 19.07.2026". Так же в Что сломано и в алерте. Перевод в английской панели.

### Fixed
- forget-group (и новый merge-group) молча выходили с ошибкой, если у репозитория нет своего
  prune-скрипта: sed по несуществующему файлу при pipefail ронял команду до первого сообщения.

## [1.4.281] - 2026-10-19

### Added
- Обновления ОС: у каждого пункта (конец поддержки, отложенная перезагрузка, обновления
  безопасности, давно не обновлявшийся список пакетов) кнопка решения "так и должно быть" -
  обновить ОС нельзя, перезагружать нельзя, обновлять нельзя; в шапке карточки "все так и оставить".
  Обновить ОС можно не всегда: старый сервер бэкапов, софт, который не встанет на новую версию.
  Принятый пункт уходит из Требует действий и счетчика раздела, в карточке виден приглушенным с
  кнопкой "вернуть". Решение хранится в alert_mutes (osupd:eol, osupd:reboot, osupd:security,
  osupd:apt) и в Заглушено не попадает, как и другие решения.

### Changed
- Конец обычной поддержки Ubuntu LTS говорит, что делать: исправления безопасности дальше только в
  Ubuntu Pro (ESM до такого-то числа, pro attach) или после переезда на новую LTS. Если и ESM
  кончился (16.04 после 30.04.2026), так и написано: обновлений безопасности больше нет.
  Перевод этих текстов и пункта про ядро в /boot в английской панели.

## [1.4.280] - 2026-10-19

### Fixed
- Ошибки в логах: объявленный алерт держался любым часом с ошибками - выдержки у него не было.
  Две минутные выкладки панели за час (по полторы сотни строк connection refused в ее caddy)
  продлевали алерт, поднятый еще по старому правилу, снова и снова. Теперь он держится, пока выше
  половины порога хотя бы три 10-минутные корзины из шести, иначе отбой.
- Упавшие служебные таймеры дистрибутива не алертят и в Что сломано не попадают: fwupd-refresh
  (метаданные прошивок, на виртуалке и за закрытым CDN падает каждый прогон), motd-news, apt-news,
  esm-cache, update-notifier. В разделе юнитов они видны как есть; алерт, объявленный по ним раньше,
  гасится без отбоя.

## [1.4.279] - 2026-10-19

Новый helper sockfix-setup 0.1 (ставит плейбук helper'ов).

### Added
- Внешний прокси держит docker-сокет - панель показывает готовое исправление, а не общий пример.
  helper sockfix-setup раз в 10 минут находит такой caddy-docker-proxy и правит копию того самого
  compose-файла, из которого он запущен: сокет уходит из volumes, в environment добавляется
  DOCKER_HOST (и CADDY_INGRESS_NETWORKS, если его нет, по сетям работающего контейнера), сервис
  подключается к сети docker-api, добавляются сервис docker-api (wollomatic/socket-proxy только на
  чтение, с настоящим gid сокета) и его внутренняя сеть. Правка текстом: комментарии и порядок
  ключей остаются. docker compose config должен принять результат и показать, что сокета нет.
  Копия лежит на ноде в /var/lib/kervax/sockfix/<проект>.yml, доступ только root: секреты из
  compose ноду не покидают, в отчет идет разница со скрытыми значениями секретов.
- В карточке Docker, раздел "Доступ к хосту": разница с нынешним файлом (добавленное зеленым,
  убранное красным) и три команды - применить (с копией старого файла), проверить, вернуть как было.
  Сама панель ничего не применяет: у агента к Docker только чтение и перезапуск, и правка прокси
  панелью сделала бы взлом панели root на всех серверах.
- Если файл не поправить надежно (якоря YAML, ключ записан в одну строку, несколько compose-файлов,
  смонтирован весь /var/run, traefik или nginx-proxy) - причина словами и пример руками с настоящими
  gid, именем сервиса и сетями. Без helper'а - как раньше, с подсказкой его поставить.

### Docs
- Кадр готового исправления в README, демо-данные с прокси, который держит сокет.

## [1.4.278] - 2026-10-19

logerr-setup 0.3 (ставит плейбук helper'ов).

### Changed
- Рост памяти алертит, только если при таком росте свободной памяти сервера не хватит на неделю
  (меньше трех суток - проблема). Раньше алертил любой ровный рост от 100 МБ за четыре дня: Prometheus
  с +31 МБ в сутки на ноде, где гигабайты свободны, будил в три ночи. Растущие делят память между
  собой: срок считается по их суммарному росту. Остальной рост виден в карточке серым, без алерта и
  без строки в Что сломано; уже ушедший алерт по старому правилу закрывается молча, без "больше не
  растет".
- Ошибки в логах: копии одного ворклоада (реплики деплоймента, стейтфулсета, демонсета) - один лог,
  одно сообщение. Три реплики ingress-nginx давали три сообщения за пять минут, по одному на каждую,
  перешедшую порог. Копия без истории (новый под после выкатки) всплеском не считается. Старые мьюты
  на отдельный под глушат весь ворклоад.
- Ошибки в логах: всплеск должен держаться - выше порога хотя бы 40 минут из последнего часа
  (logerr-setup 0.3 шлет счет по 10-минутным корзинам). Бот, упершийся в limit_req на пять минут,
  держал алерт час, пока его строки не уходили из часового окна. С helper'ом 0.2 - по часу, как раньше.
- logerr-setup 0.3 не считает ошибками строки nginx, которые вызвал клиент: отказы limit_req и
  limit_conn, правила deny, нет файла (404), каталог без индекса, тело больше client_max_body_size,
  неудачная basic auth, неудачный TLS-хендшейк клиента, "while sending to client" (клиент ушел),
  "Primary script unknown" (404 через PHP-FPM). nginx пишет их как [error].
- Английская панель переводит тексты ошибок в логах и роста памяти.

## [1.4.277] - 2026-10-19

### Fixed
- В английской панели в шапке кластера Kubernetes было "namespace 7": подпись не переводилась. Теперь
  "namespaces 7", как "nodes" и "pods" рядом.

### Docs
- docs/make-shots.py переснимает отдельные кадры: SHOTS_ONLY=kube,home, остальные файлы не трогаются.

## [1.4.276] - 2026-10-19

### Changed
- Английская панель переводит тексты проблем и советов, которые бэкенд собирает по-русски: открытые
  порты, SSH и доступы, обновления ОС, диски и износ SSD, 5xx и причины у upstream, очереди, воркеры,
  кроны, базы, Flux, строки шума в истории алертов. Перевод принимается, только если в строке не
  осталось кириллицы, иначе она показывается как пришла: полурусская строка хуже русской.

### Fixed
- В английской панели загрузка GPU и диска и фаза загрузки ответа у монитора были подписаны "swap
  in": одно русское слово "загрузка" на четыре смысла. Теперь utilization, download и swap in/out
  раздельно.

### Docs
- README и лендинг переписаны под нынешнюю панель, кадры новые: порты снаружи, SSH и доступы,
  уязвимости, карточка сервера, износ SSD и кто пишет на диск, заполнение и на что ушло место, GPU и
  LLM, базы, очереди и кроны, Kubernetes, история алертов.
- Демо-данные (docs/demo-seed.py) показывают все это на вымышленных нодах: текущие версии helper'ов и
  агента, форматы блоков как у настоящих. Съемка идет в UTC: SQLite отдает время без пояса, и на
  машине не в UTC графики уезжали на разницу поясов.

## [1.4.275] - 2026-10-19

### Added
- Почему nginx отвечал 502/504 (helper webserver-setup 0.26). Алерт по 5xx говорил, сколько ошибок,
  какими кодами и на каких путях, а за причиной надо было идти в error-лог на сервер. Теперь helper
  разбирает строки error-лога nginx про upstream и называет, до кого nginx не достучался и как: не
  принимает соединения (111), очередь сокета полна (11, php-fpm listen.backlog), сокета нет, нет
  прав на сокет, не принял соединение или не ответил вовремя, нет живых серверов в группе, недоступен
  по сети, закрыл или сбросил соединение, заголовок больше буфера, имя не резолвится, TLS к бэкенду,
  ответ не по протоколу. "FastCGI sent in stderr" (вывод PHP) и "while sending to client" (клиент ушел
  сам) причиной не считаются, уровни ниже error тоже.
- Адрес контейнера docker заменяется его именем ("app-backend-1:8000" вместо "172.18.0.5:8000"),
  адрес пода - именем upstream ingress-nginx из его access-строки с 5xx.
- Error-лог хостового nginx: путь берется из error_log server-блока (свой, унаследованный или по
  умолчанию из nginx -V) и пишется в карту логов пятой колонкой. Раз в минуту читается только новый
  кусок, один раз на все access-логи, которые его делят, и строки делятся между сайтами по полю
  "server:"; строки сайтов, которых нет ни у одного access-лога (server_name _, regexp), идут первому.
  У nginx в контейнере ошибки и так лежат в его json-логе рядом с запросами.
- Причина попадает в алерт ("Почему: app-backend-1:8000 не принимает соединения - 44"), в строку
  отчета, в "Что сломано" (по последней минуте, без заглушенных логов) и в карточку ошибок 5xx в
  разделе Веб. Хранится в минутах с ошибками (web_error_samples.ups, миграция 0121).

## [1.4.274] - 2026-10-19

### Fixed
- Всплеск ошибок в логах: пока истории меньше 4 часов, нужно не 2000, а 20 000 строк за час. В первые
  часы после раскатки helper'а пришел алерт на ZooKeeper, который давно и постоянно пишет
  BindException: без истории постоянный поток не отличить от всплеска. 20 000 за час, пять строк в
  секунду, - уже авария, даже если так было всегда.
- Счет ошибок в логах (helper logerr-setup 0.2): строка стека - не отдельная ошибка. "3.
  DB::Exception::Exception<>(...) @ 0x..." у ClickHouse, "at ...(Bar.java:12)" у Java и Node, "#3
  /app/x.php(12): ..." у PHP, "Caused by:" и "... 12 more" не считаются: одно исключение с тридцатью
  строками стека шло за тридцать ошибок, и под ClickHouse добирал порог несколькими десятками
  исключений. Сама строка ошибки, с которой начинается стек, считается, как раньше.

## [1.4.273] - 2026-10-19

### Fixed
- Воркеры (helper workers-setup 0.3): перезапуск после выхода с кодом 0, если копия проработала
  минуту и больше, - плановый, а не падение. Слушатель очереди, который обработал пачку и вышел (или
  уперся в лимит задач и памяти), считался "падает и поднимается": пятнадцать таких копий давали
  алерт за алертом. Плановые перезапуски видны в разделе отдельно, алерта нет. Выход с другим кодом
  или после работы меньше минуты - по-прежнему падение. Времена перезапусков, накопленные 0.2,
  сбрасываются.
- Копии одной программы (numprocs у supervisor, кластер pm2) - одна беда и одно сообщение: "воркер
  listen ... падает и поднимается - так 10 копий из 15". Мьют ставится на программу; старые мьюты
  по копиям глушат, когда заглушена каждая копия в беде.
- Одна беда - одно сообщение: пока алерт открыт, то, о чем уже сказали, не новость, даже если ушло
  из беды и вернулось. Копии воркера по очереди уходили и возвращались, и каждое возвращение
  приходило новым сообщением, десять за полтора часа. Касается всех видов с перечнем: диски, юниты,
  перезапуски, базы, конфиги, сертификаты, очереди, воркеры, кроны, ошибки в логах, PHP-FPM.
  Сломалось то, чего в этом алерте еще не было, - сообщение, как раньше.
- Давление: процессы ждут диск, а локальные диски почти свободны (сетевая файловая система,
  хранилище гипервизора) - так и сказано, без строки "sda занят на 0%".

### Added
- Распорядок: давление, тормозящий диск или CPU каждый день в одно и то же время (плановый бэкап,
  проверка репозитория) не алертят. На сервере бэкапов "диск не успевает" приходил каждый день в
  13:13 и отбивался к 15:00. Эпизод, который начался в то же время (плюс-минус 45 минут) в каждый
  из двух прошлых дней и каждый раз прошел сам не дольше чем за 6 часов, не присылает ни алерта, ни
  отбоя, а в "Что сломано" подписан "так каждый день в 13:13-15:00, алерт не шлем". Держится на час
  дольше обычного конца - приходит алерт с пометкой, что сегодня дольше обычного.

## [1.4.272] - 2026-10-19

### Added
- Пулы PHP-FPM (helper fpm-setup 0.1, нужен на всех нодах, без php-fpm делает один ps и выходит).
  Раз в минуту helper находит мастера php-fpm на ноде (контейнеры Docker, поды Kubernetes, хост) и
  читает их конфиг внутри корня процесса: пулы, listen, pm, pm.max_children, request_slowlog_timeout,
  request_terminate_timeout; include разворачивается на своем месте, так что секция после него
  перекрывает значения из подключенных файлов. Трижды за прогон с шагом в секунду считаются
  соединения пула по /proc/PID/net его сети: установленные на порт или сокет пула - обслуживаемые и
  ждущие запросы, очередь слушающего TCP-сокета и то, что сверх воркеров, - ждущие. Страница статуса
  не нужна. Лог FPM (лог контейнера или error_log на хосте) читается по смещению: упоры в
  pm.max_children, медленные запросы и убитые по таймауту, по пулам, в 10-минутных корзинах за
  сутки, последний пример со скрытыми паролями. Путь из конфига контейнера с ".." или необычными
  символами не читается и в команду не попадает. Раздел PHP-FPM в сервисах (группа Веб): воркеры из
  предела, соединения и очередь сейчас, за час и сутки, последний медленный или убитый запрос,
  подсказка, если пул упирается в предел 5 из стокового образа, фильтр "С проблемами".
- Алерт "PHP-FPM не справляется": запросы ждали свободного воркера не меньше 15 минут из часа, или
  пул упирался в pm.max_children не меньше 60 раз за час, или по таймауту убито не меньше 20
  запросов за час. От 45 минут очереди или сотни убитых - проблема. Медленные запросы только
  показываются. Отбой при половине порогов, мьют по пулу на день, неделю или постоянно.

## [1.4.271] - 2026-10-19

### Added
- Ошибки в логах контейнеров и подов (helper logerr-setup 0.1, нужен на всех нодах). Раз в минуту helper
  считает строки с ошибками во всех логах контейнеров ноды: json-file Docker и логи подов Kubernetes.
  Ошибка - ERROR, FATAL, CRITICAL, PANIC, Exception, трейсбек Python, [error] [crit] [alert] [emerg] nginx
  и Apache, level=error и "level":"error" структурных логов, PHP Fatal и Parse error, Uncaught. Лог
  читается с места, где кончился прошлый раз: новый - с конца, обрезанный или сменившийся - с начала,
  больше 8 МБ за минуту - последние 8 МБ со счетом в пропорции, всего не больше 64 МБ за прогон. Счет
  идет в 10-минутные корзины за сутки, последняя строка с ошибкой хранится как пример, пароли в ней
  скрыты. На ноде с почти четырьмя сотнями контейнеров прогон занимает около секунды. Раздел "Ошибки в
  логах" в сервисах: за час из скольких строк, за сутки, обычный час, последняя строка, фильтр "Со
  всплеском". Воркеры, кроны и логи собраны в группу меню "Процессы".
- Алерт "Всплеск ошибок в логах": за час не меньше 200 строк с ошибками и в пять раз больше обычного
  часа этого же лога; пока истории меньше 4 часов, обычного не знаем, и нужно не меньше 2000. В
  двадцать раз больше обычного и от тысячи - проблема. Лог, где ошибки есть всегда, не алертит, пока
  их не стало в разы больше. Отбой при половине порогов. Мьют по одному логу на день, неделю или
  постоянно.

### Fixed
- Инвентарь СУБД (helper dbstat-setup 0.13) в контейнере PostgreSQL, где суперпользователь задан
  через POSTGRES_USER, сначала входил под ролью postgres, которой там нет: каждый прогон оставлял в
  логе базы два десятка строк FATAL: role "postgres" does not exist, раз в 15 минут на каждом таком
  контейнере. Нашлось новым счетом ошибок в логах. Сейчас первой пробуется роль из POSTGRES_USER, а
  вторая - только если первая не смогла подключиться, а не после запроса, который упал.

## [1.4.270] - 2026-10-19

### Added
- Кроны на хосте и в контейнерах (helper cron-setup 0.1, нужен на всех нодах). Раз в минуту helper
  находит демоны cron ноды (cron и cronie, busybox crond, supercronic; хост, контейнеры Docker, поды),
  читает их crontab и смотрит, какие задачи идут сейчас: сколько копий каждой, сколько идет самая старая,
  сколько процессора съела копия вместе со всеми своими детьми. Закончившаяся копия запоминается со
  временем работы, последние десять на задачу. На хосте журнал дает последний запуск и число запусков за
  сутки, читается по курсору. Раздел "Кроны" в сервисах: задачи по демонам, расписание, последний запуск,
  обычная длительность, идущие копии, фильтры "Идут сейчас" и "С проблемами". Стандартные строки
  run-parts базовых образов в контейнерах не показываются, пока не запущены. Окно сервисов по ссылке из
  алерта открывается и у ноды, где кроме крона ничего нет; в список нод раздела такая нода не попадает.
- Алерт "Крон наслаивается или висит". Наслаивается: новая копия запустилась, пока старая не кончилась,
  и вторая идет дольше 15 минут; задача раз в минуту, которая иногда работает 70 секунд, не в счет. Пять
  копий и больше - проблема, иначе предупреждение. Висит: самая старая копия идет дольше трех обычных и
  дольше обычного плюс час, но не меньше часа; обычное - самая долгая из прошлых копий, без истории
  предел 6 часов. Копии крутят процессор в среднем на ядро и больше - проблема. Отбой наслоения с
  запасом: держится, пока вторая копия старше семи с половиной минут. Мьют по одной задаче на день,
  неделю или постоянно.
- Выброшенный вывод. Куда уходят stdout и stderr задачи, helper читает по самой строке крона:
  перенаправления по порядку, конвейеры, списки команд. Если вывод доходит до cron, а почты на сервере
  нет (или MAILTO=""), в строке задачи сказано, что он выбрасывается; отдельно отмечена частая ошибка
  2>&1 >> log, при которой stderr уходит не в лог, а в cron. На хосте видно, сколько раз за сутки cron
  выбросил вывод. Пароли в командах (password=, mysql -p, user:pass@ в адресе, curl -u, Bearer) скрыты до
  записи отчета.

## [1.4.269] - 2026-10-18

### Added
- Сколько ждет самая старая задача в очереди (helper queues-setup 0.4). В Redis - по времени постановки
  задачи в голове списка: Sidekiq (enqueued_at), RQ (enqueued_at хэша задачи), BullMQ (timestamp и delay),
  Laravel под Horizon (pushedAt); в таблицах баз - когда стала готовой самая давняя из готовых строк, у
  всех систем, кроме Hangfire (в его таблице очереди времени нет). В разделе "Очереди" у строки "самая
  старая ждет 12 мин". Новое правило алерта "Очередь растет и не разбирается": очередь стоит - самая
  старая задача ждет больше часа и ее никто не взял за полчаса. Очередь, в которую больше не пишут, не
  растет, и правила роста ее не видели. Как и остальные правила, только от сотни задач в очереди; у
  растущей очереди в алерте сказано, сколько ждет самая старая.
- Упавшие задачи, раз в 5 минут: мертвые задачи Sidekiq (dead), реестр упавших RQ, упавшие BullMQ,
  таблица failed_jobs Laravel, транспорт упавших Symfony Messenger, failed_at Delayed Job, ошибки GoodJob,
  Solid Queue (failed_executions), Que (expired), Oban и River (discarded), pg-boss (failed). У брокера в
  разделе: сколько упало за час и сутки, какие классы задач падали чаще (среди последней сотни) и первая
  строка последней ошибки, значения после password=, token= и похожих скрыты. Laravel и Symfony пишут
  время в часовом поясе приложения, поэтому их упавшие считаются по id строк: id час и сутки назад
  хранятся в истории на ноде, первые сутки окно короче и так и подписано. Laravel failed_jobs - отдельная
  карточка без очередей.
- Алерт "Всплеск упавших задач": за час упало не меньше сотни и в пять раз больше обычного часа суток;
  пока истории меньше четырех часов, обычного не знаем, и нужно не меньше пятисот. Отбой - когда за час
  меньше половины порога. Мьют по одному брокеру на день, неделю или постоянно; всплеск есть в "Что
  сломано" и в фильтре "С проблемами".

### Fixed
- Обратный слэш в имени или строке (App\Jobs\Mail, регулярное выражение в тексте запроса) делал отчет
  helper'а невалидным JSON на Debian и Ubuntu: там awk - это mawk, и его gsub ставит обратно один слэш
  вместо двух. Агент такой блок молча выбрасывает целиком, и раздел пропадал вместе с алертами. Сейчас
  ни на одном сервере блоки не пропали, но строка лога воркера Laravel или запрос с LIKE делали бы это.
  Исправлено в helper'ах workers-setup 0.2, dbstat-setup 0.12, gpu-setup 0.4 и queues-setup 0.4:
  слэши удваиваются разбиением строки, одинаково в любом awk. mysql в helper'е очередей печатал слэши
  удвоенными сам и теперь запускается с --raw.
- Алерт "Очередь растет и не разбирается" об очереди, по которой он уже ушел, дает отбой, только когда
  в ней меньше полусотни сообщений и рост меньше полусотни: глубина, которая ходит около сотни, не
  шлет алерт и отбой по очереди.

## [1.4.268] - 2026-10-18

### Fixed
- Алерт "Очередь растет и не разбирается" приходил о десятке сообщений: у очереди был потребитель,
  который забирает пачкой раз в несколько часов, за четыре часа она выросла с нуля до шестнадцати,
  сработало правило редкой очереди, а через две минуты воркер все разобрал и пришел отбой. Теперь все
  три правила (растет полчаса, три часа не убыла, нет потребителей) алертят только очередь, в которой
  сейчас не меньше сотни сообщений. Порог глубины, поставленный руками, работает как раньше.

## [1.4.267] - 2026-10-18

### Added
- Воркеры под supervisor и pm2: новый раздел "Воркеры" в сервисах сервера и алерт "Воркер упал или падает
  и поднимается". Helper workers-setup 0.1 раз в минуту находит демоны supervisord и pm2 (Docker, поды,
  хост, в том числе pm2-runtime в контейнере) и спрашивает их о программах: supervisord - через его сокет
  управления собственным python демона, pm2 - через rpc.sock клиентом из поставки самого pm2 (команду pm2
  не вызывает: не найдя демона, она запускает новый). Перезапуски считаются по смене времени старта между
  проходами. Алерт: программа не запускается (supervisor или pm2 перестал ее поднимать, или три минуты
  не может запуститься), завершилась с ненулевым кодом и не перезапускается, падает и поднимается - три
  перезапуска за 15 минут. Остановленные руками не судятся. В алерте и в разделе последняя строка лога
  программы, значения после password=, token= и похожих в ней скрываются. Мьют по одному воркеру на день,
  неделю или постоянно; демоны, у которых не видно программ (нет сокета управления, пароль), названы в
  разделе. Helper безопасен на любом сервере и ставится плейбуком helper'ов везде.

## [1.4.266] - 2026-10-18

### Added
- Очереди фоновых задач в таблицах баз, PostgreSQL и MySQL/MariaDB: Yii2 queue (драйвер db), Laravel
  (драйвер database), Symfony Messenger (doctrine), Delayed Job, Solid Queue, GoodJob, Que, Oban, River,
  pg-boss, Hangfire. Helper queues-setup 0.3 раз в 30 минут находит каждый процесс postgres и mysqld
  (Docker, поды, хост), способ войти и таблицы очередей - по имени таблицы и ее колонкам, - и проверяет,
  что каждая отвечает; каждую минуту одним запросом на базу считает готовые и взятые в работу задачи по
  очередям. Отложенные (их время не пришло), выполненные и упавшие задачи не считаются. Вход: PostgreSQL
  через сокет под пользователем сервера (peer или trust, как настроен образ, в том числе GitLab), иначе по
  TCP с POSTGRES_PASSWORD из настроек контейнера; MySQL через debian.cnf или /root/.my.cnf, иначе по
  MYSQL_ROOT_PASSWORD (MARIADB_*, пароль пользователя приложения) из настроек контейнера, иначе root через
  сокет. Клиент - psql или mysql самого экземпляра, внутри его пространств имен, пароль только в
  окружении. Сессия только на чтение, запрос обрывается через 5 секунд, блокировку ждет 2. Таблицу больше
  миллиона строк (выполненные задачи не удаляются) каждую минуту не считает и называет в разделе
  "Очереди", как и базы, куда войти не смог. На ноде с сорока PostgreSQL минутный проход по базам - около
  секунды. Очередь в таблице судится как RabbitMQ и Redis: растет и не разбирается, порог, мьют; брокер -
  таблица, в подписи движок, где он, база и таблица, если она названа не так, как у системы по умолчанию.
  Helper теперь нужен и на нодах с PostgreSQL и MySQL, плейбук helper'ов ставит его туда сам.

## [1.4.265] - 2026-10-18

### Fixed
- Helper queues-setup 0.2: Redis в alpine-образе выглядел недоступным. Под systemd в PATH нет /bin, а
  у alpine оболочка только там: "nsenter: failed to execute sh", и очереди такого Redis не находились
  полчаса, до следующего поиска. При ручном запуске через sudo все работало. Оболочка теперь
  вызывается по полному пути, PATH задан явно, а Redis, который не ответил, проверяется снова через 5
  минут.

## [1.4.264] - 2026-10-18

### Added
- Очереди фоновых задач в Redis: Celery, Sidekiq (и GitLab), RQ, BullMQ, Laravel, Yii. Новый helper
  queues-setup 0.1 находит каждый redis-server и valkey-server на ноде по процессу - в Docker, в подах
  Kubernetes и на хосте, - заходит в его сети и файловую систему и спрашивает его же redis-cli. Раз в
  30 минут ищет очереди (один SCAN на базу), каждую минуту читает только их глубину, в работе и число
  воркеров, где система его хранит (Sidekiq, RQ). Пароль Redis затирает в своем окружении заголовком
  процесса, поэтому helper берет его из настроек контейнера (REDIS_PASSWORD или --requirepass в
  config.json containerd, для Docker и подов одинаково) или из requirepass в redis.conf и передает
  redis-cli через stdin. Redis, пароль которого не нашелся, назван в разделе "Очереди". Только чтение,
  с ноды уходят только имена очередей и числа. На ноде с сорока Redis минутный проход - меньше двух
  секунд. Очереди в Redis судятся так же, как RabbitMQ: алерт "растет и не разбирается", порог глубины,
  мьют. Ставится плейбуком helper'ов на ноды с Redis, на остальных панель его не просит.
- Выключить алерт по одной очереди на день, неделю или насовсем прямо в ее строке: кнопка 🔕. Глушит и
  алерт хода, и порог глубины этой очереди, остальные очереди ноды алертят как раньше. Заглушенная
  очередь блеклая, с отметкой "не алертит до ..." и крестиком, который снимает мьют.

### Changed
- Очереди с бедой наверху: брокер, где есть очередь, которая растет и не разбирается, выше порога,
  глубокая или без потребителей, стоит первым, и в нем такие очереди первыми, заглушенные в конце.
  Переключатель "Все очереди / С проблемами" прячет остальное. Поле порога в строке подписано
  "порог", а не "выкл": его принимали за кнопку выключения.

## [1.4.263] - 2026-10-18

### Fixed
- Ложное "в интернет открылся новый порт" от белого списка. Панель смотрит порты нод снаружи через
  прокси локации, а его адрес часто и адрес мониторов: его добавляют в белые списки файрвола нод. Тогда
  порт, закрытый для интернета, проверке открыт. Повод: на сервере бэкапов пришел новый порт про SSH, до
  которого снаружи не достучаться ни из одной страны. Helper changes-setup 0.7 присылает, кого файрвол
  пускает и на какие порты: правила iptables (и ufw) или nftables, отдельно на саму ноду и в
  опубликованные порты контейнеров (DOCKER-USER, ufw-docker смотрят порт контейнера), и отказывает ли
  он остальным. Какие цепочки считать, решают переходы из INPUT и FORWARD, а не имена. Панель
  запоминает адреса своей проверки. Порт, открытый проверке только по белому списку с ее адресом, не
  считается открытым в интернет: ни нового порта, ни алерта "открыто в интернет", SSH в аудите входа
  считается закрытым, в карточке порт в колонке "Закрыто снаружи" с отметкой "только белому списку" и
  пояснением. Чего не знаем (helper старше 0.7, nftables для контейнеров, порты Kubernetes), считаем
  открытым: лучше лишний алерт, чем пропущенная дыра. После выкладки все ноды перепроверяются сразу.

### Changed
- Новый порт, открытый в интернет, - красное: в "Что сломано" уровнем проблемы, в Telegram с красной
  иконкой. Открытый только белому списку сюда больше не попадает, остальное открыто всем. Когда порт
  из белого списка откроют всем, он придет новым портом на следующей проверке.

## [1.4.262] - 2026-10-18

### Added
- Алерт "очередь растет и не разбирается" без ручного порога. Порог глубины очереди RabbitMQ по
  умолчанию 0, и на всех серверах трех панелей он так и стоял: алерты по очередям не работали нигде,
  а общего числа и нет - полмиллиона в очереди краулера бывает нормой, сотня писем - аварией. Новое
  правило смотрит на ход очереди: полчаса растет и выросла хотя бы на сотню, или три часа не
  уменьшилась ни на одно сообщение и выросла, или у нее нет ни одного потребителя и она полчаса не
  убывает. Живой воркер разбирает пачками, и очередь ходит пилой: заметный спад от пика начинает отсчет
  заново. Очереди мертвых писем (dlq, dead, failed) и служебные очереди Celery и RabbitMQ не судятся.
  Включено для всех серверов, отдельную очередь можно заглушить из "Что сломано". В разделе "Очереди"
  такая очередь красная, с подписью, сколько она растет и сколько было.
- Агент 2.38 отдает число потребителей у каждой очереди RabbitMQ. Без потребителей очередь некому
  разбирать: в карточке подпись "нет потребителей", в алерте "нет ни одного потребителя", и ждать
  три часа не нужно. Повод: на одной ноде в очереди 25 тысяч сообщений и ни одного потребителя.

## [1.4.261] - 2026-10-18

### Added
- Xid, после которых GPU ждет сброса (48, 61, 62, 74, 79, 95, 119, 120, 140 и 154 с требованием
  восстановления), держатся проблемой до перезагрузки сервера или драйвера NVIDIA, а не час. Helper
  gpu-setup 0.3 берет Xid из журнала ядра с начала загрузки драйвера: за сутки - все, раньше - последний
  на карту и код, и помнит их у себя на случай ротации журнала. Повод: на одной H200 NVL Xid 62
  (остановился микроконтроллер GPU) был месяц назад, карта все это время отдавала застывшие показания,
  а панель ошибку не показала - она была старше суток. В карточке такие ошибки идут с датой и меткой
  "ждет сброса", в плашке "ждет сброса GPU: Xid 62". Ошибки, после которых драйвер перезагружали,
  больше не алертят.

### Fixed
- Порог перегрева у H100 и H200 на новых драйверах. Абсолютных порогов nvidia-smi там не отдает,
  только T.Limit: запас градусов до теплового предела и запасы, на которых карта замедляется,
  отключается и выходит из рабочего диапазона. Панель брала общие 90°C, helper 0.3 считает пороги из
  T.Limit (у H200 NVL замедление с 89°C, рабочий предел 87°C).

## [1.4.260] - 2026-10-18

### Added
- Застывшие показания GPU (helper gpu-setup 0.2). На одной H200 NVL в виртуальной машине nvidia-smi
  весь день отдавал одни и те же загрузку, питание до сотой ватта, температуру и такты, в том числе
  пока vLLM отвечал на запросы; буфер сэмплов драйвера застыл вместе с ними. Панель показывала 36%
  загрузки и ровные графики. Helper 0.2 помнит прошлые показания и отдает, сколько секунд они не
  меняются. Через час без изменений - предупреждение "показания nvidia-smi не меняются": строка карты
  блеклая, загрузка не идет в плашку списка серверов, точки не пишутся на график, перегрев по
  застывшей температуре не судится. Карты, которые отдают питание целыми ваттами, не судятся: простая
  карта может долго держать такое значение.

### Fixed
- У LLM-сервиса в контейнере docker в карточке порт на хосте, а не внутри контейнера: три TEI на
  одной ноде показывали одинаковый :8000, а прокси и люди знают их по 8001, 8002 и 8003. Внутренний
  порт в подсказке.
- У TEI, где еще не было ни одного отказа, под "запр/с" висело голое "за 5 мин" без цифр.

## [1.4.259] - 2026-10-18

### Added
- Прокси LiteLLM в разделе LLM (агент 2.37). Агент находит процесс LiteLLM, в том числе в поде, и
  раз в 30 секунд читает его /metrics (есть, когда в конфиге LiteLLM включен callbacks:
  ["prometheus"]): запросы в работе, запросов в секунду, токены промпта и ответа в секунду, ответы
  5xx клиентам за 5 минут. Задержки по прокси не считаются: за ним и чат, и эмбеддинги, их общий
  p95 ничего не говорит, а сами модели агент видит на их нодах. /metrics у LiteLLM весит мегабайты
  (метки по ключам и клиентам), агент разбирает только четыре нужные метрики. Алерт как у других
  движков: процесс работает, а /metrics не отвечает.

### Fixed
- TEI 1.9 не открывает отдельный порт Prometheus и отдает /metrics на порту API, агент 2.36 стучался
  на 9000 и показывал "порт закрыт" у всех эмбеддингов. Агент 2.37 пробует порт Prometheus, а потом
  порт API (--port, без него 80 из образа TEI и 3000), в карточке тот порт, что ответил.
- /metrics, закрытый ключом (ответ 401 или 403), - это настройка, а не авария: алерта "не отвечает"
  больше нет, в карточке серая подсказка, у LiteLLM с нужной строкой конфига
  (require_auth_for_metrics_endpoint: false).
- У сервиса без очереди (LiteLLM) в карточке больше нет "в очереди 0", и под ним нет строки
  "запросов не было: задержки не посчитать".
- В списке Сервисов одинаковые сервисы на одной ноде шли отдельными чипами ("LiteLLM LiteLLM"),
  теперь один чип со счетчиком, где какой - в подсказке.

## [1.4.258] - 2026-10-18

### Fixed
- Агент не запускался после установки ("Permission denied", status=203/EXEC), если установщик
  запускал через sudo пользователь с umask 077: sudo складывает свой 022 с umask вызвавшего, и
  /opt/kervax-agent создавался с правами 0700, куда пользователь kervax зайти не может. Установщик
  теперь сам задает umask 022 и явно ставит 0755 на каталог агента, так что повторная установка
  чинит уже сломанный. Конфиг с токеном остается 0600. Если агент все же не стартовал, установщик
  показывает конец журнала юнита и говорит про раздел с noexec вместо обрыва на сообщении systemd.
- Форма "Добавить сервер" предупреждала "Этот адрес уже у сервера ..." для серверов за одним NAT
  или edge с пробросом портов. Предупреждение теперь только когда адрес стоит на самой ноде, а при
  совпавшем внешнем адресе спокойная подсказка, у каких серверов он такой же.

## [1.4.257] - 2026-10-18

### Added
- Здоровье MySQL и MariaDB (helper dbstat-setup 0.11), как у PostgreSQL. Что грузит базу за последний
  час: запросов и изменений в секунду, медленные запросы, чтение с диска мимо буфера InnoDB и доля
  попаданий в него, redo, временные таблицы на диске, ожидания блокировок строк, дедлоки, неудачные
  подключения. С включенным performance_schema - самые долгие запросы (тексты нормализует сам сервер,
  текст с паролем или секретом не отправляется) с долей во времени всех запросов, просмотренными
  строками и вызовами без индекса. В MariaDB performance_schema по умолчанию выключен, в карточке
  подсказка, как его включить.
- Советы по настройкам MySQL: буфер InnoDB мал при больших данных и чтениях с диска или больше 80%
  памяти, журнал redo переписывается чаще раза в полчаса, запись ждет буфер redo, временные таблицы
  уходят на диск, бинлоги без срока хранения, docker дает на остановку 10 секунд при большом буфере.
  Без алертов.
- Строки алерта "СУБД": очередь очистки InnoDB (history list) от миллиона версий строк, транзакция
  открыта и простаивает полчаса, отказы в подключении по max_connections. Долгая или простаивающая
  транзакция и очередь из-за нее идут одной строкой. Дамп с --single-transaction держит транзакцию по
  природе, про него только после 12 часов. MariaDB подписана как MariaDB.

### Fixed
- MySQL и MariaDB в подах Kubernetes (containerd, k0s, k3s, cri-o) helper не видел. Теперь он заходит в
  поды своей ноды: клиент из образа самой базы запускается внутри пространств пода от пользователя
  сервера, без привилегий. Пароль берется из настроек контейнера у среды выполнения (официальный образ
  убирает его из окружения процесса) и в командную строку не попадает. Так же helper доходит до
  контейнеров docker с образом, названным иначе.
- На хосте, где у root в MySQL пароль (пакет MySQL 8 в Ubuntu), инвентарь был пустой. Теперь helper
  входит через /etc/mysql/debian.cnf или /root/.my.cnf, а сокет пробует последним, чтобы самому не
  добавлять неудачных входов.
- Статус реплики читался с \G, а новые клиенты печатают его без имен полей: любая реплика выглядела
  бы остановленной. Теперь по именам колонок.
- Отказы в подключении не повторяют строку "занято N из M подключений", если по тому же экземпляру
  уже горит алерт коннектов.

## [1.4.256] - 2026-10-18

### Added
- GPU NVIDIA. Агент 2.36 раз в минуту смотрит шину PCI и находит карты NVIDIA с их драйвером, по
  этому панель знает, что серверу нужен helper gpu-setup, и флагает его в "Требует действий".
  Helper gpu-setup 0.1 (ставится только там, где есть nvidia-smi или карта на шине) раз в минуту
  снимает nvidia-smi: загрузка, память, температура и порог замедления, питание и лимит, такты,
  режим, причины замедления, ECC, исключенная сбойная память; процессы на картах с владельцем
  (контейнер docker, под, юнит systemd); ошибки драйвера Xid из журнала ядра за сутки.
- В карточке сервера раздел GPU: строки проблем, таблица карт, процессы, Xid за сутки с
  расшифровкой кода и четыре графика по картам (загрузка, память, температура, питание). На
  сводке плитка GPU, в списке серверов плашка "GPU [полоса] 87%", красная, когда с картами беда.
- Алерт "GPU": драйвер не отвечает (с подсказкой, если после обновления ядра не собрался модуль
  DKMS), карта есть на шине, но драйвер ее не видит (Xid 79 - отвалилась от шины), аппаратные Xid
  за последний час, сбойная память, которую не удалось исключить, неисправимые ошибки ECC. Xid
  приложений (13, 31, 43, 45, 69) только в карточке. Карты, отданные в виртуальные машины
  (vfio-pci), не считаются пропавшими. Отдельный алерт "GPU: перегрев" - карта замедлилась из-за
  температуры или дошла до порога замедления, держится несколько минут.
- LLM-сервисы (агент 2.36). Агент находит процессы vLLM, SGLang и Text Embeddings Inference, на
  хосте и в контейнерах, раз в 30 секунд читает их /metrics по адресу сетевого пространства
  контейнера и считает за 5 минут: запросы в работе и в очереди, заполнение KV-кэша, вытеснения,
  запросы и токены в секунду, ошибки и отмены, задержки TTFT, TPOT и E2E (p50, p95, p99).
- В "Сервисах" раздел LLM: по блоку на сервис с моделью, где он запущен, плитками и таблицей
  задержек с мини-графиком p95 за час и пунктиром обычного уровня.
- Алерт "LLM": не отвечает на /metrics (через 15 минут после запуска процесса), очередь не
  меньше 5 и не меньше запросов в работе, KV-кэш от 95% с вытеснениями или очередью, задержка
  p95 до первого токена от 2 с и втрое выше обычной, на токен от 0.15 с и вдвое выше обычной.
  Обычная - медиана по часам за сутки, пока истории меньше 6 часов, задержки не сравниваются.

### Changed
- Упавший kervax-gpu.service - ошибка helper'а, а не сервера: виден в "Что сломано", без
  алерта "упали юниты". Если nvidia-smi завис на неисправной карте и данные не обновляются
  10 минут, это строка алерта "GPU".

## [1.4.255] - 2026-10-18

### Added
- Версии без поддержки (агент 2.35). Панель находит PHP, Node.js, Python, Ruby, Java, PostgreSQL,
  MySQL, MariaDB, Redis, Valkey, MongoDB, Elasticsearch, ClickHouse, RabbitMQ, ZooKeeper, nginx,
  Traefik, HAProxy, Caddy, Grafana и образы Alpine, Ubuntu, Debian, CentOS и сверяет их со сроками
  поддержки. Версия контейнера берется из инвентаря баз (самая точная), из переменных окружения
  образа (PHP_VERSION, NGINX_VERSION, у bitnami BITNAMI_APP_NAME и APP_VERSION - их наследуют и
  образы приложений, собранные поверх, так видно PHP 7.4 в образе shop-app:prod и версию у
  nginx:latest), у известных образов - из метки версии и тега. Агент 2.35 отдает из окружения
  только эти ключи, пароли туда не попадают. На хосте смотрятся пакеты сторонних репозиториев
  (pgdg, sury, nodesource, nginx.org, MariaDB, MySQL, Redis, MongoDB, Elastic, ClickHouse): пакеты
  дистрибутива он чинит, пока жива ОС, их срок - поддержка ОС. Версия старше самого старого
  цикла в таблице - без поддержки.
- Сроки - офлайн-снимок endoflife.date (backend/app/data/eol.json, обновляет ops/build-eol.py),
  панель в интернет за ними не ходит.
- В карточке сервера раздел "Обновления" (бывший "Обновления ОС"): блок "Версии ПО" - все
  найденное по продукту и циклу, без поддержки сверху, где стоит и до какого числа, образы без
  версии в теге и образы, которые больше года не пересобирались. В "Требует действий" на сервер
  одна строка ("без поддержки PostgreSQL 12, PHP 7.3 и 7.4"), такие серверы сворачиваются в один
  пункт, за полгода до конца поддержки - отдельный. Алертов нет.

### Changed
- Агент 2.35 отдает метку версии и дату сборки образа у всех контейнеров, а не только у внешних
  прокси.

## [1.4.254] - 2026-10-18

### Added
- Кто качает трафик (агент 2.34). Раз в минуту агент берет у контейнеров docker и подов этой ноды
  процесс из их cgroup и читает счетчики интерфейсов его сетевого пространства, кроме lo, и отдает
  тех, кто больше всех отдал и принял за последний час. Пространство узнается по inode
  /proc/<pid>/net/dev: ссылку ns/net агенту не от root не прочитать, а inode общий у процессов
  одного пространства. Контейнеры с сетью хоста пропускаются (это трафик всего сервера),
  контейнеры в одном пространстве идут одной строкой. В разделе "Сеть" рядом с лимитом тарифа
  карточка: у каждого отдано и принято в час, за сутки и столбики по дням недели, порядок - по
  исходящему или по всему трафику, как считает хостер. В цифры входит и обмен с другими
  контейнерами этого сервера, поэтому алерта по ним нет, в карточке об этом сказано.
- История "Кто пишет на диск" за неделю. Раз в 10 минут панель раскладывает топы агента по сети и
  по диску по часовым корзинам (server_usage, хранится 8 суток): скорость из окна агента на время с
  прошлого раза. В карточке у каждого запись в час, за сутки и за неделю и столбики по дням, в
  списке остаются и те, кто писал за неделю, а сейчас не пишет.

### Changed
- Агент на cgroup v1 с драйвером systemd находит cgroup контейнеров в blkio/system.slice: раньше
  такие контейнеры не попадали в "Кто пишет на диск".

## [1.4.253] - 2026-10-18

### Fixed
- certbot из snap больше не считается ненастроенным продлением (helper webserver-setup 0.25).
  certbot, поставленный из snap, продлевает сертификаты через snap.certbot.renew.timer, а helper
  смотрел только certbot.timer и cron: в отчете было renew none, и у сертификата, который скоро
  истекает, панель писала "продление certbot не настроено", хотя продление работало. Теперь
  активный snap.certbot.renew.timer считается таймером, упавший snap.certbot.renew.service -
  упавшим продлением. Helper нужно обновить на серверах.

## [1.4.252] - 2026-10-18

### Added
- Здоровье ClickHouse и Redis (helper dbstat-setup 0.10). У ClickHouse helper смотрит то, что
  ломает запись: партицию с наибольшим числом кусков против порогов parts_to_delay_insert и
  parts_to_throw_insert из самой базы, вставки, отклоненные и замедленные с прошлого прогона,
  реплики в режиме только чтения и их отставание, стоящую очередь репликации, мутации с ошибкой или
  идущие часами. Где включен query_log, видны самые долгие запросы за час (тексты нормализованы,
  литералы заменены на ?, похожие на секрет не уходят). У Redis: снимок или AOF, которые не
  пишутся на диск (с stop-writes-on-bgsave-error запись отклоняется), память у maxmemory при
  noeviction, реплика без связи с основной, отказы в подключении, вытеснение ключей и самые тяжелые
  команды по INFO commandstats (только имена и время). Алерт - только на то, что ломает запись или
  стоит. В карточке базы по строке на инстанс, проблемные сверху, у ClickHouse запросы по нажатию.
  Helper теперь видит и Redis с паролем: пароль берется из команды запуска контейнера, переменной
  REDIS_PASSWORD или конфига и передается redis-cli через stdin, в списке процессов его не видно.
  Подключения Redis показываются, как у PostgreSQL. Helper нужно обновить на серверах.

## [1.4.251] - 2026-10-17

### Changed
- Здоровье дисков в карточке сервера переделано. Вместо плиток со счетчиками сверху строка, что
  именно не так: какой массив, какой диск и чем. Массивы RAID строками, разделы в них подкрашены
  по состоянию своего диска, рядом полоса восстановления или проверки. Диски плитками с картинкой
  по типу (NVMe, SSD, HDD), плашкой SMART, полосой износа с отметкой 90% и прогнозом под ней,
  температурой, наработкой и серийником. Пропавший диск показан плиткой с пунктиром, диск за
  аппаратным RAID-контроллером помечен отдельно.

### Added
- Диски виртуальных машин (helper diskhealth-setup 0.2). На ВМ helper перечисляет виртуальные
  диски (имя, размер, модель) без SMART. В карточке они идут плитками с пометкой "виртуальный",
  загрузкой и временем ответа, а в сводке сказано, что здоровье физических дисков видит только
  хостер. Отсоединенный облачный том пропавшим не считается. Пока helper не обновлен, диски ВМ
  берутся по именам из отчета агента. Диски ВМ не дают алертов и не учитываются в совете про
  random_page_cost. Helper нужно обновить на серверах.

## [1.4.250] - 2026-10-17

### Added
- Кто пишет на диск (агент 2.33). В карточке сервера, в разделе "Диск", контейнеры, поды и юниты
  systemd, которые больше всех писали и читали за последний час, с пересчетом записи на сутки.
  Агент берет цифры из io.stat их cgroup раз в минуту: так видно и чужие процессы, хотя агент
  работает не от root. Над RAID и LVM считается логический уровень, чтобы зеркало не удваивало
  запись, loop и zram не считаются. Сессии и cron идут одной строкой (user.slice). На cgroup v1
  отложенная запись в счетчики не попадает, об этом сноска. Когда SSD дойдет до 90% износа меньше
  чем через два месяца, в алерте теперь есть строка, кто больше всех пишет, если это от 50 ГБ в
  сутки. Агента нужно обновить.

### Fixed
- Группы процессов, которые агент шлет с 2.21 (кто ест CPU), не доходили до панели: в схеме
  приема отчета не было этого поля, и оно молча выбрасывалось. Из-за этого молчал алерт о
  процессах, которые крутят CPU вхолостую, а в CPU-алерте не было причины. Новый тест сверяет все
  поля отчета агента со схемой, так что такое поле больше не потеряется.

## [1.4.249] - 2026-10-17

### Added
- Советы по настройкам PostgreSQL (helper dbstat-setup 0.9). Helper отдает настройки, от которых
  зависит, как база тратит память, WAL и диск, и то, чего из самой базы не видно: память машины или
  лимит контейнера, huge pages в ядре, таблицы страниц, сколько docker ждет при остановке. Панель
  сравнивает их с машиной и с нагрузкой за час и в карточке базы пишет, что поправить, на сколько и
  нужен ли перезапуск: буферы от 8 ГБ без huge pages (сколько страниц нужно и что на живом сервере
  ядро может их не найти), max_wal_size, когда чекпоинты идут по объему WAL, wal_buffers, когда
  буфер переполняется, pglz или выключенное сжатие WAL, 10 секунд docker на остановку большой базы
  и сигнал SIGTERM, временные файлы и work_mem, random_page_cost на SSD, effective_cache_size и
  shared_buffers против памяти. Проценты от памяти не советуются, когда инстансов на машине
  несколько или база маленькая. Алертов нет. Подсказки про временные файлы, чекпоинты и буфер WAL
  из 1.4.248 вошли в этот список. В фактах чекпоинты по требованию названы внеплановыми: их дает не
  только объем WAL, но и CHECKPOINT, и бэкап. Helper нужно обновить на серверах.

## [1.4.248] - 2026-10-17

### Added
- Что грузит базу (helper dbstat-setup 0.8, PostgreSQL). В карточке базы под списком баз блок за
  последний час: сколько запросы пишут во временные файлы, читают мимо shared_buffers, пишут в
  WAL и какая доля в нем полных копий страниц, сколько чекпоинтов по времени и по объему WAL,
  сколько раз переполнялся буфер WAL, транзакций в секунду. С pg_stat_statements там же самые
  долгие запросы: доля во времени всех запросов, вызовы, среднее время, временные файлы, текст
  по нажатию раскрывается целиком. Helper хранит снимок счетчиков раз в 15 минут и сравнивает
  с часовым, поэтому видно, что происходит сейчас, а не итог с запуска сервера. Тексты запросов
  нормализованные (константы PostgreSQL сам заменяет на $1, $2), обрезаны до 300 символов, текст
  с паролем, секретом или токеном не уходит вовсе. Читаются тексты только для топа и кэшируются:
  pg_stat_statements поднимает файл текстов в память целиком, и на одной ноде он был 3.9 ГБ
  (многострочные INSERT с разным числом строк, каждый вариант отдельной записью с текстом в 8 МБ).
  Подсказки только из самих цифр: временных файлов больше 10 ГБ в час, чекпоинты чаще по объему
  WAL, чем по времени, буфер WAL переполняется, как включить pg_stat_statements, раздутый файл
  текстов. Алертов нет. Helper нужно обновить на серверах, панель отметит его как устаревший.

## [1.4.247] - 2026-10-17

### Added
- Прогноз износа SSD. Алерт по износу был только с 90%, а это впритык, чтобы договориться с
  хостером о замене, тем более что диски одного массива изнашиваются вместе. Теперь панель раз
  в час запоминает износ каждого диска и считает, когда он дойдет до 90% и до 100%. Скорость
  сначала берется по средней за всю жизнь диска (износ и наработка из SMART), а как только
  процент сменится дважды с разницей хотя бы в 10 дней, по замеру. В карточке, в блоке
  "Здоровье дисков", у каждого диска строка "90% примерно к ..., 100% примерно к ..., скорость,
  откуда она". Меньше полугода до 90% - пункт "запланируйте замену" в "Требует действий", меньше
  двух месяцев - строка в "Что сломано" и одно сообщение в алерте про диск (уровень
  предупреждения, снимается, когда до 90% больше трех месяцев). Для нескольких таких дисков на
  одном сервере в алерте сказано менять их по одному.

## [1.4.246] - 2026-10-17

### Added
- Один и тот же сбой сразу на нескольких серверах - одним сообщением. Когда одинаковый сбой
  приходил с шести серверов за раз, в чат уходило шесть сообщений. Теперь с трех серверов
  уходит одно: "3 сервера - упал x.service" и ниже список серверов со ссылками. Склеиваются
  только одинаковые сообщения: тот же вид, та же группа (маршруты по группам не ломаются), тот
  же текст без имени сервера и "N мин назад". Разные числа (диск 91% и 97%) и сервер с заметкой
  идут отдельно. То же для отбоев. Кнопки под таким сообщением глушат и возвращают алерт у всех
  серверов, эскалация повторяет его, пока не вернутся все, а в истории алертов запись по
  каждому серверу.

## [1.4.245] - 2026-10-17

### Fixed
- Недоступен: адрес, общий для нескольких серверов панели (фронт или балансировщик перед ними,
  шлюз NAT), отвечает и тогда, когда одна из машин за ним лежит, а панель писала "сервер
  отвечает, молчит агент". Теперь обычные порты на таком адресе не в счет, остается SSH со
  сверкой версии в баннере. Эталоны, снятые 1.4.244, снимаются заново.

## [1.4.244] - 2026-10-17

### Added
- Недоступен: эталон связи с панели. Строка "с панели сервер не отвечает" ничего не значила у
  серверов, до которых панель не достукивается и когда они на связи: порты закрыты для нее
  файрволом. Теперь раз в сутки, пока сервер на связи, панель проверяет то же самое фоном и
  запоминает результат. Если и на связи не достукивалась, алерт пишет "проверить с панели
  нельзя", а в "Что сломано" - "с панели не проверить: порты закрыты для нее". Если на связи
  отвечал, а теперь молчит, - "лежит сам сервер или сеть до него" без оговорки про файрвол, с
  адресом, где сервер отвечал. Тот адрес проверяется первым.

## [1.4.243] - 2026-10-17

### Added
- Недоступен: молчит агент или сам сервер. По алерту было не понять, что чинить. Теперь в
  момент алерта панель стучится к серверу сама: на порты, открытые снаружи по последней
  проверке, и на SSH собственных адресов ноды. Адрес шлюза NAT, где отвечает чужой SSH,
  отброшен, а у SSH сверяется версия в баннере. В алерте строка: "с панели сервер отвечает:
  машина жива, молчит агент или его связь с панелью", "адрес отвечает отказом: похоже на
  перезагрузку" или "с панели сервер не отвечает: лежит сам сервер или сеть до него" с
  оговоркой про файрвол. То же видно в "Что сломано" рядом с "оффлайн". За тик проверяется не
  больше 6 серверов: при обрыве сети у самой панели молчат все разом.
- Команда установки агента из карточки. Она показывалась один раз при добавлении сервера, и
  потерянную взять было негде. Пока агент ни разу не отчитался, в карточке есть кнопка
  "Команда установки": панель выпускает новый токен и показывает команду.

### Fixed
- Сервер, где агента еще не ставили, в "Что сломано" был красным "оффлайн", теперь он желтый
  "агент еще не выходил на связь": это задача, а не поломка.
- Сервисы: проблемы баз, ошибки конфигов веб-серверов и переполненные очереди считаются только
  по серверам на связи и названы по именам, сертификаты - по доменам, молчащие серверы названы
  в первой плитке. Раньше по данным молчащих было "все в порядке".

## [1.4.242] - 2026-10-17

### Added
- Подключение нового сервера. Через 15 минут после добавления от сервера разом приходило все,
  что было на нем задолго до панели: юнит, упавший 241 день назад, сертификат, истекший год
  назад, репозитории бэкапов, docker-сокет у прокси, с одной ноды 9 алертов за полчаса. Теперь
  у нового сервера открыто подключение: в Telegram уходят только недоступность и критичный
  диск, остальное видно в карточке и в "Что сломано". События (перезагрузка, новый порт,
  изменение доступа, бэкап-сервер) не отправляются и потом задним числом не приходят, а что
  починилось само за время установки, не придет вовсе. В начале сводки чек-лист: агент,
  helper'ы, бэкап или отметка "не требуется", куда пойдут алерты и что нашлось при
  подключении. Подключение закрывается кнопкой в карточке или само через 3 дня после первого
  отчета агента, и то, что осталось сломанным, становится известной проблемой "было при
  подключении": алерт придет, если станет хуже или сломается новое. Пока подключение идет,
  сервер висит в "Требует действий". Серверы, которые уже есть в панели, это не затрагивает.
- Напоминания об известных проблемах одного сервера приходят одним сообщением, а не по
  сообщению на каждую.

### Fixed
- Докер и Кубер: в плитках "не на связи" и "без доступа" названы хосты, а не только их число,
  замечания тоже по именам. Контейнеры, ноды, поды и замечания считаются только по хостам на
  связи: у молчащих данные старые, и при пяти молчащих кластерах было "220 из 220, все
  работают" и "Кластеры с замечаниями: все в порядке". Когда считать не по чему, этих плиток
  нет.

## [1.4.241] - 2026-10-16

### Fixed
- Хронология сервера: на VPN-нодах xray открывает UDP-сокет на каждую сессию клиента, и лента
  забивалась строками "открыт порт" и "закрыт порт", на двух нодах 60 тысяч за 10 дней. UDP-порт
  от 1024 без известного процесса больше не считается сервисом, старые такие строки удаляет
  миграция. Порт, который за сутки открылся и закрылся 4 раза, пишется одной строкой "то
  открывается, то закрывается" и дальше молчит, пока не утихнет на сутки.
- Заглушенные перезапуски подов, поставленные до перехода на ворклоады, висели в "Заглушено"
  именами подов с хэшами, по строке на под, и после деплоя уже ничего не глушили. Миграция
  переводит их на имя ворклоада и убирает дубли.
- Главная считала "под бэкапом" любой сервер с helper'ом бэкапа, даже без настроенного restic:
  на панели, где все серверы помечены "бэкап не требуется", было "Серверов под бэкапом 8, все
  свежие", а в "Бэкапах" клиентов 0. Теперь плитка считает живые бэкапы, как и раздел.
- На телефоне: чип со списком контейнеров в "Докере" и длинные чипы в "Заглушено" распирали
  страницу, а кнопки пункта в "Что сломано" сжимали его текст до трети строки.

## [1.4.240] - 2026-10-16

### Fixed
- Журнал действий в окне "Пользователи" показывал 37 действий сырыми кодами, а действия с
  контейнером, подом или бэкапом - номером сервера: "backup_disk_fix · srv=23". Теперь у всех
  действий есть подписи, вместо номера - имя сервера (у удаленного - #номер), а просмотр перед
  очисткой диска и разбор "на что ушло место" больше не подписаны как очистка. Подписи общие с
  лентой событий сервера, и в ленту теперь попадают перезапуски контейнеров, логи подов и команды
  бэкапа этого сервера: раньше она искала только записи, где объект - сам сервер.
- Самопроверка (ops/selfcheck.py) находит действие журнала без подписи.
- Запросы к панели: всплеском считались и клики в интерфейсе, открытая панель дала "всплеск" 62
  запроса в минуту с адреса админа. Теперь всплеск - только запросы агентов, push-скриптов и
  ansible, отказы как и раньше считаются на любые адреса. Подсказка про удаленный push-монитор не
  срабатывала никогда: ждала не тот адрес. У всплеска push и ansible свои подсказки, а самый
  частый адрес больше не повторяется подсказкой рядом со списком адресов.
- Отчет сравнивал число алертов с прошлым периодом, который история алертов покрывает не целиком,
  и писал "+1683% к прошлому периоду". Теперь сравнение только при полной истории, а скачок от
  малого числа показан как "в прошлый период было N".
- Уязвимости: команда обновления пакета включала серверы, где исправление есть только в Ubuntu
  Pro, а он не подключен, - там apt ничего не поставит. Теперь такие серверы только в
  предупреждении про Pro.
- В тексте про неподнимающиеся поды было "CrashLoopBackOff, 7 рестарта": число рестартов теперь
  склоняется.
- На телефоне: длинное имя сервера распирало таблицы окон за экран, длинный заголовок
  "Эксплуатируется" - узкую колонку уязвимостей, список видов в истории алертов вылезал по
  ширине.

## [1.4.239] - 2026-10-16

### Fixed
- Прогноз заполнения диска принимал за тренд разовую заливку, растянутую на двое суток: вечером
  залили видео, ночной бэкап скопировал его в /backup, дальше полтора суток ровно, а карточка и
  алерт обещали заполнение корня через 21 час при росте 31% в сутки. Теперь рост должен
  продолжаться и в последние сутки: заполнение сейчас выше минимума этих суток хотя бы на треть
  суточного темпа. Настоящий рост, в том числе рывками раз в ночь, это держит. По неделе истории
  трех панелей прогноз остался у всех бэкап-серверов и сборочных нод, ушел у разовых заливок и
  там, где рост встал.

## [1.4.238] - 2026-10-16

### Added
- Левые запросы к панели: панель считает запросы к своему API по адресам и шлет алерт "Панель:
  левые запросы", когда с одного адреса за 10 минут пришло 50 отказов (401, 403, 404, 405, 422,
  429) или больше 600 запросов на каждый сервер за этим адресом (обычный агент шлет около 150).
  В алерте - сервер панели или чужой адрес, сколько и каких отказов, самый частый адрес и на что
  это похоже: агент с токеном удаленного или переустановленного сервера, ansible со старым
  токеном, push удаленного монитора, перебор адресов API, несколько копий агента. Отбой - после
  30 минут тишины. Неудачные входы сюда не входят: у них своя защита. Правило алерта выключается
  и правится, как остальные серверные, у сервера его можно приглушить.
- У сервера, с адреса которого идут такие запросы, это видно в "Что сломано" и в списке серверов.
- В окне "Пользователи" раздел "Запросы к панели": что сейчас в алерте и кто за сутки слал отказы
  или всплески (сервер или адрес, сколько отказов и каких, пик в минуту, самые частые адреса). На
  сводке плитка, пока такие запросы идут.
- Счетчик пишет в базу только минуты с отказами или всплеском и хранит их двое суток (видно в
  окне "Хранение данных").

## [1.4.237] - 2026-10-16

### Added
- Защита входа: после 5 неудачных входов за 15 минут адрес блокируется на час, повторно в
  течение суток - на сутки. Раньше 10 неудач за 5 минут давали паузу минут на пять, после
  которой подбор шел дальше. Во время блокировки пароль не проверяется, страница входа пишет,
  через сколько минут пробовать; попытки в блокировке считаются у самой блокировки, а не пишутся
  в журнал по одной.
- Белый список адресов и подсетей (IPv4 и IPv6): с них вход не блокируется никогда и неудачи не
  считаются, пароль и код все равно нужны. Кнопка "добавить мой адрес".
- В окне "Пользователи" раздел "Защита входа": правило (сколько неудач и на сколько
  блокировать), белый список, кто заблокирован сейчас (до когда, какие логины пробовали,
  сколько попыток пришло во время блокировки) с кнопкой "Разблокировать", неудачные входы за
  сутки по адресам. На сводке плитка "Заблокированы сейчас".

### Changed
- Алерт о подборе пароля: один на адрес (повторная блокировка того же адреса идет молча) и не
  чаще раза в час - при подборе с многих адресов остальные перечисляются в следующем алерте. В
  тексте адрес, какие логины пробовали и на сколько заблокирован.

## [1.4.236] - 2026-10-16

### Changed
- Вместо трех пунктов меню "Сменить пароль", "Двухфакторная аутентификация" и "Мои алерты в
  Telegram" - одно окно "Моя учетка" в раскладке карточки сервера: разделы "Пароль", "Код из
  приложения" и "Telegram" слева. На сводке - роль и что она разрешает, включен ли вход по коду,
  приходят ли алерты в Telegram и в какой чат, неудачные входы под вашим логином за сутки, к каким
  разделам и группам серверов и сайтов есть доступ, когда менялся пароль и последние входы с
  адресами (из журнала действий, новый `GET /api/auth/me/activity`).
- Окно "О панели" в той же раскладке: "О панели" и "Логотип" (у админа) отдельными разделами,
  настройка логотипа больше не прячется за кнопкой.

## [1.4.235] - 2026-10-16

### Changed
- Окно "История алертов" как карточка сервера: меню разделов слева, период в заголовке
  раздела. На сводке вместо полосок с видом алерта и счетчиком - что шумело: что именно и где,
  как в отчете (какой юнит упал, какой под перезапускается), когда и сколько раз; имя ведет в
  раздел объекта, строка - к сообщениям про это. У самых шумных серверов и мониторов свой раздел:
  что было и их сообщения, кнопка в карточку. "Все сообщения" - лента по дням с поиском, отбором
  по срабатываниям и отбоям, по виду и по объекту. Из карточки сервера окно открывается сразу на
  этом сервере.
- Разбор "что шумело" у отчета и истории один и тот же (общий код в api/alert_history.py).

## [1.4.234] - 2026-10-16

### Changed
- Окно "Уязвимости" как карточка сервера: меню разделов слева, на экране один раздел. На
  сводке - что обновить и где: таблица пакетов с серверами, числом CVE и уже эксплуатируемых,
  плитки с серверами с важными уязвимостями, ждущими нового ядра, пакетами к обновлению и
  системами без обычной поддержки; поиск по CVE, пакету или серверу показывает, где это и что
  там обновить. У каждого пакета свой раздел (ядро - один на все серверы): что стоит на каждом
  сервере и чем закрывается, одна команда обновления на все, все CVE ссылками; у ядра -
  работающая версия и линейка (hwe). У каждого сервера свой раздел, как в карточке, с кнопкой
  в карточку сервера. Чистые и непроверенные серверы (с причиной) - отдельными разделами.
  Даты баз Canonical - одной строкой.

## [1.4.233] - 2026-10-16

### Changed
- Окно "Карта зависимостей" как карточка сервера: меню разделов слева, на экране один раздел.
  На сводке - что ляжет вместе с каким сервером (сколько мониторов, серверов за ним и что
  лежит сейчас), плитки с мониторами без сервера, серверами без связей и серверами за шлюзом,
  поиск сервера или монитора с тем, где он стоит. У каждого сервера, на котором что-то
  держится, свой раздел: молчит ли он, за кем стоит, серверы за ним и мониторы по тому, почему
  они на нем (проверяются изнутри, домен на этом сервере, цель - его адрес, привязаны вручную);
  у длинных списков фильтр. Мониторы без сервера разделены на те, чей сервер панель не нашла,
  и отвязанные вручную; имя ведет в раздел "Зависимости" карточки монитора, где сервер и
  задается. "Карточка сервера" открывает его раздел "Зависимости". Вместо чипов в карточках -
  таблицы, лежащие мониторы первыми, адрес монитора показан, когда он не повторяет имя.

## [1.4.232] - 2026-10-16

### Changed
- Сроки сертификата и домена: алерт за 7 и за 1 день. За месяц до срока это не алерт и не
  "Что сломано": срок виден в списке сайтов (приглушенно, с алертного порога - желтым и красным)
  и в карточке монитора. Пороги по умолчанию ([14, 7, 1] у сертификата, [30, 7, 1] у домена)
  миграция меняет на [7, 1], свои пороги мониторов не трогает; напоминание, уже отправленное за
  14 или 30 дней, забывается, чтобы не пришло ложное "домен продлен".
- Сертификаты веб-серверов на самих серверах - так же: алерт с недели, критично с дня, ближе
  месяца видно в "Сервисах" и в разделе "Сертификаты".

### Fixed
- "Учетка нужна", "порт открыт намеренно", "ключи от хоста по назначению" и "не нужен после
  перезагрузки" - решения "так и должно быть", а не заглушенный алерт: их больше нет в
  "Заглушено", в чипе "бессрочно" у сервера и в списке заглушенного в карточке. Видны и
  снимаются там, где поставлены.
- Свой логотип: после Ctrl+F5 на входе и в шапке на секунду показывался штатный логотип Kervax.
  Брендинг запоминается в браузере и рисуется сразу, а на самом первом заходе место под логотип
  пустое, пока не придет ответ.

## [1.4.231] - 2026-10-16

### Changed
- Отчет: "Что шумело" говорит, что именно было и где. Вместо вида алерта со счетчиком
  ("Systemd: упал юнит, 4") - конкретика из текста алерта: какой юнит упал и почему, какой под
  перезапускается, какой CronJob не отрабатывает, какой репозиторий опоздал, кто ел CPU, на каком
  сайте ошибки 5xx. Таблицей по серверам и мониторам: имя строкой-заголовком, под ним что именно,
  коротко почему и когда (дни, число раз мелко рядом). Поды одного deployment - одна строка,
  "CPU ходит вокруг порога" - в строке "CPU выше порога" с пиком и тем, кто ел. Полоски с фоном
  под текстом убраны.
- Отчет: в "Серверах" вместо плашек видов - что именно было на сервере; колонки недоступности
  только если кто-то пропадал. "Бэкапы" - та же таблица по бэкапам, в "Что шумело" не
  повторяются. "Хуже всего" в сводке - что именно, а не вид алерта. Пустой график простоя не
  рисуется.
- Скачанный HTML-отчет - так же: что именно и где по серверам.

## [1.4.230] - 2026-10-16

### Added
- "Скачать отчет" в окне "Отчет": отчет за выбранный период одним HTML-файлом для передачи.
  Все стили внутри, без внешних шрифтов и скриптов; открывается в любом браузере, светлая и
  темная тема по настройке системы, на телефоне широкие таблицы раскладываются строками,
  печатается. Внутри сводка, простой и алерты по дням, сайты со сбоями, серверы, что шумело,
  бэкапы и окна обслуживания.
- В отчете простой и алерты по дням: столбцы за каждый день периода (сутки по поясу алертов).

### Changed
- Окно "Отчет" как карточка сервера: меню разделов слева, один раздел на экране, период
  переключается в заголовке раздела. "Сводка" - плитки со сравнением с прошлым периодом, графики
  по дням и "Хуже всего". Дальше разделы "Сайты" и "Серверы" (что ломалось), "Что шумело" и
  "Бэкапы" (алерты), "Окна обслуживания"; имя сайта или сервера открывает его карточку.

## [1.4.229] - 2026-10-16

### Changed
- Окно "Окна обслуживания" как карточка сервера: меню разделов слева, один раздел на экране.
  "Сводка" - что идет сейчас, через сколько ближайшее, сколько повторяющихся и все окна таблицей.
  У каждого окна свой раздел: когда, что затронет, сверка после окна, кто завел; серверы и
  мониторы окна с тем, как они сейчас (на связи, недоступен, тормозит), и строка "сейчас не в
  норме" - то же, что панель сверит после окна; имя открывает карточку. У идущего разового окна
  кнопки "Закончить сейчас" и "Продлить на час". Настройки окна прямо в разделе, "Сохранить" внизу
  с пометкой о несохраненном. Прошедшие окна отдельной группой в меню.
- "Новое окно" - только что делаем, когда и что затронет; сверка включена, ее и заметку можно
  поменять в разделе окна. Кнопка "Начать сейчас" и длительность кнопками: 30 минут, 1, 2, 4, 8 часов.

## [1.4.228] - 2026-10-16

### Changed
- Окно "Пользователи" как карточка сервера: меню разделов слева, один раздел на экране. "Сводка" -
  сколько учеток и с какими ролями, у скольких включена 2FA, сколько было неудачных входов за сутки
  и с скольких адресов, учетки таблицей с доступом и последним входом. У каждой учетки свой раздел:
  последний вход с адресом, неудачные входы за сутки, 2FA, личные алерты в Telegram, сколько
  действий за 30 дней; доступ (роль, разделы, группы) с "Сохранить" внизу и пометкой о
  несохраненном; сброс пароля полем, без всплывающего окна; последние действия учетки; удаление.
  "Новая учетка" - только логин, пароль и роль, разделы и группы потом в карточке учетки.
  "Журнал действий" - кто и что менял в панели, входы и неудачные попытки, с отбором по учетке и
  по виду записей; раньше журнал было не посмотреть.

### Fixed
- Адрес входа брался у соединения, а панель стоит за своими прокси: у всех входов в журнале был
  один частный адрес прокси, а блокировка после 10 неудачных попыток запирала сразу всех, а не
  того, кто подбирает пароль. Теперь адрес клиента берется из X-Forwarded-For (справа налево до
  первого адреса не из локальной сети), и только если соединение от своего прокси.
- Время в журнале на SQLite приходило без пояса и в окне сдвигалось на разницу с UTC.

## [1.4.227] - 2026-10-16

### Changed
- Окно "Бэкап" как карточка сервера: меню разделов слева, один раздел на экране. "Сводка" - когда
  был последний бэкап, как часто автобэкап и когда следующий, сколько файлов на диске, кнопки
  "Создать сейчас" и "Скачать бэкап" и что входит в бэкап с числом записей. "Автобэкап" - интервал
  и сколько файлов хранить кнопками или числом, за сколько дней будут бэкапы и сколько займут,
  "Сохранить" внизу с пометкой о несохраненном. "Файлы" - бэкапы на диске панели таблицей, любой
  можно скачать или восстановить из него панель прямо отсюда. "Скачать и восстановить" - свежий
  бэкап файлом и восстановление из файла.

### Fixed
- В бэкап панели не попадали связи между серверами, окна обслуживания, скрытые домены и сейф
  бэкапов (он зашифрован паролем сейфа): после восстановления их приходилось заводить заново.
  Теперь они в бэкапе, а файл старой версии без этих таблиц их при восстановлении не стирает.
- На телефоне в окнах под шестеренкой пропадали подписи внутри разделов ("Из чего состоит",
  "Что запустить"), а кнопки сроков вылезали за край.

## [1.4.226] - 2026-10-16

### Changed
- Окно Ansible как карточка сервера: меню разделов слева, один раздел на экране. "Сводка" - сколько
  нод попадет в инвентарь, сколько обновит плейбук, сколько в группах проблем, и для каждой непустой
  группы команда с кнопкой "Копировать". У каждой группы инвентаря (kervax_outdated,
  kervax_docker_sock, kervax_proxy_old, kervax_restic_old) свой раздел: что это за группа, чем ее
  лечить и ноды таблицей - что именно обновится (версии helper-скриптов, сторож агента, прокси с
  docker-сокетом, старый образ прокси с месяцем сборки, версия restic). Ноды не на связи видны
  отдельно: в группу они попадут, когда вернутся. "Все ноды" - весь инвентарь панели с группами
  каждой ноды, имя ноды открывает ее карточку. "Токен" - когда выпущен, когда ansible спрашивал,
  строки для kervax_panels.yml, отключить или выпустить новый.
- Плагин инвентаря получает те же данные, что и раньше: окно и плагин считают группы одним кодом.

## [1.4.225] - 2026-10-16

### Changed
- Окно "Хранение данных" как карточка сервера: меню разделов слева, один раздел на экране,
  "Сохранить" внизу с пометкой о несохраненном. "Сводка" - сколько занимает база и полоса по видам
  данных; у метрик серверов и истории проверок свои разделы: срок кнопками или числом, сколько
  занимает сейчас, сколько прибавляется в сутки, самая старая запись, из чего состоит и сколько
  станет при новом сроке (полоса "после сохранения" в том же масштабе). "Постоянные сроки" - что
  чистится само по своим правилам: история алертов, хронология, трафик, команды, ручные проверки.
  Размеры таблиц в Postgres точные, в SQLite без dbstat - оценка по числу строк, так и подписано.
- Постоянные сроки хранения собраны в одном месте: чистка старого и окно берут их оттуда же.

## [1.4.224] - 2026-10-16

### Added
- Алерт "упал Job" приходит сразу с концом лога пода этого Job (до 15 строк, без меток времени):
  почему упал, видно в чате, без похода в панель. Панель просит лог у агента обычной командой и
  ждет ответ до полутора минут, обычно алерт задерживается на один тик; пода уже нет или агент не
  ответил - алерт уходит без лога, как раньше. В дайджесте при потоке алертов лога нет.
- Карточка кластера, раздел CronJob: у упавшего Job сразу виден конец лога его пода и кнопка
  "Весь лог"; пода уже нет - так и написано. Рядом кнопка "не алертить об упавших Job" на час,
  день, неделю или постоянно.
- Кнопка с перечеркнутым колокольчиком в шапке карточки кластера: не алертить о подах, Job и
  CronJob этого кластера на время, пока идет разработка и поды пересоздаются. Ноды, сроки и Flux
  продолжают алертить. Заглушенное видно чипом под шапкой из любого раздела и снимается крестиком.

## [1.4.223] - 2026-10-16

### Fixed
- Отбои большинства серверных алертов ("юнитов больше нет", "базы снова в порядке", перезапуски,
  бэкапы, очереди и другие) уходили без группы сервера: только в основной чат, а в чат по группам и
  людям с доступом лишь к этой группе не доходили, хотя сам алерт туда приходил. Теперь отбой идет
  туда же, куда и алерт; тест не даст собрать серверный алерт без группы.

### Changed
- Отбой перезапусков: "поды восстановлены, частых перезапусков нет" и "контейнеры восстановлены,
  частых перезапусков нет" вместо "перезапуски стихли: за сутки меньше 5".

## [1.4.222] - 2026-10-16

### Changed
- Сломанный прокси локации - один алерт про прокси вместо "недоступен из ..." по каждому сайту.
  Прокси считается сломанным, если через локацию проверяется не меньше трех сайтов, все они
  оттуда недоступны, с самой панели часть отвечает, а сам прокси не отвечает на проверку. Когда
  заработал - отбой. Если прокси отвечает, а сайты нет, это блокировка в той стране, и алерты по
  сайтам приходят как раньше. Алерт подчиняется правилу "Частичная доступность (локации)".
- В окне "Локации" сломанной показывается только такая локация, а сайты, заблокированные в
  стране локации, остаются в таблице "Где недоступно".

## [1.4.221] - 2026-10-16

### Added
- Раздел "Где недоступно" в окне "Локации": таблица по сайтам, недоступным хоть откуда-то, и по
  местам, откуда их проверяли - с самой панели и через каждую локацию. Сначала сайты, недоступные
  лишь из части мест: так видно блокировку по стране или фильтр, а не падение сайта.
- Если через локацию недоступны все сайты, а с самой панели часть из них отвечает, локация
  помечена как сломанный прокси, и ее столбец в таблице не в счет.
- Проверка прокси показывает, с какого адреса и в какой стране он выходит в интернет. Панель
  запоминает это у каждой локации, у локации "напрямую" - выход самой панели, и показывает флагом.
- Видно, через какую локацию панель смотрит порты нод снаружи.

### Changed
- Окно "Локации" устроено как карточка сервера: слева "Где недоступно" и локации с числом
  проблем, справа одна локация. У нее видно, сколько сайтов через нее проверяется, доступность
  за сутки, средний ответ и какие сайты недоступны отсюда, с пометкой "только отсюда", если из
  остальных мест они отвечают. Ниже настройки, "Сохранить" всегда внизу окна, имя сайта
  открывает его монитор.
- В новой локации только название и адрес, прокси проверяется сразу после ввода адреса.

## [1.4.220] - 2026-10-16

### Changed
- Окно "Алерты" устроено как карточка сервера: меню разделов слева (Чаты и группы, Бот и адрес
  API, Webhook, Кнопки и эскалация, Антифлуд и пауза, Алерты серверов, Алерты сайтов), на экране
  один раздел. Кнопки "Тест" и "Сохранить" всегда видны внизу окна, рядом пометка о
  несохраненных изменениях, а закрыть окно с ними можно только после вопроса.
- "Сохранить" сохраняет все сразу, вместе с правилами алертов серверов и сайтов: отдельной кнопки
  "Сохранить правила" больше нет.
- Раздел "Чаты и группы" начинается с карты: куда уходят алерты каждой группы серверов и сайтов,
  серверов без группы и общие алерты панели, группа без адресата подсвечена. Группы в чат
  выбираются чипами.
- В меню видно, где что требует внимания: чат, который не принял сообщение, бот без токена, бот,
  которого не удается читать, и число видов алертов со старым ограничением.
- Правила алертов в две колонки, подпись справа осталась только у выключенных и ограниченных.

## [1.4.219] - 2026-10-16

### Added
- Чаты по группам в настройках алертов: алерты серверов и сайтов из выбранных групп уходят в
  отдельный чат Telegram, например разработчикам проекта - только про их серверы и сайты. Основной
  чат получает все алерты или только остальное: группы без своего чата, серверы без группы и общие
  алерты панели. Для каждого чата есть кнопка "Проверить", кнопки под алертами в нем работают, а
  /status и /mutes отвечают только про его группы.
- Если чат по группам не принял сообщение, оно уходит в основной чат с припиской, куда не дошло и
  почему, а ошибка видна в настройках. Повтора при этом нет, чтобы основной чат не получал тот же
  алерт каждый цикл.
- Команда боту /id: бот отвечает id чата, куда ее написали (работает при включенных командах боту).

### Fixed
- Старые ограничения правил алертов по группам, серверам или мониторам были не видны в
  настройках, но продолжали действовать: алерты остальных не уходили никуда, а новые виды алертов
  эти ограничения обходили. Теперь ограничение видно в строке правила, сохранение его больше не
  сбрасывает молча, а снять все разом можно кнопкой "Снять ограничения".

## [1.4.218] - 2026-10-16

### Removed
- Прежняя форма монитора удалена целиком, вместе с ее стилями и переводами: все мониторы
  добавляются и правятся новой формой. У старого монитора сертификата, который можно завести только
  через API, в правке вместо формы теперь объяснение, что его настройки меняются через API;
  заметка и удаление у него остались.

## [1.4.217] - 2026-10-16

### Removed
- Из прежней формы монитора убраны поля push и DNS и выбор типа: сайт, порт, DNS и push теперь
  добавляются и правятся новой формой, а прежняя открывается только у старых мониторов
  сертификата, заведенных через API. Тип в правке не меняется, и список с "HTTP(S)" у такого
  монитора только путал.

## [1.4.216] - 2026-10-16

### Changed
- DNS-монитор добавляется и правится той же формой, что и сайт. До сохранения видно, что DNS
  отвечает сейчас, и что с этим сделает монитор: запомнит этот ответ и пришлет алерт, когда он
  изменится, или сравнит с ожидаемым. Тип записи выбирается кнопками рядом с именем, и ответ
  спрашивается сразу. Ожидаемый ответ задается по ссылке и подставляется из текущего, поправить его
  можно там же. В правке ответ сравнивается с тем, что монитор уже запомнил: если он изменился,
  форма это покажет до сохранения.
- Push-монитор тоже в новой форме: период кнопками (5 минут, 15 минут, час, 6 часов, сутки, неделя
  или свой в минутах), допуск в тонкой настройке, а в итоге и в примере алерта видно, через сколько
  без сигнала придет алерт.
- На этот же домен с той же записью уже есть DNS-монитор - форма предупредит, как и у сайтов.
- Старая форма добавления больше не открывается: сайт, порт, DNS и push переключаются ссылками
  "нужно другое" прямо в новой форме. Переключатели формы на телефоне переносятся на вторую строку
  и не вылезают за карточку.

## [1.4.215] - 2026-10-15

### Changed
- Правка сайта и TCP-порта - той же формой, что и добавление. При открытии адрес сразу проверяется
  с панели, изнутри сервера сайта и из локаций, и в карточках "откуда проверять" видно, как монитор
  открывается сейчас и какой способ лучше. Сохранить можно и без проверки, а сама форма по ее итогам
  в правке ничего не меняет, только подсказывает: например, что из адресов домена один отвечает
  ошибкой и стоит включить "проверять все адреса", или что сайт просит вход, а монитор считает 401
  сбоем.
- Все, что было в старой форме правки, осталось: повторы, порог "медленно", слово-стоп, за сколько
  дней напоминать о сертификате и домене, выбор локаций, заглушенные алерты и "монитор включен".
  Свой порог алерта, не совпадающий с вариантами, показан отдельной кнопкой и не сбрасывается.
- Монитор, который правят, не считается дублем самого себя. Push и DNS правятся прежней формой.

## [1.4.214] - 2026-10-15

### Changed
- Новая форма "Добавить монитор". Раньше она спрашивала тип, адрес и "откуда проверять" вслепую:
  увидит ли панель сайт, становилось ясно только по красному монитору и алерту. Теперь вводится
  один адрес (тип понятен по нему: сайт или хост:порт), и кнопка "Проверить" еще до сохранения
  открывает его с панели, изнутри сервера, где нашелся домен (задание агенту с настройками из
  формы), и из локаций. Три карточки "откуда проверять" показывают итог каждого способа, рабочий
  выбран сам и помечен, а под ними сказано почему. Сайт за белым списком сразу уходит на проверку
  изнутри, мертвый адрес можно добавить выключенным, у домена с несколькими адресами видно, какой
  из них отвечает ошибкой.
- Если сайт просит вход (401), форма предлагает считать 401 нормой или дать доступ: заголовок или
  логин с паролем, и проверить снова уже с ними.
- Сроки сертификата и домена видны рядом с галочками, название и группа подставлены (группа - как
  у мониторов того же домена), а если этот адрес уже смотрит другой монитор, форма об этом скажет.
- Когда слать алерт, выбирается из трех вариантов (сразу, после 3 сбоев, если лежит 5 минут), а
  ниже показано, как придет сам алерт: в формате панели, с @упоминаниями из названия, или по
  своему шаблону из правил алертов.
- Интервал, ожидаемый код, слово в ответе, пути и заголовки спрятаны в "тонкую настройку".
  Push и DNS заводятся прежней формой, правка монитора тоже не изменилась.

## [1.4.213] - 2026-10-15

### Fixed
- Окно "Домены, найденные на серверах" закрывалось от клика мимо, и выбранные домены пропадали.
  Так же вели себя диалог известной проблемы и карточка сервисов. Теперь они, как остальные окна
  панели, закрываются только кнопкой.

## [1.4.212] - 2026-10-15

### Fixed
- Инвентарь баз (helper dbstat-setup 0.7) был пустым у PostgreSQL в контейнере без роли postgres,
  если базу при создании назвали не так, как пользователя (POSTGRES_USER=app, POSTGRES_DB=appdb):
  psql под пользователем контейнера шел в базу с его именем, которой нет, и все запросы падали.
  Теперь подключение идет в POSTGRES_DB, а без нее в postgres. После выкладки ноды с базами
  попадут в "Требует действий" как устаревшие, обновить helper как обычно.
- "По внешнему адресу отвечает другой сервер - поправьте внешний адрес" советовал невозможное:
  внешний адрес не настройка, панель берет его из запроса агента. Так бывает, когда нода ходит
  наружу через NAT и по этому адресу отвечает сам шлюз, а входящие идут на другие адреса. Теперь
  карточка так и объясняет, а пункта в "Требует действий" и замечания в разделе портов больше нет:
  делать ничего не нужно.

## [1.4.211] - 2026-10-15

### Fixed
- Заглушенная проблема пропадала из карточки целиком: раздел оставался зеленым, хотя в нем же
  было написано "истек" или "с проблемой 1". Теперь такой раздел в карточках Kubernetes, Docker,
  сервисов и бэкапов серый с пометкой "заглушено" и текстом проблемы.
- CronJob, у которого прогон завис, не считался проблемой: панель пропускала идущие прогоны, а
  descheduler раз в 5 минут "шел" 132 дня без новых запусков. Теперь прогон, который идет дольше
  двух интервалов расписания (минимум сутки), - это "прогон идет N дн, новых запусков нет".
- Базы без дампа одного вида шли подряд без различия: "PostgreSQL, PostgreSQL - нужен отдельный
  дамп". Теперь у одинаковых СУБД указано, где они: "PostgreSQL (default/postgres)".
- Консоли getty на терминалах (getty@tty6) попадали в "не запустятся после перезагрузки": их
  systemd поднимает сам, когда на терминал переключаются, enable им не нужен.
- У монитора с проверкой всех адресов домена, где адрес один, раздел "Пути и адреса" писал "нет
  данных" и "еще нет разбивки (или у домена один адрес)". Теперь панель запоминает, что адрес
  один, и карточка так и пишет.
- У TCP-монитора были разделы "Сертификат и домен" и "Пути и адреса" с вечным "нет данных":
  сроки, пути и все адреса домена панель проверяет только у HTTP.

## [1.4.210] - 2026-10-15

### Fixed
- Изменение доступа, которое потом откатили (ключ положили и сняли, пользователя добавили в sudo
  и убрали), в ленте и на главной выглядело как висящий доступ. Теперь у такой строки пометка
  "позже удален" или "позже убран". Строка остается: видно, что доступ кто-то давал на время.
- Сервер бэкапов, который и сам бэкапится на другой сервер, не попадал в клиенты: его бэкап нигде
  не был виден, а ссылка из алерта про его бэкап открывала окно сервера.
- Плитка проверки целостности в окне бэкапа считала проваленными репозитории, где проверки еще не
  было (helper заранее ставит дату первой).
- "Бэкап закончился позже окна" показывался и для бэкапов, которые по расписанию идут днем или
  вечером или запущены руками: в ночное окно они и не собирались.
- Плитка "Базы" в карточке сервисов писала 0 рядом с PostgreSQL и Redis на карте, когда состав баз
  не виден (базы в подах, нет helper'а, база не ответила). Теперь плитка считает СУБД и пишет, что
  состав баз не виден, а без СУБД ее нет.
- В строке под именем карточки сервисов одинаковые сервисы шли подряд по несколько раз, теперь
  одним пунктом с числом: RabbitMQ (5).
- Зависимости сервера без связей писали "не задано", как будто что-то недонастроено, а у монитора
  "сервер не найден". Теперь словами, что связей нет и что панель не определила сервер монитора.
- Опечатка "Воркоады" в карточке Kubernetes.

## [1.4.209] - 2026-10-15

### Fixed
- В карточке Docker раздел "Перезагрузка" у ноды, где у всех контейнеров есть restart policy,
  писал "агент еще не отдает restart policy: обновите агент", а на карте был серым "нет данных".
  Пустой список с бэкенда значит "все поднимутся", теперь так и написано. Про старый агент раздел
  говорит, только если агент не прислал policy ни у одного контейнера, и подсказывает, где его
  обновить.

## [1.4.208] - 2026-10-15

### Changed
- Карточка монитора сайта устроена как карточки серверов: шире, меню слева (Проверка: время
  ответа, локации, пути и адреса, сертификат и домен; История: инциденты, журнал проверок; Связи:
  зависимости, алерты), на экране один раздел. У push-монитора вместо времени ответа раздел
  "Сигнал", у DNS-монитора еще "Записи DNS", у TLS-монитора на графике срок сертификата. Раньше
  все шло одной лентой, и сбои показывались дважды: в инцидентах и в журнале.
- Под именем строка: адрес, раз в сколько проверяется, когда проверен, время ответа, с скольких
  локаций и изнутри какого сервера. Времени ответа в карточке раньше не было совсем.
- На сводке проблемы с главной строками со ссылкой в раздел (лежит, деградирует или отвечает через
  раз, истекают сертификат и домен), где оборвался запрос, плитки "сейчас" и аптайма, полоса
  доступности и карта монитора по областям.
- Журнал проверок по умолчанию показывает все проверки: сбои видны в инцидентах.
- Заметка и удаление монитора - в редактировании, как у сервера, в шапке остались проверить,
  изменить и закрыть. Заглушки, порог алерта и известная проблема - в разделе "Алерты".
- Раздел виден в адресе (?check=2&sec=exp). Алерты про сертификат и домен ведут в "Сертификат и
  домен", про частичную доступность - в "Локации".

### Fixed
- Полоса доступности на телефоне обрезала самые свежие проверки справа, теперь обрезается старое
  слева.
- На телефоне кнопка раздела в строке сводки карточек сжимала текст до переноса посреди слова,
  теперь она уходит на свою строку.

## [1.4.207] - 2026-10-15

### Changed
- Окно сервера бэкапов устроено как карточки: меню слева (Репозитории: репозитории, архив, чистка;
  Нода: сервер, покрытие), на экране один раздел. Раньше сверху шли плитки с кнопками обновления
  rest-server и включения HTTPS внутри, под ними одна длинная карточка репозиториев с архивом и
  массовой зачисткой, потом покрытие. Версия rest-server, протокол, restic и каталог данных - в
  строке под именем, кнопки обновления и HTTPS - в разделе "Сервер".
- На сводке проблемы из "Что сломано" строками со ссылкой в раздел: rest-server остановлен,
  висячий лок, репозитории с проблемой, проверка целостности, неработающая чистка, невычищаемые
  снапшоты, старый restic и совет про отдельный дамп базы. Под ними плитки (место, репозитории,
  проверка целостности, прирост за прогон) и карта сервера по областям.
- В разделе "Чистка" один список репозиториев, где чистка не работает, с причиной, там же старый
  общий скрипт и массовая зачистка. У самого репозитория причина больше не повторяется в двух
  подсказках, осталась строка под ним.
- Раздел виден в адресе (?backupsrv=3&sec=cleanup). Алерты сервера бэкапов ведут сразу в свой
  раздел (репозитории, лок, проверка - в "Репозитории", чистка и ротация - в "Чистку"), строки
  "Что сломано" и "Требует действий" на главной тоже: и для сервера бэкапов, и для Docker, Кубера и
  бэкапа клиента.

### Fixed
- В покрытии на телефоне подпись "Все базы этой ноды бэкаплю сам" уезжала за край окна.

## [1.4.206] - 2026-10-15

### Changed
- Окно бэкапа ноды устроено как карточки: меню слева (Бэкап: прогоны, покрытие, свои бэкапы,
  восстановление; Настройка: расписание и пути), на экране один раздел. Раньше сверху шли плитки,
  под ними тот же набор строкой "ключ - значение", потом покрытие, свои бэкапы и управление одной
  лентой. Плитки остались только на сводке, куда бэкапится, restic, расписание и helper - в строке
  под именем.
- На сводке проблемы из "Что сломано" строками со ссылкой в раздел: прогон с ошибкой, бэкап не
  свежий, скачок прироста, свои бэкапы, дампы, проверка восстановления и совет про отдельный дамп
  базы. Под ними плитки и карта бэкапа по областям.
- "Поменять время" в покрытии переключает на "Расписание и пути". Раздел виден в адресе
  (?backup=12&sec=coverage); алерты бэкапа клиента и совет про дамп на главной ведут сразу в свой
  раздел.

## [1.4.205] - 2026-10-15

### Changed
- Карточка сервисов ноды устроена как остальные: меню слева (Веб: веб-серверы, сайты,
  сертификаты; Данные: базы и хранилища, очереди), на экране один раздел. Раньше шла карточка на
  каждый сервис вперемешку, а очереди RabbitMQ открывались второй модалкой поверх. Теперь очереди
  с порогами алерта прямо в разделе, сайты списком целиком с кнопкой "на мониторинг" в шапке,
  сертификаты отдельным списком со сроками, все, а не только истекающие.
- На сводке проблемы из "Что сломано" строками со ссылкой в раздел: конфиг и сертификаты
  веб-сервера, здоровье и коннекты баз, переполненные очереди. Под ними плитки и карта сервисов по
  областям. Число сайтов, баз и очередей больше не повторяется в плитке, в заголовке и в строке.
- Алерты по очередям, сертификатам, конфигу веб-сервера и базам ведут в карточку сервисов ноды
  сразу в нужный раздел (?services=12&sec=certs), а не в карточку сервера. "Что сломано" и кнопка
  "Сервисы" на сводке сервера ведут туда же, кнопка "Докер" - сразу в контейнеры.

### Fixed
- Ссылка из алерта по очереди (?services=12&queues=1) открывала карточку ноды, но не очереди:
  номер ноды забывался раньше, чем карточка успевала открыться. Теперь открывает очереди, старые
  ссылки тоже.

## [1.4.204] - 2026-10-15

### Changed
- Карточка Docker-ноды устроена как карточки сервера и кластера: меню слева (Контейнеры; Замечания:
  доступ к хосту, прокси, перезагрузка), на экране один раздел. Docker-сокет у прокси, ключи от
  хоста, старый образ прокси и контейнеры без restart policy больше не висят карточками под
  списком, куда надо было докручивать: у каждого свой раздел, а когда все в порядке, там так и
  написано.
- На сводке ноды проблемы из "Что сломано" строками со ссылкой в раздел: упавшие и крутящиеся по
  кругу контейнеры, утечки памяти и частые перезапуски (раньше их в карточке не было), советы из
  "Требует действий". Под ними плитки и карта ноды по областям; версия Docker и compose - в строке
  под именем.
- Раздел виден в адресе (?docker=12&sec=host). Алерты про контейнеры ведут сразу в "Контейнеры",
  про docker-сокет и ключи от хоста - в "Доступ к хосту", советы на главной - в свой раздел.
- Фильтр, сортировка и "скрыть остановленные" - в шапке раздела, на телефоне переносятся строкой
  ниже, а не сжимают поиск до значка.

## [1.4.203] - 2026-10-15

### Changed
- Карточка кластера в "Кубере" устроена как карточка сервера: меню разделов слева в двух группах
  (Нагрузка: поды, завершенные, воркоады, CronJob; Кластер: ноды, сроки, Flux), на экране один
  раздел. Вкладки над списком и плитки над ними убраны. Фильтр и сортировка - в шапке раздела,
  список идет во всю высоту, без своей прокрутки.
- На сводке кластера проблемы из "Что сломано" строками со ссылкой в раздел: падающие поды, ноды
  NotReady, сроки, Flux, CronJob, упавшие Job, утечки и перезапуски подов. Раньше в карточке их
  не было вообще. Под ними четыре плитки (ноды, поды, память нод, перезапуски за сутки) и карта
  кластера по областям, в ней же гигиена подов.
- У пункта меню число только у замечаний, а не "Поды (87)", и чип "новое" у того, что появилось
  за сутки. Ближайший срок и Flux больше не повторяются в плитке, в подписи вкладки и в плашке.
- Раздел виден в адресе (?kube=12&sec=nodes), открывается после F5 и по отправленной ссылке.
  Старые ссылки из алертов (?ktab=) работают.

### Fixed
- Нода под давлением в списке нод была красной строкой с желтой точкой, теперь желтая целиком.

## [1.4.202] - 2026-10-15

### Added
- На сводке карточки сервера блок "За сутки": сколько проблем появилось, сколько ушло и сколько
  было изменений на сервере, и пять последних строк из той же хронологии (алерты, отбои,
  контейнеры, система, порты, доступ и кроны). Кнопка ведет в "Хронологию". Действия людей в
  панели сюда не идут.
- Чип "новое · 2 ч" у области на карте, у плитки и у пункта меню, если проблема там появилась
  меньше суток назад. Сутки, а не "с прошлого захода": так у всех одинаково.

## [1.4.201] - 2026-10-15

### Changed
- Карточка сервера переделана: меню разделов слева с самого верха, на экране один раздел, а не
  вся лента. Над меню остались только шапка и строка о сервере; раньше над ним копились заметка,
  зависимости, заглушки, обновления ОС, плитки и период графиков, и меню уезжало вниз.
- Разделов стало больше, они собраны в группы: Ресурсы (CPU, память, диск, сеть), Безопасность
  (порты, SSH и доступы, обновления ОС, уязвимости), Система (службы, процессы, пакеты, журнал,
  изменения), Сервисы (веб, зависимости) и События (алерты, хронология). Соединения теперь в
  сети, порты - отдельным пунктом. У пункта с замечаниями число цветом самого серьезного.
- Первой открывается "Сводка": плитки CPU, памяти, диска и сети с линией за период и строкой
  замечания, карта сервера по областям (у каждой цвет и одна строка, клик ведет в раздел) и
  строки про то, что разбирается в другом разделе панели, со ссылкой туда.
- Заметка переехала в редактирование сервера, в шапке от нее значок с текстом в подсказке.
  Зависимые мониторы и серверы - в разделе "Зависимости" полным списком. Заглушки и известные
  проблемы - в разделе "Алерты", в шапке значок того, что заглушено.
- Повторы убраны: загрузка CPU только в плитке сводки, версия ОС только в строке о сервере.
- Раздел виден в адресе (?server=12&sec=ports): ссылка открывает его же. Ссылки из алертов и с
  главной открывают нужный раздел и ставят карточку в центр экрана. Поиск ведет порты в раздел
  "Порты", учетки и ключи в "SSH и доступы", юниты и кроны в "Изменения".
- На телефоне меню лентой над разделом.

## [1.4.200] - 2026-10-15

### Changed
- "Покрытие" бэкапа в две колонки, как карточка портов: слева "Под вопросом" (базы без дампа,
  сломанные дампы первыми), справа "Бэкапится" (дамп или свой бэкап). У каждой базы одна
  строка: чем ее бэкапить или где лежит дамп, сколько хранить и когда снимется первый.
  Настройки и выключение дампа - иконками, сверху плитки: баз на ноде, бэкапится, под вопросом,
  сломано. Абзацы, которые повторялись в каждой карточке, и пояснение к галке "бэкаплю сам"
  убраны в "как это работает" и в подсказку. Колонки встают друг под друга по ширине карточки,
  в модалке бэкапа они рядом.
- У находки покрытия появилось короткое поле note (одна строка без "где"), полный текст
  остался в detail - для подсказки и главной.

## [1.4.199] - 2026-10-15

### Fixed
- Дамп, включенный посреди долгого бэкапа, больше не считается сломанным. Дампы снимаются в
  самом начале прогона, а панель сравнивала время включения с концом бэкапа: на одной ноде
  бэкап шел 52 минуты, дампы включили через 3 и 9 минут после его старта, и пришел алерт "дамп
  не обновляется", а в покрытии было оранжевое "после бэкапа файлов нет". Теперь сравнение со
  стартом завершенного прогона (started_ts), до первого бэкапа после включения дамп ждет.

## [1.4.198] - 2026-10-15

### Changed
- Сайты через Cloudflare в карточке "Что открыто в интернет" - отдельной плашкой под колонками,
  а не сплошным текстом в подвале: домены чипами по общей части (example.com, дальше только
  dev, s3-dev, stage), ниже строкой с замком, что напрямую закрыто или открыто. Если доменов на
  ноде больше, чем проверено, это написано в заголовке.

## [1.4.197] - 2026-10-15

### Changed
- "Что открыто в интернет" в две колонки: слева открытое снаружи, справа закрытое, в каждой
  ровный список - точка или замок, порт, сервис. Колонка открытого подкрашена красным, только
  когда там опасное, и желтым при служебном; пусто - зеленая галочка. Колонки встают друг под
  друга по ширине самой карточки, на телефоне кнопка уходит под имя порта.

### Added
- Порты сервисов LoadBalancer в проверке снаружи. kube-proxy заворачивает их в под правилом
  DNAT, сокета нет, и шлюз Envoy с сайтами на 80 и 443 в проверку не попадал. Теперь порт
  проверяется на адресах ноды: на наших кластерах адрес балансировщика и есть адрес ноды.
  Первая проверка по новым правилам - точка отсчета, без "новых портов" на половине парка, и
  идет сразу после обновления, не дожидаясь 6 часов.
- Открыто только для Cloudflare. Если домены сайтов ноды смотрят в адреса Cloudflare, а 80 или
  443 напрямую закрыт, порт в колонке закрытого с облаком и меткой "только через Cloudflare".
  Открыт напрямую - метка "в обход Cloudflare": защиту Cloudflare можно обойти по адресу ноды.
  Внизу карточки - какие сайты идут через Cloudflare. Только сведения, алертов нет.

## [1.4.196] - 2026-10-15

### Added
- Важные уязвимости в пакетах. Пакеты, которые уже присылает агент, сверяются с базой
  Canonical (OVAL по релизам Ubuntu) и каталогом CISA KEV. Показывается только важное:
  critical и уже эксплуатируемые, и только то, что закрывается обновлением. High, средние и
  мелкие не показываются вовсе, у ядра их сотни на любом сервере. Ядро проверяется по
  работающему, а не по установленному: новое ядро без перезагрузки не спасает. Исправления
  только из Ubuntu Pro помечены, для 20.04 есть строка про конец обычной поддержки.
- Карточка "Уязвимости" в "Процессах" сервера: пакет, что стоит и чем закрывается, CVE
  ссылками, готовая команда apt для обновления. Пункт меню "Уязвимости": все серверы парка,
  поиск по CVE, пакету или серверу.
- Только данные, как и пакеты: ни алертов, ни пунктов "требует действий". Агента обновлять не
  нужно. Панель скачивает базы раз в сутки для релизов, которые есть в парке, и хранит уже
  отобранное (таблица vuln_feeds, миграция 0107). При ошибке загрузки остается вчерашняя база.

## [1.4.195] - 2026-10-15

### Fixed
- Простаивающая транзакция без снимка больше не дает отдельную строку "держит блокировки". На
  одной ноде воркер сутками держал так один advisory lock: VACUUM он не мешает, ждущих нет, а
  строка висела в "Что сломано". Про такую транзакцию теперь говорится, только когда кто-то
  ждет блокировку, в той же строке: скорее всего держит она.
- Файл-флаг restic_backup_monitoring_disabled.prom, которым глушат алерты restic в
  Prometheus, больше не показывается в разделе "Бэкапы" как свое задание со статусом "не
  понять".

## [1.4.194] - 2026-10-15

### Fixed
- Ложное "свой бэкап не отрабатывает" у задания, которое копирует чужие репозитории restic
  два раза в неделю и пишет метрики в свой .prom. Helper бэкапа 0.37 читает такой файл
  целиком: в счет идут все метрики с именем файла в начале, а не только со словами
  backup/dump/snapshot, и последний успех берется из *_last_success*, потом из
  *_last_run*/*finish*, а время скопированного снапшота - только если больше нечего.
  Задание cron или таймер, который пишет такой файл, теперь считается бэкапом, даже если в
  имени этого не видно, и получает расписание. Раньше вместо задания было "метрики без
  расписания" с успехом по времени чужого снапшота, и через два дня панель звала его
  несвежим.
- Расписание по дням недели считается по самому длинному перерыву между днями: среда и
  суббота - 4 дня, будни - 3 дня (с пятницы до понедельника). Раньше любой список дней
  считался "раз в неделю", и пропуск такого задания панель замечала только через две недели.

## [1.4.193] - 2026-10-15

### Changed
- Главная снова подкрашена по смыслу, как до перевода на карточки: блоки по умолчанию с
  оранжевым оттенком, с настоящей бедой - с красным, "Обновления" - с синим, "Известные
  проблемы" и "Бэкап вышел за окно" - серые, углы круглее. Строки главной без подложки и
  рамки, при наведении подсвечиваются в тон блока. Так же плоско - строки хостов в разделах.
- Палитра темной темы - как до 1.4.192: более черная страница не зашла, отличать блоки
  теперь помогает подкраска.

## [1.4.192] - 2026-10-15

### Changed
- Раздел "Бэкапы" в стиле "Сети". Сверху сводка плитками: клиенты (с ошибкой, не свежие, свой
  бэкап с проблемой), ноды без бэкапа (со своим бэкапом, не требуется), бэкап-серверы
  (репозитории, проблемные, самый заполненный диск) и сколько клиентов прошли проверку
  восстановления. Бэкап-серверы, ноды без бэкапа, свой бэкап, группы клиентов и "не требуется" -
  карточками со строками, у каждой строки точка.
- Карточка клиента: плитки с последним бэкапом, длительностью, размером в репозитории,
  последним прогоном, проверкой восстановления и старым restic. Ниже карточки "Бэкап" (беды
  плашками, подробности, прирост по прогонам), свои бэкапы, покрытие и управление.
- Карточка бэкап-сервера: плитки с местом на диске, репозиториями, версией rest-server, HTTP или
  HTTPS и restic самого сервера, кнопки обновления и включения HTTPS прямо в плитках. Репозитории
  одной карточкой с точкой у каждого, мета репозитория на телефоне переносится, а не обрезается.
- Темная тема контрастнее: фон страницы темнее, строки и плитки на тон светлее него, карточки
  светлее строк, рамки и серый текст заметнее. Раньше страница, строки и карточки сливались.

## [1.4.191] - 2026-10-15

### Changed
- Раздел "Сервисы" в стиле "Сети". Сверху сводка плитками: ноды с сервисами и сколько типов,
  базы данных (проблемы и предупреждения по здоровью баз), веб-серверы (сайтов, без монитора,
  конфиг с ошибкой, истекающие сертификаты) и очереди RabbitMQ (сообщений, переполнены).
  Ноды - строками в карточке группы, у ноды с бедой чипы: переполненные очереди, конфиг
  веб-сервера с ошибкой, проблемы баз; число сервисов справа окрашено по худшему.
- Карточка ноды: плитки с сервисами, сайтами, запросами в минуту, базами и очередями. Каждый
  сервис - своей карточкой, беды в ней - плашками, у карточки с ошибкой конфига или истекшим
  сертификатом красная рамка.
- Очереди RabbitMQ: плитки (очередей, с сообщениями, сообщений, переполнены), порог алерта и
  список - карточками, у каждой очереди точка по глубине.

## [1.4.190] - 2026-10-15

### Changed
- Раздел "Кубер" в стиле "Сети". Сверху сводка плитками: кластеры (сколько без доступа и не
  на связи), готовые ноды из всех (под давлением, без агента), работающие поды из тех, что
  должны работать (падают, не готовы), и кластеры с замечаниями - встал Flux, истекли или
  скоро истекут сроки, упали задания. Кластеры - строками в карточке группы, у кластера с
  падающими подами счетчик 🔥, с неготовыми нодами - чип нод.
- Карточка кластера: плитки с версией, нодами, подами, памятью и CPU нод, перезапусками за
  сутки, ближайшим сроком и Flux. Вкладки и список - в карточке, подсказки над списком -
  плашками, у каждой строки (поды, воркоады, CronJob, ноды, сроки, Flux) точка по состоянию.

## [1.4.189] - 2026-10-15

### Changed
- Раздел "Docker" в стиле "Сети". Сверху сводка плитками: хосты с Docker (сколько без доступа
  и не на связи), запущенные контейнеры из всех, аварии (упали, крутятся по кругу, unhealthy,
  часто перезапускаются) и хосты с замечаниями - сокет у прокси, ключи от хоста, нет restart
  policy, старый прокси. Хосты - строками в карточке группы, у хоста с аварией счетчик 🔥.
- Карточка хоста: плитки с версией Docker и compose, запущенными, авариями, памятью и CPU
  контейнеров и перезапусками за сутки. Контейнеры - карточкой сразу под плитками, у каждого
  точка по состоянию (по алерту и healthcheck, а не только по state) и CPU с памятью. Что
  поправить на хосте - карточками ниже, со строками по контейнерам и кнопками.
- На телефоне статус и кнопки контейнера переносятся второй строкой: имя и образ раньше
  сжимались в ноль.

## [1.4.188] - 2026-10-15

### Changed
- Главная в стиле "Сети". Сверху сводка плитками: сайты и серверы на связи из общего числа,
  контейнеры Docker, поды Kubernetes и серверы под бэкапом; под значением - сколько проблем,
  цвет по худшему в разделе, нажатие ведет в раздел. Карточки разделов внизу убраны.
- "Что сломано", "Требует действий", известные проблемы, обслуживание, обновления и прочие
  блоки - карточками, пункты - строками с рамкой, счетчик у подписи окрашен по самому
  тяжелому в блоке. Одинаковые пункты с разных серверов раскрываются внутри одной рамки.
- Лежащие сайты и истекающие SSL и домены - своей карточкой рядом с "Что сломано", клик
  открывает сам монитор.

## [1.4.187] - 2026-10-15

### Changed
- Раздел "Веб" в стиле "Сети": сверху плитки - запросов и 5xx в минуту (с долей от запросов,
  красным от порога алерта), самый нагруженный лог, сколько логов под наблюдением и строки
  без кода ответа, если формат лога не разобран. "Ответы 5xx за сутки" - карточкой.
- "Обновления ОС" в шапке карточки - плитками: сколько обновлений ждет установки и сколько
  из них безопасности, ядро и какое будет после перезагрузки, нужна ли перезагрузка и с
  какого дня, автообновления и последний apt update. Советы - плашками сверху.

## [1.4.186] - 2026-10-15

### Changed
- Плитки в шапке карточки сервера (CPU, память, самый заполненный диск, сеть) - такие же,
  как в разделах: подпись сверху, значение, подробности под ним, цвет по заполнению. Нажатие
  на плитку ведет в ее раздел, свернутый раздел раскрывается.

## [1.4.185] - 2026-10-15

### Changed
- "Хронология" в стиле "Сети". Счетчики групп (контейнеры, система, порты, доступ и кроны,
  алерты, панель) - плитками, они же фильтр: нажатая плитка бледнеет и группа уходит из
  ленты. Лента - как панель логов: день заголовком, время и значок слева, алерты и падения с
  красной полосой, отбой алерта с зеленой. Переключатель периода в шапке карточки.

## [1.4.184] - 2026-10-15

### Changed
- Разделы "CPU" и "Память" в стиле "Сети". Сверху плитки "сейчас": загрузка CPU (цвет по
  порогу алерта сервера), load average, ядра и модель, самое загруженное ядро, температура,
  частота на железе и тепловой троттлинг; у памяти - занято, доступно и кэш, swap, обмен со
  swap и OOM-киллы. Контейнеры, поды и процессы по CPU и памяти - карточками рядом друг с
  другом, "Растет память" - строками с цветной точкой и приростом в сутки справа.

## [1.4.183] - 2026-10-15

### Changed
- Раздел "Процессы" карточками, как "Сеть". "Давление на ресурсы": плитки вместо таблицы -
  CPU, память и диск (сколько времени за минуту процессы ждали, сколько все стояли, за 10
  секунд), процессы в D-state и файловые дескрипторы, выше порога - красным. Упавшие юниты и
  юниты в цикле перезапусков - карточки, каждый юнит в рамке. "Не запустятся после
  перезагрузки" - строками с кнопкой. "Изменения на сервере" - как панель логов: время слева,
  непроверенные изменения доступа с красной полосой, кнопка "это мы" в шапке. Журнал systemd
  узкой карточкой рядом с пакетами, у пакетов число установленных в шапке.

## [1.4.182] - 2026-10-15

### Changed
- Раздел "Диск" карточками, как "Сеть". "Диски": плитки (самый заполненный раздел и сколько
  там свободно, прогноз заполнения, самый загруженный диск), разделы строками с полоской
  заполнения, размером и inode, кнопка "Разобрать" в конце строки. "На что ушло место" -
  отдельная карточка, время замера в шапке. "Здоровье дисков": плитки (массивы RAID, диски,
  ошибки ввода-вывода за 10 минут), много ошибок - красной плашкой. На телефоне полоска и
  размер раздела переносятся под имя, у находок "Что можно освободить" имя больше не
  сжимается в столбик.

## [1.4.181] - 2026-10-15

### Changed
- Раздел "Соединения" карточками, как "Сеть". "Что открыто в интернет": плитки (открыто,
  опасных, служебных, закрыто), открытые порты строками с цветной точкой, кнопка проверки в
  шапке, пояснения внизу. SSH: порт, вход по паролю, root, защита от перебора и неудачные входы
  плитками, откуда перебор - внизу. "Доступы": плитки (могут войти, давно не входили, sudo без
  пароля), учетки строками с метками (пароль, ключи, sudo, uid 0), сначала проблемные. На
  широком экране SSH и доступы стоят рядом, на телефоне строки переносятся в две строки.

## [1.4.180] - 2026-10-15

### Changed
- Алерт "TCP теряет пакеты" говорит, к кому уходят повторы и что делать. Агент 2.32, когда
  повторов много, смотрит ss -ti и складывает прирост повторов каждого соединения по адресам
  получателей. Если почти все (80% и больше) уходят к одному адресу, это канал до него, а не
  сеть сервера, и алерта нет: одна большая выгрузка через плохую сеть давала "18% сегментов
  уходят повторно" при здоровом сервере. Если к разным - в тексте главные получатели с
  процессом и портом. Карточка "Здоровье сети" показывает, куда уходят повторы, всегда.
- У алерта "Сеть: потери и ошибки" вторая строка - что это значит и куда смотреть: потери у
  разных получателей (канал или карта сервера, к хостеру), conntrack (новые подключения
  теряются), очередь accept (сервис не успевает), ошибки и дропы карты.

## [1.4.179] - 2026-10-14

### Changed
- Раздел "Сеть" сервера: "Здоровье сети", "Связь с другими серверами" и "Трафик за месяц"
  оформлены карточками, как графики, а не текстом на фоне раздела. Числа - плитками с крупным
  значением, как stat-панели Grafana; красным и желтым подсвечено только то, что не в норме.
  Связь - строка с точкой состояния, мини-графиком времени подключения за последний час и
  значением справа, график за период раскрывается по клику. На широком экране здоровье сети
  и связь стоят рядом, трафик - отдельной карточкой со столбиками по дням в настоящую ширину.
  На телефоне плитки по две в ряд, значение связи - под именем.

## [1.4.178] - 2026-10-14

### Added
- Связь между серверами. В разделе "Сеть" сервера можно задать адреса, с которыми у него
  должна быть связь: вход VPN с выходом, приложение с базой, воркер с очередью. Агент 2.31
  раз в 30 секунд трижды открывает TCP-соединение с каждым адресом (только рукопожатие, без
  данных) и меряет время. В карточке - состояние каждой связи и график времени подключения и
  неудачных попыток за час, 6 часов, сутки, неделю. Алерт "Сеть: связь между серверами" и
  строка в "Что сломано": за 5 минут не прошла ни одна попытка (проблема) или не прошла
  каждая пятая (предупреждение), с обычной выдержкой. Если сервер, с которым связь, сам
  молчит, про связь не пишем: про него уже есть "недоступен". Адресов не больше 16 на сервер,
  такт фиксированный: панель не может превратить агентов в сканер сети.
- Трафик за месяц и лимит тарифа. Агент 2.31 отдает счетчики байт сетевых карт и помечает
  настоящие карты, панель складывает приросты в сутки. Туннели, мосты docker и veth не
  входят: на VPN-ноде один пакет проходит через карту, туннель и мост, и сумма всех
  интерфейсов была бы в два-три раза больше настоящей. Перезагрузка (счетчик обнулился) не
  теряет трафик. В карточке - сколько ушло и пришло за расчетный период, столбики по дням,
  прошлые периоды и прогноз на конец периода при нынешнем темпе (после трех суток данных).
  У сервера задается лимит тарифа (ГБ или ТБ), что считает хостер (исходящий или весь
  трафик) и с какого числа период. Алерт "Сеть: лимит трафика тарифа": израсходовано 90%
  или прогноз выше лимита (предупреждение), лимит исчерпан (проблема). Без лимита - только
  данные.

## [1.4.177] - 2026-10-14

### Fixed
- "TCP теряет пакеты" больше не срабатывает на подключения без ответа. Агент считал потерями
  и повторы SYN: на ноде-входе VPN торрент-клиент одного из пользователей стучался к сотням
  домашних адресов, почти никто не отвечал, и алерт писал "28% сегментов уходят повторно"
  при чистой сети (из 678 повторов за 10 секунд 674 были SYN). Агент 2.30 отдает повторы SYN
  отдельно, панель вычитает их из потерь. В карточке "Здоровье сети" они видны своей строкой
  "Подключения без ответа", без алерта. Со старым агентом все как раньше.

## [1.4.176] - 2026-10-14

### Fixed
- Журнал systemd: если ответ уперся в предел размера агента (90 000 байт), окно пишет, что
  показаны последние N строк и больше за раз не передать. Раньше на запрос 1000 строк молча
  приходило, например, 622, без объяснения.

## [1.4.175] - 2026-10-14

### Added
- Где ломается сайт. HTTP-монитор из панели меряет фазы запроса: DNS, подключение, TLS,
  ожидание ответа, загрузка. При сбое вместо общего "истекло время ожидания" - на какой фазе
  завис запрос: "соединение есть, но TLS-рукопожатие висит: 10 с без ответа", "сервер принял
  запрос, но не ответил за 10 с", "сервер не принимает соединение", "DNS не ответил".
  В карточке монитора - полоса фаз последней проверки, график времени ответа разложен по
  фазам (видно, что выросло: сеть, TLS или ответ самого приложения).
- Проверка изнутри при сбое. На первой неудаче монитора панель просит агента сервера, на
  котором живет сайт (его веб-сервер обслуживает домен или цель - его адрес), открыть сайт
  через localhost. К алерту ответ обычно уже есть и уходит строкой в том же сообщении:
  "изнутри web-a открывается (HTTP 200 · 4 мс): приложение живо, снаружи мешает сеть,
  блокировка или белый список" или "изнутри web-a тоже не открывается: ...". Отдельных
  сообщений нет, на монитор не чаще раза в 5 минут; статус монитора ответ изнутри не трогает.
  Нужен агент 2.7+.

## [1.4.174] - 2026-10-14

### Added
- Журнал systemd в карточке сервера без SSH: юнит, весь журнал или ядро, период от 15 минут
  до 7 дней, приоритет (все / предупреждения / ошибки), 300 или 1000 последних строк, фильтр
  по тексту и скачивание .txt. Строки с ошибками подсвечены красным, предупреждения желтым.
  Открывается из раздела "Процессы" (карточка "Журнал systemd") и кнопкой "Журнал" у упавших
  и перезапускающихся по кругу юнитов. Журнал в панели не хранится - читается с ноды по
  запросу; наблюдателю недоступен. Нужны агент 2.29 и helper units-setup 0.4.
- Агент 2.29: команда unit_journal (через helper units-setup, только чтение), большие ответы
  на команды уходят в панель сжатыми.
- units-setup 0.4: чтение журнала через тот же спул, journalctl с фиксированными аргументами,
  имя юнита проверяется как для перезапуска, не больше 1000 строк и 30 секунд.

## [1.4.173] - 2026-10-14

### Changed
- "Что сломано": одинаковое предупреждение на двух и больше серверах - одной строкой
  ("бэкап не настроен - серверов: 3 (db-a, stage-a, web-a)"), клик раскрывает серверы с
  подробностями, кнопки "известная проблема" и "приглушить" остаются у каждого. Красное
  (сервер молчит, сайт лежит, CPU в потолке) не сворачивается никогда - всегда своей строкой.
- Сборка образов: зависимости бэкенда и npm - в отдельных слоях без версии панели. Раньше смена
  версии в pyproject.toml и package.json заставляла каждую выкладку ставить все пакеты заново;
  теперь слой пересобирается при смене списка зависимостей, а у бэкенда еще и раз в неделю
  (DEPS_EPOCH - номер недели), чтобы диапазоны ">=" подтягивали исправления безопасности.
  Выкладка на самую медленную панель - 143 с вместо 572.
- ops/deploy.sh после успешной выкладки удаляет кэш сборки старше недели: он копился с каждым
  релизом и занимал до 143 ГБ.

## [1.4.172] - 2026-10-14

### Changed
- "Требует действий" без простыни: одна и та же проблема на двух и больше серверах - одной
  строкой "нужна перезагрузка после обновлений - серверов: 3 (web-a, db-a, stage-a)". Клик
  раскрывает серверы под ней, у каждого - что именно на нем (сколько дней ждет перезагрузка,
  какие учетки, какие базы), и клик по серверу ведет в его карточку, как раньше. Проблема на
  одном сервере - прежней строкой.
- Советы по ОС - по виду, а не одной строкой на сервер: конец поддержки, перезагрузка,
  обновления безопасности и старый список пакетов сворачиваются каждый в свою группу.
- Группы с опасным (конец поддержки, SSH по паролю для root) - первыми. Счетчик в заголовке -
  число строк, "...и еще N" раскрывает остальные.
- Выкладка: время по каждой панели в итоговой строке.

## [1.4.171] - 2026-10-14

### Changed
- Главная: обновления по всему парку - отдельным синим блоком "Обновления" над "Требует
  действий". В нем новая версия агента, настройка юнита агента и helper'ы, а под ними кнопка
  с командой ansible. Раньше они терялись среди длинных строк по серверам, а кнопка ansible
  уезжала под "...и еще N".
- Helper'ы - одной строкой на helper и версию: "helper units-setup устарел (v0.1 -> v0.3): нод - 2
  (web-a, db-a)" вместо строки на каждую ноду. На одной ноде строка прежняя, с ее именем.
- Карточка сервера: "Хронология" - последним разделом, после "Веба", и высотой в экран: долистав
  до нее, графиков на том же экране не видно.
- Тесты гоняются параллельно (pytest-xdist, `pytest -n auto`), в CI тоже.

## [1.4.170] - 2026-10-14

### Added
- Пакеты на серверах (агент 2.28): только справка, без алертов и пунктов в "Требует действий".
  Агент раз в минуту смотрит, не сменилась ли база пакетов (dpkg, rpm, apk), перечитывает
  список только тогда и шлет в отчете лишь отпечаток. Отпечаток сменился - панель просит список, и агент отправляет его кусками по
  250 пакетов, каждый своим соединением: нода за DPI большой запрос не протолкнет.
- Поиск (Ctrl+K) находит пакеты: одна строка на пакет с версией и на каких серверах он стоит.
  "openssl" покажет все версии по парку, "openssl 1.15" - только эту. Переход открывает карточку
  сервера, где в разделе "Процессы" карточка "Пакеты" уже отфильтрована по нему.
- Карточка "Пакеты": сколько установлено и чем, фильтр по имени или версии, весь список по
  кнопке. Пока не нажали и не ввели фильтр, список не грузится.
- Хронология: на Debian и Ubuntu агент читает /var/log/dpkg.log, и прогон apt ложится одним
  событием "пакеты: обновлены (47): openssl, libc6 ...", по нажатию "подробно" - каждый пакет
  со старой и новой версией. Прогон, разрезанный границей отчетов, склеивается; после
  перезапуска агент присылает журнал за двое суток, уже виденное панель отбрасывает. Где журнал
  есть, прежнее событие по счетчику обновлений больше не пишется.

## [1.4.169] - 2026-10-14

### Added
- Карта зависимостей (меню, "Карта зависимостей"): отдельная страница, в карточки и на главную
  ничего не добавляется. Серверы, кто за кем стоит (шлюз, VPN, гипервизор), и мониторы на
  каждом сервере - те же связи, по которым панель придерживает алерты. У сервера строка, что на
  нем держится: сколько серверов за ним (вглубь) и мониторов на них, сколько из них лежит
  сейчас. Сначала цепочки, потом серверы по числу мониторов; лежащие мониторы первыми.
- Поиск по карте подсвечивает совпадения и прячет ветки без них. Клик по серверу или монитору
  открывает его карточку. Мониторы без сервера и серверы без связей - отдельными свернутыми
  списками внизу. Подсказка на мониторе - почему он привязан к серверу: проверяется изнутри,
  домен на этом сервере, цель - его адрес или задано вручную.
- Права как в разделах: только свои группы, мониторы - только при доступе к "Сайтам". Сервер из
  чужой группы на карте не виден, и связь с ним не рисуется.

## [1.4.168] - 2026-10-14

### Added
- Хронология сервера: раздел "Хронология" в карточке, одна лента за сутки, 7, 30 или 90 дней.
  В ней то, что панель теперь записывает сама: контейнеры (новый, удален, новый образ,
  перезапущен или пересоздан, упал и поднялся по restart-политике, остановлен, запущен),
  перезагрузки, обновление пакетов, "нужна перезагрузка после обновления", новое ядро, смена
  версии ОС, Docker и агента, открытые и закрытые порты. Рядом то, что уже хранилось: изменения
  доступа и кронов, доставленные алерты с отбоями, окна обслуживания, заметка, а админу еще и
  действия в панели (кто глушил, запускал бэкап, менял настройки). Фильтры по видам событий.
- Строка "↳ за час до этого: ..." в алертах "сервер недоступен", "ошибки 5xx", "контейнер
  упал" и "сайт лежит" (по серверу, от которого сайт зависит): что менялось на сервере за час
  до сбоя - новый образ, пересозданные контейнеры, обновленные пакеты, перезагрузка, изменения
  доступа и кронов. Однотипное сворачивается: "перезапущен или пересоздан: a, b, c и еще 4".
  Падения контейнеров в эту строку не идут (это симптом), в алерте про упавший контейнер нет
  событий его самого.
- Появление и пропажа контейнера или порта подтверждаются вторым отчетом подряд: при
  пересоздании контейнер на секунды пропадает, и без этого вместо "пересоздан" были бы "удален"
  и "новый". Падения одного контейнера в пределах получаса - одно событие со счетом. Разовые
  контейнеры (docker run со случайным именем, задачи CI-раннера) и эфемерные порты не пишутся.
- События хранятся 90 дней в отдельной таблице, удаление сервера уносит и их. Время обновления
  пакетов точное, если их ставили автообновления; иначе - с точностью до часа (агент
  пересчитывает обновления раз в час).

## [1.4.167] - 2026-10-14

### Added
- Поиск по всем серверам сразу: кнопка "Поиск" в шапке, Ctrl+K на любой раскладке или "/".
  Находит серверы по имени, имени хоста, IP и заметке, мониторы по имени и адресу, сайты,
  которые обслуживают веб-серверы нод, контейнеры по имени, образу и смонтированному пути,
  порты (номер - точно, 80 не находит 8080) и процесс на порту, базы и СУБД с версией,
  сервисы и очереди, контроллеры Kubernetes с подами, пользователей с shell и SSH-ключи по
  комментарию и отпечатку, включенные юниты, кроны, версии ОС, ядра, OpenSSH, Docker и агента.
- Несколько слов сужают поиск: "docker 27" находит версии Docker, а не все, где есть "27".
  Рядом с результатом видно, что совпало, если это не название: IP, путь, отпечаток, заметка.
- Enter открывает результат там, где он виден: порт - в "Соединениях" карточки сервера, ключ
  и юнит - в "Процессах", сайт - в "Веб", контейнер - в "Докере", под - в "Кубере", база и
  очередь - в "Сервисах". Последние запросы показываются в пустом окне.
- Ищется только то, что учетка и так видит: свои группы серверов и мониторов, свои разделы.
  Логин и пароль из адреса монитора в результат не попадают. Служебные базы (postgres,
  template1, system и т.п.) и порты прокси докера по имени процесса не ищутся.
- Данные берутся из последних отчетов агентов, отдельно ничего не хранится. Записи сервера
  строятся заново на каждый его новый отчет.

## [1.4.166] - 2026-10-14

### Added
- Отчет за период (меню, "Отчет"): сутки, 7 или 30 дней, только в панели - в Telegram не
  уходит. Итоги со сравнением с прошлым периодом: средний аптайм сайтов, сколько лежали
  серверы, сколько пришло алертов.
- Сайты со сбоями: аптайм, сколько раз и сколько всего лежал, самый долгий и последний сбой,
  "лежит сейчас". Серверы: сколько были недоступны (по пропускам в минутных метриках, а не по
  алертам: заглушенный алерт простой не отменяет), сколько раз, сколько и каких алертов.
  Пропуск, который был сразу у большинства серверов, - это лежала сама панель (деплой,
  рестарт): он в простой серверов не входит и показан отдельно.
- Что шумело больше всего (вид и объект), что ломалось в бэкапах и какие окна обслуживания
  были; повторяющееся окно - одной строкой со счетом.
- Учетка видит в отчете только свои разделы и группы. Сайты за 30 дней сравниваются с
  прошлым периодом, только если снимки за него еще хранятся.

## [1.4.165] - 2026-10-14

### Added
- Зависимости между объектами. Сервер замолчал - то, что на нем держится, больше не шлет
  отдельных алертов: в сообщении "недоступен" две строки, "за ним молчат: ..." и "лежат
  мониторы: ...". Свои алерты детей ждут: если после возвращения сервера монитор все еще лежит
  или сервер за ним все еще молчит, алерт придет; поднялись вместе с ним - тишина. Пока сервер
  на обслуживании, зависящие от него мониторы и серверы молчат, как в самом окне.
- От какого сервера зависит монитор, панель находит сама, но только по однозначным признакам:
  монитор проверяется изнутри сервера, домен обслуживает ровно один сервер, цель - внешний IP
  ровно одного сервера. Домен на нескольких серверах сам не связывается. DNS- и push-мониторы
  сами ни от кого не зависят. В карточке монитора строка "зависит от ..." с причиной и
  кнопкой "изменить": свой сервер или "ни от какого".
- У сервера можно указать, за каким сервером он стоит (шлюз, VPN, гипервизор). В карточке
  сервера видно, за кем он стоит, кто стоит за ним и какие мониторы от него зависят.
  Замкнуть цепочку нельзя, удаленный родитель снимает связь.
- В списке мониторов и на главной у лежащего монитора с молчащим сервером чип "⛓ сервер", в
  "Что сломано" у молчащего сервера за молчащим шлюзом - "за ..., он тоже молчит".

### Fixed
- Нода замолчала, когда по ней висел алерт CPU, памяти, температуры или другой пороговой
  метрики: вместе с "недоступен" приходило "снова в норме", хотя о ней ничего не известно. То
  же случалось после деплоя панели, пока агенты получали 502. Теперь, пока нода молчит, все
  ее алерты, кроме "недоступен", замирают как были.

## [1.4.164] - 2026-10-14

### Added
- DNS-мониторы (новый тип монитора "DNS - записи домена"): панель спрашивает у резолвера запись
  A, AAAA, CNAME, MX, NS или TXT и сверяет ответ. Ожидаемое пишется по строке, сравнение -
  "совпадает целиком" или "содержит все эти"; у MX можно без приоритета, TXT сравнивается с
  учетом регистра. Резолвер по умолчанию системный, можно указать свой IP.
- Без ожидаемого ответа панель запоминает первый ответ и шлет алерт, когда он изменился: "было
  ..., стало ...". Если переезд плановый, кнопка "Принять новый ответ как правильный" в карточке
  делает текущий ответ правильным и сразу перепроверяет монитор. Смена домена, записи или
  резолвера сбрасывает запомненное.
- NXDOMAIN, отказ всех серверов и таймаут - монитор лежит с понятным текстом. Интервал по
  умолчанию 5 минут, повтор не больше одного: резолверы не любят частых вопросов.
- В бэкенде новая зависимость dnspython.

## [1.4.163] - 2026-10-14

### Added
- Окна обслуживания (меню, "Окна обслуживания"): плановые работы, пока алерты по выбранным
  серверам и мониторам молчат. Разовое окно - с и по; повторяющееся - каждый день или по дням
  недели в то же время и той же длины, что первое, по часовому поясу алертов. Пока окно идет,
  сервер и монитор ведут себя как под снузом: алерты не шлются, состояние не трогается, и то,
  что осталось сломанным, придет алертом после окна.
- Сверка после окна: через 5 минут после конца одно сообщение - "после обслуживания ... все в
  норме" или что так и не вернулось (не на связи, какие алерты висят, какие мониторы лежат).
  Отключается галкой у окна. После простоя панели сверки за прошлые дни не приходят.
- Где видно: на главной блок "Идет обслуживание" и окна, которые начнутся в ближайшие 12
  часов; плашка в карточке сервера и монитора, значок 🚧 в списках и у строки "Что сломано";
  /status у бота показывает идущие окна и помечает их серверы и мониторы.
- Права: видеть окна могут все, создавать и править - админ и редактор. Учетка с нарезанными
  группами видит в окне только свои серверы и мониторы, при правке чужие остаются на месте, а
  удалить окно с чужими нельзя. Все изменения - в журнале действий; разовые окна удаляются
  через месяц после конца.

### Fixed
- Карточка "Сайты" на главной писала "Все в норме", когда лежали только мониторы с известной
  проблемой: теперь "Новых проблем нет, известных: N".

## [1.4.162] - 2026-10-14

### Added
- Известные проблемы: 📌 у строки "Что сломано" отмечает, что про беду знают ("диск под замену,
  тикет у хостера") и на сколько молчать - пока не починится, день, три, неделю или месяц. В
  отличие от мьюта отметка привязана к тому, что сломано сейчас:
  - алерт молчит, пока не стало хуже: уровень выше отмеченного (диск ушел из предупреждения в
    проблему) или сломалось новое (второй диск при известном первом) - алерт уходит как обычно;
  - проблема ушла сама и 10 минут не возвращалась - отметка закрывается, и следующая такая же
    беда снова придет алертом;
  - срок вышел, а проблема осталась - отметка снимается, алерт уходит;
  - раз в неделю напоминание в чат, что она все еще висит.
- На главной известные проблемы - отдельным серым блоком с тем, что про них написали, кто и до
  какого числа, а не в "Что сломано" и не в счетчиках проблем. В карточке сервера - список с
  кнопкой "снять", в списке серверов и мониторов значок 📌. У монитора то же самое из карточки:
  "отметить как известную проблему", закрывается, когда он поднялся и держится.
- /status у бота помечает известные проблемы 📌.
- Все отметки, снятия и автозакрытия - в журнале действий.

## [1.4.161] - 2026-10-14

### Added
- Заметки к серверам и мониторам: что важно знать дежурному ("диск под замену, тикет у
  хостера", "чинят у подрядчика до пятницы"). Плашка в карточке с автором и временем, значок
  📝 с текстом во всплывашке в списках и в "Что сломано", а в каждом алерте по этому серверу
  или монитору заметка приходит отдельной строкой: контекст виден прямо в чате, без похода в
  панель. Отбою заметка не нужна. Пишут админ и редактор, видят все, кому виден объект; каждая
  правка в журнале действий.

### Security
- Сводка мониторов (/api/checks/overview, главная и список сайтов) отдавала пароль закрытого
  раздела сайта, HTTP-заголовки и токен push-монитора любой роли, включая "только просмотр", и
  мониторы чужих групп учетке с нарезанными группами. Теперь секреты гасятся по роли, а группы
  режутся так же, как в списке мониторов.

## [1.4.160] - 2026-10-14

### Added
- Push-мониторы: крон, бэкап или любой скрипт сам стучится в панель после прогона, не
  постучал вовремя - алерт. У монитора свой секретный адрес /api/agent/push/<токен>: путь под
  /api/agent, его оверлей caddy с белым списком уже пропускает, так что достучаться можно с
  любого сервера. Период от 5 минут до недели или свой в минутах, допуск по умолчанию десятая
  часть периода, но не меньше 2 минут. ?status=down или ненулевой код выхода (?status=$?) -
  прогон не удался, алерт сразу; ?msg=... - текст для алерта. В карточке монитора адрес и две
  готовые строки curl (сигнал только после успешного прогона или всегда, с кодом выхода),
  время последнего сигнала и "выдать новый адрес": старый перестает приниматься сразу.
- В алерте push-монитора его имя (адреса у него нет), несколько упавших push-мониторов в одном
  тике - отдельные сообщения, а не свертка по домену.
- В списке мониторов у push вместо адреса период: "сигнал не реже, чем раз в 1 ч".

### Security
- Адрес push-монитора - секрет (кто его знает, тот может стучаться за упавший крон), поэтому
  роль "только просмотр" получает монитор без токена, а выдать новый адрес могут только админ и
  редактор.

## [1.4.159] - 2026-10-14

### Added
- Эскалация: если на алерт никто не нажал "взял" и беда не ушла, через N минут (по умолчанию
  15) алерт повторяется в чат эскалации и выбранным учеткам в личку, с теми же кнопками, и так
  до заданного числа повторов. Какие виды повторять, выбирается (по умолчанию сайт недоступен и
  сервер недоступен). Не повторяем, если алерт заглушили кнопкой или в панели, если объект
  удален, если алерты на паузе и если бот сейчас не читается: тогда "взял" до панели не дойдет.
  Настраивается в окне "Алерты" под кнопками.
- Отбой закрывает алерт с кнопками: в сообщение дописывается "снова в норме", кнопки глушения
  и "взял" убираются (остается "вернуть алерты", если вид заглушили кнопкой). Если беда ушла,
  а отбой не пришел (заглушен, мигание), эскалация видит это по состоянию сервера или монитора.

## [1.4.158] - 2026-10-14

### Added
- Кнопки под алертами в Telegram: заглушить этот вид алерта на час, до 9 утра или насовсем,
  "взял" и "вернуть алерты". Под алертом "изменился доступ" еще "это мы". Нажатие дописывает
  в сообщение, кто что сделал, во все копии сразу: в общий чат и в личные. Сайтовый алерт,
  в который свернуты несколько мониторов домена, глушит их все. Учетка "только просмотр",
  привязанная к Telegram, может только "взял".
- Команды боту в общем чате и в личном чате учетки: /status - что сейчас горит, /mutes - что
  заглушено и до какого времени, /help.
- Включается галкой в настройках алертов, там же часовой пояс для "до утра" и состояние бота.
  Апдейты бота панель читает сама (long polling: панель за белым списком, вебхук до нее не
  дойдет). Если этого бота уже читает другая программа или вторая панель, Telegram отвечает
  409: панель показывает это в настройках и ждет, а не забирает чужие апдейты. Привязка
  личного Telegram кодом при включенных кнопках идет через тот же опрос.

## [1.4.157] - 2026-10-13

### Fixed
Разбор шума за неделю на трех панелях: алерты, которые отбивались меньше чем за полчаса.
- CPU и RAM: алерт снимается, только когда значение ниже порога на 10 пунктов и держится там
  выдержку. Нода, которая каждый день сидит на 80-100% CPU, переходила 90%, через 15 минут
  получала "снова в норме: 89%", а через час новый алерт: до восьми сообщений в день.
- "Сервер задыхается", сеть и медленный диск: отбой только после часа спокойствия, заходы внутри
  часа - одна история. Ночной pg_dump давал три пары "сработало - отбой" за два часа.
- Поды: отбой только после 15 минут без проблем. Под в CrashLoopBackOff между падениями на минуту
  становится Running, и посреди цикла падений приходило "снова в норме".
- Репозиторий чартов недоступен: алерт только после двух часов. Развернутое работает, не придут
  только новые версии чартов, а сеть до репозитория обычно возвращается за час.
- Долгая транзакция pg_dump, pg_dumpall и pg_basebackup больше не алерт, пока идет меньше 12
  часов: дамп держит одну транзакцию от начала до конца. Новая беда той же базы в течение часа
  после сообщения - та же история, без нового сообщения (одна зависшая транзакция давала три,
  пока менялась формулировка).
- Мониторы одного домена с одинаковым сбоем в одном тике (сайт и его www, два поддомена за одним
  фронтом) - одно сообщение с остальными адресами, и отбой тоже один.

## [1.4.156] - 2026-10-13

### Fixed
- Заглушенные руками перезапуски подов снова приходили алертом после деплоя: мьют ставился на
  имя пода, а после выкатки у подов новые имена (mail-worker-6b8b56c769-f4k8m становится
  mail-worker-789cd65bb8-nkftn). Теперь перезапуски подов считаются и глушатся по ворклоаду
  (деплоймент, стейтфулсет, демонсет): поды одного деплоймента - одна строка, мьют переживает
  деплой, а старые мьюты на поды глушат свой ворклоад. То же для мьюта роста памяти пода.
- Еще один деплоймент или контейнер, перешедший порог перезапусков в течение часа после
  сообщения, больше не дает второго сообщения: перезапуски считаются за сутки, это та же история.
  Он виден в "Что сломано".
- Если все, о чем сказал алерт по перезапускам или упавшим юнитам, потом заглушили, отбоя
  "перезапуски стихли" или "упавших юнитов больше нет" больше нет: ничего не стихло.

## [1.4.155] - 2026-10-13

### Fixed
- Только что добавленный сервер первые 15 минут не алертит: пока ставятся helper'ы, первые
  отчеты неполные. У нового сервера бэкапов "чистка репозиториев не работает" ушла через минуту
  после добавления и через минуту отбилась. Что останется через 15 минут, придет как обычно.
- Упавший юнит бэкапа больше не дает второго алерта "упал systemd-rest.service" рядом с
  "последний бэкап завершился с ошибкой", и отдельного отбоя по нему тоже нет. То же для своих
  бэкапов ноды, у которых есть свой алерт.

## [1.4.154] - 2026-10-13

### Fixed
- Новый клиент нового сервера бэкапов получал 401 на первом бэкапе, если ходил через TLS
  rest-server (порт 64101). Каждый rest-server сам перечитывает htpasswd не чаще раза в 30 секунд,
  первый раз через 30 секунд после старта, а выдача клиента ждала, пока логин примет только HTTP
  rest-server на 64100. TLS-контейнер, поднятый за полминуты до первого бэкапа клиента, его логина
  еще не знал. helper backupserver-setup 0.32 после записи htpasswd шлет SIGHUP всем rest-server
  над этими данными (перечитать сразу) и ждет, пока логин примут оба порта. Раскатка:
  `ansible-playbook playbooks/kervax_helpers.yml -l kervax_outdated`.

## [1.4.153] - 2026-10-13

### Fixed
- helper changes-setup 0.5 на нодах с большим журналом не укладывался в две минуты и убивался на
  каждом запуске, данные о доступах с таких нод не приходили. systemd запускает сервис с
  проигнорированным SIGPIPE, поэтому `journalctl | head -1` (самая старая запись журнала) не
  останавливал journalctl на первой строке, и тот дочитывал гигабайты журнала до конца. В 0.6 юнит
  возвращает SIGPIPE, у каждого вызова journalctl есть таймаут, а первое заполнение читает журнал
  sshd с конца: если его оборвать, запись все равно покрывает все до самого старого входа, до
  которого дошли. Временный файл убитого запуска больше не остается в report.d, старые
  подчищаются. Раскатка: `ansible-playbook playbooks/kervax_helpers.yml -l kervax_outdated`.
- Алерт "Systemd: упал юнит" мигал по заданию, которое падает на каждом запуске: пока таймер
  перезапускает его, юнит не числится упавшим, и уходило "упавших юнитов больше нет", а через пару
  минут снова "упал", каждые 10 минут. Теперь юнит, про который уже сказали, считается упавшим еще
  20 минут после того, как пропал из упавших.
- Свои helper'ы панели (снимки для отчета и обработчики кнопок) больше не алертят, когда падают:
  это ошибка Kervax, а не сервера, и она приходила сообщением с каждой ноды. В "Что сломано" они
  видны. kervax-agent и дампы баз для бэкапа алертят как раньше.

## [1.4.152] - 2026-10-13

### Added
- "Не переживет перезагрузку" в "Требует действий". Контейнер без restart policy (или с
  on-failure) докер после ребута не поднимет: на одной ноде cadvisor так работал два года, просто
  ни разу не перезагружались. В разделе Docker - список и одна команда
  `docker update --restart unless-stopped ...` на все. Сервис systemd, запущенный systemctl start
  без enable, которого не тянет ни сокет, ни таймер, ни D-Bus, ни другой юнит, тоже пропадет после
  ребута (helper units-setup 0.3), в карточке сервера - команда `systemctl enable`. Задачи swarm,
  контейнеры Kubernetes и Coolify и все, что работает меньше суток, не считаются. Если так
  задумано, кнопка "не нужен после перезагрузки" убирает пункт.
- "Доступы" в карточке сервера (helper changes-setup 0.5): учетки с shell, задан ли пароль (без
  хэша), сколько ключей и не слабые ли они (DSA, RSA короче 2048 бит), кому sudo без пароля и когда
  входили по SSH. Последний вход helper берет не только из lastlog, который видит лишь сессии с
  терминалом, но и из журнала sshd: ansible, CI и scp ходят без терминала, и по lastlog их учетки
  выглядели бы заброшенными. Учетка с доступом (ключи или пароль при входе по паролю), в которую не
  входили 90 дней, - пункт в "Требует действий". Судим, только если журнал покрывает этот срок,
  либо две недели журнала без входов, а по терминалу последний раз входили больше года назад: так
  находятся учетки ушедших людей с паролем и sudo без пароля. Слабые ключи - тоже пункт. Нужная
  учетка глушится кнопкой "нужна".
- Алерт "Доступ: второй root или пустой пароль": вторая учетка с uid 0 или учетка с shell и пустым
  паролем.
- Helper'ы 0.5 и 0.3 раскатываются тем же плейбуком:
  `ansible-playbook playbooks/kervax_helpers.yml -l kervax_outdated`.

### Changed
- Срок регистрации домена: напоминания за 30, 7 и 1 день вместо 7 и 1 (миграция меняет только
  мониторы со старыми порогами по умолчанию). На продление бывает нужна оплата и согласование,
  неделя - поздно.
- Напоминание о сроке домена теперь одно на домен, а не на каждый монитор: на одном домене висит
  десяток мониторов, и сообщений было столько же. В тексте - домен и сколько на нем мониторов.

### Fixed
- Срок домена не определялся у зон без RDAP (.io, .me, .gg, .ws, .kg, .am): у 19 мониторов он был
  "нет данных RDAP". Теперь в таких случаях и когда RDAP зоны не отвечает панель спрашивает WHOIS
  регистратуры по ссылке IANA и разбирает дату из ответа (у .gg - ежегодный срок оплаты).
  Мониторы на IP-адресах срок домена больше не ищут.

## [1.4.151] - 2026-10-13

### Fixed
- Алерт про перебор паролей SSH давал отбой, хотя подбирали дальше. На одной ноде SSH проброшен
  с другого адреса и номера порта (NAT 203.0.113.7:2224 -> нода:2221), а по внешнему адресу
  ноды отвечает соседний сервер. Проверка портов судить о такой ноде не может, и с 1.4.146 SSH
  считался "не проверенным", поэтому алерт гас, а перебор (больше тысячи попыток в час) шел еще 7
  часов. Теперь перебор с внешних адресов сам доказывает, что SSH виден из интернета: алерт,
  совет оставить вход по ключам и "открыт в интернет" в карточке работают и без проверки портов.
  Перебор из своей сети (частные адреса) доказательством не считается.

## [1.4.150] - 2026-10-13

### Added
- Контейнеры с ключами от хоста (агент 2.27, пункт в "Требует действий" и алерт "Docker:
  контейнер с ключами от хоста"). Взлом приложения в таком контейнере - root на сервере:
  privileged, опасные capabilities (SYS_ADMIN, SYS_MODULE, SYS_PTRACE, DAC_READ_SEARCH и
  подобные), docker-сокет (только на чтение не спасает: API тот же) или корень хоста, /etc,
  /root, /boot на запись. Агент 2.27 шлет privileged, capabilities и какие монтирования только
  на чтение, пути монтирований он шлет давно, поэтому docker-сокет виден и со старым агентом.
- Инструментам, которым это нужно по назначению, разрешено ровно нужное: прокси сокета,
  cadvisor, node-exporter, сборщики логов и метрик (promtail, alloy, vector, netdata),
  Portainer, watchtower, CI-раннеры, Coolify, VPN Amnezia, docker-in-docker. promtail с
  docker-сокетом - норма, promtail в privileged - уже пункт. Сокет у внешних прокси (traefik,
  caddy-docker-proxy) и дальше флагает алерт про внешний прокси, здесь он не повторяется.
- В разделе Docker у хоста видно, у какого контейнера какие ключи и как это поправить. Если так
  задумано, кнопка "по назначению" убирает контейнер из пункта и алерта, вернуть можно там же.
- Агент обновляется из панели (OTA): карточка сервера или "Обновить все".

## [1.4.149] - 2026-10-13

### Added
- Алерт "Сервер: пропал порт". Упавший юнит и упавший контейнер видно и так, а скрипт под nohup,
  в screen или под supervisor умирает молча: процесса нет, порт никто не слушает. Панель ведет
  историю слушающих TCP-портов, которые агент шлет и так, и предупреждает, если порт слушался
  неделю и больше, а теперь его нет дольше 15 минут. Отсчет идет от первого отчета без порта,
  поэтому после перезагрузки, пока сервисы стартуют, алерта нет. Динамические порты (32768 и
  выше) и опубликованные порты контейнеров (docker-proxy, kube-proxy) не считаются, за ними
  смотрят проверки Docker и Kubernetes. Порт глушится точечно, а через неделю после пропажи
  панель забывает его сама. Агент и helper'ы не меняются.
- Алерт "Диск тормозит": задержка ввода-вывода самого медленного диска 100 мс и выше держится
  дольше выдержки алерта - предупреждение, 500 мс и выше - проблема. За неделю истории парка
  такая задержка не держалась нигде даже 5 минут, поэтому шума от порога нет. Сбои счетчика
  (минуты задержки на NVMe) и виртуальные устройства (loop, zram, ram) не в счет. Строка в
  "Что сломано" ведет к графику задержки в карточке сервера.

## [1.4.148] - 2026-10-13

### Fixed
- Агент не ставился на Ubuntu 20.04: установщик скачивал его с ключом curl --retry-all-errors,
  который появился только в curl 7.71, а там стоит 7.68. curl отказывался запускаться, и
  установщик писал "панель недоступна с этого сервера", хотя дело было не в фаерволе. Теперь
  ключ добавляется, только если curl его знает.

## [1.4.147] - 2026-10-13

### Added
- Сертификаты, которые отдает nginx (helper webserver-setup 0.24). Раз в 15 минут helper берет
  пути ssl_certificate из конфигов nginx на хосте и в nginx-контейнерах и читает срок каждого
  сертификата, а заодно смотрит, кто продлевает Let's Encrypt: таймер certbot, строка в cron или
  никто. С ноды уходят только дата, имена в сертификате и путь к файлу.
- Алерт "Веб-сервер: сертификат истекает": две недели и меньше - предупреждение, три дня и
  меньше или уже истек - проблема. Публичные сайты и так проверяют мониторы, а сайты за белым
  списком и внутренние - нет, про их сертификат узнавали по ругани браузеров. Если продление
  certbot не настроено или certbot.service упал, это сказано в тексте. Строка в "Что сломано"
  ведет в "Сервисы", срок виден в карточке nginx.
- Helper 0.24 раскатывается тем же плейбуком:
  `ansible-playbook playbooks/kervax_helpers.yml -l kervax_outdated`.

## [1.4.146] - 2026-10-13

### Added
- Проверка портов убеждается, что смотрит на ту самую ноду. У открытого порта SSH панель читает
  баннер снаружи и сравнивает версию OpenSSH с версией sshd ноды (helper changes-setup 0.4).
  Не совпали - по внешнему адресу отвечает другой сервер: на одной ноде он вел на соседний
  CentOS 7, и "SSH открыт в интернет" было про чужой хост. По такому адресу панель больше не
  судит о портах и SSH, а в "Требует действий" появляется пункт поправить внешний адрес.
- SSH: откуда идет перебор (пять самых активных адресов - в блоке SSH и в тексте алерта) и
  входы за последние 10 минут. Вход по паролю с адреса, с которого этот пользователь раньше не
  входил, попадает в ленту изменений и дает алерт "Сервер: изменился доступ": так выглядит
  подобранный пароль. Входы по ключу запоминаются молча, первый снимок - точка отсчета.

### Changed
- "Мешает VACUUM" - только про транзакцию, которая держит снимок (helper dbstat-setup 0.6).
  Простаивающая транзакция без снимка держит лишь свои блокировки: на одной ноде самой старой
  была такая (advisory lock), а VACUUM держала соседняя после SELECT - теперь видны обе, каждая
  со своим текстом.
- Helper'ы changes-setup 0.4 и dbstat-setup 0.6 раскатываются тем же плейбуком:
  `ansible-playbook playbooks/kervax_helpers.yml -l kervax_outdated`.

## [1.4.145] - 2026-10-13

### Fixed
- Проверка восстановления бэкапа (helper backup-setup 0.36) на нодах, где бэкап настроен до
  панели, подключала не тот файл. Имена файлов там означают другое: переменные бэкапа лежат в
  /etc/systemd-rest.conf, а /etc/systemd-resta.conf - скрипт уведомления с curl. Проверка
  подключала его через "." и выполняла: каждая попытка отправляла ложное "бэкап выполнен с
  ошибкой", а restic оставался без репозитория ("Please specify repository location"). Теперь
  файл переменных, пользователь и его домашний каталог берутся из юнита бэкапа (EnvironmentFile=,
  User=), а файл читается как данные: только строки KEY=VALUE для restic и хранилищ, ничего не
  выполняется.
- Еженедельная проверка восстановления не запускалась по cron: у cron PATH без /usr/sbin, runuser
  не находился, и проверка тихо выходила. Она шла только во время установки helper'а из
  плейбука. helper теперь сам задает полный PATH.
- Helper 0.36 раскатывается тем же плейбуком:
  `ansible-playbook playbooks/kervax_helpers.yml -l kervax_outdated`.

## [1.4.144] - 2026-10-12

### Fixed
- Раскатка helper'а роняла его запуск, шедший в ту же секунду: установщик переписывал скрипт на
  месте (cat >), а bash читает скрипт по ходу выполнения и продолжал с того же места уже в новом
  тексте - с середины строки. На одной ноде так упал сбор доменов веб-сервера, и пришел алерт
  "упал kervax-web-sites.service". Теперь все установщики пишут helper рядом и подменяют его
  через mv: идущий запуск дочитывает старый файл. То же для скрипта дампов перед бэкапом.
- dbstat-setup, webserver-setup и kubeexpiry-setup больше не ждут первого сбора при установке,
  он идет фоном: на ноде с десятками контейнеров он занимал минуты, и ansible бросал установку
  через 120 секунд.
- В тексте ошибки конфига nginx из контейнера срезаны время и pid строки лога: "[emerg] host not
  found in upstream ..." вместо "2026/10/12 20:00:37 [emerg] 56427#56427: ...".
- Контейнеры postgres-exporter подходят под шаблон образа "postgres", а psql в них нет: ошибку
  docker exec helper принимал за ответ базы, и в данных о здоровье баз появлялись пустые записи.
  Панель такие записи отбрасывает, а dbstat-setup теперь требует, чтобы версия начиналась с
  цифры (это же убирает такие контейнеры из инвентаря СУБД).

## [1.4.143] - 2026-10-12

### Added
- Проверка конфигов веб-серверов (helper webserver-setup 0.23). Раз в 15 минут helper гоняет
  nginx -t на хосте и в nginx-контейнерах, apachectl -t, caddy validate для Caddyfile и haproxy -c.
  Конфиг, который не проходит проверку, сейчас ничего не ломает - работает старый, - но
  следующий reload, перезапуск контейнера или перезагрузка ноды уронит сайты. С ноды уходит
  только первая строка ошибки (файл и строка, куда она указывает), конфиг - нет.
- Алерт-предупреждение "Веб-сервер: конфиг не проходит проверку", строка в "Что сломано" ведет
  в "Сервисы", ошибка видна в карточке веб-сервера. Контейнеры, где проверить нечем (нет nginx в
  образе, у caddy-docker-proxy нет Caddyfile), не судим.
- Helper 0.23 раскатывается тем же плейбуком:
  `ansible-playbook playbooks/kervax_helpers.yml -l kervax_outdated`.

## [1.4.142] - 2026-10-12

### Added
- Здоровье баз (helper dbstat-setup 0.5). База может отвечать, а реплика уже час не получает
  WAL, незакрытая транзакция держит блокировки и не дает VACUUM чистить, а возраст транзакций
  ползет к остановке на wraparound. Helper раз в 15 минут снимает у PostgreSQL и MySQL/MariaDB
  (на хосте и в Docker):
  - репликацию: роль, отставание реплики, идет ли поток WAL, стоит ли репликация MySQL и почему;
  - самую долгую активную транзакцию и самую долгую незакрытую (idle in transaction);
  - запросы, которые ждут блокировку;
  - у PostgreSQL - возраст транзакций (wraparound) и таблицы с миллионами мертвых строк в трех
    самых больших базах, которые давно не вакуумились.
  Тексты запросов с ноды не уходят: только имена баз, таблиц, приложений и числа.
- Алерт "СУБД: реплика, транзакции, VACUUM": реплика не получает WAL или репликация стоит,
  отставание больше получаса, транзакция идет больше 6 часов, возраст транзакций больше 1.5 млрд -
  проблема; отставание больше 5 минут, транзакция дольше часа, незакрытая дольше получаса,
  ожидание блокировки дольше 5 минут, возраст транзакций больше 1 млрд, таблица без VACUUM
  неделю - предупреждение. Строка в "Что сломано" ведет в "Сервисы", там у СУБД видна роль,
  отставание и найденные проблемы.
- Данные идут отдельным файлом через report.d, релиз агента не нужен. Helper 0.5 раскатывается
  тем же плейбуком: `ansible-playbook playbooks/kervax_helpers.yml -l kervax_outdated`.

## [1.4.141] - 2026-10-12

### Added
- SSH под присмотром (helper changes-setup 0.3). Helper снимает, как sshd пустит соединение из
  интернета: sshd -T для адреса из документационного диапазона, так что блок Match, открывающий
  пароли для офиса, не в счет. Еще он считает неудачные входы и входы по паролю за 10 минут и
  смотрит, работает ли fail2ban, sshguard или crowdsec.
- Судим только порт, который внешняя проверка видит открытым: SSH за белым списком с паролем -
  не дыра, и проверка с адреса самой панели тоже не в счет.
- Алерт "SSH: опасный вход": root входит по паролю на открытый порт - проблема; идет перебор
  паролей (30 и больше неудачных входов за 10 минут), вход по паролю включен, а fail2ban и
  подобного нет - предупреждение. Перебор при входе только по ключам - шум, алерта нет.
- "Требует действий": SSH пускает по паролю, а порт открыт в интернет - оставить вход по ключам.
- В разделе "Соединения" карточки - блок SSH: порт и открыт ли он снаружи, вход по паролю, root,
  защита от перебора, неудачные входы.
- Helper 0.3 раскатывается тем же плейбуком:
  `ansible-playbook playbooks/kervax_helpers.yml -l kervax_outdated`.

## [1.4.140] - 2026-10-12

### Added
- Алерт "Память: растет день за днем": у контейнера, пода или процесса минимум памяти за сутки
  растет 4 суток подряд. Как и прогноз диска, смотрим на дно, а не на текущее значение: пила
  сборщика мусора и всплески его не двигают, а утечка поднимает каждый день. Рост должен быть
  ровным и заметным (каждые сутки, всего на 20% и не меньше 100 МБ), поэтому прогрев кэша после
  старта, который быстро затухает, утечкой не считается. Базы с буферным пулом (MySQL, MariaDB,
  ClickHouse, MongoDB) не судим: они законно растут до своего лимита.
- Это предупреждение; проблема, если при таком росте свободной памяти хватит меньше чем на
  трое суток. Строка в "Что сломано" ведет в "Докер", "Кубер" или в раздел "Память" карточки,
  где новый блок "Растет память" показывает ряд суточных минимумов и рост в сутки. Процесс в
  контейнере виден и в топе процессов, а сказано о нем будет один раз - про контейнер.
- Данных от агента не нужно. История копится с момента выкатки, поэтому первые предупреждения
  появятся не раньше чем через пять суток.

## [1.4.139] - 2026-10-12

### Added
- Алерты "Docker: часто перезапускается" и "Kubernetes: под часто перезапускается": контейнер
  или под контроллера перезапустился 5 и больше раз за сутки. Быстрый цикл (3 перезапуска за
  15 минут) ловили и раньше, а медленный - нет: контейнер, который падает раз в час-другой,
  между падениями "работает", а сервис теряет соединения, очереди и кэш. Панель запоминает
  приросты счетчика перезапусков за сутки; контейнер, пересозданный при деплое, падением не
  считается, поды Job не в счет. Это предупреждение, строка в "Что сломано" ведет в "Докер" или
  на вкладку подов в "Кубере", отдельный контейнер или под можно заглушить.
- В "Докере" и "Кубере" рядом со счетчиком перезапусков за все время показано, сколько их было
  за сутки, желтым - когда это уже повод разобраться.
- Данных от агента для этого не нужно: счетчики он присылает давно. Перезапуски считаются с
  момента выкатки, первые предупреждения - не раньше, чем наберется пять.

## [1.4.138] - 2026-10-12

### Fixed
- Проверка восстановления бэкапа (helper backup-setup 0.35) не выполнялась на нодах, где бэкап
  настроен до панели и работает системным restic: она искала только копию панели в
  /usr/local/lib/.restic и выдавала "restic: No such file or directory", а панель показывала
  предупреждение "проверка восстановления не выполнилась". Теперь restic берется тот же, каким
  идет бэкап: копия панели, если она есть, иначе системный из PATH.
- Helper 0.35 раскатывается тем же плейбуком:
  `ansible-playbook playbooks/kervax_helpers.yml -l kervax_outdated`.

## [1.4.137] - 2026-10-12

### Added
- Служебные порты, открытые в интернет, теперь видно и по ним есть алерт: порты Kubernetes и сети
  подов (Kubernetes API, konnectivity, k0s API, метрики и проверки здоровья kube-proxy и
  kube-router, BGP), агенты Zabbix, экспортеры метрик. Сами по себе не дыра, но снаружи им
  делать нечего: в таблице желтые, с кнопкой "открыт намеренно", алерт - предупреждение.
  Опасное (базы, etcd, kubelet, Docker API, node_exporter) по-прежнему красное и проблема.
  Алерт переименован в "Сеть: открыто в интернет то, что должно быть закрыто".
- Закрытые снаружи порты видны сразу, списком под таблицей ("закрыто снаружи: 2380 etcd,
  10250 kubelet, ..."), а не по кнопке: понятно, что открыто, а что закрыто.
- Локацию можно завести только для проверки портов: галка "проверять через нее сайты" в
  локациях. Такая локация берется для проверки портов первой, а мониторы через нее не ходят -
  сайты, открытые лишь для сети панели, не дают ложных "недоступен из ...".

### Changed
- kube-proxy на порту из диапазона NodePort подписан как проверка здоровья балансировщика: это
  часть сервиса LoadBalancer, служебным он не считается.

## [1.4.136] - 2026-10-12

### Fixed
- Имена процессов в "Что открыто в интернет" появлялись только после следующей проверки портов,
  то есть до 6 часов после установки changes-setup 0.2: подпись строки запоминалась в момент
  проверки. Теперь подписи и опасность берутся из свежего отчета при показе, сохраненная
  проверка остается как была.
- Обрезанные ss имена процессов показываются полностью: konnectivity-se ->
  konnectivity-server, kube-controller -> kube-controller-manager.

## [1.4.135] - 2026-10-12

### Fixed
- "Что открыто в интернет" без локации-прокси врало. Панель проверяла порты со своего адреса, а
  файрвол ноды часто пускает панель по белому списку: на одной ноде красными стояли etcd,
  kubelet и node_exporter, а со стороннего сервера у нее были открыты только NodePort'ы. Теперь
  проверка с самой панели подписана "открыт для панели", без красного, кнопок и алертов, и
  объясняет, что для честной проверки нужна локация-прокси в другой сети. Горевший алерт уходит
  с этим же объяснением, а не с "опасных сервисов больше нет".

### Changed
- Таблицу открытых портов можно читать без подсказки: заголовки колонок (порт, что слушает,
  снаружи), строка о том, что значит красное, адрес в строке только если у ноды открыто на
  разных адресах по-разному, а адреса, где ничего не открыто, названы отдельно.
- Вместо "процесс пользователя root" - имя процесса: его присылает helper changes-setup 0.2
  (ss -ltnp, агент без root владельца сокета не видит). По имени процесса узнается и сервис:
  sshd на нестандартном порту - SSH, dockerd на TCP - Docker API.
- Служебные порты Kubernetes названы: BGP сети подов, konnectivity, k0s API, метрики и проверка
  здоровья kube-proxy и kube-router, kube-controller-manager, kube-scheduler.
- На телефоне кнопка "открыт намеренно" уходит под описание, а не сжимается в столбик.
- Helper changes-setup 0.2 раскатывается тем же плейбуком:
  `ansible-playbook playbooks/kervax_helpers.yml -l kervax_outdated`.

## [1.4.134] - 2026-10-11

### Added
- Проверка восстановления бэкапа (helper backup-setup 0.34). Раз в неделю после успешного
  бэкапа helper восстанавливает из последнего снапшота восемь файлов, которые с тех пор не
  менялись, и сверяет их sha256 с диском, а у каждого движка с дампами читает из снапшота свежий
  дамп: его первые мегабайты должны распаковаться в дамп этого движка. Тянется немного: мелкие
  файлы и начало дампов. restic запускается от пользователя бэкапа с его кэшем. Бэкап, который
  каждую ночь "успешен", но не восстанавливается, другие проверки не видят.
- Алерт "Бэкап: проверка восстановления": файл из снапшота не совпал с диском или дамп не
  читается - проблема; проверка не выполнилась (репозиторий недоступен) или не шла больше 10 дней
  - предупреждение. Строка в "Что сломано" ведет в "Бэкапы", итог проверки виден в карточке
  клиента строкой "Восстановление".
- Проверяются бэкапы, которыми управляет панель. Helper 0.34 раскатывается тем же плейбуком:
  `ansible-playbook playbooks/kervax_helpers.yml -l kervax_outdated`.

## [1.4.133] - 2026-10-11

### Added
- Изменения на сервере. Новый helper changes-setup раз в 10 минут снимает, кто может войти и
  что запускается по расписанию: отпечатки SSH-ключей всех пользователей (с учетом
  AuthorizedKeysFile из sshd), пользователей с shell и всех с uid 0, состав групп sudo, wheel и
  admin, хэши sudoers и кронов, включенные сервисы и таймеры. С ноды уходят только отпечатки,
  имена и хэши: ни ключей, ни содержимого кронов и sudoers. Helper ничего не меняет.
- Блок "Изменения на сервере" в карточке, раздел "Процессы": лента за три месяца, что и когда
  поменялось между снимками.
- Алерт "Сервер: изменился доступ": новый SSH-ключ, новый пользователь с shell, uid 0 у
  существующего, кто-то добавлен в sudo, добавлен или изменен файл sudoers. Строка в "Что
  сломано" держится сутки, кнопка "это мы, все в порядке" в карточке её убирает. Кроны и юниты
  меняют деплои и пакеты постоянно, они идут только в ленту. Первый снимок - точка отсчета.
- Пока helper не поставлен, нода просит его в "Требует действий". Ставится тем же плейбуком:
  `ansible-playbook playbooks/kervax_helpers.yml -l kervax_outdated`.

## [1.4.132] - 2026-10-11

### Added
- Обновления и поддержка ОС в "Требует действий" и в блоке "Обновления ОС" в начале карточки
  сервера. Панель подсказывает, когда:
  - кончилась или через полгода кончится поддержка дистрибутива (Ubuntu, Debian, CentOS,
    AlmaLinux, Rocky, RHEL). У Ubuntu LTS после обычной поддержки обновления безопасности идут
    только по подписке Ubuntu Pro, у Debian срок указан вместе с LTS;
  - перезагрузку после обновления откладывают дольше недели (видно, какие пакеты её просят),
    или в /boot лежит ядро новее работающего;
  - есть неустановленные обновления безопасности, а автообновления выключены, не установлены
    или не запускались три дня;
  - список пакетов не обновлялся две недели и нода просто не знает о новых обновлениях.
  Это не алерты: ничего не горит, но каждое со временем становится дырой. Одна строка на ноду,
  чтобы отложенные перезагрузки не превратили список в обои. Данные - агент 2.26.

## [1.4.131] - 2026-10-11

### Added
- Алерт "Kubernetes: нода не готова или под давлением". Раньше панель не алертила по нодам
  кластера вовсе: NotReady было видно только во вкладке "Ноды". Теперь NotReady, MemoryPressure,
  DiskPressure, PIDPressure и NetworkUnavailable дольше выдержки (перезагрузка ноды занимает
  минуты) дают проблему и строку в "Что сломано", которая открывает вкладку "Ноды".
- Алерт "Kubernetes: упал Job": разовый Job (миграция, задача не по расписанию) завершился
  ошибкой, например BackoffLimitExceeded. Сообщение на каждый новый провал, упавшее до первого
  знакомства не шлется пачкой. Строка в "Что сломано" держится сутки, список упавших за неделю -
  во вкладке "CronJob" карточки кластера.
- У пода, который не встает в расписание, видна причина от планировщика ("0/3 nodes are
  available: 3 Insufficient memory") и в алерте, и в списке подов.
- Во вкладке "Поды" отмечены поды без лимита памяти и без проб, сверху - сколько их. Это не
  авария и не алерт: под без лимита может съесть ноду, а зависший под без проб никто не
  перезапустит.
- Ноды под давлением подсвечены во вкладке "Ноды".

## [1.4.130] - 2026-10-11

### Added
- Алерт "Сеть: потери и ошибки". Проблема - conntrack выбрасывает новые соединения (таблица
  забита, клиенты получают отказ). Предупреждение - TCP теряет пакеты (10% сегментов и больше
  уходят повторно при заметном трафике), очередь accept переполняется (сервис не успевает
  принимать соединения), ошибки на интерфейсе или сотни дропов в секунду. Пара дропов в секунду
  бывает и у здоровой ноды, а мосты и туннели Docker и Kubernetes не считаются. Выдержка та же,
  что у CPU и RAM. TCP-счетчики шлет агент 2.26, ошибки интерфейсов агент шлет давно.
- Блок "Здоровье сети" в карточке сервера, раздел "Сеть": доля повторных отправок TCP,
  переполнения очереди accept, выброшенное conntrack и входящие с ошибкой. Строка в "Что
  сломано" ведет к нему, а если дело в интерфейсе - к графику ошибок и дропов.

### Changed
- В тесте внешней проверки портов пример адреса из сети CGNAT заменен на служебный 100.100.100.100.

## [1.4.129] - 2026-10-11

### Added
- Алерт "Сервер задыхается" по данным агента 2.26. Срабатывает, когда процессы ждут память или
  диск (PSI из /proc/pressure, среднее за минуту), когда пять и больше процессов зависли в
  ожидании диска или сети (D-state: подвисший NFS, умирающий диск) и когда заняты 80% файловых
  дескрипторов системы. Обычный процент CPU и RAM этого не видит: сервер может стоять на свопе
  или на диске при 60% памяти. Выдержка та же, что у CPU и RAM (15 минут по умолчанию), поэтому
  короткий ночной бэкап не алертит. В тексте сразу причина: кто ест память или какой диск занят
  и с какой задержкой.
- Блок "Давление на ресурсы" в карточке сервера, раздел "Процессы": PSI по CPU, памяти и диску за
  10 секунд и за минуту, процессы в D-state и файловые дескрипторы. Строка в "Что сломано" ведет
  прямо в него.

## [1.4.128] - 2026-10-11

### Added
- Что открыто в интернет. Раз в 6 часов панель стучится снаружи ко всем портам, которые слушает
  нода (по данным агента 2.26): что видно из интернета, что закрыто, а что за файрволом. Смотрит
  через включенную локацию-прокси, socks5 предпочтительнее (HTTP-прокси часто пускают только на
  443). Без локации - сама панель, но с её адреса часто разрешено больше, чем остальному миру, и
  это видно в карточке. Проверяются публичные адреса ноды, а у облачной ВМ за NAT - и сервисы на
  её внутреннем адресе. В карточке сервера, раздел "Соединения": порт, что за ним (контейнер,
  сервис кластера или пользователь процесса), состояние и кнопка "проверить сейчас".
- Алерт "Сеть: опасный сервис открыт в интернет": база (PostgreSQL, MySQL, Redis, MongoDB,
  ClickHouse), очередь, Docker API, etcd, kubelet, экспортер метрик и подобное доступно снаружи.
  Опасность определяется по порту, образу контейнера и владельцу сокета: Postgres на
  нестандартном порту тоже найдется. SSH и веб на своих портах опасными не считаются.
- Алерт "Сеть: в интернет открылся новый порт": порт, который за последний месяц ни разу не был
  открыт снаружи. Первая проверка задает точку отсчета, сбой прокси на одной проверке не выдает
  все порты за новые. Строка в "Что сломано" держится сутки.
- Порт, открытый намеренно, отмечается кнопкой в карточке: по нему не будет ни алерта, ни строки
  на главной, отметка видна в списке заглушенного.

### Added
- Агент 2.26 собирает данные для новых проверок, все без root:
  - слушающие порты (адрес привязки и владелец сокета, у Docker - контейнер за опубликованным
    портом) и публичные адреса ноды, IPv4 и IPv6;
  - давление на CPU, память и диск из /proc/pressure, процессы, зависшие на диске (D-state),
    занятые файловые дескрипторы;
  - TCP-ретрансмиты, переполнения очереди accept и дропы conntrack;
  - обновления ОС: нужна ли перезагрузка и с каких пор, сколько обновлений и сколько из них
    безопасности, работают ли автообновления, есть ли в /boot ядро новее работающего;
  - в Kubernetes: состояние нод (MemoryPressure, DiskPressure, PIDPressure), поды без лимитов
    памяти и без проб, почему под не встает в расписание, упавшие Job и сервисы NodePort.

  Порты и адреса агент читает раз в 5 минут, обновления ОС - раз в час. Панель уже сохраняет эти
  данные, проверки на их основе выйдут следующими версиями. Обновление агента - кнопкой в
  "Серверах": сначала одну ноду, потом все.

## [1.4.126] - 2026-10-11

### Added
- Обычные CronJob кластера (алерт "Kubernetes: CronJob не отрабатывает"). Раньше панель следила
  только за CronJob, которые снимают дампы СУБД, а упавшее задание по расписанию (обновление
  базы GeoIP, отчет, очистка) молчало, пока кто-то не замечал последствия. Теперь задание, у
  которого не удался последний прогон или нет успешного дольше двух интервалов расписания, дает
  предупреждение и строку в "Что сломано". Приостановленный обычный крон - чье-то решение, не
  поломка (у дампа "приостановлен" по-прежнему проблема). Агент уже отдает все CronJob, обновлять
  ничего не нужно.
- Вкладка "CronJob" в карточке кластера: расписание, последний запуск, последний успешный прогон
  и причина, если что-то не так. Ссылка из алерта и из "Что сломано" открывает её сразу.

## [1.4.125] - 2026-10-11

### Added
- Юниты systemd в цикле перезапусков (helper units-setup 0.2, алерт "Systemd: юнит в цикле
  перезапусков"). Сервис, который systemd перезапускает сам (Restart=), может падать каждые
  несколько секунд и никогда не становиться failed, и список упавших юнитов его не видел. Helper
  теперь отдает счетчик перезапусков всех сервисов и последние строки лога у недавно
  стартовавших, а панель считает прирост: три прироста за 15 минут - алерт и строка в "Что
  сломано", 15 минут без перезапусков - отбой. В карточке сервера, в разделе "Процессы", - блок с
  причиной из лога и кнопкой "не алертить по этому юниту". Без нового helper'а ничего не меняется;
  он раскатывается плейбуком kervax_helpers.yml, ноды со старой версией панель показывает в
  "Требует действий".

### Fixed
- Ссылка на блок в карточке сервера (упавшие юниты, поломки дисков, процессы в пустом цикле)
  теперь знает его раздел: раздел подсвечивается в меню и раскрывается, если свернут. Если
  графики догружаются и сдвигают блок вниз, прокрутка повторяется, пока человек сам не крутил
  страницу.

## [1.4.124] - 2026-10-09

### Fixed
- Подсказка "похоже на сбой у провайдера" в алерте DNS срабатывает и тогда, когда резолверы
  отвечают из кэша мгновенно, а не резолвятся только новые имена. Так было вечером 08.10 у
  Hetzner: тормозило у четырех нод, а алерты по backup-b и app-b-dev ушли без
  подсказки. Свой резолвер ноды (127.0.0.1) и DNS меша (100.100.100.100) у каждой ноды свои, по
  ним ноды больше не сравниваются.

## [1.4.123] - 2026-10-09

### Added
- В "Что сломано" на главной видно все, о чем шлют алерты. Раньше сдвиг часов был виден только
  в карточке сервера, а DNS - только после 10 минут выдержки. Теперь на главной и часы (с 5 с), и
  DNS (сразу предупреждением, проблемой - после выдержки алерта; отдельно резолвер, который
  молчит дольше 10 минут, пока соседние отвечают), и коннекты СУБД, ошибки 5xx, переполненные
  очереди RabbitMQ, сроки Kubernetes и Flux, дампы СУБД и дамп-CronJob'ы, не прошедшие проверки
  репозиториев. Строка ведет туда, где это чинится: сроки и Flux - в кластер на нужную вкладку,
  очереди и коннекты - в "Сервисы", дампы и проверки - в окно бэкапа. Сломанный Flux и дамп
  видны после выдержки алерта: на выкате зависимые сборки минутами не готовы, а на стыке
  прогонов бывает тик без свежего дампа. Счетчики карточек "Кубер" и "Бэкапы" их тоже считают.

### Fixed
- Сдвиг часов больше не путается с дорогой отчета. Агент шлет каждый отчет новым соединением и
  перед ним резолвит имя панели: когда резолверы Hetzner тормозили, у нод с точными часами
  набегал такой же "сдвиг" в 4-6 с, и карточка советовала синхронизировать время. Дорога только
  прибавляет, поэтому сдвиг теперь - минимум за 5 минут.
- В окне бэкап-сервера репозиторий с не прошедшей проверкой считается проблемным: было "все ок"
  рядом с красной "проверка не прошла".
- Совет при тормозящем DNS в карточке сервера зависит от того, как нода ходит в DNS: для
  systemd-resolved - публичные резолверы в /etc/systemd/resolved.conf.d/, для resolv.conf -
  поставить их первыми, для своего резолвера - проверить его.

## [1.4.122] - 2026-10-09

### Fixed
- Быстрый ответ ошибкой на несуществующее имя больше не считается поломкой DNS. На
  corp-ai-dev systemd-resolved спрашивает и корпоративный резолвер, и DNS меша
  100.100.100.100: первый честно отвечает NXDOMAIN, второй ошибкой, и resolved отдает SERVFAIL,
  хотя настоящие имена резолвятся за 10-14 мс. Замер имени не из кэша как раз спрашивает
  несуществующее имя, и пришел ложный алерт. Поломка - ответа нет совсем или он дольше 3 с. В
  подсказке у DNS в карточке сервера теперь видна сама ошибка (servfail).

## [1.4.121] - 2026-10-09

### Fixed
- Резолв имени не из кэша считается медленным с 3 секунд, а не с 1,5. Такое имя резолвер ищет у
  авторитетных серверов домена панели, и с нод в Hetzner новые имена example.com и example.org
  резолвятся 0,5-1,5 с и в обычный день: у backup-a первые же замеры дали 1532 мс, и
  через 10 минут пришел бы ложный алерт. Поломка - 3 с и больше, при сбое Hetzner было 5 с.
  Порог для прямых запросов к резолверам прежний, 1,5 с: их ответы из кэша должны быть
  мгновенными.

## [1.4.120] - 2026-10-08

### Added
- DNS ноды (агент 2.25, алерт "DNS на ноде"). Повод - сбой рекурсивных DNS Hetzner 08.10: имена
  резолвились по 5 секунд, у stats-dev не скачивались образы подов, а панель об этом не
  знала. Агент фоном раз в минуту спрашивает каждый резолвер ноды напрямую (за заглушкой
  systemd-resolved берет её настоящие резолверы, только IPv4) и раз в 5 минут делает системный
  резолв случайного имени под доменом панели: его нет ни в одном кэше, это то, что почувствуют
  программы. В шапке карточки сервера видно время ответа каждого резолвера. Если имя не из кэша
  резолвится дольше 1,5 с или не резолвится, или тормозят все резолверы разом, и так держится 10
  минут, приходит алерт и строка в "Что сломано" с причиной и подсказкой, что делать. Если те же
  резолверы тормозят сразу у нескольких нод, в алерте об этом сказано: похоже на сбой у
  провайдера. Нужен агент 2.25 (OTA из панели), без него ничего не меняется.

## [1.4.119] - 2026-10-08

### Fixed
- Чистка, которая наткнулась на идущий бэкап, больше не считается упавшей (helper
  backupserver-setup 0.31). Бэкап большого репозитория держит лок сутки и дольше: app-d
  (5,4 ТиБ) бэкапится с вечера субботы до понедельника, и суточная чистка в это время ждала лок
  20 минут и падала, а с 1.4.118 два таких дня подряд дали бы алерт "чистка падает". Теперь
  прогон пишет в лог BUSY и считается выполненным, чистит следующий, а недельная проверка ждет
  прогона, которому репозиторий достался.

## [1.4.118] - 2026-10-08

### Added
- Неработающая чистка репозитория видна сразу (алерт "Бэкап-сервер: чистка не работает",
  helper backupserver-setup 0.30). Раньше итог чистки панель не смотрела вовсе, он был только
  в подсказке: репозиторий, чей prune-скрипт не открывает его (не тот пароль в env), не
  ротировался и не проверялся неделями, а алерт о встающей ротации сказал бы об этом через
  несколько дней и не о причине. Так backup-e на backup-c каждую ночь падал с "repo not
  accessible". Теперь в карточке репозитория и на главной видно, что чистка не работает и
  почему: не открывает репозиторий (с ответом restic, например "wrong password or no key
  found", helper 0.30 пишет его в лог), падает, пропущена из-за пустой политики или не
  запускается дольше трех суток. Не открывает или не запускается - алерт сразу, просто упала -
  если не прошла и следующая, разовый сбой лока проходит сам. Заглушенные и архив не алертят,
  у архива это видно в его строке.

### Changed
- Текст алерта "клиент без агента" больше не говорит про 3 дня: с 1.4.116 опоздавший бэкап
  такого клиента панель видит по ритму, ежедневный через 30 часов.

## [1.4.117] - 2026-10-08

### Fixed
- Чистка репозитория больше не запускается второй раз из crontab root (helper
  backupserver-setup 0.29). Ансибл-роль, которой раньше подключали клиентов, ставила туда свою
  строку чистки (час бэкапа + 21), а helper держит расписание в `/etc/cron.d`, в 12 часах от
  бэкапа клиента. Один и тот же скрипт шел дважды в сутки, и вторая чистка могла попасть на
  бэкап: таких строк на серверах бэкапов было 40 (backup-b 7, backup-c 5, backup-a 7,
  backup-d 21). При установке helper комментирует их и строки на prune-скрипты, которых уже нет
  (db-zfs1 на backup-a). Трогает только строку, где вся команда - сам скрипт с
  перенаправлением вывода, остальное в crontab остается как есть, копия лежит в
  `/root/crontab.kervax-bak-*`.
- Минута чистки считается от имени репозитория, а не случайно. Случайная менялась при каждом
  обновлении helper'а, и обновление в тот же час могло перенести чистку на уже прошедшую
  минуту: vpn-c за ночь двух обновлений так и не почистился.

## [1.4.116] - 2026-10-08

### Added
- Ритм бэкапов у каждого репозитория сервера бэкапов (helper backupserver-setup 0.28). Helper
  отдает времена последних снапшотов, панель по свежим интервалам видит, как часто клиент
  бэкапится, и пишет в карточке "раз в сутки, следующий к 13:00". Клиент без агента в панели
  считается опоздавшим через интервал и еще четверть его: ежедневный бэкап через 30 часов, а не
  через 3 дня, как раньше. У клиента с агентом порог не короче 3 дней, сломанный бэкап раньше
  заметит сам агент, а недельный бэкап больше не устаревает через 3 дня. Ритм берется только из
  самых свежих интервалов, глубже снапшоты проредила политика хранения. Когда ритм не ясен
  (мало снапшотов, ручной бэкап посреди дня, редкие неровные бэкапы, как у app-d),
  порог прежний, 3 дня. Новый проблемный репозиторий приходит алертом сразу, а не с суточным
  напоминанием про уже известные.
- Недельная проверка целостности читает и данные (helper 0.28). Раньше `restic check` смотрел
  только структуру и индекс, а испорченный пак всплыл бы только при восстановлении. Теперь
  каждую неделю читается следующая часть данных: репозиторий до 400 ГиБ прочитывается целиком
  за 8 недель, у больших часть ограничена примерно 50 ГиБ, потому что проверка держит
  эксклюзивный лок и бэкап клиента в это время ждет. В карточке видно, какая часть прочитана.
- Архив репозиториев. Сервера больше нет, бэкапить больше не нужно, разовый бэкап, проект
  заморожен: репозиторий убирается в архив с пометкой зачем. Он хранится как есть (чистка по
  политике у репозитория без новых снапшотов ничего не удаляет), не устаревает, не считается
  проблемой и не попадает в массовую зачистку, а проверка целостности по нему идет. Архив
  отдельным разделом внизу окна сервера бэкапов, из него можно вернуть.
- Старые группы снапшотов в карточке репозитория (helper 0.28): хост, сколько снапшотов, с
  какого по какое число. Такую группу (переименованный хост, сервер, которого нет) политика
  хранит вечно. Её можно убрать в архив или удалить командой на сервере
  `kervax-backupserver-helper forget-group <репозиторий> <хост>`: без `--apply` она только
  показывает, что удалится, а группу, в которую бэкапились последнюю неделю, удалять
  отказывается. Алерт о встающей ротации называет старую группу прямо.

## [1.4.115] - 2026-10-08

### Fixed
- Бэкап, который стартует во время серверной чистки репозитория, ждет её до 2 часов, а не падает
  (helper backup-setup 0.33). prune держит эксклюзивный лок, и restic без `--retry-lock` сразу
  выходит с ошибкой "repository is already locked". Флаг ставится сразу после слова `backup` и
  только если restic на ноде его знает (с 0.16), старый restic запускается как раньше. Скрипты
  бэкапа, сделанные раньше helper'ом или ansible-ролью, правятся один раз при обновлении helper'а,
  рядом остается копия `.kervax-pre-retry.bak`. В шаблоне ansible-роли restic-backup то же самое.

### Added
- Обновление restic самого сервера бэкапов (helper backupserver-setup 0.27):
  `kervax-backupserver-helper restic-update`, его же запускает установка helper'а. Обновляются
  только те restic, что старше 0.19.1: тот, что получат новые prune-скрипты, и те, с которыми
  созданы существующие. Бинарь качается с github и сверяется с sha256, зашитым в helper, как у
  клиентов. Сейчас на backup-b и backup-c restic 0.14.0, на backup-a 0.16.5.
  restic из пакета ставится на hold, чтобы apt не вернул старую версию. Версия restic видна в
  окне сервера бэкапов, старая выносится в "Требует действий" с командой обновления, для ansible
  это группа `kervax_restic_old`.

## [1.4.114] - 2026-10-07

### Fixed
- Чистка репозитория запускается через 12 часов после того, как его клиент обычно бэкапится
  (helper backupserver-setup 0.26). prune держит эксклюзивный лок, и бэкап клиента, который
  стартует в это время, падает: ни наш клиентский скрипт, ни ansible-роль лок не ждут. Час
  бэкапа helper берет по времени файлов снапшотов (снапшот пишется в конце бэкапа). Старый общий
  скрипт чистил в 16:30, вдали от ночных бэкапов, а после переноса часть чисток встала прямо на
  бэкап: у corp-youtrack бэкап заканчивается около 07:00, а чистка стояла на 06:29.
  Репозиторий без снапшотов по-прежнему чистится ночью, с 02:00 до 08:00. Перенесенные сегодня
  репозитории переставлены сразу, остальные получат новое время при обновлении helper'а
  (`ansible-playbook playbooks/kervax_helpers.yml -l kervax_outdated`).

## [1.4.113] - 2026-10-07

### Added
- Перенос репозиториев со старого общего скрипта чистки на свои prune-скрипты (helper
  backupserver-setup 0.25): `kervax-backupserver-helper adopt-legacy` на бэкап-сервере. Старый
  скрипт чистит все репозитории одной задачей cron без restic unlock (висячий лок остановил
  чистку app-a на 23 дня), без метрик и с группировкой по хосту и путям, при которой
  группа, переставшая бэкапиться, хранится вечно. Перенесенный репозиторий получает такой же
  prune-скрипт, как создает панель: та же политика, тот же пароль (helper берет его из блока
  репозитория на самом сервере и нигде не показывает), чистка ночью. Блок в старом скрипте
  комментируется, рядом остается копия файла; блоки удаленных репозиториев и тех, что уже
  чистит свой скрипт, комментируются тоже. Без `--apply` это пробный прогон: что forget
  удаляет сейчас и что удалит с новой группировкой.
- Недельная проверка целостности в наших prune-скриптах: restic check (структура и индекс, без
  чтения данных). Старый скрипт проверял каждый день, и переезд не должен эту проверку терять.
  Первая проверка каждого репозитория разнесена по дням недели, чтобы обновление helper'а не
  проверяло все за одну ночь; занятый бэкапом репозиторий проверяется в следующий раз. У
  репозитория в окне бэкап-сервера видно "проверка: N назад", при ошибке приходит алерт
  "Бэкап-сервер: проверка репозитория не прошла".
- Кнопка "История алертов" (🔔) в карточке сервера: история сразу с фильтром по этому серверу.

Перенос и проверка появятся после обновления helper'а:
`ansible-playbook playbooks/kervax_helpers.yml -l kervax_outdated`.

## [1.4.112] - 2026-10-07

### Added
- Клиенты бэкап-серверов без агента. На наших бэкап-серверах большинство репозиториев от
  нод, которых нет в панели, и если их бэкап сломается, панель узнает только через 3 дня,
  когда репозиторий устареет. Так прошли 23 дня у app-a. В окне бэкап-сервера у таких
  репозиториев пометка "нет в панели", в шапке счетчик "без агента в панели: N", по клику на
  него список сужается до них. Клиента ищут среди нод панели по имени, hostname и имени
  машины из отчета агента; заглушенные и давно не бэкапившиеся не в счет.
- Алерт "Бэкап-сервер: клиент без агента", когда на сервер начинает писать новая нода, которой
  нет в панели. Те, что уже писали, когда проверка появилась, запоминаются молча.
- Блоки старого общего скрипта на удаленные репозитории (helper backupserver-setup 0.24). На
  backup-a 8 из 15: скрипт каждый день проверяет их и шлет по каждому ошибку в Telegram,
  и в этом шуме утонула настоящая ошибка app-a. Окно бэкап-сервера показывает их
  списком с советом убрать.

### Changed
- "Что сломано" на главной говорит про бэкап-серверы конкретно: "залочен больше суток, чистка
  не идет" с репозиториями и сроком и "старые снапшоты не вычищаются" по тем же правилам, что
  и алерты. Раньше там был только общий счетчик "репозиториев с проблемой".

### Fixed
- Учетке с нарезкой по группам ноды кластеров без агента сверялись не со всеми серверами
  панели: список всех серверов обходился несколько раз, а результат запроса отдается только
  один раз.

Новые данные о старом скрипте появятся после обновления helper'а:
`ansible-playbook playbooks/kervax_helpers.yml -l kervax_outdated`.

## [1.4.111] - 2026-10-07

### Added
- История алертов: меню (шестеренка), "История алертов". Каждый доставленный алерт и отбой с
  временем, видом и сервером или монитором, текст как в Telegram. Сверху сводка за выбранный
  период: какие виды и какие серверы срабатывали чаще всего. Клик по строке сводки или по
  серверу в списке сужает список, есть поиск по тексту и выбор "только срабатывания" или
  "только отбои". Раньше нельзя было проверить, приходил ли алерт про лок app-a за те
  23 дня, и нечем было посчитать, что шумит больше всего.
- Пишется только доставленное: что не ушло, повторится на следующем тике и запишется тогда.
  Учетка видит в истории то же, что получает персонально: свои разделы и группы. История
  хранится полгода, отдельно от хранения метрик.

## [1.4.110] - 2026-10-07

### Changed
- Упавший репозиторий чартов больше не шлет "доставка встала" с огнем. 07.10 HelmRepository
  cert-manager на двух РФ-нодах перестал обновляться, а cert-manager при этом работал на
  закешированном чарте. Если упали только HelmRepository, а все сборки и релизы в Ready, теперь
  приходит предупреждение "Flux: репозиторий чартов недоступен": развернутое работает, не
  придут только новые версии чартов. Упавший GitRepository или релиз по-прежнему алертит как
  "доставка встала": изменения из Git перестают доходить.
- Подсказка в алерте Flux берется и из текста ошибки, когда reason общий ("Failed"): адреса
  Cloudflare 8.6.112.x и 8.47.69.x, которые недоступны из РФ (перевести источник на OCI),
  имя не резолвится (DNS), отказ в доступе (токен), TLS-сертификат, источник не отвечает с ноды.

## [1.4.109] - 2026-10-07

### Fixed
- Алерт "Веб: пошли ошибки 5xx" больше не срабатывает на ответы сканерам. На stand-a сканер
  под видом Googlebot и GPTBot пробовал прочитать /@fs/.env, /@fs/root/.env и соседей через
  dev-сервер Vite, приложение отвечало 500 вместо 404, и 22 таких ответа при 30 тыс. запросов
  (0.07%) дали алерт, хотя сайт работал. Теперь минута, где все пути с 5xx - пробы сканера,
  в алерт не входит: служебные файлы с точкой в начале (/.env, /.git/config,
  /.aws/credentials, кроме /.well-known/), /@fs/, выход за корень сайта, /vendor/phpunit/,
  /etc/passwd. Если среди пяти самых частых путей с ошибками есть хоть один настоящий, минута
  считается целиком, как раньше. Порог 0.05% не менялся.

## [1.4.108] - 2026-10-07

### Fixed
- Ложный алерт "ротация встала" у клиента, который бэкапится редко. С helper'ом 0.23 возраст
  старейшего снапшота стал виден и у репозиториев старого общего скрипта, и на backup-a
  сработал app-d: 7 снапшотов за 15 месяцев, старейшему 458 дней при допустимых 231.
  Но keep-daily считает дни, в которые были бэкапы, а не календарные, и все семь снапшотов
  политика держит законно. Теперь возраст проверяется, только когда снапшотов больше, чем
  политика вообще может оставить.
- Если чистка при этом идет, а пережившие политику снапшоты остаются, алерт и подсказка у
  репозитория говорят, что это, похоже, старая группа: forget группирует по хосту и путям, и
  последние снапшоты группы, которая больше не бэкапится, restic хранит, пока их не удалить
  вручную. Так выглядят vpn-c и vpn-a на backup-b: группы, застывшие в
  2024 году, рядом с текущими.

## [1.4.107] - 2026-10-07

### Added
- Алерт "Бэкап-сервер: репозиторий залочен": висячий лок держится больше суток, чистка и restic
  check по репозиторию не идут. Раньше висячий лок был одной из причин общего алерта "репозитории
  требуют внимания" и терялся в нем без возраста и последствий: на backup-a чистка
  app-a так простояла 23 дня. Лок моложе суток алерта не дает, чистка и клиенты Kervax и
  ansible снимают такие локи сами перед работой. В списке репозиториев он виден серой плашкой
  "висячий лок N ч".
- Панель знает, кто чистит каждый репозиторий бэкап-сервера: свой prune-скрипт, старый общий
  скрипт /etc/systemd-rest.conf или никто (helper backupserver-setup 0.23). У репозиториев старого
  скрипта вместо "сервер не чистит" видно "чистит старый скрипт: 16:30", в шапке бэкап-сервера -
  его расписание и последний прогон. Если скрипт не запланирован ни в cron, ни в systemd, это
  видно красным.
- Ротация проверяется и у репозиториев без метрик наших prune-скриптов: helper видит удаления по
  пропавшим файлам снапшотов. Снапшотов больше политики и трое суток ни одного удаления - алерт
  "ротация встала", как у своих скриптов. Возраст старейшего снапшота helper тоже отдает сам.

### Changed
- Возраст лока считается по самому старому висячему локу. Идущий рядом бэкап больше не прячет
  висячий лок, а ночное падение не выглядит каждое утро свежим локом.
- Алерт "репозитории требуют внимания" пишет причину у каждого: "нет config", "нет новых бэкапов
  5 дн".
- Команда "как снять лок" удаляет только висячие локи, старше 30 минут, как и restic unlock.
  Живой лок идущего бэкапа или чистки она не трогает. Раньше удалялись все лок-файлы, и перед
  командой приходилось проверять, что по репозиторию ничего не идет.
- Ротация не считается вставшей, если в репозиторий перестали приходить бэкапы: удалять нечего,
  про это алерт о репозиториях.
- Алерты о ротации и локах доставляются тем, у кого есть раздел "Бэкапы", как и алерт о
  репозиториях.

Новые данные появятся после обновления helper'а:
`ansible-playbook playbooks/kervax_helpers.yml -l kervax_outdated`.

## [1.4.106] - 2026-10-07

### Fixed
- Только что добавленный сервер первые минуты показывал в "Требует действий" пачку "helper ... не
  установлен - поставьте" и "Docker без доступа", а через пару минут они пропадали сами.
  Установщик запускает агента раньше, чем ставит helper'ы и прокси Docker, и первые отчеты
  приходили без них. Теперь первые 20 минут после первого отчета агента панель не требует
  отсутствующие helper'ы и доступ к Docker и Kubernetes. Устаревший helper видно сразу (установщик
  берет свежие у панели), а установщик, упавший на полпути, проявится после паузы.

## [1.4.105] - 2026-10-07

### Fixed
- Свежая нода с Docker показывала в "Требует действий" "helper dockerproxy-setup не установлен",
  хотя установщик его поставил. Установщик запускает helper'ы под umask 077, а dockerproxy-setup
  писал отметку версии без явных прав: файл выходил 0600, и агент (пользователь kervax) его не
  читал. Теперь права 0644, как у остальных helper'ов, а самопроверка панели ловит helper, который
  пишет отметку версии без chmod. На уже затронутой ноде помогает прогон kervax_helpers.yml или
  `chmod 0644 /var/lib/kervax/versions/dockerproxy-setup.ver`.

## [1.4.104] - 2026-10-07

### Fixed
- Прогноз заполнения больше не принимает разовый скачок за тренд. На одной ноде сборка образов
  разом добавила 7% к разделу, накануне он подрос на 0.1% шума, и панель обещала заполнение через
  неделю при ровном графике. Теперь рост нужен в обе суток, не меньше 0.3% в сутки и сопоставимый:
  сутки не могут отличаться больше чем в 4 раза. На неделе истории трех панелей отсеялся только
  этот случай, настоящий рост остался.
- Прогноз предупреждает за пять суток, и в "Что сломано", и алертом. Раньше пункт в "Что
  сломано" появлялся уже за 10 дней, а алерт приходил только за трое суток, и было непонятно,
  почему "сломано", а тишина.

### Added
- Кнопка "Разобрать" у диска: helper разбирает место сам только от 75%, а с ней можно посмотреть
  любой раздел - дерево больших каталогов и что можно освободить, с кнопками "Освободить". Раздел,
  которому прогноз обещает заполнение в пределах пяти суток, панель разбирает сама, так что по
  клику из "Что сломано" разбор уже на месте. Нужны агент 2.24 и helper diskusage-setup 0.6: helper
  держит такой раздел на разборе сутки, раздел сверяется со списком локальных разделов df, ничего
  не удаляется, поэтому fix.conf этого не ограничивает.

## [1.4.103] - 2026-10-06

### Added
- Алерт "Отвечает через раз": сбои идут вперемешку с успешными проверками, и обычный алерт
  (N неудач подряд) их не видит. Так у одного сайта каждый день по 30-50 минут висел один из
  трех подов, падал каждый третий запрос, доступность за сутки была 93%, а алертов не было ни
  одного. Условие: среди последних 20 проверок не меньше 4 неудач хотя бы тремя отдельными
  сериями, отбой - когда в окне осталась одна. Пороги подобраны на неделе реальных проверок трех
  панелей (514 мониторов): правило сработало только на этом сайте, мягче уже ловит случайные
  одиночные сбои. Длинные серии не считаются, это обычное падение, его ловит прежний алерт. Тип
  выключается в правилах алертов и глушится у монитора. В списке сайтов плитка и метка "через
  раз", на главной строка в блоке сайтов.
- Устаревший образ внешнего прокси (caddy, caddy-docker-proxy, traefik, nginx-proxy), собранный
  больше года назад, попадает в "Требует действий" и получает метку у хоста в разделе Docker. В
  карточке хоста написано, на что обновить и что при этом поменяется: traefik 2.11 по умолчанию
  рвет загрузки дольше минуты, caddy 2.5 и новее шлет бэкенду Via и отбрасывает X-Forwarded-For
  клиента. Возраст берется из даты сборки образа, по тегу его не понять: traefik:latest на одной
  ноде оказался сборкой 2021 года. Ноды ansible получает группой kervax_proxy_old.

### Changed
- Агент 2.23 присылает для внешних прокси версию из метки образа и дату сборки образа. Дату
  дает список образов докера: агент спрашивает его раз в полчаса и только если на ноде есть
  внешний прокси.
- Прокси docker-сокета агента (helper dockerproxy-setup 0.2, установщики, команда в разделе
  Docker) пускает еще GET /images/json: имена образов, метки и даты сборки, без переменных
  окружения. Helper пересоздает прокси, если его список разрешенного устарел. Пока helper не
  обновлен, агент получает 403 и просто не присылает дату.

## [1.4.102] - 2026-10-06

### Security
- Прокси сокета у caddy (установщик и подсказка в разделе Docker) закреплен на подписанной
  версии wollomatic/socket-proxy 1.13.1 вместо плавающего :1, получил сторож сокета (после
  обновления docker соединение с сокетом может отвалиться - прокси завершится и перезапустится,
  иначе caddy перестал бы видеть новые контейнеры) и лимит памяти 64 МБ. Шаблоны путей строже:
  версия API только вида v1.47, имя сети начинается с буквы или цифры. Раньше /networks/.. и
  /v../containers/json проходили фильтр (docker отвечал 301 и 400, без данных), теперь 403.
  Явные ^ и $ убраны - прокси ставит их сам, и в compose больше нет экранирования $$.
- В подсказке для caddy добавлен обязательный CADDY_INGRESS_NETWORKS: без него caddy ищет
  свои сети, разглядывая собственный контейнер (inspect), а прокси этого не пропускает.

## [1.4.101] - 2026-10-06

### Security
- Панель находит внешний прокси с docker-сокетом: caddy-docker-proxy, traefik или nginx-proxy,
  которому смонтирован /var/run/docker.sock целиком. Такой прокси смотрит в интернет, а сокет -
  это root на хосте: одна дыра в прокси, и чужой получает весь сервер. Новый алерт "Docker:
  внешний прокси с docker-сокетом" (раз при появлении, отбой после исправления), пункт в "Что
  сломано", метка у хоста и у контейнера в разделе Docker. В карточке хоста написано, что
  добавить в compose (прокси сокета только на чтение во внутренней сети), отдельно для caddy,
  traefik и nginx-proxy. Ноды с такой проблемой ansible получает группой kervax_docker_sock
  (поле issues в /api/ansible/servers). Наши прокси сокета и сборщики метрик (cadvisor,
  promtail) держат сокет по делу и в интернет не смотрят - их панель не трогает.

### Changed
- В карточке "Ответы 5xx" лог, которого больше нет в отчете (сайты разнесли по своим логам,
  контейнер удалили), помечен "лог больше не пишется": его ошибки за сутки видны, но это
  история, а не то, что падает сейчас.

## [1.4.100] - 2026-10-06

### Security
- Установщик (ops/quickstart.sh) больше не дает caddy docker-сокет. caddy смотрит в интернет, и
  с сокетом дыра в caddy была бы root на хосте. Теперь caddy-docker-proxy читает список
  контейнеров, сети и события через wollomatic/socket-proxy во внутренней сети: только чтение,
  подключаться может только контейнер caddy, без capabilities, корень только для чтения.
  Существующей установки перезапуск установщика не касается (caddy уже работает). Чтобы
  перевести ее: `cd /srv/caddy && docker compose down`, затем снова запустить установщик - он
  поднимет caddy по-новому (и заодно обновит панель, .env не трогает), сертификаты в
  /srv/caddy/data остаются.

## [1.4.99] - 2026-10-06

### Security
- Прокси docker-сокета больше не доступен другим контейнерам (новый helper
  dockerproxy-setup 0.1). Агент ходит в Docker через kervax-docker-proxy, который пропускает
  только просмотр и перезапуск, стоп и старт контейнера. Раньше прокси стоял в общей
  bridge-сети, и любой контейнер в ней мог по его адресу прочитать переменные окружения
  (секреты) и логи всех контейнеров и остановить их. Теперь прокси работает в сети хоста и
  слушает только 127.0.0.1, без capabilities, с корнем только для чтения и no-new-privileges.
  Helper трогает только уже выданный доступ: где прокси нет, он ничего не делает, а если новый
  прокси не поднялся, возвращает старый. Панель показывает ноды с прокси в "Требует действий",
  раскатка обычным прогоном плейбука хелперов. Установщик и команда в разделе Docker ставят
  сразу защищенный вариант.

### Fixed
- Перезапуск контейнера отвечал "docker вернул 403", если на ноде стоял старый прокси только
  для чтения (tecnativa с POST=0). Helper заменяет его на обычный, а панель вместо голого кода
  пишет, что прокси пропускает только чтение, и в разделе Docker показывает команду замены.

## [1.4.98] - 2026-10-06

### Fixed
- Остановленный руками контейнер больше не считается упавшим (агент 2.22). docker stop не
  снимает restart-policy, и панель поднимала тревогу на любой контейнер с политикой always или
  unless-stopped, который лежит дольше порога: разработчик погасил воркеры на время работы, а в
  телеграм ушло "контейнер упал". Упавший контейнер с такой политикой докер поднимает сам за
  секунды, поэтому долго лежать он может, только если его остановили руками или докер не смог
  его запустить. Агент 2.22 отдает у остановленного контейнера State.Error и код выхода, и
  тревога теперь только когда докер не смог запустить контейнер (причина от докера идет в текст
  алерта, например "port is already allocated"), когда контейнер в состоянии dead или когда у
  on-failure:N кончились перезапуски. Остановленные руками и отработавшие (on-failure с кодом 0)
  в разделе Docker серые и без огонька, у не запустившегося под именем видна причина. С агентом
  старше 2.22 панель судит по коду выхода: 0, 137 и 143 - так контейнер выходит по docker stop.
- Домены в общем логе контейнера не находились, если поля в log_format разделены табуляцией
  (helper webserver-setup 0.22): докер пишет табуляцию в json-лог как \u0009, и строка не
  совпадала с форматом - все запросы уходили в "без домена". Заодно log_format в двойных
  кавычках с \" внутри больше не теряет $host.
- В карточке "Ответы 5xx" строки, из которых домен не достался, больше не показываются доменом
  "-".

## [1.4.97] - 2026-10-06

### Fixed
- Кнопки действий в строках списков ("Перезапустить" у контейнеров и подов в "Памяти" и
  "Контейнерах по CPU", "Перезапустить" и "Сбросить" у упавших юнитов) сливались со строкой:
  рамка была цвета фона. Теперь у них рамка и легкая подложка цвета акцента, в обеих темах.
- Цифры в строках контейнеров и подов стоят ровными колонками: действие справа занимает
  колонку одной ширины, и строка с кнопкой больше не сдвигает цифры относительно строки с
  пометкой "база: перезапуск только вручную". На телефоне кнопка уходит на свою строку.

## [1.4.96] - 2026-10-06

### Added
- Сколько бэкап добавляет за прогон (helper backup-setup 0.32). restic в конце каждого
  прогона пишет "Added to the repository: 222 GiB (97 GiB stored)" - helper берет это из
  журнала юнита по каждому прогону и держит последние 40, историю за прошлые ночи берет из
  журнала сразу. В карточке бэкапа ноды - последний прогон (сколько добавил до и после
  сжатия, сколько прочитал, за сколько), обычный прирост и столбики по прогонам. У
  бэкап-сервера - сколько за прогон добавляют его клиенты, метка у каждого репозитория и
  сортировка "по приросту": видно, кто раздувает сервер (на backup-c это feed-a и
  stats-a, около 200 ГБ за ночь каждый). Новый алерт и пункт "Что сломано": прогон
  добавил в 3 раза больше обычного и хотя бы на 10 ГБ - кто-то начал складывать в бэкап
  временные файлы или дампы.
- Общий лог нескольких сайтов раскладывается по доменам (helper webserver-setup 0.21), если
  в его log_format есть $host, $http_host или $server_name. Helper берет формат из nginx -T,
  достает домен из каждой строки и считает запросы и 5xx по доменам. График запросов в
  минуту рисует такие сайты отдельными полосами, карточка "Ответы 5xx" и алерт пишут "по
  доменам: mobile.shop.example - 1450". Логи без домена в формате считаются как раньше.

## [1.4.95] - 2026-10-06

### Fixed
- Ночной бэкап больше не помечается упавшим юнитом, когда restic не смог прочитать только
  файлы, исчезнувшие за время бэкапа (helper backup-setup 0.31). restic в этом случае
  сохраняет снимок и выходит с кодом 3; скрипт бэкапа и так считал это успехом, но выходил
  с 3, и панель каждую ночь писала "systemd-rest.service: код 3" на feed-a (временные
  файлы фидов), stats-a и k8s-b (части ClickHouse после слияния, lock-файлы).
  Теперь ошибки этого запуска берутся из журнала: если все они про исчезнувшие файлы, юнит
  завершается успешно, любая другая ошибка чтения (нет прав, сбой диска) по-прежнему его
  роняет. Уже созданные скрипты, и helper'а, и ансибл-роли, правятся на месте один раз,
  оригинал остается рядом как .kervax-pre-vanished.bak.

## [1.4.94] - 2026-10-06

### Fixed
- "Что сломано" и карточка Docker на главной больше не поднимают тревогу по счетчику
  перезапусков контейнера. Главная считала бедой любой работающий контейнер, у которого
  перезапусков за всю жизнь набралось три и больше: семь рестартов shop-worker на
  corp-shop-ado могли случиться давно или руками, а висело "перезапусков - 1". Теперь,
  как и раздел "Докер", главная показывает только то, по чему бэкенд поднял алерт: контейнер
  должен работать и не поднялся за выдержку или перезапускается прямо сейчас. Вместо числа
  в строке - имена контейнеров.
- Отметки "упал" и "перезапускается в цикле" снимаются, даже если алерт заглушили посреди
  аварии или выключили правило; без этого такой контейнер висел бы в "Что сломано" вечно.
  Сообщение об отбое по-прежнему уходит только по включенному и незаглушенному алерту.

## [1.4.93] - 2026-10-06

### Added
- Кто ест CPU (агент 2.21). Про память панель давно показывает, какие контейнеры и поды ее
  заняли, а про CPU знала только общий процент. Теперь агент считает CPU контейнеров и подов
  по их cgroup и складывает процессы с одним именем у одного владельца (контейнер, под,
  systemd-юнит). В разделе "CPU" карточки сервера - "Контейнеры по CPU" и "Поды по CPU" с
  теми же кнопками перезапуска, что в "Памяти", и "Процессы по CPU" группами. CPU-алерт
  называет группы: вместо "chrome 800%" из топа в восемь процессов - "chrome x47 (под ...)
  45 ядер".
- Алерт и пункт в "Что сломано": одинаковые процессы крутят по ядру вхолостую. Процесс
  считается крутящимся, если сейчас занимает ядро почти целиком, почти всю жизнь занимал так
  же и живет дольше 6 часов; алерт - от трех таких процессов у одного владельца, поэтому
  одиночный занятой демон не шумит. На k8s-a-prc так 47 зависших chrome одного пода жгли
  45 ядер из 96 до 186 дней, а CPU-алерт молчал: общий CPU до порога не доходил. Агент
  воркера без доступа к kube-api знает свои поды только по uid, имя находится по отчету
  контроллера кластера.
- "Что сломано": у каждой строки видно, сколько длится проблема ("2 дн", "5 ч"). Панель
  запоминает начало проблемы каждого вида алерта, в том числе заглушенного; у упавших
  контейнеров - с какого момента они лежат, у крутящихся процессов - их возраст.

## [1.4.92] - 2026-10-05

### Added
- Ноды кластера без агента в "Требует действий". Кластер панель видит через агента на
  control-plane ноде, а воркеры бывают без агента вовсе: на них не видно ни дисков, ни SMART,
  ни упавших юнитов, ни процессов. На k8s-a-prc так неделями крутились 49 зависших chrome
  и жгли 45 ядер из 96. Теперь панель сверяет ноды кластера со своими серверами (по имени,
  hostname агента и адресам, среди ВСЕХ серверов панели, а не только видимых учетке) и
  пишет на главной "нод кластера без агента - N"; клик ведет во вкладку "Ноды" кластера.
  Там у такой ноды кнопка "Добавить в панель" (форма добавления сервера с ее именем,
  группой контроллера и адресом, если он публичный, сразу с командой установки) и "Агент не
  нужен" для чужих и временных нод, с возвратом.

### Fixed
- Во вкладке "Ноды" на телефоне адрес ноды и строка "память N из M, CPU N из M" переносятся,
  а не обрезаются многоточием.

## [1.4.91] - 2026-10-05

### Security
- Белый список админки обходился по IPv6. В caddy-оверлее всегда пускалась подсеть
  docker `172.16.0.0/12` - ради локальной проверки сайтов: агент проверяет сайт за белым
  списком изнутри своего сервера, docker публикует порт через свой прокси, и caddy видит
  шлюз моста, а не loopback. Но в сети без IPv6 с того же адреса приходят и все клиенты
  по IPv6, поэтому на хосте с публичным IPv6 админка открывалась любому, кто знает этот
  адрес и домен - оставались только пароль и 2FA, запись AAAA для этого не нужна. Теперь
  пускается один адрес шлюза из новой переменной `KERVAX_PROXY_GATEWAY` (quickstart ее
  заполняет), подсеть целиком - нигде; заодно в админку перестали ходить соседние
  контейнеры того же хоста. Сеть caddy quickstart создает с `--ipv6`: тогда порт
  пробрасывается через ip6tables и адрес клиента доходит настоящим, а если docker так не
  умеет, порты caddy публикуются только на `0.0.0.0`. Если сеть уже была без IPv6, а у
  хоста есть публичный IPv6, quickstart об этом предупреждает.
- Подсказка упавшей локальной проверки больше не советует вписывать в белый список сайта
  подсеть `172.16.0.0/12` - только адрес шлюза docker-сети прокси. Старый совет разносил
  ту же дыру на сайты пользователей.

### Обновление
- Впишите в `.env` адрес шлюза, иначе локальная проверка собственной панели перестанет
  проходить:
  `KERVAX_PROXY_GATEWAY=$(docker network inspect caddy -f '{{(index .IPAM.Config 0).Gateway}}')`
- Включить IPv6 у существующей сети нельзя, ее можно только пересоздать: остановить все
  стеки в сети caddy, `docker network rm caddy`, `docker network create --ipv6 caddy`,
  поднять стеки обратно. Пока этого не сделали, публикуйте порты caddy на `0.0.0.0`.

## [1.4.90] - 2026-10-05

### Fixed
- Обновление агента за DPI идет за минуту, а не за час (агент 2.20). На demo-web-a
  каждое соединение с панелью замерзает примерно на 16 КБ вместе с TLS: куски по 8 КБ
  проходят всегда, по 32 КБ почти никогда. Агент же не опускался ниже 64 КБ, ждал минуту
  на каждом замерзшем куске и выбрасывал то, что успело прийти, поэтому 2.19 качалась туда
  55 минут. Теперь при неудаче кусок режется сразу в 8 раз, до 8 КБ, и до конца попытки
  обратно выше половины несостоявшегося не растет; замерзшее соединение рвется после 5 с
  тишины; пришедшее из оборванного куска идет в дело. Проверено на demo-web-a: сжатый
  бинарь 3.16 МБ скачался за 38 с.
- Обрыв сжатого бинаря больше не переключает агента на несжатый: попытки на медленном
  канале по очереди тянули оба файла, и web-a потратил на несжатый 3 МБ, которых хватило
  бы на весь сжатый. Несжатый качается, только если сжатого нет или архив не подошел. Если
  попытка что-то докачала, следующая начинается через 20 с, а не через 5 минут.
- Ускорение заработает со следующего обновления после этого: 2.20 агенты 2.19 скачают еще
  по-старому.

## [1.4.89] - 2026-10-05

### Added
- Память и CPU подов по всему кластеру (агент 2.19): если в кластере есть metrics-server,
  агент берет у него использование каждого пода и каждой ноды (как kubectl top), а у нод
  еще и их объем. В разделе "Кубер" у пода видны память, CPU и нода, на которой он
  работает, есть сортировка по памяти и по CPU; у ноды - "память N из M, CPU N из M". Нужно
  там, где на ноде с агентом своих подов нет (контроллер k0s без воркера, как node-35):
  раньше память подов была видна только по cgroup своей ноды. Новых прав не нужно, без
  metrics-server все как раньше.

## [1.4.88] - 2026-10-05

### Changed
- "Что сломано" на главной теперь один список всего: к проблемам серверов добавились Docker
  (упавшие и перезапускающиеся контейнеры), Kubernetes (ноды NotReady, проблемные поды) и
  бэкапы (ошибка, несвежий, не настроен, свой бэкап не отрабатывает, rest-server и
  репозитории бэкап-сервера). Клик ведет туда, где это чинится: в карточку хоста Docker, в
  кластер, в бэкап. Беды одной ноды стоят рядом. В карточках Docker, Kubernetes и Бэкапы на
  главной остались счетчики, списки переехали наверх.

## [1.4.87] - 2026-10-05

### Added
- Блок "Что сломано" наверху главной: все проблемы серверов одним списком, по строке на
  каждую, проблемы выше предупреждений. Туда попадают и прежние (нода молчит, CPU, RAM,
  диск по порогам, температура), и новые: поломки дисков, прогноз заполнения (за 10 дней,
  алерт по-прежнему за трое суток), inode, упавшие юниты systemd. Клик ведет прямо в нужный
  раздел карточки сервера, колокольчик глушит этот вид алерта на сервере. Новые проверки
  бэкенд отдает в списке серверов готовыми (поле problems) с теми же уровнями, что у алертов,
  поэтому они же видны в фильтре "с проблемами" и значках списка серверов. Список проблем в
  карточке "Серверы" на главной убран, там остались счетчики: одно и то же дважды на одной
  странице только мешало.

## [1.4.86] - 2026-10-05

### Changed
- Агент 2.18 обновляется сжатым бинарем: панель отдает его gzip-копию (в 2.4 раза меньше,
  3.2 МБ вместо 7.5), агент качает ее с той же докачкой по кускам, распаковывает и сверяет с
  подписанным манифестом, как несжатый. На нодах за DPI (ru-be, ~0.2 МБ в минуту) обновление
  занимает минут 15 вместо 40, и его реже сбивает следующий релиз. Если сжатого нет (панель
  старее) или архив не сошелся с манифестом, агент качает несжатый, как раньше; панель
  отдает только архив, который распаковывается ровно в подписанный бинарь. Переход на 2.18
  еще идет несжатым: старые агенты сжатый не распаковывают.

## [1.4.85] - 2026-10-05

### Changed
- Дампы баз сжимаются с gzip --rsyncable (helper backup-setup 0.30). Обычный gzip после
  первого изменения сдвигает все последующие байты, и restic каждую ночь кладет дамп в
  репозиторий целиком: на feed-a это 78 ГБ pg_dumpall за ночь. С --rsyncable неизменные
  таблицы сжимаются в те же байты, и restic их не дублирует. Скрипты дампов, созданные
  прежними версиями helper'а, правятся на месте при обновлении, один раз и без смены формата;
  где gzip не умеет --rsyncable, остается обычный.

## [1.4.84] - 2026-10-05

### Changed
- Подсказки у упавших юнитов systemd для всего, что нашлось на парке после раскатки: mdadm
  без почтового адреса (теперь mask: mdmonitor запускает правило udev, disable его не
  останавливает), unbound-resolvconf без systemd-resolved, systemd-networkd-wait-online,
  сокет, который не смог занять порт (ssh.socket рядом с sshd), restic с кодом 3 (часть
  файлов не прочитана), freshclam без доступа к базам, openipmi без IPMI, раскладка
  console-setup. Где есть готовое решение - команда с кнопкой "Копировать". Для массовой
  уборки mdmonitor и unbound-resolvconf есть плейбук units_cleanup.yml в репозитории ansible.

## [1.4.83] - 2026-10-05

### Added
- Упавшие юниты systemd (новый helper units-setup 0.1, агент 2.17). Раз в минуту helper
  смотрит, какие юниты в состоянии failed, почему (код выхода, сигнал, таймаут, слишком
  частые перезапуски) и что в последних строках их лога (служебные строки systemd
  отбрасываются, остается ошибка самой программы). Временные юниты systemd-run не в счет.
  Новый алерт "Systemd: упал юнит": упавший демон или маунт - проблема, упавшее задание по
  расписанию (oneshot: certbot, бэкап) - предупреждение; новый упавший юнит при уже горящем
  алерте шлет новое сообщение. В разделе "Процессы" карточки сервера - список с логом и
  кнопками "Перезапустить" и "Сбросить" (снять отметку failed): helper на ноде делает это,
  только пока юнит упал, рабочий сервис из панели не тронуть. Ненужный юнит можно не
  отслеживать (на день, неделю или насовсем), остальные продолжают алертить. Для известных
  случаев есть подсказка: mdadm без почтового адреса, certbot с сертификатом, выпущенным
  вручную.

## [1.4.82] - 2026-10-05

### Added
- "Поды по памяти" в разделе "Память" (агент 2.16): память подов Kubernetes этой ноды
  агент берет из их cgroup, как kubectl top (на k8s-d совпало до мегабайта), без
  metrics-server и без новых прав. У подов деплоймента, statefulset и daemonset кнопка
  "Перезапустить" делает rollout restart: Kubernetes пересоздает поды по очереди. Поды баз
  кнопкой не перезапускаются, как и контейнеры. Алерт по памяти теперь называет и поды.
  Видно на нодах, где у агента есть доступ к кластеру (kube-setup).

## [1.4.81] - 2026-10-05

### Added
- Прогноз заполнения дисков: раз в полчаса планировщик смотрит историю заполнения каждого
  раздела за трое суток и считает, когда при нынешнем росте кончится место. Тренд берется по
  суточным минимумам, поэтому временные всплески (дамп записался и удалился, ночная ротация
  логов) его не сбивают, а разовый скачок за тренд не принимается: прогноз есть, только если
  минимум рос два дня подряд. Новый алерт "Диск: скоро заполнится": за трое суток до конца
  места предупреждение, за сутки проблема. В списке "Диски" у растущих разделов видно, когда
  они заполнятся (до месяца вперед), а обычный дисковый алерт называет срок. Работает сразу
  по уже накопленной истории; на парке нашелся один такой раздел: /hdd на backup-a
  растет на ~3% в сутки и заполнится примерно через неделю. Миграция 0084.
- Inode (агент 2.15): у каждого раздела видно, сколько inode занято, и новый алерт "Диск:
  inode" с теми же порогами, что у места. Inode кончаются отдельно от места: миллионы мелких
  файлов (сессии PHP, кэш) забивают раздел, когда df показывает свободные гигабайты. Когда
  inode заняты от 75%, разбор места (helper diskusage-setup 0.5) показывает, где больше всего
  файлов, а алерт называет эти каталоги. Прогноз считает и inode.
- Агент 2.15 отдает место, доступное обычным процессам (без резерва ext4 для root): по нему
  прогноз считает срок честно, сервисы встают раньше 100%.

## [1.4.80] - 2026-10-05

### Added
- Алерт "Диск: поломка" и блок "Здоровье дисков" в разделе "Диск" карточки сервера (новый
  helper diskhealth-setup 0.1, агент не менялся). Раз в 2 минуты helper смотрит программный
  RAID (/proc/mdstat), SMART дисков (NVMe, SATA, SAS), диски, которые перестали отвечать или
  пропали, и ошибки ввода-вывода в журнале ядра. Критично: RAID работает не на всех дисках
  или не собран, диск не отвечает или пропал, SMART считает диск неисправным, NVMe сообщает
  о деградации. Проблема: за сутки выросли счетчики ошибок (переназначенные и нечитаемые
  сектора, ошибки носителя), идут пачки ошибок ввода-вывода, SSD выработал ресурс.
  Предупреждение: износ от 90%, растут ошибки передачи (CRC). Статичные счетчики, оставшиеся
  с давних времен, алерт не будят. Если при уже горящем алерте ломается что-то еще (второй
  диск при развалившемся RAID), приходит новое сообщение, хотя уровень не вырос. На железе
  без smartmontools helper ставит пакет без рекомендуемых зависимостей (иначе приехал бы
  почтовый сервер). Повод - k8s-d: умер NVMe, оба RAID1 работали на одном диске, а
  панель молчала.

## [1.4.79] - 2026-10-05

### Added
- Автоочистка диска (галочка в настройках сервера, по умолчанию выключена, включает только
  админ). Когда раздел дошел до порога предупреждения, панель сама запускает безопасные
  действия "Освободить" (журнал, старые логи, кэши пакетов, мусор docker): по одному, самое
  крупное первым, каждое не чаще раза в 6 часов, лог контейнера в авторежим не входит. О
  каждом запуске приходит сообщение в канал алертов: что освобождено или почему не вышло.
  Разрешено ли действие на ноде, по-прежнему решает /etc/kervax/fix.conf. Миграция 0083.
- "Контейнеры по памяти" в разделе "Память" (агент 2.14 берет память контейнеров из cgroup,
  как docker stats, без прав): топ контейнеров с кнопкой "Перезапустить". Базы данных
  кнопкой не перезапускаются. Алерт по памяти называет и контейнеры.

### Changed
- Старые файлы во временных каталогах (helper diskusage-setup 0.4) показываются по
  каталогам верхнего уровня с подсказкой, что внутри (копия репозитория restic, дампы,
  архивы). Удаление предлагается только целиком и только если свежих файлов в каталоге
  нет. Прежняя команда "удалить файлы старше N дней" на копии репозитория restic оставила
  бы полуразобранный репозиторий (найдено на backup-c).

### Fixed
- После "Освободить" раздел, ушедший ниже 75%, пропадал из разбора вместе с сообщением об
  успехе, и казалось, что все сломалось. Теперь остается итог: сколько освобождено и сколько
  теперь занято.
- Планировщик закрывал команду "Освободить" как зависшую через 10 минут, а docker builder
  prune по большому кэшу идет до 15: для disk_fix предел 20 минут.

## [1.4.78] - 2026-10-02

### Added
- Кнопки "Освободить" в разделе "На что ушло место" (helper diskusage-setup 0.3, агент 2.13).
  У безопасных находок (журнал systemd, старые ротированные логи, кэш пакетов, дампы падений,
  образы docker без тега, кэш сборки docker) и у лога контейнера ("Обнулить") есть кнопка.
  Сначала нода сама считает, что удалится и сколько освободится, и показывает список, потом
  "Выполнить" и результат "освобождено N". Нажимать может только админ, каждое действие
  пишется в аудит. Осторожные находки остаются командами для копирования.
- Как это защищено: агент кладет запрос в спул du-req, root-helper знает фиксированный
  каталог действий и выполняет только разрешенные в /etc/kervax/fix.conf на самой ноде.
  Этот файл ставит helper, панель изменить его не может. Путь к логу контейнера helper
  берет у docker по имени, путей из панели он не принимает. Без helper 0.3 или агента 2.13
  вместо кнопок подсказка, команды для копирования остаются.

## [1.4.77] - 2026-10-02

### Fixed
- "На что ушло место" (helper diskusage-setup 0.2): обнуленный лог контейнера висел в
  панели со старым размером до часа, потому что список логов кэшировался вместе с
  тяжелыми замерами. Теперь размеры логов контейнеров меряются на каждом прогоне (один
  docker inspect), а кэш restic пересчитывается раньше часа, если каталог удалили и он
  собрался заново. Найдено после обнуления логов на нодах shopco.

## [1.4.76] - 2026-10-02

### Added
- "На что ушло место" в разделе "Диск" карточки сервера (новый helper diskusage-setup 0.1,
  агента обновлять не нужно). Когда раздел заполнен на 75% и больше, helper раз в 10 минут
  меряет обычных подозреваемых: журнал systemd, старые ротированные и раздутые логи, кэш
  пакетов, docker (кэш сборки, образы без тега и неиспользуемые, остановленные контейнеры,
  тома без контейнеров, логи контейнеров), старые файлы в /tmp и /var/tmp, кэш restic,
  дампы падений, удаленные файлы, которые еще держат процессы. Раз в час добавляет самые
  большие каталоги раздела деревом. У каждой находки готовая команда и пометка:
  безопасно, осторожно или вручную. Helper ничего не удаляет, команду запускает человек.
  Обход идет с приоритетом idle, разделы с миллионами файлов (бэкап-серверы) целиком не
  обходятся, для них остаются находки.
- Дисковый алерт говорит, на что ушло место и сколько освобождается без риска, например
  "больше всего места: /var/lib/docker 50.0 ГБ, /home/www 19.0 ГБ; без риска освобождается
  ~5.8 ГБ".

## [1.4.75] - 2026-09-29

### Fixed
- Агент 2.12: самообновление больше не оставляет скачанный бинарь рядом с агентом.
  Удаление стояло в defer, а exec заменяет процесс раньше, чем defer срабатывает, поэтому
  после каждого релиза на ноде оставался полный .update-<версия>.part (6-7 МБ), на старых
  нодах их набралось по 50 МБ. Теперь файл убирается перед перезапуском, а при старте
  агент удаляет огрызки версий не новее своей (недокачанное новое обновление остается) -
  первый же запуск 2.12 вычищает накопленное.

## [1.4.74] - 2026-09-29

### Changed
- Агент 2.11: собран на Go 1.27.1 вместо Go 1.22, который давно не получает исправлений
  безопасности. Код агента не менялся. go.mod остается на go 1.21, поэтому умолчания Go
  (TLS, DNS, таймеры) прежние, а директива //go:debug tlsmlkem=0 явно держит TLS ClientHello
  без post-quantum ключа. Проверено на ноде в РФ за DPI: рукопожатие как у 2.10 (один ключ
  X25519, один пакет), отчеты до панели доходят.
- Образ Go закреплен с точным патчем (golang:1.27.1-alpine) сразу в backend/Dockerfile,
  agent-signing/release.py и CI. Панель раздает бинарь своей сборки, а подписан бинарь
  сборки release.py, и sha256 совпадают только при одинаковом Go. Теперь это проверяет
  ops/selfcheck.py, а dependabot больше не предлагает Go отдельным PR (Kervax#8 закрывается).

## [1.4.73] - 2026-09-29

### Changed
- Зависимости фронтенда (PR dependabot): react и react-dom 19.3, vite 8.3,
  @vitejs/plugin-react 6.1, oxlint 1.85, playwright-core 1.63, типы react и node. Сборка
  и линт проходят, собранная панель проверена в браузере.
- GitHub Actions (PR dependabot): setup-python, setup-node и setup-go 7, docker/login-action 4,
  docker/build-push-action 7. Меняется среда выполнения (Node 24), входные параметры те же.

### Fixed
- CI бэкенда падал с 1.4.65: test_ansible.py берет хелпер из tests.test_users, а в CI пакет
  ставится обычной установкой, и пакет tests не виден. Локально это скрывала editable-
  установка. В настройках pytest теперь pythonpath = ["."].

## [1.4.72] - 2026-09-28

### Fixed
- Раздел "Веб" пропадал из карточки сервера на минуту сразу после раскатки helper'а.
  Установка считает запросы руками, через секунду срабатывает таймер, и второй запуск
  (меньше 20 секунд от прошлого) не считал ни одного лога и убирал блок как "логов нет".
  Helper 0.20 в таком случае оставляет свежий блок и прежнюю точку отсчета. Панель
  показывает раздел и по истории за выбранный период, а не только по последнему отчету:
  один пропущенный блок больше не прячет раздел и не ломает ссылку из алерта.

## [1.4.71] - 2026-09-28

### Added
- Сами строки с 5xx в разделе "Веб" (helper 0.19): у строки списка ошибок кнопка "строки
  ошибок" показывает последние, "скачать .txt" отдает все за сутки. Чтобы посмотреть,
  какой запрос упал, больше не нужно искать лог на сервере. Helper присылает до пяти
  последних строк с 5xx на лог в минуту: без обертки json-лога докера и префикса CRI,
  значения секретов в query (token=, key=, password= и похожие) заменены на *** еще на
  ноде, только печатные ASCII, не длиннее 400 символов.

  Это меняет прежнее правило "в панель уходят только числа, домены, коды и пути": теперь
  уходят и строки с 5xx - с адресами клиентов и запросами целиком (без значений
  секретов). Храним их неделю, дальше строка обнуляется и остаются числа. Миграция 0082.

## [1.4.70] - 2026-09-28

### Changed
- У логов подов kubernetes появились домены (helper 0.18). Раньше строка в разделе "Веб"
  называлась только именем пода, хотя хосты Ingress лежат в nginx.conf контроллера.
  Helper читает конфиг nginx внутри контейнера через /proc/<pid>/root (в контейнер ничего
  не запускает): у ingress-nginx это все хосты его Ingress. Подпись - контроллер и домены:
  "default/ingress-nginx-controller (chat-dev.corp.example, docs-dev.corp.example
  +2)", реплики контроллера - одна полоса графика.

### Fixed
- В домены веб-сервера больше не попадает "off": директива server_name искалась по
  префиксу, и server_name_in_redirect off (у ingress-nginx она в каждом конфиге) давала
  лишний "домен".

## [1.4.69] - 2026-09-28

### Changed
- Сроки Kubernetes: алерт на каждый порог, а не один. По умолчанию за 7 дней и за 1 день,
  и еще одно сообщение, когда срок вышел. Раньше было одно предупреждение за 14 дней, и
  к сроку о нем успевали забыть. Пороги задаются списком в настройках сервера ("7, 1",
  пусто - выключено); миграция 0081 перевела все серверы с 14 на 7 и 1, выключенные
  остались выключенными.
- Из алерта про TLS-сертификат убрано "обновите до этой даты, иначе TLS отвалится": это
  повторяло саму дату. Для уже истекшего сертификата совет остался.
- Ссылка из алертов про кластер ведет в раздел "Кубер" на карточку кластера и сразу на
  нужную вкладку: сроки, Flux или поды. Раньше она открывала карточку сервера, где
  кластера нет. "Скоро" на вкладке "Сроки" считается по первому порогу сервера, как у
  алерта.

## [1.4.68] - 2026-09-27

### Changed
- Контейнеры Coolify подписываются именем приложения (helper 0.17). Coolify называет
  контейнер <id приложения>-<время деплоя>, например
  s12dfgno3a84p74gufgmnaca-093440651095: в панели это ни о чем не говорило и менялось с
  каждым деплоем, а вместе с именем - полоса графика и заглушенный лог. Теперь подпись
  берется из метки coolify.resourceName: service-a, service-b, service-c.
- Полосы графика запросов складываются по подписи: поды одного деплоймента - одна полоса,
  два контейнера одного приложения - тоже. Имя пода меняется с каждым выкатом, и полоса
  менялась вместе с ним.

## [1.4.67] - 2026-09-27

### Added
- Заглушить 5xx одного лога (домена) прямо в разделе "Веб": у строки списка ошибок кнопка
  "не алертить по этому логу" на час, день, неделю или насовсем. Туда и ведет ссылка из
  алерта. Заглушенный лог выпадает из расчета: его ошибки вычитаются, минуты с ошибками
  считаются без него, в "где" его нет. Ошибки прочих логов ноды алертят как раньше - боты,
  которым приложение отдает 500 на robots.txt одного домена, не держат в тишине весь
  сервер. Строка остается в списке, приглушенная, с отметкой "не алертит" и крестиком.
- В "Заглушить" у сервера появились "Веб: ошибки 5xx" и "Kubernetes: поды" (на время и
  насовсем) - раньше их можно было выключить только порогом или вместе со всем сервером.
  Заглушенные логи видны там же чипами и в сводке заглушенного по серверам.

### Changed
- Лог пода kubernetes сводится к его контроллеру: ns/app-5c67cd68dd-djg5j и
  ns/app-5c67cd68dd-xwm58 - одна строка ns/app. Имя пода меняется при каждом выкате, и
  строки одного деплоймента множились, а заглушенный лог снова алертил бы после первого
  рестарта.

## [1.4.66] - 2026-09-27

### Fixed
- Счетчик запросов больше не падает на ноде, где не нашлось ни одного лога (helper
  0.16). Счетчик пропавших логов заводился только при непустой карте, а проверялся
  всегда: если nginx на ноде нет (ушел из пода, Caddy без метрик), set -u ронял скрипт
  раньше, чем тот убирал старый блок. В панель уезжал блок многочасовой давности, а юнит
  падал раз в минуту. На corp-landings блок висел с перехода на 0.14.
- webserver-setup флагуется и там, где агент веб-сервер не распознал, но helper уже
  считает запросы: на host-a стоял helper 0.7, и панель про него молчала.

## [1.4.65] - 2026-09-26

### Added
- Доступ ansible к списку нод: одна команда обновляет helper'ы на всех панелях сразу.
  Раньше хосты для kervax_helpers.yml копировались из "Требует действий" каждой панели
  отдельно, а запуск без -l прошел бы по всему инвентарю. Теперь в настройках (меню ->
  Ansible) админ выпускает токен только на чтение, а плагин инвентаря в репо ansible
  (inventory_plugins/kervax_panels.py) спрашивает у всех панелей их ноды
  (GET /api/ansible/servers) и сам собирает группы kervax (все ноды с агентом),
  kervax_outdated (где плейбук что-то обновит) и kervax_<панель>. Команда одна на все
  панели: ansible-playbook playbooks/kervax_helpers.yml -l kervax_outdated - ее панель и
  показывает в "Требует действий", когда доступ включен. Токен открывает только список
  нод: имена и адреса, без секретов и без управления; в базе хранится хеш.

  Имени хоста в инвентаре панель не знает, поэтому отдает все, по чему его найти: имя в
  панели, hostname ноды и адреса. Плагин ищет по ним среди хостов инвентаря и его
  алиасов, ненайденную ноду заводит с адресом из панели и предупреждает.

### Changed
- Признак "ноде нужен прогон kervax_helpers.yml" (устарел helper или не включен
  watchdog) считается на бэкенде (helper_rollout): тот же признак уходит ansible, и
  список на главной с ним не разойдется.

## [1.4.64] - 2026-09-26

### Added
- Запросы и 5xx у Caddy (helper 0.15). Раньше раздел "Веб" появлялся только там, где
  есть nginx: счет шел по его access-логам. У Caddy access-лог по умолчанию выключен и
  включается только у каждого сайта отдельно - на app-e (caddy-docker-proxy перед
  сотней контейнеров) логов не было ни одного, и раздела не было. Теперь helper берет
  счетчики самого Caddy с его admin-эндпоинта (localhost:2019/metrics): запросы по кодам
  ответа с его запуска, в минуту - разница с прошлым разом. Считаются только конечные
  обработчики (reverse_proxy, file_server, static_response), обертки вроде subroute
  видят тот же запрос еще раз. Ошибки обработчика (прокси не достучался до приложения или
  клиент ушел, не дождавшись ответа) кода в метриках не имеют и идут в "без кода", а не в
  5xx. Домены - из живого конфига Caddy.

  Caddy берется, только если nginx на ноде не нашелся: обычно Caddy стоит перед nginx (так
  у самой панели), и один запрос считался бы дважды. В новых версиях Caddy HTTP-метрики
  включаются отдельно (servers { metrics }), без них раздела не будет.

### Fixed
- Кириллические домены (.рф в punycode) больше не выпадают из доменов Caddy и Traefik.

## [1.4.63] - 2026-09-26

### Fixed
- Алерт по 5xx больше не срабатывает на рестарт. Деплой панели на минуту роняет бэкенд,
  фронт в это время отвечает 502 на запросы агентов - 100-130 ошибок за одну минуту, и
  на каждый деплой приходил алерт, а через час отбой. Теперь кроме числа и доли ошибок
  нужно, чтобы они шли хотя бы три разные минуты из пятнадцати: рестарт дает минуту-две
  и проходит сам, а поломка идет дольше. Минуты считаются по минутам helper'а, одна и та
  же минута в двух точках истории считается один раз. Прогон правила по истории за трое
  суток: оба срабатывания на ноде панели были от деплоев и теперь не проходят.

## [1.4.62] - 2026-09-26

### Changed
- Раздел "Веб" в карточке сервера переехал в самый низ, после "Процессов": он есть не на
  каждой ноде, а в середине сдвигал привычные разделы.
- Графики веба стеком, как состав CPU. Запросы разложены по логам: пять самых
  нагруженных за окно отдельными полосами, остальное одной серой полосой, и сразу видно,
  на какой сайт или под пришел рост. Ошибки 5xx разложены по кодам: 502 и 504 - разные
  истории, а на одной красной линии их было не различить. Строки под графиками в цвет
  своих полос. Для этого в минутную историю пишется разбивка (миграция 0080); у истории
  до обновления разбивки нет, там все идет в "остальные".
- Подпись лога теперь "контейнер (домены +N)". Несколько доменов в одной строке - это
  один nginx: все свои сайты он пишет в общий access-лог, и разделить их по сайтам можно,
  только если в формате лога есть $host. Имя контейнера впереди это и объясняет.
- Круглые деления оси у графиков-счетчиков, температур, задержек и байтов: "0, 200, 400"
  вместо "0, 197, 394", у байтов "512 КБ, 1.0 МБ, 1.5 МБ", у пустого графика 0..1 вместо
  "0 0 0 1 1 1".

### Fixed
- Подсветка раздела слева при переходе по ссылке: по ссылке на "Веб" горела "Сеть".
  Теперь горит раздел из ссылки, пока страницу не прокрутили руками. Ссылка на раздел
  ведет к его началу, и список ошибок над графиками больше не уезжает за верх экрана;
  свернутый раздел раскрывается. Короткий последний раздел загорается, когда страница
  докручена до конца.
- Один контейнер больше не показывается в списке ошибок двумя строками: до helper 0.13
  его лог назывался путем json-файла, после - docker:имя. Записи сводятся по доменам,
  в тексте алерта тоже.
- Пункт меню разделов под курсором больше не заливается синим градиентом обычной кнопки.

## [1.4.61] - 2026-09-26

### Fixed
- Счетчик считает только настоящие запросы. Раньше в "запросы" попадало все, что писал
  контейнер: строки error-лога nginx (сканеры, "access forbidden by rule"), служебный
  вывод контроллера ingress-nginx (admission-проверки раз в пару секунд) и даже вывод
  node-приложения в контейнере, который просто назывался nginx. На одной ноде из-за этого
  ingress показывал 73 запроса в минуту вместо одного, и все 73 "без кода". Теперь
  запросом считается строка с кодом ответа либо с самим запросом "МЕТОД /путь HTTP/...".
  Строки error-лога пропускаются отдельным правилом, хотя запрос в них есть.
- Логи ищутся только по живым процессам nginx. Поиск по имени образа или контейнера
  давал ложные находки, а у пода после рестарта брал старый 0.log вместо текущего.
- Формат с табуляцией через json-лог докера: там таб закодирован как 	, и такие
  строки шли "без кода" - на одной из нод 5xx не считались совсем.

Все три правки проверены прогоном на четырех живых нодах: "без кода" везде стало ноль.

## [1.4.60] - 2026-09-26

### Fixed
- Счет по логам больше не слепнет после пересоздания контейнера. Путь json-лога докера
  содержит id контейнера и меняется при каждом деплое или рестарте, а карта логов
  обновляется раз в 15 минут - и нода до 15 минут показывала ноль запросов. Helper 0.13
  хранит в карте имя контейнера, а текущий путь к логу каждую минуту узнает у докера одним
  вызовом на все контейнеры. Новый контейнер под тем же именем просто начинает счет
  заново, а в истории ошибок лог остается тем же самым, а не новым хешем.

  Если лог из карты пропал совсем - под перевыкатили, контейнер удалили, - карта
  пересобирается сразу, а не через 15 минут: в фоне и не чаще раза в пять минут, чтобы
  нода с полусотней контейнеров не пересобирала ее каждую минуту.

## [1.4.59] - 2026-09-26

### Changed
- Алерт по ошибкам 5xx стал понятным. Было "ошибки 5xx: 9.07% за 15 минут (41 из 452) -
  сверху form.shop.example 26/мин", и что такое "сверху", было непонятно, а в первом
  сообщении этой части не было вовсе - ошибки кончились за минуту до отправки. Теперь:
  "9.07% запросов за 15 минут закончились ошибкой 5xx (41 из 452). Больше всего:
  form.shop.example, mobile-app-prod.shop.example и ещё 1 - 41. Коды: 502 - 30, 504 - 11.
  Чаще всего падает: /api/v{n}/form - 38". Где именно, панель берет из минут с
  ошибками за все окно, а не из последнего отчета. В алертах по CPU и RAM "сверху"
  тоже заменено: "больше всего CPU у php-fpm 73%".
- Пачки ошибок больше не спамят. У ноды ошибки шли волнами, 15 минут есть, 15 нет, и за
  45 минут пришли две пары "ошибки - снова в норме". Отбой теперь приходит только после
  часа подряд ниже порога, так что пачки внутри часа - одна история и одно сообщение.

### Added
- Раздел "Веб" в карточке сервера, туда ведет ссылка из алерта. Сверху список: какой лог
  (домены, под kubernetes или контейнер), сколько ошибок за сутки и в пике, какими кодами
  и на каких путях, с какого по какое время. Под ним графики запросов и ошибок во времени,
  они переехали сюда из раздела "Сеть".
- Helper 0.12 присылает по каждому логу разбивку 5xx по кодам и пять самых частых путей с
  ошибками. Query-строка отрезается (там бывают токены), номера и длинные идентификаторы
  сворачиваются: /user/12345 и /user/67890 это один путь /user/{n}. Проверено под gawk и
  mawk на живых нодах.

## [1.4.58] - 2026-09-26

### Added
- Алерт "Веб: пошли ошибки 5xx". Повод - кейс с балансером: ingress-nginx отдавал 503 на
  0.1-0.28% запросов из-за сломанного DNS кластера, и заметили это по жалобе, а не по
  мониторингу. Теперь панель считает долю 5xx за последние 15 минут по логам веб-сервера
  и пишет, где именно: "ошибки 5xx: 0.20% за 15 минут (1200 из 600000) - сверху
  ingress-nginx/ingress-nginx-controller-569b 80/мин".

  Порог настраивается на ноду в ее настройках, по умолчанию 0.05% - так откалибровали
  алерт в прометеусе для того же случая. Чтобы мелкая нода не будила из-за одной случайной
  ошибки, нужно еще не меньше 20 ошибок за окно: на ноде с тысячей запросов в час одна 503
  это уже 0.1%. Окно должно набрать хотя бы 10 минут данных, поэтому сразу после раскатки
  хелпера правило молчит. Если доля ходит вокруг порога, работает тот же гаситель мигания,
  что у CPU и RAM.

  Фон по парку за первые часы почти нулевой: одна ошибка на 37 тысяч запросов на самой
  нагруженной ноде и одна на 1115 на маленькой. Через пару дней данных порог перепроверю.

## [1.4.57] - 2026-09-26

### Fixed
- Helper 0.11 находит nginx по процессам, а не по имени образа. nginx часто живет внутри
  образа приложения: так устроен, например, фронт самой панели, и счетчик его не видел.
  Теперь у каждого процесса nginx берется контейнер из его cgroup - докер это или под
  kubernetes, - и лог находится по нему. Для подов путь дает симлинк kubelet в
  /var/log/containers.
- Лог в stdout распознается надежно. В образе nginx access.log ведет в /dev/stdout, а
  оттуда в pipe, и ответ readlink зависит от образа: то /dev/..., то /proc/..., а в
  busybox фронта панели "/pipe:[816111754]". Такой лог молча пропускался. Теперь
  проверяется тип файла, а не путь.
- Код ответа перед запросом: так пишет loki-gateway (`204 "POST ..."`). Раньше такие
  строки шли без кода, и 5xx в них не считались бы вообще.

### Added
- Счетчик строк без распознанного кода ответа. Без него "5xx: 0" значило и "ошибок нет",
  и "формат лога незнакомый", а это противоположные вещи. В карточке сервера он показан
  под графиком ошибок.

Проверено прогоном на живых нодах: на докер-ноде нашелся фронт панели (815 запросов в
минуту), на ноде с k0s оба пода nginx, строки loki-gateway теперь с кодом.

## [1.4.56] - 2026-09-26

### Fixed
- Helper 0.10: счет по логам в 0.9 не работал бы нигде. В коде сведения карты логов
  переменная называлась log, а это встроенная функция awk - логарифм. Awk падал
  синтаксической ошибкой, карта логов получалась пустой, и счетчик молчал бы на всех
  нодах. На ноды 0.9 разъехаться не успел, так что никого не задело.

  Проверено вживую на ноде с k0s: карта собирается из /var/log/pods, два лога подов nginx
  посчитались (loki-gateway 132 запроса в минуту, фронт 12), имена подов на месте.

## [1.4.55] - 2026-09-26

### Added
- Ошибки 5xx считаются по access-логам, рядом с запросами. Синтетический монитор видит
  только "сайт открылся", а доля ошибок в 0.1-0.3% попадает в один запрос из трехсот и для
  него невидима - ровно столько давал сломанный DNS кластера балансеров, и заметили это по
  жалобе, а не по мониторингу. Helper 0.9 берет код ответа из той же строки лога, которую
  и так читал ради счета запросов, и шлет "всего / 5xx / 4xx" по каждому логу.

  Код ответа ищется тремя способами, потому что формат лога у всех свой: после кавычки с
  запросом (combined, в том числе внутри json-лога докера), отдельным полем через табуляцию
  (так пишет ingress-nginx) и как "status":503 в json-логах. Строка, в которой кода нет,
  считается только в общем числе запросов.

- Логи подов kubernetes тоже считаются. Раньше счетчик знал только хостовые файлы и
  json-логи докера, поэтому ноды с ingress-nginx показывали ноль логов: containerd кладет
  их в /var/log/pods. Теперь берутся и они, а в панели такой лог подписан не "0.log", а
  namespace и именем пода.

  В карточке сервера в разделе "Сеть" появился график "Веб-сервер, ошибок 5xx в минуту" с
  разбивкой по логам, в "Сервисах" у nginx доля ошибок рядом с потоком запросов. Алерт на
  рост доли будет следующим шагом: сначала надо посмотреть, какой у здоровых нод фон.

## [1.4.54] - 2026-09-24

### Added
- Алерт "Kubernetes: под не поднимается". Повод: на ноде ClickHouse и PostgreSQL лежали по
  семь часов - не нашлись секрет и TLS-сертификат, - и панель не сказала об этом ни разу,
  увидеть можно было только открыв раздел "Кубер". Теперь приходит сообщение вида
  "не поднимаются поды: default/postgres-0 (CrashLoopBackOff, 83 рестарта)".

  Считаются только поды, которые контроллер обязан держать живыми (Deployment, StatefulSet,
  DaemonSet, ReplicaSet). Поды Job и CronJob не считаются: иначе каждый упавший крон стал бы
  алертом, на одной ноде таких набралось 19 штук. Выдержка общая с остальными метриками,
  15 минут по умолчанию, так что обычный выкат не шумит. По парку из 26 нод под правило
  попали ровно четыре пода, все на одной ноде.

### Fixed
- Настроенный дамп-CronJob больше не прячет лежащую базу. postgres-0 семь часов не
  поднимался, а в карточке стояло "дамп уже настроен: CronJob ..." с зеленой галочкой:
  ветка про CronJob срабатывала раньше проверки подов. Теперь там написано, что под не
  запущен и по какой причине. Заодно поды, которые работают, но не готовы, считаются
  лежащими наравне с теми, что не стартовали.

## [1.4.53] - 2026-09-23

### Fixed
- Медленная докачка агента больше не показывается как отказ. На нодах за DPI бинарь в
  5.8 МБ набирается несколькими попытками по 10 минут, и каждая неудавшаяся попытка
  висела в "Требует действий" строкой "обновление агента отклонено" - панель звала чинить
  то, что чинится само: скачанное лежит на ноде, следующая попытка продолжает с того же
  места. Теперь такие ноды показывают прогресс в баннере обновления ("web-a: 59%
  (3.4 из 5.8 МБ)"), а в "Требует действий" попадают только настоящие отказы - чужая
  подпись, нет места, не сошелся хеш.

## [1.4.52] - 2026-09-23

### Fixed
- База в кубере, которая не поднялась, больше не выглядит процессом на хосте. Живой случай:
  ClickHouse на ноде шесть часов стоял в CreateContainerConfigError (не нашелся секрет),
  а панель такой под из аудита выбрасывала и писала "процесс на хосте" - по процессу
  оператора, который на ноде остается. Дальше она предлагала включить ему дамп, и пробный
  дамп падал на "не найден каталог со схемой ClickHouse". Теперь в карточке сказано, что
  под не запущен и по какой причине, а кнопки дампа у него нет: сначала надо поднять базу.
  Отработавшие поды Job (Succeeded, Failed) живыми базами по-прежнему не считаются.
- Агент 2.10: процесс оператора больше не считается базой. Ядро режет имя процесса до 15
  символов, и clickhouse-operator превращался в clickhouse-oper, то есть проходил проверку
  "начинается с clickhouse". Теперь имена, в которых есть -oper, export, postgrest, -backup
  или -proxy, базами не считаются.

## [1.4.51] - 2026-09-22

### Fixed
- Запросы в минуту считаются и у nginx в контейнерах. В 0.7 счет шел только там, где nginx
  пишет логи в файл на хосте, а это две ноды из двадцати: в образе nginx access.log это
  симлинк на stdout, и строки уходят в json-лог докера. Теперь helper 0.8 берет путь к нему
  у самого докера и считает его, домены к логу подставляет из конфига того же контейнера.
  Драйвер должен быть json-file, у local формат бинарный. В json-лог попадает и stderr,
  так что редкие строки ошибок nginx тоже попадут в счет. Логи, смонтированные с хоста,
  считаются как раньше.

## [1.4.50] - 2026-09-22

### Changed
- На графике "CPU, состав нагрузки" простой стал серо-синим вместо синего. Рядом с "юзером"
  получалось синее на синем: по стеку не читалось, где кончается занятая часть и начинается
  свободная, особенно на суточном окне. Остальные цвета прежние.

## [1.4.49] - 2026-09-18

### Added
- Запросы в минуту у веб-сервера: график, разбивка по доменам и наплыв в алерте. Байты
  наплыв показывают плохо: 2.3 млн переходов в сутки это редиректы по 300 байт, канал почти
  не шевелится, а процессор растет.

  Helper webserver-setup 0.7 раз в минуту смотрит, сколько строк добавилось в каждый
  access-лог nginx, и складывает это в запросы в минуту. Логи читаются только на длину, в
  панель уходят числа и домены из конфига, ни одной строки лога. Логи контейнерного nginx
  находятся по его bind-mount'ам. Обновлять агент не нужно: блок едет через report.d.

  В карточке сервера в разделе "Сеть" появился график "Веб-сервер, запросов в минуту" с
  разбивкой по доменам, в "Сервисах" у nginx строка с потоком и тремя самыми нагруженными
  доменами. Алерт по CPU и RAM теперь предпочитает запросы байтам: "запросов к веб-серверу
  x40 к обычному для этого часа". Помощник ставится плейбуком, до него алерт по-прежнему
  сравнивает трафик и соединения.

## [1.4.48] - 2026-09-18

### Added
- Алерт по CPU и RAM говорит, из-за чего сработал. Раньше приходило голое "CPU 92%", и
  дальше человек шёл на сервер искать причину руками. Живой случай: рекламная сеть залила
  2.3 млн переходов в сутки вместо обычных шести тысяч, разбор занял вечер, хотя всё нужное
  панель уже знала.

  Теперь в конце сообщения дописывается, кто ест ресурс и не наплыв ли это:
  "CPU 92% >= 90% - сверху php-fpm 73%, queue-worker 28%; трафик x50 и соединений x13 к
  обычному для этого часа". Процессы с одним именем складываются, у php-fpm полсотни
  воркеров. Норма считается по медиане того же времени за прошлые семь суток, поэтому
  вечерний пик наплывом не считается, а наплыв, который идёт вторые сутки, медиану не
  сдвигает. Сказать нечего - алерт выглядит как раньше.

### Changed
- Метрика, которая ходит вокруг порога, больше не спамит. Наплыв держится сутками, CPU то
  выше порога, то ниже, и на каждый заход приходила пара "сработало - отбой". Теперь после
  третьего захода за шесть часов приходит одно сообщение "CPU ходит вокруг порога, дальше
  молчу, пока не устаканится", и до конца серии по этой метрике тихо. Когда серия
  закончилась и метрика в норме, приходит короткий отбой. Считаются только заходы с нуля:
  рост диска с предупреждения до критического это не мигание, про него сообщают как прежде.

## [1.4.47] - 2026-09-18

### Added
- Ссылка на то, что открыто. Адрес в браузере не менялся никогда: какую бы карточку человек
  ни открыл, в урле оставалась главная, и отправить коллеге ссылку на монитор или сервер было
  нечем.

  Теперь адрес следует за экраном. Раздел это ?section=servers, открытая карточка -
  ?server=12, ?check=7, ?docker=3, ?kube=3, ?services=3, ?backup=3. Ссылку можно скопировать
  из адресной строки и отдать другому, положить в закладку или вывести на общий экран, а F5
  возвращает туда же. Параметры те же, по которым карточку открывают ссылки из алертов.

  Записей в историю браузера при этом не добавляется, кнопка "назад" работает как раньше.
  Если ссылка на раздел пришла тому, кому этот раздел закрыт, откроется главная.

## [1.4.46] - 2026-09-18

### Fixed
- Сервер с уже занятым именем больше не создается. В парке оказалось два stats-a: ту же
  ноду завели второй раз, и панель молча создала запись рядом с рабочей. Две записи с одним
  именем в списке не различить, метрики и алерты идут вперемешку, а вторая обычно пустая.

  Теперь занятое имя отклоняется с понятным сообщением, регистр и лишние пробелы отличием
  не считаются, то же самое при переименовании. В форме добавления занятое имя подсвечивается
  красным и кнопка "Создать" недоступна еще до нажатия. Если имя свободно, но адрес совпал с
  адресом другого сервера, форма предупреждает желтым и не мешает: за одним внешним адресом
  законно живет несколько нод.

## [1.4.45] - 2026-09-17

### Added
- Дополнительные пути в мониторе: сайт и его API на одном домене проверяются одним
  монитором. Часто главная страница это сам сайт, а /health проверяет API, и следить нужно
  за обоими. Второй монитор на тот же домен дублировал проверку сертификата и домена
  вместе с их алертами.

  В форме монитора появилось поле "Дополнительные пути", по одному на строку, например
  /health. Можно вставить и полный адрес того же сайта, панель сама оставит от него путь.
  Пути проверяются каждый цикл тем же способом, что и основной адрес: с панели, изнутри
  сервера или из локаций, с тем же ожидаемым кодом, заголовками и авторизацией. Ключевые
  слова относятся только к главной странице.

  Монитор падает, если не отвечает любой путь, и в алерте видно какой: "/health: сервис
  недоступен (HTTP 503)". Если недоступен основной адрес, пути не запрашиваются. В списке
  пути видны рядом с адресом, в карточке монитора у каждого пути свой статус, задержка и
  причина, а для проверки изнутри кластера еще и сервис, в который ходил агент. График
  времени ответа и сроки сертификата и домена остаются общими для монитора.

  Обновлять агент не нужно: для проверки изнутри сервера каждый путь уходит агенту
  отдельным заданием. "Проверить сейчас" ждет ответа по всем путям, прежде чем показать
  итог. Только что добавленный путь не считается упавшим, пока агент не прислал по нему
  первый результат.

## [1.4.44] - 2026-09-17

### Changed
- **Flux — отдельная вкладка в карточке кластера.** Ресурсы Flux были нижней частью вкладки
  «Сроки», под десятками сертификатов, и вкладка называлась «Сроки ⚠», когда вставала
  доставка. Теперь у Flux своя вкладка «Flux (N)», при сломанной доставке — «Flux ⚠ (N)» с
  числом ресурсов не в Ready. Внутри — предупреждение о вставшей доставке, сначала
  несработавшие ресурсы и фильтр по имени. Во «Сроках» остались только сроки сертификатов,
  kubeconfig и токенов.

## [1.4.43] - 2026-09-17

### Fixed
- **Включённые дампы больше не остаются без запуска.** Чем запускать дампы, helper решал
  один раз — при включении дампа: сервисом файлового бэкапа, если он есть на ноде, иначе
  своим таймером. Если сервис бэкапа потом убирали, дампы оставались привязаны к юниту,
  которого больше нет, и не запускались вовсе. Так дамп базы самой панели на одной из нод
  простоял два месяца. Helper backup-setup 0.29 проверяет это каждую минуту и пересобирает
  запуск, если нода изменилась: нет сервиса бэкапа — ставит свой таймер, появился сервис —
  переводит дампы на него. Каждая пересборка пишется в журнал (`kervax-backup`).

  Нужен helper backup-setup 0.29, ноды со старым видны в «Требует действий».

## [1.4.42] - 2026-09-17

### Fixed
- **Сломанный дамп на ноде без файлового бэкапа теперь алертит.** Проверка «дамп не
  снимается» сравнивала дамп со временем последнего бэкапа. На ноде без бэкапа сравнивать
  было не с чем, и сломанный дамп не давал ни алерта, ни предупреждения в карточке — а там
  он единственная копия базы. Теперь на такой ноде дамп считается сломанным, если свежего
  файла нет дольше двух суток с последнего дампа или с включения. Одиночный пропуск ночи не
  будит: следующей ночью дамп снимется сам.
  - Алерт тот же — «Бэкап: дамп СУБД не снимается», с теми же заглушками и правилами. Текст
    называет причину: «свежего дампа нет больше двух суток, а файлового бэкапа на ноде нет»
    или, на ноде с бэкапом, «бэкап идёт, а дамп не обновился».
  - Алерт о пропуске дампа из-за нехватки места теперь работает и на таких нодах.
  - В карточке базы сломанный дамп попадает в «Восстановимость под вопросом», а строка дампа
    помечена ⚠ вместо зелёной галочки.

## [1.4.41] - 2026-09-17

### Fixed
- **Карточка дампа на ноде без файлового бэкапа больше не обещает дамп «перед каждым
  бэкапом».** Если бэкапа на ноде нет, helper снимает дамп раз в сутки по своему таймеру,
  и копия остаётся только на этой ноде. Карточка базы писала «дамп снимает панель перед
  каждым бэкапом», а подсказка объясняла порядок «сначала дамп, затем restic» — которого на
  такой ноде нет. Теперь карточка говорит, что дамп снимается раз в сутки по своему таймеру
  (ночью, около 03:00 по времени ноды) и что копии за пределами ноды нет. На нодах с
  бэкапом текст прежний.

## [1.4.40] - 2026-09-17

### Changed
- **Дамп ClickHouse больше не требует пароля.** Дамп ClickHouse в Kervax — это схема:
  базы, таблицы, словари и представления в виде CREATE, данные таблиц не выгружаются. Раньше
  helper снимал схему, входя в базу пользователем default. Если у default есть пароль, а в
  окружении базы его нет, дамп не включался — так было с ClickHouse под clickhouse-operator.
  Helper backup-setup 0.28 читает схему из файлов, в которых её хранит сам ClickHouse
  (каталог `metadata`), и переводит в CREATE. В базу он не входит: пароль не нужен ни в
  панели, ни на ноде, и смена пароля дамп не сломает. Так работает ClickHouse в поде, в
  docker и на хосте; каталог данных берётся из конфига сервера.

  Дамп восстанавливается на чистом сервере через `clickhouse-client < файл`. Проверено на
  ClickHouse 24.8 и 26.7: таблицы, словари и представления совпали вместе с UUID. Базу на
  устаревшем движке Ordinary восстанавливают с `--allow_deprecated_database_ordinary=1`.

  В отличие от SHOW CREATE, файлы не скрывают пароли, прописанные в движках таблиц (MySQL,
  S3, источник словаря): в дамп они попадут как есть. Дамп доступен только root, как и сами
  файлы.

  Для ClickHouse в поде кнопка дампа появляется с helper backup-setup 0.28. Ноды со старым
  helper'ом видны в «Требует действий».

## [1.4.39] - 2026-09-17

### Changed
- **После «Поставить на мониторинг» мастер найденных доменов показывает итог.** Раньше
  добавленные строки просто пропадали из списка. Оставалась строчка «создано мониторов: 5»,
  пустой список, поле группы и «будет создано мониторов: 0» — что добавилось, а что нет,
  было не понять. Теперь вместо списка открывается итог:
  - какие домены поставлены на мониторинг и в какую группу;
  - как каждый будет проверяться: снаружи или изнутри сервера, с именем ноды;
  - ссылка на созданный монитор;
  - какие домены не добавлены и почему: уже на мониторинге или имя не годится.

  Если проверку изнутри просили, но домен уже не найден ни на одной ноде, это видно сразу:
  «снаружи — изнутри некому». Из итога можно вернуться к оставшимся доменам или закрыть
  мастер. Когда добавлять больше нечего, поле группы и кнопка добавления не показываются.

### Fixed
- **Вспомогательный текст в мастере доменов и в настройке дампов снова приглушён.** Стили
  ссылались на несуществующий цвет, поэтому вспомогательный текст выглядел как основной.
  Из-за этого, например, невыбранный вариант проверки не отличался от выбранного.
- **В светлой теме под ссылками и мелкими кнопками мастера больше нет серых плашек.**

## [1.4.38] - 2026-09-17

### Added
- **Сайт в Kubernetes за белым списком шлюза проверяется изнутри — без правки вайтлиста.**
  Такой сайт публикует шлюз (Envoy Gateway, ingress). На localhost шлюз не слушает, поэтому
  проверка изнутри получала «порт закрыт». Сама нода в вайтлист не входит и получала 403,
  панель снаружи тоже. Раньше помогало только добавить адреса в белый список. Агент 2.9 в
  таком случае идёт по маршруту кластера (HTTPRoute или Ingress): находит сервис, который
  обслуживает этот домен и путь, и спрашивает его напрямую. Сертификат снимает с самого
  шлюза TLS-рукопожатием — белый список отказывает только на уровне HTTP. Если шлюз не
  принимает соединения, сайт считается недоступным, даже когда приложение отвечает.
  В сообщении проверки видно, каким путём она прошла: «HTTP 200 · 2 мс · сервис
  default/api-gateway:8080 в обход шлюза». Куда идти, агент решает сам по объектам кластера:
  панель присылает только адрес сайта и не может направить агента на произвольный адрес.

  Агент 2.9 — обновление через «Серверы» (canary, затем все ноды). Мастер найденных доменов
  проверяет изнутри тем же путём.

## [1.4.37] - 2026-09-15

### Changed
- **Дамп базы в поде kubernetes включается одной кнопкой, без манифестов.** Раньше для СУБД
  в поде панель печатала CronJob. Имена сервиса и подов в нём выводились из имени пода,
  поэтому манифест приходилось сверять и править руками, а после передеплоя он мог перестать
  попадать в базу. Теперь у такой базы та же кнопка «включить дампы», что у docker-контейнера.
  Дамп снимает helper на ноде через `kubectl exec` с админским доступом самой ноды: k0s, k3s,
  microk8s или kubeadm с admin.conf. Имена подов нигде не хранятся: цель дампа — StatefulSet,
  Deployment или DaemonSet, а живой под helper находит заново при каждом запуске. Логин и
  пароль берутся из окружения самой базы, как у контейнеров. Поддерживаются PostgreSQL,
  MySQL/MariaDB, ClickHouse, Redis и RabbitMQ. Если на ноде так нельзя — нет доступа к
  кластеру или helper старый, — в карточке базы написано почему.

### Fixed
- **Оператор базы не считается базой.** Под clickhouse-operator числился вторым ClickHouse и
  получал свою находку «нужен дамп». Операторы, как и экспортеры, теперь пропускаются.
- **Понятная причина, если ClickHouse требует пароль.** Проверка перед включением дампа
  выводила хвост ответа сервера с советом удалить файл пароля. Теперь сказано прямо: базе
  нужен пароль, а в её окружении его нет.
- **Дамп MariaDB 11 из контейнера.** В образе mariadb:11 больше нет `mysqldump`, поэтому дамп
  берёт `mariadb-dump`, когда он есть.

  Helper backup-setup 0.27 — на ноды выкатывается плейбуком `kervax_helpers.yml`.

## [1.4.36] - 2026-09-15

### Added
- **Свои бэкапы по cron больше не «не видно».** Задание без метрик панель раньше оценить не
  могла: когда оно отработало и чем закончилось, было неизвестно. Теперь helper узнаёт это
  сам — ничего не меняя на ноде и не трогая скрипты бэкапа:
  - запуски берутся из журнала cron: время старта каждого прогона;
  - итог — из файла-отметки, который пишет сам скрипт (например, `backup.json` с `ok` и
    временем), или из снимка, который `restic backup` сохраняет в свой кэш;
  - каталог дампов и отметку helper находит, разбирая переменные скрипта и подключаемый им
    конфиг (`DEST="${BACKUP_DIR:-$APP/backups}"`). Скрипт при этом не запускается, а наружу
    уходят только пути: адреса репозиториев и пароли из конфига не покидают ноду.

  В карточке видно, чем подтверждён итог: отметкой скрипта, снимком restic или свежим файлом
  в каталоге бэкапа. Если видны только запуски, задание помечено «запускается».
- **Алерт на новые виды поломок:** скрипт отметил провал; запуск прервался, не записав итог;
  задание с restic отработало, но снимка не сохранило; cron не запускал задание дольше двух
  интервалов расписания. «Запускается» без итога алертом не считается.

  Helper backup-setup 0.26 — на ноды выкатывается плейбуком `kervax_helpers.yml`.

## [1.4.35] - 2026-09-15

### Changed
- **Карточка сервера — целиком вход в него.** На «Серверах» открывали только имя с
  адресом: при наведении на карточку ничего не подсвечивалось, а клик по нагрузке
  справа не делал ничего. Теперь вся карточка подсвечивается и открывает сервер по
  клику или Enter. 🔥, чекбокс в режиме «Выбрать» и ручка переноса работают как раньше.
  Если выделять текст, например IP, карточка не открывается.
- **Наведение на карточки серверов видно.** Прежняя подсветка отличалась от фона на пару
  единиц яркости. Теперь у карточки при наведении проступает рамка и лёгкий тон акцента —
  так же в «Докере», «Кубере», «Сервисах» и «Бэкапах».

## [1.4.34] - 2026-09-15

### Added
- **Мастер найденных доменов проверяет сайты перед добавлением.** Раньше мониторы
  заводились вслепую: открывается ли сайт панели, было видно только по красному монитору,
  а сайт за белым списком снаружи не виден вовсе. Теперь при открытии мастера каждый
  новый домен проверяется дважды: снаружи — панелью, так же как его будет проверять
  монитор, и изнутри сервера, где домен найден, — агентом. В строке домена два варианта
  с итогом, например «снаружи ✓ 142 мс» и «изнутри ✗ порт закрыт»; полная причина — в
  подсказке. Выделенный вариант получит монитор. По умолчанию выбран внешний, а если
  снаружи сайт не открылся, но открылся изнутри, — внутренний. Вариант переключается
  щелчком. Над списком сводка: сколько доменов открывается снаружи, сколько только
  изнутри и сколько не открывается. Кнопка «выбрать доступные» отмечает домены с рабочим
  вариантом.
- **Это разовая проверка, а не мониторинг.** Итог хранится 12 часов: повторное открытие
  мастера показывает его и не шлёт к сайтам новых запросов. Перепроверить можно ссылкой
  в сводке. Изнутри проверка идёт тем же путём, что «Проверить сейчас» у локального
  монитора: агент обращается только к localhost. Обновлять агенты не нужно.

### Fixed
- **Ссылки-кнопки не пропадают при наведении.** Общий стиль кнопок заливал их синим, и
  синий текст на синем фоне исчезал — например, «ненужных: 188» в том же мастере.

## [1.4.33] - 2026-09-14

### Fixed
- **Включение дампа показывает ход работы, а не висит.** Пробный дамп на крупной базе
  занимает десятки секунд, и всё это время под кнопкой была одна неподвижная фраза.
  Непонятно было, делается что-то или нет, ждать или нажимать снова. Теперь в карточке
  базы идёт полоса с настоящими этапами: команда отправлена на сервер, сервер проверяет
  доступ к базе (с названием проверки), подтверждение в отчёте сервера. Рядом счётчик
  секунд. Этапы переключают статусы команды и появление результата в отчёте, а не таймер.
  Полоса доходит до конца, только когда этап действительно завершён. Карточка становится
  зелёной, как только новое состояние пришло с сервера. Раньше после «готово» ещё до 15
  секунд висела кнопка «включить дампы», как будто ничего не произошло. Пока идёт
  команда, остальные действия с дампами недоступны. Выключение дампа показано так же.
- **Ответы сервера на русском.** Helper'ы на нодах отвечают по-английски, и после
  «включить дампы» панель выводила «OK pg dumps enabled -> …». Известные ответы о дампах,
  бэкапе, restic и rest-server теперь переводятся на язык интерфейса. Незнакомый текст,
  например сырая ошибка pg_dump, показывается как пришёл.

## [1.4.32] - 2026-09-14

### Fixed
- **Застывшие сведения о своих бэкапах не превращаются в ложные алерты.** Helper обновляет
  их раз в 5 минут. Если он перестал запускаться, панель через двое суток сочла бы
  исправные бэкапы протухшими. Теперь сведения старше трёх часов считаются неизвестными:
  алертов по ним нет, в карточке написано, что helper на ноде не запускается. Покрытие
  баз при этом остаётся.
- **Чистка репозиториев не считается бэкапом.** Задания prune, forget, ротации и проверки
  без собственно бэкапа поиск теперь пропускает. На бэкап-сервере панель и так следит за
  ротацией сама. Раньше такое задание засчитывалось файловым бэкапом ноды, потому что
  путь репозитория содержал «/backup». Каталоги вида DST_DIR теперь распознаются, и
  свежесть их файлов видна.

  Helper backup-setup 0.25.

## [1.4.31] - 2026-09-14

### Added
- **Панель видит бэкапы, настроенные без неё, и следит за их работой.** Сервер обычно
  приходит в панель уже со своими бэкапами: pg_dump по крону, таймер с дампом, ансибл-роль,
  которая пишет метрики. Панель их не видела и звала «нужен отдельный дамп» там, где дамп
  годами снимает своя роль. Переделывать работающие бэкапы под панель незачем, поэтому
  теперь она находит их сама и ничего на ноде не меняет.

  - Helper backup-setup раз в 5 минут ищет бэкапы в трёх местах. Метрики node_exporter
    дают успех, время и размер по каждой базе. У systemd-таймеров берутся результат и время
    последнего прогона. У cron-заданий смотрится свежесть файлов бэкапа и лога. С ноды
    уходят только имена, расписания, времена, размеры, пути и имена контейнеров. Командные
    строки и тела скриптов, где бывают пароли, остаются на ноде.
  - В «Бэкапах» у сервера появился блок «Свои бэкапы на ноде»: статус, последний успех,
    размер, базы и откуда взят статус. Нода со своим файловым бэкапом (restic, borg, rsync)
    больше не числится «без бэкапа».
  - Новый алерт «Бэкап: свой бэкап не отрабатывает» срабатывает, если последний прогон
    упал, успешного прогона давно не было или таймер выключен. Такой же пункт появляется
    на главной.
  - Пункт «нужен отдельный дамп» закрывается сам, если свой бэкап снимает именно эту базу,
    то есть задание ссылается на её контейнер. Дамп одной postgres не закрывает вторую на
    той же ноде.
  - Если поиск ошибся или скрипт больше не нужен, у задания есть кнопка «не отслеживать».
  - Агент 2.8 пересылает панели блоки хелперов как есть. Следующим функциям такого рода
    новый агент уже не понадобится.

  Агент 2.8, helper backup-setup 0.24, миграция 0072.

## [1.4.30] - 2026-09-14

### Fixed
- **Превью логотипа в «О панели» больше не выезжает за край окна.** Колонка превью не
  могла стать уже самой картинки, и широкий логотип выталкивал превью светлой темы
  вправо за пределы окна, а с плашкой ещё дальше. Теперь логотип в превью
  пропорционально ужимается по ширине колонки.

## [1.4.29] - 2026-09-14

### Changed
- **Свой логотип сам подстраивается под тему, как родной.** Логотип рисуют под
  один фон, обычно белый. На тёмной теме его тёмная надпись тонула, а светлая плашка
  под ней выглядела наклейкой. Теперь панель перекрашивает при показе только те цвета,
  которые плохо читаются на фоне темы. Нейтральные цвета (надпись, контур) уходят в тон
  тексту панели, фирменные сохраняют оттенок и насыщенность, а светлота меняется ровно
  до читаемости. Остальные цвета не трогаются. Логотип acme на тёмной теме:
  светлая надпись и чуть более светлый синий знак, на светлой — как есть. Белый
  логотип на светлой теме так же темнеет.

  - SVG перекрашивается по цветам, PNG и WebP — по пикселям.
  - Картинку со своим фоном и объёмную (фото, градиенты) не перекрашиваем, чтобы не
    испортить: для неё остаётся плашка.
  - Файл хранится один, перекраска считается при показе и не отстаёт от логотипа,
    когда его заменят. Перезаливать ничего не нужно.
  - Отдельный вариант для тёмной темы по-прежнему можно загрузить, если у логотипа
    есть своя версия для тёмного фона. Его цвета тоже подстраиваются, так что
    загруженный по ошибке тёмный вариант не пропадёт на тёмном фоне.
  - Настройка «Подложка» стала «Оформлением»: авто (подстроить под тему), всегда на
    плашке или как есть. Превью в «О панели» считается тем же кодом, что и шапка.

## [1.4.28] - 2026-09-14

### Fixed
- **Свой логотип больше не сидит на белой плашке там, где она не нужна.** Панель
  подкладывала плашку под тёмный логотип на обеих темах. На тёмной без неё тёмную
  надпись действительно не видно, а на светлой логотип и так читается, и белая карточка
  выглядела наклейкой. Живой случай: логотип acme с почти чёрной надписью.
  Теперь плашка решается отдельно для каждой темы: на светлой её получает только
  картинка со своим фоном. Уже залитые логотипы разбираются заново сами, перезаливать
  ничего не нужно.

### Added
- **Вариант логотипа для тёмной темы.** Вместо плашки на тёмной теме можно показать
  светлую версию логотипа: загрузить её отдельным файлом или сделать одной кнопкой из
  SVG. Очень тёмные цвета надписи становятся белыми, фирменные остаются. Результат
  виден в превью до сохранения.
- **Настройки логотипа сохраняются без повторного выбора файла.** Раньше поменять
  подложку или подпись можно было, только заново выбрав тот же файл.

## [1.4.27] - 2026-09-13

### Fixed
- **Ручная проверка через агента больше не может выглядеть как молчание агента.** Пока
  свежий ручной результат перекрывает старый плановый ответ, время последнего ответа
  агента не обновлялось. При задержке одного отчёта планировщик мог решить, что агент
  замолчал, и на пару минут покрасить живой сайт. Теперь время обновляется с каждым
  отчётом, а данные берутся из ручной проверки.
- **TCP-монитор с галочкой «проверять изнутри» получает понятный ответ.** Изнутри
  сервера агент проверяет только HTTP, и «Проверить сейчас» так и пишет, а не выдаёт
  непонятную ошибку разбора адреса.

## [1.4.26] - 2026-09-13

### Fixed
- **«Проверить сейчас» отвечает сразу и однозначно: работает сайт или нет.** Нажатие
  молча писало результат в журнал, и понять, что произошло, было нельзя. Живой случай:
  у сайта с проверкой изнутри сервера монитор после нажатия зеленел, в карточке рядом
  висел инцидент «идёт сейчас», полоса статуса была наполовину красной, а на главной
  стояло красное «Проблемы: 0». Кнопку нажали двадцать раз подряд.

  - **Вердикт всплывает поверх карточки.** Крупно: работает, работает с замечаниями,
    не работает или проверить не удалось. Ниже причина и откуда проверяли: из панели
    или изнутри сервера. Успех через несколько секунд скрывается сам, сбой остаётся,
    пока его не закроют. Пока проверка идёт, кнопка крутится и повторно не нажимается.
  - **Сайт, который проверяет агент, по кнопке тоже проверяет агент.** Раньше ручная
    проверка шла из панели, туда, куда монитор не ходит. Панель в белом списке
    получала «работает», агент изнутри видел сбой, и через минуту всё снова краснело.
    Теперь панель просит у агента свежую проверку и ждёт ответ. Агент 2.7 отвечает за
    секунды, более старый присылает ответ со следующим отчётом, до 15 секунд. Если
    сервер не на связи или агент не ответил, так и написано, а статус не меняется.
  - **Ручная проверка ведёт инциденты так же, как плановая.** Успех закрывает
    инцидент и присылает отбой, если о падении уже написали. Сбой открывает инцидент,
    но алерт не шлёт и счётчик «N неудачных подряд» не двигает: порог означает минуты
    простоя, а не три нажатия. Свежий ручной результат не перебивается старым
    плановым ответом агента, который тот повторяет до следующей своей проверки.
  - **Полоса статуса в карточке показывает всё выбранное окно.** Часы без проверок
    видны пустыми. Раньше у нового монитора два интервала растягивались на всю
    ширину, и один сбой из двадцати проверок выглядел как полдня простоя.
  - **«Проблемы» на главной считают только то, что лежит сейчас.** Открытые
    инциденты видны отдельной строкой и больше не красят «Проблемы: 0».
  - **Выключенный монитор закрывает свой открытый инцидент.** Иначе его некому было
    закрыть, и «1 откр. инцидентов» висело бы на главной вечно.
- **Правильная подсказка, когда изнутри сервера порт закрыт.** «Отказано в соединении»
  на localhost — это не белый список, а веб-сервер, который слушает только внешний
  адрес (так бывает у ingress в Kubernetes). Панель советовала добавить 127.0.0.1 в
  белый список, то есть чинить то, что не сломано. Теперь она прямо пишет, что
  локальная проверка здесь не сработает. Подсказка про белый список осталась для
  обрыва уже принятого соединения. У несостоявшегося запроса больше нет «0 мс» в
  журнале, и он не тянет вниз график времени ответа.
- **Снятая галочка «проверять изнутри» снимает и задание с агента.** Привязка к ноде
  оставалась, и агент ещё долго проверял сайт, который панель уже проверяет сама.

  Агент 2.7, миграция 0071.

## [1.4.25] - 2026-09-13

### Changed
- **Все графики в том же виде, что состав процессора.** Плотный стиль Grafana был
  только у процессора, остальные графики оставались бледными линиями на тёмном
  полотне, и страница сервера выглядела наполовину переделанной.

  - **Заливка плотная у всех графиков**: частота, температура, сеть, диск,
    соединения, сокеты, буфер записи, своп. Цвет несёт смысл, бледная заливка
    читалась выцветшей.
  - **Палитра Grafana везде**, в порядке оттенков Node Exporter Full, — соседние
    ряды не сливаются, цвета узнаются с первого взгляда.
  - **Память — стек до ста процентов**, как процессор: занятое оранжевым, кэш
    жёлтым, свободное синим до самого верха.
  - **Где рядов много, крупные рисуются позади мелких.** Иначе плотная заливка
    большого ряда закрывала бы остальные целиком. Легенда и подсказка при этом
    остаются в исходном порядке. У графиков с множеством рядов — ядра, интерфейсы —
    заливка чуть легче, чтобы слои оставались различимы.

## [1.4.24] - 2026-09-13

### Fixed
- **Деплой сайта больше не поднимает ложный «агент не присылает результат».** Сайты
  проверялись изнутри ноды, их домены панель берёт из меток контейнеров. Список
  собирается раз в 15 минут и смотрел только работающие контейнеры. Compose при
  деплое сначала создаёт новый контейнер и лишь потом запускает его — сбор, попавший
  в эти секунды, видел старый уже остановленным, а новый ещё не запущенным. Домены
  выпадали из списка до следующего сбора, мониторы теряли ноду, и через четыре минуты
  на живые сайты приходил красный алерт, а через пятнадцать — восстановление.

  Закрыто с двух сторон. Хелпер `webserver-setup` (0.6) читает метки и у только что
  созданных и перезапускающихся контейнеров. А панель больше не отвязывает монитор
  от ноды из-за одного неполного сбора: пока нода на связи, привязка держится полчаса,
  то есть два полных цикла, и агент продолжает проверять. Переезд сайта на другую
  ноду при этом срабатывает сразу — там домен виден, ждать нечего. Второй слой
  прикрывает и остальные случаи того же рода: `down`/`up` вместо пересоздания,
  упавший сбор, таймаут Docker.

## [1.4.23] - 2026-09-13

### Fixed
- **Выделение участка на полноэкранном графике ломало картинку.** Выделяешь мышью
  полчаса в прошлом — и после конца участка все линии отвесно падали в ноль и шли
  по нулю до текущего момента, а ось растягивалась на время, которого никто не
  выделял.

  Причин было две, и сработали они вместе. Хвост пустого времени, который
  показывает провал у замолчавшей ноды, дотягивался до «сейчас» даже у участка в
  прошлом — теперь он доходит до конца выделенного окна. А пропуски в ряду
  рисовались нулём, поэтому пустота выглядела как простой процессора. Теперь
  пропуск рвёт линию и заливку, в подсказке на его месте прочерк, а простой в
  составе процессора тоже пропускается там, где замера не было, — иначе на месте
  дыры вставала бы полоса «сто процентов свободно».

## [1.4.22] - 2026-09-13

### Changed
- **Графики в духе Grafana.** Прежний вид выглядел бледно: мягкие полупрозрачные
  заливки на подложке темнее окна, редкая сетка, скруглённые карточки. Оформление
  подобрано на живых графиках, а за образец взят Node Exporter Full.

  - **Состав процессора — стек до ста процентов вместе с простоем**, в палитре
    Grafana: система жёлтая, пользовательское время синее, ожидание диска красное,
    прерывания оранжевые, простой синий. Видно не только чем занят процессор, но и
    сколько его свободно, и привыкшему к Grafana глаз не спотыкается о легенду.
  - **Сетка частая и сплошная**, на шкале процентов — деление на каждые десять.
    Это линейка, по которой значение читается без наведения курсора.
  - **Заливка по характеру графика.** У стека плотная: площади делят полотно, и
    цвет несёт смысл. У независимых линий — ядра, частота, сеть — лёгкая, иначе
    слои ложатся друг на друга тёмной кашей.
  - **Полотно плоское**, малый радиус, без теней, компактные поля, мелкие подписи,
    легенда прижата к графику.

### Fixed
- **Графики на странице сервера были тусклее раскрытых на весь экран.** Одним и тем
  же классом `chart-grid` назывались две вещи: линии сетки внутри графика и
  контейнер со всеми карточками. Правило сетки задевало контейнер, и
  полупрозрачность ложилась разом на все графики вместе с подписями. Сетка теперь
  адресуется только как линии графика. Заодно подложка карточки сравнялась с фоном
  окна: заливки полупрозрачные, и на тёмной подложке те же цвета тускнели.

## [1.4.21] - 2026-09-12

### Reverted
- **Откат 1.4.20.** Сглаживание линий и карта ядер вместо графика «по ядрам» решали
  не ту задачу: речь шла об оформлении графиков, а не о способе показа данных.
  Вернули прежнее поведение целиком, включая рисование пропусков.

## [1.4.19] - 2026-09-12

### Fixed
- **Очистка репозитория ждёт своей очереди, а не падает от встречи с бэкапом.**
  Клиентский бэкап и серверная очистка приходят к одному репозиторию, и restic
  разводит их эксклюзивным локом. Расписания рано или поздно пересекаются: бэкап
  начался в 03:33, очистка в 03:35 — и prune падал с «repository is already locked»,
  ставил success=0 и поднимал алерт «prune упал». Чистить было нечего ровно две
  минуты, а выглядело как поломка, которая сама «решалась» к следующему запуску и
  возвращалась на следующий день.

  Хелпер `backupserver-setup` (0.22) теперь ждёт освобождения до двадцати минут.
  Там, где restic умеет `--retry-lock` (0.16 и новее), ждёт сама команда; на старых
  версиях скрипт ждёт сам, глядя на список локов, и пишет в лог, сколько прождал.

## [1.4.18] - 2026-09-09

### Changed
- **Форма монитора: сверху только то, без чего не обойтись.** Чтобы завести сайт,
  нужны имя и адрес, а форма показывала сразу всё: интервалы, пороги, повторы, коды
  ответа, слова-маркеры, аутентификацию, заголовки, сроки сертификата и домена,
  мьюты. Полтора экрана полей с рабочими умолчаниями, среди которых терялись два
  обязательных.

  Осталось видимым: название, тип, адрес, группа, откуда проверять и выключатель.
  Всё прочее — под строкой «тонкая настройка». У монитора, где что-то уже отличается
  от умолчаний, она раскрыта сразу: человек открыл карточку именно из-за них.

- **«Откуда проверять» стало одним выбором вместо двух галочек.** «Проверять локально
  с самого сервера» и «Проверять из локаций» стояли в разных концах списка, хотя
  отвечают на один вопрос. Теперь это переключатель из трёх положений: с панели,
  изнутри сервера, из локаций, — с пояснением к выбранному.

  Вместе они не имели смысла и раньше: сайт, закрытый снаружи белым списком, ради
  которого и нужна проверка изнутри, из локаций не увидит никто, и монитор получал
  вечную «частичную доступность». Теперь это исключено и на бэкенде, а не только в
  форме.

## [1.4.17] - 2026-09-09

### Fixed
- **Локальная проверка называет причину TLS-ошибки, а не одну на все случаи.** Любая
  x509-ошибка изнутри объявлялась одним и тем же: «похоже, сайт работает только по
  HTTP — укажите http:// в адресе монитора». Для самоподписанного сертификата это
  верно, а для истёкшего — вредный совет: панель предлагала переписать адрес монитора
  там, где надо выпускать новый сертификат.

  Теперь причина разбирается: истёк (с датой, вынутой из самой ошибки), ещё не начал
  действовать, выписан на другое имя, подписан неизвестным центром. Совет про схему
  остался только у последнего случая, ради которого и писался.

  Заодно поправлена плитка сертификата. У истёкшего рукопожатие обрывается раньше,
  чем агент успевает снять срок, и в карточке висело «сертификат не отдан» или старое
  «сайт недоступен (таймаут)». Теперь там причина и, если она известна, дата.

## [1.4.16] - 2026-09-09

### Fixed
- **Галочка «все базы этой ноды бэкаплю сам» не показывала, что нажалась.** Клик
  проходил и сохранялся, но флажок оставался в прежнем положении: изменение
  обнаруживалось, только когда окно закрывали и открывали снова. Естественная реакция
  на это — нажать ещё раз, то есть отменить то, что уже применилось.

  Причин было две. Окно с находками аудита держало копию сервера, снятую в момент
  открытия, поэтому обновление списка его не касалось: теперь оно хранит только
  идентификатор и берёт сервер из свежих данных. И сам флажок теперь показывает
  выбранное сразу, не дожидаясь ответа сервера, а если сохранить не удалось —
  возвращается обратно.

## [1.4.15] - 2026-09-09

### Fixed
- **Истёкший TLS-сертификат в секрете ломает всё сейчас, а не «при рестарте пода».**
  Алерт обещал будущую поломку: «сломается при рестарте пода — обновите или удалите».
  Для главного случая это неправда. Секрет, на который ссылается ingress или Gateway,
  контроллер читает сам и отдаёт клиентам как есть, поэтому браузер показывает ошибку
  сертификата сразу, задолго до всякого рестарта.

  Теперь пишем как есть: «TLS уже не проходит проверку — обновите или удалите».
  Обещание поломки осталось только там, где оно верно: для срока, который ещё не
  наступил.

- **Истёкшее и истекающее различаются иконкой.** Оба случая шли под ⏳, хотя это
  разные новости: одно — напоминание, второе — уже случившаяся поломка. У истёкшего
  теперь ⛔, видно с первого взгляда на ленту.

## [1.4.14] - 2026-09-09

### Changed
- **Алерт о сроках Kubernetes стал короче на треть.** Сообщение занимало три строки,
  и две из них объясняли, почему кластер ещё жив: «кластер жив — значит секрет сейчас
  никто не перечитывает, но при рестарте пода сломается то, что им пользуется». В
  телефоне это читается как стена текста, а нужное — что именно, где и что делать —
  тонет в ней.

  Осталось две строки: что и где сверху, срок и следующий шаг снизу, через точку.
  Советы сокращены до одной строки каждый: «сломается при рестарте пода — обновите
  или удалите» вместо абзаца. Смысл прежний, вопрос «почему тогда всё работает»
  по-прежнему закрыт, но одной фразой.

  Прежний трёхстрочный текст записан в список устаревших умолчаний, так что панели,
  где его не меняли руками, перейдут на новый сами.

## [1.4.13] - 2026-09-08

### Fixed
- **Карточка недоступного сервера больше не выглядит живой.** Нода молчала
  двенадцать минут, а карточка показывала бодрые проценты, полные графики и время,
  которое остановилось на последнем отчёте. Единственным намёком было «обновлено 12
  мин назад» мелким шрифтом в общей строке меты.

  Причин было две. Ось графика идёт по точкам, а не по времени, поэтому она
  заканчивалась там же, где обрывались данные: часы на подписях замирали, а линия
  доходила до правого края, как у работающей ноды. И нигде не было сказано прямо,
  что сервер не отвечает.

  Теперь в хвост графика дорисовывается пустое время, и провал видно сразу: линия
  обрывается там, где нода замолчала. Хвост не длиннее самих данных, иначе при
  недельном молчании всё сжалось бы в точку у левого края. А под именем сервера
  появилась полоса «Сервер недоступен» с тем, сколько агент молчит, и прямым
  указанием, что цифры ниже — последние снятые, а не текущие.

## [1.4.12] - 2026-09-08

### Fixed
- **Репозиторий, который сервер не чистит, больше не выглядит ухоженным.** У части
  репозиториев на бэкап-серверах нет своего prune-скрипта: их ротацию когда-то
  описывал общий конфиг прошлого поколения. Панель читает его, чтобы показать
  политику хранения — и показывала её как действующую, хотя запускать этот конфиг
  давно некому, а пароли в нём к репозиториям уже не подходят.

  Строка о ротации у таких репозиториев просто отсутствовала, а политика рядом
  оставалась: выходило, что старое вычищается по ней. Теперь на этом месте стоит
  «сервер не чистит», а подсказка объясняет, что политика показана из старого
  конфига и убирает старое разве что сам клиент. В парке таких репозиториев
  тридцать, и у большинства ротация со стороны клиента действительно работает.

## [1.4.11] - 2026-09-08

### Added
- **Мёртвая ротация видна на вторые сутки, а не через восемь месяцев.** Алерт
  «ротация встала» ловил единственный признак: старейший снапшот пережил свою
  политику. Признак верный, но медленный — при keep-monthly 6 он терпит 231 день,
  а диск активного бэкап-сервера кончается за недели. Ровно это и случилось: очистка
  стояла восемь дней, плюс терабайт данных, трое суток до отказа, и всё зелёное.

  Добавлен быстрый признак: снапшотов больше, чем оставляет политика, и при этом ни
  один прогон ничего не удаляет. Нужны оба условия. Переполнение само по себе
  законно, потому что forget группирует по host и тегам, и репозиторий с двумя
  клиентами держит два комплекта — но там ротация живая и что-то удаляет каждый
  прогон. Ноль удалений подряд означает, что она встала, сколько бы групп в
  репозитории ни было, и число групп панели знать не нужно.

  Срабатывает не раньше трёх суток подряд: единичный лок на репозитории или прогон,
  которому нечего было удалять, тревоги не поднимут. Алерт тот же самый
  («Бэкап-сервер: ротация встала»), в тексте теперь видно число снапшотов и
  политику, по которой их должно быть меньше.

## [1.4.10] - 2026-09-08

### Fixed
- **Пустая политика, а не keep-last, отключает очистку.** Предохранитель в
  сгенерированном скрипте prune смотрел на один флаг `--keep-last` и пропускал
  forget/prune, если тот меньше единицы. Скрипты прошлого поколения этот флаг
  вообще не передавали — они прекрасно ротировали по keep-daily/weekly/monthly, —
  поэтому при регенерации в шаблон попадал `--keep-last 0`, и очистка вставала.
  Молча: скрипт при этом рапортовал `success=1`, а алерт на мёртвую ротацию ждёт,
  пока старейший снапшот переживёт свою политику, то есть месяцами.

  На боевом бэкап-сервере так встала ротация 21 репозитория из 22: за восемь дней
  плюс терабайт данных и ни одного удалённого снапшота, до заполнения диска
  оставалось трое суток.

  Теперь prune пропускается, только если НЕ задан ни один keep-*: это и есть та
  защита от forget, сносящего всё, ради которой предохранитель писался.
  `keep-last 0` при живых keep-daily/weekly/monthly — обычная политика, restic
  такую отрабатывает. Версия backupserver-setup 0.21, панель покажет ноды, где
  helper пора обновить.

## [1.4.9] - 2026-09-08

### Fixed
- **Сводка о непокрытом ловила минутные состояния.** Пришло «Docker без доступа,
  нужен read-only proxy», а в панели такого пункта нет: пока читаешь сообщение,
  докер уже поднялся. Оказалось, на ноде в ту минуту перезапускался сам демон
  (обновление пакета), и агент честно видел «докер есть, доступа нет» — а прокси
  при этом стоял и работал.

  Сводка считалась по мгновенному срезу последнего отчёта. Теперь панель помнит,
  с какого момента наблюдает каждую нехватку, и берёт в сообщение только то, что
  держится больше часа. Перезапуск демона, ребут ноды и прочие минутные состояния
  до сводки не доходят. Отметки живут в состоянии сервера и пишутся только при
  изменении набора: на спокойном парке это ноль записей.

## [1.4.8] - 2026-09-07

### Fixed
- **Новый локальный монитор больше не открывает инцидент на ровном месте.**
  Поставил галочку «проверять локально» — и монитор минуту горел красным с
  сообщением «проверять локально некому: ни один сервер парка не обслуживает этот
  домен», обнулял суточный аптайм и заводил инцидент, после чего зеленел сам.

  Причин было две. Привязка монитора к ноде пересчитывалась ПОСЛЕ проверок, хотя
  комментарий в коде обещал обратное, поэтому первый цикл всегда шёл без ноды.
  И даже с правильным порядком результата не могло быть: задание агент забирает
  своим следующим отчётом, а присылает ещё одним, то есть до двух минут.

  Привязка теперь считается первой стадией цикла, а у монитора появилась отметка
  времени привязки. Пока идёт прогрев (три интервала, но не меньше трёх минут) и
  агент ещё ни разу не ответил, панель просто ничего не пишет: ни точки в полосе,
  ни инцидента. После прогрева молчание снова считается падением — с прежним
  текстом, отличающим «проверять некому» от «агент не отвечает».

## [1.4.7] - 2026-09-06

### Changed
- **Инциденты и журнал в карточке монитора — за выбранное окно.** Списки всегда
  показывали последние записи независимо от периода: открываешь живой сайт с
  зелёной полосой и стопроцентным аптаймом за сутки, а под графиком — красный
  инцидент четырёхдневной давности и экран одинаковых строк об ошибке
  сертификата. Проблемы давно нет, но выглядит это так, будто она идёт сейчас.

  Теперь переключатель 24ч/7д/30д управляет и этими списками, как графиком и
  полосой статусов. То, что старше окна, прячется под строкой «показать прежние»
  с числом записей — история никуда не делась, просто не встречает первой.
  Если в окне чисто, панель так и пишет: за 24 ч инцидентов не было, последний
  был тогда-то. Незакрытый инцидент считается свежим всегда, даже начавшийся
  месяц назад: он идёт сейчас, и прятать его нельзя.

## [1.4.6] - 2026-09-04

### Added
- **Сводка «появилось новое без покрытия» — раз в сутки.** Состав ноды агент
  пересобирает на каждом отчёте, поэтому поднятый позже Postgres, появившийся
  Docker или свежий кластер панель замечает сама, в течение минуты. Но говорила
  она об этом только пунктом в «Требует действий», а пока туда не заглядывают,
  новая база стоит без инвентаря, докер — без контейнеров, кластер — без сроков:
  мониторинг вроде есть, а половины его нет.

  Новый тип серверного алерта «Появилось новое без покрытия» шлёт одно сообщение
  в сутки: какие ноды и чего именно на них не хватает, а в конце — готовая
  команда прогона плейбука для этих хостов. Тип подчиняется общим правилам:
  область действия, мьюты, снуз, глобальная пауза.

  Внутрь попадает только то, что чинится одним действием, — не установленный
  helper и не выданный доступ к Docker или Kubernetes. Устаревшие версии
  helper'ов не попадают: там всё работает, просто не последней версии. Ноды не на
  связи пропускаются: их сначала надо поднять, и об этом есть свой алерт.

## [1.4.5] - 2026-09-04

### Changed
- **Состояние Flux собирается каждые пять минут, а не раз в час.** Хелпер
  `kubeexpiry-setup` (0.2) снимал одним проходом и медленное, и быстрое: даты PKI,
  kubeconfig, TLS-сертификатов из секретов и сроки токенов у форжа — и заодно
  Ready у ресурсов Flux. Проход тяжёлый (чтение всех секретов кластера плюс
  сетевые запросы к GitLab или GitHub), поэтому шёл раз в час.

  Из-за этого починенная доставка ещё почти час числилась сломанной: кластер уже
  зелёный, а панель повторяла часовой снимок — и выглядело это так, будто она
  врёт. Обратная сторона та же: реально вставшую доставку панель замечала с
  опозданием до часа.

  Теперь у Ready свой лёгкий проход `--flux-only` по таймеру
  `kervax-kube-flux.timer` каждые пять минут: он читает только сами объекты Flux,
  секретов не касается и наружу не ходит, обновляя одно поле в общем файле. Даты
  остаются часовыми. Проходы разведены блокировкой, а если API-сервер недоступен,
  быстрый проход не трогает файл вовсе — лучше показать прошлое состояние, чем
  стереть отчёт о настоящей поломке.

  Обновляется плейбуком `kervax_helpers.yml`; ноды со старым хелпером панель
  покажет в «Требует действий».

## [1.4.4] - 2026-09-03

### Fixed
- **Строка «Алерты не придут» на узком экране.** Кнопки не уступали места, и имя
  сервера рвалось в столбик по слогам. Теперь при нехватке ширины они переходят на
  следующую строку под текстом.

## [1.4.3] - 2026-09-03

### Changed
- **«Алерты не придут» теперь можно исправить одной кнопкой.** Блок называл немые
  объекты, но клик по строке открывал карточку сервера или сайта, где про алерты
  нет ничего: чинится это в другом месте — настройки → тип алерта → область
  действия, и так в каждом из тридцати типов по отдельности.

  У каждой строки появилась кнопка «включить алерты»: она дописывает объект в
  область всех включённых правил, и уведомления по нему идут туда же, куда по
  остальным. Есть и «включить алерты для всех N». Тип области не переключается —
  правило «по группам» так и остаётся по группам, просто в списке появляется ещё
  одна; выключенные правила не трогаются вовсе. Там, где кнопка помочь не может
  (объект без группы при областях по группам, ни один тип алертов не включён),
  панель прямо говорит, что сделать вместо неё.

## [1.4.2] - 2026-09-03

### Fixed
- **Пустая полоса справа и труднодоступный скроллбар.** Место под полосу прокрутки
  резервировалось постоянно (`scrollbar-gutter: stable`): справа от содержимого
  всегда оставался пустой столбец, а чтобы взять полосу мышью, приходилось целиться
  левее края окна. Резерв стоял ради одного момента — при открытии модалки фон
  перестаёт скроллиться, полоса исчезает, и контент дёргается вбок.

  Теперь ширина полосы возвращается отступом ровно на это время: панель измеряет её
  при загрузке и на изменении размера окна. У оверлейной полосы (macOS, мобильные)
  ширина 0 — и отступа не появляется вовсе.

## [1.4.1] - 2026-09-03

### Added
- **Сроки сертификатов у сайтов, закрытых снаружи.** Сайт проверял агент изнутри,
  а срок сертификата панель по-прежнему пыталась снять сама — и упиралась в тот же
  обрыв: в карточке висело «SSL-сертификат: сайт недоступен (таймаут)» при живом
  сертификате. Теперь дату приносит агент — с того же соединения, которым проверял
  сайт: отдельного рукопожатия не делается, наружу уходят дата и издатель, не сам
  сертификат. Работают и напоминания «истекает через N дней».

  В сообщении видно, что срок снят изнутри («Let's Encrypt, проверено с сервера»):
  посетитель может получить другой сертификат, если перед сайтом стоит ещё один
  прокси, и выдавать одно за другое нельзя. Сайт по HTTP по-прежнему помечается
  «не HTTPS», а не ошибкой. Срок регистрации домена считает панель как и раньше —
  это запрос в RDAP, а не к самому сайту, и он проходит без доступа.

  Агент 2.6, миграция 0069.

## [1.4.0] - 2026-09-02

### Added
- **«Алерты не придут»: панель называет объекты, по которым промолчит.** Область
  действия задаётся у каждого типа алерта отдельно, и достаточно один раз
  ограничить правила группой, чтобы всё заведённое вне её молчало. Заметить это
  невозможно: метрики собираются, графики рисуются, объект выглядит здоровым — а
  когда он ляжет, не придёт ничего. Теперь такие объекты выносятся на главную
  отдельным блоком, с причиной словами («сервер вне группы, а все правила
  ограничены группами»). Заглушённое вручную сюда не попадает: это осознанное
  решение, и напоминать о нём — шум.

### Fixed
- **Горизонтальная прокрутка на узком окне.** Шапка и панель разделов не
  переносились, вылезали за правый край и растягивали страницу: появлялась
  прокрутка вбок, а за содержимым — пустое поле, из-за чего ползунок никогда не
  доходил до конца. Обе строки теперь переносятся. Проверено на 1440, 1280, 900,
  768, 480 и 375 пикселях, во всех разделах — переполнения нет нигде.

## [1.3.4] - 2026-09-02

### Changed
- **Ошибка сертификата при локальной проверке подсказывает про схему.** Проверка
  изнутри идёт на сам веб-сервер, и если у сайта нет TLS, тот отдаёт свой
  внутренний сертификат: снаружи это выглядело бы иначе, а изнутри читается как
  «подпись неизвестного центра» и отправляет искать проблему в сертификатах.
  Почти всегда дело в другом — сайт живёт по HTTP, а в мониторе записан `https`.
  Теперь панель так и пишет.

## [1.3.3] - 2026-09-02

### Added
- **Сайту, который отвечает «доступ запрещён», предлагается принять этот код.**
  Локальная проверка помогает не всегда: если сайт закрывает не веб-сервер ноды,
  а прокси внутри кластера (Envoy Gateway, Ingress), то на `localhost` там не
  слушает никто, и проверять изнутри нечего — а на адрес самой ноды тот же прокси
  отдаёт тот же 403. Но раз сайт ОТВЕЧАЕТ, он жив: работает маршрут, работает
  TLS, отвечает прокси. Достаточно считать этот код нормой — ляжет приложение,
  придёт 502/503; ляжет прокси — обрыв, и монитор покраснеет.

  Панель теперь различает два случая и предлагает своё для каждого: «проверять
  изнутри» тем, чей домен держит известная ей нода, и «принять код» тем, кто
  отвечает 403. Код дописывается к ожидаемым, а не заменяет их: сайт, который
  однажды откроется, зелёным быть не перестанет.

## [1.3.2] - 2026-09-02

### Fixed
- **Сайты на нодах с метками `caddy_0` не находились.** caddy-docker-proxy
  допускает пронумерованные метки (`caddy_0`, `caddy_1`…), когда один контейнер
  обслуживает несколько сайтов, а helper читал только точный ключ `caddy`. Нода
  с такими метками выглядела как сервер вообще без доменов: веб-сервер найден,
  сайтов ноль — и автодискавери предлагать было нечего. Ключи с точкой
  (`caddy_0.reverse_proxy` и прочие директивы) по-прежнему пропускаются: там не
  адреса. Helper `webserver-setup` 0.5.

### Added
- **Локальную проверку можно включить сразу пачке мониторов.** Сайтов за белым
  списком обычно не один, а десяток: автодискавери заводит их вместе, и все
  вместе они оказываются красными с 403. Включать по одному — работа, которую
  никто не сделает, поэтому галочка «Проверять локально, с самого сервера»
  добавлена в массовые настройки («Массово» в разделе «Сайты»). Ноду для каждого
  монитора панель по-прежнему находит сама.

### Changed
- **Сообщение об упёршейся локальной проверке называет, что добавить.** Через
  docker-proxy веб-сервер видит не loopback, а адрес моста, поэтому одного
  `127.0.0.1` в белом списке не хватает — на этом спотыкаешься каждый раз.
  Теперь панель прямо пишет: добавьте `127.0.0.1/32 ::1/128 172.16.0.0/12`.

## [1.3.1] - 2026-09-02

### Changed
- **Локальная проверка — галочка, а не выбор сервера.** Человек решает ЧТО
  (проверять изнутри), а не КЕМ: панель и так знает, чьи веб-серверы обслуживают
  домен — агенты присылают их в `web_services`. Выбор конкретной ноды был лишней
  работой и лишним поводом ошибиться, а при переезде сайта ещё и устаревал молча.
  Привязку планировщик пересчитывает каждый цикл: сайт переезжает с ноды на ноду,
  галочка остаётся. Ноду не нашли — монитор честно скажет, что проверять его
  некому, вместо зелёного статуса ни от кого.

  В списке такой монитор помечен пиктограммой 🏠 (у неё в подсказке — какой сервер
  проверяет). Если галочка стоит, а ноды нет — 🏠⚠️.

### Added
- **Панель сама предлагает включить локальную проверку.** Она уже знает и то, что
  сайт не отвечает снаружи, и то, что его домен обслуживает известная ей нода —
  сопоставлять это руками незачем. Такие сайты собираются в блок «Похоже на белый
  список» с кнопкой «включить» (по одному или сразу для всех).

  Само не включается: проверка изнутри отвечает на другой вопрос, чем внешняя, и
  подменять одну другой без ведома владельца нельзя. Сервер вычисляется на
  бэкенде, а не берётся из запроса, — иначе можно было бы назначить проверку с
  чужой ноды и увидеть ответ сайта, к которому доступа нет.

## [1.3.0] - 2026-08-31

### Added
- **Мониторинг сайтов, закрытых белым списком.** Панель до них не дотягивается:
  снаружи соединение просто рвут, и монитор вечно «недоступен», хотя сайт жив.
  Таких мониторов легко набирается десяток — внутренние панели, графана, n8n,
  и сама Kervax в том числе. Теперь у http-монитора можно выбрать сервер, чей
  агент проверит сайт **изнутри**: он стучится на `localhost` с нужным именем
  хоста, а панель к сайту не ходит вовсе.

  Агент соединяется ТОЛЬКО с localhost — адрес он подменяет сам, а из URL берёт
  имя (Host и SNI), схему, порт и путь. Панель не может послать его на другой
  хост, поэтому использовать агентов как сканер внутренней сети не выйдет даже
  при захвате панели. Наружу с ноды уходят факты, а не страница: код ответа,
  задержка, ошибка и «нашлось ли ключевое слово» — содержимое закрытых страниц
  панель не хранит и не видит.

  Вердикт выносит панель — теми же порогами, повторами и инцидентами, что и для
  обычных мониторов: правила одни, иначе один и тот же сайт получал бы разный
  результат в зависимости от того, кто его проверил. Молчание агента — это
  отказ проверки, а не «сайт работает».

  В списке сайт помечен `🏠 локально · <сервер>`: зелёный по локальной проверке
  не означает, что сайт виден посетителям, и это должно быть видно сразу.

## [1.2.6] - 2026-08-31

### Changed
- **Алерты Kubernetes и Flux стало можно прочитать.** Первые же сообщения с парка
  показали, что понять их нельзя: в ленту уезжал сырой вывод Flux, обрезанный
  посреди слова («would exceed context de.»), без единого слова о том, что
  случилось и что делать. Переписано три вещи.

  **Показывается причина, а не следствие.** Одна упавшая сборка тянет за собой
  все зависимые, и те отвечают `DependencyNotReady`. Раньше алерт брал первую по
  алфавиту — то есть, как правило, следствие: «demo-cluster-prod-backend ждёт
  demo-cluster-prod-migrations», а что случилось с migrations, инженер шёл выяснять
  сам. Теперь выбирается сборка, упавшая по собственной причине, а зависимые
  считаются числом: `[2 ждут этого]`.

  **Причина названа по-русски**, сырой код Flux остаётся в скобках — по нему
  гуглят: «Helm не смог обновить релиз (UpgradeFailed)», «не может сходить в Git —
  обычно истёк или отозван токен (GitOperationFailed)». Преамбулы Flux вырезаны
  («Helm upgrade failed for release … with chart …:» повторяет заголовок), а
  `[Job/ns/name status: 'Failed']` превратился в `Job name: Failed`. Обрезка —
  по границе слова.

  **Добавлена строка «что делать»**: для типовых отказов это готовая команда
  (`kubectl -n flux-system describe kustomization demo-cluster-prod-migrations`), для
  остальных — куда смотреть.

  Для сроков то же самое: к дате добавлено, чем это грозит. «ИСТЁК 49 дн. назад»
  на живом кластере вызывал вопрос «а почему тогда всё работает?» — теперь ответ
  в самом сообщении: секрет сейчас никто не перечитывает, но при рестарте пода
  сломается то, что им пользуется.

## [1.2.5] - 2026-08-31

### Fixed
- **Одна попытка обновления больше не тянется часами.** На плохом канале куски
  то проходят, то нет; счётчик неудач подряд сбрасывается на каждом удачном, и
  скачивание жило до 400 попыток по минуте. Всё это время новых попыток не
  начиналось, а нода выглядела молчащей: ошибка в панели оставалась от прошлого
  раза. Теперь у попытки есть предел в десять минут — она гарантированно
  завершается, набранное остаётся на диске, и следующая продолжает с того же
  места.

## [1.2.4] - 2026-08-31

### Fixed
- **Сорвавшееся обновление агента больше не считается отказом навсегда.** Это и
  была настоящая причина, по которой две ноды за DPI стояли на старой версии:
  агент, один раз не сумев скачать бинарь, помечал версию отвергнутой и
  **не пробовал её больше ни разу**. Проверка писалась для отказа по подписи —
  та действительно сама себя не починит, — но под неё попадал и оборванный
  канал, который чинится следующей же попыткой.

  Теперь отказы разделены. Окончательные (подпись не сошлась, sha не тот,
  анти-откат, версия не та) по-прежнему закрывают версию навсегда — тянуть
  подделку каждый цикл незачем. Временные (обрыв, 502, нет места) повторяются
  раз в пять минут, и вместе с докачкой из 1.2.3 это значит, что файл доедет
  за несколько проходов сам.

  Обе половины покрыты тестами: обрыв не должен считаться окончательным, а
  подмена sha — должна.

## [1.2.3] - 2026-08-31

### Fixed
- **Обновление агента доезжает по каналу, который рвёт передачу.** Две ноды за
  DPI пять дней стояли на старой версии, повторяя одну и ту же ошибку:
  «скачивание бинаря: на 3473408/5714055 байт». Канал отдавал около трёх с
  половиной мегабайт из пяти и умирал, агент упирался в предел неудач, **терял
  весь набранный кусок** и на следующем цикле начинал с нуля — до конца он не
  дошёл бы никогда.

  Теперь недокачанное сохраняется рядом с бинарём агента и следующая попытка
  продолжает с того же места: файл доезжает за несколько проходов. Имя огрызка
  включает версию и размер, так что остаток от прошлого релиза не может выдать
  себя за начало нового. Между неудачами появилась пауза (2 с, удваивается до
  30): раньше восемь попыток сгорали за миллисекунды, потому что 502 от прокси
  во время перезапуска панели — мгновенный ответ, а не таймаут.

  Установщик агента получил `curl -C - --retry`: на таком канале первичная
  установка тоже не проходила, а без неё нода не могла получить и починенный
  агент.

  Логика самообновления теперь покрыта тестами (сервер, умирающий на середине
  передачи) и собирается в CI — раньше агент в CI не проверялся вовсе, а такие
  ошибки видно не при сборке, а через неделю: «нода не обновляется».

## [1.2.2] - 2026-08-29

### Fixed
- **Новый helper теперь доезжает до нод сам.** Прогон ansible по нодам с
  Kubernetes отработал вхолостую (`changed=0, skipped=7`), а панель продолжала
  требовать поставить `kubeexpiry-setup`. Оказалось, что «кому нужен helper» было
  записано в трёх местах сразу: в плейбуке (ставил только помеченные «безопасен
  везде»), в установщике агента (свой захардкоженный `if` про кластер,
  rest-server и restic) и в панели. Списки расходятся молча — на новом helper'е
  разошлись все три, и то же повторилось бы с каждым следующим.

  Теперь ответ даёт сам скрипт, а остальные его читают:

  | В скрипте | Что означает |
  |---|---|
  | `KERVAX_SETUP_ALWAYS=1` | безопасен на любой ноде |
  | `KERVAX_SETUP_WHEN="…"` | shell-условие, проверяется **на ноде** |
  | `KERVAX_SETUP_MANUAL=1` | ставить только явной установкой ноды |

  Установщик ставит всё применимое, включая `MANUAL`: добавление ноды и есть
  явное действие. Плейбук ставит применимое, кроме `MANUAL`, — массово выдавать
  панели доступ в кластер нельзя, у соседнего кластера его может не быть
  намеренно (`kube-setup` создаёт ServiceAccount, поэтому помечен так). Ни
  плейбук, ни установщик больше не знают ни одного helper'а по имени.

  Забыть про это нельзя: `ops/selfcheck.py` не пропускает helper, который не
  сказал, каким нодам он нужен.

- **Условие с фигурными скобками ломало и выборку, и плейбук.** У
  `backupserver-setup` в условии был `docker ps --format '{{.Image}}'`:
  установщик режет каталог панели по границам записей, а `{{…}}` — ещё и
  выражение Jinja в ansible. Условие переписано, а selfcheck теперь не
  пропускает ни скобки, ни апостроф.

- **Последний helper каталога молча не ставился** — `read` не отдаёт последнюю
  строку без завершающего перевода. Поймано живым прогоном выборки на ноде:
  `webserver-setup` пропадал из списка.

- **«Устарел (? → v0.1)» на ноде, где helper'а нет.** Это не обновление, а первая
  установка — так теперь и написано.

## [1.2.1] - 2026-08-29

### Fixed
- **Восстановление сайта больше не выглядит как частичная недоступность.** На
  сервере меняли диск; сайт лёг целиком, а когда вернулся — точки проверки
  поднялись не одновременно: сперва одна, через минуту вторая. Панель приняла
  этот промежуток за настоящую частичную доступность, и на каждый монитор
  прилетала лишняя пара «недоступен из Алматы» + «снова доступен из всех
  локаций» — три сообщения об одном восстановлении вместо одного.

  Теперь частичная доступность должна продержаться пять минут, прежде чем о ней
  сообщат, а полное падение обнуляет отсчёт: точки встают по одной, и без сброса
  выдержка оказывалась уже выдержанной к моменту, когда поднялась первая из них.
  Находку это не отменяет — сайт, который действительно не виден из региона,
  по-прежнему даёт алерт, просто на несколько минут позже.

  Отбой отделён от показа: `loc_alerted` ведёт интерфейс и обновляется сразу
  (счётчик «частично», чип с именем точки), а уведомляют по `loc_notified` — и
  «снова доступен отовсюду» не приходит по алерту, которого не было.

## [1.2.0] - 2026-08-26

### Added
- **Сроки Kubernetes и Flux.** Кластер умирает по датам молча: истекает токен, с
  которым Flux ходит в Git, — и в кластер перестаёт что-либо приезжать, притом что
  уже запущенное продолжает работать, поды зелёные, метрики ровные. Понимают это
  через день-другой, по недоехавшей выкатке. Панель теперь читает сроки
  сертификатов control-plane и kubelet, kubeconfig-ов, TLS-секретов и кредов Flux
  и предупреждает заранее — по умолчанию за две недели (порог по серверу, 0
  выключает). Отдельным алертом — состояние `Ready` у ресурсов Flux: срок можно
  проспать, а токен ещё и отозвать, и тогда предупреждать уже не о чем. В разделе
  «Кубер» появилась вкладка «Сроки», а в списке кластеров — пометка на хосте, у
  которого что-то истекает или встала доставка.

  Даты считает root-хелпер `kubeexpiry-setup` на самой ноде: панельный
  ServiceAccount доступа к секретам не имеет и не получает. Срок токена не лежит
  внутри самого токена — его знает только форж, поэтому хелпер спрашивает тот
  хост, что указан в URL источника (self-hosted GitLab — сам себя), и токен для
  этого запроса никуда не записывается и ноду не покидает. Наружу уходят только
  вид, место, дата и состояние `Ready`.

  Реконсиляция поломкой не считается (`Progressing`/`Reconciling`), иначе алерт
  срабатывал бы на каждой выкатке; остальное гасится обычным дебаунсом.

## [1.1.0] - 2026-08-25

### Added
- **Алерт по исчерпанию коннектов СУБД.** Кончившиеся слоты подключений выводят
  приложение из строя не хуже упавшей базы, но выглядят иначе: база жива,
  отвечает, метрики зелёные — а в логе приложения «sorry, too many clients
  already». Хелпер `dbstat-setup` снимает занятость слотов у PostgreSQL и
  MySQL/MariaDB, панель считает процент по самому нагруженному движку ноды и
  алертит по порогу (по умолчанию 85%, 0 — выключить). Дебаунс общий с прочими
  пороговыми метриками: всплеск коннектов на один интервал у пулера — обычное
  дело, инцидент это удержание. В «Сервисах» занятость видна рядом с базами.

  Считаются только клиентские подключения: `pg_stat_activity` перечисляет и
  собственные процессы сервера, которые клиентский лимит не занимают — иначе на
  живой базе получалось «26 из 20». Лимитом показывается полный
  `max_connections`: вычет `superuser_reserved_connections` давал «18 из 17»,
  потому что суперпользователь занимает и резерв.

## [1.0.0] - 2026-08-25

Первый публичный релиз.

### Сайты

- Мониторы трёх типов: HTTP(S), TCP-порт и срок TLS-сертификата. Ожидаемый код
  ответа, ключевое слово и стоп-слово в теле, метод запроса, базовая авторизация,
  свои заголовки, отдельные пороги «медленно» и «недоступен», повторы перед
  вердиктом.
- Проверка из нескольких точек: панель ходит к сайту напрямую и через заданные
  прокси. Если сайт виден не отовсюду — это отдельное состояние «доступен не из
  всех точек» со сводкой, а не «всё хорошо».
- История, инциденты и доступность за сутки, неделю и месяц.
- Домены, найденные на веб-серверах парка, панель предлагает поставить на
  мониторинг сама — искать непокрытый сайт руками не нужно.

### Серверы

- Агент без root: непривилегированный пользователь, только исходящие соединения,
  systemd-вотчдог и самовосстановление. Ставится одной командой из панели, снимается
  тоже одной.
- Метрики хоста: процессор с разбивкой по ядрам, память, диски и их температура,
  сеть, сокеты, conntrack, OOM, троттлинг, время работы.
- Docker через ограниченный прокси — просмотр контейнеров, перезапуск и логи без
  выдачи агенту root.
- Kubernetes (k0s/k3s/microk8s/kubeadm): узлы, поды и нагрузки, а из управления —
  только перезапуск деплоймента, удаление пода и логи, через выделенный
  ServiceAccount.
- Инвентарь СУБД и веб-серверов: базы и их размеры, домены из конфигураций
  nginx/Apache/Caddy, Ingress и Gateway API.
- Контроль часов: расхождение времени ноды с панелью видно до того, как оно
  сломает TOTP, TLS и корреляцию логов.

### Бэкапы

- Состояние restic-бэкапов парка: когда снимался, чем закончился, не устарел ли.
- Бэкап-сервер и клиентов можно развернуть прямо из панели — с append-only,
  приватными репозиториями и TLS.
- Сейф доступов с шифрованием на стороне браузера: панель хранит только
  шифротекст и прочитать его не может даже с полным доступом к базе.

### Алерты

- Telegram и webhook. Пороги, тексты и область действия каждого типа
  настраиваются; шумные состояния гасятся дебаунсом, всплеск — одним дайджестом.
- Заглушение по типам и по серверам, временная пауза, снуз до срока.

### Доступ

- Роли (администратор, редактор, наблюдатель), ограничение по разделам и группам
  серверов и сайтов, второй фактор (TOTP), журнал действий, ограничение попыток
  входа.
- Панель за Caddy с автоматическим сертификатом Let's Encrypt и списком
  разрешённых адресов; эндпоинты агентов открыты отдельно.

### Эксплуатация

- Установка одной командой на чистом сервере, включая Docker и TLS: домен не
  обязателен, по умолчанию берётся `<IP>.sslip.io`.
- Обновление образами из GHCR либо сборкой из исходников; миграции применяются
  сами, данные остаются на месте.
- Резервные копии конфигурации по расписанию и восстановление из файла.
- Самообновление агента по подписанному манифесту: приватный ключ хранится
  офлайн, и панель, даже захваченная, подделать релиз не может.
- Масштабирование на несколько воркеров с отдельным планировщиком.
