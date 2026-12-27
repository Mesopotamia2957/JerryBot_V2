"""호스트 LLM 게이트웨이(Unix 도메인 소켓) 클라이언트.

이 저장소에는 API 키·구독 토큰·CLI 실행 코드를 일절 두지 않는다.
settings.LLM_GATEWAY_SOCKET 이 지정된 환경에서만 소켓으로 구조화된 공고 판정 요청을 보내고,
비어 있는 환경(로컬 개발 등)에서는 1차 키워드 매칭만으로 기존과 똑같이 동작한다.
"""

import json
import os
import socket

from django.conf import settings

# 게이트웨이는 한 건을 최대 80초(Claude 35초 + 남은 시간 동안 Gemini) 안에 끝낸다(llm_gateway.py GATEWAY_DEADLINE).
# 클라이언트가 그보다 먼저 끊으면 게이트웨이는 계속 돌며 한도만 쓰고 결과는 버려지므로 여유를 둔다.
DEFAULT_SOCKET_TIMEOUT = 100.0
# 소켓 연결 자체는 즉시 되거나 즉시 실패한다. 연결 단계만 짧게 따로 잡아 "데몬 꺼짐"을 빨리 알아챈다.
CONNECT_TIMEOUT = 5.0
MAX_RESPONSE_BYTES = 65536

# error_code 구분:
#   socket_error   — 소켓이 없거나 연결이 거부·끊김. 게이트웨이가 꺼진 것이라 남은 공고도 실패한다.
#   timeout        — 연결은 됐지만 판정이 늦음. LLM 이 일시적으로 느린 것일 수 있어 다음 공고는 계속 시도한다.
#   (게이트웨이가 돌려준 것) quota_exceeded · llm_failed · bad_request · …


class LlmGatewayError(RuntimeError):
    """호스트 LLM 게이트웨이 통신·판정 실패."""

    def __init__(self, message, error_code=''):
        """error_code: socket_error·timeout·quota_exceeded 등. 알림 파이프라인이 이 값으로 폴백·중단을 정한다."""
        super().__init__(message)
        self.error_code = error_code


def socket_path():
    """설정의 게이트웨이 소켓 경로(LLM_GATEWAY_SOCKET). 비어 있으면 LLM 판정을 쓰지 않는 환경."""
    return (getattr(settings, 'LLM_GATEWAY_SOCKET', '') or '').strip()


def is_configured():
    """소켓 경로가 설정돼 있는지. 웹 화면과 알림 파이프라인이 확인한다."""
    path = socket_path()
    return bool(path)


def is_socket_ready():
    """설정된 소켓 파일이 실제로 열려 있는지."""
    path = socket_path()
    return bool(path) and os.path.exists(path)


def _posting_fields(posting):
    """게이트웨이에 보내는 공고 칸(분석·판정 공통). 상세 본문은 6000자까지만."""
    meta = f'{posting.meta_label} {posting.meta}'.strip() if posting.meta else ''
    jd_text = (posting.jd_text or '').strip()
    return {
        'company': posting.company.name,
        'title': posting.title,
        'meta': meta,
        'url': posting.url,
        'has_detail': bool(jd_text),
        'jd_text': jd_text[:6000],
    }


