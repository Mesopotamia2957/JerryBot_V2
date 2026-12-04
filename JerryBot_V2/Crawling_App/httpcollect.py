"""브라우저 없이 수집하는 경량 수집기(HTTP). 개발문서 55.

왜
  crawler.crawl() 은 기업마다 헤드리스 크롬을 띄운다. 한 곳에 5~15초, 크롬 프로세스 하나가 수백 MB 를 쓴다.
  그런데 몇몇 채용 페이지는 공고 목록을 이미 데이터로 내려 준다.
    - 네이버·스노우: 페이지가 스크롤할 때 부르는 목록 JSON(/rcrt/loadJobList.do)
    - 그리팅(GC컴퍼니·두들린·SSG·올리브영): Next.js 가 페이지에 심어 둔 JSON(__NEXT_DATA__ 의 openings 쿼리)
    - 당근: 서버가 그린 HTML 에 공고 카드가 다 들어 있음
    - 카카오스타일(나인하이어): Next.js 가 심어 둔 JSON(pageProps.jobPostingsFallback 의 results·count)
  이런 곳은 HTTP 요청 한두 번이면 같은 결과를 얻는다.

같은 결과여야 한다
  공고 식별(fingerprint)은 상세 링크 기준이라, URL 이 브라우저 수집과 한 글자라도 다르면 기존 공고가
  '새 공고'가 되어 알림이 다시 나간다. 그래서 각 수집기는 브라우저 수집과 똑같은 title·url·meta 를 만든다
  (서버에서 두 방식을 나란히 돌려 비교한 결과는 개발문서 55).

예의
  사이트가 화면을 그릴 때 쓰는 것과 같은 공개 주소만, 평범한 요청으로 부른다. 로그인·차단 우회는 하지 않는다.
  구조가 바뀌어 실패하면 crawler.crawl() 이 그 실행만 브라우저 수집으로 넘어간다.
"""

import json
import logging
import re
import ssl
import urllib.parse
import urllib.request
from html.parser import HTMLParser

from django.conf import settings

logger = logging.getLogger(__name__)

TIMEOUT = 20
MAX_PAGES = 30          # 목록 API 를 넘길 최대 쪽 수(무한 반복 방지)
DEFAULT_UA = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36'


class HttpCollectError(RuntimeError):
    """경량 수집 실패(응답 이상·구조 변경). crawler.crawl() 이 잡아 브라우저 수집으로 넘어간다."""


def _ssl_context():
    """certifi 의 CA 번들로 인증서를 검사한다. macOS 파이썬·launchd 처럼 시스템 인증서를 못 찾는 환경에서도
    검증이 실패하지 않게(슬랙 전송의 notifications._client 와 같은 이유)."""
    import certifi
    return ssl.create_default_context(cafile=certifi.where())


def _get(url, headers=None):
    """GET 한 번. 브라우저 수집과 같은 언어(ko-KR)·User-Agent 설정을 쓴다."""
    h = {
        'User-Agent': getattr(settings, 'CRAWLER_USER_AGENT', '') or DEFAULT_UA,
        'Accept-Language': 'ko-KR,ko;q=0.9',
        **(headers or {}),
    }
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=TIMEOUT, context=_ssl_context()) as r:
            return r.read().decode('utf-8', 'replace')
    except (OSError, ValueError) as exc:   # URLError·HTTPError·시간 초과는 OSError 계열
        raise HttpCollectError(f'{url} 요청 실패: {exc}') from exc


def _row(spec, title, url, meta=''):
    """브라우저 수집(_collect_page)과 같은 모양의 공고 dict."""
    return {'title': title, 'url': url, 'has_link': True, 'meta': meta, 'meta_label': spec.meta_label}


# ---------------------------------------------------------------------------
# 네이버·스노우 — 목록 JSON
# ---------------------------------------------------------------------------

def _ymd(v):
    """'20261123' → '2026.11.23' (화면 카드의 날짜 모양). 모르는 모양이면 그대로."""
    v = str(v or '').strip()
    return f'{v[:4]}.{v[4:6]}.{v[6:8]}' if re.fullmatch(r'\d{8}', v) else v


