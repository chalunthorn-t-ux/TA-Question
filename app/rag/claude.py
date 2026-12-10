"""จุดเดียวที่คุยกับ Claude API — ใช้ร่วมกันทั้งตอนสรุปคำตอบ (llm) และตอนอ่านรูป (vision)"""

from __future__ import annotations

import anthropic

from .. import config


def client() -> anthropic.Anthropic:
    # max_retries=0: ผู้เรียกคุมการลองใหม่เอง เพราะต้องไม่เกินงบเวลาของ serverless
    return anthropic.Anthropic(api_key=config.anthropic_api_key(), max_retries=0)


def create(api: anthropic.Anthropic, **params):
    """messages.create พร้อมค่ากลางของระบบ (โมเดล effort และโมเดลสำรองเมื่อถูกปฏิเสธ)"""
    params.setdefault("model", config.CLAUDE_MODEL)
    params.setdefault("output_config", {"effort": config.CLAUDE_EFFORT})

    # ตัวกรองความปลอดภัยอาจปฏิเสธคำถามปกติผิดพลาดได้ -> ให้ API ส่งต่อโมเดลสำรองให้เอง
    # Haiku ไม่มีโมเดลสำรองฝั่งเซิร์ฟเวอร์
    if "haiku" in params["model"]:
        return api.messages.create(**params)
    return api.beta.messages.create(
        betas=["server-side-fallback-2026-07-01"], fallbacks="default", **params
    )


def text_of(response) -> str:
    return "".join(b.text for b in response.content if b.type == "text").strip()
