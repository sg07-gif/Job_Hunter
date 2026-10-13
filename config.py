"""
Job Hunter Configuration

No secrets in this file - it is safe to push to GitHub.
Secrets come from environment variables:
  - on GitHub: Settings -> Secrets and variables -> Actions
  - on your PC: a .env file next to this file (never commit it)
Your CV profile comes from the CANDIDATE_PROFILE secret, or from profile.txt locally.
"""

import os

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


def _profile() -> str:
    if os.getenv("CANDIDATE_PROFILE"):
        return os.environ["CANDIDATE_PROFILE"]
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "profile.txt")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return f.read()
    raise SystemExit("No CANDIDATE_PROFILE secret and no profile.txt found")


CONFIG = {

    # Candidate Profile (secret / profile.txt)
    "CANDIDATE_PROFILE": _profile(),

    # AI Filtering - Groq (free)
    "GROQ_API_KEY":    os.getenv("GROQ_API_KEY", ""),
    "GROQ_MODEL":      "openai/gpt-oss-120b",
    "MIN_MATCH_SCORE": 60,

    # Job Search
    "KEYWORDS": [
        # Kept short so a private repo stays inside GitHub's 2,000 free minutes/month.
        # Each extra keyword adds ~16 seconds per run.
        "Java Developer",
        "Java Backend Developer",
        "Spring Boot Developer",
        "Java Full Stack Developer",
        "Java Entwickler",
        "Backend Entwickler Java",
        # Full stack
        "Full Stack Developer",
        "Full Stack Entwickler",
        "Angular Developer",
    ],

    "LOCATION_DE": "Deutschland",   # Xing
    "LOCATION_EN": "Germany",       # LinkedIn

    # Sources
    "ENABLE_LINKEDIN":       True,
    "ENABLE_STEPSTONE":      True,
    "ENABLE_XING":           True,
    "ENABLE_ARBEITSAGENTUR": True,
    # Arbeitsagentur is fast (official API), so it gets its own short list
    "ARBEITSAGENTUR_KEYWORDS": ["Java Entwickler", "Java Developer", "Spring Boot", "Backend Entwickler Java",
                                "Full Stack Entwickler", "Fullstack Developer"],
    "MAX_PER_SEARCH":        25,
    "LINKEDIN_MAX_PAGES":    5,     # up to 50 newest results per keyword; stops early at already-seen jobs
    "LINKEDIN_DELAY":        3,     # seconds between LinkedIn requests (+0-2s random) - raise if you see 429s
    "MAX_JOBS_PER_RUN":      60,    # caps AI calls per run
    "MAX_AGE_HOURS":         24,    # only send jobs posted in the last 24 hours

    # Schedule (only used when you run `python job_hunter.py` on your PC;
    # on GitHub the schedule is in .github/workflows/job-hunter.yml)
    "INTERVAL_MINUTES": 60,
    "RUN_AT":       "08:00",
    "RUN_ON_START": True,
    "HEADLESS":     True,

    # Telegram
    "TELEGRAM_BOT_TOKEN": os.getenv("TELEGRAM_BOT_TOKEN", ""),
    "TELEGRAM_CHAT_ID":   os.getenv("TELEGRAM_CHAT_ID", ""),

    # Gmail (optional - leave the secret out to disable email)
    "GMAIL_ADDRESS":      os.getenv("GMAIL_ADDRESS", ""),
    "GMAIL_APP_PASSWORD": os.getenv("GMAIL_APP_PASSWORD", ""),
    "NOTIFY_EMAIL":       os.getenv("NOTIFY_EMAIL", os.getenv("GMAIL_ADDRESS", "")),

    # Notion (optional)
    "NOTION_KEY":   os.getenv("NOTION_KEY", ""),
    "NOTION_DB_ID": os.getenv("NOTION_DB_ID", ""),
}
