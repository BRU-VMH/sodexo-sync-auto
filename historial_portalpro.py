import asyncio
import os
import re
import time
from datetime import datetime
import zoneinfo
from playwright.async_api import async_playwright
import gspread

TZ_LIMA = zoneinfo.ZoneInfo("America/Lima")

USUARIO_SODEXO = os.environ.get("USUARIO_SODEXO", "")
PASSWORD_SODEXO = os.environ.get("PASSWORD_SODEXO", "")

NOMBRE_HOJA = "BD PROGRAMA 2026"
PESTAÑA_MATRIZ = "BD MATRIZ"
PESTAÑA_HISTORIAL = "HISTORIAL PORTAL PRO"
MAX_PAGINAS = 25

ESTADOS_CONOCIDOS = [
    "PROGRAMACION DE TRABAJOS",
    "EN COTIZACION",
    "ASIGNADO",
    "APROBADO",
    "TERMINADO",
    "VALIDADO",
    "ANULADO",
]

# Colores RGB (0 a 1) para fondo y letra de Columna AN (Estado Portal Pro) en BD MATRIZ
COLORES_ESTADO = {
    "ASIGNADO": {
        "bg": {"red": 0.82, "green": 0.87, "blue": 0.96},
        "fg": {"red": 0.10, "green": 0.16, "blue": 0.28},
        "bold": True,
    },
    "EN COTIZACION": {
        "bg": {"red": 0.72, "green": 0.86, "blue": 1.00},
        "fg": {"red": 0.04, "green": 0.24, "blue": 0.55},
        "bold": True,
    },
    "APROBADO": {
        "bg": {"red": 0.70, "green": 0.94, "blue": 0.78},
        "fg": {"red": 0.04, "green": 0.36, "blue": 0.15},
        "bold": True,
    },
    "PROGRAMACION DE TRABAJOS": {
        "bg": {"red": 1.00, "green": 0.90, "blue": 0.62},
        "fg": {"red": 0.45, "green": 0.26, "blue": 0.00},
        "bold": True,
    },
    "TERMINADO": {
        "bg": {"red": 0.84, "green": 0.76, "blue": 1.00},
        "fg": {"red": 0.26, "green": 0.08, "blue": 0.48},
        "bold": True,
    },
    "VALIDADO": {
        "bg": {"red": 0.66, "green": 0.80, "blue": 1.00},
        "fg": {"red": 0.06, "green": 0.18, "blue": 0.45},
        "bold": True,
    },
    "ANULADO": {
        "bg": {"red": 0.86, "green": 0.86, "blue": 0.86},
        "fg": {"red": 0.30, "green": 0.30, "blue": 0.30},
        "bold": True,
    },
}

# Borde de celdas #6fa8dc (RGB normalizado) y grosor de la captura
COLOR_BORDE_CELDA = {"red": 0.435, "green": 0.659, "blue": 0.863}
ESTILO_BORDE_CELDA = "SOLID_MEDIUM"

# Mapeo de estado normalizado -> columna (1-based) en HISTORIAL PORTAL PRO
# E=5 (Asignado), F=6 (En Cotización), G=7 (Aprobado), H=8 (Prog. Trabajos), I=9 (Terminado)
MAPA_COL_HISTORIAL = {
    "ASIGNADO": 5,
    "EN COTIZACION": 6,
    "APROBADO": 7,
    "PROGRAMACION DE TRABAJOS": 8,
    "TERMINADO": 9,
}


def col_num_a_letra(n):
    res = ""
    while n > 0:
        n, rem = divmod(n - 1, 26)
        res = chr(65 + rem) + res
    return res


def norm_clave(texto):
    if not texto:
        return ""
    t = str(texto).strip().upper()
    reemplazos = (("Á", "A"), ("É", "E"), ("Í", "I"), ("Ó", "O"), ("Ú", "U"), ("Ü", "U"))
    for a, b in reemplazos:
        t = t.replace(a, b)
    t = re.sub(r"\s+", " ", t)
    return t


def extraer_mt(texto):
    if not texto:
        return ""
    m = re.search(r"\b(MT\d{6,12})\b", str(texto).upper())
    return m.group(1) if m else ""


