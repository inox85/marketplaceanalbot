import sys
import os
import time
import re
import json
import heapq
import shutil
import base64
import argparse
import threading
import html
import unicodedata
import configparser
from difflib import SequenceMatcher
from pathlib import Path
import psutil

import requests

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
import random

print("Configuro encoding...")
if sys.platform == "win32":
    os.system("chcp 65001 > nul")
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")


class _TeeStream:
    """
    Duplica ogni scrittura su più stream (console + file di log), con un
    timestamp a inizio riga. Serve perché se il programma crasha mentre
    gira da start.bat o headless via SSH, la finestra/sessione si chiude
    subito e il traceback (stampato su stderr) andrebbe perso per sempre
    senza una copia persistente su disco.
    """
    def __init__(self, *streams):
        self._streams = streams
        self._at_line_start = True

    def write(self, data):
        for chunk in data.splitlines(keepends=True):
            if self._at_line_start and chunk.strip("\n"):
                timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
                for s in self._streams:
                    s.write(f"[{timestamp}] ")
            for s in self._streams:
                s.write(chunk)
            self._at_line_start = chunk.endswith("\n")

    def flush(self):
        for s in self._streams:
            s.flush()

    def isatty(self):
        return False


LOG_FILE = Path.cwd() / "bot.log"
_log_file_handle = open(LOG_FILE, "a", encoding="utf-8")
sys.stdout = _TeeStream(sys.stdout, _log_file_handle)
sys.stderr = _TeeStream(sys.stderr, _log_file_handle)

# ============================================================
# CONFIGURAZIONE
# ============================================================

def load_telegram_token():
    """
    Il token va in secrets.ini (gitignored), non nel sorgente: un token
    committato in un repo pubblico viene individuato e dirottato da bot
    automatici nel giro di minuti (è già successo con il token precedente).
    """
    config = configparser.ConfigParser()
    if not config.read("secrets.ini", encoding="utf-8"):
        sys.exit(
            "secrets.ini non trovato. Copia secrets.ini.example in secrets.ini "
            "e inserisci il bot_token del tuo bot Telegram."
        )

    token = config.get("telegram", "bot_token", fallback="").strip().strip("\"'")
    if not token or "INSERISCI_QUI" in token:
        sys.exit("Imposta un bot_token valido in secrets.ini prima di avviare il bot.")

    return token


TELEGRAM_BOT_TOKEN = load_telegram_token()


def load_admin_chat_ids():
    """
    Chat a cui mandare gli avvisi di servizio (blocco Facebook, login
    scaduto). Opzionale: [telegram] admin_chat_ids = 123,456 in secrets.ini.
    Se assente, gli avvisi vanno a tutte le chat iscritte.
    """
    config = configparser.ConfigParser()
    config.read("secrets.ini", encoding="utf-8")
    raw = config.get("telegram", "admin_chat_ids", fallback="")
    return [c.strip() for c in raw.split(",") if c.strip()]


ADMIN_CHAT_IDS = load_admin_chat_ids()

KEYWORDS = []  # parole chiave di default assegnate a chi si iscrive con /subscribe
BAD_KEYWORDS = []  # parole che sopprimono l'alert, condivise da tutte le chat

GROUPS = {}

with open('groups.json', encoding="utf-8") as f:
    ALL_GROUPS = json.load(f)

# Il campo "attivo" è opzionale (assente = attivo di default), così i
# gruppi esistenti in groups.json restano validi senza modifiche: basta
# aggiungere "attivo": false per disattivarne uno senza doverlo rimuovere.
GROUPS = [g for g in ALL_GROUPS if g.get("attivo", True)]


GROUP_CHECK_RETRIES = 3  # tentativi per il controllo di un singolo gruppo prima di rinunciare
GROUP_CHECK_RETRY_DELAY = 3  # secondi di pausa tra un tentativo e il successivo

TOP_POST_TEXT_TIMEOUT = 5  # secondi massimi di attesa che il testo del post compaia dopo il caricamento
TOP_POST_TEXT_POLL_INTERVAL = 0.5  # secondi tra un tentativo di lettura del testo e il successivo

# Intervallo tra due controlli dello stesso gruppo: si restringe verso il
# minimo quando il gruppo produce post nuovi (per essere tempestivi nella
# prenotazione) e si allarga verso il massimo quando resta silenzioso, per
# non sprecare cicli su gruppi poco attivi e concentrarsi su quelli attivi.
GROUP_CHECK_MIN_INTERVAL = 3        # secondi minimi anche per un gruppo molto attivo
GROUP_CHECK_MAX_INTERVAL = 90       # secondi massimi per un gruppo silenzioso
GROUP_CHECK_DEFAULT_INTERVAL = 15   # intervallo di partenza, prima di sapere quanto è attivo
GROUP_CHECK_SPEEDUP_FACTOR = 2      # riduzione dell'intervallo dopo un post nuovo
GROUP_CHECK_SLOWDOWN_FACTOR = 1.3   # aumento dell'intervallo se non trova nulla di nuovo

# Protegge la coda di priorità (schedule/intervals) da accessi concorrenti
# quando ci sono più worker; protegge inoltre chats/alerted_posts (e i
# relativi salvataggi su disco) dato che più worker possono processare un
# match quasi contemporaneamente.
SCHEDULE_LOCK = threading.Lock()
STATE_LOCK = threading.Lock()

POST_SELECTOR = 'div[aria-posinset="1"]'

# Modalità --source graphql: i post vengono letti dalle risposte JSON che
# Facebook invia al browser (endpoint /api/graphql/ e blob JSON incorporati
# nell'HTML) invece che dal testo renderizzato nel DOM.
GRAPHQL_URL_HINT = "/api/graphql"
GRAPHQL_WAIT_TIMEOUT = 10        # secondi massimi di attesa delle risposte dopo il caricamento
GRAPHQL_POLL_INTERVAL = 1        # secondi tra una lettura del log di rete e la successiva
GRAPHQL_MAX_POST_AGE = 2 * 3600  # post più vecchi (se la data è nota) vengono segnati come visti senza alert
GRAPHQL_BODY_RETRIES = 5         # letture fallite del corpo di una risposta prima di scartarla

# Modalità --tabs: una scheda per gruppo, tutte ricaricate insieme ad ogni giro.
TABS_DEFAULT_INTERVAL = 30       # secondi tra l'inizio di due giri di ricarica
TABS_MIN_GAP = 5                 # pausa minima tra la fine di un giro e l'inizio del successivo
TABS_LOAD_TIMEOUT = 20           # secondi massimi di attesa del caricamento di una scheda
TABS_NAV_JITTER = (0.3, 1.0)     # pausa casuale tra l'avvio della navigazione di due schede

CHROME_PROFILE = Path.cwd() / "chrome_profile"

ALERTED_POSTS_FILE = Path.cwd() / "alerted_posts.json"
CHATS_FILE = Path.cwd() / "chats.json"

LAST_UPDATE_ID = None  # avanza ad ogni comando Telegram letto, per non rileggerlo


# ============================================================
# PERSISTENZA DEI POST GIA' SEGNALATI
# ============================================================

def chiudi_chrome():
    for proc in psutil.process_iter(['pid', 'name']):
        try:
            nome = proc.info['name'].lower()
            if 'chrome' in nome:
                proc.kill()
                print(f"Terminato: {nome} (PID {proc.info['pid']})")
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass



ALERTED_RETENTION_DAYS = 60  # oltre questa età un post segnalato viene dimenticato
TEXT_SIMILARITY_THRESHOLD = 0.85  # sopra questa somiglianza due testi sono "lo stesso annuncio"


def _legacy_record(entry):
    """
    Converte una voce del vecchio formato ("<chat>|<gruppo> | <autore con
    tempo relativo> | <descrizione>") in un record strutturato, così i post
    già segnalati in passato restano riconosciuti anche col nuovo confronto.
    """
    chat_id, _, rest = entry.partition("|")
    parts = rest.split(" | ")
    group = parts[0] if parts else ""
    if len(parts) >= 3:
        meta = parse_header_meta(parts[1])
        description = " | ".join(parts[2:])
    else:
        meta = parse_header_meta("")
        description = " | ".join(parts[1:])
    post = build_post(group, "", meta, description)
    return make_alert_record(chat_id, post, ts=time.time())


def make_alert_record(chat_id, post, ts=None):
    return {
        "chat_id": str(chat_id),
        "group": post["group_name"],
        "author": post["author"],
        "published": post["published"],
        "url": post["url"],
        "text": post["norm_text"][:600],
        "ts": ts or time.time(),
    }


