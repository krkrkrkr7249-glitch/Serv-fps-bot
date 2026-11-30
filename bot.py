import asyncio
import io
import logging
import os
import secrets
from typing import Optional

import asyncpg
import fal_client
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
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

# ====== إعدادات الباقة وحماية الربح ======
FREE_TRIAL_CREDITS = 1      # 1 تجربة مجانية للمستخدم الجديد
MAX_DURATION = 30           # الحد الأقصى للجميع (30 ثانية)
SHORT_VIDEO_LIMIT = 15      # حتى 15 ثانية (تكلفة عادية)، 16-30 ثانية (ضعف التكلفة)
MAX_FILE_SIZE_MB = 20       # حد تليجرام للبوتات
COST_60_FPS = 1             # تكلفة 60 فريم (حتى 15 ثانية)
COST_60_UPSCALE = 2         # تكلفة 60 فريم + جودة 2x (حتى 15 ثانية)

if not BOT_TOKEN:
    raise RuntimeError("Missing BOT_TOKEN environment variable.")
if not DATABASE_URL:
    raise RuntimeError("Missing DATABASE_URL environment variable.")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
router = Router()
dp.include_router(router)

db_pool: Optional[asyncpg.Pool] = None
pending_videos: dict[str, dict] = {}
active_jobs: set[int] = set()


class RedeemState(StatesGroup):
    waiting_code = State()


# ====== قاعدة البيانات ======
async def init_db():
    global db_pool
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
            """
        )
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS codes (
                code TEXT PRIMARY KEY,
                credits INT NOT NULL,
                used_by BIGINT,
                used_at TIMESTAMPTZ,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """
        )
    logger.info("Database initialized successfully.")


async def get_or_create_user(user_id: int) -> asyncpg.Record:
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM users WHERE user_id = $1", user_id)
        if row:
            return row
        return await conn.fetchrow(
            """
            INSERT INTO users (user_id, credits, is_paid)
            VALUES ($1, $2, FALSE)
            RETURNING *
            """,
            user_id,
            FREE_TRIAL_CREDITS,
        )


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


# ====== القوائم والأزرار ======
def main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💎 الباقات والاشتراك (تبدأ من 3$)", callback_data="menu_sub")],
            [
                InlineKeyboardButton(text="🔑 تفعيل كود شحن", callback_data="menu_redeem"),
                InlineKeyboardButton(text="📊 رصيدي", callback_data="menu_balance"),
            ],
        ]
    )


# ====== أوامر المستخدم ======
@router.message(Command("start"))
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    user = await get_or_create_user(message.from_user.id)

    trial_note = (
        "🎁 **لديك تجربة مجانية واحدة لرفع الفريمات إلى 60 FPS (لمقطع حتى 15 ثانية)!**\n\n"
        if not user["is_paid"] and user["credits"] > 0
        else ""
    )

    text = (
        "🎬 **أهلاً بك في بوت رفع الفريمات والجودة بالذكاء الاصطناعي (Topaz AI)**\n\n"
        f"{trial_note}"
        "أرسل أي مقطع فيديو مباشرة وسأرفع لك الفريمات إلى **60 FPS** مع خيار **رفع الجودة 2x** بنعومة حقيقية.\n\n"
        f"• رصيدك الحالي: **{user['credits']} تحسين**\n"
        f"• أقصى مدة للمقطع: **{MAX_DURATION} ثانية**\n"
        f"• رقم حسابك (ID): `{message.from_user.id}`"
    )
    await message.answer(text, parse_mode="Markdown", reply_markup=main_menu_kb())


@router.callback_query(F.data == "menu_balance")
async def cb_balance(callback: CallbackQuery):
    user = await get_or_create_user(callback.from_user.id)
    plan = "مشترك ⭐" if user["is_paid"] else "تجربة مجانية"
    await callback.message.answer(
        f"📊 **معلومات حسابك:**\n"
        f"• الباقة: **{plan}**\n"
        f"• الرصيد المتبقي: **{user['credits']} تحسين**\n"
        f"• المقاطع المعالجة: **{user['total_processed']}**\n"
        f"• الحد الأقصى للمقطع: **{MAX_DURATION} ثانية**\n"
        f"• الآيدي: `{callback.from_user.id}`",
        parse_mode="Markdown",
    )
    await callback.answer()


