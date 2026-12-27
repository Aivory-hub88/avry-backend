"""
Welcome emails for a new Aivory account and a new Aivory Mail mailbox.

Tables only, the logo inside the message, and a gradient behind the paper so
dark-mode recolouring (Aivory Mail, Gmail) leaves the design alone.
"""

import html as _html
import logging
import struct
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from app.services import email_service

logger = logging.getLogger(__name__)

ASSETS = Path(__file__).resolve().parent.parent / "assets" / "email"
REPLY_TO = "hello@aivory.uk"

SANS = "'Helvetica Neue',Helvetica,Arial,sans-serif"
MONO = "ui-monospace,SFMono-Regular,Menlo,Consolas,monospace"
# Mail readers (ours included) let any cell break inside a word; labels and dates must not.
WHOLE_WORDS = "word-break:normal;overflow-wrap:normal"
INK, PAPER, GROUND, GREY, SIGNAL = "#0d0d0d", "#ffffff", "#efefee", "#77756e", "#ff4a1c"

_C128 = (
    "212222 222122 222221 121223 121322 131222 122213 122312 132212 221213 221312 231212 112232 122132 122231 113222 "
    "123122 123221 223211 221132 221231 213212 223112 312131 311222 321122 321221 312212 322112 322211 212123 212321 "
    "232121 111323 131123 131321 112313 132113 132311 211313 231113 231311 112133 112331 132131 113123 113321 133121 "
    "313121 211331 231131 213113 213311 213131 311123 311321 331121 312113 312311 332111 314111 221411 431111 111224 "
    "111422 121124 121421 141122 141221 112214 112412 122114 122411 142112 142211 241211 221114 413111 241112 134111 "
    "111242 121142 121241 114212 124112 124211 411212 421112 421211 212141 214121 412121 111143 111341 131141 114113 "
    "114311 411113 411311 113141 114131 311141 411131 211412 211214 211232 2331112"
).split()


def _esc(value):
    return _html.escape(str(value or ""), quote=True)


def _address(value):
    """An address that does not fit its line breaks after the @ first."""
    return _esc(value).replace("@", "@<wbr>")


def _table(inner, extra=""):
    return f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"{extra}>{inner}</table>'


def _micro(text, color=GREY):
    return (f'<div style="font-family:{MONO};font-size:10px;line-height:15px;letter-spacing:.12em;'
            f'text-transform:uppercase;color:{color};{WHOLE_WORDS}">{text}</div>')


def _cell(w, h, color):
    return (f'<td width="{w}" height="{h}" bgcolor="{color}" style="width:{w}px;height:{h}px;background:{color};'
            'font-size:0;line-height:0">&nbsp;</td>')


def _strip(cells):
    return ('<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="border-collapse:collapse">'
            f'<tr>{cells}</tr></table>')


def _barcode(text):
    values = [ord(c) - 32 for c in text if 32 <= ord(c) <= 126]
    check = (104 + sum(v * (i + 1) for i, v in enumerate(values))) % 103
    widths = "".join(_C128[v] for v in [104, *values, check, 106])
    unit = 2 if sum(map(int, widths)) * 2 <= 460 else 1
    return _strip("".join(_cell(int(w) * unit, 48, PAPER if i % 2 else INK) for i, w in enumerate(widths)))


def _ruler():
    ticks = ""
    for i in range(49):
        ticks += f'<td valign="top" style="width:1px;font-size:0;line-height:0">{_strip(_cell(1, 12 if i % 8 == 0 else 6, INK))}</td>'
        if i < 48:
            ticks += _cell(9, 1, PAPER)
    return f'<div style="margin-top:28px;overflow:hidden">{_strip(ticks)}</div>'


def _rule(px):
    return f'<tr><td colspan="3" style="border-top:{px}px solid {INK};font-size:0;line-height:0">&nbsp;</td></tr>'


def _meta(items):
    cells = "".join(
        f'<td width="33%" valign="top" style="padding:10px 8px 16px 0">{_micro(n)}'
        f'<div style="font-family:{SANS};font-size:15px;line-height:20px;font-weight:700;color:{INK};margin-top:4px;white-space:nowrap">{v}</div></td>'
        for n, v in items)
    return _table(_rule(4) + f"<tr>{cells}</tr>" + _rule(1), ' style="margin-top:16px"')


