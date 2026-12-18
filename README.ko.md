<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/hero-light.svg">
    <img src="./assets/readme/hero-light.svg" width="100%" alt="herdr-commander (hcmd, hcmd-auto) Herdr 워크스페이스 제어 및 영구 백그라운드 자동 모드">
  </picture>
</p>

<p align="center"><a href="./README.md">English</a> · <strong>한국어</strong></p>

`herdr-commander` (`hcmd`, `hcmd-auto`, 구 별칭 `hss`)는 Herdr 워크스페이스의 첫 번째 탭을 레이아웃 순서로 조회하고, `sleep` 폴링 대신 Unix 소켓 이벤트를 구독하며, 결정적 Python 가드레일이 포함된 백그라운드 자동 감시 데몬을 제어하는 CLI 도구입니다. Python 3.11 이상 표준 라이브러리만으로 동작하며 외부 런타임 의존성이 없습니다.

## 동작 방식

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/how-it-works-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/how-it-works-light.svg">
    <img src="./assets/readme/how-it-works-light.svg" width="100%" alt="herdr-commander 제어 흐름도: CLI, Snapshot 파서, Orchestrator, Auto 데몬, Herdr Unix 소켓 연결">
  </picture>
</p>

`hcmd`는 Herdr Unix 소켓(`HerdrSocketClient`)에 연결한 뒤 각 Space의 첫 번째 탭을 `t1`이나 `number == 1`로 가정하지 않고 레이아웃 순서의 `tabs[0]`과 `panes[0]`으로 해석합니다. 작업을 띄우거나 프롬프트를 보내기 전에 `snapshot.py`가 Claude와 Antigravity 감지 버퍼에서 `busy_bg` 상태를 확인하고, `orchestrate.py`가 4계층 생성 제한과 사전 중복 검사를 처리합니다. 별도 진입점인 `hcmd-auto`는 `auto.db` 설정을 바꾸고 사용자 단위 `systemd` 감시 데몬을 켜고 끕니다.

## 빠른 시작

깨끗한 `main` 체크아웃에서 CLI(`herdr-commander`, `hcmd`, `hcmd-auto`, `hss`)와 스킬을 설치하고, 모든 Space의 첫 번째 탭 상태를 출력합니다.

```bash
just sync
hcmd status
just --choose
```

`just --choose`는 [`justfile`](./justfile), [`hcmd.just`](./hcmd.just), [`daemon.just`](./daemon.just)에서 인자 없이 돌릴 수 있는 레시피를 보여 주고, 고른 레시피를 바로 실행합니다.

## Auto 모드 아키텍처

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/auto-mode-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/auto-mode-light.svg">
    <img src="./assets/readme/auto-mode-light.svg" width="100%" alt="hcmd-auto 영구 systemd 데몬, SQLite WAL 상태, 0-토큰 사전 필터, 1-shot LLM 판단기, Python 하드 스톱, hermes-notify 알림 구조">
  </picture>
</p>

기본 `hcmd-auto` 모드는 명령을 내린 채팅 세션 내부가 아니라 `systemd --user` 서비스(`herdr-commander-auto.service`)에서 돕니다. 따라서 `on`을 실행한 세션에 다시 말을 걸거나 그 창을 닫아도 꺼지지 않으며, `hcmd-auto down`(또는 `hcmd-auto off` / `/hcmd-auto-off`)을 호출할 때까지 계속 켜져 있습니다.

기본 `decider_launcher = "auto"` 설정은 설치된 CLI를 `claude -> codex -> agy -> ay` 순으로 자동 감지합니다. 특정 `-p`/스크립트 모드 LLM 런처(`claude`, `codex`, `agy`, `ay`, `ai-round`, `ai-best`, `ai-agent`, `ai0`..`ai9`, 또는 사용자 정의 `[llm.launchers.<name>]`)와 `rotate_launcher` 기본값은 `~/.config/herdr-commander/config.toml`에 고정할 수 있습니다(`~/.config/herdr/config.toml`은 `herdr config check`가 알 수 없는 섹션을 거부하므로 분리).

### 생명주기 및 종료 조건

