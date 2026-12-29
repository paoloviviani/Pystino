"""Checking a password against a digest from Authelia's users file.

The file holds more than this gateway writes (argon2id): the first
administrator's digest comes from ``AUTHELIA_ADMIN_PASSWORD_DIGEST``, which
``gateway.deploy.bootstrap`` accepts as argon2, SHA512-crypt (``$6$``, what the
deploy kit's ``./configure`` writes) or PBKDF2, and a hand edit can put any of
them on any entry. Each of those has to be checkable, or the people who most
likely want to change their password could not.

Python 3.13 removed ``crypt``, so SHA512-crypt is written out here (Ulrich
Drepper's algorithm), as the kit's ``configure`` does.

A digest this cannot check raises `UnsupportedDigestError`. It never matches,
and it is kept apart from "wrong password": the user cannot fix it by typing
again. No message carries the password or the digest.
"""

from __future__ import annotations

import base64
import hashlib
import hmac

from argon2 import PasswordHasher
from argon2.exceptions import Argon2Error, InvalidHashError, VerifyMismatchError

_CRYPT64 = "./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
#: glibc's byte order for SHA512-crypt's output: 21 triples, then byte 63.
_SHA512_CRYPT_ORDER = [
    (i, (i + 21) % 63, (i + 42) % 63)
    for i in (0, 22, 44, 3, 25, 47, 6, 28, 50, 9, 31, 53, 12, 34, 56, 15, 37, 59, 18, 40, 62)
]
_PBKDF2 = {"pbkdf2": "sha1", "pbkdf2-sha256": "sha256", "pbkdf2-sha512": "sha512"}
#: The round count comes from the file, and both loops cost in proportion to it.
#: Well above what ``./configure`` writes (100,000 for SHA512-crypt, 310,000 for
#: PBKDF2); a larger one is a typo that would otherwise hang a worker thread.
_MAX_ROUNDS = 1_000_000


class UnsupportedDigestError(ValueError):
    def __init__(self) -> None:
        super().__init__("the stored password digest is in a format that cannot be checked")


def verify(password: str, digest: str) -> bool:
    """Whether `password` is the one behind `digest`."""
    if digest.startswith("$argon2"):
        return _verify_argon2(password, digest)
    try:
        if digest.startswith("$6$"):
            return _verify_sha512_crypt(password, digest)
        return _verify_pbkdf2(password, digest)
    except ValueError as exc:
        # A salt or number that does not parse; `binascii.Error` and
        # `UnicodeError` are both `ValueError`s.
        if isinstance(exc, UnsupportedDigestError):
            raise
        raise UnsupportedDigestError from None


def _verify_argon2(password: str, digest: str) -> bool:
    try:
        return PasswordHasher().verify(digest, password)
    except VerifyMismatchError:
        return False
    except (Argon2Error, InvalidHashError, ValueError):
        raise UnsupportedDigestError from None


def _rounds(text: str, *, minimum: int) -> int:
    rounds = int(text)
    if not minimum <= rounds <= _MAX_ROUNDS:
        raise UnsupportedDigestError
    return rounds


def _verify_sha512_crypt(password: str, digest: str) -> bool:
    parts = digest.split("$")
    if len(parts) == 5 and parts[2].startswith("rounds="):
        rounds = _rounds(parts[2].removeprefix("rounds="), minimum=1000)
        salt, want = parts[3], parts[4]
    elif len(parts) == 4:
        rounds, salt, want = 5000, parts[2], parts[3]
    else:
        raise UnsupportedDigestError
    if len(want) != 86:
        raise UnsupportedDigestError
    # Only the hash is compared: `rounds=5000` written out and left implicit
    # are the same digest spelled two ways.
    got = _sha512_crypt(password.encode(), salt.encode("ascii")[:16], rounds)
    return hmac.compare_digest(got.encode(), want.encode())


def _sha512_crypt(key: bytes, salt: bytes, rounds: int) -> str:
    sha = hashlib.sha512
    b = sha(key + salt + key).digest()
    a = sha(key + salt)
    n = len(key)
    while n > 64:
        a.update(b)
        n -= 64
    a.update(b[:n])
    n = len(key)
    while n:
        a.update(b if n & 1 else key)
        n >>= 1
    a_digest = a.digest()
    p = (sha(key * len(key)).digest() * (len(key) // 64 + 1))[: len(key)]
    s = (sha(salt * (16 + a_digest[0])).digest() * (len(salt) // 64 + 1))[: len(salt)]
    c = a_digest
    for i in range(rounds):
        h = sha(p if i & 1 else c)
        if i % 3:
            h.update(s)
        if i % 7:
            h.update(p)
        h.update(c if i & 1 else p)
        c = h.digest()
    out: list[str] = []
    groups = [((c[i] << 16) | (c[j] << 8) | c[k], 4) for i, j, k in _SHA512_CRYPT_ORDER]
    for word, characters in [*groups, (c[63], 2)]:
        for _ in range(characters):
            out.append(_CRYPT64[word & 0x3F])
            word >>= 6
    return "".join(out)


def _un_ab64(text: str) -> bytes:
    """crypt(3)'s "adapted base64": no padding, '.' for '+'."""
    text = text.replace(".", "+")
    return base64.b64decode(text + "=" * (-len(text) % 4), validate=True)


def _verify_pbkdf2(password: str, digest: str) -> bool:
    parts = digest.split("$")
    if len(parts) != 5 or parts[0] or parts[1] not in _PBKDF2:
        raise UnsupportedDigestError
    rounds = _rounds(parts[2], minimum=1)
    salt, want = _un_ab64(parts[3]), _un_ab64(parts[4])
    # A truncated hash would make the derived key short enough to guess.
    if len(want) < 16:
        raise UnsupportedDigestError
    got = hashlib.pbkdf2_hmac(_PBKDF2[parts[1]], password.encode(), salt, rounds, len(want))
    return hmac.compare_digest(got, want)
