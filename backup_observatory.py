#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# ///
"""
TheSkyX Observatory Backup Script

If you need to run this script as root to ensure full access to all logs, hardware
reports, and files (e.g. `lshw` works best as root, and TSX might be owned by another user),
you can run it using `sudo`.

Since `root` might not have `uv` installed or in its PATH, the best way to execute this
script with `sudo` and `uv` is to run:
    sudo -E $(which uv) run backup_observatory.py

Or explicitly:
    sudo /home/youruser/.cargo/bin/uv run backup_observatory.py

To preview paths without backing up, run:
    uv run backup_observatory.py --detect-paths

Transfer engine
---------------
By default the transfer is done by rsync-commander
(https://github.com/2bitoperations/rsync-commander), fetched and cached
automatically with `uv tool run` (uvx). It sends only changed blocks, verifies
every block with SHA-1, compresses FITS on the wire (zstd), resumes interrupted
files, and uses parallel ssh streams.

SSH prompts: you are asked for your password at most ONCE per backup (zero
times if an ssh key works). rsync-commander probes key auth first. Without a
key it opens a single ssh master connection (the one prompt) and every stream
shares it. A key (ssh-copy-id) gives parallel streams and no prompt.

If rsync-commander can't be fetched (no uv, no network to GitHub), the script
falls back to the old single `rsync` run, which also prompts at most once.
`--engine rsync` forces it. `RC_COMMANDER_DIR=/path/to/checkout` uses a local
checkout instead of GitHub.

Config snapshots vs. synced files
---------------------------------
Every run writes a new, never-overwritten snapshot of all configuration:
snapshots/config_snapshot_<timestamp>.tar.xz, compressed with xz -9e. It holds
  TheSkyX_Config/   the whole TheSkyX data root (TPoint models, profiles,
                    settings, ...) minus Camera AutoSave, Logs, Guider and FITS
  kstars/config/    the KStars Flatpak's kstarsrc etc.
  kstars/data/      profiles/optical trains (userdb.sqlite), custom cities, FOVs,
                    align profiles; minus plate-solving indexes, downloaded
                    catalogs and the folders synced verbatim (below)
  ekos/<path from home>/  Ekos config folders (default ~/Documents/ekos:
                    sequences, scheduler jobs, scripts; --ekos-config-dir
                    replaces it), plus every .esq/.esl anywhere under ~/Documents
  udev_rules.d/, and with --system-reports the dpkg/lshw/hwinfo reports.

Images and logs are synced verbatim (latest copy only, no history):
  images/main_imager, images/guider, calibration/ (TheSkyX)
  ekos/<path from home>/  Ekos capture folders (default ~/Pictures/ekos;
                    tsx-ekos-bridge can delete TSX's own AutoSave copy, so these
                    may be the only copy; --ekos-dir replaces it)
  kstars/data/{analyze,darks,defectmaps}  Analyze logs, dark library, defect maps
  logs/<name>       TheSkyX Logs/TPoint/Guider, ~/TheSkyX-logs, ~/kstars-logs,
                    ~/tsx-ekos-bridge-logs, ~/.local/state/tsx-ekos-bridge
A missing default folder is skipped.
"""

import argparse
import json
import logging
import lzma
import os
import shutil
import socket
import subprocess
import sys
import tarfile
from datetime import datetime
from fnmatch import fnmatchcase
from pathlib import Path

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger("TSXBackup")

