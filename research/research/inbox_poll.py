"""Read new mail in the sending mailbox (emma@) and hand it to the n8n workflow "BP · 4 Inbox".

Why not the n8n IMAP trigger: TransIP closes an IMAP connection after 30 s without client traffic, also during IDLE
(tested 21 Nov 2026). n8n's IMAP library refreshes IDLE only every 5 min, so the trigger died every 30 s.
This poller connects, reads the messages with a UID above the last one seen, posts them to the Inbox webhook and
logs out. Messages are read with BODY.PEEK, so they stay unread in the mailbox.

State (last UID + UIDVALIDITY) lives in the database: config key 'inbox_state'. The UID only moves forward after
n8n answered 200, so a failed post is retried on the next run.

Runs every 5 min on GitHub Actions (runner/.github/workflows/inbox.yml); locally:
    python -m research.inbox_poll [--dry-run]
Env: IMAP_HOST, IMAP_USER, IMAP_PASSWORD, INBOX_WEBHOOK_URL, INBOX_WEBHOOK_KEY, DATABASE_URL.
Logs print counts only (the runner repo is public).
"""
import argparse
import email
import html as html_lib
import email.policy
import email.utils
import imaplib
import json
import os
import re
import sys
import urllib.error
import urllib.request

from . import config, db

MAX_PER_RUN = 50                 # one run never posts more than this; the rest waits for the next run
MAX_TEXT = 60000                 # characters of text / html kept per message


def _env(k, default=""):
    v = os.environ.get(k, default)
    if not v:
        raise SystemExit(f"{k} missing")
    return v


def _addr(value):
    """'Name <a@b.c>, x@y.z' -> mailparser-like {text, value:[{address, name}]} (what classifyInbound expects)."""
    pairs = email.utils.getaddresses([str(value or "")])
    return {"text": str(value or ""), "value": [{"address": a, "name": n} for n, a in pairs if a]}


def _body(msg):
    text, html = "", ""
    for part in msg.walk():
        if part.is_multipart() or part.get_content_disposition() == "attachment":
            continue
        ctype = part.get_content_type()
        if ctype not in ("text/plain", "text/html", "message/delivery-status"):
            continue
        try:
            payload = part.get_content()
        except Exception:
            raw = part.get_payload(decode=True) or b""
            payload = raw.decode(part.get_content_charset() or "utf-8", "replace")
        if not isinstance(payload, str):
            payload = str(payload)
        if ctype == "text/html":
            html += payload
        else:
            text += payload + "\n"
    if not text and html:
        text = html_text(html)
    return text[:MAX_TEXT], html[:MAX_TEXT]


def html_text(html: str) -> str:
    """HTML-only mail as plain text that keeps its lines (8 Dec 2026: Apple Mail replies came out as one line with
    &lt; in it, so the quoted part could not be cut). Quoted parts (<blockquote>) get "> " like a text reply."""
    h = re.sub(r"(?is)<(style|script|head)\b.*?</\1>", " ", html)
    h = re.sub(r"(?is)<blockquote\b.*?</blockquote>", lambda m: "\n" + "\n".join(
        "> " + l for l in html_text(m.group(0)[m.group(0).find(">") + 1:-len("</blockquote>")]).split("\n")) + "\n", h)
    h = re.sub(r"(?i)<br\s*/?>|</(p|div|li|tr|h\d)>", "\n", h)
    h = html_lib.unescape(re.sub(r"<[^>]+>", " ", h)).replace("\ufeff", "")
    lines = [re.sub(r"[ \t\xa0]+", " ", l).strip() for l in h.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def parse(raw: bytes) -> dict:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    text, html = _body(msg)
    headers = {}
    for k, v in msg.items():
        k = k.lower()
        headers[k] = headers[k] + " " + str(v) if k in headers else str(v)
    return {
        "from": _addr(msg.get("From")),
        "to": _addr(msg.get("To")),
        "subject": str(msg.get("Subject") or ""),
        "messageId": str(msg.get("Message-ID") or ""),
        "inReplyTo": str(msg.get("In-Reply-To") or ""),
        "references": str(msg.get("References") or ""),
        "date": str(msg.get("Date") or ""),
        "headers": headers,
        "text": text,
        "html": html,
    }


def load_state(c):
    row = c.execute("select value from config where tenant_id=%s and key='inbox_state'", (config.TENANT,)).fetchone()
    return row["value"] if row else {}


def save_state(c, st):
    c.execute("insert into config(tenant_id,key,value) values (%s,'inbox_state',%s) on conflict (tenant_id,key) "
              "do update set value=excluded.value, updated_at=now()", (config.TENANT, json.dumps(st)))
    c.commit()


def post(messages):
    req = urllib.request.Request(_env("INBOX_WEBHOOK_URL"), method="POST",
                                 data=json.dumps({"messages": messages}).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "curl/8.7.1",
                                          "X-BP-Key": _env("INBOX_WEBHOOK_KEY")})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            if r.status != 200:
                raise RuntimeError(f"webhook answered {r.status}")
    except urllib.error.HTTPError as e:
        # public log: say who refused (n8n key check or Cloudflare), never the body itself
        body = e.read(2000).decode("utf-8", "replace")
        who = ("n8n: wrong key" if "Authorization data is wrong" in body else
               "cloudflare" if "cloudflare" in body.lower() or e.headers.get("cf-mitigated") else "unknown")
        msg = f"inbox: webhook answered {e.code} ({who}, cf-ray {e.headers.get('cf-ray', '-')})"
        if who == "cloudflare":
            # Cloudflare blocks GitHub runners (23 Nov 2026, WAF skip rule asked from the n8n host owner).
            # Warn instead of failing so GitHub stops sending failure emails every 5 min. State does not move,
            # so the same mail is posted again on the next run once the block is lifted.
            print(f"::warning::{msg}; mail kept for the next run")
            return False
        raise SystemExit(msg)
    return True


