"""Motor de QA: cruza el sheet de planificación (Estructura / Creatividad 2027)
con los anuncios de Meta de las campañas 2027 y devuelve un reporte JSON."""
import csv
import datetime as dt
import io
import json
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("DATA_DIR") or ROOT / "data")
IMG_DIR = DATA / "img"
EXCEPCIONES = ROOT / "app" / "excepciones.json"
SHEET_ID = "1zLZYqlRMpLiTZhsZIVwFC-4T3SezFE6HqMUcQO0ZmKY"
CAMPAIGN_PREFIX = "2027"
UA = {"User-Agent": "Mozilla/5.0 (QA anuncios NODS)"}

MESES = {"enero": 1, "febrero": 2, "marzo": 3, "abril": 4, "mayo": 5, "junio": 6, "julio": 7,
         "agosto": 8, "septiembre": 9, "setiembre": 9, "octubre": 10, "noviembre": 11, "diciembre": 12}

# Nombres en español (como aparecen en Ads Manager) de las mejoras automáticas
ENHANCEMENT_LABELS = {
    "standard_enhancements": "Agregar detalles al diseño del anuncio",
    "reveal_details_over_time": "Revelar detalles con el tiempo",
    "show_destination_blurbs": "Fragmentos del sitio de destino",
    "product_extensions": "Agregar elementos del catálogo",
    "image_brightness_and_contrast": "Ajustar brillo y contraste",
    "inline_comment": "Comentarios relevantes",
    "show_summary": "Mostrar resumen",
    "translate_voiceover": "Traducir voz en off",
    "ads_with_benefits": "Mostrar lo más destacado",
    "image_uncrop": "Expandir imagen",
    "image_touchups": "Retoques de imagen",
    "image_animation": "Animación de imagen",
    "image_templates": "Plantillas de imagen",
    "text_optimizations": "Optimizaciones de texto",
    "text_translation": "Traducción de texto",
    "enhance_cta": "Mejorar CTA",
    "video_auto_crop": "Recorte automático de video",
    "video_uncrop": "Expandir video",
    "music_generation": "Música generada",
    "advantage_plus_creative": "Advantage+ creative",
    "site_extensions": "Extensiones del sitio",
    "contextual_multi_ads": "Anuncios de varios anunciantes",
}


# ---------------------------------------------------------------- utilidades
ENV_KEYS = ("META_ACCESS_TOKEN", "META_API_VERSION", "META_AD_ACCOUNT_ID", "ANTHROPIC_API_KEY")


def load_env():
    """Variables del archivo .env (uso local) y, por encima, las del entorno (Railway)."""
    env = {}
    f = ROOT / ".env"
    if f.exists():
        for line in f.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    env.update({k: os.environ[k] for k in ENV_KEYS if os.environ.get(k)})
    return env


def norm(s):
    s = unicodedata.normalize("NFC", s or "").replace("’", "'").replace(" ", " ")
    return re.sub(r"\s+", " ", s).strip()


def strip_discount(copy):
    """Saca la frase de descuento del copy para comparar el resto contra el sheet."""
    parts = [p for p in re.split(r"(?<=[.!?¡])\s+|\n+", copy or "") if p.strip()]
    keep = [p for p in parts if not re.search(r"\d{1,2}\s*%", p)]
    return norm(" ".join(keep))


def digits(s):
    return re.sub(r"\D", "", s or "")


class Meta:
    def __init__(self, env):
        self.tok = env["META_ACCESS_TOKEN"]
        self.ver = env.get("META_API_VERSION", "v24.0")
        self.acct = env["META_AD_ACCOUNT_ID"]

    def _get(self, url, tries=4):
        for attempt in range(tries):
            try:
                with urllib.request.urlopen(url, timeout=120) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", "replace").replace(self.tok, "<TOKEN>")
                if e.code >= 500 and attempt < tries - 1:
                    # "reduce the amount of data": reintentar pidiendo páginas más chicas
                    m = re.search(r"([?&]limit=)(\d+)", url)
                    if m and int(m.group(2)) > 10:
                        url = url.replace(m.group(0), f"{m.group(1)}{max(10, int(m.group(2)) // 2)}")
                    time.sleep(3 * (attempt + 1))
                    continue
                limited = ("too many calls" in body.lower() or "request limit" in body.lower()
                           or '"is_transient":true' in body)
                if limited and attempt < tries - 1:
                    time.sleep(90 * (attempt + 1))  # límite de llamadas de Meta: esperar y reintentar
                    continue
                raise RuntimeError(f"Meta API {e.code}: {body[:400]}") from None

    def get(self, path, **params):
        params["access_token"] = self.tok
        return self._get(f"https://graph.facebook.com/{self.ver}/{path}?" + urllib.parse.urlencode(params))

    def get_all(self, path, **params):
        params["access_token"] = self.tok
        url = f"https://graph.facebook.com/{self.ver}/{path}?" + urllib.parse.urlencode(params)
        out = []
        while url:
            r = self._get(url)
            out += r.get("data", [])
            url = r.get("paging", {}).get("next")
        return out


SHEET_TABS = {"Estructura 2027": "1013302865", "Creatividad 2027": "781640815"}


def read_sheet(tab, header_col, header_text="Sigla"):
    """Exporta la pestaña completa (ignora filtros aplicados en el sheet) y devuelve las
    filas desde el encabezado (la fila cuya columna header_col dice 'Sigla')."""
    url = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/export?format=csv&gid={SHEET_TABS[tab]}"
    with urllib.request.urlopen(url, timeout=60) as r:
        rows = list(csv.reader(io.StringIO(r.read().decode("utf-8"))))
    for i, row in enumerate(rows[:10]):
        if len(row) > header_col and row[header_col].strip() == header_text:
            return rows[i:]
    raise RuntimeError(f"No encontré el encabezado '{header_text}' en la pestaña {tab}")


def download(url, dest):
    if dest.exists():
        return dest
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=60) as r:
        dest.write_bytes(r.read())
    return dest


