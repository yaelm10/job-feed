"""Daily job feed. Reads public Greenhouse, Lever and Ashby job boards,
keeps postings that match filters.json, and writes them to open_jobs.json.
Uses only the Python standard library."""
import csv
import html
import importlib
import json
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import urllib.robotparser
import urllib.error
from datetime import datetime, timedelta, timezone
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


def wide_search(cfg, filters, skip_companies):
    """Search the free public job list at data.stapply.ai (made by the open-source
    project kalil0321/ats-scrapers). It covers Google, Meta, Apple, Amazon, TikTok,
    law firms, nonprofits and thousands of other employers. Returns (jobs, info)."""
    try:
        import duckdb
    except ImportError:
        # Installed into its own folder, because a folder pip creates now is not on Python's search path.
        folder = tempfile.mkdtemp()
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--target", folder,
                        "duckdb==" + cfg["duckdb_version"]], check=True, timeout=240)
        sys.path.insert(0, folder)
        importlib.invalidate_caches()
        import duckdb
    db = duckdb.connect()
    src = "read_parquet('" + cfg["url"].replace("'", "''") + "')"
    have = {row[0] for row in db.execute(f"DESCRIBE SELECT * FROM {src}").fetchall()}

    def col(name, fallback="NULL"):
        return name if name in have else f"{fallback} AS {name}"

    def words(items):
        return r"(^|\W)(" + "|".join(re.escape(w.lower()) for w in items) + r")(\W|$)"

    def employer(items):
        """Matches the start of the company name. Names marked "=" are common words
        (Alice, August), so only the name itself or name + Inc/AI/(...) counts."""
        loose = [re.escape(n.lower()) for n in items if not n.startswith("=")]
        exact = [re.escape(n[1:].lower()) for n in items if n.startswith("=")]
        parts = []
        if loose:
            parts.append("(" + "|".join(loose) + r")(\W|$)")
        if exact:
            parts.append("(" + "|".join(exact) + r")(\W*$|\W*\(|\W+(inc|ai|io|llc|ltd|corp|technologies)\W*$)")
        return "^(" + "|".join(parts) + ")"

    names = {g: employer(ns) for g, ns in cfg["employers"].items()}
    # Nonprofits and universities use their own titles ("Research Associate", "Assistant Director").
    special = {}
    for g, extra in (cfg.get("group_rules") or {}).items():
        merged = {n: filters["tracks"][n] + extra.get("titles", {}).get(n, []) for n in cfg["employer_tracks"][g]}
        out_words = [w for w in filters["title_exclude_any"] if w not in extra.get("allow", [])] + extra.get("exclude", [])
        special[g] = ({**filters, "tracks": merged, "title_exclude_any": out_words}, extra.get("topics") or [])
    firm = r"(^|\W)(llp|pllc|law firm)(\W|$)|^(" + "|".join(re.escape(n.lower()) for n in cfg["law_firms"]) + r")(\W|$)"
    tests, args = [], []
    for g, pattern in names.items():
        titles = [w for tr in cfg["employer_tracks"][g] for w in (special[g][0] if g in special else filters)["tracks"][tr]]
        tests.append("(regexp_matches(lower(company), ?) AND regexp_matches(lower(title), ?))")
        args += [pattern, words(titles)]
    tests.append("regexp_matches(lower(title), ?)")
    args.append(words(cfg["any_employer_titles"]))
    tests.append("(regexp_matches(lower(company), ?) AND regexp_matches(lower(title), ?))")
    args += [firm, words(cfg["law_firm_titles"])]
    startup = cfg.get("startup_systems") or []
    startup_titles = cfg.get("startup_titles") or []
    if startup and startup_titles and "ats_type" in have:
        tests.append("(lower(CAST(ats_type AS VARCHAR)) IN (" + ",".join("?" * len(startup)) + ") AND regexp_matches(lower(title), ?))")
        args += [*startup, words(startup_titles)]
    us = "(country_iso IS NULL OR country_iso = 'US')" if "country_iso" in have else "TRUE"
    fresh = "(is_stale IS NULL OR NOT is_stale)" if "is_stale" in have else "TRUE"
    rows = db.execute(f"""SELECT global_id, company, title, {col('location')}, {col('salary_summary')},
        url, CAST({'posted_at' if 'posted_at' in have else 'NULL'} AS VARCHAR), {col('description')}, {col('ats_type')}
        FROM {src} WHERE {us} AND {fresh} AND ({' OR '.join(tests)})""", args).fetchall()
    every = sorted({n for ns in cfg["employers"].values() for n in ns}, key=lambda n: n.lstrip("=").lower())
    present = {row[0] for row in db.execute(f"SELECT DISTINCT lower(trim(company)) FROM {src} "
                                            "WHERE regexp_matches(lower(trim(company)), ?)", [employer(every)]).fetchall()}
    missing = [n.lstrip("=") for n in every if not any(re.search(employer([n]), p) for p in present)]

    skip = {c.lower() for c in skip_companies}
    oldest = (datetime.now(timezone.utc) - timedelta(days=cfg["max_age_days"])).date().isoformat()
    jobs, seen, per = {}, set(), {}
    rows.sort(key=lambda x: x[6] or "", reverse=True)
    for gid, company, title, loc, pay, url, posted, text, system in rows:
        company, title, low = company.strip(), title.strip(), company.strip().lower()
        posted = (posted or "")[:10]
        if low in skip or (posted and posted < oldest) or not str(url).startswith("http"):
            continue
        job = {"key": "wide:" + str(gid), "company": company, "title": title,
               "location": (loc or "").strip() or "Location not listed", "pay": pay or "", "url": str(url)}
        group = next((g for g, p in names.items() if re.search(p, low)), None)
        if re.search(firm, low):
            body = (title + " " + (text or "")).lower()
            suits = has_any(title, cfg["law_firm_topics"]) or has_any(body, ["israel", "israeli", "hebrew"])
            if not suits or has_any(title, cfg["law_firm_exclude"]):
                continue
            job["track"] = "lawfirm"
            rules = {**filters, "tracks": {}}
        elif group:
            job["tracks"], rules = cfg["employer_tracks"][group], filters
            if group in special:
                rules, topics = special[group]
                if topics and not has_any(title + " " + (text or ""), topics):
                    continue
        else:
            at_startup = str(system or "").lower() in startup and has_any(title, startup_titles)
            if not at_startup and not has_any(title, cfg["any_employer_titles"]):
                continue
            rules = filters
        if not matches(job, rules):
            continue
        job.pop("tracks", None)
        same = (low, title.lower())
        if same in seen:
            continue
        per[company] = per.get(company, 0) + 1
        if per[company] > cfg["max_per_employer"]:
            continue
        seen.add(same)
        job["posted"] = posted
        job["text"] = posting_text("ashby", {"descriptionPlain": text or ""})
        jobs[job["key"]] = job
        if len(jobs) >= cfg["max_jobs"]:
            break
    info = {"ok": True, "kept": len(jobs),
            "not_in_source": [n for n in missing if n.lower() not in skip]}
    return jobs, info


