"""Read-only Gmail reply discovery; application/delivery statuses stay unchanged."""
import json
import re
from email.utils import getaddresses

from core import SUBJECT, QueueConflict, atomic_text, exclusive_lock
from delivery_reports import mail_date, selected_notice_ids, split_message, utcnow


def load_replies(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"checks": {}, "replies": {}}


def reply_matches(text, sent):
    """Same application thread, newer date, inbound to the actual sending account."""
    headers, _ = split_message(text)
    senders = getaddresses([headers.get("From", "")])
    original_senders = getaddresses([sent.get("sender", "")])
    if len(senders) != 1 or len(original_senders) != 1:
        return False
    sender, account = senders[0][1].casefold(), original_senders[0][1].casefold()
    if "@" not in sender or "@" not in account or sender == account:
        return False
    if re.fullmatch(r"(?:mailer-daemon|postmaster)(?:[+\w.-]*)", sender.split("@")[0], re.I):
        return False
    recipients = {address.casefold() for _, address in getaddresses([headers.get("To", "")])}
    received, submitted = mail_date(headers.get("Date", "")), mail_date(sent.get("date", ""))
    subject = re.sub(r"^(?:(?:re|fw|fwd):\s*)+", "", headers.get("Subject", ""), flags=re.I).strip()
    return (bool(sent.get("thread_id")) and headers.get("Thread ID") == sent["thread_id"]
            and account in recipients and received is not None and submitted is not None
            and received >= submitted and subject.casefold() == SUBJECT.casefold())


async def check_company_replies(store, client, companies, since, path, progress=lambda *_: None):
    if not companies or len(companies) > 10000 or len({c.id for c in companies}) != len(companies):
        raise ValueError("Choose 1–10,000 different companies per reply check")
    if any(c.status == "pending" or c.needs_review for c in companies):
        raise ValueError("Choose Sent, Drafted, or Failed companies without unresolved operations")
    path.parent.mkdir(parents=True, exist_ok=True)
    with exclusive_lock(path.with_suffix(".scan.lock")):
        if store.batch_lock.exists():
            raise ValueError("Wait for the application batch to finish before checking replies")
        sent_by_company, detected, ambiguous, ambiguous_companies = {}, {}, 0, set()
        async with client.connect() as connection:
            for index, company in enumerate(companies, 1):
                sent_by_company[company.id] = await connection.find_sent(company.hr_email, since)
                progress(index, len(companies))
            ids, incomplete = await selected_notice_ids(connection, sent_by_company,
                query_filter=f'-in:sent -in:drafts -from:mailer-daemon -from:postmaster subject:"{SUBJECT}"')
            for identity in ids:
                text = await connection.read_tool("read_email", {"messageId": identity})
                matched = {}
                for company in companies:
                    messages = [sent for sent in sent_by_company[company.id] if reply_matches(text, sent)]
                    if messages:
                        matched[company.id] = max(messages, key=lambda sent: mail_date(sent["date"]))
                if len(matched) > 1:
                    ambiguous += 1
                    ambiguous_companies.update(matched)
                    continue
                if not matched:
                    continue
                company_id, sent = next(iter(matched.items()))
                company = next(c for c in companies if c.id == company_id)
                headers, _ = split_message(text)
                detected[identity] = {"message_id": identity, "company_id": company_id,
                    "company_name": company.company_name, "hr_email": company.hr_email,
                    "sender": headers["From"], "subject": headers["Subject"], "date": headers["Date"],
                    "received_at": mail_date(headers["Date"]).isoformat(), "sent_at": sent["date"],
                    "sending_account": sent["sender"], "thread_id": sent["thread_id"]}
        current = {c.id: c for c in store.load()}
        if any(current.get(c.id) != c for c in companies):
            raise QueueConflict("A checked company changed; run the reply check again")
        checked_at, checks = utcnow().isoformat(), []
        for company in companies:
            replies = [r for r in detected.values() if r["company_id"] == company.id]
            latest = max(replies, key=lambda r: r["received_at"]) if replies else None
            result = ("Reply found (may be automated)" if replies else "Ambiguous shared thread — review Gmail"
                      if company.id in ambiguous_companies else "No matching Sent application found"
                      if not sent_by_company[company.id] else "Incomplete — review Gmail" if incomplete
                      else "No matching reply found in checked threads")
            checks.append({"company_id": company.id, "company_name": company.company_name,
                "hr_email": company.hr_email, "result": result, "reply_count": len(replies),
                "latest": latest, "checked_at": checked_at})
        with exclusive_lock(path.with_suffix(".write.lock")):
            state = load_replies(path)
            new_count = sum(identity not in state["replies"] for identity in detected)
            state["replies"].update(detected)
            state["checks"].update({check["company_id"]: check for check in checks})
            state.update(latest_checks=checks, checked_at=checked_at, incomplete=incomplete, ambiguous=ambiguous)
            atomic_text(path, json.dumps(state, indent=2, ensure_ascii=False) + "\n")
        return {"checked": len(checks), "new_replies": new_count, "incomplete": incomplete, "ambiguous": ambiguous}
