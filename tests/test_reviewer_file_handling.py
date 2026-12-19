"""Unit tests for zip staging and replacement filename handling."""

import os
import threading
import zipfile
from types import SimpleNamespace

import pytest


ARCHIVE_PASSWORD = b'crackmes.one'


def _zip_member_names(zip_path):
    with zipfile.ZipFile(zip_path) as archive:
        return archive.namelist()


def _zip_member_bytes(zip_path, member_name):
    with zipfile.ZipFile(zip_path) as archive:
        return archive.read(member_name, pwd=ARCHIVE_PASSWORD)


def _staging_dirs(root):
    tmp_dir = os.path.join(root, 'tmp')
    if not os.path.isdir(tmp_dir):
        return []
    return [
        name for name in os.listdir(tmp_dir)
        if name.startswith('zipstage_')
    ]


def _replace_temps(root):
    tmp_dir = os.path.join(root, 'tmp')
    if not os.path.isdir(tmp_dir):
        return []
    return [
        name for name in os.listdir(tmp_dir)
        if name.startswith('replace_')
    ]


@pytest.fixture
def isolated_root(monkeypatch, tmp_path):
    from review import routes

    monkeypatch.setattr(routes, 'CRACKMESONE_DIR', str(tmp_path))
    return tmp_path


def test_safe_archive_filename_sanitizes_and_falls_back():
    from review.routes import _safe_archive_filename

    assert _safe_archive_filename('run.py') == 'run.py'
    assert _safe_archive_filename('../../run.py') == 'run.py'
    assert _safe_archive_filename('..\\..\\run.py') == 'run.py'
    assert _safe_archive_filename('') == 'unnamed'
    assert _safe_archive_filename('.') == 'unnamed'
    assert _safe_archive_filename('..') == 'unnamed'
    assert _safe_archive_filename(None) == 'unnamed'
    assert _safe_archive_filename('...', fallback='source') == 'source'


def test_zip_staging_does_not_overwrite_or_delete_root_file(isolated_root):
    from review import routes

    root_file = isolated_root / 'run.py'
    root_file.write_text('ORIGINAL ROOT FILE\n')
    source = isolated_root / 'pending.bin'
    source.write_bytes(b'uploaded-crackme')
    dest = isolated_root / 'approved'

    success, error = routes.create_password_protected_zip(
        str(source), str(dest), 'run.py'
    )

    assert success is True
    assert error is None
    assert root_file.read_text() == 'ORIGINAL ROOT FILE\n'
    assert source.exists() is False
    zip_path = isolated_root / 'approved.zip'
    assert zip_path.exists()
    assert _zip_member_names(zip_path) == ['run.py']
    assert _zip_member_bytes(zip_path, 'run.py') == b'uploaded-crackme'
    assert _staging_dirs(str(isolated_root)) == []


def test_zip_staging_cleans_up_temp_files_on_failure(isolated_root, monkeypatch):
    from review import routes

    root_file = isolated_root / 'run.py'
    root_file.write_text('ORIGINAL ROOT FILE\n')
    source = isolated_root / 'pending.bin'
    source.write_bytes(b'uploaded-crackme')
    dest = isolated_root / 'approved'

    def fail_compress(*_args, **_kwargs):
        raise RuntimeError('compression failed')

    monkeypatch.setattr(routes, 'compress_file', fail_compress)

    success, error = routes.create_password_protected_zip(
        str(source), str(dest), 'run.py'
    )

    assert success is False
    assert 'compression failed' in error
    assert root_file.read_text() == 'ORIGINAL ROOT FILE\n'
    assert source.read_bytes() == b'uploaded-crackme'
    assert (isolated_root / 'approved.zip').exists() is False
    assert _staging_dirs(str(isolated_root)) == []


def test_zip_staging_sanitizes_traversal_and_empty_names(monkeypatch, tmp_path):
    from review import routes

    project = tmp_path / 'project'
    project.mkdir()
    monkeypatch.setattr(routes, 'CRACKMESONE_DIR', str(project))

    outside = tmp_path / 'secret.txt'
    outside.write_text('SECRET\n')
    root_file = project / 'run.py'
    root_file.write_text('ORIGINAL ROOT FILE\n')

    cases = [
        ('../../run.py', 'run.py'),
        ('../secret.txt', 'secret.txt'),
        ('.', 'unnamed'),
        ('..', 'unnamed'),
        ('', 'unnamed'),
    ]
    for index, (unsafe_name, expected_member) in enumerate(cases):
        source = project / f'pending-{index}.bin'
        source.write_bytes(f'payload-{index}'.encode())
        dest = project / f'approved-{index}'

        success, error = routes.create_password_protected_zip(
            str(source), str(dest), unsafe_name
        )

        assert success is True, error
        zip_path = project / f'approved-{index}.zip'
        members = _zip_member_names(zip_path)
        assert members == [expected_member]
        assert '/' not in members[0]
        assert '\\' not in members[0]
        assert '..' not in members[0]
        assert _zip_member_bytes(zip_path, expected_member) == f'payload-{index}'.encode()

    assert root_file.read_text() == 'ORIGINAL ROOT FILE\n'
    assert outside.read_text() == 'SECRET\n'
    assert _staging_dirs(str(project)) == []


