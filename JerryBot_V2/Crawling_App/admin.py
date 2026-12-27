"""관리자 화면. 기업 목록·상태, 구독자 키워드, 공고, 알림 이력을 다룬다.

기업 자체(URL, 셀렉터)는 sites.py 코드가 정본이라 여기서 추가/수정하지 않는다.
여기서는 "일시 중지"와 "지금 크롤링" 같은 운영 동작만 한다.
"""

import os
import subprocess
import sys
import threading

from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin.helpers import ActionForm
from django.db.models import Count, Q
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join

from .models import Company, CrawlRequest, JobPosting, Keyword, Notification, OutboxMessage, Subscriber
from .sites import get_spec

admin.site.site_header = '크롤러 관리'
admin.site.site_title = '크롤러 관리'
admin.site.index_title = '한눈에'
# 왼쪽 앱 목록(사이드바) 대신 다른 화면처럼 위쪽 알약 탭으로 이동한다(templates/admin/base_site.html).
admin.site.enable_nav_sidebar = False


def _pill(label, tone='muted'):
    """포털·자금관리·볼트와 같은 알약 배지(ok / warn / bad / run / muted)."""
    return format_html('<span class="jerry-pill {}">{}</span>', tone, label)


def _fmt_dt(value):
    """긴 한글 날짜('2026년 11월 30일 6:00 오후') 대신 '11.30 18:00' 형식으로 짧게 표시한다."""
    if not value:
        return format_html('<span class="jerry-muted">-</span>')
    local = timezone.localtime(value)
    now_year = timezone.localtime(timezone.now()).year
    fmt = '%m.%d %H:%M' if local.year == now_year else '%y.%m.%d %H:%M'
    return format_html('<span class="jerry-dt">{}</span>', local.strftime(fmt))


class JerryActionForm(ActionForm):
    """기본 '---------' 대신 무엇을 고르는 칸인지 바로 보이게 바꾼다."""

    def __init__(self, *args, **kwargs):
        """작업 선택 목록의 빈 칸 문구를 '---------' 대신 '작업 선택…' 으로 바꾼다."""
        super().__init__(*args, **kwargs)
        choices = list(self.fields['action'].choices)
        if choices and choices[0][0] == '':
            choices[0] = ('', '작업 선택…')
            self.fields['action'].choices = choices


class JerryModelAdmin(admin.ModelAdmin):
    """목록 화면 제목을 Django 기본 "변경할 ○○ 선택" 대신 모델 이름(예: "기업")으로.

    위쪽 탭과 같은 이름이라 지금 어느 화면인지 바로 보인다. 다른 동작은 ModelAdmin 그대로다.
    """

    action_form = JerryActionForm

    def changelist_view(self, request, extra_context=None):
        """목록 화면 큰 제목을 Django 기본('변경할 … 선택') 대신 모델 이름(복수형)으로."""
        extra_context = {'title': self.model._meta.verbose_name_plural, **(extra_context or {})}
        return super().changelist_view(request, extra_context)

    def get_actions(self, request):
        """기본 '선택된 … 삭제' 작업의 문구만 짧게 바꾼다(동작은 그대로)."""
        actions = super().get_actions(request)
        if 'delete_selected' in actions:
            func, name, _ = actions['delete_selected']
            actions['delete_selected'] = (func, name, '선택 항목 삭제')
        return actions


def spawn_crawl(codes, notify=True):
    """크롤링을 백그라운드 프로세스로 띄운다. 웹 요청 안에서 셀레니움을 돌리면 수 분 걸려 타임아웃이 난다.

    출력은 컨테이너 stdout(/proc/1/fd/1)으로 보내 `docker logs crawler-api` 에서 보이게 한다.
    결과는 Company.last_crawled_at / last_crawl_ok 로 확인한다.
    """
    manage = os.path.join(settings.BASE_DIR, 'manage.py')
    cmd = [sys.executable, manage, 'crawl_jobs']
    for code in codes:
        cmd += ['-c', code]
    if notify:
        cmd.append('--notify')
    try:
        out = open('/proc/1/fd/1', 'ab')
    except OSError:
        out = subprocess.DEVNULL
    proc = subprocess.Popen(cmd, cwd=settings.BASE_DIR, stdout=out, stderr=subprocess.STDOUT,
                            start_new_session=True)
    # 끝난 자식 프로세스를 거둬 줄 사람이 필요하다. 안 거두면 웹 서버가 살아 있는 동안
    # <defunct>(좀비)로 계속 남는다. 기다리는 일만 하는 스레드를 하나 붙인다.
    threading.Thread(target=proc.wait, daemon=True).start()
    return proc


