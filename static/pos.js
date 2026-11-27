// ═══════════════════════════════════════════════════════════════
// pos.js — Lógica del POS (tienda de ropa)
// ═══════════════════════════════════════════════════════════════

// ── API base ──────────────────────────────────────────────────
const API = window.location.protocol === "file:"
    ? (localStorage.getItem("pos_api") || "http://localhost:5050/api/pos")
    : window.location.origin + "/api/pos";

// ── Estado global ─────────────────────────────────────────────
let token      = localStorage.getItem("pos_token")   || null;
let usuario    = JSON.parse(localStorage.getItem("pos_usuario") || "null");
let carrito    = [];          // [{ producto_id, nombre, talla, color, precio_detal, precio_mayoreo,
                              //    cantidad_minima_mayoreo, precio_aplicado, cantidad, subtotal }]
let tipoventa  = "detal";     // "detal" | "mayoreo"
let tipoPago   = "contado";   // "contado" | "credito"
let metodoPago = "efectivo";
let clienteDocumentoConsultado = "";
let clienteDatosAutocompletados = null;
let scanBuffer = "";          // buffer del scanner HID
let scanTimer  = null;

// ── Init ──────────────────────────────────────────────────────
window.addEventListener("DOMContentLoaded", () => {
    if (token && usuario) {
        mostrarPOS();
    }
    // Captura global de teclas: scanner HID + atajos
    document.addEventListener("keydown", onKeyDown);
    agregarCuota();
});

// ═══════════════════════════════════════════════════════════════
// LOGIN
// ═══════════════════════════════════════════════════════════════

async function doLogin() {
    const usr = document.getElementById("loginUsuario").value.trim();
    const pin = document.getElementById("loginPin").value.trim();
    const err = document.getElementById("loginError");
    err.textContent = "";

    if (!usr || !pin) { err.textContent = "Usuario y PIN son requeridos"; return; }

    const btn = document.getElementById("btnLogin");
    btn.disabled = true;
    btn.innerHTML = '<svg class="spin" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:16px;height:16px;display:inline-block;vertical-align:middle;"><path d="M21 12a9 9 0 1 1-6.219-8.56"/></svg> Verificando...';

    try {
        const r = await fetch(`${API}/login`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ usuario: usr, pin }),
        });
        const data = await r.json();
        if (!r.ok) throw new Error(data.error || "Credenciales incorrectas");

        token   = data.token;
        usuario = data.usuario;
        localStorage.setItem("pos_token",   token);
        localStorage.setItem("pos_usuario", JSON.stringify(usuario));
        mostrarPOS();
    } catch (e) {
        err.textContent = e.message;
        document.getElementById("loginPin").value = "";
        document.getElementById("loginPin").focus();
    } finally {
        btn.disabled = false;
        btn.innerHTML = "Ingresar";
    }
}

function logout() {
    if (!confirm("¿Cerrar sesión?")) return;
    token = null; usuario = null; carrito = [];
    localStorage.removeItem("pos_token");
    localStorage.removeItem("pos_usuario");
    document.getElementById("posScreen").classList.add("hidden");
    document.getElementById("loginScreen").classList.remove("hidden");
    document.getElementById("loginUsuario").value = "";
    document.getElementById("loginPin").value = "";
    document.getElementById("loginError").textContent = "";
    document.getElementById("loginUsuario").focus();
}

// ═══════════════════════════════════════════════════════════════
// POS PRINCIPAL
// ═══════════════════════════════════════════════════════════════

async function mostrarPOS() {
    document.getElementById("loginScreen").classList.add("hidden");
    document.getElementById("posScreen").classList.remove("hidden");
    document.getElementById("userNombre").textContent = usuario.nombre;
    document.getElementById("userRol").textContent    = usuario.rol === "admin" ? "Admin" : "Cajero";
    document.getElementById("backofficeBtn").classList.toggle("hidden", usuario.rol !== "admin");

    renderCarrito();
    await cargarCatalogo();
    setTimeout(() => focusScanner(), 300);
}

function abrirBackoffice() {
    if (!usuario || usuario.rol !== "admin" || !token) return;
    localStorage.setItem("admin_token", token);
    localStorage.setItem("admin_usuario", JSON.stringify(usuario));
    window.location.href = "/admin";
}

