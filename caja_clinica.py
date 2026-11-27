import hmac
import os
import re
import time
from contextlib import asynccontextmanager, contextmanager
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from xml.sax.saxutils import escape

import psycopg2
import psycopg2.extensions
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Table, TableStyle

# ==========================================
# CONFIGURACIÓN Y VARIABLES DE ENTORNO
# ==========================================
CLINIC_NAME = os.getenv("CLINIC_NAME", "Fisioser Colima")
PRIMARY_COLOR = os.getenv("PRIMARY_COLOR", "#10b981")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD")
SESSION_SECRET = os.getenv("SESSION_SECRET")
DATABASE_URL = os.getenv("DATABASE_URL")

_faltantes = [n for n, v in {"ADMIN_PASSWORD": ADMIN_PASSWORD, "SESSION_SECRET": SESSION_SECRET,
                              "DATABASE_URL": DATABASE_URL}.items() if not v]
if _faltantes:
    raise RuntimeError(f"🔒 Faltan variables de entorno obligatorias: {', '.join(_faltantes)}")

if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

# México (zona centro) no tiene horario de verano desde 2022: siempre UTC-6.
TZ_MX = timezone(timedelta(hours=-6))


def hoy_mx() -> date:
    return datetime.now(TZ_MX).date()


# Catálogos: una sola fuente de verdad para validación y para los <select> de las plantillas.
TIPOS = {
    "INGRESO": "📥 Ingreso",
    "EGRESO": "📤 Egreso",
    "PAGO_SOCIO": "🤝 Pago entre socios",
}
METODOS = {
    "EFECTIVO": "💵 Efectivo",
    "TRANSFERENCIA": "📱 Transferencia",
    "DEBITO": "💳 Débito",
    "CREDITO": "💳 Crédito",
}
TIPOS_GASTO = {
    "OPERATIVO": "🏢 Operativo",
    "INVERSION": "🏗️ Inversión",
}
SOCIOS = {
    "AMBOS": "🤝 Ambos / caja de la clínica",
    "PAOLA": "👤 Paola",
    "JORGE": "👤 Jorge",
}
NOMBRE_SOCIO = {"PAOLA": "Paola", "JORGE": "Jorge", "AMBOS": "Ambos"}

# Las columnas NUMERIC llegan como Decimal; las pasamos a float para operar sin errores de tipo.
_DEC2FLOAT = psycopg2.extensions.new_type(
    psycopg2.extensions.DECIMAL.values, "DEC2FLOAT",
    lambda value, cur: float(value) if value is not None else None,
)
psycopg2.extensions.register_type(_DEC2FLOAT)


# ==========================================
# BASE DE DATOS
# ==========================================
@contextmanager
def db_cursor():
    """Abre conexión, hace commit si todo sale bien, rollback si falla y SIEMPRE cierra."""
    conn = psycopg2.connect(DATABASE_URL)
    try:
        with conn.cursor() as cur:
            yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _tipo_columna(cur, columna):
    cur.execute(
        "SELECT data_type FROM information_schema.columns"
        " WHERE table_name = 'flujo_caja' AND column_name = %s",
        (columna,),
    )
    fila = cur.fetchone()
    return fila[0] if fila else None


