"""Local SIGASE server backed by Supabase Postgres."""
from __future__ import annotations

import json
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import time
import threading
import unicodedata
from datetime import date, datetime, timezone
from http.cookies import SimpleCookie
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse
import posixpath

BASE_DIR = Path(__file__).resolve().parent
# Hospedado (Render define PORT; Vercel define VERCEL=1): cookie Secure, HSTS e IP real do cliente.
IS_HOSTED = "PORT" in os.environ or os.environ.get("VERCEL") == "1"
# Only these files (plus anything under /assets/) are served as static content.
# Everything else in the project folder (.env, server.py, .git, backups) stays private.
# Versão clássica (index.html, app.js, styles.css na raiz do projeto) — agora em /classico/.
CLASSIC_FILES = {"/classico": "/index.html", "/classico/index.html": "/index.html", "/app.js": "/app.js", "/styles.css": "/styles.css"}
STATIC_PREFIXES = ("/assets/",)
# Interface atual (React), gerada em web/dist por "npm run build", servida na raiz.
REACT_DIST_DIR = BASE_DIR / "web" / "dist"
REACT_ASSET_PREFIX = "/app/"
LOGIN_MAX_FAILURES = 5
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_LOCK_SECONDS = 15 * 60
LOGIN_IP_MAX_FAILURES = 30
PASSWORD_MIN_LENGTH = 8
COMMON_WEAK_PASSWORDS = {"0000", "00000000", "1234", "12345", "123456", "1234567", "12345678", "123456789", "senha", "senha123", "password", "admin", "admin123", "sigase", "sigase123", "qwerty", "11111111"}
PASSWORD_CHANGE_EXEMPT = {"/api/me", "/api/me/password", "/api/login", "/api/logout", "/api/heartbeat"}


def _password_problem(password: str, login: str = "") -> str | None:
    """Return a user-facing reason if the password is too weak, else None."""
    if not isinstance(password, str) or not PASSWORD_MIN_LENGTH <= len(password) <= 128:
        return f"A senha deve ter de {PASSWORD_MIN_LENGTH} a 128 caracteres."
    lowered = password.casefold()
    if lowered in COMMON_WEAK_PASSWORDS or (login and lowered == login.strip().casefold()) or len(set(password)) <= 2:
        return "Escolha uma senha menos previsível (não use o login, sequências ou repetições)."
    return None


class LoginThrottle:
    """Proteção contra tentativa e erro de senha: bloqueia login+IP (e o IP) após falhas repetidas.

    Fica no banco (tabela login_attempts), e não na memória, para valer entre instâncias do servidor
    (a Vercel roda várias) e sobreviver a reinícios. As chaves são guardadas como hash.
    """

    @staticmethod
    def _keys(ip: str, login: str):
        digest = lambda value: hashlib.sha256(value.encode("utf-8")).hexdigest()
        return ((digest(f"pair|{ip}|{login}"), LOGIN_MAX_FAILURES), (digest(f"ip|{ip}"), LOGIN_IP_MAX_FAILURES))

    def retry_after(self, ip: str, login: str) -> int:
        now = time.time()
        try:
            with connect_db() as db:
                rows = [db.execute("SELECT locked_until FROM login_attempts WHERE key=?", (key,)).fetchone() for key, _ in self._keys(ip, login)]
        except sqlite3.Error as error:
            print(f"[SIGASE DB] Falha ao consultar bloqueio de login: {error}", flush=True)
            return 0
        wait = max([float(row["locked_until"] or 0) - now for row in rows if row] or [0])
        return int(wait) + 1 if wait > 0 else 0

    def failure(self, ip: str, login: str) -> None:
        now = time.time()
        try:
            with connect_db() as db:
                for key, limit in self._keys(ip, login):
                    row = db.execute("SELECT failures, window_start FROM login_attempts WHERE key=?", (key,)).fetchone()
                    failures = 1 if not row or now - float(row["window_start"] or 0) >= LOGIN_WINDOW_SECONDS else int(row["failures"]) + 1
                    window_start = now if failures == 1 else float(row["window_start"])
                    locked_until = now + LOGIN_LOCK_SECONDS if failures >= limit else 0
                    if locked_until:
                        failures = 0
                    db.execute(
                        "INSERT INTO login_attempts (key, failures, window_start, locked_until) VALUES (?,?,?,?) "
                        "ON CONFLICT (key) DO UPDATE SET failures=excluded.failures, window_start=excluded.window_start, "
                        "locked_until=CASE WHEN excluded.locked_until > 0 THEN excluded.locked_until ELSE login_attempts.locked_until END",
                        (key, failures, window_start, locked_until),
                    )
                # Limpeza: entradas antigas sem bloqueio ativo.
                db.execute("DELETE FROM login_attempts WHERE window_start < ? AND locked_until < ?", (now - LOGIN_WINDOW_SECONDS, now))
        except sqlite3.Error as error:
            print(f"[SIGASE DB] Falha ao registrar tentativa de login: {error}", flush=True)

    def success(self, ip: str, login: str) -> None:
        try:
            with connect_db() as db:
                db.execute("DELETE FROM login_attempts WHERE key=?", (self._keys(ip, login)[0][0],))
        except sqlite3.Error as error:
            print(f"[SIGASE DB] Falha ao limpar tentativas de login: {error}", flush=True)


LOGIN_THROTTLE = LoginThrottle()
UNIT_RANKS = ("Cap", "1º Ten", "2º Ten", "STen", "1º Sgt", "2º Sgt", "3º Sgt", "Cb EP", "Sd EP", "Sd EV")
PASSWORD_ITERATIONS = 180_000
ID_TABLES = {"app_users", "task_categories", "tasks", "personnel", "unit_personnel", "documents", "force_maps", "vacation_plan", "duty_scales", "notices"}
SCALE_SWAP_PREFIX = "__TROCA_SERVICO__::"
SCALE_EXCLUDED_PREFIX = "__FORA_ESCALA__::"
SCALE_REST_PREFIX = "__FOLGA_MANUAL__::"
PROFILE_ICONS = {"01_soldado_camuflado.png", "02_soldado_tatico.png", "03_oficial_marinha.png", "04_oficial_marinha_branca.png", "05_soldado_mascara_gas.png", "06_atirador_furtivo.png", "07_soldado_colete.png", "08_soldado_infantaria.png", "09_operador_noturno.png", "10_policial.png", "11_tanque.png", "12_helicoptero.png", "13_caca.png", "14_navio.png", "15_obus.png", "16_cao_militar.png", "17_paraquedas.png", "18_medalha.png", "19_mapa.png", "20_radio_e_binomio.png"}
REQUEST_ACTOR = threading.local()
EDIT_AREAS = {"tasks", "unit", "scales", "documents", "requirements", "force_maps", "vacation"}
REQUIREMENT_KINDS = {"prorrogacao", "adiantamento13"}
# Divisões aceitas das férias (dias de cada parcela). O desconto em férias sai da última parcela.
VACATION_SPLITS = {1: ("30",), 2: ("15+15", "20+10"), 3: ("10+10+10",)}


class DocumentPresence:
    """Quem está com cada documento aberto no editor.

    Fica no banco (tabela document_presence) para valer entre instâncias do servidor (a Vercel roda
    várias) e sobreviver a reinícios. O editor avisa a cada ~20 s; a entrada expira sozinha se a aba
    for fechada sem avisar. O prazo é folgado porque o navegador atrasa os timers de abas em segundo
    plano (até 1 aviso por minuto). Quem salvou por último fica na própria linha do documento
    (updated_by_id/updated_by_name), gravado junto com o salvamento.
    """

    TTL_SECONDS = 120

    @staticmethod
    def _public(row) -> dict:
        return {"user_id": row["user_id"], "name": row["name"], "avatar_icon": row["avatar_icon"] or "", "since": row["since"]}

    def touch(self, db, doc_id: int, user) -> list[dict]:
        """Registra que o usuário está editando e devolve os OUTROS que estão no mesmo documento."""
        now = time.time()
        db.execute("DELETE FROM document_presence WHERE seen_at < ?", (now - self.TTL_SECONDS,))
        db.execute(
            "INSERT INTO document_presence (doc_id, user_id, name, avatar_icon, since, seen_at) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT (doc_id, user_id) DO UPDATE SET seen_at=excluded.seen_at, name=excluded.name, avatar_icon=excluded.avatar_icon",
            (doc_id, user["id"], user["display_name"], user.get("avatar_icon") or "", datetime.now(timezone.utc).isoformat(), now),
        )
        rows = db.execute("SELECT user_id, name, avatar_icon, since FROM document_presence WHERE doc_id=? AND user_id<>? ORDER BY since", (doc_id, user["id"])).fetchall()
        return [self._public(row) for row in rows]

    def leave(self, db, doc_id: int, user_id: int) -> None:
        db.execute("DELETE FROM document_presence WHERE doc_id=? AND user_id=?", (doc_id, user_id))

    def snapshot(self, db) -> dict[str, list[dict]]:
        rows = db.execute("SELECT doc_id, user_id, name, avatar_icon, since FROM document_presence WHERE seen_at >= ? ORDER BY since", (time.time() - self.TTL_SECONDS,)).fetchall()
        editing: dict[str, list[dict]] = {}
        for row in rows:
            editing.setdefault(str(row["doc_id"]), []).append(self._public(row))
        return editing

    @staticmethod
    def last_save(row) -> dict:
        """Quem gravou a versão atual do documento (nome vazio em documentos salvos antes da 2.6)."""
        return {"updated_at": str(row["updated_at"]), "user_id": row.get("updated_by_id"), "name": row.get("updated_by_name") or ""}

    def forget(self, db, doc_id: int) -> None:
        db.execute("DELETE FROM document_presence WHERE doc_id=?", (doc_id,))


DOCUMENT_PRESENCE = DocumentPresence()


def _scale_assignment_service(value):
    if not isinstance(value, str):
        return None
    if value.startswith(SCALE_SWAP_PREFIX):
        try:
            return json.loads(value[len(SCALE_SWAP_PREFIX):]).get("service")
        except (ValueError, AttributeError):
            return None
    if value.startswith(SCALE_EXCLUDED_PREFIX):
        return None
    if value.startswith(SCALE_REST_PREFIX):
        return None
    return value


def _scale_assignment_excluded(value):
    return isinstance(value, str) and value.startswith(SCALE_EXCLUDED_PREFIX)


def _password_hash(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PASSWORD_ITERATIONS)
    return f"{salt.hex()}:{digest.hex()}"


def _verify_password(password: str, encoded: str) -> bool:
    try:
        salt_hex, digest_hex = encoded.split(":", 1)
        expected = bytes.fromhex(digest_hex)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), PASSWORD_ITERATIONS)
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


_DUMMY_PASSWORD_HASH = _password_hash(secrets.token_urlsafe(16))


def _normalize_function(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def _canonical_unit_rank(value: str) -> str | None:
    key = "".join(char for char in _normalize_function(value).replace("º", "o").replace("°", "o") if char.isalnum())
    aliases = {
        "cap": "Cap", "capitao": "Cap",
        "1oten": "1º Ten", "1otenente": "1º Ten", "tenente": "1º Ten",
        "2oten": "2º Ten", "2otenente": "2º Ten",
        "sten": "STen", "subten": "STen", "subtenente": "STen",
        "1osgt": "1º Sgt", "1osargento": "1º Sgt", "1sargento": "1º Sgt",
        "2osgt": "2º Sgt", "2osargento": "2º Sgt", "2sargento": "2º Sgt",
        "3osgt": "3º Sgt", "3osargento": "3º Sgt", "3sargento": "3º Sgt",
        "cbep": "Cb EP", "caboep": "Cb EP", "cb": "Cb EP", "cabo": "Cb EP",
        "sdep": "Sd EP", "soldadoep": "Sd EP", "sd": "Sd EP", "soldado": "Sd EP",
        "sdev": "Sd EV", "soldadoev": "Sd EV",
    }
    return aliases.get(key)


def _load_env_file() -> None:
    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), value)


def _postgres_sql(sql: str) -> str:
    sql = re.sub(r"\s+COLLATE\s+NOCASE\b", "", sql, flags=re.IGNORECASE)
    sql = re.sub(r"datetime\('now'\s*,\s*'\+1 hour'\)", "(CURRENT_TIMESTAMP + INTERVAL '1 hour')", sql, flags=re.IGNORECASE)
    return sql.replace("?", "%s")


def _clean_row(row):
    if row is None:
        return None
    return {key: (value.isoformat(sep=" ") if hasattr(value, "isoformat") and value.__class__.__name__ == "datetime" else value) for key, value in row.items()}


class PostgresCursor:
    def __init__(self, cursor, lastrowid=None):
        self._cursor = cursor
        self.lastrowid = lastrowid

    @property
    def rowcount(self):
        return self._cursor.rowcount

    def fetchone(self):
        return _clean_row(self._cursor.fetchone())

    def fetchall(self):
        return [_clean_row(row) for row in self._cursor.fetchall()]


