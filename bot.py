import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
import os
import time
import queue
import threading
import urllib.request
import fal_client
from http.server import HTTPServer, BaseHTTPRequestHandler

BOT_TOKEN = os.environ.get("BOT_TOKEN", "9138391163:AAHpGH7LyLBaktjS7sdSiQ3ytIxf0GalGqs")
FAL_KEY = os.environ.get("FAL_KEY", "")

bot = telebot.TeleBot(BOT_TOKEN)
task_queue = queue.Queue()
MAX_DURATION = 15

# ================= سيرفر الصحة =================
class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"SERV AI RIFE FPS Bot is running!")
    def log_message(self, format, *args):
        pass

def run_health_server():
    port = int(os.environ.get("PORT", 8080))
    server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
    server.serve_forever()

def auto_cleanup_worker():
    while True:
        time.sleep(3600)
        now = time.time()
        for fname in os.listdir("."):
            if fname.startswith(("in_", "out_")) and fname.endswith(".mp4"):
                if now - os.path.getmtime(fname) > 1800:
                    try:
                        os.remove(fname)
                    except Exception:
                        pass

# ================= عامل الطوابير ومعالجة RIFE AI =================
def queue_worker():
    while True:
        task = task_queue.get()
        try:
            execute_ai_task(task)
        except Exception as e:
            print(f"AI Queue Error: {e}")
        finally:
            task_queue.task_done()

def execute_ai_task(task):
    chat_id = task["chat_id"]
    status_msg_id = task["status_msg_id"]
    orig_msg_id = task["orig_msg_id"]
    user_id = task["user_id"]
    file_id = task["file_id"]
    mode = task["mode"]

    if not os.environ.get("FAL_KEY"):
        bot.edit_message_text(
            "⚠️ لم يتم إضافة مفتاح `FAL_KEY` في إعدادات Render بعد.",
            chat_id=chat_id, message_id=status_msg_id, parse_mode="Markdown"
        )
        return

    labels = {
        "60": "60 فريم AI حقيقي ⚡",
        "120": "120 فريم AI خارق 🔥",
        "slowmo": "حركة بطيئة سينمائية 0.5x 🐌"
    }
    label_text = labels.get(mode, "60 فريم AI ⚡")

    ts = int(time.time())
    input_path = f"in_{user_id}_{ts}.mp4"
    output_path = f"out_{mode}_{user_id}_{ts}.mp4"

    try:
        bot.edit_message_text(
            f"📥 جاري تجهيز المقطع وإرساله لمعالج الذكاء الاصطناعي...\n`▓▓▓░░░░░░░ 30%`",
            chat_id=chat_id, message_id=status_msg_id, parse_mode="Markdown"
        )

        file_info = bot.get_file(file_id)
        downloaded = bot.download_file(file_info.file_path)
        with open(input_path, "wb") as f:
            f.write(downloaded)

        # رفع الملف لسحابة Fal.ai للحصول على رابط مباشر سريع
        video_url = fal_client.upload_file(input_path)

        bot.edit_message_text(
            f"🧠 جاري توليد إطارات **{label_text}** عبر كرت الشاشة...\n`▓▓▓▓▓▓░░░░ 65%`",
            chat_id=chat_id, message_id=status_msg_id, parse_mode="Markdown"
        )

        # ضبط معاملات RIFE حسب الاختيار (مضاعفة الفريمات 2x أو 4x)
        if mode == "60":
            args = {
                "video_url": video_url,
                "num_frames": 2,
                "use_scene_detection": True,
                "use_calculated_fps": True
            }
        elif mode == "120":
            args = {
                "video_url": video_url,
                "num_frames": 4,
                "use_scene_detection": True,
                "use_calculated_fps": True
            }
        elif mode == "slowmo":
            args = {
                "video_url": video_url,
                "num_frames": 4,
                "fps": 60,
                "use_scene_detection": True,
                "use_calculated_fps": False
            }

        result = fal_client.subscribe(
            "fal-ai/rife/video",
            arguments=args,
            with_logs=False
        )

        out_video_url = result["video"]["url"]

        bot.edit_message_text(
            f"📤 اكتملت المعالجة! جاري إرسال المقطع...\n`▓▓▓▓▓▓▓▓▓▓ 100%`",
            chat_id=chat_id, message_id=status_msg_id, parse_mode="Markdown"
        )

        urllib.request.urlretrieve(out_video_url, output_path)

        with open(output_path, "rb") as video_file:
            bot.send_video(
                chat_id,
                video_file,
                caption=f"✅ تم التوليد بتقنية **RIFE AI — {label_text}**!\nبواسطة **سيرف | SERV** 🌴",
                parse_mode="Markdown",
                reply_to_message_id=orig_msg_id,
                supports_streaming=True
            )
        bot.delete_message(chat_id, status_msg_id)

    except Exception as e:
        print(f"RIFE AI Error: {e}")
        try:
            bot.edit_message_text(
                f"❌ تعذرت المعالجة عبر الذكاء الاصطناعي.\nتأكد من رصيد `FAL_KEY` أو جرب مقطعاً أقصر.",
                chat_id=chat_id, message_id=status_msg_id, parse_mode="Markdown"
            )
        except Exception:
            pass
    finally:
        for p in [input_path, output_path]:
            if os.path.exists(p):
                os.remove(p)