def extraer_fecha_asignacion(textos_limpios):
    for t in textos_limpios:
        t_limpio = re.sub(r"\s+", " ", t).strip()
        if re.search(r"\b(REG|REG\.VIS|CONF\.VIS|INI\.EJEC|INI\.PROG)\s*:", t_limpio, flags=re.IGNORECASE):
            continue
        m = re.search(r"\b(\d{2}/\d{2}/\d{4}\s+\d{2}:\d{2}:\d{2})\b", t_limpio)
        if m:
            return m.group(1)

    for t in textos_limpios:
        t_limpio = re.sub(r"\s+", " ", t).strip()
        if re.search(r"\b(REG|REG\.VIS|CONF\.VIS|INI\.EJEC|INI\.PROG)\s*:", t_limpio, flags=re.IGNORECASE):
            continue
        m = re.search(r"\b(\d{2}/\d{2}/\d{4})\b", t_limpio)
        if m:
            return f"{m.group(1)} 00:00:00"

    return ""


def _clave_orden_llegada(fila_hist, fecha_asignacion_raw):
    texto = (fecha_asignacion_raw or (fila_hist[4] if len(fila_hist) > 4 else "") or "").strip()
    for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y"):
        try:
            dt = datetime.strptime(texto, fmt)
            return (0, dt, fila_hist[0] if fila_hist else "")
        except ValueError:
            continue
    return (1, datetime.max, fila_hist[0] if fila_hist else "")


def extraer_estado_y_subestado(textos):
    estado_raw = ""
    subestado_raw = ""

    for t in textos:
        lineas = [re.sub(r"\s+", " ", ln).strip() for ln in t.splitlines() if ln.strip()]
        if not lineas:
            continue

        texto_celda_norm = norm_clave(t)
        estado_en_celda = ""
        for candidato in ESTADOS_CONOCIDOS:
            if candidato in texto_celda_norm:
                estado_en_celda = candidato
                break

        if estado_en_celda and not estado_raw:
            estado_raw = estado_en_celda

            candidatos_linea = []
            for ln in lineas:
                ln_norm = norm_clave(ln)
                if not ln_norm or ln_norm == estado_en_celda or ln_norm in ESTADOS_CONOCIDOS:
                    continue
                ln_limpio = re.sub(
                    r"^(EN COTIZACI[ÓO]N|ASIGNADO|APROBADO|PROGRAMACI[ÓO]N DE TRABAJOS|TERMINADO|VALIDADO|ANULADO)\s*[:\-–—]?\s*",
                    "",
                    ln,
                    flags=re.IGNORECASE,
                ).strip()
                if ln_limpio and norm_clave(ln_limpio) not in ESTADOS_CONOCIDOS:
                    candidatos_linea.append(ln_limpio)

            if candidatos_linea:
                subestado_raw = " ".join(candidatos_linea)

        elif estado_en_celda and estado_en_celda != estado_raw and not subestado_raw:
            subestado_raw = " ".join(lineas)

    if not subestado_raw and estado_raw:
        for t in textos:
            lineas = [re.sub(r"\s+", " ", ln).strip() for ln in t.splitlines() if ln.strip()]
            for ln in lineas:
                ln_norm = norm_clave(ln)
                if (
                    not ln_norm
                    or ln_norm == estado_raw
                    or ln_norm in ESTADOS_CONOCIDOS
                    or re.fullmatch(r"\d{1,3}", ln_norm)
                    or re.search(r"\b\d{2}/\d{2}/\d{4}\b", ln_norm)
                    or "MT000" in ln_norm
                    or "BCP" in ln_norm
                ):
                    continue
                if any(
                    k in ln_norm
                    for k in [
                        "PROGRAMACION",
                        "CONFIRMACION",
                        "VALIDACION",
                        "COTIZACION",
                        "REVISION",
                        "DOCUMENTACION",
                        "VISITA",
                        "CLIENTE",
                        "APROBACION",
                        "CONFORME",
                    ]
                ):
                    subestado_raw = ln
                    break
            if subestado_raw:
                break

    if norm_clave(subestado_raw) == norm_clave(estado_raw):
        subestado_raw = ""

    return estado_raw, re.sub(r"\s+", " ", subestado_raw).strip()


