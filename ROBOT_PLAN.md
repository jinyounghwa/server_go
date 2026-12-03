# SO-ARM101 로봇팔 계획서 (2026-12-02 작성)

SO-ARM101(리더 1 + 팔로워 1, Feetech STS3215)이 이번 주(12-06 무렵) 도착한다. 도착하면 우분투 PC(192.168.0.105)에 연결하고 LeRobot으로 조작·녹화·학습·실행을 한다.
이 문서는 **로봇 작업 계획**과 **rocalcloud 작업과 같은 우분투를 나눠 쓰는 규칙**을 함께 적는다. rocalcloud 일정은 `HANDOFF.md`, 우분투 한도는 우분투 `~/work/docs/SPEC.md`가 정본이다.

**이 문서는 지우지 않는다.** 단계가 끝나면 제목 옆에 `✅`/`⚠️`/`❌`와 날짜를 적는다. 실측값은 추정치를 덮어쓴다.

---

## 0. 이미 있는 것 (2026-12-02 우분투에서 확인)

| 항목 | 상태 | 위치 |
|---|---|---|
| LeRobot 0.7.0 + mock 로봇·텔레오퍼 플러그인, 전체 흐름(조작→녹화→학습→실행→재생) | ✅ | `~/work/projects/lerobot-mock` (`run_flow.sh`) |
| 한도 강제 실행기(cgroup RAM 8 GiB·CPU 800%·GPU 80°C 감시·디스크 감시) | ✅ | `~/work/scripts/run-limited.sh` |
| 학습 대기열(한 번에 하나, 시작 조건에 "GPU 쓰는 다른 프로세스 없음") | ✅ | `~/work/scripts/trainq.py`, `train-queue.service` |
| 실행 기록·10초 자원 기록·경고 | ✅ | `~/work/logs/` |
| VRAM 예산(학습 7.5 / 추론 1.5 GiB), 상용 라이선스 점검 | ✅ | `~/work/docs/COMMERCIAL.md` |
| 30 Hz 루프·비전·시리얼/카메라 진단(구매 전 검증) | ✅ | `~/work/projects/robot-prebuy-sim` |
| 3주 로드맵(11-16~12-06) | 일부 | `~/work/docs/ROADMAP.md` |

**아직 안 된 것 (오늘 확인, 도착 전에 끝내야 함):**

| # | 항목 | 확인 결과 | 필요한 승인 |
|---|---|---|---|
| P1 | 사용자를 `dialout` 그룹에 추가 | ✅ 12-02 (`video`도 추가, 새 로그인부터 적용) | 승인됨 |
| P2 | `lerobot[feetech]==0.7.0` 설치 + `license_audit.py` | ✅ 12-02. 0.7.0은 `scservo_sdk` 대신 `rustypot` 1.16.0(Apache-2.0)과 `pyserial` 3.5를 쓴다. `FeetechMotorsBus` 정상 import | 승인됨 |
| P3 | udev 고정 이름 `/dev/so101_leader`·`/dev/so101_follower`·`/dev/cam_top`·`/dev/cam_wrist` | ⚠️ 틀·설치 스크립트 준비(`so101/udev/install.sh`, 치환 시험 통과). 시리얼은 도착 후 | 설치 때 확인 |
| P4 | `ffmpeg` 설치(torchcodec 디코딩) | ✅ 12-02 ffmpeg 8.0.1, torchcodec 동작. 실측(640×480 AV1 1200프레임): 순차 디코딩 torchcodec 1.48 ms/프레임 vs pyav 0.90 ms/프레임, torchcodec 임의 접근 3.04 ms/프레임 → **학습 백엔드는 실데이터 학습 속도로 비교한 뒤 정한다**(그 전까지 `pyav` 유지) | 승인됨 |
| P5 | 카메라 2대(UVC, 640×480@30 MJPG) | `/dev/video*` 없음 | 구입 여부 확인 |
| P6 | `config/robot.yaml`·`config/safety.yaml`·`config/cameras.yaml` | ✅ 12-02 `~/work/projects/so101/config/` (맥 원본 `~/Documents/conect_ubt/so101`) | - |

