(() => {
  const root = document.querySelector('.vf-public');
  if (!root || !('IntersectionObserver' in window)) return;
  const preference = matchMedia('(prefers-reduced-motion: reduce)');
  const toggles = [...root.querySelectorAll('[data-vf-toggle]')];
  const visible = new Set();
  let paused = false;
  try { paused = localStorage.getItem('vf-public-motion') === 'paused'; } catch {}
  const sync = () => {
    const enabled = !paused && !preference.matches && !document.hidden;
    if (!enabled) root.querySelectorAll('.vf-enter').forEach(element => element.classList.remove('vf-enter'));
    root.querySelectorAll('[data-vf-motion]').forEach(element => {
      element.classList.toggle('vf-playing', enabled && visible.has(element));
    });
    toggles.forEach(button => {
      button.hidden = preference.matches;
      button.textContent = paused ? button.dataset.play : button.dataset.pause;
      button.setAttribute('aria-pressed', String(paused));
    });
  };
  const motionObserver = new IntersectionObserver(entries => {
    entries.forEach(({target, isIntersecting}) => {
      if (isIntersecting) visible.add(target);
      else visible.delete(target);
    });
    sync();
  }, {threshold: 0.08});
  const revealObserver = new IntersectionObserver(entries => {
    entries.forEach(({target, isIntersecting}) => {
      if (!isIntersecting) {
        target.classList.remove('vf-enter');
        if (target.classList.contains('vf-seen')) revealObserver.unobserve(target);
        return;
      }
      if (target.classList.contains('vf-seen') || document.hidden) return;
      target.classList.add('vf-seen');
      if (!paused && !preference.matches) target.classList.add('vf-enter');
    });
  }, {threshold: 0.08});
  root.querySelectorAll('[data-vf-reveal]').forEach(node => revealObserver.observe(node));
  root.querySelectorAll('[data-vf-motion]').forEach(node => motionObserver.observe(node));
  toggles.forEach(button => button.addEventListener('click', () => {
    paused = !paused;
    try { localStorage.setItem('vf-public-motion', paused ? 'paused' : 'playing'); } catch {}
    sync();
  }));
  preference.addEventListener('change', sync);
  document.addEventListener('visibilitychange', sync);
  sync();
})();
