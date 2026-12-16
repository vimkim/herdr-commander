# hcmd auto 상태 사이트는 어떻게 동작하나 {#hcmd-auto-web}

`http://192.168.4.2:8776/`는 `hcmd auto` 데몬 상태, 결정 대기 목록, Space별 서킷 브레이커, PR 동기화 횟수, 감사 로그를 읽기 전용으로 보여 주는 웹 화면이다.

- SQLite WAL 데이터베이스(`auto.db`)를 읽기 전용 URI(`mode=ro`)로만 열어 데몬과 쓰기 잠금을 다투지 않는다.[](source:snapshot)
- systemd user 서비스 `herdr-commander-web.service`가 `just serve-dev2`를 실행하고, 장애 시 5초 뒤 다시 띄운다.[](source:unit)
- Python 표준 라이브러리(`http.server`, `sqlite3`, `json`)만 쓰며 외부 런타임 패키지가 없다.[](source:server)

@answer scope="dev2 · 192.168.4.2:8776 · 읽기 전용 SQLite WAL"
@meta locale=ko
@source server title="src/herdr_commander/web_server.py" url=https://github.com/vimkim/herdr-commander/blob/main/src/herdr_commander/web_server.py
@source snapshot title="src/herdr_commander/web_snapshot.py" url=https://github.com/vimkim/herdr-commander/blob/main/src/herdr_commander/web_snapshot.py
@source openapi title="src/herdr_commander/web_openapi.py" url=https://github.com/vimkim/herdr-commander/blob/main/src/herdr_commander/web_openapi.py
@source unit title="assets/systemd/herdr-commander-web.service.in" url=https://github.com/vimkim/herdr-commander/blob/main/assets/systemd/herdr-commander-web.service.in

## 구성 요소는 어떻게 연결되나? {#components}

@architecture id=web-map title="hcmd auto 상태 사이트 구성"
| browser | 브라우저 · CLI | frontend |
| web | hcmd-web :8776 | backend |
| db | auto.db (WAL) | database |
| lock | auto-daemon.lock | database |
| cfg | config.toml | database |
| auto | herdr-commander-auto | external |
| systemd | systemd user | cloud |
| browser > web | GET / · /api/* | emphasis |
| systemd > web | 실행 · 재시작 | dashed |
| web > db | mode=ro 조회 | |
| web > lock | flock 비파괴 확인 | dashed |
| web > cfg | 런처 · 모델 읽기 | dashed |
| auto > db | 상태 기록 | |

@steps id=web-steps
| s1 | 브라우저 · CLI | 브라우저는 `/api/status`를 15초마다 부른다. CLI와 스크립트는 `/api/decisions`, `/api/spaces`, `/api/audit`, `/api/events`, `/openapi.json`을 직접 조회한다. | web-map | browser |
| s2 | hcmd-web :8776 | `ThreadingHTTPServer`가 HTML, JSON API, `/architecture`, Scalar 기반 `/api-docs`, `/healthz`를 제공한다. `POST`/`PUT`/`DELETE`는 `405`로 거절한다. | web-map | web |
| s3 | auto.db (WAL) | `~/.local/state/herdr-commander/auto.db`를 `file:<path>?mode=ro`와 `PRAGMA busy_timeout=5000`으로 연다. 파일이 없으면 빈 상태(`off`)를 반환한다. | web-map | db |
| s4 | auto-daemon.lock | `O_RDONLY`와 `fcntl.flock(LOCK_EX \| LOCK_NB)`로 데몬 프로세스 생존과 PID를 확인한다. | web-map | lock |
| s5 | config.toml | `~/.config/herdr-commander/config.toml`을 요청마다 읽어 현재 결정기 런처와 모델을 계산한다. | web-map | cfg |
| s6 | systemd user | `herdr-commander-web.service`가 `SuccessExitStatus=143`과 `Restart=on-failure`로 웹 서버를 유지한다. | web-map | systemd |

## 요청은 어떤 순서로 처리되나? {#request-flow}

@sequence id=status-seq title="상태 조회 요청 처리"
| actor browser | 브라우저 | frontend |
| actor web | hcmd-web :8776 | backend |
| actor store | auto.db · config.toml | database |
| browser | web | GET / |
| web | browser | HTML · 라이트 기본 테마 | return |
| browser | web | GET /api/status |
| web | store | SELECT (mode=ro) + flock 확인 |
| store | web | 데몬·결정·Space·PR·감사·이벤트 | return |
| web | browser | JSON 응답 (no-store) | return |

| 경로 | 응답 형식 | 설명 |
| --- | --- | --- |
| `/` | HTML | 요약, 결정 대기, Space, PR, 감사 로그·이벤트 화면 |
| `/healthz` | `text/plain` | `ok` 반환 (포털·헬스 프로브용) |
| `/api/status` | JSON | 전체 상태 스냅샷 (`scope`, `decision_status` 지원) |
| `/api/decisions` | JSON | 결정 대기 목록 (`status`, `category`, `workspace`, `limit`) |
| `/api/spaces` | JSON | Space 바인딩과 서킷 브레이커, PR 동기화 횟수 |
| `/api/audit` | JSON | `audit_log` 최신 행 (`workspace`, `action`, `limit`) |
| `/api/events` | JSON | `activity_events` 최신 행 (`workspace`, `limit`) |
| `/openapi.json` | JSON | OpenAPI 3.1.0 명세 |
| `/api-docs` | HTML | Scalar API 문서 (라이트 기본 테마) |
| `/architecture` | HTML | 이 구조 설명 페이지 (라이트 기본 테마) |

## 어떻게 운영하나? {#operate}

| 명령 | 하는 일 |
| --- | --- |
| `just setup` | `~/.config/systemd/user/herdr-commander-web.service`를 생성·등록한다 |
| `just doctor` | `uv`, `just`, `hcmd-web`, `docs/architecture.html`, `192.168.4.2`, 포트 `8776`, `auto.db`를 점검한다 |
| `just up` / `just down` | 웹 서비스를 켜고 자동 시작을 등록한다. 또는 둘 다 끈다 |
| `just restart` | 웹 서비스를 재시작한다 |
| `just status` | 서비스 상태와 `/api/status` 요약을 출력한다 |
| `just logs` | 웹 서비스 `journalctl --user` 로그를 따라간다 |
| `just sync` | CLI·스킬을 다시 설치하고 실행 중인 웹·자동 데몬을 재시작한다 |
| `just docs` | `docs/architecture.html`을 다시 생성한다 |

@callout level=note title="읽기 전용과 데몬 분리"
웹 서비스(`herdr-commander-web.service`)와 자동 감시 데몬(`herdr-commander-auto.service`)은 별도 systemd 유닛이다. 웹 서버를 내리거나 재시작해도 자동 감시 데몬은 멈추지 않는다.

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