| 모드 또는 동작 | 실행 방법 | 동작 내용 | 종료 또는 해제 시점 |
| --- | --- | --- | --- |
| 전체 자동 모드 | `hcmd-auto on` 또는 `/hcmd-auto-on` | `auto.db`에 `enabled=1, auto_decide_enabled=1`을 기록하고 `herdr-commander-auto.service`를 기동 (10분 감시, 리포트, 설정된 스크립트 모드 LLM 1-shot 판단) | 세션이나 대화 턴과 무관하게 `hcmd-auto down` (`off`) 또는 `/hcmd-auto-off` 전까지 계속 ON |
| 0-토큰 감시 전용 | `hcmd-auto on --watch-only` 또는 `hcmd-auto down --watch-only` | `auto.db`에 `enabled=1, auto_decide_enabled=0`을 기록하고 LLM 호출 없이 10분 리포트만 생성 | `hcmd-auto down` (`off`)을 실행할 때까지 계속 ON |
| 전체 끄기 (기본) | `hcmd-auto down`, `hcmd-auto off`, 또는 `/hcmd-auto-off` | `enabled=0, auto_decide_enabled=0`으로 전환하고 `herdr-commander-auto.service`를 중지 (미해결 sticky decision은 보존) | 즉시 꺼지며 다음 `hcmd-auto on` 전까지 OFF 유지 |
| 상태 조회 | `hcmd-auto status` 또는 `/hcmd-auto-status` | `auto_decide`, 활성 `decider_launcher`, `daemon_running`, `effective_mode`, 마지막 리포트·판단 시각, 미해결 결정, circuit breaker 상태를 읽기 전용으로 조회 | 상태 변경 없음 |
| 개별 Space 일시정지 / 쿨다운 | `hcmd-auto pause <ws>`, `escalate_merge`, `escalate_human`, 연속 한도(기본 5회), 수동 입력 | 에스컬레이션이나 한도 초과 시 해당 Space만 정지하며, 수동 포커스나 입력창 초안이 감지되면 300초 동안 해당 Space만 건너뜀 | `hcmd-auto resume <ws>`, `hcmd-auto reset --workspace <ws>`, 또는 300초 경과 시 해제 |
| 포그라운드 자동 모니터링 | `hcmd auto serve` 또는 `/hcmd-auto-serve` | `herdr-commander-auto.service`를 계속 켜 둔 채 ~10분 데몬 틱·신규 결정을 기다려 화면 브리핑을 출력하고, 20% 도달 시 `hcmd rotate`로 자동 교체 | 사용자가 중단할 때까지 계속 모니터링하며, 데몬은 `hcmd auto down` 전까지 ON 유지 |

### CLI와 스킬 대응표

| CLI 명령 | 스킬 | 역할 |
| --- | --- | --- |
| `hcmd auto on [--launcher <name>] --json` | `/hcmd-auto-on` | `auto.db` 플래그를 켜고 `herdr-commander-auto.service`를 기동한 뒤 즉시 제어권 반환 |
| `hcmd auto down --json` (`off`) | `/hcmd-auto-off` | 플래그를 끄고 `herdr-commander-auto.service` 중지 (`--watch-only`는 0-토큰 감시 유지) |
| `hcmd auto status --tail 5 --json` | `/hcmd-auto-status` | Auto-decide ON/OFF, 활성 `decider_launcher`, 데몬 PID, 최근 실행 시각, 미해결 결정 목록을 읽기 전용으로 출력 |
| `hcmd auto serve --json` | `/hcmd-auto-serve` | 백그라운드 데몬을 유지한 채 ~10분마다 화면 브리핑을 출력하는 포그라운드 자동 모니터링 (20% `hcmd rotate` 연동) |
| `hcmd auto config show` / `init` | | `~/.config/herdr-commander/config.toml`에 등록된 스크립트 모드 LLM 런처 조회 및 초기화 |
| `hcmd auto decide --dry-run [--launcher <name>] --json` | | 실제 전송 없이 0-토큰 사전 필터, 1-shot LLM 판단, 하드 스톱 결과만 미리 확인 |
| `hcmd auto pause <ws>` / `resume <ws>` | | 특정 Space만 일시정지하거나 재개하면서 circuit-breaker 카운터 초기화 |
| `hcmd auto decision list` / `resolve <id>` | | WAL SQLite에 남아 있는 사람 확인 대기 항목 조회 및 해결 처리 |

