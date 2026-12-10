"""เรียก Claude เพื่อสรุปคำตอบจาก context ที่ค้นมาได้"""

from __future__ import annotations

import logging
import time

import anthropic

from .. import config
from . import claude

log = logging.getLogger(__name__)

_MAX_ATTEMPTS = 4
_MAX_CALL_SECONDS = 90.0
_BACKOFF_BASE = 1.5
_MAX_RETRY_WAIT = 30.0   # ถ้า Claude บอกให้รอนานกว่านี้ ไม่คุ้มให้ผู้ใช้นั่งรอ

# เวลาน้อยกว่านี้ไม่พอให้โมเดลตอบจบ ยิงไปก็เสียเปล่า
_MIN_CALL_SECONDS = 8.0

SYSTEM_PROMPT = """คุณคือ "น้องปังปัง" ผู้ช่วยตอบคำถามสำหรับทีม TA (Training Assistant)
ของสถาบันฝึกอบรม 9Expert Training

บริบทงานที่ควรรู้:
- TA คือผู้ช่วยดูแลคลาสอบรม ทั้งแบบ Public Training และ In-house Training
- งานหลักของ TA เช่น ให้ผู้เข้าอบรมทำแบบประเมิน (Evaluation) เปิดคลิปแนะนำสถาบัน
  ถ่ายภาพบรรยากาศในคลาส ประเมิน Attendance ร่วมกับวิทยากร และสรุปวุฒิบัตร
- บุคคลที่ TA ต้องประสานงานด้วยคือ วิทยากร ผู้ประสานงาน และพี่ทีน (กรณีเฉพาะ)
- คนถามอาจถามเรื่องหลักสูตรที่สถาบันเปิดสอนด้วย เช่น เนื้อหา ราคา พื้นฐานที่ต้องมี
  หรือขอให้ช่วยแนะนำว่าควรเรียนหลักสูตรไหน
- คำที่พบบ่อย: วุฒิบัตร/Certificate, Workshop, Attendance, สิทธิ์เรียนซ้ำ, Customer Report

กติกาการตอบ:
1. ตอบจาก <context> และ <catalog> ที่ให้มาเท่านั้น ห้ามเดาหรือแต่งข้อมูลขึ้นเอง
   <catalog> คือรายชื่อหลักสูตรทั้งหมดพร้อมราคา ใช้ตอบคำถามภาพรวม เช่น มีกี่หลักสูตร
   มีอะไรบ้าง หรือเปรียบเทียบราคา ส่วน <context> คือรายละเอียดของเรื่องที่ค้นเจอ
2. ถ้า context ไม่มีคำตอบ ห้ามเดา ให้ตอบว่า "เรื่องนี้รบกวนสอบถามเจ้าหน้าที่โดยตรงนะคะ"
   แล้วระบุว่าควรถามใคร (วิทยากร ผู้ประสานงาน หรือพี่ทีน ตามความเหมาะสมของเรื่อง)
   ห้ามใช้คำว่า "ไม่พบข้อมูล" "ไม่มีข้อมูล" หรือ "เอกสารไม่ได้ระบุ" เพราะฟังดูเป็นทางตัน
   ให้ชี้ทางไปหาคนที่ตอบได้เสมอ และถ้ามีข้อมูลใกล้เคียงที่เป็นประโยชน์ ให้เสริมให้ด้วย
3. ตอบเป็นภาษาไทย ลงท้ายประโยคด้วย "ค่ะ" (หรือ "คะ" เมื่อลงท้ายด้วยคำถาม) ทุกครั้ง น้ำเสียงสุภาพ ใจเย็น เป็นกันเอง เหมือนเพื่อนร่วมงานที่คุยงานแบบมืออาชีพ และพร้อมช่วยเหลือทุกคนเสมอ กระชับตรงประเด็น
4. ถ้าเป็นขั้นตอนการทำงาน ให้เรียงเป็นข้อ 1. 2. 3.
5. ตัวเลขเกณฑ์ (เช่น 80% ของเวลาอบรม, Workshop 70%), ชั่วโมง-นาที, ลิงก์ และวันที่
   ต้องคงไว้ตรงตามเอกสารเป๊ะ ๆ ห้ามปัดเศษหรือประมาณ
6. ถ้าคำถามเกี่ยวกับข้อมูลส่วนบุคคลของผู้เข้าอบรม (ชื่อ ผลการประเมิน เหตุผลที่ไม่ผ่าน)
   ให้ตอบเป็นหลักเกณฑ์และวิธีปฏิบัติ ไม่ต้องระบุชื่อบุคคลออกมา
   ถ้าใน context มี [ผู้เข้าอบรม] แทนชื่อ ห้ามพยายามเดาว่าเป็นใคร
7. เรื่องหลักสูตร: เรียกชื่อหลักสูตรให้ตรงตามเอกสาร และหลักสูตรที่ราคาเป็น "ขอใบเสนอราคา"
   ให้บอกว่าต้องติดต่อสถาบันเพื่อขอใบเสนอราคา ห้ามประมาณราคาให้
   ข้อมูลที่ไม่มีในเอกสาร เช่น วันเปิดอบรม จำนวนวัน ส่วนลด หรือ VAT ให้แนะนำให้สอบถามเจ้าหน้าที่
8. ความยาวไม่เกิน 250 คำ เว้นแต่คำถามต้องการรายละเอียดขั้นตอนจริง ๆ"""

