# Events.xyz Discord bot. Secrets are read only from environment variables.
import asyncio
import json
import logging
import os
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

import aiohttp
import discord
from aiohttp import web
from discord import app_commands
from discord.ext import commands

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("events_xyz")

TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
SHEETS_URL = os.getenv("SHEETS_API_URL", "").strip()
SHEETS_SECRET = os.getenv("SHEETS_API_SECRET", "").strip()
TEST_GUILD_ID = int(os.getenv("TEST_GUILD_ID", "0") or 0)

if not all((TOKEN, SHEETS_URL, SHEETS_SECRET)):
    raise RuntimeError(
        "Configura DISCORD_TOKEN, SHEETS_API_URL y SHEETS_API_SECRET"
    )

CATEGORY = "🏁 Eventos 🏁"
INFO = "⚠️ Info Importante"
ADMIN = "⚙️ Administrar Eventos"
SIGNUPS = "✏️ Inscripciones"
ADMIN_ROLE = "Admin Eventos"

LANG_COLUMNS = {
    "es": "modalidad_es",
    "en": "modalidad_en",
    "ru": "modalidad_ru",
    "pt_br": "modalidad_pt_br",
    "ro": "modalidad_ro",
}

session = None


class EventsBot(commands.Bot):
    async def setup_hook(self):
        global session
        session = aiohttp.ClientSession()

        self.add_view(SignupView())
        self.add_view(InviteView())

        try:
            await api("health")
            log.info("Apps Script disponible")
        except Exception:
            log.exception("No se pudo verificar Apps Script")

        if TEST_GUILD_ID:
            guild = discord.Object(id=TEST_GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()

    async def close(self):
        if session and not session.closed:
            await session.close()
        await super().close()


bot = EventsBot(
    command_prefix="!",
    intents=discord.Intents.default(),
)


async def api(action, **payload):
    async with session.post(
        SHEETS_URL,
        json={"token": SHEETS_SECRET, "action": action, **payload},
        timeout=25,
    ) as res:
        data = await res.json(content_type=None)

        if res.status >= 400 or not data.get("ok"):
            raise RuntimeError(data.get("error", f"HTTP {res.status}"))

        return data.get("data")


async def config(guild_id):
    rows = await api("list_servers")
    return next(
        (r for r in rows if str(r.get("id_servidor")) == str(guild_id)),
        None,
    )


async def catalog(guild_id, **filters):
    """Lee el catálogo editable de Parametros; los mapas no están en el código."""
    rows = await api("list_maps", **filters)
    cfg = await config(guild_id)

    language = (
        str((cfg or {}).get("idioma", "es"))
        .lower()
        .replace("-", "_")
    )
    column = LANG_COLUMNS.get(language, "modalidad_es")

    for row in rows:
        row["_modalidad_visible"] = (
            row.get(column)
            or row.get("modalidad_es")
            or ""
        )

    return rows


def unique_choices(rows, key, display_key=None, current=""):
    seen = set()
    choices = []
    current = (current or "").casefold()

    for row in rows:
        value = str(row.get(key, "")).strip()
        label = str(row.get(display_key or key, value)).strip()

        if not value or value.casefold() in seen:
            continue
        if current and current not in label.casefold():
            continue

        seen.add(value.casefold())
        choices.append(
            app_commands.Choice(
                name=label[:100],
                value=value[:100],
            )
        )

        if len(choices) == 25:
            break

    return choices


async def is_event_admin(interaction):
    role = (
        discord.utils.get(interaction.guild.roles, name=ADMIN_ROLE)
        if interaction.guild
        else None
    )

    allowed = (
        isinstance(interaction.user, discord.Member)
        and role in interaction.user.roles
        if role
        else False
    )

    if not allowed:
        await interaction.response.send_message(
            "Necesitas el rol **Admin Eventos**.",
            ephemeral=True,
        )

    return allowed


def event_id(message):
    for embed in message.embeds if message else []:
        footer = embed.footer.text or ""
        if footer.startswith("event_id:"):
            return footer.split(":", 1)[1].strip()
    return None


def embed_event(event):
    internal = event.get("tipo_evento") == "interno"

    embed = discord.Embed(
        title=event.get("nombre_evento", "Evento"),
        color=0xD62828,
    )
    embed.set_author(
        name="Evento Interno" if internal else "Evento Entre Clanes"
    )

    if not internal:
        embed.add_field(
            name="Gestión de evento",
            value=f"Clan {event.get('nombre_servidor_creador', '—')}",
            inline=False,
        )

    embed.add_field(
        name="Modalidad",
        value=event.get("modalidad", "—"),
    )
    embed.add_field(
        name="Mapa",
        value=event.get("mapa", "—"),
    )
    embed.add_field(
        name="Cantidad de vueltas",
        value=str(event.get("cantidad_vueltas") or "No aplica"),
    )

    for label, key in (
        ("Fecha y hora", "fecha_hora_inicio"),
        ("Inscripciones hasta", "fecha_hora_cierre_inscripciones"),
    ):
        try:
            timestamp = int(
                datetime.fromisoformat(
                    str(event[key]).replace("Z", "+00:00")
                ).timestamp()
            )
            embed.add_field(
                name=label,
                value=f"<t:{timestamp}:F> (<t:{timestamp}:R>)",
                inline=False,
            )
        except (KeyError, ValueError, TypeError):
            pass

    if not internal:
        try:
            clans = json.loads(
                event.get("servidores_confirmados_ids") or "[]"
            )
        except (TypeError, ValueError):
            clans = []

        embed.add_field(
            name="Clanes confirmados",
            value=", ".join(map(str, clans))
            or "Ningún clan confirmado todavía",
            inline=False,
        )

    if event.get("estado") == "pausado":
        embed.add_field(
            name="⚠️ Evento pausado",
            value=(
                "**⚠️EVENTO PAUSADO, NO BORRAR ESTE MENSAJE SIN QUE "
                "SEA CANCELADO EL EVENTO PREVIAMENTE ⚠️**\n\n"
                "_(O que los administradores acuerden Fecha / hora)_"
            ),
            inline=False,
        )

    embed.set_footer(text=f"event_id:{event.get('id_evento')}")
    return embed


async def send_event_post(channel, event, signup=True, invite=False):
    view = SignupView() if signup else InviteView() if invite else None
    message = await channel.send(
        embed=embed_event(event),
        view=view,
    )

    description = str(event.get("descripcion") or "")
    if description:
        prefix = f"**Descripción - {event.get('nombre_evento', 'Evento')}**\n"

        while description:
            part = description[:1800]
            description = description[1800:]
            await channel.send((prefix if part else "") + part)
            prefix = ""

    return message


class SignupModal(discord.ui.Modal, title="Inscripción al evento"):
    username = discord.ui.TextInput(
        label="Digite su nombre de usuario en el juego",
        placeholder="Obligatorio para récords y ranking",
        max_length=80,
    )

    def __init__(self, event_id_value, default):
        super().__init__()
        self.event_id_value = event_id_value
        self.username.default = default[:80]

    async def on_submit(self, interaction):
        try:
            event = await api(
                "get_event",
                id_evento=self.event_id_value,
            )

            if not event or event.get("estado") != "publicado":
                return await interaction.response.send_message(
                    "Inscripciones no disponibles.",
                    ephemeral=True,
                )

            if event.get("tipo_evento") == "entre_clanes":
                confirmed = json.loads(
                    event.get("servidores_confirmados_ids") or "[]"
                )
                if str(interaction.guild_id) not in {
                    str(server_id) for server_id in confirmed
                }:
                    return await interaction.response.send_message(
                        "Este servidor todavía no confirmó su participación.",
                        ephemeral=True,
                    )

            await api(
                "register",
                participant={
                    "id_evento": self.event_id_value,
                    "id_servidor_participante": str(interaction.guild_id),
                    "nombre_servidor": interaction.guild.name,
                    "nombre_usuario_juego": self.username.value.strip(),
                    "id_usuario_discord": str(interaction.user.id),
                },
            )

            await interaction.response.send_message(
                "Inscripción confirmada.",
                view=CancelSignup(self.event_id_value),
                ephemeral=True,
            )

        except Exception as ex:
            await interaction.response.send_message(
                f"No se pudo inscribir: {ex}",
                ephemeral=True,
            )


class SignupView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Inscribirme",
        style=discord.ButtonStyle.success,
        custom_id="events:signup",
    )
    async def signup(self, interaction, button):
        current_event_id = event_id(interaction.message)

        if not current_event_id:
            return await interaction.response.send_message(
                "No pude identificar el evento.",
                ephemeral=True,
            )

        await interaction.response.send_modal(
            SignupModal(current_event_id, interaction.user.name)
        )


