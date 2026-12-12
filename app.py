from __future__ import annotations

import os
import re
import sqlite3
import uuid
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path

import streamlit as st

# =====================================
# 1. PAGE CONFIGURATION & CONSTANTS
# =====================================

st.set_page_config(
    page_title="MediDesk AI",
    page_icon="🏥",
    layout="wide",
)

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("MEDIDESK_DB_PATH", str(BASE_DIR / "hospital_mvp.db")))
RECEPTION_PIN = os.environ.get("MEDIDESK_RECEPTION_PIN", "1234")

OPEN_TIME = time(9, 0)
CLOSE_TIME = time(17, 0)

DEFAULT_DOCTORS: dict[str, list[str]] = {
    "Cardiology": ["Dr. Ananya", "Dr. Rahul"],
    "Dermatology": ["Dr. Priya", "Dr. Kiran"],
    "General Medicine": ["Dr. Arjun", "Dr. Sneha"],
    "Orthopedics": ["Dr. Meera", "Dr. Vikram"],
}

SLOTS: list[tuple[str, str]] = [
    ("09:00 AM", "09:00"),
    ("10:00 AM", "10:00"),
    ("11:00 AM", "11:00"),
    ("02:00 PM", "14:00"),
    ("03:00 PM", "15:00"),
    ("04:00 PM", "16:00"),
]
SLOT_LABELS: list[str] = [label for label, _ in SLOTS]
SLOT_TO_24H: dict[str, str] = dict(SLOTS)

APPOINTMENT_STATUSES: list[str] = [
    "Scheduled",
    "Checked-In",
    "In Consultation",
    "Completed",
    "Cancelled",
    "No-Show",
]
DOCTOR_STATUSES: list[str] = ["Available", "On Break", "On Leave"]


class BookingError(Exception):
    """Domain error raised when a booking or schedule rule is violated."""


# =====================================
# 2. REAL-TIME CLOCK HELPERS
# =====================================

def now_local() -> datetime:
    """Return the current timezone-aware local datetime."""
    return datetime.now().astimezone()


def slot_to_24h(slot_label: str) -> str:
    """Convert a 12-hour slot label like '02:00 PM' to '14:00' for sorting."""
    if slot_label in SLOT_TO_24H:
        return SLOT_TO_24H[slot_label]
    try:
        return datetime.strptime(slot_label.strip(), "%I:%M %p").strftime("%H:%M")
    except ValueError:
        return slot_label


def parse_slot_datetime(app_date: date, slot_label: str, tzinfo) -> datetime:
    """Combine a date and slot label into a timezone-aware datetime."""
    slot_24 = slot_to_24h(slot_label)
    parsed_time = datetime.strptime(slot_24, "%H:%M").time()
    return datetime.combine(app_date, parsed_time, tzinfo=tzinfo)


def is_hospital_open(current_dt: datetime) -> bool:
    """Return True when the current local time is within 9 AM - 5 PM."""
    return OPEN_TIME <= current_dt.time() < CLOSE_TIME


def format_live_clock(current_dt: datetime) -> str:
    """Format a user-friendly real-time timestamp string."""
    tz_name = current_dt.tzname() or ""
    return f"{current_dt.strftime('%a, %d %b %Y · %I:%M %p')} {tz_name}".strip()


def status_badge(status: str) -> str:
    """Return an emoji-prefixed status label for display."""
    icons = {
        "Scheduled": "🗓️ Scheduled",
        "Checked-In": "🟢 Checked-In",
        "In Consultation": "🩺 In Consultation",
        "Completed": "✅ Completed",
        "Cancelled": "❌ Cancelled",
        "No-Show": "⚠️ No-Show",
        "Available": "🟢 Available",
        "On Break": "🟡 On Break",
        "On Leave": "🔴 On Leave",
    }
    return icons.get(status, status)


# =====================================
# 3. DATABASE SETUP & SAFE MIGRATION
# =====================================

