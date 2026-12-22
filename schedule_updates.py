"""Schedule-Updates Bot"""

import re
import sys
import time
import random
import json
import hashlib
import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from html import unescape
from html.parser import HTMLParser
from pathlib import Path

import discord
import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# UTF-8 sicherstellen (auf Ubuntu-Servern kann stdout ohne LANG auf ASCII stehen)
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


# ─── Logging ─────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("Schedule-Updates")
logging.getLogger("discord").setLevel(logging.ERROR)


# ─── Konfiguration ───────────────────────────────────────────────────────────

CONFIG_PATH = Path(__file__).parent / "config.json"
PING_REPLY_MESSAGE = "Bei Fragen wende dich bitte an das Moderationsteam."


def load_config() -> dict:
    """Lädt die zentrale Konfiguration aus config.json."""
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


@dataclass
class SeitenInfo:
    """Metadaten einer Vertretungsplan-Seite."""
    datum: str = ""
    tagesnachricht: str = ""


# ─── Konstanten ──────────────────────────────────────────────────────────────

FACH_NAMEN: dict[str, str] = {
    "bi":    "Biologie",
    "ch":    "Chemie",
    "de":    "Deutsch",
    "ek":    "Erdkunde",
    "en":    "Englisch",
    "eth":   "Ethik",
    "fr":    "Französisch",
    "ge":    "Geschichte",
    "if":    "Informatik",
    "ku":    "Kunst",
    "kf":    "Klassenstunde",
    "la":    "Latein",
    "lrs":   "LRS-Förderung",
    "ma":    "Mathematik",
    "mu":    "Musik",
    "nw":    "Naturwissenschaften",
    "pb":    "Pol. Bildung",
    "ph":    "Physik",
    "pw":    "PoWi",
    "re":    "Religion",
    "rev":   "Ev. Religion",
    "rek":   "Kath. Religion",
    "sp":    "Sport",
    "sn":    "Spanisch",
    "wn":    "Wahlunterricht",
}

ART_LABEL: dict[str, str] = {
    "fällt aus":        "Entfall",
    "vertretung":       "Vertretung",
    "statt-vertretung": "Statt-Vertretung",
    "neuer raum":       "Raumänderung",
    "gesamte klasse":   "Neuer Lehrer",
    "eigenarbeit":      "Eigenarbeit",
    "verlegt":          "Verlegt",
}

WPU_FACH_PATTERN = re.compile(r"[wW]\d+-[A-Za-z]+", re.IGNORECASE)


def _extract_wpu_key(fach_raw: str) -> str | None:
    """Extrahiert den WPU-Kurs-Schlüssel aus dem Fach-Feld (z.B. 'w1-ma' aus '~~w1-ma~~->w1-ph').

    Gibt den normalisierten Schlüssel in Kleinbuchstaben zurück oder None.
    """
    fach_clean = re.sub(r"~~(.+?)~~->(.+)", r"\2", fach_raw)
    fach_clean = re.sub(r"~~(.+?)~~", r"\1", fach_clean).strip()
    m = WPU_FACH_PATTERN.search(fach_clean)
    return m.group(0).lower() if m else None


def split_wpu_entries(
    entries: list[dict],
) -> tuple[list[dict], dict[str, list[dict]]]:
    """Trennt Einträge in normale und WPU-Einträge.

    Returns:
        (normale_entries, wpu_dict) wobei wpu_dict = {wpu_key: [entries]}
    """
    normale: list[dict] = []
    wpu: dict[str, list[dict]] = {}
    for entry in entries:
        wpu_key = _extract_wpu_key(entry.get("Fach", ""))
        if wpu_key:
            wpu.setdefault(wpu_key, []).append(entry)
        else:
            normale.append(entry)
    return normale, wpu


# ─── Lehrer-Verzeichnis ─────────────────────────────────────────────────────

class LehrerVerzeichnis:
    """Kapselt das Kürzel-zu-Name-Mapping mit lokalem JSON-Cache.

    Die Lehrerliste wird von der Moodle-Seite heruntergeladen und als
    lehrer.json gespeichert. Aktualisiert wird immer am 1. Januar und
    1. Juni – d.h. wenn seit dem letzten Download ein Stichtag lag.
    """

    # Stichtage, an denen die Lehrerliste aktualisiert wird (Tag, Monat)
    _STICHTAGE: list[tuple[int, int]] = [(1, 1), (1, 6)]

    def __init__(self, cache_pfad: Path) -> None:
        self._cache_pfad = cache_pfad
        self._daten: dict[str, str] = {}

    def __len__(self) -> int:
        return len(self._daten)

    # --- Öffentliche API ---------------------------------------------------

    def aktualisieren(self, session: requests.Session, url: str) -> None:
        """Lädt die Lehrerliste – aus dem Cache oder frisch von Moodle."""
        if self._cache_ist_aktuell():
            self._aus_cache_laden()
        else:
            self._von_moodle_laden(session, url)
            self._in_cache_speichern()

    def name(self, kuerzel: str) -> str:
        """Löst ein Lehrerkürzel in den vollen Namen auf."""
        if not kuerzel:
            return ""
        return self._daten.get(kuerzel, kuerzel)

    def kurzname(self, kuerzel: str) -> str:
        """Löst Kürzel auf mit Hr./Fr. aber ohne Dr. für kompakte Darstellung."""
        vollname = self._daten.get(kuerzel, "")
        if not vollname:
            return kuerzel
        # Akademischen Titel bei der kompakten Darstellung auslassen.
        return re.sub(r"^(Hr\.|Fr\.)\s*Dr\.\s*", r"\1 ", vollname).strip()

    # --- Cache-Verwaltung --------------------------------------------------

    def _cache_ist_aktuell(self) -> bool:
        """Prüft ob die Cache-Datei existiert und kein Stichtag dazwischen lag."""
        if not self._cache_pfad.exists():
            return False
        try:
            with self._cache_pfad.open("r", encoding="utf-8") as f:
                daten = json.load(f)
            gespeichert = datetime.fromisoformat(daten.get("_gespeichert_am", ""))
            heute = datetime.now(timezone.utc)

            # Prüfen ob ein Stichtag (1.1. oder 1.6.) zwischen Speicherdatum und heute liegt
            if self._stichtag_ueberschritten(gespeichert, heute):
                log.info("Stichtag seit letztem Download überschritten – Aktualisierung nötig.")
                return False

            log.info("Lehrer-Cache aktuell (gespeichert am %s) – verwende Cache.", gespeichert.strftime("%d.%m.%Y"))
            return True
        except (json.JSONDecodeError, KeyError, ValueError):
            log.warning("Lehrer-Cache beschädigt, wird neu heruntergeladen.")
            return False

    @classmethod
    def _stichtag_ueberschritten(cls, von: datetime, bis: datetime) -> bool:
        """Prüft ob zwischen `von` und `bis` ein Stichtag (1.1. oder 1.6.) liegt."""
        for jahr in range(von.year, bis.year + 1):
            for tag, monat in cls._STICHTAGE:
                stichtag = datetime(jahr, monat, tag, tzinfo=timezone.utc)
                if von < stichtag <= bis:
                    return True
        return False

    def _aus_cache_laden(self) -> None:
        """Lädt die Lehrerliste aus der lokalen JSON-Datei."""
        with self._cache_pfad.open("r", encoding="utf-8") as f:
            daten = json.load(f)
        # Metadaten-Schlüssel herausfiltern
        self._daten = {k: v for k, v in daten.items() if not k.startswith("_")}
        log.info("Lehrerliste aus Cache geladen: %d Einträge", len(self._daten))

    def _in_cache_speichern(self) -> None:
        """Speichert die aktuelle Lehrerliste als JSON-Datei."""
        ausgabe = {
            "_gespeichert_am": datetime.now(timezone.utc).isoformat(),
            "_hinweis": "Automatisch generiert – nicht manuell bearbeiten.",
            **dict(sorted(self._daten.items())),
        }
        self._cache_pfad.parent.mkdir(parents=True, exist_ok=True)
        with self._cache_pfad.open("w", encoding="utf-8") as f:
            json.dump(ausgabe, f, ensure_ascii=False, indent=2)
        log.info(
            "Lehrerliste in %s gespeichert: %d Einträge",
            self._cache_pfad.name, len(self._daten),
        )

    # --- Moodle-Download ---------------------------------------------------

    def _von_moodle_laden(self, session: requests.Session, url: str) -> None:
        """Lädt die Lehrer-Übersichtsseite und baut das Kürzel->Name-Dict auf."""
        try:
            resp = session.get(url, timeout=30, verify=True)
            resp.raise_for_status()
            resp.encoding = "utf-8"

            # Jede Tabellenzeile hat: <h6>Nr</h6> ... <h6>Name</h6> ... <h6>Kürzel</h6> ...
            rows = re.findall(r"<tr[^>]*>(.*?)</tr>", resp.text, re.DOTALL)
            for row in rows:
                cells = re.findall(r"<h6>(.*?)</h6>", row, re.DOTALL)
                # cells: [Nr, Name, Kürzel, Fächer, E-Mail]
                if len(cells) >= 3:
                    # HTML-Tags entfernen (z.B. <br>, <span>)
                    name = re.sub(r"<[^>]+>", "", cells[1]).strip()
                    kuerzel = re.sub(r"<[^>]+>", "", cells[2]).strip()
                    if kuerzel and name and kuerzel != "Kürzel":
                        self._daten[kuerzel] = name

            log.info("Lehrerliste von Moodle geladen: %d Einträge", len(self._daten))
        except requests.RequestException as e:
            log.warning("Lehrerliste konnte nicht geladen werden: %s", e)
            # Fallback: alten Cache verwenden, falls vorhanden
            if self._cache_pfad.exists():
                log.info("Verwende veralteten Cache als Fallback.")
                self._aus_cache_laden()


