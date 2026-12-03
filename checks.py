"""Проверка чека на подозрительность.

Ни одна проверка не даёт 100% гарантии. Поэтому перевод создаётся только после того,
как создатель сам подтвердит: «деньги поступили».

Уровни замечаний:
  high — почти наверняка обман (тот же чек уже был, тот же номер операции);
  mid  — серьёзное несовпадение (сумма, старая дата, файл из редактора);
  low  — подсказка, сверьте глазами (слабые признаки, нечитаемый чек).
"""
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone

try:
    from PIL import Image, ImageChops, ExifTags
except ImportError:  # без Pillow работают только проверки текста PDF
    Image = None

TZ = timezone(timedelta(hours=float(os.environ.get("TZ_OFFSET", "5"))))
MAX_AGE_H = 48            # чек старше — подозрительный
HASH_DIST = 24            # насколько «похожие» картинки считаем одним чеком (из 256 бит)

EDITORS = re.compile(r"photoshop|gimp|canva|picsart|snapseed|lightroom|pixlr|fotor|paint\.net|"
                     r"illustrator|coreldraw|affinity|inshot|meitu|polarr|photopea", re.I)
PDF_EDITORS = re.compile(r"microsoft|word|excel|libreoffice|openoffice|photoshop|canva|ilovepdf|"
                         r"smallpdf|pdf24|sejda|foxit phantom|pdfescape|nitro|wps|google docs", re.I)

CUR_WORDS = {
    "USD": r"\$|usd|долл",
    "UZS": r"\bсум\b|\bso'?m\b|\buzs\b|\bсўм\b|\bсумов\b",
    "KZT": r"₸|\bkzt\b|тенге|\bтг\b",
    "RUB": r"₽|rub|руб",
}
OP_KEYS = (r"(?:№\s*операции|номер\s+операции|id\s+операции|код\s+операции|номер\s+(?:чека|квитанции|документа|транзакции)|"
           r"квитанция\s*№|чек\s*№|transaction\s*id|txn\s*id|rrn|operation\s*(?:id|no)|tranzaksiya|chek\s*raqami|№)")


# ---------- картинка ----------
def _open_image(data: bytes):
    if Image is None:
        return None
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
        return im
    except Exception:
        return None


def dhash(im, n=16) -> str:
    """Перцептивный «отпечаток» 256 бит: совпадает у пересжатых/уменьшенных копий,
    но различает разные чеки с похожим макетом."""
    from PIL import ImageFilter
    g = im.convert("L")
    # обрезаем светлые поля (по порогу, чтобы шум JPEG не мешал)
    bbox = g.point(lambda p: 255 if p < 160 else 0).getbbox()
    if bbox:
        g = g.crop(bbox)
    g = g.resize((256, 256), Image.LANCZOS).filter(ImageFilter.GaussianBlur(2))
    g = g.resize((n + 1, n), Image.BOX)
    px = list(g.getdata())
    bits = 0
    for row in range(n):
        for col in range(n):
            bits = (bits << 1) | (px[row * (n + 1) + col] > px[row * (n + 1) + col + 1])
    return f"{bits:0{n * n // 4}x}"


def hamming(a: str, b: str) -> int:
    if len(a) != len(b):       # отпечатки разных версий не сравниваем
        return 10 ** 6
    return bin(int(a, 16) ^ int(b, 16)).count("1")


def exif_info(im) -> dict:
    out = {}
    try:
        ex = im.getexif()
        for k, v in ex.items():
            name = ExifTags.TAGS.get(k, k)
            if name in ("Software", "DateTime", "Make", "Model"):
                out[name] = str(v)
        sub = ex.get_ifd(0x8769) if hasattr(ex, "get_ifd") else {}
        for k, v in (sub or {}).items():
            if ExifTags.TAGS.get(k) == "DateTimeOriginal":
                out["DateTimeOriginal"] = str(v)
    except Exception:
        pass
    return out


