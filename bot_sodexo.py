import asyncio
import os
import re
import time
from datetime import datetime, timedelta
import zoneinfo
from playwright.async_api import async_playwright
import gspread
from gspread_formatting import CellFormat, Borders, Border, format_cell_range

# --- CONFIGURACIÓN DE ZONA HORARIA LIMA/PERÚ ---
TZ_LIMA = zoneinfo.ZoneInfo("America/Lima")

# --- CONFIGURACIÓN DE CREDENCIALES SODEXO ---
USUARIO_SODEXO = os.environ.get("USUARIO_SODEXO", "")
PASSWORD_SODEXO = os.environ.get("PASSWORD_SODEXO", "")

# --- CONFIGURACIÓN TELEGRAM ---
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

# --- MAPEO DE SUPERVISORES A USERNAMES DE TELEGRAM ---
MAPA_TELEGRAM_SUPERVISORES = {
    "CHRISTIAN CASTELLARES": "@Ing_Christian_Castellares",
    "RICARDO ROSILLO": "@ricardorosillo",
    "JOEL VILCHEZ": "@Joelvilchezv",
    "JOHANN JARA": "@Johannjara"
}

# --- CONFIGURACIÓN GOOGLE SHEETS ---
NOMBRE_HOJA = "BD PROGRAMA 2026"
PESTAÑA_MATRIZ = "BD MATRIZ"
PESTAÑA_RELOJ = "RELOJ"

MAX_PAGINAS = 2

def conectar_sheets():
    gc = gspread.service_account(filename='credentials.json')
    sh = gc.open(NOMBRE_HOJA)
    return sh

def cargar_agencias_desde_spvsrs(sh):
    try:
        spvsrs_sheet = sh.worksheet("SPVSRS")
        agencias_raw = spvsrs_sheet.col_values(2)[1:]
        agencias_oficiales = [a.strip() for a in agencias_raw if a.strip()]
        return agencias_oficiales
    except Exception:
        return []

def cargar_supervisores_dict(sh):
    try:
        spvsrs_sheet = sh.worksheet("SPVSRS")
        datos = spvsrs_sheet.get_all_values()[1:]
        mapa_supervisores = {}
        for fila in datos:
            if len(fila) >= 7 and fila[1].strip():
                agencia_nombre = fila[1].strip().upper()
                sup_nombre = fila[6].strip().upper() if fila[6].strip() else "CHRISTIAN CASTELLARES"
                mapa_supervisores[agencia_nombre] = sup_nombre
        return mapa_supervisores
    except Exception:
        return {}

def normalizar_texto(texto):
    if not texto:
        return ""
    texto = texto.lower()
    replacements = (
        ("á", "a"), ("é", "e"), ("í", "i"), ("ó", "o"), ("ú", "u"),
        ("ä", "a"), ("ë", "e"), ("ï", "i"), ("ö", "o"), ("ü", "u")
    )
    for a, b in replacements:
        texto = texto.replace(a, b)
    texto = re.sub(r'\b(bcp|agencia|sede|ag|bex|piso\s*\d+|piso|nivel\s*\d+)\b', '', texto, flags=re.IGNORECASE)
    texto = re.sub(r'[^a-z0-9\s]', ' ', texto)
    return " ".join(texto.split())

def buscar_coincidencia_agencia(agencia_portal, lista_agencias_spvsrs):
    if not agencia_portal:
        return ""

    portal_norm = normalizar_texto(agencia_portal)

    for agencia_real in lista_agencias_spvsrs:
        real_norm = normalizar_texto(agencia_real)
        if portal_norm == real_norm:
            return agencia_real

    for agencia_real in lista_agencias_spvsrs:
        real_norm = normalizar_texto(agencia_real)
        if len(portal_norm) > 3 and (portal_norm in real_norm or real_norm in portal_norm):
            return agencia_real

    mapeo_manual = {
        "bex digital surquillo": "BANCA DIGITAL SURQUILLO",
        "bex digital san isidro": "BANCA DIGITAL SAN ISIDRO",
        "camacho": "CAMACHO",
        "canada": "Canadá",
        "pardo y aliaga": "BANCA PRIVADA PARDO Y ALIAGA",
        "nueva cajamarca": "NUEVA CAJAMARCA",
        "mercaderes": "MERCADERES",
        "dos de mayo": "DOS DE MAYO",
        "real plaza salaverry": "REAL PLAZA SALAVERRY",
        "las gardenias": "LAS GARDENIAS",
        "bcp lab": "BCP LAB",
        "lurin": "LURIN",
        "villa el salvador": "VILLA EL SALVADOR",
        "la planicie": "LA PLANICIE",
        "pucallpa": "PUCALLPA"
    }

    for clave, valor_oficial in mapeo_manual.items():
        if clave in agencia_portal.lower():
            return valor_oficial

    return agencia_portal.strip()

