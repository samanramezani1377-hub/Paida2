import unittest
from unittest.mock import MagicMock, patch

from repair_vespa_lexical_frequency import media_fields, page_fields, update_document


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

    def test_update_uses_put_partial_update(self):
        client = MagicMock()
        client.put.return_value = MagicMock(status_code=200)
        with patch("repair_vespa_lexical_frequency.session", return_value=client):
            update_document("http://vespa:8080", "doc", {"title": "x"})
        client.put.assert_called_once()
        client.post.assert_not_called()
        self.assertEqual(client.put.call_args.kwargs["json"], {"fields": {"title": {"assign": "x"}}})

    def test_bad_request_fails_once_with_response_body(self):
        client = MagicMock()
        client.put.return_value = MagicMock(status_code=400, text="bad field")
        with patch("repair_vespa_lexical_frequency.session", return_value=client):
            with self.assertRaisesRegex(RuntimeError, "HTTP 400: bad field"):
                update_document("http://vespa:8080", "doc", {"title": "x"})
        client.put.assert_called_once()


if __name__ == "__main__":
    unittest.main()
