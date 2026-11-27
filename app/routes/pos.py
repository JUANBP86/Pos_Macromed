"""
pos.py — API REST del POS
Prefijo: /api/pos

Endpoints
─────────────────────────────────────────────────────────
AUTH
  POST   /login

PRODUCTOS (POS + backoffice)
  GET    /producto/barcode/<codigo>   buscar por código de barras (flujo scanner)
  GET    /productos                   listar todos (con filtros opcionales)
  POST   /productos                   crear  [admin]
  PUT    /productos/<id>              editar [admin]
  DELETE /productos/<id>              soft-delete [admin]

VENTAS
  POST   /venta                       procesar venta (detal o mayoreo)
  GET    /venta/<id>                  detalle + ticket
  GET    /ventas/hoy                  resumen del día
  PUT    /venta/<id>/anular           anular venta [admin]

CAJA
  POST   /cierre-caja                 registrar cierre
  GET    /cierres-caja                historial de cierres [admin]

USUARIOS
  GET    /usuarios                    listar [admin]
  POST   /usuarios                    crear  [admin]
  PUT    /usuarios/<id>               editar [admin]
  DELETE /usuarios/<id>               desactivar [admin]
"""

import csv
from datetime import date, datetime, timedelta
import hashlib
import io
import math
import re
import unicodedata
from flask import Blueprint, request, jsonify, Response
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from psycopg.errors import UniqueViolation
from zipfile import BadZipFile
from ..database import get_db
from ..auth import login_required, admin_required, generate_token, hash_pin

pos_bp = Blueprint("pos", __name__)


# ═══════════════════════════════════════════════════════════════
# AUTH
# ═══════════════════════════════════════════════════════════════

@pos_bp.route("/login", methods=["POST"])
def login():
    data    = request.get_json(silent=True) or {}
    usuario = str(data.get("usuario", "")).strip()
    pin     = str(data.get("pin", "")).strip()

    if not usuario or not pin:
        return jsonify({"error": "usuario y pin son requeridos"}), 400

    db = get_db()
    with db.cursor() as cur:
        cur.execute(
            """SELECT id, nombre, rol
               FROM   usuarios_cajas
               WHERE  usuario = %s AND pin_hash = %s AND activo = TRUE""",
            (usuario, hash_pin(pin)),
        )
        user = cur.fetchone()

    if not user:
        return jsonify({"error": "Credenciales incorrectas"}), 401

    token = generate_token(user["id"], user["nombre"], user["rol"])
    return jsonify({
        "token": token,
        "usuario": {"id": user["id"], "nombre": user["nombre"], "rol": user["rol"]},
    })


# ═══════════════════════════════════════════════════════════════
# PRODUCTOS
# ═══════════════════════════════════════════════════════════════

@pos_bp.route("/producto/barcode/<string:codigo>", methods=["GET"])
@login_required
def producto_por_barcode(codigo: str):
    """
    Endpoint principal del flujo de scanner.
    La pistola HID envía el código y este endpoint devuelve el producto
    con ambos precios; el frontend decide cuál mostrar según tipo_venta.
    """
    db = get_db()
    with db.cursor() as cur:
        cur.execute(
            """SELECT p.id, p.codigo_barras, p.referencia, p.nombre,
                      p.talla, p.color,
                      COALESCE(c.nombre, '') AS categoria,
                      p.precio_detal, p.precio_mayoreo,
                      p.cantidad_minima_mayoreo,
                      p.stock_actual, p.unidad
               FROM   productos p
               LEFT JOIN categorias c ON c.id = p.categoria_id
               WHERE  p.codigo_barras = %s AND p.activo = TRUE""",
            (codigo,),
        )
        prod = cur.fetchone()

    if not prod:
        return jsonify({"error": "Producto no encontrado"}), 404

    if prod["stock_actual"] <= 0:
        return jsonify({"error": "Sin stock disponible", "producto": dict(prod)}), 409

    return jsonify(dict(prod))


@pos_bp.route("/productos", methods=["GET"])
@login_required
def listar_productos():
    """
    Parámetros opcionales:
      ?q=texto        búsqueda full-text en nombre
      ?categoria=id   filtrar por categoría
      ?activo=1|0     (default: solo activos)
    """
    q          = request.args.get("q", "").strip()
    cat_id     = request.args.get("categoria")
    activo     = request.args.get("activo", "1") == "1"

    conditions = ["p.activo = %s"]
    params     = [activo]

    if q:
        conditions.append("to_tsvector('spanish', p.nombre) @@ plainto_tsquery('spanish', %s)")
        params.append(q)
    if cat_id:
        conditions.append("p.categoria_id = %s")
        params.append(int(cat_id))

    where = " AND ".join(conditions)

    db = get_db()
    with db.cursor() as cur:
        cur.execute(
            f"""SELECT p.id, p.codigo_barras, p.referencia, p.nombre,
                       p.talla, p.color,
                       COALESCE(c.nombre,'') AS categoria,
                       p.precio_detal, p.precio_mayoreo,
                       p.cantidad_minima_mayoreo, p.costo,
                       p.stock_actual, p.stock_minimo, p.unidad, p.activo
                FROM   productos p
                LEFT JOIN categorias c ON c.id = p.categoria_id
                WHERE  {where}
                ORDER  BY c.nombre, p.nombre""",
            params,
        )
        rows = cur.fetchall()

    return jsonify([dict(r) for r in rows])


@pos_bp.route("/productos", methods=["POST"])
@login_required
@admin_required
def crear_producto():
    d = request.get_json(silent=True) or {}
    requeridos = ("codigo_barras", "nombre", "precio_detal")
    if not all(d.get(k) for k in requeridos):
        return jsonify({"error": f"Campos requeridos: {', '.join(requeridos)}"}), 400

    db = get_db()
    with db.cursor() as cur:
        # Resolver/crear categoría
        categoria_id = _resolver_categoria(cur, d.get("categoria"))

        cur.execute(
            """INSERT INTO productos
                   (codigo_barras, referencia, nombre, descripcion, categoria_id,
                    talla, color, precio_detal, precio_mayoreo,
                    cantidad_minima_mayoreo, costo, stock_actual, stock_minimo, unidad)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               RETURNING id""",
            (
                d["codigo_barras"],
                d.get("referencia"),
                d["nombre"],
                d.get("descripcion"),
                categoria_id,
                d.get("talla"),
                d.get("color"),
                float(d["precio_detal"]),
                float(d.get("precio_mayoreo", d["precio_detal"])),
                int(d.get("cantidad_minima_mayoreo", 6)),
                float(d.get("costo", 0)),
                int(d.get("stock_actual", 0)),
                int(d.get("stock_minimo", 2)),
                d.get("unidad", "und"),
            ),
        )
        nuevo_id = cur.fetchone()["id"]
    db.commit()
    return jsonify({"id": nuevo_id, "message": "Producto creado"}), 201


@pos_bp.route("/productos/<int:prod_id>", methods=["PUT"])
@login_required
@admin_required
def editar_producto(prod_id: int):
    d  = request.get_json(silent=True) or {}
    db = get_db()
    with db.cursor() as cur:
        cur.execute("SELECT id FROM productos WHERE id = %s", (prod_id,))
        if not cur.fetchone():
            return jsonify({"error": "Producto no encontrado"}), 404

        categoria_id = _resolver_categoria(cur, d.get("categoria")) if "categoria" in d else None

        # Construir SET dinámico solo con campos enviados
        campos = {
            "codigo_barras":           d.get("codigo_barras"),
            "referencia":              d.get("referencia"),
            "nombre":                  d.get("nombre"),
            "descripcion":             d.get("descripcion"),
            "categoria_id":            categoria_id,
            "talla":                   d.get("talla"),
            "color":                   d.get("color"),
            "precio_detal":            d.get("precio_detal"),
            "precio_mayoreo":          d.get("precio_mayoreo"),
            "cantidad_minima_mayoreo": d.get("cantidad_minima_mayoreo"),
            "costo":                   d.get("costo"),
            "stock_actual":            d.get("stock_actual"),
            "stock_minimo":            d.get("stock_minimo"),
            "unidad":                  d.get("unidad"),
            "activo":                  d.get("activo"),
        }
        set_clause, vals = _build_update(campos)
        if not set_clause:
            return jsonify({"error": "Sin campos para actualizar"}), 400

        vals.append(prod_id)
        cur.execute(
            f"UPDATE productos SET {set_clause}, actualizado_en = NOW() WHERE id = %s",
            vals,
        )
    db.commit()
    return jsonify({"message": "Producto actualizado"})


@pos_bp.route("/productos/<int:prod_id>", methods=["DELETE"])
@login_required
@admin_required
def eliminar_producto(prod_id: int):
    db = get_db()
    with db.cursor() as cur:
        cur.execute(
            "UPDATE productos SET activo = FALSE, actualizado_en = NOW() WHERE id = %s",
            (prod_id,),
        )
    db.commit()
    return jsonify({"message": "Producto desactivado"})


# ═══════════════════════════════════════════════════════════════
# VENTAS
# ═══════════════════════════════════════════════════════════════

