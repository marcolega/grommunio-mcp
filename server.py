"""
grommunio-mcp: ponte MCP (Model Context Protocol) verso una casella grommunio via EWS.

Espone a Claude strumenti per posta, calendario, attività e contatti.
Configurazione solo da variabili d'ambiente (vedi .env.example).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import html
import logging
import os
import re
import secrets
import threading
from collections import OrderedDict
from contextvars import ContextVar
from html.parser import HTMLParser
from typing import Any

import anyio
import base64
import binascii
import http.client
import ipaddress
import socket
import ssl
import time
import urllib.parse
from email.message import Message as _MimeHeaders
import mimetypes

import documents
from exchangelib import (
    BASIC,
    DELEGATE,
    NTLM,
    Account,
    CalendarItem,
    Configuration,
    Credentials,
    EWSDate,
    EWSDateTime,
    EWSTimeZone,
    FileAttachment,
    Body,
    HTMLBody,
    Mailbox,
    Message,
    Q,
)
from exchangelib import Attendee, ExtendedProperty
from exchangelib.folders import Folder
from exchangelib.items import Contact, Task
from exchangelib.properties import ItemId
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import BlobResourceContents, EmbeddedResource, ImageContent, TextContent, ToolAnnotations
from pydantic import BaseModel, Field
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

# ---------------------------------------------------------------- configurazione

EWS_URL = os.environ.get("EWS_URL", "https://mail.example.com/EWS/Exchange.asmx")
EWS_USER = os.environ.get("EWS_USER", "")            # di solito l'indirizzo email
EWS_PASSWORD = os.environ.get("EWS_PASSWORD", "")
EWS_EMAIL = os.environ.get("EWS_EMAIL", EWS_USER)    # casella principale
EWS_AUTH = os.environ.get("EWS_AUTH", "basic").lower()  # basic | ntlm
EWS_VERIFY_TLS = os.environ.get("EWS_VERIFY_TLS", "true").lower() != "false"
TIMEZONE = os.environ.get("TZ", "Europe/Rome")

MCP_SECRET = os.environ.get("MCP_SECRET", "")
# altre caselle servite dallo stesso container: "segreto=indirizzo,segreto=indirizzo"
MCP_MAILBOXES = os.environ.get("MCP_MAILBOXES", "")
MCP_PORT = int(os.environ.get("MCP_PORT", "8090"))
# indirizzi "Da" ammessi oltre alla casella principale, separati da virgola
SEND_AS = [a.strip().lower() for a in os.environ.get("SEND_AS", "").split(",") if a.strip()]
MAX_BODY_CHARS = int(os.environ.get("MAX_BODY_CHARS", "20000"))
# dimensione massima complessiva degli allegati di un messaggio in uscita (MB)
MAX_ATTACH_MB = float(os.environ.get("MAX_ATTACH_MB", "20"))
# allegati scaricati da Internet dal container (attach_url); false per disattivarli
ATTACH_URL_ENABLED = os.environ.get("ATTACH_URL_ENABLED", "true").lower() == "true"
# caricamento diretto di file (POST /<segreto>/upload); false per disattivarlo
UPLOAD_ENABLED = os.environ.get("UPLOAD_ENABLED", "true").lower() == "true"
# minuti per cui un file caricato resta disponibile
UPLOAD_TTL_MIN = int(os.environ.get("UPLOAD_TTL_MIN", "60"))
# spazio massimo complessivo dei file caricati in memoria (MB)
UPLOAD_TOTAL_MB = float(os.environ.get("UPLOAD_TOTAL_MB", "60"))
# indirizzo pubblico del connettore, per i link di caricamento monouso (upload_link)
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
# minuti di validità di un link di caricamento monouso
UPLOAD_LINK_MIN = int(os.environ.get("UPLOAD_LINK_MIN", "10"))

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("grommunio-mcp")
# exchangelib è molto verbosa a INFO
logging.getLogger("exchangelib").setLevel(logging.WARNING)

if not (EWS_USER and EWS_PASSWORD):
    raise SystemExit("EWS_USER ed EWS_PASSWORD sono obbligatori")

# segreto nell'URL -> casella da usare
MAILBOXES: dict[str, str] = {}
ACCESS: dict[str, str] = {}   # segreto -> full / write / read
LABEL: dict[str, str] = {}    # segreto -> suffisso del client (solo per i log)
if MCP_SECRET:
    MAILBOXES[MCP_SECRET] = EWS_EMAIL
for entry in filter(None, (e.strip() for e in MCP_MAILBOXES.split(","))):
    sec, _, mail = entry.partition("=")
    MAILBOXES[sec.strip()] = mail.strip()
# client nel .env, tre righe con lo stesso suffisso libero (lettere/numeri):
#   CLIENT_SECRET_<x>=...   CLIENT_MAILBOX_<x>=...   CLIENT_ACCESS_<x>=full|write|read
#   full  = tutto
#   write = tutto tranne cancellare e spostare
#   read  = solo lettura
# Il client deve dichiarare lo stesso livello nell'intestazione X-MCP-Access
# (assente = full); se non coincide la richiesta viene rifiutata.
import re
ACCESS_LEVELS = ("full", "write", "read")
for key in sorted(os.environ):
    m = re.fullmatch(r"CLIENT_SECRET_([A-Za-z0-9]+)", key)
    if not m:
        continue
    x = m.group(1)
    sec = os.environ[key].strip()
    mail = os.environ.get(f"CLIENT_MAILBOX_{x}", EWS_EMAIL).strip()
    level = os.environ.get(f"CLIENT_ACCESS_{x}", "read").strip().lower()
    if level not in ACCESS_LEVELS:
        raise SystemExit(f"CLIENT_ACCESS_{x} non valido: {level!r} (usa full, write o read)")
    MAILBOXES[sec] = mail
    ACCESS[sec] = level
    LABEL[sec] = x

if not MAILBOXES:
    raise SystemExit("Nessun segreto configurato (MCP_SECRET o MCP_MAILBOXES)")
for sec, mail in MAILBOXES.items():
    if len(sec) < 24 or "@" not in mail:
        raise SystemExit(f"Voce non valida per la casella {mail or '?'}: segreto di almeno "
                         "24 caratteri (openssl rand -hex 24) e indirizzo completo")

# casella della richiesta in corso (impostata dal segreto nell'URL)
CURRENT: ContextVar[str] = ContextVar("mailbox")
CURRENT_ACCESS: ContextVar[str] = ContextVar("access", default="read")
CURRENT_LABEL: ContextVar[str] = ContextVar("label", default="?")

if not EWS_VERIFY_TLS:
    from exchangelib.protocol import BaseProtocol, NoVerifyHTTPAdapter
    BaseProtocol.HTTP_ADAPTER_CLS = NoVerifyHTTPAdapter

TZ = EWSTimeZone(TIMEZONE)

# grommunio restituisce le date MAPI con 7 cifre decimali (es. 07:11:30.522427100Z),
# che exchangelib non riconosce: tolgo i decimali prima di interpretarle.
import re
_ews_from_string = EWSDateTime.from_string.__func__


def _from_string_grommunio(cls, date_string):
    if isinstance(date_string, str):
        date_string = re.sub(r"\.\d+Z$", "Z", date_string)
    return _ews_from_string(cls, date_string)


EWSDateTime.from_string = classmethod(_from_string_grommunio)


# grommunio via EWS non restituisce sempre DateTimeReceived/Sent: le leggiamo
# direttamente dalle proprietà MAPI che usa Outlook
class MapiDeliveryTime(ExtendedProperty):      # PR_MESSAGE_DELIVERY_TIME
    property_tag = 0x0E06
    property_type = "SystemTime"


class MapiSubmitTime(ExtendedProperty):        # PR_CLIENT_SUBMIT_TIME
    property_tag = 0x0039
    property_type = "SystemTime"


Message.register("mapi_delivery_time", MapiDeliveryTime)
Message.register("mapi_submit_time", MapiSubmitTime)


# Le note di un'attività possono esistere in due rappresentazioni: testo semplice
# (PR_BODY, quella che leggono i telefoni via sincronizzazione mobile) e HTML (PR_HTML).
# Via EWS "body" ne mostra una sola e scriverla lascia l'altra com'era (quindi il telefono
# vede note vecchie): per le attività le leggiamo e scriviamo direttamente tutte e due.
class MapiBodyText(ExtendedProperty):          # PR_BODY
    property_tag = 0x1000
    property_type = "String"


class MapiBodyHtml(ExtendedProperty):          # PR_HTML
    property_tag = 0x1013
    property_type = "Binary"


Task.register("mapi_body_text", MapiBodyText)
Task.register("mapi_body_html", MapiBodyHtml)

# ---------------------------------------------------------------- account EWS

_accounts: dict[str, Account] = {}
_lock = threading.Lock()


def mailbox() -> str:
    return CURRENT.get()


def account() -> Account:
    """Connessione EWS alla casella della richiesta in corso (una per casella)."""
    mb = mailbox()
    with _lock:
        if mb not in _accounts:
            creds = Credentials(EWS_USER, EWS_PASSWORD)
            config = Configuration(
                service_endpoint=EWS_URL,
                credentials=creds,
                auth_type=NTLM if EWS_AUTH == "ntlm" else BASIC,
                max_connections=4,
            )
            _accounts[mb] = Account(
                primary_smtp_address=mb,
                config=config,
                autodiscover=False,
                access_type=DELEGATE,
                default_timezone=TZ,
            )
            log.info("Connesso a %s: casella %s, utente %s", EWS_URL, mb, EWS_USER)
        return _accounts[mb]


def reset_account(mb: str) -> None:
    with _lock:
        _accounts.pop(mb, None)


async def run(fn, *args):
    """Esegue codice exchangelib (sincrono) in un thread, sulla casella della
    richiesta, con un nuovo tentativo se la connessione era caduta."""
    mb = mailbox()

    def call():
        token = CURRENT.set(mb)
        try:
            return fn(*args)
        finally:
            CURRENT.reset(token)

    try:
        return await anyio.to_thread.run_sync(call)
    except (ConnectionError, OSError):
        reset_account(mb)
        return await anyio.to_thread.run_sync(call)


# ---------------------------------------------------------------- utilità


class _TextExtractor(HTMLParser):
    BLOCK = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "table", "blockquote"}

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script", "head"):
            self._skip += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("style", "script", "head") and self._skip:
            self._skip -= 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


# spazi a larghezza zero e simili usati nelle mail pubblicitarie
INVISIBLE = re.compile("[\u00ad\u034f\u200b-\u200f\u2028\u2029\u2060-\u2064\ufeff]")


def html_to_text(s: str) -> str:
    p = _TextExtractor()
    try:
        p.feed(s)
        text = "".join(p.parts)
    except Exception:
        text = re.sub(r"<[^>]+>", " ", s)
    text = html.unescape(text)
    text = INVISIBLE.sub("", text)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n[ .]*(?=\n)", "\n", text)   # righe con solo spazi o punti
    text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text)
    return text.strip()


documents.html_to_text = html_to_text

def body_text(item) -> str:
    b = getattr(item, "body", None)
    if b is None:
        return ""
    text = html_to_text(str(b)) if isinstance(b, HTMLBody) else INVISIBLE.sub("", str(b))
    if len(text) > MAX_BODY_CHARS:
        text = text[:MAX_BODY_CHARS] + f"\n[... testo troncato a {MAX_BODY_CHARS} caratteri]"
    return text


def make_body(text: str, is_html: bool):
    if is_html:
        return HTMLBody(text)
    # testo semplice convertito in HTML leggero, così Outlook lo mostra bene
    escaped = html.escape(text).replace("\n", "<br>\n")
    return HTMLBody(f"<html><body><div style=\"font-family:Calibri,Arial,sans-serif\">{escaped}</div></body></html>")


def iso(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, EWSDateTime):
        return v.astimezone(TZ).isoformat(timespec="minutes")
    if isinstance(v, (dt.date, dt.datetime)):
        return v.isoformat()
    return str(v)


def mbox(m) -> str | None:
    if m is None:
        return None
    if m.name and m.email_address and m.name != m.email_address:
        return f"{m.name} <{m.email_address}>"
    return m.email_address or m.name


def mailboxes(lst) -> list[str]:
    return [x for x in (mbox(m) for m in (lst or [])) if x]


def parse_dt(s: str, end_of_day: bool = False) -> EWSDateTime:
    """Accetta '2026-11-29', '2026-11-29 15:30', '2026-11-29T15:30'."""
    s = s.strip().replace(" ", "T")
    if len(s) == 10:
        d = dt.date.fromisoformat(s)
        t = dt.time(23, 59, 59) if end_of_day else dt.time(0, 0)
        naive = dt.datetime.combine(d, t)
    else:
        naive = dt.datetime.fromisoformat(s)
        if naive.tzinfo is not None:
            return EWSDateTime.from_datetime(naive).astimezone(TZ)
    return EWSDateTime.from_datetime(naive.replace(tzinfo=TZ))


def parse_date(s: str) -> EWSDate:
    return EWSDate.from_date(dt.date.fromisoformat(s.strip()[:10]))


def addr_list(v: list[str] | None) -> list[Mailbox] | None:
    if not v:
        return None
    return [Mailbox(email_address=a.strip()) for a in v if a and a.strip()]


# ----- riferimenti corti
# Gli id EWS sono stringhe base64 di ~100 caratteri: ricopiarle è facile sbagliare
# e un id troncato resta base64 valido, quindi il server non se ne accorge.
# Ogni elemento restituito ha anche "ref", un codice di 8 caratteri ricavato
# dall'id (sempre uguale per lo stesso elemento); gli strumenti accettano entrambi.

REF_MAX = 5000                                   # riferimenti tenuti in memoria per casella
_refs: dict[str, "OrderedDict[str, str]"] = {}   # casella -> (ref -> id completo)
_refs_lock = threading.Lock()


def ref_for(item_id: str | None) -> str | None:
    """Codice corto per un id, memorizzato per la casella corrente."""
    if not item_id:
        return None
    r = hashlib.sha1(item_id.encode()).hexdigest()[:8]
    with _refs_lock:
        m = _refs.setdefault(mailbox(), OrderedDict())
        m[r] = item_id
        m.move_to_end(r)
        while len(m) > REF_MAX:
            m.popitem(last=False)
    return r


def resolve_id(value: str) -> str:
    """Da ref o id completo all'id completo; errore chiaro se non riconosciuto."""
    v = (value or "").strip()
    with _refs_lock:
        full = _refs.get(mailbox(), {}).get(v)
    if full:
        return full
    if len(v) < 40:
        raise ValueError(f"Riferimento '{v}' sconosciuto (forse il connettore è stato riavviato): "
                         "ripeti la ricerca e usa il campo ref restituito")
    return v


