'use strict';
const roleSelect = document.querySelector('#preview-role');
roleSelect.addEventListener('change', () => {
  const faculty = roleSelect.value === 'faculty';
  document.querySelector('#view-title').textContent = faculty ? 'Your faculty dashboard' : 'Your student dashboard';
  document.querySelector('#activity-title').textContent = faculty ? 'Assessment overview' : 'Upcoming assessment';
  document.querySelector('#activity-description').textContent = faculty ? 'Sample course · 24 enrolled students' : 'Practice assessment · 12 questions';
});
document.querySelector('#sample-action').setAttribute('aria-expanded', 'false');
document.querySelector('#sample-action').setAttribute('aria-controls', 'instructions');
document.querySelector('#sample-action').addEventListener('click', event => {
  const instructions = document.querySelector('#instructions');
  instructions.hidden = !instructions.hidden;
  event.currentTarget.setAttribute('aria-expanded', String(!instructions.hidden));
});
