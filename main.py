from fastapi import FastAPI, Request, Form, HTTPException, Response, Cookie
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from datetime import date, datetime, timedelta, timezone
import json, hashlib, secrets, os

from database import init_db, get_db, generar_turnos_fijos
from bot import router as bot_router
from mercadopago_service import router as mp_router, crear_link_pago

app = FastAPI(title="Complejo Doble AA")
app.include_router(bot_router)
app.include_router(mp_router)
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")

HORARIOS = ["17", "18", "19", "20", "21", "22", "23"]
CANCHAS = [1, 2]

@app.on_event("startup")
async def startup():
    await init_db()
    if os.getenv("RAILWAY_ENVIRONMENT"):
        threading.Thread(target=_hilo_backups, daemon=True, name="backups").start()

# ─── Copias automáticas ───────────────────────────────────────────────────────
# 1) Cada hora: copia en el volumen (/data/backups/auto), se conservan las últimas 24.
# 2) Todos los días a las 03:00 (hora Argentina): copia a Google Drive, carpeta
#    "BKP Complejo Doble AA". Variables: BACKUP_DRIVE_URL y BACKUP_DRIVE_KEY.
import threading, sqlite3, glob, base64, tempfile, time, logging
from database import DB_PATH

AUTO_BKP_DIR = os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "backups", "auto")
AUTO_BKP_CONSERVAR = 24
_estado_bkp = {"ultima_local": None, "ultima_drive": None, "error_drive": None}

def _copia_sqlite(destino: str):
    src = sqlite3.connect(DB_PATH); dst = sqlite3.connect(destino)
    src.backup(dst); src.close(); dst.close()

def backup_local_auto():
    os.makedirs(AUTO_BKP_DIR, exist_ok=True)
    ts = datetime.now(timezone(timedelta(hours=-3))).strftime("%Y-%m-%d_%H-%M")
    _copia_sqlite(os.path.join(AUTO_BKP_DIR, f"doble_aa_{ts}.db"))
    viejos = sorted(glob.glob(os.path.join(AUTO_BKP_DIR, "doble_aa_*.db")))
    while len(viejos) > AUTO_BKP_CONSERVAR:
        os.remove(viejos.pop(0))
    _estado_bkp["ultima_local"] = ts

def backup_a_drive():
    """Envía una copia de la base a Google Drive. Devuelve (ok, detalle)."""
    import httpx
    url = os.getenv("BACKUP_DRIVE_URL", "").strip()
    clave = os.getenv("BACKUP_DRIVE_KEY", "").strip()
    if not url or not clave:
        return False, "Falta configurar BACKUP_DRIVE_URL / BACKUP_DRIVE_KEY"
    ts = datetime.now(timezone(timedelta(hours=-3))).strftime("%Y-%m-%d_%H-%M")
    tmp = os.path.join(tempfile.gettempdir(), f"complejo_{ts}.db")
    try:
        _copia_sqlite(tmp)
        with open(tmp, "rb") as f:
            datos = base64.b64encode(f.read()).decode()
        r = httpx.post(url, json={"clave": clave, "sistema": "complejo",
                                  "nombre": f"complejo_doble_aa_{ts}.db", "datos": datos},
                       follow_redirects=True, timeout=120)
        resp = r.json()
        if resp.get("ok"):
            _estado_bkp.update(ultima_drive=ts, error_drive=None)
            return True, resp.get("archivo", "")
        _estado_bkp["error_drive"] = resp.get("error", "respuesta inválida")
        return False, _estado_bkp["error_drive"]
    except Exception as e:
        _estado_bkp["error_drive"] = str(e)
        return False, str(e)
    finally:
        try: os.remove(tmp)
        except Exception: pass

def _hilo_backups():
    ultima_hora, ultimo_dia_drive = None, None
    while True:
        ahora = datetime.now(timezone(timedelta(hours=-3)))
        try:
            hora = ahora.strftime("%Y-%m-%d %H")
            if hora != ultima_hora:
                backup_local_auto(); ultima_hora = hora
            hoy = ahora.strftime("%Y-%m-%d")
            if ahora.hour >= 3 and ultimo_dia_drive != hoy:
                ok, det = backup_a_drive()
                logging.warning("Backup a Drive: %s %s", ok, det)
                ultimo_dia_drive = hoy
        except Exception as e:
            logging.error("Error en backup automático: %s", e)
        time.sleep(300)

@app.post("/api/backup/drive")
async def api_backup_drive():
    """Manda ahora una copia a Google Drive."""
    import asyncio
    ok, det = await asyncio.to_thread(backup_a_drive)
    return {"ok": ok, "detalle": det, "estado": _estado_bkp}

@app.get("/api/backup/estado")
async def api_backup_estado():
    archivos = sorted(glob.glob(os.path.join(AUTO_BKP_DIR, "doble_aa_*.db")))
    return {**_estado_bkp, "copias_locales": len(archivos),
            "ultima_copia_local": os.path.basename(archivos[-1]) if archivos else None}

# ─────────────────────────── PÁGINAS ───────────────────────────

@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    return RedirectResponse("/agenda")

@app.get("/agenda", response_class=HTMLResponse)
async def agenda_page(request: Request, semana: str = None):
    if semana is None:
        hoy = hoy_ar()
        # Encontrar el lunes de la semana actual (weekday 0 = lunes)
        dias_desde_lunes = hoy.weekday()
        semana = (hoy - timedelta(days=dias_desde_lunes)).isoformat()
    return templates.TemplateResponse("agenda.html", {
        "request": request,
        "semana": semana,
        "horarios": HORARIOS,
        "canchas": CANCHAS,
        "tarifas": {h: tarifa_para(h) for h in HORARIOS},
        "senia_default": SENIA_DEFAULT,
    })

# Tarifa de la cancha según la hora (como en la ficha: 17 a 19 hs $30.000, 20 a 23 hs $35.000)
SENIA_DEFAULT = 10000
def tarifa_para(hora) -> float:
    try:
        h = int(hora)
    except (TypeError, ValueError):
        return 0
    return 30000 if h <= 19 else 35000

async def registrar_pago(db, reserva_id: int, tipo: str, monto: float, forma_pago: str):
    """Anota un cobro de turno (seña o saldo) con la fecha/hora de hoy y su forma de pago."""
    if not monto:
        return
    forma = "transferencia" if forma_pago == "transferencia" else "efectivo"
    ahora = ahora_ar()
    await db.execute(
        """INSERT INTO pagos_reserva (reserva_id, fecha_pago, hora, tipo, monto, forma_pago)
           VALUES (?,?,?,?,?,?)""",
        (reserva_id, await jornada_actual(db), ahora.strftime("%H:%M"), tipo, float(monto), forma))

@app.get("/bufet", response_class=HTMLResponse)
async def bufet_page(request: Request):
    return templates.TemplateResponse("bufet.html", {"request": request})

@app.get("/bufet/nueva-venta", response_class=HTMLResponse)
async def nueva_venta_page(request: Request):
    return templates.TemplateResponse("nueva_venta.html", {"request": request})

@app.get("/bufet/productos", response_class=HTMLResponse)
async def productos_page(request: Request):
    return templates.TemplateResponse("productos.html", {"request": request})

@app.get("/clientes", response_class=HTMLResponse)
async def clientes_page(request: Request):
    return templates.TemplateResponse("clientes.html", {"request": request})

@app.get("/caja", response_class=HTMLResponse)
async def caja_page(request: Request):
    return templates.TemplateResponse("caja.html", {
        "request": request, "horarios": HORARIOS, "canchas": CANCHAS
    })

@app.get("/configuracion", response_class=HTMLResponse)
async def config_page(request: Request):
    return templates.TemplateResponse("configuracion.html", {"request": request})

@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    return templates.TemplateResponse("login.html", {"request": request})

