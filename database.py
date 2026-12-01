import os
import re
import unicodedata
import sqlite3
from datetime import date, datetime
from zoneinfo import ZoneInfo

# Status-konstanter
STATUS_REQUESTED = "REQUESTED"
STATUS_APPROVED = "APPROVED"
STATUS_RELEASE_REQUESTED = "RELEASE_REQUESTED"
STATUS_CANCELLED_BY_ADMIN = "CANCELLED_BY_ADMIN"

def _resolve_db_path() -> str:
    """Find DB-path på en måde der fungerer både lokalt og i produktion.

    Prioritet:
      1) DB_PATH env var (bruges i deployment, fx /data/database.sqlite3)
      2) ./data/database.sqlite3 (din oprindelige struktur)
      3) ./database.sqlite3 (fallback, hvis db ligger ved siden af filerne)
    """

    env = os.environ.get("DB_PATH", "").strip()
    if env:
        # Tillad både absolute og relative paths
        if os.path.isabs(env):
            return env
        return os.path.abspath(os.path.join(os.path.dirname(__file__), env))

    base = os.path.dirname(__file__)
    candidates = [
        os.path.join(base, "data", "database.sqlite3"),
        os.path.join(base, "database.sqlite3"),
    ]
    for c in candidates:
        if os.path.exists(c):
            return c

    # Default til den “rigtige” mappe, selv hvis filen ikke findes endnu
    return candidates[0]


# Sti til databasen
DB_PATH = _resolve_db_path()

# Sørg for at folderen findes (fx /data på en mounted volume)
_db_dir = os.path.dirname(DB_PATH)
if _db_dir:
    os.makedirs(_db_dir, exist_ok=True)



def get_connection():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

print("DB PATH:", os.path.abspath(DB_PATH))

def _ensure_column(conn: sqlite3.Connection, table: str, col: str, coldef: str) -> None:
    cur = conn.cursor()
    cur.execute(f"PRAGMA table_info({table})")
    cols = {r[1] for r in cur.fetchall()}  # r[1] = name
    if col not in cols:
        cur.execute(f"ALTER TABLE {table} ADD COLUMN {col} {coldef}")
        conn.commit()

def init_db():
    """Opret tabeller, hvis de ikke findes, og seed nogle dummy-shifts."""
    conn = get_connection()
    cur = conn.cursor()

    # Freelancere
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS persons (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            phone TEXT NOT NULL UNIQUE,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """
    )

    # Vagter
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS shifts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL,          -- fx '2025-11-21'
            start_time TEXT NOT NULL,    -- fx '17:00'
            location TEXT NOT NULL,      -- Hvor 
            description TEXT,            -- ekstra fritekst
            customer TEXT,               -- Hvem
            event_type TEXT,             -- Hvad
            guest_count INTEGER,         -- Antal gæster
            required_staff INTEGER NOT NULL,  -- bemanding (antal medarbejdere)
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """
    )


        # Tilmeldinger
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS signups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            person_id INTEGER NOT NULL,
            shift_id INTEGER NOT NULL,
            status TEXT NOT NULL,
            available_from TEXT,
            available_until TEXT,
            meet_time TEXT,
            work_start TEXT,
            work_end TEXT,
            work_hours REAL,
            approved_work_hours REAL,
            hours_approved_by_admin INTEGER DEFAULT 0,

            -- NYT: løn/afregning
            payroll_paid INTEGER DEFAULT 0,      -- 0 = ikke afregnet, 1 = afregnet
            payroll_paid_at TEXT,                -- hvornår den blev markeret som afregnet

            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(person_id, shift_id),
            FOREIGN KEY(person_id) REFERENCES persons(id),
            FOREIGN KEY(shift_id) REFERENCES shifts(id)
        )
        """
    )

    # --- Mini-migration: sørg for at nye kolonner findes (SQLite kan ikke "ALTER TABLE ... ADD COLUMN IF NOT EXISTS")
    cur.execute("PRAGMA table_info(signups)")
    cols = {row[1] for row in cur.fetchall()}  # row[1] = column name

    if "approved_work_hours" not in cols:
        cur.execute("ALTER TABLE signups ADD COLUMN approved_work_hours REAL")

    if "hours_approved_by_admin" not in cols:
        cur.execute("ALTER TABLE signups ADD COLUMN hours_approved_by_admin INTEGER DEFAULT 0")


    conn.commit()

    # ✅ Auto-migration: nye kolonner (kører hver startup)
    _ensure_column(conn, "shifts", "admin_note", "TEXT")
    _ensure_column(conn, "signups", "available_until", "TEXT")
    _ensure_column(conn, "signups", "freelancer_note", "TEXT")

    # Seed nogle standard-shifts første gang
    cur.execute("SELECT COUNT(*) AS c FROM shifts")
    row = cur.fetchone()
    if row["c"] == 0:
        cur.executemany(
            """
            INSERT INTO shifts (date, start_time, location, description, required_staff)
            VALUES (?, ?, ?, ?, ?)
            """,
            [
                ("2025-11-21", "17:00", "Munken", "Teambuilding – 50 pers.", 3),
                ("2025-11-22", "16:30", "Munken", "Pizza teambuilding – 40 pers.", 4),
                ("2025-11-23", "18:00", "AA", "Julefrokost – 80 pers.", 5),
            ],
        )
        conn.commit()

    conn.close()


def _shift_row_to_dict(row, approved_count: int = 0, requested_count: int = 0, release_requested_count: int = 0):
    pending = requested_count + release_requested_count
    return {
        "id": row["id"],
        "date": row["date"],
        "time": row["start_time"],
        "location": row["location"],
        "description": row["description"],
        "customer": row["customer"] if "customer" in row.keys() else None,
        "event_type": row["event_type"] if "event_type" in row.keys() else None,
        "guest_count": row["guest_count"] if "guest_count" in row.keys() else None,

        # ✅ NYT
        "admin_note": row["admin_note"] if "admin_note" in row.keys() else None,

        "needed": row["required_staff"],
        "approved": approved_count,
        "pending": pending,
        "pending_signups": requested_count,
        "pending_releases": release_requested_count,
        "is_active": row["is_active"],
    }





def get_all_shifts():
    """Hent alle aktive vagter + antal APPROVED tilmeldinger."""
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT
            s.*,
            COALESCE(SUM(CASE WHEN sg.status = ? THEN 1 ELSE 0 END), 0) AS approved_count
        FROM shifts s
        LEFT JOIN signups sg ON sg.shift_id = s.id
        WHERE s.is_active = 1
        GROUP BY s.id
        ORDER BY s.date, s.start_time
        """,
        (STATUS_APPROVED,),
    )
    rows = cur.fetchall()
    conn.close()
    return [_shift_row_to_dict(row, row["approved_count"]) for row in rows]


