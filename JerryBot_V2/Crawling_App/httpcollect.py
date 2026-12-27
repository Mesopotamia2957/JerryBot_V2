"""브라우저 없이 수집하는 경량 수집기(HTTP). 개발문서 55.

왜
  crawler.crawl() 은 기업마다 헤드리스 크롬을 띄운다. 한 곳에 5~15초, 크롬 프로세스 하나가 수백 MB 를 쓴다.
  그런데 몇몇 채용 페이지는 공고 목록을 이미 데이터로 내려 준다.
    - 네이버·스노우: 페이지가 스크롤할 때 부르는 목록 JSON(/rcrt/loadJobList.do)
    - 그리팅(GC컴퍼니·두들린·SSG·올리브영): Next.js 가 페이지에 심어 둔 JSON(__NEXT_DATA__ 의 openings 쿼리)
    - 당근·토스: 서버가 그린 HTML 카드 + 페이지 내 전체 건수(data-job-count / __NEXT_DATA__) 검증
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


def _post_json(url, payload, headers=None):
    """JSON 본문으로 POST 한 번. 응답 JSON 을 파싱해 돌려준다."""
    h = {
        'User-Agent': getattr(settings, 'CRAWLER_USER_AGENT', '') or DEFAULT_UA,
        'Accept-Language': 'ko-KR,ko;q=0.9',
        'Content-Type': 'application/json',
        'Accept': 'application/json',
        **(headers or {}),
    }
    data = json.dumps(payload).encode('utf-8')
    try:
        req = urllib.request.Request(url, data=data, headers=h, method='POST')
        with urllib.request.urlopen(req, timeout=TIMEOUT, context=_ssl_context()) as r:
            return json.loads(r.read().decode('utf-8', 'replace'))
    except (OSError, ValueError) as exc:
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


# ---------------------------------------------------------------------------
# 토스 — 서버가 그린 공고 행(data-job-row-box) + __NEXT_DATA__ 건수 검증
# ---------------------------------------------------------------------------

class _TossParser(HTMLParser):
    """`a[href*="/career/job-detail"] > div[data-job-row-box]` 카드마다 제목·키워드·계열사 배지를 모은다.

    Emotion SSR 이 태그 중간에 `<style data-emotion=...>` 블록을 끼워 넣으므로 style 안 글자는 건너뛴다.
    제목 `<p>` 안에 '이벤트' 같은 배지 span 이 붙은 공고는 브라우저(Selenium element.text)와 똑같이 줄바꿈으로 잇는다.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.cards = []
        self._href = None
        self._in_box = False
        self._box_depth = 0
        self._style_depth = 0
        self._in_p = False
        self._p_span_depth = 0
        self._after_p_span = False
        self._after_p_depth = 0
        self._in_badge = False
        self._cur = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'style':
            self._style_depth += 1
            return
        if tag == 'a' and '/career/job-detail' in (a.get('href') or ''):
            self._href = a['href']
            return
        if self._href and not self._in_box and tag == 'div' and 'data-job-row-box' in a:
            self._in_box = True
            self._box_depth = 1
            self._cur = {
                'href': self._href,
                'title_main': '',
                'title_sub': '',
                'kw': '',
                'kw_ready': False,
                'badges': [],
            }
            return
        if not self._in_box:
            return
        if tag == 'div':
            self._box_depth += 1
        elif tag == 'p' and not self._cur['title_main']:
            self._in_p = True
            self._p_span_depth = 0
        elif self._in_p and tag == 'span':
            self._p_span_depth += 1
        elif self._cur['kw_ready'] and not self._after_p_span and tag == 'span':
            self._after_p_span = True
            self._after_p_depth = 1
            self._cur['kw_ready'] = False
        elif self._after_p_span and tag == 'span':
            self._after_p_depth += 1
        elif tag == 'span' and 'data-job-row-badge' in a:
            self._in_badge = True
            self._cur['badges'].append('')

    def handle_endtag(self, tag):
        if tag == 'style' and self._style_depth > 0:
            self._style_depth -= 1
            return
        if tag == 'a':
            self._href = None
        if not self._in_box:
            return
        if self._in_p and tag == 'span' and self._p_span_depth > 0:
            self._p_span_depth -= 1
        elif self._in_p and tag == 'p':
            self._in_p = False
            self._cur['kw_ready'] = True
        elif self._after_p_span and tag == 'span':
            self._after_p_depth -= 1
            if self._after_p_depth == 0:
                self._after_p_span = False
        elif self._in_badge and tag == 'span':
            self._in_badge = False
        elif tag == 'div':
            self._box_depth -= 1
            if self._box_depth == 0:
                self.cards.append(self._cur)
                self._in_box = False
                self._cur = None

    def handle_data(self, data):
        if not self._in_box or self._style_depth > 0:
            return
        if self._in_p:
            if self._p_span_depth > 0:
                self._cur['title_sub'] += data
            else:
                self._cur['title_main'] += data
        elif self._after_p_span:
            self._cur['kw'] += data
        elif self._in_badge and self._cur['badges']:
            self._cur['badges'][-1] += data