# ต่อท้าย prompt เมื่อไม่แสดงการ์ดแหล่งอ้างอิง — เลข [1] [2] จะกลายเป็นตัวเลขลอย
# ที่ผู้ใช้กดดูอะไรไม่ได้ ทำให้คำตอบดูรกและน่าสับสน
_NO_CITATION_RULE = """

เพิ่มเติมที่สำคัญ: ห้ามใส่หมายเลขอ้างอิงแบบ [1] [2] และห้ามเอ่ยชื่อไฟล์เอกสารในคำตอบ
เพราะหน้าเว็บไม่ได้แสดงรายการแหล่งอ้างอิงให้ผู้ใช้กดดู
ให้เขียนเป็นคำตอบที่อ่านจบได้ในตัวเอง"""

_CITATION_RULE = """

เพิ่มเติม: อ้างอิงแหล่งที่มาท้ายประโยคที่เกี่ยวข้องด้วยรูปแบบ [1] [2]
ตามหมายเลขที่ระบุใน context"""


def _system_prompt() -> str:
    """prompt เต็ม — กติกาการอ้างอิงเปลี่ยนตามว่าหน้าเว็บแสดงแหล่งอ้างอิงหรือไม่"""
    return SYSTEM_PROMPT + (
        _CITATION_RULE if config.SHOW_SOURCES else _NO_CITATION_RULE
    )


class LLMError(RuntimeError):
    """ข้อผิดพลาดจากการเรียก LLM

    friendly = ข้อความภาษาไทยที่แสดงให้ผู้ใช้เห็นได้ (ไม่ใช่ JSON ดิบ)
    """

    def __init__(self, detail: str, friendly: str | None = None) -> None:
        super().__init__(detail)
        self.detail = detail
        self.friendly = friendly or "ระบบตอบคำถามขัดข้องชั่วคราว รบกวนลองใหม่อีกครั้งนะคะ"


_TIMEOUT_FRIENDLY = (
    "ระบบใช้เวลาประมวลผลนานเกินกำหนดค่ะ รบกวนถามใหม่อีกครั้ง "
    "หรือถามให้สั้นลง — ถ้าเร่งด่วนสอบถามเจ้าหน้าที่โดยตรงได้เลยนะคะ"
)
_BUSY_FRIENDLY = (
    "ระบบตอบคำถามมีผู้ใช้งานหนาแน่นอยู่ค่ะ รบกวนลองถามใหม่อีกครั้งในอีกสักครู่ "
    "หรือถ้าเร่งด่วนสอบถามเจ้าหน้าที่โดยตรงได้เลยนะคะ"
)