async function enviarComandoCaja(permitirSeleccion = false) {
    if (!navigator.usb) {
        throw new Error("Este navegador no permite abrir la caja por USB. Use Chrome o Edge.");
    }

    let impresora = (await navigator.usb.getDevices()).find(d =>
        d.configuration?.interfaces?.some(i =>
            i.alternates?.some(a => a.interfaceClass === 7)
        )
    );

    if (!impresora && permitirSeleccion) {
        impresora = await navigator.usb.requestDevice({
            filters: [{ classCode: 7 }],
        });
    }
    if (!impresora) {
        throw new Error("Primero configure la impresora USB con el botón Abrir caja");
    }

    if (!impresora.opened) {
        await impresora.open();
    }
    if (!impresora.configuration) {
        await impresora.selectConfiguration(1);
    }

    let endpoint = null;
    let interfaceNumber = null;
    for (const iface of impresora.configuration.interfaces) {
        for (const alternate of iface.alternates) {
            if (alternate.interfaceClass === 7) {
                const salida = alternate.endpoints.find(e =>
                    e.direction === "out" && e.type === "bulk"
                );
                if (salida) {
                    endpoint = salida.endpointNumber;
                    interfaceNumber = iface.interfaceNumber;
                    break;
                }
            }
        }
        if (endpoint !== null) break;
    }
    if (endpoint === null || interfaceNumber === null) {
        throw new Error("No se encontró una salida USB compatible");
    }

    await impresora.claimInterface(interfaceNumber);
    try {
        const comando = new Uint8Array([0x1b, 0x70, 0x00, 0x19, 0xfa]);
        const resultado = await impresora.transferOut(endpoint, comando);
        if (resultado.status !== "ok") {
            throw new Error("La impresora rechazó la orden");
        }
    } finally {
        await impresora.releaseInterface(interfaceNumber);
    }
}

async function abrirCaja() {
    try {
        await enviarComandoCaja(true);
        toast("Orden enviada para abrir la caja", "success");
    } catch (e) {
        if (e.name === "NotFoundError") return;
        toast(e.message || "No fue posible abrir la caja", "error");
    }
}

// ── Catálogo de productos ─────────────────────────────────────
let _catalogoCompleto = [];

async function cargarCatalogo() {
    try {
        const r = await fetch(`${API}/productos`, {
            headers: { Authorization: `Bearer ${token}` },
        });
        if (r.status === 401) { logout(); return; }
        _catalogoCompleto = await r.json();
        renderCatalogoCategorias();
        renderCatalogo(_catalogoCompleto);
    } catch (e) {
        toast("Error cargando catálogo: " + e.message, "error");
    }
}

function renderCatalogoCategorias() {
    const cats = [...new Set(_catalogoCompleto.map(p => p.categoria).filter(Boolean))].sort();
    const div  = document.getElementById("categorias");
    div.innerHTML = '<button class="cat-btn active" onclick="filtrarCat(\'\',this)">Todos</button>';
    cats.forEach(c => {
        const btn = document.createElement("button");
        btn.className = "cat-btn";
        btn.textContent = c;
        btn.onclick = function() { filtrarCat(c, this); };
        div.appendChild(btn);
    });
}

function filtrarCat(cat, btn) {
    document.querySelectorAll(".cat-btn").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    const q = (document.getElementById("busquedaManual")?.value || "").trim().toLowerCase();
    let lista = cat ? _catalogoCompleto.filter(p => p.categoria === cat) : _catalogoCompleto;
    if (q) lista = lista.filter(p =>
        p.nombre.toLowerCase().includes(q) || (p.codigo_barras || "").includes(q)
    );
    renderCatalogo(lista);
}

function onBusquedaKeydown(e) {
    if (e.key === "Enter") {
        const val = e.target.value.trim();
        if (val) { buscarPorBarcode(val); e.target.value = ""; }
        return;
    }
    // Filtrar catálogo en tiempo real mientras escribe
    const q   = e.target.value.toLowerCase();
    const catBtn = document.querySelector(".cat-btn.active");
    const cat = (catBtn && catBtn.textContent !== "Todos") ? catBtn.textContent : "";
    let lista = cat ? _catalogoCompleto.filter(p => p.categoria === cat) : _catalogoCompleto;
    if (q) lista = lista.filter(p =>
        p.nombre.toLowerCase().includes(q) || (p.codigo_barras || "").includes(q)
    );
    renderCatalogo(lista);
}

function renderCatalogo(lista) {
    const grid = document.getElementById("productosGrid");
    if (!lista.length) {
        grid.innerHTML = '<div style="color:var(--muted);font-size:.82rem;padding:20px;grid-column:1/-1;">Sin resultados.</div>';
        return;
    }
    grid.innerHTML = lista.map(p => {
        const sinStock = p.stock_actual <= 0;
        const talla    = p.talla ? `<div class="prod-talla">Talla ${p.talla}${p.color ? ' · ' + p.color : ''}</div>` : '';
        return `<div class="prod-card ${sinStock ? 'sin-stock' : ''}"
                     data-barcode="${p.codigo_barras}">
            <div class="prod-cat">${p.categoria || ''}</div>
            <div class="prod-nombre">${p.nombre}</div>
            ${talla}
            <div class="prod-precios">
                <span class="prod-precio-detal">$${fmt(p.precio_detal)}</span>
                <span class="prod-precio-may">Mayoreo $${fmt(p.precio_mayoreo)} (×${p.cantidad_minima_mayoreo}+)</span>
            </div>
            <div class="prod-stock">Stock: ${p.stock_actual} ${p.unidad || ''}</div>
        </div>`;
    }).join("");

    // Event delegation seguro — sin onclick inline con strings
    grid.onclick = (e) => {
        const card = e.target.closest(".prod-card");
        if (card && !card.classList.contains("sin-stock")) {
            buscarPorBarcode(card.dataset.barcode);
        }
    };
}

