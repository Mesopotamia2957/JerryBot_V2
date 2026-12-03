"""구독자에게 신규 공고를 슬랙으로 알린다.

'무엇을 보낼지'는 여기서 정하고, 실제 전송은 슬랙 Web API 를 쓴다.
이미 보낸 공고는 Notification 에 남겨 두 번 보내지 않는다.
"""

import logging

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from . import crawler, llm_client
from .models import EMPLOYMENT_TYPES, JOB_FAMILIES, JobPosting, Notification, Subscriber

logger = logging.getLogger(__name__)

MAX_ITEMS_PER_MESSAGE = 20

# LLM 판정 실패 처리 (llm_client 의 error_code 기준)
CIRCUIT_BREAK_CODES = ('quota_exceeded', 'socket_error')  # 남은 공고도 실패할 것이 확실한 경우
# 외부 사용자 키(BYOK) 문제 — 그 사람의 남은 공고도 실패하므로 그 사람 판정만 멈춘다
BYOK_STOP_CODES = ('byok_quota', 'byok_invalid', 'byok_missing', 'byok_unavailable')
MAX_CONSECUTIVE_TIMEOUTS = 2
FALLBACK_REASONS = {
    'socket_error': '게이트웨이 연결 안 됨',
    'timeout': '응답 시간 초과',
    'quota_exceeded': '일일 한도 초과',
    'llm_failed': 'LLM 호출 실패',
    'byok_quota': '내 Gemini 키 한도 초과',
    'byok_invalid': '내 Gemini 키가 거절됨 — 마이페이지에서 다시 등록',
    'byok_missing': '등록된 Gemini 키 없음',
    'byok_unavailable': '서버에서 키 판정을 쓸 수 없음',
}


def pending_postings(subscriber):
    """이 구독자의 키워드에 맞으면서 아직 처리(발송·제외)하지 않은 공개 공고.

    notify_from 이 있으면(가입 이후 구독자) 그 시각 이후 처음 수집한 공고만 — 가입 전부터 열려 있던 공고를 몰아 보내지 않는다.
    """
    keywords = subscriber.keyword_list()
    if not keywords:
        return JobPosting.objects.none()
    qs = (JobPosting.objects
          .select_related('company')
          .open()
          .matching(keywords)
          .exclude(notifications__subscriber=subscriber))
    if subscriber.notify_from:
        qs = qs.filter(first_seen_at__gte=subscriber.notify_from)
    return qs.order_by('company__name', '-first_seen_at')


def esc(text):
    """슬랙 mrkdwn 에 남이 쓴 글(외부 사이트 공고 제목 등)을 넣기 전에 & < > 를 바꾼다.

    안 바꾸면 제목에 든 `<!channel>` 이 채널 전체 호출이 되고, `<https://가짜|진짜처럼>` 이 링크가 된다.
    슬랙 문서가 권하는 이스케이프가 이 세 글자다.
    """
    return str(text).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def esc_url(url):
    """<url|글자> 의 url 칸. | 와 > 가 문법을 깨므로 퍼센트 인코딩한다."""
    return str(url).replace('|', '%7C').replace('>', '%3E').replace('<', '%3C')


def format_postings(postings, header):
    """슬랙 mrkdwn 으로 공고 목록을 만든다. 제목 자체가 공고 링크가 된다."""
    lines = [header]
    current_company = None
    for posting in postings:
        if posting.company_id != current_company:
            current_company = posting.company_id
            lines.append(f'\n*🏢 {esc(posting.company.name)}*')
        meta = f' _({esc(posting.meta_label)} {esc(posting.meta)})_' if posting.meta else ''
        lines.append(f'• <{esc_url(posting.url)}|{esc(posting.title)}>{meta}')

        sub_parts = []
        if posting.llm_summary:
            sub_parts.append(esc(posting.llm_summary))
        if posting.llm_stack:
            clean_stack = posting.llm_stack.replace('`', '').strip()
            if clean_stack:
                sub_parts.append(f'`{esc(clean_stack)}`')
        if sub_parts:
            lines.append(f'  └ {" · ".join(sub_parts)}')
    return '\n'.join(lines)


