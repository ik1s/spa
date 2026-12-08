"""Беспроводной термометр Inkbird IBS-TH2 (и термогигрометр IBS-TH1) по Bluetooth Low Energy.

Датчик сам рассылает показания (advertising) несколько раз в минуту; подключаться к нему не
нужно. Приложение слушает эфир через BlueZ (библиотека bleak) в отдельном потоке и хранит
последнюю рассылку от каждого адреса. read() разбирает свежую рассылку нужного датчика.

Формат рассылки (проверен на нашем IBS-TH2 2026-12-08 по CRC): имя устройства "tps" у IBS-TH2
(только температура) или "sps" у IBS-TH1 (температура и влажность). Данные производителя:
2 байта «кода производителя» + полезная нагрузка = 9 байт, little-endian:
    int16 температура x100 | uint16 влажность x100 (у tps всегда 0) | uint8 щуп
    | uint16 CRC-16/MODBUS первых 5 байт | uint8 ? | uint8 тип
Байт 7 в открытых разборах называют зарядом батареи, но у нашего датчика он меняется 7 <-> 8 за
секунды, поэтому не публикуется. Сырые данные и сила сигнала видны в /health (raw, rssi).

outdoor: true в config.yaml — датчик на улице: показания идут в метрики spa_outdoor_*
(в отчёте отдельной строкой без оценки по СанПиН; по ним определяется период года).
"""
import asyncio
import logging
import struct
import subprocess
import threading
import time

from .base import Sensor, SensorError

log = logging.getLogger("spa")

# Имя устройства -> есть ли влажность.
_MODELS = {"tps": False, "sps": True}


def crc16_modbus(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def decode_inkbird(company_id: int, payload: bytes, local_name):
    """Разобрать данные производителя IBS-TH1/TH2. None, если формат или CRC не подходят."""
    if local_name not in _MODELS:
        return None
    data = company_id.to_bytes(2, "little") + bytes(payload)
    if len(data) != 9:
        return None
    temp, hum, probe, crc, _unknown, _kind = struct.unpack("<hHBHBB", data)
    if crc16_modbus(data[:5]) != crc:
        return None
    values = {"temperature_celsius": temp / 100, "external_probe": probe == 1}
    if _MODELS[local_name]:
        values["humidity_percent"] = hum / 100
    return values


class _BleListener:
    """Один на процесс: фоновый поток с asyncio-циклом и BleakScanner."""

    _instance = None
    _instance_lock = threading.Lock()

    @classmethod
    def get(cls, address=None):
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            if address:
                cls._instance.forget_cached(address)
            return cls._instance

    def __init__(self):
        try:
            import bleak  # noqa: F401  (проверка, что библиотека есть)
        except ImportError as exc:
            raise SensorError("bleak not installed") from exc
        self._lock = threading.Lock()
        self._latest = {}  # адрес (верхний регистр) -> (время, имя, {код: байты}, rssi)
        # Полный набор данных производителя с прошлой рассылки (см. _on_advert).
        self._previous = {}
        self._error = None
        self._thread = threading.Thread(target=self._run, name="ble-listener", daemon=True)
        self._thread.start()

    def forget_cached(self, address: str):
        """Удалить устройство из кэша BlueZ (bluetoothctl remove).

        BlueZ хранит данные производителя по «коду производителя» и не удаляет старые записи.
        У Inkbird в этом коде зашита температура, поэтому с каждым новым значением в кэше
        остаётся ещё одна запись. После перезапуска приложения среди них может оказаться давно
        устаревшая (например, комнатная, когда датчик уже на улице), поэтому кэш чистим.
        """
        try:
            subprocess.run(["bluetoothctl", "remove", address], capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as exc:
            log.debug("bluetoothctl remove %s failed: %s", address, exc)

    def _on_advert(self, device, adv):
        if not adv.manufacturer_data:
            return
        address = device.address.upper()
        current = {k: bytes(v) for k, v in adv.manufacturer_data.items()}
        with self._lock:
            previous = self._previous.get(address, {})
            self._previous[address] = current
            # Свежие записи: появились или изменились с прошлой рассылки (см. forget_cached).
            fresh = {k: v for k, v in current.items() if previous.get(k) != v}
            if fresh:
                # Если свежих несколько (первая рассылка после старта), берём последнюю добавленную.
                key = list(fresh)[-1]
                self._latest[address] = (time.time(), adv.local_name, {key: fresh[key]}, adv.rssi)
            elif address in self._latest:
                # Та же рассылка повторно: данные прежние, датчик на связи — обновить время.
                _t, name, mdata, _rssi = self._latest[address]
                self._latest[address] = (time.time(), name, mdata, adv.rssi)

    def _run(self):
        from bleak import BleakScanner

        async def scan_forever():
            while True:
                try:
                    async with BleakScanner(detection_callback=self._on_advert):
                        self._error = None
                        while True:
                            await asyncio.sleep(3600)
                except Exception as exc:  # адаптер выключен, BlueZ перезапущен и т.п.
                    if str(exc) != self._error:
                        log.warning("BLE scanner error, retrying in 30 s: %s", exc)
                    self._error = str(exc)
                    await asyncio.sleep(30)

        asyncio.run(scan_forever())

    def latest(self, address: str):
        with self._lock:
            return self._latest.get(address.upper())

    @property
    def error(self):
        return self._error


class InkbirdSensor(Sensor):
    def __init__(self, cfg: dict):
        self.name = cfg["name"]
        self.address = cfg["address"].upper()
        self.outdoor = bool(cfg.get("outdoor", False))
        # Рассылка старше этого считается потерянной (датчик вне зоны, села батарейка).
        self.max_age = cfg.get("max_age_seconds", 180)
        self._listener = None
        # Слушать эфир с запуска приложения, а не с первого опроса: к началу замера уже будет
        # свежая рассылка. Если bleak нет, ошибка появится при чтении (в /health).
        try:
            self._listener = _BleListener.get(self.address)
        except SensorError as exc:
            log.warning("%s: BLE listener not started: %s", self.name, exc)

    def read(self) -> dict:
        if self._listener is None:
            self._listener = _BleListener.get(self.address)
        entry = self._listener.latest(self.address)
        if entry is None:
            err = self._listener.error
            raise SensorError(f"{self.name}: no BLE advertisement from {self.address} yet"
                              + (f" (scanner: {err})" if err else ""))
        seen, local_name, mdata, rssi = entry
        age = time.time() - seen
        if age > self.max_age:
            raise SensorError(f"{self.name}: last advertisement {age:.0f} s ago (rssi {rssi})")
        values = None
        for company_id, payload in mdata.items():
            values = decode_inkbird(company_id, payload, local_name)
            if values:
                break
        if values is None:
            raw = {hex(k): bytes(v).hex() for k, v in mdata.items()}
            raise SensorError(f"{self.name}: unknown format or bad CRC from {local_name!r}: {raw}")
        if not -40 <= values["temperature_celsius"] <= 60 or not 0 <= values.get("humidity_percent", 0) <= 100:
            raise SensorError(f"{self.name}: implausible values {values}")
        prefix = "outdoor_" if self.outdoor else ""
        result = {f"{prefix}temperature_celsius": round(values["temperature_celsius"], 2)}
        if "humidity_percent" in values:
            result[f"{prefix}humidity_percent"] = round(values["humidity_percent"], 2)
        return {
            **result,
            # Для /health: сырые данные производителя и сила сигнала (метрикой не публикуются).
            "raw": {hex(k): bytes(v).hex() for k, v in mdata.items()},
            "rssi": rssi,
        }
