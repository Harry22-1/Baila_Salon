"""Salon online booking site.  Run with:  streamlit run app.py
Edit only the SETTINGS section to customise the site."""
import base64
import hmac
import html
import io
import os
import re
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import pandas as pd
import streamlit as st

# ---------------------------- SETTINGS (edit these) ----------------------------
SALON_NAME = "Baila Salon"
TAGLINE = "Men's Hair & Grooming Studio"
ADDRESS = "Panbari Bazar, Chirang, Assam"
PHONE = "+91 60013 55433"       # e.g. "+91 98765 43210"
WHATSAPP = "916001355433"    # e.g. "919876543210" (country code, no + or spaces)
OPENING, CLOSING, SLOT_MINUTES = "09:00", "19:00", 60
CAPACITY = 1             # customers served at the same time (chairs / stylists)
CLOSED_DAYS = []         # 0=Mon ... 6=Sun, e.g. [1] = closed on Tuesdays
MAX_ADVANCE_DAYS = 30    # how far ahead customers can book
MIN_LEAD_MINUTES = 60    # a slot must start at least this far from now
MAX_ACTIVE_PER_PHONE = 3
CUR = "₹"
ABOUT_TITLE = "About Baila Salon"
ABOUT_TEXT = ("Welcome to Baila Salon, the men's hair and grooming studio at Panbari Bazar, Chirang. "
              "Led by owner and stylist Hritick, we specialise in modern fades, sharp haircuts and clean beard "
              "shaping, along with facials, hair spa and colour treatments. Every visit is built around precision, "
              "a polished finish and a comfortable, personal experience, so you leave looking sharp and feeling "
              "confident.")
PHOTO_CAPTION = "Hritick · Owner & Stylist"   # format: Name · Role
SERVICES = {  # price in rupees, duration in minutes (durations are estimates, edit freely)
    "Haircut": {"icon": "✂️", "price": 100, "duration": 30, "desc": "Precision cut and finish tailored to your style."},
    "Beard Trim": {"icon": "🧔", "price": 100, "duration": 20, "desc": "Clean shaping and line-up for a sharp look."},
    "Facial": {"icon": "✨", "price": 200, "duration": 45, "desc": "Skin cleansing and a refreshing facial glow."},
    "Hair Spa": {"icon": "💆", "price": 500, "duration": 60, "desc": "Deep conditioning that restores shine and softness."},
    "Hair Colour": {"icon": "🎨", "price": 800, "duration": 60, "desc": "Professional colouring with quality products."},
    "Wash": {"icon": "💧", "price": 50, "duration": 15, "desc": "Refreshing hair wash and rinse."},
}
# -------------------------------------------------------------------------------

STATUSES = ["Confirmed", "Completed", "Cancelled", "No-show"]
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
IST = timezone(timedelta(hours=5, minutes=30))
DB = Path(__file__).resolve().parent / "salon.db"
CSV = DB.with_name("bookings.csv")
ALPHA = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def now():
    return datetime.now(IST).replace(tzinfo=None)


def esc(x):
    return html.escape(str(x))


def t24(label):
    return datetime.strptime(label, "%I:%M %p").strftime("%H:%M")


def clock(hhmm):
    return datetime.strptime(hhmm, "%H:%M").strftime("%I:%M %p")


def new_id():
    return "SB-" + "".join(secrets.choice(ALPHA) for _ in range(6))


def make_slots():
    cur, end, out = datetime.strptime(OPENING, "%H:%M"), datetime.strptime(CLOSING, "%H:%M"), []
    while cur + timedelta(minutes=SLOT_MINUTES) <= end:
        out.append(cur.strftime("%I:%M %p"))
        cur += timedelta(minutes=SLOT_MINUTES)
    return out


SLOTS = make_slots()


@contextmanager
def db(rows=True):
    c = sqlite3.connect(DB, timeout=15)
    if rows:
        c.row_factory = sqlite3.Row
    try:
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def norm_phone(raw):
    d = re.sub(r"\D", "", raw or "")
    if len(d) == 12 and d.startswith("91"):
        d = d[2:]
    elif len(d) == 11 and d.startswith("0"):
        d = d[1:]
    return d if re.fullmatch(r"[6-9]\d{9}", d) else None


