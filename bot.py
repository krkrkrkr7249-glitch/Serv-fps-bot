import asyncio
import csv
import gc
import io
import logging
import os
import secrets
import tempfile
import time
from collections import deque
from datetime import date, datetime, timedelta, timezone
from typing import Optional

import asyncpg
import fal_client
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramForbiddenError
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    ChatMemberUpdated,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    URLInputFile,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("serv-fps-bot")

# ====== الإعدادات الأساسية ======
BOT_TOKEN = (
    os.getenv("BOT_TOKEN")
    or os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("TOKEN")
)
DATABASE_URL = os.getenv("DATABASE_URL")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
FAL_MODEL = os.getenv("FAL_MODEL", "fal-ai/topaz/upscale/video")
SUPPORT_USER = os.getenv("SUPPORT_USER", "@serv_store")
FORCE_CHANNEL = os.getenv("FORCE_CHANNEL", "@Serv_plus1").strip()
PURESMOOTHY_URL = "https://puresmoothy.netlify.app"
BANK_INFO = os.getenv(
    "BANK_INFO",
    "• <b>تحويل بنكي (من أي بنك) — الآيبان:</b>\n"
    "<code>SA8480202873747222121010</code>\n"
    "• <b>يورباي (Urpay) — رقم الجوال:</b>\n"
    "<code>0552999091</code>",
)

# ====== إعدادات الباقة والحماية ======
FREE_TRIAL_CREDITS = 1
MAX_DURATION = 30
SHORT_VIDEO_LIMIT = 15
MAX_FILE_SIZE_MB = 20
COST_60_FPS = 1
COST_UPSCALE_ONLY = 1
COST_CLARITY_ONLY = 1
TIKTOK_REWARD_CREDITS = 5
REFERRALS_NEEDED = 3
DAILY_POINTS_GOAL = 5
MAX_CONCURRENT_JOBS = 2
CLARITY_STRENGTH = 0.35
PENDING_TTL_SECONDS = 600

if not BOT_TOKEN:
    raise RuntimeError("Missing BOT_TOKEN environment variable.")
if not DATABASE_URL:
    raise RuntimeError("Missing DATABASE_URL environment variable.")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
router = Router()
dp.include_router(router)

db_pool: Optional[asyncpg.Pool] = None
bot_username: str = ""
pending_videos: dict[str, dict] = {}
active_jobs: set[int] = set()
job_semaphore = asyncio.Semaphore(MAX_CONCURRENT_JOBS)

user_last_msg: dict[int, float] = {}
failed_code_attempts: dict[int, list[float]] = {}
recent_errors: deque[str] = deque(maxlen=15)
consecutive_fal_errors: int = 0
maintenance_mode: bool = False


class BotStates(StatesGroup):
    waiting_code = State()
    waiting_broadcast = State()
    waiting_tiktok_proof = State()


# ====== أدوات مساعدة وسجل الأخطاء ======
def is_admin(user_id: int) -> bool:
    return ADMIN_ID != 0 and user_id == ADMIN_ID


def record_error(err_text: str):
    stamp = datetime.now(timezone.utc).strftime("%m-%d %H:%M")
    recent_errors.append(f"[{stamp}] {err_text[:250]}")


async def notify_admin(text: str):
    if not ADMIN_ID:
        return
    try:
        await bot.send_message(ADMIN_ID, text, parse_mode="HTML")
    except Exception as e:
        logger.warning("Failed to notify admin: %s", e)


def check_rate_limit(user_id: int, seconds: float = 2.0) -> bool:
    if is_admin(user_id):
        return True
    now = time.monotonic()
    last = user_last_msg.get(user_id, 0)
    if now - last < seconds:
        return False
    user_last_msg[user_id] = now
    return True


async def check_force_join(user_id: int) -> bool:
    if not FORCE_CHANNEL or is_admin(user_id):
        return True
    try:
        member = await bot.get_chat_member(FORCE_CHANNEL, user_id)
        return member.status in ("member", "administrator", "creator")
    except Exception:
        return True


def force_join_kb() -> InlineKeyboardMarkup:
    ch = FORCE_CHANNEL.lstrip("@")
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📢 اشترك في القناة أولاً", url=f"https://t.me/{ch}")],
            [InlineKeyboardButton(text="✅ تحقّق من الاشتراك", callback_data="check_sub")],
        ]
    )


def cleanup_pending_videos():
    now = time.monotonic()
    expired = [
        k for k, v in pending_videos.items()
        if now - v.get("created_at", now) > PENDING_TTL_SECONDS
    ]
    for k in expired:
        pending_videos.pop(k, None)


def build_video_options_kb(token: str, multiplier: int) -> InlineKeyboardMarkup:
    c60 = COST_60_FPS * multiplier
    c_up = COST_UPSCALE_ONLY * multiplier
    c_clear = COST_CLARITY_ONLY * multiplier
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"🚀 60 FPS ({c60} تحسين)", callback_data=f"proc:fps60:{token}")],
            [InlineKeyboardButton(text=f"🔍 رفع الجودة 2x فقط ({c_up} تحسين)", callback_data=f"proc:up2x:{token}")],
            [InlineKeyboardButton(text=f"✨ توضيح وتفاصيل DLSS Style ({c_clear} تحسين)", callback_data=f"proc:clarity:{token}")],
            [InlineKeyboardButton(text="❌ إلغاء", callback_data=f"cancel:{token}")],
        ]
    )


async def enhance_clarity_tiktok(video_bytes: bytes, strength: float = CLARITY_STRENGTH) -> bytes:
    """توضيح التفاصيل وإبراز الحواف وتوازن الألوان عبر FFmpeg مع رجوع آمن عند أي تعثر."""
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            in_path = os.path.join(tmpdir, "in.mp4")
            out_path = os.path.join(tmpdir, "clear_out.mp4")

            with open(in_path, "wb") as f:
                f.write(video_bytes)

            vf_chain = f"cas={strength},eq=contrast=1.06:saturation=1.08:brightness=0.01"
            cmd = [
                "ffmpeg",
                "-y",
                "-i",
                in_path,
                "-vf",
                vf_chain,
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "19",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                "-c:a",
                "copy",
                out_path,
            ]

            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await proc.communicate()

            if proc.returncode != 0 or not os.path.exists(out_path):
                logger.warning("Clarity FFmpeg fallback: %s", stderr.decode(errors="ignore")[-250:])
                return video_bytes

            with open(out_path, "rb") as f:
                out_bytes = f.read()

            return out_bytes if out_bytes else video_bytes
    except Exception as e:
        logger.warning("Clarity exception fallback: %s", e)
        return video_bytes


