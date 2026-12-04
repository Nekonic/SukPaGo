"""마이크 → 인식 → 문장 정리 → 번역 → 음성. 각 단계는 자기 스레드에서 돌고 결과는 events 큐로 UI에 보낸다."""

from __future__ import annotations

import queue
import sys
from concurrent.futures import ThreadPoolExecutor
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np

from .asr.base import Recognizer
from .asr.mic import classify, level
from .languages import TARGET_ORDER
from .text.assembler import SentenceAssembler
from .text.clauses import ClauseCommitter
from .text.glossary import Glossary

if TYPE_CHECKING:
    from .asr.mic import Mic
    from .audio import Player
    from .config import Settings
    from .phrases import Phrase
    from .tts.base import Speaker

TICK_S = 0.1
LEVEL_EVERY_S = 0.2
DEAD_MIC_S = 3.0  # 이만큼 계속 완전한 0만 들어오면 마이크 권한·장치 문제로 본다

if sys.platform == "darwin":
    DEAD_MIC_HINT = ("마이크 소리가 전혀 들어오지 않습니다. 시스템 설정 → 개인정보 보호 및 보안 → 마이크에서 "
                     "이 프로그램을 실행한 앱(터미널, PyCharm 등)을 켜고 다시 실행하세요.")
elif sys.platform == "win32":
    DEAD_MIC_HINT = ("마이크 소리가 전혀 들어오지 않습니다. 설정 → 개인 정보 → 마이크에서 "
                     "'데스크톱 앱이 마이크에 액세스하도록 허용'을 켜고, 기본 녹음 장치를 확인하세요.")
else:
    DEAD_MIC_HINT = "마이크 소리가 전혀 들어오지 않습니다. 마이크 권한과 기본 녹음 장치를 확인하세요."
DELAY_AT = 3
_STOP = object()


@dataclass(frozen=True)
class Partial:
    text: str


@dataclass(frozen=True)
class Final:
    seq: int
    ko: str
    source: str  # "live" | "text"


@dataclass(frozen=True)
class Translation:
    seq: int
    lang: str
    text: str
    engine: str
    fell_back: bool
    reason: str | None


@dataclass(frozen=True)
class Status:
    kind: str  # "mic_error" | "fallback" | "quota" | "tts_error" | "audio_error" | "delay" | "info"
    message: str


@dataclass(frozen=True)
class MicLevel:
    dbfs: float
    state: str  # asr.mic.classify 결과: "ok" | "quiet" | "silent" | "loud"


def _default_audio_path(phrase: Phrase, lang: str) -> Path:
    from .phrases import audio_path

    return audio_path(phrase, lang)


