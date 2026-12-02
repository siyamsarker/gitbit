# Configuration

This page lists every option in Gitbit's two config files: `repos.json` for mirroring and `migrate.json` for GitLab migration.

**Audience:** Everyone who writes a config file · **Back to:** [README](../README.md) · [All guides](../README.md#documentation)

---

## Before you start

- Both files are plain JSON. You pass the file with `-c` (or `--config`) on every command that reads it.
- Paths may start with `~` and may contain environment variables such as `$HOME`.
- Tokens never go in these files. You put a token in an environment variable and write the variable's name in the file (`token_env`).
- Keep both files out of version control. A clone of the Gitbit repository already ignores `repos.json` and `migrate.json`.
- **Spelling matters.** A key Gitbit does not know stops the command with `unknown setting` and the key's place in the file (for example `repos.0.dest_auht`), never its value. Run `gitbit validate -c repos.json` (or `gitbit preflight -c migrate.json`) after every change.

Ready-to-edit examples are in the repository: [`repos.example.json`](../repos.example.json) and [`migrate.example.json`](../migrate.example.json).

## repos.json

### A small example

```json
{
  "global": {
    "parallel": 4,
    "timeout": 3600,
    "mirrors_dir": "~/.gitbit/mirrors"
  },
  "repos": [
    {
      "name": "ProjectA",
      "source": "git@github.com:org/ProjectA.git",
      "dest": "git@backup.example.com:mirrors/ProjectA.git",
      "auth": {"type": "ssh", "private_key": "~/.ssh/id_ed25519"},
      "lfs": true
    },
    {
      "name": "RepoB",
      "source": "https://old-gitlab.example.com/team/RepoB.git",
      "dest": "https://new-gitlab.example.com/team/RepoB.git",
      "source_auth": {"type": "https", "token_env": "OLD_GITLAB_TOKEN"},
      "dest_auth": {"type": "https", "token_env": "NEW_GITLAB_TOKEN"},
      "lfs": false
    }
  ]
}
```

`ProjectA` uses one SSH key for both sides and copies LFS files. `RepoB` uses a different HTTPS token for each server. The whole `global` block is optional.

### global

| Option | Default | What it does |
| :--- | :--- | :--- |
| `parallel` | `4` | How many repositories are processed at once. 1 to 32. |
| `timeout` | `3600` | Time limit in seconds for each git command (clone, fetch, push, LFS transfer). A command that runs longer is stopped. Clone, fetch, push and LFS commands that fail for a temporary reason are tried up to 5 times in all. A timeout is tried again only if it happened on the first try. At least 10. |
| `mirrors_dir` | `~/.gitbit/mirrors` | Where the local mirrors live, one folder per repository, and the results file `.gitbit-state.json` that `status` and `--retry-failed` read. Created owner-only if missing. Outside `~/.gitbit` it must belong to you and must not be writable by others (see [Security](security.md#private-files-and-folders)). |
| `exclude_refs` | GitLab's internal refs | Refs that are never pushed and never deleted on the destination. The default is `refs/merge-requests/*`, `refs/pipelines/*`, `refs/environments/*`, `refs/keep-around/*` and `refs/tmp/*`, which GitLab manages itself and refuses on push. Each entry must start with `refs/`. Your list replaces the default, so copy the default entries if you still need them. These refs are also left out when Gitbit counts deletions for its [safety net](security.md#protection-against-mass-deletion). |
| `git_follow_redirects` | `false` | Let git follow HTTP redirects. Off, so a server or proxy cannot quietly send a mirror somewhere else. Turn it on only if your server redirects on purpose (for example `http` to `https`). It does not affect git-lfs. |

Older config files may contain `"verbose"`. Gitbit accepts it but does nothing with it. Use the `--verbose` command-line option instead.

### repos

Each entry in the `repos` list is one repository.

| Option | Required | What it does |
| :--- | :--- | :--- |
| `name` | yes | A short name. It labels the repository in logs and output, and names its mirror folder. Use letters, digits, spaces and `_ . @ + -`; start with a letter, digit or `_`. Names that differ only in upper and lower case count as the same name. |
| `source` | yes | Where to copy from. |
| `dest` | yes | Where to copy to. It becomes an exact copy of `source`. |
| `auth` | no | How to log in, for both source and destination. |
| `source_auth` | no | How to log in to the source. Overrides `auth` for the source. |
| `dest_auth` | no | How to log in to the destination. Overrides `auth` for the destination. |
| `lfs` | no, default `false` | Also copy Git LFS files. Needs git-lfs. If a branch or tag of the repository tracks files with LFS while this is `false`, the repository fails before anything is pushed, in `sync-all`, `import-all` and `export-all` alike. LFS files that appear only in old history are not detected, so set `true` for any repository that has ever used LFS. |
| `allow_insecure_http` | no, default `false` | Allow a plain `http://` URL on a side that uses an HTTPS token. The token is still never sent over `http://`, so that server must allow access without one. |

**URLs.** `source` and `dest` can be:

- HTTPS: `https://gitlab.example.com/team/repo.git`
- SSH: `git@github.com:org/repo.git` or `ssh://git@host/org/repo.git`
- a local path or `file://` URL

Gitbit refuses a URL that:

- has a user name or token in an `https://` or `http://` URL, such as `https://TOKEN@host/...` (use `token_env` instead; a user name in an SSH URL is fine),
- has a password in an SSH URL,
- uses git's `something::address` helper form (such as `ext::`),
- starts with `-`, or contains tabs, line breaks, other control characters or invisible characters,
- contains a space (only a local path may).

Gitbit checks this when it loads the file, on every command that reads it. The error names the field, never the value.

A `git://` URL loads without an error, but the repository then fails when git runs: Gitbit lets git use only `https`, `http`, `ssh` and local paths. Use `https://` or SSH instead.

### auth

With no `auth`, `source_auth` or `dest_auth`, git uses your SSH agent and your default SSH keys.

**SSH key:**

```json
{"type": "ssh", "private_key": "~/.ssh/id_ed25519"}
```

| Option | Default | What it does |
| :--- | :--- | :--- |
| `type` | (required) | `"ssh"`. |
| `private_key` | none | The key to use. Gitbit uses only this key, never another key from your agent. After following symlinks, the path may contain only letters, digits, spaces and `_ . / + @ : , -`. ssh itself refuses a key that others can read. |
| `known_hosts_file` | none | A known_hosts file to use instead of `~/.ssh/known_hosts`, to pin server keys. It must be a regular file owned by you or root that nobody else can write to. Every folder above it must also be owned by you or root, and must not be writable by others unless it is a sticky folder such as `/tmp`. Its path may contain only letters, digits and `_ . / + @ : , -`, with no spaces. |
| `ssh_host_key_policy` | `accept-new`, or `yes` with `known_hosts_file` | `accept-new` trusts a server the first time it is seen and refuses a changed key. `yes` accepts only keys already in the known_hosts file. Setting `accept-new` together with `known_hosts_file` weakens the pinning, and `validate` warns about it. |

SSH never asks questions: if the key does not work, the run fails at once instead of waiting for a password.

**HTTPS token:**

```json
{"type": "https", "token_env": "OLD_GITLAB_TOKEN"}
```

```bash
export OLD_GITLAB_TOKEN=glpat-xxxxxxxxxxxx
export NEW_GITLAB_TOKEN=glpat-yyyyyyyyyyyy
gitbit sync-all -c repos.json
```

| Option | Default | What it does |
| :--- | :--- | :--- |
| `type` | (required) | `"https"`. |
| `token_env` | (required) | The name of the environment variable that holds the token. Use a different variable for each server. |
| `username` | `oauth2` | The user name sent with the token. GitLab accepts `oauth2` for personal access tokens. |
| `ca_bundle` | none | A PEM file (a text file holding certificates) with the certificate of the certificate authority (CA) that signed the server's certificate. Use it for servers with an internal or self-signed certificate. Certificate checks are never turned off. Like `known_hosts_file`, it must be a regular file owned by you or root that nobody else can write to, and every folder above it must be owned by you or root and not writable by others unless it is a sticky folder such as `/tmp`. Any path characters are allowed. |

The URL of a side that uses a token must start with `https://` (or set `allow_insecure_http`, see above).

### What `gitbit validate` checks

`validate` reads `repos.json` and makes no network connections. It reports:

- errors in the JSON or in the values (also reported by every other command),
- repository names used twice (ignoring case),
- a `token_env` variable that is not set or is empty, for both sides,
- a `private_key` that does not exist or has a path ssh would misread,
- a `known_hosts_file` that is missing or that others could change,
- a `ca_bundle` that is missing or that others could change, for both sides,
- a `mirrors_dir` that does not exist yet (a warning; it is created on the first run).

It exits with `0` when there are no errors. Warnings do not change the exit code.

## migrate.json

### Example

```json
{
  "global": {
    "parallel": 2,
    "timeout": 3600,
    "stage_timeout": 21600,
    "poll_interval": 10,
    "api_timeout": 600,
    "work_dir": "~/.gitbit/migration",
    "keep_exports": "last"
  },
  "gitlab": {
    "source": {"url": "https://old-gitlab.example.com", "token_env": "OLD_GITLAB_TOKEN"},
    "dest": {
      "url": "https://new-gitlab.example.com",
      "token_env": "NEW_GITLAB_TOKEN",
      "ca_bundle": "~/certs/internal-ca.pem"
    }
  },
  "projects": [
    {"source_path": "backend/billing-service"},
    {"source_path": "mobile/rider-app", "lfs": true},
    {"source_path": "legacy/old-name", "dest_path": "platform/new-name", "wiki": false}
  ]
}
```

The `gitlab` block is required. `global` is optional.

### global

| Option | Default | What it does |
| :--- | :--- | :--- |
| `parallel` | `2` | Projects migrated at once, and projects `preflight` checks at once. 1 to 8. Exports and imports run on the servers' background workers, so keep it low. |
| `timeout` | `3600` | Time limit in seconds for each git command, as in `repos.json`. At least 10. |
| `stage_timeout` | `21600` | Seconds to wait for one export or one import to finish (6 hours). At least 60. |
| `poll_interval` | `10` | Seconds between status checks while an export or import runs. At least 1. |
| `api_timeout` | `600` | Seconds to wait for an answer from the GitLab API, including after a large upload. At least 10. |
| `work_dir` | `~/.gitbit/migration` | Gitbit's working folder for migrations: `exports/` (export archives, see `keep_exports`), `reports/`, `journal/`, `mirrors/` and the results file `.gitbit-state.json`. Same rules as `mirrors_dir`. |
| `exclude_refs` | GitLab's internal refs | As in `repos.json`. |
| `git_follow_redirects` | `false` | As in `repos.json`. |
| `preflight_author_scan_limit` | `20000` | How many issues plus merge requests per project `preflight` reads to check who will not be mapped to the same user. `verify` uses the same limit to count links between issues. At least 2. |
| `preflight_notes_per_item_limit` | `1000` | How many comments per issue or merge request `preflight` reads for the same check. At least 1. |
| `preflight_notes_limit` | `100000` | How many comments per project `preflight` reads in all. At least 1. |
| `api_max_pages` | `10000` | The most pages (of 100 items) one GitLab list may have. A longer or inconsistent list is an error, never a silently shorter one. At least 1. |
| `max_archive_age` | `3600` | Seconds an export archive from an earlier run may be reused by a retry, if the source has not changed. Older archives are exported again. At least 0. |
| `keep_exports` | `"last"` | Which export archives of a project stay in `<work_dir>/exports` once it has migrated successfully: `"last"` keeps only the archive that was imported, `"none"` deletes them all, `"all"` keeps every one. Failed and interrupted projects keep everything. See [Export archives](gitlab-migration.md#export-archives). |

### gitlab.source and gitlab.dest

| Option | Default | What it does |
| :--- | :--- | :--- |
| `url` | (required) | The server's address, such as `https://gitlab.example.com`, without `/api/v4`. |
| `token_env` | (required) | The environment variable holding an administrator's personal access token with the `api` scope. |
| `username` | `oauth2` | The user name sent with the token for git. |
| `ca_bundle` | none | A PEM file with the CA that signed this server's certificate. Used for both the API and git. The same rules as in `repos.json` apply: a file and folders nobody else can write to. Otherwise `preflight`, `migrate` and `verify` stop with `ca_bundle of <server>: ...`. |
| `allowed_redirect_hosts` | `[]` | Other hosts the API may redirect a download to, typically the object storage that holds export files, such as `["minio.internal"]`. Bare host names or IPv4 addresses only (no scheme, port or path). The token is never sent there. Any other redirect to another host fails with an error naming the host. |
| `allow_insecure_http` | `false` | Allow an `http://` URL. The API token then travels unencrypted. git never gets a token over `http://`, so git steps work only for projects anyone can read. |

### projects

| Option | Default | What it does |
| :--- | :--- | :--- |
| `source_path` | (required) | The project's full path on the old server, such as `group/subgroup/project`. |
| `dest_path` | same as `source_path` | The full path on the new server. Its group must already exist. |
| `lfs` | `false` | Must be `true` if the project stores Git LFS files; otherwise the project fails before anything is exported. Needs git-lfs. |
| `wiki` | `true` | Also copy and verify the project's wiki. |

Paths have at least two parts (`group/project`) and use letters, digits and `_ . -`; each part starts with a letter, digit or `_`, and `..` is not allowed. Each project may appear only once, and two projects may not share a destination path (`dest_path`, or `source_path` when `dest_path` is not set). Destination paths are compared ignoring upper and lower case, as GitLab does: `group/App` and `group/app` are the same project.

`--only` and `--exclude` take the project's `source_path` (not its `dest_path`), for example `--only group/app`. In logs, state and file names a project is called by its `source_path` with `/` replaced by `__` (`group__app`).

---

[Back to the README](../README.md) · [All guides](../README.md#documentation) · Found a mistake? [Open an issue](https://github.com/siyamsarker/gitbit/issues)
