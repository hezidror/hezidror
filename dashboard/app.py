import os
import re
import io
import json
import hmac
import datetime
import urllib.parse
import urllib.request
import uuid
from collections import defaultdict
from functools import wraps
from zoneinfo import ZoneInfo

from flask import Flask, render_template, request, redirect, url_for, session, jsonify, flash, Response
from dotenv import load_dotenv
import finance as fin
from google.oauth2 import service_account
from googleapiclient.discovery import build

load_dotenv()

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-me")
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=datetime.timedelta(days=30),
)

DASHBOARD_PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")
CALENDAR_ID = os.environ.get("GOOGLE_CALENDAR_ID", "primary")
SERVICE_ACCOUNT_FILE = os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE", "service_account.json")
HISTORY_START_DATE = os.environ.get("HISTORY_START_DATE", "2024-01-01")
FUTURE_HORIZON_DAYS = int(os.environ.get("FUTURE_HORIZON_DAYS", "365"))
PRICES_FILE = os.path.join(os.path.dirname(__file__), "prices.json")
PRICES_SHEET_ID = os.environ.get("GOOGLE_PRICES_SHEET_ID", "").strip()
PRICES_SHEET_DATA_RANGE = "Prices!A2:C1000"
PRICES_SHEET_WRITE_START = "Prices!A2"

# כרטסת לקוח: שדות ידניים לכל (לקוח, תאריך), בלשונית נפרדת באותו גיליון של
# המחירון - לא ביומן, שנשאר read-only. כל ביקור יכול להכיל כמה "שורות פרטים"
# (RowIndex) - בעיקר לצבע, כשמערבבים שני מספרי צבע באותו ביקור.
# עמודות: Client, Date, TreatmentType, RowIndex, Company, TypeDetail, Number,
# Amount, OxidantType, OxidantAmount, VisitNote, Price.
# VisitNote - הערה אחת לכל ביקור (לקוח+תאריך), נשמרת רק בשורה הראשונה (RowIndex 0).
# Price - מחיר ששולם בפועל בביקור, כשהוא שונה מהמחירון (ריק = לפי המחירון).
CLIENT_NOTES_SHEET_DATA_RANGE = "ClientNotes!A2:Q5000"
CLIENT_NOTES_SHEET_WRITE_START = "ClientNotes!A2"

# אפליקציית המספרה (צ'ק-אין בברקוד + כרטיסייה):
# Clients - טלפון <-> שם (השם זהה לשם שבתיאור התור ביומן ובאנשי הקשר).
#   עמודות: Phone (972XXXXXXXXX), Name, CreatedAt, Source.
# Checkins - כל סריקה של הברקוד בכניסה. עמודות: Time, Phone, Name, IsNew.
# שתי הלשוניות נוצרות אוטומטית בגיליון בפעם הראשונה שצריך אותן.
CLIENTS_TAB = "Clients"
CHECKINS_TAB = "Checkins"
CLIENTS_SHEET_DATA_RANGE = "Clients!A2:D5000"
CHECKINS_SHEET_DATA_RANGE = "Checkins!A2:D20000"
NOSHOWS_TAB = "NoShows"
# סגירת יום: הסכום שנכנס בפועל בכל יום, לעומת מה שיוצא לפי היומן.
DAILY_TAB = "DailyTotals"
DAILY_SHEET_DATA_RANGE = "DailyTotals!A2:I5000"
# כספים: הוצאות (קבועות/משתנות), הכנסות ללא מס, והגדרות מס.
EXPENSES_TAB = "Expenses"
EXPENSES_SHEET_DATA_RANGE = "Expenses!A2:J5000"
OTHER_INCOME_TAB = "OtherIncome"
OTHER_INCOME_SHEET_DATA_RANGE = "OtherIncome!A2:E5000"
TAX_SETTINGS_TAB = "TaxSettings"
TAX_SETTINGS_SHEET_DATA_RANGE = "TaxSettings!A2:B200"
# עלויות חומרים: מחיר אריזה וגודל אריזה, כדי לחשב עלות חומרים ורווח לכל ביקור.
MATERIALS_TAB = "Materials"
MATERIALS_SHEET_DATA_RANGE = "Materials!A2:G300"
# מלאי: ספירה של אריזות לכל חומר/חברה/מספר, והשימוש מאז הספירה מחושב מהכרטסות.
INVENTORY_TAB = "Inventory"
INVENTORY_SHEET_DATA_RANGE = "Inventory!A2:O1000"
# שינויי מחיר: מחיר ישן נשאר לביקורים שלפני רגע השינוי
PRICE_HISTORY_TAB = "PriceHistory"
PRICE_HISTORY_DATA_RANGE = "PriceHistory!A2:D2000"
NOSHOWS_SHEET_DATA_RANGE = "NoShows!A2:D5000"
BROADCASTS_TAB = "Broadcasts"
BROADCASTS_SHEET_DATA_RANGE = "Broadcasts!A2:D5000"
TAB_HEADERS = {
    CLIENTS_TAB: ["Phone", "Name", "CreatedAt", "Source"],
    CHECKINS_TAB: ["Time", "Phone", "Name", "IsNew"],
    BROADCASTS_TAB: ["Time", "Mode", "Status", "Message"],
    NOSHOWS_TAB: ["EventId", "Client", "Date", "MarkedAt"],
    DAILY_TAB: ["Date", "Amount", "Note", "UpdatedAt", "Cash", "Credit", "NoTax", "Personal", "PersonalNote"],
    EXPENSES_TAB: ["Id", "Kind", "Date", "Start", "End", "Description", "Category", "Amount", "Vat", "Note"],
    OTHER_INCOME_TAB: ["Id", "Date", "Category", "Amount", "Note"],
    TAX_SETTINGS_TAB: ["Key", "Value"],
    MATERIALS_TAB: ["Id", "Material", "Company", "Price", "Size", "Unit", "Type"],
    INVENTORY_TAB: ["Id", "Material", "Company", "Number", "Units", "PackSize", "Unit", "CountedAt", "MinUnits",
                    "UsedAtCount", "PackPrice", "Type", "Kind", "Barcode", "SalePrice"],
    PRICE_HISTORY_TAB: ["Treatment", "OldPrice", "NewPrice", "ChangedAt"],
}

TIMEZONE = os.environ.get("TIMEZONE", "Asia/Jerusalem")
LOCAL_TZ = ZoneInfo(TIMEZONE)
# סוד משותף בין Make לבין הדשבורד - בלעדיו אף אחד מבחוץ לא יכול "לרשום הגעה".
CHECKIN_SECRET = os.environ.get("CHECKIN_SECRET", "").strip()
# המספר של העסק (המספר המחובר ל-Green-API) - אליו הלקוח שולח הודעה מהברקוד.
BUSINESS_WHATSAPP = re.sub(r"\D", "", os.environ.get("BUSINESS_WHATSAPP", ""))
CHECKIN_KEYWORD = os.environ.get("CHECKIN_KEYWORD", "הגעתי").strip()
CHECKIN_MESSAGE = os.environ.get("CHECKIN_MESSAGE", f"היי, {CHECKIN_KEYWORD} למספרה").strip()
# כתובת הדשבורד כפי שהיא נראית מבחוץ (למשל https://hezi-dashboard.onrender.com),
# לקישורים שנשלחים בוואטסאפ. אם ריק - נלקח מהבקשה עצמה.
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
# כרטיסייה: כל ביקור N הוא מתנה. 0 מבטל את הכרטיסייה.
LOYALTY_VISITS = int(os.environ.get("LOYALTY_VISITS", "10") or 0)
# הודעה מרוכזת: כתובת ה-webhook של תרחיש השליחה ב-Make, והטלפון שמקבל הודעת בדיקה.
MAKE_BROADCAST_WEBHOOK = os.environ.get("MAKE_BROADCAST_WEBHOOK", "").strip()
# שליחה לכל אנשי הקשר כבויה כברירת מחדל: שליחה מרוכזת דרך Green-API גרמה לחסימת
# מספר העסק בוואטסאפ. מדליקים רק במודע (BROADCAST_ALL_ENABLED=yes), למשל אחרי
# מעבר ל-WhatsApp Business API הרשמי.
BROADCAST_ALL_ENABLED = os.environ.get("BROADCAST_ALL_ENABLED", "").strip().lower() in ("1", "yes", "true")
OWNER_WHATSAPP = re.sub(r"\D", "", os.environ.get("OWNER_WHATSAPP", "972503479449"))
OWNER_NAME = os.environ.get("OWNER_NAME", "חזי").strip()
NAME_PLACEHOLDER = "{שם}"
# תבנית קבועה להודעה מרוכזת: פתיחה וחתימה קבועות, ורק התוכן באמצע משתנה.
BROADCAST_HEADER = os.environ.get("BROADCAST_HEADER", "שלום " + NAME_PLACEHOLDER)
BROADCAST_FOOTER = os.environ.get("BROADCAST_FOOTER", "תודה שבחרת חזי עיצוב שיער✂️")


def compose_broadcast(body):
    return f"{BROADCAST_HEADER}\n\n{body.strip()}\n\n{BROADCAST_FOOTER}"

# סט השדות שמוצג בכרטסת לכל סוג טיפול - person keys חייבים להישאר תואמים
# ל-FIELD_SETS ב-templates/client_card.html (ה-JS שם מפעיל את אותה מיפוי
# בצד הלקוח, כדי לא לדרוש רענון עמוד בכל שינוי בחירה).
TREATMENT_FIELD_SETS = {
    "צבע": [
        {"key": "company", "label": "חברה"},
        {"key": "type_detail", "label": "סוג הצבע"},
        {"key": "number", "label": "מספר צבע"},
        {"key": "amount", "label": "כמות צבע"},
        {"key": "oxidant_type", "label": "סוג חמצן"},
        {"key": "oxidant_amount", "label": "כמות חמצן"},
    ],
    "החלקה": [
        {"key": "company", "label": "חברה"},
        {"key": "type_detail", "label": "סוג החלקה"},
        {"key": "amount", "label": "כמות"},
    ],
    "שטיפה": [
        {"key": "company", "label": "חברה"},
        {"key": "type_detail", "label": "סוג השטיפה"},
        {"key": "number", "label": "מספר / גוון"},
        {"key": "amount", "label": "כמות שטיפה"},
        {"key": "oxidant_type", "label": "סוג חמצן"},
        {"key": "oxidant_amount", "label": "כמות חמצן"},
        {"key": "shampoo_amount", "label": "כמות שמפו"},
    ],
    "פסים": [
        {"key": "company", "label": "חברה"},
        {"key": "type_detail", "label": "סוג החומר"},
        {"key": "amount", "label": "כמות החומר"},
        {"key": "oxidant_type", "label": "סוג חמצן"},
        {"key": "oxidant_amount", "label": "כמות חמצן"},
    ],
}
# בטיפולים בלי סט שדות משלהם אין שדות בשורה - רק הערת הביקור (שדה אחד ליום).
TREATMENT_FIELD_SET_DEFAULT = []
# שדות שפעם שימשו כ"הערה" בתוך השורה. הערכים שלהם מועברים להערת הביקור.
LEGACY_NOTE_KEY = {"החלקה": "number"}
LEGACY_NOTE_KEY_DEFAULT = "type_detail"


def material_bases(treatment_type):
    """טיפולים עם חומרים לפי מילת מפתח בשם: "צבע ופן" -> ["צבע"],
    "פסים וצבע" -> ["פסים", "צבע"] (לפי הסדר בשם), "צבע ללא אמוניה" -> ["צבע"]."""
    t = treatment_type or ""
    if t in TREATMENT_FIELD_SETS:
        return [t]
    found = []
    for k in TREATMENT_FIELD_SETS:
        # גם צורת הסמיכות: "שטיפת צבע", "החלקת קרטין"
        forms = [k] + ([k[:-1] + "ת"] if k.endswith("ה") else [])
        pos = [t.find(f) for f in forms if f in t]
        if pos:
            found.append((min(pos), k))
    return [k for _, k in sorted(found)]


BLEACH_WORDS = ("הבהרה", "אבקה", "בלונד", "בליץ", "בליצ", "פסים")


# חומרים שאפשר להוסיף כשורה גם כשהם לא בשם הטיפול: בפסים עושים לפעמים שטיפה לפסים
EXTRA_ROW_MATERIALS = {"פסים": ["שטיפה"]}


def row_materials_for(treatment_type):
    """כל החומרים שיכולים להופיע כשורה בטיפול: החומרים בשם + תוספות (פסים -> שטיפה)."""
    out = list(material_bases(treatment_type))
    for b in list(out):
        out += [m for m in EXTRA_ROW_MATERIALS.get(b, []) if m not in out]
    return out


def row_material(treatment_type, detail):
    """החומר של שורה בכרטסת. בטיפול משולב ("פסים וצבע") כל שורה לפי מה שמולא:
    חומר הבהרה/אבקה -> פסים, שורה עם מספר צבע -> צבע, אחרת החומר הראשון בשם."""
    allowed = row_materials_for(treatment_type)
    detail = detail or {}
    if len(allowed) > 1 and detail.get("material") in allowed:  # נבחר בכרטסת (שורת צבע / פסים / שטיפה)
        return detail["material"]
    bases = material_bases(treatment_type)
    if len(bases) <= 1:
        return bases[0] if bases else ""
    td = str(detail.get("type_detail", ""))
    if "פסים" in bases and any(w in td for w in BLEACH_WORDS):
        return "פסים"
    if "צבע" in bases and str(detail.get("number", "")).strip():
        return "צבע"
    return bases[0]


def legacy_note_key(treatment_type):
    if treatment_type in LEGACY_NOTE_KEY:
        return LEGACY_NOTE_KEY[treatment_type]
    if material_bases(treatment_type):
        return None
    return LEGACY_NOTE_KEY_DEFAULT


def visit_note_for(entry):
    """הערת הביקור; אם אין - משחזרים מהשדה הישן שהיה 'הערה' בתוך השורות."""
    if entry.get("note"):
        return entry["note"]
    key = legacy_note_key(entry.get("treatment_type", ""))
    if not key:
        return ""
    vals = [d.get(key, "").strip() for d in entry.get("details") or [] if d.get(key, "").strip()]
    return " · ".join(vals)
# סוגי טיפול שמאפשרים כמה שורות פרטים (כפתור "הוסף שורה") - צבע (ערבוב של
# כמה מספרי צבע באותו ביקור) והחלקה (למשל שלב ראשון ושני עם סוג/כמות שונים).
MULTI_ROW_TREATMENT_TYPES = {"צבע", "החלקה", "שטיפה"}

# שמות הצבעים כפי שהם מוצגים בבורר הצבעים של Google Calendar (עברית ואנגלית),
# ממופים ל-colorId שה-API מחזיר על כל אירוע. עמודה שלישית (C) בגיליון המחירון
# מגדירה אילו טיפולים מזוהים לפי צבע האירוע במקום לפי שדה המיקום.
COLOR_NAME_TO_ID = {
    "lavender": "1", "לבנדר": "1",
    "sage": "2", "מרווה": "2",
    "grape": "3", "ענבים": "3",
    "flamingo": "4", "פלמינגו": "4",
    "banana": "5", "בננה": "5",
    "tangerine": "6", "קלמנטינה": "6", "כתום": "6",
    "peacock": "7", "טווס": "7",
    "graphite": "8", "גרפיט": "8", "אפור": "8",
    "blueberry": "9", "אוכמניות": "9", "כחול": "9",
    "basil": "10", "בזיליקום": "10", "ירוק כהה": "10",
    "tomato": "11", "עגבנייה": "11", "אדום": "11",
}

# היומן נשאר readonly בכוונה: גם אם מישהו ישנה קוד בטעות ויקרא ל-insert/update על
# היומן, הבקשה תידחה ע"י גוגל ברמת ה-API. spreadsheets משמש רק לגיליון המחירון
# הנפרד (לא היומן) כדי שעריכת מחירים תישרד הפעלות מחדש של השרת.
SCOPES = [
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/spreadsheets",
]

_cache = {"data": None, "fetched_at": None}
_events_cache = {"events": None, "fetched_at": None}
_price_rows_cache = {"rows": None, "fetched_at": None}
_client_notes_rows_cache = {"rows": None, "fetched_at": None}
_clients_rows_cache = {"rows": None, "fetched_at": None}
_checkins_rows_cache = {"rows": None, "fetched_at": None}
_broadcasts_rows_cache = {"rows": None, "fetched_at": None}
_noshows_rows_cache = {"rows": None, "fetched_at": None}
_daily_rows_cache = {"rows": None, "fetched_at": None}
_expenses_rows_cache = {"rows": None, "fetched_at": None}
_other_income_rows_cache = {"rows": None, "fetched_at": None}
_tax_settings_rows_cache = {"rows": None, "fetched_at": None}
_materials_rows_cache = {"rows": None, "fetched_at": None}
_inventory_rows_cache = {"rows": None, "fetched_at": None}
_price_history_rows_cache = {"rows": None, "fetched_at": None}
_ensured_tabs = set()
CACHE_TTL_SECONDS = 300


def normalize_treatment_name(name):
    return re.sub(r"\s+", " ", (name or "").strip())


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("authed"):
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


# ---- שמירה על הזיכרון (Render החינמי: 512MB) ----
# אחרי כל בקשה בודקים כמה זיכרון התהליך תופס. קפיצה גדולה נרשמת בלוג עם הדף
# שגרם לה. כשמתקרבים לגבול, ה-worker של gunicorn יוצא בצורה מסודרת אחרי שהתשובה
# נשלחה, ו-gunicorn מעלה worker חדש תוך שניות - במקום ש-Render יפיל את כל השרת
# (דף שגיאה 503 לחצי דקה).
MEM_RESTART_MB = int(os.environ.get("MEM_RESTART_MB", "380") or 0)
MEM_LOG_JUMP_MB = int(os.environ.get("MEM_LOG_JUMP_MB", "15") or 15)
_mem_state = {"last": 0, "requests": 0, "exiting": False}


def rss_mb():
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return 0


_QUIET_PATHS = ("/api/latest-checkin", "/api/inventory/last-scan", "/static/", "/sw.js", "/manifest.webmanifest")


@app.before_request
def _log_request_start():
    # אם השרת נופל באמצע בקשה, השורה האחרונה בלוג תראה איזו בקשה זו הייתה
    if not request.path.startswith(_QUIET_PATHS):
        print(f"[mem] {rss_mb()}MB before {request.method} {request.path}", flush=True)


