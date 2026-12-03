"""알림 발송 대기열(Outbox) — 넣기(enqueue)와 보내기(send_due). 개발문서 54.

왜 이렇게 나눴나
  예전에는 알림을 정하자마자 그 자리에서 슬랙으로 보냈다. 보내다 실패하면 기록을 안 남기고
  다음 크롤링(최대 반나절 뒤)에 다시 시도했고, 슬랙 호출 제한(429)이나 일시 장애를 기다려 주지 않았다.
  이제는
    1. 알림 파이프라인이 "이 공고들을 이 사람에게 보낸다"를 OutboxMessage + Notification('queued') 로
       같은 트랜잭션에 적는다(enqueue). 둘 중 하나만 남는 일이 없다.
    2. send_due() 가 때가 된 메시지를 집어 보낸다. 성공하면 Notification 을 'sent' 로,
       실패하면 시도 횟수를 올리고 1·2·4·8…분(최대 60분) 뒤로 미룬다. 슬랙 429 면 Retry-After 를 따른다.
       채널 없음처럼 다시 해도 안 될 오류이거나 MAX_ATTEMPTS 번 실패하면 'failed' 로 두고 운영자에게 DM.
  send_due 는 크롤링 직후 한 번(알림 파이프라인 끝), 그리고 crawler-cron 이 5분마다(send_outbox 명령) 부른다.

동시에 둘이 돌면
  cron 의 send_outbox 와 크롤링 직후 발송이 겹칠 수 있다. 집을 때 SELECT ... FOR UPDATE SKIP LOCKED 로
  다른 작업이 잡고 있는 행은 건너뛰므로 같은 메시지를 두 번 보내지 않는다(PostgreSQL. SQLite 개발 환경은 잠금 없음).
"""

import logging
import time
from datetime import timedelta

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from .models import Notification, OutboxMessage, Subscriber

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 8            # 이만큼 실패하면 포기(백오프 합계 약 3시간)
BACKOFF_BASE = 60           # 첫 재시도 대기(초). 이후 두 배씩
BACKOFF_MAX = 3600          # 재시도 대기 최대(초)
BATCH = 20                  # 한 번에 집는 메시지 수(트랜잭션 하나)
SEND_GAP = 1.1              # chat.postMessage 는 대화방당 초당 1건 정도라 사이를 띄운다
# 다시 보내도 결과가 같은 슬랙 오류 — 바로 실패 처리한다
PERMANENT_ERRORS = {
    'channel_not_found', 'not_in_channel', 'is_archived', 'account_inactive', 'user_not_found',
    'user_disabled', 'cannot_dm_bot', 'invalid_auth', 'not_authed', 'msg_too_long', 'no_text', 'invalid_blocks',
}


def enqueue(subscriber, channel, text, items):
    """보낼 메시지 한 통을 넣는다. items: [(posting, 판정 사유), ...]. 넣은 OutboxMessage 를 돌려준다.

    Notification 은 'queued' 로 같이 남긴다 — 그래야 다음 실행의 pending_postings 가 같은 공고를 또 고르지 않는다.
    """
    with transaction.atomic():
        msg = OutboxMessage.objects.create(
            subscriber=subscriber, channel=channel, text=text,
            items=[[p.pk, (reason or '')[:300]] for p, reason in items],
        )
        Notification.objects.bulk_create(
            [Notification(subscriber=subscriber, posting=p, decision='queued', reason=(reason or '')[:300])
             for p, reason in items],
            ignore_conflicts=True,   # 동시에 두 번 돌아도 UniqueConstraint 가 막는다
        )
    return msg


def _slack_error(exc):
    """슬랙 SDK 예외에서 (오류 코드, Retry-After 초) 를 꺼낸다. 네트워크 오류 등이면 (예외 이름, 0)."""
    resp = getattr(exc, 'response', None)
    code = resp.get('error', '') if hasattr(resp, 'get') else ''
    headers = getattr(resp, 'headers', None) or {}
    try:
        retry = int(headers.get('Retry-After') or headers.get('retry-after') or 0)
    except (TypeError, ValueError):
        retry = 0
    return (code or type(exc).__name__), retry


def backoff_seconds(attempts, retry_after=0):
    """attempts 번째 실패 뒤 기다릴 초: 60·120·240… 최대 3600. 슬랙이 Retry-After 를 주면 그보다 짧게 잡지 않는다."""
    return max(retry_after, min(BACKOFF_BASE * 2 ** max(attempts - 1, 0), BACKOFF_MAX))


def _posting_ids(msg):
    """메시지에 든 공고 id 목록."""
    return [pid for pid, _ in msg.items]


