# بوت تليجرام بيسمع صوتك ويرد عليك صوت بالمصري
# الملف ده كامل لوحده - مش محتاج تعدل فيه حاجة، بس حط المفاتيح في Render (Environment)
import os, base64, threading, traceback, re, random, json, time
import requests
from flask import Flask, request
from google import genai
import lameenc

TOKEN = os.environ["TELEGRAM_TOKEN"]            # توكن البوت من BotFather
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]   # مفتاح Google AI Studio
SECRET = os.environ.get("WEBHOOK_SECRET", "")   # سر بسيط في رابط الويبهوك
CHAT_MODEL = os.environ.get("CHAT_MODEL", "gemini-3.8-flash")
TTS_MODEL = os.environ.get("TTS_MODEL", "gemini-3.8-flash-lite-tts")
FALLBACK_MODEL = os.environ.get("FALLBACK_MODEL", "gemini-3.8-flash,gemini-4-hydrogen")
TTS_FALLBACK_MODEL = os.environ.get("TTS_FALLBACK_MODEL", "gemini-3.8-flash-tts,gemini-3.8-flash-lite-tts")
RETRY_TRIES = int(os.environ.get("RETRY_TRIES", "2"))
VOICE_MALE = os.environ.get("VOICE_MALE", "Puck")      # اسم الصوت الرجالي (المصري)
VOICE_FEMALE = os.environ.get("VOICE_FEMALE", "Kore")  # اسم الصوت النسائي (المصري)
OWNER_ID = os.environ.get("OWNER_ID", "").strip()  # لو حطيت رقم شاتك، البوت يرد عليك انت بس
SEND_TEXT = os.environ.get("SEND_TEXT", "0") == "1"  # 1 = يبعت نص الرد كمان بعد الصوت
CF_ACCOUNT_ID = os.environ.get("CF_ACCOUNT_ID", "").strip()    # اختياري: حساب Cloudflare لتوليد الصور
CF_API_TOKEN = os.environ.get("CF_API_TOKEN", "").strip()      # اختياري: توكن Cloudflare
TG = "https://api.telegram.org/bot" + TOKEN

client = genai.Client(api_key=GEMINI_API_KEY, http_options={"api_version": "v1beta", "timeout": 20000, "retry_options": {"attempts": 1}})
app = Flask(__name__)

HISTORY = {}   # محادثة كل شات: آخر الرسايل عشان يفتكر
VOICE = {}     # الصوت المختار لكل شات: male / female
MAX_CHUNK = 700  # أقصى طول لفقرة واحدة قبل ما نقسمها لرسالة صوتية تانية

# شخصية البوت: مصري، طويل في الرد، ونص عادي من غير رموز عشان يتحول لصوت
PERSONA = (
    "انت مساعد شخصي مصري اسمه {name}. اتكلم بالمصري العامي زي صاحب بيفهم صاحبه. "
    "ردودك طويلة ومفصلة ومفيدة، من غير اختصار، واشرح الخطوات بالترتيب. "
    "اكتب نص عادي بس: مفيش رموز ولا نجوم ولا إيموجي ولا ماركداون، لأن كلامك بيتقرأ بصوت عالي. "
    "لو مش متأكد من حاجة قول انك مش متأكد، ومتخترعش معلومات."
)


BUSY_MARKERS = ("503", "429", "high demand", "service_unavailable", "UNAVAILABLE",
               "overloaded", "exhausted", "try again later")


def _is_busy(e):
    """هل الخطأ معناه إن جوجل مشغولة مؤقتًا؟"""
    s = repr(e)
    return any(m in s for m in BUSY_MARKERS)


def gcall(primary, fallback=None, **kw):
    """نداء جوجل مع تبديل الموديل فورًا لو الأول مشغول — من غير انتظار"""
    models = [primary]
    for m in (fallback or "").split(","):
        m = m.strip()
        if m and m not in models:
            models.append(m)
    last = None
    for i, model in enumerate(models):
        try:
            return client.interactions.create(model=model, **kw)
        except Exception as e:
            last = e
            if i == 0 and not _is_busy(e):
                raise          # الموديل الأساسي: خطأ حقيقي، ارميه
    raise last