# ─── Untis HTML-Parser ──────────────────────────────────────────────────────

class UntisParser(HTMLParser):
    """Parst Untis-Vertretungsplan-HTML: extrahiert nur die mon_list-Tabelle."""

    def __init__(self) -> None:
        super().__init__()
        self.tables: list[list[list[str]]] = []
        self._in_target_table = False
        self._in_row = False
        self._in_cell = False
        self._current_table: list[list[str]] = []
        self._current_row: list[str] = []
        self._current_cell = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attrs_dict = dict(attrs)
        if tag == "table":
            if "mon_list" in attrs_dict.get("class", ""):
                self._in_target_table = True
                self._current_table = []
        elif tag == "tr" and self._in_target_table:
            self._in_row = True
            self._current_row = []
        elif tag in ("td", "th") and self._in_row:
            self._in_cell = True
            self._current_cell = ""
        elif tag in ("s", "del", "strike") and self._in_cell:
            self._current_cell += "~~"
        elif tag == "br" and self._in_cell:
            self._current_cell += "\n"

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ("s", "del", "strike") and self._in_cell:
            self._current_cell += "~~"
        elif tag in ("td", "th") and self._in_cell:
            self._in_cell = False
            text = self._current_cell.strip()
            # &nbsp; (\xa0) als leer behandeln
            if text == "\xa0" or not text:
                text = ""
            # Unicode-Pfeile und Sonderzeichen normalisieren
            text = text.replace("\u2192", "->").replace("\u2190", "<-")
            text = text.replace("\u21d2", "->").replace("\u2794", "->")
            text = text.replace("\u00a0", " ")  # geschütztes Leerzeichen
            text = re.sub(r"&[a-zA-Z]+;", "", text)  # verbleibende HTML-Entities
            self._current_row.append(text)
        elif tag == "tr" and self._in_row:
            self._in_row = False
            if self._current_row:
                self._current_table.append(self._current_row)
        elif tag == "table" and self._in_target_table:
            self._in_target_table = False
            if self._current_table:
                self.tables.append(self._current_table)

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._current_cell += data


# ─── HTML-Extraktion ─────────────────────────────────────────────────────────

def parse_tables(html: str) -> list[list[list[str]]]:
    parser = UntisParser()
    parser.feed(html)
    return parser.tables


def parse_date(html: str) -> str:
    """Extrahiert das Datum aus dem mon_title-Div (z.B. '20.3.2026 Freitag')."""
    m = re.search(r'class="mon_title"[^>]*>\s*(.+?)\s*<', html)
    return m.group(1).strip() if m else ""


def parse_tagesnachricht(html: str) -> str:
    """Extrahiert den allgemeinen Nachrichtentext aus 'Nachrichten zum Tag'."""
    m = re.search(
        r"<table[^>]*class=[\"']info[\"'][^>]*>.*?Nachrichten\s+zum\s+Tag.*?</table>",
        html,
        re.DOTALL | re.IGNORECASE,
    )
    if not m:
        return ""

    table_text = re.sub(r"</tr\s*>", "\n", m.group(0), flags=re.IGNORECASE)
    table_text = re.sub(r"<br\s*/?>", "\n", table_text, flags=re.IGNORECASE)
    table_text = re.sub(r"<[^>]+>", "", table_text)
    table_text = unescape(table_text).replace("\xa0", " ")

    lines_raw = [re.sub(r"\s+", " ", line).strip() for line in table_text.splitlines()]
    lines = [line for line in lines_raw if line]

    filtered: list[str] = []
    skip_next_line = False
    for line in lines:
        if skip_next_line:
            skip_next_line = False
            continue

        lower_line = line.lower()
        if "nachrichten zum tag" in lower_line:
            continue

        if lower_line.startswith("betroffene klassen"):
            if ":" not in line and len(line.split()) <= 3:
                skip_next_line = True
            continue

        filtered.append(line)

    return " ".join(filtered).strip()


def extract_page_info(html: str) -> SeitenInfo:
    """Extrahiert Metadaten der Seite (Datum, Tagesnachricht)."""
    return SeitenInfo(
        datum=parse_date(html),
        tagesnachricht=parse_tagesnachricht(html),
    )


def extract_entries_for_class(
    html: str, target_class: str, match_terms: list[str] | None = None,
) -> list[dict]:
    """Sucht in der mon_list-Tabelle nach Zeilen, die die Zielklasse enthalten."""
    tables = parse_tables(html)
    results: list[dict] = []
    pattern = _build_class_pattern(target_class, match_terms)
    for table in tables:
        if not table:
            continue
        # Erste Zeile als Header nutzen (Klasse(n), Stunde, Fach, Raum, Art, (Lehrer), Text)
        header = table[0]
        for row in table[1:]:
            # Nur die erste Spalte (Klasse) prüfen, nicht die ganze Zeile
            if row and pattern.search(row[0]):
                entry = {
                    (header[i] if i < len(header) else f"Spalte_{i}"): cell
                    for i, cell in enumerate(row)
                }
                results.append(entry)

    # Nach Stunde sortieren (z.B. "1", "3 - 4", "6")
    def _stunden_key(e: dict) -> int:
        s = e.get("Stunde", "0")
        m = re.match(r"(\d+)", s)
        return int(m.group(1)) if m else 0

    results.sort(key=_stunden_key)
    return results