def conectar_sheets():
    gc = gspread.service_account(filename="credentials.json")
    sh = gc.open(NOMBRE_HOJA)
    return sh, sh.worksheet(PESTAÑA_MATRIZ), sh.worksheet(PESTAÑA_HISTORIAL)


async def iniciar_sesion(page):
    if not USUARIO_SODEXO or not PASSWORD_SODEXO:
        raise ValueError("Faltan USUARIO_SODEXO o PASSWORD_SODEXO.")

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

    await page.click("button[type='submit'], button:has-text('Ingresar'), button:has-text('Iniciar')")
    await page.wait_for_timeout(2000)
    await page.goto("https://portalpro.sodexoapp.pe/#/work-orders", wait_until="networkidle", timeout=30000)
    await page.wait_for_timeout(2000)


async def extraer_ots_portalpro(page):
    try:
        await page.wait_for_selector("table tbody tr", state="visible", timeout=15000)
    except Exception:
        pass

    registros = []
    pagina = 1
    wos_vistos_pagina_anterior = set()

    while pagina <= MAX_PAGINAS:
        rows = await page.query_selector_all("table tbody tr")
        wos_pagina_actual = set()

        for row in rows:
            cells = await row.query_selector_all("td")
            if not cells:
                continue

            textos_raw = [(await c.inner_text()).strip() for c in cells]
            textos_limpios = [" ".join(t.split()) for t in textos_raw]
            wo = textos_limpios[0] if len(textos_limpios) > 0 else ""
            if wo:
                wos_pagina_actual.add(norm_clave(wo))

            if "BCP" not in wo.upper():
                continue

            agencia = textos_limpios[4] if len(textos_limpios) > 4 else ""
            detalle = " | ".join(textos_limpios)
            mt = extraer_mt(detalle)

            estado_raw, subestado_raw = extraer_estado_y_subestado(textos_raw)
            fecha_asignacion_portal = extraer_fecha_asignacion(textos_limpios)

            botones = []
            for t in textos_limpios[-3:]:
                for b in [
                    "Asg. visita",
                    "Doc. inicial",
                    "Enviar cotización",
                    "Info. cotización",
                    "Prog. Trabajo",
                    "Doc. Final",
                ]:
                    if b.lower() in t.lower() and b not in botones:
                        botones.append(b)

            registros.append({
                "wo": norm_clave(wo),
                "agencia": norm_clave(agencia),
                "mt": norm_clave(mt),
                "estado": estado_raw,
                "subestado": subestado_raw,
                "fecha_asignacion": fecha_asignacion_portal,
                "botones": ", ".join(botones),
            })

        print(f"Página {pagina} leída -> OTs BCP acumuladas: {len(registros)}")

        if pagina >= MAX_PAGINAS:
            break

        if wos_pagina_actual and wos_pagina_actual == wos_vistos_pagina_anterior:
            break
        wos_vistos_pagina_anterior = wos_pagina_actual

        sig = str(pagina + 1)
        btn = await page.query_selector(f"button:has-text('{sig}'), a:has-text('{sig}')")
        if btn and await btn.is_enabled():
            await btn.click()
            pagina += 1
            await page.wait_for_timeout(1500)
        else:
            break

    return registros


def buscar_fila_matriz(filas_matriz, wo_portal, mt_portal, agencia_portal):
    candidatos_wo = []
    for idx, fila in enumerate(filas_matriz, start=2):
        wo_sheet = norm_clave(fila[1] if len(fila) > 1 else "")
        if wo_sheet and wo_sheet == wo_portal:
            candidatos_wo.append((idx, fila))

    if not candidatos_wo:
        return None

    if mt_portal:
        for idx, fila in candidatos_wo:
            mt_sheet = norm_clave(fila[4] if len(fila) > 4 else "")
            if mt_sheet == mt_portal:
                return idx, fila

    if agencia_portal:
        for idx, fila in candidatos_wo:
            ag_sheet = norm_clave(fila[3] if len(fila) > 3 else "")
            if agencia_portal in ag_sheet or ag_sheet in agencia_portal:
                return idx, fila

    return candidatos_wo[0]


