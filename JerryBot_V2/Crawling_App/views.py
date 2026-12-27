"""읽기는 전부 DB에서 한다. 크롤링은 crawl_jobs 배치가 따로 돌린다.

예전에는 요청이 들어올 때마다 셀레니움을 띄워 응답이 수십 초 걸렸고,
그래서 '어떤 공고가 새로 올라왔는지'도 알 수 없었다.
"""

from functools import wraps

from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.http import JsonResponse
from django.db.models import Count, Min, Q
from rest_framework import status
from rest_framework.decorators import api_view, authentication_classes
from rest_framework.response import Response

from django.utils import timezone

from . import llm_client, notifications, outbox, services, webauth
from .models import EMPLOYMENT_TYPES, JOB_FAMILIES, Company, JobPosting, Keyword, Notification, Subscriber
from .serializers import CompanySerializer, JobPostingSerializer, SubscriberSerializer
from .sites import SITES, get_spec

DEFAULT_LIMIT = 50
MAX_LIMIT = 200


def require_api_key(view):
    """JERRYBOT_API_KEY 가 설정돼 있을 때만 X-API-Key 헤더를 검사한다."""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        """X-API-Key 가 설정값과 다르면 401. 설정값이 비어 있으면(로컬 개발) 검사하지 않는다."""
        expected = getattr(settings, 'JERRYBOT_API_KEY', '')
        if expected and request.headers.get('X-API-Key') != expected:
            return Response({'detail': 'invalid api key'}, status=status.HTTP_401_UNAUTHORIZED)
        return view(request, *args, **kwargs)

    return wrapper


def _parse_limit(request):
    """?limit= 값을 1~MAX_LIMIT 사이로 자른다. 숫자가 아니면 기본값.

    제한을 안 걸면 공고 수천 건이 한 번에 직렬화돼 슬랙 메시지 길이 제한도 넘고 응답도 느려진다.
    """
    try:
        limit = int(request.query_params.get('limit', DEFAULT_LIMIT))
    except (TypeError, ValueError):
        return DEFAULT_LIMIT
    return max(1, min(limit, MAX_LIMIT))


def _parse_keywords(request):
    """?keyword=백엔드,서버 또는 ?keyword=백엔드 서버 를 리스트로 편다.

    쉼표와 공백을 같이 받는 이유는 슬랙에서 사람이 둘 다 쓰기 때문이다.
    """
    raw = request.query_params.get('keyword') or request.query_params.get('keywords') or ''
    return [part for part in (token.strip() for token in raw.replace(',', ' ').split()) if part]


# ---------------------------------------------------------------------------
# 공고 조회
# ---------------------------------------------------------------------------

@api_view(['GET'])
@require_api_key
def company_list(request):
    """지원하는 기업 목록과 각 기업의 진행 중 공고 수."""
    companies = (Company.objects
                 .filter(is_active=True)
                 .annotate(open_count=Count('postings', filter=Q(postings__is_open=True))))
    if not companies.exists():
        # 아직 한 번도 크롤링하지 않은 상태에서도 목록은 보여준다.
        return Response([
            {'code': spec.code, 'name': spec.name, 'career_url': spec.url,
             'is_active': True, 'last_crawled_at': None, 'last_crawl_ok': True, 'open_count': 0,
             'state': 'ok'}
            for spec in SITES
        ])
    return Response(CompanySerializer(companies, many=True).data)


@api_view(['GET'])
@require_api_key
def posting_list(request):
    """공고 조회. ?company=naver &keyword=백엔드 서버 &limit=50"""
    company_code = request.query_params.get('company')
    if company_code and get_spec(company_code) is None:
        return Response({'detail': f'알 수 없는 기업: {company_code}'}, status=status.HTTP_404_NOT_FOUND)

    queryset = services.list_postings(
        company_code=company_code,
        keywords=_parse_keywords(request),
        only_open=request.query_params.get('include_closed') != '1',
    )
    total = queryset.count()
    postings = queryset[:_parse_limit(request)]
    return Response({
        'count': total,
        'results': JobPostingSerializer(postings, many=True).data,
    })


