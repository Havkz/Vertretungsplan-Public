"""Discord Bot für Klassenverwaltung – vergibt Rollen per /class Slash Commands."""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

import discord
from discord import app_commands

# ─── Logging ─────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("Schedule-Roles")
logging.getLogger("discord").setLevel(logging.ERROR)

# ─── Konfiguration laden ─────────────────────────────────────────────────────

CONFIG_PATH = Path(__file__).parent / "config.json"

PING_REPLY_MESSAGE = "Bei Fragen wende dich bitte an das Moderationsteam."


def load_config() -> dict:
    """Lädt die zentrale Konfigurationsdatei."""
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


# ─── Bot Setup ───────────────────────────────────────────────────────────────

config = load_config()
HELP_CHANNEL_ID = config.get("help_channel_id", 0)
COMMAND_CHANNEL_ID = config.get("command_channel_id", 0)

_klassen: dict[str, dict] = config["klassen"]
_stufen_rollen: dict[str, int] = config.get("stufen_rollen", {})
_guild_id: int = config["guild_id"]


class KlassenBot(discord.Client):
    """Discord Client mit Slash-Command-Tree für Klassenverwaltung."""

    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.members = True
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self) -> None:
        guild = discord.Object(id=_guild_id)
        self.tree.copy_global_to(guild=guild)
        await self.tree.sync(guild=guild)
        log.info("Slash Commands synchronisiert (Guild %s)", _guild_id)

    async def on_ready(self) -> None:
        log.info("Schedule-Roles eingeloggt als %s", self.user)
        await _ensure_command_channel_permissions(self)
        await _send_help_embed(self)

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot:
            return
        if self.user and self.user in message.mentions:
            await message.channel.send(PING_REPLY_MESSAGE)

    async def on_member_join(self, member: discord.Member) -> None:
        """Begrüßt neue Mitglieder im Command-Channel."""
        channel = self.get_channel(COMMAND_CHANNEL_ID)
        if not channel or not isinstance(channel, discord.TextChannel):
            return

        help_text = f"📋 Bot-Befehle: <#{HELP_CHANNEL_ID}>\n\n" if HELP_CHANNEL_ID else ""
        embed = discord.Embed(
            title=f"Willkommen, {member.display_name}! 👋",
            description=(
                f"Schön, dass du da bist!\n\n"
                f"{help_text}"
                f"🔔 Setze hier in diesem Chat deine Klassen-Benachrichtigungen "
                f"mit `/class add`, damit du keine Vertretungen verpasst!"
            ),
            color=0x57F287,
        )
        embed.set_footer(text="Tipp: /class add <Klasse> um loszulegen")
        try:
            await channel.send(
                f"Hey {member.mention}!",
                embed=embed,
            )
            log.info("Willkommensnachricht für %s gesendet", member.display_name)
        except discord.HTTPException as e:
            log.warning("Willkommensnachricht fehlgeschlagen: %s", e)


bot = KlassenBot()


# ─── Help-Embed ──────────────────────────────────────────────────────────────

def _build_help_embed() -> discord.Embed:
    """Erstellt ein modernes Help-Embed mit allen verfügbaren Befehlen."""
    embed = discord.Embed(
        title="📋 Schedule-Roles – Befehle",
        description=(
            "Verwalte deine Klassen-Benachrichtigungen mit folgenden Slash Commands.\n"
            "Alle Antworten sind **nur für dich sichtbar** (Datenschutz)."
        ),
        color=0x5865F2,
    )
    embed.add_field(
        name="/class add",
        value="Aktiviert Benachrichtigungen für eine Klasse.\n"
              "Wähle die Klasse aus der Dropdown-Liste.",
        inline=False,
    )
    embed.add_field(
        name="/class remove",
        value="Deaktiviert Benachrichtigungen für eine Klasse.\n"
              "Wähle die Klasse aus der Dropdown-Liste.",
        inline=False,
    )
    embed.add_field(
        name="/class remove-all",
        value="Entfernt **alle** Klassen-Benachrichtigungen auf einmal.",
        inline=False,
    )
    embed.add_field(
        name="/class list",
        value="Zeigt alle deine aktuell abonnierten Klassen.",
        inline=False,
    )
    embed.add_field(
        name="/classes",
        value="Zeigt alle verfügbaren Klassen an.",
        inline=False,
    )
    embed.set_footer(text="Befehle sind für alle Nutzer im Server verfügbar.")
    return embed


