"""관리자 화면(templates/admin/*) 전용 템플릿 태그.

- crawler_models: 위쪽 탭과 첫 화면 카드에 쓸 크롤러 모델 목록을 정해진 순서로 준다.
  Django 기본 순서는 이름 가나다순(공고, 구독자, 기업 …)이라 자주 쓰는 기업이 세 번째로 밀린다.
- crawler_cards: 첫 화면(한눈에) 카드. 모델마다 지금 숫자 한 줄과 할 수 있는 일 한 줄.
"""

import datetime as dt

from django import template
from django.utils import timezone

from ..models import Company, CrawlRequest, JobPosting, Keyword, Notification, Subscriber

register = template.Library()

APP_LABEL = 'Crawling_App'
# 탭·카드 순서. 여기 없는 모델이 새로 생기면 맨 뒤에 붙는다(빠뜨려도 화면에서 사라지지는 않게).
ORDER = ['Company', 'JobPosting', 'Subscriber', 'Keyword', 'Notification', 'OutboxMessage', 'CrawlRequest']


@register.simple_tag
def crawler_models(app_list):
    """app_list(또는 available_apps)에서 크롤러 앱 모델만 ORDER 순서로."""
    models = [m for app in app_list or [] if app.get('app_label') == APP_LABEL for m in app.get('models', [])]
    rank = {name: i for i, name in enumerate(ORDER)}
    return sorted(models, key=lambda m: rank.get(m.get('object_name'), len(ORDER)))


def _lines():
    """모델별 (숫자 한 줄, 설명 한 줄, 눈에 띄게 할지)."""
    week_ago = timezone.now() - dt.timedelta(days=7)
    live = Company.objects.filter(is_active=True)
    failing = live.filter(paused=False, last_crawl_ok=False).count()
    paused = live.filter(paused=True).count()
    company = f'{live.count()}곳'
    if failing:
        company += f' · 크롤링 실패 {failing}'
    if paused:
        company += f' · 일시 중지 {paused}'
    pending = CrawlRequest.objects.filter(status__in=['pending', 'in_progress']).count()
    return {
        'Company': (company, '일시 중지 · 지금 크롤링 · 오류 확인', failing > 0),
        'JobPosting': (f'진행 중 {JobPosting.objects.filter(is_open=True).count()}건 · '
                       f'최근 7일 새 공고 {JobPosting.objects.filter(first_seen_at__gte=week_ago).count()}건',
                       '공고 검색 · 마감 처리', False),
        'Subscriber': (f'{Subscriber.objects.count()}명 · 알림 받는 사람 '
                       f'{Subscriber.objects.filter(notify_enabled=True).count()}명',
                       '구독자별 키워드 · 알림 켜고 끄기', False),
        'Keyword': (f'{Keyword.objects.count()}개', '키워드 추가 · 삭제', False),
        'Notification': (f'최근 7일 {Notification.objects.filter(sent_at__gte=week_ago).count()}건',
                         '누구에게 어떤 공고를 보냈는지', False),
        'CrawlRequest': (f'처리할 요청 {pending}건', '"이 회사도 크롤링해줘" 요청 처리', pending > 0),
    }


@register.simple_tag
def crawler_cards(app_list):
    """첫 화면 카드 목록. 권한이 있는 모델만(app_list 가 이미 걸러 준다)."""
    lines = _lines()
    cards = []
    for m in crawler_models(app_list):
        num, desc, alert = lines.get(m.get('object_name'), ('', '', False))
        cards.append({'name': m['name'], 'url': m.get('admin_url') or '', 'num': num, 'desc': desc, 'alert': alert})
    return cards
