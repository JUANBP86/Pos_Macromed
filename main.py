from app import create_app
from app.database import _create_tables, _seed

app = create_app()

if __name__ == "__main__":
    # Inicializa esquema y datos semilla al arrancar en modo desarrollo
    with app.app_context():
        _create_tables(app)
        _seed(app)

    app.run(host="0.0.0.0", port=5050, debug=app.config["DEBUG"])