def test_concurrent_zip_staging_with_same_filename(isolated_root):
    from review import routes

    root_file = isolated_root / 'run.py'
    root_file.write_text('ORIGINAL ROOT FILE\n')
    results = [None, None]

    def worker(index):
        source = isolated_root / f'pending-{index}.bin'
        source.write_bytes(f'payload-{index}'.encode())
        dest = isolated_root / f'approved-{index}'
        results[index] = routes.create_password_protected_zip(
            str(source), str(dest), 'run.py'
        )

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert results[0] == (True, None)
    assert results[1] == (True, None)
    assert root_file.read_text() == 'ORIGINAL ROOT FILE\n'
    for index in range(2):
        zip_path = isolated_root / f'approved-{index}.zip'
        assert _zip_member_names(zip_path) == ['run.py']
        assert _zip_member_bytes(zip_path, 'run.py') == f'payload-{index}'.encode()
    assert _staging_dirs(str(isolated_root)) == []


class _FakeUpload:
    def __init__(self, filename, data):
        self.filename = filename
        self._data = data

    def read(self):
        return self._data


def _replace_request(filename, data=b'replacement-bytes'):
    return SimpleNamespace(files={'file': _FakeUpload(filename, data)})


def test_replace_crackme_file_sanitizes_traversal_filename(
        isolated_root, monkeypatch):
    from review import routes

    root_file = isolated_root / 'run.py'
    root_file.write_text('ORIGINAL ROOT FILE\n')
    static_dir = isolated_root / 'static-crackme'
    static_dir.mkdir()
    monkeypatch.setattr(routes, 'get_static_dir', lambda _kind: str(static_dir))

    crackme = {'hexid': 'abc123'}
    replaced, error = routes._replace_crackme_file(
        crackme, _replace_request('../../run.py')
    )

    assert replaced is True
    assert error is None
    assert root_file.read_text() == 'ORIGINAL ROOT FILE\n'
    zip_path = static_dir / 'abc123.zip'
    assert zip_path.exists()
    assert _zip_member_names(zip_path) == ['run.py']
    assert _zip_member_bytes(zip_path, 'run.py') == b'replacement-bytes'
    assert _replace_temps(str(isolated_root)) == []
    assert _staging_dirs(str(isolated_root)) == []


@pytest.mark.parametrize('unsafe_name', ['.', '..', '...', '   '])
def test_replace_crackme_file_falls_back_for_empty_or_dot_names(
        isolated_root, monkeypatch, unsafe_name):
    from review import routes

    root_file = isolated_root / 'run.py'
    root_file.write_text('ORIGINAL ROOT FILE\n')
    static_dir = isolated_root / 'static-crackme'
    static_dir.mkdir()
    monkeypatch.setattr(routes, 'get_static_dir', lambda _kind: str(static_dir))

    crackme = {'hexid': 'def456'}
    replaced, error = routes._replace_crackme_file(
        crackme, _replace_request(unsafe_name)
    )

    assert replaced is True
    assert error is None
    assert root_file.read_text() == 'ORIGINAL ROOT FILE\n'
    zip_path = static_dir / 'def456.zip'
    assert _zip_member_names(zip_path) == ['unnamed']
    assert _zip_member_bytes(zip_path, 'unnamed') == b'replacement-bytes'
    assert _replace_temps(str(isolated_root)) == []
    assert _staging_dirs(str(isolated_root)) == []


def test_replace_crackme_file_cleans_up_temp_on_zip_failure(
        isolated_root, monkeypatch):
    from review import routes

    root_file = isolated_root / 'run.py'
    root_file.write_text('ORIGINAL ROOT FILE\n')
    static_dir = isolated_root / 'static-crackme'
    static_dir.mkdir()
    old_zip = static_dir / 'ghi789.zip'
    old_zip.write_bytes(b'original archive')
    monkeypatch.setattr(routes, 'get_static_dir', lambda _kind: str(static_dir))
    monkeypatch.setattr(
        routes, 'create_password_protected_zip',
        lambda *_args: (False, 'zip failed'),
    )

    crackme = {'hexid': 'ghi789'}
    replaced, error = routes._replace_crackme_file(
        crackme, _replace_request('../../run.py')
    )

    assert replaced is False
    assert error == 'Failed to replace file: zip failed'
    assert root_file.read_text() == 'ORIGINAL ROOT FILE\n'
    assert old_zip.read_bytes() == b'original archive'
    assert sorted(p.name for p in static_dir.iterdir()) == ['ghi789.zip']
    assert _replace_temps(str(isolated_root)) == []


def test_replace_crackme_file_keeps_old_archive_when_publish_fails(
        isolated_root, monkeypatch):
    from review import routes

    static_dir = isolated_root / 'static-crackme'
    static_dir.mkdir()
    old_zip = static_dir / 'publish123.zip'
    old_zip.write_bytes(b'original archive')
    monkeypatch.setattr(routes, 'get_static_dir', lambda _kind: str(static_dir))

    def fail_replace(*_args):
        raise OSError('publish failed')

    monkeypatch.setattr(routes.os, 'replace', fail_replace)
    with pytest.raises(OSError, match='publish failed'):
        routes._replace_crackme_file(
            {'hexid': 'publish123'}, _replace_request('safe.bin')
        )

    assert old_zip.read_bytes() == b'original archive'
    assert sorted(p.name for p in static_dir.iterdir()) == ['publish123.zip']
    assert _replace_temps(str(isolated_root)) == []
