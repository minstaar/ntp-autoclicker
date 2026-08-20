"""
NTP 동기화 기반 정밀 클릭 매크로 (Windows)

설계 요약
  - 시간 기준을 NTP(표준시)로 잡는다. 대상 웹서버의 시각을 긁지 않는다.
  - 동기화는 '한 번' 하고, 그 뒤로는 단조 시계(perf_counter)로 카운트다운한다.
    → 결정적 순간에 네트워크를 쓰지 않으므로 서버 폭주가 타이밍에 영향을 줄 수 없다.
  - 화면 시계는 '틱을 세는' 방식이 아니라 매번 기준점에서 '다시 계산'한다.
    → GUI가 버벅여도 표시 시각이 뒤처지지 않는다.

표준 라이브러리만 사용한다. (tkinter / ctypes / socket / struct / threading)
"""

VERSION = "1.0.2"

import ctypes
import ctypes.wintypes as wintypes
import queue
import socket
import struct
import threading
import time
import tkinter as tk
from tkinter import ttk

# ─────────────────────────────────────────────────────────────
# Win32
# ─────────────────────────────────────────────────────────────

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
winmm = ctypes.WinDLL("winmm")

INPUT_MOUSE = 0
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004

THREAD_PRIORITY_TIME_CRITICAL = 15
VK_F2 = 0x71


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(wintypes.ULONG)),
    ]


class _INPUTunion(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTunion)]


def get_cursor_pos():
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def set_cursor_pos(x, y):
    user32.SetCursorPos(int(x), int(y))


def send_left_click():
    """SendInput으로 좌클릭 down+up을 한 번에 밀어 넣는다."""
    down = INPUT(type=INPUT_MOUSE,
                 u=_INPUTunion(mi=MOUSEINPUT(0, 0, 0, MOUSEEVENTF_LEFTDOWN, 0, None)))
    up = INPUT(type=INPUT_MOUSE,
               u=_INPUTunion(mi=MOUSEINPUT(0, 0, 0, MOUSEEVENTF_LEFTUP, 0, None)))
    arr = (INPUT * 2)(down, up)
    user32.SendInput(2, ctypes.byref(arr), ctypes.sizeof(INPUT))


# ─────────────────────────────────────────────────────────────
# NTP
# ─────────────────────────────────────────────────────────────

NTP_SERVERS = ["time.kriss.re.kr", "time.bora.net", "pool.ntp.org"]
NTP_DELTA = 2208988800  # 1900-01-01 → 1970-01-01


class SyncResult:
    """한 번의 NTP 동기화 결과. 이후 카운트다운의 기준점이 된다."""

    def __init__(self, mono_anchor, server_epoch_at_anchor, offset_s, rtt_s, source, samples):
        self.mono_anchor = mono_anchor                    # perf_counter() 기준점
        self.server_epoch_at_anchor = server_epoch_at_anchor
        self.offset_s = offset_s                          # 표준시 - 로컬시계
        self.rtt_s = rtt_s
        self.source = source
        self.samples = samples
        self.wall_at_sync = time.time()

    def now(self):
        """지금의 추정 표준시(=서버시각). 매번 기준점에서 다시 계산한다."""
        return self.server_epoch_at_anchor + (time.perf_counter() - self.mono_anchor)

    def coasted_s(self):
        return time.perf_counter() - self.mono_anchor


def ntp_query(host, timeout=3.0):
    """NTP 4-타임스탬프 질의. (offset, rtt, mono_at_recv, server_epoch_at_recv) 반환."""
    pkt = b"\x1b" + 47 * b"\0"
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        s.connect((host, 123))
        t1 = time.time()
        m1 = time.perf_counter()
        s.send(pkt)
        data = s.recv(48)
        m4 = time.perf_counter()
        t4 = t1 + (m4 - m1)          # 로컬 단조시계로 잰 수신 시각
    finally:
        s.close()

    if len(data) < 48:
        raise ValueError("NTP 응답이 짧습니다")

    f = struct.unpack("!12I", data[:48])
    t2 = (f[8] + f[9] / 2**32) - NTP_DELTA    # 서버 수신 시각
    t3 = (f[10] + f[11] / 2**32) - NTP_DELTA  # 서버 송신 시각

    offset = ((t2 - t1) + (t3 - t4)) / 2      # 표준시 - 로컬
    rtt = (t4 - t1) - (t3 - t2)               # 서버 내부 지연을 뺀 순수 왕복
    return offset, rtt, m4, t4 + offset