10분 주기마다 `auto_decider.py`는 설정된 스크립트 모드 LLM 런처(`claude -p`, `codex exec`, `agy --print`, `ay --print`, 또는 사용자 정의 `argv_json`)를 부르기 전에 0-토큰 사전 필터를 먼저 통과시킵니다. 여기에는 Claude/Antigravity `busy_bg` 확인(`verify_agent_busy`), 300초 사용자 입력 쿨다운, 미전송 프롬프트 버퍼 감지, 일시정지·제외·circuit-breaker 검사, 최근 40줄 정규화 SHA-256 해시에 triage 정책 지문과 서브탭 상태를 합친 skip 키 중복 제거가 포함됩니다(정책이나 서브탭이 바뀌면 같은 화면도 한 번 다시 판정합니다). 후보 Space가 하나도 없으면 LLM을 호출하지 않고 0토큰으로 넘어갑니다. LLM이 JSON을 반환하면 Python 하드 스톱이 PR 머지 지시를 `escalate_merge`로 강제 전환하고, `/close-gate` zero-`HOLD` 검증이 없는 워크스페이스 종료를 막은 뒤 해당 Space를 정지시키고 `auto.db`에 결정을 저장하며 `hermes-notify` 알림을 보냅니다. 저장소 코드를 고치지 않고 개인·프로젝트별 판단 기준을 더하려면 `~/.config/herdr-commander/decider-policy.md`에 Markdown을 두면 됩니다. 경로는 `HCMD_DECIDER_POLICY_FILE` 환경 변수나 `hcmd-auto decide --policy-file`로 바꿀 수 있습니다. 추가 정책으로도 PR 머지와 `/close-gate` 하드 스톱은 우회할 수 없습니다. 결정기와 `hcmd check`는 `triage_policy.py`의 같은 기준과 이 추가 정책을 함께 쓰며, `wait_external` 판정에는 사용자가 할 다음 단계(`next_step`)를 붙일 수 있습니다. 닫힌 지 24시간이 지난 Space의 수동·`blocked:` 결정은 `auto-archived: space closed` 메모와 함께 `dismissed`로 보관되고, `hcmd auto decision reopen <id>`로 되살릴 수 있습니다.

호스트마다 `systemd --user` 유닛을 한 번 등록한 뒤 자동 모드를 켜고, 상태를 보고, 끕니다. `hcmd-auto off`는 `down`의 별칭입니다.

```bash
just daemon::setup
just daemon::doctor
just daemon::enable
hcmd-auto config init
hcmd-auto on
hcmd-auto status
hcmd-auto down
```

## 명령어 및 가드레일

모든 명령은 `--json`, `--plain`, `--no-color`, `--socket PATH` 공통 옵션을 받습니다. `--json` 모드에서는 성공 시 표준 출력에 `{ "ok": true, "schema_version": 1, "data": ... }`를 출력하고, 실패 시 표준 에러에 `{ "ok": false, "error": { ... } }`를 남깁니다.

### 주요 `hcmd` 명령

```bash
hcmd check
hcmd check --no-advance --dry-run --json
hcmd digest --since-last --compact --json
hcmd status --workers-only --verify-busy --json
hcmd find --label my-project --cwd ~/gh/my-project --verify-busy --json
hcmd ensure --cwd ~/gh/my-project --label my-project --on-existing fail --launcher ai-agent --json
hcmd send w1 --kickoff --context "Repo: my-project" --prompt "Objective: run unit tests." --json
hcmd peek w1 --lines 60
hcmd self-context --rotate-ctx 20 --rotate-tokens 60k --json
hcmd rotate --rotate-ctx 20 --rotate-tokens 60k --json
```

`hcmd check`는 `digest --since-last --compact` 변경분을 짧은 한국어 결정 우선 브리핑으로 바꿉니다. 변경이 없고 계속 막힌 항목도 없으면 LLM을 부르지 않고 `변경 없음 — 활성 N개, 유휴 M개`만 출력합니다. 그 외에는 막혔거나 잘린 pane을 60줄로 다시 읽고, 구조화한 요약을 도구 없는 1-shot script-mode 런처(`[llm].check_launcher`, 없으면 `decider_launcher`; `--launcher`, `--model`, `--effort`, `--timeout`으로 덮어쓰기)에 보낸 뒤, `digest` 점프 번호와 `web_url` 링크, workspace ID를 붙인 브리핑을 Python에서 렌더링합니다. 커서는 LLM 호출 전에 스테이징하고 호출이 성공한 뒤에만 커밋하므로, 타임아웃이나 쿼터 오류가 나도 변경분을 잃지 않습니다. `--with-auto-decisions`는 살아 있는 Space의 열린 `auto.db` 결정을 더하고, `--dry-run`은 LLM을 부르지 않고 입력만 미리 봅니다. `auto.db`가 있으면 브리핑을 `hcmd-web`용으로도 저장합니다. Space별 판정 스냅샷, 실행 시각과 개요, 그리고 `decision` 항목마다 Space당 하나의 `hcmd-check:<binding>` 결정(알림·일시정지 없음, 다른 열린 결정이 있으면 생략)입니다.

