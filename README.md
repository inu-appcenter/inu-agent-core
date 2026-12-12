<div align="center">

# inu-agent-core

인천대학교 AI 캠퍼스 비서 **챗불이 에이전트**의 서버입니다.<br />
학생의 질문을 해석해 학교 API·도서관·학칙 검색 같은 도구를 고르고 실행한 뒤, 답변과 화면 카드를 스트리밍합니다.

![Python](https://img.shields.io/badge/Python-3776AB?style=flat-square&logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?style=flat-square&logo=fastapi&logoColor=white)
![vLLM](https://img.shields.io/badge/vLLM-30A2FF?style=flat-square)
![Redis](https://img.shields.io/badge/Redis-DC382D?style=flat-square&logo=redis&logoColor=white)
![MCP](https://img.shields.io/badge/MCP-000000?style=flat-square)

</div>

<br />

<p align="center"><img src="docs/images/answer-mobile.png" width="320" alt="도서관 좌석 질의 응답" /></p>
<p align="center"><sub>"학산도서관 열람실 남은 좌석 알려줘": 도서관 도구 실행 후 표로 답변 (<a href="https://github.com/inu-appcenter/inu-agent-web">inu-agent-web</a> 화면)</sub></p>

## 무엇을 하나

INTIP, 유니돔 같은 앱센터 서비스와 포털·이러닝·도서관 같은 학교 시스템은 따로 흩어져 있습니다. 챗불이 에이전트는 "내 이번 학기 과제 마감 언제야?", "열람실 자리 있어?", "졸업까지 몇 학점 남았어?" 같은 질문을 받아 필요한 시스템을 찾아 호출하고, 결과를 답변과 카드로 정리합니다.

학교 시스템에 학생 계정으로 로그인해야 하는 작업이 문제입니다. 서버가 학생 비밀번호를 받아 대신 로그인하면 개인정보를 서버가 쥐게 되고, 한 서버 IP에서 요청이 몰리면 학교 방화벽에 막힐 수도 있습니다. 그래서 이 서버는 **무엇을 호출할지까지만 정하고**, 실제 로그인과 요청은 학생 기기(앱의 숨은 웹뷰 또는 Chrome 확장)가 하도록 나눴습니다.

## 요청 처리 흐름

```mermaid
sequenceDiagram
    participant W as inu-agent-web
    participant C as inu-agent-core
    participant D as 학생 기기<br/>(앱 · 확장)
    participant S as 학교 시스템
    W->>C: POST /api/v1/chat/stream
    C->>C: 도구 검색 → 상위 몇 개만 LLM에 전달
    C-->>W: THINKING · STATUS
    alt 서버에서 실행할 수 있는 도구 (공개 API, 학칙 검색)
        C->>C: 도구 실행
    else 학생 계정이 필요한 도구 (ERP, LMS, 도서관 개인)
        C-->>W: ACTION_REQUIRED (실행할 요청 명세)
        W->>D: 브릿지로 전달
        D->>S: 기기에서 로그인 후 요청
        S-->>D: 응답
        D-->>W: 결과
        W->>C: POST /api/v1/chat/action-callback
    end
    C-->>W: CARD · TOKEN · DONE
```

## 구성

### 도구 검색 (Tool Retriever)

호출할 수 있는 도구는 [inu-portal-server](https://github.com/inu-appcenter/inu-portal-server)의 OpenAPI 문서(`/v3/api-docs`)에서 읽어 와 자동으로 등록하고, 여기에 도서관 좌석, 학칙 검색(INUChat), 빈자리 알림, 학교 페이지 탐색, 기기 실행 액션을 더합니다. 도구가 많아 전부 LLM에 넘기면 엉뚱한 도구를 부르는 일이 잦았습니다.

그래서 서버가 뜰 때 도구 설명을 임베딩해 메모리에 인덱스를 만들고, 질문마다 코사인 유사도와 키워드 일치를 합쳐 상위 몇 개만 LLM에 넘깁니다(`app/orchestrator/retriever.py`). 이전 대화 몇 턴을 질문에 붙여서 검색하기 때문에 "이메일은?"처럼 짧은 후속 질문도 앞에서 말한 대상을 기준으로 도구를 찾습니다.

### 오케스트레이터

| 모듈 | 역할 |
|---|---|
| `retriever.py` | 질문에 맞는 도구 검색 |
| `router.py` | 질문 속 학과·교수·과목 같은 대상을 API 파라미터 값과 맞춤 |
| `slot_filler.py` | 도구에 꼭 필요한 값(학기, 과목 등)이 빠졌으면 선택지 칩으로 되물음 |
| `engine.py` | LLM 도구 호출 루프, 결과를 보고 다음 도구 결정, 서비스 범위 밖 질문 거절 |
| `drill_down.py` | 목록만 받아 온 검색 결과에서 상위 항목의 본문을 병렬로 더 가져옴 |
| `card_synthesizer.py` | 도구 결과로 화면 카드(`LIST_CARD`, `METRIC_CARD`, `STATUS_CARD`, `ACTION_CARD`, `COMPONENT_CARD`) 생성 |
| `session_store.py` | 대화 세션 저장 (Redis, 없으면 메모리) |

### 개인정보 보호

- 학생 비밀번호는 이 서버로 오지 않습니다. 기기 실행이 필요한 요청은 명세만 내려보냅니다.
- LLM이나 외부 학칙 검색에 넘기기 전에 이름, 전체 학번, 전화번호, 주민번호, 이메일을 가립니다(`app/core/anonymizer.py`).
- 기기가 보내온 ERP 원본 응답(Nexacro SSV)은 서버에서 파싱해 필요한 값만 씁니다. 학교 ERP 화면이 바뀌어도 앱을 다시 배포하지 않고 서버만 고치면 됩니다.

### 액션 규칙

기기에서 실행할 요청(포털 학적 조회, LMS 과제, 도서관 좌석 연장 등)은 액션 규칙으로 관리합니다(`app/rules/catalog.py`). 학교 쪽 주소나 파라미터가 바뀌면 `PUT /api/v1/rules/{action_id}`로 앱 배포 없이 고칠 수 있습니다.

### MCP

`/mcp`에서 같은 도구들을 MCP(JSON-RPC 2.0, HTTP·SSE)로도 노출합니다. 다른 AI 서버가 이 도구들을 가져다 쓸 수 있습니다.

## API

| 메서드 | 경로 | 설명 |
|---|---|---|
| `POST` | `/api/v1/chat/stream` | 질문을 받아 SSE로 응답 (`THINKING`, `STATUS`, `CARD`, `TOKEN`, `ACTION_REQUIRED`, `DONE`) |
| `POST` | `/api/v1/chat/action-callback` | 기기 실행 결과를 받아 대화 이어 가기 |
| `POST` | `/api/v1/action/report` | 기기 실행 결과를 받아 카드 생성 |
| `GET`·`PUT` | `/api/v1/rules`, `/api/v1/rules/{action_id}` | 액션 규칙 조회, 수정 |
| `GET` | `/api/v1/health` | 상태 확인 |

## 프로젝트 구조

```
app
├── api/v1          # chat, action, rules, health
├── orchestrator    # 도구 검색, 대상 매칭, 슬롯 채우기, 실행 루프, 카드 합성
├── tools           # OpenAPI 커넥터, 도서관, 학칙(INUChat), 빈자리 알림, 학교 페이지 탐색, 기기 액션
├── rules           # 기기 실행 액션 규칙
├── llm             # OpenAI 호환 클라이언트(vLLM), 임베딩, 스키마
├── core            # 설정, 로깅, 개인정보 마스킹, SSV 파서
└── mcp             # MCP 서버
scripts             # 에이전트 평가 스크립트
tests               # pytest
```

## 시작하기

Python 3.11 이상이 필요합니다.

```bash
cp .env.example .env      # LLM_BASE_URL, LLM_API_KEY, LLM_MODEL_NAME, INU_PORTAL_SERVER_URL 등
python -m venv venv
source venv/bin/activate  # Windows: .\venv\Scripts\activate
pip install -r requirements.txt
uvicorn app.main:app --port 8000 --reload
```

학칙·규정 근거 검색(`search_knowledge`)을 쓰려면 `.env`에 `AI_SERVER_INTERNAL_API_KEY`를 넣습니다. AI 서버의 `POST {INUCHAT_BASE_URL}/inuchat/retrieve`를 부를 때 `Authorization: Bearer` 값으로 씁니다. 비워 두면 이 도구는 꺼지고, 예전처럼 `/inuchat/chat`이 만든 답변을 받아 씁니다.

```bash
pytest                    # 단위·통합 테스트
docker compose up -d      # 서버 + Redis
```

### 배포

GitHub Actions가 Docker 이미지를 빌드해 Docker Hub에 올리고, SSH로 학교 서버에 배포합니다. `main`은 운영(`cicd-prod.yml`), `develop`·`dev`는 개발(`cicd-dev.yml`)로 나갑니다.

<details>
<summary>필요한 GitHub Secrets</summary>

| 분류 | 키 | 설명 |
|---|---|---|
| Docker Hub | `USERNAME`, `TOKEN`, `PROJECT_NAME` | 계정, 액세스 토큰, 이미지 이름 |
| 서버 SSH | `HOST_ADDRESS`, `SERVER_USERNAME`, `SERVER_KEY`, `SERVER_PORT`, `MOUNT_PATH` | 배포 대상 서버와 경로 |
| 앱 환경 | `ENV_PROD`, `ENV_DEV` | `.env` 파일 내용 전체 |

</details>

## 관련 저장소

| 저장소 | 역할 |
|---|---|
| [inu-agent-web](https://github.com/inu-appcenter/inu-agent-web) | 채팅 화면 |
| [inu-action-core](https://github.com/inu-appcenter/inu-action-core) | 기기에서 액션을 검증·실행하는 공용 코어 |
| [inu-campus-extension](https://github.com/inu-appcenter/inu-campus-extension) | PC에서 기기 역할을 하는 Chrome 확장 |
| [inu-portal-server](https://github.com/inu-appcenter/inu-portal-server) | 도구로 쓰는 INTIP API |
| [AppCenter-AI-Server](https://github.com/inu-appcenter/AppCenter-AI-Server) | 학칙·공지 검색(INUChat) |

<br />

<div align="center">
  <sub>인천대학교 앱센터 · <a href="https://github.com/inu-appcenter">inu-appcenter</a></sub>
</div>