# גרסת האתר (Render ממלא את RENDER_GIT_COMMIT) - כדי לראות שהטלפון והמחשב על אותה גרסה
APP_VERSION = (os.environ.get("RENDER_GIT_COMMIT") or "")[:7] or "local"


@app.context_processor
def _version_info():
    return {"app_version": APP_VERSION, "sheet_connected": bool(PRICES_SHEET_ID)}


@app.after_request
def _no_stale_pages(response):
    # דפי האפליקציה תמיד נטענים מחדש מהשרת (לא מעותק ישן בזיכרון של הטלפון)
    if response.mimetype == "text/html":
        response.headers["Cache-Control"] = "no-store, max-age=0"
    return response


@app.after_request
def _watch_memory(response):
    rss = rss_mb()
    if not rss:
        return response
    st = _mem_state
    st["requests"] += 1
    jumped = rss - st["last"] >= MEM_LOG_JUMP_MB
    if jumped or st["requests"] % 200 == 0:
        print(f"[mem] {rss}MB after {request.method} {request.path} "
              f"(+{rss - st['last']}MB, request #{st['requests']})", flush=True)
    st["last"] = rss
    if MEM_RESTART_MB and rss >= MEM_RESTART_MB and not st["exiting"]:
        st["exiting"] = True
        print(f"[mem] {rss}MB >= {MEM_RESTART_MB}MB - restarting the worker after this response", flush=True)
        import signal
        os.kill(os.getpid(), signal.SIGTERM)  # gunicorn: יציאה מסודרת של ה-worker אחרי הבקשה הנוכחית
    return response


_credentials = None
_calendar_service = None
_sheets_service = None


def get_credentials():
    global _credentials
    if _credentials is None:
        _credentials = service_account.Credentials.from_service_account_file(SERVICE_ACCOUNT_FILE, scopes=SCOPES)
    return _credentials


def get_calendar_service():
    # בונים את השירות פעם אחת ומשתמשים בו חוזר - build() עם
    # cache_discovery=False מוריד מחדש מהרשת את כל מסמך ה-discovery של ה-API
    # בכל קריאה, וזה נקרא הרבה פעמים בכל בקשה (במיוחד בשמירת כרטסת לקוח) -
    # זה היה כנראה המקור העיקרי לעומס הזיכרון/קריסות.
    global _calendar_service
    if _calendar_service is None:
        _calendar_service = build("calendar", "v3", credentials=get_credentials(), cache_discovery=False)
    return _calendar_service


def get_sheets_service():
    global _sheets_service
    if _sheets_service is None:
        _sheets_service = build("sheets", "v4", credentials=get_credentials(), cache_discovery=False)
    return _sheets_service


def _fetch_price_rows():
    if not PRICES_SHEET_ID:
        return []
    service = get_sheets_service()
    result = service.spreadsheets().values().get(
        spreadsheetId=PRICES_SHEET_ID, range=PRICES_SHEET_DATA_RANGE
    ).execute()
    return result.get("values", [])


def _read_price_rows():
    # קאש משותף ל-load_prices ול-load_price_colors - בלעדיו כל טעינת כרטסת
    # לקוח הייתה קוראת את אותה לשונית Prices מגוגל פעמיים (אחת לכל פונקציה),
    # ובלי שום קאש בכלל - זו הייתה תרומה מרכזית לכרטסת שנפתחת לאט.
    now = datetime.datetime.utcnow()
    stale = (
        _price_rows_cache["rows"] is None
        or not _price_rows_cache["fetched_at"]
        or (now - _price_rows_cache["fetched_at"]).total_seconds() > CACHE_TTL_SECONDS
    )
    if stale:
        _price_rows_cache["rows"] = _fetch_price_rows()
        _price_rows_cache["fetched_at"] = now
    return _price_rows_cache["rows"]


def load_prices():
    if PRICES_SHEET_ID:
        prices = {}
        for row in _read_price_rows():
            if len(row) < 2:
                continue
            name = normalize_treatment_name(row[0])
            if not name:
                continue
            try:
                prices[name] = float(row[1])
            except ValueError:
                continue
        return prices

    with open(PRICES_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def load_price_colors():
    """מיפוי טיפול -> colorId, לפי עמודה C בגיליון המחירון (שם צבע בעברית/אנגלית)."""
    colors = {}
    for row in _read_price_rows():
        if len(row) < 3:
            continue
        name = normalize_treatment_name(row[0])
        color_id = COLOR_NAME_TO_ID.get(row[2].strip().lower())
        if name and color_id:
            colors[name] = color_id
    return colors


def save_prices(prices):
    if PRICES_SHEET_ID:
        existing_colors = {}
        for row in _read_price_rows():
            if len(row) >= 3:
                name = normalize_treatment_name(row[0])
                if name:
                    existing_colors[name] = row[2]

        service = get_sheets_service()
        service.spreadsheets().values().clear(
            spreadsheetId=PRICES_SHEET_ID, range=PRICES_SHEET_DATA_RANGE
        ).execute()
        rows = [[name, price, existing_colors.get(name, "")] for name, price in sorted(prices.items())]
        if rows:
            service.spreadsheets().values().update(
                spreadsheetId=PRICES_SHEET_ID,
                range=PRICES_SHEET_WRITE_START,
                valueInputOption="RAW",
                body={"values": rows},
            ).execute()
        # מעדכנים את הקאש ישירות עם מה שבדיוק נכתב, כדי שה-GET שמגיע תכף אחרי
        # ה-redirect לא יצטרך לקרוא שוב מה-API.
        _price_rows_cache["rows"] = [[str(v) for v in row] for row in rows]
        _price_rows_cache["fetched_at"] = datetime.datetime.utcnow()
        return

    with open(PRICES_FILE, "w", encoding="utf-8") as f:
        json.dump(prices, f, ensure_ascii=False, indent=2, sort_keys=True)


def _fetch_client_note_rows():
    if not PRICES_SHEET_ID:
        return []
    service = get_sheets_service()
    result = service.spreadsheets().values().get(
        spreadsheetId=PRICES_SHEET_ID, range=CLIENT_NOTES_SHEET_DATA_RANGE
    ).execute()
    return result.get("values", [])


def _read_client_note_rows():
    # בלי קאש, כל פתיחת כרטסת לקוח (GET) וכל שמירה (POST, שגם קוראת את כל
    # הלקוחות לפני הכתיבה) היו קוראות מחדש מגוגל עד 5000 שורות - עם ה-redirect
    # שמגיע אחרי שמירה, זה הכפיל את מספר הקריאות ל-API בלחיצת "שמירה" אחת.
    now = datetime.datetime.utcnow()
    stale = (
        _client_notes_rows_cache["rows"] is None
        or not _client_notes_rows_cache["fetched_at"]
        or (now - _client_notes_rows_cache["fetched_at"]).total_seconds() > CACHE_TTL_SECONDS
    )
    if stale:
        _client_notes_rows_cache["rows"] = _fetch_client_note_rows()
        _client_notes_rows_cache["fetched_at"] = now
    return _client_notes_rows_cache["rows"]


def load_client_notes():
    """מחזיר dict: (שם לקוח, תאריך YYYY-MM-DD) -> {treatment_type, details: [שורות פרטים]}."""
    notes = {}
    for row in _read_client_note_rows():
        if len(row) < 2:
            continue
        client = normalize_treatment_name(row[0])
        date = (row[1] or "").strip()
        if not client or not date:
            continue
        treatment_type = row[2] if len(row) > 2 else ""
        try:
            row_index = int(row[3]) if len(row) > 3 and row[3] != "" else 0
        except ValueError:
            row_index = 0
        detail = {
            "company": row[4] if len(row) > 4 else "",
            "type_detail": row[5] if len(row) > 5 else "",
            "number": row[6] if len(row) > 6 else "",
            "amount": row[7] if len(row) > 7 else "",
            "oxidant_type": row[8] if len(row) > 8 else "",
            "oxidant_amount": row[9] if len(row) > 9 else "",
        }
        if len(row) > 16 and row[16].strip():
            detail["shampoo_amount"] = row[16].strip()
        if len(row) > 12 and row[12].strip():
            detail["material"] = row[12].strip()
        if len(row) > 14 and row[14].strip():
            detail["zone"] = row[14].strip()  # שורש / קצוות
        entry = notes.setdefault((client, date), {"treatment_type": "", "details": [], "note": ""})
        if treatment_type:
            entry["treatment_type"] = treatment_type
        if len(row) > 10 and row[10].strip() and not entry["note"]:
            entry["note"] = row[10]
        if len(row) > 11 and row[11].strip() and entry.get("price") is None:
            try:
                entry["price"] = float(row[11])
            except ValueError:
                pass
        if len(row) > 13 and row[13].strip() and not entry.get("leftover"):
            entry["leftover"] = row[13].strip()
        if len(row) > 15 and row[15].strip() and not entry.get("times"):
            entry["times"] = row[15].strip()
        entry["details"].append((row_index, detail))

    for entry in notes.values():
        entry["details"] = [d for _, d in sorted(entry["details"], key=lambda t: t[0])]
    return notes


def save_client_notes(notes):
    """notes: dict (לקוח, תאריך) -> {treatment_type, details: [שורות פרטים]}.
    דריסה מלאה של הלשונית, כמו המחירון."""
    if not PRICES_SHEET_ID:
        return
    service = get_sheets_service()
    service.spreadsheets().values().clear(
        spreadsheetId=PRICES_SHEET_ID, range=CLIENT_NOTES_SHEET_DATA_RANGE
    ).execute()
    rows = []
    for (client, date), entry in sorted(notes.items()):
        treatment_type = entry.get("treatment_type", "")
        details = entry.get("details") or [{}]
        for idx, d in enumerate(details):
            rows.append([
                client, date, treatment_type, idx,
                d.get("company", ""), d.get("type_detail", ""), d.get("number", ""),
                d.get("amount", ""), d.get("oxidant_type", ""), d.get("oxidant_amount", ""),
                entry.get("note", "") if idx == 0 else "",
                (entry["price"] if entry.get("price") is not None else "") if idx == 0 else "",
                d.get("material", ""),
                entry.get("leftover", "") if idx == 0 else "",
                d.get("zone", ""),
                entry.get("times", "") if idx == 0 else "",
                d.get("shampoo_amount", ""),
            ])
    if rows:
        service.spreadsheets().values().update(
            spreadsheetId=PRICES_SHEET_ID,
            range=CLIENT_NOTES_SHEET_WRITE_START,
            valueInputOption="RAW",
            body={"values": rows},
        ).execute()
    # מעדכנים את הקאש ישירות עם מה שבדיוק נכתב (כולל המקרה של רשימה ריקה),
    # כדי שה-redirect אחרי שמירה לא יקרא שוב את כל הלקוחות מגוגל.
    _client_notes_rows_cache["rows"] = [[str(v) for v in row] for row in rows]
    _client_notes_rows_cache["fetched_at"] = datetime.datetime.utcnow()


def fetch_events():
    service = get_calendar_service()
    time_min = f"{HISTORY_START_DATE}T00:00:00Z"
    time_max = (datetime.datetime.utcnow() + datetime.timedelta(days=FUTURE_HORIZON_DAYS)).isoformat() + "Z"
    events = []
    page_token = None
    # רק השדות שבאמת בשימוש (ב-parse_event/compute_stats) - גוגל מחזיר ברירת
    # מחדל גם attendees/reminders/extendedProperties וכו' שלא נחוצים כאן בכלל
    # ומנפחים מאוד את כמות הנתונים בזיכרון עבור יומן עם הרבה היסטוריה.
    fields = "items(id,description,location,colorId,eventType,start),nextPageToken"
    while True:
        resp = service.events().list(
            calendarId=CALENDAR_ID,
            timeMin=time_min,
            timeMax=time_max,
            singleEvents=True,
            orderBy="startTime",
            maxResults=2500,
            pageToken=page_token,
            fields=fields,
        ).execute()
        events.extend(resp.get("items", []))
        page_token = resp.get("nextPageToken")
        print(f"[mem] calendar page: {len(events)} events so far, {rss_mb()}MB", flush=True)
        if not page_token:
            break
    return events


def get_cached_events(force=False, include_no_shows=False):
    """כמו fetch_events(), אבל עם cache משותף (CACHE_TTL_SECONDS) - כל מסך
    שצריך את היסטוריית היומן (דשבורד, לקוחות, כרטסת לקוח) קורא לזה במקום
    ל-fetch_events() ישירות, כדי לא לבצע שליפה כבדה מה-API בכל בקשה.
    תורים שסומנו "לא הגיע" לא נספרים (הכנסות, ביקורים, כרטיסייה) - אלא אם
    include_no_shows=True (מסך התורים של יום, שמציג אותם עם אפשרות לבטל)."""
    now = datetime.datetime.utcnow()
    stale = (
        not _events_cache["events"]
        or not _events_cache["fetched_at"]
        or (now - _events_cache["fetched_at"]).total_seconds() > CACHE_TTL_SECONDS
    )
    if force or stale:
        before = rss_mb()
        _events_cache["events"] = None  # משחררים את הרשימה הישנה לפני טעינה חדשה
        _events_cache["events"] = fetch_events()
        _events_cache["fetched_at"] = now
        print(f"[mem] calendar loaded: {len(_events_cache['events'])} events, "
              f"{before}MB -> {rss_mb()}MB", flush=True)
    if include_no_shows:
        return _events_cache["events"]
    no_shows = load_no_show_ids()
    if not no_shows:
        return _events_cache["events"]
    return [e for e in _events_cache["events"] if e.get("id") not in no_shows]


def load_no_show_ids():
    rows = _read_tab_rows(_noshows_rows_cache, NOSHOWS_TAB, NOSHOWS_SHEET_DATA_RANGE)
    return {r[0] for r in rows if r and r[0]}


def parse_event(ev, color_id_to_treatment=None):
    """מפענח אירוע בודד ל-(לקוח, טיפול, dt), או None אם זה לא תור בר-חיוב.
    משותף בין compute_stats לבין עמודי כרטסת הלקוח, כדי ששני המקומות יזהו
    לקוח/טיפול באותה דרך בדיוק."""
    start = ev.get("start", {})
    start_str = start.get("dateTime") or start.get("date")
    if not start_str:
        return None
    try:
        dt = datetime.datetime.fromisoformat(start_str.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)

    # normalize_treatment_name (לא רק strip) - שתי רווחים בין שם פרטי למשפחה
    # בתיאור האירוע ביומן (טעות הקלדה נפוצה) היו יוצרים "לקוח" כפול ברשימה,
    # כי "דנה לוי" ו-"דנה  לוי" נשארו שני מחרוזות שונות.
    customer = normalize_treatment_name(ev.get("description"))
    treatment = (color_id_to_treatment or {}).get(ev.get("colorId"))
    if not treatment:
        treatment = normalize_treatment_name(ev.get("location"))
    if not customer or not treatment:
        return None
    return customer, treatment, dt


def load_price_overrides():
    """(לקוח, תאריך מקומי YYYY-MM-DD) -> מחיר שעודכן ידנית בכרטסת."""
    return {key: e["price"] for key, e in load_client_notes().items() if e.get("price") is not None}


def walk_in_visits(calendar_keys):
    """ביקורים בלי תור ביומן (לקוח שהגיע בלי תור) שנרשם להם מחיר בכרטסת:
    [(לקוח, תאריך, סוג טיפול, מחיר)] - עד היום, בלי ביקורים שיש להם תור ביומן."""
    today = local_now().strftime("%Y-%m-%d")
    out = []
    for (client, date), e in load_client_notes().items():
        if e.get("price") is None or (client, date) in calendar_keys or date > today:
            continue
        out.append((client, date, e.get("treatment_type") or "ללא תור", e["price"]))
    return out


def _parse_changed_at(text):
    try:
        at = datetime.datetime.fromisoformat(str(text).strip())
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=LOCAL_TZ)


def load_price_history():
    """טיפול -> [(רגע השינוי, מחיר ישן, מחיר חדש, מספר שורה)] לפי הסדר."""
    out = defaultdict(list)
    rows = _read_tab_rows(_price_history_rows_cache, PRICE_HISTORY_TAB, PRICE_HISTORY_DATA_RANGE)
    for i, r in enumerate(rows):
        if len(r) < 4:
            continue
        name = normalize_treatment_name(r[0])
        at = _parse_changed_at(r[3])
        try:
            old = float(r[1])
        except ValueError:
            continue
        try:
            new = float(r[2])
        except ValueError:
            new = None
        if name and at:
            out[name].append((at, old, new, i + 2))
    for v in out.values():
        v.sort(key=lambda t: t[0])
    return out


def price_at(prices, history, treatment, dt):
    """המחיר של טיפול ברגע הביקור: אם המחיר שונה אחרי הביקור - המחיר הישן."""
    for at, old, _new, _row in history.get(treatment, ()):
        if dt < at:
            return old
    return prices.get(treatment)


def record_price_changes(old_prices, new_prices):
    """שומר בלשונית PriceHistory כל טיפול שהמחיר שלו השתנה, עם רגע השינוי."""
    now = local_now().replace(microsecond=0).isoformat()
    for name, new in new_prices.items():
        old = old_prices.get(name)
        if old is not None and float(old) != float(new):
            _append_row(_price_history_rows_cache, PRICE_HISTORY_TAB, [name, old, new, now])


