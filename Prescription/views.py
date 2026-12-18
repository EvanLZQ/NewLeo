from django.utils import timezone
from rest_framework.decorators import api_view
from rest_framework.response import Response
from rest_framework import status
from .models import PrescriptionInfo
from .serializer import PrescriptionSerializer
from rest_framework.decorators import throttle_classes
from Leoptique.throttles import GuestPrescriptionThrottle
from .limits import create_with_cap
from Customer.account_guard import guard_expected_account


# Security fix 2026-11-11: guest prescriptions (customer NULL) used to be
# readable, editable and deletable by anyone who counted up the ids. Every
# by-id access now goes through Order/ownership.py (owner account, the same
# signed-out session, or staff); everything else is 404, exactly like an id
# that does not exist.

def _in_use(prescription):
    """True when any cart item / order line (CompleteSet) references it."""
    from Order.models import CompleteSet
    return CompleteSet.objects.filter(prescription=prescription).exists()


def _rx_not_found():
    return Response({"error": "Not found"}, status=status.HTTP_404_NOT_FOUND)


@api_view(['GET', 'POST'])
@throttle_classes([GuestPrescriptionThrottle])
@guard_expected_account
def prescription_list_create(request):
    from Order.ownership import claim_guest_prescriptions, prescription_owner_fields
    if request.method == 'GET':
        # The signed-in customer's own saved prescriptions only (never all
        # rows, not even for staff; staff use the admin).
        if request.user.is_authenticated:
            # Prescriptions this browser saved while signed out join the
            # account first (like the guest cart merge), so a guest who
            # signs in or signs up still finds them here.
            claim_guest_prescriptions(request)
            prescriptions = PrescriptionInfo.objects.filter(
                customer=request.user, archived_at__isnull=True)
        else:
            prescriptions = PrescriptionInfo.objects.none()
        serializer = PrescriptionSerializer(prescriptions, many=True)
        return Response(serializer.data)

    elif request.method == 'POST':
        serializer = PrescriptionSerializer(data=request.data)
        if serializer.is_valid():
            # At most MAX_SAVED_PRESCRIPTIONS per customer / guest browser
            # (400 prescription_limit_reached past that).
            # Signed in: linked to the account. Signed out: bound to this
            # browser session's server-side guest token, so only this session
            # (or whoever owns the cart item it is put on) can read it back.
            return create_with_cap(
                request, serializer, **prescription_owner_fields(request))
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['GET', 'PATCH', 'DELETE'])
@guard_expected_account
def prescription_detail(request, pk):
    from Order.ownership import get_owned_prescription
    # Archived rows stay readable (the cart item that still uses one shows it)
    # but can't be edited or deleted again.
    prescription = get_owned_prescription(
        request, pk, include_archived=request.method == 'GET')
    if prescription is None:
        # Same answer for "doesn't exist" and "not yours" (no id probing).
        return _rx_not_found()

    if request.method == 'GET':
        serializer = PrescriptionSerializer(prescription)
        return Response(serializer.data)

    elif request.method == 'PATCH':
        # Copy-on-write when a placed order uses this prescription
        # (Prescription/edits.py).
        from .edits import patch_prescription
        return patch_prescription(prescription, request.data)

    elif request.method == 'DELETE':
        # A prescription a cart item or order still points at is archived, not
        # deleted: CompleteSet.prescription is SET_NULL, so a hard delete would
        # blank the Rx on a placed order. Unreferenced rows are really deleted.
        if _in_use(prescription):
            prescription.archived_at = timezone.now()
            prescription.save(update_fields=['archived_at', 'updated_at'])
        else:
            prescription.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(['POST'])
def fetch_prescriptions_by_ids_post(request):
    from Order.ownership import owned_prescriptions
    ids = request.data.get('ids')

    if not ids or not isinstance(ids, list):
        return Response(
            {"error": "'ids' must be a non-empty list."},
            status=status.HTTP_400_BAD_REQUEST
        )
    clean_ids = []
    for value in ids[:100]:
        try:
            clean_ids.append(int(value))
        except (TypeError, ValueError):
            continue

    # Only rows this request owns (see Order/ownership.py); ids that are
    # missing or not owned are silently left out, indistinguishably.
    qs = owned_prescriptions(request).filter(id__in=clean_ids).order_by('id')
    serializer = PrescriptionSerializer(qs, many=True)
    return Response(serializer.data)