# ====== قاعدة البيانات وترقيتها التلقائية ======
async def init_db():
    global db_pool, maintenance_mode
    db_pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5)
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                credits INT NOT NULL DEFAULT 1,
                is_paid BOOLEAN NOT NULL DEFAULT FALSE,
                total_processed INT NOT NULL DEFAULT 0,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            ALTER TABLE users ADD COLUMN IF NOT EXISTS referred_by BIGINT;
            ALTER TABLE users ADD COLUMN IF NOT EXISTS referrals_count INT NOT NULL DEFAULT 0;
            ALTER TABLE users ADD COLUMN IF NOT EXISTS daily_points INT NOT NULL DEFAULT 0;
            ALTER TABLE users ADD COLUMN IF NOT EXISTS last_checkin DATE;
            ALTER TABLE users ADD COLUMN IF NOT EXISTS is_banned BOOLEAN NOT NULL DEFAULT FALSE;
            ALTER TABLE users ADD COLUMN IF NOT EXISTS bot_blocked BOOLEAN NOT NULL DEFAULT FALSE;
            ALTER TABLE users ADD COLUMN IF NOT EXISTS last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW();

            CREATE TABLE IF NOT EXISTS codes (
                code TEXT PRIMARY KEY,
                credits INT NOT NULL,
                used_by BIGINT,
                used_at TIMESTAMPTZ,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            ALTER TABLE codes ADD COLUMN IF NOT EXISTS max_uses INT NOT NULL DEFAULT 1;
            ALTER TABLE codes ADD COLUMN IF NOT EXISTS current_uses INT NOT NULL DEFAULT 0;
            ALTER TABLE codes ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ;

            CREATE TABLE IF NOT EXISTS code_redemptions (
                code TEXT NOT NULL,
                user_id BIGINT NOT NULL,
                redeemed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (code, user_id)
            );

            CREATE TABLE IF NOT EXISTS history (
                id SERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                mode TEXT NOT NULL,
                output_url TEXT NOT NULL,
                rating SMALLINT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        m = await conn.fetchval("SELECT value FROM settings WHERE key = 'maintenance'")
        maintenance_mode = m == "1"
    logger.info("Database V3 initialized successfully.")


async def get_or_create_user(
    user_id: int,
    referrer_id: Optional[int] = None,
    username: Optional[str] = None,
) -> tuple[asyncpg.Record, bool]:
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM users WHERE user_id = $1", user_id)
        if row:
            await conn.execute(
                "UPDATE users SET last_seen = NOW(), bot_blocked = FALSE WHERE user_id = $1",
                user_id,
            )
            return row, False

        valid_ref = referrer_id if (referrer_id and referrer_id != user_id) else None
        new_row = await conn.fetchrow(
            """
            INSERT INTO users (user_id, credits, is_paid, referred_by)
            VALUES ($1, $2, FALSE, $3)
            RETURNING *
            """,
            user_id,
            FREE_TRIAL_CREDITS,
            valid_ref,
        )

        if valid_ref:
            ref_row = await conn.fetchrow(
                """
                UPDATE users
                SET referrals_count = referrals_count + 1
                WHERE user_id = $1
                RETURNING referrals_count, credits
                """,
                valid_ref,
            )
            if ref_row and ref_row["referrals_count"] % REFERRALS_NEEDED == 0:
                await conn.execute(
                    "UPDATE users SET credits = credits + 1 WHERE user_id = $1",
                    valid_ref,
                )
                try:
                    await bot.send_message(
                        valid_ref,
                        f"🎉 مبروك! أكملت دعوة {REFERRALS_NEEDED} أصدقاء وحصلت على <b>+1 تحسين مجاني</b>!",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
        return new_row, True


async def deduct_credits(user_id: int, amount: int) -> bool:
    async with db_pool.acquire() as conn:
        res = await conn.fetchrow(
            """
            UPDATE users
            SET credits = credits - $2
            WHERE user_id = $1 AND credits >= $2
            RETURNING credits
            """,
            user_id,
            amount,
        )
        return res is not None


async def refund_credits(user_id: int, amount: int):
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE users SET credits = credits + $2 WHERE user_id = $1",
            user_id,
            amount,
        )


async def increment_processed(user_id: int):
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE users SET total_processed = total_processed + 1 WHERE user_id = $1",
            user_id,
        )


# ====== إشعارات دخول وحظر البوت ======
@router.my_chat_member()
async def on_my_chat_member(event: ChatMemberUpdated):
    if event.chat.type != "private":
        return
    uid = event.from_user.id
    uname = f"@{event.from_user.username}" if event.from_user.username else "بدون يوزر"
    new_status = event.new_chat_member.status

    async with db_pool.acquire() as conn:
        exists = await conn.fetchval("SELECT 1 FROM users WHERE user_id = $1", uid)
        if not exists:
            return

        if new_status in ("kicked", "left"):
            await conn.execute("UPDATE users SET bot_blocked = TRUE WHERE user_id = $1", uid)
            await notify_admin(
                f"🚫 <b>مستخدم حظر/غادر البوت:</b>\n"
                f"• الاسم/اليوزر: {uname}\n"
                f"• الآيدي: <code>{uid}</code>"
            )
        elif new_status == "member":
            await conn.execute("UPDATE users SET bot_blocked = FALSE WHERE user_id = $1", uid)
            await notify_admin(
                f"🔓 <b>مستخدم أعاد تفعيل البوت:</b>\n"
                f"• الاسم/اليوزر: {uname}\n"
                f"• الآيدي: <code>{uid}</code>"
            )


@router.error()
async def on_error(event: ErrorEvent):
    err_msg = str(event.exception)
    record_error(err_msg)
    if isinstance(event.exception, TelegramForbiddenError):
        uid = None
        if event.update.message and event.update.message.from_user:
            uid = event.update.message.from_user.id
        elif event.update.callback_query and event.update.callback_query.from_user:
            uid = event.update.callback_query.from_user.id
        if uid and db_pool:
            async with db_pool.acquire() as conn:
                await conn.execute("UPDATE users SET bot_blocked = TRUE WHERE user_id = $1", uid)
            await notify_admin(f"🚫 <b>تم رصد حظر البوت</b> من المستخدم <code>{uid}</code>.")
        return True
    logger.exception("Unhandled error: %s", event.exception)
    return True


# ====== القوائم والأزرار المرتبة ======
def main_menu_kb(user_id: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="💎 باقات سيرف (SERV)", callback_data="menu_sub")],
        [
            InlineKeyboardButton(text="🎬 مقطع تيك توك (+5)", callback_data="menu_tiktok_reward"),
            InlineKeyboardButton(text="🔑 تفعيل كود", callback_data="menu_redeem"),
        ],
        [
            InlineKeyboardButton(text="📊 رصيدي وحسابي", callback_data="menu_balance"),
            InlineKeyboardButton(text="🎁 دعوة أصدقاء", callback_data="menu_ref"),
        ],
        [
            InlineKeyboardButton(text="📅 مكافأة يومية", callback_data="menu_daily"),
            InlineKeyboardButton(text="🗂️ سجل مقاطعي", callback_data="menu_history"),
        ],
        [InlineKeyboardButton(text="📱 شرح الحفظ (آيفون/أندرويد)", callback_data="menu_help")],
    ]
    if is_admin(user_id):
        rows.append([InlineKeyboardButton(text="🛠️ لوحة تحكم الأدمن", callback_data="admin_panel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ====== أوامر المستخدم ======
@router.message(Command("start"))
async def cmd_start(message: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    uname = f"@{message.from_user.username}" if message.from_user.username else "بدون يوزر"

    referrer_id = None
    if command.args and command.args.startswith("ref_"):
        raw_ref = command.args.replace("ref_", "", 1)
        if raw_ref.isdigit():
            referrer_id = int(raw_ref)

    user, is_new = await get_or_create_user(user_id, referrer_id, message.from_user.username)
    if user["is_banned"]:
        await message.answer("⛔ حسابك محظور من استخدام البوت.")
        return

    if is_new:
        ref_txt = f"\n• عبر إحالة: <code>{referrer_id}</code>" if referrer_id else ""
        await notify_admin(
            f"🆕 <b>دخول مستخدم جديد للبوت:</b>\n"
            f"• اليوزر: {uname}\n"
            f"• الآيدي: <code>{user_id}</code>{ref_txt}"
        )
    else:
        await notify_admin(f"👋 <b>دخول مستخدم:</b> {uname} | <code>{user_id}</code>")

    if not await check_force_join(user_id):
        await message.answer(
            "📢 <b>يرجى الاشتراك في قناتنا أولاً لاستخدام البوت والتجربة المجانية:</b>",
            parse_mode="HTML",
            reply_markup=force_join_kb(),
        )
        return

    trial_note = (
        "🎁 <b>تجربة مجانية متاحة:</b> 1 تحسين لرفع الفريمات إلى 60 FPS (لمقطع حتى 15 ثانية).\n"
        f"🎬 أو احصل على <b>+{TIKTOK_REWARD_CREDITS} تحسينات</b> بنشر مقطع تيك توك عن البوت.\n\n"
        if not user["is_paid"] and user["credits"] > 0
        else ""
    )

    text = (
        "✨ <b>متجر سيرف (SERV) — رفع الفريمات والجودة (Topaz AI)</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{trial_note}"
        "🎬 أرسل أي مقطع فيديو (أو كملف <b>Document</b> بدون ضغط) واختر:\n"
        "• <b>60 FPS</b> لحركة ناعمة\n"
        "• <b>رفع الجودة 2x فقط</b> لتصفية التفاصيل\n"
        "• <b>توضيح وتفاصيل DLSS Style</b> لإبراز الحواف والإضاءة\n\n"
        f"💳 <b>رصيدك الحالي:</b> <b>{user['credits']} تحسين</b>\n"
        f"⏱️ <b>أقصى مدة:</b> <b>{MAX_DURATION} ثانية</b>\n"
        f"🆔 <b>رقم حسابك:</b> <code>{user_id}</code>"
    )
    await message.answer(text, parse_mode="HTML", reply_markup=main_menu_kb(user_id))


@router.callback_query(F.data == "check_sub")
async def cb_check_sub(callback: CallbackQuery):
    if await check_force_join(callback.from_user.id):
        await callback.message.edit_text("✅ تم التحقق من اشتراكك! أرسل /start الآن للبدء.")
    else:
        await callback.answer("لم تشترك في القناة بعد!", show_alert=True)


@router.callback_query(F.data == "menu_tiktok_reward")
async def cb_tiktok_reward(callback: CallbackQuery, state: FSMContext):
    support_handle = SUPPORT_USER.lstrip("@")
    await state.set_state(BotStates.waiting_tiktok_proof)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📩 التواصل مع الدعم", url=f"https://t.me/{support_handle}")],
        ]
    )
    await callback.message.answer(
        f"🎬 <b>مكافأة مقطع تيك توك (+{TIKTOK_REWARD_CREDITS} تحسينات)</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"1️⃣ انشر مقطعاً على <b>تيك توك</b> يوضّح تجربة البوت أو النتيجة واذكر فيه <b>سيرف (SERV)</b>.\n"
        "2️⃣ أرسل <b>رابط المقطع المنشور</b> هنا الآن ليتم إرساله للإدارة واعتماد رصيدك بعد التحقق.\n\n"
        "💡 <i>أرسل الرابط مباشرة في رسالة، أو أرسل /start للإلغاء.</i>",
        parse_mode="HTML",
        reply_markup=kb,
    )
    await callback.answer()


@router.message(BotStates.waiting_tiktok_proof)
async def handle_tiktok_proof(message: Message, state: FSMContext):
    await state.clear()
    proof_text = (message.text or message.caption or "").strip()
    if not proof_text:
        await message.answer("⚠️ أرسل رابط مقطع تيك توك نصياً لرفعه للإدارة.")
        return

    uid = message.from_user.id
    uname = f"@{message.from_user.username}" if message.from_user.username else "بدون يوزر"
    await notify_admin(
        f"🎬 <b>طلب مكافأة مقطع تيك توك (+{TIKTOK_REWARD_CREDITS}):</b>\n"
        f"• المستخدم: {uname} | <code>{uid}</code>\n"
        f"• الرابط/التفاصيل: <code>{proof_text[:500]}</code>\n\n"
        f"⚡ للاعتماد السريع: <code>/add {uid} {TIKTOK_REWARD_CREDITS}</code>"
    )
    await message.answer(
        "✅ <b>تم إرسال رابط مقطعك للإدارة للمراجعة!</b>\n"
        f"بعد التحقق من نشر المقطع سيتم إضافة <b>+{TIKTOK_REWARD_CREDITS} تحسينات</b> لحسابك.",
        parse_mode="HTML",
        reply_markup=main_menu_kb(uid),
    )


@router.callback_query(F.data == "menu_balance")
async def cb_balance(callback: CallbackQuery):
    user, _ = await get_or_create_user(callback.from_user.id)
    plan = "مفعّل ⭐" if user["is_paid"] else "تجربة مجانية"
    low_alert = "\n⚠️ <b>تنبيه:</b> تبقى لك تحسين واحد فقط، جهّز رصيدك من زر الباقات." if user["credits"] == 1 else ""
    await callback.message.answer(
        f"📊 <b>بطاقة حسابك في سيرف (SERV)</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"• الحالة: <b>{plan}</b>\n"
        f"• الرصيد المتبقي: <b>{user['credits']} تحسين</b>\n"
        f"• المقاطع المعالجة: <b>{user['total_processed']}</b>\n"
        f"• الدعوات: <b>{user['referrals_count']}</b> | الحضور اليومي: <b>{user['daily_points']}/{DAILY_POINTS_GOAL}</b>\n"
        f"• الآيدي: <code>{callback.from_user.id}</code>{low_alert}\n\n"
        f"🎁 لإهداء رصيد لصديق: <code>/gift آيدي_صديقك العدد</code>",
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data == "menu_sub")
async def cb_subscribe(callback: CallbackQuery):
    support_handle = SUPPORT_USER.lstrip("@")
    uid = callback.from_user.id
    text = (
        "💎 <b>باقات متجر سيرف (SERV) — تحويل بنكي فقط</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "• <b>3$</b>  ⬅️  <b>3 تحسينات</b> (~1.00$ / تحسين)\n"
        "• <b>5$</b>  ⬅️  <b>6 تحسينات</b> (~0.83$ / تحسين)\n"
        "• <b>10$</b> ⬅️  <b>13 تحسين</b> (~0.77$ / تحسين)\n"
        "• <b>20$</b> ⬅️  <b>28 تحسين</b> 🔥 (~0.71$ / تحسين — الأوفر)\n\n"
        "⚡ <b>تكلفة التحسين حسب مدة المقطع:</b>\n"
        "• حتى 15 ثانية: <b>60 FPS</b> (1) | <b>رفع الجودة 2x فقط</b> (1) | <b>توضيح وتفاصيل</b> (1)\n"
        "• من 16 إلى 30 ثانية: ضعف التكلفة تلقائياً\n\n"
        f"🏦 <b>بيانات التحويل (اضغط للنسخ):</b>\n{BANK_INFO}\n\n"
        "📋 <b>رسالة جاهزة للنسخ مع الإيصال:</b>\n"
        f"<code>طلب باقة تحسينات | الآيدي: {uid}</code>\n\n"
        f"📩 أرسل الإيصال مع الرسالة أعلاه إلى: @{support_handle}"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📩 إرسال إيصال التحويل للدعم", url=f"https://t.me/{support_handle}")]
        ]
    )
    await callback.message.answer(text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data == "menu_ref")
async def cb_referral(callback: CallbackQuery):
    user, _ = await get_or_create_user(callback.from_user.id)
    link = f"https://t.me/{bot_username}?start=ref_{callback.from_user.id}"
    await callback.message.answer(
        f"🎁 <b>برنامج دعوة الأصدقاء</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"كل <b>{REFERRALS_NEEDED} أصدقاء</b> يدخلون عبر رابطك تحصل تلقائياً على <b>+1 تحسين مجاني</b>.\n\n"
        f"• دعواتك الحالية: <b>{user['referrals_count']}</b>\n"
        f"• رابط الدعوة الخاص بك:\n<code>{link}</code>",
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data == "menu_daily")
async def cb_daily(callback: CallbackQuery):
    user_id = callback.from_user.id
    user, _ = await get_or_create_user(user_id)
    today = date.today()
    if user["last_checkin"] == today:
        await callback.answer("استلمت مكافأتك اليومية بالفعل! تعال بكرة.", show_alert=True)
        return

    new_points = user["daily_points"] + 1
    earned_credit = False
    if new_points >= DAILY_POINTS_GOAL:
        new_points = 0
        earned_credit = True

    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE users
            SET daily_points = $2,
                last_checkin = $3,
                credits = credits + $4
            WHERE user_id = $1
            """,
            user_id,
            new_points,
            today,
            1 if earned_credit else 0,
        )

    if earned_credit:
        await callback.message.answer("🎉 أكملت 5 أيام حضور يومي وحصلت على <b>+1 تحسين مجاني</b>!", parse_mode="HTML")
    else:
        await callback.message.answer(
            f"📅 تم تسجيل حضورك اليومي! نقاطك الآن: <b>{new_points}/{DAILY_POINTS_GOAL}</b>\n"
            f"اجمع {DAILY_POINTS_GOAL} نقاط لتحصل على 1 تحسين مجاني.",
            parse_mode="HTML",
        )
    await callback.answer()


@router.callback_query(F.data == "menu_history")
async def cb_history(callback: CallbackQuery):
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT mode, output_url, created_at FROM history WHERE user_id = $1 ORDER BY id DESC LIMIT 5",
            callback.from_user.id,
        )
    if not rows:
        await callback.answer("لا يوجد لديك مقاطع معالجة بعد.", show_alert=True)
        return

    lines = ["🗂️ <b>آخر 5 مقاطع معالجة لك:</b>\n"]
    for i, r in enumerate(rows, 1):
        dt = r["created_at"].strftime("%m-%d %H:%M")
        lines.append(f"{i}. <b>{r['mode']}</b> ({dt}) — <a href=\"{r['output_url']}\">رابط التحميل</a>")
    lines.append("\n⚠️ <i>روابط السيرفر مؤقتة، يُفضّل حفظ مقاطعك فور استلامها.</i>")
    await callback.message.answer("\n".join(lines), parse_mode="HTML", disable_web_page_preview=True)
    await callback.answer()


@router.callback_query(F.data == "menu_help")
async def cb_help(callback: CallbackQuery):
    await callback.message.answer(
        "📱 <b>شرح حفظ المقاطع الكبيرة (آيفون / أندرويد)</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "🍎 <b>الآيفون:</b>\n"
        "1. اضغط <b>تحميل الفيديو</b> ثم زر <b>المشاركة (Share)</b> ← <b>حفظ في الملفات</b>.\n"
        "2. افتح تطبيق <b>الملفات</b> ← اضغط المقطع ← <b>حفظ الفيديو</b> للاستوديو.\n\n"
        "🤖 <b>الأندرويد:</b>\n"
        "1. اضغط <b>تحميل الفيديو</b> لينزل في مجلد <b>Downloads</b>.\n"
        "2. افتحه من معرض الصور أو تطبيق الملفات.\n\n"
        "💡 أرسل الفيديو كـ <b>ملف (Document)</b> للحفاظ على جودته الأصلية قبل المعالجة.",
        parse_mode="HTML",
    )
    await callback.answer()


@router.message(Command("gift"))
async def cmd_gift(message: Message, command: CommandObject):
    user_id = message.from_user.id
    if not command.args or len(command.args.split()) < 2:
        await message.answer("🎁 الاستخدام: <code>/gift آيدي_صديقك العدد</code>", parse_mode="HTML")
        return

    parts = command.args.split()
    try:
        target_id = int(parts[0])
        amount = int(parts[1])
    except ValueError:
        await message.answer("❌ تأكد من كتابة أرقام صحيحة.")
        return

    if amount <= 0 or target_id == user_id:
        await message.answer("❌ قيمة أو آيدي غير صالح.")
        return

    user, _ = await get_or_create_user(user_id)
    if not user["is_paid"]:
        await message.answer("⚠️ إهداء الرصيد متاح للحسابات المفعّلة فقط.")
        return

    if not await deduct_credits(user_id, amount):
        await message.answer("❌ رصيدك غير كافٍ.")
        return

    await get_or_create_user(target_id)
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE users SET credits = credits + $2, is_paid = TRUE WHERE user_id = $1",
            target_id,
            amount,
        )

    await message.answer(f"✅ تم إهداء <b>{amount} تحسين</b> إلى <code>{target_id}</code> بنجاح!", parse_mode="HTML")
    try:
        await bot.send_message(
            target_id,
            f"🎁 وصلك إهداء <b>+{amount} تحسين</b> من المستخدم <code>{user_id}</code>!",
            parse_mode="HTML",
        )
    except Exception:
        pass


# ====== تفعيل الأكواد مع حماية من التخمين ======
@router.callback_query(F.data == "menu_redeem")
async def cb_redeem_prompt(callback: CallbackQuery, state: FSMContext):
    await state.set_state(BotStates.waiting_code)
    await callback.message.answer("🔑 أرسل كود التفعيل الآن (مثال: <code>SERV-XXXX-XXXX</code>):", parse_mode="HTML")
    await callback.answer()


async def process_redeem(message: Message, raw_code: str):
    user_id = message.from_user.id
    now = time.monotonic()
    attempts = [t for t in failed_code_attempts.get(user_id, []) if now - t < 900]
    if len(attempts) >= 5:
        await message.answer("⏳ تجاوزت عدد المحاولات الخاطئة، حاول بعد 15 دقيقة.")
        return

    code = raw_code.strip().upper()
    await get_or_create_user(user_id)

    async with db_pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow("SELECT * FROM codes WHERE code = $1 FOR UPDATE", code)
            if not row:
                attempts.append(now)
                failed_code_attempts[user_id] = attempts
                await message.answer("❌ الكود غير صحيح، تأكد منه وحاول مرة ثانية.")
                return

            now_utc = datetime.now(timezone.utc)
            if row["expires_at"] and row["expires_at"] < now_utc:
                await message.answer("⚠️ انتهت صلاحية هذا الكود.")
                return

            if row["current_uses"] >= row["max_uses"] or (row["max_uses"] == 1 and row["used_by"] is not None):
                await message.answer("⚠️ هذا الكود وصل للحد الأقصى للاستخدام.")
                return

            already = await conn.fetchval(
                "SELECT 1 FROM code_redemptions WHERE code = $1 AND user_id = $2",
                code,
                user_id,
            )
            if already:
                await message.answer("⚠️ لقد استخدمت هذا الكود مسبقاً.")
                return

            credits = row["credits"]
            await conn.execute(
                "INSERT INTO code_redemptions (code, user_id) VALUES ($1, $2)",
                code,
                user_id,
            )
            await conn.execute(
                "UPDATE codes SET current_uses = current_uses + 1, used_by = $1, used_at = NOW() WHERE code = $2",
                user_id,
                code,
            )
            new_row = await conn.fetchrow(
                """
                UPDATE users
                SET credits = credits + $2, is_paid = TRUE
                WHERE user_id = $1
                RETURNING credits
                """,
                user_id,
                credits,
            )

    failed_code_attempts.pop(user_id, None)
    exp_note = ""
    if row["expires_at"]:
        rem_hours = max(1, int((row["expires_at"] - now_utc).total_seconds() // 3600))
        exp_note = f"\n⏳ صلاحية الكوبون متبقية: <b>~{rem_hours} ساعة</b>"

    await message.answer(
        f"✅ <b>تم تفعيل الكود بنجاح!</b>\n"
        f"• تمت إضافة: <b>+{credits} تحسين</b>\n"
        f"• رصيدك الحالي: <b>{new_row['credits']} تحسين</b>{exp_note}\n\n"
        "أرسل أول مقطع لك الآن 🚀",
        parse_mode="HTML",
    )
    await notify_admin(f"🎟️ تفعيل كود <code>{code}</code> (+{credits}) بواسطة <code>{user_id}</code>")


@router.message(Command("redeem"))
async def cmd_redeem(message: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    if not command.args:
        await state.set_state(BotStates.waiting_code)
        await message.answer("🔑 أرسل كود التفعيل الآن:")
        return
    await process_redeem(message, command.args)


@router.message(BotStates.waiting_code)
async def handle_redeem_state(message: Message, state: FSMContext):
    await state.clear()
    if message.text:
        await process_redeem(message, message.text)


# ====== لوحة تحكم الأدمن والأوامر الإدارية ======
def admin_panel_kb() -> InlineKeyboardMarkup:
    m_text = "🟢 إيقاف وضع الصيانة" if maintenance_mode else "🔴 تفعيل وضع الصيانة"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📈 الإحصائيات", callback_data="adm_stats"),
                InlineKeyboardButton(text="🗓️ تقرير أسبوعي", callback_data="adm_weekly"),
            ],
            [
                InlineKeyboardButton(text="💾 نسخة احتياطية الآن", callback_data="adm_backup"),
                InlineKeyboardButton(text="🪵 سجل الأخطاء", callback_data="adm_errors"),
            ],
            [
                InlineKeyboardButton(text="📢 إذاعة للجميع", callback_data="adm_broadcast"),
                InlineKeyboardButton(text=m_text, callback_data="adm_maint"),
            ],
            [InlineKeyboardButton(text="📋 قائمة أوامر الأدمن", callback_data="adm_cmds")],
        ]
    )


@router.message(Command("admin"))
async def cmd_admin(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer("🛠️ <b>لوحة تحكم الأدمن:</b>", parse_mode="HTML", reply_markup=admin_panel_kb())


@router.callback_query(F.data == "admin_panel")
async def cb_admin_panel(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    await callback.message.answer("🛠️ <b>لوحة تحكم الأدمن:</b>", parse_mode="HTML", reply_markup=admin_panel_kb())
    await callback.answer()


@router.callback_query(F.data == "adm_weekly")
async def cb_admin_weekly(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    async with db_pool.acquire() as conn:
        new_users_7d = await conn.fetchval(
            "SELECT COUNT(*) FROM users WHERE created_at >= NOW() - INTERVAL '7 days'"
        )
        new_paid_7d = await conn.fetchval(
            "SELECT COUNT(*) FROM users WHERE is_paid = TRUE AND created_at >= NOW() - INTERVAL '7 days'"
        )
        vids_7d = await conn.fetchval(
            "SELECT COUNT(*) FROM history WHERE created_at >= NOW() - INTERVAL '7 days'"
        )
        likes_7d = await conn.fetchval(
            "SELECT COUNT(*) FROM history WHERE rating = 1 AND created_at >= NOW() - INTERVAL '7 days'"
        )
        dislikes_7d = await conn.fetchval(
            "SELECT COUNT(*) FROM history WHERE rating = -1 AND created_at >= NOW() - INTERVAL '7 days'"
        )
        blocked_cnt = await conn.fetchval(
            "SELECT COUNT(*) FROM users WHERE bot_blocked = TRUE"
        )

    await callback.message.answer(
        f"🗓️ <b>تقرير آخر 7 أيام:</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"• مستخدمون جدد: <b>{new_users_7d}</b>\n"
        f"• حسابات مفعّلة: <b>{new_paid_7d}</b>\n"
        f"• مقاطع معالجة: <b>{vids_7d}</b>\n"
        f"• التقييمات: 👍 <b>{likes_7d}</b> | 👎 <b>{dislikes_7d}</b>\n"
        f"• حظروا البوت حالياً: <b>{blocked_cnt}</b>",
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data == "adm_errors")
async def cb_admin_errors(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    if not recent_errors:
        await callback.message.answer("✅ لا توجد أخطاء مسجلة مؤخراً.")
    else:
        body = "\n".join(list(recent_errors)[-8:])
        await callback.message.answer(f"🪵 <b>آخر الأخطاء المسجلة:</b>\n<code>{body[:3500]}</code>", parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "adm_cmds")
async def cb_admin_cmds(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    await callback.message.answer(
        "📋 <b>أوامر الأدمن السريعة:</b>\n\n"
        "• <code>/gen 28</code> — توليد كود واحد\n"
        "• <code>/genbulk 20 3</code> — توليد 20 كود بـ 3 تحسينات (لسلة)\n"
        "• <code>/gencoupon 5 10 24</code> — كوبون عرض (5 تحسينات، 10 أشخاص، 24 ساعة)\n"
        "• <code>/add الآيدي 5</code> — إضافة رصيد مباشر (مناسب لمكافأة تيك توك أو الباقات)\n"
        "• <code>/user الآيدي</code> — فحص حساب مستخدم\n"
        "• <code>/ban الآيدي</code> | <code>/unban الآيدي</code> — حظر / فك حظر\n"
        "• <code>/stats</code> — الإحصائيات",
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data == "adm_maint")
async def cb_admin_maint(callback: CallbackQuery):
    global maintenance_mode
    if not is_admin(callback.from_user.id):
        return
    maintenance_mode = not maintenance_mode
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO settings (key, value) VALUES ('maintenance', $1)
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
            """,
            "1" if maintenance_mode else "0",
        )
    status = "مفعّل 🔴" if maintenance_mode else "متوقف 🟢"
    await callback.message.edit_text(
        f"🛠️ <b>لوحة تحكم الأدمن</b> — وضع الصيانة: {status}",
        parse_mode="HTML",
        reply_markup=admin_panel_kb(),
    )
    await callback.answer()