@router.callback_query(F.data == "menu_sub")
async def cb_subscribe(callback: CallbackQuery):
    support_handle = SUPPORT_USER.lstrip("@")
    text = (
        "💎 <b>باقات الاشتراك — تبدأ من 3$ فقط</b>\n\n"
        "• <b>3$</b>  ⬅️  <b>3 تحسينات</b>\n"
        "• <b>5$</b>  ⬅️  <b>6 تحسينات</b>\n"
        "• <b>10$</b> ⬅️  <b>13 تحسين</b>\n"
        "• <b>20$</b> ⬅️  <b>28 تحسين</b> 🔥 (الأفضل قيمة)\n\n"
        "⚡ <b>تكلفة التحسين حسب مدة المقطع:</b>\n"
        "• حتى 15 ثانية: <b>60 FPS</b> (1 تحسين) | <b>جودة 2x</b> (2 تحسين)\n"
        "• من 16 إلى 30 ثانية: <b>60 FPS</b> (2 تحسين) | <b>جودة 2x</b> (4 تحسينات)\n\n"
        f"📩 للاشتراك والحصول على كود التفعيل، تواصل معنا: @{support_handle}\n"
        f"وأرسل رقم حسابك: <code>{callback.from_user.id}</code>"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📩 تواصل للاشتراك الآن", url=f"https://t.me/{support_handle}")]
        ]
    )
    await callback.message.answer(text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data == "menu_redeem")
async def cb_redeem_prompt(callback: CallbackQuery, state: FSMContext):
    await state.set_state(RedeemState.waiting_code)
    await callback.message.answer("🔑 أرسل كود التفعيل الآن (مثال: `SERV-XXXX-XXXX`):", parse_mode="Markdown")
    await callback.answer()


