"""
تطبيق حفظ القرآن (رواية ورش) - ملف واحد كامل
التثبيت:
    pip install "flet==0.28.3" anthropic faster-whisper
    (اختياري للتفريغ السحابي: pip install openai  +  OPENAI_API_KEY)
المفاتيح:
    export ANTHROPIC_API_KEY=sk-ant-...        # ويندوز: set ANTHROPIC_API_KEY=...
التشغيل:
    python itqan_warsh.py
يعتمد التطبيق على رواية ورش فقط، ويقرأ النص من warshData_v10.json (مجمع الملك فهد)
ويُحدَّد مساره بمتغير البيئة WARSH_JSON.
"""
import os, sys, subprocess, tempfile, re, json, random, time, difflib, datetime, math, threading, wave, urllib.request, io, base64, struct
import flet as ft

# ======================= بيانات المصحف والتشكيل =======================
_TASHKEEL = re.compile(r"[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED\u0640\u08D3-\u08FF\ufeff]")


def strip_tashkeel(s: str) -> str:
    """حذف التشكيل وعلامات الوقف فقط (يُبقي الحروف)."""
    return _TASHKEEL.sub("", s).replace("ٱ", "ا")


def normalize(s: str) -> str:
    """تطبيع للمقارنة: بدون تشكيل، توحيد الألفات والياء والتاء المربوطة، حروف عربية فقط."""
    s = strip_tashkeel(s)
    for a in "أإآ":
        s = s.replace(a, "ا")
    s = s.replace("ى", "ي").replace("ة", "ه")
    s = re.sub(r"[^\u0621-\u064A\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


BASMALA = "بسم الله الرحمن الرحيم"


# يبحث عن ملف النص بجوار البرنامج أولاً (مجلد KFGQPC داخل المشروع)، ثم في Documents
_APP_DIR = os.path.dirname(os.path.abspath(__file__))
_WARSH_CANDIDATES = [
    os.path.join(_APP_DIR, "KFGQPC", "warsh", "data", "warshData_v10.json"),
    os.path.expanduser("~/Documents/KFGQPC/warsh/data/warshData_v10.json"),
]
WARSH_JSON = os.getenv("WARSH_JSON") or next((c for c in _WARSH_CANDIDATES if os.path.isfile(c)), _WARSH_CANDIDATES[-1])


def load_quran(path=WARSH_JSON):
    """يقرأ warshData_v10.json (مجمع الملك فهد) -> {اسم السورة: [{n,text,clean,page,jozz}]}"""
    rows = json.load(open(path, encoding="utf-8"))
    out = {}
    for r in rows:
        name = strip_tashkeel(r["sura_name_ar"]).replace("سورة", "").strip()
        toks = r["aya_text"].replace("\xa0", " ").split()
        if toks and not normalize(toks[-1]):      # حذف رمز رقم الآية في آخر النص
            toks = toks[:-1]
        text = " ".join(toks)
        out.setdefault(name, []).append({"n": r["aya_no"], "text": text, "clean": normalize(text),
                                         "page": int(str(r["page"]).split("-")[0]), "jozz": r["jozz"]})
    return out


def strip_basmala(said: str, expected: str) -> str:
    """يحذف البسملة من أول التلاوة إن لم تكن جزءاً من النص المطلوب (تسامحاً مع أخطاء التفريغ)."""
    b, w, e = normalize(BASMALA).split(), said.split(), normalize(expected).split()
    if e[:2] == b[:2] or len(w) < len(b):
        return said
    sim = [difflib.SequenceMatcher(None, normalize(x), y).ratio() for x, y in zip(w[:4], b)]
    return " ".join(w[4:]) if len(sim) == 4 and sum(sim) / 4 >= 0.7 else said


def compare(expected: str, said: str):
    """مقارنة كلمة بكلمة بعد التطبيع. الفروق الإملائية الصغيرة (>=80%) تُتجاوز،
    والكلمة المشابهة جزئياً تنال درجة جزئية بدل صفر (يخفف أثر أخطاء التفريغ الآلي)."""
    e, s = normalize(expected).split(), normalize(said).split()
    sm = difflib.SequenceMatcher(None, e, s, autojunk=False)
    diffs, credit = [], 0.0
    for op, a1, a2, b1, b2 in sm.get_opcodes():
        ew, sw = e[a1:a2], s[b1:b2]
        if op == "equal":
            credit += len(ew); continue
        if op == "replace" and len(ew) == len(sw):
            rs = [difflib.SequenceMatcher(None, x, y).ratio() for x, y in zip(ew, sw)]
            credit += sum(rs)
            if all(r >= 0.8 for r in rs):
                continue
        kind = {"replace": "إبدال", "delete": "نقص", "insert": "زيادة"}[op]
        diffs.append(f"{kind}: المطلوب «{' '.join(ew) or '—'}» ← قلتَ «{' '.join(sw) or '—'}»")
    total = len(e) + len(s)
    return diffs, round(200 * credit / total) if total else 0


# ======================= تحويل الصوت إلى نص =======================
DEFAULT_WARSH_DIR = os.path.expanduser("~/Documents/whisper-warsh-ct2")
_model = None


# نماذج جاهزة مدرَّبة على التلاوة القرآنية (CTranslate2 لـ faster-whisper)؛ تُحمَّل تلقائياً أول مرة.
# ملاحظة: مدرَّبة على رواية حفص، فقد تختلف بعض كلمات ورش في الرسم.
QURAN_MODELS = {
    "quran": "JohnDelano/faster-whisper-base-ar-quran",     # خفيف (~140MB) تحويل CT2 لنموذج tarteel-ai
}


# نموذج small قرآني محوَّل محلياً بواسطة convert_quran_model.py (سريع ودقيق معاً)
QURAN_SMALL_DIR = os.path.join(os.path.dirname(DEFAULT_WARSH_DIR), "whisper-quran-small-ct2")


def pick_model():
    """الأولوية: WHISPER_SIZE (اسم مختصر 'quran' أو حجم أو مسار) ← مجلد ورش المدرَّب ← small."""
    env = os.getenv("WHISPER_SIZE")
    path = QURAN_MODELS.get(env, env) or (DEFAULT_WARSH_DIR if os.path.isdir(DEFAULT_WARSH_DIR)
                                          else QURAN_SMALL_DIR if os.path.isdir(QURAN_SMALL_DIR) else "small")
    info = None
    if os.path.isdir(path):
        try:
            info = json.load(open(os.path.join(path, "warsh_metrics.json"), encoding="utf-8"))
        except Exception:
            info = {}
    if os.getenv("OPENAI_API_KEY"):
        label = "OpenAI السحابي (whisper-1)"
    elif path == QURAN_SMALL_DIR:
        label = "قرآني small (محلي)"
    elif path in QURAN_MODELS.values():
        label = "قرآني (tarteel) — " + path.split("/")[-1]
    elif info is not None:
        label = "ورش المدرَّب" if info else "نموذج مخصّص"
    else:
        label = f"الافتراضي ({path})"
    return path, info, label


# الخيارات التي تظهر في قائمة اختيار النموذج داخل شاشة المقرئ
MODEL_CHOICES = {
    "quran": ("قرآني — خفيف وسريع (tarteel)", QURAN_MODELS["quran"]),
    "small": ("عام — small (سريع)", "small"),
    "medium": ("عام — medium (أدق، أبطأ)", "medium"),
}
if os.path.isdir(QURAN_SMALL_DIR):
    MODEL_CHOICES = {"quran_small": ("قرآني small — سريع ودقيق (موصى به)", QURAN_SMALL_DIR), **MODEL_CHOICES}
if os.path.isdir(DEFAULT_WARSH_DIR):
    MODEL_CHOICES["warsh"] = ("ورش المدرَّب (مجلدك)", DEFAULT_WARSH_DIR)


def set_model(key):
    """يبدّل نموذج التفريغ فوراً (يُحمَّل عند أول تفريغ؛ والتنزيل أول مرة فقط)."""
    global _model, MODEL_PATH, MODEL_INFO, MODEL_LABEL
    label, path = MODEL_CHOICES[key]
    _model, MODEL_PATH, MODEL_INFO = None, path, None
    if os.path.isdir(path):
        try:
            MODEL_INFO = json.load(open(os.path.join(path, "warsh_metrics.json"), encoding="utf-8"))
        except Exception:
            MODEL_INFO = {}
    MODEL_LABEL = "OpenAI السحابي (whisper-1)" if os.getenv("OPENAI_API_KEY") else label


def current_model_key():
    for k, (_, pth) in MODEL_CHOICES.items():
        if pth == MODEL_PATH:
            return k
    return None


def is_quran_model() -> bool:
    return MODEL_PATH in QURAN_MODELS.values() or os.path.isdir(MODEL_PATH)


MODEL_PATH, MODEL_INFO, MODEL_LABEL = pick_model()
MODEL_REPO = os.getenv("WARSH_MODEL_REPO", "")       # مستودع Hugging Face الذي يرفع إليه دفتر Colab، مثل user/whisper-warsh-ct2


def remote_info():
    """يقرأ warsh_metrics.json من المستودع (ملف صغير) لمعرفة هل يوجد نموذج أحدث."""
    from huggingface_hub import hf_hub_download
    p = hf_hub_download(MODEL_REPO, "warsh_metrics.json", token=os.getenv("HF_TOKEN") or None)
    return json.load(open(p, encoding="utf-8"))


def update_model():
    """ينزّل آخر نموذج مدرَّب إلى ~/Documents/whisper-warsh-ct2 ثم يعيد اختياره دون إعادة تشغيل."""
    global _model, MODEL_PATH, MODEL_INFO, MODEL_LABEL
    from huggingface_hub import snapshot_download
    snapshot_download(MODEL_REPO, local_dir=DEFAULT_WARSH_DIR, token=os.getenv("HF_TOKEN") or None)
    _model = None
    MODEL_PATH, MODEL_INFO, MODEL_LABEL = pick_model()


def wav_seconds(path):
    try:
        with wave.open(path) as w:
            return w.getnframes() / w.getframerate()
    except Exception:
        return 0.0


_model_lock = threading.Lock()


def get_model():
    """يحمّل النموذج مرة واحدة (آمن مع الخيوط)، ويستعمل كل أنوية المعالج."""
    global _model
    with _model_lock:
        if _model is None:
            from faster_whisper import WhisperModel
            _model = WhisperModel(MODEL_PATH, compute_type="int8", cpu_threads=os.cpu_count() or 4)
        return _model


def preload_model():
    """تسخين النموذج في الخلفية كي لا ينتظر المستخدم عند أول تسجيل."""
    if os.getenv("OPENAI_API_KEY"):
        return
    def _run():
        try:
            get_model()
        except Exception:
            pass
    threading.Thread(target=_run, daemon=True).start()


_WARSH_PROMPT = "تلاوة القرآن الكريم برواية ورش عن نافع."


def _run_whisper(audio, vad, prompt):
    """تشغيل Whisper مرة واحدة. الجملة التمهيدية (initial_prompt) قد يكرّرها النموذج إذا لم يسمع كلاماً، فتُحذف من الناتج."""
    kw = dict(language="ar", beam_size=int(os.getenv("WHISPER_BEAM", "3")), temperature=0.0,
              condition_on_previous_text=False, initial_prompt=prompt)
    if vad:   # إعدادات متسامحة مع المدود والتلاوة الملحّنة
        kw.update(vad_filter=True, vad_parameters=dict(threshold=0.3, min_silence_duration_ms=1500, speech_pad_ms=400))
    segs, _ = _model.transcribe(audio, **kw)
    text = " ".join(x.text for x in segs).strip()
    return text.replace(_WARSH_PROMPT, "").strip(" .،")


def transcribe(path: str) -> str:
    global _model
    if os.getenv("OPENAI_API_KEY"):
        from openai import OpenAI
        with open(path, "rb") as f:
            r = OpenAI().audio.transcriptions.create(model="whisper-1", file=f, language="ar")
        return r.text.strip()
    get_model()
    audio = path
    try:                                    # قراءة WAV (16kHz أحادي) مباشرةً بلا مكتبة av
        import numpy as np
        with wave.open(path, "rb") as w:
            if w.getframerate() == 16000 and w.getnchannels() == 1 and w.getsampwidth() == 2:
                audio = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
                peak = float(np.abs(audio).max()) if audio.size else 0.0
                if 0.001 < peak < 0.7:                  # رفع مستوى الصوت الضعيف (ميكروفون اللابتوب)
                    audio = audio * (0.9 / peak)
    except Exception:
        audio = path                        # صيغ أخرى (mp3...) تمرّ عبر av
    prompt = None if is_quran_model() else _WARSH_PROMPT
    text = _run_whisper(audio, os.getenv("WHISPER_VAD", "1") != "0", prompt)
    if not text:        # حذف المقطع كلّه (غالباً بسبب فلتر الصمت مع التلاوة المجوّدة): إعادة بلا فلتر ولا جملة تمهيدية
        text = _run_whisper(audio, False, None)
    if not text:
        raise RuntimeError("لم يُكتشف كلام واضح في التسجيل — تأكد أن الصوت مسموع وغير صامت")
    return text


class Recorder:
    """مسجّل صوت (sounddevice) يتأقلم مع الجهاز: يجرّب عدة أجهزة/معدلات/قنوات
    ثم يحوّل الصوت إلى 16kHz أحادي المناسب لـ Whisper. يمكن فرض جهاز بمتغير MIC_DEVICE."""

    def __init__(self, sr=16000):
        self.sr, self.frames, self.stream, self.path = sr, [], None, None
        self.in_sr, self.in_ch = sr, 1

    @staticmethod
    def _sd():
        try:
            import sounddevice as sd
            return sd
        except ImportError:
            raise RuntimeError("مكتبة sounddevice غير مثبتة: pip install sounddevice")
        except OSError:
            raise RuntimeError("مكتبة PortAudio ناقصة. على أوبونتو: sudo apt install libportaudio2")

    @staticmethod
    def _pick_device(sd):
        env = os.getenv("MIC_DEVICE")
        if env:
            return int(env) if env.isdigit() else env
        devs = sd.query_devices()
        try:                                              # الجهاز الافتراضي للنظام إن كان صالحاً
            d = sd.default.device[0]
            if d is not None and d >= 0 and devs[d]["max_input_channels"] > 0:
                return d
        except Exception:
            pass
        for key in ("pipewire", "pulse", "default"):     # خوادم الصوت أولاً (أوبونتو)
            for i, dev in enumerate(devs):
                if dev["max_input_channels"] > 0 and key in dev["name"].lower():
                    return i
        for i, dev in enumerate(devs):
            if dev["max_input_channels"] > 0:
                return i
        raise RuntimeError("لم يُعثر على أي ميكروفون. تأكد من توصيله ومن اختياره في إعدادات الصوت.")

    def start(self, path):
        sd = self._sd()
        self.path, self.frames = path, []
        dev = self._pick_device(sd)
        info = sd.query_devices(dev)
        chans = [1] + ([2] if info["max_input_channels"] >= 2 else [])
        rates = []
        for r in (self.sr, int(info["default_samplerate"]), 48000, 44100):
            if r not in rates:
                rates.append(r)
        last = None
        for ch in chans:
            for sr in rates:
                st = None
                try:
                    st = sd.InputStream(device=dev, samplerate=sr, channels=ch, dtype="int16",
                                        callback=lambda d, f, t, s: self.frames.append(d.copy()))
                    st.start()
                    self.stream, self.in_sr, self.in_ch = st, sr, ch
                    return
                except Exception as ex:
                    last = ex
                    if st is not None:
                        try:
                            st.close()
                        except Exception:
                            pass
        raise RuntimeError(f"{last} — الجهاز: {info['name']}")

    def stop(self):
        if self.stream is not None:
            try:
                self.stream.stop(); self.stream.close()
            finally:
                self.stream = None
        if not self.frames:
            raise RuntimeError("لم يُلتقط أي صوت — تحقق من الميكروفون ومستوى الإدخال")
        import numpy as np
        x = np.concatenate(self.frames).astype(np.float32)
        if x.ndim == 2:
            x = x.mean(axis=1)                            # دمج القنوات إلى أحادي
        if float(np.abs(x).max()) < 3:
            raise RuntimeError("التسجيل صامت تماماً — الميكروفون مكتوم أو غير مختار في إعدادات الصوت")
        if self.in_sr != self.sr:                         # تحويل المعدل إلى 16kHz
            if self.in_sr % self.sr == 0:
                k = self.in_sr // self.sr
                x = x[: len(x) // k * k].reshape(-1, k).mean(axis=1)
            else:
                n = int(len(x) * self.sr / self.in_sr)
                x = np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x)
        pcm = np.clip(x, -32768, 32767).astype(np.int16)
        with wave.open(self.path, "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(self.sr)
            w.writeframes(pcm.tobytes())
        return self.path


# مجلد حفظ التسجيلات (يمكن تغييره بمتغير البيئة RECORDINGS_DIR)
RECORDINGS_DIR = os.getenv("RECORDINGS_DIR", os.path.join(os.path.expanduser("~"), "Documents", "Quran_Recordings"))


def open_folder(path):
    """يفتح مجلداً في مستكشف الملفات (ويندوز / ماك / لينكس)."""
    os.makedirs(path, exist_ok=True)
    if sys.platform.startswith("win"):
        os.startfile(path)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


# ======================= التطبيق =======================
# ---- الألوان: فاتح / داكن (تُبدَّل بـ apply_theme ثم تُعاد بناء الشاشة) ----
LIGHT = dict(GREEN="#064E3B", DARK="#03352A", CREAM="#FBF8F1", CARD="#F4F1EA", ORANGE="#F28C38",
             RUST="#9A3412", MINT="#A7F3D0", GREY="#E3E0D8", SURF="#FFFFFF", TXT="#1C1B18",
             TXT2="#555555", SUB="#6B6A63", OKBG="#D1FAE5", ERRBG="#FEE9E7", WARNBG="#FFF1E0",
             LINE="#E2CDB4")
DARKP = dict(GREEN="#2F9E78", DARK="#A7F3D0", CREAM="#14130F", CARD="#27251F", ORANGE="#F59E4B",
             RUST="#E2653B", MINT="#1B4A3D", GREY="#3A3832", SURF="#1E1D18", TXT="#ECE9DF",
             TXT2="#C9C6BA", SUB="#A19F94", OKBG="#16382E", ERRBG="#3B211D", WARNBG="#3B2B16",
             LINE="#4A4336")
GREEN = DARK = CREAM = CARD = ORANGE = RUST = MINT = GREY = SURF = TXT = TXT2 = SUB = OKBG = ERRBG = WARNBG = LINE = ""


def apply_theme(dark: bool):
    g = globals()
    for k, v in (DARKP if dark else LIGHT).items():
        g[k] = v


apply_theme(False)


# ======================= الأصوات (تُولَّد برمجياً، بلا ملفات) =======================
def _tone_b64(notes, sr=22050, vol=0.30):
    """notes = [(تردد Hz, بداية ث, مدة ث)] -> WAV (base64). نغمة ناعمة بتلاشٍ أُسّي."""
    n = int((max(s + d for _, s, d in notes) + 0.05) * sr)
    buf = [0.0] * n
    for f, st_, d in notes:
        i0 = int(st_ * sr)
        for i in range(int(d * sr)):
            if i0 + i >= n:
                break
            t = i / sr
            env = min(1.0, i / (0.004 * sr)) * math.exp(-5 * t / d)
            buf[i0 + i] += (math.sin(2 * math.pi * f * t) + 0.25 * math.sin(4 * math.pi * f * t)) * env
    peak = max(1e-9, max(abs(x) for x in buf))
    bio = io.BytesIO()
    with wave.open(bio, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
        w.writeframes(b"".join(struct.pack("<h", int(x / peak * vol * 32767)) for x in buf))
    return base64.b64encode(bio.getvalue()).decode()


# نقرة قصيرة (نغمة لا٥) ونغمة بدء التسجيل (مي٥ ← سي٥ صاعدة: خامسة تامة) — منسجمتان في السلّم نفسه
SND_CLICK = _tone_b64([(880.0, 0.0, 0.07)], vol=0.22)
SND_REC = _tone_b64([(659.25, 0.0, 0.14), (987.77, 0.11, 0.22)], vol=0.32)
REC_SND_DELAY = 0.40        # ننتظر انتهاء النغمة قبل بدء التسجيل كي لا تُلتقط في الصوت
DATA_FILE = "itqan_data.json"
MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")

QURAN = load_quran()                      # {اسم السورة: [{"n","text","clean","hizb"}]}
SURAHS = list(QURAN)

DEFAULT = {"mem": {}, "last": None, "errors": [], "session": 0}

PAGES = max(a["page"] for ayat in QURAN.values() for a in ayat)          # 604 تقريباً
TOTAL_W = sum(len(a["clean"].split()) for ayat in QURAN.values() for a in ayat)
PAGE_INDEX = {}                                                          # صفحة -> (سورة، أول آية)
for _s, _ayat in QURAN.items():
    for _a in _ayat:
        PAGE_INDEX.setdefault(_a["page"], (_s, _a["n"]))

G_MONTHS = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو", "أغسطس", "سبتمبر",
            "أكتوبر", "نوفمبر", "ديسمبر"]
H_MONTHS = ["محرم", "صفر", "ربيع الأول", "ربيع الآخر", "جمادى الأولى", "جمادى الآخرة", "رجب",
            "شعبان", "رمضان", "شوال", "ذو القعدة", "ذو الحجة"]


def to_hijri(dt):
    """تحويل تقريبي (جدولي) من الميلادي إلى الهجري؛ قد يختلف يوماً عن أم القرى."""
    jd = dt.toordinal() + 1721425
    l = jd - 1948440 + 10632
    n = (l - 1) // 10631
    l = l - 10631 * n + 354
    j = ((10985 - l) // 5316) * ((50 * l) // 17719) + (l // 5670) * ((43 * l) // 15238)
    l = l - ((30 - j) // 15) * ((17719 * j) // 50) - (j // 16) * ((15238 * j) // 43) + 29
    m = (24 * l) // 709
    d = l - (709 * m) // 24
    return 30 * n + j - 30, m, d


# ======================= التعلم الآلي =======================
AYAH = {(s_, a_["n"]): (p_, a_) for s_, ayat_ in QURAN.items() for p_, a_ in enumerate(ayat_)}
THETA0 = [1.0, 0.8, -0.4, -0.05]      # أوزان البداية لنموذج نصف العمر؛ تتعلم من تسميعك أنت
SIM_THR = 0.5                         # حدّ التشابه لاعتبار آيتين متشابهتين
_vec, _lock = {}, threading.Lock()


def ml_available():
    try:
        import sklearn  # noqa
        return True
    except ImportError:
        return False


def _ensure_index():
    """فهرسة TF-IDF لكل الآيات (مرة واحدة): حروف n-gram للتعرف، وكلمات للمتشابهات."""
    with _lock:
        if _vec:
            return
        from sklearn.feature_extraction.text import TfidfVectorizer
        ids = [(s_, p_) for s_, ayat_ in QURAN.items() for p_ in range(len(ayat_))]
        docs = [QURAN[s_][p_]["clean"] for s_, p_ in ids]
        vc = TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 4), sublinear_tf=True)
        vw = TfidfVectorizer(analyzer="word", ngram_range=(1, 2), sublinear_tf=True)
        _vec.update(ids=ids, index={k_: j_ for j_, k_ in enumerate(ids)},
                    vc=vc, Xc=vc.fit_transform(docs), Xw=vw.fit_transform(docs))


def identify(said, k=3):
    """(1) التعرف على الآية/الآيات من النص المفرّغ -> [(نسبة, سورة, من, إلى)]"""
    q = normalize(said)
    if len(q) < 6 or not ml_available():
        return []
    _ensure_index()
    sims = (_vec["Xc"] @ _vec["vc"].transform([q]).T).toarray().ravel()
    qw, res, seen = q.split(), [], set()
    for j in sims.argsort()[::-1][:15]:
        s_, pos = _vec["ids"][j]
        ayat_ = QURAN[s_]
        best = (0.0, pos)
        for end in range(pos, min(pos + 5, len(ayat_))):      # نافذة حتى 5 آيات متتالية
            text = " ".join(a_["clean"] for a_ in ayat_[pos:end + 1])
            r = difflib.SequenceMatcher(None, text.split(), qw).ratio()
            if r > best[0]:
                best = (r, end)
        key = (s_, ayat_[pos]["n"])
        if key not in seen:
            seen.add(key)
            res.append((round(best[0] * 100), s_, ayat_[pos]["n"], ayat_[best[1]]["n"]))
    return sorted(res, reverse=True)[:k]


def similar(s_, n_, k=3):
    """(2) الآيات المتشابهة لفظياً مع آية معينة -> [(تشابه 0-1, سورة, آية)]"""
    if not ml_available() or (s_, n_) not in AYAH:
        return []
    _ensure_index()
    j = _vec["index"][(s_, AYAH[(s_, n_)][0])]
    sims = (_vec["Xw"] @ _vec["Xw"][j].T).toarray().ravel()
    sims[j] = 0
    out = []
    for i in sims.argsort()[::-1][:k]:
        if sims[i] >= SIM_THR:
            s2, p2 = _vec["ids"][i]
            out.append((float(sims[i]), s2, QURAN[s2][p2]["n"]))
    return out


# (3) المراجعة الذكية: انحدار نصف العمر (Half-Life Regression) يتعلم من نتائجك
def _feats(it, nw):
    return [1.0, math.sqrt(it["r"]), math.sqrt(it["w"]), math.log1p(nw)]


def _half_life(theta, x):
    return max(0.05, 2 ** max(-3.0, min(12.0, sum(t_ * v_ for t_, v_ in zip(theta, x)))))


def recall_p(theta, it, nw, now):
    dt = max((now - it["t"]) / 86400, 0.0)
    return 2 ** (-dt / _half_life(theta, _feats(it, nw)))


def record(data, s_, n_, p_obs):
    """تسجيل مراجعة آية: يحدّث أوزان النموذج بالانحدار التدريجي ثم عدّادات الآية."""
    key, now = f"{s_}|{n_}", time.time()
    nw = len(AYAH[(s_, n_)][1]["clean"].split())
    it = data["rev"].get(key)
    if it is None:
        data["rev"][key] = {"t": now, "r": 1 if p_obs >= 0.9 else 0, "w": 0 if p_obs >= 0.9 else 1}
        return
    x, theta = _feats(it, nw), data["theta"]
    dt = max((now - it["t"]) / 86400, 0.01)
    h = _half_life(theta, x)
    p = 2 ** (-dt / h)
    g = 2 * (p - p_obs) * p * (math.log(2) ** 2) * (dt / h)
    for i in range(len(theta)):
        theta[i] = max(-3.0, min(3.0, theta[i] - 0.05 * g * x[i]))
    it["r" if p_obs >= 0.9 else "w"] += 1
    it["t"] = now


def due_items(data, thr=0.8):
    """الآيات مرتبة من الأضعف تذكّراً؛ تُعاد التي احتمال تذكرها أقل من thr."""
    now, out = time.time(), []
    for key, it in data["rev"].items():
        s_, n_ = key.rsplit("|", 1)
        ent = AYAH.get((s_, int(n_)))
        if ent:
            out.append((recall_p(data["theta"], it, len(ent[1]["clean"].split()), now), s_, int(n_)))
    out.sort()
    return [x for x in out if x[0] < thr]


def load():
    try:
        return json.load(open(DATA_FILE, encoding="utf-8"))
    except Exception:
        return json.loads(json.dumps(DEFAULT))


def save(d):
    json.dump(d, open(DATA_FILE, "w", encoding="utf-8"), ensure_ascii=False)


def ai_feedback(expected, said, diffs, score):
    if not os.getenv("ANTHROPIC_API_KEY"):
        return "⚠️ لم يُضبط ANTHROPIC_API_KEY — الفحص نصي محلي فقط."
    import anthropic
    prompt = (
        "أنت مقرئ مجاز في رواية ورش عن نافع من طريق الأزرق. الطالب تلا آية، وحُوّل صوته إلى نص "
        "بمحرك تعرّف كلامي (بلا تشكيل)، لذا لا يمكنك الحكم على التشكيل أو المدود إلا من خلال "
        "الفروق الحرفية الظاهرة؛ نبّه إلى هذا الحدّ بصدق، ولا تختلق أخطاء. إن وُجدت فروق فاشرح "
        "سببها المحتمل وصحّحها بإيجاز، ثم اذكر مواضع ورش التي ينبغي له التنبّه إليها في هذه الآية "
        "(النقل، المد البدل، التغليظ والترقيق، الصلة) بحسب النص الأصلي.\n\n"
        f"النص الأصلي:\n{expected}\n\nالنص المفرّغ من تلاوته:\n{said}\n\n"
        f"نسبة المطابقة: {score}%\nالفروق الآلية: {diffs}")
    try:
        r = anthropic.Anthropic().messages.create(
            model=MODEL, max_tokens=700, messages=[{"role": "user", "content": prompt}])
        return r.content[0].text
    except Exception as ex:
        return f"تعذّر الاتصال بالذكاء الاصطناعي: {ex}"


def main(page: ft.Page):
    page.title, page.padding = "تطبيق حفظ القرآن", 0
    data = load()
    data.setdefault("mem", {}); data.setdefault("last", None)
    data.setdefault("rev", {}); data.setdefault("theta", list(THETA0))
    data.setdefault("asr_log", []); data.setdefault("score_log", [])
    data.setdefault("dark", False)
    if not os.getenv("WHISPER_SIZE") and data.get("model_key") in MODEL_CHOICES:
        set_model(data["model_key"])                      # النموذج الذي اخترتَه آخر مرة
    apply_theme(data["dark"])
    preload_model()                                       # تحميل النموذج في الخلفية أثناء فتح التطبيق
    page.theme_mode = ft.ThemeMode.DARK if data["dark"] else ft.ThemeMode.LIGHT
    page.bgcolor = CREAM
    if ml_available():
        threading.Thread(target=_ensure_index, daemon=True).start()   # تسخين الفهرس
    import glob
    fdir = os.path.join(os.path.dirname(WARSH_JSON), "..", "font")
    fl = sorted(glob.glob(os.path.join(fdir, "*.ttf")) + glob.glob(os.path.join(fdir, "*.otf")))
    if fl:
        page.fonts = {"Warsh": os.path.abspath(fl[0])}
    body = ft.Column(scroll=ft.ScrollMode.AUTO, expand=True, spacing=14)
    rec = Recorder()
    a_click = ft.Audio(src_base64=SND_CLICK, autoplay=False)
    a_rec = ft.Audio(src_base64=SND_REC, autoplay=False)
    page.overlay.extend([a_click, a_rec])
    busy = {"rec": False}
    picker = ft.FilePicker()                     # لرفع تسجيل جاهز من الجهاز
    page.overlay.append(picker)

    def play(a):
        try:
            a.seek(0); a.play()
        except Exception:
            pass

    def click(e=None):
        play(a_click)

    def snd(f):
        """يغلّف معالج نقر: صوت نقرة ثم تنفيذ الأصلي."""
        def w(e=None):
            click()
            return f(e)
        return w

    def T(t, size=14, w=None, c=None, al=ft.TextAlign.RIGHT, height=None, **k):
        c = c or TXT
        if height:
            k["style"] = ft.TextStyle(height=height)   # تباعد الأسطر (height وحدها ترتفع بالبكسل)
        return ft.Text(t, size=size, weight=w, color=c, text_align=al, rtl=True, **k)

    def card(content, bg=CARD, pad=16):
        return ft.Container(content, bgcolor=bg, border_radius=22, padding=pad)

    def header(title, sub=""):
        return ft.Container(ft.Column([T(title, 24, ft.FontWeight.BOLD), T(sub, 12, c=SUB)],
                                      horizontal_alignment=ft.CrossAxisAlignment.END, spacing=2),
                            padding=ft.padding.only(20, 20, 20, 0), alignment=ft.alignment.center_right)

    def surah_dd(w=170):
        return ft.Dropdown(value=SURAHS[0], width=w, options=[ft.dropdown.Option(s) for s in SURAHS])

    # ---------- الرئيسية ----------
    def home():
        W, C, END = ft.FontWeight.BOLD, ft.TextAlign.CENTER, ft.CrossAxisAlignment.END
        # رصيد الحفظ: يبدأ صفراً ويزيد مع الآيات التي تُسمَّع بمطابقة 90% فأكثر
        mem_w = 0
        for sname, ns in data["mem"].items():
            if sname in QURAN:
                ns = set(ns)
                mem_w += sum(len(a["clean"].split()) for a in QURAN[sname] if a["n"] in ns)
        frac = mem_w / TOTAL_W
        done_pages = frac * PAGES
        num = f"{done_pages:.1f}"
        num = num[:-2] if num.endswith(".0") else num

        today = datetime.date.today()
        hy, hm, hd = to_hijri(today)
        d_h = f"{hd} {H_MONTHS[hm - 1]} {hy} هـ"
        d_g = f"{today.day} {G_MONTHS[today.month - 1]} {today.year} م"

        last = data.get("last")
        if last and last["surah"] in QURAN:
            ay = next((x for x in QURAN[last["surah"]] if x["n"] == last["n"]), QURAN[last["surah"]][0])
            r_title, r_sub = "استئناف القراءة", f"سورة {last['surah']} • الجزء {ay['jozz']} • الصفحة {ay['page']}"
        else:
            r_title, r_sub = "ابدأ القراءة", "من سورة الفاتحة • الصفحة 1"

        line = lambda: ft.Container(height=1.5, width=70, bgcolor=LINE)
        orn = ft.Row([line(), ft.Container(width=10, height=10, bgcolor="#C8A27C", rotate=ft.Rotate(0.785398)),
                      line()], alignment="center", spacing=10)
        date_chip = ft.Container(ft.Row([T(d_g, 13, c=TXT2), T("•", 13, c="#C8A27C"), T(d_h, 13, c=TXT2)],
                                        alignment="center", spacing=8, tight=True),
                                 bgcolor=CARD, border_radius=20,
                                 padding=ft.padding.symmetric(vertical=10, horizontal=18))
        bal = ft.Container(ft.Column([
            ft.Row([ft.Container(T(f"{frac * 100:.1f}%", 13, W, c=GREEN), bgcolor=MINT, border_radius=14,
                                 padding=ft.padding.symmetric(vertical=6, horizontal=12)),
                    T("رصيد الحفظ", 16, c=TXT2)], alignment=ft.MainAxisAlignment.SPACE_BETWEEN),
            ft.Row([T(f"من {PAGES} صفحة", 16, c=TXT2), T(num, 56, W, c=DARK)], alignment="end",
                   vertical_alignment=END, spacing=10),
            ft.Container(ft.ProgressBar(value=frac, height=12, color=GREEN, bgcolor=CARD), border_radius=6,
                         clip_behavior=ft.ClipBehavior.ANTI_ALIAS),
            T(f"متبقٍ {round(PAGES - done_pages)} صفحة لإتمام الختمة المباركة برواية ورش", 13, c=TXT2),
        ], spacing=14, horizontal_alignment=END), bgcolor=SURF, border_radius=28, padding=22,
            shadow=ft.BoxShadow(blur_radius=20, color="#14000000", offset=ft.Offset(0, 4)))

        def go_read(e):
            page.navigation_bar.selected_index = 1
            show(1)
        resume = ft.Container(ft.Row([
            ft.Container(ft.Icon(ft.Icons.MENU_BOOK, color="white", size=30), width=64, height=64,
                         bgcolor="#1F6F57", border_radius=32, alignment=ft.alignment.center),
            ft.Column([T(r_title, 24, W, c="white"), T(r_sub, 14, c="#A7F3D0")], spacing=4, horizontal_alignment=END)],
            alignment=ft.MainAxisAlignment.SPACE_BETWEEN),
            bgcolor=GREEN, border_radius=28, padding=24, on_click=snd(go_read), ink=True)

        return [ft.Container(ft.Column([
            T("بِسْمِ ٱللَّهِ ٱلرَّحْمَٰنِ ٱلرَّحِيمِ", 44, c=GREEN, al=C, font_family="Warsh"),
            orn, T("حفظ القرآن الكريم برواية ورش", 28, W, al=C), date_chip, bal, resume],
            spacing=18, horizontal_alignment="center"), padding=ft.padding.only(16, 24, 16, 16))]

    # ---------- المصحف ----------
    def mushaf():
        pdir = os.getenv("MUSHAF_PAGES", "mushaf_pages")
        off = int(os.getenv("PAGE_OFFSET", "0"))       # عدد صفحات الغلاف قبل الصفحة 1
        files = sorted(f for f in os.listdir(pdir)
                       if f.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))) \
            if os.path.isdir(pdir) else []
        dd = surah_dd()
        pg = ft.TextField(width=90, text_align="center", value="1")
        box = ft.Column(spacing=10, horizontal_alignment="center")
        last = data.get("last")
        if last and last["surah"] in QURAN:
            dd.value = last["surah"]
            start = next((x for x in QURAN[dd.value] if x["n"] == last["n"]), QURAN[dd.value][0])
        else:
            start = QURAN[dd.value][0]
        st = {"p": start["page"]}

        def draw(e=None):
            if files:
                st["p"] = max(1, min(len(files) - off, st["p"]))
                pg.value = str(st["p"])
                sname, n = PAGE_INDEX.get(st["p"], (dd.value, 1))
                dd.value = sname
                data["last"] = {"surah": sname, "n": n}; save(data)
                h = max(400, (page.height or 800) - 300)
                f = files[min(len(files) - 1, st["p"] - 1 + off)]
                img = ft.Image(src=os.path.abspath(os.path.join(pdir, f)),
                               fit=ft.ImageFit.CONTAIN, height=h)
                box.controls = [
                    ft.Row([ft.IconButton(ft.Icons.CHEVRON_LEFT, on_click=snd(lambda e: step(1))), pg,
                            T(f"/ {len(files) - off}", 13),
                            ft.IconButton(ft.Icons.CHEVRON_RIGHT, on_click=snd(lambda e: step(-1)))],
                           alignment="center"),
                    ft.InteractiveViewer(content=img, min_scale=1, max_scale=4, height=h)]
            else:
                data["last"] = {"surah": dd.value, "n": 1}; save(data)
                box.controls = [card(T(f"{a['text']} ﴿{a['n']}﴾", 26, font_family="Warsh", height=1.9),
                                     SURF, 14) for a in QURAN[dd.value]]
            page.update()

        def step(d):
            st["p"] += d; draw()

        def jump(e):
            st["p"] = QURAN[dd.value][0]["page"]; draw()

        def go(e):
            try:
                st["p"] = int(pg.value)
            except Exception:
                pass
            draw()
        pg.on_submit, dd.on_change = go, jump
        draw()
        sub = f"{len(SURAHS)} سورة" + ("" if files else " • ضع صور الصفحات في mushaf_pages")
        return [header("المصحف", sub), ft.Container(ft.Column([dd, box], spacing=10), padding=16)]

    # ---------- بنك الأخطاء والأداء ----------
    def errors():
        import collections
        W, C, END = ft.FontWeight.BOLD, ft.TextAlign.CENTER, ft.CrossAxisAlignment.END
        sc = [x["score"] for x in data["score_log"]]
        asr = data["asr_log"]

        def stat(label, val, col=GREEN):
            return ft.Container(ft.Column([T(val, 22, W, c=col, al=C), T(label, 11, c=SUB, al=C)],
                                          spacing=0, horizontal_alignment="center"),
                                bgcolor=SURF, border_radius=16, padding=12, expand=True)

        # نموذج التفريغ ونتائج تدريبه في Colab (من warsh_metrics.json)
        mi = MODEL_INFO or {}
        lines = [T(f"نموذج التفريغ: {MODEL_LABEL}", 14, W)]
        if mi.get("wer_before") is not None:
            lines.append(T(f"WER: {mi['wer_before']:.1f}% ← {mi['wer_after']:.1f}%  •  "
                           f"CER: {mi['cer_before']:.1f}% ← {mi['cer_after']:.1f}%", 12, c=GREEN))
            lines.append(T(f"درّب على {mi.get('rows', '؟')} مقطع • {mi.get('epochs', '؟')} دورات • "
                           f"{str(mi.get('trained_at', '')).replace('T', ' ')}", 11, c=SUB))
        elif MODEL_INFO is None:
            lines.append(T("لتدريب نموذج ورش: شغّل دفتر Colab ثم ضع مجلد whisper-warsh-ct2 في Documents",
                           11, c=SUB))
        upd_txt = T("", 12, c=ORANGE)

        def check_remote():
            try:
                r = remote_info()
                new = r.get("trained_at") != (MODEL_INFO or {}).get("trained_at")
                upd_txt.value = "🆕 يوجد نموذج مدرَّب أحدث على الإنترنت" if new else "النموذج محدَّث ✅"
                page.update()
            except Exception as ex:
                upd_txt.value = f"تعذّر فحص التحديث: {ex}"
                page.update()

        def do_update(e):
            upd_txt.value = "⬇️ جارٍ تنزيل النموذج…"
            page.update()
            try:
                update_model()
                show(2)                                   # يعيد رسم الشاشة بالنموذج الجديد
            except Exception as ex:
                upd_txt.value = f"تعذّر التحديث: {ex}"
                page.update()
        if MODEL_REPO:
            lines += [upd_txt, ft.Row([ft.OutlinedButton("⬇️ تحديث النموذج المدرَّب", on_click=snd(do_update))],
                                      alignment="end")]
            threading.Thread(target=check_remote, daemon=True).start()
        else:
            lines.append(T("للتدريب من الهاتف: اضبط WARSH_MODEL_REPO (التفاصيل في دفتر Colab)", 11, c=SUB))
        model_card = card(ft.Column(lines, spacing=4, horizontal_alignment=END), SURF)

        # سرعة التفريغ على جهازك
        tot_dur = sum(x["dur"] for x in asr)
        avg_asr = sum(x["asr"] for x in asr) / len(asr) if asr else None
        rtf = sum(x["asr"] for x in asr) / tot_dur if tot_dur else None
        row1 = ft.Row([stat("متوسط زمن التفريغ", f"{avg_asr:.1f} ث" if avg_asr else "—"),
                       stat("زمن التفريغ ÷ زمن الصوت", f"×{rtf:.2f}" if rtf else "—", ORANGE),
                       stat("جلسات التسميع", str(len(sc)))], spacing=8)

        # أداؤك أنت
        last10, prev10 = sc[-10:], sc[-20:-10]
        avg = sum(last10) / len(last10) if last10 else None
        trend = avg - sum(prev10) / len(prev10) if avg is not None and prev10 else None
        row2 = ft.Row([stat("متوسط آخر 10 تسميعات", f"{avg:.0f}%" if avg is not None else "—"),
                       stat("التغيّر عن العشرة قبلها", f"{trend:+.0f}%" if trend is not None else "—",
                            GREEN if (trend or 0) >= 0 else RUST),
                       stat("آيات محفوظة", str(sum(len(v) for v in data["mem"].values())))], spacing=8)
        bars = [ft.Container(width=14, height=max(4, sc_ * 0.8), border_radius=4,
                             bgcolor=GREEN if sc_ >= 90 else ORANGE if sc_ >= 70 else RUST) for sc_ in sc[-14:]]
        chart = card(ft.Column([T("تطور المطابقة (آخر 14 تسميعاً)", 13, W),
                                ft.Row(bars, alignment="center", vertical_alignment=END, spacing=4, height=90)],
                               spacing=8), SURF) if bars else T("لا تسميعات بعد", 12, c=SUB)

        cnt = collections.Counter(e["ref"] for e in data["errors"])
        top = [T(f"{r} — {n} مرة", 12) for r, n in cnt.most_common(5)] or [T("—", 12, c=SUB)]
        rows = [card(ft.Column([T(e["ref"], 13, W, c=RUST), T(e["note"], 12)], spacing=4), ERRBG)
                for e in data["errors"][-20:][::-1]] or [T("لا أخطاء مسجّلة بعد 🎉", 14, c=SUB)]
        return [header("الأخطاء والأداء", f"{len(data['errors'])} تنبيه"),
                ft.Container(ft.Column([model_card, row1, row2, chart, T("أكثر المواضع خطأً", 14, W)] + top +
                                       [T("آخر الأخطاء", 14, W)] + rows, spacing=10), padding=16)]

    # ---------- مختبر الحجب ----------
    def hijab():
        W = ft.FontWeight.BOLD
        st = {"s": SURAHS[0], "pos": 0, "pct": 0.3, "secs": 10, "show": False, "mask": None, "run": 0}
        dd = surah_dd()
        smart = ft.Switch(label="مراجعة ذكية (الآيات التي أوشكتَ على نسيانها)", value=False)
        txt = T("", 28, font_family="Warsh", height=2.0, al=ft.TextAlign.CENTER)
        lab, info, info2 = T("", 12, c=RUST), T("", 12, c=SUB), T("", 12, c=GREEN)
        bar = ft.ProgressBar(value=0, color=ORANGE, bgcolor=CARD, height=10)
        cnt = T("", 15, W, c=ORANGE, al=ft.TextAlign.CENTER)
        sim_box = ft.Column(spacing=4, horizontal_alignment=ft.CrossAxisAlignment.END)
        btn = lambda t, col, f: ft.FilledButton(t, on_click=snd(f), style=ft.ButtonStyle(bgcolor=col, color="white"))

        def render():
            s_, pos = st["s"], st["pos"]
            a_ = QURAN[s_][pos]
            words = a_["text"].split()
            if st["mask"] is None or st["mask"][0] != (s_, pos):
                m = {j for j in range(len(words)) if random.random() < st["pct"]} or {random.randrange(len(words))}
                st["mask"] = ((s_, pos), m)
            m = st["mask"][1]
            txt.value = " ".join(w if st["show"] or j not in m else "▒▒▒" for j, w in enumerate(words))
            lab.value = f"سورة {s_} • الآية {a_['n']}"
            it = data["rev"].get(f"{s_}|{a_['n']}")
            info.value = (f"احتمال تذكّرها الآن: {recall_p(data['theta'], it, len(words), time.time()) * 100:.0f}%"
                          if it else "")
            sim_box.controls = [T(f"⚠️ تشبه: سورة {s2} آية {n2} ({p * 100:.0f}%)", 12, c=RUST)
                                for p, s2, n2 in similar(s_, a_["n"])]
            grade.visible = st["show"]
            page.update()

        def start_timer():
            st["run"] += 1
            my, secs = st["run"], st["secs"]
            if secs <= 0:
                bar.value, cnt.value = 0, "بلا مؤقّت"
                return

            def tick():
                steps = secs * 4
                for k in range(steps):
                    if st["run"] != my:
                        return
                    bar.value, cnt.value = 1 - k / steps, f"⏱ {secs - k // 4} ث"
                    page.update()
                    time.sleep(0.25)
                if st["run"] == my:
                    bar.value, cnt.value, st["show"] = 0, "انتهى الوقت — تحقق من إجابتك", True
                    render()
            threading.Thread(target=tick, daemon=True).start()

        def pick_next(first=False):
            st["run"] += 1
            st["show"], st["mask"] = False, None
            info2.value = ""
            if smart.value and data["rev"]:
                items = due_items(data, thr=2.0)
                n_due = len([1 for x in items if x[0] < 0.8])
                _, s_, n_ = items[0]
                st["s"], st["pos"] = s_, AYAH[(s_, n_)][0]
                info2.value = f"{n_due} آية تستحق المراجعة الآن" if n_due else "لا آيات ملحّة الآن 🎉 (أعرض الأضعف تذكّراً)"
            else:
                if smart.value:
                    info2.value = "لا آيات للمراجعة بعد: سمّع آيات في شاشة المقرئ أولاً"
                if not first:
                    st["pos"] = (st["pos"] + 1) % len(QURAN[st["s"]])
            render()
            start_timer()

        def reveal(e=None):
            st["run"] += 1
            st["show"] = True
            bar.value, cnt.value = 0, ""
            render()

        def do_grade(p_obs):
            s_, a_ = st["s"], QURAN[st["s"]][st["pos"]]
            if a_["n"] in data["mem"].get(s_, []):
                record(data, s_, a_["n"], p_obs)
                save(data)
            pick_next()

        grade = ft.Row([btn("استحضرتها بثبات", GREEN, lambda e: do_grade(1.0)),
                        btn("ترددتُ قليلاً", ORANGE, lambda e: do_grade(0.6)),
                        btn("نسيتها", RUST, lambda e: do_grade(0.0))],
                       visible=False, alignment="center", wrap=True, spacing=8)

        def on_surah(e):
            st["s"], st["pos"] = dd.value, 0
            pick_next(True)

        def on_pct(e):
            st["pct"], st["mask"] = e.control.value, None
            render()
        dd.on_change = on_surah
        smart.on_change = lambda e: pick_next(True)
        pick_next(True)
        return [header("مختبر الحجب الذكي", "استذكار بوقت محدد قبل كشف المحجوب"),
                ft.Container(ft.Column([
                    ft.Row([dd], alignment="end"), smart, info2,
                    T("نسبة الحجب", 12, c=SUB),
                    ft.Slider(min=0.1, max=0.9, value=0.3, divisions=8, active_color=GREEN, on_change=on_pct),
                    T("مدة الاستذكار قبل كشف المحجوب (0 = بلا مؤقّت)", 12, c=SUB),
                    ft.Slider(min=0, max=30, value=10, divisions=30, label="{value} ث", active_color=ORANGE,
                              on_change=lambda e: st.update(secs=int(e.control.value))),
                    card(ft.Column([lab, txt, cnt, bar, info], horizontal_alignment="center", spacing=8),
                         SURF, 20),
                    ft.Row([btn("كشف الآن", GREEN, reveal),
                            ft.OutlinedButton("الآية التالية", on_click=snd(lambda e: pick_next()))],
                           alignment="center", spacing=10),
                    grade, sim_box], spacing=12), padding=16)]

    # ---------- المقرئ الذكي ----------
    def reciter():
        W = ft.FontWeight.BOLD
        dd = surah_dd()
        a_from = ft.TextField(label="من آية", value="1", width=90, keyboard_type=ft.KeyboardType.NUMBER)
        a_to = ft.TextField(label="إلى آية", value="1", width=90, keyboard_type=ft.KeyboardType.NUMBER)
        auto = ft.Switch(label="تعرّف تلقائي على الآية من تلاوتي", value=False)
        inp = ft.TextField(label="النص المفرّغ من تلاوتك (يمكنك تعديله)", multiline=True, min_lines=3,
                           rtl=True, text_size=20)
        status, out = T("", 12, c=SUB), ft.Column(spacing=8)
        pr = ft.ProgressBar(visible=False, color=GREEN)
        mic = ft.IconButton(ft.Icons.MIC, icon_size=44, icon_color="white", bgcolor=GREEN)
        st = {"rec": False}
        status.value = f"نموذج التفريغ: {MODEL_LABEL}"

        def on_model(e):
            set_model(e.control.value)
            data["model_key"] = e.control.value; save(data)
            preload_model()
            status.value = f"✅ النموذج المختار: {MODEL_LABEL} — يُحمَّل الآن في الخلفية (قد يُنزَّل أول مرة)"
            page.update()
        mdl = ft.Dropdown(label="نموذج التفريغ", value=current_model_key(), on_change=on_model,
                          options=[ft.dropdown.Option(k, v[0]) for k, v in MODEL_CHOICES.items()])
        if not ml_available():
            status.value += "\nللتعرف التلقائي والمتشابهات والمراجعة الذكية: pip install scikit-learn"

        def toggle(e):
            if not st["rec"]:
                try:
                    os.makedirs(RECORDINGS_DIR, exist_ok=True)
                except OSError as ex:
                    status.value = f"تعذّر إنشاء مجلد التسجيلات: {ex}"; page.update(); return
                st["path"] = os.path.join(RECORDINGS_DIR, time.strftime("recitation_%Y-%m-%d_%H-%M-%S.wav"))
                play(a_rec); time.sleep(REC_SND_DELAY)         # نغمة البدء ثم التسجيل
                try:
                    rec.start(st["path"])
                except Exception as ex:
                    status.value = f"تعذّر فتح الميكروفون: {ex}"; page.update(); return
                busy["rec"] = True
                st["rec"], mic.icon, mic.bgcolor, status.value = True, ft.Icons.STOP, RUST, "🔴 جارٍ التسجيل… اضغط للإيقاف"
                page.update()
            else:
                click(); busy["rec"] = False
                try:
                    path = rec.stop()
                except Exception as ex:
                    st["rec"], mic.icon, mic.bgcolor = False, ft.Icons.MIC, GREEN
                    status.value = f"تعذّر التسجيل: {ex}"; page.update(); return
                st["rec"], mic.icon, mic.bgcolor = False, ft.Icons.MIC, GREEN
                st["last_audio"] = path                        # التسجيل يبقى محفوظاً ولا يُحذف
                status.value, pr.visible = "⏳ جارٍ تحويل الصوت إلى نص…", True; page.update()
                try:
                    t0 = time.time()
                    inp.value = transcribe(path)
                    data["asr_log"].append({"t": time.time(), "model": MODEL_LABEL,
                                            "asr": round(time.time() - t0, 2), "dur": round(wav_seconds(path), 2)})
                    data["asr_log"] = data["asr_log"][-200:]; save(data)
                    status.value = f"تم التفريغ ✅ — راجع النص ثم اضغط «صحّح»\n💾 التسجيل محفوظ: {path}"
                except Exception as ex:
                    status.value = f"تعذّر التفريغ: {ex}\n💾 التسجيل محفوظ على كل حال: {path}"
                pr.visible = False; page.update()

        def check(e):
            said = inp.value or ""
            out.controls = []
            pr.visible = True; page.update()
            cands = identify(said)
            if auto.value:                                     # (1) التعرف التلقائي
                if not cands:                                  # لا نوقف التصحيح: نعتمد النطاق المحدَّد يدوياً
                    why = ("ثبّت scikit-learn: pip install scikit-learn" if not ml_available()
                           else "أعد التلاوة بوضوح أكثر")
                    out.controls.append(card(T(f"⚠️ تعذّر التعرف التلقائي ({why}) — "
                                               "سأصحّح بحسب السورة والآيات المحدَّدة أعلاه", 13, c=RUST), WARNBG, 10))
                else:
                    sc0, s0, f0, t0 = cands[0]
                    dd.value, a_from.value, a_to.value = s0, str(f0), str(t0)
                    out.controls.append(card(T(f"🔎 تعرّفتُ على: سورة {s0} • الآيات {f0}-{t0} (ثقة {sc0}%)",
                                               14, W, c=GREEN), OKBG))
            try:
                f, t = int(a_from.value), int(a_to.value)
                ayat = [x for x in QURAN[dd.value] if f <= x["n"] <= t]
                assert ayat
            except Exception:
                status.value = "نطاق الآيات غير صحيح"; pr.visible = False; page.update(); return
            expected = " ".join(x["text"] for x in ayat)
            said = strip_basmala(said, expected)
            diffs, score = compare(expected, said)
            counted = score >= 90
            mem = set(data["mem"].get(dd.value, []))
            for x in ayat:                                     # (3) تغذية نموذج المراجعة
                if counted:
                    mem.add(x["n"])
                if x["n"] in mem:
                    record(data, dd.value, x["n"], score / 100)
            data["mem"][dd.value] = sorted(mem)
            data["last"] = {"surah": dd.value, "n": t}
            audio = st.pop("last_audio", None)                 # ربط التسجيل المحفوظ بهذه النتيجة
            data["score_log"].append({"t": time.time(), "score": score, "ref": f"{dd.value} {f}-{t}",
                                      "audio": audio})
            data["score_log"] = data["score_log"][-500:]
            out.controls.append(card(T(f"المطابقة: {score}%", 16, W, c=GREEN if score >= 90 else RUST),
                                     OKBG if score >= 90 else ERRBG))
            if audio:
                out.controls.append(card(T(f"🎧 التسجيل محفوظ للاستماع إليه لاحقاً:\n{audio}", 12, c=SUB), CARD, 10))
            if counted:
                out.controls.append(card(T("✅ احتُسبت هذه الآيات في رصيد الحفظ", 13, c=GREEN), OKBG, 10))
            if cands and not auto.value:                       # (2) كشف الخلط بين المتشابهات
                sc, s1, f1, t1 = cands[0]
                overlap = s1 == dd.value and f1 <= t and t1 >= f
                if not overlap and sc >= 70 and sc > score + 10:
                    out.controls.append(card(T(f"⚠️ يبدو أنك قرأت: سورة {s1} الآيات {f1}-{t1} (تطابق {sc}%) — "
                                               "قد تكون خلطتَ بين آيتين متشابهتين", 13, c=RUST), WARNBG, 10))
            for d in diffs:
                out.controls.append(card(T(d, 13), ERRBG, 10))
                data["errors"].append({"ref": f"{dd.value} {f}-{t}", "note": d})
            sims = [f"سورة {s2} آية {n2} ({p * 100:.0f}%)" for x in ayat[:3]
                    for p, s2, n2 in similar(dd.value, x["n"], 2)]
            if sims:
                out.controls.append(card(T("🔀 متشابهات لما سمّعتَه: " + " • ".join(sims[:4]), 12, c=RUST),
                                         CARD, 10))
            if os.getenv("ANTHROPIC_API_KEY"):               # الشرح الذكي اختياري: بلا مفتاح يعمل التطبيق محلياً بالكامل
                fb = ai_feedback(expected, said, diffs, score)
                out.controls.append(card(ft.Markdown(fb, selectable=True), SURF))
            pr.visible = False
            data["session"] += 1; save(data); page.update()

        mic.on_click = toggle

        AUDIO_EXT = ["wav", "mp3", "m4a", "aac", "ogg", "opus", "flac", "webm", "mp4"]

        def on_pick(e):
            if not e.files:
                return
            path = e.files[0].path
            if not path:
                status.value = "تعذّر قراءة مسار الملف (في وضع الويب غير مدعوم؛ استخدم نسخة سطح المكتب أو الهاتف)"
                page.update(); return
            st["last_audio"] = path
            status.value, pr.visible = f"⏳ جارٍ تحويل «{e.files[0].name}» إلى نص…", True
            page.update()
            try:
                t0 = time.time()
                inp.value = transcribe(path)
                data["asr_log"].append({"t": time.time(), "model": MODEL_LABEL,
                                        "asr": round(time.time() - t0, 2), "dur": round(wav_seconds(path), 2)})
                data["asr_log"] = data["asr_log"][-200:]; save(data)
                status.value = "تم التفريغ ✅ — اختر السورة والآيات (أو فعّل التعرّف التلقائي) ثم اضغط «صحّح»"
            except Exception as ex:
                status.value = f"تعذّر التفريغ: {ex}"
            pr.visible = False; page.update()
        picker.on_result = on_pick

        def pick(e):
            if busy["rec"]:
                status.value = "أوقف التسجيل أولاً"; page.update(); return
            picker.pick_files(dialog_title="اختر تسجيل التلاوة", allow_multiple=False,
                              file_type=ft.FilePickerFileType.CUSTOM, allowed_extensions=AUDIO_EXT)
        return [header("المقرئ الذكي (AI)", f"جلسة رقم #{data['session']}"),
                ft.Container(ft.Column([ft.Row([a_to, a_from, dd], alignment="end"), auto, mdl,
                                        ft.Row([mic], alignment="center"),
                                        ft.Row([ft.OutlinedButton("📁 رفع تسجيل جاهز من الجهاز", on_click=snd(pick)),
                                                ft.OutlinedButton("📂 فتح مجلد تسجيلاتي", on_click=snd(
                                                    lambda e: open_folder(RECORDINGS_DIR)))],
                                               alignment="center", wrap=True),
                                        status, inp,
                                        ft.FilledButton("صحّح تلاوتي", on_click=snd(check),
                                                        style=ft.ButtonStyle(bgcolor=GREEN, color="white")),
                                        pr, out], spacing=12), padding=16)]

    views = [home, mushaf, errors, hijab, reciter]

    def show(i):
        body.controls = views[i](); page.update()

    def on_nav(e):
        click(); show(e.control.selected_index)

    page.navigation_bar = ft.NavigationBar(
        bgcolor=CREAM, indicator_color=MINT, selected_index=0,
        on_change=on_nav,
        destinations=[ft.NavigationBarDestination(icon=ft.Icons.HOME_OUTLINED, label="الرئيسية"),
                      ft.NavigationBarDestination(icon=ft.Icons.MENU_BOOK, label="المصحف"),
                      ft.NavigationBarDestination(icon=ft.Icons.RULE, label="الأخطاء"),
                      ft.NavigationBarDestination(icon=ft.Icons.VISIBILITY_OFF, label="الحجب"),
                      ft.NavigationBarDestination(icon=ft.Icons.MIC, label="المقرئ")])

    def toggle_theme(e=None):
        if busy["rec"]:
            page.open(ft.SnackBar(T("أوقف التسجيل أولاً ثم بدّل الوضع", 13, c="white")))
            return
        data["dark"] = not data["dark"]; save(data)
        apply_theme(data["dark"])
        page.theme_mode = ft.ThemeMode.DARK if data["dark"] else ft.ThemeMode.LIGHT
        page.bgcolor = CREAM
        page.navigation_bar.bgcolor, page.navigation_bar.indicator_color = CREAM, MINT
        page.appbar.bgcolor = CREAM
        theme_btn.icon = ft.Icons.LIGHT_MODE if data["dark"] else ft.Icons.DARK_MODE
        show(page.navigation_bar.selected_index)

    theme_btn = ft.IconButton(ft.Icons.LIGHT_MODE if data["dark"] else ft.Icons.DARK_MODE,
                              tooltip="الوضع الداكن / الفاتح", on_click=snd(toggle_theme))
    page.appbar = ft.AppBar(title=ft.Text("تطبيق حفظ القرآن", size=18, weight=ft.FontWeight.BOLD),
                            toolbar_height=48, bgcolor=CREAM, elevation=0, center_title=True,
                            actions=[theme_btn])
    page.add(ft.SafeArea(body, expand=True))
    show(0)


ft.app(main)
