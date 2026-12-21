# CDS 작업 지침 (Claude Code용)

이 파일은 세션마다 자동으로 읽힌다. 로컬 세션과 클라우드 프로젝트가 함께 쓰는 **유일한 기준**이므로 짧게 유지한다.
공개 저장소다. 비밀값, 개인 경로, 개인 정보는 절대 적지 않는다.

## 1. 프로젝트 구성
- **생산(이 폴더)**: SSalKim/CDS-Public-Charts. Actions `public_charts.yml`(메인 코디네이터)과 `public_charts_helper.yml`(GitHub 호스팅 보조 러너).
- **뷰어**: SSalKim/CDS. Pages는 `pages.yml`/`pages_deploy.py`로 배포되며, `?v=`는 배포 때 해시로 바뀐다.
- **도메인**: 뷰어는 `cds3.uzo1o1.party`, R2 이미지는 `cds.uzo1o1.party`(버킷 cds-public-charts). cds4와 github.io는 12월 중순까지 레거시로 유지한다.
- **스케줄러**: Cloudflare Worker(`cloudflare/worker.js`)가 1분마다 생산 런을 dispatch한다. **GitHub push로는 배포되지 않는다.** 사용자가 대시보드에 코드를 붙여 넣어 배포한다.
- **멈춤 알림(12-22, 사용자)**: 별도 Worker `cloudflare/watch.js`가 10분마다 R2 공개 상태 파일만 읽어 일기도 생산 멈춤·모델별 지연·ECMWF 수신 멈춤·관측 멈춤·R2 저장 거절을 사용자 디스코드로 한 번씩만 알린다(풀리면 조용히 한 번). 모델별 기준 시각은 `public_charts/watch_targets.py`에 있고 생산 심장박동(`status/coordinator.json`의 `due`)으로 전달되므로, 바꿀 때 Worker를 다시 배포하지 않는다. 저장 거절은 `r2_refusals.py`가 모아 각 작업의 상태 파일 `refused`에 싣는다. 새 모델을 넣으면 `LIMITS`에도 넣는다. 설치는 `cloudflare/README.md`.
- **Meteogram**: `meteogram.yml`(GitHub 호스팅, 수동 dispatch, `dry_run` 기본 true, 명령 collect/stations/dem/probe-kma-ecmwf/probe-kma-kim)이 R2 `meteogram/`에 쓴다. 생산 런과 분리되어 있다. 결정 사항은 8장.
- **검증**: `verify.yml`(GitHub 호스팅, 하루 4번 cron `35 2,8,14,20 * * *` 실제 실행 + 매시 관측만(`obs`, Meteogram OBS용) + 수동 dispatch는 `dry_run` 기본 true, 명령 run/obs/probe-kma-obs/probe-kma-kim-upper)이 R2 `verify/`에 쓴다. 지상 예보는 Meteogram 지점 묶음을 그대로 쓴다. 뷰어는 CDS `verify.html`. 결정 사항은 9장.
  - 매시 관측은 GitHub cron `10 * * * *`만으로는 자주 빠져서(12-19 밤 8번 중 2번만 실행, OBS가 10KST에 멈춤) Worker가 meteogram 트리거의 14분 틱에 `verify.yml`을 `command: obs`로 dispatch한다(대상 `verify-obs`, 미완료 verify 런이 있으면 건너뜀, Cron Trigger 추가 없음). GitHub cron은 예비로 남긴다.
- **ECMWF 수신기**: `ecmwf_ingest.yml`(GitHub 호스팅, 수동 dispatch, `dry_run` 기본 true, 55분 상주)이 기상청 APIHUB 00/12Z asia gb1을 **한 번에 하나씩** 올라오는 즉시 받아 R2 `stage/ecmwf/`에 올린다. Meteogram collect와 일기도(asia 한반도 진단)가 이를 먼저 읽고, 없으면 직접 받는다. 결정 사항은 8장.
- **API허브 보조 계정(12-19, 사용자)**: 주 키 `KMA_APIHUB_AUTH_KEY`(apihub-pub, 일 50 GB)는 ECMWF gb1 전용으로 두고, 일반 계정 키 `KMA_APIHUB_AUTH_KEY_2`(apihub.kma.go.kr, 일 5 GB)가 있으면 작은 호출(KIM 영역 API, ASOS·존데 관측)에 쓴다(`public_charts/apihub_aux.py`, 호스트는 `KMA_APIHUB_HOST_2`로 바꿀 수 있음). 시크릿이 없으면 주 키로 예전처럼 동작한다. ECMWF에서 403(한도)이 나면 자정 KST까지 요청을 보내지 않는다.
- **현재 운영 변수**: R2_IMAGES/STATE=only, R2_MODE=required, WORKERS=4, HOSTED_HELPER=true, 보조 모델 `aifs,ukmo,gfs,cmc,aigfs`, 노트북 헬퍼(DUAL_COMPUTE)=false.

## 2. 소통 규칙
- 사용자가 보는 것은 **모두 한국어**로 쓴다. 답변, 진행 문구, 작업 목록, 도구 설명, 마무리 요약이 해당된다. 긴 세션 후반이나 요약 이후에도 마찬가지다.
- 커밋 메시지, PR 본문, 코드, 스크립트는 영어로 써도 된다.
- 사용량이 빠듯하다. 불필요한 테스트, 반복 폴링, 장황한 출력은 피한다.

## 3. 작업 규칙
- **머지**: 평소에는 사용자가 "CI 통과하면 머지"라고 해야 머지한다. 사용자가 "긴급패치, 수락 없이 머지"라고 한 경우에만 테스트 후 바로 머지한다.
- **GitHub 변수와 설정 변경**은 반드시 사용자 승인을 받는다. 변수는 **런이 생성될 때 고정되므로**, 바로 적용하려면 대기 중인 런을 취소해야 한다.
- **수동 재시작**: `gh workflow run public_charts.yml --ref main -f dry_run=false`. `dry_run`은 기본값이 true라서 이 옵션을 빼면 실패한다.
- **비밀값**:
  - KMA API 키는 출력하거나 로그에 남기지 않는다. `raise_for_status()`를 쓰지 않고, 요청 URL(authKey 포함)이 화면에 나오지 않게 한다.
  - 사용자에게 비밀값을 채팅에 붙여 넣으라고 하지 않는다.
- **R2 키(12-22)**: R2 객체 이름은 `public_charts/r2_keys.py`에만 선언하고, 키는 거기 선언된 함수로만 만든다(허용 목록이 그 선언에서 나온다). 다른 곳에서 문자열로 만든 키를 R2에 쓰면 `test_public_charts_r2_keys.py`가 실패한다. 이미 쓰는 이름은 뷰어와 Worker가 읽으므로 바꾸지 않는다.
- **커밋하지 않는 것**: `.claude/`, `.wrangler/`, 사용자 WIP 파일. 커밋할 때는 파일을 지정해서 add한다.
- **테스트**: 테스트를 돌릴 venv에 `requirements-public-charts.txt`를 설치한 뒤 실행한다.
  - `PYTHONPATH=tests python -m unittest discover -s tests -p 'test_public_charts*.py'` (약 3분, 663개)
  - 워커 테스트: `node --test tests/test_worker.mjs`. node 22 이상이 필요하다.
  - **CI**: 두 저장소의 `tests.yml`이 모든 PR에서 돈다(생산 `test`, 뷰어 `viewer`·`typhoon`). 필수 체크로 쓰는 이름이므로 잡 이름을 바꾸거나 path 필터를 넣지 않는다. 필터에 걸려 체크가 시작되지 않으면 PR이 계속 대기한다.

