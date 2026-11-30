import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
import subprocess
import os
import time
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler

BOT_TOKEN = os.environ.get("BOT_TOKEN", "9138391163:AAHpGH7LyLBaktjS7sdSiQ3ytIxf0GalGqs")
bot = telebot.TeleBot(BOT_TOKEN)

MAX_DURATION = 15
MAX_DURATION_4K = 8

class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"SERV Super HD & 4K Bot is running!")
    def log_message(self, format, *args):
        pass

def run_health_server():
    port = int(os.environ.get("PORT", 8080))
    server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
    server.serve_forever()

@bot.message_handler(commands=['start'])
def send_welcome(message):
    bot.reply_to(
        message,
        "أهلاً بك في بوت **سيرف | SERV** لتحسين الصور والفيديوهات 🌴\n\n"
        "🖼️ **للصور (توضيح فائق مثل إنستغرام):**\n"
        "أرسل أي صورة (أو أرسلها كملف لأعلى دقة) واختر:\n"
        "• **Super HD ✨** (تصفية وإبراز الملامح والتفاصيل بوضوح خارق)\n"
        "• **Vivid 4K 💎** (توضيح 4K + حيوية ألوان وتباين عميق)\n"
        "• **Dramatic 🎬** (تباين سينمائي فخم)\n\n"
        "🎬 **للفيديوهات:**\n"
        "أرسل أي مقطع لرفعه إلى **60/120 فريم** أو **4K حقيقية**.",
        parse_mode="Markdown"
    )

# ================= معالجة الصور (توضيح خارق مثل Super HD في إنستغرام) =================
def build_photo_keyboard():
    markup = InlineKeyboardMarkup()
    markup.row(
        InlineKeyboardButton("Super HD ✨", callback_data="img_superhd"),
        InlineKeyboardButton("Vivid 4K 💎", callback_data="img_vivid4k")
    )
    markup.row(
        InlineKeyboardButton("Dramatic 🎬", callback_data="img_dramatic"),
        InlineKeyboardButton("Soft Glow 🌟", callback_data="img_glow")
    )
    return markup

@bot.message_handler(content_types=['photo'])
def handle_photo(message):
    bot.reply_to(message, "اختر فلتر التوضيح المطلوب للصورة:", reply_markup=build_photo_keyboard())

@bot.message_handler(content_types=['document'])
def handle_image_doc(message):
    if message.document.mime_type and message.document.mime_type.startswith("image/"):
        bot.reply_to(message, "اختر فلتر التوضيح المطلوب للصورة الأصلية:", reply_markup=build_photo_keyboard())

@bot.callback_query_handler(func=lambda call: call.data.startswith("img_"))
def process_photo(call):
    effect = call.data.split("_")[1]
    orig_msg = call.message.reply_to_message

    if not orig_msg or (not orig_msg.photo and not orig_msg.document):
        bot.answer_callback_query(call.id, "انتهت صلاحية الرسالة، أرسل الصورة مجدداً.")
        return

    # سلسلة فلاتر متعددة المراحل:
    # 1. مضاعفة الدقة بخوارزمية Lanczos
    # 2. إزالة غباش الضغط (hqdn3d)
    # 3. إبراز التفاصيل الدقيقة والملامح (unsharp مزدوج: حدة دقيقة + تباين موضعي Clarity)
    # 4. ضبط المنحنيات والحيوية (curves + vibrance)
    effects_map = {
        "superhd": (
            "Super HD ✨",
            "scale=iw*2:-1:flags=lanczos,"
            "hqdn3d=1.8:1.8:4:4,"
            "unsharp=3:3:1.15:3:3:0.0,"
            "unsharp=13:13:0.35:13:13:0.0,"
            "curves=all='0/0 0.25/0.23 0.75/0.78 1/1',"
            "vibrance=intensity=0.18"
        ),
        "vivid4k": (
            "Vivid 4K 💎",
            "scale=iw*2:-1:flags=lanczos,"
            "hqdn3d=1.5:1.5:3:3,"
            "unsharp=3:3:1.25:3:3:0.0,"
            "unsharp=13:13:0.42:13:13:0.0,"
            "curves=all='0/0 0.22/0.19 0.78/0.82 1/1',"
            "vibrance=intensity=0.35,"
            "eq=saturation=1.12:brightness=0.01"
        ),
        "dramatic": (
            "Dramatic 🎬",
            "scale=iw*2:-1:flags=lanczos,"
            "hqdn3d=1.5:1.5:4:4,"
            "unsharp=5:5:0.95:5:5:0.0,"
            "curves=all='0/0 0.25/0.20 0.75/0.80 1/1',"
            "eq=contrast=1.14:saturation=0.90"
        ),
        "glow": (
            "Soft Glow 🌟",
            "scale=iw*2:-1:flags=lanczos,"
            "hqdn3d=2.2:2.2:5:5,"
            "unsharp=3:3:0.85:3:3:0.0,"
            "curves=all='0/0.02 0.5/0.53 1/1',"
            "vibrance=intensity=0.22"
        )
    }

    label_text, vf_filter = effects_map.get(effect, effects_map["superhd"])
    bot.edit_message_text(
        f"✨ جاري توضيح الصورة بفلتر **{label_text}**...",
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        parse_mode="Markdown"
    )

    file_id = orig_msg.photo[-1].file_id if orig_msg.photo else orig_msg.document.file_id
    in_img = f"in_{file_id}.jpg"
    out_img = f"out_{effect}_{file_id}.png"

    try:
        file_info = bot.get_file(file_id)
        downloaded = bot.download_file(file_info.file_path)
        with open(in_img, 'wb') as f:
            f.write(downloaded)

        cmd = ["ffmpeg", "-y", "-i", in_img, "-vf", vf_filter, out_img]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        with open(out_img, 'rb') as img_file:
            bot.send_photo(
                call.message.chat.id,
                img_file,
                caption=f"✅ تم التوضيح بفلتر **{label_text}**!\nبواسطة **سيرف | SERV** 🌴",
                parse_mode="Markdown",
                reply_to_message_id=orig_msg.message_id
            )
        bot.delete_message(call.message.chat.id, call.message.message_id)

    except Exception:
        bot.edit_message_text("❌ تعذرت معالجة الصورة، حاول مرة أخرى.", chat_id=call.message.chat.id, message_id=call.message.message_id)
    finally:
        for p in [in_img, out_img]:
            if os.path.exists(p):
                os.remove(p)

