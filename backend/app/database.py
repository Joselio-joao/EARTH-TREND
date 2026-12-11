"""Persistência PostgreSQL: contas, sessões e análises privadas."""
import hashlib
import secrets
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from sqlalchemy import (JSON, Column, DateTime, ForeignKey, MetaData, String,
                        Table, Text, create_engine, select, insert, update, delete, text)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import StaticPool
from sqlalchemy.dialects.postgresql import JSONB

metadata = MetaData()
users = Table("users", metadata,
    Column("id", String(36), primary_key=True),
    Column("email", String(254), nullable=False, unique=True, index=True),
    Column("password_hash", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False))
sessions = Table("user_sessions", metadata,
    Column("token_hash", String(64), primary_key=True),
    Column("user_id", String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False))
analyses = Table("analysis_results", metadata,
    Column("id", String(32), primary_key=True),
    Column("user_id", String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True),
    Column("created_at", DateTime(timezone=True), nullable=False, index=True),
    Column("payload", JSON().with_variant(JSONB, "postgresql"), nullable=False))

class Database:
    """Conexões curtas por operação; bloqueio consultivo PostgreSQL partilhado entre workers."""
    def __init__(self, url):
        if url.startswith("postgres://"):
            url = "postgresql+psycopg://" + url[len("postgres://"):]
        elif url.startswith("postgresql://"):
            url = "postgresql+psycopg://" + url[len("postgresql://"):]
        if url.startswith('sqlite'):
            self.engine = create_engine(url, connect_args={'check_same_thread': False}, poolclass=StaticPool)
        else:
            self.engine = create_engine(url, pool_pre_ping=True, pool_size=3, max_overflow=2)
        self._sqlite_lock = threading.Lock()

    def initialize(self):
        metadata.create_all(self.engine)

    @staticmethod
    def new_id():
        return secrets.token_hex(16)

    @staticmethod
    def _token_hash(token):
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def create_user(self, email, password_hash, user_id):
        now = datetime.now(timezone.utc)
        try:
            with self.engine.begin() as conn:
                conn.execute(insert(users).values(id=user_id, email=email,
                    password_hash=password_hash, created_at=now))
        except IntegrityError as exc:
            raise ValueError("Este endereço de email já está registado.") from exc
        return {"id": user_id, "email": email}

    def get_user_by_email(self, email):
        with self.engine.connect() as conn:
            row = conn.execute(select(users).where(users.c.email == email)).mappings().first()
        return dict(row) if row else None

    def issue_session(self, user_id, hours=12):
        token = secrets.token_urlsafe(32)
        now = datetime.now(timezone.utc)
        with self.engine.begin() as conn:
            conn.execute(insert(sessions).values(token_hash=self._token_hash(token),
                user_id=user_id, created_at=now, expires_at=now + timedelta(hours=hours)))
        return token

    def resolve_session(self, token):
        if not token or len(token) > 256:
            return None
        now = datetime.now(timezone.utc)
        with self.engine.begin() as conn:
            row = conn.execute(select(users.c.id, users.c.email)
                .join(sessions, sessions.c.user_id == users.c.id)
                .where(sessions.c.token_hash == self._token_hash(token),
                       sessions.c.expires_at > now)).mappings().first()
            conn.execute(delete(sessions).where(sessions.c.expires_at <= now))
        return dict(row) if row else None

    def revoke_session(self, token):
        if token:
            with self.engine.begin() as conn:
                conn.execute(delete(sessions).where(sessions.c.token_hash == self._token_hash(token)))

    def save(self, result, owner_id=None):
        if not owner_id:
            raise ValueError("A análise tem de pertencer a uma conta autenticada.")
        created = datetime.now(timezone.utc)
        with self.engine.begin() as conn:
            conn.execute(insert(analyses).values(id=result["id"], user_id=owner_id,
                created_at=created, payload=result))

    def load(self, result_id, owner_id=None):
        if not owner_id:
            return None
        with self.engine.connect() as conn:
            row = conn.execute(select(analyses.c.payload).where(
                analyses.c.id == result_id, analyses.c.user_id == owner_id)).first()
        return row[0] if row else None

    def list(self, limit=20, owner_id=None):
        if not owner_id:
            return []
        with self.engine.connect() as conn:
            rows = conn.execute(select(analyses.c.payload).where(
                analyses.c.user_id == owner_id).order_by(analyses.c.created_at.desc()).limit(limit)).all()
        from .storage import summary
        return [summary(row[0]) for row in rows]

    @contextmanager
    def analysis_lock(self):
        """Só permite uma análise global simultânea, mesmo com vários workers/instâncias."""
        if self.engine.dialect.name != "postgresql":
            acquired = self._sqlite_lock.acquire(blocking=False)
            try:
                yield acquired
            finally:
                if acquired:
                    self._sqlite_lock.release()
            return
        conn = self.engine.connect()
        acquired = False
        try:
            acquired = bool(conn.execute(text("SELECT pg_try_advisory_lock(731904221)")).scalar())
            yield acquired
        finally:
            if acquired:
                conn.execute(text("SELECT pg_advisory_unlock(731904221)"))
            conn.close()
