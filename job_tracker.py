import os
import json
import sqlite3
import hashlib
import smtplib
import html
import datetime as dt
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

import requests

RAPIDAPI_KEY = os.getenv("RAPIDAPI_KEY")
RAPIDAPI_HOST = os.getenv("RAPIDAPI_HOST", "jsearch.p.rapidapi.com")
MIN_SCORE = int(os.getenv("MIN_SCORE", "15"))

REPORT_TO = os.getenv("REPORT_TO")
FROM_EMAIL = os.getenv("FROM_EMAIL")
SMTP_HOST = os.getenv("SMTP_HOST")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER")
SMTP_PASS = os.getenv("SMTP_PASS")

DB_PATH = "jobs.db"

QUERIES = [
    "cold bonded agglomeration iron ore",
    "iron ore briquetting research engineer",
    "direct reduced iron metallurgist",
    "shaft furnace DRI process engineer",
    "steel decarbonization research scientist",
    "circularity materials scientist recycling",
    "mineral processing research engineer",
    "metallurgical R&D engineer ironmaking",
    "sustainability steelmaking engineer",
    "cold bonded pelletizing engineer",
]

# Weighted profile terms based on Naiyang Ma's resume.
POSITIVE_TERMS = {
    "cold-bonded agglomeration": 12,
    "cold bonded agglomeration": 12,
    "cold-bonded briquette": 12,
    "cold bonded briquette": 12,
    "iron ore agglomeration": 10,
    "iron ore briquetting": 10,
    "briquetting": 7,
    "pelletizing": 6,
    "pelletisation": 6,
    "sintering": 4,
    "direct reduced iron": 9,
    "direct reduction": 8,
    "dri": 6,
    "shaft furnace": 9,
    "hbi": 6,
    "ironmaking": 7,
    "steelmaking": 5,
    "metallurgist": 7,
    "metallurgical": 5,
    "materials scientist": 7,
    "materials science": 5,
    "circularity": 7,
    "recycling": 6,
    "decarbonization": 7,
    "decarbonisation": 7,
    "sustainability": 5,
    "mineral processing": 7,
    "process development": 5,
    "pilot scale": 5,
    "pilot-scale": 5,
    "techno-economic": 4,
    "technoeconomic": 4,
    "characterization": 4,
    "characterisation": 4,
    "machine learning": 3,
    "design of experiments": 4,
    "research scientist": 5,
    "r&d": 5,
    "principal scientist": 5,
    "senior scientist": 4,
}

NEGATIVE_TITLE_TERMS = {
    "intern": 10,
    "internship": 10,
    "co-op": 10,
    "coop": 10,
    "technician": 6,
    "administrative": 8,
    "assistant": 4,
    "sales": 8,
    "accountant": 8,
    "nurse": 10,
    "recruiter": 8,
    "operator": 3,
}

SENIORITY_BONUS = ["principal", "senior", "lead", "staff", "chief", "head", "director"]


