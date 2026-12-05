import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import portals


class TestPortalsModule(unittest.TestCase):
    def test_is_safe_public_url_blocks_ssrf_and_invalid(self):
        for bad in [
            "http://localhost:8080/api/stats",
            "http://127.0.0.1/secret",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/admin",
            "http://192.168.1.10/",
            "file:///etc/passwd",
            "ftp://example.com/file",
            "not-a-url",
        ]:
            ok, reason = portals.is_safe_public_url(bad)
            self.assertFalse(ok, f"Expected SSRF/URL guard to reject {bad}, got ok=True")
            self.assertTrue(len(reason) > 0)

        ok, _ = portals.is_safe_public_url("https://boards.greenhouse.io/stripe/jobs/12345")
        self.assertTrue(ok)

    def test_normalize_linkedin_id_and_freehire_slug(self):
        self.assertEqual(
            portals.normalize_linkedin_id("https://www.linkedin.com/jobs/view/3987654321/?trk=public"),
            "3987654321",
        )
        self.assertEqual(portals.normalize_linkedin_id("3987654321"), "3987654321")
        self.assertIsNone(portals.normalize_linkedin_id("https://example.com/no-id"))

        slug = portals.normalize_freehire_slug("https://freehire.me/jobs/senior-pm-fintech-123")
        self.assertEqual(slug, "senior-pm-fintech-123")

    def test_ats_target_extractors(self):
        self.assertEqual(
            portals.extract_greenhouse_target("https://boards.greenhouse.io/stripe/jobs/5432109"),
            ("stripe", "5432109"),
        )
        self.assertEqual(
            portals.extract_lever_target("https://jobs.lever.co/razorpay/abcd1234-ef56-7890-abcd-1234567890ab"),
            ("razorpay", "abcd1234-ef56-7890-abcd-1234567890ab"),
        )
        self.assertEqual(
            portals.extract_ashby_target("https://jobs.ashbyhq.com/linear/12345-abc"),
            ("linear", "12345-abc"),
        )
        self.assertIsNone(portals.extract_greenhouse_target("https://example.com/careers"))

    def test_parse_linkedin_cards_handles_empty_and_sample(self):
        self.assertEqual(portals.parse_linkedin_cards(""), [])
        sample_html = """
        <div class="base-card" data-entity-urn="urn:li:jobPosting:1234567890">
          <a class="base-card__full-link" href="https://www.linkedin.com/jobs/view/1234567890/"></a>
          <h3 class="base-search-card__title">Senior Product Manager</h3>
          <h4 class="base-search-card__subtitle"><a>Stripe</a></h4>
          <span class="job-search-card__location">Bengaluru, Karnataka, India</span>
          <time class="job-search-card__listdate" datetime="2026-12-05">1 day ago</time>
        </div>
        """
        cards = portals.parse_linkedin_cards(sample_html)
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["title"], "Senior Product Manager")
        self.assertEqual(cards[0]["company"], "Stripe")

    def test_matches_location(self):
        self.assertTrue(portals.matches_location("Bengaluru, Karnataka, India", "Bengaluru"))
        self.assertTrue(portals.matches_location("Remote - India", "Bengaluru"))
        self.assertFalse(portals.matches_location("San Francisco, CA, United States", "Bengaluru"))
        self.assertTrue(portals.matches_location("Dubai, UAE", "Dubai, UAE"))
        self.assertFalse(portals.matches_location("London, UK", "Dubai, UAE"))
        self.assertEqual(portals.countries_for_location("Bengaluru, India"), ["IN"])

    def test_is_within_days(self):
        now_iso = datetime.now(timezone.utc).isoformat()
        old_iso = (datetime.now(timezone.utc) - timedelta(days=20)).isoformat()
        self.assertTrue(portals.is_within_days(now_iso, 7))
        self.assertFalse(portals.is_within_days(old_iso, 7))
        self.assertTrue(portals.is_within_days("2 hours ago", 1))
        self.assertFalse(portals.is_within_days("10 days ago", 3))

    def test_build_referral_links(self):
        links = portals.build_referral_links("Stripe", "Senior Product Manager")
        self.assertIsInstance(links, dict)
        self.assertTrue(len(links) >= 1)


if __name__ == "__main__":
    unittest.main()