def get_text(url):
    req = urllib.request.Request(url, headers={"User-Agent": "personal-job-feed/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8", "replace")


def getro_board(board, filters, before, today, too_old=()):
    """Read a job board run on Getro from its public sitemap and job pages.
    Getro's own API asks automated tools to stay away, so it is not used.
    Only new jobs with a matching title are opened, one at a time."""
    host = board["host"]
    robots = urllib.robotparser.RobotFileParser()
    try:
        robots.parse(get_text(f"https://{host}/robots.txt").splitlines())
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        robots.parse([])

    def page(url):
        if not robots.can_fetch("personal-job-feed", url):
            raise PermissionError(f"the site asks tools not to read {url}")
        time.sleep(board.get("pause", 1))
        return get_text(url)

    def links(url):
        found = re.findall(r"<loc>\s*(?:<!\[CDATA\[)?\s*(https?://[^<\]\s]+)", page(url))
        return [html.unescape(u) for u in found if urllib.parse.urlparse(u).netloc == host]

    urls = links(f"https://{host}/sitemap.xml")
    for child in [u for u in urls if u.endswith(".xml")][:20]:
        urls += links(child)
    tracks = {n: filters["tracks"][n] + board.get("extra_titles", {}).get(n, []) for n in board["tracks"]}
    # Addresses drop "&", so "trust & safety" is looked for as "trust safety" too.
    wanted = [w.replace(" & ", " ").replace("'", " ") for ws in tracks.values() for w in ws]
    listed, jobs, opened, errors, waiting, no = 0, {}, 0, 0, 0, set()
    # Newest first: job numbers on these boards go up over time.
    number = lambda u: int((re.search(r"/jobs/(\d+)-", u) or [0, 0])[1])
    for url in sorted(dict.fromkeys(urls), key=number, reverse=True):
        m = re.search(r"/companies/[^/]+/jobs/(\d+)-([a-z0-9-]+)/?$", url)
        if not m:
            continue
        listed += 1
        if not has_any(m[2].replace("-", " "), wanted):
            continue
        key = f"getro:{host}:{m[1]}"
        if key in too_old:
            continue
        old = before.get(key)
        if old and old.get("checked", "") > (datetime.now(timezone.utc) - timedelta(days=3)).date().isoformat():
            jobs[key] = old
            continue
        if opened >= board.get("max_pages", 80):
            waiting += 1
            continue
        opened += 1
        try:
            data = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page(url), re.S)
            j = json.loads(data[1])["props"]["pageProps"]["initialState"]["jobs"]["currentJob"]
            company, title = j["organization"]["name"].strip(), html.unescape(j["title"]).strip()
        except PermissionError:
            raise
        except Exception:
            errors += 1
            if errors > 5 and not jobs:
                raise ValueError("its job pages could not be read")
            continue
        if j.get("status", "active") != "active" or j.get("closedAt") or j.get("deactivatedAt"):
            no.add(key)
            continue
        places = [p["name"] for p in j.get("locations") or [] if isinstance(p, dict) and p.get("name")]
        job = {"key": key, "company": company, "title": title, "pay": "",
               "location": "; ".join(dict.fromkeys(places)) or "Location not listed",
               "url": j["url"] if str(j.get("url")).startswith("http") else url, "tracks": list(tracks)}
        if not matches(job, {**filters, "tracks": tracks}):
            no.add(key)  # wrong place or title: no need to open it again tomorrow
            continue
        del job["tracks"]
        job.update(posted=str(j.get("postedAt") or "")[:10], checked=today, source=board["name"],
                   text=posting_text("ashby", {"descriptionPlain": j.get("description") or ""}),
                   first_seen=(old or {}).get("first_seen", today))
        jobs[key] = job
    if not listed:
        raise ValueError("its sitemap lists no jobs")
    return jobs, {"ok": True, "listed": listed, "opened": opened, "kept": len(jobs), "unreadable": errors,
                  "left_for_next_run": waiting, "rejected": sorted(no)}