@router.callback_query(F.data == "adm_broadcast")
async def cb_admin_broadcast(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(BotStates.waiting_broadcast)
    await callback.message.answer("📢 أرسل الآن الرسالة التي تريد إذاعتها لجميع المستخدمين (أو أرسل /start للإلغاء):")
    await callback.answer()


@router.message(BotStates.waiting_broadcast)
async def handle_broadcast_msg(message: Message, state: FSMContext):
    await state.clear()
    if not is_admin(message.from_user.id) or not message.text:
        return
    async with db_pool.acquire() as conn:
        user_ids = [
            r["user_id"]
            for r in await conn.fetch("SELECT user_id FROM users WHERE is_banned = FALSE AND bot_blocked = FALSE")
        ]

    sent, failed = 0, 0
    for uid in user_ids:
        try:
            await bot.send_message(uid, message.text)
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            failed += 1
    await message.answer(f"📢 تمت الإذاعة: وصلت إلى <b>{sent}</b> | فشل: <b>{failed}</b>", parse_mode="HTML")


async def send_db_backup(chat_id: int):
    async with db_pool.acquire() as conn:
        users = await conn.fetch(
            "SELECT user_id, credits, is_paid, total_processed, referrals_count, bot_blocked, created_at FROM users ORDER BY created_at DESC"
        )
        codes = await conn.fetch("SELECT code, credits, current_uses, max_uses, expires_at FROM codes ORDER BY created_at DESC")

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["TYPE", "ID_OR_CODE", "CREDITS", "STATUS_OR_USES", "EXTRA", "CREATED_AT"])
    for u in users:
        writer.writerow(["USER", u["user_id"], u["credits"], "PAID" if u["is_paid"] else "FREE", u["total_processed"], str(u["created_at"])])
    for c in codes:
        writer.writerow(["CODE", c["code"], c["credits"], f"{c['current_uses']}/{c['max_uses']}", str(c["expires_at"] or ""), ""])

    file_bytes = buf.getvalue().encode("utf-8-sig")
    filename = f"serv_backup_{date.today().isoformat()}.csv"
    await bot.send_document(
        chat_id,
        BufferedInputFile(file_bytes, filename=filename),
        caption=f"💾 <b>نسخة احتياطية لقاعدة البيانات</b>\n• المستخدمون: {len(users)} | الأكواد: {len(codes)}",
        parse_mode="HTML",
    )