# Directories that are NEVER backed up, from any source (imager, guider, logs),
# by either engine. Patterns match a directory's own name at any depth
# (rsync-style; [Xx] classes make them case-insensitive). Chosen from what had
# actually landed on the NAS over time:
#   "Automated Pointing Run NNN"  TPoint pointing runs
#   "Closed Loop Slews"           slew-verification frames (431 MiB had leaked)
#   "bad"                         frames you've binned by hand
#   "Train PEC NNN" / "TrainPEC Runs"  PEC-training captures
#   ".thumbs"                     TheSkyX thumbnail cache
ALWAYS_EXCLUDE_DIRS = [
    "*[Pp]ointing [Rr]un*",
    "*[Cc]losed [Ll]oop [Ss]lew*",
    "[Bb][Aa][Dd]",
    "*[Tt]rain*[Pp][Ee][Cc]*",
    ".thumbs",
]
# Files (any source) never backed up. TheSkyX also saves closed-loop slew frames
# straight into the date folder as "<date>-TSX-CLPA Slew-Light-...".
ALWAYS_EXCLUDE_FILES = [
    "*[Cc][Ll][Pp][Aa] [Ss]lew*",
]

def check_system_tools(check_reports=False, need_rsync=True):
    """Ensure required tools are installed before proceeding."""
    # Ensure system binaries are in PATH, as normal users on Debian
    # often don't have /usr/sbin in their PATH, leading to missing hwinfo.
    for p in ["/usr/sbin", "/sbin"]:
        if p not in os.environ.get("PATH", "").split(os.pathsep):
            os.environ["PATH"] += f"{os.pathsep}{p}"

    tools = ['rsync'] if need_rsync else []
    if check_reports:
        tools.extend(['lshw', 'hwinfo', 'dpkg-query'])
        
    missing = []
    for tool in tools:
        if shutil.which(tool) is None:
            missing.append(tool)
    if missing:
        logger.error(f"Missing required system tools: {', '.join(missing)}")
        logger.error("Please install them before running this script.")
        hint = "apt install lshw hwinfo rsync" if check_reports else "apt install rsync"
        logger.error(f"Hint: {hint}")
        sys.exit(1)
    logger.info("All required system tools found.")

def find_tsx_directories():
    """Heuristic search for TheSkyX data directories."""
    home = Path.home()
    possible_roots = list(home.glob("Software Bisque/TheSkyX*")) + \
                     list(home.glob("Documents/Software Bisque/TheSkyX*")) + \
                     list(home.glob("Library/Application Support/Software Bisque/TheSkyX*"))
    
    if not possible_roots:
        logger.error("Could not find TheSkyX user data directories.")
        logger.error("Please ensure TheSkyX is installed and has been run at least once.")
        sys.exit(1)
    
    # Assume the first matching root that looks like it has data
    tsx_root = possible_roots[0]
    logger.info(f"Detected TheSkyX data root: {tsx_root}")
    
    paths = {
        'root': tsx_root,
        'imager': None,
        'guider': None,
        'calibration': None,
        'logs': []
    }
    
    # Fuzzy heuristic for imager
    for p in list(tsx_root.rglob("*Imager Autosave*")) + list(tsx_root.rglob("Camera AutoSave/Imager")):
        if p.is_dir():
            paths['imager'] = p
            break
            
    # Guider
    # ("Autoguider" is what TheSkyX on Linux names it; it may hold only guiding logs)
    for p in (list(tsx_root.rglob("*Guider Autosave*")) + list(tsx_root.rglob("Camera AutoSave/Guider"))
              + list(tsx_root.rglob("Camera AutoSave/Autoguider"))):
        if p.is_dir():
            paths['guider'] = p
            break
            
    # Calibration library (master darks/biases/flats). The settings snapshot drops
    # all FITS, so without this the masters were not backed up anywhere.
    for name in ("Image Calibration",):
        p = tsx_root / name
        if p.is_dir():
            paths['calibration'] = p

    # Logs
    for log_name in ["Logs", "TPoint", "Guider"]:
        p = tsx_root / log_name
        if p.is_dir():
            paths['logs'].append(p)
    # Console/app logs outside TSX's tree (TSX/KStars/bridge launchers, bridge's own log)
    for d in EXTRA_LOG_DIRS:
        p = Path(d).expanduser()
        if p.is_dir():
            paths['logs'].append(p)

    # KStars (Flatpak): image/log folders synced verbatim -> kstars/data/<name>;
    # config and data roots go into the snapshot
    data = Path(KSTARS_DATA).expanduser()
    paths['kstars'] = [(data / n, f"data/{n}") for n in KSTARS_DATA_VERBATIM if (data / n).is_dir()]
    paths['kstars_config'] = [(p, arc) for p, arc in ((Path(KSTARS_CONFIG).expanduser(), "kstars/config"),
                                                       (data, "kstars/data")) if p.is_dir()]

    return paths