def get_connection() -> sqlite3.Connection:
    """Open a configured SQLite connection with WAL mode and busy timeout."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def _create_appointments_table(conn: sqlite3.Connection, table_name: str = "appointments") -> None:
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {table_name} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            booking_id TEXT UNIQUE NOT NULL,
            patient_name TEXT NOT NULL,
            patient_phone TEXT NOT NULL DEFAULT '',
            department TEXT NOT NULL,
            doctor TEXT NOT NULL,
            appointment_date TEXT NOT NULL,
            time_slot TEXT NOT NULL,
            slot_24h TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'Scheduled',
            notes TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)


def _needs_appointments_rebuild(conn: sqlite3.Connection) -> bool:
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(appointments)").fetchall()}
    required_cols = {
        "id",
        "booking_id",
        "patient_name",
        "patient_phone",
        "department",
        "doctor",
        "appointment_date",
        "time_slot",
        "slot_24h",
        "status",
        "notes",
        "created_at",
        "updated_at",
    }
    if not required_cols.issubset(cols):
        return True

    # Check if legacy table-level UNIQUE(doctor, appointment_date, time_slot) exists.
    indexes = conn.execute("PRAGMA index_list(appointments)").fetchall()
    for idx in indexes:
        if idx["unique"] and idx["origin"] == "u":
            idx_cols = [
                c["name"] for c in conn.execute(f"PRAGMA index_info('{idx['name']}')").fetchall()
            ]
            if idx_cols == ["doctor", "appointment_date", "time_slot"]:
                return True
    return False


def init_database() -> None:
    """Initialize tables, safely migrate legacy schemas, and seed doctors."""
    now_iso = now_local().isoformat(timespec="seconds")
    with closing(get_connection()) as conn:
        with conn:
            table_exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='appointments'"
            ).fetchone()

            if not table_exists:
                _create_appointments_table(conn, "appointments")
            elif _needs_appointments_rebuild(conn):
                existing_cols = {
                    row["name"] for row in conn.execute("PRAGMA table_info(appointments)").fetchall()
                }
                existing_rows = conn.execute("SELECT * FROM appointments").fetchall()

                conn.execute("DROP TABLE IF EXISTS appointments_v2")
                _create_appointments_table(conn, "appointments_v2")

                for row in existing_rows:
                    r = dict(row)
                    t_slot = r["time_slot"]
                    conn.execute(
                        """
                        INSERT INTO appointments_v2 (
                            id, booking_id, patient_name, patient_phone,
                            department, doctor, appointment_date, time_slot,
                            slot_24h, status, notes, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            r["id"],
                            r["booking_id"],
                            r["patient_name"],
                            r.get("patient_phone", "") if "patient_phone" in existing_cols else "",
                            r["department"],
                            r["doctor"],
                            r["appointment_date"],
                            t_slot,
                            slot_to_24h(t_slot),
                            r.get("status", "Scheduled") if "status" in existing_cols else "Scheduled",
                            r.get("notes", "") if "notes" in existing_cols else "",
                            r.get("created_at", now_iso) if "created_at" in existing_cols else now_iso,
                            r.get("updated_at", now_iso) if "updated_at" in existing_cols else now_iso,
                        ),
                    )

                conn.execute("DROP TABLE appointments")
                conn.execute("ALTER TABLE appointments_v2 RENAME TO appointments")

            # Partial unique index allows rebooking once an appointment is Cancelled.
            conn.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_unique_active_doctor_slot
                ON appointments(doctor, appointment_date, time_slot)
                WHERE status != 'Cancelled'
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_appointments_date_slot
                ON appointments(appointment_date, slot_24h)
            """)

            conn.execute("""
                CREATE TABLE IF NOT EXISTS doctor_schedules (
                    doctor_name TEXT PRIMARY KEY,
                    department TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'Available',
                    updated_at TEXT NOT NULL
                )
            """)

            for dept, doc_list in DEFAULT_DOCTORS.items():
                for doc in doc_list:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO doctor_schedules
                        (doctor_name, department, status, updated_at)
                        VALUES (?, ?, 'Available', ?)
                        """,
                        (doc, dept, now_iso),
                    )


init_database()


# =====================================
# 4. DATABASE FUNCTIONS
# =====================================

def get_doctors_by_department() -> dict[str, list[dict[str, str]]]:
    """Return doctors grouped by department with their live duty status."""
    with closing(get_connection()) as conn:
        rows = conn.execute("""
            SELECT doctor_name, department, status, updated_at
            FROM doctor_schedules
            ORDER BY department, doctor_name
        """).fetchall()

    grouped: dict[str, list[dict[str, str]]] = {}
    for row in rows:
        grouped.setdefault(row["department"], []).append(dict(row))
    return grouped


def get_doctor_info(doctor_name: str) -> dict[str, str] | None:
    """Fetch a single doctor's department and live duty status."""
    with closing(get_connection()) as conn:
        row = conn.execute(
            "SELECT doctor_name, department, status, updated_at FROM doctor_schedules WHERE doctor_name = ?",
            (doctor_name,),
        ).fetchone()
    return dict(row) if row else None


def update_doctor_status(doctor_name: str, new_status: str) -> None:
    """Update a doctor's live duty status."""
    if new_status not in DOCTOR_STATUSES:
        raise ValueError(f"Unsupported doctor status: {new_status}")
    now_iso = now_local().isoformat(timespec="seconds")
    with closing(get_connection()) as conn:
        with conn:
            conn.execute(
                """
                UPDATE doctor_schedules
                SET status = ?, updated_at = ?
                WHERE doctor_name = ?
                """,
                (new_status, now_iso, doctor_name),
            )


def add_doctor(doctor_name: str, department: str) -> None:
    """Add a new doctor to a department."""
    clean_name = doctor_name.strip()
    clean_dept = department.strip()
    if not clean_name or not clean_dept:
        raise BookingError("Doctor name and department are required.")
    now_iso = now_local().isoformat(timespec="seconds")
    with closing(get_connection()) as conn:
        with conn:
            try:
                conn.execute(
                    """
                    INSERT INTO doctor_schedules (doctor_name, department, status, updated_at)
                    VALUES (?, ?, 'Available', ?)
                    """,
                    (clean_name, clean_dept, now_iso),
                )
            except sqlite3.IntegrityError as exc:
                raise BookingError(f"{clean_name} is already registered.") from exc