def _headline(word):
    return (f'<div style="font-family:{SANS};font-size:64px;font-size:min(64px,15vw);line-height:68px;font-weight:700;letter-spacing:-.055em;'
            f'color:{INK};margin:26px 0 0 -4px">{word}<span style="color:{SIGNAL}">.</span></div>')


def _lead(text):
    return f'<div style="font-family:{SANS};font-size:17px;line-height:24px;color:{INK};margin:14px 0 22px;max-width:400px">{text}</div>'


def _block(label, big, size, small):
    return _table(
        f'<tr><td valign="top" style="padding:18px 0 0 20px;background:{INK}">{_micro(label, "#a9a79f")}</td>'
        f'<td valign="top" align="right" style="padding:10px 16px 0 0;background:{INK};font-family:{SANS};font-size:40px;line-height:40px;color:{SIGNAL}">&#10033;</td></tr>'
        f'<tr><td colspan="2" style="padding:0 20px 18px;background:{INK}">'
        f'<div style="font-family:{SANS};font-size:{size}px;line-height:{size + 8}px;font-weight:700;letter-spacing:-.02em;color:#ffffff;word-break:normal;overflow-wrap:anywhere">{big}</div>'
        f'{_micro(small, "#a9a79f")}</td></tr>', f' bgcolor="{INK}"')


def _steps(title, steps):
    rows = ""
    for i, (name, detail) in enumerate(steps, 1):
        rows += (f'<tr><td width="48" valign="top" style="border-top:1px solid {INK};padding:14px 0;font-family:{SANS};font-size:22px;line-height:24px;font-weight:700;color:{INK}">{i:02d}</td>'
                 f'<td valign="top" style="border-top:1px solid {INK};padding:14px 0">'
                 f'<div style="font-family:{SANS};font-size:15px;line-height:20px;font-weight:700;color:{INK}">{name}</div>'
                 f'<div style="font-family:{SANS};font-size:13px;line-height:19px;color:{GREY};margin-top:2px">{detail}</div></td></tr>')
    return (f'<div style="margin-top:28px;padding-bottom:8px">{_micro(title, INK)}</div>'
            + _table(rows + _rule(4)))


def _button(label, url):
    return ('<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin-top:24px"><tr>'
            f'<td bgcolor="{INK}" style="background:{INK}"><a href="{_esc(url)}" style="display:inline-block;padding:14px 22px;font-family:{SANS};font-size:14px;font-weight:700;color:#ffffff;text-decoration:none">{label} &#8594;</a></td></tr></table>')


def _footer(left_title, left):
    return _table(
        f'<tr><td valign="top" width="50%" style="padding-right:12px">{_micro(left_title, INK)}'
        f'<div style="font-family:{SANS};font-size:12px;line-height:18px;color:{GREY};margin-top:4px">{left}</div></td>'
        f'<td valign="top" width="50%">{_micro("Questions", INK)}'
        f'<div style="font-family:{SANS};font-size:12px;line-height:18px;color:{GREY};margin-top:4px">Write to <a href="mailto:hello@aivory.uk" style="color:{INK}">hello@aivory.uk</a>.</div></td></tr>',
        ' style="margin-top:12px"')


def _shell(logo_w, logo_h, logo_alt, kind, ref, body):
    cross = lambda a: f'<td align="{a}" style="font-family:{MONO};font-size:14px;line-height:14px;color:{INK}">+</td>'
    marks = _table(f'<tr>{cross("left")}{cross("right")}</tr>')
    head = _table(
        f'<tr><td valign="bottom" style="padding-right:12px"><img src="cid:logo" width="{logo_w}" height="{logo_h}" alt="{logo_alt}" style="display:block;border:0;width:100%;max-width:{logo_w}px;height:auto;font-family:{SANS};font-size:18px;font-weight:700;color:{INK}"></td>'
        f'<td valign="bottom" align="right" style="white-space:nowrap">{_micro(kind, INK)}{_micro(ref)}</td></tr>')
    return (
        '<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light only"></head>'
        f'<body style="margin:0;padding:0;background:{GROUND}">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{GROUND}"><tr><td align="center" style="padding:28px 12px">'
        # The gradient keeps the paper white under dark-mode recolouring.
        f'<table role="presentation" width="560" cellpadding="0" cellspacing="0" border="0" bgcolor="{PAPER}" style="width:100%;max-width:560px;background-color:{PAPER};background-image:linear-gradient({PAPER},{PAPER})">'
        f'<tr><td style="padding:14px 16px 0">{marks}</td></tr>'
        f'<tr><td style="padding:10px 28px 0">{head}{body}</td></tr>'
        f'<tr><td style="padding:22px 16px 14px">{marks}</td></tr>'
        '</table></td></tr></table></body></html>')