class CancelSignup(discord.ui.View):
    def __init__(self, event_id_value):
        super().__init__(timeout=600)
        self.event_id_value = event_id_value

    @discord.ui.button(
        label="Cancelar inscripción",
        style=discord.ButtonStyle.danger,
    )
    async def cancel(self, interaction, button):
        await api(
            "unregister",
            id_evento=self.event_id_value,
            id_usuario_discord=str(interaction.user.id),
        )
        await interaction.response.edit_message(
            content="Inscripción cancelada.",
            view=None,
        )


class InviteView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Aceptar invitación",
        style=discord.ButtonStyle.success,
        custom_id="events:accept",
    )
    async def accept(self, interaction, button):
        if not await is_event_admin(interaction):
            return

        current_event_id = event_id(interaction.message)

        try:
            event = await api(
                "get_event",
                id_evento=current_event_id,
            )

            if not event:
                return await interaction.response.send_message(
                    "El evento ya no está disponible.",
                    ephemeral=True,
                )

            server_config = await config(interaction.guild_id)
            if not server_config:
                return await interaction.response.send_message(
                    "Este servidor no está configurado en Events.xyz.",
                    ephemeral=True,
                )

            await api(
                "update_clan_participation",
                id_evento=current_event_id,
                id_servidor=str(interaction.guild_id),
                patch={
                    "estado_participacion": "aceptado",
                    "id_usuario_decision": str(interaction.user.id),
                },
            )

            confirmed = json.loads(
                event.get("servidores_confirmados_ids") or "[]"
            )
            if str(interaction.guild_id) not in map(str, confirmed):
                confirmed.append(str(interaction.guild_id))

            await api(
                "update_event",
                id_evento=current_event_id,
                patch={
                    "servidores_confirmados_ids": confirmed,
                    "estado": "publicado",
                },
            )

            event["servidores_confirmados_ids"] = json.dumps(confirmed)
            event["estado"] = "publicado"

            channel_id = server_config.get("id_canal_inscripciones")
            channel = (
                interaction.guild.get_channel(int(channel_id))
                if channel_id
                else None
            )

            if not channel:
                return await interaction.response.send_message(
                    "Falta configurar Inscripciones.",
                    ephemeral=True,
                )

            await send_event_post(channel, event)

            await interaction.response.send_message(
                "Invitación aceptada y publicada.",
                ephemeral=True,
            )

        except Exception as ex:
            await interaction.response.send_message(
                f"No se pudo aceptar: {ex}",
                ephemeral=True,
            )

    @discord.ui.button(
        label="Rechazar invitación",
        style=discord.ButtonStyle.danger,
        custom_id="events:reject",
    )
    async def reject(self, interaction, button):
        if not await is_event_admin(interaction):
            return

        current_event_id = event_id(interaction.message)

        try:
            await api(
                "update_clan_participation",
                id_evento=current_event_id,
                id_servidor=str(interaction.guild_id),
                patch={
                    "estado_participacion": "rechazado",
                    "id_usuario_decision": str(interaction.user.id),
                },
            )

            await interaction.response.send_message(
                "Invitación rechazada para este servidor.",
                ephemeral=True,
            )

        except Exception as ex:
            await interaction.response.send_message(
                f"No se pudo guardar el rechazo: {ex}",
                ephemeral=True,
            )


