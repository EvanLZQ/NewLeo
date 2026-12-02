"""
仅对 /admin/ 路径激活多伦多时区（America/Toronto）显示时间。
API 路径和邮件模板不受影响（存储仍为 UTC）。
"""
import zoneinfo

from django.utils import timezone

TORONTO_TZ = zoneinfo.ZoneInfo('America/Toronto')


class AdminTimezoneMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path.startswith('/admin/'):
            timezone.activate(TORONTO_TZ)
        else:
            timezone.deactivate()
        response = self.get_response(request)
        return response
