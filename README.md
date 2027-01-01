# Salzburg Netz Smart Meter for Home Assistant

This integration brings the 15-minute values from your Salzburg Netz smart meter into the Home Assistant **Energy dashboard**. It uses the official API of the Salzburg Netz service portal.

- Once a day at 11:40 it downloads the last 14 days. Salzburg Netz updates the data once a day, and it is mostly complete by 10–12h.
- It then fills in older history, one 90-day piece per day, back to the 3 years the API offers. Days missing after a longer outage are fetched the same way first. Expect about 12 days until the history is complete.
- The 15-minute values are added up per hour, which is the level the Energy dashboard stores.
- It makes at most 2 requests a day, so it stays well inside the API's small daily limit. If Salzburg Netz still says "too many requests", it waits as long as the API asks (1 to 24 hours), then tries again. After any other failed request it tries up to 3 more times that day, after 1, 10 and 30 minutes.
- The data arrives a day late. For live power you need a reader on the meter's customer port.

## What you need

From the Salzburg Netz service portal:

1. **API key:** go to Kundenkonto (bottom left) → Mein Benutzerkonto → scroll to **API Schlüssel**. Enter a name (e.g. "Home Assistant St. Gilgen"), choose the validity (up to 2 years) → **Schlüssel erstellen** → copy it with the copy icon. You can make a separate key for Home Assistant, so it can be deleted on its own later.
2. **Customer number (GPNR):** 8 digits, starts with 1.
3. **Metering point (Zählpunkt):** 33 characters, starts with AT004000…

## Installation

Needs Home Assistant 2026.12 or newer.

### Option A: HACS (gets updates)

1. HACS → ⋮ (top right) → **Custom repositories**.
2. Repository: `https://github.com/fuchskurt/ha-salzburgnetz`, Type: **Integration** → **Add**.
3. Search for **Salzburg Netz Smart Meter** → **Download**.
4. Settings → System → **Restart**.

### Option B: copy the folder

1. Copy the folder `custom_components/salzburgnetz` into the `custom_components` folder of your Home Assistant config. You can do this with the *Samba share* or *Studio Code Server* add-on. The result is `/config/custom_components/salzburgnetz/manifest.json` and so on. Create `custom_components` if it doesn't exist.
2. Settings → System → **Restart**.

## Setup

1. Settings → Devices & services → **Add integration** → search for **Salzburg Netz**.
2. Fill in the Name (e.g. "St. Gilgen"), API key, customer number and metering point → **Submit**.
3. Within a minute it downloads the last 90 days. Check the **St. Gilgen Sync status** sensor: it should say `ok`.

### More than one metering point

Add the integration again for each metering point, for example one for a boiler with its own meter. Give each a different name. The API key and customer number can be the same. Each metering point has its own sensors and statistics, and its own price and price cap under **Configure**. They share the daily limit of your account.

## Add it to the Energy dashboard

1. Settings → Dashboards → **Energy** (or the Energy dashboard → ⋮ → Energy configuration).
2. Under **Electricity grid** → **Add consumption** → choose **St. Gilgen consumption**. It is listed among the statistics, not as a normal sensor.
3. Optional: costs. Because the data is imported a day late, Home Assistant doesn't accept a price sensor or a fixed price here. Instead, let this integration import the costs (next section) and choose **Use a statistic tracking the total costs** → **St. Gilgen cost**. Don't choose the sensor *Current electricity price* there: it is a price per kWh, not the costs. You can choose the cost statistic as soon as you have entered a price.
4. **Save**. Yesterday and earlier show up right away. Today stays empty until tomorrow after 11:40.

## Costs (optional)

The integration can also import the cost of every hour:

1. Settings → Devices & services → Salzburg Netz → **Configure**.
2. Type in your **price per kWh** in cents, including VAT, and the date it applies from. Or choose a **price sensor**, for example one read from your bookkeeping app.
3. If the first kWh of a calendar year are cheaper (price cap, *Preisdeckel*), also enter the year, the number of kWh and the discount per kWh. → **Submit**.
4. A statistic **… cost** (in your Home Assistant currency) appears. Add it in the Energy configuration as described above.

