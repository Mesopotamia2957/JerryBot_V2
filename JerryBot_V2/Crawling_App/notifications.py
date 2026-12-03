"""구독자에게 신규 공고를 슬랙으로 알린다.

'무엇을 보낼지'는 여기서 정하고, 실제 전송은 슬랙 Web API 를 쓴다.
이미 보낸 공고는 Notification 에 남겨 두 번 보내지 않는다.
"""

import logging

from django.conf import settings
from django.db import IntegrityError, transaction

from . import crawler, llm_client
from .models import JobPosting, Notification, Subscriber

logger = logging.getLogger(__name__)

MAX_ITEMS_PER_MESSAGE = 20

# LLM 판정 실패 처리 (llm_client 의 error_code 기준)
CIRCUIT_BREAK_CODES = ('quota_exceeded', 'socket_error')  # 남은 공고도 실패할 것이 확실한 경우
MAX_CONSECUTIVE_TIMEOUTS = 2
FALLBACK_REASONS = {
    'socket_error': '게이트웨이 연결 안 됨',
    'timeout': '응답 시간 초과',
    'quota_exceeded': '일일 한도 초과',
    'llm_failed': 'LLM 호출 실패',
}


def pending_postings(subscriber):
    """이 구독자의 키워드에 맞으면서 아직 처리(발송·제외)하지 않은 공개 공고."""
    keywords = subscriber.keyword_list()
    if not keywords:
        return JobPosting.objects.none()
    return (JobPosting.objects
            .select_related('company')
            .open()
            .matching(keywords)
            .exclude(notifications__subscriber=subscriber)
            .order_by('company__name', '-first_seen_at'))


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


def _filter_postings_with_llm(subscriber, postings, dry_run=False):
    """2차 LLM 맥락 판정을 수행해 실제 발송할 [(posting, reason), ...] 목록을 돌려준다.

    - 게이트웨이가 설정되지 않았거나 구독자가 필터를 껐으면 1차 키워드 매칭 결과를 그대로 통과시킨다.
    - 게이트웨이 장애·일일 한도 초과 시에는 알림이 누락되지 않도록 1차 매칭 결과를 폴백 발송한다.
    """
    if not (subscriber.llm_filter_enabled and llm_client.is_configured()):
        return [(p, '') for p in postings]

    crawler.fetch_posting_details(postings, save=not dry_run)

    keywords = subscriber.keyword_list()
    filter_prompt = subscriber.filter_prompt or ''
    to_send = []
    filtered = []
    circuit_open = False
    consecutive_timeouts = 0

    for posting in postings:
        if circuit_open:
            to_send.append((posting, 'LLM 미판정(게이트웨이 중단 폴백)'))
            continue

        try:
            verdict = llm_client.evaluate_posting(posting, keywords, filter_prompt=filter_prompt)
        except llm_client.LlmGatewayError as exc:
            # 원문(소켓 경로·errno 등)은 로그에만 남기고, 구독자가 보는 판정 사유에는 짧은 분류만 넣는다.
            logger.warning(
                'LLM 판정 실패(%s), 1차 키워드 매칭으로 발송합니다 (subscriber=%s, posting=%s): %s',
                exc.error_code or '?', subscriber.slack_user_id, posting.pk, exc,
            )
            if exc.error_code in CIRCUIT_BREAK_CODES:
                # 데몬이 꺼졌거나 한도를 다 썼다 — 남은 공고도 똑같이 실패하므로 더 부르지 않는다.
                circuit_open = True
            elif exc.error_code == 'timeout':
                # 느린 건 일시적일 수 있어 한 번은 다음 공고를 계속 시도한다.
                # 연달아 느리면 건마다 100초씩 기다리게 되므로 그때 끊는다.
                consecutive_timeouts += 1
                if consecutive_timeouts >= MAX_CONSECUTIVE_TIMEOUTS:
                    circuit_open = True
            to_send.append((posting, f'LLM 미판정(폴백): {FALLBACK_REASONS.get(exc.error_code, "판정 오류")}'))
            continue

        consecutive_timeouts = 0

        if not dry_run:
            _save_posting_llm_fields(posting, verdict['summary'], verdict['tech_stack'])
        else:
            if verdict['summary']:
                posting.llm_summary = _fit_field(JobPosting, 'llm_summary', verdict['summary'])
            if verdict['tech_stack']:
                posting.llm_stack = _fit_field(JobPosting, 'llm_stack', verdict['tech_stack'])

        if verdict['match']:
            to_send.append((posting, verdict['reason']))
        else:
            if dry_run:
                logger.info('[dry-run][LLM 제외] %s | %s — %s', subscriber.slack_user_id, posting, verdict['reason'])
            else:
                logger.info('[LLM 제외] %s | %s — %s', subscriber.slack_user_id, posting, verdict['reason'])
                filtered.append((posting, 'filtered', verdict['reason']))

    if filtered and not dry_run:
        _record_notifications(subscriber, filtered)
    return to_send


def notify_subscriber(subscriber, client=None, dry_run=False, seed=False):
    """한 구독자에게 신규 공고를 보낸다. 보낸 건수를 돌려준다.

    seed=True 면 전송 없이 '보낸 것으로' 기록만 한다. 최초 도입 시
    기존 공고 수백 건이 한꺼번에 날아가는 것을 막는 용도.
    """
    postings = list(pending_postings(subscriber))
    if not postings:
        return 0

    if seed:
        _record_notifications(subscriber, [(p, 'sent', '초기 시드') for p in postings])
        return 0

    approved = _filter_postings_with_llm(subscriber, postings, dry_run=dry_run)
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
    """알림이 켜진 모든 구독자를 처리하고 요약을 돌려준다."""
    client = None if (dry_run or seed) else _client()
    summary = {}
    for subscriber in Subscriber.objects.filter(notify_enabled=True).prefetch_related('keywords'):
        count = notify_subscriber(subscriber, client=client, dry_run=dry_run, seed=seed)
        if count:
            summary[subscriber.slack_user_id] = count
    return summary
