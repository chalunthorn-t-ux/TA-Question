"""การเชื่อมต่อ PostgreSQL (Supabase) — ใช้เก็บบัญชีผู้ใช้แทนไฟล์ JSON

บน Vercel ดิสก์เขียนไม่ได้ ไฟล์ storage/users.json จึงใช้ไม่ได้จริง
ตั้ง DATABASE_URL เมื่อไหร่ ระบบจะสลับมาใช้ Postgres ให้อัตโนมัติ
ไม่ตั้งก็ยังทำงานแบบไฟล์ JSON เหมือนเดิม (สะดวกตอนพัฒนาในเครื่อง)

⚠️ ใช้ connection string แบบ "Transaction pooler" ของ Supabase (พอร์ต 6543) เสมอ
   ทุก request เปิด connection ใหม่ ถ้าต่อตรงจะชน max_connections เร็วมาก
   และการต่อตรง (db.<ref>.supabase.co) ใช้ได้เฉพาะเครือข่ายที่มี IPv6
   Postgres เจ้าอื่น (เช่น Neon) ก็ยังใช้ได้เหมือนเดิม
"""

from __future__ import annotations

import logging
import os
import re
import ssl
from contextlib import contextmanager
from urllib.parse import parse_qsl, unquote

# import config เพื่อให้ .env ถูกโหลดก่อนอ่าน env var
# (โมดูลนี้ถูก import ตรง ๆ ได้จากสคริปต์ ซึ่งอาจไม่ได้แตะ config เลย)
from . import config  # noqa: F401

log = logging.getLogger(__name__)

# integration ของ Vercel (Supabase/Neon) ฉีดตัวแปรมาหลายชื่อ รับไว้ทุกแบบเพื่อไม่ต้องตั้งซ้ำ
# SUPABASE_DB_URL มาก่อน: โปรเจกต์ที่ผูก Neon ไว้จะมี DATABASE_URL ที่แก้ทับไม่ได้
_URL_KEYS = ("SUPABASE_DB_URL", "DATABASE_URL", "POSTGRES_URL", "NEON_DATABASE_URL")

_TIMEOUT = 15      # วินาที ทั้งตอนต่อและตอนรอผลแต่ละครั้ง

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    username   text PRIMARY KEY,
    password   text NOT NULL,
    role       text NOT NULL DEFAULT 'member',
    created_at timestamptz NOT NULL DEFAULT now(),
    last_login timestamptz
);

CREATE TABLE IF NOT EXISTS unanswered (
    id        bigserial PRIMARY KEY,
    asked_at  timestamptz NOT NULL DEFAULT now(),
    username  text,
    question  text NOT NULL,
    status    text NOT NULL,
    top_score real
);

CREATE INDEX IF NOT EXISTS unanswered_asked_at_idx ON unanswered (asked_at DESC);