def get_booked_slots(doctor: str, app_date: date, exclude_booking_id: str | None = None) -> set[str]:
    """Return active (non-cancelled) time slots already booked for a doctor on a date."""
    with closing(get_connection()) as conn:
        if exclude_booking_id:
            rows = conn.execute(
                """
                SELECT time_slot FROM appointments
                WHERE doctor = ? AND appointment_date = ?
                  AND status != 'Cancelled' AND booking_id != ?
                """,
                (doctor, app_date.isoformat(), exclude_booking_id),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT time_slot FROM appointments
                WHERE doctor = ? AND appointment_date = ?
                  AND status != 'Cancelled'
                """,
                (doctor, app_date.isoformat()),
            ).fetchall()
    return {row["time_slot"] for row in rows}


def get_slot_states(
    doctor: str,
    app_date: date,
    current_dt: datetime | None = None,
    exclude_booking_id: str | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Compute real-time slot availability ('Available', 'Booked', or 'Passed')."""
    now_dt = current_dt or now_local()
    booked = get_booked_slots(doctor, app_date, exclude_booking_id=exclude_booking_id)
    states: dict[str, str] = {}
    available: list[str] = []

    for label in SLOT_LABELS:
        if label in booked:
            states[label] = "Booked"
        elif parse_slot_datetime(app_date, label, now_dt.tzinfo) <= now_dt:
            states[label] = "Passed"
        else:
            states[label] = "Available"
            available.append(label)

    return available, states


def find_patient_conflict(
    conn: sqlite3.Connection,
    patient_name: str,
    patient_phone: str,
    app_date: date,
    slot_label: str,
    exclude_booking_id: str | None = None,
) -> sqlite3.Row | None:
    """Detect if the same patient already holds an active booking at the same date & time."""
    norm_name = " ".join(patient_name.strip().lower().split())
    norm_phone = re.sub(r"\D", "", patient_phone or "")

    rows = conn.execute(
        """
        SELECT booking_id, doctor, department, patient_name, patient_phone
        FROM appointments
        WHERE appointment_date = ? AND time_slot = ? AND status != 'Cancelled'
          AND (? IS NULL OR booking_id != ?)
        """,
        (app_date.isoformat(), slot_label, exclude_booking_id, exclude_booking_id),
    ).fetchall()

    for row in rows:
        existing_phone = re.sub(r"\D", "", row["patient_phone"] or "")
        existing_name = " ".join(row["patient_name"].strip().lower().split())
        if norm_phone and existing_phone and norm_phone == existing_phone:
            return row
        if norm_name == existing_name:
            return row
    return None


def save_appointment(
    name: str,
    phone: str,
    department: str,
    doctor: str,
    app_date: date,
    slot_label: str,
    current_dt: datetime | None = None,
) -> str:
    """Validate real-time constraints and atomically insert a new appointment."""
    clean_name = name.strip()
    clean_phone = phone.strip()
    if not clean_name:
        raise BookingError("Please enter the patient name.")
    if app_date is None:
        raise BookingError("Please select a valid appointment date.")
    if slot_label not in SLOT_TO_24H:
        raise BookingError("Please select a valid time slot.")

    now_dt = current_dt or now_local()
    if parse_slot_datetime(app_date, slot_label, now_dt.tzinfo) <= now_dt:
        raise BookingError("That time slot has already passed. Please choose an upcoming slot.")

    doc_info = get_doctor_info(doctor)
    if doc_info and doc_info["status"] == "On Leave":
        raise BookingError(f"{doctor} is currently On Leave and unavailable for booking.")

    now_iso = now_dt.isoformat(timespec="seconds")
    slot_24 = slot_to_24h(slot_label)

    with closing(get_connection()) as conn:
        for _ in range(3):
            booking_id = "MED-" + uuid.uuid4().hex[:8].upper()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conflict = find_patient_conflict(
                    conn, clean_name, clean_phone, app_date, slot_label
                )
                if conflict:
                    conn.rollback()
                    raise BookingError(
                        f"Patient already has an active appointment ({conflict['booking_id']}) "
                        f"with {conflict['doctor']} at {slot_label} on {app_date.isoformat()}."
                    )

                conn.execute(
                    """
                    INSERT INTO appointments (
                        booking_id, patient_name, patient_phone, department,
                        doctor, appointment_date, time_slot, slot_24h,
                        status, notes, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'Scheduled', '', ?, ?)
                    """,
                    (
                        booking_id,
                        clean_name,
                        clean_phone,
                        department,
                        doctor,
                        app_date.isoformat(),
                        slot_label,
                        slot_24,
                        now_iso,
                        now_iso,
                    ),
                )
                conn.commit()
                return booking_id
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                err_msg = str(exc).lower()
                if "booking_id" in err_msg:
                    continue
                raise BookingError(
                    f"{doctor} was just booked for {app_date.isoformat()} at {slot_label}. "
                    "Please choose another slot."
                ) from exc
            except Exception:
                conn.rollback()
                raise

    raise BookingError("Could not generate a unique booking ID. Please try again.")


def get_appointments(
    view_filter: str = "All",
    department_filter: str = "All",
    status_filter: str = "All",
    search_query: str = "",
    today_date: date | None = None,
) -> list[dict]:
    """Fetch appointments ordered chronologically with optional real-time filters."""
    today_str = (today_date or now_local().date()).isoformat()
    clauses: list[str] = []
    params: list[str] = []

    if view_filter == "Today":
        clauses.append("appointment_date = ?")
        params.append(today_str)
    elif view_filter == "Upcoming":
        clauses.append("appointment_date >= ?")
        clauses.append("status != 'Cancelled'")
        params.append(today_str)
    elif view_filter == "Past":
        clauses.append("appointment_date < ?")
        params.append(today_str)

    if department_filter != "All":
        clauses.append("department = ?")
        params.append(department_filter)

    if status_filter != "All":
        clauses.append("status = ?")
        params.append(status_filter)

    if search_query.strip():
        like = f"%{search_query.strip()}%"
        clauses.append("(booking_id LIKE ? OR patient_name LIKE ? OR patient_phone LIKE ? OR doctor LIKE ?)")
        params.extend([like, like, like, like])

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"""
        SELECT id, booking_id, patient_name, patient_phone, department,
               doctor, appointment_date, time_slot, slot_24h,
               status, notes, created_at, updated_at
        FROM appointments
        {where_sql}
        ORDER BY appointment_date ASC, slot_24h ASC, id ASC
    """
    with closing(get_connection()) as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(row) for row in rows]


