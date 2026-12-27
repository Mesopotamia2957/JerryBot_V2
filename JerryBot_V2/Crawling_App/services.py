"""크롤링 결과를 DB에 반영하고, 조회·구독을 다루는 서비스 계층.

뷰는 여기 함수만 호출하고 셀레니움은 직접 건드리지 않는다.
"""

import logging

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import transaction
from django.utils import timezone

from .crawler import crawl
from .models import Company, CompanySubscription, CrawlRequest, JobPosting, Keyword, Subscriber
from .sites import SITES, get_spec

logger = logging.getLogger(__name__)


def sync_companies():
    """sites.py 의 정의를 Company 테이블에 반영한다.

    enabled=False 인 기업(사이트 개편·차단 등으로 당분간 못 긁는 곳)은 비활성으로 표시하되
    이미 수집해둔 공고는 지우지 않는다.
    """
    for spec in SITES:
        Company.objects.update_or_create(
            code=spec.code,
            defaults={'name': spec.name, 'career_url': spec.url, 'is_active': spec.enabled},
        )
    # 정의에서 아예 빠진 기업도 크롤링 대상에서 제외하되 과거 공고는 남겨둔다.
    Company.objects.exclude(code__in=[spec.code for spec in SITES]).update(is_active=False)


def _fit(field, value):
    """모델 칸 길이에 맞게 자른다. 외부 사이트 제목이 500자를 넘으면 DB 오류로 그 기업 저장 전체가 날아간다."""
    return (value or '')[:JobPosting._meta.get_field(field).max_length]


# 열려 있던 공고가 이 비율 아래로 줄면 "덜 읽힌 것" 으로 의심한다(페이지 로딩 실패 등).
SUSPICIOUS_DROP = 0.4
SUSPICIOUS_MIN_OPEN = 5
SUSPICIOUS_MARK = '[의심] '


@transaction.atomic
def store_postings(company, rows):
    """크롤링 결과를 저장하고 (신규 공고, 마감 처리된 수, 마감 보류 사유) 를 돌려준다.

    이번에 안 보인 공고는 마감 처리한다. 단 열려 있던 것의 40% 도 안 보이면 사이트가 덜 읽힌 것일 수 있어
    한 번은 마감을 미룬다(보류 사유를 돌려준다). 다음 실행에서도 똑같이 적으면 진짜로 줄어든 것으로 보고 마감한다.
    """
    now = timezone.now()
    new_postings = []
    seen = []
    open_before = JobPosting.objects.filter(company=company, is_open=True).count()

    for row in rows:
        fingerprint = JobPosting.make_fingerprint(row['url'], row['title'], row.get('has_link', True))
        seen.append(fingerprint)
        posting, created = JobPosting.objects.update_or_create(
            company=company,
            fingerprint=fingerprint,
            defaults={
                'title': _fit('title', row['title']),
                'url': _fit('url', row['url']),
                'meta': _fit('meta', row.get('meta', '')),
                'meta_label': _fit('meta_label', row.get('meta_label', '')),
                'is_open': True,
                'last_seen_at': now,
                'closed_at': None,
            },
        )
        if created:
            new_postings.append(posting)

    closed = 0
    held = ''
    if seen:
        found = len(set(seen))
        suspicious = open_before >= SUSPICIOUS_MIN_OPEN and found < open_before * SUSPICIOUS_DROP
        if suspicious and not (company.last_crawl_error or '').startswith(SUSPICIOUS_MARK):
            held = f'{SUSPICIOUS_MARK}열린 공고 {open_before}건 중 {found}건만 보여 마감 처리를 한 번 미룸'
            logger.warning('[%s] %s', company.code, held)
        else:
            closed = (JobPosting.objects
                      .filter(company=company, is_open=True)
                      .exclude(fingerprint__in=seen)
                      .update(is_open=False, closed_at=now))

    return new_postings, closed, held


