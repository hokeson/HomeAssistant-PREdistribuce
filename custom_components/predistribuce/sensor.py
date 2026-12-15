__version__ = "2.8"

import math
import re
import logging
import voluptuous as vol
from datetime import timedelta, datetime, date

from aiohttp import ClientSession
from lxml import html

from homeassistant.components.sensor import PLATFORM_SCHEMA
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

DOMAIN = "predistribuce"
CONF_CMD = "receiver_command_id"
SCAN_INTERVAL = timedelta(minutes=1)      # přepočet času každou minutu
FETCH_INTERVAL = timedelta(minutes=30)    # stahování z PRE jen jednou za 30 minut

PLATFORM_SCHEMA = PLATFORM_SCHEMA.extend({
    vol.Required(CONF_CMD): cv.string,
})

DATE_RE = re.compile(r"(\d{1,2})\.\s*(\d{1,2})\.")


async def async_setup_platform(hass: HomeAssistant, config, async_add_entities, discovery_info=None):
    conf_cmd = config.get(CONF_CMD)
    session = async_get_clientsession(hass)
    async_add_entities([PreDistribuce(conf_cmd, session)], True)


class PreDistribuce(Entity):
    def __init__(self, conf_cmd, session: ClientSession):
        self.conf_cmd = conf_cmd
        self.session = session
        self._name = "HDO čas do nízkého tarifu"
        self._state = 0
        self._timetoVT = 0
        self._next_nt_start = None
        self._available = False
        self._debug_info = ""
        self._timeline = []
        self._fetched_at = None
        self._fetched_day = None

    @property
    def name(self): return self._name

    @property
    def state(self): return math.floor(self._state)

    @property
    def unit_of_measurement(self): return "minut"

    @property
    def icon(self): return "mdi:av-timer"

    @property
    def available(self): return self._available

    @property
    def extra_state_attributes(self):
        return {
            "hdo_to_vt": math.floor(self._timetoVT),
            "next_nt_start": self._next_nt_start,
            "last_debug": self._debug_info
        }

    async def async_update(self):
        now = datetime.now()
        need_fetch = (
            not self._timeline
            or self._fetched_at is None
            or now - self._fetched_at >= FETCH_INTERVAL
            or self._fetched_day != now.date()
        )
        if need_fetch:
            await self._fetch()
        if self._timeline:
            self._compute(datetime.now())
            self._available = True

    async def _fetch(self):
        today = date.today()
        tomorrow = today + timedelta(days=1)
        url = (
            f"https://www.predistribuce.cz/cs/potrebuji-zaridit/zakaznici/stav-hdo/"
            f"?povel={self.conf_cmd}&den_od={today.day}&mesic_od={today.month}&rok_od={today.year}"
            f"&den_do={tomorrow.day}&mesic_do={tomorrow.month}&rok_do={tomorrow.year}"
        )
        headers = {"User-Agent": "Mozilla/5.0"}
        try:
            async with self.session.get(url, headers=headers, timeout=15) as response:
                if response.status != 200:
                    self._debug_info = f"Chyba: HTTP {response.status}"
                    if not self._timeline:
                        self._available = False
                    return
                content = await response.read()
            timeline = self._parse(html.fromstring(content))
            if timeline:
                self._timeline = timeline
                self._fetched_at = datetime.now()
                self._fetched_day = today
            else:
                self._debug_info = "Nepodařilo se napárovat časy a stavy"
        except Exception as err:
            _LOGGER.warning("PRE HDO: %s", err)
            self._debug_info = f"Chyba: {err}"
            # se staršími daty (pokud jsou) se dál počítá
            if not self._timeline:
                self._available = False

    @staticmethod
    def _parse(tree):
        """Úseky z bloků 'dnes' a 'zítra' (každý má vlastní datum)."""
        timeline = []
        today = date.today()
        bars = tree.xpath('//div[@id="component-hdo-dnes"]/div[@class="hdo-bar"]'
                          ' | //div[@id="component-hdo-zitra"]/div[@class="hdo-bar"]')
        for bar in bars:
            date_text = " ".join(bar.xpath('.//div[contains(@class, "blue-text")]/text()'))
            m = DATE_RE.search(date_text)          # např. "středa 16.12."
            if not m:
                continue
            day, month = int(m.group(1)), int(m.group(2))
            year = today.year + (1 if month < today.month - 6 else 0)   # přelom roku
            try:
                item_date = date(year, month, day)
            except ValueError:
                continue
            spans = bar.xpath('./span')
            for i in range(len(spans) - 1):
                cls = spans[i].get('class', '')
                if cls not in ('hdont', 'hdovt'):
                    continue
                title = spans[i + 1].get('title', '')
                if not title:
                    continue
                try:
                    t = datetime.strptime(title.split(' ')[0], "%H:%M").time()
                except ValueError:
                    continue
                timeline.append({"start": datetime.combine(item_date, t),
                                 "state": "N" if cls == 'hdont' else "V"})
        timeline.sort(key=lambda x: x["start"])
        return timeline

    def _compute(self, now):
        timeline = self._timeline
        self._state = 0
        self._timetoVT = 0
        self._next_nt_start = None

        current_idx = -1
        for idx, item in enumerate(timeline):
            start = item["start"]
            end = timeline[idx + 1]["start"] if idx + 1 < len(timeline) else \
                datetime.combine(start.date() + timedelta(days=1), datetime.min.time())
            if start <= now < end:
                current_idx = idx
                break

        if current_idx != -1:
            curr = timeline[current_idx]
            if curr["state"] == "N":
                self._next_nt_start = curr["start"].isoformat()
                for f in timeline[current_idx + 1:]:
                    if f["state"] == "V":
                        self._timetoVT = (f["start"] - now).total_seconds() / 60
                        break
            else:
                for f in timeline[current_idx + 1:]:
                    if f["state"] == "N":
                        self._state = (f["start"] - now).total_seconds() / 60
                        self._next_nt_start = f["start"].isoformat()
                        break

        days = len({x["start"].date() for x in timeline})
        self._debug_info = f"OK ({len(timeline)} úseků, {days} dny)"
