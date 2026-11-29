from django.urls import path

from . import views

urlpatterns = [
    path('product/<str:model>', views.product_review, name='review_product'),
    path('eligibility/<str:model>', views.eligibility, name='review_eligibility'),
    path('mine', views.my_reviews, name='review_mine'),
    path('invite/<str:token>', views.invite, name='review_invite'),
    path('unsubscribe', views.unsubscribe, name='review_unsubscribe'),
]