async def _send_help_embed(client: discord.Client) -> None:
    """Sendet oder aktualisiert das Help-Embed im Info-Channel."""
    channel = client.get_channel(HELP_CHANNEL_ID)
    if not channel or not isinstance(channel, discord.TextChannel):
        return
    async for msg in channel.history(limit=20):
        if msg.author == client.user and msg.embeds:
            await msg.edit(embed=_build_help_embed())
            log.info("Help-Embed im Info-Channel aktualisiert")
            return
    await channel.send(embed=_build_help_embed())
    log.info("Help-Embed im Info-Channel gesendet")


async def _ensure_command_channel_permissions(client: discord.Client) -> None:
    """Stellt sicher, dass @everyone im Command-Channel Slash-Commands nutzen kann."""
    guild = client.get_guild(_guild_id)
    if guild is None:
        return

    channel = guild.get_channel(COMMAND_CHANNEL_ID)
    if not channel or not isinstance(channel, discord.TextChannel):
        log.warning("Command-Channel %s nicht gefunden", COMMAND_CHANNEL_ID)
        return

    overwrite = channel.overwrites_for(guild.default_role)
    overwrite.use_application_commands = True
    overwrite.send_messages = True
    try:
        await channel.set_permissions(
            guild.default_role,
            overwrite=overwrite,
            reason="Slash-Commands fuer alle Nutzer im Command-Channel erlauben",
        )
        log.info("Command-Channel-Permissions fuer @everyone aktualisiert")
    except discord.Forbidden:
        log.warning("Keine Berechtigung, Channel-Permissions fuer @everyone zu setzen")
    except discord.HTTPException as e:
        log.warning("Fehler beim Setzen der Channel-Permissions: %s", e)


# ─── Channel-Check ───────────────────────────────────────────────────────────

def _check_channel(interaction: discord.Interaction) -> bool:
    """Erlaubt /class-Befehle nur im dedizierten Command-Channel."""
    return interaction.guild is not None and interaction.channel_id == COMMAND_CHANNEL_ID


# ─── Autocomplete ────────────────────────────────────────────────────────────

async def klasse_autocomplete(
    interaction: discord.Interaction, current: str,
) -> list[app_commands.Choice[str]]:
    """Zeigt verfügbare Klassen als Autocomplete-Vorschläge."""
    filtered = [k for k in sorted(_klassen.keys()) if current.upper() in k.upper()]
    return [app_commands.Choice(name=k, value=k) for k in filtered[:25]]


# ─── Slash Command Gruppe: /class ────────────────────────────────────────────

class_group = app_commands.Group(name="class", description="Verwalte deine Klassen-Benachrichtigungen")


# ─── /class add ──────────────────────────────────────────────────────────────

