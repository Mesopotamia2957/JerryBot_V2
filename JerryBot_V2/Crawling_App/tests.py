"""셀레니움 없이 도는 테스트.

실제 사이트 크롤링이 정상인지는 `manage.py check_sites` 로 확인한다(네트워크 필요).
여기서는 크롤링 결과를 받은 뒤의 저장·판정 로직만 검증하므로 빠르고 항상 같은 결과가 나온다.

    python manage.py test Crawling_App
"""

from unittest.mock import patch

from django.test import TestCase, TransactionTestCase, override_settings

from . import notifications, services
from .crawler import _drop_shared_links, _link_from_attrs, _usable_link
from .models import Company, CrawlRequest, JobPosting, Notification, OutboxMessage, Subscriber
from .sites import SITES, get_spec


def row(title, url, has_link=True, meta='상시'):
    """크롤러가 돌려주는 형식의 공고 한 건."""
    return {'title': title, 'url': url, 'has_link': has_link, 'meta': meta, 'meta_label': '마감'}


class _FakeSlack:
    """슬랙 WebClient 대역. 실제 전송 없이 호출을 기록한다."""

    def __init__(self, fail=False):
        self.messages = []
        self.fail = fail

    def chat_postMessage(self, **kwargs):
        if self.fail:
            raise RuntimeError('슬랙 전송 실패 시뮬레이션')
        self.messages.append(kwargs)
        return {'ok': True}


class UsableLinkTests(TestCase):
    """href="#" 앵커를 진짜 링크로 착각하면 공고가 한 건으로 합쳐진다(네이버 버그)."""

    PAGE = 'https://recruit.navercorp.com/rcrt/list.do'

    def test_detail_link_is_usable(self):
        self.assertTrue(_usable_link('https://recruit.navercorp.com/rcrt/view.do?annoId=1', self.PAGE))

    def test_same_page_anchor_is_not_usable(self):
        # 브라우저가 href="#n" 을 절대 주소로 바꿔 넘겨주는 상황
        self.assertFalse(_usable_link(self.PAGE + '#n', self.PAGE))

    def test_page_itself_is_not_usable(self):
        self.assertFalse(_usable_link(self.PAGE, self.PAGE))

    def test_javascript_scheme_is_not_usable(self):
        self.assertFalse(_usable_link("javascript:share('blog','30005220')", self.PAGE))

    def test_empty_is_not_usable(self):
        self.assertFalse(_usable_link('', self.PAGE))
        self.assertFalse(_usable_link(None, self.PAGE))


class _FakeElement:
    """셀레니움 요소 대역. get_attribute 만 흉내낸다."""

    def __init__(self, **attrs):
        self.attrs = attrs

    def get_attribute(self, name):
        return self.attrs.get(name)


class LinkFromAttrsTests(TestCase):
    """현대·기아처럼 상세 주소를 여러 속성으로 조립해야 하는 사이트."""

    TEMPLATE = ('https://talent.hyundai.com/apply/applyView.hc'
                '?recuYy={data-recuyy}&recuType={data-recutype}')

    def test_builds_url_from_attributes(self):
        element = _FakeElement(**{'data-recuyy': '2026', 'data-recutype': 'N2'})
        self.assertEqual(
            _link_from_attrs(element, self.TEMPLATE),
            'https://talent.hyundai.com/apply/applyView.hc?recuYy=2026&recuType=N2')

    def test_missing_attribute_gives_up(self):
        element = _FakeElement(**{'data-recuyy': '2026'})
        self.assertIsNone(_link_from_attrs(element, self.TEMPLATE))

    def test_empty_attribute_gives_up(self):
        element = _FakeElement(**{'data-recuyy': '2026', 'data-recutype': ''})
        self.assertIsNone(_link_from_attrs(element, self.TEMPLATE))


class DropSharedLinksTests(TestCase):
    """공고 전체가 같은 링크면 상세 링크가 아니다 (삼성의 href="/#none" 등)."""

    spec = get_spec('naver')

    def test_all_same_link_is_demoted(self):
        rows = [row('공고 A', 'https://ex.com/#none'), row('공고 B', 'https://ex.com/#none')]
        result = _drop_shared_links(rows, self.spec)

        self.assertTrue(all(not r['has_link'] for r in result))
        self.assertTrue(all(r['url'] == self.spec.url for r in result))

    def test_distinct_links_are_kept(self):
        rows = [row('공고 A', 'https://ex.com/1'), row('공고 B', 'https://ex.com/2')]
        result = _drop_shared_links(rows, self.spec)

        self.assertTrue(all(r['has_link'] for r in result))
        self.assertEqual(result[0]['url'], 'https://ex.com/1')

    def test_single_posting_is_not_demoted(self):
        """공고가 하나뿐이면 링크가 하나인 게 당연하다."""
        rows = [row('공고 A', 'https://ex.com/1')]
        self.assertTrue(_drop_shared_links(rows, self.spec)[0]['has_link'])

    def test_demoted_postings_stay_distinct(self):
        """강등된 뒤에도 제목으로 구분돼 한 건으로 합쳐지지 않아야 한다."""
        company = Company.objects.create(code='samsung', name='삼성전자', career_url=self.spec.url)
        rows = _drop_shared_links(
            [row('공고 A', 'https://ex.com/#none'), row('공고 B', 'https://ex.com/#none')], self.spec)
        new, _, _ = services.store_postings(company, rows)
        self.assertEqual(len(new), 2)


class FingerprintTests(TestCase):
    """같은 공고를 다시 수집했을 때 한 건으로 알아보는지.

    상세 링크가 있으면 링크로, 없으면 제목으로 식별한다. 제목이 살짝 바뀌어도 링크가 같으면
    같은 공고여야 하고(수정 반영), 링크를 못 뽑는 사이트에서는 제목이 유일한 단서다.
    """
    def test_link_identifies_posting_when_available(self):
        """링크가 있으면 제목이 바뀌어도 같은 공고로 본다."""
        first = JobPosting.make_fingerprint('https://ex.com/1', '백엔드 개발자', has_link=True)
        second = JobPosting.make_fingerprint('https://ex.com/1', '백엔드 개발자 (경력)', has_link=True)
        self.assertEqual(first, second)

    def test_title_identifies_posting_without_link(self):
        """링크가 없으면 URL이 전부 같으므로 제목으로 구분해야 한다."""
        home = 'https://www.hlklemove.com/recruit/applicant.do'
        first = JobPosting.make_fingerprint(home, '자율주행 SW', has_link=False)
        second = JobPosting.make_fingerprint(home, '영상인식 SW', has_link=False)
        self.assertNotEqual(first, second)


class StorePostingsTests(TestCase):
    """크롤링 결과를 DB 에 반영하는 규칙.

    핵심은 '지우지 않는다' 다 — 목록에서 사라진 공고는 삭제가 아니라 is_open=False 로 닫고
    closed_at 을 찍는다. 다시 나타나면 되살아나야 한다.
    """
    def setUp(self):
        self.company = Company.objects.create(
            code='naver', name='네이버', career_url='https://recruit.navercorp.com/rcrt/list.do')

    def test_first_crawl_creates_all(self):
        new, closed, _ = services.store_postings(self.company, [
            row('백엔드 개발자', 'https://ex.com/1'),
            row('iOS 개발자', 'https://ex.com/2'),
        ])
        self.assertEqual(len(new), 2)
        self.assertEqual(closed, 0)

    def test_same_crawl_twice_creates_nothing(self):
        rows = [row('백엔드 개발자', 'https://ex.com/1')]
        services.store_postings(self.company, rows)
        new, _, _ = services.store_postings(self.company, rows)
        self.assertEqual(new, [])
        self.assertEqual(JobPosting.objects.count(), 1)

    def test_missing_posting_is_closed(self):
        services.store_postings(self.company, [
            row('백엔드 개발자', 'https://ex.com/1'),
            row('iOS 개발자', 'https://ex.com/2'),
        ])
        new, closed, _ = services.store_postings(self.company, [row('백엔드 개발자', 'https://ex.com/1')])

        self.assertEqual(len(new), 0)
        self.assertEqual(closed, 1)
        gone = JobPosting.objects.get(title='iOS 개발자')
        self.assertFalse(gone.is_open)
        self.assertIsNotNone(gone.closed_at)

    def test_reopened_posting_clears_closed_at(self):
        services.store_postings(self.company, [row('백엔드 개발자', 'https://ex.com/1')])
        JobPosting.objects.all().update(is_open=False)
        services.store_postings(self.company, [row('백엔드 개발자', 'https://ex.com/1')])

        posting = JobPosting.objects.get(title='백엔드 개발자')
        self.assertTrue(posting.is_open)
        self.assertIsNone(posting.closed_at)

    def test_postings_without_links_are_not_merged(self):
        """네이버에서 10건이 1건으로 합쳐졌던 버그의 회귀 테스트."""
        home = self.company.career_url
        new, _, _ = services.store_postings(self.company, [
            row('백엔드 개발자', home, has_link=False),
            row('iOS 개발자', home, has_link=False),
            row('데이터 엔지니어', home, has_link=False),
        ])
        self.assertEqual(len(new), 3)
        self.assertEqual(JobPosting.objects.open().count(), 3)

    def test_empty_crawl_does_not_close_everything(self):
        """크롤링이 빈 결과를 주면(셀렉터 깨짐 등) 기존 공고를 마감시키지 않는다."""
        services.store_postings(self.company, [row('백엔드 개발자', 'https://ex.com/1')])
        new, closed, _ = services.store_postings(self.company, [])

        self.assertEqual(closed, 0)
        self.assertTrue(JobPosting.objects.get(title='백엔드 개발자').is_open)


class KeywordMatchingTests(TestCase):
    """키워드가 공고에 걸리는 기준.

    제목과 meta 를 함께 보고, 대소문자는 구분하지 않으며, 여러 키워드 중 하나만 맞아도 걸린다.
    이 판정이 곧 '누구에게 알림이 가는가' 라서 느슨해도 촘촘해도 곤란하다.
    """
    def setUp(self):
        self.company = Company.objects.create(code='naver', name='네이버', career_url='https://ex.com')
        services.store_postings(self.company, [
            row('백엔드 개발자 (Java)', 'https://ex.com/1'),
            row('iOS 개발자', 'https://ex.com/2'),
            row('데이터 엔지니어', 'https://ex.com/3', meta='개발·데이터'),
        ])

    def test_matches_title(self):
        self.assertEqual(JobPosting.objects.open().matching(['백엔드']).count(), 1)

    def test_matching_is_case_insensitive(self):
        self.assertEqual(JobPosting.objects.open().matching(['java']).count(), 1)

    def test_matches_meta(self):
        self.assertEqual(JobPosting.objects.open().matching(['개발·데이터']).count(), 1)

    def test_multiple_keywords_are_or(self):
        self.assertEqual(JobPosting.objects.open().matching(['백엔드', 'ios']).count(), 2)

    def test_no_keywords_matches_nothing(self):
        self.assertEqual(JobPosting.objects.open().matching([]).count(), 0)

    def test_closed_postings_are_excluded(self):
        JobPosting.objects.filter(title='iOS 개발자').update(is_open=False)
        self.assertEqual(JobPosting.objects.open().matching(['ios']).count(), 0)


class SubscriberTests(TestCase):
    """구독자와 키워드의 저장 규칙. 소문자 정규화와 중복 방지가 실제로 먹는지 본다."""
    def test_keywords_are_normalized_to_lowercase(self):
        subscriber, _ = services.get_or_create_subscriber('U1')
        added, existing = services.add_keywords(subscriber, ['Django', 'BACKEND'])
        self.assertEqual(sorted(added), ['backend', 'django'])
        self.assertEqual(existing, [])

    def test_duplicate_keyword_is_reported_not_duplicated(self):
        subscriber, _ = services.get_or_create_subscriber('U1')
        services.add_keywords(subscriber, ['백엔드'])
        added, existing = services.add_keywords(subscriber, ['백엔드'])

        self.assertEqual(added, [])
        self.assertEqual(existing, ['백엔드'])
        self.assertEqual(subscriber.keywords.count(), 1)

    def test_remove_keyword(self):
        subscriber, _ = services.get_or_create_subscriber('U1')
        services.add_keywords(subscriber, ['백엔드', 'django'])
        removed = services.remove_keywords(subscriber, ['DJANGO'])

        self.assertEqual(removed, ['django'])
        self.assertEqual(subscriber.keyword_list(), ['백엔드'])

    def test_channel_id_is_updated(self):
        services.get_or_create_subscriber('U1')
        subscriber, created = services.get_or_create_subscriber('U1', channel_id='D1', display_name='재열')

        self.assertFalse(created)
        self.assertEqual(subscriber.slack_channel_id, 'D1')
        self.assertEqual(subscriber.display_name, '재열')


def legacy(subscriber):
    """가입 시각 제한(notify_from)이 없는, 이 기능 전부터 쓰던 구독자로 만든다. 공고를 먼저 만들고 구독자를 만드는 테스트용."""
    Subscriber.objects.filter(pk=subscriber.pk).update(notify_from=None)
    subscriber.notify_from = None
    return subscriber


