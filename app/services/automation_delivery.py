"""Deliver a finished automation run (ADR-028): chat always, plus the channels the
schedule names, as plain text or with an Aivory Suite file."""

from __future__ import annotations

import asyncio
import html
import logging
import re
from typing import Any, Optional

from app.database import pg_service

logger = logging.getLogger(__name__)

CHANNELS = ("telegram", "whatsapp", "email")
MEDIUMS = ("text", "document", "sheet")
_TELEGRAM_LIMIT = 4000
_LABELS = {"telegram": "Telegram", "whatsapp": "WhatsApp", "email": "email"}


def _plain(text: str) -> str:
    return re.sub(r"\*\*(.+?)\*\*", r"\1", text)


def _table_rows(text: str) -> list[list[str]]:
    """Rows of the first markdown table in `text`, without its divider line."""
    rows: list[list[str]] = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("|") and line.endswith("|"):
            cells = [c.strip() for c in line[1:-1].split("|")]
            if not all(re.fullmatch(r":?-+:?", c or "-") for c in cells):
                rows.append([_plain(c) for c in cells])
        elif rows:
            break
    return rows


def _column(index: int) -> str:
    name = ""
    index += 1
    while index:
        index, rest = divmod(index - 1, 26)
        name = chr(65 + rest) + name
    return name


def sheet_payload(text: str) -> dict[str, Any]:
    rows = _table_rows(text) or [[_plain(line)] for line in text.splitlines() if line.strip()]
    cells = {}
    for r, row in enumerate(rows[:2000]):
        for c, value in enumerate(row[:50]):
            # Run output can quote web pages; it must never become a formula.
            cells[f"{_column(c)}{r + 1}"] = f" {value}" if value[:1] in "=+-@" else value
    return {"tabs": [{"name": "Result", "cells": cells}]}


def paper_payload(title: str, text: str) -> dict[str, Any]:
    blocks: list[dict[str, Any]] = [{"kind": "heading", "content": title}]
    table: list[list[str]] = []

    def flush() -> None:
        if table:
            blocks.append({"kind": "table", "rows": list(table)})
            table.clear()

    for line in text.splitlines():
        line = line.strip()
        if line.startswith("|") and line.endswith("|"):
            table.extend(_table_rows(line))
            continue
        flush()
        if not line:
            continue
        if line.startswith("#"):
            blocks.append({"kind": "heading2", "content": _plain(line.lstrip("# "))})
        elif line.startswith(("- ", "* ")):
            blocks.append({"kind": "bullet", "content": _plain(line[2:])})
        else:
            blocks.append({"kind": "paragraph", "content": _plain(line)})
    flush()
    return {"blocks": blocks}


def _make_file(email: str, agent_type: str, name: str, text: str, medium: str) -> dict[str, Any]:
    from app.routes.suite_exports import CreateSuiteExportRequest, _create

    sheet = medium == "sheet"
    body = CreateSuiteExportRequest(
        kind="sheet" if sheet else "paper",
        title=name,
        format="xlsx" if sheet else "pdf",
        payload=sheet_payload(text) if sheet else paper_payload(name, text),
        agent_id=agent_type,
    )
    return _create(body, email)


def _send_telegram(user_id: str, agent_type: str, message: str) -> Optional[str]:
    from app.routes.telegram import telegram_service
    from app.services.telegram_service import get_bot

    bot = get_bot(agent_type)
    chats = [
        b for b in telegram_service.list_bindings(user_id)
        if bot and b.get("agent_type") == agent_type and str(b.get("bot_id")) == str(bot["bot_id"])
        and b.get("chat_type", "private") == "private"
    ]
    if not chats:
        return "no Telegram chat is connected to this agent"
    sent = True
    for chat in chats:
        for start in range(0, len(message), _TELEGRAM_LIMIT):
            sent = telegram_service.send_message(bot, chat["chat_id"], message[start:start + _TELEGRAM_LIMIT]) and sent
    return None if sent else "Telegram refused the message"


def _send_whatsapp(user_id: str, message: str) -> Optional[str]:
    from app.routes.whatsapp import whatsapp_service

    bindings = whatsapp_service.list_bindings(user_id)
    if not bindings:
        return "no WhatsApp number is connected"
    if any([whatsapp_service.send_to_binding(b, message) for b in bindings]):
        return None
    return "WhatsApp only allows it within 24 hours of your last message there"


async def _send_email(email: str, name: str, message: str) -> Optional[str]:
    from app.services.email_service import send_email

    body = f'<div style="white-space:pre-wrap;font-family:sans-serif">{html.escape(message)}</div>'
    return None if await send_email(email, f"Automation: {name}", body, message) else "the email could not be sent"


async def deliver(
    user_id: str, agent_type: str, name: str, run_id: str, text: str, at: int,
    channels: list[str], medium: str, ok: bool,
) -> None:
    """Never raises: the run is already recorded, and each part fails on its own."""
    from app.routes.console_conversations import post_automation_message

    notes: list[str] = []
    email = ""
    try:
        user = await pg_service.get_user_by_id(user_id)
        email = ((user or {}).get("email") or "").strip().lower()
    except Exception as e:
        logger.error(f"automation {run_id}: user lookup failed: {e}")

    if ok and medium in ("document", "sheet"):
        try:
            made = await asyncio.to_thread(_make_file, email, agent_type, name, text, medium)
            if not made.get("download_url"):
                raise RuntimeError("no download link")
            text += f"\n\nDownload ({made.get('format')}, link works for 7 days): {made['download_url']}"
        except Exception as e:
            logger.error(f"automation {run_id}: file not created: {e}")
            detail = getattr(e, "detail", None)
            notes.append(f"The file was not created: {detail or 'Aivory Suite did not accept it'}.")

    message = f"Automation: {name}\n\n{_plain(text)}"
    for channel in channels:
        try:
            if channel == "telegram":
                problem = await asyncio.to_thread(_send_telegram, user_id, agent_type, message)
            elif channel == "whatsapp":
                problem = await asyncio.to_thread(_send_whatsapp, user_id, message)
            elif channel == "email" and email:
                problem = await _send_email(email, name, message)
            else:
                problem = "no address is on the account"
        except Exception as e:
            logger.error(f"automation {run_id}: {channel} failed: {e}")
            problem = "it could not be sent"
        if problem:
            notes.append(f"Not sent to {_LABELS.get(channel, channel)}: {problem}.")

    content = f"**Automation: {name}**\n\n{text}" + ("".join(f"\n\n_{n}_" for n in notes))
    try:
        await asyncio.to_thread(
            post_automation_message,
            user_id,
            agent_type,
            {"id": f"automation-{run_id}", "role": "assistant", "agentType": agent_type,
             "content": content, "startedAt": at, "endedAt": at},
            name,
        )
    except Exception as e:
        logger.error(f"run {run_id} was not posted to the chat: {e}")
