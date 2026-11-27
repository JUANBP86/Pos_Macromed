-- =============================================================
-- SISTEMA POS - TIENDA DE ROPA
-- Script de inicialización PostgreSQL
-- Uso: psql -U postgres -d pos_bonita -f init.sql
-- =============================================================

-- Primero crea la base de datos si no existe (ejecutar como superusuario):
-- CREATE DATABASE pos_bonita;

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

CREATE INDEX IF NOT EXISTS idx_detalle_venta    ON detalle_ventas (venta_id);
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

-- =============================================================
-- SEED
-- =============================================================

INSERT INTO usuarios_cajas (nombre, usuario, pin_hash, rol) VALUES
    ('Administrador', 'admin',   encode(digest('1234', 'sha256'), 'hex'), 'admin'),
    ('Cajero 1',      'cajero1', encode(digest('0000', 'sha256'), 'hex'), 'cajero'),
    ('Cajero 2',      'cajero2', encode(digest('1111', 'sha256'), 'hex'), 'cajero')
ON CONFLICT (usuario) DO NOTHING;

INSERT INTO categorias (nombre) VALUES
    ('Camisetas'), ('Pantalones'), ('Vestidos'), ('Ropa Interior'),
    ('Calzado'), ('Accesorios'), ('Chaquetas'), ('Ropa Deportiva')
ON CONFLICT (nombre) DO NOTHING;

INSERT INTO productos
    (codigo_barras, referencia, nombre, categoria_id, talla, color,
     precio_detal, precio_mayoreo, cantidad_minima_mayoreo, costo, stock_actual)
SELECT p.*, c.id
FROM (VALUES
    ('7700001000018','CAM-BAS-S-BLA','Camiseta Básica',   'Camisetas',     'S', 'Blanca', 25000,18000,6,12000,20),
    ('7700001000025','CAM-BAS-M-BLA','Camiseta Básica',   'Camisetas',     'M', 'Blanca', 25000,18000,6,12000,25),
    ('7700001000032','CAM-BAS-L-NEG','Camiseta Básica',   'Camisetas',     'L', 'Negra',  25000,18000,6,12000,18),
    ('7700002000017','PAN-JEA-32-AZU','Jean Clásico',     'Pantalones',   '32', 'Azul',   85000,65000,4,42000,12),
    ('7700002000024','PAN-JEA-34-AZU','Jean Clásico',     'Pantalones',   '34', 'Azul',   85000,65000,4,42000,10),
    ('7700003000016','VES-FLO-M-ROS', 'Vestido Floral',   'Vestidos',      'M', 'Rosado', 65000,50000,4,30000, 8),
    ('7700007000012','CHA-JEA-M-AZU', 'Chaqueta Jean',    'Chaquetas',     'M', 'Azul',  120000,95000,3,58000, 6),
    ('7700008000011','DEP-COR-M-GRI', 'Pantaloneta Dep.', 'Ropa Deportiva','M', 'Gris',   35000,26000,6,15000,15)
) AS p(codigo_barras, referencia, nombre, cat_nombre, talla, color,
        precio_detal, precio_mayoreo, cant_min, costo, stock)
JOIN categorias c ON c.nombre = p.cat_nombre
ON CONFLICT (codigo_barras) DO NOTHING;
