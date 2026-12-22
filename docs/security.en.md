# Kervax security model

The core guarantee: **the panel is only a metrics receiver.** Even if the panel is
fully compromised, an attacker gains no access to the servers — they can only spoil or
fake what the dashboard shows.

## 1. Outbound-only

The agent **listens to nothing** and **executes no commands**: it has no network
listener (`net.Listen`/HTTP server) and never spawns a shell or processes. It only
**POSTs metrics** to the panel over HTTPS periodically. The panel physically cannot
connect back to the server — there is no open port to reach.

## 1b. Agent API source addresses

Authenticated agent API requests still require their token. Source IP filtering is controlled by
`KERVAX_AGENT_SOURCE_GUARD` (default `0`). Saving addresses in a server card does
not enable the global filter; the Network settings show whether it is enabled.

When enabled, a server accepts agent API requests from its current main IP
(`agent_ip`) and its explicitly configured `agent_source_ips`. Replacing the main
IP stops allowing the old address unless it is explicitly listed as an extra.
Reports, previously observed addresses and proxy installation metadata never
add trusted sources automatically. An empty main IP and an empty extra list keep
token-only access for that server.

For NAT or an HTTP proxy, add the actual source address in **Network -> Additional
agent source IPs**, one per line, for example `198.51.100.10` or `2001:db8::10`.
Up to 16 individual IPv4/IPv6 addresses are accepted; networks, hostnames and
empty entries are rejected. IPv6 is canonicalized, IPv4-mapped IPv6 becomes IPv4,
and duplicates are removed. Editors have the same server/group permissions for
this list as for the main IP. The reported `agent_source_guard_enabled` flag is
read-only and comes from the panel configuration.

Before enabling the filter, configure and verify trusted reverse proxy peers on
the panel host, check direct and proxied agent routes, and explicitly add any
required NAT or HTTP proxy sources. A forwarding header from an arbitrary client
must not establish its identity. The source list supplements token checks; it
does not replace the host firewall or make an untrusted proxy trustworthy.

## 2. The agent is unprivileged and locked down

- System user `kervax`: no home directory, shell `/usr/sbin/nologin`.
- systemd hardening: `NoNewPrivileges=true`, `ProtectSystem=strict`,
  `ProtectHome=true`, `PrivateTmp=yes`, writes allowed **only** to `/opt/kervax-agent/bin`
  (`ReadWritePaths`). The single capability is `CAP_SYSLOG` (read-only on
  `/dev/kmsg`, to learn the name of an OOM-killed process).

## 2b. The panel itself does not run as root either

- The backend and the scheduler run as `kervax` (uid 10001). The container
  starts as root only long enough to fix ownership of the mounted volume and
  then drops privileges, so upgrading does not break a `./data` directory
  created by the previous, root-running image.
- The frontend is nginx built to run as uid 101 on port 8080 — the panel has no
  use for port 80, a reverse proxy publishes it.
- Every container runs with `no-new-privileges:true`.

## 2c. Root helpers: doing what the agent cannot

Some data is out of reach for an unprivileged agent by design — cluster PKI
expiry lives under root, and no sane RBAC hands out Flux secrets. Those jobs are
done by separate scripts (`agent/*-setup.sh`) that you install by hand and on
purpose; the agent neither runs them nor can run them.

- They live in `/lib65/kervax`, run from a systemd timer, and write an already
  parsed result to `/var/lib/kervax/*.json` (0644). The agent only reads it.
- The panel cannot command them: its reply to an agent contains nothing but an
  interval and a wish to update (see section 3).
- What leaves the node is conclusions, not raw material: `kubeexpiry-setup`
  sends a kind, a location, a date and a `Ready` state — no key material, no
  token values, not even their length.

About the network request. A token's expiry is not stored inside the token —
only the forge knows it — so `kubeexpiry-setup` asks **the host named in the
Flux source URL** (a self-hosted GitLab asks itself, not gitlab.com). The token
is used for that single request, is never written anywhere, and never leaves the
node. Only a short salted hash of it stays in a root-only file (0600) on the node
itself, to tell a replaced token from the known one. If you would rather not have that request: do not install the helper —
without it the panel simply does not know the dates, everything else is
unchanged.

The optional `docker-origin-setup` helper verifies locally derived
`wollomatic/socket-proxy` images. It reads only the local Docker API, checks an
immutable parent digest and every added filesystem layer, and accepts only empty
socket mount placeholders. It checks a closed set of read-only API rules,
an internal network and the container's privilege restrictions on every refresh.
Names, local tags and opaque hashes alone never establish this origin. Missing,
stale or incomplete proof leaves the socket warning active; privileges and other
host access remain separate findings. A read-only socket mount does not restrict
the Docker API.

