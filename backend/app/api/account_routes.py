"""Registo e gestão de sessões de utilizador."""
import uuid
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, EmailStr, Field
from fastapi.security import HTTPAuthorizationCredentials

from ..auth import bearer, hash_password, verify_password, current_user
from ..security import enforce_rate_limit

router = APIRouter(prefix="/auth", tags=["contas"])

class Credentials(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)
    password: str = Field(..., min_length=12, max_length=128)

def _email(value):
    value = value.strip().lower()
    if len(value) > 254 or "@" not in value or any(ch.isspace() for ch in value):
        raise HTTPException(422, detail={"code":"invalid_email","message":"Indica um email válido."})
    return value

@router.post("/register")
def register(body: Credentials, request: Request):
    enforce_rate_limit(request, "register", limit=5, window_seconds=3600)
    email = _email(body.email)
    if not __import__("re").match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email):
        raise HTTPException(422, detail={"code":"invalid_email","message":"Indica um email válido."})
    db = getattr(request.app.state, "database", None)
    if db is None:
        raise HTTPException(503, detail={"code":"database_unavailable","message":"Registo temporariamente indisponível."})
    try:
        user = db.create_user(email, hash_password(body.password), str(uuid.uuid4()))
    except ValueError as exc:
        raise HTTPException(409, detail={"code":"email_registered","message":str(exc)}) from exc
    token = db.issue_session(user["id"])
    return {"user":user,"access_token":token,"token_type":"bearer","expires_in":43200}

@router.post("/login")
def login(body: Credentials, request: Request):
    enforce_rate_limit(request, "login", limit=10, window_seconds=900)
    db = getattr(request.app.state, "database", None)
    if db is None:
        raise HTTPException(503, detail={"code":"database_unavailable","message":"Início de sessão temporariamente indisponível."})
    user = db.get_user_by_email(_email(body.email))
    if not user or not verify_password(body.password, user["password_hash"]):
        raise HTTPException(401, detail={"code":"invalid_credentials","message":"Email ou palavra-passe incorretos."},
                            headers={"WWW-Authenticate":"Bearer"})
    token = db.issue_session(user["id"])
    return {"user":{"id":user["id"],"email":user["email"]},"access_token":token,
            "token_type":"bearer","expires_in":43200}

@router.get("/me")
def me(request: Request, credentials: HTTPAuthorizationCredentials = Depends(bearer)):
    return {"user":current_user(request, credentials)}

@router.delete("/session")
def logout(request: Request, credentials: HTTPAuthorizationCredentials = Depends(bearer)):
    user = current_user(request, credentials)
    request.app.state.database.revoke_session(credentials.credentials)
    return {"status":"signed_out","user_id":user["id"]}
