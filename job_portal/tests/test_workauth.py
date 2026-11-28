"""Work authorization signals (job_portal/workauth.py). Every sentence below is
taken from, or closely modelled on, a real posting in the store at calibration
time (2026-09-21), including the false positives the rules must skip.

    ./venv/bin/python -m unittest job_portal.tests.test_workauth
"""

from __future__ import annotations

import unittest

from job_portal.workauth import CITIZEN, CLEARANCE, EVERIFY, NO_SPONSOR, SPONSOR_OK, classify, labels


def has(text: str, bit: int) -> bool:
    return bool(classify(text) & bit)


class Citizenship(unittest.TestCase):
    def test_required(self):
        for t in (
            "Must be a U.S. Citizen and able to obtain and maintain a U.S. Top Secret security clearance.",
            "Due to the nature of the work and contract requirements, U.S. Citizenship is required.",
            "Due to government contract requirements, only U.S. citizens are eligible for this role.",
            "U.S. Person status required (U.S. citizen, permanent resident, refugee, or asylee).",
            "To conform to ITAR you must be a U.S. citizen, lawful permanent resident of the U.S., or eligible.",
            "This position requires candidates to be U.S. citizens and to possess an active Secret clearance.",
        ):
            with self.subTest(t=t):
                self.assertTrue(has(t, CITIZEN))

    def test_equal_opportunity_boilerplate_is_not_a_requirement(self):
        for t in (
            "We consider applicants without regard to race, color, religion, national origin, citizenship, age.",
            "Jack Link's provides equal employment opportunity to all persons regardless of citizenship status.",
            "We do not discriminate on the basis of citizenship status or any other protected characteristic.",
            "U.S. citizenship is not required for this role.",
            "Applicants receive consideration without regard to national origin or citizenship status, "
            "as required by law.",
            "Must have a degree recognized by Immigration, Refugees and Citizenship Canada (IRCC).",
            "Permanent residency in one of the following states is required: TX, OK.",
        ):
            with self.subTest(t=t):
                self.assertFalse(has(t, CITIZEN))


class Clearance(unittest.TestCase):
    def test_clearance(self):
        for t in (
            "Eligible to obtain and maintain an active U.S. Secret security clearance.",
            "Clearance Requirement: This position requires an active TS/SCI with a polygraph.",
            "Clearance: TS/SCI Program: USFF",
            "Clearance: Active Secret Clearance required",
            "Ability to secure and maintain a U.S. DOE Q-level security clearance.",
            "All applicants must have held or have an Active DoD clearance at secret level or above.",
        ):
            with self.subTest(t=t):
                self.assertTrue(has(t, CLEARANCE))

    def test_other_clearances_are_skipped(self):
        for t in (
            "A successful background clearance is required as part of the onboarding process.",
            "Assist with First Piece Inspection (FPI) and line clearance.",
            "Prepares and implements switching and clearance orders.",
            "Create Rights and Clearances spreadsheet, organizing footage and stills.",
            "Ability to get appropriate vaccinations and medical clearance to work in an OR.",
            "No security clearance is required for this role.",
        ):
            with self.subTest(t=t):
                self.assertFalse(has(t, CLEARANCE))


class Sponsorship(unittest.TestCase):
    def test_no_sponsorship(self):
        for t in (
            "Sponsorship is not offered for this role.",
            "Sponsorship is not available.",
            "Sponsorship for US employment authorization is not available now or in the future for this position.",
            "No visa sponsorship or any kind of sponsorship for employment authorization is available for this role.",
            "Applicants must have work authorization that does not now or in the future require sponsorship of a visa.",
            "PHOENIX does not sponsor applicants for work visas (e.g., H-1B or TN status) for this position.",
            "Authorization to work in the United States indefinitely without restriction or sponsorship.",
            "Bond Vet does not sponsor employment-based visas and cannot facilitate F-1 visa STEM OPT for this role.",
            "We are unable to sponsor or assume sponsorship for temporary visas (including H\u20111B, OPT, TN).",
            "This position is not appropriate for foreign students who will require sponsorship in the future, "
            "including assistance with an Optional Practical Training (OPT) F-1 extension.",
        ):
            with self.subTest(t=t):
                self.assertTrue(has(t, NO_SPONSOR))
                self.assertFalse(has(t, SPONSOR_OK))

    def test_sponsorship_welcome(self):
        for t in (
            "Visa sponsorship: We provide visa sponsorship support and assess each circumstance case by case.",
            "Visa support: Open to visa transfers, including OPT and H-1B.",
            "However, we are able to consider those on a temporary visa, such as an OPT visa.",
        ):
            with self.subTest(t=t):
                self.assertTrue(has(t, SPONSOR_OK))
                self.assertFalse(has(t, NO_SPONSOR))

    def test_curly_apostrophe_negation(self):
        self.assertTrue(has("Braven doesn\u2019t offer employment visa sponsorship.", NO_SPONSOR))
        self.assertFalse(has("Braven doesn\u2019t offer employment visa sponsorship.", SPONSOR_OK))

    def test_a_yes_with_a_caveat_stays_a_yes(self):
        t = ("Visa sponsorship: We do sponsor visas! However, we aren't able to successfully sponsor visas "
             "for every role and every candidate.")
        self.assertTrue(has(t, SPONSOR_OK))
        self.assertFalse(has(t, NO_SPONSOR))

    def test_other_senses_of_sponsor_are_skipped(self):
        for t in (
            "Finally, a company sponsored 401(k) retirement plan.",
            "Drive executive sponsorship across key accounts.",
            "Experience managing paid content or sponsorship deliverables.",
            "This position is eligible for company sponsored benefits, including medical and dental.",
            "Responds to cyber threats, from cybercriminal activity to nation-state-sponsored threats.",
            "Will you now or in the future require visa sponsorship?",
            "Apply CPT codes and review ICD-10 documentation.",
            "Users can opt in to email updates.",
            "We help thousands of customers, including Google and Visa, go to market.",
            "We offer event sponsorship packages to brands across the United States.",
            "Any offer may be conditioned on your authorization to receive technology without sponsorship "
            "for an export license.",
        ):
            with self.subTest(t=t):
                self.assertEqual(classify(t) & (NO_SPONSOR | SPONSOR_OK), 0)


class EVerifyAndLabels(unittest.TestCase):
    def test_everify(self):
        self.assertTrue(has("KPFF Consulting Engineers participates in E-Verify.", EVERIFY))
        self.assertFalse(has("Proficiency with DoubleVerify and Campaign Manager 360.", EVERIFY))

    def test_empty_and_labels(self):
        self.assertEqual(classify(None), 0)
        self.assertEqual(classify(""), 0)
        self.assertEqual(labels(0), [])
        self.assertEqual([b for b, _ in labels(CITIZEN | EVERIFY)], [CITIZEN, EVERIFY])


if __name__ == "__main__":
    unittest.main()
