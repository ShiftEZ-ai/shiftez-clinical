#!/usr/bin/env python3
"""Scheduled PostgreSQL backup: pg_dump custom archive, verify, sha256, prune.

Logical nightly snapshots only (RPO = schedule interval); not WAL/PITR.
Settings: DATABASE_URL or DATABASE_URL_FILE, ROTA_BACKUP_DIR,
ROTA_BACKUP_KEEP_DAILY (default 7), ROTA_BACKUP_KEEP_WEEKLY (default 4),
ROTA_BACKUP_KEEP_ALL_DAYS (default 7): every archive of the last N days is kept, so a pre-deploy backup
(scripts/deploy.sh) survives even when a later run on the same day would otherwise replace it.
Optional pull spool: ROTA_BACKUP_OFFHOST_SPOOL, ROTA_BACKUP_GPG_HOME and ROTA_BACKUP_GPG_RECIPIENT.
"""
import argparse
from contextlib import contextmanager
import ctypes
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from typing import NamedTuple
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.api.settings import secret_from_env
from scripts.backup import (
    ArchiveError, backup, checksum_line, checksum_path, gpg_archive, recorded_checksum, reserve, sha256,
)

NAME=re.compile(r'rota-([0-9]{8}T[0-9]{6}Z)\.dump')
ENCRYPTED_NAME = re.compile(NAME.pattern + r'\.gpg')
STAMP='%Y%m%dT%H%M%SZ'

def archives(directory:Path, pattern=NAME):
    """(timestamp, path) newest first; only names this job writes are ever touched."""
    found = []
    for path in directory.iterdir():
        if match := pattern.fullmatch(path.name):
            try:
                stamp = datetime.strptime(match[1], STAMP).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            found.append((stamp, path))
    return sorted(found, reverse=True)

def keep_set(found,keep_daily:int,keep_weekly:int,keep_all_days:int=0):
    """Every archive of the newest K days, plus the newest of each of the latest N days and M ISO weeks."""
    keep,days,weeks=set(),set(),set()
    for stamp,path in found:
        if found[0][0]-stamp<timedelta(days=keep_all_days):keep.add(path)
        day,week=stamp.date(),stamp.isocalendar()[:2]
        if day not in days and len(days)<keep_daily:days.add(day);keep.add(path)
        if week not in weeks and len(weeks)<keep_weekly:weeks.add(week);keep.add(path)
    return keep

def companions(path:Path):
    return [path,path.with_name(path.name+'.manifest.json'),checksum_path(path)]

VALID_ARCHIVE = 'valid'
INVALID_ARCHIVE = 'invalid'
UNKNOWN_ARCHIVE = 'unknown'

class StableStat(NamedTuple):
    st_dev: int
    st_ino: int
    st_size: int
    st_mtime_ns: int
    st_ctime_ns: int