@api_view(['GET'])
@require_api_key
def company_postings(request, code):
    """기업별 공고. 예전 엔드포인트(/naver/ 등)와 같은 자리를 지킨다."""
    spec = get_spec(code)
    if spec is None:
        return Response({'detail': f'알 수 없는 기업: {code}'}, status=status.HTTP_404_NOT_FOUND)

    postings = services.list_postings(company_code=spec.code, keywords=_parse_keywords(request))
    company = Company.objects.filter(code=spec.code).first()
    return Response({
        'company': spec.name,
        'url': spec.url,
        'last_crawled_at': company.last_crawled_at if company else None,
        'count': postings.count(),
        'results': JobPostingSerializer(postings[:_parse_limit(request)], many=True).data,
    })


# ---------------------------------------------------------------------------
# 구독 (사용자별 키워드)
# ---------------------------------------------------------------------------

@api_view(['GET', 'POST'])
@require_api_key
def subscriber_detail(request, slack_user_id):
    """GET 은 구독 정보 조회, POST 는 채널/표시이름/알림 여부 갱신."""
    subscriber, _ = services.get_or_create_subscriber(
        slack_user_id,
        channel_id=request.data.get('channel_id', '') if request.method == 'POST' else '',
        display_name=request.data.get('display_name', '') if request.method == 'POST' else '',
    )
    if request.method == 'POST' and 'notify_enabled' in request.data:
        subscriber.notify_enabled = bool(request.data['notify_enabled'])
        subscriber.save(update_fields=['notify_enabled'])
    return Response(SubscriberSerializer(subscriber).data)


@api_view(['GET', 'POST', 'DELETE'])
@require_api_key
def subscriber_keywords(request, slack_user_id):
    """키워드 조회/추가/삭제. 본문: {"keywords": ["백엔드", "django"]}"""
    subscriber, _ = services.get_or_create_subscriber(
        slack_user_id, channel_id=request.data.get('channel_id', '') if request.data else '',
    )

    if request.method == 'GET':
        return Response({'keywords': subscriber.keyword_list()})

    keywords = request.data.get('keywords') or []
    if isinstance(keywords, str):
        keywords = [keywords]
    if not keywords:
        return Response({'detail': 'keywords 가 비어 있습니다.'}, status=status.HTTP_400_BAD_REQUEST)

    if request.method == 'POST':
        added, existing = services.add_keywords(subscriber, keywords)
        return Response({'added': added, 'already': existing, 'keywords': subscriber.keyword_list()})

    removed = services.remove_keywords(subscriber, keywords)
    return Response({'removed': removed, 'keywords': subscriber.keyword_list()})


@api_view(['GET'])
@require_api_key
def subscriber_matches(request, slack_user_id):
    """내 키워드에 맞는 공고 전체(이미 알림받은 것 포함)."""
    subscriber, _ = services.get_or_create_subscriber(slack_user_id)
    keywords = subscriber.keyword_list()
    if not keywords:
        return Response({'keywords': [], 'count': 0, 'results': []})

    queryset = JobPosting.objects.select_related('company').open().matching(keywords)
    return Response({
        'keywords': keywords,
        'count': queryset.count(),
        'results': JobPostingSerializer(queryset[:_parse_limit(request)], many=True).data,
    })


# ---------------------------------------------------------------------------
# 관리자 포털용 상태 요약 (/admin/status.json, 관리자 로그인 필요)
# ---------------------------------------------------------------------------