If your tariff has a cheaper night price (Strom Wärme 24), also enter the **night price**. It applies from 22:00 to 06:00, and the first price is then the day price. Enter the cap's discount compared to the day price: within the cap, day and night cost the same.

Two more optional fields bring the costs closer to your bill:
- **Summer discount per kWh:** the grid fee is cheaper from April to September between 10:00 and 16:00. Enter the difference.
- **Fixed costs per year:** base fee, flat grid fee, metering and so on. They are spread evenly over all hours for which there is data, and aren't part of the current price.

Both count from the start date of the current price, not for earlier prices. With a price sensor without `valid_from` they count from now on.

When your price changes, enter the new price with its new start date. Hours before that date keep the old price. To correct a wrong start date, enter the same price with the right date. If an earlier price itself was wrong, turn on **Forget earlier prices and recalculate all costs**. If you remove the price, costs already imported stay and no new ones are added.

To get costs for earlier years, enter the old price with its start date and turn on **Only add this price for the past**. It applies until the next price you have entered, which stays as it is. If there was a price cap, enter it for that year in the same step.

The price cap counts your consumption from 1 January and applies the discount until the kWh are used up. For a new year, open **Configure** again and enter that year; earlier years are kept. Years without an entry get the normal price.

How the price of a sensor is applied:
- The unit can be per kWh or per MWh, in euros or cents (`EUR/kWh`, `ct/kWh`, `EUR/MWh`). Without a unit, or with only `EUR`, it counts as euros per kWh. Prices that can't be right (more than 5 per kWh, or an unknown unit) are ignored, and the Sync status says so. Negative prices are fine.
- If the price sensor has a `valid_from` attribute (a date like `2026-09-01`), the price counts from the start of that day, also for hours already imported. When a new price arrives with a later `valid_from`, the earlier price stays for the hours before it.
- Without `valid_from`, a new price counts from the hour it changes.
- Hours before the first known price get no cost. If the price sensor is unavailable, the last known prices are kept.

A price sensor can also bring the cap along in a `deckel` attribute, which wins over the one typed in for the same year: [`examples/strompreis.yaml`](examples/strompreis.yaml).

## Sensors it adds

| Sensor | Meaning |
|---|---|
| Last full day | kWh of the most recent complete day (date in the attributes) |
| Cost last full day | Cost of that day, including its share of the fixed costs |
| Cost this month, cost this year | Up to the newest data, usually yesterday. The previous month or year is in the attributes. Starts at 0 until the first data of the period arrives |
| Data until | Time of the newest value received |
| Current electricity price | Price per kWh now, including the price cap, for automations, dashboards or as the price sensor of another metering point. Because consumption arrives a day late, it switches about a day after the cap is used up. Unknown without a price |
| Price cap remaining | kWh left at the capped price this year (used kWh and when the cap was reached in the attributes). Unknown without a cap |
| Sync status | `ok`, or what went wrong, for example when no new data has arrived for 4 days. The attributes show how far back the history goes and whether it is complete |

These sensors are only for information. The Energy dashboard reads the hourly statistics directly.

## When the key expires

Keys are valid for up to 2 years. When Salzburg Netz rejects the key, Home Assistant asks for a new one under Settings → Devices & services, and Sync status says *API key rejected*. Create a new key in the portal and paste it there. It downloads again within a minute and fills in the days it missed.

You can also change the key or the customer number at any time: Salzburg Netz → ⋮ → **Reconfigure**.

## Notes

- Removing the integration also deletes its statistics.
- If you also feed electricity into the grid (OBIS 1-1:2.9.0), a second statistic **… feed-in** appears. You can add it under *Return to grid*.
- The daily limit applies to your Salzburg Netz account. If another program uses the same API, it shares that limit. That's why this integration runs at 11:40 and makes only 1–2 requests a day.
- If something doesn't work: Salzburg Netz → ⋮ → **Download diagnostics**. The file contains no key, customer number or metering point.
- Based on [wood29/ha-salzburgnetz](https://github.com/wood29/ha-salzburgnetz).
