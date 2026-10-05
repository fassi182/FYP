# HemaHub backend

## Run with morphology analysis

Keep `backend/` and `AI/` next to each other. The backend calls the existing AI source directly; it does not train or duplicate either model.

From the repository root (Python 3.11):

```powershell
backend/.venv/Scripts/python.exe -m pip install -r backend/requirements-ai.txt
cd backend
.venv/Scripts/python.exe -m uvicorn app.main:app --reload
```

Configure MongoDB in `backend/.env` using `.env.example`. The MongoDB account needs access to the morphology session collection and GridFS collections, including index creation, reads, writes, and deletion.

WBC detection uses `HF_TOKEN` and `WBC_DETECTOR_MODEL` from the process/backend environment, falling back to `AI/wbc_detector/.env`. The detector configuration currently selects `Qwen/Qwen2.5-VL-72B-Instruct`; the original 3B model was rejected by the router as unavailable through the account's enabled providers. The token is never returned by the API. Detection sends the uploaded image to the existing Hugging Face provider and needs network access and available inference credits. The morphology classifier and XAI run locally.

`MORPHOLOGY_DEVICE` optionally selects `cpu` or `cuda`. `MORPHOLOGY_CHECKPOINT` optionally selects a checkpoint, relative to the repository root or as an absolute path. The default uses `AI/Morphology/outputs/wbc_inference.pth` when present; otherwise the AI project's existing loader selects its trained checkpoints. The model is cached once per server process. Restart after changing weights or settings.

## Morphology workflow

1. Upload a JPG, JPEG, PNG, or WEBP image, up to 10 MiB.
2. Call `AI/wbc_detector/detector.py` through its existing async interface. A non-WBC result is rejected; uncertainty and provider/configuration failures are errors, not negative detections.
3. For an accepted image, load the existing `WBCPredictor` model and call `generate_explanations` from `AI/Morphology/utils/xai/vit_grad_cam.py`.
4. Save the 11 attributes, WBC type, probability distributions, original upload, and 33 explanation images in the user's history. Each attribute has attention, gradient, and combined overlays. These are the AI project's attention-gradient attribution maps, not conventional CNN Grad-CAM.

EXIF orientation is applied before morphology inference. XAI images use the model's 224 x 224 input resolution and bicubic resize. The original uploaded bytes are retained separately. Inference and XAI run off the request event loop, with serialized access to the cached model.

The frontend now has a dedicated upload/results screen. History supports pagination, reopening saved images/results, and deletion. Morphology has no chat endpoint or generated chat messages. Existing dummy records remain visible as development results; they are not relabeled as real inference.

## API

All endpoints require the existing Bearer token. History, detail, image access, and deletion enforce session ownership.

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/morphology/sessions` | Create an empty analysis record; returns `{session}` |
| POST | `/morphology/sessions/{id}/image` | Multipart field `image`; returns `{accepted, message, session}` |
| GET | `/morphology/sessions?skip=0&limit=20` | History; returns `{sessions, total, skip, limit}`; maximum page size 100 |
| GET | `/morphology/sessions/{id}` | Saved result; returns `{session}` |
| GET | `/morphology/sessions/{id}/assets/{key}` | Authenticated original/XAI image |
| DELETE | `/morphology/sessions/{id}` | Delete result, saved images, and any legacy messages |

`session.analysis` contains `wbc_type`, `confidence`, `wbc_probabilities`, `attributes`, `attribute_probabilities`, `xai_method`, `xai_images`, and `analyzed_at`. `attributes` is the AI model's flat mapping of 11 attribute names to category labels. Each `xai_images` entry has `attribute`, `predicted_class`, `attention_url`, `gradient_url`, and `gradcam_url`. `session.image.url` points to the original image. URLs are API-relative and require authentication; the frontend downloads them through its authenticated HTTP client.

The lifecycle is `awaiting_image` -> `processing` -> `completed`, `rejected`, or `failed`. Failed requests can be retried on the same record. Completed and rejected records are immutable; create a new record for another image. Duplicate uploads and deletion during processing return 409. Non-WBC responses have `accepted: false`, `status: rejected`, and no analysis. Rejected images retain validation/filename metadata only.

Errors include 400 for invalid images, 413 for oversized uploads, 422 for detector uncertainty, 502 for inference-provider failures, 504 for provider timeouts, and 503 for unavailable models, missing/denied credentials, billing/rate limits, dependencies, or weights. Model/storage failures return 500 and leave a failed history entry when the database is available. Partial GridFS uploads are cleaned up on handled failures. This is synchronous request processing, not a durable job queue: an abrupt server termination during an analysis can leave a processing record that requires administrative recovery.

The former `/morphology/sessions/{id}/messages` route and `messages`/`assistant_message` response fields have been removed.

## Verification

```powershell
backend/.venv/Scripts/python.exe -m pytest backend/tests/test_morphology.py -q
backend/.venv/Scripts/python.exe -m unittest discover -s AI/wbc_detector/tests -q
cd frontend
npm run typecheck
node --test --test-isolation=none tests/api.test.cjs tests/ui-flows.test.cjs
```

The backend tests isolate AI/provider and persistence calls; detector tests mock remote inference. A separate real local-model smoke test returned 11 attributes, 11 sets of XAI maps, and 34 assets including the original image. Synthetic-data verification against MongoDB/GridFS checked upload, history, image retrieval, deletion, and chunk cleanup. No medical sample was sent to MongoDB for that storage test. Live Hugging Face connectivity was subsequently verified using generated non-medical images: a synthetic document returned OTHER/is_wbc=false and a blank image returned uncertainty. The medical sample upload remains untested following the approval-review block. Browser/device interaction remains a manual acceptance check.