def enviar_batch_values(sh, updates_data):
    if not updates_data:
        return
    tam_lote = 80
    for i in range(0, len(updates_data), tam_lote):
        lote = updates_data[i : i + tam_lote]
        sh.values_batch_update({
            "valueInputOption": "USER_ENTERED",
            "data": lote,
        })
        if i + tam_lote < len(updates_data):
            time.sleep(1.5)


def aplicar_formato_al_batch(sh, requests_formato):
    if not requests_formato:
        return
    tam_lote = 100
    for i in range(0, len(requests_formato), tam_lote):
        lote = requests_formato[i : i + tam_lote]
        sh.batch_update({"requests": lote})
        if i + tam_lote < len(requests_formato):
            time.sleep(1.5)


def request_borde_fila_an_aq(sheet_id, fila_num):
    borde = {
        "style": ESTILO_BORDE_CELDA,
        "color": COLOR_BORDE_CELDA,
    }
    return {
        "updateBorders": {
            "range": {
                "sheetId": sheet_id,
                "startRowIndex": fila_num - 1,
                "endRowIndex": fila_num,
                "startColumnIndex": 39,  # AN
                "endColumnIndex": 43,    # hasta AQ (exclusivo)
            },
            "top": borde,
            "bottom": borde,
            "left": borde,
            "right": borde,
            "innerHorizontal": borde,
            "innerVertical": borde,
        }
    }