def load_alerted_posts():
    """Carica da disco i post già segnalati (convertendo il vecchio formato)."""
    records = []
    if ALERTED_POSTS_FILE.exists():
        try:
            with open(ALERTED_POSTS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            migrated = 0
            for entry in data:
                if isinstance(entry, str):
                    records.append(_legacy_record(entry))
                    migrated += 1
                else:
                    records.append(entry)
            if migrated:
                print(f"Convertiti {migrated} post segnalati dal vecchio formato.")
        except Exception as e:
            print("Impossibile leggere", ALERTED_POSTS_FILE, "->", e)

    cutoff = time.time() - ALERTED_RETENTION_DAYS * 86400
    return [r for r in records if r.get("ts", 0) >= cutoff]


def save_alerted_posts(alerted_posts):
    """Salva su disco l'elenco aggiornato dei post già segnalati."""
    try:
        tmp = ALERTED_POSTS_FILE.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(alerted_posts, f, ensure_ascii=False, indent=1)
        os.replace(tmp, ALERTED_POSTS_FILE)
    except Exception as e:
        print("Impossibile salvare", ALERTED_POSTS_FILE, "->", e)


def texts_match(a, b):
    if not a or not b:
        return False
    if a == b:
        return True
    short, long_ = sorted((a, b), key=len)
    # testo troncato ("Altro...") vs espanso, o post modificato aggiungendo
    # una riga ("Assegnato", "Zona coop..."): uno contiene l'altro
    if len(short) >= 30 and short in long_:
        return True
    matcher = SequenceMatcher(None, a, b, autojunk=False)
    return (matcher.real_quick_ratio() >= TEXT_SIMILARITY_THRESHOLD
            and matcher.quick_ratio() >= TEXT_SIMILARITY_THRESHOLD
            and matcher.ratio() >= TEXT_SIMILARITY_THRESHOLD)


def is_duplicate(record, previous):
    """
    Due segnalazioni sono lo stesso annuncio se coincide il link del post,
    oppure stesso autore + stessa data di pubblicazione, oppure stesso
    autore + testo molto simile (anche in un gruppo diverso: chi pubblica
    lo stesso oggetto in più gruppi genera un solo avviso). Senza autore,
    serve lo stesso gruppo e un testo molto simile.
    """
    if record["url"] and record["url"] == previous.get("url"):
        return True

    author = record["author"].lower()
    same_author = bool(author) and author == (previous.get("author") or "").lower()

    if same_author and record["published"] and record["published"] == previous.get("published"):
        return True
    if same_author or (not author and record["group"] == previous.get("group")):
        return texts_match(record["text"], previous.get("text", ""))
    return False


def find_previous_alert(record, alerted_posts):
    for previous in alerted_posts:
        if previous.get("chat_id") == record["chat_id"] and is_duplicate(record, previous):
            return previous
    return None


# ============================================================
# GESTIONE CHAT ISCRITTE E LORO PAROLE CHIAVE
# ============================================================

def load_chats():
    """Carica da disco le chat iscritte, ciascuna con le proprie parole chiave."""
    if CHATS_FILE.exists():
        try:
            with open(CHATS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print("Impossibile leggere", CHATS_FILE, "->", e)
    return {}


def save_chats(chats):
    """Salva su disco le chat iscritte e le loro parole chiave."""
    try:
        with open(CHATS_FILE, "w", encoding="utf-8") as f:
            json.dump(chats, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print("Impossibile salvare", CHATS_FILE, "->", e)


# ============================================================
# GESTIONE URL GRUPPI
# ============================================================

def build_group_url(base_url):
    if "sorting_setting=" in base_url:
        return base_url
    separator = "&" if "?" in base_url else "?"
    return f"{base_url}{separator}sorting_setting=CHRONOLOGICAL&locale=it_IT"


# ============================================================
# FUNZIONI DI SUPPORTO PER LA PULIZIA DEL TESTO
# ============================================================

def clean_facebook_text(text):
    """
    Facebook inserisce nel testo caratteri Unicode "invisibili"
    (segni diacritici combinanti, caratteri di formattazione tipo
    zero-width joiner, marcatori direzionali RTL/LTR) per rendere
    il testo illeggibile/confuso per gli scraper automatici.
    Qui li rimuoviamo, lasciando solo i caratteri "veri".
    """
    cleaned_chars = []
    for ch in text:
        category = unicodedata.category(ch)
        if category in ("Mn", "Me", "Cf"):
            continue
        cleaned_chars.append(ch)

    text = "".join(cleaned_chars)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


# ------------------------------------------------------------
# Etichette dell'interfaccia che possono comparire come segmento a
# sé stante tra due "·" (es. il pulsante "Segui" accanto al nome di
# autori che non segui ancora). Non fanno parte né del nome né del
# contenuto del post, quindi vanno scartate.
# ------------------------------------------------------------
UI_LABEL_SEGMENTS = {"segui", "messaggio", "iscriviti", "segui già"}

# ------------------------------------------------------------
# Anteprima di un commento "attaccata" al testo del post, senza un
# marcatore testuale tipo "Visualizza altri commenti" davanti: lo
# schema è "<contatori numerici> <Nome Cognome> · <tempo relativo>
# <testo commento> Rispondi", ripetuto per ogni commento mostrato.
# Il tempo relativo (minuti/ore) cambia ad ogni controllo anche se il
# post e il commento sono identici, quindi tutto ciò che segue questo
# schema va scartato dalla descrizione.
# ------------------------------------------------------------
COMMENT_PREVIEW_RE = re.compile(
    r"\d+(?:\s+\d+)?\s+(?:[A-ZÀÈÉÌÒÙ][\w'\-.]*\s+){1,4}"
    r"·\s*\d+\s*(?:min(?:uti?)?|h|ore?|g|giorni|sett(?:imane)?|mese|mesi|anno|anni)\b"
)


def looks_like_noise_segment(segment):
    """
    Un segmento di testo compreso tra due '·' viene considerato
    "rumore" (intestazione da scartare) se:
    - è vuoto, oppure
    - coincide (ignorando maiuscole/spazi) con un'etichetta nota
      dell'interfaccia (es. "Segui"), oppure
    - contiene una lunga sequenza (6+) di "parole" da un solo
      carattere, il pattern con cui Facebook mescola nome/orario per
      confondere gli scraper.

    Un segmento che NON soddisfa nessuna di queste condizioni è
    considerato contenuto vero del post (anche se il post stesso usa
    "·" come separatore interno tra due frasi: in quel caso il
    segmento successivo sarà testo normale, non rumore, e la funzione
    smette di scartare).
    """
    stripped = segment.strip()
    if not stripped:
        return True
    if stripped.lower() in UI_LABEL_SEGMENTS:
        return True
    if re.search(r"(?:\b\S\b\s+){6,}", segment):
        return True
    return False


def split_header_and_body(text):
    """
    Divide il testo in (header, body). L'intestazione può essere
    composta da PIÙ segmenti separati da "·" (nome autore, pulsante
    "Segui", orario mescolato carattere per carattere...): consumiamo
    come header tutti i segmenti iniziali che "sembrano rumore"
    (etichette note o lunghe sequenze di caratteri isolati). Il primo
    segmento che non sembra rumore, e tutto ciò che segue (compresi
    eventuali altri "·" che l'autore ha scritto di suo pugno nel
    testo), è il contenuto vero del post.
    """
    if "·" not in text:
        return "", text

    segments = text.split("·")

    header_segments = [segments[0]]
    body_start_index = 1

    for i in range(1, len(segments)):
        if looks_like_noise_segment(segments[i]):
            header_segments.append(segments[i])
            body_start_index = i + 1
        else:
            break

    header = "·".join(header_segments)
    body = "·".join(segments[body_start_index:])

    return header, body


def extract_author(header):
    """
    L'header contiene tipicamente "<Nome Autore reale> <rumore
    mescolato carattere per carattere>", eventualmente con "·" ed
    etichette come "Segui" residue (quando split_header_and_body ha
    dovuto consumare più di un segmento). Isoliamo il nome:
    1) tagliamo alla prima lunga sequenza di token da un carattere;
    2) ripuliamo eventuali "·" residui ed etichette note ("Segui",
       "Messaggio", "Iscriviti") rimaste attaccate al nome.
    """
    match = re.search(r"(?:\b\S\b\s+){6,}", header)
    if match:
        header = header[:match.start()]

    header = header.replace("·", " ")
    header = re.sub(r"\b(Segui|Messaggio|Iscriviti)\b", " ", header, flags=re.IGNORECASE)
    header = re.sub(r"\s+", " ", header)
    return header.strip()


# ------------------------------------------------------------
# Metadati nell'intestazione. Oggi Facebook non mescola più l'orario
# carattere per carattere: l'header arriva come testo leggibile, tipo
#   "Maria Pepe 2 minuti fa Venerdì 6 novembre 2026 alle ore 09:06"
#   "Pannee Siriwong si trova a Caldine . circa un'ora fa"
#   "Giuseppe Gubinelli Amministratore 3 ore fa"
# Il tempo RELATIVO ("2 minuti fa") cambia ad ogni controllo: se resta
# attaccato al nome, l'ID del post cambia ogni minuto e lo stesso
# annuncio viene notificato più volte. La data ASSOLUTA invece è stabile
# ed è un ottimo identificatore del post.
# ------------------------------------------------------------
_WEEKDAYS = r"(?:lunedì|martedì|mercoledì|giovedì|venerdì|sabato|domenica)"
_MONTHS = (r"(?:gennaio|febbraio|marzo|aprile|maggio|giugno|luglio|agosto|"
           r"settembre|ottobre|novembre|dicembre)")

ABS_DATE_RE = re.compile(
    rf"{_WEEKDAYS}\s+\d{{1,2}}\s+{_MONTHS}\s+\d{{4}}(?:\s+alle\s+ore\s+\d{{1,2}}:\d{{2}})?",
    re.IGNORECASE,
)
REL_TIME_RE = re.compile(
    r"(?:circa\s+)?(?:\d+|un|una|un')\s*"
    r"(?:secondi?|minut[oi]|or[ae]|giorn[oi]|settiman[ae]|mes[ei]|ann[oi])\s+fa\b"
    r"|\b(?:adesso|proprio ora|ieri(?:\s+alle\s+ore\s+\d{1,2}:\d{2})?)\b"
    rf"|\b\d{{1,2}}\s+{_MONTHS}(?:\s+\d{{4}})?(?:\s+alle\s+ore\s+\d{{1,2}}:\d{{2}})?"
    r"|\b\d+\s*(?:min|h|g|sett)\b",
    re.IGNORECASE,
)
LOCATION_RE = re.compile(r"\s+si trova (?:a|in|presso)\s+(.+?)\s*\.?\s*$", re.IGNORECASE)
AUTHOR_BADGES_RE = re.compile(
    r"\s+(?:Amministratore|Amministratrice|Moderatore|Moderatrice|"
    r"Esperto del gruppo|Esperta del gruppo|Fan più attivo|Collaboratore|"
    r"Nuovo membro|Membro principiante)\b.*$",
    re.IGNORECASE,
)


def parse_header_meta(raw_author):
    """
    Separa dall'intestazione grezza: nome autore, luogo ("si trova a"),
    tempo relativo ("2 ore fa", solo per mostrarlo nella notifica) e data
    assoluta di pubblicazione (stabile, usata per riconoscere il post).
    """
    published = ""
    abs_match = ABS_DATE_RE.search(raw_author)
    if abs_match:
        published = re.sub(r"\s+", " ", abs_match.group(0)).strip()

    rel_match = REL_TIME_RE.search(raw_author)
    rel_time = rel_match.group(0).strip() if rel_match else ""

    cut = min([m.start() for m in (abs_match, rel_match) if m] or [len(raw_author)])

    name = raw_author[:cut].strip(" .·")

    location = ""
    loc_match = LOCATION_RE.search(name)
    if loc_match:
        location = loc_match.group(1).strip(" .")
        name = name[:loc_match.start()]

    name = AUTHOR_BADGES_RE.sub("", name).strip(" .·")
    return {"author": name, "location": location, "rel_time": rel_time, "published": published}


# ------------------------------------------------------------
# Rumore nel testo del post che non scrive l'autore: descrizioni
# automatiche delle foto (che cambiano tra un controllo e l'altro, da
# "Nessuna descrizione..." a "Potrebbe essere un'immagine..." appena
# Facebook le calcola), etichette dell'interfaccia, contatori foto.
# ------------------------------------------------------------
ALT_TEXT_RE = re.compile(
    r"(?:Potrebbe essere )?un'immagine raffigurante\s+([^.]*?)\s*(?:\.|(?=\s\d+\s*€)|(?=\s*Post condiviso)|$)"
    r"|Potrebbe essere un'immagine\s*\.?"
    r"|Nessuna descrizione della foto disponibile\.*",
    re.IGNORECASE,
)
DISPLAY_NOISE_RE = re.compile(
    r"\bPost condiviso\b|\bAltro\s*(?:\.\.\.|…)|(?<!\S)\+\d+(?!\S)|\bMessaggio\s*$",
    re.IGNORECASE,
)


def split_text_and_photos(description):
    """Ritorna (testo leggibile senza rumore, lista descrizioni foto)."""
    photos = []
    for m in ALT_TEXT_RE.finditer(description):
        if m.group(1):
            for p in re.split(r",\s*|\s+e\s+", m.group(1).replace("_", " ")):
                p = p.strip(" ,.")
                if p and p.lower() != "testo" and p not in photos:
                    photos.append(p)
    text = ALT_TEXT_RE.sub(" ", description)
    text = DISPLAY_NOISE_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    return text, photos


def normalize_for_compare(text):
    text = text.lower().replace("_", " ")
    text = re.sub(r"[^\w€]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def clean_description(body):
    """
    Ripulisce il contenuto vero del post (il "body") rimuovendo:
    - il footer con i pulsanti di interazione (Mi piace/Commenta/
      Condividi) e il placeholder del box commenti;
    - l'ANTEPRIMA di un commento ("Visualizza altri commenti", nome
      di chi ha commentato, "· X min ·", testo del commento,
      "Rispondi"): il tempo trascorso cambia ad ogni controllo anche
      se il post e il commento sono gli stessi, quindi va tagliato;
    - un eventuale gruppo di contatori numerici isolati rimasto in
      fondo (reazioni/commenti), che cambia nel tempo pur restando lo
      stesso post.
    """
    footer_markers = [
        "Mi piace",
        "Commenta come",
        "Condividi",
        "Visualizza altri commenti",
        "Vedi altri commenti",
        "Mostra altri commenti",
        "Visualizza commenti precedenti",
        "Rispondi come",
        "Scrivi un commento",
        "Scrivi una risposta",
    ]
    cut_positions = [body.find(m) for m in footer_markers if body.find(m) != -1]

    comment_match = COMMENT_PREVIEW_RE.search(body)
    if comment_match:
        cut_positions.append(comment_match.start())

    if cut_positions:
        body = body[:min(cut_positions)]

    body = re.sub(r"(?:\s*\d+)+\s*$", "", body)
    body = body.strip()

    return body if body else None


def find_keywords(text, keywords):
    """Restituisce tutte le parole chiave trovate nel testo (case-insensitive)."""
    text_lower = text.lower()
    return [k for k in keywords if k and k.lower() in text_lower]

def contains_bad_keyword(text):
    """Restituisce la parola chiave trovata (case-insensitive), oppure None."""
    text_lower = text.lower()
    for keyword in BAD_KEYWORDS:
        if keyword.lower() in text_lower:
            return keyword
    return None

def extract_post_url(container):
    hrefs = []
    try:
        links = container.find_elements(By.TAG_NAME, "a")
    except Exception:
        links = []

    for link in links:
        try:
            href = link.get_attribute("href")
        except Exception:
            href = None
        if href and href not in hrefs:
            hrefs.append(href)

    for href in hrefs:
        match = re.search(r'(https://www\.facebook\.com/groups/\d+/posts/\d+)', href)
        if match:
            return match.group(1), hrefs
        match = re.search(r'(https://www\.facebook\.com/groups/\d+/permalink/\d+)', href)
        if match:
            return match.group(1), hrefs
        match = re.search(r'[?&]story_fbid=(\d+)', href)
        if match:
            group_match = re.search(r'/groups/(\d+)', href)
            group_id = group_match.group(1) if group_match else None
            if group_id:
                return f"https://www.facebook.com/groups/{group_id}/posts/{match.group(1)}", hrefs
            return href, hrefs

    return None, hrefs


def get_top_post(driver, group_name, group_url):
    try:
        container = driver.find_element(By.CSS_SELECTOR, POST_SELECTOR)
    except Exception:
        print(f"  [{group_name}] Nessun post con aria-posinset=1 trovato in questo giro.")
        return None

    # Il testo può comparire con un attimo di ritardo rispetto alla presenza
    # dell'elemento nel DOM (il post è già inserito, ma il contenuto testuale
    # non ha ancora finito di renderizzare): riprova per qualche secondo
    # prima di concludere che il post è genuinamente senza testo.
    raw_text = ""
    deadline = time.time() + TOP_POST_TEXT_TIMEOUT
    while time.time() < deadline:
        try:
            raw_text = container.text.strip()
        except Exception:
            raw_text = ""
        if raw_text:
            break
        time.sleep(TOP_POST_TEXT_POLL_INTERVAL)

    if not raw_text:
        print(f"  [{group_name}] Post trovato ma senza testo dopo {TOP_POST_TEXT_TIMEOUT}s di attesa (probabile immagine/video senza didascalia).")
        return None

    text = clean_facebook_text(raw_text)

    header, body = split_header_and_body(text)
    meta = parse_header_meta(extract_author(header))

    description = clean_description(body)
    if description is None:
        description = body.strip() or text

    post_url, hrefs = extract_post_url(container)

    return build_post(group_name, group_url, meta, description, post_url, hrefs)


def build_post(group_name, group_url, meta, description, post_url=None, hrefs=()):
    display_text, photos = split_text_and_photos(description)
    norm_text = normalize_for_compare(display_text) or normalize_for_compare(description)

    # ID usato solo per capire se il post in cima è cambiato dall'ultimo
    # controllo: niente tempi relativi, contatori o descrizioni foto, che
    # cambiano anche quando il post è lo stesso.
    post_id = " | ".join(
        p for p in (group_name, meta["author"], meta["published"], norm_text[:300]) if p
    )

    return {
        "id": post_id,
        "author": meta["author"],
        "location": meta["location"],
        "rel_time": meta["rel_time"],
        "published": meta["published"],
        "text": description,          # testo completo, usato per le keyword
        "display_text": display_text,  # testo pulito, mostrato nella notifica
        "photos": photos,
        "norm_text": norm_text,
        "url": post_url,
        "hrefs": list(hrefs),
        "group_name": group_name,
        "group_url": group_url,
    }


# ============================================================
# MODALITA' GRAPHQL (--source graphql)
# ============================================================
# Invece di leggere il testo del post dal DOM (e ripulirlo da rumore e
# caratteri mescolati), leggiamo i JSON che Facebook invia al browser:
# le risposte di /api/graphql/ (lette via CDP dal log di rete) e i blob
# JSON incorporati nell'HTML della pagina. Da lì si ottengono ID reale,
# testo pulito, autore e data di creazione. Il formato è interno a
# Facebook e non documentato: l'estrazione in _collect_posts() è
# euristica. Se non trova post, usare --graphql-dump per salvare i JSON
# grezzi e adattare la funzione a quello che arriva davvero.

GROUP_POST_URL_RE = re.compile(r'https://(?:www\.)?facebook\.com/groups/[^/\s"]+/(?:posts|permalink)/\d+')
POST_ID_FROM_URL_RE = re.compile(r'/(?:posts|permalink)/(\d+)')
EMBEDDED_JSON_RE = re.compile(r'<script type="application/json"[^>]*>(.*?)</script>', re.DOTALL)


def parse_json_payloads(body):
    """Un body può essere un solo JSON, avere il prefisso 'for (;;);' o contenere un JSON per riga."""
    body = body.strip()
    if body.startswith("for (;;);"):
        body = body[len("for (;;);"):]
    try:
        return [json.loads(body)]
    except ValueError:
        pass
    payloads = []
    for line in body.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            payloads.append(json.loads(line))
        except ValueError:
            continue
    return payloads


def dump_graphql_body(dump_dir, group_name, kind, body):
    """Salva un body grezzo su disco (solo con --graphql-dump), per ispezionarlo a mano."""
    if not dump_dir:
        return
    try:
        dump_dir.mkdir(parents=True, exist_ok=True)
        slug = re.sub(r"\W+", "_", group_name)[:40]
        path = dump_dir / f"{time.strftime('%Y%m%d_%H%M%S')}_{slug}_{kind}_{time.time_ns()}.json"
        path.write_text(body, encoding="utf-8")
    except Exception as e:
        print("Impossibile salvare il dump GraphQL:", e)


def drain_network_log(driver):
    """Svuota il log di rete accumulato (es. durante la pagina precedente)."""
    try:
        driver.get_log("performance")
    except Exception:
        pass


def read_graphql_bodies(driver, pending, max_tries=GRAPHQL_BODY_RETRIES):
    """
    Legge dal log di rete le nuove risposte /api/graphql/ e ne recupera il
    corpo via CDP. `pending` è un dict {requestId: tentativi falliti}: se un
    corpo non è ancora disponibile (risposta in corso) resta lì e viene
    ritentato alla lettura successiva, fino a `max_tries` tentativi
    (None = mai scartato: serve in modalità --tabs, dove una richiesta può
    appartenere a un'altra scheda e va ritentata quando la si visita).
    """
    try:
        entries = driver.get_log("performance")
    except Exception as e:
        print(f"  Impossibile leggere il log di rete (la modalità graphql richiede il logging 'performance'): {e}")
        entries = []

    for entry in entries:
        try:
            message = json.loads(entry["message"])["message"]
        except (ValueError, KeyError, TypeError):
            continue
        if message.get("method") != "Network.responseReceived":
            continue
        params = message.get("params", {})
        request_id = params.get("requestId")
        if request_id and GRAPHQL_URL_HINT in params.get("response", {}).get("url", ""):
            pending.setdefault(request_id, 0)

    bodies = []
    for request_id in list(pending):
        try:
            result = driver.execute_cdp_cmd("Network.getResponseBody", {"requestId": request_id})
        except Exception:
            pending[request_id] += 1
            if max_tries is not None and pending[request_id] >= max_tries:
                del pending[request_id]
            continue
        del pending[request_id]
        body = result.get("body") or ""
        if result.get("base64Encoded"):
            try:
                body = base64.b64decode(body).decode("utf-8", "replace")
            except Exception:
                continue
        bodies.append(body)
    return bodies


def read_embedded_payloads(driver, group_name, dump_dir):
    """JSON incorporati nell'HTML: spesso contengono già i primi post del feed."""
    payloads = []
    try:
        html = driver.page_source
    except Exception:
        return payloads
    for match in EMBEDDED_JSON_RE.finditer(html):
        chunk = match.group(1)
        if '"message"' not in chunk:
            continue
        try:
            payloads.append(json.loads(chunk))
        except ValueError:
            continue
        dump_graphql_body(dump_dir, group_name, "embedded", chunk)
    return payloads


def _collect_posts(node, ctx, out):
    """
    Scende ricorsivamente nel JSON portandosi dietro il "contesto" più
    vicino (post_id, autore, data, permalink): ogni oggetto con un campo
    message.text viene registrato come candidato post con quel contesto.
    """
    if isinstance(node, list):
        for item in node:
            _collect_posts(item, ctx, out)
        return
    if not isinstance(node, dict):
        return

    post_id = node.get("post_id")
    if isinstance(post_id, (str, int)) and str(post_id).isdigit():
        ctx = {**ctx, "post_id": str(post_id)}

    creation_time = node.get("creation_time")
    if isinstance(creation_time, int) and creation_time > 0:
        ctx = {**ctx, "creation_time": creation_time}

    actors = node.get("actors")
    if isinstance(actors, list) and actors and isinstance(actors[0], dict) and actors[0].get("name"):
        ctx = {**ctx, "author": actors[0]["name"]}

    for key in ("url", "wwwURL"):
        value = node.get(key)
        if isinstance(value, str):
            url_match = GROUP_POST_URL_RE.match(value)
            if url_match:
                ctx = {**ctx, "url": url_match.group(0)}
                break

    message = node.get("message")
    if isinstance(message, dict) and isinstance(message.get("text"), str) and message["text"].strip():
        out.append({**ctx, "text": message["text"]})

    for value in node.values():
        if isinstance(value, (dict, list)):
            _collect_posts(value, ctx, out)


def extract_graphql_posts(payloads, group_name, group_url):
    """
    Trasforma i JSON ricevuti in una lista di post nello stesso formato
    di get_top_post(). Lo stesso post può comparire più volte nei JSON:
    si tiene la versione con il testo più lungo. Senza un ID reale
    (post_id o permalink) il candidato viene scartato, per non avvisare
    su "message" che non sono post del gruppo.
    """
    candidates = []
    for payload in payloads:
        try:
            _collect_posts(payload, {}, candidates)
        except RecursionError:
            continue

    posts = {}
    for item in candidates:
        post_id = item.get("post_id")
        if not post_id and item.get("url"):
            id_match = POST_ID_FROM_URL_RE.search(item["url"])
            post_id = id_match.group(1) if id_match else None
        if not post_id:
            continue

        text = clean_facebook_text(item["text"]).strip()
        if not text:
            continue

        existing = posts.get(post_id)
        if existing and len(existing["text"]) >= len(text):
            continue

        # stesso formato di get_top_post() (campi usati da process_top_post
        # e build_alert_message), ma con l'ID reale al posto di quello
        # derivato dal testo
        meta = {"author": item.get("author") or "", "location": "", "rel_time": "", "published": ""}
        post = build_post(
            group_name, group_url, meta, text,
            post_url=item.get("url") or f"{group_url.rstrip('/')}/posts/{post_id}",
        )
        post["id"] = f"fb:{post_id}"
        post["creation_time"] = item.get("creation_time")
        posts[post_id] = post
    return list(posts.values())


def get_graphql_posts(driver, group_name, group_url, dump_dir=None):
    """
    Da chiamare subito dopo driver.get(): raccoglie le risposte di rete e
    i JSON incorporati e restituisce i post trovati. Continua a leggere
    il log finché arrivano nuove risposte (il feed è spesso diviso in più
    chiamate), fino a GRAPHQL_WAIT_TIMEOUT.
    """
    payloads = read_embedded_payloads(driver, group_name, dump_dir)
    pending = {}
    posts = extract_graphql_posts(payloads, group_name, group_url)

    deadline = time.time() + GRAPHQL_WAIT_TIMEOUT
    while time.time() < deadline:
        bodies = read_graphql_bodies(driver, pending)
        for body in bodies:
            dump_graphql_body(dump_dir, group_name, "graphql", body)
            payloads.extend(parse_json_payloads(body))
        if bodies:
            posts = extract_graphql_posts(payloads, group_name, group_url)
        elif posts and not pending:
            break
        time.sleep(GRAPHQL_POLL_INTERVAL)

    return posts


def handle_graphql_result(driver, group, posts, chats, alerted_posts, seen_ids):
    """
    Dopo aver letto i post di un gruppo (da check_group_graphql o da un giro
    di schede): se non c'è nessun post controlla se Facebook chiede login o
    ha bloccato il bot (stessi avvisi della modalità dom), altrimenti
    processa i post non ancora visti (seen_ids è un set di ID per gruppo).
    Stessi valori di ritorno di check_group(): "new", "same", "failed",
    "blocked".
    """
    group_name = group["name"]
    group_url = group["url"]

    print(f"[{time.strftime('%H:%M:%S')}] [{group_name} : {group_url}] Controllo eseguito (graphql, {len(posts)} post).")

    if not posts:
        problem = detect_facebook_problem(driver)
        if problem:
            report_facebook_problem(driver, *problem, group_name, chats)
            return "blocked"
        print(
            f"  [{group_name}] Nessun post estratto dalle risposte: pagina non caricata "
            "o formato JSON cambiato (usa --graphql-dump per ispezionarlo)."
        )
        return "failed"

    report_facebook_ok(chats)

    first_pass = not seen_ids
    now = time.time()
    new_count = 0

    for post in posts:
        if post["id"] in seen_ids:
            continue
        seen_ids.add(post["id"])
        new_count += 1

        created = post.get("creation_time")
        if created is not None and now - created > GRAPHQL_MAX_POST_AGE:
            continue
        if created is None and first_pass:
            # senza data non si distingue un post nuovo da uno vecchio: al
            # primo giro lo si segna solo come visto, per non inondare di
            # alert vecchi annunci all'avvio
            continue

        print(f"  Testo estratto: {post['text'][:200]!r}")
        if post["author"]:
            print(f"  Autore: {post['author']!r}")
        with STATE_LOCK:
            process_top_post(post, alerted_posts, chats)

    return "new" if new_count else "same"


def check_group_graphql(driver, group, chats, alerted_posts, seen_ids, dump_dir=None):
    """
    Equivalente di check_group() per --source graphql: carica il gruppo,
    legge tutti i post dalle risposte e processa quelli non ancora visti.
    """
    group_name = group["name"]
    group_url = group["url"]

    posts = None
    for attempt in range(1, GROUP_CHECK_RETRIES + 1):
        try:
            drain_network_log(driver)
            driver.get(build_group_url(group_url))
            posts = get_graphql_posts(driver, group_name, group_url, dump_dir)
            break

        except KeyboardInterrupt:
            raise

        except Exception as e:
            print(
                f"  Tentativo {attempt}/{GROUP_CHECK_RETRIES} fallito per "
                f"{group_name}: {type(e).__name__}: {e}"
            )
            if attempt < GROUP_CHECK_RETRIES:
                time.sleep(GROUP_CHECK_RETRY_DELAY)
                try:
                    driver.refresh()
                except Exception:
                    pass
    else:
        print(f"Errore durante il controllo di {group_name}: tutti i {GROUP_CHECK_RETRIES} tentativi falliti.")
        return "failed"

    return handle_graphql_result(driver, group, posts, chats, alerted_posts, seen_ids)


# ============================================================
# MODALITA' SCHEDE (--tabs): una scheda per gruppo
# ============================================================
# Invece di aprire un gruppo alla volta, ogni worker tiene aperta una
# scheda per ciascuno dei suoi gruppi. Ad ogni giro:
#   1. svuota il log di rete;
#   2. avvia la navigazione di tutte le schede (i caricamenti avvengono in
#      parallelo, con una piccola pausa casuale tra l'una e l'altra);
#   3. visita le schede una per una: la porta in primo piano (Facebook può
#      rimandare il caricamento di una scheda nascosta), aspetta la fine
#      del caricamento e legge le risposte GraphQL che le appartengono.
# Un giro dura quindi circa quanto il caricamento più lento, non la somma
# dei caricamenti. Una scheda chiusa o morta viene ricreata al giro dopo.

def apply_resource_blocking(driver):
    """
    Font e media non servono a estrarre i post: li blocchiamo via CDP oltre
    alle immagini (già disattivate dalle opzioni di Chrome) per alleggerire
    il caricamento. Non tocchiamo i CSS: senza stile, elementi che Facebook
    nasconde a video potrebbero risultare "visibili" nel DOM e sporcare il
    testo estratto in modalità dom. Va applicato ad ogni scheda nuova.
    """
    try:
        driver.execute_cdp_cmd("Network.enable", {})
        driver.execute_cdp_cmd("Network.setBlockedURLs", {
            "urls": [
                "*.woff", "*.woff2", "*.ttf", "*.otf", "*.eot",
                "*.mp4", "*.webm", "*.ogg", "*.mp3", "*.avi", "*.mov",
            ]
        })
    except Exception as e:
        print("Impossibile impostare il blocco extra di font/media via CDP:", e)


def ensure_tab(driver, tabs, group):
    """Porta Selenium sulla scheda del gruppo, ricreandola se è stata chiusa o è morta."""
    handle = tabs.get(group["url"])
    if handle:
        try:
            driver.switch_to.window(handle)
            return handle
        except Exception:
            print(f"  [{group['name']}] Scheda non più raggiungibile, la ricreo.")
    try:
        driver.switch_to.new_window("tab")
        apply_resource_blocking(driver)
        handle = driver.current_window_handle
        tabs[group["url"]] = handle
        return handle
    except Exception as e:
        print(f"  [{group['name']}] Impossibile aprire una scheda: {type(e).__name__}: {e}")
        return None


def start_tab_navigation(driver, group):
    """
    Avvia (senza aspettare) il caricamento del gruppo nella scheda corrente.
    Il marcatore window.__fbbot sopravvive solo nel vecchio documento: la
    sua assenza dice che la navigazione è davvero avvenuta, e che quello
    che leggiamo non è la pagina del giro precedente.
    """
    driver.execute_script(
        "window.__fbbot = true; window.location.href = arguments[0];",
        build_group_url(group["url"]),
    )


def wait_for_tab_load(driver):
    """Aspetta che la scheda corrente abbia caricato il nuovo documento."""
    deadline = time.time() + TABS_LOAD_TIMEOUT
    while time.time() < deadline:
        try:
            if driver.execute_script("return !window.__fbbot && document.readyState === 'complete'"):
                return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


def collect_tab_posts(driver, group, pending, dump_dir):
    """
    Legge i post della scheda corrente dopo il caricamento. `pending` è
    condiviso tra tutte le schede del giro: dal log di rete (che può
    contenere le richieste di più schede) ogni scheda si prende quelle di
    cui riesce a leggere il corpo, le altre restano per le schede seguenti.
    """
    group_name = group["name"]
    group_url = group["url"]

    try:
        driver.execute_cdp_cmd("Page.bringToFront", {})
    except Exception:
        pass

    if not wait_for_tab_load(driver):
        print(f"  [{group_name}] Caricamento della scheda non completato in {TABS_LOAD_TIMEOUT}s.")

    payloads = read_embedded_payloads(driver, group_name, dump_dir)
    posts = extract_graphql_posts(payloads, group_name, group_url)

    deadline = time.time() + GRAPHQL_WAIT_TIMEOUT
    idle_polls = 0
    while time.time() < deadline:
        bodies = read_graphql_bodies(driver, pending, max_tries=None)
        for body in bodies:
            dump_graphql_body(dump_dir, group_name, "graphql", body)
            payloads.extend(parse_json_payloads(body))
        if bodies:
            posts = extract_graphql_posts(payloads, group_name, group_url)
            idle_polls = 0
        else:
            idle_polls += 1
        if posts and idle_polls >= 2:
            break
        time.sleep(GRAPHQL_POLL_INTERVAL)

    return posts


def run_tabs_cycle(driver, groups, tabs, chats, alerted_posts, seen_ids, dump_dir):
    """Un giro completo su tutte le schede. Ritorna False se Facebook ha bloccato il bot (giro interrotto)."""
    live = [g for g in groups if ensure_tab(driver, tabs, g)]

    # svuota il log di tutte le schede prima di avviare qualsiasi navigazione
    for group in live:
        if ensure_tab(driver, tabs, group):
            drain_network_log(driver)

    started = []
    for group in live:
        try:
            if not ensure_tab(driver, tabs, group):
                continue
            start_tab_navigation(driver, group)
            started.append(group)
        except Exception as e:
            print(f"  [{group['name']}] Navigazione non avviata: {type(e).__name__}: {e}")
        time.sleep(random.uniform(*TABS_NAV_JITTER))

    pending = {}
    for group in started:
        try:
            if not ensure_tab(driver, tabs, group):
                continue
            posts = collect_tab_posts(driver, group, pending, dump_dir)
            result = handle_graphql_result(driver, group, posts, chats, alerted_posts, seen_ids[group["url"]])
        except KeyboardInterrupt:
            raise
        except Exception as e:
            print(f"  [{group['name']}] Errore nella lettura della scheda: {type(e).__name__}: {e}")
            continue
        if result == "blocked":
            return False
    return True


def tabs_worker_loop(driver, groups, chats, alerted_posts, seen_ids, args, stop_event):
    """Worker della modalità --tabs: possiede un Chrome e le schede dei gruppi che gli sono assegnati."""
    # la prima scheda è la finestra già aperta da main(); le altre si
    # creano al primo giro (vedi ensure_tab)
    tabs = {groups[0]["url"]: driver.current_window_handle}
    print(f"Worker schede: {len(groups)} gruppi, giro ogni {args.tabs_interval}s.")

    next_cycle = time.time()
    while not stop_event.is_set():
        if fb_paused():
            # Facebook ha bloccato il bot o vuole il login: stiamo fermi
            stop_event.wait(1)
            continue
        if time.time() < next_cycle:
            stop_event.wait(0.5)
            continue

        started = time.time()
        try:
            run_tabs_cycle(driver, groups, tabs, chats, alerted_posts, seen_ids, args.graphql_dump)
        except KeyboardInterrupt:
            raise
        except Exception as e:
            print(f"Errore inatteso nel giro delle schede: {type(e).__name__}: {e}")
        next_cycle = max(started + args.tabs_interval, time.time() + TABS_MIN_GAP)


def redact(value):
    """Toglie il token del bot dai messaggi di errore prima di stamparli nel log."""
    return str(value).replace(TELEGRAM_BOT_TOKEN, "<TOKEN>")


def send_telegram_message(text, chat_id, as_html=False):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    data = {
        "chat_id": chat_id,
        "text": text,
        # l'anteprima di un link Facebook è quasi sempre la pagina di login:
        # occupa spazio senza aggiungere informazioni
        "disable_web_page_preview": True,
    }
    if as_html:
        data["parse_mode"] = "HTML"
    try:
        response = requests.post(url, data=data, timeout=10)
        if response.status_code == 400 and as_html:
            # HTML rifiutato da Telegram: ripiega sul testo semplice
            plain = html.unescape(re.sub(r"<[^>]+>", "", text))
            return send_telegram_message(plain, chat_id)
        if response.status_code != 200:
            print(f"  Errore invio Telegram ({chat_id}): {response.status_code} - {redact(response.text)}")
        else:
            print(f"  Messaggio Telegram inviato correttamente a {chat_id}.")
    except Exception as e:
        print("  Errore invio Telegram:", redact(e))


def _esc(text):
    return html.escape(text, quote=False)


def _highlight(text, keywords):
    """Escapa il testo per l'HTML di Telegram mettendo in grassetto le keyword."""
    if not keywords:
        return _esc(text)
    pattern = re.compile("|".join(re.escape(k) for k in sorted(keywords, key=len, reverse=True)), re.IGNORECASE)
    out, last = [], 0
    for m in pattern.finditer(text):
        out.append(_esc(text[last:m.start()]))
        out.append(f"<b>{_esc(m.group(0))}</b>")
        last = m.end()
    out.append(_esc(text[last:]))
    return "".join(out)


def keyword_snippet(text, keyword, before=50, after=110):
    """Porzione di testo attorno alla prima occorrenza della keyword, tagliata su confini di parola."""
    pos = text.lower().find(keyword.lower())
    if pos == -1:
        return None
    start = max(0, pos - before)
    end = min(len(text), pos + len(keyword) + after)
    if start > 0:
        space = text.find(" ", start, pos)
        start = space + 1 if space != -1 else start
    if end < len(text):
        space = text.rfind(" ", pos + len(keyword), end)
        end = space if space != -1 else end
    snippet = text[start:end].strip()
    return ("…" if start > 0 else "") + snippet + ("…" if end < len(text) else "")


TEXT_IN_MESSAGE_MAX = 700


def build_alert_message(post, keywords):
    """
    La prima riga è quella che compare nell'anteprima della notifica sul
    telefono: ci mettiamo subito la frase in cui compare la parola chiave,
    così si capisce di che annuncio si tratta senza aprire la chat.
    """
    text = post["display_text"] or post["text"]
    photos_text = ", ".join(post["photos"])

    snippet, from_photo = None, False
    for k in keywords:
        snippet = keyword_snippet(text, k)
        if snippet:
            break
    if not snippet:
        for k in keywords:
            snippet = keyword_snippet(photos_text, k)
            if snippet:
                from_photo = True
                break
    if not snippet:
        snippet = text[:150] + ("…" if len(text) > 150 else "")

    kw_label = ", ".join(_esc(k) for k in keywords)
    first_line = f"🔔 <b>{kw_label}</b>: {'📷 ' if from_photo else ''}«{_highlight(snippet, keywords)}»"

    details = []
    if post["author"]:
        details.append(f"👤 {_esc(post['author'])}")
    if post["location"]:
        details.append(f"📍 {_esc(post['location'])}")
    if post["rel_time"]:
        details.append(f"🕒 {_esc(post['rel_time'])}")

    lines = [first_line]
    if details:
        lines.append(" · ".join(details))
    lines.append(f"👥 {_esc(post['group_name'])}")

    body = text if len(text) <= TEXT_IN_MESSAGE_MAX else text[:TEXT_IN_MESSAGE_MAX].rsplit(" ", 1)[0] + "…"
    if body and body != snippet.strip("…"):
        lines += ["", _highlight(body, keywords)]
    if photos_text:
        lines.append(f"📷 Foto: {_highlight(photos_text[:200], keywords)}")

    link = post["url"] or post["group_url"]
    if link:
        label = "Apri il post" if post["url"] else "Apri il gruppo"
        lines += ["", f'🔗 <a href="{html.escape(link, quote=True)}">{label}</a>']
    return "\n".join(lines)


def process_top_post(top_post, alerted_posts, chats):
    """
    A differenza delle parole chiave (una lista per ogni chat, vedi
    `chats`), le "bad keyword" restano condivise da tutte le chat: se
    una compare nel testo, nessuna chat viene avvisata per quel post.
    """
    if contains_bad_keyword(top_post["text"]):
        print("Trovata keyword non desiderata!")
        return False

    matched = False

    for chat_id, chat_data in chats.items():
        keywords = find_keywords(top_post["text"], chat_data.get("keywords", []))
        if not keywords:
            continue

        record = make_alert_record(chat_id, top_post)
        previous = find_previous_alert(record, alerted_posts)
        if previous:
            print(f"  Già segnalato a {chat_id} (gruppo {previous.get('group')!r}): salto.")
            continue

        alerted_posts.append(record)
        save_alerted_posts(alerted_posts)
        matched = True

        message = build_alert_message(top_post, keywords)
        print()
        print("=" * 60)
        print("Chat:", chat_id)
        print(html.unescape(re.sub(r"<[^>]+>", "", message)))
        print("=" * 60)
        print()

        send_telegram_message(message, chat_id, as_html=True)

    if not matched:
        print("Nessun nuovo annuncio da segnalare.")

    return matched


# ============================================================
# COMANDI TELEGRAM (/subscribe, /add, /remove)
# ============================================================

SUBSCRIBE_MESSAGE = (
    "✅ Iscrizione completata!\n\n"
    "Da ora riceverai un messaggio ogni volta che viene trovato un "
    "annuncio che contiene una delle tue parole chiave.\n\n"
    "Comandi disponibili:\n"
    "/add <parola> - aggiunge una parola chiave da cercare\n"
    "/remove <parola> - rimuove una parola chiave\n"
    "/keywords - mostra le tue parole chiave\n"
    "/clear - rimuove tutte le parole chiave\n\n"
    "Parole chiave di partenza:\n{keywords}"
)


def handle_subscribe(chat_id, chats):
    if chat_id not in chats:
        chats[chat_id] = {"keywords": list(KEYWORDS)}
        save_chats(chats)

    keywords_list = ", ".join(sorted(chats[chat_id]["keywords"], key=str.lower)) or "(nessuna)"
    send_telegram_message(SUBSCRIBE_MESSAGE.format(keywords=keywords_list), chat_id)


def handle_add(chat_id, argument, chats):
    if chat_id not in chats:
        send_telegram_message("Devi prima iscriverti con /subscribe.", chat_id)
        return

    parola = argument.strip().lower()
    if not parola:
        send_telegram_message("Uso: /add <parola>", chat_id)
        return

    keywords = chats[chat_id]["keywords"]
    if any(k.lower() == parola for k in keywords):
        send_telegram_message(f"'{parola}' è già tra le tue parole chiave.", chat_id)
        return

    keywords.append(parola)
    save_chats(chats)
    send_telegram_message(f"✅ Aggiunta parola chiave: '{parola}'", chat_id)


def handle_remove(chat_id, argument, chats):
    if chat_id not in chats:
        send_telegram_message("Devi prima iscriverti con /subscribe.", chat_id)
        return

    parola = argument.strip().lower()
    if not parola:
        send_telegram_message("Uso: /remove <parola>", chat_id)
        return

    keywords = chats[chat_id]["keywords"]
    match = next((k for k in keywords if k.lower() == parola), None)
    if not match:
        send_telegram_message(f"'{parola}' non è tra le tue parole chiave.", chat_id)
        return

    keywords.remove(match)
    save_chats(chats)
    send_telegram_message(f"🗑️ Rimossa parola chiave: '{parola}'", chat_id)


def handle_keywords(chat_id, chats):
    if chat_id not in chats:
        send_telegram_message("Devi prima iscriverti con /subscribe.", chat_id)
        return

    keywords = chats[chat_id]["keywords"]
    keywords_list = ", ".join(sorted(keywords, key=str.lower)) or "(nessuna)"
    send_telegram_message(f"Le tue parole chiave:\n{keywords_list}", chat_id)


def handle_clear(chat_id, chats):
    if chat_id not in chats:
        send_telegram_message("Devi prima iscriverti con /subscribe.", chat_id)
        return

    chats[chat_id]["keywords"] = []
    save_chats(chats)
    send_telegram_message("🗑️ Tutte le parole chiave sono state rimosse.", chat_id)


TELEGRAM_COMMANDS = [
    {"command": "subscribe", "description": "Iscrivi questa chat agli avvisi"},
    {"command": "add", "description": "Aggiungi una parola chiave"},
    {"command": "remove", "description": "Rimuovi una parola chiave"},
    {"command": "keywords", "description": "Mostra le tue parole chiave"},
    {"command": "clear", "description": "Rimuovi tutte le parole chiave"},
]


def register_telegram_commands():
    """
    Registra i comandi presso Telegram così che il client mostri il menu
    di autocompletamento quando l'utente digita "/". Va rifatto solo
    quando la lista cambia, ma richiamarlo ad ogni avvio non ha effetti
    collaterali: Telegram sovrascrive semplicemente la lista precedente.
    """
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/setMyCommands"
    try:
        response = requests.post(url, json={"commands": TELEGRAM_COMMANDS}, timeout=10)
        if response.status_code != 200:
            print(f"  Errore registrazione comandi Telegram: {response.status_code} - {redact(response.text)}")
    except Exception as e:
        print("  Errore registrazione comandi Telegram:", redact(e))


def get_telegram_updates(offset):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
    params = {"timeout": 0}
    if offset is not None:
        params["offset"] = offset
    try:
        response = requests.get(url, params=params, timeout=10)
        response.raise_for_status()
        return response.json().get("result", [])
    except Exception as e:
        print("  Errore lettura comandi Telegram:", redact(e))
        return []


def process_telegram_commands(chats):
    """Legge i comandi Telegram in sospeso e li applica alla relativa chat."""
    global LAST_UPDATE_ID

    offset = LAST_UPDATE_ID + 1 if LAST_UPDATE_ID is not None else None
    updates = get_telegram_updates(offset)

    for update in updates:
        LAST_UPDATE_ID = update["update_id"]

        message = update.get("message")
        if not message or "text" not in message:
            continue

        chat_id = str(message["chat"]["id"])
        text = message["text"].strip()
        if not text.startswith("/"):
            continue

        parts = text.split(maxsplit=1)
        command = parts[0].split("@")[0].lower()
        argument = parts[1] if len(parts) > 1 else ""

        if command == "/subscribe":
            handle_subscribe(chat_id, chats)
        elif command == "/add":
            handle_add(chat_id, argument, chats)
        elif command == "/remove":
            handle_remove(chat_id, argument, chats)
        elif command == "/keywords":
            handle_keywords(chat_id, chats)
        elif command == "/clear":
            handle_clear(chat_id, chats)


def select_new_posts(driver):
    """
    Apre il menu di ordinamento del gruppo e seleziona "Nuovi post",
    come fallback nel caso il parametro sorting_setting nell'URL non
    venga applicato da Facebook (capita, non è affidabile al 100%).

    Il pulsante che apre il menu può mostrare etichette diverse a
    seconda di cosa è attualmente selezionato (es. "Più pertinenti" è
    il default se non è mai stato cambiato), quindi ne controlliamo
    diverse varianti invece di una sola.
    """
    SORT_BUTTON_HINTS = [
        "pertinenti", "rilevanti", "recenti", "recente",
        "cronologico", "attività", "post più",
    ]
    SORT_OPTION_HINTS = [
        "nuovi post", "più recenti", "data di pubblicazione",
    ]

    buttons = driver.find_elements(By.XPATH, "//div[@role='button']")
    for button in buttons:
        try:
            text = button.text.strip().lower()
            if any(hint in text for hint in SORT_BUTTON_HINTS):
                button.click()
                time.sleep(1)
                break
        except Exception:
            continue

    # Prima proviamo con il ruolo tipico delle voci di menu di Facebook
    menu_items = driver.find_elements(By.XPATH, "//div[@role='menuitem']")
    for item in menu_items:
        try:
            text = item.text.strip().lower()
            # testo corto: evitiamo di intercettare per sbaglio un
            # contenitore enorme che contiene la frase incidentalmente
            if text and len(text) < 60 and any(hint in text for hint in SORT_OPTION_HINTS) and item.is_displayed():
                item.click()
                time.sleep(3)
                print("  Ordinamento impostato su: Nuovi post")
                return True
        except Exception:
            continue

    # Fallback: cerca span/testo brevi con l'etichetta, se il menu non
    # usa role="menuitem"
    candidates = driver.find_elements(By.XPATH, "//span")
    for el in candidates:
        try:
            text = el.text.strip().lower()
            if text and len(text) < 60 and any(hint in text for hint in SORT_OPTION_HINTS) and el.is_displayed():
                el.click()
                time.sleep(3)
                print("  Ordinamento impostato su: Nuovi post")
                return True
        except Exception:
            continue

    return False


# ============================================================
# RILEVAMENTO BLOCCO FACEBOOK / LOGIN SCADUTO
# ============================================================

FB_LOGIN_URL_HINTS = ("/login", "login.php", "/recover/")
FB_CHECKPOINT_URL_HINTS = ("/checkpoint/", "two_step_verification")
FB_LOGIN_SELECTOR = 'input[name="pass"], form#login_form, form[action*="/login"]'

# Testi cercati SOLO quando il feed non mostra nessun post: altrimenti un
# post che contiene per caso "troppo velocemente" darebbe un falso allarme.
FB_BLOCK_TEXT_HINTS = (
    "temporaneamente bloccat",
    "sei stato bloccato",
    "troppo velocemente",
    "troppo veloce",
    "uso improprio di questa funzione",
    "usato questa funzione in modo improprio",
    "temporarily blocked",
    "going too fast",
    "too fast",
    "misusing this feature",
    "rate limit",
)
FB_LOGIN_TEXT_HINTS = (
    "accedi a facebook",
    "log in to facebook",
    "log into facebook",
    "password dimenticata",
    "forgot password",
    "sessione è scaduta",
    "session expired",
)
FB_CHECKPOINT_TEXT_HINTS = (
    "conferma la tua identità",
    "confirm your identity",
    "il tuo account è stato bloccato",
    "your account has been locked",
    "abbiamo sospeso il tuo account",
)

FB_PROBLEM_LABELS = {
    "login": "🔑 Facebook chiede di nuovo il login",
    "checkpoint": "🛂 Facebook chiede una verifica dell'account (checkpoint)",
    "blocked": "🚫 Facebook ha bloccato temporaneamente il bot (troppa velocità)",
    "empty": "❓ Facebook non mostra più nessun post (possibile blocco silenzioso)",
}
FB_PROBLEM_HELP = {
    "login": "Riavvia il bot con --login (senza --headless) e rifai l'accesso.",
    "checkpoint": "Apri Facebook dal browser del Raspberry e completa la verifica, poi riavvia con --login.",
    "blocked": "Il bot rallenta da solo; se persiste aumenta GROUP_CHECK_MIN_INTERVAL o riduci --workers.",
    "empty": "Potrebbe essere un blocco non dichiarato o un cambio della pagina: controlla lo screenshot.",
}
# Pausa di tutti i worker dopo un problema: insistere durante un blocco lo
# allunga, e con il login scaduto ogni controllo è comunque inutile.
FB_PROBLEM_PAUSE = {"login": 300, "checkpoint": 300, "blocked": 1800, "empty": 600}
FB_PROBLEM_REMIND_INTERVAL = 3 * 3600  # ripete l'avviso se il problema persiste
FB_EMPTY_FEED_THRESHOLD = max(6, len(GROUPS))  # controlli consecutivi senza post prima di allarmarsi

FB_STATE_LOCK = threading.Lock()
FB_STATE = {
    "kind": None,          # problema in corso, o None
    "since": 0.0,
    "last_notify": 0.0,
    "pause_until": 0.0,    # i worker non controllano gruppi prima di quest'ora
    "empty_streak": 0,     # controlli consecutivi senza nessun post nel feed
}


def detect_facebook_problem(driver):
    """
    Ritorna (tipo, dettaglio) se la pagina corrente non è un feed utilizzabile
    ("login", "checkpoint", "blocked", "empty"), altrimenti None.
    """
    try:
        url = (driver.current_url or "").lower()
    except Exception:
        url = ""

    if any(h in url for h in FB_CHECKPOINT_URL_HINTS):
        return "checkpoint", url
    if any(h in url for h in FB_LOGIN_URL_HINTS):
        return "login", url

    try:
        has_post = bool(driver.find_elements(By.CSS_SELECTOR, POST_SELECTOR))
    except Exception:
        has_post = False

    try:
        has_login_form = bool(driver.find_elements(By.CSS_SELECTOR, FB_LOGIN_SELECTOR))
    except Exception:
        has_login_form = False

    if has_login_form:
        return "login", "modulo di login presente nella pagina"

    if has_post:
        return None

    try:
        page_text = driver.find_element(By.TAG_NAME, "body").text.lower()
    except Exception:
        page_text = ""

    for kind, hints in (
        ("checkpoint", FB_CHECKPOINT_TEXT_HINTS),
        ("blocked", FB_BLOCK_TEXT_HINTS),
        ("login", FB_LOGIN_TEXT_HINTS),
    ):
        for hint in hints:
            if hint in page_text:
                return kind, f'testo "{hint}" nella pagina'

    # Nessun messaggio esplicito, ma nessun post: da solo non basta (un
    # gruppo può caricare male una volta), lo diventa se si ripete.
    with FB_STATE_LOCK:
        FB_STATE["empty_streak"] += 1
        streak = FB_STATE["empty_streak"]
    if streak >= FB_EMPTY_FEED_THRESHOLD:
        return "empty", f"{streak} controlli consecutivi senza post"
    return None


def fb_admin_chats(chats):
    return ADMIN_CHAT_IDS or list(chats.keys())


def send_telegram_photo(png_bytes, caption, chat_id):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
    try:
        response = requests.post(
            url,
            data={"chat_id": chat_id, "caption": caption[:1024]},
            files={"photo": ("facebook.png", png_bytes, "image/png")},
            timeout=30,
        )
        if response.status_code == 200:
            print(f"  Screenshot Telegram inviato a {chat_id}.")
            return True
        print(f"  Errore invio foto Telegram ({chat_id}): {response.status_code} - {redact(response.text)}")
    except Exception as e:
        print("  Errore invio foto Telegram:", redact(e))
    return False


def report_facebook_problem(driver, kind, detail, group_name, chats):
    now = time.time()
    interactive = kind in LOGIN_KINDS and LOGIN_RECOVERY_ENABLED
    if interactive:
        # il thread principale fermerà i worker e aprirà Chrome con finestra
        LOGIN_REQUESTED.set()
    with FB_STATE_LOCK:
        FB_STATE["pause_until"] = max(FB_STATE["pause_until"], now + FB_PROBLEM_PAUSE[kind])
        same_problem = FB_STATE["kind"] == kind
        if not same_problem:
            FB_STATE["kind"] = kind
            FB_STATE["since"] = now
        elif now - FB_STATE["last_notify"] < FB_PROBLEM_REMIND_INTERVAL:
            print(f"  [{group_name}] Problema Facebook ancora in corso ({kind}: {detail}), avviso già inviato.")
            return
        FB_STATE["last_notify"] = now
        since = FB_STATE["since"]

    pause_min = FB_PROBLEM_PAUSE[kind] // 60
    print(f"  [{group_name}] PROBLEMA FACEBOOK: {kind} ({detail}). Pausa controlli {pause_min} min.")

    if interactive:
        action = (
            "Apro Chrome con finestra (e immagini attive) sullo schermo del "
            "Raspberry: fai il login lì (anche via VNC). Il monitoraggio "
            "riprende da solo appena rilevo l'accesso."
        )
    else:
        action = (
            f"{FB_PROBLEM_HELP[kind]}\n"
            f"Controlli sospesi per {pause_min} min, poi riprovo."
        )

    text = (
        f"{FB_PROBLEM_LABELS[kind]}\n\n"
        f"Gruppo: {group_name}\n"
        f"Dettaglio: {detail}\n"
        f"Dal: {time.strftime('%d/%m %H:%M', time.localtime(since))}\n\n"
        f"{action}"
    )

    try:
        screenshot = driver.get_screenshot_as_png()
    except Exception:
        screenshot = None

    for chat_id in fb_admin_chats(chats):
        if not (screenshot and send_telegram_photo(screenshot, text, chat_id)):
            send_telegram_message(text, chat_id)


def report_facebook_ok(chats):
    """Chiamata quando un feed torna leggibile: azzera lo stato e avvisa se c'era un problema."""
    with FB_STATE_LOCK:
        FB_STATE["empty_streak"] = 0
        kind = FB_STATE["kind"]
        if kind is None:
            return
        since = FB_STATE["since"]
        FB_STATE["kind"] = None
        FB_STATE["last_notify"] = 0.0

    minutes = int((time.time() - since) // 60)
    text = f"✅ Facebook di nuovo raggiungibile, monitoraggio ripreso (problema \"{kind}\" durato ~{minutes} min)."
    print(text)
    for chat_id in fb_admin_chats(chats):
        send_telegram_message(text, chat_id)


def fb_paused():
    with FB_STATE_LOCK:
        return time.time() < FB_STATE["pause_until"]


# ============================================================
# LOGIN INTERATTIVO DI RECUPERO
# ============================================================

LOGIN_KINDS = ("login", "checkpoint")
LOGIN_REQUESTED = threading.Event()  # alzato da un worker, gestito dal thread principale
LOGIN_RECOVERY_ENABLED = False       # impostato in main() se c'è uno schermo su cui aprire Chrome
LOGIN_POLL_INTERVAL = 5              # secondi tra un controllo e l'altro dell'avvenuto login


def ensure_display():
    """
    Chrome con finestra ha bisogno di uno schermo. Lanciato via SSH/systemd
    sul Raspberry DISPLAY di solito manca: se la sessione grafica locale
    esiste (:0) la usiamo, così la finestra compare sul monitor / in VNC.
    """
    if sys.platform in ("win32", "darwin"):
        return True
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        return True
    if Path("/tmp/.X11-unix/X0").exists():
        os.environ["DISPLAY"] = ":0"
        return True
    return False


def facebook_logged_in(driver):
    """Login completato: cookie di sessione presente e nessuna pagina di login/verifica aperta."""
    url = (driver.current_url or "").lower()
    if any(h in url for h in FB_LOGIN_URL_HINTS + FB_CHECKPOINT_URL_HINTS):
        return False
    if driver.find_elements(By.CSS_SELECTOR, FB_LOGIN_SELECTOR):
        return False
    return any(c.get("name") == "c_user" for c in driver.get_cookies())


def interactive_login(args, chats):
    """
    Apre Chrome sul profilo principale con finestra e immagini (servono
    per eventuali captcha/verifiche), aspetta che l'utente faccia il login
    e chiude la finestra. Nel frattempo continua a rispondere ai comandi
    Telegram e ricorda il login in sospeso ogni FB_PROBLEM_REMIND_INTERVAL.
    """
    print("\n=== LOGIN FACEBOOK RICHIESTO: apro Chrome con finestra, attendo l'accesso... ===")
    driver = None
    last_remind = time.time()
    try:
        while True:
            try:
                if driver is None:
                    driver = build_driver(CHROME_PROFILE, args, interactive=True)
                    driver.get("https://www.facebook.com/")
                if facebook_logged_in(driver):
                    break
            except KeyboardInterrupt:
                raise
            except Exception as e:
                # tipicamente la finestra chiusa a mano: la riapriamo
                print(f"Finestra di login non raggiungibile ({type(e).__name__}: {e}), la riapro.")
                try:
                    driver.quit()
                except Exception:
                    pass
                driver = None
                # se Chrome non riesce proprio a partire non riproviamo a raffica
                time.sleep(LOGIN_POLL_INTERVAL * 6)

            try:
                with STATE_LOCK:
                    process_telegram_commands(chats)
            except Exception as e:
                print(f"Errore nei comandi Telegram durante l'attesa del login: {e}")

            if time.time() - last_remind >= FB_PROBLEM_REMIND_INTERVAL:
                last_remind = time.time()
                for chat_id in fb_admin_chats(chats):
                    send_telegram_message(
                        "⏳ Sto ancora aspettando il login a Facebook nella finestra "
                        "Chrome aperta sul Raspberry. Il monitoraggio è fermo.",
                        chat_id,
                    )

            time.sleep(LOGIN_POLL_INTERVAL)

        print("Login rilevato, riavvio il monitoraggio.")
        time.sleep(3)  # lascia a Chrome il tempo di scrivere i cookie su disco
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass

    with FB_STATE_LOCK:
        FB_STATE["pause_until"] = 0.0
        FB_STATE["empty_streak"] = 0
    LOGIN_REQUESTED.clear()


# ============================================================
# MAIN
# ============================================================

def parse_args():
    parser = argparse.ArgumentParser(description="Monitor Facebook multi-gruppo.")
    parser.add_argument(
        "--headless",
        action="store_true",
        help=(
            "Avvia Chrome senza finestra grafica (--headless=new). Richiede "
            "che chrome_profile/ sia già autenticato su Facebook: il primo "
            "login va fatto senza questa opzione, dato che in headless non "
            "si vede la pagina per inserire le credenziali."
        ),
    )
    parser.add_argument(
        "--fixed-interval",
        action="store_true",
        help=(
            "Ignora l'algoritmo di priorità adattivo: ogni gruppo resta "
            f"all'intervallo di partenza ({GROUP_CHECK_DEFAULT_INTERVAL}s), "
            "senza accelerare sui gruppi attivi né rallentare su quelli "
            "silenziosi. Utile per confronto/debug."
        ),
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        metavar="N",
        help=(
            "Numero di istanze Chrome parallele che pescano i gruppi da "
            "controllare dalla stessa coda di priorità (non una divisione "
            "statica dei gruppi): un worker libero prende semplicemente il "
            "prossimo gruppo più urgente. Default 1 (nessun parallelismo). "
            "Ogni worker oltre il primo clona chrome_profile/ (può volerci "
            "qualche minuto la prima volta) e apre un'istanza Chrome in più: "
            "da usare con --headless per limitare il consumo di RAM."
        ),
    )
    parser.add_argument(
        "--source",
        choices=("dom", "graphql"),
        default="dom",
        help=(
            "Come leggere i post. 'dom' (default): legge il testo del post in "
            "cima al feed dalla pagina e lo ripulisce. 'graphql': legge i JSON "
            "che Facebook invia al browser (risposte /api/graphql/ e JSON "
            "incorporati nell'HTML), con ID reale e tutti i post caricati, "
            "non solo il primo. Sperimentale: il formato non è documentato."
        ),
    )
    parser.add_argument(
        "--graphql-dump",
        type=Path,
        default=None,
        metavar="DIR",
        help=(
            "Solo con --source graphql: salva in DIR i JSON grezzi ricevuti, "
            "per ispezionarli se l'estrazione non trova post."
        ),
    )
    parser.add_argument(
        "--login",
        action="store_true",
        help="Richiesta di login su FB, comporta una pausa per logarsi",
    )
    parser.add_argument(
        "--tabs",
        action="store_true",
        help=(
            "Una scheda aperta per ogni gruppo, tutte ricaricate insieme ad "
            "ogni giro (invece di aprire un gruppo alla volta): un giro dura "
            "quanto il caricamento più lento, ma costa più RAM (una scheda "
            "di Facebook per gruppo). Implica --source graphql. Con "
            "--workers N i gruppi vengono divisi tra N Chrome, ciascuno con "
            "le sue schede."
        ),
    )
    parser.add_argument(
        "--tabs-interval",
        type=int,
        default=TABS_DEFAULT_INTERVAL,
        metavar="SECONDI",
        help=f"Solo con --tabs: secondi tra l'inizio di due giri di ricarica (default {TABS_DEFAULT_INTERVAL}).",
    )
    args = parser.parse_args()
    if args.tabs:
        args.source = "graphql"
        args.tabs_interval = max(5, args.tabs_interval)
    return args


def clone_chrome_profile(worker_index, fresh=False):
    """
    Ogni istanza Chrome ha bisogno del proprio --user-data-dir: due processi
    non possono condividere la stessa cartella profilo. Duplichiamo quindi il
    profilo principale (già loggato su Facebook) una volta sola per ciascun
    worker aggiuntivo, così partono già autenticati senza rifare il login.
    Con fresh=True la copia viene rifatta: serve dopo un nuovo login, che
    aggiorna solo il profilo principale.
    """
    worker_profile = CHROME_PROFILE.parent / f"{CHROME_PROFILE.name}_worker{worker_index}"
    if fresh and worker_profile.exists():
        shutil.rmtree(worker_profile, ignore_errors=True)
    if not worker_profile.exists():
        print(f"Clono il profilo Chrome per il worker {worker_index} (può volerci qualche minuto)...")
        shutil.copytree(
                CHROME_PROFILE,
                worker_profile,
                ignore=shutil.ignore_patterns(
                    "SingletonSocket",
                    "SingletonCookie",
                    "SingletonLock"
                )
                )
    return worker_profile


def build_driver(profile_dir, args, interactive=False):
    """
    interactive=True: finestra visibile e immagini attive anche se il bot
    gira con --headless, per permettere un login manuale (captcha inclusi).
    """
    options = Options()

    if args.headless and not interactive:
        options.add_argument("--headless=new")
        options.add_argument("--disable-gpu")
        options.add_argument("--window-size=1920,1080")

    if sys.platform != "win32":
        # Path fissi del Raspberry Pi: su Windows lasciamo che Selenium
        # trovi da solo Chrome e il chromedriver giusto (Selenium Manager).
        options.binary_location = "/usr/bin/chromium"

    options.add_argument(f"--user-data-dir={profile_dir}")
    if not interactive:
        options.add_argument("--blink-settings=imagesEnabled=false")

    if args.source == "graphql":
        # abilita il log di rete di Chrome: serve a trovare le risposte
        # /api/graphql/ di cui leggere poi il corpo via CDP
        options.set_capability("goog:loggingPrefs", {"performance": "ALL"})

    if sys.platform != "win32":
        service = Service("/usr/bin/chromedriver")
        #driver = webdriver.Chrome(service=service, options=options)
        driver = webdriver.Chrome(options=options)
    else:
        driver = webdriver.Chrome(options=options)

    if interactive:
        return driver

    apply_resource_blocking(driver)

    return driver


def reload_keywords():
    global KEYWORDS
    global BAD_KEYWORDS

    with open("keywords.json", encoding="utf-8") as f:
        KEYWORDS = json.load(f)

    with open("bad_keywords.json", encoding="utf-8") as f:
        BAD_KEYWORDS = json.load(f)


def check_group(driver, group, chats, alerted_posts, last_seen_ids):
    """
    Controlla un singolo gruppo (con retry) ed eventualmente processa il
    nuovo post. Ritorna "new" se ha trovato un post diverso dall'ultimo
    visto, "same" se non c'è nulla di nuovo, "failed" se tutti i tentativi
    sono falliti: lo scheduler in main() usa questo esito per decidere se
    controllare il gruppo più spesso o più di rado.
    """
    group_name = group["name"]
    group_url = group["url"]

    top_post = None
    for attempt in range(1, GROUP_CHECK_RETRIES + 1):
        try:
            driver.get(build_group_url(group_url))
            # piccola pausa casuale, non per aspettare il caricamento ma per stealth
            time.sleep(5)
            #select_new_posts(driver)

            problem = detect_facebook_problem(driver)
            if problem:
                # inutile ritentare: login/blocco non si risolvono con un reload
                report_facebook_problem(driver, *problem, group_name, chats)
                return "blocked"

            if driver.find_elements(By.CSS_SELECTOR, POST_SELECTOR):
                report_facebook_ok(chats)

            top_post = get_top_post(driver, group_name, group_url)
            break

        except KeyboardInterrupt:
            raise

        except Exception as e:
            print(
                f"  Tentativo {attempt}/{GROUP_CHECK_RETRIES} fallito per "
                f"{group_name}: {type(e).__name__}: {e}"
            )
            if attempt < GROUP_CHECK_RETRIES:
                time.sleep(GROUP_CHECK_RETRY_DELAY)
                # forza un reload vero e proprio (non un semplice
                # driver.get sullo stesso URL) prima di ritentare,
                # nel caso la pagina sia rimasta bloccata in uno
                # stato non valido (es. checkpoint, spinner fisso)
                try:
                    driver.refresh()
                except Exception:
                    pass
    else:
        print(f"Errore durante il controllo di {group_name}: tutti i {GROUP_CHECK_RETRIES} tentativi falliti.")
        return "failed"

    print(f"[{time.strftime('%H:%M:%S')}] [{group_name} : {group_url}] Controllo eseguito.")

    if top_post is None:
        return "same"

    print(f"  Testo estratto: {top_post['text'][:200]!r}")
    if top_post["author"]:
        print(f"  Autore: {top_post['author']!r}")

    if top_post["id"] == last_seen_ids[group_url]:
        return "same"

    last_seen_ids[group_url] = top_post["id"]

    with STATE_LOCK:
        process_top_post(top_post, alerted_posts, chats)
    return "new"


def pop_due_group(schedule):
    """Estrae dalla coda il prossimo gruppo dovuto, o None se non c'è ancora nulla da controllare."""
    with SCHEDULE_LOCK:
        if not schedule:
            return None
        next_time, group_url = schedule[0]
        if next_time > time.time():
            return None
        heapq.heappop(schedule)
        return group_url


def reschedule_group(schedule, intervals, group_url, group_name, result, fixed_interval):
    with SCHEDULE_LOCK:
        interval = intervals[group_url]
        if fixed_interval:
            pass  # algoritmo di priorità disattivato: intervallo sempre quello di partenza
        elif result == "new":
            interval = max(GROUP_CHECK_MIN_INTERVAL, interval / GROUP_CHECK_SPEEDUP_FACTOR)
            print(f"  -> {group_name} attivo: prossimo controllo tra {interval:.0f}s")
        elif result == "same":
            interval = min(GROUP_CHECK_MAX_INTERVAL, interval * GROUP_CHECK_SLOWDOWN_FACTOR)
        # "failed"/"blocked": lascia l'intervallo invariato, non è indicativo
        # dell'attività del gruppo

        intervals[group_url] = interval
        heapq.heappush(schedule, (time.time() + interval, group_url))


def worker_loop(driver, chats, alerted_posts, last_seen_ids, groups_by_url, intervals, schedule, args, stop_event):
    while not stop_event.is_set():
        if fb_paused():
            # Facebook ha bloccato il bot o vuole il login: tutti i worker
            # stanno fermi invece di insistere e peggiorare il blocco
            time.sleep(1)
            continue

        group_url = pop_due_group(schedule)
        if group_url is None:
            # nessun gruppo ancora dovuto: aspetta un attimo e riprova,
            # invece di consumare CPU in un loop stretto
            time.sleep(0.2)
            continue

        group = groups_by_url[group_url]
        try:
            if args.source == "graphql":
                result = check_group_graphql(driver, group, chats, alerted_posts, last_seen_ids[group_url], args.graphql_dump)
            else:
                result = check_group(driver, group, chats, alerted_posts, last_seen_ids)
        except KeyboardInterrupt:
            raise
        except Exception as e:
            print(f"Errore inatteso nel worker sul gruppo {group['name']}:", e)
            result = "failed"

        reschedule_group(schedule, intervals, group_url, group["name"], result, args.fixed_interval)


def main():
    args = parse_args()

    chiudi_chrome()
    if not GROUPS:
        print("Nessun gruppo configurato in GROUPS. Aggiungine almeno uno.")
        return

    print("Avvio monitor Facebook multi-gruppo...")
    print("Profilo Chrome:", CHROME_PROFILE)
    print("Modalità:", "headless (senza finestra)" if args.headless else "con finestra grafica")
    print("Sorgente post:", args.source)

    if args.headless and not CHROME_PROFILE.exists():
        print(
            "ATTENZIONE: chrome_profile/ non esiste ancora, quindi non risulta "
            "nessun login salvato. In modalità headless non potrai vedere la "
            "pagina per effettuare il login manuale: riavvia senza --headless "
            "per il primo login, poi torna a usare --headless."
        )

    

    disattivati = len(ALL_GROUPS) - len(GROUPS)
    if disattivati:
        print(f"Gruppi disattivati (attivo=false), esclusi dal monitoraggio: {disattivati}")

    print("Gruppi monitorati:")
    for g in GROUPS:
        print(f"  - {g['name']}: {g['url']}")

    alerted_posts = load_alerted_posts()
    print(f"Post già segnalati in sessioni precedenti: {len(alerted_posts)}")

    chats = load_chats()
    print(f"Chat iscritte: {len(chats)}")

    register_telegram_commands()

    worker_count = max(1, min(args.workers, len(GROUPS)))
    print(f"Worker paralleli: {worker_count}")

    driver = build_driver(CHROME_PROFILE, args)
    drivers = [driver]

    # dom: ultimo ID del post in cima per gruppo; graphql: insieme degli ID già visti
    last_seen_ids = {g["url"]: (set() if args.source == "graphql" else None) for g in GROUPS}

    try:
        first_group = GROUPS[0]
        print(f"\nApro il primo gruppo ({first_group['name']})...")
        
        driver.get(build_group_url(first_group["url"]))

        time.sleep(5)
        #select_new_posts(driver)

        if args.login:
            print()
            input("Se necessario, effettua il login a Facebook!")


        print()
        if args.tabs:
            print(f"Monitoraggio avviato in modalità schede: una scheda per gruppo, tutte ricaricate ogni {args.tabs_interval}s.")
        elif args.fixed_interval:
            print(f"Monitoraggio avviato con intervallo fisso di {GROUP_CHECK_DEFAULT_INTERVAL}s per gruppo (algoritmo di priorità disattivato).")
        else:
            print("Monitoraggio avviato con intervallo adattivo per gruppo.")
            print(f"Ogni gruppo parte da {GROUP_CHECK_DEFAULT_INTERVAL}s tra un controllo e il successivo:")
            print(f"  si restringe fino a {GROUP_CHECK_MIN_INTERVAL}s se trova post nuovi di seguito,")
            print(f"  si allarga fino a {GROUP_CHECK_MAX_INTERVAL}s se resta silenzioso.")
        if args.source == "graphql":
            print("Sorgente graphql: ad ogni controllo esamino tutti i post trovati nelle risposte di Facebook.")
        else:
            print("Ad ogni controllo esamino solo il post in cima al feed (posinset=1) del gruppo.")
        print()

        # Gli eventuali worker aggiuntivi partono dopo il login sul profilo
        # principale, così ereditano subito la sessione già autenticata.
        for i in range(1, worker_count):
            profile_dir = clone_chrome_profile(i)
            drivers.append(build_driver(profile_dir, args))

        global LOGIN_RECOVERY_ENABLED
        LOGIN_RECOVERY_ENABLED = ensure_display()
        if not LOGIN_RECOVERY_ENABLED:
            print(
                "Nessuno schermo disponibile (DISPLAY assente): se Facebook chiede "
                "il login riceverai solo l'avviso Telegram, senza finestra di login."
            )

        groups_by_url = {g["url"]: g for g in GROUPS}
        intervals = {g["url"]: GROUP_CHECK_DEFAULT_INTERVAL for g in GROUPS}
        # coda di priorità (next_check_time, group_url): tutti i gruppi
        # partono "dovuti" subito, poi ciascuno si ripianifica in base a
        # quanto si è rivelato attivo. Condivisa tra tutti i worker: un
        # worker libero pesca semplicemente il prossimo gruppo più urgente.
        schedule = [(time.time(), g["url"]) for g in GROUPS]
        heapq.heapify(schedule)

        def start_workers(worker_drivers):
            event = threading.Event()
            if args.tabs:
                # ogni Chrome tiene una scheda per ciascuno dei gruppi che
                # gli spettano (divisione a turno tra i worker)
                started = [
                    threading.Thread(
                        target=tabs_worker_loop,
                        args=(d, GROUPS[i::len(worker_drivers)], chats, alerted_posts, last_seen_ids, args, event),
                        daemon=True,
                    )
                    for i, d in enumerate(worker_drivers)
                ]
            else:
                started = [
                    threading.Thread(
                        target=worker_loop,
                        args=(d, chats, alerted_posts, last_seen_ids, groups_by_url, intervals, schedule, args, event),
                        daemon=True,
                    )
                    for d in worker_drivers
                ]
            for t in started:
                t.start()
            return started, event

        threads, stop_event = start_workers(drivers)

        # I comandi Telegram e il reload delle keyword restano sul thread
        # principale, indipendenti dalla frequenza di controllo dei gruppi.
        while True:
            if LOGIN_REQUESTED.is_set():
                # Ferma tutti i worker e chiude i loro Chrome: il profilo
                # principale deve essere libero per la finestra di login.
                stop_event.set()
                for t in threads:
                    t.join(timeout=60)
                for d in drivers:
                    try:
                        d.quit()
                    except Exception:
                        pass
                drivers = []

                interactive_login(args, chats)

                # Riparte nella modalità originale (headless, senza
                # immagini); i profili dei worker vanno ricopiati perché il
                # nuovo login è solo nel profilo principale.
                drivers = [build_driver(CHROME_PROFILE, args)]
                for i in range(1, worker_count):
                    drivers.append(build_driver(clone_chrome_profile(i, fresh=True), args))
                threads, stop_event = start_workers(drivers)

            try:
                reload_keywords()
                with STATE_LOCK:
                    process_telegram_commands(chats)
            except KeyboardInterrupt:
                raise
            except Exception as e:
                # non deve mai far cadere il processo: un errore qui (es.
                # keywords.json momentaneamente non valido perché in fase
                # di salvataggio, o un problema di rete verso Telegram) non
                # deve fermare il monitoraggio dei gruppi sugli altri thread
                print(f"Errore nel loop comandi Telegram/keyword: {type(e).__name__}: {e}")
            time.sleep(1)

    except KeyboardInterrupt:
        print("\nMonitoraggio terminato.")

    except Exception:
        import traceback
        print("ERRORE FATALE, il monitoraggio si interrompe:")
        traceback.print_exc()
        raise

    finally:
        for d in drivers:
            try:
                d.quit()
            except Exception:
                pass


if __name__ == "__main__":
    main()