# Ekos capture folders: synced verbatim. Ekos config folders: snapshotted.
# (The KStars Flatpak can only write under ~/Pictures and ~/Documents.)
EKOS_DEFAULT_DIRS = ["~/Pictures/ekos"]
EKOS_CONFIG_DEFAULT_DIRS = ["~/Documents/ekos"]
# Ekos sequence / scheduler files found anywhere under here also go in the snapshot
EKOS_SEQUENCE_SEARCH = "~/Documents"
EKOS_SEQUENCE_PATTERNS = ("*.esq", "*.esl")

# Extra log folders -> logs/<folder name> (skipped if missing). Folder names must not clash
# with TSX's own "Logs", "TPoint", "Guider".
EXTRA_LOG_DIRS = [
    "~/TheSkyX-logs",                  # theskyx-console output
    "~/kstars-logs",                   # kstars-console output
    "~/tsx-ekos-bridge-logs",          # tsx-bridge-console output
    "~/.local/state/tsx-ekos-bridge",  # the bridge's detailed log (every TSX script/reply)
]
# KStars Flatpak settings and data
KSTARS_CONFIG = "~/.var/app/org.kde.kstars/config"
KSTARS_DATA = "~/.var/app/org.kde.kstars/data/kstars"
# Data folders synced verbatim (kstars/data/<name>): Analyze session logs, dark library,
# defect maps. Not in the snapshot.
KSTARS_DATA_VERBATIM = ["analyze", "darks", "defectmaps"]
# Also left out of the snapshot: plate-solving indexes (GBs, re-downloadable),
# crash-report cache, catalogs KStars ships or downloads
KSTARS_SNAPSHOT_SKIP = KSTARS_DATA_VERBATIM + [
    "astrometry", ".sentry-native", "asteroids.bin", "asteroids.dat", "cometels.json.gz",
    "dso_main.kscat"]

# Never in a config snapshot (images belong to the synced folders)
SNAPSHOT_SKIP_EXT = ('.fit', '.fits', '.fts', '.xisf', '.cr2', '.cr3', '.nef', '.arw', '.raw')
SNAPSHOT_SKIP_NAMES = {"__pycache__", ".thumbs"}


def ekos_dest(p):
    """Backup destination for an Ekos folder: ekos/<path relative to home>
    (absolute path without the leading / if it is outside home)."""
    p = Path(p).resolve()
    home = Path.home().resolve()
    rel = p.relative_to(home) if p.is_relative_to(home) else p.relative_to(p.anchor)
    return f"ekos/{rel.as_posix()}"


def find_ekos_directories(requested=None, defaults=EKOS_DEFAULT_DIRS):
    """Ekos folders to back up; existing directories only."""
    explicit = bool(requested)
    found = []
    for d in (requested or defaults):
        p = Path(d).expanduser()
        if p.is_dir():
            if p.resolve() not in [f.resolve() for f in found]:
                found.append(p)
        elif explicit:
            logger.warning(f"Ekos directory not found, skipping: {p}")
    dests = [ekos_dest(p) for p in found]
    for a in dests:   # nested folders would be sent twice
        if any(b != a and b.startswith(a + "/") for b in dests):
            logger.error(f"Ekos directories must not be nested: {[str(p) for p in found]}")
            sys.exit(1)
    return found


