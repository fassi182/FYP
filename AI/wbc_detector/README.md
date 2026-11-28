# Standalone WBC detector — Gemini API

This version replaces Hugging Face Inference Providers with Google's Gemini
vision API. It preserves the public `detect_wbc`, `is_wbc`, and
`validate_wbc_image` interfaces used by the existing morphology integration.

The detector sends the image to Gemini. It does not run locally and is not an
offline model. Free-tier access is subject to Google's model availability,
rate limits, quotas, and data-use terms. Do not send identifiable patient
images or confidential clinical data using a free-tier account.

## 1. Create a Gemini API key

1. Open https://aistudio.google.com/app/apikey
2. Create an API key in Google AI Studio.
3. Copy it privately. Never commit it to Git or share it in chat.

## 2. Configure the project

Install dependencies:

```powershell
python -m pip install -r requirements.txt
```

Create a `.env` file beside `detector.py`:

```env
GEMINI_API_KEY=your_google_ai_studio_key
WBC_DETECTOR_MODEL=gemini-3.1-flash-lite
```

Do not keep the old `HF_TOKEN` setting for this Gemini version. The library
functions read `GEMINI_API_KEY` from the process environment; the standalone
CLI loads `.env` automatically.

## 3. Test one image

```powershell
python detector.py "C:/path/to/blood_smear.jpg"
```

Example result:

```json
{
  "is_wbc": true,
  "confidence": null,
  "reason": "The model identified at least one white blood cell.",
  "processing_mode": "gemini",
  "model": "gemini-3.1-flash-lite",
  "image_type": "MICROSCOPY"
}
```

## Compatibility

- `detect_wbc(image)` returns the same result structure.
- `is_wbc(image)` returns a boolean.
- `validate_wbc_image(image_bytes, filename)` remains asynchronous and keeps
  the same interface expected by the morphology service.
- `api_key=` or `GEMINI_API_KEY` configures Gemini access.
- `WBC_DETECTOR_MODEL` overrides the default model.
- Image validation, strict labels, and uncertain/error behavior are retained.

The detector makes one Gemini request to classify microscopy vs. other content,
and a second request for WBC presence if the image is microscopy. A general
vision model can make mistakes on crowded or low-quality smears. Validate it
with representative labeled images before using it in a clinical workflow.
This is a screening helper, not a diagnostic system.

## Troubleshooting

- `ConfigurationError`: check `.env` location and `GEMINI_API_KEY`.
- `401`: key is invalid or malformed.
- `403`: project, API access, or account eligibility issue.
- `404`: selected model is unavailable; change `WBC_DETECTOR_MODEL` to a
  currently available vision model for your project.
- `429`: free-tier rate limit or quota reached; check AI Studio usage.
- Restart the backend after changing `.env` or detector code.

Official docs:
- https://ai.google.dev/gemini-api/docs/get-started
- https://ai.google.dev/gemini-api/docs/pricing
