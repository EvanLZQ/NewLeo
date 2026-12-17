"""Who may touch a cart item (CompleteSet) or a prescription upload.

Security fix, 2026-11-11 (PR #6 acceptance blocker): cart item ids are
sequential, and the old check let *anyone* read, change or delete any item
that was not yet on an order. Ownership is now explicit:

Signed-in customer U owns CompleteSet S when
  * S is in U's shopping cart, or
  * S is on one of U's orders, or
  * S is not on an order and was created by U (``created_by``), or
  * S is not on an order, has no ``created_by``, and carries this browser
    session's guest token (made while signed out in this same session,
    before it was added to a cart).

A guest (signed-out) session owns S when
  * S is in this session's guest cart (``session['guest_cart_id']``) and no
    account has claimed it (``created_by`` empty), or
  * S is not on an order, has no ``created_by``, and carries this session's
    guest token (``session['cart_owner_token']``).

There is deliberately no "anything not on an order" fallback any more.
Callers must answer 404 for anything not owned, so an id can't be
confirmed by counting.

Guest token, 2026-11-15 (guest "Saved prescriptions" vanished on refresh):
the token used to live only in the Django session. A brand-new visitor's
first requests often run concurrently (e.g. the storefront's guest-cart
fetch and "Save prescription"); with no session cookie yet, each of them
created its own session and the browser kept whichever Set-Cookie came
last, so rows stamped with the losing session's token were orphaned. The
storefront now also creates a random per-browser token itself (synchronously,
before any request, kept in localStorage) and sends it in the ``elw_guest``
cookie. When present and well-formed, that token is what new guest rows are
stamped with (stored as its SHA-256, never in the clear) and it is accepted
alongside the session token for ownership, so it no longer matters which
session cookie won. Without the cookie everything works exactly as before.
"""
import hashlib
import re
import secrets

from django.db.models import Q

SESSION_TOKEN_KEY = 'cart_owner_token'


def _is_authenticated(request):
    user = getattr(request, 'user', None)
    return bool(user is not None and user.is_authenticated)


# Storefront-generated per-browser guest token (see module docstring).
BROWSER_TOKEN_COOKIE = 'elw_guest'
# 32+ random URL-safe characters (the storefront sends 43: 32 random bytes,
# base64url). Anything else is ignored, so a short or guessable value can
# never become an owner token.
_BROWSER_TOKEN_RE = re.compile(r'^[A-Za-z0-9_-]{32,128}$')


def _browser_token(request):
    """Owner token derived from the ``elw_guest`` cookie, or None. Stored and
    compared as a SHA-256 hex digest (64 chars, fits the guest_token
    columns), so a database copy never contains the cookie value itself."""
    cookies = getattr(request, 'COOKIES', None) or {}
    raw = cookies.get(BROWSER_TOKEN_COOKIE) or ''
    if not _BROWSER_TOKEN_RE.match(raw):
        return None
    return hashlib.sha256(raw.encode('ascii')).hexdigest()


def _session_token(request, create=False):
    session = getattr(request, 'session', None)
    if session is None:
        return None
    token = session.get(SESSION_TOKEN_KEY)
    if not token and create:
        token = secrets.token_urlsafe(32)
        session[SESSION_TOKEN_KEY] = token
    return token or None


def get_guest_token(request, create=False):
    """The owner token to stamp on a row this signed-out browser creates:
    the storefront's per-browser token when sent, else this session's
    server-side token (``create=True`` mints one, as before)."""
    return _browser_token(request) or _session_token(request, create=create)


def get_guest_tokens(request):
    """Every owner token this request proves: the per-browser token and the
    session token (rows stamped before the browser token existed, or by a
    client that does not send it). Never contains empty values."""
    tokens = []
    for token in (_browser_token(request), _session_token(request)):
        if token and token not in tokens:
            tokens.append(token)
    return tokens


def _token_matches(request, stored):
    return bool(stored) and any(
        secrets.compare_digest(token, stored) for token in get_guest_tokens(request))


def owned_complete_sets_q(request):
    """Q filter over CompleteSet for the sets this request may access.
    Returns None when the caller owns nothing at all."""
    tokens = get_guest_tokens(request)
    session_q = None
    if tokens:
        session_q = Q(order__isnull=True, created_by__isnull=True, guest_token__in=tokens)

    if _is_authenticated(request):
        user = request.user
        q = Q(order__customer=user) | Q(order__isnull=True, created_by=user)
        if user.shopping_cart_id:
            q |= Q(shoppingcart__id=user.shopping_cart_id)
        if session_q is not None:
            q |= session_q
        return q

    q = None
    guest_cart_id = request.session.get('guest_cart_id') if hasattr(request, 'session') else None
    if guest_cart_id:
        # Membership alone is not ownership: once an account has claimed the
        # pair (created_by set) a guest session that still lists it in its
        # cart (two sessions sharing one browser token) loses all access.
        q = Q(shoppingcart__id=guest_cart_id, created_by__isnull=True)
    if session_q is not None:
        q = session_q if q is None else (q | session_q)
    return q


