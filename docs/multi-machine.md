# Multi-machine Workboard: running a fleet across hosts and beyond the LAN

Workboard runs unchanged on a single machine with zero extra processes. When one machine's cores, memory, platform toolchain or signed-in subscriptions are no longer enough, one **coordinator** (master) and any number of **worker hosts** share a single queue, build train, audit loop and control room.

Moving an entire single-machine project from one computer to another is a separate operation: see "Moving to another machine" in the [README](../README.md), `workboard move-check` and `workboard move-archive`.

## Architecture: one coordinator, stateless worker hosts

```text
   worker host A (Linux, 32 threads)  ---+
   worker host B (macOS, Xcode/ARM64) ---+---> coordinator (SQLite queue, events,
   worker host C (cloud container)    ---+     train, dashboard, neutral landings)
        |                                                |
        +---- fetch / push refs/workboard/* ----> git remote (origin) <---+
```

- **The coordinator** owns `.workboard/workboard.db`, task files (`workboard/tasks/*.md`), build manifests, audit findings, subscription pacing across hosts and the control room. It lands every platform-neutral slice onto `main`.
- **A worker host** needs only a clone of the repository, the agent CLIs it runs, and the toolchain for its capability tags. It needs no task files, no shared filesystem and no persistent database state: task briefs, project rules, author notes, takeover history and live directives travel through the coordinator, and code travels through `refs/workboard/*` on the git remote.
- **Workers never talk to each other.** Every worker talks only to the coordinator and the git remote.

A single-machine setup is the same architecture with `LocalBackend` in-process and no `[coordinator]` block.

## Two transports: zero-port SSH and per-host HTTP(S)

Both transports speak the exact same JSON RPC methods on `workboard.coordinator:Coordinator`.

| Transport | URL on worker | Auth | Best for |
|---|---|---|---|
| **SSH stdio** | `ssh://builder-1/srv/project` | Your existing SSH key (`workboard coordinator-rpc` on stdin/stdout) | Home/office LAN, strict host firewalls (`nftables` with only TCP 22 open), interactive laptops |
| **HTTP / HTTPS** | `http://10.0.0.5:8790` or `https://wb.example.com` | Per-host 256-bit bearer token (`wbh_...`), stored only as SHA-256 on the coordinator | Dedicated build runners, VMs, cloud workers without SSH shell access to the coordinator |

You can mix both on the same project—for example, your laptop connecting to `builder-1` over `ssh://` while an isolated build VM or cloud runner connects over `http(s)://` with a revocable host token.

## Quick start on a local network

### Option 1: SSH transport (zero open ports, zero token files)

On the coordinator (`builder-1`, `/srv/my-app`):

```toml
# /srv/my-app/workboard.toml
[coordinator]
host = "builder-1"
tags = ["linux", "x86_64"]

[team_board]                                  # optional: live bridge to `workboard team`
socket = "/run/team/board.sock"
```

On your laptop (`~/dev/my-app-worker`, a clean git clone of the same `origin`):

```toml
# ~/dev/my-app-worker/workboard.toml
[project]
name = "my-app"

[guards]
commands = ["make lint", "make test-fast"]

[coordinator]
url = "ssh://builder-1/srv/my-app"
host = "macbook-pro"
tags = ["macos", "arm64", "xcode"]

[harness.claude]
command = ["claude", "-p", "--dangerously-skip-permissions"]
slots = 2
usage = "claude-code"
account = "team-claude"
```

Start workers on either or both machines:

```sh
# On builder-1:
workboard sync
workboard up

# On your laptop:
workboard up
workboard status                              # queries builder-1 over SSH
workboard dashboard                           # serves http://127.0.0.1:8787 locally, backed by builder-1
```

When a worker connects over `ssh://`, the coordinator auto-registers the host (with `can_land = true`, since the caller already has trusted SSH access).

### Option 2: HTTP transport with per-host bearer tokens

1. Add `bind` on the coordinator and register each worker host:

```toml
# Coordinator workboard.toml
[coordinator]
host = "builder-1"
tags = ["linux", "x86_64"]
bind = "10.0.0.5:8790"
```

