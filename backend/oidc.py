"""Confidential OpenID Connect client for an Authentik application."""

import base64
import hashlib
import os
from urllib.parse import urlparse

import httpx
import jwt
from fastapi import HTTPException


def configured():
    return all(os.getenv(name) for name in (
        "OIDC_ISSUER", "OIDC_CLIENT_ID", "OIDC_CLIENT_SECRET", "OIDC_PUBLIC_URL"
    ))


def config():
    if not configured():
        raise HTTPException(503, "Authentik ist nicht vollständig konfiguriert")
    issuer = os.environ["OIDC_ISSUER"].rstrip("/") + "/"
    public = os.environ["OIDC_PUBLIC_URL"].rstrip("/")
    for url in (issuer, public):
        parsed = urlparse(url)
        if parsed.scheme != "https" and not (
            parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1")
        ):
            raise HTTPException(503, "OIDC-Adressen müssen HTTPS verwenden")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise HTTPException(503, "Ungültige OIDC-Adresse")
    if urlparse(public).path not in ("", "/"):
        raise HTTPException(503, "OIDC_PUBLIC_URL darf keinen Pfad enthalten")
    return issuer, public, os.environ["OIDC_CLIENT_ID"], os.environ["OIDC_CLIENT_SECRET"]


def metadata(issuer):
    try:
        response = httpx.get(
            issuer + ".well-known/openid-configuration", timeout=8
        )
        response.raise_for_status()
        data = response.json()
        if data.get("issuer", "").rstrip("/") != issuer.rstrip("/"):
            raise ValueError("Issuer stimmt nicht überein")
        for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            endpoint = urlparse(data[key])
            if endpoint.scheme != urlparse(issuer).scheme or endpoint.netloc != urlparse(issuer).netloc:
                raise ValueError("OIDC-Endpunkt liegt außerhalb des Issuers")
        return data
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        raise HTTPException(502, "Authentik-Metadaten nicht verfügbar") from exc


def challenge(verifier):
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def exchange(code, verifier, nonce, issuer, public, client_id, client_secret, meta):
    try:
        response = httpx.post(
            meta["token_endpoint"],
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": public + "/api/auth/oidc/callback",
                "client_id": client_id,
                "client_secret": client_secret,
                "code_verifier": verifier,
            },
            timeout=8,
        )
        response.raise_for_status()
        token = response.json()["id_token"]
        keys_response = httpx.get(meta["jwks_uri"], timeout=8)
        keys_response.raise_for_status()
        keys = jwt.PyJWKSet.from_dict(keys_response.json())
        header = jwt.get_unverified_header(token)
        if header.get("alg") != "RS256":
            raise ValueError("Nicht unterstützter Signaturalgorithmus")
        key = next(k for k in keys.keys if k.key_id == header.get("kid") and k.algorithm_name == "RS256")
        claims = jwt.decode(
            token, key.key, algorithms=["RS256"], audience=client_id,
            issuer=meta["issuer"], options={"require": ["exp", "iat", "iss", "aud", "sub"]},
        )
        if claims.get("nonce") != nonce or not isinstance(claims.get("sub"), str) or not claims["sub"]:
            raise ValueError("OIDC-Nonce oder Subject ungültig")
        return claims
    except (httpx.HTTPError, ValueError, KeyError, StopIteration, jwt.PyJWTError) as exc:
        raise HTTPException(401, "Authentik-Anmeldung konnte nicht geprüft werden") from exc