class PostgresConnection:
    def __init__(self, connection, psycopg_module):
        self._connection = connection
        self._psycopg = psycopg_module

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        try:
            if exc_type:
                self._connection.rollback()
            else:
                self._connection.commit()
        finally:
            self._connection.close()
        return False

    def execute(self, sql: str, params=()):
        sql = _postgres_sql(sql)
        lastrowid = None
        match = re.match(r"\s*INSERT\s+INTO\s+([a-z_]+)", sql, re.IGNORECASE)
        if match and match.group(1).lower() in ID_TABLES and " RETURNING " not in sql.upper():
            sql = sql.rstrip().rstrip(";") + " RETURNING id"
            needs_id = True
        else:
            needs_id = False
        try:
            cursor = self._connection.execute(sql, params, prepare=False)
            if needs_id:
                inserted = cursor.fetchone()
                lastrowid = inserted["id"] if inserted else None
            return PostgresCursor(cursor, lastrowid)
        except self._psycopg.IntegrityError as error:
            raise sqlite3.IntegrityError(str(error)) from error
        except self._psycopg.Error as error:
            raise sqlite3.DatabaseError(str(error)) from error

    def executemany(self, sql: str, params):
        try:
            return PostgresCursor(self._connection.cursor().executemany(_postgres_sql(sql), params))
        except self._psycopg.IntegrityError as error:
            raise sqlite3.IntegrityError(str(error)) from error
        except self._psycopg.Error as error:
            raise sqlite3.DatabaseError(str(error)) from error


def connect_db() -> PostgresConnection:
    _load_env_file()
    database_url = os.environ.get("SUPABASE_DATABASE_URL", "").strip()
    if not database_url:
        raise sqlite3.DatabaseError("Configure SUPABASE_DATABASE_URL no arquivo .env usando a string de conexão do Supabase.")
    try:
        import psycopg
        from psycopg.rows import dict_row
        connection = psycopg.connect(database_url, sslmode="require", prepare_threshold=None, row_factory=dict_row, connect_timeout=10)
        connection.execute("SELECT set_config('sigase.actor_id', %s, true), set_config('sigase.actor_name', %s, true)", (getattr(REQUEST_ACTOR, "user_id", ""), getattr(REQUEST_ACTOR, "display_name", "")), prepare=False)
        return PostgresConnection(connection, psycopg)
    except ImportError as error:
        raise sqlite3.DatabaseError("Dependência ausente. Instale com: python -m pip install -r requirements.txt") from error
    except Exception as error:
        if error.__class__.__module__.startswith("psycopg"):
            raise sqlite3.DatabaseError(f"Falha ao conectar ao Supabase: {error}") from error
        raise


SCHEMA_VERSION_TABLE = "public.sigase_schema_version"
SCHEMA_LOCK_TIMEOUT = "8s"
SCHEMA_MAX_ATTEMPTS = 6


def _seed_defaults(db) -> None:
    db.executemany("INSERT INTO task_categories (name) VALUES (?) ON CONFLICT DO NOTHING", [(name,) for name in ("Férias", "Aditamentos", "Pernoites")])
    if db.execute("SELECT COUNT(*) AS count FROM app_users").fetchone()["count"] == 0:
        db.execute(
            "INSERT INTO app_users (display_name,login,password_hash,role,functions_json,must_change_password) VALUES (?,?,?,?,?,TRUE)",
            ("Administrador", "0000", _password_hash("0000"), "admin", "[]"),
        )


def _stored_schema_hash(db) -> str | None:
    if not db.execute("SELECT to_regclass(?) AS name", (SCHEMA_VERSION_TABLE,)).fetchone()["name"]:
        return None
    row = db.execute(f"SELECT schema_hash FROM {SCHEMA_VERSION_TABLE} WHERE id=1").fetchone()
    return row["schema_hash"] if row else None


def initialize_db() -> None:
    """Apply supabase/schema.sql only when it changed since the last successful run.

    Re-running the DDL on every start needs exclusive table locks and deadlocks
    with other SIGASE instances (e.g. Render) that are serving requests on the
    same database. The applied schema's hash is stored, so normal restarts only
    run a quick read.
    """
    schema_path = BASE_DIR / "supabase" / "schema.sql"
    if not schema_path.exists():
        raise sqlite3.DatabaseError("Arquivo supabase/schema.sql não foi encontrado.")
    schema_text = schema_path.read_text(encoding="utf-8")
    schema_hash = hashlib.sha256(schema_text.encode("utf-8")).hexdigest()
    schema_statements = [statement for statement in schema_text.split(";") if statement.strip()]

    with connect_db() as db:
        if _stored_schema_hash(db) == schema_hash:
            _seed_defaults(db)
            print("[SIGASE] Banco já está atualizado.", flush=True)
            return

    print("[SIGASE] Aplicando atualização do schema no banco...", flush=True)
    for attempt in range(1, SCHEMA_MAX_ATTEMPTS + 1):
        try:
            with connect_db() as db:
                # Serialize bootstrap between SIGASE instances, and give up on a
                # busy table quickly instead of deadlocking with live requests.
                db.execute("SELECT pg_advisory_xact_lock(73122026001)")
                if _stored_schema_hash(db) == schema_hash:
                    _seed_defaults(db)
                    return
                db.execute(f"SET LOCAL lock_timeout = '{SCHEMA_LOCK_TIMEOUT}'")
                for statement in schema_statements:
                    db.execute(statement)
                db.execute(f"CREATE TABLE IF NOT EXISTS {SCHEMA_VERSION_TABLE} (id SMALLINT PRIMARY KEY CHECK (id = 1), schema_hash TEXT NOT NULL, applied_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP)")
                db.execute(f"ALTER TABLE {SCHEMA_VERSION_TABLE} ENABLE ROW LEVEL SECURITY")
                db.execute(f"REVOKE ALL ON TABLE {SCHEMA_VERSION_TABLE} FROM anon, authenticated")
                db.execute(
                    f"INSERT INTO {SCHEMA_VERSION_TABLE} (id, schema_hash, applied_at) VALUES (1, ?, CURRENT_TIMESTAMP) "
                    "ON CONFLICT (id) DO UPDATE SET schema_hash=EXCLUDED.schema_hash, applied_at=EXCLUDED.applied_at",
                    (schema_hash,),
                )
                _seed_defaults(db)
            print("[SIGASE] Schema atualizado.", flush=True)
            return
        except sqlite3.DatabaseError as error:
            message = str(error).lower()
            busy = "deadlock detected" in message or "lock timeout" in message
            if not busy or attempt == SCHEMA_MAX_ATTEMPTS:
                raise
            wait = 2 * attempt
            print(f"[SIGASE] Banco ocupado por outra conexão (tentativa {attempt}/{SCHEMA_MAX_ATTEMPTS}); tentando de novo em {wait}s...", flush=True)
            # PostgreSQL aborts the whole transaction; the context manager rolled it back.
            time.sleep(wait)


def apply_unit_seniority(db, record: dict, person_id: int | None = None) -> str | None:
    existing = db.execute("SELECT id, rank, seniority_order FROM unit_personnel WHERE id=?", (person_id,)).fetchone() if person_id is not None else None
    if person_id is not None and existing is None:
        return "Cadastro não encontrado."
    if person_id is None:
        peers = db.execute("SELECT COUNT(*) AS count FROM unit_personnel WHERE rank=?", (record["rank"],)).fetchone()["count"]
    else:
        peers = db.execute("SELECT COUNT(*) AS count FROM unit_personnel WHERE rank=? AND id<>?", (record["rank"], person_id)).fetchone()["count"]
    position = int(record.get("seniority_order") or peers + 1)
    if position < 1 or position > peers + 1:
        return f"A antiguidade deve ficar entre 1 e {peers + 1} nesta graduação."
    record["seniority_order"] = position
    if existing is None:
        db.execute("UPDATE unit_personnel SET seniority_order=seniority_order+1 WHERE rank=? AND seniority_order>=?", (record["rank"], position))
        return None
    old_rank = existing["rank"]
    old_position = int(existing["seniority_order"] or 0)
    if old_rank == record["rank"]:
        if position < old_position:
            db.execute("UPDATE unit_personnel SET seniority_order=seniority_order+1 WHERE rank=? AND id<>? AND seniority_order>=? AND seniority_order<?", (old_rank, person_id, position, old_position))
        elif position > old_position:
            db.execute("UPDATE unit_personnel SET seniority_order=seniority_order-1 WHERE rank=? AND id<>? AND seniority_order>? AND seniority_order<=?", (old_rank, person_id, old_position, position))
    else:
        db.execute("UPDATE unit_personnel SET seniority_order=seniority_order-1 WHERE rank=? AND id<>? AND seniority_order>?", (old_rank, person_id, old_position))
        db.execute("UPDATE unit_personnel SET seniority_order=seniority_order+1 WHERE rank=? AND seniority_order>=?", (record["rank"], position))
    return None

class SigaseHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(BASE_DIR), **kwargs)

    def log_message(self, fmt, *args):
        # Log requests for local troubleshooting; request bodies are never logged.
        print(f"[SIGASE HTTP] {fmt % args}", flush=True)

    def end_headers(self):
        if not urlparse(self.path).path.startswith("/api/"):
            self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        if IS_HOSTED:
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        super().end_headers()

    # --- request dispatch -------------------------------------------------

    def _begin_request(self) -> bool:
        """Reset per-request state and apply global gates. Returns False if the request was answered."""
        self._user_cache = None
        self._user_cache_loaded = False
        path = urlparse(self.path).path
        if path.startswith("/api/") and path not in PASSWORD_CHANGE_EXEMPT:
            record = self._current_user_record()
            if record and record.get("must_change_password"):
                self._json(403, {"error": "Altere sua senha para continuar.", "code": "password_change_required"})
                return False
        return True

    def do_GET(self):
        if self._begin_request():
            self._handle_get()

    def do_HEAD(self):
        if self._static_target() is None:
            self.send_error(404)
            return
        super().do_HEAD()

    def do_POST(self):
        if self._begin_request():
            self._handle_post()

    def do_PUT(self):
        if self._begin_request():
            self._handle_put()

    def do_DELETE(self):
        if self._begin_request():
            self._handle_delete()

    def _static_target(self) -> str | None:
        """Map a request path to an allowed static file path, or None if it must not be served."""
        raw = urlparse(self.path).path
        decoded = posixpath.normpath(unquote(raw))
        react_index = REACT_DIST_DIR / "index.html"
        # Raiz: interface atual (React). Se o build não existir, cai na versão clássica.
        if decoded in ("/", "/index.html"):
            return "/web/dist/index.html" if react_index.is_file() else "/index.html"
        # Arquivos gerados pelo build do React (/app/...).
        if decoded.startswith(REACT_ASSET_PREFIX):
            relative = decoded[1:]
            if any(part.startswith(".") for part in relative.split("/")) or not (REACT_DIST_DIR / relative).is_file():
                return None
            return f"/web/dist/{relative}"
        if decoded in CLASSIC_FILES:
            return CLASSIC_FILES[decoded]
        if raw.endswith("/") and raw != "/":
            return None
        if decoded.startswith(STATIC_PREFIXES):
            parts = decoded.split("/")
            if any(part.startswith(".") for part in parts if part) or not (BASE_DIR / decoded.lstrip("/")).is_file():
                return None
            return decoded
        return None

    def _serve_static(self) -> None:
        raw = urlparse(self.path).path
        decoded = posixpath.normpath(unquote(raw))
        # Endereço antigo da interface nova: redireciona para a raiz (o navegador mantém o #/tela).
        if decoded == "/novo" or decoded.startswith("/novo/"):
            self.send_response(301)
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        # /classico (sem barra) vira /classico/ para os caminhos relativos funcionarem.
        if raw == "/classico":
            self.send_response(301)
            self.send_header("Location", "/classico/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        target = self._static_target()
        if target is None:
            self._json(404, {"error": "Arquivo não encontrado."})
            return
        query = urlparse(self.path).query
        self.path = target + (f"?{query}" if query else "")
        super().do_GET()

    def _client_ip(self) -> str:
        if IS_HOSTED:
            forwarded = self.headers.get("X-Forwarded-For", "")
            if forwarded:
                return forwarded.split(",")[0].strip()
        return self.client_address[0]

    def _session_cookie(self, token: str, max_age: int) -> str:
        secure = IS_HOSTED or self.headers.get("X-Forwarded-Proto", "").lower() == "https"
        return f"sigase_session={token}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Strict" + ("; Secure" if secure else "")

    def _session_token_hash(self) -> str:
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except Exception:
            return ""
        token = cookie.get("sigase_session")
        return hashlib.sha256(token.value.encode("utf-8")).hexdigest() if token else ""

    def _json(self, status: int, payload: dict, headers: dict | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    @staticmethod
    def _presence_document_id(path: str) -> int | None:
        match = re.fullmatch(r"/api/documents/(\d{1,12})/presence", path)
        return int(match.group(1)) if match else None

    def _body(self, limit: int = 32_000) -> dict:
        size = min(int(self.headers.get("Content-Length", "0")), limit)
        try:
            parsed = json.loads(self.rfile.read(size) or b"{}")
            return parsed if isinstance(parsed, dict) else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}

    def _current_user(self) -> str | None:
        record = self._current_user_record()
        return record["display_name"] if record else None

    def _current_user_record(self, refresh: bool = False):
        # Cached for the duration of a single request: several permission checks
        # used to open a new Supabase connection each.
        if getattr(self, "_user_cache_loaded", False) and not refresh:
            return self._user_cache
        record = None
        try:
            token_hash = self._session_token_hash()
            if token_hash:
                with connect_db() as db:
                    record = db.execute("SELECT u.* FROM app_users u JOIN user_sessions s ON s.user_id=u.id WHERE s.token_hash=? AND s.expires_at>CURRENT_TIMESTAMP", (token_hash,)).fetchone()
        except (AttributeError, KeyError, sqlite3.Error):
            return None
        REQUEST_ACTOR.user_id = str(record["id"]) if record else ""
        REQUEST_ACTOR.display_name = record["display_name"] if record else ""
        self._user_cache, self._user_cache_loaded = record, True
        return record

    def _require_user(self) -> str | None:
        user = self._current_user()
        if user is None:
            self._json(401, {"error": "Entre no SIGASE para continuar."})
        return user

    def _require_admin(self) -> str | None:
        user = self._require_user()
        record = self._current_user_record() if user else None
        if user and (not record or record["role"] != "admin"):
            self._json(403, {"error": "Esta ação exige o nível de permissão Administrador."})
            return None
        return user

    def _require_area(self, area: str) -> str | None:
        user = self._require_user()
        record = self._current_user_record() if user else None
        if not user:
            return None
        if record and record["role"] == "admin":
            return user
        try:
            permissions = json.loads(record["permissions_json"] or "[]") if record else []
        except (TypeError, ValueError):
            permissions = []
        if record and record["role"] == "editor" and area in permissions:
            return user
        self._json(403, {"error": "Seu perfil não tem permissão de edição nesta área."})
        return None

    @staticmethod
    def _user_record(row: sqlite3.Row) -> dict:
        record = dict(row)
        record.pop("password_hash", None)
        record["functions"] = json.loads(record.pop("functions_json"))
        record["permissions"] = json.loads(record.pop("permissions_json", "[]") or "[]")
        return record

    def _user_payload(self, record: sqlite3.Row) -> dict:
        permissions = json.loads(record["permissions_json"] or "[]") if record["permissions_json"] else []
        admin = record["role"] == "admin"
        can_edit = lambda area: admin or (record["role"] == "editor" and area in permissions)
        return {
            "id": record["id"], "user": record["display_name"], "role": record["role"],
            "functions": json.loads(record["functions_json"]),
            "avatar_icon": record["avatar_icon"],
            "permissions": permissions,
            "canEditTasks": can_edit("tasks"),
            "canEditPersonnel": can_edit("unit"),
            "canEditDocuments": can_edit("documents"),
            "canEditRequirements": can_edit("requirements"),
            "canEditForceMaps": can_edit("force_maps"),
            "canEditVacation": can_edit("vacation"),
            "canManageUsers": admin,
            "canEditScales": can_edit("scales"),
            "canManageNotices": admin,
            "mustChangePassword": bool(record.get("must_change_password")),
        }

    def _handle_get(self):
        path = urlparse(self.path).path
        if path == "/healthz":
            try:
                with connect_db() as db:
                    db.execute("SELECT 1").fetchone()
                self._json(200, {"ok": True, "service": "SIGASE local"})
            except sqlite3.Error:
                self._json(503, {"ok": False, "error": "Banco Supabase indisponível. Verifique a conexão e o arquivo .env."})
            return
        if Path(path).name.startswith("sigase.sqlite3") or path.endswith(".db"):
            self._json(404, {"error": "Arquivo não encontrado."})
            return
        if path == "/api/demo-users":
            self._json(404, {"error": "Rota não encontrada."})
            return
        if path == "/api/me":
            record = self._current_user_record()
            if not record:
                self._require_user()
            else:
                self._json(200, self._user_payload(record))
            return
        if path == "/api/release-note":
            current = self._current_user_record()
            if not current:
                self._require_user()
                return
            version = parse_qs(urlparse(self.path).query).get("version", [""])[0].strip()
            if not version or len(version) > 30:
                self._json(400, {"error": "Informe uma versão válida."})
                return
            with connect_db() as db:
                row = db.execute(
                    "SELECT 1 FROM release_note_acknowledgments WHERE user_id=? AND version=?",
                    (current["id"], version),
                ).fetchone()
            self._json(200, {"acknowledged": bool(row)})
            return
        if path == "/api/history":
            if not self._require_admin():
                return
            try:
                with connect_db() as db:
                    rows = db.execute("SELECT id,actor_name,action,entity,entity_label,created_at FROM audit_log ORDER BY created_at DESC,id DESC LIMIT 250").fetchall()
                    online = db.execute("SELECT u.id,u.display_name,u.avatar_icon,s.last_seen FROM user_sessions s JOIN app_users u ON u.id=s.user_id WHERE s.expires_at>CURRENT_TIMESTAMP AND s.last_seen>CURRENT_TIMESTAMP-INTERVAL '2 minutes' GROUP BY u.id,u.display_name,u.avatar_icon,s.last_seen ORDER BY u.display_name COLLATE NOCASE").fetchall()
                self._json(200, {"entries": [dict(row) for row in rows], "online": [dict(row) for row in online]})
            except sqlite3.Error as error:
                print(f"[SIGASE DB] Falha ao carregar histórico: {error}", flush=True)
                self._json(503, {"error": "Execute a migração de histórico do Supabase para habilitar esta página."})
            return
        if path == "/api/users":
            if not self._require_user():
                return
            with connect_db() as db:
                rows = db.execute("SELECT id,display_name,login,role,functions_json,permissions_json,avatar_icon,created_at,updated_at FROM app_users ORDER BY display_name COLLATE NOCASE").fetchall()
            self._json(200, {"users": [self._user_record(row) for row in rows]})
            return
        if path == "/api/task-categories":
            if not self._require_user():
                return
            with connect_db() as db:
                rows = db.execute("SELECT id,name FROM task_categories ORDER BY name COLLATE NOCASE").fetchall()
            self._json(200, {"categories": [dict(row) for row in rows]})
            return
        if path == "/api/tasks":
            current = self._current_user_record()
            if not current:
                self._require_user()
                return
            with connect_db() as db:
                rows = db.execute("""SELECT t.*, r.display_name AS requester, a.display_name AS assignee
                    FROM tasks t JOIN app_users r ON r.id=t.requester_id JOIN app_users a ON a.id=t.assignee_id
                    ORDER BY t.created_at DESC, t.id DESC""").fetchall()
                tasks = []
                for row in rows:
                    task = self._task_record(row)
                    assignees = db.execute(
                        """SELECT u.id, u.display_name FROM task_assignees ta
                           JOIN app_users u ON u.id=ta.user_id WHERE ta.task_id=?
                           ORDER BY u.display_name COLLATE NOCASE""",
                        (row["id"],),
                    ).fetchall()
                    if not assignees:
                        assignees = [{"id": row["assignee_id"], "display_name": row["assignee"]}]
                    task["assignees"] = [dict(item) for item in assignees]
                    task["assignee_ids"] = [item["id"] for item in assignees]
                    task["assignee"] = ", ".join(item["display_name"] for item in assignees)
                    tasks.append(task)
            self._json(200, {"tasks": tasks})
            return
        if path == "/api/notices":
            current_user = self._current_user_record()
            if not current_user:
                self._require_user()
                return
            with connect_db() as db:
                rows = db.execute(
                    """SELECT n.*,
                              EXISTS(SELECT 1 FROM notice_recipients nr WHERE nr.notice_id=n.id AND nr.user_id=?) AS is_recipient,
                              (SELECT nr.acknowledged_at FROM notice_recipients nr WHERE nr.notice_id=n.id AND nr.user_id=?) AS acknowledged_at
                       FROM notices n
                       WHERE LOWER(n.created_by)=LOWER(?)
                          OR EXISTS(SELECT 1 FROM notice_recipients nr WHERE nr.notice_id=n.id AND nr.user_id=?)
                       ORDER BY n.notice_date DESC, n.id DESC""",
                    (current_user["id"], current_user["id"], current_user["display_name"], current_user["id"]),
                ).fetchall()
            self._json(200, {"notices": [self._notice_payload(row, current_user) for row in rows]})
            return
        if path == "/api/personnel":
            if not self._require_user():
                return
            with connect_db() as db:
                rows = db.execute("SELECT id, name, rank, function, section, status, created_at, updated_at FROM personnel ORDER BY rank, name COLLATE NOCASE").fetchall()
            self._json(200, {"personnel": [dict(row) for row in rows]})
            return
        if path == "/api/unit-personnel":
            if not self._require_user():
                return
            with connect_db() as db:
                rows = db.execute("SELECT * FROM unit_personnel ORDER BY full_name COLLATE NOCASE").fetchall()
            self._json(200, {"personnel": [self._unit_record(row) for row in rows]})
            return
        if path == "/api/documents/presence":
            if not self._require_user():
                return
            with connect_db() as db:
                editing = DOCUMENT_PRESENCE.snapshot(db)
            self._json(200, {"editing": editing})
            return
        if path == "/api/documents":
            if not self._require_user():
                return
            kind = parse_qs(urlparse(self.path).query).get("kind", [None])[0]
            if kind not in ("aditamento", "pernoite", "fatd", "prorrogacao", "adiantamento13"):
                self._json(400, {"error": "Selecione a área documental."})
                return
            with connect_db() as db:
                rows = db.execute("SELECT * FROM documents WHERE kind=? ORDER BY document_date DESC, id DESC", (kind,)).fetchall()
            self._json(200, {"documents": [self._document_record(row) for row in rows]})
            return
        if path == "/api/force-maps":
            if not self._require_user():
                return
            with connect_db() as db:
                rows = db.execute("SELECT * FROM force_maps ORDER BY activity_date DESC, id DESC").fetchall()
            self._json(200, {"maps": [self._force_map_record(row) for row in rows]})
            return
        if path == "/api/vacation-plan":
            if not self._require_user():
                return
            with connect_db() as db:
                rows = db.execute("SELECT v.*, p.full_name, p.rank FROM vacation_plan v JOIN unit_personnel p ON p.id=v.person_id ORDER BY v.start_date, p.full_name COLLATE NOCASE").fetchall()
            self._json(200, {"periods": [dict(row) for row in rows]})
            return
        if path == "/api/service-scales":
            if not self._require_user():
                return
            with connect_db() as db:
                rows = db.execute("SELECT * FROM duty_scales ORDER BY name COLLATE NOCASE").fetchall()
                roster = {row["id"]: dict(row) for row in db.execute("SELECT id, full_name, war_name, rank, military_number FROM unit_personnel").fetchall()}
            scales = [self._scale_record(row, roster) for row in rows]
            self._json(200, {"scales": scales})
            return
        if path.startswith("/api/"):
            self._json(404, {"error": "Rota não encontrada."})
            return
        self._serve_static()

    def _handle_post(self):
        path = urlparse(self.path).path
        if path == "/api/heartbeat":
            current = self._current_user_record()
            if not current:
                self._require_user()
                return
            token_hash = self._session_token_hash()
            with connect_db() as db:
                db.execute("UPDATE user_sessions SET last_seen=CURRENT_TIMESTAMP WHERE token_hash=? AND user_id=?", (token_hash, current["id"]))
            self._json(200, {"ok": True})
            return
        presence_id = self._presence_document_id(path)
        if presence_id is not None:
            # Aviso periódico do editor aberto: "estou editando". Devolve quem mais está no documento
            # e a versão salva no banco, para o editor avisar se alguém salvou enquanto isso.
            current = self._current_user_record()
            if not current:
                self._require_user()
                return
            with connect_db() as db:
                row = db.execute("SELECT updated_at, updated_by_id, updated_by_name FROM documents WHERE id=?", (presence_id,)).fetchone()
                if not row:
                    DOCUMENT_PRESENCE.forget(db, presence_id)
                else:
                    others = DOCUMENT_PRESENCE.touch(db, presence_id, current)
            if not row:
                self._json(404, {"error": "Documento não encontrado.", "code": "document_missing"})
                return
            self._json(200, {"editors": others, "saved": DOCUMENT_PRESENCE.last_save(row)})
            return
        if path == "/api/tasks":
            if not self._require_area("tasks"):
                return
            current = self._current_user_record()
            if not current:
                self._require_user()
                return
            body = self._body()
            title, description = body.get("title"), body.get("description", "")
            priority, due_date = body.get("priority"), body.get("due")
            raw_assignee_ids = body.get("assignee_ids")
            if raw_assignee_ids is None:
                raw_assignee_ids = [body.get("assignee_id")]
            if not isinstance(raw_assignee_ids, list):
                raw_assignee_ids = []
            try:
                assignee_ids = list(dict.fromkeys(int(value) for value in raw_assignee_ids))
            except (TypeError, ValueError):
                assignee_ids = []
            assignee_id = assignee_ids[0] if assignee_ids else None
            try:
                parsed_due = date.fromisoformat(due_date).isoformat() if isinstance(due_date, str) else None
            except ValueError:
                parsed_due = None
            if not isinstance(title, str) or not title.strip() or len(title.strip()) > 120:
                self._json(400, {"error": "Informe um título com até 120 caracteres."})
                return
            if not isinstance(description, str) or len(description) > 2000:
                self._json(400, {"error": "A descrição deve ter até 2.000 caracteres."})
                return
            if priority not in ("Baixa", "Média", "Alta") or not parsed_due:
                self._json(400, {"error": "Informe uma prioridade e um prazo válidos."})
                return
            with connect_db() as db:
                recipients = db.execute(
                    f"SELECT id,display_name FROM app_users WHERE id IN ({','.join('?' for _ in assignee_ids)}) ORDER BY display_name COLLATE NOCASE" if assignee_ids else "SELECT id,display_name FROM app_users WHERE 1=0",
                    assignee_ids,
                ).fetchall()
                if not assignee_ids or len(recipients) != len(assignee_ids):
                    self._json(400, {"error": "Selecione ao menos um responsável válido."})
                    return
                classification = body.get("classification", "")
                if not isinstance(classification, str):
                    classification = ""
                now = datetime.now(timezone.utc).isoformat()
                events = [["Criada", current["display_name"], now]]
                cur = db.execute("""INSERT INTO tasks
                    (title,description,classification,requester_id,assignee_id,priority,due_date,status,events_json,updated_at)
                    VALUES (?,?,?,?,?,?,?,'Pendente',?,CURRENT_TIMESTAMP)""",
                    (title.strip(), description.strip(), classification[:120], current["id"], assignee_id, priority, parsed_due, json.dumps(events, ensure_ascii=False)))
                db.executemany("INSERT INTO task_assignees (task_id,user_id) VALUES (?,?)", [(cur.lastrowid, uid) for uid in assignee_ids])
                row = db.execute("""SELECT t.*, r.display_name AS requester, a.display_name AS assignee
                    FROM tasks t JOIN app_users r ON r.id=t.requester_id JOIN app_users a ON a.id=t.assignee_id WHERE t.id=?""", (cur.lastrowid,)).fetchone()
                task = self._task_record(row)
                task["assignees"] = [dict(item) for item in recipients]
                task["assignee_ids"] = [item["id"] for item in recipients]
                task["assignee"] = ", ".join(item["display_name"] for item in recipients)
            self._json(201, {"task": task})
            return
        if path == "/api/login":
            body = self._body()
            login, password = body.get("login"), body.get("password")
            if not isinstance(login, str) or not isinstance(password, str) or not login.strip() or len(login) > 40 or len(password) > 128:
                self._json(400, {"error": "Informe o login e a senha."})
                return
            ip, login_key = self._client_ip(), login.strip().casefold()
            wait = LOGIN_THROTTLE.retry_after(ip, login_key)
            if wait:
                minutes = max(1, (wait + 59) // 60)
                self._json(429, {"error": f"Muitas tentativas de acesso. Aguarde {minutes} min e tente novamente."}, {"Retry-After": str(wait)})
                return
            with connect_db() as db:
                record = db.execute("SELECT * FROM app_users WHERE LOWER(login)=LOWER(?)", (login.strip(),)).fetchone()
                # Hash even for unknown logins so response time does not reveal which logins exist.
                valid = _verify_password(password, record["password_hash"] if record else _DUMMY_PASSWORD_HASH) and record is not None
                if not valid:
                    LOGIN_THROTTLE.failure(ip, login_key)
                    self._json(401, {"error": "Login ou senha inválidos."})
                    return
                LOGIN_THROTTLE.success(ip, login_key)
                if not record.get("must_change_password") and _password_problem(password, record["login"]):
                    db.execute("UPDATE app_users SET must_change_password=TRUE WHERE id=?", (record["id"],))
                    record = {**record, "must_change_password": True}
                db.execute("DELETE FROM user_sessions WHERE expires_at<=CURRENT_TIMESTAMP")
                token = secrets.token_urlsafe(32)
                token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
                db.execute("INSERT INTO user_sessions (token_hash,user_id,expires_at) VALUES (?,?,datetime('now','+1 hour'))", (token_hash, record["id"]))
            self._json(200, self._user_payload(record), {"Set-Cookie": self._session_cookie(token, 3600)})
            return
        if path == "/api/me/password":
            current = self._current_user_record()
            if not current:
                self._require_user()
                return
            body = self._body()
            current_password, new_password = body.get("current_password"), body.get("new_password")
            if not isinstance(current_password, str) or not isinstance(new_password, str):
                self._json(400, {"error": "Informe a senha atual e a nova senha."})
                return
            ip, login_key = self._client_ip(), current["login"].casefold()
            if LOGIN_THROTTLE.retry_after(ip, login_key):
                self._json(429, {"error": "Muitas tentativas. Aguarde alguns minutos e tente novamente."})
                return
            if not _verify_password(current_password, current["password_hash"]):
                LOGIN_THROTTLE.failure(ip, login_key)
                self._json(400, {"error": "A senha atual está incorreta."})
                return
            problem = _password_problem(new_password, current["login"])
            if problem:
                self._json(400, {"error": problem})
                return
            if new_password == current_password:
                self._json(400, {"error": "A nova senha deve ser diferente da atual."})
                return
            token_hash = self._session_token_hash()
            with connect_db() as db:
                db.execute("UPDATE app_users SET password_hash=?, must_change_password=FALSE, updated_at=CURRENT_TIMESTAMP WHERE id=?", (_password_hash(new_password), current["id"]))
                # End every other session of this user; keep the one that made the change.
                db.execute("DELETE FROM user_sessions WHERE user_id=? AND token_hash<>?", (current["id"], token_hash))
            self._json(200, self._user_payload(self._current_user_record(refresh=True)))
            return
        if path == "/api/logout":
            cookie = SimpleCookie()
            try:
                cookie.load(self.headers.get("Cookie", ""))
                session_cookie = cookie.get("sigase_session")
                if session_cookie:
                    token_hash = hashlib.sha256(session_cookie.value.encode("utf-8")).hexdigest()
                    with connect_db() as db:
                        db.execute("DELETE FROM user_sessions WHERE token_hash=?", (token_hash,))
            except (sqlite3.Error, AttributeError):
                pass
            self._json(200, {"ok": True}, {"Set-Cookie": self._session_cookie("", 0)})
            return
        if path == "/api/release-note/ack":
            current = self._current_user_record()
            if not current:
                self._require_user()
                return
            version = self._body().get("version")
            if not isinstance(version, str) or not version.strip() or len(version.strip()) > 30:
                self._json(400, {"error": "Informe uma versão válida."})
                return
            with connect_db() as db:
                db.execute(
                    "INSERT INTO release_note_acknowledgments (user_id,version) VALUES (?,?) ON CONFLICT (user_id,version) DO NOTHING",
                    (current["id"], version.strip()),
                )
            self._json(200, {"ok": True})
            return
        if path == "/api/notices":
            current_user = self._current_user_record()
            if not current_user:
                self._require_user()
                return
            if current_user["role"] != "admin":
                self._json(403, {"error": "Seu nível de acesso não permite criar avisos."})
                return
            body = self._body()
            title = body.get("title")
            subject = body.get("subject")
            notice_date = body.get("notice_date")
            if not isinstance(title, str) or not title.strip() or len(title.strip()) > 120:
                self._json(400, {"error": "Informe um título com até 120 caracteres."})
                return
            if not isinstance(subject, str) or not subject.strip() or len(subject.strip()) > 2000:
                self._json(400, {"error": "Informe o assunto do aviso (até 2.000 caracteres)."})
                return
            try:
                notice_date = date.fromisoformat(notice_date).isoformat()
            except (TypeError, ValueError):
                self._json(400, {"error": "Informe uma data válida para o aviso."})
                return
            with connect_db() as db:
                if body.get("all_users") is True:
                    recipient_ids = [row["id"] for row in db.execute("SELECT id FROM app_users").fetchall()]
                else:
                    raw_ids = body.get("recipient_ids")
                    if not isinstance(raw_ids, list) or not raw_ids:
                        self._json(400, {"error": "Selecione ao menos um destinatário ou marque Avisar todos."})
                        return
                    try:
                        recipient_ids = list(dict.fromkeys(int(value) for value in raw_ids))
                    except (TypeError, ValueError):
                        self._json(400, {"error": "A lista de destinatários é inválida."})
                        return
                    valid_ids = {row["id"] for row in db.execute(
                        f"SELECT id FROM app_users WHERE id IN ({','.join('?' for _ in recipient_ids)})", recipient_ids
                    ).fetchall()} if recipient_ids else set()
                    if len(valid_ids) != len(recipient_ids):
                        self._json(400, {"error": "Um ou mais destinatários não existem."})
                        return
                cur = db.execute(
                    "INSERT INTO notices (title,subject,notice_date,created_by) VALUES (?,?,?,?)",
                    (title.strip(), subject.strip(), notice_date, current_user["display_name"]),
                )
                db.executemany("INSERT INTO notice_recipients (notice_id,user_id) VALUES (?,?)", [(cur.lastrowid, uid) for uid in recipient_ids])
            self._json(201, {"ok": True, "id": cur.lastrowid})
            return
        if path.startswith("/api/notices/") and path.endswith("/ack"):
            current_user = self._current_user_record()
            if not current_user:
                self._require_user()
                return
            try:
                notice_id = int(path.split("/")[3])
            except (IndexError, ValueError):
                self._json(400, {"error": "Aviso inválido."})
                return
            with connect_db() as db:
                receipt = db.execute("SELECT 1 FROM notice_recipients WHERE notice_id=? AND user_id=?", (notice_id, current_user["id"])).fetchone()
                if not receipt:
                    self._json(404, {"error": "Este aviso não foi direcionado a você."})
                    return
                db.execute("UPDATE notice_recipients SET acknowledged_at=COALESCE(acknowledged_at,CURRENT_TIMESTAMP) WHERE notice_id=? AND user_id=?", (notice_id, current_user["id"]))
            self._json(200, {"ok": True})
            return
        if path == "/api/users":
            if not self._require_admin():
                return
            body = self._body()
            record, error = self._validate_app_user(body)
            if not error and not record["password"]:
                error = "Defina uma senha para o novo usuário."
            if error:
                self._json(400, {"error": error})
                return
            try:
                with connect_db() as db:
                    cur = db.execute("INSERT INTO app_users (display_name,login,password_hash,role,functions_json,permissions_json,avatar_icon,must_change_password,updated_at) VALUES (?,?,?,?,?,?,?,TRUE,CURRENT_TIMESTAMP)", (record["display_name"], record["login"], _password_hash(record["password"]), record["role"], json.dumps(record["functions"], ensure_ascii=False), json.dumps(record["permissions"], ensure_ascii=False), record["avatar_icon"]))
                    row = db.execute("SELECT id,display_name,login,role,functions_json,permissions_json,avatar_icon,created_at,updated_at FROM app_users WHERE id=?", (cur.lastrowid,)).fetchone()
            except sqlite3.IntegrityError:
                self._json(400, {"error": "Já existe um usuário ou login com esses dados."})
                return
            self._json(201, {"user": self._user_record(row)})
            return
        if path == "/api/task-categories":
            if not self._require_admin():
                return
            name, error = self._validate_category(self._body().get("name"))
            if error:
                self._json(400, {"error": error})
                return
            try:
                with connect_db() as db:
                    cur = db.execute("INSERT INTO task_categories (name) VALUES (?)", (name,))
            except sqlite3.IntegrityError:
                self._json(400, {"error": "Essa classificação já existe."})
                return
            self._json(201, {"category": {"id": cur.lastrowid, "name": name}})
            return
        if path == "/api/personnel":
            if not self._require_admin():
                return
            record, error = self._validate_person(self._body())
            if error:
                self._json(400, {"error": error})
                return
            with connect_db() as db:
                cur = db.execute("INSERT INTO personnel (name, rank, function, section, status, updated_at) VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)", tuple(record.values()))
                row = db.execute("SELECT id, name, rank, function, section, status, created_at, updated_at FROM personnel WHERE id=?", (cur.lastrowid,)).fetchone()
            self._json(201, {"person": dict(row)})
            return
        if path == "/api/unit-personnel/import":
            # Importação dos dados da bateria (planilha lida no navegador e conferida pelo usuário).
            # Cria cadastros novos (sem "id") e atualiza existentes (com "id"). Tudo ou nada.
            if not self._require_area("unit"):
                return
            items = self._body(limit=600_000).get("people")
            if not isinstance(items, list) or not items:
                self._json(400, {"error": "Nenhum cadastro para importar."})
                return
            if len(items) > 400:
                self._json(400, {"error": "Importe no máximo 400 cadastros por vez."})
                return
            prepared, errors = [], []
            for index, item in enumerate(items):
                item = item if isinstance(item, dict) else {}
                person_id = item.get("id")
                if person_id is not None and (isinstance(person_id, bool) or not isinstance(person_id, int)):
                    errors.append({"index": index, "error": "Identificador inválido."})
                    continue
                # A antiguidade não vem da planilha: novos entram no fim da graduação; existentes mantêm a posição.
                record, error = self._validate_unit_person({**item, "seniority_order": 1})
                if error:
                    errors.append({"index": index, "error": error})
                    continue
                prepared.append((index, person_id, record))
            if errors:
                self._json(400, {"error": f"{len(errors)} cadastro(s) com problema. Nada foi gravado.", "errors": errors})
                return

            class ImportAbort(Exception):
                pass

            created = updated = 0
            try:
                with connect_db() as db:
                    for index, person_id, record in prepared:
                        if person_id is None:
                            record["seniority_order"] = None
                        else:
                            current = db.execute("SELECT rank, seniority_order FROM unit_personnel WHERE id=?", (person_id,)).fetchone()
                            if not current:
                                errors.append({"index": index, "error": "Cadastro não encontrado no efetivo (pode ter sido excluído)."})
                                raise ImportAbort()
                            record["seniority_order"] = current["seniority_order"] if current["rank"] == record["rank"] else None
                        seniority_error = apply_unit_seniority(db, record, person_id)
                        if seniority_error:
                            errors.append({"index": index, "error": seniority_error})
                            raise ImportAbort()
                        if person_id is None:
                            db.execute("""
                                INSERT INTO unit_personnel
                                (full_name, war_name, birth_date, rank, qm, section, address, cpf, military_id, military_number, seniority_order, additional_data, civil_id, prec_cp, blood_type, email, religion, phone, birth_city, mother_name, father_name, cnh, education, updated_at)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                            """, tuple(record.values()))
                            created += 1
                        else:
                            db.execute("""
                                UPDATE unit_personnel SET full_name=?, war_name=?, birth_date=?, rank=?, qm=?, section=?, address=?, cpf=?, military_id=?, military_number=?, seniority_order=?, additional_data=?, civil_id=?, prec_cp=?, blood_type=?, email=?, religion=?, phone=?, birth_city=?, mother_name=?, father_name=?, cnh=?, education=?, updated_at=CURRENT_TIMESTAMP
                                WHERE id=?
                            """, (*record.values(), person_id))
                            updated += 1
            except ImportAbort:
                # A exceção dentro do "with" desfaz tudo o que já tinha sido gravado neste lote.
                self._json(400, {"error": f"{len(errors)} cadastro(s) com problema. Nada foi gravado.", "errors": errors})
                return
            self._json(201, {"created": created, "updated": updated})
            return
        if path == "/api/unit-personnel":
            if not self._require_area("unit"):
                return
            record, error = self._validate_unit_person(self._body())
            if error:
                self._json(400, {"error": error})
                return
            with connect_db() as db:
                seniority_error = apply_unit_seniority(db, record)
                if seniority_error:
                    self._json(400, {"error": seniority_error})
                    return
                cur = db.execute("""
                    INSERT INTO unit_personnel
                    (full_name, war_name, birth_date, rank, qm, section, address, cpf, military_id, military_number, seniority_order, additional_data, civil_id, prec_cp, blood_type, email, religion, phone, birth_city, mother_name, father_name, cnh, education, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                """, tuple(record.values()))
                row = db.execute("SELECT * FROM unit_personnel WHERE id=?", (cur.lastrowid,)).fetchone()
            self._json(201, {"person": self._unit_record(row)})
            return
        if path == "/api/documents":
            record, error = self._validate_document(self._body())
            if error:
                self._json(400, {"error": error})
                return
            if not self._require_area("requirements" if record["kind"] in REQUIREMENT_KINDS else "documents"):
                return
            try:
                with connect_db() as db:
                    author = self._current_user_record() or {}
                    cur = db.execute("INSERT INTO documents (kind, bulletin_number, document_date, data_json, updated_by_id, updated_by_name, updated_at) VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)", (record["kind"], record["bulletin_number"], record["document_date"], json.dumps(record["data"], ensure_ascii=False), author.get("id"), author.get("display_name") or ""))
                    row = db.execute("SELECT * FROM documents WHERE id=?", (cur.lastrowid,)).fetchone()
            except sqlite3.Error as error:
                print(f"[SIGASE DB] Falha ao criar documento: {error}", flush=True)
                if record["kind"] in REQUIREMENT_KINDS and "documents_kind_check" in str(error):
                    self._json(503, {"error": "O Supabase ainda não aceita este tipo de requerimento. Execute a migração correspondente em supabase/ e tente novamente."})
                else:
                    self._json(503, {"error": "Não foi possível salvar o documento no banco de dados. Verifique a conexão com o Supabase e o log do servidor."})
                return
            self._json(201, {"document": self._document_record(row)})
            return
        if path == "/api/force-maps":
            if not self._require_area("force_maps"):
                return
            record, error = self._validate_force_map(self._body())
            if error:
                self._json(400, {"error": error})
                return
            with connect_db() as db:
                cur = db.execute("INSERT INTO force_maps (activity_date,data_json,updated_at) VALUES (?,?,CURRENT_TIMESTAMP)", (record["activity_date"], json.dumps(record["data"], ensure_ascii=False)))
                row = db.execute("SELECT * FROM force_maps WHERE id=?", (cur.lastrowid,)).fetchone()
            self._json(201, {"map": self._force_map_record(row)})
            return
        if path == "/api/vacation-plan/import":
            # Importação do plano de férias (planilha lida no navegador e conferida pelo usuário).
            # Tudo ou nada: se algum lançamento falhar, nenhum é gravado e a resposta diz qual linha corrigir.
            created_by = self._require_area("vacation")
            if not created_by:
                return
            items = self._body(limit=400_000).get("periods")
            if not isinstance(items, list) or not items:
                self._json(400, {"error": "Nenhum lançamento para importar."})
                return
            if len(items) > 500:
                self._json(400, {"error": "Importe no máximo 500 lançamentos por vez."})
                return
            records, errors = [], []
            for index, item in enumerate(items):
                record, error = self._validate_vacation(item if isinstance(item, dict) else {})
                if error:
                    errors.append({"index": index, "error": error})
                records.append(record)
            if errors:
                self._json(400, {"error": f"{len(errors)} lançamento(s) com problema. Nada foi gravado.", "errors": errors})
                return
            with connect_db() as db:
                ids = {r["person_id"] for r in records}
                known = {row["id"] for row in db.execute("SELECT id FROM unit_personnel WHERE id IN (%s)" % ",".join("?" for _ in ids), tuple(ids)).fetchall()}
                pending: list[dict] = []
                for index, record in enumerate(records):
                    if record["person_id"] not in known:
                        errors.append({"index": index, "error": "Militar não encontrado no efetivo."})
                        continue
                    duplicate = db.execute("SELECT 1 FROM vacation_plan WHERE person_id=? AND start_date=? AND entry_type=?", (record["person_id"], record["start_date"], record["entry_type"])).fetchone()
                    if duplicate or any(p["person_id"] == record["person_id"] and p["start_date"] == record["start_date"] for p in pending):
                        errors.append({"index": index, "error": "Já existe um lançamento deste militar com o mesmo início."})
                        continue
                    rule_error = self._vacation_rules_error(db, record, pending=pending)
                    if rule_error:
                        errors.append({"index": index, "error": rule_error})
                        continue
                    pending.append(record)
                if errors:
                    self._json(400, {"error": f"{len(errors)} lançamento(s) com problema. Nada foi gravado.", "errors": errors})
                    return
                for record in records:
                    cur = db.execute("INSERT INTO vacation_plan (person_id,start_date,end_date,travel_days,vacation_days,presentation_date,period_number,period_total,reference_year,entry_type,split_plan,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)", tuple(record.values()))
                    row = db.execute("SELECT v.*, p.full_name, p.rank FROM vacation_plan v JOIN unit_personnel p ON p.id=v.person_id WHERE v.id=?", (cur.lastrowid,)).fetchone()
                    self._sync_vacation_notices(db, row, created_by)
            self._json(201, {"created": len(records)})
            return
        if path == "/api/vacation-plan":
            created_by = self._require_area("vacation")
            if not created_by:
                return
            record, error = self._validate_vacation(self._body())
            if error:
                self._json(400, {"error": error})
                return
            with connect_db() as db:
                if not db.execute("SELECT 1 FROM unit_personnel WHERE id=?", (record["person_id"],)).fetchone():
                    self._json(400, {"error": "Selecione uma pessoa cadastrada no efetivo."})
                    return
                rule_error = self._vacation_rules_error(db, record)
                if rule_error:
                    self._json(400, {"error": rule_error})
                    return
                cur = db.execute("INSERT INTO vacation_plan (person_id,start_date,end_date,travel_days,vacation_days,presentation_date,period_number,period_total,reference_year,entry_type,split_plan,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)", tuple(record.values()))
                row = db.execute("SELECT v.*, p.full_name, p.rank FROM vacation_plan v JOIN unit_personnel p ON p.id=v.person_id WHERE v.id=?", (cur.lastrowid,)).fetchone()
                self._sync_vacation_notices(db, row, created_by)
            self._json(201, {"period": dict(row)})
            return
        if path == "/api/service-scales":
            if not self._require_area("scales"):
                return
            record, error = self._validate_scale(self._body())
            if error:
                self._json(400, {"error": error})
                return
            with connect_db() as db:
                roster_ids = {r["id"] for r in db.execute("SELECT id FROM unit_personnel WHERE id IN (%s)" % ",".join("?" for _ in record["participants"]), record["participants"]).fetchall()} if record["participants"] else set()
                if roster_ids != set(record["participants"]):
                    self._json(400, {"error": "Selecione somente pessoas existentes no efetivo."})
                    return
                cur = db.execute("INSERT INTO duty_scales (name,mode,services_json,participants_json,updated_at) VALUES (?,?,?,?,CURRENT_TIMESTAMP)", (record["name"], record["mode"], json.dumps(record["services"], ensure_ascii=False), json.dumps(record["participants"])))
                row = db.execute("SELECT * FROM duty_scales WHERE id=?", (cur.lastrowid,)).fetchone()
                roster = {r["id"]: dict(r) for r in db.execute("SELECT id, full_name, war_name, rank FROM unit_personnel").fetchall()}
            self._json(201, {"scale": self._scale_record(row, roster)})
            return
        if path.startswith("/api/service-scales/") and path.endswith("/cell"):
            if not self._require_area("scales"):
                return
            try:
                scale_id = int(path.split("/")[-2])
            except ValueError:
                self._json(400, {"error": "Identificador inválido."})
                return
            body = self._body()
            try:
                person_id = int(body.get("person_id"))
                cell_date = date.fromisoformat(body.get("date", "")).isoformat()
            except (TypeError, ValueError):
                self._json(400, {"error": "Pessoa ou data inválida."})
                return
            service = body.get("service")
            if service is not None and (not isinstance(service, str) or len(service) > 40):
                self._json(400, {"error": "Serviço inválido."})
                return
            status = body.get("status", "service" if service else "off")
            excluded_days = body.get("excluded_days", 1)
            reason = body.get("reason", "")
            swap_name = body.get("swap_name", "")
            if not isinstance(swap_name, str) or len(swap_name.strip()) > 100:
                self._json(400, {"error": "Informe um nome válido para a troca (até 100 caracteres)."})
                return
            rest_count = body.get("rest_count")
            if status not in ("off", "service", "excluded", "rest"):
                self._json(400, {"error": "Selecione uma situação válida para a célula."})
                return
            if status == "rest":
                try:
                    rest_count = int(rest_count)
                except (TypeError, ValueError):
                    self._json(400, {"error": "Informe uma contagem de folga entre 0 e 99."})
                    return
                if not 0 <= rest_count <= 99:
                    self._json(400, {"error": "A contagem manual deve ser entre 0 e 99."})
                    return
            if status == "service" and (not service or not service.strip()):
                self._json(400, {"error": "Selecione um serviço cadastrado."})
                return
            if status == "excluded":
                try:
                    excluded_days = int(excluded_days)
                except (TypeError, ValueError):
                    self._json(400, {"error": "Informe a quantidade de dias fora da escala."})
                    return
                if not 1 <= excluded_days <= 366:
                    self._json(400, {"error": "A quantidade de dias fora da escala deve ser entre 1 e 366."})
                    return
                if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 120:
                    self._json(400, {"error": "Informe o motivo (até 120 caracteres)."})
                    return
            with connect_db() as db:
                row = db.execute("SELECT * FROM duty_scales WHERE id=?", (scale_id,)).fetchone()
                if not row or person_id not in json.loads(row["participants_json"]):
                    self._json(404, {"error": "Escala ou participante não encontrado."})
                    return
                assignments = json.loads(row["assignments_json"])
                key = f"{person_id}|{cell_date}"
                if status == "service" and service:
                    service_config = {item["name"]: item["daily_slots"] for item in json.loads(row["services_json"])}
                    if service not in service_config:
                        self._json(400, {"error": "Serviço não cadastrado nesta escala."})
                        return
                    occupied = sum(1 for assignment_key, assigned_service in assignments.items() if assignment_key.endswith(f"|{cell_date}") and _scale_assignment_service(assigned_service) == service and assignment_key != key)
                    if occupied >= service_config[service]:
                        self._json(400, {"error": f"As {service_config[service]} vaga(s) de {service} para este dia já foram preenchidas."})
                        return
                    assignments[key] = SCALE_SWAP_PREFIX + json.dumps({"service": service, "swap_name": swap_name.strip()}, ensure_ascii=False) if swap_name.strip() else service
                elif status == "rest":
                    assignments[key] = SCALE_REST_PREFIX + str(rest_count)
                elif status == "excluded":
                    marker = SCALE_EXCLUDED_PREFIX + reason.strip()
                    start_date = date.fromisoformat(cell_date)
                    for offset in range(excluded_days):
                        excluded_date = (start_date.fromordinal(start_date.toordinal() + offset)).isoformat()
                        assignments[f"{person_id}|{excluded_date}"] = marker
                else:
                    assignments.pop(key, None)
                db.execute("UPDATE duty_scales SET assignments_json=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (json.dumps(assignments, ensure_ascii=False), scale_id))
            self._json(200, {"ok": True})
            return
        if path.startswith("/api/service-scales/") and path.endswith("/date-type"):
            if not self._require_area("scales"):
                return
            try:
                scale_id = int(path.split("/")[-2])
            except (TypeError, ValueError):
                self._json(400, {"error": "Identificador de escala inválido."})
                return
            body = self._body()
            try:
                cell_date = date.fromisoformat(body.get("date", "")).isoformat()
            except (TypeError, ValueError):
                self._json(400, {"error": "Data inválida."})
                return
            with connect_db() as db:
                row = db.execute("SELECT mode,red_dates_json FROM duty_scales WHERE id=?", (scale_id,)).fetchone()
                if not row:
                    self._json(404, {"error": "Escala não encontrada."})
                    return
                if row["mode"] == "corrida":
                    self._json(400, {"error": "A escala corrida não separa dias por cor."})
                    return
                red_dates = set(json.loads(row["red_dates_json"]))
                if body.get("is_red"):
                    red_dates.add(cell_date)
                else:
                    red_dates.discard(cell_date)
                db.execute("UPDATE duty_scales SET red_dates_json=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (json.dumps(sorted(red_dates)), scale_id))
            self._json(200, {"ok": True})
            return
        if path.startswith("/api/vacation-plan/") and path.endswith("/task-added"):
            if not self._require_area("vacation"):
                return
            try:
                vacation_id = int(path.split("/")[-2])
            except ValueError:
                self._json(400, {"error": "Identificador inválido."})
                return
            with connect_db() as db:
                cur = db.execute("UPDATE vacation_plan SET task_added=1, updated_at=CURRENT_TIMESTAMP WHERE id=?", (vacation_id,))
            if not cur.rowcount:
                self._json(404, {"error": "Período não encontrado."})
                return
            self._json(200, {"ok": True})
            return
        if path.startswith("/api/"):
            self._json(404, {"error": "Rota não encontrada."})
            return
        self._json(405, {"error": "Método não permitido."})

    def _handle_put(self):
        path = urlparse(self.path).path
        if path.startswith("/api/tasks/"):
            if not self._require_area("tasks"):
                return
            current = self._current_user_record()
            if not current:
                self._require_user()
                return
            try:
                task_id = int(path.rsplit("/", 1)[1])
            except ValueError:
                self._json(400, {"error": "Identificador da tarefa inválido."})
                return
            status = self._body().get("status")
            if status not in ("Em andamento", "Concluída"):
                self._json(400, {"error": "Status de tarefa inválido."})
                return
            with connect_db() as db:
                task = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not task:
                    self._json(404, {"error": "Tarefa não encontrada."})
                    return
                assigned = db.execute(
                    "SELECT 1 FROM task_assignees WHERE task_id=? AND user_id=?",
                    (task_id, current["id"]),
                ).fetchone()
                if not assigned and task["assignee_id"] != current["id"]:
                    self._json(403, {"error": "Somente um dos responsáveis pode atualizar esta tarefa."})
                    return
                events = json.loads(task["events_json"] or "[]")
                if task["status"] == "Concluída":
                    self._json(400, {"error": "Esta tarefa já foi concluída."})
                    return
                now = datetime.now(timezone.utc).isoformat()
                events.append(["Iniciada" if status == "Em andamento" else "Concluída", current["display_name"], now])
                db.execute("UPDATE tasks SET status=?,events_json=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (status, json.dumps(events, ensure_ascii=False), task_id))
            self._json(200, {"ok": True})
            return
        if path.startswith("/api/users/"):
            if not self._require_admin():
                return
            try:
                user_id = int(path.rsplit("/", 1)[1])
            except ValueError:
                self._json(400, {"error": "Identificador inválido."})
                return
            record, error = self._validate_app_user(self._body())
            if error:
                self._json(400, {"error": error})
                return
            with connect_db() as db:
                target = db.execute("SELECT role FROM app_users WHERE id=?", (user_id,)).fetchone()
                admins = db.execute("SELECT COUNT(*) AS count FROM app_users WHERE role='admin'").fetchone()["count"]
                if not target:
                    self._json(404, {"error": "Usuário não encontrado."})
                    return
                if target["role"] == "admin" and record["role"] != "admin" and admins <= 1:
                    self._json(400, {"error": "O sistema precisa manter ao menos um administrador."})
                    return
                try:
                    if record["password"]:
                        own_account = self._current_user_record()["id"] == user_id
                        db.execute("UPDATE app_users SET display_name=?,login=?,password_hash=?,role=?,functions_json=?,permissions_json=?,avatar_icon=?,must_change_password=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (record["display_name"], record["login"], _password_hash(record["password"]), record["role"], json.dumps(record["functions"], ensure_ascii=False), json.dumps(record["permissions"], ensure_ascii=False), record["avatar_icon"], not own_account, user_id))
                        if not own_account:
                            db.execute("DELETE FROM user_sessions WHERE user_id=?", (user_id,))
                    else:
                        db.execute("UPDATE app_users SET display_name=?,login=?,role=?,functions_json=?,permissions_json=?,avatar_icon=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (record["display_name"], record["login"], record["role"], json.dumps(record["functions"], ensure_ascii=False), json.dumps(record["permissions"], ensure_ascii=False), record["avatar_icon"], user_id))
                except sqlite3.IntegrityError:
                    self._json(400, {"error": "Já existe um usuário ou login com esses dados."})
                    return
                row = db.execute("SELECT id,display_name,login,role,functions_json,permissions_json,avatar_icon,created_at,updated_at FROM app_users WHERE id=?", (user_id,)).fetchone()
            self._json(200, {"user": self._user_record(row)})
            return
        if path.startswith("/api/personnel/"):
            if not self._require_admin():
                return
            try:
                person_id = int(path.rsplit("/", 1)[1])
            except ValueError:
                self._json(400, {"error": "Identificador inválido."})
                return
            record, error = self._validate_person(self._body())
            if error:
                self._json(400, {"error": error})
                return
            with connect_db() as db:
                cur = db.execute("UPDATE personnel SET name=?, rank=?, function=?, section=?, status=?, updated_at=CURRENT_TIMESTAMP WHERE id=?", (record["name"], record["rank"], record["function"], record["section"], record["status"], person_id))
                row = db.execute("SELECT id, name, rank, function, section, status, created_at, updated_at FROM personnel WHERE id=?", (person_id,)).fetchone()
            if not cur.rowcount or row is None:
                self._json(404, {"error": "Cadastro não encontrado."})
                return
            self._json(200, {"person": dict(row)})
            return
        if path.startswith("/api/unit-personnel/"):
            if not self._require_area("unit"):
                return
            try:
                person_id = int(path.rsplit("/", 1)[1])
            except ValueError:
                self._json(400, {"error": "Identificador inválido."})
                return
            record, error = self._validate_unit_person(self._body())
            if error:
                self._json(400, {"error": error})
                return
            with connect_db() as db:
                seniority_error = apply_unit_seniority(db, record, person_id)
                if seniority_error:
                    self._json(404 if seniority_error == "Cadastro não encontrado." else 400, {"error": seniority_error})
                    return
                cur = db.execute("""
                    UPDATE unit_personnel SET full_name=?, war_name=?, birth_date=?, rank=?, qm=?, section=?, address=?, cpf=?, military_id=?, military_number=?, seniority_order=?, additional_data=?, civil_id=?, prec_cp=?, blood_type=?, email=?, religion=?, phone=?, birth_city=?, mother_name=?, father_name=?, cnh=?, education=?, updated_at=CURRENT_TIMESTAMP
                    WHERE id=?
                """, (*record.values(), person_id))
                row = db.execute("SELECT * FROM unit_personnel WHERE id=?", (person_id,)).fetchone()
            if not cur.rowcount or row is None:
                self._json(404, {"error": "Cadastro não encontrado."})
                return
            self._json(200, {"person": self._unit_record(row)})
            return
        if path.startswith("/api/documents/"):
            try:
                document_id = int(path.rsplit("/", 1)[1])
            except ValueError:
                self._json(400, {"error": "Identificador inválido."})
                return
            body = self._body()
            record, error = self._validate_document(body)
            if error:
                self._json(400, {"error": error})
                return
            # Versão (updated_at) que o editor carregou. Sem ela (versão clássica), salva como antes.
            base_version = body.get("base_updated_at")
            if base_version is not None and (not isinstance(base_version, str) or len(base_version) > 64):
                self._json(400, {"error": "Versão do documento inválida."})
                return
            if not self._require_area("requirements" if record["kind"] in REQUIREMENT_KINDS else "documents"):
                return
            try:
                with connect_db() as db:
                    # FOR UPDATE: dois salvamentos ao mesmo tempo esperam um pelo outro, e o segundo
                    # enxerga o updated_at novo, caindo no conflito em vez de sobrescrever.
                    previous = db.execute("SELECT kind, updated_at, updated_by_id, updated_by_name FROM documents WHERE id=? FOR UPDATE", (document_id,)).fetchone()
                    if not previous:
                        self._json(404, {"error": "Documento não encontrado.", "code": "document_missing"})
                        return
                    previous_area = "requirements" if previous["kind"] in REQUIREMENT_KINDS else "documents"
                    if not self._require_area(previous_area):
                        return
                    if base_version is not None and base_version != str(previous["updated_at"]):
                        latest = db.execute("SELECT * FROM documents WHERE id=?", (document_id,)).fetchone()
                        saved = DOCUMENT_PRESENCE.last_save(previous)
                        who = saved["name"] or "Outra pessoa"
                        self._json(409, {
                            "error": f"{who} salvou este documento enquanto você editava. Nada foi sobrescrito.",
                            "code": "document_conflict",
                            "document": self._document_record(latest),
                            "saved": saved,
                        })
                        return
                    author = self._current_user_record() or {}
                    cur = db.execute("UPDATE documents SET kind=?, bulletin_number=?, document_date=?, data_json=?, updated_by_id=?, updated_by_name=?, updated_at=CURRENT_TIMESTAMP WHERE id=?", (record["kind"], record["bulletin_number"], record["document_date"], json.dumps(record["data"], ensure_ascii=False), author.get("id"), author.get("display_name") or "", document_id))
                    row = db.execute("SELECT * FROM documents WHERE id=?", (document_id,)).fetchone()
            except sqlite3.Error as error:
                print(f"[SIGASE DB] Falha ao atualizar documento: {error}", flush=True)
                if record["kind"] in REQUIREMENT_KINDS and "documents_kind_check" in str(error):
                    self._json(503, {"error": "O Supabase ainda não aceita este tipo de requerimento. Execute a migração correspondente em supabase/ e tente novamente."})
                else:
                    self._json(503, {"error": "Não foi possível atualizar o documento no banco de dados. Verifique a conexão com o Supabase e o log do servidor."})
                return
            if not cur.rowcount or row is None:
                self._json(404, {"error": "Documento não encontrado."})
                return
            self._json(200, {"document": self._document_record(row)})
            return
        if path.startswith("/api/force-maps/"):
            if not self._require_area("force_maps"):
                return
            try:
                map_id = int(path.rsplit("/", 1)[1])
            except ValueError:
                self._json(400, {"error": "Identificador inválido."})
                return
            record, error = self._validate_force_map(self._body())
            if error:
                self._json(400, {"error": error})
                return
            with connect_db() as db:
                cur = db.execute("UPDATE force_maps SET activity_date=?,data_json=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (record["activity_date"], json.dumps(record["data"], ensure_ascii=False), map_id))
                row = db.execute("SELECT * FROM force_maps WHERE id=?", (map_id,)).fetchone()
            if not cur.rowcount or not row:
                self._json(404, {"error": "Mapa da Força não encontrado."})
                return
            self._json(200, {"map": self._force_map_record(row)})
            return
        if path.startswith("/api/vacation-plan/"):
            updated_by = self._require_area("vacation")
            if not updated_by:
                return
            try:
                vacation_id = int(path.rsplit("/", 1)[1])
            except ValueError:
                self._json(400, {"error": "Identificador inválido."})
                return
            record, error = self._validate_vacation(self._body())
            if error:
                self._json(400, {"error": error})
                return
            with connect_db() as db:
                exists = db.execute("SELECT id FROM vacation_plan WHERE id=?", (vacation_id,)).fetchone()
                person = db.execute("SELECT id FROM unit_personnel WHERE id=?", (record["person_id"],)).fetchone()
                if not exists or not person:
                    self._json(404, {"error": "Período ou ficha do efetivo não encontrado."})
                    return
                rule_error = self._vacation_rules_error(db, record, vacation_id)
                if rule_error:
                    self._json(400, {"error": rule_error})
                    return
                db.execute("UPDATE vacation_plan SET person_id=?,start_date=?,end_date=?,travel_days=?,vacation_days=?,presentation_date=?,period_number=?,period_total=?,reference_year=?,entry_type=?,split_plan=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (*record.values(), vacation_id))
                row = db.execute("SELECT v.*, p.full_name, p.rank FROM vacation_plan v JOIN unit_personnel p ON p.id=v.person_id WHERE v.id=?", (vacation_id,)).fetchone()
                self._sync_vacation_notices(db, row, updated_by)
            self._json(200, {"period": dict(row)})
            return
        if path.startswith("/api/service-scales/"):
            if not self._require_area("scales"):
                return
            try:
                scale_id = int(path.rsplit("/", 1)[1])
            except ValueError:
                self._json(400, {"error": "Identificador inválido."})
                return
            record, error = self._validate_scale(self._body())
            if error:
                self._json(400, {"error": error})
                return
            with connect_db() as db:
                ids = {r["id"] for r in db.execute("SELECT id FROM unit_personnel WHERE id IN (%s)" % ",".join("?" for _ in record["participants"]), record["participants"]).fetchall()} if record["participants"] else set()
                if ids != set(record["participants"]):
                    self._json(400, {"error": "Selecione somente pessoas existentes no efetivo."})
                    return
                existing = db.execute("SELECT assignments_json FROM duty_scales WHERE id=?", (scale_id,)).fetchone()
                valid_services = {item["name"] for item in record["services"]}
                valid_people = set(record["participants"])
                assignments = json.loads(existing["assignments_json"]) if existing else {}
                assignments = {key: value for key, value in assignments.items() if int(key.split("|", 1)[0]) in valid_people and (_scale_assignment_service(value) in valid_services or _scale_assignment_excluded(value) or (isinstance(value, str) and value.startswith(SCALE_REST_PREFIX)))}
                cur = db.execute("UPDATE duty_scales SET name=?,mode=?,services_json=?,participants_json=?,assignments_json=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (record["name"], record["mode"], json.dumps(record["services"], ensure_ascii=False), json.dumps(record["participants"]), json.dumps(assignments, ensure_ascii=False), scale_id))
                row = db.execute("SELECT * FROM duty_scales WHERE id=?", (scale_id,)).fetchone()
                roster = {r["id"]: dict(r) for r in db.execute("SELECT id, full_name, war_name, rank FROM unit_personnel").fetchall()}
            if not cur.rowcount or not row:
                self._json(404, {"error": "Escala não encontrada."})
                return
            self._json(200, {"scale": self._scale_record(row, roster)})
            return
        self._json(404, {"error": "Rota não encontrada."})

    def _handle_delete(self):
        path = urlparse(self.path).path
        if path.startswith("/api/tasks/"):
            if not self._require_area("tasks"):
                return
            try:
                task_id = int(path.rsplit("/", 1)[1])
            except ValueError:
                self._json(400, {"error": "Identificador da tarefa inválido."})
                return
            with connect_db() as db:
                cur = db.execute("DELETE FROM tasks WHERE id=?", (task_id,))
            if not cur.rowcount:
                self._json(404, {"error": "Tarefa não encontrada."})
                return
            self._json(200, {"ok": True})
            return
        if path.startswith("/api/force-maps/"):
            if not self._require_area("force_maps"):
                return
            try:
                map_id = int(path.rsplit("/", 1)[1])
            except ValueError:
                self._json(400, {"error": "Identificador inválido."})
                return
            with connect_db() as db:
                cur = db.execute("DELETE FROM force_maps WHERE id=?", (map_id,))
            if not cur.rowcount:
                self._json(404, {"error": "Mapa da Força não encontrado."})
                return
            self._json(200, {"ok": True})
            return
        presence_id = self._presence_document_id(path)
        if presence_id is not None:
            current = self._current_user_record()
            if not current:
                self._require_user()
                return
            with connect_db() as db:
                DOCUMENT_PRESENCE.leave(db, presence_id, current["id"])
            self._json(200, {"ok": True})
            return
        if path.startswith("/api/documents/"):
            try:
                item_id = int(path.rsplit("/", 1)[1])
            except ValueError:
                self._json(400, {"error": "Identificador inválido."})
                return
            with connect_db() as db:
                document = db.execute("SELECT kind FROM documents WHERE id=?", (item_id,)).fetchone()
                if not document:
                    self._json(404, {"error": "Documento não encontrado."})
                    return
                area = "requirements" if document["kind"] in REQUIREMENT_KINDS else "documents"
                if not self._require_area(area):
                    return
                cur = db.execute("DELETE FROM documents WHERE id=?", (item_id,))
            if not cur.rowcount:
                self._json(404, {"error": "Documento não encontrado."})
                return
            with connect_db() as db:
                DOCUMENT_PRESENCE.forget(db, item_id)
            self._json(200, {"ok": True})
            return
        if path.startswith("/api/service-scales/"):
            if not self._require_area("scales"):
                return
            try:
                item_id = int(path.rsplit("/", 1)[1])
            except ValueError:
                self._json(400, {"error": "Identificador inválido."})
                return
            with connect_db() as db:
                cur = db.execute("DELETE FROM duty_scales WHERE id=?", (item_id,))
            if not cur.rowcount:
                self._json(404, {"error": "Escala não encontrada."})
                return
            self._json(200, {"ok": True})
            return
        if path.startswith("/api/vacation-plan/"):
            if not self._require_area("vacation"):
                return
            try:
                item_id = int(path.rsplit("/", 1)[1])
            except ValueError:
                self._json(400, {"error": "Identificador inválido."})
                return
            with connect_db() as db:
                db.execute("DELETE FROM notices WHERE category='ferias' AND source_type='vacation' AND source_id=?", (item_id,))
                cur = db.execute("DELETE FROM vacation_plan WHERE id=?", (item_id,))
            if not cur.rowcount:
                self._json(404, {"error": "Período de férias não encontrado."})
                return
            self._json(200, {"ok": True})
            return
        if path.startswith("/api/unit-personnel/"):
            if not self._require_area("unit"):
                return
            try:
                person_id = int(path.rsplit("/", 1)[1])
            except ValueError:
                self._json(400, {"error": "Identificador inválido."})
                return
            with connect_db() as db:
                person = db.execute("SELECT id,rank,seniority_order FROM unit_personnel WHERE id=?", (person_id,)).fetchone()
                if not person:
                    self._json(404, {"error": "Cadastro do efetivo não encontrado."})
                    return
                db.execute("UPDATE unit_personnel SET seniority_order=seniority_order-1 WHERE rank=? AND seniority_order>?", (person["rank"], person["seniority_order"] or 0))
                db.execute("DELETE FROM notices WHERE category='ferias' AND source_type='vacation' AND source_id IN (SELECT id FROM vacation_plan WHERE person_id=?)", (person_id,))
                removed_periods = db.execute("DELETE FROM vacation_plan WHERE person_id=?", (person_id,)).rowcount
                updated_scales = 0
                for scale in db.execute("SELECT id,participants_json,assignments_json FROM duty_scales").fetchall():
                    participants = [int(value) for value in json.loads(scale["participants_json"] or "[]") if int(value) != person_id]
                    assignments = json.loads(scale["assignments_json"] or "{}")
                    assignments = {key: value for key, value in assignments.items() if int(key.split("|", 1)[0]) != person_id}
                    if len(participants) != len(json.loads(scale["participants_json"] or "[]")):
                        db.execute("UPDATE duty_scales SET participants_json=?,assignments_json=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (json.dumps(participants), json.dumps(assignments, ensure_ascii=False), scale["id"]))
                        updated_scales += 1
                db.execute("DELETE FROM unit_personnel WHERE id=?", (person_id,))
            self._json(200, {"ok": True, "removedVacationPeriods": removed_periods, "updatedScales": updated_scales})
            return
        if path.startswith("/api/personnel/"):
            if not self._require_admin():
                return
            try:
                item_id = int(path.rsplit("/", 1)[1])
            except ValueError:
                self._json(400, {"error": "Identificador inválido."})
                return
            with connect_db() as db:
                cur = db.execute("DELETE FROM personnel WHERE id=?", (item_id,))
            if not cur.rowcount:
                self._json(404, {"error": "Cadastro não encontrado."})
                return
            self._json(200, {"ok": True})
            return
        if path.startswith("/api/users/"):
            if not self._require_admin():
                return
            try:
                item_id = int(path.rsplit("/", 1)[1])
            except ValueError:
                self._json(400, {"error": "Identificador inválido."})
                return
            current = self._current_user_record()
            with connect_db() as db:
                target = db.execute("SELECT role FROM app_users WHERE id=?", (item_id,)).fetchone()
                if not target:
                    self._json(404, {"error": "Usuário não encontrado."})
                    return
                if current and current["id"] == item_id:
                    self._json(400, {"error": "Não é possível excluir o usuário que está conectado."})
                    return
                admins = db.execute("SELECT COUNT(*) AS count FROM app_users WHERE role='admin'").fetchone()["count"]
                if target["role"] == "admin" and admins <= 1:
                    self._json(400, {"error": "O sistema precisa manter ao menos um administrador."})
                    return
                db.execute("DELETE FROM app_users WHERE id=?", (item_id,))
            self._json(200, {"ok": True})
            return
        self._json(404, {"error": "Rota não encontrada."})

    @staticmethod
    def _validate_category(value: object) -> tuple[str | None, str | None]:
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > 40:
            return None, "Informe uma função/classificação de até 40 caracteres."
        return value.strip(), None

    @staticmethod
    def _validate_app_user(data: dict) -> tuple[dict, str | None]:
        display_name = data.get("display_name")
        login = data.get("login")
        password = data.get("password", "")
        role = data.get("role")
        functions = data.get("functions", [])
        permissions = data.get("permissions", [])
        avatar_icon = data.get("avatar_icon", "")
        if not isinstance(display_name, str) or not display_name.strip() or len(display_name.strip()) > 80:
            return {}, "Informe o nome do usuário (até 80 caracteres)."
        if not isinstance(login, str) or not login.strip() or len(login.strip()) < 4 or len(login.strip()) > 40 or any(char.isspace() for char in login.strip()):
            return {}, "Informe um login de 4 a 40 caracteres, sem espaços."
        if not isinstance(password, str):
            return {}, "Informe uma senha válida."
        problem = _password_problem(password, login if isinstance(login, str) else "") if password else None
        if problem:
            return {}, problem
        if role not in ("viewer", "editor", "admin"):
            return {}, "Selecione um nível de permissão válido."
        if not isinstance(permissions, list) or any(not isinstance(item, str) or item not in EDIT_AREAS for item in permissions):
            return {}, "Selecione permissões válidas para as áreas."
        permissions = list(dict.fromkeys(permissions)) if role == "editor" else []
        if not isinstance(avatar_icon, str) or (avatar_icon and avatar_icon not in PROFILE_ICONS):
            return {}, "Selecione um ícone de perfil válido."
        if not isinstance(functions, list) or any(not isinstance(item, str) for item in functions):
            return {}, "Selecione funções/classificações válidas."
        functions = list(dict.fromkeys(item.strip() for item in functions if item.strip()))
        with connect_db() as db:
            categories = {row["name"] for row in db.execute("SELECT name FROM task_categories").fetchall()}
        if not set(functions).issubset(categories):
            return {}, "Uma das funções selecionadas não existe mais. Atualize a página."
        return {"display_name": display_name.strip(), "login": login.strip(), "password": password, "role": role, "functions": functions, "permissions": permissions, "avatar_icon": avatar_icon}, None

    @staticmethod
    def _validate_scale(data: dict) -> tuple[dict, str | None]:
        name = data.get("name")
        mode = data.get("mode")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80:
            return {}, "Informe um nome para a escala (até 80 caracteres)."
        if mode not in ("corrida", "preta_vermelha", "completa"):
            return {}, "Selecione uma divisão de escala válida."
        services = data.get("services")
        if not isinstance(services, list) or not services or len(services) > 12:
            return {}, "Cadastre de 1 a 12 tipos de serviço."
        cleaned_services = []
        names = set()
        for item in services:
            if not isinstance(item, dict):
                return {}, "Os serviços informados são inválidos."
            service_name = item.get("name")
            abbreviation = item.get("abbreviation", "")
            color = item.get("color", "green")
            try:
                slots = int(item.get("daily_slots"))
            except (TypeError, ValueError):
                return {}, "Informe a quantidade diária de cada serviço."
            if not isinstance(service_name, str) or not service_name.strip() or len(service_name.strip()) > 40 or slots < 1 or slots > 100:
                return {}, "Cada serviço precisa de nome e quantidade diária válida (1 a 100)."
            service_name = service_name.strip()
            if not isinstance(abbreviation, str) or not abbreviation.strip() or len(abbreviation.strip()) > 8:
                return {}, "Informe uma abreviação para cada serviço (até 8 caracteres)."
            if color not in ("yellow", "blue", "green"):
                return {}, "Selecione uma cor válida para cada serviço."
            if service_name.casefold() in names:
                return {}, "Os nomes dos serviços devem ser únicos dentro da escala."
            names.add(service_name.casefold())
            cleaned_services.append({"name": service_name, "abbreviation": abbreviation.strip(), "color": color, "daily_slots": slots})
        participants = data.get("participants")
        if not isinstance(participants, list) or not participants:
            return {}, "Selecione ao menos um militar para concorrer à escala."
        try:
            participants = list(dict.fromkeys(int(pid) for pid in participants))
        except (TypeError, ValueError):
            return {}, "A lista de participantes é inválida."
        return {"name": name.strip(), "mode": mode, "services": cleaned_services, "participants": participants}, None

    @staticmethod
    def _scale_record(row: sqlite3.Row, roster: dict) -> dict:
        result = dict(row)
        result["services"] = json.loads(result.pop("services_json"))
        participant_ids = json.loads(result.pop("participants_json"))
        result["participants"] = [roster[pid] for pid in participant_ids if pid in roster]
        result["assignments"] = json.loads(result.pop("assignments_json"))
        result["red_dates"] = json.loads(result.pop("red_dates_json"))
        return result

    @staticmethod
    def _validate_vacation(data: dict) -> tuple[dict, str | None]:
        try:
            person_id = int(data.get("person_id"))
            start = date.fromisoformat(data.get("start_date", ""))
            end = date.fromisoformat(data.get("end_date", ""))
            period_number = int(data.get("period_number", 1))
            period_total = int(data.get("period_total", 1))
            reference_year_value = data.get("reference_year")
            reference_year = int(reference_year_value) if reference_year_value is not None else (2025 if start < date(2026, 12, 1) else 2026)
        except (TypeError, ValueError):
            return {}, "Preencha pessoa, período e datas válidas."
        if end < start:
            return {}, "A data de término deve ser igual ou posterior ao início."
        if not 2000 <= reference_year <= 2100:
            return {}, "Informe um ano de referência válido."
        entry_type = data.get("entry_type") or "periodo"
        if entry_type not in ("periodo", "desconto"):
            return {}, "Tipo de lançamento inválido."
        travel_days = data.get("travel_days")
        if travel_days not in (True, False, 0, 1, None):
            return {}, "Informe se há dias adicionais de deslocamento."
        split_plan = str(data.get("split_plan") or "")
        if entry_type == "desconto":
            # Desconto em férias: dias avulsos, sem parcela própria e sem deslocamento.
            period_number, period_total, split_plan, travel_days = 1, 1, "", False
        else:
            if period_total not in (1, 2, 3) or period_number < 1 or period_number > period_total:
                return {}, "Selecione um período válido (até 3 parcelas)."
            if split_plan and split_plan not in VACATION_SPLITS[period_total]:
                return {}, "Divisão das férias inválida: use 30, 15+15, 20+10 ou 10+10+10."
        days = (end - start).days + 1
        if days > 30:
            return {}, "Um lançamento de férias não pode passar de 30 dias."
        presentation = end.toordinal() + (2 if bool(travel_days) else 0) + 1
        return {"person_id": person_id, "start_date": start.isoformat(), "end_date": end.isoformat(), "travel_days": int(bool(travel_days)), "vacation_days": days, "presentation_date": date.fromordinal(presentation).isoformat(), "period_number": period_number, "period_total": period_total, "reference_year": reference_year, "entry_type": entry_type, "split_plan": split_plan}, None

    @staticmethod
    def _vacation_rules_error(db, record: dict, vacation_id: int | None = None, pending: list[dict] = ()) -> str | None:
        """Regras que dependem dos outros lançamentos do militar na mesma referência.

        `pending` são lançamentos ainda não gravados do mesmo lote (importação da planilha)."""
        others = db.execute(
            "SELECT id, entry_type, vacation_days, travel_days, start_date FROM vacation_plan WHERE person_id=? AND reference_year=?",
            (record["person_id"], record["reference_year"]),
        ).fetchall()
        others = [row for row in others if row["id"] != vacation_id]
        others += [{"id": None, **item} for item in pending if item["person_id"] == record["person_id"] and item["reference_year"] == record["reference_year"]]
        if record["travel_days"]:
            used = next((row for row in others if row["travel_days"]), None)
            if used:
                when = date.fromisoformat(used["start_date"]).strftime("%d/%m/%Y")
                return f"Os 2 dias de deslocamento já foram usados por este militar na REF {record['reference_year']} (lançamento iniciado em {when})."
        total = sum(int(row["vacation_days"] or 0) for row in others) + record["vacation_days"]
        if total > 30:
            return f"Na REF {record['reference_year']} este militar ficaria com {total} dias lançados; o máximo é 30 (incluindo descontos)."
        return None

    @staticmethod
    def _validate_person(data: dict) -> tuple[dict, str | None]:
        fields = {
            "name": ("Nome", 80),
            "rank": ("Posto/graduação", 30),
            "function": ("Função", 100),
            "section": ("Seção", 100),
        }
        cleaned = {}
        for key, (label, max_length) in fields.items():
            value = data.get(key)
            if not isinstance(value, str) or not value.strip():
                return {}, f"Preencha o campo {label.lower()}."
            value = value.strip()
            if len(value) > max_length:
                return {}, f"O campo {label.lower()} excede o limite de {max_length} caracteres."
            cleaned[key] = value
        status = data.get("status", "Ativo")
        if status not in ("Ativo", "Inativo"):
            return {}, "Selecione uma situação válida."
        cleaned["status"] = status
        return cleaned, None

    @staticmethod
    def _validate_unit_person(data: dict) -> tuple[dict, str | None]:
        limits = {
            "full_name": ("Nome completo", 120),
            "war_name": ("Nome de guerra", 80),
            "rank": ("Posto/graduação", 40),
            "military_number": ("Número militar", 20),
            "qm": ("QM", 40),
            "section": ("Seção", 100),
            "address": ("Endereço", 240),
            "cpf": ("CPF", 20),
            "military_id": ("Identidade militar", 40),
            "civil_id": ("Identidade civil", 40),
            "prec_cp": ("Prec-CP", 40),
            "blood_type": ("Tipo sanguíneo", 10),
            "email": ("E-mail", 160),
            "religion": ("Religião", 80),
            "phone": ("Telefone", 30),
            "birth_city": ("Cidade natal", 100),
            "mother_name": ("Filiação materna", 120),
            "father_name": ("Filiação paterna", 120),
            "cnh": ("CNH", 30),
            "education": ("Escolaridade", 100),
            "additional_data": ("Dados adicionais", 1000),
        }
        cleaned = {}
        for key, (label, max_length) in limits.items():
            value = data.get(key, "")
            if not isinstance(value, str):
                return {}, f"O campo {label.lower()} é inválido."
            value = value.strip()
            if key in ("full_name", "war_name", "rank") and not value:
                return {}, f"Preencha o campo {label.lower()}."
            if len(value) > max_length:
                return {}, f"O campo {label.lower()} excede o limite de {max_length} caracteres."
            cleaned[key] = value
        if cleaned["rank"] not in UNIT_RANKS:
            return {}, "Selecione um posto/graduação da lista de antiguidade."
        if cleaned["rank"] == "Sd EV" and not cleaned["military_number"]:
            return {}, "Informe o número militar do Soldado EV."
        raw_order = data.get("seniority_order", 1)
        try:
            seniority_order = int(raw_order)
        except (TypeError, ValueError):
            return {}, "Informe a posição de antiguidade nesta graduação."
        if isinstance(raw_order, bool) or seniority_order < 1:
            return {}, "A posição de antiguidade deve ser um número positivo."
        birth_date = data.get("birth_date")
        if birth_date:
            try:
                parsed_date = date.fromisoformat(birth_date) if isinstance(birth_date, str) else None
            except ValueError:
                parsed_date = None
            if parsed_date is None or parsed_date > date.today():
                return {}, "Informe uma data de nascimento válida, que não seja futura."
            cleaned["birth_date"] = parsed_date.isoformat()
        else:
            cleaned["birth_date"] = ""
        if cleaned["cpf"] and cleaned["cpf"] != "000.000.000-00" and len(cleaned["cpf"]) not in (11, 14):
            return {}, "Informe um CPF válido no formato 000.000.000-00."
        cleaned["seniority_order"] = seniority_order
        ordered = {key: cleaned[key] for key in (
            "full_name", "war_name", "birth_date", "rank", "qm", "section", "address", "cpf", "military_id", "military_number", "seniority_order", "additional_data",
            "civil_id", "prec_cp", "blood_type", "email", "religion", "phone", "birth_city", "mother_name", "father_name", "cnh", "education",
        )}
        return ordered, None

    @staticmethod
    def _unit_record(row: sqlite3.Row) -> dict:
        result = dict(row)
        try:
            born = date.fromisoformat(result.get("birth_date") or "")
            now = date.today()
            result["age"] = now.year - born.year - ((now.month, now.day) < (born.month, born.day))
        except ValueError:
            result["age"] = None
        for field in ("military_number", "civil_id", "prec_cp", "blood_type", "email", "religion", "phone", "birth_city", "mother_name", "father_name", "cnh", "education"):
            result.setdefault(field, "")
        return result

    @staticmethod
    def _validate_force_map(data: dict) -> tuple[dict, str | None]:
        activity_date = data.get("activity_date")
        try:
            parsed_date = date.fromisoformat(activity_date) if isinstance(activity_date, str) else None
        except ValueError:
            parsed_date = None
        if parsed_date is None:
            return {}, "Informe uma data válida para o Mapa da Força."
        rows = data.get("rows")
        if not isinstance(rows, list) or not rows:
            return {}, "O efetivo da unidade está vazio; cadastre pessoas antes de criar o mapa."
        if len(rows) > 150:
            return {}, "O mapa suporta até 150 militares por registro."
        allowed_observations = {"", "Férias", "Serviço", "PO", "Rancho", "HT", "Missão", "Dispensa médica", "Outros"}
        cleaned = []
        seen = set()
        with connect_db() as db:
            roster = {row["id"]: row for row in db.execute("SELECT id,rank,war_name,military_number,seniority_order FROM unit_personnel").fetchall()}
        for item in rows:
            if not isinstance(item, dict):
                return {}, "Há uma linha inválida no Mapa da Força."
            try:
                person_id = int(item.get("person_id"))
            except (TypeError, ValueError):
                return {}, "Há uma pessoa inválida no Mapa da Força."
            if person_id in seen:
                return {}, "Uma pessoa foi incluída mais de uma vez no Mapa da Força."
            seen.add(person_id)
            person = roster.get(person_id)
            rank = str(person["rank"] if person else item.get("rank", "")).strip()[:40]
            war_name = str(person["war_name"] if person else item.get("war_name", "")).strip()[:80]
            observation = item.get("observation", "")
            if observation not in allowed_observations:
                return {}, "Selecione uma observação válida."
            other_text = str(item.get("other_text", "")).strip()[:80] if observation == "Outros" else ""
            cleaned.append({"person_id": person_id, "rank": rank, "war_name": war_name, "military_number": str(person["military_number"] if person else item.get("military_number", "")).strip()[:20], "seniority_order": int(person["seniority_order"] or 9999) if person else int(item.get("seniority_order") or 9999), "observation": observation, "other_text": other_text})
        return {"activity_date": parsed_date.isoformat(), "data": {"activity_date": parsed_date.isoformat(), "rows": cleaned}}, None

    @staticmethod
    def _force_map_record(row: sqlite3.Row) -> dict:
        record = dict(row)
        record["data"] = json.loads(record.pop("data_json"))
        return record

    @staticmethod
    def _validate_document(data: dict) -> tuple[dict, str | None]:
        kind = data.get("kind")
        if kind not in ("aditamento", "pernoite", "fatd", "prorrogacao", "adiantamento13"):
            return {}, "Tipo documental inválido."
        number = data.get("bulletin_number")
        if not isinstance(number, str) or not number.strip() or len(number.strip()) > 30:
            return {}, "Informe o número do boletim (até 30 caracteres)."
        document_date = data.get("document_date")
        try:
            parsed_date = date.fromisoformat(document_date) if isinstance(document_date, str) else None
        except ValueError:
            parsed_date = None
        if parsed_date is None:
            return {}, "Informe uma data válida."
        content = data.get("data")
        if not isinstance(content, dict):
            return {}, "Os dados do documento estão inválidos."
        encoded = json.dumps(content, ensure_ascii=False)
        if len(encoded) > 50_000:
            return {}, "O documento excede o limite de conteúdo."
        return {"kind": kind, "bulletin_number": number.strip(), "document_date": parsed_date.isoformat(), "data": content}, None

    @staticmethod
    def _document_record(row: sqlite3.Row) -> dict:
        record = dict(row)
        record["data"] = json.loads(record.pop("data_json"))
        return record

    @staticmethod
    def _task_record(row: sqlite3.Row) -> dict:
        record = dict(row)
        record["id"] = str(record["id"])
        record["due"] = record.pop("due_date")
        record["created"] = record.pop("created_at")
        record.pop("updated_at", None)
        record["events"] = json.loads(record.pop("events_json") or "[]")
        completions = [event for event in record["events"] if event and event[0] == "Concluída"]
        record["completed_by"] = completions[-1][1] if completions else None
        return record

    def _notice_payload(self, row: sqlite3.Row, current_user: sqlite3.Row) -> dict:
        notice = dict(row)
        with connect_db() as db:
            recipients = db.execute(
                """SELECT u.id, u.display_name, nr.acknowledged_at
                   FROM notice_recipients nr JOIN app_users u ON u.id=nr.user_id
                   WHERE nr.notice_id=? ORDER BY u.display_name COLLATE NOCASE""",
                (notice["id"],),
            ).fetchall()
        notice["recipients"] = [dict(item) for item in recipients]
        notice["is_recipient"] = bool(notice.pop("is_recipient"))
        notice["acknowledged"] = bool(notice.pop("acknowledged_at"))
        notice["all_acknowledged"] = bool(recipients) and all(item["acknowledged_at"] for item in recipients)
        notice["recipient_count"] = len(recipients)
        notice["acknowledged_count"] = sum(bool(item["acknowledged_at"]) for item in recipients)
        notice["can_manage"] = current_user["role"] == "admin"
        return notice

    @staticmethod
    def _sync_vacation_notices(db: sqlite3.Connection, period: sqlite3.Row, created_by: str) -> None:
        db.execute("DELETE FROM notices WHERE category='ferias' AND source_type='vacation' AND source_id=?", (period["id"],))
        rank_name = f"{period['rank']} {period['full_name']}".strip()
        start = date.fromisoformat(period["start_date"]).strftime("%d/%m/%Y")
        end = date.fromisoformat(period["end_date"]).strftime("%d/%m/%Y")
        presentation = date.fromisoformat(period["presentation_date"]).strftime("%d/%m/%Y")
        travel = "Os dois dias de deslocamento foram considerados." if period["travel_days"] else "Não há dias adicionais de deslocamento."
        ref = period.get("reference_year")
        if period.get("entry_type") == "desconto":
            days = period["vacation_days"]
            records = [(
                f"Desconto em férias · {rank_name}",
                f"{days} dia(s) de desconto em férias de {rank_name} (REF {ref}): {start} a {end}. Apresentação em {presentation}. Os dias saem da última parcela.",
                period["start_date"],
            )]
        else:
            records = None
        records = records or [
            (f"Início das férias · {rank_name}", f"Início do período {period['period_number']}/{period['period_total']} de férias de {rank_name}. Período: {start} a {end}.", period["start_date"]),
            (f"Apresentação de férias · {rank_name}", f"Apresentação prevista de {rank_name} em {presentation}, após o período {period['period_number']}/{period['period_total']} (término em {end}). {travel}", period["presentation_date"]),
        ]
        recipients = []
        for user_row in db.execute("SELECT id, functions_json FROM app_users").fetchall():
            try:
                functions = json.loads(user_row["functions_json"])
            except (TypeError, json.JSONDecodeError):
                functions = []
            if any(_normalize_function(str(function)) == "ferias" for function in functions):
                recipients.append(user_row["id"])
        for title, subject, notice_date in records:
            cur = db.execute(
                "INSERT INTO notices (title,subject,notice_date,created_by,category,source_type,source_id) VALUES (?,?,?,?, 'ferias','vacation',?)",
                (title, subject, notice_date, created_by, period["id"]),
            )
            db.executemany("INSERT INTO notice_recipients (notice_id,user_id) VALUES (?,?)", [(cur.lastrowid, uid) for uid in recipients])



if __name__ == "__main__":
    import os

    is_render = IS_HOSTED
    port = int(os.environ.get("PORT", os.environ.get("SIGASE_PORT", "8000")))
    host = "0.0.0.0" if is_render else "127.0.0.1"

    initialize_db()

    server = ThreadingHTTPServer((host, port), SigaseHandler)

    print(f"SIGASE disponível em http://{host}:{port}", flush=True)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
