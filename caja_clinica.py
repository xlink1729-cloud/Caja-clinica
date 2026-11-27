import base64
import hmac
import os
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from xml.sax.saxutils import escape

import pandas as pd
import plotly.graph_objects as go
import psycopg2
import psycopg2.extensions
import streamlit as st
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Table, TableStyle

# ==========================================
# 1. CONFIGURACIÓN
# ==========================================
st.set_page_config(page_title="Fisioser - Caja", page_icon="💰", layout="wide")

st.markdown(
    """
    <style>
    .stApp { background-color: #f8fafc; }
    [data-testid="stSidebar"] { background-color: #ffffff; border-right: 1px solid #e2e8f0; }
    [data-testid="stMetric"] {
        background-color: #ffffff; border: 1px solid #e2e8f0; padding: 15px;
        border-radius: 10px; box-shadow: 0 1px 3px rgba(0,0,0,0.05);
    }
    h3 { color: #1e293b; font-weight: 600; }
    </style>
    """,
    unsafe_allow_html=True,
)

DATABASE_URL = os.getenv("DATABASE_URL")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD")
if not DATABASE_URL or not ADMIN_PASSWORD:
    st.error("🔒 Faltan variables de entorno obligatorias (DATABASE_URL o ADMIN_PASSWORD).")
    st.stop()
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

CLINIC_NAME = os.getenv("CLINIC_NAME", "Fisioser Colima")
PRIMARY_COLOR = os.getenv("PRIMARY_COLOR", "#10b981")
TIEMPO_INACTIVIDAD_MINUTOS = int(os.getenv("TIEMPO_INACTIVIDAD_MINUTOS", "10"))

# México (zona centro) no tiene horario de verano desde 2022: siempre UTC-6.
TZ_MX = timezone(timedelta(hours=-6))


def hoy_mx() -> date:
    return datetime.now(TZ_MX).date()


TIPOS = {"INGRESO": "📥 Ingreso", "EGRESO": "📤 Egreso", "PAGO_SOCIO": "🤝 Pago entre socios"}
METODOS = {"EFECTIVO": "💵 Efectivo", "TRANSFERENCIA": "📱 Transferencia",
           "DEBITO": "💳 Débito", "CREDITO": "💳 Crédito"}
TIPOS_GASTO = {"OPERATIVO": "🏢 Operativo", "INVERSION": "🏗️ Inversión"}
SOCIOS = {"AMBOS": "🤝 Ambos / caja de la clínica", "PAOLA": "👤 Paola", "JORGE": "👤 Jorge"}
NOMBRE_SOCIO = {"PAOLA": "Paola", "JORGE": "Jorge", "AMBOS": "Ambos"}

# NUMERIC -> float, para operar sin errores de tipo Decimal/float.
psycopg2.extensions.register_type(psycopg2.extensions.new_type(
    psycopg2.extensions.DECIMAL.values, "DEC2FLOAT",
    lambda value, cur: float(value) if value is not None else None,
))


# ==========================================
# 2. UTILIDADES
# ==========================================
def dinero(x) -> str:
    x = float(x or 0)
    return f"{'-' if x < 0 else ''}${abs(x):,.2f}"


def avisar(tipo: str, mensaje: str):
    """Mensaje que sobrevive al st.rerun()."""
    st.session_state.flash = (tipo, mensaje)


def mostrar_aviso():
    flash = st.session_state.pop("flash", None)
    if flash:
        getattr(st, flash[0])(flash[1])


# ==========================================
# 3. BASE DE DATOS
# ==========================================
@contextmanager
def db_cursor():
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


def consultar(sql, params=None):
    with db_cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def _tipo_columna(cur, columna):
    cur.execute("SELECT data_type FROM information_schema.columns"
                " WHERE table_name = 'flujo_caja' AND column_name = %s", (columna,))
    fila = cur.fetchone()
    return fila[0] if fila else None