@staff_member_required
def portal_status(request):
    """관리자 포털 홈이 쓰는 현황 요약(기업·구독자·누적 수치).

    포털은 정적 HTML 이라 DB 를 직접 못 본다. 화면에 필요한 값을 여기서 한 번에 모아 준다.
    staff_member_required 라 로그인 안 하면 로그인 화면으로 넘어가고, 포털은 그 302 를 보고
    '로그인하세요' 안내로 바꿔 보여준다.
    """
    companies = (Company.objects
                 .annotate(open_count=Count('postings', filter=Q(postings__is_open=True)))
                 .order_by('name'))
    subscribers = Subscriber.objects.prefetch_related('keywords').order_by('slack_user_id')
    last_notification = (Notification.objects
                         .filter(decision='sent')
                         .order_by('-sent_at')
                         .values_list('sent_at', flat=True)
                         .first())
    return JsonResponse({
        'companies': [{
            'code': c.code, 'name': c.name, 'url': c.career_url,
            'is_active': c.is_active, 'paused': c.paused, 'open_count': c.open_count,
            'state': c.state,   # 위 불 값들을 조합한 상태 이름(Company.state)
            'last_crawled_at': c.last_crawled_at, 'last_crawl_ok': c.last_crawl_ok,
            'last_crawl_error': (c.last_crawl_error or '')[:120],
        } for c in companies],
        'subscribers': [{
            'slack_user_id': s.slack_user_id, 'display_name': s.display_name,
            'notify_enabled': s.notify_enabled, 'llm_filter_enabled': s.llm_filter_enabled,
            'keywords': s.keyword_list(),
        } for s in subscribers],
        'totals': {
            'open_postings': JobPosting.objects.filter(is_open=True).count(),
            'all_postings': JobPosting.objects.count(),
            'keywords': Keyword.objects.count(),
            'notifications': Notification.objects.filter(decision='sent').count(),
            'filtered_notifications': Notification.objects.filter(decision='filtered').count(),
        },
        'last_notification_at': last_notification,
        # 설정 화면(포털 /settings)의 서비스 상태 칸. 소켓은 호스트 llm-gatewayd 가 만든다(파일이 있으면 떠 있는 것).
        'llm_gateway': {'configured': llm_client.is_configured(), 'socket_ready': llm_client.is_socket_ready()},
        'outbox': outbox.stats(),   # 발송 대기열: 대기·실패 수, 가장 오래 기다린 분
    })


# ---------------------------------------------------------------------------
# 웹 사용자용 — 자금관리(finance-api)의 슬랙 로그인 세션을 그대로 읽는다.
#
# 위쪽 뷰들은 X-API-Key(슬랙봇 전용)로 지키지만, 이 아래는 사람이 브라우저로 직접 쓰는
# 화면이라 방식이 다르다. require_web_login 이 finance_session 쿠키에서 슬랙 사용자 ID 를
# 꺼내고, 그 사람의 Subscriber 를 찾아(없으면 새로 만들어) 뷰에 넘긴다.
# ---------------------------------------------------------------------------

def require_web_login(view):
    """finance_session 쿠키로 로그인 여부를 확인하고, Subscriber 를 view 에 넘긴다.

    로그인 안 됐으면 401 + loginUrl 을 준다. 프론트가 이 loginUrl 로 보내면 되므로
    "크롤링" 탭도 자금관리와 똑같은 슬랙 로그인 화면을 그대로 쓸 수 있다.
    """

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        """슬랙 로그인 쿠키로 사용자를 찾아 그 Subscriber 를 뷰에 넘긴다. 로그인 안 했으면 401 과 로그인 주소."""
        slack_user_id = webauth.current_slack_user_id(request)
        if not slack_user_id:
            return Response(
                {"detail": "로그인이 필요합니다", "loginUrl": "/api/auth/login"},
                status=status.HTTP_401_UNAUTHORIZED,
            )
        subscriber, _ = services.get_or_create_subscriber(slack_user_id)
        return view(request, subscriber, *args, **kwargs)

    return wrapper


def _crawl_request_row(r):
    """CrawlRequest 한 행을 웹 화면이 쓰는 키 이름(camelCase)으로 바꾼다."""
    return {
        "id": r.id,
        "companyName": r.company_name,
        "url": r.url,
        "note": r.note,
        "status": r.status,
        "statusLabel": r.get_status_display(),
        "adminNote": r.admin_note,
        "createdAt": r.created_at.isoformat(),
        "updatedAt": r.updated_at.isoformat(),
    }