def ela_score(im) -> float:
    """Error Level Analysis: насколько один участок «выбивается» после пересжатия JPEG.
    Слабый признак — на скриншотах часто ложные срабатывания."""
    try:
        rgb = im.convert("RGB")
        rgb.thumbnail((1000, 1000))
        buf = io.BytesIO()
        rgb.save(buf, "JPEG", quality=90)
        diff = ImageChops.difference(rgb, Image.open(io.BytesIO(buf.getvalue()))).convert("L")
        w, h = diff.size
        bs = 32
        blocks = []
        for y in range(0, h - bs + 1, bs):
            for x in range(0, w - bs + 1, bs):
                region = diff.crop((x, y, x + bs, y + bs))
                blocks.append(sum(region.getdata()) / (bs * bs))
        if len(blocks) < 20:
            return 0.0
        blocks.sort()
        median = blocks[len(blocks) // 2] or 0.1
        top = sum(blocks[-3:]) / 3
        return top / median
    except Exception:
        return 0.0


# ---------- текст ----------
def ocr_image(im) -> str:
    if not shutil.which("tesseract"):
        return ""
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "c.png")
        g = im.convert("L")
        if g.width < 1200:  # мелкие скриншоты увеличиваем — так OCR точнее
            k = 1200 / g.width
            g = g.resize((1200, int(g.height * k)), Image.LANCZOS)
        g.save(p)
        langs = "rus+eng"
        try:
            have = subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True, timeout=10).stdout
            if "uzb" in have.split():
                langs += "+uzb"
        except Exception:
            pass
        try:
            r = subprocess.run(["tesseract", p, "stdout", "-l", langs, "--psm", "6"],
                               capture_output=True, text=True, timeout=60)
            return r.stdout
        except Exception:
            return ""


def pdf_text_and_meta(data: bytes):
    text, meta = "", {}
    m = re.search(rb"/Producer\s*\((.*?)\)", data)
    if m:
        meta["Producer"] = m.group(1).decode("latin-1", "ignore")
    m = re.search(rb"/Creator\s*\((.*?)\)", data)
    if m:
        meta["Creator"] = m.group(1).decode("latin-1", "ignore")
    if shutil.which("pdftotext"):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "c.pdf")
            open(p, "wb").write(data)
            try:
                text = subprocess.run(["pdftotext", "-layout", p, "-"], capture_output=True,
                                      text=True, timeout=30).stdout
            except Exception:
                text = ""
    return text, meta


def pdf_first_page_image(data: bytes):
    if not shutil.which("pdftoppm") or Image is None:
        return None
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "c.pdf")
        open(p, "wb").write(data)
        try:
            subprocess.run(["pdftoppm", "-png", "-r", "150", "-f", "1", "-l", "1", p, os.path.join(d, "pg")],
                           capture_output=True, timeout=30)
            files = [f for f in os.listdir(d) if f.startswith("pg")]
            return Image.open(os.path.join(d, files[0])) if files else None
        except Exception:
            return None


def read_qr(im) -> list:
    out = []
    if im is None:
        return out
    if shutil.which("zbarimg"):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "q.png")
            im.convert("RGB").save(p)
            try:
                r = subprocess.run(["zbarimg", "--quiet", "--raw", p], capture_output=True, text=True, timeout=20)
                out = [x.strip() for x in r.stdout.splitlines() if x.strip()]
            except Exception:
                pass
    if not out:
        try:
            import cv2
            import numpy as np
            arr = cv2.cvtColor(np.array(im.convert("RGB")), cv2.COLOR_RGB2BGR)
            val, _, _ = cv2.QRCodeDetector().detectAndDecode(arr)
            if val:
                out = [val]
        except Exception:
            pass
    return out[:3]


def _num(s: str):
    s = s.replace(" ", " ").strip()
    s = re.sub(r"(?<=\d)[ '](?=\d{3}\b)", "", s)          # 1 200 000 -> 1200000
    if re.search(r"\d,\d{2}$", s):                         # 1200,50 -> 1200.50
        s = s[:-3].replace(",", "").replace(".", "") + "." + s[-2:]
    else:
        s = s.replace(",", "")
    try:
        return float(s)
    except ValueError:
        return None