class Pipeline:
    def __init__(self, *, recognizer_factory: Callable[[], Recognizer], router: Any,
                 speaker: Speaker, player: Player,
                 mic_factory: Callable[[str | None, Callable[[np.ndarray], None]], Mic],
                 settings: Settings, glossary: Glossary,
                 clock: Callable[[], float] = time.monotonic,
                 audio_path: Callable[[Phrase, str], Path] | None = None) -> None:
        self._recognizer_factory = recognizer_factory
        self._router = router
        self._speaker = speaker
        self._player = player
        self._mic_factory = mic_factory
        self._settings = settings
        self._glossary = Glossary(glossary.rules)  # 화면이 고치는 객체와 분리(set_glossary로만 바뀜)
        self._clock = clock
        self._audio_path = audio_path or _default_audio_path

        self.events: queue.Queue = queue.Queue()
        self._lock = threading.Lock()
        self._seq = 0
        self._quota_told = False
        self._delayed = False
        self._closed = False

        self._mic: Mic | None = None
        self._audio_q: queue.Queue | None = None
        self._asr_thread: threading.Thread | None = None
        self._assembler: SentenceAssembler | None = None

        # 켜진 언어를 동시에 번역한다(MyMemory 요청이 언어당 약 1초라 차례로 하면 2초 목표를 넘음).
        self._lang_pool = ThreadPoolExecutor(max_workers=len(TARGET_ORDER), thread_name_prefix="pipeline-lang")
        self._trans_q: queue.Queue = queue.Queue()
        self._speech_q: queue.Queue = queue.Queue()
        self._trans_thread = threading.Thread(target=self._translate_loop, name="pipeline-translate",
                                              daemon=True)
        self._speech_thread = threading.Thread(target=self._speech_loop, name="pipeline-speech",
                                               daemon=True)
        self._trans_thread.start()
        self._speech_thread.start()

    # ---- 설정 ----

    def _langs(self) -> list[str]:
        with self._lock:
            on = set(self._settings.langs)
        return [lang for lang in TARGET_ORDER if lang in on]

    def _online(self) -> bool:
        with self._lock:
            return bool(self._settings.online)

    def set_langs(self, langs: list[str]) -> None:
        with self._lock:
            self._settings.langs = [lang for lang in TARGET_ORDER if lang in set(langs)]

    def set_online(self, online: bool) -> None:
        with self._lock:
            self._settings.online = bool(online)

    def set_glossary(self, g: Glossary) -> None:
        g = Glossary(g.rules)  # 화면이 같은 객체를 고쳐도 인식 스레드가 쓰는 규칙이 중간에 바뀌지 않게 복사
        with self._lock:
            self._glossary = g
            if self._assembler is not None:
                self._assembler.glossary = g

    # ---- 실시간 ----

    @property
    def live(self) -> bool:
        return self._asr_thread is not None and self._asr_thread.is_alive()

    def start_live(self) -> None:
        if self.live or self._closed:
            return
        try:
            recognizer = self._recognizer_factory()
        except Exception as e:
            self._emit(Status("mic_error", f"음성 인식을 시작하지 못했습니다: {e}"))
            return
        audio_q: queue.Queue = queue.Queue()
        try:
            mic = self._mic_factory(None, audio_q.put)
            mic.start()
        except Exception as e:
            self._emit(Status("mic_error", f"마이크를 열지 못했습니다: {e}"))
            return
        with self._lock:
            self._assembler = SentenceAssembler(self._glossary)
        self._mic, self._audio_q = mic, audio_q
        self._asr_thread = threading.Thread(target=self._asr_loop, args=(recognizer, audio_q),
                                            name="pipeline-asr", daemon=True)
        self._asr_thread.start()

    def stop_live(self, timeout: float = 5.0) -> None:
        mic, audio_q, thread = self._mic, self._audio_q, self._asr_thread
        self._mic = self._audio_q = None
        if mic is not None:
            try:
                mic.stop()
            except Exception:
                pass
        if audio_q is not None:
            audio_q.put(_STOP)
        if thread is not None:
            thread.join(timeout)
        self._asr_thread = None

    def _asr_loop(self, recognizer: Recognizer, audio_q: queue.Queue) -> None:
        try:
            self._asr_run(recognizer, audio_q)
        except Exception as e:
            # 인식 중 오류: 알리고, 이 실행의 마이크를 닫아 다시 시작할 수 있게 한다.
            self._emit(Status("mic_error", f"음성 인식이 멈췄습니다: {e}"))
            if self._audio_q is audio_q:
                mic, self._mic, self._audio_q = self._mic, None, None
                if mic is not None:
                    try:
                        mic.stop()
                    except Exception:
                        pass

    def _asr_run(self, recognizer: Recognizer, audio_q: queue.Queue) -> None:
        assembler = self._assembler
        assert assembler is not None
        # 용어 고치기는 조각을 합친 뒤 assembler가 한 번만 한다. 절은 고칠 낱말 한가운데서 자르지 않는다.
        clauses = ClauseCommitter(protect=lambda t: assembler.glossary.wrong_spans(t))
        last_partial = ""
        last_tick = self._clock()
        last_level = None
        dead_since = None   # 완전한 0이 들어오기 시작한 시각
        dead_warned = False

        def handle(events) -> None:
            nonlocal last_partial
            for ev in events:
                if ev.kind == "partial":
                    if ev.text and ev.text != last_partial:
                        last_partial = ev.text
                        self._emit(Partial(ev.text))
                        assembler.still_talking(self._clock())
                        early = clauses.partial(ev.text)  # 말하는 도중 먼저 번역
                        if not early and assembler.waiting_for_cut:
                            head = clauses.take_head()  # 끊긴 앞 조각에 이어지는 첫 어절
                            early = [head] if head else []
                        for clause in early:
                            self._finals(assembler.feed_now(clause), "live")
                elif ev.kind == "final":
                    last_partial = ""
                    rest = clauses.final(ev.text)
                    if rest:
                        self._finals(assembler.feed(rest, self._clock(), cut=getattr(ev, "forced", False)), "live")

        while not self._closed:
            try:
                item = audio_q.get(timeout=TICK_S)
            except queue.Empty:
                item = None
            if item is _STOP:
                break
            if item is not None:
                now = self._clock()
                # 권한이 없으면 macOS·Windows는 오류 없이 0만 보낸다. 조용한 교실(작지만 0은 아님)과 구분된다.
                if not np.any(item):
                    dead_since = now if dead_since is None else dead_since
                    if not dead_warned and now - dead_since >= DEAD_MIC_S:
                        dead_warned = True
                        self._emit(Status("mic_error", DEAD_MIC_HINT))
                else:
                    dead_since = None
                    if dead_warned:
                        dead_warned = False
                        self._emit(Status("info", ""))
                if last_level is None or now - last_level >= LEVEL_EVERY_S:
                    last_level = now
                    dbfs, clip = level(item)
                    self._emit(MicLevel(dbfs, classify(dbfs, clip)))
                handle(recognizer.accept(item))
            now = self._clock()
            if item is None or now - last_tick >= TICK_S:
                last_tick = now
                self._finals(assembler.tick(now), "live")
        if self._closed:
            return
        # 멈춤: 남은 오디오와 조각까지 확정한다.
        while True:
            try:
                item = audio_q.get_nowait()
            except queue.Empty:
                break
            if item is not _STOP:
                handle(recognizer.accept(item))
        handle(recognizer.finish())
        self._finals(assembler.flush(), "live")

    # ---- 번역 ----

    def _finals(self, sentences: list[str], source: str) -> None:
        for s in sentences:
            self._final(s, source)

    def _final(self, ko: str, source: str) -> int:
        with self._lock:
            self._seq += 1
            seq = self._seq
        self._emit(Final(seq, ko, source))
        self._trans_q.put((seq, ko, source))
        if self._trans_q.qsize() >= DELAY_AT and not self._delayed:
            self._delayed = True
            self._emit(Status("delay", "번역 지연"))
        return seq

    def _translate_loop(self) -> None:
        while not self._closed:
            item = self._trans_q.get()
            if item is _STOP or self._closed:
                return
            seq, ko, source = item
            online = self._online()
            fallback_reason: str | None = None
            langs = self._langs()
            for lang, r in self._translate_all(ko, langs, online):  # 정해진 순서로 낸다
                if isinstance(r, Exception):
                    self._emit(Status("info", f"번역하지 못했습니다({lang}): {r}"))
                    continue
                reason = getattr(r, "reason", None)
                self._emit(Translation(seq, lang, r.text, r.engine, r.fell_back, reason))
                if reason == "quota":
                    if not self._quota_told:
                        self._quota_told = True
                        self._emit(Status("quota", "오늘 번역 한도 초과"))
                elif r.fell_back and fallback_reason is None:
                    fallback_reason = reason or "error"
            if fallback_reason is not None:
                self._emit(Status("fallback", f"오프라인으로 전환됨 ({fallback_reason})"))
            if self._trans_q.empty():
                self._delayed = False

    def _translate_all(self, ko: str, langs: list[str], online: bool) -> list[tuple[str, Any]]:
        """켜진 언어의 (언어, 결과 또는 예외) 목록. 온라인은 언어별로 동시에, 오프라인은 한 번에 묶어 번역한다."""
        many = getattr(self._router, "translate_offline_many", None)
        quota = bool(getattr(self._router, "quota_exceeded", False))
        if many is not None and langs and (not online or quota):
            # 오프라인 모드, 또는 오늘 한도를 넘겨 어차피 오프라인으로 갈 때는 한 번에 묶는다.
            kw = {"fell_back": True, "reason": "quota"} if online else {}
            try:
                results = many(ko, langs, **kw)
                return [(lang, results[lang]) for lang in langs]
            except Exception as e:
                return [(lang, e) for lang in langs]
        futures = [self._lang_pool.submit(self._router.translate, ko, lang, online=online)
                   for lang in langs]
        out: list[tuple[str, Any]] = []
        for lang, fut in zip(langs, futures):
            try:
                out.append((lang, fut.result()))
            except Exception as e:
                out.append((lang, e))
        return out

    # ---- 음성 ----

    def play_phrase(self, phrase: Phrase) -> None:
        self._speech_q.put(lambda: self._play_phrase_now(phrase))

    def _speech_loop(self) -> None:
        while not self._closed:
            job = self._speech_q.get()
            if job is _STOP or self._closed:
                return
            try:
                job()
            except Exception as e:
                self._emit(Status("info", f"음성 처리 오류: {e}"))

    def _synth(self, text: str, lang: str) -> bytes | None:
        try:
            return self._speaker.synth(text, lang)
        except Exception as e:
            self._emit(Status("tts_error", f"음성을 만들지 못했습니다: {e}"))
            return None

    def _play(self, fn: Callable[[], None]) -> None:
        try:
            fn()
        except Exception as e:
            self._emit(Status("audio_error", f"소리를 재생하지 못했습니다: {e}"))

    def _play_phrase_now(self, phrase: Phrase) -> None:
        online = self._online()
        items: list[Path | bytes] = []
        for lang in self._langs():
            path = Path(self._audio_path(phrase, lang))
            if path.is_file():
                items.append(path)
            elif online and phrase.texts.get(lang):
                clip = self._synth(phrase.texts[lang], lang)
                if clip is not None:
                    items.append(clip)
        if not items:
            return
        if all(isinstance(i, Path) for i in items):
            self._play(lambda: self._player.play_files(items))
            return
        clips: list[bytes] = []
        for i in items:
            if isinstance(i, Path):
                try:
                    clips.append(i.read_bytes())
                except OSError as e:
                    self._emit(Status("audio_error", f"음성 파일을 읽지 못했습니다: {e}"))
            else:
                clips.append(i)
        if clips:
            self._play(lambda: self._player.play(clips))

    # ---- 공통 ----

    def _emit(self, ev: object) -> None:
        self.events.put(ev)

    def shutdown(self) -> None:
        if self._closed:
            return
        self.stop_live(timeout=0.5)
        self._closed = True
        self._trans_q.put(_STOP)
        self._speech_q.put(_STOP)
        try:
            self._player.stop()
        except Exception:
            pass
        for t in (self._trans_thread, self._speech_thread):
            t.join(0.5)
        self._lang_pool.shutdown(wait=False, cancel_futures=True)
