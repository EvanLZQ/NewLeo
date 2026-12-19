from django.urls import path
from . import views

urlpatterns = [
    path('currency', views.getCurrencyConversion, name='currency'),
    path('sitemap.xml', views.sitemap_xml, name='sitemap'),
    path('faq', views.getFAQContents, name='faq'),
    path('page_image', views.getPageImage, name='page_image'),
    path('newsletter/subscribe', views.subscribe_newsletter, name='newsletter_subscribe'),
    path('welcome_offer', views.welcome_offer, name='welcome_offer'),
    path('contact', views.contact_us, name='contact_us'),
    path('content_cards', views.get_content_cards, name='content_cards'),
]
