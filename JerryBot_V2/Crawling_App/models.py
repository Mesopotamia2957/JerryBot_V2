"""채용공고 크롤러의 도메인 모델 6종.

    Company       크롤링 대상 기업. 정본은 sites.py 코드이고 이 테이블은 그 사본 + 운영 상태다.
    JobPosting    수집한 공고 한 건. 사라지면 지우지 않고 is_open=False 로 닫는다.
    Subscriber    슬랙 사용자 한 명. slack_user_id 가 자금관리(user_mst)와 이어지는 공통 키다.
    Keyword       구독자별 관심 키워드. 소문자로 정규화해 저장한다.
    CompanySubscription  구독자가 고른 알림 회사와 회사별 알림 시작 시각.
    CrawlRequest  "이 회사도 크롤링해줘" 요청 게시판.
    Notification  공고별 처리 이력(발송 대기·발송·LLM 제외·발송 실패). 같은 공고를 두 번 처리하지 않게 한다.
    OutboxMessage 실제로 보낼 슬랙 메시지 대기열(Outbox). 실패 시 지수 백오프로 재시도한다.

공고는 지우지 않는 것이 원칙이다. 마감돼도 닫기만 해서 "언제 올라와서 언제 닫혔는지"가 남는다.
"""

import hashlib

from django.db import models
from django.utils import timezone


class Company(models.Model):
    """크롤링 대상 기업. code 는 API 경로와 슬랙 명령어에 함께 쓰인다."""

    code = models.SlugField(max_length=50, unique=True, verbose_name='코드')   # 'naver' 처럼 URL·슬랙 명령어에 그대로 쓰는 식별자
    name = models.CharField(max_length=100, verbose_name='이름')  # 화면·알림에 보이는 이름 ('네이버')
    career_url = models.URLField(verbose_name='채용 페이지 주소')  # 채용 페이지 주소. 크롤링 시작점
    # 코드(sites.py)에 정의가 살아 있는지. sync_companies 가 맞춰 준다. 사람이 끄는 스위치는 paused 쪽이다.
    is_active = models.BooleanField(default=True, verbose_name='코드에 있음')
    # 관리자 화면에서 끄는 스위치. is_active 는 코드(sites.py)의 상태를 비추고, paused 는 사람이 정한다.
    paused = models.BooleanField(default=False, verbose_name='일시 중지',
                                 help_text='켜면 배치 크롤링에서 제외한다. 기존 공고는 유지된다.')
    # 마지막 크롤링 결과. 배치가 조용히 실패해도 관리자 화면에서 바로 보이게 남긴다.
    last_crawled_at = models.DateTimeField(null=True, blank=True, verbose_name='마지막 크롤링')
    last_crawl_ok = models.BooleanField(default=True, verbose_name='마지막 결과 정상')
    last_crawl_error = models.TextField(blank=True, default='', verbose_name='마지막 오류 원문')  # 실패 사유 원문(최대 2000자로 잘라 저장)

    class Meta:
        ordering = ['name']
        verbose_name = '기업'
        verbose_name_plural = '기업'

    def __str__(self):
        return self.name

    # 위 불 값 세 개(is_active, paused, last_crawl_ok)를 조합한 "지금 이 기업의 상태" 를 이름 하나로.
    # 세 칸이면 8가지 조합이 나오지만 뜻이 다른 것은 넷뿐이라, 읽는 쪽마다 조합을 다시 해석하지 않게 한다.
    # 앞에 있는 조건이 이긴다: 코드에서 빠진 기업은 일시 중지 여부나 마지막 결과와 상관없이 retired 다.
    STATE_LABELS = {
        'retired': '코드에서 빠짐(배치 제외)',     # is_active=False — sites.py 에 정의가 없거나 enabled=False
        'paused': '일시 중지',                   # 관리자가 끔. 배치에서 제외, 기존 공고는 유지
        'failing': '마지막 크롤링 실패',          # 배치 대상이지만 직전 실행이 실패함(last_crawl_error 에 사유)
        'ok': '정상',
    }

    @property
    def state(self):
        """STATE_LABELS 의 열쇠 중 하나. 저장하는 칸이 아니라 읽을 때마다 계산한다(어긋날 수 없게)."""
        if not self.is_active:
            return 'retired'
        if self.paused:
            return 'paused'
        if not self.last_crawl_ok:
            return 'failing'
        return 'ok'