def stable_stat(path: Path):
    info = path.lstat()
    return StableStat(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

def archive_state(path: Path):
    """Classify an archive without deleting files whose state may be transient."""
    manifest = path.with_name(path.name + '.manifest.json')
    marker = checksum_path(path)
    try:
        before = tuple(stable_stat(item) for item in (path, manifest, marker))
        if any(not stat.S_ISREG(item.lstat().st_mode) for item in (path, manifest, marker)):
            return UNKNOWN_ARCHIVE
        size = before[0].st_size
        if not size:
            return INVALID_ARCHIVE
        marker_data = marker.read_bytes()
        manifest_data = manifest.read_bytes()
        if not marker_data or not manifest_data:
            return UNKNOWN_ARCHIVE
        digest = recorded_checksum(path)
        actual = sha256(path)
        try:
            metadata = json.loads(manifest_data)
        except (TypeError, ValueError, json.JSONDecodeError):
            metadata = None
        after = tuple(stable_stat(item) for item in (path, manifest, marker))
        if before != after:
            return UNKNOWN_ARCHIVE
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return UNKNOWN_ARCHIVE
    if actual != digest or digest is None or not isinstance(metadata, dict):
        return INVALID_ARCHIVE
    if metadata.get('sha256') != digest or metadata.get('bytes') != size:
        return INVALID_ARCHIVE
    return VALID_ARCHIVE

def valid_archive(path: Path):
    return archive_state(path) == VALID_ARCHIVE

def retention_archives(directory: Path):
    return [(stamp, path) for stamp, path in archives(directory) if valid_archive(path)]

def prune(directory:Path,keep_daily:int,keep_weekly:int,keep_all_days:int=0,*,current:Path|None=None):
    if keep_daily<1:raise ValueError('Keep at least one daily backup')
    found=archives(directory)
    states={path:archive_state(path) for _,path in found}
    keep=keep_set([(stamp,path) for stamp,path in found if states[path] == VALID_ARCHIVE],
                  keep_daily,keep_weekly,keep_all_days)
    if keep_all_days and found:
        anchor=found[0][0]
        keep.update(path for stamp,path in found
                    if anchor-stamp < timedelta(days=keep_all_days))
    removed=[]
    for _,path in found:
        if (path != current and path not in keep and
                states[path] != UNKNOWN_ARCHIVE):
            for item in companions(path):item.unlink(missing_ok=True)
            removed.append(path.name)
    return removed

def verify(path:Path):
    # pg_restore --list reads the archive TOC without a database: catches truncated/corrupt dumps.
    listing=subprocess.run(['pg_restore','--list',str(path)],env={k:v for k,v in os.environ.items() if k in ('PATH','SYSTEMROOT','LANG')},capture_output=True,text=True,check=True,timeout=600)
    entries=sum(1 for line in listing.stdout.splitlines() if line and not line.startswith(';'))
    if not entries:raise RuntimeError('Backup archive lists no entries')
    return entries


def prune_spool(spool: Path, directory_fd: int, published: Path, retention: tuple[int, int, int]):
    found = []
    for stamp, archive in archives(spool, ENCRYPTED_NAME):
        if not archive.is_symlink() and archive.is_file() and (digest := recorded_checksum(archive)):
            found.append((stamp, archive, digest))

    keep = keep_set([(stamp, path) for stamp, path, _ in found], *retention)
    # Clock skew can place the new publication behind another valid copy. Preserve both.
    keep.add(published)
    for _, archive, digest in found:
        if archive == published or sha256(archive) == digest:
            keep.add(archive)
            break
    removed = [archive for _, archive, _ in found if archive not in keep]
    if removed:
        for archive in removed:
            checksum_path(archive).unlink()
        os.fsync(directory_fd)
        for archive in removed:
            archive.unlink()
        os.fsync(directory_fd)


def rename_new(directory_fd: int, source: str, target: str):
    """An existence check followed by ordinary rename could replace a late arrival."""
    renameat2 = getattr(ctypes.CDLL(None, use_errno=True), 'renameat2', None)
    if renameat2 is None:
        raise ArchiveError('Off-host publication requires renameat2 with RENAME_NOREPLACE')
    if renameat2(directory_fd, os.fsencode(source), directory_fd, os.fsencode(target), 1):  # RENAME_NOREPLACE
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


@contextmanager
def publish_file(directory_fd: int, name: str):
    partial = name + '.partial'
    fd = os.open(partial, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory_fd)
    try:
        with os.fdopen(fd, 'w+b') as output:
            yield output
            output.flush()
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_size:
                raise ArchiveError('Expected a nonempty single-link regular file in the off-host spool')
            os.fchmod(fd, 0o400)
            os.fsync(fd)
        rename_new(directory_fd, partial, name)
    except BaseException:
        os.unlink(partial, dir_fd=directory_fd)
        raise
    os.fsync(directory_fd)


def publish_offhost(local: Path, spool: Path, home: Path | None, recipient: str | None,
                    retention: tuple[int, int, int]) -> str:
    import fcntl

    if not recipient:
        raise ArchiveError('Set ROTA_BACKUP_GPG_RECIPIENT to a full uppercase encryption fingerprint')
    if home is None or not home.is_dir():
        raise ArchiveError('Set ROTA_BACKUP_GPG_HOME to a dedicated public keyring directory')
    spool_path, home_path = spool.resolve(), home.resolve()
    if spool.absolute() != spool_path:
        raise ArchiveError('Use a real directory path for ROTA_BACKUP_OFFHOST_SPOOL')
    if home_path.is_relative_to(spool_path) or spool_path.is_relative_to(home_path):
        raise ArchiveError('Keep the public keyring outside ROTA_BACKUP_OFFHOST_SPOOL')

    spool.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory_fd = os.open(spool, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        metadata = os.fstat(directory_fd)
        if not metadata.st_uid or metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) != 0o700:
            raise ArchiveError('The non-root backup job must own ROTA_BACKUP_OFFHOST_SPOOL with mode 0700')
        # Serialize publication and retention on the same spool inode.
        try:
            fcntl.flock(directory_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ArchiveError('Another backup job is writing to the off-host spool') from None

        archive = spool / (local.name + '.gpg')
        marker = checksum_path(archive)
        if any(path.exists() or path.is_symlink() for path in (archive, marker)):
            raise ArchiveError('The off-host archive or completion marker already exists')
        with publish_file(directory_fd, archive.name) as output:
            with local.open('rb') as source:
                gpg_archive(source, output, home, recipient=recipient)
            output.seek(0)
            digest = hashlib.file_digest(output, 'sha256').hexdigest()
        with publish_file(directory_fd, marker.name) as output:
            output.write(checksum_line(archive, digest))
        prune_spool(spool, directory_fd, archive, retention)
        return archive.name
    finally:
        os.close(directory_fd)


def run(url:str,directory:Path,keep_daily:int,keep_weekly:int,now=None,keep_all_days:int=0, *,
        offhost_spool: Path | None = None, gpg_home: Path | None = None, recipient: str | None = None):
    if offhost_spool is not None:
        local_path, spool_path = directory.resolve(), offhost_spool.resolve()
        if spool_path.is_relative_to(local_path) or local_path.is_relative_to(spool_path):
            raise ArchiveError('Use separate directories for ROTA_BACKUP_OFFHOST_SPOOL and ROTA_BACKUP_DIR')
    directory.mkdir(parents=True,exist_ok=True,mode=0o700)
    stamp = now or datetime.now(timezone.utc)
    stamp = stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp.astimezone(timezone.utc)
    target=directory/f"rota-{stamp.strftime(STAMP)}.dump"
    if any(item.exists() or item.is_symlink() for item in companions(target)):
        raise FileExistsError('Backup or companion already exists; choose a new timestamp')
    # Claim this stamp before cleanup so a competing job cannot remove the winner.
    checksum=reserve(checksum_path(target))
    try:
        with checksum:
            manifest=backup(url,target)
            entries=verify(target)
            digest=sha256(target)
            if digest!=manifest['sha256']:raise RuntimeError('Archive changed after it was written')
            # sha256sum -c format, so off-server copies can be checked with standard tools.
            checksum.write(checksum_line(target, digest))
    except BaseException:
        for item in companions(target):item.unlink(missing_ok=True)
        raise
    # Prune only after this run succeeded, so a failing job never eats good backups.
    retention = (keep_daily, keep_weekly, keep_all_days)
    offhost = {}
    if offhost_spool is None and (gpg_home is not None or recipient is not None):
        raise ArchiveError('Set ROTA_BACKUP_OFFHOST_SPOOL for encrypted backups')
    if offhost_spool is not None:
        if keep_daily < 1:
            raise ValueError('Keep at least one daily backup')
        offhost['offhost_archive'] = publish_offhost(target, offhost_spool, gpg_home, recipient, retention)
    removed=prune(directory,keep_daily,keep_weekly,keep_all_days,current=target)
    return {'ok':True,'archive':target.name,'bytes':manifest['bytes'],'sha256':digest,'toc_entries':entries,'pruned':removed,**offhost}

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory',type=Path,default=os.getenv('ROTA_BACKUP_DIR'))
    parser.add_argument('--keep-daily',type=int,default=int(os.getenv('ROTA_BACKUP_KEEP_DAILY','7')))
    parser.add_argument('--keep-weekly',type=int,default=int(os.getenv('ROTA_BACKUP_KEEP_WEEKLY','4')))
    parser.add_argument('--keep-all-days',type=int,default=int(os.getenv('ROTA_BACKUP_KEEP_ALL_DAYS','7')))
    parser.add_argument('--offhost-spool', type=Path, default=os.getenv('ROTA_BACKUP_OFFHOST_SPOOL') or None)
    parser.add_argument('--gpg-home', type=Path, default=os.getenv('ROTA_BACKUP_GPG_HOME') or None)
    parser.add_argument('--recipient', action='append', default=[])
    args=parser.parse_args()
    if 'ROTA_BACKUP_GPG_RECIPIENT' in os.environ:
        args.recipient.append(os.environ['ROTA_BACKUP_GPG_RECIPIENT'])
    if len(args.recipient) > 1:
        parser.error('Configure one encryption recipient using the environment or --recipient')
    url=secret_from_env('DATABASE_URL')
    if not url or not args.directory:parser.error('Set DATABASE_URL(_FILE) and ROTA_BACKUP_DIR (or --directory)')
    try:
        result=run(url,args.directory,args.keep_daily,args.keep_weekly,keep_all_days=args.keep_all_days,
                   offhost_spool=args.offhost_spool,gpg_home=args.gpg_home,recipient=next(iter(args.recipient), None))
    except ArchiveError as exc:
        print(json.dumps({'ok':False,'error':str(exc)}));raise SystemExit(1)
    except subprocess.CalledProcessError as exc:
        print(json.dumps({'ok':False,'error':'database utility failed','command':exc.cmd[0],'exit':exc.returncode}));raise SystemExit(1)
    except Exception as exc:
        print(json.dumps({'ok':False,'error':type(exc).__name__}));raise SystemExit(1)
    print(json.dumps(result))
if __name__=='__main__':main()