# ─────────────────────────── API AGENDA ───────────────────────────

@app.get("/api/agenda")
async def get_agenda(semana: str):
    """Devuelve todas las reservas de la semana (martes a domingo)."""
    inicio = date.fromisoformat(semana)
    dias = [(inicio + timedelta(days=i)).isoformat() for i in range(7)]
    db = await get_db()
    try:
        await generar_turnos_fijos(db, inicio, inicio + timedelta(days=6))
        placeholders = ",".join("?" * len(dias))
        async with db.execute(
            f"""SELECT r.*, COALESCE(tf.activo, 0) AS es_fijo
                FROM reservas r LEFT JOIN turnos_fijos tf ON tf.id = r.turno_fijo_id
                WHERE r.fecha IN ({placeholders})""",
            dias
        ) as cur:
            rows = await cur.fetchall()
        reservas = [dict(r) for r in rows]
    finally:
        await db.close()
    return {"dias": dias, "reservas": reservas}

@app.post("/api/reservas")
async def crear_reserva(request: Request):
    data = await request.json()
    fecha = data.get("fecha")
    hora = data.get("hora")
    cancha = data.get("cancha")
    cliente_nombre = data.get("cliente_nombre", "").strip()
    monto_total = float(data.get("monto_total", 0) or 0) or tarifa_para(hora)
    monto_senia = float(data.get("monto_senia", 0) or 0)
    monto_pagado = float(data.get("monto_pagado", 0) or 0)
    # Sin seña ni pago, el turno queda "Reservado"; con seña, "Señado"
    estado = data.get("estado") or ("señado" if monto_senia > 0 else "reservado")
    if estado == "señado" and monto_senia <= 0 and monto_pagado <= 0:
        estado = "reservado"
    notas = data.get("notas", "")
    es_fijo = bool(data.get("turno_fijo"))
    forma_pago = data.get("forma_pago", "efectivo")
    registrar_cobros = data.get("registrar_cobros", True)

    if not all([fecha, hora, cancha, cliente_nombre]):
        raise HTTPException(400, "Datos incompletos")

    db = await get_db()
    try:
        # Si ese día corresponde a un turno fijo, crearlo antes de verificar
        f = date.fromisoformat(fecha)
        await generar_turnos_fijos(db, f, f)
        # Verificar que el turno esté libre
        async with db.execute(
            "SELECT id FROM reservas WHERE fecha=? AND hora=? AND cancha=? AND estado != 'cancelado'",
            (fecha, hora, cancha)
        ) as cur:
            existing = await cur.fetchone()
        if existing:
            raise HTTPException(409, "El turno ya está ocupado")

        # Buscar o crear cliente
        cliente_id = None
        async with db.execute(
            "SELECT id FROM clientes WHERE nombre LIKE ? LIMIT 1",
            (cliente_nombre,)
        ) as cur:
            cl = await cur.fetchone()
        if cl:
            cliente_id = cl["id"]
        else:
            cur = await db.execute(
                "INSERT INTO clientes (nombre) VALUES (?)", (cliente_nombre,)
            )
            cliente_id = cur.lastrowid

        turno_fijo_id = None
        if es_fijo:
            turno_fijo_id = await crear_turno_fijo(
                db, fecha, hora, int(cancha), cliente_id, cliente_nombre, monto_total)

        cur = await db.execute(
            """INSERT INTO reservas (fecha, hora, cancha, cliente_id, cliente_nombre,
               estado, monto_total, monto_senia, monto_pagado, notas, turno_fijo_id)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (fecha, hora, int(cancha), cliente_id, cliente_nombre,
             estado, monto_total, monto_senia, monto_pagado, notas, turno_fijo_id)
        )
        reserva_id = cur.lastrowid
        if registrar_cobros:
            await registrar_pago(db, reserva_id, "seña", monto_senia, forma_pago)
            await registrar_pago(db, reserva_id, "saldo", monto_pagado, forma_pago)
        await db.commit()
    finally:
        await db.close()
    return {"id": reserva_id, "ok": True}


async def crear_turno_fijo(db, fecha, hora, cancha, cliente_id, cliente_nombre, monto_total):
    """Registra un turno fijo semanal a partir de una fecha. Devuelve su id."""
    dia_semana = date.fromisoformat(fecha).weekday()
    async with db.execute(
        """SELECT cliente_nombre FROM turnos_fijos WHERE activo=1 AND dia_semana=?
           AND hora=? AND cancha=?""",
        (dia_semana, str(hora), int(cancha))
    ) as cur:
        otro = await cur.fetchone()
    if otro:
        raise HTTPException(409, f"Ese horario ya es turno fijo de {otro['cliente_nombre']}")
    cur = await db.execute(
        """INSERT INTO turnos_fijos (dia_semana, hora, cancha, cliente_id, cliente_nombre,
           monto_total, desde) VALUES (?,?,?,?,?,?,?)""",
        (dia_semana, str(hora), int(cancha), cliente_id, cliente_nombre,
         float(monto_total or 0), fecha)
    )
    return cur.lastrowid


async def quitar_turno_fijo(db, turno_fijo_id, fecha):
    """Da de baja el turno fijo: se mantiene la reserva de `fecha` y se
    cancelan las de semanas siguientes que no tengan pagos cargados."""
    await db.execute(
        "UPDATE turnos_fijos SET activo=0, hasta=? WHERE id=?", (fecha, turno_fijo_id)
    )
    await db.execute(
        """UPDATE reservas SET estado='cancelado'
           WHERE turno_fijo_id=? AND fecha > ? AND estado IN ('señado','reservado')
           AND COALESCE(monto_senia,0)=0 AND COALESCE(monto_pagado,0)=0""",
        (turno_fijo_id, fecha)
    )


@app.get("/api/turnos-fijos")
async def get_turnos_fijos():
    db = await get_db()
    try:
        async with db.execute(
            "SELECT * FROM turnos_fijos WHERE activo=1 ORDER BY dia_semana, hora, cancha"
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]
    finally:
        await db.close()


@app.put("/api/reservas/{reserva_id}")
async def actualizar_reserva(reserva_id: int, request: Request):
    data = await request.json()
    db = await get_db()
    try:
        async with db.execute("SELECT * FROM reservas WHERE id=?", (reserva_id,)) as cur:
            r = await cur.fetchone()
        if not r:
            raise HTTPException(404, "Reserva no encontrada")

        # Turno fijo: activar o quitar desde esta reserva
        if "turno_fijo" in data:
            quiere_fijo = bool(data.get("turno_fijo"))
            tf_id = r["turno_fijo_id"]
            tf_activo = False
            if tf_id:
                async with db.execute(
                    "SELECT activo FROM turnos_fijos WHERE id=?", (tf_id,)
                ) as cur:
                    tf = await cur.fetchone()
                tf_activo = bool(tf and tf["activo"])
            if quiere_fijo and not tf_activo:
                nuevo_id = await crear_turno_fijo(
                    db, r["fecha"], r["hora"], r["cancha"], r["cliente_id"],
                    data.get("cliente_nombre", r["cliente_nombre"]),
                    data.get("monto_total", r["monto_total"]))
                await db.execute(
                    "UPDATE reservas SET turno_fijo_id=? WHERE id=?", (nuevo_id, reserva_id))
            elif not quiere_fijo and tf_activo:
                await quitar_turno_fijo(db, tf_id, r["fecha"])

        await db.execute(
            """UPDATE reservas SET cliente_nombre=?, estado=?, monto_total=?,
               monto_senia=?, monto_pagado=?, notas=? WHERE id=?""",
            (
                data.get("cliente_nombre", r["cliente_nombre"]),
                data.get("estado", r["estado"]),
                float(data.get("monto_total", r["monto_total"])),
                float(data.get("monto_senia", r["monto_senia"])),
                float(data.get("monto_pagado", r["monto_pagado"])),
                data.get("notas", r["notas"]),
                reserva_id
            )
        )
        # Si se cambió a mano la seña o lo cobrado, la diferencia queda como cobro del día
        forma = data.get("forma_pago", "efectivo")
        if "monto_senia" in data:
            await registrar_pago(db, reserva_id, "seña",
                                 float(data["monto_senia"] or 0) - float(r["monto_senia"] or 0), forma)
        if "monto_pagado" in data:
            await registrar_pago(db, reserva_id, "saldo",
                                 float(data["monto_pagado"] or 0) - float(r["monto_pagado"] or 0), forma)
        await db.commit()
    finally:
        await db.close()
    return {"ok": True}


@app.post("/api/reservas/{reserva_id}/cobrar")
async def cobrar_reserva(reserva_id: int, request: Request):
    """Cobro rápido de un turno.
    accion='senia' → suma una seña (por defecto $10.000) y lo pasa a Señado.
    accion='total' → cobra el saldo (tarifa − seña − cobrado) y lo pasa a Pagado.
    accion='no_vino' → lo marca como No vino (sin cobro)."""
    data = await request.json()
    accion = data.get("accion")
    forma = data.get("forma_pago", "efectivo")
    db = await get_db()
    try:
        async with db.execute("SELECT * FROM reservas WHERE id=?", (reserva_id,)) as cur:
            r = await cur.fetchone()
        if not r:
            raise HTTPException(404, "Reserva no encontrada")
        total = float(r["monto_total"] or 0) or tarifa_para(r["hora"])
        senia, pagado = float(r["monto_senia"] or 0), float(r["monto_pagado"] or 0)
        if accion == "senia":
            monto = _num(data.get("monto")) or SENIA_DEFAULT
            if monto <= 0:
                raise HTTPException(400, "El monto de la seña tiene que ser mayor a 0")
            await db.execute(
                "UPDATE reservas SET monto_senia=?, monto_total=?, estado=CASE WHEN estado='pagado' THEN estado ELSE 'señado' END WHERE id=?",
                (senia + monto, total, reserva_id))
            await registrar_pago(db, reserva_id, "seña", monto, forma)
            cobrado = monto
        elif accion == "total":
            saldo = round(total - senia - pagado, 2)
            if saldo <= 0:
                raise HTTPException(400, "Este turno ya está pago")
            await db.execute("UPDATE reservas SET monto_pagado=?, monto_total=?, estado='pagado' WHERE id=?",
                             (pagado + saldo, total, reserva_id))
            await registrar_pago(db, reserva_id, "saldo", saldo, forma)
            cobrado = saldo
        elif accion == "no_vino":
            await db.execute("UPDATE reservas SET estado='no_vino' WHERE id=?", (reserva_id,))
            cobrado = 0
        else:
            raise HTTPException(400, "Acción inválida")
        await db.commit()
    finally:
        await db.close()
    return {"ok": True, "cobrado": cobrado}

@app.delete("/api/reservas/{reserva_id}")
async def cancelar_reserva(reserva_id: int):
    db = await get_db()
    try:
        await db.execute(
            "UPDATE reservas SET estado='cancelado' WHERE id=?", (reserva_id,)
        )
        await db.commit()
    finally:
        await db.close()
    return {"ok": True}

# ─────────────────────────── API CLIENTES ───────────────────────────

@app.get("/api/clientes")
async def get_clientes(q: str = ""):
    db = await get_db()
    try:
        if q:
            async with db.execute(
                "SELECT * FROM clientes WHERE nombre LIKE ? ORDER BY nombre LIMIT 20",
                (f"%{q}%",)
            ) as cur:
                rows = await cur.fetchall()
        else:
            async with db.execute(
                "SELECT * FROM clientes ORDER BY nombre"
            ) as cur:
                rows = await cur.fetchall()
        return [dict(r) for r in rows]
    finally:
        await db.close()

DIAS_SEMANA = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]

def etiqueta_cliente(es_fijo: bool, visitas_60: int, ultima: str | None, hoy: date) -> str:
    if es_fijo:
        return "fijo"
    if not ultima:
        return "sin_visitas"
    dias = (hoy - date.fromisoformat(ultima)).days
    if visitas_60 >= 3:
        return "habitual"
    if dias <= 60:
        return "ocasional"
    return "inactivo"

@app.get("/api/crm")
async def crm_clientes():
    """Clientes con sus números: visitas, faltas, última y próxima reserva, total pagado y etiqueta."""
    hoy = hoy_ar()
    hoy_s = hoy.isoformat()
    hace60 = (hoy - timedelta(days=60)).isoformat()
    db = await get_db()
    try:
        async with db.execute("""
            SELECT c.id, c.nombre, COALESCE(c.telefono,'') AS telefono, COALESCE(c.notas,'') AS notas,
              SUM(CASE WHEN r.fecha < ? AND r.estado NOT IN ('cancelado','no_vino') THEN 1 ELSE 0 END) AS visitas,
              SUM(CASE WHEN r.fecha < ? AND r.fecha >= ? AND r.estado NOT IN ('cancelado','no_vino') THEN 1 ELSE 0 END) AS visitas_60,
              SUM(CASE WHEN r.estado = 'no_vino' THEN 1 ELSE 0 END) AS faltas,
              MAX(CASE WHEN r.fecha < ? AND r.estado NOT IN ('cancelado','no_vino') THEN r.fecha END) AS ultima,
              MIN(CASE WHEN r.fecha >= ? AND r.estado NOT IN ('cancelado','no_vino') THEN r.fecha END) AS proxima,
              SUM(CASE WHEN r.estado != 'cancelado'
                       THEN COALESCE(r.monto_senia,0) + COALESCE(r.monto_pagado,0) ELSE 0 END) AS total_pagado
            FROM clientes c LEFT JOIN reservas r ON r.cliente_id = c.id
            GROUP BY c.id ORDER BY c.nombre COLLATE NOCASE
        """, (hoy_s, hoy_s, hace60, hoy_s, hoy_s)) as cur:
            filas = [dict(r) for r in await cur.fetchall()]
        async with db.execute(
            "SELECT cliente_id, dia_semana, hora, cancha FROM turnos_fijos WHERE activo=1"
        ) as cur:
            fijos = {}
            for t in await cur.fetchall():
                fijos.setdefault(t["cliente_id"], []).append(
                    f"{DIAS_SEMANA[int(t['dia_semana'])]} {t['hora']} hs · Cancha {t['cancha']}")
    finally:
        await db.close()
    for f in filas:
        for k in ("visitas", "visitas_60", "faltas", "total_pagado"):
            f[k] = f[k] or 0
        f["turnos_fijos"] = fijos.get(f["id"], [])
        f["dias_sin_venir"] = (hoy - date.fromisoformat(f["ultima"])).days if f["ultima"] else None
        f["etiqueta"] = etiqueta_cliente(bool(f["turnos_fijos"]), f["visitas_60"], f["ultima"], hoy)
    return {"hoy": hoy_s, "clientes": filas}

@app.delete("/api/clientes/{cliente_id}")
async def borrar_cliente(cliente_id: int):
    """Solo se pueden borrar clientes que nunca reservaron (por ejemplo, contactos cargados de más)."""
    db = await get_db()
    try:
        async with db.execute("SELECT COUNT(*) FROM reservas WHERE cliente_id=?", (cliente_id,)) as cur:
            if (await cur.fetchone())[0]:
                raise HTTPException(400, "El cliente tiene reservas: no se puede borrar")
        await db.execute("DELETE FROM clientes WHERE id=?", (cliente_id,))
        await db.commit()
    finally:
        await db.close()
    return {"ok": True}

@app.get("/api/clientes/{cliente_id}/historial")
async def historial_cliente(cliente_id: int):
    db = await get_db()
    try:
        async with db.execute(
            "SELECT * FROM clientes WHERE id=?", (cliente_id,)
        ) as cur:
            cliente = await cur.fetchone()
        if not cliente:
            raise HTTPException(404, "Cliente no encontrado")
        async with db.execute(
            "SELECT * FROM reservas WHERE cliente_id=? ORDER BY fecha DESC, hora DESC LIMIT 50",
            (cliente_id,)
        ) as cur:
            reservas = await cur.fetchall()
        return {
            "cliente": dict(cliente),
            "reservas": [dict(r) for r in reservas]
        }
    finally:
        await db.close()

@app.post("/api/clientes")
async def crear_cliente(request: Request):
    data = await request.json()
    nombre = data.get("nombre", "").strip()
    if not nombre:
        raise HTTPException(400, "Nombre requerido")
    db = await get_db()
    try:
        cur = await db.execute(
            "INSERT INTO clientes (nombre, telefono, notas) VALUES (?,?,?)",
            (nombre, data.get("telefono",""), data.get("notas",""))
        )
        await db.commit()
        return {"id": cur.lastrowid, "ok": True}
    finally:
        await db.close()

@app.put("/api/clientes/{cliente_id}")
async def actualizar_cliente(cliente_id: int, request: Request):
    data = await request.json()
    db = await get_db()
    try:
        await db.execute(
            "UPDATE clientes SET nombre=?, telefono=?, notas=? WHERE id=?",
            (data.get("nombre"), data.get("telefono",""), data.get("notas",""), cliente_id)
        )
        await db.commit()
    finally:
        await db.close()
    return {"ok": True}

# ─────────────────────────── API BUFET ───────────────────────────

@app.get("/api/productos")
async def get_productos():
    db = await get_db()
    try:
        async with db.execute(
            "SELECT * FROM productos WHERE activo=1 ORDER BY categoria, nombre"
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]
    finally:
        await db.close()

def ahora_ar() -> datetime:
    """Hora de Argentina (UTC-3, sin horario de verano)."""
    return datetime.now(timezone(timedelta(hours=-3)))

def hoy_ar_str() -> str:
    return ahora_ar().strftime("%d/%m/%Y")

def hoy_ar() -> date:
    """Fecha de hoy en Argentina (el servidor está en hora UTC: de 21 a 24 hs ya sería 'mañana')."""
    return ahora_ar().date()

def _num(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default

@app.get("/api/productos/siguiente-codigo")
async def siguiente_codigo():
    db = await get_db()
    try:
        async with db.execute("SELECT seq FROM sqlite_sequence WHERE name='productos'") as cur:
            row = await cur.fetchone()
        if row is None:
            async with db.execute("SELECT COALESCE(MAX(id),0) FROM productos") as cur:
                row = await cur.fetchone()
        return {"codigo": str((row[0] or 0) + 1).zfill(6)}
    finally:
        await db.close()

@app.get("/api/productos/rubros")
async def rubros_productos():
    db = await get_db()
    try:
        async with db.execute(
            "SELECT DISTINCT categoria FROM productos WHERE activo=1 AND COALESCE(categoria,'')!='' ORDER BY categoria"
        ) as cur:
            return [r[0] for r in await cur.fetchall()]
    finally:
        await db.close()

@app.get("/api/productos/proveedores")
async def proveedores_productos():
    db = await get_db()
    try:
        async with db.execute(
            "SELECT DISTINCT proveedor FROM productos WHERE activo=1 AND COALESCE(proveedor,'')!='' ORDER BY proveedor"
        ) as cur:
            return [r[0] for r in await cur.fetchall()]
    finally:
        await db.close()

@app.post("/api/productos")
async def crear_producto(request: Request):
    data = await request.json()
    nombre = (data.get("nombre") or "").strip()
    if not nombre:
        raise HTTPException(400, "Falta la descripción")
    db = await get_db()
    try:
        cur = await db.execute(
            """INSERT INTO productos (nombre, categoria, precio, stock, precio_compra, proveedor,
               stock_minimo, fecha_actualizacion, fecha_control_stock)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (nombre, (data.get("categoria") or "otro").strip(),
             _num(data.get("precio")), int(_num(data.get("stock"))),
             _num(data.get("precio_compra")), (data.get("proveedor") or "").strip(),
             int(_num(data.get("stock_minimo"))),
             data.get("fecha_actualizacion") or hoy_ar_str(),
             data.get("fecha_control_stock") or "")
        )
        await db.commit()
        return {"id": cur.lastrowid, "codigo": str(cur.lastrowid).zfill(6), "ok": True}
    finally:
        await db.close()