def collect_naver_style(spec):
    """/rcrt/loadJobList.do 를 10건씩 넘기며 모두 받는다. meta 는 카드와 같은 '시작일 ~ 마감일'."""
    base = '{0.scheme}://{0.netloc}'.format(urllib.parse.urlsplit(spec.url))
    rows, first, total = [], 0, None   # first = 지금까지 받은 원본 건수(다음 요청의 시작 위치)
    for _ in range(MAX_PAGES):
        raw = _get(f'{base}/rcrt/loadJobList.do?firstIndex={first}',
                   {'X-Requested-With': 'XMLHttpRequest', 'Accept': 'application/json'})
        try:
            data = json.loads(raw)
            items, total = data['list'], int(data.get('totalSize') or 0)
        except (ValueError, KeyError, TypeError) as exc:
            raise HttpCollectError(f'{spec.code} 목록 JSON 모양이 바뀌었습니다: {raw[:120]!r}') from exc
        for it in items:
            title = str(it.get('annoSubject') or '').strip()
            if not title or not it.get('annoId'):
                continue
            if str(it.get('endYmd') or '').startswith('2999'):
                meta = '상시모집'            # 마감 없는 공고: 카드도 날짜 대신 '상시모집'
            else:
                meta = f"{_ymd(it.get('staYmd'))} ~ {_ymd(it.get('endYmd'))}".strip(' ~')
            rows.append(_row(spec, title, spec.link_template.format(it['annoId']), meta))
        first += len(items)
        if not items or first >= total:
            break
    # 다 받았는지 확인: 서버가 알려 준 전체 건수보다 적으면 일부만 받은 것 → 실패로 보고 크롬으로 넘긴다
    if total is not None and first < total:
        raise HttpCollectError(f'{spec.code} 목록을 다 받지 못했습니다({first}/{total}건)')
    return rows


# ---------------------------------------------------------------------------
# 그리팅(GreetingHR) — Next.js 가 심어 둔 JSON
# ---------------------------------------------------------------------------

_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


def collect_greeting(spec):
    """__NEXT_DATA__ 의 dehydratedState 에서 queryKey ['openings'] 의 데이터를 읽는다.

    상세 주소는 카드와 같은 '/ko/o/{openingId}', meta 는 카드 아래 줄과 같은 직무(occupation) 이름들.
    """
    html = _get(spec.url)
    cards = html.count('data-testid="공고_아이템"')   # 서버가 미리 그린 공고 카드 수(완결성 확인용)
    m = _NEXT_DATA_RE.search(html)
    try:
        queries = json.loads(m.group(1))['props']['pageProps']['dehydratedState']['queries']
        openings = next(q['state']['data'] for q in queries if q.get('queryKey') == ['openings'])
    except (AttributeError, ValueError, KeyError, TypeError, StopIteration) as exc:
        raise HttpCollectError(f'{spec.code} 페이지에 공고 JSON(openings)이 없습니다') from exc
    if not isinstance(openings, list):
        raise HttpCollectError(f'{spec.code} openings 가 목록이 아닙니다')
    # JSON 에는 전체 건수·다음 쪽 정보가 없다. 대신 같은 페이지에 그려진 카드 수와 맞는지 본다
    # (공고가 많아 일부만 심어 주는 회사라면 여기서 어긋나 크롬으로 넘어간다)
    if cards != len(openings):
        raise HttpCollectError(f'{spec.code} 화면 카드 {cards}건과 JSON {len(openings)}건이 다릅니다')
    rows = []
    for o in openings:
        title = str(o.get('title') or '').strip()
        if not title or not o.get('openingId'):
            continue
        positions = ((o.get('openingJobPosition') or {}).get('openingJobPositions')) or []
        occs, jobs = [], []
        for p in positions:
            occ = ((p or {}).get('workspaceOccupation') or {}).get('occupation')
            job = ((p or {}).get('workspaceJob') or {}).get('job')
            if occ and occ not in occs:
                occs.append(occ)
            if job and job not in jobs:
                jobs.append(job)
        # 그리팅 카드는 직군이 있으면 직군을, 직군이 비었으면 직무(올리브영 MD·BPO 등)를 첫 줄에 그린다
        rows.append(_row(spec, title, urllib.parse.urljoin(spec.url, f"/ko/o/{o['openingId']}"), ' · '.join(occs or jobs)))
    return rows


# ---------------------------------------------------------------------------
# 당근 — 서버가 그린 HTML
# ---------------------------------------------------------------------------

