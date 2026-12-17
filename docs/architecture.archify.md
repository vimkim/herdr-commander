# hcmd auto 상태 사이트는 어떻게 동작하나 {#hcmd-auto-web}

`http://192.168.4.2:8776/`(Tailscale `https://dev2.baboon-rudd.ts.net:8776/`)는 `hcmd auto` 데몬 상태와 **결정 인박스 / Space 현황 / 시스템·로그** 3개 탭을 보여 주고, 토큰 인증 후 권장안 수락이나 직접 지시 명령을 데몬 큐로 전달하는 웹 화면이다.

- 조회 요청(`GET`)은 SQLite WAL(`auto.db`)을 `mode=ro`로만 열어 데몬과 잠금을 다투지 않는다.[](source:snapshot)
- 쓰기 요청(`POST`)은 개인 토큰(`web-token`, `0600`) 인증 뒤 `operator_commands` 큐에 기록하며, 실제 Herdr 전송은 `herdr-commander-auto.service`가 5초 내 검증 후 처리한다.[](source:server)
- Python 표준 라이브러리(`http.server`, `sqlite3`, `hmac`, `json`)만 쓰며 외부 런타임 패키지가 없다.[](source:auth)

@answer scope="dev2 · 192.168.4.2:8776 · Tailscale :8776 · SQLite WAL 큐 · 5초 데몬 실행"
@meta locale=ko
@source server title="src/herdr_commander/web_server.py" url=https://github.com/vimkim/herdr-commander/blob/main/src/herdr_commander/web_server.py
@source snapshot title="src/herdr_commander/web_snapshot.py" url=https://github.com/vimkim/herdr-commander/blob/main/src/herdr_commander/web_snapshot.py
@source auth title="src/herdr_commander/web_auth.py" url=https://github.com/vimkim/herdr-commander/blob/main/src/herdr_commander/web_auth.py
@source openapi title="src/herdr_commander/web_openapi.py" url=https://github.com/vimkim/herdr-commander/blob/main/src/herdr_commander/web_openapi.py
@source unit title="assets/systemd/herdr-commander-web.service.in" url=https://github.com/vimkim/herdr-commander/blob/main/assets/systemd/herdr-commander-web.service.in

## 구성 요소는 어떻게 연결되나? {#components}

