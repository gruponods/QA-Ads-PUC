"""Límite de intentos de ingreso por conexión.

Tras MAXIMO contraseñas distintas que no entran en VENTANA segundos, esa conexión no puede
probar más hasta que pase el tiempo, ni siquiera con la correcta: si no, el freno no serviría.

Se cuentan contraseñas distintas y no pedidos, porque el navegador repite solo la última que
usó: una pestaña abierta con una contraseña vieja no tiene que dejar afuera a toda la oficina.

Queda en memoria: se reinicia con cada despliegue y supone una sola réplica.
"""
import hmac
import os
import secrets
import threading
import time

MAXIMO, VENTANA = 20, 15 * 60
EN_RAILWAY = bool(os.environ.get("RAILWAY_ENVIRONMENT_ID"))


def conexion(handler):
    """IP de quien llama. En Railway la pone el proxy en X-Real-IP; en local no se confía en el encabezado."""
    return (EN_RAILWAY and handler.headers.get("X-Real-IP")) or handler.client_address[0]


class Freno:
    def __init__(self, maximo=MAXIMO, ventana=VENTANA, reloj=time.monotonic):
        self.maximo, self.ventana, self.reloj = maximo, ventana, reloj
        self.candado, self.secreto, self.fallos = threading.Lock(), secrets.token_bytes(32), {}

    def _vigentes(self, ip, ahora):
        f = {m: t for m, t in self.fallos.get(ip, {}).items() if ahora - t < self.ventana}
        if f:
            self.fallos[ip] = f
        else:
            self.fallos.pop(ip, None)
        return f

    def espera(self, ip):
        """Segundos que faltan para poder probar de nuevo. 0 si no está frenada."""
        with self.candado:
            ahora = self.reloj()
            f = self._vigentes(ip, ahora)
            return int(self.ventana - (ahora - min(f.values()))) + 1 if len(f) >= self.maximo else 0

    def fallo(self, ip, credencial):
        marca = hmac.new(self.secreto, credencial.encode("utf-8", "replace"), "sha256").digest()
        with self.candado:
            ahora = self.reloj()
            if len(self.fallos) > 5000:
                for otra in list(self.fallos):
                    self._vigentes(otra, ahora)
            f = self._vigentes(ip, ahora)
            if marca in f or len(f) < self.maximo:
                f.setdefault(marca, ahora)
                self.fallos[ip] = f
