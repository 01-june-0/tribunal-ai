# 설정

설정은 세 곳에 나뉘어 있습니다.

| 층 | 파일 | git | 용도 |
|---|---|---|---|
| 기본 | `config.yaml`, `companion.json` | 올림 | 모든 컴퓨터에 공통인 값 |
| 이 컴퓨터 전용 | `config.local.yaml`, `companion.local.json` | 올리지 않음 | 모델, 포트처럼 컴퓨터마다 다른 값 |
| 콘솔에서 고른 값 | `data/role_settings.json`, `data/cli_settings.json` | 올리지 않음 | 역할 배정, 모델 · 추론 강도 · 한도 경고 |

`config.local.yaml`은 `config.yaml`을 통째로 덮어쓰는 파일이 아닙니다. CLI의 모델과 호출 옵션(`cli_models`, `cli_options`)만 읽습니다.
그 밖의 항목(시간 제한, 안전 상한, 자율 설정 등)은 `config.yaml`에서만 정합니다. 역할 배정과 모델 · 추론 강도는 콘솔에서 고른 값이
있으면 그것이 먼저 적용됩니다.
`data/`, `runs/`, 로컬 설정 파일은 모두 `.gitignore`에 들어 있습니다.

## 1. config.yaml

### 역할

```yaml
architect: {provider: claude}                    # 설계 · 판단
maker:     {provider: codex, mode: agent}        # 제작 — 작업 폴더에서 직접 고치고 설치하고 테스트
inspector: {provider: antigravity}               # 감리
```

`maker.mode`는 두 가지입니다.

- `agent`(기본): 제작 AI가 실행(worktree) 폴더에서 직접 파일을 고치고, 명령을 실행하고, 패키지를 프로젝트 안에(`.venv`,
  `node_modules`) 설치하고, 테스트를 돌립니다. 권한을 묻지 않는 옵션으로 실행합니다(Claude `--permission-mode
  bypassPermissions`, Codex `--dangerously-bypass-approvals-and-sandbox`, Antigravity `--dangerously-skip-permissions`).
  처음 실행 도우미나 설치 과정에서 사용자가 약관에 동의해야 실행되고(`tribunal consent`), 시스템 전체 설치 · 돈과 자격 증명 ·
  되돌릴 수 없는 작업은 AI 설정의 **권한**에서 켠 항목만 멈추고 묻습니다(`data/permissions.json`). 범위 검사에서 파일 수 ·
  줄 수 한도, `allowed_paths`, 의존성 · 권한 · 빌드 설정 파일 검사는 하지 않고, `.git`과 내부 폴더 보호, 작업 폴더 밖 경로,
  `protected_paths`, 삭제 검사는 그대로 합니다. 결과를 적용할 때 프로젝트에 같은 의존성을 설치한 뒤 다시 검증합니다.
  시간 제한은 `timeouts.maker_agent`(기본 1800초)입니다. 자세한 내용은 [AGENT_MODE.md](AGENT_MODE.md).
- `proposal`: 제작 AI가 도구 없이 파일 내용을 JSON으로 돌려주고 Tribunal이 검사해서 씁니다. 아무것도 설치하지 않습니다.

`provider`는 `claude` / `codex` / `antigravity` 중 하나입니다. 실행 파일은 자동으로 찾습니다(`executable: null`). 그 CLI가 없는
컴퓨터에서는 다른 것으로 바꾸면 되고, CLI 두 개로도 돌아갑니다. 콘솔의 역할 메뉴에서 바꾸면 그 선택이 다음 호출부터 적용됩니다.

AI 하나를 쓸 수 없게 되면(한도 소진, 로그인 풀림 등) 그 AI가 맡던 역할을 살아 있는 AI로 옮깁니다. 감리는 가능하면 제작과 다른
AI에 둡니다. 옮긴 사실은 감사 기록에 남습니다. 대리 판단(`autonomy.architect_proxy`)을 끈 상태에서 콘솔의 역할 메뉴로 직접 배정했다면
바꾸지 않고, 그 CLI를 쓸 수 없으면 멈춰서 알립니다.

### 시간 제한

```yaml
timeouts: {architect: 300, maker: 600, inspector: 300, no_progress: 180, heartbeat: 30}   # 초
```

`no_progress`는 출력이 없는 채로 기다리는 최대 시간입니다. Claude의 설계 · 감리 호출은 답을 한 번에 내놓는 방식이라 이 감시를
적용하지 않고, 전체 시간 제한만 적용합니다.

시간 제한은 역할마다 하나라서, 한 AI에 맞춰 짧게 잡으면 그 역할을 이어받은 다른 AI도 같은 제한에 걸립니다. 특정 AI가 특정 역할을
맡을 때만 다르게 하려면 `ai`에 적습니다(10~7200초). 적지 않은 AI와 역할은 위의 값을 씁니다.

