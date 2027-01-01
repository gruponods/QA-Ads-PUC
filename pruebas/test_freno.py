"""Límite de intentos de ingreso, contra el servidor real. Correr: python -m unittest discover pruebas"""
import base64
import http.client
import os
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
os.environ["APP_PASSWORD"] = "clave-de-prueba"
import freno  # noqa: E402
import server  # noqa: E402


def pide(puerto, usuario, clave, ip="1.1.1.1", ruta="/", auth=True):
    c = http.client.HTTPConnection("127.0.0.1", puerto, timeout=20)
    h = {"X-Real-IP": ip}
    if auth:
        h["Authorization"] = "Basic " + base64.b64encode(f"{usuario}:{clave}".encode()).decode()
    c.request("GET", ruta, headers=h)
    r = c.getresponse()
    r.read()
    c.close()
    return r.status, r.getheader("Retry-After"), r.getheader("WWW-Authenticate")


class Limite(unittest.TestCase):
    def setUp(self):
        self.ahora = 1000.0
        freno.EN_RAILWAY = True
        server.FRENO = freno.Freno(reloj=lambda: self.ahora)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.p = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def agota(self, ip="1.1.1.1"):
        return [pide(self.p, "general", f"mala-{i}", ip)[0] for i in range(freno.MAXIMO)]

    def test_entra_con_la_correcta(self):
        self.assertEqual(pide(self.p, "general", "clave-de-prueba")[0], 200)

    def test_frena_y_no_sirve_ni_la_correcta(self):
        self.assertEqual(set(self.agota()), {401})
        estado, espera, pregunta = pide(self.p, "general", "clave-de-prueba")
        self.assertEqual((estado, pregunta), (429, None))
        self.assertGreater(int(espera), 0)
        self.assertEqual(pide(self.p, "general", "clave-de-prueba", "2.2.2.2")[0], 200)    # otra conexión entra
        self.assertEqual(pide(self.p, "", "", ruta="/health", auth=False)[0], 200)

    def test_se_libera_al_pasar_el_tiempo(self):
        self.agota()
        self.ahora += freno.VENTANA + 1
        self.assertEqual(pide(self.p, "general", "clave-de-prueba")[0], 200)

    def test_repetir_la_misma_o_no_mandar_nada_no_frena(self):
        for _ in range(freno.MAXIMO + 5):
            self.assertEqual(pide(self.p, "general", "vieja")[0], 401)
            self.assertEqual(pide(self.p, "", "", auth=False)[0], 401)
        self.assertEqual(pide(self.p, "general", "clave-de-prueba")[0], 200)

    def test_entrar_bien_no_borra_los_fallos(self):
        for i in range(freno.MAXIMO - 1):
            pide(self.p, "general", f"mala-{i}")
        self.assertEqual(pide(self.p, "general", "clave-de-prueba")[0], 200)
        pide(self.p, "general", "mala-final")
        self.assertEqual(pide(self.p, "general", "clave-de-prueba")[0], 429)

    def test_pedidos_a_la_par(self):
        with ThreadPoolExecutor(16) as x:
            r = list(x.map(lambda i: pide(self.p, "general", f"par-{i}")[0], range(60)))
        self.assertGreater(r.count(429), 0)
        self.assertEqual(pide(self.p, "general", "clave-de-prueba")[0], 429)

    def test_fuera_de_railway_no_se_cree_el_encabezado(self):
        freno.EN_RAILWAY = False
        for i in range(freno.MAXIMO):
            pide(self.p, "general", f"mala-{i}", f"9.9.9.{i}")
        self.assertEqual(pide(self.p, "general", "clave-de-prueba", "8.8.8.8")[0], 429)


if __name__ == "__main__":
    unittest.main()