def get_item(item_id: str):
    item_id = resolve_id(item_id)
    try:
        items = list(account().fetch(ids=[ItemId(id=item_id)]))
    except Exception as e:  # noqa: BLE001
        if "E-3149" in str(e):
            raise ValueError("Id incompleto o alterato (E-3149): ripeti la ricerca e usa il campo "
                             "ref invece di ricopiare l'id") from e
        # ripiego: senza le proprietà MAPI delle date
        log.warning("Lettura con proprietà MAPI fallita (%s), riprovo senza", e)
        fields = sorted({f.name for model in (Message, Task, Contact, CalendarItem)
                         for f in model.FIELDS if not f.name.startswith("mapi_")})
        items = list(account().fetch(ids=[ItemId(id=item_id)], only_fields=fields))
    if not items or isinstance(items[0], Exception):
        raise ValueError(f"Elemento non trovato: {items[0] if items else item_id}")
    return items[0]


# ---------------------------------------------------------------- allegati in uscita
class NewAttachment(BaseModel):
    """File da allegare, passato per contenuto."""
    name: str = Field(description="Nome del file con estensione, es. preventivo.pdf")
    content_base64: str = Field(description="Contenuto del file codificato in base64")
    content_type: str | None = Field(default=None, description="Tipo MIME; se assente si ricava dall'estensione")


class ExistingAttachment(BaseModel):
    """Allegato già presente in un messaggio della casella, da riusare."""
    message_id: str = Field(description="ref (o id completo) del messaggio che contiene l'allegato")
    attachment_name: str = Field(description="Nome esatto dell'allegato, come restituito da read_email")


def _decode_b64(name: str, data: str) -> bytes:
    d = (data or "").strip()
    if d.startswith("data:") and "," in d:          # accetta anche data:...;base64,....
        d = d.split(",", 1)[1]
    d = "".join(d.split())
    try:
        return base64.b64decode(d, validate=True)
    except (binascii.Error, ValueError) as e:
        raise ValueError(f"Allegato '{name}': base64 non valido ({e})") from e


# ---------------------------------------------------------------- note delle attività
class NoteEdit(BaseModel):
    """Modifica di un pezzo di testo delle note. find vuoto = aggiunge in fondo."""
    find: str = Field(default="", description="Testo esatto da cercare, copiato da read_task (vuoto = aggiungi in fondo)")
    replace: str = Field(default="", description="Testo che lo sostituisce; vuoto = cancella. Per barrare: <s>testo</s>")


_TAG_SPLIT = re.compile(r"(<[^>]*>)")


def _plain(raw: str) -> str:
    """Testo visibile di un frammento HTML di testo (senza entità, spazi non separabili normali)."""
    return html.unescape(raw).replace("\xa0", " ")


def _frag(repl: str) -> str:
    """Testo di sostituzione: se contiene tag HTML è inserito così, altrimenti è escapato."""
    return repl if "<" in repl and ">" in repl else html.escape(repl, quote=False)


def apply_note_edits(src: str, edits: list[NoteEdit]) -> str:
    """Applica le modifiche all'HTML delle note. La ricerca lavora sul testo visibile
    di tutta l'attività, quindi trova anche frasi spezzate da grassetti o collegamenti.
    Il testo di sostituzione prende la formattazione del primo pezzo trovato.
    Ogni find deve comparire una sola volta, altrimenti errore e nessuna modifica."""
    for e in edits:
        if not e.find:
            frag = _frag(e.replace)
            if not src.strip():
                src = f"<html><body>{frag}</body></html>"
            elif "</body>" in src:
                i = src.rfind("</body>")
                src = src[:i] + "<br>" + frag + src[i:]
            else:
                src = src + "<br>" + frag
            continue
        parts = _TAG_SPLIT.split(src)
        text_idx = list(range(0, len(parts), 2))      # indici pari = testo, dispari = tag
        plains = {i: _plain(parts[i]) for i in text_idx}
        full = "".join(plains[i] for i in text_idx)
        needle = _plain(e.find)
        hits, pos_ = [], 0
        while needle and (j := full.find(needle, pos_)) != -1:
            hits.append(j)
            pos_ = j + len(needle)
        if not hits:
            raise ValueError(f"Testo '{e.find}' non trovato nelle note (il testo va copiato da read_task)")
        if len(hits) > 1:
            raise ValueError(f"Testo '{e.find}' presente {len(hits)} volte: aggiungi più parole per renderlo unico")
        s0 = hits[0]
        s1 = s0 + len(needle) - 1                      # ultimo carattere del testo trovato
        first = last = None
        off = 0
        for i in text_idx:
            L = len(plains[i])
            if first is None and s0 < off + L:
                first = (i, s0 - off)
            if last is None and s1 < off + L:
                last = (i, s1 - off)
            off += L
        fi, fo = first
        li, lo = last
        if fi == li:
            parts[fi] = (html.escape(plains[fi][:fo], quote=False) + _frag(e.replace)
                         + html.escape(plains[fi][lo + 1:], quote=False))
        else:
            parts[fi] = html.escape(plains[fi][:fo], quote=False) + _frag(e.replace)
            for i in text_idx:
                if fi < i < li:
                    parts[i] = ""
            parts[li] = html.escape(plains[li][lo + 1:], quote=False)
        src = "".join(parts)
        src = re.sub(r"<(b|i|u|s|strong|em|span)(\s[^>]*)?></\1>", "", src)   # tag vuoti lasciati dalla modifica
    return src


def notes_as_html(t) -> str:
    """Note correnti come HTML (testo semplice convertito)."""
    b = getattr(t, "body", None)
    if b is None:
        return ""
    if isinstance(b, HTMLBody):
        return str(b)
    return html.escape(str(b), quote=False).replace("\n", "<br>")


# Tag che richiedono davvero l'HTML (grassetto, collegamenti, tabelle, elenchi...).
# <s> (barrato) non conta: nel testo semplice si rende con il carattere Unicode di barratura.
_HTML_TAGS = re.compile(
    r"<\s*(b|i|u|a|strong|em|span|p|div|br|table|tr|td|th|ul|ol|li|h[1-6]|img|font|blockquote|pre|code|html|body)\b",
    re.I)


def has_html(text: str | None) -> bool:
    """True se il testo contiene markup HTML che nel testo semplice andrebbe perso."""
    return bool(text) and bool(_HTML_TAGS.search(text))


def _strike_text(text: str) -> str:
    return "".join(ch + "\u0336" if not ch.isspace() else ch for ch in text)


def _strike(m) -> str:
    return _strike_text(m.group(1))


def html_to_plain(h: str) -> str:
    """HTML -> testo semplice leggibile: a capo per paragrafi, righe e righe di tabella, tabulazione
    tra le celle, "- " per gli elenchi, collegamenti come "testo (indirizzo)", barrato con U+0336."""
    h = re.sub(r"(?is)<(script|style|head)\b.*?</\1>", "", h)
    h = re.sub(r"[ \t\r\n]+", " ", h)

    def link(m):
        href = html.unescape(m.group(1)).strip()
        label = html.unescape(re.sub(r"<[^>]+>", "", m.group(2))).strip()
        if not label or label == href or href.lower() == "mailto:" + label.lower():
            return label or href
        return f"{label} ({href})"
    h = re.sub(r"(?is)<a\b[^>]*?href\s*=\s*[\"']([^\"']*)[\"'][^>]*>(.*?)</a>", link, h)
    h = re.sub(r"(?is)<(s|strike|del)\b[^>]*>(.*?)</\1>", lambda m: _strike_text(re.sub(r"<[^>]+>", "", m.group(2))), h)
    h = re.sub(r"(?i)<br\s*/?>", "\n", h)
    h = re.sub(r"(?i)</(p|div|h[1-6]|tr|ul|ol|table|blockquote|pre)\s*>", "\n", h)
    h = re.sub(r"(?i)</t[dh]\s*>", "\t", h)
    h = re.sub(r"(?i)<li\b[^>]*>", "- ", h)
    h = re.sub(r"(?i)</li\s*>", "\n", h)
    h = re.sub(r"<[^>]+>", "", h)
    h = html.unescape(h).replace("\xa0", " ")
    h = INVISIBLE.sub("", h)
    h = "\n".join(line.strip(" \t") for line in h.split("\n"))
    h = re.sub(r"\n{3,}", "\n\n", h)
    return h.strip()


def plain_fragment(text: str) -> str:
    """Testo (con o senza HTML) per le note in testo semplice. Senza HTML resta com'è,
    salvo <s>testo</s> che diventa testo barrato."""
    if has_html(text):
        return html_to_plain(text)
    return re.sub(r"<s>(.*?)</s>", _strike, text, flags=re.S | re.I)


def html_document(text: str) -> str:
    """Frammento HTML -> documento HTML completo (se non lo è già)."""
    if re.search(r"<\s*html\b", text, re.I):
        return text
    return f"<html><body><div style=\"font-family:Calibri,Arial,sans-serif\">{text}</div></body></html>"


def apply_plain_edits(src: str, edits: list[NoteEdit]) -> str:
    """Come apply_note_edits ma su note in testo semplice: il testo resta testo semplice,
    gli a capo restano quelli originali (\\r\\n oppure \\n). Ogni find deve comparire una sola volta."""
    nl = "\r\n" if "\r\n" in src else "\n"
    text = src.replace("\r\n", "\n")
    for e in edits:
        repl = plain_fragment(e.replace).replace("\r\n", "\n")
        if not e.find:
            if not text.strip():
                text = repl
            else:
                sep = "\n\n" if "\n\n" in text else "\n"
                text = text.rstrip("\n") + sep + repl
            continue
        needle = e.find.replace("\r\n", "\n")
        n = text.count(needle)
        if n == 0:
            raise ValueError(f"Testo '{e.find}' non trovato nelle note (il testo va copiato da read_task)")
        if n > 1:
            raise ValueError(f"Testo '{e.find}' presente {n} volte: aggiungi più parole per renderlo unico")
        text = text.replace(needle, repl, 1)
    return text.replace("\n", nl)


