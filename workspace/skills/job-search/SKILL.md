---
name: job-search
description: "Find real, current job openings that match the user's resume, rank them, track them, and help apply."
---

# Job search

Do the searching yourself — never hand the user search queries to run.

1. **Profile.** Read the resume (`search_knowledge("resume skills experience")`, then `read_document`).
   Note target titles (3–5), top skills, years of experience, location and remote preference
   (check MEMORY.md / USER.md first; ask only if truly unknown).
2. **Search.** Call `job_search` once per target title, e.g. `job_search("LLM Engineer RAG LangChain", location="India")`,
   and once with `remote=true`. For many titles use `run_subagents` to search in parallel.
3. **Check.** Open the most promising 5–8 postings (`web_fetch`; if the text is thin or it's LinkedIn,
   `browser_open`). Skip expired or irrelevant ones.
4. **Rank.** For each: fit score /10, why it fits, gaps, seniority match, location.
5. **Present** the top matches as a short table: company, role, location, fit, link.
6. **Track.** Add each shortlisted job with
   `tracker_add("job applications", {"company","role","location","link","fit","status":"shortlisted"})`.
7. **Next step.** Offer to tailor the resume / write a cover letter (skill `job-application`) for the top picks,
   or to set up a daily `schedule_task` that watches for new matching postings.

## Applying
Fill application forms with the browser only after the user picks a job. Any click that submits an application
must use `consequential=true` so the user approves it. Never type passwords — ask the user to log in themselves.
