import asyncio
import io
import time
from datetime import timedelta
import logging
from typing import Optional
import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from bot.config import Config
from bot.utils import LogColors
from bot.cogs.user_profile import tracker, format_voice_duration
from bot.card_generator import create_leaderboard_card_image

logger = logging.getLogger("bot.cogs.leaderboards")

MEDALS = ["🥇", "🥈", "🥉", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]
ALLOWED_BUTTON_STATS_IDS = {821428386727460915, 390855855110619136}

_AVATAR_CACHE: dict[int, tuple[bytes, float]] = {}
_TOP_CARD_CACHE: dict[tuple[int, str, str], tuple[bytes, float]] = {}


def format_voice_duration_short(seconds: float) -> str:
    """Компактное форматирование времени для аккуратного размещения в пилюлях карточки топа (только в часах и минутах)."""
    secs = int(seconds)
    hours, rem = divmod(secs, 3600)
    mins, s = divmod(rem, 60)
    if hours > 0:
        return f"{hours} ч. {mins} мин." if mins > 0 else f"{hours} ч."
    if mins > 0:
        return f"{mins} мин. {s} с." if s > 0 else f"{mins} мин."
    return f"{s} с."


async def _fetch_member_avatar_bytes(member: Optional[discord.Member]) -> Optional[bytes]:
    """Асинхронно скачивает аватарку участника с кэшированием в памяти на 15 минут."""
    if not member or not getattr(member, "display_avatar", None):
        return None
    user_id = member.id
    now = time.time()
    if user_id in _AVATAR_CACHE:
        b_data, cached_at = _AVATAR_CACHE[user_id]
        if now - cached_at < 900:
            return b_data
    try:
        data = await asyncio.wait_for(member.display_avatar.read(), timeout=2.5)
        _AVATAR_CACHE[user_id] = (data, now)
        return data
    except Exception:
        return None


async def build_voice_top_card(guild: Optional[discord.Guild], period: str = "week", animated: bool = True) -> Optional[discord.File]:
    """Генерирует графическую карточку голосового топа (PNG или анимированный GIF с кэшированием)."""
    guild_id = guild.id if guild else 0
    now = time.time()
    cache_key = (guild_id, "voice", period)
    ext = "gif" if animated else "png"

    # Быстрый возврат из кэша (до 15 минут), чтобы мгновенно отвечать при кликах кнопок
    if cache_key in _TOP_CARD_CACHE:
        cached_bytes, cached_at = _TOP_CARD_CACHE[cache_key]
        if now - cached_at < 900:
            nonce = int(now * 1000)
            return discord.File(io.BytesIO(cached_bytes), filename=f"voice_top_{period}_{nonce}.{ext}")

    bot_ids = {m.id for m in guild.members if m.bot} if guild else set()
    if guild and guild.me:
        bot_ids.add(guild.me.id)

    top_data = tracker.get_top_voice(guild_id, period=period, limit=10, exclude_user_ids=bot_ids)
    period_labels = {
        "week": "За неделю",
        "month": "За месяц",
        "all": "За всё время",
    }
    period_title = period_labels.get(period, "За неделю")

    entries = []
    fetch_tasks = []
    members = []
    for user_id, secs in top_data:
        m = guild.get_member(user_id) if guild else None
        if m and m.bot:
            continue
        members.append((user_id, m, secs))
        fetch_tasks.append(_fetch_member_avatar_bytes(m))

    avatar_results = await asyncio.gather(*fetch_tasks, return_exceptions=True) if fetch_tasks else []

    for idx, (user_id, m, secs) in enumerate(members):
        av_bytes = avatar_results[idx] if idx < len(avatar_results) and isinstance(avatar_results[idx], (bytes, bytearray)) else None
        name = m.display_name if m else f"Участник {user_id}"
        score_str = format_voice_duration_short(secs)
        entries.append({
            "rank": idx + 1,
            "name": name,
            "score_str": score_str,
            "avatar_bytes": av_bytes,
            "is_empty": False
        })

    try:
        buf = await asyncio.to_thread(
            create_leaderboard_card_image,
            title="ТОП УЧАСТНИКОВ • СЕРВЕР",
            subtitle="Голосовые каналы",
            period_label=period_title,
            entries=entries,
            is_voice=True,
            animated=animated
        )
        card_bytes = buf.getvalue()
        _TOP_CARD_CACHE[cache_key] = (card_bytes, now)
        nonce = int(now * 1000)
        return discord.File(io.BytesIO(card_bytes), filename=f"voice_top_{period}_{nonce}.{ext}")
    except Exception as e:
        logger.error(f"Ошибка генерации карточки голосового топа: {e}", exc_info=True)
        return None


async def build_messages_top_card(guild: Optional[discord.Guild], period: str = "week", animated: bool = True) -> Optional[discord.File]:
    """Генерирует графическую карточку топа по сообщениям (PNG или анимированный GIF с кэшированием)."""
    guild_id = guild.id if guild else 0
    now = time.time()
    cache_key = (guild_id, "msgs", period)
    ext = "gif" if animated else "png"

    # Быстрый возврат из кэша (до 15 минут)
    if cache_key in _TOP_CARD_CACHE:
        cached_bytes, cached_at = _TOP_CARD_CACHE[cache_key]
        if now - cached_at < 900:
            nonce = int(now * 1000)
            return discord.File(io.BytesIO(cached_bytes), filename=f"msgs_top_{period}_{nonce}.{ext}")

    bot_ids = {m.id for m in guild.members if m.bot} if guild else set()
    if guild and guild.me:
        bot_ids.add(guild.me.id)

    top_data = tracker.get_top_messages(guild_id, period=period, limit=10, exclude_user_ids=bot_ids)
    period_labels = {
        "week": "За неделю",
        "month": "За месяц",
        "all": "За всё время",
    }
    period_title = period_labels.get(period, "За неделю")

    entries = []
    fetch_tasks = []
    members = []
    for user_id, count in top_data:
        m = guild.get_member(user_id) if guild else None
        if m and m.bot:
            continue
        members.append((user_id, m, count))
        fetch_tasks.append(_fetch_member_avatar_bytes(m))

    avatar_results = await asyncio.gather(*fetch_tasks, return_exceptions=True) if fetch_tasks else []

    for idx, (user_id, m, count) in enumerate(members):
        av_bytes = avatar_results[idx] if idx < len(avatar_results) and isinstance(avatar_results[idx], (bytes, bytearray)) else None
        name = m.display_name if m else f"Участник {user_id}"
        score_str = f"{count:,} сообщ.".replace(",", " ")
        entries.append({
            "rank": idx + 1,
            "name": name,
            "score_str": score_str,
            "avatar_bytes": av_bytes,
            "is_empty": False
        })

    try:
        buf = await asyncio.to_thread(
            create_leaderboard_card_image,
            title="ТОП УЧАСТНИКОВ • СЕРВЕР",
            subtitle="Текстовый чат",
            period_label=period_title,
            entries=entries,
            is_voice=False,
            animated=animated
        )
        card_bytes = buf.getvalue()
        _TOP_CARD_CACHE[cache_key] = (card_bytes, now)
        nonce = int(now * 1000)
        return discord.File(io.BytesIO(card_bytes), filename=f"msgs_top_{period}_{nonce}.{ext}")
    except Exception as e:
        logger.error(f"Ошибка генерации карточки топа сообщений: {e}", exc_info=True)
        return None


