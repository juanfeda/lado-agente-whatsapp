# agent/main.py — Servidor FastAPI + Webhook de WhatsApp
# Generado por AgentKit

"""
Servidor principal del agente.
Funciona con cualquier proveedor (Zernio, Meta) gracias a la capa de providers.
"""

import asyncio
import logging
import base64
import os
import re
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import timedelta

from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse

from agent.brain import generar_respuesta, obtener_mensaje_error
from agent.memory import (
    ahora,
    desmarcar_derivado,
    guardar_mensaje,
    inicializar_db,
    liberar_evento,
    limpiar_etapa,
    limpiar_eventos_viejos,
    limpiar_historial,
    limpiar_mensajes_viejos,
    marcar_actividad,
    marcar_derivado,
    marcar_etapa,
    marcar_evento_procesado,
    marcar_ultimo_cliente,
    mensajes_recientes_de,
    obtener_derivacion,
    obtener_etapa,
    obtener_historial,
    obtener_ultima_actividad,
    obtener_ultimo_cliente,
)
from agent.providers import obtener_proveedor
from agent.providers.base import MensajeEntrante
from agent.enlaces import extraer_urls, leer_enlaces
from agent.transcripcion import transcribir, transcripcion_disponible
from agent.tools import OPERADOR_ALQUILERES, crear_lead_crm, notificar_operador, operador_para

load_dotenv()

ENVIRONMENT = os.getenv("ENVIRONMENT", "development")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("agentkit")
# En desarrollo queremos el detalle de NUESTRO agente, no el de las librerias.
# Poner el nivel raiz en DEBUG llena la terminal de ruido de aiosqlite y httpx
# y hace imposible leer lo que hizo el agente.
logger.setLevel(logging.DEBUG if ENVIRONMENT == "development" else logging.INFO)

PORT = int(os.getenv("PORT", "8000"))

# Un candado por numero de telefono. En WhatsApp es normal que alguien mande "hola" y
# medio segundo despues la pregunta de verdad: sin esto los dos mensajes se procesarian
# en paralelo, los dos leerian el mismo historial y las escrituras quedarian intercaladas.
_candados: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

# Si la configuracion esta mal, guardamos el error y lo mostramos en el health check,
# en vez de reventar en el import y dejar a Railway reiniciando el contenedor a ciegas.
proveedor = None
error_configuracion: str | None = None
try:
    proveedor = obtener_proveedor()
except Exception as e:  # noqa: BLE001 — cualquier problema de configuracion
    error_configuracion = str(e)

# Resultado del chequeo de credenciales que se hace al arrancar. Se expone en el health
# check: que el servidor conteste no significa que el agente pueda responder por WhatsApp.
estado_proveedor: dict = {"ok": None, "detalle": "sin verificar"}


DIAS_RETENCION_HISTORIAL = int(os.getenv("DIAS_RETENCION_HISTORIAL") or "7")

# Dias de inactividad de un cliente antes de que vuelva a arrancar del menu principal.
DIAS_INACTIVIDAD_RESET = int(os.getenv("DIAS_INACTIVIDAD_RESET") or "7")