def video_frames(mp4_url, video_id):
    """Descarga el video y arma una lámina con 6 fotogramas (inicio → cierre) para leerla."""
    import subprocess
    import imageio_ffmpeg
    out = IMG_DIR / f"frames_{video_id}.jpg"
    if out.exists():
        return out
    vdir = DATA / "video"
    vdir.mkdir(exist_ok=True)
    mp4 = download(mp4_url, vdir / f"{video_id}.mp4")
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    _, dur = imageio_ffmpeg.count_frames_and_secs(str(mp4))
    tmp = vdir / f"{video_id}_f"
    tmp.mkdir(exist_ok=True)
    times = [dur * f for f in (0.08, 0.25, 0.42, 0.6, 0.78)] + [max(dur - 0.6, 0)]
    for n, t in enumerate(times, 1):
        subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-ss", f"{t:.2f}", "-i", str(mp4),
                        "-frames:v", "1", "-vf", "scale=480:-2", str(tmp / f"f{n}.jpg")], check=True)
    subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-i", str(tmp / "f%d.jpg"),
                    "-vf", "tile=3x2:padding=8:color=white", "-frames:v", "1", str(out)], check=True)
    return out


def preview_mp4(meta, ad_id, placement):
    """URL del MP4 tomada de la vista previa del anuncio (para videos que no están en la biblioteca)."""
    fmt = "INSTAGRAM_STORY" if placement == "Stories y Reels" else "MOBILE_FEED_STANDARD"
    body = (meta.get(f"{ad_id}/previews", ad_format=fmt).get("data") or [{}])[0].get("body", "")
    m = re.search(r'src="([^"]+)"', body)
    if not m:
        return None
    req = urllib.request.Request(m.group(1).replace("&amp;", "&"), headers=UA)
    page = urllib.request.urlopen(req, timeout=60).read().decode("utf-8", "replace")
    found = []
    for raw in re.findall(r'https:(?:\\/|/)(?:[^"\s\\]|\\.)+?\.mp4(?:[^"\s\\]|\\.)*', page):
        try:
            found.append(json.loads(f'"{raw}"').replace("&amp;", "&"))
        except ValueError:
            continue
    found.sort(key=lambda u: "dash" in u)  # preferir el MP4 progresivo (audio + video) al segmento DASH
    return found[0] if found else None


def check_landing(url):
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=20) as r:
            return {"status": r.status, "final_url": r.geturl()}
    except urllib.error.HTTPError as e:
        return {"status": e.code, "final_url": url}
    except Exception as e:  # timeout, DNS, SSL
        return {"status": 0, "final_url": url, "error": str(e)[:120]}


# ---------------------------------------------------------------- planificación
def load_plan():
    est, cre = read_sheet("Estructura 2027", 0), read_sheet("Creatividad 2027", 4)
    m = re.search(r"(\d{1,2})\s*%", " ".join(cre[0]))
    discount = m.group(1) if m else "35"
    programs = {}
    for r in est[1:]:
        sig = r[0].strip().upper()
        if not sig:
            continue
        inicio = None
        if re.match(r"\d{2}/\d{2}/\d{4}", r[4].strip()):
            d, mo, y = r[4].strip().split("/")
            inicio = f"{y}-{mo}-{d}"
        programs[sig] = {
            "sigla": sig, "programa": r[1].strip(), "estado_estructura": r[6].strip(),
            # "#N/A", "#REF!"… son errores de fórmula del sheet: equivalen a no tener landing
            "modalidad": r[7].strip(), "inicio": inicio,
            "landing": "" if r[8].strip().startswith("#") else r[8].strip(),
            "paises": [c for c, ok in (("CL", r[9] == "TRUE"), ("PE", r[10] == "TRUE")) if ok],
            "creatividad": None,
        }
    # Las columnas se buscan por su encabezado: en el sheet agregan o borran columnas
    # (p. ej. se eliminó "Check PX") y con índices fijos todo queda corrido.
    head = [h.strip().lower() for h in cre[0]]

    def col(*nombres):
        for n in nombres:
            for i, h in enumerate(head):
                if h == n or h.startswith(n):
                    return i
        raise RuntimeError(f"No encontré la columna '{nombres[0]}' en Creatividad 2027")

    c_estado, c_copy, c_url = col("estado"), col("copy"), col("url")
    c_ref, c_src, c_med = col("ref"), col("source"), col("medium")
    c_camp, c_link = col("&utm_campaign=", "utm_campaign", "campaign"), col("link final")
    c_lista, c_usd = col("precio lista"), col("precio dólares", "precio dolares")
    c_obs, c_piezas = col("observaciones"), col("piezas")
    for r in cre[1:]:
        r = r + [""] * (len(head) - len(r))  # el CSV recorta celdas vacías al final
        sig = r[4].strip().upper()
        if not sig:
            continue
        row = {"version": r[3].strip(), "estado": r[c_estado].strip(),
               "precio_lista": r[c_lista].strip(), "precio_dcto": r[c_lista + 1].strip(),
               "usd_lista": r[c_usd].strip(), "usd_dcto": r[c_usd + 1].strip(), "copy": r[c_copy].strip(),
               "url_base": r[c_url].strip(), "ref": r[c_ref].split("=", 1)[-1].strip(),
               "utm_source": r[c_src].split("=", 1)[-1].strip(), "utm_medium": r[c_med].split("=", 1)[-1].strip(),
               "utm_campaign": r[c_camp].split("=", 1)[-1].strip(), "link_final": r[c_link].strip(),
               "observaciones": r[c_obs].strip(), "piezas": r[c_piezas].strip()}
        programs.setdefault(sig, {"sigla": sig, "programa": r[2].strip(), "estado_estructura": "",
                                  "modalidad": r[5].strip(), "inicio": None, "landing": "",
                                  "paises": [], "creatividad": None})
        programs[sig]["creatividad"] = row
    for p in programs.values():
        c = p["creatividad"]
        en_pauta = p["estado_estructura"] == "Pauta Activa"
        # "Aprobado PUC" ya tiene el OK del cliente: puede salir aunque falte pasarlo a Implementado.
        implementado = bool(c) and c["estado"].lower().startswith(("implementad", "aprobado puc"))
        # Sin landing en Estructura: todavía no nos compartieron la URL, no se puede activar.
        p["esperando_url"] = en_pauta and not p["landing"]
        # Sin piezas cargadas en Creatividad 2027: todavía no hay nada que revisar.
        p["sin_piezas"] = en_pauta and bool(p["landing"]) and not implementado and not (c and c["piezas"])
        # Con landing y piezas, pero la creatividad no está Implementada: todavía no puede salir.
        p["creatividad_pendiente"] = en_pauta and bool(p["landing"]) and not implementado and not p["sin_piezas"]
        p["debe_correr"] = en_pauta and bool(p["landing"]) and implementado
        p["creatividad_ok"] = implementado
        # Regla para estar activo: Pauta Activa + Implementado o Aprobado PUC. Cualquier otra combinación, no.
        p["puede_activo"] = en_pauta and implementado
        p["descuento"], p["precio_dcto_calc"] = program_discount(c, discount)
    return programs, discount


