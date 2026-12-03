"""발송 대기열(Outbox)에서 때가 된 슬랙 알림을 보낸다. crawler-cron 이 5분마다 부른다(docker/crontab).

    python manage.py send_outbox

보낼 게 없으면 DB 조회 한 번으로 끝나고 아무것도 출력하지 않는다(cron 로그가 지저분해지지 않게).
"""

from django.core.management.base import BaseCommand

from Crawling_App import outbox


class Command(BaseCommand):
    """5분 주기 supercronic 작업 진입점. 대기열에 밀린 알림을 꺼내 보내고 처리 건수만 찍는다."""

    help = '발송 대기열에서 때가 된 슬랙 알림을 보낸다(재시도 포함).'

    def handle(self, *args, **options):
        """send_due 한 번. 무언가 처리했을 때만 한 줄 요약을 남긴다."""
        stats = outbox.send_due()
        if any(stats.values()):
            self.stdout.write(f"발송 {stats['sent']} · 재시도 예약 {stats['retry']} · 포기 {stats['failed']}")