def parse_text(text: str) -> dict:
    low = text.lower()
    res = {"amounts": [], "currency": None, "date": None, "op_no": None}
    # валюта: какая чаще встречается
    counts = {c: len(re.findall(p, low)) for c, p in CUR_WORDS.items()}
    cur = max(counts, key=counts.get)
    res["currency"] = cur if counts[cur] else None
    # суммы: сначала из строк со словами «сумма/итого/amount…» или с валютой
    num_re = re.compile(r"(?<![\d.,A-Za-zА-Яа-я])(\d{1,3}(?:[ \u00a0']\d{3})+(?:[.,]\d{1,2})?|\d{1,9}(?:[.,]\d{1,2})?)(?![\d])")
    key_re = re.compile(r"сумм|итог|к оплате|переведено|списано|amount|total|summa|jami|" +
                        "|".join(CUR_WORDS.values()), re.I)
    date_re = re.compile(r"\d{1,2}[./-]\d{1,2}[./-]\d{2,4}|\d{1,2}:\d{2}(?::\d{2})?")
    pref, other = [], []
    for line in text.splitlines():
        if re.search(OP_KEYS, line, re.I) and not re.search(r"сумм|amount|summa", line, re.I):
            continue                      # строка с номером операции — не сумма
        if re.search(r"дата|date|sana|время|vaqt", line, re.I):
            continue                      # строка с датой — не сумма
        clean = date_re.sub(" ", line)
        vals = [v for v in (_num(m.group(1)) for m in num_re.finditer(clean)) if v and v >= 1]
        (pref if key_re.search(line) else other).extend(vals)
    res["amounts"] = pref or other
    # дата
    for pat, fmt in ((r"(\d{2})[./-](\d{2})[./-](\d{4})", "dmy"), (r"(\d{4})-(\d{2})-(\d{2})", "ymd"),
                     (r"(\d{2})[./](\d{2})[./](\d{2})\b", "dmy2")):
        m = re.search(pat, text)
        if m:
            try:
                a, b, c = (int(x) for x in m.groups())
                d = (datetime(c, b, a) if fmt == "dmy" else datetime(a, b, c) if fmt == "ymd"
                     else datetime(2000 + c, b, a))
                tm = re.search(r"(\d{1,2}):(\d{2})", text[m.end():m.end() + 25])
                if tm:
                    d = d.replace(hour=int(tm.group(1)) % 24, minute=int(tm.group(2)) % 60)
                res["date"] = d.replace(tzinfo=TZ).isoformat()
                break
            except ValueError:
                continue
    # номер операции
    m = re.search(OP_KEYS + r"[\s:#№.-]*([A-ZА-Я0-9][A-ZА-Я0-9-]{5,})", text, re.I)
    if m:
        res["op_no"] = norm_op(m.group(1))
    return res


_LOOK = str.maketrans("АВЕКМНОРСТУХ", "ABEKMHOPCTYX")


def norm_op(s: str) -> str:
    """Номер операции: кириллицу-«двойников» → латиница (OCR путает ТХ и TX)."""
    return s.upper().translate(_LOOK)


# ---------- снимок данных из базы (чтобы анализ шёл в отдельном потоке) ----------
class Snapshot:
    def __init__(self, db, exclude_tid=None):
        self.hashes = db.check_hashes(exclude_tid) if db is not None else []
        self.ops = {}
        if db is not None:
            for r in db.conn.execute("SELECT id, check_result FROM transfers WHERE check_result IS NOT NULL "
                                     "AND id != ?", (exclude_tid or 0,)):
                try:
                    op = (json.loads(r["check_result"]).get("info") or {}).get("op_no")
                except (ValueError, TypeError):
                    op = None
                if op and op not in self.ops:
                    self.ops[op] = r["id"]

    def check_hashes(self, exclude_tid=None):
        return self.hashes

    def find_op_no(self, op_no, exclude_tid=None):
        return self.ops.get(op_no)