@router.callback_query(F.data == "adm_backup")
async def cb_admin_backup(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    await callback.answer("جاري تجهيز النسخة...")
    await send_db_backup(callback.from_user.id)


async def send_stats(chat_id: int):
    async with db_pool.acquire() as conn:
        users_count = await conn.fetchval("SELECT COUNT(*) FROM users")
        paid_count = await conn.fetchval("SELECT COUNT(*) FROM users WHERE is_paid = TRUE")
        total_vids = await conn.fetchval("SELECT COALESCE(SUM(total_processed), 0) FROM users")
        unused_codes = await conn.fetchval("SELECT COUNT(*) FROM codes WHERE current_uses < max_uses")
        likes = await conn.fetchval("SELECT COUNT(*) FROM history WHERE rating = 1")
        dislikes = await conn.fetchval("SELECT COUNT(*) FROM history WHERE rating = -1")

    await bot.send_message(
        chat_id,
        f"📈 <b>إحصائيات البوت:</b>\n"
        f"• إجمالي المستخدمين: <b>{users_count}</b>\n"
        f"• الحسابات المفعّلة: <b>{paid_count}</b>\n"
        f"• المقاطع المعالجة: <b>{total_vids}</b>\n"
        f"• الأكواد المتاحة: <b>{unused_codes}</b>\n"
        f"• تقييمات العملاء: 👍 <b>{likes}</b> | 👎 <b>{dislikes}</b>",
        parse_mode="HTML",
    )


@router.callback_query(F.data == "adm_stats")
async def cb_admin_stats(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    await send_stats(callback.from_user.id)
    await callback.answer()


@router.message(Command("stats"))
async def cmd_stats(message: Message):
    if is_admin(message.from_user.id):
        await send_stats(message.chat.id)


@router.message(Command("gen"))
async def cmd_gen(message: Message, command: CommandObject):
    if not is_admin(message.from_user.id):
        return
    credits = int(command.args.strip()) if (command.args and command.args.strip().isdigit()) else 28
    code = f"SERV-{secrets.token_hex(2).upper()}-{secrets.token_hex(2).upper()}"
    async with db_pool.acquire() as conn:
        await conn.execute("INSERT INTO codes (code, credits, max_uses) VALUES ($1, $2, 1)", code, credits)
    await message.answer(f"🎟️ <b>كود جديد ({credits} تحسين):</b>\n<code>{code}</code>", parse_mode="HTML")


@router.message(Command("genbulk"))
async def cmd_genbulk(message: Message, command: CommandObject):
    if not is_admin(message.from_user.id):
        return
    parts = (command.args or "").split()
    if len(parts) < 2 or not parts[0].isdigit() or not parts[1].isdigit():
        await message.answer("الاستخدام: <code>/genbulk العدد التحسينات</code> (مثال: <code>/genbulk 20 3</code>)", parse_mode="HTML")
        return

    count = min(int(parts[0]), 100)
    credits = int(parts[1])
    codes = [f"SERV-{secrets.token_hex(2).upper()}-{secrets.token_hex(2).upper()}" for _ in range(count)]
    async with db_pool.acquire() as conn:
        await conn.executemany(
            "INSERT INTO codes (code, credits, max_uses) VALUES ($1, $2, 1)",
            [(c, credits) for c in codes],
        )

    txt = "\n".join(codes).encode("utf-8")
    await message.answer_document(
        BufferedInputFile(txt, filename=f"codes_{count}x_{credits}cr.txt"),
        caption=f"📦 تم توليد <b>{count} كود</b> (كل كود = <b>{credits} تحسين</b>) جاهزة للرفع.",
        parse_mode="HTML",
    )


@router.message(Command("gencoupon"))
async def cmd_gencoupon(message: Message, command: CommandObject):
    if not is_admin(message.from_user.id):
        return
    parts = (command.args or "").split()
    if len(parts) < 3 or not all(p.isdigit() for p in parts[:3]):
        await message.answer("الاستخدام: <code>/gencoupon التحسينات عدد_الأشخاص الساعات</code>", parse_mode="HTML")
        return

    credits, max_uses, hours = int(parts[0]), int(parts[1]), int(parts[2])
    code = f"PROMO-{secrets.token_hex(3).upper()}"
    expires = datetime.now(timezone.utc) + timedelta(hours=hours)
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO codes (code, credits, max_uses, expires_at) VALUES ($1, $2, $3, $4)",
            code,
            credits,
            max_uses,
            expires,
        )
    await message.answer(
        f"🔥 <b>كوبون عرض مؤقت:</b>\n<code>{code}</code>\n"
        f"• الرصيد: <b>{credits}</b> | الحد: <b>{max_uses} أشخاص</b> | المدة: <b>{hours} ساعة</b>",
        parse_mode="HTML",
    )


@router.message(Command("add"))
async def cmd_add(message: Message, command: CommandObject):
    if not is_admin(message.from_user.id):
        return
    parts = (command.args or "").split()
    if len(parts) < 2:
        await message.answer("الاستخدام: <code>/add آيدي_العميل 5</code>", parse_mode="HTML")
        return
    try:
        target_id, credits = int(parts[0]), int(parts[1])
    except ValueError:
        await message.answer("❌ أرقام غير صحيحة.")
        return

    await get_or_create_user(target_id)
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "UPDATE users SET credits = credits + $2, is_paid = TRUE, bot_blocked = FALSE WHERE user_id = $1 RETURNING credits",
            target_id,
            credits,
        )
    await message.answer(f"✅ تمت إضافة <b>{credits}</b> لـ <code>{target_id}</code> (الرصيد: <b>{row['credits']}</b>)", parse_mode="HTML")
    try:
        await bot.send_message(target_id, f"🎉 تمت إضافة <b>+{credits} تحسين</b> لحسابك! رصيدك الآن: <b>{row['credits']}</b>", parse_mode="HTML")
    except TelegramForbiddenError:
        async with db_pool.acquire() as conn:
            await conn.execute("UPDATE users SET bot_blocked = TRUE WHERE user_id = $1", target_id)
        await message.answer("⚠️ تمت إضافة الرصيد لكن المستخدم حاظر البوت حالياً.")
    except Exception:
        pass