def _build_class_pattern(target_class: str, match_terms: list[str] | None = None) -> re.Pattern:
    begriffe = match_terms or [target_class]
    escaped_terms = [
        r"(?<!\d)" + re.escape(begriff) + r"(?!\w)"
        for begriff in begriffe
        if begriff
    ]
    return re.compile("|".join(escaped_terms), re.IGNORECASE)


# ─── Moodle-Client ───────────────────────────────────────────────────────────

class MoodleClient:
    """Kapselt Login, Session-Verwaltung und Seitenabruf."""

    def __init__(self, login_url: str, user: str, password: str, proxy: str = "") -> None:
        self._login_url = login_url
        self._user = user
        self._password = password
        self._session = requests.Session()
        if proxy:
            self._session.trust_env = False
            self._session.proxies.update({"http": proxy, "https": proxy})
        self._session.headers.update({
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) VplanChecker/1.0",
        })

    def login(self) -> bool:
        """Meldet sich bei Moodle an und speichert den Session-Cookie."""
        try:
            # Login-Seite abrufen, um den logintoken zu bekommen
            resp = self._session.get(self._login_url, timeout=30, verify=True)
            resp.raise_for_status()

            # logintoken aus dem Formular extrahieren
            match = re.search(r'name="logintoken"\s+value="([^"]+)"', resp.text)
            token = match.group(1) if match else ""

            # Login-Daten absenden
            login_data = {
                "username": self._user,
                "password": self._password,
                "logintoken": token,
            }
            resp = self._session.post(
                self._login_url, data=login_data, timeout=30, verify=True,
            )
            resp.raise_for_status()

            # Prüfen ob Login erfolgreich war (kein Redirect zurück zur Login-Seite)
            if "login/index.php" in resp.url and "loginerrors" in resp.text:
                log.error("Login fehlgeschlagen! Benutzername oder Kennwort falsch.")
                return False

            log.info("Login erfolgreich ✓")
            return True
        except requests.RequestException as e:
            log.error("Login-Fehler: %s", e)
            return False

    def fetch_page(self, url: str) -> str | None:
        """Ruft eine Moodle-Seite ab. Loggt sich neu ein, falls die Session abgelaufen ist."""
        try:
            resp = self._session.get(url, timeout=30, verify=True)
            resp.raise_for_status()
            resp.encoding = "utf-8"  # Untis-Seiten sind UTF-8, requests erkennt das nicht immer

            # Prüfen ob Session abgelaufen ist
            if self._is_session_expired(resp.text):
                log.warning("Session abgelaufen, melde mich neu an...")
                if not self.login():
                    return None
                # Seite erneut abrufen
                resp = self._session.get(url, timeout=30, verify=True)
                resp.raise_for_status()
                resp.encoding = "utf-8"
                if self._is_session_expired(resp.text):
                    log.error("Auch nach erneutem Login kein Zugriff auf %s", url)
                    return None

            return resp.text
        except requests.RequestException as e:
            log.error("Fehler beim Abrufen von %s: %s", url, e)
            return None

    @property
    def session(self) -> requests.Session:
        return self._session

    @staticmethod
    def _is_session_expired(html: str) -> bool:
        """Prüft ob die Antwort eine Login-Seite ist (= Session abgelaufen)."""
        return "login/index.php" in html or '<form id="login"' in html


# ─── Formatierung ────────────────────────────────────────────────────────────

