"""WhatsApp chat exports as one record per message.

Both export layouts are read: Android (``12/03/2021, 9:41 pm - Name: text``) and iOS
(``[12/03/2021, 21:41:05] Name: text``).  The date and time are kept exactly as written: an export's
day/month order depends on the phone's locale and cannot be known from the text, so nothing is
converted.  A line that does not start a message continues the one before it.
"""

from __future__ import annotations

import re
from typing import Any

_DATE = r"\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}"
_TIME = r"\d{1,2}[:.]\d{2}(?:[:.]\d{2})?(?:[\s ]?[APap]\.?\s?[Mm]\.?)?"
_MARKS = "‎‏﻿"
ANDROID = re.compile(rf"^({_DATE}),?\s({_TIME})\s[-–]\s(.*)$")
IOS = re.compile(rf"^\[({_DATE}),?\s({_TIME})\]\s(.*)$")
_SENDER = re.compile(r"^([^:]{1,80}?):\s(.*)$", re.S)
_ANDROID_FILE = re.compile(r"^(.+?\.\w{2,5}) \(file attached\)$")
_IOS_FILE = re.compile(r"^<attached:\s*(.+?)>$")
_OMITTED = {"<media omitted>", "image omitted", "video omitted", "audio omitted", "sticker omitted", "document omitted"}


def _start(line: str) -> re.Match[str] | None:
    line = line.strip(_MARKS)
    return ANDROID.match(line) or IOS.match(line)


def is_whatsapp(text: str, sample: int = 20) -> bool:
    """Most of the first lines start a message: the text is a chat export."""
    lines = [line for line in text.splitlines() if line.strip()][:sample]
    return len(lines) >= 2 and sum(bool(_start(line)) for line in lines) >= 0.6 * len(lines)


def _message(number: int, date: str, time: str, rest: str) -> dict[str, Any]:
    found = _SENDER.match(rest)
    sender, body = (found.group(1).strip(_MARKS), found.group(2)) if found else (None, rest)
    return {"line": number, "date_text": date, "time_text": time.replace(" ", " "), "sender": sender,
            "text": body, "kind": "message" if sender else "system", "attachment": None}


def _classify(message: dict[str, Any]) -> None:
    body = message["text"].strip(_MARKS + " ")
    if message["sender"] and body.lower() in _OMITTED:
        message["kind"] = "media_omitted"
    elif (found := _ANDROID_FILE.match(body) or _IOS_FILE.match(body)):
        message["attachment"] = found.group(1)
    message["text"] = message["text"].strip(_MARKS)


def read_whatsapp(text: str) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if (found := _start(line)):
            messages.append(_message(number, *found.groups()))
        elif messages:
            messages[-1]["text"] += "\n" + line
    for message in messages:
        message["text"] = message["text"].rstrip("\n")
        _classify(message)
    return messages