def synchronize(servers=NTP_SERVERS, per_server=4, log=None):
    """여러 서버에 여러 번 질의하고 RTT가 가장 낮은(=가장 믿을 만한) 표본을 채택한다."""
    best = None
    samples = []
    for host in servers:
        for _ in range(per_server):
            try:
                off, rtt, mono, srv_epoch = ntp_query(host)
            except Exception as e:
                if log:
                    log(f"  {host}: 실패 ({type(e).__name__})")
                break
            samples.append((host, off, rtt))
            if best is None or rtt < best[2]:
                best = (host, off, rtt, mono, srv_epoch)
            time.sleep(0.05)
        else:
            offs = [o for h, o, r in samples if h == host]
            if offs and log:
                log(f"  {host}: offset {sum(offs)/len(offs)*1000:+.1f} ms  ({len(offs)}회)")

    if best is None:
        raise RuntimeError("모든 NTP 서버 질의에 실패했습니다. 네트워크를 확인하세요.")

    host, off, rtt, mono, srv_epoch = best
    return SyncResult(mono, srv_epoch, off, rtt, host, samples)


# ─────────────────────────────────────────────────────────────
# 정밀 대기
# ─────────────────────────────────────────────────────────────

SPIN_WINDOW_S = 0.003   # 마지막 3ms는 스핀 대기
COARSE_MARGIN_S = 0.030  # 그 앞 30ms는 짧은 sleep 반복

DRIFT_PPM = 29.2        # 이 PC 의 단조 시계 드리프트 실측치
STALE_SYNC_S = 600      # 이보다 오래되면 재동기화 경고 (10분 ≈ 17.5ms 드리프트)
GRID_S = 30             # 목표를 맞출 초 격자 (:00 / :30)
MIN_ARM_LEAD_S = 2.0    # 이보다 임박한 목표는 예약을 거부한다


def precise_wait_until(sync, target_epoch, abort):
    """target_epoch(표준시)까지 대기. 마지막 구간은 스핀으로 채워 ±1ms 안에 들어간다."""
    while True:
        if abort.is_set():
            return False
        remain = target_epoch - sync.now()
        if remain <= SPIN_WINDOW_S:
            break
        time.sleep(min(remain - SPIN_WINDOW_S, 0.050) if remain > COARSE_MARGIN_S else 0.0005)

    while sync.now() < target_epoch:      # 스핀
        if abort.is_set():
            return False
    return True


SPAWN_LEAD_S = 3.0      # 이만큼 남았을 때 클릭 스레드를 띄운다
SETTLE_S = 2.0          # 시각 칸을 만진 뒤 이만큼 지나야 발사를 허용한다

# '다음 00s/30s' 가 건너뛰는 최소 거리. 여유를 주려는 값이 아니라 기술적 하한이다.
# 예약은 SETTLE_S 가 지난 뒤에야 허용되고 MIN_ARM_LEAD_S 안쪽은 거부되므로,
# 목표가 그 둘의 합보다 가까우면 두 조건을 같이 만족할 틈이 없어 영영 못 쏜다.
GRID_LEAD_S = SETTLE_S + MIN_ARM_LEAD_S + 1.0

LOG_MIN_LINES = 4       # 기록칸 최소 높이
LOG_MAX_LINES = 40      # 이보다 길어지면 그때부터 스크롤


# ─────────────────────────────────────────────────────────────
# GUI
# ─────────────────────────────────────────────────────────────

