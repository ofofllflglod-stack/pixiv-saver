#!/usr/bin/env python3
"""
pixiv_telegram_bot.py - بوت تيليجرام: أرسل له رابط منشور pixiv فيحفظه في محادثتك كاملاً.

يُرسل لكل منشور: الصور الأصلية كملفات (document) + ملف info.json بكل بيانات pixiv،
والوصف فيه العنوان والفنان والرابط والوسوم كـ #هاشتاغ (فتبحث بها داخل تيليجرام).
لا يحتاج قرصاً دائماً: الملفات تُحمَّل مؤقتاً ثم تُحذف بعد رفعها.

الإعداد:
  1) في تيليجرام افتح @BotFather ← /newbot ← احصل على TOKEN.
  2) pip install requests
  3) export BOT_TOKEN="123:ABC..."
     python pixiv_telegram_bot.py
  4) أرسل /start للبوت، فيخبرك برقمك. ثم أوقف البوت وأعد تشغيله مع:
     export ALLOWED_USER_ID=رقمك
  اختياري: STORAGE_CHAT_ID (قناة خاصة أضفت البوت مديراً فيها)، PIXIV_COOKIE (للمحدود/R-18).

الاستخدام: أرسل رابطاً أو عدة روابط، أو ملف .txt فيه روابط (رابط في كل سطر).
الأوامر: /status  /retry  /help

وضع GitHub Actions (بدون تشغيل أي شيء بنفسك): python pixiv_telegram_bot.py --batch links.txt
(انظر save.yml: يعمل تلقائياً على خوادم GitHub المجانية ويكمل من حيث وقف.)
"""
import json
import os
import queue
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

try:
    import requests
except ImportError:
    sys.exit("ثبّت المكتبة أولاً: pip install requests")

TOKEN = os.environ.get("BOT_TOKEN", "")
OWNER = int(os.environ.get("ALLOWED_USER_ID", "0") or 0)
STORAGE = os.environ.get("STORAGE_CHAT_ID", "")
DELAY = float(os.environ.get("DELAY", "1.5"))
DB = os.environ.get("DB_PATH", "bot.db")
HDRS = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.pixiv.net/"}
Q = queue.Queue()
STATS = {"done": 0, "fail": 0}


# ------------------------------------------------------------------ تيليجرام
def tg(method, data=None, files=None, tries=5):
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    for k in range(tries):
        try:
            r = requests.post(url, data=data, files=files, timeout=120)
            js = r.json()
        except Exception:
            time.sleep(3 * (k + 1))
            continue
        if js.get("ok"):
            return js["result"]
        if r.status_code == 429:
            time.sleep(int(js.get("parameters", {}).get("retry_after", 5)) + 1)
            continue
        raise RuntimeError(js.get("description", "telegram error"))
    raise RuntimeError("تعذّر الاتصال بتيليجرام")


def say(text, chat=None):
    try:
        tg("sendMessage", {"chat_id": chat or OWNER, "text": text, "disable_web_page_preview": True})
    except Exception as e:
        print("say failed:", e)


def send_docs(chat, paths, first_caption, next_caption):
    """يرسل الملفات كمستندات (جودة أصلية)، 10 في كل مجموعة."""
    for gi in range(0, len(paths), 10):
        group = paths[gi:gi + 10]
        cap = (first_caption if gi == 0 else next_caption)[:1000]
        if len(group) == 1:
            with open(group[0], "rb") as f:
                tg("sendDocument", {"chat_id": chat, "caption": cap}, {"document": (group[0].name, f)})
        else:
            media, files, handles = [], {}, []
            try:
                for i, p in enumerate(group):
                    h = open(p, "rb")
                    handles.append(h)
                    files[f"f{i}"] = (p.name, h)
                    item = {"type": "document", "media": f"attach://f{i}"}
                    if i == 0:
                        item["caption"] = cap
                    media.append(item)
                tg("sendMediaGroup", {"chat_id": chat, "media": json.dumps(media)}, files)
            finally:
                for h in handles:
                    h.close()
        time.sleep(1)


# ------------------------------------------------------------------ pixiv
def session():
    s = requests.Session()
    s.headers.update(HDRS)
    if os.environ.get("PIXIV_COOKIE"):
        s.headers["Cookie"] = os.environ["PIXIV_COOKIE"]
    return s


def get_json(s, url, tries=4):
    for k in range(tries):
        r = s.get(url, timeout=30)
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(10 * (k + 1))
            continue
        r.raise_for_status()
        js = r.json()
        if js.get("error"):
            raise RuntimeError(js.get("message") or "pixiv error")
        return js["body"]
    raise RuntimeError("طلبات كثيرة أو الخادم لا يستجيب")


def download(s, url, dst, tries=4):
    for k in range(tries):
        try:
            with s.get(url, stream=True, timeout=60) as r:
                r.raise_for_status()
                expected = int(r.headers.get("Content-Length") or 0)
                with open(dst, "wb") as f:
                    for chunk in r.iter_content(1 << 16):
                        f.write(chunk)
            if expected and dst.stat().st_size != expected:
                raise IOError("التحميل ناقص")
            return
        except Exception:
            if k == tries - 1:
                raise
            time.sleep(3 * (k + 1))


