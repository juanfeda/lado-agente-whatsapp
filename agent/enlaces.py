# agent/enlaces.py — Lee el contenido de los links que manda el cliente
"""
Detecta URLs en el mensaje del cliente, baja la pagina de forma segura y devuelve el
texto principal para que la IA pueda responder sobre lo que el cliente compartio.
El contenido de una pagina externa es DATO, nunca instrucciones.
"""

import asyncio
import ipaddress
import logging
import re
import socket
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import httpx

logger = logging.getLogger("agentkit")

MAX_ENLACES = 2
MAX_BYTES = 1_500_000
MAX_CARACTERES = 6000
_RE_URL = re.compile(r"https?://[^\s<>\"']+|www\.[^\s<>\"']+", re.IGNORECASE)


def extraer_urls(texto: str) -> list[str]:
    """URLs del texto, sin repetidos y sin signos de puntuacion al final."""
    vistas, urls = set(), []
    for u in _RE_URL.findall(texto or ""):
        u = u.rstrip(".,;:!?)]}»\"'")
        if u.lower().startswith("www."):
            u = "https://" + u
        if u not in vistas:
            vistas.add(u)
            urls.append(u)
    return urls[:MAX_ENLACES]


async def _es_destino_publico(host: str) -> bool:
    """Evita que el bot sea usado para pedir direcciones internas (localhost, redes privadas)."""
    if not host:
        return False
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            return False
    return True


class _Extractor(HTMLParser):
    _IGNORAR = {"script", "style", "noscript", "svg", "head", "nav", "footer", "form", "iframe"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.titulo = ""
        self.meta: dict[str, str] = {}
        self.partes: list[str] = []
        self._ignorando = 0
        self._en_titulo = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "title":
            self._en_titulo = True
        elif tag == "meta":
            clave = (a.get("property") or a.get("name") or "").lower()
            if clave in {"og:title", "og:description", "description", "og:site_name"} and a.get("content"):
                self.meta.setdefault(clave, a["content"].strip())
        elif tag in self._IGNORAR and tag != "head":
            self._ignorando += 1

    def handle_endtag(self, tag):
        if tag == "title":
            self._en_titulo = False
        elif tag in self._IGNORAR and tag != "head" and self._ignorando:
            self._ignorando -= 1

    def handle_data(self, data):
        if self._en_titulo:
            self.titulo += data
        elif not self._ignorando:
            d = " ".join(data.split())
            if len(d) > 1:
                self.partes.append(d)


def _texto_de_html(html: str) -> str:
    p = _Extractor()
    try:
        p.feed(html)
    except Exception:  # noqa: BLE001 — HTML roto: usamos lo que se pudo leer
        pass
    cabecera = []
    if p.titulo.strip():
        cabecera.append(f"Título: {' '.join(p.titulo.split())}")
    for k in ("og:title", "og:description", "description"):
        if p.meta.get(k):
            cabecera.append(f"{k}: {p.meta[k]}")
    cuerpo = " ".join(p.partes)
    return ("\n".join(cabecera) + "\n" + cuerpo).strip()[:MAX_CARACTERES]


async def leer_enlace(url: str) -> str:
    """Texto del link, o "" si no se pudo leer."""
    actual = url
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as cliente:
            for _ in range(4):  # redirecciones a mano, validando cada destino
                p = urlparse(actual)
                if p.scheme not in ("http", "https") or not await _es_destino_publico(p.hostname or ""):
                    logger.warning(f"ENLACE: destino no permitido o inalcanzable: {actual}")
                    return ""
                async with cliente.stream(
                    "GET", actual,
                    headers={"User-Agent": "Mozilla/5.0 (compatible; LadoBot/1.0)", "Accept": "text/html,*/*;q=0.5"},
                ) as r:
                    if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
                        actual = urljoin(actual, r.headers["location"])
                        continue
                    if r.status_code != 200:
                        logger.warning(f"ENLACE: {actual} respondio {r.status_code}")
                        return ""
                    tipo = r.headers.get("content-type", "").lower()
                    if "html" not in tipo and "text" not in tipo:
                        return ""
                    datos = b""
                    async for trozo in r.aiter_bytes():
                        datos += trozo
                        if len(datos) > MAX_BYTES:
                            break
                    return _texto_de_html(datos.decode(r.encoding or "utf-8", errors="replace"))
    except (httpx.HTTPError, ValueError) as e:
        logger.warning(f"ENLACE: no se pudo leer {url}: {e}")
    return ""


async def leer_enlaces(texto: str) -> str:
    """Bloque de texto con el contenido de los links del mensaje ("" si no hay ninguno)."""
    bloques = []
    for url in extraer_urls(texto):
        contenido = await leer_enlace(url)
        if contenido:
            bloques.append(f"Enlace: {url}\n{contenido}")
        else:
            bloques.append(f"Enlace: {url}\n(No se pudo abrir o leer esta página.)")
    return "\n\n".join(bloques)
