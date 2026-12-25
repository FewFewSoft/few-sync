# Few sync

**rsync for sandboxed development, with a seat belt included.**

Synchronize projects over SSH with rsync and optional local recovery backups.

<p align="center">
  <img src="assets/references/elfew-courier.png" alt="Thoughtful Elfew carrying a synchronization parcel with a beige bandage" width="480">
</p>

## Requirements

| Component | Requirement | Last tested (local) | Last tested (remote) |
| --- | --- | --- | --- |
| OS | POSIX environment | Debian 13.8 | Debian 13.8 |
| Python | Local: 3.13+; remote: `python3 -I` | 3.13.5 | 3.13.5 |
| [uv](https://docs.astral.sh/uv/) | Local installation only | 0.11.13 | — |
| rsync | Supports `--secluded-args` | 3.5.0 | 3.5.0 |
| SSH | OpenSSH client / server | 10.0p2 | 10.0p2 |

Tested on Debian. Other platforms have not been validated.

SSH key-based authentication and a trusted host key must be configured. Passphrase-protected keys must be loaded into `ssh-agent`. Keychain (Funtoo) can help manage SSH agent sessions.

## Installation

```sh
uv tool install .
```

Run from the repository directory. A standard installation stores configuration and backups under `~/.config/few-sync/`.

For development, install from the source checkout:

```sh
uv tool install --editable .
```

An editable installation stores them in that checkout, regardless of the current directory.

## Usage

From your local project directory:

```sh
few-sync push                   # Local -> remote
few-sync push --remove [--dry-run]  # Delete the configured remote project
few-sync pull                   # Remote -> local
few-sync push --dry-run          # Preview (also available for pull)

few-sync backups list
few-sync backups clean --dry-run              # Preview local cleanup
few-sync backups clean                        # Apply local retention
few-sync backups clean --transient --dry-run  # Preview remote cleanup
few-sync backups clean --transient            # Confirm irreversible remote cleanup
```

**Removal is irreversible and has no backup.** Check that SSH aliases and shared storage cannot point to your local project.

**Synchronization mirrors the source and deletes destination-only files, except excluded and protected entries.** Preview changes first. Backups preserve replaced and deleted files when enabled.

From your home directory, run `few-sync pull` to import a new remote project. Avoid concurrent modifications during synchronization.

Run `few-sync`, `few-sync inspect` or `few-sync --help` for diagnostics, settings or options.

## Configuration

```sh
few-sync setup
```

| File or directory | Purpose |
| --- | --- |
| [`conf/config.jsonc`](conf.samples/config.jsonc) | Global configuration |
| [`.few-sync.jsonc`](conf.samples/.few-sync.jsonc) | Project-specific configuration |
| `data/backups/` | Local backup storage |

## Backups

Backups are enabled by default and keep the last 10 complete backups per destination. They preserve replaced and deleted files locally, not full project snapshots. Both settings can be changed in the global configuration.

Remote staging is temporary; unretrieved files may be lost after cleanup or reboot.

## Uninstallation

```sh
uv tool uninstall few-sync
```

Configuration, backups, project markers and external dependencies are preserved. To remove configuration and backups manually, inspect `conf/config.jsonc` and `data/backups/` in the application directory and recover any files you need first.

## License

- Software: [Apache 2.0](LICENSE).
- Original FewFewSoft artwork and art direction: [CC BY 4.0](assets/references/LICENSE). See [art direction](assets/references/README.md).
