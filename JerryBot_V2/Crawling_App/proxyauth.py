"""관리자 화면(/admin/) 자동 로그인 — Caddy 가 확인해 넘긴 신원으로 Django 로그인을 대신한다.

사이트 입구(Caddy)는 슬랙 로그인 하나로 사람을 확인한다(vps-infra/caddy/Caddyfile 의 forward_auth).
확인이 끝나면 Caddy 가 요청에 두 헤더를 붙여 보낸다.

    X-Remote-User: jerry     자금관리 user_mst.login_id
    X-User-Admin:  true      자금관리 user_mst.is_admin

/admin/ 은 Caddy 가 이미 관리자만 통과시키는 경로라, 여기서 Django 아이디·비밀번호를 또 묻는 것은
같은 사람에게 로그인을 두 번 시키는 셈이다. 그래서 위 헤더가 있으면 같은 이름의 Django 관리자 계정으로
로그인시킨다. Django 의 RemoteUserMiddleware 와 같은 생각이지만, 아래 조건을 전부 만족할 때만 동작하도록
좁혔다.

  1. 설정 TRUST_PROXY_ADMIN_HEADER 가 켜져 있다(서버 docker-compose 에서만 켠다. 로컬 개발은 꺼짐)
  2. 경로가 /admin/ 으로 시작한다(친구도 쓰는 크롤러 웹 화면 /api/... 에는 적용하지 않는다)
  3. GET/HEAD 요청이다(로그인하면 CSRF 토큰이 바뀌어 진행 중이던 POST 가 깨지므로)
  4. X-User-Admin 이 정확히 "true" 다
  5. X-Remote-User 와 같은 이름의 Django 계정이 이미 있고, 사용 중(is_active)이며 관리자(is_staff)다
     — 모르는 이름이면 계정을 만들지 않는다

하나라도 아니면 아무것도 하지 않는다. 그러면 Django 는 평소처럼 비밀번호 로그인 화면을 보여 준다.

왜 헤더를 믿어도 되나: 브라우저가 같은 헤더를 보내도 Caddy 가 사이트 입구에서 먼저 지운다(strip_identity).
SSH 터널용 :8080 도 헤더를 지우므로 거기서는 예전처럼 비밀번호 로그인이다 — 슬랙이나 finance-api 가
고장 났을 때 쓰는 비상구로 남겨 둔다.
"""

import logging

from django.conf import settings
from django.contrib import auth
from django.contrib.auth import get_user_model

log = logging.getLogger(__name__)

ADMIN_PREFIX = '/admin/'
MODEL_BACKEND = 'django.contrib.auth.backends.ModelBackend'


class TrustedAdminHeaderMiddleware:
    """AuthenticationMiddleware 뒤에 둔다(request.user 와 세션이 필요하다)."""

    def __init__(self, get_response):
        """다음 미들웨어(또는 뷰) 호출 함수를 보관한다."""
        self.get_response = get_response

    def __call__(self, request):
        """TRUST_PROXY_ADMIN_HEADER 가 켜진 서버에서만 요청 전 자동 로그인을 시도한다."""
        if getattr(settings, 'TRUST_PROXY_ADMIN_HEADER', False):
            self._maybe_login(request)
        return self.get_response(request)

    def _maybe_login(self, request):
        """/admin/ 의 GET·HEAD 요청이고 Caddy 관리자 헤더가 유효할 때만 해당 Django 관리자 세션으로 로그인시킨다."""
        if not request.path.startswith(ADMIN_PREFIX) or request.method not in ('GET', 'HEAD'):
            return
        if request.META.get('HTTP_X_USER_ADMIN', '') != 'true':
            return
        name = request.META.get('HTTP_X_REMOTE_USER', '').strip()
        if not name:
            return
        if request.user.is_authenticated and request.user.get_username() == name:
            return  # 이미 같은 사람으로 로그인돼 있다
        user = get_user_model().objects.filter(username=name, is_active=True, is_staff=True).first()
        if user is None:
            log.warning('관리자 자동 로그인 거절: 사용 중인 Django 관리자 계정이 아님 (%s)', name)
            return
        auth.login(request, user, backend=MODEL_BACKEND)
        log.info('관리자 자동 로그인: %s (슬랙 로그인 확인 헤더)', name)