def get_appointment_by_id(booking_id: str) -> dict | None:
    """Look up a single appointment by its booking ID (case-insensitive)."""
    clean_id = booking_id.strip().upper()
    if not clean_id:
        return None
    with closing(get_connection()) as conn:
        row = conn.execute(
            """
            SELECT id, booking_id, patient_name, patient_phone, department,
                   doctor, appointment_date, time_slot, slot_24h,
                   status, notes, created_at, updated_at
            FROM appointments
            WHERE UPPER(booking_id) = ?
            """,
            (clean_id,),
        ).fetchone()
    return dict(row) if row else None


def update_appointment_status(
    booking_id: str, new_status: str, notes: str | None = None
) -> None:
    """Update an appointment's status and optional receptionist notes."""
    if new_status not in APPOINTMENT_STATUSES:
        raise ValueError(f"Unsupported appointment status: {new_status}")
    now_iso = now_local().isoformat(timespec="seconds")
    with closing(get_connection()) as conn:
        with conn:
            if notes is None:
                conn.execute(
                    """
                    UPDATE appointments
                    SET status = ?, updated_at = ?
                    WHERE UPPER(booking_id) = ?
                    """,
                    (new_status, now_iso, booking_id.strip().upper()),
                )
            else:
                conn.execute(
                    """
                    UPDATE appointments
                    SET status = ?, notes = ?, updated_at = ?
                    WHERE UPPER(booking_id) = ?
                    """,
                    (new_status, notes.strip(), now_iso, booking_id.strip().upper()),
                )


def cancel_appointment(booking_id: str) -> None:
    """Cancel an appointment, immediately releasing its doctor slot."""
    record = get_appointment_by_id(booking_id)
    if not record:
        raise BookingError("Booking ID not found.")
    if record["status"] == "Cancelled":
        raise BookingError("This appointment is already cancelled.")
    if record["status"] == "Completed":
        raise BookingError("Completed appointments cannot be cancelled.")
    update_appointment_status(record["booking_id"], "Cancelled")


def reschedule_appointment(
    booking_id: str,
    new_date: date,
    new_slot: str,
    current_dt: datetime | None = None,
) -> None:
    """Reschedule an active appointment to another live-available slot."""
    record = get_appointment_by_id(booking_id)
    if not record:
        raise BookingError("Booking ID not found.")
    if record["status"] in {"Cancelled", "Completed"}:
        raise BookingError(f"Cannot reschedule a {record['status'].lower()} appointment.")
    if new_slot not in SLOT_TO_24H:
        raise BookingError("Please select a valid time slot.")

    now_dt = current_dt or now_local()
    if parse_slot_datetime(new_date, new_slot, now_dt.tzinfo) <= now_dt:
        raise BookingError("Selected reschedule slot has already passed.")

    now_iso = now_dt.isoformat(timespec="seconds")
    slot_24 = slot_to_24h(new_slot)

    with closing(get_connection()) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            conflict = find_patient_conflict(
                conn,
                record["patient_name"],
                record["patient_phone"],
                new_date,
                new_slot,
                exclude_booking_id=record["booking_id"],
            )
            if conflict:
                conn.rollback()
                raise BookingError(
                    f"Patient already has another booking ({conflict['booking_id']}) "
                    f"at {new_slot} on {new_date.isoformat()}."
                )

            conn.execute(
                """
                UPDATE appointments
                SET appointment_date = ?, time_slot = ?, slot_24h = ?,
                    status = 'Scheduled', updated_at = ?
                WHERE booking_id = ?
                """,
                (new_date.isoformat(), new_slot, slot_24, now_iso, record["booking_id"]),
            )
            conn.commit()
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            raise BookingError(
                f"{record['doctor']} is already booked at {new_slot} on {new_date.isoformat()}."
            ) from exc
        except Exception:
            conn.rollback()
            raise


# =====================================
# 5. REAL-TIME AI ASSISTANT LOGIC
# =====================================

def _has_word(text: str, words: list[str]) -> bool:
    pattern = r"\b(?:" + "|".join(re.escape(w) for w in words) + r")\b"
    return bool(re.search(pattern, text))