@st.cache_resource
def init_db():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS bookings (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, phone TEXT NOT NULL, service TEXT NOT NULL,
            price INTEGER DEFAULT 0, date TEXT NOT NULL, time TEXT NOT NULL, time24 TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'Confirmed', notes TEXT DEFAULT '', created_at TEXT NOT NULL)""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_slot ON bookings(date, time24)")
        # one-time import of the old bookings.csv so existing bookings are not lost
        if c.execute("SELECT COUNT(*) FROM bookings").fetchone()[0] == 0 and CSV.exists():
            try:
                old = pd.read_csv(CSV, dtype=str).fillna("")
                for _, r in old.iterrows():
                    try:
                        t = t24(r["Time"])
                    except ValueError:
                        t = "00:00"
                    c.execute(
                        "INSERT INTO bookings VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (new_id(), r["Name"], norm_phone(r["Phone"]) or r["Phone"], r["Service"],
                         SERVICES.get(r["Service"], {}).get("price", 0), r["Date"], r["Time"], t,
                         "Confirmed", "Imported from bookings.csv", now().isoformat(timespec="seconds")))
            except Exception:
                pass
    return True


def free_slots(d):
    if d.weekday() in CLOSED_DAYS:
        return []
    with db() as c:
        taken = dict(c.execute(
            "SELECT time24, COUNT(*) FROM bookings WHERE date=? AND status IN ('Confirmed','Completed') "
            "GROUP BY time24", (d.isoformat(),)).fetchall())
    earliest = now() + timedelta(minutes=MIN_LEAD_MINUTES)
    return [s for s in SLOTS
            if datetime.combine(d, datetime.strptime(s, "%I:%M %p").time()) >= earliest
            and taken.get(t24(s), 0) < CAPACITY]


def book(name, phone, service, d, slot, notes):
    """Returns (booking_dict, None) or (None, error_message). Slot check + insert are atomic."""
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        if c.execute("SELECT COUNT(*) FROM bookings WHERE date=? AND time24=? AND status IN ('Confirmed','Completed')",
                     (d.isoformat(), t24(slot))).fetchone()[0] >= CAPACITY:
            return None, "Sorry, that slot was just taken. Please pick another time."
        if c.execute("SELECT COUNT(*) FROM bookings WHERE phone=? AND status='Confirmed' AND date>=?",
                     (phone, now().date().isoformat())).fetchone()[0] >= MAX_ACTIVE_PER_PHONE:
            return None, f"You already have {MAX_ACTIVE_PER_PHONE} upcoming bookings. Please call us to make changes."
        bid, price = new_id(), SERVICES[service]["price"]
        c.execute("INSERT INTO bookings VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (bid, name, phone, service, price, d.isoformat(), slot, t24(slot), "Confirmed", notes,
                   now().isoformat(timespec="seconds")))
    return {"id": bid, "name": name, "phone": phone, "service": service, "price": price, "date": d, "time": slot}, None


def submit():
    s = st.session_state
    d = s.get("b_date")
    name = " ".join((s.get("b_name") or "").split())
    phone = norm_phone(s.get("b_phone"))
    slot = s.get(f"b_slot_{d}")
    if len(name) < 2 or not any(ch.isalpha() for ch in name):
        err = "Please enter your full name."
    elif not phone:
        err = "Please enter a valid 10-digit mobile number."
    elif not slot:
        err = "Please select a time slot."
    else:
        res, err = book(name, phone, s["b_service"], d, slot, (s.get("b_notes") or "").strip())
        if res:
            s["flash"] = ("ok", res)
            s["b_name"] = s["b_phone"] = s["b_notes"] = ""
            return
    s["flash"] = ("err", err)


CSS_FILE = Path(__file__).with_name("style.css")


def load_css():
    try:
        css = "\n".join(l for l in CSS_FILE.read_text(encoding="utf-8").splitlines() if l.strip())
        st.markdown(f"<style>{css}</style>", unsafe_allow_html=True)
    except OSError:
        pass


def hours_text():
    h = f"{clock(OPENING)} – {clock(CLOSING)}"
    return h + (" · Closed " + ", ".join(DAYS[i] for i in CLOSED_DAYS) if CLOSED_DAYS else "")