def _decode_html(raw: bytes) -> tuple[str, str]:
    """HTML di PR_HTML (byte) -> (testo, codifica usata)."""
    for enc in ("utf-8", "cp1252"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace"), "utf-8"


def _encode_html(text: str, enc: str) -> bytes:
    """HTML -> byte per PR_HTML, con la codifica che aveva; UTF-8 se il testo non ci sta."""
    try:
        return text.encode(enc)
    except UnicodeEncodeError:
        return text.encode("utf-8")


def task_note_formats(t) -> dict:
    """Rappresentazioni delle note di un'attività realmente presenti sul server:
    {"plain": str | None, "html": str | None, "enc": codifica di PR_HTML, "via_mapi": bool}.
    Se le proprietà MAPI non si leggono si ricava il formato dal campo EWS "body"."""
    plain = getattr(t, "mapi_body_text", None) or None
    raw = getattr(t, "mapi_body_html", None) or None
    htm, enc = (None, "utf-8")
    if raw:
        htm, enc = _decode_html(raw if isinstance(raw, bytes) else str(raw).encode("utf-8"))
    if plain is not None or htm is not None:
        return {"plain": plain, "html": htm, "enc": enc, "via_mapi": True}
    b = getattr(t, "body", None)
    if b is None or not str(b).strip():
        return {"plain": None, "html": None, "enc": "utf-8", "via_mapi": False}
    if isinstance(b, HTMLBody):
        return {"plain": None, "html": str(b), "enc": "utf-8", "via_mapi": False}
    return {"plain": str(b), "html": None, "enc": "utf-8", "via_mapi": False}



# ---------------------------------------------------------------- allegati da URL
# Il container scarica il file da Internet. Protezioni contro l'uso del container
# per leggere la rete locale (SSRF): solo http/https, solo indirizzi IP pubblici
# (controllati dopo la risoluzione DNS e a ogni redirect, con connessione fissata
# all'IP controllato), massimo 5 redirect, timeout, interruzione oltre il limite.
URL_TIMEOUT = 60          # secondi per operazione di rete
URL_DEADLINE = 180        # secondi complessivi per un download
URL_MAX_REDIRECTS = 5


def _public_ip(host: str, port: int) -> str:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise ValueError(f"Nome '{host}' non risolto ({e})") from e
    ips = []
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast:
            raise ValueError(f"'{host}' punta a un indirizzo non pubblico ({ip}): non consentito")
        ips.append(str(ip))
    if not ips:
        raise ValueError(f"Nessun indirizzo per '{host}'")
    return ips[0]


class _PinnedHTTP(http.client.HTTPConnection):
    def __init__(self, host, port, ip, timeout):
        super().__init__(host, port, timeout=timeout)
        self._ip = ip

    def connect(self):
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, port, ip, timeout):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._ip = ip

    def connect(self):
        sock = socket.create_connection((self._ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def _filename(url: str, headers, ctype: str) -> str:
    name = ""
    cd = headers.get("Content-Disposition")
    if cd:
        h = _MimeHeaders()
        h["Content-Disposition"] = cd
        name = h.get_filename() or ""
    if not name:
        name = urllib.parse.unquote(urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1])
    name = os.path.basename(name.replace("\\", "/")).strip() or "download"
    if "." not in name:
        name += mimetypes.guess_extension(ctype or "") or ""
    return name[:150]


def download_url(url: str, budget: int) -> FileAttachment:
    """Scarica url (massimo budget byte) e restituisce l'allegato."""
    start = time.monotonic()
    current = url.strip()
    for _ in range(URL_MAX_REDIRECTS + 1):
        u = urllib.parse.urlsplit(current)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError(f"Indirizzo non valido: {current} (solo http e https)")
        if u.username or u.password:
            raise ValueError("Indirizzi con utente e password non consentiti")
        port = u.port or (443 if u.scheme == "https" else 80)
        ip = _public_ip(u.hostname, port)
        cls = _PinnedHTTPS if u.scheme == "https" else _PinnedHTTP
        conn = cls(u.hostname, port, ip, URL_TIMEOUT)
        path = u.path or "/"
        if u.query:
            path += "?" + u.query
        try:
            conn.request("GET", path, headers={"User-Agent": "grommunio-mcp/1.17", "Accept": "*/*",
                                               "Accept-Encoding": "identity"})
            r = conn.getresponse()
            if r.status in (301, 302, 303, 307, 308):
                loc = r.getheader("Location")
                if not loc:
                    raise ValueError(f"Redirect senza destinazione da {current}")
                current = urllib.parse.urljoin(current, loc)
                continue
            if r.status != 200:
                raise ValueError(f"Download di {current} fallito: HTTP {r.status} {r.reason}")
            length = r.getheader("Content-Length")
            if length and length.isdigit() and int(length) > budget:
                raise ValueError(f"File troppo grande ({int(length) / 1048576:.1f} MB): "
                                 f"massimo {MAX_ATTACH_MB:g} MB per messaggio")
            chunks, size = [], 0
            while True:
                if time.monotonic() - start > URL_DEADLINE:
                    raise ValueError(f"Download di {current} troppo lento (oltre {URL_DEADLINE} s)")
                chunk = r.read(65536)
                if not chunk:
                    break
                size += len(chunk)
                if size > budget:
                    raise ValueError(f"File troppo grande: massimo {MAX_ATTACH_MB:g} MB per messaggio")
                chunks.append(chunk)
            ctype = (r.getheader("Content-Type") or "").split(";")[0].strip().lower()
            name = _filename(current, r.headers, ctype)
            ctype = ctype or mimetypes.guess_type(name)[0] or "application/octet-stream"
            log.info("allegato scaricato: %s (%d byte) da %s", name, size, u.hostname)
            return FileAttachment(name=name, content=b"".join(chunks), content_type=ctype)
        except (OSError, http.client.HTTPException) as e:
            raise ValueError(f"Download di {current} fallito: {e}") from e
        finally:
            conn.close()
    raise ValueError(f"Troppi redirect (oltre {URL_MAX_REDIRECTS})")



# ---------------------------------------------------------------- file caricati
# Il client carica il file con una normale richiesta HTTP (POST /<segreto>/upload)
# e riceve un codice; negli strumenti passa solo il codice (attach_upload), così il
# contenuto non deve passare dentro la chiamata MCP. I file restano in memoria
# (il container è read_only) per UPLOAD_TTL_MIN minuti, legati alla casella del segreto.

class _Upload:
    __slots__ = ("mailbox", "name", "content_type", "data", "expires")

    def __init__(self, mailbox, name, content_type, data, expires):
        self.mailbox, self.name, self.content_type = mailbox, name, content_type
        self.data, self.expires = data, expires


_uploads: dict[str, _Upload] = {}
_uploads_lock = threading.Lock()


def _purge_uploads() -> None:
    now = time.monotonic()
    for k in [k for k, u in _uploads.items() if u.expires < now]:
        del _uploads[k]


def store_upload(mb: str, name: str, ctype: str, data: bytes) -> tuple[str, float]:
    limit = int(UPLOAD_TOTAL_MB * 1024 * 1024)
    with _uploads_lock:
        _purge_uploads()
        used = sum(len(u.data) for u in _uploads.values())
        if used + len(data) > limit:
            raise ValueError(f"Spazio per i file caricati esaurito ({UPLOAD_TOTAL_MB:g} MB): "
                             f"riprova tra qualche minuto")
        uid = "up_" + secrets.token_urlsafe(12)
        _uploads[uid] = _Upload(mb, name, ctype, data, time.monotonic() + UPLOAD_TTL_MIN * 60)
    return uid, UPLOAD_TTL_MIN * 60


def take_upload(uid: str) -> FileAttachment:
    """Allegato da un codice di caricamento della casella corrente. Il file resta
    disponibile fino alla scadenza, così un nuovo tentativo può riusarlo."""
    u_id = (uid or "").strip()
    with _uploads_lock:
        _purge_uploads()
        u = _uploads.get(u_id)
    if u is None or u.mailbox != mailbox():
        raise ValueError(f"File caricato '{u_id}' non trovato o scaduto "
                         f"(restano {UPLOAD_TTL_MIN} minuti): ricaricalo con POST /<segreto>/upload")
    return FileAttachment(name=u.name, content=u.data, content_type=u.content_type)


# link monouso: token -> (casella, livello, etichetta, nome, scadenza)
_links: dict[str, tuple[str, str, str, str, float]] = {}


def new_upload_link(mb: str, level: str, label: str, name: str) -> str:
    with _uploads_lock:
        now = time.monotonic()
        for k in [k for k, v in _links.items() if v[4] < now]:
            del _links[k]
        token = secrets.token_urlsafe(24)
        _links[token] = (mb, level, label, name, now + UPLOAD_LINK_MIN * 60)
    return token


def use_upload_link(token: str):
    """Consuma il link (vale una sola volta); None se sconosciuto o scaduto."""
    with _uploads_lock:
        v = _links.pop(token, None)
    if v is None or v[4] < time.monotonic():
        return None
    return v


async def handle_upload(scope, receive, send, mb: str, level: str, label: str,
                        default_name: str = "") -> None:
    """POST /<segreto>/upload?name=<file>  corpo = byte del file (non multipart).
    Risposta JSON: upload_id, name, size, sha256, expires_in (secondi)."""
    async def reply(status: int, body: dict) -> None:
        await JSONResponse(body, status_code=status)(scope, receive, send)

    if not UPLOAD_ENABLED:
        return await reply(404, {"error": "caricamento disattivato (UPLOAD_ENABLED=false)"})
    if scope.get("method") != "POST":
        return await reply(405, {"error": "usa POST con i byte del file nel corpo"})
    if level == "read":
        log.warning("client %s (read): upload rifiutato", label)
        return await reply(403, {"error": "caricamento non consentito con accesso 'read'"})
    qs = urllib.parse.parse_qs(scope.get("query_string", b"").decode("latin-1"))
    raw_name = (qs.get("name") or [default_name])[0]
    name = os.path.basename(raw_name.replace("\\", "/")).strip()[:150]
    if not name:
        return await reply(400, {"error": "manca il nome del file: ?name=documento.pdf"})
    headers = dict(scope.get("headers") or [])
    ctype = headers.get(b"content-type", b"").decode("latin-1").split(";")[0].strip().lower()
    if not ctype or ctype in ("application/octet-stream", "application/x-www-form-urlencoded"):
        ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
    limit = int(MAX_ATTACH_MB * 1024 * 1024)
    chunks, size = [], 0
    while True:
        msg = await receive()
        if msg["type"] == "http.disconnect":
            return
        body = msg.get("body", b"")
        size += len(body)
        if size > limit:
            return await reply(413, {"error": f"file troppo grande: massimo {MAX_ATTACH_MB:g} MB"})
        chunks.append(body)
        if not msg.get("more_body"):
            break
    data = b"".join(chunks)
    if not data:
        return await reply(400, {"error": "corpo vuoto: manda i byte del file (curl --data-binary @file)"})
    try:
        uid, ttl = store_upload(mb, name, ctype, data)
    except ValueError as e:
        return await reply(507, {"error": str(e)})
    log.info("client %s: file caricato %s (%d byte)", label, name, len(data))
    return await reply(200, {"upload_id": uid, "name": name, "size": len(data),
                             "content_type": ctype, "sha256": hashlib.sha256(data).hexdigest(),
                             "expires_in": ttl})

def build_attachments(attachments: list[NewAttachment] | None,
                      attach_from: list[ExistingAttachment] | None,
                      attach_url: list[str] | None = None,
                      attach_upload: list[str] | None = None) -> list[FileAttachment]:
    """Prepara gli allegati e controlla il limite complessivo MAX_ATTACH_MB."""
    out: list[FileAttachment] = []
    for a in attachments or []:
        if isinstance(a, dict):
            a = NewAttachment(**a)
        name = os.path.basename(a.name.strip()) or "allegato"
        data = _decode_b64(name, a.content_base64)
        ctype = a.content_type or mimetypes.guess_type(name)[0] or "application/octet-stream"
        out.append(FileAttachment(name=name, content=data, content_type=ctype))
    for e in attach_from or []:
        if isinstance(e, dict):
            e = ExistingAttachment(**e)
        src = get_item(e.message_id)
        found = next((x for x in (src.attachments or []) if x.name == e.attachment_name), None)
        if found is None:
            names = ", ".join(x.name for x in (src.attachments or [])) or "nessuno"
            raise ValueError(f"Allegato '{e.attachment_name}' non trovato (presenti: {names})")
        if not isinstance(found, FileAttachment):
            raise ValueError(f"'{e.attachment_name}' è un messaggio allegato: per rimandarlo usa forward_email")
        out.append(FileAttachment(name=found.name, content=found.content or b"",
                                  content_type=found.content_type or "application/octet-stream"))
    for uid in attach_upload or []:
        out.append(take_upload(uid))
    limit = int(MAX_ATTACH_MB * 1024 * 1024)
    if attach_url and not ATTACH_URL_ENABLED:
        raise ValueError("Allegati da URL disattivati (ATTACH_URL_ENABLED=false)")
    for url in attach_url or []:
        out.append(download_url(url, limit - sum(len(x.content) for x in out)))
    total = sum(len(x.content) for x in out)
    if total > MAX_ATTACH_MB * 1024 * 1024:
        raise ValueError(f"Allegati troppo grandi: {total / 1048576:.1f} MB, massimo {MAX_ATTACH_MB:g} MB")
    return out


def attach_and_finish(item, atts: list[FileAttachment], send: bool) -> None:
    """Item già salvato in Bozze: aggiunge gli allegati e, se richiesto, lo invia
    (copia in Posta inviata). Prima salvare e poi allegare funziona con ogni server EWS."""
    if atts:
        item.attach(atts)
    if send:
        item.send(save_copy=True, copy_to_folder=account().sent)


def saved_draft(result):
    """Da risultato di save() di una risposta/inoltro al messaggio in Bozze."""
    rid = getattr(result, "id", None)
    if not rid:
        raise RuntimeError("Il server non ha restituito l'id della bozza")
    items = list(account().fetch(ids=[ItemId(id=rid, changekey=getattr(result, "changekey", None))]))
    if not items or isinstance(items[0], Exception):
        raise RuntimeError(f"Bozza non trovata: {items[0] if items else rid}")
    return items[0]


def check_from(from_address: str | None) -> Mailbox | None:
    """Mittente da impostare. Con un account di servizio (delega) il mittente va
    sempre indicato, altrimenti grommunio usa l'account di servizio."""
    mb = mailbox()
    delegated = EWS_USER.strip().lower() != mb.lower()
    if not from_address or from_address.strip().lower() == mb.lower():
        return Mailbox(email_address=mb) if delegated else None
    a = from_address.strip().lower()
    if a not in SEND_AS:
        raise ValueError(f"Indirizzo mittente {from_address} non abilitato (variabile SEND_AS). "
                         f"Ammessi: {', '.join([mb] + SEND_AS)}")
    return Mailbox(email_address=from_address.strip())


WELL_KNOWN = {
    "inbox": "inbox", "posta in arrivo": "inbox", "arrivo": "inbox",
    "sent": "sent", "inviata": "sent", "posta inviata": "sent", "inviati": "sent",
    "drafts": "drafts", "bozze": "drafts",
    "trash": "trash", "eliminata": "trash", "posta eliminata": "trash", "cestino": "trash",
    "junk": "junk", "spam": "junk", "posta indesiderata": "junk",
    "outbox": "outbox", "posta in uscita": "outbox",
}


def all_mail_folders() -> list[Folder]:
    # exchangelib tiene in memoria l'albero delle cartelle letto la prima volta: senza
    # svuotarlo, cartelle create dopo (da Outlook, dal web...) non si vedono e i conteggi
    # di messaggi e non letti restano quelli vecchi
    account().root.clear_cache()
    root = account().msg_folder_root
    return [f for f in root.walk() if isinstance(f, Folder) and
            (f.folder_class in (None, "IPF.Note") or f.folder_class.startswith("IPF.Note"))]


def folder_path(f: Folder) -> str:
    root_path = account().msg_folder_root.absolute
    p = f.absolute
    return p[len(root_path):].lstrip("/") if p.startswith(root_path) else p


def resolve_folder(name: str | None) -> Folder:
    if not name:
        return account().inbox
    key = name.strip().lower()
    if key in WELL_KNOWN:
        return getattr(account(), WELL_KNOWN[key])
    folders = all_mail_folders()
    for f in folders:                      # percorso completo, es. "Posta in arrivo/Fatture"
        if folder_path(f).lower() == key.strip("/"):
            return f
    matches = [f for f in folders if (f.name or "").lower() == key]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ValueError("Più cartelle con questo nome, usa il percorso completo: " +
                         ", ".join(folder_path(f) for f in matches))
    raise ValueError(f"Cartella '{name}' non trovata. Usa list_folders per l'elenco.")


DATE_ATTRS = ("datetime_received", "mapi_delivery_time", "datetime_sent",
              "mapi_submit_time", "datetime_created", "last_modified_time")


def item_date(m):
    for a in DATE_ATTRS:
        v = getattr(m, a, None)
        if v:
            return v
    return None


def msg_summary(m) -> dict[str, Any]:
    return {
        "ref": ref_for(m.id),
        "id": m.id,
        "date": iso(item_date(m)),
        "from": mbox(getattr(m, "sender", None)),
        "to": getattr(m, "display_to", None),
        "subject": m.subject,
        "is_read": getattr(m, "is_read", None),
        "has_attachments": getattr(m, "has_attachments", None),
    }


BASE_FIELDS = ("id", "changekey", "subject", "sender", "display_to",
               "datetime_received", "datetime_sent", "datetime_created",
               "last_modified_time", "is_read", "has_attachments")
MAPI_FIELDS = ("mapi_delivery_time", "mapi_submit_time")
_use_mapi = True


def fetch(qs, n: int, extra: tuple = ()) -> list:
    """Esegue la query con i campi di riepilogo; se il server rifiuta le
    proprietà MAPI, le disattiva e riprova senza."""
    global _use_mapi
    if _use_mapi:
        try:
            return list(qs.only(*BASE_FIELDS, *MAPI_FIELDS, *extra)[:n])
        except Exception as e:  # noqa: BLE001
            log.warning("Proprietà MAPI delle date non supportate (%s): le disattivo", e)
            _use_mapi = False
    return list(qs.only(*BASE_FIELDS, *extra)[:n])

# ---------------------------------------------------------------- server MCP

mcp = FastMCP(
    "grommunio",
    instructions=(
        "Accesso a una casella grommunio (posta, calendario, attività, contatti); "
        "lo strumento whoami dice quale. "
        f"Fuso orario {TIMEZONE}. Prima di inviare, rispondere, spostare o cancellare "
        "conferma sempre con l'utente destinatari, testo e azione."
    ),
    host="0.0.0.0",
    port=MCP_PORT,
    streamable_http_path="/mcp",   # il segreto lo toglie SecretRouter
    stateless_http=True,
    json_response=True,
    log_level=os.environ.get("LOG_LEVEL", "INFO"),
    # dietro nginx l'Host è mcp.example.com: la protezione DNS-rebinding serve
    # per i server in ascolto su localhost, qui la sicurezza la fanno segreto e nginx
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)

RO = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)