@admin.register(Company)
class CompanyAdmin(JerryModelAdmin):
    """기업 목록과 크롤링 상태. 추가/수정은 막고 운영 동작(중지·즉시 크롤링)만 연다.

    기업 정의(URL·셀렉터)의 정본은 sites.py 코드다. 여기서 고치면 다음 sync_companies 때
    코드 값으로 덮어써져 혼란만 생기므로 읽기 전용으로 뒀다.
    """

    list_display = ['company_info', 'state_badge', 'open_count_col', 'crawled_info', 'site_link']
    list_display_links = None
    list_filter = ['paused', 'is_active', 'last_crawl_ok']
    search_fields = ['name', 'code']
    ordering = ['name']
    fields = ['name', 'code', 'career_url', 'paused', 'code_status',
              'last_crawled_at', 'last_crawl_ok', 'last_crawl_error']
    readonly_fields = ['name', 'code', 'career_url', 'code_status',
                       'last_crawled_at', 'last_crawl_ok', 'last_crawl_error']
    actions = ['crawl_now', 'crawl_now_silent', 'pause', 'resume']

    def has_add_permission(self, request):
        """기업 추가 버튼을 없앤다 — 기업을 늘리는 방법은 sites.py 에 SiteSpec 을 넣는 것이다."""
        return False

    def get_actions(self, request):
        """기업은 sites.py 코드가 정본이라 목록에서 실수로 지우지 않게 삭제 액션을 뺀다."""
        actions = super().get_actions(request)
        actions.pop('delete_selected', None)
        return actions

    def get_queryset(self, request):
        """목록에 '진행 중 공고 수'를 같이 세어 온다. 행마다 세면 기업 수만큼 쿼리가 나간다."""
        return super().get_queryset(request).annotate(
            open_count=Count('postings', filter=Q(postings__is_open=True)))

    @admin.display(description='기업', ordering='name')
    def company_info(self, obj):
        """기업명(상세 링크)과 식별자 코드를 한 칸에 묶어 가로 폭을 아낀다."""
        url = reverse('admin:Crawling_App_company_change', args=[obj.pk])
        return format_html(
            '<a class="jerry-row-title" href="{}">{}</a> <span class="jerry-code">{}</span>',
            url, obj.name, obj.code,
        )

    @admin.display(description='상태')
    def state_badge(self, obj):
        """Company.state 네 가지 상태를 다른 화면과 같은 알약 배지로 표시한다."""
        tones = {
            'ok': ('정상', 'ok'),
            'paused': ('일시 중지', 'warn'),
            'failing': ('크롤링 실패', 'bad'),
            'retired': ('코드 제외', 'muted'),
        }
        label, tone = tones.get(obj.state, ('확인 필요', 'muted'))
        return _pill(label, tone)

    @admin.display(description='원본')
    def site_link(self, obj):
        """채용 페이지를 새 탭으로 여는 링크. 셀렉터가 깨졌을 때 원본을 바로 보려고 둔다."""
        return format_html('<a class="jerry-ext" href="{}" target="_blank" rel="noopener">채용 페이지 ↗</a>', obj.career_url)

    @admin.display(description='코드 상태')
    def code_status(self, obj):
        """이 기업이 코드(sites.py)에 살아 있는지 보여준다.

        DB 의 is_active 만 봐서는 '코드에서 뺐다'와 '사이트가 막혔다'를 구분할 수 없어서,
        SiteSpec 을 직접 찾아 사유까지 같이 보여준다.
        """
        spec = get_spec(obj.code)
        if spec is None:
            return '코드에 정의 없음 (배치 제외)'
        if not spec.enabled:
            return f'코드에서 중단: {spec.disabled_reason}'
        return '정상'

    @admin.display(description='진행 공고', ordering='open_count')
    def open_count_col(self, obj):
        """get_queryset 에서 annotate 한 값. 정렬도 그 컬럼으로 된다."""
        cls = 'jerry-num' if obj.open_count else 'jerry-num jerry-muted'
        return format_html('<span class="{}">{}건</span>', cls, obj.open_count)

    @admin.display(description='마지막 크롤링', ordering='last_crawled_at')
    def crawled_info(self, obj):
        """마지막 크롤링 시각과 실패 사유(있을 때만)를 함께 보여준다."""
        dt_html = _fmt_dt(obj.last_crawled_at)
        if not obj.last_crawl_ok and obj.last_crawl_error:
            return format_html('{}<div class="jerry-err">{}</div>', dt_html, obj.last_crawl_error[:80])
        return dt_html

    @admin.action(description='지금 크롤링 (신규 공고 알림 포함)')
    def crawl_now(self, request, queryset):
        """고른 기업을 지금 크롤링하고, 새 공고가 있으면 구독자에게 알림까지 보낸다.

        응답을 기다리지 않고 백그라운드로 띄운다(spawn_crawl). 결과는 목록의
        '마지막 크롤링' 시각으로 확인한다.
        """
        codes = list(queryset.values_list('code', flat=True))
        spawn_crawl(codes, notify=True)
        self.message_user(request, f'{len(codes)}개 기업 크롤링을 백그라운드로 시작했습니다. '
                                   '1~3분 뒤 새로고침해서 "마지막 크롤링" 시각을 확인하세요.', messages.INFO)

    @admin.action(description='지금 크롤링 (알림 없이 수집만)')
    def crawl_now_silent(self, request, queryset):
        """수집만 하고 알림은 안 보낸다.

        셀렉터를 고친 뒤 제대로 긁히는지 확인할 때처럼, 구독자를 귀찮게 하면 안 되는 상황용.
        """
        codes = list(queryset.values_list('code', flat=True))
        spawn_crawl(codes, notify=False)
        self.message_user(request, f'{len(codes)}개 기업 수집을 백그라운드로 시작했습니다.', messages.INFO)

    @admin.action(description='일시 중지 (배치에서 제외)')
    def pause(self, request, queryset):
        """배치 크롤링에서 뺀다. 이미 수집한 공고는 그대로 둔다."""
        n = queryset.update(paused=True)
        self.message_user(request, f'{n}개 기업을 일시 중지했습니다.')

    @admin.action(description='다시 시작')
    def resume(self, request, queryset):
        """일시 중지를 푼다."""
        n = queryset.update(paused=False)
        self.message_user(request, f'{n}개 기업을 다시 시작했습니다.')