// ═══════════════════════════════════════════════════════════════
// SCANNER HID (pistola de código de barras)
// ═══════════════════════════════════════════════════════════════
// La pistola envía los caracteres del código como keystrokes muy rápidos
// seguidos de Enter. Capturamos con un timer para distinguir del teclado humano.

function focusScanner() {
    const el = document.getElementById("scannerInput");
    if (el) el.focus();
}

function onScannerInput(e) {
    // Disparado por el input oculto cuando el scanner escribe en él
    const val = e.target.value.trim();
    if (!val) return;
    e.target.value = "";
    buscarPorBarcode(val);
}

async function buscarPorBarcode(codigo) {
    if (!codigo) return;
    try {
        const r = await fetch(`${API}/producto/barcode/${encodeURIComponent(codigo)}`, {
            headers: { Authorization: `Bearer ${token}` },
        });
        if (r.status === 401) { logout(); return; }
        if (r.status === 409) {
            const d = await r.json();
            toast(`Sin stock: ${d.producto?.nombre || codigo}`, "error");
            return;
        }
        if (!r.ok) {
            toast("Producto no encontrado: " + codigo, "error");
            return;
        }
        const prod = await r.json();
        agregarAlCarrito(prod);
    } catch (e) {
        toast("Error en scanner: " + e.message, "error");
    } finally {
        focusScanner();
    }
}

// También capturamos Enter en el input de búsqueda manual
function onBusquedaKeydown(e) {
    if (e.key === "Enter") {
        const val = e.target.value.trim();
        if (val) {
            buscarPorBarcode(val);
            e.target.value = "";
        }
    }
}

// ═══════════════════════════════════════════════════════════════
// TIPO DE VENTA
// ═══════════════════════════════════════════════════════════════

function setTipoVenta(tipo, btn) {
    tipoventa = tipo;
    document.querySelectorAll(".tipoventa-btn").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    // Mostrar/ocultar banner informativo
    const banner = document.getElementById("tipoVentaBanner");
    if (banner) banner.style.display = tipo === "mayoreo" ? "block" : "none";
    // Recalcular precios del carrito según el nuevo tipo
    recalcularPreciosCarrito();
    renderCarrito();
}

function precioAplicado(prod, cantidad) {
    /** Devuelve precio_mayoreo si aplica, sino precio_detal */
    if (tipoventa === "mayoreo" && cantidad >= prod.cantidad_minima_mayoreo) {
        return parseFloat(prod.precio_mayoreo);
    }
    return parseFloat(prod.precio_detal);
}

function recalcularPreciosCarrito() {
    carrito = carrito.map(item => {
        const precio = precioAplicado(item, item.cantidad);
        return { ...item, precio_aplicado: precio, subtotal: precio * item.cantidad };
    });
}

// ═══════════════════════════════════════════════════════════════
// CARRITO
// ═══════════════════════════════════════════════════════════════

function agregarAlCarrito(prod) {
    const existente = carrito.find(i => i.producto_id === prod.id);

    if (existente) {
        const nuevaCantidad = existente.cantidad + 1;
        if (nuevaCantidad > prod.stock_actual) {
            toast(`Stock máximo: ${prod.stock_actual} uds`, "error");
            return;
        }
        existente.cantidad = nuevaCantidad;
        existente.precio_aplicado = precioAplicado(existente, nuevaCantidad);
        existente.subtotal = existente.precio_aplicado * nuevaCantidad;
    } else {
        const precio = precioAplicado(prod, 1);
        carrito.push({
            producto_id:            prod.id,
            nombre:                 prod.nombre,
            talla:                  prod.talla   || "",
            color:                  prod.color   || "",
            precio_detal:           parseFloat(prod.precio_detal),
            precio_mayoreo:         parseFloat(prod.precio_mayoreo),
            cantidad_minima_mayoreo: prod.cantidad_minima_mayoreo,
            stock_actual:           prod.stock_actual,
            precio_aplicado:        precio,
            cantidad:               1,
            subtotal:               precio,
        });
    }

    renderCarrito();
    toast(`${prod.nombre}${prod.talla ? " / " + prod.talla : ""} agregado`, "success");
}

function cambiarCantidad(prodId, delta) {
    const idx = carrito.findIndex(i => i.producto_id === prodId);
    if (idx === -1) return;

    const item        = carrito[idx];
    const nuevaCant   = item.cantidad + delta;

    if (nuevaCant <= 0) {
        carrito.splice(idx, 1);
    } else if (nuevaCant > item.stock_actual) {
        toast("Stock máximo alcanzado", "error");
        return;
    } else {
        item.cantidad       = nuevaCant;
        item.precio_aplicado = precioAplicado(item, nuevaCant);
        item.subtotal       = item.precio_aplicado * nuevaCant;
    }
    renderCarrito();
}

function quitarItem(prodId) {
    carrito = carrito.filter(i => i.producto_id !== prodId);
    renderCarrito();
}

function limpiarCarrito() {
    if (!carrito.length) return;
    if (!confirm("¿Limpiar el pedido?")) return;
    carrito = [];
    renderCarrito();
}

