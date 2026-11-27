"""
database.py — Capa de acceso a datos PostgreSQL
Usa psycopg3 (psycopg) con conexiones nativas.
Cada request obtiene una conexión del pool y la devuelve al finalizar.
"""

import click
from decimal import Decimal
from urllib.parse import urlparse
import psycopg
import psycopg.rows
import psycopg_pool
from flask import current_app, g

# Pool global; se inicializa una sola vez en init_db()
_pool: psycopg_pool.ConnectionPool | None = None


# ─────────────────────────────────────────────
# Pool helpers
# ─────────────────────────────────────────────

def _build_pool(app) -> psycopg_pool.ConnectionPool:
    """Crea el pool a partir de la config de la app."""
    return psycopg_pool.ConnectionPool(
        app.config["DATABASE_URL"],
        min_size=app.config["DB_POOL_MIN"],
        max_size=app.config["DB_POOL_MAX"],
        kwargs={"row_factory": psycopg.rows.dict_row},
    )


# ─────────────────────────────────────────────
# Conexión por request
# ─────────────────────────────────────────────

def get_db():
    """
    Devuelve la conexión PostgreSQL asignada al request actual.
    Si no existe, la toma del pool global.
    """
    if "db" not in g:
        g.db = _pool.getconn()
    return g.db


def close_db(e=None):
    """Devuelve la conexión al pool al terminar el request."""
    db = g.pop("db", None)
    if db is not None:
        try:
            if e is None:
                db.commit()
            else:
                db.rollback()
        finally:
            _pool.putconn(db)


# ─────────────────────────────────────────────
# Inicialización
# ─────────────────────────────────────────────

def ensure_database_exists(db_url: str):
    """Crea la BD si no existe."""
    parsed = urlparse(db_url)
    db_name = parsed.path.lstrip('/')
    
    # URL sin base de datos (conecta a postgres por defecto)
    server_url = f"{parsed.scheme}://{parsed.username}:{parsed.password}@{parsed.hostname}:{parsed.port or 5432}/postgres"
    
    try:
        # Intentar conectar a la BD destino
        with psycopg.connect(db_url) as conn:
            conn.close()
        return True  # ya existe
    except psycopg.Error:
        try:
            # Crear BD desde postgres
            with psycopg.connect(server_url) as conn:
                conn.autocommit = True
                conn.execute(f"CREATE DATABASE {db_name}")
                click.echo(f"✅ Base de datos '{db_name}' creada.")
                return True
        except Exception as e:
            click.echo(f"❌ Error creando BD: {e}")
            return False


def init_db(app):
    """Registra el pool y los hooks de ciclo de vida en la app Flask."""
    global _pool

    with app.app_context():
        # Asegurar que la BD existe
        if ensure_database_exists(app.config["DATABASE_URL"]):
            _pool = _build_pool(app)
        else:
            raise RuntimeError("No se pudo crear/verificar la base de datos")

    app.teardown_appcontext(close_db)

    @app.cli.command("init-db")
    def init_db_command():
        """Crea tablas e inserta datos semilla."""
        _create_tables(app)
        _seed(app)
        click.echo("✅ Base de datos PostgreSQL inicializada.")


def _create_tables(app):
    """Ejecuta el DDL completo (idempotente con IF NOT EXISTS)."""
    with app.app_context():
        conn = _pool.getconn()
        try:
            conn.execute(_DDL)
            _migrar_abonos_cartera(conn)
            conn.commit()
        finally:
            _pool.putconn(conn)


