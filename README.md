<div align="center">

<img src="docs/images/logo.svg" alt="Gitbit logo" width="120" height="120">

# Gitbit

**Exact copies of your Git repositories, kept in sync. Safe moves between GitLab servers.**<br>
One small command-line tool for backups, mirrors and GitLab server moves.

[![Version](https://img.shields.io/badge/version-0.6.2-0f766e?style=flat-square)](#versions-and-upgrading)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)](pyproject.toml)
[![Git](https://img.shields.io/badge/Git-2.31%2B-F05032?style=flat-square&logo=git&logoColor=white)](#requirements)
[![Platforms](https://img.shields.io/badge/runs%20on-Linux%20%7C%20macOS-4C566A?style=flat-square)](#requirements)
[![License](https://img.shields.io/badge/license-MIT-2E8B57?style=flat-square)](LICENSE)

[Quick start](#quick-start) · [Documentation](#documentation) · [Screenshots](#screenshots) · [Report a problem](https://github.com/siyamsarker/gitbit/issues)

</div>

---

Gitbit does two jobs:

- **Mirroring.** You list your repositories in one JSON file. Gitbit makes each destination an exact copy of its source: every branch, tag and note, and Git LFS files when you turn LFS on. Run it by hand, or every hour from cron or systemd.
- **GitLab migration.** Gitbit moves whole projects between two self-hosted GitLab servers: code, issues, merge requests, wiki and more. It checks both servers before it starts, and proves afterwards that everything arrived.

![A real Gitbit run: three repositories are mirrored, and the safety net stops a fourth whose source was replaced by mistake, before anything is deleted](docs/images/sync-all.png)

> **Status:** the newest release is **0.6.2**. Mirroring and GitLab migration are tested end to end, including against real GitLab Community Edition servers. Gitbit is not on PyPI yet. The install commands below install the current `main` branch. New in 0.6.2: Ctrl-C ends a wait for the GitLab server, and `preflight` and `verify` trust only a private `work_dir` and journals from the same migration. New in 0.6.1: security fixes, and a `migrate` retry no longer removes changes made on the destination since Gitbit's import. New in 0.6.0: a safety net that stops a run from deleting most of a repository's branches and tags (override it with `--allow-deletions`), and disk-space checks for migrations.

**Contents:** [Why Gitbit](#why-gitbit) · [Principles](#principles) · [Use cases](#use-cases) · [How it works](#how-it-works) · [Features](#features) · [Screenshots](#screenshots) · [How it compares](#how-it-compares) · [Requirements](#requirements) · [Install](#install) · [Quick start](#quick-start) · [Documentation](#documentation) · [Versions and upgrading](#versions-and-upgrading) · [Security](#security) · [Contributing](#contributing) · [Licence and author](#licence-and-author)

---

## Why Gitbit

Copying one repository is easy: `git clone --mirror`, then `git push --mirror`. Copying fifty of them every hour, for months, without anyone watching, is not:

- A network hiccup at 3 a.m. leaves a copy half updated, and nobody notices.
- A token ends up in a clone URL, and from there in a log file.
- GitLab refuses some of its own internal refs on push, so a plain `push --mirror` fails.
- Someone empties or recreates a source repository, and the next run faithfully deletes every branch on the backup too.

Moving a GitLab server has its own traps. Exports only import into a GitLab that is at most two minor versions newer. Issues and comments go to the administrator who ran the import when an email address does not match. A project changed during the move is silently out of date. And at the end, nobody can say for sure that every commit, issue and merge request arrived.

Gitbit handles all of this for you. You write one config file, run one command, and get a clear answer: what worked, what failed and why. `--retry-failed` then runs only the failed ones again.

## Principles

- **Exact copies.** The destination ends up identical to the source: every branch, tag, note and other ref, and LFS files when you turn them on. (A ref is a name that points at a commit, such as a branch or a tag.)
- **Safe by default.** Gitbit stops before a mistake turns into a mass deletion, and refuses to overwrite a GitLab project that already holds data.
- **Honest results.** A failure is never reported as success. Every run ends with a summary, and with a non-zero exit code when anything failed.
- **Secrets stay secret.** Tokens come from environment variables only. They never appear in URLs, config files, logs or reports.
- **Nothing to install on your servers.** Gitbit runs on any Linux or macOS machine that can reach both sides. No database, no daemon, no agent.

## Use cases

- **Backup and disaster recovery.** Copy every repository to a second server every hour, so a lost server costs you an hour at most.
- **Moving to a new Git host.** Keep the new host in sync while teams switch over, then stop the old one.
- **Replacing a GitLab server.** Move all projects, with their issues, merge requests and wikis, to a new self-hosted GitLab, and verify the result.
- **A copy close to where it is needed.** Keep a copy that nobody pushes to in another network or data centre, for build machines or for a team that cannot reach the main server.

## How it works

**Mirroring.** Gitbit keeps a local mirror of each repository on the machine it runs on. Each run fetches what changed from the source, then pushes it to the destination.

```mermaid
flowchart LR
    S["Source<br/>(GitHub, GitLab, any Git server)"] -- "fetch: only what changed" --> M["Local mirror<br/>on the Gitbit machine"]
    M -- "push: exact copy" --> D["Destination<br/>(any Git server)"]
```

Before each fetch and each push, Gitbit checks what the step would delete. If it would delete more than half of a repository's refs (and at least 10 of them, or all of them), it stops that repository and tells you why. A first clone and `--dry-run` are not checked.

**GitLab migration.** Gitbit drives GitLab's own project export and import, and adds the checks GitLab leaves to you.

```mermaid
flowchart LR
    O["Old GitLab"] -- "1. export archive<br/>3. fetch refs" --> G["Gitbit machine<br/>(imported archive kept,<br/>see keep_exports)"]
    G -- "2. import archive<br/>4. push refs, then compare" --> N["New GitLab"]
```

`preflight` checks both servers and every project without changing anything. `migrate` exports, imports, syncs the repository and the wiki with git, verifies the result and checks that nobody changed the source in the meantime. `verify` compares both servers again, whenever you like. The two servers never need to reach each other: only the Gitbit machine talks to both.

## Features

| Feature | What you get |
| :--- | :--- |
| **Complete copies** | Every branch, tag, note and other ref, rewritten history and deleted branches included. Git LFS files too, when you turn LFS on. |
| **Many repositories at once** | One config file for all your repositories, processed in parallel (4 at a time by default, up to 32). |
| **Safety net** | A fetch or push that would delete more than half of a repository's refs (at least 10, or all of them) stops that repository first. A push also counts a branch or tag it would move to unrelated history, as when the source was deleted and created again. `--allow-deletions` lets a run through when you really mean it. |
| **Recovers on its own** | Network errors are retried. A wrong token, a protected branch or a full disk fails at once, with a clear message. |
| **Easy to check** | `status` shows the last result of every repository, `logs` filters the log by repository, level and time, and `--retry-failed` runs only what failed last time. |
| **Built for schedules** | Runs unattended from cron or a systemd timer. A second run never collides with one that is still going. |
| **Safe to stop** | `Ctrl-C` or a shutdown stops git cleanly, saves what finished, and prints the command to continue. |
| **GitLab migration** | `preflight`, `migrate` and `verify` move projects with issues, merge requests, wiki, LFS files, releases and more, and compare both servers ref by ref and count by count. |
| **Resumes after failures** | Gitbit records each finished step per project, so a retry skips an export or import that is already done and still valid. |
| **Secure by default** | Tokens only from environment variables, TLS certificates always checked, private file permissions, and server output cleaned before it reaches your screen or logs. |

## Screenshots

<img src="docs/images/help.png" alt="The gitbit help screen, listing the mirroring commands, the GitLab migration commands and the commands to inspect results" width="70%">

Every command at a glance: `gitbit --help`. Each command also has its own `--help`.

## How it compares

Gitbit does two narrow jobs well. Other good tools cover parts of them, or much more.

| Tool | What it does | How Gitbit relates |
| :--- | :--- | :--- |
| `git clone --mirror` and `git push --mirror` | Copy one repository by hand. | This is what Gitbit runs for you, for every repository, with retries, LFS, credentials kept out of URLs, the safety net, GitLab's internal refs left out, and one summary at the end. |
| [GitLab push mirroring](https://docs.gitlab.com/user/project/repository/mirror/push/) | Built into GitLab, in every tier. Each project pushes its branches, tags and commits to up to 10 other repositories. You set it up project by project. | Gitbit runs outside your servers, works between any Git hosts, copies every ref (notes too), and keeps all repositories in one file. GitLab's push mirror removes a deleted branch only if it was merged into the default branch. If GitLab is your source and you mirror a handful of projects, its built-in mirror is simpler and updates within minutes of each push. |
| [GitLab pull mirroring](https://docs.gitlab.com/user/project/repository/mirror/pull/) | GitLab pulls from another repository on a schedule. Premium and Ultimate only. | Gitbit gives you scheduled copies on GitLab Free and Community Edition too, in either direction. |
| [GitLab direct transfer](https://docs.gitlab.com/user/group/import/) | GitLab's recommended way to migrate groups and projects between instances. The new instance connects to the old one; an administrator must turn it on. | Gitbit uses GitLab's file export instead, so the two servers never need to reach each other. It adds checks before the move (versions, user mapping, what will not be copied), a resumable journal, a git sync of every ref, and a full comparison afterwards. Gitbit does not create groups. If your servers can reach each other and you also move groups, try direct transfer first. |
| [GitLab file export and import](https://docs.gitlab.com/user/project/settings/import_export/) | Export a project to a file and import it elsewhere, one project at a time, in the web interface or the API. | Gitbit automates exactly this, for many projects at once, with the checks around it. |
| [Congregate](https://gitlab.com/gitlab-org/professional-services-automation/tools/migration/congregate) | The open-source migration tool of GitLab's Professional Services team. Covers more sources and more data, such as CI/CD variables, container images and packages. | Congregate is broader and heavier. Gitbit is a small tool focused on GitLab-to-GitLab projects and on plain Git mirroring, which you run yourself. |

Choose Gitbit if you want exact, unattended copies of many repositories between any Git servers, or a careful, verified move of projects between two self-hosted GitLab servers.

## Requirements

- Linux or macOS
- Python 3.11 or newer. Debian 12 and Ubuntu 24.04 have it. On older systems such as Ubuntu 22.04 or RHEL 9, install a newer Python first and point pipx at it: `pipx install --python python3.11 ...`
- Git 2.31 or newer
- [git-lfs](https://git-lfs.com/), only for repositories or projects that use Git LFS
- For GitLab migration: an administrator token with the `api` scope on each GitLab server, and a new server at most two minor versions newer than the old one. The [migration guide](docs/gitlab-migration.md#what-the-servers-need) has the full list.

## Install

**With pipx** (the easy way). [pipx](https://pipx.pypa.io/) installs a command-line tool in its own private Python environment. Get it from your package manager (`sudo apt install pipx`, `brew install pipx`), run `pipx ensurepath` once, and open a new shell. Then:

```bash
pipx install git+https://github.com/siyamsarker/gitbit.git
gitbit --version
```

To update, run the same command with `--force`. To remove it: `pipx uninstall gitbit`.

**From source**, with exact, hash-checked dependency versions:

```bash
git clone https://github.com/siyamsarker/gitbit.git
cd gitbit
python3 -m venv .venv
. .venv/bin/activate
pip install --require-hashes -r requirements/runtime.txt
python -m gitbit --version
```

Installed this way, you run Gitbit as `python -m gitbit` from inside the clone, with the virtual environment active. To update, run `git pull && pip install --require-hashes -r requirements/runtime.txt` there.

## Quick start

### Mirror your repositories

1. Create `repos.json`:

   ```json
   {
     "repos": [
       {
         "name": "my-repo",
         "source": "git@github.com:your-org/my-repo.git",
         "dest": "git@backup.example.com:mirrors/my-repo.git"
       }
     ]
   }
   ```

   Without an `auth` block, Gitbit uses your SSH agent and default SSH keys. For HTTPS tokens, LFS and every other option, see [Configuration](docs/configuration.md).

2. Check the file. This makes no network connections:

   ```bash
   gitbit validate -c repos.json
   ```

3. Mirror, then see where things stand:

   ```bash
   gitbit sync-all -c repos.json
   gitbit status -c repos.json
   ```

> **The destination becomes an exact copy of the source.** Branches and tags that exist only on the destination are deleted, and rewritten branches are force-updated. Point `dest` at a repository that is meant to be a mirror.

The first run clones each source into a local mirror (by default in `~/.gitbit/mirrors`). Later runs only fetch what changed. To run it every hour, follow [Running on a schedule](docs/mirroring.md#running-on-a-schedule).

### Migrate GitLab projects

Write a `migrate.json` (see [Configuration](docs/configuration.md#migratejson)), put an administrator token for each server in the environment variables it names, then:

```bash
gitbit preflight -c migrate.json   # read-only checks; fix every [error]
gitbit migrate   -c migrate.json   # export, import, sync refs, verify
gitbit verify    -c migrate.json   # compare both servers again, any time
```

Freeze the old server (no pushes or edits) while `migrate` runs; it asks for confirmation before it changes anything. Start with a pilot of one or two projects. The [migration guide](docs/gitlab-migration.md) has the full runbook.

## Documentation

| Guide | What you find there | For whom |
| :--- | :--- | :--- |
| [Mirroring guide](docs/mirroring.md) | Every mirroring command and option, a typical day, running on a schedule, files, exit codes, common messages, upgrading from 0.6.1, 0.6.0, 0.5.0 and 0.3.x. | Everyone who mirrors repositories |
| [GitLab migration guide](docs/gitlab-migration.md) | What is migrated, what the servers need, user mapping, the runbook, retries and verification. | GitLab administrators |
| [Configuration](docs/configuration.md) | Every option in `repos.json` and `migrate.json`, with defaults and examples. | Everyone |
| [Security](docs/security.md) | How Gitbit protects your tokens and data, the safety net, and the known limits. | Operators, security reviewers |
| [Contributing](CONTRIBUTING.md) | Set up, run the checks, and send a change. | Developers |

## Versions and upgrading

The newest release is **0.6.2**. The install commands above install the current `main` branch. Coming from 0.6.1? Read [Upgrading from 0.6.1](docs/mirroring.md#upgrading-from-061): `preflight` and `verify` now refuse a shared `work_dir`, and a journal from another migration stops the run before anything changes. Coming from 0.6.0? Read [Upgrading from 0.6.0](docs/mirroring.md#upgrading-from-060): a `migrate` retry or an empty-looking destination is now refused in some cases 0.6.0 let through, a `ca_bundle` others could change is refused, and `requests-toolbelt` is no longer needed. Coming from 0.5.0? Read [Upgrading from 0.5.0](docs/mirroring.md#upgrading-from-050) first: among other things, the new safety net can stop a run that 0.5.0 let through, unknown config keys are refused, results are kept per folder, the default `timeout` is longer, and `migrate` deletes older export archives by default. Coming from 0.3.x? A few things changed on purpose (Python 3.11, no tokens in URLs, stricter checks): read [Upgrading from 0.3.x](docs/mirroring.md#upgrading-from-03x) before you update.

## Security

Please report security problems privately, as [Contributing](CONTRIBUTING.md#reporting-a-security-problem) explains. How Gitbit protects your data is described in [Security](docs/security.md).

## Contributing

Contributions are welcome. [CONTRIBUTING.md](CONTRIBUTING.md) shows how to set up, run the checks (`make check`) and send a change.

## Licence and author

Copyright (c) 2026 Siyam Sarker. Licensed under the [MIT License](LICENSE).

Author and maintainer: Siyam Sarker ([github.com/siyamsarker](https://github.com/siyamsarker)).

Gitbit works with GitLab, GitHub and other Git servers. It is not affiliated with or endorsed by GitLab Inc. or GitHub, Inc.
