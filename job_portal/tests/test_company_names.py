import unittest

from job_portal.util import company_from_token


class CompanyFromToken(unittest.TestCase):
    def test_readable_names_from_board_tokens(self):
        cases = {
            "runway-ml": "Runway ML", "bjakcareer": "Bjak", "weekday-1": "Weekday", "acme-careers": "Acme",
            "scale-ai": "Scale AI", "ruby-labs": "Ruby Labs", "360learning": "360Learning", "2ndwave": "2ndwave",
            "1st%20formations": "1st Formations", "clera": "Clera",
        }
        for token, name in cases.items():
            self.assertEqual(company_from_token(token), name, token)

    def test_a_suffix_alone_is_kept(self):
        self.assertEqual(company_from_token("jobs"), "Jobs")          # nothing left to strip to
        self.assertEqual(company_from_token("hq-careers"), "HQ")


if __name__ == "__main__":
    unittest.main()