# 공고 공통 분석(호스트 게이트웨이 job_extract, 공고당 1번)이 고르는 값. 게이트웨이 llm_gateway.py 의
# JOB_FAMILIES·EMPLOYMENT_TYPES 와 키가 같아야 한다(다르면 게이트웨이가 준 값이 저장 단계에서 '알 수 없음'이 된다).
JOB_FAMILIES = [
    ('backend', '백엔드'), ('frontend', '프론트엔드'), ('fullstack', '풀스택'), ('mobile', '모바일(iOS·Android)'),
    ('data', '데이터 엔지니어·분석'), ('ml', 'AI·머신러닝'), ('devops', 'DevOps·인프라·SRE'), ('security', '보안'),
    ('qa', 'QA·테스트'), ('embedded', '임베디드·하드웨어'), ('game', '게임 클라이언트'), ('pm', '기획·PM·PO'),
    ('design', '디자인'), ('other', '기타(비개발 직군 포함)'),
]
EMPLOYMENT_TYPES = [('fulltime', '정규직'), ('contract', '계약직'), ('intern', '인턴'), ('other', '기타')]
ANALYSIS_STATES = [('', '분석 전'), ('done', '분석됨'), ('failed', '분석 실패')]


class JobPostingQuerySet(models.QuerySet):
    """공고 조회에서 반복되는 필터를 모아 둔 곳. JobPosting.objects 가 이걸 쓴다."""

    def open(self):
        """아직 진행 중인 공고만. 마감된 공고도 테이블에는 남아 있어서 매번 걸러야 한다."""
        return self.filter(is_open=True)

    def matching(self, keywords):
        """제목이나 카테고리에 키워드 중 하나라도 포함되면 매칭."""
        if not keywords:
            return self.none()
        query = models.Q()
        for keyword in keywords:
            keyword = keyword.strip()
            if keyword:
                query |= models.Q(title__icontains=keyword) | models.Q(meta__icontains=keyword)
        return self.filter(query) if query else self.none()


class JobPosting(models.Model):
    """크롤링으로 수집한 채용 공고 한 건."""

    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name='postings', verbose_name='기업')
    title = models.CharField(max_length=500, verbose_name='제목')
    url = models.URLField(max_length=1000, verbose_name='주소')  # 상세 페이지. 못 뽑는 사이트는 목록 URL 이 들어간다
    # 사이트마다 다른 부가 정보(직군·경력·마감일 등). 키워드 매칭은 title 과 이 값을 같이 본다.
    meta = models.CharField(max_length=255, blank=True, default='', verbose_name='부가 정보')
    meta_label = models.CharField(max_length=20, blank=True, default='', verbose_name='부가 정보 종류')  # meta 가 무엇인지 ('경력', '직군')
    # 1차 키워드에 걸린 공고만 상세 페이지를 열어 본문을 채우고, 호스트 LLM 게이트웨이가 1줄 요약·스택을 뽑는다.
    jd_text = models.TextField(blank=True, default='', verbose_name='상세 본문')
    llm_summary = models.CharField(max_length=300, blank=True, default='', verbose_name='LLM 요약')
    llm_stack = models.CharField(max_length=200, blank=True, default='', verbose_name='기술 스택')
    # 공통 분석 결과. 구독자별 정형 조건(희망 직군·내 경력·고용 형태) 필터가 쓴다. 빈 값·None = 알 수 없음 → 필터 통과.
    job_family = models.CharField(max_length=20, blank=True, default='', choices=JOB_FAMILIES, verbose_name='직군')
    career_min = models.PositiveSmallIntegerField(null=True, blank=True, verbose_name='최소 경력(년)')  # 신입 = 0
    career_max = models.PositiveSmallIntegerField(null=True, blank=True, verbose_name='최대 경력(년)')
    employment_type = models.CharField(max_length=20, blank=True, default='', choices=EMPLOYMENT_TYPES,
                                       verbose_name='고용 형태')
    analysis_state = models.CharField(max_length=10, blank=True, default='', choices=ANALYSIS_STATES,
                                      verbose_name='공통 분석')  # '' 이면 다음 알림 때 분석한다
    analyzed_at = models.DateTimeField(null=True, blank=True, verbose_name='분석 시각')

    # 같은 공고를 다시 수집했을 때 중복 저장을 막는 키
    fingerprint = models.CharField(max_length=64, db_index=True)

    # 마감돼도 행을 지우지 않고 닫기만 한다. 언제 올라와 언제 닫혔는지를 남기기 위해서다.
    is_open = models.BooleanField(default=True, verbose_name='진행 중')
    first_seen_at = models.DateTimeField(default=timezone.now, verbose_name='처음 본 시각')  # 처음 수집한 시각 = 공고 피드의 '날짜'
    last_seen_at = models.DateTimeField(default=timezone.now, verbose_name='마지막으로 본 시각')  # 마지막으로 목록에서 본 시각
    closed_at = models.DateTimeField(null=True, blank=True, verbose_name='마감 확인 시각')  # 목록에서 사라진 것을 확인한 시각

    objects = JobPostingQuerySet.as_manager()

    class Meta:
        ordering = ['-first_seen_at', 'title']
        verbose_name = '공고'
        verbose_name_plural = '공고'
        constraints = [
            models.UniqueConstraint(fields=['company', 'fingerprint'], name='uniq_posting_per_company'),
        ]
        indexes = [
            models.Index(fields=['company', 'is_open']),
            models.Index(fields=['-first_seen_at']),
        ]

    def __str__(self):
        return f'[{self.company.name}] {self.title}'

    @staticmethod
    def make_fingerprint(url, title, has_link=True):
        """동일 공고 판별 기준.

        상세 링크가 있으면 링크로 식별한다(제목이 수정돼도 같은 공고로 본다).
        링크를 못 뽑는 사이트는 모든 공고의 URL이 같으므로 제목으로 식별한다.
        """
        seed = (url or '').strip() if has_link and url else (title or '').strip()
        return hashlib.sha1(seed.encode('utf-8')).hexdigest()


