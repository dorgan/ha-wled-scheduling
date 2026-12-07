const cardType = "wled-schedule-calendar";
const defaultEntity = "calendar.wled_schedule";
const dateOnly = /^\d{4}-\d{2}-\d{2}$/;
const dayCell = ':is([role="gridcell"], [role="cell"])[data-date]';
const calendarEvent = ".fc-event, .ha-fc-event";
const hoverDelay = 2000;
const gap = 8;

class WLEDScheduleCalendarCard extends HTMLElement {
  #card;
  #config;
  #hass;
  #layout;
  #loading = false;
  #calendar;
  #anchor;
  #describedElement;
  #closeTimer;
  #pendingHover;
  #observer = new MutationObserver(() => this.#attachCalendar());

  constructor() {
    super();
    this.attachShadow({ mode: "open" }).innerHTML = `
      <style>
        :host { display: block; height: 100%; }
        #card { height: 100%; }
        ha-card p { padding: 0 16px; }
        [hidden] { display: none; }
        .details {
          position: fixed;
          inset: auto;
          z-index: 10;
          box-sizing: border-box;
          width: max-content;
          max-width: min(22rem, calc(100vw - 16px));
          max-height: calc(100vh - 16px);
          overflow: auto;
          margin: 0;
          padding: 12px 16px;
          border: 1px solid var(--divider-color, #ddd);
          border-radius: 12px;
          background: var(--ha-card-background, var(--card-background-color, white));
          color: var(--primary-text-color, #222);
          box-shadow: 0 4px 18px rgb(0 0 0 / 24%);
          font: 400 0.875rem/1.45 var(--primary-font-family, sans-serif);
          overflow-wrap: anywhere;
        }
        strong { display: block; margin-bottom: 6px; }
        .entries section + section {
          margin-top: 8px;
          padding-top: 8px;
          border-top: 1px solid var(--divider-color, #ddd);
        }
        dl { margin: 0; display: grid; grid-template-columns: auto 1fr; gap: 2px 12px; }
        dt { color: var(--secondary-text-color, #555); }
        dd { margin: 0; }
      </style>
      <div id="card"></div>
      <div class="details" popover="manual" role="tooltip" hidden>
        <strong></strong>
        <div class="entries"></div>
      </div>
    `;
    this.#tooltip.addEventListener("pointerenter", this.#cancelClose);
    this.#tooltip.addEventListener("pointerleave", () => this.#queueClose());
  }

  static getStubConfig(hass) {
    const entity = Object.values(hass?.entities ?? {}).find(
      (item) => item.platform === "wled_schedule" && item.entity_id.startsWith("calendar."),
    );
    return {
      title: "WLED light schedule",
      initial_view: "listWeek",
      entities: [entity?.entity_id ?? defaultEntity],
    };
  }

