"""Schedule-Admin Bot – Admins können per /message in beliebige Channels schreiben."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import discord
from discord import app_commands

# ─── Logging ─────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("Schedule-Admin")
logging.getLogger("discord").setLevel(logging.ERROR)

# ─── Konfiguration laden ─────────────────────────────────────────────────────

CONFIG_PATH = Path(__file__).parent / "config.json"

PING_REPLY_MESSAGE = "Bei Fragen wende dich bitte an das Moderationsteam."


def load_config() -> dict:
    """Lädt die zentrale Konfigurationsdatei."""
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


# ─── Bot Setup ───────────────────────────────────────────────────────────────

class AdminBot(discord.Client):
    """Discord Client mit Slash-Command für Nachrichtenversand."""

    def __init__(self, config: dict) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.messages = True
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self._config = config
        self._guild_id = config["guild_id"]
        self._delete_channels = {
            config.get("command_channel_id", 0), config.get("extra_delete_channel_id", 0),
        } - {0}
        self._pending_targets: dict[tuple[int, int], int] = {}

    async def setup_hook(self) -> None:
        guild = discord.Object(id=self._guild_id)
        self.tree.copy_global_to(guild=guild)
        await self.tree.sync(guild=guild)
        log.info("Slash Commands synchronisiert (Guild %s)", self._guild_id)

    async def on_ready(self) -> None:
        log.info("Schedule-Admin eingeloggt als %s", self.user)

    async def on_message(self, message: discord.Message) -> None:
        """Leitet vorbereitete Nachrichten weiter und löscht normale Chat-Nachrichten in Command-Channels."""
        if message.author.bot:
            return

        if self.user and self.user in message.mentions:
            await message.channel.send(PING_REPLY_MESSAGE)
            return

        if message.guild is not None:
            key = (message.guild.id, message.author.id)
            target_channel_id = self._pending_targets.get(key)

            if target_channel_id is not None:
                target_channel = message.guild.get_channel(target_channel_id)
                if not isinstance(target_channel, discord.TextChannel):
                    await message.channel.send("Ziel-Channel nicht gefunden. Bitte /message erneut ausführen.")
                    self._pending_targets.pop(key, None)
                    return

                if not message.content:
                    await message.channel.send("Leere Nachricht kann nicht gesendet werden. Bitte Text senden.")
                    return

                try:
                    if len(message.content) <= 4096:
                        embed = discord.Embed(
                            description=message.content,
                            color=discord.Color.blurple(),
                        )
                        await target_channel.send(embed=embed)
                    else:
                        await target_channel.send(message.content)
                        await message.channel.send(
                            "⚠️ Nachricht war zu lang für ein Embed und wurde als normaler Text gesendet.",
                        )
                    await message.channel.send(f"✅ Nachricht an {target_channel.mention} gesendet.")
                    log.info(
                        "%s hat per /message Nachricht an #%s gesendet: %s",
                        message.author.display_name,
                        target_channel.name,
                        message.content[:100],
                    )
                except discord.Forbidden:
                    await message.channel.send(
                        f"Ich habe keine Berechtigung, in {target_channel.mention} zu schreiben.",
                    )
                except discord.HTTPException as e:
                    await message.channel.send(f"Fehler beim Senden: {e}")
                finally:
                    self._pending_targets.pop(key, None)

                if message.channel.id in self._delete_channels:
                    try:
                        await message.delete()
                    except (discord.Forbidden, discord.HTTPException):
                        pass
                return

        if message.channel.id not in self._delete_channels:
            return
        if message.interaction is not None:
            return
        try:
            await message.delete()
            log.info(
                "Nachricht von %s in #%s gelöscht (kein Slash-Command)",
                message.author.display_name, message.channel.name,
            )
        except discord.Forbidden:
            log.warning("Keine Berechtigung, Nachricht in #%s zu löschen", message.channel.name)
        except discord.HTTPException as e:
            log.warning("Fehler beim Löschen: %s", e)


# ─── Bot-Instanz ─────────────────────────────────────────────────────────────

config = load_config()
bot = AdminBot(config)


# ─── /message ────────────────────────────────────────────────────────────────

@bot.tree.command(name="message", description="Aktiviere den Nachrichtversand für deine nächste Nachricht")
@app_commands.describe(
    channel_id="Die Channel-ID des Zielchannels",
)
@app_commands.default_permissions(administrator=True)
async def message(
    interaction: discord.Interaction,
    channel_id: str,
) -> None:
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message(
            "Dieser Befehl kann nur auf dem Server verwendet werden.", ephemeral=True,
        )
        return

    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message(
            "Du brauchst Administrator-Rechte für diesen Befehl.", ephemeral=True,
        )
        return

    parsed_channel_id = "".join(char for char in channel_id if char.isdigit())
    if not parsed_channel_id:
        await interaction.response.send_message(
            "Bitte eine gültige Channel-ID angeben.", ephemeral=True,
        )
        return

    target_channel = interaction.guild.get_channel(int(parsed_channel_id))
    if not isinstance(target_channel, discord.TextChannel):
        await interaction.response.send_message(
            "Channel nicht gefunden oder kein Text-Channel.", ephemeral=True,
        )
        return

    bot._pending_targets[(interaction.guild.id, interaction.user.id)] = target_channel.id

    await interaction.response.send_message(
        (
            f"✅ Aktiviert für {target_channel.mention}. "
            "Sende jetzt deine nächste normale Nachricht – sie wird 1:1 in den Zielchannel kopiert."
        ),
    )
    log.info("%s hat /message für #%s aktiviert", interaction.user.display_name, target_channel.name)


# ─── Einstiegspunkt ─────────────────────────────────────────────────────────

def main() -> None:
    token = config.get("admin_bot_token", "")
    if not token or token == "DEIN_ADMIN_BOT_TOKEN_HIER":
        log.error("Kein gültiger admin_bot_token in config.json!")
        return
    bot.run(token, log_handler=None)


if __name__ == "__main__":
    main()
