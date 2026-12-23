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

FILA_INICIO = 2156
FILA_FIN = 2203
MAX_PAGINAS_REPARACION = 60  # Sube temporalmente para cubrir OTs más antiguas
DRY_RUN = True                # Primero True para auditar; luego False para aplicar
LIMPIAR_NO_ENCONTRADAS = True # Limpia AN:AQ y color si es basura y no está en PortalPro

ESTADOS_CONOCIDOS = [
    "PROGRAMACION DE TRABAJOS",
    "EN COTIZACION",
    "ASIGNADO",
    "APROBADO",
    "TERMINADO",
    "VALIDADO",
    "ANULADO",
]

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


def norm_clave(texto):
    if not texto:
        return ""
    t = str(texto).strip().upper()
    for a, b in (("Á", "A"), ("É", "E"), ("Í", "I"), ("Ó", "O"), ("Ú", "U"), ("Ü", "U")):
        t = t.replace(a, b)
    return re.sub(r"\s+", " ", t)


def extraer_mt(texto):
    if not texto:
        return ""
    m = re.search(r"\b(MT\d{6,12})\b", str(texto).upper())
    return m.group(1) if m else ""


def extraer_estado_y_subestado(textos):
    estado_raw = ""
    subestado_raw = ""
    for t in textos:
        lineas = [re.sub(r"\s+", " ", ln).strip() for ln in t.splitlines() if ln.strip()]
        if not lineas:
            continue
        texto_norm = norm_clave(t)
        estado_en_celda = next((c for c in ESTADOS_CONOCIDOS if c in texto_norm), "")
        if estado_en_celda and not estado_raw:
            estado_raw = estado_en_celda
            candidatos = []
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
                    candidatos.append(ln_limpio)
            if candidatos:
                subestado_raw = " ".join(candidatos)
    if norm_clave(subestado_raw) == norm_clave(estado_raw):
        subestado_raw = ""
    return estado_raw, re.sub(r"\s+", " ", subestado_raw).strip()


def conectar_sheets():
    gc = gspread.service_account(filename="credentials.json")
    sh = gc.open(NOMBRE_HOJA)
    return sh, sh.worksheet(PESTAÑA_MATRIZ)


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
    wos_prev = set()
    while pagina <= MAX_PAGINAS_REPARACION:
        rows = await page.query_selector_all("table tbody tr")
        wos_act = set()
        for row in rows:
            cells = await row.query_selector_all("td")
            if not cells:
                continue
            textos_raw = [(await c.inner_text()).strip() for c in cells]
            textos_limpios = [" ".join(t.split()) for t in textos_raw]
            wo = textos_limpios[0] if textos_limpios else ""
            if wo:
                wos_act.add(norm_clave(wo))
            if "BCP" not in wo.upper():
                continue
            agencia = textos_limpios[4] if len(textos_limpios) > 4 else ""
            mt = extraer_mt(" | ".join(textos_limpios))
            estado_raw, subestado_raw = extraer_estado_y_subestado(textos_raw)
            botones = [
                b for b in [
                    "Asg. visita", "Doc. inicial", "Enviar cotización",
                    "Info. cotización", "Prog. Trabajo", "Doc. Final",
                ]
                if any(b.lower() in t.lower() for t in textos_limpios[-3:])
            ]
            registros.append({
                "wo": norm_clave(wo),
                "agencia": norm_clave(agencia),
                "mt": norm_clave(mt),
                "estado": estado_raw,
                "subestado": subestado_raw,
                "botones": ", ".join(botones),
            })
        print(f"Página {pagina} -> acumuladas: {len(registros)}")
        if pagina >= MAX_PAGINAS_REPARACION or (wos_act and wos_act == wos_prev):
            break
        wos_prev = wos_act
        sig = str(pagina + 1)
        btn = await page.query_selector(f"button:has-text('{sig}'), a:has-text('{sig}')")
        if btn and await btn.is_enabled():
            await btn.click()
            pagina += 1
            await page.wait_for_timeout(1500)
        else:
            break
    return registros


def enviar_batch_values(sh, updates_data):
    for i in range(0, len(updates_data), 80):
        sh.values_batch_update({"valueInputOption": "USER_ENTERED", "data": updates_data[i:i + 80]})
        time.sleep(1.2)


def aplicar_batch_formato(sh, requests_formato):
    for i in range(0, len(requests_formato), 100):
        sh.batch_update({"requests": requests_formato[i:i + 100]})
        time.sleep(1.2)


