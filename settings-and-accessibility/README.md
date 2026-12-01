# Settings and Accessibility

A standalone accessibility component and preview for student and faculty portals. Includes color-blind friendly colors, adjustable text size, saved browser preferences, and keyboard-accessible settings.

## Status

The component has been tested in the isolated preview. It has **not** been integrated into the lab application. This folder contains no server credentials, student records, databases, or copies of the application source.

The real applications have been identified as `faculty-portal/app.py` (port 8401) and `speech-to-text/app.py` (port 8400). Their source is still needed to prepare exact application changes. The separate `oral_exam_verify/templates/base.html` is not the confirmed template for either running portal.

## Run the preview

Requires Python 3; no additional packages.

```sh
python3 -m http.server 8420 --bind 127.0.0.1
```

Open http://127.0.0.1:8420. Use the preview selector to switch between sample student and faculty views. Stop the server with Ctrl+C.

## Files

| File | Purpose |
| --- | --- |
| `accessibility.js` | Shared settings dialog, persistence and focus handling |
| `accessibility.css` | Theme tokens, text-size settings, focus and dialog styles |
| `index.html` | Isolated student/faculty demonstration |
| `demo.js` | Sample view and interaction behavior |
| `demo.css` | Preview-only layout |
| `INTEGRATION.md` | Installation examples, acceptance checklist and test results |

Only the two `accessibility.*` files are reusable application assets. The demo files do not replace any existing portal pages.

## Features

- Settings and Accessibility navigation button with a labeled modal dialog.
- Standard and color-blind friendly blue/orange palettes.
- 100%, 112%, 125%, 150% and 200% text sizes.
- Browser-local preferences, with synchronization between tabs on the same origin.
- Visible keyboard focus, native form controls, Escape to close, Tab wrapping and focus restoration.
- Skip-to-main-content pattern in the demo.

## Integration limits

Read [INTEGRATION.md](INTEGRATION.md) before adding the component to the actual applications. Existing page colors must be mapped to the supplied variables, pixel-based fonts must be adapted, and all real controls require keyboard testing. Adding these files alone does not establish full-site accessibility or WCAG conformance.

The student and faculty portals use different ports and therefore have separate browser storage. Preferences are saved separately per portal unless additional synchronization is implemented. No account-level preference storage is included.

## Validation

Run syntax checks with Node.js, if installed:

```sh
node --check accessibility.js
node --check demo.js
```

Previous browser checks passed for keyboard opening, radio-arrow selection, 200% text, reload persistence, reset, Escape focus restoration, and Tab/Shift+Tab wrapping. See the integration guide for remaining screen-reader, mobile, and real-portal checks.

## Add to an existing GitHub project

Create a feature branch in your existing project, then copy this folder into it as `accessibility-preview/`. From that repository:

```sh
git switch -c feature/settings-accessibility
git add accessibility-preview/
git diff --cached --stat
git commit -m "Add standalone settings and accessibility component"
git push -u origin feature/settings-accessibility
```

These commands upload the standalone component for review; they do not integrate it into the live application. Use the repository's usual pull request process. If the named branch already exists, switch to it instead of creating it again.

Alternatively, upload this folder's contents to a new GitHub repository using **Add file > Upload files**. No remote repository or publication was created by preparing this package.
