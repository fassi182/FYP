import asyncio
import base64
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from AI.wbc_detector import (
    MODEL, ConfigurationError, InvalidImageError, UncertainImageError,
    WBCDetectionError, detect_wbc, is_wbc, validate_wbc_image,
)


class DetectorTests(unittest.TestCase):
    def setUp(self):
        output = BytesIO()
        Image.new("RGB", (32, 24), "white").save(output, format="PNG")
        self.data = output.getvalue()
        self.client = Mock()

    def response(self, label, finish="stop"):
        microscopy = SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content="MICROSCOPY"), finish_reason="stop",
        )])
        result = SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(content=label), finish_reason=finish,
            )],
        )
        self.client.chat.completions.create.side_effect = [microscopy, result]

    def test_non_microscopy_is_rejected_without_wbc_request(self):
        self.client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(content="OTHER"), finish_reason="stop",
            )],
        )
        result = detect_wbc(self.data, client=self.client)
        self.assertIs(result["is_wbc"], False)
        self.assertEqual(result["image_type"], "OTHER")
        self.client.chat.completions.create.assert_called_once()

    def test_image_type_must_be_unambiguous_and_valid(self):
        for label, error_type in [
            ("UNCERTAIN", UncertainImageError), ("WBC", WBCDetectionError),
            ("OTHER or MICROSCOPY", WBCDetectionError),
        ]:
            with self.subTest(label=label):
                self.client.reset_mock()
                self.client.chat.completions.create.return_value = SimpleNamespace(
                    choices=[SimpleNamespace(
                        message=SimpleNamespace(content=label), finish_reason="stop",
                    )],
                )
                with self.assertRaises(error_type):
                    detect_wbc(self.data, client=self.client)
                self.client.chat.completions.create.assert_called_once()

    def test_classification_and_image_content(self):
        for label, expected in [(" WBC\n", True), ("NOT_WBC", False)]:
            with self.subTest(label=label):
                self.response(label)
                result = detect_wbc(self.data, client=self.client)
                self.assertIs(result["is_wbc"], expected)
                self.assertIsNone(result["confidence"])
                json.dumps(result)
        request = self.client.chat.completions.create.call_args.kwargs
        self.assertEqual(request["model"], MODEL)
        url = request["messages"][0]["content"][0]["image_url"]["url"]
        prefix, payload = url.split(",", 1)
        self.assertEqual(prefix, "data:image/png;base64")
        with Image.open(BytesIO(base64.b64decode(payload))) as image:
            self.assertEqual(image.size, (32, 24))

    def test_path_and_boolean_interface(self):
        self.response("NOT_WBC")
        with TemporaryDirectory() as directory:
            path = Path(directory) / "cell.png"
            path.write_bytes(self.data)
            self.assertIs(is_wbc(path, client=self.client), False)

    def test_invalid_inputs_do_not_call_provider(self):
        for data in [b"", b"not an image", b"x" * (10 * 1024 * 1024 + 1)]:
            with self.subTest(size=len(data)), self.assertRaises(InvalidImageError):
                detect_wbc(data, client=self.client)
        frames = BytesIO()
        Image.new("RGB", (2, 2), "red").save(
            frames, format="GIF", save_all=True,
            append_images=[Image.new("RGB", (2, 2), "blue")],
        )
        with self.assertRaises(InvalidImageError):
            detect_wbc(frames.getvalue(), client=self.client)
        with patch("AI.wbc_detector.detector.MAX_IMAGE_PIXELS", 100):
            with self.assertRaises(InvalidImageError):
                detect_wbc(self.data, client=self.client)
        self.client.chat.completions.create.assert_not_called()

    def test_model_failure_is_not_negative(self):
        self.response("UNCERTAIN")
        with self.assertRaises(UncertainImageError):
            detect_wbc(self.data, client=self.client)
        for label in [None, "", "This is WBC", "WBC or NOT_WBC"]:
            self.response(label)
            with self.assertRaises(WBCDetectionError):
                detect_wbc(self.data, client=self.client)
        self.response("WBC", finish="length")
        with self.assertRaises(WBCDetectionError):
            detect_wbc(self.data, client=self.client)
        self.client.chat.completions.create.side_effect = None
        self.client.chat.completions.create.return_value = SimpleNamespace(choices=[])
        with self.assertRaises(WBCDetectionError):
            detect_wbc(self.data, client=self.client)
        self.client.chat.completions.create.side_effect = TimeoutError()
        with self.assertRaises(WBCDetectionError) as error:
            detect_wbc(self.data, client=self.client)
        self.assertIsInstance(error.exception.__cause__, TimeoutError)

    def test_configuration(self):
        for token in ["", "YOUR_HUGGING_FACE_TOKEN"]:
            with patch.dict("os.environ", {"HF_TOKEN": token}):
                with self.assertRaises(ConfigurationError):
                    detect_wbc(self.data)
        self.response("WBC")
        with patch.dict("os.environ", {"HF_TOKEN": "test-token"}):
            with patch("AI.wbc_detector.detector.InferenceClient", return_value=self.client) as factory:
                self.assertTrue(is_wbc(self.data))
                factory.assert_called_once_with(api_key="test-token", timeout=60)

    def test_configurable_model_is_used_for_both_checks_and_result(self):
        self.response("WBC")
        with patch.dict("os.environ", {"WBC_DETECTOR_MODEL": "example/vision-model"}):
            result = detect_wbc(self.data, client=self.client)
        self.assertEqual(result["model"], "example/vision-model")
        for call in self.client.chat.completions.create.call_args_list:
            self.assertEqual(call.kwargs["model"], "example/vision-model")
        self.response("WBC")
        with patch.dict("os.environ", {"WBC_DETECTOR_MODEL": "ignored/model"}):
            result = detect_wbc(self.data, client=self.client, model="explicit/model")
        self.assertEqual(result["model"], "explicit/model")
        with self.assertRaises(ConfigurationError):
            detect_wbc(self.data, client=self.client, model=" ")

    def test_provider_failures_are_actionable_and_do_not_expose_response_data(self):
        for status, provider_code, expected in [
            (400, "model_not_supported", "model_unavailable"),
            (401, None, "authentication_failed"),
            (403, None, "permission_denied"),
            (402, None, "billing_required"),
            (429, None, "rate_limited"),
            (503, None, "provider_unavailable"),
            (400, None, "invalid_request"),
        ]:
            with self.subTest(status=status, code=provider_code):
                failure = RuntimeError("secret-token private-image-data")
                failure.response = SimpleNamespace(status_code=status, json=lambda: {
                    "error": {"code": provider_code, "message": "secret-token private-image-data"},
                })
                self.client.chat.completions.create.side_effect = failure
                with self.assertRaises(WBCDetectionError) as caught:
                    detect_wbc(self.data, client=self.client)
                self.assertEqual(caught.exception.code, expected)
                self.assertEqual(caught.exception.provider_status, status)
                self.assertNotIn("secret-token", str(caught.exception))
                self.assertNotIn("private-image-data", str(caught.exception))


class AsyncDetectorTests(unittest.IsolatedAsyncioTestCase):
    async def test_backend_interface_runs_in_worker_thread(self):
        import threading

        main_thread = threading.get_ident()

        def detect(image, **kwargs):
            self.assertNotEqual(threading.get_ident(), main_thread)
            self.assertEqual(image, b"image-bytes")
            return {"is_wbc": True, "confidence": None}

        with patch("AI.wbc_detector.detector.detect_wbc", side_effect=detect):
            result = await validate_wbc_image(b"image-bytes", "non_wbc.png")
        self.assertTrue(result["is_wbc"])


if __name__ == "__main__":
    unittest.main()