@pos_bp.route("/venta", methods=["POST"])
@login_required
def crear_venta():
    """
    Body JSON:
    {
      "tipo_venta":    "detal" | "mayoreo",
      "tipo_pago":     "contado" | "credito",
      "metodo_pago":   "efectivo" | "tarjeta" | "transferencia" | "mixto",
      "monto_recibido": 50000,        // opcional, para calcular cambio
      "cliente":       {"nombre": "...", "documento": "...", "telefono": "..."},
      "cuotas":        [{"monto": 50000, "fecha_vencimiento": "YYYY-MM-DD"}],
      "descuento":      0,            // descuento global sobre el subtotal
      "notas":          "...",
      "items": [
        { "producto_id": 1, "cantidad": 2 },
        ...
      ]
    }
    El precio aplicado se elige automáticamente:
      - tipo_venta = 'mayoreo' Y cantidad >= cantidad_minima_mayoreo → precio_mayoreo
      - en cualquier otro caso → precio_detal
    """
    d          = request.get_json(silent=True) or {}
    if not isinstance(d, dict):
        return jsonify({"error": "Datos de venta inválidos"}), 400
    items_req  = d.get("items", [])
    tipo_venta = d.get("tipo_venta", "detal")
    tipo_pago  = d.get("tipo_pago", "contado")
    metodo     = d.get("metodo_pago", "efectivo")
    try:
        descuento = round(float(d.get("descuento", 0)), 2)
    except (TypeError, ValueError):
        return jsonify({"error": "Descuento inválido"}), 400
    if not math.isfinite(descuento):
        return jsonify({"error": "Descuento inválido"}), 400
    monto_rec  = d.get("monto_recibido")

    if tipo_venta not in ("detal", "mayoreo"):
        return jsonify({"error": "tipo_venta debe ser 'detal' o 'mayoreo'"}), 400
    if tipo_pago not in ("contado", "credito"):
        return jsonify({"error": "tipo_pago debe ser 'contado' o 'credito'"}), 400
    if metodo not in ("efectivo", "tarjeta", "transferencia", "mixto"):
        return jsonify({"error": "metodo_pago inválido"}), 400
    if descuento < 0:
        return jsonify({"error": "El descuento no puede ser negativo"}), 400
    if not isinstance(items_req, list):
        return jsonify({"error": "La lista de productos es inválida"}), 400
    if not items_req:
        return jsonify({"error": "El carrito está vacío"}), 400
    if any(not isinstance(item, dict) for item in items_req):
        return jsonify({"error": "Item inválido en el carrito"}), 400

    cliente_data = d.get("cliente") or {}
    cuotas_req = d.get("cuotas") or []
    if not isinstance(cliente_data, dict) or not isinstance(cuotas_req, list):
        return jsonify({"error": "Datos de cliente o cuotas inválidos"}), 400
    try:
        abono_inicial = round(float(d.get("abono_inicial", 0)), 2)
        cuotas = [
            {
                "monto": round(float(cuota.get("monto", 0)), 2),
                "fecha_vencimiento": str(cuota.get("fecha_vencimiento", "")),
            }
            for cuota in cuotas_req
        ]
    except (AttributeError, TypeError, ValueError):
        return jsonify({"error": "Abono o cuotas inválidos"}), 400
    if not math.isfinite(abono_inicial) or any(not math.isfinite(c["monto"]) for c in cuotas):
        return jsonify({"error": "Abono o cuotas inválidos"}), 400
    if tipo_pago == "credito":
        nombre_cliente = str(cliente_data.get("nombre") or "").strip()
        documento_cliente = str(cliente_data.get("documento") or "").strip()
        telefono_cliente = str(cliente_data.get("telefono") or "").strip()
        if not nombre_cliente or not documento_cliente:
            return jsonify({"error": "El nombre y documento del cliente son obligatorios para vender a crédito"}), 400
        if not telefono_cliente:
            return jsonify({"error": "El teléfono del cliente es obligatorio para vender a crédito"}), 400
        if len(nombre_cliente) > 150 or len(documento_cliente) > 40:
            return jsonify({"error": "El nombre o documento del cliente excede el máximo permitido"}), 400
        if len(telefono_cliente) > 30:
            return jsonify({"error": "El teléfono del cliente excede el máximo permitido"}), 400
        if abono_inicial < 0:
            return jsonify({"error": "El abono inicial no puede ser negativo"}), 400
        if not cuotas or any(c["monto"] <= 0 or not c["fecha_vencimiento"] for c in cuotas):
            return jsonify({"error": "Agregue al menos una cuota con monto y fecha de vencimiento"}), 400
        try:
            for cuota in cuotas:
                vencimiento = date.fromisoformat(cuota["fecha_vencimiento"])
                if vencimiento < date.today():
                    return jsonify({"error": "La fecha de vencimiento no puede estar en el pasado"}), 400
        except ValueError:
            return jsonify({"error": "Fecha de vencimiento inválida"}), 400

    db      = get_db()
    lineas  = []
    subtotal = 0.0
    cliente_id = None

    with db.cursor() as cur:
        for item in items_req:
            prod_id = item.get("producto_id")
            try:
                qty = int(item.get("cantidad", 1))
            except (TypeError, ValueError):
                return jsonify({"error": "Cantidad inválida en el carrito"}), 400

            if not prod_id or qty <= 0:
                return jsonify({"error": "Item inválido en el carrito"}), 400

            cur.execute(
                """SELECT id, nombre, codigo_barras,
                          precio_detal, precio_mayoreo,
                          cantidad_minima_mayoreo, stock_actual
                   FROM   productos
                   WHERE  id = %s AND activo = TRUE""",
                (prod_id,),
            )
            prod = cur.fetchone()
            if not prod:
                return jsonify({"error": f"Producto id={prod_id} no encontrado"}), 400
            if prod["stock_actual"] < qty:
                return jsonify({
                    "error": f"Stock insuficiente para '{prod['nombre']}' "
                             f"(disponible: {prod['stock_actual']})"
                }), 400

            # Precio según tipo de venta y cantidad
            usar_mayoreo = (
                tipo_venta == "mayoreo"
                and qty >= prod["cantidad_minima_mayoreo"]
            )
            precio_unit = float(
                prod["precio_mayoreo"] if usar_mayoreo else prod["precio_detal"]
            )
            sub = precio_unit * qty
            subtotal += sub

            lineas.append({
                "producto_id":     prod["id"],
                "nombre_snapshot": prod["nombre"],
                "codigo_snapshot": prod["codigo_barras"],
                "cantidad":        qty,
                "precio_unitario": precio_unit,
                "subtotal":        sub,
            })

        total  = max(0.0, subtotal - descuento)
        if tipo_pago == "credito":
            saldo_credito = round(total - abono_inicial, 2)
            if abono_inicial >= total:
                return jsonify({"error": "El abono inicial debe ser menor al total para una venta a crédito"}), 400
            if round(sum(c["monto"] for c in cuotas), 2) != saldo_credito:
                return jsonify({"error": "La suma de las cuotas debe ser igual al saldo pendiente"}), 400
            cliente_id = _resolver_cliente(cur, cliente_data)
            cambio = 0.0
        else:
            try:
                monto_rec = round(float(monto_rec), 2) if monto_rec is not None else None
            except (TypeError, ValueError):
                return jsonify({"error": "Monto recibido inválido"}), 400
            if monto_rec is not None and not math.isfinite(monto_rec):
                return jsonify({"error": "Monto recibido inválido"}), 400
            if metodo == "efectivo" and (monto_rec is None or monto_rec < total):
                return jsonify({"error": "El efectivo recibido debe cubrir el total"}), 400
            cambio = max(0.0, monto_rec - total) if monto_rec is not None else 0.0

        # Cabecera de venta
        cur.execute(
            """INSERT INTO ventas
                   (usuario_id, tipo_venta, subtotal, descuento, total, tipo_pago, cliente_id,
                    metodo_pago, monto_recibido, cambio, notas)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               RETURNING id""",
            (
                request.user_id, tipo_venta, subtotal, descuento, total, tipo_pago, cliente_id,
                metodo, monto_rec if tipo_pago == "contado" else abono_inicial,
                cambio,
                d.get("notas"),
            ),
        )
        venta_id = cur.fetchone()["id"]

        cuenta_id = None
        if tipo_pago == "credito":
            cur.execute(
                """INSERT INTO cuentas_cobrar
                       (cliente_id, venta_id, origen, descripcion, total,
                        saldo_pendiente, creada_por)
                   VALUES (%s,%s,'venta',%s,%s,%s,%s)
                   RETURNING id""",
                (cliente_id, venta_id, f"Factura #{venta_id}", total, saldo_credito, request.user_id),
            )
            cuenta_id = cur.fetchone()["id"]
            for numero, cuota in enumerate(cuotas, start=1):
                cur.execute(
                    """INSERT INTO cuotas_cartera
                           (cuenta_id, numero, monto, fecha_vencimiento)
                       VALUES (%s,%s,%s,%s::date)""",
                    (cuenta_id, numero, cuota["monto"], cuota["fecha_vencimiento"]),
                )
            if abono_inicial > 0:
                desglose_inicial = {
                    "efectivo": abono_inicial if metodo == "efectivo" else 0,
                    "tarjeta": abono_inicial if metodo == "tarjeta" else 0,
                    "transferencia": abono_inicial if metodo == "transferencia" else 0,
                }
                cur.execute(
                    """INSERT INTO abonos_cartera
                           (cuenta_id, usuario_id, monto, metodo_pago, notas,
                            monto_efectivo, monto_tarjeta, monto_transferencia)
                       VALUES (%s,%s,%s,%s,'Abono inicial de factura',%s,%s,%s)""",
                    (
                        cuenta_id, request.user_id, abono_inicial, metodo,
                        desglose_inicial["efectivo"], desglose_inicial["tarjeta"],
                        desglose_inicial["transferencia"],
                    ),
                )

        # Líneas de detalle + descuento de stock
        for linea in lineas:
            cur.execute(
                """INSERT INTO detalle_ventas
                       (venta_id, producto_id, nombre_snapshot, codigo_snapshot,
                        cantidad, precio_unitario, subtotal)
                   VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                (
                    venta_id,
                    linea["producto_id"],
                    linea["nombre_snapshot"],
                    linea["codigo_snapshot"],
                    linea["cantidad"],
                    linea["precio_unitario"],
                    linea["subtotal"],
                ),
            )
            cur.execute(
                "UPDATE productos SET stock_actual = stock_actual - %s WHERE id = %s",
                (linea["cantidad"], linea["producto_id"]),
            )

    db.commit()
    return jsonify({
        "message":  "Venta registrada",
        "venta_id": venta_id,
        "total":    total,
        "cambio":   cambio,
        "saldo_pendiente": saldo_credito if tipo_pago == "credito" else 0,
        "cuenta_id": cuenta_id,
    }), 201


@pos_bp.route("/venta/<int:venta_id>", methods=["GET"])
@login_required
def detalle_venta(venta_id: int):
    """Devuelve cabecera + líneas — usado también para imprimir el ticket."""
    db = get_db()
    with db.cursor() as cur:
        cur.execute(
            """SELECT v.id, v.tipo_venta, v.subtotal, v.descuento, v.total,
                      v.tipo_pago, v.cliente_id, c.nombre AS cliente_nombre,
                      c.documento AS cliente_documento,
                      v.metodo_pago, v.monto_recibido, v.cambio,
                      COALESCE((SELECT cc.saldo_pendiente
                                  FROM cuentas_cobrar cc
                                 WHERE cc.venta_id = v.id), 0) AS saldo_pendiente,
                      v.notas, v.anulada,
                      to_char(v.fecha AT TIME ZONE 'America/Bogota',
                              'DD/MM/YYYY HH24:MI') AS fecha,
                      u.nombre AS cajero_nombre
               FROM   ventas v
               JOIN   usuarios_cajas u ON u.id = v.usuario_id
               LEFT JOIN clientes c ON c.id = v.cliente_id
               WHERE  v.id = %s""",
            (venta_id,),
        )
        venta = cur.fetchone()
        if not venta:
            return jsonify({"error": "Venta no encontrada"}), 404

        cur.execute(
            """SELECT nombre_snapshot AS nombre,
                      codigo_snapshot AS codigo,
                      cantidad, precio_unitario, descuento_linea, subtotal
               FROM   detalle_ventas
               WHERE  venta_id = %s
               ORDER  BY id""",
            (venta_id,),
        )
        items = cur.fetchall()

    return jsonify({
        "venta": dict(venta),
        "items": [dict(i) for i in items],
    })


@pos_bp.route("/clientes/buscar", methods=["GET"])
@login_required
def buscar_cliente_por_documento():
    documento = request.args.get("documento", "").strip()
    if not documento or len(documento) > 40:
        return jsonify({"error": "Ingresa una cédula o documento válido"}), 400

    db = get_db()
    with db.cursor() as cur:
        cur.execute(
            """SELECT nombre, documento, telefono
                 FROM clientes
                WHERE documento = %s""",
            (documento,),
        )
        cliente = cur.fetchone()
    if not cliente:
        return jsonify({"error": "No se encontró un cliente con ese documento"}), 404
    return jsonify({"cliente": dict(cliente)})


@pos_bp.route("/clientes", methods=["GET"])
@login_required
@admin_required
def listar_clientes():
    db = get_db()
    with db.cursor() as cur:
        cur.execute(
            """SELECT cl.id, cl.nombre, cl.documento, cl.telefono,
                      to_char(cl.creado_en AT TIME ZONE 'America/Bogota',
                              'DD/MM/YYYY') AS creado_en,
                      COUNT(cc.id) AS cuentas,
                      COUNT(cc.id) FILTER (WHERE cc.saldo_pendiente > 0) AS cuentas_pendientes,
                      COALESCE(SUM(cc.saldo_pendiente), 0) AS saldo_pendiente
                 FROM clientes cl
                 LEFT JOIN cuentas_cobrar cc ON cc.cliente_id = cl.id
                GROUP BY cl.id
                ORDER BY cl.nombre, cl.id"""
        )
        clientes = cur.fetchall()
    return jsonify({"clientes": [dict(cliente) for cliente in clientes]})


@pos_bp.route("/clientes", methods=["POST"])
@login_required
@admin_required
def crear_cliente():
    d = request.get_json(silent=True) or {}
    if not isinstance(d, dict):
        return jsonify({"error": "Datos de cliente inválidos"}), 400
    nombre = str(d.get("nombre") or "").strip()
    documento = str(d.get("documento") or "").strip()
    telefono = str(d.get("telefono") or "").strip()
    error = _validar_datos_cliente(nombre, documento, telefono)
    if error:
        return jsonify({"error": error}), 400

    db = get_db()
    try:
        with db.cursor() as cur:
            cur.execute(
                """INSERT INTO clientes (nombre, documento, telefono)
                   VALUES (%s, %s, %s)
                   RETURNING id""",
                (nombre, documento, telefono or None),
            )
            cliente_id = cur.fetchone()["id"]
        db.commit()
    except UniqueViolation:
        db.rollback()
        return jsonify({"error": "Ya existe un cliente con ese documento"}), 409
    return jsonify({"message": "Cliente creado", "cliente_id": cliente_id}), 201


@pos_bp.route("/clientes/<int:cliente_id>", methods=["PUT"])
@login_required
@admin_required
def actualizar_cliente(cliente_id: int):
    d = request.get_json(silent=True) or {}
    if not isinstance(d, dict):
        return jsonify({"error": "Datos de cliente inválidos"}), 400
    nombre = str(d.get("nombre") or "").strip()
    documento = str(d.get("documento") or "").strip()
    telefono = str(d.get("telefono") or "").strip()
    error = _validar_datos_cliente(nombre, documento, telefono)
    if error:
        return jsonify({"error": error}), 400

    db = get_db()
    try:
        with db.cursor() as cur:
            cur.execute(
                """UPDATE clientes
                   SET nombre = %s, documento = %s, telefono = %s
                   WHERE id = %s
                   RETURNING id""",
                (nombre, documento, telefono or None, cliente_id),
            )
            cliente = cur.fetchone()
        if not cliente:
            db.rollback()
            return jsonify({"error": "Cliente no encontrado"}), 404
        db.commit()
    except UniqueViolation:
        db.rollback()
        return jsonify({"error": "Ya existe un cliente con ese documento"}), 409
    return jsonify({"message": "Cliente actualizado", "cliente_id": cliente_id})


def _validar_datos_cliente(nombre: str, documento: str, telefono: str) -> str | None:
    if not nombre or not documento:
        return "El nombre y documento del cliente son obligatorios"
    if len(nombre) > 150 or len(documento) > 40 or len(telefono) > 30:
        return "El nombre, documento o teléfono excede el máximo permitido"
    return None


@pos_bp.route("/cartera", methods=["GET"])
@login_required
@admin_required
def listar_cartera():
    db = get_db()
    with db.cursor() as cur:
        cur.execute(
            """SELECT c.id, c.cliente_id, c.origen, c.venta_id, c.descripcion, c.total,
                      c.saldo_pendiente, c.fecha,
                      cl.nombre AS cliente_nombre, cl.documento AS cliente_documento,
                      cl.telefono AS cliente_telefono,
                      (SELECT to_char(MIN(q.fecha_vencimiento), 'YYYY-MM-DD')
                         FROM cuotas_cartera q
                        WHERE q.cuenta_id = c.id AND q.abonado < q.monto) AS proximo_vencimiento,
                      COALESCE((SELECT json_agg(json_build_object(
                                  'id', a.id,
                                  'monto', a.monto,
                                  'metodo_pago', a.metodo_pago,
                                  'monto_efectivo', a.monto_efectivo,
                                  'monto_tarjeta', a.monto_tarjeta,
                                  'monto_transferencia', a.monto_transferencia,
                                  'usuario', u.nombre,
                                  'revertido', r.id IS NOT NULL,
                                  'motivo_reversion', r.motivo,
                                  'reversion_fecha', to_char(r.fecha AT TIME ZONE 'America/Bogota',
                                                             'DD/MM/YYYY HH24:MI'),
                                  'reversion_usuario', ru.nombre,
                                  'fecha', to_char(a.fecha AT TIME ZONE 'America/Bogota',
                                                   'DD/MM/YYYY HH24:MI')) ORDER BY a.fecha, a.id)
                                  FROM abonos_cartera a
                                  JOIN usuarios_cajas u ON u.id = a.usuario_id
                                  LEFT JOIN reversiones_abonos r ON r.abono_id = a.id
                                  LEFT JOIN usuarios_cajas ru ON ru.id = r.usuario_id
                                  WHERE a.cuenta_id = c.id), '[]'::json) AS abonos,
                      COALESCE((SELECT json_agg(json_build_object(
                                  'id', s.id,
                                  'resultado', s.resultado,
                                  'canal', s.canal,
                                  'notas', s.notas,
                                  'proxima_fecha', to_char(s.proxima_fecha, 'YYYY-MM-DD'),
                                  'telefono', s.telefono,
                                  'usuario', u.nombre,
                                  'fecha', to_char(s.fecha AT TIME ZONE 'America/Bogota',
                                                   'DD/MM/YYYY HH24:MI')) ORDER BY s.fecha DESC, s.id DESC)
                                  FROM seguimientos_cartera s
                                  JOIN usuarios_cajas u ON u.id = s.usuario_id
                                  WHERE s.cuenta_id = c.id), '[]'::json) AS seguimientos,
                      COALESCE((SELECT json_agg(json_build_object(
                                  'id', q.id,
                                  'numero', q.numero,
                                  'monto', q.monto,
                                  'abonado', q.abonado,
                                  'vencimiento', to_char(q.fecha_vencimiento, 'DD/MM/YYYY'),
                                  'fecha_iso', to_char(q.fecha_vencimiento, 'YYYY-MM-DD'))
                                  ORDER BY q.numero)
                                  FROM cuotas_cartera q WHERE q.cuenta_id = c.id), '[]'::json) AS cuotas
               FROM cuentas_cobrar c
               JOIN clientes cl ON cl.id = c.cliente_id
               ORDER BY (c.saldo_pendiente = 0), proximo_vencimiento NULLS FIRST, c.fecha DESC, c.id DESC"""
        )
        cuentas = cur.fetchall()
    return jsonify({"cuentas": [dict(c) for c in cuentas]})


@pos_bp.route("/cartera/plantilla", methods=["GET"])
@login_required
@admin_required
def descargar_plantilla_cartera():
    salida = io.StringIO()
    csv.writer(salida, delimiter=";").writerow(
        ["nombre", "documento", "saldo_pendiente", "fecha_vencimiento", "descripcion"]
    )
    return Response(
        "\ufeff" + salida.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=plantilla_cartera.csv"},
    )


@pos_bp.route("/cartera/importar", methods=["POST"])
@login_required
@admin_required
def importar_cartera():
    archivo = request.files.get("archivo")
    if not archivo or not archivo.filename:
        return jsonify({"error": "Selecciona un archivo CSV o Excel"}), 400
    nombre_archivo = archivo.filename.replace("\\", "/").rsplit("/", 1)[-1][:255]
    extension = nombre_archivo.rsplit(".", 1)[-1].lower() if "." in nombre_archivo else ""
    if extension not in ("csv", "xlsx"):
        return jsonify({"error": "El archivo debe ser CSV o Excel (.xlsx)"}), 400

    contenido = archivo.read(10 * 1024 * 1024 + 1)
    if len(contenido) > 10 * 1024 * 1024:
        return jsonify({"error": "El archivo supera el límite de 10 MB"}), 400
    if not contenido:
        return jsonify({"error": "El archivo está vacío"}), 400

    try:
        filas = _leer_filas_cartera(contenido, extension)
    except (UnicodeDecodeError, csv.Error, ValueError, BadZipFile, InvalidFileException):
        return jsonify({"error": "No se pudo leer el archivo. Revisa que sea CSV o Excel válido"}), 400
    if len(filas) < 2:
        return jsonify({"error": "El archivo debe tener una fila de encabezados y al menos un registro"}), 400
    if len(filas) > 5001:
        return jsonify({"error": "El archivo supera el máximo de 5.000 registros"}), 400

    encabezados = [_normalizar_encabezado(valor) for valor in filas[0]]
    columnas = _mapear_columnas_cartera(encabezados)
    requeridas = {"nombre", "documento", "saldo"}
    faltantes = requeridas - columnas.keys()
    if faltantes:
        return jsonify({
            "error": "Faltan columnas requeridas: nombre, documento y saldo_pendiente",
            "faltantes": sorted(faltantes),
        }), 400

    vencimiento_defecto = date.today() + timedelta(days=30)
    registros = []
    errores = []
    vencimientos_defecto = 0
    for numero_fila, fila in enumerate(filas[1:], start=2):
        if not any(valor is not None and str(valor).strip() for valor in fila):
            continue
        try:
            nombre = str(_valor_columna(fila, columnas["nombre"]) or "").strip()
            documento = _normalizar_documento(_valor_columna(fila, columnas["documento"]))
            saldo = _parsear_saldo_cartera(_valor_columna(fila, columnas["saldo"]))
            descripcion = str(_valor_columna(fila, columnas.get("descripcion")) or "Saldo inicial importado").strip()
            fecha_raw = _valor_columna(fila, columnas.get("vencimiento"))
            vencimiento = _parsear_fecha_cartera(fecha_raw) if fecha_raw not in (None, "") else vencimiento_defecto
            if fecha_raw in (None, ""):
                vencimientos_defecto += 1
            if not nombre or len(nombre) > 150:
                raise ValueError("Nombre requerido (máximo 150 caracteres)")
            if not documento or len(documento) > 40:
                raise ValueError("Documento requerido (máximo 40 caracteres)")
            if not math.isfinite(saldo) or saldo <= 0:
                raise ValueError("El saldo debe ser un monto mayor que cero")
            registros.append({
                "nombre": nombre,
                "documento": documento,
                "saldo": saldo,
                "descripcion": descripcion[:500],
                "vencimiento": vencimiento,
            })
        except (TypeError, ValueError) as error:
            if len(errores) < 20:
                errores.append({"fila": numero_fila, "error": str(error)})

    if errores:
        return jsonify({
            "error": f"Se encontraron errores; no se importó ninguna fila ({len(errores)} mostrados)",
            "errores": errores,
        }), 400
    if not registros:
        return jsonify({"error": "No hay filas con datos para importar"}), 400

    hash_archivo = hashlib.sha256(contenido).hexdigest()
    db = get_db()
    with db.cursor() as cur:
        cur.execute(
            """INSERT INTO importes_cartera
                   (hash_archivo, nombre_archivo, cuentas_importadas, creado_por)
               VALUES (%s,%s,%s,%s)
               ON CONFLICT (hash_archivo) DO NOTHING
               RETURNING id""",
            (hash_archivo, nombre_archivo, len(registros), request.user_id),
        )
        importacion = cur.fetchone()
        if not importacion:
            return jsonify({"error": "Este mismo archivo ya fue importado"}), 409

        for registro in registros:
            cliente_id = _resolver_cliente(cur, registro)
            cur.execute(
                """INSERT INTO cuentas_cobrar
                       (cliente_id, origen, descripcion, total, saldo_pendiente, creada_por)
                   VALUES (%s,'cartera_anterior',%s,%s,%s,%s)
                   RETURNING id""",
                (
                    cliente_id, registro["descripcion"], registro["saldo"],
                    registro["saldo"], request.user_id,
                ),
            )
            cuenta_id = cur.fetchone()["id"]
            cur.execute(
                """INSERT INTO cuotas_cartera
                       (cuenta_id, numero, monto, fecha_vencimiento)
                   VALUES (%s,1,%s,%s)""",
                (cuenta_id, registro["saldo"], registro["vencimiento"]),
            )
    db.commit()
    return jsonify({
        "message": f"{len(registros)} saldo(s) importado(s)",
        "importados": len(registros),
        "vencimientos_asignados": vencimientos_defecto,
    }), 201


@pos_bp.route("/cartera/anterior", methods=["POST"])
@login_required
@admin_required
def crear_cartera_anterior():
    d = request.get_json(silent=True) or {}
    if not isinstance(d, dict):
        return jsonify({"error": "Datos de cartera inválidos"}), 400
    cliente = d.get("cliente") or {}
    if not isinstance(cliente, dict):
        return jsonify({"error": "Datos de cliente inválidos"}), 400
    nombre = str(cliente.get("nombre") or "").strip()
    documento = str(cliente.get("documento") or "").strip()
    descripcion = str(d.get("descripcion") or "Saldo de cartera anterior").strip()
    fecha_vencimiento = str(d.get("fecha_vencimiento", "")).strip()
    try:
        saldo = round(float(d.get("saldo", 0)), 2)
        vencimiento = date.fromisoformat(fecha_vencimiento)
    except (TypeError, ValueError):
        return jsonify({"error": "Saldo o fecha de vencimiento inválidos"}), 400
    if not nombre or not documento:
        return jsonify({"error": "El nombre y documento del cliente son obligatorios"}), 400
    if len(nombre) > 150 or len(documento) > 40:
        return jsonify({"error": "El nombre o documento del cliente excede el máximo permitido"}), 400
    if not math.isfinite(saldo):
        return jsonify({"error": "El saldo debe ser un monto válido"}), 400
    if saldo <= 0:
        return jsonify({"error": "El saldo debe ser mayor que cero"}), 400
    db = get_db()
    with db.cursor() as cur:
        cliente_id = _resolver_cliente(cur, cliente)
        cur.execute(
            """INSERT INTO cuentas_cobrar
                   (cliente_id, origen, descripcion, total, saldo_pendiente, creada_por)
               VALUES (%s, 'cartera_anterior', %s, %s, %s, %s)
               RETURNING id""",
            (cliente_id, descripcion or "Saldo de cartera anterior", saldo, saldo, request.user_id),
        )
        cuenta_id = cur.fetchone()["id"]
        cur.execute(
            """INSERT INTO cuotas_cartera
                   (cuenta_id, numero, monto, fecha_vencimiento)
               VALUES (%s, 1, %s, %s)""",
            (cuenta_id, saldo, vencimiento),
        )
    db.commit()
    return jsonify({"message": "Saldo anterior registrado", "cuenta_id": cuenta_id}), 201


@pos_bp.route("/cartera/<int:cuenta_id>/abonos", methods=["POST"])
@login_required
@admin_required
def registrar_abono(cuenta_id: int):
    d = request.get_json(silent=True) or {}
    if not isinstance(d, dict):
        return jsonify({"error": "Datos de abono inválidos"}), 400
    try:
        monto = round(float(d.get("monto", 0)), 2)
    except (TypeError, ValueError):
        return jsonify({"error": "Monto de abono inválido"}), 400
    if not math.isfinite(monto):
        return jsonify({"error": "Monto de abono inválido"}), 400
    metodo = d.get("metodo_pago", "efectivo")
    if monto <= 0:
        return jsonify({"error": "El abono debe ser mayor que cero"}), 400
    if metodo not in ("efectivo", "tarjeta", "transferencia", "mixto"):
        return jsonify({"error": "Método de pago inválido"}), 400
    partes = {"efectivo": 0.0, "tarjeta": 0.0, "transferencia": 0.0}
    if metodo == "mixto":
        desglose = d.get("desglose")
        if not isinstance(desglose, dict):
            return jsonify({"error": "Indica el desglose del abono mixto"}), 400
        try:
            for medio in partes:
                valor = desglose.get(medio, 0)
                if isinstance(valor, bool):
                    raise ValueError
                partes[medio] = round(float(valor), 2)
        except (TypeError, ValueError):
            return jsonify({"error": "El desglose del abono mixto es inválido"}), 400
        if any(not math.isfinite(valor) or valor < 0 for valor in partes.values()):
            return jsonify({"error": "Los montos del desglose deben ser positivos o cero"}), 400
        if round(sum(partes.values()), 2) != monto:
            return jsonify({"error": "El desglose debe sumar exactamente el monto del abono"}), 400
    else:
        partes[metodo] = monto

    db = get_db()
    with db.cursor() as cur:
        cur.execute(
            """SELECT saldo_pendiente FROM cuentas_cobrar
               WHERE id = %s FOR UPDATE""",
            (cuenta_id,),
        )
        cuenta = cur.fetchone()
        if not cuenta:
            return jsonify({"error": "Cuenta por cobrar no encontrada"}), 404
        saldo = float(cuenta["saldo_pendiente"])
        if monto > saldo:
            return jsonify({"error": f"El abono no puede superar el saldo pendiente de {saldo:.2f}"}), 400

        cur.execute(
            """INSERT INTO abonos_cartera
                   (cuenta_id, usuario_id, monto, metodo_pago, notas,
                    monto_efectivo, monto_tarjeta, monto_transferencia)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
               RETURNING id""",
            (
                cuenta_id, request.user_id, monto, metodo, d.get("notas"),
                partes["efectivo"], partes["tarjeta"], partes["transferencia"],
            ),
        )
        abono_id = cur.fetchone()["id"]
        restante = monto
        cur.execute(
            """SELECT id, monto, abonado FROM cuotas_cartera
               WHERE cuenta_id = %s AND abonado < monto
               ORDER BY fecha_vencimiento, numero
               FOR UPDATE""",
            (cuenta_id,),
        )
        for cuota in cur.fetchall():
            disponible = float(cuota["monto"]) - float(cuota["abonado"])
            aplicar = min(restante, disponible)
            cur.execute(
                "UPDATE cuotas_cartera SET abonado = abonado + %s WHERE id = %s",
                (aplicar, cuota["id"]),
            )
            cur.execute(
                """INSERT INTO abonos_cuotas (abono_id, cuota_id, monto)
                   VALUES (%s, %s, %s)""",
                (abono_id, cuota["id"], aplicar),
            )
            restante = round(restante - aplicar, 2)
            if restante <= 0:
                break

        if restante > 0:
            db.rollback()
            return jsonify({"error": "El plan de cuotas no cubre el saldo pendiente"}), 409

        saldo_nuevo = round(saldo - monto, 2)
        cur.execute(
            "UPDATE cuentas_cobrar SET saldo_pendiente = %s WHERE id = %s",
            (saldo_nuevo, cuenta_id),
        )
    db.commit()
    return jsonify({
        "message": "Abono registrado",
        "cuenta_id": cuenta_id,
        "abono_id": abono_id,
        "saldo_pendiente": saldo_nuevo,
    })


@pos_bp.route("/cartera/<int:cuenta_id>/abonos/<int:abono_id>/reversar", methods=["POST"])
@login_required
@admin_required
def reversar_abono_cartera(cuenta_id: int, abono_id: int):
    d = request.get_json(silent=True) or {}
    if not isinstance(d, dict):
        return jsonify({"error": "Datos de reverso inválidos"}), 400
    motivo = str(d.get("motivo") or "").strip()
    if len(motivo) < 5 or len(motivo) > 500:
        return jsonify({"error": "El motivo debe tener entre 5 y 500 caracteres"}), 400

    db = get_db()
    with db.cursor() as cur:
        cur.execute(
            """SELECT saldo_pendiente, total FROM cuentas_cobrar
               WHERE id = %s FOR UPDATE""",
            (cuenta_id,),
        )
        cuenta = cur.fetchone()
        if not cuenta:
            return jsonify({"error": "Cuenta por cobrar no encontrada"}), 404

        cur.execute(
            """SELECT id, monto, notas FROM abonos_cartera
               WHERE id = %s AND cuenta_id = %s FOR UPDATE""",
            (abono_id, cuenta_id),
        )
        abono = cur.fetchone()
        if not abono:
            return jsonify({"error": "Abono no encontrado"}), 404

        cur.execute(
            "SELECT 1 FROM reversiones_abonos WHERE abono_id = %s",
            (abono_id,),
        )
        if cur.fetchone():
            return jsonify({"error": "Este abono ya fue reversado"}), 409

        cur.execute(
            """SELECT ac.cuota_id, ac.monto, q.abonado
                 FROM abonos_cuotas ac
                 JOIN cuotas_cartera q ON q.id = ac.cuota_id
                WHERE ac.abono_id = %s AND q.cuenta_id = %s
                FOR UPDATE OF q""",
            (abono_id, cuenta_id),
        )
        asignaciones = cur.fetchall()
        monto_abono = round(float(abono["monto"]), 2)
        saldo_nuevo = round(float(cuenta["saldo_pendiente"]) + monto_abono, 2)
        if saldo_nuevo > round(float(cuenta["total"]), 2):
            return jsonify({"error": "El reverso superaría el saldo total de la cuenta"}), 409

        es_abono_inicial = abono["notas"] == "Abono inicial de factura"
        if es_abono_inicial and asignaciones:
            return jsonify({"error": "No se puede reversar: el abono inicial tiene asignaciones incompatibles"}), 409
        asignado = round(sum(float(item["monto"]) for item in asignaciones), 2)
        if not es_abono_inicial and abs(asignado - monto_abono) >= 0.01:
            return jsonify({"error": "No se puede reversar: faltan asignaciones de cuotas para este abono"}), 409

        for item in asignaciones:
            if round(float(item["abonado"]), 2) < round(float(item["monto"]), 2):
                return jsonify({"error": "No se puede reversar porque el plan de cuotas fue modificado"}), 409

        for item in asignaciones:
            monto_cuota = round(float(item["monto"]), 2)
            cur.execute(
                """UPDATE cuotas_cartera
                   SET abonado = abonado - %s
                   WHERE id = %s AND cuenta_id = %s""",
                (monto_cuota, item["cuota_id"], cuenta_id),
            )

        if es_abono_inicial:
            cur.execute(
                """SELECT COALESCE(MAX(numero), 0) + 1 AS numero,
                          MAX(fecha_vencimiento) AS ultimo_vencimiento
                   FROM cuotas_cartera WHERE cuenta_id = %s""",
                (cuenta_id,),
            )
            plan = cur.fetchone()
            vencimiento = (plan["ultimo_vencimiento"] or date.today()) + timedelta(days=30)
            cur.execute(
                """INSERT INTO cuotas_cartera
                       (cuenta_id, numero, monto, fecha_vencimiento)
                   VALUES (%s, %s, %s, %s)""",
                (cuenta_id, plan["numero"], monto_abono, vencimiento),
            )
        cur.execute(
            """INSERT INTO reversiones_abonos (abono_id, usuario_id, motivo)
               VALUES (%s, %s, %s)""",
            (abono_id, request.user_id, motivo),
        )
        cur.execute(
            "UPDATE cuentas_cobrar SET saldo_pendiente = %s WHERE id = %s",
            (saldo_nuevo, cuenta_id),
        )
    db.commit()
    return jsonify({
        "message": "Abono reversado; el registro original se conservó",
        "cuenta_id": cuenta_id,
        "abono_id": abono_id,
        "saldo_pendiente": saldo_nuevo,
    })


@pos_bp.route("/cartera/<int:cuenta_id>/seguimientos", methods=["POST"])
@login_required
@admin_required
def registrar_seguimiento_cartera(cuenta_id: int):
    d = request.get_json(silent=True) or {}
    if not isinstance(d, dict):
        return jsonify({"error": "Datos de seguimiento inválidos"}), 400

    resultados = ("contactado", "promesa_pago", "sin_compromiso", "no_responde", "numero_incorrecto")
    canales = ("llamada", "whatsapp", "presencial", "otro")
    resultado = d.get("resultado")
    canal = d.get("canal")
    if resultado not in resultados or canal not in canales:
        return jsonify({"error": "Selecciona un resultado y canal de contacto válidos"}), 400

    notas = str(d.get("notas") or "").strip()
    telefono = str(d.get("telefono") or "").strip()
    fecha_texto = str(d.get("proxima_fecha") or "").strip()
    if len(notas) > 1500 or len(telefono) > 30:
        return jsonify({"error": "Las notas o el teléfono exceden el máximo permitido"}), 400
    try:
        proxima_fecha = date.fromisoformat(fecha_texto) if fecha_texto else None
    except ValueError:
        return jsonify({"error": "La próxima fecha no es válida"}), 400
    if fecha_texto and proxima_fecha.isoformat() != fecha_texto:
        return jsonify({"error": "La próxima fecha no es válida"}), 400

    db = get_db()
    with db.cursor() as cur:
        cur.execute(
            "SELECT cliente_id FROM cuentas_cobrar WHERE id = %s FOR UPDATE",
            (cuenta_id,),
        )
        cuenta = cur.fetchone()
        if not cuenta:
            return jsonify({"error": "Cuenta por cobrar no encontrada"}), 404
        if telefono:
            cur.execute(
                "UPDATE clientes SET telefono = %s WHERE id = %s",
                (telefono, cuenta["cliente_id"]),
            )
        cur.execute(
            """INSERT INTO seguimientos_cartera
                   (cuenta_id, usuario_id, resultado, canal, notas, proxima_fecha, telefono)
               VALUES (%s, %s, %s, %s, %s, %s, %s)
               RETURNING id""",
            (
                cuenta_id, request.user_id, resultado, canal,
                notas or None, proxima_fecha, telefono or None,
            ),
        )
        seguimiento_id = cur.fetchone()["id"]
    db.commit()
    return jsonify({
        "message": "Seguimiento registrado",
        "cuenta_id": cuenta_id,
        "seguimiento_id": seguimiento_id,
    }), 201


@pos_bp.route("/cartera/<int:cuenta_id>/cuotas", methods=["PUT"])
@login_required
@admin_required
def actualizar_cuotas_cartera(cuenta_id: int):
    d = request.get_json(silent=True) or {}
    if not isinstance(d, dict) or not isinstance(d.get("cuotas"), list) or not d["cuotas"]:
        return jsonify({"error": "Debes enviar al menos una cuota"}), 400

    solicitadas = []
    try:
        for cuota in d["cuotas"]:
            if not isinstance(cuota, dict):
                raise ValueError("Datos de cuota inválidos")
            cuota_id = int(cuota["id"]) if cuota.get("id") not in (None, "") else None
            monto = round(float(cuota.get("monto", 0)), 2)
            vencimiento = _parsear_fecha_cartera(cuota.get("fecha_vencimiento"))
            if not math.isfinite(monto) or monto <= 0:
                raise ValueError("Cada cuota debe tener un monto mayor que cero")
            solicitadas.append({
                "id": cuota_id,
                "monto": monto,
                "vencimiento": vencimiento,
            })
    except (KeyError, TypeError, ValueError) as error:
        return jsonify({"error": str(error) or "Datos de cuota inválidos"}), 400

    ids = [cuota["id"] for cuota in solicitadas if cuota["id"] is not None]
    if len(ids) != len(set(ids)):
        return jsonify({"error": "No se puede repetir una cuota"}), 400

    db = get_db()
    with db.cursor() as cur:
        cur.execute(
            "SELECT saldo_pendiente FROM cuentas_cobrar WHERE id = %s FOR UPDATE",
            (cuenta_id,),
        )
        cuenta = cur.fetchone()
        if not cuenta:
            return jsonify({"error": "Cuenta por cobrar no encontrada"}), 404
        saldo = round(float(cuenta["saldo_pendiente"]), 2)
        if saldo <= 0:
            return jsonify({"error": "No se pueden editar las cuotas de una cuenta pagada"}), 409

        cur.execute(
            """SELECT id, monto, abonado FROM cuotas_cartera
               WHERE cuenta_id = %s FOR UPDATE""",
            (cuenta_id,),
        )
        actuales = {cuota["id"]: cuota for cuota in cur.fetchall()}
        if any(cuota_id not in actuales for cuota_id in ids):
            return jsonify({"error": "Una cuota no pertenece a esta cuenta"}), 400

        por_id = {cuota["id"]: cuota for cuota in solicitadas if cuota["id"] is not None}
        if any(float(cuota["abonado"]) > 0 and cuota_id not in por_id for cuota_id, cuota in actuales.items()):
            return jsonify({"error": "No se pueden quitar cuotas que ya tienen abonos"}), 400

        saldo_programado = 0.0
        for cuota in solicitadas:
            abonado = float(actuales[cuota["id"]]["abonado"]) if cuota["id"] is not None else 0.0
            if cuota["monto"] < abonado:
                return jsonify({"error": "El monto de una cuota no puede ser menor a lo ya abonado"}), 400
            saldo_programado += cuota["monto"] - abonado
        if round(saldo_programado, 2) != saldo:
            return jsonify({"error": f"Las cuotas deben sumar el saldo pendiente de {saldo:.2f}"}), 400

        ids_conservados = set(ids)
        for cuota in solicitadas:
            if cuota["id"] is None:
                continue
            cur.execute(
                """UPDATE cuotas_cartera
                   SET monto = %s, fecha_vencimiento = %s
                   WHERE id = %s AND cuenta_id = %s""",
                (cuota["monto"], cuota["vencimiento"], cuota["id"], cuenta_id),
            )
        for cuota_id, cuota in actuales.items():
            if cuota_id not in ids_conservados:
                cur.execute("DELETE FROM cuotas_cartera WHERE id = %s", (cuota_id,))

        numero = max((cuota["numero"] for cuota in actuales.values()), default=0) + 1
        for cuota in solicitadas:
            if cuota["id"] is None:
                cur.execute(
                    """INSERT INTO cuotas_cartera
                           (cuenta_id, numero, monto, fecha_vencimiento)
                       VALUES (%s,%s,%s,%s)""",
                    (cuenta_id, numero, cuota["monto"], cuota["vencimiento"]),
                )
                numero += 1

    db.commit()
    return jsonify({"message": "Plan de cuotas actualizado", "cuenta_id": cuenta_id})


@pos_bp.route("/cartera/<int:cuenta_id>/abonos/<int:abono_id>", methods=["GET"])
@login_required
@admin_required
def detalle_abono_cartera(cuenta_id: int, abono_id: int):
    db = get_db()
    with db.cursor() as cur:
        cur.execute(
            """SELECT a.id AS abono_id, a.monto, a.metodo_pago, a.notas,
                      a.monto_efectivo, a.monto_tarjeta, a.monto_transferencia,
                      to_char(a.fecha AT TIME ZONE 'America/Bogota',
                              'DD/MM/YYYY HH24:MI') AS fecha,
                      c.id AS cuenta_id, c.origen, c.venta_id, c.descripcion,
                      c.total AS total_cuenta,
                      cl.nombre AS cliente_nombre, cl.documento AS cliente_documento,
                      u.nombre AS cajero,
                      r.motivo AS motivo_reversion,
                      to_char(r.fecha AT TIME ZONE 'America/Bogota',
                              'DD/MM/YYYY HH24:MI') AS fecha_reversion,
                      ru.nombre AS usuario_reversion,
                      (r.id IS NOT NULL) AS revertido,
                      COALESCE((SELECT SUM(a2.monto)
                                  FROM abonos_cartera a2
                                 WHERE a2.cuenta_id = a.cuenta_id
                                   AND a2.id <= a.id
                                   AND NOT EXISTS (
                                       SELECT 1 FROM reversiones_abonos r2
                                       WHERE r2.abono_id = a2.id
                                   )), 0) AS abonado_acumulado
               FROM abonos_cartera a
               JOIN cuentas_cobrar c ON c.id = a.cuenta_id
               JOIN clientes cl ON cl.id = c.cliente_id
               JOIN usuarios_cajas u ON u.id = a.usuario_id
               LEFT JOIN reversiones_abonos r ON r.abono_id = a.id
               LEFT JOIN usuarios_cajas ru ON ru.id = r.usuario_id
               WHERE a.cuenta_id = %s AND a.id = %s""",
            (cuenta_id, abono_id),
        )
        abono = cur.fetchone()
    if not abono:
        return jsonify({"error": "Abono no encontrado"}), 404

    datos = dict(abono)
    datos["saldo_despues"] = round(float(datos["total_cuenta"]) - float(datos["abonado_acumulado"]), 2)
    datos["saldo_antes"] = round(datos["saldo_despues"] + float(datos["monto"]), 2)
    return jsonify({"abono": datos})


@pos_bp.route("/venta/<int:venta_id>/anular", methods=["PUT"])
@login_required
@admin_required
def anular_venta(venta_id: int):
    """Anula la venta y revierte el stock."""
    db = get_db()
    with db.cursor() as cur:
        cur.execute(
            "SELECT id, anulada FROM ventas WHERE id = %s FOR UPDATE", (venta_id,)
        )
        venta = cur.fetchone()
        if not venta:
            return jsonify({"error": "Venta no encontrada"}), 404
        if venta["anulada"]:
            return jsonify({"error": "La venta ya está anulada"}), 409

        cur.execute(
            "SELECT id FROM cuentas_cobrar WHERE venta_id = %s FOR UPDATE",
            (venta_id,),
        )
        cuenta = cur.fetchone()
        if cuenta:
            cur.execute(
                "SELECT EXISTS(SELECT 1 FROM abonos_cartera WHERE cuenta_id = %s) AS tiene_abonos",
                (cuenta["id"],),
            )
            if cur.fetchone()["tiene_abonos"]:
                return jsonify({"error": "No se puede anular esta factura porque ya tiene abonos registrados"}), 409
            cur.execute("DELETE FROM cuentas_cobrar WHERE id = %s", (cuenta["id"],))

        # Revertir stock
        cur.execute(
            """SELECT producto_id, cantidad FROM detalle_ventas WHERE venta_id = %s""",
            (venta_id,),
        )
        for linea in cur.fetchall():
            cur.execute(
                "UPDATE productos SET stock_actual = stock_actual + %s WHERE id = %s",
                (linea["cantidad"], linea["producto_id"]),
            )

        cur.execute(
            "UPDATE ventas SET anulada = TRUE WHERE id = %s", (venta_id,)
        )
    db.commit()
    return jsonify({"message": f"Venta #{venta_id} anulada y stock revertido"})


@pos_bp.route("/ventas/hoy", methods=["GET"])
@login_required
def ventas_hoy():
    """Resumen del día para el dashboard del backoffice."""
    db = get_db()
    with db.cursor() as cur:
        cur.execute(
            """SELECT
                COUNT(*)                                                                      AS total_ventas,
                COALESCE(SUM(CASE WHEN tipo_pago = 'contado' THEN total ELSE 0 END), 0)
                  + COALESCE((SELECT SUM(a.monto) FROM abonos_cartera a
                              WHERE a.fecha::date = (NOW() AT TIME ZONE 'America/Bogota')::date), 0)
                                                                                              AS total_general,
                COALESCE(SUM(CASE WHEN tipo_pago = 'contado' AND metodo_pago = 'efectivo' THEN total ELSE 0 END), 0)
                  + COALESCE((SELECT SUM(a.monto) FROM abonos_cartera a
                              WHERE a.metodo_pago = 'efectivo'
                                AND a.fecha::date = (NOW() AT TIME ZONE 'America/Bogota')::date), 0) AS efectivo,
                COALESCE(SUM(CASE WHEN tipo_pago = 'contado' AND metodo_pago = 'tarjeta' THEN total ELSE 0 END), 0)
                  + COALESCE((SELECT SUM(a.monto) FROM abonos_cartera a
                              WHERE a.metodo_pago = 'tarjeta'
                                AND a.fecha::date = (NOW() AT TIME ZONE 'America/Bogota')::date), 0) AS tarjeta,
                COALESCE(SUM(CASE WHEN tipo_pago = 'contado' AND metodo_pago = 'transferencia' THEN total ELSE 0 END), 0)
                  + COALESCE((SELECT SUM(a.monto) FROM abonos_cartera a
                              WHERE a.metodo_pago = 'transferencia'
                                AND a.fecha::date = (NOW() AT TIME ZONE 'America/Bogota')::date), 0) AS transferencia,
                COALESCE(SUM(CASE WHEN tipo_venta  = 'detal'         THEN total ELSE 0 END), 0) AS total_detal,
                COALESCE(SUM(CASE WHEN tipo_venta  = 'mayoreo'       THEN total ELSE 0 END), 0) AS total_mayoreo
               FROM ventas
               WHERE fecha::date = (NOW() AT TIME ZONE 'America/Bogota')::date
                 AND anulada = FALSE"""
        )
        resumen = cur.fetchone()

        cur.execute(
            """SELECT v.id, v.tipo_venta, v.tipo_pago, v.total, v.metodo_pago,
                      to_char(v.fecha AT TIME ZONE 'America/Bogota', 'HH24:MI') AS hora,
                      u.nombre AS cajero
               FROM   ventas v
               JOIN   usuarios_cajas u ON u.id = v.usuario_id
               WHERE  v.fecha::date = (NOW() AT TIME ZONE 'America/Bogota')::date
                 AND  v.anulada = FALSE
               ORDER  BY v.id DESC
               LIMIT  20"""
        )
        ultimas = cur.fetchall()

        # Productos más vendidos hoy
        cur.execute(
            """SELECT dv.nombre_snapshot AS nombre,
                      SUM(dv.cantidad)   AS unidades,
                      SUM(dv.subtotal)   AS total
               FROM   detalle_ventas dv
               JOIN   ventas v ON v.id = dv.venta_id
               WHERE  v.fecha::date = (NOW() AT TIME ZONE 'America/Bogota')::date
                 AND  v.anulada = FALSE
               GROUP  BY dv.nombre_snapshot
               ORDER  BY unidades DESC
               LIMIT  5"""
        )
        top_productos = cur.fetchall()

    return jsonify({
        "resumen":       dict(resumen),
        "ultimas":       [dict(u) for u in ultimas],
        "top_productos": [dict(p) for p in top_productos],
    })


@pos_bp.route("/ventas/historial", methods=["GET"])
@login_required
@admin_required
def ventas_historial():
    """
    Historial paginado de ventas para el backoffice.
    Parámetros opcionales:
      ?desde=YYYY-MM-DD   fecha inicio (default: hoy)
      ?hasta=YYYY-MM-DD   fecha fin    (default: hoy)
      ?page=1             página
      ?per_page=50        resultados por página
    """
    desde    = request.args.get("desde")
    hasta    = request.args.get("hasta")
    page     = max(1, int(request.args.get("page", 1)))
    per_page = min(200, int(request.args.get("per_page", 50)))
    offset   = (page - 1) * per_page

    db = get_db()
    with db.cursor() as cur:
        # Filtros de fecha
        conds  = ["v.anulada = FALSE"]
        params = []
        if desde:
            conds.append("v.fecha::date >= %s")
            params.append(desde)
        if hasta:
            conds.append("v.fecha::date <= %s")
            params.append(hasta)
        if not desde and not hasta:
            conds.append("v.fecha::date = (NOW() AT TIME ZONE 'America/Bogota')::date")

        where = " AND ".join(conds)

        # Totales del rango
        cur.execute(
            f"""SELECT
                COUNT(*)                                                                        AS total_ventas,
                COALESCE(SUM(total), 0)                                                         AS total_general,
                COALESCE(SUM(CASE WHEN metodo_pago='efectivo'      THEN total ELSE 0 END), 0)   AS efectivo,
                COALESCE(SUM(CASE WHEN metodo_pago='tarjeta'       THEN total ELSE 0 END), 0)   AS tarjeta,
                COALESCE(SUM(CASE WHEN metodo_pago='transferencia' THEN total ELSE 0 END), 0)   AS transferencia,
                COALESCE(SUM(CASE WHEN tipo_venta='detal'          THEN total ELSE 0 END), 0)   AS total_detal,
                COALESCE(SUM(CASE WHEN tipo_venta='mayoreo'        THEN total ELSE 0 END), 0)   AS total_mayoreo
               FROM ventas v WHERE {where}""",
            params,
        )
        resumen = cur.fetchone()

        # Registros paginados
        cur.execute(
            f"""SELECT v.id,
                       to_char(v.fecha AT TIME ZONE 'America/Bogota', 'DD/MM/YYYY') AS fecha,
                       to_char(v.fecha AT TIME ZONE 'America/Bogota', 'HH24:MI')    AS hora,
                       u.nombre    AS cajero,
                       v.tipo_venta, v.tipo_pago, v.metodo_pago,
                       v.subtotal, v.descuento, v.total, v.anulada
               FROM   ventas v
               JOIN   usuarios_cajas u ON u.id = v.usuario_id
               WHERE  {where}
               ORDER  BY v.id DESC
               LIMIT  %s OFFSET %s""",
            params + [per_page, offset],
        )
        ventas = cur.fetchall()

    return jsonify({
        "resumen": dict(resumen),
        "ventas":  [dict(v) for v in ventas],
        "page":     page,
        "per_page": per_page,
        "total":    resumen["total_ventas"],
    })


# ═══════════════════════════════════════════════════════════════
# CIERRE DE CAJA
# ═══════════════════════════════════════════════════════════════

@pos_bp.route("/cierre-caja", methods=["POST"])
@login_required
def cierre_caja():
    d  = request.get_json(silent=True) or {}
    db = get_db()
    with db.cursor() as cur:
        cur.execute(
            """SELECT
                COUNT(*) FILTER (WHERE tipo_pago = 'contado')
                  + (SELECT COUNT(*) FROM abonos_cartera a
                     WHERE a.usuario_id = %s
                       AND a.fecha::date = (NOW() AT TIME ZONE 'America/Bogota')::date) AS total_transacciones,
                COALESCE(SUM(CASE WHEN tipo_pago = 'contado' AND metodo_pago = 'efectivo' THEN total ELSE 0 END), 0)
                  + COALESCE((SELECT SUM(a.monto) FROM abonos_cartera a
                              WHERE a.usuario_id = %s AND a.metodo_pago = 'efectivo'
                                AND a.fecha::date = (NOW() AT TIME ZONE 'America/Bogota')::date), 0) AS total_efectivo,
                COALESCE(SUM(CASE WHEN tipo_pago = 'contado' AND metodo_pago = 'tarjeta' THEN total ELSE 0 END), 0)
                  + COALESCE((SELECT SUM(a.monto) FROM abonos_cartera a
                              WHERE a.usuario_id = %s AND a.metodo_pago = 'tarjeta'
                                AND a.fecha::date = (NOW() AT TIME ZONE 'America/Bogota')::date), 0) AS total_tarjeta,
                COALESCE(SUM(CASE WHEN tipo_pago = 'contado' AND metodo_pago = 'transferencia' THEN total ELSE 0 END), 0)
                  + COALESCE((SELECT SUM(a.monto) FROM abonos_cartera a
                              WHERE a.usuario_id = %s AND a.metodo_pago = 'transferencia'
                                AND a.fecha::date = (NOW() AT TIME ZONE 'America/Bogota')::date), 0) AS total_transferencia,
                COALESCE(SUM(CASE WHEN tipo_pago = 'contado' THEN total ELSE 0 END), 0)
                  + COALESCE((SELECT SUM(a.monto) FROM abonos_cartera a
                              WHERE a.usuario_id = %s
                                AND a.fecha::date = (NOW() AT TIME ZONE 'America/Bogota')::date), 0) AS total_general
               FROM ventas
               WHERE fecha::date = (NOW() AT TIME ZONE 'America/Bogota')::date
                 AND usuario_id  = %s
                 AND anulada     = FALSE""",
            (request.user_id,) * 6,
        )
        res = cur.fetchone()

        cur.execute(
            """INSERT INTO cierres_caja
                   (usuario_id, total_transacciones, total_efectivo,
                    total_tarjeta, total_transferencia, total_general, notas)
               VALUES (%s,%s,%s,%s,%s,%s,%s)
               RETURNING id""",
            (
                request.user_id,
                res["total_transacciones"],
                res["total_efectivo"],
                res["total_tarjeta"],
                res["total_transferencia"],
                res["total_general"],
                d.get("notas", ""),
            ),
        )
        cierre_id = cur.fetchone()["id"]
    db.commit()
    return jsonify({"message": "Cierre registrado", "cierre_id": cierre_id, "resumen": dict(res)})


@pos_bp.route("/cierres-caja", methods=["GET"])
@login_required
@admin_required
def historial_cierres():
    db = get_db()
    with db.cursor() as cur:
        cur.execute(
            """SELECT cc.id, u.nombre AS cajero,
                      cc.total_transacciones, cc.total_efectivo,
                      cc.total_tarjeta, cc.total_transferencia, cc.total_general,
                      to_char(cc.fecha AT TIME ZONE 'America/Bogota',
                              'DD/MM/YYYY HH24:MI') AS fecha
               FROM   cierres_caja cc
               JOIN   usuarios_cajas u ON u.id = cc.usuario_id
               ORDER  BY cc.id DESC
               LIMIT  50"""
        )
        rows = cur.fetchall()
    return jsonify([dict(r) for r in rows])


# ═══════════════════════════════════════════════════════════════
# USUARIOS (backoffice admin)
# ═══════════════════════════════════════════════════════════════

@pos_bp.route("/usuarios", methods=["GET"])
@login_required
@admin_required
def listar_usuarios():
    db = get_db()
    with db.cursor() as cur:
        cur.execute(
            """SELECT id, nombre, usuario, rol, activo,
                      to_char(creado_en AT TIME ZONE 'America/Bogota',
                              'DD/MM/YYYY') AS creado_en
               FROM   usuarios_cajas
               ORDER  BY id"""
        )
        rows = cur.fetchall()
    return jsonify([dict(r) for r in rows])


@pos_bp.route("/usuarios", methods=["POST"])
@login_required
@admin_required
def crear_usuario():
    d = request.get_json(silent=True) or {}
    requeridos = ("nombre", "usuario", "pin")
    if not all(d.get(k) for k in requeridos):
        return jsonify({"error": f"Campos requeridos: {', '.join(requeridos)}"}), 400

    rol = d.get("rol", "cajero")
    if rol not in ("admin", "cajero"):
        return jsonify({"error": "rol debe ser 'admin' o 'cajero'"}), 400

    db = get_db()
    with db.cursor() as cur:
        try:
            cur.execute(
                """INSERT INTO usuarios_cajas (nombre, usuario, pin_hash, rol)
                   VALUES (%s, %s, %s, %s)
                   RETURNING id""",
                (d["nombre"], d["usuario"], hash_pin(str(d["pin"])), rol),
            )
            nuevo_id = cur.fetchone()["id"]
        except Exception as e:
            db.rollback()
            return jsonify({"error": "El nombre de usuario ya existe"}), 409
    db.commit()
    return jsonify({"id": nuevo_id, "message": "Usuario creado"}), 201


@pos_bp.route("/usuarios/<int:user_id>", methods=["PUT"])
@login_required
@admin_required
def editar_usuario(user_id: int):
    d  = request.get_json(silent=True) or {}
    db = get_db()
    with db.cursor() as cur:
        cur.execute("SELECT id FROM usuarios_cajas WHERE id = %s", (user_id,))
        if not cur.fetchone():
            return jsonify({"error": "Usuario no encontrado"}), 404

        campos = {
            "nombre":   d.get("nombre"),
            "usuario":  d.get("usuario"),
            "pin_hash": hash_pin(str(d["pin"])) if d.get("pin") else None,
            "rol":      d.get("rol"),
            "activo":   d.get("activo"),
        }
        set_clause, vals = _build_update(campos)
        if not set_clause:
            return jsonify({"error": "Sin campos para actualizar"}), 400
        vals.append(user_id)
        cur.execute(f"UPDATE usuarios_cajas SET {set_clause} WHERE id = %s", vals)
    db.commit()
    return jsonify({"message": "Usuario actualizado"})


@pos_bp.route("/usuarios/<int:user_id>", methods=["DELETE"])
@login_required
@admin_required
def eliminar_usuario(user_id: int):
    if user_id == request.user_id:
        return jsonify({"error": "No puedes desactivar tu propio usuario"}), 400
    db = get_db()
    with db.cursor() as cur:
        cur.execute(
            "UPDATE usuarios_cajas SET activo = FALSE WHERE id = %s", (user_id,)
        )
    db.commit()
    return jsonify({"message": "Usuario desactivado"})


# ═══════════════════════════════════════════════════════════════
# UTILIDADES INTERNAS
# ═══════════════════════════════════════════════════════════════

def _resolver_cliente(cur, cliente: dict) -> int:
    nombre = str(cliente.get("nombre", "")).strip()
    documento = str(cliente.get("documento", "")).strip()
    telefono = str(cliente.get("telefono", "")).strip() or None
    cur.execute(
        """INSERT INTO clientes (nombre, documento, telefono)
           VALUES (%s,%s,%s)
           ON CONFLICT (documento) DO UPDATE
             SET nombre = EXCLUDED.nombre,
                 telefono = COALESCE(EXCLUDED.telefono, clientes.telefono)
           RETURNING id""",
        (nombre, documento, telefono),
    )
    return cur.fetchone()["id"]


def _leer_filas_cartera(contenido: bytes, extension: str) -> list[list]:
    if extension == "csv":
        try:
            texto = contenido.decode("utf-8-sig")
        except UnicodeDecodeError:
            texto = contenido.decode("cp1252")
        muestra = texto[:8192]
        try:
            delimitador = csv.Sniffer().sniff(muestra, delimiters=";,\t").delimiter
        except csv.Error:
            delimitador = ";"
        filas = []
        for fila in csv.reader(io.StringIO(texto), delimiter=delimitador):
            filas.append(fila)
            if len(filas) > 5001:
                break
        return filas

    libro = load_workbook(io.BytesIO(contenido), read_only=True, data_only=True)
    try:
        filas = []
        for fila in libro.active.iter_rows(values_only=True):
            filas.append(list(fila))
            if len(filas) > 5001:
                break
        return filas
    finally:
        libro.close()


def _normalizar_encabezado(valor) -> str:
    texto = unicodedata.normalize("NFKD", str(valor or "").strip().lower())
    texto = "".join(caracter for caracter in texto if not unicodedata.combining(caracter))
    return re.sub(r"[^a-z0-9]+", "_", texto).strip("_")


def _mapear_columnas_cartera(encabezados: list[str]) -> dict[str, int]:
    alias = {
        "nombre": {"nombre", "cliente", "nombre_cliente"},
        "documento": {"documento", "cedula", "identificacion", "identificacion_cliente"},
        "saldo": {"saldo_pendiente", "saldo", "saldo_actual", "pendiente", "deuda"},
        "vencimiento": {"fecha_vencimiento", "vencimiento", "fecha_limite", "fecha_de_vencimiento"},
        "descripcion": {"descripcion", "detalle", "factura", "referencia"},
    }
    columnas = {}
    for indice, encabezado in enumerate(encabezados):
        for clave, nombres in alias.items():
            if encabezado in nombres and clave not in columnas:
                columnas[clave] = indice
    return columnas


def _valor_columna(fila: list, indice: int | None):
    if indice is None or indice >= len(fila):
        return None
    return fila[indice]


def _normalizar_documento(valor) -> str:
    if valor is None:
        return ""
    if isinstance(valor, float) and valor.is_integer():
        return str(int(valor))
    return str(valor).strip()


def _parsear_saldo_cartera(valor) -> float:
    if isinstance(valor, bool) or valor is None:
        raise ValueError("Saldo inválido")
    if isinstance(valor, (int, float)):
        return round(float(valor), 2)

    texto = re.sub(r"[^0-9,.\-]", "", str(valor).strip())
    if not texto:
        raise ValueError("Saldo inválido")
    if "," in texto and "." in texto:
        if texto.rfind(",") > texto.rfind("."):
            texto = texto.replace(".", "").replace(",", ".")
        else:
            texto = texto.replace(",", "")
    elif "," in texto:
        if texto.count(",") > 1 or len(texto.rsplit(",", 1)[-1]) == 3:
            texto = texto.replace(",", "")
        else:
            texto = texto.replace(",", ".")
    elif "." in texto and (texto.count(".") > 1 or len(texto.rsplit(".", 1)[-1]) == 3):
        texto = texto.replace(".", "")
    try:
        return round(float(texto), 2)
    except ValueError as error:
        raise ValueError("Saldo inválido") from error


def _parsear_fecha_cartera(valor) -> date:
    if isinstance(valor, datetime):
        return valor.date()
    if isinstance(valor, date):
        return valor
    texto = str(valor or "").strip()
    for formato in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(texto, formato).date()
        except ValueError:
            continue
    raise ValueError("Fecha inválida; usa DD/MM/AAAA o AAAA-MM-DD")


def _resolver_categoria(cur, nombre: str | None) -> int | None:
    """Devuelve el id de la categoría; la crea si no existe."""
    if not nombre:
        return None
    cur.execute("SELECT id FROM categorias WHERE nombre = %s", (nombre,))
    row = cur.fetchone()
    if row:
        return row["id"]
    cur.execute(
        "INSERT INTO categorias (nombre) VALUES (%s) RETURNING id", (nombre,)
    )
    return cur.fetchone()["id"]


def _build_update(campos: dict) -> tuple[str, list]:
    """
    Construye la cláusula SET y la lista de valores para un UPDATE dinámico,
    ignorando los campos cuyo valor es None.
    """
    parts  = []
    values = []
    for col, val in campos.items():
        if val is not None:
            parts.append(f"{col} = %s")
            values.append(val)
    return ", ".join(parts), values
