"""Страницы /reports: замеры и статистика по ним из VictoriaMetrics.

Приложение ничего не хранит само. Пока идёт замер, оно отдаёт метрику
spa_collection_session_start_timestamp_seconds{session="<ГГГГММДД_ЧЧММСС>"} (значение
= время начала). VictoriaMetrics снимает её раз в scrape_interval (5 с), поэтому:
- список замеров = серии этой метрики (export API за последние lookback_days);
- конец замера = время последнего отсчёта серии (точность около 5 с);
- min/среднее/max по датчику = min/avg/max_over_time за интервал замера.

Страницы:
- /reports         список замеров (новые сверху) со ссылками на подстраницы;
- /reports/<id>    таблица по замеру, ссылка на дашборд Grafana за время замера,
                   снимки тепловизора, сделанные во время замера.
"""
import html
import json
import logging
import math
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime

log = logging.getLogger("spa")

SESSION_METRIC = "spa_collection_session_start_timestamp_seconds"
# id замера = время начала ГГГГММДД_ЧЧММСС, оно же метка session и имя подпапки снимков.
ID_RE = re.compile(r"^\d{8}_\d{6}$")
# Имя снимка тепловизора (защита от ../ в путях /snapshots/ и /reports/<id>/marked/).
SNAPSHOT_RE = re.compile(r"^thermal_\d{8}_\d{6}\.png$")

# Цвета контуров на размеченных снимках.
MARK_COLD = (0, 229, 255)      # холоднее воздуха комнаты на delta_celsius и больше
MARK_DEW = (255, 255, 255)     # холоднее точки росы: конденсат и плесень


# Вместо запроса — энергетическое среднее по сырым отсчётам метрики (считается в Python).
# Запрос вида 10*log10(avg_over_time(exp(x*0.23)[окно])) VictoriaMetrics считает как подзапрос с
# шагом по умолчанию, и на коротком окне (минута) он часто не попадает ни в одну точку: пусто.
ENERGY_MEAN = "energy_mean:"

# Строки таблицы: ключ норматива -> (название, единица, запросы min/среднее/max).
# {w} заменяется окном замера, например [190s].
ROWS = [
    ("temperature_celsius", "Температура воздуха", "°C",
     ("min_over_time(spa_temperature_celsius{w})", "avg_over_time(spa_temperature_celsius{w})",
      "max_over_time(spa_temperature_celsius{w})")),
    ("humidity_percent", "Относительная влажность", "%",
     ("min_over_time(spa_humidity_percent{w})", "avg_over_time(spa_humidity_percent{w})",
      "max_over_time(spa_humidity_percent{w})")),
    ("illuminance_lux", "Освещённость", "лк",
     ("min_over_time(spa_illuminance_lux{w})", "avg_over_time(spa_illuminance_lux{w})",
      "max_over_time(spa_illuminance_lux{w})")),
    # Наружный воздух (беспроводной датчик за окном): по СанПиН не нормируется, но по нему
    # определяется период года.
    ("outdoor_temperature", "Температура наружного воздуха", "°C",
     ("min_over_time(spa_outdoor_temperature_celsius{w})", "avg_over_time(spa_outdoor_temperature_celsius{w})",
      "max_over_time(spa_outdoor_temperature_celsius{w})")),
    # Шум: минимум — самый тихий 5-секундный LAeq, среднее — эквивалентный уровень за замер
    # (энергетическое среднее 10·lg(среднее 10^(L/10)) по сырым отсчётам), максимум — LAFmax.
    ("noise", "Шум", "дБА",
     ("min_over_time(spa_noise_laeq_db{w})",
      ENERGY_MEAN + "spa_noise_laeq_db",
      "max_over_time(spa_noise_lamax_db{w})")),
    # Тепловизор: самый холодный пиксель за замер, среднее по кадрам, самый горячий пиксель.
    ("thermal", "Температура поверхностей (тепловизор)", "°C",
     ("min_over_time(spa_thermal_min_celsius{w})", "avg_over_time(spa_thermal_mean_celsius{w})",
      "max_over_time(spa_thermal_max_celsius{w})")),
]