# ---------- главная функция ----------
def analyze(data: bytes, filename: str, amount_usd: float, amount_uzs: float, db=None, exclude_tid=None) -> dict:
    flags, info = [], {}
    is_pdf = data[:4] == b"%PDF" or filename.lower().endswith(".pdf")

    def flag(level, text):
        flags.append({"level": level, "text": text})

    if is_pdf:
        text, meta = pdf_text_and_meta(data)
        info["pdf"] = meta
        tool = " ".join(meta.values())
        if PDF_EDITORS.search(tool):
            flag("mid", f"PDF создан в программе «{tool[:60]}», а не в банковском приложении")
        im = pdf_first_page_image(data)
        if not text.strip() and im is not None:
            text = ocr_image(im)
    else:
        im = _open_image(data)
        if im is None:
            return {"flags": [{"level": "mid", "text": "Файл чека не открывается как картинка"}],
                    "info": info, "verdict": "suspicious"}
        ex = exif_info(im)
        info["exif"] = ex
        if EDITORS.search(ex.get("Software", "")):
            flag("mid", f"Фото сохранено в редакторе «{ex['Software'][:40]}»")
        dto = ex.get("DateTimeOriginal") or ex.get("DateTime")
        if dto:
            try:
                d = datetime.strptime(dto[:19], "%Y:%m:%d %H:%M:%S").replace(tzinfo=TZ)
                if datetime.now(TZ) - d > timedelta(hours=MAX_AGE_H):
                    flag("mid", f"Фото сделано давно: {d:%d.%m.%Y %H:%M}")
            except ValueError:
                pass
        if (im.format or "").upper() == "JPEG" and (ex.get("Make") or ex.get("Model")):
            # только для фото с камеры: на скриншотах этот анализ даёт ложные тревоги
            score = ela_score(im)
            info["ela"] = round(score, 1)
            if score > 8:
                flag("low", "Похоже, участок картинки редактировали (анализ «склеек») — сверьте цифры глазами")
        text = ocr_image(im)

    # 1. повтор картинки
    if im is not None and Image is not None:
        try:
            info["hash"] = dhash(im)
        except Exception:
            pass
    if db is not None and info.get("hash"):
        for tid, h in db.check_hashes(exclude_tid):
            if hamming(info["hash"], h) <= HASH_DIST:
                flag("high", f"Этот же чек уже был загружен в переводе №{tid}")
                break

    # 2. текст: сумма, валюта, дата, номер операции
    info["text_len"] = len(text.strip())
    p = parse_text(text) if text.strip() else {"amounts": [], "currency": None, "date": None, "op_no": None}
    info.update({k: p[k] for k in ("currency", "date", "op_no")})
    info["amount_max"] = max(p["amounts"]) if p["amounts"] else None
    if not text.strip():
        flag("low", "Текст на чеке не распознан — сверьте сумму и дату глазами")
    else:
        targets = {"USD": amount_usd, "UZS": amount_uzs}
        cur = p["currency"]
        if cur in targets and targets[cur]:
            want = float(targets[cur])
            if not any(abs(a - want) <= max(0.01, want * 0.001) for a in p["amounts"]):
                flag("mid", f"Сумма перевода {_f(want)} {cur} не найдена на чеке "
                            f"(на чеке: {_f(info['amount_max'])} {cur})" if info["amount_max"] else
                            f"Сумма перевода {_f(want)} {cur} не найдена на чеке")
        elif cur:
            info["note"] = (f"Чек в другой валюте ({cur}): на чеке {_f(info['amount_max'])} {cur} — сверьте сами"
                            if info["amount_max"] else f"Чек в валюте {cur}")
        elif info["amount_max"]:
            info["note"] = f"Валюта на чеке не определена. Сумма на чеке: {_f(info['amount_max'])} — сверьте сами"
        if p["date"]:
            d = datetime.fromisoformat(p["date"])
            now = datetime.now(TZ)
            if d - now > timedelta(hours=12):
                flag("mid", f"Дата на чеке в будущем: {d:%d.%m.%Y}")
            elif now - d > timedelta(hours=MAX_AGE_H):
                flag("mid", f"Чек старый: дата на чеке {d:%d.%m.%Y}")
        else:
            flag("low", "Дата на чеке не найдена")
        if p["op_no"] and db is not None:
            other = db.find_op_no(p["op_no"], exclude_tid)
            if other:
                flag("high", f"Номер операции {p['op_no']} уже был в переводе №{other}")

    # 3. QR-код
    qr = read_qr(im)
    if qr:
        info["qr"] = qr

    order = {"high": 0, "mid": 1, "low": 2}
    flags.sort(key=lambda f: order[f["level"]])
    verdict = "suspicious" if any(f["level"] in ("high", "mid") for f in flags) else (
        "attention" if flags else "ok")
    return {"flags": flags, "info": info, "verdict": verdict}


def _f(v) -> str:
    v = float(v)
    return (f"{v:,.0f}" if abs(v - round(v)) < 1e-9 else f"{v:,.2f}").replace(",", " ")


def summary_lines(res: dict) -> list:
    """Короткий текст для бота/приложения."""
    icon = {"high": "🔴", "mid": "🟠", "low": "🟡"}
    lines = []
    v = res.get("verdict")
    if v == "suspicious":
        lines.append("⚠️ ЧЕК ПОДОЗРИТЕЛЬНЫЙ:")
    elif v == "attention":
        lines.append("🟡 Чек: есть замечания:")
    else:
        lines.append("✅ Чек: автоматические проверки замечаний не нашли")
    for f in res.get("flags", []):
        lines.append(f"{icon[f['level']]} {f['text']}")
    info = res.get("info", {})
    if info.get("note"):
        lines.append("ℹ️ " + info["note"])
    if info.get("qr"):
        lines.append("🔗 QR-код на чеке: " + info["qr"][0][:150])
    return lines


def to_json(res) -> str:
    return json.dumps(res, ensure_ascii=False)
