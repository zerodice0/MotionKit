---
name: motionkit
description: Apple Motion 프로젝트나 Final Cut Pro용 제목·효과·전환 템플릿을 MotionKit MCP로 만들거나 편집할 때 사용합니다. 레이어와 키프레임을 편집하고, 사진·영상을 가져오거나, 장면을 미리 보고 렌더할 때 사용합니다.
---

# MotionKit으로 작업하기

## 작업 순서

1. **템플릿에서 시작합니다.** `motion_find_donors(kind="text", name="Title")`처럼 필요한 노드 종류를 검색합니다. 결과의 `file`을 확인하고, 적절한 템플릿을 `motion_create(source=원본, destination=새_문서)`로 복사합니다. 일반 프로젝트는 `.motn`으로, Final Cut Pro용 제목·효과·전환은 각각 `.moti`·`.moef`·`.motr`로 저장합니다. `motion_create`는 기존 파일을 덮어쓰지 않습니다.
2. **문서에 있는 것을 확인합니다.** `motion_inspect(path=문서)`로 해상도, 길이, 레이어와 ID를 읽습니다. `motion_params(path=문서, node="31")`로 구체적인 항목을 찾고, `param="position.x"`처럼 항목을 지정해 값이나 키프레임을 확인합니다.
3. **한 번에 편집합니다.** 함께 바꿀 내용은 `motion_edit(path=문서, ops=[…])` 한 번으로 보냅니다. 전체가 성공해야 저장되며, 한 번의 `motion_undo(path=문서)`로 되돌릴 수 있습니다. 저장 전에 작업이 유효한지만 확인하려면 `dry_run=true`를 지정합니다.
4. **결과를 직접 봅니다.** `motion_preview(path=문서, output=PNG, times=[0, 0.5, 2])`가 반환한 이미지를 열어 위치, 잘림, 등장 시점을 확인합니다. 문제가 있으면 편집한 뒤 다시 미리 봅니다. `times`를 생략하면 첫 프레임부터 마지막 프레임까지 최대 9개를 한 장에 보여 줍니다. 프로젝트 종료 시각은 포함하지 않습니다. 특정 시각을 크게 보려면 `times`에 시각 하나만 넣고 필요하면 `width`로 칸의 픽셀 너비를 정합니다. 출력에는 이미 존재하는 폴더의 `.png` 경로를 지정합니다.
5. **최종 결과를 렌더합니다.** `motion_render(path=문서, output=이미지, frame="30")`는 한 프레임을 저장합니다. 영상을 저장하려면 `motion_destinations(path=문서)`에서 확인한 동영상용 이름을 `destination`에 지정하고 `output`에 영상 경로를 지정합니다.

## 시간, 좌표, 레이어 이름

- 미리보기의 `times`, 키프레임의 `time`, `timing`의 `in`·`out`·`offset`은 초 단위입니다.
- `motion_playhead`의 `value`와 `motion_render`의 `frame`에 숫자를 문자열로 전달하면 첫 프레임은 `"1"`입니다. 편집 키프레임의 `frame`과 `timing`의 `inFrame`·`outFrame`·`offsetFrame`은 0부터 시작합니다.
- `position`의 원점은 화면 가운데입니다. 예를 들어 `position.x: -600`은 가운데에서 왼쪽으로 600픽셀 이동한 위치입니다. `scale`에서 `1`은 원래 크기이며, `opacity`에서 `1`은 완전히 불투명한 상태입니다.
- `node`는 ID, 고유한 이름 또는 `Main/Title` 같은 계층 경로로 지정합니다. `/`는 경로를 구분하므로 레이어 이름에는 쓰지 않습니다. 이름이 같은 레이어가 있으면 ID를 사용합니다.

## 편집 예시

아래 JSON 배열은 `motion_edit`의 `ops`에 전달합니다. 예시에 나온 ID와 경로는 확인한 값으로 바꿉니다.

### 제목을 바꾸고 왼쪽에서 등장시키기

```json
[
  {"op":"text","node":31,"text":"새로운 시작"},
  {"op":"keyframes","node":31,"param":"position.x","keys":[
    {"time":0,"value":-600,"interp":"easeOut"},
    {"time":0.6,"value":0}
  ]},
  {"op":"project","motionBlur":true}
]
```