def program_discount(c, default):
    """Descuento propio del programa: lo que diga Observaciones PUC ("…25% de descuento"), o el que
    surge de los precios de Creatividad 2027; si no, el general. Devuelve (descuento, precio con dcto)."""
    if not c:
        return default, ""
    d = None
    m = re.findall(r"(\d{1,2})\s*%\s*de\s+descuento", c.get("observaciones") or "", re.I)
    if m:
        d = m[-1]
    lista, dcto = digits(c.get("precio_lista")), digits(c.get("precio_dcto"))
    if not d and lista and dcto:
        d = str(round(100 * (1 - int(dcto) / int(lista))))
    d = d or default
    calc = f"${int(lista) * (100 - int(d)) // 100:,}".replace(",", ".") if lista else ""
    # el precio con descuento del sheet vale si corresponde a ese descuento; si no (p. ej. DEIA tiene
    # 25% pero la columna trae el precio con 35%), se usa el calculado
    if dcto and (not lista or abs(int(dcto) - int(digits(calc))) <= int(lista) // 100):
        calc = c.get("precio_dcto")
    return d, calc


# ---------------------------------------------------------------- anuncios
CREATIVE_FIELDS = ("id,body,title,object_type,thumbnail_url,image_url,image_hash,video_id,"
                   "object_story_spec,asset_feed_spec,degrees_of_freedom_spec,contextual_multi_ads")


def ad_sigla(name, campaign, programs):
    compuestas = sorted((s for s in programs if "-" in s), key=len, reverse=True)
    for txt in (name, campaign):
        # siglas compuestas (DSPS-MIEG, IIN-DEIN): el corte por guiones las partiría
        for s in compuestas:
            if re.search(rf"(?<![A-Z0-9]){re.escape(s)}(?![A-Z0-9])", (txt or "").upper()):
                return s
        for tok in re.split(r"[\s\-–|_]+", (txt or "").upper()):
            if tok.strip() in programs:
                return tok.strip()
    return None


def ad_format(name):
    n = name.lower()
    if "video" in n:
        return "video"
    if "img" in n or "imagen" in n:
        return "img"
    return "?"


def placement_of(rule):
    spec = rule.get("customization_spec", {})
    pos = (spec.get("facebook_positions", []) + spec.get("instagram_positions", []))
    if any(p in ("story", "reels", "facebook_reels", "profile_reels") for p in pos):
        return "Stories y Reels"
    if spec.get("publisher_platforms") == ["audience_network"]:
        return "Audience Network"
    if any(p in ("feed", "stream", "profile_feed", "explore_home") for p in pos):
        return "Feed"
    if pos and set(pos) <= {"search", "ig_search"}:
        return "Búsqueda"
    if not spec.get("publisher_platforms") and not pos:
        # regla sin ubicaciones: es la pieza por defecto para todo lo que no cubren las otras reglas
        return DEFAULT_PLACEMENT
    return "Otras ubicaciones"


DEFAULT_PLACEMENT = "__por_defecto__"


def default_label(variants):
    """La pieza por defecto cubre el Feed si no hay una regla propia de Feed; si la hay, solo cubre
    las ubicaciones que quedan (Messenger, Marketplace, columna derecha…)."""
    has_feed = any(v["ubicacion"] == "Feed" for v in variants)
    label = ("Otras ubicaciones (por defecto: Messenger, Marketplace, columna derecha…)" if has_feed
             else "Feed y resto")
    for v in variants:
        if v["ubicacion"] == DEFAULT_PLACEMENT:
            v["ubicacion"] = label
    return variants


def build_variants(cr):
    """Versiones del anuncio: [{ubicacion, copy, titulo, url, image_hash, video_id, thumb}]"""
    out = []
    oss = cr.get("object_story_spec") or {}
    afs = cr.get("asset_feed_spec")
    if afs:
        by_label = {}
        for kind, items in (("body", afs.get("bodies", [])), ("title", afs.get("titles", [])),
                            ("link", afs.get("link_urls", [])), ("image", afs.get("images", [])),
                            ("video", afs.get("videos", []))):
            for it in items:
                for lab in it.get("adlabels", []) or []:
                    by_label[lab["id"]] = (kind, it)
        rules = afs.get("asset_customization_rules") or []
        if rules:
            for rule in sorted(rules, key=lambda r: r.get("priority", 99)):
                def pick(key):
                    lab = rule.get(key) or {}
                    return by_label.get(lab.get("id"), (None, {}))[1]
                img, vid = pick("image_label"), pick("video_label")
                out.append({"ubicacion": placement_of(rule), "copy": pick("body_label").get("text", ""),
                            "titulo": pick("title_label").get("text", ""),
                            "url": pick("link_url_label").get("website_url"),
                            "image_hash": img.get("hash"), "video_id": vid.get("video_id"),
                            "thumb": vid.get("thumbnail_url")})
        else:
            bodies = afs.get("bodies") or [{}]
            links = afs.get("link_urls") or [{}]
            media = (afs.get("images") or []) + (afs.get("videos") or []) or [{}]
            for i, m in enumerate(media):
                out.append({"ubicacion": "Todas" if len(media) == 1 else f"Versión {i + 1}",
                            "copy": bodies[min(i, len(bodies) - 1)].get("text", ""),
                            "titulo": ((afs.get("titles") or [{}])[0]).get("text", ""),
                            "url": links[min(i, len(links) - 1)].get("website_url"),
                            "image_hash": m.get("hash"), "video_id": m.get("video_id"),
                            "thumb": m.get("thumbnail_url")})
    for key in ("link_data", "video_data"):
        d = oss.get(key)
        if not d:
            continue
        cta_link = ((d.get("call_to_action") or {}).get("value") or {}).get("link")
        children = d.get("child_attachments") or []
        if children:
            for i, ch in enumerate(children):
                out.append({"ubicacion": f"Tarjeta {i + 1}", "copy": d.get("message", ""), "titulo": ch.get("name", ""),
                            "url": ch.get("link"), "image_hash": ch.get("image_hash"),
                            "video_id": ch.get("video_id"), "thumb": ch.get("picture")})
        else:
            out.append({"ubicacion": "Todas", "copy": d.get("message", ""),
                        "titulo": d.get("name") or d.get("title", ""), "url": d.get("link") or cta_link,
                        "image_hash": d.get("image_hash"), "video_id": d.get("video_id"),
                        "thumb": d.get("image_url") or d.get("picture")})
    if not out:
        out.append({"ubicacion": "Todas", "copy": cr.get("body", ""), "titulo": cr.get("title", ""),
                    "url": None, "image_hash": cr.get("image_hash"), "video_id": cr.get("video_id"),
                    "thumb": cr.get("thumbnail_url")})
    return default_label(out)


# La API las devuelve OPT_IN pero Ads Manager no las muestra ni deja apagarlas: no se marcan.
# Productos necesita catálogo y traducir voz en off necesita Idiomas activado: sin eso Ads Manager
# las muestra apagadas aunque la API diga OPT_IN.
HIDDEN_ENHANCEMENTS = {"show_destination_blurbs", "product_extensions", "translate_voiceover"}


def enhancements(cr, fmt=None):
    res = []
    for f, v in ((cr.get("degrees_of_freedom_spec") or {}).get("creative_features_spec") or {}).items():
        # las mejoras de imagen no se aplican a un video (Ads Manager no las muestra)
        if fmt == "video" and f.startswith("image_"):
            continue
        # los anuncios de imagen no tienen "Experiencias interactivas" en Ads Manager
        if fmt == "img" and f in ("reveal_details_over_time", "ads_with_benefits"):
            continue
        if v.get("enroll_status") == "OPT_IN" and f not in HIDDEN_ENHANCEMENTS:
            res.append({"key": f, "label": ENHANCEMENT_LABELS.get(f, f.replace("_", " "))})
    if (cr.get("contextual_multi_ads") or {}).get("enroll_status") == "OPT_IN":
        res.append({"key": "contextual_multi_ads", "label": ENHANCEMENT_LABELS["contextual_multi_ads"]})
    return res


def preparacion(rows, p, today):
    """¿Los anuncios pausados de un programa están listos en Meta y solo falta prenderlos?
    Usa los mismos controles que a los activos (guardados en row['preparacion_obs'])."""
    prep = [r for r in rows if r.get("preparacion")]
    if not prep:
        return {"listo": False, "falta": ["No hay anuncios 2027 armados para este programa"], "prender": []}
    falta, prender, paises = [], [], set()
    for r in prep:
        me = r.get("meta_estado") or {}
        if r["estado"] in ("DISAPPROVED", "WITH_ISSUES") or me.get("revision"):
            falta.append(f"«{r['name']}» está rechazado o tiene observaciones de Meta")
        elif r["estado"] == "PENDING_REVIEW":
            falta.append(f"«{r['name']}» está en revisión de Meta")
        if not me.get("presupuesto"):
            falta.append(f"«{r['conjunto']}» no tiene presupuesto (ni en la campaña ni en el conjunto)")
        if me.get("fin_conjunto") and me["fin_conjunto"][:10] < today.isoformat():
            falta.append(f"«{r['conjunto']}» tiene la fecha de fin vencida ({me['fin_conjunto'][:10]})")
        for nivel, key in (("campaña", "campana"), ("conjunto", "conjunto"), ("anuncios", "anuncio")):
            if me.get(key) != "ACTIVE" and nivel not in prender:
                prender.append(nivel)
        for o in r.get("preparacion_obs", []):
            if o["severidad"] == "error":
                falta.append(f"«{r['name']}» — {o['control']}: {o['detalle']}")
        if any((v.get("vision") or {}).get("pendiente") for v in r["variantes"]):
            falta.append(f"«{r['name']}»: piezas sin leer todavía")
        paises |= set(r["paises"])
    sin_pais = sorted(set(p["paises"]) - paises)
    if sin_pais:
        falta.append(f"Ningún conjunto segmenta {', '.join(sin_pais)}")
    falta = list(dict.fromkeys(falta))
    return {"listo": not falta, "falta": falta, "prender": prender}


def apply_exceptions(report):
    """Saca del reporte lo que el equipo ya revisó y dejó así a propósito (app/excepciones.json:
    lista de {ad_id, control, motivo, fecha}). Quedan aparte en report["ignoradas"]."""
    try:
        exc = {(e["ad_id"], e["control"]): e for e in json.loads(EXCEPCIONES.read_text(encoding="utf-8"))}
    except FileNotFoundError:
        exc = {}
    keep, ignored = [], []
    for i in report["issues"]:
        e = exc.get((i["ad_id"], i["control"]))
        if e:
            ignored.append({**i, "motivo": e.get("motivo", ""), "ignorada_desde": e.get("fecha", "")})
        else:
            keep.append(i)
    report["issues"], report["ignoradas"] = keep, ignored
    left = {(i["ad_id"], i.get("campo")) for i in keep}
    by_id = {a["id"]: a for a in report["anuncios"]}
    for i in ignored:
        a = by_id.get(i["ad_id"])
        if a and i.get("campo") and (i["ad_id"], i["campo"]) not in left:
            a["checks"][i["campo"]] = "ok"


def track_history(programs):
    """Recuerda desde cuándo cada programa tiene su estado actual en Creatividad 2027 y desde
    cuándo está apto (Implementado / Aprobado PUC). Fechas desconocidas (antes del inicio del
    seguimiento) quedan en None. Devuelve la fecha de inicio del seguimiento."""
    path = DATA / "historial_programas.json"
    now = dt.datetime.now().isoformat(timespec="minutes")
    try:
        hist = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        hist = {}
    meta = hist.setdefault("_seguimiento", {"inicio": now})
    for sig, p in programs.items():
        est = (p.get("creatividad") or {}).get("estado", "")
        apto = bool(p["debe_correr"])
        h = hist.get(sig)
        if h is None:
            h = {"estado": est, "estado_desde": None, "apto": apto, "apto_desde": None}
        else:
            if h["estado"] != est:
                h["estado"], h["estado_desde"] = est, now
            if apto and not h["apto"]:
                h["apto_desde"] = now
            if not apto:
                h["apto_desde"] = None
            h["apto"] = apto
        hist[sig] = h
        p["apto_desde"], p["estado_creatividad_desde"] = h["apto_desde"], h["estado_desde"]
    path.write_text(json.dumps(hist, ensure_ascii=False, indent=1), encoding="utf-8")
    return meta["inicio"]


def promo_deadline(text, today):
    """Detecta 'hasta el 30 de noviembre' y devuelve la fecha (año actual o siguiente)."""
    m = re.search(r"hasta el (\d{1,2}) de (\w+)", (text or "").lower())
    if not m or m.group(2) not in MESES:
        return None
    day, month = int(m.group(1)), MESES[m.group(2)]
    for year in (today.year, today.year + 1):
        try:
            d = dt.date(year, month, day)
        except ValueError:
            return None
        if (d - today).days > -200:
            return d
    return None


# ---------------------------------------------------------------- reporte
def run(progress=lambda msg: None, use_api=True):
    env = load_env()
    meta = Meta(env)
    am = f"https://www.facebook.com/adsmanager/manage/ads/edit?act={meta.acct}&selected_ad_ids="
    camp_link = f"https://www.facebook.com/adsmanager/manage/campaigns?act={meta.acct}&selected_campaign_ids="
    today = dt.date.today()
    IMG_DIR.mkdir(parents=True, exist_ok=True)

    progress("Leyendo el sheet de planificación")
    programs, discount = load_plan()

    progress("Leyendo anuncios de Meta")
    ads = meta.get_all(
        f"act_{meta.acct}/ads", limit=40,
        fields=("id,name,status,effective_status,created_time,updated_time,ad_review_feedback,issues_info,"
                "campaign{id,name,status,effective_status,daily_budget,lifetime_budget,updated_time},"
                "adset{id,name,status,effective_status,targeting,end_time,daily_budget,lifetime_budget,updated_time},"
                f"creative.thumbnail_width(600).thumbnail_height(600){{{CREATIVE_FIELDS}}}"),
        filtering=json.dumps([{"field": "campaign.name", "operator": "CONTAIN", "value": CAMPAIGN_PREFIX}]))
    ads = [a for a in ads if a["campaign"]["name"].strip().startswith(CAMPAIGN_PREFIX)]

    progress("Leyendo gasto de los últimos 7 días")
    spend = {x["ad_id"]: float(x.get("spend", 0)) for x in meta.get_all(
        f"act_{meta.acct}/insights", level="ad", fields="ad_id,spend", date_preset="last_7d", limit=500,
        filtering=json.dumps([{"field": "campaign.name", "operator": "CONTAIN", "value": CAMPAIGN_PREFIX}]))}

    # imágenes por hash
    hashes = set()
    for a in ads:
        for v in build_variants(a.get("creative") or {}):
            if v["image_hash"]:
                hashes.add(v["image_hash"])
    img_urls = {}
    hl = sorted(hashes)
    for i in range(0, len(hl), 50):
        for im in meta.get_all(f"act_{meta.acct}/adimages", hashes=json.dumps(hl[i:i + 50]), fields="hash,url"):
            img_urls[im["hash"]] = im["url"]

    # Anuncios "en preparación": programas que deben estar en pauta y no tienen ningún anuncio activo.
    # Se revisan con los mismos controles para saber si en Meta están listos y solo falta prenderlos.
    active_sigs = {ad_sigla(a["name"], a["campaign"]["name"], programs) for a in ads
                   if a["effective_status"] == "ACTIVE"}
    prep_ids = set()
    for a in ads:
        s = ad_sigla(a["name"], a["campaign"]["name"], programs)
        listo_plan = programs[s]["debe_correr"] or (programs[s]["esperando_url"] and programs[s]["creatividad_ok"]) if s else False
        if (a["effective_status"] != "ACTIVE" and s and listo_plan and s not in active_sigs
                and a["status"] != "ARCHIVED" and a["effective_status"] not in ("ARCHIVED", "DELETED")):
            prep_ids.add(a["id"])
    prep_issues = defaultdict(list)

    progress("Revisando landings")
    urls = set()
    for a in ads:
        if a["effective_status"] == "ACTIVE" or a["id"] in prep_ids:
            for v in build_variants(a.get("creative") or {}):
                if v["url"]:
                    urls.add(v["url"])
    with ThreadPoolExecutor(8) as ex:
        landing = dict(zip(urls, ex.map(check_landing, urls)))

    issues = []

    def issue(control, sev, ad, sigla, detalle, campo=None, bloquea=False):
        if ad and ad["id"] in prep_ids:  # anuncio en preparación: va a su checklist, no al reporte
            prep_issues[ad["id"]].append({"control": control, "severidad": sev, "detalle": detalle})
            if not bloquea:
                return
            # lo que impide prenderlo (landing equivocada) sale igual como error en el reporte
            detalle = f"Pausado, por prender — no prender así. {detalle}"
        issues.append({"control": control, "severidad": sev, "ad_id": ad["id"] if ad else "",
                       "ad_name": ad["name"] if ad else "", "sigla": sigla or "",
                       "detalle": detalle, "campo": campo,
                       "link": am + ad["id"] if ad else "",
                       "gasto7d": round(spend.get(ad["id"], 0)) if ad else 0})

    out_ads = []
    by_sigla = defaultdict(list)
    progress("Aplicando controles")
    for a in ads:
        cr = a.get("creative") or {}
        sig = ad_sigla(a["name"], a["campaign"]["name"], programs)
        fmt = ad_format(a["name"])
        active = a["effective_status"] == "ACTIVE"
        geo = (a["adset"].get("targeting") or {}).get("geo_locations") or {}
        variants = build_variants(cr)
        for v in variants:
            v["image_url"] = img_urls.get(v["image_hash"]) if v["image_hash"] else None
            if not v["image_url"] and v.get("video_id"):
                v["image_url"] = cr.get("thumbnail_url") if len(variants) == 1 else v.get("thumb")
            if not v["image_url"]:
                v["image_url"] = cr.get("thumbnail_url")
            v["local_img"] = None
            if v["image_url"]:
                key = re.sub(r"\W", "", v["image_hash"] or f"{a['id']}_{variants.index(v)}")
                try:
                    v["local_img"] = "img/" + download(v["image_url"], IMG_DIR / f"{key}.jpg").name
                except Exception:
                    pass
        row = {"id": a["id"], "name": a["name"], "sigla": sig, "formato": fmt,
               "estado": a["effective_status"], "campana": a["campaign"]["name"],
               "campana_id": a["campaign"]["id"], "estado_campana": a["campaign"].get("effective_status", ""),
               "conjunto": a["adset"]["name"], "paises": geo.get("countries", []),
               "creado": a.get("created_time", "")[:10], "gasto7d": round(spend.get(a["id"], 0)),
               "link": am + a["id"], "variantes": variants, "mejoras": [],
               "checks": {}, "preparacion": a["id"] in prep_ids,
               "meta_estado": {"anuncio": a.get("status"), "conjunto": a["adset"].get("status"),
                               "campana": a["campaign"].get("status"),
                               "presupuesto": bool(a["campaign"].get("daily_budget") or a["campaign"].get("lifetime_budget")
                                                   or a["adset"].get("daily_budget") or a["adset"].get("lifetime_budget")),
                               "fin_conjunto": a["adset"].get("end_time"),
                               "revision": bool(a.get("ad_review_feedback")) or bool(a.get("issues_info"))}}
        out_ads.append(row)
        if sig:
            by_sigla[sig].append(row)
        if not active and a["id"] not in prep_ids:
            if a["effective_status"] in ("DISAPPROVED", "WITH_ISSUES"):
                issue("Alertas", "error", a, sig, f"Anuncio {a['effective_status']} en Meta")
            continue

        p = programs.get(sig) if sig else None
        c = (p or {}).get("creatividad") or {}
        ck = row["checks"]

        # 1. programa
        if not sig:
            ck["programa"] = "error"
            issue("Programas", "error", a, None, "No se reconoce la sigla del programa en el nombre del anuncio")
        elif not p["puede_activo"] and a["id"] not in prep_ids:
            ck["programa"] = "error"
            issue("Programas", "error", a, sig,
                  f"Activo pero no debería: para estar activo necesita Pauta Activa en Estructura + Implementado o "
                  f"Aprobado PUC en Creatividad. Hoy: Estructura = '{p['estado_estructura'] or '—'}', "
                  f"Creatividad = '{(c.get('estado') or 'sin fila')}'")
        else:
            ck["programa"] = "ok"

        # 2. país (por conjunto: no puede segmentar países fuera del plan)
        if p:
            got, exp = set(row["paises"]), set(p["paises"])
            extra = got - exp
            ck["pais"] = "ok"
            if extra:
                ck["pais"] = "error"
                issue("País", "error", a, sig, f"Segmenta {', '.join(sorted(extra))} y el plan no lo incluye "
                                               f"(conjunto '{row['conjunto']}')")
            if not got and geo:
                ck["pais"] = "warn"
                issue("País", "warn", a, sig, f"Segmentación por regiones/ciudades, revisar: {list(geo)}")

        # 3. contenido
        if c:
            # El copy puede variar respecto de Creatividad 2027 (variaciones de paid media):
            # no es error; la comparación queda visible en el detalle del anuncio.
            ck["url"] = ck["descuento"] = "ok"
            for v in variants:
                if v["ubicacion"] == "Audience Network":
                    continue  # Audience Network está deshabilitado en la cuenta: no se publica
                body = v["copy"] or ""
                where = f" ({v['ubicacion']})" if len(variants) > 1 else ""
                dto = p.get("descuento") or discount  # cada programa puede tener su propio descuento
                if f"{dto}%" not in body.replace(" %", "%"):
                    ck["descuento"] = "error"
                    issue("Descuento", "error", a, sig, f"El copy{where} no menciona el {dto}% de descuento")
                dl = promo_deadline(body, today)
                if dl and dl < today:
                    ck["descuento"] = "error"
                    issue("Descuento", "error", a, sig, f"El copy{where} promete un plazo vencido ({dl:%d/%m/%Y})")
                url = v["url"]
                if not url:
                    ck["url"] = "error"
                    issue("URL", "error", a, sig, f"Sin URL de destino{where}")
                    continue
                u = urllib.parse.urlparse(url)
                q = dict(urllib.parse.parse_qsl(u.query))
                # La URL raíz (landing) distinta a Creatividad 2027 es error; las UTM distintas, aviso.
                errs, utms, warns = [], [], []
                base_got = f"{u.scheme}://{u.netloc}{u.path}".rstrip("/")
                if c["url_base"] and base_got != c["url_base"].rstrip("/"):
                    vieja = " — es la landing de la campaña 2026" if "/landings/meta/" in u.path else ""
                    errs.append(f"landing {base_got} (esperada {c['url_base']}){vieja}")
                lnd = landing.get(url)
                if lnd and (lnd["status"] >= 400 or lnd["status"] == 0):
                    errs.append(f"la landing responde {lnd['status'] or 'sin conexión'}")
                elif lnd and urllib.parse.urlparse(lnd["final_url"]).path.rstrip("/") != u.path.rstrip("/"):
                    warns.append(f"la landing redirige a {lnd['final_url'][:90]}")
                for k in ("ref", "utm_source", "utm_medium", "utm_campaign"):
                    if c[k] and q.get(k) != c[k]:
                        utms.append(f"{k}={q.get(k) or '—'} (esperado {c[k]})")
                # utm_term: img / video; con número (video2, img3) es otra pieza diferenciada, es válido
                term = q.get("utm_term") or ""
                if fmt in ("img", "video") and not re.fullmatch(rf"{fmt}\d*", term):
                    utms.append(f"utm_term={term or '—'} (esperado {fmt})")
                if errs:
                    ck["url"] = "error"
                    issue("URL", "error", a, sig, f"URL{where}: " + "; ".join(errs), "url", bloquea=True)
                if utms:
                    ck["url"] = ck["url"] if ck["url"] == "error" else "warn"
                    issue("URL", "warn", a, sig, f"UTM{where}: " + "; ".join(utms), "url")
                if warns:
                    ck["url"] = ck["url"] if ck["url"] == "error" else "warn"
                    issue("URL", "warn", a, sig, f"URL{where}: " + "; ".join(warns), "url")
            # consistencia entre ubicaciones: misma landing en Stories/Reels y Feed (el programa de la
            # pieza lo compara vision.py; el copy puede variar a propósito)
            if len(variants) > 1:
                ck["ubicaciones"] = "ok"
                paths = {urllib.parse.urlparse(v["url"] or "").path.rstrip("/") for v in variants}
                for label, vals in (("landing", paths),):
                    if len(vals) > 1:
                        ck["ubicaciones"] = "error"
                        issue("Ubicaciones", "error", a, sig,
                              f"El {label} no es el mismo en todas las ubicaciones "
                              f"({' / '.join(v['ubicacion'] for v in variants)})")
            # los videos vienen en una sola versión para todas las ubicaciones (así los entrega el cliente): no se alerta
            if (not any(v["ubicacion"] == "Stories y Reels" for v in variants) and len(variants) == 1
                    and not variants[0].get("video_id")):
                issue("Alertas", "warn", a, sig, "Sin pieza específica para Stories y Reels (una sola versión para todo)")

        # 4. mejoras automáticas: desactivado. Lo que devuelve la API (creative_features_spec) no coincide
        # con lo que muestra Ads Manager y marcaba mejoras que el anuncio no tiene. enhancements() queda
        # para cuando haya una fuente confiable.

        # alertas de entrega
        # desde el último cambio del anuncio, conjunto o campaña (p. ej. cuando se prendió), no desde que se creó
        cambios = [x.get("updated_time") or x.get("created_time") or "" for x in (a, a.get("adset") or {}, a["campaign"])]
        desde = max(c[:10] for c in cambios)
        if active and desde and (today - dt.date.fromisoformat(desde)).days >= 3 and spend.get(a["id"], 0) == 0:
            issue("Alertas", "warn", a, sig, "Activo, sin gasto en los últimos 7 días y sin cambios hace 3 días o más")

    # fotogramas de los videos activos
    progress("Extrayendo fotogramas de los videos")
    video_jobs = [(a, v) for a in out_ads if a["estado"] == "ACTIVE" for v in a["variantes"] if v.get("video_id")]
    if any(not (IMG_DIR / f"frames_{v['video_id']}.jpg").exists() for _, v in video_jobs):
        sources = {x["id"]: x.get("source") for x in meta.get_all(f"act_{meta.acct}/advideos", fields="id,source", limit=100)}
    else:
        sources = {}
    if video_jobs:

        def frames(job):
            a, v = job
            try:
                if not (IMG_DIR / f"frames_{v['video_id']}.jpg").exists():
                    url = sources.get(v["video_id"]) or preview_mp4(meta, a["id"], v["ubicacion"])
                    if not url:
                        return
                    video_frames(url, v["video_id"])
                v["frames_img"] = f"img/frames_{v['video_id']}.jpg"
            except Exception as e:
                v["frames_error"] = str(e)[:120]

        with ThreadPoolExecutor(4) as ex:
            list(ex.map(frames, video_jobs))

    # lectura de piezas (precio y programa): cache + API si hay key; lo demás queda pendiente
    progress("Leyendo piezas")
    import vision
    vision_info = vision.apply(out_ads, programs, discount, issue,
                               api_key=env.get("ANTHROPIC_API_KEY") if use_api else None)

    for r in out_ads:
        if r["preparacion"]:
            r["preparacion_obs"] = prep_issues.get(r["id"], [])

    # programas
    hist_inicio = track_history(programs)
    out_programs = []
    for sig, p in sorted(programs.items()):
        rows = by_sigla.get(sig, [])
        act = [r for r in rows if r["estado"] == "ACTIVE"]
        if not p["debe_correr"] and not act and not p["esperando_url"] and not p["creatividad_pendiente"]                 and not p["sin_piezas"]:
            continue
        if p["esperando_url"] and not act:
            estado = "sin_landing"
        elif p["sin_piezas"] and not act:
            estado = "sin_piezas"
        elif p["creatividad_pendiente"] and not act:
            # Creatividad en revisión: es el flujo normal, no una observación (solo se muestra el estado).
            estado = "creatividad_pendiente"
        elif act:
            # Puede estar activo: Pauta Activa + Implementado o Aprobado PUC (la landing no bloquea)
            estado = "ok" if p["puede_activo"] else "sobra"
        else:
            estado = "pausado" if p["debe_correr"] and rows else "sin_anuncios" if p["debe_correr"] else "sobra"
        if act and p["puede_activo"] and (p["creatividad"] or {}).get("estado", "").lower().startswith("aprobado puc"):
            issues.append({"control": "Programas", "severidad": "warn", "ad_id": "", "ad_name": "", "sigla": sig,
                           "detalle": "Activo con «Aprobado PUC» en Creatividad 2027: está bien, solo falta pasarlo a "
                                      "«Implementado» en el sheet (no es error)", "campo": None, "link": "", "gasto7d": 0})
        got = sorted({c for r in act for c in r["paises"]})
        # Hace cuánto quedó apto (Aprobado PUC / Implementado): no es lo mismo hoy que hace días
        p["dias_atraso"] = None
        if p["debe_correr"] and not act:
            if p["apto_desde"]:
                p["dias_atraso"] = (today - dt.date.fromisoformat(p["apto_desde"][:10])).days
                cuando = ("hoy" if p["dias_atraso"] == 0 else
                          f"el {dt.date.fromisoformat(p['apto_desde'][:10]):%d/%m}, hace {p['dias_atraso']} "
                          f"día{'s' if p['dias_atraso'] != 1 else ''}")
                sev_prog = "warn" if p["dias_atraso"] == 0 else "error"
                atraso = f" Pasó a «{p['creatividad']['estado']}» en Creatividad 2027 {cuando}."
            else:
                sev_prog = "error"
                atraso = (f" Ya estaba en «{p['creatividad']['estado']}» antes del "
                          f"{dt.date.fromisoformat(hist_inicio[:10]):%d/%m} (el seguimiento de fechas empezó ese día).")
        p["meta_listo"] = None
        if p["esperando_url"] and p["creatividad_ok"] and not act and rows:
            p["meta_listo"] = preparacion(rows, p, today)  # informativo: falta la landing en el sheet
        if p["debe_correr"] and not act:
            p["meta_listo"] = preparacion(rows, p, today)
            ml = p["meta_listo"]
            if ml["listo"]:
                atraso += f" En Meta está todo listo: solo falta prender ({', '.join(ml['prender']) or 'activar'})."
            else:
                atraso += f" En Meta falta: {'; '.join(ml['falta'][:4])}{' …' if len(ml['falta']) > 4 else ''}."
        if p["debe_correr"] or (act and p["puede_activo"]):
            if not act and rows:
                camps = {}
                for r in rows:
                    camps.setdefault(r["campana_id"], r)
                for cid, r in camps.items():
                    estado_camp = {"PAUSED": "pausada", "CAMPAIGN_PAUSED": "pausada", "ARCHIVED": "archivada",
                                   "ADSET_PAUSED": "activa pero con los conjuntos pausados"}.get(
                        r["estado_campana"] if r["estado_campana"] != "ACTIVE" else r["estado"], "sin anuncios activos")
                    issues.append({"control": "Programas", "severidad": sev_prog, "ad_id": "", "ad_name": "",
                                   "campaign_id": cid, "campaign_name": r["campana"], "sigla": sig,
                                   "detalle": f"El programa debería estar en pauta y la campaña está {estado_camp}.{atraso}",
                                   "campo": None, "link": camp_link + cid, "gasto7d": 0})
            elif not rows:
                issues.append({"control": "Programas", "severidad": sev_prog, "ad_id": "", "ad_name": "", "sigla": sig,
                               "detalle": f"Debería estar activo y no tiene anuncios 2027 creados.{atraso}", "campo": None,
                               "link": "", "gasto7d": 0})
            missing = sorted(set(p["paises"]) - set(got))
            if act and missing:
                for r in act:
                    issues.append({"control": "País", "severidad": "error", "ad_id": r["id"], "ad_name": r["name"],
                                   "sigla": sig, "detalle": f"El programa debe salir también en {', '.join(missing)} "
                                                            f"y ningún conjunto activo lo segmenta",
                                   "campo": None, "link": r["link"], "gasto7d": r["gasto7d"]})
                    r["checks"]["pais"] = "error"
            if p["inicio"] and p["inicio"] < today.isoformat():
                issues.append({"control": "Alertas", "severidad": "warn", "ad_id": "", "ad_name": "", "sigla": sig,
                               "detalle": f"La fecha de inicio del sheet ({p['inicio']}) ya pasó", "campo": None,
                               "link": "", "gasto7d": 0})
        out_programs.append({**{k: p[k] for k in ("sigla", "programa", "estado_estructura", "inicio", "paises",
                                                  "debe_correr", "puede_activo", "esperando_url", "creatividad_pendiente", "sin_piezas",
                                                  "descuento", "precio_dcto_calc",
                                                  "landing", "apto_desde", "estado_creatividad_desde", "dias_atraso",
                                                  "meta_listo")},
                             "estado": estado, "paises_meta": got, "anuncios": len(act),
                             "anuncios_total": len(rows), "gasto7d": sum(r["gasto7d"] for r in act),
                             "creatividad": p["creatividad"]})

    seen, uniq = set(), []
    for i in issues:
        k = (i["control"], i["ad_id"], i.get("campaign_id"), i["sigla"], i["detalle"])
        if k not in seen:
            seen.add(k)
            uniq.append(i)
    report = {"generado": dt.datetime.now().isoformat(timespec="seconds"), "cuenta": meta.acct,
              "descuento_vigente": discount, "programas": out_programs,
              "anuncios": out_ads, "issues": uniq, "vision": vision_info}
    apply_exceptions(report)
    (DATA / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    progress("Listo")
    return report


if __name__ == "__main__":
    import sys
    r = run(progress=print, use_api="--sin-api" not in sys.argv)
    v = r["vision"]
    print(f"{len(r['anuncios'])} anuncios, {len(r['issues'])} observaciones; "
          f"piezas leídas {v['leidas']}, pendientes {v['pendientes']} (ver data/pending_vision.json)")