def collect_toss(spec):
    """서버가 그린 토스 공고 카드(data-job-row-box)를 읽고 __NEXT_DATA__ 그룹 수와 일치하는지 검증한다."""
    html = _get(spec.url)
    parser = _TossParser()
    parser.feed(html)
    if not parser.cards:
        raise HttpCollectError(f'{spec.code} 페이지에서 공고 카드(data-job-row-box)를 찾지 못했습니다')

    # __NEXT_DATA__ 안의 job-listing 전체 목록에서 현재 URL 의 직군 필터 건수를 계산해 빠진 카드가 없는지 확인한다
    m = _NEXT_DATA_RE.search(html)
    try:
        queries = json.loads(m.group(1))['props']['pageProps']['dehydratedState']['queries']
        listing = next(q['state']['data']['listing'] for q in queries if q.get('queryKey') == ['job-listing'])
        groups = listing['groups']
    except (AttributeError, ValueError, KeyError, TypeError, StopIteration) as exc:
        raise HttpCollectError(f'{spec.code} 페이지에 공고 JSON(job-listing)이 없습니다') from exc

    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(spec.url).query)
    cat = (qs.get('job_category') or [''])[0].strip()
    expected = (
        sum(1 for g in groups if any((p or {}).get('category') == cat for p in (g.get('positions') or [])))
        if cat else len(groups)
    )
    if len(parser.cards) != expected:
        raise HttpCollectError(f'{spec.code} 화면 카드 {len(parser.cards)}건과 JSON {expected}건이 다릅니다')

    rows = []
    for c in parser.cards:
        main_t, sub_t = c['title_main'].strip(), c['title_sub'].strip()
        title = f'{main_t}\n{sub_t}' if (main_t and sub_t) else main_t
        if not title or not c['href']:
            continue
        if spec.link_pattern and spec.link_template:
            lm = re.search(spec.link_pattern, c['href'])
            if not lm:
                continue
            url = spec.link_template.format(lm.group(1))
        else:
            url = urllib.parse.urljoin(spec.url, c['href'])
        meta_parts = [x for x in [c['kw'].strip(), *(b.strip() for b in c['badges'])] if x]
        rows.append(_row(spec, title, url, ' '.join(meta_parts)))
    return rows


# ---------------------------------------------------------------------------
# 현대모비스(careers.mobis.com/jobs) — 서버가 그린 #jobList HTML + #schCnt 건수 검증
# ---------------------------------------------------------------------------

class _MobisParser(HTMLParser):
    """`<div id="jobList">` 안의 `<a class="job-item" href="/jobs-view?seq=...">` 카드를 읽는다.

    제목은 `<p class="tit">`, 부가정보는 `.career`, `.info-wrap02 p`, `.date` 를 공백으로 잇는다
    (Selenium 폴백의 `meta_selector='.career, .info-wrap02 p, .date', meta_pick='join'` 과 동일).
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.cards = []
        self._in_list = False
        self._list_depth = 0
        self._card = None
        self._in_info2 = False
        self._info2_depth = 0
        self._target = None   # 'title' | 'meta'

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = set((a.get('class') or '').split())
        if not self._in_list:
            if tag == 'div' and a.get('id') == 'jobList':
                self._in_list = True
                self._list_depth = 1
            return
        if tag == 'div':
            self._list_depth += 1
        if self._card is None:
            if tag == 'a' and 'job-item' in cls and a.get('href'):
                self._card = {'href': a['href'], 'title': '', 'meta': []}
            return
        if tag == 'div' and 'info-wrap02' in cls:
            self._in_info2 = True
            self._info2_depth = 1
        elif self._in_info2 and tag == 'div':
            self._info2_depth += 1
        elif tag == 'p':
            if 'tit' in cls:
                self._target = 'title'
            elif 'career' in cls or 'date' in cls or self._in_info2:
                self._target = 'meta'
                self._card['meta'].append('')

    def handle_endtag(self, tag):
        if not self._in_list:
            return
        if tag == 'p':
            self._target = None
        elif self._in_info2 and tag == 'div':
            self._info2_depth -= 1
            if self._info2_depth == 0:
                self._in_info2 = False
        elif self._card is not None and tag == 'a':
            self.cards.append(self._card)
            self._card = None
            self._in_info2 = False
            self._target = None
        if tag == 'div':
            self._list_depth -= 1
            if self._list_depth == 0:
                self._in_list = False

    def handle_data(self, data):
        if self._card is None or not self._target:
            return
        if self._target == 'title':
            self._card['title'] += data
        elif self._target == 'meta' and self._card['meta']:
            self._card['meta'][-1] += data


def collect_mobis(spec):
    """careers.mobis.com/jobs 의 진행 중 공고(기본 endYn=N)를 읽고 #schCnt 건수와 일치하는지 검증한다."""
    html = _get(spec.url)
    m = re.search(r'<span[^>]+id=["\']schCnt["\'][^>]*>\s*(\d+)\s*<', html)
    if not m:
        raise HttpCollectError(f'{spec.code} 페이지에서 진행 중 공고 수(schCnt)를 찾지 못했습니다')
    expected = int(m.group(1))

    parser = _MobisParser()
    parser.feed(html)
    if len(parser.cards) != expected:
        raise HttpCollectError(f'{spec.code} 화면 카드 {len(parser.cards)}건과 schCnt {expected}건이 다릅니다')

    rows = []
    for c in parser.cards:
        title = ' '.join(c['title'].split())
        if not title or not c['href']:
            continue
        url = urllib.parse.urljoin(spec.url, c['href'])
        meta_parts = [' '.join(part.split()) for part in c['meta'] if part.strip()]
        rows.append(_row(spec, title, url, ' '.join(meta_parts)))
    return rows