def _client():
    """슬랙 Web API 클라이언트. 토큰이 없으면 여기서 바로 막는다.

    slack_sdk 를 지연 임포트하는 이유는 크롤링만 돌리는 경우(알림 없이 수집만) 이 의존성이
    필요 없기 때문이다. certifi 를 명시하는 건 셸 설정이 없는 cron/launchd 환경에서
    시스템 인증서를 못 찾아 SSL 검증이 실패하는 것을 막기 위해서다.
    """
    import ssl

    import certifi
    from slack_sdk import WebClient  # 지연 임포트: 크롤링만 돌릴 때는 필요 없다.

    token = getattr(settings, 'SLACK_TOKEN', '')
    if not token:
        raise RuntimeError('SLACK_TOKEN 이 설정되지 않아 알림을 보낼 수 없습니다.')
    # macOS 파이썬은 시스템 인증서를 찾지 못해 SSL 검증에 실패한다
    # (CERTIFICATE_VERIFY_FAILED). certifi 의 CA 번들을 명시해야
    # launchd/cron 처럼 셸 설정이 없는 환경에서도 전송이 된다.
    return WebClient(token=token, ssl=ssl.create_default_context(cafile=certifi.where()))


def _fit_field(model_cls, field_name, value):
    """모델 칸의 max_length 에 맞게 자른다(LLM 이 길게 답해도 저장이 실패하지 않게)."""
    max_len = model_cls._meta.get_field(field_name).max_length
    return (value or '')[:max_len]


def _record_notifications(subscriber, items):
    """처리 완료 기록([(posting, decision, reason), ...]). 동시에 두 번 돌아도 UniqueConstraint 로 중복이 막힌다."""
    if not items:
        return
    try:
        with transaction.atomic():
            Notification.objects.bulk_create(
                [
                    Notification(
                        subscriber=subscriber,
                        posting=posting,
                        decision=decision,
                        reason=_fit_field(Notification, 'reason', reason),
                    )
                    for posting, decision, reason in items
                ],
                ignore_conflicts=True,
            )
    except IntegrityError:
        logger.warning('알림 기록 저장 중 충돌이 발생했습니다 (subscriber=%s).', subscriber.slack_user_id)


def _mark_sent(subscriber, postings):
    """전송 완료 기록(하위 호환 헬퍼)."""
    _record_notifications(subscriber, [(p, 'sent', '') for p in postings])


def _save_posting_llm_fields(posting, summary, tech_stack):
    """LLM 이 뽑은 요약·기술스택을 공고에 저장한다. 값이 비었거나 같으면 쓰지 않는다(바뀐 칸만 UPDATE)."""
    summary_fit = _fit_field(JobPosting, 'llm_summary', summary)
    stack_fit = _fit_field(JobPosting, 'llm_stack', tech_stack)
    updates = {}
    if summary_fit and posting.llm_summary != summary_fit:
        posting.llm_summary = summary_fit
        updates['llm_summary'] = summary_fit
    if stack_fit and posting.llm_stack != stack_fit:
        posting.llm_stack = stack_fit
        updates['llm_stack'] = stack_fit
    if updates and posting.pk:
        JobPosting.objects.filter(pk=posting.pk).update(**updates)


# ---------------------------------------------------------------------------
# 1단계: 공고 공통 분석 — 공고 1건당 1번 (구독자 수와 무관)
# ---------------------------------------------------------------------------