def _request(payload, timeout=DEFAULT_SOCKET_TIMEOUT):
    """게이트웨이에 JSON 한 줄을 보내고 응답 dict 를 받는다. ok 가 아니면 LlmGatewayError(error_code 포함).

    연결 단계는 CONNECT_TIMEOUT 으로 짧게 따로 잡아 "데몬 꺼짐(socket_error)"을 빨리 알아채고,
    응답 대기 중 시간 초과(timeout)와 끊김(socket_error)을 구분한다.
    """
    path = socket_path()
    if not path:
        raise LlmGatewayError('LLM_GATEWAY_SOCKET 이 설정되지 않았습니다', error_code='not_configured')

    chunks = []
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(CONNECT_TIMEOUT)
        try:
            sock.connect(path)
        except OSError as exc:  # 소켓 파일 없음·연결 거부·권한 없음·연결 단계 시간 초과
            raise LlmGatewayError(f'게이트웨이 소켓 연결 실패: {exc}', error_code='socket_error') from exc

        sock.settimeout(timeout)
        try:
            sock.sendall(json.dumps(payload, ensure_ascii=False).encode('utf-8') + b'\n')
            received = 0
            while received < MAX_RESPONSE_BYTES:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
                received += len(chunk)
                if b'\n' in chunk:
                    break
        # TimeoutError(socket.timeout) 는 OSError 의 하위 클래스라 반드시 먼저 잡아야 한다.
        except TimeoutError as exc:
            raise LlmGatewayError(f'게이트웨이 응답 시간 초과({int(timeout)}초)', error_code='timeout') from exc
        except OSError as exc:  # 판정 도중 데몬 재시작 등으로 연결이 끊김
            raise LlmGatewayError(f'게이트웨이 연결 끊김: {exc}', error_code='socket_error') from exc

    raw = b''.join(chunks).splitlines()
    if not raw:
        raise LlmGatewayError('게이트웨이가 빈 응답을 돌려줬습니다', error_code='empty_response')
    try:
        resp = json.loads(raw[0].decode('utf-8'))
    except ValueError as exc:
        raise LlmGatewayError('게이트웨이 응답 JSON 파싱 실패', error_code='bad_json') from exc
    if not isinstance(resp, dict) or not resp.get('ok'):
        err = resp.get('error', '알 수 없는 게이트웨이 오류') if isinstance(resp, dict) else '응답 형식 오류'
        code = resp.get('error_code', '') if isinstance(resp, dict) else ''
        raise LlmGatewayError(err, error_code=code)
    return resp


def evaluate_posting(posting, keywords, filter_prompt='', timeout=DEFAULT_SOCKET_TIMEOUT, byok_user=None):
    """공고 1건을 구독자 조건으로 판정한다(kind='job_filter').

    byok_user(슬랙 ID)를 주면 게이트웨이가 그 사람이 등록한 Gemini 키로, 없으면 운영자 구독으로 판정한다.
    반환: {'match': bool, 'summary': str, 'tech_stack': str, 'reason': str, 'model': str}
    """
    payload = {'kind': 'job_filter', **_posting_fields(posting), 'keywords': list(keywords),
               'filter_prompt': (filter_prompt or '')[:1000]}
    if byok_user:
        payload['byok_user'] = byok_user
    resp = _request(payload, timeout)
    return {
        'match': bool(resp.get('match')),
        'summary': str(resp.get('summary') or '').strip(),
        'tech_stack': str(resp.get('tech_stack') or '').strip(),
        'reason': str(resp.get('reason') or '').strip(),
        'model': str(resp.get('model') or '').strip(),
    }


def extract_posting(posting, timeout=DEFAULT_SOCKET_TIMEOUT):
    """공고 공통 분석(kind='job_extract', 공고당 1번). 운영자 구독으로 돈다.

    반환: {'job_family', 'career_min', 'career_max', 'employment_type', 'tech_stack', 'summary', 'model'}
    """
    resp = _request({'kind': 'job_extract', **_posting_fields(posting)}, timeout)
    return {k: resp.get(k) for k in ('job_family', 'career_min', 'career_max', 'employment_type',
                                     'tech_stack', 'summary', 'model')}


def byok_set(slack_user_id, api_key, provider='gemini'):
    """외부 사용자 AI API 키(Gemini·Claude·GPT)를 게이트웨이에 맡긴다. 게이트웨이가 키로 모델 목록을 불러 확인한다.

    반환: {'provider': '제공자', 'last4': '끝 4자리', 'model': '고른 모델'}. 키가 틀리면 error_code='byok_invalid'.
    키는 이 함수의 인자로만 지나가고 크롤러 DB·로그에는 남기지 않는다.
    """
    resp = _request(
        {'kind': 'byok_set', 'slack_user_id': slack_user_id, 'provider': provider, 'api_key': api_key},
        timeout=40.0,
    )
    return {
        'provider': str(resp.get('provider') or provider),
        'last4': str(resp.get('last4') or ''),
        'model': str(resp.get('model') or ''),
    }


def byok_delete(slack_user_id):
    """게이트웨이에 맡긴 키를 지운다."""
    _request({'kind': 'byok_delete', 'slack_user_id': slack_user_id}, timeout=10.0)