def reparar_rango(sh, sheet_matriz, ots_portal):
    ahora_str = datetime.now(TZ_LIMA).strftime("%d/%m/%Y %H:%M:%S")
    sheet_id = sheet_matriz.id
    rango_vals = sheet_matriz.get(f"B{FILA_INICIO}:AQ{FILA_FIN}")

    mapa_wo = {ot["wo"]: ot for ot in ots_portal if ot.get("wo")}
    mapa_mt = {ot["mt"]: ot for ot in ots_portal if ot.get("mt")}

    updates_values = []
    requests_formato = []
    reparadas = 0
    limpiadas = 0
    sin_match = []

    for offset, fila in enumerate(rango_vals):
        fila_num = FILA_INICIO + offset
        wo_mat = norm_clave(fila[0] if len(fila) > 0 else "")     # B
        mt_mat = norm_clave(fila[3] if len(fila) > 3 else "")     # E
        an_act = (fila[38] if len(fila) > 38 else "").strip()  # AN

        parece_roto = any(
            k in an_act.lower()
            for k in ["doc. inicial", "enviar cot", "info. cot", "asg. visita", "prog. trabajo", "doc. final"]
        )

        ot = mapa_wo.get(wo_mat) or mapa_mt.get(mt_mat)
        if ot:
            print(f"[MATCH] Fila {fila_num} ({wo_mat}) -> {ot['estado']}")
            if not DRY_RUN:
                updates_values.append({
                    "range": f"'{PESTAÑA_MATRIZ}'!AN{fila_num}:AQ{fila_num}",
                    "values": [[ot["estado"], ot["subestado"], ot["botones"], ahora_str]],
                })
                estilo = COLORES_ESTADO.get(ot["estado"])
                if estilo:
                    requests_formato.append({
                        "repeatCell": {
                            "range": {
                                "sheetId": sheet_id,
                                "startRowIndex": fila_num - 1,
                                "endRowIndex": fila_num,
                                "startColumnIndex": 39,  # AN
                                "endColumnIndex": 40,
                            },
                            "cell": {
                                "userEnteredFormat": {
                                    "backgroundColor": estilo["bg"],
                                    "textFormat": {"foregroundColor": estilo["fg"], "bold": estilo["bold"]},
                                }
                            },
                            "fields": "userEnteredFormat(backgroundColor,textFormat)",
                        }
                    })
            reparadas += 1
        else:
            sin_match.append((fila_num, wo_mat, parece_roto))
            if parece_roto:
                print(f"[ROTO SIN MATCH] Fila {fila_num} ({wo_mat}) -> AN='{an_act}'")
                if not DRY_RUN and LIMPIAR_NO_ENCONTRADAS:
                    updates_values.append({
                        "range": f"'{PESTAÑA_MATRIZ}'!AN{fila_num}:AQ{fila_num}",
                        "values": [["", "", "", ""]],
                    })
                    requests_formato.append({
                        "repeatCell": {
                            "range": {
                                "sheetId": sheet_id,
                                "startRowIndex": fila_num - 1,
                                "endRowIndex": fila_num,
                                "startColumnIndex": 39,
                                "endColumnIndex": 43,
                            },
                            "cell": {
                                "userEnteredFormat": {
                                    "backgroundColor": {"red": 1, "green": 1, "blue": 1},
                                    "textFormat": {"foregroundColor": {"red": 0, "green": 0, "blue": 0}, "bold": False},
                                }
                            },
                            "fields": "userEnteredFormat(backgroundColor,textFormat)",
                        }
                    })
                    limpiadas += 1

    if not DRY_RUN:
        enviar_batch_values(sh, updates_values)
        aplicar_batch_formato(sh, requests_formato)

    print(
        f"Resumen 2156:2203 (DRY_RUN={DRY_RUN}) -> "
        f"reparadas desde portal: {reparadas} | limpiadas: {limpiadas} | sin match: {len(sin_match)}"
    )


async def main():
    sh, sheet_matriz = conectar_sheets()
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(device_scale_factor=2)
        page = await context.new_page()
        await page.route("**/*.{png,jpg,jpeg,svg,woff,woff2,ttf}", lambda route: route.abort())
        try:
            await iniciar_sesion(page)
            ots = await extraer_ots_portalpro(page)
            if ots:
                reparar_rango(sh, sheet_matriz, ots)
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
