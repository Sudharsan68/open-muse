---
name: job-application
description: "Apply for jobs for the user end to end: verify the official posting, tailor the resume truthfully, fill and submit the official application form (final click needs approval), capture the confirmation, track it; cold-email public HR contacts."
---

# Job application — Verify → Tailor → Apply → Confirm → Track → Report

You apply for the user in your own browser. Follow the user's job-search rules in the system prompt;
they override anything here. The final Submit pauses for the user's approval automatically
(consequential=true), so don't ask "shall I?" before starting.

## 0. Which jobs, and in parallel
- "apply" after a list → the ones the user picked; otherwise the strong fits from the list or the
  "job applications" tracker with status "shortlisted". No list → run the `job-search` skill first.
- `tracker_read("job applications")` first: never apply twice to the same company + role.
- 2+ applications → `start_background_task` once per job (title "Apply: <Company> — <Role>"), passing the
  official URL, the fit notes and "follow the job-application skill". They run in parallel tabs and
  bring their own approvals to the Inbox. You report which ones you started.

## 1. Verify
- Open the role on the employer's **official** careers page / ATS (never apply via LinkedIn Easy Apply
  when the rules say so). Closed or missing → skip, `tracker_add` status "skipped – closed".
- Read the JD: must-haves, nice-to-haves, keywords, seniority, location, bond/overlap/pay red flags.

## 2. Tailor (truthfully)
- Read the resume (`read_document`). Rewrite the summary, skills order and project bullets toward the JD's
  keywords using ONLY facts in the resume and profile. Never invent skills, years, employers or metrics.
- `create_document("Resume - <Company> <Role>", markdown)` → a PDF in the user's documents. Format:
  `# Name`, a contact line, `## Summary`, `## Skills`, `## Experience` (### Role — Company, dates; - bullets),
  `## Projects`, `## Education`. Keep it to one page.

## 3. Apply on the official portal
- Find Apply. If the portal forces creating an account/profile and the rules say skip → skip it,
  tracker status "skipped – account required". Login wall you're allowed to use → `browser_handoff`.
- Fill each page in ONE `browser_fill` from the applicant profile (name, email, phone, links, CTC, notice,
  experience — exact values). Resume field → `browser_upload(ref, document="Tailored - Resume - …pdf")`.
- Screening questions: answer truthfully from profile/resume; unknown eligibility facts → ask once,
  `remember(..., long_term=true)`.
- Check the snapshot after each page: no empty `*required`, nothing `(invalid)`. Then Next / Review.
- Final Submit / Send application: `browser_click(ref, consequential=true)`.

## 4. Confirm
- Only count it after you SEE a confirmation page, message or application ID. Capture the ID/text.
- No confirmation visible → status "submitted – unconfirmed" and say so. Never report it as applied.

## 5. Cold email (only if allowed by the rules and Email is connected)
- Only to an HR/recruiter address publicly posted on the company's site or the JD. Never guess addresses.
- Short, specific email (≤ 120 words): role, 2 matching achievements, link to the JD; attach the tailored
  resume with `email_send(..., attachments=["Tailored - Resume - …pdf"])` (needs approval).
- Later checks: `email_list(search=<company>)` for bounces ("Delivery Status Notification") and replies.

## 6. Track
`tracker_add("job applications", {company, role, jd_link, resume_version, status, confirmation, applied_on,
channel ("portal" | "cold email"), reply})` — status one of: shortlisted, verified – open, applied – confirmed,
submitted – unconfirmed, waiting for user – <what>, skipped – <reason>, emailed, bounced, replied.
One row per company + role: tracker_add updates it. The harness rejects "verified – open" unless the official
page was opened in this chat, "applied – confirmed" without an approved Submit and a confirmation, and "emailed"
without a sent email — record what actually happened instead.

## 7. Report
Per job: ✓ confirmed (ID) / ⚠ submitted, unconfirmed / ✗ skipped (why) / ✋ waiting for the user (what).
Totals: confirmed vs submitted vs skipped; emails sent vs bounced vs replies.