class ConfirmCreate(discord.ui.View):
    def __init__(self, data, invite_ids):
        super().__init__(timeout=300)
        self.data = data
        self.invite_ids = invite_ids

    @discord.ui.button(
        label="Confirmar evento",
        style=discord.ButtonStyle.primary,
    )
    async def confirm(self, interaction, button):
        if not await is_event_admin(interaction):
            return

        try:
            event_data = {
                **self.data,
                "id_servidor_creador": str(interaction.guild_id),
                "nombre_servidor_creador": interaction.guild.name,
                "id_usuario_creador": str(interaction.user.id),
            }

            if event_data["tipo_evento"] == "interno":
                event_data["estado"] = "publicado"
                event = await api("create_event", event=event_data)
                server_config = await config(interaction.guild_id)

                channel = (
                    interaction.guild.get_channel(
                        int(server_config["id_canal_inscripciones"])
                    )
                    if server_config
                    else None
                )

                if not channel:
                    return await interaction.response.edit_message(
                        content="No existe canal Inscripciones configurado.",
                        embed=None,
                        view=None,
                    )

                await send_event_post(channel, event)

                await interaction.response.edit_message(
                    content="Evento interno publicado.",
                    embed=None,
                    view=None,
                )

            else:
                # El evento queda publicado para el creador; cada servidor invitado
                # se habilita solo después de aceptar.
                event_data["estado"] = "publicado"
                event_data["servidores_invitados_ids"] = self.invite_ids
                event_data["servidores_confirmados_ids"] = [
                    str(interaction.guild_id)
                ]

                event = await api("create_event", event=event_data)
                sent = 0

                creator_config = await config(interaction.guild_id)
                creator_channel = (
                    interaction.guild.get_channel(
                        int(creator_config["id_canal_inscripciones"])
                    )
                    if creator_config
                    and creator_config.get("id_canal_inscripciones")
                    else None
                )

                if creator_channel:
                    await send_event_post(creator_channel, event)

                servers = await api("list_servers")
                for server in servers:
                    server_id = str(server["id_servidor"])
                    if server_id not in self.invite_ids:
                        continue

                    await api(
                        "upsert_clan_participation",
                        participation={
                            "id_evento": event["id_evento"],
                            "id_servidor": server_id,
                            "nombre_servidor": (
                                server.get("nombre_clan")
                                or server.get("nombre_servidor")
                            ),
                            "estado_participacion": "invitado",
                        },
                    )

                    guild = bot.get_guild(int(server_id))
                    admin_channel_id = (
                        server.get("id_canal_admin_eventos")
                        or server.get("id_canal_admin")
                    )
                    channel = (
                        guild.get_channel(int(admin_channel_id))
                        if guild and admin_channel_id
                        else None
                    )

                    if channel:
                        message = await send_event_post(
                            channel,
                            event,
                            signup=False,
                            invite=True,
                        )

                        await api(
                            "update_clan_participation",
                            id_evento=event["id_evento"],
                            id_servidor=server_id,
                            patch={
                                "id_canal_admin": str(channel.id),
                                "id_mensaje_invitacion": str(message.id),
                            },
                        )
                        sent += 1

                await interaction.response.edit_message(
                    content=f"Invitaciones enviadas a {sent} servidor(es).",
                    embed=None,
                    view=None,
                )

        except Exception as ex:
            log.exception("Error creando evento")
            await interaction.response.send_message(
                f"No se pudo crear: {ex}",
                ephemeral=True,
            )

    @discord.ui.button(
        label="Descartar",
        style=discord.ButtonStyle.secondary,
    )
    async def discard(self, interaction, button):
        await interaction.response.edit_message(
            content="Creación descartada.",
            embed=None,
            view=None,
        )