# Emblem: crossed barber scissors + comb, metallic gold line-art. The blades snip slowly (animation lives inside
# the SVG itself). Shipped as a data-URI image, so it needs no external file and cannot be stripped by the HTML sanitiser.
LOGO_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
    '<defs><linearGradient id="g" gradientUnits="userSpaceOnUse" x1="18" y1="12" x2="82" y2="88">'
    '<stop offset="0" stop-color="#F3E5AB"/><stop offset=".55" stop-color="#D4AF37"/>'
    '<stop offset="1" stop-color="#B8912A"/></linearGradient></defs>'
    '<style>.a,.b{transform-box:view-box;transform-origin:50px 50px}'
    '.a{animation:sa 6s ease-in-out infinite}.b{animation:sb 6s ease-in-out infinite}'
    '@keyframes sa{0%,100%{transform:rotate(2deg)}22%{transform:rotate(11deg)}34%{transform:rotate(2deg)}'
    '44%{transform:rotate(8deg)}54%{transform:rotate(2deg)}}'
    '@keyframes sb{0%,100%{transform:rotate(-2deg)}22%{transform:rotate(-11deg)}34%{transform:rotate(-2deg)}'
    '44%{transform:rotate(-8deg)}54%{transform:rotate(-2deg)}}'
    '@media (prefers-reduced-motion:reduce){.a,.b{animation:none}}</style>'
    '<g fill="none" stroke="url(#g)" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">'
    '<g transform="rotate(52 50 50)"><rect x="22" y="44" width="56" height="7" rx="3.5" fill="#14100A"/>'
    '<path stroke-width=".9" d="M26 51v11M30 51v11M34 51v11M38 51v11M42 51v11M58 51v11M62 51v11M66 51v11M70 51v11M74 51v11"/></g>'
    '<g transform="rotate(38 50 50)">'
    '<g class="a"><path d="M50 14L56 44L50 56Z" fill="#14100A"/><path d="M50 56L45 66"/><circle cx="43" cy="73" r="7"/></g>'
    '<g class="b"><path d="M50 14L44 44L50 56Z" fill="#14100A"/><path d="M50 56L55 66"/><circle cx="57" cy="73" r="7"/></g>'
    '</g><circle cx="50" cy="50" r="1.7" fill="#F3E5AB" stroke="none"/></g></svg>')
LOGO_URI = "data:image/svg+xml;base64," + base64.b64encode(LOGO_SVG.encode()).decode()


def hero():
    hrs = f"{clock(OPENING)} – {clock(CLOSING)}"
    if CLOSED_DAYS:
        hrs += " · Closed " + ", ".join(DAYS[i] for i in CLOSED_DAYS)
    def pill(icon, label, value, href=None):
        tag, attr = ("a", f' href="{href}"') if href else ("div", "")
        return (f'<{tag} class="pill"{attr}><span class="pi">{icon}</span><span class="pt">'
                f'<small>{label}</small><b>{value}</b></span></{tag}>')

    tel = "".join(ch for ch in PHONE if ch.isdigit() or ch == "+")
    cards = (pill("🕘", "Timing", esc(hrs)) + pill("📍", "Location", esc(ADDRESS))
             + (pill("📞", "Phone", esc(PHONE), f"tel:{tel}") if PHONE else ""))
    markup = (
        '<div class="hero">'
        f'<div class="fx1"><div class="logo-wrap"><i class="ring r2"></i><i class="ring r1"></i><img class="logo" src="{LOGO_URI}" alt="Scissors and comb emblem"></div>'
        '<div class="welcome"><i></i><span>Welcome to</span><i></i></div></div>'
        f'<div class="fx2"><div class="title" role="heading" aria-level="1">{esc(SALON_NAME)}</div></div>'
        f'<div class="fx3"><div class="ornament"><i></i><b>◆</b><i></i></div>'
        f'<p class="tagline">{esc(TAGLINE)}</p><div class="pills">{cards}</div></div></div>')
    if hasattr(st, "html"):
        st.html(markup)  # renders raw HTML directly (no markdown parsing), so tags never show up as text
    else:
        st.markdown(markup, unsafe_allow_html=True)


def wa_number(phone):
    """Digits only: no '+', spaces or leading 0, and always starting with India's country code 91."""
    d = re.sub(r"\D", "", str(phone)).lstrip("0")
    return d if d.startswith("91") and len(d) == 12 else "91" + d[-10:]


