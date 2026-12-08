import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.engine import JobAgentEngine


SAMPLE_FINTECH_JD = """
Senior Product Manager - Payments & Risk
Location: Bengaluru, India (Hybrid)
Compensation: ₹55 - 70 LPA + ESOPs

About the Role:
We are looking for a Senior Product Manager to lead our UPI, merchant checkout, payment gateway,
and real-time fraud & risk orchestration platform. You will own payment success rates,
authorization optimization, cross-border settlement, and AI/ML risk scoring models.

Requirements:
- 7+ years of Product Management experience in fintech, payments, banking, or SaaS platforms
- Proven track record improving checkout conversion, latency, and payment authorization rates
- Experience working with APIs, webhooks, SQL/analytics, and cross-functional engineering teams
- Strong stakeholder management across Compliance, Risk, Engineering, and Business teams
"""

SAMPLE_UNRELATED_JD = """
Registered Nurse - ICU
Location: Berlin, Germany
Must be fluent in German (C1 level) and hold a valid German nursing license.
US Security Clearance required. No visa sponsorship available.
"""


def make_isolated_engine(tmp_path: Path) -> JobAgentEngine:
    # Copy minimal read-only profile & skill references into tmp_path
    (tmp_path / "profile").mkdir(parents=True, exist_ok=True)
    for fname in ("master_cv.md", "achievements.md", "targets.md", "profile.json", "watchlist.json"):
        src = ROOT / "profile" / fname
        if src.exists():
            shutil.copy2(src, tmp_path / "profile" / fname)
    (tmp_path / "jobs").mkdir(parents=True, exist_ok=True)
    if (ROOT / "jobs" / "shortlist.md").exists():
        shutil.copy2(ROOT / "jobs" / "shortlist.md", tmp_path / "jobs" / "shortlist.md")
    (tmp_path / "applications").mkdir(parents=True, exist_ok=True)
    (tmp_path / "applications_history").mkdir(parents=True, exist_ok=True)
    (tmp_path / "upskill").mkdir(parents=True, exist_ok=True)
    (tmp_path / "tracker.csv").write_text(
        "company,role,status,date_added,follow_up_date,notes,link,location,sponsorship,score\n",
        encoding="utf-8",
    )

    eng = JobAgentEngine()
    eng.base_dir = tmp_path
    eng.tracker_path = tmp_path / "tracker.csv"
    eng.shortlist_path = tmp_path / "jobs" / "shortlist.md"
    eng.profile_dir = tmp_path / "profile"
    eng.profile_json_path = eng.profile_dir / "profile.json"
    eng.watchlist_json_path = eng.profile_dir / "watchlist.json"
    eng.master_cv_path = eng.profile_dir / "master_cv.md"
    eng.master_cv_docx_path = eng.profile_dir / "master_cv.docx"
    eng.achievements_path = eng.profile_dir / "achievements.md"
    eng.targets_path = eng.profile_dir / "targets.md"
    eng.applications_dir = tmp_path / "applications"
    eng.history_dir = tmp_path / "applications_history"
    eng.upskill_dir = tmp_path / "upskill"
    # Keep skills_dir pointing to real repo .agents/skills (read-only), redirect log writes
    eng.candidate_facts_path = tmp_path / "candidate-facts.md"
    eng.applications_log_path = tmp_path / "applications-log.md"
    return eng