class NotificationTests(TestCase):
    """알림 발송 규칙.

    한 번 보낸 공고는 다시 안 보내고(Notification 기록), 알림을 끈 사람은 건너뛰며,
    한 사람 전송이 실패해도 나머지 구독자 처리는 계속돼야 한다.
    """
    def setUp(self):
        self.company = Company.objects.create(code='naver', name='네이버', career_url='https://ex.com')
        services.store_postings(self.company, [
            row('백엔드 개발자', 'https://ex.com/1'),
            row('iOS 개발자', 'https://ex.com/2'),
        ])
        self.subscriber, _ = services.get_or_create_subscriber('U1', channel_id='D1')
        legacy(self.subscriber)
        services.add_keywords(self.subscriber, ['백엔드'])

    def test_only_matching_postings_are_pending(self):
        pending = list(notifications.pending_postings(self.subscriber))
        self.assertEqual([p.title for p in pending], ['백엔드 개발자'])

    def test_subscriber_without_keywords_gets_nothing(self):
        other, _ = services.get_or_create_subscriber('U2')
        self.assertEqual(notifications.pending_postings(other).count(), 0)

    def test_seed_marks_sent_without_sending(self):
        sent = notifications.notify_subscriber(self.subscriber, seed=True)
        self.assertEqual(sent, 0)
        self.assertEqual(notifications.pending_postings(self.subscriber).count(), 0)
        self.assertEqual(Notification.objects.count(), 1)

    def test_posting_is_not_sent_twice(self):
        client = _FakeSlack()
        first = notifications.notify_subscriber(self.subscriber, client=client)
        second = notifications.notify_subscriber(self.subscriber, client=client)

        self.assertEqual(first, 1)
        self.assertEqual(second, 0)
        self.assertEqual(len(client.messages), 1)

    def test_new_matching_posting_is_sent_later(self):
        client = _FakeSlack()
        notifications.notify_subscriber(self.subscriber, client=client)
        services.store_postings(self.company, [
            row('백엔드 개발자', 'https://ex.com/1'),
            row('iOS 개발자', 'https://ex.com/2'),
            row('백엔드 개발자 (신규)', 'https://ex.com/3'),
        ])
        sent = notifications.notify_subscriber(self.subscriber, client=client)

        self.assertEqual(sent, 1)
        self.assertIn('백엔드 개발자 (신규)', client.messages[-1]['text'])

    def test_message_contains_clickable_link(self):
        client = _FakeSlack()
        notifications.notify_subscriber(self.subscriber, client=client)
        self.assertIn('<https://ex.com/1|백엔드 개발자>', client.messages[0]['text'])

    def test_dm_channel_is_used(self):
        client = _FakeSlack()
        notifications.notify_subscriber(self.subscriber, client=client)
        self.assertEqual(client.messages[0]['channel'], 'D1')

    def test_send_failure_does_not_mark_as_sent(self):
        """전송이 실패해도 '보냄'으로 기록하지 않는다 — 발송 대기열에 남아 나중에 다시 보낸다(Outbox)."""
        client = _FakeSlack(fail=True)
        notifications.notify_subscriber(self.subscriber, client=client)

        self.assertEqual(list(Notification.objects.values_list('decision', flat=True)), ['queued'])
        msg = OutboxMessage.objects.get()
        self.assertEqual((msg.status, msg.attempts), ('pending', 1))

    def test_notify_all_skips_disabled_subscribers(self):
        self.subscriber.notify_enabled = False
        self.subscriber.save(update_fields=['notify_enabled'])
        with patch.object(notifications, '_client', return_value=_FakeSlack()):
            summary = notifications.notify_all()
        self.assertEqual(summary, {})


class SlackClientTests(TestCase):
    """슬랙 클라이언트를 만들 때 인증서 번들을 명시하는지.

    cron/launchd 처럼 셸 설정이 없는 환경에서 시스템 인증서를 못 찾아 SSL 검증이 실패한 적이
    있어서, certifi 를 항상 넘기는지 고정해 둔다.
    """
    def test_client_uses_explicit_ca_bundle(self):
        """macOS 파이썬은 시스템 인증서를 못 찾아 슬랙 전송이 SSL 오류로 실패한다.

        certifi CA 번들을 명시하지 않으면 launchd/cron 에서 알림이 조용히 안 나간다.
        실제로 이 문제로 예약 실행이 전송에 실패했었다.
        """
        with override_settings(SLACK_TOKEN='xoxb-test-token'):
            client = notifications._client()
        self.assertIsNotNone(client.ssl, 'WebClient 에 ssl 컨텍스트가 지정돼 있어야 한다')

    def test_missing_token_fails_loudly(self):
        with override_settings(SLACK_TOKEN=''):
            with self.assertRaises(RuntimeError):
                notifications._client()


class SiteSpecTests(TestCase):
    """sites.py 정의 자체의 무결성. 코드 중복이나 별칭 충돌처럼, 기업을 추가하다 실수하기
    쉬운 것들을 잡는다. 사이트에 접속하지 않고 정의만 본다.
    """
    def test_codes_are_unique(self):
        codes = [spec.code for spec in SITES]
        self.assertEqual(len(codes), len(set(codes)))

    def test_lookup_by_code(self):
        self.assertEqual(get_spec('naver').name, '네이버')

    def test_lookup_by_korean_name(self):
        self.assertEqual(get_spec('여기어때').code, 'gcccompany')

    def test_lookup_by_alias(self):
        self.assertEqual(get_spec('hl클레무브').code, 'hl_klemove')
        self.assertEqual(get_spec('올리브영').code, 'oliveyoung')
        self.assertEqual(get_spec('CJ올리브영').code, 'oliveyoung')
        self.assertEqual(get_spec('토스').code, 'toss')
        self.assertEqual(get_spec('비바리퍼블리카').code, 'toss')

    def test_unknown_returns_none(self):
        self.assertIsNone(get_spec('없는회사'))
        self.assertIsNone(get_spec(''))

    def test_link_template_present_when_pattern_used(self):
        """link_pattern 만 있고 template 이 없으면 링크를 못 만든다."""
        for spec in SITES:
            if spec.link_pattern:
                self.assertIsNotNone(spec.link_template, f'{spec.code}: link_template 누락')


class CompanyStateTests(TestCase):
    """Company.state — 불 값 세 개의 8가지 조합이 네 가지 상태 이름으로 정리되는지."""

    def test_all_eight_combinations(self):
        expected = {
            # (is_active, paused, last_crawl_ok): state
            (True, False, True): 'ok',
            (True, False, False): 'failing',
            (True, True, True): 'paused',
            (True, True, False): 'paused',      # 멈춰 둔 기업은 마지막 실패보다 "멈춤" 이 먼저다
            (False, False, True): 'retired',
            (False, False, False): 'retired',
            (False, True, True): 'retired',     # 코드에서 빠졌으면 일시 중지 여부는 의미가 없다
            (False, True, False): 'retired',
        }
        for (active, paused, ok), state in expected.items():
            company = Company(code='x', name='x', is_active=active, paused=paused, last_crawl_ok=ok)
            self.assertEqual(company.state, state, (active, paused, ok))
        self.assertEqual(set(expected.values()), set(Company.STATE_LABELS))

    def test_state_is_not_a_column(self):
        """저장하는 칸이 아니다 — 원래 값이 바뀌면 바로 따라 바뀐다."""
        company = Company.objects.create(code='naver', name='네이버', career_url='https://ex.com')
        self.assertEqual(company.state, 'ok')
        Company.objects.filter(pk=company.pk).update(last_crawl_ok=False)
        company.refresh_from_db()
        self.assertEqual(company.state, 'failing')
        self.assertNotIn('state', [f.name for f in Company._meta.get_fields()])


class ApiTests(TestCase):
    """슬랙봇이 호출하는 API 의 응답 모양과 인증(X-API-Key)."""
    def setUp(self):
        self.company = Company.objects.create(code='naver', name='네이버', career_url='https://ex.com')
        services.store_postings(self.company, [row('백엔드 개발자', 'https://ex.com/1')])

    def test_company_list(self):
        response = self.client.get('/api/companies/')
        self.assertEqual(response.status_code, 200)
        # state 는 추가된 값이다. 예전 칸(is_active, last_crawl_ok)도 그대로 나와야 한다
        first = response.json()[0]
        self.assertEqual(first['state'], 'ok')
        self.assertIn('is_active', first)
        self.assertIn('last_crawl_ok', first)

    def test_company_postings_include_url(self):
        response = self.client.get('/api/naver/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['results'][0]['url'], 'https://ex.com/1')

    def test_unknown_company_returns_404(self):
        self.assertEqual(self.client.get('/api/없는회사/').status_code, 404)

    def test_korean_company_name_in_path(self):
        self.assertEqual(self.client.get('/api/네이버/').status_code, 200)

    def test_keyword_search(self):
        response = self.client.get('/api/postings/?keyword=백엔드')
        self.assertEqual(response.json()['count'], 1)

    def test_add_and_remove_keywords(self):
        added = self.client.post('/api/subscribers/U1/keywords/',
                                 {'keywords': ['백엔드']}, content_type='application/json')
        self.assertEqual(added.json()['added'], ['백엔드'])

        removed = self.client.delete('/api/subscribers/U1/keywords/',
                                     {'keywords': ['백엔드']}, content_type='application/json')
        self.assertEqual(removed.json()['keywords'], [])

    def test_empty_keywords_rejected(self):
        response = self.client.post('/api/subscribers/U1/keywords/',
                                    {'keywords': []}, content_type='application/json')
        self.assertEqual(response.status_code, 400)

    def test_matches_endpoint(self):
        self.client.post('/api/subscribers/U1/keywords/',
                         {'keywords': ['백엔드']}, content_type='application/json')
        response = self.client.get('/api/subscribers/U1/matches/')
        self.assertEqual(response.json()['count'], 1)

    def test_legacy_path_still_works(self):
        self.assertEqual(self.client.get('/Crawling_App/naver/').status_code, 200)


class AdminOpsTests(TestCase):
    """관리자 화면의 운영 동작: 일시 중지, 즉시 크롤링, 포털 상태."""

    def setUp(self):
        from django.contrib.auth import get_user_model
        self.admin = get_user_model().objects.create_superuser('admin', 'a@b.c', 'pw')
        self.client.force_login(self.admin)

    def _fake_result(self, code):
        company, _ = Company.objects.get_or_create(code=code, defaults={'name': code, 'career_url': 'https://ex.com'})
        return {'company': company, 'ok': True, 'error': '', 'total': 0, 'new': [], 'closed': 0}

    def test_crawl_jobs_skips_paused_companies(self):
        from django.core.management import call_command
        services.sync_companies()
        Company.objects.filter(code='naver').update(paused=True)
        with patch('Crawling_App.services.crawl_company', side_effect=self._fake_result) as crawl:
            call_command('crawl_jobs', verbosity=0)
        crawled = {call.args[0] for call in crawl.call_args_list}
        self.assertNotIn('naver', crawled)
        self.assertIn('kakao', crawled)

    def test_explicit_company_ignores_pause(self):
        from django.core.management import call_command
        services.sync_companies()
        Company.objects.filter(code='naver').update(paused=True)
        with patch('Crawling_App.services.crawl_company', side_effect=self._fake_result) as crawl:
            call_command('crawl_jobs', company=['naver'], verbosity=0)
        self.assertEqual([c.args[0] for c in crawl.call_args_list], ['naver'])

    def test_sync_companies_keeps_pause(self):
        services.sync_companies()
        Company.objects.filter(code='naver').update(paused=True)
        services.sync_companies()
        self.assertTrue(Company.objects.get(code='naver').paused)

    def test_crawl_now_action_spawns_background_process(self):
        services.sync_companies()
        ids = list(Company.objects.filter(code__in=['naver', 'kakao']).values_list('pk', flat=True))
        with patch('Crawling_App.admin.subprocess.Popen') as popen:
            response = self.client.post('/admin/Crawling_App/company/',
                                        {'action': 'crawl_now', '_selected_action': ids}, follow=True)
        self.assertEqual(response.status_code, 200)
        popen.assert_called_once()
        cmd = popen.call_args.args[0]
        self.assertIn('crawl_jobs', cmd)
        self.assertIn('--notify', cmd)
        self.assertEqual(cmd.count('-c'), 2)

    def test_portal_status_requires_staff(self):
        self.client.logout()
        response = self.client.get('/admin/status.json')
        self.assertEqual(response.status_code, 302)

    def test_portal_status_summarises(self):
        company = Company.objects.create(code='naver', name='네이버', career_url='https://ex.com')
        services.store_postings(company, [row('백엔드 개발자', 'https://ex.com/1')])
        subscriber, _ = services.get_or_create_subscriber('U1')
        services.add_keywords(subscriber, ['백엔드'])
        data = self.client.get('/admin/status.json').json()
        self.assertEqual(data['totals']['open_postings'], 1)
        self.assertEqual(data['companies'][0]['open_count'], 1)
        self.assertEqual(data['companies'][0]['state'], 'ok')
        self.assertEqual(data['subscribers'][0]['keywords'], ['백엔드'])
        self.assertIn('socket_ready', data['llm_gateway'])

    def test_admin_changelists_render(self):
        services.sync_companies()
        for path in ['/admin/', '/admin/Crawling_App/company/', '/admin/Crawling_App/jobposting/',
                     '/admin/Crawling_App/subscriber/', '/admin/Crawling_App/keyword/',
                     '/admin/Crawling_App/notification/', '/admin/Crawling_App/crawlrequest/']:
            self.assertEqual(self.client.get(path).status_code, 200, path)

    def test_admin_ui_pills_filters_and_stylesheet_order(self):
        """테마 CSS 가 responsive.css 뒤에 실리고, 데이터가 있는 모든 목록이 알약 배지·필터 칩으로 그려지는지."""
        import re
        from .models import CrawlRequest

        services.sync_companies()
        naver = Company.objects.get(code='naver')
        Company.objects.filter(code='kakao').update(last_crawl_ok=False, last_crawl_error='셀렉터 불일치')
        new_posts, _, _ = services.store_postings(naver, [row('백엔드 개발자', 'https://ex.com/1')])
        sub, _ = services.get_or_create_subscriber('U1', display_name='재열')
        services.add_keywords(sub, ['백엔드'])
        Notification.objects.create(subscriber=sub, posting=new_posts[0])
        CrawlRequest.objects.create(requester=sub, company_name='토스', url='https://toss.im/career', note='추가 요청')

        for path in ['/admin/Crawling_App/company/', '/admin/Crawling_App/jobposting/',
                     '/admin/Crawling_App/subscriber/', '/admin/Crawling_App/keyword/',
                     '/admin/Crawling_App/notification/', '/admin/Crawling_App/crawlrequest/']:
            res = self.client.get(path)
            self.assertEqual(res.status_code, 200, path)
            html = res.content.decode()
            # admin-theme.css 가 responsive.css 보다 뒤에 와야 모바일 스타일이 덮이지 않는다
            self.assertGreater(html.index('admin-theme.css'), html.index('responsive.css'), path)
            # 중첩 <a> 태그 방지
            self.assertIsNone(re.search(r'<a\b[^>]*>(?:(?!</a).)*<a\b', html, re.S), path)

        company_html = self.client.get('/admin/Crawling_App/company/').content.decode()
        self.assertIn('jerry-pill ok', company_html)
        self.assertIn('jerry-pill bad', company_html)
        self.assertIn('jerry-fchip', company_html)


@override_settings(TRUST_PROXY_ADMIN_HEADER=True)
class TrustedAdminHeaderTests(TestCase):
    """/admin/ 자동 로그인(proxyauth.py). Caddy 가 슬랙 로그인 확인 뒤 붙이는 헤더로만, 좁은 조건에서만 로그인한다."""

    JERRY = {'HTTP_X_REMOTE_USER': 'jerry', 'HTTP_X_USER_ADMIN': 'true'}

    def setUp(self):
        from django.contrib.auth import get_user_model
        self.User = get_user_model()
        self.jerry = self.User.objects.create_superuser('jerry', 'j@b.c', 'pw')

    def logged_in_as(self):
        from django.contrib.auth import SESSION_KEY
        uid = self.client.session.get(SESSION_KEY)
        return self.User.objects.get(pk=uid).username if uid else None

    def test_admin_header_logs_in_without_password(self):
        response = self.client.get('/admin/', **self.JERRY)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.logged_in_as(), 'jerry')

    def test_login_page_redirects_into_admin(self):
        response = self.client.get('/admin/login/?next=/admin/', **self.JERRY)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.logged_in_as(), 'jerry')

    def test_without_headers_shows_password_login(self):
        response = self.client.get('/admin/')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/admin/login/', response['Location'])
        self.assertIsNone(self.logged_in_as())

    def test_admin_flag_must_be_exactly_true(self):
        for flag in ('false', 'True', '1', ''):
            response = self.client.get('/admin/', HTTP_X_REMOTE_USER='jerry', HTTP_X_USER_ADMIN=flag)
            self.assertEqual(response.status_code, 302, flag)
            self.assertIsNone(self.logged_in_as(), flag)

    def test_unknown_user_is_not_created(self):
        response = self.client.get('/admin/', HTTP_X_REMOTE_USER='user-2', HTTP_X_USER_ADMIN='true')
        self.assertEqual(response.status_code, 302)
        self.assertFalse(self.User.objects.filter(username='user-2').exists())
        self.assertIsNone(self.logged_in_as())

    def test_non_staff_or_inactive_account_is_refused(self):
        self.User.objects.create_user('friend', 'f@b.c', 'pw')
        self.User.objects.create_superuser('gone', 'g@b.c', 'pw', is_active=False)
        for name in ('friend', 'gone'):
            response = self.client.get('/admin/', HTTP_X_REMOTE_USER=name, HTTP_X_USER_ADMIN='true')
            self.assertEqual(response.status_code, 302, name)
            self.assertIsNone(self.logged_in_as(), name)

    def test_only_admin_paths(self):
        self.client.get('/api/jobs/', **self.JERRY)
        self.assertIsNone(self.logged_in_as())

    def test_post_does_not_log_in(self):
        """로그인하면 CSRF 토큰이 바뀌어 진행 중이던 폼 제출이 깨진다. 로그인은 GET 에서만."""
        response = self.client.post('/admin/Crawling_App/company/', {}, **self.JERRY)
        self.assertEqual(response.status_code, 302)
        self.assertIsNone(self.logged_in_as())

    def test_same_user_keeps_session(self):
        self.client.get('/admin/', **self.JERRY)
        key = self.client.session.session_key
        self.client.get('/admin/', **self.JERRY)
        self.assertEqual(self.client.session.session_key, key)

    @override_settings(TRUST_PROXY_ADMIN_HEADER=False)
    def test_switch_off_ignores_headers(self):
        response = self.client.get('/admin/', **self.JERRY)
        self.assertEqual(response.status_code, 302)
        self.assertIsNone(self.logged_in_as())


