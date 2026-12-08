# CDS 작업 지침 (Claude Code용)

이 파일은 세션마다 자동으로 읽힌다. 로컬 세션과 클라우드 프로젝트가 함께 쓰는 **유일한 기준**이므로 짧게 유지한다.
공개 저장소다. 비밀값, 개인 경로, 개인 정보는 절대 적지 않는다.

## 1. 프로젝트 구성
- **생산(이 폴더)**: SSalKim/CDS-Public-Charts. Actions `public_charts.yml`(메인 코디네이터)과 `public_charts_helper.yml`(GitHub 호스팅 보조 러너).
- **뷰어**: SSalKim/CDS. Pages는 `pages.yml`/`pages_deploy.py`로 배포되며, `?v=`는 배포 때 해시로 바뀐다.
- **도메인**: 뷰어는 `cds3.uzo1o1.party`, R2 이미지는 `cds.uzo1o1.party`(버킷 cds-public-charts). cds4와 github.io는 12월 중순까지 레거시로 유지한다.
- **스케줄러**: Cloudflare Worker(`cloudflare/worker.js`)가 1분마다 생산 런을 dispatch한다. **GitHub push로는 배포되지 않는다.** 사용자가 대시보드에 코드를 붙여 넣어 배포한다.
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
- **커밋하지 않는 것**: `.claude/`, `.wrangler/`, 사용자 WIP 파일. 커밋할 때는 파일을 지정해서 add한다.
- **테스트**: 테스트를 돌릴 venv에 `requirements-public-charts.txt`를 설치한 뒤 실행한다.
  - `PYTHONPATH=tests python -m unittest discover -s tests -p 'test_public_charts*.py'` (약 3분, 663개)
  - 워커 테스트: `node --test tests/test_worker.mjs`. node 22 이상이 필요하다.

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

## 7. 앞으로 할 일
1. **Worker 배포 확인 (#74)**: Worker 주소의 `GET /` 응답에 `20261208-stale-queued-v3`가 나오는지 확인한다.
2. **듀얼 헬퍼 + R2 직접 업로드 (최우선 개발)**
   - 메인은 조정만 맡는다(소스 감시, 리드 배정, 게시). 렌더링은 호스팅 보조 러너 2개가 하고, ICON도 포함한다.
   - 보조 러너가 Actions artifact 대신 R2로 바로 올린다.
   - **GitHub API는 시간당 5,000회 미만이 필수**다. 현재 보조 1개로 약 2,400~3,000회/h이고, 번들은 리드당 약 5.6개(4장마다 flush)다. 그대로 2개로 늘리면 초과하므로, R2 직접 업로드나 flush·폴링 축소를 함께 해야 한다.
3. **렌더링 시간 검토**: wnd가 #65/#69 이후 약 3배 느리다(GFS Asia 2.3→7.3 s, ICON 4~5→14 s). `STREAM_REGRID_FACTOR`/`STREAM_STEP_SCALE`과 화살표 배치부터 프로파일링한다. 다른 산출물도 1.5~2배 느려졌다. 클라우드 작업 후보다.
4. **12월 중순 도메인 정리** (사용자가 진행): cds4 커스텀 도메인 제거, R2 CORS와 Worker `ALLOWED_ORIGINS`에서 github.io 제거, `LEGACY_PUBLIC_BASES`에서 cds4 제거.
5. **겨울 산출물 후속** (각각 승인 필요): GFS 눈을 KMA 규칙으로 산출, 0.25 mm/3h 표시 하한, 6시간 리드 검증.
6. **지연 목표**: 원시자료 → 게시 약 3분. 병목은 GFS, AIGFS, CMC가 동시에 들어올 때의 메인 러너 포화(4 vCPU)다.