@router.message(Command("user"))
async def cmd_user_info(message: Message, command: CommandObject):
    if not is_admin(message.from_user.id) or not command.args or not command.args.strip().isdigit():
        return
    uid = int(command.args.strip())
    async with db_pool.acquire() as conn:
        u = await conn.fetchrow("SELECT * FROM users WHERE user_id = $1", uid)
    if not u:
        await message.answer("❌ المستخدم غير موجود.")
        return
    await message.answer(
        f"👤 <b>بيانات المستخدم <code>{uid}</code>:</b>\n"
        f"• الرصيد: <b>{u['credits']}</b> | مفعّل: <b>{u['is_paid']}</b>\n"
        f"• المقاطع: <b>{u['total_processed']}</b> | الدعوات: <b>{u['referrals_count']}</b>\n"
        f"• محظور من الإدارة: <b>{u['is_banned']}</b> | حاظر البوت: <b>{u['bot_blocked']}</b>",
        parse_mode="HTML",
    )


@router.message(Command("ban", "unban"))
async def cmd_ban_toggle(message: Message, command: CommandObject):
    if not is_admin(message.from_user.id) or not command.args or not command.args.strip().isdigit():
        return
    uid = int(command.args.strip())
    ban = message.text.startswith("/ban")
    await get_or_create_user(uid)
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE users SET is_banned = $2 WHERE user_id = $1", uid, ban)
    await message.answer(f"{'⛔ تم حظر' if ban else '✅ تم فك حظر'} المستخدم <code>{uid}</code>.", parse_mode="HTML")


