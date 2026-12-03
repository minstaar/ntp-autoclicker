# NTP AutoClicker

Windows에서 지정한 시각에 화면의 한 지점을 한 번 클릭하는 도구입니다. NTP로 기준 시각을 맞추고, 프로그램 화면에서 목표 시각까지 남은 시간을 확인할 수 있습니다.

<img src="docs/screenshot.png" width="380" alt="NTP 동기화, 클릭 좌표, 목표 시각이 표시된 프로그램 화면">

## 설치와 실행

[GitHub Releases](https://github.com/minstaar/ntp-autoclicker/releases/latest)에서 Windows 64비트 ZIP 파일을 내려받고, 압축을 푼 뒤 `ClickMacro.exe`를 실행합니다.

소스에서 실행하려면 Windows에서 Python 3.10 이상을 사용하세요. 추가 Python 패키지는 필요하지 않습니다.

```powershell
python click_macro.py
```

## 사용법

1. **지금 동기화**를 눌러 NTP 기준 시각을 받아옵니다.
2. 원하는 위치에 마우스를 놓고 **F2**를 눌러 클릭 좌표를 저장합니다.
3. **목표 시각**을 입력하고 남은 시간을 확인합니다. 설정한 시각에 지정한 위치를 한 번 클릭합니다.

처음에는 테스트용 창에서 동작을 확인해 보세요. 창을 이동하거나 화면 배치를 바꿨다면 클릭 좌표를 다시 지정합니다.

## 작동 방식

동기화 직후의 기준 시각에 `time.perf_counter()`로 잰 경과 시간을 더해 카운트다운합니다. 목표 시각에는 Windows의 `SendInput`으로 좌클릭을 한 번 보냅니다.