def generate_system_reports(temp_dir):
    """Generate hardware and package lists."""
    logger.info("Generating system reports...")
    try:
        with open(temp_dir / "installed_packages.txt", "w") as f:
            subprocess.run(["dpkg-query", "-l"], stdout=f, check=True)
            
        with open(temp_dir / "lshw_report.txt", "w") as f:
            subprocess.run(["lshw"], stdout=f, stderr=subprocess.DEVNULL)
            
        with open(temp_dir / "hwinfo_report.txt", "w") as f:
            subprocess.run(["hwinfo"], stdout=f, stderr=subprocess.DEVNULL)
    except Exception as e:
        logger.error(f"Failed to generate system reports: {e}")
        sys.exit(1)

def _walk_files(root, arc, skip_paths=(), skip_names=()):
    """(file, arcname) for every file under root, minus images, SNAPSHOT_SKIP_NAMES,
    skip_names (file or dir names), skip_paths and ALWAYS_EXCLUDE_DIRS. Sorted, so
    similar files sit together (compresses better)."""
    root = Path(root)
    skip_paths = {Path(p).resolve() for p in skip_paths}
    skip = SNAPSHOT_SKIP_NAMES | set(skip_names)
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        d = Path(dirpath)
        dirnames[:] = sorted(
            n for n in dirnames
            if n not in skip and (d / n).resolve() not in skip_paths
            and not any(fnmatchcase(n, pat) for pat in ALWAYS_EXCLUDE_DIRS))
        for f in sorted(filenames):
            p = d / f
            if (f in skip or f.lower().endswith(SNAPSHOT_SKIP_EXT)
                    or any(fnmatchcase(f, pat) for pat in ALWAYS_EXCLUDE_FILES)
                    or not p.is_file()):
                continue
            out.append((p, f"{arc}/{p.relative_to(root).as_posix()}"))
    return out


def snapshot_entries(tsx_paths, temp_dir=None):
    """Everything that goes into the config snapshot: list of (file, arcname)."""
    entries = []
    root = tsx_paths['root']
    if root.exists():
        # Images live in Camera AutoSave; Logs/Guider are synced verbatim. TPoint (models)
        # is synced as a log folder too, but stays in the snapshot.
        skip = [root / "Camera AutoSave", root / "Logs", root / "Guider"]
        skip += [p for p in (tsx_paths['imager'], tsx_paths['guider']) if p]
        entries += _walk_files(root, "TheSkyX_Config", skip_paths=skip)
    for p, arc in tsx_paths.get('kstars_config', []):
        entries += _walk_files(p, arc, skip_names=KSTARS_SNAPSHOT_SKIP)
    for d in tsx_paths.get('ekos_config', []):
        entries += _walk_files(d, ekos_dest(d))
    # Loose sequence/scheduler files elsewhere under ~/Documents
    seq_root = Path(EKOS_SEQUENCE_SEARCH).expanduser()
    have = {p.resolve() for p, _ in entries}
    if seq_root.is_dir():
        for pat in EKOS_SEQUENCE_PATTERNS:
            for p in sorted(seq_root.rglob(pat)):
                if p.is_file() and p.resolve() not in have:
                    have.add(p.resolve())
                    entries.append((p, ekos_dest(p)))
    udev = Path("/etc/udev/rules.d")
    if udev.is_dir():
        entries += _walk_files(udev, "udev_rules.d")
    if temp_dir:
        for report in ["installed_packages.txt", "lshw_report.txt", "hwinfo_report.txt"]:
            r = temp_dir / report
            if r.exists():
                entries.append((r, report))
    return entries


