"""Daily lead email: counts, today's outreach plan, and the full spreadsheet.

The body has the counts block (leads by priority and market, contact and
outreach result counts, source health) and, once the contact lookup has
run, the day's attack plan (outreach.build_plan): one block per venue with
its name, city, stage, tier, why reach out, how (best way, the contact and
its confidence, second best way) and a copy-ready opener. The owner
approved venue names and contacts in the body because it goes only to
LEADS_EMAIL_TO, his own address. Every other detail (addresses, filing
phones, record links) stays in the attached Excel workbook built by
``licmon.leadsheet``.

Public Actions logs must never contain lead data, email addresses or SMTP
credentials. This module logs nothing with values in it: senders report only
counts and "email sent" / "email failed (<ErrorType>)". A preview
(``licmon email --preview DIR``) holds lead data: write it outside the repo.
"""

from __future__ import annotations

import html
import logging
import os
import re
import smtplib
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

log = logging.getLogger("licmon")

FOOTER = ("These leads come from public license filings. "
          "Nothing has contacted these businesses.")


class NotifyError(RuntimeError):
    """Email failure with a value-free message (error type names only)."""


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def load_daily(conn, day: date) -> dict:
    """Load one queue day: leads via leadsheet plus the latest source_runs
    row per source started on or before the end of `day`."""
    from . import leadsheet  # lazy: keeps cli -> notify -> leadsheet one-way

    leads = leadsheet.load_rows(conn, day)
    open_leads = leadsheet.load_rows(conn, None, open_only=True)

    day_start = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    cutoff = day_start + timedelta(days=1)  # end of `day`, exclusive
    with conn.cursor() as cur:
        cur.execute(
            """SELECT DISTINCT ON (source) source, status, started_at,
                      records_fetched, records_new, records_changed,
                      records_qualified_queued, error_type, error_detail
               FROM source_runs WHERE started_at < %s
               ORDER BY source, started_at DESC""",
            (cutoff,))
        srows = cur.fetchall()
        snames = [d.name for d in cur.description]
    sources = []
    for row in srows:
        source = dict(zip(snames, row))
        # Only a short label leaves this function, never the stored traceback.
        detail = source.pop("error_detail", None)
        if source.get("status") != "success":
            source["error"] = error_label(source.get("status"), source.get("error_type"), detail)
        sources.append(source)
    from . import feedback

    return {"leads": leads, "open_leads": open_leads, "sources": sources,
            "outcomes": feedback.results(conn, cutoff), "board": feedback.load_board(conn)}


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def settings_from_env() -> tuple[str, list[str]]:
    """Return (sender, recipients). Sender defaults to SMTP_USERNAME."""
    sender = (os.environ.get("LEADS_EMAIL_FROM", "").strip()
              or os.environ.get("SMTP_USERNAME", "").strip())
    raw = os.environ.get("LEADS_EMAIL_TO", "")
    recipients = [part.strip() for part in raw.split(",") if part.strip()]
    return sender, recipients


def email_configured() -> bool:
    """True when the required settings are all non-empty."""
    return bool(os.environ.get("SMTP_HOST", "").strip()
                and os.environ.get("SMTP_USERNAME", "").strip()
                and os.environ.get("SMTP_PASSWORD", "")
                and os.environ.get("LEADS_EMAIL_TO", "").strip())


# ---------------------------------------------------------------------------
# Compose helpers (pure)
# ---------------------------------------------------------------------------

def _day_label(day: date) -> str:
    return f"{day:%a, %b} {day.day}"


def _priority_of(lead: dict):
    """Lead priority bucket. Reads "priority", falls back to legacy "tier"."""
    for key in ("priority", "tier"):
        value = lead.get(key)
        if value in ("A", "B", "C"):
            return value
    return None


def _markets_sorted(leads: list[dict]) -> list[tuple[str, int]]:
    """(metro, count) sorted by count desc, then metro name."""
    counts: dict[str, int] = {}
    for lead in leads:
        metro = lead.get("metro") or lead.get("market") or "Unknown"
        counts[metro] = counts.get(metro, 0) + 1
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].casefold()))


