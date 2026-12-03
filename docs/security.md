# Security

This page explains, in plain words, how Gitbit protects your tokens and your data, and where its protection stops.

**Audience:** Operators and security reviewers · **Back to:** [README](../README.md) · [All guides](../README.md#documentation)

---

Gitbit handles access tokens and complete copies of your repositories. It is built so that a mistake, a misbehaving server or another user on the same machine cannot easily leak either of them. You do not need to switch anything on: all of this is always active.

## Your tokens

**Tokens come only from environment variables.** The config file holds the variable's name (`token_env`), never the token itself. A token written into a `source` or `dest` URL (such as `https://TOKEN@host/...`) is a config error, so Gitbit stops before running anything, and the error message names the field without repeating its value.

**Tokens stay out of URLs, files and logs.** Gitbit hands the token to git privately, for that one git process. It never appears in a URL, on a command line other users could see with `ps`, in a mirror's `.git/config`, in the log, in the results file (`.gitbit-state.json`) or in a report. If git or a server echoes a token back anyway, Gitbit masks it as `***` before printing or saving anything.

**Each token goes only to its own server.** git receives the token only for the exact `https://` host (and port) of that remote. A redirect, an LFS server on another host, another port or a plain `http://` address never gets it. The GitLab API token is sent only to the server it belongs to. When GitLab redirects a download to another host (for example object storage), Gitbit follows it only if that host is listed in `allowed_redirect_hosts`, only for downloads, and without the token. Redirects to the machine itself (loopback) or to link-local addresses such as `169.254.169.254` are always refused. Such a download address usually carries a signature that lets anyone fetch the export for a while, so Gitbit never prints or logs a request address with its path or query, not even with `--verbose`: its messages name only the server (`https://host:port`), and the HTTP libraries it uses are kept from logging request details.

**git gets as little as possible.** git and git-lfs receive only the environment variables they need: `PATH`, `HOME`, `USER`, `LOGNAME`, `LANG`, `LC_*`, `TZ`, `TMPDIR`, `TERM`, `SSH_AUTH_SOCK`, `XDG_CONFIG_HOME`, the proxy variables (`http_proxy`, `https_proxy`, `no_proxy`, `all_proxy`, in either case) and `GIT_SSH_COMMAND`, plus the one token for that remote. Other tokens and settings such as `GIT_SSL_NO_VERIFY` are never passed on. This also means `SSL_CERT_FILE` or `GIT_SSL_CAINFO` from your shell do not reach git: use `ca_bundle` instead.

**Nothing waits for a password.** git and ssh never prompt. A wrong key or an expired token fails at once, without retries.

## Connections

**TLS certificates are always checked**, for git, git-lfs and the GitLab API. There is no option to turn this off. For a server with an internal or self-signed certificate, point `ca_bundle` at the PEM file of the CA that signed it. That file decides which servers receive your tokens, and git and the API client read it again for every connection. So, as for `known_hosts_file`, Gitbit refuses a `ca_bundle` that someone else could change: the file must be owned by you or root and not writable by your group or everyone, and so must every folder above it (a sticky folder such as `/tmp` is fine). Gitbit resolves symbolic links and uses the real path of the file it checked. `gitbit validate` reports a `ca_bundle` that breaks these rules; the mirroring commands then stop that repository, and `preflight`, `migrate` and `verify` stop before they connect.

**Your git config cannot weaken this.** Before each network step to an `https://` or `http://` remote, Gitbit asks git which settings apply to that exact URL. It stops the repository if anything would turn certificate checks off, change TLS in another way (for example `http.sslCAInfo` or `http.sslCert`), add headers or cookies, or rewrite the URL (`url.<base>.insteadOf`). Proxy, timeout and similar settings are fine.

**Plain `http://` is refused** on a side that uses a token, unless you set `allow_insecure_http`. Even then, git never sends the token over `http://`.

**git does not follow HTTP redirects** unless you set `git_follow_redirects`, so a server or proxy cannot quietly send a mirror somewhere else.

**Only safe ways to reach a repository are allowed:** `https`, `http` and `ssh`, plus local paths when the remote itself is local. `git://`, `ext::` (which runs a command) and other remote helpers are refused, as are URLs that git could mistake for an option.

**SSH is strict by default.** Gitbit trusts a server's key the first time it sees it and refuses a changed key afterwards. To allow only keys you have checked, pin them with `known_hosts_file`. When you set `private_key`, ssh uses only that key, never another key from your agent. If you set `GIT_SSH_COMMAND` yourself, it must start with the ssh program.

**A repository's `.lfsconfig` cannot redirect LFS.** Gitbit always sends LFS traffic to the remote's own LFS address, and fails a repository whose committed `.lfsconfig` sets anything beyond a short list of harmless keys.

## Private files and folders

**Everything Gitbit writes is readable by you only.** Gitbit sets its file creation mask (umask) to `077` when it starts. Every file it, git or git-lfs creates can be read only by you (mode `0600` or stricter), and every folder is `0700`: mirrors, export archives, reports, the state file, logs and the lock file. Your shell's own umask does not matter.

**Shared folders are refused.** Other users who can write to a mirror folder could change what Gitbit later pushes. So Gitbit refuses a `mirrors_dir`, `work_dir` or report folder that belongs to someone else or that your group or everyone can write to. Fix it with `chmod go-w <folder>`, or use a private folder. Folders inside `~/.gitbit` belong to Gitbit, so it simply tightens them. `preflight` and `verify` check an existing `work_dir` the same way, because the migration journals in it decide what may be overwritten and how a project is judged. They do not create a missing one for this check, and then read no journal at all, even one that appears while they run. (`verify` still creates it at the end for its default report, unless you give `--report`.) A report path such as `--report /tmp/report.json` is refused, because `/tmp` is shared; use a folder of your own.

**Debian and Ubuntu users:** these systems use umask `002` by default, so a folder you create yourself (`mkdir /srv/mirrors`) is group-writable, and Gitbit refuses it. Run `chmod g-w /srv/mirrors` once, or create the folder with umask `022`: `(umask 022 && mkdir -p /srv/mirrors)`, or set `umask 022` in your shell profile.

**git works only on the mirror.** Every git and git-lfs command Gitbit runs in a mirror is tied to that mirror folder, so git never looks in the folders above it. Variables in your environment that point git at other repository parts, such as `GIT_WORK_TREE` or `GIT_OBJECT_DIRECTORY`, are not passed to these commands. Before Gitbit uses an existing `<mirrors_dir>/<name>`, it checks that the folder is a bare git repository of its own. If it is not, for example an empty folder, that repository fails with `<path> exists but is not a gitbit mirror (not a bare git repository); move it away and run again`, and nothing else happens. Without this, a `mirrors_dir` inside another repository's working folder could make git change that other repository and push it to the destination. The same check runs before `verify` runs `git fsck` on a mirror.

**Symlinks must be trustworthy.** A configured folder may be reached through a symbolic link, such as a home directory linked to `/data/home`. Gitbit follows a link only if it belongs to you or root and sits in a folder others cannot write to (or a sticky folder such as `/tmp`). It resolves such paths once, when it loads them, and uses only the real path from then on. Below that, Gitbit never writes through a symlink: a link where it is about to write a file is refused.

## Output from servers

Text that comes from GitLab or from git (error messages, `remote:` lines, issue titles in reports) is cleaned before it reaches your terminal, the log, the results file or a report. Terminal control sequences, which could recolour or rewrite your screen, and invisible characters, which could disguise text, are removed. Very long server messages are shortened. In the log and on the screen, every line of an entry after the first is indented, so a server cannot add a line that looks like a log entry of its own (for another project, say); `gitbit logs` shows such lines with the entry they belong to.

## Protection against mass deletion

Mirroring makes the destination match the source, deletions included. That is what you want, until a source is emptied by mistake, replaced by another repository, or the config points at the wrong one. Then one run could delete every branch and tag on the destination, and in your local mirror too. Gitbit has a safety net for that:

- Before each fetch, Gitbit lists the source's refs and compares them with the local mirror. Before each push, it does a trial run of the push and counts what it would delete on the destination.
- Before a push, a branch or tag that the push would force to unrelated history counts like a deletion. Unrelated means that, in the local mirror, the destination's current commit and the new one have no commit in common. This is what happens when a source is deleted and created again: its few new branches point at new history, and the old commits would no longer be reachable on the destination. A branch or tag whose current commit on the destination is not in the local mirror at all counts too, because Gitbit cannot check it (for example after someone pushed to the destination directly). The message counts the two cases apart. A force push after a rebase, or after amending a commit that has an earlier commit below it, still shares history, so it does not count. Rewriting a branch's only commit does count.
- The repository is stopped when a step would delete (or, for a push, overwrite in one of the two ways above) more than half of the refs, and that is at least 10 of them or all of them. Ordinary clean-ups, such as deleting a few merged branches, go through.
- Refs in `exclude_refs` are not counted, and neither are refs the destination hides from pushes (such as pull request refs on GitHub, Gitea or Bitbucket).
- When it stops a repository, the step that would delete does not run. A stopped fetch leaves the mirror as it was, and a stopped push leaves the destination's refs as they were. With `lfs` on, LFS files may already have been uploaded before the push check; that only adds files. The message names the URL, how many refs would be deleted, replaced by unrelated history or overwritten while their commit is missing from the mirror, and a few example refs. The repository is marked `failed`, and Gitbit does not try it again in that run.
- If the changes are what you want, run the same command again with `--allow-deletions`. It counts for that run only, so after `import-all --allow-deletions` the next `export-all` needs it too. In a repository with a single branch and no tags, renaming that branch also needs it.
- If the destination answers that the repository does not exist (for example a GitLab project that the first push will create), Gitbit pushes without deleting or overwriting anything and logs a warning. If the repository does exist after all, git refuses every branch or tag that has moved apart, so those stay as they were and the repository is reported as failed. New branches and tags, and updates that only add commits, still go through. The next run is checked as usual.
- A first clone and `--dry-run` are not checked. `migrate` has its own check: its git sync right after an import runs without the safety net, and a retry that continues at the git sync first stops if any branch, tag or other ref was added or moved on the destination since Gitbit's import. Only when the project's journal has no record of the destination's refs (for example, a journal written by Gitbit 0.6.0 or older, an import that only a later run saw finish, or a destination that could not be listed right after the import) does that retry use the safety net instead. A retry that would export and import the project again, because the source changed, replaces the whole destination project, so it first stops if any ref was added, moved or deleted there since Gitbit's import, and also when the journal has no record to compare with. Only refs are compared, not issues, merge requests or other GitLab data. See [Retrying](gitlab-migration.md#retrying).

## Retries and timeouts

Temporary network failures are retried, up to 5 attempts per git command. A timeout is retried only if it happened on the first attempt. Failures that will not go away are not retried. These are a rejected login, a refused push (such as to a protected branch), a missing prerequisite and a full disk on your machine (`No space left on device`). An HTTP 403 refusal is not retried either: the token worked, but the server said no, for example for an archived project. When GitLab asks Gitbit to wait (`Retry-After`), it waits up to 300 seconds. If GitLab asks for a longer wait, that request fails instead of stalling the run. `Ctrl-C`, SIGTERM, SIGHUP or SIGQUIT ends such a wait at once: the request that was waiting is not tried again, and no further page of a list is read.

## What a migration leaves behind on purpose

GitLab's export does not include secrets and server-specific settings, and Gitbit does not copy them separately: CI/CD variables, webhooks and integrations, deploy keys, project access tokens, pipeline triggers, secure files and pipeline schedule variables. `gitbit preflight` counts them for each project, so you know what to set up again by hand. See the [migration guide](gitlab-migration.md#what-is-migrated).

## Dependencies

The files in `requirements/` pin every dependency to an exact version with its SHA-256 hash. `pip install --require-hashes -r requirements/runtime.txt` refuses any download that does not match. The release checks (`make check`) include `bandit`, a security linter, and `pip-audit`, which looks up known vulnerabilities in the pinned versions. A `pipx` install picks the newest allowed versions instead and does not check hashes.

## Known limitations

- **The safety net counts refs, not lost commits.** A forced update that keeps some history in common, such as a branch reset far back, is mirrored like any other change, even when many commits are no longer reachable afterwards. In a repository with fewer than 10 refs, only a step that deletes or replaces all of them stops the run.
- **Unrelated history is checked before the push only.** The fetch cannot check it before it runs, so it counts deleted refs only. A recreated source with mostly the same branch and tag names is fetched into the local mirror, and the old commits are no longer reachable there. The push check then stops the repository (when enough refs count, as above), so the destination keeps them.
- **Folder checks happen when Gitbit opens a folder.** Gitbit cannot stop the folder's owner (you, or root) from changing permissions later.
- **LFS over SSH:** for an SSH remote, the LFS server's HTTPS address is only known at run time. Gitbit forces certificate checks in general, but a host-specific `http.<that host>.sslVerify=false` in your own git config would still apply to it.
- **git-lfs has its own HTTP client.** `git_follow_redirects` controls git only.
- **LFS storage hosts:** an LFS server may send uploads and downloads to other hosts, such as S3 or MinIO. Gitbit cannot check per-host git settings for those in advance. The general certificate check still applies, and the token is not sent to them.
- **DNS rebinding:** Gitbit checks where a redirect host points before connecting, but a DNS answer that changes between the check and the connection is not detected. `allowed_redirect_hosts` is the main control.
- **Passwords in URL text:** the masking hides everything between `scheme://` and the last `@` of a URL, but cannot recognise a password that contains a raw `/` or space. Tokens Gitbit reads itself are masked wherever they appear.
- **macOS with Python 3.11:** a parent folder you may search but not read (such as a root-owned `0711` folder) cannot be checked, and Gitbit stops with a one-line error. Python 3.12 and newer handle it.

## Reporting a security problem

Please do not open a public issue. See [Contributing](../CONTRIBUTING.md#reporting-a-security-problem).

---

[Back to the README](../README.md) · [All guides](../README.md#documentation) · Found a mistake? [Open an issue](https://github.com/siyamsarker/gitbit/issues)
