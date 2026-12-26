"""Time zones under all the names that calendars, computers and people use for them."""

from __future__ import annotations

import os
import zoneinfo
from functools import lru_cache
from importlib import resources
from zoneinfo import ZoneInfo

_USUAL_NAMES = dict(pair.split("=") for pair in (
    # Renamed cities and old names. Some systems have only the new ones, older systems only the old ones.
    "Europe/Kiev=Europe/Kyiv|Europe/Kyiv=Europe/Kiev|Asia/Calcutta=Asia/Kolkata|Asia/Saigon=Asia/Ho_Chi_Minh|Asia/Katmandu=Asia/Kathmandu|"
    "Asia/Rangoon=Asia/Yangon|Asia/Dacca=Asia/Dhaka|Asia/Macao=Asia/Macau|Asia/Thimbu=Asia/Thimphu|Asia/Ulan_Bator=Asia/Ulaanbaatar|"
    "Asia/Ashkhabad=Asia/Ashgabat|Asia/Ujung_Pandang=Asia/Makassar|America/Buenos_Aires=America/Argentina/Buenos_Aires|"
    "America/Cordoba=America/Argentina/Cordoba|America/Mendoza=America/Argentina/Mendoza|America/Godthab=America/Nuuk|"
    "America/Indianapolis=America/Indiana/Indianapolis|America/Louisville=America/Kentucky/Louisville|US/Eastern=America/New_York|"
    "US/Central=America/Chicago|US/Mountain=America/Denver|US/Arizona=America/Phoenix|US/Pacific=America/Los_Angeles|US/Alaska=America/Anchorage|"
    "US/Hawaii=Pacific/Honolulu|EST5EDT=America/New_York|CST6CDT=America/Chicago|MST7MDT=America/Denver|PST8PDT=America/Los_Angeles|"
    # What Outlook and Exchange say, without " Standard Time" (from the Unicode CLDR).
    "AUS Central=Australia/Darwin|AUS Eastern=Australia/Sydney|Afghanistan=Asia/Kabul|Alaskan=America/Anchorage|Alberta=America/Edmonton|"
    "Aleutian=America/Adak|Altai=Asia/Barnaul|Arab=Asia/Riyadh|Arabian=Asia/Dubai|Arabic=Asia/Baghdad|Argentina=America/Argentina/Buenos_Aires|"
    "Astrakhan=Europe/Astrakhan|Atlantic=America/Halifax|Aus Central W.=Australia/Eucla|Azerbaijan=Asia/Baku|Azores=Atlantic/Azores|Bahia=America/Bahia|"
    "Bangladesh=Asia/Dhaka|Belarus=Europe/Minsk|Bougainville=Pacific/Bougainville|British Columbia=America/Vancouver|Canada Central=America/Regina|"
    "Cape Verde=Atlantic/Cape_Verde|Caucasus=Asia/Yerevan|Cen. Australia=Australia/Adelaide|Central America=America/Guatemala|Central Asia=Asia/Bishkek|"
    "Central Brazilian=America/Cuiaba|Central Europe=Europe/Budapest|Central European=Europe/Warsaw|Central Pacific=Pacific/Guadalcanal|"
    "Central=America/Chicago|Central (Mexico)=America/Mexico_City|Chatham Islands=Pacific/Chatham|China=Asia/Shanghai|Cuba=America/Havana|"
    "Dateline=Etc/GMT+12|E. Africa=Africa/Nairobi|E. Australia=Australia/Brisbane|E. Europe=Europe/Chisinau|E. South America=America/Sao_Paulo|"
    "Easter Island=Pacific/Easter|Eastern=America/New_York|Eastern (Mexico)=America/Cancun|Egypt=Africa/Cairo|Ekaterinburg=Asia/Yekaterinburg|"
    "FLE=Europe/Helsinki|Fiji=Pacific/Fiji|GMT=Europe/London|GTB=Europe/Bucharest|Georgian=Asia/Tbilisi|Greenland=America/Nuuk|"
    "Greenwich=Atlantic/Reykjavik|Haiti=America/Port-au-Prince|Hawaiian=Pacific/Honolulu|India=Asia/Kolkata|Iran=Asia/Tehran|Israel=Asia/Jerusalem|"
    "Jordan=Asia/Amman|Kaliningrad=Europe/Kaliningrad|Korea=Asia/Seoul|Libya=Africa/Tripoli|Line Islands=Pacific/Kiritimati|Lord Howe=Australia/Lord_Howe|"
    "Magadan=Asia/Magadan|Magallanes=America/Punta_Arenas|Manitoba=America/Winnipeg|Marquesas=Pacific/Marquesas|Mauritius=Indian/Mauritius|"
    "Middle East=Asia/Beirut|Montevideo=America/Montevideo|Morocco=Africa/Casablanca|Mountain=America/Denver|Mountain (Mexico)=America/Mazatlan|"
    "Myanmar=Asia/Yangon|N. Central Asia=Asia/Novosibirsk|Namibia=Africa/Windhoek|Nepal=Asia/Kathmandu|New Zealand=Pacific/Auckland|"
    "Newfoundland=America/St_Johns|Norfolk=Pacific/Norfolk|North Asia East=Asia/Irkutsk|North Asia=Asia/Krasnoyarsk|North Korea=Asia/Pyongyang|"
    "Omsk=Asia/Omsk|Pacific SA=America/Santiago|Pacific=America/Los_Angeles|Pacific (Mexico)=America/Tijuana|Pakistan=Asia/Karachi|"
    "Paraguay=America/Asuncion|Qyzylorda=Asia/Qyzylorda|Romance=Europe/Paris|Russia Time Zone 10=Asia/Srednekolymsk|Russia Time Zone 11=Asia/Kamchatka|"
    "Russia Time Zone 3=Europe/Samara|Russian=Europe/Moscow|SA Eastern=America/Cayenne|SA Pacific=America/Bogota|SA Western=America/La_Paz|"
    "SE Asia=Asia/Bangkok|Saint Pierre=America/Miquelon|Sakhalin=Asia/Sakhalin|Samoa=Pacific/Apia|Sao Tome=Africa/Sao_Tome|Saratov=Europe/Saratov|"
    "Singapore=Asia/Singapore|South Africa=Africa/Johannesburg|South Sudan=Africa/Juba|Sri Lanka=Asia/Colombo|Sudan=Africa/Khartoum|Syria=Asia/Damascus|"
    "Taipei=Asia/Taipei|Tasmania=Australia/Hobart|Tocantins=America/Araguaina|Tokyo=Asia/Tokyo|Tomsk=Asia/Tomsk|Tonga=Pacific/Tongatapu|"
    "Transbaikal=Asia/Chita|Turkey=Europe/Istanbul|Turks And Caicos=America/Grand_Turk|US Eastern=America/Indiana/Indianapolis|"
    "US Mountain=America/Phoenix|UTC=Etc/UTC|UTC+12=Etc/GMT-12|UTC+13=Etc/GMT-13|UTC-02=Etc/GMT+2|UTC-08=Etc/GMT+8|UTC-09=Etc/GMT+9|UTC-11=Etc/GMT+11|"
    "Ulaanbaatar=Asia/Ulaanbaatar|Venezuela=America/Caracas|Vladivostok=Asia/Vladivostok|Volgograd=Europe/Volgograd|W. Australia=Australia/Perth|"
    "W. Central Africa=Africa/Lagos|W. Europe=Europe/Berlin|W. Mongolia=Asia/Hovd|West Asia=Asia/Tashkent|West Bank=Asia/Hebron|"
    "West Pacific=Pacific/Port_Moresby|Yakutsk=Asia/Yakutsk|Yukon=America/Whitehorse"
).split("|"))


@lru_cache(maxsize=1)
def _first_words(folders: tuple[str, ...]) -> frozenset[str]:
    """How the names begin, as `europe`. A calendar can hold 100,000 odd ones, and each would cost several looks at the disk."""
    names = {name for folder in folders if os.path.isdir(folder) for name in os.listdir(folder)}
    try:
        names |= {entry.name for entry in resources.files("tzdata.zoneinfo").iterdir()}
    except ImportError:
        pass
    return frozenset(name.lower() for name in names)  # on a Mac the case of a file does not matter


@lru_cache(maxsize=512)
def find_zone(name: str) -> ZoneInfo | None:
    """The time zone of this name, which can also be one of Windows, an old one, or stand after a path as in Thunderbird."""
    parts = name.split("/")
    after = ["/".join(parts[-n:]) for n in (3, 2, 1)] if name.startswith("/") else []
    for said in (name, *after):
        for known in filter(None, (said, _USUAL_NAMES.get(said.replace(" Standard Time", "")))):
            if known.partition("/")[0].lower() not in _first_words(zoneinfo.TZPATH):
                continue
            try:
                return ZoneInfo(known)
            except (KeyError, ValueError, OSError):  # not known here, or the name of a folder
                continue
    return None
