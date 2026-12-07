# Observatory Backup

`backup_observatory.py` backs up a TheSkyX observatory machine (Debian) to a NAS.

## What it backs up

Everything lands under `<dest-path>/<hostname>/` on the remote. The script handles
two kinds of data differently:

- **Configuration gets a new snapshot on every run.** Each run writes one
  `snapshots/config_snapshot_<timestamp>.tar.xz`, compressed with `xz -9e`. Old
  snapshots are never overwritten, so you can go back to any point in time. A
  snapshot is about 0.5 MiB.
- **Images and logs are synced as plain files.** You get the latest copy, with no
  history.

### Config snapshot contents

| Archive path | Contents |
|---|---|
| `TheSkyX_Config/` | The whole TheSkyX data root: TPoint models (`TPoint/`), imaging system profiles, FOV indicators, locations, settings, `.ini` files. It leaves out `Camera AutoSave`, `Logs`, `Guider` and all FITS. |
| `kstars/config/` | The KStars Flatpak's `kstarsrc` and other settings. |
| `kstars/data/` | Ekos profiles and optical trains (`userdb.sqlite`), custom cities, FOVs and align profiles. It leaves out plate-solving indexes, downloaded catalogs, and the folders that are synced as plain files (below). |
| `ekos/<path from home>/` | Ekos config folders. The default is `~/Documents/ekos` (sequences, scheduler jobs, scripts); `--ekos-config-dir` (repeatable) replaces it. The snapshot also picks up every `.esq`/`.esl` file anywhere under `~/Documents`. |
| `udev_rules.d/`, reports | `/etc/udev/rules.d`. With `--system-reports`, also the `dpkg`/`lshw`/`hwinfo` reports. |

No image file (FITS, XISF, camera raw) ever goes into a snapshot.

### Synced as plain files

| Path | Contents |
|---|---|
| `images/main_imager/` | Imager autosave frames, including calibration frames (darks, biases, flats). Focus runs and guide frames are excluded, plus the always-excluded folders below. |
| `images/guider/` | Everything in the guider autosave folder: calibration frames (darks, biases, flats), manually captured guider images, and guiding logs. TheSkyX on Linux calls the folder `Autoguider`, and it doesn't autosave autoguiding-loop frames, so anything there was captured on purpose. |
| `calibration/Image Calibration/` | TheSkyX's calibration library (master darks, biases, flats). |
| `ekos/<path from home>/` | Ekos capture folders. The default is `~/Pictures/ekos`; `--ekos-dir` (repeatable) replaces it. tsx-ekos-bridge can delete TheSkyX's own AutoSave copy, so these may be the only copy. |
| `kstars/data/{analyze,darks,defectmaps}/` | KStars Analyze session logs, dark library and defect maps. |
| `logs/<name>/` | TheSkyX `Logs`, `TPoint` and `Guider`, plus `~/TheSkyX-logs`, `~/kstars-logs`, `~/tsx-ekos-bridge-logs` and `~/.local/state/tsx-ekos-bridge`. |

**Never backed up, from any source and with either engine:** directories named
`Automated Pointing Run NNN` (any `*pointing run*`), `Closed Loop Slews` (any
`*closed loop slew*`), `bad` (exactly that name, any case; `not bad/` is kept),
`Train PEC NNN` / `TrainPEC Runs`, and `.thumbs`. An excluded directory is skipped
whole. Files named `*CLPA Slew*` are also dropped wherever they are: TheSkyX saves
some closed-loop slew frames straight into the date folder as
`<date>-TSX-CLPA Slew-Light-…`. These rules come from what had actually piled up on the NAS: 431 MiB of
closed-loop slews and 314 MiB of focus runs from earlier runs of the old rsync
filters, and empty pointing-run and PEC folders. The list is `ALWAYS_EXCLUDE_DIRS`
at the top of the script.

TheSkyX's data root and the imager, guider and log dirs are found by heuristics. Check them with `--detect-paths`.

## Transfer engine

By default the transfer runs through
[rsync-commander](https://github.com/2bitoperations/rsync-commander). It is
fetched and cached automatically by `uv tool run` on first use, so there is
nothing to install by hand besides `uv`. Compared with plain rsync it:

- compares existing files block by block (SHA-1) and sends only changed blocks;
- verifies every block on both ends;
- compresses FITS on the wire with zstd (subs typically shrink to 35–50%);
- resumes interrupted files;
- uses several parallel ssh streams, which matters on a slow, high-latency link.

**Password prompts: at most one per backup.** If an ssh key works for the
remote, there are no prompts and the backup uses parallel connections. If not,
rsync-commander opens a single ssh connection (you type the password once), and
every stream shares it. Run `ssh-copy-id user@nas` once to get parallel streams
and no prompt.

If rsync-commander can't be fetched (no `uv`, or no network to GitHub), the script
falls back to the classic single `rsync -avhL --checksum` run, which also prompts
at most once. The fallback only happens before any transfer starts, so you are never
asked twice.

## Usage

```bash
# Check which directories were detected
uv run backup_observatory.py --detect-paths

# Preview what goes into the config snapshot
uv run backup_observatory.py --preview-archive

# List what would be sent, transfer nothing
uv run backup_observatory.py --dry-run

# Back up to the default destination
uv run backup_observatory.py

# Explicit destination, system reports, fewer streams
uv run backup_observatory.py --remote backupuser@server --dest-path /volume1/backups --system-reports --workers 2

# Engine control
uv run backup_observatory.py --engine rsync            # classic rsync only
uv run backup_observatory.py --engine commander        # rsync-commander only (no fallback)
uv run backup_observatory.py --update-commander        # re-fetch the latest rsync-commander
uv run backup_observatory.py --commander-ref <tag|sha> # pin a version
RC_COMMANDER_DIR=~/src/rsync-commander uv run backup_observatory.py   # use a local checkout
```

Other options: `--compression zstd|gzip|none`.

## Running with sudo

`lshw` and `hwinfo` give fuller reports as root. `root` may not have `uv` on its
PATH, so run:

```bash
sudo -E $(which uv) run backup_observatory.py --system-reports
```

Under sudo, ssh uses **root's** keys and known_hosts.

## Notes

- With the classic rsync engine, the destination base directory (`--dest-path`)
  must already exist on the remote. rsync-commander creates it.
- Files that are already up to date are verified by checksum, not re-sent. An
  incremental run sends only new frames, changed logs and the new config snapshot.
