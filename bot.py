"""REDLIST Discord bot.

This file is designed to work with the REDLIST Apps Script API in Code.gs.
Configure the environment variables listed near the end of this file before
starting it on Render. Do not put Discord/API secrets in this source file.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import threading
from dataclasses import dataclass
from typing import Any, Optional

import discord
import requests
from discord import app_commands
from discord.ext import commands, tasks
from flask import Flask, jsonify


# ---------------------------------------------------------------------------
# Configuration: IDs supplied for the REDLIST server and its forum posts.
# ---------------------------------------------------------------------------

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
SHEET_URL = os.getenv("SHEET_URL", "").strip()
API_SECRET = os.getenv("API_SECRET", "").strip()
GUILD_ID = int(os.getenv("GUILD_ID", "1575676240948625548"))

CAPTURES_CHANNEL_ID = 1575698843046117446
GENERAL_CHANNEL_ID = 1575676242181624009
ADMIN_ROLE_ID = 1576126278451597403
MANUAL_CHANNEL_ID = 1576490712302755870

GOAT_ROLE_IDS = {
    "principiante": 1576409208478503113,
    "entusiasta": 1577882994646196285,
    "medio": 1577883502425407488,
    "avanzado": 1577884072074813570,
    "maestro": 1577884348214943895,
}
MEMBER_ROLE_ID = 1576264863708090379

# Each ID is an existing modality post (a thread) inside its forum.
RANKING_THREADS = {
    "Circuito": 1578558248951484507,
    "Sprint": 1578558559988351106,
    "Aceleración": 1578558675486769295,
    "Drift": 1578558769628053615,
    "Calle X": 1578558859264655574,
    "U.R.L.": 1578558966626258975,
}

UPDATE_THREADS = {
    1578475293188821052: "Circuito",
    1578475749306925096: "Sprint",
    1578475979569893497: "Aceleración",
    1578476194876227764: "Drift",
    1578476473696919645: "Calle X",
    1578476623974375605: "U.R.L.",
}

PAGE_SIZE = 5
MAPS_PER_MENU_PAGE = 24  # 24 maps + the 25th option: “Ver más mapas”.
PERSONAL_PAGE_SIZE = 10
GOAT_PAGE_SIZE = 20

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("REDLIST")


# ---------------------------------------------------------------------------
# Apps Script API client.
# ---------------------------------------------------------------------------

class RedlistAPIError(RuntimeError):
    pass


def api_request(action: str, **values: Any) -> dict[str, Any]:
    if not SHEET_URL:
        raise RedlistAPIError("Falta SHEET_URL en las variables de Render.")
    if not API_SECRET:
        raise RedlistAPIError("Falta API_SECRET en las variables de Render.")
    payload = {"action": action, "apiSecret": API_SECRET, **values}
    try:
        response = requests.post(SHEET_URL, json=payload, timeout=35)
        response.raise_for_status()
        result = response.json()
    except requests.RequestException as exc:
        raise RedlistAPIError(f"No se pudo conectar con la Sheet: {exc}") from exc
    except ValueError as exc:
        raise RedlistAPIError("La Sheet devolvió una respuesta que no es JSON.") from exc
    if not isinstance(result, dict) or not result.get("ok"):
        message = result.get("error", "La Sheet rechazó la operación.") if isinstance(result, dict) else "Respuesta inválida de la Sheet."
        raise RedlistAPIError(str(message))
    return result


async def api(action: str, **values: Any) -> dict[str, Any]:
    """Run blocking requests in a worker thread so Discord stays responsive."""
    return await asyncio.to_thread(api_request, action, **values)


async def get_config() -> list[dict[str, Any]]:
    result = await api("getConfig")
    return result.get("data", [])


async def get_personal_records(user_id: int) -> list[dict[str, Any]]:
    result = await api("getPersonalRecords", userId=str(user_id))
    return result.get("data", [])


async def get_map_ranking(parameter: dict[str, Any]) -> dict[str, Any]:
    return await api(
        "getMapRanking",
        game=parameter["game"],
        modality=parameter["modality"],
        map=parameter["map"],
    )


async def get_goat_counts() -> dict[str, int]:
    result = await api("getGoatCounts")
    return {str(user_id): int(count) for user_id, count in result.get("data", {}).items()}


# ---------------------------------------------------------------------------
# Formatting and rule helpers.
# ---------------------------------------------------------------------------

def map_key(game: str, modality: str, map_name: str) -> str:
    return "\x1f".join(part.strip().casefold() for part in (game, modality, map_name))


def parameter_key(parameter: dict[str, Any]) -> str:
    return map_key(parameter["game"], parameter["modality"], parameter["map"])


def format_time(seconds_value: Any) -> str:
    try:
        total_centiseconds = round(float(seconds_value) * 100)
    except (TypeError, ValueError):
        return "—"
    minutes, remainder = divmod(total_centiseconds, 6000)
    seconds, centiseconds = divmod(remainder, 100)
    return f"{minutes}:{seconds:02d}.{centiseconds:02d}"


def format_result(record: dict[str, Any]) -> str:
    if str(record.get("modality", "")).casefold() == "drift":
        points = record.get("points")
        try:
            points_text = f"{int(float(points)):,}".replace(",", ".")
        except (TypeError, ValueError):
            points_text = str(points or "—")
        return f"{points_text} puntos"
    return format_time(record.get("timeSeconds"))


def required_laps_text(parameter: dict[str, Any]) -> str:
    if not parameter.get("lapsApplicable"):
        return "No aplica"
    return str(parameter.get("requiredLaps", ""))


def is_update_role(member: discord.Member) -> bool:
    allowed = {GOAT_ROLE_IDS["medio"], GOAT_ROLE_IDS["avanzado"], GOAT_ROLE_IDS["maestro"]}
    return any(role.id in allowed for role in member.roles)


def has_admin_role(member: discord.Member) -> bool:
    return any(role.id == ADMIN_ROLE_ID for role in member.roles)


def violation(point: int, reason: str) -> str:
    return (
        f"Tu registro no se puede efectuar por vulneración del reglamento, punto **{point}**. "
        f"{reason}\nConsulta <#{MANUAL_CHANNEL_ID}>."
    )


def result_improves(modality: str, candidate: float, previous: dict[str, Any]) -> bool:
    if modality.casefold() == "drift":
        try:
            return candidate > float(previous.get("points"))
        except (TypeError, ValueError):
            return False
    try:
        return candidate < float(previous.get("timeSeconds"))
    except (TypeError, ValueError):
        return False


def encode_marker(parameter: dict[str, Any], visible: int) -> str:
    raw = json.dumps(
        [parameter["game"], parameter["modality"], parameter["map"], parameter.get("requiredLaps")],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    marker = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return f"REDLIST_MAP:{marker}:N={visible}"


def decode_marker(footer: str) -> Optional[tuple[str, str, str, str, int]]:
    if not footer.startswith("REDLIST_MAP:"):
        return None
    try:
        _, marker, count_part = footer.split(":", 2)
        padding = "=" * (-len(marker) % 4)
        game, modality, map_name, laps = json.loads(base64.urlsafe_b64decode(marker + padding))
        visible = int(count_part.removeprefix("N="))
        return str(game), str(modality), str(map_name), str(laps), visible
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


def rank_embed(parameter: dict[str, Any], rows: list[dict[str, Any]], visible: int = PAGE_SIZE, inactive: bool = False) -> discord.Embed:
    title = f"{parameter['map']} — {parameter['game']}"
    laps = required_laps_text(parameter)
    if laps != "No aplica":
        title += f" · {laps} vueltas"
    embed = discord.Embed(title=title, color=discord.Color.red())
    if inactive:
        embed.description = "Este mapa no está activo actualmente en REDLIST. Los registros históricos se conservan."
        embed.set_footer(text=encode_marker(parameter, visible))
        return embed
    if not rows:
        embed.description = "Aún no hay registros vigentes para este mapa."
    else:
        display_rows = rows[:visible]
        lines = []
        for index, row in enumerate(display_rows, start=1):
            user_id = str(row.get("userId", ""))
            result = format_result(row)
            lines.append(f"**{index}.** <@{user_id}> — **{result}**")
        embed.description = "\n".join(lines)
    embed.set_footer(text=encode_marker(parameter, visible))
    return embed


def personal_embed(records: list[dict[str, Any]], page: int) -> discord.Embed:
    start = page * PERSONAL_PAGE_SIZE
    subset = records[start:start + PERSONAL_PAGE_SIZE]
    total_pages = max(1, (len(records) + PERSONAL_PAGE_SIZE - 1) // PERSONAL_PAGE_SIZE)
    embed = discord.Embed(title="Tus récords REDLIST", color=discord.Color.red())
    if not records:
        embed.description = "Todavía no tienes récords vigentes en mapas activos."
    else:
        lines = []
        for item in subset:
            title = f"{item.get('map')} — {item.get('game')} · {item.get('modality')}"
            goat = " · 🐐 GOAT" if item.get("isGoat") else ""
            laps = item.get("laps")
            lap_text = f" · {laps} vueltas" if laps and str(laps).casefold() != "no aplica" else ""
            lines.append(f"**{title}**\n{format_result(item)}{lap_text}{goat}")
        embed.description = "\n\n".join(lines)
    embed.set_footer(text=f"Página {page + 1}/{total_pages} · {len(records)} mapas con récord")
    return embed


def goat_embed(entries: list[tuple[str, str, int]], page: int) -> discord.Embed:
    start = page * GOAT_PAGE_SIZE
    subset = entries[start:start + GOAT_PAGE_SIZE]
    total_pages = max(1, (len(entries) + GOAT_PAGE_SIZE - 1) // GOAT_PAGE_SIZE)
    embed = discord.Embed(title="Ranking general de GOATs", color=discord.Color.gold())
    if not entries:
        embed.description = "Todavía no hay miembros con GOATs vigentes."
    else:
        embed.description = "\n".join(
            f"**{start + index}.** {name} — **{count} GOAT{'s' if count != 1 else ''}**"
            for index, (user_id, name, count) in enumerate(subset, start=1)
        )
    embed.set_footer(text=f"Página {page + 1}/{total_pages} · {len(entries)} miembros")
    return embed


# ---------------------------------------------------------------------------
# Discord bot and persistent ranking messages.
# ---------------------------------------------------------------------------

intents = discord.Intents.default()
intents.guilds = True
intents.members = False  # Individual members are fetched on demand; no Members Intent required.
intents.messages = True
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)
GUILD_OBJECT = discord.Object(id=GUILD_ID)
_ranking_message_cache: dict[str, tuple[int, int]] = {}
_persistent_views_loaded = False
_catalog_fingerprint: Optional[tuple[tuple[str, str, str, str], ...]] = None
_user_submit_locks: dict[int, asyncio.Lock] = {}


@dataclass
class RecordFlow:
    owner_id: int
    evidence_url: str
    source_message_url: str
    channel_kind: str  # "new" in captures; "update" in the GOAT forum.
    fixed_modality: Optional[str] = None


async def fetch_member(guild: discord.Guild, user_id: int) -> Optional[discord.Member]:
    member = guild.get_member(user_id)
    if member is not None:
        return member
    try:
        return await guild.fetch_member(user_id)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        return None


def tier_role_id(goat_count: int) -> int:
    if goat_count >= 30:
        return GOAT_ROLE_IDS["maestro"]
    if goat_count >= 15:
        return GOAT_ROLE_IDS["avanzado"]
    if goat_count >= 7:
        return GOAT_ROLE_IDS["medio"]
    if goat_count >= 3:
        return GOAT_ROLE_IDS["entusiasta"]
    if goat_count >= 1:
        return GOAT_ROLE_IDS["principiante"]
    return MEMBER_ROLE_ID


async def assign_goat_role(guild: discord.Guild, user_id: int, goat_count: int) -> Optional[str]:
    member = await fetch_member(guild, user_id)
    if member is None:
        return f"No encontré en el servidor al miembro con ID {user_id}; sus roles no se pudieron actualizar."
    all_managed_ids = set(GOAT_ROLE_IDS.values()) | {MEMBER_ROLE_ID}
    desired_id = tier_role_id(goat_count)
    remove = [role for role in member.roles if role.id in all_managed_ids and role.id != desired_id]
    current_ids = {role.id for role in member.roles}
    add_role = guild.get_role(desired_id)
    if add_role is None:
        return f"No existe el rol configurado con ID {desired_id}."
    add = [] if desired_id in current_ids else [add_role]
    try:
        if remove or add:
            await member.edit(roles=[r for r in member.roles if r not in remove] + add, reason="Actualización automática de roles REDLIST")
        return None
    except discord.Forbidden:
        return "Discord no permitió reasignar los roles: revisa que REDLIST tenga Administrar roles y que su rol esté por encima de los roles GOAT y Miembro."
    except discord.HTTPException as exc:
        return f"Discord rechazó la actualización de roles: {exc}"


async def update_changed_goat_roles(guild: discord.Guild, before: dict[str, int], after: dict[str, int]) -> list[str]:
    errors: list[str] = []
    affected = set(before) | set(after)
    for user_id in affected:
        old_count = int(before.get(user_id, 0))
        new_count = int(after.get(user_id, 0))
        if old_count != new_count:
            error = await assign_goat_role(guild, int(user_id), new_count)
            if error:
                errors.append(error)
    return errors


async def get_thread(thread_id: int) -> Optional[discord.Thread]:
    channel = bot.get_channel(thread_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(thread_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
            log.error("No se pudo abrir el hilo %s: %s", thread_id, exc)
            return None
    if isinstance(channel, discord.Thread):
        if channel.archived:
            try:
                await channel.edit(archived=False, reason="REDLIST actualiza el ranking de esta modalidad")
            except discord.HTTPException as exc:
                log.error("No se pudo reabrir el hilo %s: %s", thread_id, exc)
                return None
        return channel
    log.error("El ID %s no corresponde a un hilo de foro.", thread_id)
    return None


async def refresh_ranking_post(parameter: dict[str, Any], rows: Optional[list[dict[str, Any]]] = None) -> Optional[discord.Message]:
    thread_id = RANKING_THREADS.get(parameter["modality"])
    if thread_id is None:
        log.error("No hay hilo de ranking configurado para la modalidad %s.", parameter["modality"])
        return None
    thread = await get_thread(thread_id)
    if thread is None:
        return None
    key = parameter_key(parameter)
    cached = _ranking_message_cache.get(key)
    message: Optional[discord.Message] = None
    if cached and cached[0] == thread_id:
        try:
            message = await thread.fetch_message(cached[1])
        except (discord.NotFound, discord.HTTPException):
            _ranking_message_cache.pop(key, None)

    if message is None:
        async for candidate in thread.history(limit=None, oldest_first=True):
            if candidate.embeds and decode_marker(candidate.embeds[0].footer.text or ""):
                decoded = decode_marker(candidate.embeds[0].footer.text or "")
                if decoded and map_key(decoded[0], decoded[1], decoded[2]) == key:
                    message = candidate
                    _ranking_message_cache[key] = (thread_id, candidate.id)
                    break

    if rows is None:
        result = await get_map_ranking(parameter)
        rows = result.get("data", [])
    visible = PAGE_SIZE
    if message and message.embeds:
        decoded = decode_marker(message.embeds[0].footer.text or "")
        if decoded:
            visible = decoded[4]
    visible = 10 if visible > 5 else 5
    embed = rank_embed(parameter, rows, visible)
    view = PublicRankingView(parameter, visible)
    if message is None:
        message = await thread.send(embed=embed, view=view)
        _ranking_message_cache[key] = (thread_id, message.id)
    else:
        await message.edit(embed=embed, view=view)
    if message:
        try:
            bot.add_view(PublicRankingView(parameter, visible), message_id=message.id)
        except (ValueError, discord.ClientException):
            pass
    return message


async def sync_ranking_forums() -> tuple[int, int]:
    """Create missing map replies in existing modality posts; never create modality posts."""
    parameters = await get_config()
    active = {parameter_key(p): p for p in parameters}
    found: dict[str, tuple[discord.Message, int, dict[str, Any]]] = {}

    for modality, thread_id in RANKING_THREADS.items():
        thread = await get_thread(thread_id)
        if thread is None:
            continue
        async for message in thread.history(limit=None, oldest_first=True):
            if not message.embeds:
                continue
            decoded = decode_marker(message.embeds[0].footer.text or "")
            if not decoded:
                continue
            game, saved_modality, map_name, saved_laps, visible = decoded
            if saved_modality != modality:
                continue
            key = map_key(game, saved_modality, map_name)
            parameter = active.get(key)
            if parameter is not None:
                found[key] = (message, thread_id, parameter)
            else:
                # Keep historical posts and data, but make an inactive map clear in Discord.
                inactive_parameter = {
                    "game": game,
                    "modality": saved_modality,
                    "map": map_name,
                    "requiredLaps": saved_laps,
                    "lapsApplicable": str(saved_laps).casefold() != "no aplica",
                }
                try:
                    await message.edit(embed=rank_embed(inactive_parameter, [], visible, inactive=True), view=None)
                except discord.HTTPException as exc:
                    log.warning("No se pudo marcar inactivo el mensaje de %s: %s", map_name, exc)

    created = 0
    refreshed = 0
    for key, parameter in active.items():
        thread_id = RANKING_THREADS.get(parameter["modality"])
        if thread_id is None:
            log.error("Modalidad nueva sin hilo de foro configurado: %s", parameter["modality"])
            continue
        item = found.get(key)
        if item is None:
            thread = await get_thread(thread_id)
            if thread is None:
                continue
            embed = rank_embed(parameter, [], PAGE_SIZE)
            message = await thread.send(embed=embed, view=PublicRankingView(parameter, PAGE_SIZE))
            _ranking_message_cache[key] = (thread_id, message.id)
            bot.add_view(PublicRankingView(parameter, PAGE_SIZE), message_id=message.id)
            created += 1
        else:
            message, old_thread_id, old_parameter = item
            _ranking_message_cache[key] = (old_thread_id, message.id)
            laps_changed = str(old_parameter.get("requiredLaps")) != str(parameter.get("requiredLaps"))
            was_inactive = (message.embeds[0].description or "").startswith("Este mapa no está activo") if message.embeds else False
            if laps_changed or was_inactive:
                try:
                    await refresh_ranking_post(parameter)
                    refreshed += 1
                except RedlistAPIError as exc:
                    log.error("No se pudo actualizar el ranking de %s: %s", parameter["map"], exc)
            else:
                decoded = decode_marker(message.embeds[0].footer.text or "") if message.embeds else None
                visible = decoded[4] if decoded else PAGE_SIZE
                try:
                    await message.edit(view=PublicRankingView(parameter, visible))
                    bot.add_view(PublicRankingView(parameter, visible), message_id=message.id)
                except discord.HTTPException:
                    pass

    log.info("Sincronización de foro terminada: %s mensajes nuevos, %s rankings revisados.", created, refreshed)
    return created, refreshed


async def catalog_refresh_loop_body() -> None:
    global _catalog_fingerprint
    try:
        parameters = await get_config()
        fingerprint = tuple(sorted(
            (str(p["game"]), str(p["modality"]), str(p["map"]), str(p.get("requiredLaps")))
            for p in parameters
        ))
        if fingerprint != _catalog_fingerprint:
            await sync_ranking_forums()
            _catalog_fingerprint = fingerprint
    except Exception:
        log.exception("Falló la revisión periódica de parametros.")


@tasks.loop(minutes=5)
async def catalog_refresh_loop() -> None:
    await catalog_refresh_loop_body()


@catalog_refresh_loop.before_loop
async def before_catalog_refresh() -> None:
    await bot.wait_until_ready()


@bot.event
async def on_ready() -> None:
    global _persistent_views_loaded, _catalog_fingerprint
    log.info("REDLIST conectado a Discord como %s (%s).", bot.user, getattr(bot.user, "id", "?"))
    if not _persistent_views_loaded:
        try:
            await sync_ranking_forums()
            parameters = await get_config()
            _catalog_fingerprint = tuple(sorted(
                (str(p["game"]), str(p["modality"]), str(p["map"]), str(p.get("requiredLaps")))
                for p in parameters
            ))
            _persistent_views_loaded = True
        except Exception:
            log.exception("REDLIST inició, pero no pudo sincronizar los rankings del foro.")
    if not catalog_refresh_loop.is_running():
        catalog_refresh_loop.start()


@bot.event
async def on_message(message: discord.Message) -> None:
    if message.author.bot:
        return
    image = next((attachment for attachment in message.attachments if attachment.content_type and attachment.content_type.startswith("image/")), None)
    if image is None:
        return

    if message.channel.id == CAPTURES_CHANNEL_ID:
        flow = RecordFlow(
            owner_id=message.author.id,
            evidence_url=message.jump_url,
            source_message_url=message.jump_url,
            channel_kind="new",
        )
        await message.reply(
            f"{message.author.mention}, usa el botón para iniciar el registro de esta captura.",
            view=StartRecordView(flow),
            mention_author=False,
        )
        return

    modality = UPDATE_THREADS.get(message.channel.id)
    if modality:
        flow = RecordFlow(
            owner_id=message.author.id,
            evidence_url=message.jump_url,
            source_message_url=message.jump_url,
            channel_kind="update",
            fixed_modality=modality,
        )
        await message.reply(
            f"{message.author.mention}, inicia desde aquí la solicitud para actualizar un récord de {modality}.",
            view=StartRecordView(flow),
            mention_author=False,
        )


# ---------------------------------------------------------------------------
# Registration interface: image -> mode/map -> form -> preview -> confirm.
# ---------------------------------------------------------------------------

class StartRecordView(discord.ui.View):
    def __init__(self, flow: RecordFlow):
        super().__init__(timeout=3600)
        self.flow = flow

    @discord.ui.button(label="Iniciar registro", style=discord.ButtonStyle.primary, emoji="🏁")
    async def start(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.user.id != self.flow.owner_id:
            await interaction.response.send_message("Esta captura pertenece a otra persona; inicia el registro desde tu propia publicación.", ephemeral=True)
            return
        # Acknowledge the button immediately: the Apps Script request can take
        # longer than Discord's three-second interaction response deadline.
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            parameters = await get_config()
        except RedlistAPIError as exc:
            await interaction.edit_original_response(content=f"REDLIST no pudo leer la configuración de mapas: {exc}", view=None)
            return
        modalities = sorted({p["modality"] for p in parameters if self.flow.fixed_modality is None or p["modality"] == self.flow.fixed_modality})
        if not modalities:
            await interaction.edit_original_response(content="No hay mapas activos disponibles para esta modalidad.", view=None)
            return
        if self.flow.fixed_modality:
            await interaction.edit_original_response(
                content=f"Selecciona el mapa de **{self.flow.fixed_modality}**. El juego aparece en cada opción.",
                view=MapSelectView(self.flow, parameters, self.flow.fixed_modality, 0),
            )
        else:
            await interaction.edit_original_response(
                content="Selecciona la modalidad. Después elegirás el mapa; cada opción indica también el juego.",
                view=ModalitySelectView(self.flow, parameters),
            )


class ModalitySelect(discord.ui.Select):
    def __init__(self, view_owner: "ModalitySelectView"):
        self.view_owner = view_owner
        options = [discord.SelectOption(label=name, value=name) for name in view_owner.modalities[:25]]
        super().__init__(placeholder="Elige una modalidad", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        modality = self.values[0]
        await interaction.response.edit_message(
            content=f"Selecciona un mapa de **{modality}**. Cada opción incluye el juego.",
            view=MapSelectView(self.view_owner.flow, self.view_owner.parameters, modality, 0),
        )


class ModalitySelectView(discord.ui.View):
    def __init__(self, flow: RecordFlow, parameters: list[dict[str, Any]]):
        super().__init__(timeout=300)
        self.flow = flow
        self.parameters = parameters
        self.modalities = sorted({p["modality"] for p in parameters})
        self.add_item(ModalitySelect(self))


class MapSelect(discord.ui.Select):
    def __init__(self, owner: "MapSelectView"):
        self.owner = owner
        subset = owner.maps[owner.offset:owner.offset + MAPS_PER_MENU_PAGE]
        options = [
            discord.SelectOption(
                label=f"{p['map']} ({p['game']})"[:100],
                description=f"{p['modality']} · {required_laps_text(p)} vueltas"[:100],
                value=str(index),
            )
            for index, p in enumerate(subset)
        ]
        has_more = owner.offset + MAPS_PER_MENU_PAGE < len(owner.maps)
        if has_more:
            options.append(discord.SelectOption(label="➡️ Ver más mapas", value="__more__"))
        super().__init__(placeholder=f"Mapas {owner.offset + 1}–{min(owner.offset + MAPS_PER_MENU_PAGE, len(owner.maps))} de {len(owner.maps)}", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        selected = self.values[0]
        if selected == "__more__":
            self.owner.offset += MAPS_PER_MENU_PAGE
            await interaction.response.edit_message(
                content=f"Mapas de **{self.owner.modality}**. Elige uno; el juego aparece en cada opción.",
                view=MapSelectView(self.owner.flow, self.owner.parameters, self.owner.modality, self.owner.offset),
            )
            return
        parameter = self.owner.maps[self.owner.offset + int(selected)]
        await interaction.response.send_modal(RecordModal(self.owner.flow, parameter))


class MapSelectView(discord.ui.View):
    def __init__(self, flow: RecordFlow, parameters: list[dict[str, Any]], modality: str, offset: int):
        super().__init__(timeout=300)
        self.flow = flow
        self.modality = modality
        self.parameters = parameters
        self.maps = sorted(
            [p for p in parameters if p["modality"] == modality],
            key=lambda p: (p["map"].casefold(), p["game"].casefold()),
        )
        self.offset = offset
        self.add_item(MapSelect(self))


class RecordModal(discord.ui.Modal):
    def __init__(self, flow: RecordFlow, parameter: dict[str, Any]):
        super().__init__(title="Registrar récord" if flow.channel_kind == "new" else "Actualizar récord")
        self.flow = flow
        self.parameter = parameter
        self.minutes: Optional[discord.ui.TextInput] = None
        self.seconds: Optional[discord.ui.TextInput] = None
        self.centiseconds: Optional[discord.ui.TextInput] = None
        self.points: Optional[discord.ui.TextInput] = None
        self.laps: Optional[discord.ui.TextInput] = None

        if parameter["modality"].casefold() == "drift":
            self.points = discord.ui.TextInput(
                label="Puntuación de Drift", placeholder="Ejemplo: 125000", min_length=1, max_length=15
            )
            self.add_item(self.points)
        else:
            self.minutes = discord.ui.TextInput(label="Minutos", placeholder="0", min_length=1, max_length=4)
            self.seconds = discord.ui.TextInput(label="Segundos (0–59)", placeholder="00", min_length=1, max_length=2)
            self.centiseconds = discord.ui.TextInput(label="Centésimas (0–99)", placeholder="00", min_length=1, max_length=2)
            self.add_item(self.minutes)
            self.add_item(self.seconds)
            self.add_item(self.centiseconds)

        if parameter.get("lapsApplicable"):
            self.laps = discord.ui.TextInput(
                label=f"Vueltas requeridas: {parameter['requiredLaps']}",
                placeholder=f"Escribe {parameter['requiredLaps']}", min_length=1, max_length=2,
            )
            self.add_item(self.laps)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            if self.points is not None:
                points = int(str(self.points.value).strip())
                if points <= 0:
                    raise ValueError("La puntuación debe ser mayor que cero.")
                result_value = float(points)
                time_seconds = None
            else:
                minutes = int(str(self.minutes.value).strip())
                seconds = int(str(self.seconds.value).strip())
                centiseconds = int(str(self.centiseconds.value).strip())
                if minutes < 0 or seconds < 0 or seconds > 59 or centiseconds < 0 or centiseconds > 99:
                    raise ValueError("Revisa los límites: segundos 0–59 y centésimas 0–99.")
                time_seconds = minutes * 60 + seconds + centiseconds / 100
                if time_seconds <= 0:
                    raise ValueError("El tiempo debe ser mayor que cero.")
                result_value = time_seconds
                points = None

            if self.parameter.get("lapsApplicable"):
                laps = int(str(self.laps.value).strip())
                if laps != int(self.parameter["requiredLaps"]):
                    await interaction.edit_original_response(content=violation(2, f"Este mapa exige {self.parameter['requiredLaps']} vueltas."), embed=None, view=None)
                    return
            else:
                laps = "No aplica"

            guild = interaction.guild
            if guild is None:
                await interaction.edit_original_response(content="El registro debe iniciarse dentro del servidor REDLIST.", embed=None, view=None)
                return
            member = await fetch_member(guild, self.flow.owner_id)
            if member is None:
                await interaction.edit_original_response(content="No pude verificar tu cuenta en el servidor. Intenta de nuevo.", embed=None, view=None)
                return

            # Re-fetch the live catalog and the member's current best before preview.
            parameters = await get_config()
            current_parameter = next((p for p in parameters if parameter_key(p) == parameter_key(self.parameter)), None)
            if current_parameter is None:
                await interaction.edit_original_response(content=violation(2, "El mapa ya no está activo en la configuración de REDLIST."), embed=None, view=None)
                return
            if str(current_parameter.get("requiredLaps")) != str(self.parameter.get("requiredLaps")):
                await interaction.edit_original_response(content="La configuración de vueltas cambió mientras preparabas el registro. Inicia de nuevo con el parámetro actualizado.", embed=None, view=None)
                return
            if current_parameter.get("lapsApplicable") and int(laps) != int(current_parameter["requiredLaps"]):
                await interaction.edit_original_response(content=violation(2, f"Este mapa exige {current_parameter['requiredLaps']} vueltas."), embed=None, view=None)
                return

            own_records = await get_personal_records(self.flow.owner_id)
            own = next((r for r in own_records if map_key(r["game"], r["modality"], r["map"]) == parameter_key(current_parameter)), None)
            previous_id = None
            is_update = self.flow.channel_kind == "update"
            if is_update and own is None:
                await interaction.edit_original_response(content=violation(6, "No tienes un récord vigente propio para actualizar en este mapa."), embed=None, view=None)
                return
            if not is_update and own is not None:
                await interaction.edit_original_response(content=violation(6, f"Ya tienes un récord vigente en este mapa. Las actualizaciones se presentan en <#{1578466575630078063}> y requieren un rol GOAT autorizado."), embed=None, view=None)
                return
            if is_update:
                if not is_update_role(member):
                    await interaction.edit_original_response(content=violation(6, "Las actualizaciones requieren actualmente el rol GOAT Medio, Avanzado o Maestro."), embed=None, view=None)
                    return
                board = await get_map_ranking(current_parameter)
                if str(board.get("goatUserId", "")) == str(self.flow.owner_id):
                    await interaction.edit_original_response(content=violation(6, "No se permite actualizar mientras conservas el GOAT de este mapa."), embed=None, view=None)
                    return
                if not result_improves(current_parameter["modality"], result_value, own):
                    await interaction.edit_original_response(content=violation(6, "El resultado nuevo debe mejorar tu récord vigente propio."), embed=None, view=None)
                    return
                previous_id = own.get("recordId")

            submission = {
                "ownerId": self.flow.owner_id,
                "parameter": current_parameter,
                "laps": laps,
                "timeSeconds": time_seconds,
                "points": points,
                "resultValue": result_value,
                "previousRecordId": previous_id,
                "isUpdate": is_update,
                "evidenceUrl": self.flow.evidence_url,
                "sourceMessageUrl": self.flow.source_message_url,
                "channelKind": self.flow.channel_kind,
            }
            embed = discord.Embed(title="Revisa tu registro REDLIST", color=discord.Color.orange())
            embed.add_field(name="Juego", value=current_parameter["game"], inline=True)
            embed.add_field(name="Modalidad", value=current_parameter["modality"], inline=True)
            embed.add_field(name="Mapa", value=current_parameter["map"], inline=True)
            embed.add_field(name="Resultado", value=format_result({"modality": current_parameter["modality"], "timeSeconds": time_seconds, "points": points}), inline=True)
            embed.add_field(name="Vueltas", value=str(laps), inline=True)
            embed.add_field(name="Tipo", value="Actualización" if is_update else "Récord nuevo", inline=True)
            embed.add_field(name="Evidencia", value=f"[Abrir captura]({self.flow.source_message_url})", inline=False)
            await interaction.edit_original_response(
                content="Confirma solo si todos los datos coinciden con la captura.",
                embed=embed,
                view=ConfirmRecordView(submission),
            )
        except ValueError as exc:
            await interaction.edit_original_response(content=violation(1, str(exc)), embed=None, view=None)
        except RedlistAPIError as exc:
            log.error("La API rechazó una preparación de registro: %s", exc)
            await interaction.edit_original_response(content=f"No pude validar el registro con la Sheet: {exc}", embed=None, view=None)
        except Exception:
            log.exception("Error al preparar una solicitud de registro.")
            await interaction.edit_original_response(content="Ocurrió un error al preparar el registro. No se añadió ninguna fila; inténtalo nuevamente más tarde.", embed=None, view=None)


class ConfirmRecordView(discord.ui.View):
    def __init__(self, submission: dict[str, Any]):
        super().__init__(timeout=300)
        self.submission = submission

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.submission["ownerId"]:
            await interaction.response.send_message("Solo quien inició este registro puede confirmarlo.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Confirmar", style=discord.ButtonStyle.success, emoji="✅")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        owner_id = int(self.submission["ownerId"])
        lock = _user_submit_locks.setdefault(owner_id, asyncio.Lock())
        async with lock:
            try:
                guild = interaction.guild
                if guild is None:
                    await interaction.edit_original_response(content="La confirmación debe hacerse dentro del servidor REDLIST.", embed=None, view=None)
                    return
                member = await fetch_member(guild, owner_id)
                if member is None:
                    await interaction.edit_original_response(content="No pude verificar tu cuenta en el servidor.", embed=None, view=None)
                    return
                parameters = await get_config()
                parameter = next((p for p in parameters if parameter_key(p) == parameter_key(self.submission["parameter"])), None)
                if parameter is None:
                    await interaction.edit_original_response(content=violation(2, "El mapa dejó de estar activo antes de la confirmación."), embed=None, view=None)
                    return
                if str(parameter.get("requiredLaps")) != str(self.submission["parameter"].get("requiredLaps")):
                    await interaction.edit_original_response(content="La configuración del mapa cambió. Inicia una solicitud nueva usando los datos actualizados.", embed=None, view=None)
                    return
                expected_laps = int(parameter["requiredLaps"]) if parameter.get("lapsApplicable") else "No aplica"
                if str(expected_laps) != str(self.submission["laps"]):
                    await interaction.edit_original_response(content=violation(2, f"Este mapa exige {expected_laps} vueltas."), embed=None, view=None)
                    return

                own_records = await get_personal_records(owner_id)
                own = next((r for r in own_records if map_key(r["game"], r["modality"], r["map"]) == parameter_key(parameter)), None)
                is_update = bool(self.submission["isUpdate"])
                if is_update:
                    if not is_update_role(member):
                        await interaction.edit_original_response(content=violation(6, "Tu rol actual ya no autoriza actualizaciones."), embed=None, view=None)
                        return
                    if own is None or str(own.get("recordId")) != str(self.submission["previousRecordId"]):
                        await interaction.edit_original_response(content=violation(6, "Tu récord cambió desde que abriste la vista previa. Inicia el proceso otra vez."), embed=None, view=None)
                        return
                    board = await get_map_ranking(parameter)
                    if str(board.get("goatUserId", "")) == str(owner_id):
                        await interaction.edit_original_response(content=violation(6, "Conservas el GOAT de este mapa y no puedes actualizarlo."), embed=None, view=None)
                        return
                    if not result_improves(parameter["modality"], self.submission["resultValue"], own):
                        await interaction.edit_original_response(content=violation(6, "El resultado ya no mejora tu récord vigente."), embed=None, view=None)
                        return
                elif own is not None:
                    await interaction.edit_original_response(content=violation(6, "Ya existe un récord vigente tuyo en este mapa; debe tramitarse como actualización."), embed=None, view=None)
                    return

                before_counts = await get_goat_counts()
                prior_board = await get_map_ranking(parameter)
                record_data = {
                    "userId": str(owner_id),
                    "username": member.display_name,
                    "game": parameter["game"],
                    "modality": parameter["modality"],
                    "map": parameter["map"],
                    "laps": self.submission["laps"],
                    "timeSeconds": self.submission["timeSeconds"],
                    "points": self.submission["points"],
                    "evidenceUrl": self.submission["evidenceUrl"],
                    "recordType": "ACTUALIZACION" if is_update else "NUEVO",
                    "previousRecordId": self.submission["previousRecordId"],
                }
                saved = await api("addRecord", record=record_data)
                after_counts = await get_goat_counts()
                role_errors = await update_changed_goat_roles(guild, before_counts, after_counts)

                try:
                    latest_board = await get_map_ranking(parameter)
                    await refresh_ranking_post(parameter, latest_board.get("data", []))
                except Exception:
                    log.exception("Se guardó el récord, pero no se pudo actualizar su publicación de ranking.")

                old_goat_id = str(prior_board.get("goatUserId", ""))
                new_goat_id = str(latest_board.get("goatUserId", "")) if "latest_board" in locals() else ""
                before_goats = int(before_counts.get(str(owner_id), 0))
                after_goats = int(after_counts.get(str(owner_id), 0))
                if after_goats > before_goats:
                    general = guild.get_channel(GENERAL_CHANNEL_ID)
                    if general is not None:
                        await general.send(
                            f"Felicidades {member.display_name}, has aumentado un GOAT!! (cant. {after_goats} GOATs vigentes)"
                        )
                confirmation = f"Récord recibido por REDLIST. ID de registro: `{saved.get('recordId', 'sin ID')}`."
                if role_errors:
                    confirmation += "\nEl récord se guardó, pero hubo un problema al actualizar roles: " + " ".join(role_errors)
                if old_goat_id != new_goat_id:
                    confirmation += "\nEl GOAT de este mapa cambió." if new_goat_id else "\nEste mapa quedó sin registros vigentes."
                await interaction.edit_original_response(content=confirmation, embed=None, view=None)
            except RedlistAPIError as exc:
                await interaction.edit_original_response(content=f"REDLIST no guardó el registro: {exc}", embed=None, view=None)
            except Exception:
                log.exception("Falló la confirmación del registro.")
                await interaction.edit_original_response(content="No pude completar la operación. Revisa los registros de REDLIST antes de volver a enviar para evitar duplicados.", embed=None, view=None)

    @discord.ui.button(label="Corregir", style=discord.ButtonStyle.secondary, emoji="✏️")
    async def correct(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(RecordModal(self._flow_from_submission(), self.submission["parameter"]))

    def _flow_from_submission(self) -> RecordFlow:
        return RecordFlow(
            owner_id=self.submission["ownerId"],
            evidence_url=self.submission["evidenceUrl"],
            source_message_url=self.submission["sourceMessageUrl"],
            channel_kind=self.submission["channelKind"],
            fixed_modality=self.submission["parameter"]["modality"] if self.submission["channelKind"] == "update" else None,
        )

    @discord.ui.button(label="Cancelar", style=discord.ButtonStyle.danger, emoji="✖️")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(content="Registro cancelado. No se añadió ninguna fila.", embed=None, view=None)


# ---------------------------------------------------------------------------
# Ranking selection and views.
# ---------------------------------------------------------------------------

class RankingChoiceView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=300)

    @discord.ui.button(label="Ranking personal", style=discord.ButtonStyle.primary)
    async def personal(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            records = await get_personal_records(interaction.user.id)
            view = PersonalPagerView(interaction.user.id, records, 0)
            await interaction.edit_original_response(embed=personal_embed(records, 0), view=view, content=None)
        except RedlistAPIError as exc:
            await interaction.edit_original_response(content=f"No pude consultar la Sheet: {exc}", embed=None, view=None)

    @discord.ui.button(label="Ranking por mapa", style=discord.ButtonStyle.primary)
    async def map_ranking(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            parameters = await get_config()
            modalities = sorted({p["modality"] for p in parameters})
            if not modalities:
                await interaction.edit_original_response(content="No hay mapas activos en parametros.", embed=None, view=None)
                return
            await interaction.edit_original_response(
                content="Elige una modalidad para consultar sus mapas.",
                embed=None,
                view=RankingModalityView(parameters, modalities),
            )
        except RedlistAPIError as exc:
            await interaction.edit_original_response(content=f"No pude leer los mapas de la Sheet: {exc}", embed=None, view=None)

    @discord.ui.button(label="Ranking de GOATs", style=discord.ButtonStyle.success, emoji="🐐")
    async def goats(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            counts = await get_goat_counts()
            guild = interaction.guild
            if guild is None:
                await interaction.edit_original_response(content="Esta consulta solo funciona dentro del servidor.", embed=None, view=None)
                return
            sem = asyncio.Semaphore(8)

            async def resolve(user_id_text: str, count: int) -> Optional[tuple[str, str, int]]:
                async with sem:
                    member = await fetch_member(guild, int(user_id_text))
                if member is None or count <= 0:
                    return None
                return user_id_text, member.display_name, count

            resolved = await asyncio.gather(*(resolve(uid, count) for uid, count in counts.items()))
            entries = sorted((item for item in resolved if item), key=lambda item: (-item[2], item[1].casefold()))
            await interaction.edit_original_response(embed=goat_embed(entries, 0), view=GoatPagerView(entries, 0), content=None)
        except RedlistAPIError as exc:
            await interaction.edit_original_response(content=f"No pude consultar las cantidades de GOATs: {exc}", embed=None, view=None)


class RankingModalitySelect(discord.ui.Select):
    def __init__(self, owner: "RankingModalityView"):
        self.owner = owner
        options = [discord.SelectOption(label=name, value=name) for name in owner.modalities[:25]]
        super().__init__(placeholder="Elige una modalidad", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        modality = self.values[0]
        await interaction.response.edit_message(
            content=f"Selecciona un mapa de **{modality}**. Cada opción indica el juego.",
            view=RankingMapSelectView(self.owner.parameters, modality, 0),
        )


class RankingModalityView(discord.ui.View):
    def __init__(self, parameters: list[dict[str, Any]], modalities: list[str]):
        super().__init__(timeout=300)
        self.parameters = parameters
        self.modalities = modalities
        self.add_item(RankingModalitySelect(self))


class RankingMapSelect(discord.ui.Select):
    def __init__(self, owner: "RankingMapSelectView"):
        self.owner = owner
        subset = owner.maps[owner.offset:owner.offset + MAPS_PER_MENU_PAGE]
        options = [
            discord.SelectOption(
                label=f"{p['map']} ({p['game']})"[:100],
                description=f"{p['modality']} · {required_laps_text(p)} vueltas"[:100],
                value=str(index),
            )
            for index, p in enumerate(subset)
        ]
        if owner.offset + MAPS_PER_MENU_PAGE < len(owner.maps):
            options.append(discord.SelectOption(label="➡️ Ver más mapas", value="__more__"))
        super().__init__(placeholder=f"Mapas {owner.offset + 1}–{min(owner.offset + MAPS_PER_MENU_PAGE, len(owner.maps))} de {len(owner.maps)}", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        selected = self.values[0]
        if selected == "__more__":
            self.owner.offset += MAPS_PER_MENU_PAGE
            await interaction.response.edit_message(
                content=f"Mapas de **{self.owner.modality}**. Elige uno; cada opción indica el juego.",
                view=RankingMapSelectView(self.owner.parameters, self.owner.modality, self.owner.offset),
            )
            return
        parameter = self.owner.maps[self.owner.offset + int(selected)]
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            result = await get_map_ranking(parameter)
            await interaction.edit_original_response(
                content=None,
                embed=rank_embed(parameter, result.get("data", []), PAGE_SIZE),
                view=EphemeralRankingPager(parameter, PAGE_SIZE),
            )
            # If the map was just added to parametros, create its ranking reply in the existing modality post.
            await refresh_ranking_post(parameter, result.get("data", []))
        except RedlistAPIError as exc:
            await interaction.edit_original_response(content=f"No pude consultar ese ranking: {exc}", embed=None, view=None)


class RankingMapSelectView(discord.ui.View):
    def __init__(self, parameters: list[dict[str, Any]], modality: str, offset: int):
        super().__init__(timeout=300)
        self.modality = modality
        self.maps = sorted(
            [p for p in parameters if p["modality"] == modality],
            key=lambda p: (p["map"].casefold(), p["game"].casefold()),
        )
        self.offset = offset
        self.parameters = parameters
        self.add_item(RankingMapSelect(self))


class EphemeralRankingPager(discord.ui.View):
    def __init__(self, parameter: dict[str, Any], visible: int):
        super().__init__(timeout=300)
        self.parameter = parameter
        self.visible = visible
        if visible <= PAGE_SIZE:
            button = discord.ui.Button(label="Ver más", style=discord.ButtonStyle.primary)
            button.callback = self.more
        else:
            button = discord.ui.Button(label="Ver menos", style=discord.ButtonStyle.secondary)
            button.callback = self.less
        self.add_item(button)

    async def more(self, interaction: discord.Interaction) -> None:
        await self._show(interaction, 10)

    async def less(self, interaction: discord.Interaction) -> None:
        await self._show(interaction, 5)

    async def _show(self, interaction: discord.Interaction, visible: int) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            result = await get_map_ranking(self.parameter)
            await interaction.edit_original_response(embed=rank_embed(self.parameter, result.get("data", []), visible), view=EphemeralRankingPager(self.parameter, visible))
        except RedlistAPIError as exc:
            await interaction.edit_original_response(content=f"No pude actualizar este ranking: {exc}", embed=None, view=None)


class PublicRankingView(discord.ui.View):
    def __init__(self, parameter: dict[str, Any], visible: int = PAGE_SIZE):
        super().__init__(timeout=None)
        self.parameter = parameter
        self.visible = visible
        if visible <= PAGE_SIZE:
            button = discord.ui.Button(label="Ver más", style=discord.ButtonStyle.primary, custom_id=f"redlist:more:{hashlib.sha1(parameter_key(parameter).encode()).hexdigest()[:16]}")
            button.callback = self.more
        else:
            button = discord.ui.Button(label="Ver menos", style=discord.ButtonStyle.secondary, custom_id=f"redlist:less:{hashlib.sha1(parameter_key(parameter).encode()).hexdigest()[:16]}")
            button.callback = self.less
        self.add_item(button)

    async def more(self, interaction: discord.Interaction) -> None:
        await self._show(interaction, 10)

    async def less(self, interaction: discord.Interaction) -> None:
        await self._show(interaction, 5)

    async def _show(self, interaction: discord.Interaction, visible: int) -> None:
        await interaction.response.defer()
        try:
            result = await get_map_ranking(self.parameter)
            await interaction.edit_original_response(embed=rank_embed(self.parameter, result.get("data", []), visible), view=PublicRankingView(self.parameter, visible))
        except RedlistAPIError as exc:
            await interaction.edit_original_response(content=f"No pude actualizar el ranking: {exc}", embed=None, view=None)


class PersonalPagerView(discord.ui.View):
    def __init__(self, user_id: int, records: list[dict[str, Any]], page: int):
        super().__init__(timeout=300)
        self.user_id = user_id
        self.records = records
        self.page = page
        pages = max(1, (len(records) + PERSONAL_PAGE_SIZE - 1) // PERSONAL_PAGE_SIZE)
        if pages > 1:
            if page > 0:
                previous = discord.ui.Button(label="Anterior", style=discord.ButtonStyle.secondary)
                previous.callback = self.previous
                self.add_item(previous)
            if page < pages - 1:
                following = discord.ui.Button(label="Siguiente", style=discord.ButtonStyle.primary)
                following.callback = self.next
                self.add_item(following)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Esta consulta pertenece a otra persona.", ephemeral=True)
            return False
        return True

    async def previous(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(embed=personal_embed(self.records, self.page - 1), view=PersonalPagerView(self.user_id, self.records, self.page - 1))

    async def next(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(embed=personal_embed(self.records, self.page + 1), view=PersonalPagerView(self.user_id, self.records, self.page + 1))


class GoatPagerView(discord.ui.View):
    def __init__(self, entries: list[tuple[str, str, int]], page: int):
        super().__init__(timeout=300)
        self.entries = entries
        self.page = page
        pages = max(1, (len(entries) + GOAT_PAGE_SIZE - 1) // GOAT_PAGE_SIZE)
        if pages > 1:
            if page > 0:
                previous = discord.ui.Button(label="Anterior", style=discord.ButtonStyle.secondary)
                previous.callback = self.previous
                self.add_item(previous)
            if page < pages - 1:
                following = discord.ui.Button(label="Siguiente", style=discord.ButtonStyle.primary)
                following.callback = self.next
                self.add_item(following)

    async def previous(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(embed=goat_embed(self.entries, self.page - 1), view=GoatPagerView(self.entries, self.page - 1))

    async def next(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(embed=goat_embed(self.entries, self.page + 1), view=GoatPagerView(self.entries, self.page + 1))


# ---------------------------------------------------------------------------
# Slash commands.
# ---------------------------------------------------------------------------

@bot.tree.command(name="redlist", description="Consulta tu ranking, un mapa o el ranking general de GOATs.", guild=GUILD_OBJECT)
async def redlist_command(interaction: discord.Interaction) -> None:
    await interaction.response.send_message(
        "¿Qué ranking quieres consultar?",
        view=RankingChoiceView(),
        ephemeral=True,
    )


async def admin_status_change(interaction: discord.Interaction, record_id: str, reason: str, status: str) -> None:
    if not isinstance(interaction.user, discord.Member) or not has_admin_role(interaction.user):
        await interaction.response.send_message("Esta acción requiere el rol Admin REDLIST.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        before = await get_goat_counts()
        result = await api(
            "setRecordStatus",
            recordId=record_id.strip(),
            status=status,
            adminId=str(interaction.user.id),
            adminName=interaction.user.display_name,
            reason=reason.strip(),
        )
        after = await get_goat_counts()
        errors = await update_changed_goat_roles(interaction.guild, before, after) if interaction.guild else []
        try:
            await sync_ranking_forums()
        except Exception:
            log.exception("El estado cambió, pero no se pudo sincronizar el foro.")
        message = f"Registro `{result.get('recordId')}`: {result.get('oldStatus')} → {result.get('status')}."
        if errors:
            message += " Errores de roles: " + " ".join(errors)
        await interaction.edit_original_response(content=message)
    except RedlistAPIError as exc:
        await interaction.edit_original_response(content=f"No se cambió el registro: {exc}")


@bot.tree.command(name="redlist_anular", description="Anula un registro vigente. Solo Admin REDLIST.", guild=GUILD_OBJECT)
@app_commands.describe(record_id="ID del registro en la Sheet", motivo="Motivo de la anulación")
async def redlist_anular(interaction: discord.Interaction, record_id: str, motivo: str) -> None:
    await admin_status_change(interaction, record_id, motivo, "ANULADO")


@bot.tree.command(name="redlist_restaurar", description="Restaura un registro anulado. Solo Admin REDLIST.", guild=GUILD_OBJECT)
@app_commands.describe(record_id="ID del registro en la Sheet", motivo="Motivo para deshacer la anulación")
async def redlist_restaurar(interaction: discord.Interaction, record_id: str, motivo: str) -> None:
    await admin_status_change(interaction, record_id, motivo, "VIGENTE")


@bot.tree.command(name="redlist_sync", description="Crea o reconcilia los rankings de mapas activos. Solo Admin REDLIST.", guild=GUILD_OBJECT)
async def redlist_sync(interaction: discord.Interaction) -> None:
    if not isinstance(interaction.user, discord.Member) or not has_admin_role(interaction.user):
        await interaction.response.send_message("Esta acción requiere el rol Admin REDLIST.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        created, refreshed = await sync_ranking_forums()
        await interaction.edit_original_response(content=f"Sincronización terminada: {created} respuestas de mapas creadas y {refreshed} rankings revisados.")
    except RedlistAPIError as exc:
        await interaction.edit_original_response(content=f"No pude sincronizar los mapas: {exc}")
    except Exception:
        log.exception("Error en redlist_sync.")
        await interaction.edit_original_response(content="No se completó la sincronización. Revisa los registros de Render.")


@bot.event
async def setup_hook() -> None:
    try:
        # Remove stale global registrations from earlier versions, then publish
        # the current commands explicitly to the REDLIST server.
        bot.tree.clear_commands(guild=None)
        await bot.tree.sync()
        synced = await bot.tree.sync(guild=GUILD_OBJECT)
        log.info("Comandos REDLIST sincronizados en el servidor: %s", len(synced))
    except discord.HTTPException:
        log.exception("No se pudieron sincronizar los comandos de REDLIST.")


# ---------------------------------------------------------------------------
# Render health endpoint. A visit wakes a sleeping free web service, but only
# the Discord gateway connection confirms that REDLIST is actually connected.
# ---------------------------------------------------------------------------

app = Flask(__name__)


@app.get("/")
def home() -> Any:
    return "REDLIST service awake; Discord connected: " + str(bot.is_ready())


@app.get("/health")
def health() -> Any:
    return jsonify({"service": "REDLIST", "discord_connected": bot.is_ready()})


def run_web_server() -> None:
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port, use_reloader=False)


def main() -> None:
    missing = [name for name, value in {
        "DISCORD_TOKEN": DISCORD_TOKEN,
        "SHEET_URL": SHEET_URL,
        "API_SECRET": API_SECRET,
    }.items() if not value]
    if missing:
        raise RuntimeError("Faltan variables de Render: " + ", ".join(missing))
    threading.Thread(target=run_web_server, daemon=True, name="redlist-health").start()
    bot.run(DISCORD_TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