Install this helper explicitly on the Docker node with the panel's helper command.
It requires Python 3, installs its collector in `/lib65/scripts/` and writes only
proof metadata to `/var/lib/kervax/report.d/docker-origin.json`. It never sends
container environment values or commands to the panel. It does not change or
restart containers. Unknown command rules, changed program files and unavailable
image ancestry keep the warning active.

The `autoban-setup` helper bans web scanners by the client address in nginx's access
log. When the request reaches nginx from a private address, the client is the last
`X-Forwarded-For` hop, and that hop is believed only from a proxy that writes it itself:
an address nginx trusts (`set_real_ip_from`), an address in `/etc/kervax/autoban-proxies`
on the node, or a container of this node (an address in the subnet of a docker, podman or
CNI bridge here, not the bridge's own address). From anything else, such as docker-proxy,
a forwarded port, a cloud balancer in TCP mode or sslh, the header is the client's own and is
ignored, so a scanner cannot get the admin's or the panel's address banned; the panel says
when this happens. A container that passes TCP through without reading it (a TCP router of
Traefik, haproxy in `mode tcp`, sslh) looks like any other container proxy: list it as
`!<address>` in `/etc/kervax/autoban-proxies`, and the panel shows which container it trusts.

## 3. What the panel can even tell the agent

The panel's reply to the agent is a struct with exactly two fields:

```go
type config struct {
    Interval int         // how often to send metrics
    Update   *updateWish // "update to version X" — a wish only
}
```

No "run", "read a file", "open a port". At most it can change the interval or **ask**
the agent to update.

## 3b. The agent probing a site: why this is not a hole

A site closed behind an IP allow-list cannot be checked by the panel — from
outside the connection is simply dropped. The agent on that very server does it
instead, and the panel tells it "probe this address". That sounds exactly like
the command section 3 says does not exist, so it matters what limits it.

**The agent only ever connects to localhost.** It substitutes the address
itself; from the URL it takes the name (Host and SNI), the scheme, the port and
the path. The panel cannot send it to any other host — not to a neighbouring
server, not into the internal network. A compromised panel does not turn a fleet
of agents into a scanner: the most it learns is how this one server answers,
which it already hears from that server anyway.

**What leaves the node is facts, not the page.** Status code, latency, error
text and whether a keyword was found — the agent does the keyword search itself.
The content of closed pages never reaches the panel, is not stored and is not
logged.

**The verdict is the panel's.** The agent does not decide whether a site "works":
it reports facts, while thresholds, retries and incidents stay in the panel,
under the same rules as any other monitor.

To give an agent custom headers, basic-auth credentials, or a URL with query
parameters, select a trusted server in the monitor's dependencies. Its agent
must report the domain in its inventory. Until a server is selected, the panel
runs the check. Save the monitor and select the server before trying a probe
from inside with those settings. Automatic inside diagnostics after an
external failure only run for monitors without these details.

## 3c. Checking through a location: the proxy resolves the name

A monitor checked through a location goes to that location's proxy, and the
proxy resolves the site name itself. The panel checks the address on its side:
an internal address through a location passes only with an explicit approval
from an admin. But the proxy's DNS may answer differently (split DNS, DNS
rebinding), and then the request lands in the proxy's own internal network: its
loopback, its LAN, the metadata service of the cloud it runs in. The panel
cannot verify what the proxy's DNS answers.

Only the proxy itself can close this: make it refuse connections to private
networks, loopback, link-local and metadata addresses. For squid, above the
`http_access allow` rules:

```
acl to_internal dst 0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 172.16.0.0/12 192.168.0.0/16 ::1 fc00::/7 fe80::/10
http_access deny to_internal
```

3proxy, gost and dante need the same deny rules. If anyone besides admins can
add monitors in the panel, a proxy with access to an internal network is not
fit for a location.

## 4. Updates rely on a signature, not on trusting the panel

The agent installs a new binary **only if all three hold**:

1. **The manifest signature is valid** — Ed25519, verified with the **public key
   baked into the binary**. The private half is offline
   (`agent-signing/kervax-agent.key`), in `.gitignore`, **never** on the panel or in
   the deploy tarball.
2. **The version is strictly newer** than the current one — anti-rollback (you can't
   push back an older, possibly vulnerable version).
3. **sha256 and size** of the downloaded binary match the signed manifest.