class EntryFormatter:
    """Formatiert Vertretungsplan-Einträge für Terminal und Discord."""

    def __init__(self, lehrer: LehrerVerzeichnis, target_class: str) -> None:
        self._lehrer = lehrer
        self._target_class = target_class

    # --- Hilfs-Methoden (Änderungs-Markup) --------------------------------

    def _format_change(self, text: str, *, is_lehrer: bool = False) -> str:
        """Wandelt ~~alt~~->neu in lesbares Format um fuer Terminal."""
        if is_lehrer:
            # Lehrer: überall ausgeschrieben darstellen
            m = re.match(r"~~(.+?)~~->(.+)", text)
            if m:
                alt = self._lehrer.name(m.group(1).strip())
                neu = self._lehrer.name(m.group(2).strip())
                return f"{alt} -> {neu}"
            # ~~Alt~~ (nur entfällt)
            m = re.match(r"~~(.+?)~~$", text)
            if m:
                alt = self._lehrer.name(m.group(1).strip())
                return alt
            return self._lehrer.name(text.strip())
        # Nicht-Lehrer: einfache Pfeile
        text = re.sub(r"~~(.+?)~~->(.+)", r"\1 -> \2", text)
        text = re.sub(r"~~(.+?)~~", r"[entf. \1]", text)
        return text

    def _format_lehrer_discord(self, text: str) -> str:
        """Formatiert Lehrer-Kürzel fuer Discord - nur volle Namen."""
        # ~~Alt~~->Neu
        m = re.match(r"~~(.+?)~~->(.+)", text)
        if m:
            alt = self._lehrer.name(m.group(1))
            neu = self._lehrer.name(m.group(2))
            return f"~~{alt}~~ -> **{neu}**"
        # ~~Alt~~ (nur entfällt)
        m = re.match(r"~~(.+?)~~$", text)
        if m:
            return f"~~{self._lehrer.name(m.group(1))}~~"
        # Nur Kürzel ohne Änderung
        return f"**{self._lehrer.name(text.strip())}**"

    @staticmethod
    def _format_fach_discord(text: str) -> str:
        """Formatiert Fach-Änderungen fuer Discord."""
        m = re.match(r"~~(.+?)~~->(.+)", text)
        if m:
            return f"~~{m.group(1)}~~ -> **{m.group(2)}**"
        m = re.match(r"~~(.+?)~~$", text)
        if m:
            return f"~~{m.group(1)}~~"
        return f"**{text}**"

    @staticmethod
    def _format_raum_discord(text: str) -> str:
        """Formatiert Raum-Änderungen fuer Discord."""
        if not text or text == "---":
            return "---"
        m = re.match(r"~~(.+?)~~->(.+)", text)
        if m:
            return f"~~{m.group(1)}~~ -> **{m.group(2)}**"
        return text

    @staticmethod
    def _get_art_label(art: str) -> str:
        return ART_LABEL.get(art.lower().strip(), art)

    @staticmethod
    def _fach_ausschreiben(text: str) -> str:
        """Löst Fach-Kürzel auch innerhalb gemischter Texte auf.

        Beispiele:
        - "[Ge]" -> "Geschichte"
        - "Ek->De" -> "Erdkunde->Deutsch"
        - "[entf. De]" -> "Deutsch"
        - "ITG Med" bleibt unverändert, wenn kein Kürzel bekannt ist.
        """
        if not text:
            return text

        # Darstellungsreste entfernen: [Ge], [entf. De] -> Ge / De
        text = text.strip()
        if text.startswith("[") and text.endswith("]"):
            text = text[1:-1].strip()
        text = re.sub(r"^entf\.\s*", "", text, flags=re.IGNORECASE)

        def _ersetze_token(match: re.Match[str]) -> str:
            token = match.group(0)
            token_lower = token.lower()
            fachname = FACH_NAMEN.get(token_lower)
            if fachname:
                return fachname
            # Wahlpflicht-Kürzel mit führendem "w" konsistent groß darstellen (z.B. w1 -> W1, wpu -> Wpu)
            if re.fullmatch(r"[wW][A-Za-z0-9]{1,3}", token):
                return f"W{token[1:]}"
            return token

        return re.sub(r"\b[A-Za-z][A-Za-z0-9]{1,3}\b", _ersetze_token, text)

    @staticmethod
    def _raum_kuerzen(raum: str) -> str:
        """Entfernt Buchstaben-Prefix vor Raumnummern (Mu017 -> 017, In137 -> 137)."""
        if not raum or raum == "---":
            return raum
        return re.sub(r"^[A-Za-z]+(?=\d)", "", raum)

    @staticmethod
    def _ist_entfall(art: str) -> bool:
        return art.lower().strip() == "fällt aus"

    @staticmethod
    def _embed_farbe() -> int:
        """Wählt eine zufällige, bunte Embed-Farbe für Vertretungen."""
        palette = [
            0x3498DB,  # Blau
            0x2ECC71,  # Grün
            0xF39C12,  # Orange
            0x9B59B6,  # Violett
            0x1ABC9C,  # Türkis
            0xE67E22,  # Dunkelorange
            0x16A085,  # Petrol
            0x2980B9,  # Sattes Blau
            0x8E44AD,  # Dunkelviolett
            0x27AE60,  # Waldgrün
            0xF1C40F,  # Gelb
            0xD35400,  # Rostorange
            0x00B894,  # Mint
            0x00CEC9,  # Aqua
            0x6C5CE7,  # Indigo
            0xE84393,  # Pink
            0xFD79A8,  # Hellpink
            0x74B9FF,  # Himmelblau
            0x55EFC4,  # Pastellmint
            0xA29BFE,  # Lavendel
        ]
        return random.choice(palette)

    # --- Terminal-Ausgabe -------------------------------------------------

    def format_terminal(self, entries: list[dict], label: str) -> str:
        """Formatiert die gefundenen Einträge als lesbaren Text fuer Terminal."""
        if not entries:
            return f"  {label}: Keine Vertretungen für {self._target_class}\n"

        lines: list[str] = [
            f"  {label} - {len(entries)} {'Eintrag' if len(entries) == 1 else 'Einträge'} für {self._target_class}",
            "=" * 55,
        ]
        for i, entry in enumerate(entries, 1):
            art = entry.get("Art", "")
            art_label = self._get_art_label(art)
            stunde = entry.get("Stunde", "?")
            fach = self._format_change(entry.get("Fach", ""))
            fach = self._fach_ausschreiben(fach)
            raum = self._raum_kuerzen(self._format_change(entry.get("Raum", "")))
            lehrer = self._format_change(entry.get("(Lehrer)", ""), is_lehrer=True)
            text = self._fach_ausschreiben(entry.get("Text", ""))
            entfall = self._ist_entfall(art)

            lines.append(f"  {i}. Std {stunde} | {art_label}")
            if entfall:
                lines.append(f"     Fach: {fach}")
            else:
                lines.append(f"     Fach: {fach:<12}  Raum: {raum}")
            lines.append(f"     Lehrer: {lehrer}")
            if text:
                lines.append(f"     Info: {text}")
            lines.append("-" * 55)

        return "\n".join(lines)

    # --- Discord-Embed ----------------------------------------------------

    def format_discord_embed(
        self, entries: list[dict], label: str, page_info: SeitenInfo | None = None,
    ) -> dict:
        """Erstellt ein Discord-Embed im Stil des Original-Vertretungsplans."""
        datum = page_info.datum if page_info else ""
        title = f"{datum} – {self._target_class}" if datum else f"{label} – {self._target_class}"

        if not entries:
            return {
                "title": title,
                "description": "Keine Vertretungen vorhanden.",
                "color": 0xE74C3C,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "footer": {"text": "Discord Schedule Alerts"},
            }

        desc_lines: list[str] = [
            f"**{len(entries)} {'Vertretung' if len(entries) == 1 else 'Vertretungen'}**",
        ]

        for entry in entries:
            stunde = entry.get("Stunde", "?")
            fach_raw = entry.get("Fach", "")
            raum_raw = entry.get("Raum", "")
            art = entry.get("Art", "")
            lehrer_raw = entry.get("(Lehrer)", "")
            text = self._fach_ausschreiben(entry.get("Text", ""))

            art_label = self._get_art_label(art)

            fach_clean = re.sub(r"~~(.+?)~~->(.+)", r"\1->\2", fach_raw)
            fach_clean = re.sub(r"~~(.+?)~~", r"[\1]", fach_clean)
            fach_clean = self._fach_ausschreiben(fach_clean)
            entfall = self._ist_entfall(art)

            rm = re.match(r"~~.+~~->(.+)", raum_raw)
            raum_clean = rm.group(1) if rm else re.sub(r"~~(.+?)~~", r"\1", raum_raw)
            if not raum_clean or raum_clean == "---":
                raum_clean = "---"
            raum_clean = self._raum_kuerzen(raum_clean)

            lm = re.match(r"~~(.+?)~~->(.+)", lehrer_raw)
            if lm:
                alt = self._lehrer.name(lm.group(1))
                neu = self._lehrer.name(lm.group(2))
                lehrer_clean = f"{alt}->{neu}"
            else:
                lm2 = re.match(r"~~(.+?)~~$", lehrer_raw)
                if lm2:
                    alt = self._lehrer.name(lm2.group(1).strip())
                    lehrer_clean = alt
                else:
                    lehrer_clean = self._lehrer.name(lehrer_raw.strip())

            desc_lines.append(f"\n**{stunde}. Stunde** · {art_label}")
            if entfall:
                desc_lines.append(f"> Fach: **{fach_clean}**")
            else:
                desc_lines.append(f"> Fach: **{fach_clean}** · Raum: **{raum_clean}**")
            desc_lines.append(f"> Lehrer: **{lehrer_clean}**")
            if text:
                desc_lines.append(f"> *{text}*")

        return {
            "title": title,
            "description": "\n".join(desc_lines)[:4096],
            "color": self._embed_farbe(),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "footer": {"text": "Discord Schedule Alerts"},
        }


# ─── Discord-Versand ─────────────────────────────────────────────────────────

def send_discord_embed(
    token: str, channel_id: int, embed: dict, rolle_id: int | str = 0,
) -> str | None:
    """Sendet ein Embed in einen Discord-Channel per Bot-API."""
    if not token or not channel_id:
        return None
    url = f"https://discord.com/api/v10/channels/{channel_id}/messages"
    headers = {
        "Authorization": f"Bot {token}",
        "Content-Type": "application/json",
    }
    payload: dict = {"embeds": [embed]}
    if rolle_id:
        if isinstance(rolle_id, str) and rolle_id in ("@everyone", "@here"):
            payload["content"] = rolle_id
            payload["allowed_mentions"] = {"parse": ["everyone"]}
        else:
            payload["content"] = f"<@&{rolle_id}>"
    try:
        resp = requests.post(
            url, json=payload, headers=headers, timeout=15,
        )
        if resp.status_code in (200, 201):
            log.info("Discord-Nachricht an Channel %s gesendet ✓", channel_id)
            return str(resp.json().get("id", "")) or None
        elif resp.status_code == 429:
            retry_after = resp.json().get("retry_after", 1.0)
            log.warning("Rate-Limit erreicht, warte %.1fs ...", retry_after)
            time.sleep(retry_after)
            # Einmal wiederholen
            resp = requests.post(
                url, json=payload, headers=headers, timeout=15,
            )
            if resp.status_code in (200, 201):
                log.info("Discord-Nachricht an Channel %s gesendet ✓", channel_id)
                return str(resp.json().get("id", "")) or None
        else:
            log.warning("Discord-Antwort: %s %s", resp.status_code, resp.text[:200])
    except requests.RequestException as e:
        log.error("Discord-Fehler: %s", e)
    return None


