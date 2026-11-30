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
MAX_DURATION_120 = 10

class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"SERV Fast 1080p Bot is running!")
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
        "أهلاً بك في بوت **سيرف | SERV** لرفع الفريمات وتحسين الجودة 🌴\n\n"
        f"أرسل أي مقطع فيديو (بحد أقصى {MAX_DURATION} ثانية) واختر المعالجة المطلوبة:\n"
        "• **60 فريم ⚡** (سلاسة حركة طبيعية)\n"
        "• **تحسين الجودة HDR 🎨** (وضوح وتوازن إضاءة)\n"
        "• **60 فريم + HDR 👑** (الجودة الكاملة)\n"
        f"• **120 فريم 🔥** (للمقاطع حتى {MAX_DURATION_120} ثوانٍ)",
        parse_mode="Markdown"
    )

@bot.message_handler(content_types=['video'])
def handle_video(message):
    duration = message.video.duration
    if duration > MAX_DURATION:
        bot.reply_to(
            message,
            f"⚠️ مدة الفيديو ({duration} ثانية) تتجاوز الحد المسموح ({MAX_DURATION} ثانية).\n"
            "قص المقطع وأرسله مرة أخرى."
        )
        return

    markup = InlineKeyboardMarkup()
    markup.row(
        InlineKeyboardButton("60 فريم ⚡", callback_data="mode_60"),
        InlineKeyboardButton("تحسين الجودة HDR 🎨", callback_data="mode_hdr")
    )
    markup.row(
        InlineKeyboardButton("60 فريم + HDR 👑", callback_data="mode_60hdr"),
        InlineKeyboardButton("120 فريم 🔥", callback_data="mode_120")
    )
    bot.reply_to(message, "اختر نوع التحسين المطلوب للمقطع:", reply_markup=markup)

@bot.callback_query_handler(func=lambda call: call.data.startswith("mode_"))
def process_video(call):
    mode = call.data.split("_")[1]
    video_msg = call.message.reply_to_message

    if not video_msg or not video_msg.video:
        bot.answer_callback_query(call.id, "انتهت صلاحية الرسالة، أرسل الفيديو مجدداً.")
        return

    if mode == "120" and video_msg.video.duration > MAX_DURATION_120:
        bot.answer_callback_query(
            call.id,
            f"⚠️ خيار 120 فريم متاح للمقاطع حتى {MAX_DURATION_120} ثوانٍ فقط.",
            show_alert=True
        )
        return

    labels = {
        "60": "60 فريم ⚡",
        "hdr": "تحسين الجودة HDR 🎨",
        "60hdr": "60 فريم + تحسين HDR 👑",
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

    # فلتر تحسين جودة متوازن يبرز التفاصيل في الليل والنهار بدون تعتيم
    hdr_filter = "hqdn3d=1.2:1.2:4:4,unsharp=5:5:0.45:5:5:0.0,eq=gamma=1.06:contrast=1.04:saturation=1.10"

    if mode == "hdr":
        vf_chain = f"{hdr_filter},setsar=1"
    elif mode == "60":
        vf_chain = "minterpolate=fps=60:mi_mode=blend,setsar=1"
    elif mode == "60hdr":
        vf_chain = f"minterpolate=fps=60:mi_mode=blend,{hdr_filter},setsar=1"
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
    print("البوت المعدّل يعمل الآن...")
    bot.infinity_polling(skip_pending=True)