def answer_hospital_question(question: str, current_dt: datetime | None = None) -> str:
    """Answer hospital questions using live database state and real-time clock."""
    now_dt = current_dt or now_local()
    q = question.strip()
    ql = q.lower()

    # 1. Booking ID live lookup (e.g. MED-B97EADEC)
    id_match = re.search(r"\bMED-[A-Z0-9]{6,12}\b", q.upper())
    if id_match:
        booking_id = id_match.group(0)
        record = get_appointment_by_id(booking_id)
        if not record:
            return f"I could not find any booking with ID `{booking_id}`."
        app_date = date.fromisoformat(record["appointment_date"])
        slot_dt = parse_slot_datetime(app_date, record["time_slot"], now_dt.tzinfo)
        timing_note = "Upcoming" if slot_dt > now_dt else "Past slot time"
        return (
            f"**Booking `{record['booking_id']}`**\n"
            f"- **Patient:** {record['patient_name']}\n"
            f"- **Doctor:** {record['doctor']} ({record['department']})\n"
            f"- **Date & Time:** {record['appointment_date']} at {record['time_slot']} ({timing_note})\n"
            f"- **Current Status:** {status_badge(record['status'])}"
        )

    doctors_by_dept = get_doctors_by_department()
    all_doctors = [doc for docs in doctors_by_dept.values() for doc in docs]

    # Identify mentioned department or doctor
    matched_dept = next(
        (dept for dept in doctors_by_dept if dept.lower() in ql),
        None,
    )
    matched_doc = next(
        (
            doc for doc in all_doctors
            if doc["doctor_name"].lower() in ql
            or doc["doctor_name"].lower().replace("dr. ", "") in re.findall(r"\b[a-z]+\b", ql)
        ),
        None,
    )

    wants_tomorrow = _has_word(ql, ["tomorrow"])
    wants_availability = _has_word(
        ql, ["available", "availability", "free", "slot", "slots", "open", "today", "tomorrow"]
    )
    target_date = now_dt.date() + timedelta(days=1) if wants_tomorrow else now_dt.date()

    # 2. Specific doctor availability / status
    if matched_doc:
        doc_name = matched_doc["doctor_name"]
        avail, _ = get_slot_states(doc_name, target_date, now_dt)
        if matched_doc["status"] == "On Leave":
            return f"**{doc_name}** ({matched_doc['department']}) is currently marked **On Leave**."
        if avail:
            return (
                f"**{doc_name}** ({matched_doc['department']}) is currently {status_badge(matched_doc['status'])}.\n"
                f"Open slots on **{target_date.isoformat()}**: {', '.join(avail)}."
            )
        next_date = target_date + timedelta(days=1)
        next_avail, _ = get_slot_states(doc_name, next_date, now_dt)
        next_msg = (
            f"Next open slots on **{next_date.isoformat()}**: {', '.join(next_avail)}."
            if next_avail
            else "No slots open tomorrow either."
        )
        return (
            f"**{doc_name}** ({matched_doc['department']}) has no remaining slots on "
            f"**{target_date.isoformat()}**. {next_msg}"
        )

    # 3. Specific department query
    if matched_dept:
        dept_docs = doctors_by_dept[matched_dept]
        lines = [f"**{matched_dept} — Live Status for {target_date.isoformat()}:**"]
        for doc in dept_docs:
            if doc["status"] == "On Leave":
                lines.append(f"- {doc['doctor_name']}: {status_badge(doc['status'])}")
            else:
                avail, _ = get_slot_states(doc["doctor_name"], target_date, now_dt)
                slot_txt = ", ".join(avail) if avail else "No open slots"
                lines.append(
                    f"- {doc['doctor_name']} ({status_badge(doc['status'])}): {slot_txt}"
                )
        return "\n".join(lines)

    # 4. Hospital hours / currently open
    if _has_word(ql, ["hours", "timings", "timing", "open", "closed", "time"]):
        open_now = is_hospital_open(now_dt)
        state = "🟢 **Open now**" if open_now else "🔴 **Currently closed (after hours)**"
        return (
            f"Hospital consultation hours are **9:00 AM – 5:00 PM** daily.\n"
            f"Current local time is **{format_live_clock(now_dt)}** — {state}."
        )

    # 5. Live availability across all departments
    if wants_availability and _has_word(ql, ["doctor", "doctors", "slot", "slots", "available", "free", "today", "tomorrow"]):
        lines = [f"**Live Availability on {target_date.isoformat()}:**"]
        for dept, doc_list in doctors_by_dept.items():
            summary_parts = []
            for doc in doc_list:
                if doc["status"] == "On Leave":
                    summary_parts.append(f"{doc['doctor_name']} (On Leave)")
                else:
                    avail, _ = get_slot_states(doc["doctor_name"], target_date, now_dt)
                    summary_parts.append(f"{doc['doctor_name']} ({len(avail)} open)")
            lines.append(f"- **{dept}:** " + "; ".join(summary_parts))
        return "\n".join(lines)

    # 6. General intents
    if _has_word(ql, ["cancel", "reschedule", "modify", "change"]):
        return "You can view, reschedule, or cancel an existing appointment on the **Manage Booking** page using your Booking ID."

    if _has_word(ql, ["appointment", "appointments", "book", "booking", "schedule"]):
        return "You can book a live-verified slot on the **Book Appointment** page. Past and already-booked slots are filtered automatically."

    if _has_word(ql, ["doctor", "doctors", "specialist"]):
        return "Visit **Doctor Directory** to view all doctors, their live duty status, and remaining open slots today."

    if _has_word(ql, ["department", "departments"]):
        return "Our active departments are: " + ", ".join(doctors_by_dept.keys()) + "."

    if _has_word(ql, ["location", "address", "where", "directions"]):
        return "Hospital Address: **123 Health Avenue**."

    if _has_word(ql, ["human", "receptionist", "reception", "staff", "desk"]):
        return "Please visit the front reception desk or ask a receptionist using the **Receptionist Dashboard**."

    return (
        "I can help with live hospital information! Try asking:\n"
        "- *\"Are you open right now?\"*\n"
        "- *\"Which Cardiology doctors are available tomorrow?\"*\n"
        "- *\"Check booking MED-B97EADEC\"*\n"
        "- *\"How do I cancel or reschedule?\"*"
    )


# =====================================
# 6. HEADER & LIVE STATUS BAR
# =====================================

current_now = now_local()
hospital_open = is_hospital_open(current_now)

st.title("🏥 MediDesk AI")
st.subheader("Your Real-Time Digital Hospital Receptionist")

status_col1, status_col2 = st.columns([2, 1])
status_col1.caption(
    f"🕒 Live Local Time: **{format_live_clock(current_now)}**"
)
if hospital_open:
    status_col2.success("🟢 Hospital Open (9:00 AM – 5:00 PM)")
