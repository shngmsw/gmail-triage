"""Classify an email and optionally forward the result to Google Chat.

Usage:
    python triage.py < email.json
    python triage.py email.json

Input JSON shape:
    {
      "sender_email": "alice@example.com",
      "subject": "...",
      "body": "...",
      "busy_slots": ["2026-04-22T10:00-11:00", ...]   # optional
    }
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from typing import Literal

import anthropic
from pydantic import BaseModel, Field

from prompt import SYSTEM_PROMPT

Category = Literal["REPLY", "SEE", "ALERT", "SKIP"]


class TriageResult(BaseModel):
    category: Category
    priority: int = Field(ge=1, le=5)
    summary: str
    action_plan: str
    draft: str


def classify(
    client: anthropic.Anthropic,
    sender_email: str,
    subject: str,
    body: str,
    busy_slots: list[str] | None = None,
) -> TriageResult:
    user_content = (
        f"Sender: {sender_email}\n"
        f"Subject: {subject}\n"
        f"User_Calendar_Busy: {json.dumps(busy_slots or [], ensure_ascii=False)}\n"
        f"\n--- Body ---\n{body}"
    )

    response = client.messages.parse(
        model="claude-opus-4-7",
        max_tokens=4096,
        thinking={"type": "adaptive"},
        system=[
            {
                "type": "text",
                "text": SYSTEM_PROMPT,
                "cache_control": {"type": "ephemeral"},
            }
        ],
        messages=[{"role": "user", "content": user_content}],
        output_format=TriageResult,
    )

    if response.parsed_output is None:
        raise RuntimeError(f"Model refused or returned invalid output: stop_reason={response.stop_reason}")
    return response.parsed_output


def build_chat_card(sender: str, subject: str, result: TriageResult) -> dict:
    """Render a Google Chat card v2 message. Avoids interpreting sender input as markup."""
    rows = [
        {"decoratedText": {"topLabel": "Category", "text": result.category}},
        {"decoratedText": {"topLabel": "Priority", "text": str(result.priority)}},
        {"decoratedText": {"topLabel": "From", "text": sender}},
        {"decoratedText": {"topLabel": "Subject", "text": subject}},
        {"textParagraph": {"text": result.summary}},
    ]
    if result.action_plan:
        rows.append({"textParagraph": {"text": f"<b>Action:</b> {result.action_plan}"}})
    if result.draft:
        rows.append({"textParagraph": {"text": f"<b>Draft:</b><br>{result.draft}"}})

    return {
        "cardsV2": [
            {
                "cardId": "triage",
                "card": {
                    "header": {"title": f"[{result.category}] {subject}", "subtitle": sender},
                    "sections": [{"widgets": rows}],
                },
            }
        ]
    }


def notify_gchat(webhook_url: str, sender: str, subject: str, result: TriageResult) -> int:
    payload = json.dumps(build_chat_card(sender, subject, result)).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=payload,
        headers={"Content-Type": "application/json; charset=UTF-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.status


def should_notify(result: TriageResult) -> bool:
    if result.category == "SKIP":
        return False
    if result.category == "SEE" and result.priority < 3:
        return False
    return True


def main() -> int:
    raw = open(sys.argv[1], encoding="utf-8").read() if len(sys.argv) > 1 else sys.stdin.read()
    email = json.loads(raw)

    client = anthropic.Anthropic()
    result = classify(
        client,
        sender_email=email["sender_email"],
        subject=email["subject"],
        body=email["body"],
        busy_slots=email.get("busy_slots"),
    )

    output = result.model_dump()
    print(json.dumps(output, ensure_ascii=False, indent=2))

    webhook = os.environ.get("GCHAT_WEBHOOK_URL")
    if webhook and should_notify(result):
        status = notify_gchat(webhook, email["sender_email"], email["subject"], result)
        print(f"[gchat] posted (HTTP {status})", file=sys.stderr)
    elif not webhook:
        print("[gchat] skipped: GCHAT_WEBHOOK_URL not set", file=sys.stderr)
    else:
        print(f"[gchat] skipped by policy (category={result.category}, priority={result.priority})", file=sys.stderr)

    return 0


if __name__ == "__main__":
    sys.exit(main())