def aivory(email, date):
    """For a new Aivory account. Returns (subject, html, text)."""
    steps = [
        ("Check your business", "A free diagnostic shows where your operations lose time"),
        ("Get the plan", "Business Operations Analysis, then a Blueprint and a Roadmap"),
        ("Put it to work", "Workflows, Cervo agents and your team in one Workspace"),
    ]
    body = (
        _meta([("01 Joined", _esc(date)), ("02 Account", "Free"), ("03 Status", f'<span style="color:{SIGNAL}">&#9632;</span> Active')])
        + _headline("Welcome")
        + _lead("The simpler way to run your business with AI starts with knowing where it fits.")
        + _block("Your sign-in", _address(email), 22, "aivory.uk/dashboard")
        + _steps("How it goes", steps)
        + _button("Start the free diagnostic", "https://aivory.uk/free-diagnostic")
        + f'<div style="font-family:{SANS};font-size:13px;line-height:19px;margin-top:14px"><a href="https://aivory.uk/dashboard" style="color:{INK}">Or open your dashboard</a></div>'
        + _ruler()
        + _footer("From", 'Aivory AI<br><a href="https://aivory.uk" style="color:#77756e">aivory.uk</a>'))
    text = "\n".join(
        ["Welcome to Aivory", "", f"Your sign-in: {email}", ""]
        + [f"{i}. {n}: {d}" for i, (n, d) in enumerate(steps, 1)]
        + ["", "Start the free diagnostic: https://aivory.uk/free-diagnostic",
           "Dashboard: https://aivory.uk/dashboard", "", "Questions: hello@aivory.uk"])
    return "Welcome to Aivory", _shell(137, 20, "AIVORY", "Welcome", "Account", body), text


def code(email, digits, minutes):
    """The code that confirms an address. Returns (subject, html, text)."""
    shown = f"{digits[:3]} {digits[3:]}"
    ignore = "If you did not ask for this code, ignore this email. Do not give the code to anyone."
    body = (
        _headline("Your code")
        + _lead("Enter it where you are signing in to confirm that this email address is yours.")
        + _block("Confirmation code", shown, 40, f"Valid for {minutes} minutes")
        + f'<div style="font-family:{SANS};font-size:13px;line-height:19px;color:{GREY};margin-top:22px">For {_address(email)}<br>{ignore}</div>'
        + _ruler()
        + _footer("From", 'Aivory AI<br><a href="https://aivory.uk" style="color:#77756e">aivory.uk</a>'))
    text = "\n".join([f"Your Aivory code: {digits}", "", f"It confirms {email} and is valid for {minutes} minutes.", "", ignore])
    return f"{digits} is your Aivory code", _shell(137, 20, "AIVORY", "Confirm", "Email", body), text


def reset(email, link, minutes):
    """The link that sets a new password. Returns (subject, html, text)."""
    ignore = "If you did not ask for this, ignore this email. Your password stays as it is."
    body = (
        _headline("New password")
        + _lead("Someone asked to reset the password of your Aivory account. Choose a new one with the button below.")
        + _block("Your sign-in", _address(email), 22, f"Link valid for {minutes} minutes")
        + _button("Choose a new password", _esc(link))
        + f'<div style="font-family:{SANS};font-size:13px;line-height:19px;color:{GREY};margin-top:22px">{ignore}</div>'
        + f'<div style="font-family:{MONO};font-size:11px;line-height:17px;color:{GREY};margin-top:14px;word-break:break-all">{_esc(link)}</div>'
        + _ruler()
        + _footer("From", 'Aivory AI<br><a href="https://aivory.uk" style="color:#77756e">aivory.uk</a>'))
    text = "\n".join(["Reset your Aivory password", "", f"Choose a new password for {email}. The link is valid for {minutes} minutes:",
                      "", link, "", ignore])
    return "Reset your Aivory password", _shell(137, 20, "AIVORY", "Password", "Account", body), text