class Subscriber(models.Model):
    """슬랙 사용자 한 명의 구독 상태."""

    # 슬랙 사용자 ID. 자금관리 user_mst.slack_user_id 와 같은 값이라 두 서비스를 잇는 공통 키가 된다.
    slack_user_id = models.CharField(max_length=50, unique=True, verbose_name='슬랙 사용자 ID')
    # 알림을 보낼 대화방. 비어 있으면 slack_user_id 로 보내고, 그러면 슬랙이 DM 으로 처리한다.
    # 공개 채널 ID 는 일부러 저장하지 않는다(handlers.py) — 개인 알림이 채널에 노출되기 때문.
    slack_channel_id = models.CharField(max_length=50, blank=True, default='', verbose_name='알림 대화방 ID')
    display_name = models.CharField(max_length=100, blank=True, default='', verbose_name='이름')
    notify_enabled = models.BooleanField(default=True, verbose_name='알림 받기')  # 끄면 키워드는 남기고 발송만 멈춘다
    # 1차 키워드로 넓게 건진 공고를 2차로 LLM 이 맥락 판정해 거를지 여부와 개인별 희망·제외 조건.
    llm_filter_enabled = models.BooleanField(default=True, verbose_name='LLM 맥락 필터')
    filter_prompt = models.TextField(blank=True, default='', verbose_name='희망·제외 조건',
                                     help_text='예: Java/Spring 또는 Python 백엔드 경력직. 인턴·물리 서버 관리 제외')
    # 정형 조건(마이페이지). LLM 없이 DB 값으로 거른다. 비어 있으면 그 조건은 보지 않는다.
    pref_job_families = models.JSONField(default=list, blank=True, verbose_name='희망 직군')          # JOB_FAMILIES 키 목록
    pref_career_years = models.PositiveSmallIntegerField(null=True, blank=True, verbose_name='내 경력(년)')
    pref_employment_types = models.JSONField(default=list, blank=True, verbose_name='희망 고용 형태')  # EMPLOYMENT_TYPES 키 목록
    # 알림 받을 회사. all = 전체(새로 추가되는 회사도 자동 포함), selected = 고른 회사만(CompanySubscription.selected).
    COMPANY_MODES = [('all', '전체 회사'), ('selected', '고른 회사만')]
    company_mode = models.CharField(max_length=10, default='all', choices=COMPANY_MODES, verbose_name='알림 회사 범위')
    # 이 시각 이후 처음 수집한 공고만 알린다. 새 구독자는 가입 순간으로 정해, 가입하자마자 열려 있던 공고가
    # 한꺼번에 몰려오지 않게 한다. 비어 있으면 제한 없음(이 기능 전부터 쓰던 구독자).
    notify_from = models.DateTimeField(null=True, blank=True, verbose_name='알림 시작 시각')
    # 외부 사용자가 등록한 AI API 키(Gemini · Claude · GPT)의 상태만. 키 자체는 호스트 게이트웨이가 암호화해 보관한다(BYOK).
    BYOK_PROVIDERS = [
        ('gemini', 'Gemini'),
        ('claude', 'Claude'),
        ('openai', 'GPT (OpenAI)'),
    ]
    byok_provider = models.CharField(max_length=20, blank=True, default='', choices=BYOK_PROVIDERS, verbose_name='BYOK 제공자')
    gemini_key_last4 = models.CharField(max_length=4, blank=True, default='', verbose_name='AI 키 끝 4자리')
    gemini_model = models.CharField(max_length=80, blank=True, default='', verbose_name='AI 판정 모델')
    gemini_key_checked_at = models.DateTimeField(null=True, blank=True, verbose_name='AI 키 확인 시각')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='등록 시각')

    class Meta:
        ordering = ['slack_user_id']
        verbose_name = '구독자'
        verbose_name_plural = '구독자'

    def __str__(self):
        return self.display_name or self.slack_user_id

    def keyword_list(self):
        """이 사람의 키워드를 문자열 리스트로. 매칭·화면·슬랙 응답이 전부 이걸 쓴다."""
        return list(self.keywords.values_list('text', flat=True))