def create_settings_archive(tsx_paths, temp_dir):
    """A new point-in-time config snapshot (tar.xz, xz -9e) for this run."""
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    archive_path = temp_dir / f"config_snapshot_{timestamp}.tar.xz"
    entries = snapshot_entries(tsx_paths, temp_dir)
    raw = sum(p.stat().st_size for p, _ in entries)
    logger.info(f"Creating config snapshot {archive_path.name}: {len(entries)} files, "
                f"{raw / (1024*1024):.1f} MiB before compression (xz -9e, may take a moment)...")
    try:
        with tarfile.open(archive_path, "w:xz", preset=9 | lzma.PRESET_EXTREME) as tar:
            for p, arc in entries:
                try:
                    tar.add(p, arcname=arc, recursive=False)
                except (PermissionError, FileNotFoundError) as e:
                    logger.warning(f"Skipping {p}: {e}")
    except Exception as e:
        logger.error(f"Failed to create archive: {e}")
        sys.exit(1)
    logger.info(f"Snapshot is {archive_path.stat().st_size / (1024*1024):.2f} MiB.")
    return archive_path

def stage_for_rsync(tsx_paths, archive_path, temp_dir):
    """Create a symlinked structure in /tmp for a single rsync run."""
    staging_dir = temp_dir / "rsync_staging"
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
        
    staging_dir.mkdir()
    
    images_dir = staging_dir / "images"
    images_dir.mkdir()
    
    if tsx_paths['imager']:
        (images_dir / "main_imager").symlink_to(tsx_paths['imager'])
    else:
        logger.warning("No main imager directory found to stage.")
    
    if tsx_paths['guider']:
        (images_dir / "guider").symlink_to(tsx_paths['guider'])

    for d in tsx_paths.get('ekos', []):
        link = staging_dir / ekos_dest(d)
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(d)

    if tsx_paths['calibration']:
        cal_dir = staging_dir / "calibration"
        cal_dir.mkdir()
        (cal_dir / tsx_paths['calibration'].name).symlink_to(tsx_paths['calibration'])

    if tsx_paths['logs']:
        logs_dir = staging_dir / "logs"
        logs_dir.mkdir()
        for log_dir in tsx_paths['logs']:
            (logs_dir / log_dir.name).symlink_to(log_dir)

    for d, dest in tsx_paths.get('kstars', []):
        link = staging_dir / "kstars" / dest
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(d)

    snapshots_dir = staging_dir / "snapshots"
    snapshots_dir.mkdir()
    (snapshots_dir / archive_path.name).symlink_to(archive_path)
    
    return staging_dir

def run_rsync(staging_dir, remote, dest_path):
    """Execute the single rsync process."""
    hostname = socket.gethostname()
    remote_dest = f"{remote}:{dest_path}/{hostname}/"
    
    logger.info(f"Starting single rsync transfer to {remote_dest}")
    logger.info("You may be prompted for your SSH password if keys are not configured.")
    
    cmd = [
        "rsync",
        "-avhL",             # Archive, verbose, human-readable, copy-links
        "--checksum",        # Use checksums instead of mod-time & size
        "--partial",         # Keep partially transferred files
        "--info=progress2",  # Overall progress and throughput
        # Never-backed-up directories, anywhere (trailing / = directories only)
        *[arg for d in ALWAYS_EXCLUDE_DIRS for arg in ("--exclude", d + "/")],
        *[arg for f in ALWAYS_EXCLUDE_FILES for arg in ("--exclude", f)],
        # Guider: everything is kept (calibration frames, manual captures, logs);
        # TheSkyX doesn't autosave autoguiding-loop frames there.
        
        # Exclusions for the main imager (using ** to match within date subdirectories)
        "--exclude", "images/main_imager/**/*@Focus*",
        "--exclude", "images/main_imager/**/*Focus*",
        "--exclude", "images/main_imager/**/*Closed Loop Slews*",
        "--exclude", "images/main_imager/**/*Automated Pointing Run*",
        "--exclude", "images/main_imager/**/*Guide*",
                str(staging_dir) + "/",
        remote_dest
    ]
    
    logger.info(f"Executing: {' '.join(cmd)}")
    
    try:
        subprocess.run(cmd, check=True)
        logger.info("✅ Rsync transfer completed successfully.")
    except subprocess.CalledProcessError as e:
        logger.error(f"❌ Rsync transfer failed with exit code {e.returncode}")
        sys.exit(e.returncode)
    except KeyboardInterrupt:
        logger.error("\n❌ Transfer interrupted by user.")
        sys.exit(1)