def confirmation(v):
    """Toast + luxury confirmation card + two WhatsApp buttons (customer receipt / salon alert)."""
    st.toast(f"✅ Booking Confirmed! Thank you for choosing {SALON_NAME}.")
    when, ph = v["date"].strftime("%A, %d %B %Y"), v["phone"]
    shown = f"+91 {ph[:5]} {ph[5:]}"
    rows = [("Booking ID", v["id"], "cc-id"), ("Service", f"{v['service']} · {CUR}{v['price']}", ""),
            ("Date", when, ""), ("Time", v["time"], ""), ("Mobile", shown, "")]
    grid = "".join(f'<div class="{c}"><small>{k}</small><b>{esc(x)}</b></div>' for k, x, c in rows)
    put(st, f'<div class="confirm-card"><div class="cc-check">✓</div>'
            f'<div class="cc-title">Thank you, {esc(v["name"])}!</div>'
            f'<div class="cc-sub">Your appointment at {esc(SALON_NAME)} is confirmed.</div>'
            f'<div class="cc-grid">{grid}</div>'
            f'<div class="cc-note">Please arrive 5 minutes early · {esc(ADDRESS)}</div></div>')
    receipt = (f"✅ *{SALON_NAME} - Booking Receipt*\n\nDear {v['name']}, thank you for choosing {SALON_NAME}! "
               f"Your appointment is confirmed.\n\n🆔 Booking ID: {v['id']}\n👤 Name: {v['name']}\n"
               f"💇 Service: {v['service']} ({CUR}{v['price']})\n📅 Date: {when}\n🕘 Time: {v['time']}\n"
               f"📍 {SALON_NAME}, {ADDRESS}\n\nPlease arrive 5 minutes early. We look forward to welcoming you!")
    alert = (f"🔔 *New Booking Alert*\n\n🆔 Booking ID: {v['id']}\n👤 Customer: {v['name']}\n📞 Phone: {shown}\n"
             f"💇 Service: {v['service']} ({CUR}{v['price']})\n📅 Date: {when}\n🕘 Time: {v['time']}")
    salon = re.sub(r"\D", "", WHATSAPP)
    c1, c2 = st.columns(2)
    c1.link_button("📲 Save Receipt on My WhatsApp", f"https://wa.me/{wa_number(ph)}?text={quote(receipt)}",
                   type="primary")
    if salon:
        c2.link_button(f"🔔 Notify {SALON_NAME} on WhatsApp", f"https://wa.me/{salon}?text={quote(alert)}")
    st.caption("Tap a button, then press Send in WhatsApp to deliver the message.")


def tab_book():
    flash = st.session_state.pop("flash", None)
    if flash:
        kind, v = flash
        if kind == "err":
            st.error(v)
        else:
            confirmation(v)

    st.markdown('<h2 class="sec-title">Book Your Appointment</h2>'
                '<p class="sec-sub">Choose a service, pick a date and time, and we will reserve your slot. '
                'All fields except notes are required.</p>',
                unsafe_allow_html=True)
    today = now().date()
    try:
        form = st.container(border=True, key="booking_card")  # key lets style.css style this card
    except TypeError:  # older Streamlit without key support
        form = st.container(border=True)
    a, b = form.columns(2)
    a.text_input("Full name", key="b_name", max_chars=60)
    a.selectbox(
        "Service",
        list(SERVICES),
        key="b_service",
        format_func=lambda x: f"{SERVICES[x]['icon']} {x} — {CUR}{SERVICES[x]['price']} ({SERVICES[x]['duration']} min)",
    )
    d = a.date_input("Date", value=today, min_value=today,
                     max_value=today + timedelta(days=MAX_ADVANCE_DAYS), key="b_date")
    b.text_input("Mobile number (WhatsApp)", key="b_phone", max_chars=15, placeholder="98765 43210")
    slots = free_slots(d)
    if slots:
        if hasattr(b, "pills"):
            b.pills("Available time slots", slots, selection_mode="single", key=f"b_slot_{d}")
        else:
            b.selectbox("Time slot", slots, index=None, placeholder="Choose a time", key=f"b_slot_{d}")
    elif d.weekday() in CLOSED_DAYS:
        b.warning(f"We are closed on {DAYS[d.weekday()]}s. Please pick another date.")
    else:
        b.info("No slots left on this date. Please try another day.")
    b.text_input("Notes (optional)", key="b_notes", max_chars=120)
    form.button(
        "Confirm Booking ✅",
        type="primary",
        on_click=submit,
        disabled=not bool(slots),
        use_container_width=True,
    )


