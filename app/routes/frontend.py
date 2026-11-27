from flask import Blueprint, render_template, send_from_directory
import os

frontend_bp = Blueprint("frontend", __name__)


@frontend_bp.route("/")
@frontend_bp.route("/pos")
def index():
    return render_template("index.html")


@frontend_bp.route("/admin")
@frontend_bp.route("/admin/<path:_>")   # captura sub-rutas SPA
def admin(_=None):
    return render_template("admin.html")


@frontend_bp.route("/codigos-barras")
def codigos_barras():
    """Página de códigos de barras imprimibles para pruebas."""
    static_dir = os.path.join(os.path.dirname(__file__), "..", "..", "static")
    return send_from_directory(os.path.abspath(static_dir), "codigos_barras.html")
