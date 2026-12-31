# video-review · 영상 검수 스킬

영상을 보다가 고칠 곳을 화면에 표시하고 메모하면, Claude Code가 고쳐서 수정본을 같은 화면에 다시 보여주는 스킬입니다.
"몇 분 몇 초에 나오는 그 아이콘"을 말로 설명하지 않아도 됩니다.

## 이런 일을 합니다

- 영상을 멈추고 고칠 곳을 끌어서 표시한 뒤 메모하기
- 메모를 하나씩 바로 보내거나, 모아서 한 번에 보내기
- 수정본을 새 파일(`이름_v2.mp4`)로 저장하기 (원본은 그대로 둡니다)
- 검은 화면, 멈춘 화면, 무음, 음량 자동 점검
- 지난 메모를 기록해 두고 다음 편집에 참고하기

## 준비물

- [Claude Code](https://claude.com/claude-code)
- Python 3
- ffmpeg

## 설치

가장 쉬운 방법은 Claude Code에 이렇게 말하는 것입니다.

> https://github.com/rasin21/video-review 스킬을 전역에 설치해줘

직접 설치하려면 아래 명령을 실행합니다.

```bash
git clone https://github.com/rasin21/video-review.git ~/.claude/skills/video-review
```

설치한 뒤 Claude Code를 새로 시작하세요.

## 사용법

Claude Code에 이렇게 말하면 됩니다.

| 하고 싶은 일 | 이렇게 말하기 |
|---|---|
| 검수 화면 열기 | "이 영상 검수 화면 열어줘" |
| 남긴 메모 처리하기 | "검수 메모 처리해줘" |
| 끝내기 | "검수 마무리해줘" |

`index.html`을 더블클릭하면 설치 없이 메모만 남길 수도 있습니다. 이때 메모는 이미지로 저장됩니다.

## 알아두기

- 검수 화면은 내 컴퓨터 안에서만 열립니다(`127.0.0.1`).
- 검수 기록은 작업 폴더의 `.video-review`와 홈 폴더의 `.video-review`에 저장됩니다.

## 라이선스

스킬은 [MIT 라이선스](LICENSE)입니다. 저작권 표시와 라이선스 글을 남기면 누구나 고쳐 쓰고 다시 나눌 수 있습니다.

단, 화면의 손글씨 글꼴은 나눔손글씨 펜(Copyright 2010 NHN Corporation)이며 SIL Open Font License 1.1을 따릅니다. 전문은 [OFL.txt](OFL.txt)에 있습니다.

## 만든 사람

456TV
