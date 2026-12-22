"""Schedule-Analytics Bot.

Statistik-Bot: scannt Vertretungs-Channels, pflegt Ranking + Diagramm und
nutzt überwiegend die Discord REST-API.
"""

from __future__ import annotations

import io
import json
import logging
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import discord
import requests

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.dates as mdates

# ─── Logging ─────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("Schedule-Analytics")
logging.getLogger("discord").setLevel(logging.ERROR)

# ─── Pfade ───────────────────────────────────────────────────────────────────

CONFIG_PATH = Path(__file__).parent / "config.json"
STATS_PATH = Path(__file__).parent / "stats.json"
BERLIN_TZ = ZoneInfo("Europe/Berlin")
PING_REPLY_MESSAGE = "Bei Fragen wende dich bitte an das Moderationsteam."


def load_config() -> dict:
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


# ─── Discord REST-API Wrapper ────────────────────────────────────────────────

class DiscordAPI:
    """Leichtgewichtiger REST-Wrapper für die Discord-API."""

    BASE = "https://discord.com/api/v10"

    def __init__(self, token: str) -> None:
        self._token = token
        self._auth_header = {"Authorization": f"Bot {token}"}

    def get_last_message(self, channel_id: int) -> dict | None:
        """Holt die neueste Nachricht aus einem Channel."""
        try:
            resp = requests.get(
                f"{self.BASE}/channels/{channel_id}/messages",
                headers=self._auth_header,
                params={"limit": 1},
                timeout=15,
            )
            if resp.status_code == 200:
                msgs = resp.json()
                return msgs[0] if msgs else None
            if resp.status_code != 404:
                log.debug("GET messages %s: %s", channel_id, resp.status_code)
        except requests.RequestException as e:
            log.warning("Fehler beim Lesen von Channel %s: %s", channel_id, e)
        return None

    def send_message(self, channel_id: int, embed: dict) -> dict | None:
        """Sendet eine Embed-Nachricht in einen Channel."""
        try:
            resp = requests.post(
                f"{self.BASE}/channels/{channel_id}/messages",
                headers={**self._auth_header, "Content-Type": "application/json"},
                json={"embeds": [embed]},
                timeout=15,
            )
            if resp.status_code in (200, 201):
                return resp.json()
            log.warning("Send %s: %s %s", channel_id, resp.status_code, resp.text[:200])
        except requests.RequestException as e:
            log.error("Send-Fehler %s: %s", channel_id, e)
        return None

    def edit_message(self, channel_id: int, message_id: str, embed: dict) -> str:
        """Bearbeitet eine existierende Nachricht."""
        try:
            resp = requests.patch(
                f"{self.BASE}/channels/{channel_id}/messages/{message_id}",
                headers={**self._auth_header, "Content-Type": "application/json"},
                json={"embeds": [embed]},
                timeout=15,
            )
            if resp.status_code == 200:
                return "updated"
            if resp.status_code == 404:
                return "missing"
            log.warning("Edit %s/%s: %s %s", channel_id, message_id, resp.status_code, resp.text[:200])
            return "error"
        except requests.RequestException as e:
            log.error("Edit-Fehler %s/%s: %s", channel_id, message_id, e)
            return "error"

    def delete_message(self, channel_id: int, message_id: str) -> bool:
        """Löscht eine Nachricht."""
        try:
            resp = requests.delete(
                f"{self.BASE}/channels/{channel_id}/messages/{message_id}",
                headers=self._auth_header,
                timeout=15,
            )
            return resp.status_code == 204
        except requests.RequestException:
            return False

    def send_file(
        self, channel_id: int, filename: str, data: bytes, embed: dict | None = None,
    ) -> dict | None:
        """Sendet eine Datei (z.B. Chart-Bild) in einen Channel."""
        payload = {}
        if embed:
            payload["payload_json"] = json.dumps({"embeds": [embed]})
        try:
            resp = requests.post(
                f"{self.BASE}/channels/{channel_id}/messages",
                headers=self._auth_header,
                files={"files[0]": (filename, data, "image/png")},
                data=payload if payload else None,
                timeout=30,
            )
            if resp.status_code in (200, 201):
                return resp.json()
            log.warning("File-Send %s: %s %s", channel_id, resp.status_code, resp.text[:200])
        except requests.RequestException as e:
            log.error("File-Send-Fehler %s: %s", channel_id, e)
        return None

    def edit_file(
        self, channel_id: int, message_id: str,
        filename: str, data: bytes, embed: dict | None = None,
    ) -> bool:
        """Bearbeitet eine existierende Nachricht und ersetzt den Datei-Anhang."""
        payload_body: dict = {"attachments": []}
        if embed:
            payload_body["embeds"] = [embed]
        try:
            resp = requests.patch(
                f"{self.BASE}/channels/{channel_id}/messages/{message_id}",
                headers=self._auth_header,
                files={"files[0]": (filename, data, "image/png")},
                data={"payload_json": json.dumps(payload_body)},
                timeout=30,
            )
            if resp.status_code == 200:
                return True
            log.warning("File-Edit %s/%s: %s %s", channel_id, message_id, resp.status_code, resp.text[:200])
        except requests.RequestException as e:
            log.error("File-Edit-Fehler %s/%s: %s", channel_id, message_id, e)
        return False