`interp`는 그 키에서 다음 키까지의 움직임을 정합니다. 마지막 키의 `interp`는 결과에 영향을 주지 않습니다.

| 값 | 움직임 | 쓰는 곳 |
|---|---|---|
| `easeOut` | 빠르게 나와 부드럽게 멈춤 | 등장 |
| `snap` | `easeOut`보다 더 빠르게 나와 길게 멈춤 | 강조하는 등장 |
| `overshoot` | 목표값을 10%쯤 지나쳤다가 돌아옴 | 튕기는 등장, 크기 변화 |
| `easeIn` | 천천히 시작해 빨라짐 | 퇴장 |
| `easeInOut`, `bezier`(기본값) | 양끝이 느림 | 화면 안에서 옮기기 |
| `linear` | 일정한 속도 | 회전, 진행 막대 |
| `constant` | 다음 키까지 값을 유지 | 깜박임, 순간 전환 |
| `[x1,y1,x2,y2]` | CSS `cubic-bezier`와 같은 곡선 | 직접 정할 때 |

등장과 퇴장은 0.3~0.7초로 잡습니다. 2~4프레임짜리 직선 이동은 투박해 보입니다. 불투명도에는 1을 넘는 `overshoot`를 쓰지 않습니다. `motionBlur`는 문서에 저장되며, 세기는 `{"samples":16,"shutterAngle":180}`처럼 정합니다. 각도가 클수록 많이 흐려집니다.

### 사진이나 영상을 가져와 화면에 맞추기

```json
[
  {"op":"import","file":"/path/to/cover.jpg","parent":30,"name":"Cover","index":0}
]
```

`parent`는 넣을 그룹의 ID입니다. `name`과 `index`는 생략할 수 있습니다. `index` 0이 맨 앞이며 `import`의 기본값입니다. `copyFrom`은 `index`를 생략하면 다른 레이어 뒤에 놓이므로, 앞에 보여야 하면 `"index":0`을 줍니다. 원본은 문서 옆 `Media/`에 복사되며, 레이어는 원래 크기로 가운데에 놓입니다.

영상에 소리가 있으면 소리 트랙도 함께 만들고, 결과의 `audio`에 트랙 ID를 돌려줍니다. 레이어에 `timing`, `duplicate`, `delete`를 적용하면 소리도 함께 옮겨지거나 복제되거나 지워집니다. 소리만 옮기거나 지우려면 트랙 ID를 지정합니다. 음량은 트랙의 `Object/Level`(1이 원래 크기)로 정하고, 키프레임을 주면 서서히 커지거나 작아집니다. `Object/Pan`은 좌우 위치, `Object/Mute`는 음소거입니다. 레이어를 `enable`로 숨겨도 소리는 계속 납니다. 소리 없이 가져오려면 `"audio":false`를 줍니다. mp3나 wav처럼 소리만 있는 파일은 가져오지 못합니다.

`import`가 돌려준 `width`와 `height`를 사용합니다. 비율을 유지한 채 화면 안에 맞추려면 `min(프로젝트 너비 / 미디어 너비, 프로젝트 높이 / 미디어 높이)`를 두 축에 적용합니다. 예를 들어 배율이 `0.5`이고 반환된 레이어 ID가 `31`이면 다음과 같이 지정합니다.

```json
[
  {"op":"set","node":31,"param":"scale","value":[0.5,0.5]}
]
```

### 필터나 생성기를 다른 템플릿에서 가져오기

`motion_find_donors(kind="filter", name="Gaussian Blur")` 또는 `motion_find_donors(kind="generator", name=검색어)`를 호출합니다. 결과에서 `file`을 `source`로, `nodeId`를 `node`로 옮깁니다. 필터는 적용할 레이어 아래에, 생성기는 배치할 그룹 아래에 복사합니다. 예시는 저장소의 테스트 템플릿에서 필터를 복사합니다.

```json
[
  {"op":"copyFrom","source":"tests/fixtures/donors.moti","node":73,"parent":31}
]
```

### 파티클, 리플리케이터, 카메라, 조명 만들기

새로 만드는 일은 Motion의 Object 메뉴에 맡기고, 값은 `motion_edit`로 고칩니다.