def keep_fresh(jobs, state, today, limit):
    """Drop jobs published more than `limit` days ago. Some employers, such as Google,
    give no date: those count only if they turn up after tracking began, and the day
    they turned up is used as an approximate date."""
    oldest = (datetime.fromisoformat(today) - timedelta(days=limit)).date().isoformat()
    began = state.setdefault("undated_since", today)
    undated, fresh, dropped = state.setdefault("undated", {}), {}, set()
    for key, job in jobs.items():
        if not job["posted"] or job.get("postedAbout"):
            first = undated.setdefault(key, today)
            if first <= began:
                continue
            job["posted"], job["postedAbout"] = first, True
        if job["posted"] >= oldest:
            fresh[key] = job
        else:
            dropped.add(key)
    state["undated"] = {k: v for k, v in undated.items() if k in jobs}
    return fresh, dropped


def plain_board(board, filters, before, today, too_old=()):
    """Read a job board through its sitemap and the standard job data (schema.org
    JobPosting) that many sites put in their pages for search engines."""
    host = board["host"]
    robots = urllib.robotparser.RobotFileParser()
    rules = ""
    try:
        rules = get_text(f"https://{host}/robots.txt")
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
    robots.parse(rules.splitlines())

    def page(url):
        if not robots.can_fetch("personal-job-feed", url):
            raise PermissionError(f"the site asks tools not to read {url}")
        time.sleep(board.get("pause", 1))
        return get_text(url)

    def postings(node):
        if isinstance(node, list):
            return [p for n in node for p in postings(n)]
        if not isinstance(node, dict):
            return []
        kind = node.get("@type")
        if kind == "JobPosting" or (isinstance(kind, list) and "JobPosting" in kind):
            return [node]
        return postings(node.get("@graph") or [])

    def place(p):
        spots = p.get("jobLocation") or []
        names = []
        for s in spots if isinstance(spots, list) else [spots]:
            a = s.get("address") if isinstance(s, dict) else s
            names.append(", ".join(str(a[k]) for k in ("addressLocality", "addressRegion") if a.get(k)) if isinstance(a, dict) else str(a or ""))
        if p.get("jobLocationType") == "TELECOMMUTE":
            names.append("Remote")
        return "; ".join(dict.fromkeys(n for n in names if n)) or "Location not listed"

    maps = re.findall(r"(?im)^sitemap:\s*(\S+)", rules) or [f"https://{host}/sitemap.xml"]
    found, queue, read = {}, maps[:5], 0
    while queue and read < 25:
        read += 1
        for loc, mod in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>(?:\s*<lastmod>\s*([^<\s]+))?", page(queue.pop(0))):
            loc = html.unescape(loc)
            if urllib.parse.urlparse(loc).netloc.removeprefix("www.") != host.removeprefix("www."):
                continue
            if loc.endswith(".xml"):
                queue.append(loc)
            else:
                found[loc] = mod[:10]
    tracks = {n: filters["tracks"][n] + board.get("extra_titles", {}).get(n, []) for n in board["tracks"]}
    wanted = [w.replace(" & ", " ").replace("'", " ") for ws in tracks.values() for w in ws]
    urls = [u for u in found if re.search(board.get("path", r"/(jobs?|positions?|vacanc\w+)/[^/]"), urllib.parse.urlparse(u).path)]
    jobs, no, opened, waiting, without = {}, set(), 0, 0, 0
    for url in sorted(urls, key=lambda u: found[u], reverse=True):
        slug = re.sub(r"[-_/]+", " ", urllib.parse.unquote(urllib.parse.urlparse(url).path))
        key = f"board:{url}"
        if key in too_old or (re.search(r"[a-z]{4,}.*[a-z]{4,}", slug.replace("jobs", "")) and not has_any(slug, wanted)):
            continue
        if key in before:
            jobs[key] = before[key]
            continue
        if opened >= board.get("max_pages", 60):
            waiting += 1
            continue
        opened += 1
        try:
            blocks = re.findall(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', page(url), re.S | re.I)
            p = next(iter([x for b in blocks for x in postings(json.loads(b, strict=False))]), None)
        except (ValueError, urllib.error.HTTPError):
            p = None
        if not p:
            without += 1
            if without >= 8 and not jobs:
                break
            continue
        org = p.get("hiringOrganization") or {}
        job = {"key": key, "company": str(org.get("name") if isinstance(org, dict) else org).strip(), "pay": "",
               "title": html.unescape(str(p.get("title") or "")).strip(), "location": place(p), "url": url, "tracks": list(tracks)}
        if not matches(job, {**filters, "tracks": tracks}):
            no.add(key)
            continue
        del job["tracks"]
        job.update(posted=str(p.get("datePosted") or "")[:10], source=board["name"], first_seen=today,
                   text=posting_text("greenhouse", {"content": str(p.get("description") or "")}))
        jobs[key] = job
    return jobs, {"ok": True, "pages_in_sitemap": len(found), "job_pages": len(urls), "opened": opened, "kept": len(jobs),
                  "without_job_data": without, "left_for_next_run": waiting, "sample": sorted(found)[:: max(1, len(found) // 12)][:12],
                  "rejected": sorted(no)}


def base_title(title):
    """'Senior Engagement Manager - New York' and 'Engagement Manager, Texas' are the same kind of role."""
    head = re.split(r"\s[-\u2013|]\s|,|\(", title.lower())[0]
    return re.sub(r"\b(senior|sr\.?|junior|jr\.?|lead|principal|staff|associate|i|ii|iii)\b", " ", head).split()


def hiring_signs(job, board, today):
    """Clues that an old posting is a role the company keeps filling, not a forgotten page."""
    day = lambda n: (datetime.fromisoformat(today) - timedelta(days=n)).date().isoformat()
    same = [b for b in board if b["url"] != job["url"] and base_title(b["title"]) == base_title(job["title"])]
    recent = [b for b in same if b["posted"] >= day(60)]
    new = sum(b["posted"] >= day(30) for b in board)
    updated = next((b["updated"] for b in board if b["url"] == job["url"]), "")
    if recent or (len(same) >= 2 and new >= 5):
        verdict = "likely hiring continuously"
    elif job["posted"] < day(120) and not same:
        verdict = "possibly stale"
    else:
        verdict = "unclear"
    return {"verdict": verdict, "same_role_open_now": len(same) + 1, "same_role_posted_last_60_days": len(recent),
            "company_jobs_posted_last_30_days": new, "company_jobs_open": len(board), "updated": updated}


def main():
    today = datetime.now(timezone.utc).date().isoformat()
    filters = json.loads((HERE / "filters.json").read_text(encoding="utf-8"))
    out = HERE / "open_jobs.json"
    old = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {"jobs": []}
    before = {j["key"]: j for j in old["jobs"]}
    state = old.get("state") or {}
    too_old = set(state.get("too_old") or [])
    jobs, failed, boards, board_jobs = {}, [], 0, {}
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
                board_jobs[company] = []
                for raw in fetch(ats, slug):
                    job = normalize(company, ats, raw)
                    if not job:
                        continue
                    board_jobs[company].append({"title": job["title"], "url": job["url"], "posted": posted_date(ats, raw),
                                                "updated": str(raw.get("updated_at") or "")[:10]})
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

    wide = {"ok": False}
    if filters.get("wide_search"):
        with open(HERE / "companies.csv", newline="", encoding="utf-8-sig") as fh:
            own = [(row.get("company") or "").strip() for row in csv.DictReader(fh)]
        try:
            extra, wide = wide_search(filters["wide_search"], filters, own)
            for key, job in extra.items():
                job["first_seen"] = before.get(key, {}).get("first_seen", today)
        except Exception as e:
            wide = {"ok": False, "error": f"{type(e).__name__}: {e}"[:400]}
            extra = {k: j for k, j in before.items() if k.startswith("wide:")}
        jobs.update(extra)
        print("wide search:", {k: v for k, v in wide.items() if k != "not_in_source"})

    boards_info = {}
    for board in (filters.get("getro_boards") or []) + (filters.get("plain_boards") or []):
        read_board = plain_board if board in (filters.get("plain_boards") or []) else getro_board
        try:
            extra, boards_info[board["name"]] = read_board(board, filters, before, today, too_old)
        except Exception as e:
            boards_info[board["name"]] = {"ok": False, "error": f"{type(e).__name__}: {e}"[:300]}
            extra = {k: j for k, j in before.items() if k.startswith(f"getro:{board['host']}:") or j.get("source") == board["name"]}
        for key, job in extra.items():
            # The same job from two sources: keep one, and note that this board lists it.
            twin = next((x for k, x in jobs.items() if k != key and x["company"].lower() == job["company"].lower()
                         and x["title"].lower() == job["title"].lower()), None)
            if twin:
                twin.setdefault("source", board["name"])
            else:
                jobs[key] = job
        too_old |= set(boards_info[board["name"]].pop("rejected", []))
        print(board["name"], boards_info[board["name"]])

    found = len(jobs)
    # Jobs read straight from a company's own board are listed today, whatever their age.
    listed_now = {k: j for k, j in jobs.items() if k.split(":")[0] in URLS and j["posted"]}
    jobs, dropped = keep_fresh(jobs, state, today, filters.get("max_age_days", 30))
    state["too_old"] = sorted(too_old | {k for k in dropped if k.startswith(("getro:", "board:"))})
    print(f"{found} matching jobs, {len(jobs)} of them published in the last {filters.get('max_age_days', 30)} days")

    still_open = sorted((j for k, j in listed_now.items() if k not in jobs), key=lambda j: j["posted"], reverse=True)

    for job in still_open:
        job["signs"] = hiring_signs(job, board_jobs.get(job["company"]) or [], today)

    result = {"updated": datetime.now(timezone.utc).isoformat(timespec="minutes"),
              "boards_checked": boards - len(failed), "boards_total": boards, "failed": failed, "wide_search": wide, "boards": boards_info, "max_age_days": filters.get("max_age_days", 30), "state": state,
              "jobs": sorted(jobs.values(), key=lambda j: (j["posted"], j["first_seen"]), reverse=True),
              "still_open": still_open}
    out.write_text(json.dumps(result, indent=1, ensure_ascii=False), encoding="utf-8")
    new = sum(j["first_seen"] == today for j in jobs.values())
    print(f"{len(jobs)} open jobs, {new} first seen today, {len(failed)} of {boards} boards failed")
    for x in failed:
        print("FAILED", x)


if __name__ == "__main__":
    main()