def analyze_postings(postings, dry_run=False):
    """아직 분석하지 않은 공고만 골라 상세 본문을 한 번 가져오고, 게이트웨이 job_extract 로 분석해 저장한다.

    여러 구독자에게 같은 공고가 걸려도 여기서 한 번만 분석한다(예전에는 구독자마다 상세 페이지를 열고 LLM 을 불렀다).
    게이트웨이가 꺼졌거나 한도를 다 쓰면 멈추고, 남은 공고는 analysis_state='' 로 두어 다음 실행 때 다시 한다.
    분석을 못 한 공고도 알림 대상에서 빠지지는 않는다 — 정형 필터가 '알 수 없음'으로 보고 통과시킨다.
    돌려주는 것: 분석한 공고 수.
    """
    todo = [p for p in postings if not p.analysis_state]
    if not todo or not llm_client.is_configured():
        return 0
    if dry_run:
        logger.info('[dry-run] 공통 분석 대상 %d건 (LLM 은 부르지 않음)', len(todo))
        return 0

    crawler.fetch_posting_details(todo, save=True)   # 크롬 한 세션으로, 본문 없는 공고만
    done, timeouts = 0, 0
    for posting in todo:
        try:
            r = llm_client.extract_posting(posting)
        except llm_client.LlmGatewayError as exc:
            logger.warning('공통 분석 실패(%s) posting=%s: %s', exc.error_code or '?', posting.pk, exc)
            if exc.error_code in CIRCUIT_BREAK_CODES:
                break                                   # 데몬 꺼짐·한도 소진 — 나머지는 다음 실행에
            if exc.error_code == 'timeout':
                timeouts += 1
                if timeouts >= MAX_CONSECUTIVE_TIMEOUTS:
                    break
                continue                                # 일시적일 수 있어 상태를 남기지 않고 다음 실행에 다시
            JobPosting.objects.filter(pk=posting.pk).update(analysis_state='failed', analyzed_at=timezone.now())
            posting.analysis_state = 'failed'           # LLM 이 이상한 답을 줌 — 같은 공고로 계속 실패하지 않게
            continue
        timeouts = 0
        _save_analysis(posting, r)
        done += 1
    return done


def _save_analysis(posting, r):
    """분석 결과를 공고에 저장한다. 같은 Python 객체도 고쳐 두어, 이 실행 안의 필터가 바로 쓴다."""
    families = {k for k, _ in JOB_FAMILIES}
    employments = {k for k, _ in EMPLOYMENT_TYPES}
    fields = {
        'job_family': r.get('job_family') if r.get('job_family') in families else '',
        'career_min': r.get('career_min') if isinstance(r.get('career_min'), int) else None,
        'career_max': r.get('career_max') if isinstance(r.get('career_max'), int) else None,
        'employment_type': r.get('employment_type') if r.get('employment_type') in employments else '',
        'analysis_state': 'done',
        'analyzed_at': timezone.now(),
    }
    if r.get('summary'):
        fields['llm_summary'] = _fit_field(JobPosting, 'llm_summary', r['summary'])
    if r.get('tech_stack'):
        fields['llm_stack'] = _fit_field(JobPosting, 'llm_stack', str(r['tech_stack']).replace('`', ''))
    JobPosting.objects.filter(pk=posting.pk).update(**fields)
    for k, v in fields.items():
        setattr(posting, k, v)


# ---------------------------------------------------------------------------
# 2단계: 구독자별 정형 조건 — LLM 0번
# ---------------------------------------------------------------------------

def prefs_reason(posting, subscriber):
    """마이페이지 정형 조건에 어긋나면 제외 사유를, 맞거나 판단할 수 없으면 '' 를 돌려준다.

    공고 쪽 값이 비어 있으면(분석 전·실패·공고에 없음) 그 조건은 통과시킨다 — 놓치는 것보다 한 건 더 받는 쪽.
    """
    families = subscriber.pref_job_families or []
    if families and posting.job_family and posting.job_family not in families:
        return f'희망 직군 아님({posting.get_job_family_display()})'
    years = subscriber.pref_career_years
    if years is not None and posting.career_min is not None and posting.career_min > years:
        return f'경력 {posting.career_min}년 이상 요구(내 경력 {years}년)'
    employments = subscriber.pref_employment_types or []
    if employments and posting.employment_type and posting.employment_type not in employments:
        return f'희망 고용 형태 아님({posting.get_employment_type_display()})'
    return ''