IMG_DIR = Path(__file__).resolve().parent / "images"


def find_photo():
    """Looks for the photo next to app.py (works from any working directory). Returns a Path or None."""
    for n in ("salon_hero.jpg", "salon_hero.jpeg", "salon_hero.png", "salon_hero.webp"):
        if (IMG_DIR / n).is_file():
            return IMG_DIR / n
    return None


@st.cache_data(show_spinner=False)
def photo_bytes(path, mtime):
    """Fixes rotation, crops to a 4:5 portrait frame (keeps the head, trims the bottom) and shrinks the file."""
    from PIL import Image, ImageOps
    img = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
    w, h = img.size
    ch = min(h, int(w * 1.25))
    cw = min(w, int(ch * 0.8))
    left, top = (w - cw) // 2, int((h - ch) * 0.12)
    img = img.crop((left, top, left + cw, top + ch))
    img.thumbnail((720, 900))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=88, optimize=True)
    return buf.getvalue()


def put(target, markup):
    """Shows HTML directly (no markdown parsing) so tags can never appear as raw text."""
    if hasattr(target, "html"):
        target.html(markup)
    else:
        target.markdown(markup, unsafe_allow_html=True)


def about_block():
    chips = "".join(f"<span>{s['icon']} {esc(n)}</span>" for n, s in SERVICES.items())
    text = (f'<div class="about-text"><h2 class="sec-title">{esc(ABOUT_TITLE)}</h2><div class="gold-line left"></div>'
            f'<p>{esc(ABOUT_TEXT)}</p><div class="chips left">{chips}</div></div>')
    p = find_photo()
    if p is None:
        put(st, text)
        if st.session_state.get("admin"):
            st.warning(f"Photo not found. Save it as salon_hero.jpg inside: {IMG_DIR}")
        return
    try:
        data = photo_bytes(str(p), p.stat().st_mtime)
    except Exception:
        data = p.read_bytes()
    a, b = st.columns([1, 2], gap="large")
    a.image(data)
    name, _, role = PHOTO_CAPTION.partition(" · ")
    put(a, f'<div class="photo-cap"><b>{esc(name)}</b>' + (f"<span>{esc(role)}</span>" if role else "") + "</div>")
    put(b, text)


def tab_services():
    about_block()
    st.markdown('<h2 class="sec-title">Services &amp; Rate Card</h2>'
                '<p class="sec-sub">Transparent pricing, premium care.</p>', unsafe_allow_html=True)
    cols = st.columns(3)
    for i, (name, s) in enumerate(SERVICES.items()):
        cols[i % 3].markdown(
            f'<div class="svc"><div class="svc-icon">{s["icon"]}</div><h4>{esc(name)}</h4>'
            f'<p>{esc(s["desc"])}</p><div class="svc-foot"><span class="price">{CUR}{s["price"]}</span>'
            f'<span class="dur">⏱ {s["duration"]} min</span></div></div>', unsafe_allow_html=True)


def tab_contact():
    st.markdown('<h2 class="sec-title">Contact &amp; Location</h2>'
                '<p class="sec-sub">We would love to see you.</p>', unsafe_allow_html=True)
    a, b = st.columns(2)
    a.markdown(f'<div class="svc"><h4>📍 Visit us</h4><p>{esc(ADDRESS)}</p>'
               f'<h4>🕘 Opening hours</h4><p>{esc(hours_text())}</p></div>', unsafe_allow_html=True)
    a.link_button("🗺️ Open in Google Maps",
                  "https://www.google.com/maps/search/?api=1&query=" + quote(ADDRESS))
    if PHONE:
        tel = "".join(ch for ch in PHONE if ch.isdigit() or ch == "+")
        b.markdown(f'<div class="svc"><h4>📞 Call us</h4><p><a href="tel:{tel}">{esc(PHONE)}</a></p></div>',
                   unsafe_allow_html=True)
    if WHATSAPP:
        b.link_button("💬 Chat on WhatsApp", f"https://wa.me/{WHATSAPP}")


