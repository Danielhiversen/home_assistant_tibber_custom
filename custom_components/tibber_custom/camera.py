import datetime
import logging
from pathlib import Path
from bisect import bisect_right

import matplotlib
import matplotlib.dates as mdates
import matplotlib.pyplot as plt

from dateutil import tz
from homeassistant.components.local_file.camera import LocalFile
from homeassistant.util import dt as dt_util, slugify

_LOGGER = logging.getLogger(__name__)

DEFAULT_WIDTH = 1200
DEFAULT_HEIGHT = 700


async def async_setup_platform(hass, config, async_add_entities, discovery_info=None):
    Path(hass.config.path("www/")).mkdir(parents=True, exist_ok=True)

    dev = []
    for home in hass.data["tibber"].get_homes(only_active=True):
        if not home.info:
            await home.update_info()
        dev.append(TibberCam(home, hass))
    async_add_entities(dev)


class TibberCam(LocalFile):
    def __init__(self, home, hass):
        # Render zonder X-server
        matplotlib.use("Agg")

        self._name = home.info["viewer"]["home"]["appNickname"]
        if self._name is None:
            self._name = home.info["viewer"]["home"]["address"].get("address1", "")
        self._path = hass.config.path(f"www/prices_{self._name}.png")
        self._home = home
        self.hass = hass
        self._cons_data = []
        self._last_update = dt_util.now() - datetime.timedelta(hours=1)
        self._uniqueid = f"tibber_custom_cam_{self.name}"
        self.realtime_state = None
        # hass.bus.async_listen_once(EVENT_HOMEASSISTANT_START, self._generate_fig)

        super().__init__(self._name, self._path, self._uniqueid)

    async def async_camera_image(self, width=None, height=None):
        """Return bytes of camera image."""
        await self._generate_fig(width or DEFAULT_WIDTH, height or DEFAULT_HEIGHT)
        return await self.hass.async_add_executor_job(self.camera_image)

    async def _generate_fig(self, width, height):
        # Beperk redraws
        if (dt_util.now() - self._last_update) < datetime.timedelta(minutes=1):
            return

        # Ververs prijsinfo indien te oud
        if (self._home.last_data_timestamp - dt_util.now()).total_seconds() > 11 * 3600:
            await self._home.update_info_and_price_info()

        self._last_update = dt_util.now()

        # Zoek realtime verbruikssensor (indien aanwezig)
        if self._home.has_real_time_consumption:
            self.realtime_state = self.hass.states.get(
                f"sensor.real_time_consumption_{slugify(self._name)}"
            )
            if self.realtime_state is None:
                self.realtime_state = self.hass.states.get(
                    f"sensor.power_{slugify(self._name)}"
                )
        else:
            self.realtime_state = None

        # --- Bouw dynamische prijsreeks (werkt voor 24× uur en 96× kwartier) ---
        prices = []
        dates = []
        now_utc = dt_util.now()
        now_local = dt_util.as_local(now_utc)

        # self._home.price_total: mapping {iso_string: total}
        for key_iso, price_total in self._home.price_total.items():
            dt_local = dt_util.as_local(dt_util.parse_datetime(key_iso))
            if dt_local.date() < now_local.date():
                continue  # alleen vandaag en later
            prices.append(float(price_total))
            dates.append(dt_local)

        if len(prices) < 2:
            _LOGGER.warning("No prices or too few price points to plot")
            return

        # Sorteer op tijd (voor het geval de dict-volgorde anders is)
        paired = sorted(zip(dates, prices), key=lambda x: x[0])
        dates = [p[0] for p in paired]
        prices = [p[1] for p in paired]

        # Detecteer resolutie/interval (minuten)
        interval = dates[1] - dates[0]
        interval_minutes = max(1, int(interval.total_seconds() // 60))
        interval_td = datetime.timedelta(minutes=interval_minutes)

        # Voeg laatste punt toe zodat de step-plot netjes 'doorloopt' tot het einde
        dates.append(dates[-1] + interval_td)
        prices.append(prices[-1])

        # Index/prijs van huidige tijdstip bepalen voor labeling
        # Neem het prijsindex dat start ≤ now < start+interval
        idx = bisect_right(dates, now_local) - 1
        if idx < 0:
            idx = 0
        if idx >= len(prices):
            idx = len(prices) - 1

        # --- Plot ---
        plt.close("all")
        plt.style.use("ggplot")

        # Toon minuten bij kwartierdata; alleen uur bij uurlijkse data
        x_fmt = mdates.DateFormatter("%H:%M" if interval_minutes < 60 else "%H", tz=tz.tzlocal())

        fig = plt.figure(figsize=(width / 200, height / 200), dpi=200)
        ax = fig.add_subplot(111)

        ax.grid(which="major", axis="x", linestyle="-", color="gray", alpha=0.25)
        plt.tick_params(
            axis="both",
            which="both",
            bottom=False,
            top=False,
            labelbottom=True,
            left=False,
            right=False,
            labelleft=True,
        )

        # Verticale 'nu'-lijn
        ymin = min(prices) - 3
        ymax = max(prices) + 3
        ax.axvline(now_local, color="r", alpha=0.35, linestyle="-", zorder=2)

        # Prijslijn (step voor blokken)
        ax.step(dates, prices, "#039be5", where="post")

        # Vlak vullen wanneer geen realtime overlay
        if not self.realtime_state:
            ax.fill_between(dates, 0, prices, facecolor="#039be5", alpha=0.25, step="post")

        # Huidige prijslabel
        try:
            ax.text(
                now_local,
                prices[idx],
                "{:.2f}{}".format(prices[idx], self._home.currency),
                fontsize=14,
                zorder=3,
                ha="left",
                va="bottom",
            )
        except Exception:  # robuust tegen rare randgevallen
            pass

        # Lokale extremen labelen (spaarzaam)
        min_spacing = 7 if len(dates) > 25 else 5
        last_i = -1 * min_spacing
        for i in range(1, len(prices) - 1):
            if abs(i - last_i) < min_spacing or abs(i - idx) < min_spacing:
                continue
            if (prices[i - 1] > prices[i] < prices[i + 1]) or (prices[i - 1] < prices[i] > prices[i + 1]):
                last_i = i
                ax.text(
                    dates[i],
                    prices[i],
                    f"{prices[i]:.2f}{self._home.currency}\n@ {dates[i].strftime('%H:%M')}",
                    fontsize=10,
                    va="bottom",
                    zorder=3,
                )

        ax.set_ylim((min(prices) - 0.005, max(prices) + 0.0075))
        ax.set_xlim((dates[0], dates[-1]))
        ax.set_facecolor("white")
        ax.xaxis.set_major_formatter(x_fmt)
        fig.autofmt_xdate()

        # --- Realtime verbruik overlay (ongewijzigd, blijft uurlijkse blokken) ---
        if self.realtime_state is not None:
            hour_to_fetch = 24
            for _hour in list(self._cons_data):
                if _hour.get("consumption") is None:
                    self._cons_data.remove(_hour)
                    continue
                hour_to_fetch = (now_utc - dt_util.parse_datetime(_hour.get("from"))).total_seconds() / 3600
            if hour_to_fetch > 2:
                cons_data = await self._home.get_historic_data(int(hour_to_fetch))
                cons_data = [] if cons_data is None else cons_data
                for key in cons_data:
                    if key in self._cons_data:
                        continue
                    self._cons_data.append(key)

            dates_cons = []
            cons = []
            for _hour in self._cons_data:
                _cons = _hour.get("consumption")
                if _cons is None:
                    continue

                # Centreer staaf in het uur
                date = dt_util.as_local(dt_util.parse_datetime(_hour.get("from"))) + datetime.timedelta(minutes=30)
                if date < dates[0]:
                    continue
                dates_cons.append(date)
                cons.append(_cons)

            ax2 = ax.twinx()
            ax2.grid(False)
            ax2.xaxis.set_major_formatter(x_fmt)
            ax2.vlines(
                x=dates_cons,
                ymin=0,
                ymax=cons,
                color="#039be5",
                edgecolor="#c3d5e8",
                alpha=0.6,
                linewidth=8,
                zorder=5,
            )

            acc_cons_hour = self.realtime_state.attributes.get("accumulatedConsumptionLastHour")
            if acc_cons_hour:
                timestamp = dt_util.parse_datetime(self.realtime_state.attributes.get("timestamp")).replace(
                    minute=30, second=0
                )
                ax2.vlines(
                    [timestamp],
                    0,
                    [acc_cons_hour],
                    color="#68A7C6",
                    linewidth=8,
                    edgecolor="#c3d5e8",
                    alpha=0.35,
                    zorder=5,
                )

        try:
            await self.hass.async_add_executor_job(fig.savefig, self._path)
        except Exception:  # noqa: E731
            _LOGGER.debug("Failed to generate image", exc_info=True)

        plt.close(fig)
        plt.close("all")
