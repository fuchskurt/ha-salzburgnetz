"""Constants for the Salzburg Netz smart meter integration."""

from zoneinfo import ZoneInfo

DOMAIN = "salzburgnetz"
LOCAL_TZ = ZoneInfo("Europe/Vienna")

# What is imported, and the name of its statistic.
CONSUMPTION = "consumption"
FEED_IN = "feed_in"
COST = "cost"
KINDS = {CONSUMPTION: "consumption", FEED_IN: "feed-in"}

API_BASE = "https://api.salzburgnetz.at/api/v1"

CONF_API_KEY = "api_key"
CONF_GPNR = "gpnr"
CONF_ZP = "zp"
# Optional: a sensor with the price per kWh (e.g. from a bookkeeping app). Its
# `valid_from` attribute, if present, says from which day that price applies.
CONF_PRICE_ENTITY = "price_entity"
# Optional, instead of a sensor: a price typed in by hand (cents per kWh, gross).
CONF_PRICE = "price"
CONF_PRICE_FROM = "price_from"
# Optional: cheaper price at night, for tariffs such as Strom Wärme 24.
CONF_PRICE_NIGHT = "price_night"
# Optional: cheaper grid fee on summer days (cents per kWh, gross).
CONF_SUMMER_DISCOUNT = "summer_discount"
# Optional: costs per year that don't depend on consumption (gross).
CONF_FIXED_COSTS = "fixed_costs"
# Prices added for the time before the current one: a list of the price fields.
CONF_PAST_PRICES = "past_prices"
# Form only: put the price into the past prices, and leave the current one alone.
CONF_ADD_PAST = "add_past"
# Time at which the user last asked to forget all earlier prices.
CONF_PRICE_RESET = "price_reset"
# Optional: the first kWh of a calendar year are cheaper. Options keep every
# year as {"2027": {"kwh": 1500, "rabatt": 0.0828}}; the form edits one year.
CONF_CAPS = "caps"
# Attribute of our own price sensor: the price without the cap's discount.
ATTR_BASE_PRICE = "normalpreis"
ATTR_NIGHT_PRICE = "nachtpreis"
ATTR_SUMMER_DISCOUNT = "sommerrabatt"
CONF_CAP_YEAR = "cap_year"
CONF_CAP_KWH = "cap_kwh"
CONF_CAP_DISCOUNT = "cap_discount"

# Data is refreshed once a day and mostly complete by 10-12h (per Salzburg Netz).
SYNC_HOUR = 11
SYNC_MINUTE = 40

# Days re-fetched every day, so late or corrected values get picked up.
RECENT_DAYS = 14
# Long ranges time out at the gateway; 90 days per request works.
CHUNK_DAYS = 90
# The API serves at most three years of load profile data.
HISTORY_DAYS = 3 * 365
# Older 90-day pieces fetched per day while backfilling (the API allows only a
# handful of requests per day, shared with anything else using the same account).
BACKFILL_CHUNKS_PER_DAY = 1
# Days with missing hours are requested again this often, then accepted as missing.
GAP_TRIES = 3
# The API sometimes refuses a correct request, mostly the first one for a long range;
# the same one works a little later. Waiting time before each further try of the day.
RETRY_MINUTES = (1, 10, 30)
# The limit is a daily one, so never wait longer than this.
MAX_BLOCK_HOURS = 24
# ... and never ask again sooner than this.
MIN_BLOCK_HOURS = 1
# Data normally arrives a day late; older than this is worth a hint in the status.
STALE_DAYS = 4

# Highest believable price per kWh; more means a wrong unit.
MAX_PRICE = 5

OBIS_CONSUMPTION = "1-1:1.9.0"
OBIS_FEED_IN = "1-1:2.9.0"