async def iniciar_sesion(page):
    if not USUARIO_SODEXO or not PASSWORD_SODEXO:
        raise ValueError("Faltan las variables de entorno USUARIO_SODEXO o PASSWORD_SODEXO.")

    print("\n3. Iniciando sesión automáticamente en Sodexo...")
    await page.goto("https://portalpro.sodexoapp.pe/#/sign-in", wait_until="networkidle", timeout=30000)

    await page.wait_for_selector("text=Soy proveedor", timeout=12000)
    await page.click("text=Soy proveedor")

    await page.wait_for_selector("input[type='text'], input[name='username'], input[placeholder*='Usuario']", timeout=12000)

    inputs = await page.query_selector_all("input")
    if len(inputs) >= 2:
        await inputs[0].fill(USUARIO_SODEXO)
        await inputs[1].fill(PASSWORD_SODEXO)
    else:
        await page.fill("input[type='text']", USUARIO_SODEXO)
        await page.fill("input[type='password']", PASSWORD_SODEXO)

    print("   -> Enviando credenciales...")
    await page.click("button[type='submit'], button:has-text('Ingresar'), button:has-text('Iniciar')")

    await page.wait_for_timeout(2000)
    print("   -> Redirigiendo explícitamente a Órdenes de Trabajo (/work-orders)...")
    await page.goto("https://portalpro.sodexoapp.pe/#/work-orders", wait_until="networkidle", timeout=30000)
    await page.wait_for_timeout(2000)

async def extraer_datos_tabla(page):
    print(f"\n4. Leyendo órdenes de trabajo en Sodexo (sólo páginas 1 y 2)...")

    try:
        await page.wait_for_selector("table tbody tr", state="visible", timeout=15000)
    except Exception as e:
        print(f"   [!] Aviso: Tabla tardó en cargar ({e}). Leyendo elementos presentes...")

    datos_extraidos = []
    pagina_actual = 1

    while pagina_actual <= MAX_PAGINAS:
        try:
            botones_ver_mas = await page.query_selector_all("text='ver más'")
            for btn in botones_ver_mas:
                await btn.click()
                await page.wait_for_timeout(100)
        except Exception:
            pass

        rows = await page.query_selector_all("table tbody tr")
        print(f"   -> Leyendo Página {pagina_actual}: {len(rows)} filas encontradas.")

        for row in rows:
            cells = await row.query_selector_all("td")
            if not cells:
                continue

            fila_texto = []
            for cell in cells:
                texto = await cell.inner_text()
                texto_limpio = " ".join(texto.split())
                fila_texto.append(texto_limpio)

            if fila_texto:
                codigo_wo = fila_texto[0]
                if "BCP" in codigo_wo.upper() or "CBCP" in codigo_wo.upper():
                    datos_extraidos.append(fila_texto)

        if pagina_actual >= MAX_PAGINAS:
            break

        siguiente_num = str(pagina_actual + 1)
        btn_pag = await page.query_selector(f"button:has-text('{siguiente_num}'), a:has-text('{siguiente_num}'), .p-paginator-page:has-text('{siguiente_num}')")

        if not btn_pag:
            btn_pag = await page.query_selector("button.pagination-next, button[aria-label='Next page'], .p-paginator-next, a.p-paginator-next")

        if btn_pag and await btn_pag.is_enabled():
            await btn_pag.click()
            pagina_actual += 1
            await page.wait_for_timeout(1500)
        else:
            break

    return datos_extraidos

def obtener_tickets_existentes(sheet):
    try:
        columna_tickets = sheet.col_values(5)
        existentes = set()
        for v in columna_tickets[1:]:
            val_clean = str(v).strip()
            match = re.search(r'(M[T|7|0]\d{7,10})', val_clean)
            if match:
                t_norm = match.group(1).replace("M7", "MT")
                existentes.add(t_norm)
            elif val_clean and val_clean.startswith("M"):
                existentes.add(val_clean.replace("M7", "MT"))
        return existentes
    except Exception:
        return set()

def obtener_ultimo_correlativo_y_fila(sheet):
    col_a = sheet.col_values(1)
    siguiente_fila = len(col_a) + 1

    ultimo_num = 0
    for valor in reversed(col_a):
        match = re.search(r'BCP2026-(\d+)', str(valor))
        if match:
            ultimo_num = int(match.group(1))
            break

    return ultimo_num, siguiente_fila