function renderCarrito() {
    const empty  = document.getElementById("carritoEmpty");
    const items  = document.getElementById("carritoItems");
    const badge  = document.getElementById("carritoBadge");
    const btnCob = document.getElementById("btnCobrar");
    const totalUds = carrito.reduce((s, i) => s + i.cantidad, 0);

    if (!carrito.length) {
        empty.classList.remove("hidden");
        items.classList.add("hidden");
        badge.classList.add("hidden");
        btnCob.disabled = true;
        actualizarTotales();
        return;
    }

    empty.classList.add("hidden");
    items.classList.remove("hidden");
    badge.classList.remove("hidden");
    badge.textContent = totalUds;
    btnCob.disabled   = false;

    items.innerHTML = carrito.map(item => {
        const esMayoreo = tipoventa === "mayoreo" && item.cantidad >= item.cantidad_minima_mayoreo;
        const etiqueta  = esMayoreo
            ? `<span class="badge-mayoreo">Mayoreo</span>`
            : `<span class="badge-detal">Detal</span>`;
        const talla = item.talla ? `<span class="item-talla">${item.talla}${item.color ? " · " + item.color : ""}</span>` : "";

        return `
        <div class="carrito-item">
            <div class="item-info">
                <div class="item-nombre">${item.nombre} ${talla}</div>
                <div class="item-precio-info">
                    ${etiqueta}
                    <span class="item-precio-unit">$${fmt(item.precio_aplicado)} c/u</span>
                    ${tipoventa === "mayoreo" && item.cantidad < item.cantidad_minima_mayoreo
                        ? `<span class="item-hint">Mayoreo desde ${item.cantidad_minima_mayoreo} uds</span>`
                        : ""}
                </div>
            </div>
            <div class="qty-controls">
                <button class="qty-btn del" onclick="cambiarCantidad(${item.producto_id}, -1)">−</button>
                <span class="qty-val">${item.cantidad}</span>
                <button class="qty-btn" onclick="cambiarCantidad(${item.producto_id}, 1)">+</button>
                <button class="qty-btn del" onclick="quitarItem(${item.producto_id})" title="Quitar">
                    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" style="width:11px;height:11px;"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14H6L5 6"/><path d="M10 11v6M14 11v6"/></svg>
                </button>
            </div>
            <div class="item-subtotal">$${fmt(item.subtotal)}</div>
        </div>`;
    }).join("");

    actualizarTotales();
}

function actualizarTotales() {
    const subtotal  = carrito.reduce((s, i) => s + i.subtotal, 0);
    const descuento = parseFloat(document.getElementById("descuentoInput")?.value || 0);
    const total     = Math.max(0, subtotal - descuento);

    document.getElementById("subtotalVal").textContent = "$" + fmt(subtotal);
    document.getElementById("totalVal").textContent    = "$" + fmt(total);

    if (metodoPago === "efectivo" && tipoPago === "contado") calcularCambio();
    if (tipoPago === "credito") actualizarCuotas();
}

// ═══════════════════════════════════════════════════════════════
// MÉTODO DE PAGO
// ═══════════════════════════════════════════════════════════════

function setTipoPago(tipo, btn) {
    tipoPago = tipo;
    document.querySelectorAll(".tipo-pago-btn").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    const credito = tipo === "credito";
    document.getElementById("creditoSection").classList.toggle("hidden", !credito);
    document.getElementById("efectivoSection").classList.toggle("hidden", credito || metodoPago !== "efectivo");
    document.querySelector(".carrito-footer")?.classList.toggle("credito-activo", credito);
    if (credito) actualizarCuotas();
    else calcularCambio();
}

function setMetodo(m, btn) {
    metodoPago = m;
    document.querySelectorAll(".metodo-btn:not(.tipo-pago-btn)").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    const sec = document.getElementById("efectivoSection");
    if (m === "efectivo" && tipoPago === "contado") {
        sec.classList.remove("hidden");
        calcularCambio();
    } else {
        sec.classList.add("hidden");
        document.getElementById("cambioRow").classList.add("hidden");
    }
}

function actualizarDocumentoClienteCredito() {
    const documento = document.getElementById("clienteDocumento").value.trim();
    if (documento === clienteDocumentoConsultado) return;

    if (clienteDatosAutocompletados) {
        const nombre = document.getElementById("clienteNombre");
        const telefono = document.getElementById("clienteTelefono");
        if (nombre.value === clienteDatosAutocompletados.nombre) nombre.value = "";
        if (telefono.value === clienteDatosAutocompletados.telefono) telefono.value = "";
    }
    clienteDocumentoConsultado = "";
    clienteDatosAutocompletados = null;
    document.getElementById("clienteBusquedaEstado").textContent = "";
}

