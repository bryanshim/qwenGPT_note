import http.client
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import auth
import rag

ROOT = Path(__file__).resolve().parent
API_URL = os.environ.get('QWEN_API_URL', 'http://localhost:11434').rstrip('/')
MODEL = os.environ.get('QWEN_MODEL', 'qwen3:4b')
ADMIN_URL = os.environ.get('ADMIN_URL', 'http://ingest:8002').rstrip('/')
# GPU 모니터링 대시보드(Grafana). 로그인한 사용자에게만 /grafana/ 로 중계합니다.
GRAFANA = urlsplit(os.environ.get('GRAFANA_URL', 'http://grafana:3000'))
# 중계할 때 그대로 넘기면 안 되는 연결 관련 헤더
HOP_HEADERS = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization', 'te', 'trailer',
               'transfer-encoding', 'upgrade', 'content-length'}
UPLOAD_LIMIT = int(os.environ.get('UPLOAD_MAX_BYTES', str(50 * 1024 * 1024))) + 8192
# 모델을 메모리에 붙잡아 둬야 질문마다 재적재로 수 초를 잃지 않습니다.
KEEP_ALIVE = os.environ.get('OLLAMA_KEEP_ALIVE', '30m').strip()
# -1 이면 계속 올려 둡니다. Ollama는 숫자로 받아야 하므로 바꿔 넘깁니다.
KEEP_ALIVE = int(KEEP_ALIVE) if KEEP_ALIVE.lstrip('-').isdigit() else KEEP_ALIVE
NUM_CTX = int(os.environ.get('OLLAMA_NUM_CTX', '8192'))
# 추론 토큰도 이 상한에 포함됩니다. 너무 낮으면 추론 도중에 끊겨 답변이 비어 버립니다.
NUM_PREDICT = int(os.environ.get('OLLAMA_NUM_PREDICT', '4096'))
# /no_think 는 Qwen3 전용 표시입니다. instruct 계열이나 Gemma 등 다른 모델에 붙이면 질문에 그대로 섞입니다.
NO_THINK_HINT = MODEL.lower().startswith('qwen3') and 'instruct' not in MODEL.lower()
# 이미지가 붙은 질문은 비전 모델로 넘깁니다. 텍스트 모델은 그림을 보지 못합니다.
VISION_MODEL = os.environ.get('QWEN_VISION_MODEL', 'qwen2.5vl:3b')
VISION_ENABLED = os.environ.get('VISION_ENABLED', '1') not in ('0', 'false', 'False')
# false: 추론을 끕니다(혼합형 모델 qwen3:14b 등). auto: Ollama 기본값에 맡깁니다(추론 전용 모델).
THINK_OFF = os.environ.get('OLLAMA_THINK', 'false').strip().lower() in ('false', '0', 'off', 'no')
MAX_BODY = int(os.environ.get('CHAT_MAX_BODY', str(16 * 1024 * 1024)))
MAX_IMAGES = int(os.environ.get('CHAT_MAX_IMAGES', '4'))
_THINKING = {}


def supports_thinking(model):
    """Ollama에 모델이 추론(thinking) 기능을 가졌는지 묻고 기억해 둡니다."""
    if model not in _THINKING:
        try:
            request = Request(API_URL + '/api/show', data=json.dumps({'model': model}).encode(),
                              headers={'Content-Type': 'application/json'})
            with urlopen(request, timeout=10) as response:
                _THINKING[model] = 'thinking' in (json.loads(response.read()).get('capabilities') or [])
        except (HTTPError, URLError, TimeoutError, OSError, ValueError):
            # 확인하지 못하면 다음 요청에서 다시 묻습니다. 추론 기능이 없는 모델에 think를 보내면 오류가 납니다.
            return False
    return _THINKING[model]


def think_off(model):
    """추론을 꺼야 하는 모델인지. qwen3:14b·gemma4 같은 혼합형은 끄지 않으면 숨은 추론으로 답이 크게 늦어집니다."""
    return THINK_OFF and supports_thinking(model)


def final_answer(content):
    # Some Ollama templates omit the opening tag but still emit </think>.
    if '</think>' in content:
        content = content.rsplit('</think>', 1)[1]
    if '<think>' in content:
        content = content.split('<think>', 1)[0]
    return content.strip()