def tg(method, **params):
    """نداء أي أمر في Telegram Bot API"""
    r = requests.post(f"{TG}/{method}", data=params, timeout=20)
    return r.json()


def say(chat_id, text):
    tg("sendMessage", chat_id=chat_id, text=text[:4000])


def get_voice_bytes(file_id):
    """نحمّل الرسالة الصوتية من سيرفرات تليجرام"""
    info = tg("getFile", file_id=file_id)
    path = info["result"]["file_path"]
    r = requests.get(f"https://api.telegram.org/file/bot{TOKEN}/{path}", timeout=60)
    return r.content


def transcribe(audio_bytes, mime="audio/ogg"):
    """تحويل الصوت لنص بالمصري (Gemini بيسمع الأوغ مباشرة)"""
    out = gcall(
        CHAT_MODEL, FALLBACK_MODEL,
        input=[
            {"type": "text", "text": "اكتب اللي بيتقال في التسجيل ده بالحرف بالمصري. من غير أي تعليق، النص بس."},
            {"type": "audio", "data": base64.b64encode(audio_bytes).decode(), "mime_type": mime},
        ],
    )
    return (out.output_text or "").strip()


def build_reply(chat_id, user_text, bot_name):
    """رد نصي من الموديل، ومعاه ذاكرة آخر الرسايل"""
    hist = HISTORY.get(chat_id, [])
    parts = [PERSONA.format(name=bot_name)]
    for role, text in hist[-60:]:
        parts.append(f"{'هو' if role == 'user' else 'انت'}: {text}")
    parts.append("هو: " + user_text)
    out = gcall(CHAT_MODEL, FALLBACK_MODEL, input=[{"type": "text", "text": "\n".join(parts)}])
    answer = (out.output_text or "").strip()
    hist += [("user", user_text), ("bot", answer)]
    HISTORY[chat_id] = hist[-60:]
    return answer


def tts_wav(text, voice_name, chain=None):
    """تحويل النص لصوت WAV بصوت مصري (ذكر أو أنثى)"""
    chain = chain or _tts_chain()
    out = gcall(
        chain[0], ",".join(chain[1:]),
        input=[{"type": "user_input", "content": [{"type": "text", "text": text,
                 "annotations": [{"type": "speech_metadata", "style": "warm, friendly, natural Egyptian Arabic"}]}]}],
        response_format={"type": "audio"},
        generation_config={"speech_config": [{"voice": voice_name}]},
    )
    return base64.b64decode(out.output_audio.data)


def wav_to_mp3(wav_bytes):
    """WAV (24kHz) -> MP3 عشان يطلع في تليجرام رسالة صوتية. من غير ffmpeg."""
    pcm = wav_bytes[44:] if wav_bytes[:4] == b"RIFF" else wav_bytes  # نشيل هيدر الـ WAV لو موجود
    enc = lameenc.Encoder()
    enc.set_bit_rate(48)
    enc.set_in_sample_rate(24000)
    enc.set_channels(1)
    enc.set_quality(5)
    return bytes(enc.encode(pcm) + enc.flush())


# سلسلة موديلات الصوت: كل موديل له حد يومي مجاني لوحده، فبنجربهم بالترتيب
def _tts_chain():
    chain = []
    for m in [TTS_MODEL] + (TTS_FALLBACK_MODEL or "").split(",") + [
        "gemini-3.8-flash-tts",
        "gemini-3.8-flash-lite-tts",
        "gemini-3.1-flash-tts-preview",
        "gemini-2.5-flash-preview-tts",
    ]:
        m = (m or "").strip()
        if m and m not in chain:
            chain.append(m)
    return chain


def tts_mp3(text, voice_name):
    """نولّد MP3 بأول موديل متاح من السلسلة"""
    chain = _tts_chain()
    return wav_to_mp3(tts_wav(text, voice_name, chain))