def get_shift(shift_id: int):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT
            s.*,
            COALESCE(SUM(CASE WHEN sg.status = ? THEN 1 ELSE 0 END), 0) AS approved_count
        FROM shifts s
        LEFT JOIN signups sg ON sg.shift_id = s.id
        WHERE s.id = ?
        GROUP BY s.id
        """,
        (STATUS_APPROVED, shift_id),
    )
    row = cur.fetchone()
    conn.close()
    if row is None:
        return None
    return _shift_row_to_dict(row, row["approved_count"])

def create_shift(
    date: str,
    start_time: str,
    location: str,
    description: str,
    required_staff: int,
    customer: str | None = None,
    event_type: str | None = None,
    guest_count: int | None = None,
    admin_note: str | None = None,
) -> int:
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO shifts (date, start_time, location, description, required_staff,
                            customer, event_type, guest_count, admin_note)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            date,
            start_time,
            location,
            description,
            required_staff,
            customer,
            event_type,
            guest_count,
            admin_note,
        ),
    )
    shift_id = cur.lastrowid
    conn.commit()
    conn.close()
    return int(shift_id)


def update_shift(
    shift_id: int,
    date: str,
    start_time: str,
    location: str,
    description: str,
    required_staff: int,
    customer: str | None = None,
    event_type: str | None = None,
    guest_count: int | None = None,
    admin_note: str | None = None,
):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """
        UPDATE shifts
        SET date = ?, start_time = ?, location = ?, description = ?,
            required_staff = ?, customer = ?, event_type = ?, guest_count = ?,
            admin_note = ?
        WHERE id = ?
        """,
        (
            date, start_time, location, description,
            required_staff, customer, event_type, guest_count,
            admin_note,
            shift_id,
        ),
    )
    conn.commit()
    conn.close()


def admin_action_date() -> str:
    return datetime.now(ZoneInfo("Europe/Copenhagen")).date().isoformat()


def get_all_shifts_admin():
    """Hent alle vagter (aktive + arkiverede) med approved- og pending-counts."""
    today = admin_action_date()
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT
            s.*,
            COALESCE(SUM(CASE WHEN sg.status = ? THEN 1 ELSE 0 END), 0) AS approved_count,
            COALESCE(SUM(CASE WHEN s.date >= ? AND s.is_active IN (0, 1) AND sg.status = ? THEN 1 ELSE 0 END), 0) AS requested_count,
            COALESCE(SUM(CASE WHEN s.date >= ? AND s.is_active IN (0, 1) AND sg.status = ? THEN 1 ELSE 0 END), 0) AS release_requested_count
        FROM shifts s
        LEFT JOIN signups sg ON sg.shift_id = s.id
        GROUP BY s.id
        ORDER BY s.date, s.start_time
        """,
        (
            STATUS_APPROVED,
            today,
            STATUS_REQUESTED,
            today,
            STATUS_RELEASE_REQUESTED,
        ),
    )
    rows = cur.fetchall()
    conn.close()

    return [
        _shift_row_to_dict(
            row,
            row["approved_count"],
            row["requested_count"],
            row["release_requested_count"],
        )
        for row in rows
    ]