class CrawlRequestUrlTests(TestCase):
    """크롤링 요청의 url 은 http(s) 만 받는다(S-3). 관리자 화면에서 눌리는 링크가 되기 때문."""

    def setUp(self):
        self.sub = Subscriber.objects.create(slack_user_id='U_REQ')

    def test_javascript_url_is_rejected(self):
        for bad in ('javascript:alert(1)', 'JavaScript:alert(1)', 'data:text/html,x', 'ftp://x.com/a', 'x' * 10):
            with self.assertRaises(ValueError, msg=bad):
                services.create_crawl_request(self.sub, '회사', bad)
        self.assertEqual(CrawlRequest.objects.count(), 0)

    def test_http_url_is_accepted(self):
        req = services.create_crawl_request(self.sub, '회사', ' https://careers.example.com/jobs ')
        self.assertEqual(req.url, 'https://careers.example.com/jobs')

    def test_too_long_url_is_400_not_500(self):
        with self.assertRaises(ValueError):
            services.create_crawl_request(self.sub, '회사', 'https://x.com/' + 'a' * 1000)


class CrawlRobustnessTests(TestCase):
    """한 기업의 이상(긴 제목, 덜 읽힌 페이지, 크롬 기동 실패)이 배치 전체·공고 상태를 망치지 않는다(B-6)."""

    def setUp(self):
        self.company = Company.objects.create(code='naver', name='네이버', career_url='https://ex.com/')

    def test_very_long_title_is_truncated_not_crashing(self):
        new, _, _ = services.store_postings(self.company, [row('가' * 900, 'https://ex.com/1')])
        self.assertEqual(len(new[0].title), 500)

    def test_sudden_mass_drop_holds_closing_once(self):
        services.store_postings(self.company, [row(f'공고 {i}', f'https://ex.com/{i}') for i in range(10)])
        _, closed, held = services.store_postings(self.company, [row('공고 0', 'https://ex.com/0')])
        self.assertEqual(closed, 0)
        self.assertTrue(held.startswith(services.SUSPICIOUS_MARK))
        self.assertEqual(JobPosting.objects.filter(company=self.company, is_open=True).count(), 10)
        # 다음 실행에서도 똑같이 적으면 진짜로 줄어든 것 → 마감
        self.company.last_crawl_error = held
        _, closed, held = services.store_postings(self.company, [row('공고 0', 'https://ex.com/0')])
        self.assertEqual((closed, held), (9, ''))

    def test_chrome_start_failure_is_one_company_failure(self):
        from selenium.common.exceptions import SessionNotCreatedException
        # 크롬으로만 긁는 기업(카카오)으로 시험한다. 네이버는 경량 수집(HTTP)이 먼저라 크롬까지 안 간다.
        with patch('Crawling_App.crawler.build_driver', side_effect=SessionNotCreatedException('no chrome')):
            result = services.crawl_company('kakao')
        self.assertFalse(result['ok'])
        self.assertFalse(Company.objects.get(code='kakao').last_crawl_ok)

    def test_unexpected_store_error_is_one_company_failure(self):
        with patch.object(services, 'crawl', return_value=[row('a', 'https://ex.com/a')]), \
             patch.object(services, 'store_postings', side_effect=RuntimeError('db')):
            result = services.crawl_company('naver')
        self.assertFalse(result['ok'])


class AdminFlagSourceTests(TestCase):
    """서버에서는 관리자 여부를 쿠키가 아니라 Caddy 가 넣은 X-User-Admin(DB 값)으로 본다(S-7)."""

    def test_header_wins_over_cookie_on_server(self):
        from django.test import RequestFactory
        from . import webauth
        rf = RequestFactory()
        with override_settings(TRUST_PROXY_ADMIN_HEADER=True), \
             patch.object(webauth, '_unsign', return_value={'admin': True, 'sub': 'U1'}):
            self.assertFalse(webauth.current_is_admin(rf.get('/api/jobs/me/')))
            self.assertTrue(webauth.current_is_admin(rf.get('/api/jobs/me/', HTTP_X_USER_ADMIN='true')))


@override_settings(LLM_OWNER_SLACK_IDS={'U1'})
class LlmFilteringTests(TestCase):
    """2차 호스트 LLM 게이트웨이(Unix 소켓) 판정·요약 및 DB 기록 검증."""

    def setUp(self):
        self.company = Company.objects.create(code='naver', name='네이버', career_url='https://ex.com/list')
        services.store_postings(self.company, [
            row('백엔드 서버 개발자', 'https://ex.com/jobs/1', meta='경력'),
            row('IDC Server 장비 점검 기사', 'https://ex.com/jobs/2', meta='경력'),
        ])
        self.subscriber, _ = services.get_or_create_subscriber('U1', channel_id='D1')
        legacy(self.subscriber)
        self.subscriber.filter_prompt = '소프트웨어 백엔드 개발만, 물리 장비 관리 제외'
        self.subscriber.save(update_fields=['filter_prompt'])
        services.add_keywords(self.subscriber, ['백엔드', 'server'])

    def test_unix_socket_pass_and_reject_updates_db_and_formats_dm(self):
        import json
        import os
        import socket
        import tempfile
        import threading

        received_payloads = []

        with tempfile.TemporaryDirectory() as tmp:
            sock_path = os.path.join(tmp, 'llm.sock')
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(sock_path)
            srv.listen(4)

            def serve():
                for _ in range(4):
                    conn, _ = srv.accept()
                    with conn:
                        line = conn.makefile('r', encoding='utf-8').readline()
                        req = json.loads(line)
                        received_payloads.append(req)
                        if req['kind'] == 'job_extract':      # 공고 공통 분석(공고당 1번)
                            backend = 'IDC' not in req['title']
                            resp = {'ok': True, 'job_family': 'backend' if backend else 'other',
                                    'career_min': 3 if backend else None, 'career_max': None,
                                    'employment_type': 'fulltime',
                                    'summary': '대규모 백엔드 API 서버 설계 및 개발' if backend else 'IDC 물리 랙 장비 점검',
                                    'tech_stack': 'Kotlin, Spring Boot' if backend else '', 'model': 'claude/sonnet'}
                        elif 'IDC' in req['title']:
                            resp = {
                                'ok': True,
                                'match': False,
                                'summary': 'IDC 물리 랙 장비 점검',
                                'tech_stack': '',
                                'reason': '소프트웨어 개발이 아닌 물리 장비 관리 직무',
                                'model': 'claude/sonnet',
                            }
                        else:
                            resp = {
                                'ok': True,
                                'match': True,
                                'summary': '(판정 요약 — 공통 분석 요약을 덮어쓰지 않아야 한다)',
                                'tech_stack': '',
                                'reason': '백엔드 경력 조건 일치',
                                'model': 'claude/sonnet',
                            }
                        conn.sendall(json.dumps(resp, ensure_ascii=False).encode('utf-8') + b'\n')
                srv.close()

            t = threading.Thread(target=serve, daemon=True)
            t.start()

            client = _FakeSlack()
            with override_settings(LLM_GATEWAY_SOCKET=sock_path), \
                 patch('Crawling_App.crawler.fetch_posting_details', return_value=2):
                sent = notifications.notify_subscriber(self.subscriber, client=client)
            t.join(timeout=3)

        self.assertEqual(sent, 1)
        self.assertEqual(len(received_payloads), 4)
        self.assertEqual(sorted(p['kind'] for p in received_payloads), ['job_extract'] * 2 + ['job_filter'] * 2)
        self.assertEqual(len(client.messages), 1)
        dm_text = client.messages[0]['text']
        self.assertIn('백엔드 서버 개발자', dm_text)
        self.assertNotIn('IDC Server 장비 점검 기사', dm_text)
        self.assertIn('대규모 백엔드 API 서버 설계 및 개발', dm_text)
        self.assertIn('`Kotlin, Spring Boot`', dm_text)

        # DB 에 통과 1건(sent)과 제외 1건(filtered)이 모두 기록되어 다음 실행 때 재판정되지 않는다
        self.assertEqual(Notification.objects.filter(decision='sent').count(), 1)
        self.assertEqual(Notification.objects.filter(decision='filtered').count(), 1)
        self.assertEqual(notifications.pending_postings(self.subscriber).count(), 0)

        passed_posting = JobPosting.objects.get(title='백엔드 서버 개발자')
        self.assertEqual(passed_posting.llm_summary, '대규모 백엔드 API 서버 설계 및 개발')
        self.assertEqual(passed_posting.llm_stack, 'Kotlin, Spring Boot')
        self.assertEqual((passed_posting.job_family, passed_posting.career_min, passed_posting.analysis_state),
                         ('backend', 3, 'done'))

    def test_all_filtered_sends_no_slack_message(self):
        client = _FakeSlack()
        verdict = {'match': False, 'summary': '영업 직무', 'tech_stack': '', 'reason': '비개발 직군', 'model': 'claude/sonnet'}
        with override_settings(LLM_GATEWAY_SOCKET='/tmp/fake.sock'), \
             patch('Crawling_App.crawler.fetch_posting_details', return_value=0), \
             patch('Crawling_App.llm_client.evaluate_posting', return_value=verdict):
            sent = notifications.notify_subscriber(self.subscriber, client=client)

        self.assertEqual(sent, 0)
        self.assertEqual(client.messages, [])
        self.assertEqual(Notification.objects.filter(decision='filtered').count(), 2)
        self.assertEqual(notifications.pending_postings(self.subscriber).count(), 0)

    def test_gateway_failure_falls_back_to_first_stage_matches(self):
        from .llm_client import LlmGatewayError

        client = _FakeSlack()
        err = LlmGatewayError('일일 한도 초과', error_code='quota_exceeded')
        with override_settings(LLM_GATEWAY_SOCKET='/tmp/fake.sock'), \
             patch('Crawling_App.crawler.fetch_posting_details', return_value=0), \
             patch('Crawling_App.llm_client.evaluate_posting', side_effect=err) as eval_mock:
            sent = notifications.notify_subscriber(self.subscriber, client=client)

        # 첫 건에서 quota_exceeded 를 만나면 회로가 열려 나머지는 소켓 재호출 없이 1차 매칭으로 발송된다
        self.assertEqual(sent, 2)
        self.assertEqual(eval_mock.call_count, 1)
        self.assertEqual(Notification.objects.filter(decision='sent').count(), 2)

    def test_subscriber_can_disable_llm_filter(self):
        self.subscriber.llm_filter_enabled = False
        self.subscriber.save(update_fields=['llm_filter_enabled'])
        client = _FakeSlack()
        with override_settings(LLM_GATEWAY_SOCKET='/tmp/fake.sock'), \
             patch('Crawling_App.crawler.fetch_posting_details', return_value=0), \
             patch('Crawling_App.llm_client.evaluate_posting') as eval_mock:
            sent = notifications.notify_subscriber(self.subscriber, client=client)

        self.assertEqual(sent, 2)
        eval_mock.assert_not_called()