class Slot:
    """예약 한 칸.

    '목표 시각'과 '수동 보정 테스트'가 각각 하나씩 갖는다. 두 칸은 시각도
    보정값도 완전히 독립이다 — 아래 칸에서 아무리 시험해도 위 칸에 맞춰둔
    설정은 흔들리지 않는다.
    """

    def __init__(self, name, hms, verbose, has_margin=False):
        h, m, s = hms
        self.name = name
        self.verbose = verbose   # 기록을 자세히 남길지 (시험 칸은 판정만 남긴다)
        self.var_h = tk.StringVar(value=f"{h:02d}")
        self.var_m = tk.StringVar(value=f"{m:02d}")
        self.var_s = tk.StringVar(value=f"{s:02d}")
        self.var_ms = tk.StringVar(value="000")
        self.var_corr = tk.StringVar(value="0")
        # 안전 마진은 실전 칸에만 둔다. 시험 칸에서 재는 건 파이프라인 지연이고,
        # 거기에 마진이 섞이면 나중에 얼마나 얹을지 알 수 없다.
        self.var_margin = tk.StringVar(value="50") if has_margin else None

        self.lbl = None          # T− 표시
        self.abort = None        # 예약 중인 클릭의 취소 신호
        self.thread = None
        self.fired_key = None    # 이미 쏜 목표값 — 같은 값으로는 다시 안 쏜다
        self.last_edit = 0.0     # 시각 칸을 마지막으로 만진 때
        self.hold_until = 0.0    # 결과 표시를 유지할 시각
        self.last_key = None

    def offset_ms(self):
        """보정값 + (있으면) 안전 마진."""
        v = float(self.var_corr.get())
        if self.var_margin is not None:
            v += float(self.var_margin.get())
        return v

    def time_vars(self):
        return (self.var_h, self.var_m, self.var_s, self.var_ms)


