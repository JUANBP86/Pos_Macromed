"""
auth.py — JWT ligero + decoradores de acceso para el POS.
No depende de librerías externas pesadas (PyJWT, etc.)
"""
import hashlib
import hmac
import base64
import json
import time
from functools import wraps
from flask import request, jsonify, current_app


# ─────────────────────────────────────────────
# JWT helpers
# ─────────────────────────────────────────────

def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _sign(header_payload: str, secret: str) -> str:
    sig = hmac.new(secret.encode(), header_payload.encode(), hashlib.sha256).digest()
    return _b64url(sig)


def generate_token(user_id: int, nombre: str, rol: str) -> str:
    secret  = current_app.config["JWT_SECRET"]
    expiry  = current_app.config["JWT_EXPIRY"]
    header  = _b64url(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = _b64url(json.dumps({
        "sub":    user_id,
        "nombre": nombre,
        "rol":    rol,
        "exp":    int(time.time()) + expiry,
    }).encode())
    sig = _sign(f"{header}.{payload}", secret)
    return f"{header}.{payload}.{sig}"


def verify_token(token: str) -> dict | None:
    try:
        secret = current_app.config["JWT_SECRET"]
        header, payload, sig = token.split(".")
        if not hmac.compare_digest(sig, _sign(f"{header}.{payload}", secret)):
            return None
        data = json.loads(base64.urlsafe_b64decode(payload + "=="))
        if data["exp"] < time.time():
            return None
        return data
    except Exception:
        return None


# ─────────────────────────────────────────────
# Decoradores
# ─────────────────────────────────────────────

def login_required(f):
    """Valida el Bearer token. Inyecta request.user_id, .user_nombre, .user_rol."""
    @wraps(f)
    def wrapper(*args, **kwargs):
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return jsonify({"error": "Token requerido"}), 401
        data = verify_token(auth[7:])
        if not data:
            return jsonify({"error": "Token inválido o expirado"}), 401
        request.user_id     = data["sub"]
        request.user_nombre = data["nombre"]
        request.user_rol    = data["rol"]
        return f(*args, **kwargs)
    return wrapper


def admin_required(f):
    """Exige rol 'admin'. Debe ir DESPUÉS de @login_required."""
    @wraps(f)
    def wrapper(*args, **kwargs):
        if getattr(request, "user_rol", None) != "admin":
            return jsonify({"error": "Se requiere rol administrador"}), 403
        return f(*args, **kwargs)
    return wrapper


# ─────────────────────────────────────────────
# Hash de PIN
# ─────────────────────────────────────────────

def hash_pin(pin: str) -> str:
    return hashlib.sha256(pin.encode()).hexdigest()