def owned_complete_sets(request):
    from .models import CompleteSet
    q = owned_complete_sets_q(request)
    if q is None:
        return CompleteSet.objects.none()
    return CompleteSet.objects.filter(q).distinct()


def get_owned_complete_set(request, set_id):
    """The CompleteSet if this request owns it, else None (caller -> 404)."""
    from .models import CompleteSet
    q = owned_complete_sets_q(request)
    if q is None:
        return None
    pk = owned_complete_sets(request).filter(id=set_id).values_list('id', flat=True).first()
    if pk is None:
        return None
    return CompleteSet.objects.get(pk=pk)


def lock_owned_complete_set(request, set_id):
    """The CompleteSet, row-locked, if this request STILL owns it once the lock
    is held, else None. Call inside ``transaction.atomic``: ownership is judged
    on the committed state after any competing claim (attach_for_account locks
    the same row), and the returned instance is fresh, so saving it cannot
    write back stale ownership fields."""
    from .models import CompleteSet
    try:
        set_id = int(set_id)
    except (TypeError, ValueError):
        return None
    locked = CompleteSet.objects.select_for_update().filter(pk=set_id).first()
    if locked is None:
        return None
    return get_owned_complete_set(request, set_id)


def caller_owns_complete_set(request, set_id):
    return owned_complete_sets(request).filter(id=set_id).exists()


def stamp_new_complete_set(request, complete_set):
    """Record who created a new cart item, so only they can claim it."""
    from .models import CompleteSet
    if _is_authenticated(request):
        fields = {'created_by': request.user, 'guest_token': ''}
    else:
        fields = {'created_by': None, 'guest_token': get_guest_token(request, create=True)}
    CompleteSet.objects.filter(pk=complete_set.pk).update(**fields)
    for key, value in fields.items():
        setattr(complete_set, key, value)


def attach_for_account(user, complete_set_ids, request=None, require_owned=False,
                       recover_order_id=None, recover_cart_id=None):
    """The ids among ``complete_set_ids`` that ``user`` may hold in an account
    cart, claiming unclaimed guest-made pairs on the way.

    The candidate rows are locked (pk order, so concurrent attachers cannot
    deadlock) and judged AFTER the lock, so two accounts holding the same
    guest token cannot both attach one pair: the second sees it claimed.
    Allowed: pairs nobody has claimed (guest-made; claimed now unless already
    on an order) and pairs the account already owns. Refused: a pair claimed
    by another account, or placed on another account's order. With
    ``require_owned`` the request's own ownership rule is applied as well
    (pairs from a client-supplied id list). Call inside ``transaction.atomic``.

    ``recover_order_id`` is the signed-out session's own pending guest order
    (``session['guest_pending_order_id']``): a guest who signs in mid-checkout
    keeps the pairs of THAT order, which are then claimed like any other
    (exclusive ownership, every other guest hold revoked) and stay on the
    order. Pairs on any other guest order (completed, cancelled, someone
    else's) are refused. ``recover_cart_id`` is the guest cart being merged:
    the pending order the checkout tied to that cart (``guest_cart_ref``,
    written in the order's own transaction) is the session's own order even
    when the session has not learned its id yet. Those order rows are locked
    before the pair rows (the cleanup's order) and read again after them.
    """
    from .models import CompleteSet
    ids = sorted({int(i) for i in complete_set_ids})
    if not ids:
        return []
    # Lock order: order rows FIRST, then pair rows (each in pk order), the
    # order the checkout cleanup (_cancel_orders) takes them in; taking the
    # pairs first deadlocked against it. Which orders are recoverable does not
    # depend on the pairs, so the known ones are read (and locked) first.
    # A pending order whose transaction was still open when we started holds
    # the pair locks and only becomes visible once we have waited for them, so
    # the orders are read once more after the pair locks (plain read: no lock
    # is taken after the pairs; the pair locks already serialise us with
    # anything that would free or re-attach those pairs).
    recoverable = set()
    own = None
    if recover_order_id is not None or recover_cart_id is not None:
        from .models import OrderInfo
        own = Q()
        if recover_order_id is not None:
            own |= Q(pk=recover_order_id)
        if recover_cart_id is not None:
            own |= Q(guest_cart_ref=recover_cart_id)

        def _recoverable(locked):
            qs = OrderInfo.objects.filter(
                own, customer__isnull=True, payment_status='UNPAID').exclude(order_status='CANCELED')
            if locked:
                qs = qs.select_for_update().order_by('pk')
            return set(qs.values_list('pk', flat=True))
        recoverable = _recoverable(locked=True)
    list(CompleteSet.objects.select_for_update().filter(pk__in=ids).order_by('pk').values_list('pk', flat=True))
    if own is not None:
        recoverable |= _recoverable(locked=False)
    rows = list(CompleteSet.objects.filter(pk__in=ids).values(
        'pk', 'created_by_id', 'order_id', 'order__customer_id'))
    allowed_by_request = None
    if require_owned and request is not None:
        allowed_by_request = set(owned_complete_sets(request).filter(
            pk__in=ids).values_list('pk', flat=True))
    ok, to_claim = [], []
    for r in rows:
        if allowed_by_request is not None and r['pk'] not in allowed_by_request:
            continue
        if r['created_by_id'] not in (None, user.pk):
            continue
        on_recovered_order = False
        if r['order_id'] is not None:
            if r['order__customer_id'] is None:
                # A guest order's pair: only this session's pending order.
                if r['order_id'] not in recoverable:
                    continue
                on_recovered_order = True
            elif r['order__customer_id'] != user.pk:
                continue
        ok.append(r['pk'])
        if r['created_by_id'] is None and (r['order_id'] is None or on_recovered_order):
            to_claim.append(r['pk'])
    if to_claim:
        claim_for_account(user, to_claim, order_ids=recoverable)
    return ok