def build_voice_top_embed(guild: Optional[discord.Guild], period: str = "week") -> discord.Embed:
    guild_id = guild.id if guild else 0
    bot_ids = {m.id for m in guild.members if m.bot} if guild else set()
    if guild and guild.me:
        bot_ids.add(guild.me.id)

    top_data = tracker.get_top_voice(guild_id, period=period, limit=10, exclude_user_ids=bot_ids)

    period_labels = {
        "week": "За неделю (последние 7 дней)",
        "month": "За месяц (последние 30 дней)",
        "all": "За всё время",
    }
    period_title = period_labels.get(period, "За неделю")

    embed = discord.Embed(
        title=f"🎙️ Топ участников по голосовому времени",
        color=LogColors.BLUE,
        timestamp=discord.utils.utcnow()
    )

    lines = [f"📊 **Период:** `{period_title}`\n"]
    if top_data:
        for idx, (user_id, secs) in enumerate(top_data):
            medal = MEDALS[idx] if idx < len(MEDALS) else f"**#{idx+1}**"
            dur_str = format_voice_duration(secs)
            lines.append(f"{medal} <@{user_id}> — **{dur_str}**")
    else:
        lines.append("*В выбранном периоде пока нет активности в голосовых каналах.*")

    embed.description = "\n".join(lines)
    embed.set_footer(text="Нажимайте кнопки ниже для переключения периода")
    return embed


def build_messages_top_embed(guild: Optional[discord.Guild], period: str = "week") -> discord.Embed:
    guild_id = guild.id if guild else 0
    bot_ids = {m.id for m in guild.members if m.bot} if guild else set()
    if guild and guild.me:
        bot_ids.add(guild.me.id)

    top_data = tracker.get_top_messages(guild_id, period=period, limit=10, exclude_user_ids=bot_ids)

    period_labels = {
        "week": "За неделю (последние 7 дней)",
        "month": "За месяц (последние 30 дней)",
        "all": "За всё время",
    }
    period_title = period_labels.get(period, "За неделю")

    embed = discord.Embed(
        title=f"💬 Топ участников по сообщениям",
        color=LogColors.GREEN,
        timestamp=discord.utils.utcnow()
    )

    lines = [f"📊 **Период:** `{period_title}`\n"]
    if top_data:
        for idx, (user_id, count) in enumerate(top_data):
            medal = MEDALS[idx] if idx < len(MEDALS) else f"**#{idx+1}**"
            lines.append(f"{medal} <@{user_id}> — **{count}** сообщений")
    else:
        lines.append("*В выбранном периоде пока нет сообщений.*")

    embed.description = "\n".join(lines)
    embed.set_footer(text="Нажимайте кнопки ниже для переключения периода")
    return embed


def build_rules_embed(guild: Optional[discord.Guild]) -> discord.Embed:
    voice_role = guild.get_role(Config.VOICE_TOP_ROLE_ID) if guild else None
    chat_role = guild.get_role(Config.CHAT_TOP_ROLE_ID) if guild else None

    v_role_str = voice_role.mention if voice_role else f"`ID: {Config.VOICE_TOP_ROLE_ID}`"
    c_role_str = chat_role.mention if chat_role else f"`ID: {Config.CHAT_TOP_ROLE_ID}`"

    embed = discord.Embed(
        title="📜 Правила и условия получения ежемесячных наград",
        color=LogColors.PURPLE,
        timestamp=discord.utils.utcnow()
    )

    embed.description = (
        "Каждый месяц самые активные участники сервера соревнуются за эксклюзивные роли лидеров!\n"
        "Подведение итогов и выдача наград происходит **автоматически в конце каждого месяца**."
    )

    embed.add_field(
        name="🎙️ Награда за голосовой чат",
        value=(
            f"• **Роль:** {v_role_str}\n"
            f"• **Условие:** Занять **1-е место** по времени нахождения в голосовых каналах за календарный месяц."
        ),
        inline=False
    )

    embed.add_field(
        name="💬 Награда за активность в текстовом чате",
        value=(
            f"• **Роль:** {c_role_str}\n"
            f"• **Условие:** Занять **1-е место** по количеству отправленных сообщений за календарный месяц."
        ),
        inline=False
    )

    embed.add_field(
        name="⚖️ Правила и ограничения",
        value=(
            "1. **Смена победителей:** Роли выдаются ровно на один месяц. При наступлении нового месяца роли забираются у предыдущих лидеров и передаются новым.\n"
            "2. **Одна роль в одни руки:** Один участник **не может** обладать сразу двумя этими ролями одновременно.\n"
            "3. **Если участник занял 1-е место в обоих топах:**\n"
            "   • Бот автоматически оценивает процентный отрыв от 2-го места в голосовом топе и в чате.\n"
            "   • Участник получает ту роль, где его **отрыв от преследователя наибольший**.\n"
            "   • Вторая роль автоматически достается участнику, занявшему **2-е место** в другом топе.\n"
            "4. **Сброс при выходе:** Если участник покидает сервер или блокируется, вся его статистика в базе данных полностью аннулируется."
        ),
        inline=False
    )

    embed.set_footer(text="Discord Activity Rewards • Обновляется автоматически")
    return embed


