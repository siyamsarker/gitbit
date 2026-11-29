# Gitbit

Gitbit keeps copies of your Git repositories in sync, and moves GitLab projects from one server to another.

## What Gitbit does

**Mirroring.** You list your repositories in a small JSON file. Gitbit copies each one from its source to its destination: every branch, tag, note and other ref, plus Git LFS files when you turn them on. (A ref is a name that points at a commit, such as a branch or tag.) The destination ends up identical to the source, rewritten history and deleted branches included. Gitbit works through many repositories in parallel, retries network hiccups, and is happy to run unattended from cron or systemd.

**GitLab migration.** Gitbit moves whole projects between two self-hosted GitLab servers: code, issues, merge requests, wiki and more. It uses GitLab's own export and import, checks both servers before it starts, and compares source and destination when it is done, so you know what arrived. The [migration guide](docs/gitlab-migration.md) walks you through it.

## What you need

- Linux or macOS
- Python 3.11 or newer
- Git 2.31 or newer
- [git-lfs](https://git-lfs.com/), only for repositories or projects that use Git LFS

## Install

Gitbit is not on PyPI. Install it from GitHub.

**With pipx** (the easy way). [pipx](https://pipx.pypa.io/) installs a command-line tool in its own private Python environment. Get pipx from your package manager (`sudo apt install pipx`, `brew install pipx`, ...), run `pipx ensurepath` once, and open a new shell. Then:

```bash
pipx install git+https://github.com/siyamsarker/gitbit.git
gitbit --version
```

To update later, run the same `pipx install` command with `--force`. To remove it: `pipx uninstall gitbit`.

**From source** (exact, hash-checked dependency versions):

```bash
git clone https://github.com/siyamsarker/gitbit.git
cd gitbit
python3 -m venv .venv
. .venv/bin/activate
pip install --require-hashes -r requirements/runtime.txt
python -m gitbit --version
```

Installed this way, you run Gitbit as `python -m gitbit` from inside the clone, with the virtual environment active. To update, run `git pull && pip install --require-hashes -r requirements/runtime.txt` there. pipx picks the newest allowed dependency versions instead and does not check hashes.

## Quick start: mirror a repository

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

   Without an `auth` block Gitbit uses your SSH agent and default SSH keys. For tokens, separate keys per side, LFS and every other option, see [Configuration](docs/configuration.md).

2. Check the file. This makes no network connections:

   ```bash
   gitbit validate -c repos.json
   ```

3. Mirror:

   ```bash
   gitbit sync-all -c repos.json
   ```

4. See where things stand:

   ```bash
   gitbit status -c repos.json
   ```

> **The destination becomes an exact copy of the source.** Branches and tags that exist only on the destination are deleted, and rewritten branches are force-updated. Point `dest` at a repository that is meant to be a mirror. If the destination protects a branch against force pushes, a rewritten branch fails that repository. Gitbit never changes branch protection.

> **A safety net for accidents.** If a fetch or push would delete more than half of a repository's branches, tags and other refs (at least 10 of them, or all of them), Gitbit stops that repository before anything is deleted. This catches a source that was emptied, recreated or mixed up in the config. If the deletions are what you want, run the command again with `--allow-deletions`. See [Protection against mass deletion](docs/security.md#protection-against-mass-deletion).

The first run clones the source into a local mirror (by default in `~/.gitbit/mirrors`). Later runs only fetch what changed, then push.

## Quick start: migrate GitLab projects

Write a `migrate.json` (see [Configuration](docs/configuration.md#migratejson)), put an administrator token for each server in the environment variables it names, then:

```bash
gitbit preflight -c migrate.json   # read-only checks; fix every [error]
gitbit migrate   -c migrate.json   # export, import, sync refs, verify
gitbit verify    -c migrate.json   # compare both servers again, any time
```

Run a pilot with one or two projects first. The [GitLab migration guide](docs/gitlab-migration.md) has the full runbook.

## Commands

| Command | What it does |
| :--- | :--- |
| `gitbit sync-all -c repos.json` | For each repository, fetch the source, then push to the destination. |
| `gitbit import-all -c repos.json` | Fetch sources into the local mirrors only. Pushes nothing. |
| `gitbit export-all -c repos.json` | Push the local mirrors to their destinations only. Run `import-all` first. |
| `gitbit sync --source URL --dest URL` | Mirror one repository without a config file. |
| `gitbit validate -c repos.json` | Check the config file, token variables and SSH key paths. No network. |
| `gitbit status -c repos.json` | Show each local mirror, its size, and the last run's result. No network. |
| `gitbit logs` | Show and filter Gitbit's log. |
| `gitbit preflight -c migrate.json` | Read-only checks before a GitLab migration. |
| `gitbit migrate -c migrate.json` | Migrate GitLab projects. |
| `gitbit verify -c migrate.json` | Compare migrated projects on both servers. Read-only. |

Every command has `-h` / `--help`.

**Options for `sync-all`, `import-all` and `export-all`:**

| Option | What it does |
| :--- | :--- |
| `-c`, `--config FILE` | The config file. Required. |
| `--only NAME` | Process only this repository. Repeat it for more. |
| `--exclude NAME` | Skip this repository. Repeat it for more. |
| `--retry-failed` | Run only the repositories that failed or were interrupted last time. |
| `--fail-fast` | Start no new repository after the first failure. |
| `--parallel N` | How many repositories run at once. Overrides the config. |
| `--timeout SECONDS` | Time limit for each git command. Overrides the config. |
| `--dry-run` | Print each git command instead of running it. Nothing is saved to `state.json`. |
| `--allow-deletions` | Let this run delete branches and tags even when the safety net would stop it. |
| `--verbose` | Log more detail, including every git command and retry. |

`--only`, `--exclude` and `--retry-failed` cannot be combined.

**Options for `sync`:** it uses your SSH agent or default credentials; for tokens, use a config file.

| Option | What it does |
| :--- | :--- |
| `--source URL`, `--dest URL` | Where to copy from and to. Required. |
| `--name NAME` | Name of the local mirror folder. Default `adhoc`. |
| `--lfs` | Also copy Git LFS files. |
| `--mirrors-dir PATH` | Where the local mirror lives. Default `~/.gitbit/mirrors`. |
| `--git-follow-redirects` | Let git follow HTTP redirects. |
| `--timeout SECONDS` | Time limit for each git command. Default 300. |
| `--dry-run`, `--allow-deletions`, `--verbose` | As above. |

**Options for `logs`:**

| Option | What it does |
| :--- | :--- |
| `-n`, `--tail N` | Show the last N entries. Default 100; `0` shows all. |
| `--level LEVEL` | Show this level and higher: `DEBUG`, `INFO`, `WARNING` or `ERROR`. |
| `--command NAME` | Only entries from `sync-all`, `import-all`, `export-all`, `sync`, `validate` or `status`. |
| `--repo NAME` | Only entries about this repository. |
| `--since WHEN` | Only entries from `30m`, `2h` or `7d` ago, or from a date such as `2026-05-08` or `2026-05-08T10:30:00`. |
| `-f`, `--follow` | Keep printing new entries until you press `Ctrl-C`. |

Migration entries are in the log too. Find a project's with `--repo group__app`: its `source_path` with `/` replaced by `__`.

A typical day:

```bash
gitbit status -c repos.json                  # anything failed?
gitbit logs --level ERROR --since 24h        # what went wrong
gitbit sync-all -c repos.json --retry-failed # try those again
```

A log line looks like this:

```text
2026-11-26T18:02:45 INFO     sync-all     [my-repo] Pushing mirror to git@backup.example.com:mirrors/my-repo.git
```

## Running on a schedule

Run Gitbit as a dedicated user, here `gitbit`. Set it up once (pipx must be installed, for example with `sudo apt install pipx` on Debian or Ubuntu):

```bash
sudo useradd --system --create-home gitbit
sudo -u gitbit -H pipx install git+https://github.com/siyamsarker/gitbit.git
sudo install -d -m 700 -o gitbit /etc/gitbit
sudo install -m 600 -o gitbit /dev/null /etc/gitbit/tokens.env
sudo install -m 600 -o gitbit repos.json /etc/gitbit/repos.json
```

Then edit the tokens file with `sudoedit /etc/gitbit/tokens.env`. Write plain `NAME=value` lines (no quotes, spaces or `export`), so cron and systemd read the file the same way:

```text
OLD_GITLAB_TOKEN=glpat-...
NEW_GITLAB_TOKEN=glpat-...
```

If your repositories use SSH, give the `gitbit` user its key (for example `/home/gitbit/.ssh/id_ed25519`, mode `0600`, owned by `gitbit`). Then check everything as that user:

```bash
sudo -u gitbit sh -c 'set -a && . /etc/gitbit/tokens.env && set +a && /home/gitbit/.local/bin/gitbit validate -c /etc/gitbit/repos.json'
```

Gitbit keeps its state, logs and default mirrors in `~/.gitbit` of the user it runs as. `sync-all` exits with a non-zero code when any repository fails, so your scheduler can report it. If a run is still going when the next one starts, the new one stops at once with `Another gitbit run is using <dir>` and exits with code 1; the running one carries on. (The lock is per mirrors directory.)

**cron** (in the `gitbit` user's crontab: `sudo crontab -u gitbit -e`). `set -a` exports the variables the file sets, so Gitbit can see them. cron has a short `PATH`, so use the full path to `gitbit` (with the setup above it is `/home/gitbit/.local/bin/gitbit`):

```text
0 * * * * set -a && . /etc/gitbit/tokens.env && set +a && /home/gitbit/.local/bin/gitbit sync-all -c /etc/gitbit/repos.json
```

**systemd.** A service that runs once, and a timer that starts it every hour:

```ini
# /etc/systemd/system/gitbit-sync.service
[Unit]
Description=Gitbit mirror sync
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=gitbit
EnvironmentFile=/etc/gitbit/tokens.env
ExecStart=/home/gitbit/.local/bin/gitbit sync-all -c /etc/gitbit/repos.json
```

```ini
# /etc/systemd/system/gitbit-sync.timer
[Unit]
Description=Run Gitbit mirror sync every hour

[Timer]
OnCalendar=hourly
Persistent=true

[Install]
WantedBy=timers.target
```

Enable it with `sudo systemctl daemon-reload && sudo systemctl enable --now gitbit-sync.timer`. `Persistent=true` makes up for a run missed while the machine was off. Read the output with `journalctl -u gitbit-sync`, or with `sudo -u gitbit /home/gitbit/.local/bin/gitbit logs`.

## Where Gitbit keeps its files

By default everything lives in `~/.gitbit` of the user running Gitbit. Everything Gitbit writes is readable by that user only.

| Path | What it is |
| :--- | :--- |
| `~/.gitbit/state.json` | The last result for each repository and project, written by `sync-all`, `import-all`, `export-all` and `migrate`. Each result is saved as soon as that repository or project finishes, so a crash keeps the finished ones. `status` and `--retry-failed` read it. Each entry's status is `success`, `failed` or `interrupted`. |
| `~/.gitbit/state.lock` | Lets several runs save to `state.json` at the same time without losing each other's results. |
| `~/.gitbit/logs/gitbit.log` | The log. It rotates at 5 MB and keeps 5 older files. |
| `~/.gitbit/mirrors/` | The default `mirrors_dir`: one bare mirror per repository, named after it. A bare mirror is a copy of the full history, without checked-out files. |
| `~/.gitbit/migration/` | The default `work_dir` for migrations: export archives, reports, journals and mirrors. |
| `<mirrors_dir>/.gitbit.lock` | The lock that stops two runs from using the same mirrors at once. `migrate` locks `<work_dir>/.gitbit.lock`. |

## Exit codes

| Code | Meaning |
| :--- | :--- |
| `0` | Everything worked. |
| `1` | Something failed: a repository or project, an error in the config file, a pre-flight error, a verification mismatch, or another run holding the lock. One failed repository does not stop the others unless you use `--fail-fast`. |
| `2` | The command line was wrong: an unknown option, a missing required option or a bad value. |
| `130` | Interrupted with `Ctrl-C` (SIGINT). |
| `143` | Interrupted with SIGTERM. |
| `129` | Interrupted by a hangup (SIGHUP), for example a closed terminal or ssh session. |
| `131` | Interrupted with SIGQUIT. |

The interrupt codes apply to the commands that run git: `sync`, `sync-all`, `import-all`, `export-all`, `preflight`, `migrate` and `verify`. Gitbit stops its git processes, saves what finished, and prints the command to resume with. Batch commands and `migrate` record the unfinished ones as `interrupted`; `verify` writes its report for the projects it checked.

## Upgrading from 0.3.x

- **Install Python 3.11+ and git 2.31+.** If you run from source, install from `requirements/runtime.txt` as shown above; the old top-level `requirements.txt` is gone.
- **Rotate the HTTPS tokens you used with 0.3.x** and delete old log files (`~/.gitbit/logs/gitbit.log*`). 0.3.x put the token in the clone URL, so it could end up in mirror config, logs and `state.json`.
- **Move tokens out of URLs.** An `https://` URL with a token or user name in it is now a config error. Put the token in an environment variable and set `token_env`. Replace `git://` URLs with `https://` or SSH.
- **Turn on LFS where you use it.** A repository that tracks LFS files now fails unless it has `"lfs": true` and git-lfs is installed.
- **Expect forced pushes.** The destination now always matches the source. A protected branch that refuses a forced update is reported as a failure.
- **Delete the stray mirrors folder.** If you left out `mirrors_dir`, 0.3.x created a folder literally named `~` in the current directory (`./~/.gitbit/mirrors`). Gitbit now uses your real home and clones again there.
- **Tighten old files once:** `chmod -R go-rwx ~/.gitbit` (and your own `mirrors_dir` or `work_dir`, if you set one). A `mirrors_dir` or `work_dir` outside `~/.gitbit` that others can write to is now refused; fix it with `chmod go-w <dir>`. Other local accounts can no longer read the mirrors directly.
- **Internal CA or redirects:** set `ca_bundle` (Gitbit no longer passes `SSL_CERT_FILE` or `GIT_SSL_CAINFO` from your shell to git), and set `"git_follow_redirects": true` if your server redirects on purpose. Git settings that weaken TLS or rewrite URLs (`http.sslCAInfo`, `url.<base>.insteadOf`, ...) now stop an HTTPS repository. See [Security](docs/security.md).
- **Remove unknown keys from your config.** A key Gitbit does not know is now an error (`unknown setting`), for example a misspelled `dest_auth` or the old `submodules`. The old `verbose` key is still accepted.
- **A few checks are stricter:** names that differ only in case, `known_hosts_file` path characters, a committed `.lfsconfig`, and `GIT_SSH_COMMAND`. Run `gitbit validate` after upgrading; it catches the first two.

## Documentation

- [GitLab migration guide](docs/gitlab-migration.md): step by step from preflight to verify.
- [Configuration](docs/configuration.md): every option in `repos.json` and `migrate.json`.
- [Security](docs/security.md): how Gitbit protects your tokens and data.
- [Contributing](CONTRIBUTING.md): set up, test and send a change.

## License

MIT. See [LICENSE](LICENSE).