class _DaangnParser(HTMLParser):
    """[data-job-card] 마다 링크(a href)·부서(data-department-slugs)·제목(h3 의 바로 아래 span 들)을 모은다.

    브라우저의 h3.text 는 블록처럼 보이는 바로 아래 span 들을 줄바꿈으로 이어 준다. 같은 결과가 나오게
    h3 의 1단계 자식 span 마다 글자를 모아 '\\n' 으로 잇는다. hidden 카드는 브라우저에서 글자가 없어 빠지므로 여기서도 뺀다.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.cards = []
        self._card = None        # 지금 읽는 카드 dict
        self._li_depth = 0       # 카드 li 안에서의 li 깊이(카드 끝을 알기 위해)
        self._h3 = 0             # h3 안 태그 깊이
        self._span_level = 0     # h3 안 span 깊이
        self._parts = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if self._card is None:
            if tag == 'li' and 'data-job-card' in a:
                self._card = {'slugs': a.get('data-department-slugs') or '', 'hidden': 'hidden' in a, 'href': '', 'parts': []}
                self._li_depth = 1
            return
        if tag == 'li':
            self._li_depth += 1
        elif tag == 'a' and not self._card['href']:
            self._card['href'] = a.get('href') or ''
        elif tag == 'h3' and not self._card['parts']:
            self._h3 = 1
        elif self._h3 and tag == 'span':
            self._span_level += 1
            if self._span_level == 1:
                self._parts.append('')

    def handle_endtag(self, tag):
        if self._card is None:
            return
        if self._h3 and tag == 'span':
            self._span_level -= 1
        elif self._h3 and tag == 'h3':
            self._card['parts'] = [p.strip() for p in self._parts if p.strip()]
            self._h3, self._parts = 0, []
        elif tag == 'li':
            self._li_depth -= 1
            if self._li_depth == 0:
                self.cards.append(self._card)
                self._card = None

    def handle_data(self, data):
        if self._h3 and self._span_level >= 1 and self._parts:
            self._parts[-1] += data


def collect_daangn(spec):
    """서버가 그린 /jobs/ 페이지 한 장에서 공고 카드를 모두 읽는다."""
    html = _get(spec.url)
    parser = _DaangnParser()
    parser.feed(html)
    if not parser.cards:
        raise HttpCollectError(f'{spec.code} 페이지에서 공고 카드를 찾지 못했습니다')
    # 페이지 스스로 적어 둔 'N개의 공고'(data-job-count)와 보이는 카드 수가 같아야 다 받은 것
    m = re.search(r'data-job-count[^>]*>\s*(\d+)\s*<', html)
    visible = sum(1 for c in parser.cards if not c['hidden'])
    if not m:
        raise HttpCollectError(f'{spec.code} 전체 공고 수(data-job-count)를 찾지 못했습니다')
    if int(m.group(1)) != visible:
        raise HttpCollectError(f"{spec.code} 페이지가 말한 {m.group(1)}건과 카드 {visible}건이 다릅니다")
    rows = []
    for c in parser.cards:
        title = '\n'.join(c['parts'])
        if c['hidden'] or not title or not c['href']:
            continue
        rows.append(_row(spec, title, urllib.parse.urljoin(spec.url, c['href']), c['slugs'].strip()))
    return rows


# ---------------------------------------------------------------------------
# 나인하이어(NineHire) 채용 사이트 — Next.js 가 심어 둔 JSON (카카오스타일)
# ---------------------------------------------------------------------------

def collect_ninehire(spec):
    """pageProps.jobPostingsFallback 의 첫 값({count, results})에서 공고를 읽는다.

    상세 주소는 카드와 같은 '/job_posting/{addressKey}', meta 는 카드 첫 태그와 같은 직군(jobGroup.title).
    count(전체 건수)보다 results 가 적으면 다음 쪽이 있는 것 → 실패로 보고 크롬으로 넘긴다.
    """
    html = _get(spec.url)
    m = _NEXT_DATA_RE.search(html)
    try:
        fallback = json.loads(m.group(1))['props']['pageProps']['jobPostingsFallback']
        page = next(iter(fallback.values()))
        results, count = page['results'], int(page['count'])
    except (AttributeError, ValueError, KeyError, TypeError, StopIteration) as exc:
        raise HttpCollectError(f'{spec.code} 페이지에 공고 JSON(jobPostingsFallback)이 없습니다') from exc
    if len(results) < count:
        raise HttpCollectError(f'{spec.code} 한 쪽에 다 오지 않았습니다({len(results)}/{count}건)')
    rows = []
    for r in results:
        # 화면(브라우저)은 연속 공백을 한 칸으로 보여 준다('Product Owner  (…)' → 한 칸). 같게 맞춘다
        title = ' '.join(str(r.get('externalTitle') or r.get('title') or '').split())
        if not title or not r.get('addressKey') or r.get('isListExposed') is False:
            continue
        group = ((r.get('jobGroup') or {}).get('title') or '').strip()
        rows.append(_row(spec, title, urllib.parse.urljoin(spec.url, f"/job_posting/{r['addressKey']}"), group))
    return rows


# SiteSpec.http 값 → 수집 함수
COLLECTORS = {
    'naver_style': collect_naver_style,
    'greeting': collect_greeting,
    'daangn': collect_daangn,
    'ninehire': collect_ninehire,
}


def collect(spec):
    """spec.http 로 고른 경량 수집기를 부른다. 같은 (url, title) 은 한 번만."""
    fn = COLLECTORS.get(spec.http)
    if fn is None:
        raise HttpCollectError(f'모르는 경량 수집기: {spec.http!r}')
    seen, rows = set(), []
    for r in fn(spec):
        if (r['url'], r['title']) not in seen:
            seen.add((r['url'], r['title']))
            rows.append(r)
    return rows