class VictoriaError(Exception):
    """VictoriaMetrics недоступна или ответила ошибкой."""


class Reports:
    def __init__(self, cfg: dict, snapshots=None):
        # SnapshotStore со снимками тепловизора по замерам (None, если снимки выключены).
        self.snapshots = snapshots
        self.heat_delta = cfg["heat_loss"]["delta_celsius"]
        self.min_zone = cfg["heat_loss"]["min_zone_pixels"]
        # Пороги поиска теплопотерь по замерам: id -> (время расчёта, пороги). Нужен для картинок
        # /reports/<id>/marked/..., чтобы не спрашивать VictoriaMetrics на каждый снимок.
        self._thresholds_cache = {}
        self.vm_url = cfg["victoria_url"].rstrip("/")
        self.lookback = cfg["lookback_days"] * 86400
        # Норматив может быть строкой (только текст) или словарём с text и границами cold/warm.
        self.norms = {k: (v if isinstance(v, dict) else {"text": v}) for k, v in cfg["norms"].items()}
        self.season = cfg["season"]
        self.grafana_url = cfg["grafana_url"]

    # --- запросы к VictoriaMetrics ---

    def _get(self, path: str, params: dict) -> bytes:
        url = f"{self.vm_url}{path}?{urllib.parse.urlencode(params)}"
        try:
            with urllib.request.urlopen(url, timeout=10) as resp:
                return resp.read()
        except OSError as exc:
            raise VictoriaError(f"{self.vm_url}: {exc}") from exc

    def _query(self, expr: str, at: float) -> dict:
        """Мгновенный запрос: {значение метки sensor: число}."""
        data = json.loads(self._get("/api/v1/query", {"query": expr, "time": f"{at:.3f}"}))
        if data.get("status") != "success":
            raise VictoriaError(f"query failed: {data.get('error')}")
        return {r["metric"].get("sensor", ""): float(r["value"][1]) for r in data["data"]["result"]}

    def sessions(self) -> list:
        """Замеры за lookback_days, новые сверху: [{"id", "start", "end"}]."""
        now = time.time()
        raw = self._get("/api/v1/export", {
            "match[]": SESSION_METRIC, "start": int(now - self.lookback), "end": int(now),
        })
        found = {}
        # export отдаёт по строке JSON на серию: {"metric": {...}, "values": [...], "timestamps": [...]}.
        for line in raw.splitlines():
            if not line.strip():
                continue
            series = json.loads(line)
            sid = series["metric"].get("session", "")
            if not ID_RE.match(sid) or not series["timestamps"]:
                continue
            s = found.setdefault(sid, {"id": sid, "start": series["values"][0], "end": 0.0})
            s["end"] = max(s["end"], max(series["timestamps"]) / 1000)
        return sorted(found.values(), key=lambda s: s["start"], reverse=True)

    def session(self, sid: str):
        if not ID_RE.match(sid):
            return None
        return next((s for s in self.sessions() if s["id"] == sid), None)

    def stats(self, session: dict) -> list:
        """Строки таблицы: (ключ, название, единица, датчик, min, среднее, max)."""
        # Окно от начала замера до последнего отсчёта плюс один интервал скрейпа с запасом.
        at = session["end"] + 5
        window = f"[{int(at - session['start']) + 15}s]"
        rows = []
        for key, title, unit, exprs in ROWS:
            lo, mean, hi = (
                self._energy_mean(e[len(ENERGY_MEAN):], session["start"], at) if e.startswith(ENERGY_MEAN)
                else self._query(e.replace("{w}", window), at)
                for e in exprs
            )
            # Строка есть, если у датчика нашлось хоть одно значение (а не только среднее).
            for sensor in sorted(set(lo) | set(mean) | set(hi)):
                rows.append((key, title, unit, sensor, lo.get(sensor), mean.get(sensor), hi.get(sensor)))
        return rows

    def _energy_mean(self, metric: str, start: float, end: float) -> dict:
        """Энергетическое среднее уровней в дБ за [start, end]: 10·lg(среднее 10^(L/10)), по датчикам."""
        raw = self._get("/api/v1/export", {"match[]": metric, "start": int(start), "end": int(end) + 1})
        sums = {}
        for line in raw.splitlines():
            if not line.strip():
                continue
            series = json.loads(line)
            sensor = series["metric"].get("sensor", "")
            # null в выгрузке — отметка, что ряд пропал (конец замера), их пропускаем.
            values = [v for v, t in zip(series["values"], series["timestamps"])
                      if v is not None and start <= t / 1000 <= end]
            if values:
                acc = sums.setdefault(sensor, [0.0, 0])
                acc[0] += sum(10 ** (v / 10) for v in values)
                acc[1] += len(values)
        return {sensor: 10 * math.log10(total / n) for sensor, (total, n) in sums.items()}

    # --- оценка по нормативам ---

    def season_of(self, ts: float):
        """(cold или warm, пояснение для страницы).

        auto: по СанПиН (п. 91) холодный период — среднесуточная температура наружного воздуха
        +10 °C и ниже. Если есть уличный датчик, берём его среднее за сутки до начала замера,
        иначе считаем холодными месяцы с октября по апрель.
        """
        if self.season != "auto":
            return self.season, "задан в настройках"
        try:
            outdoor = self._query("avg_over_time(spa_outdoor_temperature_celsius[24h])", ts)
        except (VictoriaError, ValueError):
            outdoor = {}
        if outdoor:
            mean = sum(outdoor.values()) / len(outdoor)
            return ("cold" if mean <= 10 else "warm"), f"среднесуточная наружная температура {_num(mean)} °C"
        month_cold = datetime.fromtimestamp(ts).month in (10, 11, 12, 1, 2, 3, 4)
        return ("cold" if month_cold else "warm"), "определён по месяцу замера: уличного датчика нет"

    def grade(self, key: str, season: str, value, column: str = None, period: str = None):
        """ok (в оптимальном), warn (только в допустимом), bad (вне допустимого) или None (не оценивается).

        Шум (key="noise") оценивается иначе: по нормам дня или ночи (period), среднее (column="mean",
        эквивалентный уровень) — с порогом laeq, максимум (column="max") — с порогом lamax.
        """
        if key == "noise":
            limits = self.norms.get("noise", {}).get(period or "day") or {}
            limit = {"mean": limits.get("laeq"), "max": limits.get("lamax")}.get(column)
            if value is None or limit is None:
                return None
            return "ok" if round(value, 1) <= limit else "bad"
        limits = self.norms.get(key, {}).get(season)
        if value is None or not limits:
            return None
        # Сравниваем то, что видно на странице (одна цифра после запятой), иначе 24,0 могло бы
        # оказаться «выше 24».
        value = round(value, 1)

        def inside(bounds):
            lo, hi = bounds
            return (lo is None or value >= lo) and (hi is None or value <= hi)

        if "permissible" in limits and not inside(limits["permissible"]):
            return "bad"
        if "optimal" in limits:
            return "ok" if inside(limits["optimal"]) else "warn"
        return "ok"

    # --- поиск теплопотерь ---

    def thresholds(self, session: dict, rows=None) -> dict:
        """Пороги для замера: температура воздуха, порог «холодно», точка росы.

        Воздух — среднее за замер по комнатным датчикам температуры (DHT11), влажность — по
        комнатным датчикам влажности. Без них опорной считается медиана каждого кадра.
        """
        rows = rows if rows is not None else self.stats(session)
        # Строка stats(): (ключ, название, единица, датчик, min, среднее, max).
        temps = [r[5] for r in rows if r[0] == "temperature_celsius" and r[5] is not None]
        hums = [r[5] for r in rows if r[0] == "humidity_percent" and r[5] is not None]
        air = sum(temps) / len(temps) if temps else None
        rh = sum(hums) / len(hums) if hums else None
        return {
            "air": air,
            "rh": rh,
            "cold": None if air is None else air - self.heat_delta,
            "dew": dew_point(air, rh) if air is not None and rh else None,
        }

    def _cached_thresholds(self, sid: str):
        hit = self._thresholds_cache.get(sid)
        if hit and time.time() - hit[0] < 60:
            return hit[1]
        session = self.session(sid)
        if session is None:
            return None
        value = self.thresholds(session)
        self._thresholds_cache[sid] = (time.time(), value)
        return value

    def find_zones(self, frame: dict, th: dict) -> list:
        """Холодные зоны кадра: связные области пикселей холоднее порога (4-соседство).

        Возвращает [{"pixels": [(r, c)], "min": °C, "dew": bool, "where": "слева внизу"}],
        самые холодные первыми.
        """
        pixels = frame["pixels"]
        rows, cols = len(pixels), len(pixels[0])
        cold = th["cold"]
        if cold is None:
            # Нет датчика воздуха: сравниваем с медианой кадра.
            valid = sorted(v for row in pixels for v in row if v is not None)
            cold = valid[len(valid) // 2] - self.heat_delta if valid else None
        if cold is None:
            return []
        dew = th["dew"]
        limit = max(cold, dew) if dew is not None else cold
        hot = {(r, c) for r in range(rows) for c in range(cols)
               if pixels[r][c] is not None and round(pixels[r][c], 1) <= round(limit, 1)}
        zones, seen = [], set()
        for start in sorted(hot):
            if start in seen:
                continue
            stack, zone = [start], []
            seen.add(start)
            while stack:
                r, c = stack.pop()
                zone.append((r, c))
                for nb in ((r - 1, c), (r + 1, c), (r, c - 1), (r, c + 1)):
                    if nb in hot and nb not in seen:
                        seen.add(nb)
                        stack.append(nb)
            if len(zone) < self.min_zone:
                continue
            tmin = min(pixels[r][c] for r, c in zone)
            cr = sum(r for r, _ in zone) / len(zone)
            cc = sum(c for _, c in zone) / len(zone)
            zones.append({
                "pixels": zone,
                "min": tmin,
                "dew": dew is not None and round(tmin, 1) <= round(dew, 1),
                "where": _position(cr, cc, rows, cols),
            })
        return sorted(zones, key=lambda z: z["min"])

    def marked_png(self, sid: str, name: str):
        """Снимок с обведёнными холодными зонами или None."""
        if self.snapshots is None or not ID_RE.match(sid) or not SNAPSHOT_RE.match(name):
            return None
        frame = self.snapshots.load(sid, name)
        if frame is None:
            return None
        try:
            th = self._cached_thresholds(sid)
        except (VictoriaError, ValueError):
            th = None
        th = th or {"air": None, "rh": None, "cold": None, "dew": None}
        from thermal_image import render_png
        marks = {}
        for zone in self.find_zones(frame, th):
            for px in zone["pixels"]:
                marks[px] = MARK_DEW if zone["dew"] else MARK_COLD
        return render_png(frame, marks=marks)

    def _heat_loss_html(self, sid: str, th: dict) -> str:
        names = self.snapshots.snapshots(sid) if self.snapshots else []
        if not names:
            return ("<h2>Поиск теплопотерь</h2><p>Снимков тепловизора за этот замер нет (тепловизор не "
                    "подключён или снимки этого замера уже удалены ротацией).</p>")
        found = []
        for name in names:
            frame = self.snapshots.load(sid, name)
            if frame is None:
                continue
            zones = self.find_zones(frame, th)
            if zones:
                found.append((zones[0]["min"], name, frame, zones))
        found.sort(key=lambda x: x[0])

        if th["air"] is not None:
            ref = (f"Воздух в комнате в среднем {_num(th['air'])} °C. Холодная зона — поверхность "
                   f"{_num(th['cold'])} °C и холоднее (на {_num(self.heat_delta)} °C и больше ниже "
                   "воздуха: норматив перепада для наружных стен жилых зданий, СП 50.13330.2012, табл. 5)")
            if th["dew"] is not None:
                ref += (f"; точка росы {_num(th['dew'])} °C при влажности {_num(th['rh'])} % — поверхность "
                        "холоднее неё отпотевает и плесневеет")
            ref += "."
        else:
            ref = (f"Датчика воздуха нет: холодная зона — на {_num(self.heat_delta)} °C холоднее медианы кадра.")
        legend = ("<p><span class=\"legend cold\">голубой контур</span> — холодная зона, "
                  "<span class=\"legend dew\">белый контур</span> — ниже точки росы.</p>")

        if not found:
            body = f"<p>{ref}</p><p>На {len(names)} снимках холодных зон не найдено.</p>"
        else:
            items = []
            for _tmin, name, frame, zones in found[:12]:
                angle = frame.get("servo_angle")
                desc = "".join(
                    f"<li>{html.escape(z['where'])}: до {_num(z['min'])} °C"
                    + (f", на {_num(th['air'] - z['min'])} °C холоднее воздуха" if th["air"] is not None else "")
                    + f", {len(z['pixels'])} пикс."
                    + (" — <b>ниже точки росы</b>" if z["dew"] else "") + "</li>"
                    for z in zones[:4]
                )
                url = f"/reports/{sid}/marked/{name}"
                items.append(
                    f"<tr><td><a href=\"{url}\"><img class=\"marked\" src=\"{url}\" alt=\"{name}\"></a></td>"
                    f"<td>{_fmt_time(frame['timestamp'])}"
                    + (f"<br>серва {_num(angle)}°" if angle is not None else "")
                    + f"</td><td><ul>{desc}</ul></td></tr>"
                )
            more = f"<p class=\"note\">Показаны 12 самых холодных из {len(found)}.</p>" if len(found) > 12 else ""
            body = (f"<p>{ref}</p>{legend}<p>Холодные зоны на {len(found)} из {len(names)} снимков. "
                    f"Самая холодная точка: {_num(found[0][0])} °C.</p>"
                    "<table><tr><th>Снимок</th><th>Время</th><th>Холодные зоны (где в кадре)</th></tr>"
                    f"{''.join(items)}</table>{more}")
        body += (
            "<p class=\"note\">Перепад 4 °C по СП 50.13330 задан для расчётной наружной температуры "
            "(самая холодная пятидневка): в мягкую погоду реальный перепад меньше, поэтому зона, найденная "
            "при небольшом морозе, при сильном будет ещё холоднее. Стекло, металл и глянцевые поверхности "
            "отражают тепло других предметов, их температура на снимке неверна. Какая сторона кадра верх, "
            "зависит от того, как закреплён тепловизор.</p>"
        )
        return "<h2>Поиск теплопотерь</h2>" + body

    def _gallery_html(self, sid: str) -> str:
        names = self.snapshots.snapshots(sid) if self.snapshots else []
        if not names:
            return ""
        cells = "".join(
            f"<figure><a href=\"/snapshots/{sid}/{n}\"><img class=\"thumb\" src=\"/snapshots/{sid}/{n}\" alt=\"{n}\"></a>"
            f"<figcaption>{n[len('thermal_') + 9:len('thermal_') + 11]}:{n[len('thermal_') + 11:len('thermal_') + 13]}:"
            f"{n[len('thermal_') + 13:len('thermal_') + 15]}</figcaption></figure>"
            for n in names
        )
        return (f"<h2>Все снимки замера ({len(names)})</h2><div class=\"gallery\">{cells}</div>"
                "<p class=\"note\">Снимок раз в 5 с. Цвета: тёмно-фиолетовый — самый холодный пиксель кадра, "
                "светло-жёлтый — самый горячий; шкала своя у каждого снимка.</p>")

    # --- HTML ---

    def render_index(self, current_id) -> bytes:
        try:
            sessions = self.sessions()
        except (VictoriaError, ValueError) as exc:
            return _page("Замеры", f"<h1>Замеры</h1><p>Не удалось получить замеры из VictoriaMetrics: "
                                    f"{html.escape(str(exc))}</p>")
        if not sessions:
            body = ("<p>Замеров за последние дни нет. Нажмите кнопку на устройстве или отправьте "
                    "POST /collection/start.</p>")
        else:
            items = "".join(
                f"<tr><td><a href=\"/reports/{s['id']}\">{_fmt_time(s['start'])}</a></td>"
                f"<td>{_duration(s, s['id'] == current_id)}</td>"
                f"<td>{'идёт' if s['id'] == current_id else 'завершён'}</td></tr>"
                for s in sessions
            )
            body = f"<table><tr><th>Начало</th><th>Длительность</th><th>Статус</th></tr>{items}</table>"
        return _page("Замеры", f"<h1>Замеры</h1>{body}")

    def render_report(self, sid: str, current_id, request_host: str):
        """HTML страницы замера или None, если такого замера нет."""
        try:
            session = self.session(sid)
            if session is None:
                return None
            rows = self.stats(session)
        except (VictoriaError, ValueError) as exc:
            return _page("Замер", f"<p><a href=\"/reports\">← все замеры</a></p><p>Не удалось получить "
                                   f"данные из VictoriaMetrics: {html.escape(str(exc))}</p>")
        running = sid == current_id
        end = time.time() if running else session["end"]
        season, season_how = self.season_of(session["start"])
        th = self.thresholds(session, rows)
        # СанПиН (табл. 5.35): день с 7 до 23 ч, ночь с 23 до 7 ч; берём по началу замера.
        hour = datetime.fromtimestamp(session["start"]).hour
        period = "day" if 7 <= hour < 23 else "night"

        def cell(key, value, column):
            grade = self.grade(key, season, value, column, period)
            cls = f"num {grade}" if grade else "num"
            hint = f" title=\"{_GRADE_TEXT[grade]}\"" if grade else ""
            return f"<td class=\"{cls}\"{hint}>{_num(value)}</td>"

        table_rows = "".join(
            f"<tr><td>{html.escape(title)}, {unit}</td><td>{html.escape(sensor)}</td>"
            f"{cell(key, lo, 'min')}{cell(key, mean, 'mean')}{cell(key, hi, 'max')}"
            f"<td>{html.escape(self.norms.get(key, {}).get('text', '—'))}</td></tr>"
            for key, title, unit, sensor, lo, mean, hi in rows
        )
        table = (
            "<table><tr><th>Показатель</th><th>Датчик</th><th>Минимум</th><th>Среднее</th><th>Максимум</th>"
            f"<th>Норматив СанПиН</th></tr>{table_rows}</table>"
            if rows else "<p>За этот замер в VictoriaMetrics нет показаний датчиков.</p>"
        )
        grafana = self.grafana_url or f"http://{request_host}:3000"
        # Запас 10 с по краям, чтобы на графиках были видны крайние точки замера.
        dashboard = (f"{grafana.rstrip('/')}/d/spa-sensors/?from={int(session['start'] * 1000) - 10_000}"
                     f"&to={int(end * 1000) + 10_000}")
        body = (
            "<p><a href=\"/reports\">← все замеры</a></p>"
            f"<h1>Замер {_fmt_time(session['start'])}</h1>"
            f"<p>{'Идёт' if running else 'Окончание: ' + _fmt_time(session['end'])}, "
            f"длительность {_duration({'start': session['start'], 'end': end}, False)}.</p>"
            f"<p><a href=\"{html.escape(dashboard)}\">Графики за время замера в Grafana</a></p>"
            f"<p>Оценка по нормам {'холодного' if season == 'cold' else 'тёплого'} периода года"
            f" ({html.escape(season_how)}); шум — по нормам {'дня' if period == 'day' else 'ночи'}: "
            "<span class=\"legend ok\">в оптимальном диапазоне</span> "
            "<span class=\"legend warn\">в допустимом</span> "
            "<span class=\"legend bad\">вне допустимого</span></p>"
            f"{table}"
            "<p class=\"note\">Значения из VictoriaMetrics (отсчёты раз в 5 с), время окончания замера "
            "с точностью до 5 с. Нормативы для жилой комнаты по СанПиН 1.2.3685-21; микроклимат "
            "нормируется в обслуживаемой зоне (0,1–2,0 м от пола, не ближе 0,5 м от стен, окон и "
            "отопления). Результаты бытовых датчиков не заменяют замеров аккредитованной лаборатории.</p>"
            + self._heat_loss_html(sid, th)
            + self._gallery_html(sid)
        )
        return _page(f"Замер {sid}", body)


_GRADE_TEXT = {
    "ok": "в оптимальном диапазоне СанПиН",
    "warn": "в допустимом диапазоне, но не в оптимальном",
    "bad": "вне допустимого диапазона СанПиН",
}

# Тёмная тема. Цвета оценок подобраны под тёмный фон: текст читается и без цвета, а цвет
# дублируется подсказкой (title) у ячейки.
_STYLE = """
:root{color-scheme:dark}
body{font-family:sans-serif;margin:2em;max-width:62em;background:#16181d;color:#d8dde6}
a{color:#7fb4ff} a:visited{color:#b49cff}
h1,h2{color:#f0f3f8;font-weight:600}
table{border-collapse:collapse;margin:1em 0}
th,td{border:1px solid #343a46;padding:.35em .7em;text-align:left}
th{background:#22262e;color:#f0f3f8} tr:nth-child(even) td{background:#1b1e24}
td.num{text-align:right;font-variant-numeric:tabular-nums}
td.ok,.legend.ok{background:#173d2a !important;color:#8fe3ae}
td.warn,.legend.warn{background:#4a3d12 !important;color:#ffd166}
td.bad,.legend.bad{background:#5a1d22 !important;color:#ff8a8a;font-weight:600}
.legend{padding:.1em .5em;border-radius:3px;white-space:nowrap}
.legend.cold{border:2px solid rgb(0,229,255)} .legend.dew{border:2px solid #fff}
img.marked{width:240px} td ul{margin:0;padding-left:1.2em}
.gallery{display:flex;flex-wrap:wrap;gap:.4em} figure{margin:0;text-align:center;font-size:.8em;color:#8b93a1}
img.thumb{width:160px;margin:0}
.note{color:#8b93a1;font-size:.9em} img{image-rendering:pixelated;margin:.3em;border:1px solid #343a46}
"""


def _page(title: str, body: str) -> bytes:
    return (
        "<!DOCTYPE html><html lang=\"ru\"><head><meta charset=\"utf-8\">"
        f"<title>{html.escape(title)}</title><style>{_STYLE}</style></head>"
        f"<body>{body}</body></html>"
    ).encode()


def _fmt_time(ts) -> str:
    return datetime.fromtimestamp(ts).strftime("%d.%m.%Y %H:%M:%S")


def _duration(s: dict, running: bool) -> str:
    end = time.time() if running else s["end"]
    seconds = max(0, int(end - s["start"]))
    return f"{seconds // 60} мин {seconds % 60:02d} с"


def _num(value) -> str:
    return "—" if value is None else f"{value:.1f}".replace(".", ",")


def session_id(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y%m%d_%H%M%S")


def dew_point(t: float, rh: float) -> float:
    """Точка росы, °C, по формуле Магнуса (коэффициенты 17,62 и 243,12 °C)."""
    gamma = math.log(rh / 100) + 17.62 * t / (243.12 + t)
    return 243.12 * gamma / (17.62 - gamma)


def _position(r: float, c: float, rows: int, cols: int) -> str:
    """Где в кадре центр зоны: «слева вверху», «в центре» и т.п. (3 x 3 части)."""
    v = ("вверху", "посередине", "внизу")[min(2, int(r * 3 / rows))]
    h = ("слева", "по центру", "справа")[min(2, int(c * 3 / cols))]
    if (h, v) == ("по центру", "посередине"):
        return "в центре кадра"
    return f"{h} {v}"