def compute_stats(events, prices, price_colors=None, price_overrides=None):
    normalized_prices = {normalize_treatment_name(name): price for name, price in prices.items()}
    history = load_price_history()
    price_overrides = price_overrides or {}
    used_overrides = set()
    calendar_keys = set()
    color_id_to_treatment = {color_id: name for name, color_id in (price_colors or {}).items()}
    now = datetime.datetime.now(datetime.timezone.utc)

    monthly = defaultdict(lambda: defaultdict(lambda: {"visits": 0, "revenue": 0}))
    treatment_stats = defaultdict(lambda: {"count": 0, "revenue": 0})
    monthly_treatment_stats = defaultdict(lambda: defaultdict(lambda: {"count": 0, "revenue": 0}))
    monthly_totals = defaultdict(float)
    yearly_totals = defaultdict(float)
    future_monthly_totals = defaultdict(float)
    future_total = 0.0
    future_count = 0
    missing_prices = set()
    skipped = 0

    for ev in events:
        if ev.get("eventType") == "birthday":
            continue

        parsed = parse_event(ev, color_id_to_treatment)
        if not parsed:
            skipped += 1
            continue
        customer, treatment, dt = parsed

        price = price_at(normalized_prices, history, treatment, dt)
        visit_key = (customer, dt.astimezone(LOCAL_TZ).strftime("%Y-%m-%d"))
        calendar_keys.add(visit_key)
        if visit_key in price_overrides:
            # מחיר שעודכן בכרטסת גובר על המחירון. אם יש באותו יום כמה תורים לאותו
            # לקוח, המחיר שעודכן הוא של כל הביקור - נספר פעם אחת, בתור הראשון.
            price = 0 if visit_key in used_overrides else price_overrides[visit_key]
            used_overrides.add(visit_key)
        elif price is None:
            missing_prices.add(treatment)
            price = 0

        if dt > now:
            month_key = dt.strftime("%Y-%m")
            future_monthly_totals[month_key] += price
            future_total += price
            future_count += 1
            continue

        month_key = dt.strftime("%Y-%m")
        year_key = dt.strftime("%Y")

        monthly[month_key][customer]["visits"] += 1
        monthly[month_key][customer]["revenue"] += price

        treatment_stats[treatment]["count"] += 1
        treatment_stats[treatment]["revenue"] += price

        monthly_treatment_stats[month_key][treatment]["count"] += 1
        monthly_treatment_stats[month_key][treatment]["revenue"] += price

        monthly_totals[month_key] += price
        yearly_totals[year_key] += price

    # לקוחות שהגיעו בלי תור ביומן - נספרים לפי המחיר שנרשם בכרטסת
    for customer, date, treatment, price in walk_in_visits(calendar_keys):
        month_key, year_key = date[:7], date[:4]
        monthly[month_key][customer]["visits"] += 1
        monthly[month_key][customer]["revenue"] += price
        treatment_stats[treatment]["count"] += 1
        treatment_stats[treatment]["revenue"] += price
        monthly_treatment_stats[month_key][treatment]["count"] += 1
        monthly_treatment_stats[month_key][treatment]["revenue"] += price
        monthly_totals[month_key] += price
        yearly_totals[year_key] += price

    return {
        "monthly": monthly,
        "treatment_stats": treatment_stats,
        "monthly_treatment_stats": monthly_treatment_stats,
        "monthly_totals": monthly_totals,
        "yearly_totals": yearly_totals,
        "future_monthly_totals": future_monthly_totals,
        "future_total": future_total,
        "future_count": future_count,
        "missing_prices": sorted(missing_prices),
        "skipped": skipped,
        "total_events": len(events),
    }


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        password = request.form.get("password", "")
        if DASHBOARD_PASSWORD and password == DASHBOARD_PASSWORD:
            session["authed"] = True
            session.permanent = True
            next_url = request.args.get("next") or url_for("app_home")
            # רק נתיב פנימי - לא מפנים לאתר אחר דרך ?next=
            if not next_url.startswith("/") or next_url.startswith("//"):
                next_url = url_for("app_home")
            return redirect(next_url)
        flash("סיסמה שגויה")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
@login_required
def dashboard():
    return render_template("dashboard.html")


@app.route("/api/data")
@login_required
def api_data():
    force = request.args.get("refresh") == "1"
    now = datetime.datetime.utcnow()
    stale = (
        not _cache["data"]
        or not _cache["fetched_at"]
        or (now - _cache["fetched_at"]).total_seconds() > CACHE_TTL_SECONDS
    )
    if force or stale:
        events = get_cached_events(force=force)
        prices = load_prices()
        price_colors = load_price_colors()
        _cache["data"] = compute_stats(events, prices, price_colors, load_price_overrides())
        _cache["fetched_at"] = now

    payload = dict(_cache["data"])
    payload["fetched_at"] = _cache["fetched_at"].isoformat()
    return jsonify(payload)


@app.route("/prices", methods=["GET", "POST"])
@login_required
def prices_page():
    if request.method == "POST" and request.form.get("action") == "history_add":
        f = request.form
        name = normalize_treatment_name(f.get("h_name", ""))
        at = _parse_changed_at(f.get("h_from", ""))
        try:
            old = float(f.get("h_old", "").replace(",", "."))
        except ValueError:
            old = None
        current = {normalize_treatment_name(n): p for n, p in load_prices().items()}.get(name)
        if not name or not at or old is None:
            flash("צריך לבחור טיפול, מחיר קודם ותאריך")
        else:
            _append_row(_price_history_rows_cache, PRICE_HISTORY_TAB,
                        [name, old, current if current is not None else "", at.isoformat()])
            _cache["data"] = None
            flash(f"נשמר: {name} - {old:g}₪ לביקורים שלפני {at.strftime('%d/%m/%Y')}")
        return redirect(url_for("prices_page"))
    if request.method == "POST" and request.form.get("action") == "history_delete":
        row_no = request.form.get("row", "")
        rows = _read_tab_rows(_price_history_rows_cache, PRICE_HISTORY_TAB, PRICE_HISTORY_DATA_RANGE, force=True)
        keep = [r for i, r in enumerate(rows) if str(i + 2) != row_no]
        if len(keep) != len(rows):
            _rewrite_tab(_price_history_rows_cache, PRICE_HISTORY_TAB, PRICE_HISTORY_DATA_RANGE, keep)
            _cache["data"] = None
            flash("שינוי המחיר נמחק - הביקורים שלפניו יחושבו לפי המחיר הנוכחי")
        return redirect(url_for("prices_page"))
    if request.method == "POST":
        orig_names = request.form.getlist("orig_name")
        names = request.form.getlist("name")
        values = request.form.getlist("price")
        deleted = set(request.form.getlist("delete_orig"))
        new_prices = {}
        for orig_name, name, value in zip(orig_names, names, values):
            if orig_name in deleted:
                continue
            name = normalize_treatment_name(name)
            if not name:
                continue
            try:
                new_prices[name] = float(value)
            except ValueError:
                continue

        new_name = normalize_treatment_name(request.form.get("new_name", ""))
        new_price = request.form.get("new_price", "").strip()
        if new_name and new_price:
            try:
                new_prices[new_name] = float(new_price)
            except ValueError:
                pass

        record_price_changes({normalize_treatment_name(n): p for n, p in load_prices().items()}, new_prices)
        save_prices(new_prices)
        _cache["data"] = None
        flash("המחירון עודכן בהצלחה")
        return redirect(url_for("prices_page"))

    changes = sorted(
        ({"name": n, "at": at, "old": old, "new": new, "row": row}
         for n, lst in load_price_history().items() for at, old, new, row in lst),
        key=lambda c: c["at"], reverse=True)
    return render_template("prices.html", prices=load_prices(), changes=changes,
                           today=local_now().strftime("%Y-%m-%d"))


@app.route("/clients")
@login_required
def clients_list():
    events = get_cached_events()
    color_id_to_treatment = {color_id: name for name, color_id in load_price_colors().items()}
    now = datetime.datetime.now(datetime.timezone.utc)

    names = set()
    for ev in events:
        if ev.get("eventType") == "birthday":
            continue
        parsed = parse_event(ev, color_id_to_treatment)
        if not parsed:
            continue
        customer, _treatment, dt = parsed
        if dt <= now:
            names.add(customer)

    return render_template("clients.html", names=sorted(names))


@app.route("/clients/frequency")
@login_required
def clients_frequency():
    events = get_cached_events()
    prices = load_prices()
    price_colors = load_price_colors()
    stats = compute_stats(events, prices, price_colors)
    monthly = stats["monthly"]

    months = sorted(monthly.keys())
    visits_by_client = defaultdict(dict)
    totals_by_client = defaultdict(int)
    for month, clients_in_month in monthly.items():
        for client, s in clients_in_month.items():
            visits_by_client[client][month] = s["visits"]
            totals_by_client[client] += s["visits"]

    rows = [
        {
            "name": client,
            "total": totals_by_client[client],
            "counts": [visits_by_client[client].get(m, 0) for m in months],
        }
        for client in sorted(totals_by_client, key=lambda c: (-totals_by_client[c], c))
    ]

    return render_template("client_frequency.html", months=months, rows=rows)


@app.route("/clients/<path:name>", methods=["GET", "POST"])
@login_required
def client_card(name):
    name = normalize_treatment_name(name)

    if request.method == "POST":
        all_notes = load_client_notes()
        all_notes = {key: entry for key, entry in all_notes.items() if key[0] != name}

        dates = request.form.getlist("date")
        treatment_types = request.form.getlist("treatment_type")
        treatment_type_by_date = {
            date.strip(): treatment_type.strip()
            for date, treatment_type in zip(dates, treatment_types)
            if date.strip()
        }

        detail_dates = request.form.getlist("detail_date")
        companies = request.form.getlist("company")
        type_details = request.form.getlist("type_detail")
        numbers = request.form.getlist("number")
        amounts = request.form.getlist("amount")
        detail_oxidant_types = request.form.getlist("oxidant_type")
        detail_oxidant_amounts = request.form.getlist("oxidant_amount")
        row_materials = request.form.getlist("material")
        row_materials += [""] * (len(detail_dates) - len(row_materials))
        row_shampoo = request.form.getlist("shampoo_amount")
        row_shampoo += [""] * (len(detail_dates) - len(row_shampoo))
        row_zones = request.form.getlist("zone")
        row_zones += [""] * (len(detail_dates) - len(row_zones))

        details_by_date = defaultdict(list)
        for detail_date, company, type_detail, number, amount, oxidant_type, oxidant_amount, row_mat, zone, shampoo in zip(
            detail_dates, companies, type_details, numbers, amounts, detail_oxidant_types, detail_oxidant_amounts,
            row_materials, row_zones, row_shampoo,
        ):
            detail_date = detail_date.strip()
            detail = {
                "company": company.strip(),
                "type_detail": type_detail.strip(),
                "number": number.strip(),
                "amount": amount.strip(),
                "oxidant_type": oxidant_type.strip(),
                "oxidant_amount": oxidant_amount.strip(),
            }
            if shampoo.strip():
                detail["shampoo_amount"] = shampoo.strip()
            if detail_date and any(detail.values()):
                if len(row_materials_for(treatment_type_by_date.get(detail_date, ""))) > 1 and row_mat.strip():
                    detail["material"] = row_mat.strip()
                if zone.strip():
                    detail["zone"] = zone.strip()
                details_by_date[detail_date].append(detail)

        price_by_date = {}
        for d, v in zip(request.form.getlist("price_date"), request.form.getlist("visit_price")):
            v = v.strip().replace(",", ".").replace("₪", "")
            if d.strip() and v:
                try:
                    price_by_date[d.strip()] = float(v)
                except ValueError:
                    pass

        note_by_date = {
            d.strip(): n.strip()
            for d, n in zip(request.form.getlist("note_date"), request.form.getlist("visit_note"))
            if d.strip()
        }

        leftover_by_date = {
            d.strip(): v.strip()
            for d, v in zip(request.form.getlist("leftover_date"), request.form.getlist("visit_leftover"))
            if d.strip() and v.strip()
        }

        times_by_date = {
            d.strip(): v.strip()
            for d, v in zip(request.form.getlist("times_date"), request.form.getlist("visit_times"))
            if d.strip() and v.strip()
        }

        for date in set(treatment_type_by_date) | set(note_by_date) | set(price_by_date) | set(leftover_by_date) | set(times_by_date):
            treatment_type = treatment_type_by_date.get(date, "")
            details = details_by_date.get(date, [])
            # השדה הישן של "הערה" בתוך השורה הועבר להערת הביקור - לא שומרים אותו פעמיים
            key = legacy_note_key(treatment_type)
            if key:
                details = [{**d, key: ""} for d in details]
                details = [d for d in details if any(d.values())]
            note = note_by_date.get(date, "")
            price = price_by_date.get(date)
            if not treatment_type and not details and not note and price is None:
                continue
            all_notes[(name, date)] = {"treatment_type": treatment_type, "details": details,
                                       "note": note, "price": price}
            if leftover_by_date.get(date):
                all_notes[(name, date)]["leftover"] = leftover_by_date[date]
            if times_by_date.get(date):
                all_notes[(name, date)]["times"] = times_by_date[date]

        save_client_notes(all_notes)
        _cache["data"] = None  # ההכנסות יחושבו מחדש עם המחירים שעודכנו
        flash("הכרטסת עודכנה בהצלחה")
        return redirect(url_for("client_card", name=name))

    events = get_cached_events()
    prices = load_prices()
    price_colors = load_price_colors()
    color_id_to_treatment = {color_id: n for n, color_id in price_colors.items()}
    normalized_prices = {normalize_treatment_name(n): p for n, p in prices.items()}
    price_history = load_price_history()
    notes = load_client_notes()
    now = datetime.datetime.now(datetime.timezone.utc)
    today = local_now().date()
    completed_visits = 0

    history = []
    for ev in events:
        if ev.get("eventType") == "birthday":
            continue
        parsed = parse_event(ev, color_id_to_treatment)
        if not parsed:
            continue
        customer, treatment, dt = parsed
        # כולל תור של היום גם אם השעה שלו עוד לא הגיעה - הלקוח כבר במספרה
        is_today = dt.astimezone(LOCAL_TZ).date() == today
        if customer != name or (dt > now and not is_today):
            continue
        date_key = dt.astimezone(LOCAL_TZ).strftime("%Y-%m-%d")
        if dt <= now:
            completed_visits += 1
        note = notes.get((name, date_key), {})
        history.append({
            "date": date_key,
            "date_display": dt.strftime("%d/%m/%Y"),
            "treatment": treatment,
            "price": note.get("price") if note and note.get("price") is not None else (price_at(normalized_prices, price_history, treatment, dt) or 0),
            "list_price": price_at(normalized_prices, price_history, treatment, dt) or 0,
            "price_override": note.get("price") if note else None,
            # ברירת המחדל לסוג הטיפול היא מה שרשום ביומן לאותו ביקור - עם
            # אפשרות לשנות; ברגע שנשמר שינוי ידני, הוא גובר.
            "treatment_type": note.get("treatment_type") or treatment,
            "details": note.get("details") or [{}],
            "note": visit_note_for({**note, "treatment_type": note.get("treatment_type") or treatment}) if note else "",
            "leftover": note.get("leftover", "") if note else "",
            "times": note.get("times", "") if note else "",
        })
    # תמיד יש שורה לביקור של היום (גם ללקוח שלא ביומן / בלי תור), כדי שאפשר
    # יהיה לרשום צבע וטיפול כשהוא מגיע.
    # וגם ביקורים קודמים בלי תור ביומן שנרשמו בכרטסת
    today_key = today.strftime("%Y-%m-%d")
    seen_dates = {h["date"] for h in history}
    walk_dates = {d for (c, d) in notes if c == name and d <= today_key and d not in seen_dates}
    if today_key not in seen_dates:
        walk_dates.add(today_key)
    for date_key in sorted(walk_dates):
        note = notes.get((name, date_key), {})
        if date_key != today_key and not (note.get("treatment_type") or note.get("price") is not None
                                          or note.get("note") or note.get("details")):
            continue
        if date_key < today_key:
            completed_visits += 1
        tt = note.get("treatment_type", "")
        history.append({
            "date": date_key,
            "date_display": datetime.date.fromisoformat(date_key).strftime("%d/%m/%Y"),
            "treatment": "",
            "price": note.get("price") or 0,
            "list_price": normalized_prices.get(normalize_treatment_name(tt), 0),
            "price_override": note.get("price"),
            "treatment_type": tt,
            "details": note.get("details") or [{}],
            "note": visit_note_for(note) if note else "",
            "leftover": note.get("leftover", "") if note else "",
            "times": note.get("times", "") if note else "",
            "walk_in": True,
            "is_today": date_key == today_key,
        })
    history.sort(key=lambda h: h["date"], reverse=True)

    phone = phone_for_name(name)
    next_appt = None
    for ev in events:
        if ev.get("eventType") == "birthday":
            continue
        parsed = parse_event(ev, color_id_to_treatment)
        if parsed and parsed[0] == name and parsed[2] > now:
            local = parsed[2].astimezone(LOCAL_TZ)
            if next_appt is None or local < next_appt["dt"]:
                next_appt = {"dt": local, "treatment": parsed[1]}
    if next_appt:
        next_appt["display"] = f"{HEB_DAYS[next_appt['dt'].weekday()]} {next_appt['dt'].strftime('%d/%m %H:%M')}"

    return render_template(
        "client_card.html",
        name=name,
        phone=phone,
        phone_display=format_phone(phone),
        loyalty=loyalty_for(completed_visits),
        completed_visits=completed_visits,
        today_key=today.strftime("%Y-%m-%d"),
        last_visit=next((h["date_display"] for h in history if h["date"] < today.strftime("%Y-%m-%d")), ""),
        next_appt=next_appt,
        history=history,
        treatment_types=sorted(prices.keys()),
        list_prices=normalized_prices,
        field_sets=TREATMENT_FIELD_SETS,
        materials=load_materials(),
        inv_prices=inventory_prices(),
        amount_material=AMOUNT_FIELD_MATERIAL,
        field_set_default=TREATMENT_FIELD_SET_DEFAULT,
        multi_row_types=sorted(MULTI_ROW_TREATMENT_TYPES),
        sheet_configured=bool(PRICES_SHEET_ID),
    )


# ---------------------------------------------------------------------------
# אפליקציית המספרה: צ'ק-אין בברקוד, תורים של היום, כרטיסייה, התקנה בטלפון/אייפד
# ---------------------------------------------------------------------------

HEB_DAYS = ["יום ב'", "יום ג'", "יום ד'", "יום ה'", "יום ו'", "שבת", "יום א'"]


def normalize_phone(raw):
    """כל צורה של מספר (050-1234567, +972 50..., 972501234567@c.us) -> 972501234567."""
    d = re.sub(r"\D", "", str(raw or ""))
    if d.startswith("00"):
        d = d[2:]
    if d.startswith("0") and len(d) == 10:
        d = "972" + d[1:]
    return d if len(d) >= 9 else ""


def format_phone(phone):
    if phone.startswith("972") and len(phone) == 12:
        local = "0" + phone[3:]
        return f"{local[:3]}-{local[3:]}"
    return phone