# ── Prescription photo / PDF upload (2026-11-11 QA, issue 1) ─────────────────

from rest_framework.decorators import parser_classes, throttle_classes  # noqa: E402
from rest_framework.parsers import MultiPartParser, FormParser  # noqa: E402
from rest_framework.throttling import AnonRateThrottle, UserRateThrottle  # noqa: E402

from Leoptique.throttles import SkipOnAccountMismatch  # noqa: E402
from .models import PrescriptionUpload  # noqa: E402
from .serializer import PrescriptionUploadSerializer  # noqa: E402
from .uploads import UploadRejected, validate_upload  # noqa: E402


class _AnonUploadThrottle(AnonRateThrottle):
    scope = "prescription_upload_anon"
    rate = "30/hour"


class _UserUploadThrottle(SkipOnAccountMismatch, UserRateThrottle):
    scope = "prescription_upload_user"
    rate = "60/hour"


@api_view(['POST'])
@parser_classes([MultiPartParser, FormParser])
@throttle_classes([_AnonUploadThrottle, _UserUploadThrottle])
@guard_expected_account
def prescription_upload(request):
    """POST multipart `file` → the stored upload (id, name, type, size,
    download_url). No public URL: the file goes to private storage.

    The id is what the cart item sends back as `prescription_upload`. Only
    this account (or this signed-out session) can attach it.
    """
    upload = request.FILES.get('file')
    try:
        content_type = validate_upload(upload)
    except UploadRejected as exc:
        return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    from Order.ownership import upload_owner_fields
    record = PrescriptionUpload(
        **upload_owner_fields(request),
        original_name=(upload.name or "")[:255],
        content_type=content_type,
        size=upload.size,
    )
    record.file.save(upload.name, upload, save=False)
    record.save()
    return Response(PrescriptionUploadSerializer(record).data, status=status.HTTP_201_CREATED)


# ── Authenticated download of a prescription upload ──────────────────────────

from django.http import FileResponse, Http404  # noqa: E402
from rest_framework.decorators import authentication_classes, permission_classes  # noqa: E402
from rest_framework.permissions import AllowAny  # noqa: E402
from rest_framework.authentication import SessionAuthentication  # noqa: E402

from .uploads import ALLOWED as _ALLOWED_TYPES  # noqa: E402


def _not_found():
    return Response({"error": "Not found"}, status=status.HTTP_404_NOT_FOUND)


@api_view(['GET'])
@authentication_classes([SessionAuthentication])
@permission_classes([AllowAny])
def prescription_upload_file(request, upload_id):
    """GET → the file, for staff, the uploader (account or the same signed-out
    session), or the owner of a cart item / order it is attached to.
    Everyone else gets 404, the same as for an id that doesn't exist.

    Always sent as an attachment with the stored (sniffed) Content-Type and
    `X-Content-Type-Options: nosniff`, and never cached by shared caches.
    """
    from Order.ownership import caller_can_read_upload
    try:
        upload = PrescriptionUpload.objects.get(pk=upload_id)
    except PrescriptionUpload.DoesNotExist:
        return _not_found()
    if not caller_can_read_upload(request, upload) or not upload.file:
        return _not_found()
    content_type = upload.content_type
    if content_type not in _ALLOWED_TYPES:
        content_type = "application/octet-stream"
    try:
        handle = upload.file.open("rb")
    except (FileNotFoundError, OSError):
        return _not_found()
    ext = _ALLOWED_TYPES.get(content_type, ("",))[0]
    download_name = upload.original_name or f"prescription{ext}"
    response = FileResponse(handle, as_attachment=True, filename=download_name,
                            content_type=content_type)
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    response["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return response