@app.put("/api/productos/{producto_id}")
async def actualizar_producto(producto_id: int, request: Request):
    """Actualiza solo los campos enviados. `ajuste_stock` suma/resta al stock actual.
    Si cambia algún precio y no se manda la fecha, se pone la de hoy."""
    data = await request.json()
    db = await get_db()
    try:
        async with db.execute("SELECT * FROM productos WHERE id=?", (producto_id,)) as cur:
            p = await cur.fetchone()
        if not p:
            raise HTTPException(404, "Producto no encontrado")
        p = dict(p)
        nuevo = dict(p)
        for campo in ["nombre", "categoria", "proveedor", "fecha_actualizacion", "fecha_control_stock"]:
            if campo in data and data[campo] is not None:
                nuevo[campo] = str(data[campo]).strip()
        for campo in ["precio", "precio_compra"]:
            if campo in data:
                nuevo[campo] = _num(data[campo], p[campo] or 0)
        for campo in ["stock", "stock_minimo", "activo"]:
            if campo in data:
                nuevo[campo] = int(_num(data[campo], p[campo] or 0))
        if "ajuste_stock" in data:
            nuevo["stock"] = (nuevo["stock"] or 0) + int(_num(data["ajuste_stock"]))
        if not nuevo["nombre"]:
            raise HTTPException(400, "Falta la descripción")
        cambio_precio = (nuevo["precio"] != p["precio"] or
                         (nuevo["precio_compra"] or 0) != (p["precio_compra"] or 0))
        if cambio_precio and "fecha_actualizacion" not in data:
            nuevo["fecha_actualizacion"] = hoy_ar_str()
        await db.execute(
            """UPDATE productos SET nombre=?, categoria=?, precio=?, stock=?, activo=?,
               precio_compra=?, proveedor=?, stock_minimo=?, fecha_actualizacion=?,
               fecha_control_stock=? WHERE id=?""",
            (nuevo["nombre"], nuevo["categoria"] or "otro", nuevo["precio"], nuevo["stock"],
             nuevo["activo"], nuevo["precio_compra"] or 0, nuevo["proveedor"] or "",
             nuevo["stock_minimo"] or 0, nuevo["fecha_actualizacion"] or "",
             nuevo["fecha_control_stock"] or "", producto_id)
        )
        await db.commit()
    finally:
        await db.close()
    return {"ok": True, "producto": nuevo, "hora": ahora_ar().strftime("%H:%M")}