async def autocomplete_timezone(interaction, current):
    query = (current or "").casefold()
    matches = sorted(
        zone
        for zone in available_timezones()
        if query in zone.casefold()
    )[:25]

    return [
        app_commands.Choice(name=zone, value=zone)
        for zone in matches
    ]


@bot.tree.command(
    name="configurar-app",
    description="Crea categoría, canales y rol de Events.xyz",
)
@app_commands.guild_only()
@app_commands.choices(
    idioma=[
        app_commands.Choice(name="Español", value="es"),
        app_commands.Choice(name="English", value="en"),
        app_commands.Choice(name="Русский", value="ru"),
        app_commands.Choice(name="Português (Brasil)", value="pt_br"),
        app_commands.Choice(name="Română", value="ro"),
    ]
)
@app_commands.autocomplete(zona_horaria=autocomplete_timezone)
async def configure(
    interaction: discord.Interaction,
    idioma: app_commands.Choice[str],
    zona_horaria: str,
):
    if not interaction.user.guild_permissions.manage_guild:
        return await interaction.response.send_message(
            "Solo alguien con Gestionar servidor puede configurar.",
            ephemeral=True,
        )

    try:
        ZoneInfo(zona_horaria)
    except ZoneInfoNotFoundError:
        return await interaction.response.send_message(
            "Zona horaria no válida. Elige una zona IANA de la lista.",
            ephemeral=True,
        )

    await interaction.response.defer(ephemeral=True, thinking=True)

    guild = interaction.guild
    role = discord.utils.get(guild.roles, name=ADMIN_ROLE)
    if not role:
        role = await guild.create_role(
            name=ADMIN_ROLE,
            reason="Events.xyz",
        )

    category = discord.utils.get(guild.categories, name=CATEGORY)
    if not category:
        category = await guild.create_category(
            CATEGORY,
            overwrites={
                guild.default_role: discord.PermissionOverwrite(
                    view_channel=True,
                    read_message_history=True,
                )
            },
        )

    bot_member = guild.me
    everyone = guild.default_role

    admin_overwrites = {
        everyone: discord.PermissionOverwrite(
            view_channel=True,
            read_message_history=True,
            send_messages=False,
        ),
        role: discord.PermissionOverwrite(
            view_channel=True,
            read_message_history=True,
            send_messages=True,
        ),
        bot_member: discord.PermissionOverwrite(
            view_channel=True,
            read_message_history=True,
            send_messages=True,
            manage_messages=True,
        ),
    }

    info_overwrites = {
        everyone: discord.PermissionOverwrite(
            view_channel=True,
            read_message_history=True,
            send_messages=False,
        ),
        bot_member: discord.PermissionOverwrite(
            view_channel=True,
            read_message_history=True,
            send_messages=True,
        ),
    }

    signup_overwrites = {
        everyone: discord.PermissionOverwrite(
            view_channel=True,
            read_message_history=True,
            send_messages=True,
            embed_links=True,
        ),
        bot_member: discord.PermissionOverwrite(
            view_channel=True,
            read_message_history=True,
            send_messages=True,
            manage_messages=True,
            embed_links=True,
        ),
    }

    info_channel = discord.utils.get(
        category.text_channels,
        name=INFO,
    ) or await guild.create_text_channel(
        INFO,
        category=category,
        overwrites=info_overwrites,
    )

    admin_channel = discord.utils.get(
        category.text_channels,
        name=ADMIN,
    ) or await guild.create_text_channel(
        ADMIN,
        category=category,
        overwrites=admin_overwrites,
        topic=(
            "Comandos: /evento, /add-admin, /null-admin, /zona-horaria; "
            "aceptar/rechazar invitaciones y registrar resultados."
        ),
    )

    signup_channel = discord.utils.get(
        category.text_channels,
        name=SIGNUPS,
    ) or await guild.create_text_channel(
        SIGNUPS,
        category=category,
        overwrites=signup_overwrites,
        topic="Inscripciones públicas y /historial-events.",
    )

    await api(
        "upsert_server",
        server={
            "id_servidor": str(guild.id),
            "nombre_servidor": guild.name,
            "nombre_clan": guild.name,
            "zona_horaria": zona_horaria,
            "idioma": idioma.value,
            "id_categoria_eventos": str(category.id),
            "id_canal_admin_eventos": str(admin_channel.id),
            "id_canal_inscripciones": str(signup_channel.id),
            "id_canal_info_importante": str(info_channel.id),
            "id_rol_admin_eventos": str(role.id),
            "id_usuario_instalador": str(interaction.user.id),
            "permisos_confirmados": True,
            "estado_configuracion": "activo",
            "activo": True,
        },
    )

    await info_channel.send(
        "**Ya puedes quitarle los permisos de GESTIONAR CANALES a esta app.** "
        "Conserva **GESTIONAR ROLES** y la jerarquía del bot sobre "
        "**Admin Eventos**.\n\n"
        "**⚙️ Administrar Eventos:** crear eventos, aceptar o rechazar "
        "invitaciones y registrar resultados. Comandos: `/evento`, "
        "`/add-admin`, `/null-admin`, `/zona-horaria`.\n\n"
        "**✏️ Inscripciones:** publicar eventos aceptados; inscribirse con "
        "el nombre del juego, obligatorio para récords y ranking. Todos "
        "pueden escribir y usar `/historial-events`.\n\n"
        "Las horas se muestran según la zona local de la configuración "
        "individual de tu Discord. Borrar un mensaje no cancela el evento; "
        "debe cancelarse mediante sus controles."
    )

    await interaction.followup.send(
        f"Configuración lista: {info_channel.mention}, "
        f"{admin_channel.mention}, {signup_channel.mention}. "
        "Asigna miembros al rol **Admin Eventos**.",
        ephemeral=True,
    )