@st.cache_resource
def init_db():
    """Se ejecuta una sola vez por servidor. Compatible con la tabla de la versión anterior."""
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
        if _tipo_columna(cur, "monto") != "numeric":
            cur.execute("ALTER TABLE flujo_caja ALTER COLUMN monto TYPE NUMERIC(12,2) USING monto::numeric")
        if _tipo_columna(cur, "fecha") != "date":
            cur.execute("ALTER TABLE flujo_caja ALTER COLUMN fecha DROP DEFAULT")
            cur.execute("ALTER TABLE flujo_caja ALTER COLUMN fecha TYPE DATE USING fecha::date")
            cur.execute("ALTER TABLE flujo_caja ALTER COLUMN fecha SET DEFAULT CURRENT_DATE")
        cur.execute("UPDATE flujo_caja SET socio = 'PAOLA' WHERE socio = 'NOVIA'")
        cur.execute("UPDATE flujo_caja SET socio = 'JORGE' WHERE socio = 'COMPAÑERO'")
    return True


init_db()


# ==========================================
# 4. LÓGICA DE NEGOCIO
# ==========================================
def validar_movimiento(tipo, metodo, tipo_gasto, socio, concepto, categoria, monto, fecha):
    """Limpia y valida. Lanza ValueError con un mensaje claro."""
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
        tipo_gasto = "OPERATIVO"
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
    if not isinstance(fecha, date):
        raise ValueError("Fecha inválida.")

    return {"tipo": tipo, "metodo": metodo, "tipo_gasto": tipo_gasto, "socio": socio,
            "concepto": concepto, "categoria": categoria, "monto": round(monto, 2), "fecha": fecha}


def calcular_cuentas():
    """saldo > 0 -> Jorge le debe a Paola; saldo < 0 -> Paola le debe a Jorge."""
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
    return {"pagado_paola": pagado_paola, "pagado_jorge": pagado_jorge,
            "abonos_paola": abonos_paola, "abonos_jorge": abonos_jorge, "saldo": saldo}


def reporte(periodo: str):
    """periodo = 'month' o 'week'. Ganancia = ingresos − gastos operativos; inversión aparte."""
    filas = consultar(
        f"""
        SELECT DATE_TRUNC('{periodo}', fecha)::date AS inicio,
               COALESCE(SUM(monto) FILTER (WHERE tipo = 'INGRESO'), 0),
               COALESCE(SUM(monto) FILTER (WHERE tipo = 'EGRESO' AND tipo_gasto = 'OPERATIVO'), 0),
               COALESCE(SUM(monto) FILTER (WHERE tipo = 'EGRESO' AND tipo_gasto = 'INVERSION'), 0)
        FROM flujo_caja
        WHERE tipo IN ('INGRESO', 'EGRESO')
        GROUP BY inicio ORDER BY inicio DESC LIMIT 12
        """
    )
    df = pd.DataFrame(filas, columns=["Inicio", "Ingresos", "Gastos", "Inversión"])
    df["Ganancia"] = df["Ingresos"] - df["Gastos"]
    if periodo == "month":
        df.insert(0, "Periodo", [f"{d:%m/%Y}" for d in df["Inicio"]])
    else:
        df.insert(0, "Periodo", [f"{d:%d/%m} – {d + timedelta(days=6):%d/%m/%Y}" for d in df["Inicio"]])
    return df[["Periodo", "Inicio", "Ingresos", "Gastos", "Ganancia", "Inversión"]]


def calcular_inversion():
    por_socio = dict(consultar(
        "SELECT socio, COALESCE(SUM(monto), 0) FROM flujo_caja"
        " WHERE tipo = 'EGRESO' AND tipo_gasto = 'INVERSION' GROUP BY socio"
    ))
    detalle = consultar(
        "SELECT fecha, concepto, categoria, socio, monto FROM flujo_caja"
        " WHERE tipo = 'EGRESO' AND tipo_gasto = 'INVERSION' ORDER BY fecha DESC, id DESC"
    )
    ambos = por_socio.get("AMBOS", 0)
    filas = []
    for clave in ("PAOLA", "JORGE"):
        directo = por_socio.get(clave, 0)
        filas.append({"Socio": NOMBRE_SOCIO[clave], "Pagó directamente": directo,
                      "Mitad de lo compartido": ambos / 2, "Total invertido": directo + ambos / 2})
    total = sum(f["Total invertido"] for f in filas)
    for f in filas:
        f["%"] = (f["Total invertido"] / total * 100) if total else 0
    return filas, total, ambos, detalle