@app.delete("/api/productos/{producto_id}")
async def eliminar_producto(producto_id: int):
    """Da de baja el producto (no se borra para no perder el historial de ventas)."""
    db = await get_db()
    try:
        await db.execute("UPDATE productos SET activo=0 WHERE id=?", (producto_id,))
        await db.commit()
    finally:
        await db.close()
    return {"ok": True}

@app.post("/api/ventas")
async def registrar_venta(request: Request):
    data = await request.json()
    items = data.get("items", [])
    forma_pago = data.get("forma_pago", "efectivo")
    if not items:
        raise HTTPException(400, "Sin items")
    db = await get_db()
    try:
        fecha = await fecha_de_cobro(db, data.get("fecha"))
        # Ticket que agrupa la venta (el total se completa al final)
        cur = await db.execute(
            "INSERT INTO tickets (fecha, hora, forma_pago, total, efectivo_recibido, notas) VALUES (?,?,?,0,?,?)",
            (fecha, ahora_ar().strftime("%H:%M"), forma_pago,
             _num(data.get("efectivo_recibido")), (data.get("notas") or "").strip())
        )
        ticket_numero = cur.lastrowid
        total_ticket = 0.0
        for item in items:
            pid = item.get("producto_id")
            qty = int(item.get("cantidad", 1))
            nombre_custom = item.get("nombre", "")
            precio_custom = item.get("precio")

            if pid:
                async with db.execute("SELECT * FROM productos WHERE id=?", (pid,)) as cur:
                    prod = await cur.fetchone()
                if prod:
                    precio = float(precio_custom) if precio_custom is not None else prod["precio"]
                    nombre = nombre_custom or prod["nombre"]
                    # Descontar stock si corresponde
                    if prod["stock"] > 0:
                        await db.execute(
                            "UPDATE productos SET stock = MAX(0, stock-?) WHERE id=?",
                            (qty, pid)
                        )
                else:
                    precio = float(precio_custom) if precio_custom else 0
                    nombre = nombre_custom
            else:
                # Producto libre (sin id en DB)
                precio = float(precio_custom) if precio_custom else 0
                nombre = nombre_custom

            total = precio * qty
            total_ticket += total
            await db.execute(
                """INSERT INTO ventas_bufet
                   (fecha, producto_id, producto_nombre, cantidad, precio_unitario, total, ticket_numero)
                   VALUES (?,?,?,?,?,?,?)""",
                (fecha, pid, nombre, qty, precio, total, ticket_numero)
            )
        # Cuánto entra en efectivo y cuánto por transferencia
        if forma_pago == "mixto":
            m_ef = min(max(_num(data.get("monto_efectivo")), 0), total_ticket)
            m_tr = total_ticket - m_ef
        elif forma_pago == "efectivo":
            m_ef, m_tr = total_ticket, 0
        else:   # transferencia (o débito de tickets viejos)
            m_ef, m_tr = 0, total_ticket
        await db.execute(
            "UPDATE tickets SET total=?, monto_efectivo=?, monto_transferencia=? WHERE numero=?",
            (total_ticket, m_ef, m_tr, ticket_numero)
        )
        await db.commit()
    finally:
        await db.close()
    return {"ok": True, "ticket": ticket_numero}


