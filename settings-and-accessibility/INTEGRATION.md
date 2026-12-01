# Live portal integration

The shared accessibility CSS and JavaScript are now loaded by the faculty dashboard, attainment report and student exam page. Each has a settings button and skip link. The portal theme stylesheet maps common interface tokens and adjusts text sizing. Preferences are browser-origin specific. Full WCAG conformance is not claimed: test all controls, screen readers, contrast, zoom and responsive layouts before release.

# Settings and Accessibility — standalone draft

This folder is separate from the live application. It has not been installed in either portal. The local study-hub files are also unchanged. No Python packages or database migration are required.

## Try the isolated preview

From this folder, run:

```sh
python3 -m http.server 8420 --bind 127.0.0.1
```

Open http://127.0.0.1:8420. Use the Preview view selector to switch between sample student and faculty dashboards. This selector is only a demonstration, not an authorization system. Stop the demo server with Ctrl+C.

## What is included

- A navigation entry named **Settings and Accessibility** opening a native modal dialog.
- A color-blind friendly blue/orange palette with readable text and explicit status labels/symbols.
- Text sizes from 100% to 200%.
- Browser-local preferences shared between views on the same origin, including tab synchronization.
- Native keyboard controls, visible focus, Escape to close, modal focus containment, focus restoration, and a skip-to-main link.
- A graceful fallback if browser storage is unavailable.

The same palette is offered for different color-vision needs; this is not a simulation or a guarantee for every individual. Color must never be the sole indication of status. Keyboard navigation is always available, not behind a toggle.

## Integrate later, after review

The faculty/student source code running on the lab server is not in this workspace. Exact template paths, static URL conventions, and all existing page controls must be inspected before integration. Do not paste a guessed route into the server application.

1. Copy only `accessibility.css` and `accessibility.js` into the application's static assets folder.
2. In the shared base template used by both authenticated student and faculty pages, load the stylesheet after the existing styles and the script with `defer`. Replace the sample paths below with your framework's static URL helper:

```html
<link rel="stylesheet" href="/static/accessibility.css">
<script src="/static/accessibility.js" defer></script>
```

3. Add this navigation entry to both views (or once to their shared navigation). It looks like a tab but is a button because it opens a dialog rather than navigating to a route:

```html
<button type="button" data-accessibility-settings>
  Settings and Accessibility
</button>
```

4. Add a skip link as the first focusable element and identify the existing main content. Use a unique main landmark; do not nest a second main element:

```html
<a class="a11y-skip" href="#main-content">Skip to main content</a>
<main id="main-content" tabindex="-1">
  <!-- Existing page content -->
</main>
```

5. Map the application's actual page, card, text, border, button, chart and status colors to the `--a11y-*` variables defined in the stylesheet. The shared settings panel is already mapped; existing pages are NOT automatically recolored. For example:

```css
body { background: var(--a11y-bg); color: var(--a11y-text); }
.portal-card { background: var(--a11y-surface); border-color: var(--a11y-border); }
.portal-primary-button { background: var(--a11y-accent); color: var(--a11y-on-accent); }
```

6. Convert fixed pixel font sizes to `rem` or `em` and fixed-height containers to flexible layouts. Root font-size changes cannot scale hardcoded pixel fonts. Do not disable browser zoom. Check enlarged text in navigation, dialogs, tables and forms.
7. Audit every interaction in both real portals: replace clickable divs/spans with buttons or links; label all inputs; preserve logical DOM focus order; support accessible menus, custom widgets, error feedback and modals. Use appropriate arrow-key behavior for actual ARIA tabs. Do not add `tabindex=0` indiscriminately or assign positive tabindex values. Avoid global key handlers that intercept typing or native browser commands.
8. Re-test every student and faculty workflow. This add-on provides settings and focus styles; it cannot automatically make inaccessible third-party widgets or all existing markup keyboard accessible.

## Manual acceptance checks

- Navigate using only Tab/Shift+Tab; every action is reachable, focus is visible, and order is logical.
- Activate buttons with Enter and Space; activate links with Enter. Type freely in inputs.
- Open settings from each view. Focus enters the dialog and stays there while open. Escape and Done close it and restore focus to its opener.
- Change radio options using arrow keys. Use the text-size select with the keyboard.
- Change both settings, reload, switch views, and confirm preferences persist.
- Reset preferences and confirm standard colors / 100% size return.
- At 200% text and a narrow viewport, read all content without clipped controls; long tables may need their own labeled scroll region.
- Confirm status meanings remain understandable without color.
- Test VoiceOver or another screen reader in the actual application, including labels, announcements and all error states.
- Confirm multiple users sharing a browser understand that these are device/browser preferences, not account-synced preferences.

The demo illustrates the shared component. Full application keyboard accessibility and conformance are not verified until the actual student/faculty source has been integrated and audited.

## Verification performed on the isolated preview

- JavaScript syntax checks passed.
- Settings opened using Tab and Enter; radio colors changed with arrow keys.
- 200% text computed to 32px with the tested browser default; no page-level horizontal overflow at the tested desktop viewport.
- Color and text-size choices survived reload.
- Escape restored focus to the opener.
- After explicit boundary handling, Shift+Tab on the first control moved to Done, and Tab on Done moved to Close settings.
- The faculty sample opened the same panel; Reset returned controls to standard colors and 100%.
- Narrow viewport, screen-reader testing, and the real student/faculty workflows remain acceptance checks for integration.

Reference: [W3C keyboard accessibility guidance](https://www.w3.org/WAI/WCAG22/Understanding/keyboard) and [focus visibility guidance](https://www.w3.org/WAI/WCAG22/Understanding/focus-visible).
