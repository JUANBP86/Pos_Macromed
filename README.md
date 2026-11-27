# Sistema POS

Punto de venta ligero construido con Flask + SQLite. Interfaz clara, login por PIN, gestión de productos, ventas y cierre de caja. El panel administrativo funciona por separado en `/admin` y requiere un usuario administrador.

---

## Requisitos

- Python 3.10 o superior

---

## Instalación

### 1. Crear y activar entorno virtual

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
```

### 2. Instalar dependencias

```powershell
pip install -r requirements.txt
```

### 3. Configurar variables de entorno

Edita el archivo `.env` y cambia los valores de `SECRET_KEY` y `JWT_SECRET` por cadenas seguras propias.

### 4. Correr el servidor

```powershell
python main.py
```

La base de datos `pos.db` se crea automáticamente con datos de ejemplo en el primer arranque.

Abre el navegador en: **http://localhost:5050**

---

## Cajeros de ejemplo (seed inicial)

| Nombre  | PIN  |
|---------|------|
| Admin   | 1234 |
| Cajero1 | 0000 |
| Cajero2 | 1111 |

---

## Estructura del proyecto

```
sistema/
├── app/
│   ├── __init__.py         # Factory de Flask
│   ├── auth.py             # JWT ligero + hash de PIN
│   ├── config.py           # Configuración desde .env
│   ├── database.py         # SQLite: tablas + seed
│   └── routes/
│       ├── frontend.py     # Sirve el index.html
│       └── pos.py          # Todos los endpoints /api/pos
├── static/
│   └── pos.js              # Lógica del frontend
├── templates/
│   └── index.html          # Interfaz del POS
├── .env                    # Variables de entorno (no subir a git)
├── .gitignore
├── main.py                 # Punto de entrada
├── requirements.txt
└── pos.db                  # Base de datos (se genera al arrancar)
```

---

## API endpoints

Todos los endpoints (excepto `/api/pos/login`) requieren header:
```
Authorization: Bearer <token>
```

| Método | Ruta                        | Descripción                  |
|--------|-----------------------------|------------------------------|
| POST   | /api/pos/login              | Login por PIN, devuelve token |
| GET    | /api/pos/productos/todos    | Lista productos activos      |
| POST   | /api/pos/productos          | Crear producto               |
| PUT    | /api/pos/productos/\<id\>   | Editar producto              |
| DELETE | /api/pos/productos/\<id\>   | Desactivar producto          |
| POST   | /api/pos/venta              | Registrar venta              |
| GET    | /api/pos/venta/\<id\>       | Detalle de una venta         |
| GET    | /api/pos/ventas/hoy         | Resumen del día              |
| POST   | /api/pos/cierre-caja        | Registrar cierre de caja     |
| GET    | /api/pos/cajeros            | Listar cajeros               |
| POST   | /api/pos/cajeros            | Crear cajero                 |
| PUT    | /api/pos/cajeros/\<id\>     | Editar cajero                |
| DELETE | /api/pos/cajeros/\<id\>     | Desactivar cajero            |

## Clientes

La sección **Clientes** del backoffice permite buscar clientes por nombre, documento o teléfono, crear y editar sus datos, consultar cuántas cuentas tienen pendientes y abrir su estado de cuenta. Los clientes no se eliminan desde este módulo para conservar el historial asociado a ventas y cartera. La gestión requiere una sesión de administrador.

| Método | Ruta | Descripción |
|--------|------|-------------|
| GET | /api/pos/clientes/buscar?documento=\<cedula\> | Buscar un cliente por documento para autocompletar datos en el POS |
| GET | /api/pos/clientes | Listar clientes con resumen de cuentas y saldo pendiente |
| POST | /api/pos/clientes | Crear cliente |
| PUT | /api/pos/clientes/\<id\> | Actualizar nombre, documento y teléfono |

El documento es obligatorio y único. En las ventas a crédito del POS también se exige el teléfono; el formulario lo completa al buscar por cédula o permite ingresarlo manualmente. En el backoffice el teléfono sigue siendo opcional y puede quitarse al editar.

## Cartera y ventas a crédito

En el POS se puede registrar una venta de contado o a crédito. Para el crédito se identifica al cliente por cédula, se recuperan sus datos si ya existe y se exige nombre y teléfono. Se puede registrar un abono inicial opcional y asignar las cuotas con monto y fecha de vencimiento. La venta genera factura y descuenta el inventario igual que una venta de contado.

La sección **Cartera** del backoffice permite:

- Ingresar saldos anteriores manualmente o importar una cartera en CSV/Excel (`.xlsx`).
- Buscar por cliente o documento y filtrar cuentas pendientes, vencidas o pagadas.
- Consultar el estado consolidado de un cliente, sus facturas, cuotas, vencimientos y abonos.
- Registrar abonos parciales, consultar e imprimir su recibo o guardar el comprobante como PDF.
- Registrar abonos combinando efectivo, tarjeta y transferencia, con el desglose en el recibo.
- Reversar un abono equivocado conservando el movimiento original, el motivo, el administrador y la fecha; el saldo y las cuotas se actualizan.
- Registrar seguimientos de cobro con resultado, canal, notas, teléfono y próxima fecha de contacto.
- Ajustar el plan de cuotas sin alterar el saldo pendiente ni eliminar cuotas que ya tengan abonos.
- Revisar saldos vencidos y los que vencen en los próximos 30 días.

Estas tareas están separadas en pestañas: **Resumen**, **Registrar saldo**, **Importar cartera** y **Cuentas y abonos**.

La importación valida todas las filas antes de guardar: si hay errores, no importa ninguna. Un mismo archivo no se puede importar dos veces. Las columnas requeridas son `nombre`, `documento` y `saldo_pendiente`; `fecha_vencimiento` y `descripcion` son opcionales. Si no se indica vencimiento, se asigna a 30 días. La plantilla CSV está disponible desde la misma sección. La gestión de cartera requiere una sesión de administrador.

| Método | Ruta | Descripción |
|--------|------|-------------|
| GET | /api/pos/cartera | Consultar cuentas, cuotas y abonos |
| GET | /api/pos/cartera/plantilla | Descargar la plantilla CSV |
| POST | /api/pos/cartera/importar | Importar cartera CSV o Excel |
| POST | /api/pos/cartera/anterior | Registrar un saldo anterior |
| POST | /api/pos/cartera/\<id\>/abonos | Registrar un abono a una cuenta |
| GET | /api/pos/cartera/\<id\>/abonos/\<abono_id\> | Consultar los datos de un recibo |
| POST | /api/pos/cartera/\<id\>/abonos/\<abono_id\>/reversar | Reversar un abono conservando la auditoría |
| POST | /api/pos/cartera/\<id\>/seguimientos | Registrar un seguimiento de cobro |
| PUT | /api/pos/cartera/\<id\>/cuotas | Editar las cuotas de una cuenta |

Al actualizar una instalación existente, las nuevas tablas y columnas se crean automáticamente al iniciar el servidor.
