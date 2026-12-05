import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import salary


class TestSalaryModule(unittest.TestCase):
    def test_detect_role_level(self):
        self.assertEqual(salary.detect_role_level("VP of Product"), "director")
        self.assertEqual(salary.detect_role_level("Director of Product Management"), "director")
        self.assertEqual(salary.detect_role_level("Staff Product Manager - Payments"), "staff")
        self.assertEqual(salary.detect_role_level("Lead Product Manager"), "senior")
        self.assertEqual(salary.detect_role_level("Senior Product Manager"), "senior")
        self.assertEqual(salary.detect_role_level("Product Manager"), "pm")
        self.assertEqual(salary.detect_role_level("Associate Product Manager"), "apm")

    def test_detect_region_code(self):
        self.assertEqual(salary.detect_region_code("Bengaluru, India"), "IN")
        self.assertEqual(salary.detect_region_code("Dubai, UAE"), "AE")
        self.assertEqual(salary.detect_region_code("Singapore"), "SG")
        self.assertEqual(salary.detect_region_code("London, UK"), "UK")
        self.assertEqual(salary.detect_region_code("San Francisco, CA"), "US")
        self.assertEqual(salary.detect_region_code("", "CTC 45 LPA in Mumbai"), "IN")

    def test_extract_stated_comp(self):
        self.assertIsNotNone(salary.extract_stated_comp("Compensation: ₹45-60 LPA + ESOPs"))
        self.assertIsNotNone(salary.extract_stated_comp("Base salary $180,000 - $220,000"))
        self.assertIsNone(salary.extract_stated_comp("We offer competitive compensation and great benefits."))

    def test_estimate_market_salary_india_and_global(self):
        res_in = salary.estimate_market_salary("Razorpay", "Senior Product Manager", "Bengaluru, India", "")
        self.assertEqual(res_in["region"], "IN")
        self.assertEqual(res_in["level_key"], "senior")
        self.assertIn("range_display", res_in)
        self.assertIn("avg_display", res_in)
        self.assertGreater(res_in["approx_usd_k"], 0)

        res_us = salary.estimate_market_salary("Stripe", "Staff Product Manager", "San Francisco, US", "Base $240k - $280k")
        self.assertEqual(res_us["region"], "US")
        self.assertEqual(res_us["level_key"], "staff")
        self.assertIsNotNone(res_us["stated_in_jd"])

    def test_build_salary_lookup_links(self):
        links = salary.build_salary_lookup_links("Razorpay", "Senior Product Manager", "IN")
        self.assertIsInstance(links, dict)
        self.assertTrue(len(links) >= 1)
        for url in links.values():
            self.assertTrue(str(url).startswith("http"))


if __name__ == "__main__":
    unittest.main()