def procesar_actualizaciones(sh, sheet_matriz, sheet_historial, ots_portal):
    ahora_str = datetime.now(TZ_LIMA).strftime("%d/%m/%Y %H:%M:%S")
    sheet_matriz_id = sheet_matriz.id

    filas_matriz = sheet_matriz.get_all_values()[1:]
    filas_hist = sheet_historial.get_all_values()

    mapa_hist_por_wo = {}
    for r_idx, fila in enumerate(filas_hist[1:], start=2):
        wo_h = norm_clave(fila[0] if len(fila) > 0 else "")
        if wo_h:
            mapa_hist_por_wo[wo_h] = {
                "fila_num": r_idx,
                "valores": fila,
            }

    updates_values = []
    nuevas_filas_hist = []
    requests_formato = []

    actualizados_matriz = 0
    actualizados_hist = 0
    creados_hist = 0
    subestados_capturados = 0
    colores_aplicados = 0
    bordes_aplicados = 0

    for ot in ots_portal:
        match = buscar_fila_matriz(filas_matriz, ot["wo"], ot["mt"], ot["agencia"])
        if not match:
            continue

        fila_num, fila_mat = match
        supervisor_mat = (fila_mat[2] if len(fila_mat) > 2 else "").strip()
        agencia_mat = (fila_mat[3] if len(fila_mat) > 3 else "").strip()
        ticket_mat = (fila_mat[4] if len(fila_mat) > 4 else "").strip()

        # Columnas desplazadas en BD MATRIZ:
        # AN (idx 39) = Estado Portal Pro
        # AO (idx 40) = Sub-estado Portal
        # AP (idx 41) = Acción / Botón Activo
        # AQ (idx 42) = Último Cambio Portal
        estado_actual_an = (fila_mat[39] if len(fila_mat) > 39 else "").strip()
        subestado_actual_ao = (fila_mat[40] if len(fila_mat) > 40 else "").strip()
        botones_actual_ap = (fila_mat[41] if len(fila_mat) > 41 else "").strip()

        nuevo_an = ot["estado"]
        nuevo_ao = ot["subestado"]
        nuevo_ap = ot["botones"]

        if nuevo_ao:
            subestados_capturados += 1

        hubo_cambio = (
            norm_clave(estado_actual_an) != norm_clave(nuevo_an)
            or norm_clave(subestado_actual_ao) != norm_clave(nuevo_ao)
            or norm_clave(botones_actual_ap) != norm_clave(nuevo_ap)
        )

        if hubo_cambio:
            updates_values.append({
                "range": f"'{PESTAÑA_MATRIZ}'!AN{fila_num}:AQ{fila_num}",
                "values": [[nuevo_an, nuevo_ao, nuevo_ap, ahora_str]],
            })
            actualizados_matriz += 1

        if nuevo_an in COLORES_ESTADO:
            estilo = COLORES_ESTADO[nuevo_an]
            requests_formato.append({
                "repeatCell": {
                    "range": {
                        "sheetId": sheet_matriz_id,
                        "startRowIndex": fila_num - 1,
                        "endRowIndex": fila_num,
                        "startColumnIndex": 39,  # AN
                        "endColumnIndex": 40,
                    },
                    "cell": {
                        "userEnteredFormat": {
                            "backgroundColor": estilo["bg"],
                            "textFormat": {
                                "foregroundColor": estilo["fg"],
                                "bold": estilo["bold"],
                            },
                        }
                    },
                    "fields": "userEnteredFormat(backgroundColor,textFormat)",
                }
            })
            colores_aplicados += 1

        if hubo_cambio or nuevo_an in COLORES_ESTADO:
            requests_formato.append(request_borde_fila_an_aq(sheet_matriz_id, fila_num))
            bordes_aplicados += 1

        col_hito = MAPA_COL_HISTORIAL.get(nuevo_an)
        fecha_hito = (
            ot["fecha_asignacion"]
            if nuevo_an == "ASIGNADO" and ot.get("fecha_asignacion")
            else ahora_str
        )

        if ot["wo"] not in mapa_hist_por_wo:
            nueva_fila_hist = [ot["wo"], supervisor_mat, agencia_mat, ticket_mat, "", "", "", "", ""]
            if col_hito and 1 <= col_hito <= len(nueva_fila_hist):
                nueva_fila_hist[col_hito - 1] = fecha_hito
            nuevas_filas_hist.append((nueva_fila_hist, ot.get("fecha_asignacion", "")))
            mapa_hist_por_wo[ot["wo"]] = {
                "fila_num": None,
                "valores": nueva_fila_hist,
            }
            creados_hist += 1
        else:
            info_h = mapa_hist_por_wo[ot["wo"]]
            r_hist = info_h["fila_num"]
            fila_h_actual = info_h["valores"]
            if r_hist and col_hito:
                val_existente = fila_h_actual[col_hito - 1] if len(fila_h_actual) >= col_hito else ""
                if not str(val_existente).strip():
                    letra_col = col_num_a_letra(col_hito)
                    updates_values.append({
                        "range": f"'{PESTAÑA_HISTORIAL}'!{letra_col}{r_hist}",
                        "values": [[fecha_hito]],
                    })
                    actualizados_hist += 1

    enviar_batch_values(sh, updates_values)

    if nuevas_filas_hist:
        nuevas_filas_hist.sort(key=lambda par: _clave_orden_llegada(par[0], par[1]))
        filas_ordenadas_para_agregar = [par[0] for par in nuevas_filas_hist]
        time.sleep(1.5)
        sheet_historial.append_rows(filas_ordenadas_para_agregar, value_input_option="USER_ENTERED")

    if requests_formato:
        try:
            time.sleep(1.0)
            aplicar_formato_al_batch(sh, requests_formato)
        except Exception as e:
            print(f"Aviso aplicando formato/bordes en AN:AQ: {e}")

    print(
        f"Resumen -> BD MATRIZ actualizadas: {actualizados_matriz} | "
        f"Subestados detectados: {subestados_capturados} | "
        f"HISTORIAL creadas: {creados_hist}, actualizadas: {actualizados_hist} | "
        f"Colores AN: {colores_aplicados} | Bordes AN:AQ: {bordes_aplicados}"
    )


async def main():
    sh, sheet_matriz, sheet_historial = conectar_sheets()
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(device_scale_factor=2)
        page = await context.new_page()
        await page.route("**/*.{png,jpg,jpeg,svg,woff,woff2,ttf}", lambda route: route.abort())
        try:
            await iniciar_sesion(page)
            ots = await extraer_ots_portalpro(page)
            if ots:
                procesar_actualizaciones(sh, sheet_matriz, sheet_historial, ots)
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