@class_group.command(name="add", description="Aktiviere Benachrichtigungen für eine Klasse")
@app_commands.describe(klasse="Die Klasse, für die du Benachrichtigungen erhalten möchtest")
@app_commands.autocomplete(klasse=klasse_autocomplete)
async def cmd_add(interaction: discord.Interaction, klasse: str) -> None:
    if not _check_channel(interaction):
        await interaction.response.send_message(
            "❌ Dieser Befehl funktioniert nur in den dafür vorgesehenen Channels.",
            ephemeral=True,
        )
        return

    klasse_upper = klasse.upper()

    if klasse_upper not in _klassen:
        await interaction.response.send_message(
            f"❌ Klasse **{klasse}** existiert nicht.", ephemeral=True,
        )
        return

    rolle_id = _klassen[klasse_upper]["rolle_id"]
    if rolle_id == 0:
        await interaction.response.send_message(
            f"⚠️ Für Klasse **{klasse_upper}** ist noch keine Rolle konfiguriert.",
            ephemeral=True,
        )
        return

    guild = interaction.guild
    if guild is None:
        return

    rolle = guild.get_role(rolle_id)
    if rolle is None:
        await interaction.response.send_message(
            f"⚠️ Rolle für **{klasse_upper}** nicht gefunden.", ephemeral=True,
        )
        return

    member = interaction.user
    if not isinstance(member, discord.Member):
        return

    if rolle in member.roles:
        await interaction.response.send_message(
            f"ℹ️ Du hast bereits Benachrichtigungen für **{klasse_upper}**.",
            ephemeral=True,
        )
        return

    try:
        await member.add_roles(rolle, reason=f"Klasse {klasse_upper} per /class add")
        stufen_info = await _stufen_rolle_hinzufuegen(member, guild, klasse_upper)

        antwort = f"✅ Du erhältst jetzt Benachrichtigungen für **{klasse_upper}**."
        if stufen_info:
            antwort += f"\n↳ Stufen-Rolle **{stufen_info}** wurde ebenfalls vergeben."
        await interaction.response.send_message(antwort, ephemeral=True)
        log.info("%s hat Klasse %s hinzugefügt", member.display_name, klasse_upper)
    except discord.Forbidden:
        await interaction.response.send_message(
            "❌ Ich habe keine Berechtigung, Rollen zu vergeben.", ephemeral=True,
        )
    except discord.HTTPException as e:
        await interaction.response.send_message(f"❌ Fehler: {e}", ephemeral=True)


# ─── /class remove ───────────────────────────────────────────────────────────

@class_group.command(name="remove", description="Deaktiviere Benachrichtigungen für eine Klasse")
@app_commands.describe(klasse="Die Klasse, für die du keine Benachrichtigungen mehr möchtest")
@app_commands.autocomplete(klasse=klasse_autocomplete)
async def cmd_remove(interaction: discord.Interaction, klasse: str) -> None:
    if not _check_channel(interaction):
        await interaction.response.send_message(
            "❌ Dieser Befehl funktioniert nur in den dafür vorgesehenen Channels.",
            ephemeral=True,
        )
        return

    klasse_upper = klasse.upper()

    if klasse_upper not in _klassen:
        await interaction.response.send_message(
            f"❌ Klasse **{klasse}** existiert nicht.", ephemeral=True,
        )
        return

    rolle_id = _klassen[klasse_upper]["rolle_id"]
    if rolle_id == 0:
        await interaction.response.send_message(
            f"⚠️ Für Klasse **{klasse_upper}** ist noch keine Rolle konfiguriert.",
            ephemeral=True,
        )
        return

    guild = interaction.guild
    if guild is None:
        return

    rolle = guild.get_role(rolle_id)
    if rolle is None:
        await interaction.response.send_message(
            f"⚠️ Rolle für **{klasse_upper}** nicht gefunden.", ephemeral=True,
        )
        return

    member = interaction.user
    if not isinstance(member, discord.Member):
        return

    if rolle not in member.roles:
        await interaction.response.send_message(
            f"ℹ️ Du hast keine Benachrichtigungen für **{klasse_upper}**.",
            ephemeral=True,
        )
        return

    try:
        await member.remove_roles(rolle, reason=f"Klasse {klasse_upper} per /class remove")
        stufen_info = await _stufen_rolle_entfernen(member, guild, klasse_upper)

        antwort = f"✅ Benachrichtigungen für **{klasse_upper}** deaktiviert."
        if stufen_info:
            antwort += f"\n↳ Stufen-Rolle **{stufen_info}** wurde ebenfalls entfernt."
        await interaction.response.send_message(antwort, ephemeral=True)
        log.info("%s hat Klasse %s entfernt", member.display_name, klasse_upper)
    except discord.Forbidden:
        await interaction.response.send_message(
            "❌ Ich habe keine Berechtigung, Rollen zu entfernen.", ephemeral=True,
        )
    except discord.HTTPException as e:
        await interaction.response.send_message(f"❌ Fehler: {e}", ephemeral=True)