def _fmt_ar(n) -> str:
    """1234.5 -> '1.234,50'"""
    try:
        return f"{float(n):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    except (TypeError, ValueError):
        return "0,00"

templates.env.filters["ar"] = _fmt_ar

FORMAS_PAGO = {"efectivo": "Efectivo", "transferencia": "Transferencia", "mixto": "Mixto", "debito": "Débito"}

@app.get("/tickets", response_class=HTMLResponse)
async def tickets_page(request: Request):
    db = await get_db()
    try:
        hoy = date.fromisoformat(await jornada_actual(db))
    finally:
        await db.close()
    return templates.TemplateResponse("tickets.html", {
        "request": request, "fecha": hoy.isoformat(), "fecha_ar": hoy.strftime("%d/%m/%Y")
    })

@app.get("/api/tickets")
async def tickets_del_dia():
    """Tickets de la jornada abierta, del más nuevo al más viejo."""
    db = await get_db()
    try:
        fecha = await jornada_actual(db)
        async with db.execute(
            "SELECT * FROM tickets WHERE fecha=? ORDER BY numero DESC", (fecha,)
        ) as cur:
            tickets = [dict(r) for r in await cur.fetchall()]
        for t in tickets:
            async with db.execute(
                "SELECT producto_nombre, cantidad FROM ventas_bufet WHERE ticket_numero=? ORDER BY id",
                (t["numero"],)
            ) as cur:
                t["items"] = [dict(r) for r in await cur.fetchall()]
            t["forma_pago_txt"] = FORMAS_PAGO.get(t["forma_pago"], (t["forma_pago"] or "").capitalize())
    finally:
        await db.close()
    return {"fecha": fecha, "tickets": tickets, "total": sum(t["total"] or 0 for t in tickets)}

@app.get("/ticket/{numero}", response_class=HTMLResponse)
async def ver_ticket(request: Request, numero: int):
    db = await get_db()
    try:
        async with db.execute("SELECT * FROM tickets WHERE numero=?", (numero,)) as cur:
            t = await cur.fetchone()
        if not t:
            return HTMLResponse("<h2>Ticket no encontrado</h2>", status_code=404)
        async with db.execute(
            "SELECT * FROM ventas_bufet WHERE ticket_numero=? ORDER BY id", (numero,)
        ) as cur:
            items = [dict(r) for r in await cur.fetchall()]
    finally:
        await db.close()
    t = dict(t)
    y, m, d = t["fecha"].split("-")
    t["fecha_ar"] = f"{d}/{m}/{y}"
    t["forma_pago_txt"] = FORMAS_PAGO.get(t["forma_pago"], (t["forma_pago"] or "Efectivo").capitalize())
    t["vuelto"] = (t["efectivo_recibido"] or 0) - t["total"] if t["forma_pago"] == "efectivo" else 0
    return templates.TemplateResponse("ticket.html", {"request": request, "ticket": t, "items": items})

@app.get("/api/ventas")
async def get_ventas(fecha: str = None):
    if not fecha:
        fecha = hoy_ar().isoformat()
    db = await get_db()
    try:
        async with db.execute(
            "SELECT * FROM ventas_bufet WHERE fecha=? ORDER BY creado_en DESC",
            (fecha,)
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]
    finally:
        await db.close()

# ─────────────────────────── API CONFIGURACIÓN ───────────────────────────

def hash_clave(clave: str) -> str:
    return hashlib.sha256(clave.encode()).hexdigest()

@app.get("/api/configuracion")
async def get_configuracion():
    db = await get_db()
    try:
        async with db.execute("SELECT clave, valor FROM configuracion") as cur:
            rows = await cur.fetchall()
        return {r["clave"]: r["valor"] for r in rows}
    finally:
        await db.close()

@app.post("/api/configuracion")
async def set_configuracion(request: Request):
    data = await request.json()
    db = await get_db()
    try:
        for clave, valor in data.items():
            await db.execute(
                "INSERT INTO configuracion (clave, valor) VALUES (?,?) ON CONFLICT(clave) DO UPDATE SET valor=excluded.valor",
                (clave, str(valor))
            )
        await db.commit()
    finally:
        await db.close()
    return {"ok": True}

@app.post("/api/configuracion/probar-mp")
async def probar_mp(request: Request):
    data = await request.json()
    token = data.get("token", "")
    if not token:
        return {"ok": False, "error": "Token vacío"}
    import httpx
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            res = await client.get(
                "https://api.mercadopago.com/v1/account",
                headers={"Authorization": f"Bearer {token}"}
            )
        if res.status_code == 200:
            info = res.json()
            return {"ok": True, "email": info.get("email", ""), "id": info.get("id", "")}
        return {"ok": False, "error": f"Token inválido (HTTP {res.status_code})"}
    except Exception as e:
        return {"ok": False, "error": str(e)}

# ─── Operadores ───────────────────────────────────────────────────────────────

SECCIONES = ["agenda", "nueva_venta", "productos", "bufet", "clientes", "caja", "configuracion"]

@app.get("/api/operadores")
async def get_operadores():
    db = await get_db()
    try:
        async with db.execute(
            "SELECT id, nombre, apellido, email, es_admin, permisos, activo FROM operadores ORDER BY nombre"
        ) as cur:
            rows = await cur.fetchall()
        result = []
        for r in rows:
            op = dict(r)
            try:
                op["permisos"] = json.loads(op["permisos"] or "[]")
            except Exception:
                op["permisos"] = []
            result.append(op)
        return result
    finally:
        await db.close()