class DetailFetchTests(TestCase):
    """상세 페이지 본문 수집은 진짜 상세 링크가 있고 아직 본문이 비어 있는 공고에만 동작한다."""

    def test_skips_list_url_and_already_fetched_postings(self):
        from . import crawler

        company = Company.objects.create(code='samsung', name='삼성전자', career_url='https://ex.com/list')
        p_modal, p_detail, p_cached = services.store_postings(company, [
            row('모달형 공고', 'https://ex.com/list', has_link=False),
            row('상세링크 공고', 'https://ex.com/view/10', has_link=True),
            row('이미 본문 있는 공고', 'https://ex.com/view/20', has_link=True),
        ])[0]
        p_cached.jd_text = '기존 본문'
        p_cached.save(update_fields=['jd_text'])

        class _FakeDriver:
            def __init__(self):
                self.visited = []
                self.current_url = ''

            def set_page_load_timeout(self, _):
                pass

            def get(self, url):
                self.visited.append(url)
                self.current_url = url

            def execute_script(self, _):
                return '  담당 업무\n\n\nSpring Boot 기반 백엔드 개발  '

            def quit(self):
                pass

        fake_drv = _FakeDriver()
        with patch('Crawling_App.crawler.build_driver', return_value=fake_drv), \
             patch('Crawling_App.crawler._resolves_to_public_ip', return_value=True), \
             patch('Crawling_App.crawler.DETAIL_RENDER_PAUSE', 0):
            fetched = crawler.fetch_posting_details([p_modal, p_detail, p_cached])

        self.assertEqual(fetched, 1)
        self.assertEqual(fake_drv.visited, ['https://ex.com/view/10'])
        p_detail.refresh_from_db()
        self.assertEqual(p_detail.jd_text, '담당 업무\nSpring Boot 기반 백엔드 개발')


class WebLlmApiTests(TestCase):
    """웹 화면용 LLM 필터 설정(/api/jobs/llm-filter/) 및 판정 내역(/api/jobs/decisions/) 검증."""

    def setUp(self):
        self.company = Company.objects.create(code='naver', name='네이버', career_url='https://ex.com')
        self.posting = services.store_postings(self.company, [row('백엔드 개발자', 'https://ex.com/1')])[0][0]
        self.sub, _ = services.get_or_create_subscriber('U1')

    def test_update_llm_filter_and_read_decisions(self):
        with patch('Crawling_App.webauth.current_slack_user_id', return_value='U1'), \
             override_settings(LLM_GATEWAY_SOCKET='/run-llm/llm.sock'):
            res = self.client.post(
                '/api/jobs/llm-filter/',
                {'enabled': True, 'filterPrompt': '백엔드 경력 3년 이상, 인턴 제외'},
                content_type='application/json',
            )
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json()['filterPrompt'], '백엔드 경력 3년 이상, 인턴 제외')

            me = self.client.get('/api/jobs/me/').json()
            self.assertTrue(me['llmFilterEnabled'])
            self.assertTrue(me['llmGatewayConfigured'])
            self.assertEqual(me['filterPrompt'], '백엔드 경력 3년 이상, 인턴 제외')

            Notification.objects.create(
                subscriber=self.sub, posting=self.posting,
                decision='filtered', reason='신입 전형 공고로 제외',
            )
            decisions = self.client.get('/api/jobs/decisions/?decision=filtered').json()
            self.assertEqual(len(decisions['items']), 1)
            self.assertEqual(decisions['items'][0]['reason'], '신입 전형 공고로 제외')
            self.assertEqual(decisions['items'][0]['decisionLabel'], 'LLM 제외')


class _RedirectingDriver:
    """상세 수집용 크롬 대역. redirects 에 적은 주소로 '도착'한 것처럼 current_url 을 바꾼다."""

    def __init__(self, redirects=None):
        self.visited = []
        self.current_url = ''
        self.redirects = redirects or {}

    def set_page_load_timeout(self, _):
        pass

    def get(self, url):
        self.visited.append(url)
        self.current_url = self.redirects.get(url, url)

    def execute_script(self, _):
        return '내부 서비스 응답 본문'

    def quit(self):
        pass


class DetailUrlSafetyTests(TestCase):
    """상세 페이지는 그 회사 채용 호스트·기본 포트·공인 IP 로만 연다 (내부망·메타데이터 차단)."""

    def setUp(self):
        self.company = Company.objects.create(code='naver', name='네이버',
                                              career_url='https://recruit.navercorp.com/rcrt/list.do')
        self.allowed = {'recruit.navercorp.com'}

    def test_rejects_other_hosts_internal_names_ip_literals_and_odd_ports(self):
        from .crawler import _safe_detail_url

        with patch('Crawling_App.crawler._resolves_to_public_ip', return_value=True):
            self.assertTrue(_safe_detail_url('https://recruit.navercorp.com/rcrt/view.do?annoId=1', self.allowed))
            self.assertTrue(_safe_detail_url('https://RECRUIT.navercorp.com./view', self.allowed))
            for bad in [
                'https://evil.example.com/view',             # 다른 도메인
                'http://finance-api:8000/api/admin/users',   # 내부 서비스 이름
                'http://169.254.169.254/latest/meta-data/',  # 클라우드 메타데이터 (IP 직접)
                'http://127.0.0.1/',                          # 루프백
                'https://recruit.navercorp.com:8443/view',   # 기본 포트가 아님
                'https://recruit.navercorp.com:abc/view',    # 포트 자리가 숫자가 아님
                'file:///etc/passwd',
                'javascript:alert(1)',
                'https://user@evil.example.com/recruit.navercorp.com',
            ]:
                self.assertFalse(_safe_detail_url(bad, self.allowed), bad)

    def test_rejects_hosts_resolving_to_private_or_link_local_ips(self):
        from .crawler import _resolves_to_public_ip

        def fake_getaddrinfo(ips):
            return lambda host, port: [(2, 1, 6, '', (ip, 0)) for ip in ips]

        with patch('Crawling_App.crawler.socket.getaddrinfo', fake_getaddrinfo(['223.130.200.104'])):
            self.assertTrue(_resolves_to_public_ip('recruit.navercorp.com'))
        for ips in (['10.0.0.5'], ['169.254.169.254'], ['172.18.0.3'], ['223.130.200.104', '127.0.0.1'], ['::1']):
            with patch('Crawling_App.crawler.socket.getaddrinfo', fake_getaddrinfo(ips)):
                self.assertFalse(_resolves_to_public_ip('recruit.navercorp.com'), ips)
        with patch('Crawling_App.crawler.socket.getaddrinfo', side_effect=OSError('NXDOMAIN')):
            self.assertFalse(_resolves_to_public_ip('nowhere.invalid'))

    def test_site_spec_detail_hosts_extend_allowed_hosts(self):
        from .crawler import _allowed_detail_hosts

        hl = Company.objects.create(code='hl_klemove', name='HL클레무브',
                                    career_url='https://www.hlklemove.com/recruit/applicant.do')
        hosts = _allowed_detail_hosts(hl)
        self.assertIn('www.hlklemove.com', hosts)
        self.assertIn('recruit.hlklemove.com', hosts)
        self.assertIn('hlcompany.recruiter.co.kr', hosts)
        self.assertEqual(_allowed_detail_hosts(self.company), {'recruit.navercorp.com'})

    def test_fetch_skips_disallowed_links_and_discards_redirect_to_internal(self):
        from . import crawler

        p_ok, p_evil, p_redirect = services.store_postings(self.company, [
            row('정상 상세', 'https://recruit.navercorp.com/view/1'),
            row('내부망 링크', 'http://finance-api:8000/api/admin/users'),
            row('리다이렉트', 'https://recruit.navercorp.com/view/3'),
        ])[0]
        drv = _RedirectingDriver({'https://recruit.navercorp.com/view/3': 'http://169.254.169.254/latest/meta-data/'})
        with patch('Crawling_App.crawler.build_driver', return_value=drv), \
             patch('Crawling_App.crawler._resolves_to_public_ip', return_value=True), \
             patch('Crawling_App.crawler.DETAIL_RENDER_PAUSE', 0):
            fetched = crawler.fetch_posting_details([p_ok, p_evil, p_redirect])

        self.assertEqual(fetched, 1)
        self.assertNotIn('http://finance-api:8000/api/admin/users', drv.visited)  # 아예 열지 않음
        p_ok.refresh_from_db()
        p_redirect.refresh_from_db()
        self.assertEqual(p_ok.jd_text, '내부 서비스 응답 본문')
        self.assertEqual(p_redirect.jd_text, '')  # 허용 밖에 도착한 페이지 본문은 버림

    def test_no_browser_when_every_link_is_disallowed(self):
        from . import crawler

        (p_evil,) = services.store_postings(self.company, [row('외부', 'https://evil.example.com/view/9')])[0]
        with patch('Crawling_App.crawler.build_driver') as build:
            self.assertEqual(crawler.fetch_posting_details([p_evil]), 0)
        build.assert_not_called()


class LlmClientErrorCodeTests(TestCase):
    """게이트웨이 통신 실패를 '연결 안 됨(socket_error)' 과 '느림(timeout)' 으로 나눠 돌려준다."""

    def _posting(self):
        company = Company.objects.create(code='naver', name='네이버', career_url='https://ex.com/list')
        return services.store_postings(company, [row('백엔드 개발자', 'https://ex.com/1')])[0][0]

    def test_missing_socket_is_socket_error(self):
        import tempfile

        from .llm_client import LlmGatewayError, evaluate_posting

        path = tempfile.mktemp(suffix='.sock')  # 만들지 않은 경로
        with override_settings(LLM_GATEWAY_SOCKET=path):
            with self.assertRaises(LlmGatewayError) as ctx:
                evaluate_posting(self._posting(), ['백엔드'])
        self.assertEqual(ctx.exception.error_code, 'socket_error')

    def test_slow_gateway_is_timeout_not_socket_error(self):
        import os
        import socket
        import tempfile
        import threading

        from .llm_client import LlmGatewayError, evaluate_posting

        path = os.path.join(tempfile.mkdtemp(prefix='jbgw'), 'gw.sock')
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(path)
        srv.listen(1)
        release = threading.Event()

        def slow_server():
            conn, _ = srv.accept()
            with conn:
                conn.recv(65536)
                release.wait(5)  # 답하지 않고 붙잡고 있다

        t = threading.Thread(target=slow_server, daemon=True)
        t.start()
        try:
            with override_settings(LLM_GATEWAY_SOCKET=path):
                with self.assertRaises(LlmGatewayError) as ctx:
                    evaluate_posting(self._posting(), ['백엔드'], timeout=0.3)
            self.assertEqual(ctx.exception.error_code, 'timeout')
        finally:
            release.set()
            t.join(2)
            srv.close()