def claim_for_account(user, complete_set_ids, order_ids=()):
    """Pairs a signed-out browser made, once they are in ``user``'s cart, belong
    to that account (not to whoever later holds the browser token). Only rows
    nobody has claimed and that are not on an order (or are on one of ``order_ids``,
    the session's own pending guest order) are touched."""
    from .models import CompleteSet
    ids = list(complete_set_ids)
    if not ids:
        return 0
    on_order = Q(order__isnull=True)
    if order_ids:
        on_order |= Q(order_id__in=list(order_ids))
    claimed = list(CompleteSet.objects.filter(
        on_order, pk__in=ids, created_by__isnull=True,
    ).values_list('pk', flat=True))
    if not claimed:
        return 0
    updated = CompleteSet.objects.filter(pk__in=claimed).update(created_by=user, guest_token='')
    # Revoke every other guest session's hold: a signed-out cart (no account
    # attached) that lists the pair loses it (e.g. a second session that
    # shares the browser guest token and added the same pair).
    from Customer.models import ShoppingCart
    through = ShoppingCart.eyeglasses_set.through
    through.objects.filter(
        completeset_id__in=claimed, shoppingcart__customer__isnull=True,
    ).delete()
    return updated


# ── Prescription uploads ─────────────────────────────────────────────────────

def upload_owner_fields(request):
    if _is_authenticated(request):
        return {'customer': request.user, 'guest_token': ''}
    return {'customer': None, 'guest_token': get_guest_token(request, create=True)}


def caller_made_upload(request, upload):
    """True if this request uploaded the file (same account, or same signed-out
    session). This is what allows attaching an upload to a cart item."""
    if upload.customer_id is not None:
        return _is_authenticated(request) and request.user.pk == upload.customer_id
    return _token_matches(request, upload.guest_token)


def caller_can_read_upload(request, upload):
    """Download access: staff, the uploader, or whoever owns a cart item /
    order the file is attached to (e.g. a guest who then signed in)."""
    user = getattr(request, 'user', None)
    if user is not None and user.is_authenticated and user.is_staff:
        return True
    if caller_made_upload(request, upload):
        return True
    return owned_complete_sets(request).filter(prescription_upload=upload).exists()


# ── Typed prescriptions (PrescriptionInfo) ───────────────────────────────────
#
# Security fix, 2026-11-11 (acceptance follow-up to the cart fix): the
# prescription endpoints treated every row with customer=NULL ("guest Rx") as
# readable, editable and deletable by anyone, and the ids are sequential.
# Same model as the cart now:
#
#   * Staff may access every prescription (detail/batch only; see
#     ``include_staff``).
#   * Signed-in user U owns Rx P when P.customer is U, or P is a guest Rx
#     (customer NULL) that carries this browser session's guest token (typed
#     while signed out in this same session), or P is a guest Rx attached to a
#     cart item / order that U owns.
#   * A guest session owns P when P is a guest Rx carrying this session's
#     guest token, or a guest Rx attached to a cart item this session owns.
#   * Nothing else. Legacy guest rows typed before this fix have no token, so
#     they are reachable only through a cart item / order their owner holds
#     (or by staff). Callers answer 404 for everything not owned.