@admin.register(JobPosting)
class JobPostingAdmin(JerryModelAdmin):
    """수집된 공고 열람용. 공고는 크롤링 결과라 손으로 만들지 않는다.

    유일한 예외가 '마감 처리' 액션 — 사이트에서는 내려갔는데 크롤러가 아직 못 잡은 공고를
    사람이 직접 닫을 때 쓴다.
    """

    list_display = ['posting_info', 'company', 'status_badge', 'seen_info', 'detail_link']
    list_display_links = None
    list_filter = ['is_open', 'analysis_state', 'job_family', 'employment_type', 'company']   # 분석 값으로도 거른다
    search_fields = ['title', 'meta', 'llm_summary', 'llm_stack']
    date_hierarchy = 'first_seen_at'
    ordering = ['-first_seen_at']
    readonly_fields = ['company', 'title', 'url', 'meta', 'meta_label',
                       'llm_summary', 'llm_stack', 'job_family', 'career_min', 'career_max', 'employment_type',
                       'analysis_state', 'analyzed_at', 'jd_text', 'fingerprint',
                       'first_seen_at', 'last_seen_at', 'closed_at']
    actions = ['mark_closed']

    def has_add_permission(self, request):
        """공고는 크롤링 결과라 사람이 만들 일이 없다."""
        return False

    def get_actions(self, request):
        """공고는 지우지 않고 마감 처리하는 것이 원칙이므로 일괄 삭제 액션을 숨긴다."""
        actions = super().get_actions(request)
        actions.pop('delete_selected', None)
        return actions

    def get_queryset(self, request):
        """목록에서 행마다 회사를 따로 조회하지 않게(N+1 쿼리) 한 번에 붙여 가져온다."""
        return super().get_queryset(request).select_related('company')

    @admin.display(description='공고', ordering='title')
    def posting_info(self, obj):
        """제목 자체를 원문 링크로 두고, 부가정보·LLM 요약이 있을 때만 아래 작은 줄로 붙인다."""
        title_html = format_html(
            '<a class="jerry-row-title" href="{}" target="_blank" rel="noopener">{} ↗</a>',
            obj.url, obj.title,
        )
        sublines = []
        if obj.meta:
            sublines.append(f'{obj.meta_label} · {obj.meta}' if obj.meta_label else obj.meta)
        if obj.llm_summary:
            summary_line = f'{obj.llm_summary} ({obj.llm_stack})' if obj.llm_stack else obj.llm_summary
            sublines.append(summary_line)
        if sublines:
            return format_html('{}<div class="jerry-subline">{}</div>', title_html, ' — '.join(sublines))
        return title_html

    @admin.display(description='상태', ordering='is_open')
    def status_badge(self, obj):
        return _pill('진행 중', 'ok') if obj.is_open else _pill('마감', 'muted')

    @admin.display(description='수집 시각', ordering='first_seen_at')
    def seen_info(self, obj):
        seen = _fmt_dt(obj.first_seen_at)
        if not obj.is_open and obj.closed_at:
            return format_html('{} <span class="jerry-muted">→</span> {}', seen, _fmt_dt(obj.closed_at))
        return seen

    @admin.display(description='상세')
    def detail_link(self, obj):
        url = reverse('admin:Crawling_App_jobposting_change', args=[obj.pk])
        return format_html('<a class="jerry-ext" href="{}">정보</a>', url)

    @admin.action(description='마감 처리')
    def mark_closed(self, request, queryset):
        """사람이 직접 마감 처리한다. 크롤러가 놓친 공고를 손으로 닫을 때 쓴다."""
        n = queryset.filter(is_open=True).update(is_open=False, closed_at=timezone.now())
        self.message_user(request, f'{n}건을 마감 처리했습니다.')