RC_REPO = "git+https://github.com/2bitoperations/rsync-commander"

# Same selection as the rsync filter rules in run_rsync(), in rsync-commander's
# profile syntax (patterns without '/' match names at any depth).
ALWAYS_FILTER = ([f"- {d}/" for d in ALWAYS_EXCLUDE_DIRS]
                 + [f"- {f}" for f in ALWAYS_EXCLUDE_FILES])
MAIN_IMAGER_EXCLUDES = ["*@Focus*", "*Focus*", "*Closed Loop Slews*",
                        "*Automated Pointing Run*", "*Guide*"]
# Guider: keep everything (darks/biases/flats, manually captured frames, guiding
# logs), minus the ALWAYS rules. Months of autoguiding left only logs in the
# Autoguider folder, i.e. TheSkyX doesn't autosave guide-loop frames, so anything
# that lands there was captured on purpose.


def find_uv():
    for cand in (shutil.which("uv"), Path.home() / ".local/bin/uv", Path.home() / ".cargo/bin/uv",
                 "/usr/local/bin/uv", "/opt/homebrew/bin/uv"):
        if cand and Path(cand).is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def rsync_commander_cmd(ref="main", update=False):
    """Command prefix that runs rsync-commander, fetching it if needed.
    Returns None if it can't be made available."""
    uv = find_uv()
    if not uv:
        logger.warning("uv not found: cannot fetch rsync-commander.")
        return None
    local = os.environ.get("RC_COMMANDER_DIR")
    if local:
        cmd = [uv, "run", "--project", local, "--no-group", "gui", "--no-group", "dev",
               "rsync-commander"]
        check = cmd
    else:
        cmd = [uv, "tool", "run", "--from", f"{RC_REPO}@{ref}", "rsync-commander"]
        # --update-commander: refresh once here; the real run then uses the new cache
        check = cmd[:3] + (["--refresh-package", "rsync-commander"] if update else []) + cmd[3:]
    logger.info("Fetching/checking rsync-commander (cached after the first run)...")
    try:
        subprocess.run(check + ["batch", "--help"], check=True, stdout=subprocess.DEVNULL,
                       timeout=900)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
        logger.warning(f"Could not fetch/run rsync-commander: {e}")
        return None
    return cmd


def _toml_str(s):
    # JSON string escapes are valid TOML basic-string escapes
    return json.dumps(str(s), ensure_ascii=False)


def _toml_list(items):
    return "[" + ", ".join(_toml_str(i) for i in items) + "]"


def write_profile(tsx_paths, archive_path, remote, dest_path, temp_dir, args):
    """An rsync-commander batch profile mirroring the rsync staging tree."""
    hostname = socket.gethostname()  # same destination dir name as the rsync engine
    lines = [
        "# generated by backup_observatory.py",
        f"dest = {_toml_str(f'{remote}:{dest_path}/{hostname}')}",
        'ssh_mux = "auto"',
        "",
        "[options]",
        f"workers = {int(args.workers)}",
        "checksum = true",
        f"compression = {_toml_str(args.compression)}",
        "",
    ]

    def source(path, to, extra=()):
        lines.extend(["[[source]]", f"path = {_toml_str(path)}", f"to = {_toml_str(to)}",
                      "follow_symlinks = true", *extra, ""])

    if tsx_paths['imager']:
        source(tsx_paths['imager'], "images/main_imager",
               [f"filter = {_toml_list(ALWAYS_FILTER)}",
                f"exclude = {_toml_list(MAIN_IMAGER_EXCLUDES)}"])
    else:
        logger.warning("No main imager directory found to back up.")
    if tsx_paths['guider']:
        source(tsx_paths['guider'], "images/guider", [f"filter = {_toml_list(ALWAYS_FILTER)}"])
    for d in tsx_paths.get('ekos', []):
        source(d, ekos_dest(d), [f"filter = {_toml_list(ALWAYS_FILTER)}"])
    if tsx_paths['calibration']:
        source(tsx_paths['calibration'], f"calibration/{tsx_paths['calibration'].name}",
               [f"filter = {_toml_list(ALWAYS_FILTER)}"])
    for log_dir in tsx_paths['logs']:
        source(log_dir, f"logs/{log_dir.name}", [f"filter = {_toml_list(ALWAYS_FILTER)}"])
    for d, dest in tsx_paths.get('kstars', []):
        source(d, f"kstars/{dest}", [f"filter = {_toml_list(ALWAYS_FILTER)}"])
    if archive_path:
        source(archive_path, f"snapshots/{archive_path.name}")
    profile = temp_dir / "observatory-profile.toml"
    profile.write_text("\n".join(lines))
    return profile


