import json
import time
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from backend import main as m
from backend import oidc
from backend.models import OidcIdentity, SessionLocal, User
from sqlalchemy import select


def test_oidc_id_token_signature_and_nonce(monkeypatch):
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
    jwk.update(kid="test-key", alg="RS256", use="sig")
    claims = {
        "iss": "https://auth.example/application/o/kitchen/",
        "aud": "kitchen-client", "sub": "person-1", "nonce": "expected-nonce",
        "iat": int(time.time()), "exp": int(time.time()) + 600,
    }
    token = jwt.encode(claims, private, algorithm="RS256", headers={"kid": "test-key"})

    class FakeResponse:
        def __init__(self, value):
            self.value = value

        def raise_for_status(self):
            pass

        def json(self):
            return self.value

    monkeypatch.setattr(oidc.httpx, "post", lambda *a, **k: FakeResponse({"id_token": token}))
    monkeypatch.setattr(oidc.httpx, "get", lambda *a, **k: FakeResponse({"keys": [jwk]}))
    meta = {"issuer": claims["iss"], "token_endpoint": "https://auth.example/token", "jwks_uri": "https://auth.example/jwks"}
    args = ("code", "verifier", "expected-nonce", claims["iss"], "https://kitchen.example", "kitchen-client", "secret", meta)
    assert oidc.exchange(*args)["sub"] == "person-1"
    with pytest.raises(HTTPException) as error:
        oidc.exchange("code", "verifier", "wrong-nonce", *args[3:])
    assert error.value.status_code == 401
    other_private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    forged = jwt.encode(claims, other_private, algorithm="RS256", headers={"kid": "test-key"})
    monkeypatch.setattr(oidc.httpx, "post", lambda *a, **k: FakeResponse({"id_token": forged}))
    with pytest.raises(HTTPException) as error:
        oidc.exchange(*args)
    assert error.value.status_code == 401


def test_oidc_login_state_identity_and_local_roles(admin, monkeypatch):
    c = admin
    for key, value in {
        "OIDC_ISSUER": "https://auth.example/application/o/kitchen/",
        "OIDC_CLIENT_ID": "kitchen-client",
        "OIDC_CLIENT_SECRET": "secret-for-test",
        "OIDC_PUBLIC_URL": "http://localhost:4321",
    }.items():
        monkeypatch.setenv(key, value)
    meta = {
        "issuer": "https://auth.example/application/o/kitchen/",
        "authorization_endpoint": "https://auth.example/authorize",
        "token_endpoint": "https://auth.example/token",
        "jwks_uri": "https://auth.example/jwks",
    }
    monkeypatch.setattr(m.oidc, "metadata", lambda issuer: meta)
    monkeypatch.setattr(
        m.oidc, "exchange",
        lambda *args: {"sub": "stable-subject-for-test", "preferred_username": "admin"},
    )

    start = c.get("/api/auth/oidc/start", follow_redirects=False)
    assert start.status_code == 302
    query = parse_qs(urlparse(start.headers["location"]).query)
    assert query["code_challenge_method"] == ["S256"]
    assert query["redirect_uri"] == ["http://localhost:4321/api/auth/oidc/callback"]
    assert query["scope"] == ["openid profile email"]
    assert c.get("/api/auth/oidc/callback", params={"state": "wrong", "code": "x"}).status_code == 400

    callback = c.get(
        "/api/auth/oidc/callback",
        params={"state": query["state"][0], "code": "test-code"},
        follow_redirects=False,
    )
    assert callback.status_code == 303
    assert callback.headers["location"] == "http://localhost:4321/"
    me = c.get("/api/auth/me")
    assert me.status_code == 200
    created = me.json()["user"]
    assert created["role"] == "user"
    assert created["username"] != "admin"
    assert c.get("/api/users").status_code == 403
    assert c.get(
        "/api/auth/oidc/callback",
        params={"state": query["state"][0], "code": "test-code"},
        follow_redirects=False,
    ).status_code == 400
    again = c.get("/api/auth/oidc/start", follow_redirects=False)
    again_state = parse_qs(urlparse(again.headers["location"]).query)["state"][0]
    assert c.get(
        "/api/auth/oidc/callback",
        params={"state": again_state, "code": "test-code"},
        follow_redirects=False,
    ).status_code == 303
    assert c.get("/api/auth/me").json()["user"]["id"] == created["id"]
    with SessionLocal() as s:
        identity = s.scalar(select(OidcIdentity).where(OidcIdentity.subject == "stable-subject-for-test"))
        assert identity.user_id == created["id"]
        user = s.get(User, created["id"])
        user.active = False
        s.commit()
    assert c.get("/api/auth/me").status_code == 401
    second = c.get("/api/auth/oidc/start", follow_redirects=False)
    second_state = parse_qs(urlparse(second.headers["location"]).query)["state"][0]
    denied = c.get(
        "/api/auth/oidc/callback",
        params={"state": second_state, "code": "test-code"},
        follow_redirects=False,
    )
    assert denied.status_code == 403