1. 파티클과 리플리케이터는 재료가 될 레이어를 `motion_select(path=문서, name="Star")`로 고릅니다. 이름이 같은 행이 둘 이상이면 `index`를 씁니다.
2. `motion_menu(path=["Object","Make Particles"], document=문서)`를 실행합니다. 리플리케이터는 `Replicate`, 카메라는 `New Camera`, 조명은 `New Light`입니다. 카메라나 조명을 처음 넣을 때 레이어를 3D로 바꿀지 묻는 창이 뜨면 `motion_dialog(button="Switch to 3D")`로 답합니다.
3. `motion_save(path=문서)`로 저장하고 `motion_inspect`로 새 노드의 ID를 확인한 뒤 값을 고칩니다.

```json
[
  {"op":"set","node":52,"param":"Object/Birth Rate","value":8},
  {"op":"set","node":52,"param":"Object/Speed","value":700},
  {"op":"set","node":52,"param":"Object/Life","value":1.5}
]
```

개수, 속도, 수명, 크기처럼 입자 하나하나의 값은 `emitter` 안의 `particleCell`에 있습니다. 리플리케이터의 열과 행은 `replicator`의 `Object/Shape Parameters/Columns`와 `Rows`에, 복제본의 크기는 `replicatorCell`의 `Object/Scale`에 있습니다. 조명의 밝기는 `light`의 `Object/Intensity`입니다. 같은 이름의 항목이 여럿이라는 오류가 나면 `motion_params`에 나온 ID 경로를 씁니다.

### 문서에 기록되지 않은 기본값 바꾸기

`motion_params(path=문서, node="31", param="position.y")`에서 `explicit: false`가 나오면 아직 문서에 값이 기록되지 않은 항목입니다. 확인한 항목이 편집 가능하면 `set`으로 값을 기록합니다. 다른 항목도 `motion_params`에서 확인한 별칭이나 이름·ID 경로를 사용합니다.

```json
[
  {"op":"set","node":31,"param":"position.y","value":120}
]
```

### Final Cut Pro에서 조절할 템플릿 항목 게시하기

템플릿 문서에서 가로 위치를 게시하고, `motion_inspect`의 `published` 결과에서 게시 이름과 대상이 맞는지 확인합니다.

```json
[
  {"op":"publish","node":72,"param":"position.x","name":"제목 가로 위치"}
]
```

## 오류가 나면

- **`unsaved_changes`**: Motion에서 아직 저장하지 않은 변경이 있습니다. 그 변경을 보존하기로 했다면 `motion_save(path=문서)`로 저장하거나 `motion_edit`에 `save_first=true`를 지정합니다. MotionKit의 편집은 Motion의 실행 취소 기록이 아니라 `motion_undo`로 되돌립니다.
- **`live.pending` 또는 `rejected_by_motion`**: `live.pending`은 Motion이 아직 다시 읽는 중이라는 뜻입니다. 미리보기는 반영을 기다립니다. `rejected_by_motion`은 아직 반영되지 않은 편집이 되돌아갔다는 뜻입니다. `motion_inspect`와 `motion_params`로 현재 상태를 읽고 편집을 고칩니다.
- **`op 0: …` 등**: 오류의 번호는 `ops`에서 실패한 작업의 0부터 시작하는 순서입니다. 레이어 ID, 항목 경로, 값의 단위와 범위를 다시 확인합니다.
- **`no_movie_destination` 또는 `not_a_movie`**: `motion_destinations`에서 동영상 파일을 만드는 대상을 확인해 `motion_preview`의 `destination`에 정확한 이름을 지정합니다.
- **`export_busy`**: Motion이 다른 내보내기를 아직 처리하고 있습니다. 끝난 뒤 다시 시도합니다.
- **`motion_quit`**: 대상 경로를 알고 변경이 모두 저장돼 있으면 MotionKit이 문서를 다시 열고 내보내기를 한 번만 재시도합니다. 그래도 오류가 나면 `motion_status()`로 상태를 확인하고 저장되지 않은 변경이 있었는지 먼저 확인합니다.
- **`no_accessibility_permission` 또는 `screen_recording_denied`**: Motion을 제어하려면 MotionKit을 실행하는 앱에 손쉬운 사용 권한이 필요합니다. 화면 기록은 `motion_screenshot`에만 필요합니다. 렌더 결과를 확인할 때는 화면 기록 권한이 필요 없는 `motion_preview`를 사용합니다.