### 4계층 구조 및 기본 제한

| 계층 | 범위 | CLI 하위 명령 | 기본 상한 및 환경 변수 |
| --- | --- | --- | --- |
| Commander | 전체 워크스페이스 비동기 조율 | `hcmd ensure` | 자신의 `HERDR_WORKSPACE_ID` 제외; `HCMD_MAX_SESSION_AGENTS=50` |
| Space Lead | `tabs[0]`, `panes[0]` | `hcmd tab` | `HCMD_MAX_SESSION_AGENTS=50`; `HCMD_MAX_SUB_TABS`, `HCMD_MAX_SPACE_AGENTS` 무제한(`0`) |
| Tab Lead | `tabs[1..]`, `panes[0]` | `hcmd pane` | `HCMD_MAX_SESSION_AGENTS=50`; `HCMD_MAX_WORKER_PANES` 무제한(`0`) (새 탭 생성 금지) |
| Pane Worker | `panes[1..]` | | 할당된 작업만 수행 (탭·패널 분할 차단) |

기본 상한은 `HCMD_MAX_SESSION_AGENTS=50` 하나뿐입니다. Herdr 세션 전체에서 살아 있는 AI 에이전트 패널(상태 무관, Space Lead 포함)은 최대 50개입니다. 상한에 도달하면 `hcmd ensure`, `hcmd tab spawn`, `hcmd pane spawn`은 새 AI 에이전트를 띄우지 않습니다. 실행 중인 에이전트 재사용과 `--launcher shell`은 막지 않습니다. 서브 탭, Space별 에이전트, 워커 패널 상한은 기본적으로 꺼져 있으며 각 `--max-*` 플래그나 `HCMD_MAX_*` 환경 변수로 켤 수 있습니다.

### 서브 탭 명령 (`hcmd tab`)

Space Lead는 `hcmd tab`으로 자기 Space 안의 워커 서브 탭을 관리합니다.

```bash
hcmd tab list --verify-busy
hcmd tab spawn --label test --launcher ai-agent --prompt "Run the unit tests."
hcmd tab peek test --lines 60
hcmd tab send test --prompt "Also run the lint check."
hcmd tab wait --target test --timeout 600
hcmd tab close test
```

모든 하위 명령(`list`, `spawn`, `peek`, `send`, `wait`, `close`)은 `--workspace <ID|LABEL>`을 받아 다른 Space의 탭을 다룰 수 있습니다. Space Lead, Commander, Herdr 밖에서 도는 외부 오케스트레이터가 이 옵션을 쓸 수 있고, Tab Lead나 워커가 쓰면 `NOT_SPACE_LEAD` 오류가 납니다. `cubrid-pr-flow` 같은 외부 오케스트레이터는 이 옵션으로 기존 티켓 Space 안에 `review-pr-<N>` 서브 탭을 띄웁니다.

Space Lead의 기본 탭인 Tab 1은 두 가드가 보호합니다.

| 오류 코드 | 발생 조건 | 해결 방법 |
| --- | --- | --- |
| `CANNOT_TARGET_PRIMARY_TAB` | `hcmd tab send --workspace <ws>`가 Tab 1을 가리킬 때 | Tab 1이 아닌 서브 탭을 지정하거나, Space Lead에게는 `hcmd send <ws>`로 보냅니다 |
| `CANNOT_CLOSE_PRIMARY_TAB` | `hcmd tab close`가 `--workspace` 유무와 상관없이 Tab 1을 가리킬 때 | 워커 서브 탭의 ID나 라벨을 넘깁니다 |

### 종료 코드

| 종료 코드 | 의미 |
| --- | --- |
| `0` | 성공 |
| `1` | 도메인 실패 (대상 없음, 패널 점유, blocked/busy 상태, 타임아웃) |
| `2` | 잘못된 CLI 인자 또는 플래그 |
| `75` | 재시도 가능한 일시적 Herdr 소켓 오류 |
| `78` | 환경 또는 설정 오류 (`HERDR_ENV != 1`, unit 또는 실행 파일 누락) |
| `130` | `SIGINT` 중단 |

## 아키텍처 및 모듈 구성