@app.post("/api/operadores")
async def crear_operador(request: Request):
    data = await request.json()
    nombre = data.get("nombre","").strip()
    email  = data.get("email","").strip()
    clave  = data.get("clave","")
    if not nombre or not email or not clave:
        raise HTTPException(400, "Nombre, email y clave son obligatorios")
    permisos = json.dumps(data.get("permisos", []))
    db = await get_db()
    try:
        cur = await db.execute(
            "INSERT INTO operadores (nombre, apellido, email, clave_hash, es_admin, permisos) VALUES (?,?,?,?,?,?)",
            (nombre, data.get("apellido",""), email, hash_clave(clave),
             int(data.get("es_admin", 0)), permisos)
        )
        await db.commit()
        return {"id": cur.lastrowid, "ok": True}
    except Exception as e:
        raise HTTPException(400, "Email ya existe") from e
    finally:
        await db.close()

@app.put("/api/operadores/{op_id}")
async def actualizar_operador(op_id: int, request: Request):
    data = await request.json()
    db = await get_db()
    try:
        async with db.execute("SELECT * FROM operadores WHERE id=?", (op_id,)) as cur:
            op = await cur.fetchone()
        if not op:
            raise HTTPException(404, "Operador no encontrado")
        permisos = json.dumps(data.get("permisos", json.loads(op["permisos"] or "[]")))
        nueva_clave = data.get("clave")
        clave_hash = hash_clave(nueva_clave) if nueva_clave else op["clave_hash"]
        await db.execute(
            """UPDATE operadores SET nombre=?, apellido=?, email=?, clave_hash=?,
               es_admin=?, permisos=?, activo=? WHERE id=?""",
            (data.get("nombre", op["nombre"]), data.get("apellido", op["apellido"]),
             data.get("email", op["email"]), clave_hash,
             int(data.get("es_admin", op["es_admin"])), permisos,
             int(data.get("activo", op["activo"])), op_id)
        )
        await db.commit()
    finally:
        await db.close()
    return {"ok": True}

@app.delete("/api/operadores/{op_id}")
async def eliminar_operador(op_id: int):
    db = await get_db()
    try:
        await db.execute("UPDATE operadores SET activo=0 WHERE id=?", (op_id,))
        await db.commit()
    finally:
        await db.close()
    return {"ok": True}

@app.post("/api/login")
async def login(request: Request, response: Response):
    data = await request.json()
    email = data.get("email","").strip()
    clave = data.get("clave","")
    db = await get_db()
    try:
        async with db.execute(
            "SELECT * FROM operadores WHERE email=? AND activo=1", (email,)
        ) as cur:
            op = await cur.fetchone()
        if not op or op["clave_hash"] != hash_clave(clave):
            raise HTTPException(401, "Email o clave incorrectos")
        # Token de sesión simple
        token = secrets.token_hex(32)
        # Guardarlo en config como sesión activa (simple, suficiente para uso interno)
        await db.execute(
            "INSERT INTO configuracion (clave, valor) VALUES (?,?) ON CONFLICT(clave) DO UPDATE SET valor=excluded.valor",
            (f"sesion_{token}", str(op["id"]))
        )
        await db.commit()
        response.set_cookie("session", token, httponly=True, max_age=86400*7)
        return {"ok": True, "nombre": op["nombre"], "es_admin": op["es_admin"]}
    finally:
        await db.close()

@app.post("/api/logout")
async def logout(request: Request, response: Response):
    token = request.cookies.get("session","")
    if token:
        db = await get_db()
        try:
            await db.execute("DELETE FROM configuracion WHERE clave=?", (f"sesion_{token}",))
            await db.commit()
        finally:
            await db.close()
    response.delete_cookie("session")
    return {"ok": True}

# ─────────────────────────── API CAJA / REPORTES ───────────────────────────

# Ítem vendido que es un cobro de cancha (producto del rubro CANCHA)
ES_CANCHA = ("UPPER(COALESCE((SELECT p.categoria FROM productos p WHERE p.id = v.producto_id), '')) = 'CANCHA'")

@app.get("/api/caja")
async def resumen_caja(fecha: str = None):
    db = await get_db()
    try:
        if not fecha:
            fecha = await jornada_actual(db)
        # Ingresos canchas del día
        async with db.execute(
            """SELECT COUNT(*) as total_reservas,
               SUM(monto_pagado) as cobrado,
               SUM(monto_senia) as senias,
               SUM(CASE WHEN estado='pagado' THEN 1 ELSE 0 END) as pagados,
               SUM(CASE WHEN estado='señado' THEN 1 ELSE 0 END) as seniados,
               SUM(CASE WHEN estado='no_vino' THEN 1 ELSE 0 END) as no_vinieron
               FROM reservas WHERE fecha=? AND estado != 'cancelado'""",
            (fecha,)
        ) as cur:
            canchas = dict(await cur.fetchone())

        # Lo facturado con productos del rubro CANCHA (CANCHA, SEÑA CANCHA) va a canchas
        async with db.execute(
            f"SELECT SUM(total) FROM ventas_bufet v WHERE fecha=? AND {ES_CANCHA}", (fecha,)
        ) as cur:
            ventas_cancha = (await cur.fetchone())[0] or 0
        # Cobros de turnos (señas y saldos) hechos ESE día, por forma de pago
        async with db.execute(
            """SELECT COALESCE(SUM(monto),0) AS total,
                      COALESCE(SUM(CASE WHEN forma_pago='efectivo' THEN monto ELSE 0 END),0) AS efectivo,
                      COALESCE(SUM(CASE WHEN forma_pago='transferencia' THEN monto ELSE 0 END),0) AS transferencia
               FROM pagos_reserva WHERE fecha_pago=?""", (fecha,)
        ) as cur:
            pr = dict(await cur.fetchone())
        canchas["cobrado_reservas"] = pr["total"]
        canchas["cobrado_ventas"] = ventas_cancha
        canchas["cobrado"] = pr["total"] + ventas_cancha

        # Ingresos bufet del día (sin los cobros de cancha)
        async with db.execute(
            f"""SELECT COUNT(*) as total_ventas, SUM(total) as total_bufet,
               SUM(cantidad) as total_items FROM ventas_bufet v WHERE fecha=? AND NOT {ES_CANCHA}""",
            (fecha,)
        ) as cur:
            bufet = dict(await cur.fetchone())

        # Lo facturado en el día separado en efectivo y transferencia (los mixtos se reparten)
        # (si un ticket no tiene el reparto guardado, se usa su forma de pago)
        sin_reparto = "COALESCE(monto_efectivo,0)=0 AND COALESCE(monto_transferencia,0)=0"
        async with db.execute(
            f"""SELECT
                 COALESCE(SUM(CASE WHEN {sin_reparto} THEN (CASE WHEN forma_pago='efectivo' THEN total ELSE 0 END)
                                   ELSE monto_efectivo END),0),
                 COALESCE(SUM(CASE WHEN {sin_reparto} THEN (CASE WHEN forma_pago='efectivo' THEN 0 ELSE total END)
                                   ELSE monto_transferencia END),0),
                 COALESCE(SUM(CASE WHEN forma_pago='mixto' THEN 1 ELSE 0 END),0)
               FROM tickets WHERE fecha=?""",
            (fecha,)
        ) as cur:
            efectivo, transferencia, mixtos = await cur.fetchone()
        efectivo += pr["efectivo"]
        transferencia += pr["transferencia"]

        # Pendiente de cobro de los turnos del día (tarifa − seña − cobrado)
        # (no se suman semanas futuras: los turnos fijos las generan solas y inflarían el número)
        async with db.execute(
            """SELECT SUM(monto_total - COALESCE(monto_senia,0) - COALESCE(monto_pagado,0)) as pendiente
               FROM reservas WHERE fecha = ? AND estado IN ('señado','reservado') AND monto_total > 0""",
            (fecha,)
        ) as cur:
            row = await cur.fetchone()
            pendiente = row["pendiente"] or 0

        # Top 5 productos del día
        async with db.execute(
            f"""SELECT producto_nombre, SUM(cantidad) as qty, SUM(total) as total
               FROM ventas_bufet v WHERE fecha=? AND NOT {ES_CANCHA}
               GROUP BY producto_nombre ORDER BY total DESC LIMIT 5""",
            (fecha,)
        ) as cur:
            top_productos = [dict(r) for r in await cur.fetchall()]

        # Gastos del día (remis, etc.)
        async with db.execute(
            """SELECT COALESCE(SUM(monto),0) AS total,
                      COALESCE(SUM(CASE WHEN forma_pago='efectivo' THEN monto ELSE 0 END),0) AS efectivo,
                      COUNT(*) AS cantidad
               FROM gastos WHERE fecha=?""", (fecha,)
        ) as cur:
            gastos = dict(await cur.fetchone())

    finally:
        await db.close()

    total_dia = (canchas.get("cobrado") or 0) + (bufet.get("total_bufet") or 0)
    return {
        "fecha": fecha,
        "gastos": gastos,
        "neto_dia": total_dia - gastos["total"],
        "canchas": canchas,
        "bufet": bufet,
        "pendiente_cobro": pendiente,
        "top_productos": top_productos,
        "pagos": {"efectivo": efectivo, "transferencia": transferencia, "mp": transferencia,
                  "mixtos": mixtos},
        "total_dia": total_dia
    }