```sh
workboard host add builder-2 --tags linux,x86_64
# Prints `wbh_<64-hex>` ONCE; only its SHA-256 hash is stored in workboard.db.
workboard serve
```

2. Save the token with mode `0600` on `builder-2` and point `workboard.toml` at the coordinator:

```toml
# builder-2 workboard.toml
[coordinator]
url = "http://10.0.0.5:8790"
token_file = "~/.config/workboard/builder-2.token"
host = "builder-2"
tags = ["linux", "x86_64"]
```

## Code handoff and zero-loss cross-host takeovers

As soon as `[coordinator]` is configured or at least one remote host is registered, Workboard exchanges task code through two ref namespaces outside `refs/heads/*` on `[coordinator] handoff_remote` (defaulting to `[project] remote`, usually `origin`):

- `refs/workboard/tasks/<task-id>` — clean linear commits ahead of `main`.
- `refs/workboard/wip/<task-id>` — non-destructive scratch-index snapshot when an attempt ends with uncommitted changes.

Refs under `refs/workboard/*` do not clutter `git branch`, do not trigger branch-based CI workflows, and are pruned automatically as soon as a slice lands on `main`.

1. **Authoring.** When an author passes every local guard cleanly, the worker pushes `+HEAD:refs/workboard/tasks/<task-id>`, clears any `/wip/` ref, and sends `candidate_sha` plus `notes.md` (`## Commands run`) to the coordinator. The coordinator fetches `refs/workboard/tasks/<task-id>` and verifies that `candidate_sha` is its exact tip, is ahead of `main`, has no merge commits, and is not an already-rejected SHA before moving the task to `AWAITING_REVIEW`.
2. **Dirty takeover across machines.** If an agent hits a subscription limit, crashes, times out or is stopped by `abort_leases` while uncommitted edits sit in its worktree, the worker snapshots tracked modifications, deletions and untracked files (up to 50 MB each) through a temporary `GIT_INDEX_FILE`—leaving the local worktree completely untouched (Invariant 6)—and pushes `refs/workboard/wip/<task-id>`. When another machine claims the takeover, Workboard checks out the snapshot and runs `git reset --mixed <parent>`, restoring both the exact commit history and the exact uncommitted working-tree changes, alongside the takeover notes.
3. **Review.** Any cross-harness worker fetches `refs/workboard/tasks/<task-id>`, checks out `candidate_sha` detached, receives the author's `notes.md` in its handoff directory, and submits its JSON verdict without ever pushing to git.
4. **Landing.** By default only the coordinator rebases, re-runs guards and fast-forward pushes `refs/heads/main`, then prunes `refs/workboard/tasks/<task-id>` and `refs/workboard/wip/<task-id>`.

## Heterogeneous machines: host `tags`, task `requires` and delegated landing

Declare what each machine can build and test in `[coordinator] tags` (or on the coordinator with `workboard host add <host> --tags ...`, which pins the tags so an HTTP worker token cannot escalate them):

- `builder-1`: `tags = ["linux", "x86_64", "kvm"]`
- `macbook-pro`: `tags = ["macos", "arm64", "xcode"]`

Tasks and audit checklists declare what they need in frontmatter (or `workboard add --requires macos,xcode`):

```markdown
---
id: auv3-audio-unit
title: Export the plugin as a signed macOS AudioUnit
requires: [macos, xcode]
paths: [platforms/macos]
---
```

- **Authoring and audit jobs** with `requires` are handed only to hosts where `requires ⊆ host.tags`. Fix tasks created by audit triage inherit the owning task's `requires`.
- **Reviews** prefer a cross-harness worker on a host matching `requires`, and fall back to any cross-harness worker to inspect the diff and `## Commands run` when only one harness runs on that platform.
- **Delegated platform landing (`--can-land`).** When a reviewed slice enters `LANDING` with `requires: [macos, xcode]` and the coordinator is a Linux machine (`tags = ["linux", "x86_64"]`), the Linux coordinator refuses to run macOS post-rebase guards locally. Instead, it grants a serialized, time-limited landing lease to a trusted `macos` host authorized with `workboard host allow-land macbook-pro` (or `--can-land` on `host add`; automatic over `ssh://`). That host rebases onto `origin/main`, runs the macOS guards, fast-forward pushes `origin/main`, and reports the landed SHA. The coordinator fetches `origin/main`, verifies with `git cherry` and ancestry that the landed commit is on `main` and contains the approved candidate, marks the slice `DONE`, reconciles audit trailers, and prunes `refs/workboard/*`. Untrusted HTTP workers without `can_land` never need push access to `main`.

