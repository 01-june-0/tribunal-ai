# 인수인계 (2026-12-03 기준)

새 세션에서 개발을 이어 갈 때 먼저 읽는 문서입니다. 자세한 내용은 아래에 적은 문서들에 있고, 여기에는 현재 상태와 다음 할 일만 적습니다.

## 1. 지금 상태

- **저장소:** `main` 브랜치가 원격 `origin`(`01-june-0/tribunal-ai`, 공개)과 같습니다. 최신 커밋은 12-03의 「git으로 내보내기」입니다.
- **원본(upstream):** AI DEV DIRECTOR에서 갈라져 나왔습니다. 원본 저장소에는 절대 push하지 않습니다.
- **버전:** `3.2.2` (`v3.2.2` 공개, 12-07). 첫 릴리스 `v3.2.0`은 12-06에 공개했습니다.
- **테스트:** 이 맥에서 1212개 통과, 3개 건너뜀(12-07). GitHub Actions의 `tests`(macOS · Windows · Linux, 설치 시험 포함)와 `bundles`(세 운영체제 설치 파일)도 모두 통과했습니다.
- **Windows 실제 확인 (2026-12-01, 사용자):** 다음 세 가지를 실제 Windows에서 확인했습니다.
  - 「실행해 보기」를 두 번 연달아 누르면 앞서 연 창이 닫히고 같은 포트로 다시 뜹니다.
  - 「한눈에」 결과 카드의 「원본에 적용…」 버튼이 동작합니다.
  - 「결과 적용」 스위치가 동작합니다.

## 2. 최근에 한 일 (2026-11-26 ~ 12-01)

자세한 내용은 [CHANGELOG.md](CHANGELOG.md)에 있습니다.

| 날짜 | 내용 | 커밋 |
|---|---|---|
| 11-26 | 직접 실행 모드와 명령 가로채기 ([AGENT_MODE.md](AGENT_MODE.md)) | `af9a0ff` 등 |
| 11-30 | 진행 상황 실시간 표시 | `674cb0e` |
| 11-30 | 결과를 대화로 이어 고치기 | `3d91dc0` |
| 11-30 | Windows에서 PowerShell식 실행 명령을 cmd용으로 고침 | `7266b2a` |
| 11-30 | 입력창 아래 「결과 적용: 통과하면 바로 · 끝나면 · 직접」 스위치 (`core/apply_setting.py`) | `205d1ea` |
| 12-01 | 「실행해 보기」에서 이미 쓰이는 고정 포트는 빈 포트로 바꿈. 「한눈에」 카드에 「원본에 적용…」 버튼 | `297f467` |
| 12-01 | 「실행해 보기」 창 자동 정리. 아래에 따로 설명 | `3a5f7f1`, `a9a63fb` |
| 12-03 | 「git으로 내보내기」: 결과를 새 브랜치로 커밋하고, 원하면 올려서 초안 PR (`core/git_export.py`) | 「git으로 내보내기」 커밋 |
| 12-04 | 적용된 결과를 지금 브랜치에 「git으로 커밋」 | 「git으로 커밋」 커밋 |
| 12-05 | Intel Mac 설치 파일 | `19ae023` |
| 12-05 | 앱 안에서 업데이트(카드 · 내려받기 · sha256 확인 · 바꿔치기 도우미)와 릴리스 작업 | 「앱 안에서 업데이트」 커밋 |
| 12-06 | 첫 릴리스: 버전 `3.2.0`, 릴리스 노트, `v3.2.0` 태그 | 「첫 릴리스 v3.2.0」 커밋 |
| 12-06 | 소개 페이지 `https://01-june-0.github.io/tribunal-ai/` (`site/`, `pages` 작업) | 「소개 페이지」 커밋 |
| 12-06 | 소개 페이지에 GitHub 별 누르기 버튼과 영어 페이지(`/en/`) | 「별 누르기와 영어 페이지」 커밋 |

**「실행해 보기」 창 자동 정리**
- Tribunal이 연 실행 창을 `<data>/run-scripts/open-tries.json`에 기록합니다.
  - Windows는 창의 프로세스 번호와 시작 시각을 적습니다.
  - macOS는 스크립트가 적은 자기 번호(`$$`)를 씁니다.
- 새로 실행할 때와 콘솔이 끝날 때, 기록한 창과 그 안의 서버를 닫습니다.
- 번호가 다른 프로그램에 다시 쓰였으면 건드리지 않습니다.
- 코드는 `core/run_preview.py` 아래쪽 「the windows Tribunal opened」 부분에 있습니다.

## 3. 다음 할 일 (사용자가 고를 때까지 기다리는 것)

1. **git 연동:** 끝. 적용 전 결과의 「git으로 내보내기」와 적용된 결과의 「git으로 커밋」 모두 macOS · Windows에서 실제 GitHub까지 확인했습니다(비공개 시험 저장소 `01-june-0/tribunal-export-check`에서. 12-05에 지움).
2. **첫 공개 릴리스:** 앱 안 업데이트는 릴리스가 있어야 동작합니다. `v<버전>` 태그를 올리면 `release` 작업이 설치 파일 4개와 wheel을 초안 릴리스로 올리고, GitHub에서 「Publish release」를 눌러 공개합니다(docs/PACKAGING.md). 첫 릴리스 때 Mac · Windows에서 앱 안 업데이트를 끝까지 확인해야 합니다.
   - 12-06: `v3.2.0` 태그를 올림. 릴리스 노트는 `docs/releases/v3.2.0.md`. 공개 뒤 앱 안 업데이트를 끝까지 확인하려면 3.2.0을 깔고 다음 릴리스(예: `v3.2.1`)를 내서 받아 봐야 합니다.
   - 태그와 릴리스는 사용자의 명시적인 허락이 있어야 만듭니다.