class Keyword(models.Model):
    """구독자가 등록한 관심 키워드. 저장 시 소문자로 정규화한다."""

    subscriber = models.ForeignKey(Subscriber, on_delete=models.CASCADE, related_name='keywords', verbose_name='구독자')
    text = models.CharField(max_length=100, verbose_name='키워드')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='추가 시각')

    class Meta:
        ordering = ['text']
        verbose_name = '키워드'
        verbose_name_plural = '키워드'
        constraints = [
            models.UniqueConstraint(fields=['subscriber', 'text'], name='uniq_keyword_per_subscriber'),
        ]

    def __str__(self):
        return self.text

    def save(self, *args, **kwargs):
        """저장 전에 소문자로 정규화한다.

        '백엔드' 와 'Backend' 처럼 대소문자만 다른 키워드가 중복 등록되는 것을 막는다.
        유니크 제약(subscriber, text)이 정규화된 값 기준으로 동작하게 하는 것도 목적이다.
        """
        self.text = self.text.strip().lower()
        super().save(*args, **kwargs)


class CompanySubscription(models.Model):
    """구독자 한 명의 회사 한 곳 설정. 바꿀 때는 services.set_company_selection 만 쓴다.

    notify_from 은 안 받던 회사를 다시(새로) 받기 시작한 시각이다. 그 전에 올라온 공고는 알리지 않아,
    회사를 고르자마자 이미 열려 있던 공고가 한꺼번에 가지 않는다. '전체 회사' 일 때도 이 시각은 지킨다.
    """

    subscriber = models.ForeignKey(Subscriber, on_delete=models.CASCADE, related_name='company_subscriptions', verbose_name='구독자')
    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name='subscriptions', verbose_name='기업')
    selected = models.BooleanField(default=False, verbose_name='고름')
    notify_from = models.DateTimeField(null=True, blank=True, verbose_name='알림 시작 시각')

    class Meta:
        ordering = ['company__name']
        verbose_name = '알림 회사'
        verbose_name_plural = '알림 회사'
        constraints = [
            models.UniqueConstraint(fields=['subscriber', 'company'], name='uniq_company_per_subscriber'),
        ]

    def __str__(self):
        return f'{self.subscriber} · {self.company}'


class CrawlRequest(models.Model):
    """"이 회사도 크롤링해줘" 요청 게시판.

    누구나(로그인한 구독자) 새 기업·페이지를 요청할 수 있고, 관리자가 상태를 바꾸며 처리한다.
    url 을 필수로 받는 이유는 없으면 관리자가 sites.py 에 SiteSpec 을 만들 때 매번 되물어야 하기 때문이다.
    """

    STATUS_CHOICES = [
        ('pending', '대기'),
        ('in_progress', '진행 중'),
        ('done', '완료'),
        ('rejected', '반려'),
    ]

    requester = models.ForeignKey(Subscriber, on_delete=models.CASCADE, related_name='crawl_requests', verbose_name='요청자')
    company_name = models.CharField(max_length=100, verbose_name='기업/사이트 이름')
    url = models.URLField(max_length=1000, verbose_name='채용공고 페이지 주소')
    note = models.TextField(blank=True, default='', verbose_name='요청 메모')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending', verbose_name='상태')
    admin_note = models.TextField(blank=True, default='', verbose_name='관리자 답변')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='요청 시각')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='수정 시각')

    class Meta:
        ordering = ['-created_at']
        verbose_name = '크롤링 요청'
        verbose_name_plural = '크롤링 요청'

    def __str__(self):
        return f'[{self.get_status_display()}] {self.company_name} ({self.requester})'