@architecture id=web-map title="hcmd auto 상태 사이트와 명령 큐 구성"
| browser | 브라우저 · CLI | frontend |
| web | hcmd-web :8776 | backend |
| token | web-token (0600) | security |
| db | auto.db (WAL) | database |
| lock | auto-daemon.lock | database |
| cfg | config.toml | database |
| auto | herdr-commander-auto | external |
| systemd | systemd user | cloud |
| browser > web | GET / · /api/* | emphasis |
| browser > web | POST /api/decisions/id/act | security |
| systemd > web | 실행 · 재시작 | dashed |
| web > token | Bearer · 쿠키 검증 | security |
| web > db | mode=ro 조회 · 큐 등록 | |
| web > lock | flock 비파괴 확인 | dashed |
| web > cfg | 런처 · 모델(`effective_decide_model`) · Web UI URL 읽기 | dashed |
| auto > db | 5초마다 큐 소비 · 기록 | |

@steps id=web-steps
| s1 | 브라우저 · CLI | 조회는 무인증으로 동작하며 대기 명령이 있으면 2초, 평소에는 15초마다 `/api/status`를 갱신하고 `[web_ui].base_url`로 Herdr 딥링크를 연다. | web-map | browser |
| s2 | hcmd-web :8776 | 쓰기 `POST`는 토큰 인증과 stale 라벨 검사를 통과한 요청만 `operator_commands`에 `pending`으로 넣으며, `/openapi.json`은 `X-Forwarded-Proto`를 반영한다. | web-map | web |
| s3 | web-token (0600) | `~/.config/herdr-commander/web-token`을 읽어 `Bearer` 헤더나 `HttpOnly` 서명 쿠키를 `hmac.compare_digest`로 확인한다. | web-map | token |
| s4 | auto.db (WAL) | `hcmd-auto:*` 자동 결정은 작업 재개·라벨 변경·종료 시 자동 해결(`auto_escalate:*` 일시정지도 자동 해제)되고, 수동 sticky 결정만 유지된다. | web-map | db |
| s5 | herdr-commander-auto | 최대 5초 주기로 깨어나 결정 열림 여부, 라벨 일치, `working`/`blocked`/`busy_bg`를 검증하며 `accept_recommended`는 작업 중이면 즉시 중단한다. | web-map | auto |
| s6 | systemd user | `herdr-commander-web.service`와 `herdr-commander-auto.service`를 독립 유닛으로 유지한다. | web-map | systemd |

## 웹 버튼과 명령 큐는 어떻게 동작하나? {#request-flow}

@sequence id=status-seq title="웹 명령 접수와 데몬 검증 실행"
| actor browser | 브라우저 | frontend |
| actor web | hcmd-web :8776 | backend |
| actor db | auto.db (WAL) | database |
| actor daemon | auto_daemon (5s) | external |
| browser | web | POST /api/auth/login (web-token) |
| web | browser | 200 + HttpOnly 쿠키 | return |
| browser | web | POST /api/decisions/{id}/act |
| web | db | INSERT operator_commands (pending) |
| web | browser | 202 Accepted (pending) | return |
| daemon | db | 5초 내 pending 명령 조회 |
| daemon | db | 라벨·busy·초안 검증 후 전송·resolved·paused 해제 | emphasis |

| 경로 | 메서드 | 설명 |
| --- | --- | --- |
| `/` | `GET` | **결정 인박스**(구체적 권장안 분리·Herdr 딥링크), **Space 현황**, **시스템·로그** 3탭 화면 |
| `/healthz` | `GET` | `ok` 반환 |
| `/api/status` | `GET` | 전체 상태 스냅샷 (`scope`, `decision_scope`, `decision_status`) |
| `/api/decisions` | `GET` | 결정 대기 목록 (`scope`, `status`, `category`, `workspace`, `limit`) |
| `/api/spaces` | `GET` | Commander 제외 Space 바인딩과 서킷 브레이커 |
| `/api/audit` · `/api/events` · `/api/commands` | `GET` | 감사 로그, 활동 이벤트, 웹 명령 큐 이력 |
| `/api/auth/status` · `login` · `logout` | `GET` · `POST` | 쓰기 인증 상태 조회 및 쿠키 발급·해제 |
| `/api/decisions/{id}/act` | `POST` | 토큰 인증 후 `accept_recommended`, `custom_reply`, `resolve_only` 등록 |
| `/api/commands/{id}/cancel` | `POST` | 아직 `pending`인 웹 명령 취소 |
| `/openapi.json` · `/api-docs` · `/architecture` | `GET` | OpenAPI 3.1.0 명세, Scalar UI, 구조 설명 |

## 어떻게 운영하나? {#operate}

| 명령 | 하는 일 |
| --- | --- |
| `just setup` | `herdr-commander-web.service`를 등록하고 `~/.config/herdr-commander/web-token`(`0600`)을 준비한다 |
| `just init-token` | 쓰기 인증 토큰 파일만 생성·확인한다 |
| `just doctor` | `uv`, `just`, `hcmd-web`, `web-token`, `docs/architecture.html`, `192.168.4.2`, 포트 `8776`, `auto.db`를 점검한다 |
| `just up` / `just down` | 웹 서비스를 켜고 자동 시작을 등록한다. 또는 둘 다 끈다 |
| `just restart` · `just status` · `just logs` | 웹 서비스 재시작, 상태 조회, 로그 추적 |
| `just sync` | CLI·스킬을 다시 설치하고 실행 중인 웹·자동 데몬을 재시작한다 |
| `just docs` | `docs/architecture.html`을 다시 생성한다 |

@callout level=note title="오발송 방지 가드"
같은 Space에서 새 작업으로 넘어가 결정 저장 당시 라벨과 현재 Space 라벨이 다르면 웹과 데몬 모두 전송을 막고 `해결 처리`만 허용한다. Commander 자신(`commander_workspace_id`)은 웹 목록과 전송 대상에서 제외된다.

## 화면은 어떤 규칙으로 만들었나? {#design}

| 대상 | 규칙 |
| --- | --- |
| 테마 | 기본은 라이트 모드. OS 설정과 무관하게 라이트로 열리며 다크 모드 버튼 선택만 `localStorage`에 저장한다 |
| 구성 | 카드 격자 대신 1px 경계선 요약 줄과 목록·표로 구성한다 |
| 문구 | 이모지와 장식 문구를 쓰지 않고 상태와 수치만 적는다 |
| 색 | 바탕 `#fbfbf9`, 강조색 `#0f766e` 하나만 쓰고 상태 표시에만 의미 색을 쓴다 |

## 새 서버에서 설치하려면? {#install}

```bash
git clone https://github.com/vimkim/herdr-commander.git
cd herdr-commander
just sync
just setup
just doctor
just up
just status
```
