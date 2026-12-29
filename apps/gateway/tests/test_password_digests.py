"""Checking a password against the digests an Authelia users file can hold.

The vectors are made by other implementations on purpose (`openssl passwd -6`
and Authelia 4.39.22's own `crypto hash generate`): a verifier tested only
against its own output proves nothing about the file it has to read.
"""

from __future__ import annotations

import pytest
from gateway.directory.password_digests import UnsupportedDigestError, verify

PASSWORD = "correct horse battery"

OPENSSL_SHA512 = (
    "$6$saltstring$dBHc6z5hpSlx63LLGnlt2xpSGH7T2QL7PJTCjPwajfWh/K10OPeGyl0Oe5VoIANbBgC0gNnRFVE."
    "3uO/lesxj/"
)
OPENSSL_SHA512_ROUNDS = (
    "$6$rounds=10000$saltstring$1ab0iOcSRwj8.3m9gG8UtYavDTW654PduxDVr5ZT5o0SkUdnfvpZvsZeVEMyWU/"
    "Dfgi4j3lqAnGG9rQmlixRF."
)

VECTORS = {
    "sha512-crypt": OPENSSL_SHA512,
    "sha512-crypt-rounds": OPENSSL_SHA512_ROUNDS,
    "pbkdf2-sha512": (
        "$pbkdf2-sha512$100000$DMfCkI8ZayUi010AYrH.vQ$dMpXnROYfGDxuBPZjQ4tRI/XVB.C57BzqMTNwabffB2"
        "oixkJ.lMhWtGA3smPUZSnObYMsrVBfofYrcgMUMq/sg"
    ),
    "pbkdf2-sha256": (
        "$pbkdf2-sha256$100000$mEM6FxSth1PClpJYQdxiDg$9MR39sM8QdNhCTIyiNA1HBEvZxRm9jwwSL45VCZApYM"
    ),
    "pbkdf2-sha1": ("$pbkdf2$100000$/78bKMd9/A6wFxR5IfJHhg$Te7FYVBTfGWjhddS1s2Gvq4PUmM"),
    "authelia-sha2crypt": (
        "$6$rounds=50000$vCAUMTOJillJY436$dhCn/2hAL91yC547kiISIHvmW00oZQxMQX3XOeuH8ZQ.hxkL9AuUrRW"
        "XRZiR0nydW./b59A4Tlf3VMKsBxYN7."
    ),
    "argon2id": (
        "$argon2id$v=19$m=65536,t=3,p=4$HAOtCbL74DUAs35EPSynxQ$km1XWGQxKw889SzhpdF3MLgDWRBMsD5O7M"
        "BD0lDcEb0"
    ),
}

BROKEN = [
    "",
    "plaintext",
    "$plaintext$correct horse battery",
    "$5$rounds=50000$Eo1KZGof.YF0tfzJ$w.rPlSrtEM6kGGXHy.WQXM1kTyp7Rn7T5aBctGs0AQ3",
    "$6$",
    "$6$saltstring",
    "$6$saltstring$",
    "$6$rounds=abc$saltstring$x",
    "$6$rounds=999999999999$saltstring$x",
    # Past the cap, and otherwise well formed: refused without being computed.
    f"$6$rounds=1000001$saltstring${'x' * 86}",
    "$pbkdf2-sha512$1000001$c2FsdHNhbHQ$c2l4dGVlbiBieXRlcyBoZXJl",
    "$6$sält$x",
    "$pbkdf2-sha512$100000$c2FsdA",
    "$pbkdf2-sha512$abc$c2FsdA$aGFzaA",
    "$pbkdf2-sha512$0$c2FsdA$aGFzaA",
    "$pbkdf2-sha512$999999999999$c2FsdA$aGFzaA",
    "$pbkdf2-sha512$100000$!!!!$!!!!",
    "$pbkdf2-sha512$100000$c2FsdA$",
    "$pbkdf2-md5$100000$c2FsdA$aGFzaA",
    "$argon2id$",
    "$argon2id$v=19$m=65536,t=3,p=4$c2FsdA$aGFzaA",
    "$argon2id$v=19$m=nonsense$c2FsdA$aGFzaA",
]


@pytest.mark.parametrize("digest", VECTORS.values(), ids=VECTORS.keys())
def test_the_right_password_matches_and_another_does_not(digest: str) -> None:
    assert verify(PASSWORD, digest) is True
    assert verify(PASSWORD + "x", digest) is False
    assert verify("", digest) is False


def test_an_explicit_default_round_count_still_matches() -> None:
    """`rounds=5000` is SHA512-crypt's default: writing it out changes the text
    of the digest but not the hash, so comparing whole strings would refuse it."""
    plain = OPENSSL_SHA512
    explicit = plain.replace("$6$saltstring$", "$6$rounds=5000$saltstring$")
    assert verify(PASSWORD, explicit) is True
    assert verify("wrong", explicit) is False


@pytest.mark.parametrize("digest", BROKEN)
def test_a_digest_that_cannot_be_checked_is_refused_not_matched(digest: str) -> None:
    with pytest.raises(UnsupportedDigestError):
        verify(PASSWORD, digest)


def test_the_error_names_neither_the_password_nor_the_digest() -> None:
    with pytest.raises(UnsupportedDigestError) as caught:
        verify(PASSWORD, "$6$rounds=abc$saltstring$hashhashhash")
    assert PASSWORD not in str(caught.value)
    assert "hashhashhash" not in str(caught.value)
