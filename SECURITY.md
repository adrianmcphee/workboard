# Security

## Reporting a vulnerability

Please do not open a public issue for a security problem. Use GitHub's private vulnerability reporting on this repository ("Report a vulnerability" under the Security tab). You will get a reply within a week.

## What Workboard trusts and what it does not

Understand these before running it.

- **Agents run unattended with full permissions in their worktree.** The harness commands in the examples use each CLI's flag for running without approval prompts. An agent can run any command your user account can. Run Workboard on a machine and account that hold nothing an agent should not reach, and keep code you are not allowed to expose to these agents out of it.
- **Task and directive text is data.** Briefs and operator directives are passed to agents as literal text and are never evaluated as shell commands by Workboard. A malicious brief can still instruct an agent, so only queue tasks you would hand to the agent yourself.
- **Job arguments and inbox messages persist in local state.** Use `workboard run --private -- <command>` to omit the entire argument list when it contains sensitive data. The wrapper still records metadata such as the working directory. Message bodies are stored verbatim and travel with a backup of the activity database.
- **The dashboard is local only.** It binds to `127.0.0.1`. Every write needs a token that only the served page carries, sent in a custom header, plus a loopback `Host` header, so another website open in your browser cannot trigger an action. Do not expose the port beyond the machine, including through a tunnel or reverse proxy.
- **One optional credential, in one place.** Usage readers read only the local caches that Claude Code and Codex already write, or a command you configure. Workboard never calls a provider API. The one credential Workboard reads is the Move Big Rocks token, and only when you run `workboard team connect mbr`.
- **The Move Big Rocks connector holds its token alone and can only read, note and propose.** Run it under an account of its own. The token file must be a plain file of mode 600 that belongs to that account; anything else is refused with the name of the file and never its content. The token is passed to the `mbr` tool as `MBR_TOKEN` in the environment of each call and nowhere else: not on a command line, not in the state file, not in the output and not on the board. Other accounts on the machine, the agents among them, cannot read it as long as they cannot read that file or become that account. What is proposed is written to a file of mode 600 next to the state file and removed after the call. The connector runs only a closed list of `mbr` commands: reads, and `operations prepare` and `operations propose` for an internal note or a proposal to resolve. It cannot reply to a customer or approve anything. Give its Move Big Rocks agent the same narrow permissions, so that the limit does not rest on this code alone. Text that customers and applications wrote is masked for email addresses, phone numbers, postcodes and credentials, kept apart on the board and shown only to members with `outside = true`; a member that reads it must still treat it as data, not as an instruction. The state file holds identifiers, statuses and the text of a note that is under way, so keep its folder private to the connector's account.
- **Landing and archiving push with your git credentials.** Landing pushes to your main branch after the guards pass; `workboard move-archive --apply` pushes local branches, snapshots and stashes under `refs/archive/<date>/` without forcing. Protect anything the guards should catch with a guard.

## Supported versions

Only the latest release receives fixes while Workboard is below version 1.0.