else:
    status_col2.warning("🔴 After Hours (9:00 AM – 5:00 PM) · Upcoming bookings open")

st.divider()

# =====================================
# 7. NAVIGATION
# =====================================

page = st.sidebar.radio(
    "Navigation",
    [
        "Home",
        "AI Assistant",
        "Book Appointment",
        "Manage Booking",
        "Doctor Directory",
        "Receptionist Dashboard",
    ],
)

# =====================================
# 8. HOME PAGE
# =====================================

if page == "Home":
    st.header("Welcome to MediDesk AI")
    st.write(
        "Explore live doctor availability, book real-time slots, "
        "manage existing bookings, and ask our hospital assistant."
    )

    doctors_by_dept = get_doctors_by_department()
    all_docs = [doc for docs in doctors_by_dept.values() for doc in docs]
    available_docs = sum(1 for d in all_docs if d["status"] == "Available")

    today_rows = get_appointments(view_filter="Today", today_date=current_now.date())
    today_active = [r for r in today_rows if r["status"] != "Cancelled"]
    upcoming_rows = get_appointments(view_filter="Upcoming", today_date=current_now.date())

    col1, col2, col3, col4 = st.columns(4)
    col1.metric("Departments", len(doctors_by_dept))
    col2.metric("Doctors Available", f"{available_docs} / {len(all_docs)}")
    col3.metric("Today's Active", len(today_active))
    col4.metric("Upcoming Bookings", len(upcoming_rows))

    st.subheader(f"Today's Open Slots ({current_now.date().isoformat()})")
    summary_cols = st.columns(len(doctors_by_dept)) if doctors_by_dept else []
    for idx, (dept, doc_list) in enumerate(doctors_by_dept.items()):
        open_count = 0
        for doc in doc_list:
            if doc["status"] != "On Leave":
                avail, _ = get_slot_states(doc["doctor_name"], current_now.date(), current_now)
                open_count += len(avail)
        summary_cols[idx].metric(dept, f"{open_count} slots left")

    st.info("Use the navigation menu on the left to explore services or book an appointment.")


# =====================================
# 9. AI ASSISTANT
# =====================================

elif page == "AI Assistant":
    st.header("💬 Live Hospital Assistant")
    st.write(
        "Ask about live doctor availability, open slots, hospital hours, "
        "or look up a booking by ID (e.g., `MED-B97EADEC`)."
    )

    if "messages" not in st.session_state:
        st.session_state.messages = []

    for message in st.session_state.messages:
        with st.chat_message(message["role"]):
            st.markdown(message["content"])

    question = st.chat_input("Ask your question...")
    if question:
        st.session_state.messages.append({"role": "user", "content": question})
        answer = answer_hospital_question(question, now_local())
        st.session_state.messages.append({"role": "assistant", "content": answer})
        st.rerun()


# =====================================
# 10. BOOK APPOINTMENT (REAL-TIME)
# =====================================

elif page == "Book Appointment":
    st.header("📅 Book an Appointment")
    st.write("Select a department, doctor, and date to view live open time slots.")

    doctors_by_dept = get_doctors_by_department()
    dept_names = list(doctors_by_dept.keys())

    if not dept_names:
        st.warning("No departments or doctors are configured yet.")
    else:
        col_left, col_right = st.columns(2)

        with col_left:
            department = st.selectbox(
                "Select Department",
                dept_names,
                key="book_department_select",
            )
            dept_doctors = doctors_by_dept.get(department, [])
            doc_names = [d["doctor_name"] for d in dept_doctors]
            doc_status_map = {d["doctor_name"]: d["status"] for d in dept_doctors}

            doctor = st.selectbox(
                "Select Doctor",
                doc_names,
                key=f"book_doctor_{department}",
            )
            doc_status = doc_status_map.get(doctor, "Available")
            st.caption(f"Live Doctor Status: {status_badge(doc_status)}")

            today = current_now.date()
            app_date = st.date_input(
                "Appointment Date",
                value=today,
                min_value=today,
                max_value=today + timedelta(days=30),
                key="book_date_input",
            )

        with col_right:
            available_slots, slot_states = get_slot_states(doctor, app_date, current_now)
            st.markdown("**Live Slot Availability**")
            grid_cols = st.columns(3)
            for idx, label in enumerate(SLOT_LABELS):
                state = slot_states[label]
                if state == "Available":
                    grid_cols[idx % 3].success(f"✅ {label}")
                elif state == "Booked":
                    grid_cols[idx % 3].error(f"🔒 {label}")
                else:
                    grid_cols[idx % 3].info(f"⏰ {label}")

        st.divider()

        if doc_status == "On Leave":
            st.error(
                f"{doctor} is currently **On Leave**. Please select another doctor or department."
            )
        elif not available_slots:
            st.warning(
                f"No remaining bookable slots for {doctor} on **{app_date.isoformat()}**. "
                "Please choose tomorrow or another date."
            )
        else:
            name = st.text_input("Patient Name *", key="book_patient_name")
            phone = st.text_input(
                "Phone Number (recommended for lookup & duplicate prevention)",
                key="book_patient_phone",
            )
            slot = st.selectbox(
                "Select Available Time Slot",
                available_slots,
                key="book_slot_select",
            )

            if st.button("Confirm Appointment", type="primary"):
                try:
                    booking_id = save_appointment(
                        name=name,
                        phone=phone,
                        department=department,
                        doctor=doctor,
                        app_date=app_date,
                        slot_label=slot,
                        current_dt=now_local(),
                    )
                    st.success("Appointment booked successfully!")
                    st.write("Your Booking ID:")
                    st.code(booking_id)
                    st.info(
                        f"Confirmed with **{doctor}** ({department}) on "
                        f"**{app_date.isoformat()}** at **{slot}**. "
                        "Save your Booking ID to reschedule or cancel anytime."
                    )
                except BookingError as err:
                    st.error(str(err))