def _migrar_abonos_cartera(conn):
    """Completa desglose y asignaciones de abonos existentes de forma idempotente."""
    conn.execute(
        """UPDATE abonos_cartera
           SET monto_efectivo = monto
           WHERE metodo_pago = 'efectivo'
             AND monto_efectivo = 0 AND monto_tarjeta = 0 AND monto_transferencia = 0"""
    )
    conn.execute(
        """UPDATE abonos_cartera
           SET monto_tarjeta = monto
           WHERE metodo_pago = 'tarjeta'
             AND monto_efectivo = 0 AND monto_tarjeta = 0 AND monto_transferencia = 0"""
    )
    conn.execute(
        """UPDATE abonos_cartera
           SET monto_transferencia = monto
           WHERE metodo_pago = 'transferencia'
             AND monto_efectivo = 0 AND monto_tarjeta = 0 AND monto_transferencia = 0"""
    )

    with conn.cursor() as cur:
        cur.execute(
            """SELECT a.id, a.cuenta_id, a.monto, a.notas
                 FROM abonos_cartera a
                WHERE NOT EXISTS (
                    SELECT 1 FROM abonos_cuotas ac WHERE ac.abono_id = a.id
                )
                ORDER BY a.cuenta_id, a.fecha, a.id"""
        )
        abonos = cur.fetchall()
        cuenta_id_actual = None
        cuotas = []
        for abono in abonos:
            if abono["notas"] == "Abono inicial de factura":
                continue
            if abono["cuenta_id"] != cuenta_id_actual:
                cuenta_id_actual = abono["cuenta_id"]
                cur.execute(
                    """SELECT id, abonado FROM cuotas_cartera
                       WHERE cuenta_id = %s
                       ORDER BY fecha_vencimiento, numero""",
                    (cuenta_id_actual,),
                )
                cuotas = [
                    {"id": q["id"], "pendiente_asignar": Decimal(q["abonado"])}
                    for q in cur.fetchall()
                ]

            restante = Decimal(abono["monto"])
            for cuota in cuotas:
                asignado = min(restante, cuota["pendiente_asignar"])
                if asignado <= 0:
                    continue
                cur.execute(
                    """INSERT INTO abonos_cuotas (abono_id, cuota_id, monto)
                       VALUES (%s, %s, %s)
                       ON CONFLICT (abono_id, cuota_id) DO NOTHING""",
                    (abono["id"], cuota["id"], asignado),
                )
                restante -= asignado
                cuota["pendiente_asignar"] -= asignado
                if restante <= 0:
                    break
            if restante > 0:
                raise RuntimeError(
                    f"No se pudieron reconstruir las cuotas del abono {abono['id']}; "
                    f"faltan {restante} por asignar."
                )


def _seed(app):
    """Inserta datos de ejemplo si las tablas están vacías."""
    import hashlib

    def sha256(pin: str) -> str:
        return hashlib.sha256(pin.encode()).hexdigest()

    with app.app_context():
        conn = _pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM usuarios_cajas")
                if cur.fetchone()["count"] > 0:
                    return  # ya sembrado

                # Usuarios
                cur.executemany(
                    """INSERT INTO usuarios_cajas (nombre, usuario, pin_hash, rol)
                       VALUES (%s, %s, %s, %s) ON CONFLICT (usuario) DO NOTHING""",
                    [
                        ("Administrador", "admin",   sha256("1234"), "admin"),
                        ("Cajero 1",      "cajero1", sha256("0000"), "cajero"),
                        ("Cajero 2",      "cajero2", sha256("1111"), "cajero"),
                    ],
                )

                # Categorías
                categorias = [
                    ("Camisetas",), ("Pantalones",), ("Vestidos",),
                    ("Ropa Interior",), ("Calzado",), ("Accesorios",),
                    ("Chaquetas",), ("Ropa Deportiva",),
                ]
                cur.executemany(
                    "INSERT INTO categorias (nombre) VALUES (%s) ON CONFLICT (nombre) DO NOTHING",
                    categorias,
                )

                # Productos de ejemplo
                cur.execute("SELECT id, nombre FROM categorias")
                cats = {r["nombre"]: r["id"] for r in cur.fetchall()}

                productos = [
                    ("7700001000018", "CAM-BAS-S-BLA", "Camiseta Básica",    cats["Camisetas"],      "S",  "Blanca",  25000, 18000, 6, 12000, 20),
                    ("7700001000025", "CAM-BAS-M-BLA", "Camiseta Básica",    cats["Camisetas"],      "M",  "Blanca",  25000, 18000, 6, 12000, 25),
                    ("7700001000032", "CAM-BAS-L-NEG", "Camiseta Básica",    cats["Camisetas"],      "L",  "Negra",   25000, 18000, 6, 12000, 18),
                    ("7700002000017", "PAN-JEA-32-AZU","Jean Clásico",       cats["Pantalones"],     "32", "Azul",    85000, 65000, 4, 42000, 12),
                    ("7700002000024", "PAN-JEA-34-AZU","Jean Clásico",       cats["Pantalones"],     "34", "Azul",    85000, 65000, 4, 42000, 10),
                    ("7700003000016", "VES-FLO-M-ROS", "Vestido Floral",     cats["Vestidos"],       "M",  "Rosado",  65000, 50000, 4, 30000,  8),
                    ("7700007000012", "CHA-JEA-M-AZU", "Chaqueta Jean",      cats["Chaquetas"],      "M",  "Azul",   120000, 95000, 3, 58000,  6),
                    ("7700008000011", "DEP-COR-M-GRI", "Pantaloneta Dep.",   cats["Ropa Deportiva"], "M",  "Gris",    35000, 26000, 6, 15000, 15),
                ]
                cur.executemany(
                    """INSERT INTO productos
                           (codigo_barras, referencia, nombre, categoria_id, talla, color,
                            precio_detal, precio_mayoreo, cantidad_minima_mayoreo, costo, stock_actual)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (codigo_barras) DO NOTHING""",
                    productos,
                )
            conn.commit()
        finally:
            _pool.putconn(conn)