남은 것: P3(시리얼 필요), P5(카메라).

---

## 1. 우분투 공유 규칙: rocalcloud vs 로봇 (가장 중요)

같은 PC에서 두 일을 하므로 자원이 겹친다. 실측 근거는 `SPEC.md`·`COMMERCIAL.md`·AGENTS.md 4절.

| 자원 | rocalcloud | 로봇 | 겹칠 때 규칙 |
|---|---|---|---|
| GPU VRAM (12 GiB, 사용 가능 11.6) | Ollama `qwen3.5:9b` **약 6.3 GiB** (부를 때만 적재, 5분 뒤 해제) | 학습 7.5 GiB, 추론 1.5 GiB | **동시에 못 올라간다.** 로봇 학습·실물 실행 중에는 `sudo systemctl stop ollama`. rocalcloud는 LLM 없이도 전부 동작한다(규칙 기반 폴백). 끝나면 `start` |
| CPU | `cargo build -j 8`, SDK 스위트 | 30 Hz 조작 루프(지터에 민감), 학습 데이터로더 | **실물 조작·녹화 중에는 cargo 빌드·스위트를 돌리지 않는다.** 루프 33.3 ms 예산 초과율이 오른다 |
| RAM (14.6 GiB) | 빌드 최대 수 GiB, 컨테이너(postgres·mysql·redis) | 학습 최대 3.4~5 GiB | 무거운 작업은 한 번에 하나 (`SPEC.md`) |
| USB | 없음 | 팔 2개 + 카메라 2대 | 카메라는 다른 USB 컨트롤러에 분산 |
| 전원 | 세션 끝에 `ubuntu_power.py off` (HANDOFF 0절) | 학습 대기열이 밤새 돌 수 있음 | **로봇 도착 뒤에는 rocalcloud 세션이 우분투를 끄지 않는다.** 끄려면 `trainq.py list`가 비어 있고 사용자가 OK했을 때만 |
| 포트 | 4566, 10053(DNS), 11434(Ollama) | rerun 뷰어(우분투 화면) | 새 포트를 열 때 겹치는지 확인. 모두 127.0.0.1 |

**시간대 나누기(기본값, 사용자가 바꿀 수 있음):** 사람이 옆에 있는 저녁은 로봇(조작·녹화·실물 실행), 자리를 비운 시간은 대기열 학습, rocalcloud 빌드·검증은 대기열이 비었을 때. rocalcloud 작업자는 시작 전에 다음을 확인한다.

```sh
ssh ubuntu 'python3 ~/work/scripts/trainq.py list | head; pgrep -af "lerobot|rerun" | head; nvidia-smi --query-gpu=memory.used,temperature.gpu --format=csv,noheader'
```
학습이나 로봇 프로세스가 있으면 **cargo 빌드·SDK 스위트·RDS/ECS 컨테이너 테스트를 미룬다**(단위 테스트 정도만 한다).

---

## 2. 도착 전 (12-02 ~ 도착일)

| # | 할 일 | 승인 | 완료 기준 |
|---|---|---|---|
| 2-1 ✅ | P1 dialout, P2 feetech + 라이선스 점검, P4 ffmpeg | 승인됨 | 위 표 참고 |
| 2-2 ✅ | `config/*.yaml` 3개 + 실행기 `so101.py`(yaml → LeRobot 명령줄 → `run-limited.sh`+`lerobot_cli.py`, `--mock`/`--dry-run`/`--no-cam`) | - | mock으로 teleoperate·record·replay 성공. 실물 명령(calibrate·teleoperate·record)은 LeRobot이 전부 파싱하고 포트 연결 단계에서만 실패(하드웨어 없음, 예상대로) |
| 2-3 ✅ | 안전 계층: LeRobot 플러그인 `--robot.type=so101_safe`(관절 한도 클램프) + LeRobot 내장 `max_relative_target=8`·`disable_torque_on_disconnect` | - | `test_safety.py` 통과: 클램프, 실제 `send_action` 경로(가짜 시리얼 버스로 한도→주기당 8° 순서 확인), 종료 시 토크 해제, yaml→명령줄→draccus 파싱. **작업 공간 상자는 미구현**(순기구학 필요, 관절 한도로 먼저 막음) |
| 2-4 ✅ | 도착 당일 리허설: mock으로 조작→녹화 2개→재생 | - | 막힌 곳 1개 찾아 고침: `record`는 `--fps`가 아니라 `--dataset.fps` |
| 2-5 ✅ | `robot-prebuy-sim/serial_cam_doctor.py --simulate` 재실행 | - | `ready_for_lerobot: true` (시뮬레이션 기준) |
| 2-6 | 판매처에 확인: 모터 ID·통신속도 설정 여부, 리더/팔로워 표시, 전원 어댑터(5 V/12 V) | 사용자 | 답변 기록 |

