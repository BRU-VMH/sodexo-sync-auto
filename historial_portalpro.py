import asyncio
import os
import re
import time
from datetime import datetime
import zoneinfo
from playwright.async_api import async_playwright
import gspread
from gspread_formatting import CellFormat, Color, format_cell_ranges

TZ_LIMA = zoneinfo.ZoneInfo("America/Lima")

USUARIO_SODEXO = os.environ.get("USUARIO_SODEXO", "")
PASSWORD_SODEXO = os.environ.get("PASSWORD_SODEXO", "")

NOMBRE_HOJA = "BD PROGRAMA 2026"
PESTAÑA_MATRIZ = "BD MATRIZ"
PESTAÑA_HISTORIAL = "HISTORIAL PORTAL PRO"
MAX_PAGINAS = 25

# Colores RGB (0 a 1) para Estado Portal Pro (Columna AL en BD MATRIZ)
COLORES_ESTADO = {
    "ASIGNADO": CellFormat(
        backgroundColor=Color(0.95, 0.96, 0.98),
        textFormat={"foregroundColor": Color(0.15, 0.20, 0.28), "bold": True},
    ),
    "EN COTIZACION": CellFormat(
        backgroundColor=Color(0.90, 0.95, 1.0),
        textFormat={"foregroundColor": Color(0.05, 0.30, 0.65), "bold": True},
    ),
    "APROBADO": CellFormat(
        backgroundColor=Color(0.88, 0.98, 0.92),
        textFormat={"foregroundColor": Color(0.05, 0.45, 0.20), "bold": True},
    ),
    "PROGRAMACION DE TRABAJOS": CellFormat(
        backgroundColor=Color(1.0, 0.97, 0.85),
        textFormat={"foregroundColor": Color(0.55, 0.35, 0.0), "bold": True},
    ),
    "TERMINADO": CellFormat(
        backgroundColor=Color(0.93, 0.89, 1.0),
        textFormat={"foregroundColor": Color(0.32, 0.12, 0.58), "bold": True},
    ),
    "VALIDADO": CellFormat(
        backgroundColor=Color(0.85, 0.92, 1.0),
        textFormat={"foregroundColor": Color(0.10, 0.25, 0.55), "bold": True},
    ),
    "ANULADO": CellFormat(
        backgroundColor=Color(0.96, 0.96, 0.96),
        textFormat={"foregroundColor": Color(0.45, 0.45, 0.45), "bold": False},
    ),
}

# Mapeo de estado normalizado -> columna (1-based) en HISTORIAL PORTAL PRO (E=5, F=6, G=7, H=8, I=9)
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

            textos = [" ".join((await c.inner_text()).split()) for c in cells]
            wo = textos[0] if len(textos) > 0 else ""
            if wo:
                wos_pagina_actual.add(norm_clave(wo))

            if "BCP" not in wo.upper():
                continue

            agencia = textos[4] if len(textos) > 4 else ""
            detalle = " | ".join(textos)
            mt = extraer_mt(detalle)

            estado_raw = ""
            subestado_raw = ""
            for t in textos:
                u = norm_clave(t)
                for candidato in [
                    "PROGRAMACION DE TRABAJOS",
                    "EN COTIZACION",
                    "ASIGNADO",
                    "APROBADO",
                    "TERMINADO",
                    "VALIDADO",
                    "ANULADO",
                ]:
                    if candidato in u:
                        if not estado_raw:
                            estado_raw = candidato
                        elif candidato != estado_raw and not subestado_raw:
                            subestado_raw = t

            botones = []
            for t in textos[-3:]:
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
                "subestado": subestado_raw.strip(),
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


def procesar_actualizaciones(sh, sheet_matriz, sheet_historial, ots_portal):
    ahora_str = datetime.now(TZ_LIMA).strftime("%d/%m/%Y %H:%M:%S")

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
    formatos_al = []

    actualizados_matriz = 0
    actualizados_hist = 0
    creados_hist = 0

    for ot in ots_portal:
        match = buscar_fila_matriz(filas_matriz, ot["wo"], ot["mt"], ot["agencia"])
        if not match:
            continue

        fila_num, fila_mat = match
        supervisor_mat = (fila_mat[2] if len(fila_mat) > 2 else "").strip()
        agencia_mat = (fila_mat[3] if len(fila_mat) > 3 else "").strip()
        ticket_mat = (fila_mat[4] if len(fila_mat) > 4 else "").strip()

        estado_actual_al = (fila_mat[37] if len(fila_mat) > 37 else "").strip()
        subestado_actual_am = (fila_mat[38] if len(fila_mat) > 38 else "").strip()
        botones_actual_an = (fila_mat[39] if len(fila_mat) > 39 else "").strip()

        nuevo_al = ot["estado"]
        nuevo_am = ot["subestado"]
        nuevo_an = ot["botones"]

        hubo_cambio = (
            norm_clave(estado_actual_al) != norm_clave(nuevo_al)
            or norm_clave(subestado_actual_am) != norm_clave(nuevo_am)
            or norm_clave(botones_actual_an) != norm_clave(nuevo_an)
        )

        if hubo_cambio:
            updates_values.append({
                "range": f"'{PESTAÑA_MATRIZ}'!AL{fila_num}:AO{fila_num}",
                "values": [[nuevo_al, nuevo_am, nuevo_an, ahora_str]],
            })
            actualizados_matriz += 1

        if nuevo_al in COLORES_ESTADO:
            formatos_al.append((f"AL{fila_num}", COLORES_ESTADO[nuevo_al]))

        col_hito = MAPA_COL_HISTORIAL.get(nuevo_al)

        if ot["wo"] not in mapa_hist_por_wo:
            nueva_fila_hist = [ot["wo"], supervisor_mat, agencia_mat, ticket_mat, "", "", "", "", ""]
            if col_hito:
                nueva_fila_hist[col_hito - 1] = ahora_str
            nuevas_filas_hist.append(nueva_fila_hist)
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
                        "values": [[ahora_str]],
                    })
                    actualizados_hist += 1

    enviar_batch_values(sh, updates_values)

    if nuevas_filas_hist:
        time.sleep(1.5)
        sheet_historial.append_rows(nuevas_filas_hist, value_input_option="USER_ENTERED")

    if formatos_al:
        try:
            time.sleep(1.0)
            format_cell_ranges(sheet_matriz, formatos_al)
        except Exception as e:
            print(f"Aviso aplicando colores en AL: {e}")

    print(
        f"Resumen -> BD MATRIZ actualizadas: {actualizados_matriz} | "
        f"HISTORIAL creadas: {creados_hist}, actualizadas: {actualizados_hist} | "
        f"Colores AL: {len(formatos_al)}"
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