async function buscarClienteCredito() {
    const campoDocumento = document.getElementById("clienteDocumento");
    const documento = campoDocumento.value.trim();
    const estado = document.getElementById("clienteBusquedaEstado");
    const boton = document.getElementById("btnBuscarCliente");
    if (!documento) {
        estado.textContent = "Escribe la cédula o documento para buscar.";
        campoDocumento.focus();
        return;
    }

    boton.disabled = true;
    estado.textContent = "Buscando cliente…";
    try {
        const respuesta = await fetch(
            `${API}/clientes/buscar?documento=${encodeURIComponent(documento)}`,
            { headers: { Authorization: `Bearer ${token}` } },
        );
        if (respuesta.status === 401) { logout(); return; }
        const data = await respuesta.json();
        if (campoDocumento.value.trim() !== documento) return;
        if (respuesta.status === 404) {
            clienteDocumentoConsultado = documento;
            estado.textContent = "No se encontró. Puedes ingresar los datos manualmente.";
            return;
        }
        if (!respuesta.ok) throw new Error(data.error || "No se pudo buscar el cliente");
        if (!data.cliente || data.cliente.documento !== documento) {
            throw new Error("Respuesta inválida al buscar el cliente");
        }

        const nombre = document.getElementById("clienteNombre");
        const telefono = document.getElementById("clienteTelefono");
        nombre.value = data.cliente.nombre || "";
        telefono.value = data.cliente.telefono || "";
        clienteDocumentoConsultado = documento;
        clienteDatosAutocompletados = { nombre: nombre.value, telefono: telefono.value };
        estado.textContent = "Cliente encontrado; datos cargados.";
    } catch (e) {
        if (campoDocumento.value.trim() !== documento) return;
        estado.textContent = "No fue posible consultar el cliente.";
        toast(e.message, "error");
    } finally {
        boton.disabled = false;
    }
}

function agregarCuota() {
    const cont = document.getElementById("cuotasVenta");
    if (!cont) return;
    const numero = cont.children.length + 1;
    const fecha = new Date();
    fecha.setDate(fecha.getDate() + 30 * numero);
    const fechaTexto = fechaLocal(fecha);
    const row = document.createElement("div");
    row.style.cssText = "display:grid;grid-template-columns:1fr 1fr auto;gap:5px;";
    row.innerHTML = `
        <input type="number" min="0.01" step="0.01" class="inp cuota-monto"
               placeholder="Monto cuota ${numero}" data-auto="${numero === 1 ? "true" : "false"}"
               oninput="this.dataset.auto='false';actualizarCuotas()">
        <input type="date" class="inp cuota-fecha" value="${fechaTexto}">
        ${numero > 1 ? `<button type="button" class="btn-close" aria-label="Quitar cuota" onclick="this.parentElement.remove();actualizarCuotas()">✕</button>` : ""}
    `;
    cont.appendChild(row);
    actualizarCuotas();
}

function actualizarCuotas() {
    const cont = document.getElementById("cuotasVenta");
    if (!cont) return;
    const subtotal = carrito.reduce((s, i) => s + i.subtotal, 0);
    const descuento = parseFloat(document.getElementById("descuentoInput")?.value || 0);
    const total = Math.max(0, subtotal - descuento);
    const abono = parseFloat(document.getElementById("abonoInicial")?.value || 0);
    const saldo = Math.max(0, total - abono);
    const montos = [...cont.querySelectorAll(".cuota-monto")];
    if (montos.length === 1 && montos[0].dataset.auto === "true") {
        montos[0].value = saldo.toFixed(2);
    }
    const suma = montos.reduce((s, input) => s + (parseFloat(input.value) || 0), 0);
    const aviso = document.getElementById("cuotasAviso");
    aviso.textContent = `Saldo por cuotas: $${fmtMoney(saldo)} · Asignado: $${fmtMoney(suma)}`;
    aviso.style.color = Math.abs(suma - saldo) < 0.01 ? "var(--success)" : "var(--danger)";
}

function calcularCambio() {
    const recibido  = parseFloat(document.getElementById("efectivoRecibido")?.value || 0);
    const subtotal  = carrito.reduce((s, i) => s + i.subtotal, 0);
    const descuento = parseFloat(document.getElementById("descuentoInput")?.value || 0);
    const total     = Math.max(0, subtotal - descuento);
    const row       = document.getElementById("cambioRow");
    const val       = document.getElementById("cambioVal");
    const lbl       = document.getElementById("cambioLabel");

    if (recibido <= 0) { row.classList.add("hidden"); return; }

    row.classList.remove("hidden");
    if (recibido >= total) {
        lbl.textContent   = "Cambio";
        val.textContent   = "$" + fmt(recibido - total);
        val.className     = "cambio-val ok";
        row.className     = "cambio-row ok";
    } else {
        lbl.textContent   = "Falta";
        val.textContent   = "$" + fmt(total - recibido);
        val.className     = "cambio-val err";
        row.className     = "cambio-row err";
    }
}

// ═══════════════════════════════════════════════════════════════
// COBRAR
// ═══════════════════════════════════════════════════════════════