# ─── Statistik-Bot ───────────────────────────────────────────────────────────

class StatsBot:
    """Scannt Vertretungs-Embeds, pflegt Ranking-Liste und Diagramm."""

    _SCAN_DELAY = 0.3  # Pause zwischen Channel-Abfragen (Rate-Limit-Schutz)

    def __init__(self, config: dict) -> None:
        self._api = DiscordAPI(config.get("stats_bot_token", ""))
        self._ranking_channel = int(config.get("ranking_channel_id", 0) or 0)
        self._chart_channel: int = config.get("chart_channel_id", 0)
        self._klassen: dict = config.get("klassen", {})
        self._interval: int = config.get("check_interval", 300)

        self._stats = self._load_stats()
        self._last_msg_ids: dict[str, str] = self._stats.get("_last_msg_ids", {})
        self._ranking_msg_id: str = self._stats.get("_ranking_msg_id", "")
        self._chart_msg_id: str = self._stats.get("_chart_msg_id", "")
        self._last_chart_month: str = ""

    # --- Persistenz -----------------------------------------------------------

    def _load_stats(self) -> dict:
        if STATS_PATH.exists():
            try:
                with open(STATS_PATH, encoding="utf-8") as f:
                    return json.load(f)
            except (json.JSONDecodeError, KeyError):
                log.warning("stats.json beschädigt, starte neu.")
        return {
            "klassen_daten": {},
            "_last_msg_ids": {},
            "_ranking_msg_id": "",
            "_chart_msg_id": "",
        }

    def _save_stats(self) -> None:
        self._stats["_last_msg_ids"] = self._last_msg_ids
        self._stats["_ranking_msg_id"] = self._ranking_msg_id
        self._stats["_chart_msg_id"] = self._chart_msg_id
        with open(STATS_PATH, "w", encoding="utf-8") as f:
            json.dump(self._stats, f, ensure_ascii=False, indent=2)

    # --- Embed-Parsing --------------------------------------------------------

    @staticmethod
    def _parse_embed(message: dict) -> dict | None:
        """Parst ein Vertretungsplan-Embed und extrahiert Klasse, Datum, Anzahl."""
        embeds = message.get("embeds", [])
        if not embeds:
            return None
        embed = embeds[0]
        title = embed.get("title", "")
        desc = embed.get("description", "")

        # Title: "20.3.2026 Freitag – 7A"
        parts = title.split(" \u2013 ")
        if len(parts) != 2:
            return None

        datum_raw = parts[0].strip()
        klasse = parts[1].strip().upper()

        # Nur das Datum extrahieren (Wochentag entfernen)
        datum_match = re.match(r"(\d{1,2}\.\d{1,2}\.\d{4})", datum_raw)
        datum = datum_match.group(1) if datum_match else datum_raw

        # Anzahl: "**3 Vertretungen**" oder "Keine Vertretungen vorhanden."
        count_match = re.search(r"\*\*(\d+)\s+Vertretung", desc)
        count = int(count_match.group(1)) if count_match else 0

        return {"datum": datum, "klasse": klasse, "count": count}

    @staticmethod
    def _parse_date(date_str: str) -> datetime:
        """Parst '20.3.2026' als datetime-Objekt."""
        try:
            parts = date_str.split(".")
            return datetime(int(parts[2]), int(parts[1]), int(parts[0]))
        except (ValueError, IndexError):
            return datetime.min

    @staticmethod
    def _berlin_now() -> datetime:
        """Liefert aktuelle Zeit in Europe/Berlin."""
        return datetime.now(BERLIN_TZ)

    def _current_month_key(self) -> str:
        """Monatsschlüssel im Format YYYY-MM auf Basis Berliner Zeit."""
        now = self._berlin_now()
        return f"{now.year:04d}-{now.month:02d}"

    # --- Channel-Scan ---------------------------------------------------------

    def _scan_channels(self) -> bool:
        """Scannt alle HEUTE-Channels und aktualisiert die Statistik."""
        updated = False

        for klasse, kfg in self._klassen.items():
            channel_id = kfg.get("channel_heute", 0)
            if not channel_id:
                continue

            msg = self._api.get_last_message(channel_id)
            if not msg:
                continue

            msg_id = msg["id"]
            ch_key = str(channel_id)

            # Schon verarbeitet?
            if self._last_msg_ids.get(ch_key) == msg_id:
                continue

            self._last_msg_ids[ch_key] = msg_id

            parsed = self._parse_embed(msg)
            if not parsed:
                continue

            klasse_key = parsed["klasse"]
            datum = parsed["datum"]
            count = parsed["count"]

            if "klassen_daten" not in self._stats:
                self._stats["klassen_daten"] = {}

            if klasse_key not in self._stats["klassen_daten"]:
                self._stats["klassen_daten"][klasse_key] = {}

            # Überschreibt vorherigen Wert für diese Klasse+Datum-Kombination
            # (korrigiert sich bei Updates automatisch)
            self._stats["klassen_daten"][klasse_key][datum] = count
            updated = True

            time.sleep(self._SCAN_DELAY)

        if updated:
            self._save_stats()
            log.info("Statistik aktualisiert")
        return updated

    # --- Ranking --------------------------------------------------------------

    def _build_ranking_data(self) -> list[tuple[str, int]]:
        """Erstellt sortierte Ranking-Daten: (Klasse, Gesamt)."""
        klassen_daten = self._stats.get("klassen_daten", {})
        ranking: list[tuple[str, int]] = []

        for klasse, daten in klassen_daten.items():
            gesamt = sum(daten.values())
            if gesamt == 0:
                continue
            ranking.append((klasse, gesamt))

        ranking.sort(key=lambda x: (-x[1], x[0]))
        return ranking

    @staticmethod
    def _format_ranking_table(ranking: list[tuple[str, int]]) -> str:
        """Formatiert das Ranking als schlichte, gut lesbare Monospace-Tabelle."""
        header = "Nr  Klasse  Gesamt"
        divider = "--  ------  ------"
        rows = [header, divider]

        for pos, (klasse, gesamt) in enumerate(ranking, 1):
            rows.append(f"{pos:>2}  {klasse:<6}  {gesamt:>6}")

        return "```text\n" + "\n".join(rows) + "\n```"

    def _update_ranking(self) -> None:
        """Aktualisiert die Ranking-Nachricht im Ranking-Channel."""
        if not self._ranking_channel:
            return

        ranking = self._build_ranking_data()

        if not ranking:
            desc = "Keine Vertretungen erfasst."
        else:
            desc = self._format_ranking_table(ranking)

        embed = {
            "title": "Rangliste Vertretungen",
            "description": desc[:4096],
            "color": 0x1F2328,
            "timestamp": self._berlin_now().isoformat(),
            "footer": {"text": "Automatische Aktualisierung"},
        }

        if self._ranking_msg_id:
            edit_result = self._api.edit_message(self._ranking_channel, self._ranking_msg_id, embed)
            if edit_result == "updated":
                log.info("Ranking aktualisiert")
            elif edit_result == "missing":
                result = self._api.send_message(self._ranking_channel, embed)
                if result:
                    self._ranking_msg_id = result["id"]
                    self._save_stats()
                    log.info("Neue Ranking-Nachricht erstellt")
            else:
                log.warning("Ranking konnte nicht bearbeitet werden; bestehende Nachricht wird beibehalten")
        else:
            result = self._api.send_message(self._ranking_channel, embed)
            if result:
                self._ranking_msg_id = result["id"]
                self._save_stats()
                log.info("Ranking-Nachricht erstellt")

    # --- Diagramm -------------------------------------------------------------

    def _generate_chart(self) -> bytes | None:
        """Erzeugt ein modernes Liniendiagramm: Vertretungen pro Monat."""
        klassen_daten = self._stats.get("klassen_daten", {})
        if not klassen_daten:
            return None

        # Pro Monat summieren (Key: "MM.YYYY")
        monat_totals: dict[str, int] = {}
        for daten in klassen_daten.values():
            for datum, count in daten.items():
                dt = self._parse_date(datum)
                if dt == datetime.min:
                    continue
                monat_key = f"{dt.month:02d}.{dt.year}"
                monat_totals[monat_key] = monat_totals.get(monat_key, 0) + count

        if not monat_totals:
            return None

        MONAT_NAMEN = {
            1: "Jan", 2: "Feb", 3: "Mär", 4: "Apr", 5: "Mai", 6: "Jun",
            7: "Jul", 8: "Aug", 9: "Sep", 10: "Okt", 11: "Nov", 12: "Dez",
        }

        sorted_keys = sorted(monat_totals.keys(), key=lambda m: (int(m.split(".")[1]), int(m.split(".")[0])))
        labels = [f"{MONAT_NAMEN[int(m.split('.')[0])]} {m.split('.')[1][2:]}" for m in sorted_keys]
        counts = [monat_totals[m] for m in sorted_keys]

        # ── Dark-Theme Styling ──
        BG_COLOR = "#2B2D31"
        CARD_COLOR = "#1E1F22"
        TEXT_COLOR = "#FFFFFF"
        ACCENT = "#5865F2"
        ACCENT_GLOW = "#7289DA"
        GRID_COLOR = "#3F4147"

        fig, ax = plt.subplots(figsize=(12, 5.5))
        fig.patch.set_facecolor(BG_COLOR)
        ax.set_facecolor(CARD_COLOR)

        x = list(range(len(labels)))

        # Linie mit Glow-Effekt (breite halbtransparente Linie dahinter)
        ax.plot(x, counts, color=ACCENT_GLOW, linewidth=6, alpha=0.15, zorder=2)
        ax.plot(x, counts, color=ACCENT, linewidth=2.5, marker="o",
                markersize=8, markerfacecolor=ACCENT, markeredgecolor=CARD_COLOR,
                markeredgewidth=2, zorder=4)

        # Gradient-Füllung unter der Linie
        ax.fill_between(x, counts, alpha=0.08, color=ACCENT, zorder=1)

        # Werte über den Datenpunkten
        peak = max(counts) if counts else 1
        for xi, count in zip(x, counts):
            ax.text(
                xi, count + peak * 0.04, str(count),
                ha="center", va="bottom",
                fontsize=11, fontweight="bold", color=TEXT_COLOR,
            )

        ax.set_xticks(x)
        ax.set_xticklabels(labels, fontsize=10, color=TEXT_COLOR, fontweight="medium")
        ax.set_ylabel("Vertretungen", fontsize=11, color=TEXT_COLOR, fontweight="medium", labelpad=10)
        ax.set_title(
            "Vertretungen pro Monat", fontsize=16, color=TEXT_COLOR,
            fontweight="bold", pad=15,
        )

        ax.tick_params(axis="y", colors=TEXT_COLOR, labelsize=9)
        ax.tick_params(axis="x", colors=TEXT_COLOR)

        ax.grid(axis="y", color=GRID_COLOR, linewidth=0.5, zorder=0)
        ax.grid(axis="x", color=GRID_COLOR, linewidth=0.3, alpha=0.5, zorder=0)
        ax.set_axisbelow(True)

        for spine in ax.spines.values():
            spine.set_visible(False)

        ax.set_ylim(0, peak * 1.22 if counts else 1)
        if len(x) > 1:
            ax.set_xlim(-0.3, len(x) - 0.7)

        # Watermark
        fig.text(
            0.98, 0.02, "Discord Schedule Alerts", ha="right", va="bottom",
            fontsize=7, color="#5F6368", style="italic",
        )

        fig.tight_layout(pad=1.5)
        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=180, bbox_inches="tight", facecolor=fig.get_facecolor())
        plt.close(fig)
        buf.seek(0)
        return buf.read()

    def _update_chart(self) -> bool:
        """Erzeugt das Diagramm und postet/aktualisiert es im Chart-Channel."""
        if not self._chart_channel:
            return False

        chart_bytes = self._generate_chart()
        if not chart_bytes:
            return False

        embed = {
            "title": "Vertretungen pro Monat",
            "image": {"url": "attachment://chart.png"},
            "color": 0x5865F2,
            "timestamp": self._berlin_now().isoformat(),
            "footer": {"text": "Discord Schedule Alerts"},
        }

        target_msg_id = self._chart_msg_id
        if not target_msg_id:
            last_message = self._api.get_last_message(self._chart_channel)
            if not last_message:
                log.warning(
                    "Kein bestehendes Diagramm im Channel %s gefunden – überspringe Update statt neu zu senden",
                    self._chart_channel,
                )
                return False
            target_msg_id = last_message["id"]
            self._chart_msg_id = target_msg_id
            self._save_stats()

        ok = self._api.edit_file(
            self._chart_channel, target_msg_id,
            "chart.png", chart_bytes, embed,
        )
        if ok:
            log.info("Diagramm aktualisiert")
            last_message = self._api.get_last_message(self._chart_channel)
            if last_message and last_message.get("id") != target_msg_id:
                attachments = last_message.get("attachments", [])
                embeds = last_message.get("embeds", [])
                is_chart_message = any(a.get("filename") == "chart.png" for a in attachments) or any(
                    e.get("title") == "Vertretungen pro Monat" for e in embeds
                )
                if is_chart_message:
                    deleted = self._api.delete_message(self._chart_channel, last_message["id"])
                    if deleted:
                        log.info("Doppelte letzte Diagramm-Nachricht gelöscht")
                    else:
                        log.warning("Konnte doppelte letzte Diagramm-Nachricht nicht löschen")
            return True

        last_message = self._api.get_last_message(self._chart_channel)
        if not last_message:
            log.warning("Diagramm konnte nicht bearbeitet werden (keine bestehende Nachricht gefunden)")
            return False

        fallback_msg_id = last_message["id"]
        if fallback_msg_id != self._chart_msg_id:
            self._chart_msg_id = fallback_msg_id
            self._save_stats()

        ok = self._api.edit_file(
            self._chart_channel, fallback_msg_id,
            "chart.png", chart_bytes, embed,
        )
        if ok:
            log.info("Diagramm aktualisiert (nachrichten-id neu aufgelöst)")
            return True
        else:
            log.warning("Diagramm konnte nicht bearbeitet werden – es wird keine neue Nachricht gesendet")
            return False

    # --- Hauptschleife --------------------------------------------------------

    def start(self) -> None:
        log.info(
            "Schedule-Analytics gestartet (Ranking: %s, Diagramm: %s, Intervall: %ds)",
            self._ranking_channel, self._chart_channel, self._interval,
        )
        first_run = True
        while True:
            log.info("── Scanne Channels ──")
            updated = self._scan_channels()
            current_month = self._current_month_key()
            monthly_chart_due = current_month != self._last_chart_month
            if updated or first_run:
                self._update_ranking()
                time.sleep(1)
                chart_updated = self._update_chart()
                if chart_updated:
                    self._last_chart_month = current_month
                first_run = False
            elif monthly_chart_due:
                chart_updated = self._update_chart()
                if chart_updated:
                    self._last_chart_month = current_month
                log.info("Monatliches Diagramm-Update geprüft")
            else:
                log.info("Keine neuen Daten")
            log.info("Nächster Scan in %d Sekunden...", self._interval)
            time.sleep(self._interval)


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
            log.info("Schedule-Analytics online als %s", client.user)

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
                    "Schedule-Analytics Gateway-Verbindung beendet – neuer Verbindungsversuch in %ds.",
                    _PRESENCE_RETRY_DELAY,
                )
        except (discord.LoginFailure, discord.PrivilegedIntentsRequired):
            log.error("Discord-Anmeldung abgelehnt – Token/Intents in config.json bzw. im Developer Portal prüfen und Bot neu starten.")
            break
        except Exception as e:
            if _presence_stop_event.is_set():
                break
            log.warning(
                "Schedule-Analytics Gateway-Fehler: %s – neuer Verbindungsversuch in %ds.",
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
    import atexit, signal, sys

    config = load_config()
    token = config.get("stats_bot_token", "")
    if not token:
        log.error("Kein gültiger stats_bot_token in config.json!")
        return
    _presence_stop_event.clear()
    t = threading.Thread(target=_run_presence_bot, args=(token,), daemon=True)
    t.start()
    atexit.register(_shutdown_presence)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    bot = StatsBot(config)
    bot.start()


if __name__ == "__main__":
    main()