# ================= أوامر البوت واستقبال الفيديو =================
@bot.message_handler(commands=["start"])
def cmd_start(message):
    bot.reply_to(
        message,
        "أهلاً بك في بوت **سيرف | SERV** لرفع الفريمات بالذكاء الاصطناعي 🌴\n\n"
        f"أرسل أي مقطع فيديو (بحد أقصى {MAX_DURATION} ثانية) واختر:\n"
        "• **60 فريم AI ⚡** (توليد إطارات حقيقية بدون غباش)\n"
        "• **120 فريم AI 🔥** (نعومة قصوى 4x)\n"
        "• **حركة بطيئة 0.5x 🐌** (تبطيء سينمائي ناعم)",
        parse_mode="Markdown"
    )

@bot.message_handler(content_types=["video"])
def handle_video(message):
    if message.video.duration > MAX_DURATION:
        bot.reply_to(message, f"⚠️ مدة الفيديو ({message.video.duration}ث) تتجاوز الحد المسموح ({MAX_DURATION}ث).")
        return

    markup = InlineKeyboardMarkup()
    markup.row(
        InlineKeyboardButton("60 فريم AI ⚡", callback_data="fps_60"),
        InlineKeyboardButton("120 فريم AI 🔥", callback_data="fps_120")
    )
    markup.row(InlineKeyboardButton("حركة بطيئة سينمائية 0.5x 🐌", callback_data="fps_slowmo"))
    bot.reply_to(message, "اختر معدل الفريمات المطلوب بالذكاء الاصطناعي:", reply_markup=markup)

@bot.callback_query_handler(func=lambda call: call.data.startswith("fps_"))
def callback_fps(call):
    mode = call.data.split("_")[1]
    video_msg = call.message.reply_to_message
    if not video_msg or not video_msg.video:
        bot.answer_callback_query(call.id, "انتهت صلاحية الرسالة، أرسل الفيديو مجدداً.")
        return

    bot.delete_message(call.message.chat.id, call.message.message_id)
    q_pos = task_queue.qsize() + 1
    status_msg = bot.reply_to(
        video_msg,
        f"⏳ في الطابور (الترتيب: **{q_pos}**)...\n`▓░░░░░░░░░ 10%`",
        parse_mode="Markdown"
    )

    task_queue.put({
        "chat_id": video_msg.chat.id,
        "status_msg_id": status_msg.message_id,
        "orig_msg_id": video_msg.message_id,
        "user_id": video_msg.from_user.id,
        "file_id": video_msg.video.file_id,
        "mode": mode
    })

if __name__ == "__main__":
    threading.Thread(target=run_health_server, daemon=True).start()
    threading.Thread(target=queue_worker, daemon=True).start()
    threading.Thread(target=auto_cleanup_worker, daemon=True).start()
    time.sleep(12)
    bot.remove_webhook()
    print("بوت سيرف RIFE AI يعمل الآن...")
    bot.infinity_polling(skip_pending=True)