async function cobrar() {
    if (!carrito.length) return;

    if (tipoPago === "credito") {
        const camposCliente = [
            ["clienteDocumento", "Ingresa la cédula o documento del cliente."],
            ["clienteNombre", "Ingresa el nombre del cliente."],
            ["clienteTelefono", "Ingresa el teléfono del cliente."],
        ];
        for (const [id, mensaje] of camposCliente) {
            const campo = document.getElementById(id);
            if (!campo.value.trim()) {
                toast(mensaje, "error");
                campo.focus();
                return;
            }
        }
    }

    const descuento  = parseFloat(document.getElementById("descuentoInput").value || 0);
    const montoRec   = metodoPago === "efectivo"
        ? parseFloat(document.getElementById("efectivoRecibido").value || 0)
        : null;
    const items = carrito.map(i => ({ producto_id: i.producto_id, cantidad: i.cantidad }));
    const cuerpo = {
        tipo_venta: tipoventa,
        tipo_pago: tipoPago,
        metodo_pago: metodoPago,
        monto_recibido: tipoPago === "contado" ? montoRec : null,
        descuento,
        items,
    };
    if (tipoPago === "credito") {
        cuerpo.cliente = {
            nombre: document.getElementById("clienteNombre").value.trim(),
            documento: document.getElementById("clienteDocumento").value.trim(),
            telefono: document.getElementById("clienteTelefono").value.trim(),
        };
        cuerpo.abono_inicial = parseFloat(document.getElementById("abonoInicial").value || 0);
        cuerpo.cuotas = [...document.querySelectorAll("#cuotasVenta .cuota-monto")].map((input) => ({
            monto: parseFloat(input.value || 0),
            fecha_vencimiento: input.parentElement.querySelector(".cuota-fecha").value,
        }));
    }

    const btn = document.getElementById("btnCobrar");
    btn.disabled   = true;
    btn.textContent = "Procesando...";

    try {
        const r = await fetch(`${API}/venta`, {
            method: "POST",
            headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
            body: JSON.stringify(cuerpo),
        });
        if (r.status === 401) { logout(); return; }
        const data = await r.json();
        if (!r.ok) throw new Error(data.error || "Error al registrar venta");

        const efectivoRecibido = tipoPago === "credito"
            ? parseFloat(document.getElementById("abonoInicial").value || 0)
            : montoRec;
        if (metodoPago === "efectivo" && efectivoRecibido > 0) {
            try {
                await enviarComandoCaja();
            } catch (e) {
                toast(`Venta registrada, pero no se pudo abrir la caja: ${e.message}`, "error");
            }
        }

        await mostrarTicket(data.venta_id, data.cambio);

        // Limpiar estado
        carrito = [];
        document.getElementById("descuentoInput").value    = "0";
        document.getElementById("efectivoRecibido").value  = "";
        document.getElementById("abonoInicial").value      = "0";
        document.getElementById("clienteNombre").value     = "";
        document.getElementById("clienteDocumento").value  = "";
        document.getElementById("clienteTelefono").value   = "";
        clienteDocumentoConsultado = "";
        clienteDatosAutocompletados = null;
        document.getElementById("clienteBusquedaEstado").textContent = "";
        document.getElementById("cuotasVenta").innerHTML   = "";
        agregarCuota();
        setTipoPago("contado", document.getElementById("tipoPagoContado"));
        renderCarrito();
        document.getElementById("cambioRow").classList.add("hidden");

    } catch (e) {
        toast(e.message, "error");
        btn.disabled   = false;
        btn.textContent = "Cobrar";
    }
}

// ═══════════════════════════════════════════════════════════════
// TICKET / RECIBO
// ═══════════════════════════════════════════════════════════════