def local_now():
    return datetime.datetime.now(LOCAL_TZ)


def ensure_tab(title):
    """יוצר לשונית (עם שורת כותרות) בגיליון אם היא עוד לא קיימת."""
    if title in _ensured_tabs or not PRICES_SHEET_ID:
        return
    service = get_sheets_service()
    meta = service.spreadsheets().get(spreadsheetId=PRICES_SHEET_ID, fields="sheets.properties.title").execute()
    titles = {s["properties"]["title"] for s in meta.get("sheets", [])}
    if title not in titles:
        service.spreadsheets().batchUpdate(
            spreadsheetId=PRICES_SHEET_ID,
            body={"requests": [{"addSheet": {"properties": {"title": title}}}]},
        ).execute()
        service.spreadsheets().values().update(
            spreadsheetId=PRICES_SHEET_ID, range=f"{title}!A1",
            valueInputOption="RAW", body={"values": [TAB_HEADERS[title]]},
        ).execute()
    _ensured_tabs.add(title)


def _read_tab_rows(cache, title, data_range, force=False):
    if not PRICES_SHEET_ID:
        return cache["rows"] or []
    now = datetime.datetime.utcnow()
    stale = (
        cache["rows"] is None
        or not cache["fetched_at"]
        or (now - cache["fetched_at"]).total_seconds() > CACHE_TTL_SECONDS
    )
    if force or stale:
        ensure_tab(title)
        result = get_sheets_service().spreadsheets().values().get(
            spreadsheetId=PRICES_SHEET_ID, range=data_range
        ).execute()
        cache["rows"] = result.get("values", [])
        cache["fetched_at"] = now
    return cache["rows"]


def _append_row(cache, title, row):
    if PRICES_SHEET_ID:
        ensure_tab(title)
        get_sheets_service().spreadsheets().values().append(
            spreadsheetId=PRICES_SHEET_ID, range=f"{title}!A1",
            valueInputOption="RAW", insertDataOption="INSERT_ROWS",
            body={"values": [row]},
        ).execute()
    if cache["rows"] is None:
        if PRICES_SHEET_ID:
            # הקאש עוד לא נטען (למשל מיד אחרי הפעלה מחדש): לא ממלאים אותו בשורה
            # החדשה בלבד - אחרת השורות הקיימות "נעלמות" עד שהקאש פג. הקריאה הבאה
            # תטען הכל מהגיליון, כולל השורה שנוספה עכשיו.
            return
        cache["rows"] = []
        cache["fetched_at"] = datetime.datetime.utcnow()
    cache["rows"].append([str(v) for v in row])


def load_clients(force=False):
    """phone -> {"name", "row"} מתוך לשונית Clients (row = מספר השורה בגיליון)."""
    clients = {}
    rows = _read_tab_rows(_clients_rows_cache, CLIENTS_TAB, CLIENTS_SHEET_DATA_RANGE, force)
    for i, row in enumerate(rows):
        phone = normalize_phone(row[0] if row else "")
        name = normalize_treatment_name(row[1]) if len(row) > 1 else ""
        if phone and name:
            clients[phone] = {"name": name, "row": i + 2}
    return clients


def phone_for_name(name):
    for phone, c in load_clients().items():
        if c["name"] == name:
            return phone
    return ""


def upsert_client(phone, name, source):
    """שומר/מעדכן לקוח לפי טלפון. מחזיר (name, is_new)."""
    clients = load_clients()
    existing = clients.get(phone)
    if existing:
        if name and name != existing["name"]:
            if PRICES_SHEET_ID:
                get_sheets_service().spreadsheets().values().update(
                    spreadsheetId=PRICES_SHEET_ID, range=f"{CLIENTS_TAB}!B{existing['row']}",
                    valueInputOption="RAW", body={"values": [[name]]},
                ).execute()
            _clients_rows_cache["rows"][existing["row"] - 2][1:2] = [name]
            return name, False
        return existing["name"], False
    _append_row(_clients_rows_cache, CLIENTS_TAB, [phone, name, local_now().isoformat(timespec="seconds"), source])
    return name, True


def load_checkins_today(date_key=None):
    today = date_key or local_now().strftime("%Y-%m-%d")
    out = []
    for row in _read_tab_rows(_checkins_rows_cache, CHECKINS_TAB, CHECKINS_SHEET_DATA_RANGE):
        if len(row) < 3 or not row[0].startswith(today):
            continue
        out.append({"time": row[0], "phone": normalize_phone(row[1]), "name": row[2],
                    "is_new": len(row) > 3 and row[3] == "yes"})
    return out


def loyalty_for(visits):
    """visits = ביקורים שהסתיימו (לפי היומן). כל ביקור LOYALTY_VISITS הוא מתנה."""
    if LOYALTY_VISITS <= 0:
        return None
    stamps = visits % LOYALTY_VISITS
    return {
        "total": LOYALTY_VISITS,
        "visits": visits,
        "stamps": stamps,
        "next_is_gift": stamps == LOYALTY_VISITS - 1,
        "left": LOYALTY_VISITS - 1 - stamps,
    }


def visits_by_client(events, color_id_to_treatment):
    """שם -> מספר תורים שהסתיימו, תאריך אחרון."""
    now = datetime.datetime.now(datetime.timezone.utc)
    counts = defaultdict(lambda: {"visits": 0, "last": None})
    for ev in events:
        if ev.get("eventType") == "birthday":
            continue
        parsed = parse_event(ev, color_id_to_treatment)
        if not parsed or parsed[2] > now:
            continue
        c = counts[parsed[0]]
        c["visits"] += 1
        if c["last"] is None or parsed[2] > c["last"]:
            c["last"] = parsed[2]
    return counts


def base_url():
    return PUBLIC_BASE_URL or request.url_root.rstrip("/")


def card_path_for_phone(phone):
    return url_for("card_by_phone", phone=phone)


def checkin_wa_link():
    if not BUSINESS_WHATSAPP:
        return ""
    return f"https://wa.me/{BUSINESS_WHATSAPP}?text={urllib.parse.quote(CHECKIN_MESSAGE)}"


