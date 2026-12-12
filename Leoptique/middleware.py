class AdminFrameOptionsMiddleware:
    """Keep X-Frame-Options SAMEORIGIN for /admin/ only.

    The project default is DENY (settings.X_FRAME_OPTIONS), but jazzmin's
    related-object popups ("related_modal_active") open admin pages inside
    same-origin iframes, which DENY would break. Listed after
    XFrameOptionsMiddleware, so its response hook runs first and the header
    it sets is left alone by Django's own middleware.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if request.path.startswith('/admin/') and 'X-Frame-Options' not in response:
            response['X-Frame-Options'] = 'SAMEORIGIN'
        return response