def edit_discord_embed(token: str, channel_id: int, message_id: str, embed: dict) -> bool:
    """Bearbeitet eine bestehende Discord-Nachricht und ersetzt das Embed."""
    if not token or not channel_id or not message_id:
        return False
    url = f"https://discord.com/api/v10/channels/{channel_id}/messages/{message_id}"
    headers = {
        "Authorization": f"Bot {token}",
        "Content-Type": "application/json",
    }
    payload = {"embeds": [embed]}
    try:
        resp = requests.patch(url, json=payload, headers=headers, timeout=15)
        if resp.status_code == 200:
            return True
        if resp.status_code == 429:
            retry_after = resp.json().get("retry_after", 1.0)
            log.warning("Rate-Limit beim Editieren, warte %.1fs ...", retry_after)
            time.sleep(retry_after)
            resp = requests.patch(url, json=payload, headers=headers, timeout=15)
            return resp.status_code == 200
        log.warning("Discord-Edit-Antwort: %s %s", resp.status_code, resp.text[:200])
    except requests.RequestException as e:
        log.error("Discord-Edit-Fehler: %s", e)
    return False


# ─── Hash-Berechnung ─────────────────────────────────────────────────────────

def compute_hash(entries: list[dict]) -> str:
    """Erzeugt einen Hash über die Einträge, um Änderungen zu erkennen."""
    return hashlib.md5(json.dumps(entries, sort_keys=True).encode()).hexdigest()


def compute_embed_content_hash(embed: dict) -> str:
    """Erzeugt einen Hash über den Embed-Inhalt ohne Timestamp/Footer.

    Damit werden Duplikate erkannt, selbst wenn sich nur die Uhrzeit
    im Footer geändert hat.
    """
    relevante_felder = {
        "title": embed.get("title", ""),
        "description": embed.get("description", ""),
    }
    return hashlib.md5(json.dumps(relevante_felder, sort_keys=True).encode()).hexdigest()


# ─── Checker (Hauptschleife) ─────────────────────────────────────────────────