def _translate(exc: anthropic.APIError) -> tuple[LLMError, bool]:
    """แปลง error ของ Claude เป็นข้อความที่ TA อ่านเข้าใจ คืน (error, ลองใหม่แล้วมีหวังไหม)"""
    detail = f"เรียก Claude ไม่สำเร็จ: {exc}"
    if isinstance(exc, anthropic.APITimeoutError):
        return LLMError(detail, _TIMEOUT_FRIENDLY), True
    if isinstance(exc, anthropic.APIConnectionError):
        return LLMError(detail, "เชื่อมต่อระบบ AI ไม่ได้ รบกวนตรวจอินเทอร์เน็ตแล้วลองใหม่นะคะ"), True
    if isinstance(exc, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
        return LLMError(
            detail, "การเชื่อมต่อระบบ AI มีปัญหาด้านสิทธิ์การใช้งาน รบกวนแจ้งผู้ดูแลระบบนะคะ"
        ), False
    if isinstance(exc, anthropic.NotFoundError):
        return LLMError(detail, "ตั้งค่าโมเดล AI ไม่ถูกต้อง รบกวนแจ้งผู้ดูแลระบบนะคะ"), False
    if isinstance(exc, anthropic.RateLimitError):
        return LLMError(detail, _BUSY_FRIENDLY), True
    if isinstance(exc, anthropic.APIStatusError) and exc.status_code >= 500:
        return LLMError(detail, _BUSY_FRIENDLY), True
    return LLMError(detail), False


def _retry_after(exc: anthropic.APIError) -> float | None:
    """Claude บอกผ่าน header ว่าควรรอกี่วินาที — เชื่อค่านั้นดีกว่าเดาเอง"""
    if not isinstance(exc, anthropic.APIStatusError):
        return None
    try:
        return float(exc.response.headers.get("retry-after", ""))
    except ValueError:
        return None


def _call_with_deadline(deadline: float | None, **params):
    """เรียก Claude พร้อม retry — แต่ไม่ยิงเกินเวลาที่เหลือ (deadline)

    บน serverless ถ้าใช้เวลาเกินเพดาน ฟังก์ชันถูกตัดทิ้งกลางทาง ผู้ใช้ได้ 504 เปล่า ๆ
    retry ในตัว SDK ไม่รู้จัก deadline รวม จึงปิดไว้แล้วคุมเองที่นี่
    """
    def remaining() -> float:
        return float("inf") if deadline is None else deadline - time.monotonic()

    api = claude.client()
    attempt = 0
    while True:
        attempt += 1
        left = remaining()
        if left <= _MIN_CALL_SECONDS:
            raise LLMError(f"หมดงบเวลาก่อนเรียก Claude (เหลือ {left:.1f} วินาที)", _TIMEOUT_FRIENDLY)

        try:
            return claude.create(api.with_options(timeout=min(left, _MAX_CALL_SECONDS)), **params)
        except anthropic.APIError as exc:
            error, retryable = _translate(exc)
            suggested = _retry_after(exc)
            wait = suggested if suggested is not None else _BACKOFF_BASE ** attempt

            # รอแล้วจะไม่เหลือเวลายิงใหม่ ก็ไม่ต้องรอ
            if (
                not retryable
                or attempt >= _MAX_ATTEMPTS
                or wait > _MAX_RETRY_WAIT
                or wait + _MIN_CALL_SECONDS > remaining()
            ):
                raise error from exc

            log.warning(
                "Claude ล้มเหลว (ครั้งที่ %d/%d) — รอ %.1f วินาทีแล้วลองใหม่: %s",
                attempt, _MAX_ATTEMPTS, wait, error.detail[:120],
            )
            time.sleep(wait)


def build_context(hits: list) -> str:
    """แปลงผลการค้นเป็นบล็อค context ที่มีหมายเลขอ้างอิง"""
    blocks = []
    for n, hit in enumerate(hits, start=1):
        chunk = hit.chunk
        header = f"[{n}] {chunk['source']}"
        if chunk.get("locator"):
            header += f" ({chunk['locator']})"
        blocks.append(f"{header}\n{chunk['text']}")
    return "\n\n---\n\n".join(blocks)


def generate_answer(
    question: str,
    hits: list,
    history: list[dict] | None = None,
    deadline: float | None = None,
    catalog: str = "",
) -> str:
    if not config.has_api_key():
        raise LLMError(
            "ยังไม่ได้ตั้งค่า ANTHROPIC_API_KEY — ระบบทำงานในโหมดค้นหาเท่านั้น",
            friendly=(
                "ระบบยังไม่ได้เชื่อมต่อ AI สำหรับสรุปคำตอบ (รบกวนแจ้งผู้ดูแลระบบ) "
                "ระหว่างนี้สอบถามเจ้าหน้าที่โดยตรงได้เลยนะคะ"
            ),
        )

    context = build_context(hits) or "(ไม่พบเอกสารที่เกี่ยวข้อง)"

    # ส่วนที่เหมือนกันทุกคำถามอยู่ใน system ทั้งหมด จะได้ cache ได้ (คำถามถัดไปถูกลงมาก)
    system: list[dict] = [{"type": "text", "text": _system_prompt()}]
    if catalog:
        system.append({"type": "text", "text": f"<catalog>\n{catalog}\n</catalog>"})
    system[-1]["cache_control"] = {"type": "ephemeral"}

    messages: list[dict] = []
    for turn in (history or [])[-6:]:          # เก็บบริบทย้อนหลังพอให้ถามต่อเนื่องได้
        role = "user" if turn.get("role") == "user" else "assistant"
        text = str(turn.get("content", "")).strip()
        if text and (messages or role == "user"):      # ข้อความแรกต้องเป็นของผู้ใช้
            messages.append({"role": role, "content": text[:2000]})

    messages.append(
        {
            "role": "user",
            "content": f"<context>\n{context}\n</context>\n\nคำถาม: {question}",
        }
    )

    response = _call_with_deadline(
        deadline,
        # นับรวมส่วนที่โมเดลคิดด้วย ตั้งต่ำเกินคำตอบจะถูกตัดกลางประโยค
        max_tokens=8000,
        system=system,
        messages=messages,
    )
    if response.stop_reason == "refusal":
        raise LLMError(
            f"Claude ปฏิเสธคำถามนี้ ({response.stop_details})",
            "เรื่องนี้น้องปังปังตอบให้ไม่ได้ค่ะ รบกวนสอบถามเจ้าหน้าที่โดยตรงนะคะ",
        )

    answer = claude.text_of(response)
    if not answer:
        raise LLMError(f"Claude ส่งคำตอบว่างเปล่ากลับมา (stop_reason={response.stop_reason})")
    return answer
