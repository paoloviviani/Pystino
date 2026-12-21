"""ID-token validation and PKCE, pinned before the protocol code moves.

``test_id_token_nonce.py`` pins the nonce rule and ``test_bearer_auth.py`` the
access-token path. This file pins the rest of what the *login* path refuses
(issuer, audience, expiry, algorithms, key rotation) and what the
authorization-code exchange sends (PKCE), against the real ``OIDCClient`` with a
fake identity provider behind ``httpx.MockTransport``: whatever implements the
protocol later has to keep every one of these answers.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from gateway.config import OIDCSettings
from gateway.oidc import OIDCClient, OIDCError, generate_pkce_pair
from joserfc import jwt
from joserfc.jwk import ECKey, KeySet, OctKey, RSAKey

ISSUER = "https://idp.example.org/realm"
CLIENT_ID = "pystino-console"


class _Idp:
    """Discovery, JWKS and token endpoints; the JWKS served can be swapped."""

    def __init__(self, *keys: RSAKey | ECKey | OctKey) -> None:
        self.keys = list(keys)
        self.requests: list[httpx.Request] = []
        self.private = False  # symmetric keys have no public half

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path.endswith("/.well-known/openid-configuration"):
            return httpx.Response(
                200,
                json={
                    "issuer": ISSUER,
                    "authorization_endpoint": f"{ISSUER}/auth",
                    "token_endpoint": f"{ISSUER}/token",
                    "jwks_uri": f"{ISSUER}/jwks",
                },
            )
        if path.endswith("/jwks"):
            return httpx.Response(200, json=KeySet(self.keys).as_dict(private=self.private))
        if path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "a", "id_token": "i"})
        return httpx.Response(404)

    def count(self, suffix: str) -> int:
        return sum(1 for r in self.requests if r.url.path.endswith(suffix))


def _client(idp: _Idp, **overrides: Any) -> OIDCClient:
    settings = OIDCSettings(
        enabled=True,
        issuer=ISSUER,
        client_id=CLIENT_ID,
        client_secret="s3cret",
        redirect_uri="https://gw.example.org/auth/callback/default",
        leeway_seconds=30,
        **overrides,
    )
    return OIDCClient(settings, httpx.AsyncClient(transport=httpx.MockTransport(idp)))


@pytest.fixture(scope="module")
def key() -> RSAKey:
    return RSAKey.generate_key(2048, parameters={"kid": "k1"})


def _token(key: RSAKey | ECKey | OctKey, *, alg: str = "RS256", **overrides: Any) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": ISSUER,
        "sub": "subject-1",
        "aud": CLIENT_ID,
        "iat": now,
        "exp": now + 300,
        "nonce": "n",
    }
    claims.update(overrides)
    return jwt.encode({"alg": alg, "kid": key.kid}, claims, key, algorithms=[alg])


async def test_a_well_formed_token_is_accepted(key: RSAKey) -> None:
    claims = await _client(_Idp(key)).validate_id_token(_token(key), nonce="n")
    assert claims["sub"] == "subject-1"


async def test_a_wrong_issuer_is_refused(key: RSAKey) -> None:
    with pytest.raises(OIDCError, match="claims are not valid"):
        await _client(_Idp(key)).validate_id_token(
            _token(key, iss="https://other.example.org/realm"), nonce="n"
        )


async def test_a_wrong_audience_is_refused(key: RSAKey) -> None:
    with pytest.raises(OIDCError, match="claims are not valid"):
        await _client(_Idp(key)).validate_id_token(_token(key, aud="another-client"), nonce="n")


async def test_an_expired_token_is_refused_beyond_the_leeway(key: RSAKey) -> None:
    now = int(time.time())
    client = _client(_Idp(key))
    with pytest.raises(OIDCError, match="claims are not valid"):
        await client.validate_id_token(_token(key, exp=now - 120), nonce="n")
    # Within the 30 s leeway a just-expired token still passes (clock skew).
    assert await client.validate_id_token(_token(key, exp=now - 10), nonce="n")


@pytest.mark.parametrize("claim", ["iss", "aud", "exp", "sub"])
async def test_each_essential_claim_is_required(key: RSAKey, claim: str) -> None:
    now = int(time.time())
    claims = {"iss": ISSUER, "sub": "s", "aud": CLIENT_ID, "exp": now + 300}
    del claims[claim]
    token = jwt.encode({"alg": "RS256", "kid": key.kid}, claims, key)
    with pytest.raises(OIDCError, match="claims are not valid"):
        await _client(_Idp(key)).validate_id_token(token, nonce="n")


async def test_alg_none_is_refused(key: RSAKey) -> None:
    def b64(obj: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    now = int(time.time())
    unsigned = (
        b64({"alg": "none", "kid": key.kid})
        + "."
        + b64({"iss": ISSUER, "sub": "s", "aud": CLIENT_ID, "exp": now + 300})
        + "."
    )
    with pytest.raises(OIDCError, match="signature is not valid"):
        await _client(_Idp(key)).validate_id_token(unsigned, nonce="n")


async def test_hs256_signed_with_the_public_key_is_refused(key: RSAKey) -> None:
    """The classic key-confusion forgery: the JWKS is public, so an attacker
    can sign HS256 with its bytes as the secret.

    This pins the JOSE library's key-type check (an RSA key cannot verify an
    HS256 signature), *not* the gateway's algorithm allowlist: it stays green if
    HS256 is added to ``_ID_TOKEN_ALGORITHMS``. The allowlist is pinned by
    ``test_hs256_is_refused_even_when_the_jwks_serves_an_oct_key`` below."""

    # Forged by hand: joserfc itself refuses to build an oct key from a public
    # key, which is the right default but not what an attacker uses.
    def b64(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    signing_input = (
        b64(json.dumps({"alg": "HS256", "kid": key.kid}).encode())
        + "."
        + b64(
            json.dumps(
                {"iss": ISSUER, "sub": "s", "aud": CLIENT_ID, "exp": int(time.time()) + 300}
            ).encode()
        )
    )
    mac = hmac.new(key.as_pem(private=False), signing_input.encode(), hashlib.sha256).digest()
    forged = f"{signing_input}.{b64(mac)}"
    with pytest.raises(OIDCError, match="signature is not valid"):
        await _client(_Idp(key)).validate_id_token(forged, nonce="n")


async def test_algorithms_beyond_the_library_defaults_are_accepted(key: RSAKey) -> None:
    """joserfc's own default allowlist is only HS256/RS256/ES256. PS256 and ES384
    are accepted only because the gateway passes its explicit list; passing
    ``algorithms=None`` would silently drop them (and break such providers)."""
    ec384 = ECKey.generate_key("P-384", parameters={"kid": "ec384"})
    claims = await _client(_Idp(key)).validate_id_token(_token(key, alg="PS256"), nonce="n")
    assert claims["sub"] == "subject-1"
    claims = await _client(_Idp(ec384)).validate_id_token(_token(ec384, alg="ES384"), nonce="n")
    assert claims["sub"] == "subject-1"


async def test_an_algorithm_outside_the_allowlist_is_refused() -> None:
    """ES512 is a valid JOSE algorithm that the gateway does not allow."""
    ec521 = ECKey.generate_key("P-521", parameters={"kid": "ec521"})
    with pytest.raises(OIDCError, match="signature is not valid"):
        await _client(_Idp(ec521)).validate_id_token(_token(ec521, alg="ES512"), nonce="n")


async def test_hs256_is_refused_even_when_the_jwks_serves_an_oct_key(key: RSAKey) -> None:
    """The allowlist itself, not the library's key-type check: the JWKS hands
    out a symmetric key under the kid, so only the algorithm list can say no."""
    oct_key = OctKey.generate_key(256, parameters={"kid": "sym"})
    idp = _Idp(key, oct_key)
    idp.private = True  # serve the secret too, as a misconfigured provider could
    with pytest.raises(OIDCError, match="signature is not valid"):
        await _client(idp).validate_id_token(_token(oct_key, alg="HS256"), nonce="n")


async def test_a_token_signed_by_another_key_is_refused(key: RSAKey) -> None:
    other = RSAKey.generate_key(2048, parameters={"kid": "k1"})
    with pytest.raises(OIDCError, match="signature is not valid"):
        await _client(_Idp(key)).validate_id_token(_token(other), nonce="n")


async def test_an_unknown_kid_refetches_the_jwks_once_and_then_accepts(key: RSAKey) -> None:
    rotated = RSAKey.generate_key(2048, parameters={"kid": "k2"})
    idp = _Idp(key)
    client = _client(idp)
    await client.validate_id_token(_token(key), nonce="n")  # caches k1
    assert idp.count("/jwks") == 1

    idp.keys = [key, rotated]  # the provider rotates without warning
    claims = await client.validate_id_token(_token(rotated), nonce="n")
    assert claims["sub"] == "subject-1"
    assert idp.count("/jwks") == 2


async def test_an_unknown_kid_that_stays_unknown_is_refused_after_one_refetch(
    key: RSAKey,
) -> None:
    stranger = RSAKey.generate_key(2048, parameters={"kid": "nobody"})
    idp = _Idp(key)
    client = _client(idp)
    with pytest.raises(OIDCError, match="signature is not valid"):
        await client.validate_id_token(_token(stranger), nonce="n")
    assert idp.count("/jwks") == 2  # the cached fetch, then exactly one forced refetch


async def test_the_pkce_verifier_is_sent_and_matches_the_challenge() -> None:
    idp = _Idp()
    client = _client(idp)
    verifier, challenge = generate_pkce_pair()

    url = await client.build_authorization_url(state="st", nonce="no", code_challenge=challenge)
    query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
    assert url.startswith(f"{ISSUER}/auth?")
    assert query["response_type"] == "code"
    assert query["client_id"] == CLIENT_ID
    assert query["redirect_uri"] == "https://gw.example.org/auth/callback/default"
    assert query["state"] == "st"
    assert query["nonce"] == "no"
    assert query["code_challenge_method"] == "S256"
    assert query["code_challenge"] == challenge
    assert "openid" in query["scope"].split()
    # RFC 7636 section 4.1: 43-128 characters of the unreserved set.
    assert re.fullmatch(r"[A-Za-z0-9\-._~]{43,128}", verifier)

    await client.exchange_code("the-code", verifier)
    (post,) = [r for r in idp.requests if r.url.path.endswith("/token")]
    sent = {k: v[0] for k, v in parse_qs(post.content.decode()).items()}
    assert sent["grant_type"] == "authorization_code"
    assert sent["code"] == "the-code"
    assert sent["redirect_uri"] == "https://gw.example.org/auth/callback/default"
    assert sent["client_id"] == CLIENT_ID
    assert sent["client_secret"] == "s3cret"  # in the body, not HTTP Basic
    assert "authorization" not in post.headers
    assert sent["code_verifier"] == verifier
    digest = hashlib.sha256(sent["code_verifier"].encode("ascii")).digest()
    assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == query["code_challenge"]


async def test_a_rejected_code_exchange_is_a_generic_error() -> None:
    def rejecting(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/.well-known/openid-configuration"):
            return _Idp()(request)
        return httpx.Response(400, json={"error": "invalid_grant", "code": "leaked"})

    client = OIDCClient(
        OIDCSettings(enabled=True, issuer=ISSUER, client_id=CLIENT_ID),
        httpx.AsyncClient(transport=httpx.MockTransport(rejecting)),
    )
    with pytest.raises(OIDCError, match="rejected by the identity provider") as exc:
        await client.exchange_code("c", "v")
    assert "leaked" not in str(exc.value)
