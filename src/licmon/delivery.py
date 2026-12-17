"""Durable per-recipient reservation for the daily owner report."""
from __future__ import annotations

from copy import deepcopy
from datetime import date
from email.message import EmailMessage
from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile

from . import notify


def report_hash(msg: EmailMessage) -> str:
    """Hash rendered content, independent of MIME boundaries and ZIP timestamps."""
    digest = sha256()

    def add(data: bytes):
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)

    add(str(msg["Subject"]).encode())
    for part in msg.walk():
        if part.is_multipart():
            continue
        add(part.get_content_type().encode())
        add((part.get_filename() or "").encode())
        payload = part.get_payload(decode=True)
        if (part.get_filename() or "").endswith(".xlsx"):
            with ZipFile(BytesIO(payload)) as workbook:
                for name in sorted(workbook.namelist()):
                    if name == "docProps/core.xml":  # generated creation/modification times
                        continue
                    add(name.encode())
                    add(workbook.read(name))
        else:
            add(payload)
    return digest.hexdigest()


def deliver(conn, msg: EmailMessage, day: date, *, resend_id: str = "") -> int:
    """Use a dedicated connection. Commit before SMTP, including for a resend.

    An interrupted attempt may have reached SMTP. Leave the reservation in
    place so an automatic retry cannot send it again. A new manual dispatch
    can opt in to one more attempt per recipient.
    """
    content = report_hash(msg)
    sent = 0
    for address in msg["To"].addresses:
        recipient = sha256(address.addr_spec.strip().casefold().encode()).hexdigest()
        key = (recipient, day, content)
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO daily_email_claims (recipient_hash, report_day, content_hash)
                   VALUES (%s, %s, %s) ON CONFLICT DO NOTHING RETURNING 1""", key)
            claimed = cur.fetchone()
            if resend_id:
                cur.execute(
                    """INSERT INTO daily_email_claims
                       (recipient_hash, report_day, content_hash, attempt)
                       VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING 1""",
                    (*key, resend_id))
                claimed = cur.fetchone()
        conn.commit()
        if not claimed:
            continue
        single = deepcopy(msg)
        single.replace_header("To", str(address))
        notify.send(single)
        conn.execute(
            """UPDATE daily_email_claims SET sent_at = now()
               WHERE recipient_hash = %s AND report_day = %s AND content_hash = %s
               AND attempt = %s""", (*key, resend_id))
        conn.commit()
        sent += 1
    return sent
