"""Frena claves escritas en el código. No muestra nunca el valor encontrado.

  python scripts/control_claves.py            revisa todo lo versionado (GitHub)
  python scripts/control_claves.py --staged   revisa lo que se va a commitear (hook)

Si es un falso positivo, agregar control-claves: permitido en esa línea o en
un comentario justo arriba. No detecta claves sueltas, sin un nombre que las delate.
"""
import re
import subprocess
import sys

PATRONES = [
    ("token JWT", r"eyJ[\w-]{15,}\.eyJ[\w-]{15,}\.[\w-]{10,}"),
    ("base de datos con contraseña", r"\b(?:postgres(?:ql)?|mysql|rediss?|mongodb|amqps?)(?:\+\w+)?://[^\s:'\"/@]*:(?P<v>[^\s@'\"]{6,})@(?P<host>[^\s'\"/:]+)"),
    ("clave de OpenAI o Anthropic", r"\bsk-(?:proj-|ant-|svcacct-)?[A-Za-z0-9_-]{32,}"),
    ("token de GitHub", r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_\w{30,})"),
    ("clave de Google", r"\bAIza[\w-]{35}|\bGOCSPX-[\w-]{20,}"),
    ("clave de AWS", r"\bAKIA[A-Z0-9]{16}\b"),
    ("token de Slack", r"\bxox[abprs]-[\w-]{20,}"),
    ("token de Meta", r"(?<![\w+/=])EAA[A-Za-z0-9]{60,}"),
    ("clave privada", r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----(?!\\n\.\.\.)"),
    ("clave hexadecimal", r"['\"=][0-9a-fA-F]{32}(?:[0-9a-fA-F]{8,96})?(?:['\"\s]|$)"),
    ("contraseña o clave escrita", r"(?i)(?:api_?key|secret|password|token)\w*[\"']?\s*(?::\s*str\s*)?[:=]\s*[\"'](?P<v>[A-Za-z0-9+/_=-]{24,})[\"']"),
    ("clave en archivo de entorno", r"^\s*(?:export\s+)?[A-Z0-9_]*(?:KEY|SECRET|PASSWORD|TOKEN)[A-Z0-9_]*=(?P<v>[A-Za-z0-9+/_=-]{24,})\s*$"),
]
PATRONES = [(nombre, re.compile(p)) for nombre, p in PATRONES]
# Texto que tiene que estar sí o sí para que valga la pena buscar (en minúsculas): ahorra mucho tiempo
MARCAS = {
    "token JWT": ["eyj"], "base de datos con contraseña": ["://"], "clave de OpenAI o Anthropic": ["sk-"],
    "token de GitHub": ["ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_"], "clave de Google": ["aiza", "gocspx-"],
    "clave de AWS": ["akia"], "token de Slack": ["xox"], "token de Meta": ["eaa"], "clave privada": ["private key"],
    "contraseña o clave escrita": ["apikey", "api_key", "secret", "password", "token"],
}
ARCHIVOS_PROHIBIDOS = re.compile(r"(^|/)(\.env(\.(?!([^/]+\.)?(example|sample|template)$)[^/]+)?|\.claude/settings\.local\.json)$")
OMITIR = re.compile(r"(?i)((package-lock\.json|pnpm-lock\.yaml|yarn\.lock|poetry\.lock|uv\.lock|skills-lock\.json)$|\.(png|jpe?g|gif|ico|svg|pdf|xlsx?|woff2?|ttf|zip|map)$|(^|/)skills/ecc/)")
MAXIMO = 5_000_000  # los archivos de datos más grandes no se revisan, pero se avisa
PERMITIDO = "control-claves: permitido"
HOST_LOCAL = {"localhost", "127.0.0.1", "db", "postgres", "redis", "host", "host.docker.internal"}


def git(*args):
    return subprocess.run(["git", *args], capture_output=True, check=True).stdout


def es_ejemplo(m):
    grupos = m.groupdict()
    valor = grupos.get("v") or ""
    if re.search(r"whatsapp\.com[^\s\"']{0,120}token=$", m.string[max(0, m.start() - 150):m.start()]):  # link público de un anuncio
        return True
    if (grupos.get("host") or "").lower() in HOST_LOCAL:
        return True
    if re.search(r"(?i)password|contrase|clave|example|change_?(?:me|this)|cambi[ae]|your[-_]|\btu[-_]|\*\*\*|xxx|[<${]", valor):
        return True
    if re.search(r"(.)\1{15}", m.group(0)):  # relleno: ffffffff...
        return True
    # Un nombre (solo letras y guiones) no es una clave, salvo que mezcle mayúsculas y minúsculas al azar
    saltos = len(re.findall(r"(?=[a-z][A-Z]|[A-Z][a-z])", valor))
    return "host" not in grupos and bool(valor) and not re.search(r"\d", valor) and (saltos < len(valor) * 0.3 or not re.search(r"[A-Z]{2}", valor))


def revisar(ruta, texto):
    minusculas = texto.lower()
    patrones = [(n, p) for n, p in PATRONES if n not in MARCAS or any(m in minusculas for m in MARCAS[n])]
    anterior = ""
    for numero, linea in enumerate(texto.splitlines(), 1):
        permitida = PERMITIDO in linea or PERMITIDO in anterior and re.match(r"\s*(#|//)", anterior)
        anterior = linea
        if permitida:
            continue
        # Huellas de commits o archivos, y librerías minificadas (tablas de colores)
        es_huella = len(linea) > 5000 or re.search(r"(?i)commit|integrity|\bsha|sha\d|checksum", linea)
        for nombre, patron in patrones:
            if es_huella and nombre == "clave hexadecimal":
                continue
            if any(not es_ejemplo(m) for m in patron.finditer(linea)):
                yield f"{ruta}:{numero}: {nombre}"
                break


def main():
    preparado = "--staged" in sys.argv
    orden = ["diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"] if preparado else ["ls-files", "-z"]
    problemas = []
    for ruta in filter(None, git(*orden).decode("utf-8").split("\0")):
        if ARCHIVOS_PROHIBIDOS.search(ruta):
            problemas.append(f"{ruta}: este archivo no se sube")
            continue
        if OMITIR.search(ruta):
            continue
        try:
            datos = git("show", f":{ruta}") if preparado else open(ruta, "rb").read()
        except (OSError, subprocess.CalledProcessError):
            continue
        if b"\0" in datos[:8000]:
            continue
        if len(datos) > MAXIMO:
            print(f"Sin revisar por tamaño: {ruta}")
        else:
            problemas += revisar(ruta, datos.decode("utf-8", "ignore"))
    if problemas:
        print("Hay claves o archivos que no se deben subir:\n  " + "\n  ".join(problemas))
        print("\nPasalas a una variable de entorno. Si alguna ya se subió, además hay que cambiarla.")
        return 1
    print("Sin claves escritas en el código.")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
