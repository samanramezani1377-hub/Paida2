import unittest

from tools.tei_log_parser import parse_server_timings


class TeiLogParserTests(unittest.TestCase):
    def test_parses_ansi_tracing_fields_and_converts_units(self):
        raw = '\x1b[3mqueue_time\x1b[0m=\x1b[0m"2.5s" inference_time="750ms"'
        queue, inference = parse_server_timings(raw)
        self.assertEqual(queue, [2.5])
        self.assertEqual(inference, [0.75])

    def test_parses_plain_and_json_style_fields(self):
        raw = 'queue_time=125ms inference_time=0.8s\n{"fields":{"queue_time":"3s","inference_time":"900ms"}}'
        queue, inference = parse_server_timings(raw)
        self.assertEqual(queue, [0.125, 3.0])
        self.assertEqual(inference, [0.8, 0.9])

    def test_empty_logs_return_empty_samples(self):
        self.assertEqual(parse_server_timings("no timing fields here"), ([], []))


if __name__ == "__main__":
    unittest.main()