def _source_label(name: str) -> str:
    """Human title from the source registry; the machine name if unknown."""
    try:
        from .sources import all_sources

        titles = {s.name: s.title for s in all_sources()}
    except Exception:  # noqa: BLE001 - labels are cosmetic
        titles = {}
    return titles.get(name) or name


_HTTP_STATUS = re.compile(r"SourceHTTPError: HTTP (\d{3}) ")
_HTTP_NO_ANSWER = re.compile(r"SourceHTTPError: (\w+) fetching ")


def error_label(status, error_type, detail) -> str:
    """A few words on why a source run failed, e.g. "HTTP 403". Built from
    the error type and, for our own HTTP error, its status code; never the
    URL, the traceback or any record data."""
    if status == "running":
        return "did not finish"
    detail = str(detail or "")
    if error_type == "SourceHTTPError":
        code = _HTTP_STATUS.findall(detail)
        if code:
            return f"HTTP {code[-1]}"
        cause = _HTTP_NO_ANSWER.findall(detail)
        return f"no answer, {cause[-1]}" if cause else "HTTP error"
    if error_type == "SourceSanityError":
        return "fewer records than expected, format may have changed"
    return str(error_type or "unknown error")


def failed_sources(sources: list[dict]) -> list[dict]:
    """Every source whose latest run did not succeed (failed, or still
    'running' because the run stopped part way)."""
    return [s for s in sources if s.get("status") != "success"]


def _failed_line(sources: list[dict]) -> str | None:
    """"Sources that failed today: <title> (<error>); ...". Titles and short
    error labels only, never error text, counts, or any lead data."""
    failed = failed_sources(sources)
    if not failed:
        return None
    named = [f"{_source_label(str(s.get('source') or 'unknown'))} "
             f"({s.get('error') or error_label(s.get('status'), s.get('error_type'), None)})"
             for s in failed]
    tail = ("The others ran normally. Ask Claude Code to check it."
            if len(failed) < len(sources) else "Ask Claude Code to check it.")
    return f"Sources that failed today: {'; '.join(named)}. {tail}"


def _source_summary(sources: list[dict]) -> str | None:
    """The closing source-health line on a day with no failed source."""
    if failed_sources(sources):
        return None  # the failed line at the top says it
    total = len(sources)
    if total == 0:
        return "No source runs were recorded today."
    unit = "source" if total == 1 else "sources"
    return f"All {total} {unit} checked in normally."


def _contact_lines(leads: list[dict], open_leads: list[dict]) -> list[str]:
    """Counts from the contact lookup, once it has run (else nothing, so the
    email reads as before). Counts only, never a contact."""
    from . import leadsheet

    if not leadsheet.contact_checked(leads + open_leads):
        return []
    reachable = sum(1 for lead in leads if lead.get("contact_status") == "reachable")
    newly = sum(1 for lead in leads if lead.get("newly_reachable"))
    waiting = len(leadsheet.waiting_rows(leads, open_leads))
    by_search = sum(1 for lead in leads if lead.get("contact_status") == "reachable"
                    and lead.get("instagram_by_search"))
    lines = [f"Reachable today (verified contact): {reachable}",
             f"Newly reachable (contact found on a recheck): {newly}",
             f"Waiting on contact: {waiting}, on the {leadsheet.WAITING_TAB} tab."]
    if by_search:  # only once the Instagram web search has found one
        lines.insert(2, f"Instagram found by search: {by_search}")
    return lines


def _plan_text(plan: list[dict]) -> list[str]:
    """The plan as plain text lines, one block per venue."""
    from . import outreach

    if not plan:
        return [outreach.EMPTY_PLAN]
    unit = "venue" if len(plan) == 1 else "venues"
    new = sum(1 for item in plan if item.get("new_today"))
    lines = [f"{outreach.PLAN_TITLE}: {len(plan)} {unit} to reach ({new} new today), best "
             "first. Each stays here until you mark it. Send each one yourself."]
    for item in plan:
        lines += ["", "-" * 40, f"{item['order']}. {item['header']}", "Why reach out:"]
        lines += [f"- {b}" for b in item["why"]]
        lines.append(f"How: {item['how']}")
        if item["second"]:
            lines.append(f"Second best way: {item['second']}")
        if item["contact_person"]:
            lines.append(f"Contact person on the filing: {item['contact_person']}")
        lines += [f"Opener ({outreach.CHANNEL_TEXT[item['channel']]}):", "", item["opener"]]
    return lines


