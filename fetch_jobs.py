"""Daily job feed. Reads public Greenhouse, Lever and Ashby job boards,
keeps postings that match filters.json, and writes them to open_jobs.json.
Uses only the Python standard library."""
import csv
import html
import json
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).parent
URLS = {
    "greenhouse": ["https://boards-api.greenhouse.io/v1/boards/{}/jobs?content=true"],
    "lever": ["https://api.lever.co/v0/postings/{}?mode=json",
              "https://api.eu.lever.co/v0/postings/{}?mode=json"],
    "ashby": ["https://api.ashbyhq.com/posting-api/job-board/{}?includeCompensation=true"],
}


def get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "personal-job-feed/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def fetch(ats, slug):
    """Return the raw postings for one board. Raises if every address fails."""
    error, answered = None, False
    for url in URLS[ats]:
        try:
            data = get_json(url.format(urllib.parse.quote(slug)))
        except Exception as e:
            error = e
            continue
        answered = True
        jobs = data if ats == "lever" else data["jobs"]
        if jobs:
            return jobs
    if not answered:
        raise error
    return []


def normalize(company, ats, j):
    pay = ""
    if ats == "greenhouse":
        title, url = j["title"], j["absolute_url"]
        loc = (j.get("location") or {}).get("name") or ""
        key = j["id"]
    elif ats == "lever":
        title, url, key = j["text"], j["hostedUrl"], j["id"]
        cats = j.get("categories") or {}
        loc = "; ".join(cats.get("allLocations") or [cats.get("location") or ""])
        # Boards mark many foreign and hybrid jobs "remote", so use it only if no place is given.
        if j.get("workplaceType") == "remote" and not loc.strip():
            loc = "Remote"
    else:
        if j.get("isListed") is False:
            return None
        title, url = j["title"], j["jobUrl"]
        key = j.get("id") or url
        extra = [s.get("location", "") for s in j.get("secondaryLocations") or []]
        loc = "; ".join(x for x in [j.get("location") or "", *extra] if x)
        if j.get("isRemote") and not loc.strip():
            loc = "Remote"
        pay = (j.get("compensation") or {}).get("compensationTierSummary") or ""
    return {"key": f"{ats}:{key}", "company": company, "title": title.strip(),
            "location": loc.strip() or "Location not listed", "pay": pay, "url": url}


def has_any(text, words):
    """Whole-word, case-insensitive match, so 'intern' does not hit 'international'."""
    return any(re.search(r"(?<!\w)" + re.escape(w) + r"(?!\w)", text, re.I) for w in words)


def matches(job, f):
    """True if the job fits one of its company's tracks and the shared filters.
    Sets job["track"] to the first track whose title words match."""
    exc, loc = (f.get(k) or [] for k in ("title_exclude_any", "location_include_any"))
    tracks = f.get("tracks") or {}
    if tracks:
        names = job.get("tracks") or list(tracks)
        job["track"] = next((n for n in names if has_any(job["title"], tracks.get(n) or [])), None)
        if not job["track"]:
            return False
    if has_any(job["title"], exc):
        return False
    # Keep jobs with no listed location, so they are checked rather than lost.
    if loc and job["location"] != "Location not listed" and not has_any(job["location"], loc):
        return False
    # "Remote - Ireland" matches only on "Remote"; drop it if it names an excluded country.
    named = [w for w in loc if w.lower() != "remote"]
    if loc and not has_any(job["location"], named) and has_any(job["location"], f.get("remote_exclude_any") or []):
        return False
    return True


def posting_text(ats, j):
    """Full posting as plain text, so it can be read without opening the job site."""
    if ats == "lever":
        parts = [j.get("descriptionPlain") or ""]
        parts += [f"{x.get('text', '')}\n{x.get('content', '')}" for x in j.get("lists") or []]
        parts.append(j.get("additionalPlain") or "")
        raw = "\n".join(parts)
    elif ats == "ashby":
        raw = j.get("descriptionPlain") or j.get("descriptionHtml") or ""
    else:
        raw = html.unescape(j.get("content") or "")
    raw = re.sub(r"(?i)<li[^>]*>", "\n- ", raw)
    raw = re.sub(r"(?i)<br[^>]*>|</(p|div|h[1-6]|ul|ol)>", "\n", raw)
    raw = html.unescape(re.sub(r"</?[a-zA-Z][^>]*>", "", raw)).replace("\xa0", " ")
    raw = re.sub(r"[ \t]+", " ", raw)
    return re.sub(r"\s*\n\s*", "\n", raw).strip()[:15000]


def posted_date(ats, j):
    """Best available posting date as YYYY-MM-DD, or "" if the board gives none."""
    if ats == "lever":
        ms = j.get("createdAt")
        return datetime.fromtimestamp(ms / 1000, timezone.utc).date().isoformat() if ms else ""
    return str(j.get("first_published") or j.get("publishedAt") or "")[:10]


def main():
    today = datetime.now(timezone.utc).date().isoformat()
    filters = json.loads((HERE / "filters.json").read_text(encoding="utf-8"))
    out = HERE / "open_jobs.json"
    old = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {"jobs": []}
    before = {j["key"]: j for j in old["jobs"]}
    jobs, failed, boards = {}, [], 0
    with open(HERE / "companies.csv", newline="", encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            company = (row.get("company") or "").strip()
            ats = (row.get("ats") or "").strip().lower()
            slug = (row.get("slug") or "").strip()
            if not company:
                continue
            tracks = (row.get("tracks") or "").split()
            boards += 1
            mine = {}
            try:
                unknown = [n for n in tracks if n not in (filters.get("tracks") or {})]
                if unknown:
                    raise ValueError(f"unknown track {unknown}")
                if ats not in URLS:
                    raise ValueError(f"unknown ats '{ats}'")
                for raw in fetch(ats, slug):
                    job = normalize(company, ats, raw)
                    if not job:
                        continue
                    job["tracks"] = tracks
                    if matches(job, filters):
                        del job["tracks"]
                        job["posted"] = posted_date(ats, raw)
                        job["text"] = posting_text(ats, raw)
                        job["first_seen"] = before.get(job["key"], {}).get("first_seen", today)
                        mine[job["key"]] = job
            except Exception as e:
                failed.append(f"{company} ({ats}/{slug}): {type(e).__name__}: {e}")
                # Keep yesterday's jobs, so a broken board does not look like closed jobs.
                mine = {k: j for k, j in before.items() if j["company"] == company}
            jobs.update(mine)

    result = {"updated": datetime.now(timezone.utc).isoformat(timespec="minutes"),
              "boards_checked": boards - len(failed), "boards_total": boards, "failed": failed,
              "jobs": sorted(jobs.values(), key=lambda j: (j["first_seen"], j["posted"]), reverse=True)}
    out.write_text(json.dumps(result, indent=1, ensure_ascii=False), encoding="utf-8")
    new = sum(j["first_seen"] == today for j in jobs.values())
    print(f"{len(jobs)} open jobs, {new} first seen today, {len(failed)} of {boards} boards failed")
    for x in failed:
        print("FAILED", x)


if __name__ == "__main__":
    main()
