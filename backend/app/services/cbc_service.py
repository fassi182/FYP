import os
from datetime import datetime, timezone


ALLOWED_IMAGE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".webp"
}


def validate_image_file(filename: str, content_type: str):
    """
    Basic file validation only.

    IMPORTANT:
    This does NOT medically verify that the image is
    a blood smear image.

    Later this function can be replaced/extended using
    an AI image-validation API/model.
    """

    if not filename:
        return {
            "valid": False,
            "message": "Image filename is missing"
        }

    extension = os.path.splitext(
        filename.lower()
    )[1]

    if extension not in ALLOWED_IMAGE_EXTENSIONS:
        return {
            "valid": False,
            "message": (
                "Unsupported image format. "
                "Use JPG, JPEG, PNG, or WEBP."
            )
        }

    if not content_type:
        return {
            "valid": False,
            "message": "Image content type is missing"
        }

    if not content_type.startswith("image/"):
        return {
            "valid": False,
            "message": "Uploaded file must be an image"
        }

    return {
        "valid": True,
        "message": "Image file passed basic validation"
    }


async def validate_blood_image(image_bytes: bytes):
    """
    DUMMY blood-image validation.

    Later replace this with:
    - blood smear classifier
    - image quality model
    - external AI API
    - or your CBC pipeline validation step

    For now:
    any non-empty valid image is accepted.
    """

    if not image_bytes:
        return {
            "valid": False,
            "message": "Uploaded image is empty"
        }

    # --------------------------------------------------------
    # DUMMY RESPONSE
    # --------------------------------------------------------

    return {
        "valid": True,
        "message": (
            "Image accepted for CBC analysis "
            "(dummy validation)"
        )
    }


async def generate_dummy_cbc_report(
    filename: str
):
    """
    DUMMY CBC REPORT.

    Replace this function later with your real AI API/model.

    The API route and MongoDB structure do not need to change
    when the real model is integrated.
    """

    return {
        "report_type": "CBC",

        "source_image": filename,

        "results": {
            "wbc": {
                "value": 7.4,
                "unit": "x10^9/L"
            },

            "rbc": {
                "value": 4.8,
                "unit": "x10^12/L"
            },

            "hemoglobin": {
                "value": 14.2,
                "unit": "g/dL"
            },

            "hematocrit": {
                "value": 42.1,
                "unit": "%"
            },

            "platelets": {
                "value": 250,
                "unit": "x10^9/L"
            }
        },

        "differential": {
            "neutrophils": {
                "value": 58,
                "unit": "%"
            },

            "lymphocytes": {
                "value": 32,
                "unit": "%"
            },

            "monocytes": {
                "value": 6,
                "unit": "%"
            },

            "eosinophils": {
                "value": 3,
                "unit": "%"
            },

            "basophils": {
                "value": 1,
                "unit": "%"
            }
        },

        "interpretation": (
            "Dummy CBC report generated for development testing. "
            "This is not a real medical result."
        ),

        "generated_at": datetime.now(
            timezone.utc
        )
    }