# Support process

How the tech team helps schools during the pilot. Keep notes short and factual.

**Last reviewed:** 28 November 2026 (Asia/Calcutta)  
**Owner:** On-call tech team

## Channels and hours

| Channel | Use for | Hours |
| --- | --- | --- |
| Support email (`SUPPORT_EMAIL`) | School office tickets, written requests | `SUPPORT_HOURS` (env) |
| Phone / WhatsApp (school-agreed) | Urgent only — then open an email ticket | Same as urgent window below |
| Platform panel + Support API | Lookups while on a call | Anytime for on-call |

Parents contact the **school office** first. The tech team does not take routine parent tickets.

## Severity

| Level | Meaning | Examples | Response target |
| --- | --- | --- | --- |
| **Urgent** | Attendance day down, or a parent/teacher sees the **wrong child** | Login outage for a whole school; cross-child data on screen | Acknowledge **15 minutes** in hours; start fix immediately |
| **High** | Core office work blocked for one role | Import stuck; consent gate broken for many parents | Acknowledge **1 hour**; fix or workaround same day |
| **Normal** | Degraded or single-user issue | One lockout; question about CSV | Acknowledge **1 business day** |
| **Low** | Advice, pilot planning | Onboarding questions | Next planned check-in |

Quiet hours: urgent still gets a human; others wait until `SUPPORT_HOURS` unless the on-call agrees.

## Who is on call

- Keep a short rota (at least **two** named people) with phone numbers offline.
- The primary owns the ticket until handoff. Handoff in writing with the request id.
- Escalate to the second person if urgent and primary does not acknowledge in 15 minutes.

## Escalation

1. Confirm host/school slug and reproduce with Support API (`?school=`).
2. If wrong-child or cross-school suspicion: treat as a security incident — preserve logs, do not “quietly fix and delete”.
3. Notify the pilot owner and the school admin in writing.
4. For data export/deletion: only platform tech team, school-scoped, with the admin’s written request reference — see [privacy-and-legal-todo.md](privacy-and-legal-todo.md).

## Support API and request IDs

- Host: admin subdomain. Header: `Authorization: Bearer <personal token>`.
- Every call needs `?school=<slug>`. GET only. Every call is audited.
- Send or mint `X-Request-ID` and paste it into the ticket.
- Consent troubleshooting (counts only, no names):  
  `GET /api/support/v1/consent/?school=<slug>`  
  Optional `&section=<id>`.
- Full curls: [troubleshooting.md](troubleshooting.md). Runbook: [runbook.md](runbook.md).

Never paste tokens, passwords, or full unmasked IPs into tickets or chat.

## Incident note (short template)

```
Request ID:
School slug:
Severity:
Reporter (role, not parent personal detail unless needed):
What they saw:
What we checked (API paths / logs):
Impact (who / which class):
Fix or workaround:
Follow-up:
```

## Parent FAQ (short)

- **Who agrees to the privacy notice?** A parent or guardian. Children under 18 do not get their own login.
- **What is required?** Core school service (attendance, timetable, leave, announcements, report cards). Optional choices stay off until you turn them on.
- **Can I see my history?** Yes — Settings → Privacy and consent.
- **How do I stop optional WhatsApp/AI?** Turn them off on that same page. For core service, contact the school office.

## Teacher quick guide

1. Sign in on the school host with your own account (no shared logins).
2. Mark attendance for your class; keep the paper register in parallel until the office says stop.
3. If the app is down: use paper, tell the office, ask them for a request id from support.
4. Never look up another teacher’s class “out of curiosity”.
5. Wrong child on screen: stop, screenshot if safe, call the office as **urgent**.
