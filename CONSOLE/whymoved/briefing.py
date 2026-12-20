"""The scheduled briefing: what moved in the last week and why, which numbers are stale, which targets were missed.

One briefing per day (a unique date), so the scheduler can call `deliver` as often as it likes. Delivery is SMTP with
capped retries; a failure is recorded on the briefing and retried on the scheduler's next pass, up to MAX_ATTEMPTS,
and the briefing is readable in the API whatever happened to the email.
"""

from __future__ import annotations

import datetime as dt
import html
import logging
import smtplib
import time
from email.message import EmailMessage
from typing import Any

import psycopg

from whymoved import engine, narrate
from whymoved.config import Settings, log, warn

logger = logging.getLogger("whymoved.briefing")

LOOKBACK = dt.timedelta(days=7)
MAX_ATTEMPTS = 5
SEND_DELAYS = (1.0, 3.0)


def freshness(metric: dict[str, Any], latest: dt.date | None, now: dt.datetime) -> dict[str, Any]:
    """How old the newest period is, measured from the end of that period, against the metric's own allowance."""
    if latest is None:
        return {"latest_period": None, "age_hours": None, "stale": True}
    end = latest + dt.timedelta(days=7 if metric["grain"] == "week" else 1)
    age = (now - dt.datetime.combine(end, dt.time(), dt.UTC)).total_seconds() / 3600
    return {"latest_period": latest, "age_hours": round(max(age, 0.0), 1), "stale": age > metric["freshness_hours"]}


def compose(conn: psycopg.Connection[Any], settings: Settings, for_date: dt.date) -> tuple[str, str, str]:
    now = dt.datetime.now(dt.UTC)
    metrics = engine.active_metrics(conn)
    latest = {
        r["metric"]: r
        for r in conn.execute(
            "SELECT DISTINCT ON (metric) metric, period, value FROM metric_point ORDER BY metric, period DESC"
        )
    }
    changes = conn.execute(
        """
        SELECT c.id, c.metric FROM change c JOIN metric m ON m.name = c.metric AND m.retired_at IS NULL
        WHERE c.significant AND c.period >= %s AND c.period < %s ORDER BY abs(ln(c.actual / c.expected)) DESC LIMIT 12
        """,
        [for_date - LOOKBACK, for_date],
    ).fetchall()
    stale, missed = [], []
    for m in metrics:
        last = latest.get(m["name"])
        f = freshness(m, last["period"] if last else None, now)
        if f["stale"]:
            age = "never loaded" if not last else f"{f['age_hours'] / 24:.0f} days old"
            newest = "missing" if not last else narrate.day(last["period"])
            stale.append(f"{m['title']}: newest data is {newest}, {age} (allowed {m['freshness_hours']} h)")
        if last and m["target"] is not None:
            met = last["value"] >= m["target"] if m["target_kind"] == "at_least" else last["value"] <= m["target"]
            if not met:
                missed.append(f"{m['title']}: {narrate.amount(float(last['value']), m['unit'])} against a target of "
                              f"{'at least' if m['target_kind'] == 'at_least' else 'at most'} {narrate.amount(float(m['target']), m['unit'])}")  # fmt: skip

    items = []
    for c in changes:
        ctx = engine.narrative_context(conn, c["id"])
        if ctx:
            items.append((ctx, c["id"]))
    subject = f"What moved, week to {narrate.day(for_date - dt.timedelta(days=1))}: " + (
        f"{len(items)} significant change{'s' if len(items) != 1 else ''}" if items else "nothing significant"
    )
    text = [subject, ""]
    body = [f"<h1>{html.escape(subject)}</h1>"]
    if items:
        for ctx, cid in items:
            link = f"{settings.public_url}/#/change/{cid}"
            text += [
                f"* {ctx.title}, {narrate.when(ctx.period, ctx.grain)}: {narrate.headline(ctx)}",
                f"  {narrate.narrative(ctx)}",
                f"  {link}",
                "",
            ]
            body.append(f"<h2>{html.escape(ctx.title)}, {html.escape(narrate.when(ctx.period, ctx.grain))}: {html.escape(narrate.headline(ctx))}</h2>"
                        f"<p>{html.escape(narrate.narrative(ctx))}</p><p><a href=\"{html.escape(link)}\">See what moved it</a></p>")  # fmt: skip
    else:
        text += ["No metric moved beyond its normal range in the last seven days.", ""]
        body.append("<p>No metric moved beyond its normal range in the last seven days.</p>")
    for heading, lines in (("Stale data", stale), ("Targets missed", missed)):
        if lines:
            text += [heading, *[f"* {line}" for line in lines], ""]
            body.append(
                f"<h2>{heading}</h2><ul>" + "".join(f"<li>{html.escape(line)}</li>" for line in lines) + "</ul>"
            )
    text.append(f"Console: {settings.public_url}")
    body.append(f'<p><a href="{html.escape(settings.public_url)}">Open the console</a></p>')
    return subject, "\n".join(text), "\n".join(body)