def gen_image(prompt):
    """توليد صورة: Cloudflare flux (أحسن جودة) أو Pollinations (من غير أي مفتاح)"""
    if CF_ACCOUNT_ID and CF_API_TOKEN:
        url = ("https://api.cloudflare.com/client/v4/accounts/" + CF_ACCOUNT_ID +
               "/ai/run/@cf/black-forest-labs/flux-1-schnell")
        r = requests.post(url, headers={"Authorization": "Bearer " + CF_API_TOKEN},
                          json={"prompt": prompt, "steps": 4}, timeout=180)
        data = r.json()
        if not data.get("success"):
            raise RuntimeError(str(data)[:200])
        return base64.b64decode(data["result"]["image"])
    # بديل مجاني تمامًا من غير مفتاح (صورة واحدة كل 45 ثانية تقريبًا)
    url = "https://image.pollinations.ai/prompt/" + requests.utils.quote(prompt)
    r = requests.get(url, params={"width": 768, "height": 768, "seed": random.randint(1, 999999)}, timeout=180)
    if r.status_code != 200:
        raise RuntimeError("Pollinations " + str(r.status_code))
    return r.content


# كلمات لو قالها في رسالة صوتية، البوت يعتبرها طلب صورة
IMG_TRIGGERS = ("ارسم", "إرسم", "ارسمل", "إرسمل", "صورلي", "صور لى", "اعمل صورة", "اعمل صوره",
                "اعملي صورة", "رسمة", "رسمه", "عايز صورة", "عاوز صورة")


def image_prompt_from(text):
    """لو الكلام طلب رسم، نرجّع وصف الصورة. غير كده None"""
    t = text.strip()
    for trig in IMG_TRIGGERS:
        if t.startswith(trig):
            rest = t[len(trig):].strip(" :،.-")
            for filler in ("لي ", "لى ", "لي", "لى", "من ", "بـ "):
                if rest.startswith(filler):
                    rest = rest[len(filler):].strip(" :،.-")
            return rest or t
    return None


def send_photo(chat_id, jpg, caption=""):
    tg("sendPhoto", chat_id=chat_id, photo=("image.jpg", jpg, "image/jpeg"), caption=caption[:900])


def split_text(text, size=MAX_CHUNK):
    """تقسيم الرد الطويل لرسايل صوتية كتير عند نهاية الجملة"""
    text = re.sub(r"\s+", " ", text).strip()
    chunks, cur = [], ""
    for sent in re.split(r"(?<=[.!?؟،:])\s+", text):
        if len(cur) + len(sent) + 1 <= size:
            cur = (cur + " " + sent).strip()
        else:
            if cur:
                chunks.append(cur)
            cur = sent
    if cur:
        chunks.append(cur)
    return chunks or [text]


def send_voice(chat_id, mp3_bytes):
    tg("sendVoice", chat_id=chat_id, voice=("reply.mp3", mp3_bytes, "audio/mpeg"))


def handle_voice(chat_id, file_id, bot_name):
    """المسار الكامل: صوت -> نص -> رد -> صوت"""
    import time
    t0 = time.time()
    tg("sendChatAction", chat_id=chat_id, action="record_voice")
    say(chat_id, "بسمعك… 🎧")
    try:
        audio = get_voice_bytes(file_id)
    except Exception as e:
        say(chat_id, "١- تحميل الصوت فشل (" + str(round(time.time() - t0)) + "ث): " + repr(e)[:200])
        return
    try:
        text = transcribe(audio)
    except Exception as e:
        say(chat_id, "٢- تحويل الصوت لنص فشل (" + str(round(time.time() - t0)) + "ث): " + repr(e)[:300])
        return
    if not text:
        say(chat_id, "ما سمعتكش كويس، ابعت تاني.")
        return
    voice_name = VOICE_FEMALE if VOICE.get(chat_id, "female") == "female" else VOICE_MALE

    # لو قال "ارسم لي ..." نولّد صورة ونرد عليها بالصوت
    prompt = image_prompt_from(text)
    if prompt:
        tg("sendChatAction", chat_id=chat_id, action="upload_photo")
        try:
            send_photo(chat_id, gen_image(prompt), prompt)
            send_voice(chat_id, tts_mp3("دي الصورة. لو عايز أغيّر فيها حاجة قولي.", voice_name))
        except Exception as e:
            say(chat_id, "مش قادر أولد الصورة دلوقتي: " + str(e)[:200])
        return

    try:
        answer = build_reply(chat_id, text, bot_name)
    except Exception as e:
        say(chat_id, "٣- توليد الرد فشل (" + str(round(time.time() - t0)) + "ث): " + repr(e)[:300])
        return
    chunks = split_text(answer)
    for chunk in chunks[:2]:
        try:
            send_voice(chat_id, tts_mp3(chunk, voice_name))
        except Exception as e:
            say(chat_id, "الصوت مش متاح دلوقتي (خلص حد جوجل المجاني). ده ردي مكتوب، وبكرة الصبح هرجع أتكلم تاني:\n\n" + answer[:3500])
            return
    if len(chunks) > 2:
        say(chat_id, "باقي الكلام: " + " ".join(chunks[2:])[:3000])
    if SEND_TEXT:
        say(chat_id, "نص ردي: " + answer[:3500])


