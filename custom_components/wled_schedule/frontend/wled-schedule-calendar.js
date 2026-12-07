const cardType = "wled-schedule-calendar";
const defaultEntity = "calendar.wled_schedule";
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
        dl { margin: 0; display: grid; grid-template-columns: auto 1fr; gap: 2px 12px; }
        dt { color: var(--secondary-text-color, #555); }
        dd { margin: 0; }
      </style>
      <div id="card"></div>
      <div class="details" popover="manual" role="tooltip" hidden>
        <strong></strong>
        <dl></dl>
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
    const hoverOptions = {
      eventInteractive: true,
      eventMouseEnter: ({ el, event }) => {
        if (matchMedia("(any-hover: hover)").matches) this.#show(el, event);
      },
      eventMouseLeave: ({ el }) => {
        if (el === this.#anchor) this.#queueClose();
      },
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
        if (el === this.#anchor) this.#hide();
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

  #formatDate(value, allDay = false) {
    if (!value) return "";
    const date = new Date(value);
    if (!Number.isFinite(date.getTime())) return "";
    const locale = this.#hass?.locale;
    const timeZone = locale?.time_zone === "local" ? undefined : this.#hass?.config?.time_zone;
    const options = allDay
      ? { dateStyle: "medium", timeZone: "UTC" }
      : { dateStyle: "medium", timeStyle: "short", timeZone };
    if (!allDay && ["12", "24"].includes(locale?.time_format)) {
      options.hour12 = locale.time_format === "12";
    }
    return new Intl.DateTimeFormat(locale?.language ?? this.#hass?.language, options).format(date);
  }

  #show(anchor, event, describedElement = anchor) {
    this.#cancelClose();
    const data = event.extendedProps?.eventData ?? {};
    const start = this.#formatDate(data.dtstart ?? event.startStr, event.allDay);
    const end = this.#formatDate(data.dtend ?? event.endStr, event.allDay);
    const rows = [
      ["Schedule", data.description],
      ["Starts", start],
      ["Ends", end],
      ["Location", data.location],
    ].filter(([, value]) => value);
    const details = [];
    for (const [label, value] of rows) {
      const term = document.createElement("dt");
      const detail = document.createElement("dd");
      term.textContent = label;
      detail.textContent = value;
      details.push(term, detail);
    }

    const tooltip = this.#tooltip;
    tooltip.querySelector("strong").textContent = event.title;
    tooltip.querySelector("dl").replaceChildren(...details);
    if (this.#describedElement !== describedElement) {
      this.#describedElement?.removeAttribute("aria-description");
    }
    this.#anchor = anchor;
    this.#describedElement = describedElement;
    describedElement.setAttribute(
      "aria-description",
      rows.map(([label, value]) => `${label}: ${value}`).join(". "),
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

  #cancelClose = () => {
    window.clearTimeout(this.#closeTimer);
  };

  #queueClose() {
    this.#cancelClose();
    this.#closeTimer = window.setTimeout(() => {
      const focused = this.#anchor?.matches(":focus-visible")
        || this.#anchor?.querySelector(":focus-visible");
      if (!focused) this.#hide();
    }, 160);
  }

  #hide() {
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