def crawl_company(code):
    """기업 하나를 크롤링해 DB에 반영한다. 실패해도 예외를 밖으로 던지지 않는다."""
    spec = get_spec(code)
    if spec is None:
        raise ValueError(f'알 수 없는 기업 코드: {code}')

    company, _ = Company.objects.update_or_create(
        code=spec.code,
        defaults={'name': spec.name, 'career_url': spec.url},
    )

    try:
        rows = crawl(spec)
        new_postings, closed, held = store_postings(company, rows)
    except Exception as exc:  # noqa: BLE001 — 어떤 예외든 이 기업 하나의 실패로 끝내고 다음 기업으로 간다
        logger.exception('[%s] 크롤링 실패', spec.code)
        Company.objects.filter(pk=company.pk).update(
            last_crawled_at=timezone.now(), last_crawl_ok=False, last_crawl_error=str(exc)[:2000],
        )
        return {'company': company, 'ok': False, 'error': str(exc), 'total': 0, 'new': [], 'closed': 0}

    # held(마감 보류)는 성공으로 치되 사유를 남긴다. 다음 실행이 이 표시를 보고 "두 번째" 인지 안다.
    Company.objects.filter(pk=company.pk).update(
        last_crawled_at=timezone.now(), last_crawl_ok=True, last_crawl_error=held,
    )
    return {
        'company': company,
        'ok': True,
        'error': '',
        'total': len(rows),
        'new': new_postings,
        'closed': closed,
    }


# ---------------------------------------------------------------------------
# 조회
# ---------------------------------------------------------------------------

def list_postings(company_code=None, keywords=None, only_open=True, limit=None):
    """공고 조회의 공통 진입점. 기업·키워드·마감 여부로 걸러 QuerySet 을 돌려준다.

    평가하지 않은 QuerySet 을 그대로 준다 — 호출한 쪽에서 count() 와 슬라이싱을 따로 하므로,
    여기서 list() 로 만들면 전체를 메모리에 올렸다가 버리는 낭비가 생긴다.
    """
    queryset = JobPosting.objects.select_related('company')
    if only_open:
        queryset = queryset.open()
    if company_code:
        spec = get_spec(company_code)
        queryset = queryset.filter(company__code=spec.code if spec else company_code)
    if keywords:
        queryset = queryset.matching(keywords)
    if limit:
        queryset = queryset[:limit]
    return queryset


# ---------------------------------------------------------------------------
# 구독
# ---------------------------------------------------------------------------

def postings_by_date(company_code=None, keywords=None, only_open=True, days=14):
    """최근 공고를 first_seen_at 날짜별로 묶어 돌려준다.

    '일자별 구분' 화면에 쓴다. days 는 오늘부터 며칠 전까지 볼지다.
    같은 날짜 안에서는 최신순으로 정렬한다.
    """
    from collections import OrderedDict

    cutoff = timezone.now() - timezone.timedelta(days=days)
    queryset = list_postings(company_code=company_code, keywords=keywords, only_open=only_open)
    queryset = queryset.filter(first_seen_at__gte=cutoff).order_by('-first_seen_at')

    grouped: 'OrderedDict[str, list]' = OrderedDict()
    for posting in queryset:
        key = timezone.localtime(posting.first_seen_at).strftime('%Y-%m-%d')
        grouped.setdefault(key, []).append(posting)
    return grouped


def get_or_create_subscriber(slack_user_id, channel_id='', display_name=''):
    """슬랙 사용자 ID 로 구독자를 찾고, 없으면 만든다.

    '처음 쓰는 사람인지'를 호출하는 쪽이 신경 쓰지 않아도 되게 하는 게 목적이다.
    channel_id·display_name 은 값이 있을 때만 갱신한다 — 빈 값으로 기존 정보를 덮지 않기 위해.
    """
    # 새 구독자는 가입 순간부터의 공고만 알린다(notify_from). 안 정하면 첫 알림에 지금 열린 공고가 전부 몰려온다.
    subscriber, created = Subscriber.objects.get_or_create(slack_user_id=slack_user_id,
                                                            defaults={'notify_from': timezone.now()})
    changed = False
    if channel_id and subscriber.slack_channel_id != channel_id:
        subscriber.slack_channel_id = channel_id
        changed = True
    if display_name and subscriber.display_name != display_name:
        subscriber.display_name = display_name
        changed = True
    if changed:
        subscriber.save(update_fields=['slack_channel_id', 'display_name'])
    return subscriber, created


def add_keywords(subscriber, texts):
    """키워드를 추가하고 (실제로 추가된 것, 이미 있던 것) 을 돌려준다."""
    added, existing = [], []
    for raw in texts:
        text = raw.strip().lower()
        if not text:
            continue
        _, created = Keyword.objects.get_or_create(subscriber=subscriber, text=text)
        (added if created else existing).append(text)
    return added, existing


