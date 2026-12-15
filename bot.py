"""25-407 guruh uchun dars jadvali eslatuvchi Telegram bot.

Imkoniyatlar:
  * har kuni 07:00 da shu kunning darslari (vaqt, xona, o'qituvchi) yuboriladi
  * har bir dars boshlanishidan 10 daqiqa oldin eslatma keladi
  * tugmalar / buyruqlar: Bugun, Ertaga, Bu hafta, Keyingi dars, Bo'sh xonalar,
    Ustozlar (tanlangan ustozning bugungi darslari), Hozirgi darslar (shu daqiqada o'tilayotgan barcha darslar)
"""
from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

BASE = Path(__file__).parent
load_dotenv(BASE / ".env")

TZ = ZoneInfo(os.getenv("TIMEZONE", "Asia/Tashkent"))
MORNING_AT = time.fromisoformat(os.getenv("MORNING_TIME", "07:00"))
REMIND_MIN = int(os.getenv("REMIND_MINUTES", "10"))
SEND_ON_FREE_DAYS = os.getenv("SEND_ON_FREE_DAYS", "1") == "1"
STATE_FILE = Path(os.getenv("STATE_FILE", BASE / "state.json"))
TICK_SECONDS = 30  # jadval har 30 soniyada tekshiriladi
GRACE_SECONDS = 300  # bot biroz kechiksa (uxlab turgan bo'lsa) ham eslatma yuboriladi, lekin undan keyin emas
PORT = int(os.getenv("PORT", "10000"))  # Render shu portni kutadi

log = logging.getLogger("dars-bot")

# --------------------------------------------------------------------------- #
#  Matnlar
# --------------------------------------------------------------------------- #
DAY_NAMES = ["Dushanba", "Seshanba", "Chorshanba", "Payshanba", "Juma", "Shanba", "Yakshanba"]
MONTHS = ["yanvar", "fevral", "mart", "aprel", "may", "iyun",
          "iyul", "avgust", "sentabr", "oktabr", "noyabr", "dekabr"]

BTN_TODAY, BTN_TOMORROW = "📅 Bugun", "🌅 Ertaga"
BTN_WEEK, BTN_NEXT = "🗓 Bu hafta", "⏭ Keyingi dars"
BTN_ROOMS = "🚪 Bo'sh xonalar"
BTN_TEACHERS, BTN_NOW = "👨‍🏫 Ustozlar", "🔴 Hozirgi darslar"

SUBJECT_ICONS = [
    ("python", "🐍"), ("java", "☕"), ("big data", "📊"), ("database", "🗄"),
    ("english", "🇬🇧"), ("professional practice", "💼"), ("math", "📐"),
    ("ai", "🤖"), ("cloud", "☁️"),
]
SUBJECT_UZ = {"Practice": "Amaliyot", "Lecture": "Ma'ruza"}


def fmt_date(d: date) -> str:
    return f"{DAY_NAMES[d.weekday()]}, {d.day}-{MONTHS[d.month - 1]}"


def e(s: str) -> str:
    return html.escape(s, quote=False)


# --------------------------------------------------------------------------- #
#  Jadval
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Lesson:
    day: int  # 0 = dushanba
    start: time
    end: time
    subject: str
    teacher: str
    room: str
    groups: tuple[str, ...]
    course: int | None = None  # all_lessons.json dan: 1, 2, 3, 4

    @property
    def title(self) -> str:
        return re.sub(r"\s*\((Practice|Lecture)\)\s*$", "", self.subject).strip()

    @property
    def kind(self) -> str | None:
        m = re.search(r"\((Practice|Lecture)\)\s*$", self.subject)
        return SUBJECT_UZ[m.group(1)] if m else None

    @property
    def icon(self) -> str:
        low = self.subject.lower()
        for key, icon in SUBJECT_ICONS:
            if key in low:
                return icon
        return "📘"

    @property
    def room_uz(self) -> str:
        m = re.match(r"^(\d+)\s*(.*)$", self.room)
        if not m:
            return self.room or "—"
        num, rest = m.groups()
        rest = rest.lower()
        if "lecture" in rest:
            return f"{num}-xona (ma'ruza zali)"
        if "lab" in rest:
            return f"{num}-xona (laboratoriya)"
        return f"{num}-xona"

    def hours(self, sep: str = "–") -> str:
        return f"{self.start:%H:%M} {sep} {self.end:%H:%M}"

    def start_dt(self, d: date) -> datetime:
        return datetime.combine(d, self.start, tzinfo=TZ)

    def end_dt(self, d: date) -> datetime:
        return datetime.combine(d, self.end, tzinfo=TZ)

    def shared_with(self, own_group: str) -> list[str]:
        return [g.split(" ")[0] for g in self.groups if g.split(" ")[0] != own_group]


