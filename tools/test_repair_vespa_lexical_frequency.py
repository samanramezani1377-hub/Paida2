import unittest

from repair_vespa_lexical_frequency import media_fields, page_fields


class LexicalRepairFieldTests(unittest.TestCase):
    def test_page_repair_preserves_repeated_terms_and_only_updates_lexical_fields(self):
        fields = page_fields(
            ("https://example.test/a", "example.test", "کتاب کتاب", "کتاب‌ها کتاب‌ها",
             "کتاب کتاب کتاب"),
            "متن متن متن",
        )
        self.assertEqual(fields["title"].split(), ["کتاب", "کتاب"])
        self.assertEqual(fields["description"].split(), ["کتاب", "کتاب"])
        self.assertEqual(fields["description_surface"].split(), ["کتابها", "کتابها"])
        self.assertEqual(fields["body"].split(), ["متن", "متن", "متن"])
        self.assertEqual(fields["anchor"].split(), ["کتاب", "کتاب", "کتاب"])
        self.assertNotIn("embedding", fields)
        self.assertNotIn("url", fields)
        self.assertNotIn("quality", fields)

    def test_media_repair_preserves_repeated_title_and_description_terms(self):
        fields = media_fields("example.test", "عکس عکس عکس", "تصویر تصویر")
        self.assertEqual(fields["title"].split(), ["عکس", "عکس", "عکس"])
        self.assertEqual(fields["description"].split(), ["تصویر", "تصویر"])
        self.assertNotIn("embedding", fields)


if __name__ == "__main__":
    unittest.main()