def get_historic_shifts():
    """
    Hent alle vagter i historikken (is_active = -1)
    med approved-count, så vi kan genbruge _shift_row_to_dict.
    """
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT
            s.*,
            COALESCE(SUM(CASE WHEN sg.status = ? THEN 1 ELSE 0 END), 0) AS approved_count
        FROM shifts s
        LEFT JOIN signups sg ON sg.shift_id = s.id
        WHERE s.is_active = -1
        GROUP BY s.id
        ORDER BY s.date DESC, s.start_time DESC
        """,
        (STATUS_APPROVED,),
    )
    rows = cur.fetchall()
    conn.close()
    return [_shift_row_to_dict(row, row["approved_count"]) for row in rows]




def normalize_phone(phone: str) -> str:
    phone = re.sub(r"[\s().-]", "", unicodedata.normalize("NFKC", phone))
    if re.fullmatch(r"(?:\+45|0045)[0-9]{8}", phone):
        phone = phone[-8:]
    return phone


def normalize_person_name(name: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", name).casefold().split())


def find_person_for_login(phone: str):
    entered = phone.strip().replace(" ", "")
    normalized = normalize_phone(phone)
    if not entered or not normalized:
        return None

    persons = get_all_persons()
    for person in persons:
        if person["phone"] == entered:
            return person

    matches = [person for person in persons if normalize_phone(person["phone"]) == normalized]
    return matches[0] if len(matches) == 1 else None


def register_person(name: str, phone: str):
    """Opret kun en ny profil med et ledigt, gyldigt dansk nummer."""
    phone = normalize_phone(phone)
    name = " ".join(name.split())
    if not name or not re.fullmatch(r"[0-9]{8}", phone):
        return None

    normalized_name = normalize_person_name(name)
    conn = get_connection()
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            for row in conn.execute("SELECT name, phone FROM persons"):
                existing_phone = normalize_phone(row["phone"])
                if existing_phone == phone:
                    return None
                if normalize_person_name(row["name"]) != normalized_name:
                    continue
                if len(existing_phone) == 7 and any(
                    phone[:i] + phone[i + 1:] == existing_phone for i in range(len(phone))
                ):
                    return None
                if len(existing_phone) == len(phone):
                    changes = [i for i, (a, b) in enumerate(zip(phone, existing_phone)) if a != b]
                    if len(changes) == 1:
                        return None
                    if len(changes) == 2:
                        first, second = changes
                        if second == first + 1 and phone[first] == existing_phone[second] and phone[second] == existing_phone[first]:
                            return None

            cursor = conn.execute("INSERT INTO persons (name, phone) VALUES (?, ?)", (name, phone))
            return {"id": cursor.lastrowid, "name": name, "phone": phone}
    finally:
        conn.close()


def create_signup(
    shift_id: int,
    person_id: int,
    initial_status: str = STATUS_REQUESTED,
    available_from: str | None = None,
    available_until: str | None = None,
    freelancer_note: str | None = None,
):
    """Opret en tilmelding. Returnerer signup_id eller None hvis den allerede findes."""
    conn = get_connection()
    cur = conn.cursor()

    try:
        cur.execute(
            """
            INSERT INTO signups (person_id, shift_id, status, available_from, available_until, freelancer_note)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (person_id, shift_id, initial_status, available_from, available_until, freelancer_note),
        )
        conn.commit()
        signup_id = cur.lastrowid
    except sqlite3.IntegrityError:
        signup_id = None

    conn.close()
    return signup_id