async def process_redeem(message: Message, raw_code: str):
    code = raw_code.strip().upper()
    user_id = message.from_user.id
    await get_or_create_user(user_id)

    async with db_pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT * FROM codes WHERE code = $1 FOR UPDATE", code
            )
            if not row:
                await message.answer("❌ الكود غير صحيح، تأكد منه وحاول مرة ثانية.")
                return
            if row["used_by"] is not None:
                await message.answer("⚠️ هذا الكود تم استخدامه مسبقاً.")
                return

            credits = row["credits"]
            await conn.execute(
                "UPDATE codes SET used_by = $1, used_at = NOW() WHERE code = $2",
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

    await message.answer(
        f"✅ **تم تفعيل الكود بنجاح!**\n"
        f"• تمت إضافة: **+{credits} تحسين**\n"
        f"• رصيدك الحالي: **{new_row['credits']} تحسين**\n"
        f"• الحد الأقصى للمقطع: **{MAX_DURATION} ثانية**\n\n"
        "أرسل أول مقطع لك الآن 🚀",
        parse_mode="Markdown",
    )


@router.message(Command("redeem"))
async def cmd_redeem(message: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    if not command.args:
        await state.set_state(RedeemState.waiting_code)
        await message.answer("🔑 أرسل كود التفعيل الآن:")
        return
    await process_redeem(message, command.args)


@router.message(RedeemState.waiting_code)
async def handle_redeem_state(message: Message, state: FSMContext):
    await state.clear()
    if not message.text:
        return
    await process_redeem(message, message.text)


# ====== أوامر الأدمن ======
def is_admin(user_id: int) -> bool:
    return ADMIN_ID != 0 and user_id == ADMIN_ID


@router.message(Command("gen"))
async def cmd_gen(message: Message, command: CommandObject):
    if not is_admin(message.from_user.id):
        return
    credits = 28
    if command.args and command.args.strip().isdigit():
        credits = int(command.args.strip())

    code = f"SERV-{secrets.token_hex(2).upper()}-{secrets.token_hex(2).upper()}"
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO codes (code, credits) VALUES ($1, $2)", code, credits
        )
    await message.answer(
        f"🎟️ **تم توليد كود جديد ({credits} تحسين):**\n`{code}`",
        parse_mode="Markdown",
    )


@router.message(Command("add"))
async def cmd_add(message: Message, command: CommandObject):
    if not is_admin(message.from_user.id):
        return
    if not command.args or len(command.args.split()) < 2:
        await message.answer("الاستخدام: `/add آيدي_العميل 28`", parse_mode="Markdown")
        return

    parts = command.args.split()
    try:
        target_id = int(parts[0])
        credits = int(parts[1])
    except ValueError:
        await message.answer("❌ تأكد من كتابة أرقام صحيحة.")
        return

    await get_or_create_user(target_id)
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE users
            SET credits = credits + $2, is_paid = TRUE
            WHERE user_id = $1
            RETURNING credits
            """,
            target_id,
            credits,
        )

    await message.answer(
        f"✅ تمت إضافة **{credits} تحسين** للحساب `{target_id}`.\nالرصيد الجديد: **{row['credits']}**",
        parse_mode="Markdown",
    )
    try:
        await bot.send_message(
            target_id,
            f"🎉 تمت إضافة **+{credits} تحسين** إلى حسابك!\nرصيدك الحالي: **{row['credits']} تحسين**.",
            parse_mode="Markdown",
        )
    except Exception:
        pass


@router.message(Command("stats"))
async def cmd_stats(message: Message):
    if not is_admin(message.from_user.id):
        return
    async with db_pool.acquire() as conn:
        users_count = await conn.fetchval("SELECT COUNT(*) FROM users")
        paid_count = await conn.fetchval("SELECT COUNT(*) FROM users WHERE is_paid = TRUE")
        total_vids = await conn.fetchval("SELECT COALESCE(SUM(total_processed), 0) FROM users")
        unused_codes = await conn.fetchval("SELECT COUNT(*) FROM codes WHERE used_by IS NULL")

    await message.answer(
        f"📈 **إحصائيات البوت:**\n"
        f"• إجمالي المستخدمين: **{users_count}**\n"
        f"• المشتركين: **{paid_count}**\n"
        f"• المقاطع المعالجة: **{total_vids}**\n"
        f"• الأكواد غير المستخدمة: **{unused_codes}**",
        parse_mode="Markdown",
    )


# ====== استقبال ومعالجة الفيديو ======
@router.message(F.video)
async def handle_video(message: Message):
    user = await get_or_create_user(message.from_user.id)
    video = message.video

    if user["credits"] <= 0:
        await message.answer(
            "⚠️ **رصيدك انتهى (0 تحسين).**\nاشترك الآن بباقات تبدأ من **3$** واستمر في تحسين مقاطعك!",
            parse_mode="Markdown",
            reply_markup=main_menu_kb(),
        )
        return

    file_size_mb = (video.file_size or 0) / (1024 * 1024)
    if file_size_mb > MAX_FILE_SIZE_MB:
        await message.answer(
            f"⚠️ حجم الفيديو ({file_size_mb:.1f} MB) أكبر من الحد المسموح ({MAX_FILE_SIZE_MB} MB)."
        )
        return

    duration = video.duration or 0
    if duration > MAX_DURATION:
        await message.answer(
            f"⚠️ مدة المقطع ({duration} ثانية) أطول من الحد الأقصى المسموح ({MAX_DURATION} ثانية)."
        )
        return

    multiplier = 2 if duration > SHORT_VIDEO_LIMIT else 1
    cost_60 = COST_60_FPS * multiplier
    cost_2x = COST_60_UPSCALE * multiplier

    token = secrets.token_hex(4)
    pending_videos[token] = {
        "user_id": message.from_user.id,
        "file_id": video.file_id,
        "duration": duration,
    }

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"🚀 60 FPS ({cost_60} تحسين)",
                    callback_data=f"proc:fps60:{token}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"✨ 60 FPS + جودة 2x ({cost_2x} تحسين)",
                    callback_data=f"proc:upscale2x:{token}",
                ),
            ],
        ]
    )

    duration_note = (
        f"\n⏱️ مدة المقطع **{duration} ثانية** (أطول من 15 ثانية = ضعف التكلفة)."
        if multiplier == 2
        else f"\n⏱️ مدة المقطع: **{duration} ثانية**."
    )

    await message.reply(
        f"🎬 اختر نوع التحسين المطلوب (رصيدك الحالي: **{user['credits']}**):{duration_note}",
        parse_mode="Markdown",
        reply_markup=kb,
    )


@router.callback_query(F.data.startswith("proc:"))
async def handle_process_choice(callback: CallbackQuery):
    _, mode, token = callback.data.split(":")
    user_id = callback.from_user.id

    job = pending_videos.get(token)
    if not job or job["user_id"] != user_id:
        await callback.answer("انتهت صلاحية هذا الطلب، أرسل الفيديو من جديد.", show_alert=True)
        return

    if user_id in active_jobs:
        await callback.answer("عندك مقطع قيد المعالجة حالياً، انتظر يخلص.", show_alert=True)
        return

    multiplier = 2 if job["duration"] > SHORT_VIDEO_LIMIT else 1
    if mode == "upscale2x":
        upscale_factor = 2
        cost = COST_60_UPSCALE * multiplier
        mode_label = "60 FPS + جودة 2x"
    else:
        upscale_factor = 1
        cost = COST_60_FPS * multiplier
        mode_label = "60 FPS"

    user = await get_or_create_user(user_id)
    if user["credits"] < cost:
        if not user["is_paid"] and user["credits"] == 1:
            await callback.answer(
                f"رصيدك المجاني (1 تحسين) يكفي لمقطع حتى 15 ثانية على 60 FPS فقط. اشترك أو أرسل مقطعاً أقصر!",
                show_alert=True,
            )
        else:
            await callback.answer(
                f"رصيدك الحالي ({user['credits']}) غير كافٍ، هذا الخيار يحتاج {cost} تحسين.",
                show_alert=True,
            )
        return

    ok = await deduct_credits(user_id, cost)
    if not ok:
        await callback.answer(f"رصيدك غير كافٍ (تحتاج {cost} تحسين).", show_alert=True)
        return

    pending_videos.pop(token, None)
    active_jobs.add(user_id)
    await callback.answer()
    status_msg = await callback.message.edit_text(
        f"⏳ **جاري المعالجة ({mode_label}) بالذكاء الاصطناعي...**\n"
        "يرجى الانتظار قليلاً (يستغرق عادةً 30–120 ثانية حسب مدة المقطع).",
        parse_mode="Markdown",
    )

    output_url = None
    try:
        # 1) تحميل الفيديو من تليجرام إلى الذاكرة ورفعه لسيرفرات fal.ai
        buf = io.BytesIO()
        await bot.download(job["file_id"], destination=buf)
        video_bytes = buf.getvalue()

        uploaded_url = await fal_client.upload_async(
            video_bytes, content_type="video/mp4"
        )

        # 2) المعالجة عبر Topaz AI
        result = await fal_client.subscribe_async(
            FAL_MODEL,
            arguments={
                "video_url": uploaded_url,
                "upscale_factor": upscale_factor,
                "target_fps": 60,
                "H264_output": True,
            },
        )

        video_obj = result.get("video") if isinstance(result, dict) else None
        output_url = video_obj.get("url") if isinstance(video_obj, dict) else None
        if not output_url:
            raise RuntimeError(f"Unexpected fal.ai response: {result}")

    except Exception as e:
        logger.exception("Processing failed for user %s: %s", user_id, e)
        await refund_credits(user_id, cost)
        await status_msg.edit_text(
            "❌ حدث خطأ أثناء معالجة المقطع، **تم إرجاع رصيدك تلقائياً**.\n"
            "جرب إرسال المقطع مرة ثانية أو تأكد إنه بصيغة MP4 عادية.",
            parse_mode="Markdown",
        )
        active_jobs.discard(user_id)
        return

    # 3) بعد نجاح المعالجة: إرسال الفيديو أو رابط تحميل مباشر مع شرح الحفظ
    try:
        await increment_processed(user_id)
        updated_user = await get_or_create_user(user_id)
        caption = (
            f"✅ **تمت المعالجة ({mode_label}) بنجاح!**\n"
            f"• رصيدك المتبقي: **{updated_user['credits']} تحسين**"
        )

        sent = False
        try:
            await bot.send_video(
                chat_id=callback.message.chat.id,
                video=output_url,
                caption=caption,
                parse_mode="Markdown",
            )
            sent = True
        except Exception:
            try:
                await bot.send_video(
                    chat_id=callback.message.chat.id,
                    video=URLInputFile(output_url, filename=f"serv_{mode}.mp4"),
                    caption=caption,
                    parse_mode="Markdown",
                )
                sent = True
            except Exception as send_err:
                logger.warning("Video too large for Telegram, sending direct link: %s", send_err)

        if not sent:
            dl_kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="⬇️ تحميل الفيديو بالجودة الأصلية الكاملة", url=output_url)]
                ]
            )
            await bot.send_message(
                chat_id=callback.message.chat.id,
                text=(
                    f"✅ <b>تمت المعالجة ({mode_label}) بأعلى جودة!</b>\n\n"
                    "📦 حجم الملف كبير بسبب الدقة العالية (أكبر من حد تليجرام)، "
                    "اضغط الزر تحت لتحميله بجودته الأصلية بدون ضغط.\n\n"
                    "📲 <b>طريقة حفظ الفيديو في جوالك:</b>\n"
                    "1️⃣ اضغط على زر <b>تحميل الفيديو</b> بالأسفل.\n"
                    "2️⃣ بعد ما يفتح الرابط، اضغط زر <b>المشاركة (Share)</b> ثم اختر <b>حفظ في الملفات (Save to Files)</b>.\n"
                    "3️⃣ افتح تطبيق <b>الملفات</b> واضغط على الفيديو ثم اختر <b>حفظ الفيديو</b> ليظهر في الاستوديو.\n\n"
                    f"• رصيدك المتبقي: <b>{updated_user['credits']} تحسين</b>"
                ),
                parse_mode="HTML",
                reply_markup=dl_kb,
            )

        try:
            await status_msg.delete()
        except Exception:
            pass
    finally:
        active_jobs.discard(user_id)


# ====== سيرفر Health Check مطلوب لـ Render Web Service ======
async def start_health_server():
    app = web.Application()
    app.router.add_get("/", lambda request: web.Response(text="SERV FPS Bot is running"))
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "10000"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info("Health server listening on port %s", port)


async def main():
    await init_db()
    await start_health_server()
    await bot.delete_webhook(drop_pending_updates=True)
    logger.info("Starting polling...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