def construir_pdf(movimientos, subtitulo: str) -> bytes:
    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=letter, rightMargin=36, leftMargin=36,
                            topMargin=36, bottomMargin=36)
    styles = getSampleStyleSheet()
    titulo = ParagraphStyle("T", parent=styles["Heading1"], fontName="Helvetica-Bold", fontSize=16,
                            leading=20, textColor=colors.HexColor("#0f172a"), spaceAfter=3)
    sub = ParagraphStyle("S", parent=styles["Normal"], fontSize=9,
                         textColor=colors.HexColor("#64748b"), spaceAfter=14)
    cell = ParagraphStyle("C", parent=styles["Normal"], fontSize=8, leading=10,
                          textColor=colors.HexColor("#334155"))
    cell_der = ParagraphStyle("CD", parent=cell, alignment=2)
    header = ParagraphStyle("H", parent=cell, fontName="Helvetica-Bold", textColor=colors.white)
    color_tipo = {"INGRESO": "#16a34a", "EGRESO": "#dc2626", "PAGO_SOCIO": "#2563eb"}
    nombre_tipo = {"INGRESO": "Ingreso", "EGRESO": "Egreso", "PAGO_SOCIO": "Pago socio"}

    story = [Paragraph(f"<b>{escape(CLINIC_NAME)}</b> — Reporte de Movimientos", titulo),
             Paragraph(escape(subtitulo), sub)]
    data = [[Paragraph(h, header) for h in ["Fecha", "Responsable", "Tipo", "Método", "Concepto", "Monto"]]]
    ing = egr = 0.0
    for fecha, socio, tipo, metodo, concepto, categoria, monto in movimientos:
        ing += monto if tipo == "INGRESO" else 0
        egr += monto if tipo == "EGRESO" else 0
        data.append([
            Paragraph(fecha.strftime("%d/%m/%Y"), cell),
            Paragraph(escape(NOMBRE_SOCIO.get(socio, socio or "")), cell),
            Paragraph(f"<font color='{color_tipo.get(tipo, '#334155')}'><b>"
                      f"{escape(nombre_tipo.get(tipo, tipo))}</b></font>", cell),
            Paragraph(escape(METODOS.get(metodo, metodo or "").split(" ", 1)[-1]), cell),
            Paragraph(f"{escape(concepto or '')}<br/><font color='#94a3b8'>{escape(categoria or '')}</font>", cell),
            Paragraph(f"<b>{dinero(monto)}</b>", cell_der),
        ])
    data.append([Paragraph("", cell)] * 4 + [
        Paragraph("<b>Total ingresos<br/>Total egresos<br/>Diferencia</b>", cell),
        Paragraph(f"<b>{dinero(ing)}<br/>{dinero(egr)}<br/>{dinero(ing - egr)}</b>", cell_der),
    ])
    tabla = Table(data, colWidths=[60, 70, 60, 70, 210, 70], repeatRows=1)
    tabla.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e293b")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5), ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("ROWBACKGROUNDS", (0, 1), (-1, -2), [colors.white, colors.HexColor("#f8fafc")]),
        ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#f1f5f9")),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#e2e8f0")),
    ]))
    story.append(tabla)
    doc.build(story)
    return buffer.getvalue()


# ==========================================
# 5. AUTENTICACIÓN
# ==========================================
st.session_state.setdefault("autenticado", False)
st.session_state.setdefault("ultimo_acceso", None)
st.session_state.setdefault("form_v", 0)

if st.session_state.autenticado:
    ultimo = st.session_state.ultimo_acceso
    if ultimo and datetime.now() - ultimo > timedelta(minutes=TIEMPO_INACTIVIDAD_MINUTOS):
        st.session_state.clear()
        avisar("warning", "⏳ Sesión expirada por inactividad. Vuelve a ingresar.")
        st.rerun()
    st.session_state.ultimo_acceso = datetime.now()

