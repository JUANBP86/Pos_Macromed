import os
from dotenv import load_dotenv

load_dotenv()


class Config:
    SECRET_KEY  = os.getenv("SECRET_KEY", "cambia-esta-clave-en-produccion")
    JWT_SECRET  = os.getenv("JWT_SECRET",  "jwt-secret-cambiame")
    JWT_EXPIRY  = int(os.getenv("JWT_EXPIRY", 43200))
    DEBUG       = os.getenv("FLASK_DEBUG", "1") == "1"

    # ── PostgreSQL ────────────────────────────────────────────
    # Prioridad: DATABASE_URL completa > variables individuales
    _url = os.getenv("DATABASE_URL")
    if not _url:
        _host = os.getenv("DB_HOST",     "localhost")
        _port = os.getenv("DB_PORT",     "5432")
        _name = os.getenv("DB_NAME",     "pos_bonita")
        _user = os.getenv("DB_USER",     "postgres")
        _pass = os.getenv("DB_PASSWORD", "postgres")
        _url  = f"postgresql://{_user}:{_pass}@{_host}:{_port}/{_name}"

    DATABASE_URL = _url

    # Pool de conexiones (psycopg2 SimpleConnectionPool)
    DB_POOL_MIN = int(os.getenv("DB_POOL_MIN", 1))
    DB_POOL_MAX = int(os.getenv("DB_POOL_MAX", 10))