3. **서명과 공증:**
   - Apple 개발자 계정(연 $99)과 Windows 코드 서명 인증서가 필요합니다.
   - 계획은 [PACKAGING.md](PACKAGING.md) 5단계와 8절에 있습니다.
4. **Intel Mac 빌드:** 끝(12-05). CI가 Apple Silicon용과 Intel용 dmg를 함께 만듭니다. 실제 Intel Mac에서 열어 보지는 않았습니다.

실제로 돌려 확인하지 않은 기능은 [CHANGELOG.md](CHANGELOG.md)의 「실제로 돌려 확인하지 않은 것」에 모아 두었습니다.

## 4. 실행과 시험

```bash
.venv/bin/python -m pytest -q -p no:cacheprovider -W ignore      # 전체 테스트, 약 4~5분
```

```bash
sh start-companion.sh      # 콘솔 켜기 (포트는 companion.local.json, 이 맥은 8181)
```

```bash
sh stop-companion.sh       # 콘솔 끄기
```

```bash
.venv/bin/python scripts/demo_console.py --no-live --port 8190 --dir <임시 폴더>   # 지어낸 데이터로 읽기 전용 콘솔
```

**CI 결과 보기**

```bash
gh run list -R 01-june-0/tribunal-ai --commit <커밋>
```

- `tests`가 실패하면 `gh run view <id> -R 01-june-0/tribunal-ai --log-failed`로 원인을 봅니다.
- `bundles`는 설치 파일을 만드는 작업입니다. 테스트 파일만 바꾼 커밋에서는 돌지 않을 수 있습니다.

## 5. 개발할 때 지키는 것

- **테스트**
  - 전체 테스트는 한 번에 하나만 돌립니다. 두 프로세스가 동시에 돌리면 `runs/` 정리가 꼬입니다.
  - 테스트는 실제 AI CLI를 부르지 않습니다. 실제 작업(미션)은 사용자의 구독 한도를 쓰므로, 돌리기 전에 먼저 묻습니다.
  - 시험용 프로젝트에서 낸 결과물은 시험이 끝나면 버립니다.
  - Windows 전용 경로나 동작은 테스트에서 `os.name`을 바꾸어 흉내 냅니다. 이때 실제 파일 경로를 쓰는 부분은 따로 막아야 합니다. 경로 구분자 차이(`/`와 `\`)로 Windows CI에서만 실패한 일이 있습니다.
- **화면**
  - 모델이나 파일에서 온 글자는 `textContent`나 `el()`로만 넣습니다.
  - 새 문구를 넣으면 `console/i18n.js`에 영어 문구도 넣습니다.
  - 화면 이름이나 배치처럼 취향이 걸린 변경은 시안을 먼저 보여 주고 고르게 합니다.
- **계정**
  - 로그인 · 로그아웃 버튼을 누르거나, CLI의 auth 명령을 직접 실행하지 않습니다. 사용자의 실제 계정이 바뀝니다.
- **실제 콘솔(8181)**
  - 설치, 로그인, 만들기 버튼을 누르지 않습니다.
  - 엔진 코드를 바꾼 뒤에는 쉬는 동안 콘솔을 다시 켭니다.
- **커밋과 push**
  - 커밋과 push는 사용자가 「올려줘」라고 할 때만 합니다.
  - 올린 뒤에는 CI 결과를 확인합니다.
- **릴리스**
  - 릴리스 워크플로(`release.yml`) 빌드가 성공으로 끝나면 항상 Draft Release를 공개(`gh release edit -R 01-june-0/tribunal-ai v<버전> --draft=false --latest`)하고, `site/index.html` · `site/en/index.html`의 정적 fallback 배지·카드도 해당 버전으로 동기화해 `main`에 반영합니다.
- **문서**
  - 변경하면 [CHANGELOG.md](CHANGELOG.md)에 항목을 더합니다.
  - [DEVELOPMENT.md](DEVELOPMENT.md)의 「현재 결과」 테스트 수도 고칩니다.

## 6. 문서 지도

| 문서 | 내용 |
|---|---|
| [README.md](../README.md) | 소개, 설치, 비용 안내 |
| [ARCHITECTURE.md](ARCHITECTURE.md) | 구조, 역할(설계 · 제작 · 감리), 흐름 |
| [CONSOLE.md](CONSOLE.md) | 콘솔 화면(한눈에 · 자세히)과 서버 주소 |
| [CONFIGURATION.md](CONFIGURATION.md) | `config.yaml`, 로컬 설정 파일 |
| [AGENT_MODE.md](AGENT_MODE.md) | 직접 실행 모드와 명령 가로채기 |
| [DEVELOPMENT.md](DEVELOPMENT.md) | 테스트, 실제 작업으로 시험하는 법, 코드 규칙 |
| [PACKAGING.md](PACKAGING.md) | 설치 파일, 서명, 릴리스 계획 |
| [CHANGELOG.md](CHANGELOG.md) | 바뀐 것, 확인하지 않은 것, 미뤄 둔 것 |