def _plan_html(plan: list[dict]) -> str:
    """The plan as HTML: the contact is a link, the opener a copyable block."""
    from . import outreach

    e = html.escape
    if not plan:
        return f"<p><b>{e(outreach.EMPTY_PLAN)}</b></p>"
    unit = "venue" if len(plan) == 1 else "venues"
    out = [f"<h3 style=\"margin:24px 0 8px;\">{e(outreach.PLAN_TITLE)}: {len(plan)} new "
           f"{unit} to reach</h3><p>Best first. Send each one yourself.</p>"]
    for item in plan:
        contact = e(item["contact"])
        url = item.get("contact_url") or ""
        if url.startswith(("https://", "http://", "mailto:", "tel:")):
            contact = f'<a href="{e(url, quote=True)}">{contact}</a>'
        how = e(item["method"]) + (f": {contact}" if item["contact"] else "")
        if item["confidence"]:
            how += f" ({e(item['confidence'])})"
        out.append(
            '<div style="border-top:1px solid #ddd;padding:12px 0;">'
            f"<p style=\"margin:0 0 6px;\"><b>{item['order']}. {e(item['header'])}</b></p>"
            "<p style=\"margin:0;\">Why reach out:</p><ul style=\"margin:4px 0 8px;\">"
            + "".join(f"<li>{e(b)}</li>" for b in item["why"]) + "</ul>"
            f"<p style=\"margin:0;\">How: {how}"
            + (f"<br>Second best way: {e(item['second'])}" if item["second"] else "")
            + (f"<br>Contact person on the filing: {e(item['contact_person'])}"
               if item["contact_person"] else "")
            + f"</p><p style=\"margin:8px 0 4px;\">Opener "
              f"({e(outreach.CHANNEL_TEXT[item['channel']])}):</p>"
            '<pre style="white-space:pre-wrap;font-family:Arial,Helvetica,sans-serif;'
            'font-size:14px;background:#f4f4f5;padding:10px;margin:0;">'
            f"{e(item['opener'])}</pre></div>")
    return "".join(out)


# ---------------------------------------------------------------------------
# Outreach status: every venue the team has reached, from the board snapshot
# ---------------------------------------------------------------------------

BOARD_TITLE = "License pipeline outreach: who we reached and where each venue stands"
BOARD_LIMIT = 60          # venues listed; the rest are counted
BOARD_STALE_HOURS = 30    # older snapshot: say when it was last synced
FOLLOW_GAPS = (3, 4, 7)   # days before follow-up 1, 2 and 3, as on the board
BOARD_TZ = "America/Chicago"
CHANNEL_NAME = {"dm": "Instagram DM", "facebook": "Facebook", "email": "Email",
                "call": "Call", "text": "Text"}
REPLY_NAME = {"interested": "Interested", "not_now": "Not now",
              "not_interested": "Not interested", "referred": "Sent us to someone else"}


def _local_day(ts) -> date | None:
    if not ts:
        return None
    if isinstance(ts, str):
        ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    from zoneinfo import ZoneInfo
    return ts.astimezone(ZoneInfo(BOARD_TZ)).date()


def _short(d: date | None) -> str:
    return f"{d:%b} {d.day}" if d else ""


def _next_due(row: dict) -> date | None:
    """When a contacted venue is next due: the step someone set, else the
    next follow-up in the 3, 4 and 7 day sequence. None once all are sent."""
    if row.get("next_action_at"):
        return _local_day(row["next_action_at"])
    n = int(row.get("followups") or 0)
    last = _local_day(row.get("last_touch_at") or row.get("contacted_at"))
    if last is None or n >= len(FOLLOW_GAPS):
        return None
    return last + timedelta(days=FOLLOW_GAPS[n])