@override_settings(LLM_OWNER_SLACK_IDS={'U1'})
class LlmFallbackPolicyTests(TestCase):
    """느림(timeout)은 한 번은 넘어가고, 연달아 느리거나 연결이 안 되면 남은 공고는 부르지 않는다."""

    def setUp(self):
        self.company = Company.objects.create(code='naver', name='네이버', career_url='https://ex.com/list')
        services.store_postings(self.company, [
            row('백엔드 개발자 A', 'https://ex.com/jobs/1'),
            row('백엔드 개발자 B', 'https://ex.com/jobs/2'),
            row('백엔드 개발자 C', 'https://ex.com/jobs/3'),
        ])
        self.subscriber, _ = services.get_or_create_subscriber('U1', channel_id='D1')
        legacy(self.subscriber)
        services.add_keywords(self.subscriber, ['백엔드'])
        self.ok = {'match': True, 'summary': '', 'tech_stack': '', 'reason': '조건 부합', 'model': 'claude/sonnet'}

    def _run(self, side_effect):
        client = _FakeSlack()
        with override_settings(LLM_GATEWAY_SOCKET='/tmp/fake.sock'), \
             patch('Crawling_App.crawler.fetch_posting_details', return_value=0), \
             patch('Crawling_App.llm_client.evaluate_posting', side_effect=side_effect) as eval_mock:
            sent = notifications.notify_subscriber(self.subscriber, client=client)
        reasons = sorted(Notification.objects.filter(decision='sent').values_list('reason', flat=True))
        return sent, eval_mock.call_count, reasons

    def test_single_timeout_keeps_judging_next_postings(self):
        from .llm_client import LlmGatewayError

        slow = LlmGatewayError('게이트웨이 응답 시간 초과(100초)', error_code='timeout')
        sent, calls, reasons = self._run([slow, self.ok, self.ok])
        self.assertEqual((sent, calls), (3, 3))
        self.assertIn('LLM 미판정(폴백): 응답 시간 초과', reasons)

    def test_two_consecutive_timeouts_stop_calling(self):
        from .llm_client import LlmGatewayError

        slow = LlmGatewayError('게이트웨이 응답 시간 초과(100초)', error_code='timeout')
        sent, calls, reasons = self._run([slow, slow, self.ok])
        self.assertEqual((sent, calls), (3, 2))
        self.assertEqual(reasons.count('LLM 미판정(폴백): 응답 시간 초과'), 3)   # 멈춘 뒤 남은 공고도 같은 사유

    def test_socket_error_stops_immediately_and_hides_raw_error(self):
        from .llm_client import LlmGatewayError

        down = LlmGatewayError("게이트웨이 소켓 연결 실패: [Errno 2] No such file or directory: '/run-llm/llm.sock'",
                               error_code='socket_error')
        sent, calls, reasons = self._run([down, self.ok, self.ok])
        self.assertEqual((sent, calls), (3, 1))
        self.assertIn('LLM 미판정(폴백): 게이트웨이 연결 안 됨', reasons)
        self.assertFalse(any('/run-llm' in r or 'Errno' in r for r in reasons))


@override_settings(LLM_GATEWAY_SOCKET='/tmp/fake.sock', LLM_OWNER_SLACK_IDS={'UOWNER'})
class ExternalUserPipelineTests(TestCase):
    """외부 사용자를 받기 위한 알림 구조(개발문서 50): 가입 이후 공고만 · 공고당 1번 분석 · 정형 조건 · 판정 방식."""

    EXTRACT = {'job_family': 'backend', 'career_min': 5, 'career_max': None, 'employment_type': 'fulltime',
               'tech_stack': 'Go', 'summary': '결제 API', 'model': 'claude/sonnet'}

    def setUp(self):
        self.company = Company.objects.create(code='naver', name='네이버', career_url='https://ex.com/list')
        services.store_postings(self.company, [row('백엔드 개발자', 'https://ex.com/jobs/1'),
                                               row('백엔드 QA', 'https://ex.com/jobs/2')])
        self.owner = legacy(services.get_or_create_subscriber('UOWNER')[0])
        self.guest = legacy(services.get_or_create_subscriber('UGUEST')[0])
        for sub in (self.owner, self.guest):
            services.add_keywords(sub, ['백엔드'])

    def _run(self, extract=None, judge=None, dry_run=False):
        """notify_all 을 가짜 게이트웨이로 돌리고 (보낸 수 요약, 분석 mock, 판정 mock) 를 돌려준다."""
        def fake_extract(posting, timeout=None):
            return extract(posting) if callable(extract) else dict(extract or self.EXTRACT)
        ok = {'match': True, 'summary': '', 'tech_stack': '', 'reason': '조건 부합', 'model': 'm'}
        with patch('Crawling_App.notifications._client', return_value=_FakeSlack()), \
             patch('Crawling_App.crawler.fetch_posting_details', return_value=0) as fetch, \
             patch('Crawling_App.llm_client.extract_posting', side_effect=fake_extract) as ex, \
             patch('Crawling_App.llm_client.evaluate_posting', side_effect=judge or (lambda *a, **k: ok)) as ev:
            summary = notifications.notify_all(dry_run=dry_run)
        self.fetch_calls = fetch.call_args_list
        return summary, ex, ev

    def test_new_subscriber_only_gets_postings_after_signup(self):
        newbie, created = services.get_or_create_subscriber('UNEW')
        self.assertTrue(created and newbie.notify_from is not None)
        services.add_keywords(newbie, ['백엔드'])
        self.assertEqual(notifications.pending_postings(newbie).count(), 0)       # 가입 전 공고는 안 보낸다
        services.store_postings(self.company, [row('백엔드 신규', 'https://ex.com/jobs/9')])
        self.assertEqual([p.title for p in notifications.pending_postings(newbie)], ['백엔드 신규'])

    def test_each_posting_analyzed_once_regardless_of_subscribers(self):
        summary, ex, _ = self._run()
        self.assertEqual(ex.call_count, 2)                     # 공고 2건 × 구독자 2명이어도 분석은 2번
        self.assertEqual(len(self.fetch_calls), 1)             # 상세 페이지 수집도 한 번에
        self.assertEqual(summary, {'UOWNER': 2, 'UGUEST': 2})
        self.assertTrue(all(p.analysis_state == 'done' for p in JobPosting.objects.all()))

    def test_structured_prefs_filter_without_llm(self):
        qa = dict(self.EXTRACT, job_family='qa', career_min=0)
        self.guest.pref_job_families = ['backend']
        self.guest.pref_career_years = 2
        self.guest.save()
        summary, _, ev = self._run(extract=lambda p: qa if 'QA' in p.title else dict(self.EXTRACT))
        reasons = dict(Notification.objects.filter(subscriber=self.guest, decision='filtered')
                       .values_list('posting__title', 'reason'))
        self.assertEqual(reasons, {'백엔드 QA': '희망 직군 아님(QA·테스트)', '백엔드 개발자': '경력 5년 이상 요구(내 경력 2년)'})
        self.assertNotIn('UGUEST', summary)
        self.assertTrue(all(c.kwargs.get('byok_user') is None for c in ev.call_args_list))  # 손님은 키가 없어 판정 안 함

    def test_unknown_analysis_passes_prefs(self):
        self.guest.pref_job_families = ['backend']
        self.guest.save()
        blank = {'job_family': '', 'career_min': None, 'career_max': None, 'employment_type': '', 'tech_stack': '', 'summary': ''}
        summary, _, _ = self._run(extract=blank)
        self.assertEqual(summary.get('UGUEST'), 2)              # 분석이 비면 놓치지 않는 쪽

    def test_judge_modes_owner_byok_none(self):
        self.assertEqual(notifications.judge_mode(self.owner), 'owner')
        self.assertEqual(notifications.judge_mode(self.guest), 'none')
        self.guest.gemini_key_last4 = 'WXYZ'
        self.guest.save()
        self.assertEqual(notifications.judge_mode(self.guest), 'byok')
        _, _, ev = self._run()
        users = sorted(str(c.kwargs.get('byok_user')) for c in ev.call_args_list)
        self.assertEqual(users, ['None', 'None', 'UGUEST', 'UGUEST'])   # 운영자는 구독, 손님은 자기 키

    def test_byok_key_problem_stops_only_that_user(self):
        from .llm_client import LlmGatewayError
        self.guest.gemini_key_last4 = 'WXYZ'
        self.guest.save()

        def judge(posting, keywords, filter_prompt='', byok_user=None, **kw):
            if byok_user:
                raise LlmGatewayError('Gemini API 400', error_code='byok_invalid')
            return {'match': True, 'summary': '', 'tech_stack': '', 'reason': '조건 부합', 'model': 'm'}
        summary, _, ev = self._run(judge=judge)
        self.assertEqual(summary, {'UOWNER': 2, 'UGUEST': 2})            # 판정 실패여도 알림은 간다
        self.assertEqual(sum(1 for c in ev.call_args_list if c.kwargs.get('byok_user')), 1)   # 첫 건 뒤 멈춤
        reasons = set(Notification.objects.filter(subscriber=self.guest).values_list('reason', flat=True))
        self.assertEqual(reasons, {'LLM 미판정(폴백): 내 AI API 키가 거절됨 — 마이페이지에서 다시 등록'})

    def test_dry_run_calls_no_llm(self):
        _, ex, ev = self._run(dry_run=True)
        self.assertEqual((ex.call_count, ev.call_count), (0, 0))
        self.assertEqual(Notification.objects.count(), 0)


@override_settings(LLM_GATEWAY_SOCKET='/tmp/fake.sock')
class MyPageApiTests(TestCase):
    """마이페이지 API: 정형 조건 저장·검증, Gemini 키 등록(게이트웨이에만 맡김)·삭제."""

    def _auth(self):
        """슬랙 로그인 쿠키 확인을 건너뛰고 'UME' 로 로그인한 것으로 본다."""
        from . import webauth
        return patch.object(webauth, 'current_slack_user_id', return_value='UME')

    def test_prefs_validation_and_save(self):
        with self._auth():
            self.assertEqual(self.client.put('/api/jobs/prefs/', {'jobFamilies': ['astronaut']},
                                             content_type='application/json').status_code, 400)
            self.assertEqual(self.client.put('/api/jobs/prefs/', {'careerYears': 99},
                                             content_type='application/json').status_code, 400)
            ok = self.client.put('/api/jobs/prefs/', {'jobFamilies': ['backend', 'devops'], 'careerYears': 4,
                                                      'employmentTypes': ['fulltime']}, content_type='application/json')
            self.assertEqual(ok.status_code, 200)
            me = self.client.get('/api/jobs/me/').json()
        self.assertEqual(me['prefs'], {'jobFamilies': ['backend', 'devops'], 'careerYears': 4, 'employmentTypes': ['fulltime']})
        self.assertEqual(me['judgeMode'], 'none')
        self.assertIn({'value': 'backend', 'label': '백엔드'}, me['choices']['jobFamilies'])

    def test_gemini_key_goes_to_gateway_only(self):
        key = 'AIzaTESTKEY_0123456789abcdefWXYZ'
        with self._auth(), patch('Crawling_App.llm_client.byok_set',
                                 return_value={'provider': 'gemini', 'last4': 'WXYZ', 'model': 'gemini-4.1-flash'}) as setk:
            r = self.client.post('/api/jobs/gemini-key/', {'apiKey': key}, content_type='application/json')
        self.assertEqual(r.status_code, 200)
        setk.assert_called_once_with('UME', key, provider='gemini')
        sub = Subscriber.objects.get(slack_user_id='UME')
        self.assertEqual((sub.byok_provider, sub.gemini_key_last4, sub.gemini_model), ('gemini', 'WXYZ', 'gemini-4.1-flash'))
        self.assertNotIn(key, r.content.decode())
        self.assertFalse(any(key in str(v) for v in Subscriber.objects.filter(pk=sub.pk).values()[0].values()))
        with self._auth():
            me = self.client.get('/api/jobs/me/').json()
            self.assertEqual(me['judgeMode'], 'byok')
            self.assertEqual(me['llmKey']['provider'], 'gemini')
            self.assertIn({'value': 'claude', 'label': 'Claude'}, me['choices']['llmProviders'])
            self.assertIn({'value': 'openai', 'label': 'GPT (OpenAI)'}, me['choices']['llmProviders'])

    def test_claude_and_openai_keys_via_llm_key_endpoint(self):
        ckey = 'sk-ant-api03-0123456789abcdefCLDE'
        with self._auth(), patch('Crawling_App.llm_client.byok_set',
                                 return_value={'provider': 'claude', 'last4': 'CLDE', 'model': 'claude-haiku-4-5-20251001'}) as setk:
            r = self.client.post('/api/jobs/llm-key/', {'provider': 'claude', 'apiKey': ckey}, content_type='application/json')
        self.assertEqual(r.status_code, 200)
        setk.assert_called_once_with('UME', ckey, provider='claude')
        self.assertEqual(r.json()['llmKey']['providerLabel'], 'Claude')
        sub = Subscriber.objects.get(slack_user_id='UME')
        self.assertEqual((sub.byok_provider, sub.gemini_key_last4, sub.gemini_model), ('claude', 'CLDE', 'claude-haiku-4-5-20251001'))

        okey = 'sk-proj-0123456789abcdefGPT4'
        with self._auth(), patch('Crawling_App.llm_client.byok_set',
                                 return_value={'provider': 'openai', 'last4': 'GPT4', 'model': 'gpt-4.1-mini'}) as setk:
            r = self.client.post('/api/jobs/llm-key/', {'provider': 'openai', 'apiKey': okey}, content_type='application/json')
        self.assertEqual(r.status_code, 200)
        setk.assert_called_once_with('UME', okey, provider='openai')
        self.assertEqual(r.json()['llmKey']['providerLabel'], 'GPT (OpenAI)')

        with self._auth():
            bad = self.client.post('/api/jobs/llm-key/', {'provider': 'llama', 'apiKey': okey}, content_type='application/json')
        self.assertEqual(bad.status_code, 400)

    def test_invalid_key_is_rejected_with_plain_message(self):
        from .llm_client import LlmGatewayError
        with self._auth(), patch('Crawling_App.llm_client.byok_set',
                                 side_effect=LlmGatewayError('Gemini API 400', error_code='byok_invalid')):
            r = self.client.post('/api/jobs/gemini-key/', {'apiKey': 'AIza-wrong'}, content_type='application/json')
        self.assertEqual(r.status_code, 400)
        self.assertIn('Gemini API 키가 거절', r.json()['detail'])
        self.assertEqual(Subscriber.objects.get(slack_user_id='UME').gemini_key_last4, '')

    def test_delete_key(self):
        services.get_or_create_subscriber('UME')
        Subscriber.objects.filter(slack_user_id='UME').update(byok_provider='claude', gemini_key_last4='WXYZ', gemini_model='m')
        with self._auth(), patch('Crawling_App.llm_client.byok_delete') as d:
            r = self.client.delete('/api/jobs/llm-key/')
        self.assertEqual(r.status_code, 200)
        d.assert_called_once_with('UME')
        sub = Subscriber.objects.get(slack_user_id='UME')
        self.assertEqual((sub.byok_provider, sub.gemini_key_last4), ('', ''))