def get_signups_by_phone(phone: str):
    """Hent alle tilmeldinger for et telefonnummer, inkl. shift-info."""
    phone_clean = phone.replace(" ", "")
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT
            sg.id AS signup_id,
            sg.status AS status,
            sg.available_from AS available_from,
            sg.meet_time AS meet_time,
            sg.work_start AS work_start,
            sg.work_end AS work_end,
            sg.work_hours AS work_hours,

            -- ✅ NYT: godkendelse + afregning
            sg.approved_work_hours AS approved_work_hours,
            sg.hours_approved_by_admin AS hours_approved_by_admin,
            sg.payroll_paid AS payroll_paid,
            sg.payroll_paid_at AS payroll_paid_at,

            s.id AS shift_id,
            s.date,
            s.start_time,
            s.location,
            s.description,
            s.required_staff
        FROM signups sg
        JOIN persons p ON p.id = sg.person_id
        JOIN shifts s ON s.id = sg.shift_id
        WHERE p.phone = ?
        ORDER BY s.date, s.start_time
        """,
        (phone_clean,),
    )
    rows = cur.fetchall()
    conn.close()

    result = []
    for row in rows:
        shift_dict = {
            "id": row["shift_id"],
            "date": row["date"],
            "time": row["start_time"],
            "location": row["location"],
            "description": row["description"],
            "needed": row["required_staff"],
        }

        result.append(
            {
                "signup_id": row["signup_id"],
                "status": row["status"],
                "available_from": row["available_from"],
                "meet_time": row["meet_time"],
                "work_start": row["work_start"],
                "work_end": row["work_end"],
                "work_hours": row["work_hours"],

                # ✅ NYT
                "approved_work_hours": row["approved_work_hours"],
                "hours_approved_by_admin": bool(row["hours_approved_by_admin"]) if row["hours_approved_by_admin"] is not None else False,
                "payroll_paid": bool(row["payroll_paid"]) if row["payroll_paid"] is not None else False,
                "payroll_paid_at": row["payroll_paid_at"],

                "shift": shift_dict,
            }
        )
    return result


def get_signup(signup_id: int):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT
            sg.id AS signup_id,
            sg.status AS status,
            sg.available_from AS available_from,
            sg.meet_time AS meet_time,
            sg.work_start AS work_start,
            sg.work_end AS work_end,
            sg.work_hours AS work_hours,
            p.phone AS phone,
            sg.shift_id AS shift_id
        FROM signups sg
        JOIN persons p ON p.id = sg.person_id
        WHERE sg.id = ?
        """,
        (signup_id,),
    )
    row = cur.fetchone()
    conn.close()
    if row is None:
        return None
    return dict(row)

def set_shift_admin_note(shift_id: int, admin_note: str | None) -> None:
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "UPDATE shifts SET admin_note = ? WHERE id = ?",
        (admin_note, shift_id),
    )
    conn.commit()
    conn.close()


def set_signup_worked_hours(signup_id: int,
                            work_start: str | None,
                            work_end: str | None,
                            work_hours: float | None):
    """Gem registreret arbejdstid på en tilmelding."""
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "UPDATE signups SET work_start = ?, work_end = ?, work_hours = ? WHERE id = ?",
        (work_start, work_end, work_hours, signup_id),
    )
    conn.commit()
    conn.close()

def set_signup_status(signup_id: int, new_status: str):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "UPDATE signups SET status = ? WHERE id = ?",
        (new_status, signup_id),
    )
    conn.commit()
    conn.close()



def set_shift_state(shift_id: int, state: int):
    """
    Sæt en vagt til:
    1  = aktiv (vises i 'Aktive vagter')
    0  = arkiveret (vises i 'Arkiverede vagter')
    -1 = historik (vises ikke i dashboardet)
    """
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "UPDATE shifts SET is_active = ? WHERE id = ?",
        (state, shift_id),
    )
    conn.commit()
    conn.close()


def set_shift_active(shift_id: int, is_active: bool):
    """
    Bagudkompatibel helper:
    True  -> aktiv (1)
    False -> arkiveret (0)
    """
    set_shift_state(shift_id, 1 if is_active else 0)

def sink_all_archived_shifts():
    """
    Flyt alle arkiverede vagter (is_active = 0) til historik (is_active = -1).
    Bruges fra admin-dashboardet.
    """
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "UPDATE shifts SET is_active = -1 WHERE is_active = 0"
    )
    conn.commit()
    conn.close()

def revive_historic_shift(shift_id: int):
    """Flyt en historik-vagt (is_active=-1) tilbage til arkiv (is_active=0)."""
    set_shift_state(shift_id, 0)


def delete_shift_permanently(shift_id: int):
    """Slet en vagt fuldstændigt fra databasen (inkl. alle tilmeldinger)."""
    conn = get_connection()
    cur = conn.cursor()

    # Slet tilmeldinger først (pga foreign keys)
    cur.execute("DELETE FROM signups WHERE shift_id = ?", (shift_id,))
    # Slet selve vagten
    cur.execute("DELETE FROM shifts WHERE id = ?", (shift_id,))

    conn.commit()
    conn.close()