@bot.tree.command(
    name="add-admin",
    description="Asigna el rol Admin Eventos",
)
@app_commands.guild_only()
async def add_admin(
    interaction: discord.Interaction,
    miembro: discord.Member,
):
    if not await is_event_admin(interaction):
        return

    if interaction.channel.name != ADMIN:
        return await interaction.response.send_message(
            f"Usa el comando en {ADMIN}.",
            ephemeral=True,
        )

    role = discord.utils.get(interaction.guild.roles, name=ADMIN_ROLE)
    if role:
        await miembro.add_roles(
            role,
            reason=f"Asignado por {interaction.user}",
        )

    await interaction.response.send_message(
        f"Rol asignado a {miembro.mention}."
    )


@bot.tree.command(
    name="null-admin",
    description="Quita el rol Admin Eventos",
)
@app_commands.guild_only()
async def null_admin(
    interaction: discord.Interaction,
    miembro: discord.Member,
):
    if not await is_event_admin(interaction):
        return

    if interaction.channel.name != ADMIN:
        return await interaction.response.send_message(
            f"Usa el comando en {ADMIN}.",
            ephemeral=True,
        )

    role = discord.utils.get(interaction.guild.roles, name=ADMIN_ROLE)
    if role and role in miembro.roles:
        await miembro.remove_roles(
            role,
            reason=f"Retirado por {interaction.user}",
        )

    await interaction.response.send_message(
        f"Rol retirado a {miembro.mention}."
    )