def run_rsync_commander(cmd, profile, dry_run=False):
    run = cmd + ["batch", str(profile), "--interval", "15"]
    if dry_run:
        run.append("--dry-run")
    logger.info(f"Executing: {' '.join(run)}")
    try:
        r = subprocess.run(run)
    except KeyboardInterrupt:
        logger.error("\n❌ Transfer interrupted by user (partial files are kept for resume).")
        sys.exit(1)
    if r.returncode == 0:
        logger.info("✅ rsync-commander transfer completed successfully.")
    else:
        logger.error(f"❌ rsync-commander failed with exit code {r.returncode}")
        sys.exit(r.returncode)


def preview_archive(tsx_paths):
    """Preview the files and sizes that will go into the config snapshot."""
    logger.info("--- Config Snapshot Preview ---")
    entries = [(arc, p.stat().st_size) for p, arc in snapshot_entries(tsx_paths)]
    groups = {}
    for arc, size in entries:
        top = "/".join(arc.split("/")[:2]) if arc.startswith(("kstars/", "ekos/")) else arc.split("/")[0]
        n, t = groups.get(top, (0, 0))
        groups[top] = (n + 1, t + size)
    for top, (n, t) in sorted(groups.items()):
        logger.info(f"  {t / (1024*1024):>8.2f} MiB  {n:>5} files  {top}")
    total = sum(size for _, size in entries)
    logger.info(f"Total: {len(entries)} files, {total / (1024*1024):.2f} MiB before compression")
    if entries:
        logger.info("Top 20 largest files:")
        for arc, size in sorted(entries, key=lambda x: x[1], reverse=True)[:20]:
            logger.info(f"  {size / (1024*1024):>7.2f} MiB - {arc}")
    sys.exit(0)