def set_signup_payroll_status(signup_id: int, paid: bool):
    """
    Sæt/ryd 'afregnet' på en signup.
    paid=True  -> marker som afregnet + timestamp
    paid=False -> nulstil afregning
    """
    conn = get_connection()
    cur = conn.cursor()

    if paid:
        cur.execute("""
            UPDATE signups
            SET payroll_paid = 1,
                payroll_paid_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (signup_id,))
    else:
        cur.execute("""
            UPDATE signups
            SET payroll_paid = 0,
                payroll_paid_at = NULL
            WHERE id = ?
        """, (signup_id,))

    conn.commit()
    conn.close()


def get_signups_for_shift(shift_id: int):
    """
    Hent alle aktive tilmeldinger til en given vagt, inkl. person-oplysninger.
    Filtrerer automatisk CANCELLED_BY_ADMIN fra admin-visningen.
    """
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT
            sg.id AS signup_id,
            sg.status AS status,
            sg.available_from AS available_from,
            sg.available_until AS available_until,
            sg.meet_time AS meet_time,
            sg.freelancer_note AS freelancer_note,
            p.name AS person_name,
            p.phone AS phone
        FROM signups sg
        JOIN persons p ON p.id = sg.person_id
        WHERE sg.shift_id = ?
          AND sg.status != ?
        ORDER BY sg.created_at
        """,
        (shift_id, STATUS_CANCELLED_BY_ADMIN),
    )

    rows = cur.fetchall()
    conn.close()

    signups = []
    for row in rows:
        signups.append(
            {
                "signup_id": row["signup_id"],
                "status": row["status"],
                "available_from": row["available_from"],
                "available_until": row["available_until"],
                "meet_time": row["meet_time"],
                "name": row["person_name"],
                "phone": row["phone"],
                "freelancer_note": row["freelancer_note"],
            }
        )

    return signups

