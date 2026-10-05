# Standalone WBC detector

Test a local image using a configured Qwen vision model through Hugging Face.
No backend server, database, or local GPU is needed. The image is sent to a
remote inference provider; internet access and a working HF token are required.

## Run an image test

Open a terminal in `AI/wbc_detector`:

```powershell
python -m pip install -r requirements.txt
```

Put your token in `.env` in this folder:

```env
HF_TOKEN=your_actual_hugging_face_token
WBC_DETECTOR_MODEL=Qwen/Qwen2.5-VL-72B-Instruct
```

Then run:

```powershell
python detector.py "C:/path/to/cell.jpg"
```

Replace the example path with an existing image. Relative paths also work:

```powershell
python detector.py "cell.jpg"
```

From the repository root, the equivalent command is:

```powershell
python AI/wbc_detector/detector.py "C:/path/to/cell.jpg"
```

The command automatically reads `.env` beside `detector.py`, regardless of the
terminal's working directory. An existing `HF_TOKEN` environment variable takes
priority. `WBC_DETECTOR_MODEL` selects the vision model for both classification requests. Your token is never printed. The library functions do not load `.env`
automatically; automatic loading applies to the command-line entry point.

Example successful output (actual classification depends on your image):

```json
{
  "is_wbc": true,
  "confidence": null,
  "reason": "The model identified at least one white blood cell.",
  "processing_mode": "huggingface",
  "model": "Qwen/Qwen2.5-VL-72B-Instruct",
  "image_type": "MICROSCOPY"
}
```

- `is_wbc: true`: the model identified at least one WBC.
- `is_wbc: false`: the model did not identify a WBC.
- `confidence: null`: no calibrated WBC probability is provided by this API.
- `image_type`: the model's initial `MICROSCOPY` or `OTHER` classification.

The detector first asks the model to classify the image type. `OTHER` returns
`is_wbc: false` immediately. Only `MICROSCOPY` proceeds to a separate WBC
question. Documents and certificates are explicitly excluded in both prompts.
Uncertainty in either check raises an error. This uses one request for images
classified as non-microscopy and two for microscopy, affecting latency and cost.
Both checks use the same general vision-language model; they can still be wrong.
This is a stricter prompt-based check, not a trained WBC classifier or a guarantee
against false positives. Evaluate real WBC and unrelated images before relying
on its results. Mocked tests validate the decision logic, not image recognition.

Successful positive and negative classifications exit with code 0. Uncertain
images produce an error on stderr with `status: uncertain`, `is_wbc: null`, and
exit code 2. Configuration, image, and inference failures exit with code 1.
Failures never silently become a negative classification.

## Use from Python

From this folder:

```python
from pathlib import Path
from dotenv import load_dotenv
from detector import detect_wbc, is_wbc

load_dotenv(Path(".env"))
result = detect_wbc("cell.jpg")
print(result)
# Or call is_wbc("cell.jpg") for only True or False.
```

The functions accept image bytes or a local path. They also accept explicit
`hf_token=...`, an existing `InferenceClient` through `client=...`, and an explicit `model=...` override.
`validate_wbc_image(image_bytes, filename)` is available for async callers.

Optionally install the package from this folder:

```powershell
python -m pip install -e .
wbc-detect "C:/path/to/cell.jpg"
python -m wbc_detector "C:/path/to/cell.jpg"
```

## Troubleshooting

- Missing token: set a real `HF_TOKEN` in this folder's `.env`.
- File not found: use the full image path, enclosed in quotes.
- Inference failure: check internet access, token inference permissions,
  provider availability for this model, and available account credits.
- Uncertain prediction: try a clearer microscopy image.

Input and normalized PNG sizes are limited to 10 MiB each. Images must be
single-frame and contain no more than 25 million pixels. The request timeout is
60 seconds per request. WBC accuracy has not been evaluated on this project's dataset.

## Offline verification

From the repository root:

```powershell
python -m unittest discover -s AI/wbc_detector/tests -v
```

These tests mock the provider and check software behavior, not model accuracy.
Use labeled WBC and non-WBC images with the command above to evaluate predictions.

API reference: [Hugging Face vision chat](https://huggingface.co/docs/huggingface_hub/en/package_reference/inference_client#huggingface_hub.InferenceClient.chat_completion).

## Model availability and specific provider errors

The original library default is `Qwen/Qwen2.5-VL-3B-Instruct`. Hugging Face's router rejected it for this configured account with `model_not_supported`, even though the public Hub metadata listed a provider. The checked-in example configuration now explicitly selects `Qwen/Qwen2.5-VL-72B-Instruct`, which accepted a text-only request and a generated non-medical image test. No automatic model fallback or bypass of WBC validation is performed. Hosted model availability and pricing can change; this larger model may have different cost and latency. WBC accuracy for this configured model has not been evaluated here.

Set `WBC_DETECTOR_MODEL` in this folder's `.env`, or in the backend/process environment. The backend reads this setting alongside `HF_TOKEN`; explicit environment values override the detector file. Restart the backend after changing process/backend settings or detector code.

Provider failures now distinguish unsupported models, invalid tokens, denied inference permission, billing/credits, rate limits, timeouts, and connection failures. They never produce `is_wbc: false`. Safe exception fields `code` and `provider_status` are available for diagnostics; raw upstream error bodies are not returned or logged by the backend adapter. The original exception remains chained for internal debugging, so do not expose its traceback to users.

Provider settings: https://huggingface.co/settings/inference-providers
Official configuration documentation: https://huggingface.co/docs/inference-providers/index