def admin_pw():
    try:
        pw = st.secrets.get("ADMIN_PASSWORD")
    except Exception:
        pw = None
    return pw or os.environ.get("ADMIN_PASSWORD")


def sidebar():
    s = st.session_state
    with st.sidebar:
        st.markdown("### 🔐 Staff area")
        if s.get("admin"):
            if st.button("Log out"):
                s["admin"] = False
                st.rerun()
            return
        pw = admin_pw()
        if not pw:
            st.info("Set ADMIN_PASSWORD in .streamlit/secrets.toml to enable staff login.")
            return
        with st.form("login"):
            p = st.text_input("Password", type="password")
            ok = st.form_submit_button("Log in")
        if ok:
            if s.get("fails", 0) >= 5:
                st.error("Too many attempts.")
            elif hmac.compare_digest(p.encode(), pw.encode()):
                s["admin"] = True
                st.rerun()
            else:
                s["fails"] = s.get("fails", 0) + 1
                st.error("Incorrect password.")


def tab_admin():
    s = st.session_state
    if s.get("flash_admin"):
        st.success(s.pop("flash_admin"))
    with db(rows=False) as c:
        df = pd.read_sql_query("SELECT * FROM bookings ORDER BY date DESC, time24 DESC", c)
    today = now().date()
    iso = today.isoformat()
    live = df[df["status"].isin(["Confirmed", "Completed"])]
    m = st.columns(4)
    m[0].metric("Today", len(live[live["date"] == iso]))
    m[1].metric("Upcoming", len(df[(df["status"] == "Confirmed") & (df["date"] >= iso)]))
    m[2].metric("Total bookings", len(df))
    m[3].metric("Revenue (completed)", f"{CUR}{int(df.loc[df['status'] == 'Completed', 'price'].sum()):,}")

    st.markdown("#### Bookings")
    f = st.columns([2, 2, 3])
    rng = f[0].date_input("Date range", value=(today, today + timedelta(days=30)))
    stat = f[1].multiselect("Status", STATUSES, default=["Confirmed"])
    q = f[2].text_input("Search name / phone / ID").strip().lower()
    v = df[df["status"].isin(stat)]
    if len(rng) == 2:
        v = v[(v["date"] >= rng[0].isoformat()) & (v["date"] <= rng[1].isoformat())]
    if q:
        v = v[v[["id", "name", "phone"]].apply(lambda col: col.str.lower().str.contains(q, regex=False)).any(axis=1)]
    v = v.sort_values(["date", "time24"])
    st.dataframe(v.drop(columns=["time24", "created_at"]), hide_index=True)
    st.download_button("⬇️ Download CSV", v.to_csv(index=False).encode(), "bookings_export.csv", "text/csv")

    if not v.empty:
        st.markdown("#### Update a booking")
        lab = {r["id"]: f'{r["id"]} · {r["name"]} · {r["date"]} {r["time"]} · {r["status"]}' for _, r in v.iterrows()}
        c1, c2 = st.columns([3, 2])
        sel = c1.selectbox("Booking", list(lab), format_func=lab.get)
        new = c2.selectbox("New status", STATUSES)
        if st.button("Update status"):
            with db() as c:
                c.execute("UPDATE bookings SET status=? WHERE id=?", (new, sel))
            s["flash_admin"] = f"{sel} marked as {new}."
            st.rerun()


def main():
    st.set_page_config(page_title=f"{SALON_NAME} | Book Online", page_icon="✂️", layout="wide",
                       initial_sidebar_state="collapsed")
    init_db()
    load_css()
    sidebar()
    hero()
    labels = ["📅 Book Appointment", "💇 Services & Rate Card", "📍 Contact & Location"] + (["📋 Dashboard"] if st.session_state.get("admin") else [])
    tabs = st.tabs(labels)
    with tabs[0]:
        tab_book()
    with tabs[1]:
        tab_services()
    with tabs[2]:
        tab_contact()
    if len(tabs) > 3:
        with tabs[3]:
            tab_admin()
    st.caption(f"© {now().year} {SALON_NAME}")


main()