def get_signups_for_shift_with_hours(shift_id: int):
    """
    Hent alle tilmeldinger til en given vagt, inkl. person-info
    og registrerede arbejdstimer / afregningsstatus.
    Bruges i admin-historik.
    """
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT
            sg.id AS signup_id,
            sg.status AS status,
            sg.available_from AS available_from,
            sg.meet_time AS meet_time,
            sg.freelancer_note AS freelancer_note,
            sg.work_start AS work_start,
            sg.work_end AS work_end,
            sg.work_hours AS work_hours,
            sg.payroll_paid AS payroll_paid,
            sg.payroll_paid_at AS payroll_paid_at,
            p.name AS person_name,
            p.phone AS phone
        FROM signups sg
        JOIN persons p ON p.id = sg.person_id
        WHERE sg.shift_id = ?
        ORDER BY p.name
        """,
        (shift_id,),
    )
    rows = cur.fetchall()
    conn.close()

    signups = []
    for row in rows:
        signups.append(
            {
                "signup_id": row["signup_id"],
                "status": row["status"],
                "available_from": row["available_from"],
                "meet_time": row["meet_time"],
                "work_start": row["work_start"],
                "work_end": row["work_end"],
                "work_hours": row["work_hours"],
                "payroll_paid": bool(row["payroll_paid"]) if row["payroll_paid"] is not None else False,
                "payroll_paid_at": row["payroll_paid_at"],
                "name": row["person_name"],
                "phone": row["phone"],
                "freelancer_note": row["freelancer_note"],
            }
        )

    return signups



def sink_all_archived():
    """
    Sætter alle arkiverede vagter (is_active = 0)
    til historik/sink (is_active = -1).
    """
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "UPDATE shifts SET is_active = -1 WHERE is_active = 0"
    )
    conn.commit()
    conn.close()

def set_signup_meet_time(signup_id: int, meet_time: str | None):
    """Sæt eller nulstil mødetid for en tilmelding."""
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "UPDATE signups SET meet_time = ? WHERE id = ?",
        (meet_time, signup_id),
    )
    conn.commit()
    conn.close()

from datetime import date

def get_hours_for_period(date_from: str, date_to: str, include_paid: bool = False, include_missing: bool = True):
    conn = get_connection()
    cur = conn.cursor()

    today_str = date.today().strftime("%Y-%m-%d")
    effective_to = min(date_to, today_str)

    normal_query = """
        SELECT
            sg.id AS signup_id,
            0 AS is_extra,
            sg.work_start,
            sg.work_end,
            sg.work_hours,
            sg.approved_work_hours,
            sg.hours_approved_by_admin,
            sg.payroll_paid,
            sg.payroll_paid_at,

            s.date AS shift_date,
            s.location AS location,
            s.description AS description,

            p.name AS person_name,
            p.phone AS phone
        FROM signups sg
        JOIN shifts s ON s.id = sg.shift_id
        JOIN persons p ON p.id = sg.person_id
        WHERE
            sg.status = ?
            AND s.date >= ?
            AND s.date <= ?
    """

    normal_params = ["APPROVED", date_from, effective_to]

    if not include_missing:
        normal_query += " AND sg.work_hours IS NOT NULL"

    if not include_paid:
        normal_query += " AND (sg.payroll_paid IS NULL OR sg.payroll_paid = 0)"

    extra_query = """
        SELECT
            es.id AS signup_id,
            1 AS is_extra,
            es.work_start,
            es.work_end,
            es.work_hours,
            es.approved_work_hours,
            es.hours_approved_by_admin,
            es.payroll_paid,
            es.payroll_paid_at,

            es.date AS shift_date,
            'Ekstravagt' AS location,
            es.note AS description,

            p.name AS person_name,
            p.phone AS phone
        FROM extra_shifts es
        JOIN persons p ON p.id = es.person_id
        WHERE
            es.date >= ?
            AND es.date <= ?
            AND es.status <> 'REJECTED'
    """

    extra_params = [date_from, effective_to]

    if not include_missing:
        extra_query += " AND es.work_hours IS NOT NULL"

    if not include_paid:
        extra_query += " AND (es.payroll_paid IS NULL OR es.payroll_paid = 0)"

    query = f"""
        {normal_query}
        UNION ALL
        {extra_query}
        ORDER BY person_name, shift_date
    """

    cur.execute(query, normal_params + extra_params)
    rows = cur.fetchall()
    conn.close()

    result = []
    for row in rows:
        result.append({
            "signup_id": row["signup_id"],
            "is_extra": bool(row["is_extra"]),
            "work_start": row["work_start"],
            "work_end": row["work_end"],
            "work_hours": row["work_hours"],
            "approved_work_hours": row["approved_work_hours"],
            "hours_approved_by_admin": bool(row["hours_approved_by_admin"]),
            "payroll_paid": bool(row["payroll_paid"]),
            "payroll_paid_at": row["payroll_paid_at"],
            "shift_date": row["shift_date"],
            "location": row["location"],
            "description": row["description"],
            "person_name": row["person_name"],
            "phone": row["phone"],
        })
    return result


def get_hours_for_month(year: int, month: int, include_paid: bool = False, include_missing: bool = True):
    conn = get_connection()
    cur = conn.cursor()

    year_str = f"{year:04d}"
    month_str = f"{month:02d}"
    today_str = date.today().strftime("%Y-%m-%d")

    # Normal-vagter (signups + shifts)
    normal_query = """
        SELECT
            sg.id AS signup_id,
            sg.work_start,
            sg.work_end,
            sg.work_hours,
            sg.approved_work_hours,
            sg.hours_approved_by_admin,
            sg.payroll_paid,
            sg.payroll_paid_at,

            s.date AS shift_date,
            s.location AS location,
            s.description AS description,

            p.name AS person_name,
            p.phone AS phone
        FROM signups sg
        JOIN shifts s ON s.id = sg.shift_id
        JOIN persons p ON p.id = sg.person_id
        WHERE
            sg.status = ?
            AND substr(s.date, 1, 4) = ?
            AND substr(s.date, 6, 2) = ?
            AND s.date <= ?
    """

    normal_params = ["APPROVED", year_str, month_str, today_str]

    if not include_missing:
        normal_query += " AND sg.work_hours IS NOT NULL"

    if not include_paid:
        normal_query += " AND (sg.payroll_paid IS NULL OR sg.payroll_paid = 0)"

    # Ekstravagter (extra_shifts)
    extra_query = """
        SELECT
            es.id AS signup_id,
            es.work_start,
            es.work_end,
            es.work_hours,
            es.approved_work_hours,
            es.hours_approved_by_admin,
            es.payroll_paid,
            es.payroll_paid_at,

            es.date AS shift_date,
            '' AS location,
            es.note AS description,

            p.name AS person_name,
            p.phone AS phone
        FROM extra_shifts es
        JOIN persons p ON p.id = es.person_id
        WHERE
            substr(es.date, 1, 4) = ?
            AND substr(es.date, 6, 2) = ?
            AND es.date <= ?
    """

    extra_params = [year_str, month_str, today_str]

    if not include_missing:
        extra_query += " AND es.work_hours IS NOT NULL"

    if not include_paid:
        extra_query += " AND (es.payroll_paid IS NULL OR es.payroll_paid = 0)"

    # Samlet
    query = f"""
        {normal_query}
        UNION ALL
        {extra_query}
        ORDER BY person_name, shift_date
    """

    cur.execute(query, normal_params + extra_params)
    rows = cur.fetchall()
    conn.close()

    result = []
    for row in rows:
        result.append({
            "signup_id": row["signup_id"],
            "work_start": row["work_start"],
            "work_end": row["work_end"],
            "work_hours": row["work_hours"],
            "approved_work_hours": row["approved_work_hours"],
            "hours_approved_by_admin": bool(row["hours_approved_by_admin"]),
            "payroll_paid": bool(row["payroll_paid"]),
            "payroll_paid_at": row["payroll_paid_at"],
            "shift_date": row["shift_date"],
            "location": row["location"],
            "description": row["description"],
            "person_name": row["person_name"],
            "phone": row["phone"],
        })
    return result

def get_pending_admin_actions():
    """
    Returnér hvor mange åbne handlinger admin har:
    - pending_signups: nye tilmeldinger (REQUESTED)
    - pending_releases: ønsket fri (RELEASE_REQUESTED)
    """
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT
            COALESCE(SUM(CASE WHEN sg.status = ? THEN 1 ELSE 0 END), 0) AS pending_signups,
            COALESCE(SUM(CASE WHEN sg.status = ? THEN 1 ELSE 0 END), 0) AS pending_releases
        FROM signups sg
        JOIN shifts s ON s.id = sg.shift_id
        WHERE s.date >= ? AND s.is_active IN (0, 1)
        """,
        (STATUS_REQUESTED, STATUS_RELEASE_REQUESTED, admin_action_date()),
    )
    row = cur.fetchone()
    conn.close()

    pending_signups = row["pending_signups"]
    pending_releases = row["pending_releases"]
    return {
        "pending_signups": pending_signups,
        "pending_releases": pending_releases,
        "pending_total": pending_signups + pending_releases,
    }


