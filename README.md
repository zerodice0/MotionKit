# MotionKit

Apple Motion 7을 명령과 MCP로 다루는 도구입니다. 설치된 Motion을 고치거나 다시 서명하지 않습니다.

- **문서 편집**: `.motn`, `.moti`, `.moef`, `.motr` 파일(XML)을 직접 고칩니다. Motion이 꺼져 있어도 됩니다.
- **화면 반영**: 고친 문서가 Motion에 열려 있으면 「저장 시점으로 복귀」로 다시 읽힙니다. 재생헤드 위치는 유지합니다. MCP 서버에서는 편집이 파일 저장 직후 끝나고, Motion은 뒤에서 다시 읽습니다. 그동안 이어진 편집은 한 번에 모아 반영합니다.
- **앱 제어**: 문서를 열고 저장하고 닫습니다. 메뉴 실행, 레이어 선택, 재생헤드 이동, 프레임·영상 렌더와 여러 시각을 모은 미리보기도 됩니다.

## SpliceKit과 다른 점

SpliceKit은 Final Cut Pro 사본에 코드를 넣어 내부 메서드를 부릅니다. Motion은 다시 서명한 사본이 구매 확인 단계를 끝내지 못해 이 방식을 쓰지 않습니다. 대신 서명된 원본 앱을 공개 인터페이스(Apple 이벤트, 손쉬운 사용)로 다룹니다. 그래서 다음 차이가 있습니다.

- 문서를 고치면 Motion의 실행 취소 기록이 비워집니다. 편집을 되돌릴 때는 `undo`를 씁니다.
- 메뉴 실행, 저장, 다시 읽기, 렌더를 할 때 Motion이 앞으로 나옵니다.
- Motion에 저장하지 않은 변경이 있으면 편집을 거부합니다. `--save-first`를 주면 먼저 저장합니다.

## 준비

- macOS, Motion 7, Xcode 명령어 도구, Python 3.11 이상이 필요합니다.
- 시스템 설정 > 개인정보 보호 및 보안에서 이 도구를 실행하는 앱(터미널 등)에 **손쉬운 사용**을 허용합니다. 화면 캡처에는 **화면 기록**도 필요합니다. 문서 파일만 고칠 때는 필요 없습니다.
- MCP 서버에는 Python 패키지 `mcp`가 필요합니다: `pip install -r requirements.txt`

## 명령

처음 한 번 `make`로 앱 제어 도구를 빌드하고, 이 폴더에서 실행합니다.

```bash
python3 -m motionkit create "Basic Title.moti" ~/Movies/title.motn --open
python3 -m motionkit inspect ~/Movies/title.motn
python3 -m motionkit params ~/Movies/title.motn Title
python3 -m motionkit edit ~/Movies/title.motn '[
  {"op": "text", "node": "Title", "text": "안녕하세요"},
  {"op": "keyframes", "node": "Title", "param": "position.x",
   "keys": [{"time": 0, "value": -600}, {"time": 1, "value": 0}]}
]'
python3 -m motionkit undo ~/Movies/title.motn
python3 -m motionkit preview ~/Movies/title.motn preview.png --times 0,0.5,2
python3 -m motionkit render ~/Movies/title.motn frame.png --frame 30
python3 -m motionkit render ~/Movies/title.motn movie.mov --destination "동영상 내보내기(기본)"
```

`edit`에 적은 작업은 모두 성공하거나 모두 취소되며, 한 번의 `undo`로 되돌아갑니다. 스냅샷은 `~/Library/Application Support/MotionKit/history`에 문서마다 50개까지 둡니다. 작업 종류와 필드는 MCP 도구 `motion_edit`의 설명(`motionkit/server.py`)에 있습니다.

`preview`는 영상을 한 번 렌더해 여러 시각을 하나의 PNG에 담습니다. `--times`를 생략하면 첫 프레임부터 마지막 프레임까지 최대 9개를 보여 줍니다. 화면 기록 권한은 필요 없습니다.

## MCP 서버 등록

```json
{
  "mcpServers": {
    "motionkit": {
      "command": "/path/to/venv/bin/python",
      "args": ["-m", "motionkit", "serve"],
      "env": {"PYTHONPATH": "/path/to/MotionKit"}
    }
  }
}
```

AI가 MCP 도구를 쓰는 순서와 편집 예시는 [MotionKit 안내서](skills/motionkit/SKILL.md)에 있습니다.

## 알아 둘 점

- MCP로 편집하면 결과의 `live.pending`이 Motion에 아직 반영 중이라는 뜻입니다. Motion이 문서를 거부하거나 그사이 Motion에서 문서를 고쳤으면, 아직 반영되지 않은 편집을 파일에서 되돌리고 그 문서에 대한 다음 호출에서 오류로 알립니다. 편집을 마칠 때 `wait=true`를 주거나 `motion_screenshot` 같은 Motion 도구를 부르면 반영이 끝날 때까지 기다립니다. 명령줄의 `edit`, `undo`, `redo`는 항상 기다립니다.
- MCP 서버는 시작할 때 설치된 템플릿의 색인을 `~/Library/Caches/MotionKit`에 미리 만듭니다. 약 6초 걸리며, Motion이나 Final Cut Pro가 업데이트되면 다시 만듭니다. 명령줄에서는 `index`로 만들 수 있습니다.
- 이전 버전에서 만든 문서를 Motion에서 저장하면 형식이 Motion 7용으로 바뀌어 이전 버전에서 열 수 없습니다. `save`는 `--upgrade`를 줄 때만 변환합니다. 파일을 직접 고치는 `edit`는 형식을 바꾸지 않습니다.
- `edit`의 `import`는 사진이나 영상을 문서 옆 `Media/` 폴더에 복사하고 레이어로 추가합니다. 영상에 소리가 있으면 소리 트랙도 함께 만듭니다. 소리만 있는 파일은 가져오지 못합니다.
- Motion이 기본값이라 문서에 기록하지 않은 항목도 `params`에서 기본값을 확인할 수 있습니다. 항목이 편집 가능하면 `edit`에서 값을 지정할 수 있습니다.
- `render`는 Motion이 마지막으로 내보낸 폴더에 임시 이름으로 저장한 뒤 지정한 위치로 옮깁니다. 이전 내보내기의 변환 도구가 종료되는 순간에 내보내기 창을 열면 Motion 7.0이 꺼지므로, 도구가 종료될 때까지 기다린 뒤 창을 엽니다. 그래도 내보내다가 Motion이 꺼지면, 저장하지 않은 변경이 없고 대상 문서를 찾을 수 있을 때만 문서를 다시 열고 한 번 재시도합니다.
- 자주 쓰는 명령은 Motion의 언어 파일로 찾으므로 언어 설정과 관계없이 동작합니다. 실제로 시험한 언어는 한국어뿐입니다.

## 시험

```bash
make test
```

## 라이선스

[MIT](LICENSE)