def parsear_fecha_obj(fecha_str):
    if not fecha_str:
        return datetime.min.replace(tzinfo=TZ_LIMA)

    fecha_str = fecha_str.strip()

    formatos = [
        "%d/%m/%Y %H:%M:%S",
        "%d/%m/%Y %H:%M",
        "%d/%m/%Y %I:%M:%S %p",
        "%d/%m/%Y %I:%M %p",
        "%d/%m/%Y",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M"
    ]

    for fmt in formatos:
        try:
            dt = datetime.strptime(fecha_str, fmt)
            return dt.replace(tzinfo=TZ_LIMA)
        except ValueError:
            pass

    return datetime.min.replace(tzinfo=TZ_LIMA)

def extraer_fecha_asignacion_real(fila_portal):
    for texto_celda in fila_portal:
        match = re.search(r'(\d{1,2}/\d{1,2}/\d{4}\s+\d{1,2}:\d{2}(?::\d{2})?)', texto_celda)
        if match:
            return match.group(1).strip()

    for texto_celda in fila_portal:
        match = re.search(r'(\d{1,2}/\d{1,2}/\d{4})', texto_celda)
        if match:
            return f"{match.group(1).strip()} 09:00:00"

    return datetime.now(TZ_LIMA).strftime("%d/%m/%Y %H:%M:%S")

def formatear_fecha_limpia(fecha_str):
    dt = parsear_fecha_obj(fecha_str)
    if dt == datetime.min.replace(tzinfo=TZ_LIMA):
        return fecha_str.strip()
    return dt.strftime("%d/%m/%Y %H:%M:%S")

def determinar_prioridad(detalle_texto):
    texto = detalle_texto.upper()
    palabras_alta = ["INUNDACION", "CHISPA", "SERVIDOR", "RACK", "BOVEDA", "AGUA SOBRE", "CORTE GENERAL", "EMERGENCIA CRITICA"]
    if any(p in texto for p in palabras_alta):
        return "ALTA"

    palabras_media = ["NO ENFRIA", "RUIDO", "OLOR", "FILTRO", "GOTEO", "MANTENIMIENTO PREVENTIVO"]
    if any(p in texto for p in palabras_media):
        return "MEDIA"

    return "BAJA"

def procesar_detalle_y_solicitante(detalle_raw):
    if not detalle_raw:
        return "", ""

    texto_base = re.sub(r'\b(ver más|ver menos)\b', '', detalle_raw, flags=re.IGNORECASE).strip()
    solicitante = ""

    match_user = re.search(r'Usuario:\s*([A-Za-zÁÉÍÓÚáéíóúÑñ\s]+)', texto_base, re.IGNORECASE)
    if match_user:
        nombre_capturado = match_user.group(1).strip()
        palabras_corte = ["SU APOYO", "ESTIMADOS", "REVISION", "AIRE", "CON REVISION", "SOLICITO", "CUBICULO", "ANTE", "//"]
        for corte in palabras_corte:
            if corte in nombre_capturado.upper():
                pos = nombre_capturado.upper().find(corte)
                nombre_capturado = nombre_capturado[:pos].strip()
        solicitante = nombre_capturado.upper()

    detalle_limpio = texto_base

    if solicitante and solicitante in detalle_limpio.upper():
        pos_nombre = detalle_limpio.upper().find(solicitante)
        detalle_limpio = detalle_limpio[pos_nombre + len(solicitante):].strip()

    detalle_limpio = re.sub(r'^(M[T|7|0]?\d+.*?)?(-?\s*U\d+.*?)?(-?\s*Usuario:.*?)?([/\-\s:]+)?', '', detalle_limpio, flags=re.IGNORECASE).strip()
    detalle_limpio = re.sub(r'^[/\-\s:]+', '', detalle_limpio).strip()

    if not detalle_limpio:
        detalle_limpio = texto_base

    return solicitante, detalle_limpio

def aplicar_bordes_a_fila(sheet, target_row, max_col="CE"):
    rango_str = f"A{target_row}:{max_col}{target_row}"
    borde_negro = Border("SOLID", color={"red": 0, "green": 0, "blue": 0})

    formato_bordes = CellFormat(
        borders=Borders(
            top=borde_negro,
            bottom=borde_negro,
            left=borde_negro,
            right=borde_negro
        )
    )
    try:
        format_cell_range(sheet, rango_str, formato_bordes)
    except Exception:
        pass