# ─── /class remove-all ───────────────────────────────────────────────────────

@class_group.command(name="remove-all", description="Entferne alle Klassen-Benachrichtigungen")
async def cmd_remove_all(interaction: discord.Interaction) -> None:
    if not _check_channel(interaction):
        await interaction.response.send_message(
            "❌ Dieser Befehl funktioniert nur in den dafür vorgesehenen Channels.",
            ephemeral=True,
        )
        return

    member = interaction.user
    guild = interaction.guild
    if not isinstance(member, discord.Member) or guild is None:
        return

    entfernt = []
    for klasse, info in _klassen.items():
        rolle_id = info.get("rolle_id", 0)
        if rolle_id:
            rolle = guild.get_role(rolle_id)
            if rolle and rolle in member.roles:
                entfernt.append((klasse, rolle))

    if not entfernt:
        await interaction.response.send_message(
            "ℹ️ Du hast aktuell keine Klassen abonniert.", ephemeral=True,
        )
        return

    try:
        rollen = [r for _, r in entfernt]

        stufen_entfernt: set[str] = set()
        for klasse, _ in entfernt:
            stufe = _stufe_aus_klasse(klasse)
            if stufe:
                rolle_id = _stufen_rollen.get(stufe, 0)
                if rolle_id:
                    stufen_rolle = guild.get_role(rolle_id)
                    if stufen_rolle and stufen_rolle in member.roles:
                        rollen.append(stufen_rolle)
                        stufen_entfernt.add(f"Klasse {stufe}")

        await member.remove_roles(*rollen, reason="Alle Klassen per /class remove-all")

        klassen_namen = ", ".join(sorted(k for k, _ in entfernt))
        antwort = f"✅ **{len(entfernt)}** Klassen entfernt: {klassen_namen}"
        if stufen_entfernt:
            antwort += f"\n↳ Stufen-Rollen entfernt: {', '.join(sorted(stufen_entfernt))}"
        await interaction.response.send_message(antwort, ephemeral=True)
        log.info("%s hat alle Klassen entfernt (%d)", member.display_name, len(entfernt))
    except discord.Forbidden:
        await interaction.response.send_message(
            "❌ Ich habe keine Berechtigung, Rollen zu entfernen.", ephemeral=True,
        )
    except discord.HTTPException as e:
        await interaction.response.send_message(f"❌ Fehler: {e}", ephemeral=True)


# ─── /class list ─────────────────────────────────────────────────────────────