NO_DELETE_TOOLS = {"move_email", "delete_email", "delete_event", "delete_task",
                   "delete_contact"}


def check_access(fn):
    """Rifiuta lo strumento se il livello del client non lo permette."""
    import functools

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        level = CURRENT_ACCESS.get()
        if level == "read" or (level == "write" and fn.__name__ in NO_DELETE_TOOLS):
            log.warning("client %s (%s): %s rifiutato", CURRENT_LABEL.get(), level, fn.__name__)
            raise PermissionError(f"Operazione non consentita con accesso '{level}'")
        return await fn(*args, **kwargs)
    return wrapper


def write_tool(**kw):
    """Registra uno strumento che modifica, controllato dal livello del client."""
    def deco(fn):
        return mcp.tool(**kw)(check_access(fn))
    return deco


@mcp.custom_route("/health", methods=["GET"])
async def health(_: Request):
    return PlainTextResponse("ok")


# ----- generale


@mcp.tool(annotations=RO)
async def whoami() -> dict:
    """Dice quale casella sta usando questo connettore e cosa può fare."""
    return {"mailbox": mailbox(), "service_account": EWS_USER, "access": CURRENT_ACCESS.get(),
            "send_as": SEND_AS, "timezone": TIMEZONE}


# ----- posta


@mcp.tool(annotations=RO)
async def list_folders() -> list[dict]:
    """Elenca le cartelle di posta con numero di messaggi e non letti."""
    def _do():
        return [{"path": folder_path(f), "total": f.total_count, "unread": f.unread_count}
                for f in all_mail_folders()]
    return await run(_do)


@mcp.tool(annotations=RO)
async def search_emails(
    folder: str = "inbox",
    text: str | None = None,
    sender: str | None = None,
    since: str | None = None,
    until: str | None = None,
    unread_only: bool = False,
    limit: int = 20,
) -> list[dict]:
    """Cerca messaggi in una cartella (default: posta in arrivo), dal più recente.
    Ogni risultato ha un ref corto: usalo come message_id negli altri strumenti.

    folder: nome o percorso (inbox, sent, drafts, trash, junk o es. "Posta in arrivo/Fatture").
    text: parola cercata in oggetto e testo. sender: parte del nome o dell'indirizzo del mittente.
    since/until: date ISO, es. 2026-11-01. limit: massimo 100.
    """
    limit = max(1, min(limit, 100))

    def _do():
        f = resolve_folder(folder)
        qs = f.all()
        if since:
            qs = qs.filter(datetime_received__gte=parse_dt(since))
        if until:
            qs = qs.filter(datetime_received__lte=parse_dt(until, end_of_day=True))
        if unread_only:
            qs = qs.filter(is_read=False)
        qs = qs.order_by("-datetime_received")

        if not text and not sender:
            return [msg_summary(m) for m in fetch(qs, limit)]

        # prima la ricerca lato server; se grommunio non supporta il filtro, si filtra qui
        try:
            sq = qs
            if text:
                sq = sq.filter(Q(subject__icontains=text) | Q(body__icontains=text))
            items = fetch(sq, limit * 3)
            if sender:
                s = sender.lower()
                items = [m for m in items if s in (mbox(m.sender) or "").lower()]
            if items or not sender:
                return [msg_summary(m) for m in items[:limit]]
        except Exception as e:  # noqa: BLE001
            log.info("Ricerca lato server non riuscita (%s), uso il filtro locale", e)

        out, scanned = [], 0
        t, s = (text or "").lower(), (sender or "").lower()
        for m in fetch(qs, 1000, ("body",)):
            scanned += 1
            if s and s not in (mbox(m.sender) or "").lower():
                continue
            if t and t not in (m.subject or "").lower() and t not in body_text(m).lower():
                continue
            out.append(msg_summary(m))
            if len(out) >= limit:
                break
        return out

    return await run(_do)


@mcp.tool(annotations=RO)
async def read_email(message_id: str, mark_as_read: bool = False) -> dict:
    """Legge un messaggio completo (testo, destinatari, allegati).

    message_id: il campo ref restituito dalla ricerca (8 caratteri), oppure l'id completo.
    """
    def _do():
        m = get_item(message_id)
        if mark_as_read and not m.is_read:
            m.is_read = True
            m.save(update_fields=["is_read"])
        return {
            **msg_summary(m),
            "to": mailboxes(m.to_recipients),
            "cc": mailboxes(m.cc_recipients),
            "reply_to": mailboxes(getattr(m, "reply_to", None)),
            "body": body_text(m),
            "attachments": [
                {"name": a.name, "size": getattr(a, "size", None),
                 "content_type": getattr(a, "content_type", None),
                 "attachment_id": a.attachment_id.id if a.attachment_id else None}
                for a in (m.attachments or [])
            ],
        }
    return await run(_do)


def find_attachment(message_id: str, attachment_name: str):
    """Allegato di file di un messaggio, per nome esatto (o senza maiuscole)."""
    m = get_item(message_id)
    atts = m.attachments or []
    a = next((x for x in atts if x.name == attachment_name), None) or next(
        (x for x in atts if (x.name or "").lower() == attachment_name.lower()), None)
    if a is None:
        names = ", ".join(x.name for x in atts) or "nessuno"
        raise ValueError(f"Allegato '{attachment_name}' non trovato (presenti: {names})")
    if not isinstance(a, FileAttachment):
        raise ValueError(f"'{a.name}' è un messaggio allegato, non un file: aprilo con "
                         "read_email o rimandalo con forward_email")
    data = a.content or b""
    if len(data) > MAX_GET_ATTACH_MB * 1024 * 1024:
        raise ValueError(f"Allegato di {len(data) / 1048576:.1f} MB, oltre il limite di "
                         f"{MAX_GET_ATTACH_MB:g} MB (MAX_GET_ATTACH_MB)")
    return a, data