def delete_signup(signup_id: int):
    """Slet en tilmelding helt fra databasen."""
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "DELETE FROM signups WHERE id = ?",
        (signup_id,),
    )
    conn.commit()
    conn.close()


def get_all_persons():
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT id, name, phone, created_at FROM persons ORDER BY name")
    rows = cur.fetchall()
    conn.close()
    return [dict(row) for row in rows]

def approve_work_hours(signup_id: int, approved_hours: float):
    conn = get_connection()
    cur = conn.cursor()

    cur.execute("""
        UPDATE signups
        SET approved_work_hours = ?,
            hours_approved_by_admin = 1
        WHERE id = ?
    """, (approved_hours, signup_id))

    conn.commit()
    conn.close()

def get_person(person_id: int):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "SELECT id, name, phone, created_at FROM persons WHERE id = ?",
        (person_id,),
    )
    row = cur.fetchone()
    conn.close()
    return dict(row) if row else None

def get_signups_for_person(person_id: int):
    """
    Hent alle tilmeldinger for en given person, sammen med vagternes info.
    Vi filtrerer CANCELLED_BY_ADMIN fra, så kun reelle vagter vises.
    """
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT
            sg.id AS signup_id,
            sg.status AS status,
            sg.available_from AS available_from,
            sg.meet_time AS meet_time,
            s.id AS shift_id,
            s.date AS date,
            s.start_time AS start_time,
            s.location AS location,
            s.description AS description
        FROM signups sg
        JOIN shifts s ON s.id = sg.shift_id
        WHERE sg.person_id = ?
          AND sg.status != ?
        ORDER BY s.date, s.start_time
        """,
        (person_id, STATUS_CANCELLED_BY_ADMIN),
    )
    rows = cur.fetchall()
    conn.close()
    return [dict(row) for row in rows]

def get_signup_by_id(signup_id: int):
    conn = get_connection()
    cur = conn.cursor()

    cur.execute("""
        SELECT
            sg.id AS signup_id,
            sg.shift_id,
            sg.person_id,
            sg.status,

            sg.available_from,
            sg.available_until,
            sg.meet_time,

            sg.work_start,
            sg.work_end,
            sg.work_hours,
            sg.approved_work_hours,
            sg.hours_approved_by_admin,
            sg.payroll_paid,
            sg.payroll_paid_at,

            p.name AS name,
            p.phone AS phone

        FROM signups sg
        LEFT JOIN persons p ON p.id = sg.person_id
        WHERE sg.id = ?
    """, (signup_id,))

    row = cur.fetchone()
    conn.close()

    if not row:
        return None

    return dict(row)

def cancel_signup_request(signup_id: int) -> bool:
    """
    Annullér en tilmelding hvis den stadig er REQUESTED (afventer).
    Returnerer True hvis den blev slettet, ellers False.
    """
    conn = get_connection()
    cur = conn.cursor()

    cur.execute(
        "DELETE FROM signups WHERE id = ? AND status = ?",
        (signup_id, STATUS_REQUESTED),
    )
    conn.commit()

    ok = cur.rowcount > 0
    conn.close()
    return ok




def delete_person(person_id: int):
    """
    Sletter en person og alle deres tilmeldinger.
    Bruges kun fra admin-siden.
    """
    conn = get_connection()
    cur = conn.cursor()
    # Først signups, så personen (pga. foreign key)
    cur.execute("DELETE FROM signups WHERE person_id = ?", (person_id,))
    cur.execute("DELETE FROM persons WHERE id = ?", (person_id,))
    conn.commit()
    conn.close()

def create_extra_shift(
    person_id: int,
    date_str: str,        # 'YYYY-MM-DD'
    work_start: str,      # 'HH:MM'
    work_end: str,        # 'HH:MM'
    work_hours: float,
    note: str | None = None,
) -> int:

    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO extra_shifts
            (person_id, date, work_start, work_end, work_hours, note, status)
        VALUES
            (?, ?, ?, ?, ?, ?, 'REQUESTED')
        """,
        (person_id, date_str, work_start, work_end, work_hours, note or None),
    )
    conn.commit()
    extra_id = cur.lastrowid
    conn.close()
    return extra_id