도메인 로직은 `snapshot.py`, `orchestrate.py`, `check_brief.py`, `formatters.py`에 순수 함수로 두고, 소켓·서브프로세스 입출력은 `herdr_client.py`와 `auto_daemon.py`에, 스트림 출력과 프로세스 종료 처리는 `cli.py`에 격리합니다.

| 구성 요소 | 역할 |
| --- | --- |
| [`src/herdr_commander/models.py`](./src/herdr_commander/models.py) | 도메인 데이터클래스, attention 정렬 순서, 종료 코드, `CliError` |
| [`src/herdr_commander/config.py`](./src/herdr_commander/config.py) | TOML 설정 로더(`~/.config/herdr-commander/config.toml`) 및 `-p`/스크립트 모드 LLM 런처 레지스트리 |
| [`src/herdr_commander/herdr_client.py`](./src/herdr_commander/herdr_client.py) | Unix 소켓 RPC/이벤트 클라이언트 및 `herdr`, `herdr-next-to-current`, `ai-agent`, 스크립트 모드 LLM 런처, `hermes-notify` 어댑터, 신뢰 설정·정책 로더 |
| [`src/herdr_commander/auto_store.py`](./src/herdr_commander/auto_store.py) | WAL 모드 SQLite 저장소(`auto.db`), 재부팅 후 키 재결합, 쿨다운, sticky decision, 감사 로그, circuit breaker |
| [`src/herdr_commander/auto_decider.py`](./src/herdr_commander/auto_decider.py) | 0-토큰 사전 필터, 1-shot 스크립트 모드 LLM 판단기, Python 하드 스톱(PR 머지, `/close-gate`), 에스컬레이션 처리 |
| [`src/herdr_commander/auto_daemon.py`](./src/herdr_commander/auto_daemon.py) | `systemd --user` 서비스 제어, 소켓 이벤트 감시 루프, 10분 리포트 생성기, 셸 대시보드, doctor 점검 |
| [`src/herdr_commander/snapshot.py`](./src/herdr_commander/snapshot.py) | 스냅샷 파싱, `tabs[0]`/`panes[0]` 해석, 계층 권한 검사, `busy_bg` 판별, 워크스페이스 매칭 |
| [`src/herdr_commander/orchestrate.py`](./src/herdr_commander/orchestrate.py) | `ensure`, `send`, `wait`, `tab`, `pane`, `rotate` 순수 계획 및 실행 |
| [`src/herdr_commander/check_brief.py`](./src/herdr_commander/check_brief.py) | `hcmd check` 순수 로직: 0-token 사전 필터, 심층 peek 계획, 1-shot LLM 프롬프트·스키마, 브리핑 조립 |
| [`src/herdr_commander/triage_policy.py`](./src/herdr_commander/triage_policy.py) | 결정기와 `hcmd check`가 공유하는 순수 triage 기준, 결정기 skip 키, Space별 판정 매핑 |
| [`src/herdr_commander/formatters.py`](./src/herdr_commander/formatters.py) | 출력 모드 판별 및 `human`, `plain`, `json` 포매터 |
| [`src/herdr_commander/cli.py`](./src/herdr_commander/cli.py) | `hcmd` 및 `hcmd-auto` CLI 진입점 |
| [`src/herdr_commander/web_snapshot.py`](./src/herdr_commander/web_snapshot.py) | 읽기 전용 SQLite WAL(`mode=ro`) 및 설정 스냅샷 로더 |
| [`src/herdr_commander/web_auth.py`](./src/herdr_commander/web_auth.py) | 쓰기 토큰(`~/.config/herdr-commander/web-token`), HMAC 쿠키 서명, 요청 인증 검증 |
| [`src/herdr_commander/web_openapi.py`](./src/herdr_commander/web_openapi.py) | `/openapi.json`용 OpenAPI 3.1.0 명세 생성기 |
| [`src/herdr_commander/web_server.py`](./src/herdr_commander/web_server.py) | 상태 화면, JSON API, `/architecture`, `/api-docs`, 토큰 인증 기반 명령 큐를 제공하는 `hcmd-web` HTTP 서버 (기본 포트 `8776`) |
| [`skills/herdr-commander/SKILL.md`](./skills/herdr-commander/SKILL.md) | Commander 스킬 안내 전용 가이드 |
| [`skills/hcmd-init/SKILL.md`](./skills/hcmd-init/SKILL.md) | 비동기 워크스페이스 초기화, 중복 검사, `--handoff` 인계 스킬 |
| [`skills/hcmd-check/SKILL.md`](./skills/hcmd-check/SKILL.md) | `hcmd check` 브리핑을 보여 주고 사용자 결정을 전달하는 수동 점검 스킬 |
| [`skills/hcmd-role/SKILL.md`](./skills/hcmd-role/SKILL.md) | `hcmd whoami`로 현재 Herdr 역할을 검증하고 `hcmd tab`/`hcmd pane` 플레이북을 재강조하는 수동 스킬 |
| [`skills/hcmd-auto-on/SKILL.md`](./skills/hcmd-auto-on/SKILL.md) | 영구 백그라운드 `hcmd-auto` 데몬 켜기 스킬 |
| [`skills/hcmd-auto-off/SKILL.md`](./skills/hcmd-auto-off/SKILL.md) | 영구 백그라운드 `hcmd-auto` 데몬 끄기 (`hcmd auto down` / `off`, `--watch-only` 선택 가능) 스킬 |
| [`skills/hcmd-auto-status/SKILL.md`](./skills/hcmd-auto-status/SKILL.md) | `hcmd-auto` 데몬 상태, 설정된 런처, 최근 실행 시각, 미해결 결정을 읽는 전용 스킬 |
| [`skills/hcmd-auto-serve/SKILL.md`](./skills/hcmd-auto-serve/SKILL.md) | 데몬을 유지한 채 ~10분마다 화면 브리핑을 출력하는 포그라운드 모니터링(`hcmd auto serve`) 및 20% `hcmd rotate` 스킬 |

