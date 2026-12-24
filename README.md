# Qwen Chat

ChatGPT 스타일의 한국어 채팅 UI입니다. Python 표준 라이브러리만 사용합니다.

## 실행 화면

### 첫 화면

추천 질문을 누르거나 직접 입력해 대화를 시작합니다. 왼쪽 메뉴에서 새 대화, 문서 관리, GPU 모니터링으로 이동합니다. 상단의 모델 이름과 크기는 `QWEN_MODEL` 설정에 따라 바뀝니다.

![PC 첫 화면](screenshots/home.png)

### 모바일

<img src="screenshots/mobile.png" alt="모바일 첫 화면" width="300">

### 로그인과 가입 신청

`AUTH_ENABLED=1`로 설정하면 로그인 화면이 나타납니다. 가입을 신청한 사용자는 관리자가 승인한 뒤 로그인할 수 있습니다.

| 로그인 | 가입 신청 |
| --- | --- |
| ![로그인 화면](screenshots/login.png) | ![가입 신청 화면](screenshots/signup.png) |

## 실행

```powershell
python server.py
```

브라우저에서 http://localhost:3000 을 엽니다.

로컬 Ollama에서 `ollama run qwen3:4b`로 모델을 준비한 후 실행합니다.

- 서버: `http://localhost:11434` (Ollama)
- 모델: `qwen3:4b`

Ollama 요청에 `think: false`, `stream: false`와 `/no_think`를 지정합니다. 응답에 추론이 섞여 반환되면 `</think>` 뒤의 최종 답변만 표시합니다.

다른 서버를 사용하려면 실행 전에 환경 변수를 설정합니다.

```powershell
$env:QWEN_API_URL = 'http://localhost:11434'
$env:QWEN_MODEL = 'qwen3:4b'
$env:QWEN_API_KEY = 'EMPTY'
$env:PORT = '3000'
python server.py
```

OpenAI 호환 서버는 `QWEN_API_URL`을 `/v1`로 끝나는 주소로 설정합니다.

실시간 답변, 생성 중지, 대화 기록, 답변 복사, 모바일 메뉴를 지원합니다. Enter로 전송하고 Shift+Enter로 줄바꿈합니다. Ctrl+K로 새 대화를 시작합니다. 대화 기록은 현재 브라우저의 localStorage에 저장됩니다. 기록은 서버에 별도로 저장하지 않으며, 답변 요청 시 현재 대화 내용이 설정된 모델 서버로 전송됩니다. 중지 버튼은 브라우저의 응답 수신을 취소하며, 모델 서버의 연산 중단 여부는 해당 서버 구현에 따라 달라집니다.

## Docker + RAG 구성

사내 문서 검색을 붙인 Docker 구성은 [DOCKER.md](DOCKER.md)를 참고하세요.

```powershell
docker compose up -d --build
```