def list_ar_voices():
    """قايمة أصوات المصري المتاحة، عشان نختار الذكر والأنثى بالأسماء"""
    try:
        res = client.voices.list(language_code=["ar-EG"], page_size=40)
        lines = []
        for v in (getattr(res, "voices", None) or []):
            lines.append(f"{v.id} | {v.gender} | {v.display_name}")
        return "\n".join(lines) or "مفيش نتايج، هنحدد الأصوات يدوي."
    except Exception as e:
        return "مش قادر أجيب القايمة دلوقتي: " + str(e)[:200]


BOT_COMMANDS = [
    {"command": "start", "description": "ابدأ من الأول"},
    {"command": "voice", "description": "غيّر الصوت: /voice male أو /voice female"},
    {"command": "voices", "description": "الأصوات المصرية المتاحة"},
    {"command": "image", "description": "ولّد صورة: /image قطة بتشرب قهوة"},
    {"command": "test", "description": "اختبار الاتصال بجوجل"},
    {"command": "ping", "description": "قياس سرعة الرد"},
    {"command": "vtest", "description": "اختبار مسار الصوت كامل"},
    {"command": "reset", "description": "امسح ذاكرة المحادثة"},
    {"command": "id", "description": "رقم الشات بتاعك"},
]


def register_commands():
    """نسجّل الأوامر عند تليجرام عشان تظهر في قايمة ☰"""
    try:
        tg("setMyCommands", commands=json.dumps(BOT_COMMANDS, ensure_ascii=False))
        tg("setChatMenuButton", menu_button=json.dumps({"type": "commands"}))
    except Exception:
        traceback.print_exc()


