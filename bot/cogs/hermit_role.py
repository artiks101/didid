import asyncio
import logging
import sqlite3
import time
from datetime import datetime, timezone
from typing import Optional

import discord
from discord.ext import commands, tasks

from bot.cogs.user_profile import DB_FILE, is_afk_channel
from bot.config import Config
from bot.utils import LogColors, build_embed, format_role, format_user

logger = logging.getLogger("bot.cogs.hermit_role")

INACTIVITY_SECONDS = 7 * 24 * 60 * 60  # 7 дней (неделя)


class HermitRoleCog(commands.Cog):
    """Автоматическая выдача и снятие роли «Отшельник» при неактивности более 7 дней."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.db_path = str(DB_FILE)
        # (guild_id, user_id) -> unix timestamp последней активности
        self._last_active: dict[tuple[int, int], float] = {}
        self._backfilled_guilds: set[int] = set()
        self._init_db()
        self.check_inactive_members.start()

    def cog_unload(self):
        self.check_inactive_members.cancel()

    def _init_db(self):
        try:
            with sqlite3.connect(self.db_path, timeout=10.0) as conn:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA synchronous = NORMAL")
                conn.execute("PRAGMA busy_timeout = 5000")
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS member_last_activity (
                        user_id INTEGER,
                        guild_id INTEGER,
                        last_active_at REAL,
                        PRIMARY KEY (user_id, guild_id)
                    )
                """)
                conn.commit()

                cursor = conn.cursor()
                cursor.execute("SELECT guild_id, user_id, last_active_at FROM member_last_activity")
                for guild_id, user_id, ts in cursor.fetchall():
                    if ts is not None:
                        self._last_active[(int(guild_id), int(user_id))] = float(ts)
        except Exception as e:
            logger.exception(f"Ошибка инициализации таблицы member_last_activity: {e}")

    def _record_activity(self, user_id: int, guild_id: int, ts: Optional[float] = None):
        now = ts if ts is not None else time.time()
        key = (guild_id, user_id)
        prev = self._last_active.get(key)
        if prev is not None and prev >= now:
            return
        self._last_active[key] = now

        try:
            with sqlite3.connect(self.db_path, timeout=10.0) as conn:
                conn.execute("PRAGMA busy_timeout = 5000")
                conn.execute("""
                    INSERT INTO member_last_activity (user_id, guild_id, last_active_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(user_id, guild_id) DO UPDATE SET
                        last_active_at = MAX(last_active_at, excluded.last_active_at)
                """, (user_id, guild_id, now))
                conn.commit()
        except Exception as e:
            logger.warning(f"Не удалось сохранить время активности для {user_id}: {e}")

    def _backfill_guild_if_needed(self, guild: discord.Guild):
        """Первичное заполнение времени последней активности из существующей истории БД и даты входа."""
        if guild.id in self._backfilled_guilds:
            return
        self._backfilled_guilds.add(guild.id)

        known_from_db: dict[int, float] = {}
        try:
            with sqlite3.connect(self.db_path, timeout=10.0) as conn:
                conn.execute("PRAGMA busy_timeout = 5000")
                cursor = conn.cursor()

                # 1. Последний активный день из activity_daily (сообщения или войс)
                cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='activity_daily'")
                if cursor.fetchone():
                    cursor.execute("""
                        SELECT user_id, MAX(date)
                        FROM activity_daily
                        WHERE guild_id = ? AND (message_count > 0 OR voice_seconds > 0)
                        GROUP BY user_id
                    """, (guild.id,))
                    for uid, date_str in cursor.fetchall():
                        if not date_str:
                            continue
                        try:
                            dt = datetime.strptime(date_str, "%Y-%m-%d").replace(
                                hour=23, minute=59, second=59, tzinfo=timezone.utc
                            )
                            ts = dt.timestamp()
                            if ts > known_from_db.get(uid, 0.0):
                                known_from_db[uid] = ts
                        except ValueError:
                            pass

                # 2. Точные метки времени из таблицы messages (если есть)
                cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='messages'")
                if cursor.fetchone():
                    guild_channel_ids = {ch.id for ch in guild.channels}
                    guild_channel_ids.update(th.id for th in guild.threads)
                    cursor.execute("""
                        SELECT channel_id, author_id, MAX(created_at)
                        FROM messages
                        WHERE author_id IS NOT NULL AND created_at IS NOT NULL
                        GROUP BY channel_id, author_id
                    """)
                    for chan_id, uid, ts in cursor.fetchall():
                        if chan_id in guild_channel_ids and ts is not None:
                            ts_f = float(ts)
                            if ts_f > known_from_db.get(uid, 0.0):
                                known_from_db[uid] = ts_f
        except Exception as e:
            logger.warning(f"Ошибка подгрузки истории активности для '{guild.name}': {e}")

        now = time.time()
        to_upsert: list[tuple[int, int, float]] = []
        for member in guild.members:
            if member.bot:
                continue
            key = (guild.id, member.id)
            current = self._last_active.get(key)
            db_ts = known_from_db.get(member.id)

            if current is None:
                if db_ts is not None:
                    chosen = db_ts
                elif member.joined_at is not None:
                    chosen = member.joined_at.timestamp()
                else:
                    chosen = now
                self._last_active[key] = chosen
                to_upsert.append((member.id, guild.id, chosen))
            elif db_ts is not None and db_ts > current:
                self._last_active[key] = db_ts
                to_upsert.append((member.id, guild.id, db_ts))

        if to_upsert:
            try:
                with sqlite3.connect(self.db_path, timeout=10.0) as conn:
                    conn.execute("PRAGMA busy_timeout = 5000")
                    conn.executemany("""
                        INSERT INTO member_last_activity (user_id, guild_id, last_active_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(user_id, guild_id) DO UPDATE SET
                            last_active_at = MAX(last_active_at, excluded.last_active_at)
                    """, to_upsert)
                    conn.commit()
            except Exception as e:
                logger.warning(f"Ошибка сохранения первичной активности в БД: {e}")

    def _get_log_channel(self, guild: discord.Guild) -> Optional[discord.TextChannel]:
        if Config.GUILD_ID and guild.id != Config.GUILD_ID:
            return None
        channel = self.bot.get_channel(Config.LOG_CHANNEL_ID)
        if isinstance(channel, discord.TextChannel) and channel.guild.id == guild.id:
            return channel
        return None

    async def _send_role_log(
        self,
        member: discord.Member,
        role: discord.Role,
        granted: bool,
        reason: str,
    ):
        log_channel = self._get_log_channel(member.guild)
        if not log_channel:
            return

        if granted:
            title = "🏚️ Выдана роль «Отшельник»"
            color = LogColors.YELLOW
            footer_text = "Действие: HERMIT_ROLE_ADD"
        else:
            title = "🕊️ Снята роль «Отшельник»"
            color = LogColors.GREEN
            footer_text = "Действие: HERMIT_ROLE_REMOVE"

        embed = build_embed(
            title=title,
            color=color,
            actor=self.bot.user,
            fields=[
                ("Участник", format_user(member), True),
                ("Роль", format_role(role), True),
            ],
            footer_text=footer_text,
            reason=reason,
            guild=member.guild,
        )
        try:
            await log_channel.send(embed=embed)
        except (discord.Forbidden, discord.HTTPException) as e:
            logger.warning(f"Не удалось отправить лог о роли «{role.name}» в #{log_channel.name}: {e}")

    async def _remove_hermit_role_if_present(self, member: discord.Member, reason: str):
        role = member.guild.get_role(Config.HERMIT_ROLE_ID)
        if not role or role not in member.roles:
            return

        me = member.guild.me
        if not me or not me.guild_permissions.manage_roles or me.top_role <= role:
            logger.warning(
                f"Недостаточно прав для снятия роли «{role.name}» ({role.id}) на сервере '{member.guild.name}'"
            )
            return

        try:
            await member.remove_roles(role, reason=reason)
            logger.info(f"🕊️ Снята роль «{role.name}» с {member} ({member.id}): {reason}")
            await self._send_role_log(member, role, granted=False, reason=reason)
        except (discord.Forbidden, discord.HTTPException) as e:
            logger.warning(f"Не удалось снять роль «{role.name}» с {member.id}: {e}")

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.guild:
            return
        if Config.GUILD_ID and message.guild.id != Config.GUILD_ID:
            return

        self._record_activity(message.author.id, message.guild.id)
        if isinstance(message.author, discord.Member):
            await self._remove_hermit_role_if_present(
                message.author,
                "Активность в текстовом чате (снятие роли Отшельник)",
            )

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ):
        if member.bot or not member.guild:
            return
        if Config.GUILD_ID and member.guild.id != Config.GUILD_ID:
            return

        if after.channel is not None and before.channel != after.channel and not is_afk_channel(after.channel):
            self._record_activity(member.id, member.guild.id)
            await self._remove_hermit_role_if_present(
                member,
                "Вход в голосовой канал (снятие роли Отшельник)",
            )

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if member.bot or not member.guild:
            return
        if Config.GUILD_ID and member.guild.id != Config.GUILD_ID:
            return

        self._record_activity(member.id, member.guild.id)

    @tasks.loop(minutes=15)
    async def check_inactive_members(self):
        now = time.time()
        cutoff = now - INACTIVITY_SECONDS

        for guild in self.bot.guilds:
            if Config.GUILD_ID and guild.id != Config.GUILD_ID:
                continue

            role = guild.get_role(Config.HERMIT_ROLE_ID)
            if not role:
                continue

            me = guild.me
            if not me or not me.guild_permissions.manage_roles or me.top_role <= role:
                logger.warning(
                    f"Нет прав Manage Roles или роль «{role.name}» ({role.id}) выше роли бота на '{guild.name}'"
                )
                continue

            self._backfill_guild_if_needed(guild)

            for member in guild.members:
                if member.bot:
                    continue

                # Если участник прямо сейчас в обычном голосовом канале — он активен
                if member.voice and member.voice.channel and not is_afk_channel(member.voice.channel):
                    self._record_activity(member.id, guild.id, now)
                    if role in member.roles:
                        await self._remove_hermit_role_if_present(
                            member,
                            "Нахождение в голосовом канале (снятие роли Отшельник)",
                        )
                        await asyncio.sleep(0.25)
                    continue

                last_active = self._last_active.get((guild.id, member.id))
                if last_active is None:
                    last_active = member.joined_at.timestamp() if member.joined_at else now
                    self._record_activity(member.id, guild.id, last_active)

                if last_active <= cutoff:
                    if role not in member.roles:
                        grant_reason = "Неактивность в чате и голосовых каналах более 7 дней"
                        try:
                            await member.add_roles(role, reason=grant_reason)
                            logger.info(f"🏚️ Выдана роль «{role.name}» участнику {member} ({member.id})")
                            await self._send_role_log(member, role, granted=True, reason=grant_reason)
                        except (discord.Forbidden, discord.HTTPException) as e:
                            logger.warning(f"Не удалось выдать роль «{role.name}» участнику {member.id}: {e}")
                        await asyncio.sleep(0.25)
                elif role in member.roles:
                    await self._remove_hermit_role_if_present(
                        member,
                        "Обнаружена активность за последние 7 дней (снятие роли Отшельник)",
                    )
                    await asyncio.sleep(0.25)

    @check_inactive_members.before_loop
    async def before_check_inactive_members(self):
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot):
    await bot.add_cog(HermitRoleCog(bot))
