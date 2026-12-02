"""호스트 LLM 게이트웨이(Unix 도메인 소켓) 클라이언트.

이 저장소에는 API 키·구독 토큰·CLI 실행 코드를 일절 두지 않는다.
settings.LLM_GATEWAY_SOCKET 이 지정된 환경에서만 소켓으로 구조화된 공고 판정 요청을 보내고,
비어 있는 환경(로컬 개발 등)에서는 1차 키워드 매칭만으로 기존과 똑같이 동작한다.
"""

import json
import os
import socket

from django.conf import settings

DEFAULT_SOCKET_TIMEOUT = 65.0
MAX_RESPONSE_BYTES = 65536


class LlmGatewayError(RuntimeError):
    """호스트 LLM 게이트웨이 통신·판정 실패."""

    def __init__(self, message, error_code=''):
        super().__init__(message)
        self.error_code = error_code


def socket_path():
    return (getattr(settings, 'LLM_GATEWAY_SOCKET', '') or '').strip()


def is_configured():
    """소켓 경로가 설정돼 있는지. 웹 화면과 알림 파이프라인이 확인한다."""
    path = socket_path()
    return bool(path)


def is_socket_ready():
    """설정된 소켓 파일이 실제로 열려 있는지."""
    path = socket_path()
    return bool(path) and os.path.exists(path)


def evaluate_posting(posting, keywords, filter_prompt='', timeout=DEFAULT_SOCKET_TIMEOUT):
    """공고 1건을 호스트 게이트웨이(kind='job_filter')에 보내 판정 결과를 받는다.

    반환 형태:
        {'match': bool, 'summary': str, 'tech_stack': str, 'reason': str, 'model': str}
    """
    path = socket_path()
    if not path:
        raise LlmGatewayError('LLM_GATEWAY_SOCKET 이 설정되지 않았습니다', error_code='not_configured')

    meta = f'{posting.meta_label} {posting.meta}'.strip() if posting.meta else ''
    jd_text = (posting.jd_text or '').strip()
    payload = {
        'kind': 'job_filter',
        'company': posting.company.name,
        'title': posting.title,
        'meta': meta,
        'url': posting.url,
        'has_detail': bool(jd_text),
        'jd_text': jd_text[:6000],
        'keywords': list(keywords),
        'filter_prompt': (filter_prompt or '')[:1000],
    }

    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(path)
            sock.sendall(json.dumps(payload, ensure_ascii=False).encode('utf-8') + b'\n')
            chunks = []
            received = 0
            while received < MAX_RESPONSE_BYTES:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
                received += len(chunk)
                if b'\n' in chunk:
                    break
    except OSError as exc:
        raise LlmGatewayError(f'게이트웨이 소켓 연결 실패: {exc}', error_code='socket_error') from exc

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

    return {
        'match': bool(resp.get('match')),
        'summary': str(resp.get('summary') or '').strip(),
        'tech_stack': str(resp.get('tech_stack') or '').strip(),
        'reason': str(resp.get('reason') or '').strip(),
        'model': str(resp.get('model') or '').strip(),
    }