# ================= معالجة الفيديوهات (60/120 فريم + 4K) =================
@bot.message_handler(content_types=['video'])
def handle_video(message):
    duration = message.video.duration
    if duration > MAX_DURATION:
        bot.reply_to(
            message,
            f"⚠️ مدة الفيديو ({duration} ثانية) تتجاوز الحد المسموح ({MAX_DURATION} ثانية)."
        )
        return

    markup = InlineKeyboardMarkup()
    markup.row(
        InlineKeyboardButton("60 فريم ⚡", callback_data="vid_60"),
        InlineKeyboardButton("رفع الدقة 4K 💎", callback_data="vid_4k")
    )
    markup.row(
        InlineKeyboardButton("60 فريم + 4K 👑", callback_data="vid_604k"),
        InlineKeyboardButton("120 فريم 🔥", callback_data="vid_120")
    )
    bot.reply_to(message, "اختر نوع التحسين المطلوب للمقطع:", reply_markup=markup)

@bot.callback_query_handler(func=lambda call: call.data.startswith("vid_"))
def process_video(call):
    mode = call.data.split("_")[1]
    video_msg = call.message.reply_to_message

    if not video_msg or not video_msg.video:
        bot.answer_callback_query(call.id, "انتهت صلاحية الرسالة، أرسل الفيديو مجدداً.")
        return

    if mode in ["4k", "604k", "120"] and video_msg.video.duration > MAX_DURATION_4K:
        bot.answer_callback_query(
            call.id,
            f"⚠️ هذا الخيار متاح للمقاطع حتى {MAX_DURATION_4K} ثوانٍ فقط.",
            show_alert=True
        )
        return

    labels = {
        "60": "60 فريم ⚡",
        "4k": "رفع الدقة 4K (2160p) 💎",
        "604k": "60 فريم + 4K 👑",
        "120": "120 فريم 🔥"
    }
    label_text = labels.get(mode, mode)

    bot.edit_message_text(
        f"⚡ جاري تنفيذ **{label_text}**...",
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        parse_mode="Markdown"
    )

    file_id = video_msg.video.file_id
    input_path = f"in_{file_id}.mp4"
    output_path = f"out_{mode}_{file_id}.mp4"

    upscale_4k = "scale='if(gt(iw,ih),3840,2160)':'if(gt(iw,ih),2160,3840)':flags=lanczos,unsharp=5:5:0.45:5:5:0.0"

    if mode == "4k":
        vf_chain = f"{upscale_4k},setsar=1"
    elif mode == "60":
        vf_chain = "minterpolate=fps=60:mi_mode=blend,setsar=1"
    elif mode == "604k":
        vf_chain = f"minterpolate=fps=60:mi_mode=blend,{upscale_4k},setsar=1"
    elif mode == "120":
        vf_chain = "minterpolate=fps=120:mi_mode=blend,setsar=1"

    try:
        file_info = bot.get_file(file_id)
        downloaded_file = bot.download_file(file_info.file_path)
        with open(input_path, 'wb') as f:
            f.write(downloaded_file)

        cmd = [
            "ffmpeg", "-y", "-threads", "2", "-i", input_path,
            "-vf", vf_chain,
            "-c:v", "libx264", "-preset", "ultrafast", "-tune", "fastdecode", "-crf", "21",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            "-c:a", "copy", output_path
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        with open(output_path, 'rb') as video_file:
            if mode in ["4k", "604k"]:
                bot.send_document(
                    call.message.chat.id,
                    video_file,
                    caption=f"✅ تم رفع الدقة إلى **{label_text}** بدون ضغط!\nاحفظه في الصور وسيظهر 4K 💎\nبواسطة **سيرف | SERV** 🌴",
                    parse_mode="Markdown",
                    reply_to_message_id=video_msg.message_id
                )
            else:
                bot.send_video(
                    call.message.chat.id,
                    video_file,
                    caption=f"✅ تم تطبيق **{label_text}** بنجاح!\nبواسطة **سيرف | SERV** 🌴",
                    parse_mode="Markdown",
                    reply_to_message_id=video_msg.message_id,
                    supports_streaming=True
                )
        bot.delete_message(call.message.chat.id, call.message.message_id)

    except Exception:
        bot.edit_message_text(
            "❌ تعذرت المعالجة، جرب مقطعاً أقصر.",
            chat_id=call.message.chat.id,
            message_id=call.message.message_id
        )
    finally:
        for path in [input_path, output_path]:
            if os.path.exists(path):
                os.remove(path)

if __name__ == "__main__":
    threading.Thread(target=run_health_server, daemon=True).start()
    time.sleep(12)
    bot.remove_webhook()
    print("بوت سيرف Super HD & 4K يعمل الآن...")
    bot.infinity_polling(skip_pending=True)
