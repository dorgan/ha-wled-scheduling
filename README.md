# WLED Schedule

![WLED Schedule icon](custom_components/wled_schedule/brand/icon.png)

Turn on one or more WLED controllers on holidays, on custom dates, or on a daily default schedule. Apply a preset saved on each controller and turn the lights off at the end of the scheduled window. Set up and edit schedules in Home Assistant.

## Install

WLED Schedule targets Home Assistant 2025.12 and later. Add your controllers to Home Assistant's WLED integration first. Save your lighting presets in WLED with the lights on and check that they appear in the controller's **Preset** entity. [WLED integration documentation](https://www.home-assistant.io/integrations/wled/)

### Install through Marketplace or HACS

1. Open this repository in your Home Assistant instance. [Open WLED Schedule in Home Assistant](https://my.home-assistant.io/redirect/hacs_repository/?owner=dorgan&repository=ha-wled-scheduling&category=integration)
2. Add the custom repository and install **WLED Schedule**. If prompted for the repository type, select **Integration**.
3. Restart Home Assistant. Open **Settings → Devices & services → Add integration** and search for **WLED Schedule**.

To enter the repository manually, go to **Settings → Marketplace → Add from link** on Home Assistant 2026.11 or later. On earlier versions with HACS installed, open **HACS → ⋮ → Custom repositories**. Enter `dorgan/ha-wled-scheduling` in Marketplace or use its full GitHub URL in HACS. [Marketplace instructions](https://www.home-assistant.io/integrations/marketplace/#custom-repositories), [HACS instructions](https://www.hacs.xyz/docs/faq/custom_repositories/)

### Install manually

1. Copy the `wled_schedule` folder into `custom_components` in your Home Assistant configuration directory. Create `custom_components` if needed. The resulting path on Home Assistant OS is `/config/custom_components/wled_schedule/manifest.json`.
2. Restart Home Assistant.
3. Open **Settings → Devices & services → Add integration** and search for **WLED Schedule**.

### Update an installed copy

- In **Marketplace**, open **WLED Schedule → ⋮ → Refresh information**. Install the update from the repository page or **Settings → Updates**. [Marketplace update instructions](https://www.home-assistant.io/integrations/marketplace/#keeping-installations-up-to-date)
- In **HACS**, open **WLED Schedule → ⋮ → Update information**, then choose **Redownload** and select the latest available version. [HACS repository controls](https://www.hacs.xyz/docs/use/repositories/dashboard/)
- For a manual install, replace the `custom_components/wled_schedule` folder with the updated copy.

Restart Home Assistant after updating. Your existing schedule entries stay in Home Assistant.

## Add a schedule

1. Enter a schedule name and select one or more WLED lights. If your presets change the number of segments, enable **Add 'Main' control even with single LED segment** in the WLED integration's options to keep a single power entity for every preset.
2. Set **Repeat** to a holiday, custom dates, or **Default (every day)**. Choose when the lights turn on and off.
3. Choose a preset for each selected controller. All selected controllers share the schedule's dates and times.

To edit or pause a schedule, open its menu on the **WLED Schedule** integration page and choose **Reconfigure** or **Disable**.

| Schedule | Example |
| --- | --- |
| Holiday | Choose **Memorial Day (US)** to run every year on the last Monday in May. |
| Holiday with offsets | Choose **Christmas** and enter a start offset of `-24` to start on December 1. An end offset of `0` includes Christmas Day. |
| Range between holidays | Choose **Thanksgiving (US)** as the start holiday, `1` as the start offset, and **New Year's Eve** as the end holiday. An end offset of `0` includes December 31. |
| Hanukkah | Choose **Hanukkah** and leave both offsets at `0` to run all eight nights. The first night follows the Hebrew calendar. [Hanukkah dates](https://www.hebcal.com/holidays/chanukah) |
| Annual custom dates | Enter `12-28` through `01-03` for a window that repeats across New Year's each year. |
| One-time custom dates | Pick a date for a party, or pick a start and end date for a weekend. |
| Default (every day) | Use a warm white preset from sunset to 11 p.m. when the controller has no active holiday or custom-date schedule. |

Date ranges include both dates. Leave the end date blank for a single custom date. For a holiday range, the end uses the next adjusted occurrence of the selected end holiday on or after the adjusted start. Leave the end holiday blank to use the last day of the start holiday.

### Start at sunset

Edit a schedule and set **Turn on** to **Sunset**. For lights that turn off at 11 p.m., set **Turn off** to **Fixed time** and enter 11 p.m. on the next screen. **Sunrise** and **Sunset** use Home Assistant's location and time zone, so the times change throughout the season. The schedule skips an occurrence if it needs a solar event that does not occur.

When the shutoff falls earlier in the day than the start, the lights stay on past midnight. A New Year's Eve schedule that runs from **Sunset** until 1 a.m. ends on January 1.

### Start from an automation

1. Edit a schedule and set **Turn on** to **Home Assistant automation**. Choose a fixed time, sunrise, or sunset for **Turn off**.
2. Create a Home Assistant automation with a trigger, such as motion, arrival, or a button press. [Home Assistant automation triggers](https://www.home-assistant.io/docs/automation/trigger/)
3. Add the WLED Schedule **Activate schedule** action and select the schedule. You can also call `wled_schedule.activate` from a script.

Dated schedules can start only on their configured dates. A default schedule can start on any date. The lights run until the next occurrence of the selected shutoff. A trigger at 8 p.m. with a 1 a.m. shutoff runs until 1 a.m. the next morning. Use **Deactivate schedule** to end the current run early. An automation-triggered run follows the same preset priority as other schedules.

### Overlapping schedules

A holiday or custom-date schedule takes precedence over a default schedule on the same controller. When it ends, the default preset resumes if its window is still open. Controllers outside the holiday or custom-date schedule can continue using their own active presets.

When two dated schedules overlap on the same controller, the schedule covering fewer calendar dates takes precedence. A Hanukkah schedule can override a Christmas season during its active hours. When date spans are equal, the later daily start wins, followed by the more recently created schedule. The light turns off after the last active window ends.

After a restart, Home Assistant applies any currently scheduled preset and catches up on missed shutoffs for lights the integration had turned on. If a controller is unavailable at a transition, the integration retries while that preset is still scheduled or its shutoff is pending. Manual changes during a window stay in effect until the next scheduled change or a Home Assistant restart.

### Check a schedule

Create a one-time schedule for today with an on time a few minutes ahead. Select the preset you want to check and choose an off time shortly after. Confirm the controller turns on, displays that preset, and turns off at the end of the window.

## Show schedules on a dashboard

Edit a dashboard, add Home Assistant's **Calendar** card, and select **WLED Schedule**. Use the list view to see the next seven days, or switch to the month view for a wider look. [Home Assistant Calendar card](https://www.home-assistant.io/dashboards/calendar/)

```yaml
type: calendar
title: WLED light schedule
initial_view: listWeek
entities:
  - calendar.wled_schedule
```

Each event shows the controller, preset, and scheduled start and end times. A schedule with multiple controllers can show a separate event for each controller. When holiday or custom-date schedules overlap, the calendar shows when each preset is scheduled to run. The calendar omits default schedules. For an automation-triggered dated schedule, the calendar can show the most recent run after the trigger fires. Edit schedules through the **WLED Schedule** integration in **Settings → Devices & services**.

### Preview event details on hover

Use the **WLED Schedule Calendar** card to see the controller, preset, schedule name, and start and end times. Hold the pointer over an event for two seconds to see its details, or focus it with the keyboard to see them immediately. In **Month** view, hold the pointer over the date square outside its event markers for two seconds to see every schedule active that day. This includes overnight schedules that continue into the morning. Click or tap an event to open the regular Home Assistant details dialog.

1. Open **Settings → Dashboards → ⋮ → Resources**. Add `/wled_schedule/frontend/wled-schedule-calendar.js` as a **JavaScript module**, then reload your browser. [Home Assistant dashboard resources](https://contributors.home-assistant.io/frontend/custom-ui/resources/#register-it)
2. Add the **WLED Schedule Calendar** card to your dashboard. To update an existing Calendar card, open its YAML editor and change its type to `custom:wled-schedule-calendar`.

```yaml
type: custom:wled-schedule-calendar
title: WLED light schedule
initial_view: listWeek
entities:
  - calendar.wled_schedule
```

## Run the tests

Use Python 3.13 from this directory. The integration tests run Home Assistant Core and simulate WLED's HTTP responses.

```sh
python3.13 -m venv .venv
.venv/bin/python -m pip install homeassistant==2025.12.5 wled==0.21.0 litellm==1.80.0 pyluach==2.3.0
LITELLM_LOCAL_MODEL_COST_MAP=True .venv/bin/python -m unittest discover -s tests -v
```

## Publish a release

1. Push the feature changes to `main`.
2. In GitHub, open **Actions → Release → Run workflow**. Keep `main` selected and choose a patch, minor, or major increment. The default is patch.
3. Open the release link in the run summary. The release notes list every commit since the previous stable release with links to the commits and the full comparison. HACS and Marketplace install the integration from the stable release tag. [Marketplace release format](https://contributors.home-assistant.io/marketplace/guides/releases/#publish-github-releases), [HACS version detection](https://www.hacs.xyz/docs/publish/start/#versions)

The workflow starts from the higher of the manifest version and the latest stable release version. It increments the manifest, tests the exact release commit, and pushes the commit and version tag before publishing the GitHub Release. If publication fails after the push, rerun the same workflow run to finish that release. Pull `main` after publishing to pick up the version commit.

# ha-wled-scheduling