---

## 3. 도착 당일 (D0, 사람이 옆에서, 약 1~2시간)

명령은 `~/work/projects/so101/README.md` "도착 당일"에 복사해 쓸 수 있게 정리돼 있다(`so101.py`가 yaml에서 포트·한도·카메라를 넣는다).

순서를 바꾸지 않는다. 각 단계에서 막히면 거기서 멈추고 기록한다.

1. **전원 연결 전** 케이블 확인: 데이터 USB 2개, 전원 어댑터 전압이 모터 버전과 맞는지.
2. `lerobot-find-port` → 리더·팔로워 포트 식별. `udevadm info -a -n /dev/ttyACM0 | grep serial`로 시리얼 번호를 얻어 P3 udev 규칙을 쓴다(설치는 승인 후).
3. (통신 오류가 날 때만) `lerobot-setup-motors` — 모터 ID 설정.
4. **보정은 반드시 이 PC에서.** 리더와 팔로워를 같은 자세 기준으로:
   `lerobot-calibrate --robot.type=so101_follower --robot.port=/dev/so101_follower --robot.id=f1`
   `lerobot-calibrate --teleop.type=so101_leader --teleop.port=/dev/so101_leader --teleop.id=l1`
   보정 파일은 `~/.cache/huggingface/lerobot/calibration/` 아래 id별로 생긴다. **id를 바꾸면 다시 보정해야 한다.** 보정 파일은 바로 백업한다(6절).
5. 카메라 없이 `lerobot-teleoperate` → 30 Hz 유지, `runs.jsonl`의 예산 초과율 확인.
6. 카메라 2대 연결 → rerun 뷰어로 화면 확인 → 다시 텔레오퍼레이션.
7. 짧은 녹화 10 에피소드 → `replay`로 재생 확인.
8. 여기까지 되면 첫날 끝. 학습은 대기열에 넣고 밤새 돌린다(그 동안 Ollama는 꺼 둔다).

명령 플래그는 LeRobot 0.7.0 기준이다. 실행 전에 `--help`로 다시 확인한다.

---

## 4. 첫 2주 (D1 ~ D14): 과제 하나를 끝까지

목표 과제: **"책상 위 블록 하나를 집어 상자에 넣기"**(pick-and-place). 위치를 조금씩 바꾼다.

| 기간 | 할 일 | 완료 기준 |
|---|---|---|
| D1~D2 | `safety.yaml` 한도를 실측으로 조정(초기값은 추정), 비상 정지 연습(리더를 놓거나 Ctrl-C → 토크 해제) | 한도 값 커밋, 비상 정지 3회 성공 |
| D2~D5 | 녹화 50 에피소드(에피소드 20~30초). 블록 위치 5곳 × 10회 | 데이터 약 46 MB/분 → 약 1 GB, `~/work/data` 50 GiB 한도 안 |
| D5~D7 | ACT 학습(배치 8, `num_workers=2`, 학습 VRAM 7.5 GiB 안, 대기열) | 손실 곡선, 체크포인트 마지막·최고만 보관 |
| D7~D9 | 실물 실행(rollout) 20회, **항상 사람이 옆에서** | 성공률 기록(위치별) |
| D9~D12 | 실패 사례를 보고 데이터 보강(+30 에피소드) → 재학습 → 재평가 | 성공률 비교표 |
| D12~D14 | 추론 스택 실측(ACT 30 Hz + 검출 10 Hz + 분류 5 Hz, `COMMERCIAL.md` 4절을 실물로 다시) | 1.5 GiB 안, 루프 지터 표 |