class KeywordInline(admin.TabularInline):
    """구독자 화면 안에서 키워드를 바로 편집하게 붙이는 인라인.

    키워드는 항상 '누구의 것'인지와 같이 봐야 의미가 있어서 별도 화면보다 여기가 편하다.
    """

    model = Keyword
    extra = 1
    fields = ['text', 'created_at']
    readonly_fields = ['created_at']


@admin.register(Subscriber)
class SubscriberAdmin(JerryModelAdmin):
    """구독자와 그 사람의 키워드. 알림 on/off 를 액션이나 상세 화면에서 바꿀 수 있다."""

    list_display = ['subscriber_info', 'notify_badge', 'llm_badge', 'keyword_chips', 'created_col']
    list_display_links = None
    list_filter = ['notify_enabled', 'llm_filter_enabled']
    search_fields = ['slack_user_id', 'display_name', 'filter_prompt']
    # BYOK 키 상태·가입 시각은 화면(마이페이지)·시스템이 정한다. 관리자는 보기만 한다(키 자체는 여기 없다).
    readonly_fields = ['company_mode', 'selected_companies', 'notify_from', 'byok_provider', 'gemini_key_last4', 'gemini_model', 'gemini_key_checked_at', 'created_at']
    inlines = [KeywordInline]
    actions = ['enable_notify', 'disable_notify']

    def get_queryset(self, request):
        """행마다 키워드를 따로 조회하지 않게 한 번에 미리 가져온다(prefetch)."""
        return super().get_queryset(request).prefetch_related('keywords')

    @admin.display(description='구독자', ordering='display_name')
    def subscriber_info(self, obj):
        url = reverse('admin:Crawling_App_subscriber_change', args=[obj.pk])
        if obj.display_name:
            return format_html(
                '<a class="jerry-row-title" href="{}">{}</a> <span class="jerry-code">{}</span>',
                url, obj.display_name, obj.slack_user_id,
            )
        return format_html('<a class="jerry-row-title" href="{}">{}</a>', url, obj.slack_user_id)

    @admin.display(description='DM 알림', ordering='notify_enabled')
    def notify_badge(self, obj):
        return _pill('켜짐', 'ok') if obj.notify_enabled else _pill('꺼짐', 'muted')

    @admin.display(description='고른 회사')
    def selected_companies(self, obj):
        """이 사람이 고른 회사 이름. 선택은 본인이 공고 화면에서 하므로 여기서는 보기만 한다."""
        names = obj.company_subscriptions.filter(selected=True).values_list('company__name', flat=True)
        return ', '.join(names) or '-'

    @admin.display(description='LLM 필터', ordering='llm_filter_enabled')
    def llm_badge(self, obj):
        return _pill('켜짐', 'ok') if obj.llm_filter_enabled else _pill('꺼짐', 'muted')

    @admin.display(description='등록 키워드')
    def keyword_chips(self, obj):
        """목록에서 키워드를 채용공고 화면과 같은 알약 태그로 보여준다."""
        words = [kw.text for kw in obj.keywords.all()]
        if not words:
            return format_html('<span class="jerry-muted">없음</span>')
        chips = format_html_join('', '<span class="jerry-chip">{}</span>', ((w,) for w in words))
        return format_html('<div class="jerry-chips">{}</div>', chips)

    @admin.display(description='등록 시각', ordering='created_at')
    def created_col(self, obj):
        return _fmt_dt(obj.created_at)

    @admin.action(description='DM 알림 켜기')
    def enable_notify(self, request, queryset):
        """선택한 구독자들의 슬랙 DM 알림 발송을 다시 켠다(기존 키워드·조건 유지)."""
        n = queryset.update(notify_enabled=True)
        self.message_user(request, f'{n}명의 DM 알림을 켰습니다.')

    @admin.action(description='DM 알림 끄기')
    def disable_notify(self, request, queryset):
        """선택한 구독자들의 슬랙 DM 발송만 멈춘다(등록된 키워드·조건은 지우지 않는다)."""
        n = queryset.update(notify_enabled=False)
        self.message_user(request, f'{n}명의 DM 알림을 껐습니다.')


