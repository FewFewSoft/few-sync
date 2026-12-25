# Few sync

Synchronize projects over SSH with rsync and optional local recovery backups.

<p align="center">
  <img src="assets/references/elfew-courier.png" alt="Thoughtful Elfew carrying a synchronization parcel with a beige bandage" width="480">
</p>

## Requirements

| Component | Requirement | Last tested (local) | Last tested (remote) |
| --- | --- | --- | --- |
| OS | POSIX environment | Debian 13.8 | Debian 13.8 |
| Python | Local: 3.13+; remote: `python3 -I` | 3.13.5 | 3.13.5 |
| uv | Local installation only | 0.11.13 | — |
| rsync | Supports `--secluded-args` | 3.5.0 | 3.5.0 |
| SSH | OpenSSH client / server | 10.0p2 | 10.0p2 |

Tested on Debian. Other platforms have not been validated.

SSH key-based authentication and a trusted host key must be configured. Passphrase-protected keys must be loaded into `ssh-agent`. Keychain (Funtoo) can help manage SSH agent sessions.

## Installation

```sh
uv tool install .
```

Run from the repository directory. For development, use `uv tool install --editable .`.

## Usage

From your local project directory:

```sh
few-sync push                   # Local -> remote
few-sync pull                   # Remote -> local
few-sync push --dry-run          # Preview (also available for pull)

few-sync backups list
few-sync backups clean          # Preview retention cleanup
few-sync backups clean --apply  # Apply retention
```

Synchronization mirrors the source and deletes destination-only files, except excluded and protected entries. You can preview changes first. Backups preserve replaced and deleted files and are enabled by default during setup.

Run `few-sync`, `few-sync inspect` or `few-sync --help` for diagnostics, settings or options.

## Configuration

```sh
few-sync setup
few-sync pull --project my-project
```

Setup offers global configuration and backups. On first use, Few sync asks for missing project settings. `--project` identifies the remote project: an absolute path, a path relative to the SSH home, or literal `'~/my-project'`. Few sync proposes a local directory with the same basename.

If only one project directory exists, Few sync offers to create the missing one and import from the existing side without deletion, reversing the requested direction if necessary. If both are missing, it offers to create them without transferring files. Project parents must already exist and be safe. Dry-run requires configuration and never creates files or directories.

The application data directory is `~/few-sync`. The project marker lives in the local project directory.

| File or directory | Purpose |
| --- | --- |
| [`conf/config.jsonc`](conf.samples/config.jsonc) | Global settings, executable paths, exclusions and backup retention |
| [`.few-sync.jsonc`](conf.samples/.few-sync.jsonc) | Remote host/path and project exclusions |
| `data/backups/` | Local backup storage |

Global and project exclusions are combined; `.git`, `.ssh` and `.few-sync.jsonc` are always protected at every depth.

Newer regular destination files of the same type are skipped unless `--force` is used. Destination-only files are deleted even if newer, and links or type changes may replace entries. An empty source (directories count as entries after exclusions) requires separate confirmation before clearing a nonempty destination.

### Backups

Enabled by default, with 10 complete backups retained per destination. Edit `backups.enabled` and `backups.retention` in the global configuration.

Backups are stored locally for both push and pull. Temporary remote backups are removed only after successful retrieval and integrity verification.

```text
data/backups/20261225-120530-my-project-push-a3f812c9/
├── metadata.json
└── files/
```

Names contain the UTC date and time, local project name, direction and unique ID suffix. Backups contain replaced or deleted files, not full snapshots.

## Uninstallation

```sh
uv tool uninstall few-sync
```

Configuration, backups, project markers and external dependencies are preserved. To remove local configuration and backups, inspect and manually remove `few-sync` after recovering any files you need.

## License

- Software: [Apache 2.0](LICENSE).
- Original FewFewSoft artwork and art direction: [CC BY 4.0](assets/references/LICENSE). See [art direction](assets/references/README.md).