# ====== استقبال الفيديو (فيديو عادي أو ملف Document) ======
@router.message(F.video | F.document)
async def handle_video(message: Message):
    cleanup_pending_videos()
    user_id = message.from_user.id
    if not check_rate_limit(user_id):
        return

    if maintenance_mode and not is_admin(user_id):
        await message.answer("🛠️ البوت في وضع الصيانة والتحديث حالياً، نرجع خلال دقائق!")
        return

    user, _ = await get_or_create_user(user_id)
    if user["is_banned"]:
        return

    if not await check_force_join(user_id):
        await message.answer("📢 اشترك في القناة أولاً لاستخدام البوت:", reply_markup=force_join_kb())
        return

    if message.video:
        media = message.video
        duration = media.duration or 0
        width, height = media.width, media.height
    elif message.document and (message.document.mime_type or "").startswith("video/"):
        media = message.document
        duration = 0
        width, height = 0, 0
    else:
        return

    if user["credits"] <= 0:
        await message.answer(
            "⚠️ <b>رصيدك انتهى (0 تحسين).</b>\n"
            f"اشترِ باقة من <b>سيرف (SERV)</b>، أو ادعُ أصدقاءك، أو انشر مقطع تيك توك عن البوت لتحصل على <b>+{TIKTOK_REWARD_CREDITS} تحسينات</b>!",
            parse_mode="HTML",
            reply_markup=main_menu_kb(user_id),
        )
        return

    file_size_mb = (media.file_size or 0) / (1024 * 1024)
    if file_size_mb > MAX_FILE_SIZE_MB:
        await message.answer(f"⚠️ حجم الفيديو ({file_size_mb:.1f} MB) أكبر من الحد المسموح ({MAX_FILE_SIZE_MB} MB).")
        return

    if duration > MAX_DURATION:
        await message.answer(f"⚠️ مدة المقطع ({duration} ثانية) أطول من الحد الأقصى المسموح ({MAX_DURATION} ثانية).")
        return

    multiplier = 2 if duration > SHORT_VIDEO_LIMIT else 1
    token = secrets.token_hex(4)
    pending_videos[token] = {
        "user_id": user_id,
        "file_id": media.file_id,
        "duration": duration,
        "multiplier": multiplier,
        "created_at": time.monotonic(),
    }

    dims = f"{width}x{height} | " if width and height else ""
    dur_txt = f"{duration} ثانية" if duration else "ملف أصلي (بدون ضغط)"
    est_time = "30–60 ثانية" if multiplier == 1 else "60–120 ثانية"

    await message.reply(
        f"🎬 <b>تفاصيل المقطع:</b> {dims}{dur_txt} | {file_size_mb:.1f} MB\n"
        f"⏱️ الوقت المتوقع: <b>{est_time}</b> | رصيدك: <b>{user['credits']}</b>\n\n"
        "اختر نوع التحسين المطلوب:",
        parse_mode="HTML",
        reply_markup=build_video_options_kb(token, multiplier),
    )


