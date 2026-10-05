"""Adapters for the existing AI implementations; no model or chat logic lives here."""
import asyncio
from functools import lru_cache
from io import BytesIO
import logging
import os
from pathlib import Path
import sys
from threading import Lock

from dotenv import dotenv_values
from fastapi import HTTPException

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
MORPHOLOGY_ROOT = REPOSITORY_ROOT / "AI" / "Morphology"
MAX_IMAGE_BYTES = 10 * 1024 * 1024
ALLOWED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
logger = logging.getLogger(__name__)
_model_lock = Lock()


def validate_image_file(filename: str | None, content_type: str | None):
    if not filename or Path(filename).suffix.lower() not in ALLOWED_IMAGE_EXTENSIONS:
        return {"valid": False, "message": "Only JPG, JPEG, PNG and WEBP images are allowed"}
    if content_type and not content_type.startswith("image/"):
        return {"valid": False, "message": "Uploaded file must be an image"}
    return {"valid": True, "message": "Image file format is valid"}


@lru_cache(maxsize=1)
def _detector():
    root = str(REPOSITORY_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)
    from AI.wbc_detector import detector
    return detector


async def validate_wbc_image(image_bytes: bytes, filename: str | None = None):
    try:
        detector = _detector()
    except ImportError as exc:
        raise HTTPException(503, "Install the backend AI dependencies before analyzing images") from exc
    detector_env = dotenv_values(REPOSITORY_ROOT / "AI" / "wbc_detector" / ".env")
    token = os.getenv("HF_TOKEN")
    if token is None:
        token = detector_env.get("HF_TOKEN")
    model = os.getenv("WBC_DETECTOR_MODEL")
    if model is None:
        model = detector_env.get("WBC_DETECTOR_MODEL", detector.MODEL)
    try:
        return await detector.validate_wbc_image(image_bytes, filename, hf_token=token, model=model)
    except detector.InvalidImageError as exc:
        raise HTTPException(400, str(exc)) from exc
    except detector.UncertainImageError as exc:
        raise HTTPException(422, str(exc)) from exc
    except detector.ConfigurationError as exc:
        raise HTTPException(503, str(exc)) from exc
    except detector.WBCDetectionError as exc:
        # Avoid logging the chained provider exception: it may include request data.
        logger.warning("WBC detector failed: code=%s provider_status=%s", exc.code, exc.provider_status)
        status = 504 if exc.code == "timeout" else 502
        if exc.code in {"model_unavailable", "authentication_failed", "permission_denied", "billing_required", "rate_limited"}:
            status = 503
        raise HTTPException(status, str(exc)) from exc


@lru_cache(maxsize=1)
def _morphology_pipeline():
    # The AI project's documented integration uses top-level config/models/data/utils imports.
    root = str(MORPHOLOGY_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)
    from wbc_predictor import WBCPredictor
    from utils.xai.vit_grad_cam import generate_explanations
    from config import IMAGE_SIZE

    checkpoint = os.getenv("MORPHOLOGY_CHECKPOINT")
    if checkpoint:
        checkpoint = Path(checkpoint)
        if not checkpoint.is_absolute():
            checkpoint = REPOSITORY_ROOT / checkpoint
    else:
        exported = MORPHOLOGY_ROOT / "outputs" / "wbc_inference.pth"
        checkpoint = exported if exported.is_file() else None
    predictor = WBCPredictor(checkpoint_path=checkpoint, device=os.getenv("MORPHOLOGY_DEVICE") or None)
    return predictor, generate_explanations, IMAGE_SIZE


def _analyze(image_bytes: bytes):
    # Serialize the cached model's prediction and gradient passes.
    with _model_lock:
        predictor, explain, image_size = _morphology_pipeline()
        from PIL import Image, ImageOps
        with Image.open(BytesIO(image_bytes)) as source:
            content_type = Image.MIME.get(source.format, "application/octet-stream")
            image = ImageOps.exif_transpose(source).convert("RGB")
        # Match inference's bicubic resize; export XAI at model resolution to bound memory.
        image = image.resize((image_size, image_size), Image.Resampling.BICUBIC)
        result = explain(image, model=predictor.model)
        assets = {"original": {"data": image_bytes, "content_type": content_type}}
        xai_images = []
        for attribute, cam in result["cams"].items():
            entry = {"attribute": attribute, "predicted_class": cam["predicted_class"]}
            for variant, source_key in (
                ("attention", "attention_overlay"),
                ("gradient", "gradient_overlay"),
                ("gradcam", "combined_overlay"),
            ):
                key = f"{attribute}_{variant}"
                buffer = BytesIO()
                cam[source_key].save(buffer, format="PNG")
                assets[key] = {"data": buffer.getvalue(), "content_type": "image/png"}
                entry[f"{variant}_asset"] = key
            xai_images.append(entry)
        return {
            "analysis": {
                "wbc_type": result["wbc"], "confidence": result["wbc_confidence"],
                "wbc_probabilities": result["wbc_probabilities"],
                "attributes": result["attributes"],
                "attribute_probabilities": result["attribute_probabilities"],
                "xai_method": "attribute_attention_gradient", "xai_images": xai_images,
                "processing_mode": "mal_vit",
            },
            "assets": assets,
        }


async def analyze_wbc_morphology(image_bytes: bytes, filename: str | None = None):
    try:
        return await asyncio.to_thread(_analyze, image_bytes)
    except (ImportError, FileNotFoundError) as exc:
        logger.exception("Morphology dependencies or trained weights are unavailable")
        raise HTTPException(503, "Morphology model dependencies or trained weights are unavailable") from exc
    except Exception as exc:
        logger.exception("Morphology prediction/XAI failed")
        raise HTTPException(500, "Morphology analysis failed; please try again") from exc