def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY,
            title TEXT,
            company TEXT,
            location TEXT,
            url TEXT,
            description TEXT,
            posted TEXT,
            score INTEGER,
            first_seen TEXT,
            last_seen TEXT,
            reported INTEGER DEFAULT 0
        )
        """
    )
    conn.commit()
    return conn


def job_id(company, title, location):
    raw = f"{company}|{title}|{location}".lower().strip()
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def score_job(title, description):
    title_l = (title or "").lower()
    text_l = f"{title_l} {description or ''}".lower()

    score = 0

    for term, weight in POSITIVE_TERMS.items():
        if term in text_l:
            score += weight
        if term in title_l:
            score += weight  # title hits count twice

    for term, penalty in NEGATIVE_TITLE_TERMS.items():
        if term in title_l:
            score -= penalty * 2

    for term in SENIORITY_BONUS:
        if term in title_l:
            score += 4
            break

    return max(score, 0)


def fetch_jsearch(query):
    url = "https://jsearch.p.rapidapi.com/search"
    headers = {
        "X-RapidAPI-Key": RAPIDAPI_KEY,
        "X-RapidAPI-Host": RAPIDAPI_HOST,
    }
    params = {
        "query": query,
        "page": "1",
        "num_pages": "1",
        "date_posted": "week",
        "employment_types": "FULLTIME",
    }

    response = requests.get(url, headers=headers, params=params, timeout=30)
    response.raise_for_status()
    data = response.json()
    return data.get("data", [])


def normalize_job(item):
    title = item.get("job_title") or ""
    company = item.get("employer_name") or ""
    city = item.get("job_city") or ""
    state = item.get("job_state") or ""
    country = item.get("job_country") or ""
    location = ", ".join([x for x in [city, state, country] if x])
    url = item.get("job_apply_link") or item.get("job_google_link") or ""
    description = item.get("job_description") or ""
    posted = item.get("job_posted_at_datetime_utc") or ""

    return {
        "title": title,
        "company": company,
        "location": location,
        "url": url,
        "description": description,
        "posted": posted,
    }


def upsert_job(conn, job):
    jid = job_id(job["company"], job["title"], job["location"])
    now = dt.datetime.utcnow().isoformat()

    existing = conn.execute(
        "SELECT id FROM jobs WHERE id = ?", (jid,)
    ).fetchone()

    if existing:
        conn.execute(
            """
            UPDATE jobs
            SET score = ?, last_seen = ?, description = ?
            WHERE id = ?
            """,
            (job["score"], now, job["description"], jid),
        )
    else:
        conn.execute(
            """
            INSERT INTO jobs (
                id, title, company, location, url, description,
                posted, score, first_seen, last_seen, reported
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            """,
            (
                jid,
                job["title"],
                job["company"],
                job["location"],
                job["url"],
                job["description"],
                job["posted"],
                job["score"],
                now,
                now,
            ),
        )

    conn.commit()


def get_new_jobs(conn):
    rows = conn.execute(
        """
        SELECT id, title, company, location, url, posted, score
        FROM jobs
        WHERE reported = 0 AND score >= ?
        ORDER BY score DESC, posted DESC
        LIMIT 50
        """,
        (MIN_SCORE,),
    ).fetchall()

    return [
        {
            "id": r[0],
            "title": r[1],
            "company": r[2],
            "location": r[3],
            "url": r[4],
            "posted": r[5],
            "score": r[6],
        }
        for r in rows
    ]


def mark_reported(conn, job_ids):
    if not job_ids:
        return
    placeholders = ",".join("?" for _ in job_ids)
    conn.execute(
        f"UPDATE jobs SET reported = 1 WHERE id IN ({placeholders})",
        job_ids,
    )
    conn.commit()


def build_html_report(jobs):
    rows = []
    for j in jobs:
        rows.append(
            f"""
            <tr>
              <td>{j['score']}</td>
              <td><a href="{html.escape(j['url'])}">{html.escape(j['title'])}</a></td>
              <td>{html.escape(j['company'])}</td>
              <td>{html.escape(j['location'])}</td>
              <td>{html.escape(str(j['posted']))}</td>
            </tr>
            """
        )

    return f"""
    <html>
      <body>
        <h2>Daily Job Report — Naiyang Ma</h2>
        <p>New matching postings since the last run. Minimum score: {MIN_SCORE}.</p>
        <table border="1" cellpadding="6" cellspacing="0">
          <tr>
            <th>Score</th>
            <th>Title</th>
            <th>Company</th>
            <th>Location</th>
            <th>Posted</th>
          </tr>
          {''.join(rows)}
        </table>
        <p>Generated {dt.datetime.utcnow().isoformat()} UTC</p>
      </body>
    </html>
    """


def send_email(subject, html_body):
    if not SMTP_HOST or not REPORT_TO:
        print("SMTP not configured. Printing report to stdout:")
        print(html_body)
        return

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = FROM_EMAIL
    msg["To"] = REPORT_TO
    msg.attach(MIMEText(html_body, "html"))

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
        server.starttls()
        server.login(SMTP_USER, SMTP_PASS)
        server.sendmail(FROM_EMAIL, [REPORT_TO], msg.as_string())


def main():
    if not RAPIDAPI_KEY:
        raise RuntimeError("Missing RAPIDAPI_KEY")

    conn = init_db()

    for query in QUERIES:
        print(f"Searching: {query}")
        try:
            items = fetch_jsearch(query)
        except Exception as e:
            print(f"Query failed: {query} -> {e}")
            continue

        for item in items:
            job = normalize_job(item)
            if not job["title"] or not job["company"]:
                continue

            job["score"] = score_job(job["title"], job["description"])
            if job["score"] < MIN_SCORE:
                continue

            upsert_job(conn, job)

    new_jobs = get_new_jobs(conn)

    if not new_jobs:
        print("No new matching jobs.")
        return

    html_body = build_html_report(new_jobs)
    subject = f"Daily Job Report — {len(new_jobs)} new matching roles"
    send_email(subject, html_body)
    mark_reported(conn, [j["id"] for j in new_jobs])

    print(f"Reported {len(new_jobs)} new jobs.")


if __name__ == "__main__":
    main()