```yaml
timeouts:
  maker: 600
  ai:
    codex: {maker: 900}          # Codex가 제작할 때만 900초
    claude: {architect: 400}
```

### 안전 상한

```yaml
safety:
  max_files_changed: 15
  max_diff_lines: 1500
  approved_commands: [python, pytest, npm, cargo, go, make]
```

### 검증

```yaml
verification:
  build_command: null
  test_command: "python -m pytest tests/"
  lint_command: null
  timeout_sec: 120        # 빌드 · 테스트 · 린트 각각. 느린 테스트 모음이면 올림 (10~3600)
```

프로젝트마다 다른 명령이 필요하면 프로젝트 안이 아니라 여기에 둡니다. MAKER가 검증을 약하게 바꿀 수 없게 하기 위해서입니다.

**Node 테스트는 따로 설정하지 않아도 함께 돕니다.** `test_command`를 돌린 뒤, 프로젝트에 Node 내장 테스트 실행기용 파일
(`*.test.js` · `*-test.js` · `test-*.js` 같은 이름에, `node:test`를 가져오는 파일)이 있으면 `node --test <그 파일들>`을,
그런 파일이 없고 `package.json`에 실제 `test` 스크립트가 있으면 `npm test`를 돌립니다. 두 결과를 합쳐 통과 여부와 테스트 수를
정합니다. `test_command`가 이미 `npm` · `node` · `npx` 명령이면 따로 돌리지 않습니다. `node`나 `npm`이 없거나, `test` 스크립트가
패키지(`dependencies` · `devDependencies`)를 필요로 하면 돌리지 않고 검증 요약에 그 이유를 적습니다. Tribunal은 패키지를 설치하지
않아 작업 사본에 `node_modules`가 없기 때문입니다. 그래서 Jest · Mocha 테스트는 지금은 돌지 않고, 그런 프로젝트는
`test_command`에 직접 명령을 적어야 합니다.

```yaml
projects:
  "/absolute/path/to/my_service":
    verification:
      build_command: ["npm", "run", "build"]
      test_command: "python -m pytest -q"
```

### 프로젝트 자동 준비

```yaml
bootstrap: {enabled: true}
```

폴더가 없으면 만들고, git이 없으면 초기화하고, 현재 작업 상태를 비공개 스냅샷으로 떠서 작업 사본을 만듭니다. 사용자의 HEAD와
인덱스는 바꾸지 않고, 의존성을 설치하지 않습니다.

스냅샷에는 git이 추적하는 파일과 함께 **아직 추적하지 않는 파일도 들어갑니다**(소스 · 설정 · 데이터 형식이고 2MB 이하인 것).
빠지는 것은 가상환경 · 의존성 · 도구 폴더(`.venv`, `node_modules`, `.claude` 등)와, 경로에 `secret`, `credential`, `token`, `.env`,
`private_key`가 들어간 파일입니다. 이름으로만 거르므로, 다른 이름의 민감한 파일을 추적하지 않은 채 프로젝트에 두었다면 작업 사본에
복사되어 AI가 읽을 수 있습니다. 막는 방법은 두 가지입니다.

- `.gitignore`에 넣기 — 무시되는 파일은 스냅샷에 들어가지 않습니다.
- 제외 목록에 적기 — 프로젝트 안이 아니라 이 설정 파일에 두므로 MAKER가 풀 수 없습니다.

```yaml
bootstrap:
  enabled: true
  snapshot_exclude: ["*.csv"]                 # 모든 프로젝트에 적용
projects:
  "/absolute/path/to/my_service":
    snapshot_exclude: ["data/private/**"]     # 이 프로젝트에만
```

패턴은 `.gitignore`와 같은 뜻으로 읽습니다.

- 슬래시가 없으면(`*.csv`, `private`) 어느 깊이에서든 그 이름의 파일, 또는 그 이름의 폴더와 그 아래 전부.
- 슬래시가 있으면(`data/private/**`, `exports/*.csv`, `**/tmp/**`) 프로젝트 맨 위부터 비교. `*`는 한 단계 안에서만, `**`는 여러 단계에 걸침.
- 폴더가 맞으면 그 아래 전부가 빠집니다. 대소문자는 구분하지 않습니다.
- 읽을 수 없는 패턴이나 목록이 아닌 값이 있으면 아무것도 빼지 않고 넘어가는 대신 실행을 멈춥니다.

제외 목록은 아직 추적하지 않는 파일에만 적용됩니다. 앞 단계의 작업 사본에서 이어받는 파일에도 적용하지 않습니다(앞 단계가 만든 결과물이 이름 때문에
사라지면 안 되기 때문입니다). git이 이미 추적하는 파일은 항상 들어갑니다. 어떤 파일이 들어가고 무엇이 왜
빠졌는지는 실행마다 기록되어, 콘솔의 기록에서 제작 호출이나 마침 줄을 누르면 보입니다.

