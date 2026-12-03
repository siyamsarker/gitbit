# Mirroring guide

Everything you need to keep copies of your repositories in sync, day after day: the commands, running on a schedule, and what to do when something fails.

**Audience:** Everyone who mirrors repositories · **Back to:** [README](../README.md) · [All guides](../README.md#documentation)

---

## What a run does

`gitbit sync-all -c repos.json` handles each repository in the config file, several at once:

1. **Fetch.** The first time, Gitbit clones the source into a local mirror (by default `~/.gitbit/mirrors/<name>`). After that it only fetches what changed. With `"lfs": true`, it also downloads the LFS files.
2. **Push.** Gitbit pushes the mirror to the destination, LFS files first. Afterwards the destination has exactly the same branches, tags, notes and other refs as the source. GitLab's internal refs (`exclude_refs`) are left out.
3. **Summary.** At the end, one line per repository: `[OK]` or `[FAIL]` with the reason. The result is saved, so `status` and `--retry-failed` can use it.

If the fetch fails, Gitbit does not push that repository. One failed repository does not stop the others, unless you use `--fail-fast`.

**The destination becomes an exact copy of the source.** Branches and tags that exist only on the destination are deleted, and rewritten branches are force-updated. If the destination protects a branch against force pushes, a rewritten branch fails that repository. Gitbit never changes branch protection.

**The safety net.** If a fetch or push would delete more than half of a repository's branches, tags and other refs (at least 10 of them, or all of them), Gitbit stops that repository before anything is deleted. This catches a source that was emptied, or replaced by another repository with far fewer branches and tags. Before a push, a branch or tag that would move to unrelated history (no commit in common with what the destination has now) counts as well, so a source that was deleted and created again is stopped too. So does a branch or tag whose current commit on the destination is not in the local mirror, for example after someone pushed to the destination directly. A rebase, or an amended commit that has an earlier commit below it, keeps history in common and goes through as usual. Rewriting a branch's only commit does not. If the changes are what you want, run the same command again with `--allow-deletions`. The details and limits are in [Security](security.md#protection-against-mass-deletion).

## Commands

| Command | What it does |
| :--- | :--- |
| `gitbit sync-all -c repos.json` | For each repository, fetch the source, then push to the destination. |
| `gitbit import-all -c repos.json` | Fetch the sources into the local mirrors only. Pushes nothing. |
| `gitbit export-all -c repos.json` | Push the local mirrors to their destinations only. Run `import-all` first. |
| `gitbit sync --source URL --dest URL` | Mirror one repository without a config file. |
| `gitbit validate -c repos.json` | Check the config file, token variables and SSH key paths. No network. |
| `gitbit status -c repos.json` | Show each local mirror, its size, and the last run's result. No network. |
| `gitbit logs` | Show and filter Gitbit's log. |

Every command has `-h` / `--help`.

**Options for `sync-all`, `import-all` and `export-all`:**

| Option | What it does |
| :--- | :--- |
| `-c`, `--config FILE` | The config file. Required. |
| `--only NAME` | Process only this repository. Repeat it for more. |
| `--exclude NAME` | Skip this repository. Repeat it for more. |
| `--retry-failed` | Run only the repositories that failed or were interrupted last time. |
| `--fail-fast` | Start no new repository after the first failure. |
| `--parallel N` | How many repositories run at once, 1 to 32. Overrides `parallel` in the config (default 4). |
| `--timeout SECONDS` | Time limit for each git command, at least 10. Overrides the config. |
| `--dry-run` | Print each git command instead of running it. No result is saved. The safety net does not run, so a dry run cannot warn you about mass deletions. |
| `--allow-deletions` | Let this run delete or overwrite branches and tags even when the safety net would stop it. |
| `--verbose` | Log more detail, including every git command and retry. |

`--only`, `--exclude` and `--retry-failed` cannot be combined.

**Options for `sync`.** `sync` takes no `auth` settings: it uses your SSH agent and default SSH keys. For a token, add the repository to a config file and use `sync-all --only NAME`.

| Option | What it does |
| :--- | :--- |
| `--source URL`, `--dest URL` | Where to copy from and to. Required. |
| `--name NAME` | Name of the local mirror folder, `<mirrors-dir>/<name>`. Default `adhoc`. |
| `--lfs` | Also copy Git LFS files. |
| `--mirrors-dir PATH` | Where the local mirror lives. Default `~/.gitbit/mirrors`. |
| `--git-follow-redirects` | Let git follow HTTP redirects. |
| `--timeout SECONDS` | Time limit for each git command, at least 10. Default 3600. |
| `--dry-run`, `--allow-deletions`, `--verbose` | As above. |

**Options for `logs`:**

| Option | What it does |
| :--- | :--- |
| `-n`, `--tail N` | Show the last N entries. Default 100; `0` shows all. |
| `--level LEVEL` | Show this level and higher: `DEBUG`, `INFO`, `WARNING` or `ERROR`. |
| `--command NAME` | Only entries from `sync-all`, `import-all`, `export-all`, `sync`, `validate`, `status`, `preflight`, `migrate` or `verify`. |
| `--repo NAME` | Only entries about this repository. |
| `--since WHEN` | Only entries from `30m`, `2h` or `7d` ago, or from a date such as `2026-05-08` or `2026-05-08T10:30:00`. |
| `-f`, `--follow` | Keep printing new entries until you press `Ctrl-C`. |

Migration entries are in the log too: use `--command migrate` (or `preflight`, `verify`), and find a project's entries with `--repo group__app`: its `source_path` with `/` replaced by `__`.

An entry can take several lines, for example when it quotes a message from git or a server. Gitbit indents every line after the first, so text from a server can never look like an entry of its own, and `logs` shows those lines with their entry. The filters look at the entry's first line.

## A typical day

```bash
gitbit status -c repos.json                  # anything failed?
gitbit logs --level ERROR --since 24h        # what went wrong
gitbit sync-all -c repos.json --retry-failed # try those again
```

A log line looks like this:

```text
2026-11-26T18:02:45 INFO     sync-all     [my-repo] Pushing mirror to git@backup.example.com:mirrors/my-repo.git
```

**Removing or renaming a repository.** Removing a repository from `repos.json` stops mirroring it. Its local mirror stays in `mirrors_dir` until you delete it, and nothing changes on the destination. Changing its `name` makes Gitbit clone it again under the new name.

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
| `<mirrors_dir>/.gitbit-state.json` | The last result for each repository, written by `sync-all`, `import-all` and `export-all`. Each result is saved as soon as that repository finishes, so a crash keeps the finished ones. `status` and `--retry-failed` read it. Each entry's status is `success`, `failed` or `interrupted`. Config files with different `mirrors_dir` folders keep separate results, even for repositories with the same name. Config files that share a `mirrors_dir` share its mirrors and its results. |
| `<work_dir>/.gitbit-state.json` | The same for `migrate`: the last result for each project. `migrate --retry-failed` reads it. |
| `~/.gitbit/logs/gitbit.log` | The log. It rotates at 5 MB and keeps 5 older files. |
| `~/.gitbit/mirrors/` | The default `mirrors_dir`: one bare mirror per repository, named after it. A bare mirror is a copy of the full history, without checked-out files. |
| `~/.gitbit/migration/` | The default `work_dir` for migrations: export archives, reports, journals and mirrors. |
| `<mirrors_dir>/.gitbit.lock` | The lock that stops two runs from using the same mirrors (and the same results file) at once. `migrate` locks `<work_dir>/.gitbit.lock`. |

## Exit codes

| Code | Meaning |
| :--- | :--- |
| `0` | Everything worked. |
| `1` | Something failed: a repository or project, an error in the config file, a pre-flight error, a verification mismatch, or another run holding the lock. Also some command-line problems: a filter that names an unknown repository or combines `--only`, `--exclude` and `--retry-failed`, or a `--since` value that cannot be read. |
| `2` | The command line was wrong: an unknown option, a missing required option or a bad value, such as `--parallel 0` or a `--timeout` below 10. |
| `129` | Interrupted by a hangup (SIGHUP), for example a closed terminal or ssh session. |
| `130` | Interrupted with `Ctrl-C` (SIGINT). |
| `131` | Interrupted with SIGQUIT. |
| `143` | Interrupted with SIGTERM. |

The interrupt codes apply to the commands that run git: `sync`, `sync-all`, `import-all`, `export-all`, `preflight`, `migrate` and `verify`. Gitbit stops its git processes, ends any wait before a GitLab API request is tried again (that request is not tried again, and no further page of a list is read), saves what finished, and prints the command to resume with. Batch commands and `migrate` record the unfinished ones as `interrupted`; `verify` writes its report for the projects it checked.

## Common messages and what to do

| Message | What to do |
| :--- | :--- |
| `refusing to fetch from ...` or `refusing to push to ...`, `it would delete N of ... refs`, `replace N with unrelated history` or `overwrite N whose destination commit is missing from the local mirror` | The safety net stopped the repository. Check that the source is the right repository and was not emptied or created again. `overwrite` means the destination has commits Gitbit never fetched, usually from a direct push to the destination: those commits would be lost. If the changes are intended, run the same command again with `--allow-deletions`. |
| `unknown setting` | A key in the config file is misspelled or no longer exists. The message names its place in the file, such as `repos.0.dest_auht`. |
| `Environment variable '...' is not set or empty` | Set the token variable named by `token_env` in the shell, env file or service that runs Gitbit. |
| `Authentication failed` | The token or SSH key is wrong, expired or has no access to that repository. |
| `Permission denied by the server (HTTP 403)` | The token works, but the server refused, for example for an archived project or a token without write access. |
| `Remote rejected the push` | The destination refused an update, often a protected branch that does not allow force pushes. |
| `Remote repository not found` | The URL is wrong, or the token or key cannot see that repository. |
| `SSL certificate problem` (from git) | The server's certificate is signed by a private CA. Set `ca_bundle` in the `auth` block. |
| `repository tracks files with Git LFS but lfs=false` | Set `"lfs": true` for that repository and install git-lfs. Nothing was pushed: `export-all` stops such a repository too. |
| `Refusing to use ...: it is group/world-writable` | Others can write to the folder. Run the `chmod go-w` command the message shows, or use a private folder. |
| `... exists but is not a gitbit mirror (not a bare git repository)` | The repository's folder in `mirrors_dir` holds something else, such as an empty folder or a normal checkout. Move it away, then run again: Gitbit clones a fresh mirror. |
| `Local mirror not found at ...; run import-all first` | `export-all` has nothing to push yet. Run `import-all` or `sync-all` first. |
| `Another gitbit run is using ...` | A run with the same mirrors directory is still going. Wait for it to finish. |
| `Insufficient disk space at ...` | Gitbit needs at least 1 GB free before it clones a new mirror. Free some space or move `mirrors_dir`. Gitbit shows sizes in decimal units: 1 MB is 1,000,000 bytes and 1 GB is 1,000,000,000 bytes. |
| `No space left on device on this machine` | The disk holding the mirrors is full. Free some space, then run `--retry-failed`. |

## Upgrading from 0.6.1

These changes came in 0.6.2. They apply when you move from 0.6.1 to 0.6.2:

- **`preflight` and `verify` refuse a shared `work_dir`.** Like `migrate`, they now stop with `Refusing to use ...` and exit code 1 when an existing `work_dir` belongs to someone else or your group or everyone can write to it. A `work_dir` inside `~/.gitbit` is tightened instead. Fix it with `chmod go-w <folder>`, or use a private folder. Neither command creates a missing `work_dir` for this check. See [Retrying](gitlab-migration.md#retrying).
- **A journal from another migration stops `preflight`, and so the whole `migrate` run.** If a project's journal names other paths or server URLs than the config, `preflight` now reports an error that says what differs, and `migrate` stops before anything is changed. 0.6.1 let `preflight` pass and then failed that project. Move the journal file away, or leave the project out with `--exclude PATH`.
- **Ctrl-C ends a wait for the GitLab server.** When a server asks Gitbit to wait and retry (for example HTTP 429 with `Retry-After`), `migrate`, `preflight` and `verify` now stop at once on Ctrl-C or SIGTERM instead of waiting out the delay. That request is not tried again, and no further page of a list is read. See [Interrupting a migration](gitlab-migration.md#interrupting-a-migration).

## Upgrading from 0.6.0

These changes came in 0.6.1. They apply when you move from 0.6.0 to 0.6.1:

- **A `migrate` retry no longer removes changes made on the destination.** When a project failed after its import and someone then pushed branches or tags to the destination, the retry used to delete or reset them during the git sync. If the source had changed too, the retry exported and imported the project again, which replaced everything done on the destination since the import. It now stops before either, with `changed on the destination since gitbit's import`, and names the `--force-overwrite` command. Before a new export, a deleted branch or tag counts too. Only branches, tags and other refs are compared, not issues or merge requests. Sometimes the journal has no record to compare with: for example when 0.6.0 wrote it, when only a later run saw Gitbit's import finish, or when the destination could not be listed right after the import. If the source is unchanged, `preflight` warns, and the git sync keeps the safety net on. If the safety net then stops it, the message says `stopped by the deletion guard` and names the `--force-overwrite` command; `migrate` has no `--allow-deletions`. If the source changed, the retry no longer exports and imports again: it stops with `is gitbit's own import, and the source changed since` and names the `--force-overwrite` command, and `preflight` reports it as an error. See [Retrying](gitlab-migration.md#retrying).
- **`migrate` no longer replaces a project that appears during the export.** A new project is now imported without GitLab's overwrite option, so GitLab refuses the import if someone created a project at that path meanwhile. A project Gitbit was allowed to replace is looked up again right before the upload. Either way the project fails with a message that says what changed, and nothing is imported.
- **A `ca_bundle` others could change is refused,** in `repos.json` and `migrate.json`, with the same rules as `known_hosts_file`: the file and every folder above it must be owned by you or root and not writable by others (sticky folders such as `/tmp` are fine). If yours is in a shared folder, move it, or run `chmod go-w` on the file or folder. `gitbit validate -c repos.json` reports it. See [Security](security.md).
- **`--verbose` no longer logs the HTTP libraries' request lines.** With 0.6.0, `migrate --verbose` wrote each request's full address to the screen and to `~/.gitbit/logs/gitbit.log`, including a signed object-storage download address. If you used `--verbose` for a migration whose downloads go to object storage, delete those old log entries (`~/.gitbit/logs/gitbit.log*`). Gitbit's own debug lines are still shown.
- **Log entries with several lines are indented, and `gitbit logs` shows all their lines.** Every line of an entry after the first is now indented, so a message from a server cannot pass for an entry of its own, and `logs` prints those lines with their entry instead of leaving them out. `--tail` still counts entries.
- **An empty project you created first must be visibly empty.** If GitLab answers its issue or merge request list with "not found", `preflight` and `migrate` now treat the project as holding data and name the `--force-overwrite` command, instead of overwriting it. The same applies to a project with tags or wiki pages but no branches, and to one whose repository or wiki cannot be read: 0.6.0 overwrote them.
- **Destination paths that differ only in case are refused.** `migrate.json` with `dest_path` values such as `group/App` and `group/app` now fails with `Duplicate project target path`. GitLab treats them as one project.
- **Export archives with tar entries GitLab never writes are refused.** The archive check now stops a project whose export has sparse files, a file name or other tar metadata over 64 KiB, more than 8 such metadata entries in a row, or a global pax header. Such entries could make Gitbit hold a large part of the file in memory. The message is `Export archive ... is not a GitLab export (...)`. Exports made by GitLab are not affected.
- **`requests-toolbelt` is no longer needed.** Gitbit now builds the import upload itself. If you install from `requirements/runtime.txt`, the package is simply no longer installed; you can remove it from an existing environment with `pip uninstall requests-toolbelt` if nothing else uses it.

## Upgrading from 0.5.0

These changes came in 0.6.0. They apply when you move from 0.5.0 to 0.6.0.

Mirroring:

- **A safety net stops mass deletions.** A fetch or push that would delete more than half of a repository's refs (at least 10 of them, or all of them) now stops that repository. Refs a push would move to unrelated history, or whose destination commit is not in the local mirror, now count as deletions toward that rule. If the change is intended, run the same command again with `--allow-deletions`. See [Protection against mass deletion](security.md#protection-against-mass-deletion).
- **Unknown config keys are refused.** A misspelled or old key in `repos.json` or `migrate.json` stops the command with `unknown setting` and the key's place in the file. Fix or remove the key; `gitbit validate -c repos.json` and `gitbit preflight -c migrate.json` find them.
- **Results are now kept per folder.** `sync-all`, `import-all` and `export-all` save their results in `<mirrors_dir>/.gitbit-state.json`, and `migrate` in `<work_dir>/.gitbit-state.json`. The old `~/.gitbit/state.json` is no longer read or moved. So `status` and `--retry-failed` know only the results of runs made after the upgrade. You can delete `~/.gitbit/state.json` and `~/.gitbit/state.lock`.
- **Each result is saved as soon as that repository or project finishes**, so a crash loses only the ones still running.
- **A dry run saves no results.** `--dry-run` no longer changes what `status` and `--retry-failed` see.
- **The default `timeout` is now 3600 seconds** (it was 300), the same as for `migrate`. It applies to `sync-all`, `import-all`, `export-all` and `sync`. A config file that sets `timeout` keeps its own value.
- **`--parallel` and `--timeout` are checked like the config values.** `--parallel` must be 1 to 32 for the mirroring commands and 1 to 8 for `migrate` and `preflight`; `--timeout` must be at least 10. Other values are a usage error (exit code 2).
- **A git command that times out is tried again only if it was the first try,** and a full disk on your machine (`No space left on device`) is not retried at all. Free space, then run `--retry-failed`.
- **A folder in `mirrors_dir` that is not a Gitbit mirror is refused** (`exists but is not a gitbit mirror`). Move it away and run again; Gitbit clones a fresh mirror.
- **git ignores repository variables from your shell.** `GIT_DIR`, `GIT_WORK_TREE` and the other variables that point git at a repository are not passed to the git commands Gitbit runs in a mirror.
- **`export-all` refuses a mirror that tracks LFS files while `lfs` is false,** as `import-all` already did. Set `"lfs": true` for that repository.
- **`gitbit logs --command` also accepts `preflight`, `migrate` and `verify`.**
- **Sizes are shown in decimal units,** in `status` and in the messages: 1 MB is 1,000,000 bytes and 1 GB is 1,000,000,000 bytes. The 1 GB of free space needed before a clone is now exactly 1,000,000,000 bytes.

GitLab migration:

- **`migrate` now deletes older export archives.** The new `keep_exports` setting defaults to `"last"`: once a project has migrated successfully, Gitbit keeps only the archive it imported and deletes the project's other archives in `<work_dir>/exports`. To keep every archive as before, set `"keep_exports": "all"` in the `global` section of `migrate.json`. See [Export archives](gitlab-migration.md#export-archives).
- **New disk checks.** Before each export download, Gitbit checks that there is room for the archive, and before the git sync clones a mirror, that there is room for the project. A project that does not fit fails with `Insufficient disk space at ...` before anything is written. The archive check no longer uses the system temp folder.
- **`preflight` checks several projects at once** (`parallel`, or the new `--parallel N`) and logs a line as each project finishes. `migrate --parallel N` sets this for its pre-flight too.
- **An export download with a malformed size header fails** (`invalid Content-Length from the server`) and is tried again, up to 3 times in all.

## Upgrading from 0.3.x

- **Install Python 3.11+ and git 2.31+.** If you run from source, install from `requirements/runtime.txt` as shown in the [README](../README.md#install); the old top-level `requirements.txt` is gone.
- **Rotate the HTTPS tokens you used with 0.3.x** and delete old log files (`~/.gitbit/logs/gitbit.log*`). 0.3.x put the token in the clone URL, so it could end up in mirror config, logs and `~/.gitbit/state.json`.
- **Move tokens out of URLs.** An `https://` URL with a token or user name in it is now a config error. Put the token in an environment variable and set `token_env`. Replace `git://` URLs with `https://` or SSH.
- **Turn on LFS where you use it.** A repository that tracks LFS files now fails unless it has `"lfs": true` and git-lfs is installed.
- **Expect forced pushes.** The destination now always matches the source. A protected branch that refuses a forced update is reported as a failure.
- **Delete the stray mirrors folder.** If you left out `mirrors_dir`, 0.3.x created a folder literally named `~` in the current directory (`./~/.gitbit/mirrors`). Gitbit now uses your real home and clones again there.
- **Tighten old files once:** `chmod -R go-rwx ~/.gitbit` (and your own `mirrors_dir` or `work_dir`, if you set one). A `mirrors_dir` or `work_dir` outside `~/.gitbit` that others can write to is now refused; fix it with `chmod go-w <dir>`. Other local accounts can no longer read the mirrors directly.
- **Internal CA or redirects:** set `ca_bundle` (Gitbit no longer passes `SSL_CERT_FILE` or `GIT_SSL_CAINFO` from your shell to git), and set `"git_follow_redirects": true` if your server redirects on purpose. Git settings that weaken TLS or rewrite URLs (`http.sslCAInfo`, `url.<base>.insteadOf`, ...) now stop an HTTPS repository. See [Security](security.md).
- **Remove unknown keys from your config.** A key Gitbit does not know is now an error (`unknown setting`), for example a misspelled `dest_auth` or the old `submodules`. The old `verbose` key is still accepted.
- **A few checks are stricter:** names that differ only in case, `known_hosts_file` path characters, a committed `.lfsconfig`, and `GIT_SSH_COMMAND`. Run `gitbit validate` after upgrading; it catches the first two.

---

[Back to the README](../README.md) · [All guides](../README.md#documentation) · Found a mistake? [Open an issue](https://github.com/siyamsarker/gitbit/issues)