def remove_keywords(subscriber, texts):
    """키워드를 지우고 실제로 지워진 것만 돌려준다.

    입력을 소문자로 맞춰서 비교한다(Keyword.save 가 그렇게 저장하므로).
    없는 키워드를 지우라고 해도 오류가 아니라 빈 리스트로 응답한다.
    """
    wanted = {raw.strip().lower() for raw in texts if raw.strip()}
    if not wanted:
        return []
    removed = list(subscriber.keywords.filter(text__in=wanted).values_list('text', flat=True))
    subscriber.keywords.filter(text__in=wanted).delete()
    return removed


@transaction.atomic
def set_company_selection(subscriber, mode, codes=()):
    """알림 받을 회사 범위를 저장한다. mode='all' 이면 전체, 'selected' 면 codes 의 회사만.

    안 받다가 이번에 받기 시작하는 회사는 notify_from 을 지금으로 정해 이미 열려 있던 공고를 몰아 보내지 않는다.
    'all' 로 바꿔도 전에 고른 목록은 남겨 두어 다시 '고른 회사만' 으로 돌아올 때 쓴다.
    코드에서 빠진 회사(is_active=False)는 화면에 안 보이므로 선택을 건드리지 않는다.
    잘못된 값이면 ValueError.
    """
    if mode not in dict(Subscriber.COMPANY_MODES):
        raise ValueError('알림 회사 범위 값이 올바르지 않습니다.')
    codes = set(codes)
    if mode == 'selected':
        known = set(Company.objects.filter(is_active=True, code__in=codes).values_list('code', flat=True))
        if codes - known:
            raise ValueError('목록에 없는 회사가 있습니다. 화면을 새로고침한 뒤 다시 골라 주세요.')
        if not codes:
            raise ValueError('알림 받을 회사를 한 곳 이상 골라 주세요. 알림을 멈추려면 마이페이지에서 DM 알림을 꺼 주세요.')

    # 두 탭에서 동시에 저장해도 한 번씩 차례로 처리한다.
    current = Subscriber.objects.select_for_update().get(pk=subscriber.pk)
    now = timezone.now()
    rows = {r.company_id: r for r in current.company_subscriptions.all()}
    for company in Company.objects.all():
        row = rows.get(company.pk) or CompanySubscription(subscriber=current, company=company)
        was_receiving = current.company_mode == 'all' or row.selected
        if mode == 'selected' and company.is_active:
            row.selected = company.code in codes
        receiving = mode == 'all' or row.selected
        if receiving and not was_receiving:
            row.notify_from = now
        if row.pk or row.selected or row.notify_from:
            row.save()
    current.company_mode = mode
    current.save(update_fields=['company_mode'])
    subscriber.company_mode = mode


# ---------------------------------------------------------------------------
# 크롤링 추가 요청 게시판
# ---------------------------------------------------------------------------

_HTTP_URL = URLValidator(schemes=['http', 'https'])


def create_crawl_request(subscriber, company_name, url, note=''):
    """새 크롤링 요청을 만든다.

    url 은 http(s) 주소만 받는다. objects.create() 는 모델의 URLField 검사를 돌리지 않으므로
    여기서 직접 검사한다 — 안 하면 'javascript:...' 가 저장되고, 관리자가 목록에서 누르는 순간
    관리자 권한으로 스크립트가 돈다.
    """
    company_name = (company_name or '').strip()
    url = (url or '').strip()
    if not company_name:
        raise ValueError('company_name 이 비어 있습니다')
    if not url:
        raise ValueError('url 이 비어 있습니다')
    if len(url) > CrawlRequest._meta.get_field('url').max_length:
        raise ValueError('url 이 너무 깁니다')
    try:
        _HTTP_URL(url)
    except ValidationError:
        raise ValueError('url 은 http:// 또는 https:// 로 시작하는 주소여야 합니다') from None
    if len(company_name) > CrawlRequest._meta.get_field('company_name').max_length:
        raise ValueError('company_name 이 너무 깁니다')
    return CrawlRequest.objects.create(
        requester=subscriber, company_name=company_name, url=url, note=(note or '').strip(),
    )


def list_crawl_requests(subscriber=None):
    """요청 목록. subscriber 를 주면 그 사람 것만(내 요청 보기), 안 주면 전체(관리자용)."""
    queryset = CrawlRequest.objects.select_related('requester')
    if subscriber is not None:
        queryset = queryset.filter(requester=subscriber)
    return queryset
