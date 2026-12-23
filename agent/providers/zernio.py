# agent/providers/zernio.py — Adaptador para Zernio
# Generado por AgentKit

"""
Zernio corre sobre la WhatsApp Cloud API de Meta: resuelve la conexion de la WhatsApp
Business Account, el inbox unificado y los webhooks firmados.

Documentacion: https://docs.zernio.com/platforms/whatsapp
"""

import hashlib
import hmac
import logging
import os

import httpx
from fastapi import Request

from agent.memory import es_mensaje_propio, marcar_derivado, marcar_mensaje_propio
from agent.providers.base import MensajeEntrante, ProveedorWhatsApp
from agent.tools import operador_para

logger = logging.getLogger("agentkit")

BASE_URL_POR_DEFECTO = "https://zernio.com/api/v1"


class ProveedorZernio(ProveedorWhatsApp):
    """Proveedor de WhatsApp usando Zernio."""

    def __init__(self):
        self.api_key = os.getenv("ZERNIO_API_KEY", "")
        self.webhook_secret = os.getenv("ZERNIO_WEBHOOK_SECRET", "")
        # Opcional: solo se usa para el chequeo de conexion al arrancar.
        # Para responder, el account_id sale del propio webhook.
        self.account_id = os.getenv("ZERNIO_ACCOUNT_ID", "")
        # Ojo con el "or": os.getenv(clave, default) solo usa el default si la clave NO
        # existe. Como el .env trae "ZERNIO_BASE_URL=" vacia, os.getenv devuelve "" y el
        # default nunca se aplicaria. El "or" cubre los dos casos.
        self.base_url = (os.getenv("ZERNIO_BASE_URL") or BASE_URL_POR_DEFECTO).rstrip("/")

        if not self.api_key:
            logger.warning("ZERNIO_API_KEY no esta configurada: el agente no va a poder responder")
        if not self.webhook_secret:
            logger.warning(
                "ZERNIO_WEBHOOK_SECRET no esta configurado: los webhooks NO se verifican. "
                "Sirve para probar, pero no lo dejes asi en produccion."
            )

    # ── Recibir ──────────────────────────────────────────────────────────

    async def verificar_firma(self, request: Request) -> bool:
        """Compara el header X-Zernio-Signature contra el HMAC-SHA256 del cuerpo crudo."""
        if not self.webhook_secret:
            return True  # modo pruebas, ya se advirtio al arrancar

        firma_recibida = request.headers.get("X-Zernio-Signature") or request.headers.get(
            "X-Late-Signature"
        )
        if not firma_recibida:
            logger.warning("Llego un webhook sin firma X-Zernio-Signature: rechazado")
            return False

        cuerpo = await request.body()
        firma_esperada = hmac.new(
            self.webhook_secret.encode("utf-8"), cuerpo, hashlib.sha256
        ).hexdigest()

        # compare_digest sobre str exige ASCII puro. Los headers HTTP pueden traer bytes
        # que Starlette decodifica como latin-1, y ahi tiraria TypeError: eso escaparia del
        # handler como un 500, y el proveedor reintentaria el evento siete veces.
        try:
            iguales = hmac.compare_digest(firma_esperada, firma_recibida)
        except TypeError:
            logger.warning("La firma del webhook trae caracteres invalidos: rechazado")
            return False

        if not iguales:
            logger.warning("Firma de webhook invalida: rechazado")
            return False
        return True

    async def _procesar_mensaje_saliente(self, mensaje: dict, conversacion: dict) -> None:
        """
        Chequea un mensaje SALIENTE (mandado desde el numero del bot, por cualquier via)
        y, si no lo mando el propio bot, marca esa conversacion como derivada en silencio.

        Zernio confirmo el campo real: message.source es "whatsapp_business_app" cuando lo
        mandaste vos desde la app (Coexistence), o "cloud_api" cuando salio por la API
        (nuestro bot, o un humano contestando desde el inbox de Zernio). OJO: "source" viene
        SUELTO en el objeto message, NO adentro de message.metadata — un payload real de
        Zernio confirmo esto (`{'message': {..., 'source': 'whatsapp_business_app', ...}}`,
        sin ninguna clave "metadata"). Leerlo de message.metadata.source (como se hacia
        antes) daba siempre "" y el chequeo terminaba dependiendo solo del ID de respaldo
        de mas abajo, que en la practica podia fallar en detectar un mensaje mandado a mano.
        En el caso "cloud_api" hace falta el chequeo de ID propio para distinguir bot vs
        humano; en "whatsapp_business_app" ya sabemos seguro que fuiste vos a mano.

        El telefono del cliente sale de conversation.participantId (no de message.recipient/
        to, que no existen en el payload real).
        """
        origen = mensaje.get("source", "")
        es_de_la_app = origen == "whatsapp_business_app"

        if not es_de_la_app:
            message_id = mensaje.get("platformMessageId") or mensaje.get("id") or ""
            if not message_id or await es_mensaje_propio(message_id):
                return  # lo mando el bot, no hacer nada

        telefono = (conversacion.get("participantId") or "").lstrip("+")
        if telefono:
            await marcar_derivado(telefono, "otro", operador_para("otro"))
            logger.info(
                f"Mensaje manual detectado hacia {telefono} (origen={origen or 'desconocido'}): "
                "el bot deja de responderle"
            )
        else:
            logger.warning("Mensaje saliente detectado como manual, pero sin participantId para saber a quien")

    async def parsear_webhook(self, request: Request) -> list[MensajeEntrante]:
        """Normaliza el evento message.received de Zernio."""
        payload = await request.json()

        evento = payload.get("event")

        # DIAGNOSTICO TEMPORAL: mostrar el payload crudo de cualquier evento que no sea
        # un mensaje entrante normal del cliente, para confirmar los nombres de campo
        # reales que usa esta cuenta.
        direccion = (payload.get("message") or {}).get("direction")
        if evento != "message.received" or direccion != "incoming":
            logger.warning(f"PAYLOAD CRUDO evento={evento!r} direction={direccion!r}: {payload}")

        if evento == "message.sent":
            mensaje = payload.get("message") or {}
            if mensaje.get("platform") == "whatsapp":
                conversacion = payload.get("conversation") or {}
                await self._procesar_mensaje_saliente(mensaje, conversacion)
            return []

        if evento != "message.received":
            # message.delivered, message.read, etc. no se contestan
            logger.debug(f"Evento ignorado: {evento}")
            return []

        mensaje = payload.get("message") or {}
        if mensaje.get("platform") != "whatsapp":
            return []

        remitente = mensaje.get("sender") or {}
        # phoneNumber viene en E.164 con "+". Desde abril de 2026 puede faltar
        # (los usuarios con username de WhatsApp no exponen su numero), asi que
        # caemos al identificador que Meta si garantiza.
        telefono = (remitente.get("phoneNumber") or "").lstrip("+")
        if not telefono:
            telefono = remitente.get("businessScopedUserId") or remitente.get("id") or ""

        es_saliente = mensaje.get("direction") != "incoming"

        if es_saliente:
            # Eco de un mensaje mandado desde la app nativa con el numero del bot:
            # llega como "message.received" pero en realidad es saliente hacia el cliente.
            conversacion = payload.get("conversation") or {}
            await self._procesar_mensaje_saliente(mensaje, conversacion)
            return []

        cuenta = payload.get("account") or {}

        # Si el cliente toco un boton o una fila de una lista, el texto libre viene
        # vacio — lo que importa es el "id" que nosotros le pusimos a esa opcion al
        # mandar el menu. Lo usamos como si fuera el texto del mensaje, asi el resto
        # del codigo (que compara contra ids como "ventas", "alquileres", etc.) no
        # tiene que saber nada de interactivos.
        metadata = mensaje.get("metadata") or {}
        interactive_id = metadata.get("interactiveId") or metadata.get("interactive_id") or ""
        texto = interactive_id or (mensaje.get("text") or "")

        # Adjuntos (foto, video, audio, documento, sticker...): el bot no los puede ver.
        # Zernio los manda en message.attachments (lista); como respaldo tambien miramos
        # message.type por si algun tipo llega sin lista de adjuntos.
        tipo = str(mensaje.get("type") or mensaje.get("messageType") or "").lower()
        tiene_adjunto = bool(mensaje.get("attachments")) or tipo in {
            "image", "video", "audio", "voice", "document", "file", "sticker",
        }

        # Nota de voz / audio: guardamos la URL para poder transcribirlo.
        audio_url, audio_mime = "", ""
        adjuntos = []
        for adj in mensaje.get("attachments") or []:
            if not isinstance(adj, dict):
                continue
            payload_adj = adj.get("payload") or {}
            mime = str(payload_adj.get("mimeType") or adj.get("mimeType") or "")
            tipo_adj = str(adj.get("type") or "").lower()
            adjuntos.append({"tipo": tipo_adj, "url": adj.get("url") or "", "mime": mime})
            if not audio_url and (tipo_adj in {"audio", "voice"} or mime.startswith("audio/")):
                audio_url, audio_mime = adj.get("url") or "", mime

        if tiene_adjunto:
            # Para confirmar con un payload real los nombres de campo de los adjuntos.
            logger.info(f"Adjunto recibido de {telefono} (type={tipo!r}): {mensaje.get('attachments')}")

        return [
            MensajeEntrante(
                telefono=telefono,
                texto=texto,
                mensaje_id=mensaje.get("platformMessageId") or mensaje.get("id") or "",
                es_propio=False,  # ya filtramos los salientes arriba
                tiene_adjunto=tiene_adjunto,
                adjuntos=adjuntos,
                audio_url=audio_url,
                audio_mime=audio_mime,
                contexto={
                    "evento_id": payload.get("id", ""),
                    "conversation_id": mensaje.get("conversationId", ""),
                    "account_id": cuenta.get("id", ""),
                },
            )
        ]

    async def descargar_media(self, url: str) -> bytes:
        """Baja un adjunto desde Zernio (necesita la API key)."""
        if not url:
            return b""
        try:
            async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as cliente:
                r = await cliente.get(url, headers={"Authorization": f"Bearer {self.api_key}"})
        except httpx.HTTPError as e:
            logger.error(f"Error de red bajando el audio: {e}")
            return b""
        if r.status_code != 200:
            logger.error(f"No se pudo bajar el audio [{r.status_code}]: {r.text[:200]}")
            return b""
        return r.content

    # ── Enviar ───────────────────────────────────────────────────────────

    async def enviar_mensaje(
        self, telefono: str, mensaje: str, contexto: dict | None = None
    ) -> bool:
        """Responde dentro de la conversacion que abrio el cliente."""
        return await self._enviar_payload(contexto, {"message": mensaje})

    async def enviar_lista(
        self, telefono: str, contexto: dict | None, cuerpo: str, boton: str, secciones: list[dict]
    ) -> bool:
        """
        Manda un mensaje de lista de WhatsApp (hasta 10 filas). Usalo para menus con
        mas de 3 opciones. "secciones" es una lista de {"titulo": str, "filas": [{"id":
        str, "titulo": str, "descripcion": str opcional}]}.
        """
        interactive = {
            "type": "list",
            "body": {"text": cuerpo},
            "action": {
                "button": boton[:20],
                "sections": [
                    {
                        "title": s.get("titulo", "")[:24],
                        "rows": [
                            {
                                "id": f["id"],
                                "title": f["titulo"][:24],
                                **({"description": f["descripcion"][:72]} if f.get("descripcion") else {}),
                            }
                            for f in s.get("filas", [])
                        ],
                    }
                    for s in secciones
                ],
            },
        }
        return await self._enviar_payload(contexto, {"interactive": interactive})

    async def enviar_botones(
        self, telefono: str, contexto: dict | None, cuerpo: str, opciones: list[dict]
    ) -> bool:
        """
        Manda un mensaje con hasta 3 botones de respuesta rapida. "opciones" es una
        lista de {"id": str, "titulo": str}.
        """
        return await self._enviar_payload(
            contexto,
            {
                "message": cuerpo,
                "buttons": [{"id": o["id"], "title": o["titulo"][:20]} for o in opciones[:3]],
            },
        )

    async def _enviar_payload(self, contexto: dict | None, extra: dict) -> bool:
        """Logica compartida de envio: arma la request, la manda, y registra el ID propio."""
        contexto = contexto or {}
        conversation_id = contexto.get("conversation_id")
        account_id = contexto.get("account_id") or self.account_id

        if not self.api_key:
            logger.error("No se puede enviar: falta ZERNIO_API_KEY")
            return False
        if not conversation_id or not account_id:
            logger.error(
                "No se puede enviar: el mensaje no trae conversation_id o account_id"
            )
            return False

        url = f"{self.base_url}/inbox/conversations/{conversation_id}/messages"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        # Si el webhook se reintenta, esta clave evita que Zernio mande la respuesta dos veces
        evento_id = contexto.get("evento_id")
        if evento_id:
            headers["Idempotency-Key"] = f"agentkit-{evento_id}"

        payload = {"accountId": account_id, **extra}

        try:
            async with httpx.AsyncClient(timeout=30.0) as cliente:
                r = await cliente.post(url, json=payload, headers=headers)
        except httpx.HTTPError as e:
            logger.error(f"Error de red hablando con Zernio: {e}")
            return False

        if r.status_code in (200, 201):
            # Registramos el ID del mensaje que MANDAMOS NOSOTROS, para poder
            # distinguirlo despues de un mensaje que un humano mande a mano.
            # El campo puede venir de varias formas segun el endpoint; probamos todas.
            try:
                cuerpo_ok = r.json()
                anidado = cuerpo_ok.get("message") or cuerpo_ok.get("data") or {}
                message_id = (
                    cuerpo_ok.get("id")
                    or cuerpo_ok.get("platform_message_id")
                    or cuerpo_ok.get("platformMessageId")
                    or cuerpo_ok.get("messageId")
                    or anidado.get("id")
                    or anidado.get("platform_message_id")
                    or anidado.get("platformMessageId")
                    or anidado.get("messageId")
                    or ""
                )
                if message_id:
                    await marcar_mensaje_propio(message_id)
                else:
                    logger.warning(
                        f"Zernio no devolvio un id de mensaje reconocible al enviar. Respuesta cruda: {r.text[:300]}"
                    )
            except ValueError:
                pass
            return True

        # Zernio responde {"error": ..., "type": ..., "code": ...}.
        # Loguear los tres ahorra muchisimo tiempo de diagnostico.
        detalle = r.text[:500]
        try:
            cuerpo = r.json()
            detalle = (
                f"{cuerpo.get('error')} "
                f"(type={cuerpo.get('type')}, code={cuerpo.get('code')})"
            )
        except ValueError:
            pass
        logger.error(f"Zernio rechazo el envio [{r.status_code}]: {detalle}")
        return False

    # ── Diagnostico ──────────────────────────────────────────────────────

    async def verificar_conexion(self) -> tuple[bool, str]:
        """
        Pregunta a Zernio el estado real del numero contra Meta.
        Es la via soportada para saber si el canal esta vivo.
        """
        if not self.api_key:
            return False, "Falta ZERNIO_API_KEY"
        if not self.account_id:
            return True, "ZERNIO_ACCOUNT_ID no configurado: se omite el chequeo del numero"

        try:
            async with httpx.AsyncClient(timeout=15.0) as cliente:
                r = await cliente.get(
                    f"{self.base_url}/whatsapp/number-info",
                    params={"accountId": self.account_id},
                    headers={"Authorization": f"Bearer {self.api_key}"},
                )
        except httpx.HTTPError as e:
            return False, f"No se pudo contactar a Zernio: {e}"

        if r.status_code != 200:
            return False, f"Zernio respondio {r.status_code}: {r.text[:200]}"

        telefono = r.json().get("phone") or {}
        return True, (
            f"Numero {telefono.get('display_phone_number', '?')} conectado "
            f"(calidad: {telefono.get('quality_rating', '?')})"
        )

    async def conversacion_iniciada_por_negocio(
        self, conversation_id: str, account_id: str = ""
    ) -> bool:
        """
        True si el primer mensaje de esta conversacion lo mandaste VOS (por la app de
        WhatsApp Business, no por el bot), no el cliente.

        Se usa para que el bot no interfiera en conversaciones que ya arranco un humano:
        si el cliente jamas escribio primero, no es una consulta que el bot deba atender.

        "account_id" tiene que ser el que trae CADA webhook (contexto["account_id"]), no
        self.account_id: ese ultimo sale de ZERNIO_ACCOUNT_ID, que el .env.example marca
        como opcional ("solo para el chequeo de conexion al arrancar") y que en produccion
        suele quedar vacio. Si se manda accountId="" a Zernio, la consulta fallaba en
        silencio (nunca devolvia 200) y esta funcion siempre terminaba devolviendo False
        aunque la conversacion SI la hubiera iniciado el negocio — por eso el bot le
        seguia contestando a conversaciones que ya habia arrancado un humano a mano.

        NOTA: pide la conversacion completa ordenada por fecha y mira el primer mensaje.
        Confirmar el endpoint exacto contra tu cuenta si Zernio lo cambia de nombre.
        """
        account_id = account_id or self.account_id
        if not self.api_key or not conversation_id or not account_id:
            return False  # sin como confirmarlo, se asume que no (el bot atiende normal)

        url = f"{self.base_url}/inbox/conversations/{conversation_id}/messages"
        try:
            async with httpx.AsyncClient(timeout=15.0) as cliente:
                # Se piden los ultimos 100 mensajes y se revisan TODOS (no solo el primero):
                # no dependemos de que Zernio respete el orden pedido, y detectamos tambien
                # a quien ya habias contestado a mano mas adelante, aunque haya escrito
                # primero el cliente.
                r = await cliente.get(
                    url,
                    params={"accountId": account_id, "sortOrder": "desc", "limit": 100},
                    headers={"Authorization": f"Bearer {self.api_key}"},
                )
        except httpx.HTTPError as e:
            logger.warning(f"No se pudo chequear el origen de la conversacion: {e}")
            return False

        if r.status_code != 200:
            logger.warning(f"Zernio respondio {r.status_code} chequeando la conversacion: {r.text[:300]}")
            return False

        cuerpo = r.json()
        mensajes = cuerpo.get("data") or cuerpo.get("messages") or []
        if not mensajes:
            logger.info(f"Chequeo de conversacion {conversation_id}: Zernio no devolvio mensajes")
            return False

        salientes = [m for m in mensajes if m.get("direction") == "outgoing"]
        for m in salientes:
            origen = m.get("source") or (m.get("metadata") or {}).get("source") or ""
            if origen == "whatsapp_business_app":
                logger.info(
                    f"Chequeo de conversacion {conversation_id}: hay un mensaje tuyo mandado a mano "
                    "desde la app, el bot no responde"
                )
                return True
            if not origen:
                # Sin dato de origen: es humano si no lo registramos como mensaje del bot.
                mid = m.get("platformMessageId") or m.get("id") or ""
                if mid and not await es_mensaje_propio(mid):
                    logger.info(
                        f"Chequeo de conversacion {conversation_id}: mensaje saliente que no es del "
                        "bot, el bot no responde"
                    )
                    return True

        logger.info(
            f"Chequeo de conversacion {conversation_id}: {len(mensajes)} mensajes, "
            f"{len(salientes)} salientes, ninguno manual"
        )
        return False
