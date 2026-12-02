"""Durable Stop coordination between the dashboard and worker."""

import contextlib
import fcntl
import json
import os
import secrets
import stat
import time
from pathlib import Path

from kairos.domain import SafetyError

CHECKPOINT = "restart-checkpoint"


class StopRevoked(SafetyError):
    """An action's Stop authorization no longer permits execution."""


class Control:
    """A private, atomic Stop generation shared by the web and engine processes."""

    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = self.directory / "restart-control.json"
        with self.lock():
            if not self.path.exists():
                self.write(
                    {
                        "format": 1,
                        "epoch": secrets.token_hex(16),
                        "csrf": secrets.token_urlsafe(32),
                        "generation": 0,
                    }
                )
            self.read_unlocked()

    @contextlib.contextmanager
    def lock(self):
        fd = os.open(
            self.directory / "restart-control.lock",
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
        )
        try:
            self.private(fd)
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    @staticmethod
    def private(fd):
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise SafetyError("Restart control must be private and owned by the service user")

    def read_unlocked(self):
        fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd) as source:
            self.private(source.fileno())
            value = json.load(source)
        if not (
            value.get("format") == 1
            and isinstance(value.get("epoch"), str)
            and len(value["epoch"]) == 32
            and isinstance(value.get("csrf"), str)
            and len(value["csrf"]) == 43
            and type(value.get("generation")) is int
            and value["generation"] >= 0
        ):
            raise SafetyError("Invalid restart control; trading remains blocked")
        return value

    def read(self):
        with self.lock():
            return self.read_unlocked()

    def write(self, value):
        temporary = self.directory / (".restart-control-" + secrets.token_hex(8))
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "w") as target:
                json.dump(value, target, allow_nan=False)
                target.flush()
                os.fsync(target.fileno())
            os.replace(temporary, self.path)
            directory = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)

    def revoke(self):
        with self.lock():
            value = self.read_unlocked()
            value["generation"] += 1
            value["stopped_at"] = time.time()
            self.write(value)
            return value["generation"]

    def stamp(self):
        current = self.read()
        return {key: current[key] for key in ("epoch", "generation")}

    def matches(self, checkpoint):
        return all(checkpoint.get(key) == value for key, value in self.stamp().items())