# ---------------------------------------------------------------------------
# 3단계: 개인화 판정 — 필요한 사람만
# ---------------------------------------------------------------------------

def judge_mode(subscriber):
    """이 사람의 개인화 LLM 판정을 무엇으로 돌릴지.

    'owner' 운영자(settings.LLM_OWNER_SLACK_IDS) — 운영자 구독(게이트웨이)
    'byok'  Gemini 키를 등록한 외부 사용자 — 그 사람 키
    'none'  판정 안 함(필터를 껐거나 게이트웨이가 없거나 키가 없음) — 키워드·정형 조건까지만
    """
    if not (subscriber.llm_filter_enabled and llm_client.is_configured()):
        return 'none'
    if subscriber.slack_user_id in getattr(settings, 'LLM_OWNER_SLACK_IDS', set()):
        return 'owner'
    return 'byok' if subscriber.gemini_key_last4 else 'none'


def _screen(subscriber, postings, dry_run=False):
    """2·3단계를 거쳐 실제로 보낼 [(posting, reason), ...] 를 돌려준다. 제외한 것은 Notification 에 'filtered' 로 남긴다.

    판정 실패 처리(놓치지 않는 쪽):
    - 게이트웨이 꺼짐·운영자 한도 소진 → 남은 공고도 판정 없이 보낸다(circuit)
    - 시간 초과 → 한 번은 다음 공고를 시도, 연달아 MAX_CONSECUTIVE_TIMEOUTS 번이면 멈춘다
    - 외부 사용자 키 문제(byok_*) → 그 사람만 판정을 멈추고 보낸다. 운영자 구독으로 대신 돌리지 않는다
    """
    mode = judge_mode(subscriber)
    keywords = subscriber.keyword_list()
    to_send, filtered = [], []
    circuit_reason = ''        # 판정을 멈춘 이유. 비어 있지 않으면 남은 공고는 판정 없이 보낸다
    consecutive_timeouts = 0

    for posting in postings:
        reason = prefs_reason(posting, subscriber)
        if reason:
            filtered.append((posting, 'filtered', reason))
            continue
        if mode == 'none':
            to_send.append((posting, ''))
            continue
        if circuit_reason:
            to_send.append((posting, circuit_reason))
            continue
        if dry_run:
            to_send.append((posting, '(dry-run) LLM 판정 생략'))
            continue

        try:
            verdict = llm_client.evaluate_posting(
                posting, keywords, filter_prompt=subscriber.filter_prompt or '',
                byok_user=subscriber.slack_user_id if mode == 'byok' else None)
        except llm_client.LlmGatewayError as exc:
            # 원문(소켓 경로·errno 등)은 로그에만 남기고, 구독자가 보는 판정 사유에는 짧은 분류만 넣는다.
            logger.warning('LLM 판정 실패(%s), 키워드·조건만으로 발송합니다 (subscriber=%s, posting=%s): %s',
                           exc.error_code or '?', subscriber.slack_user_id, posting.pk, exc)
            fallback = f'LLM 미판정(폴백): {FALLBACK_REASONS.get(exc.error_code, "판정 오류")}'
            if exc.error_code in CIRCUIT_BREAK_CODES or exc.error_code in BYOK_STOP_CODES:
                circuit_reason = fallback
            elif exc.error_code == 'timeout':
                consecutive_timeouts += 1
                if consecutive_timeouts >= MAX_CONSECUTIVE_TIMEOUTS:
                    circuit_reason = fallback
            to_send.append((posting, fallback))
            continue

        consecutive_timeouts = 0
        if not posting.llm_summary:            # 공통 분석이 못 채웠을 때만(판정 요약으로 덮어쓰지 않는다)
            _save_posting_llm_fields(posting, verdict['summary'], verdict['tech_stack'])
        if verdict['match']:
            to_send.append((posting, verdict['reason']))
        else:
            logger.info('[LLM 제외] %s | %s — %s', subscriber.slack_user_id, posting, verdict['reason'])
            filtered.append((posting, 'filtered', verdict['reason']))

    if filtered:
        if dry_run:
            for posting, _, reason in filtered:
                logger.info('[dry-run][제외] %s | %s — %s', subscriber.slack_user_id, posting, reason)
        else:
            _record_notifications(subscriber, filtered)
    return to_send