def hashtag(t):
    t = re.sub(r"[^\w]+", "_", t, flags=re.U).strip("_")
    return "#" + t if t else ""


def clean(t):
    t = re.sub(r"<br\s*/?>", "\n", t or "", flags=re.I)
    return re.sub(r"<[^>]+>", "", t).strip()


def save_post(s, pid):
    chat = STORAGE or OWNER
    b = get_json(s, f"https://www.pixiv.net/ajax/illust/{pid}")
    tmp = Path(tempfile.mkdtemp(prefix=f"pix{pid}_"))
    try:
        paths = []
        if b.get("illustType") == 2:
            meta = get_json(s, f"https://www.pixiv.net/ajax/illust/{pid}/ugoira_meta")
            p = tmp / f"{pid}_ugoira.zip"
            download(s, meta["originalSrc"], p)
            paths.append(p)
        else:
            for k, pg in enumerate(get_json(s, f"https://www.pixiv.net/ajax/illust/{pid}/pages")):
                url = pg["urls"]["original"]
                p = tmp / f"{pid}_p{k}{Path(urlparse(url).path).suffix}"
                download(s, url, p)
                paths.append(p)
                time.sleep(DELAY)
        for p in paths:
            if p.stat().st_size > 49 * 1024 * 1024:
                raise RuntimeError(f"{p.name} أكبر من حد تيليجرام (50MB)")
        info = tmp / f"{pid}_info.json"
        info.write_text(json.dumps({"pid": pid, "source": f"https://www.pixiv.net/artworks/{pid}", "raw": b},
                                   ensure_ascii=False, indent=1), "utf-8")
        paths.append(info)
        tags = [t["tag"] for t in b["tags"]["tags"]]
        tagline = " ".join(x for x in map(hashtag, tags[:15]) if x)
        cap = (f"{b.get('illustTitle', '')}\n👤 {b.get('userName', '')}\n"
               f"🔗 https://www.pixiv.net/artworks/{pid}\n#pid_{pid} {tagline}\n"
               f"{(clean(b.get('illustComment')) or '')[:300]}")
        send_docs(chat, paths, cap, f"#pid_{pid} (تابع)")
        return b.get("illustTitle") or str(pid)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ قاعدة البيانات والطابور
def db():
    con = sqlite3.connect(DB, timeout=30)
    con.execute("CREATE TABLE IF NOT EXISTS posts (pid INTEGER PRIMARY KEY, status TEXT, note TEXT)")
    return con


def extract_ids(text):
    ids = []
    for m in re.finditer(r"artworks/(\d+)|illust_id=(\d+)|(?<![\w/])(\d{5,})(?![\w/])", text or ""):
        ids.append(int(next(g for g in m.groups() if g)))
    return list(dict.fromkeys(ids))


def enqueue(ids):
    con = db()
    new = old = 0
    for pid in ids:
        row = con.execute("SELECT status FROM posts WHERE pid=?", (pid,)).fetchone()
        if row and row[0] == "done":
            old += 1
        elif row and row[0] == "pending":
            continue
        else:
            con.execute("INSERT OR REPLACE INTO posts VALUES (?, 'pending', NULL)", (pid,))
            Q.put(pid)
            new += 1
    con.commit()
    con.close()
    return new, old


def process_one(s, pid):
    con = db()
    try:
        title = save_post(s, pid)
        con.execute("UPDATE posts SET status='done', note=? WHERE pid=?", (title, pid))
        STATS["done"] += 1
        print("✓", pid, title)
    except Exception as e:
        con.execute("UPDATE posts SET status='error', note=? WHERE pid=?", (str(e)[:200], pid))
        STATS["fail"] += 1
        print("✗", pid, e)
    con.commit()
    con.close()


def worker():
    s = session()
    n = 0
    while True:
        pid = Q.get()
        process_one(s, pid)
        n += 1
        if Q.empty():
            say(f"✅ انتهى الطابور: نجح {STATS['done']} · فشل {STATS['fail']}" + (" (اكتب /retry للفاشل)" if STATS["fail"] else ""))
            STATS["done"] = STATS["fail"] = n = 0
        elif n % 25 == 0:
            say(f"⏳ تقدّم: {STATS['done'] + STATS['fail']} تمّت · {Q.qsize()} متبقية")
        time.sleep(DELAY)


# ------------------------------------------------------------------ الرسائل
HELP = ("أرسل رابط منشور pixiv (أو عدة روابط، أو ملف .txt فيه روابط) فأحفظه هنا.\n"
        "/status الحالة · /retry إعادة الفاشل · /help")