## 상태 웹사이트 (`hcmd-web`)

`hcmd-web`은 `~/.local/state/herdr-commander/auto.db`와 `~/.config/herdr-commander/config.toml`을 조회해 포트 `8776`(`http://192.168.4.2:8776/`)에서 상태 화면을 제공합니다. 데몬 상태, Space 브리프(활성 Space마다 결정기나 `hcmd check`의 최신 판정: 결정 필요·기본값·대기와 다음 단계), 미해결·해결 결정 목록(기본 활성 Space 표시, 과거 포함 토글), Space별 서킷 브레이커, PR 동기화 횟수, 최근 감사 로그, 활동 이벤트, 웹 명령 큐를 표시합니다.

- 쓰기 동작(권장안대로 진행, 직접 지시 전송, 해결 처리, 대기 취소)은 `~/.config/herdr-commander/web-token`(`0600`) 토큰 인증이 필요합니다.
- 웹 서버는 `operator_commands` 큐 테이블에만 기록하며, `herdr-commander-auto.service`가 5초 내 현재 Space 라벨 일치·`busy_bg`·입력창 초안을 검증한 뒤 실제 전송하고 결정을 닫습니다.
- 구조 설명 페이지: `/architecture` ([`docs/architecture.archify.md`](./docs/architecture.archify.md)에서 생성)
- API 문서: `/api-docs` (Scalar UI) · `/openapi.json` (OpenAPI 3.1.0)
- 엔드포인트: `/healthz`, `/api/status`, `/api/decisions`, `/api/spaces`, `/api/audit`, `/api/events`, `/api/commands`, `/api/auth/*`, `POST /api/decisions/{id}/act`, `POST /api/commands/{id}/cancel`

새 호스트에서 설치하고 켜는 순서:

```bash
just install
just setup
just doctor
just up
just status
```

`just sync`(별칭 `just install`)는 `main` 체크아웃에서 CLI 도구와 스킬을 다시 설치한 뒤 실행 중인 `herdr-commander-web.service`와 `herdr-commander-auto.service`만 재시작하고 중지된 서비스는 그대로 둡니다. 포그라운드 실행은 `just serve`(`0.0.0.0:8776`) 또는 `just serve-dev2`(`192.168.4.2:8776`)를 씁니다.

## 개발

```bash
just check
just sync
just docs
just readme-diagrams
```

`just check`는 `ruff check .`, `ruff format --check .`, `unittest discover -s tests -v`, `uv build`를 순서대로 검증합니다. `just sync`는 [`scripts/sync.sh`](./scripts/sync.sh)로 도구를 재설치하고 `skills/*` 하위 스킬을 연결한 뒤 실행 중인 서비스를 재시작합니다. `just docs`는 `docs/architecture.html`을 다시 만들고, `just readme-diagrams`는 [`scripts/render-readme-diagrams.sh`](./scripts/render-readme-diagrams.sh)로 라이트·다크 Archify SVG를 다시 생성합니다.