class App:
    def __init__(self, root):
        self.root = root
        root.title(f"정밀 클릭 매크로 — NTP 동기화  v{VERSION}")
        root.resizable(False, False)

        self.sync = None
        self.target_xy = None
        self.ui_queue = queue.Queue()
        self._last_corr_shown = None
        self._last_tune_sec = None

        now = time.localtime()
        self.main = Slot("목표", (10, 0, 0), verbose=True, has_margin=True)
        self.test = Slot("시험", (now.tm_hour, now.tm_min, 0), verbose=False)
        self.slots = (self.main, self.test)

        self._build()
        for slot in self.slots:
            for v in slot.time_vars():
                v.trace_add("write", lambda *_, s=slot: self._mark_edit(s))
        self._tick()
        self._start_hotkey_thread()

    # ── 스레드 간 전달 ───────────────────────────────────────

    def post(self, fn):
        """워커 스레드에서 UI 작업을 예약한다. 여기서 tkinter 를 직접 부르지 않는다."""
        self.ui_queue.put(fn)

    def _drain_queue(self):
        while True:
            try:
                fn = self.ui_queue.get_nowait()
            except queue.Empty:
                return
            try:
                fn()
            except Exception as e:
                self.log(f"UI 처리 오류: {type(e).__name__}: {e}")

    def _mark_edit(self, slot):
        slot.last_edit = time.time()

    # ── 레이아웃 ─────────────────────────────────────────────

    def _build(self):
        pad = dict(padx=10, pady=6)

        # 1. 서버시간
        clk = ttk.LabelFrame(self.root, text="추정 서버시간 (표준시)")
        clk.grid(row=0, column=0, sticky="ew", **pad)
        self.lbl_server = tk.Label(clk, text="— 동기화 필요 —",
                                   font=("Consolas", 30, "bold"))
        self.lbl_server.pack(padx=14, pady=(10, 0))
        self.lbl_sub = tk.Label(clk, text="", font=("Consolas", 9), fg="#666")
        self.lbl_sub.pack(padx=14, pady=(0, 8))

        row = ttk.Frame(clk); row.pack(fill="x", padx=10, pady=(0, 8))
        self.btn_sync = ttk.Button(row, text="지금 동기화", command=self.do_sync)
        self.btn_sync.pack(side="left")
        tk.Label(row, text="클릭 10분 전쯤 눌러주세요 — 오래될수록 시계가 밀립니다",
                 font=("맑은 고딕", 8), fg="#666").pack(side="left", padx=10)
        self.lbl_sync = tk.Label(clk, text="아직 동기화하지 않았습니다.",
                                 font=("Consolas", 9), fg="#666", justify="left")
        self.lbl_sync.pack(fill="x", padx=10, pady=(0, 8))

        # 2. 좌표 (두 칸이 공유한다 — 어차피 같은 버튼을 누른다)
        pos = ttk.LabelFrame(self.root, text="클릭 좌표")
        pos.grid(row=1, column=0, sticky="ew", **pad)
        row = ttk.Frame(pos); row.pack(fill="x", padx=10, pady=8)
        self.lbl_xy = tk.Label(row, text="미지정", font=("Consolas", 13, "bold"), width=14)
        self.lbl_xy.pack(side="left")
        ttk.Button(row, text="F2 로 현재 위치 지정",
                   command=self.capture_now).pack(side="left", padx=4)
        ttk.Button(row, text="3초 후 지정",
                   command=self.capture_delayed).pack(side="left", padx=4)
        tk.Label(pos, text="마우스를 원하는 곳에 두고 F2 를 누르세요. 버튼을 누르면 마우스가 "
                          "버튼으로 이동하므로 F2 사용을 권장합니다.",
                 font=("맑은 고딕", 8), fg="#666", wraplength=440,
                 anchor="w", justify="left").pack(fill="x", padx=10, pady=(0, 8))

        # 3. 목표 시각
        tgt = ttk.LabelFrame(self.root, text="목표 시각")
        tgt.grid(row=2, column=0, sticky="ew", **pad)
        self._time_row(tgt, self.main)          # 시/분/초/ms 만 가운데

        r = ttk.Frame(tgt); r.pack(pady=(0, 0))          # 가운데
        tk.Label(r, text="보정값").pack(side="left")
        ttk.Entry(r, textvariable=self.main.var_corr, width=7,
                  font=("Consolas", 13), justify="center").pack(side="left", padx=(5, 3))
        tk.Label(r, text="ms   +   안전 마진").pack(side="left")
        ttk.Entry(r, textvariable=self.main.var_margin, width=7,
                  font=("Consolas", 13), justify="center").pack(side="left", padx=(5, 3))
        tk.Label(r, text="ms").pack(side="left")

        # 파란 문구는 위 행에 바로 붙인다 — 방금 입력한 값의 결과이기 때문
        self.lbl_effective = tk.Label(tgt, text="", font=("맑은 고딕", 9), fg="#05a")
        self.lbl_effective.pack(pady=(1, 0))

        # T− 는 매초 쳐다보는 값이라 조작부 가까이, 회색 설명은 각주로 맨 아래
        self.main.lbl = tk.Label(tgt, text="", font=("Consolas", 15, "bold"), fg="#888")
        self.main.lbl.pack(pady=(8, 6))

        tk.Label(tgt, text="보정값은 수동 보정 테스트에서 나온 결과를 사용하세요. "
                          "안전 마진은 일부러 늦추는 양이고, 일찍 누르면 거부되므로 "
                          "늦는 쪽이 안전합니다.",
                 font=("맑은 고딕", 8), fg="#888", anchor="w",
                 wraplength=440, justify="left").pack(fill="x", padx=10, pady=(0, 8))

        # 4. 수동 보정 테스트
        tst = ttk.LabelFrame(self.root, text="수동 보정 테스트")
        tst.grid(row=3, column=0, sticky="ew", **pad)
        self._time_row(tst, self.test)          # 시/분/초/ms 만 가운데

        # 시각 → 남은 시간 → 조작 순으로 읽히도록 T− 를 위로 올린다
        self.test.lbl = tk.Label(tst, text="", font=("Consolas", 15, "bold"), fg="#888")
        self.test.lbl.pack(pady=(2, 8))

        r = ttk.Frame(tst); r.pack(fill="x", padx=10, pady=(0, 2))
        ttk.Button(r, text="다음 00s / 30s", width=15,
                   command=lambda: self.next_grid(self.test)).pack(side="left", padx=(0, 10))
        tk.Label(r, text="보정값").pack(side="left")
        ttk.Entry(r, textvariable=self.test.var_corr, width=7,
                  font=("Consolas", 13), justify="center").pack(side="left", padx=(4, 2))
        tk.Label(r, text="ms   조정폭").pack(side="left")
        self.var_step = tk.StringVar(value="25")
        ttk.Entry(r, textvariable=self.var_step, width=6,
                  font=("Consolas", 12), justify="center").pack(side="left", padx=(4, 2))
        tk.Label(r, text="ms").pack(side="left")

        r = ttk.Frame(tst); r.pack(fill="x", padx=10, pady=(2, 4))
        tk.Label(r, text="팝업의 초를 보고 →").pack(side="left", padx=(0, 8))
        self.btn_early = ttk.Button(r, text="이른 초", width=16,
                                    command=lambda: self.tune(+1))
        self.btn_early.pack(side="left", padx=3)
        self.btn_ontime = ttk.Button(r, text="목표 초", width=16,
                                     command=lambda: self.tune(-1))
        self.btn_ontime.pack(side="left", padx=3)

        # 판정 기록은 보정 작업지 성격이라 이 박스 안에 둔다.
        self.txt = tk.Text(tst, height=LOG_MIN_LINES, width=52, font=("Consolas", 9),
                           state="disabled", wrap="word", relief="solid", bd=1)
        self.txt.pack(fill="x", padx=10, pady=(6, 4))

        tk.Label(tst, text="'이른 초'면 보정값이 조정폭만큼 늘고, '목표 초'면 줄어듭니다. "
                          "안정적으로 목표 초가 나오는 값을 찾은 뒤, 안전하게 50 정도를 "
                          "더해 위 칸의 보정값에 넣으세요.",
                 font=("맑은 고딕", 8), fg="#666", wraplength=440,
                 anchor="w", justify="left").pack(fill="x", padx=10, pady=(2, 8))

        # 5. 전역 상태 — 어느 칸에도 속하지 않는 메시지(동기화 실패, 클릭 예외)가
        #    사라지지 않도록 한 줄만 남긴다. 빈 문자열로 두면 행이 접혀 보이지
        #    않으므로 초기 문구를 넣고 구분선을 붙인다.
        ttk.Separator(self.root, orient="horizontal").grid(
            row=4, column=0, sticky="ew", padx=10)
        self.lbl_status = tk.Label(self.root, text="대기 중", font=("맑은 고딕", 9),
                                   fg="#666", anchor="w")
        self.lbl_status.grid(row=5, column=0, sticky="ew", padx=16, pady=(5, 9))

    def _time_row(self, parent, slot):
        """시/분/초/ms 를 가운데 정렬해 배치한다."""
        row = ttk.Frame(parent); row.pack(pady=(10, 4))

        def box(var, to, fmt, width, suffix):
            ttk.Spinbox(row, textvariable=var, from_=0, to=to, width=width,
                        font=("Consolas", 15), justify="center",
                        wrap=True, format=fmt).pack(side="left")
            tk.Label(row, text=suffix, font=("맑은 고딕", 10)).pack(side="left", padx=(3, 9))

        box(slot.var_h,  23,  "%02.0f", 3, "시")
        box(slot.var_m,  59,  "%02.0f", 3, "분")
        box(slot.var_s,  59,  "%02.0f", 3, "초")
        box(slot.var_ms, 999, "%03.0f", 4, "ms")

    # ── 기록 ─────────────────────────────────────────────────

    def log(self, msg, err=False):
        """전역 상태 한 줄. 동기화 실패·클릭 예외처럼 칸에 속하지 않는 메시지용."""
        self.lbl_status.config(text=msg, fg="#c33" if err else "#666")

    def tlog(self, msg):
        """수동 보정 판정 기록. 값이 꼬였을 때 어디서 갈렸는지만 보면 된다."""
        self.txt.configure(state="normal")
        self.txt.insert("end", msg + "\n")
        # 줄이 늘면 칸도 같이 키운다 — 스크롤로 밀려 올라가면 확인이 어렵다.
        n = int(self.txt.index("end-1c").split(".")[0])
        self.txt.configure(height=min(max(LOG_MIN_LINES, n), LOG_MAX_LINES))
        self.txt.see("end")
        self.txt.configure(state="disabled")

    # ── 주기 갱신 ────────────────────────────────────────────

    def _tick(self):
        self._drain_queue()
        if self.sync:
            now = self.sync.now()
            lt = time.localtime(now)
            self.lbl_server.config(
                text=f"{lt.tm_hour:02d}:{lt.tm_min:02d}:{lt.tm_sec:02d}."
                     f"{int((now % 1) * 1000):03d}", fg="#0a5")
            coast = self.sync.coasted_s()
            base = (f"내 PC 시계 대비 {self.sync.offset_s*1000:+.1f} ms   |   "
                    f"동기화 후 {coast/60:.1f}분 경과 · 드리프트 "
                    f"{coast * DRIFT_PPM / 1000.0:+.1f} ms")
            if coast > STALE_SYNC_S:
                self.lbl_sub.config(text=base + "   ⚠ 다시 동기화하세요", fg="#c33")
            else:
                self.lbl_sub.config(text=base, fg="#666")
            for slot in self.slots:
                self._tick_slot(slot)
        self._refresh_labels()
        self.root.after(16, self._tick)

    def _refresh_labels(self):
        cur = (self.main.var_corr.get(), self.main.var_margin.get())
        if cur != self._last_corr_shown:
            self._last_corr_shown = cur
            try:
                corr = float(cur[0])
                margin = float(cur[1])
            except ValueError:
                self.lbl_effective.config(text="보정값과 마진을 숫자로 입력하세요", fg="#c33")
            else:
                v = corr + margin
                if v > 0:
                    tail = f"설정 시각보다 {v:.0f}ms 느리게 클릭"
                elif v < 0:
                    tail = f"설정 시각보다 {-v:.0f}ms 빠르게 클릭"
                else:
                    tail = "설정 시각에 그대로 클릭"
                self.lbl_effective.config(
                    text=f"보정 {corr:+.0f} + 마진 {margin:+.0f}  →  {tail}", fg="#05a")

        # 시험 칸 버튼에 이번 목표의 실제 초를 박아둔다. 목표가 :30 인데
        # 버튼이 59/00 이라고 적혀 있으면 반대로 누르게 된다.
        sec = self.test.var_s.get()
        if sec != self._last_tune_sec:
            self._last_tune_sec = sec
            try:
                s = int(sec)
            except ValueError:
                return
            self.btn_early.config(text=f"{(s - 1) % 60:02d}초 — 일렀음")
            self.btn_ontime.config(text=f"{s:02d}초 — 도달")

    # ── 예약 한 칸의 상태 갱신 및 발사 판단 ──────────────────

    def _slot_fire_at(self, slot):
        """이 칸이 실제로 클릭할 표준시 시각.

        날짜를 넘길지는 '목표 시각'이 아니라 '실제 클릭 시각'으로 판단해야 한다.
        마진이 +50ms 면 목표가 지난 뒤에도 50ms 동안은 아직 쏘기 전인데,
        목표 기준으로 넘겨버리면 대기 중이던 클릭이 취소된다.
        """
        hh, mm = int(slot.var_h.get()), int(slot.var_m.get())
        ss, ms = int(slot.var_s.get()), int(slot.var_ms.get())
        if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59 and 0 <= ms <= 999):
            raise ValueError("범위 초과")
        now = self.sync.now()
        lt = time.localtime(now)
        fire_at = (time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday,
                                hh, mm, ss, 0, 0, -1))
                   + ms / 1000 + slot.offset_ms() / 1000.0)
        if fire_at <= now:                    # 클릭 시각까지 지났으면 다음 날로
            fire_at += 86400
        return fire_at

    def _tick_slot(self, slot):
        wall = time.time()
        try:
            fire_at = self._slot_fire_at(slot)
        except ValueError:
            slot.lbl.config(text="입력 확인", fg="#c33")
            slot.last_key = None
            return

        key = round(fire_at, 3)
        if key != slot.last_key:
            # 하루가 넘어간 것과 사용자가 값을 바꾼 것을 구별한다. 전자라면
            # 이미 쏜 칸이 내일 저 혼자 다시 쏘는 일이 없어야 한다.
            rolled = (slot.last_key is not None
                      and abs(key - slot.last_key - 86400) < 0.05)
            slot.last_key = key
            if rolled:
                slot.fired_key = key
            else:                             # 사용자가 설정을 바꾼 경우
                slot.last_edit = wall
                slot.fired_key = None
                if slot.abort is not None:    # 예약돼 있던 클릭은 취소
                    slot.abort.set()
                    slot.abort = None

        if wall < slot.hold_until:            # 직전 결과를 잠시 유지
            return

        remain = fire_at - self.sync.now()

        if slot.fired_key != key and slot.abort is None and remain <= SPAWN_LEAD_S:
            reason = None
            if remain < MIN_ARM_LEAD_S:
                reason = "너무 임박 — 발사 안 함"
            elif wall - slot.last_edit < SETTLE_S:
                reason = "입력 확정 대기"
            elif not self.target_xy:
                reason = "좌표 미지정"
            if reason:
                slot.lbl.config(text=f"T−{remain:7.3f}s   {reason}", fg="#c60")
                return
            slot.abort = threading.Event()
            slot.fired_key = key
            slot.thread = threading.Thread(
                target=self._fire_worker,
                args=(slot, fire_at, self.target_xy, slot.abort), daemon=True)
            slot.thread.start()
            if slot.verbose:
                self.log(f"클릭 준비 — "
                         f"{time.strftime('%H:%M:%S', time.localtime(fire_at))}"
                         f".{int((fire_at % 1) * 1000):03d}")

        if slot.abort is not None:
            slot.lbl.config(text=f"T−{remain:7.3f}s   클릭 대기", fg="#c62828")
        elif slot.fired_key == key:
            slot.lbl.config(text="완료 — 시각을 바꾸면 다시 예약됩니다", fg="#0a5")
        elif remain >= 3600:
            h, m = divmod(int(remain) // 60, 60)
            slot.lbl.config(text=f"T−{h}시간 {m:02d}분", fg="#888")
        else:
            slot.lbl.config(text=f"T−{remain:7.3f}s", fg="#888")

    # ── 클릭 ─────────────────────────────────────────────────

    def _fire_worker(self, slot, fire_at, xy, abort):
        """워커 스레드. tkinter 위젯/변수에 절대 직접 접근하지 않는다.
        네트워크도 건드리지 않는다 — 미리 받아둔 동기화를 단조 시계로 민다."""
        kernel32.SetThreadPriority(kernel32.GetCurrentThread(),
                                   THREAD_PRIORITY_TIME_CRITICAL)
        winmm.timeBeginPeriod(1)
        try:
            # T−500ms: 마우스 미리 이동 (이동 시간을 클릭 경로에서 뺀다)
            if not precise_wait_until(self.sync, fire_at - 0.5, abort):
                return
            set_cursor_pos(*xy)
            if not precise_wait_until(self.sync, fire_at, abort):
                return
            t = self.sync.now()
            send_left_click()
            err = (t - fire_at) * 1000

            def report():
                slot.lbl.config(text=f"클릭 완료   {err:+.2f} ms", fg="#0a5")
                slot.hold_until = time.time() + 4.0
                # 시험 칸도 상태줄에는 남긴다 — '클릭이 실제로 나갔나'는
                # 판정 기록과 별개로 매번 확인하고 싶은 정보다.
                warn = "   ⚠ CPU 부하나 절전 설정을 확인하세요" if abs(err) > 5 else ""
                head = "클릭 완료" if slot.verbose else "시험 클릭 완료"
                self.log(f"{head} — 목표 대비 {err:+.2f} ms{warn}", err=bool(warn))
            self.post(report)
        except Exception as e:
            msg = f"[{slot.name}] 클릭 실패: {type(e).__name__}: {e}"
            self.post(lambda: self.log(msg, err=True))
        finally:
            winmm.timeEndPeriod(1)
            # 이미 다른 예약으로 갈아탄 뒤라면 건드리지 않는다.
            if slot.abort is abort:
                slot.abort = None

    # ── 수동 보정 ────────────────────────────────────────────

    def next_grid(self, slot):
        """시험 칸의 목표를 다음 :00 또는 :30 으로 옮긴다.

        서버 팝업은 초 단위만 알려주므로 경계를 :00/:30 에 두면 59→00 / 29→30
        으로 바뀌어 눈으로 구분하기 쉽다. 아무 초에나 두면 23→24 처럼 헷갈린다.
        """
        if not self.sync:
            self.log("먼저 NTP 동기화를 하세요.")
            return
        # 하한은 목표 시각이 아니라 '실제 클릭 시각'에 걸어야 한다. 보정값이
        # 음수면 그만큼 당겨져 예약이 성립하는 창을 놓칠 수 있다.
        t = self.sync.now() + GRID_LEAD_S - slot.offset_ms() / 1000.0
        t = -(-t // GRID_S) * GRID_S          # 다음 격자점으로 올림
        lt = time.localtime(t)
        slot.var_h.set(f"{lt.tm_hour:02d}")
        slot.var_m.set(f"{lt.tm_min:02d}")
        slot.var_s.set(f"{lt.tm_sec:02d}")
        slot.var_ms.set("000")
        prev = (lt.tm_sec - 1) % 60
        self.log(f"시험 목표 {lt.tm_hour:02d}:{lt.tm_min:02d}:{lt.tm_sec:02d} — "
                 f"팝업이 {prev:02d}초면 이른 것, {lt.tm_sec:02d}초면 도달")

    def tune(self, direction):
        """direction=+1 이면 더 늦게, -1 이면 더 일찍. 시험 칸의 보정값만 움직인다.

        기록에는 '이번 발사에 쓴 보정값 + 판정'만 남긴다. 값이 꼬였을 때
        어느 값에서 일렀고 어느 값에서 도달했는지만 보면 되기 때문이다.
        """
        try:
            step = float(self.var_step.get())
            corr = float(self.test.var_corr.get())
        except ValueError:
            self.log("조정폭과 보정값은 숫자로 입력하세요.")
            return
        self.tlog(f"보정값 {corr:.0f}ms, {'일렀음' if direction > 0 else '도달'}")
        self.test.var_corr.set(f"{corr + direction * abs(step):.0f}")

    # ── NTP ──────────────────────────────────────────────────

    def do_sync(self):
        self.btn_sync.config(state="disabled")
        self.lbl_sync.config(text="동기화 중…")
        self.log("NTP 동기화 중…")
        threading.Thread(target=self._sync_worker, daemon=True).start()

    def _sync_worker(self):
        try:
            res = synchronize()
        except Exception as e:
            emsg = f"동기화 실패: {type(e).__name__}: {e}"
            self.post(lambda: self.lbl_sync.config(text=emsg, fg="#c33"))
            self.post(lambda: self.btn_sync.config(state="normal"))
            self.post(lambda: self.log(emsg, err=True))
            return

        prev = self.sync
        self.sync = res

        def done():
            txt = (f"기준 서버 {res.source}   왕복 {res.rtt_s*1000:.1f} ms\n"
                   f"내 PC 시계는 표준시보다 {-res.offset_s*1000:+.1f} ms 어긋나 있습니다.")
            if prev:
                delta = (res.offset_s - prev.offset_s) * 1000
                elapsed = res.wall_at_sync - prev.wall_at_sync
                txt += f"\n직전 동기화 대비 {delta:+.1f} ms 변화 ({elapsed:.0f}초 경과)"
            self.lbl_sync.config(text=txt, fg="#333")
            self.btn_sync.config(state="normal")
            self.log(f"동기화 완료 — {res.source}, 왕복 {res.rtt_s*1000:.1f} ms")
        self.post(done)

    # ── 좌표 ─────────────────────────────────────────────────

    def _set_xy(self, xy):
        self.target_xy = xy
        self.lbl_xy.config(text=f"({xy[0]}, {xy[1]})", fg="#05a")
        self.log(f"좌표 지정 ({xy[0]}, {xy[1]})")

    def capture_now(self):
        self._set_xy(get_cursor_pos())

    def capture_delayed(self):
        def run(n=3):
            if n:
                self.lbl_xy.config(text=f"{n}…", fg="#c60")
                self.root.after(1000, lambda: run(n - 1))
            else:
                self._set_xy(get_cursor_pos())
        run()

    def _start_hotkey_thread(self):
        """F2 전역 감지. 메시지 루프 없이 GetAsyncKeyState 폴링으로 처리한다."""
        def loop():
            was_down = False
            while True:
                down = bool(user32.GetAsyncKeyState(VK_F2) & 0x8000)
                if down and not was_down:
                    xy = get_cursor_pos()
                    self.post(lambda p=xy: self._set_xy(p))
                was_down = down
                time.sleep(0.03)
        threading.Thread(target=loop, daemon=True).start()


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