def calcular_inicio_efectivo_sla(fecha_deriv_obj):
    fecha_inicio = datetime(
        fecha_deriv_obj.year, fecha_deriv_obj.month, fecha_deriv_obj.day,
        fecha_deriv_obj.hour, fecha_deriv_obj.minute, fecha_deriv_obj.second,
        tzinfo=TZ_LIMA
    )
    dia_semana = fecha_inicio.weekday()
    horas = fecha_inicio.hour

    if dia_semana == 5:
        if horas >= 13:
            fecha_inicio += timedelta(days=2)
            fecha_inicio = fecha_inicio.replace(hour=9, minute=0, second=0)
        elif horas < 9:
            fecha_inicio = fecha_inicio.replace(hour=9, minute=0, second=0)
    elif dia_semana == 6:
        fecha_inicio += timedelta(days=1)
        fecha_inicio = fecha_inicio.replace(hour=9, minute=0, second=0)
    else:
        if horas >= 17:
            fecha_inicio += timedelta(days=1)
            fecha_inicio = fecha_inicio.replace(hour=9, minute=0, second=0)
            if fecha_inicio.weekday() == 5:
                fecha_inicio += timedelta(days=2)
        elif horas < 9:
            fecha_inicio = fecha_inicio.replace(hour=9, minute=0, second=0)

    return fecha_inicio