# ─── Gastos (plata que sale de la caja: remis, etc.) ───

@app.get("/api/gastos")
async def get_gastos(fecha: str = None):
    db = await get_db()
    try:
        if not fecha:
            fecha = await jornada_actual(db)
        async with db.execute(
            "SELECT * FROM gastos WHERE fecha=? ORDER BY hora, id", (fecha,)
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]
    finally:
        await db.close()

@app.post("/api/gastos")
async def crear_gasto(request: Request):
    data = await request.json()
    concepto = (data.get("concepto") or "").strip()
    monto = _num(data.get("monto"))
    if not concepto:
        raise HTTPException(400, "Elegí un concepto")
    if monto <= 0:
        raise HTTPException(400, "El monto tiene que ser mayor a 0")
    forma_pago = "transferencia" if data.get("forma_pago") == "transferencia" else "efectivo"
    ahora = ahora_ar()
    db = await get_db()
    try:
        fecha = data.get("fecha") or await jornada_actual(db)
        cur = await db.execute(
            "INSERT INTO gastos (fecha, hora, concepto, monto, forma_pago, detalle) VALUES (?,?,?,?,?,?)",
            (fecha, ahora.strftime("%H:%M"), concepto, monto, forma_pago,
             (data.get("detalle") or "").strip())
        )
        await db.commit()
        return {"ok": True, "id": cur.lastrowid}
    finally:
        await db.close()

@app.delete("/api/gastos/{gasto_id}")
async def borrar_gasto(gasto_id: int):
    db = await get_db()
    try:
        await db.execute("DELETE FROM gastos WHERE id=?", (gasto_id,))
        await db.commit()
    finally:
        await db.close()
    return {"ok": True}

@app.get("/api/gastos/conceptos")
async def get_conceptos_gasto():
    db = await get_db()
    try:
        async with db.execute(
            "SELECT id, nombre FROM conceptos_gasto WHERE activo=1 ORDER BY nombre COLLATE NOCASE"
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]
    finally:
        await db.close()

@app.post("/api/gastos/conceptos")
async def crear_concepto_gasto(request: Request):
    data = await request.json()
    nombre = " ".join((data.get("nombre") or "").split())
    if not nombre:
        raise HTTPException(400, "Escribí el nombre del concepto")
    db = await get_db()
    try:
        # Si ya existía (aunque se haya quitado), se vuelve a activar
        await db.execute(
            """INSERT INTO conceptos_gasto (nombre, activo) VALUES (?,1)
               ON CONFLICT(nombre) DO UPDATE SET activo=1""", (nombre,)
        )
        await db.commit()
    finally:
        await db.close()
    return {"ok": True, "nombre": nombre}

@app.delete("/api/gastos/conceptos/{concepto_id}")
async def quitar_concepto_gasto(concepto_id: int):
    # Se desactiva (no se borra) para que los gastos ya cargados conserven su concepto
    db = await get_db()
    try:
        await db.execute("UPDATE conceptos_gasto SET activo=0 WHERE id=?", (concepto_id,))
        await db.commit()
    finally:
        await db.close()
    return {"ok": True}

# ─── Arqueo de billetes (conteo del efectivo en caja, uno por día) ───
DENOMINACIONES = [20000, 10000, 2000, 1000, 500, 200, 100, 50]

@app.get("/api/arqueo")
async def get_arqueo(fecha: str):
    db = await get_db()
    try:
        async with db.execute("SELECT valor FROM configuracion WHERE clave=?", (f"arqueo_{fecha}",)) as cur:
            row = await cur.fetchone()
    finally:
        await db.close()
    try:
        conteo = json.loads(row["valor"]) if row else {}
    except Exception:
        conteo = {}
    return {"fecha": fecha, "denominaciones": DENOMINACIONES,
            "conteo": {str(d): int(conteo.get(str(d), 0) or 0) for d in DENOMINACIONES}}

@app.post("/api/arqueo")
async def guardar_arqueo(request: Request):
    data = await request.json()
    fecha = data.get("fecha") or ahora_ar().date().isoformat()
    conteo = {str(d): max(0, int(_num((data.get("conteo") or {}).get(str(d))))) for d in DENOMINACIONES}
    db = await get_db()
    try:
        await db.execute(
            "INSERT INTO configuracion (clave, valor) VALUES (?,?) ON CONFLICT(clave) DO UPDATE SET valor=excluded.valor",
            (f"arqueo_{fecha}", json.dumps(conteo))
        )
        await db.commit()
    finally:
        await db.close()
    return {"ok": True, "total": sum(int(k) * v for k, v in conteo.items())}

# ─── Cierre de caja y reporte del día ───

SQL_CIERRES = """CREATE TABLE IF NOT EXISTS cierres_de_caja (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fecha TEXT NOT NULL,
    hora TEXT DEFAULT '',
    datos TEXT NOT NULL,
    creado_en TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)"""

async def _db_cierres():
    """Conexión a la base asegurando que exista la tabla de cierres."""
    db = await get_db()
    await db.execute(SQL_CIERRES)
    return db

# La jornada no termina a las 00:00: el complejo cierra de madrugada.
# Lo que se cobra hasta que se toca "Cerrar caja" es de la jornada que se está cerrando;
# después del cierre, todo va a la jornada siguiente (la caja arranca de cero).
HORA_CORTE_JORNADA = 6   # antes de las 6 am todavía es la jornada del día anterior

async def _caja_cerrada(db, fecha: str) -> bool:
    await db.execute(SQL_CIERRES)
    async with db.execute("SELECT 1 FROM cierres_de_caja WHERE fecha=? LIMIT 1", (fecha,)) as cur:
        return await cur.fetchone() is not None

async def jornada_actual(db) -> str:
    """Fecha (YYYY-MM-DD) de la jornada de caja abierta en este momento."""
    d = (ahora_ar() - timedelta(hours=HORA_CORTE_JORNADA)).date()
    for _ in range(7):
        if not await _caja_cerrada(db, d.isoformat()):
            break
        d += timedelta(days=1)
    return d.isoformat()

async def fecha_de_cobro(db, fecha: str | None = None) -> str:
    """Jornada a la que va un cobro: la abierta, salvo que se pida un día anterior todavía sin cerrar."""
    actual = await jornada_actual(db)
    if not fecha or fecha > actual or await _caja_cerrada(db, fecha):
        return actual
    return fecha