def board_groups(board: list[dict], today: date) -> dict:
    """Split the snapshot into the email's groups, each sorted."""
    def day(r, f):
        return _local_day(r.get(f)) or date.min
    won = sorted((r for r in board if r["status"] == "won"),
                 key=lambda r: day(r, "last_touch_at"), reverse=True)
    replied = sorted((r for r in board if r["status"] == "replied"),
                     key=lambda r: (r.get("reply_type") != "interested",
                                    -day(r, "contacted_at").toordinal()))
    waiting = sorted((r for r in board if r["status"] == "contacted"),
                     key=lambda r: (_next_due(r) or date.max, r["name"]))
    closed = [r for r in board if r["status"] in ("not_fit", "wrong_contact")]
    due = sum(1 for r in waiting if (_next_due(r) or date.max) <= today)
    return {"won": won, "replied": replied, "waiting": waiting, "closed": closed, "due": due}


def _board_line(r: dict, today: date) -> str:
    where = f"{r['name']}, {r['city']}" if r.get("city") else r["name"]
    bits = []
    if r["status"] == "replied":
        bits.append(REPLY_NAME.get(r.get("reply_type") or "interested", "Replied"))
    how = ", ".join(x for x in (CHANNEL_NAME.get(r.get("channel") or "", ""),
                                r.get("owner") or "") if x)
    if how:
        bits.append(how)
    reached = _short(_local_day(r.get("contacted_at")))
    n = int(r.get("followups") or 0)
    if reached:
        bits.append(f"reached {reached}" + (f", {n} follow-up{'s' if n != 1 else ''}"
                                            if n else ""))
    if r["status"] in ("contacted", "replied"):
        nxt = _next_due(r)
        if nxt:
            bits.append(("overdue since " if nxt < today else "due today" if nxt == today
                         else "next ") + (_short(nxt) if nxt != today else ""))
        elif r["status"] == "contacted":
            bits.append("all 3 follow-ups sent")
    line = f"{where}: " + ". ".join(b.strip() for b in bits if b.strip())
    if r.get("note"):
        note = " ".join(str(r["note"]).split())
        line += ". Note: " + (note if len(note) <= 160 else note[:160].rsplit(" ", 1)[0] + "...")
    return line


def _board_parts(board: list[dict], now: datetime):
    """(summary lines, [(group title, lines)], hidden count). Empty before the first sync."""
    if not board:
        return [], [], 0
    today = _local_day(now)
    g = board_groups(board, today)
    synced_ts = max((r.get("synced_at") for r in board if r.get("synced_at")), default=None)
    stale = synced_ts and (now - (synced_ts if not isinstance(synced_ts, str) else
                                  datetime.fromisoformat(synced_ts.replace("Z", "+00:00")))
                           ) > timedelta(hours=BOARD_STALE_HOURS)
    reached = len(g["won"]) + len(g["replied"]) + len(g["waiting"]) + len(g["closed"])
    summary = [f"{reached} license pipeline venue{'s' if reached != 1 else ''} reached so far. "
               f"{len(g['won'])} won, {len(g['replied'])} replied, {len(g['waiting'])} waiting "
               "on a reply" + (f" ({g['due']} due or overdue)" if g["due"] else "")
               + (f", {len(g['closed'])} closed" if g["closed"] else "") + "."]
    if stale:
        summary.append(f"From the board as of {_short(_local_day(synced_ts))}. "
                       "Anything marked since then is on the board.")
    groups, left = [], BOARD_LIMIT
    for title, rows in (("Won", g["won"]), ("Replied", g["replied"]),
                        ("Waiting on a reply, soonest due first", g["waiting"])):
        shown = rows[:max(left, 0)]
        left -= len(shown)
        if shown:
            groups.append((title, [_board_line(r, today) for r in shown]))
    hidden = len(g["won"]) + len(g["replied"]) + len(g["waiting"]) - (BOARD_LIMIT - max(left, 0))
    return summary, groups, max(hidden, 0)


def _board_text(board: list[dict], now: datetime) -> list[str]:
    summary, groups, hidden = _board_parts(board, now)
    if not summary:
        return []
    lines = ["", "-" * 40, BOARD_TITLE.upper(), *summary]
    for title, rows in groups:
        lines += ["", f"{title}:", *[f"- {x}" for x in rows]]
    if hidden:
        lines.append(f"And {hidden} more on the board.")
    return lines


