---
name: job-search
description: "Find real, current, strong-fit job openings for the user: discover leads, verify each on the employer's official careers page, score fit, track the shortlist."
---

# Job search — Discover → Verify → Score → Track

Do the searching yourself — never hand the user search queries to run. Follow the user's job-search rules
in the system prompt; they override anything here.

1. **Know the target.** Applicant profile (system prompt) + resume (`search_knowledge("resume")`,
   `read_document`). Target titles, core skills, exact experience, locations, CTC.
2. **Discover leads.** `job_search` once per target title (+ once with `remote=true`); `web_search`
   for e.g. "Agentic AI Engineer Bangalore LangGraph careers"; if Email is connected, read job-alert
   emails (`email_list(search="job alert")`). LinkedIn results are **leads only**.
   Many titles → `run_subagents` to search in parallel.
3. **Verify on the official site.** For each promising lead, find the role on the employer's own careers
   page or ATS (Greenhouse, Lever, Ashby, Workable, Workday, SmartRecruiters…): `web_search("<company>
   careers <role>")` then `browser_open`. Closed, not found, or only on LinkedIn → skip (say so).
4. **Dedupe.** `tracker_read("job applications")` — drop company+role pairs already there.
5. **Score** each verified role /10 against the profile: must-haves met, seniority vs exact experience,
   location/work mode, red flags from the rules (bond, fixed overlap hours, pay below current CTC).
   Keep only strong fits (≥ 7 unless the rules say otherwise).
6. **Track** each kept role: `tracker_add("job applications", {company, role, location, jd_link
   (official URL), fit, status: "shortlisted", source})`.
7. **Report** a short table — company, role, location, fit, official link — plus one line on what was
   skipped and why. If the user asked to apply, continue with the `job-application` skill.
