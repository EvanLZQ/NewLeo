from django.contrib import admin
from .models import *

# Lens v1 models are hidden from admin (superseded by lens_workflow).
# Keeping models and data intact; only removing admin registration.
