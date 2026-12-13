"""The bench server's users: where their credentials are kept, and how one is issued (#1058).

A user's token is a random string, shown once when `agentic-hil server token add`
issues it. The users file keeps only the SHA-256 digest of each token, under the
state root and outside every workspace and job directory, owner-only. The bench
reads the file on every request, so an issued or replaced token takes effect at
once, and a file it cannot use admits no one: a missing, malformed or
other-readable file answers every request with a refusal.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
from pathlib import Path
from typing import Any

import yaml

from agentic_hil.config import ConfigError, atomic_write_bytes, safe_directory, safe_file_lock, safe_open_binary
from agentic_hil.types import AgenticHILConfig

USERS_FILE_NAME = "users.yaml"
_USERS_KEY = "users"
_TOKEN_KEY = "token_sha256"
# The group and other read bits: a file other accounts can read is not kept as the bench's own.
_OTHER_ACCESS = 0o044
_DIGEST = re.compile(r"[0-9a-f]{64}")


def users_file_path(config: AgenticHILConfig) -> Path:
    """Where the users file lives: under the state root, outside every workspace and job directory.

    Nothing is created here. A location inside the workspace or the job root is refused, so no job can reach the file."""
    path = Path(config.state_root) / "server" / USERS_FILE_NAME
    roots = [config.workspace_root]
    if config.server is not None:
        roots.append(config.server.job_root)
    resolved = path.resolve()
    for root in roots:
        if resolved.is_relative_to(Path(root).resolve()):
            raise ConfigError(
                "config_invalid",
                "The bench's users file would sit inside the workspace or the job root, so the bench server refuses to start; move state_root or server.job_root so they do not overlap.",
            )
    return path


def _load(path: Path) -> dict[str, Any]:
    """The users file's document, with its `users` mapping; an absent file holds no users.

    A file other accounts can read, or one that is not a users document with a
    SHA-256 digest for each user, is refused and left as it is. Neither the
    refusal nor its details carry the file's contents or its absolute path."""
    try:
        with safe_open_binary(path) as handle:
            if os.name != "nt" and os.fstat(handle.fileno()).st_mode & _OTHER_ACCESS:
                raise ConfigError(
                    "config_invalid",
                    "The bench's users file is readable by other accounts, so it cannot be used and was left as it was; run chmod 600 on it, then try again.",
                )
            raw = handle.read()
    except FileNotFoundError:
        return {_USERS_KEY: {}}
    try:
        parsed = yaml.safe_load(raw.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as error:
        raise ConfigError(
            "config_invalid",
            "The bench's users file is not a users document, so it cannot be used and was left as it was.",
        ) from error
    document: dict[str, Any] = {} if parsed is None else parsed
    users = document.get(_USERS_KEY, {}) if isinstance(document, dict) else None
    if not isinstance(users, dict) or any(
        not isinstance(name, str) or not isinstance(entry, dict) or not isinstance(entry.get(_TOKEN_KEY), str)
        or _DIGEST.fullmatch(entry[_TOKEN_KEY]) is None
        for name, entry in users.items()
    ):
        raise ConfigError(
            "config_invalid",
            "The bench's users file is not a users document, so it cannot be used and was left as it was; each user needs a token_sha256 of 64 hexadecimal digits.",
        )
    document[_USERS_KEY] = users
    return document


class UsersFile:
    """The users file at `path`, read on every request (#1058)."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def authenticate(self, authorization_values: list[str]) -> str | None:
        """The name of the user whose token is the request's single Bearer credential, or None.

        Anything else is None: a request with other than one Authorization value,
        one that is not a Bearer credential, a token no user holds, and a file that
        cannot be read as a users file. Every user's digest is compared, so the
        answer does not depend on where in the file a token was found."""
        if len(authorization_values) != 1:
            return None
        parts = authorization_values[0].split()
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return None
        try:
            users = _load(self.path)[_USERS_KEY]
        except (ConfigError, OSError):
            return None
        presented = hashlib.sha256(parts[1].encode("utf-8")).hexdigest()
        matched: str | None = None
        for name, entry in users.items():
            if hmac.compare_digest(presented, entry[_TOKEN_KEY]):
                matched = name
        return matched


def add_token(config: AgenticHILConfig, user: str) -> tuple[str, bool]:
    """Issue `user` a new token, save only its digest, and return the token and whether it replaced one (#1058).

    The other users, the user's roles, devices and deny list, and the file's
    other keys stay as they were. The file is replaced whole, owner-only, so a
    failed write leaves the file it was. The token is returned for the caller to
    show, and it is shown only after this returns.

    The read and the write are one step under a lock on the users file's `.lock`
    beside it, held across processes, so two issues at once each build on the
    document the other saved and neither drops the other's entry (#1058)."""
    path = users_file_path(config)
    safe_directory(path.parent)
    with safe_file_lock(path.with_name(f"{path.name}.lock")):
        document = _load(path)
        users = document[_USERS_KEY]
        previous = users.get(user)
        token = secrets.token_urlsafe(32)
        users[user] = {**(previous or {}), _TOKEN_KEY: hashlib.sha256(token.encode("utf-8")).hexdigest()}
        atomic_write_bytes(path, yaml.safe_dump(document, sort_keys=False).encode("utf-8"), mode=0o600)
    return token, previous is not None