@write_tool(annotations=WRITE)
async def send_email(
    to: list[str],
    subject: str,
    body: str,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    is_html: bool = False,
    from_address: str | None = None,
    attachments: list[NewAttachment] | None = None,
    attach_from: list[ExistingAttachment] | None = None,
    attach_url: list[str] | None = None,
    attach_upload: list[str] | None = None,
) -> dict:
    """Invia subito un nuovo messaggio (copia in Posta inviata).

    Chiedi sempre conferma all'utente prima di usarlo. from_address: mittente
    alternativo, solo tra quelli abilitati in SEND_AS (es. info@example.com).
    attachments: file nuovi [{name, content_base64, content_type?}].
    attach_from: allegati di messaggi già in casella [{message_id, attachment_name}].
    attach_url: indirizzi http/https di file su Internet: li scarica il server e li allega
    (usalo per mandare file trovati sul web, senza passarne il contenuto).
    attach_upload: codici upload_id di file caricati prima con POST /<segreto>/upload
    (usalo per i file che hai sul tuo computer di lavoro: niente base64 nella chiamata).
    Limite complessivo: MAX_ATTACH_MB (predefinito 20 MB).
    """
    def _do():
        atts = build_attachments(attachments, attach_from, attach_url, attach_upload)
        folder = account().drafts if atts else account().sent
        m = Message(account=account(), folder=folder, subject=subject,
                    body=make_body(body, is_html), to_recipients=addr_list(to),
                    cc_recipients=addr_list(cc), bcc_recipients=addr_list(bcc))
        author = check_from(from_address)
        if author:
            m.author = author
        if atts:
            m.save()
            attach_and_finish(m, atts, send=True)
        else:
            m.send_and_save()
        return {"status": "inviato", "subject": subject, "to": to,
                "from": from_address or mailbox(), "attachments": [a.name for a in atts]}
    return await run(_do)


@write_tool(annotations=WRITE)
async def create_draft(
    to: list[str],
    subject: str,
    body: str,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    is_html: bool = False,
    from_address: str | None = None,
    attachments: list[NewAttachment] | None = None,
    attach_from: list[ExistingAttachment] | None = None,
    attach_url: list[str] | None = None,
    attach_upload: list[str] | None = None,
) -> dict:
    """Crea una bozza in Bozze senza inviarla (l'utente la rivede e la invia da Outlook).
    attachments: file nuovi [{name, content_base64, content_type?}].
    attach_from: allegati di messaggi già in casella [{message_id, attachment_name}].
    attach_url: indirizzi http/https di file su Internet: li scarica il server e li allega
    (usalo per mandare file trovati sul web, senza passarne il contenuto).
    attach_upload: codici upload_id di file caricati prima con POST /<segreto>/upload
    (usalo per i file che hai sul tuo computer di lavoro: niente base64 nella chiamata).
    Limite complessivo: MAX_ATTACH_MB (predefinito 20 MB).
    """
    def _do():
        atts = build_attachments(attachments, attach_from, attach_url, attach_upload)
        m = Message(account=account(), folder=account().drafts, subject=subject,
                    body=make_body(body, is_html), to_recipients=addr_list(to),
                    cc_recipients=addr_list(cc), bcc_recipients=addr_list(bcc))
        author = check_from(from_address)
        if author:
            m.author = author
        m.save()
        attach_and_finish(m, atts, send=False)
        return {"status": "bozza salvata", "ref": ref_for(m.id), "id": m.id, "subject": subject,
                "attachments": [a.name for a in atts]}
    return await run(_do)


@write_tool(annotations=WRITE)
async def reply_email(
    message_id: str,
    body: str,
    reply_all: bool = False,
    draft_only: bool = False,
    is_html: bool = False,
    attachments: list[NewAttachment] | None = None,
    attach_from: list[ExistingAttachment] | None = None,
    attach_url: list[str] | None = None,
    attach_upload: list[str] | None = None,
) -> dict:
    """Risponde a un messaggio citando l'originale. Con draft_only=True salva solo la bozza.

    Chiedi conferma all'utente prima di inviare.
    attachments: file nuovi [{name, content_base64, content_type?}].
    attach_from: allegati di messaggi già in casella [{message_id, attachment_name}].
    attach_url: indirizzi http/https di file su Internet: li scarica il server e li allega
    (usalo per mandare file trovati sul web, senza passarne il contenuto).
    attach_upload: codici upload_id di file caricati prima con POST /<segreto>/upload
    (usalo per i file che hai sul tuo computer di lavoro: niente base64 nella chiamata).
    Limite complessivo: MAX_ATTACH_MB (predefinito 20 MB).
    """
    def _do():
        atts = build_attachments(attachments, attach_from, attach_url, attach_upload)
        m = get_item(message_id)
        subj = m.subject or ""
        if not re.match(r"^(re|r)\s*:", subj, re.I):
            subj = f"R: {subj}"
        b = make_body(body, is_html)
        author = check_from(None)
        if reply_all:
            r = m.create_reply_all(subject=subj, body=b, author=author)
        else:
            r = m.create_reply(subject=subj, body=b, author=author)
        names = [a.name for a in atts]
        if draft_only or atts:
            d = saved_draft(r.save(account().drafts))
            attach_and_finish(d, atts, send=not draft_only)
            if draft_only:
                return {"status": "bozza di risposta salvata", "subject": subj, "attachments": names}
            return {"status": "risposta inviata", "subject": subj, "reply_all": reply_all,
                    "attachments": names}
        r.send()
        return {"status": "risposta inviata", "subject": subj, "reply_all": reply_all}
    return await run(_do)


@write_tool(annotations=WRITE)
async def forward_email(
    message_id: str,
    to: list[str],
    body: str = "",
    is_html: bool = False,
    attachments: list[NewAttachment] | None = None,
    attach_from: list[ExistingAttachment] | None = None,
    attach_url: list[str] | None = None,
    attach_upload: list[str] | None = None,
) -> dict:
    """Inoltra un messaggio (con i suoi allegati) ai destinatari indicati. Chiedi conferma prima.

    attachments: file nuovi [{name, content_base64, content_type?}].
    attach_from: allegati di messaggi già in casella [{message_id, attachment_name}].
    attach_url: indirizzi http/https di file su Internet: li scarica il server e li allega
    (usalo per mandare file trovati sul web, senza passarne il contenuto).
    attach_upload: codici upload_id di file caricati prima con POST /<segreto>/upload
    (usalo per i file che hai sul tuo computer di lavoro: niente base64 nella chiamata).
    Limite complessivo: MAX_ATTACH_MB (predefinito 20 MB).  Si aggiungono a quelli dell'originale.
    """
    def _do():
        atts = build_attachments(attachments, attach_from, attach_url, attach_upload)
        m = get_item(message_id)
        subj = m.subject or ""
        if not re.match(r"^(fw|fwd|i)\s*:", subj, re.I):
            subj = f"I: {subj}"
        f = m.create_forward(subject=subj, body=make_body(body, is_html), to_recipients=addr_list(to))
        f.author = check_from(None)
        if atts:
            d = saved_draft(f.save(account().drafts))
            attach_and_finish(d, atts, send=True)
        else:
            f.send()
        return {"status": "inoltrato", "subject": subj, "to": to,
                "attachments_added": [a.name for a in atts]}
    return await run(_do)


@write_tool(annotations=WRITE)
async def send_draft(message_id: str) -> dict:
    """Invia una bozza già salvata in Bozze, così com'è (testo, destinatari, allegati).
    Dopo l'invio la bozza esce da Bozze e la copia va in Posta inviata.

    message_id: ref (o id completo) della bozza, es. quello restituito da create_draft
    o da search_emails(folder="drafts"). Chiedi sempre conferma all'utente prima di usarlo.
    """
    def _do():
        m = get_item(message_id)
        if not isinstance(m, Message):
            raise ValueError("L'elemento non è un messaggio di posta")
        drafts = account().drafts
        pid = getattr(getattr(m, "parent_folder_id", None), "id", None)
        if pid and drafts.id and pid != drafts.id:
            raise ValueError("Il messaggio non è nella cartella Bozze: send_draft invia solo bozze")
        if getattr(m, "is_draft", True) is False:
            raise ValueError("Il messaggio non è una bozza (già inviato o ricevuto)")
        if not (m.to_recipients or m.cc_recipients or m.bcc_recipients):
            raise ValueError("La bozza non ha destinatari")
        names = [a.name for a in (m.attachments or [])]
        to = mailboxes(m.to_recipients)
        m.send(save_copy=True, copy_to_folder=account().sent)
        return {"status": "bozza inviata", "subject": m.subject, "to": to,
                "cc": mailboxes(m.cc_recipients), "attachments": names}
    return await run(_do)


@write_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                        idempotentHint=True, openWorldHint=False))
async def mark_email(message_id: str, is_read: bool = True) -> dict:
    """Segna un messaggio come letto (is_read=True) o da leggere (False)."""
    def _do():
        m = get_item(message_id)
        m.is_read = is_read
        m.save(update_fields=["is_read"])
        return {"status": "ok", "is_read": is_read}
    return await run(_do)


@write_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False))
async def move_email(message_id: str, folder: str) -> dict:
    """Sposta un messaggio in un'altra cartella (nome o percorso)."""
    def _do():
        m = get_item(message_id)
        f = resolve_folder(folder)
        m.move(f)
        return {"status": "spostato", "folder": folder_path(f)}
    return await run(_do)


@write_tool(annotations=DESTRUCTIVE)
async def delete_email(message_id: str) -> dict:
    """Sposta un messaggio in Posta eliminata (recuperabile). Chiedi conferma prima."""
    def _do():
        m = get_item(message_id)
        m.move_to_trash()
        return {"status": "spostato in Posta eliminata"}
    return await run(_do)


@write_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False))
async def upload_link(name: str) -> dict:
    """Crea un link monouso per caricare un file da allegare, senza passarne il contenuto
    nella chiamata. Carica il file con il comando curl restituito (dal tuo computer di
    lavoro), poi usa l'upload_id della risposta in attach_upload di send_email,
    create_draft, reply_email o forward_email.

    name: nome del file come comparirà nell'allegato, es. documento.pdf.
    """
    if not UPLOAD_ENABLED:
        raise ValueError("Caricamento disattivato (UPLOAD_ENABLED=false)")
    if not PUBLIC_URL:
        raise ValueError("Manca PUBLIC_URL nel .env (es. https://mcp.example.com)")
    clean = os.path.basename((name or "").replace("\\", "/")).strip()[:150]
    if not clean:
        raise ValueError("Indica il nome del file, es. documento.pdf")
    token = new_upload_link(mailbox(), CURRENT_ACCESS.get(), CURRENT_LABEL.get(), clean)
    url = f"{PUBLIC_URL}/u/{token}"
    return {"url": url, "name": clean, "expires_in": UPLOAD_LINK_MIN * 60, "single_use": True,
            "curl": f"curl -sS --data-binary @<percorso-del-file> '{url}'",
            "max_mb": MAX_ATTACH_MB}


# ----- calendario


def event_dict(e) -> dict:
    return {
        "ref": ref_for(e.id),
        "id": e.id,
        "subject": e.subject,
        "start": iso(e.start),
        "end": iso(e.end),
        "all_day": e.is_all_day,
        "location": e.location,
        "organizer": mbox(e.organizer),
        "attendees": [mbox(a.mailbox) for a in (e.required_attendees or []) if a.mailbox],
    }


@mcp.tool(annotations=RO)
async def list_events(start: str, end: str | None = None, limit: int = 50) -> list[dict]:
    """Elenca gli appuntamenti tra start ed end (date ISO; end di default = start + 7 giorni).
    Le ricorrenze vengono espanse."""
    def _do():
        s = parse_dt(start)
        e = parse_dt(end, end_of_day=True) if end else s + dt.timedelta(days=7)
        items = account().calendar.view(start=s, end=e).only(
            "id", "changekey", "subject", "start", "end", "is_all_day", "location",
            "organizer", "required_attendees")
        return [event_dict(x) for x in list(items)[: max(1, min(limit, 200))]]
    return await run(_do)


@mcp.tool(annotations=RO)
async def read_event(event_id: str) -> dict:
    """Dettagli di un appuntamento, compresa la descrizione."""
    def _do():
        e = get_item(event_id)
        return {**event_dict(e), "body": body_text(e),
                "optional_attendees": [mbox(a.mailbox) for a in (e.optional_attendees or []) if a.mailbox],
                "reminder_minutes": e.reminder_minutes_before_start if e.reminder_is_set else None}
    return await run(_do)


