"""Atomic Qman-owned card updates with validation and cooperative locking."""
import fcntl
import copy
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import tempfile

from .model_cards import load_model_cards, _validate, MAX_MODEL_CARDS_BYTES


def _read_current(target):
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
    try:
        with os.fdopen(os.open(target, flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_MODEL_CARDS_BYTES:
                raise ValueError("invalid catalog size or type")
            content = stream.read(MAX_MODEL_CARDS_BYTES + 1)
            if len(content) > MAX_MODEL_CARDS_BYTES:
                raise ValueError("oversize catalog")
            return content
    except OSError as exc:
        raise ValueError("catalog unavailable") from exc


def _archive_previous(parent, content, digest):
    history = parent / "card-history"
    try:
        history.mkdir(mode=0o700)
    except FileExistsError:
        pass
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        directory = os.open(history, flags)
    except OSError as exc:
        raise ValueError("invalid card history directory") from exc
    try:
        info = os.fstat(directory)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("untrusted card history directory")
        filename = digest.hex() + ".json"
        temporary = ".pending-" + secrets.token_hex(16)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(temporary, flags, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as archive:
                archive.write(content)
                archive.flush()
                os.fsync(archive.fileno())
            try:
                os.link(temporary, filename, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
            except FileExistsError:
                fd = os.open(filename, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=directory)
                with os.fdopen(fd, "rb") as prior:
                    info = os.fstat(prior.fileno())
                    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077
                            or prior.read(MAX_MODEL_CARDS_BYTES + 1) != content):
                        raise ValueError("invalid existing card history")
            os.fsync(directory)
        finally:
            os.unlink(temporary, dir_fd=directory)
    finally:
        os.close(directory)


def update_file(path, update):
    target = Path(path)
    if target.is_symlink() or not target.is_file():
        raise ValueError("catalog must be a regular non-symlink file")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    lock_fd = os.open(target.parent / ("." + target.name + ".lock"), flags, 0o600)
    tmp = None
    try:
        with os.fdopen(lock_fd, "r+") as lock:
            if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
                raise ValueError("invalid catalog lock")
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            before = _read_current(target)
            digest = hashlib.sha256(before).digest()
            original = load_model_cards(target)
            updated, report = update(copy.deepcopy(original))
            _validate(updated, trusted_account_plans=True)
            if updated == original:
                return report
            output = (json.dumps(updated, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode()
            if len(output) > MAX_MODEL_CARDS_BYTES:
                raise ValueError("updated catalog too large")
            fd, tmp = tempfile.mkstemp(prefix=".qman-cards-", dir=target.parent)
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(stream.fileno(), stat.S_IMODE(target.stat().st_mode))
                stream.write(output)
                stream.flush()
                os.fsync(stream.fileno())
            if hashlib.sha256(_read_current(target)).digest() != digest:
                raise ValueError("catalog changed during refresh")
            _archive_previous(target.parent, before, digest)
            if hashlib.sha256(_read_current(target)).digest() != digest:
                raise ValueError("catalog changed during refresh")
            os.replace(tmp, target)
            tmp = None
            directory = os.open(target.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            return report
    finally:
        if tmp is not None:
            os.unlink(tmp)