def load_schedule(path: Path = BASE / "schedule.json") -> tuple[str, list[Lesson]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    lessons = [
        Lesson(
            day=l["day"],
            start=time.fromisoformat(l["start"]),
            end=time.fromisoformat(l["end"]),
            subject=l["subject"],
            teacher=l["teacher"],
            room=l["room"],
            groups=tuple(l.get("groups", [])),
        )
        for l in data["lessons"]
    ]
    lessons.sort(key=lambda l: (l.day, l.start))
    return data["group"], lessons


GROUP, LESSONS = load_schedule()


def lessons_on(d: date) -> list[Lesson]:
    return [l for l in LESSONS if l.day == d.weekday()]


def next_lesson(now: datetime) -> tuple[date, Lesson] | None:
    for offset in range(8):
        d = now.date() + timedelta(days=offset)
        for l in lessons_on(d):
            if l.start_dt(d) > now:
                return d, l
    return None


# --------------------------------------------------------------------------- #
#  Barcha guruh va ustozlar (all_lessons.json)
# --------------------------------------------------------------------------- #
def load_all_lessons(path: Path = BASE / "all_lessons.json") -> list[Lesson]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return []
    out = [
        Lesson(
            day=l["day"], start=time.fromisoformat(l["start"]), end=time.fromisoformat(l["end"]),
            subject=l["subject"], teacher=l["teacher"], room=l["room"], groups=tuple(l.get("groups", [])),
            course=l.get("course"),
        )
        for l in data["lessons"]
    ]
    out.sort(key=lambda l: (l.day, l.start, l.room))
    return out


ALL_LESSONS = load_all_lessons()
HIDE_IN_NOW_COURSES: set = set()  # "Hozirgi darslar" da ko'rsatilmaydigan kurslar (Ustozlar va Bo'sh xonalar buni hisobga olmaydi)
HIDE_NOTE = (
    "\n\n<i>ℹ️ " + ", ".join(f"{c}-kurs" for c in sorted(HIDE_IN_NOW_COURSES)) + " darslari bu ro'yxatda ko'rsatilmaydi.</i>"
    if HIDE_IN_NOW_COURSES else ""
)


def teacher_id(name: str) -> str:
    """Tugma uchun qisqa va barqaror identifikator (ro'yxat o'zgarsa ham eski tugmalar adashmaydi)."""
    return hashlib.sha1(name.encode("utf-8")).hexdigest()[:8]


TEACHERS: list[str] = sorted({l.teacher for l in ALL_LESSONS if l.teacher})
TEACHER_BY_ID: dict[str, str] = {teacher_id(t): t for t in TEACHERS}


def group_numbers(l: Lesson) -> str:
    """Guruh raqamlari: '25-406 (UZ)', '25-407 (UZ)' -> '25-406, 25-407'."""
    nums = [g.split(" ")[0] for g in l.groups if g.strip()]
    return ", ".join(nums) if nums else "—"


def split_message(parts: list[str], limit: int = 3800) -> list[str]:
    """Uzun xabarni Telegram chegarasidan (4096) oshirmay, bloklar chegarasida bo'ladi."""
    out, cur = [], ""
    for p in parts:
        if cur and len(cur) + len(p) + 1 > limit:
            out.append(cur)
            cur = p
        else:
            cur = f"{cur}\n{p}" if cur else p
    if cur:
        out.append(cur)
    return out


def teacher_message(name: str, now: datetime) -> str:
    """Tanlangan ustozning bugungi barcha darslari; hozir o'tilayotgani ajratib ko'rsatiladi."""
    d = now.date()
    items = sorted((l for l in ALL_LESSONS if l.teacher == name and l.day == d.weekday()), key=lambda l: l.start)
    head = f"<b>👨‍🏫 {e(name)}</b>\n📆 <i>{fmt_date(d)}</i> · ⏱ {now:%H:%M}"
    if not items:
        later = sorted((l for l in ALL_LESSONS if l.teacher == name), key=lambda l: (l.day, l.start))
        nxt = next((l for l in later if l.day > d.weekday()), later[0] if later else None)
        tail = f"\n\n<i>Keyingi dars: {DAY_NAMES[nxt.day]}, {nxt.start:%H:%M}</i>" if nxt else ""
        return f"{head}\n\n🎉 <b>Bugun darsi yo'q.</b>{tail}"

    current = next((l for l in items if l.start_dt(d) <= now < l.end_dt(d)), None)
    upcoming = next((l for l in items if l.start_dt(d) > now), None)
    if current:
        now_line = (f"🔴 <b>HOZIR dars o'tmoqda:</b> {e(group_numbers(current))} guruh · "
                    f"🚪 {e(current.room_uz)} · {current.end:%H:%M} gacha")
    elif upcoming:
        now_line = f"⏳ Hozir dars o'tmayapti. Keyingi dars <b>{upcoming.start:%H:%M}</b> da ({e(group_numbers(upcoming))})."
    else:
        now_line = "✅ Bugungi darslar tugagan."
    out = [head, "", now_line, f"\n🎯 <b>Bugun {len(items)} ta dars:</b>"]
    for i, l in enumerate(items, 1):
        is_now = l is current
        done = now >= l.end_dt(d)
        mark = "  🔴 <b>HOZIR</b>" if is_now else ("  ✅" if done else "")
        kind = f" · 🏷 {l.kind}" if l.kind else ""
        lines = [
            f"{l.icon} <b>{i}. {e(l.title)}</b>{mark}",
            f"🕘 <b>{l.hours()}</b>{kind}",
            f"👥 Guruh: <b>{e(group_numbers(l))}</b> · 🚪 <b>{e(l.room_uz)}</b>",
        ]
        out.append("<blockquote>" + "\n".join(lines) + "</blockquote>")
    return "\n".join(out)


def now_messages(now: datetime) -> list[str]:
    """Shu daqiqada o'tilayotgan barcha darslar: xona, ustoz, fan, amaliyot/ma'ruza."""
    d = now.date()
    shown = [l for l in ALL_LESSONS if l.course not in HIDE_IN_NOW_COURSES]
    running = sorted((l for l in shown if l.day == d.weekday() and l.start_dt(d) <= now < l.end_dt(d)),
                     key=lambda l: (int(re.match(r"\d+", l.room).group()) if re.match(r"\d+", l.room) else 9999, l.room))
    head = f"<b>🔴 HOZIRGI DARSLAR</b>\n📆 <i>{fmt_date(d)}</i> · ⏱ <b>{now:%H:%M}</b>"
    if not running:
        today = sorted((l for l in shown if l.day == d.weekday() and l.start_dt(d) > now), key=lambda l: l.start)
        if today:
            t = today[0].start
            n = len({l for l in today if l.start == t})
            tail = f"Keyingi para <b>{t:%H:%M}</b> da boshlanadi ({n} ta dars)."
        else:
            tail = "Bugungi darslar tugagan yoki bugun dars yo'q."
        return [f"{head}\n\n😴 Hozir dars o'tilmayapti.\n{tail}{HIDE_NOTE}"]
    parts = [head, f"\n🎯 <b>{len(running)} ta dars o'tilmoqda</b>\n"]
    for l in running:
        kind = f" · 🏷 <b>{l.kind}</b>" if l.kind else ""
        lines = [
            f"🚪 <b>{e(l.room_uz)}</b> · {l.hours()}",
            f"{l.icon} {e(l.title)}{kind}",
            f"👨‍🏫 {e(l.teacher) if l.teacher else '—'}",
        ]
        parts.append("<blockquote>" + "\n".join(lines) + "</blockquote>")
    if HIDE_NOTE:
        parts.append("\n" + HIDE_NOTE.strip())
    return split_message(parts)


# --------------------------------------------------------------------------- #
#  Xonalar bandligi (rooms.json — barcha guruhlarning jadvalidan)
# --------------------------------------------------------------------------- #
def load_rooms(path: Path = BASE / "rooms.json") -> tuple[list[str], list[tuple[time, time]], set[tuple]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return [], [], set()
    slots = [(time.fromisoformat(a), time.fromisoformat(b)) for a, b in data["slots"]]
    busy = {(d, a, b, r) for d, a, b, r in data["busy"]}
    return data["rooms"], slots, busy


ROOMS, SLOTS, BUSY = load_rooms()


def room_label(room: str) -> str:
    m = re.match(r"^(\d+)\s*(.*)$", room)
    if not m:
        return room
    num, rest = m.groups()
    rest = rest.lower()
    if "lecture" in rest:
        return f"{num} (ma'ruza)"
    if "lab" in rest:
        return f"{num} (lab)"
    return num


def free_rooms_in(wd: int, start: time, end: time) -> list[str]:
    """Shu kun va para vaqtida hech bir guruhga band qilinmagan xonalar."""
    a, b = f"{start:%H:%M}", f"{end:%H:%M}"
    return [r for r in ROOMS if (wd, a, b, r) not in BUSY]


def rooms_message(d: date, now: datetime) -> str:
    """Guruhning shu kundagi oxirgi darsi tugagach, kun oxirigacha bo'sh qoladigan xonalar."""
    head = f"<b>🚪 BO'SH XONALAR</b>\n📆 <i>{fmt_date(d)}</i>"
    if not ROOMS:
        return f"{head}\n\n⚠️ Xonalar ma'lumoti topilmadi (rooms.json)."
    items = lessons_on(d)
    last_end = items[-1].end if items else None
    if items:
        info = f"⏱ {GROUP} guruhi darsi <b>{last_end:%H:%M}</b> da tugaydi."
    else:
        info = f"🎉 Bu kuni {GROUP} guruhida dars yo'q — butun kun bo'yicha:"
    is_today = d == now.date()
    wd = d.weekday()
    slots = [
        (a, b) for a, b in SLOTS
        if (last_end is None or a >= last_end) and (not is_today or b > now.time())
    ]
    if not slots:
        return f"{head}\n{info}\n\n😔 Shu kunga bo'sh vaqt qolmadi."

    per_slot = {(a, b): set(free_rooms_in(wd, a, b)) for a, b in slots}
    common = set.intersection(*per_slot.values())
    order = {r: i for i, r in enumerate(ROOMS)}
    out = [head, info, ""]
    if common:
        out.append(f"✅ <b>{slots[0][0]:%H:%M} dan {slots[-1][1]:%H:%M} gacha bo'sh:</b>")
        out.append("<blockquote>" + e(", ".join(room_label(r) for r in sorted(common, key=order.get))) + "</blockquote>")
    else:
        out.append(f"😕 {slots[0][0]:%H:%M} dan {slots[-1][1]:%H:%M} gacha doim bo'sh xona yo'q.")
    if len(slots) > 1:
        rows = []
        for (a, b), free in per_slot.items():
            extra = sorted(free - common, key=order.get)
            if extra:
                rows.append(f"🕒 <b>{a:%H:%M}–{b:%H:%M}</b> · " + e(", ".join(room_label(r) for r in extra)))
        if rows:
            out.append("\n<i>Faqat ayrim vaqtlarda bo'sh:</i>")
            out.append("<blockquote>" + "\n".join(rows) + "</blockquote>")
    out.append("\n<i>ℹ️ Xonalar jadvaldagi darslarga qarab hisoblanadi; boshqa tadbirlar hisobga olinmaydi.</i>")
    return "\n".join(out)


# --------------------------------------------------------------------------- #
#  Xabar dizayni
# --------------------------------------------------------------------------- #
def fmt_gap(minutes: int) -> str:
    h, m = divmod(minutes, 60)
    return " ".join(p for p in [f"{h} soat" if h else "", f"{m} daqiqa" if m else ""] if p)


def fmt_left(delta: timedelta) -> str:
    total_min = max(int(delta.total_seconds()) // 60, 0)
    days, rem = divmod(total_min, 1440)
    h, m = divmod(rem, 60)
    return " ".join(p for p in [f"{days} kun" if days else "", f"{h} soat" if h else "",
                                f"{m} daqiqa" if m or not (days or h) else ""] if p)


def lesson_card(l: Lesson, idx: int | None = None, status: str = "") -> str:
    """Bitta dars — Telegram <blockquote> kartochkasi."""
    num = f"{idx}. " if idx else ""
    meta = []
    if l.kind:
        meta.append(f"🏷 {l.kind}")
    others = l.shared_with(GROUP)
    if others:
        meta.append(f"👥 Birga: {e(', '.join(others))}")
    lines = [
        f"{l.icon} <b>{num}{e(l.title)}</b>{status}",
        f"🕘 <b>{l.hours()}</b> · 🚪 <b>{e(l.room_uz)}</b>",
        f"👨‍🏫 {e(l.teacher)}",
    ]
    if meta:
        lines.append("  ".join(meta))
    return "<blockquote>" + "\n".join(lines) + "</blockquote>"


def lesson_status(l: Lesson, d: date, now: datetime) -> str:
    if d != now.date():
        return ""
    if now >= l.end_dt(d):
        return "  ✅"
    if now >= l.start_dt(d):
        return "  🔴 <i>davom etmoqda</i>"
    return ""


def gap_line(prev: Lesson, nxt: Lesson) -> str:
    gap = (datetime.combine(date.min, nxt.start) - datetime.combine(date.min, prev.end)).seconds // 60
    if gap <= 10:
        return ""
    icon = "🍽" if gap >= 60 else "☕"
    return f"<i>{icon} Tanaffus — {fmt_gap(gap)}</i>"


def day_title(d: date, now: datetime) -> str:
    if d == now.date():
        return "☀️ BUGUNGI DARSLAR"
    if d == now.date() + timedelta(days=1):
        return "🌅 ERTANGI DARSLAR"
    return f"📅 {DAY_NAMES[d.weekday()].upper()} DARSLARI"


def day_message(d: date, now: datetime, *, morning: bool = False) -> str:
    items = lessons_on(d)
    head = f"<b>{day_title(d, now)}</b>\n📆 <i>{fmt_date(d)}</i>"

    if not items:
        return f"{head}\n\n🎉 <b>Darslar yo'q</b> — dam oling!"

    out = [head, f"\n🎯 <b>{len(items)} ta dars</b> · {items[0].start:%H:%M} dan {items[-1].end:%H:%M} gacha\n"]
    for i, l in enumerate(items, 1):
        if i > 1:
            gap = gap_line(items[i - 2], l)
            if gap:
                out.append(gap)
        out.append(lesson_card(l, i, lesson_status(l, d, now)))
    out.append(f"\n📋 <b>Jami: {len(items)} ta dars</b>")
    if morning:
        out.append("\n<i>Xayrli tong! Kuningiz samarali o'tsin 💪</i>")
    return "\n".join(out)


def week_message(now: datetime) -> str:
    monday = now.date() - timedelta(days=now.weekday())
    parts = [f"<b>🗓 BU HAFTA</b> · {GROUP} guruh"]
    total = 0
    for i in range(7):
        d = monday + timedelta(days=i)
        items = lessons_on(d)
        if not items:
            continue
        total += len(items)
        mark = "  👈 <b>bugun</b>" if d == now.date() else ""
        rows = []
        for l in items:
            k = f" ({l.kind})" if l.kind else ""
            done = " ✅" if d < now.date() or (d == now.date() and now >= l.end_dt(d)) else ""
            rows.append(
                f"🕘 <b>{l.start:%H:%M}–{l.end:%H:%M}</b>{done}\n"
                f"{l.icon} {e(l.title)}{k}\n"
                f"🚪 {e(l.room_uz)} · 👨‍🏫 {e(l.teacher)}"
            )
        parts.append(
            f"\n📌 <b>{DAY_NAMES[d.weekday()]}</b> · {d.day}-{MONTHS[d.month - 1]}{mark}\n"
            "<blockquote>" + "\n\n".join(rows) + "</blockquote>"
        )
    parts.append(f"\n📋 <b>Haftada jami: {total} ta dars</b>")
    return "\n".join(parts)


def reminder_message(l: Lesson, minutes: int) -> str:
    return (
        f"⏰ <b>{minutes} daqiqadan so'ng dars boshlanadi!</b>\n\n"
        f"{lesson_card(l)}\n\n"
        f"🏃 <i>Tayyorlaning — vaqt bor, lekin ko'p emas!</i>"
    )


def next_message(now: datetime) -> str:
    found = next_lesson(now)
    if not found:
        return "🎉 Yaqin kunlarda darslar topilmadi."
    d, l = found
    return (
        f"⏭ <b>KEYINGI DARS</b> · {fmt_left(l.start_dt(d) - now)} so'ng\n"
        f"📆 <i>{fmt_date(d)}</i>\n\n"
        f"{lesson_card(l)}"
    )


WELCOME = (
    "👋 <b>Salom!</b> Men <b>{group}</b> guruhining dars jadvali yordamchisiman.\n\n"
    "Men sizga:\n"
    "🌅 har kuni <b>{morning:%H:%M}</b> da bugungi darslarni yuboraman\n"
    "⏰ har bir dars boshlanishidan <b>{remind} daqiqa</b> oldin eslataman\n\n"
    "Quyidagi tugmalar yoki buyruqlardan foydalaning:\n"
    "/bugun · /ertaga · /hafta · /keyingi · /xonalar · /ustozlar · /hozir\n"
    "/toxtatish — eslatmalarni o'chirish\n\n"
    "✅ Eslatmalar <b>yoqildi</b>."
)

# --------------------------------------------------------------------------- #
#  Holat (obunachilar + yuborilgan eslatmalar)
# --------------------------------------------------------------------------- #
def env_subscribers() -> list[int]:
    """SUBSCRIBERS=123,456 — Render qayta ishga tushganda fayl o'chib ketgani uchun, doimiy obunachilar shu yerda."""
    out = []
    for part in os.getenv("SUBSCRIBERS", "").replace(";", ",").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            out.append(int(part))
    return out


def load_state() -> dict:
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        state = {"subscribers": [], "sent": []}
    for cid in env_subscribers():
        if cid not in state["subscribers"]:
            state["subscribers"].append(cid)
    return state


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    tmp.replace(STATE_FILE)


# --------------------------------------------------------------------------- #
#  Rejalashtirish mantig'i (sof funksiya — test qilish oson)
# --------------------------------------------------------------------------- #
def due_events(now: datetime, sent: set[str]) -> list[tuple[str, str, Lesson | None]]:
    """Hozir yuborilishi kerak bo'lgan xabarlar: [(kalit, tur, dars)]."""
    out: list[tuple[str, str, Lesson | None]] = []
    today = now.date()

    def in_window(target: datetime) -> bool:
        return 0 <= (now - target).total_seconds() < GRACE_SECONDS

    morning_key = f"{today}|morning"
    if morning_key not in sent and in_window(datetime.combine(today, MORNING_AT, tzinfo=TZ)):
        if SEND_ON_FREE_DAYS or lessons_on(today):
            out.append((morning_key, "morning", None))

    for l in lessons_on(today):
        key = f"{today}|{l.start:%H:%M}"
        if key not in sent and in_window(l.start_dt(today) - timedelta(minutes=REMIND_MIN)):
            out.append((key, "reminder", l))
    return out


# --------------------------------------------------------------------------- #
#  Telegram
# --------------------------------------------------------------------------- #
KEYBOARD = ReplyKeyboardMarkup(
    [[BTN_TODAY, BTN_TOMORROW], [BTN_WEEK, BTN_NEXT], [BTN_ROOMS], [BTN_TEACHERS, BTN_NOW]],
    resize_keyboard=True,
    input_field_placeholder="Tugmani tanlang 👇",
)


async def reply(update: Update, text: str) -> None:
    await update.effective_message.reply_text(
        text, parse_mode=ParseMode.HTML, reply_markup=KEYBOARD, disable_web_page_preview=True
    )


def now_local() -> datetime:
    return datetime.now(TZ)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = context.application.bot_data["state"]
    cid = update.effective_chat.id
    if cid not in state["subscribers"]:
        state["subscribers"].append(cid)
        save_state(state)
    await reply(update, WELCOME.format(group=GROUP, morning=MORNING_AT, remind=REMIND_MIN))


async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = context.application.bot_data["state"]
    cid = update.effective_chat.id
    if cid in state["subscribers"]:
        state["subscribers"].remove(cid)
        save_state(state)
    await reply(update, "🔕 Eslatmalar <b>o'chirildi</b>.\nQayta yoqish uchun /start ni bosing.\n"
                        "Tugmalar esa ishlashda davom etadi.")


async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    n = now_local()
    await reply(update, day_message(n.date(), n))


async def cmd_tomorrow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    n = now_local()
    await reply(update, day_message(n.date() + timedelta(days=1), n))


async def cmd_week(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await reply(update, week_message(now_local()))


async def cmd_next(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await reply(update, next_message(now_local()))


async def cmd_rooms(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    n = now_local()
    await reply(update, rooms_message(n.date(), n))


def teachers_keyboard() -> InlineKeyboardMarkup:
    buttons = [InlineKeyboardButton(t, callback_data=f"tc:{teacher_id(t)}") for t in TEACHERS]
    return InlineKeyboardMarkup([buttons[i:i + 2] for i in range(0, len(buttons), 2)])


async def cmd_teachers(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not TEACHERS:
        await reply(update, "⚠️ Ustozlar ma'lumoti topilmadi (all_lessons.json).")
        return
    await update.effective_message.reply_text(
        f"👨‍🏫 <b>Ustozlar ({len(TEACHERS)} ta)</b>\nIsmini tanlang — bugungi darslari chiqadi:",
        parse_mode=ParseMode.HTML, reply_markup=teachers_keyboard(),
    )


def teacher_view_keyboard(tid: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🔄 Yangilash", callback_data=f"tc:{tid}"),
        InlineKeyboardButton("⬅️ Ustozlar", callback_data="tl"),
    ]])


async def _edit(q, text: str, markup: InlineKeyboardMarkup) -> None:
    try:
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True)
    except BadRequest as exc:  # bir xil matn qayta bosilsa "message is not modified"
        if "not modified" not in str(exc).lower():
            raise


async def cb_teacher(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    tid = q.data.split(":", 1)[1]
    name = TEACHER_BY_ID.get(tid)
    if not name:
        await q.answer("Ustoz topilmadi, ro'yxatni qayta oching", show_alert=True)
        return
    await q.answer()
    await _edit(q, teacher_message(name, now_local()), teacher_view_keyboard(tid))


async def cb_teachers_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    await _edit(q, f"👨‍🏫 <b>Ustozlar ({len(TEACHERS)} ta)</b>\nIsmini tanlang — bugungi darslari chiqadi:", teachers_keyboard())


NOW_KEYBOARD = InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Yangilash", callback_data="now")]])


async def cmd_now(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not ALL_LESSONS:
        await reply(update, "⚠️ Darslar ma'lumoti topilmadi (all_lessons.json).")
        return
    parts = now_messages(now_local())
    for i, text in enumerate(parts):
        last = i == len(parts) - 1
        await update.effective_message.reply_text(
            text, parse_mode=ParseMode.HTML, disable_web_page_preview=True,
            reply_markup=NOW_KEYBOARD if last else None,
        )


async def cb_now(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer("Yangilandi")
    parts = now_messages(now_local())
    # tugma bosilgan xabarni yangilaymiz; juda uzun bo'lsa qolgan qismlari alohida yuboriladi
    await _edit(q, parts[0], NOW_KEYBOARD if len(parts) == 1 else InlineKeyboardMarkup([]))
    for i, text in enumerate(parts[1:], 1):
        last = i == len(parts) - 1
        await q.message.reply_text(text, parse_mode=ParseMode.HTML, disable_web_page_preview=True,
                                   reply_markup=NOW_KEYBOARD if last else None)


async def tick(context: ContextTypes.DEFAULT_TYPE) -> None:
    state = context.application.bot_data["state"]
    now = now_local()
    today = str(now.date())
    state["sent"] = [k for k in state["sent"] if k.startswith(today)]  # eskilarini tozalash
    events = due_events(now, set(state["sent"]))
    if not events:
        return
    for key, kind, lesson in events:
        state["sent"].append(key)
        text = (
            day_message(now.date(), now, morning=True)
            if kind == "morning"
            else reminder_message(lesson, max(1, round((lesson.start_dt(now.date()) - now).total_seconds() / 60)))
        )
        for cid in list(state["subscribers"]):
            try:
                await context.bot.send_message(
                    cid, text, parse_mode=ParseMode.HTML, reply_markup=KEYBOARD
                )
            except Exception as exc:  # bot bloklangan va h.k.
                log.warning("Yuborib bo'lmadi (%s): %s", cid, exc)
                if "blocked" in str(exc).lower() or "chat not found" in str(exc).lower():
                    state["subscribers"].remove(cid)
    save_state(state)


async def post_init(app: Application) -> None:
    await app.bot.set_my_commands([
        BotCommand("bugun", "📅 Bugungi darslar"),
        BotCommand("ertaga", "🌅 Ertangi darslar"),
        BotCommand("hafta", "🗓 Bu haftaning darslari"),
        BotCommand("keyingi", "⏭ Keyingi dars"),
        BotCommand("xonalar", "🚪 Bo'sh xonalar"),
        BotCommand("ustozlar", "👨‍🏫 Ustozlar"),
        BotCommand("hozir", "🔴 Hozirgi darslar"),
        BotCommand("toxtatish", "🔕 Eslatmalarni o'chirish"),
        BotCommand("start", "🔔 Botni ishga tushirish / eslatmalarni yoqish"),
    ])


class _Health(BaseHTTPRequestHandler):
    def do_GET(self):  # UptimeRobot shu manzilni har 5 daqiqada chaqiradi
        body = b'{"ok":true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_HEAD = do_GET

    def log_message(self, *args):  # jim tursin
        pass


def start_health_server() -> None:
    """Render bepul web servisi port ochilishini va tashqaridan so'rov kelib turishini talab qiladi."""
    server = HTTPServer(("0.0.0.0", PORT), _Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("Health server %s-portda", PORT)


def main() -> None:
    logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
    # httpx har so'rovda manzilni (ichida bot tokeni bor) logga yozadi — buni o'chiramiz
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    token = os.getenv("BOT_TOKEN")
    if not token:
        raise SystemExit("BOT_TOKEN topilmadi. .env faylini yarating (.env.example ga qarang).")

    start_health_server()
    app = Application.builder().token(token).post_init(post_init).build()
    app.bot_data["state"] = load_state()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("toxtatish", cmd_stop))
    app.add_handler(CommandHandler("bugun", cmd_today))
    app.add_handler(CommandHandler("ertaga", cmd_tomorrow))
    app.add_handler(CommandHandler("hafta", cmd_week))
    app.add_handler(CommandHandler("keyingi", cmd_next))
    app.add_handler(CommandHandler("xonalar", cmd_rooms))
    app.add_handler(CommandHandler("ustozlar", cmd_teachers))
    app.add_handler(CommandHandler("hozir", cmd_now))
    app.add_handler(CallbackQueryHandler(cb_teacher, pattern=r"^tc:[0-9a-f]{8}$"))
    app.add_handler(CallbackQueryHandler(cb_teachers_list, pattern=r"^tl$"))
    app.add_handler(CallbackQueryHandler(cb_now, pattern=r"^now$"))
    for label, fn in [(BTN_TODAY, cmd_today), (BTN_TOMORROW, cmd_tomorrow),
                      (BTN_WEEK, cmd_week), (BTN_NEXT, cmd_next), (BTN_ROOMS, cmd_rooms),
                      (BTN_TEACHERS, cmd_teachers), (BTN_NOW, cmd_now)]:
        app.add_handler(MessageHandler(filters.Text([label]), fn))

    app.job_queue.run_repeating(tick, interval=TICK_SECONDS, first=5)
    log.info("Bot ishga tushdi: guruh %s, %d ta dars, jami %d ta dars va %d ta ustoz",
             GROUP, len(LESSONS), len(ALL_LESSONS), len(TEACHERS))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
