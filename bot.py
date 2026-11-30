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

class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"SERV FPS Bot is running!")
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
        "أهلاً بك في بوت رفع الفريمات المجاني من **سيرف | SERV** 🌴\n\n"
        f"أرسل أي مقطع فيديو (بحد أقصى {MAX_DURATION} ثانية) وسأحوله لك إلى **60** أو **120 فريم** مجاناً!",
        parse_mode="Markdown"
    )

@bot.message_handler(content_types=['video'])
def handle_video(message):
    duration = message.video.duration
    if duration > MAX_DURATION:
        bot.reply_to(
            message,
            f"⚠️ مدة الفيديو ({duration} ثانية) تتجاوز الحد المجاني ({MAX_DURATION} ثانية).\n"
            "قص المقطع وأرسله مرة أخرى."
        )
        return

    markup = InlineKeyboardMarkup()
    markup.row(
        InlineKeyboardButton("تحويل إلى 60 فريم ✨", callback_data="fps_60"),
        InlineKeyboardButton("تحويل إلى 120 فريم 🔥", callback_data="fps_120")
    )
    bot.reply_to(message, "اختر دقة الفريمات المطلوبة:", reply_markup=markup)

@bot.callback_query_handler(func=lambda call: call.data.startswith("fps_"))
def process_fps(call):
    target_fps = call.data.split("_")[1]
    video_msg = call.message.reply_to_message

    if not video_msg or not video_msg.video:
        bot.answer_callback_query(call.id, "انتهت صلاحية الرسالة، أرسل الفيديو مجدداً.")
        return

    bot.edit_message_text(
        f"⏳ جاري رفع الفريمات إلى {target_fps}fps مجاناً...\nقد يستغرق الأمر من 20 إلى 60 ثانية.",
        chat_id=call.message.chat.id,
        message_id=call.message.message_id
    )

    file_id = video_msg.video.file_id
    input_path = f"in_{file_id}.mp4"
    output_path = f"out_{target_fps}_{file_id}.mp4"

    try:
        file_info = bot.get_file(file_id)
        downloaded_file = bot.download_file(file_info.file_path)
        with open(input_path, 'wb') as f:
            f.write(downloaded_file)

        cmd = [
            "ffmpeg", "-y", "-threads", "1", "-i", input_path,
            "-vf", f"scale='min(720,iw)':-2,minterpolate=fps={target_fps}:mi_mode=mci:mc_mode=aobmc:me_mode=bidir:vsbmc=1",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
            "-c:a", "copy", output_path
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        with open(output_path, 'rb') as video_file:
            bot.send_video(
                call.message.chat.id,
                video_file,
                caption=f"✅ تم التحويل إلى **{target_fps} فريم** بنجاح!\nبواسطة **سيرف | SERV**",
                parse_mode="Markdown",
                reply_to_message_id=video_msg.message_id
            )
        bot.delete_message(call.message.chat.id, call.message.message_id)

    except Exception as e:
        bot.edit_message_text(
            "❌ حدث خطأ أثناء المعالجة (قد يكون المقطع ثقيلاً على السيرفر المجاني)، جرب مقطعاً أقصر.",
            chat_id=call.message.chat.id,
            message_id=call.message.message_id
        )
    finally:
        for path in [input_path, output_path]:
            if os.path.exists(path):
                os.remove(path)

if __name__ == "__main__":
    threading.Thread(target=run_health_server, daemon=True).start()
    bot.remove_webhook()
    time.sleep(1)
    print("البوت يعمل الآن...")
    bot.infinity_polling(skip_pending=True)