  setConfig(config) {
    const entities = config.entities ?? [defaultEntity];
    if (!Array.isArray(entities) || !entities.length) {
      throw new Error("Select at least one calendar entity.");
    }
    this.#config = {
      initial_view: "listWeek",
      ...config,
      entities,
      type: "calendar",
    };
    if (this.#card) {
      this.#hide();
      this.#card.setConfig(this.#config);
    } else if (this.isConnected) {
      this.#loadCard();
    }
  }

  set hass(hass) {
    this.#hass = hass;
    if (this.#card) this.#card.hass = hass;
  }

  set layout(layout) {
    this.#layout = layout;
    if (this.#card) this.#card.layout = layout;
  }

  getCardSize() {
    return this.#card?.getCardSize?.() ?? 12;
  }

  getGridOptions() {
    return this.#card?.getGridOptions?.() ?? {
      rows: 6, columns: 12, min_rows: 4, min_columns: 4,
    };
  }

  connectedCallback() {
    if (this.#card) this.#observeCard();
    else this.#loadCard();
  }

  disconnectedCallback() {
    this.#observer.disconnect();
    this.#hide();
  }

  get #tooltip() {
    return this.shadowRoot.querySelector(".details");
  }

  async #loadCard() {
    if (this.#loading || !this.#config) return;
    this.#loading = true;
    const container = this.shadowRoot.getElementById("card");
    try {
      const helpers = await window.loadCardHelpers();
      const config = this.#config;
      const card = await helpers.createCardElement(config);
      if (!customElements.get(card.localName)) {
        await customElements.whenDefined(card.localName);
        customElements.upgrade(card);
      }
      if (this.#config !== config) card.setConfig(this.#config);
      card.hass = this.#hass;
      card.layout = this.#layout;
      this.#card = card;
      container.replaceChildren(card);
      if (this.isConnected) this.#observeCard();
    } catch (error) {
      const card = document.createElement("ha-card");
      const message = document.createElement("p");
      message.textContent = `Could not load the calendar card. ${error.message}`;
      card.append(message);
      container.replaceChildren(card);
    } finally {
      this.#loading = false;
    }
  }

  #observeCard() {
    // Only observe this card. Home Assistant continues to fetch and display its events.
    const root = this.#card.shadowRoot;
    if (!root) return;
    this.#observer.observe(root, { childList: true, subtree: true });
    this.#attachCalendar();
  }

  #attachCalendar() {
    const calendar = this.#card.shadowRoot.querySelector("ha-full-calendar");
    if (!calendar || calendar === this.#calendar) return;
    this.#hide();
    this.#calendar = calendar;
    calendar.addEventListener("view-changed", () => this.#hide());
    calendar.updateComplete.then(() => this.#attachDayDetails(calendar));
    const hoverOptions = {
      eventInteractive: true,
      eventMouseEnter: ({ el, event }) => {
        if (matchMedia("(any-hover: hover)").matches) {
          this.#queueHover(el, () => this.#show(el, event));
        }
      },
      eventMouseLeave: ({ el }) => this.#leaveHover(el),
      eventDidMount: ({ el, event }) => {
        el.addEventListener("focusin", ({ target }) => {
          if (target.matches(":focus-visible")) this.#show(el, event, target);
        });
        el.addEventListener("focusout", () => {
          if (el === this.#anchor && !el.matches(":hover")) this.#queueClose();
        });
        el.addEventListener("click", () => this.#hide());
      },
      eventWillUnmount: ({ el }) => {
        if (el === this.#pendingHover?.anchor) this.#cancelHover();
        if (el === this.#anchor) this.#hideDetails();
      },
    };
    if ("options" in calendar) {
      calendar.options = { ...calendar.options, ...hoverOptions };
    } else {
      // Core 2025.12 exposes the FullCalendar instance without a reactive
      // options property. Limit the fallback to the instance this card owns.
      let instance;
      const applyOptions = () => {
        if (!calendar.calendar || calendar.calendar === instance) return;
        instance = calendar.calendar;
        for (const [key, value] of Object.entries(hoverOptions)) {
          instance.setOption(key, value);
        }
      };
      calendar.addEventListener("view-changed", applyOptions);
      calendar.updateComplete.then(applyOptions);
    }
  }

  #attachDayDetails(calendar) {
    const root = calendar.shadowRoot;
    root?.addEventListener("pointerover", (event) => {
      if (event.pointerType === "touch" || !matchMedia("(any-hover: hover)").matches
          || calendar.calendar?.view.type !== "dayGridMonth") return;
      const cell = event.target.closest(dayCell);
      if (!cell || event.target.closest(calendarEvent)) return;
      this.#queueHover(cell, () => {
        const day = cell.dataset.date;
        // Use the event source to include hidden and overnight events.
        const events = this.#eventsOnDay(day, calendar.events ?? []);
        if (events.length) {
          const details = events.map((item) => this.#eventDetails(item));
          this.#showDetails(cell, this.#formatDate(day, true), details);
        } else {
          this.#hideDetails();
        }
      });
    });
    root?.addEventListener("pointerout", (event) => {
      const cell = event.target.closest(dayCell);
      if (cell && (!cell.contains(event.relatedTarget) || event.relatedTarget?.closest?.(calendarEvent))) {
        this.#leaveHover(cell);
      }
    });
  }

  #eventsOnDay(day, events) {
    const formatter = new Intl.DateTimeFormat("en", {
      timeZone: this.#timeZone,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hourCycle: "h23",
    });
    const localBoundary = (value) => {
      if (!value) return null;
      if (dateOnly.test(value)) return { day: value, midnight: true };
      const date = new Date(value);
      if (!Number.isFinite(date.getTime())) return null;
      const parts = Object.fromEntries(
        formatter.formatToParts(date).map(({ type, value }) => [type, value]),
      );
      return {
        day: `${parts.year}-${parts.month}-${parts.day}`,
        midnight: parts.hour === "00" && parts.minute === "00" && parts.second === "00"
          && date.getUTCMilliseconds() === 0,
      };
    };

    return events.filter(({ start, end }) => {
      const first = localBoundary(start);
      if (!first || first.day > day) return false;
      const last = localBoundary(end);
      // End times are exclusive. An event ending at midnight belongs only
      // to the preceding days, including events spanning a clock change.
      return last ? day < last.day || (day === last.day && !last.midnight) : day === first.day;
    }).sort((first, second) => new Date(first.start) - new Date(second.start));
  }

  get #timeZone() {
    return this.#hass?.locale?.time_zone === "local" ? undefined : this.#hass?.config?.time_zone;
  }

  #formatDate(value, allDay = false) {
    if (!value) return "";
    const date = new Date(value);
    if (!Number.isFinite(date.getTime())) return "";
    const locale = this.#hass?.locale;
    const options = allDay
      ? { dateStyle: "medium", timeZone: "UTC" }
      : { dateStyle: "medium", timeStyle: "short", timeZone: this.#timeZone };
    if (!allDay && ["12", "24"].includes(locale?.time_format)) {
      options.hour12 = locale.time_format === "12";
    }
    return new Intl.DateTimeFormat(locale?.language ?? this.#hass?.language, options).format(date);
  }

  #show(anchor, event, describedElement = anchor) {
    const { title, rows } = this.#eventDetails(event);
    this.#showDetails(anchor, title, [{ rows }], describedElement);
  }

  #eventDetails(event) {
    const data = event.extendedProps?.eventData ?? event.eventData ?? {};
    const startValue = data.dtstart ?? event.startStr ?? event.start;
    const endValue = data.dtend ?? event.endStr ?? event.end;
    const allDay = event.allDay ?? dateOnly.test(startValue);
    const rows = [
      ["Schedule", data.description],
      ["Starts", this.#formatDate(startValue, allDay)],
      ["Ends", this.#formatDate(endValue, allDay)],
      ["Location", data.location],
    ].filter(([, value]) => value);
    return { title: event.title, rows };
  }

  #showDetails(anchor, heading, entries, describedElement = anchor) {
    this.#cancelHover();
    this.#cancelClose();
    const sections = entries.map(({ title, rows }) => {
      const section = document.createElement("section");
      if (title) {
        const name = document.createElement("strong");
        name.textContent = title;
        section.append(name);
      }
      const details = document.createElement("dl");
      for (const [label, value] of rows) {
        const term = document.createElement("dt");
        const detail = document.createElement("dd");
        term.textContent = label;
        detail.textContent = value;
        details.append(term, detail);
      }
      section.append(details);
      return section;
    });
    const tooltip = this.#tooltip;
    tooltip.querySelector("strong").textContent = heading;
    tooltip.querySelector(".entries").replaceChildren(...sections);
    if (this.#describedElement !== describedElement) {
      this.#describedElement?.removeAttribute("aria-description");
    }
    this.#anchor = anchor;
    this.#describedElement = describedElement;
    describedElement.setAttribute(
      "aria-description",
      entries.flatMap(({ title, rows }) => [
        title,
        ...rows.map(([label, value]) => `${label}: ${value}`),
      ].filter(Boolean)).join(". "),
    );
    tooltip.hidden = false;
    if (tooltip.showPopover && !tooltip.matches(":popover-open")) tooltip.showPopover();
    document.addEventListener("keydown", this.#escape);
    window.addEventListener("resize", this.#position);
    window.addEventListener("scroll", this.#position, true);
    this.#position();
  }

  #position = () => {
    if (!this.#anchor?.isConnected) {
      this.#hide();
      return;
    }
    const tooltip = this.#tooltip;
    const anchor = this.#anchor.getBoundingClientRect();
    if (anchor.bottom < 0 || anchor.top > window.innerHeight) {
      this.#hide();
      return;
    }
    const { width, height } = tooltip.getBoundingClientRect();
    const top = anchor.bottom + gap + height <= window.innerHeight
      ? anchor.bottom + gap
      : anchor.top - height - gap;
    tooltip.style.top = `${Math.max(gap, Math.min(top, window.innerHeight - height - gap))}px`;
    tooltip.style.left = `${Math.max(gap, Math.min(anchor.left, window.innerWidth - width - gap))}px`;
  };

  #escape = (event) => {
    if (event.key === "Escape") this.#hide();
  };

  #queueHover(anchor, show) {
    if (anchor === this.#pendingHover?.anchor) return;
    this.#cancelHover();
    if (anchor === this.#anchor) {
      this.#cancelClose();
      return;
    }
    const timer = window.setTimeout(() => {
      this.#pendingHover = undefined;
      if (anchor.isConnected && anchor.matches(":hover")) show();
    }, hoverDelay);
    this.#pendingHover = { anchor, timer };
  }

  #leaveHover(anchor) {
    if (anchor === this.#pendingHover?.anchor) this.#cancelHover();
    if (anchor === this.#anchor) this.#queueClose();
  }

  #cancelHover() {
    if (this.#pendingHover) {
      window.clearTimeout(this.#pendingHover.timer);
      this.#pendingHover = undefined;
    }
  }

  #cancelClose = () => {
    window.clearTimeout(this.#closeTimer);
  };

  #queueClose() {
    this.#cancelClose();
    this.#closeTimer = window.setTimeout(() => {
      const focused = this.#anchor?.matches(":focus-visible")
        || this.#anchor?.querySelector(":focus-visible");
      if (!focused) this.#hideDetails();
    }, 160);
  }

  #hide() {
    this.#cancelHover();
    this.#hideDetails();
  }

  #hideDetails() {
    this.#cancelClose();
    const tooltip = this.#tooltip;
    if (tooltip.hidePopover && tooltip.matches(":popover-open")) tooltip.hidePopover();
    tooltip.hidden = true;
    this.#describedElement?.removeAttribute("aria-description");
    this.#describedElement = undefined;
    this.#anchor = undefined;
    document.removeEventListener("keydown", this.#escape);
    window.removeEventListener("resize", this.#position);
    window.removeEventListener("scroll", this.#position, true);
  }
}

if (!customElements.get(cardType)) {
  customElements.define(cardType, WLEDScheduleCalendarCard);
  window.customCards ??= [];
  window.customCards.push({
    type: cardType,
    name: "WLED Schedule Calendar",
    description: "Calendar with preset and schedule details on hover.",
  });
}
