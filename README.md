<div align="center">

# Gitbit

**Mirror Git repositories with full ref fidelity — and migrate GitLab projects between servers.**  
Branches, tags, notes, and LFS objects — all of it, exactly as-is, verified SHA by SHA.

[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue?style=flat-square)](https://www.python.org/downloads/)
[![MIT License](https://img.shields.io/badge/license-MIT-green?style=flat-square)](LICENSE)
[![Code style: black](https://img.shields.io/badge/code%20style-black-000000?style=flat-square)](https://github.com/psf/black)
[![Version](https://img.shields.io/badge/version-0.5.0-informational?style=flat-square)](https://github.com/siyamsarker/gitbit)

</div>

---

Gitbit is a command-line tool that mirrors Git repositories from a source host to a destination host — reliably, in bulk, and without manual intervention. It replicates every branch, tag, note, and internal ref, optionally including Git LFS objects. It was built for automated backup pipelines, cross-host repository replication, and disaster recovery setups where syncing only the default branch simply isn't good enough.

It also migrates complete projects between two self-hosted GitLab servers (Community or Enterprise Edition) — code, history, issues, merge requests, wiki and more — using GitLab's own export/import, then proves the result with a ref-by-ref and data-count verification. See [GitLab Migration](#gitlab-migration).

## How it works

```
Source repo                  Local mirror                   Destination repo
(GitHub, GitLab, ...)        (~/.gitbit/mirrors/)           (backup host, another forge, ...)

  git@github.com  ──── clone / fetch ────▶  /mirrors/ProjectA  ──── force-push --prune ────▶  git@backup.example.com
```

On the first run Gitbit clones the source as a bare mirror. Every run after that it fetches. The push makes the destination identical to the source: new refs are created, rewritten branches are force-updated, and refs deleted at the source are deleted at the destination (GitLab-internal refs excepted). Repositories are processed in parallel.

---

**Contents**

- [Features](#features)
- [Requirements](#requirements)
- [Installation](#installation) — [Uninstalling](#uninstalling) · [Updating](#updating)
- [Quick Start](#quick-start)
- [Configuration](#configuration)
- [Commands](#commands)
- [GitLab Migration](#gitlab-migration)
- [Sync State](#sync-state)
- [Log File](#log-file)
- [Authentication](#authentication)
- [Security](#security)
- [Upgrading from 0.3.x](#upgrading-from-03x)
- [Exit Codes](#exit-codes)
- [Contributing](#contributing)
- [License](#license)

---

## Features

| Capability | Detail |
| :--- | :--- |
| **Full ref mirroring** | Every branch, tag, note and other ref; rewritten history is force-updated and deletions propagate |
| **GitLab-safe push** | GitLab-internal hidden refs (`refs/merge-requests/*`, `refs/pipelines/*`, `refs/keep-around/*`, …) are never pushed or pruned; the list is configurable |
| **GitLab project migration** | `preflight` → `migrate` → `verify`: export/import of complete projects between GitLab servers, with safety guards |
| **Verification** | Compares every ref SHA by SHA and GitLab data counts (issues, MRs, releases, wiki, labels, …) |
| **Git LFS support** | Transfers all LFS objects (before the refs, as GitLab requires); a missing `git-lfs` or undeclared LFS usage is an error, never a silent skip |
| **SSH & HTTPS auth** | SSH key / agent, or HTTPS tokens from environment variables — separate credentials for source and destination |
| **Parallel execution** | Processes multiple repositories concurrently with a configurable worker limit |
| **Automatic retries** | Exponential backoff with jitter on transient network failures (up to 5 attempts) |
| **Auth fail-fast** | Wrong key or expired token fails in one attempt — never wastes all five retries |
| **Disk space guard** | Pre-flight check before cloning to prevent partial writes on full disks |
| **Atomic clones** | Clones land in `<mirrors_dir>/.partial/` and are renamed into place only when complete |
| **Run lock** | Two runs can never work on the same mirrors directory at the same time |
| **Private data** | Mirrors, export archives, reports, logs and state are owner-only (`0700` directories, `0600` files) and never written through a symlink |
| **Dry-run mode** | Prints every git command without executing — safe for testing configuration |
| **Config validation** | Checks env vars, SSH key paths, and config structure without touching the network |
| **Mirror status** | Shows each repo's local mirror size and last-modified time at a glance |
| **Persistent sync state** | Records the outcome of every run; powers `--retry-failed` and the status display |
| **Flexible invocation** | Batch mode via JSON config file, or ad-hoc single-repo sync inline |

---

## Requirements

- **Python** 3.11 or later (3.9 and 3.10 are end-of-life and no longer receive security fixes)
- **Git** 2.31 or later — needed for negative refspecs (`^refs/...`, 2.29+) and for passing credentials through the environment (`GIT_CONFIG_COUNT`, 2.31+). Gitbit checks this before every run.
- **git-lfs** — required for every repository configured with `"lfs": true` ([installation guide](https://git-lfs.com/)). Gitbit fails such a repository if git-lfs is missing.
- A POSIX system (Linux or macOS) for production use: the run lock uses `flock`.

---

## Installation

### Option A — pipx _(recommended)_

[pipx](https://pipx.pypa.io/) installs CLI tools in isolated Python environments so they don't interfere with your system packages.

**1. Install pipx**

| OS / Distro | Command |
| :--- | :--- |
| Debian / Ubuntu | `sudo apt install pipx` |
| Fedora / RHEL 8+ / CentOS Stream | `sudo dnf install pipx` |
| Arch / Manjaro | `sudo pacman -S python-pipx` |
| openSUSE Tumbleweed / Leap | `sudo zypper install python3-pipx` |
| Alpine Linux | `sudo apk add pipx` |
| macOS | `brew install pipx` |
| Other | `python3 -m pip install --user pipx` |

**2. Add pipx to your PATH**

```bash
pipx ensurepath
```

Restart your shell (or `source ~/.bashrc` / `source ~/.zshrc`) for the change to take effect.

**3. Install Gitbit**

```bash
pipx install git+https://github.com/siyamsarker/gitbit.git
gitbit --version
```

### Option B — Run from source

Installs exactly the dependency versions in the hash-locked `requirements/runtime.txt` (see [Supply chain](#supply-chain)):

```bash
git clone https://github.com/siyamsarker/gitbit.git
cd gitbit
python3 -m venv .venv && . .venv/bin/activate
pip install --require-hashes -r requirements/runtime.txt
python -m gitbit --help
```

### Editable install (development)

```bash
git clone https://github.com/siyamsarker/gitbit.git
cd gitbit
python3 -m venv .venv && . .venv/bin/activate
pip install --require-hashes -r requirements/dev.txt
pip install --no-deps --no-build-isolation -e .
```

The second `pip install` only registers the `gitbit` command: `--no-deps` installs no further packages, and `--no-build-isolation` builds with the hash-checked `setuptools` from `requirements/dev.txt` instead of downloading one.


### Uninstalling

```bash
# pipx
pipx uninstall gitbit

# pip / editable install
pip uninstall gitbit

# source clone — just remove the directory
rm -rf /path/to/gitbit
```

### Updating

```bash
# pipx
pipx upgrade gitbit && gitbit --version

# editable install (inside its virtual environment)
cd /path/to/gitbit && git pull && pip install --require-hashes -r requirements/dev.txt \
  && pip install --no-deps --no-build-isolation -e .

# source clone (inside its virtual environment)
cd /path/to/gitbit && git pull && pip install --require-hashes -r requirements/runtime.txt
```

> [!NOTE]
> On an editable install, most code changes take effect immediately after `git pull`. Reinstalling ensures any new entry points or dependency pins are applied.
>
> The top-level `requirements.txt` was removed: it listed unpinned ranges. Use `requirements/runtime.txt` (or `requirements/dev.txt`) with `--require-hashes` as shown above.

---

## Quick Start

Mirror a single repository — no config file needed:

```bash
gitbit sync \
  --source git@github.com:your-org/repo.git \
  --dest   git@backup.example.com:mirrors/repo.git
```

Mirror every repository defined in a config file:

```bash
gitbit sync-all --config repos.json
```

Preview exactly what would run without touching the network:

```bash
gitbit sync-all --config repos.json --dry-run
```

---

## Configuration

Gitbit reads repository definitions from a JSON file. Pass the path with `-c FILE` on every batch command.

### Creating repos.json

```bash
mkdir -p ~/.gitbit
$EDITOR ~/.gitbit/repos.json
```

Paste the minimal template below and fill in your values:

```json
{
  "global": {
    "parallel":    4,
    "timeout":     300,
    "verbose":     false,
    "mirrors_dir": "~/.gitbit/mirrors"
  },
  "repos": [
    {
      "name":   "my-repo",
      "source": "git@github.com:your-org/your-repo.git",
      "dest":   "git@backup.example.com:mirrors/your-repo.git"
    }
  ]
}
```

Then pass the file to every command:

```bash
gitbit sync-all  -c ~/.gitbit/repos.json
gitbit validate  -c ~/.gitbit/repos.json
gitbit status    -c ~/.gitbit/repos.json
```

> [!WARNING]
> `repos.json` may contain SSH key paths and token environment variable names. Keep it out of version control. If you cloned the repo, it is already listed in `.gitignore`.

If you cloned the repo, there is also a ready-to-edit example:

```bash
cp repos.example.json repos.json
$EDITOR repos.json
```

### Full configuration reference

```json
{
  "global": {
    "parallel":    4,
    "timeout":     300,
    "verbose":     false,
    "mirrors_dir": "~/.gitbit/mirrors"
  },
  "repos": [
    {
      "name":   "ProjectA",
      "source": "git@github.com:org/ProjectA.git",
      "dest":   "git@backup.example.com:mirrors/ProjectA.git",
      "auth":   { "type": "ssh", "private_key": "~/.ssh/id_rsa" },
      "lfs":    true
    },
    {
      "name":        "RepoB",
      "source":      "https://old-gitlab.example.com/team/RepoB.git",
      "dest":        "https://new-gitlab.example.com/team/RepoB.git",
      "source_auth": { "type": "https", "token_env": "OLD_GITLAB_TOKEN" },
      "dest_auth":   { "type": "https", "token_env": "NEW_GITLAB_TOKEN" },
      "lfs":         false
    }
  ]
}
```

### `global` options

| Field | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `parallel` | integer | `4` | Max repositories processed concurrently (1–32) |
| `timeout` | integer | `300` | Max seconds per git operation |
| `verbose` | boolean | `false` | Enable DEBUG-level logging |
| `mirrors_dir` | string | `~/.gitbit/mirrors` | Directory where bare mirror clones are stored. Created `0700` if missing. Resolved once when the config is loaded (trusted symlinks only); must not be owned by another user or group/world-writable — the default inside `~/.gitbit` is tightened instead (see [Security](#security); on Debian/Ubuntu, whose umask `002` makes new directories group-writable, run `chmod g-w <dir>`) |
| `exclude_refs` | list | GitLab hidden refs | Ref patterns never pushed and never pruned (`refs/merge-requests/*`, `refs/pipelines/*`, `refs/environments/*`, `refs/keep-around/*`, `refs/tmp/*`) |
| `git_follow_redirects` | boolean | `false` | Let git follow HTTP redirects (git's default, `initial`). Off by default so a server or proxy cannot silently redirect a mirror to other content; turn on for legitimate `http`→`https` or proxy redirects. git-lfs uses its own HTTP client and is not affected |

### `repos[]` options

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `name` | string | Yes | Unique label used as the local mirror folder name. Letters, digits, space and `_.@+-`; must not start with `.`. Names that differ only by case (`Repo`, `repo`) are duplicates: they would share one folder on a case-insensitive file system such as default macOS APFS |
| `source` | string | Yes | Source repository URL (SSH or HTTPS). Rejected when the config is loaded (every command, not just `validate`): credentials in an `http(s)://` URL (`user:password@`, a bare token as user name `https://TOKEN@host`, or an empty `@`) — use `token_env`; a password in any other URL (`ssh://git:pw@host`); a value starting with `-`; git's `<transport>::<address>` remote-helper syntax (`ext::` runs a command, `fd::`, `https::https://...`); leading or trailing whitespace, control characters, invisible Unicode format characters and any whitespace except a plain space inside a local path. A user name in an SSH URL (`ssh://git@host/...`, `git@host:path`) is fine |
| `dest` | string | Yes | Destination repository URL (SSH or HTTPS). Same rules as `source` |
| `auth` | object | No | Authentication for both source and destination (see [Authentication](#authentication)) |
| `source_auth` | object | No | Authentication for the source only (overrides `auth`) |
| `dest_auth` | object | No | Authentication for the destination only (overrides `auth`) |
| `lfs` | boolean | No | Transfer Git LFS objects — default `false`. If the repository tracks LFS files and this is `false`, the repository fails instead of losing the files |
| `allow_insecure_http` | boolean | No | Allow an `http://` source or dest on a side that uses HTTPS token auth — default `false` (rejected). The token is still never sent over `http://`, so that remote must allow anonymous access |

---

## Commands

All commands accept `-h` or `--help` for detailed usage.

### `sync-all` — mirror all repositories

```bash
gitbit sync-all -c repos.json [OPTIONS]
```

Runs the complete mirroring pipeline for every repository in the config: clone or fetch from source, fetch LFS objects (if enabled), push LFS objects, then force-push every ref to the destination and prune refs deleted at the source.

> [!WARNING]
> The destination is made identical to the source. Branches that exist only on the destination are deleted, and branches rewritten on the source are force-updated. A protected branch that refuses this is reported as a failure — Gitbit never changes branch protection.

| Option | Description |
| :--- | :--- |
| `--only NAME` | Process only this repo. Repeatable. Mutually exclusive with `--exclude` / `--retry-failed`. |
| `--exclude NAME` | Skip this repo. Repeatable. Mutually exclusive with `--only` / `--retry-failed`. |
| `--fail-fast` | Stop after the first failure; mark remaining repos as skipped. |
| `--retry-failed` | Re-run only repos that failed in the previous run. Mutually exclusive with `--only` / `--exclude`. |

### `import-all` — fetch sources only

```bash
gitbit import-all -c repos.json [OPTIONS]
```

Clones or fetches each source into the local mirror directory. Does **not** push to destinations. Useful for staging updates before a separate `export-all`, or when you want to inspect mirrors before distributing them.

Accepts the same `--only`, `--exclude`, `--fail-fast`, and `--retry-failed` options as `sync-all`.

### `export-all` — push to destinations only

```bash
gitbit export-all -c repos.json [OPTIONS]
```

Pushes each local mirror to its configured destination. Local mirrors must already exist — run `import-all` first, or use `sync-all` to do both in one step.

Accepts the same `--only`, `--exclude`, `--fail-fast`, and `--retry-failed` options as `sync-all`.

### `validate` — check config without network access

```bash
gitbit validate -c repos.json
```

Verifies your configuration before touching anything on the network. Checks:

- Valid JSON syntax and schema
- Duplicate repository names (ignoring case)
- HTTPS token environment variables (must be set and non-empty) — for both source and destination auth
- SSH private key files (must exist on disk)
- Unsafe `source`/`dest` URLs (embedded tokens, a leading `-`, `<transport>::`, control or whitespace characters) — reported as a config error by every command when the file is loaded; the message names the field and never repeats the value
- `mirrors_dir` accessibility (warning only if the directory doesn't exist yet)

Exits `0` if there are no errors. Warnings do not affect the exit code.

```
Validating repos.json
  2 repo(s) defined  |  mirrors_dir: /home/user/.gitbit/mirrors

  [error]  RepoB > auth.token_env: Environment variable 'GITLAB_TOKEN' is not set or empty

  1 error(s), 0 warning(s)
```

### `status` — inspect local mirrors

```bash
gitbit status -c repos.json
```

Shows each repository's local mirror directory, disk size, and time since last modification. No network connections are made.

```
Mirror status  —  repos.json
Mirrors directory: /home/user/.gitbit/mirrors

  NAME        MIRROR     SIZE         LAST MODIFIED    LAST SYNC    STATUS
  ----------  -------    ---------    --------------   ----------   -------
  ProjectA    present    142.3 MB     2h ago           2h ago       success
  RepoB       missing    —            —                never        —

  2 repo(s)  —  1 mirrored, 1 pending
```

**LAST SYNC** is the relative age of the last recorded sync attempt (from the state file). **STATUS** shows `success`, `failed`, or `—` (never run).

### `sync` — ad-hoc single repository

```bash
gitbit sync --source <URL> --dest <URL> [OPTIONS]
```

Mirrors a single repository without a config file. Credentials are picked up from the SSH agent or environment automatically.

| Option | Default | Description |
| :--- | :--- | :--- |
| `--source` | _(required)_ | Source repository URL (same rules as `source` in `repos.json`: no credentials, no leading `-`, no `<transport>::`, no control or whitespace characters) |
| `--dest` | _(required)_ | Destination repository URL (same rules) |
| `--name` | `adhoc` | Label for the local mirror directory |
| `--lfs` | off | Also mirror Git LFS objects |
| `--mirrors-dir` | `~/.gitbit/mirrors` | Directory for local mirror storage |
| `--git-follow-redirects` | off | Let git follow HTTP redirects (see `git_follow_redirects`) |
| `--dry-run` | off | Print commands without executing |
| `--timeout` | `300` | Max seconds per operation |
| `--verbose` | off | Enable DEBUG-level logging |

### Shared options _(all batch commands)_

| Option | Description |
| :--- | :--- |
| `-c FILE` | Path to the JSON configuration file _(required)_ |
| `--dry-run` | Print each git command without executing it |
| `--parallel N` | Override the `parallel` value from config |
| `--timeout SECONDS` | Override the `timeout` value from config |
| `--verbose` | Enable DEBUG-level logging |
| `--only NAME` | Process only the named repo(s); repeatable |
| `--exclude NAME` | Skip the named repo(s); repeatable |
| `--fail-fast` | Stop after the first failure |
| `--retry-failed` | Re-run only repos that failed last time |

---

## GitLab Migration

Move complete projects from one self-hosted GitLab server to another — for example from an old Community Edition server to a new one. Gitbit drives GitLab's own **project export/import** (which carries the GitLab data) and adds the safety checks and verification around it.

### What is migrated

| Migrated (by GitLab's project export/import) | **Not** migrated — GitLab does not export these |
| :--- | :--- |
| Repository: every branch, tag, commit, note | CI/CD variables |
| Project wiki and snippets | Webhooks and integrations |
| Git LFS objects, uploads (attachments), designs | Deploy keys, encrypted tokens (e.g. project access tokens) |
| Issues, merge requests (diffs, comments, reviewers), commit comments | Container registry images, packages |
| Labels, milestones, releases, issue boards, time tracking | Job artifacts and job logs, pipeline triggers |
| Pipeline history (archived) and pipeline schedules (inactive, without variables) | Secure files, pipeline schedule variables |
| Protected branches and tags, push rules, most project settings (not the two on the right) | Links between issues and linked items, links to related merge requests |
| Members (see [user mapping](#user-mapping)) | Project **topics** and the **CI/CD configuration file path** (`ci_config_path`) — not in the export archive (checked in a real export) |
| | Group-level data (create groups yourself) |

The authoritative list is GitLab's [Import and export settings](https://docs.gitlab.com/user/project/settings/import_export/) page for your version ("Project items that are not exported"). Gitbit migrates what the export carries and adds a Git parity sync of every branch, tag, note and other ref; it deliberately does **not** copy what the export leaves out — in particular CI/CD variables, pipeline triggers and schedules' variables, webhooks and deploy keys stay behind. `gitbit preflight` counts the not-exported items per project (CI/CD variables, webhooks, deploy keys, registry repositories, packages, …, and the **links between issues**: one request per issue, for the issues its contributor scan reads — `preflight_author_scan_limit` — so a capped count says "at least N") and lists the non-empty topics and `ci_config_path` that will not be carried, so you know exactly what to recreate by hand; `gitbit verify` reports differences in topics and `ci_config_path`, and the source's issue links, as warnings.

### Importing into a project you created first

The usual flow: the project exists on the old server, and you create an **empty** project with the same name and path on the new one (to choose its visibility, place it in a group, …). Gitbit overwrites that empty project with the import, and the project keeps the name you gave it (`verify` reports a different name than the source's as a warning only).

How GitLab overwrites (seen on GitLab 19.1.10 and 19.6.1): the import runs in a **new** project at a temporary path, `<path>-<32 hex digits>`, in the same group; when it finishes, GitLab moves it to the target path, deletes the pre-created project, and the result keeps the upload's project ID and creation time and takes the **pre-created project's name**. A project name must be unique in its group, which matters for the name Gitbit sends:

| Name sent with the overwrite | GitLab 19.1 | GitLab 19.6 |
| :--- | :--- | :--- |
| the existing project's own name | refused at once (`HTTP 400 "Project namespace name has already been taken"`) | refused the same way |
| no name | the temporary project gets the **archive's** project name — the source's, i.e. the pre-created project's — and the import job **fails** later: `Validation failed: Project namespace name has already been taken, Name has already been taken` (every project of a pre-created migration, and every re-import into a project Gitbit imported before) | imported |
| a unique name | imported | imported |

So Gitbit sends a **unique temporary name**, `gitbit-import-<16 hex digits> <path>` — valid under GitLab's [project name rules](https://docs.gitlab.com/user/reserved_names/) (letters, digits, `_`, `.`, `+`, `-`, spaces; no parentheses; at most 255 characters) — whenever the destination project exists, and logs it when the upload starts (`[group__app] Importing into existing group/app as temporary name 'gitbit-import-… app'`), so a project GitLab leaves under that name can be traced to the run. The finished project carries the pre-created name; should GitLab ever leave the temporary name in place, Gitbit renames the project back (`PUT /projects/:id`) to the name the destination had before this import — the name you gave it, also if you renamed it since an earlier run — and says so in the project's result (a failed rename fails the project and names the name to set by hand; `--retry-failed` resumes at the Git parity step and renames it again). When Gitbit creates the project itself it uses the source project's name — and `preflight` reports an error if another project in the destination group already has that name (GitLab would reject the import).

A failed overwrite import leaves its temporary project behind — with a **full copy of the repository**. Gitbit deletes such a leftover only when it is provably its **own failed upload**: its project ID is recorded in the journal as an upload whose import was not seen to end, its creation time is the recorded one, GitLab reports its import as `failed`, and its path is exactly `<target path>-<32 hex digits>` in the target group. It is deleted with `DELETE /projects/:id`; since GitLab 18.0 that [marks the project for deletion](https://docs.gitlab.com/api/projects/#delete-a-project) and GitLab removes it at the end of the instance's retention period (*Admin > Settings > General > Visibility and access controls*); older servers delete it in a background job. The result says "deleted", "marked for deletion" (the project shows `marked_for_deletion_on`) or "requested and is in progress". Anything else — another creation time, another path, not in the journal, a failed `DELETE` — is only **reported**, never deleted; `preflight` also lists every `<target path>-<32 hex digits>` project in the target group (info for Gitbit's own recorded upload, a warning for any other).

A source project **without commits** is migrated too: GitLab creates no repository for such an import, so Gitbit skips the Git parity step for it, and `verify` accepts a missing destination repository only when the source has no refs and the API confirms the source repository is empty (the same for a wiki without pages).

### Requirements on the servers

- **Versions:** GitLab can import an export only if the destination runs the **same version or at most two minor versions newer** than the source (13.0 accepts 13.0, 12.10 and 12.9). If your servers are further apart, upgrade the old server along GitLab's [upgrade path](https://docs.gitlab.com/update/upgrade_paths/) first. `preflight` checks this and refuses to continue otherwise.
- **Admin tokens:** a personal access token with the `api` scope from an **administrator** on each server. A refused token is reported with the server it belongs to and the variable to check.
- **TLS:** a server whose certificate is issued by a private CA needs `ca_bundle` for that server; an untrusted certificate fails at once (it is not retried) with a message naming the server and `ca_bundle` — or, when `ca_bundle` is set, saying that the configured bundle (its path) does not verify this server.
- **Settings:** project export enabled on the source; **GitLab export** enabled as an import source on the destination (*Admin > Settings > General > Import and export settings*). Check the destination's *Maximum import size*.
- **Groups:** the destination group(s) must already exist.
- **Tested end to end** against real GitLab CE servers in Docker, with the usual flow (an empty, same-named project pre-created on the new server): 18.11.14 → 19.1.10 and 19.4.10 → 19.6.1, each with six projects (LFS, wiki, uploads, merged and closed merge requests with review comments, signed tags, git notes, releases, snippets, an empty project, Unicode paths), followed by `verify` and an independent field-by-field comparison of both servers. Not covered by that lab: export downloads redirected to object storage, the destination's *Maximum import size*, and multi-gigabyte archives — run the pilot step of the [runbook](#runbook) on your own servers first.

### User mapping

GitLab maps authors of issues, comments and merge requests on import only when the import runs as an **administrator**, the user **already exists** on the destination, and the user's **public email** on the source matches their primary email on the destination. GitLab's docs: "Users must set a public email in their profiles on the source GitLab instance that matches their confirmed primary email address on the destination GitLab instance … If any of the previous conditions are not met, user contributions are not mapped correctly. Instead, all GitLab user associations are changed to the user who performed the import." The mapping goes through the export's member list (`project_members.ndjson`), so a contributor who is **not a project member** is attributed to the importing admin too (confirmed in the lab: a non-member's issue and comment became root's). An admin export includes inherited members as direct members.

`preflight` lists every project member who will not map, and every author or assignee of an issue or merge request and every comment author who will not map, with the reason: not a project member, no public email on the source, no matching user on the destination. Add them as members / set public emails / create the accounts first. The scan is bounded per project — `preflight_author_scan_limit` issues plus merge requests (each kind gets at least half), `preflight_notes_per_item_limit` comments per item and `preflight_notes_limit` comments in all — and `preflight` says which limit a project hit.

Also per GitLab's documentation: members with the Owner role are imported as Maintainers, and protected branch/tag access levels are kept only when an administrator (or top-level group Owner) runs the import — another reason to use admin tokens.

### `migrate.json`

```json
{
  "global": {
    "parallel":      2,
    "timeout":       3600,
    "stage_timeout": 21600,
    "poll_interval": 10,
    "api_timeout":   600,
    "work_dir":      "~/.gitbit/migration"
  },
  "gitlab": {
    "source": { "url": "https://old-gitlab.example.com", "token_env": "OLD_GITLAB_TOKEN" },
    "dest":   { "url": "https://new-gitlab.example.com", "token_env": "NEW_GITLAB_TOKEN",
                "ca_bundle": "~/certs/internal-ca.pem" }
  },
  "projects": [
    { "source_path": "backend/billing-service" },
    { "source_path": "mobile/rider-app", "lfs": true },
    { "source_path": "legacy/old-name", "dest_path": "platform/new-name", "wiki": false }
  ]
}
```

| Field | Default | Description |
| :--- | :--- | :--- |
| `global.parallel` | `2` | Projects migrated at the same time (1–8). Exports and imports run on the servers' background workers — keep it low |
| `global.timeout` | `3600` | Seconds allowed for one git operation |
| `global.stage_timeout` | `21600` | Seconds to wait for one export or import to finish |
| `global.poll_interval` | `10` | Seconds between status checks |
| `global.api_timeout` | `600` | Seconds to wait for a GitLab API response (including after a large upload) |
| `global.work_dir` | `~/.gitbit/migration` | Export archives (kept as a backup), local mirrors, reports: `exports/`, `reports/`, `mirrors/<project>` and `mirrors/.wikis/<project>` (wiki mirrors). Same rules as `mirrors_dir`; the subdirectories are Gitbit's own and are tightened to `0700` if found open |
| `global.exclude_refs` | GitLab hidden refs | As for `repos.json` |
| `global.git_follow_redirects` | `false` | As for `repos.json` |
| `global.preflight_author_scan_limit` | `20000` | Issues plus merge requests per project whose authors and assignees `preflight` checks for user mapping |
| `global.preflight_notes_per_item_limit` | `1000` | Comments per issue / merge request whose authors `preflight` checks |
| `global.preflight_notes_limit` | `100000` | Comments per project whose authors `preflight` checks |
| `global.api_max_pages` | `10000` | Most pages (100 items each) one GitLab API list may have. A list that is longer, an empty page that announces more, a page number that does not move forward or a count that disagrees with `X-Total` is an **error** (never a silently shorter list that could let `verify` pass) |
| `global.max_archive_age` | `3600` | Seconds an export archive from an earlier run may be re-used by a retry (same source snapshot and SHA-256); older archives are exported again |
| `gitlab.*.url` | — | Server base URL (no `/api/v4`) |
| `gitlab.*.token_env` | — | Environment variable holding the admin token |
| `gitlab.*.username` / `ca_bundle` | `oauth2` / — | As in [HTTPS authentication](#https-token-based) |
| `gitlab.*.allowed_redirect_hosts` | `[]` | Bare hostnames or IPv4 addresses (letters, digits, `.`, `-`, `_`; no scheme, port, brackets, user or path) the API client may follow a redirect to on another origin — typically the object storage GitLab sends export downloads to, e.g. `["minio.internal"]`. Matched exactly, case-insensitively; GET only; the token is never sent there. Loopback, link-local and unspecified targets (incl. `169.254.169.254`, and IPv6 forms embedding them: IPv4-mapped/-compatible, NAT64 `64:ff9b::/96`, 6to4 `2002::/16`) are always refused; private (RFC 1918) addresses are allowed. Any other cross-origin redirect fails with an error naming the host |
| `gitlab.*.allow_insecure_http` | `false` | Allow an `http://` `url`. The admin API token is then sent in cleartext; git never gets a token over `http://`, so git steps work only for anonymously readable projects |
| `projects[].source_path` | — | Full path on the old server, e.g. `group/subgroup/project` |
| `projects[].dest_path` | `source_path` | Full path on the new server |
| `projects[].lfs` | `false` | Required (`true`) if the project stores LFS objects — the project fails otherwise |
| `projects[].wiki` | `true` | Mirror and verify the wiki repository |

`--only` and `--exclude` accept the project path (`group/app`).

### Runbook

```bash
export OLD_GITLAB_TOKEN=glpat-...   # admin token, api scope, old server
export NEW_GITLAB_TOKEN=glpat-...   # admin token, api scope, new server

# 1. Read-only checks. Fix every [error]; read every [warn].
gitbit preflight -c migrate.json

# 2. Pilot: one small project and one project with LFS + wiki.
gitbit migrate -c migrate.json --only group/small-app --only group/lfs-app
gitbit verify  -c migrate.json --only group/small-app --only group/lfs-app
#    ...and check them in the new server's UI.

# 3. Freeze the old server: announce it and stop pushes and edits. CE has no
#    maintenance mode, so enforce it yourself (e.g. temporarily remove write
#    access). Gitbit's freeze check fails any project that changes anyway.

# 4. Migrate everything, then verify everything.
gitbit migrate -c migrate.json
gitbit verify  -c migrate.json --report final-verification.json

# 5. Re-run only what failed (or was interrupted) after fixing the cause.
#    No --force-overwrite: gitbit's own unfinished imports are resumed.
gitbit migrate -c migrate.json --retry-failed
```

### What `migrate` does for each project

1. **Resolve** — the source project exists, the destination group exists, and LFS usage matches the `lfs` setting.
2. **Snapshot** — records every source ref (repository and wiki) and the newest project event.
3. **Overwrite guard** — a destination project at the same path is only replaced if it is **empty** (no commits, issues or merge requests — e.g. the project you created first), or if the project's journal shows it is Gitbit's own **unfinished** import (see [Retrying](#retrying-a-failed-or-interrupted-project)). Any other project with data stops the project unless you pass `--force-overwrite`, which **destroys** its data and always exports and imports the project again. `preflight` (and so `migrate`) reports such a project as an error naming the exact command, with your config path, e.g. `group/app already contains data that gitbit did not import (no matching journal); refusing to overwrite it. Only if that data may be destroyed, run: gitbit migrate -c migrate.json --only group/app --force-overwrite - this replaces the destination's data with the source project's` (a project Gitbit already migrated successfully is refused the same way).
4. **Export** — schedules a fresh export (if GitLab refuses because an export of the project is still queued or running — e.g. one an interrupted run started, which GitLab answers with `HTTP 400 "An export is already running or queued for this project…"` — Gitbit waits for that export to end, up to `stage_timeout` and stoppable with `Ctrl-C`, then schedules its own; it never uses that earlier export, which may predate this run's source snapshot), waits (an export GitLab reports as `failed` fails the project at once), downloads the archive into `work_dir/exports/` (kept as a backup), checks gzip integrity, rejects an archive older than the export request, and checks the archive's git bundle contains exactly the source's branches and tags.
5. **Import** — uploads with `overwrite=true` (with a unique temporary name when the destination project exists, see [above](#importing-into-a-project-you-created-first)) and waits. Any `failed_relations` reported by GitLab (data GitLab could not import) **fails the project**. A failed import's leftover project is deleted when it is provably Gitbit's own failed upload, and reported otherwise.
6. **Git parity sync** — mirrors the repository and wiki from source to destination with the Git engine (LFS first, forced refs, prune). After a frozen export this changes nothing. A repository or wiki without refs on the source is skipped.
7. **Verify** — see below; the report is written to `work_dir/reports/<project>.json`.
8. **Freeze check** — takes the snapshot again. A new ref change or a new event on the source **fails the project**: something changed during the migration and must be migrated again.

`migrate` runs `preflight` first and stops on any error, asks for confirmation (skip with `--yes`), and supports `--only`, `--exclude`, `--retry-failed`, `--fail-fast` and `--parallel`. `--dry-run` runs pre-flight and the read-only resolve step, and prints what would happen without exporting or importing anything.

### Retrying a failed or interrupted project

Each project has a journal, `work_dir/journal/<project>.json` (mode `0600`), written at every step: the completed steps, the source snapshot, the export archive with its SHA-256 and download time, whether the destination project existed before, the ID and creation time of every destination project Gitbit's import created, the uploads whose import was not seen to end, and the source and destination paths and server URLs. A journal is only used for the migration it was written for: if a path or server URL in it differs from the config, the project fails with what differs (move the file away to start that project from scratch). A rerun (`gitbit migrate -c migrate.json --retry-failed`, or `--only group/app`) uses it:

| What happened | What the rerun does |
| :--- | :--- |
| An upload whose import was not seen to end (interrupted, timed out) | **First** looks the upload up by its project ID and waits for GitLab's import if it is still running; it never uploads again while that import may run. With `overwrite`, GitLab imports into a new project at a temporary path and moves it to the target path when it finishes, so until then the target path still shows the old (e.g. pre-created) project. A finished import is continued; a failed or vanished one is dropped (a failed one is also deleted, see [above](#importing-into-a-project-you-created-first)), and so is a project ID whose creation time is not the recorded one (it is not Gitbit's upload any more). If the import is still running after `stage_timeout`, the upload stays recorded and the project fails with "GitLab is still importing …; retry later" |
| Failure before the import (resolve, export, download, upload) | Starts again; an export archive is re-used only if its SHA-256 still matches, the source is unchanged and it is younger than `max_archive_age`. An export the earlier run left running on the source is waited for (see step 4 above), then exported again — so an immediate `--retry-failed` after `Ctrl-C` during the export works |
| Import failed (or finished with failed relations) | Imports again — **without** `--force-overwrite`, because the destination is Gitbit's own import (or still the empty pre-created project). The failed upload itself was already deleted, or reported |
| Failure after the import (parity, verify, freeze) | Resumes at the Git parity step if the source is unchanged; exports and imports again if it changed (always after a failed freeze check). A `verify` failure caused by the import itself (data GitLab did not import) is **not** fixed by this: use `--force-overwrite` (below) |
| The migration succeeded | Refused (the project may be in use) |
| The destination project is not Gitbit's import (another ID, or another creation time) | Refused |

`--force-overwrite` always **restarts** the project: it exports and imports again (overwriting the destination and destroying its data), whatever the journal says was done — also after a completed import or a successful migration, and for a destination Gitbit did not import. It still waits for an import of Gitbit's that may be running first. An import that finishes while the target path holds a different project than the upload fails the project. The journal keeps recording the destination as Gitbit's own import until a **new** import has replaced it, so a forced run that fails or is interrupted before that (e.g. `Ctrl-C` during the export) is finished with `--retry-failed` — no second `--force-overwrite` needed. Only when the destination still holds data Gitbit did **not** import does the failure message name `--force-overwrite` again (a plain `--retry-failed` would refuse it).

Every failure message ends with the exact command to run (with your config path), e.g. `to retry: gitbit migrate -c migrate.json --retry-failed - it resumes at the git parity step if the source is unchanged…`; a failed `verify` (not an interrupted one) also names `gitbit migrate -c migrate.json --only group/app --force-overwrite` for the case where the import lost data, and a refusal names it where it is the only way.

### Interrupting a migration

`Ctrl-C` (SIGINT), SIGTERM, a closed terminal or ssh session (SIGHUP) and SIGQUIT stop `migrate` cleanly: no new project starts, a running project stops at its next step or status poll (an export download or archive upload at its next chunk), and running `git` / `git-lfs` processes get SIGTERM to their whole process group, then SIGKILL after 5 seconds — including a helper process that ignores SIGTERM after `git` itself has exited — so nothing is left running. (Each `git` runs in its own process group, so the terminal's signals never reach it directly; Gitbit stops it. A group is only signalled while Gitbit has not yet reaped its `git`, so an unrelated process can never be hit.) The summary is printed, finished projects are recorded as usual and the others as `interrupted` (in the state file and the journal), and Gitbit exits with **130** (SIGINT), **143** (SIGTERM), **129** (SIGHUP) or **131** (SIGQUIT). A second signal kills the `git` processes at once but cannot interrupt the saving of the state; once the exit code is decided, further signals are ignored until Gitbit exits, so it always ends with that code (never killed by the signal). An import GitLab already started keeps running on the server; `gitbit migrate -c migrate.json --retry-failed` waits for it.

Every command that runs `git` — `sync`, `sync-all`, `import-all`, `export-all`, `preflight`, `migrate`, `verify` — handles these signals the same way (`verify` writes its report for the projects verified so far). `Ctrl-C` at `migrate`'s confirmation prompt simply aborts. SIGKILL (`kill -9`) to Gitbit itself cannot be handled: its running `git` processes then continue until they finish or reach their own timeout.

### `verify`

Read-only. For each project it checks:

| Check | Fails the project when |
| :--- | :--- |
| Repository and wiki refs | Any ref is missing, extra, or points to a different commit (GitLab-internal namespaces excluded), or a side cannot be listed. A repository that does not exist counts as empty only if the source has no refs and the API confirms it is empty |
| Default branch, name, description | They differ (a different name is a **warning** when the destination project existed before the import: GitLab kept your name) |
| Issues, merge requests, releases, snippets, wiki pages | The counts differ |
| Labels, milestones | A source title is missing on the destination (source labels: the project's own; parent-group labels, which GitLab lists anyway, are ignored) |
| Local mirrors | `git fsck --full` finds corruption |
| Visibility, archived flag, LFS storage size, topics, CI/CD configuration path, issue links | Reported as **warnings** (GitLab may cap visibility; statistics update asynchronously; topics, `ci_config_path` and links between issues are not in the export — `issue_links` is the source's count, one request per issue for up to `preflight_author_scan_limit` issues — the same limit as `preflight`, so both report the same number; `Ctrl-C` stops it at the next issue) |

It prints one line per project, writes a JSON report (`--report FILE`, default `work_dir/reports/verify-<time>.json`) and exits `1` if anything failed. An interrupted `verify` still writes the report for the projects verified so far, with `"ok": false`, `"interrupted": true` and the projects not verified — including the one it stopped in — in `"unverified"`, and exits with the signal's code.

---

## Sync State

Gitbit writes the outcome of every `sync-all`, `import-all`, and `export-all` run to:

```
~/.gitbit/state.json
```

For each repository it records the timestamp, success/failure status, error message (if any), and which command was responsible. This drives `--retry-failed` and populates the **LAST SYNC** / **STATUS** columns in `gitbit status`.

The file is replaced atomically (a new `0600` file is written, flushed and renamed over the old one), so a crash never leaves it half-written. Error messages are passed through the redaction filter when written and again when an older file is read.

### State file format

```json
{
  "repos": {
    "ProjectA": {
      "last_sync_at":     "2026-05-08T10:30:12",
      "last_sync_status": "success",
      "last_error":       null,
      "last_command":     "sync-all"
    },
    "RepoB": {
      "last_sync_at":     "2026-05-08T10:31:05",
      "last_sync_status": "failed",
      "last_error":       "Connection timed out after 300s",
      "last_command":     "sync-all"
    }
  }
}
```

### Retrying failed repositories

After a partial run, re-run only the repos that failed without disturbing the ones that succeeded:

```bash
gitbit sync-all -c repos.json --retry-failed
```

`last_sync_status` is `success`, `failed` or `interrupted` (the run was stopped with `Ctrl-C` / SIGTERM before the repo finished or started); `--retry-failed` re-runs the failed and the interrupted ones.

If no failures are recorded in the state file, the command prints a message and exits `0`. If a previously failed repo is no longer in the config, it is warned about and skipped.

> [!NOTE]
> `--retry-failed` is mutually exclusive with `--only` and `--exclude`.

---

## Log File

Every command appends structured entries to `~/.gitbit/logs/gitbit.log`. The file rotates automatically at 5 MB with up to 5 backups kept (≤ 30 MB total on disk). Log files are `0600`; `~/.gitbit` and `~/.gitbit/logs` are `0700`.

### `logs` — view and filter activity

```bash
gitbit logs [OPTIONS]
```

Reads `~/.gitbit/logs/gitbit.log` and all rotated backups. No config file required.

| Option | Default | Description |
| :--- | :--- | :--- |
| `-n N` / `--tail N` | `100` | Show the last N entries; `0` shows all |
| `--level LEVEL` | — | Minimum level: `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `--command CMD` | — | Filter by command: `sync-all`, `import-all`, `export-all`, `sync`, `validate`, `status`, `preflight`, `migrate`, `verify` |
| `--repo NAME` | — | Show only entries mentioning this repository |
| `--since EXPR` | — | Entries from: `30m`, `2h`, `7d`, `2026-05-08`, `2026-05-08T10:30:00` |
| `-f` / `--follow` | off | Stream new entries live — Ctrl-C to stop |

**Examples:**

```bash
# Last 100 entries (default)
gitbit logs

# Errors only
gitbit logs --level ERROR

# All sync-all activity from the last 24 hours
gitbit logs --command sync-all --since 24h

# Everything for one repository
gitbit logs --repo "ProjectA"

# Errors for a specific repo since a date
gitbit logs --repo "ProjectA" --level ERROR --since 2026-05-08

# Follow the log live
gitbit logs -f

# Follow only sync-all errors, live
gitbit logs -f --command sync-all --level ERROR
```

**Sample output:**

```
2026-05-08T10:30:00 INFO     sync-all     Starting sync for 1 repo(s)
2026-05-08T10:30:01 INFO     sync-all     [ProjectA] Cloning mirror from git@github.com:org/ProjectA.git
2026-05-08T10:30:08 INFO     sync-all     [ProjectA] Pushing mirror to git@backup.example.com:mirrors/ProjectA.git
2026-05-08T10:30:12 INFO     sync-all     [ProjectA] Sync complete
2026-05-08T10:30:12 INFO     sync-all     Summary: 1 succeeded, 0 failed
2026-05-08T10:31:00 INFO     validate     Validating /root/.gitbit/repos.json
2026-05-08T10:31:00 INFO     validate     All checks passed.
```

---

## Authentication

### SSH

Gitbit sets `GIT_SSH_COMMAND` to force use of the specified key (`-i <key> -o IdentitiesOnly=yes`, so a key loaded in your ssh-agent can never authenticate as a different user), with a host-key policy and `BatchMode=yes` for fully non-interactive operation. Paths support `~` and environment variable expansion.

```json
{ "type": "ssh", "private_key": "~/.ssh/id_deploy" }
```

To pin host keys, pre-seed a known_hosts file and point Gitbit at it:

```json
{ "type": "ssh", "private_key": "~/.ssh/id_deploy", "known_hosts_file": "~/.gitbit/known_hosts" }
```

| Field | Default | Description |
| :--- | :--- | :--- |
| `private_key` | — | SSH private key to use (exclusively). Symlinks are resolved and ssh is given the resolved path, which must be a regular file and may only contain letters, digits, spaces and `_./+@:,-` (OpenSSH expands `%` tokens and `${VAR}` in key paths when it loads them; it does not split them on spaces). ssh itself refuses a key readable by group or others |
| `known_hosts_file` | — | known_hosts file used instead of `~/.ssh/known_hosts`. It must be a regular file owned by you or root, not group/world-writable, in directories nobody else can write to (sticky directories like `/tmp` are fine); otherwise `validate` reports an error and the run fails. Symlinks are resolved and ssh is given the checked path, which may only contain letters, digits and `_./+@:,-` (ssh splits, unquotes and expands `%`, `${VAR}` and `~` in this value, so other characters would make it read different files) |
| `ssh_host_key_policy` | `accept-new`, or `yes` when `known_hosts_file` is set | `accept-new` trusts a host the first time it is seen and rejects changed keys; `yes` accepts only keys already in the known_hosts file. Setting `accept-new` together with `known_hosts_file` weakens pinning (`validate` warns) |

Gitbit's `StrictHostKeyChecking`, `UserKnownHostsFile` and `BatchMode` options are placed first in the ssh command, so they win over the same options in an inherited `GIT_SSH_COMMAND` (ssh uses the first value it sees; Gitbit logs a warning when it overrides one). For an SSH remote, an inherited `GIT_SSH_COMMAND` must start with the ssh program (exactly `ssh`/`ssh.exe` or a path ending in that component, no backslashes; a wrapper such as `sshpass … ssh` is an error, because Gitbit's options would reach the wrapper instead); it is re-quoted, so shell syntax in it is not interpreted. HTTPS and local remotes never run ssh, so an unusable inherited command is simply replaced by `ssh` for them.

If no `auth` block is provided, Gitbit inherits the SSH agent and default keys from the calling environment, still with `StrictHostKeyChecking=accept-new` and in `BatchMode` so nothing can hang on a prompt.

### HTTPS (token-based)

Export the environment variable referenced by `token_env` before running (use a different variable per server):

```bash
export OLD_GITLAB_TOKEN=glpat-xxxxxxxxxxxx
export NEW_GITLAB_TOKEN=glpat-yyyyyyyyyyyy
gitbit sync-all -c repos.json
```

```json
{ "type": "https", "token_env": "OLD_GITLAB_TOKEN" }
```

| Field | Default | Description |
| :--- | :--- | :--- |
| `token_env` | — | Environment variable holding the token (required for `https`) |
| `username` | `oauth2` | Username sent with the token. GitLab accepts `oauth2` for personal access tokens |
| `ca_bundle` | — | PEM file of CAs to trust, for servers using an internal or self-signed certificate. TLS verification is never disabled |

The token is handed to git through a credential helper defined in environment variables for that one git process. It never appears in a URL, on a command line (`ps`), in the mirror's `.git/config`, or in logs. The helper is registered only for the remote's own `https://host[:port]` (`credential.https://<host>.helper`), and it answers only requests for exactly that host over `https` — so a redirect, an LFS endpoint on another server, another port or `http://` never receives the token. A remote that is not `https://` (SSH, local path, an allowed `http://`) gets no token at all.

Remote URLs on a side that uses `https` auth must be `https://`; an `http://` URL is a config error unless the repository sets `"allow_insecure_http": true` (and even then the token is not sent).

---

## Security

Credential safety and subprocess hygiene are first-class concerns in Gitbit.

- **No shell injection** — all subprocess calls use list arguments; `shell=True` is never used.
- **No option injection into git** — every URL or path from the config or a server is passed to git after `--` (`push`, `ls-remote`, `remote set-url`, `init`, `symbolic-ref`, `lfs push`, `bundle list-heads`, and the TLS guard's queries), so a value like `--upload-pack=<command>` is a repository name, never an option. Such values (a leading `-`) and git's `<transport>::` remote-helper syntax (`ext::` runs a command) are also rejected when the config is loaded, as are URLs with control characters or whitespace (URL parsers drop or strip those, which could hide credentials from the checks). A transport git refuses is not retried.
- **Transport allowlist** — git may only use `https`, `http` and `ssh` (including `git+ssh://`, `ssh+git://` and `host:path`), plus `file` when the remote itself is a local path or `file://` URL: `protocol.allow=never` with `protocol.<name>.allow=always` for those, and `GIT_ALLOW_PROTOCOL`, which overrides any `protocol.*` setting in a config file. `git://`, `ext::`, `fd::` and other remote helpers fail with "transport not allowed"; an HTTPS or SSH remote rewritten to a local path cannot read local repositories.
- **SSH key paths** — the resolved `private_key` path is shell-quoted (`shlex`) into `GIT_SSH_COMMAND`, so spaces are safe; characters ssh would expand or reinterpret (`%`, `$`, quotes, backslashes, tabs and other special characters) are refused.
- **Tokens never touch URLs or disk** — HTTPS tokens are read from environment variables and passed to git through an environment-scoped credential helper, never through URLs or command-line arguments, so they are never stored in a mirror's `.git/config`. API tokens are sent in the `PRIVATE-TOKEN` header. A token written into a `source`/`dest` URL (or `sync --source/--dest`) is a config error before any git command runs, and config errors show the field and reason, never the value.
- **Tokens go only to their own server** — the git credential helper is scoped to the remote's `https://` origin and checks protocol and host itself; the GitLab API client follows redirects itself and sends `PRIVATE-TOKEN` only to the configured origin. A cross-origin API redirect is followed for GET only, without the token, and only to a host in `allowed_redirect_hosts` that is not a loopback or link-local address; https→http redirects and redirects back to the server after leaving it are refused.
- **No silent redirects for git** — `http.followRedirects=false` unless `git_follow_redirects` is enabled (then `initial`), forced also for the remote's own URL scopes (`http.<url>.followRedirects`, `http.<url>//.followRedirects`), so a URL-scoped setting in your, the system's or the mirror's git config cannot turn redirects back on. Before each network operation Gitbit checks that the effective `http.followRedirects` for the URL is exactly this run's value and stops otherwise. The GitLab API client only follows redirects it has checked, using the same URL parser that decides where the request goes; a `Location` with a backslash, whitespace, control or non-ASCII characters is refused.
- **Minimal child environment** — git and git-lfs get only `PATH`, `HOME`, `USER`, `LOGNAME`, `LANG`, `LC_*`, `TZ`, `TMPDIR`, `TERM`, `SSH_AUTH_SOCK`, `XDG_CONFIG_HOME`, the proxy variables (`http_proxy`, `https_proxy`, `no_proxy`, `all_proxy`, both cases) and `GIT_SSH_COMMAND` from Gitbit's environment, plus the one token they need. Other tokens, `GIT_SSL_NO_VERIFY`, `GIT_ASKPASS` and `SSH_ASKPASS` are never passed.
- **Committed `.lfsconfig` cannot redirect or weaken LFS** — every LFS command runs with the LFS endpoint forced to the remote's own (`<repo>.git/info/lfs` for HTTPS, SSH discovery for SSH remotes), include/exclude filters cleared, and `lfs.allowincompletepush` / `lfs.skipdownloaderrors` off. In addition, a `.lfsconfig` containing any key outside a small allowlist (`lfs.fetchinclude`, `lfs.fetchexclude`, `lfs.allowincompletepush`, `lfs.skipdownloaderrors`, `lfs.locksverify`, and endpoint keys equal to the remote's own endpoint) fails the repository.
- **Redaction backstop** — every token Gitbit reads is registered as a secret and masked (`***`) in log lines, error messages, tracebacks (also of unexpected crashes in any thread and exceptions in finalizers: Gitbit installs `sys.excepthook`, `threading.excepthook` and `sys.unraisablehook`), verification reports and the state file, even if git or a server echoes it back.
- **No terminal control from servers** — text from GitLab (error bodies, import errors, failed relations, titles in verification details) and from git (stderr, including `remote:` lines) has terminal control sequences (CSI colours/cursor moves, OSC titles and hyperlinks, DCS/APC/...) and control characters other than newline and tab removed before it reaches the console, the log file, the state file or a report; so are invisible Unicode format characters (bidi overrides as in "Trojan Source", zero-width characters) and U+2028/U+2029. An unterminated OSC/DCS string loses only its introducer, never the text after it. Every line the CLI prints (including pre-flight findings) goes through the same cleaning.
- **Secrets cannot be smuggled past the masking with escape codes** — registered tokens are masked before and after the control sequences are removed, and also when a server interleaves them with control sequences, control characters or format characters in any way (including an escape introducer that makes the terminal parser swallow one of the token's characters). The tested guarantee: for every registered secret, no run of `max(8, length / 2)` or more consecutive characters of it appears in cleaned output, and whenever something was masked the output shows `***` or ends with `[secret redacted]` (added when removing a sequence also removed every mask; a `***` the server sent itself does not count, and an ssh user name such as `ssh://git@host` is masked but is not treated as a secret). Shorter pieces of a secret that is not present in full can remain. The cleaning is linear-time on any input, and git stderr and GitLab import errors are cleaned whole, then cut to their first and last 32,768 characters (65,536 in all; characters, not bytes) for messages, and a GitLab API error body is cleaned whole, then cut to its first and last 250 characters; git failures are classified on the whole output.
- **No interactive prompts** — stdin is closed and `GIT_TERMINAL_PROMPT=0` / SSH `BatchMode` are always set, so a bad credential fails immediately instead of hanging.
- **Owner-only data** — every command sets the process umask to `077`, so everything Gitbit, git and git-lfs create — mirror objects and refs, export archives, verification reports, the state, log and lock files, temporary files — is `0600` (files) / `0700` (directories), whatever your shell's umask. Directories Gitbit creates (`~/.gitbit`, its `logs/`, `mirrors_dir`, `work_dir` and its `exports/`, `reports/`, `mirrors/`, and `.partial/` / `.wikis/` inside a mirrors directory) are made `0700` component by component. Directories Gitbit owns — everything inside `~/.gitbit` (including the default `mirrors_dir` and `work_dir`) and the `exports/`, `reports/`, `mirrors/`, `.partial/`, `.wikis/` subdirectories anywhere — are tightened (`chmod go-rwx`, through an `O_NOFOLLOW` descriptor after checking you own them) if an older version or a umask-`002` system left them open, and export archives already in `exports/` are made `0600`. Gitbit tightens its own subdirectories (`exports/`, `reports/`, `mirrors/`, `.partial/`, `.wikis/`) even inside a `work_dir` or `mirrors_dir` you configured, but never chmods a configured `mirrors_dir` or `work_dir` itself (outside `~/.gitbit`) — a shared one is refused instead.
- **No shared or foreign data directories** — a `mirrors_dir`, `work_dir` (outside `~/.gitbit`) or report directory that is group- or world-writable, or owned by another user, is refused (other users could change mirror contents that Gitbit then pushes). Fix it with `chmod go-w <dir>` or use a private directory. On **Debian and Ubuntu** the default umask is `002`, so a directory you create yourself (`mkdir /srv/mirrors`) is group-writable and refused: run `chmod g-w /srv/mirrors` once, or create it with umask `022` (`(umask 022 && mkdir -p /srv/mirrors)`, or `umask 022` in your shell profile). The existing directory Gitbit creates a new one in (e.g. `/srv` for `/srv/mirrors`) must be owned by you or root and must not be writable by others unless it has the sticky bit (like `/tmp`): without it, others could rename Gitbit's new directory away. Files (the state file, reports) are only written into a directory you own that others cannot write to — so `--report /tmp/r.json` is refused; use a directory of your own.
- **Trusted symlinks only, resolved once** — `mirrors_dir`, `work_dir`, `sync --mirrors-dir`, the directory of `verify --report`, and `~/.gitbit` (so a linked `$HOME`) are canonicalised once, when they are loaded, walking the path from `/`. A symlink on the way is followed only if it is owned by you or root **and** the directory containing it is not writable by others, or has the sticky bit (modelled on Linux's `fs.protected_symlinks`: in a sticky directory nobody else can replace your link). So `$HOME -> /data/home`, `/tmp -> /private/tmp` on macOS, or a mirrors disk mounted through a link of your own work; a link another user could have planted or replaced is refused. `..` is applied after following links, as the kernel does. From then on only the resolved path is used — for the checks, for git and for renames — so the checked path is the used path.
- **Never writes through a symlink** — below the resolved directories, a symlink at any path Gitbit creates or writes (the lock file, `state.json`, a report, an export archive or its `.part` file, `~/.gitbit/logs`, `exports/`, `reports/`, `mirrors/`, `.partial/`, `.wikis/`) is refused. Every path is opened component by component from `/`, each relative to its parent's file descriptor with `O_NOFOLLOW`, so a link anywhere in it — planted during the call, or swapped in after the path was resolved — is refused. An existing directory inside a directory others can write to without the sticky bit is refused when the path is resolved, as is a path Gitbit cannot examine (permission denied gives a one-line error). The state file and reports are written to a new `0600` temporary file in an opened, checked directory and renamed over the target; an export download creates `<archive>.part` with `O_EXCL|O_NOFOLLOW` and removes a stale one only if it is a regular file you own.
- **TLS always verified** — for both git and the GitLab API; use `ca_bundle` for internal CAs. `http.sslVerify=true` is forced for git and git-lfs, also for the exact remote URL and LFS server (a repository's or user's `http.sslVerify=false`, even one scoped to that server's URL, has no effect). As a final check before every git / git-lfs network operation over HTTPS, Gitbit asks git, in the operation's environment, for the effective settings of the exact URL (and of the LFS endpoints) and stops the repository before any request is sent if `http.sslVerify` is not `true`, if any config file sets an `http.*` setting outside a small allowlist (proxy, timeouts/retries/buffers/keep-alive, `http.version`, `http.userAgent`, and `http.followRedirects` only with this run's own value) — e.g. `http.sslCAInfo`, `sslCert`, `sslVersion`, `curloptResolve`, `extraHeader` or cookies; use `ca_bundle` for an internal CA — or if a `url.<base>.insteadOf` / `pushInsteadOf` rule would rewrite the URL (git-lfs applies those rules too), and a configured `ca_bundle` is used for every API request even when `REQUESTS_CA_BUNDLE`/`CURL_CA_BUNDLE` are set. `http://` URLs are rejected unless `allow_insecure_http` is set.
- **SSH host keys** — `StrictHostKeyChecking` defaults to `accept-new`; pin keys with `known_hosts_file` (implies `yes`). Gitbit's host-key options cannot be overridden by an inherited `GIT_SSH_COMMAND`.
- **Bounded waits** — a GitLab `Retry-After` (seconds or HTTP-date) is honoured up to 300 s; a server asking for longer fails the request instead of stalling the run.
- **Path safety** — repository names and project paths are matched in full (a trailing newline is not accepted), cannot contain path separators or start with `.`, so they can never escape `mirrors_dir` or collide with Gitbit's own `.partial/` (clone staging) and `.wikis/` (wiki mirrors) directories; names that differ only by case are rejected as duplicates. Export archives are never extracted to disk.
- **Fail-fast on permanent errors** — authentication failures (a refused credential: HTTP 401, `Authentication failed`), operations the server refuses with HTTP 403 (reported as `Permission denied by the server (HTTP 403)` with the server's own message when it sends one, e.g. `"You can't push code to an archived project."` for an archived destination — the token was accepted, so check the project's state and the token user's role rather than the token), refused pushes (protected branch, declined hook, hidden ref, missing LFS objects) and missing prerequisites are not retried.
- **Config hygiene** — `repos.json` and `migrate.json` are in `.gitignore` by default. Do not commit them to version control.

### Supply chain

- **Hash-locked dependencies** — `requirements/runtime.txt` (runtime) and `requirements/dev.txt` (runtime plus the `dev` extra) pin every package, including transitive ones, to one version with its SHA-256 hashes. `pip install --require-hashes -r ...` ([pip hash-checking mode](https://pip.pypa.io/en/stable/topics/secure-installs/)) refuses any download whose hash is not listed and any dependency that is not pinned in the file, so a replaced or tampered release on the index cannot be installed. For each pin the files list the hash of every file PyPI publishes for that version (the sdist and the wheels for all platforms and Python versions; pip-tools collects them with all wheel tags allowed), so the same file installs on Linux (x86_64, aarch64, musl) servers and on macOS.
- **One resolution, for Python 3.11** — the files are generated by `make lock` with [pip-tools](https://pip-tools.pypa.io/) 7.7.0 (`pip-compile --generate-hashes`) on Python 3.11, the oldest supported version; pip-compile resolves for the interpreter it runs on. They are tested on 3.11, 3.12 and 3.14. If a newer Python ever needs a package the 3.11 resolution does not include, `--require-hashes` makes pip fail instead of installing something unpinned. `make lock` keeps existing pins; `make lock LOCK_ARGS=--upgrade` (or `LOCK_ARGS="--upgrade-package <name>"`) updates them.
- **Bounded ranges** — every dependency in `pyproject.toml` is limited to below its next major version, so even an unlocked install (`pipx install`, `pip install .`) never picks up an incompatible major release. The build backend is bounded too: `setuptools>=77.0.3,<85` (77 added the PEP 639 `license = "MIT"` / `license-files` metadata; the locked version is 84.2.1). Those installs resolve the newest allowed versions without hash checks; use [Option B](#option-b--run-from-source) for a hash-verified install.
- **Release gate** — `make check` runs [bandit](https://bandit.readthedocs.io/) over `gitbit/` (each finding is fixed or justified inline with a `# nosec <ID>` limited to that check) and [pip-audit](https://pypi.org/project/pip-audit/) against both lock files (the runtime dependencies, and the dev tools that run on the release machine). pip-audit needs network access to pypi.org (it queries PyPI's vulnerability data); without it the gate fails with a message saying so.

### Known limitations

- **LFS over SSH remotes:** for an SSH remote, `git-lfs-authenticate` may send LFS traffic to an HTTPS host that cannot be known in advance. Gitbit forces `http.sslVerify=true` (generic and for the remote's own HTTPS endpoint), but a URL-scoped `http.<that host>.sslVerify=false` in your own git config would still apply to that unknown host.
- **git-lfs and redirects:** `git_follow_redirects` controls git only; git-lfs uses its own HTTP client.
- **LFS object-storage hosts:** for any remote (HTTPS or SSH), the LFS batch response may tell git-lfs to download or upload objects from other hosts (e.g. S3 or MinIO). Per-host git config for those hosts cannot be checked in advance; the generic `http.sslVerify=true` still applies, and the scoped credential helper keeps the Gitbit token away from them.
- **DNS rebinding:** the API client checks the addresses a redirect host resolves to before requests connects; an answer that changes between the two lookups is not detected. `allowed_redirect_hosts` is the primary control.
- **Directory checks are point-in-time:** Gitbit checks its data directories when it creates or opens them; it cannot stop the directory's owner (you, or root for an ancestor such as `/srv`) from changing them later. Directories Gitbit stores data in must be readable by you (they are opened to be checked); parent directories only need search (`x`) permission, e.g. a root-owned `0711` `/home` — Gitbit opens them search-only (`O_PATH` on Linux, `O_SEARCH` on macOS, which Python exposes from 3.12; with Python 3.11 on macOS such a parent gives a one-line error). Any other filesystem error while checking a path is reported as one `Error: Cannot use <path>: <reason>` line.
- **Credentials in URL text:** the redaction filter masks everything between `scheme://` and the last `@` before the first `/` or whitespace (a password containing a raw `/` or space cannot be recognised; tokens Gitbit reads itself are masked wherever they appear).

---

## Upgrading from 0.3.x

- **Rotate HTTPS tokens used with 0.3.x.** Older versions embedded the token in the clone URL. It was saved in each mirror's `.git/config`, and a failed push printed it into `~/.gitbit/logs/gitbit.log` and `~/.gitbit/state.json`. 0.5.0 replaces the stored URL with the clean URL on the next fetch, but you should rotate those tokens and delete old log files.
- **Pushes are now forced.** 0.3.x pushed without `+`, so a branch rewritten on the source was rejected and the destination silently kept the old history. 0.5.0 makes the destination identical to the source.
- **LFS problems are now errors.** `"lfs": true` without git-lfs installed, or a repository that tracks LFS files with `"lfs": false`, now fails the repository instead of reporting success with missing files.
- **Default `mirrors_dir` fixed.** When `mirrors_dir` was omitted, 0.3.x created mirrors in a literal `./~/.gitbit/mirrors` folder under the current directory. 0.5.0 uses your real home directory; existing repositories are cloned again there on the next run (no data is lost, the old folder can be deleted).
- **Git 2.31+ is required** (was 2.29).
- **Separate credentials:** `source_auth` / `dest_auth` are new; `auth` still works and applies to both.

### Upgrading to private, symlink-safe storage

- **Everything is owner-only now.** Mirrors, export archives and reports created by older versions keep their old permissions; tighten them once, e.g. `chmod -R go-rwx ~/.gitbit <your mirrors_dir> <your work_dir>`. Log files from 0.3.x are made `0600`, and `~/.gitbit` / `~/.gitbit/logs` `0700`, automatically; stored `last_error` values are redacted again when `state.json` is read and saved cleaned on the next run.
- **Shared data directories are refused; symlinks must be trusted.** A `mirrors_dir` or `work_dir` you configured outside `~/.gitbit` that is group/world-writable is refused — run `chmod go-w` on it. Directories inside `~/.gitbit` are tightened automatically. Paths through symlinks keep working when the links are yours (or root's) in directories others cannot write to; otherwise configure the real path.
- **Mirrors are no longer readable by other local accounts.** With umask `077` and a `0700` `~/.gitbit`, a setup where another account (gitweb, cgit, a backup user, a web server) reads Gitbit's mirrors directly stops working, and pointing `mirrors_dir` at a group-shared directory is refused. That is not supported: copy or sync the mirrors out to the other account's location as a separate step (e.g. `git clone --mirror` / `git fetch` from the Gitbit mirror, or `rsync`) and serve that copy.
- **New local layout.** Clones are staged in `<mirrors_dir>/.partial/<name>` (was `<name>.partial`) and migration wiki mirrors live in `<work_dir>/mirrors/.wikis/<project>` (was `<project>__wiki`). The first `migrate` that syncs a project's wiki moves its old `<project>__wiki` mirror into place — only if its `remote.origin.url` is that project's source wiki URL and no configured project has that name (ignoring case); otherwise, or if both locations exist, a warning is logged and nothing is moved. Until it is moved, `verify` runs `git fsck` on the old location (shown as `(wiki, legacy location)`). Leftover `<name>.partial` directories are reported with a warning and never deleted — remove them yourself unless a repository really has that name.
- **Duplicate names ignoring case** (`Repo` / `repo`) are now a config error, also for `sync-all`, `import-all` and `export-all`.

### Upgrading to the hardened network and auth defaults

- **git gets a minimal environment.** Only the variables listed under [Security](#security) reach git and git-lfs. No longer passed: `SSL_CERT_FILE`, `SSL_CERT_DIR`, `GIT_SSL_CAINFO`, `GIT_SSL_NO_VERIFY`, `GIT_CONFIG_GLOBAL`, `GIT_CONFIG_NOSYSTEM`, `GIT_TRACE*`, your own `GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_*`/`GIT_CONFIG_VALUE_*`, askpass helpers and any other token. To trust a corporate or internal CA, set `ca_bundle` in the auth block (or on the GitLab server in `migrate.json`) — that is the supported way.
- **`http://` remotes with token auth are rejected** unless `allow_insecure_http: true` is set; the token is never sent over `http://` either way.
- **git no longer follows HTTP redirects** by default; set `"git_follow_redirects": true` in `global` if your server or proxy redirects legitimately.
- **API redirects to other hosts need `allowed_redirect_hosts`** (e.g. object storage for export downloads).
- **SSH:** `GIT_SSH_COMMAND` must start with `ssh`; a `known_hosts_file` implies `StrictHostKeyChecking=yes`; `known_hosts_file` must live at a path of plain characters (no spaces — e.g. not under `Work Dir` — no `%`, `$`, quotes or backslashes); `private_key` may contain spaces but none of the other characters.
- **`.lfsconfig`:** repositories whose committed `.lfsconfig` sets keys outside the allowlist (see [Security](#security)) now fail until the file is fixed.
- **git config that changes TLS or URLs is refused:** `http.*` settings outside the allowlist (see [Security](#security); e.g. `http.sslCAInfo`, `sslCert`, `sslVersion`, `extraHeader`, `cookieFile`) in `~/.gitconfig`, the system config, a mirror's config or a conditionally included file, and `url.<base>.insteadOf` / `pushInsteadOf` rules that match a remote, now stop the repository. Use `ca_bundle` for an internal CA and put the real URL in the gitbit config.

### Upgrading to hardened input and output handling

- **Credentials in `source`/`dest` URLs are now a load error** for every command (`sync-all`, `import-all`, `export-all`, `status`, `validate`, `sync --source/--dest`), not only a `validate` finding. Move the token to an environment variable and set `token_env`. `ssh://git@host/...` and `git@host:path` keep working; a password in an SSH URL is refused.
- **`git://` and remote helpers are no longer allowed** — only `https`, `http`, `ssh` and (for local remotes) `file`. Use HTTPS or SSH instead of `git://`.
- **URLs starting with `-`, `<transport>::` URLs (`ext::`, `fd::`, ...), and URLs with control characters, tabs/newlines or leading/trailing whitespace are refused** (also for the GitLab server `url` in `migrate.json`).
- **A URL-scoped `http.<url>.followRedirects` in git config is ignored, and one Gitbit cannot override stops the repository**; use `git_follow_redirects` instead.
- **Server text is cleaned:** control characters and terminal escape sequences no longer appear in the console, log file, state file or reports.

---

## Exit Codes

| Code | Meaning |
| :--- | :--- |
| `0` | All repositories processed successfully |
| `1` | One or more repositories failed, invalid input was provided, pre-flight found a blocking error, or verification found a mismatch |
| `130` | A command that runs `git` (`sync`, `sync-all`, `import-all`, `export-all`, `preflight`, `migrate`, `verify`) was interrupted with `Ctrl-C` (SIGINT); results so far are saved, batch commands record the rest as `interrupted` |
| `143` | The same, interrupted with SIGTERM |
| `129` | The same, interrupted by a hangup (SIGHUP: the terminal or ssh session closed) |
| `131` | The same, interrupted with SIGQUIT |

Failed repositories are reported in the summary and do not interrupt processing of the rest of the batch.

---

## Contributing

Contributions are welcome. Please read [CONTRIBUTING.md](CONTRIBUTING.md) before opening a pull request.

Set up with the [editable install](#editable-install-development) (hash-locked `requirements/dev.txt`) and run `make check` before submitting: Black, isort, flake8, strict mypy, bandit, pip-audit (needs network access) and the test suite at 100% coverage. Dependency changes go into `pyproject.toml`, followed by `make lock` to regenerate `requirements/*.txt`.

---

## License

Released under the [MIT License](LICENSE).