@admin.register(Keyword)
class KeywordAdmin(JerryModelAdmin):
    """키워드 전체 목록. '이 단어를 누가 등록했나'를 반대 방향으로 찾을 때 쓴다."""

    list_display = ['keyword_chip', 'subscriber', 'created_col']
    list_display_links = None
    list_filter = ['subscriber']
    search_fields = ['text']
    ordering = ['subscriber', 'text']

    def get_queryset(self, request):
        """행마다 구독자를 따로 조회하지 않게 붙여 가져온다."""
        return super().get_queryset(request).select_related('subscriber')

    @admin.display(description='키워드', ordering='text')
    def keyword_chip(self, obj):
        url = reverse('admin:Crawling_App_keyword_change', args=[obj.pk])
        return format_html('<a class="jerry-row-title" href="{}"><span class="jerry-chip">{}</span></a>', url, obj.text)

    @admin.display(description='추가 시각', ordering='created_at')
    def created_col(self, obj):
        return _fmt_dt(obj.created_at)


@admin.register(Notification)
class NotificationAdmin(JerryModelAdmin):
    """발송·LLM 제외 이력(읽기 전용). '이 공고를 왜 보냈거나 걸렀나'를 확인하는 감사 기록이다.

    여기 행이 있으면 다시 보내거나 재판정하지 않으므로, 지우면 다음 배치 때 다시 대상이 된다.
    """

    list_display = ['posting_info', 'decision_badge', 'subscriber', 'sent_col']
    list_display_links = None
    list_filter = ['decision', 'subscriber']
    date_hierarchy = 'sent_at'
    ordering = ['-sent_at']
    readonly_fields = ['subscriber', 'posting', 'decision', 'reason', 'sent_at']
    actions = None

    def has_add_permission(self, request):
        """발송 기록은 배치가 남기는 것이라 손으로 만들지 않는다."""
        return False

    def get_queryset(self, request):
        """행마다 구독자·공고·회사를 따로 조회하지 않게 붙여 가져온다."""
        return super().get_queryset(request).select_related('subscriber', 'posting__company')

    @admin.display(description='공고', ordering='posting__title')
    def posting_info(self, obj):
        detail = reverse('admin:Crawling_App_notification_change', args=[obj.pk])
        head = format_html(
            '<a class="jerry-row-title" href="{}" target="_blank" rel="noopener">{} ↗</a> '
            '<span class="jerry-code">{}</span> · <a class="jerry-ext" href="{}">기록</a>',
            obj.posting.url, obj.posting.title, obj.posting.company.name, detail,
        )
        if obj.reason:
            return format_html('{}<div class="jerry-subline">{}</div>', head, obj.reason)
        return head

    @admin.display(description='판정', ordering='decision')
    def decision_badge(self, obj):
        tones = {
            'sent': ('발송', 'ok'),
            'queued': ('발송 대기', 'run'),
            'filtered': ('LLM 제외', 'warn'),
            'failed': ('발송 실패', 'bad'),
        }
        label, tone = tones.get(obj.decision, (obj.get_decision_display(), 'muted'))
        return _pill(label, tone)

    @admin.display(description='처리 시각', ordering='sent_at')
    def sent_col(self, obj):
        return _fmt_dt(obj.sent_at)