async function mostrarTicket(ventaId, cambioVenta = 0) {
    try {
        const r = await fetch(`${API}/venta/${ventaId}`, {
            headers: { Authorization: `Bearer ${token}` },
        });
        const { venta, items } = await r.json();

        // Número y cabecera
        document.getElementById("ticketNumero").textContent  = ventaId;
        document.getElementById("ticketCajero").textContent  = venta.cajero_nombre;
        document.getElementById("ticketTipo").textContent    = venta.tipo_venta === "mayoreo" ? "Al por mayor" : "Por prenda";
        const metodo = venta.metodo_pago.charAt(0).toUpperCase() + venta.metodo_pago.slice(1);
        document.getElementById("ticketMetodo").textContent = venta.tipo_pago === "credito"
            ? Number(venta.monto_recibido) > 0 ? `Crédito · abono inicial ${metodo}` : "Crédito · sin abono inicial"
            : `Contado · ${metodo}`;
        const clienteRow = document.getElementById("ticketClienteRow");
        clienteRow.style.display = venta.cliente_nombre ? "block" : "none";
        document.getElementById("ticketCliente").textContent = venta.cliente_nombre
            ? `${venta.cliente_nombre} · ${venta.cliente_documento}` : "";
        const saldoRow = document.getElementById("ticketSaldoRow");
        saldoRow.style.display = venta.tipo_pago === "credito" ? "block" : "none";
        document.getElementById("ticketAbono").textContent = fmtTicket(venta.monto_recibido || 0);
        document.getElementById("ticketSaldo").textContent = fmtTicket(venta.saldo_pendiente || 0);

        // Fecha con formato colombiano: DD-MM-YYYY HH:MM:SS
        document.getElementById("ticketFecha").textContent   = `No: ${ventaId}  ${venta.fecha}`;

        // Líneas de producto — formato: "CAN x PRECIO  DESCRIPCIÓN  SUMA"
        const totalArticulos = items.reduce((s, i) => s + i.cantidad, 0);
        document.getElementById("ticketArtics").textContent  = totalArticulos;

        document.getElementById("ticketLineas").innerHTML = items.map(i => {
            const precio   = fmtTicket(i.precio_unitario);
            const suma     = fmtTicket(i.subtotal);
            const nombre   = i.nombre.toUpperCase();
            return `<div style="margin-bottom:4px;">
                <div style="display:flex;justify-content:space-between;">
                    <span>${i.cantidad}x${precio} ${nombre}</span>
                    <span style="white-space:nowrap;margin-left:6px;">${suma}</span>
                </div>
            </div>`;
        }).join("");

        // Subtotal, descuento, total
        document.getElementById("ticketSubtotal").textContent  = fmtTicket(venta.subtotal);
        document.getElementById("ticketTotal").textContent     = fmtTicket(venta.total);

        const descRow = document.getElementById("ticketDescuentoRow");
        if (venta.descuento > 0) {
            document.getElementById("ticketDescuento").textContent = `-${fmtTicket(venta.descuento)}`;
            descRow.style.display = "flex";
        } else {
            descRow.style.display = "none";
        }

        // Cambio
        const cambioRow = document.getElementById("ticketCambioRow");
        if (venta.metodo_pago === "efectivo" && cambioVenta > 0) {
            document.getElementById("ticketCambio").textContent = fmtTicket(cambioVenta);
            cambioRow.style.display = "flex";
        } else {
            cambioRow.style.display = "none";
        }

        document.getElementById("ticketOverlay").classList.remove("hidden");
        document.getElementById("btnCobrar").disabled    = false;
        document.getElementById("btnCobrar").textContent = "Cobrar";

    } catch (e) {
        cerrarTicket();
    }
}

function cerrarTicket() {
    document.getElementById("ticketOverlay").classList.add("hidden");
    focusScanner();
}

function fechaLocal(fecha) {
    const anio = fecha.getFullYear();
    const mes = String(fecha.getMonth() + 1).padStart(2, "0");
    const dia = String(fecha.getDate()).padStart(2, "0");
    return `${anio}-${mes}-${dia}`;
}

function imprimirTicket() {
    window.print();
}

// ═══════════════════════════════════════════════════════════════
// RESUMEN DEL DÍA
// ═══════════════════════════════════════════════════════════════

async function verResumen() {
    const overlay = document.getElementById("resumenOverlay");
    const cont    = document.getElementById("resumenContenido");
    cont.innerHTML = "<p style='color:#6b7280;text-align:center;padding:20px'>Cargando...</p>";
    overlay.classList.remove("hidden");

    try {
        const r = await fetch(`${API}/ventas/hoy`, {
            headers: { Authorization: `Bearer ${token}` },
        });
        if (r.status === 401) { logout(); return; }
        const { resumen, ultimas, top_productos } = await r.json();

        cont.innerHTML = `
        <!-- KPIs -->
        <div class="kpi-grid">
            <div class="kpi-card">
                <div class="kpi-val">${resumen.total_ventas}</div>
                <div class="kpi-lbl">Ventas</div>
            </div>
            <div class="kpi-card accent">
                <div class="kpi-val">$${fmt(resumen.total_general)}</div>
                <div class="kpi-lbl">Recaudado hoy</div>
            </div>
            <div class="kpi-card">
                <div class="kpi-val">$${fmt(resumen.total_detal)}</div>
                <div class="kpi-lbl">Detal</div>
            </div>
            <div class="kpi-card">
                <div class="kpi-val">$${fmt(resumen.total_mayoreo)}</div>
                <div class="kpi-lbl">Mayoreo</div>
            </div>
        </div>

        <!-- Métodos de pago -->
        <div class="resumen-section">
            <div class="resumen-fila"><span>💵 Efectivo</span><strong>$${fmt(resumen.efectivo)}</strong></div>
            <div class="resumen-fila"><span>💳 Tarjeta</span><strong>$${fmt(resumen.tarjeta)}</strong></div>
            <div class="resumen-fila"><span>📱 Transferencia</span><strong>$${fmt(resumen.transferencia)}</strong></div>
        </div>

        <!-- Top productos -->
        ${top_productos.length ? `
        <div class="resumen-titulo">Top productos hoy</div>
        <div class="resumen-section">
            ${top_productos.map(p => `
            <div class="resumen-fila">
                <span>${p.nombre}</span>
                <span><strong>${p.unidades} uds</strong> · $${fmt(p.total)}</span>
            </div>`).join("")}
        </div>` : ""}

        <!-- Últimas ventas -->
        <div class="resumen-titulo">Últimas ventas</div>
        <div class="resumen-section">
            ${ultimas.length ? ultimas.map(v => `
            <div class="resumen-fila">
                <span>#${v.id} · ${v.hora} <span class="badge-tipo">${v.tipo_venta}</span> ${v.tipo_pago === "credito" ? `<span class="badge-tipo">crédito</span>` : ""}</span>
                <strong style="color:#22c55e">$${fmt(v.total)}</strong>
            </div>`).join("") : `<div style="color:#6b7280;text-align:center;padding:12px">Sin ventas hoy</div>`}
        </div>`;
    } catch (e) {
        cont.innerHTML = `<p style="color:#ef4444">Error: ${e.message}</p>`;
    }
}