def mail(address, date, until):
    """For a new Aivory Mail mailbox. Never carries a password. Returns (subject, html, text)."""
    steps = [
        ("Open your inbox", "Sign in at mail.aivory.uk with your address and password"),
        ("Add your team", "15 mailboxes are included. More from US$0.50 a year each"),
        ("Bring your own domain", "Settings, then Domains. This address keeps working"),
    ]
    rows = "".join(
        f'<tr><td style="border-top:1px solid {INK};padding:10px 0">{_micro(k, INK)}</td>'
        f'<td align="right" style="border-top:1px solid {INK};padding:9px 0;font-family:{MONO};font-size:12px;line-height:18px;color:{INK}">{v}</td></tr>'
        for k, v in [("Incoming (IMAP)", "mail.aivory.uk : 993 SSL"), ("Outgoing (SMTP)", "mail.aivory.uk : 587 STARTTLS"), ("Password", "The mail-app password from checkout")])
    body = (
        _meta([("01 Opened", _esc(date)), ("02 Paid until", _esc(until)), ("03 Status", f'<span style="color:{SIGNAL}">&#9632;</span> Live')])
        + _headline("Hello")
        + _lead("Your mailbox is ready. Private email for your team, without the per-seat tax.")
        + _block("Your address", _address(address), 26, "Aivory Mail &#183; 15 mailboxes")
        + _steps("First three things", steps)
        + _button("Open Aivory Mail", "https://mail.aivory.uk/inbox")
        + f'<div style="margin-top:28px;padding-bottom:8px">{_micro("Use it in a mail app", INK)}</div>'
        + _table(rows + _rule(4))
        + f'<div style="margin-top:22px">{_barcode(address)}'
        + f'<div style="font-family:{MONO};font-size:12px;line-height:18px;letter-spacing:.14em;color:{INK};margin-top:6px;word-break:normal;overflow-wrap:anywhere">{_address(address)}</div>'
        + _micro("Code 128 &#183; your address") + "</div>"
        + _ruler()
        + _footer("From", 'Aivory Mail<br><a href="https://mail.aivory.uk" style="color:#77756e">mail.aivory.uk</a>'))
    text = "\n".join(
        ["Your Aivory Mail mailbox is ready", "", f"Your address: {address}", f"Paid until: {until}", ""]
        + [f"{i}. {n}: {d}" for i, (n, d) in enumerate(steps, 1)]
        + ["", "Open Aivory Mail: https://mail.aivory.uk/inbox", "IMAP mail.aivory.uk:993, SMTP mail.aivory.uk:587",
           "Questions: hello@aivory.uk"])
    return f"Your mailbox is ready: {address}", _shell(round(_png_width("welcome-mail.png") / 3), 28, "Aivory Mail", "Welcome", "Mail", body), text


def _png_width(path):
    return struct.unpack(">I", (ASSETS / path).read_bytes()[16:20])[0]


def _day(value: Optional[str] = None) -> str:
    when = datetime.fromisoformat(value) if value else datetime.now(timezone.utc)
    return when.strftime("%d.%m.%Y")


async def _send(to: str, sender: str, logo: str, message) -> bool:
    subject, html, text = message
    return await email_service.send_email(
        to, subject, html, text, from_address=sender, reply_to=REPLY_TO,
        inline={"logo": (ASSETS / logo).read_bytes()},
    )


async def send_account_welcome(email: str) -> None:
    """Never raises: a welcome that cannot be sent must not undo a sign-up."""
    try:
        await _send(email, "Aivory <noreply@aivory.uk>", "welcome-aivory.png", aivory(email, _day()))
    except Exception as e:
        logger.warning("Account welcome to %s failed: %s", email, e)


async def send_code(email: str, digits: str, minutes: int) -> bool:
    return await _send(email, "Aivory <noreply@aivory.uk>", "welcome-aivory.png", code(email, digits, minutes))


async def send_reset(email: str, link: str, minutes: int) -> bool:
    return await _send(email, "Aivory <noreply@aivory.uk>", "welcome-aivory.png", reset(email, link, minutes))


async def send_mailbox_welcome(email: str, address: str, paid_until: Optional[str]) -> None:
    """Goes to the buyer's own address, not the new mailbox. Never raises."""
    try:
        until = _day(paid_until) if paid_until else "\u2014"
        await _send(email, "Aivory Mail <noreply@aivory.uk>", "welcome-mail.png", mail(address, _day(), until))
    except Exception as e:
        logger.warning("Mailbox welcome to %s failed: %s", email, e)