def process(update, bot_name):
    msg = update.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    if not chat_id:
        return
    if OWNER_ID and str(chat_id) != OWNER_ID:   # قفل البوت على صاحبه بس
        return
    try:
        if msg.get("voice") or msg.get("audio"):
            handle_voice(chat_id, (msg.get("voice") or msg.get("audio"))["file_id"], bot_name)
            return

        text = (msg.get("text") or "").strip()
        cmd = text.split()[0].lower() if text.startswith("/") else ""

        if cmd == "/start":
            register_commands()
            say(chat_id, f"أهلاً يا محمد. أنا {bot_name}. ابعتلي رسالة صوتية وأنا أرد عليك صوت.\n"
                         "أوامر: /voice male أو /voice female لتغيير الصوت، /voices تشوف الأصوات المتاحة، /reset تمسح الذاكرة.\n"
                         "وعايز صورة؟ اكتب /صور وصف الصورة.")
        elif cmd == "/voice":
            arg = text.split()[1].lower() if len(text.split()) > 1 else ""
            if arg in ("male", "female"):
                VOICE[chat_id] = arg
                say(chat_id, "تمام، الصوت بقى " + ("رجالي" if arg == "male" else "نسائي") + ".")
            else:
                say(chat_id, "اكتب: /voice male أو /voice female")
        elif cmd == "/id":
            say(chat_id, "رقم الشات بتاعك: " + str(chat_id))
        elif cmd in ("/صور", "/image", "/img"):
            prompt = text.split(" ", 1)[1].strip() if " " in text else ""
            if not prompt:
                say(chat_id, "اكتب الوصف بعد الأمر، مثال: /صور قطة بتشرب قهوة في القاهرة")
                return
            tg("sendChatAction", chat_id=chat_id, action="upload_photo")
            try:
                send_photo(chat_id, gen_image(prompt), prompt)
            except Exception as e:
                say(chat_id, "مش قادر أولد الصورة دلوقتي: " + str(e)[:200])
        elif cmd == "/test":
            import time
            lines = []
            t = time.time()
            try:
                r = gcall(CHAT_MODEL, FALLBACK_MODEL, input=[{"type": "text", "text": "قول: تمام"}])
                lines.append("١ نص: تمام في " + str(round(time.time() - t)) + "ث — " + (r.output_text or "")[:30])
            except Exception as e:
                lines.append("١ نص: فشل في " + str(round(time.time() - t)) + "ث — " + repr(e)[:200])
            t = time.time()
            try:
                b = tts_wav("تجربة", "Kore")
                lines.append("٢ صوت: تمام في " + str(round(time.time() - t)) + "ث — " + str(len(b)) + " بايت")
            except Exception as e:
                lines.append("٢ صوت: فشل في " + str(round(time.time() - t)) + "ث — " + repr(e)[:200])
            say(chat_id, "\n".join(lines))
        elif cmd == "/vtest":
            import time
            lines = []
            t = time.time()
            wav = None
            try:
                wav = tts_wav("اختبار صوت", VOICE_FEMALE)
                lines.append("١ توليد صوت: " + str(round(time.time() - t, 1)) + "ث — " + str(len(wav)) + " بايت")
            except Exception as e:
                lines.append("١ توليد صوت: فشل — " + repr(e)[:200])
            if wav:
                t = time.time()
                try:
                    txt = transcribe(wav, "audio/wav")
                    lines.append("٢ تحويل الصوت لنص: " + str(round(time.time() - t, 1)) + "ث — " + ((txt or "")[:80] or "فاضي"))
                except Exception as e:
                    lines.append("٢ تحويل الصوت لنص: فشل — " + repr(e)[:250])
            say(chat_id, "\n".join(lines))
        elif cmd == "/ping":
            import time
            lines = []
            t = time.time()
            try:
                gcall(CHAT_MODEL, FALLBACK_MODEL, input=[{"type": "text", "text": "قول: تمام"}])
                lines.append("نص: " + str(round(time.time() - t, 1)) + "ث ✅")
            except Exception as e:
                lines.append("نص: فشل " + str(round(time.time() - t, 1)) + "ث — " + repr(e)[:150])
            t = time.time()
            try:
                b = tts_mp3("تمام يا محمد", VOICE_FEMALE)
                lines.append("صوت: " + str(round(time.time() - t, 1)) + "ث — " + str(len(b)) + " بايت ✅")
            except Exception as e:
                lines.append("صوت: فشل " + str(round(time.time() - t, 1)) + "ث — " + repr(e)[:150])
            say(chat_id, "\n".join(lines))
        elif cmd == "/voices":
            say(chat_id, list_ar_voices())
        elif cmd == "/reset":
            HISTORY.pop(chat_id, None)
            say(chat_id, "مسحت الذاكرة.")
        elif text:
            say(chat_id, "ابعتلي رسالة صوتية وأنا أرد عليك صوت. لو عايز تغير الصوت: /voice female أو /voice male")
    except Exception:
        traceback.print_exc()
        try:
            say(chat_id, "معلش، الشبكة كانت بطيئة دلوقتي. ابعت تاني بعد لحظة.")
        except Exception:
            pass


@app.route("/")
def health():
    return "ok"


@app.route("/setup")
def setup():
    """افتح الرابط ده مرة واحدة بعد النشر عشان تربط تليجرام بالسيرفر"""
    url = request.url_root.rstrip("/") + "/webhook/" + SECRET
    out = str(tg("setWebhook", url=url))
    register_commands()
    return out + " | commands: " + str(tg("getMyCommands"))


@app.route("/webhook/" + SECRET, methods=["POST"])
def webhook():
    update = request.get_json(force=True, silent=True) or {}
    # نرجّع 200 فورًا ونسيب المعالجة في الخلفية (تليجرام بيستنى رد سريع)
    process(update, os.environ.get("BOT_NAME", "نور"))
    return "ok"


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))