def _notify_requester(crawl_request, message):
    """요청 처리 결과를 요청자에게 DM 한다. 실패해도 관리자 작업은 막지 않는다."""
    try:
        from . import notifications
        client = notifications._client()
        channel = crawl_request.requester.slack_channel_id or crawl_request.requester.slack_user_id
        client.chat_postMessage(channel=channel, text=message, unfurl_links=False)
    except Exception:
        pass


@admin.register(CrawlRequest)
class CrawlRequestAdmin(JerryModelAdmin):
    """크롤링 추가 요청 게시판. 사람은 /api/jobs/requests/ 로 올리고, 처리는 여기서 한다."""

    list_display = ['request_info', 'status_badge', 'requester', 'created_col', 'url_link']
    list_display_links = None
    list_filter = ['status']
    search_fields = ['company_name', 'url', 'requester__slack_user_id', 'requester__display_name']
    date_hierarchy = 'created_at'
    ordering = ['-created_at']
    readonly_fields = ['requester', 'company_name', 'url', 'note', 'created_at', 'updated_at']
    fields = ['requester', 'company_name', 'url', 'note', 'status', 'admin_note', 'created_at', 'updated_at']
    actions = ['mark_in_progress', 'mark_done', 'mark_rejected']

    def has_add_permission(self, request):
        """요청은 사용자가 웹 화면(/api/jobs/requests/)에서 만든다. 관리자는 처리만 한다."""
        return False

    def get_queryset(self, request):
        """행마다 요청자를 따로 조회하지 않게 붙여 가져온다."""
        return super().get_queryset(request).select_related('requester')

    @admin.display(description='요청 기업', ordering='company_name')
    def request_info(self, obj):
        url = reverse('admin:Crawling_App_crawlrequest_change', args=[obj.pk])
        title = format_html('<a class="jerry-row-title" href="{}">{}</a>', url, obj.company_name)
        if obj.note:
            return format_html('{}<div class="jerry-subline">{}</div>', title, obj.note[:80])
        return title

    @admin.display(description='상태', ordering='status')
    def status_badge(self, obj):
        """JobsApp 의 StatusBadge 와 같은 색으로 진행 상태를 표시한다."""
        tones = {
            'pending': ('대기', 'muted'),
            'in_progress': ('진행 중', 'run'),
            'done': ('완료', 'ok'),
            'rejected': ('반려', 'bad'),
        }
        label, tone = tones.get(obj.status, (obj.get_status_display(), 'muted'))
        return _pill(label, tone)

    @admin.display(description='요청 시각', ordering='created_at')
    def created_col(self, obj):
        return _fmt_dt(obj.created_at)

    @admin.display(description='원본')
    def url_link(self, obj):
        """요청자가 낸 채용 페이지를 새 탭으로. 이걸 보고 sites.py 에 SiteSpec 을 만든다."""
        # 검사가 들어가기 전에 저장된 요청도 있을 수 있다. http(s) 가 아니면 링크로 만들지 않는다.
        if not str(obj.url).lower().startswith(('http://', 'https://')):
            return format_html('<span class="jerry-muted" title="http(s) 주소가 아님">{}</span>', obj.url)
        return format_html('<a class="jerry-ext" href="{}" target="_blank" rel="noopener">채용 페이지 ↗</a>', obj.url)

    @admin.action(description='진행 중으로 변경')
    def mark_in_progress(self, request, queryset):
        """'보고는 있다'는 신호. 요청자 화면의 상태 배지가 바뀐다(DM 은 안 보낸다)."""
        n = queryset.update(status='in_progress')
        self.message_user(request, f'{n}건을 진행 중으로 바꿨습니다.')

    @admin.action(description='완료 처리 (+요청자에게 DM)')
    def mark_done(self, request, queryset):
        """완료 처리 + 요청자에게 DM. sites.py 에 실제로 추가하고 크롤링이 도는 것을 확인한 뒤 누른다.

        DM 이 실패해도 상태 변경은 그대로 진행된다(_notify_requester 가 예외를 삼킨다).
        """
        for req in queryset:
            _notify_requester(req, f'요청하신 "{req.company_name}" 크롤링 추가가 완료됐어요. '
                                    f'!키워드추가 로 키워드를 등록해 두면 새 공고가 올라올 때 알려드려요.')
        n = queryset.update(status='done')
        self.message_user(request, f'{n}건을 완료 처리했습니다.')

    @admin.action(description='반려 처리 (+요청자에게 DM)')
    def mark_rejected(self, request, queryset):
        """반려 처리 + 요청자에게 DM. 사유는 admin_note 에 적어 두면 요청자 화면에 같이 보인다."""
        for req in queryset:
            _notify_requester(req, f'요청하신 "{req.company_name}" 크롤링 추가가 반려됐어요. '
                                    f'사유는 관리자에게 문의해 주세요.')
        n = queryset.update(status='rejected')
        self.message_user(request, f'{n}건을 반려 처리했습니다.')