## 4. 진단 요령 (실제로 겪은 것)
- **실행 중인 런의 실시간 로그**: jobs/{id}/logs API는 잡이 끝날 때까지 404다. 대신 브라우저 창(사용자 GitHub 로그인 상태)에서 잡 페이지 `check-step`의 `data-job-step-backscroll-url`을 쓴다.
- **런이 로그 없이 멈춤**: 렌더 워커의 메모리 고갈이나 무한 계산을 먼저 의심한다(유선 화살표의 수렴점, PR #71).
- **모든 런이 "Image budget reached", 리드 0개**: 상태 파일의 행에서 계산한 계정별 바이트를 확인한다. 요약의 `retained_bytes`만 믿으면 안 된다(PR #73).
- **런이 job 0개로 `queued`에 갇혀 취소도 409**: GitHub의 좀비 런이다. 직접 dispatch는 돌고, Worker는 2시간이 지나면 무시한다(PR #74).
- **R2 원본 확인**: Cloudflare가 immutable 캐시를 내주므로 `?cb=랜덤`을 붙여 확인한다.
- **로그 분석**: `gh run view <id> --log`를 한 번에 하나씩 받는다. 병렬로 받으면 빈 로그가 나온다. 이벤트는 JSON 줄이다(`rendered_leads` 요약, `image_published`, `github_api_budget` 등).

## 5. 세션 운영
- **동기화 규칙**:
  - 코드와 지침의 기준은 GitHub `main` 하나다. 작업을 시작하기 전에 `git pull`로 최신 상태를 받는다.
  - 작업은 PR로 끝낸다. 그 PR에서 이 파일의 7장(앞으로 할 일)과 결정 사항도 함께 고친다.
  - 각 세션의 메모리에는 장애 분석 기록 같은 세부 메모만 둔다. 다른 세션도 알아야 하는 결정은 반드시 이 파일에 적는다.
- **작업 하나에 세션 하나.** 끝나면 새 세션을 연다. 대화가 길어질수록 매 턴 비용이 커진다.
- **로컬에서 할 일**: 운영, 장애 대응, 런 취소·재시작, 변수 변경, Cloudflare 배포, 비밀값이 필요한 작업.
- **클라우드로 넘길 일**: 테스트로 검증되고 PR로 끝나는 독립 코딩 작업(예: 렌더링 최적화, 리팩터링, 테스트 보강). 클라우드는 GitHub `main`에서 시작하므로 필요한 변경은 먼저 push한다. 클라우드에 운영 비밀값은 넣지 않는다. 사용자가 "클라우드에서 해줘"라고 하면 그 작업을 떼어 보낸다.

## 6. 지금까지의 개선 (요약)
| 시기 | 내용 |
|---|---|
| 11-19 | R2 manifest dual-write → required. WebP 팔레트로 용량 -55%. KMA 스타일(지형 가중 MSLP, 극값 공통 규칙, 굵은 등치선). 준비 슬롯 2→4 |
| 11-30~12-01 | 렌더 슬롯 5개 시험 → 처리량 이득 없음 → 4개 유지. 워커 메모리 수정 #38 |
| 12-02 | 뷰어 도메인 cds3, R2 도메인 cds로 이전. 지표 우선 prefetch #43/#44. 리드 순서는 최신 사이클 + 라운드로빈 유지(백로그 우선 제안 금지) |
| 12-03 | ICON은 DWD v1만 사용(#45). 사용량 통계 D1 일 단위 집계(뷰어 #30). 노트북 헬퍼 재시도 실패 → 끔 |
| 12-04 | GitHub 호스팅 보조 러너(#48~#53). GFS 눈 갭필(#54). AIGFS 겨울 산출물(#55) |
| 12-05 | 게시 순서 게이트(#60), 원격 I/O 백그라운드화(#61), 적응형 front pool(#62/#63) |
| 12-06 | wnd 기상청 스타일(#64~#70, #72). 화살표 수렴점 멈춤 긴급수정(#71). 뷰어 3.7 |
| 12-07~08 | R2 상태 행 누적으로 예산 차단 긴급수정(#73). 좀비 queued 런으로 스케줄러 정지 긴급수정(#74) |
| 12-13 | Meteogram 1단계: ECMWF·AIFS·GFS·CMC 한반도 격자 시계열 수집기, 지점 묶음, DEM, `meteogram.yml` |
| 12-13 | Meteogram 2단계: ICON·UKMO·AIGFS 수집기, ECMWF 0.25°→0.1° 교체, KIM 탐색 명령 `probe-kma-kim` |
| 12-17 | Meteogram KIM 수집기: APIHUB `kimgr` `sub=etc` NetCDF(1/12°), 탐색은 Actions에서 |
| 12-18 | Meteogram ECMWF 00/12Z를 APIHUB e010 아시아 0.1°로 전환, 모든 모델을 원래 최소 시간 간격으로 수집, KIM은 APIHUB 영역 자르기 API로 1시간 |
| 12-14 | 자원 절감: R2 manifest 조각은 index의 `uploaded` 기준 하루 1회만 재업로드(Class A 약 -13%). Actions 캐시는 런마다 이전 checkpoint·input 캐시를 지우고, checkpoint는 모델별 최신 3사이클만 보관(약 2 GB → 축소) |
| 12-14 | 신규 산출물 `anltpw`(가강수량·MSLP·500 hPa 바람), `anlsfc`(지상 T-Td·Td·10 m 바람), KIM 스타일. 2026121418 사이클부터 전 모델, 리드의 마지막에 게시. PW는 GFS·IFS·ICON 원본, AIFS·CMC·UKMO·AIGFS는 q 8층 적분(IFS tcwv 대비 MAE 약 0.7 mm). AIGFS 이슬점은 RH 추정(NOMADS에 2 m DPT 없음, 하한 5%) |
| 12-18 | Meteogram 2 m 최고·최저기온(ECMWF·GFS·CMC·ICON·UKMO·KIM, 8장), 뷰어 기온 그래프에 구간 막대 |
| 12-19 | 주간예보가이던스(Meteogram 개편, CDS #59): 요소 체크박스, OBS 관측선, 확대 방식, 보정 체크박스. 수집기에 925·850·700 hPa 기온·바람, 500 hPa 고도(ECMWF·GFS·AIFS·AIGFS) |
| 12-13 | Meteogram 3단계: 뷰어 `meteogram.html`(CDS #40), SVG 그래프, 지점 묶음·위경도 Range 읽기, `?sample=1` 샘플 모드 |
| 12-18 | 일기도 ECMWF 00/12Z 입력을 APIHUB로 전환하는 코드(`apihub_ecmwf.py`, 변수 `PUBLIC_CHARTS_ECMWF_APIHUB`, 기본 꺼짐). 252~360h 기본장은 nhem 0.25°, 한반도 누적 진단은 asia 0.1° |
| 12-21 | ECMWF 00/12Z APIHUB 일기도 지연 수정: 수신기가 체인 전 단계 asia를 미리 올림(일기도 러너가 asia 약 40개를 직렬로 받던 것 제거), APIHUB 사이클은 6:45부터 1분 간격 탐지·연결 대기 10초, 수신기 연결 실패는 15초 뒤 재시도·10분 지속 시 런 교대, 일기도는 5분간 진척 없는 수신기를 기다리지 않음 |
| 12-21 | 주간예보가이던스 v2: KIM·UKUM·CMC·ICON 등압면 수집(검증 상층도 같은 다운로드에서 잘라 검증 쪽 중복 수신 제거), ASOS를 `kma_sfctm3` 기간 조회 1회/일로, 관측 아침최저·낮최고(`sts_ta`), 뷰어(CDS)에 습구온도·누적강수·6H/누적적설·모델 종합 극값·OBS만 표출 |
| 12-21 | 일기도 → 가이던스 → 검증 GRIB 공유(`grib_stage.py`): 일기도 러너가 푼 GRIB 메시지의 한반도 영역을 R2 `stage/grib/`에 올리고 가이던스·검증이 먼저 읽음(GFS 리드당 35→8 MB) |
| 12-21 | APIHUB 전송 정체 차단(60초 뒤 2 MB/s 미만이면 끊고 재요청, 읽기 시간초과 30초). nhem 수신기 적용은 효과가 작아 보류 |
| 12-21 | 원자료 탐지 단축: 이번 런에서 리드가 이미 보인 사이클은 빠진 리드를 20초마다 다시 확인(이전 60초), 확인 스레드 2→4개. APIHUB(ECMWF 00/12Z)는 1분 그대로. 12-15~21 로그에서 GFS·AIGFS·ICON·CMC의 탐지 대기 중앙값이 34~67초였다 |
| 12-21 | ICON·UKMO도 일기도 → 가이던스 공유: ICON은 일기도가 0.125°로 재격자한 필드(같은 격자·같은 4점 가중이라 가이던스 자체 재격자와 같은 값), UKMO는 일기도가 읽은 NetCDF 영역 배열을 `stage/grib/`에 함께 올림. 가이던스의 UKMO 지상 리더는 stage를 쓰는 동안 stage 상자(31~41N, 122~134.5E)로 자른다 |
| 12-21 | 한반도 일기도 행정경계에 구 광주광역시(광산·남·서·동·북구) 바깥 경계를 다른 시도 경계와 같은 검은 선으로 추가(`public_charts/maps/gwangju_former_boundary.geojson`, 통계청 SGIS 행정동 경계를 vuski/admdongkor ver20251231에서 합침, CC BY 4.0). 기상청 그림이 전남광주 통합 뒤에도 이 경계를 그리기 때문 |
| 12-21 | 모델 표출 시간표 실측화: 생산이 최근 2일 각 스트림의 첫·마지막 리드 시각을 R2 `status/schedule.json`에 기록(자체 생산은 gph500 asia 게시 시각, 기상청은 공개 시각 기록), 뷰어는 표본이 있는 행을 중앙값 시간대로 교체(CDS PR) |
| 12-21 | 산출물별 먼저 그리기: 준비 단계가 지상 재료를 20초 넘게 기다리면 상층 일기도를 먼저 그리고, 지상·적설은 10초 뒤 같은 리드로 다시 그림(두 번째 준비는 다 기다림) |
| 12-18 | 수치모델 검증 1단계: `public_charts/verify/`(ASOS·존데 관측 파서, 상층 상자 추출, 점수 합계, 요약), `verify.yml`, Meteogram 지점표를 ASOS 전체로 확장(`panel:false`). 뷰어 `verify.html`(범프 차트·누적 점수표·리드 곡선, `?sample=1`) |
| 12-21 | ECMWF 00/12Z 252~360h 한반도 일기도를 모두 asia 0.1° 원자료로 그림(사용자). 이전에는 누적 강수·적설과 겨울 3패널의 기온·강설만 asia였고 나머지는 nhem 0.25°(또는 그 보간)였다 |

## 7. 앞으로 할 일
기준: 실제 런, 비밀값, 브라우저 확인이 필요하면 **로컬**, 코드와 테스트로 끝나면 **클라우드**. 항목이 끝나면 그 PR에서 이 목록을 고친다.

### 로컬 Code 세션
0. **멈춤 알림 설치**: PR 머지 뒤 `cloudflare/README.md`의 Stall alert 순서대로 Worker `watch.js`, KV `WATCH_KV`, 시크릿 `DISCORD_WEBHOOK_URL`, Cron `*/10 * * * *`를 넣는다(사용자). 첫 틱에 "연결됐어요"가 오는지 본다.
1. **Worker `20261219-obs-queue-v7` 배포**(verify obs + Meteogram 큐 대기 합본): verify.yml에 `obs` 명령이 있는 main이 머지된 **뒤에** 붙여 넣는다(그 전에는 dispatch가 422로 실패). 배포 후 `GET /` 버전과 매시 14분대 `Verify obs` 런이 생기는지 본다.
1. **Worker 배포 확인 (#74)**: Worker 주소의 `GET /` 응답에 `20261208-stale-queued-v3`가 나오는지 확인한다.
2. **주간 검토 (12-08 주)**: 지난 며칠 런 로그로 듀얼 러너 필요성, 렌더 시간, 지연(원시자료 → 게시 목표 약 3분)을 사용자와 함께 검토한다. 메인 러너 포화(4 vCPU, GFS·AIGFS·CMC 동시 도착)가 주 병목이다.
3. **듀얼 러너 적용·검증**: 클라우드 PR이 오면 변수로 켜고 실제 런에서 처리량, 지연, API 사용량을 확인한다. 변수 변경은 사용자 승인이 필요하다.
4. **웹페이지 (뷰어 SSalKim/CDS, 별도 세션)**: 사용자의 커밋되지 않은 작업 파일은 건드리지 않는다.
   - 모바일 돋보기 수정.
   - 슬라이더를 드래그해 넘길 때 화면이 새로고침처럼 깜빡이는 문제.
   - 둘 다 브라우저 창(모바일 크기)에서 재현한 뒤 고친다.
5. **12월 중순 도메인 정리** (사용자가 진행): cds4 커스텀 도메인 제거, R2 CORS와 Worker `ALLOWED_ORIGINS`에서 github.io 제거, `LEGACY_PUBLIC_BASES`에서 cds4 제거.
6. **Meteogram 첫 실행** (변수·Worker 변경은 승인 필요):
   - `stations`를 dry_run으로 돌려 78개 지점 좌표·고도와 `missing` 목록을 확인한 뒤 실제로 올린다.
   - `dem`을 한 번 올린다(GLO-30, 약 1.1 GB). 한 번에 PUT하면 연결이 끊겨(12-18 첫 실행 실패) 96 MB 초과 객체는 64 MB 조각의 멀티파트 업로드로 올린다(`R2Client.put_multipart`).
   - `collect`를 dry_run으로 돌려 CMC 육지 마스크 파일 이름(`land_source`가 `gfs LAND nearest`면 대체됨)을 확인한 뒤 실제로 돌린다.
   - 2단계 모델(`icon,ukmo,aigfs`)도 dry_run으로 한 번 돌린다. ICON은 클라우드에서 DWD에 접속할 수 없어 실제 자료로 확인하지 못했다. `land_source`가 `icon FR_LAND`인지, 런 시간이 20분 예산 안인지 본다.
   - ECMWF 00/12Z는 APIHUB에서 리드당 약 60초가 걸려(1시간 간격 144리드) 한 사이클을 채우는 데 여러 런이 든다. 첫 실제 런에서 사이클당 런 수와 다른 모델 지연을 확인한다. collect에 ecmwf나 kim이 있으면 `KMA_APIHUB_AUTH_KEY`가 필요하다.
   - Worker `20261218-meteogram-v5`를 배포하고 Cron Trigger `4,14,24,34,44,54 * * * *`를 추가한다(meteogram collect, 미완료 런이 있으면 건너뜀). R2 CORS는 `AllowedHeaders: ["*"]`라 Range가 이미 허용된다(12-18 확인).
   - Worker `20261219-obs-queue-v7`(위 1번과 같은 배포)부터 Meteogram 큐 대기가 들어간다(Cron은 그대로). collect 런이 돌고 있고 대기 런이 없으면 하나를 더 dispatch해 뒤에 세운다. 배포 뒤 Actions에 실행 1개 + 대기 1개가 유지되는지, 런마다 `passes`·`added_leads`와 R2 쓰기 수(index를 게시마다 저장해 늘어남)를 본다.
   - 최고·최저기온(12-18): 첫 collect에서 `meteogram_extremes_skipped` 이벤트가 있는지 본다. CMC·ICON은 클라우드에서 원자료에 접속할 수 없어 구간(GRIB startStep)을 확인하지 못했고, KIM 영역 API의 `tmax`/`tmin`도 미확인이다.
   - 등압면 요소(12-19): 첫 collect에서 `meteogram_upper_skipped` 이벤트와 런 시간 증가를 본다. ECMWF 00/12 APIHUB gb1에 925 hPa가 실제로 있는지도 여기서 확인된다. CMC·ICON을 켜려면 변수 `METEOGRAM_UPPER_MODELS`를 바꿔야 한다(승인 필요).
   - 실제 자료가 올라가면 뷰어 `meteogram.html`에서 지점과 위경도(예: `?lat=37.6&lon=128.6`)를 열어 확인한다. Range 요청이 CORS로 막히면 위경도 지점만 실패하고 지점 목록은 보인다.

7. **anltpw·anlsfc 첫 실행 확인 (2026121418 사이클)**: 모델별 4장(asia·hkor)이 리드 마지막에 올라오는지, 뷰어에 메뉴가 보이는지 확인한다. UKMO는 이 두 산출물에 리드당 입력 약 +190 MB, 약 +80 초가 더 들므로 UKMO 리드 지연을 함께 본다.

8. **검증 운영 확인**: 응답 점검과 시험 실행은 12-18에 클라우드에서 끝났다(9장). 하루 4번 예약 실행이 돈다.
   - 첫 며칠 동안 런 로그의 `verify_summary`(upper_leads, scored, errors)와 런 시간(25분 예산)을 본다. ICON은 상층 필드당 약 45초, CMC 미러는 GitHub 러너에서 ConnectTimeout이 난 적이 있다.
   - 결과가 쌓이면 뷰어 `verify.html`에서 확인하고, 고도차 제외 기준(`VERIFY_MAX_DZ_M`, 기본 300 m)을 조정할지 본다.

11. **GRIB 공유 확인 (12-21)**: 일기도 로그의 `grib_stage_put`/`grib_stage_failed`, 가이던스 로그의 `meteogram_grib_stage`(hits/misses)·`meteogram_stage_wait_expired`·GFS 리드 지연을 본다. 끄려면 변수 `GRIB_STAGE=off`(승인 필요). R2 수명 주기 규칙(`stage/grib/` 2일)을 두면 정리가 확실해진다(선택, 승인 필요).
10. **주간예보가이던스 v2 확인 (12-21)**: 첫 collect에서 KIM·UKMO·CMC·ICON의 `meteogram_upper_skipped`·`meteogram_verify_upper_skipped`·`meteogram_upper`(검증 팩) 이벤트와 런 시간 증가를 본다(UKMO는 등압면 리드당 약 +17초, KIM은 리드당 API 8회). 변수 `METEOGRAM_UPPER_MODELS`가 설정돼 있으면 비우거나 네 모델을 넣어야 켜진다(승인 필요). 검증 런은 `asos_period`(sfctm3) 요청이 성공하는지, 실패 시 sfctm2 매시로 대체되는지, `verify/obs/tastat/`가 생기는지 본다.
9. **ECMWF 수신기 배포·확인 (12-19)**: Worker `20261219-ecmwf-ingest-v8`(앞의 `obs-queue-v7` 내용 포함, 1번과 합쳐 한 번만 붙여 넣는다)를 배포한다. 배포 전에는 수신기가 자동으로 돌지 않고 직접 읽기로 동작한다. 첫 사이클에서 `ecmwf_ingest_lead`(download_seconds, 게시 시각 대비 분)와 Meteogram의 `meteogram_waiting`(not staged)을 보고, 일기도 로그에 `ecmwf_stage_hit`가 나오는지 확인한다. 끄려면 변수 `ECMWF_STAGE=off`(승인 필요).

10. **ECMWF 한반도 asia 0.1° 첫 사이클 확인 (12-21)**: 머지 뒤 첫 00/12Z 252~360h에서 한반도 일기도가 0.1°로 나오는지, 런 로그 `product_finished`의 hkor 그리기 시간과 `ecmwf_stage_hit`(asia), 강설 빗금·강수 경계가 맞는지 본다.

### 클라우드 프로젝트
1. **듀얼 러너 구현**: 변수로 켜고 끄며, 기본값은 꺼짐.
   - 메인은 조정만 맡는다(소스 감시, 리드 배정, 게시). 렌더링은 호스팅 보조 러너 2개가 하고, ICON도 포함한다.
   - 보조 러너가 Actions artifact 대신 R2로 바로 올린다.
   - **GitHub API는 시간당 5,000회 미만이 필수**다. 현재 보조 1개로 약 2,400~3,000회/h이고, 번들은 리드당 약 5.6개(4장마다 flush)다. 그대로 2개로 늘리면 초과하므로 flush·폴링 축소나 R2 직접 업로드로 줄인다.
2. **렌더링 스타일 + 성능 (한 스레드에서, 둘 다 `plotter.py`)**: PR에 수정 전후 샘플 이미지를 붙인다. 스타일 변경은 cutover 사이클을 둔다.
   - 200/300 hPa에서 W 표기는 진한 빨강, L은 빨강.
   - 한반도(hkor)만 유선 간격을 조금 더 촘촘히.
   - 기본 등온선·등고선을 조금 더 얇게.
   - 등온선·등고선 라벨 간격을 층후 라벨 수준으로 좁히기.
   - 성능: wnd가 #65/#69 이후 약 3배 느리다(GFS Asia 2.3→7.3 s, ICON 4~5→14 s). `STREAM_REGRID_FACTOR`/`STREAM_STEP_SCALE`과 화살표 배치부터 프로파일링한다. 한반도 유선을 촘촘히 하면 더 느려지므로 함께 맞춘다.
3. **겨울 산출물 후속** (각각 승인 필요, 낮은 우선순위): GFS 눈을 KMA 규칙으로 산출, 0.25 mm/3h 표시 하한, 6시간 리드 검증.
4. **Meteogram 후속**: 2단계 모델과 KIM은 끝났다(8장).
   - 뷰어(CDS #40 후속): index 사이클 항목의 `grid_note`·`variant`로 출처(ECMWF 00/12Z APIHUB 0.1°, 06/18Z open data 0.1°)를 표시하고, `estimated`(AIGFS `td2m`)는 점선과 "추정"으로 그린다.
5. **Meteogram 뷰어 후속 (CDS, 낮은 우선순위)**: 지도 클릭으로 위경도 선택, 관측값 겹치기(보류 중), 다중모델 평균·범위.
6. **검증 후속**: 전운량, 지점별 BIAS 지도(월별 지점 합계), Meteogram에 관측값 겹치기(`verify/obs/asos` 재사용)와 지점별 최근 BIAS 표시.

## 8. Meteogram 결정 사항 (12-13)
- 영역 33.0~38.7N, 124.5~132.0E. 모델마다 공개 자료 중 가장 촘촘한 원래 격자를 그대로 자른다. GFS는 sflux 가우시안(약 0.117°)이고, 해면기압만 pgrb2 0.25°를 이중선형 보간한다.
- 범위 360h(짧은 모델은 자기 최대 리드까지), 모델이 내는 사이클 전부, 관측값은 보류. 강수는 직전 리드부터의 구간값이다.
- 격자 선택(기상청 지점 기준): 둘러싼 4개 격자 중 육지만 후보로 두고, 최소 고도차에서 50 m(`METEOGRAM_TIE_M`) 안이면 같다고 보아 가장 가까운 격자를 고른다. 모두 바다면 가장 가까운 격자. 기본 표출에 고도 보정은 하지 않는다.
- 기본 지점은 모델·사이클별 지점 묶음 JSON 1개(R2 쓰기 절약). 사용자 위경도는 브라우저가 격자 파일을 Range로 읽고, 고도는 DEM(Copernicus GLO-30, 1″ 표본 그대로, 약 30 m, 파일 약 1.1 GB, 12-18 사용자)에서 읽는다.
- KMA APIHUB ECMWF 사용은 사이트가 내부 운영(비공개) 목적이라 괜찮다고 사용자가 판단했다(12-13).
- 2단계(12-13): ICON은 공개 위경도 격자가 없어 차트와 같은 방식(4점 역거리)으로 0.125°에 재격자화하되 한반도 주변만 한다. UKMO는 ASDI NetCDF 원격자(이슬점·10 m 바람 직접 제공). AIGFS 이슬점은 차트 파이프라인의 1000/925/850 hPa 습도 추정이며 index·헤더에 `estimated: ["td2m"]`로 표시한다. AIGFS 지형·육지는 같은 사이클 GFS 0.25°. UKMO는 육지 마스크가 없어 GFS LAND 최근접으로 대체하고, ICON은 FR_LAND를 먼저 시도한다.
- ECMWF 소스(12-18): 00/12Z는 APIHUB `e010_v025_hfp_asia_h{HHH}.{tmfc}00.gb1`(0.1°, 95~155E·20~55N, GRIB1, 리드당 약 68 MB·약 60초, Range 없음)에서 받는다(`ecmwf_kma.py`, variant `kma0p1`, 교체 없음). 강수 `tp`는 0시부터의 누적(m)이라 직전 리드와 차분한다. 이 파일에는 lsm·지형이 없어 같은 사이클(없으면 6시간씩 이전 사이클)의 open data 0.1° sfc에서 읽는다. 06/18Z는 APIHUB에 없어 open data 0.1°를 기다린다(아래).
- 시간 간격(12-18, 사용자): 모델마다 원래 내는 가장 촘촘한 간격으로 모은다. ECMWF 00/12 1h→90, 3h→144, 6h→360 / 06/18 3h→144. GFS 1h→120, 3h→360. ICON 1h→78, 3h→180(06/18은 120). UKMO 1h→54, 3h→144, 6h→168(06/18은 69). CMC 3h→240. AIFS·AIGFS 6h→360. KIM 1h→135, 3h→288(06/18은 1h→87).
- KIM 1시간(12-18): 사용자가 활용신청한 APIHUB 영역 자르기 API `apihub-pub.kma.go.kr/api/typ06/url/nwp_nc_vars_down.php`(group=KIMG, data=U, vars 1개, hf 1개, lon1/lat1/lon2/lat2, dataType=NC)로 수집한다(`kim_api.py`). 서버가 전구 1시간 파일에서 박스만 잘라 준다(91×68, 약 33 kB, 0.5~2초, 다섯 번에 한 번꼴로 약 50초 뒤 504 → 재시도). `apihub.kma.go.kr`은 403이다. 리드 00/12는 1h→135, 3h→288, 06/18은 1h→87. 리드당 t2m·td2m·u10m·v10m·psl·prec_acc 6회 호출, 강수는 `prec_acc` 차분, 정적은 topo·slmsk. 지점 시계열 API(`nwp_nc_tser_down.php`)는 최근접 격자라 우리 격자 선택 규칙을 쓸 수 없어 쓰지 않는다. 기존 `sub=etc` 파일 경로(`kim.py`, 3시간)는 예비로 남긴다. `upper7`은 30~1 hPa 성층권 7개 층이다.
- ECMWF 06/18Z(12-18, 사용자): 0.25°를 먼저 올렸다가 교체하지 않고, open data 0.1° sfc가 나올 때까지(사이클 후 약 7.5시간) 기다렸다가 0.1°로만 모은다(variant `0p1`). 12-13의 0.25°→0.1° 교체 방식(index 항목의 `upgrade`)은 수집기에 남아 있지만 쓰는 모델이 없다(`upgrade_variant`가 None).
- KIM(12-17): APIHUB `nwp_file_down.php?nwp=kimgr&sub=etc&tmfc=&ef=`(사용자가 찾은 주소)가 리드마다 단일면 NetCDF 1개(`g576_v091_easia_etc.2byte.ft{HHH}.{tmfc}.nc`, 약 30 MB, 1/12° 위경도, int16+scale/offset)를 준다. `sub=prs`는 등압면만(약 124 MB), `unis`는 없다. 00/12는 3시간 간격 288h, 06/18은 87h. 12Z는 약 7시간 뒤 모두 공개. 쓰는 변수: t2m, td2m, u10m, v10m, psl, topo, slmsk(1=육지), 강수는 `precl+precc`(`time_bnds` 3시간 구간, 0.01 mm)이고 구간이 다르면 `prec_acc`(누적, 0.1 mm) 차분. Actions의 `KMA_APIHUB_AUTH_KEY`로 받아진다(30일 이내만).
- **APIHUB ECMWF (12-18 재확인, 사용자 결정)**: 실제 파일은 `apihub-pub.../typ06/url/nwp_file_down.php?file=/ARCV/GRIB/MODL/ECMW/T127/{YYYYMM}/{DDHH}/{stem}_h{lead:03}.{cycle}00.gb1`에 있다(12-13의 목록 API는 옛 경로). stem은 `e010_v025_hfp_asia`(0.1°, 20~55N·95~155E), `e025_v025_hfp_nhem`(0.25°, 0~90N), ext(`..._hfp_ext_...gb2`: ptype·MUCAPE·K지수·운저·낙뢰). 00/12Z만 있고 리드는 0~90h 1시간, ~144h 3시간, ~360h 6시간. 값은 오픈 데이터 같은 해상도와 압축 오차 수준으로 같다(12Z +66h·+360h 확인). 기압면 25개, 비습·지형고도 없음(RH에서 계산, 지형은 오픈 데이터). 사용자가 APIHUB가 먼저 공개된다고 보고 **00/12Z ECMWF 입력을 APIHUB로 바꾸기로 했다. 범위는 그대로**(0~240h는 기상청 이미지, 252~360h 직접), **06/18Z는 오픈 데이터 유지**. asia는 nhem 0.25(영역 충분), hkor는 asia 0.1. Range가 없어 파일을 통째로 받는다(리드당 nhem 약 165 MB + ext). 00Z 관측(12-18, `watch-kma-ecmwf`): h0 14:47, h240 15:57, h252 16:00, h360 16:36 KST(252 이후 약 2분 간격). 오픈 데이터 0.25°(16:34 KST 일괄)보다 h252가 약 35분 빠르다. 혼자 받으면 5~16 MB/s지만 3개 동시면 각각 0.1~0.5 MB/s로 떨어지고 끊김(ChunkedEncodingError, 504)이 났으므로 **한 번에 하나씩 받고 재시도**한다. URL에 authKey가 있으므로 소스 기록(metadata `sources`)에 URL을 남기지 않는다.
- **일기도 APIHUB 구현(12-18, `public_charts/apihub_ecmwf.py`)**: 변수 `PUBLIC_CHARTS_ECMWF_APIHUB=on`이고 키가 있을 때만 ECMWF 00/12Z를 APIHUB에서 읽는다(06/18Z·AIFS는 그대로). 그린 리드(252~360h)의 asia 지도는 nhem 0.25°(0~85N으로 잘림)로 그린다. 한반도 지도는 12-21(사용자: "한반도는 무조건 asia 0.1")부터 모든 산출물(gph·wnd·ept·anlsfc·anltpw·겨울 3패널·acrain)을 asia 0.1°(28~46N·114~139E로 받아 29~45N·115~138E로 자름)에서만 그린다: `sources.collect(..., grid="asia")`(캐시 `fields-asia.npz`), `producer.korea_fields`, 겨울 진단의 MSLP·12시간 강수·925/850 hPa도 asia(캐시 이름 `-asia0p1`). 이전에는 asia를 누적 진단에만 썼고 12시간 강수·MSLP 등은 nhem 보간이라 강설 빗금과 강수 경계가 10~25 km 어긋났다. 수신기 stage `asia-*`는 원래 전체 디코드(리드당 약 3 MB)라 R2 크기는 그대로이고, 한반도 그림은 합성 자료로 9장 약 4.6→5.4초. 누적 강수는 APIHUB `tp`가 0시부터의 누적이라 체인 없이 바로 읽는다. 다운로드는 러너 전체에서 한 번에 하나(파일 잠금), 실패 시 4번 재시도(5~20초), 받은 파일은 필요한 필드만 npz로 남기고 지운다. 비습은 RH와 IFS 혼합상 포화식으로 계산한다(오픈 데이터 q 대비 850 hPa 한반도 RH 차 중앙값 약 1.5%, 등압면 보간 차이). 지형·lsm은 오픈 데이터 0시 필드(같은 사이클이 없으면 6시간씩 이전 사이클). 하드 오류나 사이클 후 9시간이 지나도 파일이 없으면 그 사이클은 `fallback-{cycle}` 표시 후 오픈 데이터로 다시 받는다. 두 소스가 섞이지 않게 필드 캐시는 `source_tag`, 체크포인트는 `ecmwf-kma` 폴더를 따로 쓴다. 소스 감시는 APIHUB nhem 파일 첫 64바이트를 먼저 본다. 첫 실제 사이클(2026121812)에서 겨울 두께도의 1000 hPa 고도가 파일에서 읽히지 않아(LEVELS에 1000 없음) asia 파일에서 `fallback`이 났고 그 사이클은 오픈 데이터로 끝났다. 1000 hPa를 추가해 2026121900부터 적용된다.
- 지점 목록(12-18, 사용자): 좌표·고도·이름은 APIHUB `stn_total.php?inf=SFC`(apihub-pub)에서 받고, 여기에 없는 사이드패널 지점(공항 등)은 뺀다. 응답의 '#' 머리줄은 로그에 남겨 열 이름을 확인할 수 있다. 지점 묶음은 index 항목의 `stations_rev`(지점 목록 해시)로 구분하며, 목록이 바뀌면 다음 collect가 완료된 사이클까지 격자에서 묶음만 다시 만든다(`meteogram_repacked`).
- 순서(12-19 핫픽스): 모델별 최신 사이클을 한 묶음(tier)으로 두고, 그 묶음이 다 찰 때까지(시간 조각 단위로 돌려가며) 먼저 채운 뒤에야 이전 사이클로 넘어간다. 이전에는 한 조각(240초)만 채우고 오래된 사이클들을 다 돌아서 ECMWF·UKMO 최신 사이클이 런당 8~12리드씩만 늘었다.
- 시간 조각(12-18): collect는 모델·사이클 하나를 최대 240초(`SLICE_SECONDS`)만 채우고 다음으로 넘어가며, 덜 찬 사이클은 한 바퀴 뒤에 다시 이어 받는다. 첫 실제 런에서 ECMWF APIHUB(리드당 약 60초)가 20분 예산을 다 써서 ICON·UKMO·AIGFS·KIM이 멈췄기 때문이다.
- 지연 단축(12-19, 사용자): 측정해 보니 00Z 기준 GFS·CMC·ICON·AIGFS는 원자료 뒤 중앙값 5~7분(최대 14~20분)이었고, 원인은 10분 Cron, 런이 끝날 때만 index 저장, UKMO 구간 읽기였다. 그래서 (1) 사이클을 게시할 때마다 index를 저장하고, 예외가 나도 저장한다. 바뀐 옛 객체는 index 저장 뒤에 지운다. (2) collect 런은 20분 예산 동안 머물며, 새 리드가 없으면 60초(`--poll-seconds`) 뒤 다시 본다. 격자는 런 안에서 메모리에 둔다. (3) Worker가 일기도처럼 실행 중인 런 뒤에 대기 런 하나를 세운다(실행 1 + 대기 1). (4) UKMO는 Meteogram에서만 파일을 통째로 받는다(`NativeReader(whole_file=True)`, 약 7~8 MB, 필드당 약 1초, 구간 읽기는 약 3초에 h5py 전역 잠금으로 직렬화됨). 박스만 Range로 읽는 방식은 요청 수가 그대로라 빨라지지 않았다.
- 보관 기본 14일(`METEOGRAM_KEEP_DAYS`). index.json이 유일한 상태이고, 격자·묶음은 rev가 붙은 immutable 객체다.
- 뷰어(12-13, CDS #40): `meteogram.html` + `meteogram-core.js`(형식 해석·격자 선택, `grid.py`와 같은 결과를 픽스처 테스트로 확인) + `meteogram.js`. 모델마다 선택한 사이클 이하의 최신 사이클을 쓴다(CMC 06/18 없음). 강수 기본은 6시간 합(구간이 다 차야 표시). 바람깃은 kt. 시각은 KST. 격자 형식이나 선택 규칙을 바꾸면 `meteogram-core.js`와 CDS `tests/fixtures`도 함께 바꾼다.
- 최고·최저기온(12-18, 사용자): Meteogram 기온 그래프에 2 m 최고·최저기온을 함께 그린다(돌풍은 쓰지 않음, AIFS·AIGFS는 자료가 없어 제외). 격자·묶음에 선택 요소 `tmax`·`tmin`과 헤더 `extreme_start`(리드별 구간 시작 시각)를 더했고, 구간은 원자료 그대로다: ECMWF 3시간(144h 뒤 6시간, `mx2t3`/`mx2t6`), GFS sflux 6시간 묶음(`TMAX`/`TMIN`, 18-19…18-24h), UKMO 1·3·6시간 파일, CMC `AirTemp-Max/Min`·ICON `TMAX_2M/TMIN_2M`은 GRIB 구간, KIM은 영역 API `tmax`/`tmin`(직전 리드부터로 가정, API로는 미확인). 없거나 이상하면 그 리드만 빠지고 나머지는 게시된다. 이전 6요소 격자 파일도 읽힌다. 뷰어는 겹치는 GFS 중간 구간을 빼고, 구간 끝 기온보다 낮은 최고(높은 최저)는 그 기온까지 넓혀 그린다.
- 기온 고도 보정(12-19, 사용자, 12-17·12-18 결정을 뒤집음): **주간예보가이던스(Meteogram)는 보정하지 않는다**(기능 삭제, 기상청 Meteogram도 보정 없는 값을 표출하고 모델 격자 고도는 카드로 참고). 검증 페이지(9장)는 WMO 표준 감률 0.0065 K/m 보정을 그대로 한다.
- 주간예보가이던스(12-19, 사용자, CDS #59): Meteogram 페이지 이름은 '주간예보가이던스'(메인 바로가기는 아직 넣지 않음), 화면 너비를 꽉 채운다. 요소는 체크박스로 고른다: 지상기온·지상습도·지상 이슬점·10 m 바람·해면기압·925 hPa 기온·바람·850 hPa 기온·바람·700 hPa 기온·500 hPa 고도·강수 6시간(기본은 일부만). 바람은 바람깃만. 모델 순서는 OBS(ASOS 관측, 검은 실선)·KIM_GDAPS·UKUM·ECMWF·AIFS·GFS·AIGFS·CMC·ICON 고정. 시간축(기간)은 3·5·7·10·15일 라디오 버튼으로 고르고(12-19 사용자, 휠 시간축 확대·끌기 삭제), 휠은 그래프 창 스크롤, Shift+휠은 그 그래프의 세로축, 두 번 클릭은 처음으로. (고도 보정 체크박스는 같은 날 삭제됨, 위 항목.)
- 주간예보가이던스 피드백(12-19, 사용자, CDS #60): ▲▼는 **아침 최저(KST 03:01~09:00 가장 낮은 기온)·낮 최고(09:01~18:00 가장 높은 기온)**로 바꿨다(하루 최고·최저 대신). 후보는 그 구간 안 시간별 기온과 구간에 통째로 들어가는 모델 극값 구간이고, 구간 끝까지 예보가 있는 날만 낸다. 모델을 하나만 켜면 삼각형 옆에 값을 적는다. 기준 사이클을 고르면 **정확히 그 사이클만** 쓰고 없는 모델은 「없음」(옛 사이클로 대신하지 않음). 날짜 표기 `2026.12.07. 00UTC`·`2026.12.27. 15KST`. 모델 카드 왼쪽에 전체 선택·해제. 직전 사이클 겹쳐 보기는 모델 하나만 켠 상태에서 앞선 4개를 오래될수록 연하게. 지점을 고르면 위도·경도·고도 칸을 채운다. 관측이 있으면 예보 시작 전 12시간을 함께 보이고, 페이지 스크롤바 없이 창에 고정하며 그래프 창만 스크롤한다(그래프 위 휠은 항상 확대·축소). 마우스를 올리면 나오는 값 표는 열 이름 아래에 단위 줄을 두고(기온 ℃·습도 %·이슬점 ℃·바람 m/s·기압 hPa·6H강수 mm·T925 등 ℃·U925/U850 knots·Z500 gpm), 열 순서는 지상, 6H강수, 등압면이며 모델마다 아침최저·낮최고 열도 있다. 예보 시작 전 12시간은 관측 시각에 맞춰 값이 나온다. 모델이 여러 개일 때 극값 삼각형은 「극값 표시」에서 고른 모델만(자동은 ECMWF, 「전체」는 값 없이 모두) 그린다. 6H적설은 수집하지 않아 열이 없다. 제목은 `Forecast Meteogram` 옆에 `거창(284), 35.66739N 127.90990E  228.45m`.
- 주간예보가이던스 v2(12-21, 사용자, CDS): 여러 모델이 켜지면 극값은 「모델 종합」이 기본이다(날마다 켜진 모델들의 아침최저·낮최고 평균에 ▲▼, 세로 막대 최저~최고, 값은 세 줄로 위부터 최고·평균·최저, 모두 11px, 평균만 진하고 굵게, 최고·최저는 같은 옅은 색, 낮최고 붉은 계열·아침최저 푸른 계열, 최저~최고는 옅은 띠, 글자 뒤 반투명 흰 바탕). 지상기온 세로축은 눈금 단위로 넓히지 않고 자료·글자 범위에 4%만 더한다. OBS도 `tastat`의 아침최저·낮최고를 ▲▼로 찍는다. 요소에 지상 습구온도(건습계 식, 해면기압을 격자·지점 고도로 환산), 「강수 6H·누적」·「적설 6H·누적」(막대 6시간, 꺾은선 누적·오른쪽 축). 모델 적설은 일기도와 같은 매뉴얼 SR 식을 3시간 창(6시간 간격이면 6시간 창)에 적용(`meteogram-core.js` `snowWindows`, `diagnostics.snow_ratio`와 같은 계수); **SR 방식이 바뀌면(기상청 답변 대기) 함께 바꾼다.** OBS만 켜면 마지막 관측에서 기간만큼 보인다. UKUM 색은 파랑(#2563eb, 검증 페이지도). 값 표의 아침최저 글자는 하늘빛 흰색, 낮최고는 붉은빛 흰색.
- 등압면 요소(12-19): 격자·묶음에 선택 요소 `t925`·`u925`·`v925`·`t850`·`u850`·`v850`·`t700`(°C, m/s)·`z500`(gpm)을 더했다. 파일에는 필수 6개 뒤에 **자료가 있는 선택 요소만** 저장하고 읽을 때는 이름으로 맞춘다(뷰어도 같음). 표면 격자와 다르면 이중선형으로 옮긴다(GFS pgrb2 0.25°→sflux). 모으는 모델은 `METEOGRAM_UPPER_MODELS`(12-21 사용자: 기본 8개 모델 전부): ECMWF 00/12는 어차피 받는 APIHUB gb1에서, 06/18은 open data 0.1° `-pl`, GFS·AIFS·AIGFS는 바이트 범위 요청. 요소·층마다 파일·호출이 따로인 모델은 `UPPER_STEP` 간격만: CMC·ICON 6시간(전구 파일 약 8개), UKMO 3시간(등압면 NetCDF 범위 읽기 4개, 검증 상자), KIM 3시간(영역 API `data=P`, `lvl_lst` 한 층씩 8회, 약 33 kB씩, 00/12 사이클당 약 26 MB). 뷰어는 빈 리드를 건너 이어 그린다(12시간 넘게 비면 끊음).
- 등압면 늦은 리드 채우기(12-21, 사용자 제보: GFS 925·850 hPa가 일부 리드에서 끊김): 지상 파일이 등압면 파일보다 먼저 온 리드는 등압면 없이 채워졌고(최근 GFS 사이클마다 3~9개, AIGFS 1개) 다시 받지 않았다. 이제 그런 리드는 다음 실행에서 등압면만 다시 받아 채우고(`repair_upper`, 한 번에 6리드), 사이클 18시간 안에는 다 채울 때까지 `complete`로 두지 않는다. 등압면 NotReady는 `meteogram_upper_waiting`, 채운 리드는 `meteogram_upper_repaired` 이벤트.
- 등압면 간격(12-21, 사용자): 주간예보가이던스는 모든 모델을 원자료가 내는 가장 촘촘한 간격으로 마지막 리드까지 받는다. 등압면도 지상과 같은 리드마다(`UPPER_STEP` 비움; ICON 78h까지 1시간, CMC 3시간, UKMO 54h까지 1시간, KIM 1시간). 늦게 올라오는 등압면은 다시 받되 리드당 15분 간격으로 3번까지(`upper_tries`, index에 기록).
- 일기도 → 가이던스 → 검증(12-21 사용자: 겹치거나 잘라 쓸 수 있는 자료는 이 방향으로 내려보낸다, `public_charts/grib_stage.py`): 모든 GRIB 메시지 해독은 `sources.decode_message`(URL·바이트 범위·키)를 거친다. 일기도 작업 프로세스(`parallel.prepare_lead`·`stage_lead`)는 해독한 값 중 가이던스·검증이 쓰는 키(지상, 1000/925/850/700/500/250 hPa)를 검증 상자+0.5°(31~41N, 122~134.5E)로 잘라 두었다가 리드가 끝나면 백그라운드 스레드로 R2 `stage/grib/{model}/{cycle}/f{hour}.npz`에 올린다(이미 있으면 합쳐 씀, 실패해도 일기도에는 영향 없음). 가이던스 수집기와 검증 배치는 `DECODE_BOX`로 모든 해독 값을 같은 상자로 자르고, 메시지를 받기 전에 stage를 찾는다(거울 서버와 무관하게 루트 아래 경로로 식별). 대상은 GFS(pgrb2·sflux)·AIGFS·AIFS·CMC(ICON·UKMO는 자기 방식이라 제외). 사이클 12시간 이내의 일기도 리드는 일기도가 따라오는 동안(직전 일기도 리드가 stage에 있을 때) 최대 6분 기다리고, 한 번 시간이 다 되면 그 사이클은 더 기다리지 않는다. stage는 사이클 36시간 뒤 가이던스 수집기가 지운다. 21일 00Z GFS +6h 실측: 가이던스 리드당 35.5 MB·6.1초 → 7.8 MB·1.7초(나머지는 TMAX/TMIN과 직전 리드 강수), 결과 동일, stage 약 240 kB/리드. 변수 `GRIB_STAGE=off`로 끈다.
- 한 번만 받기(12-21 사용자: 일기도·주간예보가이던스·검증이 같은 자료를 두 번 받지 않게): 00/12 사이클의 12시간 리드에서는 수집기가 같은 다운로드(같은 `HttpCache`, UKMO는 같은 리더, KIM은 검증 영역으로 부르고 rh700·u/v250만 추가)에서 검증 상층 상자도 잘라 `verify/upper/{model}/`에 쓴다(index 사이클 항목의 `upper`). 검증 배치(`METEOGRAM_UPPER`=8개 모델)는 수집기가 사이클 후 24시간(ICON 14, CMC 18시간) 안에 못 채운 사이클만 직접 받는다. 없거나 이상하면 `meteogram_upper_skipped` 이벤트만 남기고 지상 요소는 그대로 게시한다.
- 뷰어 화면(12-18, 사용자, CDS #55): 이슬점 대신 2 m 상대습도(모델 격자 기온·이슬점으로 계산, 보정 없음, AIGFS는 추정 점선), 선 그래프에 리드마다 점, 바람깃은 켜진 모델 모두 한 줄씩, 모델 켜고 끄기 버튼은 설정 상자 안 고정 카드(사이클·리드·선택 격자 표시)로 대체, 휠·두 손가락 확대와 끌어 옮기기. 지점 제목은 `100 대관령 37.6771N 128.7183E 772.43m`.

## 9. 검증 결정 사항 (12-17~18)
- 관측(12-21 사용자): ASOS는 `kma_sfctm3` 기간 조회(stn 빈칸 = 전 지점, UTC 하루 = KST 09시~다음 날 08시) 한 번으로 받고, 실패하거나 빈 답이면 예전처럼 `kma_sfctm2` 매시 호출로 대체한다. 머리줄 이름이 겹치므로(`RN RN RN RN SD SD SD`) 문서 순서로 열을 읽고 3시간 신적설 `sd3`(3·6…24 KST만, -9면 0)·적설 `sdt`도 저장한다. 관측 아침최저(03:01~09:00)·낮최고(09:01~18:00)는 `sts_ta.php`(disp=0 CSV, 끝난 날만, 발생 시각 포함)를 최근 날짜 한 번에 받아 `verify/obs/tastat/{KST날짜}.json.gz`에 둔다(끝나고 6시간 뒤 확정). 예전 설명: ASOS 매시(`kma_sfctm2`, stn=0, KST 요청) + 국내 레윈존데 원시자료(`upp_raw_down`, 고정 지점 상승 관측만, 층별 위경도로 표류 반영). 관측 파일은 `verify/obs/{asos|sonde}/{UTC날짜}.json.gz`에 영구 보관하고 Meteogram 관측 겹치기에도 쓴다.
- 지상 예보 = Meteogram 지점 묶음(같은 격자 선택 규칙, 묶음의 `grid.terrain_m`). 2 m 기온은 WMO 감률 0.0065 K/m로 보정(보정 전 `t2m_raw`도 저장), 고도차 300 m 초과 지점 제외. 이슬점·기압·바람·강수는 보정 없음.
- 상층: 00/12 UTC 사이클마다 31.5~40.5N, 122.5~134E 원래 격자 상자(850 T, 700 T·Td, 500 Z, 850·250 바람)를 `verify/upper/`에 잘라 두고(14일), 존데 위치에서 이중선형 내삽. ECMWF 00/12 UTC 상층은 Meteogram 수집기가 어차피 통째로 받는 API허브 e010 gb1(등압면 gh·t·r·u·v 25층 포함, 12-18 확인)에서 12시간 리드마다 같이 잘라 `verify/upper/ecmwf/`에 쓴다(Meteogram index 사이클 항목의 `upper`, 사이클과 함께 만료). 사이클 후 24시간이 지나도 없으면 검증 배치가 오픈데이터 0.1° `-pl`로 채운다. KIM 상층은 API허브 영역 자르기 API `data=P`(사용자 12-18)이고, 변수는 기상청 KIM 표준화 변수목록대로 `hgt`(m)·`T`(K)·`u`·`v`·`rh`(%), 24층 1000~50 hPa(`probe-kma-kim-upper`로 응답 형식 확인).
- 00/12 UTC만, 지상 6시간·상층 12시간 간격, 모델마다 자기 최대 리드까지, 단 240 h에서 자른다(12-18 사용자; ICON 180, UKMO 168). 채점은 초기일 뒤 12일까지 다시 한다(`SCORE_DAYS`). 강수는 6 h·24 h 누적, ETS·POD·FAR·FBI(0.1/1/5/10 mm).
- 저장은 합계(n, Σe, Σe², Σ|e|, 분할표)만: `verify/daily/{초기일}.json.gz`(영구), `verify/summary.json`(120일 일별 Day 1~7 합계 + 최근 30일 리드별 합계). 페이지는 summary 하나만 읽는다.
- 순위·기간 누적(12-18 사용자, Day 1~5→1~7): 변수마다 모든 모델이 Day 1~7(6~168 h)을 다 검증한 사이클만 합쳐 매긴다(모든 모델이 +168 h까지 낸다. 한 모델이라도 빠지면 그날은 순위 없음, 최신 순위일은 7~8일 늦음). 리드타임별 점수는 모델마다 최대 리드까지(240 h 상한).
- **공통 표본(12-22, 사용자)**: 모델 비교(순위·기간 누적·리드별 곡선)는 그 리드까지 예보하는 모든 모델에 값이 있는 사례(사이클·리드·지점·변수)만 합친다. 이전에는 CMC에만 12-17 12Z 사이클이 더 있었고, 고도차 300 m로 빼는 지점이 모델마다 달라(AIGFS는 강릉 등 4곳) 표본이 어긋났다. `verify/daily`에는 전체 합(`sums`)과 공통 표본 합(`paired_sums`·`paired_contingency`)을 함께 두고, `summary.json`은 공통 표본만 쓴다. 한 모델이라도 빠진 사이클은 비교에서 통째로 빠진다. 모델별 최대 리드는 `scores.MODEL_MAX_LEAD`(새 모델을 넣으면 여기에도 넣는다).
- 검증 점검(12-22): 시각·단위·강수 구간은 맞다. 해상도는 8개 모델 모두 공개된 최대 격자다(ECMWF 0.1°, GFS 지상 가우시안 약 13 km·상층 0.25°, KIM 1/12°, UKMO 0.14×0.09°, CMC 0.15°, AIFS·AIGFS 0.25°). ICON은 원본 13.2 km 삼각 격자를 0.125°로 옮긴 값을 쓰는데, 원본 격자점에서 바로 뽑은 값보다 기온 오차가 크지 않다(3개 사이클 666사례 MAE 1.30/1.51/1.72 대 1.33/1.57/1.76). CMC의 약 2 °C 저온 편차는 원본 GRIB과 저장값이 같고 예보 0시간부터 있어 모델 특성이다.
- 응답 형식(12-18 점검): ASOS `kma_sfctm2` 풍향은 도움말대로 36방위(단위 행은 16이지만 값이 0~36). RN은 4~10월 1시간, 11~3월은 03·06…24 KST의 3시간 값(그 사이 -9)이라 6시간 창 합계로 그대로 맞는다. 존데 `upp_raw_down`은 tar.gz(뒤에 줄바꿈 붙음, 하루 약 6 MB)이고 관측·발사마다 텍스트 파일 1개(1초 간격, 상승·하강 파일 따로, 바람 knot, Geo(gpm), 층별 위경도, 고정 지점 9곳). 상승 파일만 최고점까지 쓰고 00/12 UTC 발사만 검증한다. 원시자료가 없는 날은 `upp_temp`(표준등압면, UTC, 위치 없음 → 발사 지점) 예비. KIM `data=P`는 `lvl_lst`로 한 층씩 호출해야 한다(여러 층 동시 불가, 응답은 2차원).
- 실행 순서: 관측 → 상층(점수 계산용으로 6분 남김) → 점수 → 요약.
- **ECMWF 수신기(12-19, 사용자)**: 목표는 Meteogram도 일기도처럼 자료가 올라오자마자 띄우고, 같은 자료를 여러 번 받지 않는 것. APIHUB gb1은 기상청이 리드당 약 34초 간격으로 내므로(00Z 약 05:47Z부터 약 07:40Z까지) **직렬 한 개**로 충분하다. `public_charts/meteogram/ecmwf_ingest.py`가 리드순으로 받아 두 가지를 R2 `stage/ecmwf/{cycle}/`에 올린다: `mg-{lead}.npz`(Meteogram 디코드, 31~41N·122~134.5E 자른 float32, 검증 상층 포함)와 `asia-{lead}.npz`(일기도 한반도 진단용 디코드, 12-21부터 적설·강수 체인이 읽는 모든 단계: 144h까지 3시간, 이후 6시간). `done.json`은 완료 리드, 포기한 리드, 2분 간격 심장박동이다. 소비자(`ecmwf_stage.StageReader`)는 객체가 없고 심장박동이 6분 안이면 기다리고(NotReady), 아니면(없음·낡음·완료·포기) 직접 받는다. 그래서 수신기가 죽어도 이전 동작으로 돌아간다. 일기도 nhem 0.25°(252h 이후)는 일기도가 계속 받는다(후속). Worker는 meteogram 틱에 얹어 UTC 05:30~08:30, 17:30~20:30에만 dispatch하고 실행 1 + 대기 1을 유지한다(55분 상주). stage 키는 index.json과 무관해 잠금이 필요 없다. 보관 36시간.
- **APIHUB 일기도 지연 원인(12-21, 사용자: 오픈 데이터 16:45보다 늦음)**: 12-20 00Z 실측은 첫 일기도 17:01, 360h 17:06 KST였다. 원인은 셋이다. (1) 겨울 적설 체인이 252h마다 0h부터 3시간 간격 asia를 읽는데 stage에는 96h 이후 6시간 간격만 있어, 일기도 러너가 asia 3~141h 약 40개(약 2.6 GB)를 한 번에 하나씩 받았다(07:31~08:00Z, 연결 시간초과 포함). (2) 소스 감시가 7:20 전에는 10분 간격이고 APIHUB 탐지 연결 대기가 3초라, nhem은 16:00 전후에 나와 있었는데도 16:30에야 탐지했고 12-21 00Z에는 `ApihubProbeError`로 아예 못 봤다. (3) 수신기는 연결 시간초과를 할당량 백오프(60/120/300초)로 처리해 12-20 h0이 05:43~06:10Z 동안 멈췄고, 12-21 00Z 두 번째 런은 06:31~07:26Z 동안 h150 연결만 실패하며 심장박동은 계속 보내 일기도가 기다렸다(다음 런은 새 러너에서 곧바로 h150~h360을 받음). 수정: stage `CHART_LEADS`=체인 전 단계, 수신기는 일기도 디코드를 Meteogram보다 먼저 올림, 연결 실패는 15초 뒤 재시도, 리드가 나오기 시작한 뒤 10분 넘게 연결 실패면 런을 끝내 대기 런이 다른 러너에서 이어받음(실패 이벤트에 DNS 주소 기록), `done.json`에 `progress`(마지막 적재 시각)를 넣고 일기도만 5분간 진척이 없으면 직접 받는다(Meteogram은 계속 기다려 APIHUB를 일기도와 나눠 쓰지 않음), APIHUB 사이클은 6:45부터 1분 간격으로 탐지, 탐지 연결 대기 10초.
- **APIHUB 다운로드 정체·nhem 수신기 검토(12-21, 사용자)**: 12-21 00Z 일기도는 17:03~17:19 KST에 게시됐고, 원인은 nhem 전송 정체였다(h240 16:12~16:54 KST 42분, 두 번 모두 ChunkedEncodingError로 끊김, h300 15분; 다른 nhem은 9~49초). 읽기 시간초과는 바이트 사이 간격만 재므로 느린 전송을 끊지 못했다. 그래서 APIHUB 파일 전송(`apihub_ecmwf.check_rate`, 수신기 `ecmwf_kma`도 같음)은 60초가 지나도 평균 2 MB/s 미만이면 끊고 다시 요청하며(마지막 시도는 끊지 않음), 읽기 시간초과는 30초다. nhem을 수신기로 옮기는 것은 보류: 수신기도 일기도와 같은 시각(16:00~16:36 KST)에 같은 서버에서 받으므로 줄어드는 것은 리드당 10~25초(렌더와 겹침)뿐이고, R2에 리드당 수십 MB가 늘며 일기도가 수신기 하나에 더 기댄다. 정체 차단 후에도 nhem 게시~일기도 간격이 길면 다시 본다.
- **산출물별 먼저 그리기(12-21, 사용자)**: 상층 일기도는 그 리드의 기본장만 있으면 되므로, 준비 워커가 지상 재료(이전 단계·한반도 진단 체인)를 `SURFACE_WAIT_SECONDS`(20초)까지만 기다린 뒤 리드를 그리기로 넘기고(`produce_lead(with_surface=False)`), 지상 가져오기는 그 워커 안에서 백그라운드로 계속한다. 그리기는 상층만 그린 뒤 `surface_inputs_loading`으로 대기를 돌려주고, 대기열은 계획 갱신을 기다리지 않고 10초 뒤 같은 리드를 다시 준비한다. 두 번째 준비는 표시 파일(`surface-deferred`)을 보고 끝까지 기다리므로 그리기 워커는 여전히 로컬 재료로만 그린다. 지상 원천이 아직 안 나온 경우(NotReady)도 상층은 먼저 그리고 지상은 예전처럼 재시도한다. 공개 순서 규칙(그림별 리드 순서)은 그대로다. 12-21 00Z ECMWF 252h는 기본장이 16:11 KST에 있었는데 240h 구간 강수 입력 정체(42분)로 17:03에 게시됐다.
- 같은 자료 중복 수신 조사(12-19, `/mnt/project-files/audit/download-audit-12-19.md`): 일기도·Meteogram·검증은 캐시를 공유하지 않아 AIFS·GFS(PRMSL·상층)·AIGFS·CMC·ICON 지표와 상층을 각자 받는다(Meteogram 수신의 약 10~15%). 후속: 일기도 박스 조각을 R2 `stage/`에 올려 재사용, 검증 상층을 Meteogram 팩에서 읽기, UKMO 극값 파일 축소(승인 필요).