def send(settings: Settings, subject: str, text: str, body_html: str, recipients: list[str]) -> None:
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, settings.smtp_from, ", ".join(recipients)
    msg.set_content(text)
    msg.add_alternative(f"<!doctype html><html><body>{body_html}</body></html>", subtype="html")
    for attempt, delay in enumerate((*SEND_DELAYS, None), start=1):
        try:
            with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10) as smtp:
                if settings.smtp_starttls:
                    smtp.starttls()
                if settings.smtp_user:
                    smtp.login(settings.smtp_user, settings.smtp_password)
                smtp.send_message(msg)
                return
        except (OSError, smtplib.SMTPException) as exc:
            if delay is None:
                raise
            warn(
                logger,
                "smtp failed, retrying",
                attempt=attempt,
                error=f"{type(exc).__name__}: {exc}"[:200],
                retry_in_seconds=delay,
            )
            time.sleep(delay)


def deliver(conn: psycopg.Connection[Any], settings: Settings, for_date: dt.date) -> dict[str, Any]:
    """Compose (once) and send today's briefing. Safe to call repeatedly: a sent briefing is never sent again."""
    row = conn.execute("SELECT * FROM briefing WHERE for_date = %s", [for_date]).fetchone()
    if row and row["status"] == "sent":
        return {"id": row["id"], "status": "sent", "already": True}
    if row and row["attempts"] >= MAX_ATTEMPTS:
        return {"id": row["id"], "status": row["status"], "gave_up": True}
    if row is None:
        subject, text, body = compose(conn, settings, for_date)
        row = conn.execute(
            "INSERT INTO briefing (for_date, status, subject, body_text, body_html, recipients) VALUES (%s, 'pending', %s, %s, %s, %s)"
            " ON CONFLICT (for_date) DO UPDATE SET for_date = EXCLUDED.for_date RETURNING *",
            [for_date, subject, text, body, list(settings.briefing_recipients)],
        ).fetchone()
        assert row is not None
    if not row["recipients"]:
        conn.execute(
            "UPDATE briefing SET last_error = %s WHERE id = %s",
            ["no recipients configured (WHYMOVED_BRIEFING_RECIPIENTS)", row["id"]],
        )
        return {"id": row["id"], "status": "pending", "error": "no recipients"}
    try:
        send(settings, row["subject"], row["body_text"], row["body_html"], row["recipients"])
    except (OSError, smtplib.SMTPException) as exc:
        error = f"{type(exc).__name__}: {exc}"[:500]
        conn.execute(
            "UPDATE briefing SET status = 'failed', attempts = attempts + 1, last_error = %s WHERE id = %s",
            [error, row["id"]],
        )
        warn(logger, "briefing not delivered", id=row["id"], error=error)
        return {"id": row["id"], "status": "failed", "error": error}
    conn.execute(
        "UPDATE briefing SET status = 'sent', attempts = attempts + 1, sent_at = now(), last_error = NULL WHERE id = %s",
        [row["id"]],
    )
    log(logger, "briefing sent", id=row["id"], recipients=len(row["recipients"]))
    return {"id": row["id"], "status": "sent"}
