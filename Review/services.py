"""Creating / editing a verified-buyer review (shared by the account and the
invitation-link endpoints).

Resubmission rule: the author can always edit their review. Any change puts
it back to `pending` (and hides it from the product page until a moderator
approves it again); the old rejection reason is cleared. Saving the exact
same rating/title/text again changes nothing.
"""
import uuid

from django.db import IntegrityError, transaction
from django.utils import timezone

from Product.models import ProductReview

from .eligibility import display_name_for, existing_review


class ReviewConflict(Exception):
    pass


def save_review(product, *, customer, email, order, order_item, data):
    """Create or update the buyer's review. Returns (review, created, changed)."""
    now = timezone.now()
    with transaction.atomic():
        review = existing_review(product, customer=customer, email=email)
        if review is not None:
            review = ProductReview.objects.select_for_update().get(pk=review.pk)
            same = (review.rating == data['rating'] and review.title == data['title']
                    and review.content == data['content'])
            if same:
                return review, False, False
            review.rating = data['rating']
            review.title = data['title']
            review.content = data['content']
            review.status = ProductReview.STATUS_PENDING
            review.rejection_reason = ''
            review.submitted_at = now
            if review.order_item_id is None and order_item is not None:
                review.order_item, review.order = order_item, order
            review.save()
            return review, False, True

        review = ProductReview(
            product=product,
            customer=customer,
            reviewer_email=(email or '').lower(),
            order=order,
            order_item=order_item,
            verified_buyer=True,
            display_name=display_name_for(customer, order),
            slug=f'r-{uuid.uuid4().hex[:16]}',
            rating=data['rating'],
            title=data['title'],
            content=data['content'],
            status=ProductReview.STATUS_PENDING,
            submitted_at=now,
        )
        try:
            with transaction.atomic():
                review.save()
        except IntegrityError as exc:  # a parallel request created it first
            raise ReviewConflict() from exc
        return review, True, True