@router.callback_query(F.data.startswith("cancel:"))
async def cb_cancel(callback: CallbackQuery):
    token = callback.data.split(":")[1]
    pending_videos.pop(token, None)
    await callback.message.edit_text("❌ تم إلغاء الطلب.")
    await callback.answer()


@router.callback_query(F.data.startswith("rate:"))
async def cb_rate(callback: CallbackQuery):
    _, hist_id, val = callback.data.split(":")
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE history SET rating = $1 WHERE id = $2 AND user_id = $3",
            int(val),
            int(hist_id),
            callback.from_user.id,
        )
    await callback.answer("شكراً لتقييمك! ❤️", show_alert=False)
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass


@router.callback_query(F.data.startswith("proc:"))
async def handle_process_choice(callback: CallbackQuery):
    global consecutive_fal_errors, maintenance_mode
    cleanup_pending_videos()
    _, mode, token = callback.data.split(":")
    user_id = callback.from_user.id

    job = pending_videos.get(token)
    if not job or job["user_id"] != user_id:
        await callback.answer("انتهت صلاحية هذا المقطع، أرسله من جديد.", show_alert=True)
        return

    if user_id in active_jobs:
        await callback.answer("عندك مقطع قيد المعالجة حالياً، انتظر يخلص.", show_alert=True)
        return

    multiplier = job.get("multiplier") or (2 if job["duration"] > SHORT_VIDEO_LIMIT else 1)
    is_clarity_mode = mode == "clarity"
    if mode == "up2x":
        fal_args_extra = {"upscale_factor": 2}
        cost = COST_UPSCALE_ONLY * multiplier
        mode_label = "رفع الجودة 2x"
    elif is_clarity_mode:
        fal_args_extra = None
        cost = COST_CLARITY_ONLY * multiplier
        mode_label = "توضيح وتفاصيل (DLSS Style)"
    else:
        fal_args_extra = {"upscale_factor": 1, "target_fps": 60}
        cost = COST_60_FPS * multiplier
        mode_label = "60 FPS"

    user, _ = await get_or_create_user(user_id)
    if user["credits"] < cost:
        await callback.answer(f"رصيدك ({user['credits']}) غير كافٍ، هذا الخيار يحتاج {cost} تحسين.", show_alert=True)
        return

    if not await deduct_credits(user_id, cost):
        await callback.answer(f"رصيدك غير كافٍ (تحتاج {cost} تحسين).", show_alert=True)
        return

    job["created_at"] = time.monotonic()
    active_jobs.add(user_id)
    await callback.answer()
    status_msg = await callback.message.edit_text(
        f"⏳ <b>[██░░░░░░░░] 20% — جاري تجهيز المقطع ({mode_label})...</b>",
        parse_mode="HTML",
    )

    output_url: Optional[str] = None
    clarity_bytes: Optional[bytes] = None
    async with job_semaphore:
        try:
            buf = io.BytesIO()
            await bot.download(job["file_id"], destination=buf)
            video_bytes = buf.getvalue()
            buf.close()
            del buf

            if is_clarity_mode:
                await status_msg.edit_text(
                    "✨ <b>[██████░░░░] 60% — جاري تطبيق التوضيح وإبراز التفاصيل...</b>",
                    parse_mode="HTML",
                )
                clarity_bytes = await enhance_clarity_tiktok(video_bytes)
                del video_bytes
                gc.collect()
                output_url = PURESMOOTHY_URL
            else:
                await status_msg.edit_text(
                    f"🚀 <b>[█████░░░░░] 50% — جاري الرفع والمعالجة بالذكاء الاصطناعي ({mode_label})...</b>",
                    parse_mode="HTML",
                )

                uploaded_url = await fal_client.upload_async(video_bytes, content_type="video/mp4")
                del video_bytes
                gc.collect()

                last_err = None
                for attempt in range(2):
                    try:
                        args = {"video_url": uploaded_url, "H264_output": True, **(fal_args_extra or {})}
                        result = await fal_client.subscribe_async(FAL_MODEL, arguments=args)
                        video_obj = result.get("video") if isinstance(result, dict) else None
                        output_url = video_obj.get("url") if isinstance(video_obj, dict) else None
                        if output_url:
                            break
                        raise RuntimeError(f"Unexpected fal.ai response: {result}")
                    except Exception as err:
                        last_err = err
                        if attempt == 0:
                            await asyncio.sleep(3)
                if not output_url:
                    raise last_err

                consecutive_fal_errors = 0

        except Exception as e:
            logger.exception("Processing failed for user %s: %s", user_id, e)
            record_error(f"User {user_id}: {e}")
            await refund_credits(user_id, cost)
            if not is_clarity_mode:
                consecutive_fal_errors += 1
            await notify_admin(f"⚠️ <b>خطأ معالجة</b> للمستخدم <code>{user_id}</code>:\n<code>{str(e)[:400]}</code>")
            if consecutive_fal_errors >= 3:
                maintenance_mode = True
                await notify_admin("🚨 <b>تنبيه عاجل:</b> فشلت 3 مقاطع متتالية! تم تفعيل وضع الصيانة تلقائياً لحماية البوت. تأكد من رصيد fal.ai.")

            await status_msg.edit_text(
                "❌ حدث خطأ أثناء معالجة المقطع، <b>تم إرجاع رصيدك تلقائياً</b>.\n"
                "جرب إرسال المقطع مرة ثانية أو تأكد إنه بصيغة MP4 سليمة.",
                parse_mode="HTML",
            )
            active_jobs.discard(user_id)
            return

    try:
        await increment_processed(user_id)
        updated_user, _ = await get_or_create_user(user_id)
        rem_credits = updated_user["credits"]
        low_note = "\n⚠️ <b>تنبيه:</b> تبقى لك تحسين واحد فقط!" if rem_credits == 1 else ""

        async with db_pool.acquire() as conn:
            hist_id = await conn.fetchval(
                "INSERT INTO history (user_id, mode, output_url) VALUES ($1, $2, $3) RETURNING id",
                user_id,
                mode_label,
                output_url or PURESMOOTHY_URL,
            )

        c60 = COST_60_FPS * multiplier
        c_up = COST_UPSCALE_ONLY * multiplier
        c_clear = COST_CLARITY_ONLY * multiplier

        result_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🎛️ ضبط البت 15000 لتيك توك (PureSmoothy)", url=PURESMOOTHY_URL)],
                [
                    InlineKeyboardButton(text=f"🔁 60 FPS ({c60})", callback_data=f"proc:fps60:{token}"),
                    InlineKeyboardButton(text=f"🔁 2x ({c_up})", callback_data=f"proc:up2x:{token}"),
                ],
                [InlineKeyboardButton(text=f"🔁 توضيح DLSS Style ({c_clear})", callback_data=f"proc:clarity:{token}")],
                [
                    InlineKeyboardButton(text="👍 ممتاز", callback_data=f"rate:{hist_id}:1"),
                    InlineKeyboardButton(text="👎 غير مرضي", callback_data=f"rate:{hist_id}:-1"),
                ],
            ]
        )

        caption = (
            "📋 <b>تقرير المعالجة — سيرف (SERV)</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"• الوضع: <b>{mode_label}</b>\n"
            f"• المخصوم: <b>{cost} تحسين</b> | المتبقي: <b>{rem_credits} تحسين</b>{low_note}\n"
            "💡 لتثبيت البت على 15000 قبل تيك توك استخدم زر PureSmoothy.\n"
            "🔁 أزرار التجربة الأخرى على نفس المقطع تسحب رصيدها الموضح."
        )

        sent = False
        if clarity_bytes:
            try:
                await bot.send_video(
                    chat_id=callback.message.chat.id,
                    video=BufferedInputFile(clarity_bytes, filename="serv_clarity_dlss.mp4"),
                    caption=caption,
                    parse_mode="HTML",
                    reply_markup=result_kb,
                )
                sent = True
            except Exception:
                try:
                    await bot.send_document(
                        chat_id=callback.message.chat.id,
                        document=BufferedInputFile(clarity_bytes, filename="serv_clarity_dlss.mp4"),
                        caption=caption,
                        parse_mode="HTML",
                        reply_markup=result_kb,
                    )
                    sent = True
                except Exception:
                    pass
        elif output_url:
            try:
                await bot.send_video(
                    chat_id=callback.message.chat.id,
                    video=output_url,
                    caption=caption,
                    parse_mode="HTML",
                    reply_markup=result_kb,
                )
                sent = True
            except Exception:
                try:
                    await bot.send_video(
                        chat_id=callback.message.chat.id,
                        video=URLInputFile(output_url, filename=f"serv_{mode}.mp4"),
                        caption=caption,
                        parse_mode="HTML",
                        reply_markup=result_kb,
                    )
                    sent = True
                except Exception:
                    pass

        if not sent and output_url:
            dl_kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="⬇️ تحميل الفيديو بالجودة الأصلية الكاملة", url=output_url)],
                    [InlineKeyboardButton(text="🎛️ ضبط البت 15000 لتيك توك (PureSmoothy)", url=PURESMOOTHY_URL)],
                    [
                        InlineKeyboardButton(text=f"🔁 60 FPS ({c60})", callback_data=f"proc:fps60:{token}"),
                        InlineKeyboardButton(text=f"🔁 2x ({c_up})", callback_data=f"proc:up2x:{token}"),
                    ],
                    [InlineKeyboardButton(text=f"🔁 توضيح DLSS Style ({c_clear})", callback_data=f"proc:clarity:{token}")],
                    [
                        InlineKeyboardButton(text="👍 ممتاز", callback_data=f"rate:{hist_id}:1"),
                        InlineKeyboardButton(text="👎 غير مرضي", callback_data=f"rate:{hist_id}:-1"),
                    ],
                ]
            )
            await bot.send_message(
                chat_id=callback.message.chat.id,
                text=(
                    "📋 <b>تقرير المعالجة — سيرف (SERV)</b>\n"
                    "━━━━━━━━━━━━━━━━━━\n"
                    f"• الوضع: <b>{mode_label}</b>\n"
                    "📦 حجم الملف أكبر من حد تليجرام بسبب الدقة العالية، اضغط الزر تحت لتحميله بدون ضغط.\n\n"
                    "📲 <b>طريقة الحفظ في جوالك:</b>\n"
                    "1️⃣ اضغط <b>تحميل الفيديو</b> بالأسفل.\n"
                    "2️⃣ اضغط <b>المشاركة (Share)</b> ← <b>حفظ في الملفات (Save to Files)</b>.\n"
                    "3️⃣ افتح <b>الملفات</b> ← اضغط الفيديو ← <b>حفظ الفيديو</b> للاستوديو.\n\n"
                    "💡 لتثبيت البت على 15000 قبل تيك توك، افتح <b>PureSmoothy</b> من الزر بالأسفل.\n"
                    "⚠️ <i>احفظ المقطع الآن لأن الرابط مؤقت.</i>\n"
                    f"• المخصوم: <b>{cost} تحسين</b> | المتبقي: <b>{rem_credits} تحسين</b>{low_note}"
                ),
                parse_mode="HTML",
                reply_markup=dl_kb,
            )

        try:
            await status_msg.delete()
        except Exception:
            pass
    finally:
        clarity_bytes = None
        active_jobs.discard(user_id)
        gc.collect()


