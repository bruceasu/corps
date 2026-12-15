"""Deterministic checks for explicit report requests. No clock, model or external I/O."""
from datetime import datetime, timedelta, timezone
import re


_ZONES = {"utc": 0, "gmt": 0, "jst": 9, "tokyo": 9, "東京": 9, "东京": 9,
          "hkt": 8, "香港": 8, "hong kong": 8, "北京": 8, "台北": 8, "臺北": 8}
_DATE = re.compile(r"(?<!\d)(\d{4})\s*[年/-]\s*(\d{1,2})\s*[月/-]\s*(\d{1,2})(?!\d)")
_CLOCK = re.compile(
    r"(?<![\d:：])(上午|下午)?\s*(\d{1,2})\s*(?:[:：](\d{2})|[時时點点](?:\s*(\d{1,2})分)?)(?![\d:：])")
_STAMP = re.compile(r"(?<!\d)(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?)\s*"
                    r"(UTC|GMT|JST|HKT|Z|[+-]\d{2}:?\d{2})(?![\d:+-])", re.I)


def _window(header, started_at_ms):
    # Never infer a reporting day from the machine locale or a date in an article.
    lines = [s for s in re.split(r"[。\n!?！？]", header)
             if re.search(r"截稿|截止|cutoff", s, re.I) and _CLOCK.search(s)]
    hours = re.findall(r"(?:此前|之前|過去|过去|最近|last|previous)\s*(\d{1,3})\s*(?:小時|小时|hours?)", header, re.I)
    if len(lines) != 1 or len(hours) != 1 or not int(hours[0]):
        return
    line = lines[0].casefold()
    dates, clocks = _DATE.findall(line), _CLOCK.findall(line)
    offsets = {offset for key, offset in _ZONES.items() if key in line}
    if len(clocks) != 1 or len(offsets) != 1 or re.search(r"(?:utc|gmt)\s*[+-]|\b[ap]m\b", line):
        return
    half, hour, minute, minutes = clocks[0]
    hour = int(hour)
    if half:
        if not 1 <= hour <= 12:
            return
        hour = hour % 12 + (12 if half == "下午" else 0)
    zone = timezone(timedelta(hours=offsets.pop()))
    try:
        minute = int(minute or minutes or 0)
        if len(dates) == 1:
            year, month, day = map(int, dates[0])
            end = datetime(year, month, day, hour, minute, tzinfo=zone)
        elif (not dates and type(started_at_ms) is int
              and re.search(r"最近一次已到|最近一次已過|最近一次已过|latest completed|most recent", line)):
            # Keep the edition fixed even if a confirmation spans another cutoff.
            started = datetime.fromtimestamp(started_at_ms / 1000, tz=zone)
            end = started.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if end > started:
                end -= timedelta(days=1)
        else:
            return
        return end - timedelta(hours=int(hours[0])), end
    except (ValueError, OverflowError, OSError):
        return


def request_checks(text, started_at_ms=None):
    """Use the request preamble for constraints. Source sections contribute only timestamps."""
    sections = re.split(r"(?m)^#{2,6}\s+", text, maxsplit=64)
    header = sections[0][:2000]
    checks = {}
    if re.search(r"先(?:列出?|寫出?|写出?|提供)?(?:工作)?(?:步驟|步骤|計劃|计划|規劃|规划)|plan first", header, re.I):
        checks["planFirst"] = True
    limits = re.findall(r"(?:(?<![不無无])限|最多|不超過|不超过|at most)\s*(\d{2,5})\s*(?:字(?!節|节)|characters?)"
                        r"|(?<!\d)(\d{2,5})\s*字以?[內内]", header, re.I)
    if len(limits) == 1:
        limit = int(limits[0][0] or limits[0][1])
        if limit:
            checks["maxCharacters"] = limit
    window = _window(header, started_at_ms)
    if not window:
        return checks
    start, end = window
    stamps = []
    checks["timeWindow"] = {"startInclusive": start.isoformat(timespec="minutes"),
                            "endExclusive": end.isoformat(timespec="minutes"), "timestamps": stamps}
    for i, section in enumerate(sections):
        for match in _STAMP.finditer(section):
            timestamp, zone = match.groups()
            zone = zone.lower()
            try:
                if zone in _ZONES:
                    moment = datetime.fromisoformat(timestamp).replace(tzinfo=timezone(timedelta(hours=_ZONES[zone])))
                else:
                    moment = datetime.fromisoformat(timestamp + zone.upper())
                local = moment.astimezone(end.tzinfo)
            except (ValueError, OverflowError):
                continue
            stamps.append({"section": section.split("\n", 1)[0][:64] if i else "",
                           "original": match[0], "local": local.isoformat(),
                           "position": "before" if local < start else "inside" if local < end else "at_or_after_end"})
            if len(stamps) == 48:
                return checks
    return checks
