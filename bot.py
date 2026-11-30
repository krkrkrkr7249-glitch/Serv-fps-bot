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

    if not video_msg or not video_msg.