@write_tool(annotations=WRITE)
async def create_event(
    subject: str,
    start: str,
    end: str | None = None,
    all_day: bool = False,
    location: str | None = None,
    body: str | None = None,
    attendees: list[str] | None = None,
    optional_attendees: list[str] | None = None,
    reminder_minutes: int | None = 15,
) -> dict:
    """Crea un appuntamento. start/end ISO, es. 2026-12-03T15:00 (end default: +1 ora).
    Per un evento di tutto il giorno usa all_day=True e date semplici (end = giorno dopo l'ultimo).
    attendees = invitati obbligatori, optional_attendees = facoltativi (per conoscenza).
    Se ci sono invitati parte l'invito: chiedi conferma prima."""
    def _do():
        if all_day:
            s = parse_date(start)
            e = parse_date(end) if end else s + dt.timedelta(days=1)
        else:
            s = parse_dt(start)
            e = parse_dt(end) if end else s + dt.timedelta(hours=1)
        item = CalendarItem(
            account=account(), folder=account().calendar, subject=subject,
            start=s, end=e, is_all_day=all_day, location=location,
            body=make_body(body, False) if body else None,
            required_attendees=attendees or None,
            optional_attendees=optional_attendees or None,
            reminder_is_set=reminder_minutes is not None,
            reminder_minutes_before_start=reminder_minutes or 0,
        )
        item.save(send_meeting_invitations="SendToAllAndSaveCopy" if (attendees or optional_attendees) else "SendToNone")
        return {"status": "creato", **event_dict(item)}
    return await run(_do)


@write_tool(annotations=WRITE)
async def update_event(
    event_id: str,
    subject: str | None = None,
    start: str | None = None,
    end: str | None = None,
    location: str | None = None,
    body: str | None = None,
    add_attendees: list[str] | None = None,
    add_optional_attendees: list[str] | None = None,
    remove_attendees: list[str] | None = None,
) -> dict:
    """Modifica un appuntamento esistente (solo i campi indicati).
    add_attendees = aggiunge invitati obbligatori, add_optional_attendees = aggiunge
    invitati facoltativi (per conoscenza), remove_attendees = toglie invitati (indirizzi email).
    Se cambiano solo gli invitati, l'invito parte solo a chi e' stato aggiunto o tolto;
    se cambiano anche orario o altro, l'aggiornamento arriva a tutti. Chiedi conferma prima."""
    def _do():
        e = get_item(event_id)
        fields = []
        if subject is not None:
            e.subject = subject; fields.append("subject")
        if start is not None:
            e.start = parse_date(start) if e.is_all_day else parse_dt(start); fields.append("start")
        if end is not None:
            e.end = parse_date(end) if e.is_all_day else parse_dt(end); fields.append("end")
        if location is not None:
            e.location = location; fields.append("location")
        if body is not None:
            e.body = make_body(body, False); fields.append("body")
        def _emails(lst):
            return {(a.mailbox.email_address or "").lower() for a in (lst or [])}

        att_changed = False
        for campo, nuovi in (("required_attendees", add_attendees),
                             ("optional_attendees", add_optional_attendees)):
            if not nuovi:
                continue
            presenti = _emails(e.required_attendees) | _emails(e.optional_attendees)
            lista = list(getattr(e, campo) or [])
            aggiunti = [a.strip() for a in nuovi if a.strip() and a.strip().lower() not in presenti]
            if aggiunti:
                lista += [Attendee(mailbox=Mailbox(email_address=a)) for a in aggiunti]
                setattr(e, campo, lista)
                fields.append(campo)
                att_changed = True
        togli = {a.strip().lower() for a in (remove_attendees or []) if a.strip()}
        if togli:
            for campo in ("required_attendees", "optional_attendees"):
                lista = list(getattr(e, campo) or [])
                resto = [a for a in lista if (a.mailbox.email_address or "").lower() not in togli]
                if len(resto) != len(lista):
                    setattr(e, campo, resto or None)
                    if campo not in fields:
                        fields.append(campo)
                    att_changed = True
        if not fields:
            return {"status": "niente da modificare"}
        has_att = bool(e.required_attendees or e.optional_attendees)
        solo_invitati = att_changed and set(fields) <= {"required_attendees", "optional_attendees"}
        if not (has_att or att_changed):
            invio = "SendToNone"
        elif solo_invitati:
            invio = "SendToChangedAndSaveCopy"
        else:
            invio = "SendToAllAndSaveCopy"
        e.save(update_fields=fields, send_meeting_invitations=invio)
        return {"status": "modificato", **event_dict(e)}
    return await run(_do)


@write_tool(annotations=DESTRUCTIVE)
async def delete_event(event_id: str) -> dict:
    """Cancella un appuntamento (lo sposta in Posta eliminata). Chiedi conferma prima."""
    def _do():
        e = get_item(event_id)
        e.move_to_trash()
        return {"status": "appuntamento cancellato", "subject": e.subject}
    return await run(_do)


# ----- attività


def task_dict(t) -> dict:
    return {"ref": ref_for(t.id), "id": t.id, "subject": t.subject, "status": t.status,
            "due_date": iso(t.due_date),
            "percent_complete": float(t.percent_complete) if t.percent_complete is not None else None,
            "importance": t.importance}


@mcp.tool(annotations=RO)
async def list_tasks(include_completed: bool = False, limit: int = 50) -> list[dict]:
    """Elenca le attività (di default solo quelle non completate)."""
    def _do():
        out = []
        for t in account().tasks.all().only(
                "id", "changekey", "subject", "status", "due_date", "percent_complete", "importance"):
            if not isinstance(t, Task):
                continue
            if not include_completed and t.status == "Completed":
                continue
            out.append(task_dict(t))
        out.sort(key=lambda x: (x["due_date"] is None, x["due_date"] or ""))
        return out[: max(1, min(limit, 200))]
    return await run(_do)


@write_tool(annotations=WRITE)
async def create_task(subject: str, due_date: str | None = None, body: str | None = None,
                      importance: str = "Normal") -> dict:
    """Crea un'attività. due_date ISO (es. 2026-12-10). importance: Low, Normal, High.

    body: note. Il testo semplice c'è sempre (non tutti i client leggono l'HTML). Se il testo contiene
    HTML (collegamenti <a href>, grassetto <b>, tabelle, elenchi...) si salvano anche l'HTML e,
    come testo semplice, la sua versione leggibile; senza HTML si salva solo il testo semplice."""
    def _do():
        imp = IMPORTANCE.get((importance or "Normal").strip().lower())
        if not imp:
            raise ValueError("importance non valida: usa Low, Normal o High")
        plain = html_text = None
        if body and body.strip():
            if has_html(body):
                html_text, plain = html_document(body), html_to_plain(body)
            else:
                plain = plain_fragment(body)
        t = Task(account=account(), folder=account().tasks, subject=subject,
                 due_date=parse_date(due_date) if due_date else None,
                 body=Body(plain) if plain else None, importance=imp)
        warning = None
        if html_text is not None:
            t.mapi_body_html = _encode_html(html_text, "utf-8")
            try:
                t.save()
            except Exception as e:  # noqa: BLE001
                log.warning("Scrittura MAPI dell'HTML fallita (%s): creo l'attività solo con testo semplice", e)
                t.mapi_body_html = None
                t.save()
                warning = "creata solo con testo semplice (il server ha rifiutato l'HTML)"
        else:
            t.save()
        out = {"status": "creata", **task_dict(t)}
        if warning:
            out["avviso"] = warning
        return out
    return await run(_do)


IMPORTANCE = {"low": "Low", "bassa": "Low", "normal": "Normal", "normale": "Normal",
              "high": "High", "alta": "High"}


@mcp.tool(annotations=RO)
async def read_task(task_id: str) -> dict:
    """Legge un'attività con le note in testo leggibile. Il testo da modificare va copiato da qui."""
    def _do():
        t = get_item(task_id)
        if not isinstance(t, Task):
            raise ValueError("L'elemento indicato non è un'attività")
        return {**task_dict(t), "notes": body_text(t)}
    return await run(_do)


@write_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                        idempotentHint=True, openWorldHint=False))
async def update_task(task_id: str, subject: str | None = None, due_date: str | None = None,
                      importance: str | None = None, body: str | None = None,
                      note_edits: list[NoteEdit] | None = None) -> dict:
    """Modifica un'attività: cambia solo i campi indicati.

    task_id: il ref restituito da list_tasks. subject: nuovo titolo.
    due_date: scadenza ISO (es. 2026-12-10); stringa vuota "" per toglierla.
    importance: Low, Normal o High (anche bassa, normale, alta).
    body: sostituisce TUTTE le note con questo testo; stringa vuota "" per cancellarle.
    note_edits: modifiche a parti delle note, una per voce {find, replace}:
      - sostituire: find = testo vecchio (copiato da read_task), replace = testo nuovo
      - cancellare un pezzo: replace vuoto
      - barrare: replace = <s>testo</s>
      - aggiungere in fondo: find vuoto
      Le altre parti delle note restano uguali.
    """
    def _do():
        t = get_item(task_id)
        if not isinstance(t, Task):
            raise ValueError("L'elemento indicato non è un'attività")
        fields = []
        if subject is not None:
            if not subject.strip():
                raise ValueError("Il titolo non può essere vuoto")
            t.subject = subject.strip()
            fields.append("subject")
        if due_date is not None:
            t.due_date = parse_date(due_date) if due_date.strip() else None
            fields.append("due_date")
        if importance is not None:
            imp = IMPORTANCE.get(importance.strip().lower())
            if not imp:
                raise ValueError("importance non valida: usa Low, Normal o High")
            t.importance = imp
            fields.append("importance")
        if body is not None and note_edits:
            raise ValueError("Usa body oppure note_edits, non tutti e due")
        body_change = None            # (formati prima, testo semplice nuovo, HTML nuovo)
        if body is not None or note_edits:
            fm = task_note_formats(t)
            new_plain, new_html = fm["plain"], fm["html"]
            if body is not None:
                # sostituzione totale. Il testo semplice c'è sempre (i client non leggono tutti l'HTML).
                # L'HTML si scrive se il nuovo testo lo richiede (collegamenti, grassetto, tabelle...)
                # o se c'era già, perché le due versioni restino uguali.
                if has_html(body):
                    new_html = html_document(body)
                    new_plain = html_to_plain(body)
                else:
                    new_plain = plain_fragment(body)
                    if new_html is not None:
                        new_html = str(make_body(body, False)) if body.strip() else ""
            else:
                wants_html = any(has_html(e.replace) for e in note_edits)
                if wants_html and new_html is None:
                    # prima modifica che richiede HTML: lo ricavo dal testo semplice esistente
                    new_html = str(make_body(new_plain or "", False))
                if new_html is not None:
                    new_html = apply_note_edits(new_html, note_edits)
                    # il testo semplice deve esistere e restare uguale all'HTML
                    new_plain = html_to_plain(new_html) if (wants_html or new_plain is None) else \
                        apply_plain_edits(new_plain, note_edits)
                else:
                    new_plain = apply_plain_edits(new_plain or "", note_edits)
            body_change = (fm, new_plain, new_html)
        warning = None
        if body_change:
            fm, new_plain, new_html = body_change
            if fm["via_mapi"] or (fm["plain"] is None and fm["html"] is None):
                # scrive direttamente le rappresentazioni presenti, ciascuna nel suo formato
                try:
                    if new_plain is not None:
                        t.mapi_body_text = new_plain
                        fields.append("mapi_body_text")
                    if new_html is not None:
                        t.mapi_body_html = _encode_html(new_html, fm["enc"])
                        fields.append("mapi_body_html")
                except Exception as e:  # noqa: BLE001
                    raise ValueError(f"Scrittura note non riuscita: {e}") from e
            else:
                # proprietà MAPI non leggibili: via EWS si scrive un solo formato, il testo semplice
                t.body = Body(new_plain)
                fields.append("body")
                if new_html is not None:
                    warning = "HTML non scritto (proprietà MAPI non leggibili): le note sono solo testo semplice"
        if not fields:
            raise ValueError("Nessun campo da modificare")
        try:
            t.save(update_fields=fields)
        except Exception as e:  # noqa: BLE001
            if not any(f.startswith("mapi_body") for f in fields):
                raise
            # il server non accetta la scrittura diretta delle note: ripiego sul campo EWS "body",
            # nel formato che le note hanno già (testo semplice se c'è, altrimenti HTML)
            log.warning("Scrittura MAPI delle note fallita (%s), ripiego su body EWS", e)
            _, new_plain, new_html = body_change
            fields = [f for f in fields if not f.startswith("mapi_body")] + ["body"]
            t.body = Body(new_plain)
            t.save(update_fields=fields)
            warning = "note scritte via EWS solo in testo semplice (scrittura MAPI rifiutata dal server)"
        shown = sorted({("body" if f.startswith("mapi_body") else f) for f in fields})
        if body_change:
            _, new_plain, new_html = body_change
            notes_now = new_plain if new_plain is not None else html_to_text(new_html or "")
        else:
            notes_now = body_text(t)
        out = {"status": "modificata", "changed": shown, **task_dict(t), "notes": notes_now}
        if warning:
            out["avviso"] = warning
        return out
    return await run(_do)


