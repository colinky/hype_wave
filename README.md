# Hype Wave

Apple Music·Spotify·멜론·YouTube Charts의 순위를 수집해 Aiven PostgreSQL에 저장하고 YouTube Music 재생목록을 갱신합니다. [공개 차트](https://colinky.github.io/hype_wave/)는 GitHub Pages에서 정적 JSON을 읽습니다.

## ㅁ 일일 동기화

[Daily Unified Music Sync](.github/workflows/daily-sync.yml)는 매일 **한국시간 09:32, 14:13, 15:59**에 실행하도록 예약돼 있습니다. 수동 실행은 GitHub Actions에서 최신 `main`을 선택한 뒤 **Run workflow**를 누릅니다. 예약·수동 실행 모두 실제 DB와 재생목록을 변경합니다.

| 실행일(UTC) | 작업 | 처리 내용 |
|---|---|---|
| 매일 | `KR-Top-Songs`, `KR-Top-100`, `Seoul-Top-25`, `Busan-Top-25` | Apple Music 한국·서울·부산 차트 |
| 매일 | `Top-100-Daily`, `Gen-Z-Daily` | 멜론 일간 차트와 세대별 합산 차트 |
| 매일 | `Melon-Indie-Top100` | 멜론 DJ 인디음악 TOP100 |
| 화요일 | `Melon-Track-Zero-Top100`, `Melon-Indie-New` | 멜론 DJ 트랙제로 TOP100과 인디 신곡 |
| 월요일 | `Top-100-Weekly`, `Weekly-Hot-100` | 멜론 주간 차트와 YouTube 한국 주간 차트 |
| 금요일 | `Hot-Hits-Korea`, `Fresh-Indie-Korea` | Spotify 재생목록. Fresh-Indie는 두 목록을 합치고 게시 순서만 섞음 |
| 매일 마지막 | `Hype-Wave-Daily` | 통합 점수 상위 100곡 게시 |

- 실행기는 시작 시점의 UTC 날짜를 `HYPE_SYNC_DATE`로 고정합니다. Apple 일간 차트는 전날이 원본 기준일이고, Hype 표시일은 그 다음 날입니다. 멜론과 YouTube는 원본의 집계 기간을 사용합니다.
- YouTube 주간 차트는 직전 금요일부터 목요일까지의 순위 100개와 매칭 결과를 저장하고 전체 또는 부분 게시를 검증하면 완료됩니다. 월요일 작업이 미완료되면 화요일에 한 번 자동 재시도합니다.
- 수동 실행에서 `weekly_only`를 선택하면 UTC 월·화요일에만 YouTube 주간 작업을 실행합니다. 화요일 자동 재시도 이후에도 원본·매칭이 준비된 주차의 게시를 재시도하거나, 해당 주차의 공식 CSV를 `weekly_csv`로 지정해 원본부터 복구할 수 있습니다.
- 다른 주간 작업은 미완료 또는 부분 게시 상태이면 예정일의 다음 날까지 다시 시도합니다. 금요일 작업은 토요일까지입니다.
- 멜론 DJ 주간 목록의 수정일이 이번 화요일보다 이르면 갱신을 기다립니다. 수요일까지 갱신되지 않은 작업은 실패로 보고하고 기존 목록은 유지합니다. 수요일 보충 수집도 화요일 기준으로 저장합니다.

### ㅇ 실행 결과 확인

1. Actions 요약에서 작업별 요청 수, 실제 게시 수, 제외 수를 확인합니다. 멜론 DJ와 YouTube 주간은 원본 수와 매칭 수도 표시합니다. 원본 100곡 중 매칭된 98곡을 모두 게시하면 `full`입니다. 요청한 영상 중 일부를 제외하고 나머지 순서를 검증한 경우에는 `partial`로 구분하고 경고를 남깁니다. `published`는 변경 완료, `skipped_current`는 이미 목표와 일치한 경우입니다.
2. 수집·매칭이 완료된 경우 게시가 실패해도 웹 이력은 갱신할 수 있습니다. 반대로 Hype 입력이 준비되지 않으면 통합 계산과 이력 갱신을 보류합니다.
3. 실행기가 내보낸 이력과 디스크에서 다시 읽은 파일을 검증한 뒤 `history_ready=true`를 출력합니다. 워크플로가 취소되지 않았고 이 신호가 있을 때만 [history.json](docs/api/history.json)의 변경분을 커밋하고 푸시합니다. 실패한 실행도 이력 커밋 여부를 따로 확인합니다.

## ㅁ 실행 환경과 인증

저장소 루트에서 Python 3.11을 사용합니다. 운영 DB에는 테이블·제약·인덱스와 제한 계정 권한이 미리 구성돼 있어야 합니다. 동기화는 스키마를 검사하며 테이블을 자동 생성하지 않습니다.

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m pip check
mkdir -p .secrets
```

GitHub의 **Settings → Secrets and variables → Actions**에 다음 네 값을 등록합니다. 워크플로가 이력을 푸시하려면 저장소 콘텐츠 쓰기 권한이 필요합니다.

| Actions Secret | 로컬 설정 |
|---|---|
| `AIVEN_DB_URI` | `.secrets/.env`에 제한 계정의 PostgreSQL URI 지정. `sslmode=require` 유지 |
| `AIVEN_DB_HOST` | 같은 파일에 URI와 일치하는 호스트명만 지정 |
| `AIVEN_DB_CA_CERTIFICATE` | 같은 파일에 CA 인증서의 PEM 본문 전체 지정. 파일에서는 줄바꿈을 `\n`으로 표기 |
| `YTMUSIC_BROWSER_JSON` | `.secrets/browser.json`의 전체 내용. Actions가 실행 중 파일로 복원하고 종료 시 삭제 |

**로컬 설정 예시** — `.secrets/.env`의 예시 값을 실제 접속 정보로 바꿉니다. 셸 환경변수, 루트의 `.env`, `.secrets/.env` 순으로 먼저 설정된 값을 사용합니다.

```dotenv
AIVEN_DB_URI="postgresql://hype_sync:PASSWORD@HOST:PORT/defaultdb?sslmode=require"
AIVEN_DB_HOST="HOST"
AIVEN_DB_CA_CERTIFICATE="-----BEGIN CERTIFICATE-----\nCERTIFICATE_BODY\n-----END CERTIFICATE-----"
```

Actions Secret에는 변수명이나 바깥 따옴표를 제외한 값만 넣습니다. 인증서는 여러 줄 PEM도 지원합니다. 로컬 인증 파일이 없거나 만료되면 다음 명령으로 생성합니다. 인증 파일과 접속 정보는 Git에 올리지 않습니다.

```bash
ytmusicapi browser --file .secrets/browser.json
chmod 600 .secrets/.env .secrets/browser.json
```

### ㅇ 연결과 입력 검증

다음 명령은 DB에 읽기 전용으로 연결해 스키마와 최근 완료된 Apple 기준의 Hype 표시일을 확인합니다. 이어서 현재 웹 이력의 형식과 순위를 검사합니다.

```bash
python - <<'PY'
import json
from pathlib import Path
from hype_db import connect, latest_hype_history_date, validate_frontend_history
from hype_db.common import load_dotenv

load_dotenv(".env")
load_dotenv(".secrets/.env")
with connect(read_only=True) as conn:
    print("DB", latest_hype_history_date(conn))
history = json.loads(Path("docs/api/history.json").read_text(encoding="utf-8"))
validate_frontend_history(history, history["dates"][0])
print("Web", history["dates"][0], len(history["dates"]))
PY
```

DB 날짜가 없으면 완료된 Apple 원본을 확인합니다. DB 날짜가 웹 최신일보다 이전이면 증분 출력이 중단됩니다. 기존 파일이 손상돼도 덮어쓰지 않습니다.

## ㅁ 로컬 실행

[통합 실행기](sync_all.py)는 [작업 설정](config/sync_config.json) 순서대로 실행합니다. `--help`와 `--env-file`을 지원합니다. **미리보기는 개별 모듈의 `--dry-run`을 사용합니다.** 통합 실행기에 `--dry-run`을 전달하면 종료 코드 2로 중단됩니다.

```bash
# DB의 완료 자료로 Hype 계산만 확인
python -m charts.hype_moment --yt-playlist-id PLAYLIST_ID --dry-run

# Apple 원본 수집과 매칭을 확인하되 DB 저장과 게시 생략
python -m collectors.apple_music --job-name KR-Top-Songs --apple-chart-limit 200 \
  --apple-playlist-urls https://music.apple.com/kr/new/top-charts/songs \
  --yt-auth .secrets/browser.json --skip-playlist-update --dry-run
```

개별 수집기의 `--dry-run`에도 원본 조회, DB 읽기, YouTube Music 인증이 필요할 수 있습니다. 실제 실행은 아래 두 명령 중 목적에 맞는 하나를 사용합니다. 동시 쓰기는 PostgreSQL 세션 잠금으로 차단합니다.

```bash
python sync_all.py
HYPE_WEEKLY_ONLY=true python sync_all.py
```

### ㅇ 작업별 옵션

개별 실행은 `python -m 모듈명` 형식입니다. 수집기에는 설정과 일치하는 `--job-name`, `--yt-playlist-id`, `--yt-auth .secrets/browser.json`을 지정합니다. 단독 실행에서 웹 이력 출력을 보류하려면 `HYPE_DEFER_HISTORY_EXPORT=1`을 사용합니다. Apple·Spotify·멜론의 `--no-db-cache`는 기존 매칭 캐시 사용을 제어합니다.

| 모듈 | 주요 옵션과 주의점 |
|---|---|
| `collectors.apple_music` | `--apple-playlist-urls`, `--apple-chart-limit`, `--reference-period`. `--skip-playlist-update`만 지정하면 수집·매칭 결과는 저장합니다. |
| `collectors.spotify` | `--spotify-playlist-urls`, `--spotify-track-limit`, `--shuffle`. 필수 원본 하나라도 실패하면 합본을 게시하지 않습니다. |
| `collectors.melon` | 일반 차트와 DJ는 `--melon-urls`, 연령별 차트는 `--melon-generation-gens 1 2`를 사용합니다. 두 세대의 날짜가 일치해야 합산합니다. `--top-k`는 합산 수, `--album-cache-ttl`은 앨범 캐시 유효 일수입니다. |
| `collectors.youtube_music` | `--youtube-charts-csv`, `--chart-period-end`, `--compare-csv`, `--source-report-json`. `--db-only`는 게시를 생략하며 `--no-resolve`는 영상 검색을 생략합니다. |
| `charts.hype_moment` | `--history-date YYYY-MM-DD`, `--limit`. 해당 날짜의 Apple 원본이 완료돼 있어야 합니다. 날짜를 지정한 실제 단독 실행은 이력 출력이 켜져 있으면 전체 보관 기간을 재계산합니다. |

### ㅇ 멜론 DJ 플레이리스트

작업별로 `service=melon`, `list_type=playlist`, 원본 URL 하나와 대상 ID를 지정합니다. 원본을 일부만 읽으면 기존 DB 순서와 재생목록을 유지합니다. 셔플과 Hype 집계는 적용하지 않습니다. 차트의 기본 수집 상한은 100곡이며 DJ는 전체를 수집합니다. DJ에서 명시한 `--track-limit`은 전체 검증 이후 적용됩니다.

```bash
# DB 저장과 게시 없이 인디 신곡 목록의 수록곡 수와 순서 검증
python -m collectors.melon --job-name Melon-Indie-New \
  --melon-urls 'https://www.melon.com/mymusic/dj/mymusicdjplaylistview_inform.htm?plylstSeq=457622720' \
  --db-only --dry-run

# 연령별 차트의 원본과 합산 확인
python -m collectors.melon --melon-generation-gens 1 2 --db-only --dry-run
```

DJ 매칭을 미리 보려면 `--dry-run`을 유지하고 `--db-only`를 빼고 `--yt-auth .secrets/browser.json --yt-playlist-id 대상ID`를 추가합니다. `--db-only` 단독 실행은 DB에 저장합니다. `enabled`는 통합 실행기에만 적용됩니다. 직접 실행할 때도 대상 ID와 작업명이 설정과 일치해야 합니다.

### ㅇ YouTube 주간 차트

Actions에서 `source_validation`으로 실패하면 [한국 주간 인기곡](https://charts.youtube.com/charts/TopSongs/kr/weekly)에서 로그에 나온 종료일의 공식 CSV를 내려받습니다. 공식 재생목록이 99곡인 경우에도 원본 100개 순위를 임의로 보충하지 않습니다.

macOS에서는 아래 예시의 파일명을 다운로드한 원본 파일명으로 바꿔 실행하면 Actions 입력값이 클립보드로 복사됩니다.

```bash
file="$HOME/Downloads/youtube-charts-top-songs-kr-weekly-20261224.csv"
{ printf '%s:' "${file##*/}"; base64 -i "$file" | tr -d '\n'; } | pbcopy
```

- **수동 복구**는 기존 **Run workflow**의 `weekly_csv`에 복사한 값을 붙여 넣습니다. 주간 차트와 함께 Hype까지 갱신하려면 `weekly_only`를 해제하고 전체 동기화를 실행합니다. 입력값은 실행 기록에 표시될 수 있으므로 공식 차트 파일만 사용합니다.
- **예약 실행**에 미리 제공하려면 같은 값을 선택 사항인 Actions Secret `YOUTUBE_CHARTS_WEEKLY_CSV`에 저장합니다. 해당 주차의 파일이 없으면 기존 온라인 수집을 진행합니다. 지난 주차의 Secret은 무시합니다.
- UTC 월·화요일에 직전 목요일로 끝나는 파일만 사용합니다. 수동 입력이 우선하며 파일명과 1~100위, 곡 정보가 검증돼야 합니다. 파일은 실행 중 임시 폴더에서만 사용하며, 이미 완료된 주차는 다시 게시하지 않습니다.

로컬에서 YouTube 주간 차트의 브라우저 조회를 사용하려면 `python -m playwright install webkit`을 실행합니다. Actions는 필요할 때만 설치합니다. 다음 예시는 다운로드한 공식 CSV를 **DB에 반영**하고 재생목록 게시와 웹 이력 출력을 생략합니다.

```bash
HYPE_DEFER_HISTORY_EXPORT=1 python -m collectors.youtube_music \
  --youtube-charts-csv youtube-charts-top-songs-kr-weekly-20261001.csv \
  --chart-period-end 2026-10-01 --yt-auth .secrets/browser.json --db-only
```

## ㅁ 수집·매칭·집계 기준

- [작업 설정](config/sync_config.json)에서 `enabled`, `service`, `source_urls`, `target_id`, `entity_limit`, `schedule`을 관리합니다. 작업명은 DB 이력과 연결됩니다. Hype 입력은 `include_in_hype`, `hype_group`, `hype_weight`로 결정합니다.
- [매칭 설정](config/matching_alias.json)의 `artists`, `titles`, `albums`에는 같은 가수·곡·앨범의 다른 표기를 묶습니다. `verified_single_artists`에는 서비스별 곡·아티스트 ID와 YouTube 채널을 대조한 단일 가수만 등록합니다. `overrides`는 `"제목|아티스트": "영상 ID"` 형식입니다.
- Apple의 `KR-Top-100`과 `KR-Top-Songs`는 각각 100곡과 200곡을 요청합니다. 두 작업 모두 한국 URL 하나와 연속된 순위, 원본 곡 ID가 필요하며 셔플을 허용하지 않습니다.
- Spotify 순위는 미국 응답을 기준으로 삼고 한국어 조회에 실패해도 유지합니다. 앨범은 Spotify 공개 목록과 곡 페이지에서 동일한 곡 ID로만 확인합니다. 403·429 또는 연속 오류 3회가 발생하면 앨범 보강을 중단하고 수집된 순위를 사용합니다.
- YouTube 주간 원본은 공식 CSV → 영어·한국어 API → WebKit → 공식 재생목록 순으로 확인합니다. 직접 지정한 CSV는 원본 1~100위와 종료일을 확인하고 실패하면 중단합니다. 날짜가 없는 공식 재생목록은 최근 집계 주차에만 사용하며, 직전 원본 100위와 비교할 수 없거나 순위가 모두 같으면 보류합니다.
- [DB 저장](hype_db/store.py)은 같은 기간의 순위를 한 번에 교체합니다. 확정 전 중단되면 직전 완료본을 보존합니다. 같은 영상의 여러 원순위를 보관하되 매칭·게시에는 중복을 제거합니다.
- [Hype 점수](charts/scoring.py)는 1~100위의 순위 점수를 그룹별로 한 번씩 반영합니다. Apple 한국 Top 100과 멜론 Gen-Z에 각각 40%, YouTube 주간에 20%를 적용합니다. Gen-Z 자체 가중치는 10대 60%, 20대 40%입니다.

## ㅁ 재생목록 게시와 중단 복구

[게시 처리](playlists/sync.py)는 기존 목록이 그대로이면 필요한 추가·삭제·이동만 수행합니다. 한 번에 최대 50곡씩 처리하고 결과 순서를 확인합니다. 변경 응답이 불확실할 때는 같은 요청을 자동 재전송하지 않습니다.

- YouTube Music에서 편집을 확인한 뒤 DB 연결이 끊기면 편집 결과 저장만 한 번 더 시도합니다. 커밋 응답이 유실된 경우 DB를 다시 읽어 같은 결과가 이미 저장됐는지 확인합니다. 저장을 확인할 수 없으면 후속 편집을 중단합니다.
- 일반 게시 직전 재조회에서 곡, 항목 ID 또는 순서가 바뀌면 최신 목록의 삭제 대상을 확인하고 같은 재생목록을 비운 뒤 다시 채웁니다. 수동으로 추가한 곡도 삭제됩니다. 이전 실패를 처리하는 도중 목록이 바뀌면 편집을 보류합니다.
- `687 views • 0 tracks`에서 687은 조회수입니다. 빈 목록은 소유자 응답의 대상 ID와 명시된 0곡, 남은 항목·추가 페이지 유무를 확인합니다. 응답 누락만으로 0곡으로 처리하지 않습니다.
- 삭제 중에는 남은 곡 수가 줄고 이미 삭제한 항목이 다시 나타나지 않으면 최신 목록으로 계속합니다. 0곡을 확인한 뒤 원래 요청 순서로 등록합니다. 추가를 시작한 뒤에는 중단되더라도 다시 전체 삭제하지 않습니다.
- 표시 101곡·조회 100곡처럼 개수가 계속 다르면 전체 항목의 식별자와 순서를 확인합니다. 삭제 가능한 전체 목록을 확보한 경우에만 목록을 비우고 빈 상태를 검증한 뒤 다시 채웁니다.
- YouTube Music이 영상을 음원으로 바꾸면 [대체곡 검증](playlists/substitution.py)에서 제목·버전·길이와 아티스트 ID를 대조합니다. 공식 뮤직비디오와 음원이 서로를 가리킬 때만 아래 예외를 적용합니다.
  - 제목이 같고 음원에서 일부 참여자 ID만 빠진 경우 길이 차이가 2초 이내여야 합니다. 라이브 곡은 공연장 표기와 번역 제목을 분리하되 라이브 표시를 유지합니다. 아티스트 ID가 다르면 주 아티스트의 한·영 이름과 참여자 표기를 모두 확인합니다.
  - 공식 뮤직비디오가 더 길고 제목과 아티스트 ID가 같으며 별도 버전 표시가 없으면 음원 길이의 10%까지(초 단위 반올림, 최대 25초) 허용할 수 있습니다.
  - [등록된 유통사](config/matching_alias.json)의 영상은 `music_distributors`의 채널 ID와 이름을 확인합니다. 영상의 전체 아티스트 표기와 한·영 제목, 연도를 음원 및 연결된 공식 뮤직비디오와 대조하고 각각 길이 차이가 2초 이내인지 확인합니다.
- 삭제된 숨김 곡과 잘못된 대체곡은 제외할 수 있습니다. 신규 추가가 승인된 곡이 다른 영상으로 바뀌고 대체 영상의 아티스트를 식별할 수 없으면 해당 곡을 제외합니다. 나머지 곡과 순서를 다시 확인한 뒤 부분 게시합니다.
- 기존 곡의 식별 정보 누락, API 통신 실패, 추가 승인 여부가 불분명한 경우에는 이 규칙으로 곡을 제외하지 않습니다.
- `recovery_required` 또는 `mutation_failed`로 끝난 작업도 다음 정규 실행에서 바로 재검증합니다. 이전 요청과 응답이 모두 일치하고 현재 항목과 순서가 안정적이면 이전 실패를 감사 기록에 남기고 최신 차트로 새 게시를 시작합니다. 이미 채운 정상 곡은 재사용합니다.
- `running` 등 종료가 불명확한 작업은 시작 3시간 후부터 확인합니다. 쓰기 잠금, 편집 응답, 곡 식별, 소유권을 확인할 수 없으면 날짜가 바뀌어도 재전송하지 않습니다.
- 지연된 작업은 최신 완료된 매칭과 일치할 때만 게시합니다. Hype 통합 목록은 최신 집계일에만 게시하고, 과거 날짜 조회는 `--dry-run`으로 실행합니다.

오류에 표시된 실행 ID와 재생목록 ID로 [복구 명령](operations/reconcile_playlist_update.py)을 실행하면 현재 상태와 권고 조치만 조회합니다. 수동 복구는 지정한 실행의 원래 요청을 재개하거나 기존 목록을 복원합니다. 최신 차트는 다음 정규 동기화에서 다시 게시합니다.

```bash
python -m operations.reconcile_playlist_update \
  --run-id RUN_ID --playlist-id PLAYLIST_ID --yt-auth .secrets/browser.json
```

`action`이 `blocked`이면 `reason`을 확인하고 감사 기록을 유지합니다. 복구 가능 판정을 받으면 예약·수동 작업이 모두 중지됐는지 확인한 뒤 같은 명령에 `--apply --workers-quiescent`를 추가합니다. `--reclaim-recovery`는 중단된 복구의 인수, `--append-missing-last`는 기존 요청의 마지막 한 곡만 누락된 특수 복구에 사용합니다.

## ㅁ 웹 데이터와 이력 복원

[차트](docs/index.html)는 [이력 JSON](docs/api/history.json)의 공통 곡 정보(`tracks`)와 날짜별 순위(`rankings`)를 읽습니다. 기본 실행은 최신 날짜만 갱신하고 31일 범위를 유지합니다. 중간 누락일이 자동으로 채워지지는 않습니다.

전체 재계산이 필요하면 DB의 최신 완료일을 먼저 확인하고 아래 명령으로 백업 후 재작성합니다. 완료된 원본이 없는 날짜는 생성되지 않습니다. 현재 곡 정보와 점수 규칙을 적용하며 로컬 변경분의 커밋·푸시는 별도입니다.

```bash
mkdir -p backups/history &&
cp docs/api/history.json "backups/history/history.$(date -u +%Y%m%dT%H%M%SZ).json" &&
python - <<'PY'
from hype_db import export_frontend_history
from hype_db.common import load_dotenv

load_dotenv(".env")
load_dotenv(".secrets/.env")
data = export_frontend_history("docs/api/history.json", days=31, full_rebuild=True)
print(data["dates"][-1], data["dates"][0], len(data["dates"]))
PY
```

[Editor's Choice](docs/api/editors-choice.json)는 `editions`에 연도별 원문 순서대로 직접 관리합니다. `videos`에는 확인된 영상만, `reason`에는 선정 이유를 기록합니다. 개별 평이 없으면 `null`을 사용합니다. 원문이 없는 2017·2018년은 `source_url`과 `reason`을 생략합니다.

로컬 화면은 `python -m http.server 8765 --bind 127.0.0.1 --directory docs`로 실행합니다. [일간 차트](http://127.0.0.1:8765/#charts)와 [연간 선정 목록](http://127.0.0.1:8765/#editors-choice) 사이를 전환하고 날짜·서비스별 순위와 영상 링크를 확인합니다.