class Notification(models.Model):
    """이미 처리한 공고(발송 또는 LLM 제외)를 기록해 같은 공고를 두 번 알리거나 재판정하지 않도록 한다."""

    DECISION_CHOICES = [
        ('queued', '발송 대기'),   # 보내기로 정하고 Outbox 에 넣음. 발송 작업이 보내면 'sent' 로 바뀐다
        ('sent', '발송'),
        ('filtered', 'LLM 제외'),  # 희망 조건 불일치·AI 판정으로 거름(사유는 reason)
        ('failed', '발송 실패'),   # Outbox 가 끝내 못 보냄(채널 없음·재시도 초과). 다시 보내지 않는다
    ]

    subscriber = models.ForeignKey(Subscriber, on_delete=models.CASCADE, related_name='notifications', verbose_name='받은 사람')
    posting = models.ForeignKey(JobPosting, on_delete=models.CASCADE, related_name='notifications', verbose_name='공고')
    decision = models.CharField(max_length=20, choices=DECISION_CHOICES, default='sent', verbose_name='판정 결과')
    reason = models.CharField(max_length=300, blank=True, default='', verbose_name='판정 사유')
    sent_at = models.DateTimeField(default=timezone.now, verbose_name='처리 시각')
    # UniqueConstraint(subscriber, posting) 가 중복 발송·중복 판정을 DB 차원에서 막는다.
    # 배치가 동시에 두 번 돌아도 ignore_conflicts 로 조용히 넘어간다(notifications.py).

    class Meta:
        ordering = ['-sent_at']
        verbose_name = '알림 이력'
        verbose_name_plural = '알림 이력'
        constraints = [
            models.UniqueConstraint(fields=['subscriber', 'posting'], name='uniq_notification'),
        ]

    def __str__(self):
        return f'[{self.get_decision_display()}] {self.subscriber} <- {self.posting_id}'


class OutboxMessage(models.Model):
    """보낼 슬랙 메시지 한 통(Outbox 패턴, 개발문서 54).

    알림 파이프라인은 "보내기로 정했다"를 이 표와 Notification('queued')에 **같은 트랜잭션으로** 적기만 하고,
    실제 전송은 outbox.send_due() 가 따로 한다. 그래서 슬랙이 잠깐 죽거나 호출 제한(429)에 걸려도
    메시지가 사라지지 않고 지수 백오프로 다시 시도된다. 여러 발송 작업이 동시에 돌아도
    SELECT ... FOR UPDATE SKIP LOCKED 로 같은 메시지를 두 번 집지 않는다.
    """

    STATUS_CHOICES = [('pending', '보낼 차례 기다림'), ('sent', '보냄'), ('failed', '실패')]

    subscriber = models.ForeignKey(Subscriber, on_delete=models.CASCADE, related_name='outbox', verbose_name='받는 사람')
    channel = models.CharField(max_length=50, verbose_name='대화방')          # 넣을 때 정한 DM·채널 ID
    text = models.TextField(verbose_name='본문')                               # 넣을 때 완성한 슬랙 mrkdwn
    items = models.JSONField(default=list, verbose_name='공고')               # [[posting_id, 판정 사유], ...]
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='pending', verbose_name='상태')
    attempts = models.PositiveSmallIntegerField(default=0, verbose_name='시도 횟수')
    next_attempt_at = models.DateTimeField(default=timezone.now, verbose_name='다음 시도')  # 이 시각이 지나야 집는다
    last_error = models.CharField(max_length=300, blank=True, default='', verbose_name='마지막 오류')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='넣은 시각')
    sent_at = models.DateTimeField(null=True, blank=True, verbose_name='보낸 시각')

    class Meta:
        ordering = ['id']
        verbose_name = '발송 대기열'
        verbose_name_plural = '발송 대기열'
        indexes = [models.Index(fields=['status', 'next_attempt_at'], name='outbox_due_idx')]  # 발송 작업의 조회

    def __str__(self):
        return f'#{self.pk} {self.get_status_display()} → {self.subscriber} ({len(self.items)}건)'