class VoiceTopView(discord.ui.View):
    """Интерактивная панель переключения периодов топа по голосовому времени."""

    def __init__(self, current_period: str = "week"):
        super().__init__(timeout=None)
        self.current_period = current_period
        self.btn_week.style = discord.ButtonStyle.primary if current_period == "week" else discord.ButtonStyle.secondary
        self.btn_month.style = discord.ButtonStyle.primary if current_period == "month" else discord.ButtonStyle.secondary
        self.btn_all.style = discord.ButtonStyle.primary if current_period == "all" else discord.ButtonStyle.secondary

    async def _handle_period_change(self, interaction: discord.Interaction, period: str):
        # 1. Быстрый путь: если карточка уже в кэше — мгновенный ответ через edit_message (без defer)
        guild_id = interaction.guild.id if interaction.guild else 0
        asyncio.create_task(asyncio.to_thread(tracker.record_button_click, guild_id, interaction.user.id, f"voice_{period}"))
        cache_key = (guild_id, "voice", period)
        now = time.time()
        cached = _TOP_CARD_CACHE.get(cache_key)

        if cached and (now - cached[1] < 900) and not interaction.response.is_done():
            nonce = int(now * 1000)
            card_file = discord.File(io.BytesIO(cached[0]), filename=f"voice_top_{period}_{nonce}.gif")
            view = VoiceTopView(current_period=period)
            try:
                await interaction.response.edit_message(attachments=[card_file], embed=None, view=view)
                return
            except Exception as e:
                logger.warning(f"Ошибка мгновенного ответа из кэша (голос): {e}")

        # 2. Если карточки нет в кэше — подтверждаем ожидание и генерируем
        if not interaction.response.is_done():
            try:
                await interaction.response.defer()
            except Exception:
                pass

        try:
            card_file = await build_voice_top_card(interaction.guild, period=period, animated=True)
            view = VoiceTopView(current_period=period)
            if card_file:
                await interaction.edit_original_response(attachments=[card_file], embed=None, view=view)
            else:
                embed = await asyncio.to_thread(build_voice_top_embed, interaction.guild, period)
                await interaction.edit_original_response(embed=embed, view=view)
        except (discord.NotFound, discord.HTTPException) as e:
            logger.warning(f"Ошибка при смене периода голосового топа: {e}")
        except Exception as e:
            logger.exception(f"Исключение при обновлении голосового топа: {e}")

    @discord.ui.button(label="📅 За неделю", style=discord.ButtonStyle.primary, custom_id="voicetop_btn_week")
    async def btn_week(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._handle_period_change(interaction, "week")

    @discord.ui.button(label="🗓️ За месяц", style=discord.ButtonStyle.secondary, custom_id="voicetop_btn_month")
    async def btn_month(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._handle_period_change(interaction, "month")

    @discord.ui.button(label="🏆 За всё время", style=discord.ButtonStyle.secondary, custom_id="voicetop_btn_all")
    async def btn_all(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._handle_period_change(interaction, "all")


class MessagesTopView(discord.ui.View):
    """Интерактивная панель переключения периодов топа по сообщениям."""

    def __init__(self, current_period: str = "week"):
        super().__init__(timeout=None)
        self.current_period = current_period
        self.btn_week.style = discord.ButtonStyle.primary if current_period == "week" else discord.ButtonStyle.secondary
        self.btn_month.style = discord.ButtonStyle.primary if current_period == "month" else discord.ButtonStyle.secondary
        self.btn_all.style = discord.ButtonStyle.primary if current_period == "all" else discord.ButtonStyle.secondary

    async def _handle_period_change(self, interaction: discord.Interaction, period: str):
        guild_id = interaction.guild.id if interaction.guild else 0
        asyncio.create_task(asyncio.to_thread(tracker.record_button_click, guild_id, interaction.user.id, f"msgs_{period}"))
        cache_key = (guild_id, "msgs", period)
        now = time.time()
        cached = _TOP_CARD_CACHE.get(cache_key)

        if cached and (now - cached[1] < 900) and not interaction.response.is_done():
            nonce = int(now * 1000)
            card_file = discord.File(io.BytesIO(cached[0]), filename=f"msgs_top_{period}_{nonce}.gif")
            view = MessagesTopView(current_period=period)
            try:
                await interaction.response.edit_message(attachments=[card_file], embed=None, view=view)
                return
            except Exception as e:
                logger.warning(f"Ошибка мгновенного ответа из кэша (сообщения): {e}")

        if not interaction.response.is_done():
            try:
                await interaction.response.defer()
            except Exception:
                pass

        try:
            card_file = await build_messages_top_card(interaction.guild, period=period, animated=True)
            view = MessagesTopView(current_period=period)
            if card_file:
                await interaction.edit_original_response(attachments=[card_file], embed=None, view=view)
            else:
                embed = await asyncio.to_thread(build_messages_top_embed, interaction.guild, period)
                await interaction.edit_original_response(embed=embed, view=view)
        except (discord.NotFound, discord.HTTPException) as e:
            logger.warning(f"Ошибка при смене периода топа сообщений: {e}")
        except Exception as e:
            logger.exception(f"Исключение при обновлении топа сообщений: {e}")

    @discord.ui.button(label="📅 За неделю", style=discord.ButtonStyle.primary, custom_id="msgstop_btn_week")
    async def btn_week(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._handle_period_change(interaction, "week")

    @discord.ui.button(label="🗓️ За месяц", style=discord.ButtonStyle.secondary, custom_id="msgstop_btn_month")
    async def btn_month(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._handle_period_change(interaction, "month")

    @discord.ui.button(label="🏆 За всё время", style=discord.ButtonStyle.secondary, custom_id="msgstop_btn_all")
    async def btn_all(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._handle_period_change(interaction, "all")


class LeaderboardsCog(commands.Cog):
    """Публикация и автообновление топов активности (голосовые каналы и сообщения)."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._lock = asyncio.Lock()
        self.auto_refresh_tops.start()
        self.auto_check_monthly_rewards.start()

    def cog_unload(self):
        self.auto_refresh_tops.cancel()
        self.auto_check_monthly_rewards.cancel()

    def _is_admin(self, member: discord.Member) -> bool:
        """Проверяет, является ли пользователь администратором или владельцем сервера."""
        if not isinstance(member, discord.Member):
            return False
        return member.guild_permissions.administrator or (member.guild and member.id == member.guild.owner_id)

    async def update_guild_leaderboard(self, guild: discord.Guild, recreate: bool = False) -> tuple[bool, str]:
        """Обновляет или отправляет карточки топов и правил в настроенный канал, очищая дубликаты.
        Если recreate=True, старые сообщения бота полностью удаляются и отправляются заново."""
        async with self._lock:
            # Сбрасываем кэш сгенерированных карточек для отображения свежих данных
            _TOP_CARD_CACHE.clear()

            channel = self.bot.get_channel(Config.TOP_CHANNEL_ID)
            if not isinstance(channel, discord.TextChannel):
                return False, f"Канал топов с ID `{Config.TOP_CHANNEL_ID}` не найден."

            perms = channel.permissions_for(guild.me)
            if not (perms.send_messages and perms.embed_links):
                logger.warning(f"Нет прав Send Messages или Embed Links в канале топов #{channel.name}")
                return False, f"У бота отсутствуют права 'Send Messages' или 'Embed Links' в #{channel.name}."

            voice_msg_id, msgs_msg_id, rules_msg_id = tracker.get_top_message_ids(guild.id)
            voice_msg: Optional[discord.Message] = None
            msgs_msg: Optional[discord.Message] = None
            rules_msg: Optional[discord.Message] = None

            # Ищем существующие сообщения бота в истории канала
            existing_voice_msgs: list[discord.Message] = []
            existing_text_msgs: list[discord.Message] = []
            existing_rules_msgs: list[discord.Message] = []
            all_bot_msgs: list[discord.Message] = []

            try:
                async for msg in channel.history(limit=50):
                    if msg.author.id == self.bot.user.id:
                        all_bot_msgs.append(msg)
                        if voice_msg_id and msg.id == voice_msg_id:
                            existing_voice_msgs.append(msg)
                        elif msgs_msg_id and msg.id == msgs_msg_id:
                            existing_text_msgs.append(msg)
                        elif rules_msg_id and msg.id == rules_msg_id:
                            existing_rules_msgs.append(msg)
                        elif msg.embeds:
                            title = msg.embeds[0].title or ""
                            if "голосовому времени" in title or "Голосовые каналы" in title:
                                existing_voice_msgs.append(msg)
                            elif "по сообщениям" in title or "Текстовые каналы" in title:
                                existing_text_msgs.append(msg)
                            elif "Правила и условия" in title:
                                existing_rules_msgs.append(msg)
                        elif msg.attachments:
                            att_names = [a.filename for a in msg.attachments]
                            if any("voice_top" in a for a in att_names):
                                existing_voice_msgs.append(msg)
                            elif any("msgs_top" in a for a in att_names):
                                existing_text_msgs.append(msg)
            except (aiohttp.ClientError, asyncio.TimeoutError, discord.HTTPException) as e:
                logger.warning(f"Ошибка при проверке истории #{channel.name}: {e}")
                return False, f"Ошибка при проверке истории #{channel.name}: {e}"
            except Exception as e:
                logger.warning(f"Ошибка при проверке истории #{channel.name}: {e}")
                return False, f"Ошибка при проверке истории #{channel.name}: {e}"

            if recreate:
                # 1. Принудительное удаление ВСЕХ старых сообщений бота
                to_delete: dict[int, discord.Message] = {m.id: m for m in all_bot_msgs}
                for mid in (voice_msg_id, msgs_msg_id, rules_msg_id):
                    if mid and mid not in to_delete:
                        try:
                            f_msg = await channel.fetch_message(mid)
                            to_delete[mid] = f_msg
                        except Exception:
                            pass

                for old_m in to_delete.values():
                    try:
                        await old_m.delete()
                        await asyncio.sleep(0.35)
                    except Exception as e:
                        logger.warning(f"Ошибка удаления старого сообщения {old_m.id}: {e}")

                existing_voice_msgs = []
                existing_text_msgs = []
                existing_rules_msgs = []
                voice_msg = None
                msgs_msg = None
                rules_msg = None
                in_correct_order = False
            else:
                # Если бот обнаружил дубликаты, удаляем лишние
                if len(existing_voice_msgs) > 1:
                    for extra in existing_voice_msgs[1:]:
                        try:
                            await extra.delete()
                        except Exception:
                            pass
                    existing_voice_msgs = existing_voice_msgs[:1]

                if len(existing_text_msgs) > 1:
                    for extra in existing_text_msgs[1:]:
                        try:
                            await extra.delete()
                        except Exception:
                            pass
                    existing_text_msgs = existing_text_msgs[:1]

                if len(existing_rules_msgs) > 1:
                    for extra in existing_rules_msgs[1:]:
                        try:
                            await extra.delete()
                        except Exception:
                            pass
                    existing_rules_msgs = existing_rules_msgs[:1]

                if existing_voice_msgs:
                    voice_msg = existing_voice_msgs[0]
                elif voice_msg_id:
                    try:
                        voice_msg = await channel.fetch_message(voice_msg_id)
                    except (discord.NotFound, discord.HTTPException):
                        voice_msg = None

                if existing_text_msgs:
                    msgs_msg = existing_text_msgs[0]
                elif msgs_msg_id:
                    try:
                        msgs_msg = await channel.fetch_message(msgs_msg_id)
                    except (discord.NotFound, discord.HTTPException):
                        msgs_msg = None

                if existing_rules_msgs:
                    rules_msg = existing_rules_msgs[0]
                elif rules_msg_id:
                    try:
                        rules_msg = await channel.fetch_message(rules_msg_id)
                    except (discord.NotFound, discord.HTTPException):
                        rules_msg = None

                # Проверяем, существуют ли все 3 сообщения и идут ли они в правильном порядке:
                # 1: Правила -> 2: Голосовой топ -> 3: Топ сообщений
                in_correct_order = (
                    rules_msg is not None and
                    voice_msg is not None and
                    msgs_msg is not None and
                    rules_msg.id != voice_msg.id and
                    voice_msg.id != msgs_msg.id and
                    rules_msg.created_at < voice_msg.created_at < msgs_msg.created_at
                )

            voice_card = await build_voice_top_card(guild, period="week", animated=True)
            voice_view = VoiceTopView(current_period="week")

            msgs_card = await build_messages_top_card(guild, period="week", animated=True)
            msgs_view = MessagesTopView(current_period="week")

            rules_embed = build_rules_embed(guild)

            if in_correct_order and not recreate:
                try:
                    # Редактируем правила только если текст/поля изменились, чтобы не тратить лимит правок
                    existing_rules_embed = rules_msg.embeds[0] if rules_msg.embeds else None
                    if (
                        existing_rules_embed is None
                        or existing_rules_embed.title != rules_embed.title
                        or existing_rules_embed.description != rules_embed.description
                        or len(existing_rules_embed.fields) != len(rules_embed.fields)
                        or any(
                            (ef.name, ef.value) != (nf.name, nf.value)
                            for ef, nf in zip(existing_rules_embed.fields, rules_embed.fields)
                        )
                    ):
                        await rules_msg.edit(embed=rules_embed)
                    if voice_card:
                        await voice_msg.edit(attachments=[voice_card], embed=None, view=voice_view)
                    else:
                        await voice_msg.edit(embed=build_voice_top_embed(guild, period="week"), view=voice_view)

                    if msgs_card:
                        await msgs_msg.edit(attachments=[msgs_card], embed=None, view=msgs_view)
                    else:
                        await msgs_msg.edit(embed=build_messages_top_embed(guild, period="week"), view=msgs_view)
                except discord.HTTPException as e:
                    if e.status == 429 and e.code != 30046:
                        logger.warning(f"Rate limit при обновлении карточек в #{channel.name}: {e}")
                        return False, f"Rate limit Discord при обновлении #{channel.name}: {e}"
                    logger.warning(f"Ошибка при обновлении карточек: {e}")
                    in_correct_order = False
                except Exception as e:
                    logger.warning(f"Ошибка при обновлении карточек: {e}")
                    in_correct_order = False

            if not in_correct_order:
                # Очищаем оставшиеся карточки бота и отправляем заново в строгом порядке
                all_bot_msgs_cleanup = list({
                    m.id: m for m in (existing_rules_msgs + existing_voice_msgs + existing_text_msgs)
                }.values())

                for old_m in all_bot_msgs_cleanup:
                    try:
                        await old_m.delete()
                    except Exception:
                        pass

                # Пересоздаем файлы, если они уже были открыты
                if not voice_card or getattr(voice_card.fp, "closed", False):
                    voice_card = await build_voice_top_card(guild, period="week", animated=True)
                if not msgs_card or getattr(msgs_card.fp, "closed", False):
                    msgs_card = await build_messages_top_card(guild, period="week", animated=True)

                # 1. Первое сообщение: Правила и условия наград
                rules_msg = await channel.send(embed=rules_embed)
                # 2. Второе сообщение: Голосовой топ
                if voice_card:
                    voice_msg = await channel.send(file=voice_card, view=voice_view)
                else:
                    voice_msg = await channel.send(embed=build_voice_top_embed(guild, period="week"), view=voice_view)
                # 3. Третье сообщение: Топ по сообщениям
                if msgs_card:
                    msgs_msg = await channel.send(file=msgs_card, view=msgs_view)
                else:
                    msgs_msg = await channel.send(embed=build_messages_top_embed(guild, period="week"), view=msgs_view)

            # Сохраняем актуальные ID всех 3 сообщений
            tracker.save_top_message_ids(
                guild.id,
                voice_msg.id if voice_msg else None,
                msgs_msg.id if msgs_msg else None,
                rules_msg.id if rules_msg else None
            )

            # Проверяем права роли @everyone на чтение истории
            warning_text = ""
            default_role = guild.default_role
            if default_role:
                channel_perms = channel.permissions_for(default_role)
                if not channel_perms.read_message_history:
                    warning_text += (
                        "\n\n⚠️ **Важное замечание:** В настройках канала "
                        f"#{channel.name} у роли `@everyone` выключено право **«Читать историю сообщений»** (Read Message History)!\n"
                        "Поэтому новые игроки не могут видеть текст сообщений, отправленных до их захода. "
                        "Чтобы это исправить, включите в настройках канала: **Настройки канала -> Права доступа -> @everyone -> Читать историю сообщений** (зеленая галочка)."
                    )
                elif not channel_perms.view_channel:
                    warning_text += (
                        "\n\n⚠️ **Важное замечание:** В настройках канала "
                        f"#{channel.name} у роли `@everyone` выключено право **«Просматривать канал»**!"
                    )

            # Фоновый прогрев остальных периодов для мгновенного отклика кнопок
            asyncio.create_task(self.precache_all_periods(guild))
            return True, warning_text

    async def precache_all_periods(self, guild: discord.Guild):
        """В фоне генерирует остальные периоды в RAM, гарантируя мгновенный отклик при кликах."""
        for p in ("month", "all"):
            try:
                await build_voice_top_card(guild, period=p, animated=True)
                await build_messages_top_card(guild, period=p, animated=True)
            except Exception as e:
                logger.warning(f"Ошибка предкэширования периода {p}: {e}")

    @tasks.loop(minutes=15)
    async def auto_refresh_tops(self):
        """Регулярно обновляет информацию в карточках топов каждые 15 минут."""
        for guild in self.bot.guilds:
            try:
                await self.update_guild_leaderboard(guild)
            except (aiohttp.ClientError, asyncio.TimeoutError, discord.DiscordServerError) as e:
                logger.warning(f"Сетевой таймаут при фоновом обновлении топов на '{guild.name}': {e}")
            except discord.HTTPException as e:
                if e.status == 429:
                    logger.warning(f"Rate limit Discord при фоновом обновлении топов на '{guild.name}': {e}")
                else:
                    logger.exception(f"Ошибка при фоновом обновлении топов на '{guild.name}': {e}")
            except Exception as e:
                logger.exception(f"Ошибка при фоновом обновлении топов на '{guild.name}': {e}")

    @auto_refresh_tops.before_loop
    async def before_auto_refresh(self):
        await self.bot.wait_until_ready()

    async def distribute_monthly_roles(self, guild: discord.Guild, target_month: Optional[str] = None) -> tuple[bool, str, Optional[discord.Embed]]:
        """
        Выдает ежемесячные роли победителям топов (по голосу и сообщениям):
        - Снимает роли у предыдущих победителей
        - Взаимное исключение: 1 участник не может иметь обе роли
        - При лидерстве одного участника в обоих топах: роль отдается тому топу, где отрыв от 2-го места больше.
          Вторая роль достается 2-му месту.
        - Сохраняет факт вручения в БД и отправляет красивое объявление.
        """
        now = discord.utils.utcnow()
        if not target_month:
            if now.day == 1:
                target_month = (now.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
            else:
                target_month = now.strftime("%Y-%m")

        bot_ids = {m.id for m in guild.members if m.bot}
        if guild.me:
            bot_ids.add(guild.me.id)

        voice_top = tracker.get_top_voice(guild.id, limit=5, month_str=target_month, exclude_user_ids=bot_ids)
        chat_top = tracker.get_top_messages(guild.id, limit=5, month_str=target_month, exclude_user_ids=bot_ids)

        if not voice_top and not chat_top:
            return False, f"Нет данных активности за месяц `{target_month}`.", None

        voice_role = guild.get_role(Config.VOICE_TOP_ROLE_ID)
        chat_role = guild.get_role(Config.CHAT_TOP_ROLE_ID)

        if not voice_role and not chat_role:
            return False, "Роли победителей (VOICE_TOP_ROLE_ID / CHAT_TOP_ROLE_ID) не найдены на сервере.", None

        v1_id, v1_score = voice_top[0] if voice_top else (None, 0.0)
        v2_id, v2_score = voice_top[1] if len(voice_top) > 1 else (None, 0.0)

        c1_id, c1_score = chat_top[0] if chat_top else (None, 0)
        c2_id, c2_score = chat_top[1] if len(chat_top) > 1 else (None, 0)

        voice_winner_id: Optional[int] = None
        chat_winner_id: Optional[int] = None
        tie_details: Optional[str] = None

        if v1_id is not None and c1_id is None:
            voice_winner_id = v1_id
        elif c1_id is not None and v1_id is None:
            chat_winner_id = c1_id
        elif v1_id != c1_id:
            voice_winner_id = v1_id
            chat_winner_id = c1_id
        else:
            # v1_id == c1_id: один участник на первом месте в обоих топах!
            # Вычисляем относительный отрыв от 2-го места
            if v2_score > 0:
                v_margin = (v1_score - v2_score) / v2_score
                v_margin_str = f"+{v_margin * 100:.1f}%"
            else:
                v_margin = 999999.0
                v_margin_str = "абсолютный (нет 2-го места)"

            if c2_score > 0:
                c_margin = (c1_score - c2_score) / float(c2_score)
                c_margin_str = f"+{c_margin * 100:.1f}%"
            else:
                c_margin = 999999.0
                c_margin_str = "абсолютный (нет 2-го места)"

            same_user = v1_id
            if v_margin >= c_margin:
                # Отрыв по голосу больше: отдаем голосовую роль, а роль чата отдаем 2-му месту
                voice_winner_id = same_user
                chat_winner_id = c2_id
                tie_details = (
                    f"⭐ Участник <@{same_user}> занял **1-е место в обоих топах**!\n"
                    f"• Отрыв в голосовом топе: **{v_margin_str}**\n"
                    f"• Отрыв в топе сообщений: **{c_margin_str}**\n"
                    f"🎙️ По правилу наибольшего отрыва ему присвоена роль за голосовой чат!\n"
                    f"💬 Роль за текстовый чат переходит ко **2-му месту** — <@{c2_id}>."
                )
            else:
                # Отрыв по сообщениям больше: отдаем роль чата, а голосовую роль отдаем 2-му месту
                chat_winner_id = same_user
                voice_winner_id = v2_id
                tie_details = (
                    f"⭐ Участник <@{same_user}> занял **1-е место в обоих топах**!\n"
                    f"• Отрыв в топе сообщений: **{c_margin_str}**\n"
                    f"• Отрыв в голосовом топе: **{v_margin_str}**\n"
                    f"💬 По правилу наибольшего отрыва ему присвоена роль за текстовый чат!\n"
                    f"🎙️ Роль за голосовой чат переходит ко **2-му месту** — <@{v2_id}>."
                )

        # 1. Забираем роли у предыдущих победителей
        if voice_role:
            for member in voice_role.members:
                if member.id != voice_winner_id:
                    try:
                        await member.remove_roles(voice_role, reason=f"Смена победителя голосового топа за {target_month}")
                    except Exception as e:
                        logger.warning(f"Не удалось снять роль голоса у {member.name}: {e}")

        if chat_role:
            for member in chat_role.members:
                if member.id != chat_winner_id:
                    try:
                        await member.remove_roles(chat_role, reason=f"Смена победителя топа сообщений за {target_month}")
                    except Exception as e:
                        logger.warning(f"Не удалось снять роль чата у {member.name}: {e}")

        # 2. Выдаем роли новым победителям
        if voice_role and voice_winner_id:
            m = guild.get_member(voice_winner_id)
            if m and voice_role not in m.roles:
                try:
                    await m.add_roles(voice_role, reason=f"Победитель голосового топа за {target_month}")
                except Exception as e:
                    logger.warning(f"Не удалось выдать роль голоса {m.name}: {e}")

        if chat_role and chat_winner_id:
            m = guild.get_member(chat_winner_id)
            if m and chat_role not in m.roles:
                try:
                    await m.add_roles(chat_role, reason=f"Победитель топа сообщений за {target_month}")
                except Exception as e:
                    logger.warning(f"Не удалось выдать роль чата {m.name}: {e}")

        # Записываем факт награждения в SQLite
        tracker.record_month_reward(guild.id, target_month, voice_winner_id, chat_winner_id)

        # 3. Формируем объявление
        embed = discord.Embed(
            title=f"👑 Итоги месяца ({target_month}) и вручение ролей!",
            color=LogColors.PURPLE,
            timestamp=discord.utils.utcnow()
        )

        v_mention = f"<@{voice_winner_id}>" if voice_winner_id else "`Никто`"
        v_role_mention = voice_role.mention if voice_role else f"`ID: {Config.VOICE_TOP_ROLE_ID}`"
        v_stat = format_voice_duration(v1_score if voice_winner_id == v1_id else v2_score)

        c_mention = f"<@{chat_winner_id}>" if chat_winner_id else "`Никто`"
        c_role_mention = chat_role.mention if chat_role else f"`ID: {Config.CHAT_TOP_ROLE_ID}`"
        c_stat = f"{c1_score if chat_winner_id == c1_id else c2_score} сообщений"

        embed.add_field(
            name="🎙️ Победитель голосового топа",
            value=f"Участник: {v_mention}\nНаграда: {v_role_mention}\nРезультат: **{v_stat}**",
            inline=False
        )

        embed.add_field(
            name="💬 Победитель по сообщениям",
            value=f"Участник: {c_mention}\nНаграда: {c_role_mention}\nРезультат: **{c_stat}**",
            inline=False
        )

        if tie_details:
            embed.add_field(name="⚖️ Разрешение ситуации двух первых мест", value=tie_details, inline=False)

        embed.set_footer(text=f"Награды выданы • Роли действуют до конца следующего месяца")

        # 1. Отправляем официальное объявление с @everyone в канал объявлений победителей
        notify_channel = self.bot.get_channel(Config.REWARDS_NOTIFICATION_CHANNEL_ID)
        if isinstance(notify_channel, discord.TextChannel):
            try:
                await notify_channel.send(
                    content="@everyone",
                    embed=embed,
                    allowed_mentions=discord.AllowedMentions(everyone=True)
                )
                logger.info(f"🎉 Уведомление о победителях с @everyone отправлено в #{notify_channel.name} ({notify_channel.id})")
            except Exception as e:
                logger.error(f"Не удалось отправить уведомление о победителях в #{notify_channel.id}: {e}")

        # 2. Также отправляем в канал топов (если он отличается)
        if Config.TOP_CHANNEL_ID != Config.REWARDS_NOTIFICATION_CHANNEL_ID:
            top_channel = self.bot.get_channel(Config.TOP_CHANNEL_ID)
            if isinstance(top_channel, discord.TextChannel):
                try:
                    await top_channel.send(embed=embed)
                except Exception:
                    pass

        return True, f"Награды за `{target_month}` успешно распределены!", embed

    @tasks.loop(hours=1)
    async def auto_check_monthly_rewards(self):
        """Ежечасно проверяет окончание месяца и автоматически выдает роли победителям."""
        now = discord.utils.utcnow()
        is_first_day = (now.day == 1)
        next_day = now + timedelta(days=1)
        is_last_day_late = (next_day.day == 1 and now.hour >= 23 and now.minute >= 45)

        if not (is_first_day or is_last_day_late):
            return

        if is_first_day:
            target_month = (now.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
        else:
            target_month = now.strftime("%Y-%m")

        for guild in self.bot.guilds:
            if not tracker.is_month_awarded(guild.id, target_month):
                try:
                    await self.distribute_monthly_roles(guild, target_month=target_month)
                except Exception as e:
                    logger.exception(f"Ошибка при автоматической выдаче наград за {target_month}: {e}")

    @auto_check_monthly_rewards.before_loop
    async def before_auto_monthly(self):
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_ready(self):
        # Регистрируем персистентные кнопки для мгновенной обработки после перезапуска
        self.bot.add_view(VoiceTopView("week"))
        self.bot.add_view(MessagesTopView("week"))
        tracker.sync_message_counts(self.bot)
        _TOP_CARD_CACHE.clear()
        for guild in self.bot.guilds:
            asyncio.create_task(self.precache_all_periods(guild))

    @app_commands.command(
        name="resendtop",
        description="[Администратор] Удалить старые сообщения и заново отправить правила и топы в канал"
    )
    @app_commands.default_permissions(administrator=True)
    async def resendtop_slash(self, interaction: discord.Interaction):
        """Слэш-команда полного удаления старых сообщений бота и повторной отправки топов."""
        await interaction.response.defer(ephemeral=True)
        if not interaction.guild:
            await interaction.followup.send("❌ Команда доступна только на сервере.", ephemeral=True)
            return

        if not self._is_admin(interaction.user):
            await interaction.followup.send("❌ Команда доступна только администраторам сервера.", ephemeral=True)
            return

        ok, info = await self.update_guild_leaderboard(interaction.guild, recreate=True)
        channel = self.bot.get_channel(Config.TOP_CHANNEL_ID)
        ch_name = f"#{channel.name}" if channel else str(Config.TOP_CHANNEL_ID)
        if ok:
            await interaction.followup.send(
                f"✅ **Старые сообщения удалены, новые карточки топов отправлены в {ch_name}!**{info}",
                ephemeral=True
            )
        else:
            await interaction.followup.send(f"❌ Ошибка: {info}", ephemeral=True)

    @app_commands.command(
        name="updatetop",
        description="Обновить или пересоздать карточки топов в канале"
    )
    @app_commands.describe(
        recreate="Удалить старые сообщения и отправить заново? (True — пересоздать, False — обновить)"
    )
    @app_commands.default_permissions(administrator=True)
    async def updatetop_slash(self, interaction: discord.Interaction, recreate: bool = False):
        """Слэш-команда ручного обновления карточек топов (для администраторов)"""
        await interaction.response.defer(ephemeral=True)
        if not interaction.guild:
            await interaction.followup.send("❌ Команда доступна только на сервере.", ephemeral=True)
            return

        if not self._is_admin(interaction.user):
            await interaction.followup.send("❌ Команда доступна только администраторам сервера.", ephemeral=True)
            return

        ok, info = await self.update_guild_leaderboard(interaction.guild, recreate=recreate)
        channel = self.bot.get_channel(Config.TOP_CHANNEL_ID)
        ch_name = f"#{channel.name}" if channel else str(Config.TOP_CHANNEL_ID)
        if ok:
            action_text = "заново отправлены (старые удалены)" if recreate else "успешно обновлены"
            await interaction.followup.send(f"✅ Карточки топов {action_text} в канале {ch_name}!{info}", ephemeral=True)
        else:
            await interaction.followup.send(f"❌ {info}", ephemeral=True)

    @commands.command(name="resendtop", aliases=["recreatetop", "resend_top", "recreate_top", "переотправитьтоп"])
    async def resendtop_cmd(self, ctx: commands.Context):
        """[Администратор] Удалить старые сообщения и заново отправить карточки топов."""
        if not self._is_admin(ctx.author):
            return await ctx.send("❌ Команда доступна только администраторам сервера.", delete_after=10)

        status_msg = await ctx.send("🔄 Удаляю старые сообщения и отправляю новые карточки топов...")
        ok, info = await self.update_guild_leaderboard(ctx.guild, recreate=True)
        channel = self.bot.get_channel(Config.TOP_CHANNEL_ID)
        ch_name = f"#{channel.name}" if channel else str(Config.TOP_CHANNEL_ID)

        if ok:
            await status_msg.edit(
                content=f"✅ **Старые сообщения удалены, новые карточки топов отправлены в {ch_name}!**{info}"
            )
        else:
            await status_msg.edit(content=f"❌ Ошибка: {info}")

    @commands.command(name="updatetop", aliases=["обновитьтоп"])
    async def updatetop_cmd(self, ctx: commands.Context, recreate: bool = False):
        """[Администратор] Обновить карточки топов. Добавьте 'true' для пересоздания с удалением старых."""
        if not self._is_admin(ctx.author):
            return await ctx.send("❌ Команда доступна только администраторам сервера.", delete_after=10)

        status_msg = await ctx.send("🔄 Обновляю карточки топов...")
        ok, info = await self.update_guild_leaderboard(ctx.guild, recreate=recreate)
        channel = self.bot.get_channel(Config.TOP_CHANNEL_ID)
        ch_name = f"#{channel.name}" if channel else str(Config.TOP_CHANNEL_ID)

        if ok:
            action = "заново отправлены (старые удалены)" if recreate else "успешно обновлены"
            await status_msg.edit(content=f"✅ Карточки топов {action} в {ch_name}!{info}")
        else:
            await status_msg.edit(content=f"❌ Ошибка: {info}")

    @app_commands.command(
        name="reward_monthly",
        description="[Администратор] Вручить ежемесячные роли победителям топов (по голосу и чату)"
    )
    @app_commands.describe(
        month="Месяц в формате ГГГГ-ММ (например: 2026-11). Оставьте пустым для завершенного/текущего месяца"
    )
    @app_commands.default_permissions(administrator=True)
    async def reward_monthly_slash(self, interaction: discord.Interaction, month: Optional[str] = None):
        """Ручной запуск распределения ежемесячных ролей"""
        await interaction.response.defer(ephemeral=True)
        if not interaction.guild:
            await interaction.followup.send("❌ Команда доступна только на сервере.", ephemeral=True)
            return

        ok, msg, embed = await self.distribute_monthly_roles(interaction.guild, target_month=month)
        if ok and embed:
            await interaction.followup.send(f"✅ {msg}", embed=embed, ephemeral=True)
        else:
            await interaction.followup.send(f"⚠️ {msg}", ephemeral=True)

    def _build_button_stats_embed(self, guild: discord.Guild) -> discord.Embed:
        """Формирует Embed со статистикой нажатий на кнопки топов."""
        total_all, users = tracker.get_button_stats(guild.id, limit=20)
        embed = discord.Embed(
            title="📊 Статистика нажатий на кнопки топов",
            color=discord.Color.blurple(),
        )
        if not users:
            embed.description = "Пока никто не нажимал на кнопки."
            return embed

        lines = []
        for idx, (user_id, total_clicks, buttons, last_clicked) in enumerate(users, start=1):
            member = guild.get_member(user_id)
            name = member.mention if member else f"`{user_id}`"
            v_w = buttons.get("voice_week", 0)
            v_m = buttons.get("voice_month", 0)
            v_a = buttons.get("voice_all", 0)
            m_w = buttons.get("msgs_week", 0)
            m_m = buttons.get("msgs_month", 0)
            m_a = buttons.get("msgs_all", 0)
            ts = f"<t:{int(last_clicked)}:R>" if last_clicked else "—"
            lines.append(
                f"**{idx}.** {name} — **{total_clicks}** раз(а) (последний: {ts})\n"
                f"┗ 🎙️ Нед: `{v_w}` | Мес: `{v_m}` | Всё: `{v_a}` · 💬 Нед: `{m_w}` | Мес: `{m_m}` | Всё: `{m_a}`"
            )

        embed.description = "\n".join(lines)
        embed.set_footer(text=f"Всего нажатий: {total_all}")
        return embed

    @app_commands.command(
        name="buttonstats",
        description="Показать статистику нажатий на кнопки топов"
    )
    async def buttonstats_slash(self, interaction: discord.Interaction):
        """Слэш-команда статистики нажатий на кнопки (только для разрешённых ID)."""
        if interaction.user.id not in ALLOWED_BUTTON_STATS_IDS:
            await interaction.response.send_message("❌ У вас нет доступа к этой команде.", ephemeral=True)
            return
        if not interaction.guild:
            await interaction.response.send_message("❌ Команда доступна только на сервере.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        embed = await asyncio.to_thread(self._build_button_stats_embed, interaction.guild)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @commands.command(name="buttonstats", aliases=["btnstats", "кнопки"])
    async def buttonstats_cmd(self, ctx: commands.Context):
        """Префиксная команда статистики нажатий на кнопки (только для разрешённых ID)."""
        if ctx.author.id not in ALLOWED_BUTTON_STATS_IDS:
            return await ctx.send("❌ У вас нет доступа к этой команде.", delete_after=10)
        if not ctx.guild:
            return await ctx.send("❌ Команда доступна только на сервере.", delete_after=10)

        embed = await asyncio.to_thread(self._build_button_stats_embed, ctx.guild)
        await ctx.send(embed=embed)


async def setup(bot: commands.Bot):
    await bot.add_cog(LeaderboardsCog(bot))

