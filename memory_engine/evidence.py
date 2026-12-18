"""Exact, content-addressed copies of local evidence; never rebase an old hash."""
import hashlib
from pathlib import Path
import re


def snapshot_path(digest):
    if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
        raise ValueError('Evidence snapshot digest must be a full SHA256 hex string')
    return Path('sources/evidence/sha256') / (digest + '.source')


def verified_snapshot(files, digest):
    """Return a bank-relative path only after verifying its actual bytes."""
    path = snapshot_path(digest)
    try:
        raw, _ = files.read(path)
    except FileNotFoundError:
        return None
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError(f'Evidence snapshot does not match hash: {path}')
    return str(path)


def preserve_evidence(files, raw):
    """Caller holds the Store lock. An existing damaged archive is never overwritten."""
    digest = hashlib.sha256(raw).hexdigest()
    if verified_snapshot(files, digest) is None:
        files.write_bytes(snapshot_path(digest), raw)
    return digest


def record_snapshots(files, metadata):
    snapshots, errors = {}, []
    for source, digest in metadata.get('source_digests', {}).items():
        try:
            path = verified_snapshot(files, digest)
            if path:
                snapshots[source] = path
        except (ValueError, OSError) as exc:
            errors.append(f'{source}: {exc}')
    return snapshots, errors