# =====================================
# 11. MANAGE BOOKING (LOOKUP / CANCEL / RESCHEDULE)
# =====================================

elif page == "Manage Booking":
    st.header("🔎 Manage Your Booking")
    st.write("Look up an appointment by Booking ID to check its live status, reschedule, or cancel.")

    lookup_id = st.text_input("Enter Booking ID (e.g., MED-B97EADEC)", key="manage_lookup_id")
    if lookup_id.strip():
        record = get_appointment_by_id(lookup_id)
        if not record:
            st.error(f"No appointment found for `{lookup_id.strip().upper()}`.")
        else:
            st.subheader(f"Booking `{record['booking_id']}`")
            info_c1, info_c2, info_c3 = st.columns(3)
            info_c1.metric("Status", record["status"])
            info_c2.metric("Date", record["appointment_date"])
            info_c3.metric("Time Slot", record["time_slot"])

            st.write(f"**Patient:** {record['patient_name']}")
            if record["patient_phone"]:
                st.write(f"**Phone:** {record['patient_phone']}")
            st.write(f"**Department:** {record['department']}")
            st.write(f"**Doctor:** {record['doctor']}")
            st.caption(f"Last updated: {record['updated_at']}")

            if record["status"] in {"Cancelled", "Completed"}:
                st.info(f"This appointment is **{record['status']}** and cannot be modified.")
            else:
                st.divider()
                action_col1, action_col2 = st.columns(2)

                with action_col1:
                    st.markdown("**Reschedule Appointment**")
                    today = current_now.date()
                    orig_date = max(today, date.fromisoformat(record["appointment_date"]))
                    new_date = st.date_input(
                        "New Date",
                        value=orig_date,
                        min_value=today,
                        max_value=today + timedelta(days=30),
                        key="reschedule_date",
                    )
                    new_avail, _ = get_slot_states(
                        record["doctor"],
                        new_date,
                        current_now,
                        exclude_booking_id=record["booking_id"],
                    )
                    if not new_avail:
                        st.warning(f"No open slots for {record['doctor']} on {new_date.isoformat()}.")
                    else:
                        new_slot = st.selectbox("New Time Slot", new_avail, key="reschedule_slot")
                        if st.button("Reschedule", type="primary"):
                            try:
                                reschedule_appointment(
                                    record["booking_id"], new_date, new_slot, now_local()
                                )
                                st.success(
                                    f"Rescheduled to **{new_date.isoformat()}** at **{new_slot}**."
                                )
                                st.rerun()
                            except BookingError as err:
                                st.error(str(err))

                with action_col2:
                    st.markdown("**Cancel Appointment**")
                    st.write("Cancelling frees the slot immediately for other patients.")
                    if st.button("Cancel Appointment"):
                        try:
                            cancel_appointment(record["booking_id"])
                            st.success("Appointment cancelled.")
                            st.rerun()
                        except BookingError as err:
                            st.error(str(err))


# =====================================
# 12. DOCTOR DIRECTORY
# =====================================

elif page == "Doctor Directory":
    st.header("👩‍⚕️ Doctor Directory")
    st.caption(f"Live doctor duty status & open slots for today ({current_now.date().isoformat()})")

    doctors_by_dept = get_doctors_by_department()
    for department, doc_list in doctors_by_dept.items():
        with st.expander(f"{department} ({len(doc_list)} doctors)", expanded=True):
            for doc in doc_list:
                d_col1, d_col2, d_col3 = st.columns([2, 1, 2])
                d_col1.write(f"👨‍⚕️ **{doc['doctor_name']}**")
                d_col2.write(status_badge(doc["status"]))
                if doc["status"] == "On Leave":
                    d_col3.caption("Unavailable today")
                else:
                    avail, _ = get_slot_states(doc["doctor_name"], current_now.date(), current_now)
                    if avail:
                        d_col3.caption(f"Open today: {', '.join(avail)}")
                    else:
                        d_col3.caption("No open slots left today")


# =====================================
# 13. RECEPTIONIST DASHBOARD (LIVE)
# =====================================