if not st.session_state.autenticado:
    st.markdown(
        f"""
        <style>
        #MainMenu {{visibility: hidden;}} footer {{visibility: hidden;}}
        .stApp {{ background: linear-gradient(135deg, #0f172a 0%, #064e3b 50%, #0f172a 100%); color: #f8fafc; }}
        div.block-container {{ padding-top: 5rem; }}
        div[data-testid="stForm"] {{
            background: rgba(30, 41, 59, 0.75) !important; backdrop-filter: blur(12px) !important;
            border: 1px solid rgba(255,255,255,0.1) !important; border-radius: 20px !important;
            padding: 2.5rem 2rem !important; box-shadow: 0 20px 40px rgba(0,0,0,0.4) !important;
        }}
        div[data-testid="stTextInput"] input {{
            background-color: rgba(15,23,42,0.8) !important; color: #fff !important;
            border: 1px solid rgba(255,255,255,0.1) !important; border-radius: 10px !important;
        }}
        div.stFormSubmitButton > button {{
            background: {PRIMARY_COLOR} !important; color: #fff !important; border: none !important;
            border-radius: 10px !important; font-weight: 600 !important; padding: 0.7rem 1rem !important;
        }}
        div.stFormSubmitButton > button * {{ color: #fff !important; }}
        </style>
        """,
        unsafe_allow_html=True,
    )
    _, centro, _ = st.columns([1, 1.1, 1])
    with centro:
        mostrar_aviso()
        if os.path.exists("static/logo.jpg"):
            with open("static/logo.jpg", "rb") as f:
                logo = base64.b64encode(f.read()).decode()
            st.markdown(
                f"<div style='display:flex;justify-content:center;margin-bottom:0.8rem;'>"
                f"<img src='data:image/jpeg;base64,{logo}' width='105' "
                f"style='border-radius:16px;box-shadow:0 8px 20px rgba(0,0,0,0.4);'></div>",
                unsafe_allow_html=True,
            )
        st.markdown(
            f"<h1 style='text-align:center;color:#fff;font-size:1.8rem;margin-bottom:0.2rem;'>{CLINIC_NAME}</h1>"
            "<p style='text-align:center;color:#94a3b8;font-size:1.1rem;margin-bottom:1.8rem;'>Control de Caja</p>",
            unsafe_allow_html=True,
        )
        with st.form("login"):
            pwd = st.text_input("Contraseña", type="password", placeholder="••••••••",
                                label_visibility="collapsed")
            if st.form_submit_button("Ingresar", use_container_width=True):
                if hmac.compare_digest(pwd.encode(), ADMIN_PASSWORD.encode()):
                    st.session_state.autenticado = True
                    st.session_state.ultimo_acceso = datetime.now()
                    st.rerun()
                else:
                    time.sleep(1.5)
                    st.error("❌ Contraseña incorrecta.")
    st.stop()


# ==========================================
# 6. INTERFAZ
# ==========================================
with st.sidebar:
    if os.path.exists("static/logo.jpg"):
        st.image("static/logo.jpg", width=100)
    st.markdown(f"### 💰 {CLINIC_NAME}")
    st.caption("Control de Caja")
    st.markdown("---")
    if st.button("🚪 Cerrar Sesión", use_container_width=True):
        st.session_state.clear()
        st.rerun()

st.title("💰 Control de Caja")
mostrar_aviso()

tab_mov, tab_cuentas, tab_rep, tab_inv, tab_arq = st.tabs(
    ["📝 Movimientos", "🤝 Cuentas entre socios", "📊 Reportes", "🏗️ Inversión", "⚖️ Arqueo"]
)

categorias = [r[0] for r in consultar(
    "SELECT DISTINCT categoria FROM flujo_caja WHERE tipo <> 'PAGO_SOCIO' ORDER BY categoria"
)]

AYUDA_SOCIO = {
    "INGRESO": ("¿Quién recibió?", "Ambos = el dinero entró a la caja o cuenta de la clínica."),
    "EGRESO": ("¿Quién pagó?", "Ambos = se pagó con dinero de la clínica. Si alguien pagó de su bolsa, elige su nombre."),
    "PAGO_SOCIO": ("¿Quién le paga al otro?", "Salda la deuda entre socios. No cuenta como ingreso ni gasto de la clínica."),
}