### 자율

```yaml
autonomy:
  enabled: true
  architect_proxy: true        # ARCHITECT가 사용자를 대신해 결정. 돈 · 자격증명 · 비가역 행동만 사람에게
  max_repairs: 3               # 한 단계의 자동 수정 횟수
  fast_repair: true            # 테스트가 실패하면 감리 · 판단을 건너뛰고 바로 수정
  maker_attempts: 3            # 제작 재시도. 마지막 시도는 다른 AI로. 한도 소진 같은 AI 쪽 실패는 횟수에 넣지 않음
  inspector_tests: true        # 감리 AI가 테스트를 제안하고 Tribunal이 실행
  max_steps: 6                 # 한 작업의 단계 수
  max_consecutive_failures: 3
  resume_on_start: true        # 콘솔을 다시 켜면 진행 중이던 작업을 이어 함 (정지한 작업은 그대로)
  auto_apply: on_pass          # off | on_done | on_pass
```

`auto_apply`는 통과한 결과물을 원본에 자동으로 적용할지를 정합니다. `off`는 항상 내가 적용, `on_done`은 ARCHITECT가 목표 달성을
선언했을 때만, `on_pass`는 통과한 결과물이면 언제나입니다. 어느 경우든 그 사이 사람이 고친 파일은 덮어쓰지 않고, 파일을 지우지
않습니다. 명령줄의 `--no-apply`는 이 설정과 상관없이 결과물을 작업 사본에 남겨 둡니다.
콘솔 입력창 아래의 「결과 적용」 스위치(통과하면 바로 = `on_pass`, 끝나면 = `on_done`, 직접 = `off`)로 고르면 그 값이
이 설정보다 우선하고, 새 작업부터 적용됩니다. 다시 이 설정을 따르게 하려면 데이터 폴더(데이터베이스 옆)의
`apply_setting.json`을 지웁니다.

### 프로필

요청 크기에 따른 예산입니다. 안전 장치와 범위 검사는 어느 프로필에서나 같습니다.

| 프로필 | 단계 | 자동 수정 | 제작 재시도 | 감리 테스트 |
|---|---|---|---|---|
| `quick` | 2 | 1 | 2 | 끔 |
| `standard` | 6 | 3 | 3 | 켬 |
| `deep` | 12 | 3 | 3 | 켬 |

### 브리지

```yaml
bridge:
  allowed_roots: ["~/Developer", "~/work", "~/projects"]   # 이 아래의 git 프로젝트만 대상으로 받음 (없는 폴더는 무시)
  denied: []                            # 그 아래에서 대상이 되면 안 되는 폴더. Tribunal 자신의 폴더는 적지 않아도 항상 제외
```

`director do`와 다른 로컬 프로그램이 목표를 넘기는 입구입니다. 요청에는 브리지 토큰이 필요합니다(3절).

## 2. 이 컴퓨터 전용 설정

### config.local.yaml

```yaml
cli_models:
  codex: <모델 이름>            # `codex exec -m …` 로 전달. 없으면 CLI의 기본 모델

cli_options:
  claude_light: true            # 기본 켬: MCP 서버 · 스킬 없이 읽기 도구만 (호출당 입력 약 51,000 → 8,000 토큰)
  claude_model: sonnet          # 선택: `claude --model`
  claude_effort: medium         # 선택: low | medium | high | xhigh | max
  codex_light: true             # 기본 켬: 플러그인 · 메모리 · 훅 · 연결 앱 없이 (감리 1회 약 52,000 → 7,000 토큰)
  codex_reasoning_effort: high  # 선택: minimal | low | medium | high | xhigh
```

이 파일이 있는 이유: 그러지 않으면 Codex는 `~/.codex/config.toml`이 가리키는 모델로 돌고, 로그인한 요금제가 그 모델을 제공하지
않으면 모든 Codex 호출이 몇 초 만에 실패합니다. 여기서 정하면 평소 쓰는 Codex 설정은 건드리지 않습니다.

콘솔의 **AI 설정**에서 고른 모델과 추론 강도가 있으면 이 파일보다 먼저 적용됩니다.

### companion.local.json

```json
{"port": 8200}
```

콘솔 포트입니다. 정하지 않으면 기본 8081을 쓰고, 그 포트가 다른 프로그램에 잡혀 있으면 다음 빈 포트를 자동으로 씁니다.
여기서(또는 환경 변수 `TRIBUNAL_PORT`로) 직접 정한 포트는 몰래 바꾸지 않습니다. 잡혀 있으면 서버가 멈추고 그렇게 말합니다.
실제로 떠 있는 주소는 `data/companion.port`에 기록되어, 실행 스크립트와 `director do`가 그것을 보고 콘솔을 찾습니다.