def get_extra_hours_for_month(year: int, month: int, include_paid: bool, include_missing: bool = True):
    """
    Returnerer rækker til admin_timer visning, men for extra_shifts.
    match-format-ish:
      person_name, phone, shift_date, location, description, work_start, work_end, work_hours,
      approved_work_hours, hours_approved_by_admin, payroll_paid, payroll_paid_at, extra_id
    """
    # YYYY-MM prefix
    prefix = f"{year:04d}-{month:02d}-"

    where_paid = ""
    if not include_paid:
        where_paid = "AND es.payroll_paid = 0"

    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        f"""
        SELECT
            es.id AS extra_id,
            p.name AS person_name,
            p.phone AS phone,

            es.date AS shift_date,
            'Ekstra' AS location,
            COALESCE(es.note, '') AS description,

            es.work_start,
            es.work_end,
            es.work_hours,

            es.approved_work_hours,
            es.hours_approved_by_admin,
            es.payroll_paid,
            es.payroll_paid_at,
            es.status
        FROM extra_shifts es
        JOIN persons p ON p.id = es.person_id
        WHERE es.date LIKE ?
          {where_paid}
        ORDER BY p.name COLLATE NOCASE ASC, es.date ASC
        """,
        (prefix + "%",),
    )
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()
    return rows


def get_extra_shift_by_id(extra_id: int):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT
            id,
            person_id,
            date,
            work_start,
            work_end,
            work_hours,
            note,
            status,
            approved_work_hours,
            hours_approved_by_admin,
            payroll_paid,
            payroll_paid_at,
            created_at
        FROM extra_shifts
        WHERE id = ?
        """,
        (extra_id,),
    )
    row = cur.fetchone()
    conn.close()
    return dict(row) if row else None


def approve_extra_work_hours(extra_id: int, approved_hours: float):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """
        UPDATE extra_shifts
        SET approved_work_hours = ?,
            hours_approved_by_admin = 1,
            status = 'APPROVED'
        WHERE id = ?
        """,
        (approved_hours, extra_id),
    )
    conn.commit()
    conn.close()


def get_extra_shifts_by_phone(phone: str) -> list:
    """Hent alle ekstravagter for et telefonnummer, nyeste først."""
    phone_clean = phone.replace(" ", "")
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT
            es.id AS extra_id,
            es.date,
            es.work_start,
            es.work_end,
            es.work_hours,
            es.note,
            es.status,
            es.approved_work_hours,
            es.hours_approved_by_admin,
            es.payroll_paid,
            es.created_at
        FROM extra_shifts es
        JOIN persons p ON p.id = es.person_id
        WHERE p.phone = ?
        ORDER BY es.date DESC, es.created_at DESC
        """,
        (phone_clean,),
    )
    rows = cur.fetchall()
    conn.close()
    return [dict(r) for r in rows]


def reject_extra_shift(extra_id: int):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """
        UPDATE extra_shifts
        SET status = 'REJECTED'
        WHERE id = ?
        """,
        (extra_id,),
    )
    conn.commit()
    conn.close()


def mark_extra_paid(extra_id: int, paid: bool):
    conn = get_connection()
    cur = conn.cursor()
    if paid:
        cur.execute(
            """
            UPDATE extra_shifts
            SET payroll_paid = 1,
                payroll_paid_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (extra_id,),
        )
    else:
        cur.execute(
            """
            UPDATE extra_shifts
            SET payroll_paid = 0,
                payroll_paid_at = NULL
            WHERE id = ?
            """,
            (extra_id,),
        )
    conn.commit()
    conn.close()