class ThinkStripper:
    """스트리밍 중에 <think>...</think> 구간을 걷어냅니다.

    태그가 청크 경계에 걸쳐 도착할 수 있으므로, 태그의 앞부분이 될 수 있는
    꼬리는 내보내지 않고 다음 청크와 합쳐서 판단합니다.
    """

    OPEN, CLOSE = '<think>', '</think>'

    def __init__(self):
        self.pending = ''
        self.inside = False
        self.started = False

    def feed(self, text):
        self.pending += text
        out = ''
        while True:
            if self.inside:
                index = self.pending.find(self.CLOSE)
                if index < 0:
                    self.pending = self.pending[-(len(self.CLOSE) - 1):]
                    return self._lead(out)
                self.pending = self.pending[index + len(self.CLOSE):]
                self.inside = False
                continue
            index = self.pending.find(self.OPEN)
            if index >= 0:
                out += self.pending[:index]
                self.pending = self.pending[index + len(self.OPEN):]
                self.inside = True
                continue
            hold = self._partial_tail()
            cut = len(self.pending) - hold
            out += self.pending[:cut]
            self.pending = self.pending[cut:]
            return self._lead(out)

    def flush(self):
        rest = '' if self.inside else self.pending
        self.pending = ''
        return self._lead(rest)

    def _partial_tail(self):
        """끝부분이 '<think>' 또는 '</think>'의 시작일 수 있으면 그만큼 보류합니다."""
        for size in range(min(len(self.CLOSE), len(self.pending)), 0, -1):
            tail = self.pending[-size:]
            if self.OPEN.startswith(tail) or self.CLOSE.startswith(tail):
                return size
        return 0

    def _lead(self, text):
        # 추론 블록 뒤의 빈 줄이 답변 앞에 붙지 않게 합니다.
        if not self.started:
            text = text.lstrip()
            if text:
                self.started = True
        return text


def strip_message(message):
    """모델에 넘길 필드만 남깁니다. UI가 붙이는 sources, images는 따로 처리합니다."""
    return {'role': message['role'], 'content': message['content']}


IMAGE_TIMEOUT = float(os.environ.get('IMAGE_STEP_TIMEOUT', '180'))
MAX_IMAGE_QUERIES = int(os.environ.get('IMAGE_MAX_QUERIES', '10'))

DESCRIBE_PROMPT = (
    '첨부된 이미지의 내용을 텍스트로 옮겨 적으세요. 글자는 한 글자도 빠뜨리거나 바꾸지 말고 그대로 옮기고, '
    '표는 반드시 머리글 행을 포함한 마크다운 표(| 열 | 열 |)로 옮겨 열이 섞이지 않게 하세요. 목록은 목록으로 옮기세요. 글자가 없는 사진이나 그림이면 무엇이 보이는지 자세히 묘사하세요. '
    '설명이나 의견은 덧붙이지 말고 옮긴 내용만 출력하세요.'
)
PLAN_PROMPT = (
    '사용자 질문과 사용자가 첨부한 이미지의 내용을 보고, 답하려면 이미지 밖의 정보(웹 검색)가 필요한지 판단하세요.\n'
    '- 이미지 안의 내용만으로 답할 수 있으면(읽기, 요약, 번역, 설명 등) {"search": false, "items": []}\n'
    '- 이미지에 없는 사실(가격, 출시일, 무게, 사양, 최신 정보 등)을 물으면 search를 true로 하고 검색어를 만드세요.\n'
    '- items: 질문 대상인 항목의 정식 이름 목록(이미지 순서, 항목당 하나). 표라면 이름 열의 값만 쓰고, '
    '다른 열(함께 쓰는 장비, 수치, 평점 등)의 값은 절대 붙이지 마세요. 줄임말은 정식 표기로 바꾸세요(예: 14-24 → 14-24mm). '
    f'최대 {MAX_IMAGE_QUERIES}개.\n'
    '- info: 물어본 정보를 한국어 검색어로(예: "출시일 출시가격 무게"). info_en: 같은 내용을 영어로(예: "release date launch price weight").\n'
    '예) 질문 "이 렌즈들 출시일과 가격", 이미지 표 "| 렌즈 | 바디 | 화각 |\\n| Nikon AF-S 14-24 F2.8G | Z6 II | 14-24mm |\\n| Tokina 14-20 F2 | D500 | 21-30mm |" → '
    '{"search": true, "items": ["Nikon AF-S 14-24mm F2.8G", "Tokina 14-20mm F2"], "info": "출시일 출시가격", "info_en": "release date launch price"}\n'
    '반드시 JSON 한 개만 출력하세요.'
)