# ---------------------------------------------------------------------------
# 리크루터(recruiter.co.kr / JobFlex) — 공개 목록 JSON API (현대위아·현대로템·현대글로비스)
# ---------------------------------------------------------------------------

RECRUITER_API_URL = 'https://api-recruiter.recruiter.co.kr/position/v1/jobflex'


def _recruiter_dt(iso_str, with_time=False):
    """'2027-01-03T23:59:59' → '2027.01.03 23:59' (또는 날짜만 '2027.01.03')."""
    s = str(iso_str or '').strip()
    m = re.match(r'^(\d{4})-(\d{2})-(\d{2})(?:T(\d{2}:\d{2}))?', s)
    if not m:
        return s
    date = f'{m.group(1)}.{m.group(2)}.{m.group(3)}'
    return f'{date} {m.group(4)}' if (with_time and m.group(4)) else date


def collect_recruiter(spec):
    """api-recruiter.recruiter.co.kr/position/v1/jobflex 에서 접수중(IN_SUBMISSION) 공고만 모두 받는다.

    호스트 식별에 prefix 헤더(<company>.recruiter.co.kr)를 쓴다. 접수마감(POST_SUBMISSION)은 아예 요청에서 뺀다.
    """
    host = (urllib.parse.urlsplit(spec.url).hostname or '').lower()
    if not host:
        raise HttpCollectError(f'{spec.code} 호스트를 해석하지 못했습니다: {spec.url}')

    headers = {'prefix': host, 'Referer': f'https://{host}/'}
    rows, total_count, seen_raw = [], None, 0
    for page in range(1, MAX_PAGES + 1):
        payload = {
            'pageableRq': {'page': page, 'size': 50, 'sort': ['JOBFLEX_SORT']},
            'filter': {
                'keyword': '',
                'tagSnList': [], 'jobGroupSnList': [], 'careerTypeList': [],
                'regionSnList': [], 'submissionStatusList': ['IN_SUBMISSION'],
                'openStatusList': [], 'resumeLanguageTypeList': [],
            },
        }
        data = _post_json(RECRUITER_API_URL, payload, headers=headers)
        if not isinstance(data, dict) or 'list' not in data or 'pagination' not in data:
            raise HttpCollectError(f'{spec.code} recruiter 응답 모양이 바뀌었습니다')
        pg = data['pagination'] or {}
        items = data['list'] or []
        total_count = int(pg.get('totalCount') or 0)
        total_pages = int(pg.get('totalPages') or 0)

        for it in items:
            if it.get('submissionStatus') != 'IN_SUBMISSION':
                continue
            sn = it.get('positionSn')
            title = ' '.join(str(it.get('title') or '').split())
            if not sn or not title:
                continue
            url = (spec.link_template or f'https://{host}/career/jobs/{{}}').format(sn)
            start = _recruiter_dt(it.get('startDateTime'), with_time=False)
            end = _recruiter_dt(it.get('endDateTime'), with_time=True)
            meta = f'{start} ~ {end}'.strip(' ~')
            rows.append(_row(spec, title, url, meta))

        seen_raw += len(items)
        if not items or page >= total_pages or seen_raw >= total_count:
            break

    if total_count is not None and seen_raw < total_count:
        raise HttpCollectError(f'{spec.code} 목록을 다 받지 못했습니다({seen_raw}/{total_count}건)')
    return rows


# SiteSpec.http 값 → 수집 함수
COLLECTORS = {
    'naver_style': collect_naver_style,
    'greeting': collect_greeting,
    'daangn': collect_daangn,
    'ninehire': collect_ninehire,
    'toss': collect_toss,
    'mobis': collect_mobis,
    'recruiter': collect_recruiter,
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