# ------------------------------------------
# TAB: MOVIMIENTOS
# ------------------------------------------
with tab_mov:
    with st.expander("➕ Registrar movimiento", expanded=True):
        # El tipo va fuera del form para que los campos cambien al elegirlo.
        tipo = st.radio("Tipo de movimiento", list(TIPOS), format_func=TIPOS.get, horizontal=True)
        etiqueta_socio, ayuda_socio = AYUDA_SOCIO[tipo]

        with st.form(f"form_mov_{st.session_state.form_v}"):
            c1, c2, c3 = st.columns(3)
            fecha = c1.date_input("Fecha", value=hoy_mx(), format="DD/MM/YYYY")
            metodo = c2.selectbox("Método", list(METODOS), format_func=METODOS.get)
            opciones_socio = ["PAOLA", "JORGE"] if tipo == "PAGO_SOCIO" else list(SOCIOS)
            socio = c3.selectbox(etiqueta_socio, opciones_socio, format_func=SOCIOS.get, help=ayuda_socio)

            c4, c5 = st.columns([2, 1])
            concepto = c4.text_input("Concepto", max_chars=200,
                                     placeholder="Ej. Sesión de rehabilitación, Renta de noviembre")
            monto = c5.number_input("Monto ($)", min_value=0.0, step=50.0, format="%.2f")

            tipo_gasto, categoria = "OPERATIVO", ""
            if tipo != "PAGO_SOCIO":
                c6, c7, c8 = st.columns(3)
                cat_existente = c6.selectbox("Categoría", ["— Elige una —"] + categorias)
                cat_nueva = c7.text_input("…o escribe una nueva", max_chars=100,
                                          placeholder="Solo si no está en la lista")
                categoria = cat_nueva.strip() or ("" if cat_existente.startswith("—") else cat_existente)
                if tipo == "EGRESO":
                    tipo_gasto = c8.selectbox("Tipo de gasto", list(TIPOS_GASTO), format_func=TIPOS_GASTO.get,
                                              help="Inversión = equipo, remodelación o algo que dura. "
                                                   "Operativo = gastos del día a día.")

            guardar = st.form_submit_button("💾 Guardar", use_container_width=True)

        if guardar:
            try:
                d = validar_movimiento(tipo, metodo, tipo_gasto, socio, concepto, categoria, monto, fecha)
                with db_cursor() as cur:
                    cur.execute(
                        "INSERT INTO flujo_caja (fecha, tipo, metodo, tipo_gasto, socio, concepto, categoria, monto)"
                        " VALUES (%(fecha)s, %(tipo)s, %(metodo)s, %(tipo_gasto)s, %(socio)s, %(concepto)s,"
                        " %(categoria)s, %(monto)s)",
                        d,
                    )
                avisar("success", f"✅ {TIPOS[d['tipo']]} de {dinero(d['monto'])} guardado.")
                st.session_state.form_v += 1
                st.rerun()
            except ValueError as e:
                st.error(f"⚠️ {e}")
            except Exception as e:
                st.error(f"❌ Error al guardar: {e}")

    # ---------- Últimos movimientos ----------
    st.markdown("#### 🕒 Últimos movimientos")
    movs = consultar(
        "SELECT id, fecha, tipo, socio, metodo, concepto, categoria, tipo_gasto, monto"
        " FROM flujo_caja ORDER BY fecha DESC, id DESC LIMIT 200"
    )
    if movs:
        df = pd.DataFrame(movs, columns=["ID", "Fecha", "Tipo", "Responsable", "Método",
                                         "Concepto", "Categoría", "Tipo gasto", "Monto"])
        df["Tipo"] = [TIPOS.get(t, t) + (" · Inversión" if t == "EGRESO" and g == "INVERSION" else "")
                      for t, g in zip(df["Tipo"], df["Tipo gasto"])]
        df["Responsable"] = df["Responsable"].map(lambda s: NOMBRE_SOCIO.get(s, s))
        df["Método"] = df["Método"].map(lambda m: METODOS.get(m, m))
        st.dataframe(
            df.drop(columns=["ID", "Tipo gasto"]).head(50),
            use_container_width=True, hide_index=True,
            column_config={
                "Fecha": st.column_config.DateColumn(format="DD/MM/YYYY"),
                "Monto": st.column_config.NumberColumn(format="$%.2f"),
            },
        )
    else:
        st.info("ℹ️ No hay movimientos registrados todavía.")

    # ---------- Editar / eliminar ----------
    with st.expander("✏️ Editar o eliminar un movimiento"):
        if not movs:
            st.info("ℹ️ No hay movimientos.")
        else:
            por_id = {m[0]: m for m in movs}
            sel = st.selectbox(
                "Selecciona el movimiento (últimos 200)", list(por_id),
                format_func=lambda i: (f"{por_id[i][1]:%d/%m/%Y} · {TIPOS.get(por_id[i][2], por_id[i][2])}"
                                       f" · {por_id[i][5]} · {dinero(por_id[i][8])}"),
            )
            m_id, m_fecha, m_tipo, m_socio, m_metodo, m_concepto, m_cat, m_tg, m_monto = por_id[sel]

            with st.form(f"form_editar_{m_id}"):
                e1, e2, e3 = st.columns(3)
                n_fecha = e1.date_input("Fecha", value=m_fecha, format="DD/MM/YYYY")
                n_tipo = e2.selectbox("Tipo", list(TIPOS), index=list(TIPOS).index(m_tipo)
                                      if m_tipo in TIPOS else 0, format_func=TIPOS.get)
                n_metodo = e3.selectbox("Método", list(METODOS), index=list(METODOS).index(m_metodo)
                                        if m_metodo in METODOS else 0, format_func=METODOS.get)
                e4, e5, e6 = st.columns(3)
                n_socio = e4.selectbox("Responsable", list(SOCIOS), index=list(SOCIOS).index(m_socio)
                                       if m_socio in SOCIOS else 0, format_func=SOCIOS.get,
                                       help="En un pago entre socios: quién le paga al otro.")
                n_tg = e5.selectbox("Tipo de gasto", list(TIPOS_GASTO), index=list(TIPOS_GASTO).index(m_tg)
                                    if m_tg in TIPOS_GASTO else 0, format_func=TIPOS_GASTO.get,
                                    help="Solo aplica a egresos.")
                n_monto = e6.number_input("Monto ($)", value=float(m_monto), min_value=0.0, step=50.0, format="%.2f")
                n_concepto = st.text_input("Concepto", value=m_concepto, max_chars=200)
                n_cat = st.text_input("Categoría", value=m_cat, max_chars=100)

                st.markdown("---")
                confirmar = st.checkbox("Sí, quiero eliminar este movimiento")
                b1, b2 = st.columns(2)
                actualizar = b1.form_submit_button("💾 Guardar cambios", use_container_width=True)
                eliminar = b2.form_submit_button("🗑️ Eliminar", use_container_width=True)

            if actualizar:
                try:
                    d = validar_movimiento(n_tipo, n_metodo, n_tg, n_socio, n_concepto, n_cat, n_monto, n_fecha)
                    with db_cursor() as cur:
                        cur.execute(
                            "UPDATE flujo_caja SET fecha=%(fecha)s, tipo=%(tipo)s, metodo=%(metodo)s,"
                            " tipo_gasto=%(tipo_gasto)s, socio=%(socio)s, concepto=%(concepto)s,"
                            " categoria=%(categoria)s, monto=%(monto)s WHERE id=%(id)s",
                            {**d, "id": m_id},
                        )
                    avisar("success", "✅ Movimiento actualizado.")
                    st.rerun()
                except ValueError as e:
                    st.error(f"⚠️ {e}")
                except Exception as e:
                    st.error(f"❌ Error al actualizar: {e}")

            if eliminar:
                if not confirmar:
                    st.warning("☝️ Marca la casilla de confirmación para eliminar.")
                else:
                    try:
                        with db_cursor() as cur:
                            cur.execute("DELETE FROM flujo_caja WHERE id = %s", (m_id,))
                        avisar("success", "🗑️ Movimiento eliminado.")
                        st.rerun()
                    except Exception as e:
                        st.error(f"❌ Error al eliminar: {e}")