@app.route("/manifest.webmanifest")
def manifest():
    data = {
        "name": "חזי דרור - מספרה",
        "short_name": "חזי מספרה",
        "lang": "he",
        "dir": "rtl",
        "start_url": "/app",
        "scope": "/",
        "display": "standalone",
        "background_color": "#100e0c",
        "theme_color": "#100e0c",
        "icons": [
            {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png"},
            {"src": "/static/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    }
    return Response(json.dumps(data, ensure_ascii=False), mimetype="application/manifest+json")


@app.route("/sw.js")
def service_worker():
    # Service worker מינימלי - מאפשר "התקנה" כאפליקציה. לא שומר נתוני לקוחות
    # במטמון: הכל נטען תמיד מהשרת.
    js = "self.addEventListener('install',e=>self.skipWaiting());" \
         "self.addEventListener('activate',e=>e.waitUntil(self.clients.claim()));" \
         "self.addEventListener('fetch',()=>{});"
    resp = Response(js, mimetype="application/javascript")
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/app")
@login_required
def app_home():
    events = get_cached_events()
    color_id_to_treatment = {cid: n for n, cid in load_price_colors().items()}
    counts = visits_by_client(events, color_id_to_treatment)
    clients = load_clients()
    by_name = {c["name"]: p for p, c in clients.items()}
    names = set(counts) | set(by_name)
    directory = []
    for n in sorted(names):
        phone = by_name.get(n, "")
        last = counts[n]["last"] if n in counts else None
        directory.append({
            "name": n,
            "phone": phone,
            "phone_display": format_phone(phone),
            "visits": counts[n]["visits"] if n in counts else 0,
            "last": last.astimezone(LOCAL_TZ).strftime("%d/%m/%y") if last else "",
            "url": url_for("client_card", name=n),
        })
    try:
        low_stock = [it for it in inventory_status() if it["low"]]
    except Exception:
        low_stock = []
    return render_template("app.html", directory=directory, loyalty_total=LOYALTY_VISITS, low_stock=low_stock,
                           has_checkin=bool(CHECKIN_SECRET), poster_ready=bool(BUSINESS_WHATSAPP))


@app.route("/api/today")
@login_required
def api_today():
    if request.args.get("refresh") == "1":
        _read_tab_rows(_checkins_rows_cache, CHECKINS_TAB, CHECKINS_SHEET_DATA_RANGE, force=True)
    force = request.args.get("refresh") == "1"
    if force:
        _read_tab_rows(_noshows_rows_cache, NOSHOWS_TAB, NOSHOWS_SHEET_DATA_RANGE, force=True)
    events = get_cached_events(force=force)
    all_events = get_cached_events(include_no_shows=True)
    no_shows = load_no_show_ids()
    color_id_to_treatment = {cid: n for n, cid in load_price_colors().items()}
    counts = visits_by_client(events, color_id_to_treatment)
    clients = load_clients()
    phone_by_name = {c["name"]: p for p, c in clients.items()}
    real_today = local_now().date()
    try:
        today = datetime.date.fromisoformat(request.args.get("date", "")) if request.args.get("date") else real_today
    except ValueError:
        today = real_today
    checkins = load_checkins_today(today.strftime("%Y-%m-%d"))
    arrived = {c["name"] for c in checkins}

    appts = []
    for ev in all_events:
        if ev.get("eventType") == "birthday":
            continue
        parsed = parse_event(ev, color_id_to_treatment)
        if not parsed:
            continue
        name, treatment, dt = parsed
        local = dt.astimezone(LOCAL_TZ)
        if local.date() != today:
            continue
        past = counts[name]["visits"] if name in counts else 0
        # תור של היום שכבר עבר נספר ב-past; הכרטיסייה מתייחסת לתור עצמו
        visit_no = past if dt <= datetime.datetime.now(datetime.timezone.utc) else past + 1
        no_show = ev.get("id") in no_shows
        appts.append({
            "id": ev.get("id", ""),
            "time": local.strftime("%H:%M"),
            "name": name,
            "treatment": treatment,
            "arrived": name in arrived,
            "no_show": no_show,
            # מתנה מחושבת רק להיום ולהמשך - בתאריך עבר הספירה כבר כוללת ביקורים מאוחרים יותר
            "gift": (not no_show and today >= real_today and bool(LOYALTY_VISITS)
                     and visit_no > 0 and visit_no % LOYALTY_VISITS == 0),
            "url": url_for("client_card", name=name),
            "phone_display": format_phone(phone_by_name.get(name, "")),
        })
    appts.sort(key=lambda a: a["time"])

    out_checkins = []
    for c in reversed(checkins):
        n = c["name"]
        loyalty = loyalty_for(counts[n]["visits"] if n in counts else 0)
        out_checkins.append({
            "time": c["time"][11:16],
            "name": n,
            "phone_display": format_phone(c["phone"]),
            "is_new": c["is_new"],
            "next_is_gift": bool(loyalty and loyalty["next_is_gift"]),
            "stamps": loyalty["stamps"] if loyalty else None,
            "url": card_path_for_phone(c["phone"]),
        })
    return jsonify({"checkins": out_checkins, "appointments": appts,
                    "date": f"{HEB_DAYS[today.weekday()]} {today.strftime('%d/%m')}",
                    "date_iso": today.strftime("%Y-%m-%d"),
                    "is_today": today == real_today})


@app.route("/api/no-show", methods=["POST"])
@login_required
def api_no_show():
    """מסמן תור כ"לא הגיע" (או מבטל סימון). היומן עצמו לא משתנה - הסימון נשמר
    בלשונית NoShows, והתור לא נספר בהכנסות, בביקורים ובכרטיסייה."""
    data = request.get_json(silent=True) or {}
    event_id = str(data.get("event_id", "")).strip()
    if not event_id:
        return jsonify({"ok": False, "error": "missing_event"}), 400
    undo = bool(data.get("undo"))
    rows = _read_tab_rows(_noshows_rows_cache, NOSHOWS_TAB, NOSHOWS_SHEET_DATA_RANGE, force=True)
    exists = any(r and r[0] == event_id for r in rows)
    if undo:
        if exists:
            keep = [r for r in rows if not (r and r[0] == event_id)]
            if PRICES_SHEET_ID:
                svc = get_sheets_service().spreadsheets().values()
                svc.clear(spreadsheetId=PRICES_SHEET_ID, range=NOSHOWS_SHEET_DATA_RANGE).execute()
                if keep:
                    svc.update(spreadsheetId=PRICES_SHEET_ID, range=f"{NOSHOWS_TAB}!A2",
                               valueInputOption="RAW", body={"values": keep}).execute()
            _noshows_rows_cache["rows"] = keep
    elif not exists:
        _append_row(_noshows_rows_cache, NOSHOWS_TAB, [
            event_id, normalize_treatment_name(data.get("name", "")),
            str(data.get("date", "")), local_now().isoformat(timespec="seconds"),
        ])
    _cache["data"] = None  # סטטיסטיקות ההכנסות יחושבו מחדש
    return jsonify({"ok": True})


@app.route("/api/latest-checkin")
@login_required
def api_latest_checkin():
    """הצ'ק-אין האחרון של היום - קריאה קלה מהזיכרון, שהמסך במספרה בודק כל כמה
    שניות כדי לפתוח לבד את הכרטסת של מי שסרק עכשיו."""
    checkins = load_checkins_today()
    if not checkins:
        return jsonify({"key": None})
    c = checkins[-1]
    return jsonify({
        "key": f"{c['time']}|{c['phone']}",
        "name": c["name"],
        "time": c["time"][11:16],
        "is_new": c["is_new"],
        "url": card_path_for_phone(c["phone"]),
        "age_sec": max(0, int((local_now() - datetime.datetime.fromisoformat(c["time"])).total_seconds())),
    })


@app.route("/c/<phone>")
@login_required
def card_by_phone(phone):
    phone = normalize_phone(phone)
    client = load_clients().get(phone)
    if client:
        return redirect(url_for("client_card", name=client["name"]))
    return redirect(url_for("new_client", phone=phone))


@app.route("/app/new", methods=["GET", "POST"])
@login_required
def new_client():
    error = ""
    phone_raw = request.values.get("phone", "")
    name = normalize_treatment_name(request.values.get("name", ""))
    if request.method == "POST":
        phone = normalize_phone(phone_raw)
        if not name:
            error = "צריך שם - בדיוק כמו שהוא נרשם בתיאור התור ביומן."
        elif not phone:
            error = "מספר הטלפון לא תקין. הקלידו 10 ספרות, לדוגמה 050-1234567."
        else:
            existing = load_clients().get(phone)
            if existing and existing["name"] != name:
                error = f"הטלפון הזה כבר שמור אצל {existing['name']}."
            else:
                upsert_client(phone, name, "app")
                flash(f"{name} נשמר/ה. רשמו את השם בדיוק כך בתיאור התור ביומן, כדי שההיסטוריה תתחבר לכרטסת.")
                return redirect(url_for("client_card", name=name))
    return render_template("new_client.html", phone=format_phone(normalize_phone(phone_raw)) or phone_raw,
                           name=name, error=error)


@app.route("/clients/<path:name>/phone", methods=["POST"])
@login_required
def set_client_phone(name):
    name = normalize_treatment_name(name)
    phone = normalize_phone(request.form.get("phone", ""))
    if not phone:
        flash("מספר הטלפון לא תקין.")
        return redirect(url_for("client_card", name=name))
    existing = load_clients().get(phone)
    if existing and existing["name"] != name:
        flash(f"הטלפון הזה כבר שמור אצל {existing['name']}.")
        return redirect(url_for("client_card", name=name))
    upsert_client(phone, name, "app")
    flash("הטלפון נשמר.")
    return redirect(url_for("client_card", name=name))


@app.route("/api/checkin", methods=["POST"])
def api_checkin():
    """נקרא מ-Make כשלקוח שולח את הודעת הברקוד בוואטסאפ. גוף JSON (או טופס):
    secret (או header X-Checkin-Secret), phone, ועוד:
    - name: השם מאנשי הקשר (כשנמצא איש קשר). הוא הקובע, ומעדכן את הגיליון.
    - whatsapp_name: השם של הלקוח בוואטסאפ - משמש רק ללקוח שלא מוכר בכלל.
    - fallback: true במסלול "לא נמצא באנשי הקשר". אם המסלול של "נמצא" כבר רשם
      את ההגעה הזו בדקות האחרונות, מחזירים skip=true ולא רושמים שוב.
    בתשובה: message (טקסט מוכן לשליחה לחזי), card_url, name, is_new, skip,
    create_contact (true = כדאי ליצור איש קשר בגוגל עם name ו-phone)."""
    data = request.get_json(silent=True) or request.form.to_dict()
    secret = request.headers.get("X-Checkin-Secret") or str(data.get("secret", ""))
    if not CHECKIN_SECRET or not hmac.compare_digest(secret.encode(), CHECKIN_SECRET.encode()):
        return jsonify({"ok": False, "error": "unauthorized"}), 401

    phone = normalize_phone(data.get("phone"))
    if not phone:
        return jsonify({"ok": False, "error": "bad_phone"}), 400
    contact_name = normalize_treatment_name(data.get("name"))
    whatsapp_name = normalize_treatment_name(data.get("whatsapp_name"))
    flag = lambda key: str(data.get(key, "")).lower() in ("1", "true", "yes")
    new_contact = flag("new_contact")
    fallback = flag("fallback")

    if fallback:
        cutoff = (local_now() - datetime.timedelta(minutes=3)).isoformat(timespec="seconds")
        recent = [r for r in _read_tab_rows(_checkins_rows_cache, CHECKINS_TAB, CHECKINS_SHEET_DATA_RANGE)
                  if len(r) > 1 and normalize_phone(r[1]) == phone and r[0] >= cutoff]
        if recent:
            return jsonify({"ok": True, "skip": True, "create_contact": False})

    existing = load_clients().get(phone)
    if contact_name:
        name, is_new = upsert_client(phone, contact_name, "contacts")
    elif existing and not (whatsapp_name and existing["name"].startswith("לקוח חדש")):
        name, is_new = existing["name"], False
    elif existing:
        # היה רק שם זמני ("לקוח חדש 05X-...") - מחליפים בשם שלו מהוואטסאפ
        name, is_new = upsert_client(phone, whatsapp_name, "checkin")
    else:
        name, is_new = upsert_client(phone, whatsapp_name or f"לקוח חדש {format_phone(phone)}", "checkin")
    # במסלול fallback הלקוח לא נמצא באנשי הקשר - מציעים ליצור אותו שם
    create_contact = fallback
    events = get_cached_events()
    color_id_to_treatment = {cid: n for n, cid in load_price_colors().items()}
    counts = visits_by_client(events, color_id_to_treatment)
    visits = counts[name]["visits"] if name in counts else 0
    loyalty = loyalty_for(visits)
    # "חדש" = איש קשר שנוצר עכשיו, או לקוח שלא מוכר לא בגיליון וגם לא ביומן.
    # לקוחה ותיקה עם היסטוריה ביומן שרק עכשיו נשמר לה טלפון אינה "חדשה".
    is_new = new_contact or (is_new and visits == 0)

    now = local_now()
    _append_row(_checkins_rows_cache, CHECKINS_TAB,
                [now.isoformat(timespec="seconds"), phone, name, "yes" if is_new else "no"])

    card_url = base_url() + card_path_for_phone(phone)
    lines = [f"✂️ {name} הגיע/ה למספרה ({now.strftime('%H:%M')})"]
    if is_new:
        lines.append("לקוח/ה חדש/ה - נוצרה כרטסת")
    elif loyalty:
        lines.append("🎁 הביקור הזה מתנה מהכרטיסייה!" if loyalty["next_is_gift"]
                     else f"כרטיסייה: {loyalty['stamps']}/{loyalty['total']}")
    lines.append(card_url)

    return jsonify({
        "ok": True, "skip": False, "create_contact": create_contact,
        "name": name, "phone": phone, "is_new": is_new, "visits": visits,
        "next_is_gift": bool(loyalty and loyalty["next_is_gift"]),
        "card_url": card_url, "app_url": base_url() + url_for("app_home"),
        "message": "\n".join(lines),
        # אותה הודעה, מוכנה להדבקה בתוך מחרוזת JSON ב-Make (שורות חדשות ומירכאות
        # מקודדות), כדי שגוף הבקשה ל-Green-API לא יישבר (ראו תקלה #10).
        "message_json": json.dumps("\n".join(lines), ensure_ascii=False)[1:-1],
    })


@app.route("/app/broadcast")
@login_required
def broadcast_page():
    rows = _read_tab_rows(_broadcasts_rows_cache, BROADCASTS_TAB, BROADCASTS_SHEET_DATA_RANGE)
    recent = [{"time": r[0][:16].replace("T", " "), "mode": r[1], "status": r[2] if len(r) > 2 else "",
               "message": r[3] if len(r) > 3 else ""} for r in reversed(rows[-10:]) if len(r) >= 2]
    return render_template("broadcast.html", configured=bool(MAKE_BROADCAST_WEBHOOK), recent=recent,
                           all_enabled=BROADCAST_ALL_ENABLED,
                           placeholder=NAME_PLACEHOLDER, owner_name=OWNER_NAME,
                           header=BROADCAST_HEADER, footer=BROADCAST_FOOTER,
                           contact_line=f"ליצירת קשר עם חזי: {base_url()}/wa",
                           owner_phone=format_phone(OWNER_WHATSAPP))


@app.route("/api/broadcast", methods=["POST"])
@login_required
def api_broadcast():
    """שולח ל-Make בקשה להודעה מרוכזת. mode=test -> רק לטלפון של חזי;
    mode=all -> לכל אנשי הקשר בגוגל (Make עובר עליהם ומחליף את {שם})."""
    data = request.get_json(silent=True) or {}
    mode = data.get("mode")
    body = (data.get("message") or "").strip()
    message = compose_broadcast(body) if body else ""
    if mode not in ("test", "all"):
        return jsonify({"ok": False, "error": "bad_mode"}), 400
    if mode == "all" and not BROADCAST_ALL_ENABLED:
        return jsonify({"ok": False, "error": "disabled",
                        "text": "השליחה לכולם כבויה, כדי לשמור על מספר הוואטסאפ של העסק מחסימה."}), 403
    if not message:
        return jsonify({"ok": False, "error": "empty", "text": "כתבו את תוכן ההודעה."}), 400
    if len(message) > 1500:
        return jsonify({"ok": False, "error": "too_long", "text": "ההודעה ארוכה מדי (עד 1,500 תווים)."}), 400
    if not MAKE_BROADCAST_WEBHOOK:
        return jsonify({"ok": False, "error": "not_configured",
                        "text": "השליחה עוד לא מחוברת: חסר MAKE_BROADCAST_WEBHOOK בהגדרות השרת."}), 400

    rows = _read_tab_rows(_broadcasts_rows_cache, BROADCASTS_TAB, BROADCASTS_SHEET_DATA_RANGE)
    if mode == "all":
        # הגנה מלחיצה כפולה: אותה הודעה לכולם פעמיים תוך 30 דקות
        cutoff = (local_now() - datetime.timedelta(minutes=30)).isoformat(timespec="seconds")
        if any(len(r) > 3 and r[1] == "all" and r[2] == "sent" and r[0] >= cutoff and r[3] == message for r in rows):
            return jsonify({"ok": False, "error": "duplicate",
                            "text": "ההודעה הזו כבר נשלחה לכולם בחצי השעה האחרונה."}), 409

    payload = {
        "secret": CHECKIN_SECRET,
        "mode": mode,
        "message_json": json.dumps(message, ensure_ascii=False)[1:-1],
        "placeholder": NAME_PLACEHOLDER,
        "test_chat_id": f"{OWNER_WHATSAPP}@c.us",
        "test_name": OWNER_NAME,
    }
    status = "sent"
    try:
        req = urllib.request.Request(MAKE_BROADCAST_WEBHOOK, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=20) as resp:
            ok = 200 <= resp.status < 300
    except Exception:
        ok = False
    if not ok:
        status = "failed"
    _append_row(_broadcasts_rows_cache, BROADCASTS_TAB,
                [local_now().isoformat(timespec="seconds"), mode, status, message])
    if not ok:
        return jsonify({"ok": False, "error": "make_failed",
                        "text": "Make לא קיבל את הבקשה. בדקו שהתרחיש פעיל ונסו שוב."}), 502
    return jsonify({"ok": True})


@app.route("/wa")
def contact_redirect():
    """קישור ציבורי ליצירת קשר: מציג בוואטסאפ תצוגה מקדימה ממותגת (לוגו), ומעביר
    מיד לשיחה בוואטסאפ הפרטי של חזי. בלי סיסמה - אין כאן שום נתון פרטי."""
    target = f"https://wa.me/{OWNER_WHATSAPP}"
    image = base_url() + url_for("static", filename="og-contact.jpg")
    html = f"""<!doctype html><html lang="he" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>חזי דרור · עיצוב שיער</title>
<meta property="og:type" content="website">
<meta property="og:title" content="חזי דרור · עיצוב שיער ✂️">
<meta property="og:description" content="לחצו כאן לשיחה עם חזי בוואטסאפ">
<meta property="og:image" content="{image}">
<meta property="og:image:width" content="1200"><meta property="og:image:height" content="630">
<meta property="og:url" content="{base_url()}/wa">
<meta name="twitter:card" content="summary_large_image">
<meta http-equiv="refresh" content="0; url={target}">
<style>body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#100e0c;color:#f4ecdf;font-family:Arial,sans-serif;text-align:center}}a{{color:#e8bb5a;font-size:20px}}</style>
</head><body><div><p>מעבירים אותך לוואטסאפ של חזי…</p><a href="{target}">לחצו כאן אם זה לא קורה לבד</a></div>
<script>location.replace({json.dumps(target)});</script></body></html>"""
    resp = Response(html, mimetype="text/html")
    resp.headers["Cache-Control"] = "public, max-age=3600"
    return resp


HEB_MONTHS = ["ינואר", "פברואר", "מרץ", "אפריל", "מאי", "יוני", "יולי", "אוגוסט",
              "ספטמבר", "אוקטובר", "נובמבר", "דצמבר"]


def calendar_by_day():
    """תאריך מקומי -> {"amount", "count"}: ההכנסה לפי היומן (מחירון + מחירים
    שעודכנו בכרטסת, בלי תורים שסומנו "לא הגיע"), רק לתורים שכבר התקיימו."""
    events = get_cached_events()
    prices = {normalize_treatment_name(n): p for n, p in load_prices().items()}
    color_id_to_treatment = {cid: n for n, cid in load_price_colors().items()}
    overrides = load_price_overrides()
    history = load_price_history()
    used = set()
    now = datetime.datetime.now(datetime.timezone.utc)
    days = defaultdict(lambda: {"amount": 0.0, "count": 0})
    calendar_keys = set()
    for ev in events:
        if ev.get("eventType") == "birthday":
            continue
        parsed = parse_event(ev, color_id_to_treatment)
        if not parsed:
            continue
        customer, treatment, dt = parsed
        day = dt.astimezone(LOCAL_TZ).strftime("%Y-%m-%d")
        key = (customer, day)
        calendar_keys.add(key)
        if dt > now:
            continue
        if key in overrides:
            price = 0 if key in used else overrides[key]
            used.add(key)
        else:
            price = price_at(prices, history, treatment, dt) or 0
        days[day]["amount"] += price
        days[day]["count"] += 1
    for customer, day, treatment, price in walk_in_visits(calendar_keys):
        days[day]["amount"] += price
        days[day]["count"] += 1
    return days


def _num(v):
    try:
        return float(v) if str(v).strip() != "" else None
    except ValueError:
        return None


def load_daily_totals():
    """תאריך -> {"amount", "cash", "credit", "note"}. amount = מזומן + אשראי.
    בשורות ישנות (מלפני הפיצול) יש רק amount, ו-cash/credit הם None."""
    out = {}
    for r in _read_tab_rows(_daily_rows_cache, DAILY_TAB, DAILY_SHEET_DATA_RANGE):
        if len(r) < 2 or not r[0]:
            continue
        amount = _num(r[1])
        if amount is None:
            continue
        cash = _num(r[4]) if len(r) > 4 else None
        credit = _num(r[5]) if len(r) > 5 else None
        notax = _num(r[6]) if len(r) > 6 else None
        # הוצאות אישיות ששולמו מהקופה: לא יורדות מההכנסות/הרווח, רק מיתרת המזומן
        personal = _num(r[7]) if len(r) > 7 else None
        legacy = cash is None and credit is None and notax is None and personal is None
        out[r[0]] = {"amount": amount, "note": r[2] if len(r) > 2 else "",
                     # שורה מלפני הפיצול: כל הסכום נחשב מזומן עד שמחלקים אותו
                     "cash": amount if legacy else cash, "credit": credit, "legacy": legacy,
                     "notax": notax,
                     # יש סכום חייב במס שנרשם (לא רק הכנסה ללא מס) - רק אז היום נספר מול היומן
                     "has_tax": legacy or cash is not None or credit is not None,
                     "personal": personal,
                     "personal_items": _personal_items(r[8] if len(r) > 8 else "", personal),
                     # יש הכנסה כלשהי שנרשמה (ולא רק הוצאות אישיות)
                     "has_income": legacy or cash is not None or credit is not None or notax is not None,
                     "total": amount + (notax or 0)}
    return out


def _personal_items(raw, total):
    """פירוט ההוצאות האישיות: [{"desc", "amount"}]. נשמר כ-JSON בעמודה I;
    שורות ישנות (טקסט חופשי עם סכום אחד) הופכות לפריט אחד."""
    raw = (raw or "").strip()
    if raw.startswith("["):
        try:
            return [{"desc": str(i.get("d", "")), "amount": float(i.get("a") or 0)}
                    for i in json.loads(raw) if isinstance(i, dict)]
        except (ValueError, TypeError):
            pass
    return [{"desc": raw, "amount": total}] if (raw or total) else []


def save_daily_total(day, cash, credit, note, delete=False, notax=None, personal=None, personal_items=None):
    """שומר/מעדכן את הסכום של יום אחד (הכנסה ללא מס, מזומן, אשראי), או מוחק אותו.
    Amount = מזומן + אשראי בלבד (חייב במס). ההכנסה ללא מס נשמרת בנפרד (NoTax)."""
    rows = [r for r in _read_tab_rows(_daily_rows_cache, DAILY_TAB, DAILY_SHEET_DATA_RANGE, force=True)
            if r and r[0] != day]
    if not delete:
        rows.append([day, (cash or 0) + (credit or 0), note, local_now().isoformat(timespec="seconds"),
                     "" if cash is None else cash, "" if credit is None else credit,
                     "" if notax is None else notax, "" if personal is None else personal,
                     json.dumps([{"d": i["desc"], "a": i["amount"]} for i in (personal_items or [])],
                                ensure_ascii=False) if personal_items else ""])
    rows.sort(key=lambda r: r[0])
    if PRICES_SHEET_ID:
        ensure_tab(DAILY_TAB)
        svc = get_sheets_service().spreadsheets().values()
        svc.clear(spreadsheetId=PRICES_SHEET_ID, range=DAILY_SHEET_DATA_RANGE).execute()
        svc.update(spreadsheetId=PRICES_SHEET_ID, range=f"{DAILY_TAB}!A1",
                   valueInputOption="RAW", body={"values": [TAB_HEADERS[DAILY_TAB]]}).execute()
        if rows:
            svc.update(spreadsheetId=PRICES_SHEET_ID, range=f"{DAILY_TAB}!A2",
                       valueInputOption="RAW", body={"values": rows}).execute()
    _daily_rows_cache["rows"] = [[str(v) for v in r] for r in rows]
    _daily_rows_cache["fetched_at"] = datetime.datetime.utcnow()


def tax_shares(year):
    """לכל חודש: שיעור המע"מ, וחלק המיסים הישירים (ביטוח לאומי + מס הכנסה) מכל
    שקל הכנסה נטו - לפי החישוב של מסך הכספים לאותו חודש (כולל ההוצאות)."""
    try:
        s, months, _y, _e, _o = finance_year(year)
    except Exception:
        return {}, fin.DEFAULT_SETTINGS["vat_rate"]
    shares = {}
    for m in months:
        shares[m["ym"]] = ((m["bl"] + m["income_tax"]) / m["income_net"]) if m["income_net"] > 0 else 0.0
    return shares, s["vat_rate"]


def net_of_taxes(entry, share, vat_rate):
    """נקי ממיסים ליום: מזומן + אשראי בלי מע"מ, פחות החלק היחסי של ביטוח לאומי
    ומס הכנסה, ועוד ההכנסה ללא מס (שלא ממוסה). לפני הוצאות."""
    if not entry:
        return None
    taxable = entry["amount"]  # מזומן + אשראי (או סכום ישן)
    net = taxable / (1 + vat_rate / 100)
    return net * (1 - share) + (entry["notax"] or 0)


def _diff(actual, cal):
    return None if actual is None else actual - cal


@app.route("/app/daily", methods=["GET", "POST"])
@login_required
def daily_page():
    today = local_now().date()
    if request.method == "POST":
        day = request.form.get("day", "")
        try:
            datetime.date.fromisoformat(day)
        except ValueError:
            flash("תאריך לא תקין.")
            return redirect(url_for("daily_page"))
        note = request.form.get("note", "").strip()
        clean = lambda k: request.form.get(k, "").strip().replace(",", "").replace("₪", "")
        raw_cash, raw_credit, raw_notax = clean("cash"), clean("credit"), clean("notax")
        # הוצאות אישיות: כמה שורות (תיאור + סכום); הסכום הכולל נשמר בעמודה H
        p_items = []
        for desc, amt in zip(request.form.getlist("p_desc"), request.form.getlist("p_amount")):
            desc, amt = desc.strip()[:100], amt.strip().replace(",", "").replace("₪", "")
            if desc or amt:
                p_items.append((desc, amt))
        raw_personal = "x" if p_items else ""
        if request.form.get("delete"):
            save_daily_total(day, None, None, "", delete=True)
            flash("הסכום של היום נמחק.")
        elif not raw_cash and not raw_credit and not raw_notax and not raw_personal:
            flash("הקלידו סכום: הכנסה ללא מס, מזומן, אשראי או הוצאות אישיות.")
        else:
            try:
                cash = float(raw_cash) if raw_cash else None
                credit = float(raw_credit) if raw_credit else None
                notax = float(raw_notax) if raw_notax else None
                items = [{"desc": d, "amount": float(a) if a else 0.0} for d, a in p_items]
                personal = sum(i["amount"] for i in items) if items else None
                save_daily_total(day, cash, credit, note, notax=notax, personal=personal, personal_items=items)
                flash("הסכום נשמר.")
            except ValueError:
                flash("הסכום לא תקין. הקלידו מספר, למשל 1250.")
        return redirect(url_for("daily_page", date=day, month=request.form.get("month") or day[:7]))

    try:
        day = datetime.date.fromisoformat(request.args.get("date", "")) if request.args.get("date") else today
    except ValueError:
        day = today
    month = request.args.get("month") or day.strftime("%Y-%m")
    if not re.fullmatch(r"\d{4}-\d{2}", month):
        month = day.strftime("%Y-%m")
    year = month[:4]

    cal = calendar_by_day()
    all_daily = load_daily_totals()
    # הכנסה ללא מס נספרת כהכנסה רגילה בסגירת היום (גם בהפרש מול היומן);
    # רק בחישובי המס (מסך הכספים) היא לא נכנסת
    # ימים שנרשמו בהם רק הוצאות אישיות לא נחשבים כהכנסה שנרשמה
    actual = {d: a for d, a in all_daily.items() if a["has_income"]}
    day_key = day.strftime("%Y-%m-%d")
    form_entry = all_daily.get(day_key)
    entry = actual.get(day_key)
    personal_of = lambda d: (all_daily.get(d) or {}).get("personal")
    cal_day = cal.get(day_key, {"amount": 0.0, "count": 0})

    # פירוט חודשי: כל יום שיש בו תורים או סכום שנרשם
    month_days = sorted({d for d in list(cal) + list(all_daily) if d.startswith(month)}, reverse=True)
    m_rows, m_cal, m_act, m_act_cal = [], 0.0, 0.0, 0.0
    m_cash = sum((actual[d]["cash"] or 0) for d in actual if d.startswith(month))
    m_notax = sum((a["notax"] or 0) for d, a in all_daily.items() if d.startswith(month))
    m_credit = sum((actual[d]["credit"] or 0) for d in actual if d.startswith(month))
    m_personal = sum((a["personal"] or 0) for d, a in all_daily.items() if d.startswith(month))
    for d in month_days:
        c = cal.get(d, {"amount": 0.0, "count": 0})
        a = actual.get(d)
        dd = datetime.date.fromisoformat(d)
        nt = (all_daily.get(d) or {}).get("notax")
        m_rows.append({"date": d, "label": f"{HEB_DAYS[dd.weekday()]} {dd.strftime('%d/%m')}",
                       "notax": nt,
                       "total": a["total"] if a else None,
                       "cal": c["amount"], "count": c["count"],
                       "actual": a["amount"] if a else None, "note": a["note"] if a else "",
                       "cash": a["cash"] if a else None, "credit": a["credit"] if a else None,
                       "personal": personal_of(d),
                       "personal_note": ", ".join(i["desc"] for i in (all_daily.get(d) or {}).get("personal_items", []) if i["desc"]),
                       # יתרה ללא מס: ההכנסה ללא מס פחות ההוצאות האישיות
                       "cash_left": (nt or 0) - (personal_of(d) or 0) if (nt or personal_of(d)) else None,
                       "diff": _diff(a["total"] if a else None, c["amount"])})
        m_cal += c["amount"]
        if a:
            m_act += a["total"]
            m_act_cal += c["amount"]

    # נקי ממיסים: לפי שיעורי המס של כל חודש במסך הכספים
    shares, vat_rate = tax_shares(year)
    for r in m_rows:
        r["net"] = net_of_taxes(actual.get(r["date"]), shares.get(r["date"][:7], 0.0), vat_rate)
    m_net = sum(r["net"] for r in m_rows if r["net"] is not None)

    # סיכום שנתי לפי חודשים
    y_rows, y_cal, y_act, y_act_cal = [], 0.0, 0.0, 0.0
    for m in range(1, 13):
        key = f"{year}-{m:02d}"
        c_sum = sum(v["amount"] for d, v in cal.items() if d.startswith(key))
        days_with_actual = [d for d in actual if d.startswith(key)]
        a_sum = sum(actual[d]["total"] for d in days_with_actual)
        a_cal = sum(cal.get(d, {"amount": 0.0})["amount"] for d in days_with_actual)
        if not c_sum and not days_with_actual and not any(d2.startswith(key) for d2 in all_daily):
            continue
        y_rows.append({"month": key, "label": HEB_MONTHS[m - 1], "cal": c_sum,
                       "actual": a_sum if days_with_actual else None, "days": len(days_with_actual),
                       "cash": sum((actual[d]["cash"] or 0) for d in days_with_actual) if days_with_actual else None,
                       "notax": sum((a["notax"] or 0) for d2, a in all_daily.items() if d2.startswith(key)) or None,
                       "credit": sum((actual[d]["credit"] or 0) for d in days_with_actual) if days_with_actual else None,
                       "personal": sum((a["personal"] or 0) for d2, a in all_daily.items() if d2.startswith(key)) or None,
                       "diff": (a_sum - a_cal) if days_with_actual else None,
                       "net": sum(net_of_taxes(actual[d], shares.get(key, 0.0), vat_rate) for d in days_with_actual)
                              if days_with_actual else None})
        y_cal += c_sum
        y_act += a_sum
        y_act_cal += a_cal

    prev_m = (datetime.date.fromisoformat(month + "-01") - datetime.timedelta(days=1)).strftime("%Y-%m")
    next_m = (datetime.date.fromisoformat(month + "-01") + datetime.timedelta(days=32)).strftime("%Y-%m")
    return render_template(
        "daily.html",
        day=day_key, day_label=f"{HEB_DAYS[day.weekday()]} {day.strftime('%d/%m/%Y')}",
        notax_by_day={d: a["notax"] for d, a in all_daily.items() if a["notax"]},
        m_net=m_net, day_net=net_of_taxes(entry, shares.get(day_key[:7], 0.0), vat_rate),
        is_today=day == today, is_future=day > today,
        cal_day=cal_day, entry=entry, form_entry=form_entry,
        day_personal=personal_of(day_key), day_notax=(form_entry or {}).get("notax"),
        m_personal=m_personal, m_cash_left=m_notax - m_personal,
        day_diff=_diff(entry["total"] if entry else None, cal_day["amount"]),
        month=month, month_label=f"{HEB_MONTHS[int(month[5:]) - 1]} {month[:4]}",
        prev_month=prev_m, next_month=next_m,
        m_rows=m_rows, m_cal=m_cal, m_act=m_act, m_cash=m_cash, m_credit=m_credit, m_notax=m_notax, m_diff=(m_act - m_act_cal) if any(r["actual"] is not None for r in m_rows) else None,
        year=year, y_rows=y_rows, y_cal=y_cal, y_act=y_act,
        y_cash=sum(r["cash"] or 0 for r in y_rows),
        y_personal=sum(r["personal"] or 0 for r in y_rows),
        y_cash_left=sum(r["notax"] or 0 for r in y_rows) - sum(r["personal"] or 0 for r in y_rows),
        y_credit=sum(r["credit"] or 0 for r in y_rows),
        y_notax=sum(r["notax"] or 0 for r in y_rows), y_net=sum(r["net"] or 0 for r in y_rows), y_diff=(y_act - y_act_cal) if any(r["actual"] is not None for r in y_rows) else None,
    )


# ---------------------------------------------------------------------------
# כספים: הכנסות חייבות/לא חייבות במס, הוצאות, מע"מ, ביטוח לאומי ומס הכנסה
# ---------------------------------------------------------------------------

def _rewrite_tab(cache, title, data_range, rows):
    """דריסה מלאה של לשונית (בשביל מחיקה/עדכון של שורה)."""
    if PRICES_SHEET_ID:
        ensure_tab(title)
        svc = get_sheets_service().spreadsheets().values()
        svc.clear(spreadsheetId=PRICES_SHEET_ID, range=data_range).execute()
        if rows:
            svc.update(spreadsheetId=PRICES_SHEET_ID, range=f"{title}!A2",
                       valueInputOption="RAW", body={"values": rows}).execute()
    cache["rows"] = [[str(v) for v in r] for r in rows]
    cache["fetched_at"] = datetime.datetime.utcnow()


def _money(v):
    """'1,250' / '600₪' / '1000 גרם' -> מספר. בלי מספר בכלל -> None."""
    m = re.search(r"-?\d+(?:\.\d+)?", str(v or "").replace(",", ""))
    return float(m.group(0)) if m else None


def load_expenses():
    out = []
    for r in _read_tab_rows(_expenses_rows_cache, EXPENSES_TAB, EXPENSES_SHEET_DATA_RANGE):
        r = r + [""] * (10 - len(r))
        amount = _num(r[7])
        if not r[0] or amount is None:
            continue
        out.append({"id": r[0], "kind": r[1] or "variable", "date": r[2], "start": r[3], "end": r[4],
                    "desc": r[5], "category": r[6], "amount": amount, "vat": r[8] == "yes", "note": r[9]})
    return out


def load_other_income():
    out = []
    for r in _read_tab_rows(_other_income_rows_cache, OTHER_INCOME_TAB, OTHER_INCOME_SHEET_DATA_RANGE):
        r = r + [""] * (5 - len(r))
        amount = _num(r[3])
        if not r[0] or amount is None:
            continue
        out.append({"id": r[0], "date": r[1], "category": r[2], "amount": amount, "note": r[4]})
    return out


def load_tax_settings():
    stored = {r[0]: r[1] for r in _read_tab_rows(_tax_settings_rows_cache, TAX_SETTINGS_TAB, TAX_SETTINGS_SHEET_DATA_RANGE)
              if len(r) > 1 and r[0]}
    return fin.merged_settings(stored)


def taxable_income_by_month(year):
    """חודש -> {"gross", "recorded", "estimated", "est_days"}: הכנסה חייבת במס (ברוטו).
    ימים עם סגירת יום - לפי הסכום שנרשם; ימים שעברו בלי סגירת יום - לפי היומן (הערכה)."""
    cal = calendar_by_day()
    actual = {d: a for d, a in load_daily_totals().items() if a["has_tax"]}
    today = local_now().strftime("%Y-%m-%d")
    months = {f"{year}-{m:02d}": {"gross": 0.0, "recorded": 0.0, "estimated": 0.0, "est_days": 0, "cash": 0.0, "credit": 0.0}
              for m in range(1, 13)}
    for d in set(cal) | set(actual):
        ym = d[:7]
        if ym not in months or d > today:
            continue
        if d in actual:
            a = actual[d]
            months[ym]["recorded"] += a["amount"]
            months[ym]["cash"] += a["cash"] or 0
            months[ym]["credit"] += a["credit"] or 0
        elif cal.get(d, {}).get("amount"):
            months[ym]["estimated"] += cal[d]["amount"]
            months[ym]["est_days"] += 1
    for m in months.values():
        m["gross"] = m["recorded"] + m["estimated"]
    return months


def finance_year(year):
    s = load_tax_settings()
    income = taxable_income_by_month(year)
    expenses = load_expenses()
    other = load_other_income()
    daily = load_daily_totals()
    months = []
    current_ym = local_now().strftime("%Y-%m")
    for m in range(1, 13):
        ym = f"{year}-{m:02d}"
        # הוצאה קבועה נספרת רק בחודשים שכבר הגיעו (לא בחודשים עתידיים של השנה)
        exps = [e for e in expenses if (e["kind"] == "fixed" and ym <= current_ym and fin.fixed_applies(e, ym))
                or (e["kind"] != "fixed" and e["date"].startswith(ym))]
        oth = [o for o in other if o["date"].startswith(ym)]
        # הכנסה ללא מס שנרשמה בסגירת יום
        oth += [{"amount": a["notax"]} for d, a in daily.items() if d.startswith(ym) and a["notax"]]
        row = fin.month_numbers(ym, income[ym]["gross"], exps, oth, s)
        row["income_info"] = income[ym]
        row["label"] = HEB_MONTHS[m - 1]
        months.append(row)
    return s, months, fin.year_numbers(months, s), expenses, other


@app.route("/app/finance")
@login_required
def finance_page():
    today = local_now().date()
    ym = request.args.get("month") or today.strftime("%Y-%m")
    if not re.fullmatch(r"\d{4}-\d{2}", ym):
        ym = today.strftime("%Y-%m")
    year = ym[:4]
    s, months, year_tot, expenses, other = finance_year(year)
    month = next(m for m in months if m["ym"] == ym)
    first = datetime.date.fromisoformat(ym + "-01")
    prev_m = (first - datetime.timedelta(days=1)).strftime("%Y-%m")
    next_m = (first + datetime.timedelta(days=32)).strftime("%Y-%m")
    fixed = sorted([e for e in expenses if e["kind"] == "fixed"], key=lambda e: (e["category"], e["desc"]))
    variable = sorted([e for e in expenses if e["kind"] != "fixed" and e["date"].startswith(ym)],
                      key=lambda e: e["date"], reverse=True)
    other_m = sorted([o for o in other if o["date"].startswith(ym)], key=lambda o: o["date"], reverse=True)
    max_bar = max([max(m["income_all_net"], m["exp_net"]) for m in months] + [1])
    mat_cost = materials_cost_by_month(year)
    return render_template(
        "finance.html", ym=ym, month_label=f"{HEB_MONTHS[first.month - 1]} {year}", year=year,
        prev_month=prev_m, next_month=next_m, today=today.strftime("%Y-%m-%d"),
        s=s, m=month, months=months, y=year_tot, max_bar=max_bar,
        fixed=fixed, variable=variable, other_m=other_m,
        fixed_month_total=sum(e["amount"] for e in fixed if fin.fixed_applies(e, ym)),
        mat_cost=mat_cost, mat_month=mat_cost[ym],
        mat_year={"cost": sum(v["cost"] for v in mat_cost.values()), "visits": sum(v["visits"] for v in mat_cost.values())},
        daily_notax=sum(a["notax"] or 0 for d, a in load_daily_totals().items() if d.startswith(ym)),
        categories=fin.EXPENSE_CATEGORIES, tax_categories=fin.TAX_PAYMENT_CATEGORIES,
        other_categories=fin.OTHER_INCOME_CATEGORIES, setting_labels=fin.SETTING_LABELS,
        defaults=fin.DEFAULT_SETTINGS,
    )


@app.route("/app/finance/save", methods=["POST"])
@login_required
def finance_save():
    f = request.form
    action = f.get("action", "")
    back = f.get("month") or local_now().strftime("%Y-%m")
    try:
        if action == "add_expense":
            kind = "fixed" if f.get("kind") == "fixed" else "variable"
            amount = _money(f.get("amount"))
            desc = f.get("desc", "").strip()
            category = f.get("category", "").strip() or "אחר"
            if amount is None or amount <= 0:
                raise ValueError("הקלידו סכום חיובי.")
            if kind == "variable":
                date = f.get("date", "")
                datetime.date.fromisoformat(date)
                start = end = ""
            else:
                date = ""
                start = f.get("start", "") or back
                end = f.get("end", "")
                if not re.fullmatch(r"\d{4}-\d{2}", start) or (end and not re.fullmatch(r"\d{4}-\d{2}", end)):
                    raise ValueError("חודש התחלה/סיום לא תקין.")
            _append_row(_expenses_rows_cache, EXPENSES_TAB, [
                uuid.uuid4().hex[:10], kind, date, start, end, desc, category, amount,
                "yes" if f.get("vat") else "no", f.get("note", "").strip()])
            flash("ההוצאה נוספה.")
        elif action == "delete_expense":
            rows = _read_tab_rows(_expenses_rows_cache, EXPENSES_TAB, EXPENSES_SHEET_DATA_RANGE, force=True)
            _rewrite_tab(_expenses_rows_cache, EXPENSES_TAB, EXPENSES_SHEET_DATA_RANGE,
                         [r for r in rows if r and r[0] != f.get("id")])
            flash("ההוצאה נמחקה.")
        elif action == "end_fixed":
            # הוצאה קבועה שהסתיימה: מסמנים חודש אחרון במקום למחוק (כדי לא לשנות חודשים קודמים)
            rows = _read_tab_rows(_expenses_rows_cache, EXPENSES_TAB, EXPENSES_SHEET_DATA_RANGE, force=True)
            end = f.get("end", "")
            if not re.fullmatch(r"\d{4}-\d{2}", end):
                raise ValueError("חודש סיום לא תקין.")
            new = []
            for r in rows:
                r = list(r) + [""] * (10 - len(r))
                if r[0] == f.get("id"):
                    r[4] = end
                new.append(r)
            _rewrite_tab(_expenses_rows_cache, EXPENSES_TAB, EXPENSES_SHEET_DATA_RANGE, new)
            flash("ההוצאה הקבועה עודכנה.")
        elif action == "add_other":
            amount = _money(f.get("amount"))
            date = f.get("date", "")
            datetime.date.fromisoformat(date)
            if amount is None or amount <= 0:
                raise ValueError("הקלידו סכום חיובי.")
            _append_row(_other_income_rows_cache, OTHER_INCOME_TAB, [
                uuid.uuid4().hex[:10], date, f.get("category", "אחר"), amount, f.get("note", "").strip()])
            flash("ההכנסה נוספה.")
        elif action == "delete_other":
            rows = _read_tab_rows(_other_income_rows_cache, OTHER_INCOME_TAB, OTHER_INCOME_SHEET_DATA_RANGE, force=True)
            _rewrite_tab(_other_income_rows_cache, OTHER_INCOME_TAB, OTHER_INCOME_SHEET_DATA_RANGE,
                         [r for r in rows if r and r[0] != f.get("id")])
            flash("ההכנסה נמחקה.")
        elif action == "settings":
            if f.get("reset"):
                rows = []
            else:
                rows = [[k, f.get(k, "").strip()] for k in fin.DEFAULT_SETTINGS if f.get(k, "").strip() != ""]
                if f.get("tax_brackets") and not fin.parse_brackets(f.get("tax_brackets")):
                    raise ValueError("מדרגות המס לא בפורמט הנכון. דוגמה: 84120:10,120720:14,0:50")
            _rewrite_tab(_tax_settings_rows_cache, TAX_SETTINGS_TAB, TAX_SETTINGS_SHEET_DATA_RANGE, rows)
            flash("הגדרות המס נשמרו." if rows else "הגדרות המס חזרו לברירת המחדל.")
        else:
            flash("פעולה לא מוכרת.")
    except ValueError as e:
        msg = str(e)
        flash(msg if any("֐" <= ch <= "׿" for ch in msg) else "הנתונים לא תקינים. בדקו תאריך וסכום.")
    anchor = f.get("anchor", "")
    return redirect(url_for("finance_page", month=back) + (f"#{anchor}" if anchor else ""))


# ---------------------------------------------------------------------------
# עלויות חומרים
# ---------------------------------------------------------------------------

# יחידות: הכל מומר לגרם / מ"ל (ליטר וק"ג = 1000)
MATERIAL_UNITS = {"גרם": 1, "מ\"ל": 1, "ק\"ג": 1000, "ליטר": 1000, "יחידה": 1}
# סוגי מלאי שנשמרים בעמודה Kind: שמפו, מוצרים למכירה, ושימוש המספרה (מתכלים)
INVENTORY_EXTRA_KINDS = ("shampoo", "sale", "salon")
# איזה חומר נמדד בכל שדה כמות בכרטסת: "amount" לפי סוג הטיפול, "oxidant_amount" = חמצן
AMOUNT_FIELD_MATERIAL = {"oxidant_amount": "חמצן", "shampoo_amount": "שמפו"}
MATERIAL_SUGGESTIONS = ["צבע", "חמצן", "החלקה", "פסים", "שטיפה", "שמפו"]


def load_materials():
    out = []
    for r in _read_tab_rows(_materials_rows_cache, MATERIALS_TAB, MATERIALS_SHEET_DATA_RANGE):
        r = list(r) + [""] * (7 - len(r))
        price, size = _num(r[3]), _num(r[4])
        if not r[0] or not r[1] or not price or not size:
            continue
        unit = r[5] if r[5] in MATERIAL_UNITS else "גרם"
        base = size * MATERIAL_UNITS[unit]
        out.append({"id": r[0], "material": r[1].strip(), "company": r[2].strip(), "type": r[6].strip(),
                    "price": price, "size": size, "unit": unit, "per_unit": price / base})
    return sorted(out, key=lambda m: (m["material"], m["company"], m["type"]))


_QTY_UNITS = {"g": 1, "gr": 1, "גרם": 1, "ג": 1, "ml": 1, "מל": 1, "מ\"ל": 1, "kg": 1000, "ק\"ג": 1000,
              "קג": 1000, "l": 1000, "lt": 1000, "ליטר": 1000, "ל": 1000}


def parse_qty(text):
    """'40g' / '40 גרם' / '0.5 ליטר' / '40' -> גרם או מ"ל (כמו בכרטסת)."""
    m = re.search(r"(\d+(?:\.\d+)?)\s*([^\d\s.]*)", str(text or "").strip().lower().replace(",", "."))
    if not m:
        return 0.0
    return float(m.group(1)) * _QTY_UNITS.get(re.sub(r"[.'׳]", "", m.group(2)), 1)


def _loose_match(a, b):
    a, b = (a or "").strip(), (b or "").strip()
    return bool(a and b and (a in b or b in a))


def type_matches(item_type, ctype):
    """סוג החומר: "רגיל" מתאים לכל מה שאינו ללא אמוניה; "ללא אמוניה" רק לטיפול
    או סוג שמזכיר אמוניה; סוג אחר - התאמה חלקית; בלי סוג - מתאים להכל.
    ctype = מה שנכתב ב"סוג" בכרטסת + שם הטיפול (למשל "צבע ללא אמוניה")."""
    it = (item_type or "").strip()
    if not it:
        return True
    ct = ctype or ""
    if "אמוניה" in it:
        return "אמוניה" in ct
    if it == "רגיל":
        return "אמוניה" not in ct
    return _loose_match(it, ct)


def find_material(materials, name, company, mtype=""):
    """עדיפות: חברה+סוג, חברה, סוג, כללי (בלי חברה ובלי סוג)."""
    rows = [x for x in materials if x["material"] == name]
    if not rows:
        return None
    def score(x):
        if x["company"] and not _loose_match(x["company"], company):
            return -1
        if x["type"] and not type_matches(x["type"], mtype):
            return -1
        return (2 if x["company"] else 0) + (1 if x["type"] else 0)
    best = max(rows, key=score)
    return best if score(best) >= 0 else None


def materials_cost_by_month(year):
    """חודש -> {"cost", "visits"}: עלות החומרים לפי הכמויות שנרשמו בכרטסות."""
    materials = load_materials()
    inv_prices = inventory_prices()
    out = {f"{year}-{m:02d}": {"cost": 0.0, "visits": 0} for m in range(1, 13)}
    if not materials and not inv_prices:
        return out
    for (client, date), entry in load_client_notes().items():
        ym = date[:7]
        if ym not in out:
            continue
        cost, used = 0.0, False
        for d in entry.get("details") or []:
            base = row_material(entry.get("treatment_type", ""), d)
            for field, mat in (("amount", base), ("oxidant_amount", "חמצן"), ("shampoo_amount", "שמפו")):
                q = parse_qty(d.get(field, ""))
                code = {"amount": d.get("number"), "oxidant_amount": d.get("oxidant_type")}.get(field, "")
                mt = f'{d.get("type_detail", "")} {entry.get("treatment_type", "")}' if field == "amount" else ""
                pu = (price_per_unit(materials, inv_prices, mat, d.get("company", ""), code or "", mt)
                      if q and mat else None)
                m = {"per_unit": pu} if pu is not None else None
                if m:
                    cost += q * m["per_unit"]
                    used = True
        if used:
            out[ym]["cost"] += cost
            out[ym]["visits"] += 1
    return out


@app.route("/app/materials", methods=["GET", "POST"])
@login_required
def materials_page():
    if request.method == "POST":
        f = request.form
        rows = _read_tab_rows(_materials_rows_cache, MATERIALS_TAB, MATERIALS_SHEET_DATA_RANGE, force=True)
        if f.get("action") == "delete":
            _rewrite_tab(_materials_rows_cache, MATERIALS_TAB, MATERIALS_SHEET_DATA_RANGE,
                         [r for r in rows if r and r[0] != f.get("id")])
            flash("החומר נמחק.")
        else:
            material = normalize_treatment_name(f.get("material", ""))
            company = normalize_treatment_name(f.get("company", ""))
            mtype = normalize_treatment_name(f.get("type", ""))
            price, size = _money(f.get("price")), _money(f.get("size"))
            unit = f.get("unit") if f.get("unit") in MATERIAL_UNITS else "גרם"
            # אם בגודל האריזה נכתבה יחידה (למשל "4 ליטר"), היא קובעת
            size_text = f.get("size", "")
            for word, u in (("ליטר", "ליטר"), ("ק\"ג", "ק\"ג"), ("קג", "ק\"ג"), ("מ\"ל", "מ\"ל"), ("מל", "מ\"ל"), ("גרם", "גרם")):
                if word in size_text:
                    unit = u
                    break
            if not material or not price or not size or price <= 0 or size <= 0:
                flash("צריך שם חומר, מחיר וגודל אריזה (מספרים חיוביים).")
            else:
                # אותו חומר + חברה + סוג = עדכון המחיר הקיים
                same = lambda r: (len(r) > 2 and r[1].strip() == material and r[2].strip() == company
                                  and (r[6].strip() if len(r) > 6 else "") == mtype)
                rows = [list(r) for r in rows if not same(r)]
                rows.append([uuid.uuid4().hex[:10], material, company, price, size, unit, mtype])
                _rewrite_tab(_materials_rows_cache, MATERIALS_TAB, MATERIALS_SHEET_DATA_RANGE, rows)
                flash("העלות נשמרה.")
        return redirect(url_for("materials_page"))
    return render_template("materials.html", materials=load_materials(), units=list(MATERIAL_UNITS),
                           suggestions=MATERIAL_SUGGESTIONS)


# ---------------------------------------------------------------------------
# מלאי חומרים
# ---------------------------------------------------------------------------

def norm_code(v):
    """'6/00', '6.00', '6-00', ' 6 / 00 ' -> '600' (להשוואת מספרי צבע)."""
    return re.sub(r"[\s/.\-_,]", "", str(v or "")).lower()


def inventory_prices():
    """מחירים ליחידה (גרם / מ"ל) מהמלאי, לפריטים שהוזן להם מחיר לאריזה."""
    return [{"material": it["material"], "company": it["company"], "number": it["number"], "type": it["type"],
             "per_unit": it["pack_price"] / it["base"]}
            for it in load_inventory() if it["pack_price"] and it["base"]]


def price_per_unit(materials, inv_prices, material, company, number, mtype=""):
    """עלות לגרם/מ"ל: קודם מחיר מהמלאי (חברה + מספר צבע), אחר כך עלויות חומרים
    (חברה + סוג), ולבסוף מחיר כללי של החומר באותה חברה או בכלל."""
    for p in inv_prices:
        if p["material"] == material and (not p["company"] or _loose_match(p["company"], company)) \
                and p["number"] and norm_code(p["number"]) == norm_code(number) and type_matches(p.get("type"), mtype):
            return p["per_unit"]
    m = find_material(materials, material, company, mtype)
    if m:
        return m["per_unit"]
    same = [x for x in materials if x["material"] == material and (not x["company"] or _loose_match(x["company"], company))]
    same = [x for x in same if type_matches(x["type"], mtype)] or same
    if same:
        return min(same, key=lambda x: (0 if x["company"] else 1, 0 if not x["type"] else 1))["per_unit"]
    for p in inv_prices:  # מחיר של חומר זהה באותה חברה, בלי התאמת מספר
        if p["material"] == material and (not p["company"] or _loose_match(p["company"], company)):
            return p["per_unit"]
    if material == "חמצן":  # חמצן דומה בין חברות: עדיף מחיר כלשהו מאשר 0
        for x in materials:
            if x["material"] == material:
                return x["per_unit"]
        for p in inv_prices:
            if p["material"] == material:
                return p["per_unit"]
    return None


def color_sort_key(number):
    """מיון מספרי צבע: קודם צבעי הבסיס (1, 2, ... 10, וגם 6/0, 6/00), אחר כך
    השאר לפי המספר שלפני הלוכסן ואז לפי הגוון: 5/1, 5/11, 6/54, 7/1...
    מספר בלי ספרות (למשל "ברזילאית") - בסוף, לפי א-ב."""
    text = str(number or "").strip()
    m = re.match(r"\D*?(\d+)\s*(?:[/.,\-]\s*(\d+))?", text)
    if not m:
        return (2, 0, "", text)
    level = int(m.group(1))
    tone = m.group(2) or ""
    is_base = tone == "" or set(tone) == {"0"}
    return (0 if is_base else 1, level, tone, text)


def norm_barcode(v):
    """ברקוד: רק ספרות ואותיות, בלי רווחים (כמו שהסורק מחזיר)."""
    return re.sub(r"[^0-9A-Za-z]", "", str(v or ""))


def lookup_barcode(code):
    """ניחוש שם מוצר לפי ברקוד ממאגר פתוח (Open Beauty Facts). אם אין - None."""
    if not re.fullmatch(r"\d{8,14}", code or ""):
        return None
    try:
        req = urllib.request.Request(f"https://world.openbeautyfacts.org/api/v2/product/{code}.json",
                                     headers={"User-Agent": "salon-inventory/1.0"})
        with urllib.request.urlopen(req, timeout=4) as r:
            data = json.loads(r.read().decode("utf-8"))
        p = data.get("product") or {}
        name = (p.get("product_name_he") or p.get("product_name") or "").strip()
        if not name:
            return None
        size = re.match(r"\s*([\d.,]+)\s*(ml|מ\"ל|g|גרם|l|ליטר)?", p.get("quantity") or "", re.I)
        unit = {"ml": 'מ"ל', 'מ"ל': 'מ"ל', "g": "גרם", "גרם": "גרם", "l": "ליטר", "ליטר": "ליטר"}.get(
            (size.group(2) or "").lower(), 'מ"ל') if size else 'מ"ל'
        return {"name": name, "brand": (p.get("brands") or "").split(",")[0].strip(),
                "size": size.group(1).replace(",", ".") if size else "", "unit": unit}
    except Exception:
        return None


def inv_key(material, company, number, itype, kind=""):
    """זהות של פריט במלאי, סלחנית: בלי רווחים/אותיות גדולות בחברה, מספר צבע
    בלי / . -, ו"רגיל" = בלי סוג. אותו מפתח = אותו פריט (שורה אחת)."""
    t = re.sub(r"\s+", " ", (itype or "").strip()).lower()
    if t in ("", "רגיל"):
        t = ""
    elif "אמוניה" in t:
        t = "ללא אמוניה"
    # מוצר למכירה ואותו מוצר לשימוש המספרה הם שני פריטים נפרדים
    kind = "salon" if kind == "shampoo" else kind if kind in ("sale", "salon") else ""
    return ((material or "").strip(), re.sub(r"\s+", "", company or "").lower(), norm_code(number), t, kind)


def merge_duplicate_rows(rows, status):
    """מאחד שורות כפולות (אותו מפתח) לשורה אחת: הכמויות שנשארו מתחברות,
    לפי גודל האריזה של השורה הראשונה. מחזיר (rows, מזהי שורות שאוחדו)."""
    groups = {}
    for r in rows:
        groups.setdefault(inv_key(r[1], r[2], r[3], r[11], r[12]), []).append(r)
    out, merged = [], []
    for r in rows:
        g = groups[inv_key(r[1], r[2], r[3], r[11], r[12])]
        if len(g) == 1:
            out.append(r)
            continue
        if r is not g[0]:
            continue  # השורות הנוספות נבלעות בראשונה
        first = g[0]
        unit = first[6] if first[6] in MATERIAL_UNITS else "גרם"
        base = (_num(first[5]) or 1) * MATERIAL_UNITS[unit]
        amount = 0.0
        for x in g:
            st = status.get(x[0])
            if st:
                amount += max(st["left_amount"], 0)
            else:
                xu = x[6] if x[6] in MATERIAL_UNITS else "גרם"
                amount += (_num(x[4]) or 0) * (_num(x[5]) or 0) * MATERIAL_UNITS[xu]
            if not first[8] and x[8]:
                first[8] = x[8]   # מינימום
            if not first[10] and x[10]:
                first[10] = x[10]  # מחיר לאריזה
        first[4] = round(amount / base, 3)
        first[7] = local_now().strftime("%Y-%m-%d")
        out.append(first)
        merged.append(first[0])
    return out, merged


def load_inventory():
    out = []
    for r in _read_tab_rows(_inventory_rows_cache, INVENTORY_TAB, INVENTORY_SHEET_DATA_RANGE):
        r = list(r) + [""] * (15 - len(r))
        units, size = _num(r[4]), _num(r[5])
        if not r[0] or not r[1] or units is None or not size:
            continue
        unit = r[6] if r[6] in MATERIAL_UNITS else "גרם"
        out.append({"id": r[0], "material": r[1].strip(), "company": r[2].strip(), "number": r[3].strip(),
                    "units": units, "size": size, "unit": unit, "base": size * MATERIAL_UNITS[unit],
                    "counted_at": r[7] or "0000-00-00", "min": _num(r[8]),
                    # כמה כבר נוצל (בכל הזמנים) ברגע הספירה - השימוש מאז = מה שנוצל מעבר לזה
                    "used_at_count": _num(r[9]),
                    # מחיר לאריזה (רשות) - לשווי המלאי ולעלות החומרים בכרטסת
                    "pack_price": _num(r[10]),
                    "type": (r[11] or "").strip(),
                    "kind": (r[12] or "").strip(),
                    "barcode": norm_barcode(r[13]),
                    # מחיר מכירה ללקוח (למוצרים למכירה)
                    "sale_price": _num(r[14])})
    return out


def _inventory_match(item, material, company, code, ctype=""):
    if item["material"] != material:
        return False
    if item.get("kind") == "sale":  # מוצר למכירה לא יורד משימוש בכרטסת
        return False
    # פריט בלי סוג = רגיל (לא תופס שימוש בצבע ללא אמוניה)
    if not type_matches(item.get("type") or "רגיל", ctype):
        return False
    if item["company"] and not _loose_match(item["company"], company):
        return False
    if item["number"] and norm_code(item["number"]) != norm_code(code):
        return False
    return True


def inventory_status():
    """כל פריט במלאי עם השימוש מאז הספירה (לפי הכרטסות) ומה שנשאר."""
    items = load_inventory()
    for it in items:
        it["used_all"] = 0.0
        it["uses"] = []
    if not items:
        return items
    # הפריט הכי מדויק מקבל את השימוש: עם חברה ומספר לפני כללי
    specificity = lambda it: (4 if it["number"] else 0) + (2 if it["type"] else 0) + (1 if it["company"] else 0)
    ordered = sorted(items, key=specificity, reverse=True)
    for (client, date), entry in load_client_notes().items():
        for d in entry.get("details") or []:
            base = row_material(entry.get("treatment_type", ""), d)
            # כמות החומר: מספר צבע (או סוג, כשאין מספר); כמות חמצן: סוג החמצן
            uses = []
            ctype = f'{d.get("type_detail", "")} {entry.get("treatment_type", "")}'
            if base:
                uses.append((base, d.get("company", ""), d.get("number") or d.get("type_detail", ""), d.get("amount", ""), ctype))
            uses.append(("חמצן", d.get("company", ""), d.get("oxidant_type", ""), d.get("oxidant_amount", ""), ""))
            uses.append(("שמפו", d.get("company", ""), "", d.get("shampoo_amount", ""), ""))
            for material, company, code, qty_text, ctype in uses:
                q = parse_qty(qty_text)
                if not q:
                    continue
                for it in ordered:
                    if _inventory_match(it, material, company, code, ctype):
                        it["used_all"] += q
                        if date >= it["counted_at"]:
                            it["uses"].append({"date": date, "client": client, "qty": q})
                        break
    for it in items:
        if it["used_at_count"] is not None:
            it["used"] = max(it["used_all"] - it["used_at_count"], 0.0)
        else:  # פריט ישן בלי נקודת ייחוס: לפי תאריך הספירה
            it["used"] = sum(u["qty"] for u in it["uses"])
        it["left"] = it["units"] - it["used"] / it["base"]
        it["left_amount"] = it["units"] * it["base"] - it["used"]
        it["low"] = it["min"] is not None and it["left"] <= it["min"]
        it["uses"].sort(key=lambda u: u["date"], reverse=True)
    return sorted(items, key=lambda it: (it["material"], it["company"], it["type"], color_sort_key(it["number"])))


@app.route("/app/inventory", methods=["GET", "POST"])
@login_required
def inventory_page():
    if request.method == "POST":
        f = request.form
        action = f.get("action")
        rows = [list(r) + [""] * (15 - len(r)) for r in
                _read_tab_rows(_inventory_rows_cache, INVENTORY_TAB, INVENTORY_SHEET_DATA_RANGE, force=True) if r]
        touched = None
        also_touched = []
        go_tab = f.get("tab", "")
        today = local_now().strftime("%Y-%m-%d")
        status = {it["id"]: it for it in inventory_status()}
        # שורות כפולות (אותו חומר, חברה, מספר וסוג) מתאחדות לשורה אחת
        rows, merged_ids = merge_duplicate_rows(rows, status)
        if f.get("action") == "merge":
            flash(f"אוחדו {len(merged_ids)} פריטים כפולים." if merged_ids else "אין פריטים כפולים.")
        if action == "delete":
            rows = [r for r in rows if r[0] != f.get("id")]
            flash("הפריט נמחק מהמלאי.")
        elif action == "merge":
            pass  # האיחוד כבר נעשה למעלה
        elif action == "price":
            price = _money(f.get("pack_price"))
            sale_price = _money(f.get("sale_price"))
            for r in rows:
                if r[0] == f.get("id"):
                    r[10] = "" if price is None else price
                    if "sale_price" in f:
                        r[14] = "" if sale_price is None else sale_price
            flash("המחיר עודכן.")
        elif action == "barcode":
            # שיוך ברקוד לפריט (ברקוד אחד שייך לפריט אחד בלבד)
            code = norm_barcode(f.get("barcode"))
            for r in rows:
                if r[0] == f.get("id"):
                    r[13] = code
                elif code and norm_barcode(r[13]) == code:
                    r[13] = ""
            flash("הברקוד נשמר לפריט." if code else "הברקוד הוסר מהפריט.")
        elif action == "take":
            # הורדה ידנית: נמכר, או נלקח לשימוש המספרה
            n = _money(f.get("units"))
            if n is None or n <= 0:
                flash("הקלידו כמה יחידות להוריד.")
                return redirect(url_for("inventory_page", company=f.get("tab", ""), kind=f.get("kind", "")))
            touched = f.get("id")
            src = next((r for r in rows if r[0] == touched), None)
            if src:
                left = status.get(src[0], {}).get("left", _num(src[4]) or 0)
                src[4], src[7] = round(max(left - n, 0), 3), today
                if src[12] == "sale" and f.get("reason") == "salon":
                    # מוצר שעבר מהמדף לשימוש המספרה: עובר לאותו מוצר בקבוצת "שימוש המספרה"
                    twin_key = inv_key(src[1], src[2], src[3], src[11], "salon")
                    twin = next((r for r in rows if r is not src and inv_key(r[1], r[2], r[3], r[11], r[12]) == twin_key), None)
                    if twin:
                        t_left = status.get(twin[0], {}).get("left", _num(twin[4]) or 0)
                        twin[4], twin[7] = round(max(t_left, 0) + n, 3), today
                    else:
                        twin = [uuid.uuid4().hex[:10], src[1], src[2], src[3], n, src[5], src[6], today,
                                "", "", src[10], src[11], "salon", ""]
                        rows.append(twin)
                    also_touched.append(twin[0])
                    flash(f"{n:g} עברו לשימוש המספרה.")
                elif src[12] == "sale":
                    sp = _num(src[14])
                    flash(f"נרשם: נמכרו {n:g}" + (f" · {n * sp:,.0f}₪ (לרשום בסגירת יום)" if sp else "") + ".")
                else:
                    flash(f"ירדו {n:g}.")
        elif action in ("count", "add_units"):
            n = _money(f.get("units"))
            extra = _money(f.get("extra"))
            if n is None and extra is not None and action == "count":
                n = 0.0  # רק שארית בגרמים, בלי אריזות שלמות
            if n is None or n < 0 or (extra is not None and extra < 0):
                flash("הקלידו מספר אריזות.")
                return redirect(url_for("inventory_page", company=f.get("tab", ""), kind=f.get("kind", "")))
            touched = f.get("id")
            for r in rows:
                if r[0] == f.get("id"):
                    if action == "count":
                        # ספירה חדשה: זה מה שיש עכשיו, והשימוש נספר מהיום והלאה
                        # שארית בגרמים / מ"ל מומרת לחלק של אריזה
                        base = (_num(r[5]) or 0) * MATERIAL_UNITS.get(r[6] if r[6] in MATERIAL_UNITS else "גרם", 1)
                        if extra and base:
                            n += extra / base
                        r[4], r[7] = round(n, 3), today
                    else:
                        # קנייה: מוסיפים אריזות למה שנשאר, ומתחילים לספור מהיום
                        left = status.get(r[0], {}).get("left", _num(r[4]) or 0)
                        r[4], r[7] = round(max(left, 0) + n, 3), today
            flash("המלאי עודכן.")
        else:
            material = normalize_treatment_name(f.get("material", ""))
            company = normalize_treatment_name(f.get("company", ""))
            number = normalize_treatment_name(f.get("number", ""))
            itype = normalize_treatment_name(f.get("type", ""))
            # מלאי מוצרים: בוחרים אם המוצר למכירה או לשימוש המספרה
            new_kind = (f.get("purpose") if f.get("purpose") in ("sale", "salon") else "salon") \
                if f.get("kind") == "products" else ""
            go_tab = company or "ללא חברה"  # אחרי הוספה עוברים ללשונית של החברה
            units, size = _money(f.get("units")), _money(f.get("size"))
            by_units = new_kind in ("sale", "salon") and not size  # בלי גודל: סופרים יחידות
            if by_units:
                size = 1.0
            extra = _money(f.get("extra"))
            unit = f.get("unit") if f.get("unit") in MATERIAL_UNITS else "גרם"
            for word, u in (("ליטר", "ליטר"), ("ק\"ג", "ק\"ג"), ("קג", "ק\"ג"), ("מ\"ל", "מ\"ל"), ("מל", "מ\"ל"), ("גרם", "גרם")):
                if word in f.get("size", ""):
                    unit = u
                    break
            if by_units:
                unit = "יחידה"
            min_units = _money(f.get("min"))
            pack_price = _money(f.get("pack_price"))
            sale_price = _money(f.get("sale_price")) if new_kind == "sale" else None
            if extra and size:
                if units is None:
                    units = 0.0
                units = round(units + extra / (size * MATERIAL_UNITS[unit]), 3)
            if not material or units is None or not size or units < 0 or size <= 0:
                flash("צריך חומר, כמות אריזות וגודל אריזה.")
                return redirect(url_for("inventory_page", company=f.get("tab", ""), kind=f.get("kind", "")))
            barcode = norm_barcode(f.get("barcode"))
            key = inv_key(material, company, number, itype, new_kind)
            same = lambda r: inv_key(r[1], r[2], r[3], r[11], r[12]) == key
            existing = next((r for r in rows if same(r)), None)
            if existing:
                # המספר כבר במלאי: מוסיפים את הכמות למה שנשאר, באותה שורה
                cur = status.get(existing[0])
                ex_unit = existing[6] if existing[6] in MATERIAL_UNITS else "גרם"
                ex_base = (_num(existing[5]) or size) * MATERIAL_UNITS[ex_unit]
                left = max(cur["left"], 0) if cur else (_num(existing[4]) or 0)
                added_amount = units * size * MATERIAL_UNITS[unit]  # בגרם / מ"ל
                existing[4] = round(left + added_amount / ex_base, 3)
                existing[7] = today
                if pack_price is not None:
                    existing[10] = pack_price
                if sale_price is not None:
                    existing[14] = sale_price
                if min_units is not None:
                    existing[8] = min_units
                touched = existing[0]
                if barcode:
                    existing[13] = barcode
                flash(f"המספר {number or material} כבר במלאי - הכמות נוספה לקיים.")
            else:
                touched = uuid.uuid4().hex[:10]
                rows.append([touched, material, company, number, units, size, unit, today,
                             "" if min_units is None else min_units, "",
                             "" if pack_price is None else pack_price, itype, new_kind, barcode,
                             "" if sale_price is None else sale_price])
                flash("הפריט נשמר במלאי.")
        _rewrite_tab(_inventory_rows_cache, INVENTORY_TAB, INVENTORY_SHEET_DATA_RANGE, rows)
        reset = set(merged_ids) | ({touched} if touched else set()) | set(also_touched)
        if reset:
            # נקודת ייחוס: כל מה שנוצל עד עכשיו כבר "בפנים" בכמות שנשמרה
            used = {it["id"]: it["used_all"] for it in inventory_status()}
            for r in rows:
                if r[0] in reset:
                    r[9] = round(used.get(r[0], 0.0), 3)
            _rewrite_tab(_inventory_rows_cache, INVENTORY_TAB, INVENTORY_SHEET_DATA_RANGE, rows)
        if action == "barcode" and f.get("open"):
            return redirect(url_for("inventory_page", scan=norm_barcode(f.get("barcode"))))
        return redirect(url_for("inventory_page", q=f.get("q", ""), company=go_tab, kind=f.get("kind", ""),
                                open=touched if action == "take" else None))
    # שני דפים נפרדים: "ללא אמוניה" (פריטים עם סוג שמזכיר אמוניה) וכל השאר.
    # פריטים בלי סוג נשארים בדף הרגיל - אין צורך לשנות אותם.
    kind = request.args.get("kind") if request.args.get("kind") in ("noammonia", "rinse", "straight", "products") else ""
    every = inventory_status()
    keys = {}
    for it in every:
        k = inv_key(it["material"], it["company"], it["number"], it["type"], it["kind"])
        keys[k] = keys.get(k, 0) + 1
    dup_count = sum(n - 1 for n in keys.values() if n > 1)
    is_na = lambda it: "אמוניה" in (it.get("type") or "")
    is_rinse = lambda it: it["material"] == "שטיפה" or "שטיפה" in (it.get("type") or "")
    is_straight = lambda it: it["material"] == "החלקה"
    kind_of = lambda it: ("products" if it["kind"] in INVENTORY_EXTRA_KINDS or it["material"] == "שמפו"
                          else "straight" if is_straight(it) else "rinse" if is_rinse(it)
                          else "noammonia" if is_na(it) else "")
    # סריקת ברקוד: פריט מוכר נפתח מיד; ברקוד חדש - טופס הוספה עם הברקוד, או שיוך לפריט קיים
    scan = norm_barcode(request.args.get("scan"))
    scan_new = None
    if scan:
        hit = next((it for it in every if it["barcode"] == scan), None)
        if request.args.get("from") != "remote":
            # סריקה בטלפון מופיעה מיד גם במחשב (שבודק את /api/inventory/last-scan)
            record_scan(scan, request.cookies.get("dev", ""), hit)
        if hit:
            return redirect(url_for("inventory_page", kind=kind_of(hit) or None,
                                    company=None if kind_of(hit) == "products" else (hit["company"] or "ללא חברה"),
                                    open=hit["id"], scanned=1))
        if kind != "products":
            # ברקוד חדש הוא כמעט תמיד מוצר: פותחים את הטופס בלשונית מלאי המוצרים
            return redirect(url_for("inventory_page", kind="products", scan=scan))
        guess = lookup_barcode(scan)
        scan_new = {"code": scan, "guess": guess,
                    "choices": sorted(({"id": it["id"], "label": " ".join(x for x in (it["material"], it["type"], it["number"], "· " + it["company"] if it["company"] else "") if x)}
                                     for it in every), key=lambda x: x["label"])}
    all_items = [it for it in every if kind_of(it) == kind]
    # לשונית לכל חברה: מציגים רק את הפריטים של החברה שנבחרה
    tabs = {}
    for it in all_items:
        name = it["company"] or "ללא חברה"
        t = tabs.setdefault(name, {"name": name, "count": 0, "low": 0})
        t["count"] += 1
        t["low"] += 1 if it["low"] else 0
    tabs = sorted(tabs.values(), key=lambda t: (t["name"] == "ללא חברה", t["name"]))
    # בלי לשונית "הכל": תמיד מוצגת חברה אחת (ברירת מחדל - הראשונה)
    company = request.args.get("company", "")
    if company not in {t["name"] for t in tabs}:
        company = tabs[0]["name"] if tabs else ""
    items = [it for it in all_items if not company or (it["company"] or "ללא חברה") == company]
    # מלאי מוצרים: בלי לשוניות חברה - שתי קבוצות, למכירה ולשימוש המספרה
    is_sale = lambda it: it["kind"] == "sale"
    if kind == "products":
        # בתוך כל קבוצה: לפי חברה (בלי חברה - בסוף)
        tabs, company, items = [], "", sorted(all_items, key=lambda it: (not it["company"], it["company"].lower(), it["material"], it["type"]))
        for it in items:  # שווי המלאי שנשאר: לפי מחיר קנייה, ולפי מחיר מכירה
            left = max(it["left"], 0)
            it["stock_cost"] = left * it["pack_price"] if it["pack_price"] else 0.0
            it["stock_sale"] = left * it["sale_price"] if it["sale_price"] and it["kind"] == "sale" else 0.0
            it["left_pos"] = left
        groups = [{"title": "🛍️ מוצרים למכירה", "items": [it for it in items if is_sale(it)]},
                  {"title": "🧺 מוצרים לשימוש המספרה", "items": [it for it in items if not is_sale(it)]}]
    else:
        groups = [{"title": "", "items": items}]
    scan_hit = next((it for it in items if it["id"] == request.args.get("open")), None) \
        if request.args.get("scanned") else None
    return render_template("inventory.html", items=items, units=list(MATERIAL_UNITS),
                           suggestions=MATERIAL_SUGGESTIONS, q=request.args.get("q", ""),
                           tabs=tabs, company=company, total=len(all_items), kind=kind, dup_count=dup_count,
                           na_count=sum(1 for it in every if kind_of(it) == "noammonia"),
                           rinse_count=sum(1 for it in every if kind_of(it) == "rinse"),
                           straight_count=sum(1 for it in every if kind_of(it) == "straight"),
                           products_count=sum(1 for it in every if kind_of(it) == "products"),
                           groups=groups, scan_hit=scan_hit,
                           reg_count=sum(1 for it in every if kind_of(it) == ""),
                           low_count=sum(1 for it in items if it["low"]),
                           scan_new=scan_new, open_id=request.args.get("open", ""), scan_seq=_last_scan["seq"])


# הסריקה האחרונה (בזיכרון השרת): מכשיר אחד סורק, מכשיר אחר פותח אותה וממשיך למלא
_last_scan = {"seq": 0, "rev": 0, "code": "", "dev": "", "url": "", "label": "", "name": "", "company": "", "at": ""}


def record_scan(code, dev, hit=None):
    if hit:
        url = url_for("inventory_page", kind="products" if hit["kind"] in INVENTORY_EXTRA_KINDS or hit["material"] == "שמפו" else None,
                      company=None if hit["kind"] in INVENTORY_EXTRA_KINDS else (hit["company"] or "ללא חברה"),
                      open=hit["id"], scanned=1)
        label = " ".join(x for x in (hit["material"], hit["type"], hit["company"]) if x)
    else:
        url = url_for("inventory_page", kind="products", scan=code)
        label = "מוצר חדש"
    _last_scan.update(seq=_last_scan["seq"] + 1, rev=0, code=code, dev=dev[:40], url=url, label=label,
                      name="", company="", at=local_now().strftime("%H:%M"))


@app.route("/api/inventory/last-scan")
@login_required
def api_last_scan():
    return jsonify(_last_scan)


@app.route("/api/inventory/scan-draft", methods=["POST"])
@login_required
def api_scan_draft():
    """מה שמקלידים (או קוראים מהתווית) בטלפון לברקוד החדש - עובר למחשב."""
    d = request.get_json(silent=True) or {}
    if norm_barcode(d.get("code")) == _last_scan["code"] and _last_scan["code"]:
        _last_scan.update(name=str(d.get("name", ""))[:100], company=str(d.get("company", ""))[:60],
                          rev=_last_scan["rev"] + 1, draft_dev=str(d.get("dev", ""))[:40])
    return jsonify(ok=True)


@app.route("/app/inventory/summary")
@login_required
def inventory_summary_page():
    """ריכוז המלאי לפי חברה, ובתוך כל חברה לפי סוג החומר."""
    items = inventory_status()
    materials = load_materials()
    month = local_now().strftime("%Y-%m")
    # שווי המלאי ושימוש החודש לפי המחירים במסך "עלויות חומרים"
    for it in items:
        if it["pack_price"]:
            it["per_unit"] = it["pack_price"] / it["base"]
        else:
            it["per_unit"] = price_per_unit(materials, [], it["material"], it["company"], it["number"], it["type"] or "רגיל")
        price = it["per_unit"] is not None
        it["value"] = max(it["left_amount"], 0) * it["per_unit"] if price else None
        it["month_used"] = sum(u["qty"] for u in it["uses"] if u["date"].startswith(month))
        it["month_cost"] = it["month_used"] * it["per_unit"] if price else None
    companies = {}
    for it in items:
        comp = companies.setdefault(it["company"] or "ללא חברה", {})
        g = comp.setdefault((it["material"] + " " + it["type"]).strip(), {"entries": [], "packs": 0.0, "amount": 0.0, "low": 0, "value": 0.0,
                                             "small": "גרם" if it["unit"] in ("גרם", "ק\"ג") else "מ\"ל"})
        g["entries"].append(it)
        g["packs"] += max(it["left"], 0)
        g["amount"] += max(it["left_amount"], 0)
        g["low"] += 1 if it["low"] else 0
        g["value"] += it["value"] or 0
    groups = []
    for name in sorted(companies, key=lambda n: (n == "ללא חברה", n)):
        mats = [{"material": m, **g} for m, g in sorted(companies[name].items())]
        for m in mats:
            m["entries"].sort(key=lambda it: color_sort_key(it["number"]))
        groups.append({"company": name, "materials": mats,
                       "packs": sum(m["packs"] for m in mats), "low": sum(m["low"] for m in mats),
                       "count": sum(len(m["entries"]) for m in mats), "value": sum(m["value"] for m in mats)})
    by_material = {}
    for it in items:
        key = (it["material"] + " " + it["type"]).strip()
        b = by_material.setdefault(key, {"material": key, "count": 0, "packs": 0.0,
                                                    "amount": 0.0, "value": 0.0, "month_used": 0.0,
                                                    "small": "גרם" if it["unit"] in ("גרם", "ק\"ג") else "מ\"ל"})
        b["count"] += 1
        b["packs"] += max(it["left"], 0)
        b["amount"] += max(it["left_amount"], 0)
        b["value"] += it["value"] or 0
        b["month_used"] += it["month_used"]
    summary = {
        "item_count": len(items),
        "packs": sum(max(it["left"], 0) for it in items),
        "value": sum(it["value"] or 0 for it in items),
        "unpriced": sum(1 for it in items if it["value"] is None),
        "month_cost": sum(it["month_cost"] or 0 for it in items),
        "month_uses": sum(1 for it in items for u in it["uses"] if u["date"].startswith(month)),
        "by_material": sorted(by_material.values(), key=lambda b: b["material"]),
        "to_order": sorted([it for it in items if it["low"]],
                           key=lambda it: (it["company"], it["material"], color_sort_key(it["number"]))),
        "top_used": sorted([it for it in items if it["month_used"]], key=lambda it: -it["month_used"])[:8],
        "month_label": f"{HEB_MONTHS[int(month[5:]) - 1]}",
    }
    return render_template("inventory_summary.html", groups=groups, summary=summary,
                           total_items=len(items), total_low=sum(1 for it in items if it["low"]))


@app.route("/poster")
@login_required
def poster():
    link = checkin_wa_link()
    svg = ""
    if link:
        import qrcode
        import qrcode.image.svg
        img = qrcode.make(link, image_factory=qrcode.image.svg.SvgPathImage, box_size=20, border=2)
        buf = io.BytesIO()
        img.save(buf)
        svg = buf.getvalue().decode("utf-8")
        svg = svg[svg.find("<svg"):]
    return render_template("poster.html", svg=svg, link=link, message=CHECKIN_MESSAGE)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
