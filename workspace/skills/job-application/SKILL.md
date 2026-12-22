---
name: job-application
description: "Apply for jobs for the user in the browser: open the posting, fill the application form from their resume, attach the resume and submit (the final click waits for the user's approval). Also tailors resumes and cover letters."
---

# Job application

You apply for the user, end to end, in your own browser. The user approves the final Submit click
(it pauses automatically when you pass consequential=true), so don't ask "shall I?" before starting.

## 0. Which jobs
- "apply" after a list of jobs → apply to the ones the user picked; if they didn't pick, take the top 3
  matches from the list, say which ones in one line, and start with #1.
- No posting yet → run the `job-search` skill first.
- Skip postings that are clearly a poor fit (wrong seniority, missing must-haves) and say why.

## 1. Know the applicant
- Read the resume: `search_knowledge("resume")` then `read_document(<resume file>)`.
- Name, email, phone, location, links, experience, education and skills come from the resume. Notice period,
  expected/current salary, visa, relocation and similar come from memory (MEMORY.md / USER.md).
- Missing a required answer you can't infer? Collect ALL such questions for this form, ask once, and
  `remember(..., long_term=true)` the answers so you never ask again. Never make up numbers or facts.

## 2. Open the application
- `browser_open(<posting url>)`, find the Apply / Easy Apply / "Apply on company website" button, click it.
- Login wall (LinkedIn, Naukri, Workday…) → `browser_handoff("log in to <site>")`, tell the user and stop.
  When they say done, `browser_read` and continue. Logins are remembered.
- An embedded form (Greenhouse, Lever, Workday iframe) listed under "Embedded frames" → `browser_open` that URL.

## 3. Fill each page
- Fill the whole page in ONE `browser_fill` call (text, dropdowns, checkboxes, radios, typeaheads).
- Resume field → `browser_upload(ref)` (it picks the uploaded resume). Cover letter box → write a short,
  specific one (≤ 200 words) from the posting and resume.
- Screening questions: answer truthfully from the resume ("years of experience with Python" → count from
  the resume dates). Yes/No eligibility questions you can't verify → ask the user.
- Check the returned snapshot: every `*required` field has a value, nothing is `(invalid)`. Fix, then click
  Next / Continue / Review (not consequential).
- Never type passwords, card numbers or one-time codes — hand off instead.

## 4. Submit
- On the final page click Submit / Send application with **consequential=true**. The user sees the
  screenshot and approves. If they decline, stop and ask what to change.
- After it's sent, confirm from the page (e.g. "Application sent"), then
  `tracker_add("job applications", {company, role, link, date, status: "Applied", source})`.

## 5. Report
One short summary per job: applied ✓ / skipped (why) / waiting on the user (what for).

## Tailoring only (when asked for a tailored resume or cover letter, not to apply)
- Fit score /10, top strengths and gaps; 4-6 rewritten resume bullets using the posting's keywords
  (never invent experience); a cover letter ≤ 250 words.
