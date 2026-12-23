"""I2S-микрофон (SPH0645, INMP441 и подобные): уровень шума в дБА.

Звук пишет `arecord` (ALSA, карта I2S, которую даёт оверлей adau7002-simple) в фоновом
потоке, без лишних зависимостей: нужен только numpy (на хосте системный пакет python3-numpy).

Расчёт для каждого блока 125 мс (постоянная «быстро», Fast):
1. берём канал микрофона (SEL на GND -> левый, channel 0), отсчёты int32 -> доли полной шкалы;
2. убираем постоянную составляющую (у MEMS-микрофонов она заметная);
3. БПФ, мощность по частотам умножается на квадрат АЧХ фильтра A (IEC 61672) — так получается
   взвешенный по A средний квадрат без IIR-фильтра (scipy на хосте нет);
4. уровень в дБ относительно полной шкалы синуса (дБFS), затем в дБ SPL по чувствительности
   микрофона: у SPH0645 и INMP441 −26 дБFS при 94 дБ SPL (1 кГц). Поправка calibration_offset_db
   подбирается по эталонному шумомеру.

read() отдаёт за последние window_seconds (не больше, чем с прошлого чтения):
- noise_laeq_db — эквивалентный уровень LAeq (энергетическое среднее блоков);
- noise_lamax_db — максимальный уровень LAFmax (самый громкий блок).
Если микрофон присылает одни нули (не подключён, нет тактов или питания), read() сообщает
об ошибке: такой «звук» означает неисправность, а не тишину.

Результат бытового микрофона без калибровки приблизительный и не заменяет измерений
шумомером класса 1 или 2 по методике.
"""
import collections
import logging
import math
import subprocess
import threading
import time

try:
    import numpy as np
except ImportError:
    np = None

from .base import Sensor, SensorError

log = logging.getLogger("spa")

_BLOCK_SECONDS = 0.125  # постоянная времени «быстро» (Fast)


def a_weighting_power(freqs):
    """Квадрат АЧХ фильтра A (IEC 61672-1) на частотах freqs, нормированный к 1 на 1 кГц."""
    f2 = freqs ** 2
    ra = (12194.0 ** 2 * f2 ** 2) / (
        (f2 + 20.6 ** 2)
        * np.sqrt((f2 + 107.7 ** 2) * (f2 + 737.9 ** 2))
        * (f2 + 12194.0 ** 2)
    )
    # +2,00 дБ: нормировка, чтобы на 1 кГц усиление было 0 дБ.
    return (ra * 10 ** (2.0 / 20)) ** 2


class I2SMicSensor(Sensor):
    def __init__(self, cfg: dict):
        self.name = cfg["name"]
        self.device = cfg.get("device", "hw:CARD=adau7002,DEV=0")
        self.channel = int(cfg.get("channel", 0))
        self.rate = int(cfg.get("rate", 48000))
        self.sensitivity_dbfs = float(cfg.get("sensitivity_dbfs", -26.0))
        self.offset_db = float(cfg.get("calibration_offset_db", 0.0))
        self.window = float(cfg.get("window_seconds", 10))
        if self.channel not in (0, 1):
            raise ValueError(f"{self.name}: channel must be 0 or 1")

        self._lock = threading.Lock()
        # (время, уровень дБА) последних блоков; блоки одни нули -> уровень None.
        self._blocks = collections.deque(maxlen=int(60 / _BLOCK_SECONDS))
        self._last_read = 0.0
        self._error = None
        self._silent = None  # True, пока микрофон шлёт одни нули (для лога смены состояния)
        self._proc = None
        self._stop = threading.Event()
        if np is None:
            self._error = "numpy not installed"
            return
        self._block_frames = int(self.rate * _BLOCK_SECONDS)
        freqs = np.fft.rfftfreq(self._block_frames, 1 / self.rate)
        weights = a_weighting_power(freqs)
        weights[0] = 0.0  # постоянная составляющая не звук
        # Двусторонний спектр: все бины, кроме 0 и Найквиста, считаются дважды (теорема Парсеваля).
        weights[1:-1] *= 2
        self._weights = weights / self._block_frames ** 2
        self._thread = threading.Thread(target=self._run, name=f"mic-{self.name}", daemon=True)
        self._thread.start()

    # --- запись ---

    def _run(self):
        frame_bytes = 8  # 2 канала x int32
        block_bytes = self._block_frames * frame_bytes
        cmd = ["arecord", "-q", "-D", self.device, "-c", "2", "-r", str(self.rate), "-f", "S32_LE", "-t", "raw"]
        while not self._stop.is_set():
            try:
                self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            except OSError as exc:
                self._set_error(f"cannot start arecord: {exc}")
                log.warning("%s: cannot start arecord: %s", self.name, exc)
                self._stop.wait(10)
                continue
            log.info("%s: capturing from %s, %d Hz, channel %d", self.name, self.device, self.rate, self.channel)
            while not self._stop.is_set():
                data = self._proc.stdout.read(block_bytes)
                if len(data) < block_bytes:
                    break
                self._process(data)
            err = self._proc.stderr.read().decode(errors="replace").strip() if self._proc.poll() is not None else ""
            self._proc.kill()
            self._proc.wait()
            if not self._stop.is_set():
                self._set_error(f"arecord stopped: {err or 'no data'}")
                log.warning("%s: arecord stopped (%s), restarting in 10 s", self.name, err or "no data")
                self._stop.wait(10)

    def _set_error(self, message):
        with self._lock:
            self._error = message

    def _process(self, data: bytes):
        samples = np.frombuffer(data, dtype="<i4").reshape(-1, 2)[:, self.channel]
        silent = not samples.any()
        if silent != self._silent:
            # В лог только смену состояния, а не каждый блок (их 8 в секунду).
            if silent:
                log.warning("%s: microphone sends only zeros (check power, BCLK/LRCL, DOUT)", self.name)
            elif self._silent is not None:
                log.info("%s: microphone signal restored", self.name)
            self._silent = silent
        if silent:
            level = None  # одни нули: микрофон молчит (не подключён или не тактируется)
        else:
            x = samples.astype(np.float64) / 2 ** 31
            x -= x.mean()
            power = float(np.sum(np.abs(np.fft.rfft(x)) ** 2 * self._weights))
            # 0 дБFS = синус на полную шкалу (средний квадрат 0,5).
            dbfs = 10 * math.log10(max(power, 1e-20) / 0.5)
            level = dbfs - self.sensitivity_dbfs + 94.0 + self.offset_db
        with self._lock:
            self._blocks.append((time.time(), level))
            self._error = None

    # --- чтение ---

    def read(self) -> dict:
        now = time.time()
        since = max(self._last_read, now - self.window)
        with self._lock:
            error = self._error
            levels = [lvl for t, lvl in self._blocks if t > since]
        self._last_read = now
        if not levels:
            raise SensorError(f"{self.name}: no audio blocks" + (f" ({error})" if error else ""))
        valid = [lvl for lvl in levels if lvl is not None]
        if not valid:
            raise SensorError(f"{self.name}: microphone sends only zeros (check power, BCLK/LRCL, DOUT)")
        laeq = 10 * math.log10(sum(10 ** (lvl / 10) for lvl in valid) / len(valid))
        return {"noise_laeq_db": round(laeq, 1), "noise_lamax_db": round(max(valid), 1)}

    def reconnect(self):
        """Перезапустить arecord (поток запустит его заново)."""
        if self._proc is not None and self._proc.poll() is None:
            self._proc.kill()
