import unittest
import train_answer_quality as t

class AnswerQualityTests(unittest.TestCase):
    def test_persian_arabic_digits_and_letters_normalize(self):
        self.assertEqual(t.norm("كلمه ۱۲۳"), t.norm("کلمه 123"))
    def test_answer_alias_is_matched_with_token_boundaries(self):
        self.assertTrue(t.answer_match("جذر اصلی عدد ۸۱ برابر با ۹ است", ["۹"], []))
        self.assertFalse(t.answer_match("سال ۱۹۹۰ ثبت شد", ["۹"], []))
    def test_full_expected_fact_is_positive(self):
        fact="پایتخت کشور ژاپن شهر توکیو است و مرکز سیاسی دولت ژاپن در همین شهر قرار دارد"
        self.assertTrue(t.answer_match(fact,[ "توکیو" ],[fact]))
    def test_case_split_is_deterministic(self):
        self.assertEqual(t.split_id("direct-answer-01"),t.split_id("direct-answer-01"))
    def test_false_abstention_requires_answer_bearing_candidate(self):
        rows=[
            {"case_id":"a","answerable":True,"label":1},
            {"case_id":"a","answerable":True,"label":0},
            {"case_id":"u","answerable":False,"label":0},
        ]
        import numpy as np
        result=t.evaluate(rows,np.array([1,0,0]),np.array([0.1,0.99,0.1]),0.5)
        self.assertEqual(result["false_abstention_cases"],1)
        self.assertEqual(result["false_answer_cases"],0)

if __name__=="__main__":
    unittest.main()