# ------------------------------------------
# TAB: CUENTAS ENTRE SOCIOS
# ------------------------------------------
with tab_cuentas:
    st.subheader("🤝 Cuentas entre Socios")
    st.caption("Los gastos que paga cada quien de su bolsa se dividen 50/50. "
               "Lo marcado como **Ambos** sale de la caja de la clínica y no genera deuda.")
    c = calcular_cuentas()
    k1, k2 = st.columns(2)
    k1.metric("👤 Gastos pagados por Paola", dinero(c["pagado_paola"]))
    k2.metric("👤 Gastos pagados por Jorge", dinero(c["pagado_jorge"]))
    if c["abonos_paola"] or c["abonos_jorge"]:
        k1.caption(f"Le ha pagado a Jorge: {dinero(c['abonos_paola'])}")
        k2.caption(f"Le ha pagado a Paola: {dinero(c['abonos_jorge'])}")

    if c["saldo"] > 0:
        st.warning(f"🔴 **Jorge le debe a Paola: {dinero(c['saldo'])}**")
    elif c["saldo"] < 0:
        st.warning(f"🔴 **Paola le debe a Jorge: {dinero(-c['saldo'])}**")
    else:
        st.success("🟢 **Cuentas saldadas:** nadie le debe al otro en este momento.")
    if c["saldo"]:
        st.caption("Para saldar, registra un movimiento de tipo **🤝 Pago entre socios** indicando quién paga.")

