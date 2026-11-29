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
import unicodedata
import configparser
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



def load_alerted_posts():
    """Carica da disco gli ID dei post già segnalati in passato."""
    if ALERTED_POSTS_FILE.exists():
        try:
            with open(ALERTED_POSTS_FILE, "r", encoding="utf-8") as f:
                return set(json.load(f))
        except Exception as e:
            print("Impossibile leggere", ALERTED_POSTS_FILE, "->", e)
    return set()


def save_alerted_posts(alerted_posts):
    """Salva su disco l'insieme aggiornato dei post già segnalati."""
    try:
        with open(ALERTED_POSTS_FILE, "w", encoding="utf-8") as f:
            json.dump(sorted(alerted_posts), f, ensure_ascii=False, indent=2)
    except Exception as e:
        print("Impossibile salvare", ALERTED_POSTS_FILE, "->", e)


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
    r"\d+(?:\s+\d+)?\s+(?:[A-ZÀÈÉÌÒÙ][\w'\-]*\s+){1,4}"
    r"·\s*\d+\s*(?:min|h|g|ore|giorni|sett|mese|mesi|anno|anni)\b"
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


def contains_keyword(text, keywords):
    """Restituisce la parola chiave trovata (case-insensitive), oppure None."""
    text_lower = text.lower()
    for keyword in keywords:
        if keyword.lower() in text_lower:
            return keyword
    return None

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
    author = extract_author(header)

    description = clean_description(body)
    if description is None:
        description = body.strip() or text

    post_url, hrefs = extract_post_url(container)

    id_parts = [group_name]
    if author:
        id_parts.append(author)
    id_parts.append(description)
    post_id = " | ".join(id_parts)[:1000]

    return {
        "id": post_id,
        "author": author,
        "text": description,
        "url": post_url,
        "hrefs": hrefs,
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


def read_graphql_bodies(driver, pending):
    """
    Legge dal log di rete le nuove risposte /api/graphql/ e ne recupera il
    corpo via CDP. Se un corpo non è ancora disponibile (risposta in corso)
    l'ID richiesta resta in `pending` e viene ritentato alla lettura
    successiva.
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
        if GRAPHQL_URL_HINT in params.get("response", {}).get("url", ""):
            pending.append(params.get("requestId"))

    bodies = []
    still_pending = []
    for request_id in pending:
        try:
            result = driver.execute_cdp_cmd("Network.getResponseBody", {"requestId": request_id})
        except Exception:
            still_pending.append(request_id)
            continue
        body = result.get("body") or ""
        if result.get("base64Encoded"):
            try:
                body = base64.b64decode(body).decode("utf-8", "replace")
            except Exception:
                continue
        bodies.append(body)
    pending[:] = still_pending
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

        posts[post_id] = {
            "id": f"fb:{post_id}",
            "author": item.get("author"),
            "text": text,
            "url": item.get("url") or f"{group_url.rstrip('/')}/posts/{post_id}",
            "hrefs": [],
            "group_name": group_name,
            "group_url": group_url,
            "creation_time": item.get("creation_time"),
        }
    return list(posts.values())


def get_graphql_posts(driver, group_name, group_url, dump_dir=None):
    """
    Da chiamare subito dopo driver.get(): raccoglie le risposte di rete e
    i JSON incorporati e restituisce i post trovati. Continua a leggere
    il log finché arrivano nuove risposte (il feed è spesso diviso in più
    chiamate), fino a GRAPHQL_WAIT_TIMEOUT.
    """
    payloads = read_embedded_payloads(driver, group_name, dump_dir)
    pending = []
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


def check_group_graphql(driver, group, chats, alerted_posts, seen_ids, dump_dir=None):
    """
    Equivalente di check_group() per --source graphql: invece del solo post
    in cima, esamina tutti i post trovati nelle risposte e processa quelli
    non ancora visti (seen_ids è un set di ID per gruppo). Stessi valori
    di ritorno di check_group(): "new", "same", "failed".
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

    print(f"[{time.strftime('%H:%M:%S')}] [{group_name} : {group_url}] Controllo eseguito (graphql, {len(posts)} post).")

    if not posts:
        print(
            f"  [{group_name}] Nessun post estratto dalle risposte: pagina non caricata, "
            "login scaduto o formato JSON cambiato (usa --graphql-dump per ispezionarlo)."
        )
        return "failed"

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


def send_telegram_message(text, chat_id):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        response = requests.post(
            url,
            data={
                "chat_id": chat_id,
                "text": text,
                "disable_web_page_preview": False,
            },
            timeout=10
        )
        if response.status_code != 200:
            print(f"  Errore invio Telegram ({chat_id}): {response.status_code} - {response.text}")
        else:
            print(f"  Messaggio Telegram inviato correttamente a {chat_id}.")
    except Exception as e:
        print("  Errore invio Telegram:", e)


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
        keyword = contains_keyword(top_post["text"], chat_data.get("keywords", []))
        if not keyword:
            continue

        alert_key = f"{chat_id}|{top_post['id']}"
        if alert_key in alerted_posts:
            continue

        alerted_posts.add(alert_key)
        save_alerted_posts(alerted_posts)
        matched = True

        print()
        print("=" * 60)
        print(f"🚨 {str(keyword).upper()} 🚨")
        print("Chat:", chat_id)
        print("Gruppo:", top_post["group_name"])
        print("Parola:", keyword)
        if top_post["author"]:
            print("Autore:", top_post["author"])
        print("-" * 60)
        print(top_post["text"][:1000])
        print("=" * 60)
        print()

        message_lines = [
            f"🚨 TROVATO: {str(keyword).upper()} 🚨",
            f"Gruppo: {top_post['group_name']}",
            f"Parola: {keyword}",
        ]
        if top_post["author"]:
            message_lines.append(f"Autore: {top_post['author']}")
        message_lines.append("")
        message_lines.append(top_post["text"][:1000])
        message_lines.append("")
        message_lines.append(top_post["url"] or top_post["group_url"])

        send_telegram_message("\n".join(message_lines), chat_id)

    if not matched:
        print("Nessuna keyword trovata!")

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
            print(f"  Errore registrazione comandi Telegram: {response.status_code} - {response.text}")
    except Exception as e:
        print("  Errore registrazione comandi Telegram:", e)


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
        print("  Errore lettura comandi Telegram:", e)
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
    return parser.parse_args()


def clone_chrome_profile(worker_index):
    """
    Ogni istanza Chrome ha bisogno del proprio --user-data-dir: due processi
    non possono condividere la stessa cartella profilo. Duplichiamo quindi il
    profilo principale (già loggato su Facebook) una volta sola per ciascun
    worker aggiuntivo, così partono già autenticati senza rifare il login.
    """
    worker_profile = CHROME_PROFILE.parent / f"{CHROME_PROFILE.name}_worker{worker_index}"
    if not worker_profile.exists():
        print(f"Clono il profilo Chrome per il worker {worker_index} (può volerci qualche minuto)...")
        shutil.copytree(CHROME_PROFILE, worker_profile)
    return worker_profile


def build_driver(profile_dir, args):
    options = Options()

    if args.headless:
        options.add_argument("--headless=new")
        options.add_argument("--disable-gpu")
        options.add_argument("--window-size=1920,1080")

    if sys.platform != "win32":
        # Path fissi del Raspberry Pi: su Windows lasciamo che Selenium
        # trovi da solo Chrome e il chromedriver giusto (Selenium Manager).
        options.binary_location = "/usr/bin/chromium"

    options.add_argument(f"--user-data-dir={profile_dir}")
    options.add_argument("--blink-settings=imagesEnabled=false")

    if args.source == "graphql":
        # abilita il log di rete di Chrome: serve a trovare le risposte
        # /api/graphql/ di cui leggere poi il corpo via CDP
        options.set_capability("goog:loggingPrefs", {"performance": "ALL"})

    if sys.platform != "win32":
        service = Service("/usr/bin/chromedriver")
        driver = webdriver.Chrome(service=service, options=options)
    else:
        driver = webdriver.Chrome(options=options)

    try:
        # Font e media non servono a estrarre il testo del post: li
        # blocchiamo via CDP oltre alle immagini (già disattivate sopra)
        # per alleggerire ulteriormente il caricamento. Non tocchiamo i
        # CSS: senza stile, elementi che Facebook nasconde a video
        # potrebbero risultare "visibili" nel DOM e sporcare il testo
        # estratto da get_top_post().
        driver.execute_cdp_cmd("Network.enable", {})
        driver.execute_cdp_cmd("Network.setBlockedURLs", {
            "urls": [
                "*.woff", "*.woff2", "*.ttf", "*.otf", "*.eot",
                "*.mp4", "*.webm", "*.ogg", "*.mp3", "*.avi", "*.mov",
            ]
        })
    except Exception as e:
        print("Impossibile impostare il blocco extra di font/media via CDP:", e)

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
        # "failed": lascia l'intervallo invariato, non è indicativo
        # dell'attività del gruppo

        intervals[group_url] = interval
        heapq.heappush(schedule, (time.time() + interval, group_url))


def worker_loop(driver, chats, alerted_posts, last_seen_ids, groups_by_url, intervals, schedule, args, stop_event):
    while not stop_event.is_set():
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

        if not args.headless:
            print()
            print("Se necessario, effettua il login a Facebook.")
            time.sleep(10)

        print()
        if args.fixed_interval:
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

        groups_by_url = {g["url"]: g for g in GROUPS}
        intervals = {g["url"]: GROUP_CHECK_DEFAULT_INTERVAL for g in GROUPS}
        # coda di priorità (next_check_time, group_url): tutti i gruppi
        # partono "dovuti" subito, poi ciascuno si ripianifica in base a
        # quanto si è rivelato attivo. Condivisa tra tutti i worker: un
        # worker libero pesca semplicemente il prossimo gruppo più urgente.
        schedule = [(time.time(), g["url"]) for g in GROUPS]
        heapq.heapify(schedule)

        stop_event = threading.Event()
        threads = [
            threading.Thread(
                target=worker_loop,
                args=(d, chats, alerted_posts, last_seen_ids, groups_by_url, intervals, schedule, args, stop_event),
                daemon=True,
            )
            for d in drivers
        ]
        for t in threads:
            t.start()

        # I comandi Telegram e il reload delle keyword restano sul thread
        # principale, indipendenti dalla frequenza di controllo dei gruppi.
        while True:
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