_BYOK_PROVIDER_LABELS = dict(Subscriber.BYOK_PROVIDERS)


def _llm_key_payload(subscriber):
    """구독자의 BYOK 키 상태를 웹 응답 dict 로 정리한다. 기존 키(byok_provider 비어 있음)는 gemini 로 본다."""
    registered = bool(subscriber.gemini_key_last4)
    provider = (subscriber.byok_provider or 'gemini') if registered else ''
    return {
        "registered": registered,
        "provider": provider,
        "providerLabel": _BYOK_PROVIDER_LABELS.get(provider, provider) if registered else "",
        "last4": subscriber.gemini_key_last4,
        "model": subscriber.gemini_model,
        "checkedAt": subscriber.gemini_key_checked_at.isoformat() if subscriber.gemini_key_checked_at else None,
    }


@api_view(["GET"])
@authentication_classes([])  # Caddy basic_auth 헤더와 안 겹치게. 위 설명 참고
@require_web_login
def web_me(request, subscriber):
    """로그인한 사람 정보와 마이페이지에 필요한 값 전부. 프론트가 화면을 그리기 전에 한 번 부른다."""
    mode = notifications.judge_mode(subscriber)
    key_info = _llm_key_payload(subscriber)
    return Response({
        "slackUserId": subscriber.slack_user_id,
        "displayName": subscriber.display_name,
        "notifyEnabled": subscriber.notify_enabled,
        "notifyFrom": subscriber.notify_from.isoformat() if subscriber.notify_from else None,
        "keywords": subscriber.keyword_list(),
        # 정형 조건(LLM 없이 거름)
        "prefs": {
            "jobFamilies": subscriber.pref_job_families or [],
            "careerYears": subscriber.pref_career_years,
            "employmentTypes": subscriber.pref_employment_types or [],
        },
        "choices": {
            "jobFamilies": [{"value": k, "label": v} for k, v in JOB_FAMILIES],
            "employmentTypes": [{"value": k, "label": v} for k, v in EMPLOYMENT_TYPES],
            "llmProviders": [{"value": k, "label": v} for k, v in Subscriber.BYOK_PROVIDERS],
        },
        # 개인화 판정: owner(운영자 구독) / byok(내 AI API 키) / none(판정 안 함)
        "llmFilterEnabled": subscriber.llm_filter_enabled,
        "filterPrompt": subscriber.filter_prompt,
        "llmGatewayConfigured": llm_client.is_configured(),
        "isOwner": subscriber.slack_user_id in getattr(settings, "LLM_OWNER_SLACK_IDS", set()),
        "judgeMode": mode,
        "llmKey": key_info,
        "geminiKey": key_info,  # 구 프론트 하위 호환
        "isAdmin": webauth.current_is_admin(request),
    })


@api_view(["PUT"])
@authentication_classes([])
@require_web_login
def web_prefs(request, subscriber):
    """정형 조건 저장. 본문: {"jobFamilies": ["backend"], "careerYears": 5, "employmentTypes": ["fulltime"]}

    모르는 값은 400. careerYears 는 0~40 정수 또는 null(경력 조건을 보지 않음).
    """
    families = {k for k, _ in JOB_FAMILIES}
    employments = {k for k, _ in EMPLOYMENT_TYPES}
    jf = request.data.get("jobFamilies") or []
    et = request.data.get("employmentTypes") or []
    years = request.data.get("careerYears")
    if not isinstance(jf, list) or any(x not in families for x in jf):
        return Response({"detail": "희망 직군 값이 올바르지 않습니다."}, status=status.HTTP_400_BAD_REQUEST)
    if not isinstance(et, list) or any(x not in employments for x in et):
        return Response({"detail": "고용 형태 값이 올바르지 않습니다."}, status=status.HTTP_400_BAD_REQUEST)
    if years is not None and (isinstance(years, bool) or not isinstance(years, int) or not 0 <= years <= 40):
        return Response({"detail": "경력은 0~40 사이 정수로 입력해 주세요(신입은 0)."}, status=status.HTTP_400_BAD_REQUEST)
    subscriber.pref_job_families = sorted(set(jf))
    subscriber.pref_employment_types = sorted(set(et))
    subscriber.pref_career_years = years
    subscriber.save(update_fields=["pref_job_families", "pref_employment_types", "pref_career_years"])
    return Response({"prefs": {"jobFamilies": subscriber.pref_job_families, "careerYears": years,
                               "employmentTypes": subscriber.pref_employment_types}})