def _deliver(msg, client, now):
    """메시지 한 통을 보내고 결과를 적는다. 'sent' | 'retry' | 'failed' 를 돌려준다(행 잠금 안에서 부른다)."""
    msg.attempts += 1
    try:
        client.chat_postMessage(channel=msg.channel, text=msg.text, unfurl_links=False)
    except Exception as exc:  # noqa: BLE001 — 슬랙 오류·네트워크 오류 모두 여기서 분류한다
        code, retry_after = _slack_error(exc)
        msg.last_error = code[:300]
        if code in PERMANENT_ERRORS or msg.attempts >= MAX_ATTEMPTS:
            msg.status = 'failed'
            msg.save(update_fields=['attempts', 'last_error', 'status'])
            Notification.objects.filter(subscriber_id=msg.subscriber_id, posting_id__in=_posting_ids(msg),
                                        decision='queued').update(decision='failed')
            logger.error('알림 발송 포기 outbox=%s subscriber=%s: %s (%d번 시도)', msg.pk, msg.subscriber_id, code, msg.attempts)
            return 'failed'
        msg.next_attempt_at = now + timedelta(seconds=backoff_seconds(msg.attempts, retry_after))
        msg.save(update_fields=['attempts', 'last_error', 'next_attempt_at'])
        logger.warning('알림 발송 실패, %s 에 다시 시도 outbox=%s: %s', msg.next_attempt_at, msg.pk, code)
        return 'retry'
    msg.status, msg.sent_at, msg.last_error = 'sent', now, ''
    msg.save(update_fields=['attempts', 'status', 'sent_at', 'last_error'])
    Notification.objects.filter(subscriber_id=msg.subscriber_id, posting_id__in=_posting_ids(msg),
                                decision='queued').update(decision='sent', sent_at=now)
    return 'sent'


def send_due(client=None, subscriber=None, limit=BATCH, now_fn=timezone.now, sleep=time.sleep):
    """때가 된(pending 이고 next_attempt_at 이 지난) 메시지를 보내고 {'sent','retry','failed'} 건수를 돌려준다.

    subscriber 를 주면 그 사람 것만(한 사람만 처리하는 notify_subscriber 단독 호출용).
    client 가 없으면 슬랙 클라이언트를 만든다(토큰이 없으면 RuntimeError — 보낼 게 있을 때만).
    """
    stats = {'sent': 0, 'retry': 0, 'failed': 0}   # 이번 호출에서 처리된 결과 집계
    failed_msgs = []                               # 영구 실패로 확정돼 끝난 뒤 운영자에게 알릴 목록
    while True:
        with transaction.atomic():
            qs = OutboxMessage.objects.filter(status='pending', next_attempt_at__lte=now_fn()).order_by('id')
            if subscriber is not None:
                qs = qs.filter(subscriber=subscriber)
            if connection.features.has_select_for_update_skip_locked:
                qs = qs.select_for_update(skip_locked=True)   # 다른 발송 작업이 잡은 행은 건너뛴다
            batch = list(qs[:limit])
            if not batch:
                break
            if client is None:
                from .notifications import _client   # 지연 import: 보낼 게 있을 때만 슬랙 SDK·토큰이 필요하다
                client = _client()
            for i, msg in enumerate(batch):
                if i:
                    sleep(SEND_GAP)   # 연속 발송 시 슬랙 호출 속도 제한(429) 완화
                result = _deliver(msg, client, now_fn())
                stats[result] += 1
                if result == 'failed':
                    failed_msgs.append(msg)
        if len(batch) < limit:
            break
    if failed_msgs:
        _alert_owners(client, failed_msgs)
    return stats


def _alert_owners(client, msgs):
    """끝내 못 보낸 메시지를 운영자(LLM_OWNER_SLACK_IDS)에게 DM 으로 알린다. 알림 실패는 로그만 남긴다."""
    owners = sorted(getattr(settings, 'LLM_OWNER_SLACK_IDS', set()))
    if not owners:
        return
    # OutboxMessage 조회는 행 잠금 단순화를 위해 join 없이 가져오므로, 여기서 구독자 슬랙 ID 를 한 번에 묶어 읽는다(N+1 방지).
    slack_ids = dict(
        Subscriber.objects.filter(pk__in={m.subscriber_id for m in msgs}).values_list('id', 'slack_user_id')
    )
    lines = [
        f'• 받는 사람 `{slack_ids.get(m.subscriber_id, m.subscriber_id)}` · 공고 {len(m.items)}건 · `{m.last_error}` ({m.attempts}번 시도)'
        for m in msgs[:20]
    ]
    text = '🚨 공고 알림을 끝내 보내지 못했습니다. 관리자 > 발송 대기열에서 확인·다시 보내기 할 수 있어요.\n' + '\n'.join(lines)
    for owner in owners:
        try:
            client.chat_postMessage(channel=owner, text=text, unfurl_links=False)
        except Exception:  # noqa: BLE001
            logger.exception('운영자 경보 DM 실패 owner=%s', owner)


def stats():
    """설정 화면·관리자 현황용 요약: 대기 수, 실패 수, 가장 오래 기다린 메시지의 분."""
    pending = OutboxMessage.objects.filter(status='pending')
    oldest = pending.order_by('created_at').values_list('created_at', flat=True).first()
    return {
        'pending': pending.count(),
        'failed': OutboxMessage.objects.filter(status='failed').count(),
        'oldest_pending_minutes': int((timezone.now() - oldest).total_seconds() // 60) if oldest else None,
    }
