from django.http import JsonResponse
from django.middleware.csrf import get_token
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET


@require_GET
@never_cache
@ensure_csrf_cookie
def csrf(request):
    """
    Returns CSRF token in JSON and also ensures the csrftoken cookie is set.
    This allows localhost frontend to obtain the token without reading cookie.
    """
    user = getattr(request, "user", None)
    account = user.pk if user is not None and user.is_authenticated else None
    # `account`: who this browser is right now (P1-5). Read in the same
    # request as the token, so a client can decide whether to replay a write.
    return JsonResponse({"csrfToken": get_token(request), "account": account})