async def generar_y_enviar_ficha_telegram(context, ticket, agencia, supervisor, prioridad, fecha_deriv_str, detalle, horas_sla_teor=6.0):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return

    tag_supervisor = MAPA_TELEGRAM_SUPERVISORES.get(supervisor.upper(), "").strip()
    if not tag_supervisor:
        tag_supervisor = supervisor

    fecha_obj = parsear_fecha_obj(fecha_deriv_str)

    if fecha_obj != datetime.min.replace(tzinfo=TZ_LIMA) and horas_sla_teor > 0:
        inicio_efectivo = calcular_inicio_efectivo_sla(fecha_obj)
        hora_max_obj = inicio_efectivo + timedelta(hours=horas_sla_teor)
        hora_max_str = hora_max_obj.strftime("%d/%m/%Y %I:%M %p")

        ahora = datetime.now(TZ_LIMA)
        diff_seconds = (hora_max_obj - ahora).total_seconds()
        min_restantes_total = round(diff_seconds / 60)
        horas_restantes = diff_seconds / 3600.0

        tercio_bajo = horas_sla_teor * (1.0 / 3.0)
        tercio_alto = horas_sla_teor * (2.0 / 3.0)

        if min_restantes_total < 0:
            abs_min = abs(min_restantes_total)
            h_ex = abs_min // 60
            m_ex = abs_min % 60
            texto_tiempo = f"-{f'{h_ex}h ' if h_ex > 0 else ''}{m_ex}m"
        else:
            h_res = min_restantes_total // 60
            m_res = min_restantes_total % 60
            texto_tiempo = f"{f'{h_res}h ' if h_res > 0 else ''}{m_res}m"

        if horas_restantes <= 0:
            color_semaforo = "#ef4444"
            bg_semaforo = "#fef2f2"
            text_semaforo = f"🚨 SLA VENCIDO ({texto_tiempo})"
            detalle_tiempo = f"Hora Límite Sobrepasada ({hora_max_str})"
        elif horas_restantes <= tercio_bajo:
            color_semaforo = "#ef4444"
            bg_semaforo = "#fef2f2"
            text_semaforo = f"🚨 TIEMPO CRÍTICO ({texto_tiempo} RESTANTES)"
            detalle_tiempo = f"Hora Máxima de Llegada: {hora_max_str}"
        elif horas_restantes <= tercio_alto:
            color_semaforo = "#d97706"
            bg_semaforo = "#fffbeb"
            text_semaforo = f"⚠️ PRÓXIMO A VENCER ({texto_tiempo} RESTANTES)"
            detalle_tiempo = f"Hora Máxima de Llegada: {hora_max_str}"
        else:
            color_semaforo = "#10b981"
            bg_semaforo = "#ecfdf5"
            text_semaforo = f"🟢 EN TOLERANCIA ({texto_tiempo} RESTANTES)"
            detalle_tiempo = f"Hora Máxima de Llegada: {hora_max_str}"
    else:
        hora_max_str = "No calculada"
        text_semaforo = f"🟢 EN TOLERANCIA ({int(horas_sla_teor)}H 0M RESTANTES)"
        detalle_tiempo = "Hora Máxima de Llegada: No calculada"
        color_semaforo = "#10b981"
        bg_semaforo = "#ecfdf5"

    color_prio = "#ef4444" if "ALTA" in prioridad.upper() or "URG" in prioridad.upper() else "#3b82f6"

    html_content = f"""
    <!DOCTYPE html>
    <html>
    <head>
      <meta charset="utf-8">
      <style>
        * {{ box-sizing: border-box; }}
        body {{ font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; background: transparent; margin: 0; padding: 10px; display: inline-block; }}
        .card {{ background: #ffffff; border-radius: 16px; box-shadow: 0 6px 24px rgba(0,0,0,0.15); overflow: hidden; width: 650px; text-align: left; }}
        .header {{ background: #002A54; color: white; padding: 22px; position: relative; }}
        .indicador-badge {{ display: inline-block; background: #ffb703; color: #002A54; font-size: 13px; font-weight: 900; padding: 4px 12px; border-radius: 8px; letter-spacing: 0.5px; margin-bottom: 10px; text-transform: uppercase; }}
        .header h2 {{ margin: 4px 0 8px 0; font-size: 30px; font-weight: 800; color: #ffffff; }}
        .sucursal-title {{ font-size: 22px; font-weight: 800; color: #60a5fa; margin: 6px 0 4px 0; text-transform: uppercase; }}
        .supervisor-text {{ font-size: 16px; font-weight: 600; color: #e2e8f0; margin-top: 2px; }}
        .tag-prio {{ position: absolute; right: 20px; top: 20px; background: {color_prio}; color: white; font-size: 12px; font-weight: bold; padding: 6px 12px; border-radius: 14px; text-transform: uppercase; }}
        .body-content {{ padding: 20px; }}
        .grid-2 {{ display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin-bottom: 12px; }}
        .metric-box {{ background: #f8fafc; border-left: 5px solid #002A54; border-radius: 8px; padding: 12px 14px; }}
        .metric-label {{ font-size: 11px; text-transform: uppercase; color: #64748b; font-weight: 800; }}
        .metric-value {{ font-size: 15px; color: #1e293b; font-weight: 700; margin-top: 4px; }}
        .sla-highlight {{ background: {bg_semaforo}; border: 2px solid {color_semaforo}; border-radius: 12px; padding: 14px; margin-bottom: 14px; text-align: center; }}
        .sla-title {{ font-size: 18px; font-weight: 900; color: {color_semaforo}; text-transform: uppercase; }}
        .sla-sub {{ font-size: 13px; font-weight: 700; color: #475569; margin-top: 4px; }}
        .detail-box {{ background: #f1f5f9; border-radius: 8px; padding: 12px 14px; margin-top: 8px; border: 1px solid #e2e8f0; }}
        .detail-title {{ font-size: 11px; font-weight: 800; color: #475569; text-transform: uppercase; margin-bottom: 4px; }}
        .detail-text {{ font-size: 14px; color: #1e293b; line-height: 1.45; max-height: 120px; overflow: hidden; }}
      </style>
    </head>
    <body>
      <div id="card" class="card">
        <div class="header">
          <div><span class="indicador-badge">📍 INDICADOR 1 - SLA LLEGADA</span></div>
          <span class="tag-prio">PRIORIDAD: {prioridad}</span>
          <h2>🎫 {ticket}</h2>
          <div class="sucursal-title">🏢 SUCURSAL: {agencia}</div>
          <div class="supervisor-text">👤 SUPERVISOR: {supervisor}</div>
        </div>
        <div class="body-content">
          <div class="sla-highlight">
            <div class="sla-title">{text_semaforo}</div>
            <div class="sla-sub">⏱️ {detalle_tiempo}</div>
          </div>
          <div class="grid-2">
            <div class="metric-box">
              <div class="metric-label">📅 Fecha Derivación</div>
              <div class="metric-value">{fecha_deriv_str}</div>
            </div>
            <div class="metric-box" style="border-left-color: #ef4444;">
              <div class="metric-label">⏰ Hora Máx. Llegada</div>
              <div class="metric-value">{hora_max_str}</div>
            </div>
          </div>
          <div class="grid-2">
            <div class="metric-box" style="border-left-color: #8b5cf6;">
              <div class="metric-label">🚨 Estado Admin</div>
              <div class="metric-value">PNDT VISITA</div>
            </div>
            <div class="metric-box" style="border-left-color: #3b82f6;">
              <div class="metric-label">⏱️ SLA TEÓRICO (COL S)</div>
              <div class="metric-value">{int(horas_sla_teor) if horas_sla_teor.is_integer() else horas_sla_teor} Horas</div>
            </div>
          </div>
          <div class="detail-box">
            <div class="detail-title">📝 Detalle de la Solicitud (BD Matriz)</div>
            <div class="detail-text">{detalle if detalle else "Sin detalle especificado"}</div>
          </div>
        </div>
      </div>
    </body>
    </html>
    """

    page = await context.new_page()
    await page.set_viewport_size({"width": 800, "height": 1200})
    await page.set_content(html_content)
    card_element = await page.query_selector("#card")

    img_path = f"ficha_{ticket}.png"
    if card_element:
        await card_element.screenshot(path=img_path)
    else:
        await page.screenshot(path=img_path)
    await page.close()

    try:
        import urllib.request

        boundary = '----WebKitFormBoundary7MA4YWxkTrZu0gW'
        with open(img_path, 'rb') as f:
            img_bytes = f.read()

        caption_texto = f"🚨 *¡Nuevo Ticket Registrado!* [{ticket}] - {tag_supervisor}"

        body = []
        body.append(f'--{boundary}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{TELEGRAM_CHAT_ID}\r\n'.encode('utf-8'))
        body.append(f'--{boundary}\r\nContent-Disposition: form-data; name="caption"\r\n\r\n{caption_texto}\r\n'.encode('utf-8'))
        body.append(f'--{boundary}\r\nContent-Disposition: form-data; name="parse_mode"\r\n\r\nMarkdown\r\n'.encode('utf-8'))
        body.append(f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="{img_path}"\r\nContent-Type: image/png\r\n\r\n'.encode('utf-8'))
        body.append(img_bytes)
        body.append(f'\r\n--{boundary}--\r\n'.encode('utf-8'))

        payload = b''.join(body)
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"

        req = urllib.request.Request(url, data=payload, headers={'Content-Type': f'multipart/form-data; boundary={boundary}'})
        urllib.request.urlopen(req)
        print(f"   -> 📱 Ficha enviada a Telegram: [{ticket}] ({tag_supervisor}).")
    except Exception as e:
        print(f"   [!] Error enviando ficha a Telegram: {e}")
    finally:
        if os.path.exists(img_path):
            os.remove(img_path)

def reparar_formulas_recientes(sheet_matriz, ultimas_filas=20):
    try:
        total_filas = sheet_matriz.row_count
        inicio = max(2, total_filas - ultimas_filas + 1)
        rango_f = sheet_matriz.get(f"F{inicio}:F{total_filas}", value_render_option="FORMULA")
        actualizaciones = []
        for idx, fila in enumerate(rango_f):
            r = inicio + idx
            val = fila[0] if fila else ""
            if isinstance(val, str) and ("ENTERO(" in val or "DIA(" in val):
                actualizaciones.append({
                    "range": f"F{r}",
                    "values": [[f'=IF(I{r}="","","SEMANA "&INT((DAY(I{r})-1)/7)+1)']]
                })
        if actualizaciones:
            sheet_matriz.batch_update(actualizaciones, value_input_option="USER_ENTERED")
            print(f"   -> Reparadas {len(actualizaciones)} celda(s) en columna F.")
    except Exception as e:
        print(f"   [!] Aviso al reparar F: {e}")

async def registrar_filas_sin_romper_formulas(sheet_matriz, sheet_reloj, filas_extraidas, tickets_existentes, lista_agencias_spvsrs, mapa_supervisores, context):
    try:
        sheet_reloj.clear_basic_filter()
    except Exception:
        pass

    ultimo_num, sig_fila_matriz = obtener_ultimo_correlativo_y_fila(sheet_matriz)

    col_j_reloj = sheet_reloj.col_values(10)
    sig_fila_reloj = len(col_j_reloj) + 1

    nuevas_filas = []
    for fila in filas_extraidas:
        texto_completo_fila = " ".join(fila)

        match_mt = re.search(r'(M[T|7|0]\d{7,10})', texto_completo_fila)
        if match_mt:
            ticket_id = match_mt.group(1).replace("M7", "MT")
        else:
            ticket_id = ""

        if ticket_id and ticket_id not in tickets_existentes:
            fecha_asig_extraida = extraer_fecha_asignacion_real(fila)
            nuevas_filas.append((fila, ticket_id, fecha_asig_extraida))

    if not nuevas_filas:
        return 0

    nuevas_filas.sort(key=lambda item: parsear_fecha_obj(item[2]))

    for sheet, sig_fila in [(sheet_matriz, sig_fila_matriz), (sheet_reloj, sig_fila_reloj)]:
        filas_totales = sheet.row_count
        fila_maxima_requerida = (sig_fila + len(nuevas_filas)) - 1
        if fila_maxima_requerida > filas_totales:
            filas_a_agregar = fila_maxima_requerida - filas_totales
            sheet.add_rows(filas_a_agregar)

    notificaciones_pendientes = []
    insertados = 0

    for fila, ticket_id, fecha_asig_raw in nuevas_filas:
        wo_sodexo = fila[0] if len(fila) > 0 else ""
        agencia_raw = fila[4] if len(fila) > 4 else ""
        detalle_raw = fila[6] if len(fila) > 6 else ""

        if not agencia_raw or "MT000" in agencia_raw or "M7000" in agencia_raw:
            for cell_text in fila:
                cell_upper = cell_text.upper()
                if any(k in cell_upper for k in ["CAJAMARCA", "MERCADERES", "DOS DE MAYO", "ARNALDO", "POLO", "TARAPOTO", "PUCALLPA", "AGENCIA", "BANCA", "SAN", "LOS", "REAL PLAZA", "GARDENIAS", "LAB", "LURIN", "VILLA EL SALVADOR", "LA PLANICIE"]):
                    agencia_raw = cell_text
                    break

        if not detalle_raw:
            for cell_text in fila:
                if "MT000" in cell_text or "M7000" in cell_text or "Usuario:" in cell_text:
                    detalle_raw = cell_text
                    break

        ultimo_num += 1
        nuevo_codigo_a = f"BCP2026-{ultimo_num}"
        target_matriz = sig_fila_matriz + insertados
        target_reloj = sig_fila_reloj + insertados

        agencia_oficial_spvsrs = buscar_coincidencia_agencia(agencia_raw, lista_agencias_spvsrs)
        solicitante, detalle_procesado = procesar_detalle_y_solicitante(detalle_raw)
        fecha_deriv_limpia = formatear_fecha_limpia(fecha_asig_raw)
        prioridad_calculada = determinar_prioridad(detalle_procesado)

        agencia_key = agencia_oficial_spvsrs.upper()
        supervisor_real = mapa_supervisores.get(agencia_key, "CHRISTIAN CASTELLARES")

        r = target_matriz
        f_supervisor   = f'=IF(D{r}="","",XLOOKUP(D{r}, SPVSRS!$B$2:$B$343, SPVSRS!$G$2:$G$343, "CHRISTIAN CASTELLARES"))'
        f_semana_deriv = f'=IF(I{r}="","","SEMANA "&INT((DAY(I{r})-1)/7)+1)'
        f_mes_deriv    = f'=IF(I{r}="","",CHOOSE(MONTH(I{r}),"A- ENERO","B- FEBRERO","C- MARZO","D- ABRIL","E- MAYO","F- JUNIO","G- JULIO","H- AGOSTO","I- SEPTIEMBRE","J- OCTUBRE","K- NOVIEMBRE","L- DICIEMBRE"))'
        f_lp           = f'=VLOOKUP(D{r},Agenc!$A$1:$Q$344,6,FALSE)'
        f_distancia    = f'=VLOOKUP(D{r},Agenc!$A$1:$Q$344,14,FALSE)'
        f_estado_ap    = f'=IF(TRIM(AF{r})="","COMPLETAR STATUS 2",SWITCH(AF{r},"PTTO APRBADO - EJECUTAR","APROBADO","EJECUTADO","EJECUTADO","PDNT APROBACION","EN APROBACIÓN","EQ EN LOCAL A INTERVENIR","EQP EN AGENCIA","OBSERVADO","OBSERVADO","SOLPED - LOGISTICA","SOLPED","RECHAZADO","RECHAZADO","PROYECTO INVERTER","PROYECTO",""))'
        f_mes_cierre   = f'=IF(AK{r}="","",CHOOSE(MONTH(AK{r}),"A- ENERO","B- FEBRERO","C- MARZO","D- ABRIL","E- MAYO","F- JUNIO","G- JULIO","H- AGOSTO","I- SEPTIEMBRE","J- OCTUBRE","K- NOVIEMBRE","L- DICIEMBRE"))'
        f_sem_cierre   = f'=IF(AJ{r}="CERRADO",IF(AK{r}="","","SEMANA "&INT((DAY(AK{r})-1)/7)+1),"")'

        sheet_matriz.update(
            range_name=f"A{r}:E{r}",
            values=[[nuevo_codigo_a, wo_sodexo, f_supervisor, agencia_oficial_spvsrs, ticket_id]],
            value_input_option="USER_ENTERED"
        )
        sheet_matriz.update_cell(r, 6, f_semana_deriv)
        sheet_matriz.update(
            range_name=f"G{r}:P{r}",
            values=[[
                f_mes_deriv, "2026", fecha_deriv_limpia, f_lp, solicitante,
                "MDA", detalle_procesado, prioridad_calculada, f_distancia, "P"
            ]],
            value_input_option="USER_ENTERED"
        )
        sheet_matriz.update_cell(r, 23, "NO")
        sheet_matriz.update_cell(r, 34, f_estado_ap)
        sheet_matriz.update_cell(r, 36, "PNDT VISITA")
        sheet_matriz.update(
            range_name=f"AL{r}:AM{r}",
            values=[[f_mes_cierre, f_sem_cierre]],
            value_input_option="USER_ENTERED"
        )
        aplicar_bordes_a_fila(sheet_matriz, r, max_col="AM")

        sheet_reloj.update_cell(target_reloj, 10, ticket_id)

        sheet_reloj.copy_range(
            "A2:CE2",
            f"A{target_reloj}:CE{target_reloj}",
            paste_type="PASTE_FORMULA"
        )

        sheet_reloj.update_cell(target_reloj, 8, "")
        aplicar_bordes_a_fila(sheet_reloj, target_reloj, max_col="CE")

        time.sleep(1.2)
        val_col_s = sheet_reloj.cell(target_reloj, 19).value
        try:
            horas_sla_teor = float(val_col_s) if val_col_s else 6.0
        except Exception:
            horas_sla_teor = 6.0

        tickets_existentes.add(ticket_id)
        insertados += 1
        print(f"   -> ¡Éxito! Registrado [{nuevo_codigo_a}] - Ticket {ticket_id}")

        notificaciones_pendientes.append((
            ticket_id, agencia_oficial_spvsrs, supervisor_real, prioridad_calculada, fecha_deriv_limpia, detalle_procesado, horas_sla_teor
        ))

    for t_id, ag_of, sup_r, prio_c, f_limp, det_proc, h_sla in notificaciones_pendientes:
        await generar_y_enviar_ficha_telegram(
            context=context,
            ticket=t_id,
            agencia=ag_of,
            supervisor=sup_r,
            prioridad=prio_c,
            fecha_deriv_str=f_limp,
            detalle=det_proc,
            horas_sla_teor=h_sla
        )
        await asyncio.sleep(0.5)

    return insertados

# --- FLUJO PRINCIPAL ---
async def main():
    print("==================================================")
    print("        BOT AUTO-SYNC SODEXO -> MATRIZ / RELOJ     ")
    print("==================================================")
    print("1. Conectando con Google Sheets...")
    spreadsheet = conectar_sheets()
    sheet_matriz = spreadsheet.worksheet(PESTAÑA_MATRIZ)
    sheet_reloj = spreadsheet.worksheet(PESTAÑA_RELOJ)
    print(f"   -> Conectado al '{sheet_matriz.title}' y '{sheet_reloj.title}'.")

    reparar_formulas_recientes(sheet_matriz, ultimas_filas=25)

    lista_agencias_spvsrs = cargar_agencias_desde_spvsrs(spreadsheet)
    mapa_supervisores = cargar_supervisores_dict(spreadsheet)
    tickets_existentes = obtener_tickets_existentes(sheet_matriz)
    print(f"   -> {len(tickets_existentes)} tickets ya registrados en la matriz.")

    print("\n2. Abriendo navegador automatizado...")
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(device_scale_factor=3)
        page = await context.new_page()

        await page.route("**/*.{png,jpg,jpeg,svg,woff,woff2,ttf}", lambda route: route.abort())

        try:
            await iniciar_sesion(page)
        except Exception as e:
            print(f"   [!] Aviso durante el inicio de sesión: {e}")

        filas_extraidas = await extraer_datos_tabla(page)

        if filas_extraidas:
            print("\n5. Validando, ordenando por asignación e insertando nuevos tickets...")
            total_insertados = await registrar_filas_sin_romper_formulas(
                sheet_matriz, sheet_reloj, filas_extraidas, tickets_existentes, lista_agencias_spvsrs, mapa_supervisores, context
            )
            if total_insertados > 0:
                print(f"\n🎉 ¡PROCESO COMPLETADO! Se insertaron {total_insertados} nuevo(s) registro(s) en BD MATRIZ y RELOJ.")
            else:
                print("\n5. Sin novedades: Todos los tickets de Sodexo ya se encuentran registrados.")
        else:
            print("   No se encontraron órdenes de trabajo válidas.")

        print("\nCerrando navegador...")
        await browser.close()

if __name__ == "__main__":
    asyncio.run(main())