# ------------------------------------------
# TAB: REPORTES
# ------------------------------------------
with tab_rep:
    st.subheader("📊 Reportes")
    st.caption("Ganancia = ingresos − gastos operativos. La inversión se muestra aparte.")
    df_mes = reporte("month")
    df_sem = reporte("week")
    formato = {c: st.column_config.NumberColumn(format="$%.2f")
               for c in ["Ingresos", "Gastos", "Ganancia", "Inversión"]}

    if df_mes.empty:
        st.info("ℹ️ Sin movimientos todavía.")
    else:
        graf = df_mes.iloc[::-1]
        fig = go.Figure()
        fig.add_bar(x=graf["Periodo"], y=graf["Ingresos"], name="Ingresos", marker_color="#10b981")
        fig.add_bar(x=graf["Periodo"], y=graf["Gastos"], name="Gastos operativos", marker_color="#ef4444")
        fig.add_bar(x=graf["Periodo"], y=graf["Inversión"], name="Inversión", marker_color="#6366f1")
        fig.update_layout(barmode="group", height=300, margin=dict(t=20, b=20, l=20, r=20),
                          paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
                          legend=dict(orientation="h", y=1.1))
        st.plotly_chart(fig, use_container_width=True)

        r1, r2 = st.columns(2)
        with r1:
            st.markdown("##### Por mes")
            st.dataframe(df_mes.drop(columns=["Inicio"]), use_container_width=True,
                         hide_index=True, column_config=formato)
        with r2:
            st.markdown("##### Por semana")
            st.dataframe(df_sem.drop(columns=["Inicio"]), use_container_width=True,
                         hide_index=True, column_config=formato)

        st.markdown("---")
        st.markdown("##### 📄 Reporte PDF")
        opciones = ["Últimos 50 movimientos"] + list(df_mes["Periodo"])
        eleccion = st.selectbox("¿Qué periodo?", opciones)
        columnas = "fecha, socio, tipo, metodo, concepto, categoria, monto"
        if eleccion == opciones[0]:
            filas = consultar(f"SELECT {columnas} FROM flujo_caja ORDER BY fecha DESC, id DESC LIMIT 50")
            nombre = f"reporte_movimientos_{hoy_mx():%Y%m%d}.pdf"
        else:
            inicio = df_mes.loc[df_mes["Periodo"] == eleccion, "Inicio"].iloc[0]
            fin = (inicio + timedelta(days=32)).replace(day=1)
            filas = consultar(f"SELECT {columnas} FROM flujo_caja WHERE fecha >= %s AND fecha < %s"
                              " ORDER BY fecha, id", (inicio, fin))
            nombre = f"reporte_{inicio:%Y-%m}.pdf"
        emitido = datetime.now(TZ_MX).strftime("%d/%m/%Y %H:%M")
        st.download_button(
            "⬇️ Descargar PDF",
            construir_pdf(filas, f"{eleccion} · {len(filas)} registros · Emitido el {emitido} hrs"),
            file_name=nombre, mime="application/pdf",
        )