CREATE TABLE IF NOT EXISTS app_settings (
    key        text PRIMARY KEY,
    value      text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS app_files (
    key        text PRIMARY KEY,
    data       bytea NOT NULL,
    size       bigint NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- Supabase เปิดทุกตารางใน public ให้เรียกผ่าน REST ด้วย anon key ซึ่งเป็นคีย์ที่เปิดเผยได้
-- ตารางพวกนี้มี hash รหัสผ่านและ API key จึงต้องปิดทางนั้นไว้: เปิด RLS โดยไม่มี policy
-- = บทบาทอื่นอ่านไม่ได้เลย ส่วนแอปต่อด้วยเจ้าของตารางซึ่งข้าม RLS อยู่แล้ว
DO $$
DECLARE
    t text;
    r text;
BEGIN
    FOREACH t IN ARRAY ARRAY['users', 'unanswered', 'app_settings', 'app_files'] LOOP
        IF NOT (SELECT relrowsecurity FROM pg_class WHERE oid = to_regclass(t)) THEN
            EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        END IF;
        FOREACH r IN ARRAY ARRAY['anon', 'authenticated'] LOOP
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
                IF has_table_privilege(r::name, t, 'SELECT, INSERT, UPDATE, DELETE, TRUNCATE') THEN
                    EXECUTE format('REVOKE ALL ON %I FROM %I', t, r);
                END IF;
            END IF;
        END LOOP;
    END LOOP;
END $$;
"""


def database_url() -> str:
    for key in _URL_KEYS:
        value = (os.getenv(key) or "").strip()
        if value:
            return value
    return ""


def provider() -> str:
    """ชื่อผู้ให้บริการสำหรับแสดงในหน้าสถานะ คืนค่าว่างถ้ายังไม่ได้ตั้ง"""
    url = database_url()
    if not url:
        return ""
    return "supabase" if ".supabase.co" in url else "postgres"


def enabled() -> bool:
    return bool(database_url())


# ไม่ใช้ urlsplit เพราะรหัสผ่านที่มี @ # / โดยไม่ได้แปลงเป็น %xx จะถูกตัดผิดที่แบบเงียบ ๆ
# ตรงนี้ยึด @ ตัวสุดท้ายเป็นตัวคั่น จึงรับได้ทั้งแบบที่แปลงแล้วและยังไม่แปลง
_URL = re.compile(
    r"^postgres(?:ql)?://(?P<user>[^:/@]+)(?::(?P<password>.*))?@"
    r"(?P<host>[^@:/?]+)(?::(?P<port>\d+))?(?:/(?P<database>[^/?@]*))?(?:\?(?P<query>[^@]*))?$"
)


def _connect_args(url: str) -> dict:
    """แปลง connection string เป็นอาร์กิวเมนต์ของ pg8000 (ซึ่งรับ URL ตรง ๆ ไม่ได้)"""
    match = _URL.match(url)
    if not match:
        # ห้ามใส่ url ลงในข้อความ เพราะมีรหัสผ่านอยู่ข้างใน
        raise ValueError("DATABASE_URL ผิดรูปแบบ ต้องเป็น postgresql://ผู้ใช้:รหัสผ่าน@โฮสต์:พอร์ต/postgres")

    password = unquote(match["password"] or "")
    if "[YOUR-PASSWORD]" in password.upper():
        raise ValueError("ยังไม่ได้แทน [YOUR-PASSWORD] ใน DATABASE_URL ด้วยรหัสผ่านฐานข้อมูลจริง")

    # พารามิเตอร์อื่นที่ Supabase/Prisma ต่อท้ายมา (supa, pgbouncer, ...) ไม่เกี่ยวกับเรา ข้ามไป
    query = dict(parse_qsl(match["query"] or ""))
    mode = query.get("sslmode") or ("require" if provider() == "supabase" else "prefer")
    if mode == "disable":
        ssl_context = False
    elif mode in ("verify-ca", "verify-full"):
        ssl_context = ssl.create_default_context(cafile=query.get("sslrootcert"))
        ssl_context.check_hostname = mode == "verify-full"
    elif mode == "require":
        ssl_context = True          # บังคับเข้ารหัส ถ้าเซิร์ฟเวอร์ไม่รองรับจะต่อไม่สำเร็จ
    else:
        ssl_context = None          # เข้ารหัสถ้าทำได้

    return {
        "user": unquote(match["user"]),
        "password": password,
        "host": match["host"],
        "port": int(match["port"] or 5432),
        "database": unquote(match["database"] or "postgres"),
        "ssl_context": ssl_context,
    }


class _Session:
    """ห่อ connection ของ pg8000 ให้เรียก execute(...).fetchall() ได้ในบรรทัดเดียว"""

    def __init__(self, conn) -> None:
        self._conn = conn

    def execute(self, sql: str, params: tuple = ()):
        cursor = self._conn.cursor()
        cursor.execute(sql, params)
        return cursor


@contextmanager
def connect():
    """เปิด connection หนึ่งครั้งต่อการใช้งาน ทั้งบล็อกเป็น transaction เดียว

    จบบล็อกปกติ = commit, เกิด exception = ปิด connection ทิ้ง (เซิร์ฟเวอร์ rollback ให้เอง)

    ⚠️ ห้ามเปลี่ยนเป็น autocommit: pg8000 ส่งหนึ่งคำสั่งเป็นหลายจังหวะ ถ้าไม่มี transaction คุมไว้
    Transaction pooler อาจสลับไปคนละ connection กลางคัน แล้วพังแบบเป็นบ้างไม่เป็นบ้าง

    ไม่ทำ connection pool เองเพราะ serverless instance ตายเมื่อไหร่ก็ได้
    ให้ pooler ฝั่งผู้ให้บริการจัดการแทน
    """
    # ใช้ pg8000 เพราะเป็น Python ล้วน — psycopg ต้องโหลด DLL ที่ไม่มีลายเซ็น
    # ซึ่ง Smart App Control ของ Windows บล็อก
    # import ในฟังก์ชัน เพื่อให้แอปยังขึ้นได้ถ้ายังไม่ได้ลง
    from pg8000 import dbapi

    conn = dbapi.connect(**_connect_args(database_url()), timeout=_TIMEOUT)
    try:
        yield _Session(conn)          # execute ครั้งแรกเปิด transaction ให้เอง
        conn.commit()
    finally:
        try:
            conn.close()
        except dbapi.Error:
            pass                      # connection ขาดไปแล้ว — อย่าให้มาบัง error ตัวจริง


def init_schema() -> None:
    """สร้างตารางถ้ายังไม่มี — เรียกซ้ำได้ ไม่พัง"""
    with connect() as conn:
        conn.execute(_SCHEMA)
    log.info("เตรียมตารางในฐานข้อมูลเรียบร้อย")


# สร้างตารางครั้งเดียวต่อ process — ต้องเป็นแบบ lazy เพราะโค้ดบางส่วน
# (เช่นคีย์เซ็นคุกกี้) ถูกเรียกตั้งแต่ตอน import ก่อน lifespan จะได้ทำงาน
_schema_ready = False


def ensure_schema() -> bool:
    """เตรียมตารางถ้ายังไม่ได้ทำในรอบนี้ คืน False ถ้าทำไม่สำเร็จ"""
    global _schema_ready

    if _schema_ready:
        return True
    if not enabled():
        return False

    try:
        init_schema()
    except Exception as exc:      # noqa: BLE001 — ต่อฐานข้อมูลไม่ได้ ไม่ควรทำให้แอปล้ม
        log.warning("เตรียมตารางไม่สำเร็จ: %s", exc)
        return False

    _schema_ready = True
    return True


def ping() -> str:
    """คืนข้อความ error ถ้าต่อไม่ได้ คืนค่าว่างถ้าต่อได้"""
    try:
        with connect() as conn:
            conn.execute("SELECT 1")
        return ""
    except Exception as exc:      # noqa: BLE001 — อยากได้ข้อความ ไม่ว่าพังด้วยสาเหตุใด
        return f"ต่อฐานข้อมูลไม่ได้: {exc}"