def notify_subscriber(subscriber, client=None, dry_run=False, seed=False, postings=None):
    """한 구독자에게 신규 공고를 보낸다. 보낸 건수를 돌려준다.

    postings 를 주면(notify_all) 그 목록을 쓰고 공통 분석도 이미 끝났다고 본다.
    안 주면 이 사람 몫을 직접 구하고 분석까지 한다(한 사람만 처리할 때).
    seed=True 면 전송 없이 '보낸 것으로' 기록만 한다. 최초 도입 시
    기존 공고 수백 건이 한꺼번에 날아가는 것을 막는 용도.
    """
    if postings is None:
        postings = list(pending_postings(subscriber))
        if postings and not seed:
            analyze_postings(postings, dry_run=dry_run)
    if not postings:
        return 0

    if seed:
        _record_notifications(subscriber, [(p, 'sent', '초기 시드') for p in postings])
        return 0

    approved = _screen(subscriber, postings, dry_run=dry_run)
    if not approved:
        return 0

    channel = subscriber.slack_channel_id or subscriber.slack_user_id
    if not dry_run:
        client = client or _client()

    sent = 0
    for start in range(0, len(approved), MAX_ITEMS_PER_MESSAGE):
        chunk = approved[start:start + MAX_ITEMS_PER_MESSAGE]
        chunk_postings = [p for p, _ in chunk]
        header = f'🔔 등록하신 키워드에 맞는 새 공고 {len(chunk_postings)}건이 올라왔어요.'
        text = format_postings(chunk_postings, header)

        if dry_run:
            logger.info('[dry-run] %s 에게 보낼 내용:\n%s', subscriber.slack_user_id, text)
            sent += len(chunk_postings)
            continue

        try:
            client.chat_postMessage(channel=channel, text=text, unfurl_links=False)
        except Exception:
            # 한 사람 전송이 실패해도 나머지 구독자 처리는 계속한다.
            logger.exception('슬랙 전송 실패 (subscriber=%s)', subscriber.slack_user_id)
            return sent
        _record_notifications(subscriber, [(p, 'sent', reason) for p, reason in chunk])
        sent += len(chunk_postings)

    return sent


def notify_all(dry_run=False, seed=False):
    """알림이 켜진 모든 구독자를 처리하고 {슬랙 ID: 보낸 수} 요약을 돌려준다.

    1. 사람마다 대기 공고를 구하되, 같은 공고는 같은 Python 객체를 쓰게 모은다(by_pk)
    2. 모인 공고 전체를 공통 분석 한 번 — 공고 N 건에 LLM N 번(사람 수 M 과 무관)
    3. 사람마다 정형 조건 → 필요하면 개인화 판정 → 발송
    """
    client = None if (dry_run or seed) else _client()
    subscribers = list(Subscriber.objects.filter(notify_enabled=True).prefetch_related('keywords'))
    by_pk = {}
    pending = {s.pk: [by_pk.setdefault(p.pk, p) for p in pending_postings(s)] for s in subscribers}
    if not seed:
        analyze_postings(list(by_pk.values()), dry_run=dry_run)

    summary = {}
    for subscriber in subscribers:
        count = notify_subscriber(subscriber, client=client, dry_run=dry_run, seed=seed, postings=pending[subscriber.pk])
        if count:
            summary[subscriber.slack_user_id] = count
    return summary