SENT_NAMES = ("Sent", "INBOX.Sent", "Sent Items", "Sent Messages", "Verzonden", "INBOX.Verzonden")


def sent_folder(m):
    """The mailbox's Sent folder: the one flagged \\Sent, else a usual name. None if there is none."""
    typ, rows = m.list()
    names = []
    for r in rows or []:
        line = r.decode("utf-8", "replace") if isinstance(r, bytes) else str(r)
        mm = re.match(r'\((?P<flags>[^)]*)\) "?[^"\s]*"? (?P<name>.+)$', line)
        if not mm:
            continue
        name = mm.group("name").strip().strip('"')
        if "\\sent" in mm.group("flags").lower():
            return name
        names.append(name)
    return next((n for n in SENT_NAMES if n in names), None)


def recipients(raw_headers: bytes, own: str) -> list:
    """To + Cc addresses of a sent message, without our own address."""
    msg = email.message_from_bytes(raw_headers, policy=email.policy.compat32)
    pairs = email.utils.getaddresses([str(msg.get("To") or ""), str(msg.get("Cc") or "")])
    out = []
    for _, a in pairs:
        a = a.strip().lower()
        if a and "@" in a and a != own.lower() and a not in out:
            out.append(a)
    return out


def scan_sent(m, c, st, dry=False):
    """Mail in the Sent folder was written by hand (n8n sends over SMTP, which keeps no copy there). Every recipient
    that got a cold email: follow-ups stop (bp_manual_reply, Louai 8 Dec 2026). Talks to the database directly, so a
    Cloudflare block of the n8n webhook does not stop it. Returns the new state keys."""
    folder = sent_folder(m)
    if not folder:
        return {}
    typ, _ = m.select('"%s"' % folder, readonly=True)
    if typ != "OK":
        return {}
    validity = int((m.response("UIDVALIDITY")[1] or [b"0"])[0])
    last = int(st.get("sent_uid", 0)) if int(st.get("sent_validity", 0)) == validity else 0
    typ, data = m.uid("search", None, f"UID {last + 1}:*")
    uids = sorted(int(u) for u in (data[0] or b"").split() if int(u) > last)[:200]
    own, matched = os.environ.get("IMAP_USER", ""), 0
    for uid in uids:
        typ, d = m.uid("fetch", str(uid), "(BODY.PEEK[HEADER.FIELDS (TO CC SUBJECT DATE)])")
        raw = next((x[1] for x in d if isinstance(x, tuple)), None)
        if not raw:
            continue
        subj = str(email.message_from_bytes(raw, policy=email.policy.default).get("Subject") or "")[:200]
        for a in recipients(raw, own):
            if dry:
                continue
            r = c.execute("select bp_manual_reply(%s, %s, %s) r",
                          (config.TENANT, a, json.dumps({"subject": subj, "sent_uid": uid}))).fetchone()["r"]
            matched += 1 if r.get("matched") else 0
    if not dry:
        c.commit()
    print(f"sent folder: {len(uids)} new message(s), {matched} to known shops{' (dry run)' if dry else ''}")
    return {"sent_validity": validity, "sent_uid": uids[-1]} if uids else {}


def run(dry=False):
    m = imaplib.IMAP4_SSL(os.environ.get("IMAP_HOST", "imap.transip.email"), 993, timeout=60)
    m.login(_env("IMAP_USER"), _env("IMAP_PASSWORD"))
    typ, _ = m.select("INBOX", readonly=True)
    if typ != "OK":
        raise SystemExit("cannot open INBOX")
    validity = int((m.response("UIDVALIDITY")[1] or [b"0"])[0])
    with db.conn() as c:
        st = load_state(c)
        try:
            sent_st = scan_sent(m, c, st, dry)
        except Exception as e:                       # never let the Sent check block the inbox
            print("::warning::sent folder check failed:", type(e).__name__)
            c.rollback()
            sent_st = {}
        if sent_st and not dry:
            st = {**st, **sent_st}
            save_state(c, st)
        m.select("INBOX", readonly=True)
        last = int(st.get("last_uid", 0)) if int(st.get("uidvalidity", 0)) == validity else 0
        typ, data = m.uid("search", None, f"UID {last + 1}:*")
        uids = sorted(int(u) for u in (data[0] or b"").split() if int(u) > last)[:MAX_PER_RUN]
        msgs = []
        for uid in uids:
            typ, d = m.uid("fetch", str(uid), "(BODY.PEEK[])")
            raw = next((x[1] for x in d if isinstance(x, tuple)), None)
            if raw:
                msgs.append({"uid": uid, **parse(raw)})
        if msgs and not dry and not post(msgs):
            m.logout()
            return
        if uids and not dry:
            save_state(c, {**st, "uidvalidity": validity, "last_uid": uids[-1]})
    m.logout()
    print(f"inbox: {len(uids)} new message(s){' (dry run, nothing posted)' if dry else ''}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    try:
        run(a.dry_run)
    except imaplib.IMAP4.error as e:
        print("inbox: IMAP error", type(e).__name__)
        sys.exit(1)
