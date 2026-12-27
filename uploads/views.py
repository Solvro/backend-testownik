import logging

from django.core.exceptions import ValidationError
from django.utils.text import Truncator
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import permissions, status
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import UploadedImage
from .serializers import UploadedImageSerializer
from .utils import MAX_FILE_SIZE, process_uploaded_image

logger = logging.getLogger(__name__)


class ImageUploadView(APIView):
    """
    API endpoint for uploading images.

    Accepts multipart/form-data with 'image' field.
    Validates, resizes (if needed), converts to AVIF, and stores the image.
    Returns metadata including the URL for use in questions/answers.
    """

    parser_classes = (MultiPartParser, FormParser)
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        summary="Upload an image",
        description=(
            "Uploads an image file (max 10MB). Supported formats: JPEG, PNG, GIF, WEBP, AVIF. "
            "Images larger than 1920px are automatically resized. "
            "Static images are converted to AVIF. "
            "Animated GIFs are preserved in original format. "
            "Returns the image UUID and URL for use in question/answer creation."
        ),
        request={
            "multipart/form-data": {
                "type": "object",
                "properties": {
                    "image": {
                        "type": "string",
                        "format": "binary",
                        "description": "Image file (JPEG, PNG, GIF, WEBP, or AVIF)",
                    }
                },
                "required": ["image"],
            }
        },
        responses={
            201: UploadedImageSerializer,
            400: OpenApiResponse(description="Invalid file, unsupported format, or size limit exceeded"),
            401: OpenApiResponse(description="Authentication required"),
        },
        tags=["uploads"],
    )
    def post(self, request, *args, **kwargs):
        if "image" not in request.FILES:
            raise DRFValidationError("No image file provided. Use 'image' field in multipart form data.")

        image_file = request.FILES["image"]

        try:
            processed_file, width, height, content_type = process_uploaded_image(image_file)
        except ValidationError as e:
            logger.warning(
                "Image validation failed for user %s: %s - %s",
                request.user.id,
                image_file.name,
                str(e),
            )
            # Only expose known validation messages. Decoder exceptions can contain private details.
            if e.code == "file_too_large":
                raise DRFValidationError(
                    {"image": f"File too large. Maximum size is {MAX_FILE_SIZE // (1024 * 1024)}MB."}, code=e.code
                ) from e
            if e.code == "unsupported_format":
                raise DRFValidationError(
                    {"image": "Unsupported image format. Allowed: JPEG, PNG, GIF, WEBP, AVIF."}, code=e.code
                ) from e
            raise DRFValidationError({"image": "Invalid image file. Please check format, size, and dimensions."}) from e

        except Exception:
            logger.exception(
                "Image processing failed for user %s: %s",
                request.user.id,
                image_file.name,
            )
            raise DRFValidationError("Image processing failed. Please try a different file.")

        uploaded_image = UploadedImage.objects.create(
            image=processed_file,
            original_filename=Truncator(image_file.name).chars(255, truncate=""),
            content_type=content_type,
            file_size=processed_file.size,
            width=width,
            height=height,
            uploaded_by=request.user,
        )

        serializer = UploadedImageSerializer(uploaded_image, context={"request": request})
        return Response(serializer.data, status=status.HTTP_201_CREATED)
