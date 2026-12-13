"""Manual company-reply checker; Gmail reads only, private local history."""
from datetime import datetime, timedelta
import streamlit as st

from mcp_client import GmailMCPClient
from mail_errors import mail_error_message
from reply_checker import check_company_replies, load_replies


def render_reply_checker(root, store, companies, run_async, *, disabled=False):
    st.header("Company replies", anchor=False)
    st.caption("Check responses to your application emails without changing Pending, Drafted, Sent, or Failed statuses. Nothing is sent or marked read.")
    path = root / ".local" / "company-replies.json"
    try:
        state = load_replies(path)
    except (ValueError, OSError):
        st.error("Cannot read the saved reply history. Restore .local/company-replies.json before checking.")
        return
    candidates = {c.id: c for c in companies if c.status != "pending" and not c.needs_review}
    sent_ids = [identity for identity, company in candidates.items() if company.status == "sent"]
    locked = disabled or store.batch_lock.exists()
    if "reply_company_ids" in st.session_state:
        st.session_state.reply_company_ids = [identity for identity in st.session_state.reply_company_ids if identity in candidates]
    select_col, clear_col = st.columns(2)
    if select_col.button(f"Select all Sent companies ({len(sent_ids)})", key="reply_select_all_sent", disabled=locked or not sent_ids):
        st.session_state.reply_company_ids = sent_ids
    if clear_col.button("Clear selection", key="reply_clear_selection", disabled=locked):
        st.session_state.reply_company_ids = []
    chosen = st.multiselect("Companies to check for replies", list(candidates), key="reply_company_ids",
        disabled=locked,
        format_func=lambda identity: candidates[identity].company_name + " · " + candidates[identity].hr_email)
    st.caption(f"{len(chosen)} companies selected. Select all includes only Sent companies without unresolved operations. Large checks may take time; Gmail access remains read-only.")
    since = st.date_input("Application sent after", value=datetime.now().date() - timedelta(days=60),
                          max_value=datetime.now().date(), key="reply_since", disabled=disabled)
    st.caption("Choose a date before sending the applications. Up to 5 recent Sent applications per company are matched by thread, date, and the sending account. A recruiter may reply from a different address. Automated replies can also appear; review the message in Gmail.")
    if st.button("Check company replies", type="primary", disabled=disabled or not chosen or store.batch_lock.exists()):
        try:
            with st.spinner("Checking Sent applications and incoming replies…"):
                progress = st.progress(0, text="Finding matching Sent applications…")
                result = run_async(check_company_replies(store, GmailMCPClient(), [candidates[i] for i in chosen], since, path,
                    lambda done, total: progress.progress(done / total,
                        text=f"Sent applications checked: {done} / {total}. Reply search follows.")))
                progress.progress(1.0, text="Reply check complete")
            state = load_replies(path)
            st.success(f"Checked {result['checked']} companies; saved {result['new_replies']} new matching replies. No emails were sent.")
        except Exception as exc:
            st.error("Reply check stopped: " + mail_error_message(exc))
    if state.get("checked_at"):
        st.caption("Last reply check: " + state["checked_at"])
    if state.get("incomplete"):
        st.warning("The search reached a safety limit. Check fewer companies or review Gmail manually; no reply is not a definitive result.")
    if state.get("ambiguous"):
        st.warning(f"{state['ambiguous']} messages matched more than one contact and were not assigned. Review those threads in Gmail.")
    view = st.selectbox("Reply results", ["Latest check", "Saved replies"], key="reply_results_view")
    rows = []
    if view == "Latest check":
        for number, check in enumerate(state.get("latest_checks", []), 1):
            reply = check["latest"] or {}
            rows.append({"#": number, "Company": check["company_name"], "HR email": check["hr_email"],
                "Result": check["result"], "Replies found": check["reply_count"], "Reply from": reply.get("sender", ""),
                "Reply date": reply.get("date", ""), "Subject": reply.get("subject", ""),
                "Gmail reply": "https://mail.google.com/mail/u/0/#all/" + reply["message_id"] if reply else None})
    else:
        for number, reply in enumerate(sorted(state["replies"].values(), key=lambda r: r["received_at"], reverse=True), 1):
            rows.append({"#": number, "Company": reply["company_name"], "HR email": reply["hr_email"],
                "Reply from": reply["sender"], "Reply date": reply["date"], "Subject": reply["subject"],
                "Application sent": reply["sent_at"], "Sending account": reply["sending_account"],
                "Gmail reply": "https://mail.google.com/mail/u/0/#all/" + reply["message_id"]})
    if rows:
        st.dataframe(rows, hide_index=True, width="stretch", column_config={
            "#": st.column_config.NumberColumn("#", format="%d", width="small"),
            "Gmail reply": st.column_config.LinkColumn("Gmail reply", display_text="Open reply")})
    else:
        st.info("No reply results to display yet. Choose companies and run the checker.")
    st.caption("No matching reply does not prove the company has not replied: changed subjects, different threads, CC-only replies, older applications, or another Gmail account may need manual review. Reply headers and links are saved locally; full email bodies are not stored.")
