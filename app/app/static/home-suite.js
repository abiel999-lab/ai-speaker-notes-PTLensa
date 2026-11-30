(() => {
  'use strict';
  const demo = document.querySelector('[data-suite-demo]');
  if (!demo) return;
  const tabs = [...demo.querySelectorAll('[role="tab"]')];
  const panels = [...demo.querySelectorAll('[data-demo-panel]')];
  const replay = demo.querySelector('[data-replay-demo]');
  const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
  let selected = 0;

  function play() {
    if (reducedMotion.matches) return;
    const panel = panels[selected];
    panel.classList.remove('suite-motion');
    void panel.offsetWidth;
    panel.classList.add('suite-motion');
  }

  function select(index) {
    selected = index;
    tabs.forEach((tab, i) => {
      tab.setAttribute('aria-selected', String(i === index));
      tab.tabIndex = i === index ? 0 : -1;
      panels[i].hidden = i !== index;
      if (i !== index) panels[i].classList.remove('suite-motion');
    });
    play();
  }

  tabs.forEach((tab, i) => {
    tab.addEventListener('click', () => select(i));
    tab.addEventListener('keydown', event => {
      const next = {
        ArrowRight: (i + 1) % tabs.length,
        ArrowLeft: (i - 1 + tabs.length) % tabs.length,
        Home: 0,
        End: tabs.length - 1,
      }[event.key];
      if (next === undefined) return;
      event.preventDefault();
      select(next);
      tabs[next].focus();
    });
  });

  function syncMotion() {
    replay.hidden = reducedMotion.matches;
    if (reducedMotion.matches) panels[selected].classList.remove('suite-motion');
  }
  replay.addEventListener('click', play);
  reducedMotion.addEventListener('change', syncMotion);
  syncMotion();
  if ('IntersectionObserver' in window) {
    const entrance = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) {
        play();
        entrance.disconnect();
      }
    }, { threshold: .25 });
    entrance.observe(demo);
  } else {
    play();
  }
})();
