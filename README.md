# Vertretungsplan

![Python](https://img.shields.io/badge/Python-3.11%2B-1769aa) ![Discord](https://img.shields.io/badge/Discord-Bots-356ac3)

A self-hosted Python system that turns school schedule changes into Discord alerts. Students subscribe to class roles instead of checking the portal repeatedly. The bots separate plan ingestion, role subscriptions, administrative messaging, and analytics.

> **Public copy:** This repository is a sanitized copy of the original, private Vertretungsplan repository. It is not the production repository and does not include its Git history, live configuration, or school data.

## How it works

| Component | Responsibility |
| --- | --- |
| [Updates](schedule_updates.py) | Reads HTML plans from a Moodle portal and posts Discord embeds for today, tomorrow, elective courses, and daily notices. Uses local caches to reduce duplicate alerts. |
| [Roles](schedule_roles.py) | Manages class subscriptions through `/class add`, `/class remove`, `/class remove-all`, `/class list`, and `/classes`. |
| [Admin](schedule_admin.py) | Lets an administrator use `/message` to forward their next message to a selected channel. |
| [Analytics](schedule_analytics.py) | Reads posted substitution embeds and renders class rankings and a chart with Matplotlib. |

[`start.py`](start.py) supervises the four processes and restarts bots that exit. Gateway interactions use `discord.py`; portal retrieval and Discord REST requests use `requests`.

## Run the offline tests

Install Python 3.11 or newer. Create an isolated environment with `python -m venv .venv` and activate it with `source .venv/bin/activate` on macOS/Linux or `.venv\Scripts\Activate.ps1` in PowerShell. Then run:

```sh
python -m pip install -r requirements.txt
python -m unittest discover -v
```

The tests cover daily-notice deduplication and recovery, proxy isolation, and restart behavior. They do not require credentials or send Discord messages.

## Self-hosting

1. Copy [`config.example.json`](config.example.json) to `config.json`. Set your authorized portal credentials and plan URLs, Discord bot tokens, server ID, and class routing. Leave unused optional destination IDs at `0`. Never commit the filled-in file.
2. Invite the four bot applications with only the permissions they need. The Roles bot needs the Server Members intent and must sit above the roles it assigns. Enable Message Content for the Admin bot; grant it message deletion permissions only in channels deliberately configured for moderation.
3. Run `python start.py`. Stop the supervisor with Ctrl+C. To run just one configured bot, use its entry-point script directly.

The parser expects a specific HTML table structure, so other school portals may need an adapter. Use a test Discord server before enabling production notifications. Live Discord and Moodle integration was not tested for this snapshot. No open-source license has been added.