The verified binary is written next to the installed one (fsync of the file and the
directory); the restart is an `exec` of it (not an arbitrary command) once the panel
commands in progress have finished and sent their results. The installed file is swapped
atomically (`rename`) only after the panel accepts three reports of the new binary and it has
run for five minutes; if it does not start, crashes or restarts before that, systemd brings the
previous version back up, and after three such failures in a row that version is not installed
again. Agent instances sharing one binary (agent 2.75+) check the version of the installed file,
read from a mark in the binary without running it: they do not start a trial of a version
that is not newer than the installed one (if the installed file is newer than the running
process, the process drains its commands and execs into it, the same file the unit would start
after a restart), and a trial commit does not write over an installed version that is not
older (the trial is dropped). An installed file without the mark (agents
before 2.75) counts as older. While the agent drains, the panel gives it no new commands. The
previous binary stays next to it as `kervax-agent.prev`. Freshness of the signed manifest does
not rely on the node's clock alone: stepping the clock back within one boot does not extend
it. A clock the kernel reports as synchronised does move the mark, but once the clock has been
synchronised in the boot, no more than 6 hours back from the confirmed time (agent 2.75+;
unauthenticated NTP can be spoofed); after a larger step back the update waits for a reboot of
the node. Before the first synchronisation in a boot (a clock that was wrong at start) the mark
can move by any amount.

## 5. Threat model: the panel is compromised

An attacker with full control of the panel has: the public key (already public), the
agents' token hashes (only for authenticating the agent **to** the panel), and the
ability to serve any files. They **cannot**:

- forge the manifest signature — **no private key** → the agent rejects any binary
  they serve;
- roll an agent back to an older version (anti-rollback);
- run a command, open a shell, read files, or pivot onto the server — the agent
  simply can't do any of that.

Worst case: it lies in the UI about metrics, changes the interval, or asks to update
to an **already legitimately signed** version. Access to the server: zero.

## 5b. Mirror backup server: a copy the main server cannot delete

A mirror server keeps a second copy of chosen restic repositories from one or more
main backup servers. The point is that the copy cannot be wiped even by someone who
took over the main backup server, a client or the panel.

- **The mirror pulls.** On schedule or at the panel's request it logs in to the
  main server over SSH as `kervax-mread`. The main server has no key for the mirror
  and no way in, so it can neither push nor delete anything there.
- **The account on the main server only reads.** The mirror key sits in
  `authorized_keys` with `restrict`, `from="<mirror address>"` and the forced
  command `kervax-mirror-serve mirror-<id>`. That command does two things: list
  files and hand out files, only from the repositories allowed to this mirror.
  No shell, no port forwarding, no writes.
- **Files are checked and never overwritten.** restic files are encrypted. Apart
  from config, their names match their SHA-256 hashes. The transfer runs as an unprivileged account
  in a systemd sandbox into a staging directory. Before writing, root on the
  mirror checks all requested files against their sizes and SHA-256 names and
  compares an existing config byte for byte. Previously saved files stay in place.
- **Deletions on the main server leave the copy intact.** Starting with helper
  0.2, the mirror retains files after `forget`, `prune` or deletion of the source
  repository. A large drop in snapshots or data during one pull (`FREEZE_PCT`,
  50% by default), a missing repository or a changed config blocks incoming files
  until root on the mirror runs `kervax-mirror-helper unfreeze`. After a config
  change, the previous copy is kept in a separate directory. When free space
  falls below `MIN_FREE_PCT`, the next pull waits for space.
- **Checks without keys.** Every file with a hash in its name is reread and checked against its
  hash once in `CHECK_DAYS` days (7 by default). A damaged file goes into quarantine
  and is pulled again if the main server still has it. `QUARANTINE_DAYS`
  (`KEEP_DAYS` in older configs) applies only to quarantined files. The mirror
  never needs or stores repository passwords.

What the panel can do: mark a server as a mirror, tell a main server what a mirror
may read, tell the mirror where to pull from and what, pause a copy and ask for a
pull now. What it **cannot** do: delete a copy or its files, change the address,
port or host key of a main server the mirror already knows (the new value waits for
`kervax-mirror-helper accept` on the mirror), or unfreeze a copy. To delete a whole
copy, root on the mirror runs `kervax-mirror-helper drop <server> <repository> --yes`.
Pull settings and the data directory live in `/etc/kervax/mirror.conf` on the mirror.

Worst case with a compromised panel: new data stops arriving (a pause, or a foreign
address the mirror does not take without confirmation), and the `backup_mirror`
alert on the mirror shows it. The existing copies stay.

Restore: `restic --no-lock -r <copy directory> snapshots` with the repository password from
your vault. Leave the copy itself alone: if restic asks to repair the index, run
`restic repair index` on a separate copy of the directory.

## 6. The real trust boundary

- **The private key** is the root of trust. Keep it offline, passphrase-protected,
  backed up in a password manager. Before any ship:
  `tar tzf … | grep -iE 'agent-signing|\.key$'` → must be empty.
- **The build host** is in the trust chain: it produces the bytes you will sign. For
  maximum trust, build with local Docker (`build == sign`, reproducible — hashes match
  byte-for-byte). If you build on a remote host over SSH, keep it clean.

The release/signing procedure and key-loss recovery are in
[`docs/agent-releases.en.md`](agent-releases.en.md).