def ollama_once(model, messages, images=None, fmt=None, num_predict=2048):
    """스트리밍 없이 한 번 묻고 본문만 돌려줍니다. 이미지 전처리 단계에서 씁니다."""
    messages = [dict(m) for m in messages]
    if images:
        messages[-1]['images'] = images
    payload = {'model': model, 'messages': messages, 'stream': False, 'keep_alive': KEEP_ALIVE,
               'options': {'num_ctx': NUM_CTX, 'num_predict': num_predict, 'temperature': 0}}
    if fmt:
        payload['format'] = fmt
    if think_off(model):
        payload['think'] = False
    request = Request(API_URL + '/api/chat', data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json'})
    with urlopen(request, timeout=IMAGE_TIMEOUT) as response:
        return final_answer(json.loads(response.read()).get('message', {}).get('content', ''))


def describe_images(images):
    """비전 모델로 이미지 속 글자·표를 텍스트로 옮깁니다."""
    return ollama_once(VISION_MODEL, [{'role': 'user', 'content': DESCRIBE_PROMPT}], images=images, num_predict=3072)


def plan_image_search(question, transcript):
    """이미지 밖 정보가 필요한지, 필요하면 무엇을 검색할지 텍스트 모델에 묻습니다."""
    content = f'[사용자 질문]\n{question}\n\n[첨부 이미지 내용]\n{transcript[:6000]}'
    try:
        raw = ollama_once(MODEL, [{'role': 'system', 'content': PLAN_PROMPT}, {'role': 'user', 'content': content}],
                          fmt='json', num_predict=1024)
        plan = json.loads(raw)
    except (ValueError, HTTPError, URLError, TimeoutError, OSError) as exc:
        print(f'검색 계획 실패: {exc}', flush=True)
        return []
    if not isinstance(plan, dict) or not plan.get('search'):
        return []
    items = [i.strip() for i in plan.get('items') or [] if isinstance(i, str) and i.strip()]
    items = list(dict.fromkeys(items))[:MAX_IMAGE_QUERIES]
    info = str(plan.get('info') or '').strip()
    info_en = str(plan.get('info_en') or '').strip()
    # 사양·출시 정보는 영문 자료가 풍부해 영어로 먼저 찾고, 없을 때만 한국어로 다시 찾습니다.
    queries = lambda item: [q for q in (f'{item} {info_en}'.strip() if info_en else '', f'{item} {info}'.strip()) if q]
    return [(item, queries(item)) for item in items]


def collect_images(messages):
    """마지막 사용자 메시지에 붙은 이미지를 base64 목록으로 돌려줍니다."""
    if not VISION_ENABLED:
        return []
    for message in reversed(messages):
        if message.get('role') != 'user':
            continue
        images = message.get('images')
        if not images:
            return []
        if not isinstance(images, list) or len(images) > MAX_IMAGES:
            raise ValueError(f'이미지는 한 번에 {MAX_IMAGES}장까지 보낼 수 있습니다.')
        cleaned = []
        for image in images:
            if not isinstance(image, str) or not image.strip():
                raise ValueError('이미지 형식이 올바르지 않습니다.')
            # data URL로 와도 받도록 접두사를 떼어냅니다.
            cleaned.append(image.split(',', 1)[1] if image.startswith('data:') else image)
        return cleaned
    return []


FILES = {
    '/': ('index.html', 'text/html; charset=utf-8'),
    '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
    '/style.css': ('style.css', 'text/css; charset=utf-8'),
    '/docs': ('docs.html', 'text/html; charset=utf-8'),
    '/docs.js': ('docs.js', 'text/javascript; charset=utf-8'),
    '/gpu': ('gpu.html', 'text/html; charset=utf-8'),
    '/markdown.js': ('markdown.js', 'text/javascript; charset=utf-8'),
    '/auth.css': ('auth.css', 'text/css; charset=utf-8'),
    '/session.js': ('session.js', 'text/javascript; charset=utf-8'),
}
# 로그인 화면이 쓰는 파일은 로그인 전에도 열려야 합니다.
PUBLIC_FILES = {'/auth.css'}
# 문서를 올려 가르치는 기능과 사용자 관리는 관리자만 씁니다.
ADMIN_PATHS = ('/admin',)


def is_grafana(path):
    return path == '/grafana' or path.startswith('/grafana/')


def admin_only(path):
    return any(path == prefix or path.startswith(prefix + '/') for prefix in ADMIN_PATHS)


class Handler(BaseHTTPRequestHandler):
    def authorize(self, path):
        """로그인·권한을 확인합니다. 통과하면 사용자, 막히면 응답을 보내고 None."""
        try:
            user = auth.current_user(self)
        except Exception as exc:
            print(f'인증 DB 오류: {exc}', flush=True)
            self.error_json(503, '로그인 서버(DB)에 연결할 수 없습니다. 잠시 후 다시 시도해 주세요.')
            return None
        if not user:
            if path.startswith('/api/') or self.command != 'GET':
                self.error_json(401, '로그인이 필요합니다. 페이지를 새로고침해 다시 로그인해 주세요.')
            else:
                auth.redirect(self, '/login')
            return None
        if admin_only(path) and user['role'] != 'admin':
            self.error_json(403, '관리자만 사용할 수 있습니다.')
            return None
        return user

    def handle_auth_page(self, path):
        """로그인·가입 화면. 처리했으면 True."""
        if path not in ('/login', '/signup'):
            return False
        if not auth.ENABLED:
            auth.redirect(self, '/')
            return True
        try:
            if self.command == 'POST':
                (auth.login if path == '/login' else auth.signup)(self)
            elif auth.current_user(self):
                auth.redirect(self, '/')
            elif path == '/signup':
                auth.signup_page(self)
            else:
                auth.show_login(self)
        except Exception as exc:
            print(f'인증 DB 오류: {exc}', flush=True)
            self.error_json(503, '로그인 서버(DB)에 연결할 수 없습니다. 잠시 후 다시 시도해 주세요.')
        return True

    def do_GET(self):
        path = urlsplit(self.path).path
        if self.handle_auth_page(path):
            return
        if path not in PUBLIC_FILES:
            user = self.authorize(path)
            if not user:
                return
        if path == '/api/session':
            self.send_json(200, {'auth': auth.ENABLED, 'login_id': user['login_id'], 'role': user['role']})
            return
        if path == '/admin':
            if not auth.ENABLED:
                auth.redirect(self, '/')
                return
            auth.admin_page(self, user)
            return
        if path.startswith('/api/documents'):
            self.proxy('GET')
            return
        if is_grafana(path):
            self.proxy_grafana()
            return
        entry = FILES.get(path)
        if not entry:
            self.send_error(404)
            return
        content = (ROOT / entry[0]).read_bytes()
        if entry[0].endswith('.html') and path not in PUBLIC_FILES:
            # 화면이 로그인 사용자를 알 수 있게 세션 정보를 심어 둡니다.
            session = json.dumps({'auth': auth.ENABLED, 'login_id': user['login_id'], 'role': user['role'], 'model': MODEL},
                                 ensure_ascii=False).replace('<', '\\u003c')
            content = content.replace(b'<!--SESSION-->', f'<script>window.QWEN_SESSION={session};</script>'.encode())
        self.send_response(200)
        self.send_header('Content-Type', entry[1])
        self.send_header('Content-Length', str(len(content)))
        # 헤더가 없으면 브라우저가 임의로 캐시해 고친 화면이 반영되지 않습니다.
        self.send_header('Cache-Control', 'no-cache, must-revalidate')
        self.end_headers()
        self.wfile.write(content)

    def do_DELETE(self):
        path = urlsplit(self.path).path
        if not self.authorize(path):
            return
        if path.startswith('/api/documents/'):
            self.proxy('DELETE')
            return
        self.send_error(404)

    def proxy(self, method):
        """문서 관리 요청을 ingest 서비스로 그대로 전달합니다."""
        length = int(self.headers.get('Content-Length', '0') or 0)
        if length > UPLOAD_LIMIT:
            self.error_json(413, '파일이 너무 큽니다.')
            return
        body = self.rfile.read(length) if length else None
        request = Request(ADMIN_URL + self.path[len('/api'):], data=body, method=method)
        if self.headers.get('Content-Type'):
            request.add_header('Content-Type', self.headers['Content-Type'])
        try:
            with urlopen(request, timeout=600) as upstream:
                status, data = upstream.status, upstream.read()
        except HTTPError as exc:
            status, data = exc.code, exc.read()
        except (URLError, TimeoutError, OSError):
            self.error_json(502, '문서 관리 서비스에 연결할 수 없습니다.')
            return
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def proxy_grafana(self):
        """GPU 모니터링 화면(Grafana)을 그대로 중계합니다. 호출 전에 로그인을 확인합니다."""
        length = int(self.headers.get('Content-Length', '0') or 0)
        if length > MAX_BODY:
            self.error_json(413, '요청이 너무 큽니다.')
            return
        body = self.rfile.read(length) if length else None
        # Host는 그대로 넘겨야 Grafana의 출처 검사(CSRF)를 통과합니다. 채팅 로그인 쿠키는 넘기지 않습니다.
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_HEADERS and k.lower() != 'cookie'}
        cookies = [c.strip() for c in self.headers.get('Cookie', '').split(';')
                   if c.strip() and not c.strip().startswith(auth.SESSION_COOKIE + '=')]
        if cookies:
            headers['Cookie'] = '; '.join(cookies)
        connection = http.client.HTTPConnection(GRAFANA.hostname, GRAFANA.port or 80, timeout=60)
        try:
            connection.request(self.command, self.path, body=body, headers=headers)
            upstream = connection.getresponse()
            data = upstream.read()
        except (OSError, http.client.HTTPException):
            self.error_json(502, 'GPU 모니터링(Grafana)에 연결할 수 없습니다. grafana 컨테이너 상태를 확인해 주세요.')
            return
        finally:
            connection.close()
        self.send_response(upstream.status)
        for key, value in upstream.getheaders():
            if key.lower() not in HOP_HEADERS and key.lower() not in ('server', 'date'):
                self.send_header(key, value)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(data)

    def do_POST(self):
        path = urlsplit(self.path).path
        if self.handle_auth_page(path):
            return
        user = self.authorize(path)
        if not user:
            return
        if is_grafana(path):
            self.proxy_grafana()
            return
        if path == '/logout':
            auth.logout(self, user)
            return
        if path in ('/admin/approve', '/admin/reject'):
            auth.admin_decision(self, user, 'approve' if path.endswith('approve') else 'reject')
            return
        if path.startswith('/api/documents'):
            self.proxy('POST')
            return
        if path != '/api/chat':
            self.send_error(404)
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= MAX_BODY:
                raise ValueError('요청 크기가 올바르지 않습니다.')
            body = json.loads(self.rfile.read(length))
            messages = body.get('messages')
            if not isinstance(messages, list) or not messages or any(not isinstance(m, dict) or m.get('role') not in ('user', 'assistant') or not isinstance(m.get('content'), str) for m in messages):
                raise ValueError('대화 형식이 올바르지 않습니다.')
            images = collect_images(messages)
            question = next((m['content'] for m in reversed(messages) if m['role'] == 'user'), '')
            # 앞선 답변을 표로 바꿔 달라는 식의 요청은 새로 검색하지 않습니다.
            follow_up = rag.is_follow_up(question, messages)
            ollama = not API_URL.endswith('/v1')
            transcript = ''
            if images and ollama:
                # 이미지 질문: 비전 모델로 글자·표를 옮기고, 이미지 밖 정보를 묻는 질문이면
                # 항목별로 웹 검색한 뒤 텍스트 모델이 함께 보고 답합니다.
                try:
                    transcript = describe_images(images)
                except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
                    print(f'이미지 읽기 실패, 비전 모델이 직접 답합니다: {exc}', flush=True)
                hits = []
                if transcript and rag.WEB_ENABLED:
                    plan = plan_image_search(question, transcript)
                    print(f'이미지 질문 검색: {plan}', flush=True)
                    hits = rag.multi_web_search(plan)
            else:
                hits = [] if (follow_up or images) else rag.search(question, messages)
            # UI가 함께 보내는 sources 같은 부가 필드는 모델로 넘기지 않습니다.
            payload = {'model': MODEL, 'messages': [strip_message(m) for m in messages], 'stream': True}
            if transcript:
                payload['messages'][-1]['content'] += f'\n\n[첨부 이미지 내용]\n{transcript}'
            elif images:
                payload['model'] = VISION_MODEL
                payload['messages'][-1]['images'] = images
            payload['messages'].insert(0, {'role': 'system',
                                           'content': rag.build_system_prompt(hits, follow_up, bool(images), bool(transcript))})
            if ollama:
                # qwen3:14b 같은 혼합형 모델은 think=False로 추론을 꺼야 합니다. 끄지 않으면 보이지 않는
                # 추론을 수백 토큰 생성해 답이 수십 초 늦어집니다. 추론 전용 모델(예: qwen3:4b 2507판)은
                # think=False를 주면 추론이 본문에 섞이므로 OLLAMA_THINK=auto 로 두세요.
                if think_off(payload['model']):
                    payload['think'] = False
                payload['keep_alive'] = KEEP_ALIVE
                # 추론이 길어져도 답변이 무한정 늘어지지 않게 상한을 둡니다.
                payload['options'] = {'num_ctx': NUM_CTX, 'num_predict': NUM_PREDICT}
                # Qwen3 templates in older Ollama builds also need this switch.
                for message in payload['messages']:
                    if message['role'] == 'assistant':
                        message['content'] = final_answer(message['content'])
                if NO_THINK_HINT and payload['model'] == MODEL:
                    for message in reversed(payload['messages']):
                        if message['role'] == 'user':
                            message['content'] += '\n/no_think'
                            break
            else:
                payload['chat_template_kwargs'] = {'enable_thinking': False}
            request = Request(API_URL + ('/api/chat' if ollama else '/chat/completions'), data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + os.environ.get('QWEN_API_KEY', 'EMPTY')})
            upstream = urlopen(request, timeout=300)
        except (ValueError, TypeError) as exc:
            self.error_json(400, str(exc))
            return
        except (HTTPError, URLError, TimeoutError, OSError):
            self.error_json(502, 'Qwen 서버에 연결할 수 없습니다. 서버 실행 상태와 QWEN_API_URL 설정을 확인해 주세요.')
            return
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache')
        self.end_headers()
        try:
            if hits:
                event = {'sources': rag.source_summary(hits), 'choices': [{'delta': {}}]}
                self.wfile.write(('data: ' + json.dumps(event, ensure_ascii=False) + '\n\n').encode())
                self.wfile.flush()
            stripper = ThinkStripper()
            with upstream:
                for line in upstream:
                    if ollama:
                        if not line.strip():
                            continue
                        chunk = json.loads(line)
                        if chunk.get('error'):
                            event = {'error': chunk['error']}
                        else:
                            # thinking 필드는 버리고 본문만 내보냅니다.
                            text = stripper.feed(chunk.get('message', {}).get('content', ''))
                            if chunk.get('done'):
                                text += stripper.flush()
                            if not text and not chunk.get('done'):
                                continue
                            event = {'choices': [{'delta': {'content': text}}]}
                        line = ('data: ' + json.dumps(event, ensure_ascii=False) + '\n\n').encode()
                        if chunk.get('done'):
                            line += b'data: [DONE]\n\n'
                    self.wfile.write(line)
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (OSError, TimeoutError):
            try:
                self.wfile.write(('data: ' + json.dumps({'error': '응답 연결이 끊어졌습니다. 다시 시도해 주세요.'}) + '\n\n').encode())
                self.wfile.flush()
            except OSError:
                pass

    def error_json(self, status, message):
        self.send_json(status, {'error': message})

    def send_json(self, status, payload):
        data = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == '__main__':
    port = int(os.environ.get('PORT', '3000'))
    if auth.ENABLED:
        # 테이블이 없으면 만듭니다. DB에 닿지 않으면 컨테이너가 재시작하며 다시 시도합니다.
        auth.initialize_database()
        print(f'로그인 사용: MySQL DB {auth.DATABASE_NAME}', flush=True)
    else:
        print('로그인 없이 실행합니다 (AUTH_ENABLED=0)', flush=True)
    print(f'Qwen Chat: http://localhost:{port}', flush=True)
    ThreadingHTTPServer(('0.0.0.0', port), Handler).serve_forever()