@class_group.command(name="list", description="Zeige deine abonnierten Klassen")
async def cmd_list(interaction: discord.Interaction) -> None:
    if not _check_channel(interaction):
        await interaction.response.send_message(
            "❌ Dieser Befehl funktioniert nur in den dafür vorgesehenen Channels.",
            ephemeral=True,
        )
        return

    member = interaction.user
    guild = interaction.guild
    if not isinstance(member, discord.Member) or guild is None:
        return

    abonniert = []
    for klasse, info in _klassen.items():
        rolle_id = info.get("rolle_id", 0)
        if rolle_id:
            rolle = guild.get_role(rolle_id)
            if rolle and rolle in member.roles:
                abonniert.append(klasse)

    if not abonniert:
        await interaction.response.send_message(
            "ℹ️ Du hast aktuell keine Klassen abonniert.", ephemeral=True,
        )
        return

    embed = discord.Embed(
        title=f"📌 Deine Klassen ({len(abonniert)})",
        description=", ".join(sorted(abonniert)),
        color=0x57F287,
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


# ─── /classes ─────────────────────────────────────────────────────────────────

@bot.tree.command(name="classes", description="Zeige alle verfügbaren Klassen")
async def cmd_classes(interaction: discord.Interaction) -> None:
    if not _check_channel(interaction):
        await interaction.response.send_message(
            "❌ Dieser Befehl funktioniert nur in den dafür vorgesehenen Channels.",
            ephemeral=True,
        )
        return

    stufen: dict[str, list[str]] = {}
    for klasse in sorted(_klassen.keys()):
        stufe = _stufe_aus_klasse(klasse)
        stufen.setdefault(stufe, []).append(klasse)

    lines = []
    for stufe in sorted(stufen.keys(), key=int):
        lines.append(f"**Klasse {stufe}:** {', '.join(stufen[stufe])}")

    embed = discord.Embed(
        title="📚 Verfügbare Klassen",
        description="\n".join(lines),
        color=0x5865F2,
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


# ─── Stufen-Rollen Hilfsfunktionen ───────────────────────────────────────────

def _stufe_aus_klasse(klasse: str) -> str:
    """Extrahiert die Stufennummer aus einem Klassennamen, z.B. '8A' → '8', '10B' → '10'."""
    match = re.match(r"(\d+)", klasse)
    return match.group(1) if match else ""


def _klassen_der_stufe(stufe: str) -> list[str]:
    """Gibt alle Klassennamen zurück, die zur angegebenen Stufe gehören."""
    return [k for k in _klassen if _stufe_aus_klasse(k) == stufe]


async def _stufen_rolle_hinzufuegen(
    member: discord.Member, guild: discord.Guild, klasse: str,
) -> str | None:
    """Vergibt die allgemeine Stufen-Rolle (z.B. 'Klasse 8'), falls konfiguriert."""
    stufe = _stufe_aus_klasse(klasse)
    if not stufe:
        return None

    rolle_id = _stufen_rollen.get(stufe, 0)
    if not rolle_id:
        return None

    rolle = guild.get_role(rolle_id)
    if not rolle or rolle in member.roles:
        return None

    await member.add_roles(rolle, reason=f"Stufen-Rolle Klasse {stufe}")
    log.info("%s: Stufen-Rolle Klasse %s vergeben", member.display_name, stufe)
    return f"Klasse {stufe}"


async def _stufen_rolle_entfernen(
    member: discord.Member, guild: discord.Guild, klasse: str,
) -> str | None:
    """Entfernt die Stufen-Rolle, falls der Nutzer keine andere Klasse dieser Stufe mehr hat."""
    stufe = _stufe_aus_klasse(klasse)
    if not stufe:
        return None

    rolle_id = _stufen_rollen.get(stufe, 0)
    if not rolle_id:
        return None

    stufen_rolle = guild.get_role(rolle_id)
    if not stufen_rolle or stufen_rolle not in member.roles:
        return None

    for andere_klasse in _klassen_der_stufe(stufe):
        if andere_klasse == klasse:
            continue
        andere_rolle_id = _klassen[andere_klasse].get("rolle_id", 0)
        if andere_rolle_id:
            andere_rolle = guild.get_role(andere_rolle_id)
            if andere_rolle and andere_rolle in member.roles:
                return None

    await member.remove_roles(stufen_rolle, reason=f"Keine Klasse in Stufe {stufe} mehr")
    log.info("%s: Stufen-Rolle Klasse %s entfernt", member.display_name, stufe)
    return f"Klasse {stufe}"


# ─── Command-Gruppe registrieren & starten ──────────────────────────────────

bot.tree.add_command(class_group)


def main() -> None:
    token = config.get("bot_token", "")
    if not token:
        log.error("Kein gültiger bot_token in config.json!")
        return
    bot.run(token, log_handler=None)


if __name__ == "__main__":
    main()