def _board_html(board: list[dict], now: datetime) -> str:
    summary, groups, hidden = _board_parts(board, now)
    if not summary:
        return ""
    e = html.escape
    out = [f"<h3 style=\"margin:24px 0 8px;\">{e(BOARD_TITLE)}</h3>",
           "<p>" + "<br>".join(e(x) for x in summary) + "</p>"]
    for title, rows in groups:
        out.append(f"<p style=\"margin:12px 0 4px;\"><b>{e(title)}</b></p>"
                   "<ul style=\"margin:0 0 8px;\">" + "".join(f"<li>{e(x)}</li>" for x in rows)
                   + "</ul>")
    if hidden:
        out.append(f"<p>{e(f'And {hidden} more on the board.')}</p>")
    return "".join(out)


# ---------------------------------------------------------------------------
# Compose
# ---------------------------------------------------------------------------

def compose(data: dict, day: date, *, sender: str, recipients: list[str]) -> EmailMessage:
    """Build the daily email. Pure apart from the XLSX builder call: no
    database, no network. The body holds counts and, once the contact
    lookup has run, the day's outreach plan (venue names, contacts and
    openers; the email goes only to the owner)."""
    from . import feedback, leadsheet, outreach  # lazy: keeps cli -> notify one-way

    leads = list(data.get("leads") or [])
    sources = list(data.get("sources") or [])
    label = _day_label(day)
    total = len(leads)
    count_a = sum(1 for lead in leads if _priority_of(lead) == "A")
    count_b = sum(1 for lead in leads if _priority_of(lead) == "B")
    count_c = sum(1 for lead in leads if _priority_of(lead) == "C")
    count_hot = sum(1 for lead in leads if lead.get("hot"))
    count_existing = sum(1 for lead in leads if leadsheet.is_existing(lead))
    existing_line = (f"Existing venues (new owner or adding a permit): {count_existing}, "
                     "on the Existing venues tab." if count_existing else None)
    contact_lines = _contact_lines(leads, list(data.get("open_leads") or []))
    contact_lines += feedback.results_lines(list(data.get("outcomes") or []))
    with_plan = leadsheet.contact_checked(leads + list(data.get("open_leads") or []))
    plan = (outreach.build_plan(leads, list(data.get("open_leads") or []))
            if with_plan else [])
    plan_text = [""] + _plan_text(plan) if with_plan else []
    now = data.get("now") or datetime.now(timezone.utc)
    board_text = _board_text(list(data.get("board") or []), now)
    board_html = _board_html(list(data.get("board") or []), now)
    failed = len(failed_sources(sources))

    if total == 0:
        subject = f"Nightlife leads for {label}: no new leads"
    else:
        subject = f"Nightlife leads for {label}: {total} new ({count_a} A"
        subject += f", {count_hot} hot)" if count_hot else ")"
    if failed == 1:
        subject += " (1 source needs attention)"
    elif failed > 1:
        subject += f" ({failed} sources need attention)"

    # A failed source goes first so a long plan cannot bury it; a clean day
    # keeps its one health line at the bottom.
    failed_line = _failed_line(sources)
    source_line = _source_summary(sources)
    top = [failed_line, ""] if failed_line else []
    bottom = ["", source_line] if source_line else []

    # ---- plain text ----
    if total == 0:
        text_lines = [*top, "No new leads today.",
                      *(["", *contact_lines] if contact_lines else []),
                      *board_text, *plan_text, *bottom, "", FOOTER]
    else:
        market_text = ", ".join(f"{name} {n}" for name, n in _markets_sorted(leads))
        text_lines = [
            *top,
            f"{total} new nightlife leads today. They are in the attached spreadsheet.",
            "",
            f"Hot (best fit, call first): {count_hot}",
            f"Nightclubs, lounges and ticketed venues (A): {count_a}",
            f"Bars and event venues (B): {count_b}",
            f"Restaurants (C): {count_c}",
            *([existing_line] if existing_line else []),
            *contact_lines,
            "",
            f"By market: {market_text}",
            *board_text,
            *plan_text,
            *bottom,
            "",
            FOOTER,
        ]
    plain = "\n".join(text_lines)

    # ---- HTML (same content, inline styles, no links or external resources) ----
    e = html.escape
    h = ['<html><body style="font-family:Arial,Helvetica,sans-serif;'
         'font-size:14px;line-height:1.5;color:#222;max-width:640px;">']
    if failed_line:
        h.append(f'<p style="color:#a40000;"><strong>{e(failed_line)}</strong></p>')
    if total == 0:
        h.append(f"<p>{e('No new leads today.')}</p>")
        if contact_lines:
            h.append("<p>" + "<br>".join(e(line) for line in contact_lines) + "</p>")
    else:
        h.append(f"<p>{e(text_lines[len(top)])}</p>")
        h.append(f"<p>{e(f'Hot (best fit, call first): {count_hot}')}<br>"
                 f"{e(f'Nightclubs, lounges and ticketed venues (A): {count_a}')}<br>"
                 f"{e(f'Bars and event venues (B): {count_b}')}<br>"
                 f"{e(f'Restaurants (C): {count_c}')}"
                 + (f"<br>{e(existing_line)}" if existing_line else "")
                 + "".join(f"<br>{e(line)}" for line in contact_lines) + "</p>")
        h.append(f"<p>{e(f'By market: {market_text}')}</p>")
    h.append(board_html)
    if with_plan:
        h.append(_plan_html(plan))
    if source_line:
        h.append(f"<p>{e(source_line)}</p>")
    h.append(f"<p>{e(FOOTER)}</p>")
    h.append("</body></html>")
    body_html = "".join(h)

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)
    msg.set_content(plain)
    msg.add_alternative(body_html, subtype="html")
    if total:
        payload = leadsheet.build_workbook(leads, data.get("open_leads"),
                                           outcomes=data.get("outcomes"))
        maintype, _, subtype = leadsheet.XLSX_MIME.partition("/")
        if not maintype or not subtype:
            maintype, subtype = "application", "octet-stream"
        msg.add_attachment(payload, maintype=maintype, subtype=subtype,
                           filename=f"nightlife-leads-{day.isoformat()}.xlsx")
    return msg