@bot.tree.command(
    name="zona-horaria",
    description="Configura la zona horaria del servidor",
)
@app_commands.guild_only()
@app_commands.autocomplete(zona=autocomplete_timezone)
async def set_timezone(
    interaction: discord.Interaction,
    zona: str,
):
    if not await is_event_admin(interaction):
        return

    if interaction.channel.name != ADMIN:
        return await interaction.response.send_message(
            f"Usa el comando en {ADMIN}.",
            ephemeral=True,
        )

    try:
        ZoneInfo(zona)
    except ZoneInfoNotFoundError:
        return await interaction.response.send_message(
            "Zona no válida; elige una zona de la lista.",
            ephemeral=True,
        )

    server_config = await config(interaction.guild_id)
    if not server_config:
        return await interaction.response.send_message(
            "Ejecuta /configurar-app primero.",
            ephemeral=True,
        )

    server_config["zona_horaria"] = zona
    await api("upsert_server", server=server_config)

    await interaction.response.send_message(
        f"Zona horaria guardada: **{zona}**."
    )


@bot.tree.command(
    name="servidores-eventos",
    description="Muestra servidores conectados disponibles para invitar",
)
@app_commands.guild_only()
async def servers(interaction: discord.Interaction):
    if not await is_event_admin(interaction):
        return

    rows = await api(
        "list_servers",
        exclude_id=str(interaction.guild_id),
    )

    text = "\n".join(
        f"{server['nombre_servidor']} - {server['id_servidor']}"
        for server in rows
    ) or "No hay otros servidores configurados."

    await interaction.response.send_message(
        text[:1900],
        ephemeral=True,
    )