def _is_staff(request):
    user = getattr(request, 'user', None)
    return bool(user is not None and user.is_authenticated and user.is_staff)


def owned_prescriptions_q(request, include_staff=True):
    """Q over PrescriptionInfo for what this request may access, or None
    when it owns nothing. Staff get an empty Q (everything) when
    ``include_staff``."""
    if include_staff and _is_staff(request):
        return Q()
    q = None
    if _is_authenticated(request):
        q = Q(customer=request.user)
    tokens = get_guest_tokens(request)
    if tokens:
        token_q = Q(customer__isnull=True, guest_token__in=tokens)
        q = token_q if q is None else (q | token_q)
    sets_q = owned_complete_sets_q(request)
    if sets_q is not None:
        from .models import CompleteSet
        attached = (CompleteSet.objects.filter(sets_q)
                    .exclude(prescription__isnull=True)
                    .values('prescription_id'))
        via_set_q = Q(customer__isnull=True, id__in=attached)
        q = via_set_q if q is None else (q | via_set_q)
    return q


def owned_prescriptions(request, include_staff=True, include_archived=False):
    """Prescriptions this request may access. Archived ones (deleted by the
    customer but still referenced by a cart item / order) are left out unless
    ``include_archived`` (read-only lookups of what is already on a cart item)."""
    from Prescription.models import PrescriptionInfo
    q = owned_prescriptions_q(request, include_staff=include_staff)
    if q is None:
        return PrescriptionInfo.objects.none()
    qs = PrescriptionInfo.objects.filter(q).distinct()
    if not include_archived:
        qs = qs.filter(archived_at__isnull=True)
    return qs


def get_owned_prescription(request, rx_id, include_staff=True, include_archived=False):
    """The PrescriptionInfo if this request may access it, else None (the
    caller answers 404 / "not found", same as a missing id)."""
    from Prescription.models import PrescriptionInfo
    try:
        rx_id = int(rx_id)
    except (TypeError, ValueError):
        return None
    pk = (owned_prescriptions(request, include_staff=include_staff,
                              include_archived=include_archived)
          .filter(id=rx_id).values_list('id', flat=True).first())
    if pk is None:
        return None
    return PrescriptionInfo.objects.get(pk=pk)


def prescription_owner_fields(request):
    """Owner fields for a new typed prescription: the account, or (signed
    out) this session's guest token, minted if needed."""
    if _is_authenticated(request):
        return {'customer': request.user, 'guest_token': ''}
    return {'customer': None, 'guest_token': get_guest_token(request, create=True)}


def claim_guest_prescriptions(request):
    """Signed in: move the prescriptions this browser typed while signed out
    (customer NULL, carrying one of this request's guest tokens) onto the
    account, so they appear in the account's saved list -- the prescription
    counterpart of the guest-cart merge. Only rows proven by this request's
    own tokens are touched. Returns the number of rows claimed."""
    if not _is_authenticated(request):
        return 0
    tokens = get_guest_tokens(request)
    if not tokens:
        return 0
    from Prescription.models import PrescriptionInfo
    from Prescription.limits import MAX_SAVED_PRESCRIPTIONS
    # Respect the per-customer cap: claim the newest guest rows that still
    # fit; the rest stay with this browser's guest token (not lost).
    room = MAX_SAVED_PRESCRIPTIONS - PrescriptionInfo.objects.filter(
        customer=request.user, archived_at__isnull=True).count()
    if room <= 0:
        return 0
    ids = list(PrescriptionInfo.objects
               .filter(customer__isnull=True, guest_token__in=tokens,
                       archived_at__isnull=True)
               .order_by('-created_at', '-id')
               .values_list('id', flat=True)[:room])
    if not ids:
        return 0
    return (PrescriptionInfo.objects.filter(id__in=ids)
            .update(customer=request.user, guest_token=''))


# ── Guest wish lists ─────────────────────────────────────────────────────────
# WishList rows have no owner column; a signed-in customer's list is
# CustomerInfo.wish_list. A signed-out visitor's list is bound to the Django
# session when it is created (key below). Anything else answers 404.

SESSION_WISH_LIST_KEY = 'guest_wish_list_id'


def caller_owns_wish_list(request, list_id):
    if _is_staff(request):
        return True
    try:
        list_id = int(list_id)
    except (TypeError, ValueError):
        return False
    if _is_authenticated(request) and request.user.wish_list_id == list_id:
        return True
    session = getattr(request, 'session', None)
    return bool(session is not None and session.get(SESSION_WISH_LIST_KEY) == list_id)