def inicializar_bd():
    with db_cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS flujo_caja (
                id SERIAL PRIMARY KEY,
                tipo VARCHAR(10) NOT NULL,
                concepto TEXT NOT NULL,
                categoria VARCHAR(100) NOT NULL,
                monto NUMERIC(12,2) NOT NULL,
                fecha DATE NOT NULL DEFAULT CURRENT_DATE,
                tipo_gasto VARCHAR(20) DEFAULT 'OPERATIVO',
                metodo VARCHAR(20) DEFAULT 'EFECTIVO',
                socio VARCHAR(50) DEFAULT 'AMBOS'
            )
            """
        )
        # --- Migraciones de tablas existentes (se aplican una sola vez) ---
        # Dinero exacto en lugar de REAL (evita errores de centavos).
        if _tipo_columna(cur, "monto") != "numeric":
            cur.execute("ALTER TABLE flujo_caja ALTER COLUMN monto TYPE NUMERIC(12,2) USING monto::numeric")
        # La fecha siempre fue un día (sin hora). Guardarla como DATE elimina el problema de zonas horarias.
        if _tipo_columna(cur, "fecha") != "date":
            cur.execute("ALTER TABLE flujo_caja ALTER COLUMN fecha DROP DEFAULT")
            cur.execute("ALTER TABLE flujo_caja ALTER COLUMN fecha TYPE DATE USING fecha::date")
            cur.execute("ALTER TABLE flujo_caja ALTER COLUMN fecha SET DEFAULT CURRENT_DATE")
        # Nombres antiguos de socios -> nombres actuales (para que cuenten en deudas e inversión).
        cur.execute("UPDATE flujo_caja SET socio = 'PAOLA' WHERE socio = 'NOVIA'")
        cur.execute("UPDATE flujo_caja SET socio = 'JORGE' WHERE socio = 'COMPAÑERO'")


@asynccontextmanager
async def lifespan(app: FastAPI):
    inicializar_bd()
    yield


# ==========================================
# APP
# ==========================================
app = FastAPI(title="Control de Caja", lifespan=lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")
app.add_middleware(
    SessionMiddleware,
    secret_key=SESSION_SECRET,
    session_cookie="session_caja",
    same_site="lax",
    https_only=True,           # En local con http:// el login no funcionará; es correcto en producción.
    max_age=60 * 60 * 12,      # La sesión caduca a las 12 horas.
)

templates = Jinja2Templates(directory="templates")
templates.env.globals.update(
    CLINIC_NAME=CLINIC_NAME, PRIMARY_COLOR=PRIMARY_COLOR,
    TIPOS=TIPOS, METODOS=METODOS, TIPOS_GASTO=TIPOS_GASTO, SOCIOS=SOCIOS,
)
# {{ valor|dinero }} -> $1,234.50  /  -$1,234.50
templates.env.filters["dinero"] = lambda x: f"{'-' if (x or 0) < 0 else ''}${abs(x or 0):,.2f}"


# ==========================================
# AUXILIARES
# ==========================================
def autenticado(request: Request) -> bool:
    return request.session.get("autenticado") is True


def a_login():
    return RedirectResponse(url="/login", status_code=303)


def al_inicio(request: Request, mensaje: str = None, error: bool = False):
    if mensaje:
        request.session["mensaje_flash"] = mensaje
        request.session["flash_error"] = error
    return RedirectResponse(url="/", status_code=303)


def validar_movimiento(tipo, metodo, tipo_gasto, socio, concepto, categoria, monto, fecha):
    """Limpia y valida los datos del formulario. Lanza ValueError con un mensaje claro."""
    tipo = (tipo or "").upper().strip()
    if tipo not in TIPOS:
        raise ValueError("Tipo de movimiento inválido.")
    if metodo not in METODOS:
        raise ValueError("Método de pago inválido.")
    if socio not in SOCIOS:
        raise ValueError("Responsable inválido.")

    concepto = (concepto or "").strip()
    categoria = (categoria or "").strip()
    if not concepto:
        raise ValueError("El concepto no puede quedar vacío.")
    if len(concepto) > 200:
        raise ValueError("El concepto es demasiado largo (máx. 200 caracteres).")

    if tipo == "PAGO_SOCIO":
        if socio == "AMBOS":
            raise ValueError("En un pago entre socios indica quién le paga al otro (Paola o Jorge).")
        tipo_gasto = "OPERATIVO"
        categoria = categoria or "Pago entre socios"
    elif tipo == "INGRESO":
        tipo_gasto = "OPERATIVO"  # un ingreso nunca cuenta como inversión
    elif tipo_gasto not in TIPOS_GASTO:
        raise ValueError("Tipo de gasto inválido.")

    if not categoria:
        raise ValueError("La categoría no puede quedar vacía.")
    if len(categoria) > 100:
        raise ValueError("La categoría es demasiado larga (máx. 100 caracteres).")

    if monto is None or monto <= 0:
        raise ValueError("El monto debe ser mayor a $0.")
    if monto > 10_000_000:
        raise ValueError("El monto parece demasiado alto. Revisa la cifra.")

    try:
        fecha = date.fromisoformat(fecha)
    except (TypeError, ValueError):
        raise ValueError("Fecha inválida.")

    return {
        "tipo": tipo, "metodo": metodo, "tipo_gasto": tipo_gasto, "socio": socio,
        "concepto": concepto, "categoria": categoria, "monto": round(monto, 2), "fecha": fecha,
    }


# ---------- Reportes ----------
def obtener_reporte_mensual():
    with db_cursor() as cur:
        cur.execute(
            """
            SELECT TO_CHAR(fecha, 'YYYY-MM') AS periodo,
                   COALESCE(SUM(monto) FILTER (WHERE tipo = 'INGRESO'), 0),
                   COALESCE(SUM(monto) FILTER (WHERE tipo = 'EGRESO' AND tipo_gasto = 'OPERATIVO'), 0),
                   COALESCE(SUM(monto) FILTER (WHERE tipo = 'EGRESO' AND tipo_gasto = 'INVERSION'), 0)
            FROM flujo_caja
            WHERE tipo IN ('INGRESO', 'EGRESO')
            GROUP BY periodo
            ORDER BY periodo DESC
            LIMIT 12
            """
        )
        filas = cur.fetchall()
    return [
        {"periodo": p, "ingresos": i, "gastos": g, "ganancia": i - g, "inversion": inv}
        for p, i, g, inv in filas
    ]


def obtener_reporte_semanal():
    with db_cursor() as cur:
        cur.execute(
            """
            SELECT DATE_TRUNC('week', fecha)::date AS inicio,
                   COALESCE(SUM(monto) FILTER (WHERE tipo = 'INGRESO'), 0),
                   COALESCE(SUM(monto) FILTER (WHERE tipo = 'EGRESO' AND tipo_gasto = 'OPERATIVO'), 0),
                   COALESCE(SUM(monto) FILTER (WHERE tipo = 'EGRESO' AND tipo_gasto = 'INVERSION'), 0)
            FROM flujo_caja
            WHERE tipo IN ('INGRESO', 'EGRESO')
            GROUP BY inicio
            ORDER BY inicio DESC
            LIMIT 12
            """
        )
        filas = cur.fetchall()
    return [
        {
            "periodo": f"{inicio:%d/%m} – {inicio + timedelta(days=6):%d/%m/%Y}",
            "ingresos": i, "gastos": g, "ganancia": i - g, "inversion": inv,
        }
        for inicio, i, g, inv in filas
    ]


def calcular_cuentas():
    """
    Regla 50/50 de los gastos que pagó cada socio de su bolsa, menos los pagos entre ellos.
    saldo > 0  -> Jorge le debe a Paola
    saldo < 0  -> Paola le debe a Jorge
    Los gastos marcados como AMBOS salen de la caja de la clínica y no generan deuda.
    """
    with db_cursor() as cur:
        cur.execute(
            """
            SELECT
                COALESCE(SUM(monto) FILTER (WHERE tipo = 'EGRESO' AND socio = 'PAOLA'), 0),
                COALESCE(SUM(monto) FILTER (WHERE tipo = 'EGRESO' AND socio = 'JORGE'), 0),
                COALESCE(SUM(monto) FILTER (WHERE tipo = 'PAGO_SOCIO' AND socio = 'PAOLA'), 0),
                COALESCE(SUM(monto) FILTER (WHERE tipo = 'PAGO_SOCIO' AND socio = 'JORGE'), 0)
            FROM flujo_caja
            """
        )
        pagado_paola, pagado_jorge, abonos_paola, abonos_jorge = cur.fetchone()

    saldo = round((pagado_paola - pagado_jorge) / 2 - abonos_jorge + abonos_paola, 2)
    if abs(saldo) < 0.01:
        saldo = 0.0
    return {
        "pagado_paola": pagado_paola,
        "pagado_jorge": pagado_jorge,
        "abonos_paola": abonos_paola,
        "abonos_jorge": abonos_jorge,
        "deuda_jorge": saldo if saldo > 0 else 0,
        "deuda_paola": -saldo if saldo < 0 else 0,
    }


# ==========================================
# AUTENTICACIÓN
# ==========================================
@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if autenticado(request):
        return RedirectResponse(url="/", status_code=303)
    error = request.session.pop("error_login", None)
    return templates.TemplateResponse(request, "login.html", {"error": error})


@app.post("/login")
def login_action(request: Request, password: str = Form(...)):
    # compare_digest evita ataques por tiempo de respuesta.
    if hmac.compare_digest(password.encode("utf-8"), ADMIN_PASSWORD.encode("utf-8")):
        request.session.clear()
        request.session["autenticado"] = True
        return RedirectResponse(url="/", status_code=303)
    time.sleep(1.5)  # rutas con "def" corren en un hilo aparte: esto ya no congela la app
    request.session["error_login"] = "❌ Contraseña incorrecta"
    return a_login()


@app.get("/logout")
def logout_action(request: Request):
    request.session.clear()
    return a_login()


# ==========================================
# PANEL PRINCIPAL
# ==========================================
@app.get("/", response_class=HTMLResponse)
def panel_principal(request: Request):
    if not autenticado(request):
        return a_login()

    with db_cursor() as cur:
        cur.execute(
            "SELECT id, tipo, concepto, categoria, monto, fecha, metodo, tipo_gasto, socio"
            " FROM flujo_caja ORDER BY fecha DESC, id DESC LIMIT 30"
        )
        movimientos = cur.fetchall()
        cur.execute("SELECT DISTINCT categoria FROM flujo_caja WHERE tipo <> 'PAGO_SOCIO' ORDER BY categoria")
        categorias = [r[0] for r in cur.fetchall()]

    return templates.TemplateResponse(
        request,
        "control_caja.html",
        {
            "reporte_mensual": obtener_reporte_mensual(),
            "reporte_semanal": obtener_reporte_semanal(),
            "cuentas": calcular_cuentas(),
            "movimientos": movimientos,
            "categorias": categorias,
            "hoy": hoy_mx().isoformat(),
            "mensaje": request.session.pop("mensaje_flash", None),
            "flash_error": request.session.pop("flash_error", False),
            "arqueo": request.session.pop("arqueo", None),
        },
    )


@app.post("/guardar-movimiento")
def guardar_movimiento(
    request: Request,
    tipo: str = Form(...),
    metodo: str = Form(...),
    tipo_gasto: str = Form("OPERATIVO"),
    socio: str = Form(...),
    concepto: str = Form(...),
    categoria: str = Form(""),
    monto: float = Form(...),
    fecha: str = Form(...),
):
    if not autenticado(request):
        return a_login()
    try:
        d = validar_movimiento(tipo, metodo, tipo_gasto, socio, concepto, categoria, monto, fecha)
    except ValueError as e:
        return al_inicio(request, f"⚠️ {e}", error=True)

    with db_cursor() as cur:
        cur.execute(
            "INSERT INTO flujo_caja (fecha, tipo, metodo, tipo_gasto, socio, concepto, categoria, monto)"
            " VALUES (%(fecha)s, %(tipo)s, %(metodo)s, %(tipo_gasto)s, %(socio)s, %(concepto)s,"
            " %(categoria)s, %(monto)s)",
            d,
        )
    return al_inicio(request, f"✅ {TIPOS[d['tipo']]} de ${d['monto']:,.2f} guardado correctamente")


@app.post("/arqueo")
def realizar_arqueo(
    request: Request,
    fecha_arqueo: str = Form(...),
    fondo_inicial: float = Form(0.0),
    monto_fisico: float = Form(...),
):
    if not autenticado(request):
        return a_login()
    try:
        dia = date.fromisoformat(fecha_arqueo)
    except ValueError:
        return al_inicio(request, "⚠️ Fecha de arqueo inválida.", error=True)

    # Entra a la caja: todos los ingresos en efectivo.
    # Sale de la caja: solo los egresos en efectivo pagados con dinero de la clínica (AMBOS);
    # si Paola o Jorge pagaron de su bolsa, ese dinero no salió de la caja.
    with db_cursor() as cur:
        cur.execute(
            """
            SELECT
                COALESCE(SUM(monto) FILTER (WHERE tipo = 'INGRESO'), 0),
                COALESCE(SUM(monto) FILTER (WHERE tipo = 'EGRESO' AND socio = 'AMBOS'), 0)
            FROM flujo_caja
            WHERE metodo = 'EFECTIVO' AND fecha = %s
            """,
            (dia,),
        )
        entradas, salidas = cur.fetchone()

    esperado = round(fondo_inicial + entradas - salidas, 2)
    diferencia = round(monto_fisico - esperado, 2)
    request.session["arqueo"] = {
        "fecha": dia.strftime("%d/%m/%Y"),
        "fondo": fondo_inicial,
        "entradas": entradas,
        "salidas": salidas,
        "esperado": esperado,
        "contado": monto_fisico,
        "diferencia": diferencia,
    }
    return RedirectResponse(url="/#arqueo", status_code=303)


@app.post("/borrar-movimiento/{id}")  # solo POST: abrir un enlace ya no borra nada
def borrar_movimiento(request: Request, id: int):
    if not autenticado(request):
        return a_login()
    with db_cursor() as cur:
        cur.execute("DELETE FROM flujo_caja WHERE id = %s", (id,))
        borrado = cur.rowcount
    if not borrado:
        return al_inicio(request, "⚠️ Ese movimiento ya no existe.", error=True)
    return al_inicio(request, "🗑️ Movimiento eliminado correctamente")


@app.get("/editar-movimiento/{id}", response_class=HTMLResponse)
def editar_form(request: Request, id: int):
    if not autenticado(request):
        return a_login()
    with db_cursor() as cur:
        cur.execute(
            "SELECT id, tipo, concepto, categoria, monto, fecha, metodo, tipo_gasto, socio"
            " FROM flujo_caja WHERE id = %s",
            (id,),
        )
        movimiento = cur.fetchone()
        cur.execute("SELECT DISTINCT categoria FROM flujo_caja WHERE tipo <> 'PAGO_SOCIO' ORDER BY categoria")
        categorias = [r[0] for r in cur.fetchall()]
    if not movimiento:
        return al_inicio(request, "⚠️ Ese movimiento ya no existe.", error=True)
    return templates.TemplateResponse(request, "editar.html", {
        "m": movimiento,
        "categorias": categorias,
        "mensaje": request.session.pop("mensaje_flash", None),
        "flash_error": request.session.pop("flash_error", False),
    })


@app.post("/actualizar-movimiento/{id}")
def actualizar_movimiento(
    request: Request,
    id: int,
    fecha: str = Form(...),
    tipo: str = Form(...),
    metodo: str = Form(...),
    tipo_gasto: str = Form("OPERATIVO"),
    socio: str = Form(...),
    concepto: str = Form(...),
    categoria: str = Form(""),
    monto: float = Form(...),
):
    if not autenticado(request):
        return a_login()
    try:
        d = validar_movimiento(tipo, metodo, tipo_gasto, socio, concepto, categoria, monto, fecha)
    except ValueError as e:
        request.session["mensaje_flash"] = f"⚠️ {e}"
        request.session["flash_error"] = True
        return RedirectResponse(url=f"/editar-movimiento/{id}", status_code=303)

    with db_cursor() as cur:
        cur.execute(
            "UPDATE flujo_caja SET fecha=%(fecha)s, tipo=%(tipo)s, metodo=%(metodo)s,"
            " tipo_gasto=%(tipo_gasto)s, socio=%(socio)s, concepto=%(concepto)s,"
            " categoria=%(categoria)s, monto=%(monto)s WHERE id=%(id)s",
            {**d, "id": id},
        )
    return al_inicio(request, "✅ Registro actualizado correctamente")


# ==========================================
# REPORTE DE INVERSIÓN
# ==========================================
def calcular_inversion():
    """Lo marcado como AMBOS se reparte 50/50, para saber cuánto ha puesto realmente cada quien."""
    with db_cursor() as cur:
        cur.execute(
            "SELECT socio, COALESCE(SUM(monto), 0) FROM flujo_caja"
            " WHERE tipo = 'EGRESO' AND tipo_gasto = 'INVERSION' GROUP BY socio"
        )
        por_socio = dict(cur.fetchall())
        cur.execute(
            "SELECT fecha, concepto, categoria, socio, monto FROM flujo_caja"
            " WHERE tipo = 'EGRESO' AND tipo_gasto = 'INVERSION' ORDER BY fecha DESC, id DESC"
        )
        detalle = cur.fetchall()

    ambos = por_socio.get("AMBOS", 0)
    filas = []
    for clave in ("PAOLA", "JORGE"):
        directo = por_socio.get(clave, 0)
        filas.append({"socio": NOMBRE_SOCIO[clave], "directo": directo,
                      "compartido": ambos / 2, "total": directo + ambos / 2})
    gran_total = sum(f["total"] for f in filas)
    for f in filas:
        f["porcentaje"] = (f["total"] / gran_total * 100) if gran_total else 0
    return {"filas": filas, "total": gran_total, "ambos": ambos, "detalle": detalle}


@app.get("/reporte-inversion", response_class=HTMLResponse)
def reporte_inversion(request: Request):
    if not autenticado(request):
        return a_login()
    return templates.TemplateResponse(request, "reporte_inversion.html",
                                      {"inv": calcular_inversion(), "NOMBRE_SOCIO": NOMBRE_SOCIO})


# ==========================================
# REPORTE PDF
# ==========================================
def construir_pdf(movimientos, subtitulo: str) -> BytesIO:
    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=letter, rightMargin=36, leftMargin=36,
                            topMargin=36, bottomMargin=36)
    styles = getSampleStyleSheet()
    titulo_style = ParagraphStyle("TituloPDF", parent=styles["Heading1"], fontName="Helvetica-Bold",
                                  fontSize=16, leading=20, textColor=colors.HexColor("#0f172a"), spaceAfter=3)
    subtitulo_style = ParagraphStyle("SubtituloPDF", parent=styles["Normal"], fontName="Helvetica",
                                     fontSize=9, textColor=colors.HexColor("#64748b"), spaceAfter=14)
    cell = ParagraphStyle("Cell", parent=styles["Normal"], fontName="Helvetica", fontSize=8,
                          leading=10, textColor=colors.HexColor("#334155"))
    cell_der = ParagraphStyle("CellDer", parent=cell, alignment=2)
    header = ParagraphStyle("Header", parent=cell, fontName="Helvetica-Bold", textColor=colors.white)

    colores_tipo = {"INGRESO": "#16a34a", "EGRESO": "#dc2626", "PAGO_SOCIO": "#2563eb"}
    etiquetas_tipo = {"INGRESO": "Ingreso", "EGRESO": "Egreso", "PAGO_SOCIO": "Pago socio"}

    story = [
        Paragraph(f"<b>{escape(CLINIC_NAME)}</b> — Reporte de Movimientos", titulo_style),
        Paragraph(escape(subtitulo), subtitulo_style),
    ]
    data = [[Paragraph(h, header) for h in ["Fecha", "Responsable", "Tipo", "Método", "Concepto", "Monto"]]]
    total_ing = total_egr = 0.0
    for fecha, socio, tipo, metodo, concepto, categoria, monto in movimientos:
        if tipo == "INGRESO":
            total_ing += monto
        elif tipo == "EGRESO":
            total_egr += monto
        color = colores_tipo.get(tipo, "#334155")
        data.append([
            Paragraph(fecha.strftime("%d/%m/%Y"), cell),
            Paragraph(escape(NOMBRE_SOCIO.get(socio, socio or "")), cell),
            Paragraph(f"<font color='{color}'><b>{escape(etiquetas_tipo.get(tipo, tipo))}</b></font>", cell),
            Paragraph(escape(METODOS.get(metodo, metodo or "").split(" ", 1)[-1]), cell),
            # escape() evita que un "<" o "&" en el concepto rompa el PDF
            Paragraph(f"{escape(concepto or '')}<br/><font color='#94a3b8'>{escape(categoria or '')}</font>", cell),
            Paragraph(f"<b>${monto:,.2f}</b>", cell_der),
        ])
    data.append([Paragraph("", cell)] * 4 + [
        Paragraph("<b>Total ingresos</b><br/><b>Total egresos</b><br/><b>Diferencia</b>", cell),
        Paragraph(f"<b>${total_ing:,.2f}<br/>${total_egr:,.2f}<br/>"
                  f"{'-' if total_ing < total_egr else ''}${abs(total_ing - total_egr):,.2f}</b>", cell_der),
    ])

    tabla = Table(data, colWidths=[60, 70, 60, 70, 210, 70], repeatRows=1)
    tabla.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e293b")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("ROWBACKGROUNDS", (0, 1), (-1, -2), [colors.white, colors.HexColor("#f8fafc")]),
        ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#f1f5f9")),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#e2e8f0")),
    ]))
    story.append(tabla)
    doc.build(story)
    buffer.seek(0)
    return buffer


@app.get("/reporte-pdf")
def generar_reporte_pdf(request: Request, limite: int = 50, mes: str = None):
    """Sin parámetros: últimos 50 movimientos. Con ?mes=2026-11: todo ese mes."""
    if not autenticado(request):
        return a_login()

    columnas = "fecha, socio, tipo, metodo, concepto, categoria, monto"
    with db_cursor() as cur:
        if mes and re.fullmatch(r"\d{4}-\d{2}", mes):
            inicio = date.fromisoformat(f"{mes}-01")
            fin = (inicio + timedelta(days=32)).replace(day=1)
            cur.execute(
                f"SELECT {columnas} FROM flujo_caja WHERE fecha >= %s AND fecha < %s ORDER BY fecha, id",
                (inicio, fin),
            )
            subtitulo = f"Movimientos de {inicio:%m/%Y}"
            nombre = f"reporte_{mes}.pdf"
        else:
            limite = max(1, min(limite, 500))
            cur.execute(f"SELECT {columnas} FROM flujo_caja ORDER BY fecha DESC, id DESC LIMIT %s", (limite,))
            subtitulo = f"Últimos {limite} movimientos"
            nombre = f"reporte_movimientos_{hoy_mx():%Y%m%d}.pdf"
        movimientos = cur.fetchall()

    emitido = datetime.now(TZ_MX).strftime("%d/%m/%Y %H:%M")
    buffer = construir_pdf(movimientos, f"{subtitulo} · {len(movimientos)} registros · Emitido el {emitido} hrs")
    return StreamingResponse(buffer, media_type="application/pdf",
                             headers={"Content-Disposition": f'attachment; filename="{nombre}"'})