def main():
    parser = argparse.ArgumentParser(description="TheSkyX Observatory Backup Script")
    parser.add_argument("--remote", default="armalota@devnull", help="SSH remote user@host (default: armalota@devnull)")
    parser.add_argument("--dest-path", default="/volume1/temp/actually-temp", help="Destination base path on remote (default: /volume1/temp/actually-temp)")
    parser.add_argument("--detect-paths", action="store_true", help="Run path detection heuristics and exit")
    parser.add_argument("--preview-archive", action="store_true", help="Preview the files and sizes to be archived and exit")
    parser.add_argument("--system-reports", action="store_true", help="Generate hardware and package lists (requires lshw, hwinfo, dpkg-query)")
    parser.add_argument("--engine", choices=["auto", "commander", "rsync"], default="auto",
                        help="auto (default): rsync-commander, falling back to rsync if it can't be fetched; "
                             "commander: rsync-commander only; rsync: the classic single rsync run")
    parser.add_argument("--commander-ref", default="main",
                        help="git branch/tag/commit of rsync-commander to use (default: main)")
    parser.add_argument("--update-commander", action="store_true",
                        help="re-fetch rsync-commander instead of using the cached copy")
    parser.add_argument("--workers", type=int, default=4, help="parallel streams (rsync-commander)")
    parser.add_argument("--compression", choices=["zstd", "gzip", "none"], default="zstd",
                        help="wire compression (rsync-commander; default zstd)")
    parser.add_argument("--dry-run", action="store_true",
                        help="build the archive and list what would be sent, transfer nothing (rsync-commander)")
    parser.add_argument("--ekos-dir", action="append", metavar="DIR",
                        help="Ekos capture folder, synced verbatim to ekos/<path relative to home>; "
                             f"repeatable, replaces the default ({', '.join(EKOS_DEFAULT_DIRS)})")
    parser.add_argument("--ekos-config-dir", action="append", metavar="DIR",
                        help="Ekos config folder (sequences, scheduler jobs), put in every config "
                             "snapshot as ekos/<path relative to home>; repeatable, replaces the "
                             f"default ({', '.join(EKOS_CONFIG_DEFAULT_DIRS)})")

    args = parser.parse_args()
    
    logger.info("Initializing Observatory Backup")
    
    commander = None
    if not args.detect_paths and not args.preview_archive:
        if args.engine in ("auto", "commander"):
            commander = rsync_commander_cmd(args.commander_ref, args.update_commander)
            if commander is None:
                if args.engine == "commander":
                    logger.error("rsync-commander is not available (see above).")
                    sys.exit(1)
                logger.warning("Falling back to the classic rsync engine.")
        if commander is None and args.dry_run:
            logger.error("--dry-run needs rsync-commander.")
            sys.exit(1)
        check_system_tools(check_reports=args.system_reports, need_rsync=commander is None)
    
    tsx_paths = find_tsx_directories()
    tsx_paths['ekos'] = find_ekos_directories(args.ekos_dir)
    tsx_paths['ekos_config'] = find_ekos_directories(args.ekos_config_dir, EKOS_CONFIG_DEFAULT_DIRS)

    if args.detect_paths:
        logger.info("--- Path Detection Results ---")
        logger.info(f"Root:   {tsx_paths['root']}")
        logger.info(f"Imager: {tsx_paths['imager']}")
        logger.info(f"Guider: {tsx_paths['guider']}")
        logger.info(f"Calibration library: {tsx_paths['calibration']}")
        logger.info(f"Ekos captures: {', '.join(str(p) for p in tsx_paths['ekos']) or 'None'}")
        logger.info(f"Ekos config (snapshot): {', '.join(str(p) for p in tsx_paths['ekos_config']) or 'None'}")
        logger.info(f"KStars (synced): {', '.join(f'{p} -> kstars/{d}' for p, d in tsx_paths['kstars']) or 'None'}")
        logger.info(f"KStars (snapshot): {', '.join(str(p) for p, _ in tsx_paths['kstars_config']) or 'None'}")
        logger.info(f"Logs:   {', '.join(str(p) for p in tsx_paths['logs']) if tsx_paths['logs'] else 'None'}")
        
        if not tsx_paths['imager'] or not tsx_paths['guider']:
            logger.warning("Could not find some expected directories. You may need to take images first.")
        sys.exit(0)
        
    if args.preview_archive:
        preview_archive(tsx_paths)
        
    temp_dir = Path("/tmp/tsx_backup_run")
    temp_dir.mkdir(exist_ok=True)
    
    try:
        if args.system_reports:
            generate_system_reports(temp_dir)
        archive_path = create_settings_archive(tsx_paths, temp_dir)
        if commander:
            profile = write_profile(tsx_paths, archive_path, args.remote, args.dest_path,
                                    temp_dir, args)
            run_rsync_commander(commander, profile, dry_run=args.dry_run)
        else:
            staging_dir = stage_for_rsync(tsx_paths, archive_path, temp_dir)
            run_rsync(staging_dir, args.remote, args.dest_path)
    finally:
        logger.info("Cleaning up temporary staging files...")
        shutil.rmtree(temp_dir, ignore_errors=True)

if __name__ == "__main__":
    main()
