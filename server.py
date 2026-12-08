import os
import re
import io
import sys
import json
import base64
import zipfile
import threading
import time
from pathlib import Path
from http.server import HTTPServer, SimpleHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, unquote

sys.path.insert(0, str(Path(__file__).resolve().parent))
from core.engine import JobAgentEngine
from core.integrations import IntegrationsManager
from core import portals, salary

BASE_DIR = Path(__file__).resolve().parent
engine = JobAgentEngine()
integrations_mgr = IntegrationsManager()


def background_scanner_worker():
    while True:
        if engine.scanner_active:
            try:
                engine.run_live_scan()
            except Exception as e:
                engine.scanner_logs.append(f"[Error] Scanner error: {str(e)}")
        time.sleep(10800)


scan_thread = threading.Thread(target=background_scanner_worker, daemon=True)
scan_thread.start()


class JobAgentHTTPHandler(SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(200)
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/" or path == "/index.html":
            ui_path = BASE_DIR / "ui" / "index.html"
            if ui_path.exists():
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                with open(ui_path, "rb") as f:
                    self.wfile.write(f.read())
                return
            self.send_error(404, "UI not found")
            return

        if path.startswith("/download/"):
            rel_path = unquote(path[len("/download/"):]).lstrip("/\\")
            target_file = (BASE_DIR / rel_path).resolve()
            try:
                target_file.relative_to(BASE_DIR.resolve())
            except ValueError:
                self.send_error(403, "Invalid file path")
                return
            if target_file.exists() and target_file.is_file():
                self.send_response(200)
                ext = target_file.suffix.lower()
                mime_map = {
                    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    ".pdf": "application/pdf",
                    ".png": "image/png",
                    ".jpg": "image/jpeg",
                    ".jpeg": "image/jpeg",
                    ".webp": "image/webp",
                }
                content_type = mime_map.get(ext, "text/plain; charset=utf-8")
                self.send_header("Content-Type", content_type)
                if ext not in (".png", ".jpg", ".jpeg", ".webp"):
                    self.send_header("Content-Disposition", f'attachment; filename="{target_file.name}"')
                self.send_header("Content-Length", str(target_file.stat().st_size))
                self.end_headers()
                with open(target_file, "rb") as f:
                    self.wfile.write(f.read())
                return
            self.send_error(404, f"File not found: {rel_path}")
            return

        # API Endpoints
        if path == "/api/stats":
            self.send_json(engine.get_stats())
        elif path == "/api/tracker":
            self.send_json(engine.get_tracker())
        elif path == "/api/shortlist":
            self.send_json(engine.get_watchlist_jobs())
        elif path == "/api/watchlist":
            self.send_json({
                "companies": engine.get_watchlist_companies(),
                "jobs": engine.get_watchlist_jobs(),
            })
        elif path == "/api/scrape/seen":
            self.send_json({"jobs": engine.get_seen_jobs_view()})
        elif path == "/api/skills/status":
            self.send_json(engine.get_skills_overview())
        elif path == "/api/references":
            self.send_json(engine.get_references_data())
        elif path == "/api/integrations":
            self.send_json(self.get_integrations_status())
        elif path == "/api/integrations/config":
            self.send_json(integrations_mgr.config)
        elif path == "/api/variants":
            self.send_json(self.get_cv_variants())
        elif path == "/api/profile":
            self.send_json(engine.get_profile())
        elif path == "/api/profile/master_cv":
            content = engine.master_cv_path.read_text(encoding="utf-8") if engine.master_cv_path.exists() else ""
            self.send_json({"ok": bool(content), "content": content, "info": engine.get_master_cv_info()})
        elif path == "/api/prep/brief":
            query = parse_qs(parsed.query)
            company = query.get("company", [""])[0]
            role = query.get("role", [""])[0]
            self.send_json(self.get_prep_brief(company, role))
        elif path == "/api/prep/deepdive":
            query = parse_qs(parsed.query)
            company = query.get("company", [""])[0]
            role = query.get("role", [""])[0]
            self.send_json(engine.get_interview_prep_deep_dive(company, role))
        elif path == "/api/interview/screening_questions":
            self.send_json(self.get_screening_questions())
        elif path == "/api/interview/triple_a":
            query = parse_qs(parsed.query)
            company = query.get("company", [""])[0]
            role    = query.get("role", [""])[0]
            self.send_json(self.get_triple_a(company, role))
        elif path == "/api/interview/follow_up_draft":
            query = parse_qs(parsed.query)
            company      = query.get("company", [""])[0]
            role         = query.get("role", [""])[0]
            interviewer  = query.get("interviewer", ["Hiring Team"])[0]
            contact      = query.get("contact", [""])[0]
            self.send_json(self.get_follow_up_draft(company, role, interviewer, contact))
        elif path == "/api/applications/file":
            query = parse_qs(parsed.query)
            slug = query.get("slug", [""])[0].strip("/")
            name = query.get("name", [""])[0].strip("/")
            target = (engine.applications_dir / slug / name).resolve()
            try:
                target.relative_to(engine.applications_dir.resolve())
                content = target.read_text(encoding="utf-8") if target.is_file() else ""
                self.send_json({"ok": target.is_file(), "filename": name, "content": content})
            except Exception:
                self.send_json({"ok": False, "error": "Invalid file path"})
        elif path == "/api/applications/history/file":
            query = parse_qs(parsed.query)
            slug = query.get("slug", [""])[0].strip("/")
            name = query.get("name", [""])[0].strip("/")
            target = (engine.history_dir / slug / name).resolve()
            try:
                target.relative_to(engine.history_dir.resolve())
                content = target.read_text(encoding="utf-8") if target.is_file() else ""
                self.send_json({"ok": target.is_file(), "filename": name, "content": content})
            except Exception:
                self.send_json({"ok": False, "error": "Invalid file path"})
        elif path == "/api/applications/history":
            self.send_json(self.get_applications_list(base_dir=engine.history_dir, url_prefix="/download/applications_history"))
        elif path == "/api/backup/export":
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                for rel in ("tracker.csv",):
                    fp = BASE_DIR / rel
                    if fp.is_file():
                        zf.write(fp, rel)
                for folder in ("applications", "applications_history", "profile"):
                    fdir = BASE_DIR / folder
                    if fdir.exists():
                        for item in fdir.rglob("*"):
                            if item.is_file() and "__pycache__" not in item.parts:
                                zf.write(item, str(item.relative_to(BASE_DIR)))
            payload = buf.getvalue()
            fname = f"job-agent-backup-{time.strftime('%Y%m%d-%H%M%S')}.zip"
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        elif path.startswith("/api/applications"):
            self.send_json(self.get_applications_list())
        else:
            super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
        try:
            data = json.loads(body)
        except Exception:
            data = {}

        if path in ("/api/tracker/update", "/api/tracker/add"):
            company = data.get("company", "")
            role = data.get("role", "")
            status = data.get("status", "shortlisted")
            notes = data.get("notes", "")
            follow_up = data.get("follow_up_date", "")
            link = data.get("link", "")
            location = data.get("location", "")
            sponsorship = data.get("sponsorship", "")
            score = data.get("score", "")
            engine.update_tracker_status(
                company, role, status, notes, follow_up,
                link=link, location=location, sponsorship=sponsorship, score=score,
            )
            self.send_json({"status": "success", "tracker": engine.get_tracker()})

        elif path == "/api/jobs/fetch_url":
            url = data.get("url", "")
            res = portals.fetch_and_guard_url(url)
            self.send_json(res)

        elif path == "/api/jobs/score":
            company = data.get("company", "Target Company")
            role = data.get("role", "Senior Product Manager")
            jd_text = data.get("jd_text", "")
            location = data.get("location", "Bengaluru")
            result = engine.score_jd(company, role, jd_text, location)
            self.send_json(result)

        elif path == "/api/jobs/scrutinize":
            company = (data.get("company") or "").strip()
            role = (data.get("role") or "").strip()
            location = (data.get("location") or "").strip()
            job_url = (data.get("job_url") or "").strip()
            jd_text = (data.get("jd_text") or "").strip()
            fetch_info = None
            if job_url and not jd_text:
                fetched = portals.fetch_and_guard_url(job_url)
                fetch_info = fetched
                if not fetched.get("ok"):
                    self.send_json({"ok": False, "error": fetched.get("error", "Could not fetch posting URL")})
                    return
                jd_text = fetched.get("description") or ""
                company = company or fetched.get("company") or "Target Company"
                role = role or fetched.get("title") or "Senior Product Manager"
                location = location or fetched.get("location") or "Bengaluru"
            if not jd_text:
                self.send_json({"ok": False, "error": "Provide a Job URL or paste JD text before running the panel."})
                return
            result = engine.run_agentic_jd_scrutiny(
                company or "Target Company",
                role or "Senior Product Manager",
                jd_text,
                location or "Bengaluru",
                job_url=job_url,
            )
            result["ok"] = True
            result["jd_text"] = jd_text
            result["fetch_info"] = fetch_info
            self.send_json(result)

        elif path == "/api/jobs/tailor":
            company = data.get("company", "Target Company")
            role = data.get("role", "Senior Product Manager")
            jd_text = data.get("jd_text", "")
            location = data.get("location", "Bengaluru")
            job_url = data.get("job_url", "")
            result = engine.tailor_application(company, role, jd_text, location, job_url=job_url)
            self.send_json(result)

        elif path == "/api/scrape/run":
            queries = data.get("queries")
            locations = data.get("locations")
            portals_enabled = data.get("portals")
            jobage_days = int(data.get("jobage_days") or 14)
            remote = data.get("remote") or None
            enrich_details = bool(data.get("enrich_details", True))
            res = engine.run_live_scrape(
                queries=queries,
                locations=locations,
                portals_enabled=portals_enabled,
                jobage_days=jobage_days,
                remote=remote,
                enrich_details=enrich_details,
                integrations_mgr=integrations_mgr,
            )
            self.send_json(res)

        elif path == "/api/scrape/rank":
            limit = int(data.get("limit") or 20)
            include_all = bool(data.get("include_all", False))
            res = engine.batch_rank_seen_jobs(limit=limit, include_all=include_all)
            self.send_json(res)

        elif path == "/api/upskill/run":
            mode = data.get("mode", "aggregate")
            target_input = data.get("target_input", "")
            company = data.get("company", "")
            role = data.get("role", "")
            res = engine.run_upskill_analysis(mode=mode, target_input=target_input, company=company, role=role)
            self.send_json(res)

        elif path == "/api/references/fact":
            category = data.get("category", "Updates")
            fact = data.get("fact", "")
            res = engine.append_candidate_fact(category, fact)
            self.send_json(res)

        elif path == "/api/scanner/run":
            res = engine.run_live_scan()
            self.send_json(res)

        elif path == "/api/scanner/toggle":
            engine.scanner_active = not engine.scanner_active
            self.send_json({"scanner_active": engine.scanner_active})

        elif path == "/api/prep/mock":
            question = data.get("question", "")
            answer = data.get("answer", "")
            evaluation = engine.evaluate_mock_answer(question, answer)
            self.send_json(evaluation)

        elif path == "/api/followup":
            company = data.get("company", "")
            role = data.get("role", "")
            applied_date = data.get("applied_date", "recent")
            days_elapsed = data.get("days_elapsed", "7")
            contact_name = data.get("contact_name", "Hiring Team")
            res = engine.generate_follow_up_pack(company, role, applied_date, days_elapsed, contact_name)
            self.send_json(res)

        elif path == "/api/integrations/config":
            res = integrations_mgr.save_config(data)
            self.send_json(res)

        elif path == "/api/integrations/test_gmail":
            email_val = data.get("email", "")
            pwd_val = data.get("app_password", "")
            res = integrations_mgr.test_gmail_connection(email_val, pwd_val)
            self.send_json(res)

        elif path == "/api/integrations/scan_gmail":
            res = integrations_mgr.scan_gmail_for_interviews()
            self.send_json(res)

        elif path == "/api/integrations/check_calendar":
            res = integrations_mgr.check_calendar_feed()
            self.send_json(res)

        elif path == "/api/crawler/live_crawl":
            jobs = integrations_mgr.crawl_public_job_boards()
            scored = []
            for j in jobs:
                fit = engine.score_jd(j["company"], j["title"], j["title"] + " " + j["location"], j["location"])
                if fit["score"] >= 7.0:
                    scored.append({**j, "fit": fit})
            self.send_json({"total_found": len(jobs), "high_fit_jobs": scored})

        elif path == "/api/interview/gap_analysis":
            company  = data.get("company", "Target Company")
            role     = data.get("role", "Senior Product Manager")
            jd_text  = data.get("jd_text", "")
            self.send_json(engine.generate_gap_analysis(company, role, jd_text))

        elif path == "/api/interview/company_research":
            company  = data.get("company", "")
            question = data.get("question", "")
            self.send_json(engine.answer_company_research(company, question))

        elif path == "/api/interview/star_draft":
            question = data.get("question", "")
            context  = data.get("context", "")
            self.send_json(engine.draft_star_answer(question, context))

        elif path == "/api/scrape/fresh24h":
            queries  = data.get("queries") or None
            location = data.get("location", "Bangalore")
            enabled  = data.get("portals") or None
            res = portals.search_fresh_24h(
                queries=queries,
                location=location,
                enabled_portals=enabled,
                exclude_companies=engine.get_watchlist_companies(),
            )
            self.send_json(res)

        elif path == "/api/watchlist/add":
            company = (data.get("company") or "").strip()
            companies = engine.add_watchlist_company(company)
            self.send_json({"ok": True, "companies": companies, "jobs": engine.get_watchlist_jobs()})

        elif path == "/api/watchlist/remove":
            company = (data.get("company") or "").strip()
            companies = engine.remove_watchlist_company(company)
            self.send_json({"ok": True, "companies": companies, "jobs": engine.get_watchlist_jobs()})

        elif path == "/api/watchlist/refresh":
            res = engine.refresh_watchlist_jobs(integrations_mgr=integrations_mgr)
            self.send_json(res)

        elif path == "/api/profile":
            updated = engine.save_profile(data)
            self.send_json({"ok": True, "profile": updated})

        elif path == "/api/profile/photo":
            raw_b64 = data.get("content_base64") or ""
            if "," in raw_b64:
                raw_b64 = raw_b64.split(",", 1)[1]
            try:
                raw_bytes = base64.b64decode(raw_b64)
            except Exception:
                self.send_json({"ok": False, "error": "Invalid base64 image data"})
                return
            updated = engine.save_profile_photo(data.get("filename", "avatar.png"), raw_bytes)
            self.send_json({"ok": True, "profile": updated})

        elif path == "/api/profile/upload_cv":
            raw_b64 = data.get("content_base64") or ""
            if "," in raw_b64:
                raw_b64 = raw_b64.split(",", 1)[1]
            try:
                raw_bytes = base64.b64decode(raw_b64)
            except Exception:
                self.send_json({"ok": False, "error": "Invalid base64 CV file"})
                return
            res = engine.save_uploaded_master_cv(data.get("filename", "master_cv.md"), raw_bytes)
            self.send_json(res)

        else:
            self.send_error(404, "Endpoint not found")

    def send_json(self, data):
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(json.dumps(data, indent=2).encode("utf-8"))

    def get_applications_list(self, base_dir=None, url_prefix="/download/applications"):
        apps = []
        target_dir = base_dir or engine.applications_dir
        if target_dir.exists():
            for d in sorted(target_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
                if d.is_dir():
                    files = [f.name for f in d.iterdir()]
                    docx_files = sorted([f for f in files if f.endswith(".docx")], reverse=True)
                    meta = {}
                    meta_path = d / "meta.json"
                    if meta_path.exists():
                        try:
                            meta = json.loads(meta_path.read_text(encoding="utf-8"))
                        except Exception:
                            meta = {}
                    tracker_meta = {}
                    tm_path = d / "tracker_meta.json"
                    if tm_path.exists():
                        try:
                            tracker_meta = json.loads(tm_path.read_text(encoding="utf-8"))
                        except Exception:
                            tracker_meta = {}

                    company = meta.get("company") or tracker_meta.get("company") or ""
                    role = meta.get("role") or tracker_meta.get("role") or ""
                    location = meta.get("location") or tracker_meta.get("location") or "Bengaluru"
                    score = meta.get("score") or tracker_meta.get("score")
                    sb = meta.get("salary_benchmark")

                    # Backfill company/role/location/salary for legacy packs without meta.json
                    if not company or not role:
                        jd_path = d / "jd.md"
                        if jd_path.exists():
                            jd_head = jd_path.read_text(encoding="utf-8")[:1500]
                            title_m = re.search(r"^#\s+(.+?)\s+[–-]\s+(.+)$", jd_head, re.MULTILINE)
                            if title_m:
                                company = company or title_m.group(1).strip()
                                role = role or title_m.group(2).strip()
                            loc_m = re.search(r"\*\*Location:\*\*\s*(.+)", jd_head)
                            if loc_m:
                                location = loc_m.group(1).strip()
                    if score is None and (d / "fit.md").exists():
                        fit_head = (d / "fit.md").read_text(encoding="utf-8")[:600]
                        sc_m = re.search(r"Score:\s*([0-9.]+)\s*/\s*10", fit_head)
                        if sc_m:
                            score = sc_m.group(1)
                    if not sb:
                        sb = salary.estimate_market_salary(
                            company or d.name.replace("-", " ").title(),
                            role or "Senior Product Manager",
                            location,
                        )

                    apps.append({
                        "slug": d.name,
                        "company": company or d.name.replace("-", " ").title(),
                        "role": role,
                        "location": location,
                        "score": score,
                        "status": tracker_meta.get("status") or "applied",
                        "applied_date": tracker_meta.get("applied_date") or "",
                        "salary_benchmark": sb,
                        "url_prefix": url_prefix,
                        "files": files,
                        "docx": docx_files[0] if docx_files else None,
                        "has_resume": "resume.md" in files,
                        "has_cover_note": "cover_note.md" in files,
                        "has_fit": "fit.md" in files,
                        "has_outreach": "outreach.md" in files,
                        "has_answers": "application_answers.md" in files,
                        "has_quality_check": "pre_submit_check.md" in files,
                        "has_panel_review": "panel_review.md" in files,
                        "has_portal_descriptions": "portal_descriptions.md" in files,
                    })
        return apps

    def get_cv_variants(self):
        return [
            {
                "id": "payments_ai",
                "title": "Payments Platforms, Merchant Acquiring & Agentic AI (Canonical Master)",
                "target_roles": "Senior Product Manager (I6), Payments Platform PM, Agentic AI Payments PM",
                "docx": "/download/profile/master_cv_payments_ai.docx",
                "md": "/download/profile/master_cv_payments_ai.md",
                "description": "Emphasizes 6 domestic schemes ($30M net rev), 65K TPS self-service settlement (400+ banks), 0-to-1 Claude agentic validation ($7.5M prevented in 1 week, p95 <1.2s), and ISO 8583/20022 & BASE I/II rails.",
            },
            {
                "id": "leadership",
                "title": "Product Leadership & Stretch PM (Group / Principal / Director)",
                "target_roles": "Principal PM, Group Product Manager, Director of PM (Stretch Application)",
                "docx": "/download/profile/master_cv_leadership.docx",
                "md": "/download/profile/master_cv_leadership.md",
                "description": "Leads with Cognizant 12 direct reports (10 Kolkata, 2 Chennai), 4 scrum teams (~24 people) RICE roadmap with VP sign-off, 300h->1h validator moving 25 analysts to Project Lead roles, and $30M net revenue contribution.",
            },
            {
                "id": "generalist",
                "title": "Generalist Senior Technical Product Manager",
                "target_roles": "Senior Product Manager, Technical PM, Platform & AI PM",
                "docx": "/download/profile/master_cv_generalist.docx",
                "md": "/download/profile/master_cv_generalist.md",
                "description": "Balanced view of 0->1 applied AI (shadow-mode evals, guardrails, p95 <1.2s), ~50% faster Claude delivery, 5-microservice monolith split (~85% logic), and RICE roadmap governance.",
            },
        ]

    def get_prep_brief(self, company, role):
        company_clean = company or "Target Company"
        questions = [
            {
                "id": "q1",
                "category": "Agentic AI in Production (0 to 1)",
                "question": f"How have you designed evaluation frameworks and deterministic guardrails when putting LLMs/agents into regulated payment workflows like {company_clean}?",
                "star_hook": "0-to-1 Claude transaction-validation system with shadow-mode evals protecting deterministic controls: prevented $7.5M high-risk exposure in 1 week (p95 <1.2s, TTFT <350ms).",
            },
            {
                "id": "q2",
                "category": "Product Sense & Platform Scale",
                "question": f"How would you approach modernizing a legacy payment processing & settlement platform at {company_clean}?",
                "star_hook": "6 domestic schemes ($30M net rev contribution); 65K TPS self-service settlement platform (400+ banks, 24h SLA, 8 FTEs regular / 15 peak removed); 5-microservice split (~85% monolith logic).",
            },
            {
                "id": "q3",
                "category": "Operational Automation & Delivery Velocity",
                "question": "Tell me about a time you identified a massive recurring operational bottleneck and automated it at scale.",
                "star_hook": "Cognizant Automated Transaction Validator (8 bots): 300 analyst-hours/day -> 1h run, -57% cycles, 25 of 30 analysts moved to Project Lead roles; Visa Claude workflows cut schedules ~50% (~10 FTEs in Jira).",
            },
            {
                "id": "q4",
                "category": "Crisis / Escalation & Revenue Protection",
                "question": "How do you handle severe P1 production failures or SWAT escalations that threaten merchant revenue?",
                "star_hook": "$9.2M Visa protection (automated settlement regeneration), estimated $11M Cognizant protection, $1.5M recovery in ~1 month (auth-to-settlement code gap), Quick Chip 68% -> 95% in 6 weeks.",
            },
            {
                "id": "q5",
                "category": "Regulatory Trade-Off & Influence Without Authority",
                "question": "Tell me about a compliance pivot or a time you drove a high-stakes launch outside your direct authority.",
                "star_hook": "UDAAP/fair-lending pivot to hybrid MVP (0 escalations); Apple Pay India RBI data-center readiness (0 pilot errors); stepped in on Acquirer Onboarding Platform (400+ banks, +25% speed).",
            },
        ]
        return {
            "company": company_clean,
            "role": role or "Senior Product Manager",
            "questions": questions,
        }

    def get_integrations_status(self):
        return {
            "linkedin": {
                "name": "LinkedIn Public Guest Search",
                "status": "Active (Safe Unauthenticated Mode)",
                "description": "Queries public LinkedIn jobs-guest endpoints & runs posting_guard sanitization.",
            },
            "freehire": {
                "name": "Freehire ATS Aggregator API",
                "status": "Active (~50 ATS Platforms)",
                "description": "Searches live Greenhouse, Lever, Ashby, and employer ATS postings via freehire.me.",
            },
            "gmail": {
                "name": "Gmail Inbox & Thread Tracker",
                "status": "Local IMAP Ready",
                "description": "Scans for interview invites and recruiter responses.",
            },
            "calendar": {
                "name": "Google Calendar Sync",
                "status": "iCal Ready",
                "description": "Monitors interview calendar events.",
            },
        }


    def get_screening_questions(self):
        return {
            "sections": [
                {
                    "id": "pre_screen",
                    "title": "Before Every Screening Call",
                    "icon": "📋",
                    "questions": [
                        {
                            "id": "salary",
                            "label": "Salary",
                            "prompt": "What is your expected compensation?",
                            "your_answer": (
                                "My target total compensation is INR 50–80L (or equivalent USD 60–95K) "
                                "for Senior PM / I6+ roles in Bengaluru, negotiable based on the full "
                                "package. For international roles, I expect market-rate + relocation "
                                "support. Happy to discuss once I understand the full scope."
                            ),
                            "tip": "Give a range, not a single number. Anchor on market data first.",
                        },
                        {
                            "id": "notice",
                            "label": "Notice Period",
                            "prompt": "What is your notice period?",
                            "your_answer": (
                                "I am currently on a career break (since October 2026) so I am "
                                "immediately available. I can start within 2–4 weeks to allow time for "
                                "documentation and onboarding setup."
                            ),
                            "tip": "Be clear and confident. If on notice, state buyout option if applicable.",
                        },
                        {
                            "id": "rtw",
                            "label": "Right to Work (RTW)",
                            "prompt": "Are you eligible to work in [country] without sponsorship?",
                            "your_answer": (
                                "I am an Indian citizen based in Bengaluru. For India-based roles, no "
                                "sponsorship is needed. For roles in UAE, UK, Singapore, or the US, I "
                                "would require employer visa sponsorship — I am open to discussing "
                                "timelines and support requirements."
                            ),
                            "tip": "Never say 'I think so' — be precise about which countries need sponsorship.",
                        },
                        {
                            "id": "relocate",
                            "label": "Relocate",
                            "prompt": "Are you open to relocation?",
                            "your_answer": (
                                "Yes — I am open to relocating internationally (UAE, Singapore, UK, "
                                "or Europe) with appropriate visa support, within a 4–8 week lead time. "
                                "Within India, I can relocate immediately."
                            ),
                            "tip": "Be specific about geographies and lead time. Vague answers raise red flags.",
                        },
                        {
                            "id": "why_you",
                            "label": "Why You?",
                            "prompt": "Why should we consider you for this role?",
                            "your_answer": (
                                "I bring a rare combination: 10 years of PM experience in regulated "
                                "payment rails (ISO 8583, BASE I/II, settlement, domestic schemes) AND "
                                "hands-on agentic AI delivery — I built a Claude-based validation system "
                                "that prevented $7.5M in exposure in one week of live data. Most PMs "
                                "have one or the other; very few can design evaluation frameworks, "
                                "protect deterministic controls, AND own a 400+ acquiring-bank platform "
                                "roadmap with VP sign-off and commercial metrics."
                            ),
                            "tip": "Own your intersection. 'Why you?' is a positioning question, not a feature list.",
                        },
                        {
                            "id": "why_company",
                            "label": "Why This Company?",
                            "prompt": "Why [Company] specifically?",
                            "your_answer": (
                                "[CUSTOMISE: Reference a specific product decision, recent launch, "
                                "or strategic move that aligns with your acquiring / AI background. "
                                "E.g. for Razorpay: 'Your move into international acquiring and cross-border "
                                "settlement is exactly the infrastructure problem I spent 5 years solving "
                                "at Visa — I want to bring that inside your platform.']"
                            ),
                            "tip": "Generic answers fail. Mention one specific thing — product, strategy, or recent news.",
                        },
                        {
                            "id": "why_job",
                            "label": "Why This Job?",
                            "prompt": "Why are you interested in this particular role?",
                            "your_answer": (
                                "This role sits at the intersection of two things I do well: "
                                "regulated platform product ownership and applied AI in production. "
                                "The scope — [CUSTOMISE per JD] — matches the complexity I thrive in: "
                                "multi-stakeholder, technically deep, commercially measured."
                            ),
                            "tip": "Connect the role's specific scope to your specific experience — not just the domain.",
                        },
                        {
                            "id": "questions_for_recruiter",
                            "label": "Questions for the Recruiter",
                            "prompt": "What questions do you have for us?",
                            "your_answer": (
                                "1. What does success look like in the first 90 days for this role?\n"
                                "2. How is the product team structured — does the PM own strategy and "
                                "execution, or is there a separate TPM layer?\n"
                                "3. What is the biggest unsolved problem on the roadmap right now?\n"
                                "4. What is the interview process from here — number of rounds, format, "
                                "and who I would meet?\n"
                                "5. Is there a take-home case or technical assessment stage?"
                            ),
                            "tip": "Always have 3–5 real questions ready. Asking zero signals low interest.",
                        },
                    ],
                }
            ]
        }

    def get_triple_a(self, company: str, role: str) -> dict:
        company_clean = company or "the company"
        role_clean    = role or "this role"
        return {
            "framework": "Triple-A: Acknowledgement → Action → Accountability",
            "company": company_clean,
            "role": role_clean,
            "sections": [
                {
                    "id": "acknowledgement",
                    "label": "A1 — Acknowledgement",
                    "icon": "🤝",
                    "guidance": "Open by acknowledging market conditions and thanking them for the opportunity. This disarms defensiveness and shows emotional intelligence.",
                    "draft": (
                        f"Thank you for the opportunity to be considered for the {role_clean} role at "
                        f"{company_clean}. I know the hiring bar for senior product roles — especially in "
                        "fintech and applied AI — is high, and I appreciate you taking the time."
                    ),
                },
                {
                    "id": "action",
                    "label": "A2 — Action",
                    "icon": "🎯",
                    "guidance": "State 3 clear, grounded delivery points you will own in the first 90–180 days. Each should map to a verified achievement from your CV.",
                    "draft": (
                        f"Here is what I will deliver at {company_clean}:\n\n"
                        "1. **Deep discovery first (Days 1–30):** I will map the full payment flow — "
                        "authorisation, clearing, settlement, exceptions — interview 10+ internal and "
                        "external stakeholders, and produce a written problem statement with prioritised "
                        "gaps. No roadmap before the diagnosis.\n\n"
                        "2. **Quick win that builds trust (Days 30–60):** I will identify one high-pain, "
                        "low-risk operational automation or compliance gap — the kind I have fixed before "
                        "(e.g. self-service settlement reducing 8 FTEs, +25% onboarding speed) — and "
                        "ship it with measurable before/after metrics.\n\n"
                        "3. **Roadmap with executive alignment (Days 60–90):** I will present a "
                        "RICE-prioritised 12-month roadmap with VP-level sign-off, linking each initiative "
                        "to revenue, risk reduction, or operational savings — grounded in numbers, not "
                        "themes."
                    ),
                },
                {
                    "id": "accountability",
                    "label": "A3 — Accountability",
                    "icon": "📊",
                    "guidance": "Offer a 6-month performance review. This signals confidence and shifts the conversation from risk to investment.",
                    "draft": (
                        "I am confident enough in this plan to offer a formal 6-month check-in against "
                        "agreed metrics. If the roadmap I commit to is not on track by month six, I would "
                        "want to know that — and I would put that conversation on the calendar myself. "
                        "I am not looking for a job; I am looking for a problem worth solving."
                    ),
                },
            ],
        }

    def get_follow_up_draft(
        self,
        company: str,
        role: str,
        interviewer: str = "Hiring Team",
        contact: str = "",
    ) -> dict:
        company_clean = company or "the company"
        role_clean    = role or "the role"
        int_name      = interviewer or "Hiring Team"
        li_name       = contact or int_name.split()[0] if interviewer and " " in interviewer else int_name

        email_draft = f"""Subject: Thank You — {role_clean} Interview | Avijit Mukherjee

Hi {int_name},

Thank you for the time today. I genuinely enjoyed the conversation — particularly [INSERT: one specific topic or question from the interview that energised you].

A quick follow-up point I wanted to leave with you: [INSERT: one crisp proof point or clarification you wish you had said more clearly].

I remain very interested in {role_clean} at {company_clean} and believe my background in [payments rails / agentic AI / platform scale] maps directly to what your team is building.

Happy to send any additional material or take a follow-up call at your convenience.

Best regards,
Avijit Mukherjee
+91 9038415509 | vjtmkhrj33@gmail.com | linkedin.com/in/avijitmukherjeepm"""

        linkedin_draft = f"""Hi {li_name}, thanks for the conversation today about the {role_clean} role at {company_clean}. I appreciated your insight on [INSERT: specific topic]. Looking forward to next steps — feel free to connect if it would be useful. Best, Avijit"""

        return {
            "company": company_clean,
            "role": role_clean,
            "interviewer": int_name,
            "email_draft": email_draft,
            "linkedin_draft": linkedin_draft,
            "tips": [
                "Send the email within 2 hours of the interview — same day is best.",
                "Personalise the [INSERT] placeholders before sending — generic thank-yous are obvious.",
                "Keep the LinkedIn message under 150 characters so it fits the preview without truncation.",
                "If you forgot to mention something important, the email is your chance — keep it to one point.",
                "BCC yourself so you have a sent-email record for follow-up scheduling.",
            ],
        }


def sync_master_cv_artifacts():
    """Ensures master_cv.docx exists without overwriting a user-uploaded Master CV."""
    try:
        profile_dir = BASE_DIR / "profile"
        master_md = profile_dir / "master_cv.md"
        master_docx = profile_dir / "master_cv.docx"
        if not master_md.exists():
            return
        if not master_docx.exists():
            engine.generate_docx(master_md.read_text(encoding="utf-8"), master_docx)
    except Exception as exc:
        print(f"[Warn] Could not auto-sync master CV DOCX artifacts: {exc}")


def run_server(port=8080):
    sync_master_cv_artifacts()
    engine.sync_and_archive_packs(limit=10)
    server_address = ("", port)
    httpd = HTTPServer(server_address, JobAgentHTTPHandler)
    print("======================================================")
    print("  Job Hunter & Application Tracker Dashboard running!")
    print(f"  Access UI at: http://localhost:{port}")
    print("======================================================")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server...")
        httpd.server_close()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    if len(sys.argv) > 1:
        try:
            port = int(sys.argv[1])
        except ValueError:
            pass
    run_server(port)
