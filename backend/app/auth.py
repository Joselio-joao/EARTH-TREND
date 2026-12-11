"""Autenticação por tokens opacos; apenas o hash do token é persistido."""
import hashlib
import hmac
import re
import secrets
import uuid

from fastapi import HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

bearer = HTTPBearer(auto_error=False)
_EMAIL = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")

def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=64)
    return "scrypt$" + salt.hex() + "$" + digest.hex()

def verify_password(password, encoded):
    try:
        scheme, salt_hex, digest_hex = encoded.split("$", 2)
        if scheme != "scrypt":
            return False
        expected = bytes.fromhex(digest_hex)
        actual = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt_hex),
                                n=2**14, r=8, p=1, dklen=len(expected))
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False

def _database(request):
    db = getattr(request.app.state, "database", None)
    if db is None:
        raise HTTPException(503, detail={"code":"database_unavailable",
            "message":"A autenticação e a análise privada ainda não estão configuradas no servidor."})
    return db

def current_user(request: Request, credentials: HTTPAuthorizationCredentials = None):
    # Dependency overrides can provide credentials; FastAPI injects HTTPBearer below.
    if credentials is None:
        raise HTTPException(401, detail={"code":"authentication_required","message":"Inicia sessão para continuar."},
                            headers={"WWW-Authenticate":"Bearer"})
    user = _database(request).resolve_session(credentials.credentials)
    if not user:
        raise HTTPException(401, detail={"code":"invalid_session","message":"A sessão expirou ou foi revogada."},
                            headers={"WWW-Authenticate":"Bearer"})
    return user

def require_user(request: Request, credentials: HTTPAuthorizationCredentials = None):
    return current_user(request, credentials)