# ---------------------------------------------------------------------------
# Send
# ---------------------------------------------------------------------------

def send(msg: EmailMessage) -> None:
    """Send a composed message using SMTP settings from the environment.

    Port 465 uses SMTP_SSL, anything else uses STARTTLS. Raises NotifyError
    whose message carries only the error type name, never values.
    """
    host = os.environ.get("SMTP_HOST", "").strip()
    port_raw = os.environ.get("SMTP_PORT", "").strip() or "587"
    username = os.environ.get("SMTP_USERNAME", "")
    password = os.environ.get("SMTP_PASSWORD", "")
    try:
        if not host:
            raise NotifyError("email not configured (SMTP_HOST)")
        try:
            port = int(port_raw)
        except ValueError as exc:
            raise NotifyError(f"email failed ({type(exc).__name__})") from exc
        if port == 465:
            server = smtplib.SMTP_SSL(host, port, timeout=60)
        else:
            server = smtplib.SMTP(host, port, timeout=60)
        with server:
            if port != 465:
                server.starttls()
            if username:
                server.login(username, password)
            server.send_message(msg)
    except NotifyError:
        raise
    except Exception as exc:  # noqa: BLE001 - report type only, values stay private
        raise NotifyError(f"email failed ({type(exc).__name__})") from exc


# ---------------------------------------------------------------------------
# Preview
# ---------------------------------------------------------------------------

def write_preview(msg: EmailMessage, out_dir) -> list:
    """Write preview.html, preview.txt, the attachment file (if any) and
    message.eml into out_dir. Returns the list of written paths."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    plain_part = msg.get_body(preferencelist=("plain",))
    html_part = msg.get_body(preferencelist=("html",))
    attachments = list(msg.iter_attachments())

    preview_txt = out / "preview.txt"
    preview_txt.write_text(plain_part.get_content() if plain_part else "", encoding="utf-8")
    preview_html = out / "preview.html"
    preview_html.write_text(html_part.get_content() if html_part else "", encoding="utf-8")

    written = [preview_html, preview_txt]
    for part in attachments:
        name = part.get_filename() or "attachment.bin"
        target = out / Path(name).name
        payload = part.get_content()
        if isinstance(payload, str):
            target.write_text(payload, encoding="utf-8")
        else:
            target.write_bytes(bytes(payload))
        written.append(target)
    eml = out / "message.eml"
    eml.write_bytes(msg.as_bytes())
    written.append(eml)
    return written