class CompanySelectionTests(TestCase):
    """알림 받을 회사 선택: 기본은 전체, 고르면 그 회사만, 새로 고른 회사의 옛 공고는 안 보낸다."""

    def setUp(self):
        self.naver, self.lg = [Company.objects.create(code=c, name=n, career_url='https://ex.com/' + c)
                               for c, n in (('naver', '네이버'), ('lg', 'LG'))]
        self.sub = legacy(services.get_or_create_subscriber('UME')[0])
        services.add_keywords(self.sub, ['백엔드'])
        self._post(self.naver, 1)
        self._post(self.lg, 1)

    def _post(self, company, *numbers):
        services.store_postings(company, [row(f'백엔드 {company.code}{n}', f'https://ex.com/{company.code}/{n}') for n in numbers])

    def _pending(self):
        return sorted(p.title for p in notifications.pending_postings(Subscriber.objects.get(pk=self.sub.pk)))

    def _put(self, body):
        from . import webauth
        with patch.object(webauth, 'current_slack_user_id', return_value='UME'):
            return self.client.put('/api/jobs/companies/', body, content_type='application/json')

    def test_default_is_all_companies(self):
        self.assertEqual(self._pending(), ['백엔드 lg1', '백엔드 naver1'])

    def test_selected_only(self):
        services.set_company_selection(self.sub, 'selected', ['naver'])
        self.assertEqual(self._pending(), ['백엔드 naver1'])        # 받던 회사라 대기 공고가 그대로 남는다
        kakao = Company.objects.create(code='kakao', name='카카오', career_url='https://ex.com/k')
        self._post(kakao, 1)
        self.assertEqual(self._pending(), ['백엔드 naver1'])        # 나중에 추가된 회사는 골라야 온다

    def test_newly_selected_company_skips_old_postings(self):
        services.set_company_selection(self.sub, 'selected', ['naver'])
        services.set_company_selection(self.sub, 'selected', ['naver', 'lg'])
        self.assertEqual(self._pending(), ['백엔드 naver1'])
        self._post(self.lg, 1, 2)
        self.assertEqual(self._pending(), ['백엔드 lg2', '백엔드 naver1'])

    def test_back_to_all_skips_old_postings_and_keeps_choice(self):
        services.set_company_selection(self.sub, 'selected', ['naver'])
        services.set_company_selection(self.sub, 'all')
        self.assertEqual(self._pending(), ['백엔드 naver1'])
        self._post(self.lg, 1, 2)
        self.assertEqual(self._pending(), ['백엔드 lg2', '백엔드 naver1'])
        self.assertTrue(self.sub.company_subscriptions.get(company=self.naver).selected)

    def test_choice_does_not_affect_other_subscribers(self):
        other = legacy(services.get_or_create_subscriber('UOTHER')[0])
        services.add_keywords(other, ['백엔드'])
        services.set_company_selection(self.sub, 'selected', ['naver'])
        self.assertEqual(notifications.pending_postings(other).count(), 2)

    def test_api_list_save_and_validation(self):
        Company.objects.create(code='gone', name='빠진회사', career_url='https://ex.com/g', is_active=False)
        r = self._put({'mode': 'selected', 'codes': ['lg']})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body['mode'], 'selected')
        self.assertEqual({i['code']: i['selected'] for i in body['items']}, {'naver': False, 'lg': True})
        self.assertEqual(body['items'][0]['openCount'], 1)
        for bad in ({'mode': 'selected', 'codes': []}, {'mode': 'selected', 'codes': ['gone']},
                    {'mode': 'selected', 'codes': 'lg'}, {'mode': 'selected', 'codes': [1]},
                    {'mode': 'x'}, {'mode': ['all']}, {}):
            self.assertEqual(self._put(bad).status_code, 400, bad)
        self.assertEqual(Subscriber.objects.get(pk=self.sub.pk).company_mode, 'selected')
        self.assertEqual(self.client.get('/api/jobs/companies/').status_code, 401)


class _SlackErr(Exception):
    """슬랙 SDK 의 SlackApiError 흉내: response.get('error') 와 response.headers 를 가진다."""

    class _Resp(dict):
        def __init__(self, error, headers):
            super().__init__(ok=False, error=error)
            self.headers = headers

    def __init__(self, error, retry_after=None):
        super().__init__(error)
        self.response = self._Resp(error, {'Retry-After': str(retry_after)} if retry_after else {})


class _ScriptedSlack(_FakeSlack):
    """정해 둔 순서대로 실패·성공하는 슬랙 대역. script 의 항목이 예외면 던지고, None 이면 보낸다."""

    def __init__(self, script):
        super().__init__()
        self.script = list(script)

    def chat_postMessage(self, **kwargs):
        step = self.script.pop(0) if self.script else None
        if step is not None:
            raise step
        self.messages.append(kwargs)
        return {'ok': True}


@override_settings(LLM_OWNER_SLACK_IDS={'UOWNER'})
class OutboxTests(TestCase):
    """발송 대기열(개발문서 54): 넣기와 보내기 분리, 지수 백오프, 429, 영구 오류, 포기, 다시 보내기."""

    def setUp(self):
        from django.utils import timezone
        from . import outbox
        self.outbox = outbox
        self.company = Company.objects.create(code='naver', name='네이버', career_url='https://ex.com')
        services.store_postings(self.company, [row('백엔드 개발자', 'https://ex.com/1')])
        self.sub = legacy(services.get_or_create_subscriber('U1', channel_id='D1')[0])
        services.add_keywords(self.sub, ['백엔드'])
        self.now = timezone.now()
        self.clock = [self.now]

    def _send(self, client, advance=0):
        """advance 초 뒤의 시각으로 send_due 를 부른다(sleep 은 건너뜀)."""
        from datetime import timedelta
        self.clock[0] = self.clock[0] + timedelta(seconds=advance)
        return self.outbox.send_due(client, now_fn=lambda: self.clock[0], sleep=lambda s: None)

    def _queue(self, client):
        """알림 파이프라인으로 한 통 넣고 바로 보내 본다(notify_subscriber 와 같은 흐름)."""
        with patch.object(self.outbox, 'send_due', return_value={}):     # 넣기만
            notifications.notify_subscriber(self.sub, client=client)
        msg = OutboxMessage.objects.get()
        self.clock[0] = msg.next_attempt_at        # 시험 시계를 넣은 순간에 맞춘다
        return msg

    def test_enqueue_writes_outbox_and_queued_history_together(self):
        msg = self._queue(_FakeSlack())
        self.assertEqual((msg.status, msg.channel, len(msg.items)), ('pending', 'D1', 1))
        self.assertEqual(list(Notification.objects.values_list('decision', flat=True)), ['queued'])
        self.assertEqual(notifications.pending_postings(self.sub).count(), 0)   # 대기 중인 공고를 또 고르지 않는다
        client = _FakeSlack()
        self.assertEqual(self._send(client), {'sent': 1, 'retry': 0, 'failed': 0})
        self.assertIn('백엔드 개발자', client.messages[0]['text'])
        self.assertEqual(list(Notification.objects.values_list('decision', flat=True)), ['sent'])

    def test_transient_failure_backs_off_then_succeeds(self):
        self._queue(_FakeSlack())
        client = _ScriptedSlack([RuntimeError('network'), _SlackErr('internal_error'), None])
        self.assertEqual(self._send(client)['retry'], 1)
        msg = OutboxMessage.objects.get()
        self.assertEqual((msg.attempts, msg.last_error), (1, 'RuntimeError'))
        self.assertEqual(int((msg.next_attempt_at - self.clock[0]).total_seconds()), 60)       # 1분 뒤
        self.assertEqual(self._send(client, advance=30), {'sent': 0, 'retry': 0, 'failed': 0})  # 아직 때가 아님
        self.assertEqual(self._send(client, advance=31)['retry'], 1)
        msg.refresh_from_db()
        self.assertEqual(int((msg.next_attempt_at - self.clock[0]).total_seconds()), 120)      # 2분 뒤
        self.assertEqual(Notification.objects.get().decision, 'queued')
        self.assertEqual(self._send(client, advance=121)['sent'], 1)
        self.assertEqual(Notification.objects.get().decision, 'sent')

    def test_rate_limit_respects_retry_after(self):
        self._queue(_FakeSlack())
        self._send(_ScriptedSlack([_SlackErr('ratelimited', retry_after=300)]))
        msg = OutboxMessage.objects.get()
        self.assertEqual(int((msg.next_attempt_at - self.clock[0]).total_seconds()), 300)       # 백오프(60초)보다 길면 그걸 따른다

    def test_permanent_error_fails_at_once_and_alerts_owner(self):
        self._queue(_FakeSlack())
        client = _ScriptedSlack([_SlackErr('channel_not_found'), None])   # 두 번째 호출 = 운영자 경보 DM
        self.assertEqual(self._send(client), {'sent': 0, 'retry': 0, 'failed': 1})
        self.assertEqual(OutboxMessage.objects.get().status, 'failed')
        self.assertEqual(Notification.objects.get().decision, 'failed')
        self.assertEqual(client.messages[0]['channel'], 'UOWNER')
        self.assertIn('channel_not_found', client.messages[0]['text'])

    def test_gives_up_after_max_attempts(self):
        self._queue(_FakeSlack())
        client = _ScriptedSlack([RuntimeError('down')] * self.outbox.MAX_ATTEMPTS + [None])
        results = [self._send(client, advance=4000) for _ in range(self.outbox.MAX_ATTEMPTS)]
        self.assertEqual(results[-1]['failed'], 1)
        self.assertEqual(OutboxMessage.objects.get().attempts, self.outbox.MAX_ATTEMPTS)

    def test_backoff_schedule(self):
        self.assertEqual([self.outbox.backoff_seconds(n) for n in range(1, 9)],
                         [60, 120, 240, 480, 960, 1920, 3600, 3600])
        self.assertEqual(self.outbox.backoff_seconds(1, retry_after=90), 90)

    def test_admin_retry_now_requeues_failed(self):
        from django.contrib.admin.sites import site
        self._queue(_FakeSlack())
        self._send(_ScriptedSlack([_SlackErr('channel_not_found'), None]))
        admin = site._registry[OutboxMessage]
        with patch.object(admin, 'message_user'):
            admin.retry_now(None, OutboxMessage.objects.all())
        msg = OutboxMessage.objects.get()
        self.assertEqual((msg.status, msg.attempts), ('pending', 0))
        self.assertEqual(Notification.objects.get().decision, 'queued')
        self.assertEqual(self._send(_FakeSlack(), advance=1)['sent'], 1)

    def test_send_outbox_command(self):
        from io import StringIO
        from django.core.management import call_command
        self._queue(_FakeSlack())
        out = StringIO()
        with patch.object(notifications, '_client', return_value=_FakeSlack()):
            call_command('send_outbox', stdout=out)
        self.assertIn('발송 1', out.getvalue())
        out = StringIO()
        call_command('send_outbox', stdout=out)          # 보낼 게 없으면 조용하다(슬랙 토큰도 안 만든다)
        self.assertEqual(out.getvalue(), '')

    def test_notify_all_flushes_outbox_once_across_subscribers(self):
        sub2 = legacy(services.get_or_create_subscriber('U2', channel_id='D2')[0])
        services.add_keywords(sub2, ['백엔드'])
        client = _FakeSlack()
        sleeps = []
        orig_send = self.outbox.send_due
        with patch.object(notifications, '_client', return_value=client), \
             patch.object(self.outbox, 'send_due', side_effect=lambda c: orig_send(c, sleep=sleeps.append)) as send_mock:
            summary = notifications.notify_all(dry_run=False)
        self.assertEqual(summary, {'U1': 1, 'U2': 1})
        self.assertEqual(send_mock.call_count, 1)                 # 구독자마다 따로 돌리지 않고 마지막에 한 번만 보낸다
        self.assertEqual(sleeps, [self.outbox.SEND_GAP])          # 다른 구독자 사이에도 발송 간격(1.1초)이 적용된다
        self.assertEqual(len(client.messages), 2)

    def test_notification_admin_decision_badges_distinguish_all_states(self):
        from django.contrib.admin.sites import site
        admin = site._registry[Notification]
        p1, p2, p3, p4 = services.store_postings(self.company, [
            row(f'공고 {i}', f'https://ex.com/b/{i}') for i in range(4)
        ])[0]
        cases = [
            (Notification(subscriber=self.sub, posting=p1, decision='sent'), 'jerry-pill ok', '발송'),
            (Notification(subscriber=self.sub, posting=p2, decision='queued'), 'jerry-pill run', '발송 대기'),
            (Notification(subscriber=self.sub, posting=p3, decision='filtered'), 'jerry-pill warn', 'LLM 제외'),
            (Notification(subscriber=self.sub, posting=p4, decision='failed'), 'jerry-pill bad', '발송 실패'),
        ]
        for obj, cls, label in cases:
            badge = str(admin.decision_badge(obj))
            self.assertIn(cls, badge)
            self.assertIn(label, badge)