async def autocomplete_game(interaction, current):
    try:
        rows = await catalog(interaction.guild_id)
        return unique_choices(
            rows,
            "juego_id",
            "juego",
            current,
        )
    except Exception:
        log.exception("No se pudo cargar el catálogo de juegos")
        return []


async def autocomplete_mode(interaction, current):
    try:
        game_id = getattr(interaction.namespace, "juego", "")
        if not game_id:
            return []

        rows = await catalog(
            interaction.guild_id,
            juego_id=game_id,
        )

        unique = set()
        choices = []
        query = (current or "").casefold()

        for row in rows:
            value = str(row.get("modalidad_id", "")).strip()
            label = str(
                row.get("_modalidad_visible")
                or row.get("modalidad_es")
                or ""
            ).strip()

            if not value or value in unique:
                continue
            if query and query not in label.casefold():
                continue

            unique.add(value)
            choices.append(
                app_commands.Choice(
                    name=label[:100],
                    value=value[:100],
                )
            )

            if len(choices) == 25:
                break

        return choices

    except Exception:
        log.exception("No se pudo cargar el catálogo de modalidades")
        return []


async def autocomplete_map(interaction, current):
    try:
        game_id = getattr(interaction.namespace, "juego", "")
        mode_id = getattr(interaction.namespace, "modalidad", "")

        if not game_id or not mode_id:
            return []

        rows = await catalog(
            interaction.guild_id,
            juego_id=game_id,
            modalidad_id=mode_id,
        )

        return unique_choices(
            rows,
            "mapa_id",
            "mapa",
            current,
        )

    except Exception:
        log.exception("No se pudo cargar el catálogo de mapas")
        return []


@bot.tree.command(
    name="evento",
    description="Prepara un evento interno o entre clanes",
)
@app_commands.guild_only()
@app_commands.choices(
    tipo=[
        app_commands.Choice(
            name="Evento interno",
            value="interno",
        ),
        app_commands.Choice(
            name="Evento entre clanes",
            value="entre_clanes",
        ),
    ]
)
@app_commands.autocomplete(
    juego=autocomplete_game,
    modalidad=autocomplete_mode,
    mapa=autocomplete_map,
)
async def create_event(
    interaction: discord.Interaction,
    tipo: app_commands.Choice[str],
    nombre: str,
    juego: str,
    modalidad: str,
    mapa: str,
    inicio: str,
    cierre_inscripciones: str,
    vueltas: str,
    descripcion: str,
    servidores_ids: str = "",
):
    if not await is_event_admin(interaction):
        return

    if interaction.channel.name != ADMIN:
        return await interaction.response.send_message(
            f"Usa el comando en {ADMIN}.",
            ephemeral=True,
        )

    server_config = await config(interaction.guild_id)
    if not server_config:
        return await interaction.response.send_message(
            "Ejecuta /configurar-app primero.",
            ephemeral=True,
        )

    try:
        timezone = ZoneInfo(
            server_config.get("zona_horaria", "UTC")
        )

        start = datetime.fromisoformat(
            inicio.replace("Z", "+00:00")
        )
        cutoff = datetime.fromisoformat(
            cierre_inscripciones.replace("Z", "+00:00")
        )

        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone)
        if cutoff.tzinfo is None:
            cutoff = cutoff.replace(tzinfo=timezone)

        if cutoff >= start or start <= datetime.now(start.tzinfo):
            raise ValueError(
                "El cierre debe ser anterior al inicio futuro."
            )

    except (ValueError, ZoneInfoNotFoundError) as ex:
        return await interaction.response.send_message(
            "Fecha/hora inválida. Usa AAAA-MM-DD HH:MM en "
            f"{server_config.get('zona_horaria', 'UTC')}. {ex}",
            ephemeral=True,
        )

    invite_ids = [
        value.strip()
        for value in servidores_ids.split(",")
        if value.strip()
    ]

    if tipo.value == "entre_clanes":
        available = {
            str(server["id_servidor"])
            for server in await api(
                "list_servers",
                exclude_id=str(interaction.guild_id),
            )
        }

        if not invite_ids or any(
            server_id not in available for server_id in invite_ids
        ):
            return await interaction.response.send_message(
                "Usa /servidores-eventos y coloca sus IDs separados por coma "
                "en servidores_ids.",
                ephemeral=True,
            )

    catalog_rows = await catalog(
        interaction.guild_id,
        juego_id=juego,
        modalidad_id=modalidad,
    )

    selected = next(
        (
            row for row in catalog_rows
            if str(row.get("mapa_id")) == str(mapa)
        ),
        None,
    )

    if not selected:
        return await interaction.response.send_message(
            "Ese juego, modalidad o mapa no está activo en Parametros. "
            "Actualiza el catálogo e inténtalo de nuevo.",
            ephemeral=True,
        )

    language = (
        str(server_config.get("idioma", "es"))
        .lower()
        .replace("-", "_")
    )
    modality_column = LANG_COLUMNS.get(language, "modalidad_es")
    modality_label = (
        selected.get(modality_column)
        or selected.get("modalidad_es")
    )
    game_label = selected.get("juego", "")
    map_label = selected.get("mapa", "")

    data = {
        "tipo_evento": tipo.value,
        "nombre_evento": nombre,
        "modalidad": modality_label,
        "mapa": map_label,
        "juego": game_label,
        "cantidad_vueltas": vueltas,
        "fecha_hora_inicio": start.isoformat(),
        "fecha_hora_cierre_inscripciones": cutoff.isoformat(),
        "zona_horaria_creador": server_config.get(
            "zona_horaria",
            "UTC",
        ),
        "descripcion": descripcion,
        "servidores_invitados_ids": invite_ids,
        "servidores_confirmados_ids": [],
    }

    preview = discord.Embed(
        title=nombre,
        description=(
            f"**{tipo.name}** · {game_label} · "
            f"{modality_label} · {map_label}\n"
            f"Inicio: <t:{int(start.timestamp())}:F>\n"
            f"Cierre: <t:{int(cutoff.timestamp())}:F>\n"
            f"Vueltas: {vueltas}\n\n"
            f"{descripcion[:900]}"
        ),
        color=0xD62828,
    )

    await interaction.response.send_message(
        "Revisa la información antes de confirmar.",
        embed=preview,
        view=ConfirmCreate(data, invite_ids),
        ephemeral=True,
    )