async def _limpieza_periodica():
    """
    Corre la limpieza de historial una vez por dia mientras el servidor este vivo.

    Railway no reinicia el contenedor todos los dias, asi que limpiar solo al arrancar
    (en el lifespan) no alcanza para que la retencion de 7 dias se cumpla de verdad en
    un servicio que puede quedar corriendo semanas sin reiniciarse.
    """
    while True:
        await asyncio.sleep(24 * 60 * 60)  # 24 horas
        try:
            await limpiar_eventos_viejos(dias=DIAS_RETENCION_HISTORIAL)
            await limpiar_mensajes_viejos(dias=DIAS_RETENCION_HISTORIAL)
        except Exception as e:  # noqa: BLE001 — un fallo puntual no debe matar la tarea de fondo
            logger.error(f"Error en la limpieza periodica: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Prepara la base de datos y chequea el proveedor al arrancar."""
    await inicializar_db()
    await limpiar_eventos_viejos(dias=DIAS_RETENCION_HISTORIAL)
    await limpiar_mensajes_viejos(dias=DIAS_RETENCION_HISTORIAL)
    logger.info(f"Base de datos lista (retencion de historial: {DIAS_RETENCION_HISTORIAL} dias)")
    logger.info(f"Servidor AgentKit escuchando en el puerto {PORT}")
    logger.info("VERSION main.py: adjuntos->Juan Manuel / sin presentacion / limite 6 respuestas")

    global estado_proveedor
    if proveedor is not None:
        logger.info(f"Proveedor de WhatsApp: {proveedor.__class__.__name__}")
        ok, detalle = await proveedor.verificar_conexion()
        estado_proveedor = {"ok": ok, "detalle": detalle}
        logger.info(f"Conexion con el proveedor: {'OK' if ok else 'ERROR'} — {detalle}")
    else:
        logger.error(f"Proveedor de WhatsApp NO configurado: {error_configuracion}")

    tarea_limpieza = asyncio.create_task(_limpieza_periodica())

    yield

    tarea_limpieza.cancel()


app = FastAPI(title="AgentKit — WhatsApp AI Agent", version="2.0.0", lifespan=lifespan)

# Clave para el endpoint de administracion (/admin/desmarcar). Poné un valor propio
# en el .env; sin ADMIN_KEY configurada, el endpoint queda deshabilitado por seguridad.
_ADMIN_KEY = os.getenv("ADMIN_KEY", "")


def _limpiar_telefono(telefono: str) -> str:
    """Deja solo digitos: saca +, espacios, guiones, parentesis, etc."""
    return "".join(c for c in telefono if c.isdigit())


@app.post("/admin/tomar")
async def admin_tomar(telefono: str, key: str):
    """
    Marca a un cliente como derivado ANTES de escribirle vos desde la app nativa —
    asi cuando te responda, el bot ya sabe que no debe mostrarle ningun menu.
    Pensado para abrirlo desde el navegador del celular (sin depender de WhatsApp).

    Uso: POST https://tu-dominio/admin/tomar?telefono=5491122334455&key=TU_ADMIN_KEY
    """
    if not _ADMIN_KEY:
        raise HTTPException(status_code=503, detail="ADMIN_KEY no configurada")
    if key != _ADMIN_KEY:
        raise HTTPException(status_code=401, detail="Clave incorrecta")

    telefono = _limpiar_telefono(telefono)
    await marcar_derivado(telefono, "otro", "")
    await limpiar_etapa(telefono)
    logger.info(f"{telefono} tomado manualmente via /admin/tomar (para escribirle desde la app)")
    return {"status": "ok", "telefono": telefono}


@app.post("/admin/desmarcar")
async def admin_desmarcar(telefono: str, key: str):
    """
    Reactiva al agente para un cliente que ya estaba derivado (por ejemplo, cuando un
    operador termino de atenderlo, o para reiniciar una prueba).

    Uso: POST https://tu-dominio/admin/desmarcar?telefono=5491122334455&key=TU_ADMIN_KEY
    """
    if not _ADMIN_KEY:
        raise HTTPException(status_code=503, detail="ADMIN_KEY no configurada")
    if key != _ADMIN_KEY:
        raise HTTPException(status_code=401, detail="Clave incorrecta")

    telefono = _limpiar_telefono(telefono)
    await desmarcar_derivado(telefono)
    logger.info(f"Desmarcado manualmente: {telefono}")
    return {"status": "ok", "telefono": telefono}


@app.get("/admin/estado")
async def admin_estado(telefono: str, key: str):
    """
    Muestra el estado real guardado en la base para un telefono: si esta derivado (y a
    que operador), en que etapa del menu esta, y su ultima actividad. Para diagnosticar
    sin adivinar.

    Uso: GET https://tu-dominio/admin/estado?telefono=5491122334455&key=TU_ADMIN_KEY
    """
    if not _ADMIN_KEY:
        raise HTTPException(status_code=503, detail="ADMIN_KEY no configurada")
    if key != _ADMIN_KEY:
        raise HTTPException(status_code=401, detail="Clave incorrecta")

    telefono = _limpiar_telefono(telefono)
    derivacion = await obtener_derivacion(telefono)
    etapa = await obtener_etapa(telefono)
    ultima = await obtener_ultima_actividad(telefono)

    return {
        "telefono": telefono,
        "derivado": derivacion,
        "etapa": etapa,
        "ultima_actividad": ultima.isoformat() if ultima else None,
        "operador_alquileres_configurado": OPERADOR_ALQUILERES,
    }


@app.post("/admin/reiniciar")
async def admin_reiniciar(telefono: str, key: str):
    """
    Borra TODO el historial de conversacion de un numero, lo desmarca, y lo vuelve a
    poner en el menu principal — para poder probar de cero.

    Uso: POST https://tu-dominio/admin/reiniciar?telefono=5491122334455&key=TU_ADMIN_KEY
    """
    if not _ADMIN_KEY:
        raise HTTPException(status_code=503, detail="ADMIN_KEY no configurada")
    if key != _ADMIN_KEY:
        raise HTTPException(status_code=401, detail="Clave incorrecta")

    telefono = _limpiar_telefono(telefono)
    await limpiar_historial(telefono)
    await desmarcar_derivado(telefono)
    await limpiar_etapa(telefono)
    logger.info(f"Historial reiniciado manualmente: {telefono}")
    return {"status": "ok", "telefono": telefono}


@app.get("/admin/panel", response_class=HTMLResponse)
async def admin_panel(key: str):
    """
    Pagina simple para usar desde el celular: escribis el telefono, tocas un boton.
    Sin URLs largas ni curl. Guardala como acceso directo en la pantalla de inicio:
    https://tu-dominio/admin/panel?key=TU_ADMIN_KEY
    """
    if not _ADMIN_KEY:
        raise HTTPException(status_code=503, detail="ADMIN_KEY no configurada")
    if key != _ADMIN_KEY:
        raise HTTPException(status_code=401, detail="Clave incorrecta")

    return f"""
<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Panel del bot</title>
<style>
  body {{ font-family: -apple-system, sans-serif; max-width: 420px; margin: 40px auto; padding: 0 16px; }}
  input {{ width: 100%; font-size: 18px; padding: 12px; margin-bottom: 12px; box-sizing: border-box; }}
  button {{ width: 100%; font-size: 18px; padding: 14px; margin-bottom: 8px; border: none; border-radius: 8px; color: white; }}
  #tomar {{ background: #c8102e; }}
  #listo {{ background: #2e7d32; }}
  #estado {{ background: #555; }}
  #resultado {{ margin-top: 16px; padding: 12px; border-radius: 8px; background: #f0f0f0; white-space: pre-wrap; font-size: 14px; }}
</style>
</head>
<body>
  <h2>Panel del bot</h2>
  <input id="telefono" type="tel" placeholder="Telefono del cliente (ej: 5491122334455)">
  <button id="tomar">Tomar (voy a escribirle yo)</button>
  <button id="listo">Listo (que el bot siga)</button>
  <button id="estado">Ver estado</button>
  <button id="reiniciar" style="background:#8e24aa;">Reiniciar (borra todo, empieza de cero)</button>
  <div id="resultado"></div>

<script>
const KEY = {key!r};
const out = document.getElementById('resultado');

async function llamar(path, metodo) {{
  const crudo = document.getElementById('telefono').value.trim();
  const tel = crudo.replace(/[^0-9]/g, ''); // solo digitos: saca +, espacios, guiones, etc.
  if (!tel) {{ out.textContent = 'Escribi un telefono primero.'; return; }}
  document.getElementById('telefono').value = tel; // se ve limpio en el campo tambien
  out.textContent = 'Enviando...';
  try {{
    const r = await fetch(`${{path}}?telefono=${{encodeURIComponent(tel)}}&key=${{encodeURIComponent(KEY)}}`, {{method: metodo}});
    const j = await r.json();
    out.textContent = JSON.stringify(j, null, 2);
  }} catch (e) {{
    out.textContent = 'Error: ' + e;
  }}
}}

const campoTelefono = document.getElementById('telefono');
campoTelefono.addEventListener('input', () => {{
  const limpio = campoTelefono.value.replace(/[^0-9]/g, '');
  if (limpio !== campoTelefono.value) campoTelefono.value = limpio;
}});

document.getElementById('tomar').onclick = () => llamar('/admin/tomar', 'POST');
document.getElementById('listo').onclick = () => llamar('/admin/desmarcar', 'POST');
document.getElementById('estado').onclick = () => llamar('/admin/estado', 'GET');
document.getElementById('reiniciar').onclick = () => {{
  if (confirm('Esto borra el historial y la derivacion de este cliente. Seguro?')) {{
    llamar('/admin/reiniciar', 'POST');
  }}
}};
</script>
</body>
</html>
"""


VERSION_CODIGO = "2026-12-21-v9 imagenes+links; 2026-11-26-v8 audios; 2026-10-16-v4 bienvenida-fija / sin-presentacion / adjuntos-JuanManuel / limite-6"


@app.get("/")
async def health_check():
    """Endpoint de salud para Railway y monitoreo."""
    if error_configuracion:
        return {"status": "error", "service": "agentkit", "version": VERSION_CODIGO, "detalle": error_configuracion}

    # Se responde 200 aunque las credenciales esten mal, para que Railway no marque el
    # deploy como caido y puedas leer el diagnostico. El detalle esta en el cuerpo.
    return {
        "status": "ok" if estado_proveedor["ok"] else "degradado",
        "service": "agentkit",
        "version": VERSION_CODIGO,
        "proveedor": proveedor.__class__.__name__ if proveedor else None,
        "conexion": estado_proveedor,
    }


@app.get("/webhook")
async def webhook_verificacion(request: Request):
    """Verificacion GET del webhook. La pide Meta; para Zernio no hace nada."""
    if proveedor is None:
        raise HTTPException(status_code=503, detail=error_configuracion or "Proveedor no configurado")

    respuesta = await proveedor.validar_webhook(request)
    if respuesta is not None:
        return PlainTextResponse(respuesta)

    # Meta pide un 403 cuando manda hub.mode=subscribe y el verify_token no coincide.
    # Devolverle 200 le hace creer que la URL quedo verificada cuando no es cierto.
    if request.query_params.get("hub.mode") == "subscribe":
        raise HTTPException(status_code=403, detail="Verify token incorrecto")

    return {"status": "ok"}


@app.post("/webhook")
async def webhook_handler(request: Request, tareas: BackgroundTasks):
    """
    Recibe los mensajes de WhatsApp.

    Contesta 200 de inmediato y procesa el mensaje en segundo plano.

    Esto NO es un detalle de estilo. Los proveedores esperan un 2xx en unos 5 segundos y,
    si no lo reciben, reintentan el mismo evento hasta 7 veces. Como llamar a Claude tarda
    mas que eso, procesar antes de contestar hace que el cliente reciba la misma respuesta
    repetida. Por eso: responder primero, trabajar despues.
    """
    if proveedor is None:
        raise HTTPException(status_code=503, detail=error_configuracion or "Proveedor no configurado")

    if not await proveedor.verificar_firma(request):
        raise HTTPException(status_code=401, detail="Firma del webhook invalida")

    try:
        mensajes = await proveedor.parsear_webhook(request)
    except Exception as e:  # noqa: BLE001
        # Un payload raro no debe hacer que el proveedor reintente para siempre
        logger.error(f"No se pudo leer el webhook: {e}")
        return {"status": "ignorado"}

    encolados = 0
    for msg in mensajes:
        # Un mensaje con adjunto y sin texto (foto, audio, etc.) SI se atiende: el bot le
        # avisa al cliente que no puede verlo y lo deriva.
        if msg.es_propio or (not msg.texto.strip() and not msg.tiene_adjunto):
            continue

        # Los mensajes de los propios operadores (ej: el "hola" para abrir la ventana
        # de 24hs) no son consultas de clientes. Comandos que entienden:
        #   /tomo <telefono>  -> el bot deja de responderle a ese cliente (lo vas a atender vos a mano)
        #   /listo <telefono> -> el bot vuelve a responderle normal a ese cliente
        if msg.telefono == OPERADOR_ALQUILERES:
            texto = msg.texto.strip()
            texto_lower = texto.lower()

            if texto_lower.startswith("/tomo") or texto_lower.startswith("/listo"):
                es_tomo = texto_lower.startswith("/tomo")
                partes = texto.split()
                telefono_escrito = "".join(c for c in (partes[1] if len(partes) > 1 else "") if c.isdigit())
                # Sin numero: usamos el ultimo cliente que se le notifico a este operador,
                # asi no hace falta copiar y pegar nada.
                telefono_cliente = telefono_escrito or await obtener_ultimo_cliente(msg.telefono)

                if not telefono_cliente:
                    comando = "/tomo" if es_tomo else "/listo"
                    await proveedor.enviar_mensaje(
                        msg.telefono,
                        f"No tengo ningun cliente reciente tuyo. Usa: {comando} 5491122334455",
                        msg.contexto,
                    )
                elif es_tomo:
                    await marcar_derivado(telefono_cliente, "otro", msg.telefono)
                    logger.info(f"Operador {msg.telefono} tomo a {telefono_cliente} con /tomo")
                    await proveedor.enviar_mensaje(
                        msg.telefono, f"Listo, el bot deja de responderle a {telefono_cliente}. Atendelo vos.", msg.contexto
                    )
                else:
                    await desmarcar_derivado(telefono_cliente)
                    logger.info(f"Operador {msg.telefono} desmarco a {telefono_cliente} con /listo")
                    await proveedor.enviar_mensaje(
                        msg.telefono, f"Listo, {telefono_cliente} vuelve a atenderlo el bot.", msg.contexto
                    )
            else:
                logger.info(f"Mensaje de un operador ({msg.telefono}): se ignora, no es un cliente")
            continue

        # La entrega es "al menos una vez": el mismo evento puede llegar dos veces
        evento_id = msg.contexto.get("evento_id") or msg.mensaje_id
        if evento_id and not await marcar_evento_procesado(evento_id):
            logger.info(f"Evento repetido, se ignora: {evento_id}")
            continue

        logger.info(f"Mensaje de {msg.telefono}: {msg.texto or '[adjunto]'}")
        tareas.add_task(procesar_mensaje, msg)
        encolados += 1

    return {"status": "ok", "encolados": encolados}


MENSAJE_DERIVACION = {
    "alquiler": "Gracias! Ya te estamos derivando con Nicolás, de nuestro equipo de alquileres. En breve te contacta.",
    "otro": "Gracias! En breve te contacta uno de nuestros asesores.",
}

# Presentacion obligatoria en el primer mensaje que recibe un cliente.
PRESENTACION = "Hola, soy el asistente virtual de Lado Inmobiliaria."

MENSAJE_ADJUNTO = (
    "Disculpá, no puedo responder a imágenes, videos ni archivos por este medio. "
    "En un momento te comunico con Juan Manuel."
)

# Despues de tantas respuestas del bot, la charla pasa a una persona.
MAX_RESPUESTAS_BOT = 6

MENSAJE_LIMITE = {
    "alquiler": (
        "Disculpame, no puedo seguir respondiéndote por acá. Ya te derivo con Nicolás, "
        "de nuestro equipo de alquileres, para que te siga ayudando. En breve te contacta."
    ),
    "otro": (
        "Disculpame, no puedo seguir respondiéndote por acá. Ya te derivo con Juan Manuel "
        "para que te siga ayudando. En breve te contacta."
    ),
}


def _es_tema_alquiler(historial: list[dict], texto_actual: str) -> bool:
    """True si en lo que escribio el cliente aparece algo de alquileres."""
    textos = [m["content"] for m in historial if m["role"] == "user"] + [texto_actual or ""]
    return any(re.search(r"alquil|inquilin|locat", t, re.IGNORECASE) for t in textos)


# Primer mensaje cuando el cliente solo saluda: bienvenida fija, sin opciones.
MENSAJE_BIENVENIDA = "¡Hola! Bienvenido a Lado Inmobiliaria. ¿En qué te podemos ayudar?"

_PALABRAS_SALUDO = {
    "hola", "holaa", "holis", "ola", "buenas", "buen", "buenos", "dia", "dias", "día", "días",
    "tarde", "tardes", "noche", "noches", "que", "qué", "tal", "como", "cómo", "estan", "están",
    "estas", "estás", "andan", "va", "todo", "bien", "hey", "saludos", "consulta", "consultas",
    "informacion", "información", "info", "una", "un", "quería", "queria", "quisiera", "hacer",
    "preguntar", "por", "favor", "alguien", "atiende", "hay", "ahi", "ahí", "disponible", "si",
    "sí", "me", "podrian", "podrían", "ayudar", "ayudan", "puedo", "te", "le", "les", "tienen",
}


def _es_solo_saludo(texto: str) -> bool:
    """True si el mensaje es solo un saludo / apertura sin contar que necesita."""
    palabras = re.findall(r"[a-záéíóúñü]+", (texto or "").lower())
    return bool(palabras) and all(p in _PALABRAS_SALUDO for p in palabras)


MENSAJE_PEDIDO_HUMANO = "Perfecto, ya te derivo con Juan Manuel. En breve te contacta."

# El cliente pide hablar con una persona (operador, encargado, gerente, etc.).
_RE_PIDE_HUMANO = re.compile(
    r"\b(operador(a)?|gerente|supervisor(a)?|agente humano|persona real|ser humano)\b"
    r"|(hablar|comunicar(me|nos)?|contactar(me)?|pasa(r|me)?|derivar(me)?|atiend[ae]|atender|llam(e|en|ar))"
    r"[^.?!\n]{0,25}\b(encargad[oa]|jef[ea]|asesor(a)?|humano|persona|alguien|responsable|un agente)\b",
    re.IGNORECASE,
)


MENSAJE_VENDER_TASAR = "Perfecto, lo comunico con Juan Manuel. En breve te contacta."

# El cliente quiere VENDER su propiedad o tasarla (no comprar ni buscar en venta).
_RE_VENDER_TASAR = re.compile(
    r"\b(tasar(la|lo|las|los)?|tasaci[oó]n(es)?|tasen|tasame|tasan|valuar|valuaci[oó]n|tasadores?)\b"
    r"|\b(cu[aá]nto\s+(vale|sale|puede\s+valer)\s+(mi|nuestra|la\s+casa|el\s+depto))\b"
    r"|\b(quiero|queremos|quisiera|quisieramos|necesito|necesitamos|pienso|pensamos|"
    r"estoy\s+pensando\s+en|estamos\s+pensando\s+en|voy\s+a|vamos\s+a|debo|tengo\s+que|"
    r"me\s+gustar[ií]a|nos\s+gustar[ií]a|puedo|pueden|podr[ií]an?)\s+(\w+\s+){0,2}vender(la|lo|las|los|se)?\b"
    r"|\bvendo\s+(mi|mis|una|un|la|el|nuestra|nuestro)\b"
    r"|\b(poner|publicar)\s+(en\s+venta|a\s+la\s+venta)\b"
    r"|\bvender\s+(mi|mis|nuestra|nuestro|una\s+propiedad|la\s+casa|el\s+depto)\b",
    re.IGNORECASE,
)


def _quiere_vender_o_tasar(texto: str) -> bool:
    return bool(_RE_VENDER_TASAR.search(texto or ""))


def _pide_humano(texto: str) -> bool:
    return bool(_RE_PIDE_HUMANO.search(texto or ""))


MAX_VISUALES = 4
MAX_BYTES_IMAGEN = 4_500_000   # Claude acepta hasta 5 MB por imagen
MAX_BYTES_PDF = 8_000_000


def _mime_visual(datos: bytes) -> str:
    """Tipo real del archivo segun sus primeros bytes ("" si no lo puede ver la IA)."""
    if datos[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if datos[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if datos[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if datos[:4] == b"RIFF" and datos[8:12] == b"WEBP":
        return "image/webp"
    if datos[:5] == b"%PDF-":
        return "application/pdf"
    return ""


async def _bajar_visuales(adjuntos: list[dict]) -> tuple[list[tuple[str, str]], bool]:
    """
    Baja las fotos / PDFs del mensaje. Devuelve ([(mime, base64)], hay_otros) donde
    hay_otros indica adjuntos que la IA no puede ver (video, audio, otros archivos).
    """
    visuales, hay_otros = [], False
    for adj in adjuntos:
        tipo, mime = (adj.get("tipo") or "").lower(), (adj.get("mime") or "").lower()
        es_candidato = tipo == "image" or mime.startswith("image/") or mime == "application/pdf" or tipo == "document"
        if not es_candidato or tipo == "sticker" or not adj.get("url"):
            hay_otros = True
            continue
        if len(visuales) >= MAX_VISUALES:
            continue
        datos = await proveedor.descargar_media(adj["url"])
        real = _mime_visual(datos) if datos else ""
        limite = MAX_BYTES_PDF if real == "application/pdf" else MAX_BYTES_IMAGEN
        if not real or len(datos) > limite:
            logger.warning(f"ADJUNTO: no se puede usar (tipo={tipo!r}, mime={mime!r}, bytes={len(datos or b'')})")
            hay_otros = True
            continue
        visuales.append((real, base64.b64encode(datos).decode("ascii")))
    return visuales, hay_otros


MENSAJE_NO_ENTENDI = (
    "No logré entender bien tu consulta, así que te derivo con alguien de nuestro equipo "
    "para que te ayude. En breve te contactan."
)


def _con_presentacion(texto: str, es_primero: bool) -> str:
    """
    En el primer mensaje a un cliente, SIEMPRE aclara que es un asistente virtual.
    Si la IA ya lo dijo por su cuenta, no se repite.
    """
    if es_primero and "asistente virtual" not in texto.lower():
        return f"{PRESENTACION}\n\n{texto}"
    return texto


async def _avisar_y_derivar(msg: MensajeEntrante, categoria: str, operador: str, resumen: str, mensaje_ia: str = ""):
    """
    Marca la conversacion como derivada, notifica al operador si corresponde, y
    SIEMPRE le avisa al cliente que a partir de ahora lo sigue un humano — nunca lo
    dejamos sin ningun mensaje despues de derivar.
    """
    await marcar_derivado(msg.telefono, categoria, operador)
    await limpiar_etapa(msg.telefono)
    if operador:
        await notificar_operador(operador, msg.telefono, resumen or msg.texto)
        await marcar_ultimo_cliente(operador, msg.telefono)

    texto_cliente = mensaje_ia or MENSAJE_DERIVACION.get(categoria, MENSAJE_DERIVACION["otro"])
    await proveedor.enviar_mensaje(msg.telefono, texto_cliente, msg.contexto)


async def _derivar_desde_ia(msg: MensajeEntrante, derivar: dict, respuesta_ia: str, es_primero: bool = False):
    """
    La IA decidio que el cliente ya esta listo para que un humano siga (sea porque
    encontro una propiedad, o porque el tema no lo puede resolver ella misma).
    "alquiler" -> avisa a Nicolas, el operador de alquileres. Cualquier otra cosa
    -> queda en este mismo numero, atendido directamente (lo ves en el inbox).
    En los dos casos se carga el lead y la agenda en el CRM con lo que junto la IA.
    """
    resumen = derivar.get("resumen", "")

    # La IA no entendio el pedido: se deriva en el acto, sin datos del cliente. No se
    # crea lead en el CRM porque no hay nombre ni apellido.
    if derivar.get("inmediata"):
        await _avisar_y_derivar(msg, "otro", "", resumen, MENSAJE_NO_ENTENDI)
        logger.info(f"{msg.telefono}: la IA no entendio y derivo de inmediato — {resumen}")
        return

    operacion = derivar.get("operacion", "venta")

    if operacion == "alquiler":
        await _avisar_y_derivar(msg, "alquiler", operador_para("alquiler"), resumen, respuesta_ia)
        logger.info(f"{msg.telefono}: la IA derivo a alquileres (Nicolas) — {resumen}")
    else:
        await _avisar_y_derivar(msg, "otro", "", resumen, respuesta_ia)
        logger.info(f"{msg.telefono}: la IA derivo a manual — {resumen}")

    tipo_crm = "alquiler" if operacion == "alquiler" else "compra"
    await crear_lead_crm(
        telefono=msg.telefono,
        nombre=derivar.get("nombre_cliente", ""),
        apellido=derivar.get("apellido_cliente", ""),
        tipo=tipo_crm,
        zona=derivar.get("zona", ""),
        tipo_propiedad=derivar.get("tipo_propiedad", ""),
        ambientes=derivar.get("ambientes"),
        dormitorios=derivar.get("dormitorios"),
        presupuesto_min=derivar.get("presupuesto_min"),
        presupuesto_max=derivar.get("presupuesto_max"),
        notas=resumen,
    )


async def procesar_mensaje(msg: MensajeEntrante):
    """
    Maneja un mensaje de cliente conversando con la IA de punta a punta: pregunta
    que necesita, busca propiedades si corresponde, y deriva a un humano (con los
    datos ya cargados en el CRM) apenas detecta que no puede resolverlo ella misma.
    Corre fuera del ciclo del webhook.

    Se toma un candado por telefono: dos mensajes seguidos del mismo cliente se
    atienden en orden, no en paralelo, para que el historial no se mezcle.
    """
    evento_id = msg.contexto.get("evento_id") or msg.mensaje_id

    async with _candados[msg.telefono]:
        try:
            # Si paso mucho tiempo sin que este cliente escriba, arranca de cero con
            # el menu principal — sea cual sea el estado en el que haya quedado antes
            # (derivado, en un menu, charlando con la IA).
            ultima = await obtener_ultima_actividad(msg.telefono)
            await marcar_actividad(msg.telefono)
            if ultima is not None and (ahora() - ultima) > timedelta(days=DIAS_INACTIVIDAD_RESET):
                await limpiar_historial(msg.telefono)
                await desmarcar_derivado(msg.telefono)
                await limpiar_etapa(msg.telefono)
                logger.info(
                    f"{msg.telefono} sin actividad hace mas de {DIAS_INACTIVIDAD_RESET} dias: "
                    "vuelve al menu principal"
                )

            derivacion = await obtener_derivacion(msg.telefono)

            if derivacion is not None:
                # Ya esta derivado: el agente no contesta.
                operador = derivacion["operador"]
                if operador:
                    # Categoria "alquiler" (eligio "Otras consultas" en el submenu de
                    # alquileres): el operador se entera de cada mensaje nuevo.
                    await notificar_operador(operador, msg.telefono, msg.texto)
                    await marcar_ultimo_cliente(operador, msg.telefono)
                # Sin operador: el numero del bot queda en manual, lo atendes vos —
                # no hay a quien notificar.
                logger.info(f"Mensaje de {msg.telefono} en modo derivado (sin respuesta de IA)")
                return

            # Si vos (u otro humano) ya le escribiste primero a este cliente por la app
            # de WhatsApp Business, el bot no se mete: lo marca como derivado en silencio
            # (sin mandarle ningun mensaje) y listo, queda en manos humanas.
            conversation_id = msg.contexto.get("conversation_id", "")
            account_id = msg.contexto.get("account_id", "")
            if conversation_id and await proveedor.conversacion_iniciada_por_negocio(
                conversation_id, account_id
            ):
                await marcar_derivado(msg.telefono, "otro", "")
                logger.info(f"Conversacion con {msg.telefono} la inicio el negocio: el bot no responde")
                return

            # Salvaguarda anti-loop: si llegaron muchos mensajes de este numero en muy
            # poco tiempo, es un ritmo imposible para una persona tipeando — probablemente
            # sea otro bot. Se corta la conversacion automatica y se deriva.
            UMBRAL_MENSAJES = 6
            VENTANA_SEGUNDOS = 60
            recientes = await mensajes_recientes_de(msg.telefono, VENTANA_SEGUNDOS)
            if recientes >= UMBRAL_MENSAJES:
                logger.warning(
                    f"Posible bot detectado en {msg.telefono}: {recientes} mensajes "
                    f"en los ultimos {VENTANA_SEGUNDOS}s. Se corta la IA y se deriva."
                )
                await _avisar_y_derivar(msg, "otro", "", "")
                return

            etapa = await obtener_etapa(msg.telefono)
            if etapa is None:
                await marcar_etapa(msg.telefono, "conversando")

            historial = await obtener_historial(msg.telefono)
            # Primer mensaje de este cliente (o primero tras reiniciarse por inactividad):
            # la respuesta tiene que presentarse como asistente virtual.
            es_primero = not historial

            # Audio: se transcribe y se responde por escrito como si fuera un mensaje de texto.
            es_audio = False
            if msg.tiene_adjunto and msg.audio_url and not transcripcion_disponible():
                logger.warning("AUDIO: falta GROQ_API_KEY u OPENAI_API_KEY en Railway, se deriva")
            if msg.tiene_adjunto and msg.audio_url and transcripcion_disponible():
                contenido = await proveedor.descargar_media(msg.audio_url)
                if not contenido:
                    logger.warning("AUDIO: no se pudo descargar el audio desde Zernio")
                transcripcion = await transcribir(contenido, msg.audio_mime) if contenido else ""
                if transcripcion:
                    logger.info(f"Audio de {msg.telefono} transcripto: {transcripcion}")
                    msg.texto = transcripcion
                    msg.tiene_adjunto = False
                    es_audio = True
                else:
                    logger.warning(f"No se pudo transcribir el audio de {msg.telefono}; se deriva")

            # Adjuntos: las fotos y PDFs se los pasamos a la IA para que los vea. Si no hay
            # nada que la IA pueda ver (video, archivo raro) o no se pudo bajar, se deriva.
            imagenes: list[tuple[str, str]] = []
            hay_otros_adjuntos = False
            if msg.tiene_adjunto:
                imagenes, hay_otros_adjuntos = await _bajar_visuales(msg.adjuntos)
                if not imagenes:
                    await guardar_mensaje(msg.telefono, "user", msg.texto or "[El cliente envió un adjunto]")
                    await _avisar_y_derivar(
                        msg, "otro", "", "El cliente envió un adjunto (video, archivo u otro) que el bot no puede ver: derivado a Juan Manuel",
                        MENSAJE_ADJUNTO,
                    )
                    logger.info(f"{msg.telefono}: envio un adjunto que no se puede ver, se deriva a una persona")
                    return

            # Primer mensaje que es solo un saludo: bienvenida fija, sin opciones y sin
            # pasar por la IA (asi no ofrece "comprar o alquilar").
            if es_primero and not imagenes and _es_solo_saludo(msg.texto):
                enviado = await proveedor.enviar_mensaje(msg.telefono, MENSAJE_BIENVENIDA, msg.contexto)
                if not enviado:
                    await liberar_evento(evento_id)
                    return
                await guardar_mensaje(msg.telefono, "user", msg.texto)
                await guardar_mensaje(msg.telefono, "assistant", MENSAJE_BIENVENIDA)
                logger.info(f"Bienvenida enviada a {msg.telefono}")
                return

            # Pide hablar con un operador / encargado / gerente: se deriva en el acto a
            # Juan Manuel, sin pedir ningun dato.
            if _pide_humano(msg.texto):
                await guardar_mensaje(msg.telefono, "user", msg.texto)
                await _avisar_y_derivar(
                    msg, "otro", "", f"El cliente pidió hablar con una persona: {msg.texto}",
                    MENSAJE_PEDIDO_HUMANO,
                )
                logger.info(f"{msg.telefono}: pidio hablar con una persona, se deriva a Juan Manuel")
                return

            # Quiere vender o tasar su propiedad: se comunica directo con Juan Manuel, sin
            # pedir datos y con respuesta neutra.
            if _quiere_vender_o_tasar(msg.texto):
                await guardar_mensaje(msg.telefono, "user", msg.texto)
                await _avisar_y_derivar(
                    msg, "otro", "", f"El cliente quiere vender o tasar: {msg.texto}",
                    MENSAJE_VENDER_TASAR,
                )
                logger.info(f"{msg.telefono}: quiere vender/tasar, se deriva a Juan Manuel")
                return

            # Conversacion larga: tras MAX_RESPUESTAS_BOT respuestas del bot, pide disculpas
            # y deriva (alquileres -> Nicolas, lo demas -> Juan Manuel).
            respuestas_bot = sum(1 for m in historial if m["role"] == "assistant")
            if respuestas_bot >= MAX_RESPUESTAS_BOT:
                alquiler = _es_tema_alquiler(historial, msg.texto)
                await guardar_mensaje(msg.telefono, "user", msg.texto)
                await _avisar_y_derivar(
                    msg,
                    "alquiler" if alquiler else "otro",
                    operador_para("alquiler") if alquiler else "",
                    f"Conversación larga con el bot ({respuestas_bot} respuestas). Último mensaje: {msg.texto}",
                    MENSAJE_LIMITE["alquiler" if alquiler else "otro"],
                )
                logger.info(f"{msg.telefono}: llego al limite de {MAX_RESPUESTAS_BOT} respuestas, se deriva")
                return

            nota = (
                "Es el PRIMER mensaje de este cliente: respondé amablemente a lo que escribió, "
                "como una persona del equipo. No digas que sos un asistente virtual ni un bot. "
                "Si solo saludó, devolvé el saludo y preguntale en qué lo podés ayudar, sin "
                "ofrecerle opciones ni listas de temas."
                if es_primero else ""
            )
            if es_audio:
                nota += (
                    " El cliente mandó un AUDIO; el texto del mensaje es su transcripción "
                    "automática (puede tener errores). Respondé por escrito, de forma natural."
                )
            if imagenes:
                nota += (
                    f" El cliente mandó {len(imagenes)} imagen(es)/PDF adjunto(s): están en su mensaje, "
                    "miralos y respondé según lo que se ve."
                )
                if hay_otros_adjuntos:
                    nota += " También mandó otro adjunto (video o archivo) que no podés ver; aclaralo."
            contexto_enlaces = ""
            if extraer_urls(msg.texto):
                contexto_enlaces = await leer_enlaces(msg.texto)
                logger.info(f"ENLACES de {msg.telefono}: {contexto_enlaces[:300]!r}")
            marca = f"[Envió {len(imagenes)} imagen(es)/PDF] " if imagenes else ""
            texto_historial = (marca + (msg.texto or "")).strip()
            respuesta, es_respuesta_real, derivar = await generar_respuesta(
                msg.texto, historial, nota_sistema=nota, telefono_cliente=msg.telefono,
                imagenes=imagenes or None, contexto_enlaces=contexto_enlaces,
            )

            if derivar is not None:
                await guardar_mensaje(msg.telefono, "user", texto_historial)
                await _derivar_desde_ia(msg, derivar, respuesta, es_primero)
                return

            enviado = await proveedor.enviar_mensaje(msg.telefono, respuesta, msg.contexto)
            if not enviado:
                # El evento se marco como procesado ANTES de llegar hasta aca, para que
                # dos entregas simultaneas no se dupliquen. Si el envio fallo, hay que
                # soltarlo: si no, el reintento del proveedor se descartaria por
                # duplicado y el cliente se quedaria sin respuesta para siempre.
                logger.error(f"No se pudo enviar la respuesta a {msg.telefono}; se libera el evento")
                await liberar_evento(evento_id)
                return

            if es_respuesta_real:
                await guardar_mensaje(msg.telefono, "user", texto_historial)
                await guardar_mensaje(msg.telefono, "assistant", respuesta)

            logger.info(f"Respuesta enviada a {msg.telefono}: {respuesta}")

        except Exception as e:  # noqa: BLE001
            logger.exception(f"Error procesando el mensaje de {msg.telefono}: {e}")
            await liberar_evento(evento_id)
            try:
                await proveedor.enviar_mensaje(msg.telefono, obtener_mensaje_error(), msg.contexto)
            except Exception:  # noqa: BLE001
                logger.error("Tampoco se pudo avisarle al cliente del error")
