from django.utils import translation


class AdminLocaleMiddleware:
    """Force zh-hans for /admin/, leave everything else alone."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path.startswith('/admin/'):
            with translation.override('zh-hans'):
                return self.get_response(request)
        return self.get_response(request)
