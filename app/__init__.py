from flask import Flask
from flask_cors import CORS
from .database import init_db


def create_app():
    app = Flask(
        __name__,
        template_folder="../templates",
        static_folder="../static",
        static_url_path="/static",
    )

    app.config.from_object("app.config.Config")

    CORS(app)
    init_db(app)

    # Rutas API
    from .routes.pos import pos_bp
    app.register_blueprint(pos_bp, url_prefix="/api/pos")

    # Ruta principal — sirve el frontend
    from .routes.frontend import frontend_bp
    app.register_blueprint(frontend_bp)

    return app