# ====== النسخ الاحتياطي اليومي التلقائي ======
async def daily_backup_loop():
    while True:
        await asyncio.sleep(86400)
        if ADMIN_ID:
            try:
                await send_db_backup(ADMIN_ID)
            except Exception as e:
                logger.warning("Daily backup failed: %s", e)


# ====== سيرفر Health Check لـ Render ======
async def start_health_server():
    app = web.Application()
    app.router.add_get("/", lambda request: web.Response(text="SERV FPS Bot V3 is running"))
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "10000"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info("Health server listening on port %s", port)


async def main():
    global bot_username
    await init_db()
    await start_health_server()
    me = await bot.get_me()
    bot_username = me.username or ""
    await bot.set_my_commands(
        [
            BotCommand(command="start", description="القائمة الرئيسية"),
            BotCommand(command="redeem", description="تفعيل كود شحن"),
            BotCommand(command="gift", description="إهداء رصيد لصديق"),
        ]
    )
    asyncio.create_task(daily_backup_loop())
    await bot.delete_webhook(drop_pending_updates=True)
    logger.info("Starting polling as @%s...", bot_username)
    await dp.start_polling(
        bot,
        allowed_updates=dp.resolve_used_update_types(),
    )


if __name__ == "__main__":
    asyncio.run(main())