class OutboxConcurrencyTests(TransactionTestCase):
    """발송 작업 둘이 동시에 돌아도 같은 메시지를 두 번 보내지 않는다(SKIP LOCKED). PostgreSQL 에서만 의미가 있다."""

    def test_two_workers_never_double_send(self):
        import threading
        from django.db import connection
        from . import outbox
        if connection.vendor != 'postgresql':
            self.skipTest('SKIP LOCKED 는 PostgreSQL 에서만 확인한다(서버 임시 DB 로 돈다)')
        company = Company.objects.create(code='naver', name='네이버', career_url='https://ex.com')
        sub = Subscriber.objects.create(slack_user_id='U1')
        services.store_postings(company, [row(f'백엔드 {i}', f'https://ex.com/{i}') for i in range(30)])
        for p in JobPosting.objects.all():
            outbox.enqueue(sub, 'D1', f'공고 {p.pk}', [(p, '')])
        sent = []
        lock = threading.Lock()

        class Slow(_FakeSlack):
            def chat_postMessage(self, **kwargs):
                with lock:
                    sent.append(kwargs['text'])
                return {'ok': True}

        gate = threading.Barrier(2)

        def worker():
            gate.wait()
            try:
                outbox.send_due(Slow(), limit=5, sleep=lambda s: __import__('time').sleep(0.01))
            finally:
                connection.close()
        ts = [threading.Thread(target=worker) for _ in range(2)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(len(sent), 30)
        self.assertEqual(len(set(sent)), 30)                      # 같은 메시지를 두 번 보내지 않았다
        self.assertEqual(OutboxMessage.objects.filter(status='sent').count(), 30)


class HttpCollectTests(TestCase):
    """브라우저 없이 수집하는 경량 수집기(개발문서 55). 실제 사이트 대신 저장해 둔 응답 모양으로 시험한다.

    실제 사이트와 브라우저 결과가 같은지는 서버에서 두 방식을 나란히 돌려 확인했다(6곳 129건, URL·제목·meta 모두 같음).
    """

    def _naver_page(self, items, total):
        import json
        return json.dumps({'result': 'Y', 'totalSize': total, 'list': items}, ensure_ascii=False)

    def test_naver_style_pages_until_total_and_formats_meta(self):
        from . import httpcollect
        page1 = [{'annoId': 100 + i, 'annoSubject': f' 공고 {i} ', 'staYmd': '20261123', 'endYmd': '20261231'} for i in range(10)]
        page2 = [{'annoId': 200, 'annoSubject': '상시 공고', 'staYmd': '20260903', 'endYmd': '29991231'},
                 {'annoId': None, 'annoSubject': '링크 없음'}]
        calls = []

        def fake_get(url, headers=None):
            calls.append(url)
            return self._naver_page(page1, 12) if url.endswith('firstIndex=0') else self._naver_page(page2, 12)
        with patch.object(httpcollect, '_get', side_effect=fake_get):
            rows = httpcollect.collect(get_spec('naver'))
        self.assertEqual(len(calls), 2)                                     # 10건 + 나머지 → 두 번에 끝
        self.assertEqual(len(rows), 11)                                     # 링크 없는 1건은 뺀다
        self.assertEqual(rows[0], {'title': '공고 0', 'url': 'https://recruit.navercorp.com/rcrt/view.do?annoId=100',
                                   'has_link': True, 'meta': '2026.11.23 ~ 2026.12.31', 'meta_label': '마감'})
        self.assertEqual(rows[-1]['meta'], '상시모집')

    def test_naver_style_partial_list_raises(self):
        from . import httpcollect
        short = [{'annoId': i, 'annoSubject': f'공고 {i}', 'staYmd': '20261101', 'endYmd': '20261231'} for i in range(10)]
        pages = iter([self._naver_page(short, 25), self._naver_page([], 25)])   # 서버는 25건이라는데 10건 뒤 빈 쪽
        with patch.object(httpcollect, '_get', side_effect=lambda *a, **k: next(pages)), \
             self.assertRaisesRegex(httpcollect.HttpCollectError, '10/25'):
            httpcollect.collect(get_spec('naver'))

    def test_naver_style_broken_json_raises(self):
        from . import httpcollect
        with patch.object(httpcollect, '_get', return_value='<html>점검 중</html>'), \
             self.assertRaises(httpcollect.HttpCollectError):
            httpcollect.collect(get_spec('snow'))

    def test_greeting_reads_openings_from_next_data(self):
        import json
        from . import httpcollect
        data = {'props': {'pageProps': {'dehydratedState': {'queries': [
            {'queryKey': ['publicCareer', 'x'], 'state': {'data': {}}},
            {'queryKey': ['openings'], 'state': {'data': [
                {'openingId': 17129, 'title': '[두들린] 인재풀 등록', 'openingJobPosition': {'openingJobPositions': [
                    {'workspaceOccupation': {'occupation': '인재풀'}}, {'workspaceOccupation': {'occupation': '인재풀'}}]}},
                {'openingId': 245975, 'title': 'MD (파트 리드)', 'openingJobPosition': {'openingJobPositions': [
                    {'workspaceOccupation': None, 'workspaceJob': {'job': 'MD'}}]}},
                {'openingId': 28796, 'title': '✈️ Talent Pool', 'openingJobPosition': None},
            ]}},
        ]}}}}
        nd = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data, ensure_ascii=False)}</script>'
        html = '<html>' + '<a data-testid="공고_아이템"></a>' * 3 + nd + '</html>'   # 서버가 그린 카드 3개 = JSON 3건
        with patch.object(httpcollect, '_get', return_value=html):
            rows = httpcollect.collect(get_spec('oliveyoung'))
        self.assertEqual([(r['title'], r['url'], r['meta']) for r in rows], [
            ('[두들린] 인재풀 등록', 'https://career.oliveyoung.com/ko/o/17129', '인재풀'),     # 같은 직무 이름은 한 번만
            ('MD (파트 리드)', 'https://career.oliveyoung.com/ko/o/245975', 'MD'),             # 직군이 비면 직무(job) 사용
            ('✈️ Talent Pool', 'https://career.oliveyoung.com/ko/o/28796', ''),
        ])
        with patch.object(httpcollect, '_get', return_value='<html>no data</html>'), \
             self.assertRaises(httpcollect.HttpCollectError):
            httpcollect.collect(get_spec('ssg'))
        partial = '<html>' + '<a data-testid="공고_아이템"></a>' * 5 + nd + '</html>'   # 카드 5개인데 JSON 2건 = 일부만 심음
        with patch.object(httpcollect, '_get', return_value=partial), \
             self.assertRaisesRegex(httpcollect.HttpCollectError, '카드 5건'):
            httpcollect.collect(get_spec('doodlin'))

    def test_daangn_parses_cards_like_browser_text(self):
        from . import httpcollect
        card = ('<li data-job-card data-department-slugs="{slug}"{hidden}><a href="/jobs/role/{id}/"><h3>'
                '<span><span aria-hidden></span>{a}</span> <span>{b}</span> <span>D - 3</span></h3>'
                '<ul><li>당근</li><li>인턴</li></ul></a></li>')
        html = ('<span data-job-count>1</span><ul data-job-list>' + card.format(slug='software-engineer', hidden='', id=1, a='2027 인턴십', b='Backend - 나의당근')
                + card.format(slug='design', hidden=' hidden', id=2, a='숨은 공고', b='-') + '</ul>')
        with patch.object(httpcollect, '_get', return_value=html):
            rows = httpcollect.collect(get_spec('daangn'))
        self.assertEqual(rows, [{'title': '2027 인턴십\nBackend - 나의당근\nD - 3', 'url': 'https://careers.daangn.com/jobs/role/1/',
                                 'has_link': True, 'meta': 'software-engineer', 'meta_label': '직군'}])   # hidden 카드는 빠진다
        with patch.object(httpcollect, '_get', return_value=html.replace('data-job-count>1<', 'data-job-count>3<')), \
             self.assertRaisesRegex(httpcollect.HttpCollectError, '3건과 카드 1건'):
            httpcollect.collect(get_spec('daangn'))                         # 페이지는 3건이라는데 카드 1개

    def test_ninehire_reads_fallback_and_checks_count(self):
        import json
        from . import httpcollect

        def page(results, count):
            data = {'props': {'pageProps': {'jobPostingsFallback': {'@"getHomepageJobPostings",page:1': {'count': count, 'results': results}}}}}
            return f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data, ensure_ascii=False)}</script>'
        results = [
            {'addressKey': 'inyVDwPK', 'title': 'MD (소호패션)', 'externalTitle': 'MD (소호패션)', 'jobGroup': {'title': 'MD'}},
            {'addressKey': 'abc', 'externalTitle': 'Product Owner  (지그재그서비스)', 'jobGroup': None},
            {'addressKey': 'hidden', 'title': '숨김', 'isListExposed': False},
        ]
        with patch.object(httpcollect, '_get', return_value=page(results, 3)):
            rows = httpcollect.collect(get_spec('kakaostyle'))
        self.assertEqual([(r['title'], r['url'], r['meta']) for r in rows], [
            ('MD (소호패션)', 'https://career.kakaostyle.com/job_posting/inyVDwPK', 'MD'),
            ('Product Owner (지그재그서비스)', 'https://career.kakaostyle.com/job_posting/abc', ''),   # 연속 공백은 한 칸
        ])
        with patch.object(httpcollect, '_get', return_value=page(results[:1], 60)), \
             self.assertRaisesRegex(httpcollect.HttpCollectError, '1/60'):
            httpcollect.collect(get_spec('kakaostyle'))                    # 다음 쪽이 있으면 크롬으로

    def test_toss_parses_cards_and_verifies_next_data_count(self):
        import json
        from . import httpcollect
        groups = [
            {'id': 8209047003, 'positions': [{'category': 'engineering'}]},
            {'id': 4071151003, 'positions': [{'category': 'engineering'}, {'category': 'engineering'}]},
            {'id': 9999999003, 'positions': [{'category': 'marketing'}]},   # 다른 직군은 engineering 카운트 제외
        ]
        data = {'props': {'pageProps': {'dehydratedState': {'queries': [
            {'queryKey': ['job-listing'], 'state': {'data': {'listing': {'groups': groups}}}},
        ]}}}}
        nd = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>'
        banner = '<a href="/career/job-detail?job_id=8209047003"><span>상단 배너</span></a>'
        card1 = (
            '<a href="/career/job-detail?job_id=8209047003&amp;sub_position_id=8209047003&amp;company=%EB%B1%85%ED%81%AC&amp;job_category=engineering">'
            '<div data-job-row-box=""><div><div>'
            '<p>인프라 집중 채용<style data-emotion="css x">.x{color:red}</style><span><span>이벤트</span></span></p>'
            '<span>인프라<style>.d{}</style><span>·</span>IDC</span>'
            '</div></div><div><span data-job-row-badges=""><span data-job-row-badge="">뱅크</span></span></div></div></a>'
        )
        card2 = (
            '<a href="/career/job-detail?job_id=4071151003&amp;job_category=engineering">'
            '<div data-job-row-box=""><div><div><p>Server Developer</p><span>Server·Kotlin·Spring</span></div></div>'
            '<div><span data-job-row-badges=""><span data-job-row-badge="">토스</span><span data-job-row-badge="">증권</span></span></div></div></a>'
        )
        html = f'<html>{banner}{card1}{card2}{nd}</html>'
        with patch.object(httpcollect, '_get', return_value=html):
            rows = httpcollect.collect(get_spec('toss'))
        self.assertEqual(rows, [
            {'title': '인프라 집중 채용\n이벤트', 'url': 'https://toss.im/career/job-detail?job_id=8209047003',
             'has_link': True, 'meta': '인프라·IDC 뱅크', 'meta_label': '키워드·계열사'},
            {'title': 'Server Developer', 'url': 'https://toss.im/career/job-detail?job_id=4071151003',
             'has_link': True, 'meta': 'Server·Kotlin·Spring 토스 증권', 'meta_label': '키워드·계열사'},
        ])
        with patch.object(httpcollect, '_get', return_value=f'<html>{card1}{nd}</html>'), \
             self.assertRaisesRegex(httpcollect.HttpCollectError, '카드 1건과 JSON 2건'):
            httpcollect.collect(get_spec('toss'))

    def test_mobis_parses_open_cards_and_verifies_sch_cnt(self):
        from . import httpcollect
        html = (
            '<p><span id="schCnt" class="c-red">1</span> 개의 채용 공고가 현재 진행중입니다.</p>'
            '<a href="https://careers.mobis.com/jobs-view?seq=9999">배너 링크</a>'
            '<div id="jobList" class="job-list"><ul><li>'
            '<a href="/jobs-view?seq=4259" class="job-item">'
            '<div class="info-wrap01"><p class="dday">D-1</p><p class="career">신입-연구직</p>'
            '<p class="integrated">[FTCI] 26년 12월 연구직 신입채용</p></div>'
            '<p class="tit">R&amp;D전략</p>'
            '<div class="info-wrap02"><p>FTCI</p><p>공통R&amp;D</p><p>마북연구소</p></div>'
            '<p class="date">2026-12-16 - 2026-12-28 11:00</p>'
            '</a></li></ul></div>'
        )
        with patch.object(httpcollect, '_get', return_value=html):
            rows = httpcollect.collect(get_spec('mobis'))
        self.assertEqual(rows, [{
            'title': 'R&D전략',
            'url': 'https://careers.mobis.com/jobs-view?seq=4259',
            'has_link': True,
            'meta': '신입-연구직 FTCI 공통R&D 마북연구소 2026-12-16 - 2026-12-28 11:00',
            'meta_label': '직무·마감',
        }])
        with patch.object(httpcollect, '_get', return_value='<span id="schCnt">0</span><div id="jobList"><ul></ul></div>'):
            self.assertEqual(httpcollect.collect(get_spec('mobis')), [])
        with patch.object(httpcollect, '_get', return_value=html.replace('>1<', '>3<')), \
             self.assertRaisesRegex(httpcollect.HttpCollectError, '카드 1건과 schCnt 3건'):
            httpcollect.collect(get_spec('mobis'))

    def test_recruiter_collects_only_in_submission_and_paginates(self):
        from . import httpcollect
        calls = []

        def fake_post(url, payload, headers=None):
            calls.append((url, payload['pageableRq']['page'], headers))
            if payload['pageableRq']['page'] == 1:
                return {
                    'pagination': {'page': 1, 'size': 50, 'totalCount': 3, 'totalPages': 2},
                    'list': [
                        {'positionSn': 137634, 'title': '로봇 제어 SW 개발', 'submissionStatus': 'IN_SUBMISSION',
                         'startDateTime': '2026-12-16T17:00:00', 'endDateTime': '2027-01-03T23:59:59'},
                        {'positionSn': 136000, 'title': '마감된 공고', 'submissionStatus': 'POST_SUBMISSION',
                         'startDateTime': '2026-12-01T00:00:00', 'endDateTime': '2026-12-10T23:59:59'},
                    ],
                }
            return {
                'pagination': {'page': 2, 'size': 50, 'totalCount': 3, 'totalPages': 2},
                'list': [
                    {'positionSn': 138000, 'title': '펌웨어 엔지니어', 'submissionStatus': 'IN_SUBMISSION',
                     'startDateTime': '2026-12-20T09:00:00', 'endDateTime': '2027-01-10T23:55:00'},
                ],
            }

        with patch.object(httpcollect, '_post_json', side_effect=fake_post):
            rows = httpcollect.collect(get_spec('위아'))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][2]['prefix'], 'hyundai-wia.recruiter.co.kr')
        self.assertEqual(rows, [
            {'title': '로봇 제어 SW 개발', 'url': 'https://hyundai-wia.recruiter.co.kr/career/jobs/137634',
             'has_link': True, 'meta': '2026.12.16 ~ 2027.01.03 23:59', 'meta_label': '마감'},
            {'title': '펌웨어 엔지니어', 'url': 'https://hyundai-wia.recruiter.co.kr/career/jobs/138000',
             'has_link': True, 'meta': '2026.12.20 ~ 2027.01.10 23:55', 'meta_label': '마감'},
        ])
        self.assertEqual(get_spec('로템').code, 'hyundai_rotem')
        self.assertEqual(get_spec('글로비스').code, 'glovis')
        self.assertEqual(get_spec('HD현대').code, 'hd_hyundai')

    def test_42dot_extracts_all_jobs_from_rsc_payload(self):
        import json
        from . import httpcollect
        payload = 'prefix{"allJobs":' + json.dumps([
            {'id': 'c89442cf-a45d-4018-8409-02d6eeb0ba97', 'title': 'Senior Backend Engineer',
             'team': 'Backend', 'employmentType': 'FullTime', 'location': 'Pangyo'},
        ]) + '}suffix'
        html = f'<script>self.__next_f.push([1,{json.dumps(payload)}])</script>'
        with patch.object(httpcollect, '_get', return_value=html):
            rows = httpcollect.collect(get_spec('42DOT'))
        self.assertEqual(rows, [{
            'title': 'Senior Backend Engineer',
            'url': 'https://42dot.ai/ko/careers/open-roles/c89442cf-a45d-4018-8409-02d6eeb0ba97',
            'has_link': True,
            'meta': 'Backend · FullTime · Pangyo',
            'meta_label': '직군·근무',
        }])

    def test_rainbow_paginates_and_filters_open_status(self):
        from . import httpcollect
        p1 = (
            '<div id="kboard-rb-recruit-list" data-current-page="1" data-total-page="2">'
            '<tr class="rb-recruit-job-row" data-status="채용중" data-category="SW개발" data-recruit-type="경력" '
            'data-employment-type="정규직" data-work-location="판교">'
            '<a class="rb-job-link" href="/%EC%B1%84%EC%9A%A9/%EC%B1%84%EC%9A%A9%EA%B3%B5%EA%B3%A0/?mod=document&amp;uid=181">'
            '<span class="rb-job-title-text">로봇 제어 SW</span></a>'
            '<td class="rb-job-deadline-cell"><span class="cell-v">채용 시까지</span></td></tr>'
            '<tr class="rb-recruit-job-row" data-status="init"><a class="rb-job-link" href="?uid=0"></a></tr></div>'
        )
        p2 = (
            '<div id="kboard-rb-recruit-list" data-current-page="2" data-total-page="2">'
            '<tr class="rb-recruit-job-row" data-status="채용중" data-category="HW개발" data-recruit-type="신입" '
            'data-employment-type="정규직" data-work-location="대전">'
            '<a class="rb-job-link" href="/%EC%B1%84%EC%9A%A9/%EC%B1%84%EC%9A%A9%EA%B3%B5%EA%B3%A0/?pageid=2&amp;mod=document&amp;uid=170">'
            '<span class="rb-job-title-text">펌웨어 개발</span></a>'
            '<td class="rb-job-deadline-cell"><span class="cell-v">상시</span></td></tr></div>'
        )
        with patch.object(httpcollect, '_get', side_effect=[p1, p2]):
            rows = httpcollect.collect(get_spec('레인보우'))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]['title'], '로봇 제어 SW')
        self.assertEqual(rows[0]['meta'], 'SW개발 · 경력 · 정규직 · 판교 · 채용 시까지')
        self.assertEqual(
            rows[1]['url'],
            'https://rainbow-robotics.com/%EC%B1%84%EC%9A%A9/%EC%B1%84%EC%9A%A9%EA%B3%B5%EA%B3%A0/?mod=document&uid=170',
        )

    def test_doosan_prefixes_affiliate_and_sets_no_detail_link(self):
        from . import httpcollect
        html = (
            '<ul class="list-cont"><li><a href="javascript:void(0);" class="list-tit">'
            '<div class="company">두산로보틱스 <span class="badge-type">경력</span></div>'
            '<strong>로봇 제어 SW 개발</strong>'
            '<div class="deadline"><span class="badge-day">D-5</span> 2026-12-20 ~ 2027-01-01</div>'
            '</a></li></ul>'
        )
        with patch.object(httpcollect, '_get', return_value=html):
            rows = httpcollect.collect(get_spec('두산'))
        self.assertEqual(rows, [{
            'title': '[두산로보틱스] 로봇 제어 SW 개발',
            'url': 'https://career.doosan.com/dsp/sa/RecList.jsp',
            'has_link': False,
            'meta': '경력 · 2026-12-20 ~ 2027-01-01',
            'meta_label': '마감',
        }])

    def test_lg_and_hanwha_collect_and_prefix_affiliates(self):
        import json
        from . import httpcollect

        class _FakeResp:
            def __init__(self, body):
                self._body = body.encode('utf-8')
            def read(self):
                return self._body
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        lg_resp = json.dumps({'status': 'S', 'data': {'jobNoticeList': [
            {'jobNoticeId': 1002346, 'companyName': 'LG전자', 'jobNoticeName': '로봇 펌웨어 개발',
             'noticeStatus': 'POSTING', 'careerTypeName': '경력', 'jobGroupName': 'R&D',
             'workLocationName': '서울', 'recEndDateTime': '2027.01.06 16:00'},
            {'jobNoticeId': 9999999, 'companyName': 'LG전자', 'jobNoticeName': '마감 공고', 'noticeStatus': 'CLOSED'},
        ]}})

        class _FakeOpener:
            def __init__(self):
                self.calls = 0
            def open(self, req, timeout=None):
                self.calls += 1
                return _FakeResp('{}' if self.calls == 1 else lg_resp)

        with patch('urllib.request.build_opener', return_value=_FakeOpener()):
            lg_rows = httpcollect.collect(get_spec('LG'))
        self.assertEqual(lg_rows, [{
            'title': '[LG전자] 로봇 펌웨어 개발',
            'url': 'https://careers.lg.com/apply/detail?id=1002346',
            'has_link': True,
            'meta': '경력 · R&D · 서울 · 2027.01.06 16:00',
            'meta_label': '직군·마감',
        }])

        hw_resp = {'success': True, 'data': {'filteredCount': 2, 'hasNext': False, 'list': [
            {'rtSeq': 20301, 'sdNm': '한화로보틱스', 'rtNm': '로봇 제어기 펌웨어 채용',
             'rtAcptStrtDttm': '2026.12.16 15:00', 'rtAcptEndDttm': '2026.12.31 15:00', 'tagList': [{'rttgNm': '판교'}]},
            {'rtSeq': 20302, 'sdNm': '한화에어로스페이스', 'rtNm': '[한화에어로스페이스] 위성 SW 개발',
             'rtAcptStrtDttm': '2026.12.17 09:00', 'rtAcptEndDttm': '2027.01.05 23:59', 'tagList': []},
        ]}}
        with patch.object(httpcollect, '_post_json', return_value=hw_resp):
            hw_rows = httpcollect.collect(get_spec('한화'))
        self.assertEqual([r['title'] for r in hw_rows], [
            '[한화로보틱스] 로봇 제어기 펌웨어 채용',
            '[한화에어로스페이스] 위성 SW 개발',   # 이미 계열사명이 있으면 중복으로 붙이지 않는다
        ])
        self.assertEqual(hw_rows[0]['url'], 'https://www.hanwhain.com/portal/apply/recruit/detail?rtSeq=20301')
        self.assertEqual(hw_rows[0]['meta'], '2026.12.16 15:00 ~ 2026.12.31 15:00 · 판교')

    def test_crawl_uses_http_and_falls_back_to_browser_on_failure(self):
        from selenium.common.exceptions import WebDriverException
        from . import crawler, httpcollect
        spec = get_spec('daangn')
        ok_rows = [{'title': 'A', 'url': 'https://careers.daangn.com/jobs/role/1/', 'has_link': True, 'meta': '', 'meta_label': '직군'}]
        with patch.object(httpcollect, 'collect', return_value=ok_rows), \
             patch.object(crawler, 'build_driver') as driver:
            self.assertEqual(crawler.crawl(spec), ok_rows)
            driver.assert_not_called()                                      # 크롬을 띄우지 않았다
        with patch.object(httpcollect, 'collect', side_effect=httpcollect.HttpCollectError('구조 바뀜')), \
             patch.object(crawler, 'build_driver', side_effect=WebDriverException('no chrome')) as driver, \
             self.assertRaises(crawler.CrawlError):
            crawler.crawl(spec)                                             # 실패하면 브라우저 수집으로 넘어간다
        driver.assert_called_once()
