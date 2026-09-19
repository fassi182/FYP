import os
from datetime import datetime, timezone


ALLOWED_IMAGE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
}


def validate_image_file(filename: str | None, content_type: str | None):
    """
    Basic file validation only.
    This does NOT decide whether the image contains a WBC.
    """

    if not filename:
        return {
            "valid": False,
            "message": "Image filename is missing"
        }

    filename_lower = filename.lower()

    extension_valid = any(
        filename_lower.endswith(extension)
        for extension in ALLOWED_IMAGE_EXTENSIONS
    )

    if not extension_valid:
        return {
            "valid": False,
            "message": "Only JPG, JPEG, PNG and WEBP images are allowed"
        }

    if content_type and not content_type.startswith("image/"):
        return {
            "valid": False,
            "message": "Uploaded file must be an image"
        }

    return {
        "valid": True,
        "message": "Image file format is valid"
    }


# ============================================================
# AI SERVICE BOUNDARY
# ============================================================
#
# IMPORTANT:
#
# These three functions are the ONLY functions that should later
# need to be replaced by the real AI/model integrations:
#
# 1. validate_wbc_image()
# 2. analyze_wbc_morphology()
# 3. generate_morphology_chat_response()
#
# Routes and frontend should NOT need to change later.
#
# ============================================================


async def validate_wbc_image(
    image_bytes: bytes,
    filename: str | None = None
):
    """
    TEMPORARY WBC validation engine.

    FINAL VERSION:
        image -> WBC validation model -> structured result

    Development behavior:
    - empty image = invalid
    - filename containing `non_wbc` can be used to test rejection
    - otherwise accepts valid image

    This lets us test BOTH frontend/backend flows before the
    real WBC validation model is connected.
    """

    if not image_bytes:
        return {
            "is_wbc": False,
            "confidence": 0.0,
            "reason": "Image contains no data",
            "processing_mode": "dummy"
        }

    # Development test hook.
    #
    # Example:
    # non_wbc_test.jpg
    #
    # This can be removed when the real validator is integrated.
    if filename and (
        "non_wbc" in filename.lower()
        or "not_wbc" in filename.lower()
    ):
        return {
            "is_wbc": False,
            "confidence": 0.96,
            "reason": (
                "The development validator did not classify "
                "this image as a WBC image."
            ),
            "processing_mode": "dummy"
        }

    return {
        "is_wbc": True,
        "confidence": 0.95,
        "reason": (
            "The development validator classified the uploaded "
            "image as suitable for WBC morphology analysis."
        ),
        "processing_mode": "dummy"
    }


async def analyze_wbc_morphology(
    image_bytes: bytes,
    filename: str | None = None
):
    """
    TEMPORARY morphology model.

    FINAL VERSION:
        WBC image
            ->
        morphology/classification model
            ->
        WBC type + morphology attributes

    Keep this returned structure when replacing the model,
    because the chat layer and frontend will depend on it.
    """

    return {
        "wbc_type": "Segmented Neutrophil",
        "confidence": 0.92,

        "attributes": {
            "nucleus": {
                "shape": "segmented",
                "lobes": 4,
                "chromatin": "condensed"
            },

            "cytoplasm": {
                "appearance": "pale pink",
                "amount": "moderate"
            },

            "granularity": {
                "present": True,
                "type": "fine neutrophilic granules"
            },

            "cell_shape": "round",

            "additional_features": [
                "multi-lobed nucleus",
                "fine cytoplasmic granules"
            ]
        },

        "processing_mode": "dummy",
        "analyzed_at": datetime.now(timezone.utc)
    }


async def generate_morphology_chat_response(
    *,
    event_type: str,
    analysis: dict | None = None,
    validation: dict | None = None,
    user_message: str | None = None,
    conversation_history: list | None = None
):
    """
    Conversational-model boundary.

    IMPORTANT:
    Routes must never manually build morphology explanations.

    Later this function should call the real chatbot / LLM API.

    The function already receives:
    - validation result
    - morphology analysis
    - user question
    - previous conversation

    Therefore replacing this function with a real LLM requires
    no route changes.

    Current implementation acts as the temporary development
    conversational engine.
    """

    conversation_history = conversation_history or []

    # --------------------------------------------------------
    # Invalid WBC image
    # --------------------------------------------------------

    if event_type == "invalid_wbc_image":

        reason = "The uploaded image could not be accepted."

        if validation:
            reason = validation.get(
                "reason",
                reason
            )

        return {
            "role": "assistant",

            "content": (
                f"I couldn't continue with morphology analysis because "
                f"the uploaded image was not identified as a suitable "
                f"WBC image. {reason} "
                f"Please upload a clear microscopic image containing a "
                f"white blood cell and I'll analyze its morphology."
            ),

            "processing_mode": "dummy_chat_model"
        }

    # --------------------------------------------------------
    # Successful morphology analysis
    # --------------------------------------------------------

    if event_type == "analysis_completed":

        if not analysis:
            return {
                "role": "assistant",
                "content": (
                    "The image was accepted, but no morphology "
                    "analysis result was available."
                ),
                "processing_mode": "dummy_chat_model"
            }

        wbc_type = analysis.get(
            "wbc_type",
            "Unclassified WBC"
        )

        confidence = analysis.get(
            "confidence",
            0
        )

        attributes = analysis.get(
            "attributes",
            {}
        )

        nucleus = attributes.get(
            "nucleus",
            {}
        )

        granularity = attributes.get(
            "granularity",
            {}
        )

        return {
            "role": "assistant",

            "content": (
                f"I analyzed the uploaded WBC image. "
                f"The morphology model classified it as a "
                f"{wbc_type} with approximately "
                f"{round(confidence * 100)}% confidence. "
                f"The nucleus appears {nucleus.get('shape', 'unclassified')} "
                f"with {nucleus.get('lobes', 'unknown')} lobes, and "
                f"{granularity.get('type', 'granularity information was unavailable')} "
                f"was observed. "
                f"You can ask me questions about this cell, its morphology, "
                f"or why the model classified it this way."
            ),

            "processing_mode": "dummy_chat_model"
        }

    # --------------------------------------------------------
    # Follow-up conversation
    # --------------------------------------------------------

    if event_type == "follow_up":

        if not analysis:
            return {
                "role": "assistant",

                "content": (
                    "Please upload and successfully analyze a WBC image "
                    "before asking morphology-specific questions."
                ),

                "processing_mode": "dummy_chat_model"
            }

        wbc_type = analysis.get(
            "wbc_type",
            "the detected WBC"
        )

        attributes = analysis.get(
            "attributes",
            {}
        )

        nucleus = attributes.get(
            "nucleus",
            {}
        )

        granularity = attributes.get(
            "granularity",
            {}
        )

        cytoplasm = attributes.get(
            "cytoplasm",
            {}
        )

        question = (
            user_message.strip()
            if user_message
            else ""
        )

        return {
            "role": "assistant",

            "content": (
                f"Regarding your question: \"{question}\" — "
                f"the current morphology result identified the cell as "
                f"{wbc_type}. The detected features include a "
                f"{nucleus.get('shape', 'not specified')} nucleus, "
                f"{nucleus.get('lobes', 'an unspecified number of')} lobes, "
                f"{granularity.get('type', 'no specified granularity pattern')}, "
                f"and {cytoplasm.get('appearance', 'an unspecified')} cytoplasmic "
                f"appearance. These are the morphology features available "
                f"from the current analysis."
            ),

            "processing_mode": "dummy_chat_model"
        }

    return {
        "role": "assistant",
        "content": "Unable to generate a morphology response.",
        "processing_mode": "dummy_chat_model"
    }