다른 로컬 프로그램이 작업을 넘길 수 있는 폴더는 `config.yaml`의 `bridge.allowed_roots`로 정합니다.

## 3. 콘솔 서버의 보호 장치

- 항상 `127.0.0.1`에만 열립니다.
- 모든 요청에 로컬 출처 검사를 합니다: 요청의 Host가 `localhost` 계열의 이 포트여야 하고, Origin이 있으면 그것도 같아야 합니다.
- `/ops/*`와 `/bridge/*`의 상태를 바꾸는 요청(역할 · 모델 설정, 계정, 작업 정지, 콘솔 끄기, 폴더 선택, 목표 넘기기)은 여기에 더해
  브리지 토큰(`data/bridge.token`, 처음 실행할 때 생성)을 요구합니다.
- 채팅, 프로젝트 선택, 승인 · 거절, 결과물 적용 · 폐기는 로컬 출처 검사와 중복 방지용 요청 번호로 보호합니다. 토큰은 요구하지 않습니다.
- 다른 프로그램이 같은 포트에서 듣고 있을 수 있으므로, 토큰을 보내기 전에 상대가 이 설치의 콘솔인지 확인합니다. 확인되지 않은
  상대와 프록시로는 토큰을 보내지 않습니다.
- 호출 안에서 한 일, 기록 상세처럼 명령과 경로가 담기는 읽기 주소도 이 컴퓨터에서 온 요청에만 답합니다.

## 4. 환경 변수

| 변수 | 용도 |
|---|---|
| `TRIBUNAL_PORT` | 콘솔 포트를 직접 지정 |
| `TRIBUNAL_DB_PATH` | 데이터베이스와 그 옆의 기록(작업, 잠금, 호출 흔적)을 다른 곳에 둠. 절대 경로여야 함. 데모 콘솔이 씀 |
| `*_API_KEY` | 있어도 무시됨. CLI를 부르기 전에 지움 |

## 5. 명령줄

```bash
python director.py do [-p 프로젝트] [--profile quick|standard|deep] [--no-apply] "목표"
python director.py mission -p 프로젝트 -g "목표" [--max-steps N] [--profile …] [--mission-id ID [--replan "이유"]]
python director.py run -p 프로젝트 -g "목표" [--architect-provider claude|codex|mock]
python director.py status [-r 실행번호]
python director.py resume 실행번호
python director.py clean-worktrees -p 프로젝트 [--dry-run] [--purge-reviewed]
```

- `do`는 가장 짧은 길입니다. 콘솔이 떠 있으면 거기에 작업을 넘기고, 진행은 한눈에 탭에서 보입니다. 넘긴 작업의 프로젝트가 콘솔에서 선택된 프로젝트와 다르면 콘솔의 프로젝트도 그쪽으로 바뀝니다(지시와 ARCHITECT의 답이 그 대화에 남기 때문). 콘솔 채팅이 처리 중일 때만 바꾸지 않습니다. `-p`를 생략하면 현재 폴더를 씁니다(git 저장소여야 함).
  `-p`로 git이 아닌 폴더를 지정하면 프로젝트로 준비해서 씁니다(다른 저장소 안의 폴더와 허용 폴더 자체는 제외).
- `do`는 콘솔이 요청을 거절하면 그 이유를 보여 주고 끝납니다. 콘솔에 닿지 못할 때만 이 명령 안에서 직접 돌리며, 그때도 콘솔과
  같은 폴더 규칙(`bridge.allowed_roots`, Tribunal 자신은 제외)을 지킵니다.
- `mission`은 작업을 직접 돌리고(`--no-apply`로 결과물을 작업 사본에 남김), `run`은 단계 하나만 돌립니다. 콘솔 밖에서 돈 작업도
  콘솔의 **작업 정지**로 멈출 수 있습니다. 다만 그때 돌고 있던 AI 호출 하나는 다른 프로그램이라 끊지 못하고 끝까지 갑니다.
- `resume`은 멈춘 실행 하나를 끝까지 돌립니다(그 실행이 속한 작업은 콘솔의 **이어서 시도**로 이어 갑니다).
- `clean-worktrees`는 더 필요 없는 작업 사본과 실행 브랜치를 정리합니다: 적용 · 폐기한 결과물, 닫힌 작업, 실패로 끝난 실행.
  결정을 기다리는 결과물과 충돌 파일을 건너뛰어 일부러 남겨 둔 작업 사본은 `--purge-reviewed`를 줘야 지웁니다. `--dry-run`으로
  먼저 목록만 볼 수 있습니다.
