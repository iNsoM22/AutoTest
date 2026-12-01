(() => {
  if (window.__autotestObserverInstalled) return;
  window.__autotestObserverInstalled = true;

  const SENSITIVE_RE =
    /(password|passwd|passcode|passphrase|secret|token|api[_-]?key|access[_-]?key|authorization|cookie|session[_-]?id|credit[_-]?card|card[_-]?number|security[_-]?code|private[_-]?key|routing[_-]?number|account[_-]?number|bank[_-]?account|mfa[_-]?code|totp|(?:^|[^a-z0-9])(?:pwd|auth|cvv|cvc|ssn|pin|otp|iban)(?:$|[^a-z0-9]))/i;
  const everSensitiveElements = new WeakSet();
  const DYNAMIC_ID_RE =
    /(?:^[0-9a-f]{8,}$|^[0-9]+$|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|^ember\d+$|^react-[a-z0-9-]+$|^:r[0-9a-z]+:$|^mui-\d+$|^radix-[a-z0-9:-]+$|^headlessui-[a-z0-9:-]+$|^mat-(?:input|select|option|tab|mdc)-\d+$|^cdk-[a-z0-9-]+-\d+$|[_-][0-9a-f]{8,}$|[_-]\d{6,}$|[:]\w+[:])/i;
  const TEST_ID_ATTRS = ["data-testid", "data-test-id", "data-cy", "data-test", "data-qa"];
  const MODIFIER_ONLY_KEYS = new Set(["Control", "Shift", "Alt", "Meta"]);
  const NON_TEXT_INPUT_TYPES = new Set([
    "checkbox",
    "radio",
    "file",
    "button",
    "submit",
    "reset",
    "image",
  ]);
  const MEANINGFUL_KEYS = new Set([
    "Enter",
    "Escape",
    "Tab",
    "Backspace",
    "Delete",
    "ArrowUp",
    "ArrowDown",
    "ArrowLeft",
    "ArrowRight",
    "Home",
    "End",
    "PageUp",
    "PageDown",
  ]);
  const INTERACTIVE_SELECTOR =
    'a, button, input, select, textarea, summary, label, [role="button"], [role="link"], [role="menuitem"], [role="tab"], [role="option"], [role="checkbox"], [role="radio"], [role="switch"], [role="combobox"], [role="slider"], [aria-haspopup], [tabindex]';
  const HOVERABLE_EXTRA_SELECTOR =
    '[title], [aria-describedby], [data-tooltip], [data-bs-toggle], [data-toggle], [draggable="true"]';
  const NOTABLE_MUTATION_SELECTOR =
    'h1, h2, h3, [role="alert"], [role="status"], [role="dialog"], dialog, .toast, .alert, .error, .modal';
  const DRAG_CURSORS = new Set([
    "grab",
    "grabbing",
    "move",
    "ew-resize",
    "ns-resize",
    "nesw-resize",
    "nwse-resize",
    "col-resize",
    "row-resize",
    "all-scroll",
  ]);

  function send(eventType, target, payload) {
    try {
      if (typeof window.__autotestRecordEvent !== "function") return;
      window.__autotestRecordEvent({
        event_type: eventType,
        target: target || {},
        payload: payload || {},
        frame_url: window.location ? window.location.href : "",
        frame_name: window.name || "",
        is_main_frame: window === window.top,
      });
    } catch (_) {
      // Never interfere with page execution.
    }
  }

  function getAssociatedLabel(el) {
    if (!el || el.nodeType !== 1) return "";
    const labelledBy = el.getAttribute("aria-labelledby");
    if (labelledBy) {
      const root =
        typeof el.getRootNode === "function" ? el.getRootNode() : document;
      const parts = labelledBy
        .split(/\s+/)
        .map((id) => {
          if (!id) return "";
          let node = null;
          if (root && typeof root.getElementById === "function") {
            node = root.getElementById(id);
          }
          if (!node) {
            node = document.getElementById(id);
          }
          return node ? cleanText(node.innerText || node.textContent || "") : "";
        })
        .filter(Boolean);
      if (parts.length) return cleanText(parts.join(" "));
    }
    if (el.labels && el.labels.length > 0) {
      const parts = Array.from(el.labels)
        .map((lbl) => cleanText(lbl.innerText || lbl.textContent || ""))
        .filter(Boolean);
      if (parts.length) return cleanText(parts.join(" "));
    }
    return "";
  }

  function isSensitiveName(raw) {
    if (!raw) return false;
    const normalized = String(raw)
      .replace(/([A-Z]+)([A-Z][a-z])/g, "$1_$2")
      .replace(/([a-z0-9])([A-Z])/g, "$1_$2");
    return SENSITIVE_RE.test(normalized);
  }

  function isSensitiveElement(el) {
    if (!el || el.nodeType !== 1) return false;
    if (everSensitiveElements.has(el)) return true;
    const type = (el.getAttribute("type") || "").toLowerCase();
    if (type === "password") {
      everSensitiveElements.add(el);
      return true;
    }
    const autocomplete = (el.getAttribute("autocomplete") || "").toLowerCase();
    if (
      autocomplete.includes("password") ||
      autocomplete.includes("cc-") ||
      autocomplete.includes("one-time-code")
    ) {
      return true;
    }
    const name = el.getAttribute("name") || "";
    const id = el.getAttribute("id") || "";
    const ariaLabel = el.getAttribute("aria-label") || "";
    const label = getAssociatedLabel(el);
    const placeholder = el.getAttribute("placeholder") || "";
    const title = el.getAttribute("title") || "";
    if (
      isSensitiveName(name) ||
      isSensitiveName(id) ||
      isSensitiveName(ariaLabel) ||
      isSensitiveName(label) ||
      isSensitiveName(placeholder) ||
      isSensitiveName(title)
    ) {
      return true;
    }
    for (const attr of TEST_ID_ATTRS) {
      const val = el.getAttribute(attr);
      if (val && isSensitiveName(val)) return true;
    }
    return false;
  }

  function isSensitiveMutationTarget(el) {
    let cur = el;
    let depth = 0;
    while (cur && cur.nodeType === 1 && depth < 3) {
      if (isSensitiveElement(cur)) return true;
      cur = cur.parentElement;
      depth += 1;
    }
    return false;
  }

  function cleanText(raw, maxLen = 120) {
    if (!raw) return "";
    const normalized = String(raw).replace(/\s+/g, " ").trim();
    return normalized.length > maxLen ? normalized.slice(0, maxLen) : normalized;
  }

  function buildCssPath(el) {
    const parts = [];
    let current = el;
    let depth = 0;
    while (current && current.nodeType === 1 && depth < 5) {
      const tag = current.tagName.toLowerCase();
      if (current.id && !DYNAMIC_ID_RE.test(current.id.trim())) {
        parts.unshift(`#${CSS.escape(current.id)}`);
        break;
      }
      let matchedTestAttr = "";
      let matchedTestId = "";
      for (const attr of TEST_ID_ATTRS) {
        const val = current.getAttribute(attr);
        if (val) {
          matchedTestAttr = attr;
          matchedTestId = val;
          break;
        }
      }
      if (matchedTestId) {
        const escapedId = matchedTestId.replace(/\\/g, "\\\\").replace(/"/g, '\\"');
        parts.unshift(`${tag}[${matchedTestAttr}="${escapedId}"]`);
        break;
      }
      let selector = tag;
      if (current.parentElement) {
        const siblings = Array.from(current.parentElement.children).filter(
          (child) => child.tagName === current.tagName
        );
        if (siblings.length > 1) {
          selector += `:nth-of-type(${siblings.indexOf(current) + 1})`;
        }
      }
      parts.unshift(selector);
      current = current.parentElement;
      depth += 1;
    }
    return parts.join(" > ");
  }

  function resolveElement(event, preferInteractive = false) {
    const path = typeof event.composedPath === "function" ? event.composedPath() : [];
    let el = path.find((node) => node && node.nodeType === 1) || event.target;
    if (el && el.nodeType !== 1) el = el.parentElement;
    if (!el || el.nodeType !== 1) return null;
    if (preferInteractive && typeof el.closest === "function") {
      const interactive = el.closest(INTERACTIVE_SELECTOR);
      if (interactive) return interactive;
    }
    return el;
  }

  function resolveHoverElement(event) {
    const el = resolveElement(event, true);
    if (!el) return null;
    if (el.matches && el.matches(INTERACTIVE_SELECTOR)) return el;
    if (typeof el.closest === "function") {
      const extra = el.closest(HOVERABLE_EXTRA_SELECTOR);
      if (extra) return extra;
    }
    try {
      const cursor = window.getComputedStyle(el).cursor;
      if (cursor === "pointer" || DRAG_CURSORS.has(cursor)) return el;
    } catch (_) {
      // Ignore style read failures.
    }
    return null;
  }

  function extractTarget(el) {
    if (!el || el.nodeType !== 1) return {};
    const sensitive = isSensitiveElement(el);
    const tag = el.tagName.toLowerCase();
    const target = {
      tag,
      css_path: buildCssPath(el),
    };
    let testIdAttr = "";
    let testIdVal = "";
    for (const attr of TEST_ID_ATTRS) {
      const val = el.getAttribute(attr);
      if (val) {
        testIdAttr = attr;
        testIdVal = val;
        break;
      }
    }
    const inputType = (el.getAttribute("type") || "").toLowerCase();
    const associatedLabel = getAssociatedLabel(el);
    const attrs = {
      id: el.id || "",
      name: el.getAttribute("name") || "",
      role: el.getAttribute("role") || "",
      aria_label: el.getAttribute("aria-label") || "",
      label: associatedLabel,
      placeholder: el.getAttribute("placeholder") || "",
      input_type: el.getAttribute("type") || "",
      autocomplete: el.getAttribute("autocomplete") || "",
      test_id: testIdVal,
      test_id_attr: testIdAttr,
      alt: el.getAttribute("alt") || "",
      title: el.getAttribute("title") || "",
      href: el.getAttribute("href") || "",
    };
    for (const [k, v] of Object.entries(attrs)) {
      if (v) target[k] = v;
    }
    if (el.isContentEditable) {
      target.contenteditable = true;
    }
    if (!sensitive) {
      if (tag === "input" && (inputType === "submit" || inputType === "button" || inputType === "reset")) {
        const btnText = cleanText(el.value || "");
        if (btnText) target.text = btnText;
      } else if (tag !== "input" && tag !== "textarea") {
        const text = cleanText(el.innerText || el.textContent || "");
        if (text) target.text = text;
      }
    }
    return target;
  }

  // --- Debounced input tracking ---
  let pendingInput = null;
  let pendingInputTimer = null;

  function flushPendingInput() {
    if (pendingInputTimer !== null) {
      clearTimeout(pendingInputTimer);
      pendingInputTimer = null;
    }
    if (!pendingInput) return;
    const item = pendingInput;
    pendingInput = null;
    const debounceMs = Math.min(5000, Math.max(0, Date.now() - (item.startedAt || Date.now())));
    send("input", item.target, { ...item.payload, debounce_ms: debounceMs });
  }

  // --- Debounced scroll (window + scrollable containers) & wheel fallback ---
  let pendingScroll = null;
  let pendingScrollTimer = null;
  let lastWindowScroll = {
    x: Math.round(window.scrollX || 0),
    y: Math.round(window.scrollY || 0),
  };
  const lastElementScroll = new WeakMap();
  let lastNativeScrollAt = 0;

  let pendingWheel = null;
  let pendingWheelTimer = null;

  function flushPendingScroll() {
    if (pendingScrollTimer !== null) {
      clearTimeout(pendingScrollTimer);
      pendingScrollTimer = null;
    }
    if (!pendingScroll) return;
    const item = pendingScroll;
    pendingScroll = null;
    if (item.deltaX === 0 && item.deltaY === 0) return;
    send("scroll", item.target, {
      scroll_x: item.scrollX,
      scroll_y: item.scrollY,
      delta_x: item.deltaX,
      delta_y: item.deltaY,
      target_kind: item.targetKind,
      scroll_kind: "scroll",
      scroll_width: item.scrollWidth,
      scroll_height: item.scrollHeight,
      client_width: item.clientWidth,
      client_height: item.clientHeight,
      is_trusted: item.isTrusted,
      debounce_ms: Math.min(5000, Math.max(0, Date.now() - (item.startedAt || Date.now()))),
    });
  }

  function flushPendingWheel() {
    if (pendingWheelTimer !== null) {
      clearTimeout(pendingWheelTimer);
      pendingWheelTimer = null;
    }
    if (!pendingWheel) return;
    const item = pendingWheel;
    pendingWheel = null;
    // Skip wheel fallback if a native scroll already handled this wheel gesture.
    if (lastNativeScrollAt >= item.startedAt - 20) return;
    if (Math.abs(item.deltaX) < 4 && Math.abs(item.deltaY) < 4) return;
    send("scroll", item.target, {
      scroll_x: Math.round(window.scrollX || 0),
      scroll_y: Math.round(window.scrollY || 0),
      delta_x: Math.round(item.deltaX),
      delta_y: Math.round(item.deltaY),
      x: Math.round(item.x),
      y: Math.round(item.y),
      target_kind: item.targetKind,
      scroll_kind: "wheel",
      is_trusted: item.isTrusted,
      debounce_ms: Math.min(5000, Math.max(0, Date.now() - (item.startedAt || Date.now()))),
    });
  }

  function flushAllPending() {
    flushPendingInput();
    flushPendingScroll();
    flushPendingWheel();
  }

  function isWindowScrollTarget(node) {
    return (
      !node ||
      node === window ||
      node === document ||
      node === document.documentElement ||
      node === document.body
    );
  }

  window.addEventListener(
    "scroll",
    (event) => {
      lastNativeScrollAt = Date.now();
      const path = typeof event.composedPath === "function" ? event.composedPath() : null;
      const rawTarget = path && path.length > 0 ? path[0] : event.target;
      const isWin = isWindowScrollTarget(rawTarget);
      const key = isWin ? window : rawTarget;

      if (pendingScroll && pendingScroll.key !== key) {
        flushPendingScroll();
      }

      let scrollX = 0;
      let scrollY = 0;
      let prevX = 0;
      let prevY = 0;
      let scrollWidth = 0;
      let scrollHeight = 0;
      let clientWidth = 0;
      let clientHeight = 0;
      let targetObj = { tag: "window" };
      let targetKind = "window";

      if (isWin) {
        scrollX = Math.round(window.scrollX || document.documentElement.scrollLeft || 0);
        scrollY = Math.round(window.scrollY || document.documentElement.scrollTop || 0);
        prevX = lastWindowScroll.x;
        prevY = lastWindowScroll.y;
        lastWindowScroll = { x: scrollX, y: scrollY };
        const docEl = document.documentElement || document.body;
        scrollWidth = docEl ? Math.round(docEl.scrollWidth || 0) : 0;
        scrollHeight = docEl ? Math.round(docEl.scrollHeight || 0) : 0;
        clientWidth = Math.round(window.innerWidth || 0);
        clientHeight = Math.round(window.innerHeight || 0);
      } else if (rawTarget && rawTarget.nodeType === 1) {
        scrollX = Math.round(rawTarget.scrollLeft || 0);
        scrollY = Math.round(rawTarget.scrollTop || 0);
        const prev = lastElementScroll.get(rawTarget) || { x: 0, y: 0 };
        prevX = prev.x;
        prevY = prev.y;
        lastElementScroll.set(rawTarget, { x: scrollX, y: scrollY });
        scrollWidth = Math.round(rawTarget.scrollWidth || 0);
        scrollHeight = Math.round(rawTarget.scrollHeight || 0);
        clientWidth = Math.round(rawTarget.clientWidth || 0);
        clientHeight = Math.round(rawTarget.clientHeight || 0);
        targetObj = extractTarget(rawTarget);
        targetKind = "element";
      } else {
        return;
      }

      const stepDx = scrollX - prevX;
      const stepDy = scrollY - prevY;
      if (pendingScroll && pendingScroll.key === key) {
        pendingScroll.scrollX = scrollX;
        pendingScroll.scrollY = scrollY;
        pendingScroll.deltaX += stepDx;
        pendingScroll.deltaY += stepDy;
        pendingScroll.scrollWidth = scrollWidth;
        pendingScroll.scrollHeight = scrollHeight;
        pendingScroll.clientWidth = clientWidth;
        pendingScroll.clientHeight = clientHeight;
        pendingScroll.isTrusted = pendingScroll.isTrusted || Boolean(event.isTrusted);
      } else {
        pendingScroll = {
          key,
          target: targetObj,
          targetKind,
          scrollX,
          scrollY,
          deltaX: stepDx,
          deltaY: stepDy,
          scrollWidth,
          scrollHeight,
          clientWidth,
          clientHeight,
          isTrusted: Boolean(event.isTrusted),
          startedAt: Date.now(),
        };
      }

      if (pendingScrollTimer !== null) clearTimeout(pendingScrollTimer);
      pendingScrollTimer = setTimeout(flushPendingScroll, 220);
    },
    { passive: true, capture: true }
  );

  window.addEventListener(
    "wheel",
    (event) => {
      const dx = Number(event.deltaX) || 0;
      const dy = Number(event.deltaY) || 0;
      if (dx === 0 && dy === 0) return;
      const el = resolveElement(event, false);
      const isWin = !el || isWindowScrollTarget(el);
      const key = isWin ? window : el;
      if (pendingWheel && pendingWheel.key !== key) {
        flushPendingWheel();
      }
      if (pendingWheel && pendingWheel.key === key) {
        pendingWheel.deltaX += dx;
        pendingWheel.deltaY += dy;
        pendingWheel.x = event.clientX;
        pendingWheel.y = event.clientY;
        pendingWheel.isTrusted = pendingWheel.isTrusted || Boolean(event.isTrusted);
      } else {
        pendingWheel = {
          key,
          startedAt: Date.now(),
          target: isWin ? { tag: "window" } : extractTarget(el),
          targetKind: isWin ? "window" : "element",
          deltaX: dx,
          deltaY: dy,
          x: event.clientX,
          y: event.clientY,
          isTrusted: Boolean(event.isTrusted),
        };
      }
      if (pendingWheelTimer !== null) clearTimeout(pendingWheelTimer);
      pendingWheelTimer = setTimeout(flushPendingWheel, 260);
    },
    { passive: true, capture: true }
  );

  document.addEventListener(
    "input",
    (event) => {
      const el = resolveElement(event, false);
      if (!el) return;
      const tag = el.tagName.toLowerCase();
      const inputType = (el.getAttribute("type") || "").toLowerCase();
      if (tag === "select" || (tag === "input" && NON_TEXT_INPUT_TYPES.has(inputType))) {
        return;
      }
      const sensitive = isSensitiveElement(el);
      const rawValue = typeof el.value === "string" ? el.value : cleanText(el.textContent || "");
      const payload = {
        value: sensitive ? "[REDACTED]" : rawValue,
        redacted: sensitive,
        is_trusted: Boolean(event.isTrusted),
      };
      const target = extractTarget(el);
      if (pendingInput && pendingInput.el !== el) {
        flushPendingInput();
      }
      const startedAt =
        pendingInput && pendingInput.el === el ? pendingInput.startedAt : Date.now();
      pendingInput = { el, target, payload, startedAt };
      if (pendingInputTimer !== null) clearTimeout(pendingInputTimer);
      pendingInputTimer = setTimeout(flushPendingInput, 250);
    },
    true
  );

  // --- Drag & Drop (HTML5 dragstart/drop + pointer drag for sliders/sortable/canvas) ---
  let html5Drag = null;
  let pointerDrag = null;
  let lastDragEndAt = 0;

  function isDraggableHint(el) {
    if (!el || el.nodeType !== 1) return false;
    if (el.draggable || el.getAttribute("draggable") === "true") return true;
    const tag = el.tagName.toLowerCase();
    if (tag === "canvas") return true;
    if (tag === "input" && (el.getAttribute("type") || "").toLowerCase() === "range") return true;
    const role = (el.getAttribute("role") || "").toLowerCase();
    if (role === "slider" || role === "scrollbar" || role === "separator") return true;
    try {
      const cursor = window.getComputedStyle(el).cursor;
      if (DRAG_CURSORS.has(cursor)) return true;
    } catch (_) {
      // Ignore style read errors.
    }
    return false;
  }

  document.addEventListener(
    "dragstart",
    (event) => {
      flushAllPending();
      const el = resolveElement(event, false);
      if (!el) return;
      html5Drag = {
        el,
        target: extractTarget(el),
        startX: Math.round(event.clientX),
        startY: Math.round(event.clientY),
        isTrusted: Boolean(event.isTrusted),
      };
      pointerDrag = null;
    },
    true
  );

  document.addEventListener(
    "drop",
    (event) => {
      if (!html5Drag) return;
      const dropEl = resolveElement(event, false);
      const source = html5Drag;
      html5Drag = null;
      lastDragEndAt = Date.now();
      send("drag", source.target, {
        drag_kind: "html5",
        drop_target: dropEl ? extractTarget(dropEl) : {},
        start_x: source.startX,
        start_y: source.startY,
        end_x: Math.round(event.clientX),
        end_y: Math.round(event.clientY),
        delta_x: Math.round(event.clientX - source.startX),
        delta_y: Math.round(event.clientY - source.startY),
        is_trusted: source.isTrusted || Boolean(event.isTrusted),
      });
    },
    true
  );

  document.addEventListener(
    "dragend",
    () => {
      html5Drag = null;
    },
    true
  );

  document.addEventListener(
    "mousedown",
    (event) => {
      if (event.button !== 0) return;
      const el = resolveElement(event, false);
      if (!el) return;
      const tag = el.tagName.toLowerCase();
      const inputType = (el.getAttribute("type") || "").toLowerCase();
      // Skip text inputs/textareas so text selection inside fields isn't misclassified as drag.
      if (
        (tag === "input" && inputType !== "range") ||
        tag === "textarea" ||
        el.isContentEditable
      ) {
        pointerDrag = null;
        return;
      }
      pointerDrag = {
        el,
        target: extractTarget(el),
        startX: event.clientX,
        startY: event.clientY,
        hintDraggable: isDraggableHint(el),
        isTrusted: Boolean(event.isTrusted),
      };
    },
    true
  );

  document.addEventListener(
    "mouseup",
    (event) => {
      if (!pointerDrag || html5Drag) {
        pointerDrag = null;
        return;
      }
      const start = pointerDrag;
      pointerDrag = null;
      const dx = event.clientX - start.startX;
      const dy = event.clientY - start.startY;
      const dist = Math.hypot(dx, dy);
      if (dist < 16) return;

      // Avoid treating plain text highlight drags as element drag-and-drop.
      let selectedText = "";
      try {
        const sel = window.getSelection();
        selectedText = sel ? String(sel.toString() || "").trim() : "";
      } catch (_) {
        selectedText = "";
      }
      if (selectedText && !start.hintDraggable) return;

      const dropEl =
        document.elementFromPoint(event.clientX, event.clientY) || resolveElement(event, false);
      // Require either a draggable hint (slider/canvas/grab cursor) or dropping onto a different element.
      if (!start.hintDraggable && (!dropEl || dropEl === start.el)) return;

      flushAllPending();
      lastDragEndAt = Date.now();
      send("drag", start.target, {
        drag_kind: "pointer",
        drop_target: dropEl ? extractTarget(dropEl) : {},
        start_x: Math.round(start.startX),
        start_y: Math.round(start.startY),
        end_x: Math.round(event.clientX),
        end_y: Math.round(event.clientY),
        delta_x: Math.round(dx),
        delta_y: Math.round(dy),
        is_trusted: start.isTrusted || Boolean(event.isTrusted),
      });
    },
    true
  );

  // --- Click, Double-click, Middle-click, Right-click ---
  document.addEventListener(
    "click",
    (event) => {
      // Suppress synthetic click fired by browser right after a pointer drag ends.
      if (Date.now() - lastDragEndAt < 120) return;
      flushAllPending();
      const el = resolveElement(event, true);
      if (!el) return;
      send("click", extractTarget(el), {
        button: event.button,
        x: Math.round(event.clientX),
        y: Math.round(event.clientY),
        is_trusted: Boolean(event.isTrusted),
      });
    },
    true
  );

  document.addEventListener(
    "auxclick",
    (event) => {
      if (event.button !== 1) return;
      flushAllPending();
      const el = resolveElement(event, true);
      if (!el) return;
      send("click", extractTarget(el), {
        button: 1,
        x: Math.round(event.clientX),
        y: Math.round(event.clientY),
        is_trusted: Boolean(event.isTrusted),
      });
    },
    true
  );

  document.addEventListener(
    "dblclick",
    (event) => {
      flushAllPending();
      const el = resolveElement(event, true);
      if (!el) return;
      send("dblclick", extractTarget(el), {
        button: event.button,
        x: Math.round(event.clientX),
        y: Math.round(event.clientY),
        is_trusted: Boolean(event.isTrusted),
      });
    },
    true
  );

  document.addEventListener(
    "contextmenu",
    (event) => {
      flushAllPending();
      const el = resolveElement(event, true);
      if (!el) return;
      send("right_click", extractTarget(el), {
        button: 2,
        x: Math.round(event.clientX),
        y: Math.round(event.clientY),
        is_trusted: Boolean(event.isTrusted),
      });
    },
    true
  );

  // --- Change ---
  document.addEventListener(
    "change",
    (event) => {
      flushPendingInput();
      const el = resolveElement(event, false);
      if (!el) return;
      const sensitive = isSensitiveElement(el);
      const tag = el.tagName.toLowerCase();
      const payload = {
        is_trusted: Boolean(event.isTrusted),
        redacted: sensitive,
      };
      if (el.type === "checkbox" || el.type === "radio") {
        payload.checked = Boolean(el.checked);
        payload.value = sensitive ? "[REDACTED]" : String(el.value || "");
      } else if (tag === "select") {
        payload.value = sensitive ? "[REDACTED]" : String(el.value || "");
        const selected = el.options && el.options[el.selectedIndex];
        if (selected) {
          payload.selected_text = sensitive ? "[REDACTED]" : cleanText(selected.text);
        }
      } else {
        payload.value = sensitive ? "[REDACTED]" : String(el.value || "");
      }
      send("change", extractTarget(el), payload);
    },
    true
  );

  // --- Submit ---
  document.addEventListener(
    "submit",
    (event) => {
      flushAllPending();
      const el = resolveElement(event, false);
      if (!el) return;
      send("submit", extractTarget(el), {
        action: el.getAttribute("action") || "",
        method: (el.getAttribute("method") || "get").toLowerCase(),
        is_trusted: Boolean(event.isTrusted),
      });
    },
    true
  );

  // --- Meaningful keyboard events ---
  document.addEventListener(
    "keydown",
    (event) => {
      if (MODIFIER_ONLY_KEYS.has(event.key)) return;
      const hasModifier = event.ctrlKey || event.metaKey || event.altKey;
      if (!MEANINGFUL_KEYS.has(event.key) && !hasModifier) return;
      const el = resolveElement(event, false);
      if (isSensitiveElement(el) && !MEANINGFUL_KEYS.has(event.key)) return;
      if (event.key === "Enter" || event.key === "Tab") {
        flushPendingInput();
      }
      send("keydown", extractTarget(el), {
        key: event.key,
        ctrl: Boolean(event.ctrlKey),
        alt: Boolean(event.altKey),
        shift: Boolean(event.shiftKey),
        meta: Boolean(event.metaKey),
        is_trusted: Boolean(event.isTrusted),
      });
    },
    true
  );

  // --- Meaningful hover transitions (dwell >= 250ms on interactive/hoverable elements) ---
  let hoverTimer = null;
  let pendingHoverEl = null;
  let lastHovered = null;

  document.addEventListener(
    "mouseover",
    (event) => {
      const el = resolveHoverElement(event);
      if (!el || el === lastHovered || el === pendingHoverEl) return;
      if (hoverTimer !== null) clearTimeout(hoverTimer);
      pendingHoverEl = el;
      const x = Math.round(event.clientX);
      const y = Math.round(event.clientY);
      const isTrusted = Boolean(event.isTrusted);
      hoverTimer = setTimeout(() => {
        hoverTimer = null;
        pendingHoverEl = null;
        lastHovered = el;
        send("hover", extractTarget(el), { x, y, is_trusted: isTrusted, debounce_ms: 250 });
      }, 250);
    },
    true
  );

  document.addEventListener(
    "mouseout",
    (event) => {
      const related = event.relatedTarget;
      if (pendingHoverEl && related && pendingHoverEl.contains(related)) {
        return;
      }
      if (lastHovered && related && lastHovered.contains(related)) {
        return;
      }
      if (hoverTimer !== null) {
        clearTimeout(hoverTimer);
        hoverTimer = null;
        pendingHoverEl = null;
      }
      if (lastHovered && (!related || !lastHovered.contains(related))) {
        lastHovered = null;
      }
    },
    true
  );

  // --- SPA back/forward, hash navigation & tab focus (top-level frame only) ---
  let lastSpaUrl = window.location ? window.location.href : "";

  function isTopFrame() {
    try {
      return window === window.top;
    } catch (_) {
      return false;
    }
  }

  if (isTopFrame() && window.history) {
    try {
      const origPushState = window.history.pushState;
      const origReplaceState = window.history.replaceState;
      if (typeof origPushState === "function") {
        window.history.pushState = function (...args) {
          const res = origPushState.apply(this, args);
          if (window.location) lastSpaUrl = window.location.href;
          return res;
        };
      }
      if (typeof origReplaceState === "function") {
        window.history.replaceState = function (...args) {
          const res = origReplaceState.apply(this, args);
          if (window.location) lastSpaUrl = window.location.href;
          return res;
        };
      }
    } catch (_) {
      // Ignore read-only history properties.
    }
  }

  function emitSpaNavigation(navType) {
    if (!isTopFrame()) return;
    const url = window.location ? window.location.href : "";
    if (!url || url === lastSpaUrl) return;
    lastSpaUrl = url;
    flushAllPending();
    send("navigation", { tag: "window" }, {
      url,
      title: document.title || "",
      navigation_type: navType,
    });
  }

  window.addEventListener("popstate", () => {
    emitSpaNavigation("back_forward");
  });

  window.addEventListener("hashchange", () => {
    emitSpaNavigation("hashchange");
  });

  let wasHidden = false;
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      wasHidden = true;
      flushAllPending();
    } else if (wasHidden) {
      wasHidden = false;
      if (!isTopFrame()) return;
      send("navigation", { tag: "window" }, {
        url: window.location ? window.location.href : "",
        title: document.title || "",
        navigation_type: "tab_switch",
      });
    }
  });

  // --- Debounced / grouped DOM mutations ---
  let mutationTimer = null;
  let mutationSummary = {
    added_count: 0,
    removed_count: 0,
    attribute_changes: 0,
    text_changes: 0,
    notable: [],
  };

  function collectNotable(node) {
    if (!node || node.nodeType !== 1 || mutationSummary.notable.length >= 5) return;
    const isNotable =
      (node.matches && node.matches(NOTABLE_MUTATION_SELECTOR)) ||
      (node.querySelector && node.querySelector(NOTABLE_MUTATION_SELECTOR));
    const el =
      node.matches && node.matches(NOTABLE_MUTATION_SELECTOR)
        ? node
        : isNotable
          ? node.querySelector(NOTABLE_MUTATION_SELECTOR)
          : node;
    const text = isSensitiveMutationTarget(el)
      ? "[REDACTED]"
      : cleanText(el.innerText || el.textContent || "", 100);
    if (!text) return;
    mutationSummary.notable.push({
      tag: el.tagName.toLowerCase(),
      role: el.getAttribute("role") || "",
      id: el.id || "",
      text,
    });
  }

  const NOTABLE_ATTRS = new Set(["hidden", "open", "aria-expanded", "aria-hidden", "disabled"]);
  const VISIBILITY_CLASS_RE = /\b(hidden|d-none|sr-only|open|active|visible|show|error|alert|modal|toast)\b/i;

  function isElementVisible(el) {
    if (!el || el.nodeType !== 1) return false;
    if (el.hidden || el.getAttribute("aria-hidden") === "true") return false;
    try {
      const style = window.getComputedStyle(el);
      return style.display !== "none" && style.visibility !== "hidden";
    } catch (_) {
      return true;
    }
  }

  function collectNotableAttribute(rec) {
    const el = rec.target;
    if (!el || el.nodeType !== 1 || mutationSummary.notable.length >= 5) return;
    const attr = rec.attributeName || "";
    const isDirectAttr = NOTABLE_ATTRS.has(attr);
    const classStr = el.getAttribute("class") || "";
    const isNotableClass =
      attr === "class" &&
      (VISIBILITY_CLASS_RE.test(classStr) ||
        VISIBILITY_CLASS_RE.test(rec.oldValue || "") ||
        Boolean(el.id) ||
        (el.matches && el.matches(NOTABLE_MUTATION_SELECTOR)));
    if (!isDirectAttr && !isNotableClass) return;

    const tag = el.tagName.toLowerCase();
    const id = el.id || "";
    const alreadyRecorded = mutationSummary.notable.some(
      (item) => item.id === id && item.tag === tag && item.attribute === attr
    );
    if (alreadyRecorded) return;

    const visible = isElementVisible(el);
    const text = visible
      ? isSensitiveMutationTarget(el)
        ? "[REDACTED]"
        : cleanText(el.innerText || el.textContent || "", 100)
      : "";
    mutationSummary.notable.push({
      tag,
      role: el.getAttribute("role") || "",
      id,
      attribute: attr,
      value: el.getAttribute(attr) ?? "",
      visible,
      text,
    });
  }

  function collectNotableText(node) {
    const el = node && node.nodeType === 1 ? node : node && node.parentElement;
    if (!el || el.nodeType !== 1 || mutationSummary.notable.length >= 5) return;
    if (!isElementVisible(el)) return;
    const text = isSensitiveMutationTarget(el)
      ? "[REDACTED]"
      : cleanText(el.innerText || el.textContent || "", 100);
    if (!text) return;
    const tag = el.tagName.toLowerCase();
    const id = el.id || "";
    const alreadyRecorded = mutationSummary.notable.some(
      (item) => item.id === id && item.tag === tag && item.text === text
    );
    if (alreadyRecorded) return;
    mutationSummary.notable.push({
      tag,
      role: el.getAttribute("role") || "",
      id,
      text,
      mutation: "text",
    });
  }

  function flushMutations() {
    mutationTimer = null;
    if (
      mutationSummary.added_count === 0 &&
      mutationSummary.removed_count === 0 &&
      mutationSummary.attribute_changes === 0 &&
      mutationSummary.text_changes === 0
    ) {
      return;
    }
    const payload = mutationSummary;
    mutationSummary = {
      added_count: 0,
      removed_count: 0,
      attribute_changes: 0,
      text_changes: 0,
      notable: [],
    };
    send("dom_mutation", { tag: "document" }, payload);
  }

  function startMutationObserver() {
    if (!document.documentElement) return;
    const observedRoots = new WeakSet();
    const observerConfig = {
      childList: true,
      subtree: true,
      attributes: true,
      attributeOldValue: true,
      characterData: true,
      attributeFilter: ["class", "hidden", "aria-expanded", "aria-hidden", "disabled", "open"],
    };

    function observeRoot(root) {
      if (!root || observedRoots.has(root)) return;
      observedRoots.add(root);
      observer.observe(root, observerConfig);
      if (typeof root.querySelectorAll === "function") {
        for (const el of root.querySelectorAll("*")) {
          if (el.shadowRoot) {
            observeRoot(el.shadowRoot);
          }
        }
      }
    }

    const observer = new MutationObserver((records) => {
      for (const rec of records) {
        if (rec.type === "childList") {
          mutationSummary.added_count += rec.addedNodes.length;
          mutationSummary.removed_count += rec.removedNodes.length;
          for (const added of rec.addedNodes) {
            collectNotable(added);
            if (added && added.nodeType === 1) {
              if (added.shadowRoot) observeRoot(added.shadowRoot);
              if (typeof added.querySelectorAll === "function") {
                for (const desc of added.querySelectorAll("*")) {
                  if (desc.shadowRoot) observeRoot(desc.shadowRoot);
                }
              }
            }
          }
        } else if (rec.type === "attributes") {
          mutationSummary.attribute_changes += 1;
          collectNotableAttribute(rec);
        } else if (rec.type === "characterData") {
          mutationSummary.text_changes += 1;
          collectNotableText(rec.target);
        }
      }
      if (mutationTimer === null) {
        mutationTimer = setTimeout(flushMutations, 200);
      }
    });
    observeRoot(document.documentElement);
  }

  window.addEventListener("pagehide", () => {
    flushAllPending();
    flushMutations();
  });

  if (document.documentElement) {
    startMutationObserver();
  } else {
    document.addEventListener("DOMContentLoaded", startMutationObserver, { once: true });
  }
})();