NEW_COMPANY_DAYS = 14   # 첫 공고를 수집한 지 이만큼 안 지난 회사에 '새로 추가' 표시를 붙인다


def _company_selection_payload(subscriber):
    """회사 목록(코드에 살아 있는 것 전부)과 내 선택. 일시 중지된 회사도 상태를 붙여 보여 준다."""
    selected = set(subscriber.company_subscriptions.filter(selected=True).values_list("company_id", flat=True))
    new_since = timezone.now() - timezone.timedelta(days=NEW_COMPANY_DAYS)
    companies = Company.objects.filter(is_active=True).annotate(
        open_count=Count("postings", filter=Q(postings__is_open=True)),
        first_posting_at=Min("postings__first_seen_at"),
    ).order_by("name")
    return {
        "mode": subscriber.company_mode,
        "items": [{
            "code": c.code,
            "name": c.name,
            "careerUrl": c.career_url,
            "openCount": c.open_count,
            "paused": c.paused,
            "isNew": bool(c.first_posting_at and c.first_posting_at >= new_since),
            "selected": c.pk in selected,
        } for c in companies],
    }


@api_view(["GET", "PUT"])
@authentication_classes([])
@require_web_login
def web_companies(request, subscriber):
    """수집 중인 회사 목록 조회(GET)와 알림 받을 회사 저장(PUT).

    본문: {"mode": "all"} 또는 {"mode": "selected", "codes": ["naver", "lg"]}
    목록 자체(추가·일시 중지)는 관리자만 바꾼다 — sites.py 와 /admin/.
    """
    if request.method == "PUT":
        codes = request.data.get("codes") or []
        if not isinstance(codes, list) or any(not isinstance(c, str) for c in codes):
            return Response({"detail": "회사 목록 값이 올바르지 않습니다."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            services.set_company_selection(subscriber, request.data.get("mode"), codes)
        except (ValueError, TypeError) as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return Response(_company_selection_payload(subscriber))


@api_view(["POST", "DELETE"])
@authentication_classes([])
@require_web_login
def web_llm_key(request, subscriber):
    """내 AI API 키(Gemini·Claude·GPT) 등록·교체(POST {"provider": "claude", "apiKey": "..."})·삭제(DELETE).

    키는 이 요청에서 바로 호스트 게이트웨이로 넘기고(llm_client.byok_set) 여기에는 제공자·끝 4자리·모델·확인 시각만 남긴다.
    게이트웨이가 그 키로 모델 목록을 불러 보는 것으로 유효성을 확인한다. 응답·로그에 키를 담지 않는다.
    """
    if request.method == "DELETE":
        try:
            llm_client.byok_delete(subscriber.slack_user_id)
        except llm_client.LlmGatewayError as exc:
            return Response({"detail": f"키를 지우지 못했습니다({exc.error_code or '게이트웨이 오류'}). 잠시 뒤 다시 시도해 주세요."},
                            status=status.HTTP_503_SERVICE_UNAVAILABLE)
        subscriber.byok_provider = ""
        subscriber.gemini_key_last4 = ""
        subscriber.gemini_model = ""
        subscriber.gemini_key_checked_at = None
        subscriber.save(update_fields=["byok_provider", "gemini_key_last4", "gemini_model", "gemini_key_checked_at"])
        empty = _llm_key_payload(subscriber)
        return Response({"llmKey": empty, "geminiKey": empty})

    provider = str(request.data.get("provider") or "gemini").strip().lower()
    if provider not in _BYOK_PROVIDER_LABELS:
        return Response({"detail": "지원하지 않는 AI 제공자입니다. Gemini, Claude, GPT 중 선택해 주세요."},
                        status=status.HTTP_400_BAD_REQUEST)
    api_key = str(request.data.get("apiKey") or "").strip()
    if not api_key:
        return Response({"detail": "API 키를 붙여넣어 주세요."}, status=status.HTTP_400_BAD_REQUEST)
    if not llm_client.is_configured():
        return Response({"detail": "이 서버에서는 키 판정을 쓸 수 없습니다."}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
    try:
        r = llm_client.byok_set(subscriber.slack_user_id, api_key, provider=provider)
    except llm_client.LlmGatewayError as exc:
        label = _BYOK_PROVIDER_LABELS[provider]
        invalid_msg = str(exc) if exc.error_code == "byok_invalid" and any(k in str(exc) for k in ("제공자", "sk-")) else (
            f"{label} API 키가 거절됐습니다. 발급받은 키와 선택한 제공자가 맞는지 확인해 주세요."
        )
        messages = {
            "byok_invalid": invalid_msg,
            "byok_quota": f"이 {label} 키의 사용 한도(또는 크레딧)를 넘었습니다. 콘솔에서 한도를 확인해 주세요.",
            "byok_unavailable": "서버에 키 보관 설정이 없어 지금은 등록할 수 없습니다.",
        }
        code = status.HTTP_400_BAD_REQUEST if exc.error_code == "byok_invalid" else status.HTTP_503_SERVICE_UNAVAILABLE
        return Response({"detail": messages.get(exc.error_code, "키를 확인하지 못했습니다. 잠시 뒤 다시 시도해 주세요.")},
                        status=code)
    subscriber.byok_provider = (r.get("provider") or provider)[:20]
    subscriber.gemini_key_last4 = r["last4"][:4]
    subscriber.gemini_model = r["model"][:80]
    subscriber.gemini_key_checked_at = timezone.now()
    subscriber.save(update_fields=["byok_provider", "gemini_key_last4", "gemini_model", "gemini_key_checked_at"])
    key_info = _llm_key_payload(subscriber)
    return Response({"llmKey": key_info, "geminiKey": key_info})


web_gemini_key = web_llm_key


@api_view(["GET", "POST", "DELETE"])
@authentication_classes([])
@require_web_login
def web_keywords(request, subscriber):
    """내 키워드 조회(GET)·추가(POST)·삭제(DELETE). 본문: {"keywords": ["백엔드", "django"]}"""
    if request.method == "GET":
        return Response({"keywords": subscriber.keyword_list()})

    keywords = request.data.get("keywords") or []
    if isinstance(keywords, str):
        keywords = [keywords]
    if not keywords:
        return Response({"detail": "keywords 가 비어 있습니다."}, status=status.HTTP_400_BAD_REQUEST)

    if request.method == "POST":
        added, existing = services.add_keywords(subscriber, keywords)
        return Response({"added": added, "already": existing, "keywords": subscriber.keyword_list()})

    removed = services.remove_keywords(subscriber, keywords)
    return Response({"removed": removed, "keywords": subscriber.keyword_list()})


@api_view(["POST"])
@authentication_classes([])
@require_web_login
def web_notify_toggle(request, subscriber):
    """DM 알림 on/off. 본문: {"enabled": true}"""
    enabled = bool(request.data.get("enabled", True))
    subscriber.notify_enabled = enabled
    subscriber.save(update_fields=["notify_enabled"])
    return Response({"notifyEnabled": subscriber.notify_enabled})


@api_view(["POST"])
@authentication_classes([])
@require_web_login
def web_llm_filter(request, subscriber):
    """2차 LLM 맥락 필터 on/off 및 개인별 희망·제외 조건 저장. 본문: {"enabled": true, "filterPrompt": "..."}"""
    updated = []
    if "enabled" in request.data:
        subscriber.llm_filter_enabled = bool(request.data.get("enabled"))
        updated.append("llm_filter_enabled")
    if "filterPrompt" in request.data:
        prompt = str(request.data.get("filterPrompt") or "").strip()
        if len(prompt) > 1000:
            return Response({"detail": "희망·제외 조건은 1000자 이내로 입력해 주세요."}, status=status.HTTP_400_BAD_REQUEST)
        subscriber.filter_prompt = prompt
        updated.append("filter_prompt")
    if updated:
        subscriber.save(update_fields=updated)
    return Response({
        "llmFilterEnabled": subscriber.llm_filter_enabled,
        "filterPrompt": subscriber.filter_prompt,
    })


@api_view(["GET"])
@authentication_classes([])
@require_web_login
def web_decisions(request, subscriber):
    """내 최근 공고 판정·발송 이력(발송/대기/실패/제외 사유 확인용). ?decision=filtered | sent | queued | failed"""
    qs = (Notification.objects
          .filter(subscriber=subscriber)
          .select_related("posting__company")
          .order_by("-sent_at"))
    decision = request.query_params.get("decision")
    if decision in ("sent", "filtered", "queued", "failed"):
        qs = qs.filter(decision=decision)
    rows = qs[:40]
    return Response({
        "items": [{
            "id": n.id,
            "decision": n.decision,
            "decisionLabel": n.get_decision_display(),
            "reason": n.reason,
            "sentAt": n.sent_at.isoformat(),
            "postingId": n.posting_id,
            "title": n.posting.title,
            "url": n.posting.url,
            "company": n.posting.company.name,
            "meta": n.posting.meta,
            "metaLabel": n.posting.meta_label,
            "llmSummary": n.posting.llm_summary,
            "llmStack": n.posting.llm_stack,
        } for n in rows],
    })


@api_view(["GET"])
@authentication_classes([])
@require_web_login
def web_postings(request, subscriber):
    """공고 피드. 일자별로 묶어서 준다.

    ?mine=1        내 키워드에 맞는 것만 (기본은 전체)
    ?company=코드   특정 기업만
    ?days=14       최근 며칠치 (기본 14, 최대 60)
    """
    try:
        days = max(1, min(int(request.query_params.get("days", 14)), 60))
    except (TypeError, ValueError):
        days = 14
    company_code = request.query_params.get("company") or None
    keywords = subscriber.keyword_list() if request.query_params.get("mine") == "1" else None
    if request.query_params.get("mine") == "1" and not keywords:
        return Response({"days": [], "notice": "등록된 키워드가 없습니다."})

    grouped = services.postings_by_date(company_code=company_code, keywords=keywords, days=days)
    return Response({
        "days": [
            {"date": day, "items": JobPostingSerializer(items, many=True).data}
            for day, items in grouped.items()
        ],
    })


@api_view(["GET", "POST"])
@authentication_classes([])
@require_web_login
def web_crawl_requests(request, subscriber):
    """크롤링 추가 요청 게시판.

    GET  은 내 요청 목록(관리자는 전체).
    POST 는 새 요청. 본문: {"companyName": "...", "url": "https://...", "note": "..."}
    상태 변경(승인/반려 등)은 여기서 하지 않는다 — Django 관리자 화면(/admin/)에서
    jerry 만 처리한다. 처리 결과는 이 목록의 status 로 다시 보인다.
    """
    if request.method == "GET":
        mine_only = not webauth.current_is_admin(request)
        rows = services.list_crawl_requests(subscriber if mine_only else None)
        return Response({"items": [_crawl_request_row(r) for r in rows]})

    company_name = request.data.get("companyName", "")
    url = request.data.get("url", "")
    note = request.data.get("note", "")
    try:
        req = services.create_crawl_request(subscriber, company_name, url, note)
    except ValueError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return Response(_crawl_request_row(req), status=status.HTTP_201_CREATED)