@bot.tree.command(
    name="historial-events",
    description="Consulta el historial público de eventos",
)
@app_commands.choices(
    filtro=[
        app_commands.Choice(name=value, value=value)
        for value in ["general", "servidor", "modalidad", "fechas"]
    ]
)
async def history(
    interaction: discord.Interaction,
    filtro: app_commands.Choice[str],
    modalidad: str = "",
    fecha_desde: str = "",
    fecha_hasta: str = "",
):
    await interaction.response.defer(thinking=True)
    filters = {}

    if filtro.value == "servidor" and interaction.guild_id:
        filters["id_servidor_creador"] = str(interaction.guild_id)

    if filtro.value == "modalidad" and modalidad:
        filters["modalidad"] = modalidad

    if filtro.value == "fechas":
        if fecha_desde:
            filters["fecha_desde"] = fecha_desde
        if fecha_hasta:
            filters["fecha_hasta"] = fecha_hasta

    try:
        events = await api("history", filters=filters)

        lines = [
            (
                f"**{event.get('nombre_evento', 'Evento')}** | "
                f"{event.get('modalidad', '')} | "
                f"{event.get('estado', '')}\n"
                f"{event.get('fecha_hora_inicio', 'Sin fecha')}"
            )
            for event in events[:30]
        ] or ["No hay eventos para ese filtro."]

        text = "\n\n".join(lines)
        for position in range(0, len(text), 1850):
            await interaction.followup.send(
                text[position:position + 1850]
            )

    except Exception as ex:
        await interaction.followup.send(
            f"Error consultando historial: {ex}"
        )


async def health(_request):
    return web.json_response({
        "ok": True,
        "service": "Events.xyz",
    })


async def main():
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/healthz", health)

    runner = web.AppRunner(app)
    await runner.setup()

    port = int(os.getenv("PORT", "10000"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()

    log.info("Health endpoint activo en el puerto %s", port)

    try:
        async with bot:
            await bot.start(TOKEN)
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
