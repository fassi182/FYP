from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from AI.wbc_detector import detector


class CommandLineTests(unittest.TestCase):
    def test_json_result_and_local_env_loading(self):
        for positive in (True, False):
            with self.subTest(positive=positive):
                output = StringIO()
                with patch("dotenv.load_dotenv") as load_env:
                    with patch.object(detector, "detect_wbc", return_value={"is_wbc": positive}) as detect:
                        with redirect_stdout(output):
                            code = detector.main(["image with spaces.png"])
                self.assertEqual(code, 0)
                self.assertIs(json.loads(output.getvalue())["is_wbc"], positive)
                detect.assert_called_once_with(Path("image with spaces.png"))
                load_env.assert_called_once_with(
                    Path(detector.__file__).resolve().parent / ".env", override=False,
                )

    def test_error_exit_codes_and_no_false_result(self):
        for error, expected_code, status in [
            (detector.UncertainImageError("uncertain"), 2, "uncertain"),
            (detector.ConfigurationError("missing token"), 1, "error"),
            (detector.InvalidImageError("bad image"), 1, "error"),
            (detector.WBCDetectionError("provider unavailable"), 1, "error"),
            (FileNotFoundError("missing image"), 1, "error"),
        ]:
            with self.subTest(error=type(error).__name__):
                stdout, stderr = StringIO(), StringIO()
                with patch("dotenv.load_dotenv"):
                    with patch.object(detector, "detect_wbc", side_effect=error):
                        with redirect_stdout(stdout), redirect_stderr(stderr):
                            code = detector.main(["cell.png"])
                self.assertEqual(code, expected_code)
                self.assertEqual(stdout.getvalue(), "")
                result = json.loads(stderr.getvalue())
                self.assertEqual(result["status"], status)
                self.assertIsNone(result.get("is_wbc"))


if __name__ == "__main__":
    unittest.main()