class TestJobAgentEngine(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.engine = make_isolated_engine(self.tmp_path)

    def tearDown(self):
        self._tmp.cleanup()

    def test_score_jd_strong_vs_weak_and_gates(self):
        good = self.engine.score_jd("Razorpay", "Senior Product Manager - Payments", SAMPLE_FINTECH_JD, "Bengaluru")
        self.assertIn("score", good)
        self.assertGreaterEqual(good["score"], 6.0)
        self.assertIn("verdict", good)

        bad = self.engine.score_jd("Hospital", "Registered Nurse", SAMPLE_UNRELATED_JD, "Berlin, Germany")
        self.assertLess(bad["score"], good["score"])

    def test_run_agentic_jd_scrutiny_structure(self):
        res = self.engine.run_agentic_jd_scrutiny(
            "Razorpay", "Senior Product Manager - Payments", SAMPLE_FINTECH_JD, "Bengaluru"
        )
        self.assertIsInstance(res, dict)
        self.assertIn("global_score_5", res)
        self.assertIn("final_decision", res)
        self.assertIn("personas", res)
        self.assertEqual(len(res["personas"]), 5)
        md = self.engine.format_scrutiny_markdown(res)
        self.assertIsInstance(md, str)
        self.assertGreater(len(md), 50)

    def test_tailor_application_and_pre_submit_check(self):
        res = self.engine.tailor_application(
            "TestPay", "Senior Product Manager", SAMPLE_FINTECH_JD, "Bengaluru"
        )
        self.assertIsInstance(res, dict)
        app_dirs = [d for d in self.engine.applications_dir.iterdir() if d.is_dir()]
        self.assertEqual(len(app_dirs), 1)
        pack_dir = app_dirs[0]
        for expected_file in (
            "fit.md",
            "resume.md",
            "cover_note.md",
            "panel_review.md",
            "pre_submit_check.md",
            "portal_descriptions.md",
            "meta.json",
        ):
            self.assertTrue((pack_dir / expected_file).exists(), f"Missing {expected_file} in tailored pack")

        self.assertIn("portal_descriptions_md", res["files"])
        resume_txt = (pack_dir / "resume.md").read_text(encoding="utf-8")
        self.assertNotIn("*October 2021 – September 2026*", resume_txt)
        self.assertNotIn("*January 2013 – September 2021*", resume_txt)
        self.assertIn("*January 2025 – September 2026*", resume_txt)
        self.assertNotIn("Languages:", resume_txt)
        self.assertNotIn("AWARDS & LANGUAGES", resume_txt)

        portal_txt = (pack_dir / "portal_descriptions.md").read_text(encoding="utf-8")
        self.assertIn("VISA (Oct 2021 - Sep 2026)", portal_txt)
        self.assertIn("COGNIZANT (Jan 2013 - Sep 2021", portal_txt)
        self.assertIn("Top priority (direct JD matches)", portal_txt)

        qc = self.engine.run_pre_submit_quality_check(
            "TestPay",
            "Senior Product Manager",
            "Resume with [Company Name] placeholder TBD",
            "Cover note for [Role]",
        )
        self.assertIsInstance(qc, dict)

    def test_tracker_crud_and_dedup(self):
        self.engine.update_tracker_status("Stripe", "Staff PM", "shortlisted", notes="Initial", score="8.5")
        rows = self.engine.get_tracker()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["company"], "Stripe")

        # Update same company+role should update existing row, not duplicate
        self.engine.update_tracker_status("Stripe", "Staff PM", "applied", notes="Applied via referral", score="8.5")
        rows = self.engine.get_tracker()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "applied")

    def test_watchlist_crud(self):
        self.engine.add_watchlist_company("Acme FinTech")
        self.assertTrue(self.engine.is_target_company("Acme FinTech"))
        self.engine.remove_watchlist_company("Acme FinTech")
        self.assertFalse(self.engine.is_target_company("Acme FinTech"))

    def test_interview_prep_and_upskill_flows(self):
        ans = self.engine.generate_application_answers("Razorpay", "Senior PM", SAMPLE_FINTECH_JD)
        self.assertIsInstance(ans, (dict, str))

        followup = self.engine.generate_follow_up_pack("Razorpay", "Senior PM", "2026-12-01", "5", "Hiring Team")
        self.assertIsInstance(followup, dict)

        mock_eval = self.engine.evaluate_mock_answer(
            "Tell me about a time you improved payment conversion.",
            "At my previous fintech company, I led a checkout redesign using A/B tests and reduced latency by 35%, lifting conversion by 4.2%.",
        )
        self.assertIsInstance(mock_eval, dict)

        star = self.engine.draft_star_answer("Tell me about a high-stakes product launch.")
        self.assertIsInstance(star, dict)

        gap = self.engine.generate_gap_analysis("Razorpay", "Senior PM", SAMPLE_FINTECH_JD)
        self.assertIsInstance(gap, dict)

        research = self.engine.answer_company_research("Razorpay", "What is their core payments moat?")
        self.assertIsInstance(research, dict)

        upskill = self.engine.run_upskill_analysis(mode="jd", target_input=SAMPLE_FINTECH_JD, company="Razorpay", role="Senior PM")
        self.assertIsInstance(upskill, dict)

    def test_profile_and_cv_upload(self):
        prof = self.engine.get_profile()
        self.assertIsInstance(prof, dict)
        updated = self.engine.save_profile({"full_name": "Test Candidate", "headline": "Senior PM"})
        self.assertEqual(updated["full_name"], "Test Candidate")

        res_bad = self.engine.save_uploaded_master_cv("resume.exe", b"MZ...")
        self.assertFalse(res_bad.get("ok"))

        res_md = self.engine.save_uploaded_master_cv("master_cv.md", b"# Test Candidate\nSenior Product Manager in Payments.\n")
        self.assertTrue(res_md.get("ok"))


if __name__ == "__main__":
    unittest.main()
