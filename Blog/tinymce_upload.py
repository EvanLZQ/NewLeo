import io
import uuid

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.http import JsonResponse
from django.views.decorators.http import require_POST

from PIL import Image

ALLOWED_PIL_FORMATS = {'JPEG', 'PNG', 'WEBP', 'GIF'}
MAX_BYTES = 10 * 1024 * 1024  # 10 MB


@require_POST
def upload_tinymce_image(request):
    if not (request.user.is_authenticated and request.user.is_staff):
        return JsonResponse({'error': 'Forbidden'}, status=403)

    f = request.FILES.get('file')
    if not f:
        return JsonResponse({'error': 'No file provided'}, status=400)
    if f.size > MAX_BYTES:
        return JsonResponse({'error': 'File too large (10 MB max)'}, status=400)

    data = f.read()
    try:
        Image.open(io.BytesIO(data)).verify()          # integrity check
        fmt = Image.open(io.BytesIO(data)).format      # re-open: verify() closes
    except Exception:
        return JsonResponse({'error': 'Invalid image file'}, status=400)

    if fmt not in ALLOWED_PIL_FORMATS:
        return JsonResponse({'error': f'Unsupported format: {fmt}'}, status=400)

    ext = 'jpg' if fmt == 'JPEG' else fmt.lower()
    filename = f"{uuid.uuid4().hex}.{ext}"
    rel_path = f"blog_images/{filename}"

    saved_name = default_storage.save(rel_path, ContentFile(data))
    location = f"{settings.MEDIA_BASE_URL}{default_storage.url(saved_name)}"

    return JsonResponse({'location': location})