**평가 기준:** 성공률(20회 중 성공), 평균 완료 시간, 안전 개입 횟수(사람이 멈춘 횟수). 숫자는 이 문서 9절 표에 적는다.

---

## 5. 그다음 (3주차 ~ 8주차): 확장 후보

각 줄은 독립이다. 앞 단계 결과를 보고 사용자가 고른다.

| 후보 | 내용 | 자원 판단 |
|---|---|---|
| A. 과제 늘리기 | 정렬(색별로 다른 상자), 쌓기 2단 | ACT 그대로 |
| B. Diffusion Policy 소형 | ACT와 같은 데이터로 비교 | 학습 VRAM 7.5 GiB 안에서 배치 줄이기 |
| C. SmolVLA 소형 | 언어 지시("빨간 블록") — `lerobot[smolvla]` 추가 설치 | 새 패키지 승인 + 라이선스 점검, 12 GB 한도 실측 먼저 |
| D. 검출기 결합 | SSDlite(BSD)로 블록 위치 검출 → 정책 입력 보조 | 라벨 형식 COCO JSON, 상용 가능 라벨링 도구 |
| E. 시뮬레이션 | 실물 데이터와 비교할 가상 환경 | GPU 시간 경쟁 — 실물 우선 |

---

## 6. 데이터·백업 계획

- 실물 데이터는 다시 만들기 어렵다. **보정 파일과 녹화 데이터는 매일 맥(또는 외장)으로 rsync**한다(ROADMAP 2주차 7번 스크립트).
- 보관: 데이터셋 원본은 유지, 체크포인트는 마지막·최고만, mock 결과(`flow_*`·`measure_*`)는 정리.
- 맥 경량화 원칙과 충돌하지 않게 백업 대상은 외장 디스크를 기본으로 한다(맥 내부는 보정 파일처럼 작은 것만).
- 데이터·모델을 외부(Hugging Face Hub 등)에 올리는 일은 **사용자가 따로 요청할 때만** 한다.

---

## 7. 안전 계획 (완화 금지)

- 실물 자동 실행(rollout)은 **항상 사람이 옆에서 본다.** 원격(ssh)만으로 실물 정책을 실행하지 않는다.
- `safety.yaml` 한도는 사람이 실측으로만 바꾼다. 작업자(모델)는 한도를 넓히지 않는다.
- 모든 동작 명령은 `safety.py`(클램프·속도 제한)를 거친다. mock에서도 같은 코드로 테스트한다.
- 실행 중 감시(`run-limited.sh`)가 과열 등으로 SIGINT를 보내면 정책 루프는 **토크 해제 후 종료**해야 한다(자세 유지 상태로 멈추지 않게). 2-3에서 확인한다.
- 작업 공간에 손을 넣을 때는 전원 차단이 먼저다.
- 모터 과열: STS3215 온도를 읽어 기록하고, 장시간 녹화는 30분마다 쉰다(실측 후 조정).

---

## 8. rocalcloud 연동 (선택, 로봇이 안정된 뒤)

rocalcloud를 **로봇 작업의 로컬 백엔드**로 쓰는 실험이다. 실제 클라우드 없이 "로봇 → 클라우드" 흐름을 로컬에서 시험할 수 있다. 새 크레이트·새 서비스 없이 이미 있는 서비스만 쓴다. 우선순위는 로봇 4절보다 낮다.

| 흐름 | 쓰는 서비스 | 내용 |
|---|---|---|
| 에피소드 업로드 | S3 (+ S3 알림 → Lambda) | 녹화가 끝나면 메타데이터 JSON을 S3에 올리고, Lambda가 DynamoDB 목록에 기록 |
| 원격 측정 | Kinesis → Lambda 매핑 | 관절 각도·모터 온도를 1 Hz로 흘리고, 과열 규칙은 필터(36일차 `FilterCriteria`)로 SNS 알림 |
| 학습 파이프라인 | Step Functions | "데이터 검사 → 대기열 등록 → 완료 대기(작업 토큰, 14일차)" 상태 기계. 실제 학습은 `trainq.py`가 한다 |
| 대시보드 | `/_town`·`/_ui` | 마을에 로봇 작업장 건물(실제 트래픽이 있을 때만) |

