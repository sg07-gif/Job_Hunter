# Java Job Hunter

Searches LinkedIn, StepStone and Xing every hour, scores new jobs against my profile
with Groq AI, and sends matches to Telegram (and optionally Gmail / Notion).

Runs on GitHub Actions: `.github/workflows/job-hunter.yml`.
Secrets live in **Settings -> Secrets and variables -> Actions**, never in the code.

Run locally: put keys in `.env` (see `.env.example`), profile in `profile.txt`, then
`python job_hunter.py --once`.