@write_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                        idempotentHint=True, openWorldHint=False))
async def complete_task(task_id: str) -> dict:
    """Segna un'attività come completata."""
    def _do():
        t = get_item(task_id)
        t.status = "Completed"
        t.percent_complete = 100
        t.save(update_fields=["status", "percent_complete"])
        return {"status": "completata", "subject": t.subject}
    return await run(_do)


@write_tool(annotations=DESTRUCTIVE)
async def delete_task(task_id: str) -> dict:
    """Cancella un'attività (la sposta in Posta eliminata). Chiedi conferma prima."""
    def _do():
        t = get_item(task_id)
        if not isinstance(t, Task):
            raise ValueError("L'elemento indicato non è un'attività")
        t.move_to_trash()
        return {"status": "attività cancellata", "subject": t.subject}
    return await run(_do)


MAX_GET_ATTACH_MB = float(os.environ.get("MAX_GET_ATTACH_MB", "20"))


@mcp.tool(annotations=RO, structured_output=False)
async def get_attachment(message_id: str, attachment_name: str,
                         inner_path: list[str] | None = None, pages: str | None = None,
                         as_images: bool = False, all_files: bool = False,
                         rows: str | None = None, text_only: bool = False,
                         password: str | None = None, raw: bool = False) -> list:
    """Legge un allegato e lo restituisce come testo e immagini.
    - PDF: testo pagina per pagina; le pagine scansionate (senza testo) arrivano come immagine.
      as_images=true manda le pagine come immagini (per grafici, timbri, impaginazione).
    - Word (docx, doc), Excel (xlsx, xls), PowerPoint (pptx, ppt), OpenDocument (odt, ods,
      odp), RTF, testo, csv, html: testo (fogli come righe separate da tab).
    - Email allegate (.eml, Outlook .msg): intestazioni, testo ed elenco degli allegati.
    - Immagini (anche TIFF a più pagine e HEIC): immagine.
    - Archivi (zip, 7z, rar, tar, gz...): elenco dei file. Per archivi ed email allegate,
      inner_path=['cartella/file.pdf'] legge un file o un allegato (per un contenitore dentro
      un altro, un elemento per livello); all_files=true legge tutti i file di un archivio.
    pages: '1-3,7' sceglie pagine (PDF, Word, OpenDocument, TIFF, testo...), diapositive o
    fogli di calcolo (per numero). Per Word e .odt valgono le pagine salvate nel file; se il
    file non le contiene (testo, RTF, email...) le pagine sono pezzi di circa 3000 caratteri.
    rows: righe dei fogli di calcolo, es. '1001-2000' o '1001-' (numeri di riga del foglio;
    l'intestazione viene ripetuta). Excel arriva come righe con celle separate da tab.
    text_only=true: solo testo, niente immagini (meno pesante se bastano le parole).
    password: per PDF o archivi protetti. raw=true: il file originale (risorsa incorporata),
    solo per client che sanno leggerla.
    Massimo 60.000 caratteri e 8 immagini per risposta: la risposta si ferma sempre a una
    pagina, diapositiva o riga completa e l'avviso finale dice esattamente pages (e rows)
    da usare per continuare, senza rileggere niente.

    attachment_name: nome esatto come restituito da read_email.
    """
    def _do():
        a, data = find_attachment(message_id, attachment_name)
        if raw:
            ctype = (a.content_type or "").lower().split(";")[0].strip()
            if not ctype or ctype == "application/octet-stream":
                ctype = mimetypes.guess_type(a.name)[0] or "application/octet-stream"
            uri = "attachment:///" + urllib.parse.quote(a.name)
            return [TextContent(type="text", text=f"{a.name} ({ctype}, {len(data)} byte)"),
                    EmbeddedResource(type="resource", resource=BlobResourceContents(
                        uri=uri, mimeType=ctype, blob=base64.b64encode(data).decode("ascii")))]
        try:
            parts = documents.read_document(a.name, data, inner_path, pages=pages,
                                            as_images=as_images, all_files=all_files,
                                            password=password, rows=rows,
                                            max_images=0 if text_only else None)
        except documents.DocError as e:
            raise ValueError(str(e)) from None
        out: list = []
        for p in parts:
            if p.kind == "image":
                out.append(ImageContent(type="image", data=base64.b64encode(p.data).decode("ascii"),
                                        mimeType=p.mime))
            elif out and isinstance(out[-1], TextContent):
                out[-1] = TextContent(type="text", text=out[-1].text + "\n" + p.text)
            else:
                out.append(TextContent(type="text", text=p.text))
        return out
    return await run(_do)


# ----- contatti

# tipi di telefono: nome semplice -> etichetta EWS (si accettano anche le etichette EWS)
PHONE_TYPES = {
    "mobile": "MobilePhone", "work": "BusinessPhone", "work2": "BusinessPhone2",
    "home": "HomePhone", "home2": "HomePhone2", "work_fax": "BusinessFax", "home_fax": "HomeFax",
    "other_fax": "OtherFax", "other": "OtherTelephone", "company": "CompanyMainPhone",
    "assistant": "AssistantPhone", "car": "CarPhone", "pager": "Pager", "primary": "PrimaryPhone",
    "callback": "Callback", "radio": "RadioPhone", "isdn": "Isdn", "telex": "Telex", "tty": "TtyTddPhone",
}
PHONE_ALIASES = {"cellulare": "mobile", "cell": "mobile", "lavoro": "work", "ufficio": "work",
                 "business": "work", "casa": "home", "fax": "work_fax", "altro": "other",
                 "centralino": "company", "auto": "car"}
ADDRESS_TYPES = {"work": "Business", "home": "Home", "other": "Other"}
ADDRESS_ALIASES = {"lavoro": "work", "ufficio": "work", "business": "work", "casa": "home",
                   "altro": "other"}
_PHONE_NAME = {v: k for k, v in PHONE_TYPES.items()}
_ADDRESS_NAME = {v: k for k, v in ADDRESS_TYPES.items()}
EMAIL_LABELS = ("EmailAddress1", "EmailAddress2", "EmailAddress3")


class ContactPhone(BaseModel):
    """Numero di telefono di un contatto."""
    type: str = Field("mobile", description="mobile, work, work2, home, home2, work_fax, home_fax, "
                      "other, company (centralino), assistant, car, pager... (anche cellulare, "
                      "ufficio, casa, fax, altro)")
    number: str = Field(description="Numero, es. +39 333 1234567; in update_contact \"\" toglie "
                        "il numero di quel tipo")


class ContactAddress(BaseModel):
    """Indirizzo postale di un contatto."""
    type: str = Field("work", description="work, home oppure other (anche ufficio, casa, altro)")
    street: str | None = None
    city: str | None = None
    state: str | None = Field(None, description="Provincia o stato")
    zipcode: str | None = Field(None, description="CAP")
    country: str | None = None


def _phone_label(t: str) -> str:
    k = (t or "mobile").strip()
    if k in _PHONE_NAME:
        return k
    k = PHONE_ALIASES.get(k.lower(), k.lower())
    if k in PHONE_TYPES:
        return PHONE_TYPES[k]
    for label in _PHONE_NAME:
        if label.lower() == k:
            return label
    raise ValueError(f"Tipo di telefono '{t}' sconosciuto (usa: {', '.join(PHONE_TYPES)})")


def _address_label(t: str) -> str:
    k = (t or "work").strip().lower()
    k = ADDRESS_ALIASES.get(k, k)
    if k in ADDRESS_TYPES:
        return ADDRESS_TYPES[k]
    for label in _ADDRESS_NAME:
        if label.lower() == k:
            return label
    raise ValueError(f"Tipo di indirizzo '{t}' sconosciuto (usa: work, home, other)")


def _clean_emails(lst) -> list[str]:
    out, seen = [], set()
    for e in lst or []:
        e = (e or "").strip()
        if not e:
            continue
        if "@" not in e or " " in e:
            raise ValueError(f"Indirizzo email non valido: '{e}'")
        if e.lower() not in seen:
            out.append(e)
            seen.add(e.lower())
    if len(out) > 3:
        raise ValueError("Un contatto può avere al massimo 3 indirizzi email")
    return out


def _email_objs(lst: list[str]):
    from exchangelib.indexed_properties import EmailAddress
    return [EmailAddress(email=e, label=EMAIL_LABELS[i]) for i, e in enumerate(lst)] or None


def contact_emails(c) -> list[str]:
    # niente indirizzi interni del vecchio Exchange (/o=...)
    lst = sorted((e for e in (c.email_addresses or []) if e.email and not e.email.startswith("/")),
                 key=lambda e: e.label or "")
    return [e.email for e in lst]


def contact_phones(c) -> list[dict]:
    return [{"type": _PHONE_NAME.get(p.label, p.label), "number": p.phone_number}
            for p in (c.phone_numbers or []) if p.phone_number]


def _compose_name(given, surname, company=None) -> str | None:
    return " ".join(x for x in (given, surname) if x) or company or None


def _compose_file_as(given, surname, company=None) -> str | None:
    if surname and given:
        return f"{surname}, {given}"
    return surname or given or company or None


def contact_name(c) -> str | None:
    """Nome da mostrare: alcuni contatti (es. sincronizzati dal telefono) hanno solo
    "Salva come" o solo l'azienda, senza nome visualizzato."""
    return (c.display_name or c.file_as or _compose_name(c.given_name, c.surname, c.company_name)
            or c.nickname or None)


def contact_dict(c, full: bool = False) -> dict:
    d = {"ref": ref_for(c.id), "id": c.id, "name": contact_name(c), "emails": contact_emails(c),
         "phones": contact_phones(c), "company": c.company_name, "source": "contatti"}
    if full:
        d.update({
            "given_name": c.given_name, "surname": c.surname, "file_as": c.file_as,
            "nickname": c.nickname, "job_title": c.job_title, "department": c.department,
            "addresses": [{"type": _ADDRESS_NAME.get(a.label, a.label), "street": a.street,
                           "city": a.city, "state": a.state, "zipcode": a.zipcode,
                           "country": a.country}
                          for a in (c.physical_addresses or [])],
            "birthday": iso(c.birthday), "website": c.business_homepage,
            "notes": body_text(c) or None,
        })
    return d


def _digits(s: str | None) -> str:
    return re.sub(r"\D", "", s or "")


def _personal_contacts(fields: tuple = ()) -> list:
    base = ("id", "changekey", "display_name", "given_name", "surname", "file_as", "nickname",
            "email_addresses", "phone_numbers", "company_name")
    return [c for c in account().contacts.all().only(*base, *fields) if isinstance(c, Contact)]


def _duplicates(emails: list[str], name: str | None, skip_id: str | None = None) -> list[str]:
    """Contatti personali con lo stesso nome o uno degli stessi indirizzi."""
    want = {e.lower() for e in emails}
    out = []
    for c in _personal_contacts():
        if c.id == skip_id:
            continue
        same_mail = want & {e.lower() for e in contact_emails(c)}
        same_name = name and (contact_name(c) or "").strip().lower() == name.strip().lower()
        if same_mail or same_name:
            out.append(f"{contact_name(c)} (ref {ref_for(c.id)})")
    return out


def _apply_phones(c, phones: list[ContactPhone] | None, replace: bool) -> bool:
    """Imposta i telefoni: replace=True sostituisce tutto, altrimenti tocca solo i tipi indicati."""
    from exchangelib.indexed_properties import PhoneNumber
    if phones is None:
        return False
    cur = {} if replace else {p.label: p.phone_number for p in (c.phone_numbers or []) if p.phone_number}
    for p in phones:
        label = _phone_label(p.type)
        num = (p.number or "").strip()
        if num:
            cur[label] = num
        else:
            cur.pop(label, None)
    c.phone_numbers = [PhoneNumber(label=k, phone_number=v) for k, v in cur.items()] or None
    return True


