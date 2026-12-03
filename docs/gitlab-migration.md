# GitLab migration guide

This page takes you step by step through moving projects from one self-hosted GitLab server to another with Gitbit.

**Audience:** GitLab administrators · **Back to:** [README](../README.md) · [All guides](../README.md#documentation)

---

## How it works

Gitbit does not invent its own copy format. It drives GitLab's built-in **project export and import**, which carries the GitLab data: issues, merge requests, wiki and so on. Around that it adds the safety checks GitLab leaves to you:

- `gitbit preflight` checks both servers and every project, and changes nothing.
- `gitbit migrate` moves the projects.
- `gitbit verify` compares source and destination, commit by commit and count by count.

For each project, `migrate` runs these steps and stops at the first failure:

1. **Resolve.** The source project exists, the destination group exists, and the project's `lfs` setting matches whether it really stores LFS files.
2. **Snapshot.** Gitbit records every branch, tag and other ref (of the repository and the wiki) and the project's newest activity event.
3. **Overwrite guard.** A project already at the destination path is replaced only if it is empty, or if it is Gitbit's own unfinished import. If Gitbit's import into it finished, a new import replaces it only when no branch, tag or other ref changed there since, even if the project looks empty, and Gitbit refuses when it has no record to check that against (see [Retrying](#retrying)). Anything else needs [`--force-overwrite`](#replacing-a-project-that-has-data---force-overwrite). The export can take hours, so Gitbit looks at the destination again right before the upload (step 5): if the project it approved was deleted or replaced, or the empty project got data, the project fails and nothing is imported. If there was no project at the path, Gitbit asks GitLab to create one and never to replace one, so a project someone created there meanwhile is left alone and GitLab refuses the import.
4. **Export.** Gitbit asks the source for a fresh export, downloads it to `<work_dir>/exports/` (see [Export archives](#export-archives)), checks that the file is intact and that its branches and tags match the snapshot. The check reads the archive where it is and writes nothing, so it needs no space in the system temp folder. It refuses tar entries a GitLab export never has and that could make it hold a large part of the file in memory: a file name or other tar metadata over 64 KiB, more than 8 such metadata entries in a row, global pax headers, and sparse files. The project then fails with `Export archive ... is not a GitLab export (...)`.
5. **Import.** Gitbit uploads the archive to the destination and waits. If GitLab reports any part it could not import, the project fails.
6. **Git sync.** Gitbit mirrors the repository and the wiki from source to destination with git, through a local mirror on the Gitbit machine, LFS files first. If the source did not change, this changes nothing; it is a safety net. Right before it, Gitbit records the destination's branches, tags and other refs as the import left them, in the project's journal (see [Retrying](#retrying)).
7. **Verify.** The same checks as `gitbit verify`. The report is saved as `<work_dir>/reports/<project>.json`.
8. **Freeze check.** Gitbit takes the snapshot again. If anything changed on the source during the migration, the project fails, because the copy may be out of date.

A source project without any commits is migrated too. GitLab creates no repository for it, so step 6 is skipped for it.

## What is migrated

Gitbit migrates what GitLab's export carries. GitLab's own page, [Import and export settings](https://docs.gitlab.com/user/project/settings/import_export/), is the authority for your version.

| Migrated | Not migrated (GitLab does not export it) |
| :--- | :--- |
| The repository: every branch, tag, commit and note | CI/CD variables |
| The wiki and snippets | Webhooks and integrations |
| Git LFS files, uploads (attachments) and designs | Deploy keys and project access tokens |
| Issues and merge requests, with their comments | Container registry images and packages |
| Labels, milestones, releases and issue boards | Job artifacts and job logs, pipeline triggers |
| Pipeline history and pipeline schedules (without their variables) | Secure files and pipeline schedule variables |
| Protected branches and tags, and most project settings | Links between issues, and links to related merge requests |
| Members (see [user mapping](#user-mapping)) | Project topics and the CI/CD configuration file path |
| | Anything at group level: create groups yourself |

For each project, `gitbit preflight` counts what it can of the right-hand column: CI/CD variables, webhooks, deploy keys, access tokens, packages and so on. It names the rest, and lists the topics and CI/CD configuration path that will not arrive. That tells you what to recreate by hand.

## What the servers need

- **Versions.** GitLab imports an export only if the destination runs the **same version or at most two minor versions newer** than the source. The count runs across major versions: 13.0 accepts exports from 13.0, 12.10 and 12.9. If your servers are further apart, upgrade the old server first, following GitLab's [upgrade path](https://docs.gitlab.com/update/upgrade_paths/). `preflight` checks the rule. If Gitbit does not know the release history between the two versions, it refuses instead of guessing.
- **Administrator tokens.** On each server, create a personal access token with the `api` scope for an **administrator**, and put it in the environment variable named by `token_env`. Admin rights are needed for correct user mapping.
- **Settings.** On the source, project export must be enabled. On the destination, **GitLab export** must be an enabled import source: *Admin > Settings > General > Import and export settings*. Also look at the destination's *Maximum import size* there; `preflight` warns about projects that may be too large.
- **Groups.** Every destination group must already exist. Gitbit creates projects, not groups.
- **Certificates.** If a server's certificate comes from a private or self-signed CA, set `ca_bundle` for that server to a PEM file with that CA. Without it the connection fails at once, with a message naming the server.
- **Disk space.** `work_dir` holds each project's export archive and a mirror of its repository. `preflight` compares the free space with the projects' size and recommends about twice that. Before each download, Gitbit checks that `<work_dir>/exports` has room for the archive plus 64 MB. It takes the size the server sends with the download (a size that is not a plain number fails the download, which is tried up to 3 times); if the server sends none, it adds up the project's repository, wiki, LFS, uploads and snippets sizes from GitLab's project statistics. A statistics value that is not a whole number of zero or more, or that is impossibly large, is skipped, with a warning in the log. If there is not enough room, the project fails with `Insufficient disk space at ...` before anything is written. If neither size is known, nothing is checked before the download; a disk that fills up during it still stops the project with `No space left on device ...`. Before the git sync clones the project's mirrors, Gitbit checks that `<work_dir>/mirrors` has at least 1 GB free, or 1.1 times the project's repository, wiki and LFS sizes if that is more. Gitbit shows and compares sizes in decimal units: 1 MB is 1,000,000 bytes and 1 GB is 1,000,000,000 bytes. Only the `preflight` warning about the destination's maximum import size uses MiB (1,048,576 bytes), the unit of GitLab's own setting. These checks are made for each project on its own: with `parallel` above 1, several downloads or clones can each pass their check and together still fill the disk. A full disk then stops the affected projects with `No space left on device ...`, and `--retry-failed` picks them up once you have freed space.
- **Object storage.** If the source sends export downloads to another host (such as S3 or MinIO), list that host in `allowed_redirect_hosts`.

## User mapping

GitLab gives an issue, comment or merge request to the same person on the new server only when all of this is true:

- the import runs as an administrator,
- the person already has an account on the destination,
- the person's **public email** on the source matches their primary email on the destination,
- the person is a member of the project (an export made by an administrator includes inherited members).

If any of these fails, GitLab gives the contribution to the administrator who ran the import. Gitbit cannot fix that afterwards.

To avoid it, read the user mapping warnings from `preflight`. It lists every member, author, assignee and commenter who will not map, with the reason: not a project member, no public email on the source, or no matching user on the destination. Then add them as members, set their public emails, or create their accounts, and run `preflight` again. The scan reads a limited number of issues, merge requests and comments per project (see the `preflight_*` options in [Configuration](configuration.md#global-1)), and `preflight` tells you when a project hit a limit.

According to [GitLab's documentation](https://docs.gitlab.com/user/project/settings/import_export/), members with the Owner role are imported as Maintainers. Protected branch and tag access levels are reset to Maintainers, unless an administrator (or an Owner of the destination's top-level group) runs the import. That is another reason to use admin tokens.

## The runbook

Write `migrate.json` first (see [Configuration](configuration.md#migratejson)). Then:

```bash
export OLD_GITLAB_TOKEN=glpat-...   # administrator token, api scope, old server
export NEW_GITLAB_TOKEN=glpat-...   # administrator token, api scope, new server

# 1. Preflight: read-only. Fix every [error], read every [warn].
gitbit preflight -c migrate.json

# 2. Pilot: one small project and one with LFS and a wiki.
gitbit migrate -c migrate.json --only group/small-app --only group/lfs-app
gitbit verify  -c migrate.json --only group/small-app --only group/lfs-app
#    Then look at both projects in the new server's web interface.

# 3. Freeze the old server: announce it, and stop all pushes and edits.
#    GitLab CE has no maintenance mode, so enforce it yourself, for example
#    by removing write access for a while.

# 4. Migrate everything, then verify everything.
gitbit migrate -c migrate.json
gitbit verify  -c migrate.json --report final-verification.json

# 5. Fix the cause of any failure, then re-run only what failed.
gitbit migrate -c migrate.json --retry-failed
```

`preflight` checks several projects at once: as many as `parallel` in `migrate.json` (2 by default), or `--parallel N`. It logs a line such as `[3/40] group/app checked` as each project finishes, and prints the findings in the order of your project list. The contributor scan reads issues, merge requests and their comments one request at a time, so for large projects most of the time goes there; more parallel projects shorten the whole run but put more load on the source server. `Ctrl-C` stops `preflight` once the requests in progress have been answered. If GitLab asked Gitbit to wait before trying a request again (for example with `429 Too Many Requests`), the wait ends at once: that request is not tried again, and no further page of a list is read. If the checks of a project fail with an error, the projects after it in your list stop too.

`migrate` runs the full `preflight` first, with the same `--parallel`, and stops if it finds an error. It then asks for confirmation before it changes anything; `--yes` (or `-y`) skips the question, for scripts. `--dry-run` runs the checks and prints what would happen to each project, without exporting or importing anything.

**Command options.** All three commands take `-c FILE`, `--only PATH`, `--exclude PATH` and `--verbose`. `migrate` also takes `--retry-failed`, `--fail-fast`, `--parallel N` (1 to 8, overrides `parallel` for the migration and its pre-flight), `--dry-run`, `--force-overwrite` and `--yes`. `preflight` also takes `--parallel N` (1 to 8, overrides `parallel`) and `--force-overwrite`, so it can check a run that will use it. `verify` also takes `--report FILE`.

## Importing into a project you created first

A common way to work: you create an **empty** project on the new server with the same path, to choose its visibility or settings, and let Gitbit fill it. Gitbit allows this because the project is empty: no branches, tags or other refs in its repository or wiki, no issues and no merge requests. (GitLab's own "empty repository" flag only means "no branches", so Gitbit lists the refs itself.) The finished project keeps the name you gave it. Gitbit must be able to see that it is empty: if GitLab answers the project's issue or merge request list with "not found" (HTTP 404), or the project's repository or wiki cannot be read with git for any reason other than not existing yet, Gitbit cannot tell, logs a warning, and treats the project as holding data. The wiki counts even when the project's `wiki` setting is `false`, because the import replaces it too. GitLab answers "could not be found or you don't have permission" both for a wiki or repository that does not exist yet and for one the token cannot read, so after that answer Gitbit asks GitLab's API, and treats the project as holding data unless the API confirms it is empty. For the wiki, that is no pages, or, when the wiki feature is disabled (which keeps an existing wiki), a wiki size of 0 in the project's statistics. For the repository, it is no branches and a repository size of 0. The statistics need an administrator's token, and GitLab updates them in the background, so a project changed moments before can still show its old size.

What happens behind the scenes, in plain words:

- GitLab does not import straight into your project. It imports into a **new, temporary project** next to it, at `<path>-<32 hex characters>`. When the import is done, GitLab moves it into place and deletes your empty project. Until then, the path still shows your empty project.
- GitLab will not accept two projects with the same name in a group. So Gitbit gives the upload a unique temporary name, `gitbit-import-<16 hex characters> <path>`, and logs it, so a leftover can be traced back to the run. When the import is done the project takes your project's name again. If GitLab ever leaves the temporary name in place, Gitbit renames the project back and says so.
- If an import fails, its temporary project stays behind, with a full copy of the repository. Gitbit deletes it only when it can prove it is its own failed upload: the recorded project ID and creation time match, GitLab reports the import as failed, and the path has exactly the expected form. Anything else is only reported. `preflight` lists every such leftover project in the target group. On GitLab 18.0 and newer, deleting a project only marks it for deletion; GitLab removes it after the instance's retention period.

When Gitbit creates a project itself, it uses the source project's name. If another project in that group already has the name, `preflight` reports an error, because GitLab would reject the import.

## Retrying

`--retry-failed` picks the projects whose last result in `<work_dir>/.gitbit-state.json` is `failed` or `interrupted`. Gitbit also keeps a journal for each project in `<work_dir>/journal/<project>.json`. It records which steps finished, the source snapshot, the export archive, and which destination project Gitbit's import created. A retry uses it to pick up where it is safe:

```bash
gitbit migrate -c migrate.json --retry-failed   # all failed and interrupted projects
gitbit migrate -c migrate.json --only group/app # or just one
```

| What happened | What the retry does |
| :--- | :--- |
| An import was started but Gitbit did not see it end | Waits for that import first. It never uploads again while GitLab may still be importing. If GitLab is still busy after `stage_timeout`, the project fails with "GitLab is still importing"; retry later. |
| It failed before the import | Starts again. A recent export archive is reused if the source has not changed. |
| The import failed | Imports again. No `--force-overwrite` needed: the destination is Gitbit's own import, or still your empty project. The new import replaces what is there. |
| It failed after the import | Continues at the git sync step if the source has not changed; otherwise exports and imports again, after the check in the next row. After a failed freeze check it always exports again. If `verify` failed because GitLab's import lost data, a retry does not fix it. The failure message then also names the `--force-overwrite` command, which exports and imports again (and replaces the destination's data). |
| It failed after the import, and someone has since changed the destination | Right after the import, Gitbit records the destination's branches, tags and other refs in the journal, and a retry compares the destination with that record. If the source has not changed, the retry continues at the git sync, which would delete or reset refs added or moved on the destination, so it stops before it with `changed on the destination since gitbit's import`. If the source changed, the retry would export and import the project again, which replaces everything on the destination. It then stops before exporting if any ref was added, moved or deleted there, with the same message. Both name the refs and the `--force-overwrite` command, and `preflight` reports the second case as an error. A value the git sync itself wrote, from the source, does not count. If GitLab's answer for the destination repository or wiki could also mean that the token cannot read it, and its API does not confirm that it is empty, the retry stops too, before the git sync or before exporting. If the check passes but the new export or import does not finish, or only a later run sees that import finish, the next retry checks again. **Only refs are compared**, of the repository and, with `"wiki": true`, of the wiki. A change to issues, merge requests or other GitLab data alone is not noticed, and a new import replaces it. |
| It failed after the import, and the journal has no record of the destination's refs | This happens when Gitbit 0.6.0 or older wrote the journal, when only a later run saw Gitbit's first import (or a forced one) finish, or when the destination could not be listed right after the import. Gitbit cannot tell whether anyone changed the destination since. If the source has not changed, the git sync keeps the [safety net](security.md#protection-against-mass-deletion) on, which still lets a few deletions through, and `preflight` warns about it. If the safety net stops the git sync, the message says `stopped by the deletion guard`. If the source changed, the retry does not export and import again: it stops with `is gitbit's own import, and the source changed since`, and `preflight` reports this as an error. Both messages name the `--force-overwrite` command, so you decide. |
| The project was already migrated successfully | Refuses, because the project may already be in use. |
| The destination now holds a project Gitbit did not import | Refuses. |

Once a project has a journal, its failure message says what a retry will do and names the exact command, with your config path filled in. At the end of a run with failures, `migrate` also prints the `--retry-failed` command. A journal belongs to one migration: if its paths or server URLs differ from the config, `preflight` reports an error that says what differs, and such a journal never makes a destination count as Gitbit's own import. Because `migrate` runs `preflight` first, the whole run stops before anything is changed, not only that project. Move the journal file away to start that project from scratch, or leave it out with `--exclude PATH` to migrate the other projects meanwhile. `verify` does not use such a journal and logs a warning.

Because the journals decide what a retry may overwrite, `preflight` and `verify` check an existing `work_dir` the same way `migrate` does: one that belongs to someone else, or that your group or everyone can write to, stops them with `Refusing to use ...` and exit code 1 (see [Security](security.md#private-files-and-folders)). Neither creates a missing `work_dir` for this check, and then neither reads any journal, even one that appears in the meantime. (`verify` still creates `<work_dir>/reports` for its report unless you give `--report FILE`.)

## Export archives

Each export is saved as `<work_dir>/exports/<project>-<YYYYmmddTHHMMSS>.tar.gz`, where `<project>` is the source path with `/` replaced by `__`. The `keep_exports` setting in the `global` section decides what happens to a project's archives once the project has migrated successfully, that is, imported, synced, verified and freeze-checked:

| `keep_exports` | After a successful migration |
| :--- | :--- |
| `"last"` (default) | Keeps the archive that was imported, as a backup, and deletes the project's other archives. |
| `"all"` | Keeps every archive. |
| `"none"` | Deletes all of the project's archives. |

A project that failed or was interrupted keeps all its archives, because a retry may import one of them again. A dry run deletes nothing. Gitbit deletes only regular files whose name is exactly the project's name followed by `-<YYYYmmddTHHMMSS>.tar.gz`. It never touches another project's archives (project `app` never deletes `app-2-...`), a partly downloaded `.part` file, a symbolic link or any other file in the folder. Each deletion and the space freed are logged.

`preflight` reports how much space the archives in `<work_dir>/exports` use, so you know what you can reclaim.

## Interrupting a migration

You can stop `migrate` safely with `Ctrl-C`, SIGTERM, a closed terminal or ssh session (SIGHUP) or SIGQUIT:

- no new project starts,
- a running project stops at its next step or status check,
- a wait before Gitbit tries a GitLab API request again (for example after `429 Too Many Requests`) ends at once: that request is not tried again, and no further page of a list is read,
- git and git-lfs processes are stopped (forcefully after 5 seconds),
- finished projects are saved as usual and the rest are recorded as `interrupted`,
- Gitbit exits with 130, 143, 129 or 131 (for SIGINT, SIGTERM, SIGHUP, SIGQUIT).

A second `Ctrl-C` stops git at once, but cannot interrupt the saving of results. An import GitLab has already started keeps running on the server; `gitbit migrate -c migrate.json --retry-failed` waits for it. An export left running on the source is also waited for, and then Gitbit asks for a fresh one, so an earlier export is never used. `Ctrl-C` at the confirmation question simply cancels.

Only `kill -9` cannot be handled: Gitbit's git processes then keep running until they finish or time out.

## Replacing a project that has data: `--force-overwrite`

By default Gitbit refuses to touch a destination project that holds data it did not import, and a project it has already migrated successfully. The refusal names the exact command to use if you really mean it:

```bash
gitbit migrate -c migrate.json --only group/app --force-overwrite
```

**This replaces the destination project's data with the source project's. What was there is lost.** `--force-overwrite` always starts the project over: a new export and a new import, whatever the journal says. `preflight` shows each such project as a warning ("WILL BE DESTROYED"), and `migrate` still asks for confirmation unless you add `--yes`.

You rarely need it. A failed or interrupted run of Gitbit's own import is finished with plain `--retry-failed`. If a forced run itself fails before the new import replaces the project, `--retry-failed` also finishes it. Gitbit names `--force-overwrite` again only when the destination still holds data it did not import, including branches or tags someone added, moved or deleted after Gitbit's import, or when it has no record of the destination's refs to check that against (see [Retrying](#retrying)).

## What `verify` checks

`verify` is read-only and you can run it as often as you like.

| Check | Fails the project when |
| :--- | :--- |
| Repository and wiki refs | Any branch, tag or other ref is missing, extra or points to a different commit (GitLab's internal refs are skipped). |
| Default branch, name, description | They differ. A different name is only a warning when you created the destination project first. |
| Issues, merge requests, releases, snippets, wiki pages | The counts differ. |
| Labels, milestones | A source title is missing on the destination. |
| Local mirrors | `git fsck` finds corruption. |
| Visibility, archived flag, LFS storage size, topics, CI/CD configuration path, links between issues | Never: these are warnings only. GitLab may limit visibility, updates its statistics later, and does not export the last three. |

It prints one line per project and writes a JSON report, by default `<work_dir>/reports/verify-<time>.json` (choose another with `--report FILE`, in a folder of your own). It exits with `1` if any project failed. If you interrupt it, it still writes the report, marked `"interrupted": true`, with the projects it did not finish under `"unverified"`.

## Common messages and what to do

| Message | What to do |
| :--- | :--- |
| `destination GitLab X is N minor versions ahead of source Y` | Upgrade the source along GitLab's upgrade path until the gap is at most two minor versions. |
| `source token user '...' is not an administrator` (or `destination`) | Use a personal access token of an administrator, with the `api` scope. |
| `cannot read the source GitLab version (...)` with `check the token in ...` | The token in that variable is wrong, expired or lacks the `api` scope. |
| `Environment variable '...' is not set or empty` | Export the token variable named by `token_env` in the shell (or env file) that runs Gitbit. |
| `TLS certificate verification failed` | Set `ca_bundle` for that server to a PEM file with the CA that signed its certificate. |
| `'GitLab export' is not an enabled import source on the destination` | Enable it in *Admin > Settings > General > Import and export settings*. |
| `destination group '...' does not exist` | Create the group on the new server. |
| `source project stores ... bytes of Git LFS objects but lfs=false` | Set `"lfs": true` for that project and install git-lfs. |
| `... member(s) will NOT be mapped` | See [User mapping](#user-mapping). |
| `NOT included in GitLab exports` | Note these items and recreate them on the new server after the migration. |
| `already contains data that gitbit did not import` | Check you picked the right `dest_path`. Only if that data may be destroyed, run the `--force-overwrite` command the message shows. |
| `was already migrated by gitbit` | Nothing to do, unless you really want to migrate it again with `--force-overwrite`. |
| `was created on the destination while gitbit exported the project` or `changed on the destination while gitbit exported the project` | Someone created, replaced, deleted or filled the destination project during the export, and Gitbit imported nothing. Find out who. Then run `--retry-failed`: it checks the destination again and refuses a project with data it did not import. |
| `git parity sync of ... stopped by the deletion guard` | A retry's git sync would delete or replace many of the destination's refs, and the journal has no record of what Gitbit's import left there. Check the destination project. Only if what is there may be lost, run the `--force-overwrite` command the message shows. (`migrate` has no `--allow-deletions`.) |
| `changed on the destination since gitbit's import` | Someone changed branches or tags on the destination project after Gitbit imported it, and the retry would undo those changes: with the git sync (refs added or moved), or, when the source changed too, with a new export and import (refs added, moved or deleted). Nothing was exported or changed. Find out who, and keep what they need. Only if the changes may be lost, run the `--force-overwrite` command the message shows. |
| `is gitbit's own import, and the source changed since` | The retry would export and import the project again, but the journal has no record of the destination's refs after Gitbit's import, so Gitbit cannot tell whether anyone changed the destination. Nothing was exported or changed. Check the destination project. Only if what is there may be lost, run the `--force-overwrite` command the message shows. |
| `source modified during migration` | Someone changed the source during the run. Enforce the freeze, then run `--retry-failed`. |
| `GitLab is still importing ...` | Wait, then run `--retry-failed`. |
| `import finished with N failed relation(s)` | GitLab could not import part of the data. Check the destination server's logs, then run `--retry-failed`. |
| `Another gitbit run is using ...` | Another `migrate` is running with the same `work_dir`. Wait for it to finish. |
| `Insufficient disk space at ...` | The folder named has less free space than the export archive or the project's mirror needs. Free some space, or set `work_dir` to a folder on a larger disk, then run `--retry-failed`. |
| `Cannot check the free space at ... for the export archive` | Gitbit could not read the free space of that folder (for example, no permission). Check the folder, then run `--retry-failed`. |
| `... lists more refs than gitbit reads (header over 128 MiB)` | The project's repository has more refs than Gitbit reads from an export (about 1.3 million). Gitbit cannot check this project's archive, so it cannot migrate it. |
| `invalid Content-Length from the server` | The source server, or a proxy between it and Gitbit, sent a malformed download size. Check the proxy, then run `--retry-failed`. |
| `No space left on device ...` | The disk holding `work_dir` is full. Free some space, then run `--retry-failed`. |

## Tested with

Gitbit's migration was tested end to end against real GitLab Community Edition servers, from **18.11.14 to 19.1.10** and from **19.4.10 to 19.6.1**, with an empty project created first on the new server. The test projects covered LFS, wikis, uploads, merged and closed merge requests with review comments, signed tags, git notes, releases, snippets and an empty project, followed by `verify`.

Not tested: export downloads redirected to object storage, the destination's maximum import size, and archives of several gigabytes. Always run the pilot step on your own servers first.

---

[Back to the README](../README.md) · [All guides](../README.md#documentation) · Found a mistake? [Open an issue](https://github.com/siyamsarker/gitbit/issues)
