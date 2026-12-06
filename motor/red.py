"""Lectura de páginas web: igual que un navegador, pero sin pantalla.

- Respeta robots.txt (si el parámetro está en Sí).
- Hace una pausa entre solicitudes al mismo sitio.
- Si la página llega casi vacía y está activado, la abre con Playwright.
- En modo prueba lee páginas guardadas en pruebas/paginas (sin internet).
"""
import json
import time
import urllib.robotparser
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import requests


@dataclass
class Respuesta:
    url: str
    estado: int          # código HTTP; 0 = no respondió; -1 = bloqueado por robots.txt
    html: str = ""
    error: str = ""

    @property
    def ok(self):
        return self.estado == 200 and bool(self.html)


class Lector:
    def __init__(self, agente, pausa=3, espera=20, respetar_robots=True, usar_navegador=False, carpeta_prueba=None):
        self.agente = agente
        self.pausa = float(pausa)
        self.espera = float(espera)
        self.respetar_robots = respetar_robots
        self.usar_navegador = usar_navegador
        self.sesion = requests.Session()
        self.sesion.headers.update({"User-Agent": agente, "Accept-Language": "es,en;q=0.8"})
        self._ultimo = {}
        self._robots = {}
        self.mapa_prueba = None
        if carpeta_prueba:
            carpeta = Path(carpeta_prueba)
            self.carpeta_prueba = carpeta
            self.mapa_prueba = json.loads((carpeta / "mapa.json").read_text(encoding="utf-8"))

    # -- robots.txt -------------------------------------------------------
    def _permitido(self, url):
        if not self.respetar_robots:
            return True
        p = urlparse(url)
        base = f"{p.scheme}://{p.netloc}"
        if base not in self._robots:
            rp = urllib.robotparser.RobotFileParser()
            r = self._descargar(base + "/robots.txt", revisar_robots=False)
            if r.estado == 200:
                rp.parse(r.html.splitlines())
            else:
                rp.parse([])  # sin robots.txt = permitido
            self._robots[base] = rp
        return self._robots[base].can_fetch(self.agente, url)

    # -- descarga ---------------------------------------------------------
    def _esperar_turno(self, url):
        dominio = urlparse(url).netloc
        transcurrido = time.time() - self._ultimo.get(dominio, 0)
        if self.mapa_prueba is None and transcurrido < self.pausa:
            time.sleep(self.pausa - transcurrido)
        self._ultimo[dominio] = time.time()

    def _descargar(self, url, revisar_robots=True):
        if self.mapa_prueba is not None:
            archivo = self.mapa_prueba.get(url) or self.mapa_prueba.get(url.rstrip("/"))
            if not archivo:
                return Respuesta(url, 404, error="No existe en las páginas de prueba")
            return Respuesta(url, 200, (self.carpeta_prueba / archivo).read_text(encoding="utf-8"))
        if revisar_robots and not self._permitido(url):
            return Respuesta(url, -1, error="robots.txt no permite leer esta página")
        self._esperar_turno(url)
        try:
            r = self.sesion.get(url, timeout=self.espera, allow_redirects=True)
            tipo = r.headers.get("Content-Type", "")
            if "html" not in tipo and "xml" not in tipo and "text" not in tipo:
                return Respuesta(r.url, r.status_code, error=f"No es una página web ({tipo})")
            r.encoding = r.encoding or r.apparent_encoding
            return Respuesta(r.url, r.status_code, r.text)
        except requests.RequestException as e:
            return Respuesta(url, 0, error=str(e)[:200])

    def leer(self, url, forzar_navegador=False):
        r = self._descargar(url)
        poco_texto = r.ok and len(r.html) < 3000
        if (forzar_navegador or (self.usar_navegador and poco_texto)) and r.estado != -1 and self.mapa_prueba is None:
            return self._leer_con_navegador(url) or r
        return r

    def _leer_con_navegador(self, url):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return None
        try:
            with sync_playwright() as pw:
                nav = pw.chromium.launch()
                pagina = nav.new_page(user_agent=self.agente)
                resp = pagina.goto(url, timeout=self.espera * 1000, wait_until="networkidle")
                html = pagina.content()
                estado = resp.status if resp else 200
                final = pagina.url
                nav.close()
                return Respuesta(final, estado, html)
        except Exception as e:  # noqa: BLE001 - cualquier fallo del navegador se reporta
            return Respuesta(url, 0, error=f"Navegador: {str(e)[:150]}")

    # -- texto de una página enlazada o de un PDF (fechas, bases, términos) -------------------
    def leer_texto(self, url, maximo=6000):
        """Texto legible de una página web o de un PDF ('' si no se puede). Respeta robots.txt y la pausa por sitio."""
        if self.mapa_prueba is not None:
            archivo = self.mapa_prueba.get(url) or self.mapa_prueba.get(url.rstrip("/"))
            if not archivo:
                return ""
            contenido = (self.carpeta_prueba / archivo).read_text(encoding="utf-8")
            return (contenido if archivo.endswith(".txt") else _texto_de_html(contenido))[:maximo]
        if not self._permitido(url):
            return ""
        self._esperar_turno(url)
        try:
            r = self.sesion.get(url, timeout=min(self.espera, 10), allow_redirects=True, stream=True)
            if r.status_code != 200:
                return ""
            tipo = r.headers.get("Content-Type", "").lower()
            datos = r.raw.read(8_000_000, decode_content=True)  # un PDF muy grande no se lee entero
        except (requests.RequestException, OSError):
            return ""
        if "pdf" in tipo or urlparse(url).path.lower().endswith(".pdf") or datos[:5] == b"%PDF-":
            return _texto_de_pdf(datos)[:maximo]
        if "html" in tipo or "text" in tipo:
            return _texto_de_html(datos.decode(r.encoding or "utf-8", errors="ignore"))[:maximo]
        return ""


def _texto_de_html(html):
    from .extraer import _sopa, _texto_visible
    sopa = _sopa(html)
    for t in sopa(["nav", "header", "footer"]):
        t.decompose()
    return _texto_visible(sopa)


def _texto_de_pdf(datos, paginas=12):
    """Texto de las primeras páginas de un PDF (las bases suelen traer fechas y montos al comienzo)."""
    try:
        import io
        from pypdf import PdfReader
        lector = PdfReader(io.BytesIO(datos))
        partes = []
        for pagina in lector.pages[:paginas]:
            partes.append(pagina.extract_text() or "")
        import re
        return re.sub(r"\s+", " ", " ".join(partes)).strip()
    except Exception:  # noqa: BLE001 - sin pypdf o un PDF dañado: simplemente no se usa
        return ""