def _apply_addresses(c, addresses: list[ContactAddress] | None, replace: bool) -> bool:
    """Indirizzi per tipo; un indirizzo senza nessun campo toglie quello del suo tipo."""
    from exchangelib.indexed_properties import PhysicalAddress
    if addresses is None:
        return False
    cur = {} if replace else {a.label: a for a in (c.physical_addresses or [])}
    for a in addresses:
        label = _address_label(a.type)
        vals = {k: (getattr(a, k) or "").strip() or None
                for k in ("street", "city", "state", "zipcode", "country")}
        if any(vals.values()):
            cur[label] = PhysicalAddress(label=label, **vals)
        else:
            cur.pop(label, None)
    c.physical_addresses = list(cur.values()) or None
    return True


@mcp.tool(annotations=RO)
async def search_contacts(query: str, limit: int = 20) -> list[dict]:
    """Cerca nei contatti personali (nome, cognome, email, azienda, numero di telefono; le parole
    possono essere in qualunque ordine) e nella rubrica
    del server (GAL). I contatti personali hanno un ref da usare con read_contact,
    update_contact e delete_contact. query vuota = elenca i contatti personali."""
    def _do():
        q = query.strip().lower()
        words = q.split()
        qd = _digits(q) if len(_digits(q)) >= 4 else ""
        out, seen = [], set()
        for c in _personal_contacts():
            emails = contact_emails(c)
            hay = " | ".join(x for x in (c.display_name, c.given_name, c.surname, c.file_as,
                                          c.nickname, c.company_name, *emails) if x).lower()
            # ogni parola deve comparire (in qualunque ordine: "mario rossi" trova "Rossi, Mario")
            hit = all(w in hay for w in words) or (
                qd and any(qd in _digits(p.phone_number) for p in (c.phone_numbers or [])))
            if hit:
                out.append(contact_dict(c))
                seen.update(e.lower() for e in emails)
        out.sort(key=lambda x: (x["name"] or "").lower())
        if q:
            try:
                for r in account().protocol.resolve_names([query], return_full_contact_data=False):
                    if isinstance(r, Exception):
                        continue
                    m = r if isinstance(r, Mailbox) else getattr(r, "mailbox", r)
                    if m.email_address and m.email_address.lower() not in seen:
                        out.append({"name": m.name, "emails": [m.email_address],
                                    "source": "rubrica server"})
                        seen.add(m.email_address.lower())
            except Exception as e:  # noqa: BLE001
                log.info("resolve_names non disponibile: %s", e)
        return out[: max(1, min(limit, 200))]
    return await run(_do)


@mcp.tool(annotations=RO)
async def read_contact(contact_id: str) -> dict:
    """Tutti i dati di un contatto personale (ref da search_contacts): nomi, email, telefoni,
    indirizzi, azienda, compleanno, note."""
    def _do():
        c = get_item(contact_id)
        if not isinstance(c, Contact):
            raise ValueError("L'elemento indicato non è un contatto")
        return contact_dict(c, full=True)
    return await run(_do)


@write_tool(annotations=WRITE)
async def create_contact(
    given_name: str | None = None,
    surname: str | None = None,
    display_name: str | None = None,
    company: str | None = None,
    job_title: str | None = None,
    department: str | None = None,
    emails: list[str] | None = None,
    phones: list[ContactPhone] | None = None,
    addresses: list[ContactAddress] | None = None,
    birthday: str | None = None,
    website: str | None = None,
    nickname: str | None = None,
    notes: str | None = None,
) -> dict:
    """Crea un contatto nei contatti personali. Basta un nome (o l'azienda) e almeno un dato.
    display_name: se assente si compone da nome e cognome (o azienda).
    emails: fino a 3 indirizzi. phones: [{type, number}], type mobile, work, home, work_fax,
    other, company... addresses: [{type: work|home|other, street, city, state, zipcode, country}].
    birthday: data ISO, es. 1980-05-17. Se esiste già un contatto con lo stesso nome o email
    lo crea comunque e lo segnala nel campo avviso."""
    def _do():
        mails = _clean_emails(emails)
        given, sur = (given_name or "").strip() or None, (surname or "").strip() or None
        comp = (company or "").strip() or None
        name = (display_name or "").strip() or _compose_name(given, sur, comp) or (mails[0] if mails else None)
        if not name:
            raise ValueError("Serve almeno un nome, un cognome, un'azienda o un indirizzo email")
        c = Contact(
            account=account(), folder=account().contacts,
            given_name=given, surname=sur, display_name=name,
            file_as=_compose_file_as(given, sur, comp) or name,
            company_name=comp, job_title=job_title or None, department=department or None,
            nickname=nickname or None, business_homepage=website or None,
            email_addresses=_email_objs(mails),
            birthday=parse_date(birthday) if birthday else None,
            body=Body(notes) if notes and notes.strip() else None,
        )
        _apply_phones(c, phones, replace=True)
        _apply_addresses(c, addresses, replace=True)
        dup = _duplicates(mails, name)
        c.save()
        out = {"status": "creato", **contact_dict(get_item(c.id), full=True)}
        if dup:
            out["avviso"] = "Esistevano già contatti simili: " + "; ".join(dup)
        return out
    return await run(_do)


@write_tool(annotations=WRITE)
async def update_contact(
    contact_id: str,
    given_name: str | None = None,
    surname: str | None = None,
    display_name: str | None = None,
    company: str | None = None,
    job_title: str | None = None,
    department: str | None = None,
    emails: list[str] | None = None,
    add_emails: list[str] | None = None,
    remove_emails: list[str] | None = None,
    phones: list[ContactPhone] | None = None,
    addresses: list[ContactAddress] | None = None,
    birthday: str | None = None,
    website: str | None = None,
    nickname: str | None = None,
    notes: str | None = None,
) -> dict:
    """Modifica un contatto personale (ref da search_contacts): cambia solo i campi indicati,
    "" svuota un campo. Se cambiano nome o cognome e display_name non è indicato, il nome
    visualizzato si aggiorna (a meno che fosse stato personalizzato).
    emails: sostituisce tutti gli indirizzi (max 3); add_emails / remove_emails ne aggiungono
    o tolgono. phones: [{type, number}] cambia solo i tipi indicati, number "" toglie quel
    numero. addresses: [{type, ...}] sostituisce l'indirizzo di quel tipo; solo type, senza
    altri campi, lo toglie. notes sostituisce tutte le note."""
    def _do():
        c = get_item(contact_id)
        if not isinstance(c, Contact):
            raise ValueError("L'elemento indicato non è un contatto")
        fields: list[str] = []
        old_name = _compose_name(c.given_name, c.surname, c.company_name)
        old_file_as = _compose_file_as(c.given_name, c.surname, c.company_name)

        def setf(attr, value, conv=lambda v: v.strip() or None):
            if value is not None:
                setattr(c, attr, conv(value))
                fields.append(attr)

        setf("given_name", given_name)
        setf("surname", surname)
        setf("company_name", company)
        setf("job_title", job_title)
        setf("department", department)
        setf("nickname", nickname)
        setf("business_homepage", website)
        setf("birthday", birthday, lambda v: parse_date(v) if v.strip() else None)
        setf("body", notes, lambda v: Body(v) if v.strip() else None)
        names_changed = {"given_name", "surname", "company_name"} & set(fields)
        if display_name is not None:
            if not display_name.strip():
                raise ValueError("display_name non può essere vuoto")
            setf("display_name", display_name)
        elif names_changed and (not c.display_name or c.display_name == old_name):
            new = _compose_name(c.given_name, c.surname, c.company_name)
            if new:
                c.display_name = new
                fields.append("display_name")
        if names_changed and (not c.file_as or c.file_as == old_file_as):
            new = _compose_file_as(c.given_name, c.surname, c.company_name) or c.display_name
            if new and new != c.file_as:
                c.file_as = new
                fields.append("file_as")

        if emails is not None or add_emails or remove_emails:
            lst = list(emails) if emails is not None else contact_emails(c)
            drop = {e.strip().lower() for e in (remove_emails or [])}
            missing = drop - {e.lower() for e in lst}
            if missing:
                raise ValueError("Indirizzi da togliere non presenti nel contatto: "
                                 + ", ".join(sorted(missing)))
            lst = _clean_emails([e for e in lst if e.strip().lower() not in drop] + list(add_emails or []))
            c.email_addresses = _email_objs(lst)
            fields.append("email_addresses")
        if _apply_phones(c, phones, replace=False):
            fields.append("phone_numbers")
        if _apply_addresses(c, addresses, replace=False):
            fields.append("physical_addresses")
        if not fields:
            return {"status": "niente da modificare"}
        c.save(update_fields=fields)
        return {"status": "modificato", **contact_dict(get_item(c.id), full=True)}
    return await run(_do)


@write_tool(annotations=DESTRUCTIVE)
async def delete_contact(contact_id: str) -> dict:
    """Cancella un contatto personale (lo sposta in Posta eliminata). Chiedi conferma prima."""
    def _do():
        c = get_item(contact_id)
        if not isinstance(c, Contact):
            raise ValueError("L'elemento indicato non è un contatto")
        c.move_to_trash()
        return {"status": "contatto cancellato", "name": contact_name(c)}
    return await run(_do)


# ---------------------------------------------------------------- avvio

class SecretRouter:
    """Middleware ASGI: accetta solo /<segreto>/mcp (e /<segreto>/upload per caricare
    file), sceglie la casella in base al segreto e passa la richiesta a FastMCP come /mcp.
    Tutto il resto: 404."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        if path == "/health":
            return await self.app(scope, receive, send)
        parts = path.strip("/").split("/")
        if len(parts) == 2 and parts[0] == "u":
            link = use_upload_link(parts[1]) if scope.get("method") == "POST" else None
            if link is None:
                return await PlainTextResponse("Not Found", status_code=404)(scope, receive, send)
            mb, level, label, name, _ = link
            return await handle_upload(scope, receive, send, mb, level, label, default_name=name)
        if (len(parts) == 1 or (len(parts) == 2 and parts[1] in ("mcp", "upload"))) and parts[0] in MAILBOXES:
            is_upload = len(parts) == 2 and parts[1] == "upload"
            if not is_upload:
                scope = dict(scope, path="/mcp", raw_path=b"/mcp")
            sec = parts[0]
            level = ACCESS.get(sec, "full")
            hdr = dict(scope.get("headers") or []).get(b"x-mcp-access", b"")
            claimed = hdr.decode("latin-1").strip().lower() or "full"
            if claimed != level:
                log.warning("client %s: dichiarato %r ma il segreto e' %r, rifiutato",
                            LABEL.get(sec, "mcp_mailboxes"), claimed, level)
                return await PlainTextResponse("Forbidden", status_code=403)(scope, receive, send)
            if is_upload:
                return await handle_upload(scope, receive, send, MAILBOXES[sec], level,
                                           LABEL.get(sec, "mcp_mailboxes"))
            token = CURRENT.set(MAILBOXES[sec])
            atoken = CURRENT_ACCESS.set(level)
            ltoken = CURRENT_LABEL.set(LABEL.get(sec, "mcp_mailboxes"))
            try:
                return await self.app(scope, receive, send)
            finally:
                CURRENT_LABEL.reset(ltoken)
                CURRENT_ACCESS.reset(atoken)
                CURRENT.reset(token)
        await PlainTextResponse("Not Found", status_code=404)(scope, receive, send)


if __name__ == "__main__":
    import uvicorn

    log.info("grommunio-mcp in ascolto sulla porta %s (invio come: %s)",
             MCP_PORT, ", ".join(SEND_AS) or "-")
    for sec, mb in MAILBOXES.items():
        log.info("client %s: casella %s, accesso %s",
                 LABEL.get(sec, "mcp_mailboxes"), mb, ACCESS.get(sec, "full"))
    # access_log spento: l'URL contiene il segreto e non deve finire nei log
    uvicorn.run(SecretRouter(mcp.streamable_http_app()), host="0.0.0.0", port=MCP_PORT,
                log_level=os.environ.get("LOG_LEVEL", "INFO").lower(), access_log=False,
                proxy_headers=True, forwarded_allow_ips="*")