# ─────────────────────────────────────────────
# DDL — schema completo (idempotente)
# ─────────────────────────────────────────────

_DDL = """
-- Extensión para hashing nativo (seed usa Python, pero útil en queries)
CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- ── usuarios_cajas ──────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS usuarios_cajas (
    id          SERIAL          PRIMARY KEY,
    nombre      VARCHAR(100)    NOT NULL,
    usuario     VARCHAR(50)     NOT NULL UNIQUE,
    pin_hash    VARCHAR(64)     NOT NULL,
    rol         VARCHAR(20)     NOT NULL DEFAULT 'cajero'
                                CHECK (rol IN ('admin', 'cajero')),
    activo      BOOLEAN         NOT NULL DEFAULT TRUE,
    creado_en   TIMESTAMPTZ     NOT NULL DEFAULT NOW()
);

-- ── clientes ───────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS clientes (
    id          SERIAL          PRIMARY KEY,
    nombre      VARCHAR(150)    NOT NULL,
    documento   VARCHAR(40)     NOT NULL UNIQUE,
    telefono    VARCHAR(30),
    creado_en   TIMESTAMPTZ     NOT NULL DEFAULT NOW()
);

-- ── categorias ──────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS categorias (
    id      SERIAL       PRIMARY KEY,
    nombre  VARCHAR(80)  NOT NULL UNIQUE
);

-- ── productos ───────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS productos (
    id                      SERIAL          PRIMARY KEY,
    codigo_barras           VARCHAR(50)     NOT NULL UNIQUE,
    referencia              VARCHAR(50),
    nombre                  TEXT            NOT NULL,
    descripcion             TEXT,
    categoria_id            INTEGER         REFERENCES categorias(id) ON DELETE SET NULL,
    talla                   VARCHAR(10),
    color                   VARCHAR(30),
    precio_detal            NUMERIC(12,2)   NOT NULL DEFAULT 0,
    precio_mayoreo          NUMERIC(12,2)   NOT NULL DEFAULT 0,
    cantidad_minima_mayoreo INTEGER         NOT NULL DEFAULT 6,
    costo                   NUMERIC(12,2)   NOT NULL DEFAULT 0,
    stock_actual            INTEGER         NOT NULL DEFAULT 0,
    stock_minimo            INTEGER         NOT NULL DEFAULT 2,
    unidad                  VARCHAR(20)     NOT NULL DEFAULT 'und',
    activo                  BOOLEAN         NOT NULL DEFAULT TRUE,
    creado_en               TIMESTAMPTZ     NOT NULL DEFAULT NOW(),
    actualizado_en          TIMESTAMPTZ     NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_productos_codigo    ON productos (codigo_barras);
CREATE INDEX IF NOT EXISTS idx_productos_nombre    ON productos USING gin(to_tsvector('spanish', nombre));
CREATE INDEX IF NOT EXISTS idx_productos_categoria ON productos (categoria_id);

-- ── ventas ──────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS ventas (
    id              SERIAL          PRIMARY KEY,
    usuario_id      INTEGER         NOT NULL REFERENCES usuarios_cajas(id),
    tipo_venta      VARCHAR(20)     NOT NULL DEFAULT 'detal'
                                    CHECK (tipo_venta IN ('detal', 'mayoreo')),
    subtotal        NUMERIC(12,2)   NOT NULL DEFAULT 0,
    descuento       NUMERIC(12,2)   NOT NULL DEFAULT 0,
    total           NUMERIC(12,2)   NOT NULL DEFAULT 0,
    tipo_pago       VARCHAR(20)     NOT NULL DEFAULT 'contado'
                                    CHECK (tipo_pago IN ('contado','credito')),
    cliente_id      INTEGER         REFERENCES clientes(id),
    metodo_pago     VARCHAR(20)     NOT NULL DEFAULT 'efectivo'
                                    CHECK (metodo_pago IN ('efectivo','tarjeta','transferencia','mixto')),
    monto_recibido  NUMERIC(12,2),
    cambio          NUMERIC(12,2)   NOT NULL DEFAULT 0,
    notas           TEXT,
    anulada         BOOLEAN         NOT NULL DEFAULT FALSE,
    fecha           TIMESTAMPTZ     NOT NULL DEFAULT NOW()
);

ALTER TABLE ventas ADD COLUMN IF NOT EXISTS tipo_pago VARCHAR(20) NOT NULL DEFAULT 'contado';
ALTER TABLE ventas ADD COLUMN IF NOT EXISTS cliente_id INTEGER REFERENCES clientes(id);

CREATE INDEX IF NOT EXISTS idx_ventas_fecha   ON ventas (fecha);
CREATE INDEX IF NOT EXISTS idx_ventas_usuario ON ventas (usuario_id);
CREATE INDEX IF NOT EXISTS idx_ventas_tipo    ON ventas (tipo_venta);

-- ── cartera ────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS cuentas_cobrar (
    id              SERIAL          PRIMARY KEY,
    cliente_id      INTEGER         NOT NULL REFERENCES clientes(id),
    venta_id        INTEGER         UNIQUE REFERENCES ventas(id),
    origen          VARCHAR(20)     NOT NULL CHECK (origen IN ('venta','cartera_anterior')),
    descripcion     TEXT,
    total           NUMERIC(12,2)   NOT NULL CHECK (total > 0),
    saldo_pendiente NUMERIC(12,2)   NOT NULL CHECK (saldo_pendiente >= 0),
    creada_por      INTEGER         NOT NULL REFERENCES usuarios_cajas(id),
    fecha           TIMESTAMPTZ     NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_cuentas_cliente ON cuentas_cobrar (cliente_id);
CREATE INDEX IF NOT EXISTS idx_cuentas_saldo ON cuentas_cobrar (saldo_pendiente);

CREATE TABLE IF NOT EXISTS cuotas_cartera (
    id                SERIAL          PRIMARY KEY,
    cuenta_id         INTEGER         NOT NULL REFERENCES cuentas_cobrar(id) ON DELETE CASCADE,
    numero            INTEGER         NOT NULL CHECK (numero > 0),
    monto             NUMERIC(12,2)   NOT NULL CHECK (monto > 0),
    abonado           NUMERIC(12,2)   NOT NULL DEFAULT 0 CHECK (abonado >= 0),
    fecha_vencimiento DATE            NOT NULL,
    UNIQUE (cuenta_id, numero)
);

CREATE INDEX IF NOT EXISTS idx_cuotas_vencimiento ON cuotas_cartera (fecha_vencimiento);

CREATE TABLE IF NOT EXISTS abonos_cartera (
    id              SERIAL          PRIMARY KEY,
    cuenta_id       INTEGER         NOT NULL REFERENCES cuentas_cobrar(id),
    usuario_id      INTEGER         NOT NULL REFERENCES usuarios_cajas(id),
    monto           NUMERIC(12,2)   NOT NULL CHECK (monto > 0),
    metodo_pago     VARCHAR(20)     NOT NULL
                                    CHECK (metodo_pago IN ('efectivo','tarjeta','transferencia','mixto')),
    notas           TEXT,
    fecha           TIMESTAMPTZ     NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_abonos_cuenta ON abonos_cartera (cuenta_id);
CREATE INDEX IF NOT EXISTS idx_abonos_fecha ON abonos_cartera (fecha);

ALTER TABLE abonos_cartera
    ADD COLUMN IF NOT EXISTS monto_efectivo NUMERIC(12,2) NOT NULL DEFAULT 0 CHECK (monto_efectivo >= 0),
    ADD COLUMN IF NOT EXISTS monto_tarjeta NUMERIC(12,2) NOT NULL DEFAULT 0 CHECK (monto_tarjeta >= 0),
    ADD COLUMN IF NOT EXISTS monto_transferencia NUMERIC(12,2) NOT NULL DEFAULT 0 CHECK (monto_transferencia >= 0);

CREATE TABLE IF NOT EXISTS abonos_cuotas (
    abono_id    INTEGER         NOT NULL REFERENCES abonos_cartera(id),
    cuota_id    INTEGER         NOT NULL REFERENCES cuotas_cartera(id),
    monto       NUMERIC(12,2)   NOT NULL CHECK (monto > 0),
    PRIMARY KEY (abono_id, cuota_id)
);

CREATE TABLE IF NOT EXISTS reversiones_abonos (
    id              SERIAL          PRIMARY KEY,
    abono_id        INTEGER         NOT NULL UNIQUE REFERENCES abonos_cartera(id),
    usuario_id      INTEGER         NOT NULL REFERENCES usuarios_cajas(id),
    motivo          TEXT            NOT NULL,
    fecha           TIMESTAMPTZ     NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS seguimientos_cartera (
    id                  SERIAL          PRIMARY KEY,
    cuenta_id           INTEGER         NOT NULL REFERENCES cuentas_cobrar(id),
    usuario_id          INTEGER         NOT NULL REFERENCES usuarios_cajas(id),
    resultado           VARCHAR(30)     NOT NULL
                                        CHECK (resultado IN ('contactado','promesa_pago','sin_compromiso','no_responde','numero_incorrecto')),
    canal               VARCHAR(20)     NOT NULL
                                        CHECK (canal IN ('llamada','whatsapp','presencial','otro')),
    notas               TEXT,
    proxima_fecha       DATE,
    telefono            VARCHAR(30),
    fecha               TIMESTAMPTZ     NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_seguimientos_cuenta_fecha
    ON seguimientos_cartera (cuenta_id, fecha DESC);

CREATE TABLE IF NOT EXISTS importes_cartera (
    id                  SERIAL          PRIMARY KEY,
    hash_archivo        VARCHAR(64)     NOT NULL UNIQUE,
    nombre_archivo      TEXT            NOT NULL,
    cuentas_importadas  INTEGER         NOT NULL,
    creado_por          INTEGER         NOT NULL REFERENCES usuarios_cajas(id),
    fecha               TIMESTAMPTZ     NOT NULL DEFAULT NOW()
);

-- ── detalle_ventas ──────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS detalle_ventas (
    id              SERIAL          PRIMARY KEY,
    venta_id        INTEGER         NOT NULL REFERENCES ventas(id) ON DELETE CASCADE,
    producto_id     INTEGER         NOT NULL REFERENCES productos(id),
    nombre_snapshot TEXT            NOT NULL,
    codigo_snapshot VARCHAR(50)     NOT NULL,
    cantidad        INTEGER         NOT NULL DEFAULT 1 CHECK (cantidad > 0),
    precio_unitario NUMERIC(12,2)   NOT NULL DEFAULT 0,
    descuento_linea NUMERIC(12,2)   NOT NULL DEFAULT 0,
    subtotal        NUMERIC(12,2)   NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_detalle_venta   ON detalle_ventas (venta_id);
CREATE INDEX IF NOT EXISTS idx_detalle_producto ON detalle_ventas (producto_id);

-- ── cierres_caja ────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS cierres_caja (
    id                  SERIAL          PRIMARY KEY,
    usuario_id          INTEGER         NOT NULL REFERENCES usuarios_cajas(id),
    total_transacciones INTEGER         NOT NULL DEFAULT 0,
    total_efectivo      NUMERIC(12,2)   NOT NULL DEFAULT 0,
    total_tarjeta       NUMERIC(12,2)   NOT NULL DEFAULT 0,
    total_transferencia NUMERIC(12,2)   NOT NULL DEFAULT 0,
    total_general       NUMERIC(12,2)   NOT NULL DEFAULT 0,
    notas               TEXT,
    fecha               TIMESTAMPTZ     NOT NULL DEFAULT NOW()
);
"""