## Subscription pacing, live directives, compile queues and audits across hosts

- **Shared subscriptions (`account`).** Set the same `account = "team-claude"` on `[harness.claude]` across two hosts signed in to the same subscription. Each host reports its local CLI usage cache on `host.sync`; the coordinator groups readings by `account` (picking the freshest reading), counts active coding slots across all hosts sharing that account, and paces the subscription once instead of double-counting.
- **Live directives and compile queues.** Each host runs its own local `[compile]` slot locks and warm checkouts with zero network calls in the compiler shim path. On every `host.sync` and lease `heartbeat`, the worker reports its compile queue view and active builds to the coordinator and mirrors active `directives` into its local `.workboard/workboard.db`. Setting `cancel_builds`, `wrap_up` or `abort_leases` on the coordinator stops matching builds and leases on remote workers within one heartbeat without spending an attempt.
- **Distributed audits.** Audit agents on remote hosts run in a local detached read-only checkout of the audited `main` commit and invoke the normal `workboard audit file|verify|triage|findings` CLI commands; `--evidence` files are uploaded and SHA-256-verified into the coordinator's `.workboard/audits/<id>/` directory.
- **Cross-host jobs, messages and operational team bridge.** `workboard run`, `workboard jobs` and `workboard message` on a worker host record foreground jobs and deliver session inbox messages through the coordinator. When `[team_board] socket` is configured on the coordinator, coding claims and landings automatically update `active_work` (`working` -> `staged` -> `landed`) on the operational `workboard team` board, post landed commit notes onto linked `team_item` records, and `workboard pull-team` imports actionable chores and validated findings (`step = fix`) into the coding queue.

## Moving beyond the local network

When workers or your laptop leave the home/office LAN, keep three boundaries separate: **coordinator transport**, **git repository permissions**, and **operator control-room access**.

### 1. Coordinator transport over the internet & roaming laptops

When a worker or interactive laptop roams off the home/office LAN (cafes, mobile hotspots, trains, hotels), Workboard keeps working without editing config files:

- **Automatic URL failover (`fallback_urls`):** List your fast LAN address first in `[coordinator] url` and your Tailscale/VPN or HTTPS endpoint in `fallback_urls`:
  ```toml
  [coordinator]
  url = "ssh://10.0.0.5/srv/project"
  fallback_urls = ["ssh://builder-1.tailnet/srv/project"]
  ```
  Workboard connects directly at LAN speed when at home, fails over within 4 seconds to `fallback_urls` when away, remembers the working URL, and automatically re-probes primary every 5 minutes so returning home switches back to LAN. (`WORKBOARD_TEAM_SOCKET` and `workboard team --socket` accept comma-separated fallback addresses the exact same way.)
- **Offline completion spool (`pending-rpc.json` & `workboard flush`):** If a roaming laptop loses network mid-turn (train tunnel, airplane, Wi-Fi handoff), heartbeats keep the running agent alive up to its lease deadline, and if connectivity is still down when the slice finishes, Workboard spools both any pending `refs/workboard/*` push and the `finish_*` report to `.workboard/pending-rpc.json`. It replays automatically on the next worker sync or when you run `workboard flush`. For laptops that roam frequently, set `heartbeat_ttl_s = 300` in `[limits]` on the coordinator so 5-minute network transitions never expire an active lease.

Choose one of two patterns for off-LAN reachability:

#### Pattern A: Mesh VPN (Tailscale / WireGuard) — recommended for personal and small-team fleets
- Put the coordinator and remote worker machines on a private WireGuard/Tailscale tailnet (zero inbound ports opened on your home router).
- Either keep using `ssh://builder-1.tailnet/srv/project` (zero coordinator ports) or bind `[coordinator] bind = "100.x.y.z:8790"` (Tailscale's `100.64.0.0/10` CGNAT range is recognized as private by Workboard's bind guard).
- **Running Tailscale alongside a strict host firewall (`nftables`):** On a hardened host whose `/etc/nftables.conf` drops all inbound traffic except `ADMIN_FROM` on TCP 22 and locks sandboxed accounts by UID (`meta skuid ... reject`), pass `FLAGS="--netfilter-mode=off"` in `/etc/default/tailscaled` so Tailscale creates `tailscale0` without injecting its own netfilter chains, and allow both LAN and your tailnet (or exact laptop Tailscale IP `/32`) in one `nft` set rule:
  ```nft
  ip saddr { 10.0.0.0/24, 100.64.0.0/10 } tcp dport 22 accept
  ```
  `tailscaled` (running as `root`) traverses NAT outbound while every sandboxed UID remains completely blocked from reaching `tailscale0` or your laptop.

#### Pattern B: Public HTTPS reverse proxy (Caddy, Nginx or Cloudflare Tunnel) — for external/cloud runners
- Workboard's built-in HTTP server deliberately refuses binding `0.0.0.0`, `::` or any public IP unless `tls_terminated = true` is set.
- Keep the coordinator bound to loopback (`[coordinator] bind = "127.0.0.1:8790"`) and terminate TLS 1.2/1.3 in front of it with Caddy or Nginx, forwarding `/v1/*` only:

```caddyfile
workboard-api.example.com {
    handle /v1/* {
        request_body {
            max_size 8MB
        }
        reverse_proxy 127.0.0.1:8790
    }
    respond 404
}
```

- If TLS terminates on an upstream load balancer or container ingress that forwards to the container's interface, set `[coordinator] bind = "0.0.0.0:8790"` and `tls_terminated = true`, and restrict ingress firewall rules to the load balancer only.
- **Never proxy the dashboard port (`8787`) to the internet.** The worker API (`/v1/*`) and the human dashboard (`127.0.0.1:8787`) are separate servers with separate tokens and separate capabilities: an HTTP worker token cannot invoke `control.py` operations, cancel tasks or clear directives.

### 2. Least-privilege Git remote rules

Where your Git host supports branch and ref rulesets (GitHub Fine-Grained Rulesets, GitLab Protected Branches, Gitea/Forgejo):

1. Protect `refs/heads/main`: allow fast-forward pushes **only** from the coordinator's deploy key (and any explicitly trusted platform-lander host such as your macOS signing box).
2. Allow remote worker deploy keys / tokens to read the repository and push **only** to `refs/workboard/*`.
3. Even if an untrusted cloud worker is compromised, it can at most push candidate commits under `refs/workboard/*` (which still face cross-vendor review and the coordinator's own post-rebase guards) and cannot rewrite `main`, spoof another `host_id`, escalate its pinned `tags`, or run operator commands.

### 3. Host token lifecycle and offboarding

```sh
workboard host list                                   # live state, tags, workers, last seen
workboard host drain cloud-runner-3                   # finish reviews, stop new claims
workboard host rotate-token cloud-runner-3            # issue a fresh wbh_... token
workboard host revoke cloud-runner-3                  # invalidate token immediately & reclaim active leases
```

### 4. Reaching the control room remotely (laptop or phone)

Keep Invariant 10 intact—never expose `dashboard` (`127.0.0.1:8787`) on a public interface:

- **From a remote laptop with SSH access:** run `workboard dashboard --remote ssh://builder-1/srv/project` (or inside a worker clone whose `workboard.toml` uses `ssh://`), then open `http://127.0.0.1:8787` locally. Your browser talks only to local loopback with `X-Workboard-Token`, while Workboard fetches snapshots and sends `control.py` actions over SSH.
- **From a phone or browser over Tailscale / SSH tunnel:** forward loopback (`ssh -L 8787:127.0.0.1:8787 builder-1`) so `Host: localhost:8787` and the page token check remain intact end-to-end.