@app.get("/api/caja/jornada")
async def api_jornada():
    db = await get_db()
    try:
        return {"fecha": await jornada_actual(db)}
    finally:
        await db.close()

async def _armar_reporte(fecha: str) -> dict:
    """Junta todo lo del día: ingresos, gastos y conteo de billetes."""
    resumen = await resumen_caja(fecha)
    gastos = await get_gastos(fecha)
    arq = await get_arqueo(fecha)
    conteo = arq["conteo"]
    total_billetes = sum(int(k) * v for k, v in conteo.items())
    efectivo_ventas = resumen["pagos"]["efectivo"] or 0
    gastos_efectivo = resumen["gastos"]["efectivo"] or 0
    efectivo_sistema = efectivo_ventas - gastos_efectivo
    return {
        "fecha": fecha,
        "canchas": resumen["canchas"].get("cobrado") or 0,
        "bufet": resumen["bufet"].get("total_bufet") or 0,
        "total_dia": resumen["total_dia"],
        "mp": resumen["pagos"]["transferencia"] or 0,
        "efectivo_ventas": efectivo_ventas,
        "gastos": gastos,
        "gastos_total": resumen["gastos"]["total"] or 0,
        "gastos_efectivo": gastos_efectivo,
        "neto_dia": resumen["neto_dia"],
        "efectivo_sistema": efectivo_sistema,
        "conteo": [{"den": d, "cant": conteo.get(str(d), 0)} for d in DENOMINACIONES],
        "total_billetes": total_billetes,
        "diferencia": total_billetes - efectivo_sistema,
    }

@app.post("/api/caja/cerrar")
async def cerrar_caja(request: Request):
    """Guarda el cierre del día (con el conteo de billetes) y deja el contador en cero."""
    data = await request.json()
    fecha = data.get("fecha")
    if not fecha:
        db = await get_db()
        try:
            fecha = await jornada_actual(db)
        finally:
            await db.close()
    reporte = await _armar_reporte(fecha)
    hora = ahora_ar().strftime("%H:%M")
    reporte["hora_cierre"] = hora
    db = await _db_cierres()
    try:
        cur = await db.execute(
            "INSERT INTO cierres_de_caja (fecha, hora, datos) VALUES (?,?,?)",
            (fecha, hora, json.dumps(reporte))
        )
        cierre_id = cur.lastrowid
        # El contador vuelve a cero (el conteo queda guardado en el cierre)
        await db.execute(
            "INSERT INTO configuracion (clave, valor) VALUES (?,?) ON CONFLICT(clave) DO UPDATE SET valor=excluded.valor",
            (f"arqueo_{fecha}", json.dumps({str(d): 0 for d in DENOMINACIONES}))
        )
        await db.commit()
        siguiente = await jornada_actual(db)
    finally:
        await db.close()
    return {"ok": True, "id": cierre_id, "hora": hora, "siguiente": siguiente}

@app.get("/api/caja/cierre")
async def ultimo_cierre(fecha: str):
    db = await _db_cierres()
    try:
        async with db.execute(
            "SELECT id, hora FROM cierres_de_caja WHERE fecha=? ORDER BY id DESC LIMIT 1", (fecha,)
        ) as cur:
            row = await cur.fetchone()
    finally:
        await db.close()
    return dict(row) if row else {}

@app.get("/caja/reporte", response_class=HTMLResponse)
async def reporte_caja(request: Request, fecha: str = None, cierre: int = None):
    """Reporte del día para imprimir o guardar como PDF.
    Con ?cierre=N muestra lo guardado en ese cierre; si no, lo del momento."""
    rep = None
    if cierre:
        db = await _db_cierres()
        try:
            async with db.execute("SELECT datos FROM cierres_de_caja WHERE id=?", (cierre,)) as cur:
                row = await cur.fetchone()
        finally:
            await db.close()
        if row:
            rep = json.loads(row["datos"])
    if rep is None:
        if not fecha:
            db = await get_db()
            try:
                fecha = await jornada_actual(db)
            finally:
                await db.close()
        rep = await _armar_reporte(fecha)
        rep["hora_cierre"] = None
    y, m, d = rep["fecha"].split("-")
    return templates.TemplateResponse("reporte_caja.html", {
        "request": request, "r": rep, "fecha_txt": f"{d}/{m}/{y}",
        "generado": ahora_ar().strftime("%d/%m/%Y %H:%M"), "fmt": _fmt_ar,
    })

@app.get("/api/mp/ingresos")
async def mp_ingresos(fecha: str = None):
    """Consulta pagos aprobados del día directamente en MercadoPago."""
    import os, httpx
    token = os.getenv("MP_ACCESS_TOKEN", "")
    if not token:
        return {"ok": False, "error": "Sin token MP", "total": 0, "cantidad": 0}

    if not fecha:
        fecha = hoy_ar().isoformat()

    # Argentina es UTC-3
    begin = f"{fecha}T00:00:00.000-03:00"
    end   = f"{fecha}T23:59:59.999-03:00"

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            res = await client.get(
                "https://api.mercadopago.com/v1/payments/search",
                headers={"Authorization": f"Bearer {token}"},
                params={
                    "range": "date_created",
                    "begin_date": begin,
                    "end_date": end,
                    "status": "approved",
                    "limit": 100
                }
            )
        if res.status_code != 200:
            return {"ok": False, "error": f"MP error {res.status_code}", "total": 0, "cantidad": 0}

        data = res.json()
        resultados = data.get("results", [])
        total = sum(float(p.get("transaction_amount", 0)) for p in resultados)
        cantidad = len(resultados)
        return {"ok": True, "total": total, "cantidad": cantidad, "fecha": fecha}
    except Exception as e:
        return {"ok": False, "error": str(e), "total": 0, "cantidad": 0}

@app.get("/api/caja/semana")
async def resumen_semana(desde: str, hasta: str):
    db = await get_db()
    try:
        async with db.execute(
            """SELECT fecha,
               SUM(monto_pagado) as canchas,
               COUNT(*) as reservas
               FROM reservas WHERE fecha BETWEEN ? AND ? AND estado != 'cancelado'
               GROUP BY fecha ORDER BY fecha""",
            (desde, hasta)
        ) as cur:
            por_dia_canchas = {r["fecha"]: dict(r) for r in await cur.fetchall()}

        async with db.execute(
            f"""SELECT fecha,
               SUM(CASE WHEN {ES_CANCHA} THEN 0 ELSE total END) as bufet,
               SUM(CASE WHEN {ES_CANCHA} THEN total ELSE 0 END) as cancha_ventas
               FROM ventas_bufet v WHERE fecha BETWEEN ? AND ? GROUP BY fecha""",
            (desde, hasta)
        ) as cur:
            filas_v = [dict(r) for r in await cur.fetchall()]
        por_dia_bufet = {r["fecha"]: r["bufet"] for r in filas_v}
        for r in filas_v:   # los cobros de cancha facturados suman a canchas
            d = por_dia_canchas.setdefault(r["fecha"], {"fecha": r["fecha"], "canchas": 0, "reservas": 0})
            d["canchas"] = (d.get("canchas") or 0) + (r["cancha_ventas"] or 0)

    finally:
        await db.close()

    # Combinar días
    todas_fechas = sorted(set(list(por_dia_canchas.keys()) + list(por_dia_bufet.keys())))
    resultado = []
    for f in todas_fechas:
        c = por_dia_canchas.get(f, {})
        b = por_dia_bufet.get(f, 0) or 0
        resultado.append({
            "fecha": f,
            "canchas": c.get("canchas") or 0,
            "bufet": b,
            "reservas": c.get("reservas") or 0,
            "total": (c.get("canchas") or 0) + b
        })
    return resultado
