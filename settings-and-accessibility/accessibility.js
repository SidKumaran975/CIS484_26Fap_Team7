/* Shared, opt-in settings for student and faculty pages. No backend dependency. */
(() => {
  'use strict';
  const key = 'campus-accessibility-v1';
  const defaults = { colorMode: 'default', fontSize: '100' };
  const modes = ['default', 'colorblind'];
  const sizes = ['100', '112', '125', '150', '200'];
  function validate(value) {
    return { colorMode: modes.includes(value?.colorMode) ? value.colorMode : 'default',
      fontSize: sizes.includes(value?.fontSize) ? value.fontSize : '100' };
  }
  function read() {
    try { return validate(JSON.parse(localStorage.getItem(key))); } catch { return {...defaults}; }
  }
  let settings = read();
  let dialog, opener;
  function apply() {
    document.documentElement.dataset.a11yColor = settings.colorMode;
    document.documentElement.dataset.a11ySize = settings.fontSize;
  }
  // Apply before DOMContentLoaded to reduce flashes of the default theme.
  apply();
  function init() {
    if (document.getElementById('campus-a11y-dialog')) return;
    dialog = document.createElement('dialog');
    dialog.id = 'campus-a11y-dialog';
    dialog.className = 'a11y-dialog';
    dialog.setAttribute('aria-labelledby', 'a11y-title');
    dialog.innerHTML = `
      <div class="a11y-heading"><h2 id="a11y-title">Settings and Accessibility</h2>
        <button type="button" data-a11y-close aria-label="Close settings">Close</button></div>
      <p>Make this page easier to read and navigate. Changes apply immediately.</p>
      <fieldset><legend>Color-blind mode</legend>
        <label><input type="radio" name="a11y-color" value="default"> Standard colors</label>
        <label><input type="radio" name="a11y-color" value="colorblind"> Color-blind friendly colors</label>
        <p class="a11y-help">Uses blue and orange accents. Status labels and symbols keep meaning clear without relying on color.</p>
      </fieldset>
      <label class="a11y-size-label" for="a11y-font-size">Text size</label>
      <select id="a11y-font-size"><option value="100">100% — Default</option><option value="112">112% — Slightly larger</option><option value="125">125% — Large</option><option value="150">150% — Larger</option><option value="200">200% — Largest</option></select>
      <section class="a11y-keyboard" aria-labelledby="a11y-keyboard-title"><h3 id="a11y-keyboard-title">Keyboard navigation is always on</h3>
        <p><kbd>Tab</kbd> / <kbd>Shift</kbd> + <kbd>Tab</kbd> move between controls. <kbd>Enter</kbd> opens links and activates buttons. <kbd>Space</kbd> activates buttons and checkboxes. Arrow keys change radio options. <kbd>Esc</kbd> closes this panel.</p>
      </section>
      <p class="a11y-help">Preferences are saved in this browser for this portal. Student and faculty ports may store separate preferences.</p>
      <p id="a11y-save-status" role="status" aria-live="polite"></p>
      <div class="a11y-actions"><button type="button" data-a11y-reset>Reset preferences</button><button type="button" data-a11y-close>Done</button></div>`;
    document.body.append(dialog);
    function sync() {
      dialog.querySelectorAll('[name="a11y-color"]').forEach(input => input.checked = input.value === settings.colorMode);
      dialog.querySelector('#a11y-font-size').value = settings.fontSize;
    }
    function save(message) {
      apply(); sync();
      let saved = true;
      try { localStorage.setItem(key, JSON.stringify(settings)); } catch { saved = false; }
      dialog.querySelector('#a11y-save-status').textContent = saved ? message : 'Applied for this page. Browser storage is unavailable, so preferences may reset after reload.';
    }
    function open(button) {
      opener = button;
      apply(); sync();
      dialog.querySelector('#a11y-save-status').textContent = '';
      if (!dialog.open) dialog.showModal();
    }
    document.addEventListener('click', event => {
      const button = event.target.closest('[data-accessibility-settings]');
      if (button) { event.preventDefault(); open(button); }
    });
    dialog.querySelectorAll('[data-a11y-close]').forEach(button => button.addEventListener('click', () => dialog.close()));
    // Wrap Tab within this dialog; never intercept keys elsewhere on the page.
    dialog.addEventListener('keydown', event => {
      if (event.key !== 'Tab') return;
      const controls = [...dialog.querySelectorAll('button:not(:disabled), input:checked, select:not(:disabled), [tabindex="0"]')]
        .filter(element => element.getClientRects().length > 0);
      const first = controls[0], last = controls[controls.length - 1];
      if (!first) { event.preventDefault(); return; }
      if (event.shiftKey && (document.activeElement === first || document.activeElement === dialog)) {
        event.preventDefault(); last.focus();
      } else if (!event.shiftKey && (document.activeElement === last || document.activeElement === dialog)) {
        event.preventDefault(); first.focus();
      }
    });
    dialog.addEventListener('close', () => { if (opener?.isConnected) opener.focus(); });
    dialog.addEventListener('change', event => {
      if (event.target.name === 'a11y-color') settings.colorMode = event.target.value;
      else if (event.target.id === 'a11y-font-size') settings.fontSize = event.target.value;
      else return;
      settings = validate(settings);
      save('Preferences saved.');
    });
    dialog.querySelector('[data-a11y-reset]').addEventListener('click', () => { settings = {...defaults}; save('Default preferences restored.'); });
    window.addEventListener('storage', event => { if (event.key === key || event.key === null) { settings = read(); apply(); sync(); } });
    sync();
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init, { once: true });
  else init();
})();