원칙: 로봇 제어 루프(30 Hz)는 rocalcloud에 의존하지 않는다. rocalcloud가 꺼져도 로봇은 그대로 동작해야 한다(LLM 원칙과 같다). 연동 코드는 로봇 쪽 별도 스크립트로 두고 rocalcloud에는 넣지 않는다.

---

## 9. 기록 표 (실측으로 채움)

| 날짜 | 단계 | 결과 | 숫자(성공률·Hz·VRAM·온도) | 메모 |
|---|---|---|---|---|
| 2026-12-02 | 계획 작성 | 사전 점검: dialout·feetech·udev·ffmpeg·카메라 없음 | GPU 32°C 유휴 | |
| 2026-12-02 | 도착 전 준비(2-1~2-5) | dialout·video, feetech(rustypot), ffmpeg, so101 프로젝트·안전 플러그인·리허설 | 모의 조작 루프 작업 평균 0.8 ms, RAM 최대 1.1 GiB, VRAM 0 | 남음: udev(시리얼), 카메라 |
| 2026-12-03 | 리허설 1 (모의, 카메라 2대 640×480) | 녹화 10×15초·재생·Ctrl-C 전부 정상 | 녹화 29.92 Hz, 예산 초과 0/4480, 작업 평균 4.4 ms, RAM 1.4 GiB, 약 47 MB/분 | Ctrl-C는 5초 안에 멈추고 토크 끔(finally)이지만 **진행 중 에피소드는 저장 안 됨** → 녹화 끝낼 때는 `q`(또는 ESC, SSH에선 글자 키가 안전) |
| 2026-12-03 | 리허설 2 (Ollama·대기열·학습·실행) | Ollama 적재(VRAM 6.5 GiB) 중 대기열 작업은 75초 넘게 대기, `systemctl stop ollama` 후 15초 안에 시작 | ACT 300스텝 b8: pyav 0.282 s/step = torchcodec 0.282 → **pyav 유지**. 학습 VRAM 4.4 GiB·RAM 2.8 GiB. 실행(rollout) 29.41 Hz, 작업 평균 15.0 ms(최악 29.8), VRAM 302 MiB | 1절 규칙이 실제로 작동함을 확인. 디코더는 데이터 로딩(data_s 0.001)이 병목이 아니라 차이 없음. 리허설 데이터 1.4 GiB(`~/work/data/so101_rehearsal`, 참고용 보관) |

---

## 10. 위험과 대응

| 위험 | 대응 |
|---|---|
| 포트 순서가 재부팅마다 바뀜 | udev 시리얼 고정 이름(P3) |
| Ollama와 학습이 VRAM 동시 사용 → OOM | 1절: 로봇 학습 중 Ollama 중지, 대기열 시작 조건이 GPU 사용 프로세스를 막음 |
| rocalcloud 빌드가 30 Hz 루프를 흔듦 | 1절: 실물 조작 중 빌드 금지 |
| 보정 파일 분실 | D0에 즉시 백업 |
| 카메라 2대가 같은 USB 컨트롤러 → 대역폭 부족 | 전면·후면 포트 분산, MJPG |
| 모터 과열·기어 손상 | 7절 휴식 규칙, 온도 기록 |
| 데이터 한도 50 GiB 초과 | 실행 중 감시가 중단, 6절 정리 정책 |

## 11. 사용자가 정할 것

1. P1(dialout)·P2(feetech)·P4(ffmpeg) 설치 승인 — 지금 해도 되는지.
2. 카메라 2대 구입 여부와 도착 시기.
3. 첫 과제를 pick-and-place로 할지.
4. 로봇 작업 중 Ollama를 끄는 규칙(1절)에 동의하는지.
5. 백업 위치(외장 디스크 경로).
