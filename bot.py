import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
import subprocess
import os
import time
import queue
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler

BOT_TOKEN = os.environ.get("BOT_TOKEN", "9138391163:AAHpGH7LyLBaktjS7sdSiQ3ytIxf0GalGqs")
bot = telebot.TeleBot(BOT_TOKEN)

task_queue = queue.Queue()
MAX_DURATION = 15

# ================= سيرفر الصحة =================
class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"SERV FPS Clean Bot is running!")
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

# ================= أدوات المعالجة والطابور =================
def get_video_duration(input_path):
    try:
        res = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", input_path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        return float(res.stdout.strip())
    except Exception:
        return 10.0

def build_progress_bar(percent):
    filled = int(percent // 10)
    return "▓" * filled + "░" * (10 - filled) + f" {percent}%"

def queue_worker():
    while True:
        task = task_queue.get()
        try:
            execute_video_task(task)
        except Exception as e:
            print(f"Queue Error: {e}")
        finally:
            task_queue.task_done()

def execute_video_task(task):
    chat_id = task["chat_id"]
    status_msg_id = task["status_msg_id"]
    orig_msg_id = task["orig_msg_id"]
    user_id = task["user_id"]
    file_id = task["file_id"]
    mode = task["mode"]

    labels = {
        "60": "60 فريم ⚡",
        "120": "120 فريم 🔥",
        "slowmo": "حركة بطيئة ناعمة 0.5x 🐌"
    }
    label_text = labels.get(mode, "60 فريم ⚡")

    ts = int(time.time())
    input_path = f"in_{user_id}_{ts}.mp4"
    output_path = f"out_{mode}_{user_id}_{ts}.mp4"

    try:
        bot.edit_message_text(
            f"📥 جاري تحميل المقطع...\n`{build_progress_bar(10)}`",
            chat_id=chat_id, message_id=status_msg_id, parse_mode="Markdown"
        )

        file_info = bot.get_file(file_id)
        downloaded = bot.download_file(file_info.file_path)
        with open(input_path, "wb") as f:
            f.write(downloaded)

        duration = get_video_duration(input_path)

        if mode == "60":
            vf_chain = "minterpolate=fps=60:mi_mode=blend,setsar=1"
            audio_args = ["-c:a", "copy"]
        elif mode == "120":
            vf_chain = "minterpolate=fps=120:mi_mode=blend,setsar=1"
            audio_args = ["-c:a", "copy"]
        elif mode == "slowmo":
            vf_chain = "minterpolate=fps=120:mi_mode=blend,setpts=2.0*PTS,setsar=1"
            audio_args = ["-af", "atempo=0.5"]

        cmd = [
            "ffmpeg", "-y", "-threads", "2", "-i", input_path,
            "-vf", vf_chain,
            "-c:v", "libx264", "-preset", "ultrafast", "-tune", "fastdecode", "-crf", "21",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            *audio_args, "-progress", "pipe:1", "-nostats", output_path
        ]

        process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        last_update = time.time()

        for line in process.stdout:
            if line.startswith("out_time_ms="):
                try:
                    out_ms = int(line.split("=")[1].strip())
                    current_sec = out_ms / 1_000_000.0
                    target_dur = duration * (2.0 if mode == "slowmo" else 1.0)
                    pct = min(95, max(15, int((current_sec / max(target_dur, 1)) * 100)))
                    if time.time() - last_update >= 3.0:
                        bot.edit_message_text(
                            f"⚡ جاري تطبيق **{label_text}**...\n`{build_progress_bar(pct)}`",
                            chat_id=chat_id, message_id=status_msg_id, parse_mode="Markdown"
                        )
                        last_update = time.time()
                except Exception:
                    pass

        process.wait()
        if process.returncode != 0:
            raise RuntimeError("FFmpeg error")

        bot.edit_message_text(
            f"📤 جاري إرسال المقطع الجاهز...\n`{build_progress_bar(100)}`",
            chat_id=chat_id, message_id=status_msg_id, parse_mode="Markdown"
        )

        with open(output_path, "rb") as video_file:
            bot.send_video(
                chat_id, video_file,
                caption=f"✅ تم تطبيق **{label_text}** بنجاح!\nبواسطة **سيرف | SERV** 🌴",
                parse_mode="Markdown",
                reply_to_message_id=orig_msg_id,
                supports_streaming=True
            )
        bot.delete_message(chat_id, status_msg_id)

    except Exception as e:
        print(f"Task Error: {e}")
        try:
            bot.edit_message_text(
                "❌ تعذرت معالجة المقطع، جرب مقطعاً أقصر.",
                chat_id=chat_id, message_id=status_msg_id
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
        "أهلاً بك في بوت **سيرف | SERV** لرفع الفريمات 🌴\n\n"
        f"أرسل أي مقطع فيديو (بحد أقصى {MAX_DURATION} ثانية) واختر:\n"
        "• **60 فريم ⚡** (سلاسة حركة فائقة)\n"
        "• **120 فريم 🔥** (نعومة قصوى)\n"
        "• **حركة بطيئة ناعمة 0.5x 🐌**",
        parse_mode="Markdown"
    )

@bot.message_handler(content_types=["video"])
def handle_video(message):
    if message.video.duration > MAX_DURATION:
        bot.reply_to(message, f"⚠️ مدة الفيديو ({message.video.duration}ث) تتجاوز الحد المسموح ({MAX_DURATION}ث).")
        return

    markup = InlineKeyboardMarkup()
    markup.row(
        InlineKeyboardButton("60 فريم ⚡", callback_data="fps_60"),
        InlineKeyboardButton("120 فريم 🔥", callback_data="fps_120")
    )
    markup.row(InlineKeyboardButton("حركة بطيئة ناعمة 0.5x 🐌", callback_data="fps_slowmo"))
    bot.reply_to(message, "اختر معدل الفريمات المطلوب للمقطع:", reply_markup=markup)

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
        f"⏳ تم وضع المقطع في الطابور (الترتيب: **{q_pos}**)...\n`{build_progress_bar(0)}`",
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
    print("بوت سيرف للفريمات (النسخة النظيفة) يعمل الآن...")
    bot.infinity_polling(skip_pending=True)