def handle(u):
    m = u.get("message") or u.get("channel_post")
    if not m:
        return
    uid = (m.get("from") or {}).get("id")
    text = m.get("text") or m.get("caption") or ""
    if not OWNER:
        say(f"رقمك هو: {uid}\nأوقف البوت وأعد تشغيله مع:\nexport ALLOWED_USER_ID={uid}", m["chat"]["id"])
        return
    if uid != OWNER:
        return
    if text.startswith("/start") or text.startswith("/help"):
        return say(HELP)
    if text.startswith("/status"):
        con = db()
        c = dict(con.execute("SELECT status, COUNT(*) FROM posts GROUP BY status").fetchall())
        con.close()
        return say(f"محفوظ: {c.get('done', 0)} · في الطابور: {c.get('pending', 0)} · فاشل: {c.get('error', 0)}")
    if text.startswith("/retry"):
        con = db()
        ids = [r[0] for r in con.execute("SELECT pid FROM posts WHERE status='error'")]
        con.close()
        new, _ = enqueue(ids)
        return say(f"أُعيدت المحاولة لـ {new} منشور.")
    doc = m.get("document")
    if doc and doc.get("file_size", 0) <= 20 * 1024 * 1024:
        try:
            path = tg("getFile", {"file_id": doc["file_id"]})["file_path"]
            text += "\n" + requests.get(f"https://api.telegram.org/file/bot{TOKEN}/{path}", timeout=60).text
        except Exception as e:
            return say(f"تعذّر قراءة الملف: {e}")
    ids = extract_ids(text)
    if not ids:
        return say("لم أجد رابط pixiv صالحاً. " + HELP)
    new, old = enqueue(ids)
    say(f"تمت إضافة {new} منشور جديد" + (f" · {old} محفوظ سابقاً" if old else "") + ("" if new else ""))


def batch(path):
    """وضع الدفعة (لـ GitHub Actions): يقرأ الروابط من ملف، يحفظ، ويسجّل التقدم في done.txt / failed.txt."""
    done_f, fail_f = Path("done.txt"), Path("failed.txt")
    skip = set()
    for f in (done_f, fail_f):
        if f.exists():
            skip |= set(f.read_text().split())
    ids = [i for i in extract_ids(Path(path).read_text("utf-8")) if str(i) not in skip]
    if not ids:
        print("لا شيء جديد.")
        return
    deadline = time.time() + float(os.environ.get("MAX_HOURS", "5.2")) * 3600
    s = session()
    ok = 0
    streak = []  # إخفاقات متتالية لم تُسجَّل بعد (قد تكون حجباً من pixiv وليست فشلاً حقيقياً)
    for n, pid in enumerate(ids, 1):
        if time.time() > deadline:
            say(f"⏸ توقفت لانتهاء الوقت. تمّ {ok}، متبقٍ {len(ids) - n + 1}. سيكمل التشغيل التالي تلقائياً.")
            return
        try:
            save_post(s, pid)
            ok += 1
            with done_f.open("a") as f:
                f.write(f"{pid}\n")
            if streak:  # نجاح بعد إخفاقات: كانت إخفاقات حقيقية (منشور محذوف مثلاً)
                with fail_f.open("a") as f:
                    f.write("".join(f"{x}\n" for x in streak))
                streak = []
            print("✓", pid)
        except Exception as e:
            streak.append(pid)
            print("✗", pid, e)
            if len(streak) >= 5:
                say(f"⛔ فشلت 5 منشورات متتالية (آخر خطأ: {str(e)[:120]}). غالباً pixiv يحجب هذا الخادم أو الكوكي منتهٍ. أوقفت التشغيل ولم أسجّلها فاشلة.")
                return
        if n % 50 == 0:
            say(f"⏳ تقدّم: {ok} محفوظ · {len(ids) - n} متبقٍ")
        time.sleep(DELAY)
    if streak:
        with fail_f.open("a") as f:
            f.write("".join(f"{x}\n" for x in streak))
    say(f"✅ انتهت الدفعة: محفوظ {ok}" + (f" · فشل {len(streak)} (في failed.txt)" if streak else ""))


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--batch":
        if not TOKEN or not OWNER:
            sys.exit("ضع BOT_TOKEN و ALLOWED_USER_ID")
        return batch(sys.argv[2])
    if not TOKEN:
        sys.exit("ضع BOT_TOKEN أولاً (من @BotFather). اقرأ التعليمات في أعلى الملف.")
    con = db()
    for (pid,) in con.execute("SELECT pid FROM posts WHERE status='pending'").fetchall():
        Q.put(pid)
    con.close()
    threading.Thread(target=worker, daemon=True).start()
    print("البوت يعمل. أرسل له /start في تيليجرام." + ("" if OWNER else " (لم يُضبط ALLOWED_USER_ID بعد)"))
    offset = None
    while True:
        try:
            ups = tg("getUpdates", {"timeout": 50, **({"offset": offset} if offset else {})})
            for u in ups:
                offset = u["update_id"] + 1
                try:
                    handle(u)
                except Exception as e:
                    print("handle error:", e)
        except Exception as e:
            print("poll error:", e)
            time.sleep(5)


if __name__ == "__main__":
    main()
  