# ------------------------------------------
# TAB: INVERSIÓN
# ------------------------------------------
with tab_inv:
    st.subheader("🏗️ Resumen de Inversión")
    st.caption("Egresos marcados como **Inversión**. Lo pagado por **Ambos** (dinero de la clínica) se reparte 50/50.")
    filas_inv, total_inv, ambos_inv, detalle_inv = calcular_inversion()

    i1, i2, i3 = st.columns(3)
    i1.metric("👤 Paola", dinero(filas_inv[0]["Total invertido"]), f"{filas_inv[0]['%']:.1f}%", delta_color="off")
    i2.metric("👤 Jorge", dinero(filas_inv[1]["Total invertido"]), f"{filas_inv[1]['%']:.1f}%", delta_color="off")
    i3.metric("🏗️ Total invertido", dinero(total_inv))

    st.dataframe(
        pd.DataFrame(filas_inv), use_container_width=True, hide_index=True,
        column_config={
            **{c: st.column_config.NumberColumn(format="$%.2f")
               for c in ["Pagó directamente", "Mitad de lo compartido", "Total invertido"]},
            "%": st.column_config.ProgressColumn(format="%.1f%%", min_value=0, max_value=100),
        },
    )
    st.markdown("##### Detalle de inversiones")
    if detalle_inv:
        df_det = pd.DataFrame(detalle_inv, columns=["Fecha", "Concepto", "Categoría", "Pagó", "Monto"])
        df_det["Pagó"] = df_det["Pagó"].map(lambda s: NOMBRE_SOCIO.get(s, s))
        st.dataframe(df_det, use_container_width=True, hide_index=True, column_config={
            "Fecha": st.column_config.DateColumn(format="DD/MM/YYYY"),
            "Monto": st.column_config.NumberColumn(format="$%.2f"),
        })
    else:
        st.info("ℹ️ Aún no hay egresos marcados como inversión.")

# ------------------------------------------
# TAB: ARQUEO
# ------------------------------------------
with tab_arq:
    st.subheader("⚖️ Arqueo de Caja (solo efectivo)")
    st.caption("Esperado = fondo inicial + ingresos en efectivo del día − egresos en efectivo "
               "pagados con dinero de la clínica (**Ambos**).")
    with st.form("form_arqueo"):
        a1, a2, a3 = st.columns(3)
        dia = a1.date_input("Fecha", value=hoy_mx(), format="DD/MM/YYYY")
        fondo = a2.number_input("Fondo inicial ($)", min_value=0.0, step=100.0, format="%.2f")
        contado = a3.number_input("Efectivo contado ($)", min_value=0.0, step=100.0, format="%.2f")
        verificar = st.form_submit_button("Verificar", use_container_width=True)

    if verificar:
        with db_cursor() as cur:
            cur.execute(
                """
                SELECT
                    COALESCE(SUM(monto) FILTER (WHERE tipo = 'INGRESO'), 0),
                    COALESCE(SUM(monto) FILTER (WHERE tipo = 'EGRESO' AND socio = 'AMBOS'), 0)
                FROM flujo_caja WHERE metodo = 'EFECTIVO' AND fecha = %s
                """,
                (dia,),
            )
            entradas, salidas = cur.fetchone()
        esperado = round(fondo + entradas - salidas, 2)
        diferencia = round(contado - esperado, 2)

        if diferencia == 0:
            st.success(f"✅ Cuadre perfecto — {dia:%d/%m/%Y}")
        elif diferencia > 0:
            st.info(f"🔵 Sobran {dinero(diferencia)} — {dia:%d/%m/%Y}")
        else:
            st.error(f"🔴 Faltan {dinero(-diferencia)} — {dia:%d/%m/%Y}")
        q1, q2, q3, q4, q5 = st.columns(5)
        q1.metric("Fondo inicial", dinero(fondo))
        q2.metric("+ Ingresos efectivo", dinero(entradas))
        q3.metric("− Egresos de caja", dinero(salidas))
        q4.metric("= Esperado", dinero(esperado))
        q5.metric("Contado", dinero(contado))