// ═══════════════════════════════════════════════════════════════
// CIERRE DE CAJA
// ═══════════════════════════════════════════════════════════════

async function mostrarCierre() {
    const overlay = document.getElementById("cierreOverlay");
    const cont    = document.getElementById("cierreResumen");
    cont.innerHTML = "<p style='color:#6b7280;text-align:center;padding:12px'>Cargando...</p>";
    overlay.classList.remove("hidden");

    try {
        const r = await fetch(`${API}/ventas/hoy`, {
            headers: { Authorization: `Bearer ${token}` },
        });
        const { resumen } = await r.json();
        cont.innerHTML = `
        <div class="resumen-section" style="font-size:0.82rem">
            <div class="resumen-fila"><span>Ventas del día</span><strong>${resumen.total_ventas}</strong></div>
            <div class="resumen-fila"><span>Detal</span><span>$${fmt(resumen.total_detal)}</span></div>
            <div class="resumen-fila"><span>Mayoreo</span><span>$${fmt(resumen.total_mayoreo)}</span></div>
            <div class="resumen-fila"><span>💵 Efectivo</span><span>$${fmt(resumen.efectivo)}</span></div>
            <div class="resumen-fila"><span>💳 Tarjeta</span><span>$${fmt(resumen.tarjeta)}</span></div>
            <div class="resumen-fila"><span>📱 Transferencia</span><span>$${fmt(resumen.transferencia)}</span></div>
            <div class="resumen-fila" style="font-weight:800;font-size:1rem;padding-top:8px;border-top:1px solid #e2e8f0">
                <span>Total general</span>
                <span style="color:#22c55e">$${fmt(resumen.total_general)}</span>
            </div>
        </div>`;
    } catch (e) {
        cont.innerHTML = `<p style="color:#ef4444">Error: ${e.message}</p>`;
    }
}

async function confirmarCierre() {
    const notas = document.getElementById("cierreNotas").value.trim();
    try {
        const r = await fetch(`${API}/cierre-caja`, {
            method: "POST",
            headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
            body: JSON.stringify({ notas }),
        });
        if (!r.ok) throw new Error((await r.json()).error);
        toast("Cierre registrado correctamente", "success");
        document.getElementById("cierreOverlay").classList.add("hidden");
        setTimeout(logout, 1500);
    } catch (e) {
        toast("Error en cierre: " + e.message, "error");
    }
}

// ═══════════════════════════════════════════════════════════════
// ATAJOS DE TECLADO GLOBALES
// ═══════════════════════════════════════════════════════════════

function onKeyDown(e) {
    const posVisible = !document.getElementById("posScreen").classList.contains("hidden");
    const loginVisible = !document.getElementById("loginScreen").classList.contains("hidden");

    // Login: Enter para confirmar
    if (loginVisible && e.key === "Enter") { doLogin(); return; }

    if (!posVisible) return;

    // Escape cierra modales abiertos
    if (e.key === "Escape") {
        ["ticketOverlay","resumenOverlay","cierreOverlay"].forEach(id => {
            document.getElementById(id)?.classList.add("hidden");
        });
        focusScanner();
        return;
    }

    // F2 → cobrar
    if (e.key === "F2" && carrito.length) { cobrar(); return; }

    // Si el foco está en un input/textarea no hacemos nada más
    const tag = document.activeElement?.tagName;
    if (tag === "INPUT" || tag === "TEXTAREA") return;

    // Cualquier caracter alfanumérico redirige al scanner input
    if (e.key.length === 1) focusScanner();
}

// ═══════════════════════════════════════════════════════════════
// UTILIDADES
// ═══════════════════════════════════════════════════════════════

function fmt(n) {
    return Number(n || 0).toLocaleString("es-CO", {
        minimumFractionDigits: 0,
        maximumFractionDigits: 0,
    });
}

function fmtMoney(n) {
    return Number(n || 0).toLocaleString("es-CO", {
        minimumFractionDigits: 0,
        maximumFractionDigits: 2,
    });
}

/** Formato para el ticket impreso: 2.046.000,00 */
function fmtTicket(n) {
    return Number(n || 0).toLocaleString("es-CO", {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
    }) + " $";
}

function toast(msg, tipo = "success") {
    const c  = document.getElementById("toastContainer");
    const el = document.createElement("div");
    el.className  = `toast-msg ${tipo}`;
    const icon = tipo === "success"
        ? `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" style="width:14px;height:14px;flex-shrink:0"><path d="M20 6L9 17l-5-5"/></svg>`
        : `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" style="width:14px;height:14px;flex-shrink:0"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12" y2="16"/></svg>`;
    el.innerHTML = `${icon}<span>${msg}</span>`;
    c.appendChild(el);
    setTimeout(() => el.remove(), 3200);
}
