"""Scheduled backup job and restore drill without a real PostgreSQL server."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import pytest
from sqlalchemy import text
from apps.api.schema import supported_revision
from scripts import backup, backup_job, restore_drill

URL='postgresql+psycopg://rota:s3cret-pw@127.0.0.1:5432/rota'

def touch_archive(directory,stamp):
    path=directory/f"rota-{stamp.strftime(backup_job.STAMP)}.dump"
    path.write_bytes(b'synthetic archive')
    digest=backup_job.sha256(path)
    path.with_name(path.name+'.manifest.json').write_text(json.dumps({'sha256':digest,'bytes':path.stat().st_size}))
    backup_job.checksum_path(path).write_bytes(backup_job.checksum_line(path,digest))
    return path

def test_retention_keeps_latest_daily_and_weekly_and_ignores_foreign_files(tmp_path):
    start=datetime(2026,9,26,2,tzinfo=timezone.utc)
    made=[touch_archive(tmp_path,start-timedelta(days=d)) for d in range(60)]
    extra=touch_archive(tmp_path,start-timedelta(hours=1))  # second run on the same day: older one goes
    (tmp_path/'notes.dump').write_text('keep');(tmp_path/'rota-bad.dump').write_text('keep')
    removed=backup_job.prune(tmp_path,7,4)
    left={p.name for _,p in backup_job.archives(tmp_path)}
    assert {p.name for p in made[:7]}<=left and extra.name not in left and len(left)==9  # 7 daily + 2 older weekly
    assert len(removed)==52 and not any((tmp_path/n).exists() or (tmp_path/(n+'.sha256')).exists() for n in removed)
    assert (tmp_path/'notes.dump').exists() and (tmp_path/'rota-bad.dump').exists()
    with pytest.raises(ValueError):backup_job.prune(tmp_path,0,4)

def test_retention_ignores_broken_newest_weekly_archive(tmp_path):
    older=datetime(2026,9,20,2,tzinfo=timezone.utc)
    valid=touch_archive(tmp_path,older)
    broken=touch_archive(tmp_path,older+timedelta(days=7))
    broken.write_bytes(b'corrupt archive')

    removed=backup_job.prune(tmp_path,1,1)

    assert valid.exists()
    assert broken.name in removed
    assert all(not item.exists() for item in backup_job.companions(broken))

def test_retention_preserves_unreadable_archive_on_transient_read_error(tmp_path,monkeypatch):
    older=datetime(2026,9,20,2,tzinfo=timezone.utc)
    valid=touch_archive(tmp_path,older)
    unreadable=touch_archive(tmp_path,older+timedelta(days=1))
    real_sha256=backup_job.sha256

    def read_archive(path):
        if path == unreadable:
            raise OSError('synthetic concurrent read error')
        return real_sha256(path)

    monkeypatch.setattr(backup_job,'sha256',read_archive)
    removed=backup_job.prune(tmp_path,1,1)

    assert valid.exists() and unreadable.exists()
    assert unreadable.name not in removed

def test_retention_preserves_incomplete_archive_in_safety_window(tmp_path):
    older=datetime(2026,9,20,2,tzinfo=timezone.utc)
    valid=touch_archive(tmp_path,older)
    incomplete=touch_archive(tmp_path,older+timedelta(days=1))
    backup_job.checksum_path(incomplete).unlink()

    removed=backup_job.prune(tmp_path,1,1,keep_all_days=7)

    assert valid.exists() and incomplete.exists()
    assert incomplete.name not in removed

def test_retention_prunes_stable_malformed_companions(tmp_path):
    older=datetime(2026,9,20,2,tzinfo=timezone.utc)
    valid=touch_archive(tmp_path,older)
    malformed=touch_archive(tmp_path,older+timedelta(days=1))
    backup_job.checksum_path(malformed).write_text('placeholder checksum')
    malformed.with_name(malformed.name+'.manifest.json').write_text('placeholder manifest')

    removed=backup_job.prune(tmp_path,1,1)

    assert valid.exists()
    assert malformed.name in removed
    assert all(not item.exists() for item in backup_job.companions(malformed))

def fake_utilities(listing='1; 2 TABLE public identities rota\n',fail=None):
    def run(argv,**kw):
        if argv[0]==fail:raise subprocess.CalledProcessError(1,argv)
        if argv[0]=='pg_dump':kw['stdout'].write(b'PGDMP fake archive');return subprocess.CompletedProcess(argv,0)
        assert argv[:2]==['pg_restore','--list'] and 'PGPASSFILE' not in kw['env']
        return subprocess.CompletedProcess(argv,0,listing,'')
    return run

def test_job_writes_verified_archive_sha_and_prunes(tmp_path,monkeypatch):
    monkeypatch.setattr(subprocess,'run',fake_utilities())
    old=touch_archive(tmp_path,datetime(2026,1,1,tzinfo=timezone.utc))
    result=backup_job.run(URL,tmp_path,1,0,now=datetime(2026,9,26,2,tzinfo=timezone.utc))
    archive=tmp_path/'rota-20260926T020000Z.dump'
    assert result['archive']==archive.name and result['toc_entries']==1 and result['pruned']==[old.name]
    assert (tmp_path/(archive.name+'.sha256')).read_text()==f"{result['sha256']}  {archive.name}\n"
    assert json.loads((tmp_path/(archive.name+'.manifest.json')).read_text())['sha256']==result['sha256']
    assert 's3cret' not in json.dumps(result)

@pytest.mark.parametrize('suffix',[None,'','.manifest.json','.sha256','overlap'],ids=['complete','archive','manifest','checksum','overlap'])
def test_same_second_collision_preserves_existing_backup(tmp_path,monkeypatch,suffix):
    monkeypatch.setattr(subprocess,'run',fake_utilities())
    stamp=datetime(2026,9,26,2,tzinfo=timezone.utc)
    result=backup_job.run(URL,tmp_path,1,0,now=stamp)
    archive=tmp_path/result['archive']
    if suffix not in (None,'overlap'):
        for item in backup_job.companions(archive):
            if item.name!=archive.name+suffix:item.unlink()
    touch_archive(tmp_path,datetime(2026,1,1,tzinfo=timezone.utc))
    before={p.name:p.read_bytes() for p in tmp_path.iterdir()}
    if suffix=='overlap':
        winner={item:item.read_bytes() for item in backup_job.companions(archive)}
        for item in winner:item.unlink()
        reserve=backup_job.reserve
        def claim_after_winner(path):
            # Finish the winner between the existence check and the exclusive claim.
            for item,data in winner.items():item.write_bytes(data)
            return reserve(path)
        monkeypatch.setattr(backup_job,'reserve',claim_after_winner)
    with pytest.raises(FileExistsError):backup_job.run(URL,tmp_path,1,0,now=stamp)
    assert {p.name:p.read_bytes() for p in tmp_path.iterdir()}==before

@pytest.mark.parametrize('fake',[fake_utilities(fail='pg_restore'),fake_utilities(listing=';\n; header only\n')])
def test_failed_verification_removes_partial_output_and_prunes_nothing(tmp_path,monkeypatch,fake):
    monkeypatch.setattr(subprocess,'run',fake)
    old=touch_archive(tmp_path,datetime(2026,1,1,tzinfo=timezone.utc))
    with pytest.raises((subprocess.CalledProcessError,RuntimeError)):backup_job.run(URL,tmp_path,1,0)
    assert sorted(p.name for p in tmp_path.iterdir())==sorted(p.name for p in backup_job.companions(old))

def test_drill_refuses_source_and_reports_head(tmp_path,monkeypatch):
    with pytest.raises(ValueError):restore_drill.drill(tmp_path/'a.dump',URL,URL.replace('s3cret-pw','other'))
    monkeypatch.setattr(restore_drill,'restore',lambda *a,**k:{'sessions_revoked':True,'archive_sha256':'a'*64})
    monkeypatch.setattr(restore_drill,'inspect',lambda url:{'head_ok':False,'tables_ok':True,'migration_head':['old'],'expected_head':'new','counts':{}})
    result=restore_drill.drill(tmp_path/'a.dump',URL.replace('/rota','/rota_drill'),URL)
    assert result['ok'] is False and result['archive']=='a.dump' and 's3cret' not in json.dumps(result)






@pytest.mark.parametrize('missing', ['feedback_reports', 'publications', 'audit_events'])
def test_drill_rejects_missing_image_tables_even_with_matching_head(h, tmp_path, monkeypatch, missing):
    with h.app.state.engine.begin() as db:
        db.execute(text('DROP TABLE ' + missing))
    monkeypatch.setattr(restore_drill, 'restore', lambda *a, **k: {'sessions_revoked': True, 'archive_sha256': 'a' * 64})
    result = restore_drill.drill(tmp_path / 'a.dump', h.settings.database_url)
    assert result['migration_head'] == [result['expected_head']]
    assert result['head_ok'] and not result['tables_ok'] and not result['ok']
    assert result['missing_tables'] == [missing] and missing not in result['counts']


@pytest.mark.parametrize('heads', [[], ['0066_ux_audit_b1'], [supported_revision(), 'unresolved_branch']])
def test_drill_rejects_absent_older_or_multiple_heads(h, tmp_path, monkeypatch, heads):
    with h.app.state.engine.begin() as db:
        db.execute(text('DELETE FROM alembic_version'))
        for head in heads:
            db.execute(text('INSERT INTO alembic_version (version_num) VALUES (:head)'), {'head': head})
    monkeypatch.setattr(restore_drill, 'restore', lambda *a, **k: {'sessions_revoked': True, 'archive_sha256': 'a' * 64})
    result = restore_drill.drill(tmp_path / 'a.dump', h.settings.database_url)
    assert not result['head_ok'] and result['tables_ok'] and not result['ok']
    assert result['missing_tables'] == []


def test_offhost_fsyncs_ciphertext_before_publishing_checksum(tmp_path, monkeypatch):
    spool = tmp_path / 'spool'
    keyring = tmp_path / 'keyring'
    keyring.mkdir(mode=0o700)
    local = tmp_path / 'local'
    monkeypatch.setattr(subprocess, 'run', fake_utilities())
    ciphertext = b'GPG test output'
    order = []

    def encrypt(source, output, home, *, recipient):
        assert source.read() == b'PGDMP fake archive'
        assert home == keyring and recipient == 'A' * 40
        assert [path.suffix for path in spool.iterdir()] == ['.partial']
        output.write(ciphertext)

    rename = backup_job.rename_new
    fsync = os.fsync

    def record_rename(directory_fd, source, target):
        assert source == target + '.partial'
        info = (spool / source).stat()
        assert stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o400
        assert not list(spool.glob('*.sha256'))
        order.append(Path(target).suffix)
        return rename(directory_fd, source, target)

    def record_sync(descriptor):
        order.append('directory' if stat.S_ISDIR(os.fstat(descriptor).st_mode) else 'file')
        fsync(descriptor)

    monkeypatch.setattr(backup_job, 'gpg_archive', encrypt)
    monkeypatch.setattr(backup_job, 'rename_new', record_rename)
    monkeypatch.setattr(os, 'fsync', record_sync)
    stamp = datetime(2026, 9, 26, 4, tzinfo=timezone(timedelta(hours=2)))
    result = backup_job.run(URL, local, 1, 0, now=stamp, offhost_spool=spool,
                            gpg_home=keyring, recipient='A' * 40)
    archive = spool / result['offhost_archive']
    marker = backup.checksum_path(archive)
    assert order == ['file', '.gpg', 'directory', 'file', '.sha256', 'directory']
    assert re.fullmatch(r'rota-[0-9]{8}T[0-9]{6}Z\.dump\.gpg', archive.name)
    assert archive.name == result['archive'] + '.gpg' == 'rota-20260926T020000Z.dump.gpg'
    assert stat.S_IMODE(spool.stat().st_mode) == 0o700
    assert sorted(spool.iterdir()) == [archive, marker]
    assert archive.read_bytes() == ciphertext
    assert marker.read_text() == f'{backup.sha256(archive)}  {archive.name}\n'
    assert (local / result['archive']).read_bytes() == b'PGDMP fake archive'


@pytest.mark.parametrize('failure', ['fingerprint', 'key', 'gpg'])
def test_offhost_fails_closed_and_keeps_local_backups(tmp_path, monkeypatch, capsys, failure):
    spool = tmp_path / 'spool'
    keyring = tmp_path / 'keyring'
    keyring.mkdir(mode=0o700)
    local = tmp_path / 'local'
    local.mkdir()
    old = touch_archive(local, datetime(2026, 1, 1, tzinfo=timezone.utc))
    real_run = subprocess.run

    def utilities(argv, **options):
        if argv[0] != 'gpg':
            return fake_utilities()(argv, **options)
        if failure == 'gpg':
            raise FileNotFoundError('synthetic gpg failure')
        return real_run(argv, **options)

    monkeypatch.setattr(subprocess, 'run', utilities)
    monkeypatch.setattr(sys, 'argv', ['backup_job', '--offhost-spool', str(spool)])
    monkeypatch.setenv('DATABASE_URL', URL)
    monkeypatch.delenv('DATABASE_URL_FILE', raising=False)
    monkeypatch.setenv('ROTA_BACKUP_DIR', str(local))
    monkeypatch.setenv('ROTA_BACKUP_GPG_HOME', str(keyring))
    monkeypatch.setenv('ROTA_BACKUP_GPG_RECIPIENT', '' if failure == 'fingerprint' else 'A' * 40)
    with pytest.raises(SystemExit) as exit_info:
        backup_job.main()
    assert exit_info.value.code == 1
    result = json.loads(capsys.readouterr().out)
    assert not result['ok']
    assert {'fingerprint': 'fingerprint', 'key': 'check the public keyring', 'gpg': 'GPG is required'}[failure] in result['error']
    assert not list(spool.glob('*'))
    current, = [path for _, path in backup_job.archives(local) if path != old]
    assert all(path.is_file() for archive in (current, old) for path in backup_job.companions(archive))


def test_offhost_retention_preserves_good_copy_and_foreign_files(tmp_path, monkeypatch):
    spool = tmp_path / 'spool'
    spool.mkdir(mode=0o700)
    keyring = tmp_path / 'keyring'
    keyring.mkdir(mode=0o700)
    local = tmp_path / 'local'
    monkeypatch.setattr(subprocess, 'run', fake_utilities())
    monkeypatch.setattr(backup_job, 'gpg_archive', lambda source, output, home, **kwargs: output.write(b'encrypted'))
    start = datetime(2026, 9, 26, tzinfo=timezone.utc)

    def publish(stamp):
        result = backup_job.run(URL, local, 1, 0, now=stamp, offhost_spool=spool,
                                gpg_home=keyring, recipient='A' * 40)
        return spool / result['offhost_archive']

    good = publish(start)
    newest = spool / 'rota-20260929T000000Z.dump.gpg'
    newest.write_bytes(b'damaged')
    backup.checksum_path(newest).write_bytes(backup.checksum_line(newest, backup.sha256(good)))
    stale = [spool / (good.name + suffix) for suffix in ('.partial', '.sha256.partial')]
    for path in stale:
        path.write_bytes(b'interrupted')
    foreign = [spool / name for name in ('notes.partial', 'notes.gpg', 'rota-template.dump.gpg',
                                        'rota-12345678T000000Z.dump.gpg')]
    for path in foreign:
        path.write_text('untouched')
    link = spool / 'rota-20260101T000000Z.dump.gpg.partial'
    link.symlink_to(foreign[0])

    withdrawals = []
    unlink = Path.unlink

    def withdraw(path, **options):
        if path.parent == spool:
            withdrawals.append(path)
        return unlink(path, **options)

    monkeypatch.setattr(Path, 'unlink', withdraw)
    older = publish(start - timedelta(days=2))
    assert older.exists() and (local / older.stem).exists()
    current = publish(start - timedelta(days=1))
    assert current.exists() and backup.checksum_path(current).exists()
    assert withdrawals == [backup.checksum_path(older), older]
    assert good.exists() and backup.checksum_path(good).exists()
    assert not older.exists() and not backup.checksum_path(older).exists()
    assert all(path.read_bytes() == b'interrupted' for path in stale)
    assert all(path.read_text() == 'untouched' for path in foreign)
    assert link.is_symlink() and link.read_text() == 'untouched'


def test_interrupted_offhost_publication_leaves_no_completion_marker(tmp_path, monkeypatch):
    spool = tmp_path / 'spool'
    keyring = tmp_path / 'keyring'
    keyring.mkdir(mode=0o700)
    local = tmp_path / 'local'
    monkeypatch.setattr(subprocess, 'run', fake_utilities())
    monkeypatch.setattr(backup_job, 'gpg_archive', lambda source, output, home, **kwargs: output.write(b'encrypted'))
    rename = backup_job.rename_new

    def interrupt_marker(directory_fd, source, target):
        if target.endswith('.sha256'):
            raise OSError('synthetic interruption')
        return rename(directory_fd, source, target)

    monkeypatch.setattr(backup_job, 'rename_new', interrupt_marker)
    with pytest.raises(OSError, match='synthetic interruption'):
        backup_job.run(URL, local, 1, 0, offhost_spool=spool, gpg_home=keyring, recipient='A' * 40)
    encrypted, = spool.glob('*.gpg')
    assert encrypted.is_file() and not backup.checksum_path(encrypted).exists()
    assert not list(spool.glob('*.partial'))
    assert len(list(local.glob('*.dump'))) == 1


def test_offhost_spool_cannot_contain_the_plaintext_backup_directory(tmp_path):
    local = tmp_path / 'local'
    with pytest.raises(backup.ArchiveError, match='Use separate directories'):
        backup_job.run(URL, local, 1, 0, offhost_spool=tmp_path)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('suffix', ['', '.sha256'])
@pytest.mark.parametrize('late', [False, True])
def test_spool_never_replaces_existing_names(tmp_path, monkeypatch, suffix, late):
    spool, local, home = (tmp_path / name for name in ('spool', 'local', 'home'))
    for directory in (spool, local, home):
        directory.mkdir(mode=0o700)
    stamp = datetime(2026, 9, 26, tzinfo=timezone.utc)
    previous = touch_archive(local, stamp - timedelta(days=1))
    occupied = spool / ('rota-20260926T000000Z.dump.gpg' + suffix)
    monkeypatch.setattr(subprocess, 'run', fake_utilities())
    monkeypatch.setattr(backup_job, 'gpg_archive', lambda source, output, home, **kw: output.write(b'encrypted'))
    rename = backup_job.rename_new

    def collide(directory_fd, source, target):
        if target == occupied.name:
            occupied.write_bytes(b'original')
        rename(directory_fd, source, target)

    if late:
        monkeypatch.setattr(backup_job, 'rename_new', collide)
    else:
        occupied.write_bytes(b'original')
    with pytest.raises(FileExistsError if late else backup.ArchiveError):
        backup_job.run(URL, local, 1, 0, now=stamp, offhost_spool=spool, gpg_home=home, recipient='A' * 40)
    assert occupied.read_bytes() == b'original'
    assert not list(spool.glob('*.partial'))
    if not suffix:
        assert not backup.checksum_path(occupied).exists()
    current, = [path for _, path in backup_job.archives(local) if path != previous]
    assert all(item.exists() for path in (previous, current) for item in backup_job.companions(path))


@pytest.mark.parametrize('pin', ['A' * 16, 'a' * 40, 'A' * 40 + '!', 'A' * 40 + ' ' + 'B' * 40])
def test_gpg_rejects_inexact_selectors_before_lookup(tmp_path, monkeypatch, pin):
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: pytest.fail('unexpected GPG call'))
    with pytest.raises(backup.ArchiveError, match='fingerprint'):
        backup.gpg_archive(None, None, tmp_path, recipient=pin)


@pytest.mark.parametrize('size', [40, 64])
@pytest.mark.parametrize('case', ['exact', 'missing', 'duplicate', 'other', 'fallback', 'extra', 'hidden'])
def test_gpg_pins_one_loaded_and_emitted_recipient(tmp_path, monkeypatch, size, case):
    pin = 'A' * 16 + 'B' * (size - 16)
    key_id = pin[-16:] if size == 40 else pin[:16]
    record = f'sub:-::::::::::e:\nfpr:::::::::{pin}:\n'
    selected = []

    def run(argv, **options):
        if '--list-keys' in argv:
            listing = {'missing': '', 'duplicate': record * 2, 'other': record.replace(pin, 'C' * size)}
            result = listing.get(case, record)
        elif '--encrypt' in argv:
            assert '--no-options' in argv and '--no-groups' in argv and '--no-encrypt-to' in argv
            selected.extend(argv[i + 1] for i, arg in enumerate(argv) if arg == '--recipient')
            result = ''
        else:
            assert '--list-only' in argv
            keys = {'fallback': ['C' * 16], 'extra': [key_id, 'C' * 16], 'hidden': ['0' * 16]}
            result = ''.join(f'[GNUPG:] ENC_TO {key} 18 0\n' for key in keys.get(case, [key_id]))
        return subprocess.CompletedProcess(argv, 0, result.encode())

    monkeypatch.setattr(subprocess, 'run', run)
    with (tmp_path / 'stage').open('w+b') as output:
        if case == 'exact':
            backup.gpg_archive(None, output, tmp_path, recipient=pin)
            assert selected == [pin + '!']
        else:
            with pytest.raises(backup.ArchiveError, match='recipient'):
                backup.gpg_archive(None, output, tmp_path, recipient=pin)


@pytest.mark.parametrize('failure', ['unsafe-mode', 'symlink', 'hardlink', 'file-sync', 'directory-sync'])
def test_unpublishable_archive_never_gets_a_marker(tmp_path, monkeypatch, failure):
    spool, home = tmp_path / 'spool', tmp_path / 'keys'
    home.mkdir(mode=0o700)
    if failure == 'symlink':
        spool.symlink_to(tmp_path / 'elsewhere')
    else:
        spool.mkdir(mode=0o700)
        if failure == 'unsafe-mode':
            spool.chmod(0o750)
    local = tmp_path / 'rota-20260926T000000Z.dump'
    local.write_bytes(b'synthetic dump')
    sync = os.fsync

    def fail_sync(fd):
        directory = stat.S_ISDIR(os.fstat(fd).st_mode)
        if failure == ('directory-sync' if directory else 'file-sync'):
            raise OSError('synthetic sync failure')
        sync(fd)

    def encrypt(source, output, home, **options):
        output.write(b'ciphertext')
        if failure == 'hardlink':
            (tmp_path / 'alias').hardlink_to(next(spool.glob('*.partial')))

    monkeypatch.setattr(os, 'fsync', fail_sync)
    monkeypatch.setattr(backup_job, 'gpg_archive', encrypt)
    with pytest.raises(OSError if failure.endswith('-sync') else backup.ArchiveError):
        backup_job.publish_offhost(local, spool, home, 'A' * 40, (1, 0, 0))
    assert not list(spool.glob('*.sha256'))
    assert not list(spool.glob('*.partial'))
    assert local.read_bytes() == b'synthetic dump'


@pytest.mark.parametrize('environment', [False, True])
def test_cli_refuses_multiple_recipients(monkeypatch, capsys, environment):
    args = ['backup_job', '--recipient', 'A' * 40]
    if environment:
        monkeypatch.setenv('ROTA_BACKUP_GPG_RECIPIENT', 'B' * 40)
    else:
        monkeypatch.delenv('ROTA_BACKUP_GPG_RECIPIENT', raising=False)
        args.extend(['--recipient', 'B' * 40])
    monkeypatch.setattr(sys, 'argv', args)
    with pytest.raises(SystemExit) as refused:
        backup_job.main()
    assert refused.value.code == 2
    assert 'one encryption recipient' in capsys.readouterr().err