@admin.register(OutboxMessage)
class OutboxMessageAdmin(JerryModelAdmin):
    """발송 대기열. 알림이 안 왔을 때 여기서 상태·마지막 오류를 보고, 실패한 것을 다시 보낼 수 있다."""

    list_display = ['outbox_info', 'status_badge', 'attempts', 'next_attempt_col', 'last_error']
    list_display_links = None
    list_filter = ['status']
    search_fields = ['subscriber__slack_user_id', 'subscriber__display_name', 'last_error']
    ordering = ['-id']
    readonly_fields = ['subscriber', 'channel', 'text', 'items', 'status', 'attempts', 'next_attempt_at',
                       'last_error', 'created_at', 'sent_at']
    actions = ['retry_now']

    def has_add_permission(self, request):
        """메시지는 알림 파이프라인만 만든다."""
        return False

    def get_queryset(self, request):
        """행마다 받는 사람을 따로 조회하지 않게 붙여 가져온다."""
        return super().get_queryset(request).select_related('subscriber')

    @admin.display(description='받는 사람', ordering='id')
    def outbox_info(self, obj):
        url = reverse('admin:Crawling_App_outboxmessage_change', args=[obj.pk])
        return format_html('<a class="jerry-row-title" href="{}">#{} {}</a> <span class="jerry-code">공고 {}건</span>',
                           url, obj.pk, obj.subscriber, len(obj.items))

    @admin.display(description='상태', ordering='status')
    def status_badge(self, obj):
        return _pill(obj.get_status_display(), {'sent': 'ok', 'failed': 'warn'}.get(obj.status, 'muted'))

    @admin.display(description='다음 시도', ordering='next_attempt_at')
    def next_attempt_col(self, obj):
        return _fmt_dt(obj.next_attempt_at) if obj.status == 'pending' else '-'

    @admin.action(description='지금 다시 보내기(실패·대기 → 대기, 시도 횟수 초기화)')
    def retry_now(self, request, queryset):
        """실패했거나 기다리는 메시지를 바로 보낼 차례로 되돌린다. 실제 전송은 다음 send_outbox(5분 안)가 한다."""
        rows = list(queryset.exclude(status='sent'))
        for m in rows:
            Notification.objects.filter(subscriber_id=m.subscriber_id, posting_id__in=[pid for pid, _ in m.items],
                                        decision='failed').update(decision='queued')
        n = queryset.exclude(status='sent').update(status='pending', attempts=0, next_attempt_at=timezone.now(), last_error='')
        self.message_user(request, f'{n}건을 다시 보낼 차례로 돌렸습니다. 5분 안에 보냅니다.')