elif page == "Receptionist Dashboard":
    st.header("📊 Receptionist Dashboard")

    if "reception_unlocked" not in st.session_state:
        st.session_state.reception_unlocked = False

    if not st.session_state.reception_unlocked:
        st.info("Enter the receptionist PIN to access patient records and live queue controls.")
        pin_input = st.text_input("Receptionist PIN", type="password", key="reception_pin_input")
        st.caption("Prototype default PIN: `1234` (override via `MEDIDESK_RECEPTION_PIN`).")
        if st.button("Unlock Dashboard", type="primary"):
            if pin_input == RECEPTION_PIN:
                st.session_state.reception_unlocked = True
                st.rerun()
            else:
                st.error("Incorrect PIN.")
    else:
        top_c1, top_c2 = st.columns([3, 1])
        live_refresh = top_c1.toggle("Live Auto-Refresh (every 10s)", value=True)
        if top_c2.button("Lock Dashboard"):
            st.session_state.reception_unlocked = False
            st.rerun()

        def _render_dashboard_body() -> None:
            fresh_now = now_local()
            st.caption(f"Last synced: {format_live_clock(fresh_now)}")

            # --- Live Doctor Duty Controls ---
            with st.expander("🩺 Live Doctor Duty & Roster Controls", expanded=False):
                doctors_by_dept = get_doctors_by_department()
                for dept, doc_list in doctors_by_dept.items():
                    st.markdown(f"**{dept}**")
                    for doc in doc_list:
                        dc1, dc2, dc3 = st.columns([2, 2, 1])
                        dc1.write(doc["doctor_name"])
                        selected_doc_status = dc2.selectbox(
                            "Status",
                            DOCTOR_STATUSES,
                            index=DOCTOR_STATUSES.index(doc["status"])
                            if doc["status"] in DOCTOR_STATUSES
                            else 0,
                            key=f"doc_status_{doc['doctor_name']}",
                            label_visibility="collapsed",
                        )
                        if dc3.button("Save", key=f"save_doc_{doc['doctor_name']}"):
                            update_doctor_status(doc["doctor_name"], selected_doc_status)
                            st.success(f"Updated {doc['doctor_name']} to {selected_doc_status}.")
                            st.rerun()

                st.divider()
                st.markdown("**Add Doctor**")
                add_c1, add_c2, add_c3 = st.columns([2, 2, 1])
                new_doc_name = add_c1.text_input("Doctor Name (e.g., Dr. Kavya)", key="new_doc_name")
                new_doc_dept = add_c2.text_input("Department", key="new_doc_dept")
                if add_c3.button("Add Doctor"):
                    try:
                        add_doctor(new_doc_name, new_doc_dept)
                        st.success(f"Added {new_doc_name.strip()} to {new_doc_dept.strip()}.")
                        st.rerun()
                    except BookingError as err:
                        st.error(str(err))

            # --- Filter Bar ---
            doctors_by_dept = get_doctors_by_department()
            f_c1, f_c2, f_c3, f_c4 = st.columns(4)
            view_filter = f_c1.selectbox("Date View", ["Today", "Upcoming", "Past", "All"], index=1)
            dept_filter = f_c2.selectbox(
                "Department", ["All"] + list(doctors_by_dept.keys()), index=0
            )
            status_filter = f_c3.selectbox(
                "Status", ["All"] + APPOINTMENT_STATUSES, index=0
            )
            search_query = f_c4.text_input("Search (ID / Patient / Doctor)", key="dash_search")

            rows = get_appointments(
                view_filter=view_filter,
                department_filter=dept_filter,
                status_filter=status_filter,
                search_query=search_query,
                today_date=fresh_now.date(),
            )

            all_today = get_appointments(view_filter="Today", today_date=fresh_now.date())
            m1, m2, m3 = st.columns(3)
            m1.metric("Filtered Records", len(rows))
            m2.metric(
                "Today's Active",
                sum(1 for r in all_today if r["status"] != "Cancelled"),
            )
            m3.metric(
                "Checked-In / In Consult",
                sum(1 for r in all_today if r["status"] in {"Checked-In", "In Consultation"}),
            )

            if not rows:
                st.info("No matching appointments found.")
                return

            st.subheader("Appointment Records")
            department_counts: dict[str, int] = {}

            for row in rows:
                dept = row["department"]
                if row["status"] != "Cancelled":
                    department_counts[dept] = department_counts.get(dept, 0) + 1

                slot_dt = parse_slot_datetime(
                    date.fromisoformat(row["appointment_date"]),
                    row["time_slot"],
                    fresh_now.tzinfo,
                )
                overdue_tag = (
                    " · ⚠️ Past Slot"
                    if slot_dt < fresh_now and row["status"] == "Scheduled"
                    else ""
                )

                header_label = (
                    f"{row['booking_id']} | {row['appointment_date']} {row['time_slot']} | "
                    f"{row['patient_name']} → {row['doctor']} ({status_badge(row['status'])}{overdue_tag})"
                )
                with st.expander(header_label):
                    rc1, rc2 = st.columns(2)
                    rc1.write(f"**Patient:** {row['patient_name']}")
                    if row["patient_phone"]:
                        rc1.write(f"**Phone:** {row['patient_phone']}")
                    rc1.write(f"**Department:** {dept}")
                    rc1.write(f"**Doctor:** {row['doctor']}")
                    rc1.write(f"**Date & Time:** {row['appointment_date']} at {row['time_slot']}")

                    new_status = rc2.selectbox(
                        "Update Status",
                        APPOINTMENT_STATUSES,
                        index=APPOINTMENT_STATUSES.index(row["status"])
                        if row["status"] in APPOINTMENT_STATUSES
                        else 0,
                        key=f"status_{row['booking_id']}",
                    )
                    notes_input = rc2.text_input(
                        "Receptionist Notes",
                        value=row["notes"],
                        key=f"notes_{row['booking_id']}",
                    )
                    if rc2.button("Save Update", key=f"save_appt_{row['booking_id']}"):
                        update_appointment_status(row["booking_id"], new_status, notes_input)
                        st.success(f"Updated {row['booking_id']} to {new_status}.")
                        st.rerun()

            if department_counts:
                st.subheader("Active Department Breakdown (Filtered)")
                for dept, count in department_counts.items():
                    st.write(f"- **{dept}:** {count} active appointment(s)")

        if live_refresh:
            st.fragment(run_every=10)(_render_dashboard_body)()
        else:
            _render_dashboard_body()


# =====================================
# 14. FOOTER
# =====================================

st.divider()
st.caption("MediDesk AI | Real-Time Digital Hospital Receptionist")