class VertretungsplanChecker:
    """Orchestriert den zyklischen Abruf und Versand der Vertretungspläne.

    Iteriert über ALLE Klassen aus config.json und sendet Embeds
    per Bot-API in die jeweiligen Channels.
    """

    # Kleine Pause zwischen Discord-Nachrichten um Rate-Limits zu vermeiden
    _SEND_DELAY = 0.4

    _HASH_CACHE_PATH = Path(__file__).parent / "checker_cache.json"
    _MESSAGE_CACHE_PATH = Path(__file__).parent / "checker_message_cache.json"
    _MORGEN_SENT_CACHE_PATH = Path(__file__).parent / "checker_morgen_sent_cache.json"
    _SENT_CONTENT_CACHE_PATH = Path(__file__).parent / "checker_sent_content_cache.json"

    def __init__(self, config: dict) -> None:
        self._cfg = config
        self._client = MoodleClient(
            login_url=config.get("login_url", ""),
            user=config.get("moodle_user", ""),
            password=config.get("moodle_pass", ""),
            proxy=config.get("moodle_proxy", ""),
        )
        cache_pfad = Path(__file__).parent / config.get("lehrer_cache_pfad", "lehrer.json")
        self._lehrer = LehrerVerzeichnis(cache_pfad)
        self._last_hashes: dict[str, str] = self._load_hash_cache()
        self._last_message_ids: dict[str, str] = self._load_message_cache()
        self._last_morgen_sent_hashes: dict[str, str] = self._load_morgen_sent_cache()
        self._last_sent_content_hashes: dict[str, str] = self._load_sent_content_cache()
        self._first_run = not bool(self._last_hashes) and not bool(self._last_message_ids)
        self._bot_user_id: str | None = None
        self._morgen_page_info: SeitenInfo | None = None

    def start(self) -> None:
        if not self._cfg.get("moodle_user") or not self._cfg.get("moodle_pass"):
            log.error("moodle_user oder moodle_pass ist nicht gesetzt!")
            return

        while not self._client.login():
            retry_delay = max(60, self._cfg.get("check_interval", 300))
            log.warning("Schulportal-Login fehlgeschlagen – neuer Versuch in %ds.", retry_delay)
            # Keep the process and Discord session alive during portal outages.
            time.sleep(retry_delay)

        self._lehrer.aktualisieren(
            self._client.session, self._cfg.get("lehrer_url", ""),
        )
        self._log_startup()
        self._loop()

    def _log_startup(self) -> None:
        klassen = [ziel["display_name"] for ziel in self._iter_class_targets()]
        log.info(
            "Schedule-Updates gestartet (%d Klassen, Intervall %ds)",
            len(klassen), self._cfg.get("check_interval", 300),
        )
        token = self._cfg.get("checker_token", "")
        if token:
            log.info("Discord Bot-API aktiv")
        else:
            log.warning("Kein gültiger checker_token – Discord-Versand deaktiviert")

    def _loop(self) -> None:
        while True:
            log.info("── Prüfe Vertretungsplan ──")
            seiten = self._cfg.get("seiten", {})
            seiten_sortiert = sorted(seiten.items(), key=lambda x: 0 if x[0].lower() == "morgen" else 1)
            for label, url in seiten_sortiert:
                self._check_seite(label.upper(), url)
            self._first_run = False
            self._save_hash_cache()
            self._save_message_cache()
            self._save_morgen_sent_cache()
            self._save_sent_content_cache()
            log.info(
                "Nächster Check in %d Sekunden...",
                self._cfg.get("check_interval", 300),
            )
            time.sleep(self._cfg.get("check_interval", 300))

    def _check_seite(self, label: str, url: str) -> None:
        """Prüft eine Seite (HEUTE/MORGEN) für alle Klassen auf Änderungen."""
        html = self._client.fetch_page(url)
        if not html:
            log.warning("Konnte %s-Plan nicht abrufen", label)
            return

        page_info = extract_page_info(html)
        token = self._cfg.get("checker_token", "")
        channel_key = "channel_heute" if label == "HEUTE" else "channel_morgen"

        if label == "MORGEN":
            self._morgen_page_info = page_info

        self._handle_tagesnachricht(label, token, page_info)

        wpu_kurse = self._cfg.get("wpu_kurse", {})

        for class_target in self._iter_class_targets():
            klasse = class_target["display_name"]
            kfg = class_target["config"]
            match_terms = class_target["match_terms"]
            all_entries = extract_entries_for_class(html, klasse, match_terms)
            normale_entries, wpu_entries = split_wpu_entries(all_entries)

            hash_key = f"{label}:{klasse}"
            current_hash = compute_hash(all_entries)
            changed = current_hash != self._last_hashes.get(hash_key, "")
            self._last_hashes[hash_key] = current_hash

            # Terminal: nur anzeigen wenn es Einträge gibt
            if normale_entries:
                formatter = EntryFormatter(self._lehrer, klasse)
                print("\n" + formatter.format_terminal(normale_entries, label))
            for wpu_key, wpu_list in wpu_entries.items():
                formatter = EntryFormatter(self._lehrer, f"{klasse} ({wpu_key.upper()})")
                print("\n" + formatter.format_terminal(wpu_list, label))

            # Discord: WPU-Einträge separat in WPU-Channels senden
            if token and wpu_entries and (changed or self._first_run):
                self._send_wpu_entries(
                    label, token, klasse, wpu_entries, wpu_kurse,
                    channel_key, page_info,
                )

            entries = normale_entries

            if token and label == "MORGEN" and (changed or self._first_run) and all_entries:
                self._remember_last_morgen_sent_hash(klasse, current_hash)

            # Discord: für Klassen mit Einträgen die letzte Nachricht updaten
            if not token or not entries:
                continue

            formatter = EntryFormatter(self._lehrer, klasse)
            embed = formatter.format_discord_embed(entries, label, page_info)
            channel_id = kfg.get(channel_key, 0)
            rolle_id = kfg.get("rolle_id", 0)
            if not channel_id:
                continue

            rolle_id_to_use = rolle_id
            suppress_ping = False
            if label == "HEUTE":
                suppress_ping = self._should_send_heute_without_ping(klasse, current_hash)
                if suppress_ping:
                    rolle_id_to_use = 0

            embed_content_hash = compute_embed_content_hash(embed)
            last_content_hash = self._last_sent_content_hashes.get(hash_key, "")

            if changed or self._first_run:
                # Duplikat-Check: Inhalt identisch zur letzten gesendeten Nachricht?
                if embed_content_hash == last_content_hash and not self._first_run:
                    log.info(
                        "%s/%s Inhalt identisch zur letzten gesendeten Nachricht – Duplikat unterdrückt.",
                        label, klasse,
                    )
                    # Nur bestehende Nachricht editieren (Zeitstempel-Update)
                    message_id = self._last_message_ids.get(hash_key, "")
                    if message_id:
                        edit_discord_embed(token, channel_id, message_id, embed)
                        time.sleep(self._SEND_DELAY)
                    continue

                # Neue Daten oder erster Lauf -> neue Nachricht senden
                neue_message_id = send_discord_embed(token, channel_id, embed, rolle_id_to_use)
                if neue_message_id:
                    self._last_message_ids[hash_key] = neue_message_id
                    self._last_sent_content_hashes[hash_key] = embed_content_hash
                    if label == "HEUTE" and suppress_ping:
                        log.info(
                            "%s/%s ohne Rollen-Ping gesendet (identisch zur zuletzt gesendeten MORGEN-Nachricht).",
                            label, klasse,
                        )
                        self._mark_morgen_message_outdated(token, klasse, kfg, entries, page_info)
                    if not self._first_run:
                        log.info("Änderung bei %s/%s erkannt (neue Nachricht gesendet).", label, klasse)
                    else:
                        log.info("Erstlauf: %s/%s Nachricht gesendet.", label, klasse)
                time.sleep(self._SEND_DELAY)
            else:
                # Keine Änderung -> bestehende Nachricht editieren (Zeitstempel-Update)
                message_id = self._last_message_ids.get(hash_key, "")
                if not message_id:
                    expected_title = embed.get("title", "")
                    message_id = self._find_last_bot_message_id_with_title(
                        token, channel_id, expected_title,
                    )

                aktualisiert = False
                if message_id:
                    aktualisiert = edit_discord_embed(token, channel_id, message_id, embed)

                if aktualisiert:
                    self._last_message_ids[hash_key] = message_id
                    log.info("Zeitstempel bei %s/%s aktualisiert.", label, klasse)
                    time.sleep(self._SEND_DELAY)
                else:
                    log.warning(
                        "Edit fehlgeschlagen für %s/%s (keine neue Nachricht, da keine Änderung).",
                        label, klasse,
                    )

    def _iter_class_targets(self) -> list[dict]:
        class_targets: list[dict] = []
        klassen_cfg = self._cfg.get("klassen", {})
        for klasse, kfg in klassen_cfg.items():
            class_targets.append({
                "display_name": klasse,
                "match_terms": [klasse],
                "config": kfg,
            })

        for upper_cfg in self._cfg.get("upper_grade_targets", {}).values():
            class_targets.append({
                "display_name": upper_cfg["display_name"],
                "match_terms": [upper_cfg["plan_match"]],
                "config": {
                    "rolle_id": 0,
                    "channel_heute": upper_cfg["channel_heute"],
                    "channel_morgen": upper_cfg["channel_morgen"],
                },
            })

        return class_targets

    def _handle_tagesnachricht(self, label: str, token: str, page_info: SeitenInfo) -> None:
        """Sendet pro Plandatum einmal; Korrekturen erfolgen ohne erneuten Ping."""
        channel_id = self._cfg.get("day_message_channel_id", 0)
        if not token or not channel_id or not page_info.datum or not page_info.tagesnachricht:
            return

        hash_key = f"TAGESNACHRICHT:{page_info.datum}"
        embed = {
            "title": f"{page_info.datum} – Nachrichten zum Tag",
            "description": f"> {page_info.tagesnachricht}"[:4096],
            "color": 0x3498DB,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "footer": {"text": "Discord Schedule Alerts"},
        }

        embed_content_hash = compute_embed_content_hash(embed)
        message_id = self._last_message_ids.get(hash_key, "")
        if not message_id:
            # Recover from legacy caches, lost cache files and interrupted sends.
            try:
                existing = self._find_day_message(token, embed["title"])
            except requests.RequestException as e:
                log.warning("Tagesnachricht-Verlauf nicht prüfbar, Versand ausgesetzt: %s", e)
                return
            if existing:
                message_id = str(existing["id"])
                self._last_message_ids[hash_key] = message_id
                self._last_sent_content_hashes[hash_key] = compute_embed_content_hash(existing["embeds"][0])
                self._save_message_cache()
                self._save_sent_content_cache()

        if message_id:
            if embed_content_hash == self._last_sent_content_hashes.get(hash_key):
                return
            sent = edit_discord_embed(token, channel_id, message_id, embed)
        else:
            message_id = send_discord_embed(token, channel_id, embed, "@everyone")
            sent = bool(message_id)
        if sent:
            self._last_message_ids[hash_key] = message_id
            self._last_sent_content_hashes[hash_key] = embed_content_hash
            self._save_message_cache()
            self._save_sent_content_cache()
            log.info("Tagesnachricht für %s gespeichert (Nachricht %s).", page_info.datum, message_id)
        time.sleep(self._SEND_DELAY)

    def _find_day_message(self, token: str, title: str) -> dict | None:
        """Sucht eigene Tagesnachrichten im vollständigen Channel-Verlauf."""
        bot_user_id = self._fetch_bot_user_id(token)
        if not bot_user_id:
            raise requests.RequestException("Bot-ID konnte nicht ermittelt werden")
        channel_id = self._cfg["day_message_channel_id"]
        url = f"https://discord.com/api/v10/channels/{channel_id}/messages"
        params = {"limit": 100}
        while True:
            response = requests.get(url, headers={"Authorization": f"Bot {token}"}, params=params, timeout=15)
            response.raise_for_status()
            messages = response.json()
            for message in messages:
                if str(message.get("author", {}).get("id")) != bot_user_id:
                    continue
                if message.get("embeds") and message["embeds"][0].get("title") == title:
                    return message
            if len(messages) < 100:
                return None
            params["before"] = messages[-1]["id"]

    def _send_wpu_entries(
        self,
        label: str,
        token: str,
        klasse: str,
        wpu_entries: dict[str, list[dict]],
        wpu_kurse: dict,
        channel_key: str,
        page_info: SeitenInfo,
    ) -> None:
        """Sendet WPU-Vertretungen in die jeweiligen WPU-Channels mit WPU-Rolle."""
        for wpu_key, wpu_list in wpu_entries.items():
            wpu_cfg = wpu_kurse.get(wpu_key, {})
            wpu_channel_id = wpu_cfg.get(channel_key, 0)
            wpu_rolle_id = wpu_cfg.get("rolle_id", 0)

            if not wpu_channel_id:
                log.info(
                    "%s/%s WPU-Kurs %s hat keinen konfigurierten Channel – übersprungen.",
                    label, klasse, wpu_key,
                )
                continue

            wpu_label = f"{klasse} ({wpu_key.upper()})"
            formatter = EntryFormatter(self._lehrer, wpu_label)
            embed = formatter.format_discord_embed(wpu_list, label, page_info)

            wpu_hash_key = f"{label}:WPU:{wpu_key}:{klasse}"
            embed_content_hash = compute_embed_content_hash(embed)
            last_content_hash = self._last_sent_content_hashes.get(wpu_hash_key, "")

            if embed_content_hash == last_content_hash and not self._first_run:
                log.info(
                    "%s/%s WPU %s Inhalt identisch – Duplikat unterdrückt.",
                    label, klasse, wpu_key,
                )
                message_id = self._last_message_ids.get(wpu_hash_key, "")
                if message_id:
                    edit_discord_embed(token, wpu_channel_id, message_id, embed)
                    time.sleep(self._SEND_DELAY)
                continue

            neue_message_id = send_discord_embed(
                token, wpu_channel_id, embed, wpu_rolle_id,
            )
            if neue_message_id:
                self._last_message_ids[wpu_hash_key] = neue_message_id
                self._last_sent_content_hashes[wpu_hash_key] = embed_content_hash
                log.info(
                    "%s/%s WPU %s in Channel %s gesendet ✓",
                    label, klasse, wpu_key, wpu_channel_id,
                )
            time.sleep(self._SEND_DELAY)

    def _fetch_bot_user_id(self, token: str) -> str | None:
        """Ermittelt einmalig die User-ID des Bots fuer Filterung eigener Nachrichten."""
        if self._bot_user_id:
            return self._bot_user_id
        headers = {
            "Authorization": f"Bot {token}",
            "Content-Type": "application/json",
        }
        try:
            resp = requests.get("https://discord.com/api/v10/users/@me", headers=headers, timeout=15)
            if resp.status_code == 200:
                self._bot_user_id = str(resp.json().get("id", "")) or None
                return self._bot_user_id
            log.warning("Bot-Identität konnte nicht geladen werden: %s", resp.status_code)
        except requests.RequestException as e:
            log.warning("Bot-Identität konnte nicht geladen werden: %s", e)
        return None

    def _find_last_bot_message_id(self, token: str, channel_id: int) -> str:
        """Sucht die letzte vom Bot gesendete Embed-Nachricht im Channel."""
        bot_user_id = self._fetch_bot_user_id(token)
        if not bot_user_id:
            return ""
        headers = {
            "Authorization": f"Bot {token}",
            "Content-Type": "application/json",
        }
        url = f"https://discord.com/api/v10/channels/{channel_id}/messages?limit=25"
        try:
            resp = requests.get(url, headers=headers, timeout=15)
            if resp.status_code != 200:
                return ""
            for msg in resp.json():
                author_id = str(msg.get("author", {}).get("id", ""))
                if author_id != bot_user_id:
                    continue
                if msg.get("embeds"):
                    return str(msg.get("id", ""))
        except requests.RequestException:
            return ""
        return ""

    def _remember_last_morgen_sent_hash(self, klasse: str, hash_wert: str) -> None:
        """Merkt den Hash der zuletzt erfolgreich in MORGEN gesendeten Klassen-Nachricht."""
        if not klasse or not hash_wert:
            return
        self._last_morgen_sent_hashes[str(klasse)] = str(hash_wert)

    def _should_send_heute_without_ping(self, klasse: str, heute_hash: str) -> bool:
        """Unterdrückt Ping in HEUTE, wenn der Inhalt der zuletzt in MORGEN gesendeten Nachricht entspricht."""
        if not klasse or not heute_hash:
            return False
        letzter_morgen_hash = self._last_morgen_sent_hashes.get(str(klasse), "")
        return bool(letzter_morgen_hash) and letzter_morgen_hash == str(heute_hash)

    def _mark_morgen_message_outdated(
        self,
        token: str,
        klasse: str,
        klassen_cfg: dict,
        entries: list[dict],
        page_info: SeitenInfo,
    ) -> None:
        """Markiert die passende MORGEN-Nachricht im Channel als veraltet (rote Embed-Farbe)."""
        morgen_channel_id = int(klassen_cfg.get("channel_morgen", 0) or 0)
        if not token or not klasse or not morgen_channel_id or not entries:
            return

        morgen_pi = self._morgen_page_info if self._morgen_page_info else page_info
        formatter = EntryFormatter(self._lehrer, klasse)
        morgen_embed = formatter.format_discord_embed(entries, "MORGEN", morgen_pi)
        morgen_embed["color"] = 0xE74C3C

        morgen_hash_key = f"MORGEN:{klasse}"
        morgen_message_id = self._last_message_ids.get(morgen_hash_key, "")
        if not morgen_message_id:
            morgen_message_id = self._find_last_bot_embed_for_class(
                token, morgen_channel_id, klasse,
            )

        if not morgen_message_id:
            log.warning("MORGEN/%s konnte nicht auf rot gesetzt werden (keine Message-ID gefunden).", klasse)
            return

        if edit_discord_embed(token, morgen_channel_id, morgen_message_id, morgen_embed):
            self._last_message_ids[morgen_hash_key] = morgen_message_id
            log.info("MORGEN/%s als out-of-date markiert (rote Embed-Farbe).", klasse)
            time.sleep(self._SEND_DELAY)
        else:
            log.warning("MORGEN/%s konnte nicht als out-of-date markiert werden.", klasse)

    def _find_last_bot_embed_for_class(
        self, token: str, channel_id: int, klasse: str,
    ) -> str:
        """Sucht die letzte Bot-Embed-Nachricht deren Titel mit ' – {klasse}' endet."""
        bot_user_id = self._fetch_bot_user_id(token)
        if not bot_user_id:
            return ""
        headers = {
            "Authorization": f"Bot {token}",
            "Content-Type": "application/json",
        }
        url = f"https://discord.com/api/v10/channels/{channel_id}/messages?limit=50"
        suffix = f"\u2013 {klasse}"
        try:
            resp = requests.get(url, headers=headers, timeout=15)
            if resp.status_code != 200:
                return ""
            for msg in resp.json():
                author_id = str(msg.get("author", {}).get("id", ""))
                if author_id != bot_user_id:
                    continue
                for embed in msg.get("embeds", []):
                    title = str(embed.get("title", "")).strip()
                    if title.endswith(suffix):
                        return str(msg.get("id", ""))
        except requests.RequestException:
            return ""
        return ""

    def _find_last_bot_message_id_with_title(
        self, token: str, channel_id: int, expected_title: str,
    ) -> str:
        """Sucht die letzte Bot-Embed-Nachricht mit passendem Titel im Channel."""
        bot_user_id = self._fetch_bot_user_id(token)
        if not bot_user_id:
            return ""
        headers = {
            "Authorization": f"Bot {token}",
            "Content-Type": "application/json",
        }
        url = f"https://discord.com/api/v10/channels/{channel_id}/messages?limit=50"
        try:
            resp = requests.get(url, headers=headers, timeout=15)
            if resp.status_code != 200:
                return ""
            for msg in resp.json():
                author_id = str(msg.get("author", {}).get("id", ""))
                if author_id != bot_user_id:
                    continue
                for embed in msg.get("embeds", []):
                    if str(embed.get("title", "")).strip() == expected_title.strip():
                        return str(msg.get("id", ""))
        except requests.RequestException:
            return ""
        return ""


    def _load_hash_cache(self) -> dict[str, str]:
        """Lädt den Hash-Cache von der Festplatte."""
        if self._HASH_CACHE_PATH.exists():
            try:
                with open(self._HASH_CACHE_PATH, encoding="utf-8") as f:
                    data = json.load(f)
                log.info("Hash-Cache geladen (%d Einträge)", len(data))
                return data
            except (json.JSONDecodeError, OSError):
                log.warning("Hash-Cache beschädigt, starte frisch")
        return {}

    def _save_hash_cache(self) -> None:
        """Speichert den Hash-Cache auf die Festplatte."""
        try:
            with open(self._HASH_CACHE_PATH, "w", encoding="utf-8") as f:
                json.dump(self._last_hashes, f)
        except OSError as e:
            log.warning("Hash-Cache konnte nicht gespeichert werden: %s", e)

    def _load_message_cache(self) -> dict[str, str]:
        """Lädt zuletzt verwendete Discord-Message-IDs pro Seite/Klasse."""
        if self._MESSAGE_CACHE_PATH.exists():
            try:
                with open(self._MESSAGE_CACHE_PATH, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return {str(k): str(v) for k, v in data.items() if v}
            except (json.JSONDecodeError, OSError):
                log.warning("Message-Cache beschädigt, starte ohne gespeicherte IDs")
        return {}

    def _save_message_cache(self) -> None:
        """Speichert zuletzt verwendete Discord-Message-IDs auf die Festplatte."""
        try:
            with open(self._MESSAGE_CACHE_PATH, "w", encoding="utf-8") as f:
                json.dump(self._last_message_ids, f)
        except OSError as e:
            log.warning("Message-Cache konnte nicht gespeichert werden: %s", e)

    def _load_morgen_sent_cache(self) -> dict[str, str]:
        """Lädt zuletzt erfolgreich in MORGEN gesendete Hashes pro Klasse."""
        if self._MORGEN_SENT_CACHE_PATH.exists():
            try:
                with open(self._MORGEN_SENT_CACHE_PATH, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return {str(k): str(v) for k, v in data.items() if v}
            except (json.JSONDecodeError, OSError):
                log.warning("MORGEN-Sendecache beschädigt, starte ohne gespeicherte Hashes")
        return {}

    def _save_morgen_sent_cache(self) -> None:
        """Speichert zuletzt erfolgreich in MORGEN gesendete Hashes pro Klasse."""
        try:
            with open(self._MORGEN_SENT_CACHE_PATH, "w", encoding="utf-8") as f:
                json.dump(self._last_morgen_sent_hashes, f)
        except OSError as e:
            log.warning("MORGEN-Sendecache konnte nicht gespeichert werden: %s", e)

    def _load_sent_content_cache(self) -> dict[str, str]:
        """Lädt zuletzt gesendete Embed-Content-Hashes pro Seite/Klasse."""
        if self._SENT_CONTENT_CACHE_PATH.exists():
            try:
                with open(self._SENT_CONTENT_CACHE_PATH, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return {str(k): str(v) for k, v in data.items() if v}
            except (json.JSONDecodeError, OSError):
                log.warning("Sent-Content-Cache beschädigt, starte ohne gespeicherte Hashes")
        return {}

    def _save_sent_content_cache(self) -> None:
        """Speichert zuletzt gesendete Embed-Content-Hashes auf die Festplatte."""
        try:
            with open(self._SENT_CONTENT_CACHE_PATH, "w", encoding="utf-8") as f:
                json.dump(self._last_sent_content_hashes, f)
        except OSError as e:
            log.warning("Sent-Content-Cache konnte nicht gespeichert werden: %s", e)


# ─── Einstiegspunkt ──────────────────────────────────────────────────────────

_presence_client: discord.Client | None = None
_presence_stop_event = threading.Event()
_PRESENCE_RETRY_DELAY = 30


def _run_presence_bot(token: str) -> None:
    """Startet eine minimale Gateway-Verbindung im Hintergrund für Online-Status."""
    global _presence_client
    while not _presence_stop_event.is_set():
        intents = discord.Intents.default()
        intents.messages = True
        intents.message_content = True
        client = discord.Client(intents=intents)
        _presence_client = client

        @client.event
        async def on_ready():
            log.info("Schedule-Updates online als %s", client.user)

        @client.event
        async def on_message(message: discord.Message) -> None:
            if message.author.bot:
                return
            if client.user and client.user in message.mentions:
                await message.channel.send(PING_REPLY_MESSAGE)

        try:
            client.run(token, log_handler=None)
            if not _presence_stop_event.is_set():
                log.warning(
                    "Schedule-Updates Gateway-Verbindung beendet – neuer Verbindungsversuch in %ds.",
                    _PRESENCE_RETRY_DELAY,
                )
        except (discord.LoginFailure, discord.PrivilegedIntentsRequired):
            log.error("Discord-Anmeldung abgelehnt – Token/Intents in config.json bzw. im Developer Portal prüfen und Bot neu starten.")
            break
        except Exception as e:
            if _presence_stop_event.is_set():
                break
            log.warning(
                "Schedule-Updates Gateway-Fehler: %s – neuer Verbindungsversuch in %ds.",
                e,
                _PRESENCE_RETRY_DELAY,
            )
        finally:
            if _presence_client is client:
                _presence_client = None

        if _presence_stop_event.wait(_PRESENCE_RETRY_DELAY):
            break


def _shutdown_presence() -> None:
    """Schließt die Gateway-Verbindung sauber, damit der Bot offline geht."""
    _presence_stop_event.set()
    if _presence_client and not _presence_client.is_closed():
        import asyncio
        try:
            loop = _presence_client.loop
            if loop and loop.is_running():
                asyncio.run_coroutine_threadsafe(_presence_client.close(), loop).result(timeout=5)
        except Exception:
            pass


def main() -> None:
    import atexit, signal

    config = load_config()
    token = config.get("checker_token", "")
    if token:
        _presence_stop_event.clear()
        t = threading.Thread(target=_run_presence_bot, args=(token,), daemon=True)
        t.start()
        atexit.register(_shutdown_presence)
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    checker = VertretungsplanChecker(config)
    checker.start()


if __name__ == "__main__":
    main()
